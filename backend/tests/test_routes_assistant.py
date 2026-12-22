"""Unit tests for authenticated assistant SSE transport and cleanup."""

import asyncio
import json
from collections.abc import Awaitable, Callable
from datetime import timedelta
from threading import Lock
from types import SimpleNamespace
from typing import cast
from unittest.mock import AsyncMock

import httpx
import pytest
from sanic import Request, Sanic
from sanic.compat import Header
from sanic.models.protocol_types import TransportProtocol
from sanic.response.types import BaseHTTPResponse
from sanic_ext.exceptions import ValidationError
from tortoise import timezone

from app.core.exceptions import ForbiddenException, UnauthorizedException
from app.core.middleware import on_request, on_response
from app.models.ai import AIProvider
from app.models.assistant import AssistantEvent
from app.models.flow import FlowGraph, GraphDocument
from app.models.user import User, UserRole
from app.routes import assistant as routes
from app.utils.json import dumps
from tests.helpers import memory_db

BODY = {
    "model": {"provider_id": 1, "model_id": "test"},
    "prompt": "hello",
    "request_id": "first",
}


@pytest.fixture
def application():
    original_dumps = BaseHTTPResponse._dumps
    app = Sanic("assistant-route-test", configure_logging=False, dumps=dumps)
    app.shared_ctx.session_updates_lock = Lock()
    try:
        yield app
    finally:
        Sanic.unregister_app(app)
        BaseHTTPResponse._dumps = original_dumps


async def call_route(handler: object, request: Request, **arguments: object) -> None:
    """Call a decorated route using its runtime asynchronous handler contract.

    Args:
        handler: Route callable whose signature is obscured by Sanic decorators.
        request: Request passed through authorization and validation.
        **arguments: URL parameters supplied by the router.

    Returns:
        `None` after the route finishes streaming.
    """
    callback = cast(Callable[..., Awaitable[None]], handler)
    await callback(request, **arguments)


def request(app, *, body=BODY, authenticated=True):
    """Create an isolated request for assistant transport tests.

    Args:
        app: Sanic application receiving the request.
        body: Submitted JSON request body.
        authenticated: Whether to attach an administrator session.

    Returns:
        Request without an active network transport.
    """
    result = Request(
        url_bytes=b"/_api/assistant/conversations/1/chat",
        headers=Header({"content-type": "application/json"}),
        version="1.1",
        method="POST",
        transport=cast(TransportProtocol, None),
        app=app,
    )
    result.body = json.dumps(body).encode()
    result.ctx.user = (
        SimpleNamespace(id=1, role=UserRole.ADMIN) if authenticated else None
    )
    return result


@pytest.mark.parametrize(
    ("handler", "kwargs"),
    [
        (routes.persistent_chat, {"conversation_id": 1}),
        (routes.list_models, {}),
        (routes.delete_conversations, {}),
        (routes.record_device, {"conversation_id": 1, "call_id": "nav"}),
        (routes.submit_answers, {"conversation_id": 1, "call_id": "question"}),
    ],
)
def test_login_required(application, handler, kwargs):
    with pytest.raises(UnauthorizedException):
        asyncio.run(handler(request(application, authenticated=False), **kwargs))


@pytest.mark.parametrize(
    ("handler", "kwargs"),
    [
        (routes.list_models, {}),
        (routes.list_conversations, {}),
        (routes.create_conversation, {}),
        (routes.get_turns, {"conversation_id": 1}),
        (routes.persistent_chat, {"conversation_id": 1}),
        (routes.record_device, {"conversation_id": 1, "call_id": "nav"}),
        (routes.submit_answers, {"conversation_id": 1, "call_id": "question"}),
    ],
)
def test_reader_access(application, handler, kwargs):
    req = request(application)
    req.ctx.user.role = UserRole.USER
    with pytest.raises(ForbiddenException):
        asyncio.run(handler(req, **kwargs))


def test_invalid_request(application, monkeypatch):
    respond = AsyncMock()
    monkeypatch.setattr(Request, "respond", respond)

    with pytest.raises(ValidationError):
        asyncio.run(
            call_route(
                routes.persistent_chat,
                request(application, body={**BODY, "user_id": 2}),
                conversation_id=1,
            )
        )

    respond.assert_not_awaited()


def test_heartbeat_and_disconnect(application, monkeypatch):
    frames = []
    stopped = []
    monkeypatch.setattr(routes, "HEARTBEAT_INTERVAL", 0.01)

    async def stream(*_):
        try:
            yield AssistantEvent(event="start", data={"turn_id": "test"})
            await asyncio.Future()
        finally:
            stopped.append(True)

    async def send(frame):
        frames.append(frame)
        if frame.startswith(":"):
            raise BrokenPipeError

    response = SimpleNamespace(send=send)
    monkeypatch.setattr(Request, "respond", AsyncMock(return_value=response))
    with pytest.raises(BrokenPipeError):
        asyncio.run(routes.serve_events(request(application), stream()))

    assert frames[0].startswith("event: start\n")
    assert frames[-1] == ": keep-alive\n\n"
    assert stopped == [True]


def test_stream_crash(application, monkeypatch, caplog):
    frames = []

    async def stream(*_):
        yield AssistantEvent(event="start", data={"turn_id": "test"})
        raise RuntimeError("broken index")

    async def send(frame):
        frames.append(frame)

    monkeypatch.setattr(
        Request, "respond", AsyncMock(return_value=SimpleNamespace(send=send))
    )
    asyncio.run(routes.serve_events(request(application), stream()))

    assert frames[-1] == 'event: error\ndata: {"code":"internal_server_error"}\n\n'
    assert "broken index" in caplog.text and "broken index" not in "".join(frames)


def test_cancel_backpressure(application, monkeypatch):
    async def run():
        sending = asyncio.Event()
        stopped = asyncio.Event()
        produced = []

        async def stream(*_):
            try:
                while True:
                    produced.append(True)
                    yield AssistantEvent(event="text_delta", data={"text": "x"})
            finally:
                stopped.set()

        async def send(_):
            sending.set()
            await asyncio.Future()

        monkeypatch.setattr(
            Request, "respond", AsyncMock(return_value=SimpleNamespace(send=send))
        )
        task = asyncio.create_task(routes.serve_events(request(application), stream()))
        await asyncio.wait_for(sending.wait(), 5)
        await asyncio.sleep(0)
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task

        assert stopped.is_set()
        assert len(produced) <= 18

    asyncio.run(run())


def test_http_contract(application, monkeypatch):
    app = application
    app.config.AUTO_EXTEND = False
    app.config.TOUCHUP = False
    app.config.AUTH_EXCLUDE_PATHS = []
    app.config.TOKEN_EXPIRATION_HOURS = 24
    app.asgi = True
    app.blueprint(routes.assistant, url_prefix="/_api/assistant")
    app.register_middleware(on_request, "request")
    app.register_middleware(on_response, "response")
    user = SimpleNamespace(
        id=1, role=UserRole.ADMIN, expire_at=timezone.now() + timedelta(hours=1)
    )
    app.shared_ctx.sessions = {"browser-session": user}
    users = []

    async def stream(turn, user):
        users.append(user)
        assert turn.prompt == "hello"
        yield AssistantEvent(
            event="start",
            data={"turn_id": str(turn.id), "conversation_id": turn.conversation_id},
        )
        yield AssistantEvent(event="text_delta", data={"text": "你好\n世界"})
        yield AssistantEvent(event="done", data={"usage": None, "tool_calls": 0})

    monkeypatch.setattr(routes.AssistantService, "stream", stream)

    async def run():
        async with memory_db():
            await User.create(id=1, username="owner", password="unused", role="admin")
            await User.create(id=2, username="other", password="unused", role="admin")
            provider = await AIProvider.create(
                name="Enabled",
                base_url="https://private.example",
                model_ids=["test"],
                api_key="encrypted-secret",
            )
            await AIProvider.create(
                name="Disabled",
                base_url="https://example.test",
                model_ids=["hidden"],
                enabled=False,
            )
            await AIProvider.create(
                name="Unconfigured", base_url="https://example.test"
            )
            await app._startup()

            async with httpx.AsyncClient(
                transport=httpx.ASGITransport(app=app), base_url="http://test"
            ) as client:
                for headers in ({}, {"authorization": "Bearer ks_mcp_not_a_session"}):
                    denied = await client.post(
                        "/_api/assistant/conversations/1/chat",
                        json=BODY,
                        headers=headers,
                    )
                    assert denied.status_code == 401
                assert users == []

                headers = {"authorization": "Bearer browser-session"}
                models = await client.get("/_api/assistant/models", headers=headers)
                assert models.json()["data"] == [
                    {"id": provider.id, "name": "Enabled", "model_ids": ["test"]}
                ]
                assert "private.example" not in models.text
                assert "encrypted-secret" not in models.text

                retired = await client.post(
                    "/_api/assistant/chat", json=BODY, headers=headers
                )
                assert retired.status_code == 404

                created = await client.post(
                    "/_api/assistant/conversations",
                    json={"model": BODY["model"]},
                    headers=headers,
                )
                conversation_id = created.json()["data"]["id"]
                path = f"/_api/assistant/conversations/{conversation_id}"

                reply = await client.post(
                    path + "/chat",
                    json={
                        "model": BODY["model"],
                        "prompt": "hello",
                        "request_id": "first",
                    },
                    headers=headers,
                )
                assert reply.status_code == 200
                assert reply.headers["content-type"].startswith("text/event-stream")
                assert reply.headers["cache-control"] == "no-store"
                assert reply.headers["x-accel-buffering"] == "no"
                assert (
                    'event: text_delta\ndata: {"text":"你好\\n世界"}\n\n' in reply.text
                )
                assert reply.text.endswith(
                    'event: done\ndata: {"usage":null,"tool_calls":0}\n\n'
                )
                assert users[0].id == 1
                assert users[0].role == UserRole.ADMIN

                history = await client.get(path + "/turns", headers=headers)
                assert history.headers["cache-control"] == "no-store"
                assert history.json()["data"]["items"][0]["content"] == "你好\n世界"

                renamed = await client.patch(
                    path, json={"title": "Restored chat"}, headers=headers
                )
                assert renamed.json()["data"]["title"] == "Restored chat"

                app.shared_ctx.sessions["other-session"] = SimpleNamespace(
                    id=2,
                    role=UserRole.ADMIN,
                    expire_at=timezone.now() + timedelta(hours=1),
                )
                other_headers = {"authorization": "Bearer other-session"}
                other = await client.get(path + "/turns", headers=other_headers)
                assert other.status_code == 404

                await User.filter(id=user.id).update(role=UserRole.USER)
                denied = await client.get(path + "/turns", headers=headers)
                assert denied.status_code == 403
                denied = await client.post(path + "/chat", json=BODY, headers=headers)
                assert denied.status_code == 403
                assert len(users) == 1
                await User.filter(id=user.id).update(role=UserRole.ADMIN)

                graph = await FlowGraph.create(
                    name="Upload fixture", category="indexer", state="draft"
                )
                canvas = {
                    "nodes": [
                        {
                            "id": "script",
                            "data": {
                                "$schema": "script",
                                "script": {
                                    "language": "python",
                                    "code": "# Original\n" * 16000,
                                },
                            },
                        }
                    ],
                    "edges": [],
                }
                upload = {"workflow_id": graph.id, "draft_version": 0, "canvas": canvas}
                assert len(dumps(upload)) > 128 * 1024

                for auth, status in (
                    ({"authorization": "Bearer invalid"}, 401),
                    (other_headers, 404),
                ):
                    denied = await client.post(
                        path + "/snapshots", json=upload, headers=auth
                    )
                    assert denied.status_code == status

                attached = await client.post(
                    path + "/snapshots", json=upload, headers=headers
                )
                assert attached.status_code == 200
                assert attached.headers["cache-control"] == "no-store"
                reference = attached.json()["data"]

                app.shared_ctx.sessions["browser-session"].role = UserRole.USER
                denied = await client.post(
                    path + "/snapshots", json=upload, headers=headers
                )
                assert denied.status_code == 403

                app.shared_ctx.sessions["browser-session"].role = UserRole.ADMIN
                repeated = await client.post(
                    path + "/snapshots", json=upload, headers=headers
                )
                assert repeated.json()["data"] == reference

                for attachment in (
                    {},
                    {"canvas": {"nodes": [], "edges": []}},
                    {
                        "snapshot_id": reference["snapshot_id"],
                        "canvas": {"nodes": [], "edges": []},
                    },
                ):
                    rejected = await client.post(
                        path + "/chat",
                        json={
                            "model": BODY["model"],
                            "prompt": "Inspect",
                            "request_id": "rejected",
                            "context": {
                                "page_type": "workflow_designer",
                                "route": f"/settings/workflows/graphs/{graph.id}",
                                "resource_id": graph.id,
                                "draft_version": 0,
                                "unsaved": True,
                                **attachment,
                            },
                        },
                        headers=headers,
                    )
                    assert rejected.status_code == 400

                reply = await client.post(
                    path + "/chat",
                    json={
                        "model": BODY["model"],
                        "prompt": "hello",
                        "request_id": "attached",
                        "context": {
                            "page_type": "workflow_designer",
                            "route": f"/settings/workflows/graphs/{graph.id}",
                            "resource_id": graph.id,
                            "draft_version": 0,
                            "snapshot_id": reference["snapshot_id"],
                            "unsaved": True,
                            "selected_node_ids": ["script"],
                        },
                    },
                    headers=headers,
                )
                assert "event: done" in reply.text

                history = await client.get(path + "/turns", headers=headers)
                stored = history.json()["data"]["items"][-1]["context"]
                assert "canvas" not in stored
                assert stored["snapshot_id"] == reference["snapshot_id"]
                await graph.refresh_from_db()
                assert graph.draft is None

                listing = await client.get(
                    "/_api/assistant/conversations", headers=other_headers
                )
                assert listing.json()["data"]["items"] == []

                await client.delete(path, headers=headers)
                missing = await client.get(path + "/turns", headers=headers)
                assert missing.status_code == 404

                ids = []
                for title in ("First selected chat", "Second selected chat"):
                    created = await client.post(
                        "/_api/assistant/conversations",
                        json={"model": BODY["model"], "title": title},
                        headers=headers,
                    )
                    ids.append(created.json()["data"]["id"])

                batch_path = "/_api/assistant/conversations/delete"
                for auth, status in (
                    ({"authorization": "Bearer invalid"}, 401),
                    (other_headers, 404),
                ):
                    denied = await client.post(
                        batch_path, json={"ids": ids}, headers=auth
                    )
                    assert denied.status_code == status

                invalid = await client.post(
                    batch_path, json={"ids": []}, headers=headers
                )
                assert invalid.status_code == 400

                deleted = await client.post(
                    batch_path, json={"ids": ids}, headers=headers
                )

                assert deleted.status_code == 200
                assert deleted.headers["cache-control"] == "no-store"
                assert deleted.json()["data"] is None
                listing = await client.get(
                    "/_api/assistant/conversations", headers=headers
                )
                assert listing.json()["data"]["items"] == []

    asyncio.run(run())


def test_canvas_edit_routes(application):
    from app.core.ai import tools
    from app.models.assistant import (
        AssistantProposal,
        AssistantToolCall,
        AssistantTurnRequest,
        ConversationCreate,
    )
    from app.services.assistant_sessions import AssistantSessionService as Sessions
    from tests.test_assistant_proposals import document, set_url

    app = application
    app.config.AUTO_EXTEND = False
    app.config.TOUCHUP = False
    app.config.AUTH_EXCLUDE_PATHS = []
    app.config.TOKEN_EXPIRATION_HOURS = 24
    app.asgi = True
    app.blueprint(routes.assistant, url_prefix="/_api/assistant")
    app.register_middleware(on_request, "request")
    app.register_middleware(on_response, "response")
    expire = timezone.now() + timedelta(hours=1)
    app.shared_ctx.sessions = {
        "owner": SimpleNamespace(id=1, role=UserRole.ADMIN, expire_at=expire),
        "other": SimpleNamespace(id=2, role=UserRole.ADMIN, expire_at=expire),
    }
    owner = {"authorization": "Bearer owner"}

    async def run():
        async with memory_db():
            for user_id, name in ((1, "owner"), (2, "other")):
                await User.create(id=user_id, username=name, password="x", role="admin")
            graph = await FlowGraph.create(
                name="Route fixture",
                category="schedule",
                state="draft",
                draft=document(),
            )
            user = app.shared_ctx.sessions["owner"]
            conversation = await Sessions.create(
                ConversationCreate(model=BODY["model"]), user
            )
            turn = await Sessions.begin(
                conversation["id"],
                AssistantTurnRequest(
                    model=BODY["model"], request_id="turn", prompt="Repair"
                ),
                user,
            )
            capture = await Sessions.snapshot(
                conversation["id"],
                graph.id,
                0,
                GraphDocument.model_validate(document()),
                "canvas",
                user,
            )
            arguments = dumps(
                {
                    "workflow_id": graph.id,
                    "draft_version": 0,
                    "snapshot_id": capture.id,
                    "changes": [set_url()],
                }
            ).decode()
            await AssistantToolCall.create(
                turn_id=turn.id,
                call_id="call",
                name="preview_workflow_draft",
                arguments=arguments,
            )
            preview = await tools.execute_tool(
                "preview_workflow_draft",
                arguments,
                user,
                conversation_id=conversation["id"],
                call_id="call",
                canvas={
                    "resource_id": graph.id,
                    "draft_version": 0,
                    "snapshot_id": capture.id,
                },
                canvas_snapshot_id=capture.id,
            )
            await Sessions.finish(turn, status="complete", content="Ready")

            record = await AssistantProposal.get(id=preview["data"]["proposal_id"])
            path = (
                f"/_api/assistant/conversations/{conversation['id']}"
                f"/proposals/{record.id}"
            )
            decision = {
                "workflow_id": graph.id,
                "base_version": 0,
                "digest": record.digest,
                "base_snapshot_id": capture.id,
            }
            await app._startup()

            async with httpx.AsyncClient(
                transport=httpx.ASGITransport(app=app), base_url="http://test"
            ) as client:
                assert (await client.get(path + "/canvas")).status_code == 401
                other = await client.get(
                    path + "/canvas", headers={"authorization": "Bearer other"}
                )
                assert other.status_code == 404

                view = await client.get(path + "/canvas", headers=owner)
                assert view.headers["cache-control"] == "no-store"
                assert view.json()["data"]["change_count"] == 1
                assert "workflow" not in view.json()["data"]
                assert (
                    view.json()["data"]["canvas"]["nodes"][0]["data"]["url"]
                    == "https://new.test"
                )

                for obsolete in (path, path + "/changes", path + "/value"):
                    assert (
                        await client.get(obsolete, headers=owner)
                    ).status_code == 404
                assert (
                    await client.post(path + "/refresh", json=decision, headers=owner)
                ).status_code == 404

                missing_base = {
                    key: value
                    for key, value in decision.items()
                    if key != "base_snapshot_id"
                }
                assert (
                    await client.post(
                        path + "/confirm", json=missing_base, headers=owner
                    )
                ).status_code == 400
                legacy = await client.post(
                    path + "/confirm",
                    json={**decision, "canvas": document()},
                    headers=owner,
                )
                assert legacy.status_code == 400
                extra = await client.post(
                    path + "/confirm", json={**decision, "user_id": 2}, headers=owner
                )
                assert extra.status_code == 400

                changed = await client.post(
                    path + "/confirm",
                    json={**decision, "digest": "f" * 64},
                    headers=owner,
                )
                assert changed.status_code == 409
                assert changed.json()["message"] == "assistant_proposal_changed"

                # earlier owner responses set a session cookie
                client.cookies.clear()
                assert (await client.get(path + "/outcome")).status_code == 401
                assert (
                    await client.get(
                        path + "/outcome", headers={"authorization": "Bearer other"}
                    )
                ).status_code == 404

                pending = await client.get(path + "/outcome", headers=owner)
                assert pending.headers["cache-control"] == "no-store"
                assert pending.json()["data"]["proposal"]["status"] == "pending"
                assert pending.json()["data"]["workflow"] is None
                assert "canvas" not in pending.json()["data"]

                for _ in range(2):
                    saved = await client.post(
                        path + "/confirm", json=decision, headers=owner
                    )
                    assert saved.json()["data"]["proposal"]["status"] == "saved"
                    assert saved.json()["data"]["proposal"]["saved_version"] == 1
                    assert saved.json()["data"]["workflow"]["draft_version"] == 1

                cancelled = await client.post(
                    path + "/cancel", json=missing_base, headers=owner
                )
                assert cancelled.json()["data"]["proposal"]["status"] == "saved"

                await graph.refresh_from_db()
                assert graph.draft_version == 1
                await graph.delete()
                assert (
                    await client.get(path + "/canvas", headers=owner)
                ).status_code == 404

                recovered = await client.get(path + "/outcome", headers=owner)
                assert recovered.json()["data"]["proposal"]["status"] == "saved"
                assert recovered.json()["data"]["workflow"] is None

    asyncio.run(run())
