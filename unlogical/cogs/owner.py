"""Owner-only commands. Access is enforced at runtime by ``cog_check`` (OWNER_IDS or the application owner)."""
from __future__ import annotations

import logging

import discord
from discord import app_commands
from discord.ext import commands

from .. import theme
from ..helpers import send
from ..utils import UserFacingError, md_escape, truncate
from ..views import ConfirmView

log = logging.getLogger("unlogical.owner")


def _snowflake(raw: str) -> int:
    raw = (raw or "").strip()
    if not raw.isdigit() or not 15 <= len(raw) <= 20:
        raise UserFacingError("That doesn't look like a valid Discord ID.")
    return int(raw)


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
        raise UserFacingError("Use a subcommand: servers, sync, blacklist, unblacklist, leave, shutdown.")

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
