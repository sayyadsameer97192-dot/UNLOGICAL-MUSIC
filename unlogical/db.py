"""Persistence.

* SQLite (stdlib ``sqlite3`` in a worker thread) is the default. On Render's free tier the filesystem is
  ephemeral, so SQLite data disappears on every restart/redeploy.
* Set ``DATABASE_URL`` to a Postgres URL (Neon, Supabase, Render Postgres, ...) for data that survives restarts.

All SQL below is written in the common subset of both engines with ``?`` placeholders.
"""
from __future__ import annotations

import asyncio
import json
import logging
import os
import re
import sqlite3
import time
from typing import Any

from .models import Track

log = logging.getLogger("unlogical.db")

MAX_PLAYLISTS = 25
MAX_PLAYLIST_TRACKS = 200
MAX_FAVORITES = 200

SCHEMA = [
    "CREATE TABLE IF NOT EXISTS meta (key TEXT PRIMARY KEY, value TEXT NOT NULL)",
    """CREATE TABLE IF NOT EXISTS guild_settings (
        guild_id BIGINT PRIMARY KEY,
        dj_role_id BIGINT,
        dj_only INTEGER NOT NULL DEFAULT 0,
        vote_skip INTEGER NOT NULL DEFAULT 0,
        default_volume INTEGER NOT NULL DEFAULT 60,
        announce INTEGER NOT NULL DEFAULT 1,
        music_channel_id BIGINT,
        autoplay INTEGER NOT NULL DEFAULT 0,
        repeat_mode TEXT NOT NULL DEFAULT 'off',
        effects_json TEXT NOT NULL DEFAULT '{}',
        prefix TEXT,
        updated_at BIGINT NOT NULL DEFAULT 0
    )""",
    "CREATE TABLE IF NOT EXISTS playlists (id {pk}, owner_id BIGINT NOT NULL, name TEXT NOT NULL, created_at BIGINT NOT NULL, UNIQUE(owner_id, name))",
    "CREATE TABLE IF NOT EXISTS playlist_tracks (id {pk}, playlist_id BIGINT NOT NULL, pos INTEGER NOT NULL, track_json TEXT NOT NULL)",
    "CREATE INDEX IF NOT EXISTS idx_pt_playlist ON playlist_tracks(playlist_id, pos)",
    "CREATE TABLE IF NOT EXISTS favorites (id {pk}, user_id BIGINT NOT NULL, uid TEXT NOT NULL, track_json TEXT NOT NULL, added_at BIGINT NOT NULL, UNIQUE(user_id, uid))",
    "CREATE INDEX IF NOT EXISTS idx_fav_user ON favorites(user_id, id)",
    """CREATE TABLE IF NOT EXISTS history (
        id {pk}, guild_id BIGINT NOT NULL, user_id BIGINT NOT NULL, title TEXT NOT NULL, artist TEXT NOT NULL,
        url TEXT NOT NULL, duration INTEGER, played_at BIGINT NOT NULL)""",
    "CREATE INDEX IF NOT EXISTS idx_history_guild ON history(guild_id, id)",
    "CREATE INDEX IF NOT EXISTS idx_history_user ON history(user_id, id)",
    """CREATE TABLE IF NOT EXISTS queue_snapshots (
        guild_id BIGINT PRIMARY KEY, voice_channel_id BIGINT NOT NULL, text_channel_id BIGINT,
        data TEXT NOT NULL, updated_at BIGINT NOT NULL)""",
    "CREATE TABLE IF NOT EXISTS blacklist (target_id BIGINT PRIMARY KEY, kind TEXT NOT NULL, reason TEXT, added_at BIGINT NOT NULL)",
    "CREATE TABLE IF NOT EXISTS noprefix (user_id BIGINT PRIMARY KEY, added_at BIGINT NOT NULL)",
]


class Database:
    """Minimal async wrapper with the same interface for SQLite and Postgres."""

    def __init__(self, database_url: str, sqlite_path: str) -> None:
        self.postgres = database_url.startswith(("postgres://", "postgresql://"))
        self._url = database_url
        self._path = sqlite_path
        self._conn: sqlite3.Connection | None = None
        self._pool: Any = None
        self._lock = asyncio.Lock()

    @property
    def backend(self) -> str:
        return "postgres" if self.postgres else "sqlite"

    async def connect(self) -> None:
        if self.postgres:
            import asyncpg  # lazy: only needed when DATABASE_URL is set

            self._pool = await asyncpg.create_pool(self._url, min_size=1, max_size=3, command_timeout=30)
            pk = "BIGSERIAL PRIMARY KEY"
        else:
            if self._path != ":memory:":
                os.makedirs(os.path.dirname(os.path.abspath(self._path)), exist_ok=True)
            self._conn = sqlite3.connect(self._path, check_same_thread=False, isolation_level=None)
            self._conn.row_factory = sqlite3.Row
            self._conn.execute("PRAGMA journal_mode=WAL")
            self._conn.execute("PRAGMA foreign_keys=ON")
            pk = "INTEGER PRIMARY KEY AUTOINCREMENT"
        for stmt in SCHEMA:
            await self.execute(stmt.replace("{pk}", pk))
        await self._ensure_column("guild_settings", "prefix", "TEXT")  # databases created before this column existed
        await self.execute(
            "INSERT INTO meta(key, value) VALUES('schema_version', '2') ON CONFLICT(key) DO NOTHING"
        )
        log.info("Database ready (%s).", self.backend)

    async def _ensure_column(self, table: str, column: str, decl: str) -> None:
        """Tiny migration helper: add a column to an existing table when it is missing."""
        if self.postgres:
            await self.execute(f"ALTER TABLE {table} ADD COLUMN IF NOT EXISTS {column} {decl}")
            return
        columns = await self.fetchall(f"PRAGMA table_info({table})")
        if not any(c["name"] == column for c in columns):
            await self.execute(f"ALTER TABLE {table} ADD COLUMN {column} {decl}")

    async def close(self) -> None:
        if self._pool is not None:
            await self._pool.close()
            self._pool = None
        if self._conn is not None:
            conn, self._conn = self._conn, None
            await asyncio.to_thread(conn.close)

    # ---- backend plumbing -----------------------------------------------------
    @staticmethod
    def _pg_sql(sql: str) -> str:
        counter = iter(range(1, 1000))
        return re.sub(r"\?", lambda _: f"${next(counter)}", sql)

    def _sqlite_run(self, sql: str, params: tuple, mode: str) -> Any:
        assert self._conn is not None, "database is closed"
        cur = self._conn.execute(sql, params)
        if mode == "all":
            return [dict(r) for r in cur.fetchall()]
        if mode == "one":
            row = cur.fetchone()
            return dict(row) if row else None
        return None

    async def _run(self, sql: str, params: tuple, mode: str) -> Any:
        if self.postgres:
            assert self._pool is not None, "database is closed"
            query = self._pg_sql(sql)
            async with self._pool.acquire() as conn:
                if mode == "all":
                    return [dict(r) for r in await conn.fetch(query, *params)]
                if mode == "one":
                    row = await conn.fetchrow(query, *params)
                    return dict(row) if row else None
                await conn.execute(query, *params)
                return None
        async with self._lock:
            return await asyncio.to_thread(self._sqlite_run, sql, params, mode)

    async def execute(self, sql: str, *params: Any) -> None:
        await self._run(sql, params, "none")

    async def fetchone(self, sql: str, *params: Any) -> dict[str, Any] | None:
        return await self._run(sql, params, "one")

    async def fetchall(self, sql: str, *params: Any) -> list[dict[str, Any]]:
        return await self._run(sql, params, "all")


SETTING_COLUMNS = {
    "dj_role_id", "dj_only", "vote_skip", "default_volume", "announce", "music_channel_id",
    "autoplay", "repeat_mode", "effects_json", "prefix",
}


def default_settings(default_volume: int = 60) -> dict[str, Any]:
    return {
        "dj_role_id": None, "dj_only": 0, "vote_skip": 0, "default_volume": default_volume, "announce": 1,
        "music_channel_id": None, "autoplay": 0, "repeat_mode": "off", "effects_json": "{}", "prefix": None,
    }


class Store:
    """High-level persistence API used by the cogs and the player."""

    def __init__(self, db: Database, default_volume: int = 60) -> None:
        self.db = db
        self.default_volume = default_volume
        self._settings_cache: dict[int, dict[str, Any]] = {}
        self.blacklist: dict[int, str] = {}
        self.noprefix: set[int] = set()
        self._history_writes = 0

    async def init(self) -> None:
        rows = await self.db.fetchall("SELECT target_id, kind FROM blacklist")
        self.blacklist = {int(r["target_id"]): r["kind"] for r in rows}
        self.noprefix = {int(r["user_id"]) for r in await self.db.fetchall("SELECT user_id FROM noprefix")}

    # ---- guild settings -------------------------------------------------------
    async def get_settings(self, guild_id: int) -> dict[str, Any]:
        cached = self._settings_cache.get(guild_id)
        if cached is not None:
            return dict(cached)
        row = await self.db.fetchone("SELECT * FROM guild_settings WHERE guild_id = ?", guild_id)
        settings = default_settings(self.default_volume)
        if row:
            settings.update({k: row[k] for k in SETTING_COLUMNS if k in row})
        self._settings_cache[guild_id] = settings
        return dict(settings)

    async def update_settings(self, guild_id: int, **changes: Any) -> dict[str, Any]:
        bad = set(changes) - SETTING_COLUMNS
        if bad:
            raise ValueError(f"unknown settings: {', '.join(sorted(bad))}")
        await self.db.execute("INSERT INTO guild_settings(guild_id) VALUES(?) ON CONFLICT(guild_id) DO NOTHING", guild_id)
        if changes:
            assignments = ", ".join(f"{col} = ?" for col in changes)
            await self.db.execute(
                f"UPDATE guild_settings SET {assignments}, updated_at = ? WHERE guild_id = ?",
                *changes.values(), int(time.time()), guild_id,
            )
        self._settings_cache.pop(guild_id, None)
        return await self.get_settings(guild_id)

    async def reset_settings(self, guild_id: int) -> None:
        await self.db.execute("DELETE FROM guild_settings WHERE guild_id = ?", guild_id)
        self._settings_cache.pop(guild_id, None)

    async def forget_guild(self, guild_id: int) -> None:
        """Remove guild-scoped data when the bot is removed from a server."""
        await self.reset_settings(guild_id)
        await self.db.execute("DELETE FROM queue_snapshots WHERE guild_id = ?", guild_id)
        await self.db.execute("DELETE FROM history WHERE guild_id = ?", guild_id)

    # ---- playlists ------------------------------------------------------------
    async def list_playlists(self, user_id: int) -> list[dict[str, Any]]:
        return await self.db.fetchall(
            """SELECT p.id, p.name, p.created_at,
                      (SELECT COUNT(*) FROM playlist_tracks t WHERE t.playlist_id = p.id) AS tracks
               FROM playlists p WHERE p.owner_id = ? ORDER BY p.name""",
            user_id,
        )

    async def get_playlist(self, user_id: int, name: str) -> dict[str, Any] | None:
        return await self.db.fetchone(
            "SELECT id, name FROM playlists WHERE owner_id = ? AND LOWER(name) = LOWER(?)", user_id, name
        )

    async def create_playlist(self, user_id: int, name: str) -> None:
        if len(await self.list_playlists(user_id)) >= MAX_PLAYLISTS:
            raise ValueError(f"You can have at most {MAX_PLAYLISTS} playlists.")
        if await self.get_playlist(user_id, name):
            raise ValueError("You already have a playlist with that name.")
        await self.db.execute(
            "INSERT INTO playlists(owner_id, name, created_at) VALUES(?, ?, ?)", user_id, name, int(time.time())
        )

    async def delete_playlist(self, playlist_id: int) -> None:
        await self.db.execute("DELETE FROM playlist_tracks WHERE playlist_id = ?", playlist_id)
        await self.db.execute("DELETE FROM playlists WHERE id = ?", playlist_id)

    async def rename_playlist(self, user_id: int, playlist_id: int, new_name: str) -> None:
        if await self.get_playlist(user_id, new_name):
            raise ValueError("You already have a playlist with that name.")
        await self.db.execute("UPDATE playlists SET name = ? WHERE id = ?", new_name, playlist_id)

    async def playlist_tracks(self, playlist_id: int) -> list[Track]:
        rows = await self.db.fetchall(
            "SELECT track_json FROM playlist_tracks WHERE playlist_id = ? ORDER BY pos, id", playlist_id
        )
        return [Track.from_dict(json.loads(r["track_json"])) for r in rows]

    async def add_playlist_tracks(self, playlist_id: int, tracks: list[Track]) -> int:
        row = await self.db.fetchone(
            "SELECT COUNT(*) AS n, COALESCE(MAX(pos), -1) AS last FROM playlist_tracks WHERE playlist_id = ?", playlist_id
        )
        count, last = int(row["n"]), int(row["last"])  # type: ignore[index]
        room = max(0, MAX_PLAYLIST_TRACKS - count)
        added = 0
        for track in tracks[:room]:
            last += 1
            await self.db.execute(
                "INSERT INTO playlist_tracks(playlist_id, pos, track_json) VALUES(?, ?, ?)",
                playlist_id, last, json.dumps(track.to_dict(), ensure_ascii=False),
            )
            added += 1
        return added

    async def remove_playlist_track(self, playlist_id: int, index: int) -> bool:
        rows = await self.db.fetchall("SELECT id FROM playlist_tracks WHERE playlist_id = ? ORDER BY pos, id", playlist_id)
        if not 0 <= index < len(rows):
            return False
        await self.db.execute("DELETE FROM playlist_tracks WHERE id = ?", rows[index]["id"])
        return True

    # ---- favourites -----------------------------------------------------------
    async def list_favorites(self, user_id: int) -> list[Track]:
        rows = await self.db.fetchall("SELECT track_json FROM favorites WHERE user_id = ? ORDER BY id", user_id)
        return [Track.from_dict(json.loads(r["track_json"])) for r in rows]

    async def add_favorite(self, user_id: int, track: Track) -> bool:
        """Return False if it was already a favourite."""
        existing = await self.db.fetchone("SELECT id FROM favorites WHERE user_id = ? AND uid = ?", user_id, track.uid)
        if existing:
            return False
        count = await self.db.fetchone("SELECT COUNT(*) AS n FROM favorites WHERE user_id = ?", user_id)
        if int(count["n"]) >= MAX_FAVORITES:  # type: ignore[index]
            raise ValueError(f"You can keep at most {MAX_FAVORITES} favourites.")
        await self.db.execute(
            "INSERT INTO favorites(user_id, uid, track_json, added_at) VALUES(?, ?, ?, ?)",
            user_id, track.uid, json.dumps(track.to_dict(), ensure_ascii=False), int(time.time()),
        )
        return True

    async def remove_favorite(self, user_id: int, index: int) -> bool:
        rows = await self.db.fetchall("SELECT id FROM favorites WHERE user_id = ? ORDER BY id", user_id)
        if not 0 <= index < len(rows):
            return False
        await self.db.execute("DELETE FROM favorites WHERE id = ?", rows[index]["id"])
        return True

    # ---- history & stats ------------------------------------------------------
    async def add_history(self, guild_id: int, user_id: int, track: Track) -> None:
        await self.db.execute(
            "INSERT INTO history(guild_id, user_id, title, artist, url, duration, played_at) VALUES(?, ?, ?, ?, ?, ?, ?)",
            guild_id, user_id, track.title[:200], track.uploader[:100], track.url[:500], track.duration, int(time.time()),
        )
        self._history_writes += 1
        if self._history_writes % 100 == 0:  # keep the table bounded
            await self.db.execute(
                "DELETE FROM history WHERE guild_id = ? AND id NOT IN "
                "(SELECT id FROM history WHERE guild_id = ? ORDER BY id DESC LIMIT 1000)",
                guild_id, guild_id,
            )

    async def recent_history(self, guild_id: int, limit: int = 10) -> list[dict[str, Any]]:
        return await self.db.fetchall(
            "SELECT title, artist, url, user_id, played_at FROM history WHERE guild_id = ? ORDER BY id DESC LIMIT ?",
            guild_id, limit,
        )

    async def user_history(self, user_id: int, limit: int = 10) -> list[dict[str, Any]]:
        return await self.db.fetchall(
            "SELECT title, artist, url, guild_id, played_at FROM history WHERE user_id = ? ORDER BY id DESC LIMIT ?",
            user_id, limit,
        )

    async def user_stats(self, user_id: int) -> dict[str, Any]:
        totals = await self.db.fetchone(
            "SELECT COUNT(*) AS plays, COALESCE(SUM(duration), 0) AS seconds FROM history WHERE user_id = ?", user_id
        )
        artists = await self.db.fetchall(
            "SELECT artist, COUNT(*) AS n FROM history WHERE user_id = ? GROUP BY artist ORDER BY n DESC LIMIT 3", user_id
        )
        songs = await self.db.fetchall(
            "SELECT title, COUNT(*) AS n FROM history WHERE user_id = ? GROUP BY title ORDER BY n DESC LIMIT 3", user_id
        )
        fav = await self.db.fetchone("SELECT COUNT(*) AS n FROM favorites WHERE user_id = ?", user_id)
        pls = await self.db.fetchone("SELECT COUNT(*) AS n FROM playlists WHERE owner_id = ?", user_id)
        return {
            "plays": int(totals["plays"]), "seconds": int(totals["seconds"]),  # type: ignore[index]
            "top_artists": artists, "top_songs": songs,
            "favorites": int(fav["n"]), "playlists": int(pls["n"]),  # type: ignore[index]
        }

    async def guild_stats(self, guild_id: int) -> dict[str, Any]:
        totals = await self.db.fetchone(
            "SELECT COUNT(*) AS plays, COALESCE(SUM(duration), 0) AS seconds FROM history WHERE guild_id = ?", guild_id
        )
        return {"plays": int(totals["plays"]), "seconds": int(totals["seconds"])}  # type: ignore[index]

    # ---- queue snapshots ------------------------------------------------------
    async def save_snapshot(self, guild_id: int, voice_id: int, text_id: int | None, data: dict[str, Any]) -> None:
        await self.db.execute(
            """INSERT INTO queue_snapshots(guild_id, voice_channel_id, text_channel_id, data, updated_at)
               VALUES(?, ?, ?, ?, ?)
               ON CONFLICT(guild_id) DO UPDATE SET voice_channel_id = excluded.voice_channel_id,
                 text_channel_id = excluded.text_channel_id, data = excluded.data, updated_at = excluded.updated_at""",
            guild_id, voice_id, text_id, json.dumps(data, ensure_ascii=False), int(time.time()),
        )

    async def load_snapshots(self, max_age: int) -> list[dict[str, Any]]:
        rows = await self.db.fetchall(
            "SELECT guild_id, voice_channel_id, text_channel_id, data, updated_at FROM queue_snapshots WHERE updated_at >= ?",
            int(time.time()) - max_age,
        )
        out = []
        for row in rows:
            try:
                row["data"] = json.loads(row["data"])
                out.append(row)
            except json.JSONDecodeError:
                continue
        return out

    async def delete_snapshot(self, guild_id: int) -> None:
        await self.db.execute("DELETE FROM queue_snapshots WHERE guild_id = ?", guild_id)

    async def purge_old_snapshots(self, max_age: int) -> None:
        await self.db.execute("DELETE FROM queue_snapshots WHERE updated_at < ?", int(time.time()) - max_age)

    # ---- blacklist ------------------------------------------------------------
    async def add_blacklist(self, target_id: int, kind: str, reason: str | None) -> None:
        await self.db.execute(
            """INSERT INTO blacklist(target_id, kind, reason, added_at) VALUES(?, ?, ?, ?)
               ON CONFLICT(target_id) DO UPDATE SET kind = excluded.kind, reason = excluded.reason""",
            target_id, kind, reason, int(time.time()),
        )
        self.blacklist[target_id] = kind

    async def remove_blacklist(self, target_id: int) -> bool:
        existed = target_id in self.blacklist
        await self.db.execute("DELETE FROM blacklist WHERE target_id = ?", target_id)
        self.blacklist.pop(target_id, None)
        return existed

    # ---- no-prefix users -------------------------------------------------------
    async def add_noprefix(self, user_id: int) -> bool:
        """Return False if the user already had no-prefix access."""
        if user_id in self.noprefix:
            return False
        await self.db.execute(
            "INSERT INTO noprefix(user_id, added_at) VALUES(?, ?) ON CONFLICT(user_id) DO NOTHING", user_id, int(time.time())
        )
        self.noprefix.add(user_id)
        return True

    async def remove_noprefix(self, user_id: int) -> bool:
        existed = user_id in self.noprefix
        await self.db.execute("DELETE FROM noprefix WHERE user_id = ?", user_id)
        self.noprefix.discard(user_id)
        return existed
