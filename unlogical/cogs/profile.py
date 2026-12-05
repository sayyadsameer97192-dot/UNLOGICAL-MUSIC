"""User profile, bot statistics and utility commands."""
from __future__ import annotations

import platform
import time

import discord
from discord import app_commands
from discord.ext import commands

from .. import theme
from ..helpers import send
from ..utils import md_escape, truncate

INVITE_PERMISSIONS = discord.Permissions(
    view_channel=True, send_messages=True, embed_links=True, read_message_history=True,
    connect=True, speak=True, use_external_emojis=True,
)


def _yt_dlp_version() -> str:
    try:
        from yt_dlp.version import __version__

        return __version__
    except Exception:  # noqa: BLE001
        return "not installed"


class Profile(commands.Cog, name="Profile"):
    def __init__(self, bot) -> None:
        self.bot = bot

    @commands.hybrid_command(name="profile", aliases=["me"], description="Your listening profile and statistics")
    @app_commands.describe(member="Whose profile to show (default: you)")
    async def profile(self, ctx: commands.Context, member: discord.Member | None = None) -> None:
        target = member or ctx.author
        stats = await self.bot.store.user_stats(target.id)
        embed = theme.embed(f"◈ PROFILE · {truncate(md_escape(target.display_name), 60)}", color=theme.C_ACCENT)
        embed.set_thumbnail(url=target.display_avatar.url)
        embed.add_field(name="Tracks played", value=str(stats["plays"]), inline=True)
        embed.add_field(name="Listening time", value=theme.human_duration(stats["seconds"]) if stats["seconds"] else "—", inline=True)
        embed.add_field(name="Favourites / Playlists", value=f"{stats['favorites']} / {stats['playlists']}", inline=True)
        top_artists = "\n".join(
            f"`{i}.` {md_escape(truncate(r['artist'], 40))} ×{r['n']}" for i, r in enumerate(stats["top_artists"], 1)
        )
        top_songs = "\n".join(
            f"`{i}.` {md_escape(truncate(r['title'], 40))} ×{r['n']}" for i, r in enumerate(stats["top_songs"], 1)
        )
        embed.add_field(name="Top artists", value=top_artists or "—", inline=True)
        embed.add_field(name="Top songs", value=top_songs or "—", inline=True)
        if ctx.guild:
            g = await self.bot.store.guild_stats(ctx.guild.id)
            embed.add_field(name="This server", value=f"{g['plays']} plays · {theme.human_duration(g['seconds'])}", inline=True)
        embed.set_footer(text=f"{theme.FOOTER} • stats count tracks listened to for 30s+")
        await send(ctx, embed=embed)

    @commands.hybrid_command(name="stats", aliases=["botinfo"], description="Bot statistics")
    async def stats(self, ctx: commands.Context) -> None:
        bot = self.bot
        uptime = int(time.time() - bot.started_at)
        latency = bot.latency
        embed = theme.embed("◈ SYSTEM STATUS", color=theme.C_PRIMARY)
        embed.add_field(name="Servers", value=str(len(bot.guilds)), inline=True)
        embed.add_field(name="Voice sessions", value=f"{len(bot.players)} ({bot.players.playing_count()} playing)", inline=True)
        embed.add_field(name="Gateway latency", value=f"{round(latency * 1000)} ms" if latency == latency else "—", inline=True)
        embed.add_field(name="Uptime", value=theme.human_duration(uptime), inline=True)
        embed.add_field(name="Database", value=bot.db.backend, inline=True)
        embed.add_field(name="AI search", value="enabled" if bot.cfg.ai_enabled else "off (local search)", inline=True)
        embed.add_field(
            name="Runtime",
            value=f"Python {platform.python_version()} · discord.py {discord.__version__} · yt-dlp {_yt_dlp_version()}",
            inline=False,
        )
        await send(ctx, embed=embed)

    @commands.hybrid_command(name="ping", description="Check the bot's latency")
    async def ping(self, ctx: commands.Context) -> None:
        latency = self.bot.latency
        text = f"Gateway latency: **{round(latency * 1000)} ms**" if latency == latency else "Not connected yet."
        await send(ctx, embed=theme.ok(text, "◈ PONG"), ephemeral=True)

    @commands.hybrid_command(name="invite", description="Get the bot's invite link")
    async def invite(self, ctx: commands.Context) -> None:
        url = discord.utils.oauth_url(
            self.bot.user.id, permissions=INVITE_PERMISSIONS, scopes=("bot", "applications.commands")  # type: ignore[union-attr]
        )
        await send(ctx, embed=theme.embed("◈ INVITE", f"[Add {theme.BRAND} to your server]({url})"), ephemeral=True)


async def setup(bot) -> None:
    await bot.add_cog(Profile(bot))
