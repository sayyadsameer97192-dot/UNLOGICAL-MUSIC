"""UNLOGICAL MUSIC — main entry point.

Run:  python bot.py        (needs DISCORD_TOKEN in the environment or a .env file)
"""
from __future__ import annotations

import asyncio
import logging
import re
import shutil
import signal
import sys
import time
from typing import Any, Coroutine

import aiohttp
import discord
from aiohttp import web
from discord import app_commands
from discord.ext import commands

from unlogical import theme
from unlogical.cogs.help import registry_problems
from unlogical.config import Config, RedactFilter, load_config
from unlogical.db import Database, Store
from unlogical.helpers import UserCheckFailure
from unlogical.player import PlayerManager
from unlogical.smart_search import AiEnhancer, SmartSearch
from unlogical.sources import Sources
from unlogical.utils import UserFacingError

log = logging.getLogger("unlogical")

EXTENSIONS = (
    "unlogical.cogs.music",
    "unlogical.cogs.playlists",
    "unlogical.cogs.effects",
    "unlogical.cogs.settings",
    "unlogical.cogs.profile",
    "unlogical.cogs.help",
    "unlogical.cogs.owner",
)


def _unwrap(error: BaseException) -> BaseException:
    for _ in range(5):
        inner = getattr(error, "original", None)
        if inner is None or inner is error:
            break
        error = inner
    return error


def _ver(text: str) -> tuple[int, ...]:
    parts: list[int] = []
    for piece in re.split(r"[.+\-]", text or ""):
        if not piece.isdigit():
            break
        parts.append(int(piece))
    return tuple(parts)


def voice_stack_problem(discord_py: str, davey: str | None) -> str | None:
    """Known-bad voice dependency combinations (they connect fine but play SILENCE)."""
    if davey is None:
        return "The 'davey' package is missing: Discord voice needs it. Install discord.py[voice]."
    if _ver(davey) >= (0, 2) and _ver(discord_py) <= (2, 7, 1):
        return (
            f"davey {davey} with discord.py {discord_py} plays SILENT audio (the bot looks like it is speaking but nobody "
            "hears it). Pin 'davey>=0.1.7,<0.2' in requirements.txt and redeploy."
        )
    return None


async def _dynamic_prefix(bot: "UnlogicalBot", message: discord.Message) -> list[str]:
    """Prefixes for one message: @mention + the server's prefix (or the default) + "" for no-prefix users."""
    prefixes = [bot.cfg.prefix]
    if message.guild is not None and bot.store is not None:
        try:
            custom = (await bot.store.get_settings(message.guild.id)).get("prefix")
        except Exception:  # noqa: BLE001 - a database hiccup must never stop commands working
            custom = None
        if custom:
            prefixes = [str(custom)]
    if bot.cfg.enable_prefix_commands and bot.store is not None and await bot.is_no_prefix(message.author):
        prefixes.append("")  # empty prefix = the command name alone is enough; must stay last
    return commands.when_mentioned_or(*prefixes)(bot, message)


def _interaction_expired(error: BaseException) -> bool:
    """Discord error 10062: the 3-second window to acknowledge the interaction was missed."""
    return isinstance(error, discord.NotFound) and getattr(error, "code", None) == 10062


class UnlogicalBot(commands.Bot):
    def __init__(self, cfg: Config) -> None:
        intents = discord.Intents.default()
        intents.typing = False
        intents.message_content = cfg.enable_prefix_commands  # privileged: only when prefix commands are enabled
        super().__init__(
            command_prefix=_dynamic_prefix,
            intents=intents,
            help_command=None,
            case_insensitive=True,
            strip_after_prefix=True,
            owner_ids=set(cfg.owner_ids),
            allowed_mentions=discord.AllowedMentions.none(),
            activity=discord.Activity(type=discord.ActivityType.listening, name="/help • UNLOGICAL MUSIC"),
        )
        self.cfg = cfg
        self.started_at = time.time()
        self.session: aiohttp.ClientSession | None = None
        self.db: Database | None = None
        self.store: Store = None  # type: ignore[assignment]
        self.sources: Sources = None  # type: ignore[assignment]
        self.smart: SmartSearch = None  # type: ignore[assignment]
        self.players: PlayerManager = None  # type: ignore[assignment]
        self._tasks: set[asyncio.Task] = set()
        self._web_runner: web.AppRunner | None = None
        self._closing = False
        self._ready_once = False
        self._reported: set[int] = set()

    # ------------------------------------------------------------------ helpers
    async def is_no_prefix(self, user: discord.abc.User) -> bool:
        """Owners (unless OWNERS_NO_PREFIX=false) and users added with /owner noprefix may skip the prefix."""
        if user.id in self.store.noprefix:
            return True
        if not self.cfg.owners_no_prefix:
            return False
        if user.id in self.owner_ids:
            return True
        return False if self.owner_ids else await self.is_owner(user)  # no OWNER_IDS: use the Discord application owner

    def spawn(self, coro: Coroutine[Any, Any, Any], *, name: str | None = None) -> asyncio.Task:
        """Run a background task whose failures are always logged."""
        task = asyncio.create_task(coro, name=name)
        self._tasks.add(task)
        task.add_done_callback(self._task_done)
        return task

    def _task_done(self, task: asyncio.Task) -> None:
        self._tasks.discard(task)
        if not task.cancelled() and task.exception() is not None:
            log.error("Background task %r failed", task.get_name(), exc_info=task.exception())

    # ------------------------------------------------------------------ startup
    async def setup_hook(self) -> None:
        cfg = self.cfg
        self.session = aiohttp.ClientSession(headers={"User-Agent": "UNLOGICAL-MUSIC/1.0"})
        self.db = Database(cfg.database_url, cfg.sqlite_path)
        await self.db.connect()
        self.store = Store(self.db, cfg.default_volume)
        await self.store.init()
        self.sources = Sources(cfg, self.session)
        ai = AiEnhancer(self.session, cfg.ai_api_key, cfg.ai_base_url, cfg.ai_model) if cfg.ai_enabled else None
        self.smart = SmartSearch(self.sources.search, ai)
        self.players = PlayerManager(self)

        for extension in EXTENSIONS:
            await self.load_extension(extension)
        missing = registry_problems(self)
        if missing:
            log.error("Help panel lists commands that are not registered: %s", ", ".join(missing))

        self.add_check(self._blacklist_check)
        self.tree.on_error = self.on_tree_error  # type: ignore[assignment]
        self._startup_checks()
        self.spawn(self._lag_monitor(), name="lag-monitor")
        await self._start_web()
        if cfg.sync_on_start:
            await self._sync_commands()

    def _startup_checks(self) -> None:
        if not discord.opus.is_loaded():
            for name in ("libopus.so.0", "libopus.so", "opus"):
                try:
                    discord.opus.load_opus(name)
                    break
                except OSError:
                    continue
        try:
            from importlib.metadata import PackageNotFoundError, version

            dpy = version("discord.py")
            try:
                davey: str | None = version("davey")
            except PackageNotFoundError:
                davey = None
            log.info("Voice stack: discord.py %s, davey %s", dpy, davey or "MISSING")
            problem = voice_stack_problem(dpy, davey)
            if problem:
                log.error(problem)
        except Exception:  # noqa: BLE001 - diagnostics must never stop the bot
            log.debug("could not inspect the voice stack", exc_info=True)
        if not discord.opus.is_loaded():
            log.error("libopus could not be loaded — voice playback will not work. Install libopus (see Dockerfile).")
        if shutil.which(self.cfg.ffmpeg_path) is None:
            log.error("FFmpeg not found (%r). Install FFmpeg or set FFMPEG_PATH; playback will fail without it.", self.cfg.ffmpeg_path)
        if shutil.which("deno") is None and shutil.which("node") is None:
            log.warning("No JavaScript runtime (deno/node) found: yt-dlp may fail to extract YouTube audio.")
        if self.cfg.ai_enabled:
            log.info("Optional AI search enhancement is ON (model: %s).", self.cfg.ai_model)
        if not self.cfg.owner_ids:
            log.info("OWNER_IDS not set: the Discord application owner will be used for /owner commands.")

    async def _sync_commands(self) -> None:
        try:
            if self.cfg.dev_guild_id:
                guild = discord.Object(id=self.cfg.dev_guild_id)
                self.tree.copy_global_to(guild=guild)
                synced = await self.tree.sync(guild=guild)
                log.info("Synced %d command(s) to dev guild %s.", len(synced), self.cfg.dev_guild_id)
            else:
                synced = await self.tree.sync()
                log.info("Synced %d global command(s).", len(synced))
        except discord.HTTPException as exc:
            log.warning("Command sync failed (%s). Use /owner sync later.", exc.status)

    async def _start_web(self) -> None:
        """Tiny HTTP server: Render needs a bound port, and uptime monitors can ping /health."""

        async def health(_: web.Request) -> web.Response:
            latency = self.latency
            return web.json_response({
                "status": "ok" if self.is_ready() else "starting",
                "guilds": len(self.guilds),
                "voice_sessions": len(self.players) if self.players is not None else 0,
                "latency_ms": round(latency * 1000) if latency == latency else None,
                "uptime_s": int(time.time() - self.started_at),
            })

        app = web.Application()
        for path in ("/", "/health", "/healthz"):
            app.router.add_get(path, health)
        self._web_runner = web.AppRunner(app, access_log=None)
        await self._web_runner.setup()
        await web.TCPSite(self._web_runner, "0.0.0.0", self.cfg.port).start()
        log.info("Health endpoint listening on port %d.", self.cfg.port)

    # ------------------------------------------------------------------ events
    async def on_ready(self) -> None:
        log.info("Logged in as %s (id %s) in %d server(s).", self.user, getattr(self.user, "id", "?"), len(self.guilds))
        if self._ready_once:
            return
        self._ready_once = True
        self.spawn(self._recover(), name="queue-recovery")

    async def _lag_monitor(self) -> None:
        """Warn when the event loop is starved (typical on 0.1 CPU hosts): interactions then miss Discord's 3 s window."""
        last_warning = 0.0
        while True:
            started = time.monotonic()
            await asyncio.sleep(1.0)
            lag = time.monotonic() - started - 1.0
            if lag > 1.5 and time.monotonic() - last_warning > 60:
                last_warning = time.monotonic()
                log.warning("Event loop was starved for %.1fs - the host CPU is too slow right now; commands may time out.", lag)

    async def _recover(self) -> None:
        try:
            count = await self.players.recover_all()
            if count:
                log.info("Recovered %d voice session(s) after restart.", count)
        except Exception:  # noqa: BLE001
            log.exception("Queue recovery failed")

    async def on_guild_join(self, guild: discord.Guild) -> None:
        if guild.id in self.store.blacklist:
            log.info("Leaving blacklisted guild %s", guild.id)
            await guild.leave()

    async def on_guild_remove(self, guild: discord.Guild) -> None:
        await self.players.destroy_guild(guild.id)
        try:
            await self.store.forget_guild(guild.id)
        except Exception:  # noqa: BLE001
            log.exception("Couldn't clear data for guild %s", guild.id)

    async def on_voice_state_update(self, member: discord.Member, before: discord.VoiceState, after: discord.VoiceState) -> None:
        if self.user and member.id == self.user.id and before.channel and after.channel is None:
            player = self.players.get(member.guild.id) if self.players is not None else None
            if player and not player.closing:
                await player.destroy("I was disconnected from the voice channel.")

    # ------------------------------------------------------------------ checks & errors
    async def _blacklist_check(self, ctx: commands.Context) -> bool:
        blocked = self.store.blacklist
        if ctx.author.id in blocked or (ctx.guild and ctx.guild.id in blocked):
            raise UserCheckFailure("You or this server can't use this bot.")
        return True

    @staticmethod
    def _error_text(error: BaseException) -> tuple[str | None, bool]:
        """Return ``(message, unexpected)``. ``message`` is None when the error should be ignored."""
        if isinstance(error, (UserFacingError, UserCheckFailure)):
            return str(error), False
        if _interaction_expired(error):
            return ("I was too slow to answer Discord in time (the host is busy or just woke up). "
                    "Please run the command again."), False
        if isinstance(error, (commands.CommandNotFound, commands.DisabledCommand)):
            return None, False
        if isinstance(error, (commands.CommandOnCooldown, app_commands.CommandOnCooldown)):
            return f"Slow down — try again in {error.retry_after:.0f}s.", False
        if isinstance(error, commands.MissingRequiredArgument):
            return f"Missing argument: `{error.param.name}`. See `/help`.", False
        if isinstance(error, commands.UserInputError):
            return truncate_error(str(error)) or "Invalid input. See `/help`.", False
        if isinstance(error, (commands.MissingPermissions, app_commands.MissingPermissions)):
            return "You need **Manage Server** (or the required permission) to do that.", False
        if isinstance(error, (commands.BotMissingPermissions, app_commands.BotMissingPermissions)):
            return "I'm missing permissions for that: " + ", ".join(error.missing_permissions), False
        if isinstance(error, commands.NoPrivateMessage):
            return "This command only works inside a server.", False
        if isinstance(error, commands.NotOwner):
            return "Only the bot owner can use this.", False
        if isinstance(error, (commands.CheckFailure, app_commands.CheckFailure)):
            return "You can't use that command here.", False
        return "Something went wrong. The error was logged — please try again.", True

    async def _report(self, ctx_or_interaction: Any, error: BaseException, where: str) -> None:
        error = _unwrap(error)
        message, unexpected = self._error_text(error)
        if unexpected:
            log.error("Unhandled error in %s", where, exc_info=error)
        if message is None:
            return
        interaction = getattr(ctx_or_interaction, "interaction", None) or (
            ctx_or_interaction if isinstance(ctx_or_interaction, discord.Interaction) else None
        )
        if interaction is not None:  # command errors may surface through both handlers: reply only once
            if interaction.id in self._reported:
                return
            self._reported.add(interaction.id)
            if len(self._reported) > 500:
                self._reported = set(list(self._reported)[-100:])
        embed = theme.error(message)
        if _interaction_expired(error):
            log.warning("Interaction expired before the bot could answer (%s): the host is too slow/busy right now.", where)
            channel = getattr(ctx_or_interaction, "channel", None)
            if channel is not None:
                try:
                    await channel.send(embed=embed)
                except discord.HTTPException:
                    pass
            return
        try:
            if isinstance(ctx_or_interaction, discord.Interaction):
                if ctx_or_interaction.response.is_done():
                    await ctx_or_interaction.followup.send(embed=embed, ephemeral=True)
                else:
                    await ctx_or_interaction.response.send_message(embed=embed, ephemeral=True)
            else:
                await ctx_or_interaction.send(embed=embed, ephemeral=True)
        except discord.HTTPException:
            log.debug("Couldn't deliver error message", exc_info=True)

    async def on_command_error(self, ctx: commands.Context, error: commands.CommandError) -> None:
        await self._report(ctx, error, f"command {getattr(ctx.command, 'qualified_name', '?')}")

    async def on_tree_error(self, interaction: discord.Interaction, error: app_commands.AppCommandError) -> None:
        await self._report(interaction, error, f"app command {getattr(interaction.command, 'qualified_name', '?')}")

    # ------------------------------------------------------------------ shutdown
    async def close(self) -> None:
        if self._closing:
            return
        self._closing = True
        log.info("Shutting down gracefully…")
        if self.players is not None:
            try:
                await asyncio.wait_for(self.players.shutdown(), timeout=20)
            except Exception:  # noqa: BLE001
                log.exception("Error while saving voice sessions")
        current = asyncio.current_task()
        for task in list(self._tasks):
            if task is not current:  # close() itself may be running inside a spawned task
                task.cancel()
        if self._web_runner is not None:
            await self._web_runner.cleanup()
        if self.sources is not None:
            self.sources.close()
        if self.session is not None:
            await self.session.close()
        if self.db is not None:
            await self.db.close()
        await super().close()


def truncate_error(text: str, limit: int = 180) -> str:
    text = " ".join(text.split())
    return text if len(text) <= limit else text[: limit - 1] + "…"


def setup_logging(cfg: Config) -> None:
    logging.basicConfig(
        level=getattr(logging, cfg.log_level, logging.INFO),
        format="%(asctime)s %(levelname)-7s %(name)s: %(message)s",
        stream=sys.stdout,
    )
    redactor = RedactFilter(cfg.secrets())
    for handler in logging.getLogger().handlers:
        handler.addFilter(redactor)
    logging.getLogger("discord.gateway").setLevel(logging.WARNING)
    logging.getLogger("aiohttp.access").setLevel(logging.WARNING)


async def main() -> None:
    cfg = load_config()
    setup_logging(cfg)
    bot = UnlogicalBot(cfg)

    loop = asyncio.get_running_loop()
    for sig in (signal.SIGINT, signal.SIGTERM):
        try:
            loop.add_signal_handler(sig, lambda: bot.spawn(bot.close(), name="signal-shutdown"))
        except NotImplementedError:  # Windows
            pass

    try:
        async with bot:
            await bot.start(cfg.token)
    except discord.LoginFailure:
        log.critical("Discord rejected the bot token. Check DISCORD_TOKEN.")
        raise SystemExit(1) from None
    except discord.PrivilegedIntentsRequired:
        log.critical(
            "Message Content intent is enabled in config but not in the Developer Portal. "
            "Either enable it there or set ENABLE_PREFIX_COMMANDS=false."
        )
        raise SystemExit(1) from None


if __name__ == "__main__":
    try:
        asyncio.run(main())
    except KeyboardInterrupt:
        pass
