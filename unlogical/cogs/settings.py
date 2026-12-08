"""Server configuration and DJ controls."""
from __future__ import annotations

import discord
from discord import app_commands
from discord.ext import commands

from .. import theme
from ..helpers import control_player, send
from ..permissions import is_dj
from ..utils import UserFacingError, md_escape, valid_prefix
from ..views import ConfirmView


def _onoff(value: object) -> str:
    return "On" if value else "Off"


class Settings(commands.Cog, name="Settings"):
    def __init__(self, bot) -> None:
        self.bot = bot

    async def cog_check(self, ctx: commands.Context) -> bool:
        if ctx.guild is None:
            raise commands.NoPrivateMessage()
        return True

    async def _settings_embed(self, guild: discord.Guild, title: str) -> discord.Embed:
        s = await self.bot.store.get_settings(guild.id)
        role = f"<@&{s['dj_role_id']}>" if s["dj_role_id"] else "Not set"
        channel = f"<#{s['music_channel_id']}>" if s["music_channel_id"] else "Any channel"
        embed = theme.embed(title, color=theme.C_ACCENT)
        embed.add_field(name="DJ role", value=role, inline=True)
        embed.add_field(name="DJ-only mode", value=_onoff(s["dj_only"]), inline=True)
        embed.add_field(name="Vote-skip", value=_onoff(s["vote_skip"]), inline=True)
        embed.add_field(name="Default volume", value=f"{s['default_volume']}%", inline=True)
        embed.add_field(name="Now Playing announcements", value=_onoff(s["announce"]), inline=True)
        embed.add_field(name="Music channel", value=channel, inline=True)
        prefix = s["prefix"] or self.bot.cfg.prefix
        state = "" if self.bot.cfg.enable_prefix_commands else " (text commands are OFF on this host; slash commands work)"
        embed.add_field(name="Text prefix", value=f"`{prefix}`{state}", inline=True)
        embed.add_field(name="Loop / Autoplay", value=f"{s['repeat_mode']} / {_onoff(s['autoplay'])}", inline=True)
        return embed

    # ------------------------------------------------------------------ /settings
    @commands.hybrid_group(name="settings", aliases=["config"], fallback="show", description="Server music settings")
    async def settings(self, ctx: commands.Context) -> None:
        await send(ctx, embed=await self._settings_embed(ctx.guild, "◈ SERVER CONFIGURATION"))  # type: ignore[arg-type]

    @settings.command(name="musicchannel", description="Limit music commands to one text channel (leave empty to allow all)")
    @app_commands.describe(channel="Text channel, or leave empty to remove the limit")
    @commands.has_guild_permissions(manage_guild=True)
    async def settings_musicchannel(self, ctx: commands.Context, channel: discord.TextChannel | None = None) -> None:
        await self.bot.store.update_settings(ctx.guild.id, music_channel_id=channel.id if channel else None)  # type: ignore[union-attr]
        text = f"Music commands are now limited to {channel.mention}." if channel else "Music commands work in every channel."
        await send(ctx, embed=theme.ok(text))

    @settings.command(name="prefix", description="Set this server's text-command prefix (leave empty to reset)")
    @app_commands.describe(new_prefix="1-5 characters, e.g. ! or . or m!  — leave empty to go back to the default")
    @commands.has_guild_permissions(manage_guild=True)
    async def settings_prefix(self, ctx: commands.Context, new_prefix: str | None = None) -> None:
        if new_prefix is None or not new_prefix.strip():
            await self.bot.store.update_settings(ctx.guild.id, prefix=None)  # type: ignore[union-attr]
            await send(ctx, embed=theme.ok(f"Prefix reset to the default: `{self.bot.cfg.prefix}`"))
            return
        try:
            cleaned = valid_prefix(new_prefix)
        except ValueError as exc:
            raise UserFacingError(str(exc)) from None
        await self.bot.store.update_settings(ctx.guild.id, prefix=cleaned)  # type: ignore[union-attr]
        note = "" if self.bot.cfg.enable_prefix_commands else (
            "\n⚠️ Text commands are switched OFF on this host (`ENABLE_PREFIX_COMMANDS=false`): slash commands still work."
        )
        await send(ctx, embed=theme.ok(f"Prefix set to `{cleaned}` — e.g. `{cleaned}play kesariya`.{note}"))

    @settings.command(name="announce", description="Post a Now Playing panel whenever a new track starts")
    @app_commands.describe(enabled="On or off")
    @commands.has_guild_permissions(manage_guild=True)
    async def settings_announce(self, ctx: commands.Context, enabled: bool) -> None:
        await self.bot.store.update_settings(ctx.guild.id, announce=int(enabled))  # type: ignore[union-attr]
        await send(ctx, embed=theme.ok(f"Now Playing announcements: **{_onoff(enabled)}**."))

    @settings.command(name="defaultvolume", description="Volume used when a new session starts (1-200%)")
    @app_commands.describe(level="Percentage")
    @commands.has_guild_permissions(manage_guild=True)
    async def settings_defaultvolume(self, ctx: commands.Context, level: commands.Range[int, 1, 200]) -> None:
        await self.bot.store.update_settings(ctx.guild.id, default_volume=int(level))  # type: ignore[union-attr]
        await send(ctx, embed=theme.ok(f"Default volume set to **{level}%**."))

    @settings.command(name="reset", description="Reset all server settings to defaults")
    @commands.has_guild_permissions(manage_guild=True)
    async def settings_reset(self, ctx: commands.Context) -> None:
        view = ConfirmView(ctx.author.id)
        view.message = await send(ctx, embed=theme.warn("Reset **all** music settings for this server?"), view=view)
        await view.wait()
        if view.value:
            await self.bot.store.reset_settings(ctx.guild.id)  # type: ignore[union-attr]
            player = self.bot.players.get(ctx.guild.id)  # type: ignore[union-attr]
            if player:
                await player.load_settings()
            await view.message.edit(embed=theme.ok("Settings reset to defaults."), view=None)
        elif view.value is False:
            await view.message.edit(embed=theme.embed("◈ CANCELLED", "Nothing was changed.", theme.C_ACCENT), view=None)

    # ------------------------------------------------------------------ /dj
    @commands.hybrid_group(name="dj", fallback="status", description="DJ role and permissions")
    async def dj(self, ctx: commands.Context) -> None:
        embed = await self._settings_embed(ctx.guild, "◈ DJ CONTROLS")  # type: ignore[arg-type]
        embed.description = (
            "**DJ-only OFF:** everyone in the voice channel can control playback.\n"
            "**DJ-only ON:** only DJs (DJ role, Manage Server, Administrator) — or someone alone with the bot — can use "
            "pause/stop/volume/effects/seek/queue controls.\n"
            "**Vote-skip ON:** other members can vote to skip (majority of listeners)."
        )
        await send(ctx, embed=embed)

    @dj.command(name="role", description="Set (or clear) the DJ role")
    @app_commands.describe(role="DJ role, or leave empty to clear")
    @commands.has_guild_permissions(manage_guild=True)
    async def dj_role(self, ctx: commands.Context, role: discord.Role | None = None) -> None:
        await self.bot.store.update_settings(ctx.guild.id, dj_role_id=role.id if role else None)  # type: ignore[union-attr]
        text = f"DJ role set to {role.mention}." if role else "DJ role cleared."
        await send(ctx, embed=theme.ok(text))

    @dj.command(name="only", description="Restrict playback controls to DJs")
    @app_commands.describe(enabled="On or off")
    @commands.has_guild_permissions(manage_guild=True)
    async def dj_only(self, ctx: commands.Context, enabled: bool) -> None:
        await self.bot.store.update_settings(ctx.guild.id, dj_only=int(enabled))  # type: ignore[union-attr]
        await send(ctx, embed=theme.ok(f"DJ-only mode: **{_onoff(enabled)}**."))

    @dj.command(name="voteskip", description="Let listeners vote to skip")
    @app_commands.describe(enabled="On or off")
    @commands.has_guild_permissions(manage_guild=True)
    async def dj_voteskip(self, ctx: commands.Context, enabled: bool) -> None:
        await self.bot.store.update_settings(ctx.guild.id, vote_skip=int(enabled))  # type: ignore[union-attr]
        await send(ctx, embed=theme.ok(f"Vote-skip: **{_onoff(enabled)}**."))

    @dj.command(name="forceskip", description="DJ: skip immediately, ignoring votes")
    async def dj_forceskip(self, ctx: commands.Context) -> None:
        await ctx.defer()
        player, _ = await control_player(ctx, dj=True)
        settings = await self.bot.store.get_settings(ctx.guild.id)  # type: ignore[union-attr]
        if settings["vote_skip"] or settings["dj_only"]:
            if not is_dj(ctx.author, settings):
                raise UserFacingError("Only DJs can force-skip.")
        skipped = await player.skip()
        await send(ctx, embed=theme.ok(f"Force-skipped **{md_escape(skipped.title)}**."))


async def setup(bot) -> None:
    await bot.add_cog(Settings(bot))
