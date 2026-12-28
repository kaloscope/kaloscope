"""Unit tests for runtime monkey patches."""

import asyncio
import subprocess
import sys
from pathlib import Path
from typing import cast

import pytest
from tortoise.backends.sqlite.client import (
    SqliteClient,
    SqliteTransactionContext,
    SqliteTransactionWrapper,
)
from tortoise.connection import get_connections
from tortoise.exceptions import TransactionManagementError
from tortoise.transactions import in_transaction

from app.core.monkeypatch import _patch_tortoise_sqlite_transactions
from app.models.media import LibType, MediaLib
from tests.helpers import memory_db


def test_main_applies_patches():
    """Test that Sanic startup imports apply backend monkey patches."""
    backend_dir = Path(__file__).resolve().parents[1]
    result = subprocess.run(
        [
            sys.executable,
            "-c",
            (
                "import app.main; "
                "import sanic.mixins.startup as startup; "
                "from sanic.worker.manager import WorkerManager; "
                "from tortoise.migrations.schema_editor.base import BaseSchemaEditor; "
                "from tortoise.migrations.schema_editor.sqlite import "
                "SqliteSchemaEditor; "
                "assert SqliteSchemaEditor.remove_field is "
                "BaseSchemaEditor.remove_field; "
                "from tortoise.backends.sqlite.client import "
                "SqliteTransactionContext; "
                "assert SqliteTransactionContext.__aenter__.__module__ == "
                "'app.core.monkeypatch'; "
                "print(startup.get_ssl_context.__module__); "
                "print(WorkerManager.THRESHOLD)"
            ),
        ],
        cwd=backend_dir,
        capture_output=True,
        text=True,
        check=False,
    )

    assert result.returncode == 0, result.stderr
    assert result.stdout.splitlines() == ["app.core.monkeypatch", "600"]


@pytest.fixture
def transactions(monkeypatch):
    # record the library method so the patch does not leak into other modules
    monkeypatch.setattr(
        SqliteTransactionContext, "__aenter__", SqliteTransactionContext.__aenter__
    )
    _patch_tortoise_sqlite_transactions()


@pytest.mark.usefixtures("transactions")
@pytest.mark.parametrize("started", [False, True])
def test_cancelled_transaction(started):
    async def run():
        async with memory_db():
            await MediaLib.create(
                name="a", dir="/a", lib_type=LibType.MOVIE, priority=0
            )
            client = cast(SqliteClient, get_connections().get("default"))
            connection = client._connection
            assert connection is not None

            async def write():
                async with in_transaction():
                    await MediaLib.all().update(priority=1)
                    await asyncio.Event().wait()

            task = asyncio.create_task(write())
            while not client._lock.locked():
                await asyncio.sleep(0)
            while started and not connection.in_transaction:
                await asyncio.sleep(0)
            task.cancel()
            with pytest.raises(asyncio.CancelledError):
                await task

            # other requests share this connection and its lock
            async with asyncio.timeout(2):
                async with in_transaction():
                    assert (await MediaLib.get(name="a")).priority == 0
            assert not connection.in_transaction

    asyncio.run(run())


@pytest.mark.usefixtures("transactions")
@pytest.mark.parametrize(
    ("owner", "step"),
    [
        (SqliteTransactionContext, "ensure_connection"),
        (SqliteTransactionWrapper, "begin"),
    ],
)
def test_failed_transaction(monkeypatch, owner, step):
    async def fail(_self):
        raise TransactionManagementError("database is locked")

    async def run():
        async with memory_db():
            client = get_connections().get("default")
            with monkeypatch.context() as patch:
                patch.setattr(owner, step, fail)
                with pytest.raises(TransactionManagementError):
                    async with in_transaction():
                        pass

            assert get_connections().get("default") is client
            async with asyncio.timeout(2):
                async with in_transaction():
                    assert await MediaLib.all().count() == 0

    asyncio.run(run())
