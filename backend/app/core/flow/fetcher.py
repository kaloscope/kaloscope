import asyncio
import base64
import hashlib
import os
import signal
import subprocess
import uuid
from contextlib import ExitStack, suppress
from datetime import datetime
from fnmatch import fnmatch
from functools import cached_property
from itertools import batched
from multiprocessing.synchronize import Event, Lock
from pathlib import Path
from typing import Any

import aiofiles
from filelock import AsyncFileLock
from git import Git, GitCommandError, GitError, InvalidGitRepositoryError
from git.cmd import safer_popen
from git.repo import Repo
from sanic import Sanic
from sanic.log import Colors, logger
from sanic.request.form import File
from tortoise import timezone
from tortoise.exceptions import BaseORMException
from tortoise.transactions import in_transaction

from app.core.config import KaloscopeConfig
from app.core.constants import ENCODING
from app.core.network import build_proxy_url
from app.models.flow import FlowRepository, FlowTemplate, RepositoryTemplate
from app.models.network import ProxyProtocol, URLRule
from app.utils import json
from app.utils.asyncio import finish_before_cancel, write_in_thread

_GIT_SYNC_TIMEOUT = 30
"""The timeout for Git operations in seconds."""


class RepoFetcher:
    """The GitHub repository fetcher."""

    _REPO_FETCHER = "repo_fetcher"
    _INITIAL_SYNC_DELAY = 70

    def __init__(self, app: Sanic):
        """Initialize the repository fetcher.

        Args:
            app: The Sanic application instance.
        """
        self._app = app
        self._task = None
        # ensure that only one instance is running
        if self._fetcher_lock.acquire(block=False):
            try:
                if not self._fetcher_flag.is_set():
                    self._task = self._REPO_FETCHER
                    self._fetcher_flag.set()
            finally:
                self._fetcher_lock.release()

    @cached_property
    def _fetcher_lock(self) -> Lock:
        return self._app.shared_ctx.flow_lock

    @cached_property
    def _fetcher_flag(self) -> Event:
        return self._app.shared_ctx.repo_fetcher_flag

    async def start(self):
        """Start the repository fetcher."""
        if self._task:
            self._app.add_task(self.interval(), name=self._task)

    async def shutdown(self):
        """Shutdown the repository fetcher."""
        if self._task:
            self._fetcher_flag.clear()
            await self._app.cancel_task(self._task)

    async def interval(self):
        """Synchronize the flow repositories."""
        try:
            await asyncio.sleep(self._INITIAL_SYNC_DELAY)
            while True:
                try:
                    repositories = await FlowRepository.all()
                except Exception:
                    logger.error("Failed to list workflow repositories", exc_info=True)
                    await asyncio.sleep(600)
                    continue
                for repo in repositories:
                    try:
                        await fetch_origin(repo)
                    except Exception as error:
                        logger.error(
                            "Failed to synchronize workflow repository %s (%s)",
                            repo.repo_name,
                            type(error).__name__,
                        )
                await asyncio.sleep(3600)
        except asyncio.CancelledError:
            pass


async def _proxy_environment(repo: FlowRepository) -> dict[str, str]:
    """Build Git proxy environment variables for a workflow repository.

    Args:
        repo: Repository whose remote URL selects the proxy rule.

    Returns:
        A dict of proxy environment variables for Git, or an empty dict.
    """
    proxy_rules = (
        await URLRule.filter(
            http_proxy=True,
            proxy_id__not_isnull=True,
            proxy__protocol=ProxyProtocol.HTTP,
        )
        .select_related("proxy")
        .order_by("priority")
    )

    for rule in proxy_rules:
        pattern = p if (p := rule.pattern).endswith("*") else p + "*"
        if not fnmatch(repo.repo_url, pattern) or not rule.proxy:
            continue

        proxy = rule.proxy
        logger.info(
            "Using proxy %s for workflow repository %s", proxy.name, repo.repo_name
        )
        proxy_url = build_proxy_url(proxy)
        return {"HTTP_PROXY": proxy_url, "HTTPS_PROXY": proxy_url}

    return {}


def repository_lock(repo_name: str) -> AsyncFileLock:
    """Serialize checkout, publication and removal for the same repository.

    Args:
        repo_name: Repository name shared by scheduled and manual operations.

    Returns:
        A cross-worker lock outside the checkout.
    """
    key = hashlib.sha256(repo_name.encode(ENCODING)).hexdigest()
    return AsyncFileLock(
        Path(KaloscopeConfig.get_workspace("temp")) / f"flow_repo_{key}.lock",
        fallback_to_soft=False,
    )


async def fetch_origin(repo: FlowRepository) -> None:
    """Publish a repository catalog only after its checkout and scan succeed.

    Args:
        repo: Repository to synchronize.
    """
    operation = "prepare"
    try:
        async with repository_lock(repo.repo_name):
            if not await FlowRepository.exists(id=repo.id, repo_name=repo.repo_name):
                return
            repo_dir = Path(KaloscopeConfig.get_workspace("repositories"))
            repo_path = repo_dir / repo.repo_name
            repo_path.mkdir(parents=True, exist_ok=True)
            proxy_env = await _proxy_environment(repo)
            operation = "pull"
            try:
                await write_in_thread(_pull_origin, repo_path, proxy_env)
            except InvalidGitRepositoryError:
                operation = "clone"
                await write_in_thread(
                    _clone_origin, repo.repo_url, repo_path, proxy_env
                )
            operation = "scan"
            repo.updated_at = await finish_before_cancel(
                scan_directory(repo_path, repo.repo_name)
            )
            logger.info("Synchronized workflow repository %s", repo.repo_name)
    except (
        GitError,
        OSError,
        TemplateScanError,
        BaseORMException,
        subprocess.TimeoutExpired,
    ) as error:
        detail = type(error).__name__
        if isinstance(error, GitCommandError) and isinstance(error.status, int):
            detail = f"{detail}, exit code {error.status}"
        elif isinstance(error, subprocess.TimeoutExpired):
            detail = f"timeout after {error.timeout} seconds"
        elif isinstance(error, TemplateScanError):
            detail = str(error)
        logger.error(
            f"Failed to %s workflow repository {Colors.RED}%s{Colors.END} (%s)",
            operation,
            repo.repo_name,
            detail,
        )


def _run_git(
    args: list[str], proxy_env: dict[str, str], *, cwd: Path | None = None
) -> None:
    """Run a bounded Git command without capturing credential-bearing output.

    Git and its helpers can echo proxy credentials on either output stream.
    A private POSIX process group allows the timeout to stop remote helpers too.

    Args:
        args: Git subcommand and its arguments.
        proxy_env: Selected proxy variables to overlay on the child environment.
        cwd: Working tree for a pull, or `None` for a clone.

    Raises:
        GitCommandError: If Git returns a nonzero exit code.
        OSError: If the Git executable cannot be started.
        subprocess.TimeoutExpired: If the command exceeds the synchronization timeout.
    """
    command = [Git.GIT_PYTHON_GIT_EXECUTABLE or "git", *args]
    with safer_popen(
        command,
        cwd=cwd,
        env=os.environ | proxy_env,
        stdin=subprocess.DEVNULL,
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
        start_new_session=os.name == "posix",
    ) as process:
        try:
            status = process.wait(timeout=_GIT_SYNC_TIMEOUT)
        except subprocess.TimeoutExpired:
            if os.name == "posix":
                with suppress(ProcessLookupError):
                    os.killpg(process.pid, signal.SIGKILL)
            else:
                process.kill()
            raise
    if status:
        raise GitCommandError(command, status)


def _pull_origin(repo_path: Path, proxy_env: dict[str, str]) -> None:
    """Pull a repository with proxy settings and a bounded Git timeout.

    Args:
        repo_path: Existing local repository path.
        proxy_env: Git proxy environment variables.

    Raises:
        GitError: If the checkout is invalid or the pull fails.
        OSError: If the Git executable cannot be started.
        subprocess.TimeoutExpired: If the pull exceeds the synchronization timeout.
    """
    with Repo(repo_path) as repository:
        origin = repository.remotes.origin
        Git.check_unsafe_protocols(origin.url)
        _run_git(["pull", "--", origin.name], proxy_env, cwd=repo_path)


def _clone_origin(repo_url: str, repo_path: Path, proxy_env: dict[str, str]) -> None:
    """Clone a repository with proxy settings and a bounded Git timeout.

    Args:
        repo_url: Remote repository URL.
        repo_path: Local checkout destination.
        proxy_env: Git proxy environment variables.

    Raises:
        GitError: If the protocol is unsafe or the clone fails.
        OSError: If the Git executable cannot be started.
        subprocess.TimeoutExpired: If the clone exceeds the synchronization timeout.
    """
    Git.check_unsafe_protocols(repo_url)
    _run_git(["clone", "--", repo_url, str(repo_path)], proxy_env)


class TemplateScanError(ValueError):
    """Identify a failed catalog scan without including file contents."""


def _read_templates(
    path: Path, active_paths: set[str]
) -> dict[str, RepositoryTemplate]:
    """Read and validate the root and first directory level of a checkout.

    Args:
        path: Repository checkout.
        active_paths: Published paths that must still be valid templates when present.

    Returns:
        Templates keyed by their checkout-relative paths.

    Raises:
        TemplateScanError: If a directory or candidate cannot be read or validated.
    """
    root = path.resolve()
    entry = root
    templates = {}
    try:
        files = []
        for entry in root.iterdir():
            if entry.name == ".git":
                continue
            if entry.is_dir():
                if not entry.resolve(strict=True).is_relative_to(root):
                    raise ValueError("Directory outside checkout")
                files.extend(
                    f for f in entry.iterdir() if f.suffix == ".json" and not f.is_dir()
                )
            elif entry.suffix == ".json":
                files.append(entry)
        for entry in files:
            relative = str(entry.relative_to(root))
            if not entry.resolve(strict=True).is_relative_to(root):
                raise ValueError("File outside checkout")
            data = json.loads_jsonc(entry.read_text(encoding=ENCODING))
            if relative not in active_paths and not (
                isinstance(data, dict)
                and ("definition" in data or {"category", "revision"} <= data.keys())
            ):
                continue
            templates[relative] = RepositoryTemplate.model_validate(data)
    except (OSError, ValueError, RuntimeError) as error:
        raise TemplateScanError(
            f"{entry.relative_to(root)} ({type(error).__name__})"
        ) from error
    return templates


async def scan_directory(path: Path, repo: str) -> datetime:
    """Publish a complete template catalog and its synchronization time together.

    Args:
        path: Repository checkout held stable by the caller.
        repo: Registered repository name.

    Returns:
        The committed synchronization time.

    Raises:
        TemplateScanError: If the checkout is invalid or the repository was removed.
        OSError: If a template icon cannot be saved.
        BaseORMException: If the catalog cannot be published.
    """
    existing = {
        (row.path, row.revision): row
        for row in await FlowTemplate.filter(repo_id=repo).only(
            "id", "path", "revision", "icon", "newest"
        )
    }
    active_paths = {row.path for row in existing.values() if row.newest}
    candidates = await asyncio.to_thread(_read_templates, path, active_paths)
    keep = set()
    restore = []
    new = []
    with ExitStack() as cleanup:
        for relative, template in candidates.items():
            previous = existing.get((relative, template.revision))
            icon = previous.icon if previous else None
            if template.icon and (not previous or icon):
                icon = icon or f"icons/{uuid.uuid4().hex}.webp"
                target = Path(KaloscopeConfig.get_workspace("images")) / icon
                if not target.exists():
                    cleanup.callback(target.unlink, missing_ok=True)
                    await save_icon(template.icon, icon)
            if previous:
                keep.add(previous.id)
                if not previous.newest:
                    restore.append(previous.id)
            else:
                new.append(
                    FlowTemplate(
                        repo_id=repo,
                        path=relative,
                        icon=icon,
                        **template.model_dump(exclude={"icon"}),
                    )
                )
        retire = [
            row.id for row in existing.values() if row.newest and row.id not in keep
        ]
        async with in_transaction():
            stamp = timezone.now()
            if not await FlowRepository.filter(repo_name=repo).update(updated_at=stamp):
                raise TemplateScanError("Repository no longer exists")
            for newest, ids in ((False, retire), (True, restore)):
                for batch in batched(ids, 500, strict=False):
                    await FlowTemplate.filter(id__in=batch).update(newest=newest)
            if new:
                await FlowTemplate.bulk_create(new, batch_size=80)
        cleanup.pop_all()
    return stamp


async def save_icon(icon: Any, path: str | None = None) -> str | None:
    """Save icon file to the workspace.

    Args:
        icon: Uploaded icon file or a base64 encoded string.
        path: Relative path to the existing icon file, if any. `None` selects a new
            destination.

    Returns:
        Relative path to the saved icon file, or `None` if no icon is provided.
    """
    if icon is None:
        return None

    icon_bytes = None
    if isinstance(icon, str):
        # decode base64 encoded icon string
        b64str = icon.split(",")[1]
        icon_bytes = base64.b64decode(b64str)
    elif isinstance(icon, File):
        # get the body of the uploaded file
        icon_bytes = icon.body
    elif isinstance(icon, bytes):
        # if icon is already bytes, use it directly
        icon_bytes = icon

    if not icon_bytes:
        logger.error("No icon data provided.")
        return None

    # ensure the images directory exists
    images = Path(KaloscopeConfig.get_workspace("images"))
    (images / "icons").mkdir(parents=True, exist_ok=True)

    # generate a unique filename for the new icon
    if not path:
        path = f"icons/{uuid.uuid4().hex}.webp"

    # save the icon file if it doesn't exist
    icon = images / path
    if not icon.exists():
        async with aiofiles.open(icon, "wb") as f:
            await f.write(icon_bytes)

    return path
