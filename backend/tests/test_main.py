"""Unit tests for application lifecycle handling."""

import asyncio
from collections.abc import Callable, Coroutine
from types import SimpleNamespace
from typing import Any, cast
from unittest.mock import AsyncMock, Mock, call

import pytest
from sanic import Sanic

from app import main
from app.core.exceptions import KaloscopeException
from app.models.assistant import (
    AssistantToolCall,
    AssistantTurnRequest,
    ConversationCreate,
)
from app.models.user import User, UserInfo
from app.services.assistant_sessions import AssistantSessionService as Sessions
from tests.helpers import memory_db


@pytest.mark.parametrize("cancel_first", [False, True])
def test_shutdown_retry(monkeypatch, cancel_first):
    app = SimpleNamespace(ctx=SimpleNamespace())
    cleanup = Mock()
    steps = (
        "close_mcp",
        "shutdown_monitors",
        "save_sessions",
        "close_dl_syncer",
        "close_lib_watcher",
        "close_flow_engine",
        "close_http_client",
        "close_orm",
        "detach_log_monitor",
    )
    for name in steps:
        callback = AsyncMock()
        cleanup.attach_mock(callback, name)
        monkeypatch.setattr(main, name, callback)

    async def run():
        entered = asyncio.Event()
        release = asyncio.Event()

        async def wait_for_release(_app):
            entered.set()
            await release.wait()

        cleanup.close_mcp.side_effect = wait_for_release
        first = asyncio.create_task(main.before_server_stop(app))
        await entered.wait()
        second = asyncio.create_task(main.before_server_stop(app))
        await asyncio.sleep(0)

        if cancel_first:
            first.cancel()
            with pytest.raises(asyncio.CancelledError):
                await first

        release.set()
        await second
        if not cancel_first:
            await first
        await main.before_server_stop(app)

    asyncio.run(run())

    assert cleanup.mock_calls == [
        getattr(call, name)(*(() if name == "shutdown_monitors" else (app,)))
        for name in steps
    ]


def test_startup_order(monkeypatch):
    startup = Mock()
    steps = (
        "init_shared_ctx",
        "init_workspace",
        "init_secret_key",
        "upgrade_db",
        "recover_assistant",
        "start_log_collector",
    )
    for name in steps:
        callback = AsyncMock()
        startup.attach_mock(callback, name)
        monkeypatch.setattr(main, name, callback)

    app = cast(Sanic, SimpleNamespace())
    start = cast(Callable[[Sanic], Coroutine[Any, Any, None]], main.main_process_start)
    asyncio.run(start(app))

    assert startup.mock_calls == [getattr(call, name)(app) for name in steps]


def test_recover_assistant(monkeypatch, tmp_path):
    db_url = f"sqlite://{tmp_path / 'db.sqlite3'}"
    config = {**main.tortoise_config, "connections": {"default": db_url}}
    monkeypatch.setattr(main, "tortoise_config", config)
    model = {"provider_id": 1, "model_id": "fixture"}

    def request(key):
        return AssistantTurnRequest.model_validate(
            {"model": model, "request_id": key, "prompt": "Continue"}
        )

    async def run():
        async with memory_db(db_url):
            account = await User.create(username="owner", password="", role="admin")
            owner = cast(UserInfo, SimpleNamespace(id=account.id, role="admin"))
            chat = await Sessions.create(
                ConversationCreate.model_validate({"model": model}), owner
            )
            done = await Sessions.begin(chat["id"], request("done"), owner)
            await Sessions.finish(done, content="Finished", status="complete")
            active = await Sessions.begin(chat["id"], request("active"), owner)
            await Sessions.checkpoint(active, content="Partial")
            await AssistantToolCall.create(
                turn=active, call_id="one", name="list_node_types", arguments="{}"
            )
            with pytest.raises(KaloscopeException, match="assistant_busy"):
                await Sessions.begin(chat["id"], request("next"), owner)

        # the process stops here without finishing the reply
        await main.recover_assistant(cast(Sanic, SimpleNamespace()))

        async with memory_db(db_url):
            await done.refresh_from_db()
            await active.refresh_from_db()
            assert (done.status, done.content) == ("complete", "Finished")
            assert (active.status, active.content) == ("interrupted", "Partial")
            assert active.error == "assistant_stream_interrupted"
            assert (await AssistantToolCall.get(call_id="one")).status == "interrupted"
            await Sessions.begin(chat["id"], request("next"), owner)

    asyncio.run(run())
