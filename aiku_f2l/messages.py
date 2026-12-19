"""User-facing HTML messages and inline keyboards for Aiku File to Link."""

from __future__ import annotations

import html
from typing import Any

from pyrogram.types import InlineKeyboardButton, InlineKeyboardMarkup

REPO_URL = "https://github.com/aikudev/aiku-filetolink"


def welcome_text(first_name: str) -> str:
    name = html.escape(first_name or "there")
    return (
        f"<b>Welcome, {name}!</b>\n\n"
        "<b>Aiku File to Link</b> turns Telegram files into fast direct HTTPS links.\n\n"
        "• <b>Videos</b> → Download link + <b>Aiku Player</b> stream link\n"
        "• <b>Other files</b> (ZIP, PDF, images, etc.) → Download link only\n\n"
        "Send or forward any file here, or reply to a file in a group with <code>/link</code>."
    )


def help_text(max_batch: int) -> str:
    return (
        "<b>Aiku File to Link — Help</b>\n\n"
        "<b>Private chat:</b>\n"
        "Send or forward any file and I'll reply with your link(s).\n\n"
        "<b>Groups:</b>\n"
        "• Reply to a file with <code>/link</code>\n"
        f"• Batch mode: <code>/link 5</code> (up to {max_batch} sequential files)\n\n"
        "<b>Video vs other files:</b>\n"
        "• Videos get both a <b>Download</b> link and a <b>Stream in Aiku</b> link.\n"
        "• ZIP, PDF, APK, images, audio, and other files get a <b>Download</b> link only.\n\n"
        "<b>Commands:</b>\n"
        "<code>/start</code> — Start menu\n"
        "<code>/help</code> — This help guide\n"
        "<code>/about</code> — Bot info\n"
        "<code>/ping</code> — Check response time\n"
        "<code>/link [count]</code> — Generate links in groups"
    )


def about_text(version: str) -> str:
    return (
        "<b>Aiku File to Link</b>\n\n"
        "Direct HTTP(S) byte-range streaming from Telegram with instant Aiku Player links for videos.\n\n"
        f"Version: <code>{html.escape(version)}</code>"
    )


def format_links_html(links: dict[str, Any]) -> str:
    name = html.escape(str(links["file_name"]))
    size = html.escape(str(links["file_size"]))
    dl = html.escape(str(links["download_url"]))
    stream = str(links.get("stream_url") or "")

    if stream:
        st = html.escape(stream)
        return (
            "<b>Your Links are Ready</b>\n\n"
            f"<code>{name}</code>\n"
            f"Size: <code>{size}</code>\n\n"
            f"<b>Download Link:</b>\n<code>{dl}</code>\n\n"
            f"<b>Stream Link:</b>\n<code>{st}</code>"
        )
    return (
        "<b>Your Link is Ready</b>\n\n"
        f"<code>{name}</code>\n"
        f"Size: <code>{size}</code>\n\n"
        f"<b>Download Link:</b>\n<code>{dl}</code>"
    )


def link_buttons(links: dict[str, Any]) -> InlineKeyboardMarkup:
    row: list[InlineKeyboardButton] = []
    stream = str(links.get("stream_url") or "")
    if stream:
        label = "▶️ Stream in Aiku" if links.get("uses_aiku_player") else "▶️ Stream"
        row.append(InlineKeyboardButton(label, url=stream))
    row.append(InlineKeyboardButton("⬇️ Download", url=str(links["download_url"])))
    return InlineKeyboardMarkup([row])


def start_keyboard(force_url: str = "", force_title: str = "") -> InlineKeyboardMarkup:
    rows = [
        [
            InlineKeyboardButton("Help", callback_data="help"),
            InlineKeyboardButton("About", callback_data="about"),
        ],
        [
            InlineKeyboardButton("GitHub", url=REPO_URL),
            InlineKeyboardButton("Close", callback_data="close"),
        ],
    ]
    if force_url:
        rows.append([InlineKeyboardButton(f"Join {force_title or 'Channel'}", url=force_url)])
    return InlineKeyboardMarkup(rows)


def about_keyboard() -> InlineKeyboardMarkup:
    return InlineKeyboardMarkup([
        [InlineKeyboardButton("Help", callback_data="help")],
        [
            InlineKeyboardButton("GitHub", url=REPO_URL),
            InlineKeyboardButton("Close", callback_data="close"),
        ],
    ])


def close_keyboard() -> InlineKeyboardMarkup:
    return InlineKeyboardMarkup([[InlineKeyboardButton("Close", callback_data="close")]])
