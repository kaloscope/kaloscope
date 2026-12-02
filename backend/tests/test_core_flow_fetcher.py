"""Unit tests for workflow repository synchronization."""

import asyncio
import logging
import subprocess
import sys
from unittest.mock import Mock
from urllib.parse import quote

import git.cmd
import pytest
from git import Actor, Git, Repo

from app.core.config import KaloscopeConfig
from app.core.flow import fetcher
from app.models.flow import FlowRepository
from app.models.network import HTTPProxy, ProxyProtocol, URLRule
from app.utils.crypto import xor_encrypt
from tests.helpers import memory_db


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
            if operation == "pull":
                with Repo.init(workspace / repo.repo_name) as checkout:
                    checkout.create_remote("origin", repo.repo_url)
            monkeypatch.setattr(fetcher, "safer_popen", run_git)
            monkeypatch.setattr(Git, "GIT_PYTHON_TRACE", "full")
            caplog.set_level(logging.DEBUG, logger="git")
            await fetcher.fetch_origin(repo)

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
                for version in ("first", "second"):
                    (source / "readme.txt").write_text(version)
                    upstream.index.add(["readme.txt"])
                    upstream.index.commit(version, author=actor, committer=actor)
                    await fetcher.fetch_origin(repo)
                    assert (
                        workspace / repo.repo_name / "readme.txt"
                    ).read_text() == version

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
