"""Collect content-free measurements for the opt-in assistant evaluations."""

import json
from contextlib import aclosing, asynccontextmanager
from pathlib import Path
from time import perf_counter

import pytest
from tortoise import connections

from app.core.ai.tools import TOOLS
from app.services.assistant import AssistantService

_TURNS = pytest.StashKey[list[dict]]()
_CASES = pytest.StashKey[dict[str, dict]]()
_NAMES = {tool.name for tool in TOOLS}


@asynccontextmanager
async def measure_reads():
    """Count SQLite reads without retaining statements or their bound values.

    Yields:
        Mutable counts for the isolated database, including elapsed milliseconds.
    """
    db = connections.get("default")
    stats = {"selects": 0}

    def observe(sql):
        if sql.lstrip().upper().startswith("SELECT"):
            stats["selects"] += 1

    async with db.acquire_connection() as connection:
        await connection.set_trace_callback(observe)
    start = perf_counter()
    try:
        yield stats
    finally:
        stats["elapsed_ms"] = round((perf_counter() - start) * 1000)
        async with db.acquire_connection() as connection:
            await connection.set_trace_callback(None)


def pytest_addoption(parser):
    """Register the optional report path for `-p tests.agent_metrics`.

    Args:
        parser: Pytest command line parser.
    """
    parser.addoption(
        "--agent-report", type=Path, help="Write assistant metrics as JSON"
    )


@pytest.fixture(autouse=True)
def measure_turns(request, monkeypatch):
    """Observe assistant events for both direct and authenticated HTTP turns.

    Args:
        request: Current test and report configuration.
        monkeypatch: Test-scoped replacement for the normal stream entry point.
    """
    if not request.config.getoption("--agent-report") or not request.node.path.match(
        "test_agent*_live.py"
    ):
        return
    turns = request.node.stash[_TURNS] = []
    stream = AssistantService.persistent_stream

    async def measured(conversation_id, body, user):
        async with (
            measure_reads() as stats,
            aclosing(stream(conversation_id, body, user)) as events,
        ):
            turns.append(stats)
            stats.update(model=body.model.model_id, tools=[], errors=[], compactions=0)
            start = perf_counter()
            async for event in events:
                kind, data = event.event, event.data
                ms = round((perf_counter() - start) * 1000)
                if kind in {"text_delta", "tool_start"}:
                    stats.setdefault("first_event_ms", ms)
                if kind == "tool_start":
                    name = data["name"]
                    stats["tools"].append(name if name in _NAMES else "unlisted")
                elif kind == "tool_result":
                    if data["ok"]:
                        stats.setdefault("first_tool_result_ms", ms)
                    else:
                        stats["errors"].append(data["error"]["code"])
                elif kind == "compacting" and data.get("compacted"):
                    stats["compactions"] += 1
                elif kind == "error":
                    stats["stream_error"] = data["code"]
                elif kind == "done":
                    stats["total_tokens"] = (data.get("usage") or {}).get(
                        "total_tokens"
                    )
                yield event

    monkeypatch.setattr(AssistantService, "persistent_stream", staticmethod(measured))


@pytest.hookimpl(wrapper=True, tryfirst=True)
def pytest_runtest_makereport(item, call):
    """Record the test verdict separately from the model's stream status.

    Args:
        item: Current test case with its collected turns.
        call: Setup, test or teardown phase.

    Yields:
        Control to the normal Pytest reporting hooks.

    Returns:
        The original report, including any expected failure.
    """
    report = yield
    if item.path.match("test_agent*_live.py") and (
        call.when == "call" or not report.passed
    ):
        cases = item.config.stash.setdefault(_CASES, {})
        outcome = report.outcome
        if hasattr(report, "wasxfail"):
            outcome = "xfail" if report.skipped else "xpass"
        cases[item.nodeid] = {
            "case": item.nodeid,
            "phase": call.when,
            "outcome": outcome,
            "elapsed_ms": round(report.duration * 1000),
            "turns": item.stash.get(_TURNS, []),
        }
    return report


def pytest_sessionfinish(session):
    """Save only the allowlisted measurements after an evaluation run.

    Args:
        session: Completed Pytest session.
    """
    path = session.config.getoption("--agent-report")
    if path:
        cases = list(session.config.stash.get(_CASES, {}).values())
        path.write_text(json.dumps(cases, indent=2) + "\n", encoding="utf-8")
