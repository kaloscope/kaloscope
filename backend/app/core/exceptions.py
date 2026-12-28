from enum import StrEnum, auto
from pathlib import Path
from typing import TYPE_CHECKING

from sanic import NotFound, Request, SanicException, file
from sanic.log import Colors, logger
from sanic_ext.exceptions import ValidationError

if TYPE_CHECKING:
    from app.core.media.common import ContentError

# get the root path of the project
ROOT_PATH = Path(__file__).resolve().parents[3]


class ErrorCode(StrEnum):
    """Define stable error codes returned by Kaloscope."""

    # protocol error codes
    INTERNAL_SERVER_ERROR = auto()
    UNAUTHORIZED = auto()
    BAD_REQUEST = auto()
    FORBIDDEN = auto()
    NOT_FOUND = auto()

    # custom error codes
    LOGIN_FAILED = auto()
    LOGIN_EXPIRED = auto()
    USER_NOT_FOUND = auto()
    SETUP_ALREADY_COMPLETED = auto()
    ADMIN_DELETE_FORBIDDEN = auto()
    FLOW_NOT_FOUND = auto()
    FLOW_NOT_PUBLISHED = auto()
    FLOW_ALREADY_RUNNING = auto()
    FLOW_DRAFT_CONFLICT = auto()
    FLOW_GRAPH_INVALID = auto()
    FLOW_NOT_EDITABLE = auto()
    NAME_ALREADY_EXISTS = auto()
    USERNAME_ALREADY_EXISTS = auto()
    PATTERN_ALREADY_EXISTS = auto()
    SCAN_IN_PROGRESS = auto()
    INCORRECT_PASSWORD = auto()
    PERMISSION_DENIED = auto()
    DUPLICATE_DIRECTORY = auto()
    INVALID_YAML_CONFIG = auto()
    INVALID_DOWNLOAD_SOURCE = auto()
    INFO_HASH_COLLISION = auto()
    HTTP_REQUEST_FAILED = auto()
    AI_MODELS_AUTH_FAILED = auto()
    AI_MODELS_UNSUPPORTED = auto()
    AI_MODELS_RATE_LIMITED = auto()
    AI_MODELS_TIMEOUT = auto()
    AI_MODELS_INVALID_RESPONSE = auto()
    AI_MODELS_FETCH_FAILED = auto()
    AI_PROVIDER_MISSING = auto()
    AI_PROVIDER_DISABLED = auto()
    AI_MODEL_MISSING = auto()
    AI_KEY_UNAVAILABLE = auto()
    AI_CONFIG_INVALID = auto()
    AI_PROMPT_INVALID = auto()
    AI_SCHEMA_INVALID = auto()
    AI_AUTH_FAILED = auto()
    AI_RATE_LIMITED = auto()
    AI_TIMEOUT = auto()
    AI_REQUEST_REJECTED = auto()
    AI_REQUEST_FAILED = auto()
    AI_RESPONSE_INVALID = auto()
    AI_OUTPUT_INVALID = auto()
    AI_OUTPUT_TRUNCATED = auto()
    AI_OUTPUT_REFUSED = auto()
    AI_ASSISTANT_LIMIT = auto()
    ASSISTANT_BUSY = auto()
    ASSISTANT_REQUEST_EXISTS = auto()
    DOWNLOAD_PLAN_REQUEST_CONFLICT = auto()
    DOWNLOAD_PLAN_ALREADY_EXISTS = auto()
    ASSISTANT_CONTEXT_LIMIT = auto()
    ASSISTANT_RESULT_LIMIT = auto()
    ASSISTANT_COMPACTION_FAILED = auto()
    ASSISTANT_PROPOSAL_CHANGED = auto()
    ASSISTANT_REVIEW_UNAVAILABLE = auto()
    ASSISTANT_CANVAS_CHANGED = auto()
    EXPORT_ITEMS_FAILED = auto()
    IMPORT_ITEMS_FAILED = auto()
    FILE_NOT_EXISTS = auto()
    MEDIA_SOURCE_UNAVAILABLE = auto()
    MEDIA_LIMIT_EXCEEDED = auto()
    INVALID_METADATA = auto()


class KaloscopeException(SanicException):
    """Represent the base application exception.

    Set `guidance` in `extra` to tell assistant and MCP models how to correct a
    request. Production HTTP responses omit `extra`.
    """

    status_code = 500
    quiet = False

    @property
    def guidance(self) -> str | None:
        """Read the correction meant for assistant and MCP models.

        Returns:
            Server-authored instructions, or `None` when none were attached.
        """
        return (self.extra or {}).get("guidance")


class BadRequestException(KaloscopeException):
    """Represent an invalid client request."""

    status_code = 400
    message = ErrorCode.BAD_REQUEST


class UnauthorizedException(KaloscopeException):
    """Represent a request without valid authentication."""

    status_code = 401
    message = ErrorCode.UNAUTHORIZED
    quiet = True


class ForbiddenException(KaloscopeException):
    """Represent an authenticated request without permission."""

    status_code = 403
    message = ErrorCode.FORBIDDEN
    quiet = True


class NotFoundException(KaloscopeException):
    """Represent a missing resource."""

    status_code = 404
    message = ErrorCode.NOT_FOUND
    quiet = True


def content_error(
    error: "ContentError", headers: dict[str, str] | None = None
) -> KaloscopeException:
    """Map a controlled reading failure to the shared HTTP content contract.

    Args:
        error: Source, cache or resource failure reported by the service.
        headers: Optional response headers, omitted for ordinary JSON requests.

    Returns:
        Application exception carrying a stable error code and HTTP status.
    """
    status = {
        "bad_request": 400,
        "not_found": 404,
        "content_changed": 409,
        "content_not_ready": 409,
        "media_source_unavailable": 503,
        "metadata_write_failed": 503,
    }.get(error.code, 422)
    return KaloscopeException(error.code, status_code=status, headers=headers)


async def error_handler(request: Request, exception: Exception):
    """Wrap all exceptions as `KaloscopeException` with specific error codes.

    See https://sanic.dev/en/guide/best-practices/exceptions.html for more details.

    Args:
        request: Request object.
        exception: Exception object.

    Raises:
        KaloscopeException: Wrapped exception.

    Returns:
        The `404.html` page for all `404` errors.
    """
    if isinstance(exception, NotFound):
        # return the frontend 404.html for all 404 errors
        return await file(ROOT_PATH / "frontend/build/404.html")

    if request.route:
        # set the error format to JSON for all routes
        request.route.extra.error_format = "json"

    # wrap the exception as KaloscopeException
    if not isinstance(exception, KaloscopeException):
        if isinstance(exception, ValidationError):
            msg = exception.extra.get("exception") if exception.extra else None
            logger.error(f"Validation error: {Colors.RED}%s{Colors.END}", msg)
            exception = BadRequestException()
        elif isinstance(exception, SanicException):
            exception = KaloscopeException(exception.message, exception.status_code)
        else:
            exception = KaloscopeException(ErrorCode.INTERNAL_SERVER_ERROR)

    raise exception
