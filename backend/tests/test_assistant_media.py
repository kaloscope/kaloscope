"""Unit tests for read-only assistant media library and item tools."""

import asyncio
import json
from contextlib import asynccontextmanager
from datetime import timedelta
from types import SimpleNamespace
from typing import cast

import pytest
from tortoise import timezone

from app.core.ai import queries, tools
from app.core.exceptions import ErrorCode, ForbiddenException, NotFoundException
from app.models.flow import FlowGraph, FlowTrigger, GraphCategory, GraphState
from app.models.media import MediaItem, MediaLib, MediaQuery
from app.models.user import Permissions, User, UserHistory, UserInfo, UserRole
from app.services.media import MediaItemService
from app.services.user import UserHistoryService
from tests.agent_metrics import measure_reads
from tests.helpers import memory_db
from tests.test_mcp import application
from tests.test_mcp import call as mcp_call

ADMIN = cast(UserInfo, SimpleNamespace(id=1, role=UserRole.ADMIN))
PLOT = "A linguist decodes an alien language. " * 20


@asynccontextmanager
async def media(tmp_path):
    """Create libraries with paged works, a hidden item, and a series of episodes.

    Args:
        tmp_path: Temporary directory holding library roots and the NFO file.

    Yields:
        Library and item fixtures plus a reader limited to the movie library.
    """
    async with memory_db():
        movies = await MediaLib.create(
            lib_type="movie", dir=str(tmp_path / "movies"), name="Movies", priority=1
        )
        shows = await MediaLib.create(
            lib_type="tv_show", dir=str(tmp_path / "shows"), name="Shows", priority=2
        )
        empty = await MediaLib.create(
            lib_type="movie", dir=str(tmp_path / "empty"), name="Empty", priority=3
        )
        ingest = await FlowGraph.create(
            name="Organize movies",
            category=GraphCategory.INGEST,
            state=GraphState.PUBLISHED,
        )
        await FlowTrigger.create(
            category=GraphCategory.INGEST, rel_id=movies.id, priority=1, graph=ingest
        )

        for index in range(1, 13):
            await MediaItem.create(
                lib=movies,
                dir=movies.dir,
                path=f"{movies.dir}/Movie {index:02}.mkv",
                name=f"Movie {index:02}.mkv",
                title=f"Movie {index:02}",
                year=2000 + index,
            )

        nfo = tmp_path / "arrival.nfo"
        nfo.write_text(
            f"<movie><title>Arrival</title><year>2016</year><plot>{PLOT}</plot></movie>"
        )
        arrival = await MediaItem.create(
            lib=movies,
            dir=movies.dir,
            path=f"{movies.dir}/Arrival.mkv",
            name="Arrival.mkv",
            title="Arrival",
            nfo_path=str(nfo),
        )
        hidden = await MediaItem.create(
            lib=movies,
            dir=movies.dir,
            path=f"{movies.dir}/Hidden.mkv",
            name="Hidden.mkv",
            title="Hidden Movie",
            visible=False,
        )
        show = await MediaItem.create(
            lib=shows, dir=shows.dir, path=f"{shows.dir}/Show", name="Show"
        )
        # create episodes out of order so the summary must sort them
        for episode in range(12, 0, -1):
            await MediaItem.create(
                lib=shows,
                parent=show,
                dir=show.path,
                path=f"{show.path}/S01E{episode:02}.mkv",
                name=f"S01E{episode:02}.mkv",
                season=1,
                episode=episode,
            )

        reader = cast(
            UserInfo,
            SimpleNamespace(
                id=2, role=UserRole.USER, perms=Permissions(media_lib_ids=[movies.id])
            ),
        )

        yield SimpleNamespace(
            movies=movies,
            shows=shows,
            empty=empty,
            arrival=arrival,
            hidden=hidden,
            show=show,
            reader=reader,
            ingest=ingest,
        )


@pytest.fixture(autouse=True)
def watcher(monkeypatch):
    monkeypatch.setattr(
        queries,
        "lib_watcher",
        lambda: SimpleNamespace(is_scanning=lambda path: path.endswith("shows")),
    )


async def call(name, arguments=None, user=ADMIN):
    """Execute one assistant tool with JSON arguments.

    Args:
        name: Registered tool name.
        arguments: Tool arguments; omitted for none.
        user: Account executing the tool.

    Returns:
        The sanitized tool result.
    """
    return await tools.execute_tool(
        name, json.dumps(arguments or {}), user, conversation_id=1, call_id="test"
    )


def test_libraries(tmp_path):
    async def run():
        async with media(tmp_path) as data:
            listing = await call("list_media_libraries")
            limited = await call("list_media_libraries", user=data.reader)

            assert listing["data"]["total"] == 3
            libraries = {item["name"]: item for item in listing["data"]["items"]}
            assert libraries["Movies"]["ingest_workflows"] == [
                {"id": data.ingest.id, "name": "Organize movies"}
            ]
            assert libraries["Shows"]["scanning"] is True
            assert libraries["Movies"]["scanning"] is False
            assert "danmaku_server" not in libraries["Movies"]
            assert limited["error"]["code"] == "forbidden"

    asyncio.run(run())


@pytest.mark.parametrize(
    ("page_num", "returned", "next_page"), [(1, 5, 2), (3, 3, None), (4, 0, None)]
)
def test_item_pages(tmp_path, page_num, returned, next_page):
    async def run():
        async with media(tmp_path) as data:
            result = await call(
                "list_media_items",
                {"library_id": data.movies.id, "page_num": page_num, "page_size": 5},
            )

            # twelve numbered movies and Arrival; the hidden item is excluded
            assert result["data"]["total"] == 13
            assert result["data"]["page_counts"] == {"returned": returned}
            assert result["data"]["next_page_num"] == next_page
            assert result["data"]["scope"] == "top_level_works"
            assert all(
                item["lib_id"] == data.movies.id for item in result["data"]["items"]
            )

    asyncio.run(run())


def test_item_filters(tmp_path):
    async def run():
        async with media(tmp_path) as data:
            keyword = await call("list_media_items", {"keyword": "movie 1"})
            hidden = await call("list_media_items", {"keyword": "Hidden"})
            top_level = await call("list_media_items", {"library_id": data.shows.id})
            episode = await call(
                "list_media_items", {"path": f"{data.show.path}/S01E03.mkv"}
            )
            limited = await call("list_media_items", user=data.reader)

            assert {item["title"] for item in keyword["data"]["items"]} == {
                "Movie 10",
                "Movie 11",
                "Movie 12",
            }
            assert hidden["data"]["total"] == 0
            assert [item["name"] for item in top_level["data"]["items"]] == ["Show"]
            assert episode["data"]["scope"] == "exact_path"
            assert episode["data"]["items"][0]["episode"] == 3
            assert episode["data"]["items"][0]["parent_id"] == data.show.id
            assert limited["error"]["code"] == "forbidden"

    asyncio.run(run())


@pytest.mark.parametrize(
    ("library", "user", "code"),
    [("missing", "admin", "not_found"), ("shows", "reader", "forbidden")],
)
def test_unavailable_library(tmp_path, library, user, code):
    async def run():
        async with media(tmp_path) as data:
            library_id = 999 if library == "missing" else data.shows.id
            account = ADMIN if user == "admin" else data.reader

            result = await call("list_media_items", {"library_id": library_id}, account)

            assert result["ok"] is False
            assert result["error"]["code"] == code

    asyncio.run(run())


def test_empty_library(tmp_path):
    async def run():
        async with media(tmp_path) as data:
            result = await call("list_media_items", {"library_id": data.empty.id})

            assert result["ok"] is True
            assert result["data"]["total"] == 0
            assert result["data"]["page_counts"] == {"returned": 0}

    asyncio.run(run())


def test_item_summary(tmp_path):
    async def run():
        async with media(tmp_path) as data:
            movie = await call("get_media_item", {"item_id": data.arrival.id})
            show = await call("get_media_item", {"item_id": data.show.id})

            summary = movie["data"]
            assert summary["library_id"] == data.movies.id
            assert summary["lib"] == {
                "id": data.movies.id,
                "name": "Movies",
                "lib_type": "movie",
            }
            assert summary["metadata_state"] == "ready"
            assert summary["metadata"]["title"] == "Arrival"
            # the long plot is described, not silently cut to a partial string
            assert summary["metadata"]["plot"]["truncated"] is True
            assert summary["metadata"]["plot"]["characters"] == len(PLOT.strip())
            assert summary["metadata_field_count"] >= 3
            assert summary["children"] == {"total": 0, "items": [], "omitted": 0}

            series = show["data"]
            assert series["metadata_state"] == "missing"
            assert series["children"]["total"] == 12
            assert series["children"]["omitted"] == 2
            assert [child["episode"] for child in series["children"]["items"]] == list(
                range(1, 11)
            )

    asyncio.run(run())


def test_item_sections(tmp_path):
    async def run():
        async with media(tmp_path) as data:
            children = await call(
                "get_media_item",
                {"item_id": data.show.id, "section": "children", "offset": 10},
            )
            plot = await call(
                "get_media_item",
                {
                    "item_id": data.arrival.id,
                    "section": "metadata",
                    "field": "plot",
                    "offset": 20,
                    "limit": 30,
                },
            )
            missing = await call(
                "get_media_item",
                {"item_id": data.arrival.id, "section": "metadata", "field": "studio"},
            )

            assert children["data"]["total"] == 12
            assert [item["episode"] for item in children["data"]["data"]] == [11, 12]
            assert children["data"]["next_offset"] is None
            assert children["data"]["library_id"] == data.shows.id
            assert plot["data"]["data"] == PLOT.strip()[20:50]
            assert plot["data"]["next_offset"] == 50
            assert missing["error"]["code"] == ErrorCode.NOT_FOUND

    asyncio.run(run())


def test_child_order(tmp_path):
    async def run():
        async with media(tmp_path) as data:
            show = data.show
            for name, title, season, episode in (
                ("late", "z", None, 1),
                ("tie1", "Straße", 0, 0),
                ("tie2", "STRASSE", 0, 0),
                ("unknown", None, 0, None),
                ("alpha", "", 0, 0),
            ):
                await MediaItem.create(
                    lib=data.shows,
                    parent=show,
                    name=name,
                    title=title,
                    dir=show.path,
                    path=f"{show.path}/{name}",
                    season=season,
                    episode=episode,
                    rating="8.25",
                    extra={"private": True},
                )
            for lib, visible in [(data.movies, True), (data.shows, False)]:
                await MediaItem.create(
                    lib=lib,
                    parent=show,
                    name="excluded",
                    dir=show.path,
                    path=f"{show.path}/excluded",
                    visible=visible,
                )

            pages = [
                await queries.media_item_details(
                    show.id, "children", None, start, 4, ADMIN
                )
                for start in range(0, 21, 4)
            ]
            rows = [item for page in pages for item in page["data"]]
            assert [page["next_offset"] for page in pages] == [4, 8, 12, 16, None, None]
            assert all(page["total"] == 17 for page in pages)
            assert [item["name"] for item in rows[:4]] == [
                "alpha",
                "tie1",
                "tie2",
                "unknown",
            ]
            assert rows[-1]["name"] == "late"
            assert len({item["id"] for item in rows}) == 17
            assert all(
                item["lib_id"] == data.shows.id and item["parent_id"] == show.id
                for item in rows
            )
            assert all(set(item) == set(queries.MEDIA_FIELDS) for item in rows)
            assert str(rows[0]["rating"]) == "8.25"
            summary = await queries.media_item_details(
                show.id, "summary", None, 0, 20, ADMIN
            )
            assert summary["children"]["items"] == rows[:10]

            with pytest.raises(ForbiddenException):
                await queries.media_item_details(
                    show.id, "children", None, 0, 5, data.reader
                )
            await MediaItem.filter(id=show.id).update(visible=False)
            with pytest.raises(NotFoundException):
                await queries.media_item_details(
                    rows[0]["id"], "children", None, 0, 5, ADMIN
                )

    asyncio.run(run())


def test_long_episode_title(tmp_path):
    async def run():
        async with media(tmp_path) as data:
            item = await MediaItem.get(parent=data.show, episode=1)
            title = "长标题" * 80
            filename = "剧集" * 120 + ".mkv"
            await MediaItem.filter(id=item.id).update(title=title, name=filename)

            result = await call(
                "get_media_item",
                {"item_id": data.show.id, "section": "children", "limit": 1},
            )

            assert result["ok"], result
            page = result["data"]
            (row,) = page["data"]
            assert (row["id"], row["season"], row["episode"]) == (item.id, 1, 1)
            assert (row["title"], row["name"]) == (title, filename)
            assert page["season_coverage"][0]["indexed_count"] == 12

    asyncio.run(run())


def test_season_coverage(tmp_path):
    async def run():
        async with application() as app:
            user = app.shared_ctx.sessions["admin"]
            lib = await MediaLib.create(
                name="TV", dir=str(tmp_path), priority=1, lib_type="tv_show"
            )
            show = await MediaItem.create(
                lib=lib, name="Series", dir=lib.dir, path=f"{lib.dir}/Series"
            )
            numbers = [(1, n) for n in range(24, 0, -1) if n not in {3, 17}]
            numbers.extend([(0, 3), (2, 17), (1, 10), (1, None), (None, 3), (1, 0)])
            for index, (season, episode) in enumerate(numbers):
                await MediaItem.create(
                    lib=lib,
                    parent=show,
                    name=str(index),
                    dir=show.path,
                    path=f"{show.path}/{index}",
                    season=season,
                    episode=episode,
                )
            await MediaItem.create(
                lib=lib,
                parent=show,
                name="hidden",
                dir=show.path,
                path=f"{show.path}/hidden",
                season=1,
                episode=3,
                visible=False,
            )

            args = {"item_id": show.id, "section": "children", "offset": 3, "limit": 1}
            page = await call("get_media_item", args, user)
            external = await mcp_call(app, "get_media_item", {"item_id": show.id})
            paged = await mcp_call(
                app,
                "list_media_children",
                {"item_id": show.id, "offset": 3, "limit": 1},
            )

            first, second = external["structuredContent"]["season_coverage"]
            assert paged["structuredContent"] == page["data"]
            assert page["data"]["season_coverage"] == [first]
            assert first == {
                "season": 1,
                "first_episode": 1,
                "last_episode": 24,
                "indexed_count": 22,
                "gap_count": 2,
                "gaps": [3, 17],
                "multiple_files_count": 1,
                "multiple_files": [10],
            }
            assert second["season"] == 2
            assert second["first_episode"] == second["last_episode"] == 17
            assert second["gaps"] == second["multiple_files"] == []

            filters = {"item_id": show.id, "season": 1, "limit": 7}
            episodes = []
            while True:
                response = await mcp_call(app, "list_media_children", filters)
                data = response["structuredContent"]
                chat = await call(
                    "get_media_item", {**filters, "section": "children"}, user
                )
                assert chat["data"] == data
                assert data["total"] == 25
                assert data["season_coverage"] == [first]
                assert data["offset"] == len(episodes)
                assert all(row["season"] == 1 for row in data["data"])
                episodes.extend(row["episode"] for row in data["data"])
                if data["next_offset"] is None:
                    break
                filters["offset"] = data["next_offset"]
            assert episodes == [
                0,
                1,
                2,
                *range(4, 11),
                *range(10, 17),
                *range(18, 25),
                None,
            ]

            for season, expected in [(0, [3]), (3, [])]:
                result = await mcp_call(
                    app, "list_media_children", {"item_id": show.id, "season": season}
                )
                facts = result["structuredContent"]
                chat = await call(
                    "get_media_item", {"item_id": show.id, "season": season}, user
                )
                assert chat["data"] == facts
                assert [row["episode"] for row in facts["data"]] == expected
                assert facts["next_offset"] is None
                assert "season_coverage" not in facts

            with pytest.raises(ForbiddenException):
                await mcp_call(app, "list_media_children", filters, token="reader")

    asyncio.run(run())


@pytest.mark.parametrize(
    "arguments",
    [
        {"season": -1},
        {"season": True},
        {"season": 2**53},
        {"season": 0, "section": "summary"},
        {"season": 1, "section": "metadata"},
        {"season": 1, "field": "plot"},
    ],
)
def test_invalid_season(arguments):
    result = asyncio.run(call("get_media_item", {"item_id": 1, **arguments}))
    assert result["error"]["code"] == "bad_request"


def test_season_audit(tmp_path):
    async def run():
        async with application() as app:
            lib = await MediaLib.create(
                name="TV", dir=str(tmp_path / "series"), priority=1, lib_type="tv_show"
            )
            movies = await MediaLib.create(
                name="Movies",
                dir=str(tmp_path / "movies"),
                priority=2,
                lib_type="movie",
            )
            show = await MediaItem.create(
                lib=lib, name="Series", dir=lib.dir, path=f"{lib.dir}/Series"
            )
            movie = await MediaItem.create(
                lib=movies, name="Movie", dir=movies.dir, path=f"{movies.dir}/Movie"
            )
            for index, episode in enumerate([2, 3, 3, 5, 9, None, 0, 1, 4]):
                child = await MediaItem.create(
                    lib=movies if episode == 4 else lib,
                    parent=show,
                    name=str(index),
                    dir=show.path,
                    path=f"{show.path}/{index}",
                    season=2,
                    episode=episode,
                    visible=episode != 1,
                )
            args = {"item_id": show.id, "season": 2, "episode_count": 6, "limit": 2}
            tool = "get_season_coverage"
            first = await mcp_call(app, tool, args)

            assert first["structuredContent"] == {
                "item_id": show.id,
                "library_id": lib.id,
                "season": 2,
                "episode_count": 6,
                "first_episode": 2,
                "last_episode": 9,
                "indexed_count": 4,
                "outside_count": 1,
                "unnumbered_files": 2,
                "multiple_files_count": 1,
                "multiple_files": [3],
                "missing_count": 3,
                "missing": [1, 4],
                "offset": 0,
                "next_offset": 2,
            }
            second = await mcp_call(app, tool, {**args, "offset": 2})
            assert second["structuredContent"]["missing"] == [6]
            assert second["structuredContent"]["next_offset"] is None
            for item in (movie, child):
                assert (await mcp_call(app, tool, {**args, "item_id": item.id}))[
                    "isError"
                ]
            with pytest.raises(ForbiddenException):
                await mcp_call(app, tool, args, token="reader")
            await MediaItem.filter(id=show.id).update(visible=False)
            assert (await mcp_call(app, tool, args))["isError"]

    asyncio.run(run())


@pytest.mark.parametrize(
    ("season", "total", "offset", "count", "missing", "following"),
    [
        (1, None, 0, 0, [], None),
        (1, 10, 0, 0, [], None),
        (1, 15, 0, 3, [13, 14, 15], None),
        (2, None, 0, None, [], None),
        (2, 5, 0, 5, [1, 2, 3], 3),
        (2, 5, 5, 5, [], None),
        (2, 10**9, 10**9 - 2, 10**9, [10**9 - 1, 10**9], None),
    ],
)
def test_season_bounds(tmp_path, season, total, offset, count, missing, following):
    async def run():
        async with media(tmp_path) as data:
            async with measure_reads() as reads:
                facts = await queries.season_audit(
                    data.show.id, season, total, offset, 3, ADMIN
                )

            assert 0 < reads["selects"] <= 2
            assert facts["missing_count"] == count
            assert facts["missing"] == missing
            assert facts["next_offset"] == following
            assert facts["outside_count"] == (2 if total == 10 else 0)
            assert facts["first_episode"] == (1 if season == 1 else None)

    asyncio.run(run())


def test_known_season(tmp_path):
    async def run():
        async with media(tmp_path) as data:
            item = {"item_id": data.show.id}
            known = {**item, "season": 1, "episode_count": 15}
            page = await call("get_media_item", known)
            limited = await call("get_media_item", {**known, "limit": 1})
            plain = await call("get_media_item", {**item, "season": 1})
            movie = await call("get_media_item", {**known, "item_id": data.arrival.id})
            refused = await call("get_media_item", known, user=data.reader)

            assert page["ok"] and page["data"]["missing"] == [13, 14, 15]
            assert page["data"]["library_id"] == data.show.lib_id
            assert limited["data"]["missing"] == [13]
            assert limited["data"]["next_offset"] == 1
            assert plain["data"]["section"] == "children"
            assert not movie["ok"] and not refused["ok"]
            for fields in (
                {"episode_count": 15},
                {"season": 0, "episode_count": 15},
                {"season": 1, "episode_count": 0},
                {"season": 1, "episode_count": True},
                {"season": 1, "episode_count": 15, "section": "metadata"},
            ):
                result = await call("get_media_item", {**item, **fields})
                assert result["error"]["code"] == ErrorCode.BAD_REQUEST

    asyncio.run(run())


def test_sparse_episodes():
    numbers = [n for n in range(1, 50, 2) for _ in range(2)] + [10**9]

    (season,) = queries.season_coverage([{"season": 1, "episode": n} for n in numbers])

    assert season["gap_count"] == 10**9 - 26
    assert season["gaps"] == list(range(2, 42, 2))
    assert season["multiple_files_count"] == 25
    assert season["multiple_files"] == list(range(1, 41, 2))


def test_detail_reads(tmp_path):
    async def run():
        async with media(tmp_path) as data:
            show = data.show
            async with measure_reads() as reads:
                details = await MediaItemService.get_details(show.id, ADMIN)
            assert len(details["children"]) == 12
            assert 0 < reads["selects"] <= 5
            async with measure_reads() as reads:
                page = await MediaItemService.list_items(MediaQuery(), ADMIN)
            assert 0 < reads["selects"] <= 3
            for item in [*page["items"], *details["children"]]:
                assert not {
                    "lib",
                    "parent",
                    "children",
                    "parent_id",
                    "lib_id",
                    "extra",
                }.intersection(item)
            for section in ("summary", "metadata"):
                async with measure_reads() as reads:
                    await queries.media_item_details(
                        show.id, section, None, 0, 20, ADMIN
                    )
                assert 0 < reads["selects"] <= 5

    asyncio.run(run())


def test_long_metadata_text(tmp_path):
    async def run():
        async with media(tmp_path) as data:
            plot = "这是一段用于验收的虚构故事。" * 180 + "结尾：青岚灯塔。"
            (tmp_path / "arrival.nfo").write_text(
                f"<movie><title>Arrival</title><plot>{plot}</plot></movie>"
            )
            arguments = {
                "item_id": data.arrival.id,
                "section": "metadata",
                "field": "plot",
                "limit": 2000,
            }
            first = await call("get_media_item", arguments)

            assert first["ok"] is True
            assert first["data"]["data"] == plot[:2000]
            assert first["data"]["total"] == len(plot)
            assert first["data"]["next_offset"] == 2000

            last = await call("get_media_item", {**arguments, "offset": 2000})

            assert last["ok"] is True
            assert first["data"]["data"] + last["data"]["data"] == plot
            assert last["data"]["next_offset"] is None

    asyncio.run(run())


@pytest.mark.parametrize(
    ("item", "user", "code"),
    [
        ("show", "reader", "forbidden"),
        ("hidden", "admin", "not_found"),
        ("missing", "admin", "not_found"),
    ],
)
def test_unavailable_item(tmp_path, item, user, code):
    async def run():
        async with media(tmp_path) as data:
            item_id = 999 if item == "missing" else getattr(data, item).id
            account = ADMIN if user == "admin" else data.reader

            result = await call("get_media_item", {"item_id": item_id}, account)
            navigation = await call(
                "navigate", {"page": "media_item", "resource_id": item_id}, account
            )

            assert result["error"]["code"] == code
            assert navigation["error"]["code"] == code

    asyncio.run(run())


def test_navigation(tmp_path):
    async def run():
        async with media(tmp_path) as data:
            library = await call(
                "navigate",
                {"page": "media_library", "resource_id": data.movies.id},
            )
            item = await call(
                "navigate", {"page": "media_item", "resource_id": data.show.id + 3}
            )
            denied = await call(
                "navigate",
                {"page": "media_library", "resource_id": data.shows.id},
                data.reader,
            )

            assert library["data"]["path"] == f"/medialibs/{data.movies.id}"
            assert library["data"]["library_id"] == data.movies.id
            assert (
                item["data"]["path"] == f"/medialibs/{data.shows.id}/{data.show.id + 3}"
            )
            assert denied["error"]["code"] == "forbidden"

    asyncio.run(run())


def test_watch_progress(tmp_path):
    async def run():
        async with application() as app:
            admin = app.shared_ctx.sessions["admin"]
            other = app.shared_ctx.sessions["reader"]
            lib = await MediaLib.create(
                name="Shows", dir=str(tmp_path), priority=1, lib_type="tv_show"
            )
            series = await MediaItem.create(
                lib=lib,
                dir=lib.dir,
                name="Series",
                title="Lantern",
                path=f"{lib.dir}/Series",
            )
            item = await MediaItem.create(
                lib=lib,
                parent=series,
                dir=series.path,
                name="Eight",
                path=f"{series.path}/8",
                season=1,
                episode=8,
            )
            watched = await UserHistory.create(
                user_id=admin.id,
                rel_type="video",
                rel_id=item.id,
                position=480,
                percentage=32,
            )
            await UserHistory.create(
                user_id=other.id,
                rel_type="video",
                rel_id=item.id,
                position=1000,
                percentage=99,
            )
            hidden = await MediaItem.create(
                lib=lib,
                parent=series,
                dir=series.path,
                name="Hidden",
                path=f"{series.path}/9",
                visible=False,
            )
            await UserHistory.create(
                user_id=admin.id, rel_type="video", rel_id=hidden.id, percentage=100
            )
            name = "get_watch_progress"
            args = {"keyword": "lantern"}
            async with measure_reads() as stats:
                response = await call(name, args, admin)
            assert response["ok"]
            assert 0 < stats["selects"] <= 4
            result = response["data"]
            assert result["enabled"]
            progress = result["progress"]
            assert (progress["item_id"], progress["parent_id"]) == (item.id, series.id)
            assert (progress["season"], progress["episode"]) == (1, 8)
            assert (progress["position_seconds"], progress["percentage"]) == (480, 32)
            assert "path" not in progress and "user_id" not in progress
            assert tools.media_resources(name, args, result) == [f"media_lib:{lib.id}"]
            for filters in ({}, args, {"item_id": series.id}, {"item_id": item.id}):
                external = await mcp_call(app, name, filters)
                assert external["structuredContent"] == result

            assert (await call(name, {"user_id": other.id}, admin))["error"][
                "code"
            ] == "bad_request"
            assert (await call(name, args, other))["error"]["code"] == "forbidden"
            assert (await call(name, {"keyword": "absent"}, admin))["data"][
                "progress"
            ] is None
            await MediaItem.filter(id=series.id).update(visible=False)
            assert (await call(name, {}, admin))["data"]["progress"] is None
            await MediaItem.filter(id=series.id).update(visible=True)
            await UserHistory.filter(id=watched.id).update(
                updated_at=timezone.now() - timedelta(days=5)
            )
            await User.filter(id=admin.id).update(preferences={"watch_records": 1})
            assert (await mcp_call(app, name))["structuredContent"] == {
                "enabled": True,
                "progress": None,
            }
            await User.filter(id=admin.id).update(preferences={"watch_records": 0})
            assert (await call(name, {}, admin))["data"] == {
                "enabled": False,
                "progress": None,
            }
            assert await UserHistory.all().count() == 3

    asyncio.run(run())


def test_watch_history(tmp_path):
    async def run():
        async with application() as app:
            admin = app.shared_ctx.sessions["admin"]
            reader = app.shared_ctx.sessions["reader"]
            main, archive, movies = [
                await MediaLib.create(
                    name=name,
                    dir=str(tmp_path / name),
                    priority=priority,
                    lib_type="movie" if name == "films" else "tv_show",
                )
                for priority, name in enumerate(("main", "archive", "films"), 1)
            ]
            series = await MediaItem.create(
                lib=main,
                dir=main.dir,
                name="Series",
                title="Lantern",
                path=f"{main.dir}/Series",
            )
            records = []
            for i, (lib, parent, season, number) in enumerate(
                [
                    (main, series, 0, 0),
                    (main, series, 1, 8),
                    (main, series, 1, 9),
                    (main, series, 2, 8),
                    (archive, None, None, None),
                    (movies, None, 1, 8),
                    (archive, series, 1, 8),
                ]
            ):
                item = await MediaItem.create(
                    lib=lib,
                    parent=parent,
                    dir=lib.dir,
                    name=f"saved-{i}.mkv" if parent else "Lantern",
                    path=f"{lib.dir}/{i}",
                    season=season,
                    episode=number,
                )
                await UserHistory.create(
                    user_id=admin.id, rel_type="video", rel_id=item.id, percentage=i
                )
                records.append(item.id)
            await UserHistory.create(
                user_id=reader.id, rel_type="video", rel_id=records[1], percentage=99
            )
            await UserHistory.all().update(updated_at=timezone.now())

            name = "get_watch_progress"
            for filters, expected in (
                ({"library_id": main.id}, 3),
                ({"item_id": series.id, "season": 1}, 2),
                ({"season": 1, "episode": 8}, 1),
                ({"episode": 8, "offset": 1}, 1),
                ({"season": 0, "episode": 0}, 0),
                ({"offset": 1}, 4),
                ({"library_id": movies.id}, 5),
            ):
                params = {"keyword": "lantern", **filters}
                result = (await call(name, params, admin))["data"]
                assert result["progress"]["item_id"] == records[expected]
                assert result["progress"]["percentage"] == expected
                assert (await mcp_call(app, name, params))[
                    "structuredContent"
                ] == result
            missing = await call(name, {"item_id": series.id, "episode": 42}, admin)
            assert missing["data"] == {"enabled": True, "progress": None}

            listing = "list_watch_history"
            filters = {"item_id": series.id, "limit": 2}
            first = (await mcp_call(app, listing, filters))["structuredContent"]
            assert (
                first["enabled"] and first["offset"] == 0 and first["next_offset"] == 2
            )
            assert [row["item_id"] for row in first["items"]] == records[3:1:-1]
            assert all(row["series_title"] == "Lantern" for row in first["items"])
            assert all(
                "path" not in row and "user_id" not in row for row in first["items"]
            )
            filters["offset"] = first["next_offset"]
            last = (await mcp_call(app, listing, filters))["structuredContent"]
            assert last["offset"] == 2 and last["next_offset"] is None
            assert [row["item_id"] for row in last["items"]] == [records[1], records[0]]
            async with measure_reads() as stats:
                page = await UserHistoryService.watch_history(admin, limit=100)
            assert len(page["items"]) == 6 and 0 < stats["selects"] <= 3
            with pytest.raises(ForbiddenException):
                await UserHistoryService.watch_history(reader)
            await MediaItem.filter(id=series.id).update(visible=False)
            page = (await mcp_call(app, listing, {"library_id": main.id}))[
                "structuredContent"
            ]
            assert page["items"] == [] and page["next_offset"] is None
            await UserHistory.all().update(
                updated_at=timezone.now() - timedelta(days=3)
            )
            for days, enabled in ((1, True), (0, False)):
                await User.filter(id=admin.id).update(
                    preferences={"watch_records": days}
                )
                page = (await mcp_call(app, listing))["structuredContent"]
                assert page == {
                    "enabled": enabled,
                    "items": [],
                    "offset": 0,
                    "next_offset": None,
                }
            assert await UserHistory.all().count() == 8

    asyncio.run(run())


@pytest.mark.parametrize(
    "args", [{"library_id": True}, {"season": -1}, {"episode": "8"}, {"offset": 2**53}]
)
def test_watch_filters(args):
    result = asyncio.run(call("get_watch_progress", args))
    assert result["error"]["code"] == "bad_request"


def test_resources():
    libraries = {"items": [{"id": 1}, {"id": 2}]}
    items = {"items": [{"lib_id": 3}, {"lib_id": None}]}

    assert tools.media_resources("list_media_libraries", {}, libraries) == [
        "media_lib:1",
        "media_lib:2",
    ]
    assert tools.media_resources("list_media_items", {"library_id": 4}, items) == [
        "media_lib:3",
        "media_lib:4",
    ]
    assert tools.media_resources("get_media_item", {}, {"library_id": 5}) == [
        "media_lib:5"
    ]
    assert tools.media_resources("navigate", {}, {"library_id": None}) == []
    assert tools.media_resources("list_workflows", {}, {"items": [{"id": 1}]}) == []
