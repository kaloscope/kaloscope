"""Reproduce observed assistant regressions without calling a model provider."""

import asyncio

import pytest

from app.core.ai import history, queries, tools
from app.models.ai import AIProviderPreset
from app.models.assistant import (
    AssistantConversation,
    AssistantTurn,
    ConversationCreate,
    media_resource,
)
from app.models.media import MediaItem, MediaLib
from app.services.assistant import SYSTEM_PROMPT, AssistantService
from app.services.assistant_sessions import AssistantSessionService as Sessions
from app.utils.json import dumps, loads
from tests.agent_metrics import measure_reads
from tests.test_agent_actions import isolate as isolate
from tests.test_assistant_persistence import MODEL, database, request
from tests.test_core_ai_tools import ADMIN
from tests.test_download_plan_changes import stored_plan
from tests.test_mcp import application
from tests.test_services_assistant import call_delta, chunk, configure, response


class TargetMiss(AssertionError):
    """Distinguish a known baseline gap from unrelated test or service failures."""


@pytest.mark.xfail(
    strict=True, raises=TargetMiss, reason="Full child details before slicing"
)
def test_episode_page():
    async def run():
        async with database() as (owner, _):
            lib = await MediaLib.create(
                name="TV", dir="/synthetic/tv", lib_type="tv_show", priority=1
            )
            show = await MediaItem.create(
                lib=lib, dir=lib.dir, path=f"{lib.dir}/Lantern", name="Lantern"
            )
            await MediaItem.bulk_create(
                [
                    MediaItem(
                        lib=lib,
                        parent=show,
                        dir=show.path,
                        path=f"{show.path}/{n}.mkv",
                        name=f"{n}.mkv",
                        season=1,
                        episode=n,
                    )
                    for n in range(2000, 0, -1)
                ],
                batch_size=100,
            )

            async with measure_reads() as stats:
                page = await queries.media_item_details(
                    show.id, "children", None, 0, 20, owner
                )

            assert (page["total"], page["next_offset"]) == (2000, 20)
            assert [row["episode"] for row in page["data"]] == list(range(1, 21))
            assert all(row["parent_id"] == show.id for row in page["data"])
            assert 0 < stats["selects"] <= 8006
            if stats["selects"] > 5:
                raise TargetMiss(
                    f"Expected at most 5 SELECTs for one page, got {stats}"
                )

    asyncio.run(run())


@pytest.mark.xfail(
    strict=True, raises=TargetMiss, reason="Per-turn history and access queries"
)
def test_history_reads():
    async def run():
        async with database() as (owner, _):
            lib = await MediaLib.create(
                name="TV", dir="/synthetic/tv", lib_type="tv_show", priority=1
            )
            chat = await AssistantConversation.create(
                user_id=owner.id, title="TV", active_request="active"
            )
            await AssistantTurn.bulk_create(
                [
                    AssistantTurn(
                        conversation=chat,
                        request_id=f"turn-{i}",
                        prompt=f"read-{i}",
                        content="OK",
                        status="complete",
                        resource_ids=[media_resource(lib.id)],
                    )
                    for i in range(100)
                ]
            )
            current = await AssistantTurn.create(
                conversation=chat, request_id="active", prompt="Continue", model=MODEL
            )
            schemas = tools.tool_schemas(owner, media_change={"review_media_batch"})

            async with measure_reads() as stats:
                messages, _, compacted = await history.prepare_context(
                    None,
                    current,
                    owner,
                    SYSTEM_PROMPT,
                    schemas,
                    AIProviderPreset.DEEPSEEK,
                )

            assert not compacted
            assert [
                m["content"] for m in messages if m["content"].startswith("read-")
            ] == [f"read-{i}" for i in range(100)]
            assert messages[-1]["content"] == current.prompt
            assert 0 < stats["selects"] <= 202
            if stats["selects"] > 10:
                raise TargetMiss(
                    f"Expected at most 10 SELECTs for history, got {stats}"
                )

    asyncio.run(run())


async def replay(monkeypatch, batches, preset=None):
    """Run a fixed sequence of reads through real tool dispatch and context assembly.

    Args:
        monkeypatch: Scoped SDK transport replacement.
        batches: Requested tools grouped by model round.
        preset: Cloud provider preset or the default local budget.

    Returns:
        Actual tool names offered to each provider request, including the last.
    """
    catalogs = []

    def handler(upstream):
        body = loads(upstream.content)
        index = len(catalogs)
        offered = {entry["function"]["name"] for entry in body.get("tools", [])}
        catalogs.append(offered if body.get("tool_choice") != "none" else set())
        if index == len(batches):
            return response([chunk({"role": "assistant", "content": "Done"}, "stop")])
        calls = [
            call_delta(name, dumps(args).decode(), id=f"step-{index}-{i}", index=i)
            for i, (name, args) in enumerate(batches[index])
        ]
        return response(
            [chunk({"role": "assistant", "tool_calls": calls}, "tool_calls")]
        )

    async with application() as app:
        configure(monkeypatch, handler, preset=preset, cloud_budget=True)
        await stored_plan()
        user = app.shared_ctx.sessions["admin"]
        chat = await Sessions.create(
            ConversationCreate.model_validate({"model": MODEL}), user
        )
        events = [
            event
            async for event in AssistantService.persistent_stream(
                chat["id"], request(), user
            )
        ]

    assert events[-1].event == "done", events[-1].data
    results = [e.data for e in events if e.event == "tool_result"]
    assert [r["name"] for r in results if r["ok"]] == [
        name for batch in batches for name, _ in batch
    ]
    assert len(catalogs) == len(batches) + 1
    for catalog, batch in zip(catalogs[:-1], batches, strict=True):
        assert {name for name, _ in batch} <= catalog
    return catalogs


@pytest.mark.xfail(
    strict=True, raises=TargetMiss, reason="Lost review on domain re-entry"
)
@pytest.mark.parametrize(
    ("domain", "listing", "review"),
    [
        ("media", "list_media_libraries", "review_library_scan"),
        ("downloads", "list_download_tasks", "review_download_task_action"),
        ("workflows", "list_workflow_jobs", "review_workflow_schedule"),
    ],
)
def test_return_to_domain(monkeypatch, domain, listing, review):
    batches = [
        [(listing, {})],
        [("discover_actions", {"domain": "personal"})],
        [("get_personal_preferences", {})],
        [("discover_actions", {"domain": domain})],
        [(listing, {})],
    ]
    catalogs = asyncio.run(replay(monkeypatch, batches))

    assert review in catalogs[1]
    assert "discover_actions" in catalogs[-1]
    if review not in catalogs[-1]:
        raise TargetMiss(f"{review} disappeared after returning to {domain}")


@pytest.mark.parametrize(
    "preset",
    [
        pytest.param(
            None,
            id="local",
            marks=pytest.mark.xfail(
                strict=True,
                raises=TargetMiss,
                reason="Mixed tools exceed the local input budget",
            ),
        ),
        AIProviderPreset.DEEPSEEK,
    ],
)
def test_mixed_reads(monkeypatch, preset):
    batch = [
        ("list_workflow_jobs", {}),
        ("list_download_tasks", {}),
        ("list_media_libraries", {}),
        ("list_workflows", {}),
    ]
    catalogs = asyncio.run(replay(monkeypatch, [batch], preset))

    if not catalogs[-1]:
        raise TargetMiss("Four successful reads forced a tools-free final answer")
    assert "discover_actions" in catalogs[-1]


@pytest.mark.xfail(strict=True, raises=TargetMiss, reason="Missing field guidance")
def test_invalid_section():
    result = asyncio.run(
        tools.execute_tool(
            "get_media_item",
            '{"item_id":1,"section":"untrusted-value"}',
            ADMIN,
            conversation_id=1,
            call_id="section",
        )
    )

    assert not result["ok"] and result["error"]["code"] == "bad_request"
    guidance = result["error"]["guidance"]
    assert "untrusted-value" not in guidance
    if "section" not in guidance:
        raise TargetMiss("The model cannot identify the invalid field")
