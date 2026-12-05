"""Helpers shared by the cogs (voice checks, DJ checks, replies)."""
from __future__ import annotations

from typing import TYPE_CHECKING, Any

import discord
from discord.ext import commands

from .permissions import can_control, humans_in_channel
from .utils import UserFacingError

if TYPE_CHECKING:  # pragma: no cover
    from .player import GuildPlayer


class UserCheckFailure(commands.CheckFailure):
    """A failed check whose message is meant for the user."""


def clean_query(query: str, max_len: int = 200) -> str:
    query = " ".join((query or "").split())
    if not query:
        raise UserFacingError("Tell me what to play — a song name, artist, mood or link.")
    if len(query) > max_len:
        raise UserFacingError(f"That's too long (max {max_len} characters).")
    return query


async def send(ctx: commands.Context, *, embed: discord.Embed | None = None, view: discord.ui.View | None = None,
               ephemeral: bool = False) -> Any:
    kwargs: dict[str, Any] = {"ephemeral": ephemeral}
    if embed is not None:
        kwargs["embed"] = embed
    if view is not None:
        kwargs["view"] = view
    return await ctx.send(**kwargs)


async def ensure_player(ctx: commands.Context, *, connect: bool) -> "GuildPlayer":
    """Return the guild's player, joining the author's voice channel when ``connect`` is set."""
    bot = ctx.bot
    guild = ctx.guild
    member = ctx.author
    if guild is None or not isinstance(member, discord.Member):
        raise commands.NoPrivateMessage()
    voice_state = member.voice
    if voice_state is None or voice_state.channel is None:
        raise UserFacingError("Join a voice channel first, then try again.")
    channel = voice_state.channel
    me = guild.me
    perms = channel.permissions_for(me)
    if not (perms.view_channel and perms.connect):
        raise UserFacingError(f"I can't connect to {channel.mention} — I need **Connect** permission there.")
    if not perms.speak and isinstance(channel, discord.VoiceChannel):
        raise UserFacingError(f"I can't speak in {channel.mention} — I need **Speak** permission there.")

    player = await bot.players.get_or_create(guild)
    vc = guild.voice_client
    if vc is not None and vc.channel != channel and vc.is_connected():
        busy = player.current is not None and humans_in_channel(vc.channel)
        if busy:
            raise UserFacingError(f"I'm already playing for others in {vc.channel.mention}. Join that channel instead.")
    elif (
        vc is None
        and channel.user_limit
        and len(channel.members) >= channel.user_limit
        and not perms.move_members
    ):
        raise UserFacingError(f"{channel.mention} is full.")
    if vc is None or not vc.is_connected() or vc.channel != channel:
        await player.connect(channel)
    player.text_channel_id = ctx.channel.id
    return player


async def control_player(ctx: commands.Context, *, dj: bool = True) -> tuple["GuildPlayer", dict[str, Any]]:
    """Return an existing player for a user who is in the bot's voice channel (and, if ``dj``, allowed to control)."""
    bot = ctx.bot
    guild = ctx.guild
    member = ctx.author
    if guild is None or not isinstance(member, discord.Member):
        raise commands.NoPrivateMessage()
    player = bot.players.get(guild.id)
    vc = player.voice if player else None
    if player is None or vc is None or not vc.is_connected():
        raise UserFacingError("I'm not in a voice channel here. Start with `/play`.")
    if not (member.voice and member.voice.channel == vc.channel):
        raise UserFacingError(f"Join {vc.channel.mention} to control the music.")
    settings = await bot.store.get_settings(guild.id)
    if dj and not can_control(member, settings, vc.channel):
        raise UserFacingError("DJ-only mode is on — ask a DJ or an admin to do that.")
    return player, settings


def requester_fields(member: discord.abc.User) -> dict[str, Any]:
    return {"requester_id": member.id, "requester_name": getattr(member, "display_name", member.name)[:60]}
