"""Define public MCP tool result schemas."""

from typing import Any, Literal

from pydantic import (
    BaseModel,
    ConfigDict,
    Field,
    PositiveInt,
    RootModel,
    SerializerFunctionWrapHandler,
    field_validator,
    model_serializer,
)

from app.core.dl.driver import DownloadAction, DownloadState
from app.models.ai import AIProtocol, AIProviderPreset
from app.models.download import OfflineDownloadErrorKind, PlanAction, TaskAction
from app.models.flow import (
    GraphCategory,
    GraphRef,
    GraphState,
    IntervalUnit,
    JobState,
    JobTrigger,
    ScheduleAction,
)
from app.models.media import IndexState, Language, LibType, MediaFormat, MediaType
from app.utils.json import JSONType


class Result(BaseModel):
    """Preserve service fields and distinguish omitted keys from explicit nulls."""

    model_config = ConfigDict(extra="allow", hide_input_in_errors=True)

    __pydantic_extra__: dict[str, JSONType] = Field(init=False)

    @model_serializer(mode="wrap")
    def serialize(self, handler: SerializerFunctionWrapHandler) -> dict[str, Any]:
        """Serialize only fields supplied by the business service.

        Args:
            handler: Pydantic serializer for declared and additional JSON fields.

        Returns:
            Original field set, including explicit nulls and service extensions.
        """
        return {
            key: value
            for key, value in handler(self).items()
            if key in self.model_fields_set
        }


class ItemsResult[T](Result):
    """Return an unpaginated collection in the existing `items` object."""

    items: list[T] = Field(description="Records returned by this query.")


class PageResult[T](ItemsResult[T]):
    """Return the total matching count and the requested page of items."""

    total: int = Field(ge=0, description="Total matching records before pagination.")


class ApplyResult(Result):
    """Describe an applied, queued, running, replayed, refused or uncertain change."""

    applied: bool | None = Field(
        description="True once saved, submitted or queued (not completion); null "
        "while running or uncertain and must be inspected rather than repeated."
    )


class PlanOptionsResult(Result):
    """Read published search configuration and safe downloader choices."""

    workflow_id: int
    workflow_name: str
    published: bool
    search: dict[str, JSONType] | None
    only_preview: bool
    downloaders: dict[str, JSONType]
    directories: list[str]
    interval_unit: Literal["hours"]
    timezone: Literal["UTC"]
    defaults: dict[str, JSONType]
    creation_rules: str


class FavoriteSummary(Result):
    """Identify a personal favorite without disclosing source URLs."""

    workflow_id: int
    resource_id: str
    title: str


class FavoritesPage(PageResult[FavoriteSummary]):
    """Describe the requested page and whether another page is available."""

    next_page: int | None


class PersonalPreferences(Result):
    """Describe the dashboard, vibration and homepage settings of one account."""

    homepage: str
    vibration: bool
    recent_reads: bool
    recent_watches: bool
    recent_searches: bool


class FavoriteStateResult(Result):
    """Report a resource's current personal favorite state."""

    workflow_id: int
    resource_id: str
    favorite: bool


class IngestionDiagnosis(Result):
    """Describe the selected subscription, check, or task and its recorded evidence."""

    stage: str
    task_id: int | None = None
    attempt_id: int | None = None
    plan_id: int | None = None
    tasks: list[dict[str, JSONType]] | None = None
    attempts: list[dict[str, JSONType]] | None = None
    targets: list[dict[str, JSONType]] | None = None
    transfer_error: dict[str, JSONType] | None = Field(
        default=None,
        description="Why the last transfer failed, with file names, and whether it "
        "is retried automatically.",
    )
    next_page: int | None = None


class DownloadIndexerInfo(Result):
    """Describe an accessible published search source and its public inputs."""

    workflow_id: int
    name: str
    only_preview: bool
    filters: dict[str, dict[str, JSONType]]


class IndexerSearchResult(Result):
    """Report a bounded published search, including distinct failure states."""

    workflow_id: int
    workflow_name: str
    query: dict[str, JSONType]
    status: Literal[
        "ok", "invalid_input", "invalid_output", "login_required", "timeout", "failed"
    ]


class PlanValidationResult(Result):
    """Describe explicit validation without running the indexer or downloader."""

    valid: bool
    request_id: str
    workflow_id: int
    workflow_name: str
    plan: dict[str, JSONType]
    issues: list[dict[str, str]]
    warnings: list[str]
    first_execution: Literal["scheduled", "queued_after_creation"]
    interval_unit: Literal["hours"]
    timezone: Literal["UTC"]


class PlanCreationResult(Result):
    """Describe creation or field errors and recorded first-attempt facts."""

    created: bool
    workflow_id: int
    workflow_name: str
    plan: dict[str, JSONType]
    plan_id: int | None = None
    replayed: bool = False
    first_execution: dict[str, JSONType] | Literal["scheduled", "queued_after_creation"]


class WorkflowRunResult(Result):
    """Describe a trial run's target, effects, status and separate evidence."""

    workflow_id: int
    executed: bool | None
    status: str


class ScheduleReviewResult(Result):
    """Describe a reviewed schedule change; nothing is saved or registered."""

    valid: bool
    issues: list[dict[str, str]]
    action: ScheduleAction
    job_id: int | None = Field(description="Schedule ID; null for a creation.")
    workflow_id: int = Field(description="Workflow the schedule runs.")
    workflow_name: str
    revision: str | None = Field(
        description="Reviewed schedule revision; pass it back when applying."
    )
    first_run: dict[str, JSONType] = Field(
        description="UTC `estimate` if registered now, its `rule`, and `local` time."
    )


class PlanChangeReviewResult(Result):
    """Describe a reviewed plan update or deletion; nothing is saved."""

    valid: bool
    issues: list[dict[str, str]]
    action: PlanAction
    plan_id: int = Field(description="Plan ID, not its workflow ID.")
    workflow_id: int = Field(description="Indexer the plan searches.")
    workflow_name: str
    revision: str = Field(
        description="Reviewed plan revision; pass it back when applying."
    )
    timing: dict[str, JSONType] = Field(
        description="Scheduling `before`/`after` from stored settings and its "
        "`rule`; never an exact run time."
    )


class WorkspaceFacts(Result):
    """Expose the requested diagnostic topic and observed facts."""

    topic: str


class AdminReviewResult(Result):
    """Identify a frozen administrative proposal and its current outcome."""

    action: str
    status: str
    preview: dict[str, JSONType]


class ReplacementResult(Result):
    """Describe a frozen plan replacement or an existing decision."""

    valid: bool
    plan_id: int
    status: str
    before: dict[str, JSONType]
    after: dict[str, JSONType]
    operation_id: str | None = None
    new_plan_id: int | None = None


class TaskActionReviewResult(Result):
    """Describe a reviewed task action; nothing is performed."""

    valid: bool
    issues: list[dict[str, str]]
    action: TaskAction
    task_id: int = Field(description="Task ID, not a plan, workflow or downloader ID.")
    name: str
    state: DownloadState = Field(description="Stored state when reviewed.")
    actions: list[TaskAction] = Field(
        description="Actions this account may review for the task now."
    )
    dispatch: Literal["immediate", "deferred"] = Field(
        description="`deferred` actions are queued for download synchronization."
    )
    revision: str = Field(
        description="Reviewed task revision; pass it back when applying."
    )
    notes: list[str] = Field(description="Consequences to show before confirming.")


class MediaScanReviewResult(Result):
    """Describe a reviewed library scan; nothing is started."""

    valid: bool
    issues: list[dict[str, str]]
    library_id: int = Field(description="Library ID, not an item ID.")
    library_name: str
    scanning: bool = Field(description="A scan is already running.")
    revision: str = Field(description="Reviewed revision; pass it back when applying.")
    notes: list[str] = Field(description="Effects to show before confirming.")


class MediaRescrapeReviewResult(Result):
    """List metadata candidates or preview one; nothing is saved."""

    valid: bool
    issues: list[dict[str, str]]
    item_id: int = Field(description="Top-level movie or show item ID.")
    library_id: int


class MediaConfigReviewResult(Result):
    """Show a library's ingestion settings or a previewed change; nothing is saved."""

    valid: bool
    issues: list[dict[str, str]]
    library_id: int = Field(description="Library ID, not an item ID.")
    library_name: str
    bindings: list[dict[str, JSONType]] = Field(
        description="Sample of current bindings in execution order; binding_count "
        "is the total and binding_order lists up to 50 IDs."
    )
    revision: str = Field(description="Reviewed revision; pass it back when applying.")
    notes: list[str] = Field(description="Scope and timing to show before confirming.")


class MediaBatchReviewResult(Result):
    """List matching library files, or describe a reviewed batch; nothing changes."""

    library_id: int = Field(description="Library ID, not an item ID.")
    library_name: str
    issues: list[dict[str, str]]
    matched: dict[str, int] = Field(
        description="Everything the selection matched, including blocked matches."
    )
    sample: list[dict[str, JSONType]] = Field(
        description="First matches only; `omitted` counts the rest. Page a "
        "reviewed plan with get_media_batch."
    )


class MediaBatchResult(Result):
    """Describe a stored batch plan, its progress and a page of its entries."""

    id: int
    library_id: int
    state: str = Field(description="`reviewed`, `running` or `finished`.")
    counts: dict[str, int] = Field(
        description="Units done, skipped, failed (`failures`), uncertain and remaining."
    )
    total: int = Field(ge=0, description="Entries matching the status filter.")
    items: list[dict[str, JSONType]] = Field(
        description="Entries in plan order with library-relative paths."
    )


class DownloadTaskResult(Result):
    """Describe a one-time download review, preview or submission."""

    valid: bool | None = None
    created: bool | None = None
    request_id: str | None = None
    download: dict[str, JSONType] | None = None


class LibraryIngestionResult(Result):
    """Describe a library's ordered bindings and compatible ingestion workflows."""

    library_id: int
    library_name: str
    supported: bool
    bindings: list[dict[str, JSONType]]
    binding_count: int
    revision: str
    workflows: list[dict[str, JSONType]]
    unpublished_workflows: list[dict[str, JSONType]]
    scope: str


class PlanListResult(Result):
    """Page accessible plans with applied filters, exact totals and compact facts."""

    filters: dict[str, JSONType]
    total: int = Field(ge=0, description="Permission-filtered plans before paging.")
    page_num: int
    page_size: int
    page_counts: dict[str, int]
    next_page_num: int | None
    interval_unit: Literal["hours"]
    timezone: Literal["UTC"]
    items: list[dict[str, JSONType]]


class RecordResult(Result):
    """Preserve record IDs and timestamps already encoded by the shared JSON utility."""

    id: int = Field(description="Kaloscope record ID, scoped to this resource type.")
    created_at: str | None = Field(
        description="Record creation time in ISO 8601 format; null when unavailable."
    )
    updated_at: str | None = Field(
        description="Last record update in ISO 8601 format; null when unavailable."
    )


class WorkflowResult(RecordResult):
    """Describe workflow metadata and computed execution statistics."""

    name: str
    icon: str | None
    description: str | None
    category: GraphCategory = Field(
        description="Workflow purpose: search indexer, media ingest, or scheduled task."
    )
    revision: int | None = Field(
        description="Saved workflow revision; null when no revision is assigned."
    )
    state: GraphState = Field(
        description="Publication state: `draft` is unpublished, `modified` has "
        "changes to a published workflow, and `published` has no pending draft "
        "changes."
    )
    editable: bool = Field(
        description="Whether the workflow itself allows editing; account permissions "
        "are checked separately."
    )
    tmpl: dict[str, JSONType] | None = Field(
        description="Linked workflow template and repository metadata, without the "
        "template's graph; null when unlinked."
    )
    newest_tmpl: dict[str, JSONType] | None = Field(
        default=None,
        description="Available replacement template; null when no update is found. "
        "Omitted when template updates were not checked.",
    )
    success_rate: float | None = Field(
        description="Fraction of retained runs that completed without node errors, "
        "from 0 to 1. Each start time counts once. Null when no runs are logged."
    )
    average_time: float | None = Field(
        description="Average duration of completed executions in retained logs, in "
        "milliseconds; null when no completed records are available."
    )
    last_exec: str | None = Field(
        description="Latest retained execution start in ISO 8601 format; null when "
        "unknown."
    )
    node_types: list[str] = Field(
        description="Node type identifiers extracted from the saved definition, such "
        "as `ai`; may contain duplicates."
    )
    only_preview: bool = Field(
        description="Whether the published search-start configuration enables preview "
        "only; false when that setting is absent."
    )

    @field_validator("tmpl", "newest_tmpl")
    @classmethod
    def template_metadata(cls, value: dict | None) -> dict | None:
        """Leave out template graphs, which would repeat for every listed workflow.

        Args:
            value: Template with its repository metadata, if any.

        Returns:
            The template without its graph definition.
        """
        if value is None:
            return None
        return {key: item for key, item in value.items() if key != "definition"}


class WorkflowDetails(WorkflowResult):
    """Include saved graphs whose nodes reference their registered types."""

    draft_version: int = Field(
        description="Current draft version required for previews and writes."
    )

    draft: dict[str, JSONType] | None = Field(
        description="Saved editor draft with nodes and edges; `data.$schema` is the "
        "node type to look up with `list_node_types`. Null when no draft is saved. "
        "With `node_ids`, other nodes carry only `id` and `node_type`."
    )
    definition: dict[str, JSONType] | None = Field(
        description="Published graph used for execution, in the same form as `draft`. "
        "Null when it is identical to `draft` (see `definition_matches_draft`) or "
        "nothing is published."
    )
    definition_matches_draft: bool = Field(
        description="Whether a published graph exists and is identical to `draft`, "
        "which is then returned only once."
    )
    logs: list[dict[str, JSONType]] = Field(
        description="Retained execution summaries; use `get_workflow_logs` for "
        "grouped entries with inputs, errors, and return values."
    )


class WorkflowDraftResult(BaseModel):
    """Identify a saved draft without implying that it has been published."""

    workflow_id: int
    draft_version: int
    editor_path: str


class WorkflowDraftVersion(BaseModel):
    """Identify one retained workflow draft."""

    version: int
    created_at: str | None


class NodeResult(Result):
    """Describe a node while preserving field and handle subtype properties."""

    node_type: str = Field(
        description="Stable node type identifier referenced by saved graph schemas."
    )
    name: str = Field(description="Registered Python node class name.")
    description: str = Field(description="English purpose and runtime data contract.")
    icon: str
    group: str = Field(
        description="Designer palette group: `start`, `general`, `control`, or `end`."
    )
    order: int = Field(description="Display order within the palette group, ascending.")
    width: str | None = Field(
        description="Node content width for the designer; null uses the default width."
    )
    fields: list[dict[str, JSONType]] = Field(
        description="Editor field definitions with IDs, field types, defaults, and "
        "constraints. Labels and tooltips may be translation keys."
    )
    handles: list[dict[str, JSONType]] = Field(
        description="Input and output connection handle definitions; their IDs are "
        "referenced by graph edges."
    )
    categories: list[GraphCategory] = Field(
        description="Workflow categories that allow this node; an empty list allows "
        "all."
    )


class NodeTypesResult(RootModel[dict[str, list[NodeResult]]]):
    """Map designer palette groups to node schemas; unmatched queries return `{}`."""


class WorkflowReference(Result):
    """Return one complete, bundled workflow authoring reference."""

    topic: Literal[
        "context",
        "templates",
        "json_indexer",
        "html_indexer",
        "indexer_auth",
        "movie_scraper",
        "tv_scraper",
    ]
    content: str = Field(description="Complete English Markdown reference.")
    nodes: dict[str, list[dict[str, JSONType]]] | None = Field(
        default=None,
        exclude_if=lambda value: value is None,
        description="Optional registered node fields, defaults and connection handles.",
    )
    context: str | None = Field(
        default=None,
        exclude_if=lambda value: value is None,
        description="Shared context-passing rules included with recipe nodes.",
    )


class LogError(Result):
    """Locate one failed node; its saved data and traceback stay behind `log_id`."""

    log_id: PositiveInt = Field(
        description="Pass to `read_workflow_log` with `node_data` or `exc_info`."
    )
    node_id: str | None
    node_type: str | None
    input_handle: str | None
    code: JSONType = Field(description="Node error code, or null when not recorded.")
    message: JSONType = Field(
        description="Short exception details in full; longer ones are marked "
        "`truncated` with the final exception in `preview`."
    )
    at: str = Field(description="When the node failed, in ISO 8601 format.")


class WorkflowRunSummary(Result):
    """Summarize one retained execution without its stored values."""

    run_id: PositiveInt = Field(
        description="Log ID of the run's first entry; read its startup parameters "
        "with `bootparams`."
    )
    started_at: str
    ended_at: str | None
    status: Literal[
        "completed", "completed_with_errors", "failed", "incomplete", "running"
    ] = Field(
        description="`failed` means a node reported an error; the run may still have "
        "an output or be in progress."
    )
    duration_ms: float | None
    error_count: int
    errors: list[LogError] = Field(description="First 5 node errors in order.")
    omitted_errors: int
    omitted_error_ids: list[PositiveInt] | None = Field(
        default=None, description="Log IDs of up to 50 errors not listed in `errors`."
    )
    output_log_id: PositiveInt | None = Field(
        description="Pass to `read_workflow_log` with `retval`; null until the run "
        "completes."
    )
    output_count: int | None = Field(
        description="Items at `output_count_path`; null for other output shapes."
    )
    output_count_path: list[str] | None
    output: JSONType = Field(
        description="Small outputs in full; larger ones are marked `truncated`."
    )
    run_key: str | None = Field(
        default=None, description="Trial run key; omitted for other runs."
    )


class WorkflowLogs(Result):
    """Return retained execution summaries with the newest run first."""

    workflow_id: PositiveInt
    runs: list[WorkflowRunSummary] = Field(
        description="An empty list means no retained executions."
    )
    truncated: bool = Field(description="Whether older retained runs were left out.")
    running_trials: list[str] | None = Field(
        default=None, description="Keys of up to 5 unfinished trial runs."
    )
    omitted_running_trials: int | None = None


class WorkflowLogDetail(Result):
    """Return one page of a value stored in a retained log entry."""

    workflow_id: PositiveInt
    log_id: PositiveInt
    field: str
    path: list[str | int]
    data: JSONType = Field(
        description="Items or characters of the value. Items marked `truncated` "
        "need a longer `path`."
    )
    total: int = Field(description="Items or characters in the whole value.")
    offset: int
    next_offset: int | None = Field(description="Next offset, or null at the end.")


class LibraryTrigger(GraphRef):
    """Extend an existing graph reference with its saved trigger identity."""

    graph_id: PositiveInt = Field(
        description="Bound workflow ID, usable with workflow tools if access is "
        "permitted."
    )
    asynchronous: bool = Field(
        default=False, description="Whether this ingest trigger runs asynchronously."
    )
    id: int = Field(description="Trigger binding ID, distinct from the workflow ID.")
    graph_name: str = Field(description="Display name of the bound ingest workflow.")


class LibraryResult(RecordResult):
    """Describe persisted media library settings."""

    lib_type: LibType = Field(
        description="Library content kind: movies, TV shows, novels, or comics."
    )
    dir: str = Field(description="Library root directory in the server's filesystem.")
    name: str
    language: Language | None = Field(
        description="Preferred library language; null when unset."
    )
    priority: int = Field(description="Library display order; lower values come first.")
    scan_on_startup: bool = Field(
        description="Whether the application scans this library at startup."
    )
    danmaku_server: str | None = Field(
        description="Configured overlay-comment server URL; null when unset."
    )
    danmaku_ttl: int = Field(
        description="Overlay-comment cache lifetime in hours; zero expires immediately."
    )
    rename_template: str | None = Field(
        description="Template used to rename organized media; null when unset."
    )


class LibraryStatus(LibraryResult):
    """Include the current scan status and bound ingest workflows."""

    scanning: bool = Field(
        description="Whether a scan is active or a non-failed reconciliation task is "
        "queued."
    )
    triggers: list[LibraryTrigger] = Field(
        description="Bound ingest workflows in configured trigger order."
    )


class WatchProgress(Result):
    """Describe one retained playback position and its visible video."""

    item_id: int
    library_id: int
    parent_id: int | None
    series_title: str | None
    title: str
    season: int | None
    episode: int | None
    position_seconds: int | None
    percentage: int | None
    updated_at: str | None


class WatchProgressResult(Result):
    """Return one of the caller's matching video positions, if available."""

    enabled: bool = Field(description="Whether this account retains watch history.")
    progress: WatchProgress | None = Field(
        description="Visible match at the requested offset. Null when none was found."
    )


class WatchHistoryPage(Result):
    """Page retained video positions for the authenticated account."""

    enabled: bool = Field(description="Whether this account retains watch history.")
    items: list[WatchProgress] = Field(
        description="Saved positions by most recent update, one per saved video."
    )
    offset: int = Field(description="Number of newer matching records skipped.")
    next_offset: int | None = Field(description="Next offset, or null at the end.")


class MediaResult(RecordResult):
    """Describe indexed media using the existing list and relation field shapes."""

    lib_id: int | None = Field(
        default=None,
        description="Owning library ID; may be omitted when the library relation is "
        "expanded.",
    )
    parent_id: int | None = Field(
        default=None,
        description="Parent media item ID; null for top-level works. May be omitted "
        "when the parent relation is expanded.",
    )
    dir: str = Field(description="Media directory in the server's filesystem.")
    path: str = Field(
        description="Saved file or directory path in the server's filesystem; usable "
        "as the exact `path` filter in `list_media_items`."
    )
    name: str = Field(
        description="Saved file or directory name, independent of metadata title."
    )
    hash: str | None = Field(
        description="Saved media file fingerprint; null when unavailable."
    )
    size: int | None = Field(description="File size in bytes; null when unknown.")
    original: dict[str, JSONType] | None = Field(
        description="Original file information captured when indexed; null when "
        "unavailable. This snapshot may differ from the current file."
    )
    visible: bool = Field(
        description="Whether the indexed item is visible in the library."
    )
    format: MediaFormat | None = Field(
        description="Reading source format, such as EPUB or a comic directory; null "
        "when unspecified or inapplicable."
    )
    index_version: str | None = Field(
        description="Saved source version used by reading-content indexing; null when "
        "unavailable."
    )
    index_state: IndexState | None = Field(
        description="Reading-content index state: pending, ready, empty, or error; "
        "null when not tracked. Separate from metadata read status."
    )
    index_error: str | None = Field(
        description="Reading-content indexing error code; null when none is recorded."
    )
    nfo_path: str | None = Field(
        description="Saved video NFO metadata file path on the server; null when "
        "unavailable."
    )
    nfo_mtime: str | None = Field(
        description="Recorded NFO file modification time in ISO 8601 format; null "
        "when unknown."
    )
    nfo_source: str | None = Field(
        description="Metadata source site recorded from the NFO; null when unknown."
    )
    danmaku_path: str | None = Field(
        description="Overlay-comment file path on the server; null when unavailable."
    )
    danmaku_meta: dict[str, JSONType] | None = Field(
        description="Matched overlay-comment series and episode metadata; null when "
        "unmatched."
    )
    unique_id: str | None = Field(
        description="External metadata identifier; distinct from the Kaloscope item "
        "ID. Null when unknown."
    )
    title: str | None = Field(description="Media display title; null when unavailable.")
    year: int | None = Field(
        description="Release or publication year; null when unknown."
    )
    aired: str | None = Field(
        description="Recorded release or air date; null when unknown."
    )
    season: int | None = Field(
        description="Season number; null when unknown or inapplicable."
    )
    episode: int | None = Field(
        description="Episode number; null when unknown or inapplicable."
    )
    poster: str | None = Field(
        description="Poster or cover image reference; null when unavailable."
    )
    backdrop: str | None = Field(
        description="Backdrop image reference; null when unavailable."
    )
    rating: str | int | float | None = Field(
        description="Metadata rating; stored decimal values may be strings while "
        "detail metadata may use numbers. Null when unknown."
    )


class SeasonCoverage(Result):
    """Describe visible indexed episodes within the observed season bounds."""

    season: PositiveInt
    first_episode: PositiveInt
    last_episode: PositiveInt
    indexed_count: int = Field(description="Distinct positive episode numbers.")
    gap_count: int
    gaps: list[int] = Field(
        description="First 20 unindexed numbers between the observed endpoints."
    )
    multiple_files_count: int
    multiple_files: list[int] = Field(
        description="First 20 episode numbers with more than one visible file."
    )


class SeasonAudit(Result):
    """Compare a TV season with a known length or its observed endpoints."""

    item_id: PositiveInt
    library_id: PositiveInt
    season: PositiveInt
    episode_count: PositiveInt | None = Field(
        description="Caller-supplied total. Null means only internal gaps are checked."
    )
    first_episode: PositiveInt | None
    last_episode: PositiveInt | None
    indexed_count: int = Field(description="Distinct positive episode numbers.")
    outside_count: int = Field(
        description="Distinct indexed numbers above the supplied total."
    )
    unnumbered_files: int = Field(
        description="Files without a positive episode number."
    )
    multiple_files_count: int
    multiple_files: list[int] = Field(
        description="First 20 numbers with multiple visible files, including outliers."
    )
    missing_count: int | None = Field(
        description="Unindexed numbers in the checked range, or null if unknown."
    )
    missing: list[int] = Field(description="Ascending page of missing episode numbers.")
    offset: int
    next_offset: int | None = Field(
        description="Next missing offset or null at the end."
    )


class MediaChild(Result):
    """Describe one visible child without file paths or metadata snapshots."""

    id: int
    lib_id: int
    parent_id: int
    title: str | None
    name: str
    year: int | None
    season: int | None
    episode: int | None
    rating: str | int | float | None


class MediaChildPage(Result):
    """Return one ordered child page and coverage for the represented seasons."""

    item_id: int
    library_id: int
    section: Literal["children"]
    data: list[MediaChild]
    total: int = Field(description="Visible child count after the season filter.")
    offset: int
    next_offset: int | None = Field(description="Next item offset, or null at the end.")
    season_coverage: list[SeasonCoverage] | None = Field(
        default=None,
        description="Whole-season index facts for up to 10 numbered seasons on "
        "this page. The last indexed episode does not establish season length.",
    )
    omitted_seasons_on_page: int | None = None


class MediaDetails(MediaResult):
    """Include current metadata and visible relatives for all supported media kinds."""

    app_path: str = Field(
        description="Relative page that opens this item on a signed-in device."
    )
    lib: LibraryResult = Field(
        description="Settings of the item's owning media library."
    )
    parent: MediaResult | None = Field(
        description="Visible parent item in the same library; null for top-level works."
    )
    children: list[MediaResult] = Field(
        description="First 20 visible direct children in the same library, such as "
        "episodes or chapters, in `list_media_children` order."
    )
    children_total: int = Field(
        description="All visible direct children, including those not in `children`."
    )
    season_coverage: list[SeasonCoverage] | None = Field(
        default=None,
        description="Numbered TV seasons only. The last indexed episode does "
        "not establish the season length.",
    )
    lib_type: LibType = Field(description="Content kind of the owning library.")
    media_type: MediaType = Field(
        description="Viewer content kind, such as video, image, or text."
    )
    metadata: dict[str, JSONType] | None = Field(
        description="Current local NFO, OPF, or ComicInfo metadata, possibly "
        "including fallback values; inspect `metadata_state` and `metadata_issues` "
        "for read problems."
    )
    metadata_state: str = Field(
        description="Current metadata read status: `ready`, `missing`, or `error`. "
        "Fallback fields can still be present when sources are missing or invalid."
    )
    metadata_issues: list[dict[str, JSONType]] = Field(
        description="Metadata source problems with `source`, `error`, and "
        "`invalid_fields`; an empty list means no reported problems."
    )
    role: str | None = Field(
        default=None,
        description="Reading-item role: `book`, `collection`, or `chapter`; omitted "
        "for video items.",
    )
    metadata_task: dict[str, JSONType] | None = Field(
        default=None,
        description="Reading metadata task with `state` (`pending` or `error`) and "
        "nullable `error` code; null when no task exists, omitted for video items.",
    )


class DownloadErrorPage(Result):
    """Describe a character slice of a stored downloader error."""

    data: str
    total: int
    offset: int
    next_offset: int | None


class DownloadTaskDetails(Result):
    """Report one stored task without source URLs, paths or driver settings."""

    id: int
    name: str
    downloader_id: int
    state: DownloadState
    raw_state: str | None
    error_kind: OfflineDownloadErrorKind | None
    error: DownloadErrorPage | None
    percentage: float | None = Field(description="Progress from 0 to 100, if known.")
    completed_size: int | None
    total_size: int | None
    dl_speed: int | None
    up_speed: int | None
    transfer_lib_id: int | None
    completed_at: str | None
    updated_at: str | None
    actions: list[TaskAction] = Field(
        description="Actions available for review. Executing a change still "
        "requires confirmation and a read-write token."
    )


class DownloadResult(RecordResult):
    """Describe the existing download summary without connection or source secrets."""

    name: str
    downloader_id: int = Field(
        description="Configured downloader ID that owns this task."
    )
    state: DownloadState = Field(
        description="Last stored Kaloscope download state, including remote download, "
        "local pulling, and verification phases; not refreshed by this tool."
    )
    raw_state: str | None = Field(
        description="Downloader-specific status before normalization; null when "
        "unavailable."
    )
    error_msg: str | None = Field(
        description="Last stored download error message; null when none is recorded."
    )
    up_speed: int | None = Field(
        description="Last stored upload speed in bytes per second; null when unknown."
    )
    dl_speed: int | None = Field(
        description="Last stored download speed in bytes per second; null when unknown."
    )
    percentage: float | None = Field(
        description="Download progress on a 0 to 100 percentage scale; null when "
        "unknown."
    )
    total_size: int | None = Field(
        description="Total download size in bytes; null when unknown."
    )
    completed_size: int | None = Field(
        description="Downloaded size in bytes; null when unknown."
    )
    completed_at: str | None = Field(
        description="Stored completion time in ISO 8601 format; null when not recorded."
    )
    transfer_lib_id: int | None = Field(
        description="Destination media library ID for organization; null when unset."
    )
    ratio: str = Field(
        description="Formatted download progress, such as '25 MB / 100 MB (25%)'; "
        "empty when sizes are unknown. This is not a torrent share ratio."
    )
    estimate: str = Field(
        description="Formatted download speed with an optional remaining duration; "
        "empty when speed is unknown."
    )
    capabilities: list[DownloadAction] = Field(
        description="Actions supported for this task by its downloader and current "
        "state. review_download_task_action checks pause, resume, retry or "
        "delete (administrators only) before apply_download_task_action."
    )
    error_kind: OfflineDownloadErrorKind | None = Field(
        description="Offline-download failure category; null when no categorized "
        "offline-job error is recorded."
    )


class WorkflowJob(RecordResult):
    """Describe a saved workflow schedule and its current state."""

    graph_id: int = Field(description="Workflow ID executed by this schedule.")
    graph_name: str | None = Field(
        description="Current workflow name; null when the related workflow is "
        "unavailable."
    )
    bootparams: dict[str, JSONType] | None = Field(
        description="Startup parameters passed to each execution; null when unset."
    )
    repeatable: bool = Field(
        description="Whether runs with the same workflow and startup parameters may "
        "execute concurrently; independent of schedule recurrence."
    )
    recoverable: bool = Field(
        description="Whether executions persist progress for recovery after "
        "interruption."
    )
    state: JobState = Field(
        description="Saved schedule state: pending, running, or paused; not the "
        "workflow's publication state."
    )
    trigger: JobTrigger = Field(
        description="Schedule mode: one-time `date`, five-field `cron`, or recurring "
        "`interval`."
    )
    run_date: str | None = Field(
        description="One-time execution date in ISO 8601 format, used by `date` "
        "triggers."
    )
    cron_expr: str | None = Field(
        description="Five-field UTC cron expression used by `cron` triggers."
    )
    interval_num: int | None = Field(
        description="Recurrence interval amount, interpreted with `interval_unit`."
    )
    interval_unit: IntervalUnit | None = Field(
        description="Time unit for `interval_num`, used by `interval` triggers."
    )
    interval_start: str | None = Field(
        description="Optional interval schedule start in ISO 8601 format; null when "
        "unset."
    )
    interval_end: str | None = Field(
        description="Optional interval schedule end in ISO 8601 format; null means no "
        "end date."
    )


class ProviderResult(RecordResult):
    """Describe saved model settings and credential presence without the credential."""

    name: str
    preset: AIProviderPreset | None = Field(
        description="Built-in provider preset; null identifies a custom provider."
    )
    protocol: AIProtocol = Field(description="Configured model API protocol.")
    base_url: str = Field(
        description="Configured API base URL, including any version prefix."
    )
    model_ids: list[str] = Field(
        description="Model IDs saved for this provider; not a live list or proof of "
        "availability."
    )
    enabled: bool = Field(
        description="Whether Kaloscope permits this provider to be used by AI nodes; "
        "does not indicate connection health."
    )
    has_api_key: bool = Field(
        description="Whether an encrypted API key is stored; does not verify "
        "credential validity or connectivity. False can be valid for unauthenticated "
        "local services."
    )
