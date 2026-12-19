"""Media metadata extraction, classification, and link generation."""

from __future__ import annotations

import hashlib
from dataclasses import dataclass
from datetime import datetime
from typing import Any
from urllib.parse import quote

PUBLIC_HASH_LENGTH = 20

VIDEO_EXTENSIONS = frozenset({
    "3g2", "3gp", "asf", "avi", "divx", "f4v", "flv", "m2ts", "m2v", "m4v",
    "mkv", "mov", "mp4", "mpeg", "mpg", "mts", "mxf", "ogv", "rm", "rmvb",
    "ts", "vob", "webm", "wmv",
})
AUDIO_EXTENSIONS = frozenset({
    "aac", "ac3", "aif", "aiff", "alac", "ape", "dts", "flac", "m4a", "mka",
    "mp3", "ogg", "opus", "wav", "wma",
})
IMAGE_EXTENSIONS = frozenset({
    "avif", "bmp", "gif", "heic", "heif", "ico", "jpeg", "jpg", "png", "svg",
    "tif", "tiff", "webp",
})

_MEDIA_ATTRS = ("video", "document", "audio", "photo", "animation", "voice", "video_note", "sticker")
_FALLBACK_MIMES = {
    "photo": "image/jpeg",
    "voice": "audio/ogg",
    "videonote": "video/mp4",
    "video_note": "video/mp4",
}
_FALLBACK_EXTS = {
    "photo": "jpg",
    "audio": "mp3",
    "voice": "ogg",
    "video": "mp4",
    "animation": "mp4",
    "video_note": "mp4",
    "videonote": "mp4",
    "sticker": "webp",
}


@dataclass(frozen=True)
class MediaInfo:
    file_unique_id: str
    file_name: str
    mime_type: str
    file_size: int
    media_type: str


def build_public_hash(file_unique_id: str) -> str:
    return hashlib.sha256(file_unique_id.encode("utf-8")).hexdigest()[:PUBLIC_HASH_LENGTH]


def quote_name(file_name: str) -> str:
    safe_name = str(file_name).replace("/", "_").replace("\\", "_").strip() or "file"
    return quote(safe_name, safe="")


def human_size(size: int) -> str:
    value = float(max(0, size))
    for unit in ("B", "KB", "MB", "GB", "TB"):
        if value < 1024 or unit == "TB":
            return f"{int(value)} {unit}" if unit == "B" else f"{value:.2f} {unit}"
        value /= 1024
    return f"{size} B"


def _extension_of(file_name: str) -> str:
    _, dot, ext = (file_name or "").rpartition(".")
    if not dot or "/" in ext or "\\" in ext:
        return ""
    return ext.strip().lower()


def classify_kind(file_name: str, mime_type: str = "") -> str:
    """Classify by extension first because Telegram often tags MKV as octet-stream."""
    ext = _extension_of(file_name)
    if ext in VIDEO_EXTENSIONS:
        return "video"
    if ext in AUDIO_EXTENSIONS:
        return "audio"
    if ext in IMAGE_EXTENSIONS:
        return "image"
    prefix = (mime_type or "").strip().lower().split("/", 1)[0]
    if prefix in {"video", "audio", "image"}:
        return prefix
    return "other"


def is_video_media(file_name: str, mime_type: str = "") -> bool:
    return classify_kind(file_name, mime_type) == "video"


def get_media_object(message: Any) -> tuple[Any | None, str]:
    for attr in _MEDIA_ATTRS:
        obj = getattr(message, attr, None)
        if obj is not None:
            return obj, attr
    return None, ""


def extract_media_info(message: Any) -> MediaInfo | None:
    obj, attr = get_media_object(message)
    if obj is None:
        return None
    unique_id = getattr(obj, "file_unique_id", None)
    if not unique_id:
        return None
    raw_name = getattr(obj, "file_name", None)
    if raw_name:
        file_name = raw_name.decode("utf-8", errors="replace") if isinstance(raw_name, bytes) else str(raw_name)
    else:
        ext = _FALLBACK_EXTS.get(attr, _FALLBACK_EXTS.get(type(obj).__name__.lower(), "bin"))
        ts = datetime.now().strftime("%Y%m%d%H%M%S")
        file_name = f"AikuFileToLink_{ts}.{ext}"
    mime_type = (
        getattr(obj, "mime_type", None)
        or _FALLBACK_MIMES.get(attr)
        or _FALLBACK_MIMES.get(type(obj).__name__.lower())
        or "application/octet-stream"
    )
    file_size = int(getattr(obj, "file_size", 0) or 0)
    return MediaInfo(
        file_unique_id=str(unique_id),
        file_name=file_name,
        mime_type=str(mime_type),
        file_size=file_size,
        media_type=attr or type(obj).__name__.lower(),
    )


def build_links(
    *,
    base_url: str,
    public_hash: str,
    file_name: str,
    file_size: int,
    mime_type: str,
    aiku_player_url: str = "",
) -> dict[str, Any]:
    """Build download link for all files and Aiku Player stream link for videos only."""
    root = base_url.rstrip("/")
    encoded = quote_name(file_name)
    download_url = f"{root}/f/{public_hash}/{encoded}"
    video = is_video_media(file_name, mime_type)

    stream_url = ""
    if video:
        player = aiku_player_url.rstrip("/")
        if player:
            inline_url = f"{download_url}?disposition=inline"
            stream_url = f"{player}/?url={quote(inline_url, safe='')}"
        else:
            stream_url = f"{root}/watch/f/{public_hash}/{encoded}"

    return {
        "file_name": file_name,
        "file_size": human_size(file_size),
        "mime_type": mime_type,
        "is_video": video,
        "download_url": download_url,
        "stream_url": stream_url,
        "uses_aiku_player": bool(video and aiku_player_url.strip()),
    }
