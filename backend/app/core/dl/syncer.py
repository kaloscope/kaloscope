import asyncio
import errno
import hashlib
import mimetypes
import os
import re
from collections import Counter
from datetime import datetime, timedelta
from functools import cached_property
from multiprocessing.managers import DictProxy
from multiprocessing.synchronize import Event
from pathlib import Path
from typing import Any, cast

from filelock import AsyncFileLock, FileLock
from filelock import Timeout as LockTimeout
from sanic import Sanic, SanicException
from sanic.log import logger
from tortoise import timezone
from tortoise.expressions import F, Q, RawSQL, Subquery
from tortoise.functions import Lower
from tortoise.queryset import QuerySet
from tortoise.transactions import in_transaction

from app.core.config import KaloscopeConfig
from app.core.dl.config import decrypt_config, load_driver
from app.core.dl.driver import (
    DownloadAction,
    DownloaderDriver,
    DownloadIdentity,
    DownloadRequest,
    DownloadSource,
)
from app.core.dl.openlist import OpenListDriver
from app.core.dl.openlist.puller import (
    owns_local_transfer,
    recover_local_transfer,
    transfer_local_file,
)
from app.core.dl.rpc import RpcClient, RpcDriver
from app.core.dl.transfer_failures import TransferFailures
from app.core.flow.engine import FlowEngine
from app.core.media.coordination import library_lock
from app.core.notifications import Notifications, NotificationTemplate
from app.core.renderer import is_template, render
from app.models.base import TortoiseModel
from app.models.download import (
    Downloader,
    DownloadPlan,
    DownloadPlanAttempt,
    DownloadPlanDispatch,
    DownloadPlanHistory,
    DownloadPlanReplacement,
    DownloadState,
    DownloadTask,
    OfflineDownloadErrorKind,
    OfflineDownloadJob,
    TransferErrorKind,
    TransferMethod,
)
from app.models.flow import GraphState
from app.models.media import LibType, MediaLib
from app.services.subscription_choices import matches_release_rule
from app.utils.bittorrent import MagnetLink, standardize_magnet
from app.utils.extractor import (
    extract_episode,
    extract_season,
    extract_title,
    extract_year,
)

type _DownloadCommand = tuple[DownloadAction, DownloadState, bool]

_SYNC_STATES = (
    DownloadState.PAUSED,
    DownloadState.DOWNLOADING,
    DownloadState.SUBMITTING,
    DownloadState.SUBMIT_UNKNOWN,
    DownloadState.REMOTE,
    DownloadState.SETTLING,
    DownloadState.PULLING,
    DownloadState.VERIFYING,
)


def notify_download_changes():
    """Wake download synchronization after task changes have committed.

    Standalone callers defer recovery until download synchronization starts.
    """
    try:
        shared = getattr(Sanic.get_app(), "shared_ctx", None)
    except SanicException:
        return
    requested = getattr(shared, "dl_sync_requested", None)
    if requested is not None:
        requested.set()


def submission_lock(job_uuid: str) -> FileLock:
    """Create a native file lock for submission and recovery.

    Operating system releases the lock when the submitting process exits.
    All application workers use the same job-scoped path in `workspace/temp`.

    Args:
        job_uuid: Offline job UUID shared by submission and recovery.

    Returns:
        A native file lock acquired without waiting for the job.
    """
    name = hashlib.sha256(job_uuid.encode()).hexdigest()
    return FileLock(
        Path(KaloscopeConfig.get_workspace("temp")) / f"openlist_{name}.lock",
        blocking=False,
        fallback_to_soft=False,
    )


class DLSyncer:
    """Synchronize download tasks from the process owning shared state."""

    _DL_SYNCER = "dl_syncer"

    def __init__(self, app: Sanic):
        """Initialize the download task synchronizer.

        Args:
            app: The Sanic application instance.
        """
        self._app = app
        self._plan_checks: set[asyncio.Task] = set()
        self._last_sync_tasks = datetime.now()
        self._last_check_plans = datetime.now()
        self._drivers: dict[int, tuple[str, DownloaderDriver]] = {}

    @cached_property
    def _sync_fast(self) -> Event:
        """Get shared fast-synchronization flag.

        Returns:
            Process-shared fast-mode flag.
        """
        return self._app.shared_ctx.dl_sync_fast

    @cached_property
    def _sync_requested(self) -> Event:
        """Get shared notification for committed download changes.

        Returns:
            Process-shared synchronization request flag.
        """
        return self._app.shared_ctx.dl_sync_requested

    @cached_property
    def _task_actions(self) -> DictProxy[int, _DownloadCommand]:
        """Get shared pending task-action mapping.

        Returns:
            Process-shared commands keyed by local task ID.
        """
        return self._app.shared_ctx.dl_task_actions

    def accelerate(self):
        """Accelerate the download synchronizer."""
        self._sync_fast.set()

    def decelerate(self):
        """Decelerate the download synchronizer."""
        self._sync_fast.clear()

    def publish(
        self,
        task_id: int,
        action: DownloadAction,
        state: DownloadState,
        *,
        local: bool = False,
    ):
        """Publish a task action and wake the synchronizer owner.

        Args:
            task_id: Local download task ID.
            action: Requested driver action.
            state: Task state observed by the publisher.
            local: Whether task deletion includes local files. Defaults to `False`.
        """
        self._task_actions[task_id] = (action, state, local)
        self._sync_requested.set()

    async def start(self):
        """Start a worker that waits for exclusive download synchronization."""
        self._app.add_task(self._run_as_owner(), name=self._DL_SYNCER)

    async def shutdown(self):
        """Stop this worker's synchronization or its pending takeover."""
        await self._app.cancel_task(self._DL_SYNCER)

    async def _run_as_owner(self):
        """Hold the workspace lock through synchronization and driver cleanup.

        Waiting workers take over after a graceful reload or process exit.
        Each takeover scans durable pending first checks on its first iteration.
        """
        lock = AsyncFileLock(
            Path(KaloscopeConfig.get_workspace("temp")) / "download_syncer.lock",
            poll_interval=1,
            fallback_to_soft=False,
        )
        async with lock:
            try:
                await self.interval()
            finally:
                checks = list(self._plan_checks)
                try:
                    if checks:
                        await asyncio.wait(
                            checks, timeout=self._app.config.GRACEFUL_SHUTDOWN_TIMEOUT
                        )
                finally:
                    for task in checks:
                        task.cancel()
                    await asyncio.gather(*checks, return_exceptions=True)
                    await self._close_drivers()

    async def _driver_for(self, downloader: Downloader) -> DownloaderDriver:
        """Get a driver cached for the current encrypted configuration.

        Args:
            downloader: Persisted downloader definition.

        Returns:
            Reusable driver for `downloader`.
        """
        cached = self._drivers.get(downloader.id)
        if cached is not None and cached[0] == downloader.config:
            return cached[1]
        if cached is not None:
            await self._close_drivers({downloader.id})
        driver = load_driver(decrypt_config(downloader.config))
        self._drivers[downloader.id] = (downloader.config, driver)
        return driver

    async def _close_drivers(self, downloader_ids: set[int] | None = None):
        """Close cached drivers that are no longer needed.

        Args:
            downloader_ids: Downloader IDs to close, or `None` for all drivers.
        """
        ids = set(self._drivers) if downloader_ids is None else downloader_ids
        drivers = [
            self._drivers.pop(downloader_id)[1]
            for downloader_id in ids
            if downloader_id in self._drivers
        ]
        results = await asyncio.gather(
            *(driver.close() for driver in drivers), return_exceptions=True
        )
        if any(isinstance(result, BaseException) for result in results):
            logger.warning("Failed to close one or more downloader drivers")

    async def _consume_actions(self) -> bool:
        """Consume task actions published by request-handling processes.

        Returns:
            `True` when at least one valid action was processed.
        """
        processed = False
        commands = {
            task_id: self._task_actions.get(task_id)
            for task_id in list(self._task_actions.keys())
        }
        pending = await OfflineDownloadJob.filter(
            delete_due_at__lte=timezone.now()
        ).select_related("download")
        pending_ids = {job.download_id for job in pending}
        for job in pending:
            commands[job.download_id] = (
                DownloadAction.DELETE,
                job.download.state,
                job.delete_local,
            )
        for task_id, command in commands.items():
            if command is None:
                continue
            published = self._task_actions.get(task_id)
            try:
                action, expected_state, local = command
                task = await (
                    DownloadTask.filter(id=task_id).select_related("downloader").first()
                )
                # reject commands whose publisher observed a stale task state
                if task is None:
                    continue
                if task_id in pending_ids:
                    expected_state = task.state
                if task.state is not expected_state:
                    continue
                driver = await self._driver_for(task.downloader)
                identity = DownloadIdentity.from_task(task)
                state = None
                if action is DownloadAction.PAUSE:
                    state = await driver.pause(identity)
                elif action is DownloadAction.RESUME:
                    state = await driver.resume(identity)
                elif action is DownloadAction.CANCEL:
                    await driver.cancel(identity)
                elif action is DownloadAction.RETRY:
                    state = await driver.retry(identity)
                elif action is DownloadAction.DELETE:
                    if task.state is DownloadState.SUBMITTING:
                        # retain the durable request until submission or recovery ends
                        processed = True
                        continue
                    capabilities = await driver.capabilities(identity, task.state)
                    if DownloadAction.DELETE not in capabilities:
                        continue
                    delete_state = expected_state
                    if expected_state is DownloadState.PULLING:
                        delete_state = DownloadState.PAUSED
                        updated = await DownloadTask.filter(
                            id=task_id, state=expected_state
                        ).update(state=delete_state)
                        if not updated:
                            continue
                    if DownloadAction.CANCEL in capabilities:
                        await driver.cancel(identity)
                    await driver.delete(identity, local=local)
                    await DownloadTask.filter(id=task_id, state=delete_state).delete()
                    processed = True
                    continue
                processed = True
                if state is not None:
                    values: dict[str, object] = {"state": state}
                    if action in {
                        DownloadAction.PAUSE,
                        DownloadAction.RESUME,
                        DownloadAction.RETRY,
                    }:
                        values["dl_speed"] = 0
                    if action is DownloadAction.RETRY:
                        values["error_msg"] = None
                        if state is DownloadState.REMOTE:
                            values["raw_state"] = None
                            values["percentage"] = 0
                        async with in_transaction() as connection:
                            updated = await (
                                DownloadTask.filter(id=task_id, state=expected_state)
                                .using_db(connection)
                                .update(**values)
                            )
                            if updated:
                                await (
                                    OfflineDownloadJob.filter(download_id=task_id)
                                    .using_db(connection)
                                    .update(
                                        next_poll_at=None,
                                        retry_count=0,
                                        last_error_kind=None,
                                    )
                                )
                    else:
                        await DownloadTask.filter(
                            id=task_id, state=expected_state
                        ).update(**values)
            except Exception:
                if task_id in pending_ids:
                    await OfflineDownloadJob.filter(download_id=task_id).update(
                        delete_due_at=timezone.now() + timedelta(seconds=30)
                    )
                logger.error("Failed to process download task action", exc_info=True)
            finally:
                if self._task_actions.get(task_id) == published:
                    self._task_actions.pop(task_id, None)
        return processed

    async def _next_deletion(self) -> datetime | None:
        """Read the earliest durable deletion deadline after processing actions.

        Returns:
            Next deletion deadline, or `None` when no deletion is pending.
        """
        job = await (
            OfflineDownloadJob.filter(delete_due_at__not_isnull=True)
            .order_by("delete_due_at")
            .only("delete_due_at")
            .first()
        )
        return job.delete_due_at if job is not None else None

    async def _has_pending_tasks(self) -> bool:
        """Check whether synchronization or a durable retry still needs polling.

        Returns:
            `True` for active downloads, unfinished transfers, or pending completion
            and cleanup work, including retries with future deadlines.
        """
        return await DownloadTask.filter(
            Q(state__in=_SYNC_STATES)
            | Q(
                Q(transfer_pending=True)
                | Q(offline_job__completion_due_at__not_isnull=True)
                | Q(offline_job__next_poll_at__not_isnull=True)
                | Q(
                    offline_job__last_error_kind=OfflineDownloadErrorKind.CLEANUP_FAILED
                ),
                state=DownloadState.COMPLETED,
            )
        ).exists()

    async def interval(self):
        """Synchronize pending downloads and skip database polling while idle.

        Recover once on startup and after notifications. Retain deletion deadlines
        in memory, and keep hourly download plans independent of idle downloads.
        """
        slow_mode = 30
        refresh = True
        has_tasks = False
        next_deletion = None
        while True:
            now = datetime.now()
            try:
                # clear before reading so concurrent committed changes remain visible
                if self._sync_requested.is_set():
                    self._sync_requested.clear()
                    refresh = True
                check_new_plans = refresh
                processed_action = False
                if refresh or (
                    next_deletion is not None and next_deletion <= timezone.now()
                ):
                    processed_action = await self._consume_actions()
                    next_deletion = await self._next_deletion()
                seconds = (now - self._last_sync_tasks).total_seconds()
                if (
                    refresh
                    or processed_action
                    or (
                        has_tasks and (self._sync_fast.is_set() or seconds >= slow_mode)
                    )
                ):
                    # resume local transfers without requiring a remote task or driver
                    await _resume_transfers()

                    # synchronize the download tasks in batch by downloader
                    cleanup_due = Q(
                        state=DownloadState.COMPLETED,
                        offline_job__next_poll_at__lte=timezone.now(),
                    ) | Q(
                        state=DownloadState.COMPLETED,
                        offline_job__last_error_kind=(
                            OfflineDownloadErrorKind.CLEANUP_FAILED
                        ),
                        offline_job__next_poll_at=None,
                    )
                    all = await DownloadTask.filter(
                        Q(state__in=_SYNC_STATES)
                        | cleanup_due
                        | Q(
                            state=DownloadState.COMPLETED,
                            offline_job__completion_due_at__lte=timezone.now(),
                        )
                    )
                    grouped: dict[int, list[DownloadTask]] = {}
                    for task in all:
                        grouped.setdefault(task.downloader_id, []).append(task)
                    for downloader_id, tasks in grouped.items():
                        try:
                            downloader = await Downloader.get(id=downloader_id)
                            driver = await self._driver_for(downloader)
                            await sync_tasks(tasks, driver)
                        except Exception:
                            logger.error(
                                "Failed to synchronize downloader: %s",
                                downloader_id,
                                exc_info=True,
                            )
                    await self._close_drivers(set(self._drivers) - set(grouped))
                    has_tasks = await self._has_pending_tasks()
                    if not has_tasks:
                        await self._close_drivers()
                    self._last_sync_tasks = now
                    refresh = False

                # check the download plans every hour
                hourly = now - self._last_check_plans >= timedelta(hours=1)
                if hourly or check_new_plans:
                    if hourly:
                        self._last_check_plans = now
                    task = self._app.add_task(
                        check_download_plans(first_only=not hourly)
                    )
                    if task is not None:
                        self._plan_checks.add(task)
                        task.add_done_callback(self._plan_checks.discard)

                await asyncio.sleep(1)
            except asyncio.CancelledError:
                break
            except Exception:
                logger.error("Failed to synchronize the download tasks!", exc_info=True)
                refresh = True
                self._last_sync_tasks = now
                await asyncio.sleep(1)


async def sync_tasks(
    tasks: list[DownloadTask],
    driver: DownloaderDriver,
):
    """Synchronize the download tasks with the specified downloader.

    Args:
        tasks: Download tasks.
        driver: Downloader driver.
    """
    if isinstance(driver, RpcDriver):
        await _sync_rpc_tasks(driver, tasks)
    else:
        identities = tuple(DownloadIdentity.from_task(task) for task in tasks)
        snapshots = await driver.sync(identities)
        indexed = {task.id: task for task in tasks}
        for snapshot in snapshots:
            if snapshot.identity.task_id is None:
                continue
            task = indexed.get(snapshot.identity.task_id)
            if task is None:
                continue
            if snapshot.state is DownloadState.ERROR:
                await Notifications.send(
                    NotificationTemplate.DOWNLOAD_FAILED,
                    name=task.name,
                    error=snapshot.error or task.error_msg or "",
                )
                continue
            if snapshot.state is not DownloadState.COMPLETED:
                continue
            if isinstance(driver, OpenListDriver):
                continue
            await Notifications.send(
                NotificationTemplate.DOWNLOAD_COMPLETED, name=task.name
            )
            files = list(snapshot.files) if snapshot.files is not None else task.files
            try:
                await transfer_files(task, files)
            except Exception:
                logger.error(
                    "Failed to transfer files for task: %s", task.id, exc_info=True
                )
        if isinstance(driver, OpenListDriver):
            await _complete_openlist_tasks([task.id for task in tasks])


async def _complete_openlist_tasks(task_ids: list[int]):
    """Retry OpenList transfers before acknowledging completion or notifying users.

    Args:
        task_ids: Tasks selected for this synchronization cycle.
    """
    jobs = await OfflineDownloadJob.filter(
        download_id__in=task_ids,
        download__state=DownloadState.COMPLETED,
        completion_due_at__lte=timezone.now(),
        delete_due_at=None,
    ).select_related("download")
    for job in jobs:
        task = job.download
        try:
            if not await transfer_files(task, task.files, job_id=job.job_uuid):
                raise RuntimeError("Media library transfer is incomplete")

            # commit the notification and acknowledgement together after file transfer
            async with in_transaction() as connection:
                updated = await (
                    OfflineDownloadJob.filter(
                        id=job.id, completion_due_at=job.completion_due_at
                    )
                    .using_db(connection)
                    .update(completion_due_at=None)
                )
                if updated:
                    await (
                        DownloadTask.filter(id=task.id)
                        .using_db(connection)
                        .update(error_msg=None)
                    )
                    await Notifications.send(
                        NotificationTemplate.DOWNLOAD_COMPLETED, name=task.name
                    )
        except Exception:
            async with in_transaction() as connection:
                await (
                    OfflineDownloadJob.filter(id=job.id)
                    .using_db(connection)
                    .update(completion_due_at=timezone.now() + timedelta(seconds=30))
                )
                await (
                    DownloadTask.filter(id=task.id)
                    .using_db(connection)
                    .update(error_msg="OpenList completion processing failed")
                )
            logger.error("Failed to complete OpenList task: %s", task.id, exc_info=True)


async def _resume_transfers():
    """Resume saved RPC transfers without repeating completion notifications.

    Retry failed, incomplete, or cancelled transfers without remote task data.
    """
    tasks = await DownloadTask.filter(
        state=DownloadState.COMPLETED, transfer_pending=True
    )
    for task in tasks:
        try:
            if await transfer_files(task, task.files):
                await DownloadTask.filter(id=task.id).update(transfer_pending=False)
        except Exception:
            logger.error(
                "Failed to resume transfer for task: %s", task.id, exc_info=True
            )


async def _sync_rpc_tasks(driver: RpcDriver, tasks: list[DownloadTask]):
    """Synchronize tasks through a local HTTP/RPC downloader.

    Save completion with pending transfers so retries survive remote task removal.
    Keep known files when a response omits a usable file list.

    Args:
        driver: Configured RPC downloader driver.
        tasks: Local tasks assigned to `driver`.
    """
    client = driver.client
    variables = {
        "ids": [t.unique_id for t in tasks if t.unique_id],
        "hashes": [t.info_hash for t in tasks if t.info_hash],
        "hashes_v2": [t.info_hash_v2 for t in tasks if t.info_hash_v2],
    }
    result = await client.call("list", variables)
    if not isinstance(result, list):
        return

    # map each remote item by every available identity
    matched: dict[tuple[str, str], dict] = {}
    for item in cast(list, result):
        if isinstance(item, dict):
            identity = DownloadIdentity(
                remote_id=str(item.get("unique_id") or "") or None,
                info_hash=str(item.get("info_hash") or "") or None,
                info_hash_v2=str(item.get("info_hash_v2") or "") or None,
            )
            for key in identity.match_keys:
                matched[key] = item

    # update the download tasks
    for task in tasks:
        identity = DownloadIdentity.from_task(task)
        item = next(
            (matched[key] for key in identity.match_keys if key in matched),
            None,
        )

        # fall back to `details` if the task is absent from `list`
        from_list = item is not None
        if not from_list and "details" in driver.config.methods:
            try:
                item = await resolve_details(client, identity.rpc_variables)
            except Exception:
                logger.error(
                    "Failed to resolve download task details: %s",
                    task.id,
                    exc_info=True,
                )
                continue

        # continue the loop if the task is not matched
        if not item:
            await DownloadTask.filter(id=task.id).update(
                up_speed=0 if task.up_speed is not None else None,
                dl_speed=0 if task.dl_speed is not None else None,
            )
            continue

        # prefer an explicit state over download speed
        state = task.state
        remote_state = item.get("state")
        explicit_state = remote_state in {
            DownloadState.DOWNLOADING,
            DownloadState.PAUSED,
            DownloadState.COMPLETED,
            DownloadState.ERROR,
        }
        if explicit_state:
            state = DownloadState(remote_state)
        up_speed = int(item.get("up_speed", task.up_speed) or 0)
        dl_speed = int(item.get("dl_speed", task.dl_speed) or 0)
        if explicit_state and state in {DownloadState.PAUSED, DownloadState.ERROR}:
            up_speed = dl_speed = 0
        if (
            not explicit_state
            and state == DownloadState.PAUSED
            and task.dl_speed == 0
            and dl_speed > 0
        ):
            state = DownloadState.DOWNLOADING

        # update the state to `ERROR` when the state or message reports a failure
        name = str(item.get("name") or task.name)
        raw_state = str(item.get("raw_state") or task.raw_state)
        error_msg = str(item.get("error_msg") or "")
        if (
            error_msg
            or raw_state.lower() == "error"
            or (explicit_state and state == DownloadState.ERROR)
        ):
            state = DownloadState.ERROR
            up_speed = 0
            dl_speed = 0
            await Notifications.send(
                NotificationTemplate.DOWNLOAD_FAILED, name=name, error=error_msg
            )

        # infer completion from progress only when no explicit state is available
        percentage = float(item.get("percentage", 0.0))
        total_size = int(item.get("total_size", task.total_size) or 0)
        completed_size = int(item.get("completed_size", task.completed_size) or 0)
        completed_at = None
        if not percentage:
            percentage = completed_size / total_size * 100 if total_size else 0.0
        if (explicit_state and state == DownloadState.COMPLETED) or (
            not explicit_state and percentage >= 100
        ):
            percentage = 100.0
            dl_speed = 0
            completed_at = timezone.now()
            state = DownloadState.COMPLETED

        # fetch missing files only for tasks returned by `list`
        files = item.get("files")
        try:
            if from_list and files is None and "details" in driver.config.methods:
                result = await client.call("details", identity.rpc_variables)
                if isinstance(result, dict):
                    files = result.get("files")
            if isinstance(files, list):
                files = [str(file) for file in files if file]
                if files:
                    files = await asyncio.to_thread(_relative_files, task.dir, files)
        except Exception:
            logger.error(
                "Failed to collect download task files: %s", task.id, exc_info=True
            )
            continue

        # keep stored files and transfer inputs consistent
        files = files if isinstance(files, list) else task.files
        transfer_pending = (
            state == DownloadState.COMPLETED
            and task.transfer_lib_id is not None
            and bool(files)
        )
        if completed_at is not None:
            await Notifications.send(NotificationTemplate.DOWNLOAD_COMPLETED, name=name)

        # update the download task
        unique_id = str(item.get("unique_id") or task.unique_id or "")
        await DownloadTask.filter(id=task.id).update(
            name=name,
            unique_id=unique_id,
            raw_state=raw_state,
            files=files,
            state=state,
            error_msg=error_msg,
            up_speed=up_speed,
            dl_speed=dl_speed,
            percentage=percentage,
            total_size=total_size,
            completed_size=completed_size,
            completed_at=completed_at,
            transfer_pending=transfer_pending,
        )

        # transfer files to media library after completion
        if state == DownloadState.COMPLETED:
            try:
                transferred = await transfer_files(task, files)
                if transfer_pending and transferred:
                    await DownloadTask.filter(id=task.id).update(transfer_pending=False)
            except Exception:
                logger.error(
                    "Failed to transfer files for task: %s",
                    task.id,
                    exc_info=True,
                )


def _relative_files(directory: str, files: list[str]) -> list[str]:
    """Convert absolute RPC file paths to download-relative paths.

    Resolve symbolic links when the original directory prefix does not match.

    Args:
        directory: Configured download directory.
        files: Relative or absolute file paths returned by the downloader.

    Raises:
        ValueError: If an absolute file path is outside the download directory.

    Returns:
        File paths relative to the configured download directory.
    """
    root = Path(directory)
    resolved_root = None
    relative = []
    for file in files:
        if not file:
            continue
        path = Path(str(file))
        if path.is_absolute():
            try:
                path = path.relative_to(root)
            except ValueError:
                if resolved_root is None:
                    resolved_root = root.resolve()
                path = path.resolve().relative_to(resolved_root)
        relative.append(str(path))
    return relative


async def resolve_details(client: RpcClient, unique: dict) -> dict | None:
    """Resolve the details of a download task.

    Args:
        client: Downloader RPC client.
        unique: Unique identifier of the download task.

    Returns:
        Resolved task details, or `None` if they are unavailable.
    """
    result = await client.call("details", unique)
    if not isinstance(result, dict):
        return None

    metadata, gid = _followed_by(result)
    if not metadata:
        return result
    if gid:
        result = await client.call("details", {"id": gid})
        if isinstance(result, dict):
            return result
    return None


def _followed_by(result: dict) -> tuple[bool, str | None]:
    """Extract the followed-by GID from an aria2 task result.

    When a magnet link or info-hash is added to aria2, it first creates a
    metadata-fetching task whose `files` contains a single `[METADATA]`
    placeholder entry. Once the metadata is resolved, aria2 creates the actual
    download task and exposes its GID via the `followedBy` field. This
    function detects that metadata state and returns the followed GID so the
    download monitor can track the real task instead of temporary metadata
    task.

    Args:
        result: A single task result object returned by aria2.

    Returns:
        A tuple of (is_metadata, followed_gid). `is_metadata` is True if the
        result is detected as a metadata-fetching task, and `followed_gid` is
        the GID of the actual download task if available, or `None` otherwise.
    """
    metadata = False
    if (
        isinstance(files := result.get("files"), list)
        and len(files) == 1
        and isinstance(files[0], str)
        and files[0] == "[METADATA]"
    ):
        metadata = True

    gid = None
    if metadata and (
        isinstance(ids := result.get("followed_by"), list)
        and len(ids) == 1
        and isinstance(ids[0], str)
    ):
        gid = ids[0]

    logger.debug("Checked for followedBy: metadata=%s, gid=%s", metadata, gid)
    return (metadata, gid)


def transfer_names(
    pattern: str | None,
    repl: str | None,
    files: list[str],
    *,
    sandboxed: bool = False,
) -> tuple[list[str], bool]:
    """Apply a destination-name substitution exactly as file transfer does.

    Args:
        pattern: Regular expression replaced in each relative path; empty or `None`
            keeps the original names.
        repl: Replacement, first rendered as a template with the `title`, `year`,
            `season` and `episode` extracted from each file stem.
        files: Relative file paths within the download directory.
        sandboxed: Whether templates are denied Python internals, as previews of
            unconfirmed rules require.

    Returns:
        Destination paths in input order and whether the substitution applied. The
        original paths are kept without a pattern or when names would collide.

    Raises:
        re.error: If the pattern or the rendered replacement is invalid.
        jinja2.TemplateError: If the replacement template cannot be rendered.
    """
    if not pattern:
        return files, False
    replaced = []
    for file in files:
        replacement = repl or ""
        # render the template with the extracted metadata
        if is_template(replacement):
            stem = Path(file).stem
            context = {
                "title": extract_title(stem),
                "year": extract_year(stem),
                "season": extract_season(stem),
                "episode": extract_episode(stem),
            }
            replacement = render(replacement, context=context, sandboxed=sandboxed)
        # apply the replacement pattern
        replaced.append(re.sub(pattern, replacement, file))

    # discard replacement if duplicate file names arise
    if len(set(replaced)) != len(replaced):
        return files, False
    return replaced, True


def transfer_target(directory: Path, name: str) -> Path | None:
    """Place a destination name inside a library directory.

    Args:
        directory: Absolute library directory.
        name: Relative destination produced by `transfer_names`.

    Returns:
        The normalized destination, or `None` for an absolute/invalid name, a
        library escape (including directory symlinks) or a non-directory parent.
        The final component is not resolved: recorded transfers may be symlinks
        to downloaded files. A symlink used as the library root is supported.
    """
    if not name or "\0" in name or Path(name).is_absolute():
        return None
    root = Path(os.path.normpath(directory))
    path = Path(os.path.normpath(root / name))
    if path == root or not path.is_relative_to(root):
        return None
    try:
        if not path.parent.resolve().is_relative_to(root.resolve()):
            return None
        for parent in path.parents:
            if parent == root.parent:
                break
            if (parent.exists() or parent.is_symlink()) and not parent.is_dir():
                return None
    except (OSError, RuntimeError, ValueError):
        return None
    return path


TV_TRANSFER_DEPTH = (
    "TV ingestion indexes only Series/episode or Series/Season NN/episode files."
)


def transfer_issues(
    lib: MediaLib, sources: list[str], targets: list[Path | None]
) -> dict[int, str]:
    """Check resolved transfer paths before preview or publication.

    Args:
        lib: Destination library.
        sources: Relative download paths in transfer order.
        targets: Paths checked by `transfer_target`, or `None` for unsafe paths.

    Returns:
        File indexes mapped to path, collision, TV numbering or companion issues.
        Existing-file ownership is checked separately by the caller. Deeper TV
        extras remain allowed alongside episodes; missing episode numbers are not
        invented.
    """
    from app.core.media.handlers.tvshow import episode_location

    keys = [path.parent.resolve() / path.name if path else None for path in targets]
    counts = Counter(key for key in keys if key is not None)
    issues = {}
    videos = []
    root = Path(os.path.normpath(Path(lib.dir).absolute()))
    for index, (source, target) in enumerate(zip(sources, targets, strict=True)):
        if target is None:
            issues[index] = (
                "Unsafe destination: absolute, outside the library or invalid parents."
            )
            continue
        if counts[keys[index]] > 1:
            issues[index] = "Several files share this destination."
        video = (mimetypes.guess_file_type(source)[0] or "").startswith("video/")
        if not video:
            continue
        videos.append((Path(source), target))
        if index in issues or lib.lib_type != LibType.TV_SHOW:
            continue
        parts = target.relative_to(root).parts
        if not (mimetypes.guess_file_type(target)[0] or "").startswith("video/"):
            issues[index] = "The video destination no longer has a video extension."
        elif len(parts) == 1:
            issues[index] = TV_TRANSFER_DEPTH
        elif (location := episode_location(parts)) is not None:
            season, episode = location
            stated_season = extract_season(Path(source).stem)
            stated_episode = extract_episode(Path(source).stem)
            if season is None:
                issues[index] = "The folder has no season number."
            elif stated_season is not None and stated_season != season:
                issues[index] = (
                    f"Destination is read as season {season}, but the file states "
                    f"season {stated_season}."
                )
            elif stated_episode is not None and stated_episode != episode:
                inferred = episode if episode is not None else "unknown"
                issues[index] = (
                    f"Destination is read as episode {inferred}, but the file states "
                    f"episode {stated_episode}."
                )
    for index, (source, target) in enumerate(zip(sources, targets, strict=True)):
        if (
            index in issues
            or target is None
            or (mimetypes.guess_file_type(source)[0] or "").startswith("video/")
        ):
            continue
        source = Path(source)
        for video_source, video_target in videos:
            if source.parent != video_source.parent or not source.name.startswith(
                f"{video_source.stem}."
            ):
                continue
            if target.parent != video_target.parent or not target.name.startswith(
                f"{video_target.stem}."
            ):
                issues[index] = "Keep companion names beside their video."
            break
    if (
        lib.lib_type == LibType.TV_SHOW
        and videos
        and not any(
            episode_location(target.relative_to(root).parts) is not None
            and (mimetypes.guess_file_type(target)[0] or "").startswith("video/")
            for _, target in videos
        )
    ):
        video_targets = {target for _, target in videos}
        for index, target in enumerate(targets):
            if target in video_targets:
                issues.setdefault(
                    index, "No video reaches a folder depth the library indexes."
                )
    return issues


def _transfer_names(task: DownloadTask, files: list[str]) -> list[str]:
    """Apply the download task's destination-name substitution.

    Args:
        task: Download task containing the substitution pattern and replacement.
        files: Relative file paths within the download directory.

    Returns:
        Destination paths in input order, or the original paths if substitution
        is disabled or produces duplicate names.
    """
    return transfer_names(task.sub_pattern, task.sub_repl, files)[0]


def _same_transfer_file(source: Path, destination: Path) -> bool:
    """Check whether two transfer paths identify the same filesystem object.

    Args:
        source: Original download file.
        destination: Candidate library file or link.

    Returns:
        `True` if both paths identify the same file, or `False` if their identities
        differ or either path cannot be inspected.
    """
    try:
        return source.samefile(destination)
    except OSError:
        return False


async def backfill_transfer_targets(lib: MediaLib):
    """Recover published transfers and record their library destinations.

    Caller must hold the library lock. Save confirmed paths before cleanup,
    preserving recorded destinations when name substitution is invalid.

    Args:
        lib: Media library whose existing transfer destinations are recorded.

    Raises:
        OSError: If cleanup for an interrupted transfer fails.
        PullError: If transfer sidecar paths are invalid.
    """
    destination_dir = Path(lib.dir).absolute()
    tasks = await DownloadTask.filter(transfer_lib_id=lib.id)
    job_ids = dict(
        await OfflineDownloadJob.filter(
            download_id__in=[task.id for task in tasks]
        ).values_list("download_id", "job_uuid")
    )
    for task in tasks:
        if not task.files:
            continue
        targets = dict(task.transfer_targets or {})
        destinations = {name: Path(path) for name, path in targets.items() if path}
        if any(name not in destinations for name in task.files):
            try:
                new_files = _transfer_names(task, task.files)
            except Exception as error:
                logger.warning(
                    "Skipping transfer target backfill for task %s: %s",
                    task.id,
                    error,
                )
            else:
                for name, new_name in zip(task.files, new_files, strict=True):
                    if (target := transfer_target(destination_dir, new_name)) is None:
                        continue
                    destinations.setdefault(name, target)
        transfer_id = (
            job_ids.get(task.id)
            or hashlib.sha256(f"download:{task.id}".encode()).hexdigest()[:32]
        )
        owned = []
        for name in task.files:
            destination = destinations.get(name)
            if destination is None or not destination.is_file():
                continue
            source = Path(task.dir) / name
            recovered = False
            if task.transfer_method in {TransferMethod.COPY, TransferMethod.MOVE}:
                recovered = owns_local_transfer(destination, transfer_id)
                if recovered:
                    owned.append((source, destination))
            if (
                targets.get(name)
                or recovered
                or _same_transfer_file(source, destination)
            ):
                targets[name] = str(destination)
        if targets != (task.transfer_targets or {}):
            await DownloadTask.filter(id=task.id).update(transfer_targets=targets)
        for source, destination in owned:
            recover_local_transfer(
                source,
                destination,
                transfer_id,
                move=task.transfer_method is TransferMethod.MOVE,
            )


async def transfer_files(
    task: DownloadTask, files: list[str] | None, *, job_id: str | None = None
) -> bool:
    """Transfer files and persist their current library destinations.

    Recover organization and recheck the task's library association under the lock.
    Save each destination before cleaning up its transfer markers. Record why an
    incomplete transfer failed, and clear the reasons once every file is available.

    Args:
        task: Download task.
        files: Relative file paths within the download directory.
        job_id: Offline job UUID for recoverable copy publication, or `None` to
            derive a stable identifier from the download task ID.

    Returns:
        `True` if all files are available at recorded paths or no transfer is
        required; `False` for missing/conflicting files, invalid rules or paths,
        or TV destinations that lose known season/episode information. Recorded
        destinations recover independently of the current naming rule.

    Raises:
        OrganizePendingError: If pending organization cannot finish safely.
        asyncio.CancelledError: If cancelled, after the worker stops and published
            paths are recorded when possible.
    """
    if not task.transfer_lib_id or not task.transfer_method or not files:
        return True
    lib = await MediaLib.get_or_none(id=task.transfer_lib_id)
    if not lib:
        return True

    failures = TransferFailures(task, lib)
    try:
        await _transfer_to_library(task, files, lib, job_id, failures)
    except Exception as error:
        failures.add_exception(error)
        await DownloadTask.filter(id=task.id, transfer_lib_id=lib.id).update(
            last_transfer_failed=True, transfer_error=failures.dump()
        )
        raise
    transfer_error = failures.dump()
    await DownloadTask.filter(id=task.id, transfer_lib_id=lib.id).update(
        last_transfer_failed=transfer_error is not None, transfer_error=transfer_error
    )
    return transfer_error is None


async def _transfer_to_library(
    task: DownloadTask,
    files: list[str],
    lib: MediaLib,
    job_id: str | None,
    failures: TransferFailures,
):
    """Publish files and record destinations under the library lock.

    Args:
        task: Task owning the files.
        files: Download-relative input paths.
        lib: Target library.
        job_id: Offline job identifier when available.
        failures: Receives a reason for every file that was not transferred.
    """
    src_dir = Path(task.dir)
    dst_dir = Path(lib.dir).absolute()
    transfer_id = (
        job_id or hashlib.sha256(f"download:{task.id}".encode()).hexdigest()[:32]
    )
    async with library_lock(lib.dir):
        # recheck the library association after waiting for its lock
        if not await DownloadTask.filter(id=task.id, transfer_lib_id=lib.id).exists():
            return
        from app.core.media.organizer import recover_organizing

        await recover_organizing(lib)
        # refresh paths that may have changed since the task was loaded
        await task.refresh_from_db(fields=["transfer_targets"])
        targets = dict(task.transfer_targets or {})
        pending = [name for name in files if not targets.get(name)]
        proposed = {}
        rule_error: tuple[TransferErrorKind, str | None] | None = None
        try:
            names, applied = transfer_names(task.sub_pattern, task.sub_repl, pending)
            if not task.sub_pattern or applied:
                proposed = dict(zip(pending, names, strict=True))
            elif pending:
                logger.warning("Duplicate transfer destinations for task %s", task.id)
                rule_error = TransferErrorKind.DUPLICATE_NAMES, None
        except Exception as error:
            # recorded targets must still recover when the current rule is invalid
            logger.warning("Invalid transfer rule for task %s: %s", task.id, error)
            rule_error = TransferErrorKind.INVALID_RENAME_RULE, str(error)[:200]
        destinations = [
            transfer_target(
                dst_dir,
                os.path.relpath(targets[name], dst_dir)
                if targets.get(name)
                else proposed.get(name, ""),
            )
            for name in files
        ]
        # earlier episodes support later batches of companions or extras
        earlier = [name for name in targets if name not in files]
        prior_paths = [
            transfer_target(dst_dir, os.path.relpath(targets[name], dst_dir))
            for name in earlier
        ]
        issues = transfer_issues(lib, files + earlier, destinations + prior_paths)
        blocked = {
            index
            for index in issues
            if index < len(files)
            and (not targets.get(files[index]) or destinations[index] is None)
        }
        for index, (name, dst) in enumerate(zip(files, destinations, strict=True)):
            src = src_dir / name
            if index in blocked:
                logger.warning(
                    "Skipping transfer for task %s: %s", task.id, issues[index]
                )
                # without a usable rule there is no destination to judge
                kind, detail = (
                    rule_error
                    if rule_error and not targets.get(name)
                    else (TransferErrorKind.INVALID_DESTINATION, issues[index])
                )
                failures.add(kind, detail, file=name)
                continue
            failures.file = name
            published = False
            cancelled = False
            try:
                if task.transfer_method in {TransferMethod.COPY, TransferMethod.MOVE}:
                    if not src.exists() and not dst.exists():
                        continue
                    transfer = asyncio.create_task(
                        asyncio.to_thread(
                            transfer_local_file,
                            src,
                            dst,
                            transfer_id,
                            move=task.transfer_method is TransferMethod.MOVE,
                            defer_cleanup=True,
                        )
                    )
                    while not transfer.done():
                        try:
                            await asyncio.shield(transfer)
                        except asyncio.CancelledError:
                            cancelled = True
                    published = transfer.result()
                elif not dst.exists():
                    if not src.exists():
                        continue
                    dst.parent.mkdir(parents=True, exist_ok=True)
                    if task.transfer_method == TransferMethod.HARDLINK:
                        try:
                            os.link(src, dst)
                        except OSError as e:
                            if e.errno != errno.EXDEV:
                                raise
                            os.symlink(src, dst)
                    elif task.transfer_method == TransferMethod.SYMLINK:
                        os.symlink(src, dst)

                if (
                    dst.is_file()
                    and targets.get(name) != str(dst)
                    and (published or _same_transfer_file(src, dst))
                ):
                    targets[name] = str(dst)
                    # persist each successful file, including partial multi-file runs
                    await DownloadTask.filter(id=task.id).update(
                        transfer_targets=targets
                    )
                    task.transfer_targets = dict(targets)
                if published:
                    recover_local_transfer(
                        src,
                        dst,
                        transfer_id,
                        move=task.transfer_method is TransferMethod.MOVE,
                    )
            except Exception as error:
                if cancelled:
                    raise asyncio.CancelledError from error
                raise
            if cancelled:
                raise asyncio.CancelledError
        failures.file = None
        for index, (name, dst) in enumerate(zip(files, destinations, strict=True)):
            if index in blocked or (
                targets.get(name) and Path(targets[name]).is_file()
            ):
                continue
            # a broken library link is not a conflict; its download is gone
            if dst.exists():
                failures.add(TransferErrorKind.DESTINATION_EXISTS, file=name)
            else:
                failures.add_missing(name)


def runnable_plan(plan_id: int) -> QuerySet[DownloadPlan]:
    """Select the original plan only while no authorized replacement blocks it.

    Args:
        plan_id: Generation that owns the check or submission.

    Returns:
        A predicate evaluated atomically by the eventual write.
    """
    replacing = DownloadPlanReplacement.filter(
        status__in=["approved", "uncertain"]
    ).values("plan_id")
    return DownloadPlan.filter(id=plan_id).exclude(id__in=Subquery(replacing))


async def check_download_plans(*, first_only: bool = False):
    """Run due plans and recover first attempts queued by confirmed creation.

    Args:
        first_only: Check only durable first attempts after a change notification.
            Normal hourly checks also process these attempts after a restart.
    """

    from app.services.plan_replacement import PlanReplacementService

    await recover_plan_submissions()
    await PlanReplacementService.recover()

    # get all plans whose graph is published and interval has elapsed
    now = f"julianday('{timezone.now().isoformat(sep=' ')}')"
    last = "julianday(IFNULL(last_exec, download_plan.created_at))"
    pending = Q(creation_key__not_isnull=True, last_exec=None)
    replacement = Q(replacement_due__lte=timezone.now())
    due = pending | replacement
    if not first_only:
        due |= Q(replacement_due=None, elapsed_hours__gte=F("interval_num"))
    eligible = DownloadPlan.annotate(
        elapsed_hours=RawSQL(f"({now} - {last}) * 24")
    ).filter(
        due,
        graph__state__not=GraphState.DRAFT,
    )
    plans = [p for p in await eligible if not p.inactive()]
    if not plans:
        return

    drivers: dict[int, DownloaderDriver | None] = {}
    try:
        for candidate in plans:
            # an earlier attempt may have awaited while this plan was changed
            plan = await eligible.filter(id=candidate.id).first()
            if plan is None or plan.inactive():
                continue
            downloader_id = plan.downloader_id
            if downloader_id not in drivers:
                drivers[downloader_id] = None
                try:
                    downloader = await Downloader.get(id=downloader_id)
                    driver = load_driver(decrypt_config(downloader.config))
                    drivers[downloader_id] = driver
                    if driver.supports_version and not await driver.version():
                        drivers[downloader_id] = None
                        await driver.close()
                except Exception:
                    failed = drivers[downloader_id]
                    drivers[downloader_id] = None
                    if failed is not None:
                        await failed.close()
                    logger.error(
                        "Failed to probe download plan driver: %s",
                        downloader_id,
                        exc_info=True,
                    )

            # recheck after probing; a new downloader can wait for the next check
            plan = await eligible.filter(id=candidate.id).first()
            if plan is None or plan.inactive() or plan.downloader_id != downloader_id:
                continue
            replacing = await DownloadPlanReplacement.filter(
                plan_id=plan.id, status__in=["approved", "uncertain"]
            ).exists()
            if replacing:
                continue
            initial = plan.replacement_due is not None or (
                plan.creation_key is not None and plan.last_exec is None
            )
            receipt = plan.creation_receipt or {}
            if initial:
                receipt = {
                    **receipt,
                    "first_execution": {"status": "unconfirmed", "stage": "checking"},
                }
                claim = (
                    {"replacement_due": plan.replacement_due}
                    if plan.replacement_due is not None
                    else {"last_exec": None}
                )
                async with in_transaction():
                    claimed = (
                        await runnable_plan(plan.id)
                        .filter(updated_at=plan.updated_at, **claim)
                        .update(
                            last_exec=timezone.now(),
                            replacement_due=None,
                            creation_receipt=receipt,
                        )
                    )
                    if claimed and plan.replacement_due is not None:
                        await DownloadPlanReplacement.filter(
                            new_plan_id=plan.id
                        ).update(first_execution=receipt["first_execution"])
                if not claimed:
                    continue
            driver = drivers[downloader_id]
            if driver is None:
                await DownloadPlanAttempt.create(
                    plan_id=plan.id,
                    workflow_id=plan.graph_id,
                    status="driver_offline",
                    errors=1,
                )
                if initial:
                    await record_plan_first_execution(
                        plan,
                        {
                            "status": "failed",
                            "stage": "driver_offline",
                            "added": 0,
                            "errors": 1,
                        },
                    )
                continue
            try:
                outcome = await execute_download_plan(plan, driver)
                if initial:
                    await record_plan_first_execution(plan, outcome)
            except asyncio.CancelledError:
                if initial:
                    await record_plan_first_execution(
                        plan, {"status": "unconfirmed", "stage": "unconfirmed"}
                    )
                raise
            except Exception:
                logger.error(
                    "Failed to execute download plan: %s", plan.id, exc_info=True
                )
                if initial:
                    await record_plan_first_execution(
                        plan, {"status": "unconfirmed", "stage": "unconfirmed"}
                    )
    finally:
        for driver in drivers.values():
            if driver is not None:
                await driver.close()


async def record_plan_first_execution(plan: DownloadPlan, outcome: dict) -> None:
    """Persist first-check facts on the plan and any independent replacement receipt.

    Args:
        plan: Subscription whose check was claimed.
        outcome: Settled or uncertain first-check facts.
    """
    async with in_transaction():
        stored = DownloadPlan.filter(id=plan.id)
        if await stored.update(updated_at=F("updated_at")):
            current = await stored.first()
            await stored.update(
                creation_receipt={
                    **(current.creation_receipt or {}),
                    "first_execution": outcome,
                }
            )
        if plan.replacement_due is not None:
            await DownloadPlanReplacement.filter(new_plan_id=plan.id).update(
                first_execution=outcome
            )


async def submit_plan_item(
    plan: DownloadPlan,
    driver: DownloaderDriver,
    request: DownloadRequest,
    magnet: MagnetLink,
    attempt_id: int,
) -> str:
    """Claim and account for one plan result before releasing its dispatch lock.

    Args:
        plan: Generation that collected the result.
        driver: Configured download driver.
        request: Prepared download request.
        magnet: Content identity used for deduplication.
        attempt_id: Recorded subscription check that requested this task.

    Returns:
        `added`, `duplicate`, `uncertain`, `pending`, `failed` or `stopped`.

    Raises:
        RuntimeError: If a legacy deletion removed the plan during submission.
    """
    from app.services.download import DownloadTaskService

    key = hashlib.sha256(
        f"plan:{plan.id}:{magnet.info_hash}:{magnet.info_hash_v2}".encode()
    ).hexdigest()
    try:
        with submission_lock(f"plan-item:{plan.id}"):
            async with in_transaction():
                # reserve a SQLite writer before reading or creating the dispatch
                if await DownloadPlanReplacement.filter(
                    plan_id=plan.id, status__in=["approved", "uncertain", "applied"]
                ).update(updated_at=F("updated_at")):
                    return "stopped"
                identity = Q()
                if magnet.info_hash:
                    identity |= Q(info_hash__iexact=magnet.info_hash)
                if magnet.info_hash_v2:
                    identity |= Q(info_hash_v2__iexact=magnet.info_hash_v2)
                if await DownloadPlanHistory.filter(identity, plan_id=plan.id).exists():
                    return "duplicate"
                if await DownloadPlanDispatch.filter(
                    identity, plan_id=plan.id
                ).exists():
                    return "pending"
                current = await DownloadPlan.get_or_none(id=plan.id)
                if (
                    current is None
                    or current.inactive()
                    or (current.creation_receipt or {}).get("release_rule")
                    != (plan.creation_receipt or {}).get("release_rule")
                ):
                    return "stopped"
                dispatch = await DownloadPlanDispatch.create(
                    plan_id=plan.id,
                    key=key,
                    info_hash=magnet.info_hash,
                    info_hash_v2=magnet.info_hash_v2,
                )
            try:
                task = await DownloadTaskService.add_request(
                    plan.downloader_id,
                    driver,
                    request,
                    creation={"creation_key": key, "plan_attempt_id": attempt_id},
                    dispatch=dispatch,
                )
            except Exception:
                task = await DownloadTask.get_or_none(creation_key=key)
                if task is None:
                    await dispatch.refresh_from_db(fields=["task_id"])
                    if dispatch.task_id is not None:
                        await settle_plan_submission(dispatch, None)
                        return "uncertain"
                    await dispatch.delete()
                    logger.exception(
                        "Failed to submit plan %s task with hashes v1=%s, v2=%s",
                        plan.id,
                        magnet.info_hash,
                        magnet.info_hash_v2,
                    )
                    return "failed"
            if not await DownloadPlan.exists(id=plan.id):
                await dispatch.delete()
                raise RuntimeError("The plan was deleted during submission.")
            await settle_plan_submission(dispatch, task)
            return (
                "uncertain"
                if task.state
                in {DownloadState.SUBMIT_UNKNOWN, DownloadState.SUBMITTING}
                else "added"
            )
    except LockTimeout:
        return "stopped"


async def settle_plan_submission(
    dispatch: DownloadPlanDispatch, task: DownloadTask | None
) -> None:
    """Record one submitted item and retain a claim while its result is unknown.

    Args:
        dispatch: Claim exclusively owned by this worker.
        task: Persisted task, or `None` when a previously associated task was removed.
    """
    async with in_transaction():
        if await DownloadPlanDispatch.filter(id=dispatch.id, counted=False).update(
            counted=True
        ) and await DownloadPlan.exists(id=dispatch.plan_id):
            _, created = await DownloadPlanHistory.get_or_create(
                plan_id=dispatch.plan_id,
                info_hash=dispatch.info_hash,
                info_hash_v2=dispatch.info_hash_v2,
            )
            if created:
                await DownloadPlan.filter(id=dispatch.plan_id).update(
                    total_count=F("total_count") + 1
                )
        if task is None or task.state not in {
            DownloadState.SUBMIT_UNKNOWN,
            DownloadState.SUBMITTING,
        }:
            await dispatch.delete()


async def recover_plan_submissions() -> None:
    """Reconcile persisted item claims without submitting them again."""
    for dispatch in await DownloadPlanDispatch.all():
        try:
            with submission_lock(f"plan-item:{dispatch.plan_id}"):
                dispatch = await DownloadPlanDispatch.get_or_none(id=dispatch.id)
                if not dispatch:
                    continue
                task = await DownloadTask.get_or_none(creation_key=dispatch.key)
                if (
                    task is not None or dispatch.task_id is not None
                ) and await DownloadPlan.exists(id=dispatch.plan_id):
                    await settle_plan_submission(dispatch, task)
                else:
                    await dispatch.delete()
        except LockTimeout:
            continue


async def execute_download_plan(
    plan: DownloadPlan, driver: DownloaderDriver | None = None
) -> dict:
    """Execute a single download plan.

    Args:
        plan: Download plan.
        driver: Driver of the associated downloader. `None` loads the plan's
            configured driver.

    Returns:
        Attempt counts and a completion/partial/failure state. Added tasks are
        local submissions, not completed downloads; uncertain submissions are explicit.
    """
    attempt = await DownloadPlanAttempt.create(
        plan_id=plan.id, workflow_id=plan.graph_id
    )
    try:
        outcome = await _run_plan_attempt(plan, driver, attempt)
    except (Exception, asyncio.CancelledError):
        await DownloadPlanAttempt.filter(id=attempt.id).update(status="unconfirmed")
        raise
    failure_stage = outcome.pop("failure_stage", None)
    attempt.status = (
        (failure_stage or "failed")
        if outcome["status"] == "failed"
        else outcome["status"]
    )
    attempt.submitted = outcome["added"]
    attempt.errors = outcome["errors"]
    attempt.uncertain = outcome["uncertain"]
    await attempt.save(
        update_fields=[
            "status",
            "results_seen",
            "submitted",
            "errors",
            "uncertain",
            "updated_at",
        ]
    )
    return {**outcome, "stage": attempt.stage()}


async def _run_plan_attempt(
    plan: DownloadPlan, driver: DownloaderDriver | None, attempt: DownloadPlanAttempt
) -> dict:
    """Search and submit new results attributed to the recorded check.

    Args:
        plan: Subscription configuration captured for this run.
        driver: Selected download driver or `None` to load it.
        attempt: Durable identifier shared by this run and its new tasks.

    Returns:
        Submitted, failed and uncertain counts and the aggregate status.
    """
    # load the driver if not provided
    if driver is None:
        downloader = await Downloader.get(id=plan.downloader_id)
        driver = load_driver(decrypt_config(downloader.config))

    # get the flow engine instance
    engine: FlowEngine = Sanic.get_app().ctx.flow_engine
    page_num = 1
    seen_links: set[str] = set()
    accepted_links: set[str] = set()
    seen_hashes: set[str] = set()
    release_rule = (plan.creation_receipt or {}).get("release_rule")
    skipped_release = 0
    failures = set()
    errors = 0
    uncertain = 0

    async def _record_history(magnet: MagnetLink):
        """Record the magnet link in the download plan history.

        Args:
            magnet: Submitted magnet and its available hashes.
        """
        filter: dict[str, Any] = {"plan_id": plan.id}
        if magnet.info_hash is not None:
            filter["info_hash"] = magnet.info_hash
        if magnet.info_hash_v2 is not None:
            filter["info_hash_v2"] = magnet.info_hash_v2
        async with in_transaction():
            if not await runnable_plan(plan.id).update(updated_at=F("updated_at")):
                return
            await DownloadPlanHistory.get_or_create(
                defaults={
                    "info_hash": magnet.info_hash,
                    "info_hash_v2": magnet.info_hash_v2,
                },
                **filter,
            )

    async def _extract_hashes(
        model: type[TortoiseModel],
        magnets: list[MagnetLink],
        *args: Q,
    ) -> tuple[set[str], set[str]]:
        """Query matching records by magnet hashes and return both hash sets.

        Args:
            model: Model containing previously handled hashes.
            magnets: Candidate magnet links.
            *args: Additional database filters.

        Returns:
            Matching version 1 and version 2 hash sets.
        """
        hashes = [m.info_hash for m in magnets if m.info_hash]
        hashes_v2 = [m.info_hash_v2 for m in magnets if m.info_hash_v2]
        if not hashes and not hashes_v2:
            return set(), set()

        filter = Q()
        if hashes:
            filter |= Q(v1__in=hashes)
        if hashes_v2:
            filter |= Q(v2__in=hashes_v2)

        records = (
            await model.annotate(v1=Lower("info_hash"), v2=Lower("info_hash_v2"))
            .filter(filter, *args)
            .values_list("v1", "v2")
        )
        return ({v1 for v1, _ in records if v1}, {v2 for _, v2 in records if v2})

    async def _magnet_links() -> list[MagnetLink] | None:
        """Get magnet links from the graph execution result of the download plan.

        Returns:
            New links, an empty list when all links are already known, or `None`
            at the end of pagination or after a recorded search failure.
        """
        nonlocal errors, skipped_release
        # prepare the boot parameters for graph execution
        bootparams = {
            "$start": "search_start",
            "page_num": page_num,
            "page_size": plan.batch_limit,
            "keyword": plan.keyword,
            **(plan.filters or {}),
        }

        # execute the graph workflow with up to 3 retries
        items = []
        retries = 3
        for retry in range(retries):
            try:
                result = await engine.execute(
                    graph_id=plan.graph_id, bootparams=bootparams
                )
                if isinstance(result, dict) and isinstance(result.get("items"), list):
                    items = result["items"]
                    attempt.results_seen += len(items)
                    if not items:
                        return None
                    break
                raise ValueError("invalid graph execution result")
            except Exception:
                if retry == retries - 1:
                    failures.add("search_failed")
                    errors += 1
                    logger.error(
                        "Failed to execute graph for plan %s after %d attempts",
                        plan.id,
                        retries,
                        exc_info=True,
                    )
                    return None
                await asyncio.sleep(2**retry * 5)

        rows = [
            item
            for item in items
            if isinstance(item, dict) and isinstance(item.get("link"), str)
        ]
        if invalid := len(items) - len(rows):
            failures.add("invalid_link")
            errors += invalid
        # detect non-paginated API by checking for duplicate links on page > 1
        links = {item["link"] for item in rows}
        accepted = []
        for item in rows:
            if release_rule and not matches_release_rule(item, release_rule):
                skipped_release += int(item["link"] not in seen_links)
            else:
                accepted.append(item["link"])
        new_links = dict.fromkeys(
            link for link in accepted if link not in accepted_links
        )
        if page_num > 1 and not new_links and links.issubset(seen_links):
            return None
        accepted_links.update(new_links)
        seen_links.update(links)

        # extract valid magnet links from the graph execution result
        magnets: list[MagnetLink] = []
        for link in new_links:
            # check if the link is a valid magnet/hash
            magnet = await standardize_magnet(link)
            if magnet is None:
                failures.add("invalid_link")
                errors += 1
                continue
            if magnet.info_hash:
                magnet.info_hash = magnet.info_hash.lower()
            if magnet.info_hash_v2:
                magnet.info_hash_v2 = magnet.info_hash_v2.lower()
            hashes = {h for h in (magnet.info_hash, magnet.info_hash_v2) if h}
            duplicate = not hashes.isdisjoint(seen_hashes)
            seen_hashes.update(hashes)
            if not duplicate:
                magnets.append(magnet)

        if not magnets:
            return []

        # extract the existing hashes in download plan histories
        hist_hashes, hist_hashes_v2 = await _extract_hashes(
            DownloadPlanHistory,
            magnets,
            Q(plan_id=plan.id),
        )

        missing = [
            m
            for m in magnets
            if (
                (not m.info_hash or m.info_hash not in hist_hashes)
                and (not m.info_hash_v2 or m.info_hash_v2 not in hist_hashes_v2)
            )
        ]

        # extract the existing hashes in download tasks
        task_hashes: set[str] = set()
        task_hashes_v2: set[str] = set()
        if missing:
            task_hashes, task_hashes_v2 = await _extract_hashes(DownloadTask, missing)

        # filter out the magnets that already exist in histories or tasks
        result = []
        for magnet in magnets:
            hist_exists = bool(
                magnet.info_hash and magnet.info_hash in hist_hashes
            ) or bool(magnet.info_hash_v2 and magnet.info_hash_v2 in hist_hashes_v2)
            if hist_exists:
                continue

            task_exists = bool(
                magnet.info_hash and magnet.info_hash in task_hashes
            ) or bool(magnet.info_hash_v2 and magnet.info_hash_v2 in task_hashes_v2)
            if task_exists:
                await _record_history(magnet)
                if magnet.info_hash:
                    task_hashes.add(magnet.info_hash)
                if magnet.info_hash_v2:
                    task_hashes_v2.add(magnet.info_hash_v2)
                continue

            result.append(magnet)
            if len(result) >= plan.batch_limit:
                break

        return result

    # get the magnet links in batch until the batch limit is reached
    magnet_links: list[MagnetLink] = []
    while page_num <= 1000:  # prevent infinite loop
        try:
            links = await _magnet_links()
            if links is None:
                break
            magnet_links.extend(links)
            if len(magnet_links) >= plan.batch_limit:
                magnet_links = magnet_links[: plan.batch_limit]
                break
            page_num += 1
        except Exception:
            failures.add("search_failed")
            errors += 1
            logger.error(
                "Failed to get magnet links for plan %s on page %d",
                plan.id,
                page_num,
                exc_info=True,
            )
            break

    # add download tasks for each valid magnet link
    task_count = 0
    stopped = False
    for magnet in magnet_links:
        # check if the total limit of the plan has been reached
        if plan.total_limit and plan.total_count + task_count >= plan.total_limit:
            break

        # add the download task via driver
        request = DownloadRequest(
            directory=plan.dir,
            identity=DownloadIdentity(
                info_hash=magnet.info_hash,
                info_hash_v2=magnet.info_hash_v2,
            ),
            link=magnet.link,
            torrent=(
                magnet.torrent
                if DownloadSource.TORRENT in driver.source_types
                else None
            ),
            transfer_library_id=plan.transfer_lib_id,
            transfer_method=plan.transfer_method,
            sub_pattern=plan.sub_pattern,
            sub_repl=plan.sub_repl,
        )
        outcome = await submit_plan_item(plan, driver, request, magnet, attempt.id)
        if outcome == "stopped":
            stopped = True
            break
        if outcome == "duplicate":
            continue
        if outcome == "failed":
            failures.add("submit_failed")
            errors += 1
            continue
        if outcome == "pending":
            uncertain += 1
            continue
        if outcome == "uncertain":
            uncertain += 1

        task_count += 1

    # the count commits with each item, including on interruption
    if not stopped:
        stopped = not await runnable_plan(plan.id).update(last_exec=timezone.now())
    return {
        "status": "unconfirmed"
        if uncertain or stopped
        else "partial"
        if errors and task_count
        else "failed"
        if errors
        else "release_filtered"
        if skipped_release and not task_count
        else "completed",
        **({"failure_stage": next(iter(failures))} if len(failures) == 1 else {}),
        **({"skipped_release": skipped_release} if skipped_release else {}),
        "added": task_count,
        "errors": errors,
        "uncertain": uncertain,
    }
