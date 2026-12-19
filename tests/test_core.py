"""Unit tests for core Aiku File to Link helpers."""

from __future__ import annotations

from types import SimpleNamespace
from urllib.parse import parse_qs, urlsplit

import pytest

from aiku_f2l import admin as admin_mod, bot as bot_mod, config, media, messages, server, streamer


@pytest.mark.parametrize(
    ("name", "mime", "expected"),
    [
        ("movie.mp4", "video/mp4", True),
        ("episode.mkv", "application/octet-stream", True),
        ("clip", "video/webm", True),
        ("archive.zip", "application/zip", False),
        ("notes.pdf", "application/pdf", False),
        ("song.mp3", "audio/mpeg", False),
        ("cover.jpg", "image/jpeg", False),
    ],
)
def test_is_video_media(name: str, mime: str, expected: bool) -> None:
    assert media.is_video_media(name, mime) is expected


def test_build_links_video_with_aiku_player() -> None:
    links = media.build_links(
        base_url="https://bot.example.com",
        public_hash="0123456789abcdef0123",
        file_name="My Movie.mkv",
        file_size=2048,
        mime_type="application/octet-stream",
        aiku_player_url="https://aiku.example.com/",
    )
    assert links["is_video"] is True
    assert links["uses_aiku_player"] is True
    assert links["download_url"] == "https://bot.example.com/f/0123456789abcdef0123/My%20Movie.mkv"
    parsed = urlsplit(links["stream_url"])
    assert f"{parsed.scheme}://{parsed.netloc}{parsed.path}" == "https://aiku.example.com/"
    assert parse_qs(parsed.query)["url"] == [links["download_url"] + "?disposition=inline"]

    text = messages.format_links_html(links, "aiku_bot")
    assert "File Name :" in text
    assert "File Size :" in text
    assert "Download :" in text
    assert "Watch Online :" in text
    assert "CC : @aiku_bot" in text
    assert "github.com" not in text.lower()
    markup = messages.link_buttons(links, "0123456789abcdef0123")
    assert [btn.text for btn in markup.inline_keyboard[0]] == ["↓ Download", "▸ Watch"]
    assert [btn.text for btn in markup.inline_keyboard[1]] == ["⌫ Delete", "✎ Rename"]


def test_build_links_video_fallback_without_aiku_url() -> None:
    links = media.build_links(
        base_url="https://bot.example.com",
        public_hash="0123456789abcdef0123",
        file_name="clip.mp4",
        file_size=1024,
        mime_type="video/mp4",
        aiku_player_url="",
    )
    assert links["stream_url"] == "https://bot.example.com/watch/f/0123456789abcdef0123/clip.mp4"
    markup = messages.link_buttons(links, "0123456789abcdef0123")
    assert [btn.text for btn in markup.inline_keyboard[0]] == ["↓ Download", "▸ Watch"]


def test_build_links_non_video_download_only() -> None:
    links = media.build_links(
        base_url="https://bot.example.com",
        public_hash="0123456789abcdef0123",
        file_name="bundle_[1].zip",
        file_size=4096,
        mime_type="application/zip",
        aiku_player_url="https://aiku.example.com",
    )
    assert links["is_video"] is False
    assert links["stream_url"] == ""
    text = messages.format_links_html(links, "aiku_bot")
    assert "Download :" in text
    assert "Watch Online :" not in text
    markup = messages.link_buttons(links, "0123456789abcdef0123")
    assert [btn.text for btn in markup.inline_keyboard[0]] == ["↓ Download"]
    assert [btn.text for btn in markup.inline_keyboard[1]] == ["⌫ Delete", "✎ Rename"]


def test_start_ui_has_no_github_and_respects_custom_urls() -> None:
    welcome = messages.welcome_text("Alex", 42)
    assert "github" not in welcome.lower()
    assert "<blockquote>" in welcome
    default_kb = messages.start_keyboard()
    assert [btn.text for btn in default_kb.inline_keyboard[0]] == ["Help", "Close"]
    custom_kb = messages.start_keyboard(updates_url="https://t.me/upd", support_url="https://t.me/sup")
    assert [btn.text for btn in custom_kb.inline_keyboard[0]] == ["Updates ⚡", "Support 🛠️"]
    assert messages.help_close_keyboard().inline_keyboard[0][0].callback_data == "back_start"
    assert messages.close_keyboard().inline_keyboard[0][0].callback_data == "close"


def test_sanitize_renamed_filename_preserves_extension() -> None:
    assert bot_mod._sanitize_renamed_filename("New Movie", "old.mkv") == "New Movie.mkv"
    assert bot_mod._sanitize_renamed_filename("New/Movie.mp4", "old.mkv") == "New_Movie.mp4"
    assert bot_mod._sanitize_renamed_filename("   ...  ", "old.mkv") is None


def test_admin_panel_helpers() -> None:
    assert admin_mod.parse_ban_input("123456 spam") == (123456, "spam")
    assert admin_mod.parse_ban_input("-1001234567890") == (-1001234567890, "")
    assert admin_mod.parse_ban_input("0") is None
    assert admin_mod.parse_ban_input("abc") is None

    kb = admin_mod.admin_home_keyboard()
    labels = [[btn.text for btn in row] for row in kb.inline_keyboard]
    assert labels == [
        ["📊 Stats", "⚡ Live Load"],
        ["👥 Users", "📁 Files"],
        ["🚫 Bans", "📢 Broadcast"],
        ["🛠 Settings", "🔄 Refresh"],
        ["✕ Close"],
    ]
    stats_text = admin_mod.admin_stats_text({
        "users": 10, "files": 20, "videos": 12, "other_files": 8,
        "total_bytes": 1024 * 1024 * 50, "total_hits": 99,
        "banned_users": 1, "banned_channels": 2,
    })
    assert "Total Users :" in stats_text
    assert "50.00 MB" in stats_text
    assert "99" in stats_text


def test_extract_media_info_document_and_fallback() -> None:
    doc = SimpleNamespace(file_unique_id="u1", file_name="film.mkv", mime_type="application/octet-stream", file_size=50)
    msg = SimpleNamespace(
        video=None, document=doc, audio=None, photo=None, animation=None, voice=None, video_note=None, sticker=None
    )
    info = media.extract_media_info(msg)
    assert info is not None
    assert info.file_name == "film.mkv"
    assert media.is_video_media(info.file_name, info.mime_type) is True


def test_parse_range_header() -> None:
    assert server.parse_range_header("", 100) == server.RangeSelection(0, 99, False)
    assert server.parse_range_header("bytes=10-19", 100) == server.RangeSelection(10, 19, True)
    assert server.parse_range_header("bytes=90-", 100) == server.RangeSelection(90, 99, True)
    assert server.parse_range_header("bytes=-10", 100) == server.RangeSelection(90, 99, True)
    assert server.parse_range_header("bytes=0-999", 100) == server.RangeSelection(0, 99, True)
    with pytest.raises(server.InvalidRangeError):
        server.parse_range_header("bytes=bad", 100)
    with pytest.raises(server.UnsatisfiableRangeError):
        server.parse_range_header("bytes=100-120", 100)
    with pytest.raises(server.UnsatisfiableRangeError):
        server.parse_range_header("bytes=-0", 100)


def test_content_disposition_unicode() -> None:
    header = server.build_content_disposition("inline", 'my "clip" é.mp4')
    assert header.startswith('inline; filename="my \'clip\' ?.mp4"; filename*=UTF-8\'\'')


def test_chunk_window_math() -> None:
    cs = streamer.CHUNK_SIZE
    assert streamer.compute_chunk_window(0, cs) == (0, 1)
    assert streamer.compute_chunk_window(cs + 10, cs) == (1, 2)
    assert streamer.advance_chunk_window(1, 3, 2) == (3, 1, False)
    assert streamer.advance_chunk_window(3, 1, 1) == (4, 0, True)


def test_config_detects_railway_domain(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("API_ID", "12345")
    monkeypatch.setenv("API_HASH", "hash")
    monkeypatch.setenv("BOT_TOKEN", "123456:AA" + "x" * 28)
    monkeypatch.setenv("BIN_CHANNEL", "-1001234567890")
    monkeypatch.setenv("DATABASE_URL", "mongodb+srv://u:p@cluster.example/db")
    monkeypatch.delenv("FQDN", raising=False)
    monkeypatch.setenv("RAILWAY_PUBLIC_DOMAIN", "aiku-bot.up.railway.app")
    monkeypatch.setenv("AIKU_PLAYER_URL", "https://aiku.example.com/")
    cfg = config.load_config()
    assert cfg.public_url == "https://aiku-bot.up.railway.app"
    assert cfg.aiku_player_url == "https://aiku.example.com"
