import asyncio
import logging
from typing import Any

log = logging.getLogger("unlogical.sources")

class SourceError(Exception):
    def __init__(self, message: str, error_type: str = "other"):
        super().__init__(message)
        self.message = message
        self.error_type = error_type

def _ydl_module():
    import yt_dlp
    return yt_dlp

class Sources:
    def __init__(self, cfg: Any = None, cookie_path: str = None):
        self.cfg = cfg
        self._cookie_path = cookie_path
        self._sem = asyncio.Semaphore(5)

    def _opts(self, **extra: Any) -> dict[str, Any]:
        opts: dict[str, Any] = {
            "quiet": True,
            "no_warnings": True,
            "noprogress": True,
            "skip_download": True,
            "noplaylist": True,
            "format": "bestaudio",
            "socket_timeout": 15,
            "retries": 3,
            "extractor_retries": 2,
            "source_address": "0.0.0.0",
            "nocheckcertificate": True,
        }
        opts.update(extra)
        return opts

    async def _extract(self, query: str, timeout: float = 45, **opts: Any) -> dict[str, Any]:
        def work() -> dict[str, Any]:
            yt_dlp = _ydl_module()
            # Force SoundCloud search query if it looks like a general search term
            search_query = query
            if not query.startswith(("http://", "https://")):
                search_query = f"scsearch:{query}"
            
            current_opts = self._opts(**opts)
            with yt_dlp.YoutubeDL(current_opts) as ydl:
                try:
                    info = ydl.extract_info(search_query, download=False)
                    return ydl.sanitize_info(info) if info else {}
                except Exception as e:
                    # If direct scsearch or url fails, try forcing a soundcloud search anyway
                    if "scsearch" not in search_query:
                        alt_query = f"scsearch:{query}"
                        try:
                            info = ydl.extract_info(alt_query, download=False)
                            return ydl.sanitize_info(info) if info else {}
                        except Exception:
                            raise e
                    raise e

        async with self._sem:
            try:
                return await asyncio.wait_for(asyncio.to_thread(work), timeout=timeout)
            except asyncio.TimeoutError:
                raise SourceError("The music source took too long to respond. Try again.", "other") from None
            except Exception as exc:
                log.warning("Extractor failed: %s", str(exc)[:300].replace("\n", " "))
                return {}
