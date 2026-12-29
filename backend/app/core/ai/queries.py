"""Project workflow, media, and download records into bounded assistant facts."""

import re
from bisect import bisect_right
from collections import Counter, defaultdict
from itertools import chain
from typing import Any, Literal

from sanic import Sanic

from app.core.ai.documents import graph_summary, value_summary
from app.core.dl.access import ADMIN_PREVIEW
from app.core.dl.driver import DownloadState
from app.core.exceptions import BadRequestException, NotFoundException
from app.core.flow.outputs import check_output
from app.core.media.watcher import LibWatcher
from app.models.download import (
    Downloader,
    DownloadPlanQuery,
    DownloadQuery,
    DownloadTask,
)
from app.models.flow import (
    TIMING_FIELDS,
    FlowGraph,
    FlowLog,
    GraphDocument,
    GraphQuery,
    JobQuery,
)
from app.models.media import LibType, MediaItem, MediaQuery
from app.models.user import UserInfo
from app.services.download import DownloadPlanService, DownloadTaskService
from app.services.flow import (
    FlowGraphService,
    FlowJobService,
    FlowRunService,
    trial_marker,
)
from app.services.media import MediaItemService, MediaLibService
from app.utils.json import dumps

MEDIA_FIELDS = (
    "id",
    "lib_id",
    "parent_id",
    "title",
    "name",
    "year",
    "season",
    "episode",
    "rating",
)
DETAIL_FIELDS = (
    "title",
    "name",
    "year",
    "season",
    "episode",
    "rating",
    "aired",
    "media_type",
    "path",
    "size",
    "format",
    "index_state",
    "index_error",
)
CHILD_SAMPLE = 10
# complete child records in MCP details; matches the first `list_media_children` page
DETAIL_CHILDREN = 20
OMITTED_ERROR_IDS = 50
EPISODE_SAMPLE = 20
METADATA_PREVIEW_BYTES = 1200
DOWNLOAD_FIELDS = (
    "id",
    "name",
    "downloader_id",
    "state",
    "raw_state",
    "error_kind",
    "percentage",
    "completed_size",
    "total_size",
    "dl_speed",
    "up_speed",
    "transfer_lib_id",
    "completed_at",
    "updated_at",
)
DOWNLOAD_STORED_FIELDS = tuple(
    field for field in DOWNLOAD_FIELDS if field != "error_kind"
) + ("error_msg",)


async def workflow_list(query: GraphQuery, user: UserInfo) -> dict:
    """Return workflow metadata without nested template definitions.

    Args:
        query: Validated filters, ordering, and pagination.
        user: Account whose accessible workflows to list.

    Returns:
        A compact page preserving exact node counts and page editability totals.
    """
    page = await FlowGraphService.list_graphs(query, user)

    fields = (
        "id",
        "name",
        "category",
        "state",
        "editable",
        "draft_version",
        "updated_at",
        "last_exec",
        "success_rate",
        "average_time",
    )

    return {
        "total": page["total"],
        "page_num": query.page_num,
        "page_size": query.page_size,
        "page_counts": {
            "returned": len(page["items"]),
            "editable": sum(item["editable"] is True for item in page["items"]),
            "read_only": sum(item["editable"] is False for item in page["items"]),
        },
        "items": [
            {
                **{key: item.get(key) for key in fields},
                "published_node_count": len(item.get("node_types", [])),
                "downloadable_search": item.get("downloadable_search", False),
            }
            for item in page["items"]
        ],
    }


async def workflow_jobs(query: JobQuery, user: UserInfo) -> dict:
    """Page accessible schedules without consulting or changing the scheduler.

    Args:
        query: Workflow name, activation state, trigger, ordering, and pagination.
        user: Account whose workflow permissions the service applies.

    Returns:
        Applied filters, exact counts and continuation, distinct schedule/workflow
        identities, and only the timing fields used by each trigger. Times use UTC;
        activation, concurrency and recovery settings do not prove execution.
    """
    page = await FlowJobService.list_jobs(query, user)

    return {
        "filters": {
            "name": query.name or None,
            "state": query.state,
            "trigger": query.trigger,
            "ordering": query.ordering or "",
        },
        "total": page["total"],
        "page_num": query.page_num,
        "page_size": query.page_size,
        "page_counts": {"returned": len(page["items"])},
        "next_page_num": (
            query.page_num + 1
            if query.page_num * query.page_size < page["total"]
            else None
        ),
        "timezone": "UTC",
        "items": [
            {
                "job_id": job["id"],
                "workflow_id": job["graph_id"],
                "workflow_name": job["graph_name"],
                **{
                    key: job[key]
                    for key in (
                        "state",
                        "trigger",
                        "repeatable",
                        "recoverable",
                        *TIMING_FIELDS[job["trigger"]],
                    )
                },
            }
            for job in page["items"]
        ],
    }


async def workflow_details(
    workflow_id: int, user: UserInfo, conversation_id: int
) -> dict:
    """Describe the saved draft and retain a reference without expanded schemas.

    Args:
        workflow_id: Workflow whose saved draft to inspect.
        user: Account with current resource permissions.
        conversation_id: Owning conversation for the saved-draft snapshot.

    Returns:
        Metadata, exact counts, a bounded saved-draft overview, and its base
        reference. `graph_source` identifies what the graph counts describe.
    """
    from app.services.assistant_sessions import AssistantSessionService

    graph = await FlowGraphService.get_accessible(workflow_id, user)
    document = graph.draft or {"nodes": [], "edges": []}

    result = {
        "id": graph.id,
        "name": graph.name,
        "created_at": graph.created_at,
        "category": graph.category,
        "state": graph.state,
        "editable": graph.editable,
        "draft_version": graph.draft_version,
        "graph_source": "saved_draft",
        "graph": graph_summary(document),
        "published_node_count": len((graph.definition or {}).get("nodes", [])),
        "base": {"workflow_id": graph.id, "draft_version": graph.draft_version},
    }

    snapshot = await AssistantSessionService.snapshot(
        conversation_id,
        graph.id,
        graph.draft_version,
        GraphDocument.model_validate(document),
        "saved",
        user,
    )
    result["base"]["snapshot_id"] = snapshot.id
    return result


async def workflow_documents(
    workflow_id: int, user: UserInfo, node_ids: list[str] | None = None
) -> dict:
    """Read a workflow's graphs without repeating schemas or identical copies.

    Args:
        workflow_id: Workflow to read.
        user: Account with current resource permissions.
        node_ids: Nodes to return in full. `None` returns every node, and an
            empty list returns the outline only.

    Returns:
        Metadata, draft, and published definition with node type references.
        `definition` is null when `definition_matches_draft` is true. Nodes that
        were not selected carry only `id` and `node_type`; without `data`, a
        partial graph is rejected if it is sent back as a draft.

    Raises:
        NotFoundException: If the workflow or a selected node does not exist.
    """
    result = await FlowGraphService.get_details(workflow_id, user, expand=False)
    definition = result["definition"]
    matches = definition is not None and definition == result["draft"]
    result["definition_matches_draft"] = matches
    if matches:
        result["definition"] = None

    if node_ids is not None:
        selected = set(node_ids)
        found = set()
        for key in ("draft", "definition"):
            if (document := result[key]) is None:
                continue
            found.update(node["id"] for node in document["nodes"])
            document["nodes"] = [
                node
                if node["id"] in selected
                else {"id": node["id"], "node_type": node["data"]["$schema"]}
                for node in document["nodes"]
            ]
        if not selected <= found:
            raise NotFoundException
    return result


async def workflow_logs(
    workflow_id: int, limit: int, user: UserInfo, *, all_errors: bool = False
) -> dict:
    """Summarize retained executions while preserving errors and exact output counts.

    Args:
        workflow_id: Workflow whose executions to inspect.
        limit: Maximum number of recent execution groups.
        user: Account with current workflow access.
        all_errors: Time each listed error and add the log IDs of omitted ones, for
            callers without the assistant's context budget.

    Returns:
        Run summaries with stable detail identifiers and omission metadata.
        Output counts cover a root array or an object's `items` array, with its
        exact path; other output shapes have an unknown count and path. Skip
        groups deleted during retrieval and omit duration without an end time.
        Trial runs carry their `run_key`; a trial still holding its instance is
        `running` and at most five such keys are listed.
    """
    await FlowGraphService.get_accessible(workflow_id, user)
    # trial runs keep an instance until they finish or after an interruption
    running = await FlowRunService.running(workflow_id)
    query = FlowLog.filter(graph_id=workflow_id)
    starts = (
        await query.order_by("-started_at")
        .distinct()
        .limit(limit + 1)
        .only("started_at")
    )

    runs = []
    for start in starts[:limit]:
        started = start.started_at
        run = query.filter(started_at=started)
        first = await run.order_by("id").first().only("id", "bootparams")
        if first is None:
            continue

        error_count = await run.filter(ended_at=None).count()
        errors = await run.filter(ended_at=None).order_by("id").limit(5)
        last = await run.exclude(ended_at=None).order_by("-ended_at", "-id").first()
        ended_at = last.ended_at if last else None
        output = last.retval if last else None
        items = output.get("items") if isinstance(output, dict) else output
        count = len(items) if isinstance(items, list) else None
        count_path = (
            (["items"] if isinstance(output, dict) else [])
            if count is not None
            else None
        )

        runs.append(
            {
                "run_id": first.id,
                "started_at": started,
                "ended_at": ended_at,
                "status": "failed"
                if error_count
                else "completed"
                if last
                else "incomplete",
                "duration_ms": (ended_at - started).total_seconds() * 1000
                if ended_at is not None
                else None,
                "error_count": error_count,
                "errors": log_errors(errors),
                "omitted_errors": max(0, error_count - 5),
                "output_log_id": last.id if last else None,
                "output_count": count,
                "output_count_path": count_path,
                "output": value_summary(output),
            }
        )

        if all_errors:
            for entry, row in zip(runs[-1]["errors"], errors, strict=True):
                entry["at"] = row.created_at
            if error_count > len(errors):
                runs[-1]["omitted_error_ids"] = (
                    await run.filter(ended_at=None)
                    .order_by("id")
                    .offset(len(errors))
                    .limit(OMITTED_ERROR_IDS)
                    .values_list("id", flat=True)
                )

        if key := trial_marker(first.bootparams).get("key"):
            runs[-1]["run_key"] = key
            if key in running:
                # errors logged so far are not the final outcome
                runs[-1]["status"] = "running"
            elif last is not None and error_count:
                runs[-1]["status"] = "completed_with_errors"

    result = {
        "workflow_id": workflow_id,
        "runs": runs,
        "truncated": len(starts) > limit,
    }
    if running:
        result["running_trials"] = sorted(running)[:5]
        if len(running) > 5:
            result["omitted_running_trials"] = len(running) - 5

    return result


def _error_message(exc_info: str | None) -> Any:
    """Keep the exception itself when a stored traceback is too long to include.

    Args:
        exc_info: Formatted traceback or plain message of a failed node.

    Returns:
        The complete short text, or a truncated description whose preview starts
        at the exception named after the last frame.
    """
    message = value_summary(exc_info, limit=500)
    if exc_info is not None and isinstance(message, dict):
        final = exc_info[exc_info.rfind('\n  File "') + 1 :]
        if found := re.search(r"^\S", final, re.MULTILINE):
            message["preview"] = final[found.start() :][:200]
    return message


def log_errors(rows: list[FlowLog]) -> list[dict]:
    """Describe failed node log rows with their stable detail identifiers.

    Args:
        rows: Failed node rows in execution order.

    Returns:
        At most five errors with node location, error code and message summary.
    """
    return [
        {
            "log_id": row.id,
            "node_id": row.node_id,
            "node_type": row.node_type,
            "input_handle": row.input_id,
            "code": (row.node_data or {}).get("$error"),
            "message": _error_message(row.exc_info),
        }
        for row in rows[:5]
    ]


# end-node contracts checked against a trial's retained output
RUN_OUTPUTS = {"search_start": "search", "details_start": "details"}
INGEST_OUTPUTS = {"movie": "movie", "tvshow": "tv_show", "episode": "episode"}


async def trial_run(
    workflow_id: int,
    document: dict,
    *,
    target: dict,
    entry: str,
    params: dict,
    key: str,
    user: UserInfo,
    repairs_left: int | None = None,
    replay_only: bool = False,
) -> dict:
    """Run reviewed content once and report each kind of evidence separately.

    Args:
        workflow_id: Workflow whose engine context and logs are used.
        document: Exact compressed graph to execute.
        target: Reference facts naming the version and snapshot that run.
        entry: Start node type.
        params: Caller startup parameters.
        key: Account-scoped request key shared by retries.
        user: Current administrator.
        repairs_left: Automatic repair runs still allowed after this one, or
            `None` when the caller enforces its own limit.
        replay_only: Only read the run this key started, never dispatch.

    Returns:
        Target, effects, status and evidence: static validation, submission,
        completion and the business-output check are reported separately, with
        node errors, the bounded output and recovery guidance. Static issues
        mean nothing ran; `running` and `unknown` are not failures or successes.
    """
    outcome = await FlowRunService.run(
        workflow_id,
        document,
        entry=entry,
        params=params,
        key=key,
        user=user,
        replay_only=replay_only,
        draft_version=target.get("draft_version"),
    )
    graph = await FlowGraph.get(id=workflow_id)
    effects, repeatable = FlowRunService.effects(document, entry)

    result: dict[str, Any] = {
        "workflow_id": workflow_id,
        "run_key": key,
        "target": {
            **{key: value for key, value in target.items() if value is not None},
            "entry": entry,
            "params": value_summary(params, limit=300),
            "matches_published": bool(graph.definition)
            and not FlowGraphService.compare_documents(graph.definition, document),
        },
        "effects": effects,
        "rerun": "allowed" if repeatable else "ask",
    }

    if issues := outcome.get("issues"):
        return {**result, "executed": False, "status": "invalid", "issues": issues}
    if outcome.get("conflict"):
        return {
            **result,
            "executed": False,
            "status": "conflict",
            "message": "This request_id already ran other content or parameters; "
            "use a new request_id.",
        }
    if outcome.get("pending"):
        return {
            **result,
            "executed": None,
            "status": "submitting",
            "message": "Another call is submitting this run; repeat the same "
            "request later to read it.",
        }

    logs = outcome["logs"]
    errors = [row for row in logs if row.ended_at is None]
    last = next((row for row in reversed(logs) if row.ended_at is not None), None)
    if outcome["instance"] is not None:
        status = "running"
    elif last is None:
        status = "failed" if errors else "unknown"
    else:
        status = "completed_with_errors" if errors else "completed"

    evidence: dict[str, Any] = {
        "static_validation": "passed",
        "submitted": True,
        "completed": last is not None,
        "output_check": "not_available",
    }
    result.update(executed=True, status=status)
    if outcome["replayed"]:
        result["replayed"] = True
    if errors:
        result["errors"] = log_errors(errors)
        result["omitted_errors"] = max(0, len(errors) - 5)

    found = []
    if last is not None:
        result["output_log_id"] = last.id
        result["output"] = value_summary(last.retval, limit=800)
        mode = RUN_OUTPUTS.get(entry) or (
            INGEST_OUTPUTS.get(params.get("nfo_type"))
            if entry == "ingest_start"
            else None
        )
        if mode is None:
            evidence["output_check"] = "not_applicable"
        else:
            found, notes = check_output(mode, last.retval, params)
            evidence["output_check"] = "failed" if found else "passed"
            if found:
                result["output_issues"] = [
                    issue.model_dump(mode="json") for issue in found[:5]
                ]
            if notes:
                result["output_notes"] = notes[:3]

    result["evidence"] = evidence
    if status == "running":
        result["next"] = (
            "Still running in the background; tell the user and check "
            "get_workflow_logs (run_key) later instead of waiting."
        )
    elif status == "unknown":
        result["next"] = (
            "No execution record or log remains; report the unknown outcome and do "
            "not run again without the user."
        )
    elif errors or found:
        if repairs_left == 0:
            result["next"] = (
                "Repair limit reached: report the remaining failure and missing "
                "evidence."
            )
        elif not repeatable:
            result["next"] = (
                "Read the errors, preview and validate a minimal fix, then ask the "
                "user before running again because of its effects."
            )
        else:
            left = "at most 2" if repairs_left is None else str(repairs_left)
            result["next"] = (
                "Read errors, preview a minimal fix, validate it, then run its "
                f"snapshot; {left} repair runs left."
            )

    return result


def value_page(value: Any, offset: int, limit: int) -> dict:
    """Read an explicit bounded slice without pretending it is the whole value.

    Args:
        value: Stored array, object, text, or scalar.
        offset: Zero-based item or character offset.
        limit: Maximum items or characters to include.

    Returns:
        A bounded page with the original total and continuation offset.
    """
    if isinstance(value, dict):
        items = list(value.items())
        data = {
            key: value_summary(item) for key, item in items[offset : offset + limit]
        }
        total = len(items)
    elif isinstance(value, list):
        data = [value_summary(item) for item in value[offset : offset + limit]]
        total = len(value)
    elif isinstance(value, str):
        data, total = value[offset : offset + limit], len(value)
    else:
        data, total = value, 1

    return {
        "data": data,
        "total": total,
        "offset": offset,
        "next_offset": offset + limit if offset + limit < total else None,
    }


async def log_detail(
    workflow_id: int,
    log_id: int,
    field: str,
    path: list[str | int],
    offset: int,
    limit: int,
    user: UserInfo,
    *,
    text_limit: int | None = None,
) -> dict:
    """Retrieve an authorized retained log value by stable identity and explicit path.

    Args:
        workflow_id: Owning workflow.
        log_id: Exact retained record identifier.
        field: Stored output, parameters, node data, or exception field.
        path: Object keys or array indexes into that value.
        offset: Page offset within the selected value.
        limit: Maximum returned items or characters.
        user: Authenticated account.
        text_limit: Characters per page of a text value, replacing `limit`.

    Returns:
        A bounded detail page with source identifiers.

    Raises:
        NotFoundException: If the record or value path is unavailable.
    """
    await FlowGraphService.get_accessible(workflow_id, user)
    row = await FlowLog.get_or_none(id=log_id, graph_id=workflow_id)
    if row is None:
        raise NotFoundException

    value = getattr(row, field)
    try:
        for key in path:
            if isinstance(value, list):
                if not isinstance(key, int):
                    raise KeyError(key)
                value = value[key]
            elif isinstance(value, dict):
                value = value[key]
            else:
                raise KeyError(key)
    except (KeyError, IndexError, TypeError):
        raise NotFoundException(
            extra={
                "guidance": "This log entry exists, but the selected field has nothing "
                "at that path. Read a shorter path to see its keys; use integers for "
                "array indexes."
            }
        ) from None

    return {
        "workflow_id": workflow_id,
        "log_id": log_id,
        "field": field,
        "path": path,
        **value_page(
            value,
            offset,
            text_limit if text_limit and isinstance(value, str) else limit,
        ),
    }


def lib_watcher() -> LibWatcher:
    """Return the current worker's library watcher for read-only scan status.

    Returns:
        The watcher started with this application worker.
    """
    return Sanic.get_app().ctx.lib_watcher


def media_fact(item: dict, **owners: int | None) -> dict:
    """Keep the identity and display facts of a serialized media item.

    Args:
        item: Media item dumped by the media service, which omits relation IDs.
        **owners: Known `lib_id` and `parent_id` values for the item.

    Returns:
        Compact facts; null values mean unavailable or, for `parent_id`, a
        top-level work.
    """
    return {key: item.get(key) for key in MEDIA_FIELDS} | owners


def _child_order(item: dict) -> tuple:
    """Order children by season, episode, and display name like the item page.

    Args:
        item: Serialized child item.

    Returns:
        A deterministic sort key with unknown numbers last.
    """
    return (
        item.get("season") is None,
        item.get("season") or 0,
        item.get("episode") is None,
        item.get("episode") or 0,
        (item.get("title") or item.get("name") or "").casefold(),
        item["id"],
    )


async def media_libraries(user: UserInfo) -> dict:
    """List accessible libraries with the facts needed to answer questions.

    Args:
        user: Account whose library permissions apply.

    Returns:
        The exact number of accessible libraries and their identities, scan state,
        and bound ingest workflows. Reading this never starts a scan.
    """
    libraries = await MediaLibService.list_libraries(user, lib_watcher())
    fields = ("id", "name", "lib_type", "language", "dir", "scanning")
    return {
        "total": len(libraries),
        "items": [
            {
                **{key: library[key] for key in fields},
                "ingest_workflows": [
                    {"id": trigger["graph_id"], "name": trigger["graph_name"]}
                    for trigger in library["triggers"]
                ],
            }
            for library in libraries
        ],
    }


async def media_items(query: MediaQuery, user: UserInfo) -> dict:
    """Page visible items while keeping unavailable libraries distinct from empty ones.

    Args:
        query: Library, title keyword, exact path, and pagination filters.
        user: Account whose library permissions apply.

    Returns:
        The exact matching total, this page's count and continuation, and compact
        items in the library page's order.

    Raises:
        NotFoundException: If the requested library does not exist.
        ForbiddenException: If the requested library is not accessible.
    """
    if query.lib_id is not None:
        # a missing or inaccessible library must not look like an empty one
        await MediaLibService.get_accessible(query.lib_id, user)

    page = await MediaItemService.list_items(query, user)
    owners = {
        row["id"]: row
        for row in await MediaItem.filter(
            id__in=[item["id"] for item in page["items"]]
        ).values("id", "lib_id", "parent_id")
    }
    more = query.page_num * query.page_size < page["total"]

    return {
        "total": page["total"],
        "page_num": query.page_num,
        "page_size": query.page_size,
        "page_counts": {"returned": len(page["items"])},
        "next_page_num": query.page_num + 1 if more else None,
        "scope": "exact_path" if query.path else "top_level_works",
        "items": [
            media_fact(
                item,
                lib_id=owners.get(item["id"], {}).get("lib_id"),
                parent_id=owners.get(item["id"], {}).get("parent_id"),
            )
            for item in page["items"]
        ],
    }


async def _child_facts(
    item_id: int, library_id: int, season: int | None = None
) -> list[dict]:
    """Load only the index fields used by assistant child pages and samples.

    Args:
        item_id: Already authorized parent item.
        library_id: Library obtained from that parent.
        season: Restrict to this season, including `0` for specials.

    Returns:
        Visible children in the same Unicode-aware order as the summary.
    """
    query = MediaItemService.visible_children(item_id, library_id)
    if season is not None:
        query = query.filter(season=season)
    rows = await query.values(*MEDIA_FIELDS)
    rows.sort(key=_child_order)
    return rows


def _missing_episodes(
    numbers: list[int], first: int, last: int, offset: int, limit: int
) -> list[int]:
    """Page a gap list without iterating across skipped episode numbers.

    Args:
        numbers: Sorted distinct positive episode numbers.
        first: Inclusive start at `1` or the first indexed number.
        last: Inclusive end, possibly before some indexed numbers.
        offset: Number of missing episodes to skip.
        limit: Maximum number of missing episodes to return.

    Returns:
        Ascending page of unindexed numbers within the specified bounds.
    """
    page = []
    start = first
    for number in chain(numbers, (last + 1,)):
        stop = min(number, last + 1)
        width = stop - start
        if offset < width:
            begin = start + offset
            page.extend(range(begin, min(stop, begin + limit - len(page))))
        offset = max(0, offset - width)
        if len(page) == limit or number >= last:
            break
        start = number + 1
    return page


def season_coverage(children: list[dict]) -> list[dict]:
    """Find internal gaps and repeated episode numbers in the visible index.

    Args:
        children: All authorized children of one TV show, before pagination.

    Returns:
        Positive seasons in order with exact counts and bounded number samples.
        Skip specials and unknown numbers. The observed endpoints do not imply
        a release schedule, a starting number or a complete season.
    """
    seasons: dict[int, Counter[int]] = defaultdict(Counter)
    for row in children:
        season, episode = row.get("season"), row.get("episode")
        if (season or 0) > 0 and (episode or 0) > 0:
            seasons[season][episode] += 1

    coverage = []
    for season, counts in sorted(seasons.items()):
        numbers = sorted(counts)
        duplicates = [n for n in numbers if counts[n] > 1]
        coverage.append(
            {
                "season": season,
                "first_episode": numbers[0],
                "last_episode": numbers[-1],
                "indexed_count": len(numbers),
                "gap_count": numbers[-1] - numbers[0] + 1 - len(numbers),
                "gaps": _missing_episodes(
                    numbers, numbers[0], numbers[-1], 0, EPISODE_SAMPLE
                ),
                "multiple_files_count": len(duplicates),
                "multiple_files": duplicates[:EPISODE_SAMPLE],
            }
        )
    return coverage


async def season_audit(
    item_id: int,
    season: int,
    episode_count: int | None,
    offset: int,
    limit: int,
    user: UserInfo,
) -> dict:
    """Compare a show's indexed episodes with a supplied or observed range.

    Args:
        item_id: Top-level series in a TV library.
        season: Positive season number, excluding specials.
        episode_count: Explicit total for a season numbered from `1`, if known.
        offset: Zero-based offset among missing numbers.
        limit: Maximum missing numbers per page.
        user: Account whose library permissions apply.

    Returns:
        Indexed counts and missing numbers. Without a known total or any
        numbered episodes the comparison range and missing count are unknown.

    Raises:
        NotFoundException: If the series is unavailable.
        ForbiddenException: If its library is inaccessible.
        BadRequestException: If the item is not a top-level TV series.
    """
    item = await MediaItemService.get_accessible(item_id, user)
    if item.lib.lib_type != LibType.TV_SHOW or item.parent_id is not None:
        raise BadRequestException
    episodes = await (
        MediaItemService.visible_children(item_id, item.lib_id)
        .filter(season=season)
        .values_list("episode", flat=True)
    )
    counts = Counter(n for n in episodes if n is not None and n > 0)
    numbers = sorted(counts)
    duplicates = [n for n in numbers if counts[n] > 1]
    first = numbers[0] if numbers else None
    last = numbers[-1] if numbers else None
    start = 1 if episode_count is not None else first
    end = episode_count if episode_count is not None else last
    missing_count = next_offset = None
    missing = []
    outside = 0
    if start is not None and end is not None:
        indexed = bisect_right(numbers, end)
        outside = len(numbers) - indexed
        missing_count = end - start + 1 - indexed
        missing = _missing_episodes(numbers, start, end, offset, limit)
        if offset + limit < missing_count:
            next_offset = offset + limit
    return {
        "item_id": item_id,
        "library_id": item.lib_id,
        "season": season,
        "episode_count": episode_count,
        "first_episode": first,
        "last_episode": last,
        "indexed_count": len(numbers),
        "outside_count": outside,
        "unnumbered_files": len(episodes) - sum(counts.values()),
        "multiple_files_count": len(duplicates),
        "multiple_files": duplicates[:EPISODE_SAMPLE],
        "missing_count": missing_count,
        "missing": missing,
        "offset": offset,
        "next_offset": next_offset,
    }


async def media_children(
    item_id: int,
    offset: int,
    limit: int,
    user: UserInfo,
    *,
    season: int | None = None,
) -> dict:
    """Page indexed children without reading their metadata files.

    Args:
        item_id: Parent media item ID.
        offset: Zero-based position within the filtered children.
        limit: Maximum number of records to return.
        user: Account whose library permissions apply.
        season: Optional season number. Use `0` for specials.

    Returns:
        Compact child records with a continuation offset and observed season
        coverage based on all visible episodes for seasons represented here.

    Raises:
        NotFoundException: If the item or its visible parent is missing.
        ForbiddenException: If the library is inaccessible.
    """
    item = await MediaItemService.get_accessible(item_id, user)
    children = await _child_facts(item_id, item.lib_id, season)
    # keep the projected rows intact because generic summaries can drop their IDs
    rows = children[offset : offset + limit]
    page = {
        "item_id": item_id,
        "library_id": item.lib_id,
        "section": "children",
        "data": rows,
        "total": len(children),
        "offset": offset,
        "next_offset": offset + limit if offset + limit < len(children) else None,
    }
    if item.lib.lib_type == LibType.TV_SHOW and rows:
        seasons = {row["season"] for row in rows}
        coverage = [
            row for row in season_coverage(children) if row["season"] in seasons
        ]
        if coverage:
            page["season_coverage"] = coverage[:CHILD_SAMPLE]
            page["omitted_seasons_on_page"] = max(0, len(coverage) - CHILD_SAMPLE)
    return page


async def media_details(item_id: int, user: UserInfo) -> dict:
    """Read complete item details with only the first children included.

    Args:
        item_id: Requested media item.
        user: Account whose library permissions apply.

    Returns:
        Media service details with the first children in `media_children` order,
        their visible total and season coverage based on all of them.

    Raises:
        NotFoundException: If the item or its visible parent is missing.
        ForbiddenException: If the item's library is not accessible.
    """
    details = await MediaItemService.get_details(item_id, user, include_children=False)
    library_id = details["lib"]["id"]
    children = await _child_facts(item_id, library_id)
    details["children"] = await MediaItemService.get_children(
        item_id, library_id, [row["id"] for row in children[:DETAIL_CHILDREN]]
    )
    details["children_total"] = len(children)
    if details["lib_type"] == LibType.TV_SHOW and (
        coverage := season_coverage(children)
    ):
        details["season_coverage"] = coverage
    return details


async def media_item_details(
    item_id: int,
    section: Literal["summary", "metadata", "children"],
    field: str | None,
    offset: int,
    limit: int,
    user: UserInfo,
    *,
    season: int | None = None,
    episode_count: int | None = None,
) -> dict:
    """Read an accessible item as a compact summary or one bounded detail page.

    Args:
        item_id: Requested media item.
        section: `summary`, a `metadata` page, or a `children` page.
        field: Metadata key to page instead of the whole metadata object.
        offset: Zero-based item or character offset within the selected value.
        limit: Maximum returned items or characters.
        user: Account whose library permissions apply.
        season: Filter child pages by season, including `0` for specials.
        episode_count: Known length of `season`, which returns a page of its missing
            numbers instead of child records.

    Returns:
        Item facts with metadata state, a bounded metadata preview and child sample,
        or the requested page. TV child pages include full-season index facts
        for the first numbered seasons on that page.

    Raises:
        NotFoundException: If the item, its visible parent, or the field is missing.
        ForbiddenException: If the item's library is not accessible.
        BadRequestException: If a known length is given for an item other than a
            top-level TV series.
    """
    if season and episode_count is not None:
        return await season_audit(
            item_id, season, episode_count, offset, min(limit, 100), user
        )
    if section == "children":
        return await media_children(item_id, offset, limit, user, season=season)

    details = await MediaItemService.get_details(item_id, user, include_children=False)
    base = {"item_id": item_id, "library_id": details["lib"]["id"], "section": section}
    metadata = details.get("metadata")
    if section == "metadata":
        value = metadata
        if field is not None:
            if not isinstance(metadata, dict) or field not in metadata:
                raise NotFoundException
            value = metadata[field]
        return {
            **base,
            "field": field,
            "metadata_state": details["metadata_state"],
            **value_page(value, offset, limit),
        }

    preview: dict[str, Any] = {}
    empty = omitted = 0
    for key, value in (metadata or {}).items():
        if value in (None, "", [], {}):
            empty += 1
            continue
        summary = value_summary(value, limit=200)
        if len(dumps({**preview, key: summary})) > METADATA_PREVIEW_BYTES:
            omitted += 1
            continue
        preview[key] = summary

    children = await _child_facts(item_id, base["library_id"])
    parent = details.get("parent")
    return {
        **base,
        **{key: details.get(key) for key in DETAIL_FIELDS},
        **{key: details[key] for key in ("role", "metadata_task") if key in details},
        "lib": {key: details["lib"][key] for key in ("id", "name", "lib_type")},
        "parent": (
            {key: parent.get(key) for key in ("id", "title", "name")}
            if parent
            else None
        ),
        "metadata_state": details["metadata_state"],
        "metadata_issues": value_summary(details["metadata_issues"], limit=600),
        "metadata": preview,
        "metadata_field_count": len(metadata or {}),
        "empty_metadata_fields": empty,
        "omitted_metadata_fields": omitted,
        "children": {
            "total": len(children),
            "items": children[:CHILD_SAMPLE],
            "omitted": max(0, len(children) - CHILD_SAMPLE),
        },
    }


async def download_tasks(
    query: DownloadQuery,
    scope: Literal["all", "active", "completed"],
    user: UserInfo,
    *,
    plan_id: int | None = None,
    attempt_id: int | None = None,
    transfer_failed: bool | None = None,
) -> dict:
    """Page stored download tasks like the active and completed download pages.

    Visibility matches the administrator download pages. Values come from the database,
    so no downloader is polled or controlled.

    Args:
        query: Name, state, downloader, ordering, and pagination filters.
        scope: `active` excludes completed tasks, `completed` keeps only completed
            tasks, and `all` applies no state scope.
        user: Current account whose permitted task actions are listed.
        plan_id: Optional subscription ID restricted to linked tasks.
        attempt_id: Optional recorded check ID, intersected with the subscription.
        transfer_failed: Optional explicit last transfer outcome.

    Returns:
        The exact matching total, this page's count and continuation, downloader
        names, and compact task identities, states, progress and the `actions`
        the account may review. Error lengths indicate when a detail read can
        retrieve stored error text. Sizes, speeds, raw status and update times
        remain available through the detail tool.

    Raises:
        ForbiddenException: If the account cannot read shared tasks.
    """
    if scope == "active":
        query.states = [state for state in DownloadState if state != "completed"]
    elif scope == "completed":
        query.states = [DownloadState.COMPLETED]

    # the service adds `error_kind` from offline jobs after serializing stored fields
    page = await DownloadTaskService.list_tasks(
        query,
        user,
        include=DOWNLOAD_STORED_FIELDS,
        plan_id=plan_id,
        attempt_id=attempt_id,
        transfer_failed=transfer_failed,
    )
    items = []
    for task in page["items"]:
        item = {
            key: task.get(key)
            for key in ("id", "name", "downloader_id", "state", "percentage")
        }
        item["actions"] = DownloadTaskService.permitted(task["capabilities"], user)
        error = task.get("error_msg")
        if error:
            item["error_length"] = len(error)
        items.append(item)

    downloaders = await Downloader.filter(
        id__in={task["downloader_id"] for task in page["items"]}
    ).values("id", "name")
    more = query.page_num * query.page_size < page["total"]

    filters = query.model_dump(include={"name", "state", "downloader_id", "ordering"})
    for key, value in (
        ("plan_id", plan_id),
        ("attempt_id", attempt_id),
        ("transfer_failed", transfer_failed),
    ):
        if value is not None:
            filters[key] = value
    return {
        "scope": scope,
        "filters": filters,
        "total": page["total"],
        "page_num": query.page_num,
        "page_size": query.page_size,
        "page_counts": {"returned": len(items)},
        "next_page_num": query.page_num + 1 if more else None,
        "downloaders": sorted(downloaders, key=lambda row: row["id"]),
        "items": items,
    }


PLAN_FIELDS = (
    "schedule",
    "interval_num",
    "interval_start",
    "interval_end",
    "batch_limit",
    "total_limit",
    "total_count",
    "last_exec",
    "downloader_id",
    "transfer_lib_id",
    "transfer_method",
    "created_at",
)


async def download_plans(query: DownloadPlanQuery, user: UserInfo) -> dict:
    """Page accessible plans with the plan page's filters, ordering and totals.

    Args:
        query: Indexer, keyword substring, ordering and pagination filters.
        user: Account whose workflow and transfer-library permissions apply.

    Returns:
        Applied filters, the exact permission-filtered total, this page's count and
        continuation, and compact plans. `plan_id` is distinct from `workflow_id`.
        `schedule` reflects stored settings; `total_count`, `last_exec` and
        `first_execution` (null when not recorded) are attempt records, not proof
        of completed downloads. Long keywords, directories and filters are
        summarized; `get_download_plan` reads one plan in full.

    Raises:
        NotFoundException: If the requested indexer does not exist.
        ForbiddenException: If the requested indexer is not accessible.
    """
    if query.graph_id:
        # a missing or inaccessible indexer must not look like one without plans
        await FlowGraphService.get_accessible(query.graph_id, user)

    page = await DownloadPlanService.list_plans(query, user)
    more = query.page_num * query.page_size < page["total"]

    return {
        "filters": {
            "workflow_id": query.graph_id or None,
            "keyword": query.keyword or None,
            "ordering": query.ordering or "",
        },
        "total": page["total"],
        "page_num": query.page_num,
        "page_size": query.page_size,
        "page_counts": {"returned": len(page["items"])},
        "next_page_num": query.page_num + 1 if more else None,
        "interval_unit": "hours",
        "timezone": "UTC",
        "items": [
            {
                "plan_id": plan["id"],
                "workflow_id": plan["graph_id"],
                "workflow_name": plan["graph_name"],
                "keyword": value_summary(plan["keyword"], limit=256),
                "filters": value_summary(plan["filters"], limit=300),
                "dir": value_summary(plan["dir"], limit=256),
                **{key: plan[key] for key in PLAN_FIELDS},
                "first_execution": plan.get("first_execution"),
            }
            for plan in page["items"]
        ],
    }


async def download_task_details(
    task_id: int, offset: int, limit: int, user: UserInfo
) -> dict:
    """Read one shared task and an exact page of its stored error message.

    Args:
        task_id: Task ID from the displayed selection or a query result.
        offset: Zero-based character offset in the error message.
        limit: Maximum error characters to return.
        user: Current account whose permitted task actions are listed.

    Returns:
        Named task fields, the `actions` the account may review and a paged
        error, or null when no error was recorded. Values use the same shared
        visibility and stored status as list queries.

    Raises:
        ForbiddenException: If the account cannot read shared tasks.
        NotFoundException: If the task no longer exists.
    """
    ADMIN_PREVIEW.require(user)
    task = (
        await DownloadTask.filter(id=task_id)
        .only(*DownloadTaskService.read_columns(DOWNLOAD_STORED_FIELDS))
        .first()
    )
    if task is None:
        raise NotFoundException

    data = await DownloadTaskService.dump(task, include=DOWNLOAD_STORED_FIELDS)

    return {
        **{key: data.get(key) for key in DOWNLOAD_FIELDS},
        "actions": DownloadTaskService.permitted(data["capabilities"], user),
        "error": value_page(task.error_msg, offset, limit)
        if task.error_msg is not None
        else None,
    }
