"""HTTP byte-range streaming server and fallback web player."""

from __future__ import annotations

import asyncio
import hashlib
import html
import logging
import re
from pathlib import Path
from typing import NamedTuple
from urllib.parse import quote

from aiohttp import web
from pymongo.errors import PyMongoError

from aiku_f2l import __version__, uptime_seconds
from aiku_f2l.config import Config
from aiku_f2l.db import Database
from aiku_f2l.media import PUBLIC_HASH_LENGTH, human_size, quote_name
from aiku_f2l.streamer import (
    CHUNK_SIZE,
    StreamNotFound,
    StreamPool,
    StreamThrottled,
    StreamUnavailable,
)

logger = logging.getLogger(__name__)

_HASH_RE = re.compile(rf"^[0-9a-f]{{{PUBLIC_HASH_LENGTH}}}$")
_RANGE_RE = re.compile(r"^(?P<start>[0-9]*)-(?P<end>[0-9]*)$")
_VALID_DISPOSITIONS = frozenset({"inline", "attachment"})
_CACHE_CONTROL = "public, max-age=31536000"
_ALLOW_HEADERS = "Range, Content-Type, If-None-Match, If-Range"
_EXPOSE_HEADERS = "Content-Length, Content-Range, Content-Disposition, ETag, Accept-Ranges, Retry-After"
_CORS_HEADERS = {
    "Access-Control-Allow-Origin": "*",
    "Access-Control-Allow-Methods": "GET, HEAD, OPTIONS",
    "Access-Control-Allow-Headers": _ALLOW_HEADERS,
    "Access-Control-Expose-Headers": _EXPOSE_HEADERS,
}
_PLAYER_TEMPLATE = (Path(__file__).resolve().parent / "player.html").read_text(encoding="utf-8")


class RangeSelection(NamedTuple):
    start: int
    end: int
    partial: bool


class InvalidRangeError(ValueError):
    pass


class UnsatisfiableRangeError(ValueError):
    pass


def parse_range_header(header: str, file_size: int) -> RangeSelection:
    """Resolve an RFC 9110 single byte range against file_size."""
    full = RangeSelection(0, file_size - 1, False)
    if not header:
        return full
    unit, sep, spec = header.partition("=")
    if not sep or unit.strip().lower() != "bytes" or "," in spec:
        return full
    match = _RANGE_RE.fullmatch(spec.strip())
    if not match or not any(match.groups()):
        raise InvalidRangeError(header)

    start_s, end_s = match.group("start"), match.group("end")
    if start_s:
        try:
            start = int(start_s)
            end = min(int(end_s), file_size - 1) if end_s else file_size - 1
        except ValueError:
            return full
        if start >= file_size or start > end:
            raise UnsatisfiableRangeError(header)
        return RangeSelection(start, end, True)

    try:
        suffix = int(end_s)
    except ValueError:
        return full
    if suffix <= 0:
        raise UnsatisfiableRangeError(header)
    return RangeSelection(max(0, file_size - suffix), file_size - 1, True)


def build_content_disposition(disposition: str, filename: str) -> str:
    clean = "".join(ch for ch in filename if ch >= " " and ch != "\x7f").replace("\\", "_").replace("/", "_") or "file"
    ascii_name = clean.encode("ascii", "replace").decode("ascii").replace('"', "'").strip() or "file"
    return f'{disposition}; filename="{ascii_name}"; filename*=UTF-8\'\'{quote(clean, safe="")}'


def build_etag(unique_id: str, disposition: str) -> tuple[str, str]:
    raw_tag = hashlib.sha256(f"{unique_id}:{disposition}".encode()).hexdigest()
    return raw_tag, f'"{raw_tag}"'


def etag_matches(request: web.Request, raw_tag: str) -> bool:
    tags = request.if_none_match
    if not tags:
        return False
    return any(tag.value == "*" or tag.value == raw_tag for tag in tags)


def render_fallback_player(file_name: str, file_size: int, stream_url: str, download_url: str) -> str:
    return (
        _PLAYER_TEMPLATE
        .replace("{{TITLE}}", html.escape(file_name))
        .replace("{{SIZE}}", html.escape(human_size(file_size)))
        .replace("{{STREAM_URL}}", html.escape(stream_url, quote=True))
        .replace("{{DOWNLOAD_URL}}", html.escape(download_url, quote=True))
    )


def create_app(config: Config, db: Database, pool: StreamPool, bot_username: dict[str, str]) -> web.Application:
    app = web.Application()
    routes = web.RouteTableDef()

    async def _load_record(public_hash: str) -> dict:
        norm = public_hash.strip().lower()
        if not _HASH_RE.fullmatch(norm):
            raise web.HTTPNotFound(text="File not found", headers=_CORS_HEADERS)
        try:
            record = await db.get_file_by_hash(norm)
        except PyMongoError as exc:
            logger.error("Database lookup failed: %s", type(exc).__name__)
            raise web.HTTPServiceUnavailable(
                text="File index unavailable; retry shortly",
                headers={**_CORS_HEADERS, "Retry-After": "2"},
            ) from exc
        if not record:
            raise web.HTTPNotFound(text="File not found", headers=_CORS_HEADERS)
        return record

    @routes.get("/", allow_head=True)
    async def root(_request: web.Request) -> web.Response:
        page = (
            "<!DOCTYPE html><html lang='en'><head><meta charset='utf-8'>"
            "<meta name='viewport' content='width=device-width,initial-scale=1'>"
            "<title>Aiku File to Link</title>"
            "<style>body{margin:0;min-height:100vh;display:grid;place-items:center;"
            "background:#070709;color:#f4f4f6;font-family:system-ui,sans-serif;}"
            "main{text-align:center;padding:24px;}h1{margin:0 0 8px;font-size:24px;}"
            "p{margin:0;color:#a1a1aa;font-size:14px;}</style></head>"
            "<body><main><h1>Aiku File to Link</h1>"
            f"<p>Running · v{html.escape(__version__)}</p></main></body></html>"
        )
        return web.Response(text=page, content_type="text/html", headers={"Cache-Control": "no-store"})

    @routes.get("/status", allow_head=True)
    async def status(_request: web.Request) -> web.Response:
        return web.json_response(
            {
                "name": config.name,
                "version": __version__,
                "status": "ready" if pool.client_count > 0 else "starting",
                "uptime": uptime_seconds(),
                "bot": f"@{bot_username['value']}" if bot_username.get("value") else None,
                "active_clients": pool.client_count,
                "active_streams": pool.total_load,
                "loads": pool.snapshot(),
            },
            headers={"Access-Control-Allow-Origin": "*"},
        )

    @routes.options(r"/{path:.+}")
    async def options_cors(_request: web.Request) -> web.Response:
        return web.Response(status=204, headers={**_CORS_HEADERS, "Access-Control-Max-Age": "86400"})

    @routes.get(r"/watch/f/{public_hash}/{name:.+}", allow_head=True)
    async def watch_canonical(request: web.Request) -> web.Response:
        record = await _load_record(request.match_info["public_hash"])
        file_name = str(record.get("file_name") or f"file_{record['public_hash']}")
        file_size = int(record.get("file_size") or 0)
        dl_url = f"{config.public_url.rstrip('/')}/f/{record['public_hash']}/{quote_name(file_name)}"
        stream_url = f"{dl_url}?disposition=inline"
        body = render_fallback_player(file_name, file_size, stream_url, dl_url)
        return web.Response(
            text=body,
            content_type="text/html",
            headers={
                "Access-Control-Allow-Origin": "*",
                "Cache-Control": "no-store",
                "X-Content-Type-Options": "nosniff",
            },
        )

    @routes.get(r"/f/{public_hash}/{name:.+}", allow_head=True)
    async def serve_canonical(request: web.Request) -> web.StreamResponse:
        record = await _load_record(request.match_info["public_hash"])
        file_size = int(record.get("file_size") or 0)
        if file_size <= 0:
            raise web.HTTPNotFound(text="File unavailable", headers=_CORS_HEADERS)

        disposition = request.query.get("disposition", "attachment").strip().lower()
        if disposition not in _VALID_DISPOSITIONS:
            disposition = "attachment"

        unique_id = str(record.get("file_unique_id") or "")
        raw_tag, quoted_tag = build_etag(unique_id, disposition)
        if etag_matches(request, raw_tag):
            return web.Response(
                status=304,
                headers={
                    "ETag": quoted_tag,
                    "Cache-Control": _CACHE_CONTROL,
                    "Access-Control-Allow-Origin": "*",
                    "Access-Control-Expose-Headers": _EXPOSE_HEADERS,
                },
            )

        range_header = "" if request.method == "HEAD" else request.headers.get("Range", "")
        if range_header:
            if_range = request.headers.get("If-Range")
            if if_range is not None and if_range.strip() != quoted_tag:
                range_header = ""

        try:
            selection = parse_range_header(range_header, file_size)
        except InvalidRangeError as exc:
            raise web.HTTPBadRequest(text="Invalid Range header", headers=_CORS_HEADERS) from exc
        except UnsatisfiableRangeError as exc:
            raise web.HTTPRequestRangeNotSatisfiable(
                headers={**_CORS_HEADERS, "Content-Range": f"bytes */{file_size}"}
            ) from exc

        content_length = selection.end - selection.start + 1
        mime_type = str(record.get("mime_type") or "application/octet-stream")
        file_name = str(record.get("file_name") or f"file_{record['public_hash']}")
        headers = {
            "Content-Type": mime_type,
            "Content-Length": str(content_length),
            "Content-Disposition": build_content_disposition(disposition, file_name),
            "Accept-Ranges": "bytes",
            "Cache-Control": _CACHE_CONTROL,
            "ETag": quoted_tag,
            "X-Content-Type-Options": "nosniff",
            **_CORS_HEADERS,
        }
        if selection.partial:
            headers["Content-Range"] = f"bytes {selection.start}-{selection.end}/{file_size}"

        response = web.StreamResponse(status=206 if selection.partial else 200, headers=headers)
        if request.method == "HEAD":
            await response.prepare(request)
            await response.write_eof()
            return response

        message_id = int(record["canonical_message_id"])
        bytes_to_skip = selection.start % CHUNK_SIZE
        bytes_sent = 0
        headers_sent = False
        disconnected = False

        try:
            async with pool.acquire() as streamer:
                stream = streamer.stream(
                    message_id,
                    byte_offset=selection.start,
                    byte_limit=content_length,
                    expected_unique_id=unique_id or None,
                )
                iterator = stream.__aiter__()
                try:
                    while True:
                        timeout = float(config.setup_deadline if not headers_sent else config.stream_idle_timeout)
                        try:
                            async with asyncio.timeout(timeout):
                                chunk = await anext(iterator)
                        except StopAsyncIteration:
                            break

                        if bytes_to_skip > 0:
                            if len(chunk) <= bytes_to_skip:
                                bytes_to_skip -= len(chunk)
                                continue
                            chunk = chunk[bytes_to_skip:]
                            bytes_to_skip = 0

                        remaining = content_length - bytes_sent
                        if len(chunk) > remaining:
                            chunk = chunk[:remaining]

                        if chunk:
                            try:
                                async with asyncio.timeout(float(config.stream_idle_timeout)):
                                    if not headers_sent:
                                        await response.prepare(request)
                                        headers_sent = True
                                    await response.write(chunk)
                            except ConnectionError:
                                disconnected = True
                                break
                            bytes_sent += len(chunk)

                        if bytes_sent >= content_length:
                            break
                finally:
                    try:
                        await asyncio.wait_for(stream.aclose(), 5)
                    except Exception:
                        pass
        except StreamNotFound as exc:
            if headers_sent:
                response.force_close()
                raise ConnectionResetError(str(exc)) from exc
            raise web.HTTPNotFound(text="File not found", headers=_CORS_HEADERS) from exc
        except StreamThrottled as exc:
            if headers_sent:
                response.force_close()
                raise ConnectionResetError(str(exc)) from exc
            raise web.HTTPServiceUnavailable(
                text="Telegram is throttling this file; retry shortly",
                headers={**_CORS_HEADERS, "Retry-After": str(exc.retry_after)},
            ) from exc
        except StreamUnavailable as exc:
            if headers_sent:
                response.force_close()
                raise ConnectionResetError(str(exc)) from exc
            if exc.status == 429:
                raise web.HTTPTooManyRequests(
                    text=str(exc),
                    headers={**_CORS_HEADERS, "Retry-After": str(exc.retry_after)},
                ) from exc
            raise web.HTTPServiceUnavailable(
                text=str(exc),
                headers={**_CORS_HEADERS, "Retry-After": str(exc.retry_after)},
            ) from exc
        except TimeoutError as exc:
            if headers_sent:
                response.force_close()
                raise
            raise web.HTTPServiceUnavailable(
                text="Telegram timed out; retry shortly",
                headers={**_CORS_HEADERS, "Retry-After": "2"},
            ) from exc

        if disconnected:
            response.force_close()
            return response

        if bytes_sent < content_length:
            if not headers_sent:
                raise web.HTTPServiceUnavailable(
                    text="Stream ended before sending data",
                    headers={**_CORS_HEADERS, "Retry-After": "2"},
                )
            response.force_close()
            raise ConnectionResetError(f"Short stream: {bytes_sent}/{content_length}")

        try:
            await response.write_eof()
        except ConnectionError:
            response.force_close()
        return response

    app.add_routes(routes)
    return app
