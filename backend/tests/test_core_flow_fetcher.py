"""Unit tests for workflow repository synchronization."""

import asyncio
import json
import logging
import sqlite3
import subprocess
import sys
from contextlib import asynccontextmanager, closing
from types import SimpleNamespace
from unittest.mock import Mock
from urllib.parse import quote

import git.cmd
import httpx
import pytest
from git import Actor, Git, Repo
from tortoise import connections

from app.core.config import KaloscopeConfig
from app.core.flow import fetcher
from app.models.flow import FlowRepository, FlowTemplate, RepositoryAdd
from app.models.network import HTTPProxy, ProxyProtocol, URLRule
from app.services.flow import FlowRepositoryService, FlowTemplateService
from app.utils.crypto import xor_encrypt
from tests.helpers import memory_db


def _template(revision=1, **fields):
    return {
        "name": "Fixture",
        "category": "schedule",
        "revision": revision,
        "definition": {"nodes": [], "edges": []},
    } | fields


@pytest.fixture
def workspace(tmp_path, monkeypatch, caplog):
    monkeypatch.setattr(KaloscopeConfig, "get_workspace", lambda _: str(tmp_path))
    monkeypatch.setattr(fetcher.logger, "propagate", True)
    caplog.set_level(logging.INFO, logger=fetcher.logger.name)
    return tmp_path


async def _repository(username, password):
    proxy = await HTTPProxy.create(
        name="Workflow mirror",
        protocol=ProxyProtocol.HTTP,
        host="proxy.example",
        port=8080,
        username=username,
        password=xor_encrypt(password) if password else None,
    )
    socks = await HTTPProxy.create(
        name="SOCKS", protocol=ProxyProtocol.SOCKS5, host="other.example", port=1080
    )
    await URLRule.create(pattern="https://*", priority=1, proxy=socks)
    await URLRule.create(pattern="https://repo.example/", priority=2, proxy=proxy)
    return await FlowRepository.create(
        repo_name="sample/templates",
        repo_url="https://repo.example/sample/templates.git",
    )


@pytest.mark.parametrize(
    ("username", "password", "auth"),
    [
        ("fixture-user", "fixture-pass", "fixture-user:fixture-pass@"),
        (
            "fixture@/user",
            "fixture:#% pass",
            "fixture%40%2Fuser:fixture%3A%23%25%20pass@",
        ),
        (None, None, ""),
    ],
)
def test_proxy_environment(workspace, monkeypatch, caplog, username, password, auth):
    pull = Mock()
    monkeypatch.setattr(fetcher, "_pull_origin", pull)

    async def run():
        async with memory_db():
            repo = await _repository(username, password)
            await fetcher.fetch_origin(repo)
            for value in (username, password):
                if value:
                    assert value not in caplog.text
                    assert quote(value, safe="") not in caplog.text
            url = f"http://{auth}proxy.example:8080"
            pull.assert_called_once_with(
                workspace / repo.repo_name, {"HTTP_PROXY": url, "HTTPS_PROXY": url}
            )
            assert "Workflow mirror" in caplog.text

            repo.repo_url = "https://unmatched.example/templates.git"
            await fetcher.fetch_origin(repo)
            assert pull.call_args.args[1] == {}

    asyncio.run(run())


@pytest.mark.parametrize("operation", ["clone", "pull"])
def test_git_failure(workspace, monkeypatch, caplog, capfd, operation):
    username, password = "trace@user", "trace:/ password"
    popen = git.cmd.safer_popen
    commands = []

    def run_git(command, **kwargs):
        if operation in command[1:]:
            commands.append(operation)
            script = (
                "import os, sys\n"
                "from urllib.parse import unquote\n"
                "proxy = os.environ['HTTPS_PROXY']\n"
                "print('trace: ' + proxy)\n"
                "print('fatal: ' + proxy, file=sys.stderr)\n"
                "print('fatal: ' + unquote(proxy), file=sys.stderr)\n"
                "sys.exit(37)"
            )
            command = [sys.executable, "-c", script]
        return popen(command, **kwargs)

    async def run():
        async with memory_db():
            repo = await _repository(username, password)
            previous = await FlowTemplate.create(
                repo=repo, path="old.json", **_template()
            )
            last_sync = repo.updated_at
            if operation == "pull":
                with Repo.init(workspace / repo.repo_name) as checkout:
                    checkout.create_remote("origin", repo.repo_url)
            monkeypatch.setattr(fetcher, "safer_popen", run_git)
            monkeypatch.setattr(Git, "GIT_PYTHON_TRACE", "full")
            caplog.set_level(logging.DEBUG, logger="git")
            await fetcher.fetch_origin(repo)
            await repo.refresh_from_db()
            await previous.refresh_from_db()
            assert previous.newest and repo.updated_at == last_sync

    asyncio.run(run())

    assert commands == [operation]
    console = capfd.readouterr()
    logs = "\n".join((caplog.text, console.out, console.err))
    for value in (username, password):
        assert value not in logs
        assert quote(value, safe="") not in logs
    assert any(
        record.levelno == logging.ERROR
        and operation in record.getMessage()
        and "sample/templates" in record.getMessage()
        and "exit code 37" in record.getMessage()
        for record in caplog.records
    )


def test_local_sync(workspace):
    async def run():
        source = workspace / "upstream"
        actor = Actor("Fixture", "fixture@example.test")
        async with memory_db():
            repo = await FlowRepository.create(
                repo_name="sample/templates", repo_url=str(source)
            )
            with Repo.init(source) as upstream:
                nested = source / "category"
                nested.mkdir()
                template = nested / "task.json"
                (source / "package.json").write_text('{"name":"unrelated"}')
                linked = None
                for revision in (-1, 1, 2, 1, None):
                    if revision is None:
                        template.unlink()
                    else:
                        template.write_text(json.dumps(_template(revision)))
                    upstream.git.add("-A")
                    upstream.index.commit(str(revision), author=actor, committer=actor)
                    await fetcher.fetch_origin(repo)
                    visible = await FlowTemplate.filter(
                        repo=repo, newest=True
                    ).values_list("revision", flat=True)
                    assert visible == ([] if revision is None else [revision])
                    assert (
                        await FlowRepository.get(id=repo.id)
                    ).updated_at == repo.updated_at
                    if linked is None:
                        first = await FlowTemplate.get(repo=repo, newest=True)
                        linked = await FlowTemplateService.reference_template(
                            first.id, "Linked workflow"
                        )
                assert await FlowTemplate.filter(repo=repo).count() == 3
                await linked.refresh_from_db()
                assert linked.tmpl_id == first.id and linked.draft == first.definition

    asyncio.run(run())


@pytest.mark.parametrize(
    "invalid",
    [
        b"\xff",
        b'{"name":',
        b'{"name":"no longer a template"}',
        json.dumps(_template(category="unknown")).encode(),
        json.dumps(_template(icon="not an encoded icon")).encode(),
    ],
    ids=["encoding", "json", "fields", "category", "icon"],
)
def test_invalid_snapshot(workspace, monkeypatch, caplog, invalid):
    monkeypatch.setattr(fetcher, "_pull_origin", Mock())

    async def run():
        async with memory_db():
            repo = await _repository(None, None)
            checkout = workspace / repo.repo_name
            checkout.mkdir(parents=True)
            task = checkout / "task.json"
            task.write_text(json.dumps(_template()))
            await fetcher.fetch_origin(repo)
            original = await FlowTemplate.get(repo=repo, newest=True)
            stamp = repo.updated_at

            (checkout / "new.json").write_text(
                json.dumps(_template(2, icon="data:image/webp;base64,eA=="))
            )
            task.write_bytes(invalid)
            await fetcher.fetch_origin(repo)

            await repo.refresh_from_db()
            assert repo.updated_at == stamp
            assert await FlowTemplate.filter(repo=repo).values_list("id", "newest") == [
                (original.id, True)
            ]
            assert not list((workspace / "icons").glob("*.webp"))
            assert any(
                r.levelno >= logging.WARNING
                and repo.repo_name in r.getMessage()
                and "task.json" in r.getMessage()
                for r in caplog.records
            )

    asyncio.run(run())


def test_publish_rollback(workspace, monkeypatch):
    monkeypatch.setattr(fetcher, "_pull_origin", Mock())

    async def run():
        async with memory_db():
            repo = await _repository(None, None)
            original = await FlowTemplate.create(
                repo=repo, path="old.json", **_template()
            )
            stamp = repo.updated_at
            checkout = workspace / repo.repo_name
            checkout.mkdir(parents=True)
            (checkout / "new.json").write_text(
                json.dumps(_template(icon="data:image/webp;base64,eA=="))
            )
            await connections.get("default").execute_script("""
                CREATE TRIGGER reject_new BEFORE INSERT ON flow_template
                BEGIN SELECT RAISE(ABORT, 'fixture rollback'); END;
            """)

            await fetcher.fetch_origin(repo)

            await repo.refresh_from_db()
            assert repo.updated_at == stamp
            assert await FlowTemplate.all().values_list("id", "newest") == [
                (original.id, True)
            ]
            assert not list((workspace / "icons").glob("*.webp"))

    asyncio.run(run())


def test_concurrent_sync(workspace, monkeypatch):
    async def run():
        events = []
        first_scan = asyncio.Event()
        second_waiting = asyncio.Event()
        release = asyncio.Event()
        lock = fetcher.repository_lock
        scan = fetcher.scan_directory

        @asynccontextmanager
        async def observed_lock(name):
            if first_scan.is_set():
                second_waiting.set()
            async with lock(name):
                yield

        def pull(path, _):
            revision = 2 if first_scan.is_set() else 1
            (path / "task.json").write_text(json.dumps(_template(revision)))
            events.append(f"pull {revision}")

        async def observe_scan(path, name):
            if not first_scan.is_set():
                first_scan.set()
                await release.wait()
            stamp = await scan(path, name)
            revision = (await FlowTemplate.get(repo_id=name, newest=True)).revision
            events.append(f"published {revision}")
            return stamp

        monkeypatch.setattr(fetcher, "repository_lock", observed_lock)
        monkeypatch.setattr(fetcher, "_pull_origin", pull)
        monkeypatch.setattr(fetcher, "scan_directory", observe_scan)
        async with memory_db(), asyncio.timeout(5), asyncio.TaskGroup() as tasks:
            repo = await _repository(None, None)
            tasks.create_task(fetcher.fetch_origin(repo))
            await first_scan.wait()
            tasks.create_task(
                fetcher.fetch_origin(await FlowRepository.get(id=repo.id))
            )
            await second_waiting.wait()
            release.set()
        assert events == ["pull 1", "published 1", "pull 2", "published 2"]

    asyncio.run(run())


def test_cancel_during_publication(workspace, monkeypatch):
    monkeypatch.setattr(fetcher, "_pull_origin", Mock())

    async def run():
        database = workspace / "catalog.sqlite"
        entered = asyncio.Event()
        release = asyncio.Event()
        bulk = FlowTemplate.bulk_create

        async def paused_bulk(*args, **kwargs):
            entered.set()
            await release.wait()
            return await bulk(*args, **kwargs)

        monkeypatch.setattr(FlowTemplate, "bulk_create", paused_bulk)
        async with memory_db(f"sqlite://{database}"), asyncio.timeout(5):
            repo = await _repository(None, None)
            await FlowTemplate.create(repo=repo, path="old.json", **_template())
            checkout = workspace / repo.repo_name
            checkout.mkdir(parents=True)
            (checkout / "new.json").write_text(
                json.dumps(_template(icon="data:image/webp;base64,eA=="))
            )
            with closing(sqlite3.connect(database)) as reader:

                def snapshot():
                    return reader.execute(
                        "SELECT path, r.updated_at FROM flow_template t "
                        "JOIN flow_repository r ON t.repo_id = r.repo_name WHERE newest"
                    ).fetchall()

                before = snapshot()
                task = asyncio.create_task(fetcher.fetch_origin(repo))
                await entered.wait()
                assert snapshot() == before
                task.cancel()
                await asyncio.sleep(0)
                release.set()
                with pytest.raises(asyncio.CancelledError):
                    await task
                after = snapshot()
            assert len(after) == 1 and after[0][0] == "new.json"
            assert after[0][1] != before[0][1]
            active = await FlowTemplate.get(repo=repo, newest=True)
            assert (workspace / active.icon).read_bytes() == b"x"

    asyncio.run(run())


def test_removed_registration(workspace, monkeypatch):
    pull = Mock()
    monkeypatch.setattr(fetcher, "_pull_origin", pull)

    async def run():
        async with memory_db():
            old = await _repository(None, None)
            await FlowRepositoryService.delete(old.id)
            replacement = await FlowRepository.create(
                repo_name=old.repo_name, repo_url=old.repo_url
            )
            await fetcher.fetch_origin(old)
            assert (await FlowRepository.get(id=replacement.id)).updated_at == (
                replacement.updated_at
            )
            pull.assert_not_called()

    asyncio.run(run())


def test_next_repository(workspace, monkeypatch, caplog):
    monkeypatch.setattr(fetcher, "_pull_origin", Mock())
    original_sleep = asyncio.sleep

    async def sleep(delay):
        if delay in (3600, 600):
            raise asyncio.CancelledError
        await original_sleep(0)

    monkeypatch.setattr(fetcher.asyncio, "sleep", sleep)

    async def run():
        async with memory_db():
            for name, content in (
                ("bad", b"\xff"),
                ("good", json.dumps(_template()).encode()),
            ):
                await FlowRepository.create(repo_name=name, repo_url=f"local/{name}")
                (workspace / name).mkdir()
                (workspace / name / "task.json").write_bytes(content)
            await fetcher.RepoFetcher(Mock()).interval()
            assert await FlowTemplate.filter(newest=True).values_list(
                "repo_id", flat=True
            ) == ["good"]
            assert any(
                r.levelno >= logging.WARNING and "bad" in r.getMessage()
                for r in caplog.records
            )

    asyncio.run(run())


def test_registration_time(workspace, monkeypatch):
    metadata = {
        "full_name": "sample/templates",
        "clone_url": "https://example.test/templates.git",
    }
    transport = httpx.MockTransport(lambda request: httpx.Response(200, json=metadata))
    pull = Mock(side_effect=OSError("fixture"))
    monkeypatch.setattr(fetcher, "_pull_origin", pull)

    async def run():
        async with memory_db(), httpx.AsyncClient(transport=transport) as client:
            monkeypatch.setattr(
                FlowRepositoryService, "app_ctx", lambda: SimpleNamespace(httpx=client)
            )
            add = RepositoryAdd(repo="sample/templates")
            repo = await FlowRepositoryService.add(add)
            assert (
                repo.updated_at is None
                and (await FlowRepository.get(id=repo.id)).updated_at is None
            )

            pull.side_effect = None
            (workspace / repo.repo_name / "task.json").write_text(
                json.dumps(_template())
            )
            await fetcher.fetch_origin(repo)
            stamp = repo.updated_at
            assert stamp is not None
            template = await FlowTemplate.get(repo=repo, newest=True)
            pull.side_effect = OSError("fixture")
            metadata["description"] = "Updated metadata"
            metadata["full_name"] = "Sample/Templates"
            again = await FlowRepositoryService.add(
                RepositoryAdd(repo="Sample/Templates")
            )
            assert again.id == repo.id and again.repo_description == "Updated metadata"
            assert (
                again.updated_at == stamp
                and (await FlowRepository.get(id=repo.id)).updated_at == stamp
            )
            assert (await FlowTemplate.get(repo=again, newest=True)).id == template.id

    asyncio.run(run())


@pytest.mark.parametrize("close_stderr", [False, True])
def test_sync_timeout(monkeypatch, close_stderr):
    spawned = []

    def start(command, **kwargs):
        child = git.cmd.safer_popen(command, **kwargs)
        spawned.append(child)
        return child

    monkeypatch.setattr(fetcher, "safer_popen", start)
    monkeypatch.setattr(Git, "GIT_PYTHON_GIT_EXECUTABLE", sys.executable)
    monkeypatch.setattr(fetcher, "_GIT_SYNC_TIMEOUT", 0.15)
    script = (
        "import os, time\n"
        + ("os.close(2)\n" if close_stderr else "")
        + "time.sleep(5)"
    )
    with pytest.raises(subprocess.TimeoutExpired):
        fetcher._run_git(["-c", script], {})
    assert spawned[0].poll() is not None
