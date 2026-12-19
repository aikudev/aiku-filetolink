"""Environment configuration loading and validation."""

from __future__ import annotations

import base64
import io
import os
import re
from dataclasses import dataclass, field
from pathlib import Path
from urllib.parse import urlsplit

from dotenv import load_dotenv

_TRUTHY = frozenset({"true", "1", "yes", "y", "on", "enabled"})
_FALSY = frozenset({"false", "0", "no", "n", "off", "disabled"})
_BIND_HOSTS = frozenset({"0.0.0.0", "127.0.0.1", "localhost", "::", "[::]", "::1", "[::1]"})
_PLATFORM_HOST_VARS = (
    "RAILWAY_PUBLIC_DOMAIN",
    "KOYEB_PUBLIC_DOMAIN",
    "RENDER_EXTERNAL_URL",
    "HEROKU_APP_NAME",
    "FLY_APP_NAME",
    "WEBSITE_HOSTNAME",
)
_MULTI_TOKEN_RE = re.compile(r"^MULTI_TOKEN([1-9][0-9]*)$")
_BOT_TOKEN_RE = re.compile(r"^\d+:[A-Za-z0-9_-]{20,}$")


class ConfigError(ValueError):
    """Raised when one or more required settings are invalid."""

    def __init__(self, problems: list[str]) -> None:
        self.problems = problems
        super().__init__("; ".join(problems))


def _load_dotenv_sources() -> None:
    b64 = (os.getenv("CONFIG_ENV_B64") or "").strip()
    if b64:
        try:
            decoded = base64.b64decode(b64).decode("utf-8")
            load_dotenv(stream=io.StringIO(decoded), override=False)
        except Exception:
            pass
    config_path = Path(os.getenv("CONFIG_FILE") or "config.env")
    if config_path.is_file():
        load_dotenv(config_path, override=False)


def _clean_str(name: str, default: str = "") -> str:
    raw = os.getenv(name)
    if raw is None:
        return default
    val = raw.strip()
    if len(val) >= 2 and val[0] in "\"'" and val[-1] == val[0]:
        val = val[1:-1].strip()
    return val or default


def _parse_bool(name: str, default: bool, problems: list[str]) -> bool:
    raw = _clean_str(name)
    if not raw:
        return default
    low = raw.lower()
    if low in _TRUTHY:
        return True
    if low in _FALSY:
        return False
    problems.append(f"{name} must be a boolean (True/False), got {raw!r}")
    return default


def _parse_int(
    name: str,
    default: int,
    problems: list[str],
    *,
    required: bool = False,
    minimum: int | None = None,
    maximum: int | None = None,
) -> int:
    raw = _clean_str(name)
    if not raw:
        if required:
            problems.append(f"{name} is not set")
        return default
    try:
        val = int(raw)
    except ValueError:
        problems.append(f"{name} must be an integer, got {raw!r}")
        return default
    if minimum is not None and val < minimum:
        problems.append(f"{name} must be >= {minimum}, got {val}")
    if maximum is not None and val > maximum:
        problems.append(f"{name} must be <= {maximum}, got {val}")
    return val


def _parse_int_set(name: str, problems: list[str]) -> frozenset[int]:
    raw = _clean_str(name)
    if not raw:
        return frozenset()
    items: set[int] = set()
    for part in re.split(r"[,\s;]+", raw):
        if not part:
            continue
        try:
            items.add(int(part))
        except ValueError:
            problems.append(f"{name} contains non-integer value {part!r}")
    return frozenset(items)


def _normalize_host(raw: str) -> tuple[str, int | None]:
    text = raw.strip()
    if not text:
        return "", None
    parsed = urlsplit(text if "://" in text else f"//{text}")
    host = (parsed.hostname or "").strip().lower()
    try:
        port = parsed.port
    except ValueError:
        port = None
    if ":" in host and not host.startswith("["):
        host = f"[{host}]"
    return host, port


def _detect_platform_host() -> str:
    for var in _PLATFORM_HOST_VARS:
        val = (os.getenv(var) or "").strip()
        if not val:
            continue
        if var == "HEROKU_APP_NAME":
            return f"{val}.herokuapp.com"
        if var == "FLY_APP_NAME":
            return f"{val}.fly.dev"
        return val
    return ""


def _resolve_public_url(
    fqdn_raw: str,
    bind_address: str,
    port: int,
    has_ssl: bool,
    no_port: bool,
    problems: list[str],
) -> tuple[str, str]:
    host, explicit_port = _normalize_host(fqdn_raw)
    if fqdn_raw and not host:
        problems.append(f"FQDN {fqdn_raw!r} is not a valid hostname or host:port")
    if not host or host in _BIND_HOSTS:
        detected = _detect_platform_host()
        if detected:
            d_host, d_port = _normalize_host(detected)
            if d_host:
                host, explicit_port = d_host, d_port
    if not host:
        host = bind_address
    scheme = "https" if has_ssl else "http"
    public_port = explicit_port or (None if no_port else port)
    port_suffix = f":{public_port}" if public_port else ""
    return host, f"{scheme}://{host}{port_suffix}"


def _sanitize_db_name(name: str) -> str:
    cleaned = "".join(ch if ch.isalnum() or ch in "-_" else "_" for ch in name.strip())
    return cleaned or "AikuFileToLink"


def _collect_multi_tokens() -> dict[int, str]:
    found: list[tuple[int, str]] = []
    for key, raw in os.environ.items():
        match = _MULTI_TOKEN_RE.match(key)
        if not match:
            continue
        token = _clean_str(key)
        if token and _BOT_TOKEN_RE.match(token):
            found.append((int(match.group(1)), token))
    found.sort(key=lambda item: item[0])
    return dict(found)


@dataclass(frozen=True)
class Config:
    api_id: int
    api_hash: str
    bot_token: str
    bin_channel: int
    database_url: str
    database_name: str
    public_host: str
    public_url: str
    port: int
    bind_address: str
    has_ssl: bool
    no_port: bool
    owner_id: int
    name: str
    aiku_player_url: str
    multi_tokens: dict[int, str] = field(default_factory=dict)
    force_channel_id: int | None = None
    channel_mode: bool = False
    banned_channels: frozenset[int] = frozenset()
    max_batch_files: int = 50
    max_concurrent_streams: int = 16
    stream_idle_timeout: int = 60
    setup_deadline: int = 360
    sleep_threshold: int = 600
    workers: int = 8
    set_commands: bool = True
    session_dir: str = "/tmp/aiku_f2l/sessions"
    updates_url: str = ""
    support_url: str = ""
    banner_url: str = ""


def load_config() -> Config:
    """Parse and validate all runtime configuration from environment variables."""
    _load_dotenv_sources()
    problems: list[str] = []

    api_id = _parse_int("API_ID", 0, problems, required=True, minimum=1)
    api_hash = _clean_str("API_HASH")
    if not api_hash:
        problems.append("API_HASH is not set")

    bot_token = _clean_str("BOT_TOKEN")
    if not bot_token:
        problems.append("BOT_TOKEN is not set")
    elif not _BOT_TOKEN_RE.match(bot_token):
        problems.append("BOT_TOKEN does not look like a valid Telegram bot token")

    bin_channel = _parse_int("BIN_CHANNEL", 0, problems, required=True, maximum=-1)
    owner_id = _parse_int("OWNER_ID", 0, problems, minimum=0)

    database_url = _clean_str("DATABASE_URL")
    if not database_url:
        problems.append("DATABASE_URL is not set")
    elif not database_url.startswith(("mongodb://", "mongodb+srv://")):
        problems.append("DATABASE_URL must start with mongodb:// or mongodb+srv://")

    name = _clean_str("NAME", "AikuFileToLink")
    database_name = _sanitize_db_name(name)

    port = _parse_int("PORT", 8080, problems, minimum=1, maximum=65535)
    bind_address = _clean_str("BIND_ADDRESS", "0.0.0.0")
    has_ssl = _parse_bool("HAS_SSL", True, problems)
    no_port = _parse_bool("NO_PORT", True, problems)
    fqdn_raw = _clean_str("FQDN")
    public_host, public_url = _resolve_public_url(
        fqdn_raw, bind_address, port, has_ssl, no_port, problems
    )

    aiku_player_url = _clean_str("AIKU_PLAYER_URL").rstrip("/")
    if aiku_player_url:
        parsed_player = urlsplit(aiku_player_url)
        if (
            parsed_player.scheme not in {"http", "https"}
            or not parsed_player.netloc
            or parsed_player.username
            or parsed_player.password
            or parsed_player.query
            or parsed_player.fragment
        ):
            problems.append(
                "AIKU_PLAYER_URL must be an http(s) base URL without credentials, query, or fragment"
            )

    force_raw = _clean_str("FORCE_CHANNEL_ID")
    force_channel_id: int | None = None
    if force_raw:
        try:
            candidate = int(force_raw)
        except ValueError:
            problems.append(f"FORCE_CHANNEL_ID must be a negative channel ID, got {force_raw!r}")
        else:
            if candidate >= 0:
                problems.append(f"FORCE_CHANNEL_ID must be negative, got {candidate}")
            else:
                force_channel_id = candidate

    multi_tokens = _collect_multi_tokens()
    token_count = 1 + len(multi_tokens)

    raw_cap = _clean_str("MAX_CONCURRENT_STREAMS", "auto").lower()
    if raw_cap in {"", "auto"}:
        max_concurrent_streams = max(16, token_count * 8)
    else:
        max_concurrent_streams = _parse_int("MAX_CONCURRENT_STREAMS", 16, problems, minimum=0)

    channel_mode = _parse_bool("CHANNEL", False, problems)
    banned_channels = _parse_int_set("BANNED_CHANNELS", problems)
    max_batch_files = _parse_int("MAX_BATCH_FILES", 50, problems, minimum=1)
    stream_idle_timeout = _parse_int("STREAM_IDLE_TIMEOUT", 60, problems, minimum=1)
    setup_deadline = _parse_int("SETUP_DEADLINE", 360, problems, minimum=1)
    sleep_threshold = _parse_int("SLEEP_THRESHOLD", 600, problems, minimum=0)
    workers = _parse_int("WORKERS", 8, problems, minimum=1)
    set_commands = _parse_bool("SET_COMMANDS", True, problems)
    session_dir = _clean_str("SESSION_DIR", "/tmp/aiku_f2l/sessions")
    updates_url = _clean_str("UPDATES_URL")
    support_url = _clean_str("SUPPORT_URL")
    banner_url = _clean_str("BANNER_URL")

    for url_key, url_val in (
        ("UPDATES_URL", updates_url),
        ("SUPPORT_URL", support_url),
        ("BANNER_URL", banner_url),
    ):
        if url_val:
            parsed_opt = urlsplit(url_val)
            if parsed_opt.scheme not in {"http", "https"} or not parsed_opt.netloc:
                problems.append(f"{url_key} must be an http(s) URL")

    if problems:
        raise ConfigError(problems)

    return Config(
        api_id=api_id,
        api_hash=api_hash,
        bot_token=bot_token,
        bin_channel=bin_channel,
        database_url=database_url,
        database_name=database_name,
        public_host=public_host,
        public_url=public_url,
        port=port,
        bind_address=bind_address,
        has_ssl=has_ssl,
        no_port=no_port,
        owner_id=owner_id,
        name=name,
        aiku_player_url=aiku_player_url,
        multi_tokens=multi_tokens,
        force_channel_id=force_channel_id,
        channel_mode=channel_mode,
        banned_channels=banned_channels,
        max_batch_files=max_batch_files,
        max_concurrent_streams=max_concurrent_streams,
        stream_idle_timeout=stream_idle_timeout,
        setup_deadline=setup_deadline,
        sleep_threshold=sleep_threshold,
        workers=workers,
        set_commands=set_commands,
        session_dir=session_dir,
        updates_url=updates_url,
        support_url=support_url,
        banner_url=banner_url,
    )
