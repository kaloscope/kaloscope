"""Reproduce observed assistant regressions without calling a model provider."""

import asyncio

import pytest

from app.core.ai import history, queries, tools
from app.models.ai import AIProviderPreset
from app.models.assistant import (
    AssistantConversation,
    AssistantToolCall,
    AssistantTurn,
    ConversationCreate,
    media_resource,
)
from app.models.media import MediaItem, MediaLib
from app.models.user import Permissions, UserRole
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
            assert 0 < stats["selects"] <= 5, stats

    asyncio.run(run())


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
            assert 0 < stats["selects"] <= 10, stats

    asyncio.run(run())


def test_mixed_history():
    async def run():
        async with database() as (owner, _):
            lib = await MediaLib.create(
                name="TV", dir="/synthetic/tv", lib_type="tv_show", priority=1
            )
            chat = await AssistantConversation.create(user_id=owner.id, title="TV")
            ref = media_resource(lib.id)
            for key, refs in (
                ("first", [ref]),
                ("private", [ref, "admin:downloads"]),
                ("unknown", ["unknown:1"]),
                ("missing", [ref, media_resource(lib.id + 1)]),
                ("second", [ref]),
            ):
                turn = await AssistantTurn.create(
                    conversation=chat,
                    request_id=key,
                    prompt=key,
                    content=f"answer-{key}",
                    status="complete",
                    resource_ids=refs,
                )
                for index, state in enumerate(["complete", "running", "error"]):
                    await AssistantToolCall.create(
                        turn=turn,
                        call_id=f"call-{key}-{index}",
                        name="get_media_item",
                        arguments="{}",
                        status=state,
                    )
            owner.role = UserRole.USER
            owner.perms = Permissions(media_lib_ids=[lib.id, lib.id + 1])
            current = await Sessions.begin(chat.id, request("current"), owner)
            async with measure_reads() as stats:
                messages, _, _ = await history.prepare_context(
                    None, current, owner, "system", [], None
                )
            text = dumps(messages).decode()
            assert all(key not in text for key in ("private", "unknown", "missing"))
            assert "call-first-1" not in text
            assert (
                text.index("call-first-0")
                < text.index("call-first-2")
                < text.index("call-second-0")
            )
            assert current.resource_ids == [ref]
            assert 0 < stats["selects"] <= 6, stats

            owner.perms = Permissions()
            revised, _, _ = await history.prepare_context(
                None, current, owner, "system", [], None
            )
            assert "call-" not in dumps(revised).decode()

    asyncio.run(run())


async def replay(monkeypatch, batches, preset=None, *, prompt="Continue"):
    """Run a fixed sequence of reads through real tool dispatch and context assembly.

    Args:
        monkeypatch: Scoped SDK transport replacement.
        batches: Requested tools grouped by model round.
        preset: Cloud provider preset or the default local budget.
        prompt: User request establishing the turn's initial focus.

    Returns:
        Actual tool names offered to each provider request, including the last.
    """
    catalogs = []

    def handler(upstream):
        body = loads(upstream.content)
        assert (
            history.context_size(
                [{"role": "system", "content": SYSTEM_PROMPT}], body.get("tools", [])
            )
            <= 24796
        )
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
        monkeypatch.setattr(queries, "lib_watcher", lambda: app.ctx.lib_watcher)
        await stored_plan()
        user = app.shared_ctx.sessions["admin"]
        chat = await Sessions.create(
            ConversationCreate.model_validate({"model": MODEL}), user
        )
        events = [
            event
            async for event in AssistantService.persistent_stream(
                chat["id"], request(prompt=prompt), user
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
    assert review not in catalogs[2] | catalogs[3]
    assert review in catalogs[4]
    assert "discover_actions" in catalogs[-1]
    assert review in catalogs[-1]


@pytest.mark.parametrize(
    "preset", [None, AIProviderPreset.DEEPSEEK], ids=["local", "deepseek"]
)
def test_mixed_reads(monkeypatch, preset):
    batch = [
        ("list_workflow_jobs", {}),
        ("list_download_tasks", {}),
        ("list_media_libraries", {}),
        ("list_workflows", {}),
    ]
    catalogs = asyncio.run(
        replay(
            monkeypatch,
            [
                batch,
                [("list_media_libraries", {})],
                [("discover_actions", {"domain": "downloads"})],
            ],
            preset,
        )
    )

    assert all("discover_actions" in names for names in catalogs)
    assert "validate_download_plan" in catalogs[1]
    assert "review_library_scan" in catalogs[2]
    assert "review_download_task_action" in catalogs[3]


@pytest.mark.parametrize("preset", [None, AIProviderPreset.DEEPSEEK])
def test_subscription_detour(monkeypatch, preset):
    catalogs = asyncio.run(
        replay(
            monkeypatch,
            [
                [("discover_actions", {"domain": "workspace"})],
                [("inspect_workspace", {"topic": "actions"})],
                [("list_workflows", {"category": "indexer"})],
            ],
            preset,
            prompt="帮我订阅《Lantern》",
        )
    )

    assert "inspect_workspace" in catalogs[2]
    assert {
        "get_download_plan_options",
        "search_indexer",
        "validate_download_plan",
    } <= catalogs[-1]
    assert "review_workspace_change" not in catalogs[-1]


@pytest.mark.parametrize(
    ("fields", "expected"),
    [
        ({"keyword": "untrusted"}, ["plan.graph_id", "plan.downloader_id"]),
        (
            {
                "graph_id": 1,
                "downloader_id": 1,
                "keyword": "untrusted",
                "dir": "/synthetic",
                "interval_num": 0,
                "transfer_method": "untrusted",
            },
            ["plan.interval_num", "plan.transfer_method"],
        ),
    ],
)
def test_plan_guidance(fields, expected):
    result = asyncio.run(
        tools.execute_tool(
            "validate_download_plan",
            dumps({"plan": fields}).decode(),
            ADMIN,
            conversation_id=1,
            call_id="invalid",
        )
    )

    guidance = result["error"]["guidance"]
    assert all(key in guidance for key in expected)
    assert "untrusted" not in guidance
    assert len(guidance) <= 450


def test_question_guidance():
    result = asyncio.run(
        tools.execute_tool(
            "ask_user",
            dumps(
                {
                    "questions": [
                        {
                            "title": "pick",
                            "options": [{"label": "one", "untrusted": "value"}],
                        }
                    ]
                }
            ).decode(),
            ADMIN,
            conversation_id=1,
            call_id="invalid",
        )
    )

    guidance = result["error"]["guidance"]
    assert "questions[0].options[0].detail" in guidance
    assert "untrusted" not in guidance and "value" not in guidance


def test_misplaced_option():
    plan = {
        "keyword": "Lantern",
        "graph_id": 1,
        "downloader_id": 1,
        "dir": "/synthetic",
        "interval_num": 6,
        "ingest_workflow_id": 1,
        "untrusted": "private-input",
    }
    result = asyncio.run(
        tools.execute_tool(
            "validate_download_plan",
            dumps({"plan": plan}).decode(),
            ADMIN,
            conversation_id=1,
            call_id="misplaced",
        )
    )

    guidance = result["error"]["guidance"]
    assert "ingest_workflow_id" in guidance and "top level" in guidance
    assert "untrusted" not in guidance and "private-input" not in guidance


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
    assert all(
        key in guidance for key in ("section", "summary", "metadata", "children")
    )


@pytest.mark.parametrize(
    ("arguments", "expected"),
    [
        ({"item_id": "untrusted-value"}, "item_id"),
        ({"item_id": 1, "limit": 2001}, "2000"),
        ({"item_id": 1, "untrusted-key": "untrusted-value"}, "extra"),
        ({}, "item_id"),
    ],
)
def test_argument_guidance(arguments, expected):
    result = asyncio.run(
        tools.execute_tool(
            "get_media_item",
            dumps(arguments).decode(),
            ADMIN,
            conversation_id=1,
            call_id="guidance",
        )
    )
    assert not result["ok"] and result["error"]["code"] == "bad_request"
    guidance = result["error"]["guidance"]
    assert expected in guidance.lower()
    assert "untrusted" not in guidance
