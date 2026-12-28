"""Exercise personal settings, page context and device action receipts."""

import asyncio

import pytest
from pydantic import ValidationError

from app.core.ai.tools import execute_tool, media_resources
from app.core.exceptions import (
    ErrorCode,
    ForbiddenException,
    KaloscopeException,
    NotFoundException,
)
from app.models.assistant import AssistantToolCall, ConversationCreate, WebSearchContext
from app.models.flow import FlowGraph
from app.models.mcp import MCPAccessTokenCreate, MCPTokenScope
from app.models.media import MediaItem, MediaLib
from app.models.user import DisplayPreference, Permissions, UserRole
from app.services.assistant_sessions import AssistantSessionService as Sessions
from app.services.mcp import MCPAccessTokenService
from app.services.user import UserService
from app.utils.json import dumps
from tests.test_assistant_persistence import MODEL, database, request
from tests.test_mcp import application, call


@pytest.mark.parametrize(
    "change",
    [
        {"key": "read_records", "value": False},
        {"key": "homepage", "value": "//elsewhere"},
        {"key": "vibration", "value": "yes"},
        {"key": "vibration", "value": True, "user_id": 2},
    ],
)
def test_rejected_setting(change):
    with pytest.raises(ValidationError):
        DisplayPreference.model_validate(change)


def test_personal_settings(monkeypatch):
    async def run():
        async with application() as app:
            monkeypatch.setattr(
                UserService, "shared_ctx", classmethod(lambda cls: app.shared_ctx)
            )
            admin = app.shared_ctx.sessions["admin"]
            token = (
                await MCPAccessTokenService.create(
                    admin.id,
                    MCPAccessTokenCreate(
                        name="preferences", scope=MCPTokenScope.READ_WRITE
                    ),
                )
            )["token"]
            read = await call(app, "get_personal_preferences", {})
            assert read["structuredContent"]["vibration"] is False
            change = {"key": "vibration", "value": True}
            assert (await call(app, "set_personal_preference", {"change": change}))[
                "isError"
            ]
            saved = await call(
                app, "set_personal_preference", {"change": change}, token=token
            )
            assert saved["structuredContent"]["vibration"] is True
            updated = await execute_tool(
                "get_personal_preferences",
                "{}",
                admin,
                conversation_id=1,
                call_id="pref",
            )
            assert updated["data"] == saved["structuredContent"]
            denied = await execute_tool(
                "set_personal_preference",
                '{"key":"homepage","value":"/downloads"}',
                app.shared_ctx.sessions["reader"],
                conversation_id=1,
                call_id="denied",
            )
            assert not denied["ok"]
            assert (await call(app, "get_personal_preferences", {}))[
                "structuredContent"
            ]["homepage"] == "/dashboard"

    asyncio.run(run())


def test_stale_dashboard():
    async def run():
        async with database() as (owner, other):
            lib = await MediaLib.create(
                name="Books", lib_type="novel", dir="/books", priority=1
            )
            kept, hidden, deleted = [
                await MediaItem.create(
                    lib=lib, name=name, dir="/books", path=f"/books/{name}.txt"
                )
                for name in ("kept", "hidden", "deleted")
            ]
            await MediaItem.filter(id=hidden.id).update(visible=False)
            await MediaItem.filter(id=deleted.id).delete()
            context = {
                "page_type": "dashboard",
                "route": "/dashboard",
                "read_ids": [deleted.id, kept.id],
                "watch_ids": [hidden.id],
            }

            async def begin(user, page):
                conv = await Sessions.create(
                    ConversationCreate.model_validate({"model": MODEL}), user
                )
                return await Sessions.begin(conv["id"], request(context=page), user)

            turn = await begin(owner, context)
            assert turn.context["read_ids"] == [kept.id]
            assert turn.context["watch_ids"] == []
            assert turn.resource_ids == [f"media_lib:{lib.id}"]

            empty = await begin(owner, {**context, "read_ids": [deleted.id]})
            assert empty.context["read_ids"] == [] and empty.resource_ids == []

            # existing works outside the account's libraries still stop the message
            other.role, other.perms = UserRole.USER, Permissions()
            with pytest.raises(ForbiddenException):
                await begin(other, context)

    asyncio.run(run())


@pytest.mark.parametrize("page", ["media_library", "media_item"])
@pytest.mark.parametrize("role", [UserRole.ADMIN, UserRole.USER])
def test_deleted_library(page, role):
    async def run():
        async with database() as (user, _):
            lib = await MediaLib.create(
                name="Books", lib_type="novel", dir="/books", priority=1
            )
            item = await MediaItem.create(
                lib=lib, name="Book", dir="/books", path="/books/book.txt"
            )
            route = f"/medialibs/{lib.id}"
            context = (
                {"page_type": page, "route": route, "resource_id": lib.id}
                if page == "media_library"
                else {
                    "page_type": page,
                    "route": f"{route}/{item.id}",
                    "resource_id": item.id,
                    "library_id": lib.id,
                }
            )
            user.role, user.perms = role, Permissions()

            async def begin():
                conv = await Sessions.create(
                    ConversationCreate.model_validate({"model": MODEL}), user
                )
                return await Sessions.begin(conv["id"], request(context=context), user)

            if role == UserRole.ADMIN:
                assert (await begin()).resource_ids == [f"media_lib:{lib.id}"]
            else:
                # an existing library outside the account's grant stays refused
                with pytest.raises(KaloscopeException) as error:
                    await begin()
                assert error.value.message == ErrorCode.PERMISSION_DENIED

            await lib.delete()
            turn = await begin()
            assert turn.context is None and turn.resource_ids == []

    asyncio.run(run())


def test_device_receipt():
    async def run():
        async with database() as (owner, other):
            lib = await MediaLib.create(
                name="Books", lib_type="novel", dir="/books", priority=1
            )
            item = await MediaItem.create(
                lib=lib, name="Book", dir="/books", path="/books/work.txt"
            )
            context = {
                "page_type": "dashboard",
                "route": "/dashboard",
                "read_ids": [item.id],
                "watch_ids": [],
            }
            conv = (
                await Sessions.create(
                    ConversationCreate.model_validate({"model": MODEL}), owner
                )
            )["id"]
            turn = await Sessions.begin(conv, request(context=context), owner)
            assert turn.resource_ids == [f"media_lib:{lib.id}"]
            target = {"page": "resume_reading", "resource_id": item.id}
            result = await execute_tool(
                "navigate",
                dumps(target).decode(),
                owner,
                conversation_id=conv,
                call_id="device",
            )
            assert result["data"]["path"] == f"/medialibs/{lib.id}/{item.id}"
            assert "device_outcome" not in result["data"]
            assert (
                media_resources("navigate", target, result["data"]) == turn.resource_ids
            )
            mismatch = await execute_tool(
                "navigate",
                dumps({**target, "page": "play_video"}).decode(),
                owner,
                conversation_id=conv,
                call_id="wrong",
            )
            assert not mismatch["ok"]
            await AssistantToolCall.create(
                turn_id=turn.id,
                name="navigate",
                call_id="device",
                arguments="{}",
                status="complete",
                result=result,
            )
            await Sessions.finish(turn, status="complete")
            with pytest.raises(NotFoundException):
                await Sessions.record_device_result(conv, "device", True, other)
            assert (
                await Sessions.record_device_result(conv, "device", False, owner)
                == "unconfirmed"
            )
            assert (
                await Sessions.record_device_result(conv, "device", True, owner)
                == "opened"
            )
            assert (
                await Sessions.record_device_result(conv, "device", False, owner)
                == "opened"
            )
            owner.role = "user"
            owner.perms = Permissions()
            with pytest.raises(ForbiddenException):
                await Sessions.record_device_result(conv, "device", True, owner)
            with pytest.raises(ForbiddenException):
                await Sessions.begin(conv, request("revoked", context=context), owner)

    asyncio.run(run())


def test_search_context():
    async def run():
        async with database() as (owner, _):
            graph = await FlowGraph.create(
                name="Search", category="indexer", state="published"
            )
            owner.role = "user"
            owner.perms = Permissions(indexer_ids=[graph.id])
            conv = (
                await Sessions.create(
                    ConversationCreate.model_validate({"model": MODEL}), owner
                )
            )["id"]
            context = {
                "page_type": "web_search",
                "route": f"/websearch/{graph.id}",
                "workflow_id": graph.id,
                "keyword": "fixture",
            }
            turn = await Sessions.begin(conv, request(context=context), owner)
            assert turn.resource_ids == [graph.id]
            assert turn.context == context
            await Sessions.finish(turn, status="complete")
            with pytest.raises(ValidationError):
                WebSearchContext.model_validate(
                    {**context, "route": f"/websearch/{graph.id + 1}"}
                )
            owner.perms = Permissions()
            with pytest.raises(KaloscopeException, match="permission_denied"):
                await Sessions.begin(conv, request("denied", context=context), owner)

    asyncio.run(run())
