from datetime import datetime, timedelta
from fnmatch import fnmatch
from multiprocessing.managers import DictProxy
from multiprocessing.synchronize import Lock

from sanic import HTTPResponse, Request, Sanic, json
from sanic.response import JSONResponse
from tortoise import timezone

from app.core.constants import ENCODING, MCP_PATH, SESSION_ID, URL_PREFIX
from app.core.decorators import require_browser_admin
from app.core.exceptions import ErrorCode, UnauthorizedException
from app.models.user import UserInfo, UserSession
from app.services.mcp import MCPAccessTokenService

FRONTEND_NO_CACHE = "no-store, no-cache, must-revalidate, max-age=0"
FRONTEND_NO_CACHE_PATHS = {
    "/",
    "/index.html",
    "/404.html",
    "/service-worker.js",
    "/manifest.webmanifest",
    "/_app/version.json",
}


def _active_session(
    sessions: dict[str, UserInfo] | DictProxy[str, UserInfo], token: str, now: datetime
) -> UserInfo:
    """Look up a browser session and discard it if it has expired.

    Args:
        sessions: Browser sessions shared by the workers.
        token: Session ID supplied by the client.
        now: Time at which to evaluate expiry.

    Returns:
        The active session for this token.

    Raises:
        UnauthorizedException: If the session is absent or has expired.
    """
    user = sessions.get(token)
    if user is None:
        raise UnauthorizedException
    if user.expire_at < now:
        sessions.pop(token, None)
        raise UnauthorizedException(ErrorCode.LOGIN_EXPIRED)
    return user


async def on_request(request: Request):
    """Authenticate the request and retain the browser session ID used for it.

    Args:
        request: Request whose path determines the accepted credential type.

    Raises:
        UnauthorizedException: If the required credential is absent or invalid.
        ForbiddenException: If the account lacks current administrator access for AI.
    """
    app = request.app
    # check if the request path is in the exclude paths
    if not request.path.startswith(URL_PREFIX):
        return
    if request.path == MCP_PATH:
        request.ctx.user = await MCPAccessTokenService.authenticate(
            request.token,
            client_ip=request.client_ip,
            user_agent=request.headers.get("User-Agent"),
        )
        request.ctx.mcp_authenticated = True
        return
    for path in app.config.AUTH_EXCLUDE_PATHS:
        if fnmatch(request.path, URL_PREFIX + path):
            return
    # check if the token is in the request
    token = request.token or request.cookies.get(SESSION_ID)
    if not token:
        raise UnauthorizedException
    shared = app.shared_ctx
    # a cached browser session can outlive its administrator grant
    if request.path.startswith(
        (f"{URL_PREFIX}/assistant/", f"{URL_PREFIX}/mcp/", f"{URL_PREFIX}/ai/")
    ):
        with shared.session_updates_lock:
            user = _active_session(shared.sessions, token, timezone.now())
        await require_browser_admin(user)
    # a concurrent logout can revoke the session during the role check
    with shared.session_updates_lock:
        now = timezone.now()
        user = _active_session(shared.sessions, token, now)
        user.expire_at = now + timedelta(hours=app.config.TOKEN_EXPIRATION_HOURS)
        user.last_activity = now
        shared.sessions[token] = user
    request.ctx.user = user
    request.ctx.session_id = token


async def on_response(request: Request, response) -> HTTPResponse | None:
    """Wrap API responses and refresh cookies for active browser sessions.

    Args:
        request: Request object.
        response: Outgoing response before API wrapping or cookie renewal.

    Returns:
        Wrapped response, or `None` for responses outside this middleware's scope.
    """
    if not isinstance(response, HTTPResponse):
        return None

    set_cache_headers(request, response)

    token = getattr(request.ctx, "session_id", None)
    if (
        token
        and 200 <= response.status < 300
        and (user := request.app.shared_ctx.sessions.get(token))
    ):
        response.add_cookie(
            SESSION_ID, token, expires=user.expire_at, secure=False, httponly=True
        )

    if request.server_path.startswith(URL_PREFIX) and response.status == 200:
        if isinstance(response, JSONResponse):
            data = response.raw_body
        elif response.content_type and response.content_type.startswith("text/plain"):
            data = response.body.decode(ENCODING) if response.body else ""
        else:
            return response
        # wrap the json or text response with a standard format
        ctx = request.ctx
        wrapped = json(
            {
                "request_id": request.id,
                "status": response.status,
                "message": ctx.message if hasattr(ctx, "message") else "",
                "data": data,
            }
        )
        wrapped.headers = response.headers
        return wrapped

    return response


def set_cache_headers(request: Request, response: HTTPResponse):
    """Prevent stale frontend shells from surviving deployments.

    Args:
        request: Request object.
        response: Response object.
    """
    if request.path.startswith(URL_PREFIX):
        return

    is_html = bool(
        response.content_type and response.content_type.startswith("text/html")
    )
    if request.path not in FRONTEND_NO_CACHE_PATHS and not is_html:
        return

    response.headers["Cache-Control"] = FRONTEND_NO_CACHE
    response.headers["Pragma"] = "no-cache"
    response.headers["Expires"] = "0"


class SessionHolder:
    """A class to hold user sessions in memory and persist them to the database."""

    def __init__(self, app: Sanic):
        self._sessions: dict[str, UserInfo] = app.shared_ctx.sessions
        self._sessions_lock: Lock = app.shared_ctx.sessions_lock

    @staticmethod
    def get_sessions() -> DictProxy[str, UserInfo]:
        """Get shared user sessions.

        Returns:
            User sessions dictionary.
        """
        return Sanic.get_app().shared_ctx.sessions

    async def load(self):
        """Load user sessions from the database."""
        if self._sessions_lock.acquire(block=False):
            try:
                sessions = await UserSession.all()
                if not sessions:
                    return
                for session in sessions:
                    user_info = UserInfo.model_validate(session.user_info)
                    self._sessions[session.session_id] = user_info
                await UserSession.all().delete()
            finally:
                self._sessions_lock.release()

    async def save(self):
        """Save user sessions to the database."""
        if self._sessions_lock.acquire(block=False):
            try:
                if not self._sessions:
                    return
                await UserSession.bulk_create(
                    [
                        UserSession(session_id=session_id, user_info=user_info)
                        for session_id, user_info in self._sessions.items()
                    ]
                )
                self._sessions.clear()
            finally:
                self._sessions_lock.release()
