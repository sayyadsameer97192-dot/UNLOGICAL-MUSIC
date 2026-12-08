"""Cinematic help panel: embeds + select menu + Back/Home/Close buttons."""
from __future__ import annotations

import logging
from typing import Literal

import discord
from discord import app_commands
from discord.ext import commands

from .. import theme
from ..helpers import send
from ..utils import truncate
from ..views import OwnedView

log = logging.getLogger("unlogical.help")

# key -> (label, emoji, blurb, [qualified command names])
CATEGORIES: dict[str, tuple[str, str, str, list[str]]] = {
    "music": ("Music Controls", "🎛️", "Play, pause, skip, seek and control the stream.", [
        "play", "playnext", "search", "pause", "resume", "skip", "skipto", "previous", "stop",
        "seek", "forward", "rewind", "volume", "nowplaying", "join", "leave",
    ]),
    "search": ("Intelligent Search", "🧠", (
        "Understands **English, Hindi, Hinglish & Roman Hindi**, typos, artists, movies, moods and eras.\n"
        "Examples:\n"
        "• `/play Kesariya Brahmastra wala`\n"
        "• `/play Arijit ka sad song`\n"
        "• `/play purana Salman Khan romantic song`\n"
        "• `/play arjit sing tum hi ho`\n\n"
        "If the match is uncertain, **you choose** from a menu — I never guess an unrelated song.\n"
        "Optional AI rewriting is available when the host configures it (see README)."
    ), ["play", "search", "playnext"]),
    "queue": ("Queue & Playlists", "📜", "Manage the queue, your playlists, favourites and history.", [
        "queue", "clear", "remove", "move", "shuffle", "repeat", "autoplay",
        "playlist list", "playlist create", "playlist add", "playlist view", "playlist play", "playlist save",
        "playlist remove", "playlist rename", "playlist delete",
        "favorite list", "favorite add", "favorite remove", "favorite play", "history",
    ]),
    "audio": ("Audio Settings", "🎚️", (
        "Effects are real FFmpeg filters applied to the live stream (restarted at the same position). "
        "The Now Playing panel only lists effects that are actually running."
    ), [
        "effect status", "effect bass", "effect nightcore", "effect vaporwave", "effect 8d", "effect karaoke",
        "effect normalize", "effect speed", "effect pitch", "effect eq", "effect eqband", "effect reset",
    ]),
    "dj": ("DJ Controls", "🎧", "Control who can run playback commands.", [
        "dj status", "dj role", "dj only", "dj voteskip", "dj forceskip",
    ]),
    "server": ("Server Configuration", "⚙️", "Per-server settings (need **Manage Server**).", [
        "settings show", "settings prefix", "settings musicchannel", "settings announce", "settings defaultvolume", "settings reset",
    ]),
    "profile": ("Profile & Statistics", "📊", "Your stats and bot info.", [
        "profile", "history", "stats", "ping", "invite", "favorite list",
    ]),
    "owner": ("Owner Commands", "🛰️", "Only the bot owner(s) can use these.", [
        "owner servers", "owner sync", "owner ytcheck", "owner noprefix", "owner blacklist", "owner unblacklist", "owner leave", "owner shutdown",
    ]),
}
# Hybrid groups expose their "fallback" as an app sub-command (e.g. /playlist list) while the text command is
# the group itself, so these names map to the group command.
FALLBACKS: dict[str, tuple[str, str]] = {
    "playlist list": ("playlist", "List your playlists"),
    "favorite list": ("favorite", "List your favourite songs"),
    "effect status": ("effect", "Show the active audio effects"),
    "settings show": ("settings", "Show this server's settings"),
    "dj status": ("dj", "Show DJ settings and how they work"),
}
CategoryKey = Literal["home", "music", "search", "queue", "audio", "dj", "server", "profile", "owner"]


def registry_problems(bot: commands.Bot) -> list[str]:
    """Names listed in the help panel that aren't registered commands (checked at startup)."""
    return [
        name
        for _, _, _, names in CATEGORIES.values()
        for name in names
        if bot.get_command(FALLBACKS[name][0] if name in FALLBACKS else name) is None
    ]


def build_embed(bot: commands.Bot, key: str, is_owner: bool) -> discord.Embed:
    if key == "home" or key not in CATEGORIES or (key == "owner" and not is_owner):
        embed = theme.embed("◈ COMMAND CENTER", theme.BANNER, theme.C_PRIMARY)
        embed.description += (
            f"\n**{theme.BRAND}** — a Hinglish-aware music engine with live audio effects, DJ controls and "
            "per-server isolation.\nUse the menu below to explore a module."
        )
        for k, (label, emoji, blurb, names) in CATEGORIES.items():
            if k == "owner" and not is_owner:
                continue
            embed.add_field(name=f"{emoji} {label}", value=truncate(blurb.split("\n")[0], 100), inline=True)
        embed.add_field(name="Quick start", value="`/play <song>` in a voice channel — that's it.", inline=False)
        return embed

    label, emoji, blurb, names = CATEGORIES[key]
    embed = theme.embed(f"{emoji} {label.upper()}", blurb, theme.C_ACCENT)
    lines: list[str] = []
    for name in names:
        if name in FALLBACKS:
            group, description = FALLBACKS[name]
            if bot.get_command(group) is None:
                continue
            lines.append(f"`/{name}` — {description}")
            continue
        command = bot.get_command(name)
        if command is None:
            continue
        lines.append(f"`/{command.qualified_name}` — {command.description or command.short_doc or '—'}")
    chunk, size, part = [], 0, 1
    for line in lines:
        if size + len(line) > 950:
            embed.add_field(name="Commands" if part == 1 else "…", value="\n".join(chunk), inline=False)
            chunk, size, part = [], 0, part + 1
        chunk.append(line)
        size += len(line) + 1
    if chunk:
        embed.add_field(name="Commands" if part == 1 else "…", value="\n".join(chunk), inline=False)
    return embed


class HelpView(OwnedView):
    def __init__(self, bot: commands.Bot, owner_id: int, is_owner: bool) -> None:
        super().__init__(owner_id, timeout=180)
        self.bot = bot
        self.is_owner = is_owner
        self.stack: list[str] = ["home"]
        options = [
            discord.SelectOption(label="Command Center", value="home", emoji="🛰️", description="Overview")
        ]
        for key, (label, emoji, blurb, _) in CATEGORIES.items():
            if key == "owner" and not is_owner:
                continue
            options.append(discord.SelectOption(label=label, value=key, emoji=emoji, description=truncate(blurb.split("\n")[0], 100)))
        select = discord.ui.Select(placeholder="Navigate the command center…", options=options, row=0)
        select.callback = self._on_select  # type: ignore[assignment]
        self.add_item(select)
        self._refresh_buttons()

    def _embed(self) -> discord.Embed:
        return build_embed(self.bot, self.stack[-1], self.is_owner)

    def _refresh_buttons(self) -> None:
        self.back_btn.disabled = len(self.stack) <= 1
        self.home_btn.disabled = self.stack[-1] == "home"

    async def _on_select(self, interaction: discord.Interaction) -> None:
        self.stack.append(interaction.data["values"][0])  # type: ignore[index]
        del self.stack[:-12]
        self._refresh_buttons()
        await interaction.response.edit_message(embed=self._embed(), view=self)

    @discord.ui.button(label="Back", emoji="◀️", style=discord.ButtonStyle.secondary, row=1)
    async def back_btn(self, interaction: discord.Interaction, button: discord.ui.Button) -> None:
        if len(self.stack) > 1:
            self.stack.pop()
        self._refresh_buttons()
        await interaction.response.edit_message(embed=self._embed(), view=self)

    @discord.ui.button(label="Home", emoji="🏠", style=discord.ButtonStyle.primary, row=1)
    async def home_btn(self, interaction: discord.Interaction, button: discord.ui.Button) -> None:
        self.stack = ["home"]
        self._refresh_buttons()
        await interaction.response.edit_message(embed=self._embed(), view=self)

    @discord.ui.button(label="Close", emoji="✖️", style=discord.ButtonStyle.danger, row=1)
    async def close_btn(self, interaction: discord.Interaction, button: discord.ui.Button) -> None:
        self.stop()
        await interaction.response.edit_message(view=None)


class Help(commands.Cog, name="Help"):
    def __init__(self, bot) -> None:
        self.bot = bot

    @commands.hybrid_command(name="help", aliases=["h", "commands"], description="Open the UNLOGICAL MUSIC command center")
    @app_commands.describe(category="Jump straight to a module")
    async def help(self, ctx: commands.Context, category: CategoryKey = "home") -> None:
        is_owner = await self.bot.is_owner(ctx.author)
        view = HelpView(self.bot, ctx.author.id, is_owner)
        if category != "home" and (category != "owner" or is_owner):
            view.stack.append(category)
            view._refresh_buttons()
        view.message = await send(ctx, embed=view._embed(), view=view, ephemeral=True)


async def setup(bot) -> None:
    await bot.add_cog(Help(bot))
