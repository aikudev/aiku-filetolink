"""Owner-only interactive admin panel for Aiku File to Link."""

from __future__ import annotations

import asyncio
import html
import logging
import time
from collections.abc import Callable
from typing import Any

from pyrogram import Client, enums, filters
from pyrogram.errors import (
    FloodWait,
    InputUserDeactivated,
    MessageDeleteForbidden,
    MessageNotModified,
    PeerIdInvalid,
    UserIsBlocked,
)
from pyrogram.types import CallbackQuery, InlineKeyboardButton, InlineKeyboardMarkup, Message

from aiku_f2l import __version__, uptime_seconds
from aiku_f2l.config import Config
from aiku_f2l.db import Database
from aiku_f2l.media import PUBLIC_HASH_LENGTH, human_size
from aiku_f2l.messages import format_links_html, link_buttons, styled_button
from aiku_f2l.streamer import StreamPool, flood_retry

logger = logging.getLogger(__name__)

_USERS_PAGE_SIZE = 8
_FILES_PAGE_SIZE = 6
_BANS_PAGE_SIZE = 8
_PROMPT_TTL_SECONDS = 180.0
_BROADCAST_TTL_SECONDS = 300.0


def parse_ban_input(text: str) -> tuple[int, str] | None:
    parts = text.strip().split(maxsplit=1)
    if not parts:
        return None
    try:
        target_id = int(parts[0])
    except ValueError:
        return None
    if target_id == 0:
        return None
    reason = parts[1].strip() if len(parts) > 1 else ""
    return target_id, reason


def _format_uptime(seconds: int) -> str:
    days, rem = divmod(max(0, seconds), 86400)
    hours, rem = divmod(rem, 3600)
    mins, secs = divmod(rem, 60)
    if days:
        return f"{days}d {hours}h {mins}m"
    if hours:
        return f"{hours}h {mins}m {secs}s"
    if mins:
        return f"{mins}m {secs}s"
    return f"{secs}s"


def admin_home_text(
    stats: dict[str, int],
    settings: dict[str, bool],
    pool: StreamPool,
    config: Config,
) -> str:
    maint = "ON" if settings.get("maintenance") else "OFF"
    streams = "ON" if settings.get("stream_links_enabled", True) else "OFF"
    player_state = "Custom" if config.aiku_player_url else "Built-in"
    return (
        "<b>Admin Panel</b>\n\n"
        f"<blockquote>▸ <b>Uptime :</b> <i>{_format_uptime(uptime_seconds())}</i>\n"
        f"▸ <b>Clients :</b> <i>{pool.client_count} online · {pool.total_load} streaming</i>\n"
        f"▸ <b>Version :</b> <code>{html.escape(__version__)}</code></blockquote>\n\n"
        f"<blockquote>▸ <b>Users :</b> <code>{stats['users']}</code>   "
        f"<b>Files :</b> <code>{stats['files']}</code>\n"
        f"▸ <b>Bans :</b> <code>{stats['banned_users'] + stats['banned_channels']}</code>   "
        f"<b>Hits :</b> <code>{stats['total_hits']}</code></blockquote>\n\n"
        f"<blockquote>▸ <b>Maintenance :</b> <i>{maint}</i>\n"
        f"▸ <b>Video Streams :</b> <i>{streams}</i> ({player_state})</blockquote>"
    )


def admin_home_keyboard() -> InlineKeyboardMarkup:
    return InlineKeyboardMarkup([
        [
            styled_button("📊 Stats", callback_data="adm:stats", style="PRIMARY"),
            styled_button("⚡ Live Load", callback_data="adm:load", style="SUCCESS"),
        ],
        [
            styled_button("👥 Users", callback_data="adm:users:0", style="PRIMARY"),
            styled_button("📁 Files", callback_data="adm:files:0"),
        ],
        [
            styled_button("🚫 Bans", callback_data="adm:bans:0", style="DANGER"),
            styled_button("📢 Broadcast", callback_data="adm:bcast", style="SUCCESS"),
        ],
        [
            styled_button("🛠 Settings", callback_data="adm:settings"),
            styled_button("🔄 Refresh", callback_data="adm:home", style="PRIMARY"),
        ],
        [
            styled_button("✕ Close", callback_data="close", style="DANGER"),
        ],
    ])


def admin_stats_text(stats: dict[str, int]) -> str:
    return (
        "<b>Statistics</b>\n\n"
        f"<blockquote>▸ <b>Total Users :</b> <code>{stats['users']}</code>\n"
        f"▸ <b>Banned Users :</b> <code>{stats['banned_users']}</code>\n"
        f"▸ <b>Banned Channels :</b> <code>{stats['banned_channels']}</code></blockquote>\n\n"
        f"<blockquote>▸ <b>Stored Files :</b> <code>{stats['files']}</code>\n"
        f"▸ <b>Videos :</b> <code>{stats['videos']}</code>   "
        f"<b>Other :</b> <code>{stats['other_files']}</code>\n"
        f"▸ <b>Indexed Size :</b> <i>{html.escape(human_size(stats['total_bytes']))}</i>\n"
        f"▸ <b>Total Link Hits :</b> <code>{stats['total_hits']}</code></blockquote>"
    )


def admin_settings_text(settings: dict[str, bool], config: Config) -> str:
    maint = "ON (non-owners blocked)" if settings.get("maintenance") else "OFF"
    streams = "ON" if settings.get("stream_links_enabled", True) else "OFF (download only)"
    force_cfg = "Set" if config.force_channel_id else "Unset"
    force_state = "ON" if settings.get("force_join_enabled", True) else "OFF"
    ch_mode = "ON" if config.channel_mode else "OFF"
    player = "Configured" if config.aiku_player_url else "Built-in fallback"
    return (
        "<b>Settings</b>\n\n"
        f"<blockquote>▸ <b>Maintenance :</b> <i>{maint}</i>\n"
        f"▸ <b>Video Streams :</b> <i>{streams}</i>\n"
        f"▸ <b>Force-Join :</b> <i>{force_state} ({force_cfg})</i></blockquote>\n\n"
        f"<blockquote>▸ <b>Channel Mode :</b> <i>{ch_mode}</i>\n"
        f"▸ <b>Stream Player :</b> <i>{player}</i>\n"
        f"▸ <b>Extra Tokens :</b> <code>{len(config.multi_tokens)}</code></blockquote>"
    )


def admin_settings_keyboard(settings: dict[str, bool], config: Config) -> InlineKeyboardMarkup:
    maint_on = bool(settings.get("maintenance"))
    streams_on = bool(settings.get("stream_links_enabled", True))
    force_on = bool(settings.get("force_join_enabled", True))
    rows: list[list[InlineKeyboardButton]] = [
        [
            styled_button(
                f"Maintenance: {'ON' if maint_on else 'OFF'}",
                callback_data="adm:tog:maintenance",
                style="DANGER" if maint_on else "SUCCESS",
            ),
        ],
        [
            styled_button(
                f"Video Streams: {'ON' if streams_on else 'OFF'}",
                callback_data="adm:tog:stream_links_enabled",
                style="SUCCESS" if streams_on else "DANGER",
            ),
        ],
    ]
    if config.force_channel_id:
        rows.append([
            styled_button(
                f"Force-Join: {'ON' if force_on else 'OFF'}",
                callback_data="adm:tog:force_join_enabled",
                style="SUCCESS" if force_on else "DANGER",
            ),
        ])
    rows.append([styled_button("‹ Back", callback_data="adm:home", style="PRIMARY")])
    return InlineKeyboardMarkup(rows)


def _back_refresh_kb(refresh_cb: str) -> InlineKeyboardMarkup:
    return InlineKeyboardMarkup([
        [
            styled_button("🔄 Refresh", callback_data=refresh_cb, style="PRIMARY"),
            styled_button("‹ Back", callback_data="adm:home", style="DANGER"),
        ]
    ])


def _cancel_kb(back_cb: str = "adm:home") -> InlineKeyboardMarkup:
    return InlineKeyboardMarkup([[styled_button("✕ Cancel", callback_data=f"adm:cancel:{back_cb}", style="DANGER")]])


def _short_label(name: str, max_len: int = 26) -> str:
    clean = name.strip() or "file"
    return clean if len(clean) <= max_len else clean[: max_len - 1] + "…"


def register_admin_handlers(
    bot: Client,
    config: Config,
    db: Database,
    pool: StreamPool,
    build_record_links: Callable[..., dict[str, Any]],
    get_bot_username: Callable[[], str],
    clear_rename_state: Callable[[tuple[int, int]], None],
) -> None:
    """Register owner-only /admin panel, sub-views, and interactive prompts."""
    if config.owner_id <= 0:
        return

    owner_filter = filters.user(config.owner_id) & filters.private
    # key -> (kind, panel_msg_id, prompt_msg_id, expires_at)
    pending_inputs: dict[tuple[int, int], tuple[str, int, int, float]] = {}
    # key -> (source_chat_id, source_msg_id, expires_at)
    pending_broadcasts: dict[tuple[int, int], tuple[int, int, float]] = {}

    async def _edit_panel(msg: Message, text: str, markup: InlineKeyboardMarkup) -> None:
        try:
            await msg.edit_text(
                text,
                parse_mode=enums.ParseMode.HTML,
                reply_markup=markup,
                disable_web_page_preview=True,
            )
        except MessageNotModified:
            pass

    async def _render_home(msg: Message, *, as_reply: bool = False) -> None:
        stats = await db.get_stats()
        settings = await db.get_runtime_settings()
        text = admin_home_text(stats, settings, pool, config)
        markup = admin_home_keyboard()
        if as_reply:
            await flood_retry(
                lambda: msg.reply_text(
                    text,
                    parse_mode=enums.ParseMode.HTML,
                    reply_markup=markup,
                    disable_web_page_preview=True,
                    quote=True,
                )
            )
        else:
            await _edit_panel(msg, text, markup)

    async def _render_users(msg: Message, page: int) -> None:
        page = max(0, page)
        total = await db.count_users()
        users = await db.list_users(limit=_USERS_PAGE_SIZE, skip=page * _USERS_PAGE_SIZE)
        if not users and page > 0:
            page = max(0, (total - 1) // _USERS_PAGE_SIZE)
            users = await db.list_users(limit=_USERS_PAGE_SIZE, skip=page * _USERS_PAGE_SIZE)

        lines: list[str] = []
        for idx, doc in enumerate(users, start=page * _USERS_PAGE_SIZE + 1):
            uid = doc.get("user_id")
            uname = html.escape(str(doc.get("first_name") or "User"))
            is_banned = (await db.get_ban(int(uid))) is not None if isinstance(uid, int) else False
            badge = " [BANNED]" if is_banned else ""
            lines.append(f"{idx}. <i>{uname}</i> — <code>{uid}</code>{badge}")

        body = "\n".join(lines) or "<i>No users recorded yet.</i>"
        total_pages = max(1, (total + _USERS_PAGE_SIZE - 1) // _USERS_PAGE_SIZE)
        text = f"<b>Users</b> (Page {page + 1}/{total_pages} · Total {total})\n\n<blockquote>{body}</blockquote>"

        rows: list[list[InlineKeyboardButton]] = []
        nav: list[InlineKeyboardButton] = []
        if page > 0:
            nav.append(styled_button("‹ Prev", callback_data=f"adm:users:{page - 1}"))
        if (page + 1) * _USERS_PAGE_SIZE < total:
            nav.append(styled_button("Next ›", callback_data=f"adm:users:{page + 1}"))
        if nav:
            rows.append(nav)
        rows.append([
            styled_button("🚫 Ban ID", callback_data="adm:prompt:ban", style="DANGER"),
            styled_button("✓ Unban ID", callback_data="adm:prompt:unban", style="SUCCESS"),
        ])
        rows.append([styled_button("‹ Back", callback_data="adm:home", style="PRIMARY")])
        await _edit_panel(msg, text, InlineKeyboardMarkup(rows))

    async def _render_files(msg: Message, page: int) -> None:
        page = max(0, page)
        total = await db.count_files()
        files = await db.list_files(limit=_FILES_PAGE_SIZE, skip=page * _FILES_PAGE_SIZE)
        if not files and page > 0:
            page = max(0, (total - 1) // _FILES_PAGE_SIZE)
            files = await db.list_files(limit=_FILES_PAGE_SIZE, skip=page * _FILES_PAGE_SIZE)

        lines: list[str] = []
        rows: list[list[InlineKeyboardButton]] = []
        for idx, doc in enumerate(files, start=page * _FILES_PAGE_SIZE + 1):
            ph = str(doc.get("public_hash") or "")
            fname = str(doc.get("file_name") or "file")
            size = human_size(int(doc.get("file_size") or 0))
            hits = int(doc.get("hits") or 0)
            lines.append(f"{idx}. <i>{html.escape(_short_label(fname, 36))}</i> — {size} ({hits} hits)")
            if len(ph) == PUBLIC_HASH_LENGTH:
                rows.append([
                    styled_button(f"👁 {_short_label(fname, 20)}", callback_data=f"adm:fview:{ph}:{page}"),
                    styled_button("🗑 Delete", callback_data=f"adm:fdel:{ph}:{page}", style="DANGER"),
                ])

        body = "\n".join(lines) or "<i>No stored files yet.</i>"
        total_pages = max(1, (total + _FILES_PAGE_SIZE - 1) // _FILES_PAGE_SIZE)
        text = f"<b>Stored Files</b> (Page {page + 1}/{total_pages} · Total {total})\n\n<blockquote>{body}</blockquote>"

        nav: list[InlineKeyboardButton] = []
        if page > 0:
            nav.append(styled_button("‹ Prev", callback_data=f"adm:files:{page - 1}"))
        if (page + 1) * _FILES_PAGE_SIZE < total:
            nav.append(styled_button("Next ›", callback_data=f"adm:files:{page + 1}"))
        if nav:
            rows.append(nav)
        rows.append([
            styled_button("🔎 Search", callback_data="adm:prompt:search", style="PRIMARY"),
            styled_button("‹ Back", callback_data="adm:home", style="DANGER"),
        ])
        await _edit_panel(msg, text, InlineKeyboardMarkup(rows))

    async def _render_bans(msg: Message, page: int) -> None:
        page = max(0, page)
        total = await db.count_bans()
        bans = await db.list_bans(limit=_BANS_PAGE_SIZE, skip=page * _BANS_PAGE_SIZE)
        if not bans and page > 0:
            page = max(0, (total - 1) // _BANS_PAGE_SIZE)
            bans = await db.list_bans(limit=_BANS_PAGE_SIZE, skip=page * _BANS_PAGE_SIZE)

        lines: list[str] = []
        rows: list[list[InlineKeyboardButton]] = []
        for doc in bans:
            tid = int(doc.get("target_id") or 0)
            kind = str(doc.get("kind") or "user")
            reason = html.escape(str(doc.get("reason") or "—"))
            lines.append(f"• <code>{tid}</code> ({kind}) — <i>{reason}</i>")
            rows.append([styled_button(f"✓ Unban {tid}", callback_data=f"adm:unban:{tid}:{page}", style="SUCCESS")])

        body = "\n".join(lines) or "<i>No active bans.</i>"
        total_pages = max(1, (total + _BANS_PAGE_SIZE - 1) // _BANS_PAGE_SIZE)
        text = f"<b>Bans</b> (Page {page + 1}/{total_pages} · Total {total})\n\n<blockquote>{body}</blockquote>"

        nav: list[InlineKeyboardButton] = []
        if page > 0:
            nav.append(styled_button("‹ Prev", callback_data=f"adm:bans:{page - 1}"))
        if (page + 1) * _BANS_PAGE_SIZE < total:
            nav.append(styled_button("Next ›", callback_data=f"adm:bans:{page + 1}"))
        if nav:
            rows.append(nav)
        rows.append([
            styled_button("+ Ban ID", callback_data="adm:prompt:ban", style="DANGER"),
            styled_button("‹ Back", callback_data="adm:home", style="PRIMARY"),
        ])
        await _edit_panel(msg, text, InlineKeyboardMarkup(rows))

    @bot.on_message(filters.command("admin") & owner_filter)
    async def admin_cmd(_client: Client, msg: Message) -> None:
        await _render_home(msg, as_reply=True)

    @bot.on_callback_query(filters.regex(r"^adm:"))
    async def admin_callbacks(_client: Client, cb: CallbackQuery) -> None:
        user_id = cb.from_user.id if cb.from_user else None
        if user_id != config.owner_id:
            await cb.answer("Owner only.", show_alert=True)
            return
        msg = cb.message
        if msg is None or msg.chat is None:
            await cb.answer()
            return
        data = cb.data or ""
        parts = data.split(":")
        section = parts[1] if len(parts) > 1 else "home"
        key = (msg.chat.id, user_id)

        try:
            if section == "home":
                await cb.answer()
                await _render_home(msg)
            elif section == "stats":
                await cb.answer()
                stats = await db.get_stats()
                await _edit_panel(msg, admin_stats_text(stats), _back_refresh_kb("adm:stats"))
            elif section == "load":
                await cb.answer()
                loads = "\n".join(f"• Client {k}: <code>{v}</code>" for k, v in pool.snapshot().items()) or "• None"
                text = (
                    "<b>Live Load</b>\n\n"
                    f"<blockquote>▸ <b>Uptime :</b> <i>{_format_uptime(uptime_seconds())}</i>\n"
                    f"▸ <b>Clients :</b> <code>{pool.client_count}</code>\n"
                    f"▸ <b>Streams :</b> <code>{pool.total_load}/{config.max_concurrent_streams or '∞'}</code>\n"
                    f"▸ <b>Idle Timeout :</b> <code>{config.stream_idle_timeout}s</code>\n"
                    f"▸ <b>Setup Deadline :</b> <code>{config.setup_deadline}s</code></blockquote>\n\n"
                    f"<blockquote>{loads}</blockquote>"
                )
                await _edit_panel(msg, text, _back_refresh_kb("adm:load"))
            elif section == "users":
                await cb.answer()
                await _render_users(msg, int(parts[2]) if len(parts) > 2 else 0)
            elif section == "files":
                await cb.answer()
                await _render_files(msg, int(parts[2]) if len(parts) > 2 else 0)
            elif section == "bans":
                await cb.answer()
                await _render_bans(msg, int(parts[2]) if len(parts) > 2 else 0)
            elif section == "fview" and len(parts) >= 3:
                ph = parts[2]
                back_page = int(parts[3]) if len(parts) > 3 else 0
                record = await db.get_file_by_hash(ph)
                if record is None:
                    await cb.answer("File not found.", show_alert=True)
                    await _render_files(msg, back_page)
                    return
                await cb.answer()
                settings = await db.get_runtime_settings()
                links = build_record_links(record, stream_enabled=settings.get("stream_links_enabled", True))
                await flood_retry(
                    lambda: msg.reply_text(
                        format_links_html(links, get_bot_username()),
                        parse_mode=enums.ParseMode.HTML,
                        reply_markup=link_buttons(links, ph),
                        disable_web_page_preview=True,
                    )
                )
            elif section == "fdel" and len(parts) >= 3:
                ph = parts[2]
                back_page = int(parts[3]) if len(parts) > 3 else 0
                record = await db.get_file_by_hash(ph)
                if record is None:
                    await cb.answer("Already removed.", show_alert=True)
                    await _render_files(msg, back_page)
                    return
                await cb.answer()
                fname = html.escape(str(record.get("file_name") or "file"))
                kb = InlineKeyboardMarkup([
                    [
                        styled_button("🗑 Yes, Delete", callback_data=f"adm:fdelc:{ph}:{back_page}", style="DANGER"),
                        styled_button("Cancel", callback_data=f"adm:files:{back_page}"),
                    ]
                ])
                await _edit_panel(
                    msg,
                    f"<b>Delete File?</b>\n\n<blockquote><i>{fname}</i>\n<code>{ph}</code></blockquote>",
                    kb,
                )
            elif section == "fdelc" and len(parts) >= 3:
                ph = parts[2]
                back_page = int(parts[3]) if len(parts) > 3 else 0
                deleted = await db.delete_file_by_hash(ph)
                if deleted is not None:
                    mid = deleted.get("canonical_message_id")
                    if isinstance(mid, int):
                        try:
                            await bot.delete_messages(config.bin_channel, mid)
                        except Exception:
                            pass
                    await cb.answer("Deleted file & link.", show_alert=True)
                else:
                    await cb.answer("File not found.", show_alert=True)
                await _render_files(msg, back_page)
            elif section == "unban" and len(parts) >= 3:
                tid = int(parts[2])
                back_page = int(parts[3]) if len(parts) > 3 else 0
                await db.unban(tid)
                await cb.answer(f"Unbanned {tid}")
                await _render_bans(msg, back_page)
            elif section == "settings":
                await cb.answer()
                settings = await db.get_runtime_settings()
                await _edit_panel(msg, admin_settings_text(settings, config), admin_settings_keyboard(settings, config))
            elif section == "tog" and len(parts) >= 3:
                setting_key = parts[2]
                if setting_key not in {"maintenance", "stream_links_enabled", "force_join_enabled"}:
                    await cb.answer("Unknown setting.", show_alert=True)
                    return
                current = await db.get_runtime_settings()
                updated = await db.set_runtime_setting(setting_key, not current.get(setting_key, False))
                await cb.answer(f"Updated: {'ON' if updated[setting_key] else 'OFF'}")
                await _edit_panel(msg, admin_settings_text(updated, config), admin_settings_keyboard(updated, config))
            elif section == "prompt" and len(parts) >= 3:
                kind = parts[2]
                clear_rename_state(key)
                pending_broadcasts.pop(key, None)
                prompts = {
                    "ban": "Send the user/channel ID and optional reason:\n<code>123456789 spam</code>",
                    "unban": "Send the numeric ID to unban:\n<code>123456789</code>",
                    "search": "Send a filename keyword or 20-char hash to search:",
                }
                if kind not in prompts:
                    await cb.answer("Unknown action.", show_alert=True)
                    return
                await cb.answer()
                back_cb = "adm:files:0" if kind == "search" else "adm:bans:0"
                prompt_msg = await flood_retry(
                    lambda: msg.reply_text(
                        f"<blockquote>{prompts[kind]}</blockquote>",
                        parse_mode=enums.ParseMode.HTML,
                        reply_markup=_cancel_kb(back_cb),
                        quote=True,
                    )
                )
                pending_inputs[key] = (kind, msg.id, prompt_msg.id, time.monotonic() + _PROMPT_TTL_SECONDS)
            elif section == "bcast":
                clear_rename_state(key)
                pending_broadcasts.pop(key, None)
                await cb.answer()
                prompt_msg = await flood_retry(
                    lambda: msg.reply_text(
                        "<blockquote>Send or forward the message to broadcast to all users.</blockquote>",
                        parse_mode=enums.ParseMode.HTML,
                        reply_markup=_cancel_kb("adm:home"),
                        quote=True,
                    )
                )
                pending_inputs[key] = ("broadcast", msg.id, prompt_msg.id, time.monotonic() + _PROMPT_TTL_SECONDS)
            elif section == "bcast_go":
                entry = pending_broadcasts.pop(key, None)
                if entry is None or time.monotonic() > entry[2]:
                    await cb.answer("Broadcast expired.", show_alert=True)
                    return
                src_chat_id, src_msg_id, _ = entry
                await cb.answer("Starting broadcast...")
                user_ids = await db.all_user_ids()
                await _edit_panel(
                    msg,
                    f"<blockquote>Broadcasting to <code>{len(user_ids)}</code> users…</blockquote>",
                    InlineKeyboardMarkup([]),
                )
                ok = failed = removed = 0
                src_msg = await bot.get_messages(src_chat_id, src_msg_id)
                for uid in user_ids:
                    try:
                        await src_msg.copy(chat_id=uid)
                        ok += 1
                    except FloodWait as exc:
                        await asyncio.sleep(max(1, int(getattr(exc, "value", 5) or 5)))
                        try:
                            await src_msg.copy(chat_id=uid)
                            ok += 1
                        except Exception:
                            failed += 1
                    except (UserIsBlocked, InputUserDeactivated, PeerIdInvalid):
                        await db.delete_user(uid)
                        removed += 1
                    except Exception:
                        failed += 1
                summary = (
                    "<b>Broadcast Complete</b>\n\n"
                    f"<blockquote>▸ <b>Sent :</b> <code>{ok}</code>\n"
                    f"▸ <b>Failed :</b> <code>{failed}</code>\n"
                    f"▸ <b>Removed :</b> <code>{removed}</code></blockquote>"
                )
                await _edit_panel(msg, summary, _back_refresh_kb("adm:home"))
            elif section == "cancel":
                pending_inputs.pop(key, None)
                pending_broadcasts.pop(key, None)
                await cb.answer("Cancelled")
                try:
                    await msg.delete()
                except MessageDeleteForbidden:
                    pass
        except MessageNotModified:
            pass
        except Exception as exc:
            logger.error("Admin callback %s failed: %s", data, type(exc).__name__, exc_info=True)
            await cb.answer("Action failed.", show_alert=True)

    @bot.on_message(
        owner_filter
        & ~filters.command(["admin", "start", "help", "ping", "link", "status", "stats", "ban", "unban", "broadcast"]),
        group=0,
    )
    async def admin_prompt_input(_client: Client, msg: Message) -> None:
        if msg.chat is None or msg.from_user is None:
            return
        key = (msg.chat.id, msg.from_user.id)
        entry = pending_inputs.get(key)
        if entry is None:
            return
        kind, _panel_id, prompt_id, expires_at = entry
        if time.monotonic() > expires_at:
            pending_inputs.pop(key, None)
            return
        pending_inputs.pop(key, None)
        msg.stop_propagation()

        try:
            await bot.delete_messages(msg.chat.id, prompt_id)
        except Exception:
            pass

        if kind == "broadcast":
            total_users = await db.count_users()
            pending_broadcasts[key] = (msg.chat.id, msg.id, time.monotonic() + _BROADCAST_TTL_SECONDS)
            kb = InlineKeyboardMarkup([
                [
                    styled_button(f"▸ Send ({total_users})", callback_data="adm:bcast_go", style="SUCCESS"),
                    styled_button("✕ Cancel", callback_data="adm:cancel:adm:home", style="DANGER"),
                ]
            ])
            await flood_retry(
                lambda: msg.reply_text(
                    f"<blockquote>Ready to broadcast this message to <code>{total_users}</code> users?</blockquote>",
                    parse_mode=enums.ParseMode.HTML,
                    reply_markup=kb,
                    quote=True,
                )
            )
            return

        if not msg.text:
            await msg.reply_text("Please send text input.", quote=True)
            return

        if kind == "ban":
            parsed = parse_ban_input(msg.text)
            if parsed is None:
                await msg.reply_text(
                    "Invalid ID. Example: <code>123456789 spam</code>",
                    parse_mode=enums.ParseMode.HTML,
                )
                return
            tid, reason = parsed
            target_kind = "channel" if tid < 0 else "user"
            await db.ban(tid, target_kind, reason)
            await msg.reply_text(
                f"<blockquote>Banned {target_kind} <code>{tid}</code>.</blockquote>",
                parse_mode=enums.ParseMode.HTML,
                quote=True,
            )
        elif kind == "unban":
            try:
                tid = int(msg.text.strip())
            except ValueError:
                await msg.reply_text("Invalid numeric ID.", quote=True)
                return
            removed = await db.unban(tid)
            label = f"Unbanned <code>{tid}</code>." if removed else f"<code>{tid}</code> was not banned."
            await msg.reply_text(f"<blockquote>{label}</blockquote>", parse_mode=enums.ParseMode.HTML, quote=True)
        elif kind == "search":
            matches = await db.search_files(msg.text)
            if not matches:
                await msg.reply_text(
                    "<blockquote>No matching files found.</blockquote>",
                    parse_mode=enums.ParseMode.HTML,
                )
                return
            lines: list[str] = []
            rows: list[list[InlineKeyboardButton]] = []
            for doc in matches:
                ph = str(doc.get("public_hash") or "")
                fname = str(doc.get("file_name") or "file")
                size = human_size(int(doc.get("file_size") or 0))
                lines.append(f"• <i>{html.escape(_short_label(fname, 36))}</i> — {size}")
                if len(ph) == PUBLIC_HASH_LENGTH:
                    rows.append([
                        styled_button(f"👁 {_short_label(fname, 20)}", callback_data=f"adm:fview:{ph}:0"),
                        styled_button("🗑 Delete", callback_data=f"adm:fdel:{ph}:0", style="DANGER"),
                    ])
            rows.append([styled_button("‹ Admin Panel", callback_data="adm:home", style="PRIMARY")])
            await msg.reply_text(
                "<b>Search Results</b>\n\n<blockquote>" + "\n".join(lines) + "</blockquote>",
                parse_mode=enums.ParseMode.HTML,
                reply_markup=InlineKeyboardMarkup(rows),
                quote=True,
            )
