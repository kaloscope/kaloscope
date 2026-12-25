from datetime import UTC, datetime, timedelta
from enum import StrEnum, auto
from pathlib import PurePosixPath
from typing import Annotated, Any, Self, cast
from uuid import UUID

from pydantic import (
    AfterValidator,
    BaseModel,
    ConfigDict,
    Field,
    FutureDatetime,
    NonNegativeInt,
    PositiveInt,
    field_serializer,
    field_validator,
    model_validator,
)
from pydantic.json_schema import SkipJsonSchema
from sanic.request.form import File
from tortoise.fields import (
    CASCADE,
    SET_NULL,
    BackwardOneToOneRelation,
    BigIntField,
    BooleanField,
    CharEnumField,
    CharField,
    DatetimeField,
    FloatField,
    ForeignKeyField,
    ForeignKeyNullableRelation,
    ForeignKeyRelation,
    IntField,
    JSONField,
    OneToOneField,
    OneToOneRelation,
    ReverseRelation,
    TextField,
)

from app.core.dl.driver import DownloadState
from app.models.base import IDs, Pageable, RequestFilesMixin, TortoiseModel
from app.models.flow import FlowGraph
from app.models.media import MediaLib
from app.utils.datetime import duration
from app.utils.disk import format_bytes

DEFAULT_PLAN_BATCH_LIMIT = 12
DEFAULT_TRANSFER_NAMING = {"sub_pattern": "^(.+/)?", "sub_repl": "{{title}}/"}


# -------------------- Enumerations --------------------
class TransferMethod(StrEnum):
    """Place completed files in a library."""

    HARDLINK = auto()
    SYMLINK = auto()
    MOVE = auto()
    COPY = auto()


class PlanAction(StrEnum):
    """Change an existing download plan.

    `update`: Replace the given editor settings; omitted settings keep their values.
    `delete`: Remove the plan and its deduplication history; tasks stay.
    """

    UPDATE = auto()
    DELETE = auto()


class TaskAction(StrEnum):
    """Control one existing download task.

    `pause`: Stop transferring until resumed.
    `resume`: Continue a paused task.
    `retry`: Restart a failed task from its failed stage; nothing new is submitted.
    `delete`: Remove the task; downloaded files stay unless `delete_files`.
    """

    PAUSE = auto()
    RESUME = auto()
    RETRY = auto()
    DELETE = auto()


class OfflineDownloadErrorKind(StrEnum):
    """Classify stored OpenList failures and uncertain submissions.

    `submit_unknown`: Submission outcome is unconfirmed; avoid duplicate submissions.
    `instance_auth`: OpenList instance authentication or authorization failed.
    `instance_rate_limit`: The instance rejected requests due to rate limits.
    `instance_transient`: The instance encountered a temporary service failure.
    `remote_task_missing`: A previously tracked remote task cannot be found.
    `remote_failed`: The remote offline download failed.
    `transfer_failed`: A remote storage transfer failed.
    `manifest_invalid`: The remote file manifest is invalid.
    `direct_link_unavailable`: A usable direct file URL could not be obtained.
    `local_path_invalid`: The local destination path is invalid.
    `local_file_conflict`: An existing local file conflicts with the download.
    `pull_failed`: Transferring remote files to local storage failed.
    `verify_failed`: Local files failed final verification.
    `cleanup_failed`: Remote cleanup failed after local transfer.

    These describe download jobs, not failures to query their status.
    """

    SUBMIT_UNKNOWN = auto()
    INSTANCE_AUTH = auto()
    INSTANCE_RATE_LIMIT = auto()
    INSTANCE_TRANSIENT = auto()
    REMOTE_TASK_MISSING = auto()
    REMOTE_FAILED = auto()
    TRANSFER_FAILED = auto()
    MANIFEST_INVALID = auto()
    DIRECT_LINK_UNAVAILABLE = auto()
    LOCAL_PATH_INVALID = auto()
    LOCAL_FILE_CONFLICT = auto()
    PULL_FAILED = auto()
    VERIFY_FAILED = auto()
    CLEANUP_FAILED = auto()


class TransferErrorKind(StrEnum):
    """Classify why a completed download is not in its media library.

    `source_missing`: Neither the downloaded file nor its library copy exists.
    `destination_exists`: Another file or folder already uses the destination.
    `invalid_rename_rule`: The task's rename rule cannot be applied.
    `duplicate_names`: The rename rule gives several files the same name.
    `invalid_destination`: The library cannot accept or index the destination.
    `no_space`: The target disk or quota is full.
    `permission_denied`: The service may not read the source or write the target.
    `read_only`: The target file system is mounted read-only.
    `name_too_long`: The target file system rejects the length of the name.
    `link_refused`: The file system or system policy does not allow this link.
    `organize_pending`: An unfinished organization of the library must end first.
    `io_error`: Another file system error, named by its `errno` symbol.
    `internal_error`: An unexpected error; the service log has the details.
    """

    SOURCE_MISSING = auto()
    DESTINATION_EXISTS = auto()
    INVALID_RENAME_RULE = auto()
    DUPLICATE_NAMES = auto()
    INVALID_DESTINATION = auto()
    NO_SPACE = auto()
    PERMISSION_DENIED = auto()
    READ_ONLY = auto()
    NAME_TOO_LONG = auto()
    LINK_REFUSED = auto()
    ORGANIZE_PENDING = auto()
    IO_ERROR = auto()
    INTERNAL_ERROR = auto()


# -------------------- ORM Models --------------------
class Downloader(TortoiseModel):
    preset = CharField(max_length=16, null=True)
    config = TextField()
    name = CharField(max_length=64, unique=True)
    host = CharField(max_length=255, null=True)
    port = IntField(null=True)
    version = CharField(max_length=32, null=True)
    priority = IntField(unique=True)
    # relational fields
    plans: ReverseRelation["DownloadPlan"]
    tasks: ReverseRelation["DownloadTask"]

    class Meta:
        table = "downloader"
        ordering = ["priority"]

    class PydanticMeta:
        exclude = ("plans", "tasks")


class DownloadDir(TortoiseModel):
    path = CharField(max_length=4096, unique=True)
    last_used = DatetimeField()

    class Meta:
        table = "download_dir"
        ordering = ["-last_used"]


class DownloadPlan(TortoiseModel):
    # durable creation receipt; existing plans keep their original scheduling behavior
    creation_key = CharField(max_length=64, unique=True, null=True)
    creation_receipt = JSONField[dict[str, Any] | None](null=True)
    replacement_due = DatetimeField(null=True)
    graph_id: int
    graph: ForeignKeyRelation[FlowGraph] = ForeignKeyField(
        "models.FlowGraph", related_name="plans", db_index=True
    )
    downloader_id: int
    downloader: ForeignKeyRelation[Downloader] = ForeignKeyField(
        "models.Downloader", related_name="plans", db_index=True
    )
    dir = CharField(max_length=4096)
    keyword = CharField(max_length=4096)
    filters = JSONField[dict[str, Any] | None](null=True)
    interval_num = IntField(default=1)
    interval_start = DatetimeField(null=True)
    interval_end = DatetimeField(null=True)
    batch_limit = IntField(default=DEFAULT_PLAN_BATCH_LIMIT)
    total_limit = IntField(null=True)
    total_count = IntField(default=0)
    last_exec = DatetimeField(null=True)
    transfer_lib_id: int | None
    transfer_lib: ForeignKeyNullableRelation[MediaLib] = ForeignKeyField(
        "models.MediaLib",
        related_name="plans",
        db_index=True,
        null=True,
        on_delete=SET_NULL,
    )
    transfer_method = CharEnumField(max_length=16, enum_type=TransferMethod, null=True)
    sub_pattern = CharField(max_length=4096, null=True)
    sub_repl = CharField(max_length=4096, null=True)
    # relational fields
    histories: ReverseRelation["DownloadPlanHistory"]

    def revised_first_due(
        self, interval: int, start: datetime | None
    ) -> datetime | None:
        """Compute a pending replacement's first check under edited timing.

        Args:
            interval: Proposed interval in hours.
            start: Earliest eligible check time, with naive editor values in UTC.

        Returns:
            The preserved or revised first-check time, or `None` for a regular plan.
        """
        if start is not None and start.tzinfo is None:
            start = start.replace(tzinfo=UTC)
        if self.replacement_due is None or (
            interval == self.interval_num and start == self.interval_start
        ):
            return self.replacement_due
        due = (self.last_exec or self.created_at) + timedelta(hours=interval)
        return max(start, due) if start else due

    def inactive(self) -> bool:
        """Check whether the plan is currently inactive.

        Returns:
            `True` when scheduling limits prevent execution, otherwise `False`.
        """
        now = datetime.now(UTC)
        if self.interval_start is not None and now < self.interval_start:
            return True
        if self.interval_end is not None and now > self.interval_end:
            return True
        return self.total_limit is not None and self.total_count >= self.total_limit

    def schedule_state(self, published: bool) -> str:
        """Name the stored setting that currently allows or blocks scheduling.

        Args:
            published: Whether the plan's indexer is published rather than a draft.

        Returns:
            `ended` or `limit_reached` when no further attempts are due,
            `not_started` or `indexer_unpublished` while scheduling waits, otherwise
            `active`. This describes configuration, not whether an attempt ran.
        """
        now = datetime.now(UTC)
        if self.interval_end is not None and now > self.interval_end:
            return "ended"
        if self.total_limit is not None and self.total_count >= self.total_limit:
            return "limit_reached"
        if self.interval_start is not None and now < self.interval_start:
            return "not_started"
        return "active" if published else "indexer_unpublished"

    class Meta:
        table = "download_plan"
        ordering = ["-created_at"]

    class PydanticMeta:
        exclude = (
            "graph",
            "downloader",
            "transfer_lib",
            "histories",
            "creation_key",
            "creation_receipt",
            "replacement_due",
        )
        computed = ("inactive",)


class DownloadPlanAttempt(TortoiseModel):
    """Keep the search and submission evidence of one subscription check."""

    plan_id = IntField(db_index=True)
    workflow_id = IntField()
    status = CharField(max_length=16, default="started")
    results_seen = IntField(default=0)
    submitted = IntField(default=0)
    errors = IntField(default=0)
    uncertain = IntField(default=0)

    def outcome_status(self) -> str:
        """Return the coarse status used by existing diagnostics clients.

        Returns:
            The recorded state with detailed error causes grouped under `failed`.
        """
        return (
            "failed"
            if self.status in {"search_failed", "submit_failed", "invalid_link"}
            else self.status
        )

    def stage(self, *, detailed: bool = True) -> str:
        """Describe what the recorded check actually established.

        Args:
            detailed: Include specific failure causes instead of the legacy stage.

        Returns:
            The recorded cause or the outcome derived from search and submission.
        """
        if self.status == "started":
            return "completion_unknown"
        if self.status != "completed":
            return self.status if detailed else self.outcome_status()
        if self.submitted:
            return "tasks_submitted"
        return "no_new_tasks" if self.results_seen else "no_search_results"

    class Meta:
        table = "download_plan_attempt"


class DownloadPlanCreation(TortoiseModel):
    """Keep the account-scoped creation key after a subscription is removed."""

    key = CharField(max_length=64, unique=True)
    digest = CharField(max_length=64)
    plan_id = IntField()

    class Meta:
        table = "download_plan_creation"


class ReplacementDecision(BaseModel):
    """Bind a browser decision to the exact frozen review."""

    model_config = ConfigDict(extra="forbid", strict=True)
    digest: str = Field(pattern=r"^[a-f0-9]{64}$")
    approve: bool


class DownloadPlanReplacement(TortoiseModel):
    """Bind a replacement decision to the exact stored review and account."""

    operation_id = CharField(max_length=36, unique=True)
    owner_id = IntField(db_index=True)
    plan_id = IntField(db_index=True)
    digest = CharField(max_length=64)
    preview = JSONField()
    status = CharField(max_length=16, default="pending", db_index=True)
    expires_at = DatetimeField()
    decided_at = DatetimeField(null=True)
    new_plan_id = IntField(null=True)
    first_execution = JSONField(null=True)

    class Meta:
        table = "download_plan_replacement"


class DownloadPlanDispatch(TortoiseModel):
    """Track one in-flight plan submission until its effects can be verified."""

    key = CharField(max_length=64, unique=True)
    plan_id = IntField(db_index=True)
    info_hash = CharField(max_length=40, null=True)
    info_hash_v2 = CharField(max_length=68, null=True)
    counted = BooleanField(default=False)
    task_id = IntField(null=True)

    class Meta:
        table = "download_plan_dispatch"


class DownloadPlanHistory(TortoiseModel):
    plan_id: int
    plan: ForeignKeyRelation[DownloadPlan] = ForeignKeyField(
        "models.DownloadPlan", related_name="histories", db_index=True
    )
    info_hash = CharField(max_length=40, null=True)
    info_hash_v2 = CharField(max_length=68, null=True)

    class Meta:
        table = "download_plan_history"
        indexes = (
            ("plan_id", "info_hash"),
            ("plan_id", "info_hash_v2"),
        )


class DownloadPlanReceipt(TortoiseModel):
    """Retain one applied plan change so retries read its outcome."""

    key = CharField(max_length=64, unique=True)
    action = CharEnumField(max_length=16, enum_type=PlanAction)
    # deletion removes the plan, so these identities are not relations
    plan_id = IntField()
    graph_id = IntField()
    result = JSONField[dict[str, Any]]()

    class Meta:
        table = "download_plan_receipt"


class DownloadTaskReceipt(TortoiseModel):
    """Claim one confirmed task action so retries never dispatch it again."""

    key = CharField(max_length=64, unique=True)
    action = CharEnumField(max_length=16, enum_type=TaskAction)
    # deletion removes the task, so its ID is not a relation
    task_id = IntField()
    # null while dispatching; a claim without an outcome may have reached the driver
    result = JSONField[dict[str, Any] | None](null=True)

    class Meta:
        table = "download_task_receipt"


class DownloadTaskCreation(TortoiseModel):
    """Retain the reviewed submission identity when its download task is removed."""

    key = CharField(max_length=64, unique=True)
    digest = CharField(max_length=64)
    task_id = IntField()

    class Meta:
        table = "download_task_creation"

    def removed_result(self) -> dict[str, Any]:
        """Describe a previously submitted task that has since been removed.

        Returns:
            The original task ID and an explicit result for safe replays.
        """
        return {
            "created": False,
            "replayed": True,
            "outcome": "absent",
            "task_id": self.task_id,
            "message": "This request already submitted a task that was later "
            "removed. Review a new request to download again.",
        }


class DownloadTask(TortoiseModel):
    downloader_id: int
    downloader: ForeignKeyRelation[Downloader] = ForeignKeyField(
        "models.Downloader", related_name="tasks", db_index=True
    )
    dir = CharField(max_length=4096)
    name = CharField(max_length=255)
    unique_id = CharField(max_length=255, db_index=True, null=True)
    info_hash = CharField(max_length=40, unique=True, null=True)
    info_hash_v2 = CharField(max_length=68, unique=True, null=True)
    magnet_link = TextField(null=True)
    state = CharEnumField(max_length=16, enum_type=DownloadState)
    raw_state = CharField(max_length=32, null=True)
    error_msg: str | None = TextField(null=True)
    up_speed = BigIntField(null=True)
    dl_speed = BigIntField(null=True)
    percentage = FloatField(null=True)
    total_size = BigIntField(null=True)
    completed_size = BigIntField(null=True)
    completed_at = DatetimeField(null=True)
    files = JSONField[list[str] | None](null=True)
    transfer_lib_id: int | None
    transfer_lib: ForeignKeyNullableRelation[MediaLib] = ForeignKeyField(
        "models.MediaLib",
        related_name="tasks",
        db_index=True,
        null=True,
        on_delete=SET_NULL,
    )
    transfer_method = CharEnumField(max_length=16, enum_type=TransferMethod, null=True)
    sub_pattern = CharField(max_length=4096, null=True)
    sub_repl = CharField(max_length=4096, null=True)
    transfer_targets = JSONField[dict[str, str] | None](null=True)
    transfer_pending = BooleanField(default=False, db_default=False)
    last_transfer_failed = BooleanField(null=True)
    # reasons for `last_transfer_failed`; null after success and for older failures
    transfer_error = JSONField[dict[str, Any] | None](null=True)
    plan_attempt_id = IntField(null=True, db_index=True)
    # durable identity of a confirmed one-time request; other tasks keep null
    creation_key = CharField(max_length=64, unique=True, null=True)
    creation_receipt = JSONField[dict[str, Any] | None](null=True)
    offline_job: BackwardOneToOneRelation["OfflineDownloadJob"]

    def ratio(self) -> str:
        """Calculate the ratio of completed size to total size.

        Returns:
            Formatted byte ratio and optional percentage.
        """
        size = ""
        if self.completed_size is None or self.total_size is None:
            return size
        size = f"{format_bytes(self.completed_size)} / {format_bytes(self.total_size)}"
        if self.percentage is None:
            return size
        percentage = f"{round(self.percentage)}%"
        return f"{size} ({percentage})"

    def estimate(self) -> str:
        """Estimate the download speed and time remaining.

        Returns:
            Formatted speed and optional remaining duration.
        """
        speed = ""
        if self.dl_speed is None:
            return speed
        speed = format_bytes(self.dl_speed) + "/s"
        if not self.dl_speed or not self.completed_size or not self.total_size:
            return speed
        eta = duration(
            (self.total_size - self.completed_size) / self.dl_speed, unit="seconds"
        )
        return f"{speed} ({eta})"

    class Meta:
        table = "download_task"
        ordering = ["-created_at"]
        indexes = (("state", "created_at"),)

    class PydanticMeta:
        exclude = (
            "downloader",
            "transfer_lib",
            "offline_job",
            "transfer_targets",
            "transfer_pending",
            "last_transfer_failed",
            "transfer_error",
            "plan_attempt_id",
            "creation_key",
            "creation_receipt",
        )
        computed = ("ratio", "estimate")


class OfflineDownloadJob(TortoiseModel):
    download_id: int
    download: OneToOneRelation[DownloadTask] = OneToOneField(
        "models.DownloadTask",
        related_name="offline_job",
        on_delete=CASCADE,
    )
    job_uuid = CharField(max_length=32, unique=True)
    source_fingerprint = CharField(max_length=64)
    remote_dir = CharField(max_length=4096, unique=True)
    manifest = JSONField[list[dict[str, Any]] | None](null=True)
    manifest_fingerprint = CharField(max_length=64, null=True)
    manifest_changed_at = DatetimeField(null=True)
    next_poll_at = DatetimeField(null=True, db_index=True)
    completion_due_at = DatetimeField(null=True)
    delete_due_at = DatetimeField(null=True, db_index=True)
    delete_local = BooleanField(default=False, db_default=False)
    unchanged_count = IntField(default=0)
    retry_count = IntField(default=0)
    # preserve the nullable value annotation missing from `CharEnumField` overloads
    last_error_kind: OfflineDownloadErrorKind | None = cast(
        OfflineDownloadErrorKind | None,
        CharEnumField(max_length=32, enum_type=OfflineDownloadErrorKind, null=True),
    )

    class Meta:
        table = "offline_download_job"

    class PydanticMeta:
        exclude = ("download",)


# -------------------- Pydantic Models --------------------
class DownloaderUpsert(BaseModel):
    id: PositiveInt | None = None
    preset: str | None = Field(max_length=16, default=None)
    config: str


class DownloadQuery(Pageable):
    downloader_id: NonNegativeInt | None = None
    name: str | None = None
    state: DownloadState | None = None
    states: list[DownloadState] | None = None


class DownloadAdd(BaseModel, RequestFilesMixin):
    downloader_id: PositiveInt
    dir: str = Field(min_length=1, max_length=4096)
    link: str | None = Field(pattern=r"^[^\n]*$", default=None)
    torrent: File | None = None
    pause: bool = False
    transfer_lib_id: PositiveInt | None = None
    transfer_method: TransferMethod | None = None
    sub_pattern: str | None = Field(max_length=4096, default=None)
    sub_repl: str | None = Field(max_length=4096, default=None)

    @model_validator(mode="after")
    def check_link_or_torrent(self) -> Self:
        """Require at least one download source.

        Returns:
            Validated submission model.

        Raises:
            ValueError: If both the link and torrent are absent.
        """
        link = self.link.strip() if self.link else None
        if not link and not self.torrent:
            raise ValueError("either link or torrent must be provided")
        return self

    @field_serializer("torrent")
    def serialize_torrent(self, torrent: File | None) -> tuple | None:
        """Convert a torrent upload to an HTTP multipart file tuple.

        Args:
            torrent: Uploaded torrent, or `None` when absent.

        Returns:
            File name, contents and media type, or `None` when absent.
        """
        if torrent:
            # convert to `HTTPX` multipart file encoding
            # https://www.python-httpx.org/advanced/clients/#multipart-file-encoding
            return (torrent.name, torrent.body, torrent.type)
        return None


class DownloadTaskIDs(IDs):
    """Request per-task outcomes even when submitting just one task."""

    report: bool = False


class DownloadDel(DownloadTaskIDs):
    local: bool = False


class DownloadStats(BaseModel):
    downloading: int = 0
    completed: int = 0
    up_speed: int = 0
    dl_speed: int = 0

    @field_serializer("downloading", "completed")
    def serialize_count(self, count: int) -> str:
        return f" ({count})" if count else ""

    @field_serializer("up_speed", "dl_speed")
    def serialize_speed(self, speed: int) -> str:
        return format_bytes(speed)


class DownloadPlanQuery(Pageable):
    graph_id: NonNegativeInt | None = None
    keyword: str | None = None


class DownloadPlanUpsert(BaseModel):
    id: PositiveInt | None = None
    graph_id: PositiveInt
    downloader_id: PositiveInt
    dir: str = Field(min_length=1, max_length=4096)
    keyword: str = Field(max_length=4096)
    filters: dict[str, Any] | None = None
    interval_num: PositiveInt
    interval_start: datetime | None = None
    interval_end: FutureDatetime | None = None
    batch_limit: PositiveInt
    total_limit: PositiveInt | None = None
    transfer_lib_id: PositiveInt | None = None
    transfer_method: TransferMethod | None = None
    sub_pattern: str | None = Field(max_length=4096, default=None)
    sub_repl: str | None = Field(max_length=4096, default=None)

    @model_validator(mode="after")
    def validate_interval_fields(self) -> Self:
        """Require the plan start time to precede its end time.

        Returns:
            Validated plan settings.

        Raises:
            ValueError: If the configured time range is empty or reversed.
        """
        if (
            self.interval_start is not None
            and self.interval_end is not None
            and (self.interval_start.tzinfo is None)
            == (self.interval_end.tzinfo is None)
            and self.interval_start >= self.interval_end
        ):
            raise ValueError("interval_start must be before interval_end")
        return self


class DownloadPlanSettings(DownloadPlanUpsert):
    """Describe a new plan using the existing editor's fields.

    Expiry is checked when creating, after looking up an idempotent replay, so an
    old request can still recover a previously created plan.
    """

    model_config = ConfigDict(extra="forbid", hide_input_in_errors=True)
    id: None = None
    interval_end: datetime | None = None
    batch_limit: PositiveInt = DEFAULT_PLAN_BATCH_LIMIT


def _check_samples(samples: list[str] | None) -> list[str] | None:
    """Bound illustrative transfer names to a few short relative paths.

    Args:
        samples: File names to preview, or `None`.

    Returns:
        The unchanged samples.

    Raises:
        ValueError: If there are more than 8, or one is empty, longer than 512
            characters, absolute or contains `..`.
    """
    if samples is None:
        return None
    if len(samples) > 8:
        raise ValueError("Supply at most 8 transfer samples")
    for sample in samples:
        path = PurePosixPath(sample)
        if not sample or len(sample) > 512 or path.is_absolute() or ".." in path.parts:
            raise ValueError("Transfer samples are relative paths up to 512 characters")
    return samples


TransferSamples = Annotated[
    list[str] | None,
    AfterValidator(_check_samples),
    Field(description="Example file names to preview."),
]


class DownloadPlanCheck(BaseModel):
    """Check explicit plan settings and an optional search-result fixture."""

    model_config = ConfigDict(extra="forbid", hide_input_in_errors=True)
    plan: DownloadPlanSettings
    sample: dict[str, Any] | None = Field(
        default=None,
        description="Optional page-1 search result; page_size=batch_limit.",
    )
    ingest_workflow_id: PositiveInt | None = Field(
        default=None,
        description="Ingestion workflow for the transfer library.",
    )
    transfer_samples: TransferSamples = None

    @model_validator(mode="after")
    def bound_input(self) -> Self:
        """Bound settings and fixtures before processing them.

        Returns:
            The validated request.

        Raises:
            ValueError: If the input exceeds 32 KiB.
        """
        from app.utils.json import dumps

        if len(dumps(self.model_dump(mode="json"))) > 32768:
            raise ValueError("Plan input exceeds 32 KiB")
        return self


class IngestionBinding(BaseModel):
    """Identify a reviewed ingestion binding for the transfer library."""

    model_config = ConfigDict(extra="forbid", hide_input_in_errors=True)
    workflow_id: PositiveInt = Field(description="Reviewed ingestion workflow ID.")
    revision: str = Field(
        max_length=64, description="Binding `revision` returned by validation."
    )


class DownloadPlanCreate(BaseModel):
    """Create once using a stable client request ID; active plans run promptly."""

    model_config = ConfigDict(extra="forbid", hide_input_in_errors=True)
    request_id: UUID
    plan: DownloadPlanSettings
    # accept old editor payloads without advertising or honoring the override
    separate_plan: SkipJsonSchema[bool] = Field(default=False, exclude=True)
    ingestion: IngestionBinding | None = Field(
        default=None,
        description="Validation's ingestion review; binds it before creating.",
    )
    confirmed: bool = Field(
        default=False,
        description="True only after the user approves these final settings.",
    )


# editor settings a plan change may replace; the plan's indexer stays fixed
PLAN_SETTINGS = (
    "downloader_id",
    "dir",
    "keyword",
    "filters",
    "interval_num",
    "interval_start",
    "interval_end",
    "batch_limit",
    "total_limit",
    "transfer_lib_id",
    "transfer_method",
    "sub_pattern",
    "sub_repl",
)


class DownloadPlanChange(BaseModel):
    """Update or delete one existing plan; omitted settings keep their values."""

    model_config = ConfigDict(extra="forbid", hide_input_in_errors=True)
    action: PlanAction
    plan_id: PositiveInt = Field(description="Plan ID, not a workflow ID.")
    downloader_id: PositiveInt | None = None
    dir: str | None = Field(default=None, min_length=1, max_length=4096)
    keyword: str | None = Field(default=None, max_length=4096)
    filters: dict[str, Any] | None = None
    interval_num: PositiveInt | None = None
    interval_start: datetime | None = None
    interval_end: datetime | None = None
    batch_limit: PositiveInt | None = None
    total_limit: PositiveInt | None = None
    transfer_lib_id: PositiveInt | None = None
    transfer_method: TransferMethod | None = None
    sub_pattern: str | None = Field(default=None, max_length=4096)
    sub_repl: str | None = Field(default=None, max_length=4096)

    @field_validator("interval_start", "interval_end")
    @classmethod
    def normalize_time(cls, value: datetime | None) -> datetime | None:
        """Store offset times in UTC so equal instants review identically.

        Args:
            value: Requested time; naive values are reported by the review.

        Returns:
            The same instant in UTC, or the unchanged naive or missing value.
        """
        return value.astimezone(UTC) if value and value.tzinfo else value

    @model_validator(mode="after")
    def validate_action(self) -> Self:
        """Keep deletion free of settings.

        Returns:
            The validated change.

        Raises:
            ValueError: If a deletion also supplies settings.
        """
        if self.action == PlanAction.DELETE and self.model_fields_set - {
            "action",
            "plan_id",
        }:
            raise ValueError("delete takes only plan_id")
        return self


class PlanReviewDecision(BaseModel):
    """Bind a browser decision to the exact stored assistant review."""

    model_config = ConfigDict(extra="forbid")
    request_id: UUID
    approve: bool = Field(strict=True)


class DownloadPlanApply(BaseModel):
    """Apply one reviewed plan change; repeat the same request to read its outcome."""

    model_config = ConfigDict(extra="forbid", hide_input_in_errors=True)
    request_id: UUID
    change: DownloadPlanChange
    revision: str = Field(max_length=64, description="Reviewed plan revision.")
    confirmed: bool = Field(
        default=False,
        description="True only after the user approves this review.",
    )


class DownloadTaskAction(BaseModel):
    """Choose one action on one existing download task."""

    model_config = ConfigDict(extra="forbid", hide_input_in_errors=True)
    task_id: PositiveInt = Field(
        description="Task ID, not a plan, workflow or downloader ID."
    )
    action: TaskAction
    delete_files: bool = Field(
        default=False,
        description="Delete only: also delete downloaded files, on explicit request.",
    )

    @model_validator(mode="after")
    def validate_files(self) -> Self:
        """Keep the file option on deletions.

        Returns:
            The validated action.

        Raises:
            ValueError: If another action asks to delete files.
        """
        if self.delete_files and self.action != TaskAction.DELETE:
            raise ValueError("delete_files applies only to delete")
        return self


class DownloadTaskActionApply(BaseModel):
    """Apply one reviewed task action; repeat the same request to read its outcome."""

    model_config = ConfigDict(extra="forbid", hide_input_in_errors=True)
    request_id: UUID
    change: DownloadTaskAction
    revision: str = Field(max_length=64, description="Reviewed task revision.")
    confirmed: bool = Field(
        default=False,
        description="True only after the user approves this review.",
    )


class DownloadSelection(BaseModel):
    """Identify one reviewed search result without exposing its link."""

    model_config = ConfigDict(extra="forbid", hide_input_in_errors=True)
    workflow_id: PositiveInt = Field(description="Indexer that returned the result.")
    resource_id: str = Field(min_length=1, max_length=256)
    source: str = Field(
        max_length=16384, description="Sealed `source` from search_indexer."
    )


class DownloadTaskSettings(BaseModel):
    """Describe one selected result and where its download should go."""

    model_config = ConfigDict(extra="forbid", hide_input_in_errors=True)
    resource: DownloadSelection
    downloader_id: PositiveInt
    dir: str = Field(min_length=1, max_length=4096)
    transfer_lib_id: PositiveInt | None = None
    transfer_method: TransferMethod | None = None
    sub_pattern: str | None = Field(max_length=4096, default=None)
    sub_repl: str | None = Field(max_length=4096, default=None)


class DownloadTaskCheck(DownloadTaskSettings):
    """Check one selected result and its settings without submitting it."""

    ingest_workflow_id: PositiveInt | None = Field(
        default=None,
        description="Ingestion workflow for the transfer library.",
    )
    transfer_samples: TransferSamples = None


class DownloadTaskCreate(DownloadTaskSettings):
    """Submit one reviewed result once using a stable client request ID."""

    request_id: UUID
    info_hash: str = Field(
        min_length=1,
        max_length=68,
        description="Content hash returned by validate_download_task.",
    )
    ingestion: IngestionBinding | None = Field(
        default=None,
        description="Validation's ingestion review; binds it before submitting.",
    )
    confirmed: bool = Field(
        default=False,
        description="True only after the user approves this result and settings.",
    )


class IndexerSearch(BaseModel):
    """Search one selected published indexer without submitting downloads."""

    model_config = ConfigDict(extra="forbid", hide_input_in_errors=True)
    workflow_id: PositiveInt
    keyword: str = Field(max_length=4096)
    filters: dict[str, Any] | None = None
    page_num: PositiveInt = 1
    page_size: int = Field(default=5, ge=1, le=20)
    sources: bool = Field(
        default=False, description="Add sealed sources for one-time downloads."
    )

    @model_validator(mode="after")
    def bound_input(self) -> Self:
        """Bound the explicit search inputs.

        Returns:
            The validated search request.

        Raises:
            ValueError: If the request exceeds 8 KiB.
        """
        from app.utils.json import dumps

        if len(dumps(self.model_dump(mode="json"))) > 8192:
            raise ValueError("Search input exceeds 8 KiB")
        return self
