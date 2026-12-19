"""User-facing HTML messages and styled inline keyboards."""

from __future__ import annotations

import html
import inspect
from typing import Any

from pyrogram import enums
from pyrogram.types import InlineKeyboardButton, InlineKeyboardMarkup

_SUPPORTS_STYLE = "style" in inspect.signature(InlineKeyboardButton.__init__).parameters
_BUTTON_STYLE = getattr(enums, "ButtonStyle", None)


def styled_button(
    text: str,
    *,
    url: str | None = None,
    callback_data: str | None = None,
    style: str | None = None,
) -> InlineKeyboardButton:
    """Build an InlineKeyboardButton with Telegram colored style when supported."""
    kwargs: dict[str, Any] = {}
    if url is not None:
        kwargs["url"] = url
    if callback_data is not None:
        kwargs["callback_data"] = callback_data
    if style and _SUPPORTS_STYLE and _BUTTON_STYLE is not None:
        enum_val = getattr(_BUTTON_STYLE, style, None)
        if enum_val is not None:
            kwargs["style"] = enum_val
    return InlineKeyboardButton(text, **kwargs)


def welcome_text(first_name: str, user_id: int | None = None) -> str:
    name = html.escape(first_name or "there")
    mention = f'<a href="tg://user?id={user_id}">{name}</a>' if user_id else f"<b>{name}</b>"
    return (
        f"Hey {mention}! 👋\n\n"
        "<blockquote><i><b>Aiku File to Link</b> — instant direct links for your files.</i>\n\n"
        "• <b>Videos</b> — Download &amp; Watch links\n"
        "• <b>Other files</b> — Download link\n\n"
        "<i>Fast, clean, and private.</i></blockquote>\n\n"
        "📎 Just drop a file to get started."
    )


def help_text(max_batch: int) -> str:
    return (
        "<b>Aiku File to Link</b>\n\n"
        "<blockquote>• Send any file here to get your link.\n"
        "• In groups, reply to a file with <code>/link</code>.\n"
        f"• For multiple files, use <code>/link 5</code> (up to {max_batch}).</blockquote>\n\n"
        "<blockquote>▸ <b>Videos :</b> <i>Download + Watch online</i>\n"
        "▸ <b>Other files :</b> <i>Download link only</i></blockquote>"
    )


def format_links_html(links: dict[str, Any], bot_username: str = "") -> str:
    name = html.escape(str(links["file_name"]))
    size = html.escape(str(links["file_size"]))
    dl = html.escape(str(links["download_url"]), quote=True)
    stream = str(links.get("stream_url") or "")

    info_block = (
        f"<blockquote>▸ <b>File Name :</b> <i>{name}</i>\n\n"
        f"▸ <b>File Size :</b> <i>{size}</i></blockquote>"
    )

    if stream:
        st = html.escape(stream, quote=True)
        links_block = (
            f"<blockquote><b>➜ Download :</b> {dl}\n\n"
            f"<b>➜ Watch Online :</b> {st}</blockquote>"
        )
    else:
        links_block = f"<blockquote><b>➜ Download :</b> {dl}</blockquote>"

    tip = "💡 <b><i>Tip :-</i></b> <i>Use IDM (PC) or 1DM (Mobile) for max speed</i>"
    cc_label = f"@{bot_username.lstrip('@')}" if bot_username else "Aiku File to Link"
    cc_block = f"<blockquote><i>CC : {html.escape(cc_label)}</i></blockquote>"
    return f"{info_block}\n\n{links_block}\n\n{tip}\n\n{cc_block}"


def link_buttons(links: dict[str, Any], public_hash: str = "") -> InlineKeyboardMarkup:
    rows: list[list[InlineKeyboardButton]] = []
    first_row = [styled_button("↓ Download", url=str(links["download_url"]), style="PRIMARY")]
    stream = str(links.get("stream_url") or "")
    if stream:
        first_row.append(styled_button("▸ Watch", url=stream, style="SUCCESS"))
    rows.append(first_row)

    actions_row = [styled_button("⌫ Delete", callback_data="del_msg", style="DANGER")]
    if public_hash:
        actions_row.append(styled_button("✎ Rename", callback_data=f"ren:{public_hash}"))
    rows.append(actions_row)
    return InlineKeyboardMarkup(rows)


def start_keyboard(
    *,
    updates_url: str = "",
    support_url: str = "",
    force_url: str = "",
    force_title: str = "",
) -> InlineKeyboardMarkup:
    rows: list[list[InlineKeyboardButton]] = []
    top_row: list[InlineKeyboardButton] = []
    if updates_url:
        top_row.append(styled_button("Updates ⚡", url=updates_url, style="SUCCESS"))
    if support_url:
        top_row.append(styled_button("Support 🛠️", url=support_url, style="PRIMARY"))
    if not top_row:
        top_row.append(styled_button("Help", callback_data="help", style="SUCCESS"))
        top_row.append(styled_button("Close", callback_data="close", style="DANGER"))
    rows.append(top_row)
    if force_url:
        rows.append([styled_button(f"Join {force_title or 'Channel'}", url=force_url, style="PRIMARY")])
    return InlineKeyboardMarkup(rows)


def close_keyboard() -> InlineKeyboardMarkup:
    return InlineKeyboardMarkup([[styled_button("✕ Close", callback_data="close", style="DANGER")]])


def help_close_keyboard() -> InlineKeyboardMarkup:
    return InlineKeyboardMarkup([[styled_button("✕ Close", callback_data="back_start", style="DANGER")]])


def cancel_rename_keyboard() -> InlineKeyboardMarkup:
    return InlineKeyboardMarkup([[styled_button("✕ Cancel", callback_data="ren_cancel", style="DANGER")]])
