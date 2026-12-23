import base64
from datetime import UTC, datetime
from enum import StrEnum, auto
from typing import Annotated, Any, Literal, Self
from uuid import UUID
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

import yaml
from pydantic import (
    BaseModel,
    ConfigDict,
    Field,
    FutureDatetime,
    NegativeInt,
    PositiveInt,
    field_validator,
    model_validator,
)
from sanic.request.form import File
from tortoise.fields import (
    SET_NULL,
    BooleanField,
    CharEnumField,
    CharField,
    DatetimeField,
    ForeignKeyField,
    ForeignKeyNullableRelation,
    ForeignKeyRelation,
    IntField,
    JSONField,
    ReverseRelation,
    TextField,
)

from app.models.base import Pageable, RequestFilesMixin, TortoiseModel
from app.utils.json import JSONType


# -------------------- Enumerations --------------------
class GraphCategory(StrEnum):
    """Identify the workflow's business purpose.

    `indexer`: Search for media resources.
    `ingest`: Process media as it enters a library.
    `schedule`: Run general task workflows, including scheduled executions.
    These are workflow categories, not node palette groups.
    """

    INDEXER = auto()
    INGEST = auto()
    SCHEDULE = auto()


class GraphState(StrEnum):
    """Describe workflow publication state.

    `draft`: No active published definition.
    `modified`: A published workflow has pending draft changes.
    `published`: The saved draft and published definition are in sync.
    Publication state does not indicate whether an execution is running.
    """

    DRAFT = auto()
    MODIFIED = auto()
    PUBLISHED = auto()


class JobState(StrEnum):
    """Describe schedule activation rather than execution progress.

    `pending`: The schedule has not been activated or is awaiting registration.
    `running`: Scheduling is enabled; this does not mean an execution is active.
    `paused`: Scheduling is suspended.
    """

    PENDING = auto()
    RUNNING = auto()
    PAUSED = auto()


class JobTrigger(StrEnum):
    """Select which timing fields control a schedule.

    `date`: Run once at `run_date`.
    `cron`: Use the five-field UTC expression in `cron_expr`.
    `interval`: Repeat every `interval_num` units of `interval_unit`, optionally
    bounded by `interval_start` and `interval_end`.
    """

    DATE = "date"
    CRON = "cron"
    INTERVAL = "interval"


class IntervalUnit(StrEnum):
    """Specify the time unit multiplied by a schedule's `interval_num`."""

    SECONDS = "seconds"
    MINUTES = "minutes"
    HOURS = "hours"
    DAYS = "days"
    WEEKS = "weeks"


class ScheduleAction(StrEnum):
    """Select one schedule change reviewed before confirmation.

    `create`: Add a schedule, enabled at once, for a published workflow.
    `update`: Change timing or startup parameters; the state is unchanged.
    `enable`: Resume a paused schedule.
    `pause`: Stop future runs; a run in progress continues.
    `delete`: Remove the schedule; a run in progress continues.
    """

    CREATE = "create"
    UPDATE = "update"
    ENABLE = "enable"
    PAUSE = "pause"
    DELETE = "delete"


# the timing fields each trigger stores; the others stay unset
TIMING_FIELDS = {
    JobTrigger.DATE: ("run_date",),
    JobTrigger.CRON: ("cron_expr",),
    JobTrigger.INTERVAL: (
        "interval_num",
        "interval_unit",
        "interval_start",
        "interval_end",
    ),
}
SETTING_FIELDS = (
    "trigger",
    "run_date",
    "cron_expr",
    "interval_num",
    "interval_unit",
    "interval_start",
    "interval_end",
    "bootparams",
)


# -------------------- ORM Models --------------------
class FlowRepository(TortoiseModel):
    repo_name = CharField(max_length=255, unique=True)
    repo_url = CharField(max_length=255)
    repo_description = CharField(max_length=512, null=True)
    owner_name = CharField(max_length=64, null=True)
    owner_url = CharField(max_length=255, null=True)
    owner_avatar = CharField(max_length=255, null=True)
    # relational fields
    templates: ReverseRelation["FlowTemplate"]

    class Meta:
        table = "flow_repository"
        ordering = ["created_at"]

    class PydanticMeta:
        exclude = ("templates",)


class FlowTemplate(TortoiseModel):
    repo_id: str
    repo: ForeignKeyRelation[FlowRepository] = ForeignKeyField(
        "models.FlowRepository",
        related_name="templates",
        to_field="repo_name",
        db_index=True,
    )
    path = CharField(max_length=255)
    name = CharField(max_length=64)
    icon = CharField(max_length=255, null=True)
    description = CharField(max_length=255, null=True)
    category = CharEnumField(max_length=16, enum_type=GraphCategory)
    revision = IntField()
    definition = JSONField[dict[str, Any]]()
    newest = BooleanField(default=True)
    # relational fields
    graphs: ReverseRelation["FlowGraph"]

    class Meta:
        table = "flow_template"
        ordering = ["-revision"]
        unique_together = (("repo", "path", "revision"),)


class FlowGraph(TortoiseModel):
    tmpl_id: int | None
    tmpl: ForeignKeyNullableRelation[FlowTemplate] = ForeignKeyField(
        "models.FlowTemplate",
        related_name="graphs",
        db_index=True,
        null=True,
        on_delete=SET_NULL,
    )
    name = CharField(max_length=64, unique=True)
    icon = CharField(max_length=255, null=True)
    description = CharField(max_length=512, null=True)
    category = CharEnumField(max_length=16, enum_type=GraphCategory)
    revision = IntField(null=True)
    state = CharEnumField(max_length=16, enum_type=GraphState)
    draft = JSONField[dict[str, Any] | None](null=True)
    draft_version = IntField(default=0, db_default=0)
    definition = JSONField[dict[str, Any] | None](null=True)
    editable = BooleanField(default=True)
    # relational fields
    logs: ReverseRelation["FlowLog"]
    jobs: ReverseRelation["FlowJob"]
    triggers: ReverseRelation["FlowTrigger"]
    variables: ReverseRelation["FlowVariable"]
    instances: ReverseRelation["FlowInstance"]
    favorites: ReverseRelation
    plans: ReverseRelation

    def success_rate(self) -> float | None:
        """Calculate the fraction of retained runs that completed without node errors.

        Log rows with the same `started_at` belong to one run. A row without
        `ended_at` records an error, even if another branch produced output.

        Returns:
            The fraction of successful runs, or `None` when no logs are available.
        """
        logs = getattr(self, "logs", None)
        if not logs:
            return None

        runs = {log.started_at for log in logs}
        runs_with_errors = {log.started_at for log in logs if log.ended_at is None}
        return len(runs - runs_with_errors) / len(runs)

    def average_time(self) -> float | None:
        """Calculate the average time taken for executions."""
        if hasattr(self, "logs") and self.logs:
            durations = [
                (ended_at - log.started_at).total_seconds()
                for log in self.logs
                if (ended_at := log.ended_at) is not None
            ]
            if not durations:
                return None
            # calculate the average execution time (in milliseconds)
            return sum(durations) * 1000 / len(durations)
        return None

    def last_exec(self) -> datetime | None:
        """Extract the last execution time from the logs."""
        if hasattr(self, "logs") and self.logs:
            return self.logs[0].started_at
        return None

    def node_types(self) -> list[str]:
        """Extract the node types from the graph definition."""
        nodes = self.definition.get("nodes") if self.definition else None
        if not isinstance(nodes, list):
            return []
        return [
            node_type
            for node in nodes
            if isinstance((node_type := node["data"]["$schema"]), str)
        ]

    def only_preview(self) -> bool:
        """Check if the graph is only for preview."""
        nodes = (self.definition or {}).get("nodes")
        if not isinstance(nodes, list):
            return False
        for node in nodes:
            if node.get("data", {}).get("$schema") == "search_start":
                config = node["data"].get("config", "")
                if isinstance(config, str) and config.strip():
                    try:
                        cfg = yaml.load(config, Loader=yaml.SafeLoader)
                        if isinstance(cfg, dict):
                            return bool(cfg.get("only_preview", False))
                    except yaml.YAMLError:
                        pass
                break
        return False

    class Meta:
        table = "flow_graph"
        ordering = ["-updated_at"]

    class PydanticMeta:
        exclude = ("jobs", "triggers", "variables", "instances", "favorites", "plans")
        computed = (
            "success_rate",
            "average_time",
            "last_exec",
            "node_types",
            "only_preview",
        )


class FlowDraftRevision(TortoiseModel):
    """Retain recent saved drafts for review and version-checked restoration."""

    graph_id: int
    graph: ForeignKeyRelation[FlowGraph] = ForeignKeyField(
        "models.FlowGraph", related_name=False, db_index=True
    )
    version = IntField()
    draft = JSONField[dict[str, Any]]()

    class Meta:
        table = "flow_draft_revision"
        ordering = ["-version"]
        unique_together = (("graph", "version"),)


class FlowRunReceipt(TortoiseModel):
    """Retain a trial request independently of rotating logs and draft revisions."""

    key = CharField(max_length=64, unique=True)
    graph_id: int
    graph: ForeignKeyRelation[FlowGraph] = ForeignKeyField(
        "models.FlowGraph", related_name=False, db_index=True
    )
    draft_version = IntField()
    digest = CharField(max_length=64)
    definition = JSONField[dict[str, Any]]()

    class Meta:
        table = "flow_run_receipt"


class FlowLog(TortoiseModel):
    graph_id: int
    graph: ForeignKeyRelation[FlowGraph] = ForeignKeyField(
        "models.FlowGraph", related_name="logs", db_index=True
    )
    bootparams = JSONField[dict[str, Any] | None](null=True)
    retval = JSONField(null=True)
    started_at = DatetimeField()
    ended_at = DatetimeField(null=True)
    node_id = CharField(max_length=64, null=True)
    node_type = CharField(max_length=64, null=True)
    node_data = JSONField[dict[str, Any] | None](null=True)
    input_id = CharField(max_length=64, null=True)
    exc_info = TextField(null=True)

    class Meta:
        table = "flow_log"
        ordering = ["-started_at", "created_at"]

    class PydanticMeta:
        exclude = ("graph", "bootparams", "retval", "node_data", "exc_info")


class FlowJob(TortoiseModel):
    graph_id: int
    graph: ForeignKeyRelation[FlowGraph] = ForeignKeyField(
        "models.FlowGraph", related_name="jobs", db_index=True
    )
    bootparams = JSONField[dict[str, Any] | None](null=True)
    repeatable = BooleanField(default=False)
    recoverable = BooleanField(default=True)
    state = CharEnumField(max_length=16, enum_type=JobState)
    trigger = CharEnumField(max_length=16, enum_type=JobTrigger)
    run_date = DatetimeField(null=True)
    cron_expr = CharField(max_length=255, null=True)
    interval_num = IntField(null=True)
    interval_unit = CharEnumField(max_length=16, enum_type=IntervalUnit, null=True)
    interval_start = DatetimeField(null=True)
    interval_end = DatetimeField(null=True)

    class Meta:
        table = "flow_job"
        ordering = ["-created_at"]

    class PydanticMeta:
        exclude = ("graph",)


class FlowJobReceipt(TortoiseModel):
    """Retain one applied schedule change so retries read its outcome."""

    key = CharField(max_length=64, unique=True)
    action = CharEnumField(max_length=16, enum_type=ScheduleAction)
    # deletion removes the schedule, so these identities are not relations
    job_id = IntField(null=True)
    graph_id = IntField()
    result = JSONField[dict[str, Any]]()

    class Meta:
        table = "flow_job_receipt"


class FlowTrigger(TortoiseModel):
    category = CharEnumField(max_length=16, enum_type=GraphCategory)
    rel_id = IntField()
    priority = IntField()
    asynchronous = BooleanField(default=False)
    graph_id: int
    graph: ForeignKeyRelation[FlowGraph] = ForeignKeyField(
        "models.FlowGraph", related_name="triggers", db_index=True
    )

    class Meta:
        table = "flow_trigger"
        ordering = ["priority"]
        unique_together = (("rel_id", "graph"), ("rel_id", "priority"))


class FlowVariable(TortoiseModel):
    graph_id: int
    graph: ForeignKeyRelation[FlowGraph] = ForeignKeyField(
        "models.FlowGraph", related_name="variables", db_index=True
    )
    key = CharField(max_length=64)
    value = JSONField[JSONType]()
    expires = IntField(null=True)

    class Meta:
        table = "flow_variable"
        unique_together = (("graph", "key"),)


class FlowInstance(TortoiseModel):
    graph_id: int
    graph: ForeignKeyRelation[FlowGraph] = ForeignKeyField(
        "models.FlowGraph", related_name="instances", db_index=True
    )
    definition = JSONField[dict[str, Any]]()
    bootparams = JSONField[dict[str, Any] | None](null=True)
    context = JSONField[dict[str, Any]]()
    repeatable = BooleanField(default=False)
    asynchronous = BooleanField(default=False)
    prev_id = IntField(null=True)
    # relational fields
    footprints: ReverseRelation["FlowFootprint"]

    class Meta:
        table = "flow_instance"


class FlowFootprint(TortoiseModel):
    inst_id: int
    inst: ForeignKeyRelation[FlowInstance] = ForeignKeyField(
        "models.FlowInstance", related_name="footprints", db_index=True
    )
    node_id = CharField(max_length=64)
    node_type = CharField(max_length=64)
    node_data = JSONField[dict[str, Any]]()
    loop_id = CharField(max_length=64, null=True)
    started_at = DatetimeField()
    ended_at = DatetimeField()

    class Meta:
        table = "flow_footprint"


# -------------------- Pydantic Models --------------------
class RepositoryAdd(BaseModel):
    repo: str = Field(min_length=1, max_length=255)


class RepositoryTemplate(BaseModel):
    """Describe the versioned template fields read from a workflow repository."""

    name: str = Field(min_length=1, max_length=64)
    category: GraphCategory
    revision: PositiveInt | NegativeInt
    definition: dict[str, Any] = Field(min_length=1)
    description: str | None = Field(default=None, max_length=255)
    icon: bytes | None = None

    @field_validator("icon", mode="before")
    @classmethod
    def decode_icon(cls, value: Any) -> bytes | None:
        """Decode the optional embedded icon before publishing a template.

        Args:
            value: Image data URL from the template, or `None` for no icon.

        Returns:
            Decoded icon bytes, or `None`.

        Raises:
            ValueError: If the icon has no valid base64 payload.
        """
        if value is None:
            return None
        if not isinstance(value, str) or "," not in value:
            raise ValueError("Expected an encoded icon")
        payload = "".join(value.partition(",")[2].split())
        if not payload:
            raise ValueError("Empty icon")
        return base64.b64decode(payload, validate=True)


class TmplQuery(Pageable):
    repo: str | None = Field(max_length=255, default=None)
    name: str | None = None
    newest: bool | None = None
    category: GraphCategory | None = None


class GraphQuery(Pageable):
    name: str | None = None
    state: GraphState | None = None
    states: list[GraphState] | None = None
    category: GraphCategory | None = None


class GraphBasics(BaseModel, RequestFilesMixin):
    id: PositiveInt | None = None
    name: str = Field(min_length=1, max_length=64)
    description: str | None = Field(max_length=512, default=None)
    icon: str | None = None
    image: File | None = None
    category: GraphCategory | None = None


class GraphUpgrade(BaseModel):
    """Select the replacement template; other template fields are ignored."""

    id: PositiveInt


class GraphPosition(BaseModel):
    """Require finite canvas coordinates."""

    model_config = ConfigDict(extra="forbid", allow_inf_nan=False)

    x: float = 0
    y: float = 0


class GraphNode(BaseModel):
    """Accept editor metadata while requiring a stable node identity and data."""

    model_config = ConfigDict(extra="allow", strict=True, hide_input_in_errors=True)

    __pydantic_extra__: dict[str, JSONType] = Field(init=False)
    id: str = Field(min_length=1, max_length=64)
    type: Literal["node"] = "node"
    position: GraphPosition = Field(default_factory=GraphPosition)
    data: dict[str, JSONType]


class GraphEdge(BaseModel):
    """Require explicit endpoints and registered handles for each connection."""

    model_config = ConfigDict(extra="allow", strict=True, hide_input_in_errors=True)

    __pydantic_extra__: dict[str, JSONType] = Field(init=False)
    id: str = Field(min_length=1, max_length=256)
    source: str = Field(min_length=1, max_length=64)
    target: str = Field(min_length=1, max_length=64)
    sourceHandle: str = Field(min_length=1, max_length=64)
    targetHandle: str = Field(min_length=1, max_length=64)


class GraphDocument(BaseModel):
    """Describe a bounded editor graph without publication or execution state."""

    model_config = ConfigDict(extra="forbid", hide_input_in_errors=True)

    nodes: list[GraphNode] = Field(max_length=500)
    edges: list[GraphEdge] = Field(max_length=2000)


class GraphWrite(GraphDocument):
    """Require the version read by the editor before replacing a draft."""

    draft_version: int = Field(ge=0, strict=True)


class GraphIssue(BaseModel):
    """Locate a validation issue without echoing user content or secrets."""

    code: str
    severity: Literal["error", "warning"] = "error"
    node_id: str | None = None
    field_id: str | None = None
    edge_id: str | None = None


class GraphReadiness(BaseModel):
    """Describe potential entry paths, without predicting runtime success."""

    status: Literal["not_checked", "empty", "invalid", "incomplete", "ready"]
    category: GraphCategory
    scope: Literal["static_entry_paths"] = "static_entry_paths"
    warnings: list[GraphIssue]
    warning_count: int = Field(ge=0)
    omitted_warnings: int = Field(ge=0)


class GraphValidation(BaseModel):
    """Separate structure and field validity from static execution readiness."""

    valid: bool = Field(
        description="Whether no blocking errors remain; warnings may exist."
    )
    issues: list[GraphIssue]
    scope: Literal["structure_and_fields"] = "structure_and_fields"
    executed: Literal[False] = False
    readiness: GraphReadiness


class GraphDraftCreate(BaseModel):
    """Create an editable workflow without publishing or scheduling it."""

    model_config = ConfigDict(extra="forbid", str_strip_whitespace=True)

    name: str = Field(min_length=1, max_length=64)
    description: str | None = Field(default=None, max_length=512)
    category: GraphCategory
    document: GraphDocument


class GraphChange(BaseModel):
    """Describe one reviewable node or edge replacement."""

    kind: Literal["node", "edge"]
    id: str
    before: dict[str, JSONType] | None
    after: dict[str, JSONType] | None
    operation: Literal["add", "remove", "modify"]
    changed_paths: list[str] = Field(
        max_length=32,
        description="Exact JSON Pointers relative to this element; an empty pointer "
        "denotes a whole-element addition or removal. "
        "Transient editor state is ignored.",
    )
    changed_path_count: int = Field(ge=1)
    omitted_changed_paths: int = Field(ge=0)


class GraphPreview(BaseModel):
    """Return the saved base version, graph differences, and validation issues."""

    workflow_id: int
    draft_version: int
    changes: list[GraphChange]
    validation: GraphValidation
    editor_path: str


class GraphImport(BaseModel, RequestFilesMixin):
    zip: File


class GraphRef(BaseModel):
    graph_id: PositiveInt
    asynchronous: bool = False


class JobQuery(Pageable):
    name: str | None = None
    state: JobState | None = None
    trigger: JobTrigger | None = None


class JobUpsert(BaseModel):
    id: PositiveInt | None = None
    graph_id: PositiveInt
    bootparams: dict[str, Any] | None = None
    trigger: JobTrigger
    run_date: FutureDatetime | None = None
    cron_expr: str | None = Field(max_length=255, default=None)
    interval_num: PositiveInt | None = None
    interval_unit: IntervalUnit | None = None
    interval_start: datetime | None = None
    interval_end: FutureDatetime | None = None

    @model_validator(mode="after")
    def validate_trigger_fields(self) -> Self:
        """Require the fields used by the selected schedule trigger.

        Returns:
            Validated job settings.

        Raises:
            ValueError: If required trigger fields or the time range are invalid.
        """
        if self.trigger == JobTrigger.DATE:
            if self.run_date is None:
                raise ValueError("run_date required")
        elif self.trigger == JobTrigger.CRON:
            if self.cron_expr is None:
                raise ValueError("cron_expr required")
            if len(self.cron_expr.split()) != 5:
                raise ValueError("cron_expr must have 5 fields")
        elif self.trigger == JobTrigger.INTERVAL:
            if self.interval_num is None or self.interval_unit is None:
                raise ValueError("interval_num and interval_unit required")
            if (
                self.interval_start is not None
                and self.interval_end is not None
                and self.interval_start >= self.interval_end
            ):
                raise ValueError("interval_start must be before interval_end")
        return self


class ScheduleChange(BaseModel):
    """Describe one schedule change to review against the scheduler's rules.

    `create` names a workflow and a trigger; other actions name `job_id` only.
    `update` keeps omitted settings and an explicit null clears an interval bound.
    """

    model_config = ConfigDict(extra="forbid", hide_input_in_errors=True)

    action: ScheduleAction
    job_id: PositiveInt | None = Field(
        default=None, description="Existing schedule ID, not a workflow ID."
    )
    workflow_id: PositiveInt | None = Field(
        default=None, description="Published schedule workflow; create only."
    )
    trigger: JobTrigger | None = None
    run_date: datetime | None = None
    cron_expr: str | None = Field(
        default=None,
        max_length=255,
        description="Five UTC fields; weekdays as mon-sun names.",
    )
    interval_num: PositiveInt | None = None
    interval_unit: IntervalUnit | None = None
    interval_start: datetime | None = None
    interval_end: datetime | None = None
    bootparams: dict[str, JSONType] | None = Field(
        default=None, description="Startup parameters; create defaults to {}."
    )
    timezone: str | None = Field(
        default=None, max_length=64, description="User's IANA zone; display only."
    )

    @field_validator("run_date", "interval_start", "interval_end")
    @classmethod
    def validate_offset(cls, value: datetime | None) -> datetime | None:
        """Require an explicit offset and store the time in UTC.

        Args:
            value: Requested time.

        Returns:
            The same instant in UTC.

        Raises:
            ValueError: If the time has no UTC offset.
        """
        if value is None:
            return None
        if value.tzinfo is None or value.utcoffset() is None:
            raise ValueError(
                "Times need a UTC offset such as +08:00; ask the user's timezone."
            )
        return value.astimezone(UTC)

    @field_validator("timezone")
    @classmethod
    def validate_timezone(cls, value: str | None) -> str | None:
        """Accept only zones the server can convert.

        Args:
            value: IANA zone name used to display times.

        Returns:
            The validated zone name.

        Raises:
            ValueError: If the zone is unknown.
        """
        if value is not None:
            try:
                ZoneInfo(value)
            except (ValueError, ZoneInfoNotFoundError):
                raise ValueError(
                    "timezone must be an IANA name such as Asia/Shanghai"
                ) from None
        return value

    @model_validator(mode="after")
    def validate_target(self) -> Self:
        """Require the target and settings each action uses.

        Returns:
            Validated change.

        Raises:
            ValueError: If the target or settings do not fit the action.
        """
        if self.action == ScheduleAction.CREATE:
            if self.workflow_id is None or self.job_id is not None:
                raise ValueError("create takes workflow_id, not job_id")
            if self.trigger is None:
                raise ValueError("create requires trigger")
        elif self.job_id is None or self.workflow_id is not None:
            raise ValueError(f"{self.action} takes job_id, not workflow_id")
        elif self.action != ScheduleAction.UPDATE and (
            self.model_fields_set & set(SETTING_FIELDS)
        ):
            raise ValueError(f"{self.action} takes no settings")
        return self


class ScheduleApply(BaseModel):
    """Apply a reviewed schedule change once after the user approves it."""

    model_config = ConfigDict(extra="forbid", hide_input_in_errors=True)

    request_id: UUID = Field(description="request_id returned by the review.")
    change: ScheduleChange = Field(description="The exact reviewed change.")
    revision: str | None = Field(
        default=None,
        max_length=64,
        description="Revision returned by the review; null for create.",
    )
    confirmed: bool = Field(
        default=False,
        description="True only after the user approves this review.",
    )


class IndexerResource(BaseModel):
    rsrc_id: PositiveInt | Annotated[str, Field(min_length=1)]
    rsrc: dict | None = None
    url: str | None = Field(max_length=255, default=None)
