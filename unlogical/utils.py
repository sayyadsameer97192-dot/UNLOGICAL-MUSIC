"""Small helpers shared across the project (no discord.py imports here so they stay testable)."""
from __future__ import annotations

import asyncio
import ipaddress
import re
import socket
import time
from urllib.parse import urlparse

__all__ = [
    "UserFacingError",
    "fmt_time",
    "parse_time",
    "truncate",
    "md_escape",
    "is_http_url",
    "is_public_url",
    "valid_name",
    "valid_prefix",
    "Throttle",
]


class UserFacingError(Exception):
    """An error whose message is safe and useful to show directly to the user."""


def fmt_time(seconds: float | int | None) -> str:
    """Format seconds as M:SS or H:MM:SS. ``None`` means a live stream."""
    if seconds is None:
        return "LIVE"
    total = int(max(0, seconds))
    hours, rest = divmod(total, 3600)
    minutes, secs = divmod(rest, 60)
    if hours:
        return f"{hours}:{minutes:02d}:{secs:02d}"
    return f"{minutes}:{secs:02d}"


_TIME_UNITS = re.compile(r"(\d+)\s*([hms])", re.IGNORECASE)


def parse_time(text: str) -> int:
    """Parse ``90``, ``1:30``, ``1:02:03``, ``1m30s`` or ``2m`` into seconds."""
    text = (text or "").strip().lower()
    if not text:
        raise ValueError("empty time")
    if re.fullmatch(r"\d+", text):
        return int(text)
    if ":" in text:
        parts = text.split(":")
        if len(parts) > 3 or not all(p.isdigit() for p in parts):
            raise ValueError("bad time")
        seconds = 0
        for part in parts:
            seconds = seconds * 60 + int(part)
        return seconds
    matches = _TIME_UNITS.findall(text)
    if matches and "".join(f"{n}{u}" for n, u in matches) == re.sub(r"\s+", "", text):
        mult = {"h": 3600, "m": 60, "s": 1}
        return sum(int(n) * mult[u.lower()] for n, u in matches)
    raise ValueError("bad time")


def truncate(text: str, limit: int, suffix: str = "…") -> str:
    text = text or ""
    if len(text) <= limit:
        return text
    return text[: max(0, limit - len(suffix))].rstrip() + suffix


_MD_SPECIAL = re.compile(r"([\\*_`~|>\[\]])")


def md_escape(text: str) -> str:
    """Escape Discord markdown so titles can't break embeds or inject links."""
    return _MD_SPECIAL.sub(r"\\\1", text or "")


def is_http_url(text: str) -> bool:
    try:
        parsed = urlparse((text or "").strip())
    except ValueError:
        return False
    return parsed.scheme in ("http", "https") and bool(parsed.netloc) and " " not in text.strip()


def _ip_is_public(ip: str) -> bool:
    try:
        addr = ipaddress.ip_address(ip.split("%")[0])
    except ValueError:
        return False
    return addr.is_global


async def is_public_url(url: str) -> bool:
    """Return True only for http(s) URLs whose host resolves exclusively to public IPs.

    Stops users from pointing yt-dlp / ffmpeg at localhost, cloud metadata endpoints or private networks.
    """
    if not is_http_url(url):
        return False
    host = urlparse(url.strip()).hostname
    if not host:
        return False
    host = host.lower()
    if host == "localhost" or host.endswith((".local", ".internal", ".localhost")):
        return False
    try:
        ipaddress.ip_address(host)
        return _ip_is_public(host)
    except ValueError:
        pass
    try:
        loop = asyncio.get_running_loop()
        infos = await asyncio.wait_for(loop.getaddrinfo(host, None, type=socket.SOCK_STREAM), timeout=5)
    except (OSError, asyncio.TimeoutError):
        return False
    addrs = {info[4][0] for info in infos}
    return bool(addrs) and all(_ip_is_public(a) for a in addrs)


def valid_name(name: str, max_len: int = 32) -> str:
    """Validate a user supplied label (playlist name). Returns the cleaned name or raises ValueError."""
    cleaned = re.sub(r"\s+", " ", (name or "").strip())
    if not cleaned or len(cleaned) > max_len:
        raise ValueError(f"Name must be 1-{max_len} characters.")
    if not cleaned.isprintable() or any(c in cleaned for c in "@`|<>\\"):
        raise ValueError("Name contains characters that aren't allowed (@ ` | < > \\).")
    return cleaned


def valid_prefix(text: str, max_len: int = 5) -> str:
    """Validate a command prefix such as ``!`` or ``m!``. Raises ValueError with a friendly message."""
    cleaned = (text or "").strip()
    if not cleaned or len(cleaned) > max_len:
        raise ValueError(f"The prefix must be 1-{max_len} characters.")
    if any(ch.isspace() for ch in cleaned) or not cleaned.isprintable():
        raise ValueError("The prefix can't contain spaces.")
    if any(ch in cleaned for ch in "@`\\<>"):
        raise ValueError("The prefix can't contain @ ` \\ < >.")
    return cleaned


class Throttle:
    """Tiny per-key rate limiter used for button spam protection."""

    def __init__(self, seconds: float) -> None:
        self.seconds = seconds
        self._last: dict[object, float] = {}

    def hit(self, key: object) -> bool:
        """Return True if the action is allowed, False if the key is still cooling down."""
        now = time.monotonic()
        if len(self._last) > 2048:
            cutoff = now - self.seconds
            self._last = {k: v for k, v in self._last.items() if v > cutoff}
        last = self._last.get(key)
        if last is not None and now - last < self.seconds:  # (None = first hit; don't assume monotonic() is large)
            return False
        self._last[key] = now
        return True
