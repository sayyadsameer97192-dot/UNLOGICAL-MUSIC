"""Discord UI components (buttons / select menus) with permission checks and timeout handling."""
from __future__ import annotations

import logging
from typing import TYPE_CHECKING, Any, Awaitable, Callable

import discord

from . import theme
from .models import Track
from .permissions import can_control
from .utils import Throttle, UserFacingError, fmt_time, truncate

if TYPE_CHECKING:  # pragma: no cover
    from bot import UnlogicalBot
    from .player import GuildPlayer

log = logging.getLogger("unlogical.views")


class OwnedView(discord.ui.View):
    """A view only its creator may use; disables itself when it times out."""

    def __init__(self, owner_id: int, timeout: float = 120) -> None:
        super().__init__(timeout=timeout)
        self.owner_id = owner_id
        self.message: discord.Message | discord.WebhookMessage | None = None

    async def interaction_check(self, interaction: discord.Interaction) -> bool:
        if interaction.user.id != self.owner_id:
            await interaction.response.send_message("This panel belongs to someone else — run the command yourself.", ephemeral=True)
            return False
        return True

    async def on_timeout(self) -> None:
        for child in self.children:
            if hasattr(child, "disabled"):
                child.disabled = True  # type: ignore[attr-defined]
        if self.message is not None:
            try:
                await self.message.edit(view=self)
            except discord.HTTPException:
                pass

    async def on_error(self, interaction: discord.Interaction, error: Exception, item: discord.ui.Item[Any]) -> None:
        log.exception("View error in %s", type(self).__name__, exc_info=error)
        await _safe_reply(interaction, theme.error("Something went wrong with that control."))


async def _safe_reply(interaction: discord.Interaction, embed: discord.Embed) -> None:
    try:
        if interaction.response.is_done():
            await interaction.followup.send(embed=embed, ephemeral=True)
        else:
            await interaction.response.send_message(embed=embed, ephemeral=True)
    except discord.HTTPException:
        pass


# ----------------------------------------------------------------------------------------------
# Now Playing
# ----------------------------------------------------------------------------------------------

EFFECT_CHOICES = [
    ("Bass Boost", "bass", "🔊"),
    ("Nightcore", "nightcore", "⚡"),
    ("Vaporwave", "vaporwave", "🌴"),
    ("8D Audio", "8d", "🎧"),
    ("Karaoke (vocal reduction)", "karaoke", "🎤"),
    ("Volume Normalizer", "normalize", "📈"),
    ("Reset all effects", "reset", "♻️"),
]


class NowPlayingView(discord.ui.View):
    def __init__(self, bot: "UnlogicalBot", player: "GuildPlayer") -> None:
        super().__init__(timeout=None)
        self.bot = bot
        self.player = player
        self._throttle = Throttle(1.0)

        S = discord.ButtonStyle
        self.b_prev = self._button("⏮", S.secondary, 0, self.on_prev)
        self.b_pause = self._button("⏸", S.primary, 0, self.on_pause)
        self.b_skip = self._button("⏭", S.secondary, 0, self.on_skip)
        self.b_stop = self._button("⏹", S.danger, 0, self.on_stop)
        self.b_repeat = self._button("🔁", S.secondary, 0, self.on_repeat)
        self.b_shuffle = self._button("🔀", S.secondary, 1, self.on_shuffle)
        self.b_vol_down = self._button("🔉", S.secondary, 1, self.on_vol_down)
        self.b_vol_up = self._button("🔊", S.secondary, 1, self.on_vol_up)
        self.b_fav = self._button("❤️", S.secondary, 1, self.on_fav)
        self.b_queue = self._button("📜", S.secondary, 1, self.on_queue)

        select = discord.ui.Select(
            placeholder="Audio effects — toggle to apply live",
            options=[discord.SelectOption(label=l, value=v, emoji=e) for l, v, e in EFFECT_CHOICES],
            row=2,
        )
        select.callback = self.on_effect  # type: ignore[assignment]
        self.add_item(select)
        self.sync()

    def _button(self, emoji: str, style: discord.ButtonStyle, row: int, callback: Callable[..., Awaitable[None]]) -> discord.ui.Button:
        button = discord.ui.Button(emoji=emoji, style=style, row=row)
        button.callback = callback  # type: ignore[assignment]
        self.add_item(button)
        return button

    def sync(self) -> None:
        """Make the controls reflect the real player state."""
        self.b_pause.emoji = "▶️" if self.player.is_paused() else "⏸"
        self.b_repeat.style = discord.ButtonStyle.success if self.player.repeat != "off" else discord.ButtonStyle.secondary
        self.b_repeat.emoji = "🔂" if self.player.repeat == "track" else "🔁"

    # -- shared guard ------------------------------------------------------------------------
    async def _run(
        self,
        interaction: discord.Interaction,
        action: Callable[[discord.Member, dict[str, Any]], Awaitable[str | None]],
        *,
        control: bool = True,
        need_voice: bool = True,
    ) -> None:
        if not self._throttle.hit(interaction.user.id):
            await _safe_reply(interaction, theme.warn("Easy there — try again in a second."))
            return
        player = self.player
        vc = player.voice
        member = interaction.user
        if player.closing or vc is None or not isinstance(member, discord.Member):
            await _safe_reply(interaction, theme.warn("This player session has ended."))
            return
        settings = await self.bot.store.get_settings(player.guild_id)
        if need_voice and not (member.voice and member.voice.channel == vc.channel):
            await _safe_reply(interaction, theme.warn(f"Join {vc.channel.mention} to use these controls."))
            return
        if control and not can_control(member, settings, vc.channel):
            await _safe_reply(interaction, theme.warn("DJ-only mode is on. Ask a DJ (or an admin) for control."))
            return
        await interaction.response.defer()
        try:
            message = await action(member, settings)
        except UserFacingError as exc:
            await _safe_reply(interaction, theme.error(str(exc)))
        except Exception:  # noqa: BLE001
            log.exception("Now Playing control failed")
            await _safe_reply(interaction, theme.error("That action failed. Please try again."))
        else:
            if message:
                await _safe_reply(interaction, theme.ok(message))
        await player.refresh_np()

    # -- controls ----------------------------------------------------------------------------
    async def on_prev(self, interaction: discord.Interaction) -> None:
        async def action(member, settings):
            await self.player.previous()
        await self._run(interaction, action)

    async def on_pause(self, interaction: discord.Interaction) -> None:
        async def action(member, settings):
            if self.player.is_paused():
                await self.player.resume()
            else:
                await self.player.pause()
        await self._run(interaction, action)

    async def on_skip(self, interaction: discord.Interaction) -> None:
        async def action(member, settings):
            return await self.player.request_skip(member, settings)
        await self._run(interaction, action, control=False)

    async def on_stop(self, interaction: discord.Interaction) -> None:
        async def action(member, settings):
            await self.player.stop()
            return "Stopped and cleared the queue."
        await self._run(interaction, action)

    async def on_repeat(self, interaction: discord.Interaction) -> None:
        async def action(member, settings):
            order = ["off", "queue", "track"]
            nxt = order[(order.index(self.player.repeat) + 1) % 3]
            await self.player.set_repeat(nxt)
            return f"Loop: **{nxt}**"
        await self._run(interaction, action)

    async def on_shuffle(self, interaction: discord.Interaction) -> None:
        async def action(member, settings):
            count = self.player.shuffle()
            return f"Shuffled {count} queued track(s)." if count else "The queue is empty."
        await self._run(interaction, action)

    async def on_vol_down(self, interaction: discord.Interaction) -> None:
        async def action(member, settings):
            await self.player.set_volume(self.player.volume - 10)
        await self._run(interaction, action)

    async def on_vol_up(self, interaction: discord.Interaction) -> None:
        async def action(member, settings):
            await self.player.set_volume(self.player.volume + 10)
        await self._run(interaction, action)

    async def on_fav(self, interaction: discord.Interaction) -> None:
        async def action(member, settings):
            track = self.player.current
            if track is None:
                raise UserFacingError("Nothing is playing.")
            try:
                added = await self.bot.store.add_favorite(member.id, track)
            except ValueError as exc:
                raise UserFacingError(str(exc)) from None
            return "Added to your favourites ❤️" if added else "That track is already in your favourites."
        await self._run(interaction, action, control=False, need_voice=False)

    async def on_queue(self, interaction: discord.Interaction) -> None:
        embed, _ = theme.queue_embed(self.player, 1)
        await _safe_reply_embed(interaction, embed)

    async def on_effect(self, interaction: discord.Interaction) -> None:
        value = interaction.data["values"][0]  # type: ignore[index]

        async def action(member, settings):
            state = self.player.effects.copy()
            if value == "bass":
                state.set_bass("off" if state.bass != "off" else "medium")
            elif value == "nightcore":
                state.set_nightcore(not state.nightcore)
            elif value == "vaporwave":
                state.set_vaporwave(not state.vaporwave)
            elif value == "8d":
                state.eight_d = not state.eight_d
            elif value == "karaoke":
                state.karaoke = not state.karaoke
            elif value == "normalize":
                state.normalize = not state.normalize
            elif value == "reset":
                state.reset()
            else:
                raise UserFacingError("Unknown effect.")
            await self.player.apply_effects(state)
            labels = self.player.applied_labels()
            return "Effects now active: " + (", ".join(labels) if labels else "none")
        await self._run(interaction, action)


async def _safe_reply_embed(interaction: discord.Interaction, embed: discord.Embed) -> None:
    try:
        await interaction.response.send_message(embed=embed, ephemeral=True)
    except discord.HTTPException:
        pass


# ----------------------------------------------------------------------------------------------
# Search picker
# ----------------------------------------------------------------------------------------------

class SearchSelectView(OwnedView):
    """Shown when the search is uncertain: the requester chooses instead of the bot guessing."""

    def __init__(self, owner_id: int, tracks: list[Track], on_pick: Callable[[Track], Awaitable[str]]) -> None:
        super().__init__(owner_id, timeout=60)
        self.tracks = tracks[:10]
        self.on_pick = on_pick
        select = discord.ui.Select(
            placeholder="Pick the song you meant…",
            options=[
                discord.SelectOption(
                    label=truncate(t.title, 100),
                    description=truncate(f"{t.uploader} • {fmt_time(t.duration)}", 100),
                    value=str(i),
                )
                for i, t in enumerate(self.tracks)
            ],
        )
        select.callback = self._picked  # type: ignore[assignment]
        self.add_item(select)
        cancel = discord.ui.Button(label="Cancel", style=discord.ButtonStyle.secondary)
        cancel.callback = self._cancel  # type: ignore[assignment]
        self.add_item(cancel)

    async def _picked(self, interaction: discord.Interaction) -> None:
        index = int(interaction.data["values"][0])  # type: ignore[index]
        await interaction.response.defer()
        self.stop()
        try:
            text = await self.on_pick(self.tracks[index])
            embed = theme.ok(text, "◈ QUEUED")
        except UserFacingError as exc:
            embed = theme.error(str(exc))
        except Exception:  # noqa: BLE001
            log.exception("search pick failed")
            embed = theme.error("Couldn't add that track.")
        await interaction.edit_original_response(embed=embed, view=None)

    async def _cancel(self, interaction: discord.Interaction) -> None:
        self.stop()
        await interaction.response.edit_message(embed=theme.embed("◈ CANCELLED", "Search cancelled.", theme.C_ACCENT), view=None)


def search_embed(tracks: list[Track], note: str = "") -> discord.Embed:
    lines = [
        f"`{i}.` {theme.track_link(t, 60)} — {theme.md_escape(truncate(t.uploader, 30))} `{fmt_time(t.duration)}`"
        for i, t in enumerate(tracks[:10], start=1)
    ]
    description = ("\n".join(lines))
    if note:
        description = f"{note}\n\n{description}"
    return theme.embed("◈ WHICH ONE DO YOU MEAN?", description, theme.C_ACCENT)


# ----------------------------------------------------------------------------------------------
# Queue pager & confirm
# ----------------------------------------------------------------------------------------------

class QueueView(OwnedView):
    def __init__(self, owner_id: int, player: "GuildPlayer", page: int = 1) -> None:
        super().__init__(owner_id, timeout=120)
        self.player = player
        self.page = page
        self.pages = 1

    def render(self) -> discord.Embed:
        embed, self.pages = theme.queue_embed(self.player, self.page)
        self.page = max(1, min(self.page, self.pages))
        self.prev_btn.disabled = self.page <= 1
        self.next_btn.disabled = self.page >= self.pages
        return embed

    @discord.ui.button(emoji="◀️", style=discord.ButtonStyle.secondary)
    async def prev_btn(self, interaction: discord.Interaction, button: discord.ui.Button) -> None:
        self.page -= 1
        await interaction.response.edit_message(embed=self.render(), view=self)

    @discord.ui.button(emoji="▶️", style=discord.ButtonStyle.secondary)
    async def next_btn(self, interaction: discord.Interaction, button: discord.ui.Button) -> None:
        self.page += 1
        await interaction.response.edit_message(embed=self.render(), view=self)


class ConfirmView(OwnedView):
    def __init__(self, owner_id: int) -> None:
        super().__init__(owner_id, timeout=30)
        self.value: bool | None = None

    @discord.ui.button(label="Confirm", style=discord.ButtonStyle.danger)
    async def confirm(self, interaction: discord.Interaction, button: discord.ui.Button) -> None:
        self.value = True
        await interaction.response.defer()
        self.stop()

    @discord.ui.button(label="Cancel", style=discord.ButtonStyle.secondary)
    async def cancel(self, interaction: discord.Interaction, button: discord.ui.Button) -> None:
        self.value = False
        await interaction.response.defer()
        self.stop()
