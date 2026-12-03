import uuid

from sanic import Blueprint, HTTPResponse, Request, empty, json
from sanic_ext import validate
from tortoise import timezone

from app.core.constants import SESSION_ID
from app.core.exceptions import UnauthorizedException
from app.core.middleware import SessionHolder
from app.models.base import IDs
from app.models.user import User, UserInfo, UserLogin, UserRole
from app.services.user import UserService
from app.utils.dict import remove, values

auth = Blueprint("auth", url_prefix="/auth")


@auth.post("/login")
@validate(form=UserLogin)
async def login(request: Request, body: UserLogin) -> HTTPResponse:
    """Create a browser session and return its token and user profile.

    Args:
        request: Incoming request with session and application context.
        body: Login credentials.

    Returns:
        Login response whose session cookie is issued by the response middleware.
    """
    user = await UserService.login(body.username, body.password)
    token = uuid.uuid4().hex
    # store the user session in the shared context
    sessions = SessionHolder.get_sessions()
    sessions[token] = user
    request.ctx.user = user
    request.ctx.session_id = token
    return json({"token": token, "user": user.model_dump()})


@auth.post("/logout")
async def logout(request: Request) -> HTTPResponse:
    """Revoke the authenticated browser session and clear its cookie.

    Args:
        request: Incoming request with session and application context.

    Returns:
        Empty response expiring the session cookie on its original path.
    """
    shared = request.app.shared_ctx
    with shared.session_updates_lock:
        shared.sessions.pop(request.ctx.session_id, None)
    response = empty()
    response.add_cookie(SESSION_ID, "", max_age=0, secure=False, httponly=True)
    return response


@auth.get("/current")
async def current(request: Request) -> HTTPResponse:
    """Return the profile for the current browser session.

    Args:
        request: Incoming request with session and application context.

    Returns:
        Profile with stored preferences and the session's effective role.

    Raises:
        UnauthorizedException: If the session's account no longer exists.
    """
    session = request.ctx.user
    user = await User.get_or_none(id=session.id)
    if user is None:
        remove(SessionHolder.get_sessions(), vfilter=lambda u: u.id == session.id)
        raise UnauthorizedException

    result = session.model_dump()
    if session.role == UserRole.ADMIN:
        result["role"] = user.role
    result["preferences"] = UserService.preferences_for(
        user.preferences, result["role"]
    )
    return json(result)


@auth.get("/online")
async def online(request: Request) -> HTTPResponse:
    """Get current user's sessions.

    Args:
        request: Incoming request with session and application context.

    Returns:
        Response containing the requested data.
    """
    sessions = SessionHolder.get_sessions()
    # remove expired tokens
    now = timezone.now()
    remove(sessions, vfilter=lambda u: u.expire_at < now)
    # get the current user's sessions
    user: UserInfo = request.ctx.user
    current = values(
        sessions, vfilter=lambda u: u.id == user.id and u.login_id != user.login_id
    )
    current = [user, *sorted(current, key=lambda u: u.login_at, reverse=True)]
    return json([s.model_dump() for s in current])


@auth.post("/kickout")
@validate(json=IDs)
async def kickout(request: Request, body: IDs) -> HTTPResponse:
    """Kick out the specified user sessions.

    Args:
        request: Incoming request with session and application context.
        body: Record IDs to act on.

    Returns:
        Empty response on success.
    """
    user: UserInfo = request.ctx.user
    sessions = SessionHolder.get_sessions()
    remove(sessions, vfilter=lambda u: u.id == user.id and u.login_id in body.ids)
    return empty()
