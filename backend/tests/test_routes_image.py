"""Unit tests for cached and proxied image routes."""

import asyncio
import gzip
import zlib
from base64 import b64decode
from collections.abc import Awaitable, Callable
from types import SimpleNamespace
from typing import cast
from urllib.parse import urlencode

import httpx
import pytest
from sanic import HTTPResponse, Request, Sanic
from sanic.compat import Header
from sanic.models.protocol_types import TransportProtocol
from sanic.response import ResponseStream

from app.core.config import KaloscopeConfig
from app.core.exceptions import KaloscopeException
from app.models.user import UserRole
from app.routes import image as routes

APP_NAME = "image-route-test"
URL = "https://example.test/covers/a.png"
PNG = b64decode(
    "iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAIAAACQd1PeAAAADElEQVR4nGP4"
    "//8/AAX+Av4N70a4AAAAAElFTkSuQmCC"
)
GIF = b64decode("R0lGODlhAQABAIAAAAAAAP///yH5BAEAAAAALAAAAAABAAEAAAIBRAA7")
SVG = b'<svg xmlns="http://www.w3.org/2000/svg"><desc>' + b"x" * 1024 + b"</desc></svg>"


@pytest.fixture(autouse=True)
def application():
    app = Sanic(APP_NAME, configure_logging=False)
    try:
        yield app
    finally:
        Sanic.unregister_app(app)


@pytest.fixture
def images(tmp_path, monkeypatch):
    directory = tmp_path / "workspace" / "images"
    (directory / "icons").mkdir(parents=True)
    (directory / "icons" / "logo.png").write_bytes(b"logo")
    (tmp_path / "workspace" / "secret.png").write_bytes(b"secret")
    monkeypatch.setattr(KaloscopeConfig, "get_workspace", lambda _name: str(directory))
    return directory


def request(**query: object) -> Request:
    """Create a real Sanic request for the image proxy route.

    The caller is an administrator, so the public-address policy covered in
    `tests/test_routes_proxy.py` performs no DNS lookup here.

    Args:
        **query: Query parameters for `RemoteProxy`.

    Returns:
        Request suitable for the validation decorator.
    """
    result = Request(
        url_bytes=f"/_api/image/proxy?{urlencode(query)}".encode(),
        headers=Header({}),
        version="1.1",
        method="GET",
        transport=cast(TransportProtocol, None),
        app=Sanic.get_app(APP_NAME),
    )
    result.ctx.user = SimpleNamespace(role=UserRole.ADMIN)
    return result


async def proxy(
    handler, *, headers: dict[str, str] | None = None, **query: object
) -> tuple[HTTPResponse, bytes]:
    """Call the image proxy against a fake upstream and drain any stream.

    Args:
        handler: Mock transport handler for upstream image requests.
        headers: Optional incoming request headers.
        **query: Query parameters for `RemoteProxy`.

    Returns:
        Response and the bytes it served.
    """
    async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as client:
        Sanic.get_app(APP_NAME).ctx.httpx = client
        callback = cast(
            Callable[[Request], Awaitable[HTTPResponse]], routes.proxy_remote_image
        )
        incoming = request(**query)
        if headers:
            incoming.headers.update(headers)
        response = await callback(incoming)
        if not isinstance(response, ResponseStream):
            return response, response.body or b""
        chunks: list[bytes] = []

        async def write(chunk: bytes):
            chunks.append(chunk)

        stream = SimpleNamespace(response=HTTPResponse(), write=write)
        await response.streaming_fn(cast(ResponseStream, stream))
        return stream.response, b"".join(chunks)


def upstream(_):
    return httpx.Response(200, stream=httpx.ByteStream(PNG))


def offline(_):
    pytest.fail("A local image must not contact the upstream server")


def test_local(images):
    response, body = asyncio.run(proxy(offline, url="icons/logo.png"))

    assert response.status == 200
    assert body == b"logo"


@pytest.mark.parametrize("url", ["../secret.png", "icons/../../secret.png"])
def test_local_escape(images, url):
    response, body = asyncio.run(proxy(offline, url=url))

    assert response.status == 404
    assert body == b""


def test_absolute_escape(images):
    url = str(images.parent / "secret.png")

    response, body = asyncio.run(proxy(offline, url=url))

    assert response.status == 404
    assert body == b""


def test_store(images):
    _, body = asyncio.run(
        proxy(upstream, url="https://example.test/covers/a.png", store=True)
    )

    assert body == PNG
    assert (images / "example.test" / "covers" / "a.png").read_bytes() == PNG


def test_store_escape(images):
    _, body = asyncio.run(
        proxy(upstream, url="http://example.test/../../../escaped.png", store=True)
    )

    assert body == PNG
    assert not any(images.parent.parent.rglob("escaped.png"))


@pytest.mark.parametrize(
    ("status", "headers", "body"),
    [
        (503, {"Content-Type": "text/plain"}, b"Temporary outage"),
        (404, {"Content-Type": "image/png"}, PNG),
        (206, {"Content-Range": "bytes 0-7/69"}, PNG[:8]),
        (200, {"Content-Range": "bytes 0-7/69"}, PNG[:8]),
        (200, {"Content-Type": "text/html"}, b"<html>Unavailable</html>"),
        (200, {"Content-Type": "image/png"}, b"<html>Unavailable</html>"),
        (
            200,
            {"Content-Type": "image/svg+xml"},
            b" \n<!doctype html><html>Login</html>",
        ),
        (200, {}, b"Temporary outage"),
        (200, {"Content-Type": "image/png"}, b""),
        (200, {"Content-Length": str(len(PNG) + 5)}, PNG),
    ],
)
def test_store_recovery(images, status, headers, body):
    responses = [
        httpx.Response(status, headers=headers, stream=httpx.ByteStream(body)),
        httpx.Response(
            200, headers={"Content-Type": "image/png"}, stream=httpx.ByteStream(PNG)
        ),
    ]

    async def run():
        first, received = await proxy(
            lambda _: responses.pop(0),
            url=URL,
            store=True,
            headers={"Range": "bytes=0-7"} if status == 206 else None,
        )
        assert (first.status, received) == (status, body)
        if "Content-Range" in headers:
            assert first.headers["content-range"] == headers["Content-Range"]
        assert not (images / "example.test" / "covers" / "a.png").exists()

        recovered, received = await proxy(
            lambda _: responses.pop(0), url=URL, store=True
        )
        assert (recovered.status, received) == (200, PNG)
        cached, received = await proxy(offline, url=URL, store=True)
        assert (cached.status, received) == (200, PNG)
        assert cached.headers["cache-control"] == "max-age=31536000"
        assert not responses

    asyncio.run(run())


@pytest.mark.parametrize("outcome", ["complete", "disconnect", "cancel"])
def test_store_in_progress(images, outcome):
    target = images / "example.test" / "covers" / "a.png"
    first_chunk = b'<svg xmlns="http://www.w3.org/2000/svg"><desc>' + b"x" * (
        256 * 1024
    )
    last_chunk = b"</desc></svg>"

    async def run():
        started, release = asyncio.Event(), asyncio.Event()

        class PausedImage(httpx.AsyncByteStream):
            async def __aiter__(self):
                yield first_chunk
                started.set()
                await release.wait()
                if outcome == "disconnect":
                    raise httpx.ReadError("Upstream closed the connection")
                yield last_chunk

        task = asyncio.create_task(
            proxy(
                lambda _: httpx.Response(
                    200, headers={"Content-Type": "image/svg+xml"}, stream=PausedImage()
                ),
                url=URL,
                store=True,
            )
        )
        try:
            await asyncio.wait_for(started.wait(), 5)
            assert not target.exists()
            _, body = await proxy(
                lambda _: httpx.Response(200, stream=httpx.ByteStream(GIF)),
                url=URL,
                store=True,
            )
            assert body == target.read_bytes() == GIF
            assert (await proxy(offline, url=URL))[1] == GIF

            if outcome == "cancel":
                task.cancel()
                with pytest.raises(asyncio.CancelledError):
                    await task
            else:
                release.set()
                if outcome == "disconnect":
                    with pytest.raises(KaloscopeException):
                        await task
                else:
                    _, body = await task
                    assert body == first_chunk + last_chunk
        finally:
            release.set()
            await asyncio.gather(task, return_exceptions=True)
        _, body = await proxy(offline, url=URL, store=True)
        assert body == (first_chunk + last_chunk if outcome == "complete" else GIF)
        assert list(target.parent.iterdir()) == [target]

    asyncio.run(run())


def test_store_disconnect(images):
    class Broken(httpx.AsyncByteStream):
        async def __aiter__(self):
            yield PNG[:16]
            raise httpx.ReadError("Connection lost before the second chunk")

    async def run():
        with pytest.raises(KaloscopeException):
            await proxy(
                lambda _: httpx.Response(200, stream=Broken()), url=URL, store=True
            )
        directory = images / "example.test" / "covers"
        assert list(directory.iterdir()) == []
        assert (await proxy(upstream, url=URL, store=True))[1] == PNG
        assert (await proxy(offline, url=URL))[1] == PNG

    asyncio.run(run())


@pytest.mark.parametrize(
    ("name", "media_type", "payload", "encoding"),
    [
        ("a.png", "image/png", PNG, "gzip"),
        ("a.svg", "image/svg+xml", SVG, "gzip"),
        ("a.svg", "image/svg+xml", SVG, "GZip, Deflate"),
    ],
)
def test_store_encoded(images, name, media_type, payload, encoding):
    url = f"https://example.test/covers/{name}"
    packed = gzip.compress(payload)
    if encoding == "GZip, Deflate":
        packed = zlib.compress(packed)
    headers = {
        "Content-Type": media_type,
        "Cache-Control": "max-age=3600",
        "Last-Modified": "Wed, 02 Dec 2026 12:00:00 GMT",
    }

    def compressed(_):
        return httpx.Response(
            200,
            headers={
                **headers,
                "Content-Encoding": encoding,
                "Content-Length": str(len(packed)),
                "ETag": '"encoded"',
                "Accept-Ranges": "bytes",
            },
            stream=httpx.ByteStream(packed),
        )

    async def run():
        response, received = await proxy(compressed, url=url, store=True)

        assert response.status == 200
        assert (
            received == (images / "example.test/covers" / name).read_bytes() == payload
        )
        assert "Content-Length" not in response.headers
        assert "Content-Encoding" not in response.headers
        assert "ETag" not in response.headers
        assert "Accept-Ranges" not in response.headers
        assert all(response.headers[name] == value for name, value in headers.items())
        assert (await proxy(offline, url=url))[1] == payload

    asyncio.run(run())


@pytest.mark.parametrize(
    ("status", "store", "encoding"),
    [
        (200, True, None),
        (200, True, "identity"),
        (200, False, "gzip"),
        (206, True, "gzip"),
        (200, True, "unknown, gzip"),
    ],
)
def test_unmodified_representation(images, status, store, encoding):
    packed = gzip.compress(PNG) if encoding and "gzip" in encoding else PNG
    body = packed[:8] if status == 206 else packed
    headers = {
        "Content-Type": "image/png",
        "Content-Length": str(len(body)),
        "ETag": '"original"',
        "Accept-Ranges": "bytes",
    }
    if encoding:
        headers["Content-Encoding"] = encoding
    if status == 206:
        headers["Content-Range"] = f"bytes 0-7/{len(packed)}"
    upstream_response = httpx.Response(
        status, headers=headers, stream=httpx.ByteStream(body)
    )

    response, received = asyncio.run(
        proxy(
            lambda _: upstream_response,
            url=URL,
            store=store,
            headers={"Range": "bytes=0-7"} if status == 206 else None,
        )
    )

    assert (response.status, received) == (status, body)
    assert all(response.headers[name] == value for name, value in headers.items())
    path = images / "example.test/covers/a.png"
    if store and encoding in (None, "identity"):
        assert path.read_bytes() == PNG
    else:
        assert not path.exists()


@pytest.mark.parametrize("directive", ["no-cache", "public, MAX-AGE=0"])
def test_store_refresh(images, directive):
    target = images / "example.test" / "covers" / "a.png"
    target.parent.mkdir(parents=True)
    target.write_bytes(b"Temporary outage")

    async def run():
        headers = {"Cache-Control": directive}
        repaired, body = await proxy(upstream, headers=headers, url=URL, store=True)
        assert repaired.status == 200 and body == target.read_bytes() == PNG

        def outage(request):
            assert request.headers["Cache-Control"] == directive
            return httpx.Response(503, stream=httpx.ByteStream(b"outage"))

        failed, body = await proxy(outage, headers=headers, url=URL, store=True)
        assert (failed.status, body) == (503, b"outage")
        assert (await proxy(offline, url=URL))[1] == target.read_bytes() == PNG

    asyncio.run(run())


@pytest.mark.parametrize(
    ("name", "previous"),
    [
        ("cover", b" \n<!DOCTYPE HTML><html>Service unavailable</html>"),
        ("cover.jpg?proxy=store", b"Temporary outage"),
    ],
)
def test_old_error_document(images, name, previous):
    path = images / "example.test" / name
    path.parent.mkdir()
    path.write_bytes(previous)
    url = f"https://example.test/{name}"

    async def run():
        response, body = await proxy(upstream, url=url, store=True)
        assert (response.status, body) == (200, PNG)
        assert path.read_bytes() == PNG
        assert (await proxy(offline, url=url))[1] == PNG

    asyncio.run(run())


@pytest.mark.parametrize(
    ("media_type", "payload"),
    [
        ("application/octet-stream", PNG),
        ("image/svg+xml; charset=utf-8", b'<svg xmlns="http://www.w3.org/2000/svg"/>'),
    ],
)
def test_store_image_types(images, media_type, payload):
    async def run():
        def success(_):
            return httpx.Response(
                200,
                headers={"Content-Type": media_type},
                stream=httpx.ByteStream(payload),
            )

        assert (await proxy(success, url=URL, store=True))[1] == payload
        assert (await proxy(offline, url=URL))[1] == payload

    asyncio.run(run())


@pytest.mark.parametrize(
    ("directory", "filename", "status"),
    [("icons", "logo", 200), ("..", "secret", 404), ("icons", "missing", 404)],
)
def test_cached(images, directory, filename, status):
    callback = cast(Callable[..., Awaitable[HTTPResponse]], routes.get_image)

    response = asyncio.run(callback(None, directory, filename, "png"))

    assert response.status == status
