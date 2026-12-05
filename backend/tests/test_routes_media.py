"""Unit tests for media routes."""

import asyncio
import inspect
import os
from pathlib import Path
from types import SimpleNamespace
from typing import Any, cast
from unittest.mock import AsyncMock

import pytest
from lxml import etree

from app.core.config import KaloscopeConfig
from app.core.constants import SESSION_ID
from app.core.exceptions import BadRequestException, ErrorCode
from app.core.media import organizer, shelver
from app.core.media.common import ContentError
from app.core.media.coordination import library_lock
from app.core.media.watcher import LibAction, LibWatcher
from app.core.transcode import hls, output_dir
from app.models.media import LibType, MediaEvent, MediaItem, MediaLib, MediaMetadata
from app.models.user import PermType, User, UserPermission
from app.routes import media as media_routes
from tests.helpers import memory_db
from tests.test_services_media_reading import _client, _user


@pytest.fixture(autouse=True)
def workspace(monkeypatch, tmp_path_factory):
    directory = tmp_path_factory.mktemp("workspace-temp")
    monkeypatch.setattr(KaloscopeConfig, "get_workspace", lambda _name: str(directory))


@pytest.mark.parametrize("lib_type", list(LibType))
@pytest.mark.parametrize("access", ["admin", "granted", "denied"])
def test_list_permissions(tmp_path, lib_type, access):
    async def run():
        async with memory_db():
            lib = await MediaLib.create(
                name="Library", dir=str(tmp_path), lib_type=lib_type, priority=1
            )
            parent = await MediaItem.create(
                lib=lib, path=str(tmp_path / "Work"), dir=str(tmp_path), name="Work"
            )
            child = await MediaItem.create(
                lib=lib,
                parent=parent,
                path=str(tmp_path / "Work" / "Chapter"),
                dir=parent.path,
                name="Chapter",
            )
            user = _user() if access == "admin" else _user([])
            await User.create(
                id=user.id, username=user.username, password="unused", role=user.role
            )
            if access == "granted":
                await UserPermission.create(
                    user_id=user.id, rel_type=PermType.MEDIA_LIB, rel_id=lib.id
                )
            async with _client(user) as client:
                for params, item in (
                    ({}, parent),
                    ({"lib_id": lib.id}, parent),
                    ({"keyword": "Work"}, parent),
                    ({"path": parent.path}, parent),
                    ({"path": child.path}, child),
                ):
                    response = await client.get("/_api/media/list", params=params)
                    assert response.status_code == 200, response.text
                    ids = [item["id"] for item in response.json()["data"]["items"]]
                    assert ids == ([] if access == "denied" else [item.id])
                await MediaItem.filter(id=parent.id).update(visible=False)
                for params in ({}, {"path": parent.path}, {"path": child.path}):
                    response = await client.get("/_api/media/list", params=params)
                    assert response.status_code == 200, response.text
                    assert response.json()["data"]["items"] == []
                client.cookies.clear()
                response = await client.get(
                    "/_api/media/list", headers={"Authorization": ""}
                )
                assert response.status_code == 401

    asyncio.run(run())


@pytest.mark.parametrize("admin", [False, True])
def test_foreign_parent(tmp_path, admin):
    async def run():
        async with memory_db():
            lib = await MediaLib.create(
                name="Library",
                dir=str(tmp_path / "library"),
                lib_type=LibType.TV_SHOW,
                priority=1,
            )
            other_lib = await MediaLib.create(
                name="Other",
                dir=str(tmp_path / "other"),
                lib_type=LibType.TV_SHOW,
                priority=2,
            )
            parent = await MediaItem.create(
                lib=other_lib,
                path=str(tmp_path / "other" / "Series"),
                dir=other_lib.dir,
                name="Series",
            )
            child = await MediaItem.create(
                lib=lib,
                parent=parent,
                path=str(tmp_path / "library" / "Episode.mp4"),
                dir=lib.dir,
                name="Episode",
            )
            user = _user() if admin else _user([])
            await User.create(
                id=user.id, username=user.username, password="unused", role=user.role
            )
            await UserPermission.create(
                user_id=user.id, rel_type=PermType.MEDIA_LIB, rel_id=lib.id
            )

            async with _client(user) as client:
                details = await client.get(f"/_api/media/{child.id}")
                assert details.status_code == 404
                assert details.json()["message"] == ErrorCode.NOT_FOUND

                listed = await client.get(
                    "/_api/media/list", params={"path": child.path, "page_size": 1}
                )
                assert listed.status_code == 200
                assert listed.json()["data"]["total"] == 0
                assert listed.json()["data"]["items"] == []

    asyncio.run(run())


@pytest.mark.parametrize("admin", [False, True])
def test_library_management_permissions(tmp_path, admin):
    async def run():
        async with memory_db():
            lib = await MediaLib.create(
                name="Library", dir=str(tmp_path), lib_type=LibType.NOVEL, priority=1
            )
            scan = AsyncMock()
            async with _client(_user() if admin else _user([])) as client:
                app = cast(Any, client._transport).app
                app.ctx.lib_watcher = SimpleNamespace(scan_directory=scan)
                response = await client.get(f"/_api/media/lib/{lib.id}/scan")
                assert response.status_code == (204 if admin else 403), response.text
                assert scan.await_count == int(admin)
                response = await client.post(
                    "/_api/media/lib/sort", json={"ids": [lib.id]}
                )
                assert response.status_code == (204 if admin else 403), response.text

    asyncio.run(run())


@pytest.mark.parametrize("lib_type", list(LibType))
def test_scan_library(tmp_path, lib_type):
    async def run():
        async with memory_db(), _client(_user()) as client:
            lib = await MediaLib.create(
                name="Library", dir=str(tmp_path), lib_type=lib_type, priority=1
            )
            scan = AsyncMock()
            cast(Any, client._transport).app.ctx.lib_watcher = SimpleNamespace(
                scan_directory=scan
            )
            response = await client.get(f"/_api/media/lib/{lib.id}/scan")
            assert response.status_code == 204, response.text
            scan.assert_awaited_once_with(lib, validate_request=True)
            scan.side_effect = ContentError("media_source_unavailable")
            response = await client.get(f"/_api/media/lib/{lib.id}/scan")
            assert response.status_code == 503
            assert response.json()["message"] == "media_source_unavailable"

    asyncio.run(run())


def test_repeat_scan(tmp_path):
    async def run():
        async with memory_db(), _client(_user()) as client:
            lib = await MediaLib.create(
                name="Library", dir=str(tmp_path), lib_type=LibType.MOVIE, priority=1
            )
            app = cast(Any, client._transport).app
            app.shared_ctx.lib_scanning_paths = []
            app.shared_ctx.lib_watcher_actions = {}
            app.ctx.lib_watcher = LibWatcher(app)
            path = f"/_api/media/lib/{lib.id}/scan"

            first = await client.get(path)
            repeated = await client.get(path)

            assert first.status_code == 204
            assert repeated.status_code == 409
            assert repeated.json()["message"] == "scan_in_progress"
            assert app.ctx.lib_watcher.is_scanning(lib.dir)
            assert app.shared_ctx.lib_watcher_actions == {lib.dir: LibAction.SCAN}

    asyncio.run(run())


@pytest.mark.parametrize("admin", [False, True])
def test_library_scan_status(tmp_path, admin):
    async def run():
        async with memory_db():
            lib = await MediaLib.create(
                name="Library", dir=str(tmp_path), lib_type=LibType.NOVEL, priority=1
            )
            user = _user() if admin else _user([])
            await User.create(
                id=user.id, username=user.username, password="unused", role=user.role
            )
            await UserPermission.create(
                user_id=user.id, rel_type=PermType.MEDIA_LIB, rel_id=lib.id
            )
            task = await MediaEvent.create(
                lib=lib,
                src_path=str(tmp_path / "Book.txt"),
                event_type="reconcile",
                payload={"state": "deferred", "error_code": "unsupported_layout"},
            )
            async with _client(user) as client:
                cast(Any, client._transport).app.ctx.lib_watcher = SimpleNamespace(
                    is_scanning=lambda _: False
                )
                response = await client.get("/_api/media/lib/list")
                assert response.status_code == 200, response.text
                data = response.json()["data"][0]
                assert data["scanning"] is True
                assert "issues" not in data
                task.payload = {"state": "failed", "error_code": "unsupported_layout"}
                await task.save()
                data = (await client.get("/_api/media/lib/list")).json()["data"][0]
                assert data["scanning"] is False
                assert "issues" not in data
                await task.delete()
                data = (await client.get("/_api/media/lib/list")).json()["data"][0]
                assert data["scanning"] is False

    asyncio.run(run())


@pytest.mark.parametrize(
    ("range_header", "expected"),
    [
        ("bytes=0-999999", slice(None)),
        ("bytes=4-999999", slice(4, None)),
        ("bytes=4-6", slice(4, 7)),
        ("bytes=0-80000", slice(0, 80001)),
        ("bytes=80001-160001", slice(80001, 160002)),
        ("bytes=160002-", slice(160002, None)),
        ("bytes=-5000", slice(-5000, None)),
    ],
)
def test_video_stream_range(tmp_path, range_header, expected):
    async def run():
        async with memory_db(), _client(_user()) as client:
            path = tmp_path / "video.mp4"
            data = bytes(range(251)) * 1024
            path.write_bytes(data)
            lib = await MediaLib.create(
                name="Video", dir=str(tmp_path), lib_type=LibType.MOVIE, priority=1
            )
            await MediaItem.create(
                lib=lib, path=str(path), dir=str(tmp_path), name=path.stem
            )
            response = await client.get(
                "/_api/media/stream",
                params={"path": str(path)},
                headers={"Range": range_header},
            )

            start, stop, _ = expected.indices(len(data))
            assert response.status_code == 206
            assert response.content == data[expected]
            assert response.headers["Content-Range"] == (
                f"bytes {start}-{stop - 1}/{len(data)}"
            )
            assert int(response.headers["Content-Length"]) == stop - start
            assert response.headers["Accept-Ranges"] == "bytes"
            assert response.headers["Content-Type"] == "video/mp4"

    asyncio.run(run())


@pytest.fixture
def hls_encoder(monkeypatch):
    encoded = []

    async def encode(path, source, options):
        directory = output_dir(source, options.profile)
        playlist = directory / "index.m3u8"
        if not playlist.exists():
            encoded.append(source)
            directory.mkdir(parents=True, exist_ok=True)
            (directory / "segment_000000.ts").write_bytes(Path(path).read_bytes())
            playlist.write_text(
                "#EXTM3U\n#EXTINF:6,\nsegment_000000.ts\n#EXT-X-ENDLIST\n"
            )
        return source, options.profile

    monkeypatch.setattr(media_routes, "ensure_transcode", encode)
    return encoded


async def _hls_video(tmp_path, name, priority, digest):
    directory = tmp_path / name
    directory.mkdir()
    lib = await MediaLib.create(
        name=name, dir=str(directory), lib_type=LibType.MOVIE, priority=priority
    )
    path = directory / "video.mp4"
    path.write_bytes(name.encode())
    return await MediaItem.create(
        lib=lib, path=str(path), dir=lib.dir, name=name, hash=digest
    )


async def _playlist_url(client, item):
    response = await client.get(
        "/_api/media/stream", params={"path": item.path, "transcode": "true"}
    )
    assert response.is_redirect, response.text
    return response.url.join(response.headers["location"])


@pytest.mark.parametrize("digest", [None, "a" * 32])
def test_hls_permissions(tmp_path, hls_encoder, digest):
    async def run():
        async with memory_db():
            item = await _hls_video(tmp_path, "Movie", 1, digest)
            user = _user([])
            await User.create(
                id=user.id, username=user.username, password="unused", role=user.role
            )
            grant = await UserPermission.create(
                user_id=user.id, rel_type=PermType.MEDIA_LIB, rel_id=item.lib_id
            )
            async with _client(user) as client:
                playlist = await _playlist_url(client, item)

            async with _client(user) as client:
                client.headers.pop("Authorization")
                client.cookies.set(SESSION_ID, "test-token")
                response = await client.get(playlist)
                assert response.status_code == 200, response.text
                assert "no-store" in response.headers["Cache-Control"]
                segment = playlist.join(
                    next(
                        line
                        for line in response.text.splitlines()
                        if line.endswith(".ts")
                    )
                )
                assert (await client.get(segment)).content == b"Movie"

                await grant.delete()
                for resource in (playlist, segment):
                    assert (await client.get(resource)).status_code == 403
                client.cookies.clear()
                for resource in (playlist, segment):
                    assert (await client.get(resource)).status_code == 401

            async with _client(_user()) as client:
                assert (await client.get(playlist)).status_code == 200
                assert (await client.get(segment)).content == b"Movie"
                await MediaItem.filter(id=item.id).update(hash="c" * 32)
                assert (await client.get(segment)).status_code == 404
                await MediaItem.filter(id=item.id).update(hash=digest)
                await item.delete()
                for resource in (playlist, segment):
                    assert (await client.get(resource)).status_code == 404

    asyncio.run(run())


@pytest.mark.parametrize("change", ["tail", "coarse_timestamps", "append", "replace"])
def test_hls_source_changes(tmp_path, hls_encoder, change, monkeypatch):
    async def run():
        async with memory_db(), _client(_user()) as client:
            item = await _hls_video(tmp_path, "Movie", 1, None)
            path = Path(item.path)
            with path.open("wb") as video:
                video.seek(media_routes.MediaItemService.HASH_READ_SIZE)
                video.write(b"old")
            await media_routes.MediaItemService.refresh_hash_and_size(item)
            digest = item.hash
            initial = path.stat()
            if change == "coarse_timestamps":
                state = hls.file_state(initial)
                monkeypatch.setattr(hls, "file_state", lambda info: state)

            playlist = await _playlist_url(client, item)
            segment = playlist.join("segment_000000.ts")
            assert (await client.get(segment)).content[-3:] == b"old"
            assert await _playlist_url(client, item) == playlist
            assert len(hls_encoder) == 1

            if change == "append":
                with path.open("ab") as video:
                    video.write(b"new")
            elif change == "replace":
                replacement = path.with_suffix(".tmp")
                with replacement.open("wb") as video:
                    video.seek(initial.st_size - 3)
                    video.write(b"new")
                replacement.replace(path)
            else:
                with path.open("r+b") as video:
                    video.seek(-3, os.SEEK_END)
                    video.write(b"new")
            os.utime(path, ns=(initial.st_atime_ns, initial.st_mtime_ns))

            for resource in (playlist, segment):
                assert (await client.get(resource)).status_code == 404
            updated = await _playlist_url(client, item)
            assert updated != playlist
            data = (await client.get(updated.join("segment_000000.ts"))).content
            assert len(data) == path.stat().st_size and data[-3:] == b"new"
            await media_routes.MediaItemService.refresh_hash_and_size(item)
            assert item.hash == digest
            assert await _playlist_url(client, item) == updated
            assert len(hls_encoder) == 2

            path.unlink()
            for resource in (updated, updated.join("segment_000000.ts")):
                assert (await client.get(resource)).status_code == 404

    asyncio.run(run())


def test_hls_change_during_start(tmp_path, hls_encoder, monkeypatch):
    encode = media_routes.ensure_transcode

    async def replace_after_encode(path, source, options):
        result = await encode(path, source, options)
        Path(path).write_bytes(b"Changed during startup")
        return result

    async def run():
        async with memory_db(), _client(_user()) as client:
            item = await _hls_video(tmp_path, "Movie", 1, None)
            monkeypatch.setattr(media_routes, "ensure_transcode", replace_after_encode)
            response = await client.get(
                "/_api/media/stream", params={"path": item.path, "transcode": "true"}
            )
            assert response.status_code == 409
            assert response.json()["message"] == "content_changed"
            monkeypatch.setattr(media_routes, "ensure_transcode", encode)
            playlist = await _playlist_url(client, item)
            segment = await client.get(playlist.join("segment_000000.ts"))
            assert segment.content == b"Changed during startup"

    asyncio.run(run())


def test_hls_cache_ownership(tmp_path, hls_encoder):
    async def run():
        async with memory_db(), _client(_user()) as client:
            first = await _hls_video(tmp_path, "First", 1, None)
            second = await _hls_video(tmp_path, "Second", 2, None)
            for item in (first, second):
                with Path(item.path).open("wb") as video:
                    video.seek(media_routes.MediaItemService.HASH_READ_SIZE)
                    video.write(item.name.encode())
                await media_routes.MediaItemService.refresh_hash_and_size(item)
            digest = first.hash
            assert digest is not None and second.hash == digest
            first_url = await _playlist_url(client, first)
            second_url = await _playlist_url(client, second)
            assert first_url != second_url
            assert (
                await client.get(first_url.join("segment_000000.ts"))
            ).content.endswith(b"First")
            assert (
                await client.get(second_url.join("segment_000000.ts"))
            ).content.endswith(b"Second")

            profile = first_url.path.split("/")[-2]
            legacy = output_dir(digest, profile)
            previous_key = f"{first.id}-{digest}"
            previous = output_dir(previous_key, profile)
            for key, directory in ((digest, legacy), (previous_key, previous)):
                directory.mkdir(parents=True)
                (directory / "index.m3u8").write_text("#EXTM3U\n#EXT-X-ENDLIST\n")
                (directory / "segment_000000.ts").write_bytes(b"old")
                for name in ("index.m3u8", "segment_000000.ts"):
                    response = await client.get(
                        f"/_api/media/hls/{key}/{profile}/{name}"
                    )
                    assert response.status_code == 404

            tasks = (await client.get("/_api/media/transcode/list")).json()["data"]
            by_id = {task["id"]: task for task in tasks}
            for url, item in ((first_url, first), (second_url, second)):
                key = url.path.split("/")[-3]
                assert by_id[f"{key}:{profile}"]["path"] == item.path
            assert {task["hash"] for task in tasks} == {digest}
            assert f"{digest}:{profile}" in by_id

            previous_id = f"{previous_key}:{profile}"
            assert by_id[previous_id]["path"] == first.path
            deleted = await client.post(
                "/_api/media/transcode/delete", json={"ids": [previous_id]}
            )
            assert deleted.json()["data"]["ids"] == [previous_id]
            assert not previous.exists()
            assert (await client.get(first_url)).status_code == 200

            first_dir = output_dir(first_url.path.split("/")[-3], profile)
            (first_dir / "link.ts").symlink_to(legacy / "segment_000000.ts")
            assert (await client.get(first_url.join("link.ts"))).status_code == 403

            user = _user([])
            await User.create(
                id=user.id, username=user.username, password="unused", role=user.role
            )
            await UserPermission.create(
                user_id=user.id, rel_type=PermType.MEDIA_LIB, rel_id=first.lib_id
            )
            async with _client(user) as viewer:
                assert (
                    await viewer.get(first_url.join("segment_000000.ts"))
                ).content.endswith(b"First")
                for resource in (second_url, second_url.join("segment_000000.ts")):
                    assert (await viewer.get(resource)).status_code == 403

            await MediaItem.filter(id=first.id).update(visible=False)
            assert (await client.get(first_url)).status_code == 404
            response = await client.get(
                "/_api/media/stream", params={"path": first.path, "transcode": "true"}
            )
            assert response.status_code == 403

    asyncio.run(run())


@pytest.mark.parametrize("lib_type", [LibType.MOVIE, LibType.TV_SHOW])
@pytest.mark.parametrize("written", [False, True])
def test_nfo_episode_refresh(tmp_path, monkeypatch, lib_type, written):
    publish = AsyncMock(return_value=written)
    refresh = AsyncMock()
    monkeypatch.setattr(shelver, "gen_nfo", publish)
    monkeypatch.setattr(media_routes.MediaItemService, "refresh_episodes", refresh)

    async def run():
        async with memory_db():
            lib = await MediaLib.create(
                name="Library", dir=str(tmp_path), lib_type=lib_type, priority=1
            )
            item = await MediaItem.create(
                lib=lib,
                path=str(tmp_path),
                dir=str(tmp_path),
                name="Original",
                nfo_path=str(tmp_path / "Original.nfo"),
            )
            child = await MediaItem.create(
                lib=lib,
                parent=item,
                path=str(tmp_path / "episode.mkv"),
                dir=str(tmp_path),
                name="episode",
                episode=1,
            )
            body = MediaMetadata(graph_id=1, metadata={"title": "Updated"})
            route = inspect.unwrap(cast(Any, media_routes.generate_nfo))

            if written:
                response = await route(None, body, item.id)
                assert response.status == 204
            else:
                with pytest.raises(BadRequestException):
                    await route(None, body, item.id)

            publish.assert_awaited_once_with(
                shelver.get_nfo_type(lib_type),
                item.nfo_path,
                body.metadata,
                overwrite=True,
                item_id=item.id,
                refresh=True,
            )
            if written and lib_type == LibType.TV_SHOW:
                refresh.assert_awaited_once_with(item, body, episode_ids=[child.id])
            else:
                refresh.assert_not_awaited()

    asyncio.run(run())


@pytest.mark.parametrize("change", ["moved", "removed", "empty"])
def test_episode_scope(tmp_path, monkeypatch, change):
    execute = AsyncMock(return_value=[])
    app = SimpleNamespace(
        ctx=SimpleNamespace(flow_engine=SimpleNamespace(execute=execute))
    )
    monkeypatch.setattr("app.services.media.Sanic.get_app", lambda: app)

    async def run():
        async with memory_db():
            lib = await MediaLib.create(
                name="Shows", dir=str(tmp_path), lib_type=LibType.TV_SHOW, priority=1
            )
            parent = await MediaItem.create(
                lib=lib,
                path=str(tmp_path / "Show"),
                dir=str(tmp_path / "Show"),
                name="Show",
                nfo_path=str(tmp_path / "Show" / "Show.nfo"),
            )
            other = await MediaItem.create(
                lib=lib,
                path=str(tmp_path / "Other"),
                dir=str(tmp_path / "Other"),
                name="Other",
            )
            original = None
            if change != "empty":
                original = await MediaItem.create(
                    lib=lib,
                    parent=parent,
                    path=str(tmp_path / "Show" / "Original.mkv"),
                    dir=parent.dir,
                    name="Original",
                    episode=1,
                )

            async def publish(*args, **kwargs):
                if original is not None:
                    if change == "removed":
                        await original.delete()
                    else:
                        await MediaItem.filter(id=original.id).update(
                            parent_id=other.id
                        )
                await MediaItem.create(
                    lib=lib,
                    parent=parent,
                    path=str(tmp_path / "Show" / "New.mkv"),
                    dir=parent.dir,
                    name="New",
                    episode=2,
                )
                return True

            monkeypatch.setattr(shelver, "gen_nfo", publish)
            body = MediaMetadata(
                graph_id=1, metadata={"title": "Updated", "site": "tmdb", "id": "42"}
            )
            route = inspect.unwrap(cast(Any, media_routes.generate_nfo))

            response = await route(None, body, parent.id)

            assert response.status == 204
            expected = []
            if change == "moved":
                assert original is not None
                expected = [original.path]
            assert [
                call.kwargs["bootparams"]["path"] for call in execute.await_args_list
            ] == expected
            for call in execute.await_args_list:
                params = call.kwargs["bootparams"]
                assert params["site"] == "tmdb" and params["series_id"] == "42"
                assert params["name"] == "Original"
                assert {"item_path", "item_name", "nfo_source"}.isdisjoint(params)

    asyncio.run(run())


def test_nfo_parent_recovery(tmp_path):
    async def run():
        async with memory_db():
            lib = await MediaLib.create(
                name="Movies",
                dir=str(tmp_path),
                lib_type=LibType.MOVIE,
                priority=1,
                rename_template="{{title}}",
            )
            folder = tmp_path / "Old"
            folder.mkdir()
            video = folder / "movie.mkv"
            video.write_bytes(b"video")
            nfo = folder / "Old.nfo"
            nfo.write_text("<movie><title>Original</title></movie>")
            parent = await MediaItem.create(
                lib=lib,
                path=str(folder),
                dir=str(folder),
                name=folder.name,
                nfo_path=str(nfo),
            )
            child = await MediaItem.create(
                lib=lib,
                parent=parent,
                path=str(video),
                dir=str(folder),
                name=video.stem,
            )
            async with library_lock(lib.dir):
                payload = await organizer._plan(lib, [child], parent)
                await MediaEvent.create(
                    lib=lib,
                    event_type="organize",
                    src_path=str(folder),
                    payload=payload,
                )
            body = MediaMetadata(graph_id=1, metadata={"title": "Manual edit"})
            route = inspect.unwrap(cast(Any, media_routes.generate_nfo))

            with pytest.raises(BadRequestException):
                await route(None, body, parent.id)

            await child.refresh_from_db()
            current_nfo = tmp_path / "Original.nfo"
            assert not await MediaItem.filter(id=parent.id).exists()
            assert child.path == str(tmp_path / "Original.mkv")
            assert child.nfo_path == str(current_nfo)
            assert etree.parse(current_nfo).getroot().findtext("title") == "Original"
            assert not nfo.exists()
            assert not folder.exists()
            assert not await MediaEvent.filter(event_type="organize").exists()

    asyncio.run(run())
