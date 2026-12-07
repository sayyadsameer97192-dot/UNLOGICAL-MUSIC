"""Per-guild music player. One ``GuildPlayer`` per server => fully isolated queues and settings."""
from __future__ import annotations

import asyncio
import logging
import math
import random
import time
from collections import deque
from typing import TYPE_CHECKING, Any

import discord

from . import theme
from .audio import EffectState, build_ffmpeg_options
from .models import Track
from .permissions import can_control, humans_in_channel, is_dj
from .utils import UserFacingError

if TYPE_CHECKING:  # pragma: no cover
    from bot import UnlogicalBot

log = logging.getLogger("unlogical.player")

FRAME_SECONDS = 0.02  # discord.py reads 20 ms PCM frames
HISTORY_LIMIT = 50
PAUSED_LEAVE_SECONDS = 30 * 60


class PositionedSource(discord.PCMVolumeTransformer):
    """PCM source that counts delivered frames so the playback position is exact (also while paused)."""

    def __init__(self, original: discord.AudioSource, volume: float, start: float, tempo: float) -> None:
        super().__init__(original, volume)
        self.frames = 0
        self.start = start
        self.tempo = tempo

    def read(self) -> bytes:
        data = super().read()
        if data:
            self.frames += 1
        return data

    @property
    def position(self) -> float:
        return self.start + self.frames * FRAME_SECONDS * self.tempo


class GuildPlayer:
    def __init__(self, bot: "UnlogicalBot", guild_id: int) -> None:
        self.bot = bot
        self.guild_id = guild_id
        self.queue: deque[Track] = deque()
        self.history: list[Track] = []
        self.current: Track | None = None
        self.repeat = "off"  # off | track | queue
        self.autoplay = False
        self.volume = bot.cfg.default_volume
        self.effects = EffectState()
        self.applied: EffectState | None = None  # effects of the *live* ffmpeg source
        self.text_channel_id: int | None = None
        self.np_message: discord.Message | None = None
        self.np_view: Any = None
        self.closing = False

        self._source: PositionedSource | None = None
        self._gen = 0
        self._lock = asyncio.Lock()
        self._votes: set[int] = set()
        self._paused = False
        self._retries = 0
        self._autoplay_seen: set[str] = set()
        self._task: asyncio.Task | None = None
        self._dirty = False
        self._last_flush = 0.0
        self._last_np = 0.0
        self._np_task: asyncio.Task | None = None
        self._idle_since: float | None = time.monotonic()
        self._alone_since: float | None = None
        self._disc_since: float | None = None
        self._paused_since: float | None = None

    # ------------------------------------------------------------------ basics
    @property
    def guild(self) -> discord.Guild | None:
        return self.bot.get_guild(self.guild_id)

    @property
    def voice(self) -> discord.VoiceClient | None:
        guild = self.guild
        vc = guild.voice_client if guild else None
        return vc if isinstance(vc, discord.VoiceClient) else None

    def is_connected(self) -> bool:
        vc = self.voice
        return bool(vc and vc.is_connected())

    def is_paused(self) -> bool:
        return self._paused

    def position(self) -> float:
        if not self._source:
            return 0.0
        pos = self._source.position
        if self.current and self.current.duration:
            pos = min(pos, float(self.current.duration))
        return pos

    def applied_labels(self) -> list[str]:
        """Effects that are really part of the running FFmpeg chain (empty if nothing is playing)."""
        return self.applied.active_labels() if self.applied else []

    def text_channel(self) -> Any:
        guild = self.guild
        if guild is None or self.text_channel_id is None:
            return None
        return guild.get_channel_or_thread(self.text_channel_id)

    async def load_settings(self) -> dict[str, Any]:
        settings = await self.bot.store.get_settings(self.guild_id)
        self.volume = int(settings["default_volume"])
        self.repeat = settings["repeat_mode"] if settings["repeat_mode"] in ("off", "track", "queue") else "off"
        self.autoplay = bool(settings["autoplay"])
        self.effects = EffectState.from_json(settings["effects_json"])
        return settings

    def _mark_dirty(self) -> None:
        self._dirty = True

    # ------------------------------------------------------------------ connection
    async def connect(self, channel: discord.VoiceChannel | discord.StageChannel) -> None:
        vc = self.voice
        try:
            if vc is not None and not vc.is_connected():
                await vc.disconnect(force=True)
                vc = None
            if vc is None:
                await channel.connect(self_deaf=True, timeout=30.0, reconnect=True)
            elif vc.channel != channel:
                await vc.move_to(channel)
        except asyncio.TimeoutError:
            raise UserFacingError(
                "Timed out joining the voice channel. Check my Connect/Speak permissions and try again."
            ) from None
        except discord.ClientException as exc:
            raise UserFacingError(f"Couldn't join voice: {exc}") from None
        except discord.Forbidden:
            raise UserFacingError("I don't have permission to join that voice channel.") from None
        if self._task is None or self._task.done():
            self._task = asyncio.create_task(self._maintenance(), name=f"player-{self.guild_id}")
        self._idle_since = time.monotonic()

    # ------------------------------------------------------------------ low-level playback
    async def _play_current(self, position: float = 0.0) -> None:
        """(Re)start ``self.current`` at ``position`` with the current effects. Caller holds the lock."""
        vc = self.voice
        track = self.current
        if vc is None or not vc.is_connected():
            raise UserFacingError("I'm not connected to a voice channel.")
        if track is None:
            raise UserFacingError("Nothing to play.")
        await self.bot.sources.resolve(track)
        state = self.effects.copy()
        before, options = build_ffmpeg_options(state.chain(), position, track.http_headers)
        try:
            raw = discord.FFmpegPCMAudio(
                track.stream_url, executable=self.bot.cfg.ffmpeg_path, before_options=before, options=options
            )
        except (discord.ClientException, OSError):
            raise UserFacingError("FFmpeg is not available on this host, so audio can't be played.") from None
        source = PositionedSource(raw, self.volume / 100, position, state.tempo_factor())

        self._gen += 1
        gen = self._gen
        if vc.is_playing() or vc.is_paused():
            vc.stop()
        self._source, self.applied = source, state
        # lighter on a weak CPU: no in-band FEC, 96 kbps stereo is plenty for music.
        # (discord.py requires 0 < expected_packet_loss <= 1, even when FEC is off.)
        try:
            vc.play(source, after=lambda err, g=gen: self._after(g, err), bitrate=96, fec=False,
                    expected_packet_loss=0.01, signal_type="music")
        except Exception:
            source.cleanup()  # never leave an orphan ffmpeg process behind
            self._source, self.applied = None, None
            raise
        self._paused, self._paused_since, self._idle_since = False, None, None
        self._mark_dirty()

    def _after(self, gen: int, error: Exception | None) -> None:
        """Runs in the voice thread: hand over to the event loop."""
        try:
            self.bot.loop.call_soon_threadsafe(self._schedule_end, gen, error)
        except RuntimeError:  # loop already closed during shutdown
            pass

    def _schedule_end(self, gen: int, error: Exception | None) -> None:
        if gen == self._gen and not self.closing:
            self.bot.spawn(self._on_end(gen, error), name=f"track-end-{self.guild_id}")

    async def _on_end(self, gen: int, error: Exception | None) -> None:
        async with self._lock:
            if gen != self._gen or self.closing:
                return
            track, source = self.current, self._source
            if error:
                log.warning("[%s] playback error: %s", self.guild_id, error)
            if track and source:
                pos = source.position
                ended_early = bool(error) or (
                    track.duration is not None and pos < track.duration - 6
                ) or (track.is_live and self._retries < 2)
                if ended_early and self._retries < 2:
                    self._retries += 1
                    track.stream_url = None  # force a fresh stream URL (they expire)
                    try:
                        await self._play_current(pos)
                        return
                    except UserFacingError as exc:
                        log.info("[%s] resume after early end failed: %s", self.guild_id, exc)
            await self._advance_locked(skipped=False)

    async def _advance_locked(self, *, skipped: bool) -> None:
        """Pick and start the next track. Caller must hold ``self._lock``."""
        finished, source = self.current, self._source
        played = source.position if source else 0.0
        self._source, self.applied = None, None
        self._votes.clear()
        if finished:
            self._record_history(finished, played)

        nxt: Track | None = None
        if finished and self.repeat == "track" and not skipped:
            nxt = finished
        else:
            if finished:
                self.history.append(finished)
                del self.history[:-HISTORY_LIMIT]
                if self.repeat == "queue":
                    self.queue.append(finished)
            if self.queue:
                nxt = self.queue.popleft()
            elif self.autoplay and finished:
                nxt = await self._autoplay_pick(finished)

        failures = 0
        while nxt is not None:
            self.current = nxt
            self._retries = 0
            try:
                await self._play_current(0.0)
                self._mark_dirty()
                await self._announce(new=True)
                return
            except UserFacingError as exc:
                await self._notify(f"Skipped **{theme.md_escape(nxt.title)}** — {exc}")
            except Exception:  # noqa: BLE001 - one bad track must never kill the queue
                log.exception("[%s] unexpected error starting %r", self.guild_id, nxt.title)
                await self._notify(f"Skipped **{theme.md_escape(nxt.title)}** — unexpected playback error.")
            failures += 1
            nxt = self.queue.popleft() if self.queue and failures < 6 else None

        self.current = None
        self._idle_since = time.monotonic()
        self._mark_dirty()
        await self._announce_end("Queue finished. Add more with `/play`.")

    async def _autoplay_pick(self, finished: Track) -> Track | None:
        seen = self._autoplay_seen | {t.uid for t in self.queue} | {t.uid for t in self.history[-20:]}
        try:
            pick = await self.bot.sources.related(finished, seen)
        except Exception:  # noqa: BLE001
            log.exception("[%s] autoplay lookup failed", self.guild_id)
            return None
        if pick:
            pick.autoplayed, pick.requester_id, pick.requester_name = True, 0, "Autoplay"
            self._autoplay_seen.add(pick.uid)
            if len(self._autoplay_seen) > 200:
                self._autoplay_seen = set(list(self._autoplay_seen)[-100:])
        return pick

    def _record_history(self, track: Track, played: float) -> None:
        threshold = min(30.0, (track.duration or 30) * 0.5)
        if played >= threshold:
            self.bot.spawn(self.bot.store.add_history(self.guild_id, track.requester_id, track), name="history")

    # ------------------------------------------------------------------ public controls
    async def enqueue(self, tracks: list[Track], *, front: bool = False) -> tuple[int, int]:
        """Add tracks. Returns ``(position, added)``: the 1-based queue position of the first added track
        (0 if it starts immediately) and how many fit under the queue limit."""
        async with self._lock:
            room = self.bot.cfg.max_queue - len(self.queue)
            if room <= 0:
                raise UserFacingError(f"The queue is full ({self.bot.cfg.max_queue} tracks).")
            tracks = tracks[:room]
            added = len(tracks)
            start_now = self.current is None
            position = 1 if front else len(self.queue) + 1
            if front:
                self.queue.extendleft(reversed(tracks))
            else:
                self.queue.extend(tracks)
            self._mark_dirty()
            if start_now:
                await self._advance_locked(skipped=True)
                return 0, added
            await self.refresh_np()
            return position, added

    async def skip(self, to: int | None = None) -> Track:
        async with self._lock:
            if self.current is None:
                raise UserFacingError("Nothing is playing.")
            if to is not None:
                if not 1 <= to <= len(self.queue):
                    raise UserFacingError(f"Position must be between 1 and {len(self.queue)}.")
                for _ in range(to - 1):
                    self.history.append(self.queue.popleft())
            skipped = self.current
            self._gen += 1
            vc = self.voice
            if vc:
                vc.stop()
            await self._advance_locked(skipped=True)
            return skipped

    async def stop(self) -> None:
        async with self._lock:
            finished, source = self.current, self._source
            if finished and source:
                self._record_history(finished, source.position)
            self.queue.clear()
            self.current, self._source, self.applied = None, None, None
            self._gen += 1
            vc = self.voice
            if vc:
                vc.stop()
            self._paused = False
            self._idle_since = time.monotonic()
            self._mark_dirty()
            await self._announce_end("Playback stopped and queue cleared.")

    async def pause(self) -> None:
        vc = self.voice
        if not self.current or vc is None or not vc.is_playing():
            raise UserFacingError("Nothing is playing right now.")
        vc.pause()
        self._paused, self._paused_since = True, time.monotonic()
        await self.refresh_np()

    async def resume(self) -> None:
        vc = self.voice
        if not self.current or vc is None or not vc.is_paused():
            raise UserFacingError("Nothing is paused.")
        vc.resume()
        self._paused, self._paused_since = False, None
        await self.refresh_np()

    async def seek(self, seconds: float) -> float:
        async with self._lock:
            track = self.current
            if track is None:
                raise UserFacingError("Nothing is playing.")
            if track.is_live or not track.duration:
                raise UserFacingError("Can't seek in a live stream.")
            target = max(0.0, min(float(seconds), track.duration - 1.0))
            was_paused = self._paused
            self._retries = 0
            await self._play_current(target)
            if was_paused and self.voice:
                self.voice.pause()
                self._paused, self._paused_since = True, time.monotonic()
            await self.refresh_np()
            return target

    async def previous(self) -> Track | None:
        async with self._lock:
            if self.current is None and not self.history:
                raise UserFacingError("There's no previous track.")
            if self.current is not None and (self.position() > 5 or not self.history):
                await self._play_current(0.0)  # restart the current track
                await self.refresh_np()
                return self.current
            prev = self.history.pop()
            if self.current is not None:
                self.queue.appendleft(self.current)
            self.current = prev
            self._retries = 0
            await self._play_current(0.0)
            self._mark_dirty()
            await self._announce(new=True)
            return prev

    async def apply_effects(self, state: EffectState) -> bool:
        """Store new effects and re-start the stream at the same position so they really apply.

        Returns True when the live stream was re-created with the new chain.
        """
        self.effects = state
        await self.bot.store.update_settings(self.guild_id, effects_json=state.to_json())
        async with self._lock:
            if self.current is None or self._source is None or not self.is_connected():
                return False
            if self.current.is_live:
                position, was_paused = 0.0, self._paused
            else:
                position, was_paused = self.position(), self._paused
            await self._play_current(position)
            if was_paused and self.voice:
                self.voice.pause()
                self._paused, self._paused_since = True, time.monotonic()
        await self.refresh_np()
        return True

    async def set_volume(self, percent: int) -> None:
        self.volume = max(0, min(200, int(percent)))
        if self._source:
            self._source.volume = self.volume / 100
        await self.bot.store.update_settings(self.guild_id, default_volume=max(1, self.volume))
        await self.refresh_np()

    async def set_repeat(self, mode: str) -> None:
        if mode not in ("off", "track", "queue"):
            raise UserFacingError("Loop mode must be off, track or queue.")
        self.repeat = mode
        await self.bot.store.update_settings(self.guild_id, repeat_mode=mode)
        self._mark_dirty()
        await self.refresh_np()

    async def set_autoplay(self, enabled: bool) -> None:
        self.autoplay = enabled
        await self.bot.store.update_settings(self.guild_id, autoplay=int(enabled))
        self._mark_dirty()
        await self.refresh_np()

    def shuffle(self) -> int:
        items = list(self.queue)
        random.shuffle(items)
        self.queue = deque(items)
        self._mark_dirty()
        return len(items)

    def clear(self) -> int:
        count = len(self.queue)
        self.queue.clear()
        self._mark_dirty()
        return count

    def remove(self, index: int) -> Track:
        if not 1 <= index <= len(self.queue):
            raise UserFacingError(f"Position must be between 1 and {len(self.queue)}.")
        items = list(self.queue)
        removed = items.pop(index - 1)
        self.queue = deque(items)
        self._mark_dirty()
        return removed

    def move(self, src: int, dst: int) -> Track:
        size = len(self.queue)
        if not (1 <= src <= size and 1 <= dst <= size):
            raise UserFacingError(f"Positions must be between 1 and {size}.")
        items = list(self.queue)
        track = items.pop(src - 1)
        items.insert(dst - 1, track)
        self.queue = deque(items)
        self._mark_dirty()
        return track

    async def request_skip(self, member: discord.Member, settings: dict[str, Any]) -> str:
        """Skip honouring DJ-only and vote-skip settings. Returns a message for the user."""
        vc = self.voice
        channel = vc.channel if vc else None
        humans = humans_in_channel(channel) if channel else []
        track = self.current
        if track is None:
            raise UserFacingError("Nothing is playing.")
        privileged = is_dj(member, settings) or track.requester_id == member.id or len(humans) <= 1
        if privileged or (not settings.get("vote_skip") and can_control(member, settings, channel)):
            skipped = await self.skip()
            return f"Skipped **{theme.md_escape(skipped.title)}**."
        if not settings.get("vote_skip"):
            raise UserFacingError("DJ-only mode is on: only DJs can skip.")
        self._votes.add(member.id)
        needed = math.ceil(len(humans) / 2)
        if len(self._votes) >= needed:
            skipped = await self.skip()
            return f"Vote passed — skipped **{theme.md_escape(skipped.title)}**."
        return f"Vote registered ({len(self._votes)}/{needed} needed to skip)."

    # ------------------------------------------------------------------ Now Playing panel
    async def _announce(self, *, new: bool) -> None:
        settings = await self.bot.store.get_settings(self.guild_id)
        if new and not settings.get("announce", 1):
            await self.refresh_np()
            return
        await self.update_np(new=new)

    async def update_np(self, *, new: bool = False) -> None:
        from .views import NowPlayingView  # local import: views import the player module types

        channel = self.text_channel()
        if channel is None or self.current is None:
            return
        embed = theme.now_playing_embed(self)
        old = self.np_message
        if new or old is None:
            view = NowPlayingView(self.bot, self)
            try:
                message = await channel.send(embed=embed, view=view)
            except (discord.Forbidden, discord.HTTPException) as exc:
                log.debug("[%s] can't post Now Playing: %s", self.guild_id, exc)
                return
            self.np_message, self.np_view = message, view
            self._last_np = time.monotonic()
            if old is not None:
                self.bot.spawn(self._silent_delete(old), name="np-delete")
        else:
            if self.np_view is not None:
                self.np_view.sync()
            try:
                await old.edit(embed=embed, view=self.np_view)
                self._last_np = time.monotonic()
            except discord.NotFound:
                self.np_message = None
                await self.update_np(new=True)
            except discord.HTTPException as exc:
                log.debug("[%s] can't edit Now Playing: %s", self.guild_id, exc)

    async def refresh_np(self) -> None:
        """Edit the Now Playing panel, at most once every 2 s (Discord rate-limits message edits)."""
        if self.np_message is None or self.current is None:
            return
        wait = 2.0 - (time.monotonic() - self._last_np)
        if wait > 0:
            if self._np_task is None or self._np_task.done():
                self._np_task = self.bot.spawn(self._delayed_np(wait), name=f"np-refresh-{self.guild_id}")
            return
        await self.update_np(new=False)

    async def _delayed_np(self, delay: float) -> None:
        await asyncio.sleep(delay)
        if not self.closing and self.np_message is not None and self.current is not None:
            await self.update_np(new=False)

    async def _announce_end(self, text: str) -> None:
        old, self.np_message, view, self.np_view = self.np_message, None, self.np_view, None
        if view is not None:
            view.stop()
        if old is not None:
            try:
                await old.edit(embed=theme.embed("◈ STANDBY", text, theme.C_ACCENT), view=None)
            except discord.HTTPException:
                pass

    async def _notify(self, text: str) -> None:
        channel = self.text_channel()
        if channel is None:
            return
        try:
            await channel.send(embed=theme.warn(text))
        except (discord.Forbidden, discord.HTTPException):
            pass

    @staticmethod
    async def _silent_delete(message: discord.Message) -> None:
        try:
            await message.delete()
        except discord.HTTPException:
            pass

    # ------------------------------------------------------------------ snapshots / recovery
    def snapshot_data(self) -> dict[str, Any]:
        return {
            "current": self.current.to_dict() if self.current else None,
            "position": round(self.position(), 1),
            "queue": [t.to_dict() for t in list(self.queue)[:100]],
            "history": [t.to_dict() for t in self.history[-10:]],
            "repeat": self.repeat,
            "autoplay": self.autoplay,
        }

    async def flush_snapshot(self) -> None:
        vc = self.voice
        if vc is None or vc.channel is None:
            return
        self._dirty = False
        self._last_flush = time.monotonic()
        if self.current is None and not self.queue:
            await self.bot.store.delete_snapshot(self.guild_id)
            return
        await self.bot.store.save_snapshot(self.guild_id, vc.channel.id, self.text_channel_id, self.snapshot_data())

    async def restore(self, data: dict[str, Any]) -> None:
        async with self._lock:
            self.history = [Track.from_dict(d) for d in data.get("history", [])]
            self.queue = deque(Track.from_dict(d) for d in data.get("queue", []))
            if data.get("repeat") in ("off", "track", "queue"):
                self.repeat = data["repeat"]
            self.autoplay = bool(data.get("autoplay", self.autoplay))
            current = data.get("current")
            if current:
                self.current = Track.from_dict(current)
                position = float(data.get("position") or 0.0)
                try:
                    await self._play_current(position if not self.current.is_live else 0.0)
                    await self._announce(new=True)
                    return
                except UserFacingError as exc:
                    log.info("[%s] could not resume saved track: %s", self.guild_id, exc)
                    self.current = None
            await self._advance_locked(skipped=True)

    # ------------------------------------------------------------------ maintenance & cleanup
    async def _maintenance(self) -> None:
        cfg = self.bot.cfg
        try:
            while not self.closing:
                await asyncio.sleep(5)
                now = time.monotonic()
                vc = self.voice
                if vc is None or not vc.is_connected():
                    self._disc_since = self._disc_since or now
                    if now - self._disc_since > 60:
                        await self.destroy("The voice connection was lost.")
                        return
                    continue
                self._disc_since = None

                if humans_in_channel(vc.channel):
                    self._alone_since = None
                else:
                    self._alone_since = self._alone_since or now
                    if now - self._alone_since > cfg.alone_leave_seconds:
                        await self.destroy("Everyone left the voice channel, so I left too.")
                        return

                if self.current is None and not self.queue:
                    self._idle_since = self._idle_since or now
                    if now - self._idle_since > cfg.idle_leave_seconds:
                        await self.destroy("Left the voice channel after being idle.")
                        return
                elif self._paused and self._paused_since and now - self._paused_since > PAUSED_LEAVE_SECONDS:
                    await self.destroy("Left the voice channel after being paused for a long time.")
                    return

                if self._dirty and now - self._last_flush > 10:
                    await self.flush_snapshot()
                if (
                    cfg.np_refresh_seconds
                    and self.current
                    and not self._paused
                    and now - self._last_np > cfg.np_refresh_seconds
                ):
                    await self.refresh_np()
        except asyncio.CancelledError:
            raise
        except Exception:  # noqa: BLE001
            log.exception("[%s] maintenance loop crashed", self.guild_id)

    async def destroy(self, reason: str | None = None, *, keep_snapshot: bool = False) -> None:
        """Stop playback, leave voice and forget this player (safe to call more than once)."""
        if self.closing:
            return
        self.closing = True
        if keep_snapshot:
            try:
                await self.flush_snapshot()
            except Exception:  # noqa: BLE001
                log.exception("[%s] failed to save snapshot", self.guild_id)
        if self._task and self._task is not asyncio.current_task():
            self._task.cancel()
        if self._np_task and self._np_task is not asyncio.current_task():
            self._np_task.cancel()
        self._gen += 1
        vc = self.voice
        if vc is not None:
            try:
                vc.stop()
                await vc.disconnect(force=True)
            except Exception:  # noqa: BLE001
                log.debug("[%s] error while disconnecting", self.guild_id, exc_info=True)
        if self.np_view is not None:
            self.np_view.stop()
        if self.np_message is not None:
            try:
                await self.np_message.edit(
                    embed=theme.embed("◈ SESSION ENDED", reason or "Disconnected.", theme.C_ACCENT), view=None
                )
            except discord.HTTPException:
                pass
        elif reason:
            await self._notify(reason)
        if not keep_snapshot:
            try:
                await self.bot.store.delete_snapshot(self.guild_id)
            except Exception:  # noqa: BLE001
                log.debug("[%s] couldn't delete snapshot", self.guild_id, exc_info=True)
        self.bot.players.remove(self.guild_id)


class PlayerManager:
    def __init__(self, bot: "UnlogicalBot") -> None:
        self.bot = bot
        self._players: dict[int, GuildPlayer] = {}

    def get(self, guild_id: int) -> GuildPlayer | None:
        player = self._players.get(guild_id)
        return player if player and not player.closing else None

    async def get_or_create(self, guild: discord.Guild) -> GuildPlayer:
        player = self.get(guild.id)
        if player is None:
            player = GuildPlayer(self.bot, guild.id)
            await player.load_settings()
            self._players[guild.id] = player
        return player

    def remove(self, guild_id: int) -> None:
        self._players.pop(guild_id, None)

    async def destroy_guild(self, guild_id: int, reason: str | None = None) -> None:
        """Tear down a guild's session (also drops a stray voice connection that has no player)."""
        player = self.get(guild_id)
        if player is not None:
            await player.destroy(reason)
            return
        guild = self.bot.get_guild(guild_id)
        if guild is not None and guild.voice_client is not None:
            try:
                await guild.voice_client.disconnect(force=True)
            except Exception:  # noqa: BLE001
                log.debug("[%s] error while disconnecting stray voice client", guild_id, exc_info=True)

    def __len__(self) -> int:
        return len(self._players)

    def playing_count(self) -> int:
        return sum(1 for p in self._players.values() if p.current is not None)

    async def shutdown(self) -> None:
        """Save every queue and leave voice (used on SIGTERM / redeploy)."""
        players = list(self._players.values())
        await asyncio.gather(*(p.destroy(keep_snapshot=True) for p in players), return_exceptions=True)

    async def recover_all(self) -> int:
        """Re-join voice channels and restore queues saved before a restart (best effort)."""
        cfg = self.bot.cfg
        await self.bot.store.purge_old_snapshots(cfg.recovery_max_age)
        recovered = 0
        for snap in await self.bot.store.load_snapshots(cfg.recovery_max_age):
            guild_id = int(snap["guild_id"])
            guild = self.bot.get_guild(guild_id)
            channel = guild.get_channel(int(snap["voice_channel_id"])) if guild else None
            if guild is None or not isinstance(channel, (discord.VoiceChannel, discord.StageChannel)):
                await self.bot.store.delete_snapshot(guild_id)
                continue
            perms = channel.permissions_for(guild.me)
            if not humans_in_channel(channel) or not (perms.connect and perms.speak):
                await self.bot.store.delete_snapshot(guild_id)
                continue
            player = await self.get_or_create(guild)
            player.text_channel_id = int(snap["text_channel_id"]) if snap.get("text_channel_id") else None
            try:
                await player.connect(channel)
                await player.restore(snap["data"])
                await player._notify("♻ Restored the queue after a restart.")
                recovered += 1
            except Exception:  # noqa: BLE001
                log.exception("[%s] queue recovery failed", guild_id)
                await player.destroy(keep_snapshot=False)
            await asyncio.sleep(1)  # spread the load
        return recovered
