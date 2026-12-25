"""Explain why completed downloads could not be placed in a media library."""

import errno
import os
from pathlib import Path
from typing import Any, cast

from app.core.dl.openlist.puller import PullError
from app.models.download import (
    DownloadTask,
    OfflineDownloadErrorKind,
    TransferErrorKind,
    TransferMethod,
)
from app.models.media import MediaLib


class TransferFailures:
    """Collect why the files of one transfer are not in the library.

    Reasons hold codes, file names and short details. File system messages stay in
    the log because they contain server paths.
    """

    MAX_REASONS = 10
    MAX_FILES = 3
    FOLDER_MISSING = "The download folder is missing or not mounted for this service."
    ERRNO_KINDS = {
        errno.ENOSPC: TransferErrorKind.NO_SPACE,
        errno.EDQUOT: TransferErrorKind.NO_SPACE,
        errno.EACCES: TransferErrorKind.PERMISSION_DENIED,
        errno.EPERM: TransferErrorKind.PERMISSION_DENIED,
        errno.EROFS: TransferErrorKind.READ_ONLY,
        errno.ENAMETOOLONG: TransferErrorKind.NAME_TOO_LONG,
        errno.EEXIST: TransferErrorKind.DESTINATION_EXISTS,
    }
    LINK_ERRNOS = frozenset(
        {errno.EPERM, errno.EMLINK, errno.ENOSYS, errno.ENOTSUP, errno.EOPNOTSUPP}
    )

    def __init__(self, task: DownloadTask, lib: MediaLib):
        """Start without failures.

        Args:
            task: Task whose files are transferred.
            lib: Destination library.
        """
        self.links = task.transfer_method in {
            TransferMethod.HARDLINK,
            TransferMethod.SYMLINK,
        }
        self.roots = {
            "download": Path(task.dir).absolute(),
            "library": Path(lib.dir).absolute(),
        }
        # file being transferred, blamed for an exception raised meanwhile
        self.file: str | None = None
        self.reasons: dict[tuple[TransferErrorKind, str | None], dict[str, Any]] = {}

    def add(
        self, kind: TransferErrorKind, detail: str | None = None, *, file: str | None
    ):
        """Count one failure, grouped with others that share its cause.

        Args:
            kind: Failure category.
            detail: Short explanation without server paths, if any.
            file: Affected download file, or `None` when the whole transfer failed.
        """
        reason = self.reasons.setdefault(
            (kind, detail),
            {"code": str(kind), "detail": detail, "file_count": 0, "files": []},
        )
        if file is not None:
            reason["file_count"] += 1
            if len(reason["files"]) < self.MAX_FILES:
                reason["files"].append(Path(file).name[:256])

    def add_exception(self, error: Exception):
        """Classify an error that stopped the transfer at the current file.

        Args:
            error: Error raised by the transfer.
        """
        from app.core.media.organizer import OrganizePendingError

        cause: BaseException | None = error
        if isinstance(error, PullError):
            if error.kind is OfflineDownloadErrorKind.LOCAL_FILE_CONFLICT:
                self.add(TransferErrorKind.DESTINATION_EXISTS, file=self.file)
                return
            if error.kind is OfflineDownloadErrorKind.LOCAL_PATH_INVALID:
                self.add(TransferErrorKind.INVALID_DESTINATION, file=self.file)
                return
            cause = error.__cause__
        if isinstance(error, OrganizePendingError):
            self.add(TransferErrorKind.ORGANIZE_PENDING, file=self.file)
        elif isinstance(cause, OSError) and cause.errno is not None:
            self.add(*self._file_error(cause), file=self.file)
        else:
            self.add(
                TransferErrorKind.INTERNAL_ERROR, type(error).__name__, file=self.file
            )

    def add_missing(self, file: str):
        """Explain why a download file could not be found for the transfer.

        Args:
            file: Path relative to the download folder.
        """
        self.file = file
        try:
            os.stat(self.roots["download"] / file)
        except OSError as error:
            # an unreadable folder also hides its files
            self.add_exception(error)
        else:
            self.add(TransferErrorKind.SOURCE_MISSING, file=file)
        self.file = None

    def _side(self, path: Path) -> str | None:
        """Tell which folder a path belongs to when one may contain the other.

        Args:
            path: Path named by a file system error.

        Returns:
            `download` or `library`, whichever is nested deeper, or `None` when
            the path is in neither or both are the same folder.
        """
        depths = {
            len(root.parts): name
            for name, root in self.roots.items()
            if path.is_relative_to(root) or path.is_relative_to(root.resolve())
        }
        same = self.roots["download"] == self.roots["library"]
        return depths[max(depths)] if depths and not same else None

    def _file_error(self, error: OSError) -> tuple[TransferErrorKind, str | None]:
        """Classify a file system error and name the side it occurred on.

        Args:
            error: Error with an `errno` value.

        Returns:
            The category and the `errno` symbol, followed by the affected folder
            when the error names a single path. A missing download has a detail
            only if its whole folder is unavailable.
        """
        code = cast(int, error.errno)
        detail = errno.errorcode.get(code, str(code))
        # creating a link names both paths, and `EPERM` then concerns the link itself
        if self.links and error.filename2 is not None and code in self.LINK_ERRNOS:
            return TransferErrorKind.LINK_REFUSED, detail
        side = None
        if error.filename2 is None and isinstance(error.filename, (str, os.PathLike)):
            side = self._side(Path(error.filename))
        if code == errno.ENOENT and side == "download":
            return TransferErrorKind.SOURCE_MISSING, (
                None if self.roots["download"].is_dir() else self.FOLDER_MISSING
            )
        if side:
            detail += f" in the {side} folder"
        return self.ERRNO_KINDS.get(code, TransferErrorKind.IO_ERROR), detail

    def dump(self) -> dict[str, Any] | None:
        """Bound the collected reasons for storage.

        Returns:
            Reasons in the order found and the number left out, or `None` when
            every file was transferred.
        """
        if not self.reasons:
            return None
        reasons = list(self.reasons.values())
        return {
            "reasons": reasons[: self.MAX_REASONS],
            "omitted_reasons": max(0, len(reasons) - self.MAX_REASONS),
        }
