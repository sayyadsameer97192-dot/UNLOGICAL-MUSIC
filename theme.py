"""UNLOGICAL MUSIC visual identity and embed builders."""
from __future__ import annotations

from typing import Any

import discord

from .utils import fmt_time, md_escape, truncate

BRAND = "UNLOGICAL MUSIC"
TAGLINE = "NEURAL AUDIO CORE"
FOOTER = f"{BRAND} • {TAGLINE}"

C_PRIMARY = 0x00E5FF  # cyan
C_ACCENT = 0x7C4DFF   # violet
C_OK = 0x00E676
C_WARN = 0xFFB300
C_ERR = 0xFF1744

BANNER = (
    "```\n"
    "▛▀▀▀▀▀▀▀▀▀▀▀▀▀▀▀▀▀▀▀▀▀▀▀▀▜\n"
    "  U N L O G I C A L  M U S I C\n"
    "  ◉ AUDIO CORE · ONLINE\n"
    "▙▄▄▄▄▄▄▄▄▄▄▄▄▄▄▄▄▄▄▄▄▄▄▄▄▟\n"
    "```"
)

REPEAT_LABELS = {"off": "Off", "track": "Track 🔂", "queue": "Queue 🔁"}


def embed(title: str | None = None, description: str | None = None, color: int = C_PRIMARY) -> discord.Embed:
    e = discord.Embed(
        title=truncate(title, 250) if title else None,
        description=truncate(description, 4000) if description else None,
        color=color,
    )
    e.set_footer(text=FOOTER)
    return e


def ok(message: str, title: str = "◈ DONE") -> discord.Embed:
    return embed(title, message, C_OK)


def warn(message: str, title: str = "◈ NOTICE") -> discord.Embed:
    return embed(title, message, C_WARN)


def error(message: str, title: str = "◈ ERROR") -> discord.Embed:
    return embed(title, message, C_ERR)


def safe_url(url: str) -> str:
    return (url or "").replace(")", "%29").replace(" ", "%20")


def track_link(track: Any, limit: int = 60) -> str:
    title = md_escape(truncate(track.title, limit))
    if track.url.startswith(("http://", "https://")):
        return f"[{title}]({safe_url(track.url)})"
    return title


def progress_bar(position: float, duration: int | None, width: int = 18) -> str:
    if not duration:
        return "▰" * width
    ratio = max(0.0, min(1.0, position / duration))
    marker = min(width - 1, int(ratio * width))
    return "▰" * marker + "◉" + "▱" * (width - marker - 1)


def human_duration(seconds: int) -> str:
    seconds = int(seconds)
    hours, rest = divmod(seconds, 3600)
    minutes = rest // 60
    if hours:
        return f"{hours}h {minutes}m"
    return f"{minutes}m" if minutes else f"{seconds}s"


def now_playing_embed(player: Any) -> discord.Embed:
    track = player.current
    if track is None:
        return embed("◈ STANDBY", "Nothing is playing. Start something with `/play`.", C_ACCENT)

    paused = player.is_paused()
    position = player.position()
    e = embed("◈ PAUSED" if paused else "◈ NOW PLAYING", color=C_ACCENT if paused else C_PRIMARY)
    if track.is_live:
        timeline = "🔴 **LIVE STREAM**"
    else:
        timeline = f"`{fmt_time(position)}` {progress_bar(position, track.duration)} `{fmt_time(track.duration)}`"
    e.description = f"### {track_link(track, 80)}\n{md_escape(truncate(track.uploader, 60))}\n\n{timeline}"
    if track.thumbnail and track.thumbnail.startswith("http"):
        e.set_thumbnail(url=track.thumbnail)

    requester = "Autoplay ✨" if track.autoplayed else (md_escape(track.requester_name) or "Unknown")
    labels = player.applied_labels()
    upcoming = player.queue[0] if player.queue else None
    e.add_field(name="Requested by", value=truncate(requester, 60), inline=True)
    e.add_field(name="Volume", value=f"{player.volume}%", inline=True)
    e.add_field(name="Loop", value=REPEAT_LABELS.get(player.repeat, "Off"), inline=True)
    e.add_field(name="Autoplay", value="On ✨" if player.autoplay else "Off", inline=True)
    e.add_field(name="Effects", value=truncate(", ".join(labels), 200) if labels else "None", inline=True)
    e.add_field(
        name="Queue",
        value=f"{len(player.queue)} track(s)" + (f"\nNext: {track_link(upcoming, 40)}" if upcoming else ""),
        inline=True,
    )
    e.set_footer(text=f"{BRAND} • via {track.source_label}")
    return e


def queue_embed(player: Any, page: int = 1, per_page: int = 10) -> tuple[discord.Embed, int]:
    items = list(player.queue)
    pages = max(1, -(-len(items) // per_page))
    page = max(1, min(page, pages))
    e = embed("◈ QUEUE", color=C_PRIMARY)
    lines: list[str] = []
    if player.current:
        lines.append(f"**Now:** {track_link(player.current, 55)} `{fmt_time(player.current.duration)}`")
    start = (page - 1) * per_page
    for offset, track in enumerate(items[start:start + per_page], start=start + 1):
        lines.append(f"`{offset:>2}.` {track_link(track, 55)} `{fmt_time(track.duration)}`")
    if not items:
        lines.append("\n*The queue is empty.*")
    e.description = "\n".join(lines)
    total = sum(t.duration or 0 for t in items)
    e.set_footer(
        text=f"Page {page}/{pages} • {len(items)} queued • {human_duration(total)} • loop: {player.repeat}"
    )
    return e, pages


def effects_embed(player: Any) -> discord.Embed:
    e = embed("◈ AUDIO CORE · EFFECTS", color=C_ACCENT)
    configured = player.effects.active_labels()
    e.add_field(name="Configured", value="\n".join(f"• {x}" for x in configured) or "No effects (clean signal)", inline=False)
    if player.applied is None:
        status = "Nothing is playing — these settings will apply to the next track."
    elif player.applied.chain() == player.effects.chain():
        status = "✅ Applied to the live stream."
    else:
        status = "⏳ Not yet applied to the live stream (applies when the next track starts)."
    e.add_field(name="Status", value=status, inline=False)
    e.add_field(
        name="EQ bands",
        value=" · ".join(f"`{n}` {g:+.1f}" for n, g in zip(("60", "250", "1k", "4k", "12k"), player.effects.eq)),
        inline=False,
    )
    return e
