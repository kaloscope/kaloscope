"""Unit tests for the recorded reasons of failed library transfers."""

import asyncio
import errno
import os
from contextlib import suppress
from unittest.mock import AsyncMock

import pytest

from app.core.dl import syncer
from app.core.dl.openlist import puller
from app.core.dl.transfer_failures import TransferFailures
from app.core.media import organizer
from app.models.download import DownloadState, DownloadTask, TransferErrorKind
from app.models.media import MediaLib
from app.services.download import DownloadQuery, DownloadTaskService
from app.services.download_diagnostics import IngestionQuery, diagnose_ingestion
from app.utils.json import dumps
from tests.test_assistant_persistence import database
from tests.test_download_plan_authoring import fixture_plan
from tests.test_download_plan_authoring import isolate as isolate
from tests.test_mcp import application, call

pytestmark = pytest.mark.usefixtures("isolate")

needs_permissions = pytest.mark.skipif(
    not hasattr(os, "geteuid") or os.geteuid() == 0,
    reason="file permissions do not restrict this account",
)


async def finished_task(tmp_path, files=("film.mkv",), **fields):
    """Store a completed download with its files and an empty movie library.

    Args:
        tmp_path: Directory holding the download and library folders.
        files: Downloaded file names to create.
        **fields: Task fields that differ from a plain copy.

    Returns:
        The task, the download folder and the library folder.
    """
    downloads, library = tmp_path / "downloads", tmp_path / "library"
    downloads.mkdir()
    library.mkdir()
    for name in files:
        (downloads / name).write_bytes(name.encode())
    _, downloader, _ = await fixture_plan()
    lib = await MediaLib.create(
        dir=str(library), name="Films", priority=1, lib_type="movie"
    )
    task = await DownloadTask.create(
        **{
            "downloader": downloader,
            "dir": str(downloads),
            "name": "Film",
            "files": list(files),
            "state": DownloadState.COMPLETED,
            "transfer_lib_id": lib.id,
            "transfer_method": "copy",
            "transfer_pending": True,
            **fields,
        }
    )
    return task, downloads, library


async def stored_reasons(task):
    """Read the reasons saved for a failed transfer.

    Args:
        task: Task whose transfer failed.

    Returns:
        The stored reasons without repeating the failure flag.
    """
    await task.refresh_from_db()
    assert task.last_transfer_failed is True
    return task.transfer_error["reasons"]


@pytest.mark.parametrize("method", ["copy", "move", "hardlink", "symlink"])
def test_missing_download(tmp_path, method):
    async def run():
        async with database():
            task, downloads, library = await finished_task(
                tmp_path, transfer_method=method
            )
            (downloads / "film.mkv").unlink()

            assert not await syncer.transfer_files(task, task.files)
            assert await stored_reasons(task) == [
                {
                    "code": "source_missing",
                    "detail": None,
                    "file_count": 1,
                    "files": ["film.mkv"],
                }
            ]

            # a folder that this service cannot see needs a different fix
            downloads.rmdir()
            assert not await syncer.transfer_files(task, task.files)
            (reason,) = await stored_reasons(task)
            assert reason["code"] == "source_missing"
            assert reason["detail"] == TransferFailures.FOLDER_MISSING

            downloads.mkdir()
            (downloads / "film.mkv").write_bytes(b"film")
            assert await syncer.transfer_files(task, task.files)
            await task.refresh_from_db()
            assert task.last_transfer_failed is False
            assert task.transfer_error is None
            assert (library / "film.mkv").read_bytes() == b"film"

    asyncio.run(run())


@pytest.mark.parametrize("method", ["copy", "move", "hardlink", "symlink"])
def test_occupied_destination(tmp_path, method):
    async def run():
        async with database():
            task, downloads, library = await finished_task(
                tmp_path, transfer_method=method
            )
            (library / "film.mkv").write_bytes(b"other")

            assert not await syncer.transfer_files(task, task.files)

            (reason,) = await stored_reasons(task)
            assert reason["code"] == "destination_exists"
            assert (library / "film.mkv").read_bytes() == b"other"
            assert (downloads / "film.mkv").exists()

    asyncio.run(run())


def test_removed_link_source(tmp_path):
    async def run():
        async with database():
            task, downloads, library = await finished_task(
                tmp_path, transfer_method="symlink"
            )
            assert await syncer.transfer_files(task, task.files)
            (downloads / "film.mkv").unlink()

            assert not await syncer.transfer_files(task, task.files)

            assert (library / "film.mkv").is_symlink()
            assert (await stored_reasons(task))[0]["code"] == "source_missing"

    asyncio.run(run())


@pytest.mark.parametrize(
    ("rule", "code", "detail"),
    [
        (("(", "x"), "invalid_rename_rule", "unterminated subpattern"),
        ((".+", "same.mkv"), "duplicate_names", None),
        (("^", "../outside/"), "invalid_destination", "Unsafe destination"),
    ],
)
def test_rename_rules(tmp_path, rule, code, detail):
    async def run():
        async with database():
            task, *_ = await finished_task(
                tmp_path,
                files=("one.mkv", "two.mkv"),
                sub_pattern=rule[0],
                sub_repl=rule[1],
            )

            assert not await syncer.transfer_files(task, task.files)

            (reason,) = await stored_reasons(task)
            assert reason["code"] == code
            assert reason["file_count"] == 2
            assert reason["files"] == ["one.mkv", "two.mkv"]
            assert detail in reason["detail"] if detail else reason["detail"] is None

    asyncio.run(run())


@needs_permissions
@pytest.mark.parametrize("side", ["download", "library"])
@pytest.mark.parametrize("method", ["copy", "move"])
def test_refused_access(tmp_path, side, method):
    async def run():
        async with database():
            task, downloads, library = await finished_task(
                tmp_path, transfer_method=method
            )
            folder = downloads if side == "download" else library
            folder.chmod(0o000 if side == "download" else 0o500)
            try:
                # Python versions differ in whether a hidden file raises or is missing
                with suppress(PermissionError, puller.PullError):
                    assert not await syncer.transfer_files(task, task.files)
            finally:
                folder.chmod(0o700)

            (reason,) = await stored_reasons(task)
            assert reason["code"] == "permission_denied"
            assert reason["detail"] == f"EACCES in the {side} folder"

    asyncio.run(run())


@pytest.mark.parametrize(
    ("number", "code"),
    [
        (errno.ENOSPC, "no_space"),
        (errno.EDQUOT, "no_space"),
        (errno.EROFS, "read_only"),
        (errno.ENAMETOOLONG, "name_too_long"),
        (errno.EIO, "io_error"),
    ],
)
def test_copy_errors(tmp_path, monkeypatch, number, code):
    async def run():
        async with database():
            task, downloads, _ = await finished_task(
                tmp_path, files=("one.mkv", "two.mkv")
            )
            error = OSError(number, "private", str(tmp_path / "library" / "one.part"))
            copy = puller.shutil.copy2

            def fail(source, target):
                if source.name == "two.mkv":
                    raise error
                return copy(source, target)

            monkeypatch.setattr(puller.shutil, "copy2", fail)
            with pytest.raises(OSError):
                await syncer.transfer_files(task, task.files)

            # the first file is in the library, so only the second one is blamed
            assert await stored_reasons(task) == [
                {
                    "code": code,
                    "detail": f"{errno.errorcode[number]} in the library folder",
                    "file_count": 1,
                    "files": ["two.mkv"],
                }
            ]
            assert set(task.transfer_targets) == {"one.mkv"}

    asyncio.run(run())


@pytest.mark.parametrize("method", ["hardlink", "symlink"])
@pytest.mark.parametrize(
    ("number", "code"),
    [
        (errno.EPERM, "link_refused"),
        (errno.EOPNOTSUPP, "link_refused"),
        (errno.EACCES, "permission_denied"),
    ],
)
def test_refused_links(tmp_path, monkeypatch, method, number, code):
    def refuse(source, target):
        raise OSError(number, "private", str(source), None, str(target))

    async def run():
        async with database():
            task, *_ = await finished_task(tmp_path, transfer_method=method)
            name = "link" if method == "hardlink" else "symlink"
            monkeypatch.setattr(syncer.os, name, refuse)
            with pytest.raises(OSError):
                await syncer.transfer_files(task, task.files)

            (reason,) = await stored_reasons(task)
            assert reason["code"] == code
            assert reason["detail"] == errno.errorcode[number]

    asyncio.run(run())


@pytest.mark.parametrize(
    ("error", "code", "detail"),
    [
        (organizer.OrganizePendingError("/private/a.mkv"), "organize_pending", None),
        (RuntimeError("/private/a.mkv"), "internal_error", "RuntimeError"),
    ],
)
def test_blocked_library(tmp_path, monkeypatch, error, code, detail):
    monkeypatch.setattr(organizer, "recover_organizing", AsyncMock(side_effect=error))

    async def run():
        async with database():
            task, *_ = await finished_task(tmp_path)
            with pytest.raises(type(error)):
                await syncer.transfer_files(task, task.files)

            assert await stored_reasons(task) == [
                {"code": code, "detail": detail, "file_count": 0, "files": []}
            ]

    asyncio.run(run())


@pytest.mark.parametrize(
    ("download", "library", "path", "side"),
    [
        ("/data", "/data/media", "/data/media/a.mkv", "library"),
        ("/data", "/data/media", "/data/a.mkv", "download"),
        ("/data/new", "/data", "/data/new/a.mkv", "download"),
        ("/data", "/data", "/data/a.mkv", None),
        ("/data", "/media", "/other/a.mkv", None),
    ],
)
def test_nested_folders(download, library, path, side):
    failures = TransferFailures(DownloadTask(dir=download), MediaLib(dir=library))

    failures.add_exception(OSError(errno.EACCES, "private", path))

    (reason,) = failures.dump()["reasons"]
    assert reason["detail"] == (f"EACCES in the {side} folder" if side else "EACCES")


def test_bounded_reasons():
    failures = TransferFailures(DownloadTask(dir="/new"), MediaLib(dir="/media"))
    assert failures.dump() is None
    for index in range(12):
        for name in range(5):
            failures.add(
                TransferErrorKind.INVALID_DESTINATION,
                f"Reason {index}",
                file=f"folder/{name}{'x' * 300}",
            )

    stored = failures.dump()

    assert len(stored["reasons"]) == 10 and stored["omitted_reasons"] == 2
    assert stored["reasons"][0]["file_count"] == 5
    assert len(stored["reasons"][0]["files"]) == 3
    assert all(len(name) == 256 for name in stored["reasons"][0]["files"])


def test_diagnosis(tmp_path):
    async def run():
        async with application() as app:
            task, downloads, _ = await finished_task(tmp_path)
            arguments = {"query": {"task_id": task.id}}
            tool = "diagnose_download_ingestion"
            await DownloadTask.filter(id=task.id).update(last_transfer_failed=True)
            legacy = (await call(app, tool, arguments))["structuredContent"]
            (downloads / "film.mkv").unlink()
            assert not await syncer.transfer_files(task, task.files)
            failed = (await call(app, tool, arguments))["structuredContent"]
            (downloads / "film.mkv").write_bytes(b"film")
            assert await syncer.transfer_files(task, task.files)
            done = (await call(app, tool, arguments))["structuredContent"]

            # failures recorded before the upgrade cannot be explained
            assert "transfer_failure_reason" in legacy["missing_evidence"]
            assert "transfer_error" not in legacy
            assert failed["stage"] == "transfer_failed" and failed["transfer_pending"]
            assert "transfer_failure_reason" not in failed["missing_evidence"]
            (reason,) = failed["transfer_error"]["reasons"]
            assert reason["code"] == "source_missing"
            assert str(tmp_path).encode() not in dumps(failed)
            assert "transfer_error" not in done and not done["transfer_failed"]

    asyncio.run(run())


def test_web_response(tmp_path):
    async def run():
        async with database() as (owner, _):
            task, downloads, _ = await finished_task(tmp_path)
            (downloads / "film.mkv").unlink()
            assert not await syncer.transfer_files(task, task.files)

            page = await DownloadTaskService.list_tasks(DownloadQuery(), owner)
            facts = await diagnose_ingestion(IngestionQuery(task_id=task.id), owner)

            assert "transfer_error" not in page["items"][0]
            assert facts["transfer_error"]["omitted_reasons"] == 0
            assert facts["transfer_error"]["retried_automatically"] is True

    asyncio.run(run())
