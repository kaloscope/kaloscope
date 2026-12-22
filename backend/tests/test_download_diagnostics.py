"""Tests for persisted subscription, transfer and library-index diagnostics."""

import asyncio
from contextlib import suppress
from datetime import UTC, datetime
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock

import pytest
from pydantic import ValidationError

from app.core.ai import tools
from app.core.config import KaloscopeConfig
from app.core.dl import syncer
from app.core.dl.driver import DownloadState
from app.core.exceptions import ForbiddenException, NotFoundException
from app.core.media import events as media_events
from app.core.media.common import ContentError
from app.core.media.watcher import consume_event
from app.models.download import (
    DownloadPlan,
    DownloadPlanAttempt,
    DownloadTask,
    OfflineDownloadJob,
)
from app.models.media import MediaEvent, MediaItem, MediaLib
from app.services import media as media_service
from app.services.download import DownloadPlanService
from app.services.download_diagnostics import IngestionQuery, diagnose_ingestion
from app.services.media import MediaItemService
from app.utils.json import dumps
from tests.test_assistant_persistence import database
from tests.test_core_media_events import moment as moment
from tests.test_download_plan_authoring import fixture_plan
from tests.test_download_plan_authoring import isolate as isolate
from tests.test_mcp import application, call
from tests.test_services_download import DraftDriver

pytestmark = pytest.mark.usefixtures("isolate")


@pytest.mark.parametrize(
    "query",
    [
        {"task_id": True},
        {"attempt_id": "1"},
        {"plan_id": 1.0},
        {"task_id": 2**53},
        {"attempt_id": 2**53},
        {"plan_id": 2**53},
        {"task_id": 1, "page": True},
        {"task_id": 1, "page": 2**53},
        {"plan_id": 1, "task_id": 1},
    ],
)
def test_invalid_target(query):
    with pytest.raises(ValidationError):
        IngestionQuery.model_validate_json(dumps(query))


def test_trace(monkeypatch):
    async def run():
        async with database() as (owner, other):
            graph, downloader, creation = await fixture_plan(batch_limit=1)
            made = await DownloadPlanService.create_once(creation, owner)
            plan = await DownloadPlan.get(id=made["plan_id"])
            query = IngestionQuery(plan_id=plan.id)
            assert (await diagnose_ingestion(query, owner))[
                "stage"
            ] == "first_check_queued"
            engine = SimpleNamespace(
                execute=AsyncMock(
                    side_effect=[{"items": []}, {"items": [{"link": "a" * 40}]}]
                )
            )
            monkeypatch.setattr(
                syncer.Sanic,
                "get_app",
                lambda: SimpleNamespace(ctx=SimpleNamespace(flow_engine=engine)),
            )

            await syncer.execute_download_plan(plan, DraftDriver())
            await syncer.execute_download_plan(plan, DraftDriver())
            attempts = (await diagnose_ingestion(query, owner))["attempts"]
            assert [a["stage"] for a in attempts] == [
                "tasks_submitted",
                "no_search_results",
            ]
            attempt = await diagnose_ingestion(
                IngestionQuery(attempt_id=attempts[0]["id"]), owner
            )
            assert attempt["results_seen"] == attempt["linked_task_count"] == 1
            task = await DownloadTask.get(id=attempt["tasks"][0]["id"])
            task_query = IngestionQuery(task_id=task.id)
            initial = await diagnose_ingestion(task_query, owner)
            assert initial["plan_id"] == plan.id
            assert initial["attempt_id"] == attempts[0]["id"]
            assert initial["stage"] == "download_in_progress"

            first = await MediaLib.create(
                dir="/synthetic/shows", name="Shows", priority=1, lib_type="movie"
            )
            second = await MediaLib.create(
                dir="/synthetic/other", name="Other", priority=2, lib_type="movie"
            )
            paths = [f"/synthetic/shows/{i}.mkv" for i in range(26)]
            await DownloadTask.filter(id=task.id).update(
                state=DownloadState.COMPLETED,
                transfer_method="copy",
                transfer_lib_id=first.id,
                transfer_targets={str(i): path for i, path in enumerate(paths)},
            )
            visible = await MediaItem.create(
                lib=first, dir=first.dir, path=paths[0], name="Known"
            )
            hidden = await MediaItem.create(
                lib=first, dir=first.dir, path=paths[1], name="Hidden", visible=False
            )
            foreign = await MediaItem.create(
                lib=second, dir=second.dir, path=paths[2], name="Other"
            )
            for index, parent in enumerate((visible, hidden, foreign), start=4):
                await MediaItem.create(
                    lib=first,
                    parent=parent,
                    dir=first.dir,
                    path=paths[index],
                    name=str(index),
                )
            await MediaEvent.create(lib=first, src_path=paths[3], event_type="created")
            facts = await diagnose_ingestion(task_query, owner)
            assert facts["stage"] == "transfer_recorded" and facts["next_page"] == 2
            assert len(facts["targets"]) == 25
            assert [dest["state"] for dest in facts["targets"][:7]] == [
                "indexed",
                "hidden",
                "no_index_record",
                "event_pending",
                "indexed",
                "hidden",
                "hidden",
            ]
            assert facts["targets"][3]["pending_events"] == ["created"]
            assert b"/synthetic/" not in dumps(facts) and b"magnet:" not in dumps(facts)
            assert (
                await diagnose_ingestion(IngestionQuery(task_id=task.id, page=2), owner)
            )["targets"][0]["filename"] == "25.mkv"
            await DownloadTask.filter(id=task.id).update(last_transfer_failed=True)
            assert (await diagnose_ingestion(task_query, owner))[
                "stage"
            ] == "transfer_failed"
            await plan.delete()
            assert (await diagnose_ingestion(query, owner))["stage"] == "plan_removed"

            legacy = await DownloadTask.create(
                dir="/synthetic", downloader=downloader, name="Known", state="completed"
            )
            facts = await diagnose_ingestion(IngestionQuery(task_id=legacy.id), owner)
            assert facts["attempt_id"] is None and "plan_id" not in facts
            other.role = "user"
            with pytest.raises(ForbiddenException):
                await diagnose_ingestion(task_query, other)
            with pytest.raises(NotFoundException):
                await diagnose_ingestion(IngestionQuery(plan_id=999), owner)
            assert "diagnose_download_ingestion" not in tools.available_tools(other)

    asyncio.run(run())


async def reading_transfer(paths):
    """Record a finished transfer into a novel library without scanning it.

    Args:
        paths: Transferred files, each inside its own work directory.

    Returns:
        The library and the query selecting the finished download.
    """
    _, downloader, _ = await fixture_plan()
    lib = await MediaLib.create(
        dir=str(paths[0].parents[1]), name="Novels", lib_type="novel", priority=1
    )
    task = await DownloadTask.create(
        dir="/synthetic",
        name="Novels",
        downloader=downloader,
        state="completed",
        transfer_method="copy",
        transfer_lib=lib,
        transfer_targets={path.name: str(path) for path in paths},
    )
    return lib, IngestionQuery(task_id=task.id)


@pytest.fixture
def library(monkeypatch, tmp_path):
    """Isolate library locks and notifications.

    Args:
        monkeypatch: Fixture restoring replaced functions after the test.
        tmp_path: Temporary filesystem root.

    Returns:
        Directory for a temporary novel library.
    """
    monkeypatch.setattr(KaloscopeConfig, "get_workspace", lambda _name: str(tmp_path))
    monkeypatch.setattr(media_events, "notify_media_events", Mock())
    return tmp_path / "Library"


def test_reading_scan(library, moment):
    paths = [library / "Work" / name for name in ("A.txt", "B.txt")]
    paths[0].parent.mkdir(parents=True)
    for path in paths:
        path.write_bytes(b"Body")

    async def run():
        async with database() as (owner, _):
            lib, query = await reading_transfer(paths)
            for path in paths:
                await MediaEvent.create(
                    lib=lib, src_path=str(path), event_type="created"
                )

            async def outcomes():
                facts = await diagnose_ingestion(query, owner)
                assert str(library).encode() not in dumps(facts)
                return [
                    (item["state"], item["pending_events"], item["failed_events"])
                    for item in facts["targets"]
                ]

            # file events merge into one scan stored under the work directory
            (scan,) = await media_events.coalesce_reading_events(lib.id)
            assert scan.src_path == str(paths[0].parent)
            states = []
            while scan.payload["state"] != "failed" and len(states) < 20:
                states.append(scan.payload["state"])
                assert await outcomes() == [("event_pending", ["reconcile"], [])] * 2
                moment[0] = max(moment[0] + 2, scan.payload.get("not_before") or 0)
                with suppress(ContentError):
                    if await media_events.prepare_reading_event(scan.id):
                        await consume_event(
                            await MediaEvent.get(id=scan.id).select_related("lib")
                        )
                await scan.refresh_from_db()

            # automatic retries count as waiting until they run out
            assert scan.payload["state"] == "failed" and "deferred" in states
            failure = {"event_type": "reconcile", "error_code": "ambiguous_layout"}
            assert await outcomes() == [("event_failed", [], [failure])] * 2

    asyncio.run(run())


def test_failed_index(library):
    ready, broken = (library / "Work" / name for name in ("1.epub", "2.epub"))
    other = library / "Work 2" / "3.epub"

    async def run():
        async with database() as (owner, _):
            lib, query = await reading_transfer([ready, broken, other])
            item = await MediaItem.create(
                lib=lib, dir=lib.dir, path=str(ready), name="1", index_state="ready"
            )
            await MediaItem.create(
                lib=lib,
                dir=lib.dir,
                path=str(broken),
                name="2",
                index_state="error",
                index_error="invalid_epub",
            )
            await MediaEvent.create(
                lib=lib,
                src_path=str(ready.parent),
                event_type="reconcile",
                payload={
                    "targets": [str(ready.parent)],
                    "state": "failed",
                    "error_code": "invalid_epub",
                },
            )
            scrape = await MediaEvent.create(
                lib=lib,
                src_path=str(ready),
                event_type="ingest",
                payload={"bootparams": [{"item_id": item.id}]},
            )

            queued = (await diagnose_ingestion(query, owner))["targets"]
            await MediaItemService.finish_ingest(scrape.id, RuntimeError("private"))
            stopped = (await diagnose_ingestion(query, owner))["targets"]

            assert queued[0]["pending_events"] == ["ingest"]
            assert not queued[0]["failed_events"]
            assert not stopped[0]["pending_events"]
            assert [target["state"] for target in stopped] == [
                "indexed",
                "indexed",
                "no_index_record",
            ]
            # the scan stopped on the second file, so the first one is not blamed
            assert [target["failed_events"] for target in stopped] == [
                [{"event_type": "ingest", "error_code": "workflow_failed"}],
                [{"event_type": "reconcile", "error_code": "invalid_epub"}],
                [],
            ]
            assert [target["reading_index_error"] for target in stopped] == [
                None,
                "invalid_epub",
                None,
            ]

    asyncio.run(run())


def test_organize_retry(library, monkeypatch):
    path = library / "Work" / "1.epub"
    organize = AsyncMock(side_effect=[OSError("private"), None])

    async def run():
        async with database() as (owner, _):
            lib, query = await reading_transfer([path])
            item = await MediaItem.create(
                lib=lib, dir=lib.dir, path=str(path), name="1", index_state="ready"
            )
            task = await MediaEvent.create(
                lib=lib,
                src_path=str(path),
                event_type="ingest",
                payload={"bootparams": [], "organize_ids": [item.id]},
            )
            monkeypatch.setattr(media_service, "organize_items", organize)
            with pytest.raises(OSError):
                await MediaItemService.consume_ingest(task.id)
            await task.refresh_from_db()
            assert task.payload["error_code"]

            # the consumer tries again, so the stored error is not final
            (target,) = (await diagnose_ingestion(query, owner))["targets"]
            assert target["pending_events"] == ["ingest"]
            assert not target["failed_events"]
            assert await MediaItemService.consume_ingest(task.id)
            assert not await MediaEvent.all().exists()

    asyncio.run(run())


def test_completion_queue():
    async def run():
        async with database() as (owner, _):
            _, downloader, _ = await fixture_plan()
            lib = await MediaLib.create(
                dir="/synthetic/library", name="Library", lib_type="movie", priority=1
            )
            task = await DownloadTask.create(
                dir="/synthetic",
                name="Media",
                downloader=downloader,
                state="completed",
                transfer_lib=lib,
            )
            query = IngestionQuery(task_id=task.id)
            facts = await diagnose_ingestion(query, owner)
            assert facts["stage"] == "no_transfer_configured"
            assert "transfer_destinations" not in facts["missing_evidence"]
            await DownloadTask.filter(id=task.id).update(transfer_method="hardlink")
            await OfflineDownloadJob.create(
                download_id=task.id,
                job_uuid="a" * 32,
                source_fingerprint="b" * 64,
                remote_dir="/off",
                completion_due_at=datetime.now(UTC),
            )
            facts = await diagnose_ingestion(query, owner)
            assert facts["transfer_pending"] and facts["stage"] == "transfer_pending"

    asyncio.run(run())


def test_offline(monkeypatch):
    async def run():
        async with database() as (owner, _):
            _, _, creation = await fixture_plan()
            made = await DownloadPlanService.create_once(creation, owner)
            driver = SimpleNamespace(
                supports_version=True,
                version=AsyncMock(side_effect=RuntimeError("offline")),
                close=AsyncMock(),
            )
            monkeypatch.setattr(syncer, "load_driver", lambda _: driver)
            await syncer.check_download_plans(first_only=True)
            attempt = await DownloadPlanAttempt.get(plan_id=made["plan_id"])
            facts = await diagnose_ingestion(
                IngestionQuery(attempt_id=attempt.id), owner
            )
            assert facts["stage"] == "driver_offline" and not facts["tasks"]

    asyncio.run(run())


def test_diagnostic_scope():
    async def run():
        async with application() as app:
            graph, _, _ = await fixture_plan()
            attempt = await DownloadPlanAttempt.create(
                id=1, plan_id=15, workflow_id=graph.id, status="unconfirmed"
            )
            name = "diagnose_download_ingestion"
            query = {"query": {"attempt_id": attempt.id}}
            with pytest.raises(ForbiddenException):
                await call(app, name, query, token="reader")
            admin = await call(app, name, query, token="admin")
            assert admin["structuredContent"]["stage"] == "unconfirmed"
            assert admin["structuredContent"]["linked_task_count"] == 0

            invalid = {"attempt_id": True}
            answer = await tools.execute_tool(
                name,
                dumps(invalid).decode(),
                app.shared_ctx.sessions["admin"],
                conversation_id=1,
                call_id="diagnosis",
            )
            remote = await call(app, name, {"query": invalid})
            assert not answer["ok"] and answer["error"]["code"] == "bad_request"
            assert remote.get("isError") and "structuredContent" not in remote

    asyncio.run(run())
