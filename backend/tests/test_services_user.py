"""Tests for accounts, user preferences, and history retention."""

import asyncio
import sqlite3
from collections.abc import AsyncGenerator
from contextlib import asynccontextmanager, closing
from datetime import UTC, datetime, timedelta
from http.cookies import SimpleCookie
from threading import Lock
from uuid import uuid4

import httpx
import pytest
from pydantic import ValidationError
from sanic import Sanic
from sanic.response import BaseHTTPResponse
from tortoise import connections, timezone

from app.core.constants import SESSION_ID
from app.core.exceptions import KaloscopeException, error_handler
from app.core.middleware import SessionHolder, on_request, on_response
from app.models.user import (
    HistoryEntry,
    HistoryType,
    User,
    UserHistory,
    UserInfo,
    UserPreference,
    UserRole,
)
from app.routes.auth import auth
from app.routes.user import user as user_blueprint
from app.services.user import UserHistoryService, UserService
from app.utils.crypto import encrypt
from app.utils.json import dumps
from tests.helpers import memory_db


@asynccontextmanager
async def _client(
    monkeypatch: pytest.MonkeyPatch,
) -> AsyncGenerator[tuple[httpx.AsyncClient, Sanic]]:
    """Exercise user routes without production startup listeners.

    Args:
        monkeypatch: Fixture binding services to this test application.

    Yields:
        The HTTP client and isolated application with in-memory sessions.
    """
    original_dumps = BaseHTTPResponse._dumps
    app = Sanic(f"user_{uuid4().hex}", configure_logging=False, dumps=dumps)
    app.config.AUTO_EXTEND = False
    app.config.TOUCHUP = False
    app.config.AUTH_EXCLUDE_PATHS = ["/auth/login", "/user/count", "/user/create_admin"]
    app.config.TOKEN_EXPIRATION_HOURS = 1
    app.shared_ctx.sessions = {}
    app.shared_ctx.session_updates_lock = Lock()
    monkeypatch.setattr(UserService, "app_config", classmethod(lambda cls: app.config))
    monkeypatch.setattr(
        UserService, "shared_ctx", classmethod(lambda cls: app.shared_ctx)
    )
    monkeypatch.setattr(
        SessionHolder, "get_sessions", staticmethod(lambda: app.shared_ctx.sessions)
    )
    app.blueprint(auth, url_prefix="/_api/auth")
    app.blueprint(user_blueprint, url_prefix="/_api/user")
    app.register_middleware(on_request, "request")
    app.register_middleware(on_response, "response")
    app.error_handler.add(Exception, error_handler)
    app.asgi = True
    try:
        await app._startup()
        async with httpx.AsyncClient(
            transport=httpx.ASGITransport(app=app), base_url="http://test"
        ) as client:
            yield client, app
    finally:
        Sanic.unregister_app(app)
        BaseHTTPResponse._dumps = original_dumps


@pytest.mark.parametrize("value", [-2, True, False, "3", "-1", 1.0, 1.5, None, []])
def test_retention_invalid(value):
    with pytest.raises(ValidationError):
        UserPreference.model_validate({"key": "read_records", "value": value})


@pytest.mark.parametrize(
    "preferences",
    [None, {}, {"watch_records": 0}, {"watch_records": 3}],
)
def test_retention_defaults(preferences):
    async def run():
        async with memory_db():
            user = await User.create(
                username="Reader",
                password="unused",
                role=UserRole.USER,
                preferences=preferences,
            )
            expected = {
                HistoryType.SEARCH: 3,
                HistoryType.VIDEO: (preferences or {}).get("watch_records", -1),
                HistoryType.TEXT: -1,
                HistoryType.IMAGE: -1,
            }
            for rel_type, days in expected.items():
                assert (
                    await UserHistoryService.retention_days(user.id, rel_type) == days
                )
                assert await UserHistoryService.retention_days(999, rel_type) == 0
            await user.refresh_from_db()
            assert user.preferences == preferences

    asyncio.run(run())


@pytest.mark.parametrize("value", [True, False, "3", -2, None])
def test_retention_stored_invalid(value):
    async def run():
        async with memory_db():
            user = await User.create(
                username="Reader",
                password="unused",
                role=UserRole.USER,
                preferences=dict.fromkeys(
                    ["search_records", "watch_records", "read_records"], value
                ),
            )
            for rel_type in HistoryType:
                assert await UserHistoryService.retention_days(user.id, rel_type) == 0

    asyncio.run(run())


@pytest.mark.parametrize("rel_type", list(HistoryType))
@pytest.mark.parametrize("days", [-1, 0, 3, 10**10])
def test_history_cleanup(monkeypatch, rel_type, days):
    now = datetime.now(UTC)
    monkeypatch.setattr(timezone, "now", lambda: now)

    async def run():
        async with memory_db():
            user = await User.create(
                username="Reader",
                password="unused",
                role=UserRole.USER,
                preferences=dict.fromkeys(
                    ["search_records", "watch_records", "read_records"], days
                ),
            )
            other = await User.create(
                username="Other",
                password="unused",
                role=UserRole.USER,
            )
            expected = set()
            for owner in (user, other):
                for kind in HistoryType:
                    for age in (0, 3, 4, 1000):
                        history = await UserHistory.create(
                            user=owner, rel_type=kind, rel_id=age
                        )
                        await UserHistory.filter(id=history.id).update(
                            updated_at=now - timedelta(days=age)
                        )
                        if (
                            owner.id != user.id
                            or kind != rel_type
                            or (days != 0 and (days == -1 or age <= days))
                        ):
                            expected.add(history.id)

            await UserHistoryService.clean_expired(user.id, rel_type)
            assert set(await UserHistory.all().values_list("id", flat=True)) == expected

    asyncio.run(run())


@pytest.mark.parametrize("rel_type", [HistoryType.SEARCH, HistoryType.VIDEO])
@pytest.mark.parametrize("days", [-1, 0, 7])
def test_history_record(monkeypatch, rel_type, days):
    now = datetime.now(UTC)
    monkeypatch.setattr(timezone, "now", lambda: now)

    async def run():
        async with memory_db():
            user = await User.create(
                username="Reader",
                password="unused",
                role=UserRole.USER,
                preferences={"search_records": days, "watch_records": days},
            )
            session = UserInfo(
                id=user.id,
                login_id="test",
                username=user.username,
                avatar=None,
                role=user.role,
                preferences=user.preferences or {},
                client_ip="127.0.0.1",
                login_at=now,
                expire_at=now + timedelta(hours=1),
                last_activity=now,
            )
            entry = HistoryEntry(
                rel_type=rel_type,
                rel_id=0 if rel_type == HistoryType.SEARCH else 1,
                keyword="Query",
                position=10,
                percentage=20,
            )
            first = await UserHistoryService.record(session, entry)
            if days == 0:
                assert first is None
                assert await UserHistory.all().count() == 0
                return
            assert first is not None
            await UserHistory.filter(id=first.id).update(
                updated_at=now - timedelta(days=30)
            )
            entry.position = 25
            entry.percentage = 50
            updated = await UserHistoryService.record(session, entry)
            assert updated is not None and updated.id == first.id
            assert updated.repetitions == 1
            assert updated.updated_at == now
            assert updated.locator is None
            if rel_type == HistoryType.VIDEO:
                assert (updated.position, updated.percentage) == (25, 50)
            else:
                assert updated.keyword == "Query"
            await UserHistoryService.clean_expired(user.id, rel_type)
            assert await UserHistory.all().count() == 1
            await User.filter(id=user.id).update(
                preferences={"search_records": 0, "watch_records": 0}
            )
            assert await UserHistoryService.record(session, entry) is None
            assert await UserHistory.all().count() == 1
            await UserHistoryService.clean_expired(user.id, rel_type)
            assert await UserHistory.all().count() == 0

    asyncio.run(run())


@pytest.mark.parametrize("role", [UserRole.ADMIN, UserRole.USER])
def test_profile_role(monkeypatch, role):
    async def run():
        async with memory_db(), _client(monkeypatch) as (client, _):
            user = await User.create(
                username="Member", password=encrypt("test-password"), role=role
            )
            login = await client.post(
                "/_api/auth/login",
                data={"username": user.username, "password": "test-password"},
            )
            token = login.json()["data"]["token"]
            changed = UserRole.USER if role == UserRole.ADMIN else UserRole.ADMIN
            await User.filter(id=user.id).update(role=changed)
            profile = await client.get(
                "/_api/auth/current", headers={"Authorization": f"Bearer {token}"}
            )
            assert profile.json()["data"]["role"] == UserRole.USER

    asyncio.run(run())


@pytest.mark.parametrize("existing_member", [False, True])
def test_first_setup(monkeypatch, existing_member):
    async def run():
        async with memory_db(), _client(monkeypatch) as (client, _):
            form = {
                "username": "First",
                "password": "sample-pass",
                "confirm_pwd": "sample-pass",
            }
            if existing_member:
                await User.create(
                    username="Member", password="unused", role=UserRole.USER
                )
            else:
                response = await client.post("/_api/user/create_admin", data=form)
                assert response.status_code == 204
                account = await User.get(username="First")
                assert account.role == UserRole.ADMIN and account.password == encrypt(
                    "sample-pass"
                )

            response = await client.post(
                "/_api/user/create_admin", data=form | {"username": "Later"}
            )

            assert response.status_code == 409
            assert response.json()["message"] == "setup_already_completed"
            assert await User.all().count() == 1
            assert not await User.exists(username="Later")

    asyncio.run(run())


def test_concurrent_setup():
    async def run():
        async with memory_db():
            names = ["First", "Second"]
            results = await asyncio.gather(
                *(
                    UserService.create_initial_admin(name, "sample-pass")
                    for name in names
                ),
                return_exceptions=True,
            )
            winner = await User.get()
            assert winner.role == UserRole.ADMIN
            assert results.count(None) == 1
            assert names[results.index(None)] == winner.username
            (conflict,) = (result for result in results if result is not None)
            assert isinstance(conflict, KaloscopeException)
            assert (
                conflict.status_code == 409
                and conflict.message == "setup_already_completed"
            )

    asyncio.run(run())


def test_setup_competing_writer(tmp_path):
    async def run():
        path = tmp_path / "accounts.sqlite3"
        async with memory_db(f"sqlite://{path}"):
            started = asyncio.Event()
            loop = asyncio.get_running_loop()

            def observe(sql):
                if '"user"' in sql:
                    loop.call_soon_threadsafe(started.set)

            async with connections.get("default").acquire_connection() as connection:
                await connection.set_trace_callback(observe)
            with closing(sqlite3.connect(path)) as other:
                other.execute(
                    "INSERT INTO user (username, password, role) VALUES (?, ?, ?)",
                    ("First", "unused", "admin"),
                )
                setup = asyncio.create_task(
                    UserService.create_initial_admin("Second", "sample-pass")
                )
                try:
                    await asyncio.wait_for(started.wait(), timeout=3)
                finally:
                    other.commit()
                    with pytest.raises(KaloscopeException) as error:
                        await setup

            assert (
                error.value.status_code == 409
                and error.value.message == "setup_already_completed"
            )
            assert await User.all().values_list("username", flat=True) == ["First"]

    asyncio.run(run())


@pytest.mark.parametrize(
    "other_admin", [False, True], ids=["last-admin", "second-admin"]
)
def test_protected_accounts(monkeypatch, other_admin):
    async def run():
        async with memory_db(), _client(monkeypatch) as (client, app):
            roles = {"Owner": UserRole.ADMIN, "Member": UserRole.USER}
            if other_admin:
                roles["Other"] = UserRole.ADMIN
            accounts = {}
            tokens = {}
            for name, role in roles.items():
                accounts[name] = await User.create(
                    username=name, password=encrypt("sample-pass"), role=role
                )
                login = await client.post(
                    "/_api/auth/login",
                    data={"username": name, "password": "sample-pass"},
                )
                tokens[name] = login.json()["data"]["token"]
            target = accounts["Other" if other_admin else "Owner"]
            for ids in ([target.id], [accounts["Member"].id, target.id]):
                response = await client.post(
                    "/_api/user/delete",
                    json={"ids": ids},
                    headers={"Authorization": f"Bearer {tokens['Owner']}"},
                )
                assert response.status_code == 403
                assert response.json()["message"] == "admin_delete_forbidden"
                assert set(await User.all().values_list("username", flat=True)) == set(
                    roles
                )
                assert set(app.shared_ctx.sessions) == set(tokens.values())

    asyncio.run(run())


@pytest.mark.parametrize("caller", ["anonymous", "member", "demoted"])
def test_delete_requires_admin(monkeypatch, caller):
    async def run():
        async with memory_db(), _client(monkeypatch) as (client, _):
            target = await User.create(
                username="Member", password="unused", role=UserRole.USER
            )
            headers = {}
            if caller != "anonymous":
                actor = await User.create(
                    username="Actor",
                    password=encrypt("sample-pass"),
                    role=UserRole.ADMIN if caller == "demoted" else UserRole.USER,
                )
                login = await client.post(
                    "/_api/auth/login",
                    data={"username": actor.username, "password": "sample-pass"},
                )
                headers["Authorization"] = f"Bearer {login.json()['data']['token']}"
                if caller == "demoted":
                    await User.filter(id=actor.id).update(role=UserRole.USER)
            response = await client.post(
                "/_api/user/delete", json={"ids": [target.id]}, headers=headers
            )

            assert response.status_code == (401 if caller == "anonymous" else 403)
            assert await User.exists(id=target.id)

    asyncio.run(run())


@pytest.mark.parametrize("username", ["Reader", "Missing"])
def test_invalid_login(monkeypatch, username):
    async def run():
        async with memory_db(), _client(monkeypatch) as (client, app):
            await UserService.create("Reader", "sample-pass")

            response = await client.post(
                "/_api/auth/login",
                data={"username": username, "password": "wrong-pass"},
            )

            assert response.status_code == 401
            assert response.json()["message"] == "login_failed"
            assert SESSION_ID not in client.cookies
            assert not app.shared_ctx.sessions

    asyncio.run(run())


@pytest.mark.parametrize("credentials", ["cookie", "header", "both", "different"])
def test_logout_session(monkeypatch, credentials):
    async def run():
        async with memory_db(), _client(monkeypatch) as (browser, app):
            await User.create(
                username="Reader", password=encrypt("sample-pass"), role=UserRole.USER
            )
            async with httpx.AsyncClient(
                transport=httpx.ASGITransport(app=app), base_url=browser.base_url
            ) as other:
                for device in (browser, other):
                    login = await device.post(
                        "/_api/auth/login",
                        data={"username": "Reader", "password": "sample-pass"},
                    )
                    assert device.cookies[SESSION_ID] == login.json()["data"]["token"]

                current = browser.cookies[SESSION_ID]
                remaining = other.cookies[SESSION_ID]
                headers = {}
                if credentials != "cookie":
                    headers["Authorization"] = f"Bearer {current}"
                if credentials == "header":
                    browser.cookies.clear()
                elif credentials == "different":
                    browser.cookies.update(other.cookies)

                response = await browser.post("/_api/auth/logout", headers=headers)

                assert response.status_code == 204
                assert set(app.shared_ctx.sessions) == {remaining}
                (cookie_header,) = response.headers.get_list("set-cookie")
                cleared = SimpleCookie(cookie_header)[SESSION_ID]
                assert cleared.value == "" and cleared["max-age"] == "0"
                assert cleared["path"] == "/" and not cleared["secure"]
                assert SESSION_ID not in browser.cookies
                assert (await browser.get("/_api/auth/current")).status_code == 401
                profile = await other.get("/_api/auth/current")
                assert profile.json()["data"]["username"] == "Reader"
                assert profile.cookies[SESSION_ID] == remaining

    asyncio.run(run())


@pytest.mark.parametrize("via_route", [True, False])
def test_deleted_sessions(monkeypatch, via_route):
    async def run():
        async with memory_db(), _client(monkeypatch) as (client, app):
            password = "test-password"
            removed_role = UserRole.USER if via_route else UserRole.ADMIN
            for name, role in (("removed", removed_role), ("keeper", UserRole.ADMIN)):
                await User.create(
                    username=name,
                    password=encrypt(password),
                    role=role,
                )
            sessions = app.shared_ctx.sessions
            tokens = []
            for name in ("removed", "removed", "keeper"):
                login = await client.post(
                    "/_api/auth/login", data={"username": name, "password": password}
                )
                tokens.append(login.json()["data"]["token"])
            old, second, keeper = tokens
            account_id = sessions[old].id
            if via_route:
                response = await client.post(
                    "/_api/user/delete",
                    headers={"Authorization": f"Bearer {keeper}"},
                    json={"ids": [str(account_id)]},
                )
                assert response.is_success
                assert set(sessions) == {keeper}
                assert await User.filter(role=UserRole.ADMIN).count() == 1
            else:
                await User.filter(id=account_id).delete()

            for token in (old, second):
                response = await client.get(
                    "/_api/auth/current", headers={"Authorization": f"Bearer {token}"}
                )
                assert response.status_code == 401
            assert set(sessions) == {keeper}
            response = await client.get(
                "/_api/auth/current", headers={"Authorization": f"Bearer {keeper}"}
            )
            assert response.json()["data"]["username"] == "keeper"

    asyncio.run(run())


@pytest.mark.parametrize(
    "preferences",
    [None, {"watch_records": 3}, {"watch_records": 42}, {"recent_reads": False}],
)
def test_preferences_http(monkeypatch, preferences):
    async def run():
        async with memory_db(), _client(monkeypatch) as (client, app):
            user = await User.create(
                username="Reader",
                password=encrypt("test-password"),
                role=UserRole.USER,
                preferences=preferences,
            )
            other = await User.create(
                username="Other",
                password="unused",
                role=UserRole.USER,
                preferences={"watch_records": 7},
            )
            # old sessions may contain an unsaved watch default and no read setting
            now = timezone.now()
            session = UserInfo(
                id=user.id,
                login_id="legacy",
                username=user.username,
                avatar=None,
                role=user.role,
                preferences={"watch_records": 3} | (preferences or {}),
                client_ip="127.0.0.1",
                login_at=now,
                expire_at=now + timedelta(hours=1),
                last_activity=now,
            )
            app.shared_ctx.sessions["legacy"] = session
            app.shared_ctx.sessions["other"] = session.model_copy(
                update={"id": other.id, "preferences": other.preferences}
            )
            expected = UserService.DEFAULT_PREFERENCES | (preferences or {})
            assert expected["recent_reads"] == (preferences or {}).get(
                "recent_reads", True
            )
            client.headers["Authorization"] = "Bearer legacy"
            response = await client.get("/_api/auth/current")
            assert response.status_code == 200, response.text
            assert response.json()["data"]["preferences"] == expected
            assert session.preferences == ({"watch_records": 3} | (preferences or {}))

            response = await client.post(
                "/_api/auth/login",
                data={"username": user.username, "password": "test-password"},
            )
            assert response.status_code == 200, response.text
            assert response.json()["data"]["user"]["preferences"] == expected
            await user.refresh_from_db()
            assert user.preferences == preferences

            for key, value in (
                ("search_records", True),
                ("watch_records", "3"),
                ("read_records", -2),
                ("vibration", "true"),
                ("recent_reads", 1),
                ("homepage", "/unknown"),
            ):
                response = await client.post(
                    "/_api/user/update_pref", json={"key": key, "value": value}
                )
                assert response.status_code == 400, response.text
            await user.refresh_from_db()
            assert user.preferences == preferences

            denied = await client.post(
                "/_api/user/update_pref",
                json={"key": "homepage", "value": "/downloads"},
            )
            assert denied.status_code == 403
            for key, value in (
                ("read_records", 90),
                ("watch_records", 0),
                ("search_records", -1),
                ("read_records", -1),
                ("watch_records", 42),
                ("vibration", True),
                ("recent_reads", False),
                ("recent_reads", True),
            ):
                response = await client.post(
                    "/_api/user/update_pref", json={"key": key, "value": value}
                )
                assert response.status_code == 200, response.text
                assert response.json()["data"] == {"key": key, "value": value}
                expected[key] = value
                await user.refresh_from_db()
                assert user.preferences == expected
                for active in app.shared_ctx.sessions.values():
                    if active.id == user.id:
                        assert active.preferences == expected
                    else:
                        assert active.preferences == {"watch_records": 7}
            await other.refresh_from_db()
            assert other.preferences == {"watch_records": 7}

            # permanent records still support explicit, user-scoped deletion
            history = await UserHistory.create(
                user=user, rel_type=HistoryType.SEARCH, rel_id=0, keyword="Old query"
            )
            await UserHistory.filter(id=history.id).update(
                updated_at=now - timedelta(days=1000)
            )
            other_history = await UserHistory.create(
                user=other, rel_type=HistoryType.SEARCH, rel_id=0, keyword="Other query"
            )
            response = await client.get(
                "/_api/user/history/list", params={"rel_type": "search"}
            )
            assert response.status_code == 200, response.text
            assert [item["id"] for item in response.json()["data"]["items"]] == [
                history.id
            ]
            response = await client.post(
                "/_api/user/history/delete",
                json={"ids": [history.id, other_history.id]},
            )
            assert response.status_code == 204, response.text
            assert not await UserHistory.filter(id=history.id).exists()
            assert await UserHistory.filter(id=other_history.id).exists()

            # logging in again reads the saved values rather than the defaults
            response = await client.post(
                "/_api/auth/login",
                data={"username": user.username, "password": "test-password"},
            )
            assert response.status_code == 200, response.text
            assert response.json()["data"]["user"]["preferences"] == expected
            assert UserService.DEFAULT_PREFERENCES["watch_records"] == -1
            assert UserService.DEFAULT_PREFERENCES["search_records"] == 3
            assert UserService.DEFAULT_PREFERENCES["recent_reads"] is True

    asyncio.run(run())


def test_legacy_display_preferences():
    stored = {
        "homepage": "/downloads",
        "recent_reads": {},
        "vibration": "true",
        "watch_records": 7,
    }
    prefs = UserService.preferences_for(stored, UserRole.USER)

    assert prefs["homepage"] == "/dashboard"
    assert prefs["recent_reads"] is True and prefs["vibration"] is False
    assert prefs["watch_records"] == 7
    assert (
        UserService.preferences_for(stored, UserRole.ADMIN)["homepage"] == "/downloads"
    )
