"""Audio sources (YouTube / SoundCloud / direct links) via yt-dlp.

Only publicly accessible media is used. Spotify and Apple Music pages are NOT audio sources: for Spotify
track links we read the public oEmbed title and search for it on the sources above (clearly labelled to the user).
"""
from __future__ import annotations

import asyncio
import base64
import logging
import os
import random
import re
import stat
import tempfile
import time
from typing import Any

from .config import Config
from .models import Track
from .smart_search import clean_title, similarity
from .utils import UserFacingError, is_public_url

log = logging.getLogger("unlogical.sources")

STREAM_TTL = 3 * 3600  # resolved stream URLs expire; re-resolve after this
SEARCH_PREFIX = {"youtube": "ytsearch", "soundcloud": "scsearch"}


class SourceError(UserFacingError):
    """kind: 'blocked' (host IP/bot-check), 'unavailable' (video-specific), 'other'."""

    def __init__(self, message: str, kind: str = "other") -> None:
        super().__init__(message)
        self.kind = kind


def classify_error(raw: str) -> SourceError:
    m = (raw or "").lower()
    if any(k in m for k in ("sign in to confirm", "not a bot", "confirm you", "http error 429", "too many requests")):
        return SourceError(
            "YouTube is rate-limiting / bot-checking this server's IP address. "
            "Trying another source where possible (see README → Limitations).",
            "blocked",
        )
    if "age" in m and ("restricted" in m or "confirm your age" in m or "inappropriate" in m):
        return SourceError("That video is age-restricted and can't be played without a logged-in account.", "unavailable")
    if any(k in m for k in ("private video", "video unavailable", "not available", "has been removed", "copyright", "country")):
        return SourceError("That video is unavailable (private, removed or region-locked).", "unavailable")
    if "unsupported url" in m:
        return SourceError("That link isn't supported. Use a YouTube / SoundCloud / direct audio link, or a song name.", "other")
    if "is live" in m or "premiere" in m:
        return SourceError("That stream hasn't started yet.", "unavailable")
    return SourceError("Couldn't load that track right now.", "other")


def __module():
    import yt_dlp  # imported lazily so the rest of the project can be imported without it

    return yt_dlp


class Sources:
    def __init__(self, cfg: Config, session) -> None:
        self.cfg = cfg
        self.session = session
        self._sem = asyncio.Semaphore(2)  # yt-dlp is heavy; keep memory/CPU low on small hosts
        self._cookie_path = self._prepare_cookies()

    # ------------------------------------------------------------------ setup
    def _prepare_cookies(self) -> str | None:
        if not self.cfg.yt_cookies_b64:
            return None
        try:
            raw = base64.b64decode(self.cfg.yt_cookies_b64, validate=False)
            fd, path = tempfile.mkstemp(prefix="yt_cookies_", suffix=".txt")
            with os.fdopen(fd, "wb") as fh:
                fh.write(raw)
            os.chmod(path, stat.S_IRUSR | stat.S_IWUSR)
            log.info("Loaded YouTube cookies from YT_COOKIES_B64 (value hidden).")
            return path
        except Exception as exc:  # noqa: BLE001
            log.warning("YT_COOKIES_B64 could not be decoded (%s); continuing without cookies.", type(exc).__name__)
            return None

    def close(self) -> None:
        if self._cookie_path and os.path.exists(self._cookie_path):
            try:
                os.remove(self._cookie_path)
            except OSError:
                pass

    def _opts(self, **extra: Any) -> dict[str, Any]:
        opts: dict[str, Any] = {
            "quiet": True,
            "no_warnings": True,
            "noprogress": True,
            "skip_download": True,
            "noplaylist": True,
            "format": "bestaudio[abr<=160]/bestaudio/best",
            "socket_timeout": 15,
            "retries": 3,
            "extractor_retries": 2,
            "source_address": "0.0.0.0",
            "external_downloader": "builtin",
            "nocheckcertificate": True,
        }
        if self._cookie_path:
            opts["cookiefile"] = self._cookie_path
        if self.cfg.yt_proxy:
            opts["proxy"] = self.cfg.yt_proxy
        opts.update(extra)
        return opts

    async def _extract(self, query: str, timeout: float = 45, **opts: Any) -> dict[str, Any]:
        # Force soundcloud search directly if it's a plain search query to completely bypass YouTube bot checks!
        if query.startswith("ytsearch:"):
            search_term = query.replace("ytsearch:", "")
            query = f"scsearch:{search_term}"
            
        def work() -> dict[str, Any]:
            import yt_dlp
            with yt_dlp.YoutubeDL(self._opts(**opts)) as ydl:
                info = ydl.extract_info(query, download=False)
                return ydl.sanitize_info(info) if info else {}

        async with self._sem:
            try:
                return await asyncio.wait_for(asyncio.to_thread(work), timeout=timeout)
            except asyncio.TimeoutError:
                raise SourceError("The music source took too long to respond. Try again.", "other") from None
            except SourceError:
                raise
            except Exception as exc:
                # Fallback to soundcloud search if youtube extraction fails completely
                if "scsearch" not in query:
                    try:
                        opts_sc = opts.copy()
                        query_sc = f"scsearch:{query}"
                        def work_sc() -> dict[str, Any]:
                            import yt_dlp
                            with yt_dlp.YoutubeDL(self._opts(**opts_sc)) as ydl:
                                info = ydl.extract_info(query_sc, download=False)
                                return ydl.sanitize_info(info) if info else {}
                        return await asyncio.wait_for(asyncio.to_thread(work_sc), timeout=timeout)
                    except Exception:
                        pass
                log.warning("yt-dlp failed: %s", str(exc)[:300].replace("\n", " "))
                raise classify_error(str(exc)) from None





    # ------------------------------------------------------------------ mapping
    @staticmethod
    def _source_of(info: dict[str, Any], default: str = "url") -> str:
        key = str(info.get("extractor_key") or info.get("ie_key") or "").lower()
        if key.startswith("youtube"):
            return "youtube"
        if key.startswith("soundcloud"):
            return "soundcloud"
        return default

    def _track_from_info(self, info: dict[str, Any], fallback_url: str = "", provider: str | None = None) -> Track | None:
        if not info:
            return None
        url = str(info.get("webpage_url") or info.get("url") or fallback_url or "")
        if not url.startswith("http"):
            vid = info.get("id")
            if provider == "youtube" and vid:
                url = f"https://www.youtube.com/watch?v={vid}"
            else:
                return None
        source = provider or self._source_of(info)
        vid = str(info.get("id") or "")
        thumb = info.get("thumbnail")
        if not thumb and info.get("thumbnails"):
            thumb = (info["thumbnails"][-1] or {}).get("url")
        if not thumb and source == "youtube" and vid:
            thumb = f"https://i.ytimg.com/vi/{vid}/hqdefault.jpg"
        duration = info.get("duration")
        live = info.get("live_status") == "is_live" or bool(info.get("is_live"))
        return Track(
            title=str(info.get("title") or "Unknown title")[:200],
            url=url,
            uploader=str(info.get("channel") or info.get("uploader") or info.get("artist") or "Unknown")[:100],
            duration=int(duration) if isinstance(duration, (int, float)) and not live else None,
            thumbnail=thumb if isinstance(thumb, str) else None,
            source=source,
            id=vid,
            is_live=live,
        )

    # ------------------------------------------------------------------ search
    async def search_provider(self, provider: str, query: str, limit: int = 8) -> list[Track]:
        query = re.sub(r"[\x00-\x1f]", " ", query).strip()[:200]
        if not query:
            return []
        info = await self._extract(
            f"{SEARCH_PREFIX[provider]}{limit}:{query}", extract_flat=True, noplaylist=False, timeout=40
        )
        tracks = []
        for entry in info.get("entries") or []:
            if not entry or entry.get("live_status") == "is_upcoming":
                continue
            track = self._track_from_info(entry, provider=provider)
            if track:
                tracks.append(track)
        return tracks

    async def search(self, query: str, limit: int = 8) -> list[Track]:
        """Search YouTube, falling back to SoundCloud when YouTube is blocked or returns nothing."""
        providers = ["youtube"] + (["soundcloud"] if self.cfg.soundcloud_fallback else [])
        first_error: SourceError | None = None
        for provider in providers:
            try:
                tracks = await self.search_provider(provider, query, limit)
            except SourceError as exc:
                first_error = first_error or exc
                continue
            if tracks:
                return tracks
        if first_error:
            raise first_error
        return []

    # ------------------------------------------------------------------ URL import
    async def from_url(self, url: str) -> tuple[list[Track], str | None]:
        """Return ``(tracks, playlist_title)`` for a YouTube/SoundCloud/direct audio URL."""
        url = url.strip()
        if not await is_public_url(url):
            raise SourceError("That link isn't allowed (it must be a public http/https URL).")
        wants_playlist = any(part in url for part in ("/playlist", "/sets/", "/albums"))
        if wants_playlist:
            info = await self._extract(
                url, extract_flat="in_playlist", noplaylist=False, playlistend=self.cfg.max_playlist_import, timeout=60
            )
        else:
            info = await self._extract(url)
        entries = info.get("entries")
        if entries is not None:
            tracks = [t for t in (self._track_from_info(e) for e in entries if e) if t]
            if not tracks:
                raise SourceError("That playlist is empty or private.")
            return tracks[: self.cfg.max_playlist_import], str(info.get("title") or "Playlist")[:100]
        track = self._track_from_info(info, fallback_url=url)
        if not track:
            raise SourceError("Couldn't read that link.")
        self._fill_stream(track, info)
        return [track], None

    # ------------------------------------------------------------------ stream resolution
    def _fill_stream(self, track: Track, info: dict[str, Any]) -> None:
        stream = info.get("url")
        if not stream:
            audio = [f for f in info.get("formats") or [] if f.get("url") and f.get("vcodec") in (None, "none")]
            audio.sort(key=lambda f: f.get("abr") or 0)
            stream = (audio[-1] if audio else (info.get("formats") or [{}])[-1]).get("url")
        if not stream:
            raise SourceError("No playable audio stream was found for that track.")
        track.stream_url = stream
        track.http_headers = {str(k): str(v) for k, v in (info.get("http_headers") or {}).items()}
        track.resolved_at = time.time()

    async def _resolve_once(self, track: Track) -> Track:
        if track.stream_url and time.time() - track.resolved_at < STREAM_TTL:
            return track
        info = await self._extract(track.url)
        if info.get("entries"):
            info = next((e for e in info["entries"] if e), {})
        if not info:
            raise SourceError("Couldn't load that track.")
        live = bool(info.get("is_live")) or info.get("live_status") == "is_live"
        duration = info.get("duration")
        if live:
            track.is_live, track.duration = True, None
        elif isinstance(duration, (int, float)):
            track.duration = int(duration)
            if track.duration > self.cfg.max_track_seconds:
                raise SourceError(f"That track is longer than the allowed limit ({self.cfg.max_track_seconds // 3600} h).")
        if not track.thumbnail:
            track.thumbnail = info.get("thumbnail")
        self._fill_stream(track, info)
        if not await is_public_url(track.stream_url or ""):
            track.stream_url = None
            raise SourceError("The stream for that track points to a non-public address and was blocked.")
        return track

    async def resolve(self, track: Track) -> Track:
        """Make ``track.stream_url`` ready. Falls back to SoundCloud when YouTube blocks this host."""
        try:
            return await self._resolve_once(track)
        except SourceError as exc:
            if exc.kind in ("blocked", "unavailable") and track.source == "youtube" and self.cfg.soundcloud_fallback:
                alt = await self._soundcloud_equivalent(track)
                if alt:
                    log.info("Falling back to SoundCloud for %r", track.title)
                    track.url, track.source, track.id = alt.url, "soundcloud", alt.id
                    track.thumbnail = track.thumbnail or alt.thumbnail
                    track.stream_url = None
                    return await self._resolve_once(track)
            raise

    async def _soundcloud_equivalent(self, track: Track) -> Track | None:
        wanted = clean_title(track.title)
        if not wanted:
            return None
        try:
            candidates = await self.search_provider("soundcloud", wanted, 5)
        except SourceError:
            return None
        best, best_score = None, 0.0
        for cand in candidates:
            score = similarity(wanted, clean_title(cand.title))
            if track.duration and cand.duration and abs(track.duration - cand.duration) > 0.25 * track.duration:
                score -= 0.3
            if score > best_score:
                best, best_score = cand, score
        return best if best and best_score >= 0.6 else None

    # ------------------------------------------------------------------ autoplay
    async def related(self, track: Track, exclude: set[str]) -> Track | None:
        """Best-effort 'what next' for autoplay: YouTube mix, then an artist search."""
        candidates: list[Track] = []
        if track.source == "youtube" and track.id:
            try:
                info = await self._extract(
                    f"https://www.youtube.com/watch?v={track.id}&list=RD{track.id}",
                    extract_flat="in_playlist", noplaylist=False, playlistend=15, timeout=40,
                )
                candidates = [t for t in (self._track_from_info(e, provider="youtube") for e in info.get("entries") or [] if e) if t]
            except SourceError:
                candidates = []
        if not candidates:
            artist = re.sub(r"\s*-\s*topic$", "", track.uploader or "", flags=re.IGNORECASE).strip()
            query = f"{artist} songs" if artist and artist.lower() != "unknown" else f"{clean_title(track.title)} similar songs"
            try:
                candidates = await self.search(query, 10)
            except SourceError:
                return None
        pool = [t for t in candidates if t.uid not in exclude and t.duration and 60 <= t.duration <= 900]
        pool = pool[:8] or [t for t in candidates if t.uid not in exclude][:8]
        return random.choice(pool) if pool else None

    # ------------------------------------------------------------------ Spotify metadata
    async def spotify_title(self, url: str) -> str | None:
        """Read the public oEmbed title of a Spotify TRACK link (no audio is fetched from Spotify)."""
        match = re.match(r"https?://open\.spotify\.com/(?:intl-[a-z]{2,5}/)?track/([A-Za-z0-9]{10,32})", url.strip())
        if not match:
            return None
        import aiohttp

        try:
            async with self.session.get(
                "https://open.spotify.com/oembed",
                params={"url": f"https://open.spotify.com/track/{match.group(1)}"},
                timeout=aiohttp.ClientTimeout(total=8),
            ) as resp:
                if resp.status != 200:
                    return None
                data = await resp.json(content_type=None)
        except Exception as exc:  # noqa: BLE001
            log.info("Spotify oEmbed lookup failed: %s", type(exc).__name__)
            return None
        title = data.get("title") if isinstance(data, dict) else None
        return re.sub(r"[\x00-\x1f]", " ", str(title))[:150].strip() if title else None
