"""Telegram bot handlers for Aiku File to Link."""

from __future__ import annotations

import asyncio
import html
import logging
import time
from functools import partial
from typing import Any

from pyrogram import Client, enums, filters
from pyrogram.errors import (
    FloodWait,
    InputUserDeactivated,
    MessageDeleteForbidden,
    MessageIdInvalid,
    MessageNotModified,
    PeerIdInvalid,
    UserIsBlocked,
    UserNotParticipant,
)
from pyrogram.types import CallbackQuery, InlineKeyboardButton, InlineKeyboardMarkup, Message

from aiku_f2l import __version__, uptime_seconds
from aiku_f2l.config import Config
from aiku_f2l.db import Database
from aiku_f2l.media import build_links, extract_media_info
from aiku_f2l.messages import (
    about_keyboard,
    about_text,
    close_keyboard,
    format_links_html,
    help_text,
    link_buttons,
    start_keyboard,
    welcome_text,
)
from aiku_f2l.streamer import StreamPool, fetch_messages, flood_retry

logger = logging.getLogger(__name__)

_BATCH_STEP = 10
_LINKS_PER_MSG = 20


def register_handlers(bot: Client, config: Config, db: Database, pool: StreamPool) -> None:
    """Attach all user, group, channel, callback, and owner handlers to bot."""

    async def _force_info() -> tuple[str, str]:
        if not config.force_channel_id:
            return "", ""
        try:
            chat = await flood_retry(lambda: bot.get_chat(config.force_channel_id))
        except Exception as exc:
            logger.warning("Could not inspect FORCE_CHANNEL_ID: %s", type(exc).__name__)
            return "", ""
        title = getattr(chat, "title", None) or "Channel"
        username = getattr(chat, "username", None)
        url = f"https://t.me/{username}" if username else (getattr(chat, "invite_link", None) or "")
        return url, title

    async def _check_access(msg: Message) -> bool:
        user = msg.from_user
        if user is None:
            return True
        if config.owner_id and user.id == config.owner_id:
            return True
        ban = await db.get_ban(user.id)
        if ban is not None:
            reason = html.escape(str(ban.get("reason") or "Banned"))
            await flood_retry(
                lambda: msg.reply_text(
                    f"<b>Access denied:</b> {reason}",
                    parse_mode=enums.ParseMode.HTML,
                )
            )
            return False
        if config.force_channel_id:
            try:
                await flood_retry(lambda: bot.get_chat_member(config.force_channel_id, user.id))
            except UserNotParticipant:
                url, title = await _force_info()
                kb = (
                    InlineKeyboardMarkup([[InlineKeyboardButton(f"Join {title}", url=url)]])
                    if url
                    else None
                )
                await flood_retry(
                    lambda: msg.reply_text(
                        f"Please join <b>{html.escape(title or 'our channel')}</b> to use this bot.",
                        parse_mode=enums.ParseMode.HTML,
                        reply_markup=kb,
                    )
                )
                return False
            except Exception as exc:
                logger.warning("Force-join check failed: %s", type(exc).__name__)
        return True

    async def _copy_to_bin(src: Message) -> int | None:
        try:
            copied = await flood_retry(lambda: src.copy(chat_id=config.bin_channel))
        except Exception as exc:
            if "MEDIA_CAPTION_TOO_LONG" in str(exc):
                copied = await flood_retry(lambda: src.copy(chat_id=config.bin_channel, caption=None))
            else:
                logger.error("Failed to copy message %s to BIN_CHANNEL: %s", src.id, type(exc).__name__, exc_info=True)
                return None
        return int(copied.id) if copied is not None else None

    async def _is_bot_admin(chat_id: int) -> bool:
        me = bot.me
        if me is None:
            return False
        try:
            member = await flood_retry(lambda: bot.get_chat_member(chat_id, me.id))
        except Exception:
            return False
        return member.status in (enums.ChatMemberStatus.ADMINISTRATOR, enums.ChatMemberStatus.OWNER)

    async def _process_media(src: Message) -> dict[str, Any] | None:
        info = extract_media_info(src)
        if info is None:
            return None
        record, _reused = await db.get_or_create_file(info, lambda: _copy_to_bin(src))
        if record is None:
            return None
        return build_links(
            base_url=config.public_url,
            public_hash=str(record["public_hash"]),
            file_name=str(record["file_name"]),
            file_size=int(record.get("file_size") or 0),
            mime_type=str(record.get("mime_type") or "application/octet-stream"),
            aiku_player_url=config.aiku_player_url,
        )

    @bot.on_message(filters.command("start") & filters.private)
    async def start_cmd(_client: Client, msg: Message) -> None:
        if msg.from_user:
            await db.ensure_user(msg.from_user.id, msg.from_user.first_name or "")
        if not await _check_access(msg):
            return
        force_url, force_title = await _force_info()
        await flood_retry(
            lambda: msg.reply_text(
                welcome_text(msg.from_user.first_name if msg.from_user else "there"),
                parse_mode=enums.ParseMode.HTML,
                reply_markup=start_keyboard(force_url, force_title),
                disable_web_page_preview=True,
                quote=True,
            )
        )

    @bot.on_message(filters.command("help") & filters.private)
    async def help_cmd(_client: Client, msg: Message) -> None:
        if msg.from_user:
            await db.ensure_user(msg.from_user.id, msg.from_user.first_name or "")
        if not await _check_access(msg):
            return
        await flood_retry(
            lambda: msg.reply_text(
                help_text(config.max_batch_files),
                parse_mode=enums.ParseMode.HTML,
                reply_markup=close_keyboard(),
                disable_web_page_preview=True,
                quote=True,
            )
        )

    @bot.on_message(filters.command("about") & filters.private)
    async def about_cmd(_client: Client, msg: Message) -> None:
        if msg.from_user:
            await db.ensure_user(msg.from_user.id, msg.from_user.first_name or "")
        if not await _check_access(msg):
            return
        await flood_retry(
            lambda: msg.reply_text(
                about_text(__version__),
                parse_mode=enums.ParseMode.HTML,
                reply_markup=about_keyboard(),
                disable_web_page_preview=True,
                quote=True,
            )
        )

    @bot.on_message(filters.command("ping"))
    async def ping_cmd(_client: Client, msg: Message) -> None:
        t0 = time.monotonic()
        sent = await flood_retry(lambda: msg.reply_text("Pinging...", quote=True))
        ms = (time.monotonic() - t0) * 1000
        await flood_retry(
            lambda: sent.edit_text(f"<b>Pong!</b> <code>{ms:.1f} ms</code>", parse_mode=enums.ParseMode.HTML)
        )

    @bot.on_callback_query(filters.regex(r"^(help|about|close)$"))
    async def ui_callbacks(_client: Client, cb: CallbackQuery) -> None:
        action = cb.data or ""
        msg = cb.message
        if msg is None:
            await cb.answer()
            return
        try:
            await cb.answer()
            if action == "close":
                await msg.delete()
            elif action == "help":
                await msg.edit_text(
                    help_text(config.max_batch_files),
                    parse_mode=enums.ParseMode.HTML,
                    reply_markup=close_keyboard(),
                    disable_web_page_preview=True,
                )
            elif action == "about":
                await msg.edit_text(
                    about_text(__version__),
                    parse_mode=enums.ParseMode.HTML,
                    reply_markup=about_keyboard(),
                    disable_web_page_preview=True,
                )
        except (MessageNotModified, MessageDeleteForbidden):
            pass
        except Exception as exc:
            logger.error("Callback %s failed: %s", action, type(exc).__name__, exc_info=True)

    @bot.on_message(
        filters.private
        & filters.incoming
        & (
            filters.document
            | filters.video
            | filters.audio
            | filters.photo
            | filters.voice
            | filters.animation
            | filters.video_note
        )
    )
    async def private_media(_client: Client, msg: Message) -> None:
        if msg.from_user:
            await db.ensure_user(msg.from_user.id, msg.from_user.first_name or "")
        if not await _check_access(msg):
            return
        status = await flood_retry(lambda: msg.reply_text("Processing file...", quote=True))
        try:
            links = await _process_media(msg)
            if links is None:
                await status.edit_text("Could not process this file. Please try again.")
                return
            await status.edit_text(
                format_links_html(links),
                parse_mode=enums.ParseMode.HTML,
                reply_markup=link_buttons(links),
                disable_web_page_preview=True,
            )
        except Exception as exc:
            logger.error("Private media handler failed for %s: %s", msg.id, type(exc).__name__, exc_info=True)
            await status.edit_text("Something went wrong while generating your link.")

    @bot.on_message(filters.command("link") & ~filters.private)
    async def group_link(_client: Client, msg: Message) -> None:
        chat = msg.chat
        if chat is None:
            return
        if msg.from_user:
            await db.ensure_user(msg.from_user.id, msg.from_user.first_name or "")
        if not await _check_access(msg):
            return
        if chat.type in (enums.ChatType.GROUP, enums.ChatType.SUPERGROUP) and not await _is_bot_admin(chat.id):
            await flood_retry(lambda: msg.reply_text("Make me an admin in this group first.", quote=True))
            return
        replied = msg.reply_to_message
        if replied is None or extract_media_info(replied) is None:
            await flood_retry(
                lambda: msg.reply_text(
                    "Reply to a media file with <code>/link</code>.",
                    parse_mode=enums.ParseMode.HTML,
                    quote=True,
                )
            )
            return

        parts = (msg.text or "").split()
        count = 1
        if len(parts) > 1:
            try:
                count = int(parts[1])
            except ValueError:
                await flood_retry(
                    lambda: msg.reply_text(
                        f"Usage: <code>/link [1-{config.max_batch_files}]</code>",
                        parse_mode=enums.ParseMode.HTML,
                        quote=True,
                    )
                )
                return
            if not 1 <= count <= config.max_batch_files:
                await flood_retry(
                    lambda: msg.reply_text(f"Batch count must be between 1 and {config.max_batch_files}.", quote=True)
                )
                return

        status = await flood_retry(lambda: msg.reply_text("Processing...", quote=True))
        try:
            if count == 1:
                links = await _process_media(replied)
                if links is None:
                    await status.edit_text("Could not process this file.")
                    return
                await status.edit_text(
                    format_links_html(links),
                    parse_mode=enums.ParseMode.HTML,
                    reply_markup=link_buttons(links),
                    disable_web_page_preview=True,
                )
                return

            results: list[str] = []
            failed = 0
            for start_offset in range(0, count, _BATCH_STEP):
                size = min(_BATCH_STEP, count - start_offset)
                ids = list(range(replied.id + start_offset, replied.id + start_offset + size))
                batch = await flood_retry(
                    partial(fetch_messages, bot, chat.id, ids, timeout=float(config.setup_deadline))
                )
                for item in batch:
                    links = await _process_media(item)
                    if links:
                        results.append(html.escape(links["download_url"]))
                    else:
                        failed += 1

            for idx in range(0, len(results), _LINKS_PER_MSG):
                chunk = results[idx : idx + _LINKS_PER_MSG]
                body = f"<b>Batch Links ({len(chunk)}):</b>\n\n<code>" + "\n".join(chunk) + "</code>"
                await flood_retry(
                    partial(
                        msg.reply_text,
                        body,
                        parse_mode=enums.ParseMode.HTML,
                        disable_web_page_preview=True,
                        quote=True,
                    )
                )
            await status.edit_text(f"Done: {len(results)} succeeded, {failed} failed.")
        except Exception as exc:
            logger.error("Group /link failed: %s", type(exc).__name__, exc_info=True)
            await status.edit_text("Failed to process request.")

    if config.channel_mode:
        @bot.on_message(
            filters.channel
            & filters.incoming
            & (filters.document | filters.video | filters.audio)
            & ~filters.chat(config.bin_channel)
        )
        async def channel_media(_client: Client, msg: Message) -> None:
            chat = msg.chat
            if chat is None or chat.id in config.banned_channels:
                return
            if await db.get_ban(chat.id) is not None:
                return
            if not await _is_bot_admin(chat.id):
                return
            try:
                links = await _process_media(msg)
                if links is None:
                    return
                try:
                    await flood_retry(lambda: msg.edit_reply_markup(reply_markup=link_buttons(links)))
                except (MessageNotModified, MessageDeleteForbidden, MessageIdInvalid):
                    await flood_retry(
                        lambda: msg.reply_text(
                            format_links_html(links),
                            parse_mode=enums.ParseMode.HTML,
                            reply_markup=link_buttons(links),
                            disable_web_page_preview=True,
                        )
                    )
            except Exception as exc:
                logger.error("Channel handler failed for %s: %s", msg.id, type(exc).__name__, exc_info=True)

    if config.owner_id > 0:
        owner_filter = filters.user(config.owner_id) & filters.private

        @bot.on_message(filters.command("status") & owner_filter)
        async def status_cmd(_client: Client, msg: Message) -> None:
            loads = "\n".join(f"• Client {k}: <code>{v}</code>" for k, v in pool.snapshot().items()) or "• None"
            await flood_retry(
                lambda: msg.reply_text(
                    "<b>Aiku File to Link — Status</b>\n\n"
                    f"Version: <code>{html.escape(__version__)}</code>\n"
                    f"Uptime: <code>{uptime_seconds()}s</code>\n"
                    f"Clients: <code>{pool.client_count}</code>\n"
                    f"Active streams: <code>{pool.total_load}</code>\n\n"
                    f"{loads}",
                    parse_mode=enums.ParseMode.HTML,
                    quote=True,
                )
            )

        @bot.on_message(filters.command("stats") & owner_filter)
        async def stats_cmd(_client: Client, msg: Message) -> None:
            users = await db.count_users()
            files = await db.count_files()
            await flood_retry(
                lambda: msg.reply_text(
                    "<b>Database Stats</b>\n\n"
                    f"Users: <code>{users}</code>\n"
                    f"Stored files: <code>{files}</code>",
                    parse_mode=enums.ParseMode.HTML,
                    quote=True,
                )
            )

        @bot.on_message(filters.command("ban") & owner_filter)
        async def ban_cmd(_client: Client, msg: Message) -> None:
            parts = (msg.text or "").split(maxsplit=2)
            if len(parts) < 2:
                await msg.reply_text("Usage: <code>/ban &lt;id&gt; [reason]</code>", parse_mode=enums.ParseMode.HTML)
                return
            try:
                target_id = int(parts[1])
            except ValueError:
                await msg.reply_text("Invalid numeric ID.")
                return
            reason = parts[2] if len(parts) > 2 else ""
            kind = "channel" if target_id < 0 else "user"
            await db.ban(target_id, kind, reason)
            await msg.reply_text(f"Banned {kind} <code>{target_id}</code>.", parse_mode=enums.ParseMode.HTML)

        @bot.on_message(filters.command("unban") & owner_filter)
        async def unban_cmd(_client: Client, msg: Message) -> None:
            parts = (msg.text or "").split(maxsplit=1)
            if len(parts) < 2:
                await msg.reply_text("Usage: <code>/unban &lt;id&gt;</code>", parse_mode=enums.ParseMode.HTML)
                return
            try:
                target_id = int(parts[1])
            except ValueError:
                await msg.reply_text("Invalid numeric ID.")
                return
            removed = await db.unban(target_id)
            text = f"Unbanned <code>{target_id}</code>." if removed else f"<code>{target_id}</code> was not banned."
            await msg.reply_text(text, parse_mode=enums.ParseMode.HTML)

        @bot.on_message(filters.command("broadcast") & owner_filter)
        async def broadcast_cmd(_client: Client, msg: Message) -> None:
            source = msg.reply_to_message
            if source is None:
                await msg.reply_text(
                    "Reply to a message with <code>/broadcast</code>.",
                    parse_mode=enums.ParseMode.HTML,
                )
                return
            user_ids = await db.all_user_ids()
            status = await msg.reply_text(f"Broadcasting to {len(user_ids)} users...")
            ok = failed = removed = 0
            for uid in user_ids:
                try:
                    await source.copy(chat_id=uid)
                    ok += 1
                except FloodWait as exc:
                    await asyncio.sleep(max(1, int(getattr(exc, "value", 5) or 5)))
                    try:
                        await source.copy(chat_id=uid)
                        ok += 1
                    except Exception:
                        failed += 1
                except (UserIsBlocked, InputUserDeactivated, PeerIdInvalid):
                    await db.delete_user(uid)
                    removed += 1
                except Exception:
                    failed += 1
            await status.edit_text(f"Broadcast done — sent: {ok}, failed: {failed}, removed: {removed}")
