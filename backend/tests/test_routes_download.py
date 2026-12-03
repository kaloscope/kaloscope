"""Unit tests for download routes."""

import asyncio
import inspect
import json
from types import SimpleNamespace
from typing import Any, cast
from unittest.mock import AsyncMock, Mock

import httpx
import pytest
from sanic import Request, Sanic
from sanic.compat import Header
from sanic.models.protocol_types import TransportProtocol
from tortoise.exceptions import DoesNotExist

from app.core.dl.endpoint import Endpoint
from app.routes import download as download_routes
from app.services import download as download_service
from tests.helpers import call_route, response_json
from tests.test_download_plan_authoring import isolate as isolate
from tests.test_download_task_actions import downloads


@pytest.fixture
def application():
    app = Sanic("download-action-route-test", configure_logging=False)
    try:
        yield app
    finally:
        Sanic.unregister_app(app)


async def post_action(app, env, name, ids, **options):
    """Submit a task control through its authenticated, validated route.

    Args:
        app: Sanic app serving this request.
        env: Isolated downloader environment and administrator.
        name: Action endpoint name.
        ids: Submitted task identifiers.
        **options: Additional JSON fields for the action.

    Returns:
        Route response before middleware wraps the body.
    """
    request = Request(
        url_bytes=f"/_api/download/{name}".encode(),
        headers=Header({"content-type": "application/json"}),
        version="1.1",
        method="POST",
        transport=cast(TransportProtocol, None),
        app=app,
    )
    request.body = json.dumps({"ids": ids, **options}).encode()
    request.ctx.user = env.owner
    app.ctx.dl_syncer = env.syncer
    return await call_route(getattr(download_routes, f"{name}_tasks"), request)


@pytest.mark.parametrize(
    ("name", "ids", "statuses"),
    [
        ("pause", [21, 24, 22], ["completed", "accepted", "failed"]),
        ("start", [22, 26, 21], ["completed", "accepted", "failed"]),
        ("retry", [25, 21], ["accepted", "failed"]),
        (
            "delete",
            [21, "021", 999, 24, "bad"],
            ["completed", "failed", "accepted", "failed"],
        ),
    ],
)
def test_batch_actions(application, isolate, monkeypatch, name, ids, statuses):
    async def run():
        async with downloads(monkeypatch) as env:
            options = {"local": True} if name == "delete" else {}
            response = await post_action(application, env, name, ids, **options)
            assert response.status == 200
            results = response_json(response)
            assert [item["status"] for item in results] == statuses
            assert [item["id"] for item in results] == [id for id in ids if id != "021"]
            assert all(item["reason"] for item in results if item["status"] == "failed")
            if name == "delete":
                assert results[1]["reason"] == "not_found"
                assert results[-1]["reason"] == "bad_request"
                assert len(env.remote.requests) == 1
                assert env.remote.requests[0][1]["deleteFiles"] == "true"
                assert env.syncer._task_actions[24][2] is True

    asyncio.run(run())


@pytest.mark.parametrize(
    ("failure", "status", "reason"),
    [
        (403, "failed", "downloader_rejected"),
        (httpx.ConnectError, "failed", "downloader_unreachable"),
        (httpx.ReadTimeout, "uncertain", "outcome_unknown"),
    ],
)
def test_driver_failure(application, isolate, monkeypatch, failure, status, reason):
    async def run():
        async with downloads(monkeypatch) as env:
            env.remote.failure = failure
            result = response_json(
                await post_action(application, env, "delete", [21, 24])
            )
            assert result == [
                {"id": 21, "status": status, "reason": reason},
                {"id": 24, "status": "accepted"},
            ]
            assert len(env.remote.requests) == 1

    asyncio.run(run())


def test_single_action(application, isolate, monkeypatch):
    async def run():
        async with downloads(monkeypatch) as env:
            assert (await post_action(application, env, "pause", [21])).status == 204
            with pytest.raises(DoesNotExist):
                await post_action(application, env, "delete", [999])
            reported = await post_action(application, env, "delete", [999], report=True)
            assert response_json(reported) == [
                {"id": 999, "status": "failed", "reason": "not_found"}
            ]

    asyncio.run(run())


def test_retry_failed_deletion(application, isolate, monkeypatch):
    async def run():
        async with downloads(monkeypatch) as env:
            publish = Mock(wraps=env.syncer.publish)
            monkeypatch.setattr(env.syncer, "publish", publish)
            env.remote.failure = 403
            before = response_json(
                await post_action(application, env, "delete", [21, 24], local=True)
            )
            env.remote.failure = None
            remaining = [item["id"] for item in before if item["status"] == "failed"]
            after = response_json(
                await post_action(
                    application, env, "delete", remaining, local=True, report=True
                )
            )
            assert after == [{"id": 21, "status": "completed"}]
            assert not await download_service.DownloadTask.exists(id=21)
            assert await download_service.DownloadTask.exists(id=24)
            assert [params["deleteFiles"] for _, params in env.remote.requests] == [
                "true",
                "true",
            ]
            publish.assert_called_once()

    asyncio.run(run())


def test_queue_delivery(application, isolate, monkeypatch):
    async def run():
        async with downloads(monkeypatch) as env:
            monkeypatch.setattr(
                env.syncer, "publish", Mock(side_effect=OSError("wake failed"))
            )
            pause = await post_action(application, env, "pause", [24], report=True)
            delete = await post_action(application, env, "delete", [24], report=True)
            assert response_json(pause) == [
                {"id": 24, "status": "uncertain", "reason": "outcome_unknown"}
            ]
            assert response_json(delete) == [{"id": 24, "status": "accepted"}]

    asyncio.run(run())


def test_openlist_tools():
    requests = []

    def handler(request):
        requests.append(
            (request.method, str(request.url), "authorization" in request.headers)
        )
        return httpx.Response(
            200,
            json={
                "code": 200,
                "message": "success",
                "data": ["Future Tool", "Cloud Tool"],
            },
        )

    async def run():
        async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as client:
            request = SimpleNamespace(
                app=SimpleNamespace(ctx=SimpleNamespace(httpx=client)),
                args={"path": "/Cloud/Kaloscope"},
            )
            body = Endpoint(
                protocol="https",
                host="OpenList.Example.COM",
                port=443,
                path="/root/api/",
            )
            route = inspect.unwrap(cast(Any, download_routes.get_openlist_tools))
            return await route(request, body)

    response = asyncio.run(run())

    assert json.loads(response.body) == ["Future Tool", "Cloud Tool"]
    assert requests == [
        (
            "GET",
            "https://openlist.example.com/root/api/public/offline_download_tools?path=%2FCloud%2FKaloscope",
            False,
        )
    ]


def test_validate_downloader(monkeypatch):
    source = "https://example.com/file.iso?token=secret"
    driver = SimpleNamespace(source_types=frozenset({"raw"}))
    downloader_model = SimpleNamespace(
        get=AsyncMock(return_value=SimpleNamespace(config="invalid"))
    )
    magnet_probe = AsyncMock(return_value=None)
    monkeypatch.setattr(download_service, "Downloader", downloader_model)
    monkeypatch.setattr(download_service, "decrypt_config", lambda config: config)
    monkeypatch.setattr(download_service, "load_driver", lambda _config: driver)
    monkeypatch.setattr(download_service, "standardize_magnet", magnet_probe)
    request = SimpleNamespace(
        body=source.encode(),
        args={"downloader_id": "2"},
    )

    handler = inspect.unwrap(cast(Any, download_routes.valid_magnet_link))
    response = asyncio.run(handler(request))

    assert json.loads(response.body) is True
    magnet_probe.assert_not_awaited()


def test_validate_magnet(monkeypatch):
    magnet_probe = AsyncMock(return_value=SimpleNamespace())
    monkeypatch.setattr(download_routes, "standardize_magnet", magnet_probe)
    request = SimpleNamespace(body=b"legacy-magnet", args={})

    handler = inspect.unwrap(cast(Any, download_routes.valid_magnet_link))
    response = asyncio.run(handler(request))

    assert json.loads(response.body) is True
    magnet_probe.assert_awaited_once_with("legacy-magnet")
