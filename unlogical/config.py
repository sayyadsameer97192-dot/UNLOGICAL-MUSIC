"""Configuration loaded exclusively from environment variables (no secrets in code)."""
from __future__ import annotations

import logging
import os
from dataclasses import dataclass, field


def _str(name: str, default: str = "") -> str:
    return (os.environ.get(name) or default).strip()


def _int(name: str, default: int, minimum: int | None = None, maximum: int | None = None) -> int:
    raw = _str(name)
    try:
        value = int(raw) if raw else default
    except ValueError:
        raise SystemExit(f"Environment variable {name} must be a whole number (got {raw!r}).") from None
    if minimum is not None:
        value = max(minimum, value)
    if maximum is not None:
        value = min(maximum, value)
    return value


def _bool(name: str, default: bool) -> bool:
    raw = _str(name).lower()
    if not raw:
        return default
    return raw in ("1", "true", "yes", "on", "y")


def _id_set(name: str) -> frozenset[int]:
    ids: set[int] = set()
    for part in _str(name).replace(";", ",").split(","):
        part = part.strip()
        if part.isdigit():
            ids.add(int(part))
    return frozenset(ids)


@dataclass(frozen=True)
class Config:
    token: str = field(repr=False)
    owner_ids: frozenset[int]
    prefix: str
    enable_prefix_commands: bool
    owners_no_prefix: bool
    dev_guild_id: int | None
    sync_on_start: bool
    database_url: str = field(repr=False)
    sqlite_path: str
    port: int
    log_level: str
    default_volume: int
    max_queue: int
    max_playlist_import: int
    max_track_seconds: int
    idle_leave_seconds: int
    alone_leave_seconds: int
    np_refresh_seconds: int
    recovery_max_age: int
    ai_api_key: str = field(repr=False)
    ai_base_url: str
    ai_model: str
    yt_cookies_b64: str = field(repr=False)
    yt_proxy: str = field(repr=False)
    yt_player_clients: tuple[str, ...]
    soundcloud_fallback: bool
    source_mode: str
    ffmpeg_path: str

    @property
    def ai_enabled(self) -> bool:
        return bool(self.ai_api_key and self.ai_base_url and self.ai_model)

    @property
    def uses_postgres(self) -> bool:
        return self.database_url.startswith(("postgres://", "postgresql://"))

    def secrets(self) -> list[str]:
        """Values that must never appear in logs or messages."""
        return [s for s in (self.token, self.ai_api_key, self.yt_cookies_b64, self.yt_proxy, self.database_url) if s]


def load_config() -> Config:
    try:  # optional: .env for local development
        from dotenv import load_dotenv

        load_dotenv()
    except ImportError:  # pragma: no cover
        pass

    token = _str("DISCORD_TOKEN")
    if not token:
        raise SystemExit(
            "DISCORD_TOKEN is not set. Copy .env.example to .env (local) or set it in your host's "
            "environment variables (Render dashboard)."
        )

    dev_guild = _str("DEV_GUILD_ID")
    return Config(
        token=token,
        owner_ids=_id_set("OWNER_IDS"),
        prefix=_str("COMMAND_PREFIX", "u!")[:5] or "u!",
        enable_prefix_commands=_bool("ENABLE_PREFIX_COMMANDS", False),
        owners_no_prefix=_bool("OWNERS_NO_PREFIX", True),
        dev_guild_id=int(dev_guild) if dev_guild.isdigit() else None,
        sync_on_start=_bool("SYNC_COMMANDS_ON_START", True),
        database_url=_str("DATABASE_URL"),
        sqlite_path=_str("SQLITE_PATH", "data/unlogical.db"),
        port=_int("PORT", 10000, 1, 65535),
        log_level=_str("LOG_LEVEL", "INFO").upper(),
        default_volume=_int("DEFAULT_VOLUME", 60, 1, 200),
        max_queue=_int("MAX_QUEUE", 300, 10, 2000),
        max_playlist_import=_int("MAX_PLAYLIST_IMPORT", 100, 1, 500),
        max_track_seconds=_int("MAX_TRACK_SECONDS", 4 * 3600, 60),
        idle_leave_seconds=_int("IDLE_LEAVE_SECONDS", 300, 30),
        alone_leave_seconds=_int("ALONE_LEAVE_SECONDS", 120, 15),
        np_refresh_seconds=_int("NP_REFRESH_SECONDS", 60, 0),
        recovery_max_age=_int("RECOVERY_MAX_AGE_SECONDS", 6 * 3600, 60),
        ai_api_key=_str("AI_API_KEY"),
        ai_base_url=_str("AI_BASE_URL").rstrip("/"),
        ai_model=_str("AI_MODEL"),
        yt_cookies_b64=_str("YT_COOKIES_B64"),
        yt_proxy=_str("YT_PROXY"),
        yt_player_clients=tuple(c for c in (x.strip() for x in _str("YT_PLAYER_CLIENTS").split(",")) if c.replace("_", "").isalnum()),
        soundcloud_fallback=_bool("SOUNDCLOUD_FALLBACK", True),
        source_mode=_str("SOURCE_MODE", "youtube").lower() if _str("SOURCE_MODE", "youtube").lower() in ("youtube", "soundcloud") else "youtube",
        ffmpeg_path=_str("FFMPEG_PATH", "ffmpeg"),
    )


class RedactFilter(logging.Filter):
    """Scrub secrets from every log record before it is emitted."""

    def __init__(self, secrets: list[str]) -> None:
        super().__init__()
        self._secrets = sorted({s for s in secrets if len(s) >= 6}, key=len, reverse=True)

    def filter(self, record: logging.LogRecord) -> bool:
        if not self._secrets:
            return True
        try:
            message = record.getMessage()
        except Exception:  # noqa: BLE001 - never let logging crash the bot
            return True
        changed = False
        for secret in self._secrets:
            if secret in message:
                message = message.replace(secret, "***")
                changed = True
        if changed:
            record.msg = message
            record.args = ()
        return True
