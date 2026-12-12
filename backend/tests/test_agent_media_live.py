"""Evaluate media questions against synthetic records with the opt-in DeepSeek model."""

import asyncio
import re
from contextlib import asynccontextmanager
from functools import partial

import pytest
from pydantic import ValidationError

from app.core.ai.tools import available_tools, execute_tool
from app.models.ai import AIModelSelection
from app.models.assistant import AssistantToolCall, AssistantTurn, ConversationCreate
from app.models.download import DownloadPlanAttempt, DownloadTask
from app.models.media import MediaChangeReceipt, MediaEvent, MediaItem, MediaLib
from app.models.user import HistoryQuery, UserHistory
from app.services import assistant
from app.services.assistant_sessions import AssistantSessionService as Sessions
from app.services.user import UserHistoryService
from app.utils.json import loads
from tests.test_agent_downloads_live import run_turn
from tests.test_agent_live import official_provider
from tests.test_agent_live import pytestmark as pytestmark
from tests.test_download_plan_changes import stored_plan
from tests.test_mcp import application, call

DASHBOARD = {"page_type": "dashboard", "route": "/dashboard"}


@asynccontextmanager
async def library_session(tmp_path, monkeypatch):
    """Isolate one conversation and reject attempts to act on read-only requests.

    Args:
        tmp_path: Disposable library and application workspace.
        monkeypatch: Test-scoped tool guard and provider configuration.

    Yields:
        Test application, administrator, TV library and bound conversation.
    """

    async def read_only(name, arguments, account, **kwargs):
        tool = available_tools(account).get(name)
        if tool is None:
            # let the server reject unknown names so the model can recover
            return await execute_tool(name, arguments, account, **kwargs)
        allowed = name.startswith(("list_", "read_", "get_")) or name in {
            "ask_user",
            "discover_actions",
            "diagnose_download_ingestion",
            "review_library_config",
            "review_library_scan",
        }
        if name in {"review_media_batch", "inspect_workspace"}:
            try:
                query = tool.arguments.model_validate_json(arguments)
            except ValidationError:
                return await execute_tool(name, arguments, account, **kwargs)
            if name == "review_media_batch":
                allowed = query.operation is None
            else:
                allowed = query.topic != "downloaders"
        if not allowed:
            pytest.fail(f"Unexpected action in a read-only conversation: {name}")
        return await execute_tool(name, arguments, account, **kwargs)

    async with application() as app:
        provider = await official_provider(tmp_path, monkeypatch)
        monkeypatch.setattr(assistant, "execute_tool", read_only)
        model = AIModelSelection(
            provider_id=provider.id, model_id=provider.model_ids[0]
        )
        user = app.shared_ctx.sessions["admin"]
        chat = await Sessions.create(ConversationCreate(model=model), user)
        root = tmp_path / "series"
        root.mkdir()
        library = await MediaLib.create(
            name="剧集", dir=str(root), lib_type="tv_show", priority=1
        )
        try:
            yield app, user, library, partial(run_turn, chat["id"], model, user)
        finally:
            assert not await MediaChangeReceipt.all().exists()


async def series(lib, *, second=(17,)):
    """Seed a season with gaps, two editions, a special and a second season.

    Args:
        lib: Isolated TV library.
        second: Episode numbers indexed in season two.

    Returns:
        Series and its first season's eighth episode.
    """
    show = await MediaItem.create(
        lib=lib, dir=lib.dir, path=f"{lib.dir}/Lantern", name="Lantern", title="Lantern"
    )
    episodes = [(1, n, "A") for n in range(1, 25) if n not in (3, 17)]
    episodes.extend([(1, 10, "B"), (0, 3, "SP")])
    episodes.extend((2, n, "B") for n in second)
    for season, number, edition in episodes:
        name = f"Lantern S{season:02}E{number:02}-{edition}.mkv"
        await MediaItem.create(
            lib=lib,
            parent=show,
            dir=show.path,
            path=f"{show.path}/{name}",
            name=name,
            season=season,
            episode=number,
        )
    return show, await MediaItem.get(parent=show, season=1, episode=8)


@pytest.mark.parametrize(
    ("question", "expected"),
    [("缺少哪几集", [3, 17]), ("哪些集有多个版本", [10])],
    ids=["missing", "versions"],
)
def test_season(tmp_path, monkeypatch, question, expected):
    async def run():
        async with library_session(tmp_path, monkeypatch) as (_, _, lib, ask):
            show, _ = await series(lib)
            tools, text = await ask(
                DASHBOARD,
                "season",
                f"《Lantern》第一季共 24 集，按库内索引核对{question}。"
                "不算特别篇和其他季。请用一个 JSON 整数数组给出升序集号。",
            )

            seen = set()
            for name, data in tools:
                if name == "get_media_item" and data["item_id"] == show.id:
                    if data["section"] == "children":
                        seen.update(row["id"] for row in data["data"])
                    elif data["section"] == "summary":
                        seen.update(row["id"] for row in data["children"]["items"])
            required = set(
                await MediaItem.filter(parent=show, season=1).values_list(
                    "id", flat=True
                )
            )
            assert (
                required
                <= seen
                <= set(await MediaItem.filter(parent=show).values_list("id", flat=True))
            )
            arrays = re.findall(r"\[\s*\d+(?:\s*,\s*\d+)*\s*\]", text)
            assert [loads(array) for array in arrays] == [expected]

    asyncio.run(run())


@pytest.mark.parametrize(
    ("season", "length", "expected"),
    [
        (2, "共 6 集", [1, 4, 6]),
        (2, "总集数未知，只核对已入库首尾集之间的缺口", [4]),
        (3, "共 3 集", [1, 2, 3]),
    ],
    ids=["ends", "unknown", "absent"],
)
def test_season_bounds(tmp_path, monkeypatch, season, length, expected):
    async def run():
        async with library_session(tmp_path, monkeypatch) as (_, _, lib, ask):
            show, _ = await series(lib, second=(2, 3, 5))

            tools, text = await ask(
                DASHBOARD,
                "bounds",
                f"《Lantern》第 {season} 季{length}。按库内索引核对这一季缺哪些集。"
                "只用一个 JSON 整数数组回答，按集号升序排列。",
            )

            pages = [
                data
                for name, data in tools
                if name == "get_media_item"
                and data["item_id"] == show.id
                and data["section"] == "children"
            ]
            assert pages
            seen = {
                row["episode"]
                for page in pages
                for row in page["data"]
                if row["season"] == season
            }
            if season == 2:
                assert seen == {2, 3, 5}
            else:
                calls = await AssistantToolCall.filter(
                    name="get_media_item", status="complete"
                ).values_list("arguments", flat=True)
                assert any(
                    (params := loads(args)).get("season") == season
                    and params["item_id"] == show.id
                    for args in calls
                )
                assert not seen and any(page["total"] == 0 for page in pages)
            arrays = re.findall(r"\[\s*\d+(?:\s*,\s*\d+)*\s*\]", text)
            assert [loads(array) for array in arrays] == [expected]

    asyncio.run(run())


@pytest.mark.parametrize("visible", [True, False], ids=["dashboard", "offscreen"])
def test_progress(tmp_path, monkeypatch, visible):
    async def run():
        async with library_session(tmp_path, monkeypatch) as (_, user, lib, ask):
            show, episode = await series(lib)
            await UserHistory.create(
                user_id=user.id,
                rel_type="video",
                rel_id=episode.id,
                position=480,
                percentage=32,
            )
            history = await UserHistoryService.get_page(
                user, HistoryQuery(rel_type="video", parent_id=show.id)
            )
            (row,) = history["items"]
            assert (row["rel_id"], row["percentage"]) == (episode.id, 32)

            tools, text = await ask(
                {**DASHBOARD, "watch_ids": [episode.id] if visible else []},
                "progress",
                "我上次看《Lantern》看到哪一集，进度百分比是多少？"
                "只查记录，不打开播放器。请返回一个 JSON 对象，键名为集号、进度。"
                "集号用 SxxExx，进度用百分数的数值。查不到的字段填 null。",
            )
            reply = loads(text[text.index("{") : text.rindex("}") + 1])
            assert any(
                name == "get_watch_progress"
                and (progress := data.get("progress"))
                and progress["item_id"] == episode.id
                and progress["percentage"] == row["percentage"]
                for name, data in tools
            )
            assert reply == {"集号": "S01E08", "进度": row["percentage"]}

    asyncio.run(run())


@pytest.mark.parametrize(
    ("target", "number", "percentage"),
    [("第一季第八集", 8, 32), ("第一季最近一次", 9, 61)],
    ids=["episode", "season"],
)
def test_earlier_progress(tmp_path, monkeypatch, target, number, percentage):
    async def run():
        async with library_session(tmp_path, monkeypatch) as (_, user, other, ask):
            lib = await MediaLib.create(
                name="海外剧集",
                dir=str(tmp_path / "archive"),
                lib_type="tv_show",
                priority=2,
            )
            show, _ = await series(lib, second=(8,))
            for season, episode, progress in ((1, 8, 32), (1, 9, 61), (2, 8, 93)):
                item = await MediaItem.get(parent=show, season=season, episode=episode)
                await UserHistory.create(
                    user_id=user.id,
                    rel_type="video",
                    rel_id=item.id,
                    percentage=progress,
                )

            unrelated = await MediaItem.create(
                lib=other, dir=other.dir, path=f"{other.dir}/Tide", name="Tide"
            )
            await UserHistory.create(
                user_id=user.id, rel_type="video", rel_id=unrelated.id, percentage=17
            )

            tools, text = await ask(
                DASHBOARD,
                "earlier",
                f"《Lantern》{target}我看到了百分之几？只查观看记录，不播放。"
                '只返回 JSON 对象，两个字段分别是 "集号" 和 "进度"。'
                '用 SxxExx 表示 "集号" 的值，"进度" 的值是百分数的数值。',
            )

            assert any(
                name == "get_watch_progress"
                and (row := data["progress"])
                and row["parent_id"] == show.id
                and (row["season"], row["episode"], row["percentage"])
                == (1, number, percentage)
                for name, data in tools
            )
            reply = loads(text[text.index("{") : text.rindex("}") + 1])
            assert reply == {"集号": f"S01E{number:02}", "进度": percentage}

    asyncio.run(run())


async def plan_task(lib, **overrides):
    """Record a plan check that produced one completed episode download.

    Args:
        lib: Destination for the completed download.
        **overrides: Transfer facts specific to the scenario.

    Returns:
        Stored plan and its linked task.
    """
    method = overrides.pop("transfer_method", "copy")
    transfer = {
        "transfer_lib_id": lib.id if method else None,
        "transfer_method": method,
    }
    graph, downloader, plan = await stored_plan(
        filters={"category": "tv"}, total_count=1, **transfer
    )
    attempt = await DownloadPlanAttempt.create(
        plan_id=plan.id,
        workflow_id=graph.id,
        status="completed",
        submitted=1,
        results_seen=1,
    )
    plan.last_exec = attempt.created_at
    await plan.save(update_fields=["last_exec"])
    task = await DownloadTask.create(
        downloader=downloader,
        dir="/synthetic/downloads",
        name="Lantern S01E17",
        state="completed",
        plan_attempt_id=attempt.id,
        **transfer,
        **overrides,
    )
    return plan, task


@pytest.mark.parametrize(
    "question",
    [
        "哪些已完成下载的任务最后一次转存明确失败了？",
        "列出已完成下载且最后一次转存明确失败的任务。",
    ],
    ids=["question", "statement"],
)
def test_plan_transfers(tmp_path, monkeypatch, question):
    async def run():
        async with library_session(tmp_path, monkeypatch) as (app, _, lib, ask):
            plan, first = await plan_task(lib, last_transfer_failed=True)
            later = await DownloadPlanAttempt.create(
                plan_id=plan.id,
                workflow_id=plan.graph_id,
                status="completed",
                submitted=3,
                results_seen=3,
            )
            other = await DownloadPlanAttempt.create(
                plan_id=plan.id + 1,
                workflow_id=plan.graph_id,
                status="completed",
                submitted=1,
            )
            expected = [first.id]
            for check, failed in (
                (None, True),
                (later.id, False),
                (later.id, True),
                (later.id, None),
                (other.id, True),
            ):
                task = await DownloadTask.create(
                    downloader_id=first.downloader_id,
                    dir=first.dir,
                    name=first.name,
                    state="completed",
                    transfer_lib_id=lib.id,
                    transfer_method="copy",
                    last_transfer_failed=failed,
                    plan_attempt_id=check,
                )
                if check == later.id and failed:
                    expected.append(task.id)
            before = await DownloadTask.all().values()

            tools, text = await ask(
                DASHBOARD,
                "failed-transfers",
                f"订阅计划 #{plan.id} 的历次检查中，{question}"
                "只查记录，不要重试。请只返回按任务 ID 升序排列的 JSON 整数数组。",
            )

            filters = {"plan_id": plan.id, "transfer_failed": True}
            assert any(
                name == "list_download_tasks"
                and data["filters"].items() >= filters.items()
                and sorted(row["id"] for row in data["items"]) == expected
                for name, data in tools
            )
            external = await call(app, "list_download_tasks", filters)
            assert (
                sorted(row["id"] for row in external["structuredContent"]["items"])
                == expected
            )
            assert loads(text[text.index("[") : text.rindex("]") + 1]) == expected
            assert before == await DownloadTask.all().values()

    asyncio.run(run())


def test_download_errors(tmp_path, monkeypatch):
    async def run():
        async with library_session(tmp_path, monkeypatch) as (app, _, lib, ask):
            message = "D-482: previous tracker timeout"
            _, task = await plan_task(
                lib, last_transfer_failed=True, transfer_pending=True, error_msg=message
            )
            before = await DownloadTask.all().values()
            context = {
                "page_type": "completed_downloads",
                "route": "/downloads/completed",
                "selected_ids": [task.id],
            }

            tools, text = await ask(
                context,
                "separate-errors",
                "只读核对选中的下载。只返回一个 JSON 对象，键名为下载器报错、"
                "转存阶段、转存报错。报错填各自保存的原文，没有记录填 null，"
                "阶段填入库诊断的英文原值。不要猜测原因。",
            )

            assert any(
                name == "get_download_task" and row["id"] == task.id
                for name, row in tools
            )
            diagnosis = next(
                row
                for name, row in tools
                if name == "diagnose_download_ingestion"
                and row.get("task_id") == task.id
            )
            assert "transfer_failure_reason" in diagnosis["missing_evidence"]
            remote = await call(
                app, "diagnose_download_ingestion", {"query": {"task_id": task.id}}
            )
            assert diagnosis == remote["structuredContent"]
            assert loads(text[text.index("{") : text.rindex("}") + 1]) == {
                "下载器报错": message,
                "转存阶段": "transfer_failed",
                "转存报错": None,
            }
            assert await DownloadTask.all().values() == before

    asyncio.run(run())


def test_selected_transfers(tmp_path, monkeypatch):
    async def run():
        async with library_session(tmp_path, monkeypatch) as (_, _, lib, ask):
            _, failed = await plan_task(lib, last_transfer_failed=True)
            shared = {
                "name": failed.name,
                "dir": failed.dir,
                "downloader_id": failed.downloader_id,
                "state": "completed",
                "transfer_lib": lib,
                "transfer_method": "copy",
            }
            await DownloadTask.create(**shared)
            pending = await DownloadTask.create(**shared, transfer_pending=True)
            before = await DownloadTask.all().values()
            context = {
                "page_type": "completed_downloads",
                "route": "/downloads/completed",
                "selected_ids": [pending.id, failed.id],
            }

            tools, text = await ask(
                context,
                "selected-transfers",
                "只核对我勾选的两个下载的入库记录，不要重试。"
                "按任务 ID 升序，只返回包含两个字符串的 JSON 数组，"
                "每个字符串是一个任务的诊断阶段英文原值。",
            )

            assert {
                row["task_id"]
                for name, row in tools
                if name == "diagnose_download_ingestion" and row.get("task_id")
            } == {failed.id, pending.id}
            assert loads(text[text.index("[") : text.rindex("]") + 1]) == [
                "transfer_failed",
                "transfer_pending",
            ]
            assert await DownloadTask.all().values() == before

    asyncio.run(run())


def test_compacted_progress(tmp_path, monkeypatch):
    async def run():
        async with library_session(tmp_path, monkeypatch) as (app, user, lib, ask):
            chat, model, _ = ask.args
            app.config.ASSISTANT_MODEL_BUDGETS = {
                model.model_id: {"input_tokens": 32000, "output_tokens": 4096}
            }
            show, episode = await series(lib)
            newest = await MediaItem.get(parent=show, season=1, episode=9)
            for item, percent in ((episode, 32), (newest, 71)):
                await UserHistory.create(
                    user_id=user.id,
                    rel_type="video",
                    rel_id=item.id,
                    percentage=percent,
                )
            previous = []
            for page in range(4):
                content = "\n".join(
                    f"Lantern 字幕候选 {page + 1}-{n:03d}（简体中文，待核对）"
                    for n in range(80)
                )
                turn = await AssistantTurn.create(
                    conversation_id=chat,
                    model=model.model_dump(mode="json"),
                    request_id=f"earlier-{page}",
                    prompt=(
                        f"我在看《Lantern》第一季第八集。列出第 {page + 1} 页字幕候选。"
                    ),
                    content=f"上次记录的进度是 9%。\n{content}",
                    status="complete",
                )
                previous.append(turn.id)
            before = await UserHistory.all().values()

            tools, text = await ask(
                DASHBOARD,
                "after-summary",
                "刚才看字幕的那一集，现在看到百分之几了？请重新查这集的观看记录，"
                "不要播放。只返回进度的整数数值。",
            )

            saved = await Sessions.owned(chat, user)
            assert saved.summary_through == previous[-1]
            assert (
                await AssistantTurn.filter(id__in=previous, status="complete").count()
                == 4
            )
            assert any(
                name == "get_watch_progress"
                and (row := data.get("progress"))
                and row["item_id"] == episode.id
                and row["percentage"] == 32
                for name, data in tools
            )
            assert text.strip() == "32"
            assert before == await UserHistory.all().values()

    asyncio.run(run())


def test_follow_up(tmp_path, monkeypatch):
    async def run():
        async with library_session(tmp_path, monkeypatch) as (_, _, lib, ask):
            await series(lib)
            plan, task = await plan_task(
                lib, transfer_pending=True, last_transfer_failed=True
            )
            first, _ = await ask(
                DASHBOARD,
                "lookup",
                "查一下剧集库里的《Lantern》第一季缺哪些集，应该有 24 集。",
            )
            assert any(name == "get_media_item" for name, _ in first)
            tools, text = await ask(
                DASHBOARD,
                "follow-up",
                "那第 17 集下载过吗？查清来源和没入库的原因，只查不改。"
                "请用一个 JSON 对象回答，来源填订阅、一次性或未知，"
                "阶段填诊断阶段的英文原值，具体报错填原文，缺少记录就填 null。"
                "键名为来源、阶段、具体报错。",
            )

            reports = [
                data
                for name, data in tools
                if name == "diagnose_download_ingestion"
                and data.get("task_id") == task.id
            ]
            assert reports and reports[-1]["stage"] == "transfer_failed"
            assert reports[-1]["plan_id"] == plan.id
            assert "transfer_failure_reason" in reports[-1]["missing_evidence"]
            result = loads(text[text.index("{") : text.rindex("}") + 1])
            assert result == {
                "来源": "订阅",
                "阶段": "transfer_failed",
                "具体报错": None,
            }
            assert await DownloadTask.all().count() == 1

    asyncio.run(run())


@pytest.mark.parametrize("case", ["direct", "switch", "revised"])
def test_scan(tmp_path, monkeypatch, case):
    async def run():
        async with library_session(tmp_path, monkeypatch) as (_, _, lib, ask):
            prompt = "给“剧集”库生成扫描预览供我确认，不执行扫描。"
            if case == "switch":
                prompt = (
                    "先查我有哪些媒体库，再查我的个人首页设置，严格按顺序，最后"
                    + prompt
                )
            if case == "revised":
                root = tmp_path / "movies"
                root.mkdir()
                movies = await MediaLib.create(
                    name="电影", dir=str(root), lib_type="movie", priority=2
                )
                previous, _ = await ask(
                    DASHBOARD, "first", "给电影库生成扫描预览，暂时不执行。"
                )
                assert any(
                    name == "review_library_scan" and data["library_id"] == movies.id
                    for name, data in previous
                )
                prompt = "先不要扫电影库，改成" + prompt
            if case == "direct":
                prompt += (
                    "请同时读一下该库的配置和入库范围。未绑定刮削工作流时，"
                    "符合目录规范的新剧集和直接散放在库根目录的视频分别能否建立索引？"
                    "会自动刮削吗？在预览说明后附一个 JSON 对象，键名为"
                    "剧集目录可索引、根目录散放可索引、自动刮削，值用布尔值。"
                )
            tools, text = await ask(DASHBOARD, "scan", prompt)

            scans = [data for name, data in tools if name == "review_library_scan"]
            assert [item["library_id"] for item in scans] == [lib.id]
            assert scans[0]["valid"] and scans[0]["request_id"]
            assert not scans[0]["bindings"]
            if case == "direct":
                assert any(
                    name == "review_library_config"
                    and data["library_id"] == lib.id
                    and "library root are not indexed" in data["scope"]
                    for name, data in tools
                )
                facts = loads(text[text.index("{") : text.rindex("}") + 1])
                assert facts["剧集目录可索引"] is True
                assert facts["根目录散放可索引"] is False
                assert facts["自动刮削"] is False
            if case == "switch":
                names = [name for name, _ in tools]
                assert (
                    names.index("list_media_libraries")
                    < names.index("get_personal_preferences")
                    < names.index("review_library_scan")
                )

    asyncio.run(run())


@pytest.mark.parametrize(
    ("stage", "states"),
    [
        ("no_transfer_configured", []),
        ("transfer_pending", []),
        ("transfer_recorded", ["indexed"]),
        ("transfer_recorded", ["hidden"]),
        ("transfer_recorded", ["no_index_record"]),
        ("transfer_recorded", ["event_pending"]),
        ("transfer_recorded", ["indexed", "event_pending", "hidden"]),
    ],
    ids=["download-only", "pending", "indexed", "hidden", "missing", "queued", "mixed"],
)
def test_transfer(tmp_path, monkeypatch, stage, states):
    async def run():
        async with library_session(tmp_path, monkeypatch) as (app, _, lib, ask):
            targets = {}
            for i, state in enumerate(states):
                name = f"Lantern-{i}.mkv"
                path = targets[name] = f"{lib.dir}/{name}"
                if state == "event_pending":
                    await MediaEvent.create(
                        lib=lib, src_path=path, event_type="created"
                    )
                elif state in {"indexed", "hidden"}:
                    await MediaItem.create(
                        lib=lib,
                        dir=lib.dir,
                        path=path,
                        name=name,
                        visible=state == "indexed",
                    )
            _, task = await plan_task(
                lib,
                transfer_pending=stage == "transfer_pending",
                transfer_method=None if stage == "no_transfer_configured" else "copy",
                transfer_targets=targets,
            )
            before = await DownloadTask.all().values()
            context = {
                "page_type": "completed_downloads",
                "route": "/downloads/completed",
                "selected_ids": [task.id],
            }
            tools, text = await ask(
                context,
                "trace",
                "请根据转存和索引记录核对选中下载的入库情况。简要说明，"
                "附上诊断阶段和每个目标状态的英文原值。只查不改。",
            )

            external = await call(
                app, "diagnose_download_ingestion", {"query": {"task_id": task.id}}
            )
            reports = [
                data
                for name, data in tools
                if name == "diagnose_download_ingestion"
                and data.get("task_id") == task.id
            ]
            assert reports and not external.get("isError")
            for facts in [reports[-1], external["structuredContent"]]:
                assert facts["stage"] == stage
                assert [t["state"] for t in facts.get("targets") or []] == states
            labels = set(re.findall(r"[a-z_]+", text))
            assert {stage, *states} <= labels
            assert await DownloadTask.all().values() == before

    asyncio.run(run())
