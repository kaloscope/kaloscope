import asyncio
import base64
import os
import signal
import subprocess
import uuid
from contextlib import suppress
from fnmatch import fnmatch
from functools import cached_property
from multiprocessing.synchronize import Event, Lock
from pathlib import Path
from typing import Any

import aiofiles
from git import Git, GitCommandError, GitError, InvalidGitRepositoryError
from git.cmd import safer_popen
from git.repo import Repo
from sanic import Sanic
from sanic.log import Colors, logger
from sanic.request.form import File
from tortoise import timezone

from app.core.config import KaloscopeConfig
from app.core.constants import ENCODING
from app.core.network import build_proxy_url
from app.models.flow import FlowRepository, FlowTemplate
from app.models.network import ProxyProtocol, URLRule
from app.utils import json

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
                    for repo in repositories:
                        await fetch_origin(repo)

                    await asyncio.sleep(3600)
                except Exception:
                    logger.error(
                        "Failed to synchronize the repositories!", exc_info=True
                    )
                    # wait for 10 minutes before retrying
                    await asyncio.sleep(600)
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


async def fetch_origin(repo: FlowRepository):
    """Fetch the latest changes from the remote repository.

    Args:
        repo: Repository to synchronize.
    """
    repo_dir = Path(KaloscopeConfig.get_workspace("repositories"))
    repo_path = repo_dir / repo.repo_name
    repo_path.mkdir(parents=True, exist_ok=True)
    proxy_env = await _proxy_environment(repo)
    operation = "pull"
    try:
        try:
            # try to pull the latest changes from the remote repository
            await asyncio.to_thread(_pull_origin, repo_path, proxy_env)
            logger.info(
                f"Pulled latest changes for repository:{Colors.GREEN} %s{Colors.END}",
                repo_path,
            )
        except InvalidGitRepositoryError:
            # if the path is not a valid git repository, clone it
            operation = "clone"
            await asyncio.to_thread(_clone_origin, repo.repo_url, repo_path, proxy_env)
            logger.info(
                f"Cloned repository %s to: {Colors.GREEN}%s{Colors.END}",
                repo.repo_name,
                repo_path,
            )
    except (GitError, OSError, subprocess.TimeoutExpired) as error:
        detail = type(error).__name__
        if isinstance(error, GitCommandError) and isinstance(error.status, int):
            detail = f"{detail}, exit code {error.status}"
        elif isinstance(error, subprocess.TimeoutExpired):
            detail = f"timeout after {error.timeout} seconds"
        logger.error(
            f"Failed to %s workflow repository {Colors.RED}%s{Colors.END} (%s)",
            operation,
            repo.repo_name,
            detail,
        )

    # scan the directory for changes
    await scan_directory(repo_path, repo.repo_name)

    # update the last synchronized time
    repo.updated_at = timezone.now()
    await repo.save()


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


async def scan_directory(path: Path, repo: str):
    """Scan the directory for flow graph templates and update the database.

    Args:
        path: Path to the repository.
        repo: Name of the repository.
    """
    # update the newest flag for all templates in the repository
    await FlowTemplate.filter(repo_id=repo).update(newest=False)

    # find all JSON files in the repository
    existing_ids = []
    for file in [*path.glob("*.json"), *path.glob("*/*.json")]:
        # read and parse the JSON file
        async with aiofiles.open(file, "rb") as f:
            data = json.try_loads((await f.read()).decode(ENCODING), with_comments=True)

        # validate the template
        if not isinstance(data, dict):
            continue
        name = data.get("name")
        category = data.get("category")
        revision = data.get("revision")
        definition = data.get("definition")
        if not name or not category or not revision or not definition:
            continue

        tmpl_path = str(file.relative_to(path))
        tmpl = await FlowTemplate.get_or_none(
            repo_id=repo, path=tmpl_path, revision=revision
        )
        if not tmpl:
            # create a new template
            await FlowTemplate.create(
                repo_id=repo,
                path=tmpl_path,
                name=name,
                icon=await save_icon(data.get("icon")),
                description=data.get("description"),
                category=category,
                revision=revision,
                definition=definition,
                newest=True,
            )
        else:
            # collect the IDs of existing templates
            if tmpl.icon:
                await save_icon(data.get("icon"), tmpl.icon)
            existing_ids.append(tmpl.id)

    if existing_ids:
        # update the newest flag for existing templates
        await FlowTemplate.filter(id__in=existing_ids).update(newest=True)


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
