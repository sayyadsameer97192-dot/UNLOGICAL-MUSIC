"""Owner-only commands. Access is enforced at runtime by ``cog_check`` (OWNER_IDS or the application owner)."""
from __future__ import annotations

import logging
import re
from typing import Literal

import discord
from discord import app_commands
from discord.ext import commands

from .. import theme
from ..helpers import send
from ..utils import UserFacingError, is_http_url, is_public_url, md_escape, truncate
from ..views import ConfirmView

log = logging.getLogger("unlogical.owner")


def _snowflake(raw: str) -> int:
    raw = (raw or "").strip()
    if not raw.isdigit() or not 15 <= len(raw) <= 20:
        raise UserFacingError("That doesn't look like a valid Discord ID.")
    return int(raw)


def _yt_hints(report: dict) -> list[str]:
    """Plain-language next steps derived from a Sources.diagnose() report."""
    hints: list[str] = []
    cookies = report["cookies"]
    if not report["ffmpeg"]:
        hints.append("FFmpeg is missing — deploy with the provided **Dockerfile** (Render: runtime *Docker*, not *Python*).")
    if not report["js_runtime"]:
        hints.append("No JavaScript runtime (deno) — YouTube extraction will fail. Use the provided Dockerfile.")
    if cookies.get("loaded") and (not cookies["auth_present"] or cookies["malformed"]):
        hints.append("The cookie file looks wrong (no login cookies or malformed lines). Re-export it as Netscape `cookies.txt` while logged in.")
    if report.get("result") == "FAILED":
        kind, raw = report.get("kind"), (report.get("raw") or "").lower()
        if kind == "blocked":
            if cookies.get("loaded"):
                hints.append(
                    "YouTube refuses even with cookies: they are probably **expired/rotated** (export from a private window and close it "
                    "right away) or this Render IP is flagged. Next: fresh cookies, then `YT_PROXY`, or host on a home/VM IP."
                )
            else:
                hints.append("YouTube blocks this server IP. Set `YT_COOKIES_B64` (fresh cookies of a throw-away account) or `YT_PROXY`.")
        elif "format" in raw and "not available" in raw:
            hints.append(
                "No downloadable format returned. Try `/owner ytcheck clients:tv,web_safari,mweb` (or another list), "
                "then put the working list in `YT_PLAYER_CLIENTS`."
            )
        elif kind == "unavailable":
            hints.append("That specific video is unavailable — test with the default video (leave `target` empty).")
        else:
            hints.append("Unknown failure: send the *Error detail* above to whoever is helping you (it contains no secrets).")
    elif report.get("result") == "OK":
        hints.append("YouTube extraction works. If songs still don't play, the problem is voice/FFmpeg — check the host logs around `/play`.")
    return hints


class Owner(commands.Cog, name="Owner"):
    def __init__(self, bot) -> None:
        self.bot = bot

    async def cog_check(self, ctx: commands.Context) -> bool:
        if not await self.bot.is_owner(ctx.author):
            raise commands.NotOwner("Only the bot owner can use this command.")
        return True

    @commands.hybrid_group(name="owner", description="Owner-only controls")
    @app_commands.default_permissions(administrator=True)
    async def owner(self, ctx: commands.Context) -> None:
        raise UserFacingError("Use a subcommand: servers, sync, ytcheck, noprefix, blacklist, unblacklist, leave, shutdown.")

    @owner.command(name="servers", description="List servers and active voice sessions")
    async def owner_servers(self, ctx: commands.Context) -> None:
        guilds = sorted(self.bot.guilds, key=lambda g: g.member_count or 0, reverse=True)[:20]
        lines = []
        for guild in guilds:
            player = self.bot.players.get(guild.id)
            state = ""
            if player and player.current:
                state = f" ▶ {md_escape(truncate(player.current.title, 30))}"
            elif player:
                state = " (connected)"
            lines.append(f"`{guild.id}` **{md_escape(truncate(guild.name, 30))}** · {guild.member_count or '?'} members{state}")
        embed = theme.embed(f"◈ SERVERS ({len(self.bot.guilds)})", "\n".join(lines) or "None")
        await send(ctx, embed=embed, ephemeral=True)

    @owner.command(name="sync", description="Re-sync slash commands with Discord")
    async def owner_sync(self, ctx: commands.Context) -> None:
        await ctx.defer(ephemeral=True)
        synced = await self.bot.tree.sync()
        await send(ctx, embed=theme.ok(f"Synced **{len(synced)}** global command(s). Discord may take a moment to show them."), ephemeral=True)

    @owner.command(name="blacklist", description="Block a user or server from using the bot")
    @app_commands.describe(target_id="User or server ID", kind="user or guild", reason="Optional note")
    async def owner_blacklist(self, ctx: commands.Context, target_id: str, kind: str = "user", reason: str | None = None) -> None:
        if kind not in ("user", "guild"):
            raise UserFacingError("kind must be `user` or `guild`.")
        target = _snowflake(target_id)
        if target in self.bot.owner_ids or target == ctx.author.id:
            raise UserFacingError("You can't blacklist an owner.")
        await self.bot.store.add_blacklist(target, kind, (reason or "")[:200] or None)
        if kind == "guild":
            guild = self.bot.get_guild(target)
            if guild:
                await self.bot.players.destroy_guild(guild.id, "This server has been blocked from using the bot.")
                await guild.leave()
        await send(ctx, embed=theme.ok(f"Blacklisted {kind} `{target}`."), ephemeral=True)

    @owner.command(name="unblacklist", description="Remove a user/server from the blacklist")
    @app_commands.describe(target_id="User or server ID")
    async def owner_unblacklist(self, ctx: commands.Context, target_id: str) -> None:
        removed = await self.bot.store.remove_blacklist(_snowflake(target_id))
        await send(ctx, embed=theme.ok("Removed from the blacklist." if removed else "That ID wasn't blacklisted."), ephemeral=True)

    @owner.command(name="leave", description="Make the bot leave a server")
    @app_commands.describe(guild_id="Server ID")
    async def owner_leave(self, ctx: commands.Context, guild_id: str) -> None:
        guild = self.bot.get_guild(_snowflake(guild_id))
        if guild is None:
            raise UserFacingError("I'm not in that server.")
        await self.bot.players.destroy_guild(guild.id, "The bot owner removed me from this server.")
        await guild.leave()
        await send(ctx, embed=theme.ok(f"Left **{md_escape(guild.name)}**."), ephemeral=True)

    @owner.command(name="ytcheck", description="Diagnose YouTube playback (shows no secrets)")
    @app_commands.describe(
        target="Video URL to test (default: a short public test video)",
        clients="Optional yt-dlp player clients, e.g. tv,web_safari,mweb",
    )
    async def owner_ytcheck(self, ctx: commands.Context, target: str | None = None, clients: str | None = None) -> None:
        await ctx.defer(ephemeral=True)
        url = (target or "https://www.youtube.com/watch?v=jNQXAC9IVRw").strip()
        if not is_http_url(url) or not await is_public_url(url):
            raise UserFacingError("Give a public http(s) video URL (or leave it empty).")
        client_list = None
        if clients:
            client_list = [c.strip() for c in clients.split(",") if re.fullmatch(r"[a-z0-9_]{2,30}", c.strip())][:6]
            if not client_list:
                raise UserFacingError("`clients` must look like `tv,web_safari,mweb`.")

        report = await self.bot.sources.diagnose(url, client_list)
        cookies = report["cookies"]
        if cookies.get("loaded"):
            cookie_text = (
                f"{cookies['cookies']} cookies · {cookies['expired']} expired · {cookies['malformed']} malformed\n"
                f"login cookies: {', '.join(cookies['auth_present']) or 'NONE'}"
            )
        else:
            cookie_text = "none loaded (`YT_COOKIES_B64` empty or not decodable)"
        ok = report.get("result") == "OK"
        embed = theme.embed("◈ YOUTUBE CHECK", color=theme.C_OK if ok else theme.C_ERR)
        embed.add_field(
            name="Runtime",
            value=(
                f"yt-dlp `{report['yt_dlp']}` · JS runtime: {', '.join(report['js_runtime']) or '**none**'}\n"
                f"curl_cffi: {'yes' if report['curl_cffi'] else 'no'} · FFmpeg: {'yes' if report['ffmpeg'] else '**missing**'} · "
                f"proxy: {'yes' if report['proxy'] else 'no'}\nclients: {', '.join(report['clients'])}\n"
                f"mode: {report.get('mode', 'youtube')} · YouTube paused: {report.get('youtube_paused_s', 0)}s · "
                f"bot RAM: {report.get('rss_mb') or '?'} MB"
            ),
            inline=False,
        )
        embed.add_field(name="Cookies", value=cookie_text, inline=False)
        if ok:
            embed.add_field(
                name="Test",
                value=(
                    f"✅ OK in {report['seconds']}s — {md_escape(report['title'])}\n{report['format']}\n"
                    f"stream host: {report['stream_host']} (public: {report['stream_host_ok']})"
                ),
                inline=False,
            )
        else:
            detail = truncate(str(report.get("raw", "")).replace("`", "'"), 700)
            embed.add_field(name="Test", value=f"❌ FAILED ({report.get('kind')}) after {report['seconds']}s", inline=False)
            embed.add_field(name="Error detail", value=f"```{detail}```", inline=False)
        hints = _yt_hints(report)
        if hints:
            embed.add_field(name="What to do", value=truncate("\n".join(f"• {h}" for h in hints), 1000), inline=False)
        await send(ctx, embed=embed, ephemeral=True)

    @owner.command(name="noprefix", description="Let someone use commands without any prefix (owners already can)")
    @app_commands.describe(action="add / remove / list", user_id="User ID (needed for add and remove)")
    async def owner_noprefix(self, ctx: commands.Context, action: Literal["add", "remove", "list"], user_id: str | None = None) -> None:
        store = self.bot.store
        if action == "list":
            owners = ", ".join(f"<@{i}>" for i in sorted(self.bot.owner_ids)) or "the application owner"
            extra = ", ".join(f"<@{i}>" for i in sorted(store.noprefix)) or "—"
            state = "ON" if self.bot.cfg.owners_no_prefix else "OFF (OWNERS_NO_PREFIX=false)"
            text = f"**Owners (automatic, {state}):** {owners}\n**Added by /owner noprefix:** {extra}"
            if not self.bot.cfg.enable_prefix_commands:
                text += "\n\n⚠️ Text commands are OFF on this host (`ENABLE_PREFIX_COMMANDS=false`), so no-prefix does nothing yet."
            await send(ctx, embed=theme.embed("◈ NO-PREFIX ACCESS", text), ephemeral=True)
            return
        if not user_id:
            raise UserFacingError("Give the user's Discord ID.")
        target = _snowflake(user_id)
        if action == "add":
            changed = await store.add_noprefix(target)
            text = f"<@{target}> can now use commands without a prefix." if changed else "They already have no-prefix access."
        else:
            changed = await store.remove_noprefix(target)
            text = "Removed." if changed else "They weren't on the list."
        await send(ctx, embed=theme.ok(text), ephemeral=True)

    @owner.command(name="shutdown", description="Save all queues and shut the bot down")
    async def owner_shutdown(self, ctx: commands.Context) -> None:
        view = ConfirmView(ctx.author.id)
        view.message = await send(ctx, embed=theme.warn("Shut the bot down? Queues are saved and restored on the next start."), view=view, ephemeral=True)
        await view.wait()
        if view.value:
            await view.message.edit(embed=theme.ok("Shutting down…"), view=None)
            log.warning("Shutdown requested by owner %s", ctx.author.id)
            self.bot.spawn(self.bot.close(), name="owner-shutdown")
        elif view.value is False:
            await view.message.edit(embed=theme.embed("◈ CANCELLED", "Still online.", theme.C_ACCENT), view=None)


async def setup(bot) -> None:
    await bot.add_cog(Owner(bot))
