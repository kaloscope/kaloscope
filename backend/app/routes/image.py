import mimetypes
from contextlib import ExitStack
from pathlib import Path
from tempfile import NamedTemporaryFile
from urllib.parse import urlsplit

import aiofiles
import httpx
from sanic import Blueprint, HTTPResponse, Request, empty, raw
from sanic.log import logger
from sanic.response import ResponseStream
from sanic_ext import validate

from app.core.config import KaloscopeConfig
from app.core.exceptions import ErrorCode, KaloscopeException
from app.core.media.common import ContentError
from app.core.media.raster import image_mime
from app.utils.asyncio import write_in_thread
from app.utils.proxy import (
    PROXY_RESPONSE_HEADERS,
    RemoteProxy,
    proxy_policy,
    proxy_stream,
    remote_proxy_request,
)

image = Blueprint("image")
_IMAGE_PREFIX_BYTES = 512
_DECODABLE_ENCODINGS = {"gzip", "deflate", "br", "zstd"}
_ENCODED_REPRESENTATION_HEADERS = {
    "content-encoding",
    "content-length",
    "etag",
    "accept-ranges",
}
_SNIFF_IMAGE_TYPES = {
    "",
    "application/octet-stream",
    "image/gif",
    "image/jpeg",
    "image/png",
    "image/webp",
}


def _image_path(relative: str) -> Path | None:
    """Resolve a cached image path inside the workspace `images` directory.

    Args:
        relative: Path relative to the `images` directory, such as `icons/a.webp`.

    Returns:
        Resolved image path, or `None` if an absolute path or `..` segments would
        leave the `images` directory.
    """
    root = Path(KaloscopeConfig.get_workspace("images")).resolve()
    path = (root / relative).resolve()
    return path if path != root and path.is_relative_to(root) else None


def _is_error_document(prefix: bytes, size: int, media_type: str) -> bool:
    """Recognize HTML pages and short text errors returned for remote images.

    Args:
        prefix: Leading bytes of the response or legacy cache file.
        size: Total decoded body size in bytes.
        media_type: Media type declared by the upstream or inferred from the URL.

    Returns:
        Whether this is an HTML page or a short plain-text message in a binary slot.
    """
    prefix = prefix.removeprefix(b"\xef\xbb\xbf").lstrip()
    if prefix.lower().startswith((b"<!doctype html", b"<html")):
        return True
    if (
        media_type not in _SNIFF_IMAGE_TYPES
        or size > _IMAGE_PREFIX_BYTES
        or b"<" in prefix
    ):
        return False
    return prefix.decode("utf-8", errors="surrogateescape").strip().isprintable()


async def _store_image(
    stream: ResponseStream, response: httpx.Response, target: Path, media_type: str
) -> None:
    """Stream a candidate image and atomically publish its completed body.

    Args:
        stream: Downstream response receiving decoded bytes.
        response: Upstream full response with an unread body.
        target: Final cache path shared by concurrent readers and writers.
        media_type: Normalized upstream media type, or an empty string if omitted.
    """
    target.parent.mkdir(parents=True, exist_ok=True)
    with ExitStack() as cleanup:
        with NamedTemporaryFile(
            dir=target.parent, prefix=".image-", suffix=".tmp", delete=False
        ) as temporary:
            pending = Path(temporary.name)
            cleanup.callback(pending.unlink, missing_ok=True)
            prefix = bytearray()
            async for chunk in response.aiter_bytes():
                if len(prefix) < _IMAGE_PREFIX_BYTES:
                    prefix.extend(chunk[: _IMAGE_PREFIX_BYTES - len(prefix)])
                await write_in_thread(temporary.write, chunk)
                await stream.write(chunk)
            size = temporary.tell()
        if not size or _is_error_document(bytes(prefix), size, media_type):
            return
        length = response.headers.get("content-length")
        wire_size = (
            response.num_bytes_downloaded
            if response.headers.get("content-encoding")
            else size
        )
        if length is not None and length.strip().lstrip("0") != str(wire_size):
            return
        if media_type in _SNIFF_IMAGE_TYPES:
            try:
                image_mime(bytes(prefix))
            except ContentError:
                return
        pending.replace(target)


@image.get("/<dir>/<filename:ext=jpg|jpeg|png|gif|webp>")
async def get_image(_, dir: str, filename: str, ext: str) -> HTTPResponse:
    """Get an image from the given path.

    Args:
        _: Unused request.
        dir: Image cache subdirectory.
        filename: Output file name without the extension.
        ext: Output file extension.

    Returns:
        Response containing the requested data.
    """
    image_path = _image_path(f"{dir}/{filename}.{ext}")
    if image_path is None or not image_path.is_file():
        return empty(status=404)
    # set the content type based on the file extension
    mime_type, _ = mimetypes.guess_file_type(image_path)
    content_type = mime_type or "application/octet-stream"
    # return the image with a cache control header
    async with aiofiles.open(image_path, "rb") as f:
        return raw(
            await f.read(),
            content_type=content_type,
            headers={"Cache-Control": "max-age=31536000"},
        )


@image.get("/image/proxy")
@validate(query=RemoteProxy)
async def proxy_remote_image(
    request: Request, query: RemoteProxy
) -> HTTPResponse | ResponseStream:
    """Proxy a remote image from the given URL.

    Args:
        request: Incoming request with session and application context.
        query: Query filters and options.

    Returns:
        File response or streamed content.

    Raises:
        ForbiddenException: If the URL is not absolute HTTP(S), or a non-admin
            account targets or is redirected to a non-public address.
    """
    url = query.url
    remote = url.lower().startswith(("http://", "https://"))
    local_path = _image_path(url.partition("://")[2] if remote else url)
    cache_directives = {
        token.strip().lower()
        for token in request.headers.get("cache-control", "").split(",")
    }
    refresh = remote and bool(cache_directives & {"no-cache", "max-age=0"})
    if not refresh and local_path is not None and local_path.is_file():
        mime_type, _ = mimetypes.guess_file_type(
            urlsplit(url).path if remote else local_path
        )
        content_type = mime_type or "application/octet-stream"
        async with aiofiles.open(local_path, "rb") as f:
            data = await f.read()
        if data and not (
            remote
            and _is_error_document(data[:_IMAGE_PREFIX_BYTES], len(data), content_type)
        ):
            return raw(
                data,
                content_type=content_type,
                headers={"Cache-Control": "max-age=31536000"},
            )

    # request the image from the URL if it is not a local file
    if not remote:
        return empty(status=404)

    url, headers = remote_proxy_request(url, query.referer, query.ua, request.headers)
    public = await proxy_policy(request, url)
    client: httpx.AsyncClient = request.app.ctx.httpx
    # an escaping cache path still proxies the image, but never writes it
    store_path = local_path if query.store else None

    async def _stream(stream):
        """Forward remote image bytes and optionally save a local copy.

        Args:
            stream: Outgoing response stream.
        """
        try:
            async with proxy_stream(client, url, headers, public) as r:
                stream.response.status = r.status_code
                media_type = (
                    r.headers.get("content-type", "").partition(";")[0].strip().lower()
                )
                full_image = (
                    r.status_code == 200
                    and "content-range" not in r.headers
                    and (
                        media_type.startswith("image/")
                        or media_type in _SNIFF_IMAGE_TYPES
                    )
                )
                encodings = {
                    coding.lower()
                    for coding in r.headers.get_list(
                        "content-encoding", split_commas=True
                    )
                }
                encodings.discard("identity")
                # `httpx` skips unknown codings, so only cache fully decodable images
                cache_path = (
                    store_path
                    if full_image and encodings <= _DECODABLE_ENCODINGS
                    else None
                )
                decoded = cache_path is not None and bool(encodings)
                for header in PROXY_RESPONSE_HEADERS:
                    if decoded and header in _ENCODED_REPRESENTATION_HEADERS:
                        continue
                    if value := r.headers.get(header):
                        stream.response.headers[header.title()] = value
                # iterate over the response content and write it to the stream
                if cache_path is not None:
                    await _store_image(stream, r, cache_path, media_type)
                else:
                    chunks = (
                        r.aiter_raw()
                        if r.headers.get("content-encoding")
                        else r.aiter_bytes()
                    )
                    async for chunk in chunks:
                        await stream.write(chunk)
        except httpx.RequestError as e:
            logger.error(
                "An error occurred while proxying remote image %s.",
                url,
                exc_info=True,
            )
            raise KaloscopeException(ErrorCode.HTTP_REQUEST_FAILED) from e

    return ResponseStream(_stream)
