"""Unit tests for read-only assistant download task queries."""

import asyncio
import json
from contextlib import asynccontextmanager
from types import SimpleNamespace
from typing import cast
from unittest.mock import AsyncMock, Mock

import httpx
import pytest

from app.core.ai import tools
from app.core.config import KaloscopeConfig
from app.core.exceptions import ForbiddenException
from app.models.download import (
    Downloader,
    DownloadPlanAttempt,
    DownloadTask,
    OfflineDownloadErrorKind,
    OfflineDownloadJob,
)
from app.models.user import Permissions, UserInfo, UserRole
from tests.agent_metrics import measure_reads
from tests.helpers import memory_db
from tests.test_mcp import application
from tests.test_mcp import call as mcp_call

ADMIN = cast(UserInfo, SimpleNamespace(id=1, role=UserRole.ADMIN))
READER = cast(UserInfo, SimpleNamespace(id=2, role=UserRole.USER, perms=Permissions()))
CONFIG = """driver: rpc
name: {name}
protocol: http
host: localhost
port: 9000
auth:
  password: private-downloader-password
methods:
  list:
    get: /tasks
"""
LONG_ERROR = "Tracker rejected the request. " * 40


@pytest.fixture(autouse=True)
def network(monkeypatch):
    monkeypatch.setattr(
        KaloscopeConfig, "_config", SimpleNamespace(secret_key_enabled=False)
    )
    trap = AsyncMock(side_effect=AssertionError("Reads must not poll downloaders"))
    monkeypatch.setattr(httpx.AsyncClient, "send", trap)
    return trap


@asynccontextmanager
async def downloads():
    """Create two downloaders with active, intermediate, failed and completed tasks.

    Yields:
        The downloaders and tasks used by the queries.
    """
    async with memory_db():
        alpha = await Downloader.create(
            name="Alpha", config=CONFIG.format(name="Alpha"), priority=1
        )
        beta = await Downloader.create(
            name="Beta", config=CONFIG.format(name="Beta"), priority=2
        )

        rows = [
            (alpha, "Ubuntu ISO", "downloading", "active", 25.0, None),
            # intermediate phases can report full progress before completion
            (alpha, "Archive pull", "pulling", "running", 100.0, None),
            (beta, "Unconfirmed submit", "submit_unknown", None, None, None),
            (beta, "Broken tracker", "error", "error", 10.0, LONG_ERROR),
            (alpha, "Paused show", "paused", "paused", 40.0, "Paused by user"),
            (alpha, "Finished movie", "completed", "seeding", 100.0, None),
            (beta, "Finished album", "completed", "complete", 100.0, None),
        ]
        tasks = {}
        for downloader, name, state, raw_state, percentage, error in rows:
            tasks[name] = await DownloadTask.create(
                downloader=downloader,
                name=name,
                dir="/private/downloads",
                state=state,
                raw_state=raw_state,
                percentage=percentage,
                error_msg=error,
                total_size=1000 if percentage is not None else None,
                completed_size=(
                    int(percentage * 10) if percentage is not None else None
                ),
                dl_speed=2048 if state == "downloading" else None,
                magnet_link="magnet:?xt=urn:btih:private-source-token",
                files=["private-file"],
            )

        await OfflineDownloadJob.create(
            download=tasks["Broken tracker"],
            job_uuid="fixture",
            source_fingerprint="fixture",
            remote_dir="/remote/fixture",
            last_error_kind=OfflineDownloadErrorKind.REMOTE_FAILED,
        )

        yield SimpleNamespace(alpha=alpha, beta=beta, tasks=tasks)


def tasks(result):
    """Read the compact task summaries from a list result.

    Args:
        result: Successful `list_download_tasks` result.

    Returns:
        One summary per returned task.
    """
    return result["data"]["items"]


async def call(arguments=None, user=ADMIN, name="list_download_tasks"):
    """Execute one assistant tool with JSON arguments.

    Args:
        arguments: Tool arguments; omitted for none.
        user: Account executing the tool.
        name: Registered tool name.

    Returns:
        The sanitized tool result.
    """
    return await tools.execute_tool(
        name, json.dumps(arguments or {}), user, conversation_id=1, call_id="test"
    )


@pytest.mark.parametrize(
    ("scope", "total"), [("all", 7), ("active", 5), ("completed", 2)]
)
def test_scopes(scope, total):
    async def run():
        async with downloads():
            result = await call({"scope": scope})

            data = result["data"]
            assert data["scope"] == scope
            assert data["total"] == total
            assert data["page_counts"] == {"returned": total}
            assert data["next_page_num"] is None
            states = {item["state"] for item in tasks(result)}
            assert ("completed" in states) == (scope != "active")
            assert states == {"completed"} or scope != "completed"

    asyncio.run(run())


def test_filters():
    async def run():
        async with downloads() as data:
            named = await call({"name": "FINISHED"})
            failed = await call({"scope": "active", "state": "error"})
            contradictory = await call({"scope": "active", "state": "completed"})
            beta = await call({"downloader_id": data.beta.id, "ordering": "name"})
            descending = await call({"scope": "completed", "ordering": "-name"})

            assert {item["name"] for item in tasks(named)} == {
                "Finished movie",
                "Finished album",
            }
            assert [item["name"] for item in tasks(failed)] == ["Broken tracker"]
            assert contradictory["data"]["total"] == 0
            assert [item["name"] for item in tasks(beta)] == [
                "Broken tracker",
                "Finished album",
                "Unconfirmed submit",
            ]
            assert beta["data"]["downloaders"] == [{"id": data.beta.id, "name": "Beta"}]
            assert [item["name"] for item in tasks(descending)] == [
                "Finished movie",
                "Finished album",
            ]

    asyncio.run(run())


def test_subscription_tasks(network):
    async def run():
        async with application() as app:
            downloader = await Downloader.create(
                name="Alpha", config=CONFIG.format(name="Alpha"), priority=1
            )
            # attempts survive plan removal, including checks without any task
            first, second, other, empty = [
                await DownloadPlanAttempt.create(plan_id=plan_id, workflow_id=9)
                for plan_id in (71, 71, 72, 71)
            ]
            saved = []
            for attempt_id, failure, state in (
                (first.id, True, "completed"),
                (first.id, False, "completed"),
                (second.id, None, "error"),
                (second.id, True, "completed"),
                (other.id, True, "completed"),
                (None, True, "completed"),
            ):
                task = await DownloadTask.create(
                    downloader=downloader,
                    name="Lantern",
                    state=state,
                    dir="/private",
                    last_transfer_failed=failure,
                    plan_attempt_id=attempt_id,
                    magnet_link="private-source",
                    files=["private-file"],
                )
                saved.append(task.id)
            before = await DownloadTask.all().values()
            name = "list_download_tasks"
            for filters, indexes in (
                ({"plan_id": 71}, [0, 1, 2, 3]),
                ({"plan_id": 71, "transfer_failed": True}, [0, 3]),
                ({"plan_id": 71, "transfer_failed": False}, [1]),
                ({"plan_id": 71, "name": "lan", "state": "error"}, [2]),
                ({"attempt_id": first.id}, [0, 1]),
                ({"attempt_id": second.id, "plan_id": 71}, [2, 3]),
                ({"attempt_id": other.id, "plan_id": 71}, []),
                ({"attempt_id": empty.id}, []),
                ({"plan_id": 72}, [4]),
                ({"plan_id": 999}, []),
                ({"transfer_failed": True}, [0, 3, 4, 5]),
            ):
                async with measure_reads() as stats:
                    result = await call(filters)
                assert result["ok"] and 0 < stats["selects"] <= 5
                data = result["data"]
                external = (await mcp_call(app, name, filters))["structuredContent"]
                assert data["total"] == external["total"] == len(indexes)
                assert data["filters"].items() >= filters.items()
                for page in (data, external):
                    assert sorted(row["id"] for row in page["items"]) == [
                        saved[i] for i in indexes
                    ]
                    assert "private" not in str(page)
            params = {"plan_id": 71, "transfer_failed": True, "page_size": 1}
            first_page = (await call(params))["data"]
            assert first_page["next_page_num"] == 2 and first_page["total"] == 2
            params["page_num"] = first_page["next_page_num"]
            second_page = (await call(params))["data"]
            assert second_page["next_page_num"] is None
            assert {first_page["items"][0]["id"], second_page["items"][0]["id"]} == {
                saved[0],
                saved[3],
            }
            assert (await mcp_call(app, name, params))["structuredContent"]["items"][0][
                "id"
            ] == second_page["items"][0]["id"]
            assert (await call({"plan_id": 71, "scope": "active"}))["data"][
                "total"
            ] == 1
            assert (await call(params, READER))["error"]["code"] == "forbidden"
            with pytest.raises(ForbiddenException):
                await mcp_call(app, name, params, token="reader")
            assert before == await DownloadTask.all().values()
            network.assert_not_awaited()

    asyncio.run(run())


@pytest.mark.parametrize(
    ("page_num", "returned", "next_page"), [(1, 2, 2), (3, 1, None), (4, 0, None)]
)
def test_pages(page_num, returned, next_page):
    async def run():
        async with downloads():
            result = await call(
                {"scope": "active", "page_num": page_num, "page_size": 2}
            )

            assert result["data"]["total"] == 5
            assert result["data"]["page_counts"] == {"returned": returned}
            assert result["data"]["next_page_num"] == next_page

    asyncio.run(run())


def test_empty():
    async def run():
        async with downloads():
            result = await call({"name": "no such task"})

            assert result["ok"] is True
            assert result["data"]["total"] == 0
            assert result["data"]["items"] == []
            assert result["data"]["downloaders"] == []

    asyncio.run(run())


def test_skip_manifests(monkeypatch):
    async def run():
        async with downloads() as fixture:
            decoders = []
            for model, name in (
                (DownloadTask, "files"),
                (DownloadTask, "transfer_targets"),
                (DownloadTask, "creation_receipt"),
                (OfflineDownloadJob, "manifest"),
            ):
                field = model._meta.fields_map[name]
                decode = Mock(wraps=field.to_python_value)
                monkeypatch.setattr(field, "to_python_value", decode)
                decoders.append(decode)

            page = await call()
            detail = await call(
                {"task_id": fixture.tasks["Broken tracker"].id},
                name="get_download_task",
            )

            assert page["data"]["total"] == 7
            assert (
                detail["data"]["error_kind"] == OfflineDownloadErrorKind.REMOTE_FAILED
            )
            for decode in decoders:
                decode.assert_not_called()

    asyncio.run(run())


def test_stored_status():
    async def run():
        async with downloads() as fixture:
            result = await call({"page_size": 25})

            items = {item["name"]: item for item in tasks(result)}
            pulling = items["Archive pull"]
            assert (pulling["state"], pulling["percentage"]) == ("pulling", 100.0)
            unknown = items["Unconfirmed submit"]
            assert unknown["state"] == "submit_unknown"
            # unknown values stay null, never zero
            assert unknown["percentage"] is None
            detail = await call(
                {"task_id": fixture.tasks["Archive pull"].id}, name="get_download_task"
            )
            assert detail["data"]["raw_state"] == "running"
            assert detail["data"]["completed_at"] is None
            detail = await call(
                {"task_id": fixture.tasks["Ubuntu ISO"].id}, name="get_download_task"
            )
            assert detail["data"]["dl_speed"] == 2048

    asyncio.run(run())


def test_errors():
    async def run():
        async with downloads() as fixture:
            result = await call({"scope": "active", "page_size": 25})

            items = {item["name"]: item for item in tasks(result)}
            broken = items["Broken tracker"]
            assert broken["error_length"] == len(LONG_ERROR)
            assert items["Paused show"]["error_length"] == len("Paused by user")
            detail = await call(
                {"task_id": fixture.tasks["Broken tracker"].id},
                name="get_download_task",
            )
            assert detail["data"]["error_kind"] == "remote_failed"
            assert detail["data"]["error"]["data"] == LONG_ERROR

    asyncio.run(run())


def test_error_pages(network):
    async def run():
        async with downloads() as fixture:
            task = fixture.tasks["Broken tracker"]
            error = LONG_ERROR * 3 + "Final cause: destination directory is missing."
            await DownloadTask.filter(id=task.id).update(error_msg=error)
            before = await DownloadTask.get(id=task.id).values()
            restored = ""
            offset = 0

            while offset is not None:
                result = await call(
                    {"task_id": task.id, "offset": offset}, ADMIN, "get_download_task"
                )
                assert result["ok"] is True
                data = result["data"]
                assert data["id"] == task.id
                assert data["raw_state"] == "error"
                assert data["error_kind"] == "remote_failed"
                assert data["error"]["total"] == len(error)
                assert len(data["error"]["data"]) <= 2000
                restored += data["error"]["data"]
                offset = data["error"]["next_offset"]

            assert restored == error
            assert await DownloadTask.get(id=task.id).values() == before
            assert (
                not {"dir", "magnet_link", "files", "config", "capabilities"}
                & data.keys()
            )
            network.assert_not_awaited()

    asyncio.run(run())


def test_task_details():
    async def run():
        async with downloads() as fixture:
            task = fixture.tasks["Unconfirmed submit"]

            result = await call({"task_id": task.id}, name="get_download_task")
            missing = await call({"task_id": 9999}, name="get_download_task")

            assert result["data"]["state"] == "submit_unknown"
            assert result["data"]["percentage"] is None
            assert result["data"]["error"] is None
            assert missing["error"]["code"] == "not_found"

    asyncio.run(run())


def test_permissions():
    async def run():
        async with downloads():
            admin = await call({"page_size": 25})
            reader = await call({"page_size": 25}, READER)

            details = await call({"task_id": 1}, READER, "get_download_task")
            assert admin["ok"]
            assert reader["error"]["code"] == details["error"]["code"] == "forbidden"

    asyncio.run(run())


def test_read_only(network):
    async def run():
        async with downloads():
            before = await DownloadTask.all().order_by("id").values()

            result = await call({"page_size": 25})

            assert await DownloadTask.all().order_by("id").values() == before
            encoded = json.dumps(result)
            for private in ("private-downloader-password", "private-source-token"):
                assert private not in encoded
            assert (
                not {
                    "dir",
                    "magnet_link",
                    "files",
                    "config",
                    "capabilities",
                }
                & tasks(result)[0].keys()
            )
            network.assert_not_awaited()

    asyncio.run(run())


@pytest.mark.parametrize(
    "arguments",
    [
        {"scope": "running"},
        {"state": "unknown"},
        {"ordering": "magnet_link"},
        {"page_size": 26},
        {"page_num": 0},
        {"downloader_id": 0},
        {"name": "x" * 256},
        {"task_ids": [1]},
        {"plan_id": True},
        {"plan_id": 2**53},
        {"attempt_id": 0},
        {"transfer_failed": 1},
    ],
)
def test_invalid(arguments):
    result = asyncio.run(call(arguments))

    assert result["error"]["code"] == "bad_request"


def test_navigation():
    async def run():
        active = await call({"page": "active_downloads"}, name="navigate")
        completed = await call({"page": "completed_downloads"}, READER, "navigate")
        task = await call(
            {"page": "completed_downloads", "resource_id": 3}, name="navigate"
        )

        assert active["data"]["path"] == "/downloads/downloading"
        assert completed["error"]["code"] == "forbidden"
        assert task["error"]["code"] == "bad_request"

    asyncio.run(run())
