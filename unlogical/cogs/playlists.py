"""Playlists, favourites and listening history."""
from __future__ import annotations

import random
from typing import Any, Literal

import discord
from discord import app_commands
from discord.ext import commands

from .. import theme
from ..helpers import clean_query, ensure_player, requester_fields, send
from ..models import Track
from ..utils import UserFacingError, fmt_time, is_http_url, md_escape, truncate, valid_name
from ..views import ConfirmView, SearchSelectView, search_embed


def _lines(tracks: list[Track], limit: int = 20) -> str:
    rows = [f"`{i:>2}.` {theme.track_link(t, 55)} `{fmt_time(t.duration)}`" for i, t in enumerate(tracks[:limit], start=1)]
    if len(tracks) > limit:
        rows.append(f"…and **{len(tracks) - limit}** more")
    return "\n".join(rows) or "*Empty*"


class Playlists(commands.Cog, name="Playlists"):
    def __init__(self, bot) -> None:
        self.bot = bot

    async def cog_check(self, ctx: commands.Context) -> bool:
        return True

    # ------------------------------------------------------------------ helpers
    @staticmethod
    def _name(raw: str) -> str:
        try:
            return valid_name(raw)
        except ValueError as exc:
            raise UserFacingError(str(exc)) from None

    async def _playlist(self, ctx: commands.Context, name: str) -> dict[str, Any]:
        store = self.bot.store
        row = await store.get_playlist(ctx.author.id, name.strip())
        if row is None:
            existing = await store.list_playlists(ctx.author.id)
            hint = ("Your playlists: " + ", ".join(f"`{md_escape(p['name'])}`" for p in existing[:15])) if existing else "You have no playlists yet — create one with `/playlist create`."
            raise UserFacingError(f"No playlist named **{md_escape(truncate(name, 40))}**. {hint}")
        return row

    async def _add_to_playlist(self, ctx: commands.Context, playlist: dict[str, Any], tracks: list[Track]) -> str:
        try:
            added = await self.bot.store.add_playlist_tracks(playlist["id"], tracks)
        except Exception:  # noqa: BLE001
            raise UserFacingError("Couldn't save to the playlist right now.") from None
        if not added:
            raise UserFacingError("That playlist is full (200 tracks max).")
        suffix = f" ({len(tracks) - added} skipped: playlist full)" if added < len(tracks) else ""
        return f"Added **{added}** track(s) to **{md_escape(playlist['name'])}**.{suffix}"

    # ------------------------------------------------------------------ /playlist
    @commands.hybrid_group(name="playlist", aliases=["pl"], fallback="list", description="Manage your personal playlists")
    async def playlist(self, ctx: commands.Context) -> None:
        rows = await self.bot.store.list_playlists(ctx.author.id)
        if not rows:
            raise UserFacingError("You have no playlists yet. Create one with `/playlist create <name>`.")
        body = "\n".join(f"• **{md_escape(r['name'])}** — {r['tracks']} track(s)" for r in rows)
        await send(ctx, embed=theme.embed("◈ YOUR PLAYLISTS", body), ephemeral=True)

    @playlist.command(name="create", description="Create an empty playlist")
    @app_commands.describe(name="Playlist name (max 32 characters)")
    async def playlist_create(self, ctx: commands.Context, *, name: str) -> None:
        name = self._name(name)
        try:
            await self.bot.store.create_playlist(ctx.author.id, name)
        except ValueError as exc:
            raise UserFacingError(str(exc)) from None
        await send(ctx, embed=theme.ok(f"Created playlist **{md_escape(name)}**."), ephemeral=True)

    @playlist.command(name="delete", description="Delete one of your playlists")
    @app_commands.describe(name="Playlist name")
    async def playlist_delete(self, ctx: commands.Context, *, name: str) -> None:
        row = await self._playlist(ctx, name)
        view = ConfirmView(ctx.author.id)
        view.message = await send(ctx, embed=theme.warn(f"Delete **{md_escape(row['name'])}** permanently?"), view=view, ephemeral=True)
        await view.wait()
        if view.value:
            await self.bot.store.delete_playlist(row["id"])
            await view.message.edit(embed=theme.ok(f"Deleted **{md_escape(row['name'])}**."), view=None)
        elif view.value is False:
            await view.message.edit(embed=theme.embed("◈ CANCELLED", "Nothing was deleted.", theme.C_ACCENT), view=None)

    @playlist.command(name="rename", description="Rename a playlist")
    @app_commands.describe(name="Current name", new_name="New name")
    async def playlist_rename(self, ctx: commands.Context, name: str, *, new_name: str) -> None:
        row = await self._playlist(ctx, name)
        new_name = self._name(new_name)
        try:
            await self.bot.store.rename_playlist(ctx.author.id, row["id"], new_name)
        except ValueError as exc:
            raise UserFacingError(str(exc)) from None
        await send(ctx, embed=theme.ok(f"Renamed to **{md_escape(new_name)}**."), ephemeral=True)

    @playlist.command(name="view", description="Show the tracks in a playlist")
    @app_commands.describe(name="Playlist name")
    async def playlist_view(self, ctx: commands.Context, *, name: str) -> None:
        row = await self._playlist(ctx, name)
        tracks = await self.bot.store.playlist_tracks(row["id"])
        await send(ctx, embed=theme.embed(f"◈ {truncate(row['name'], 60)}", _lines(tracks)), ephemeral=True)

    @playlist.command(name="add", description="Add the current song (or a searched song / link) to a playlist")
    @app_commands.describe(name="Playlist name", query="Song or link — leave empty to add the track that's playing")
    async def playlist_add(self, ctx: commands.Context, name: str, *, query: str | None = None) -> None:
        await ctx.defer(ephemeral=True)
        row = await self._playlist(ctx, name)
        if not query:
            player = self.bot.players.get(ctx.guild.id) if ctx.guild else None
            if player is None or player.current is None:
                raise UserFacingError("Nothing is playing. Give a song name or link to add.")
            await send(ctx, embed=theme.ok(await self._add_to_playlist(ctx, row, [player.current])), ephemeral=True)
            return

        query = clean_query(query)
        if is_http_url(query):
            tracks, _ = await self.bot.sources.from_url(query)
            await send(ctx, embed=theme.ok(await self._add_to_playlist(ctx, row, tracks)), ephemeral=True)
            return
        outcome = await self.bot.smart.find(query)
        if outcome.kind == "none":
            raise UserFacingError("I couldn't find that song.")
        if outcome.kind == "play":
            await send(ctx, embed=theme.ok(await self._add_to_playlist(ctx, row, outcome.items)), ephemeral=True)
            return

        async def on_pick(track: Track) -> str:
            return await self._add_to_playlist(ctx, row, [track])

        view = SearchSelectView(ctx.author.id, outcome.items, on_pick)
        view.message = await send(ctx, embed=search_embed(outcome.items, "Pick the song to add:"), view=view, ephemeral=True)

    @playlist.command(name="remove", description="Remove a track from a playlist")
    @app_commands.describe(name="Playlist name", position="Track number (see /playlist view)")
    async def playlist_remove(self, ctx: commands.Context, name: str, position: commands.Range[int, 1, 500]) -> None:
        row = await self._playlist(ctx, name)
        if not await self.bot.store.remove_playlist_track(row["id"], position - 1):
            raise UserFacingError("There's no track at that position.")
        await send(ctx, embed=theme.ok(f"Removed track **#{position}** from **{md_escape(row['name'])}**."), ephemeral=True)

    @playlist.command(name="save", description="Save the current queue as a playlist")
    @app_commands.describe(name="Playlist name (created if it doesn't exist)")
    async def playlist_save(self, ctx: commands.Context, *, name: str) -> None:
        player = self.bot.players.get(ctx.guild.id) if ctx.guild else None
        tracks = ([player.current] if player and player.current else []) + (list(player.queue) if player else [])
        if not tracks:
            raise UserFacingError("There's nothing in the queue to save.")
        name = self._name(name)
        row = await self.bot.store.get_playlist(ctx.author.id, name)
        if row is None:
            try:
                await self.bot.store.create_playlist(ctx.author.id, name)
            except ValueError as exc:
                raise UserFacingError(str(exc)) from None
            row = await self.bot.store.get_playlist(ctx.author.id, name)
        await send(ctx, embed=theme.ok(await self._add_to_playlist(ctx, row, tracks)), ephemeral=True)  # type: ignore[arg-type]

    @playlist.command(name="play", description="Queue one of your playlists")
    @app_commands.describe(name="Playlist name", shuffle="Shuffle before queueing")
    async def playlist_play(self, ctx: commands.Context, name: str, shuffle: bool = False) -> None:
        await ctx.defer()
        row = await self._playlist(ctx, name)
        tracks = await self.bot.store.playlist_tracks(row["id"])
        if not tracks:
            raise UserFacingError("That playlist is empty.")
        await self._enqueue_many(ctx, tracks, shuffle, f"playlist **{md_escape(row['name'])}**")

    async def _enqueue_many(self, ctx: commands.Context, tracks: list[Track], shuffle: bool, label: str) -> None:
        player = await ensure_player(ctx, connect=True)
        if shuffle:
            random.shuffle(tracks)
        fields = requester_fields(ctx.author)
        _, added = await player.enqueue([t.clone(**fields) for t in tracks])
        skipped = f" ({len(tracks) - added} skipped: queue limit reached)" if added < len(tracks) else ""
        await send(ctx, embed=theme.ok(f"Queued **{added}** track(s) from {label}.{skipped}"))

    # ------------------------------------------------------------------ /favorite
    @commands.hybrid_group(name="favorite", aliases=["fav", "favorites"], fallback="list", description="Your favourite songs")
    async def favorite(self, ctx: commands.Context) -> None:
        tracks = await self.bot.store.list_favorites(ctx.author.id)
        if not tracks:
            raise UserFacingError("No favourites yet. Press ❤️ on the Now Playing panel or use `/favorite add`.")
        await send(ctx, embed=theme.embed("◈ YOUR FAVOURITES", _lines(tracks, 25)), ephemeral=True)

    @favorite.command(name="add", description="Add the current track to your favourites")
    async def favorite_add(self, ctx: commands.Context) -> None:
        player = self.bot.players.get(ctx.guild.id) if ctx.guild else None
        if player is None or player.current is None:
            raise UserFacingError("Nothing is playing right now.")
        try:
            added = await self.bot.store.add_favorite(ctx.author.id, player.current)
        except ValueError as exc:
            raise UserFacingError(str(exc)) from None
        text = f"Added **{md_escape(player.current.title)}** to your favourites ❤️" if added else "It's already in your favourites."
        await send(ctx, embed=theme.ok(text), ephemeral=True)

    @favorite.command(name="remove", description="Remove a favourite by its number")
    @app_commands.describe(position="Number shown in /favorite list")
    async def favorite_remove(self, ctx: commands.Context, position: commands.Range[int, 1, 500]) -> None:
        if not await self.bot.store.remove_favorite(ctx.author.id, position - 1):
            raise UserFacingError("There's no favourite at that position.")
        await send(ctx, embed=theme.ok(f"Removed favourite **#{position}**."), ephemeral=True)

    @favorite.command(name="play", description="Queue all your favourites")
    @app_commands.describe(shuffle="Shuffle before queueing")
    async def favorite_play(self, ctx: commands.Context, shuffle: bool = False) -> None:
        await ctx.defer()
        tracks = await self.bot.store.list_favorites(ctx.author.id)
        if not tracks:
            raise UserFacingError("You have no favourites yet.")
        await self._enqueue_many(ctx, tracks, shuffle, "your favourites")

    # ------------------------------------------------------------------ /history
    @commands.hybrid_command(name="history", description="Recently played songs (this server or just you)")
    @app_commands.describe(scope="server = recent plays here, me = your own history")
    async def history(self, ctx: commands.Context, scope: Literal["server", "me"] = "server") -> None:
        if scope == "me":
            rows = await self.bot.store.user_history(ctx.author.id, 15)
            title = "◈ YOUR LISTENING HISTORY"
        else:
            if ctx.guild is None:
                raise commands.NoPrivateMessage()
            rows = await self.bot.store.recent_history(ctx.guild.id, 15)
            title = "◈ RECENTLY PLAYED HERE"
        if not rows:
            raise UserFacingError("No history yet — play something first!")
        lines = []
        for i, row in enumerate(rows, start=1):
            title_text = md_escape(truncate(row["title"], 55))
            link = f"[{title_text}]({theme.safe_url(row['url'])})" if str(row["url"]).startswith("http") else title_text
            lines.append(f"`{i:>2}.` {link} — {md_escape(truncate(row['artist'], 25))} <t:{int(row['played_at'])}:R>")
        await send(ctx, embed=theme.embed(title, "\n".join(lines)), ephemeral=(scope == "me"))


async def setup(bot) -> None:
    await bot.add_cog(Playlists(bot))
