"""Core music commands."""
from __future__ import annotations

import logging
from dataclasses import dataclass, field
from typing import Literal
from urllib.parse import urlparse

import discord
from discord import app_commands
from discord.ext import commands

from .. import theme
from ..helpers import (
    UserCheckFailure, clean_query, control_player, ensure_player, requester_fields, send,
)
from ..models import Track
from ..utils import UserFacingError, fmt_time, is_http_url, md_escape, parse_time
from ..views import QueueView, SearchSelectView, search_embed

log = logging.getLogger("unlogical.music")


@dataclass
class Resolved:
    """Outcome of resolving a /play request. ``tracks`` always holds the candidate(s) (never None)."""

    kind: str  # "play" -> queue ``tracks`` directly, "choose" -> let the user pick one of ``tracks``
    tracks: list[Track] = field(default_factory=list)
    note: str = ""
    playlist_title: str | None = None
    ai_used: bool = False


class Music(commands.Cog, name="Music"):
    def __init__(self, bot) -> None:
        self.bot = bot

    async def cog_check(self, ctx: commands.Context) -> bool:
        if ctx.guild is None:
            raise commands.NoPrivateMessage()
        settings = await self.bot.store.get_settings(ctx.guild.id)
        channel_id = settings.get("music_channel_id")
        perms = ctx.author.guild_permissions  # type: ignore[union-attr]
        if channel_id and ctx.channel.id != channel_id and not perms.manage_guild:
            raise UserCheckFailure(f"Music commands are limited to <#{channel_id}> on this server.")
        return True

    # ------------------------------------------------------------------ resolving
    async def _find(self, query: str, *, force_choose: bool):
        """Run the smart search. Unexpected failures become a friendly message, never a traceback."""
        try:
            return await self.bot.smart.find(query, force_choose=force_choose)
        except UserFacingError:
            raise  # includes SourceError (e.g. every music source is blocked)
        except Exception:  # noqa: BLE001
            log.exception("search failed for %r", query)
            raise UserFacingError("The search failed unexpectedly. Please try again in a moment.") from None

    async def _resolve(self, query: str, *, force_choose: bool) -> Resolved:
        sources = self.bot.sources
        if is_http_url(query):
            host = (urlparse(query).hostname or "").lower()
            if host.endswith("spotify.com"):
                title = await sources.spotify_title(query)
                if not title:
                    raise UserFacingError(
                        "Spotify doesn't provide playable audio, and I can only read single **track** links. "
                        "Send the song name instead (or a YouTube / SoundCloud link)."
                    )
                outcome = await self._find(title, force_choose=True)
                found = list(outcome.items or [])
                if outcome.kind == "none" or not found:
                    raise UserFacingError(f"Couldn't find “{md_escape(title)}” on the available music sources.")
                return Resolved(
                    kind="choose",
                    tracks=found,
                    note=f"Spotify can't be streamed. I searched for **{md_escape(title)}** instead — pick the right version:",
                    ai_used=outcome.ai_used,
                )
            if host.endswith(("music.apple.com", "itunes.apple.com")):
                raise UserFacingError(
                    "Apple Music links don't provide playable audio. Send the song name or a YouTube / SoundCloud link."
                )
            tracks, title = await sources.from_url(query)
            tracks = list(tracks or [])
            if not tracks:
                raise UserFacingError("I couldn't read anything playable from that link.")
            return Resolved(kind="play", tracks=tracks, playlist_title=title)

        outcome = await self._find(query, force_choose=force_choose)
        found = list(outcome.items or [])
        if outcome.kind == "none" or not found:
            raise UserFacingError(
                "I couldn't find anything for that. Try adding the artist (e.g. `Kesariya Arijit Singh`) "
                "or paste a link."
            )
        note = ""
        if outcome.kind == "choose":
            parsed = outcome.parsed
            hint = f" I understood: *{parsed.summary}*." if parsed and parsed.summary and parsed.structured else ""
            note = "Not 100% sure which song you want — pick one:" + hint
        return Resolved(kind=outcome.kind, tracks=found, note=note, ai_used=outcome.ai_used)

    def _source_hint(self, tracks: list[Track]) -> str:
        """Tell the user when SoundCloud is being used because YouTube is paused (bot-check)."""
        sources = self.bot.sources
        if tracks and tracks[0].source == "soundcloud" and getattr(sources, "mode", "youtube") == "youtube":
            if not sources.youtube_available():
                return "\n*YouTube is temporarily unavailable from this server, so this comes from SoundCloud.*"
        return ""

    async def _queue(self, ctx: commands.Context, tracks: list[Track], *, front: bool, title: str | None = None) -> str:
        if not tracks:
            raise UserFacingError("Nothing playable was found.")
        player = await ensure_player(ctx, connect=True)
        fields = requester_fields(ctx.author)
        queued = [t.clone(**fields) for t in tracks]
        # keep the freshly resolved stream (if any) so single links start instantly
        for original, copy in zip(tracks, queued):
            copy.stream_url, copy.http_headers, copy.resolved_at = original.stream_url, original.http_headers, original.resolved_at
        position, added = await player.enqueue(queued, front=front)
        if len(queued) > 1:
            label = f"**{md_escape(title)}**" if title else "the playlist"
            skipped = f" ({len(queued) - added} skipped: queue limit reached)" if added < len(queued) else ""
            return f"Added **{added}** tracks from {label}.{skipped}"
        name = f"**{md_escape(queued[0].title)}**"
        text = f"Now starting {name}." if position == 0 else f"Queued {name} at position **#{position}**."
        return text + self._source_hint(queued)

    async def _play_flow(self, ctx: commands.Context, query: str, *, front: bool = False, force_choose: bool = False) -> None:
        query = clean_query(query)
        await ensure_player(ctx, connect=True)  # fail fast (voice / permissions) before searching
        resolved = await self._resolve(query, force_choose=force_choose)
        if not resolved.tracks:
            raise UserFacingError("Nothing playable was found for that.")

        if resolved.kind == "choose":
            choices = resolved.tracks[:10]

            async def on_pick(track: Track) -> str:
                return await self._queue(ctx, [track], front=front)

            view = SearchSelectView(ctx.author.id, choices, on_pick)
            embed = search_embed(choices, resolved.note)
            if resolved.ai_used:
                embed.set_footer(text=f"{theme.FOOTER} • AI-assisted search")
            view.message = await send(ctx, embed=embed, view=view)
            return

        text = await self._queue(ctx, resolved.tracks, front=front, title=resolved.playlist_title)
        await send(ctx, embed=theme.ok(text, "◈ QUEUED"))

    # ------------------------------------------------------------------ play family
    @commands.hybrid_command(name="play", aliases=["p"], description="Play a song: name, artist, mood, Hinglish or a link")
    @app_commands.describe(query="e.g. Kesariya • Arijit ka sad song • purana Salman Khan romantic song • a YouTube/SoundCloud link")
    @commands.cooldown(1, 3, commands.BucketType.user)
    async def play(self, ctx: commands.Context, *, query: str) -> None:
        await ctx.defer()
        await self._play_flow(ctx, query)

    @commands.hybrid_command(name="playnext", aliases=["pn"], description="Add a song to the front of the queue")
    @app_commands.describe(query="Song name or link")
    @commands.cooldown(1, 3, commands.BucketType.user)
    async def playnext(self, ctx: commands.Context, *, query: str) -> None:
        await ctx.defer()
        await self._play_flow(ctx, query, front=True)

    @commands.hybrid_command(name="search", aliases=["find"], description="Search and choose from the top results")
    @app_commands.describe(query="What to search for")
    @commands.cooldown(1, 3, commands.BucketType.user)
    async def search(self, ctx: commands.Context, *, query: str) -> None:
        await ctx.defer()
        await self._play_flow(ctx, query, force_choose=True)

    # ------------------------------------------------------------------ voice
    @commands.hybrid_command(name="join", aliases=["connect"], description="Join your voice channel")
    async def join(self, ctx: commands.Context) -> None:
        player = await ensure_player(ctx, connect=True)
        await send(ctx, embed=theme.ok(f"Connected to {player.voice.channel.mention}."))  # type: ignore[union-attr]

    @commands.hybrid_command(name="leave", aliases=["disconnect", "dc"], description="Leave the voice channel and clear the session")
    async def leave(self, ctx: commands.Context) -> None:
        player, _ = await control_player(ctx)
        await player.destroy(f"Disconnected by {md_escape(ctx.author.display_name)}.")
        await send(ctx, embed=theme.ok("Left the voice channel."))

    # ------------------------------------------------------------------ transport
    @commands.hybrid_command(name="pause", description="Pause playback")
    async def pause(self, ctx: commands.Context) -> None:
        player, _ = await control_player(ctx)
        await player.pause()
        await send(ctx, embed=theme.ok("Paused."))

    @commands.hybrid_command(name="resume", aliases=["unpause"], description="Resume playback")
    async def resume(self, ctx: commands.Context) -> None:
        player, _ = await control_player(ctx)
        await player.resume()
        await send(ctx, embed=theme.ok("Resumed."))

    @commands.hybrid_command(name="skip", aliases=["s", "next"], description="Skip the current track (vote-skip aware)")
    async def skip(self, ctx: commands.Context) -> None:
        await ctx.defer()
        player, settings = await control_player(ctx, dj=False)
        await send(ctx, embed=theme.ok(await player.request_skip(ctx.author, settings)))  # type: ignore[arg-type]

    @commands.hybrid_command(name="skipto", description="Skip ahead to a position in the queue")
    @app_commands.describe(position="Queue position to jump to")
    async def skipto(self, ctx: commands.Context, position: commands.Range[int, 1, 2000]) -> None:
        await ctx.defer()
        player, _ = await control_player(ctx)
        await player.skip(to=position)
        await send(ctx, embed=theme.ok(f"Jumped to queue position **#{position}**."))

    @commands.hybrid_command(name="previous", aliases=["prev", "back"], description="Go back to the previous track")
    async def previous(self, ctx: commands.Context) -> None:
        await ctx.defer()
        player, _ = await control_player(ctx)
        track = await player.previous()
        await send(ctx, embed=theme.ok(f"Playing **{md_escape(track.title)}**." if track else "Restarted the track."))

    @commands.hybrid_command(name="stop", description="Stop playback and clear the queue")
    async def stop(self, ctx: commands.Context) -> None:
        player, _ = await control_player(ctx)
        await player.stop()
        await send(ctx, embed=theme.ok("Stopped and cleared the queue."))

    @commands.hybrid_command(name="seek", description="Jump to a time in the current track (e.g. 1:30, 90, 2m10s)")
    @app_commands.describe(time="Target time: 90, 1:30 or 1m30s")
    async def seek(self, ctx: commands.Context, time: str) -> None:
        try:
            seconds = parse_time(time)
        except ValueError:
            raise UserFacingError("Use a time like `90`, `1:30` or `1m30s`.") from None
        await ctx.defer()
        player, _ = await control_player(ctx)
        target = await player.seek(seconds)
        await send(ctx, embed=theme.ok(f"Seeked to **{fmt_time(target)}**."))

    @commands.hybrid_command(name="forward", aliases=["ff"], description="Skip forward in the current track")
    @app_commands.describe(seconds="Seconds to skip forward (default 10)")
    async def forward(self, ctx: commands.Context, seconds: commands.Range[int, 1, 600] = 10) -> None:
        await ctx.defer()
        player, _ = await control_player(ctx)
        target = await player.seek(player.position() + seconds)
        await send(ctx, embed=theme.ok(f"Now at **{fmt_time(target)}**."))

    @commands.hybrid_command(name="rewind", aliases=["rw"], description="Go back in the current track")
    @app_commands.describe(seconds="Seconds to rewind (default 10)")
    async def rewind(self, ctx: commands.Context, seconds: commands.Range[int, 1, 600] = 10) -> None:
        await ctx.defer()
        player, _ = await control_player(ctx)
        target = await player.seek(player.position() - seconds)
        await send(ctx, embed=theme.ok(f"Now at **{fmt_time(target)}**."))

    @commands.hybrid_command(name="volume", aliases=["vol"], description="Set the volume (0-200%)")
    @app_commands.describe(level="Volume percentage, 0 to 200")
    async def volume(self, ctx: commands.Context, level: commands.Range[int, 0, 200]) -> None:
        player, _ = await control_player(ctx)
        await player.set_volume(level)
        warning = " Above 100% may distort." if level > 100 else ""
        await send(ctx, embed=theme.ok(f"Volume set to **{level}%**.{warning}"))

    @commands.hybrid_command(name="nowplaying", aliases=["np"], description="Show the Now Playing panel")
    async def nowplaying(self, ctx: commands.Context) -> None:
        await ctx.defer(ephemeral=True)
        player = self.bot.players.get(ctx.guild.id)  # type: ignore[union-attr]
        if player is None or player.current is None:
            raise UserFacingError("Nothing is playing right now.")
        player.text_channel_id = ctx.channel.id
        await player.update_np(new=True)
        await send(ctx, embed=theme.ok("Posted a fresh Now Playing panel in this channel."), ephemeral=True)

    # ------------------------------------------------------------------ queue
    @commands.hybrid_command(name="queue", aliases=["q"], description="Show the queue")
    @app_commands.describe(page="Page number")
    async def queue(self, ctx: commands.Context, page: commands.Range[int, 1, 500] = 1) -> None:
        player = self.bot.players.get(ctx.guild.id)  # type: ignore[union-attr]
        if player is None or (player.current is None and not player.queue):
            raise UserFacingError("The queue is empty. Add songs with `/play`.")
        view = QueueView(ctx.author.id, player, page)
        view.message = await send(ctx, embed=view.render(), view=view)

    @commands.hybrid_command(name="clear", aliases=["clearqueue"], description="Clear the queue (keeps the current track)")
    async def clear(self, ctx: commands.Context) -> None:
        player, _ = await control_player(ctx)
        count = player.clear()
        await send(ctx, embed=theme.ok(f"Removed **{count}** track(s) from the queue."))

    @commands.hybrid_command(name="remove", description="Remove a track from the queue")
    @app_commands.describe(position="Queue position to remove")
    async def remove(self, ctx: commands.Context, position: commands.Range[int, 1, 2000]) -> None:
        player, _ = await control_player(ctx)
        removed = player.remove(position)
        await send(ctx, embed=theme.ok(f"Removed **{md_escape(removed.title)}**."))

    @commands.hybrid_command(name="move", description="Move a queued track to another position")
    @app_commands.describe(source="Current position", destination="New position")
    async def move(self, ctx: commands.Context, source: commands.Range[int, 1, 2000], destination: commands.Range[int, 1, 2000]) -> None:
        player, _ = await control_player(ctx)
        track = player.move(source, destination)
        await send(ctx, embed=theme.ok(f"Moved **{md_escape(track.title)}** to **#{destination}**."))

    @commands.hybrid_command(name="shuffle", description="Shuffle the queue")
    async def shuffle(self, ctx: commands.Context) -> None:
        player, _ = await control_player(ctx)
        count = player.shuffle()
        if not count:
            raise UserFacingError("The queue is empty.")
        await send(ctx, embed=theme.ok(f"Shuffled **{count}** tracks."))

    @commands.hybrid_command(name="repeat", aliases=["loop"], description="Set loop mode: off, track or queue")
    @app_commands.describe(mode="off / track / queue")
    async def repeat(self, ctx: commands.Context, mode: Literal["off", "track", "queue"]) -> None:
        player, _ = await control_player(ctx)
        await player.set_repeat(mode)
        await send(ctx, embed=theme.ok(f"Loop mode: **{mode}**."))

    @commands.hybrid_command(name="autoplay", description="Toggle autoplay (queue similar songs when the queue ends)")
    @app_commands.describe(enabled="Turn autoplay on or off")
    async def autoplay(self, ctx: commands.Context, enabled: bool) -> None:
        player, _ = await control_player(ctx)
        await player.set_autoplay(enabled)
        note = " Autoplay is best-effort and depends on YouTube access." if enabled else ""
        await send(ctx, embed=theme.ok(f"Autoplay is now **{'on' if enabled else 'off'}**.{note}"))


async def setup(bot) -> None:
    await bot.add_cog(Music(bot))
