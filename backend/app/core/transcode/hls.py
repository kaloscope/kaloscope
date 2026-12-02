from __future__ import annotations

import asyncio
import contextlib
import hashlib
import os
import re
import shutil
import stat
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path
from typing import TYPE_CHECKING, TypedDict, cast

import aiofiles
from filelock import FileLock, Timeout
from sanic.log import logger

from app.core.config import KaloscopeConfig
from app.core.constants import ENCODING
from app.core.transcode.options import (
    ENCODER_CONFIG,
    QUALITY_CRF,
    RESOLUTION_MAX_HEIGHT,
    HWAccelType,
    QualityLevel,
    ResolutionLimit,
)
from app.utils.disk import file_state
from app.utils.json import dumps

if TYPE_CHECKING:
    from app.core.transcode.tasks import TaskSnapshot

_SEGMENT_WAIT_TIMEOUT = 30.0
_SEGMENT_WAIT_INTERVAL = 0.25
_SOURCE_TAIL_SIZE = 64 * 1024

_EXTINF_RE = re.compile(r"^#EXTINF:([0-9]+(?:\.[0-9]+)?)", re.MULTILINE)

_SEGMENT_LINE_RE = re.compile(r"^(?!\s*#)(.+\.ts)\s*$", re.MULTILINE)

_MINIMAL_M3U8 = (
    "#EXTM3U\n#EXT-X-VERSION:3\n#EXT-X-TARGETDURATION:2\n#EXT-X-MEDIA-SEQUENCE:0\n"
)


class ProfileTags(TypedDict):
    """Validated tags parsed from a transcode profile name.

    Attributes:
        quality: Parsed quality level, if recognized.
        resolution: Parsed resolution limit, if recognized.
        hwaccel: Parsed accelerator, or `None` for software and invalid profiles.
    """

    quality: QualityLevel | None
    resolution: ResolutionLimit | None
    hwaccel: HWAccelType | None


@dataclass
class TranscodeStats:
    """Derived statistics for a transcoded HLS output directory.

    Attributes:
        finished: Whether the playlist contains an end marker.
        duration: Combined duration of playlist segments in seconds.
        segments: Number of segments referenced by the playlist.
        size: Total size of files in the output directory in bytes.
        progress: Estimated completion percentage, if available.
        updated_at: Playlist modification time as an ISO 8601 timestamp.
    """

    finished: bool = False
    duration: float = 0.0
    segments: int = 0
    size: int = 0
    progress: int | None = None
    updated_at: str | None = None


def estimate_progress(encoded_duration: float, duration: float | None) -> int | None:
    """Estimate transcode progress from encoded and source durations.

    Args:
        encoded_duration: Duration already encoded, in seconds.
        duration: Total source duration in seconds, if known.

    Returns:
        Estimated percentage capped at 99, or `None` if unavailable.
    """
    if duration and duration > 0 and encoded_duration > 0:
        return min(99, max(0, int(encoded_duration / duration * 100)))
    return None


def parse_profile(profile: str) -> ProfileTags:
    """Parse a transcode profile directory name into UI tags.

    Profiles are generated as `{quality}_{resolution}_{hwaccel}` by
    `TranscodeOptions.profile`. Unknown profile shapes return empty fields so
    callers can still display the raw profile as a fallback tag.

    Args:
        profile: Transcode profile directory name.

    Returns:
        Parsed quality, resolution, and hardware acceleration tags.
    """
    quality, sep1, rest = profile.partition("_")
    resolution, sep2, hwaccel = rest.rpartition("_")
    if (
        not sep1
        or not sep2
        or quality not in QUALITY_CRF
        or resolution not in RESOLUTION_MAX_HEIGHT
    ):
        return {"quality": None, "resolution": None, "hwaccel": None}

    hwaccel = hwaccel.lower()
    valid_hwaccels = {*ENCODER_CONFIG.keys(), "software", "none", "null"}
    if hwaccel not in valid_hwaccels:
        return {"quality": None, "resolution": None, "hwaccel": None}

    return {
        "quality": cast(QualityLevel, quality),
        "resolution": cast(ResolutionLimit, resolution),
        "hwaccel": (
            None
            if hwaccel in ("none", "null", "software")
            else cast(HWAccelType, hwaccel)
        ),
    }


def source_version(path: str) -> str | None:
    """Identify the current source file for HLS cache lookups.

    Include the final 64 KiB so tail edits also invalidate the cache on mounts
    that preserve or round write timestamps. Read the attributes and bytes from
    one descriptor so an atomic replacement cannot mix two files in one version.

    Args:
        path: Library path passed to the transcoder.

    Returns:
        A stable version for the regular file, or `None` if it is unavailable.
    """
    flags = os.O_RDONLY | getattr(os, "O_NONBLOCK", 0) | getattr(os, "O_BINARY", 0)
    try:
        fd = os.open(path, flags)
    except (FileNotFoundError, NotADirectoryError, PermissionError):
        return None
    try:
        info = os.fstat(fd)
        if not stat.S_ISREG(info.st_mode):
            return None
        os.lseek(fd, max(0, info.st_size - _SOURCE_TAIL_SIZE), os.SEEK_SET)
        digest = hashlib.sha256(dumps(file_state(info)))
        digest.update(os.read(fd, _SOURCE_TAIL_SIZE))
        return digest.hexdigest()
    finally:
        os.close(fd)


def parse_output_key(key: str) -> tuple[int | None, str, str | None]:
    """Read the item, media digest and source version from an HLS directory name.

    Args:
        key: Item-scoped cache key or a legacy directory name.

    Returns:
        The item ID, media digest and source version. Older outputs lack a
        version, and unbound outputs retain their directory name as the digest.
    """
    match = re.fullmatch(r"([1-9][0-9]{0,9})-([0-9a-f]{32})(?:-([0-9a-f]{64}))?", key)
    return (int(match[1]), match[2], match[3]) if match else (None, key, None)


def output_dir(media_hash: str, profile: str) -> Path:
    """Get deterministic output directory for the transcoded HLS files.

    Args:
        media_hash: Item-scoped output key or legacy media digest.
        profile: Transcode profile identifier.

    Returns:
        Output directory path.
    """
    return Path(KaloscopeConfig.get_workspace("transcoded")) / media_hash / profile


def acquire_output_lock(out_dir: Path | str) -> FileLock | None:
    """Try to lock a transcode output directory without blocking.

    Lock file is stored outside the output directory so the directory can
    be removed safely while the lock remains held.

    Args:
        out_dir: Transcode output directory to lock.

    Returns:
        Acquired lock, or `None` when another process holds it.
    """
    out_dir = Path(out_dir)
    lock_dir = out_dir.parents[1] / ".locks"
    lock_dir.mkdir(parents=True, exist_ok=True)
    lock_name = f"{out_dir.parent.name}_{out_dir.name}.lock"
    lock = FileLock(lock_dir / lock_name, blocking=False)
    try:
        lock.acquire()
        return lock
    except Timeout:
        return None


def output_stats(out_dir: Path | str, duration: float | None = None) -> TranscodeStats:
    """Read HLS output files and derive progress information.

    Args:
        out_dir: The HLS output directory.
        duration: Total source duration in seconds, if known. `None` leaves total
            duration unknown.

    Returns:
        Statistics derived from the output files and playlist.
    """
    out_dir = Path(out_dir)
    stats = TranscodeStats()
    if not out_dir.is_dir():
        return stats

    for path in out_dir.rglob("*"):
        if path.is_file():
            with contextlib.suppress(OSError):
                stats.size += path.stat().st_size

    m3u8_path = out_dir / "index.m3u8"
    if not m3u8_path.is_file():
        return stats

    try:
        content = m3u8_path.read_text(encoding=ENCODING)
        stat = m3u8_path.stat()
    except OSError:
        return stats

    segments = [float(match.group(1)) for match in _EXTINF_RE.finditer(content)]
    stats.finished = "#EXT-X-ENDLIST" in content
    stats.duration = round(sum(segments), 3)
    stats.segments = len(segments)
    stats.updated_at = datetime.fromtimestamp(stat.st_mtime, UTC).isoformat()

    if stats.finished:
        stats.progress = 100
    else:
        stats.progress = estimate_progress(stats.duration, duration)

    return stats


def scan_outputs(
    root: Path | str | None = None, *, exclude_ids: set[str] | None = None
) -> list[TaskSnapshot]:
    """Scan the transcoded workspace for finished and interrupted HLS outputs.

    Args:
        root: Transcode root directory, or `None` to use the workspace.
        exclude_ids: Task IDs to skip before reading their output files. `None` excludes
            no task IDs.

    Returns:
        Task snapshots derived from HLS output directories.
    """
    root = (
        Path(root)
        if root is not None
        else Path(KaloscopeConfig.get_workspace("transcoded"))
    )
    if not root.is_dir():
        return []

    from app.core.transcode.tasks import TaskState

    tasks: list[TaskSnapshot] = []
    for source_dir in sorted(path for path in root.iterdir() if path.is_dir()):
        item_id, digest, _ = parse_output_key(source_dir.name)
        for profile_dir in sorted(
            path for path in source_dir.iterdir() if path.is_dir()
        ):
            profile = profile_dir.name
            task_id = f"{source_dir.name}:{profile}"
            if exclude_ids is not None and task_id in exclude_ids:
                continue
            stats = output_stats(profile_dir)
            if not stats.finished and stats.segments == 0:
                continue
            profile_tags = parse_profile(profile)
            state = TaskState.FINISHED if stats.finished else TaskState.STOPPED
            tasks.append(
                {
                    "id": task_id,
                    "name": task_id,
                    "path": None,
                    "hash": digest,
                    "item_id": item_id,
                    "state": state,
                    "progress": 100 if stats.finished else stats.progress,
                    "duration": stats.duration if stats.finished else None,
                    "encoded_duration": stats.duration,
                    "encoded_segments": stats.segments,
                    "encoded_size": stats.size,
                    "pid": None,
                    "profile": profile,
                    "quality": profile_tags["quality"],
                    "resolution": profile_tags["resolution"],
                    "hwaccel": profile_tags["hwaccel"],
                    "started_at": None,
                    "finished_at": stats.updated_at,
                    "error_msg": None,
                }
            )
    return tasks


def delete_output(
    media_hash: str, profile: str, root: Path | str | None = None
) -> bool:
    """Delete a deterministic transcode output directory.

    Args:
        media_hash: Source media hash directory name.
        profile: Transcode profile directory name.
        root: Transcode root directory, or `None` to use the workspace.

    Returns:
        `True` if the output directory existed and was deleted.
    """
    root = (
        Path(root)
        if root is not None
        else Path(KaloscopeConfig.get_workspace("transcoded"))
    )
    out_dir = root / media_hash / profile
    try:
        root_resolved = root.resolve()
        out_resolved = out_dir.resolve()
    except OSError:
        return False
    # reject profile paths that escape the transcode root
    if not out_resolved.is_relative_to(root_resolved) or not out_dir.is_dir():
        return False

    lock = acquire_output_lock(out_dir)
    if lock is None:
        return False
    try:
        if not out_dir.is_dir():
            return False
        shutil.rmtree(out_dir)
        with contextlib.suppress(OSError):
            out_dir.parent.rmdir()
        return True
    finally:
        with contextlib.suppress(Exception):
            lock.release()


def remove_endlist(out_dir: Path | str | None):
    """Remove a completion marker from an interrupted HLS playlist.

    Args:
        out_dir: The HLS output directory, or `None` if unavailable.
    """
    if out_dir is None:
        return
    m3u8_path = Path(out_dir) / "index.m3u8"
    if not m3u8_path.is_file():
        return
    try:
        content = m3u8_path.read_text(encoding=ENCODING)
        original_lines = content.splitlines()
        lines = [line for line in original_lines if line.strip() != "#EXT-X-ENDLIST"]
        if len(lines) == len(original_lines):
            return
        content = "\n".join(lines)
        if content:
            content += "\n"
        m3u8_path.write_text(content, encoding=ENCODING)
    except OSError:
        logger.warning("Failed to remove HLS ENDLIST marker: %s", m3u8_path)


def cleanup_stale_hls(out_dir: Path):
    """Remove stale HLS files before rebuilding an incomplete transcode.

    Args:
        out_dir: Output directory to clean.
    """
    targets = [
        out_dir / "index.m3u8",
        out_dir / "index.m3u8.tmp",
        *out_dir.glob("segment_*.ts"),
        *out_dir.glob("segment_*.ts.tmp"),
    ]
    for path in targets:
        if path.is_file():
            path.unlink()


def is_complete(m3u8_path: Path) -> bool:
    """Check whether the M3U8 playlist file exists and contains the end marker.

    Args:
        m3u8_path: The M3U8 file path.

    Returns:
        `True` if the file exists and contains `#EXT-X-ENDLIST`, `False` otherwise.
    """
    if not m3u8_path.is_file():
        return False
    try:
        return "#EXT-X-ENDLIST" in m3u8_path.read_text()
    except Exception:
        return False


async def wait_segment(
    m3u8_path: Path,
    proc: asyncio.subprocess.Process | None = None,
    timeout: float = _SEGMENT_WAIT_TIMEOUT,
    interval: float = _SEGMENT_WAIT_INTERVAL,
) -> bool:
    """Block until `m3u8_path` exists and contains at least one segment.

    Args:
        m3u8_path: The M3U8 file path.
        proc: Ffmpeg subprocess to watch. `None` waits without checking process
            exit.
        timeout: Max seconds to wait. Defaults to `_SEGMENT_WAIT_TIMEOUT`.
        interval: Polling interval in seconds. Defaults to `_SEGMENT_WAIT_INTERVAL`.

    Returns:
        `True` if a segment was detected within the timeout, `False` otherwise.
    """
    elapsed = 0.0
    while elapsed < timeout:
        if m3u8_path.is_file():
            try:
                async with aiofiles.open(m3u8_path, encoding=ENCODING) as f:
                    content = await f.read()
            except Exception:
                await asyncio.sleep(interval)
                elapsed += interval
                continue
            if _SEGMENT_LINE_RE.search(content.strip()):
                return True

        # no more segments can be produced after ffmpeg exits
        if proc is not None and proc.returncode is not None:
            return False

        await asyncio.sleep(interval)
        elapsed += interval
    return False


async def read_m3u8(m3u8_path: Path) -> str | None:
    """Read an M3U8 playlist file.

    Args:
        m3u8_path: The M3U8 file path.

    Returns:
        The M3U8 text, `None` if the output directory doesn't exist,
        or a minimal playlist if the M3U8 file isn't ready yet.
    """
    if not m3u8_path.is_file():
        return _MINIMAL_M3U8 if m3u8_path.parent.is_dir() else None

    try:
        async with aiofiles.open(m3u8_path, encoding=ENCODING) as f:
            content = await f.read()
    except Exception:
        return _MINIMAL_M3U8

    return content if content.strip() else _MINIMAL_M3U8
