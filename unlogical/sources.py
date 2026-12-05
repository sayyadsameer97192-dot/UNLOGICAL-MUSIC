# UNLOGICAL MUSIC - Pure SoundCloud Audio Extractor Source File
import asyncio
import logging
from typing import Any

log = logging.getLogger("unlogical.sources")

def _ydl_module():
    import yt_dlp
    return yt_dlp

class SourceError(Exception):
    def __init__(self, message: str, error_type: str = "other"):
        super().__init__(message)
        self.message = message
        self.error_type = error_type

class Sources:
    def __init__(self, cfg: Any = None):
        self.cfg = cfg
        self._cookie_path = None
        self._sem = asyncio.Semaphore(4)

    def _opts(self, **extra: Any) -> dict[str, Any]:
        return {
            "quiet": True,
            "no_warnings": True,
            "noprogress": True,
            "skip_download": True,
            "noplaylist": True,
            "format": "bestaudio",
            "socket_timeout": 15,
            "retries": 3,
            "extractor_retries": 2,
            "nocheckcertificate": True,
            **extra
        }

    async def _extract(self, query: str, timeout: float = 45, **opts: Any) -> dict[str, Any]:
        def work() -> dict[str, Any]:
            yt_dlp = _ydl_module()
            # Force SoundCloud search directly if a plain query is passed
            sc_query = query if query.startswith(("http://", "https://")) else f"scsearch:{query}"
            with yt_dlp.YoutubeDL(self._opts(**opts)) as ydl:
                info = ydl.extract_info(sc_query, download=False)
                return ydl.sanitize_info(info) if info else {}

        async with self._sem:
            try:
                return await asyncio.wait_for(asyncio.to_thread(work), timeout=timeout)
            except Exception as exc:
                log.warning("SoundCloud extraction failed: %s", str(exc))
                return {}

    async def search(self, query: str, **kwargs: Any) -> Any:
        # Dummy structure matching Resolved object expected by cogs/music.py
        data = await self._extract(query, **kwargs)
        tracks = []
        
        if data:
            if "entries" in data:
                entries = data["entries"]
            else:
                entries = [data]
                
            for entry in entries:
                if entry:
                    tracks.append(entry)
                    
        class Resolved:
            def __init__(self, tracks_list):
                self.tracks = tracks_list
                self.note = "Direct SoundCloud Stream"
                
        return Resolved(tracks)

    async def close(self) -> None:
        # Prevent AttributeError: 'Sources' object has no attribute 'close' in bot.py
        log.info("Closing SoundCloud Sources engine down safely.")
        await asyncio.sleep(0.1)
