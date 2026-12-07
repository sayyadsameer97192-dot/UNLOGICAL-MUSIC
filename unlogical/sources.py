"""Audio sources (YouTube / SoundCloud / direct links) via yt-dlp.

Design goals of this module
* Never crash the caller: every public coroutine returns a list/dict (never ``None``) or raises ``SourceError``.
* YouTube bot-checks are expected on data-centre IPs (Render, AWS...). After a bot-check, YouTube is paused for
  a few minutes (circuit breaker) and SoundCloud is used instead, so repeated failures don't burn CPU/RAM.
* ``SOURCE_MODE=soundcloud`` runs in pure SoundCloud mode (no YouTube requests, no JS runtime needed).
* Low footprint: one yt-dlp job at a time, no format probing, results are slimmed down before they leave
  the worker thread.

Spotify / Apple Music are not audio sources. A Spotify *track* link is only used to read its public title.
"""
from __future__ import annotations

import asyncio
import base64
import gc
import importlib.util
import logging
import os
import random
import re
import shutil
import stat
import tempfile
import time
from typing import Any
from urllib.parse import quote, urlparse

from .models import Track
from .smart_search import clean_title, similarity
from .utils import UserFacingError, is_public_url

log = logging.getLogger("unlogical.sources")

STREAM_TTL = 3 * 3600          # resolved stream URLs expire; re-resolve after this
YT_BLOCK_COOLDOWN = 600        # seconds YouTube is skipped after a bot-check / rate-limit
SEARCH_PREFIX = {"youtube": "ytsearch", "soundcloud": "scsearch"}
VALID_MODES = ("youtube", "soundcloud")
AUTH_COOKIES = ("SID", "__Secure-1PSID", "__Secure-3PSID", "SAPISID", "LOGIN_INFO")
YOUTUBE_HOSTS = ("youtube.com", "youtu.be", "youtube-nocookie.com")

_ANSI = re.compile(r"\x1b\[[0-9;]*m")

# keys kept from yt-dlp's (large) info dicts; everything else is dropped to save memory
_KEEP = (
    "id", "title", "url", "webpage_url", "duration", "channel", "uploader", "artist", "thumbnail", "live_status",
    "is_live", "extractor_key", "ie_key", "http_headers", "format_id", "ext", "acodec", "abr", "protocol",
)


# ---------------------------------------------------------------------------------------------
# Errors
# ---------------------------------------------------------------------------------------------

class SourceError(UserFacingError):
    """kind: 'blocked' (host IP / bot-check), 'unavailable' (video-specific), 'other'."""

    def __init__(self, message: str, kind: str = "other", raw: str = "") -> None:
        super().__init__(message)
        self.kind = kind
        self.raw = raw  # sanitised technical detail (owner diagnostics / logs only)


def _classify(raw: str) -> SourceError:
    m = (raw or "").lower()
    if re.search(r"\bdrm\b", m):
        return SourceError(
            "That track is DRM-protected, so it can't be played (I never bypass DRM). Use `/search` to pick another version.",
            "unavailable",
        )
    if any(k in m for k in ("sign in to confirm", "not a bot", "confirm you", "http error 429", "too many requests")):
        return SourceError(
            "YouTube is rate-limiting / bot-checking this server's IP address. Using another source where possible "
            "(see README → YouTube checklist).",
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


def classify_error(raw: str) -> SourceError:
    err = _classify(raw)
    err.raw = " ".join(_ANSI.sub("", raw or "").split())[:500]
    return err


class _Closed:
    """Awaitable no-op so both ``sources.close()`` and ``await sources.close()`` work."""

    def __await__(self):
        return iter(())


# ---------------------------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------------------------

def _ydl_module():
    import yt_dlp  # lazy: the rest of the project can be imported without yt-dlp installed

    return yt_dlp


def _is_youtube_url(url: str) -> bool:
    host = (urlparse(url or "").hostname or "").lower()
    return any(host == h or host.endswith("." + h) for h in YOUTUBE_HOSTS)


def _pick_audio_format(formats: list[Any]) -> dict[str, Any] | None:
    usable = [f for f in formats if isinstance(f, dict) and f.get("url")]
    if not usable:
        return None
    audio_only = [f for f in usable if f.get("vcodec") in (None, "none")]
    pool = audio_only or usable
    pool.sort(key=lambda f: f.get("abr") or f.get("tbr") or 0)
    return pool[-1]


def _slim(info: Any) -> dict[str, Any]:
    """Reduce a yt-dlp info dict to the few fields we use (formats can be hundreds of KB)."""
    if not isinstance(info, dict):
        return {}
    out: dict[str, Any] = {k: info[k] for k in _KEEP if k in info and info[k] is not None}
    thumbs = info.get("thumbnails")
    if not out.get("thumbnail") and isinstance(thumbs, list) and thumbs and isinstance(thumbs[-1], dict):
        out["thumbnail"] = thumbs[-1].get("url")
    if not out.get("url"):
        fmt = _pick_audio_format(info.get("formats") or [])
        if fmt:
            out["url"] = fmt["url"]
            headers = dict(info.get("http_headers") or {})
            headers.update(fmt.get("http_headers") or {})
            out["http_headers"] = headers
            for key in ("format_id", "ext", "acodec", "abr", "protocol"):
                if fmt.get(key) is not None:
                    out[key] = fmt[key]
    if "entries" in info:  # always a list, even if yt-dlp gave None / a generator
        out["entries"] = [_slim(e) for e in (info.get("entries") or []) if isinstance(e, dict)]
    return out


def _rss_mb() -> int | None:
    try:
        with open("/proc/self/status", encoding="ascii", errors="ignore") as fh:
            for line in fh:
                if line.startswith("VmRSS:"):
                    return round(int(line.split()[1]) / 1024)
    except (OSError, ValueError):
        pass
    return None


# ---------------------------------------------------------------------------------------------
# Sources
# ---------------------------------------------------------------------------------------------

class Sources:
    def __init__(self, cfg: Any, session: Any = None) -> None:
        self.cfg = cfg
        self.session = session
        mode = str(getattr(cfg, "source_mode", "") or os.environ.get("SOURCE_MODE", "") or "youtube").strip().lower()
        self.mode = mode if mode in VALID_MODES else "youtube"
        self._sem = asyncio.Semaphore(1)  # one yt-dlp job at a time keeps RAM/CPU low on small hosts
        self._yt_blocked_until = 0.0
        self._cookie_path = self._prepare_cookies() if self.mode == "youtube" else None
        if self.mode == "soundcloud":
            log.info("SOURCE_MODE=soundcloud: YouTube is disabled, using SoundCloud only.")

    def _cfg(self, name: str, default: Any) -> Any:
        value = getattr(self.cfg, name, default)
        return default if value is None else value

    # ------------------------------------------------------------------ lifecycle
    def close(self) -> _Closed:
        """Remove the temporary cookie file. Safe to call twice; works with or without ``await``."""
        path = self._cookie_path
        if path and os.path.exists(path):
            try:
                os.remove(path)
            except OSError:
                pass
        return _Closed()

    def _prepare_cookies(self) -> str | None:
        raw_b64 = str(self._cfg("yt_cookies_b64", ""))
        if not raw_b64:
            return None
        try:
            raw = base64.b64decode(raw_b64, validate=False)
            fd, path = tempfile.mkstemp(prefix="yt_cookies_", suffix=".txt")
            with os.fdopen(fd, "wb") as fh:
                fh.write(raw)
            os.chmod(path, stat.S_IRUSR | stat.S_IWUSR)
            self._cookie_path = path
            summary = self.cookie_summary()
            log.info(
                "Loaded YouTube cookies: %s cookies, %s expired, %s malformed lines, login cookies present: %s (values hidden).",
                summary.get("cookies"), summary.get("expired"), summary.get("malformed"),
                ", ".join(summary.get("auth_present", [])) or "NONE",
            )
            if not summary.get("auth_present"):
                log.warning("The cookie file has no login cookies: it was probably exported while logged out.")
            return path
        except Exception as exc:  # noqa: BLE001
            log.warning("YT_COOKIES_B64 could not be decoded (%s); continuing without cookies.", type(exc).__name__)
            return None

    # ------------------------------------------------------------------ YouTube circuit breaker
    @property
    def fallback_enabled(self) -> bool:
        return bool(self._cfg("soundcloud_fallback", True))

    def youtube_available(self) -> bool:
        return self.mode != "soundcloud" and time.monotonic() >= self._yt_blocked_until

    def _note_youtube_failure(self, exc: SourceError) -> None:
        if exc.kind == "blocked" and self.mode != "soundcloud":
            if self.youtube_available():
                log.warning("YouTube bot-check detected: pausing YouTube for %ds and using SoundCloud.", YT_BLOCK_COOLDOWN)
            self._yt_blocked_until = time.monotonic() + YT_BLOCK_COOLDOWN

    def _note_youtube_ok(self) -> None:
        self._yt_blocked_until = 0.0

    def _provider_order(self) -> list[str]:
        if self.mode == "soundcloud":
            return ["soundcloud"]
        if not self.youtube_available() and self.fallback_enabled:
            return ["soundcloud"]
        return ["youtube"] + (["soundcloud"] if self.fallback_enabled else [])

    # ------------------------------------------------------------------ yt-dlp plumbing
    def _opts(self, **extra: Any) -> dict[str, Any]:
        opts: dict[str, Any] = {
            "quiet": True,
            "no_warnings": True,
            "noprogress": True,
            "skip_download": True,
            "noplaylist": True,
            "format": "bestaudio[abr<=160]/bestaudio/best",
            "socket_timeout": 15,
            "retries": 2,
            "extractor_retries": 1,
            "source_address": "0.0.0.0",
            # low-footprint: never probe format URLs, never write side files, stream playlists lazily
            "check_formats": False,
            "lazy_playlist": True,
            "writesubtitles": False,
            "writeautomaticsub": False,
            "writethumbnail": False,
            "writeinfojson": False,
        }
        cookie_path = self._cookie_path
        if cookie_path and os.path.exists(cookie_path):
            opts["cookiefile"] = cookie_path
        proxy = self._cfg("yt_proxy", "")
        if proxy:
            opts["proxy"] = proxy
        clients = tuple(self._cfg("yt_player_clients", ()))
        if clients:
            opts["extractor_args"] = {"youtube": {"player_client": list(clients)}}
        opts.update(extra)
        return opts

    async def _extract(self, query: str, timeout: float = 45, **opts: Any) -> dict[str, Any]:
        """Run yt-dlp in a worker thread. Always returns a dict (possibly empty); raises ``SourceError`` on failure."""
        flat = bool(opts.get("extract_flat"))

        def work() -> dict[str, Any]:
            yt_dlp = _ydl_module()
            try:
                with yt_dlp.YoutubeDL(self._opts(**opts)) as ydl:
                    info = ydl.extract_info(query, download=False)
                    return _slim(ydl.sanitize_info(info)) if info else {}
            finally:
                if not flat:
                    gc.collect()

        async with self._sem:
            try:
                return await asyncio.wait_for(asyncio.to_thread(work), timeout=timeout) or {}
            except asyncio.TimeoutError:
                raise SourceError("The music source took too long to respond. Try again.", "other") from None
            except SourceError:
                raise
            except Exception as exc:  # noqa: BLE001 - yt-dlp raises many exception types
                log.warning("yt-dlp failed: %s", " ".join(_ANSI.sub("", str(exc)).split())[:500])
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

    def _track_from_info(self, info: dict[str, Any] | None, fallback_url: str = "", provider: str | None = None) -> Track | None:
        if not isinstance(info, dict) or not info:
            return None
        url = str(info.get("webpage_url") or info.get("url") or fallback_url or "")
        vid = str(info.get("id") or "")
        source = provider or self._source_of(info)
        if not url.startswith("http"):
            if source == "youtube" and vid:
                url = f"https://www.youtube.com/watch?v={vid}"
            else:
                return None
        thumb = info.get("thumbnail")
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
        query = re.sub(r"[\x00-\x1f]", " ", query or "").strip()[:200]
        if not query or provider not in SEARCH_PREFIX:
            return []
        try:
            info = await self._extract(f"{SEARCH_PREFIX[provider]}{limit}:{query}", extract_flat=True, noplaylist=False, timeout=40)
        except SourceError as exc:
            if provider == "youtube":
                self._note_youtube_failure(exc)
            raise
        if provider == "youtube":
            self._note_youtube_ok()
        tracks: list[Track] = []
        for entry in info.get("entries") or []:
            if not entry or entry.get("live_status") == "is_upcoming":
                continue
            track = self._track_from_info(entry, provider=provider)
            if track:
                tracks.append(track)
        return tracks

    async def search(self, query: str, limit: int = 8) -> list[Track]:
        """Search with automatic fallback. Always returns a list; raises ``SourceError`` only if every source failed."""
        first_error: SourceError | None = None
        any_ok = False
        for provider in self._provider_order():
            try:
                tracks = await self.search_provider(provider, query, limit)
            except SourceError as exc:
                first_error = first_error or exc
                log.info("search via %s failed (%s); trying the next source", provider, exc.kind)
                continue
            except Exception:  # noqa: BLE001 - never let a source bug crash /play
                log.exception("unexpected error while searching %s", provider)
                continue
            any_ok = True
            if tracks:
                return tracks
        if first_error is not None and not any_ok:
            raise first_error
        return []

    # ------------------------------------------------------------------ URL import
    async def _youtube_title(self, url: str) -> str | None:
        """Public oEmbed title of a YouTube link (no yt-dlp needed). Best effort."""
        if self.session is None:
            return None
        import aiohttp

        try:
            async with self.session.get(
                f"https://www.youtube.com/oembed?format=json&url={quote(url, safe='')}",
                timeout=aiohttp.ClientTimeout(total=8),
            ) as resp:
                if resp.status != 200:
                    return None
                data = await resp.json(content_type=None)
        except Exception as exc:  # noqa: BLE001
            log.info("YouTube oEmbed lookup failed: %s", type(exc).__name__)
            return None
        title = data.get("title") if isinstance(data, dict) else None
        return re.sub(r"[\x00-\x1f]", " ", str(title)).strip()[:150] if title else None

    @staticmethod
    def _title_parts(title: str) -> list[str]:
        """'Armadham | Aavesham | Sushin Shyam' -> ['Armadham', 'Aavesham', 'Sushin Shyam'] (song name first)."""
        parts = re.split(r"\s*[|｜]\s*|\s+[-–—]\s+", title or "")
        return [p.strip() for p in parts if p and p.strip()]

    @classmethod
    def _primary_title(cls, title: str) -> str:
        """Only the song-name part of a title. Movie / singer / composer names are shared by many different songs."""
        parts = cls._title_parts(title)
        first = re.split(r"[\(\[]", parts[0], maxsplit=1)[0] if parts else ""
        return clean_title(first) or clean_title(title)

    @classmethod
    def _ranked_matches(cls, title: str, duration: int | None, candidates: list[Track], limit: int = 3) -> list[Track]:
        """Candidates that are the SAME SONG, best first. Never includes a merely related song."""
        wanted = cls._primary_title(title)
        if not wanted:
            return []
        want_words = set(wanted.split())
        scored: list[tuple[float, Track]] = []
        for cand in candidates:
            got = cls._primary_title(cand.title)
            if not got:
                continue
            score = similarity(wanted, got)
            got_words = set(got.split())
            shorter, longer = (want_words, got_words) if len(want_words) <= len(got_words) else (got_words, want_words)
            # "armadham" vs "armadham aavesham": whole-word containment of a distinctive name counts as the same song
            if shorter <= longer and (len(shorter) >= 2 or any(len(w) >= 6 for w in shorter)):
                score = max(score, 0.85)
            if duration and cand.duration and abs(duration - cand.duration) > 0.25 * duration:
                score -= 0.3
            if score >= 0.75:
                scored.append((score, cand))
        scored.sort(key=lambda item: item[0], reverse=True)
        return [cand for _, cand in scored[:limit]]

    @classmethod
    def _best_match(cls, title: str, duration: int | None, candidates: list[Track]) -> Track | None:
        ranked = cls._ranked_matches(title, duration, candidates, 1)
        return ranked[0] if ranked else None

    async def _soundcloud_lookup_all(self, title: str, duration: int | None, limit: int = 3) -> list[Track]:
        """Find the same song on SoundCloud: search 'song + movie' first, then the song name alone."""
        parts = self._title_parts(title)
        queries = list(dict.fromkeys(q for q in (" ".join(parts[:2]), parts[0] if parts else title) if q))
        found: list[Track] = []
        for query in queries:
            try:
                candidates = await self.search_provider("soundcloud", query, 6)
            except SourceError:
                continue
            for match in self._ranked_matches(title, duration, candidates, limit):
                if all(match.uid != other.uid for other in found):
                    found.append(match)
            if len(found) >= limit:
                break
        return found[:limit]

    async def _soundcloud_lookup(self, title: str, duration: int | None) -> Track | None:
        found = await self._soundcloud_lookup_all(title, duration, 1)
        return found[0] if found else None

    async def _soundcloud_from_youtube_link(self, url: str) -> Track | None:
        title = await self._youtube_title(url)
        return await self._soundcloud_lookup(title, None) if title else None

    async def from_url(self, url: str) -> tuple[list[Track], str | None]:
        """Return ``(tracks, playlist_title)`` for a YouTube/SoundCloud/direct audio URL."""
        url = (url or "").strip()
        if not await is_public_url(url):
            raise SourceError("That link isn't allowed (it must be a public http/https URL).")
        is_yt = _is_youtube_url(url)
        if is_yt and self.mode == "soundcloud":
            raise SourceError("YouTube links are turned off (SoundCloud-only mode). Send the song name or a SoundCloud link.")
        if is_yt and not self.youtube_available() and self.fallback_enabled:
            alt = await self._soundcloud_from_youtube_link(url)
            if alt:
                return [alt], None
            raise SourceError("YouTube is temporarily blocked from this server and no SoundCloud match was found. Try the song name.", "blocked")

        wants_playlist = any(part in url for part in ("/playlist", "/sets/", "/albums"))
        try:
            if wants_playlist:
                info = await self._extract(
                    url, extract_flat="in_playlist", noplaylist=False,
                    playlistend=int(self._cfg("max_playlist_import", 100)), timeout=60,
                )
            else:
                info = await self._extract(url)
        except SourceError as exc:
            if is_yt:
                self._note_youtube_failure(exc)
                if exc.kind == "blocked" and self.fallback_enabled:
                    alt = await self._soundcloud_from_youtube_link(url)
                    if alt:
                        log.info("YouTube link blocked; matched a SoundCloud track instead.")
                        return [alt], None
            raise
        if is_yt:
            self._note_youtube_ok()

        if "entries" in info:
            tracks = [t for t in (self._track_from_info(e) for e in info.get("entries") or []) if t]
            if not tracks:
                raise SourceError("That playlist is empty or private.")
            return tracks[: int(self._cfg("max_playlist_import", 100))], str(info.get("title") or "Playlist")[:100]
        track = self._track_from_info(info, fallback_url=url)
        if not track:
            raise SourceError("Couldn't read that link.")
        if info.get("url"):
            self._fill_stream(track, info)
        return [track], None

    # ------------------------------------------------------------------ stream resolution
    def _fill_stream(self, track: Track, info: dict[str, Any]) -> None:
        stream = info.get("url")
        if not stream:
            raise SourceError("No playable audio stream was found for that track.")
        track.stream_url = str(stream)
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
            limit = int(self._cfg("max_track_seconds", 4 * 3600))
            if track.duration > limit:
                raise SourceError(f"That track is longer than the allowed limit ({limit // 3600} h).")
        if not track.thumbnail:
            track.thumbnail = info.get("thumbnail")
        self._fill_stream(track, info)
        if not await is_public_url(track.stream_url or ""):
            track.stream_url = None
            raise SourceError("The stream for that track points to a non-public address and was blocked.")
        return track

    async def resolve(self, track: Track) -> Track:
        """Make ``track.stream_url`` ready; switches to SoundCloud when YouTube is blocked or disabled."""
        if track.source == "youtube" and (self.mode == "soundcloud" or (not self.youtube_available() and self.fallback_enabled)):
            return await self._resolve_via_soundcloud(track)
        try:
            tr = await self._resolve_once(track)
            if track.source == "youtube":
                self._note_youtube_ok()
            return tr
        except SourceError as exc:
            if track.source == "youtube":
                self._note_youtube_failure(exc)
                if exc.kind in ("blocked", "unavailable") and self.fallback_enabled:
                    try:
                        return await self._resolve_via_soundcloud(track)
                    except SourceError as alt_exc:
                        if alt_exc.kind == "unavailable":  # e.g. every SoundCloud match is DRM-protected: say so
                            raise alt_exc from None
                        # otherwise (no match found...) the original error is the more informative one
            raise

    async def _resolve_via_soundcloud(self, track: Track) -> Track:
        matches = await self._soundcloud_lookup_all(track.title, track.duration)
        if not matches:
            raise SourceError(
                "YouTube isn't available from this server right now and I couldn't find the same song on SoundCloud.", "blocked"
            )
        original = (track.url, track.source, track.id)
        last_error: SourceError | None = None
        for alt in matches:
            track.url, track.source, track.id, track.stream_url = alt.url, "soundcloud", alt.id, None
            try:
                resolved = await self._resolve_once(track)
            except SourceError as exc:
                last_error = exc
                if exc.kind != "unavailable":  # e.g. DRM-protected upload: try the next match; other errors stop here
                    break
                continue
            log.info("Using SoundCloud instead of YouTube for %r", track.title)
            resolved.thumbnail = resolved.thumbnail or alt.thumbnail
            return resolved
        track.url, track.source, track.id = original
        track.stream_url = None
        raise last_error or SourceError("No playable SoundCloud match was found.", "blocked")

    async def _soundcloud_equivalent(self, track: Track) -> Track | None:
        return await self._soundcloud_lookup(track.title, track.duration)

    # ------------------------------------------------------------------ autoplay
    async def related(self, track: Track, exclude: set[str]) -> Track | None:
        """Best-effort 'what next' for autoplay (YouTube mix when available, otherwise an artist search)."""
        candidates: list[Track] = []
        try:
            if track.source == "youtube" and track.id and self.youtube_available():
                info = await self._extract(
                    f"https://www.youtube.com/watch?v={track.id}&list=RD{track.id}",
                    extract_flat="in_playlist", noplaylist=False, playlistend=15, timeout=40,
                )
                candidates = [t for t in (self._track_from_info(e, provider="youtube") for e in info.get("entries") or []) if t]
        except SourceError as exc:
            self._note_youtube_failure(exc)
        except Exception:  # noqa: BLE001
            log.exception("autoplay mix lookup failed")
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
        match = re.match(r"https?://open\.spotify\.com/(?:intl-[a-z]{2,5}/)?track/([A-Za-z0-9]{10,32})", (url or "").strip())
        if not match or self.session is None:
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

    # ------------------------------------------------------------------ diagnostics (never exposes secret values)
    def redact(self, text: str) -> str:
        secrets = getattr(self.cfg, "secrets", None)
        for secret in (secrets() if callable(secrets) else []):
            if len(secret) >= 6:
                text = text.replace(secret, "***")
        return text

    def cookie_summary(self) -> dict[str, Any]:
        path = self._cookie_path
        if not path:
            return {"loaded": False}
        now = time.time()
        total = bad = expired = 0
        names: set[str] = set()
        try:
            with open(path, encoding="utf-8", errors="replace") as fh:
                for line in fh:
                    line = line.strip()
                    if line.startswith("#HttpOnly_"):
                        line = line[len("#HttpOnly_"):]
                    if not line or line.startswith("#"):
                        continue
                    parts = line.split("\t")
                    if len(parts) != 7:
                        bad += 1
                        continue
                    total += 1
                    names.add(parts[5])
                    if parts[4].isdigit() and 0 < int(parts[4]) < now:
                        expired += 1
        except OSError:
            return {"loaded": False}
        return {
            "loaded": True, "cookies": total, "malformed": bad, "expired": expired,
            "auth_present": [n for n in AUTH_COOKIES if n in names],
            "auth_missing": [n for n in AUTH_COOKIES if n not in names],
        }

    async def diagnose(self, target: str, clients: list[str] | None = None) -> dict[str, Any]:
        """Runtime + extraction self-test used by ``/owner ytcheck``."""
        try:
            from yt_dlp.version import __version__ as ytdlp_version
        except Exception:  # noqa: BLE001
            ytdlp_version = "not installed"
        paused = max(0, int(self._yt_blocked_until - time.monotonic()))
        report: dict[str, Any] = {
            "yt_dlp": ytdlp_version,
            "js_runtime": [r for r in ("deno", "node", "bun", "qjs") if shutil.which(r)],
            "curl_cffi": importlib.util.find_spec("curl_cffi") is not None,
            "ffmpeg": shutil.which(str(self._cfg("ffmpeg_path", "ffmpeg"))) is not None,
            "cookies": self.cookie_summary(),
            "proxy": bool(self._cfg("yt_proxy", "")),
            "clients": clients or list(self._cfg("yt_player_clients", ())) or ["yt-dlp default"],
            "mode": self.mode,
            "youtube_paused_s": paused,
            "rss_mb": _rss_mb(),
        }
        extra: dict[str, Any] = {"extractor_args": {"youtube": {"player_client": clients}}} if clients else {}
        started = time.monotonic()
        try:
            info = await self._extract(target, timeout=60, **extra)
            if info.get("entries"):
                info = next((e for e in info["entries"] if e), {})
            stream = str(info.get("url") or "")
            host = urlparse(stream).hostname or "?"
            report.update(
                result="OK",
                title=str(info.get("title") or "?")[:80],
                format=f"{info.get('format_id', '?')} · {info.get('ext', '?')} · {info.get('acodec', '?')} · "
                       f"{info.get('abr', '?')} kbps · {info.get('protocol', '?')}",
                stream_host_ok=bool(stream) and await is_public_url(stream),
                stream_host=host if host.endswith("googlevideo.com") else "(other host)",
            )
            if _is_youtube_url(target):
                self._note_youtube_ok()
        except SourceError as exc:
            report.update(result="FAILED", kind=exc.kind, raw=self.redact(exc.raw or str(exc)))
        report["seconds"] = round(time.monotonic() - started, 1)
        return report
