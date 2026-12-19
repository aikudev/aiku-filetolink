"""Entry point and graceful service lifecycle for Aiku File to Link."""

from __future__ import annotations

import asyncio
import logging
import signal
from pathlib import Path

from aiohttp import web
from pyrogram import Client
from pyrogram.types import BotCommand, BotCommandScopeChat

from aiku_f2l import __version__
from aiku_f2l.bot import register_handlers
from aiku_f2l.config import Config, ConfigError, load_config
from aiku_f2l.db import Database
from aiku_f2l.server import create_app
from aiku_f2l.streamer import StreamPool

logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s | %(levelname)-7s | %(name)s | %(message)s",
)
logger = logging.getLogger("aiku_f2l")


def _run_event_loop(coro) -> None:
    try:
        import uvloop  # type: ignore[import-not-found]
    except ImportError:
        asyncio.run(coro)
        return
    uvloop.run(coro)


def _build_client(name: str, token: str, config: Config) -> Client:
    session_dir = Path(config.session_dir)
    session_dir.mkdir(parents=True, exist_ok=True)
    return Client(
        name=name,
        api_id=config.api_id,
        api_hash=config.api_hash,
        bot_token=token,
        sleep_threshold=config.sleep_threshold,
        workers=config.workers,
        max_concurrent_transmissions=1000,
        workdir=str(session_dir),
    )


async def _start_secondary_clients(
    config: Config,
    pool: StreamPool,
    started_clients: list[tuple[int, Client]],
) -> None:
    for slot, token in config.multi_tokens.items():
        client = _build_client(f"aiku_worker_{slot}", token, config)
        try:
            await client.start()
            await client.get_chat(config.bin_channel)
            pool.register(slot, client)
            started_clients.append((slot, client))
            logger.info("Started secondary client slot %d (@%s)", slot, getattr(client.me, "username", "?"))
        except BaseException as exc:
            try:
                await client.stop()
            except Exception:
                pass
            if isinstance(exc, asyncio.CancelledError):
                raise
            logger.warning("Skipping MULTI_TOKEN%d: %s", slot, type(exc).__name__)


async def _set_bot_commands(bot: Client, owner_id: int) -> None:
    public_commands = [
        BotCommand("start", "Start"),
        BotCommand("help", "Help"),
        BotCommand("ping", "Ping"),
        BotCommand("link", "Get link (group reply)"),
    ]
    try:
        await bot.set_bot_commands(public_commands)
    except Exception as exc:
        logger.warning("Could not register public bot commands: %s", type(exc).__name__)
    if owner_id > 0:
        owner_commands = [
            *public_commands,
            BotCommand("admin", "Admin panel"),
            BotCommand("status", "System status"),
            BotCommand("stats", "Database stats"),
            BotCommand("ban", "Ban user or channel"),
            BotCommand("unban", "Unban user or channel"),
            BotCommand("broadcast", "Broadcast message"),
        ]
        try:
            await bot.set_bot_commands(owner_commands, scope=BotCommandScopeChat(chat_id=owner_id))
        except Exception as exc:
            logger.warning("Could not register owner bot commands: %s", type(exc).__name__)


async def run(config: Config) -> None:
    db = Database(config.database_url, config.database_name)
    await db.ping()
    await db.ensure_indexes()
    logger.info("Connected to MongoDB database %r", config.database_name)

    pool = StreamPool(
        bin_channel=config.bin_channel,
        max_total=config.max_concurrent_streams,
        idle_timeout=float(config.stream_idle_timeout),
        setup_deadline=float(config.setup_deadline),
    )
    bot_username: dict[str, str] = {"value": ""}
    started_clients: list[tuple[int, Client]] = []

    app = create_app(config, db, pool, bot_username)
    runner = web.AppRunner(app)
    await runner.setup()
    site = web.TCPSite(runner, host=config.bind_address, port=config.port)
    await site.start()
    logger.info("HTTP server listening on %s:%d (public: %s)", config.bind_address, config.port, config.public_url)

    primary = _build_client("aiku_primary", config.bot_token, config)
    register_handlers(primary, config, db, pool)

    stop_event = asyncio.Event()
    loop = asyncio.get_running_loop()
    for sig in (signal.SIGINT, signal.SIGTERM):
        try:
            loop.add_signal_handler(sig, stop_event.set)
        except NotImplementedError:
            pass

    secondary_task: asyncio.Task[None] | None = None
    try:
        await primary.start()
        bot_username["value"] = getattr(primary.me, "username", "") or ""
        await primary.get_chat(config.bin_channel)
        pool.register(0, primary)
        started_clients.append((0, primary))
        logger.info("Aiku File to Link v%s started as @%s", __version__, bot_username["value"] or "?")

        if config.set_commands:
            await _set_bot_commands(primary, config.owner_id)

        if config.multi_tokens:
            secondary_task = asyncio.create_task(_start_secondary_clients(config, pool, started_clients))

        await stop_event.wait()
    finally:
        logger.info("Shutting down...")
        if secondary_task is not None and not secondary_task.done():
            secondary_task.cancel()
            try:
                await secondary_task
            except asyncio.CancelledError:
                pass
        for slot, client in reversed(started_clients):
            pool.remove(slot)
            try:
                await client.stop()
            except Exception as exc:
                logger.warning("Failed stopping client %d: %s", slot, type(exc).__name__)
        if not any(client is primary for _, client in started_clients):
            try:
                await primary.stop()
            except Exception:
                pass
        await runner.cleanup()
        await db.close()
        logger.info("Shutdown complete.")


def main() -> None:
    try:
        config = load_config()
    except ConfigError as exc:
        logger.critical("Configuration error:")
        for problem in exc.problems:
            logger.critical("  - %s", problem)
        raise SystemExit(1) from exc
    _run_event_loop(run(config))


if __name__ == "__main__":
    main()
