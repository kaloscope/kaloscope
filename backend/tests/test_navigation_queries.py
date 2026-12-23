"""Query budgets and response compatibility for navigation and workflow lists."""

import asyncio
import logging
from contextlib import contextmanager
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace

import pytest

from app.models.flow import (
    FlowGraph,
    FlowLog,
    FlowRepository,
    FlowTemplate,
    FlowTrigger,
    GraphQuery,
)
from app.models.media import MediaEvent, MediaLib
from app.models.user import UserRole
from app.services.flow import FlowGraphService, FlowTemplateService
from app.services.media import MediaLibService
from tests.helpers import memory_db

ADMIN = SimpleNamespace(role=UserRole.ADMIN, perms=None)
SEARCH = {"nodes": [{"data": {"$schema": "search_start"}}]}


@contextmanager
def select_queries(caplog):
    """Collect SQLite reads made during one service call.

    Args:
        caplog: Pytest's log capture fixture.

    Yields:
        A list populated with the recorded queries when the context exits.
    """
    queries = []
    start = len(caplog.records)
    with caplog.at_level(logging.DEBUG, logger="tortoise.db_client"):
        yield queries
    queries.extend(
        record.getMessage()
        for record in caplog.records[start:]
        if record.name == "tortoise.db_client"
        and record.getMessage().lstrip().startswith("SELECT")
    )


@pytest.mark.parametrize("size", [1, 20, 100])
def test_list_queries(caplog, size):
    async def run():
        async with memory_db():
            ingest = await FlowGraph.create(
                name="Ingest", category="ingest", state="published"
            )
            for i in range(size):
                await FlowGraph.create(
                    name=f"Search {i}",
                    category="indexer",
                    state="published",
                    definition=SEARCH,
                )
                lib = await MediaLib.create(
                    name=f"Library {i}",
                    dir=f"/library/{i}",
                    lib_type="movie",
                    priority=size - i,
                )
                if i % 2 == 0:
                    await FlowTrigger.create(
                        graph=ingest, category="ingest", rel_id=lib.id, priority=1
                    )
            await MediaEvent.create(lib=lib, event_type="reconcile", src_path=lib.dir)
            watcher = SimpleNamespace(is_scanning=lambda directory: False)
            with select_queries(caplog) as library_reads:
                libraries = await MediaLibService.list_libraries(ADMIN, watcher)
            with select_queries(caplog) as menu_reads:
                menu = (
                    await FlowGraphService.search_indexers(ADMIN)
                    .order_by("name")
                    .values("id", "name", "icon")
                )
            with select_queries(caplog) as graph_reads:
                graphs = await FlowGraphService.list_graphs(
                    GraphQuery(category="indexer", page_num=0), ADMIN
                )

            assert len(library_reads) <= 3
            assert len(menu_reads) == 1
            assert len(graph_reads) <= 2
            assert len(libraries) == len(menu) == graphs["total"] == size
            assert [item["priority"] for item in libraries] == list(range(1, size + 1))
            assert [item["id"] for item in libraries if item["scanning"]] == [lib.id]
            for item in libraries:
                expected = [ingest.id] if (size - item["priority"]) % 2 == 0 else []
                assert [binding["graph_id"] for binding in item["triggers"]] == expected

    asyncio.run(run())


def test_workflow_page(caplog):
    async def run():
        async with memory_db():
            repo = await FlowRepository.create(repo_name="repo", repo_url="example")
            versions = [
                await FlowTemplate.create(
                    repo=repo,
                    path="search",
                    name="Search",
                    category="indexer",
                    definition=SEARCH,
                    revision=n,
                    newest=n == 2,
                )
                for n in (1, 2)
            ]
            old, current = [
                await FlowGraph.create(
                    tmpl=tmpl,
                    name=name,
                    category="indexer",
                    state="modified",
                    definition=SEARCH,
                )
                for tmpl, name in zip(versions, ("A", "B"), strict=True)
            ]
            other = await FlowRepository.create(repo_name="other", repo_url="other")
            await FlowTemplate.create(
                repo=other,
                path="search",
                name="Unrelated",
                category="indexer",
                definition=SEARCH,
                revision=9,
                newest=True,
            )
            start = datetime(2026, 1, 1, tzinfo=UTC)
            last = start + timedelta(days=1)
            await FlowLog.create(
                graph=old, started_at=start, ended_at=start + timedelta(microseconds=13)
            )
            await FlowLog.create(graph=old, started_at=start, node_id="failed")
            await FlowLog.create(graph=old, started_at=last)

            with select_queries(caplog) as reads:
                first = await FlowGraphService.list_graphs(
                    GraphQuery(ordering="name", page_size=1), ADMIN
                )
            second = await FlowGraphService.list_graphs(
                GraphQuery(ordering="name", page_size=1, page_num=2), ADMIN
            )
            item = first["items"][0]
            assert first["total"] == second["total"] == 2
            assert item["id"] == old.id
            assert item["success_rate"] == 0
            assert item["average_time"] == pytest.approx(0.013)
            assert item["last_exec"] == last
            assert item["node_types"] == ["search_start"]
            assert item["downloadable_search"]
            assert not {"draft", "definition", "logs"}.intersection(item)
            for key, version in zip(("tmpl", "newest_tmpl"), versions, strict=True):
                assert item[key] == await FlowTemplateService.dump(
                    version, exclude=("definition", "graphs")
                )
            template_reads = [sql for sql in reads if 'FROM "flow_template"' in sql]
            assert len(template_reads) == 2
            assert not any('"definition"' in sql for sql in template_reads)
            item = second["items"][0]
            assert item["id"] == current.id and item["newest_tmpl"] is None
            assert all(
                item[key] is None
                for key in ("success_rate", "average_time", "last_exec")
            )

    asyncio.run(run())


def test_run_success_rate():
    async def run():
        async with memory_db():
            graph = await FlowGraph.create(
                name="Schedule", category="schedule", state="published"
            )
            clean = datetime(2026, 1, 1, tzinfo=UTC)
            mixed = clean + timedelta(microseconds=1)
            end = clean + timedelta(seconds=1)

            async def rate():
                page = await FlowGraphService.list_graphs(GraphQuery(), ADMIN)
                return page["items"][0]["success_rate"]

            await FlowLog.create(graph=graph, started_at=clean, ended_at=end)
            assert await rate() == 1

            await FlowLog.create(graph=graph, started_at=mixed, node_id="first-error")
            await FlowLog.create(
                graph=graph, started_at=mixed, ended_at=end, retval=["output"]
            )
            assert await rate() == 0.5

            await FlowLog.create(graph=graph, started_at=mixed, node_id="another-error")
            assert await rate() == 0.5

            await FlowLog.create(graph=graph, started_at=clean, ended_at=end)
            assert await rate() == 0.5

            await FlowLog.create(graph=graph, started_at=end, node_id="error-only")
            assert await rate() == 1 / 3

    asyncio.run(run())
