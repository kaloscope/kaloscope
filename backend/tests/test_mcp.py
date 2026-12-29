"""Unit tests for scoped HTTP MCP and workflow permissions."""

import asyncio
from collections.abc import Awaitable, Callable
from contextlib import asynccontextmanager
from datetime import timedelta
from threading import Lock
from types import SimpleNamespace
from typing import cast
from unittest.mock import AsyncMock

import httpx
import pytest
from jsonschema import Draft202012Validator
from mcp.client import Client
from mcp.server.mcpserver.exceptions import ToolError
from mcp.types import TextContent, Tool, ToolAnnotations
from sanic import HTTPResponse, Request, Sanic
from sanic.compat import Header
from sanic.models.protocol_types import TransportProtocol
from sanic.response.types import BaseHTTPResponse
from tortoise import Tortoise, timezone

from app.core.ai.queries import workflow_logs
from app.core.config import KaloscopeConfig
from app.core.constants import MCP_PATH, SESSION_ID
from app.core.dl.access import DOWNLOAD_GRANTS
from app.core.exceptions import ForbiddenException, UnauthorizedException
from app.core.flow.engine import FlowEngine
from app.core.flow.nodes.base import Node
from app.core.flow.reference import get_workflow_reference
from app.core.middleware import on_request, on_response
from app.mcp import ScopedMCPServer, close_mcp, create_server, start_mcp
from app.models.ai import AIProvider
from app.models.download import (
    Downloader,
    DownloadTask,
    OfflineDownloadErrorKind,
    OfflineDownloadJob,
)
from app.models.flow import (
    FlowGraph,
    FlowJob,
    FlowLog,
    FlowRepository,
    FlowTemplate,
    FlowTrigger,
    GraphCategory,
    GraphQuery,
    GraphState,
    GraphWrite,
    JobQuery,
)
from app.models.mcp import (
    MCPAccessToken,
    MCPAccessTokenCreate,
    MCPTokenScope,
)
from app.models.mcp_results import WorkflowLogs
from app.models.media import LibType, MediaEvent, MediaItem, MediaLib, MediaQuery
from app.models.user import User, UserInfo, UserRole
from app.models.workflow_authoring import TemplateValidation
from app.routes.mcp import dispatch
from app.services import workflow_authoring as authoring
from app.services.ai import AIProviderService
from app.services.flow import FlowGraphService, FlowJobService
from app.services.mcp import MCPAccessTokenService
from app.services.media import MediaItemService, MediaLibService
from app.utils.json import dumps, loads
from tests.helpers import response_json


@asynccontextmanager
async def application():
    """Open an isolated application with the real MCP transport and database.

    Yields:
        Application containing reader and administrator sessions and MCP tokens.
    """
    original_dumps = BaseHTTPResponse._dumps
    app = Sanic("mcp-test", configure_logging=False, dumps=dumps)
    app.config.update(AUTH_EXCLUDE_PATHS=[], TOKEN_EXPIRATION_HOURS=120)
    app.shared_ctx.sessions = {}
    app.shared_ctx.session_updates_lock = Lock()
    app.ctx.mcp_tokens = {}
    app.ctx.output_schemas = {}
    app.ctx.lib_watcher = SimpleNamespace(is_scanning=lambda _: False)
    await Tortoise.init(db_url="sqlite://:memory:", modules={"models": ["app.models"]})
    try:
        await Tortoise.generate_schemas()
        for name, role in (("reader", UserRole.USER), ("admin", UserRole.ADMIN)):
            user = await User.create(
                username=name, password="unused", role=UserRole.ADMIN
            )
            now = timezone.now()
            app.shared_ctx.sessions[name] = UserInfo(
                id=user.id,
                username=name,
                role=role,
                login_id=name,
                avatar=None,
                preferences={},
                client_ip="127.0.0.1",
                login_at=now,
                last_activity=now,
                expire_at=now + timedelta(hours=1),
            )
            issued = await MCPAccessTokenService.create(
                user.id, MCPAccessTokenCreate(name=name, scope=MCPTokenScope.READ_ONLY)
            )
            app.ctx.mcp_tokens[name] = issued["token"]
            if role != UserRole.ADMIN:
                # keep the issued token as a legacy credential after demotion
                await User.filter(id=user.id).update(role=role)
        await start_mcp(app)
        yield app
    finally:
        await close_mcp(app)
        await Tortoise.close_connections()
        Sanic.unregister_app(app)
        BaseHTTPResponse._dumps = original_dumps


async def post(
    app,
    method,
    params=None,
    *,
    token: str | None = "admin",
    headers=None,
    http_method="POST",
) -> HTTPResponse:
    """Dispatch JSON-RPC through the real token middleware and MCP route.

    Args:
        app: Isolated application.
        method: JSON-RPC method.
        params: JSON-RPC parameters; `None` sends an empty object.
        token: Token fixture name or raw credential; `None` omits authentication.
        headers: Optional header overrides.
        http_method: HTTP method used for the request.

    Returns:
        Sanic response after the existing response middleware.
    """
    request_headers = {
        "host": "localhost:8000",
        "content-type": "application/json",
        "accept": "application/json, text/event-stream",
        "mcp-protocol-version": "2025-11-25",
    }
    if token is not None:
        request_headers["authorization"] = (
            f"Bearer {app.ctx.mcp_tokens.get(token, token)}"
        )
    request_headers.update(headers or {})
    request = Request(
        url_bytes=MCP_PATH.encode(),
        headers=Header(request_headers),
        version="1.1",
        method=http_method,
        transport=cast(TransportProtocol, None),
        app=app,
    )
    message = {"jsonrpc": "2.0", "method": method, "params": params or {}}
    if not method.startswith("notifications/"):
        message["id"] = 1
    request.body = dumps(message)
    await on_request(request)
    handler = cast(Callable[[Request], Awaitable[HTTPResponse]], dispatch)
    response = await handler(request)
    wrapped = await on_response(request, response)
    assert wrapped is not None
    return wrapped


async def call(app, name, arguments=None, *, token="admin"):
    """Call a tool and validate its public schema and both result representations.

    Args:
        app: Isolated application.
        name: Tool name.
        arguments: Tool arguments; `None` supplies an empty object.
        token: Account token fixture to use.

    Returns:
        Tool result, including structured data or a safe error message.
    """
    response = await post(
        app, "tools/call", {"name": name, "arguments": arguments or {}}, token=token
    )
    assert response.status == 200
    payload = response_json(response)
    assert "request_id" not in payload and "data" not in payload
    result = payload["result"]
    if not result.get("isError"):
        assert len(result["content"]) == 1
        text = result["content"][0]["text"]
        assert loads(text) == result["structuredContent"]
        # line breaks inside values are escaped, so any here would be indentation
        assert "\n" not in text
        if name not in app.ctx.output_schemas.get(token, {}):
            listed = response_json(await post(app, "tools/list", token=token))
            app.ctx.output_schemas[token] = {
                tool["name"]: tool["outputSchema"] for tool in listed["result"]["tools"]
            }
        Draft202012Validator(app.ctx.output_schemas[token][name]).validate(
            result["structuredContent"]
        )
    return result


@pytest.mark.parametrize("mode", ["auto", "legacy"])
def test_protocol(mode):
    async def run():
        async with Client(create_server(), mode=mode) as client:
            result = await client.list_tools()
            assert result.tools == []
            result = await client.call_tool("list_workflows", {})
            assert result.is_error
            content = result.content[0]
            assert isinstance(content, TextContent)
            assert "authenticated" in content.text
            assert "valid Kaloscope MCP access token" in content.text

    asyncio.run(run())


def test_catalog():
    async def run():
        async with application() as app:
            token = await MCPAccessTokenService.create(
                app.shared_ctx.sessions["admin"].id,
                MCPAccessTokenCreate(name="catalog"),
            )
            reply = response_json(await post(app, "tools/list", token=token["token"]))
            catalog = [Tool.model_validate(t) for t in reply["result"]["tools"]]
            assert {tool.name for tool in catalog} == {
                "list_workflows",
                "get_workflow",
                "list_node_types",
                "get_workflow_reference",
                "probe_http_request",
                "validate_workflow_template",
                "get_workflow_logs",
                "read_workflow_log",
                "list_media_libraries",
                "list_media_items",
                "get_media_item",
                "list_media_children",
                "get_season_coverage",
                "get_watch_progress",
                "list_watch_history",
                "list_download_tasks",
                "get_download_task",
                "list_workflow_jobs",
                "list_ai_providers",
                "get_personal_preferences",
                "set_personal_preference",
                "set_indexer_favorite",
                "validate_workflow",
                "preview_workflow_draft",
                "create_workflow_draft",
                "copy_workflow_template",
                "get_download_plan_options",
                "validate_download_plan",
                "create_download_plan",
                "get_download_plan",
                "list_indexer_favorites",
                "diagnose_download_ingestion",
                "list_download_plans",
                "list_download_indexers",
                "get_library_ingestion",
                "validate_download_task",
                "create_download_task",
                "search_indexer",
                "save_workflow_draft",
                "list_workflow_drafts",
                "get_workflow_draft",
                "restore_workflow_draft",
                "run_workflow",
                "review_workflow_schedule",
                "apply_workflow_schedule",
                "inspect_workspace",
                "review_workspace_change",
                "review_plan_replacement",
                "get_plan_replacement",
                "review_download_plan_change",
                "apply_download_plan_change",
                "review_download_task_action",
                "apply_download_task_action",
                "review_library_scan",
                "review_media_rescrape",
                "review_library_config",
                "review_media_batch",
                "get_media_batch",
                "apply_media_change",
                "cancel_media_batch",
            }

            readonly = response_json(await post(app, "tools/list"))
            readonly_names = {tool["name"] for tool in readonly["result"]["tools"]}
            for tool in catalog:
                assert tool.annotations is not None
                assert tool.output_schema is not None
                writes = tool.name in {
                    "set_personal_preference",
                    "set_indexer_favorite",
                    "create_workflow_draft",
                    "copy_workflow_template",
                    "save_workflow_draft",
                    "restore_workflow_draft",
                    "probe_http_request",
                    "create_download_plan",
                    "create_download_task",
                    "search_indexer",
                    "run_workflow",
                    "review_media_rescrape",
                    "apply_workflow_schedule",
                    "apply_download_plan_change",
                    "apply_download_task_action",
                    "apply_media_change",
                    "cancel_media_batch",
                }
                assert tool.annotations.read_only_hint is (not writes)
                assert (tool.name in readonly_names) is (not writes)
                if writes:
                    denied = await call(app, tool.name)
                    assert denied["isError"]
                    assert "only permits read-only" in denied["content"][0]["text"]
                assert tool.annotations.destructive_hint is (
                    tool.name
                    in {
                        "save_workflow_draft",
                        "restore_workflow_draft",
                        "set_indexer_favorite",
                        "probe_http_request",
                        "create_download_plan",
                        "create_download_task",
                        "search_indexer",
                        "run_workflow",
                        "review_media_rescrape",
                        "apply_workflow_schedule",
                        "apply_download_plan_change",
                        "apply_download_task_action",
                        "apply_media_change",
                    }
                )
                # repeating a request ID reads the same plan, task, run or change
                assert tool.annotations.idempotent_hint is (
                    not writes
                    or tool.name
                    in {
                        "set_personal_preference",
                        "set_indexer_favorite",
                        "create_download_plan",
                        "create_download_task",
                        "run_workflow",
                        "apply_workflow_schedule",
                        "apply_download_plan_change",
                        "apply_download_task_action",
                        "apply_media_change",
                        "cancel_media_batch",
                    }
                )
                if tool.name in {
                    "validate_download_task",
                    "apply_download_task_action",
                    "review_media_rescrape",
                    "apply_media_change",
                }:
                    assert tool.annotations.open_world_hint is True

                assert (
                    not {"ctx", "token", "url"} & tool.input_schema["properties"].keys()
                )
                assert tool.input_schema["additionalProperties"] is False
                for parameter in tool.input_schema["properties"].values():
                    assert parameter.get("description")
                for schema in (tool.input_schema, tool.output_schema):
                    for definition in schema.get("$defs", {}).values():
                        if "enum" in definition:
                            assert definition.get("description")

                schema = tool.output_schema
                Draft202012Validator.check_schema(schema)
                assert schema["type"] == "object"
                assert "result" not in schema.get("properties", {})
                if tool.name == "list_node_types":
                    assert schema["additionalProperties"]["type"] == "array"
                    assert "node_type" in schema["$defs"]["NodeResult"]["required"]
                else:
                    assert schema["properties"]
                if tool.name == "list_ai_providers":
                    fields = schema["$defs"]["ProviderResult"]["properties"]
                    assert "api_key" not in fields
                    assert fields["has_api_key"]["type"] == "boolean"
                    assert schema["$defs"]["AIProtocol"]["enum"] == ["chat_completions"]

    asyncio.run(run())


def test_catalog_schemas():
    def references(value):
        if isinstance(value, dict):
            if isinstance(value.get("$ref"), str):
                yield value["$ref"].removeprefix("#/$defs/")
            value = list(value.values())
        if isinstance(value, list):
            for item in value:
                yield from references(item)

    def constants(value):
        if isinstance(value, dict):
            if "const" in value:
                yield value
            value = list(value.values())
        if isinstance(value, list):
            for item in value:
                yield from constants(item)

    server = cast(ScopedMCPServer, create_server())
    size = 0
    for name in server._grants:
        tool = server._tool_manager.get_tool(name)
        assert tool is not None
        full = tool.fn_metadata.arg_model.model_json_schema()
        compact = tool.parameters
        Draft202012Validator.check_schema(compact)
        assert compact.get("properties", {}).keys() == full["properties"].keys()
        assert compact.get("required", []) == full.get("required", [])
        assert set(references(compact)) == set(compact.get("$defs", {}))
        # some clients treat a constant without a type as text
        assert all(isinstance(item["const"], str) for item in constants(compact))
        size += len(
            dumps(
                {
                    "name": name,
                    "description": tool.description,
                    "inputSchema": compact,
                }
            )
        )

    # clients load every definition into their model's context
    assert size <= 67_000


def test_http_protocol():
    async def run():
        async with application() as app:
            response = await post(
                app,
                "initialize",
                {
                    "protocolVersion": "2025-11-25",
                    "capabilities": {},
                    "clientInfo": {"name": "test-client", "version": "1.0"},
                },
            )
            assert response.status == 200
            data = response_json(response)
            assert data["jsonrpc"] == "2.0"
            assert data["result"]["serverInfo"]["name"] == "Kaloscope"
            instructions = data["result"]["instructions"]
            assert "HTTP 401" in instructions
            assert "correct the reported fields" in instructions
            assert "permissions change" in instructions
            assert "not a failed tool call" in instructions
            assert "mcp-session-id" not in response.headers
            assert "set-cookie" not in response.headers
            response = await post(app, "notifications/initialized")
            assert response.status == 202
            response = await post(app, "tools/list")
            names = {
                tool["name"] for tool in response_json(response)["result"]["tools"]
            }
            assert {"get_download_plan", "list_workflows"} <= names
            assert {"review_plan_replacement", "list_download_tasks"} <= names
            assert {"apply_download_plan_change", "set_indexer_favorite"}.isdisjoint(
                names
            )
            response = await post(
                app, "ping", headers={"origin": "http://localhost:8000"}
            )
            assert response.status == 200
            for method in ("GET", "DELETE"):
                response = await post(app, "ping", http_method=method)
                assert response.status == 405
                assert response.headers["allow"] == "POST"

    asyncio.run(run())


@pytest.mark.parametrize("token", [None, "missing", "expired"])
def test_authentication(token):
    async def run():
        async with application() as app:
            if token == "expired":
                await MCPAccessToken.filter(name="reader").update(
                    expires_at=timezone.now() - timedelta(seconds=1)
                )
                app.ctx.mcp_tokens[token] = app.ctx.mcp_tokens["reader"]
            with pytest.raises(UnauthorizedException):
                await post(app, "tools/list", token=token)
            with pytest.raises(UnauthorizedException):
                await post(
                    app,
                    "tools/list",
                    token=None,
                    headers={"cookie": f"{SESSION_ID}=reader"},
                )
            with pytest.raises(UnauthorizedException):
                await post(
                    app,
                    "tools/list",
                    token=None,
                    headers={"cookie": f"{SESSION_ID}={app.ctx.mcp_tokens['reader']}"},
                )

    asyncio.run(run())


@pytest.mark.parametrize(
    "annotations",
    [None, ToolAnnotations(read_only_hint=False), ToolAnnotations(read_only_hint=True)],
)
def test_write_tool_denied(annotations):
    server = create_server()
    operation = AsyncMock()

    @server.tool(annotations=annotations)
    async def future_write() -> str:
        await operation()
        return "done"

    async def run():
        async with application() as app:
            identity = await MCPAccessTokenService.authenticate(
                app.ctx.mcp_tokens["admin"], client_ip="127.0.0.1", user_agent=None
            )
            ctx = SimpleNamespace(
                request_context=SimpleNamespace(
                    request=SimpleNamespace(state=SimpleNamespace(user=identity))
                )
            )
            with pytest.raises(ToolError, match="no registered access grant"):
                await server.call_tool("future_write", {}, ctx)

    asyncio.run(run())
    operation.assert_not_awaited()


def test_declarative_grants():
    server = create_server()
    operation = AsyncMock()

    @server.tool(
        access="write",
        annotations=ToolAnnotations(
            read_only_hint=True,
            destructive_hint=True,
            idempotent_hint=False,
            open_world_hint=False,
        ),
    )
    async def spoofed_hint() -> str:
        await operation()
        return "done"

    with pytest.raises(ValueError, match="ToolAnnotations"):
        server.tool(access="write")
    with pytest.raises(ValueError, match="already registered"):

        @server.tool(access="read", name="spoofed_hint")
        async def duplicate_granted() -> str:
            return "shadow"

    assert server._grants["spoofed_hint"] == "write"

    @server.tool()
    async def ungranted_tool() -> str:
        return "closed"

    with pytest.raises(ValueError, match="already registered"):

        @server.tool(access="read", name="ungranted_tool")
        async def elevate_ungranted() -> str:
            return "elevated"

    assert "ungranted_tool" not in server._grants

    fresh = ScopedMCPServer("fresh")
    with pytest.raises(ValueError, match="DOWNLOAD_GRANTS"):

        @fresh.tool(access="read", name="create_download_plan")
        async def mismatched_download_grant() -> str:
            return "nope"

    for name, grant in DOWNLOAD_GRANTS.items():
        registered = server._grants[name]
        assert (registered == "write") is grant.read_write

    async def run():
        async with application() as app:
            ro = await MCPAccessTokenService.authenticate(
                app.ctx.mcp_tokens["admin"], client_ip="127.0.0.1", user_agent=None
            )
            rw_issued = await MCPAccessTokenService.create(
                app.shared_ctx.sessions["admin"].id,
                MCPAccessTokenCreate(name="rw", scope=MCPTokenScope.READ_WRITE),
            )
            rw = await MCPAccessTokenService.authenticate(
                rw_issued["token"], client_ip="127.0.0.1", user_agent=None
            )
            ro_ctx = SimpleNamespace(
                request_context=SimpleNamespace(
                    request=SimpleNamespace(state=SimpleNamespace(user=ro))
                )
            )
            rw_ctx = SimpleNamespace(
                request_context=SimpleNamespace(
                    request=SimpleNamespace(state=SimpleNamespace(user=rw))
                )
            )
            rw_req = SimpleNamespace(
                request=SimpleNamespace(state=SimpleNamespace(user=rw))
            )
            listed = await server._handle_list_tools(rw_req, None)
            spoofed = next(t for t in listed.tools if t.name == "spoofed_hint")
            assert spoofed.annotations is not None
            assert spoofed.annotations.read_only_hint is False
            with pytest.raises(ToolError, match="only permits read-only"):
                await server.call_tool("spoofed_hint", {}, ro_ctx)
            with pytest.raises(ToolError, match="only permits read-only"):
                await server.call_tool("spoofed_hint", {"dry_run": True}, ro_ctx)
            with pytest.raises(ToolError, match="extra arguments") as rejected:
                await server.call_tool("spoofed_hint", {"dry_run": "private"}, rw_ctx)
            assert "dry_run" not in str(rejected.value) and "private" not in str(
                rejected.value
            )

            server.remove_tool("spoofed_hint")
            assert "spoofed_hint" not in server._grants
            with pytest.raises(ToolError, match="no registered access grant"):
                await server.call_tool("spoofed_hint", {}, rw_ctx)

            @server.tool(name="spoofed_hint")
            async def reregistered_ungranted() -> str:
                await operation()
                return "closed"

            with pytest.raises(ToolError, match="no registered access grant"):
                await server.call_tool("spoofed_hint", {}, rw_ctx)

    asyncio.run(run())
    operation.assert_not_awaited()


@pytest.mark.parametrize(
    "name", ["create_workflow_draft", "save_workflow_draft", "restore_workflow_draft"]
)
def test_readonly_grant(name):
    async def run():
        async with application() as app:
            result = await call(app, name, {}, token="admin")
            assert result["isError"]
            assert "only permits read-only" in result["content"][0]["text"]
            assert not await FlowGraph.all().exists()

    asyncio.run(run())


def test_read_write_account():
    async def run():
        async with application() as app:
            identity = app.shared_ctx.sessions["reader"]
            with pytest.raises(ForbiddenException):
                await MCPAccessTokenService.create(
                    identity.id,
                    MCPAccessTokenCreate(name="writer", scope=MCPTokenScope.READ_WRITE),
                )
            with pytest.raises(ForbiddenException):
                await call(app, "create_workflow_draft", token="reader")
            assert not await FlowGraph.all().exists()

    asyncio.run(run())


def test_draft_repair():
    async def run():
        async with application() as app:
            identity = app.shared_ctx.sessions["admin"]
            token = await MCPAccessTokenService.create(
                identity.id,
                MCPAccessTokenCreate(name="writer", scope=MCPTokenScope.READ_WRITE),
            )
            app.ctx.mcp_tokens["writer"] = token["token"]
            original = {
                "nodes": [
                    {
                        "id": "http",
                        "data": {"$schema": "http", "url": "https://old.test"},
                    }
                ],
                "edges": [],
            }

            created = await call(
                app,
                "create_workflow_draft",
                {
                    "workflow": {
                        "name": "Repair",
                        "category": "schedule",
                        "document": original,
                    }
                },
                token="writer",
            )
            metadata = created["structuredContent"]
            graph_id = metadata["workflow_id"]
            assert metadata["draft_version"] == 1
            assert metadata["editor_path"] == f"/settings/workflows/graphs/{graph_id}"
            assert (await FlowGraph.get(id=graph_id)).definition is None

            published = await FlowGraphService.publish_graph(
                graph_id, GraphWrite(**original, draft_version=1), identity
            )
            await FlowLog.create(
                graph_id=graph_id,
                started_at=timezone.now(),
                node_id="http",
                node_type="http",
                node_data={"$error": "http_request_failed"},
            )
            logs = await call(
                app, "get_workflow_logs", {"workflow_id": graph_id}, token="writer"
            )
            assert (
                logs["structuredContent"]["runs"][0]["errors"][0]["code"]
                == "http_request_failed"
            )

            details = await call(
                app, "get_workflow", {"workflow_id": graph_id}, token="writer"
            )
            proposed = details["structuredContent"]["draft"]
            proposed["nodes"][0]["data"]["url"] = "https://fixed.test"
            validated = await call(
                app,
                "validate_workflow",
                {"workflow_id": graph_id, "document": proposed},
                token="admin",
            )
            assert validated["structuredContent"]["valid"]

            proposed["draft_version"] = details["structuredContent"]["draft_version"]
            preview = await call(
                app,
                "preview_workflow_draft",
                {"workflow_id": graph_id, "draft": proposed},
                token="writer",
            )
            assert preview["structuredContent"]["validation"]["valid"]
            assert (
                preview["structuredContent"]["changes"][0]["before"]["data"]["url"]
                == "https://old.test"
            )
            assert (await FlowGraph.get(id=graph_id)).draft_version == 2

            saved = await call(
                app,
                "save_workflow_draft",
                {"workflow_id": graph_id, "draft": proposed},
                token="writer",
            )
            assert saved["structuredContent"]["draft_version"] == 3
            graph = await FlowGraph.get(id=graph_id)
            assert graph.definition == published.definition
            assert graph.state == GraphState.MODIFIED
            assert not await FlowJob.all().exists()
            assert not await FlowTrigger.all().exists()

            stale = await call(
                app,
                "save_workflow_draft",
                {"workflow_id": graph_id, "draft": proposed},
                token="writer",
            )
            assert (
                stale["isError"]
                and "flow_draft_conflict" in stale["content"][0]["text"]
            )

            history = await call(
                app, "list_workflow_drafts", {"workflow_id": graph_id}, token="writer"
            )
            assert [
                item["version"] for item in history["structuredContent"]["items"]
            ] == [2, 1, 0]
            previous = await call(
                app,
                "get_workflow_draft",
                {"workflow_id": graph_id, "version": 2},
                token="writer",
            )
            assert (
                previous["structuredContent"]["nodes"][0]["data"]["url"]
                == "https://old.test"
            )
            restored = await call(
                app,
                "restore_workflow_draft",
                {"workflow_id": graph_id, "version": 2, "draft_version": 3},
                token="writer",
            )
            assert restored["structuredContent"]["draft_version"] == 4
            assert (await FlowGraph.get(id=graph_id)).definition == published.definition

            await User.filter(id=identity.id).update(role="user")
            proposed["draft_version"] = 4
            with pytest.raises(ForbiddenException):
                await call(
                    app,
                    "save_workflow_draft",
                    {"workflow_id": graph_id, "draft": proposed},
                    token="writer",
                )
            assert (await FlowGraph.get(id=graph_id)).draft_version == 4

    asyncio.run(run())


@pytest.mark.parametrize(
    "origin",
    [
        "https://foreign.test",
        "null",
        "http://localhost:8000.evil.test",
        "http://[invalid",
        "http://localhost:8000/path",
    ],
)
def test_foreign_origin(origin):
    async def run():
        async with application() as app:
            with pytest.raises(ForbiddenException):
                await post(app, "tools/list", headers={"origin": origin})

    asyncio.run(run())


def test_reads():
    async def run():
        async with application() as app:
            graph = await FlowGraph.create(
                name="Allowed",
                category=GraphCategory.INDEXER,
                state=GraphState.DRAFT,
                draft={
                    "nodes": [
                        {"id": "ai", "data": {"$schema": "ai", "prompt": "Summarize"}}
                    ],
                    "edges": [],
                },
            )
            await FlowLog.create(
                graph=graph,
                started_at=timezone.now(),
                node_id="ai",
                node_type="ai",
                node_data={"$error": "ai_timeout"},
            )
            before = await FlowGraph.all().values()

            result = await call(
                app,
                "list_workflows",
                {"name": "allow", "category": "indexer", "state": "draft"},
            )
            assert result["structuredContent"]["total"] == 1
            assert "draft" not in result["structuredContent"]["items"][0]
            details = await call(app, "get_workflow", {"workflow_id": graph.id})
            node = details["structuredContent"]["draft"]["nodes"][0]["data"]
            assert node["prompt"] == "Summarize"
            assert node["$schema"] == "ai"
            logs = await call(
                app, "get_workflow_logs", {"workflow_id": graph.id, "limit": 1}
            )
            assert not logs.get("isError")
            run = logs["structuredContent"]["runs"][0]
            assert run["status"] == "failed"
            assert run["errors"][0]["code"] == "ai_timeout"
            schemas = await call(
                app, "list_node_types", {"node_type": "ai", "category": "schedule"}
            )
            assert len(schemas["structuredContent"]["general"]) == 1
            assert schemas["structuredContent"]["general"][0]["node_type"] == "ai"

            for tool in ("get_workflow", "get_workflow_logs"):
                missing = await call(app, tool, {"workflow_id": 9999})
                assert (
                    missing["isError"] and "not found" in missing["content"][0]["text"]
                )
                assert "accessible resource list" in missing["content"][0]["text"]
            assert await FlowGraph.all().values() == before
            assert await FlowLog.all().count() == 1

    asyncio.run(run())


def test_workflow_results():
    async def run():
        async with application() as app:
            user = app.shared_ctx.sessions["admin"]
            repository = await FlowRepository.create(
                repo_name="fixtures", repo_url="https://example.test/workflows"
            )
            definition = {
                "nodes": [
                    {
                        "id": "ai",
                        "data": {
                            "$schema": "ai",
                            "prompt": "Summarize",
                            "extension": {"null": None, "values": [1, True, "text"]},
                        },
                    }
                ],
                "edges": [],
            }
            template = await FlowTemplate.create(
                repo=repository,
                path="example.json",
                name="Template",
                category=GraphCategory.SCHEDULE,
                revision=1,
                definition=definition,
                newest=False,
            )
            await FlowTemplate.create(
                repo=repository,
                path=template.path,
                name=template.name,
                category=template.category,
                revision=2,
                definition=definition,
            )
            graph = await FlowGraph.create(
                tmpl=template,
                name="Workflow",
                category=GraphCategory.SCHEDULE,
                state=GraphState.PUBLISHED,
                draft=definition,
                definition=definition,
            )
            await FlowGraph.create(name="Draft", category="indexer", state="draft")
            started = timezone.now()
            await FlowLog.create(
                graph=graph,
                started_at=started,
                bootparams={"query": [1, False, None]},
                node_type="ai",
                node_data={"$error": "ai_timeout", "nested": {"value": 0.5}},
                exc_info="Connection timed out",
            )
            await FlowLog.create(
                graph=graph,
                started_at=started - timedelta(minutes=1),
                ended_at=started,
                retval=[{"result": True}, None],
            )
            await FlowJob.create(
                graph=graph,
                state="pending",
                trigger="interval",
                interval_num=5,
                interval_unit="minutes",
                bootparams={"values": [None, False, 1.5]},
            )
            listed = await FlowGraphService.list_graphs(GraphQuery(), user)
            details = await FlowGraphService.get_details(graph.id, user, expand=False)
            linked = next(row for row in listed["items"] if row["tmpl"])
            # clients get template metadata without another copy of the graph
            for tmpl in (linked["tmpl"], linked["newest_tmpl"]):
                assert not {"definition", "graphs"} & tmpl.keys()
            assert details["tmpl"].pop("definition") == definition
            details |= {"definition": None, "definition_matches_draft": True}
            cases = [
                ("list_workflows", {}, listed),
                ("get_workflow", {"workflow_id": graph.id}, details),
                (
                    "get_workflow_logs",
                    {"workflow_id": graph.id},
                    await workflow_logs(graph.id, 5, user, all_errors=True),
                ),
                (
                    "list_node_types",
                    {},
                    FlowGraphService.get_node_schemas(include_examples=False),
                ),
                (
                    "list_node_types",
                    {"include_examples": True},
                    FlowGraphService.get_node_schemas(),
                ),
                ("list_node_types", {"node_type": "missing"}, {}),
                (
                    "list_workflow_jobs",
                    {},
                    await FlowJobService.list_jobs(JobQuery(), user),
                ),
            ]

            for name, arguments, expected in cases:
                result = await call(app, name, arguments, token="admin")
                assert not result.get("isError"), result
                assert result["structuredContent"] == loads(dumps(expected))

    asyncio.run(run())


def test_workflow_documents():
    async def run():
        async with application() as app:
            token = (
                await MCPAccessTokenService.create(
                    app.shared_ctx.sessions["admin"].id,
                    MCPAccessTokenCreate(name="writer"),
                )
            )["token"]
            draft = {
                "nodes": [
                    {
                        "id": "start",
                        "type": "node",
                        "position": {"x": 0, "y": 0},
                        "data": {"$schema": "search_start"},
                    },
                    {
                        "id": "http",
                        "type": "node",
                        "position": {"x": 1, "y": 0},
                        "data": {"$schema": "http", "url": "https://example.test"},
                    },
                ],
                "edges": [
                    {
                        "id": "start-http",
                        "source": "start",
                        "target": "http",
                        "sourceHandle": "output",
                        "targetHandle": "input",
                    }
                ],
            }
            graph = await FlowGraph.create(
                name="Sample",
                category=GraphCategory.INDEXER,
                state=GraphState.DRAFT,
                draft=draft,
            )

            async def read(**arguments):
                result = await call(
                    app, "get_workflow", {"workflow_id": graph.id, **arguments}
                )
                assert not result.get("isError"), result
                return result["structuredContent"]

            unpublished = await read()
            assert unpublished["draft"] == draft
            assert unpublished["definition"] is None
            assert unpublished["definition_matches_draft"] is False

            await FlowGraph.filter(id=graph.id).update(definition=draft)
            published = await read()
            assert published["draft"] == draft
            assert published["definition"] is None
            assert published["definition_matches_draft"] is True

            old = loads(dumps(draft))
            old["nodes"][1]["data"]["url"] = "https://old.test"
            old["nodes"].append({"id": "removed", "data": {"$schema": "script"}})
            await FlowGraph.filter(id=graph.id).update(definition=old)
            modified = await read()
            assert (modified["draft"], modified["definition"]) == (draft, old)
            assert modified["definition_matches_draft"] is False

            start = {"id": "start", "node_type": "search_start"}
            partial = await read(node_ids=["http"])
            assert partial["draft"]["nodes"] == [start, draft["nodes"][1]]
            assert partial["draft"]["edges"] == draft["edges"]
            assert partial["definition"]["nodes"] == [
                start,
                old["nodes"][1],
                {"id": "removed", "node_type": "script"},
            ]
            outline = await read(node_ids=[])
            assert [node["node_type"] for node in outline["draft"]["nodes"]] == [
                "search_start",
                "http",
            ]
            assert not any("data" in node for node in outline["draft"]["nodes"])
            only_published = await read(node_ids=["removed"])
            assert only_published["definition"]["nodes"][2] == old["nodes"][2]

            missing = await call(
                app,
                "get_workflow",
                {"workflow_id": graph.id, "node_ids": ["http", "unknown"]},
            )
            assert missing["isError"]
            assert "not found" in missing["content"][0]["text"]

            # saving what a partial read returned would erase the omitted fields
            for name in ("preview_workflow_draft", "save_workflow_draft"):
                rejected = await call(
                    app,
                    name,
                    {
                        "workflow_id": graph.id,
                        "draft": {
                            **partial["draft"],
                            "draft_version": partial["draft_version"],
                        },
                    },
                    token=token,
                )
                assert rejected["isError"]
                assert "nodes.0.data" in rejected["content"][0]["text"]
            assert (await FlowGraph.get(id=graph.id)).draft == draft

    asyncio.run(run())


def test_optional_results():
    error = {
        "log_id": 2,
        "node_id": "ai",
        "node_type": "ai",
        "input_handle": None,
        "code": None,
        "message": {"nested": [None, 1, False, 0.5]},
        "at": "2026-10-18T08:00:01+00:00",
        "extension": {"value": "kept"},
    }
    run = {
        "run_id": 1,
        "started_at": "2026-10-18T08:00:00+00:00",
        "ended_at": None,
        "status": "failed",
        "duration_ms": None,
        "error_count": 1,
        "errors": [error],
        "omitted_errors": 0,
        "output_log_id": None,
        "output_count": None,
        "output_count_path": None,
        "output": None,
    }
    payload = {"workflow_id": 1, "runs": [run], "truncated": False}

    result = WorkflowLogs.model_validate(payload).model_dump(mode="json")

    assert result == payload
    assert "run_key" not in result["runs"][0]
    assert result["runs"][0]["errors"][0]["code"] is None


def test_log_pages():
    async def run():
        async with application() as app:
            graph, other = [
                await FlowGraph.create(name=name, category="indexer", state="published")
                for name in ("Search", "Other")
            ]
            started = timezone.now()
            params = {"keyword": "Lantern"}
            items = [{"title": f"Release {n}", "text": "x" * 3000} for n in range(60)]
            errors = [
                await FlowLog.create(
                    graph=graph,
                    started_at=started,
                    bootparams=params,
                    node_id=f"http-{n}",
                    node_type="http",
                    node_data={"$error": "http_request_failed", "body": "b" * 3000},
                    exc_info="Traceback (most recent call last):\n"
                    + '  File "http.py", line 1, in execute\n    send()\n' * 100
                    + f"ConnectError: attempt {n} failed\n",
                )
                for n in range(8)
            ]
            output = await FlowLog.create(
                graph=graph,
                started_at=started,
                ended_at=started + timedelta(seconds=2),
                bootparams=params,
                retval={"items": items},
            )

            async def read(**arguments):
                result = await call(
                    app, "read_workflow_log", {"workflow_id": graph.id, **arguments}
                )
                assert not result.get("isError"), result
                return result["structuredContent"]

            logs = await call(app, "get_workflow_logs", {"workflow_id": graph.id})
            summary = logs["structuredContent"]["runs"][0]
            assert len(dumps(logs["structuredContent"])) < 8000
            assert summary["error_count"] == 8 and summary["omitted_errors"] == 3
            assert [row["log_id"] for row in summary["errors"]] == [
                row.id for row in errors[:5]
            ]
            assert summary["omitted_error_ids"] == [row.id for row in errors[5:]]
            message = summary["errors"][1]["message"]
            assert message["truncated"]
            assert message["preview"] == "ConnectError: attempt 1 failed\n"
            assert summary["errors"][1]["at"] == loads(dumps(errors[1].created_at))
            assert summary["output_log_id"] == output.id
            assert summary["output_count"] == 60

            # every stored value stays readable from the IDs in the summary
            started_with = await read(log_id=summary["run_id"], field="bootparams")
            assert started_with["data"] == params
            last = summary["omitted_error_ids"][-1]
            data = await read(log_id=last, field="node_data", path=["$error"])
            assert data["data"] == "http_request_failed"
            text, offset = "", 0
            while offset is not None:
                page = await read(log_id=last, field="exc_info", offset=offset)
                text, offset = text + page["data"], page["next_offset"]
            assert text == errors[-1].exc_info

            found = {"log_id": output.id, "path": ["items"]}
            page = await read(**found, offset=50, limit=50)
            assert (page["total"], page["next_offset"]) == (60, None)
            assert len(page["data"]) == 10 and page["data"][0]["truncated"]
            assert (await read(**found))["next_offset"] == 10
            title = await read(log_id=output.id, path=["items", 59, "title"])
            assert title["data"] == "Release 59"

            for arguments, reason in (
                ({"workflow_id": other.id, "log_id": output.id}, "not found"),
                ({"workflow_id": graph.id, "log_id": 9999}, "not found"),
                # a wrong path must not send the client looking for other IDs
                (
                    {
                        "workflow_id": graph.id,
                        "log_id": output.id,
                        "path": ["items", "0"],
                    },
                    "integers for array indexes",
                ),
            ):
                missing = await call(app, "read_workflow_log", arguments)
                assert missing["isError"]
                assert reason in missing["content"][0]["text"]
            with pytest.raises(ForbiddenException):
                await call(
                    app,
                    "read_workflow_log",
                    {"workflow_id": graph.id, "log_id": output.id},
                    token="reader",
                )

    asyncio.run(run())


def test_invalid_result(monkeypatch):
    monkeypatch.setattr(
        FlowGraphService,
        "list_graphs",
        AsyncMock(
            return_value={"total": 1, "items": [{"name": "private-result-value"}]}
        ),
    )

    async def run():
        async with application() as app:
            result = await call(app, "list_workflows")

            assert result["isError"]
            assert "private-result-value" not in str(result)
            assert "structuredContent" not in result

    asyncio.run(run())


@pytest.mark.parametrize("lib_type", list(LibType))
def test_media_results(tmp_path, lib_type):
    path = tmp_path / "work"
    path.mkdir()
    nfo = path / "movie.nfo"
    nfo.write_text("<movie><title>Current title</title><rating>8.25</rating></movie>")

    async def run():
        async with application() as app:
            user = app.shared_ctx.sessions["admin"]
            lib = await MediaLib.create(
                name="Library", dir=str(tmp_path), lib_type=lib_type, priority=1
            )
            graph = await FlowGraph.create(
                name="Ingest", category="ingest", state="published"
            )
            await FlowTrigger.create(
                category="ingest", rel_id=lib.id, graph=graph, priority=1
            )
            item = await MediaItem.create(
                lib=lib,
                name="Stored title",
                path=str(path),
                dir=str(tmp_path),
                nfo_path=str(nfo),
                rating="7.50",
                format="dir" if lib_type in (LibType.NOVEL, LibType.COMIC) else None,
                original={"nested": [None, True, 42]},
            )
            await MediaItem.create(
                lib=lib,
                parent=item,
                name="Child",
                dir=str(path),
                path=str(path / "child"),
            )
            cases = [
                (
                    "list_media_libraries",
                    {},
                    {
                        "items": await MediaLibService.list_libraries(
                            user, app.ctx.lib_watcher
                        )
                    },
                ),
                (
                    "list_media_items",
                    {},
                    await MediaItemService.list_items(MediaQuery(), user),
                ),
                (
                    "get_media_item",
                    {"item_id": item.id},
                    {
                        **await MediaItemService.get_details(item.id, user),
                        "children_total": 1,
                        "app_path": f"/medialibs/{lib.id}/{item.id}",
                    },
                ),
            ]

            for name, arguments, expected in cases:
                result = await call(app, name, arguments, token="admin")
                assert not result.get("isError"), result
                assert result["structuredContent"] == loads(dumps(expected))
            listed = await call(app, "list_media_items", token="admin")
            assert isinstance(listed["structuredContent"]["items"][0]["rating"], str)

    asyncio.run(run())


def test_child_limit(tmp_path):
    async def run():
        async with application() as app:
            lib = await MediaLib.create(
                name="Series", dir=str(tmp_path), lib_type="tv_show", priority=1
            )
            show = await MediaItem.create(
                lib=lib, name="Show", dir=lib.dir, path=f"{lib.dir}/Show"
            )
            # the database alone returns the newest record, so the last episode, first
            numbers = [n for n in range(1, 27) if n not in {5, 23}]
            for episode in (None, *numbers):
                await MediaItem.create(
                    lib=lib,
                    parent=show,
                    name=f"E{episode}",
                    dir=show.path,
                    path=f"{show.path}/{episode}",
                    season=1,
                    episode=episode,
                )
            await MediaItem.create(
                lib=lib,
                parent=show,
                name="Hidden",
                dir=show.path,
                path=f"{show.path}/hidden",
                visible=False,
            )

            result = await call(app, "get_media_item", {"item_id": show.id})
            rest = await call(
                app, "list_media_children", {"item_id": show.id, "offset": 20}
            )

            details = result["structuredContent"]
            assert [row["episode"] for row in details["children"]] == [
                *range(1, 5),
                *range(6, 22),
            ]
            assert details["children"][0]["path"] == f"{show.path}/1"
            assert details["children_total"] == 25
            assert details["season_coverage"][0]["last_episode"] == 26
            assert details["season_coverage"][0]["gaps"] == [5, 23]
            assert [row["episode"] for row in rest["structuredContent"]["data"]] == [
                22,
                24,
                25,
                26,
                None,
            ]

    asyncio.run(run())


def test_concurrent_accounts():
    async def run():
        async with application() as app:
            await FlowGraph.create(
                name="Private", category=GraphCategory.SCHEDULE, state=GraphState.DRAFT
            )
            results = await asyncio.gather(
                *(
                    call(app, "list_workflows", token=token)
                    for token in ["reader", "admin"] * 4
                ),
                return_exceptions=True,
            )
            assert all(
                isinstance(result, ForbiddenException) for result in results[::2]
            )
            assert [r["structuredContent"]["total"] for r in results[1::2]] == [1] * 4

    asyncio.run(run())


@pytest.mark.parametrize(
    ("name", "arguments"),
    [
        ("list_workflows", {"page_num": 0}),
        ("list_workflows", {"page_num": True}),
        ("list_workflows", {"page_size": 101}),
        ("list_workflows", {"page_size": True}),
        ("list_workflows", {"category": "unknown"}),
        ("get_workflow", {"workflow_id": 0}),
        ("get_workflow", {"workflow_id": True}),
        ("get_workflow", {"workflow_id": "../admin"}),
        ("get_workflow_logs", {"workflow_id": 1, "limit": 21}),
        ("read_workflow_log", {"workflow_id": 1, "log_id": 0}),
        ("read_workflow_log", {"workflow_id": 1, "log_id": 2**53}),
        ("read_workflow_log", {"workflow_id": 1, "log_id": 1, "limit": 51}),
        ("read_workflow_log", {"workflow_id": 1, "log_id": 1, "field": "graph_id"}),
        ("read_workflow_log", {"workflow_id": 1, "log_id": 1, "path": [0] * 11}),
        ("list_media_items", {"library_id": True}),
        ("list_media_items", {"page_size": 101}),
        ("get_media_item", {"item_id": 0}),
        ("list_media_children", {"item_id": 1, "season": -1}),
        ("list_media_children", {"item_id": 1, "season": True}),
        ("list_media_children", {"item_id": 1, "offset": -1}),
        ("list_media_children", {"item_id": 1, "limit": 101}),
        ("list_media_children", {"item_id": 2**53}),
        ("get_season_coverage", {"item_id": 1, "season": 0}),
        ("get_season_coverage", {"item_id": 1, "season": True}),
        ("get_season_coverage", {"item_id": 1, "season": 1, "episode_count": 0}),
        ("get_season_coverage", {"item_id": 1, "season": 1, "episode_count": True}),
        ("get_season_coverage", {"item_id": 1, "season": 1, "episode_count": 2**53}),
        ("get_season_coverage", {"item_id": 1, "season": 1, "offset": -1}),
        ("get_season_coverage", {"item_id": 1, "season": 1, "limit": 101}),
        ("get_watch_progress", {"item_id": True}),
        ("get_watch_progress", {"item_id": 2**53}),
        ("get_watch_progress", {"library_id": 0}),
        ("get_watch_progress", {"season": True}),
        ("get_watch_progress", {"episode": -1}),
        ("get_watch_progress", {"offset": 2**53}),
        ("list_watch_history", {"offset": -1}),
        ("list_watch_history", {"limit": 101}),
        ("list_watch_history", {"episode": "8"}),
        ("list_watch_history", {"user_id": 1}),
        ("get_download_task", {"task_id": True}),
        ("get_download_task", {"task_id": 1, "limit": 2001}),
        ("get_download_task", {"task_id": 1, "offset": -1}),
        ("list_download_tasks", {"state": "unknown"}),
        ("list_download_tasks", {"plan_id": False}),
        ("list_download_tasks", {"attempt_id": 2**53}),
        ("list_download_tasks", {"transfer_failed": "true"}),
        ("list_download_tasks", {"page_num": 0}),
        ("list_workflow_jobs", {"trigger": "unknown"}),
        ("list_workflow_jobs", {"page_size": 101}),
        ("scan_library", {"library_id": 1}),
        ("add_download", {"url": "https://example.test/file"}),
        ("execute_workflow", {"workflow_id": 1}),
        ("publish_workflow", {"workflow_id": 1}),
        ("delete_workflow", {"workflow_id": 1}),
    ],
)
def test_invalid_calls(name, arguments):
    async def run():
        async with application() as app:
            result = await call(app, name, arguments)
            assert result["isError"]
            assert await FlowGraph.all().count() == 0

    asyncio.run(run())


def test_internal_error(monkeypatch):
    monkeypatch.setattr(
        FlowGraphService,
        "list_graphs",
        AsyncMock(side_effect=RuntimeError("private database details")),
    )

    async def run():
        async with application() as app:
            result = await call(app, "list_workflows")
            assert result["isError"]
            assert "private database details" not in str(result)

    asyncio.run(run())


def test_media_reads(tmp_path):
    nfo = tmp_path / "movie.nfo"
    nfo.write_text("<movie><title>MCP Movie</title><year>2026</year></movie>")

    async def run():
        async with application() as app:
            library = await MediaLib.create(
                name="Movies", dir=str(tmp_path), lib_type=LibType.MOVIE, priority=1
            )
            other_lib = await MediaLib.create(
                name="Other",
                dir=str(tmp_path / "other"),
                lib_type=LibType.MOVIE,
                priority=2,
            )
            item = await MediaItem.create(
                lib=library,
                name="movie.mp4",
                title="MCP Movie",
                dir=str(tmp_path),
                path=str(tmp_path / "movie.mp4"),
                nfo_path=str(nfo),
            )
            other_item = await MediaItem.create(
                lib=other_lib,
                name="Other.mp4",
                dir=other_lib.dir,
                path=f"{other_lib.dir}/Other.mp4",
            )
            await MediaEvent.create(
                lib=library,
                src_path=library.dir,
                event_type="reconcile",
                payload={"state": "pending"},
            )
            before = await MediaItem.all().values()
            events_before = await MediaEvent.all().values()

            libraries = (await call(app, "list_media_libraries"))["structuredContent"][
                "items"
            ]
            assert {lib["id"]: lib["scanning"] for lib in libraries} == {
                library.id: True,
                other_lib.id: False,
            }

            listed = await call(
                app,
                "list_media_items",
                {"keyword": "mcp", "library_id": library.id, "page_size": 1},
            )
            assert [row["id"] for row in listed["structuredContent"]["items"]] == [
                item.id
            ]

            empty_page = await call(
                app, "list_media_items", {"page_num": 3, "page_size": 1}
            )
            assert empty_page["structuredContent"] == {"total": 2, "items": []}

            other_page = await call(
                app, "list_media_items", {"library_id": other_lib.id}
            )
            assert [row["id"] for row in other_page["structuredContent"]["items"]] == [
                other_item.id
            ]

            details = (await call(app, "get_media_item", {"item_id": item.id}))[
                "structuredContent"
            ]
            assert details["metadata"]["title"] == "MCP Movie"
            assert details["metadata_state"] == "ready"
            other_details = await call(
                app, "get_media_item", {"item_id": other_item.id}
            )
            assert other_details["structuredContent"]["lib"]["id"] == other_lib.id
            assert (await call(app, "get_media_item", {"item_id": 9999}))["isError"]

            assert await MediaItem.all().values() == before
            assert await MediaEvent.all().values() == events_before

    asyncio.run(run())
    assert nfo.read_text() == "<movie><title>MCP Movie</title><year>2026</year></movie>"


def test_application_scope(tmp_path):
    async def run():
        async with application() as app:
            other = Sanic("mcp-other-app", configure_logging=False, dumps=dumps)
            try:
                app.ctx.lib_watcher = SimpleNamespace(is_scanning=lambda _: True)
                await MediaLib.create(
                    name="Movies", dir=str(tmp_path), lib_type="movie", priority=1
                )
                result = await call(app, "list_media_libraries", token="admin")
                assert result["structuredContent"]["items"][0]["scanning"] is True
            finally:
                Sanic.unregister_app(other)

    asyncio.run(run())


@pytest.mark.parametrize("parent_state", ["hidden", "foreign"])
def test_inaccessible_media(tmp_path, parent_state):
    async def run():
        async with application() as app:
            lib = await MediaLib.create(
                name="Series", dir=str(tmp_path), lib_type="tv_show", priority=1
            )
            parent_lib = lib
            if parent_state == "foreign":
                parent_lib = await MediaLib.create(
                    name="Other",
                    dir=str(tmp_path / "other"),
                    lib_type="tv_show",
                    priority=2,
                )
            parent = await MediaItem.create(
                lib=parent_lib,
                dir=parent_lib.dir,
                path=f"{parent_lib.dir}/parent",
                name="Parent",
                visible=parent_state != "hidden",
            )
            child = await MediaItem.create(
                lib=lib,
                parent=parent,
                dir=parent.path,
                path=f"{parent.path}/child.mp4",
                name="Child",
            )
            for item in (parent, child):
                details = await call(app, "get_media_item", {"item_id": item.id})
                children = await call(app, "list_media_children", {"item_id": item.id})
                page = await call(app, "list_media_items", {"path": item.path})
                if item == parent and parent_state == "foreign":
                    assert details["structuredContent"]["id"] == parent.id
                    assert children["structuredContent"]["data"] == []
                    assert [
                        row["id"] for row in page["structuredContent"]["items"]
                    ] == [parent.id]
                else:
                    assert details["isError"]
                    assert children["isError"]
                    assert page["structuredContent"]["items"] == []

    asyncio.run(run())


def test_job_reads():
    async def run():
        async with application() as app:
            allowed = await FlowGraph.create(
                name="Allowed", category="indexer", state="published"
            )
            hidden = await FlowGraph.create(
                name="Hidden", category="schedule", state="published"
            )
            for graph in (allowed, hidden):
                await FlowJob.create(
                    graph=graph, state="pending", trigger="cron", cron_expr="0 8 * * *"
                )
            before = await FlowJob.all().values()

            page = await call(
                app,
                "list_workflow_jobs",
                {"name": "allow", "trigger": "cron", "state": "pending"},
            )
            assert page["structuredContent"]["total"] == 1
            assert page["structuredContent"]["items"][0]["graph_name"] == "Allowed"
            assert page["structuredContent"]["items"][0]["cron_expr"] == "0 8 * * *"
            admin = await call(app, "list_workflow_jobs", token="admin")
            assert admin["structuredContent"]["total"] == 2
            assert await FlowJob.all().values() == before

    asyncio.run(run())


def test_provider_reads(monkeypatch):
    network = AsyncMock(
        side_effect=AssertionError("Read-only access must not call providers")
    )
    monkeypatch.setattr(httpx.AsyncClient, "send", network)

    async def run():
        async with application() as app:
            provider = await AIProvider.create(
                name="Offline",
                base_url="https://example.test/v1",
                api_key="encrypted-private-key",
                enabled=False,
                model_ids=["fixture-model"],
            )
            before = await AIProvider.all().values()
            result = await call(app, "list_ai_providers", token="admin")
            assert result["structuredContent"] == {
                "items": loads(
                    dumps(
                        await AIProviderService.list_providers(
                            app.shared_ctx.sessions["admin"]
                        )
                    )
                )
            }
            data = result["structuredContent"]["items"][0]
            assert data["id"] == provider.id and data["enabled"] is False
            assert (
                data["model_ids"] == ["fixture-model"] and data["has_api_key"] is True
            )
            assert "api_key" not in data and "encrypted-private-key" not in str(result)
            with pytest.raises(ForbiddenException):
                await call(app, "list_ai_providers", token="reader")
            assert await AIProvider.all().values() == before
            network.assert_not_awaited()

    asyncio.run(run())


@pytest.mark.parametrize("error_kind", [None, OfflineDownloadErrorKind.REMOTE_FAILED])
def test_download_reads(monkeypatch, error_kind):
    monkeypatch.setattr(
        KaloscopeConfig, "_config", SimpleNamespace(secret_key_enabled=False)
    )
    network = AsyncMock(
        side_effect=AssertionError("Read-only access must not poll downloaders")
    )
    monkeypatch.setattr(httpx.AsyncClient, "send", network)
    config = """driver: rpc
name: Test downloader
protocol: http
host: localhost
port: 9000
auth:
  password: private-downloader-password
methods:
  list:
    get: /tasks
"""

    async def run():
        async with application() as app:
            downloader = await Downloader.create(name="Test", config=config, priority=1)
            task = await DownloadTask.create(
                downloader=downloader,
                name="MCP Movie",
                dir="/private/downloads",
                state="error",
                error_msg="Connection unavailable",
                percentage=25,
                total_size=100,
                completed_size=25,
                magnet_link="https://example.test/?token=private-source-token",
                files=["private-file"],
            )
            if error_kind is not None:
                await OfflineDownloadJob.create(
                    download=task,
                    job_uuid="fixture",
                    source_fingerprint="fixture",
                    remote_dir="/remote/fixture",
                    last_error_kind=error_kind,
                )
            before = await DownloadTask.all().values()
            with pytest.raises(ForbiddenException):
                await call(app, "list_download_tasks", token="reader")
            with pytest.raises(ForbiddenException):
                await call(
                    app, "get_download_task", {"task_id": task.id}, token="reader"
                )

            detail = await call(
                app, "get_download_task", {"task_id": task.id, "limit": 10}
            )
            status = detail["structuredContent"]
            assert status["id"] == task.id and status["state"] == "error"
            assert status["error_kind"] == error_kind
            assert status["error"] == {
                "data": "Connection",
                "offset": 0,
                "total": len(task.error_msg),
                "next_offset": 10,
            }
            assert (
                not {"config", "magnet_link", "files", "dir", "error_msg"}
                & status.keys()
            )
            assert "private-" not in str(detail)
            tail = await call(
                app, "get_download_task", {"task_id": task.id, "offset": 10}
            )
            assert tail["structuredContent"]["error"]["data"] == " unavailable"
            assert tail["structuredContent"]["error"]["next_offset"] is None
            missing = await call(app, "get_download_task", {"task_id": task.id + 1})
            assert missing["isError"] and "not found" in missing["content"][0]["text"]
            result = await call(
                app,
                "list_download_tasks",
                {"name": "mcp", "state": "error", "downloader_id": downloader.id},
                token="admin",
            )
            data = result["structuredContent"]["items"][0]
            assert data["id"] == task.id and data["percentage"] == 25
            assert data["error_msg"] == "Connection unavailable"
            assert data["error_kind"] == error_kind
            assert not {"config", "magnet_link", "files", "dir"} & data.keys()
            assert "private-downloader-password" not in str(result)
            assert "private-source-token" not in str(result)
            empty_page = await call(
                app,
                "list_download_tasks",
                {"page_num": 2, "page_size": 1},
                token="admin",
            )
            assert empty_page["structuredContent"] == {"total": 1, "items": []}
            assert await DownloadTask.all().values() == before
            network.assert_not_awaited()

    asyncio.run(run())


def test_node_knowledge(monkeypatch):
    execute = AsyncMock(side_effect=AssertionError("Read tools cannot execute"))
    complete = AsyncMock(side_effect=AssertionError("Read tools cannot call AI"))
    monkeypatch.setattr(FlowEngine, "execute", execute)
    monkeypatch.setattr(AIProviderService, "complete", complete)

    async def run():
        async with application() as app:
            counts = [
                await model.all().count() for model in (FlowGraph, FlowJob, FlowLog)
            ]
            for topic in (
                "context",
                "templates",
                "json_indexer",
                "html_indexer",
                "indexer_auth",
                "movie_scraper",
                "tv_scraper",
            ):
                result = await call(app, "get_workflow_reference", {"topic": topic})
                assert (
                    result["structuredContent"]
                    == get_workflow_reference(topic).model_dump()
                )
            invalid = await call(app, "get_workflow_reference", {"topic": "../config"})
            assert invalid["isError"]
            for schema in Node.schemas:
                node_type = schema.node_type
                result = await call(app, "list_node_types", {"node_type": node_type})
                expected = loads(
                    dumps(FlowGraphService.get_node_schemas(node_type=node_type))
                )
                assert result["structuredContent"] == expected
                node = next(iter(result["structuredContent"].values()))[0]
                assert node["description"]
                for example in node["fields"]:
                    if example.get("template"):
                        assert "// PURPOSE:" in example["default"]
                        assert example["readonly"]

            assert counts == [
                await model.all().count() for model in (FlowGraph, FlowJob, FlowLog)
            ]
            execute.assert_not_awaited()
            complete.assert_not_awaited()

    asyncio.run(run())


def test_authoring_tools(monkeypatch):
    requests = []

    def handler(request):
        requests.append(request)
        return httpx.Response(200, json={"items": [{"id": "one"}], "total": 3})

    monkeypatch.setattr(
        authoring, "NetworkTransport", lambda **_: httpx.MockTransport(handler)
    )
    execute = AsyncMock(
        side_effect=AssertionError("Authoring tools cannot execute workflows")
    )
    complete = AsyncMock(side_effect=AssertionError("Authoring tools cannot call AI"))
    monkeypatch.setattr(FlowEngine, "execute", execute)
    monkeypatch.setattr(AIProviderService, "complete", complete)

    async def run():
        async with application() as app:
            counts = [
                await model.all().count()
                for model in (FlowGraph, FlowJob, FlowLog, DownloadTask)
            ]
            fixture = {
                "template": "{{ items|length }}",
                "context": {"items": [1, 2]},
                "mode": "expression",
            }

            result = await call(
                app, "validate_workflow_template", {"validation": fixture}
            )
            assert result["structuredContent"] == authoring.validate_workflow_template(
                TemplateValidation(**fixture)
            ).model_dump(mode="json")

            probe = {
                "probe": {
                    "request": {"url": "https://example.test/search"},
                    "formatter": '{"items":'
                    '{{ response.text|jsonpath_all("$.items[*]")|tojson }}}',
                }
            }
            result = await call(app, "probe_http_request", probe, token="admin")
            assert result["isError"]
            assert "read-only" in result["content"][0]["text"]

            identity = app.shared_ctx.sessions["admin"]
            issued = await MCPAccessTokenService.create(
                identity.id,
                MCPAccessTokenCreate(name="probe", scope=MCPTokenScope.READ_WRITE),
            )
            result = await call(app, "probe_http_request", probe, token=issued["token"])
            assert result["structuredContent"]["formatted"]["value"] == {
                "items": [{"id": "one"}]
            }
            assert result["structuredContent"]["body_complete"]

            assert len(requests) == 1
            assert counts == [
                await model.all().count()
                for model in (FlowGraph, FlowJob, FlowLog, DownloadTask)
            ]
            execute.assert_not_awaited()
            complete.assert_not_awaited()

    asyncio.run(run())


@pytest.mark.parametrize("tool", ["list_workflows", "future_write"])
def test_missing_identity(tool):
    for context in (
        None,
        SimpleNamespace(),
        SimpleNamespace(
            request_context=SimpleNamespace(
                request=SimpleNamespace(
                    state=SimpleNamespace(user=SimpleNamespace(role="admin"))
                )
            )
        ),
    ):
        with pytest.raises(ToolError, match="authenticated"):
            asyncio.run(create_server().call_tool(tool, {}, context))
