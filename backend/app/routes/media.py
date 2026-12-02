import asyncio
import re
from mimetypes import guess_file_type
from pathlib import Path

import aiofiles
import httpx
from aiofiles import os as async_os
from sanic import Blueprint, HTTPResponse, Request, empty, json, redirect
from sanic.exceptions import InvalidRangeType, RangeNotSatisfiable
from sanic.log import logger
from sanic.response import ResponseStream, file_stream
from sanic_ext import validate
from tortoise.expressions import Q

from app.core.config import KaloscopeConfig
from app.core.decorators import authorize
from app.core.exceptions import (
    BadRequestException,
    ErrorCode,
    ForbiddenException,
    KaloscopeException,
    NotFoundException,
    content_error,
)
from app.core.media.common import ContentError
from app.core.media.watcher import LibWatcher
from app.core.transcode import (
    delete_tasks,
    ensure_transcode,
    list_tasks,
    parse_output_key,
    probe_media,
    read_m3u8,
    source_version,
    stop_tasks,
)
from app.models.base import IDs, Pageable
from app.models.flow import GraphCategory
from app.models.media import (
    MediaAssetQuery,
    MediaBatch,
    MediaContentQuery,
    MediaDel,
    MediaItem,
    MediaLib,
    MediaLibUpsert,
    MediaMetadata,
    MediaQuery,
    MediaResource,
    TranscodeQuery,
    TranscodeTaskQuery,
)
from app.models.user import UserRole
from app.services.flow import FlowTriggerService
from app.services.media import MediaItemService, MediaLibService
from app.services.media_batches import MediaBatchService
from app.utils.extractor import extract_title
from app.utils.proxy import (
    PROXY_RESPONSE_HEADERS,
    RemoteProxy,
    proxy_policy,
    proxy_stream,
    remote_proxy_request,
)

media = Blueprint("media", url_prefix="/media")
_STREAM_CHUNK_SIZE = 64 * 1024


@media.get("/lib/list")
@authorize()
async def list_libraries(request: Request) -> HTTPResponse:
    """List the media libraries.

    Args:
        request: Incoming request with session and application context.

    Returns:
        Response containing the requested data.
    """
    # the library editor saves back every stored binding it receives
    return json(
        await MediaLibService.list_libraries(
            request.ctx.user, request.app.ctx.lib_watcher, stored_bindings=True
        )
    )


@media.post("/lib/sort")
@authorize(role=UserRole.ADMIN)
@validate(json=IDs)
async def sort_libraries(_, body: IDs) -> HTTPResponse:
    """Sort the media libraries.

    Args:
        _: Unused request.
        body: Record IDs in display order.

    Returns:
        Empty response on success.
    """
    await MediaLibService.update_priorities(body.ids)
    return empty()


@media.post("/lib/upsert")
@authorize(role=UserRole.ADMIN)
@validate(json=MediaLibUpsert)
async def upsert_library(_, body: MediaLibUpsert) -> HTTPResponse:
    """Create or update a media library.

    Args:
        _: Unused request.
        body: Media library paths and settings.

    Returns:
        Response containing the requested data.
    """
    lib = await MediaLibService.upsert(body)
    return json(await MediaLibService.dump(lib))


@media.post("/lib/delete")
@authorize(role=UserRole.ADMIN)
@validate(json=IDs)
async def delete_libraries(_, body: IDs) -> HTTPResponse:
    """Delete the media libraries.

    Args:
        _: Unused request.
        body: Record IDs to act on.

    Returns:
        Empty response on success.
    """
    for id in body.ids:
        try:
            await MediaLibService.delete(int(id))
        except Exception:
            if len(body.ids) == 1:
                raise
            logger.error("Failed to delete the media library: %s", id, exc_info=True)
    return empty()


@media.get("/lib/<id:int>/scan")
@authorize(role=UserRole.ADMIN)
async def scan_library(request: Request, id: int) -> HTTPResponse:
    """Scan the media library.

    Args:
        request: Incoming request with session and application context.
        id: Media library ID.

    Returns:
        Empty response on success.
    """
    lib = await MediaLib.get(id=id)
    watcher: LibWatcher = request.app.ctx.lib_watcher
    try:
        await watcher.scan_directory(lib, validate_request=True)
    except ContentError as error:
        raise content_error(error, {}) from error
    return empty()


@media.get("/list")
@authorize()
@validate(query=MediaQuery)
async def list_items(request: Request, query: MediaQuery) -> HTTPResponse:
    """List the media items.

    Args:
        request: Incoming request with session and application context.
        query: Query filters and options.

    Returns:
        Response containing the requested data.
    """
    return json(await MediaItemService.list_items(query, request.ctx.user))


@media.post("/delete")
@authorize(role=UserRole.ADMIN)
@validate(json=MediaDel)
async def delete_items(_, body: MediaDel) -> HTTPResponse:
    """Delete the media items.

    Args:
        _: Unused request.
        body: Media item IDs and local file deletion options.

    Returns:
        Empty response on success.
    """
    for id in body.ids:
        try:
            await MediaItemService.delete(int(id), body.local)
        except ContentError as error:
            raise content_error(error, {}) from error
        except Exception:
            if len(body.ids) == 1:
                raise
            logger.error("Failed to delete the media item: %s", id, exc_info=True)
    return empty()


class BatchEntryQuery(Pageable):
    """Page one batch's units, optionally by status."""

    status: str | None = None


@media.post("/batch/review")
@authorize(role=UserRole.ADMIN)
@validate(json=MediaBatch)
async def review_batch(request: Request, body: MediaBatch) -> HTTPResponse:
    """List matching library files, or freeze a batch plan for confirmation.

    Args:
        request: Current request with the authenticated administrator.
        body: Library, selector and optional operation.

    Returns:
        Response containing the listing or the reviewed plan; nothing changes.
    """
    return json(await MediaBatchService.review(body, request.ctx.user))


@media.post("/batch/<id:int>/apply")
@authorize(role=UserRole.ADMIN)
async def apply_batch(request: Request, id: int) -> HTTPResponse:
    """Apply a reviewed plan on its reviewer's confirmation.

    Args:
        request: Current request with the authenticated administrator.
        id: Batch ID.

    Returns:
        Response containing the outcome, or `running` while the batch continues.
    """
    return json(await MediaBatchService.confirm(id, request.ctx.user))


@media.get("/batch/<id:int>")
@authorize(role=UserRole.ADMIN)
async def get_batch(request: Request, id: int) -> HTTPResponse:
    """Read a reviewed batch's plan, progress and outcome.

    Args:
        request: Current request with the authenticated administrator.
        id: Batch ID.

    Returns:
        Response containing the batch details and whether this account may
        confirm the plan.
    """
    details = await MediaBatchService.details(id)
    details["confirmable"] = (
        details.pop("user_id") == request.ctx.user.id
        and details["state"] == "reviewed"
        and details["planned"]["units"] > 0
    )
    return json(details)


@media.get("/batch/<id:int>/entries")
@authorize(role=UserRole.ADMIN)
@validate(query=BatchEntryQuery)
async def list_batch_entries(_, query: BatchEntryQuery, id: int) -> HTTPResponse:
    """List one page of a batch's units with the files handled alongside them.

    Args:
        _: Unused request.
        query: Page and optional unit status filter.
        id: Batch ID.

    Returns:
        Response containing the unit total and the requested units.
    """
    return json(await MediaBatchService.units(id, query, query.status))


@media.post("/batch/<id:int>/cancel")
@authorize(role=UserRole.ADMIN)
async def cancel_batch(_, id: int) -> HTTPResponse:
    """Ask a running batch to stop before its next unit.

    Args:
        _: Unused request.
        id: Batch ID.

    Returns:
        Response containing the batch details after the request.
    """
    return json(await MediaBatchService.cancel(id))


@media.get("/<id:int>")
@authorize()
async def get_item_details(request: Request, id: int) -> HTTPResponse:
    """Get current file metadata for an accessible media item.

    Args:
        request: Authenticated request with loaded library permissions.
        id: Requested media item ID.

    Returns:
        Details with current NFO, OPF or ComicInfo metadata.
    """
    item = await MediaItemService.get_details(id, request.ctx.user)
    if lib := item.get("lib"):
        # attach the triggers
        lib["triggers"] = await FlowTriggerService.get_triggers(
            GraphCategory.INGEST, lib["id"]
        )
    return json(item, headers={"Cache-Control": "private, no-store"})


@media.get("/<id:int>/assets/cover")
@authorize()
async def get_item_cover(request: Request, id: int) -> HTTPResponse:
    """Serve the current reading cover without accepting a client filesystem path.

    Args:
        request: Authenticated request with loaded library permissions.
        id: Reading item whose server-selected cover is requested.

    Returns:
        Bounded image bytes with their verified MIME type and no browser caching.

    Raises:
        NotFoundException: If the item or an available cover is missing.
        ForbiddenException: If library access is denied.
        KaloscopeException: If source reading fails with a controlled error.
    """
    headers = {
        "Cache-Control": "private, no-store",
        "X-Content-Type-Options": "nosniff",
    }
    try:
        cover = await MediaItemService.get_cover(id, request.ctx.user)
    except ContentError as error:
        status = (
            409
            if error.code == "content_changed"
            else 503
            if error.code == "media_source_unavailable"
            else 422
        )
        raise KaloscopeException(
            error.code, status_code=status, headers=headers
        ) from error
    except KaloscopeException as error:
        error.headers = {**error.headers, **headers}
        raise
    if cover is None:
        raise NotFoundException(headers=headers)
    return HTTPResponse(
        cover.data,
        content_type=cover.mime_type,
        headers=headers,
    )


@media.get("/<id:int>/content")
@authorize()
@validate(query=MediaContentQuery)
async def get_item_content(
    request: Request, id: int, query: MediaContentQuery
) -> HTTPResponse:
    """Serve indexed novel content or a bounded page of comic image URLs.

    Args:
        request: Authenticated request with loaded library permissions.
        id: Requested reading item ID.
        query: Optional chapter, expected version and comic pagination.

    Returns:
        Reading content with private caching disabled and a bounded JSON body.

    Raises:
        KaloscopeException: If access, source, index or response limits fail.
    """
    headers = {
        "Cache-Control": "private, no-store",
        "X-Content-Type-Options": "nosniff",
    }
    try:
        content = await MediaItemService.get_content(id, request.ctx.user, query)
        response = json(content.model_dump(), headers=headers)
        # bound the complete content payload, including chapter labels
        if len(response.body or b"") > 1024 * 1024:
            raise ContentError("media_limit_exceeded")
        return response
    except ContentError as error:
        raise content_error(error, headers) from error
    except KaloscopeException as error:
        error.headers = {**error.headers, **headers}
        raise


@media.get("/<id:int>/assets/<asset_id:str>")
@authorize()
@validate(query=MediaAssetQuery)
async def get_item_asset(
    request: Request, id: int, asset_id: str, query: MediaAssetQuery
) -> HTTPResponse:
    """Serve one indexed image after revalidating access, source and content version.

    Args:
        request: Authenticated request, optionally carrying If-None-Match.
        id: Source item owning the requested resource.
        asset_id: Opaque image ID from its content response.
        query: Required published content version.

    Returns:
        Verified image bytes, or 304 only after the same access and source checks.

    Raises:
        KaloscopeException: If the source, version, resource or access is invalid.
    """
    headers = {
        "Cache-Control": "private, no-store",
        "X-Content-Type-Options": "nosniff",
    }
    try:
        data, mime = await MediaItemService.get_asset(
            id, request.ctx.user, asset_id, query.version
        )
    except ContentError as error:
        raise content_error(error, headers) from error
    except KaloscopeException as error:
        error.headers = {**error.headers, **headers}
        raise
    etag = f'"{query.version}-{asset_id}"'
    headers.update(
        {"Cache-Control": "private, max-age=0, must-revalidate", "ETag": etag}
    )
    if any(
        tag.strip().removeprefix("W/") in ("*", etag)
        for tag in request.headers.get("if-none-match", "").split(",")
    ):
        return empty(status=304, headers=headers)
    return HTTPResponse(data, content_type=mime, headers=headers)


@media.post("/<id:int>/metadata")
@authorize(role=UserRole.ADMIN)
@validate(json=MediaMetadata)
async def save_metadata(_, body: MediaMetadata, id: int) -> HTTPResponse:
    """Save a confirmed reading candidate before reporting success.

    Args:
        _: Authenticated administrator's request.
        body: Selected workflow and complete metadata candidate.
        id: Existing reading work or comic chapter to update.

    Returns:
        An empty response after file publication and list-summary synchronization.

    Raises:
        KaloscopeException: If the candidate, source or metadata save is invalid.
    """
    headers = {"Cache-Control": "private, no-store"}
    try:
        await MediaItemService.save_metadata(id, body.metadata, overwrite=True)
    except ContentError as error:
        raise content_error(error, headers) from error
    return empty(headers=headers)


@media.post("/<id:int>/gen_nfo")
@authorize(role=UserRole.ADMIN)
@validate(json=MediaMetadata)
async def generate_nfo(_, body: MediaMetadata, id: int) -> HTTPResponse:
    """Validate and save video metadata before refreshing dependent episodes.

    Args:
        _: Authenticated administrator's request.
        body: Selected workflow and metadata candidate.
        id: Top-level video item receiving the metadata.

    Returns:
        An empty response after saving and synchronizing the metadata.

    Raises:
        BadRequestException: If the target is invalid or publication was skipped.
        KaloscopeException: If the candidate cannot be saved safely.
    """
    item = await MediaItem.get_or_none(
        id=id,
        parent_id__isnull=True,
    ).select_related("lib")
    if not item:
        raise BadRequestException
    try:
        written = await MediaItemService.save_video_metadata(item, body)
    except ContentError as error:
        raise content_error(error) from error
    if not written:
        raise BadRequestException
    return empty()


@media.get("/title")
@authorize()
@validate(query=MediaResource)
async def get_item_title(request: Request, query: MediaResource) -> HTTPResponse:
    """Extract a scrape title from an accessible media item path.

    Args:
        request: Authenticated request with loaded library permissions.
        query: Media item path.

    Returns:
        Response containing the requested data.

    Raises:
        ForbiddenException: If no accessible media item has the path.
    """
    await MediaItemService.get_by_path(query.path, request.ctx.user)
    path = Path(query.path)
    return json({"title": extract_title(path.name if path.is_dir() else path.stem)})


@media.get("/probe")
@authorize()
@validate(query=MediaResource)
async def probe_media_metadata(request: Request, query: MediaResource) -> HTTPResponse:
    """Probe media duration and embedded chapters via ffprobe.

    Args:
        request: Authenticated request with loaded library permissions.
        query: Media item path.

    Returns:
        Response containing the requested data.

    Raises:
        ForbiddenException: If no accessible media item has the path.
    """
    path = query.path
    await MediaItemService.get_by_path(path, request.ctx.user)
    metadata = await probe_media(path)
    return json(
        {
            "duration": metadata.duration or 0,
            "chapters": [
                {
                    "id": chapter.id,
                    "title": chapter.title,
                    "start": chapter.start,
                    "end": chapter.end,
                }
                for chapter in metadata.chapters
            ],
        }
    )


@media.get("/stream")
@authorize()
@validate(query=TranscodeQuery)
async def get_item_stream(
    request: Request, query: TranscodeQuery
) -> HTTPResponse | ResponseStream:
    """Stream a media file or redirect to its transcoded HLS playlist.

    `<video>` sources authenticate with the session cookie, so `authorize` still
    sees the signed-in user.

    Args:
        request: Authenticated request with loaded library permissions.
        query: Media item path and transcoding options.

    Returns:
        A redirect, the whole file, or the requested byte range.

    Raises:
        ForbiddenException: If no accessible media item has the path.
        KaloscopeException: If the file is missing or changes during transcode startup.
        BadRequestException: If the stored digest cannot identify a transcode output.
        InvalidRangeType: If the requested byte range cannot be parsed.
        RangeNotSatisfiable: If the requested range is outside the file.
    """
    path = query.path
    item = await MediaItemService.get_by_path(
        path, request.ctx.user, visible_only=query.transcode
    )
    # -------------------- Transcoding with ffmpeg and HLS --------------------
    if query.transcode:
        version = await asyncio.to_thread(source_version, path)
        if version is None:
            raise KaloscopeException(ErrorCode.FILE_NOT_EXISTS)
        options = await query.options()
        digest = await MediaItemService.resolve_media_hash(item)
        source = f"{item.id}-{digest}-{version}"
        if parse_output_key(source)[2] is None:
            raise BadRequestException(ErrorCode.INVALID_METADATA)
        source, profile = await ensure_transcode(path, source, options)
        if await asyncio.to_thread(source_version, path) != version:
            raise content_error(ContentError("content_changed"))
        return redirect(f"/_api/media/hls/{source}/{profile}/index.m3u8")

    # -------------------- Direct file streaming --------------------
    if not await async_os.path.exists(path):
        raise KaloscopeException(ErrorCode.FILE_NOT_EXISTS)
    headers = {"Accept-Ranges": "bytes"}
    range_header = request.headers.get("Range")
    if not range_header:
        return await file_stream(path, headers=headers)

    match = re.match(r"bytes=(\d*)-(\d*)", range_header)
    if not match or not any(match.groups()):
        raise InvalidRangeType

    total = (await async_os.stat(path)).st_size
    first, last = match.groups()
    if first:
        start = int(first)
        end = min(int(last), total - 1) if last else total - 1
    else:
        start = max(0, total - int(last))
        end = total - 1
    if start > end:
        raise RangeNotSatisfiable

    size = end - start + 1
    headers["Content-Range"] = f"bytes {start}-{end}/{total}"
    headers["Content-Length"] = str(size)

    async def send_range(stream: ResponseStream) -> None:
        """Write the selected bytes without reading past the inclusive end.

        Args:
            stream: Response receiving the file data.

        Raises:
            OSError: If the file ends before the selected range is complete.
        """
        async with aiofiles.open(path, "rb") as source:
            await source.seek(start)
            remaining = size
            while remaining:
                chunk = await source.read(min(remaining, _STREAM_CHUNK_SIZE))
                if not chunk:
                    raise OSError("Media file ended before the requested range")
                await stream.write(chunk)
                remaining -= len(chunk)

    return ResponseStream(
        send_range,
        status=206,
        headers=headers,
        content_type=guess_file_type(path)[0] or "text/plain",
    )


@media.get("/hls/<source>/<profile>/<filename:ext=m3u8|ts>")
@authorize()
async def serve_hls_file(
    request: Request, source: str, profile: str, filename: str, ext: str
) -> HTTPResponse | ResponseStream:
    """Serve a playlist or segment after checking its source item's current access.

    Args:
        request: Authenticated request with current library permissions.
        source: Versioned output directory name for this item.
        profile: Transcode profile name.
        filename: Output file name without the extension.
        ext: Output file extension.

    Returns:
        The playlist or streamed segment from the authorized item.

    Raises:
        NotFoundException: If the source is unbound, hidden, missing, or outdated.
        ForbiddenException: If the library is inaccessible or the path escapes its root.
        KaloscopeException: If the requested output file is missing.
        BadRequestException: If the playlist disappears before it can be read.
    """
    item_id, digest, version = parse_output_key(source)
    if item_id is None or version is None:
        raise NotFoundException
    item = await MediaItemService.get_accessible(item_id, request.ctx.user)
    if item.hash is not None and item.hash != digest:
        raise NotFoundException
    if await asyncio.to_thread(source_version, item.path) != version:
        raise NotFoundException

    source_dir = Path(KaloscopeConfig.get_workspace("transcoded")).resolve() / source
    file_path = (source_dir / profile / f"{filename}.{ext}").resolve()
    if not file_path.is_relative_to(source_dir):
        raise ForbiddenException(ErrorCode.PERMISSION_DENIED)
    if not file_path.is_file():
        raise KaloscopeException(ErrorCode.FILE_NOT_EXISTS)

    # M3U8 playlist
    if ext == "m3u8":
        content = await read_m3u8(file_path)
        if content is None:
            raise BadRequestException("HLS output not found")
        return HTTPResponse(
            content,
            content_type="application/vnd.apple.mpegurl",
            headers={
                "Accept-Ranges": "none",
                "Cache-Control": "private, no-store",
            },
        )

    # TS segment
    return await file_stream(
        file_path,
        headers={"Cache-Control": "no-store"},
    )


@media.get("/proxy")
@validate(query=RemoteProxy)
async def proxy_remote_media(
    request: Request, query: RemoteProxy
) -> HTTPResponse | ResponseStream:
    """Proxy a remote media stream from the given URL.

    Args:
        request: Incoming request with session and application context.
        query: Query filters and options.

    Returns:
        File response or streamed content.

    Raises:
        ForbiddenException: If the URL is not absolute HTTP(S), or a non-admin
            account targets or is redirected to a non-public address.
    """
    url, headers = remote_proxy_request(
        query.url, query.referer, query.ua, request.headers
    )
    client: httpx.AsyncClient = request.app.ctx.httpx
    public = await proxy_policy(request, url)

    async def _stream(stream):
        """Forward remote media bytes and selected response headers.

        Args:
            stream: Outgoing response stream.
        """
        try:
            async with proxy_stream(client, url, headers, public) as r:
                stream.response.status = r.status_code
                # copy the response headers to the stream response
                for header in PROXY_RESPONSE_HEADERS:
                    if value := r.headers.get(header):
                        stream.response.headers[header.title()] = value
                # iterate over the response content and write it to the stream
                async for chunk in r.aiter_raw():
                    await stream.write(chunk)
        except httpx.RequestError as e:
            logger.error(
                "An error occurred while proxying remote media %s.",
                url,
                exc_info=True,
            )
            raise KaloscopeException(ErrorCode.HTTP_REQUEST_FAILED) from e

    return ResponseStream(_stream)


@media.get("/transcode/list")
@authorize(role=UserRole.ADMIN)
@validate(query=TranscodeTaskQuery)
async def list_transcodes(_, query: TranscodeTaskQuery) -> HTTPResponse:
    """List in-memory and finished transcode tasks.

    Args:
        _: Unused request.
        query: Query filters and options.

    Returns:
        Response containing the requested data.
    """
    tasks = await list_tasks()

    # attach media item info to tasks if available
    if tasks:
        item_ids = {
            item_id for task in tasks if (item_id := task.get("item_id")) is not None
        }
        legacy_hashes = {task["hash"] for task in tasks if task.get("item_id") is None}
        items = await MediaItem.filter(
            Q(id__in=item_ids) | Q(hash__in=legacy_hashes)
        ).values(
            "id",
            "hash",
            "name",
            "title",
            "path",
            "season",
            "episode",
            parent_name="parent__name",
            parent_title="parent__title",
        )
        by_id = {item["id"]: item for item in items}
        by_hash = {}
        for item in items:
            by_hash.setdefault(item["hash"], item)
        for task in tasks:
            item_id = task.pop("item_id", None)
            item = (
                by_id.get(item_id) if item_id is not None else by_hash.get(task["hash"])
            )
            if item:
                title = item["title"] or item["name"]
                if item["season"] is not None and item["episode"] is not None:
                    title = f"S{item['season']}E{item['episode']} - {title}"
                parent = item["parent_title"] or item["parent_name"]
                task["title"] = parent or title
                if parent:
                    task["subtitle"] = title
                task["path"] = item["path"]

    # filter tasks by state and keyword
    if query.state:
        tasks = [task for task in tasks if task["state"] == query.state]
    if query.keyword:
        keyword = query.keyword.lower()
        tasks = [
            task
            for task in tasks
            if any(
                keyword in value.lower()
                for value in (
                    task.get("title") or task["name"],
                    task.get("subtitle"),
                )
                if value
            )
        ]

    # sort tasks by ordering field
    if query.ordering:
        reverse = query.ordering.startswith("-")
        field = query.ordering[1:] if reverse else query.ordering
        tasks.sort(
            key=lambda task: (task.get(field) is None, task.get(field)),
            reverse=reverse,
        )

    return json(tasks)


@media.post("/transcode/stop")
@authorize(role=UserRole.ADMIN)
@validate(json=IDs)
async def stop_transcodes(_, body: IDs) -> HTTPResponse:
    """Stop running transcode tasks by ID.

    Args:
        _: Unused request.
        body: Record IDs to act on.

    Returns:
        Response containing the requested data.
    """
    ids = await stop_tasks([str(id) for id in body.ids])
    return json({"ids": ids})


@media.post("/transcode/delete")
@authorize(role=UserRole.ADMIN)
@validate(json=IDs)
async def delete_transcodes(_, body: IDs) -> HTTPResponse:
    """Delete non-running transcode outputs by ID.

    Args:
        _: Unused request.
        body: Record IDs to act on.

    Returns:
        Response containing the requested data.
    """
    ids = await delete_tasks([str(id) for id in body.ids])
    return json({"ids": ids})
