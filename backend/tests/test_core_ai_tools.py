"""Unit tests for assistant tool grants and shared workflow services."""

import asyncio
import json
from contextlib import asynccontextmanager
from itertools import product
from types import SimpleNamespace
from typing import cast
from unittest.mock import AsyncMock, Mock

import pytest
from jsonschema import Draft202012Validator

from app.core.ai import catalog, history, tools
from app.core.ai.documents import graph_outline
from app.core.exceptions import ErrorCode
from app.models.assistant import (
    AssistantConversation,
    AssistantProposal,
    AssistantSnapshot,
    AssistantToolCall,
    AssistantTurn,
)
from app.models.flow import (
    FlowDraftRevision,
    FlowGraph,
    FlowJob,
    FlowLog,
    FlowRepository,
    FlowTemplate,
    GraphCategory,
    GraphState,
)
from app.models.user import Permissions, User, UserInfo, UserRole
from app.services.assistant import SYSTEM_PROMPT
from tests.helpers import memory_db

ADMIN = cast(UserInfo, SimpleNamespace(id=1, role=UserRole.ADMIN))
CREATE = {"name": "Nightly scan", "category": "schedule", "description": "Scan daily"}


@asynccontextmanager
async def database():
    """Create an isolated database with an owned tool conversation.

    Yields:
        Control while the account and conversation fixtures are available.
    """
    async with memory_db():
        await User.create(
            id=ADMIN.id, username="owner", password="unused", role="admin"
        )
        await AssistantConversation.create(id=1, user_id=ADMIN.id, title="Tool fixture")
        yield


@pytest.mark.parametrize(
    ("error", "code", "level"),
    [
        (RuntimeError("broken index"), "internal_server_error", "ERROR"),
        (KeyError("broken index"), "bad_request", "WARNING"),
        (TypeError("broken index"), "bad_request", "WARNING"),
    ],
)
def test_tool_crash(monkeypatch, caplog, error, code, level):
    monkeypatch.setattr(tools, "read_history", AsyncMock(side_effect=error))

    result = asyncio.run(
        tools.execute_tool(
            "read_conversation_history", "{}", ADMIN, conversation_id=1, call_id="crash"
        )
    )

    assert result["error"]["code"] == code
    assert "broken index" not in json.dumps(result)
    record = caplog.records[-1]
    assert "call=crash tool=read_conversation_history" in record.getMessage()
    assert record.levelname == level
    assert record.exc_info and record.exc_info[1] is error


async def record_call(call_id: str, retry_of: AssistantTurn | None = None):
    """Persist a running tool call in a new turn, as the runtime does before execution.

    Args:
        call_id: Server-generated tool call identifier.
        retry_of: Earlier incomplete turn repeated by the new turn.

    Returns:
        The turn that owns the running call.
    """
    turn = await AssistantTurn.create(
        conversation_id=1,
        request_id=call_id,
        prompt="Create a workflow",
        retry_of=retry_of.id if retry_of else None,
    )
    await AssistantToolCall.create(
        turn_id=turn.id, call_id=call_id, name="create_workflow_draft", arguments="{}"
    )
    return turn


async def create(arguments=None, call_id="create", user=ADMIN):
    """Run the creation tool for an already recorded call.

    Args:
        arguments: Tool arguments; the default describes a valid new workflow.
        call_id: Recorded tool call identifier.
        user: Account executing the tool.

    Returns:
        The sanitized tool result.
    """
    return await tools.execute_tool(
        "create_workflow_draft",
        json.dumps(arguments or CREATE),
        user,
        conversation_id=1,
        call_id=call_id,
    )


def test_grants():
    reader = cast(UserInfo, SimpleNamespace(role=UserRole.USER))
    read_names = {tool["function"]["name"] for tool in tools.tool_schemas(reader)}
    admin_names = {tool["function"]["name"] for tool in tools.tool_schemas(ADMIN)}

    assert read_names == set()
    assert admin_names == {
        "discover_actions",
        "list_workflows",
        "list_workflow_jobs",
        "get_workflow",
        "get_workflow_logs",
        "read_workflow_log",
        "read_workflow_snapshot",
        "read_conversation_history",
        "list_node_types",
        "get_workflow_reference",
        "validate_workflow_template",
        "list_media_libraries",
        "list_media_items",
        "get_media_item",
        "get_watch_progress",
        "get_download_plan",
        "list_download_plans",
        "navigate",
        "list_download_tasks",
        "get_download_task",
        "validate_workflow",
        "preview_workflow_draft",
        "create_workflow_draft",
        "probe_http_request",
    }
    assert all("save" not in name and "publish" not in name for name in admin_names)

    # creation accepts metadata only; generated content goes through canvas edits
    assert set(tools.WorkflowCreate.model_fields) == {
        "name",
        "category",
        "description",
        "template_id",
    }


@pytest.mark.parametrize("domain", list(tools.DOMAIN_TOOLS))
def test_domain_catalog(domain):
    for principal in (ADMIN, cast(UserInfo, SimpleNamespace(role=UserRole.USER))):
        offered = {
            item["function"]["name"]
            for item in tools.tool_schemas(principal, domain=domain)
        }
        report = asyncio.run(
            tools.execute_tool(
                "discover_actions",
                json.dumps({"domain": domain}),
                principal,
                conversation_id=1,
                call_id="discover",
            )
        )
        if principal.role != UserRole.ADMIN:
            assert not offered and report["error"]["code"] == "forbidden"
            continue
        assert report["ok"]
        assert set(report["data"]["tools"]) == offered - {
            "navigate",
            "discover_actions",
            "ask_user",
        } | ({"ask_user"} if domain == "questions" else set())
    assert fixed_size(domain=domain) <= 24796


def test_workspace_catalog():
    names = {
        tool["function"]["name"] for tool in tools.tool_schemas(ADMIN, workspace=True)
    }
    assert {
        "discover_actions",
        "inspect_workspace",
        "review_workspace_change",
        "get_media_batch",
        "cancel_media_batch",
    } <= names
    assert fixed_size(workspace=True) <= 24796


@pytest.mark.parametrize(
    ("page", "selection", "expected"),
    [
        ("active_downloads", [1], True),
        ("completed_downloads", [1, 2], True),
        ("completed_downloads", [], False),
        ("media_library", [1], False),
    ],
)
@pytest.mark.parametrize("budget", [32000, history.CLOUD_INPUT_TOKENS])
def test_selected_task(page, selection, expected, budget):
    state = catalog.AssistantCatalog.for_turn(
        reviewed=set(),
        context={"page_type": page, "selected_ids": selection},
        direct_download=False,
        input_budget=budget,
        cloud_input_tokens=history.CLOUD_INPUT_TOKENS,
    )
    profile = state.initial_profile()
    offered = {
        entry["function"]["name"]
        for entry in tools.tool_schemas(ADMIN, profile=profile)
    }

    assert ("diagnose_download_ingestion" in offered) == expected
    assert not offered & catalog.TASK_ACTION_TOOLS
    assert fixed_size(profile=profile) <= 24796


def test_catalog_failure_recovery():
    def build(profile: catalog.CatalogProfile):
        return tools.tool_schemas(ADMIN, profile=profile)

    def names(schemas):
        return {entry["function"]["name"] for entry in schemas}

    ws_catalog = catalog.AssistantCatalog.for_turn(
        reviewed=set(),
        context=None,
        direct_download=False,
        input_budget=32000,
        cloud_input_tokens=history.CLOUD_INPUT_TOKENS,
    )
    schemas = build(ws_catalog.initial_profile())
    schemas = ws_catalog.on_tool_result(
        "discover_actions",
        {"ok": True, "data": {"domain": "workspace", "tools": []}},
        build=build,
        schemas=schemas,
        answer_only=False,
        subscription_answer=False,
        allow_answer_tool=lambda _name, _sub: True,
    )
    # the workspace domain includes direct template copies
    assert "create_workflow_draft" in names(schemas) and len(schemas) == 8
    schemas = ws_catalog.on_tool_result(
        "inspect_workspace",
        {"ok": False, "error": {"code": "bad_request"}},
        build=build,
        schemas=schemas,
        answer_only=False,
        subscription_answer=False,
        allow_answer_tool=lambda _name, _sub: True,
    )
    assert names(schemas) == catalog.WORKSPACE_FOCUS

    batch_catalog = catalog.AssistantCatalog.for_turn(
        reviewed={"review_media_batch"},
        context={"page_type": "web_search"},
        direct_download=False,
        input_budget=32000,
        cloud_input_tokens=history.CLOUD_INPUT_TOKENS,
    )
    schemas = build(batch_catalog.initial_profile())
    assert len(schemas) == 7
    schemas = batch_catalog.on_tool_result(
        "search_indexer",
        {"ok": False, "error": {"code": "bad_request"}},
        build=build,
        schemas=schemas,
        answer_only=False,
        subscription_answer=False,
        allow_answer_tool=lambda _name, _sub: True,
    )
    assert names(schemas) == catalog.BATCH_FOCUS


@pytest.mark.parametrize("selected", [False, True])
def test_ingestion_after_media(selected):
    state = catalog.AssistantCatalog(selected_task=selected)
    schemas = tools.tool_schemas(ADMIN, profile=state.initial_profile())
    steps = [] if selected else [("list_download_tasks", True)]
    steps.extend(
        [
            ("list_media_items", True),
            ("review_media_batch", True),
            ("review_media_batch", False),
        ]
    )

    for name, ok in steps:
        assert name in {entry["function"]["name"] for entry in schemas}
        schemas = state.on_tool_result(
            name,
            {"ok": ok, "data": {}},
            build=lambda profile: tools.tool_schemas(ADMIN, profile=profile),
            schemas=schemas,
            answer_only=False,
            subscription_answer=False,
            allow_answer_tool=lambda _name, _sub: True,
            schema_budget=24796
            - history.context_size([{"role": "system", "content": SYSTEM_PROMPT}], []),
        )
        offered = {entry["function"]["name"] for entry in schemas}
        assert "diagnose_download_ingestion" in offered
        if selected or state.batch:
            assert not offered & catalog.TASK_ACTION_TOOLS
        assert (
            history.context_size(
                [{"role": "system", "content": SYSTEM_PROMPT}], schemas
            )
            <= 24796
        )


@pytest.mark.parametrize("focus", ["workspace", "batch"])
def test_plan_recovery(focus):
    state = catalog.AssistantCatalog(
        plan_authoring=True,
        plan_only=True,
        preparing_download=True,
        **{focus: True},
    )
    schemas = state.on_tool_result(
        "validate_download_plan",
        {"ok": False, "error": {"code": "bad_request"}},
        build=lambda profile: tools.tool_schemas(ADMIN, profile=profile),
        schemas=tools.tool_schemas(ADMIN, **{focus: True}),
        answer_only=False,
        subscription_answer=False,
        allow_answer_tool=lambda _name, _sub: True,
    )

    offered = {entry["function"]["name"] for entry in schemas}
    assert {"validate_download_plan", "get_download_plan_options"} <= offered
    assert not {"review_media_batch", "review_workspace_change"} & offered
    assert not state.workspace and not state.batch


def test_plan_linked_tasks():
    profile = catalog.CatalogProfile(
        plan_only=True, plan_authoring=True, plan_change=True
    )
    schemas = tools.tool_schemas(ADMIN, profile=profile)
    offered = {schema["function"]["name"] for schema in schemas}

    assert {
        "get_download_plan",
        "list_download_tasks",
        "get_download_task",
        "diagnose_download_ingestion",
    } <= offered
    assert "review_download_task_action" not in offered
    assert "apply_download_task_action" not in offered

    state = catalog.AssistantCatalog(
        plan_only=True, plan_authoring=True, plan_change=True
    )
    unlocked = state.on_tool_result(
        "list_download_tasks",
        {"ok": True, "data": {"items": [{"id": 1}]}},
        build=lambda profile: tools.tool_schemas(ADMIN, profile=profile),
        schemas=schemas,
        answer_only=False,
        subscription_answer=False,
        allow_answer_tool=lambda _name, _sub: True,
    )
    following = {entry["function"]["name"] for entry in unlocked}
    assert {
        "get_download_plan",
        "get_download_task",
        "review_download_task_action",
    } <= following
    assert not following & {"create_download_plan", "create_download_task"}


def test_catalog_profile_immutable():
    allowed = {"review_media_batch"}
    profile = catalog.CatalogProfile(media_change=allowed)
    before = {s["function"]["name"] for s in tools.tool_schemas(ADMIN, profile=profile)}

    allowed.add("review_media_rescrape")
    after = {s["function"]["name"] for s in tools.tool_schemas(ADMIN, profile=profile)}

    assert isinstance(profile.media_change, frozenset)
    assert after == before
    assert "review_media_rescrape" not in after
    assert catalog.CatalogProfile(media_change=True).media_change is True
    assert catalog.CatalogProfile(media_change=False).media_change is False


def test_batch_delete_mode():
    for focused in (True, False):
        schemas = tools.tool_schemas(ADMIN, media_change=True, batch=focused)
        batch = next(
            s["function"]
            for s in schemas
            if s["function"]["name"] == "review_media_batch"
        )
        assert "delete_files" in batch["parameters"]["properties"]
    change = {"library_id": 1, "operation": "delete", "item_ids": [1]}
    with pytest.raises(ValueError, match="delete_files"):
        tools.BatchReview.model_validate(change)
    assert (
        tools.BatchReview.model_validate({**change, "delete_files": False}).delete_files
        is False
    )


def test_schema_isolation(monkeypatch):
    generate = Mock(wraps=tools.IndexerSearch.model_json_schema)
    monkeypatch.setattr(tools.IndexerSearch, "model_json_schema", generate)
    tools._parameter_schema.cache_clear()
    first = {
        tool["function"]["name"]: tool["function"]
        for tool in tools.tool_schemas(ADMIN, plan_authoring=True)
    }
    first["search_indexer"]["parameters"]["properties"].pop("sources")

    second = {
        tool["function"]["name"]: tool["function"]
        for tool in tools.tool_schemas(ADMIN, plan_authoring=True, plan_only=True)
    }

    generate.assert_called_once_with()
    assert "sources" in second["search_indexer"]["parameters"]["properties"]
    assert "get_media_item" in first and "get_media_item" not in second
    reader = cast(UserInfo, SimpleNamespace(role=UserRole.USER))
    assert tools.tool_schemas(reader, plan_authoring=True) == []


def test_compact_schemas():
    encoded = json.dumps(tools.tool_schemas(ADMIN))
    schemas = {
        tool["function"]["name"]: tool["function"]["parameters"]
        for tool in json.loads(encoded)
    }

    assert '"title": "' not in encoded
    assert '"discriminator"' not in encoded
    assert str(2**53 - 1) not in encoded
    assert '"default": null' not in encoded
    assert all("description" not in schema for schema in schemas.values())
    # categories are documented once; other tools list their values only
    assert "description" in schemas["create_workflow_draft"]["properties"]["category"]
    assert all(
        "description" not in definition
        for name in ("list_workflows", "list_node_types", "list_download_tasks")
        for key, definition in schemas[name]["properties"].items()
        if key in {"category", "ordering"}
    )

    state = schemas["list_workflows"]["properties"]["state"]
    assert state["type"] == ["string", "null"]
    assert state["enum"] == ["draft", "modified", "published", None]
    assert "Not execution status" in state["description"]

    workflow_id = schemas["get_workflow"]["properties"]["workflow_id"]
    assert schemas["get_workflow"]["required"] == ["workflow_id"]
    assert workflow_id == {"exclusiveMinimum": 0, "type": "integer"}

    edits = schemas["preview_workflow_draft"]["properties"]["changes"]["items"]["oneOf"]
    operations = {edit["properties"]["op"]["const"]: edit for edit in edits}
    assert set(operations) == {
        "set_field",
        "remove_field",
        "add_node",
        "remove_node",
        "move_node",
        "add_edge",
        "remove_edge",
    }
    assert operations["set_field"]["properties"]["field_id"]["pattern"] == "^[^$].*$"
    assert "data.$schema" in operations["add_node"]["properties"]["node"]["description"]
    assert schemas["list_media_items"]["properties"]["page_size"]["maximum"] == 50


def fixed_size(**flags) -> int:
    """Measure the system prompt and one tool catalog as the budget counts them.

    Args:
        **flags: Gating flags selecting the catalog state.

    Returns:
        Bytes every request in that state spends before any conversation content.
    """
    return history.context_size(
        [{"role": "system", "content": SYSTEM_PROMPT}],
        tools.tool_schemas(ADMIN, **flags),
    )


@pytest.mark.parametrize(
    "flags",
    [
        {},
        {"media_change": True},
        {"task_action": True},
        {"schedule": True},
        {"plan_change": True},
        {"plan_authoring": True},
        {"plan_authoring": True, "plan_only": True},
        {"plan_authoring": True, "plan_only": True, "plan_change": True},
        {
            "plan_authoring": True,
            "plan_only": True,
            "plan_change": True,
            "task_action": True,
        },
        {"authoring": True},
        {"authoring": True, "trial": True},
    ],
)
def test_floor_catalog(flags):
    # a larger budget buys working memory, never more fixed text: no mode or
    # single unlock may outgrow the largest one measured at the 32,000 floor
    assert fixed_size(**flags) <= 24796


def test_cloud_catalog():
    names = ("trial", "schedule", "plan_change", "task_action", "media_change")
    modes = (
        {},
        {"plan_authoring": True},
        {"plan_authoring": True, "plan_only": True},
        {"authoring": True},
    )

    largest = max(
        fixed_size(**mode, **dict(zip(names, values, strict=True)))
        for mode in modes
        for values in product((False, True), repeat=len(names))
    )

    # every combination still leaves the hosted budget its turn-start reserve
    allowance = history.CLOUD_INPUT_TOKENS - history.DEFAULT_OUTPUT_TOKENS
    assert largest <= allowance - 4096


@pytest.mark.parametrize(
    ("name", "arguments", "role", "code"),
    [
        ("save_workflow_draft", "{}", UserRole.ADMIN, ErrorCode.FORBIDDEN),
        ("preview_workflow_draft", "{}", UserRole.USER, ErrorCode.FORBIDDEN),
        (
            "create_workflow_draft",
            '{"name":"New","category":"schedule","description":"Purpose"}',
            UserRole.USER,
            ErrorCode.FORBIDDEN,
        ),
        ("list_workflows", '{"page_size":101}', UserRole.ADMIN, ErrorCode.BAD_REQUEST),
        (
            "list_workflows",
            '{"ordering":"draft"}',
            UserRole.ADMIN,
            ErrorCode.BAD_REQUEST,
        ),
        ("get_workflow", '{"workflow_id":true}', UserRole.ADMIN, ErrorCode.BAD_REQUEST),
        ("get_workflow", '{"workflow_id":"1"}', UserRole.ADMIN, ErrorCode.BAD_REQUEST),
        (
            "get_workflow",
            '{"workflow_id":1,"user_id":2}',
            UserRole.ADMIN,
            ErrorCode.BAD_REQUEST,
        ),
        ("list_workflows", "broken JSON", UserRole.ADMIN, ErrorCode.BAD_REQUEST),
    ],
)
def test_rejected(monkeypatch, name, arguments, role, code):
    read = AsyncMock()
    monkeypatch.setattr(tools.FlowGraphService, "get_details", read)
    result = asyncio.run(
        tools.execute_tool(
            name,
            arguments,
            cast(UserInfo, SimpleNamespace(role=role)),
            conversation_id=1,
            call_id="test",
        )
    )

    assert result["ok"] is False
    assert result["error"]["code"] == code
    read.assert_not_awaited()


def test_account_scope():
    async def run():
        async with database():
            visible = await FlowGraph.create(
                name="Visible", category=GraphCategory.INDEXER, state=GraphState.DRAFT
            )
            private = await FlowGraph.create(
                name="Private", category=GraphCategory.SCHEDULE, state=GraphState.DRAFT
            )
            reader = cast(
                UserInfo,
                SimpleNamespace(
                    id=ADMIN.id,
                    role=UserRole.USER,
                    perms=Permissions(indexer_ids=[visible.id]),
                ),
            )

            listing = await tools.execute_tool(
                "list_workflows", "{}", ADMIN, conversation_id=1, call_id="test"
            )
            details = await tools.execute_tool(
                "get_workflow",
                json.dumps({"workflow_id": visible.id}),
                ADMIN,
                conversation_id=1,
                call_id="test",
            )
            denied = await tools.execute_tool(
                "get_workflow",
                json.dumps({"workflow_id": private.id}),
                reader,
                conversation_id=1,
                call_id="test",
            )
            logs = await tools.execute_tool(
                "get_workflow_logs",
                json.dumps({"workflow_id": private.id}),
                reader,
                conversation_id=1,
                call_id="test",
            )

            assert listing["ok"] is True
            assert {item["id"] for item in listing["data"]["items"]} == {
                visible.id,
                private.id,
            }
            assert details["ok"] is True
            assert details["data"]["id"] == visible.id
            assert details["data"]["graph_source"] == "saved_draft"
            assert isinstance(details["data"]["created_at"], str)
            snapshot = await AssistantSnapshot.get(
                id=details["data"]["base"]["snapshot_id"]
            )
            assert snapshot.conversation_id == 1
            assert snapshot.workflow_id == visible.id
            assert snapshot.document == {"nodes": [], "edges": []}
            assert denied["error"]["code"] == ErrorCode.FORBIDDEN
            assert logs["error"]["code"] == ErrorCode.FORBIDDEN
            assert "Private" not in json.dumps(denied)

    asyncio.run(run())


@pytest.mark.parametrize(
    ("ordering", "expected"),
    [("name", ["Alpha", "Zulu"]), ("-name", ["Zulu", "Alpha"])],
)
def test_list_ordering(ordering, expected):
    async def run():
        async with database():
            for name in ["Zulu", "Alpha"]:
                await FlowGraph.create(
                    name=name, category=GraphCategory.SCHEDULE, state=GraphState.DRAFT
                )

            names = []
            for page in [1, 2]:
                result = await tools.execute_tool(
                    "list_workflows",
                    json.dumps(
                        {
                            "ordering": ordering,
                            "page_num": page,
                            "page_size": 1,
                        }
                    ),
                    ADMIN,
                    conversation_id=1,
                    call_id="test",
                )
                assert result["ok"] is True
                names.extend(item["name"] for item in result["data"]["items"])

            assert names == expected

    asyncio.run(run())


@pytest.mark.parametrize(
    "arguments",
    [
        {"page": "https://example.test"},
        {"page": "workflows", "url": "//example.test"},
        {"page": "workflow_designer"},
        {"page": "workflows", "resource_id": 1},
        {"page": "workflow_designer", "resource_id": True},
        {"page": "workflow_designer", "resource_id": 2**53},
        {"page": "workflow_logs", "resource_id": 1},
        {"page": "media_library"},
        {"page": "media_item", "resource_id": "1"},
    ],
)
def test_invalid_navigation(arguments):
    result = asyncio.run(
        tools.execute_tool(
            "navigate", json.dumps(arguments), ADMIN, conversation_id=1, call_id="test"
        )
    )

    assert result["ok"] is False
    assert result["error"]["code"] == "bad_request"


def test_navigation_scope():
    async def run():
        async with database():
            graph = await FlowGraph.create(
                name="Visible", category=GraphCategory.INDEXER, state=GraphState.DRAFT
            )
            reader = cast(
                UserInfo,
                SimpleNamespace(
                    role=UserRole.USER, perms=Permissions(indexer_ids=[graph.id])
                ),
            )
            denied = cast(
                UserInfo, SimpleNamespace(role=UserRole.USER, perms=Permissions())
            )
            args = json.dumps({"page": "workflow_designer", "resource_id": graph.id})

            edit = await tools.execute_tool(
                "navigate", args, ADMIN, conversation_id=1, call_id="test"
            )
            view = await tools.execute_tool(
                "navigate", args, reader, conversation_id=1, call_id="test"
            )
            failure = await tools.execute_tool(
                "navigate", args, denied, conversation_id=1, call_id="test"
            )
            listing = await tools.execute_tool(
                "navigate",
                '{"page":"workflows"}',
                reader,
                conversation_id=1,
                call_id="test",
            )

            assert edit["data"]["path"] == f"/settings/workflows/graphs/{graph.id}"
            assert view["error"]["code"] == "forbidden"
            assert listing["error"]["code"] == "forbidden"
            assert failure["error"]["code"] == "forbidden"

    asyncio.run(run())


def test_preview_does_not_write():
    async def run():
        async with database():
            graph = await FlowGraph.create(
                name="Example",
                category=GraphCategory.SCHEDULE,
                state=GraphState.DRAFT,
                draft={"nodes": [], "edges": []},
            )
            document = {
                "nodes": [{"id": "http", "data": {"$schema": "http", "url": ""}}],
                "edges": [],
            }

            validation = await tools.execute_tool(
                "validate_workflow",
                json.dumps({"workflow_id": graph.id, "draft_version": 0}),
                ADMIN,
                conversation_id=1,
                call_id="test",
            )
            preview = await tools.execute_tool(
                "preview_workflow_draft",
                json.dumps(
                    {
                        "workflow_id": graph.id,
                        "draft_version": 0,
                        "changes": [{"op": "add_node", "node": document["nodes"][0]}],
                    }
                ),
                ADMIN,
                conversation_id=1,
                call_id="test",
            )
            conflict = await tools.execute_tool(
                "preview_workflow_draft",
                json.dumps(
                    {
                        "workflow_id": graph.id,
                        "draft_version": 1,
                        "changes": [],
                    }
                ),
                ADMIN,
                conversation_id=1,
                call_id="test",
            )

            assert validation["ok"] is True
            assert validation["data"]["valid"] is False
            assert validation["data"]["readiness"]["status"] == "empty"
            assert preview["ok"] is True
            assert preview["data"]["changes"][0]["kind"] == "node"
            assert preview["data"]["changes"][0]["changed_paths"] == [""]
            assert preview["data"]["changes"][0]["changed_path_count"] == 1
            assert preview["data"]["validation"]["executed"] is False
            assert preview["data"]["validation"]["readiness"]["status"] == "invalid"
            assert preview["data"]["pre_existing_change_count"] == 0
            assert preview["data"]["change_count"] == 1
            assert "proposal_id" not in preview["data"]

            snapshot = await AssistantSnapshot.get(
                id=preview["data"]["proposal_snapshot_id"]
            )
            assert snapshot.document["nodes"][0]["id"] == "http"
            assert await AssistantProposal.all().count() == 0
            assert conflict["error"]["code"] == ErrorCode.FLOW_DRAFT_CONFLICT

            await graph.refresh_from_db()
            assert graph.draft == {"nodes": [], "edges": []}
            assert graph.draft_version == 0
            assert await FlowDraftRevision.all().count() == 0

    asyncio.run(run())


EDGE = {
    "id": "e",
    "source": "a",
    "sourceHandle": "out",
    "target": "b",
    "targetHandle": "in",
}


@pytest.mark.parametrize(
    ("change", "reason"),
    [
        (
            {"op": "set_field", "node_id": "x", "field_id": "url", "value": ""},
            "Node 'x' does not exist",
        ),
        (
            {"op": "remove_field", "node_id": "a", "field_id": "url"},
            "Node 'a' has no field 'url'",
        ),
        ({"op": "remove_node", "node_id": "a"}, "edges of node 'a' first: 'e'."),
        (
            {"op": "add_node", "node": {"id": "a", "data": {"$schema": "http"}}},
            "Node 'a' already exists",
        ),
        (
            {"op": "add_edge", "edge": EDGE},
            "Edge 'e' already exists",
        ),
        ({"op": "remove_edge", "edge_id": "x"}, "Edge 'x' does not exist"),
    ],
    ids=["node", "field", "connected", "same_node", "same_edge", "edge"],
)
def test_rejected_change(change, reason):
    async def run():
        async with database():
            graph = await FlowGraph.create(
                name="Example",
                category=GraphCategory.SCHEDULE,
                state=GraphState.DRAFT,
                draft={
                    "nodes": [
                        {"id": name, "data": {"$schema": "http"}} for name in "ab"
                    ],
                    "edges": [EDGE],
                },
            )
            valid = {
                "op": "set_field",
                "node_id": "b",
                "field_id": "url",
                "value": "https://example.test",
            }

            result = await tools.execute_tool(
                "preview_workflow_draft",
                json.dumps(
                    {
                        "workflow_id": graph.id,
                        "draft_version": 0,
                        "changes": [valid, change, valid],
                    }
                ),
                ADMIN,
                conversation_id=1,
                call_id="test",
            )

            assert result["error"]["code"] == ErrorCode.BAD_REQUEST
            guidance = result["error"]["guidance"]
            assert guidance.startswith(f"changes[1] ({change['op']}): ")
            assert reason in guidance and "No change was applied" in guidance
            assert await AssistantSnapshot.all().count() == 0

    asyncio.run(run())


@pytest.mark.parametrize("value", [None, False, 1, "set_field", "add_node", {}, []])
def test_compact_constant(value):
    original = {"type": "string", "const": "set_field"}
    compact = tools.compact_schema(original)

    assert compact == {"const": "set_field"}
    assert Draft202012Validator(compact).is_valid(value) == Draft202012Validator(
        original
    ).is_valid(value)


def test_compact_property_names():
    schema = {
        "type": "object",
        "properties": {"type": {"type": "string"}, "const": {"type": "integer"}},
    }

    assert tools.compact_schema(schema) == schema


def test_compact_defaults():
    schema = {
        "type": "object",
        "additionalProperties": True,
        "properties": {
            "offset": {"type": "integer", "minimum": 0, "default": 0},
            "ordering": {"type": "string", "default": ""},
            "limit": {"type": "integer", "minimum": 1, "default": 10},
            "active": {"type": "boolean", "default": False},
            "strict": {"type": "object", "additionalProperties": False},
            "map": {"type": "object", "additionalProperties": {"type": "number"}},
            "default": {"type": "string"},
        },
    }

    compact = tools.compact_schema(schema)
    props = compact["properties"]
    assert "additionalProperties" not in compact
    assert props["offset"] == {"type": "integer", "minimum": 0}
    assert props["ordering"] == {"type": "string"}
    for name in ("limit", "active", "strict", "map", "default"):
        assert props[name] == schema["properties"][name]
    for value in ({}, {"extra": 1}, {"offset": -1}, {"strict": {"x": 1}}):
        assert Draft202012Validator(compact).is_valid(value) == Draft202012Validator(
            schema
        ).is_valid(value)


@pytest.mark.parametrize(
    "value", [None, "draft", "published", "unknown", 0, False, [], {}]
)
def test_compact_nullable(value):
    original = {
        "anyOf": [{"type": "string", "enum": ["draft", "published"]}, {"type": "null"}]
    }
    compact = tools.compact_schema(original)

    assert Draft202012Validator(compact).is_valid(value) == Draft202012Validator(
        original
    ).is_valid(value)


@pytest.mark.parametrize(
    "value", [None, False, 0, 1.5, "text", [], {}, {"nested": [None, {"x": True}]}]
)
def test_compact_json_values(value):
    original = tools.WorkflowPreview.model_json_schema()
    compact = next(
        item["function"]["parameters"]
        for item in tools.tool_schemas(ADMIN)
        if item["function"]["name"] == "preview_workflow_draft"
    )
    document = {
        "workflow_id": 1,
        "draft_version": 0,
        "changes": [
            {"op": "set_field", "node_id": "http", "field_id": "body", "value": value}
        ],
    }

    assert Draft202012Validator(original).is_valid(document)
    assert Draft202012Validator(compact).is_valid(document)
    document["changes"][0]["field_id"] = "$schema"
    assert not Draft202012Validator(original).is_valid(document)
    assert not Draft202012Validator(compact).is_valid(document)


@pytest.mark.parametrize(
    ("name", "data"),
    [
        ("get_workflow", {"workflow_id": 0}),
        ("get_workflow", {"workflow_id": 1, "unknown": True}),
        ("list_workflows", {"category": None}),
        ("list_workflows", {"category": "indexer", "ordering": "-name"}),
        ("list_workflows", {"ordering": "unknown"}),
        ("create_workflow_draft", {"name": "X", "category": "bad", "description": "X"}),
        ("probe_http_request", {"request": {"url": "https://example.test"}}),
        ("probe_http_request", {"request": {"url": "", "timeout": 11}}),
        ("validate_workflow_template", {"template": "{}", "mode": "unknown"}),
    ],
)
def test_compact_arguments(name, data):
    original = tools.available_tools(ADMIN)[name].arguments.model_json_schema()
    compact = next(
        item["function"]["parameters"]
        for item in tools.tool_schemas(ADMIN)
        if item["function"]["name"] == name
    )

    assert Draft202012Validator(compact).is_valid(data) == Draft202012Validator(
        original
    ).is_valid(data)


def test_node_schema():
    original = tools.dumps(tools.FlowGraphService.get_node_schemas(None, "ai"))
    result = asyncio.run(
        tools.execute_tool(
            "list_node_types",
            '{"node_type":"ai"}',
            ADMIN,
            conversation_id=1,
            call_id="test",
        )
    )

    assert result["ok"] is True
    assert "ai" in json.dumps(result["data"])
    assert tools.dumps(tools.FlowGraphService.get_node_schemas(None, "ai")) == original


def test_compact_node_knowledge():
    original = tools.dumps(tools.FlowGraphService.get_node_schemas(None, "details_end"))
    result = asyncio.run(
        tools.execute_tool(
            "list_node_types",
            '{"node_type":"details_end","include_examples":false}',
            ADMIN,
            conversation_id=1,
            call_id="compact",
        )
    )

    assert result["ok"]
    fields = result["data"]["end"][0]["fields"]
    assert {field["id"] for field in fields} == {"response", "force_end"}
    assert next(field for field in fields if field["id"] == "response")["required"]
    assert (
        tools.dumps(tools.FlowGraphService.get_node_schemas(None, "details_end"))
        == original
    )
    assert len(tools.dumps(result)) < len(original) / 2


def test_graph_outline():
    document = {
        "nodes": [
            {
                "id": "fetch",
                "data": {"$schema": "http", "url": "https://a.test", "body": "x" * 200},
            },
            {"id": "end", "data": {"$schema": "search_end"}},
        ],
        "edges": [
            {
                "source": "fetch",
                "sourceHandle": "output",
                "target": "end",
                "targetHandle": "input",
            }
        ],
    }

    assert graph_outline(document) == {
        "nodes": {
            "fetch": {
                "$schema": "http",
                "url": "https://a.test",
                "body": "<200 bytes>",
            },
            "end": {"$schema": "search_end"},
        },
        "edges": ["fetch.output>end.input"],
    }


def test_graph_outline_large():
    document = {
        "nodes": [
            {"id": f"node-{index}", "data": {"$schema": "http", "url": "u" * 100}}
            for index in range(30)
        ],
        "edges": [],
    }

    outline = graph_outline(document)

    assert len(outline["nodes"]) == 30
    assert outline["nodes"]["node-0"]["url"] == "<100 bytes>"


def test_preview_budget():
    async def run():
        async with database():
            graph = await FlowGraph.create(
                name="Many changes",
                category=GraphCategory.SCHEDULE,
                state=GraphState.DRAFT,
                draft={
                    "nodes": [
                        {
                            "id": str(index),
                            "data": {
                                "$schema": "http",
                                "url": "https://old.test/" + "x" * 700,
                            },
                        }
                        for index in range(40)
                    ],
                    "edges": [],
                },
            )
            result = await tools.execute_tool(
                "preview_workflow_draft",
                json.dumps(
                    {
                        "workflow_id": graph.id,
                        "draft_version": 0,
                        "changes": [
                            {
                                "op": "set_field",
                                "node_id": str(index),
                                "field_id": "url",
                                "value": "https://new.test/" + "x" * 700,
                            }
                            for index in range(40)
                        ],
                    }
                ),
                ADMIN,
                conversation_id=1,
                call_id="test",
            )

            assert result["ok"]
            data = result["data"]
            assert data["change_count"] == 40
            assert 0 < len(data["changes"]) < 30
            assert data["omitted_changes"] == 40 - len(data["changes"])
            assert all(
                change["changed_paths"] == ["/data/url"] for change in data["changes"]
            )
            assert len(tools.dumps(data)) <= tools.MAX_TOOL_RESULT_BYTES
            await graph.refresh_from_db()
            assert graph.draft_version == 0

    asyncio.run(run())


def test_result_limit(monkeypatch):
    monkeypatch.setattr(tools, "MAX_TOOL_RESULT_BYTES", 1)
    result = asyncio.run(
        tools.execute_tool(
            "list_node_types", "{}", ADMIN, conversation_id=1, call_id="test"
        )
    )

    assert result["error"]["code"] == ErrorCode.ASSISTANT_RESULT_LIMIT


@pytest.mark.parametrize("extra_bytes", [0, 1])
def test_result_byte_boundary(monkeypatch, extra_bytes):
    payload = {"label": "工作流", "values": (1, 2)}
    monkeypatch.setattr(tools, "workflow_list", AsyncMock(return_value=payload))
    monkeypatch.setattr(
        tools, "MAX_TOOL_RESULT_BYTES", len(tools.dumps(payload)) - extra_bytes
    )

    result = asyncio.run(
        tools.execute_tool(
            "list_workflows", "{}", ADMIN, conversation_id=1, call_id="test"
        )
    )

    if extra_bytes:
        assert result["error"]["code"] == ErrorCode.ASSISTANT_RESULT_LIMIT
    else:
        assert result == {"ok": True, "data": {"label": "工作流", "values": [1, 2]}}


def test_timeout(monkeypatch):
    monkeypatch.setattr(
        tools.FlowGraphService, "get_accessible", AsyncMock(side_effect=TimeoutError)
    )
    result = asyncio.run(
        tools.execute_tool(
            "get_workflow",
            '{"workflow_id":1}',
            ADMIN,
            conversation_id=1,
            call_id="test",
        )
    )

    assert result["error"]["code"] == ErrorCode.AI_TIMEOUT


def test_error_redaction(monkeypatch):
    monkeypatch.setattr(
        tools.FlowGraphService,
        "get_accessible",
        AsyncMock(side_effect=RuntimeError("private-password")),
    )
    result = asyncio.run(
        tools.execute_tool(
            "get_workflow",
            '{"workflow_id":1}',
            ADMIN,
            conversation_id=1,
            call_id="test",
        )
    )

    assert result["error"]["code"] == ErrorCode.INTERNAL_SERVER_ERROR
    assert "private-password" not in json.dumps(result)


def test_create_draft():
    async def run():
        async with database():
            await record_call("create")

            result = await create()

            assert result["ok"] is True
            data = result["data"]
            graph = await FlowGraph.get(id=data["workflow_id"])
            assert (graph.name, graph.category, graph.description) == (
                "Nightly scan",
                GraphCategory.SCHEDULE,
                "Scan daily",
            )
            assert graph.state == GraphState.DRAFT
            assert graph.draft == {"nodes": [], "edges": []}
            assert graph.definition is None
            assert graph.draft_version == data["draft_version"] == 0
            assert data["editor_path"] == f"/settings/workflows/graphs/{graph.id}"
            assert data["published"] is data["executed"] is data["replayed"] is False
            assert await FlowJob.all().count() == await FlowLog.all().count() == 0

            # the workflow and its successful result are recorded together
            call = await AssistantToolCall.get(call_id="create")
            assert call.status == "complete"
            assert call.result == {
                "id": "create",
                "name": "create_workflow_draft",
                "ok": True,
                "data": data,
            }

    asyncio.run(run())


def test_create_replay():
    async def run():
        async with database():
            first = await record_call("first")
            created = await create(call_id="first")
            await AssistantToolCall.create(
                turn_id=first.id,
                call_id="repeat",
                name="create_workflow_draft",
                arguments="{}",
            )
            retry = await record_call("retry", retry_of=first)
            await record_call("chained", retry_of=retry)

            repeated = await create({**CREATE, "name": "Other"}, call_id="repeat")
            retried = await create(call_id="retry")
            chained = await create({**CREATE, "name": "Third"}, call_id="chained")

            for result in (repeated, retried, chained):
                assert result["ok"] is True
                assert result["data"] == {**created["data"], "replayed": True}
            assert await FlowGraph.all().count() == 1

    asyncio.run(run())


def test_create_independent():
    async def run():
        async with database():
            await record_call("first")
            await record_call("second")

            first = await create(call_id="first")
            second = await create({**CREATE, "name": "Second scan"}, call_id="second")

            assert first["data"]["workflow_id"] != second["data"]["workflow_id"]
            assert second["data"]["replayed"] is False
            assert await FlowGraph.all().count() == 2

    asyncio.run(run())


def test_create_existing_name():
    async def run():
        async with database():
            existing = await FlowGraph.create(
                name="Nightly scan",
                category=GraphCategory.INDEXER,
                state=GraphState.PUBLISHED,
                draft={"nodes": [], "edges": []},
            )
            await record_call("create")

            result = await create()

            assert result["error"]["code"] == ErrorCode.NAME_ALREADY_EXISTS
            assert "Nothing was created" in result["error"]["guidance"]
            assert "workflow_id" not in json.dumps(result)
            assert await FlowGraph.all().count() == 1
            await existing.refresh_from_db()
            assert existing.category == GraphCategory.INDEXER
            call = await AssistantToolCall.get(call_id="create")
            assert (call.status, call.result) == ("running", None)

    asyncio.run(run())


@pytest.mark.parametrize(
    "arguments",
    [
        {"category": "schedule", "description": "Scan daily"},
        {"name": "Scan", "description": "Scan daily"},
        {"name": "Scan", "category": "schedule"},
        {**CREATE, "name": "   "},
        {**CREATE, "description": ""},
        {**CREATE, "name": "x" * 65},
        {**CREATE, "category": "download"},
        {**CREATE, "document": {"nodes": [], "edges": []}},
        {**CREATE, "template_id": 1},
        {"name": "Copy", "category": "schedule", "template_id": 1},
    ],
)
def test_create_invalid(arguments):
    async def run():
        async with database():
            await record_call("create")

            result = await create(arguments)

            assert result["error"]["code"] == ErrorCode.BAD_REQUEST
            assert await FlowGraph.all().count() == 0

    asyncio.run(run())


def test_create_template():
    async def run():
        async with database():
            repo = await FlowRepository.create(
                repo_name="fixture", repo_url="https://example.invalid"
            )
            definition = {"nodes": [{"id": "start", "data": {}}], "edges": []}
            template = await FlowTemplate.create(
                repo=repo,
                path="fixture.json",
                name="Example",
                description="From the template",
                category="indexer",
                revision=1,
                definition=definition,
            )
            await record_call("create")
            await record_call("again")
            await record_call("missing")

            result = await create({"name": "Copy", "template_id": template.id})
            duplicate = await create(
                {"name": "Copy", "template_id": template.id}, call_id="again"
            )
            missing = await create(
                {"name": "Other", "template_id": template.id + 1}, call_id="missing"
            )

            assert result["ok"] is True
            data = result["data"]
            graph = await FlowGraph.get(id=data["workflow_id"])
            assert (graph.name, graph.category, graph.description) == (
                "Copy",
                GraphCategory.INDEXER,
                "From the template",
            )
            assert (graph.state, graph.editable) == (GraphState.DRAFT, True)
            assert graph.draft == definition and graph.definition is None
            assert data["node_count"] == 1 and data["published"] is False
            assert duplicate["error"]["code"] == ErrorCode.NAME_ALREADY_EXISTS
            assert missing["error"]["code"] == ErrorCode.NOT_FOUND
            assert await FlowGraph.all().count() == 1

    asyncio.run(run())


def test_create_unrecorded():
    async def run():
        async with database():
            result = await create(call_id="missing")

            assert result["error"]["code"] == ErrorCode.NOT_FOUND
            assert await FlowGraph.all().count() == 0

    asyncio.run(run())


def test_create_rollback(monkeypatch):
    original = tools.FlowGraphService.create_draft

    async def interrupted(*args):
        await original(*args)
        raise RuntimeError("interrupted after insert")

    monkeypatch.setattr(tools.FlowGraphService, "create_draft", interrupted)

    async def run():
        async with database():
            await record_call("create")

            result = await create()

            assert result["error"]["code"] == ErrorCode.INTERNAL_SERVER_ERROR
            assert await FlowGraph.all().count() == 0
            assert (await AssistantToolCall.get(call_id="create")).result is None

    asyncio.run(run())
