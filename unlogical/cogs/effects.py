"""Audio effects. Every effect is a real FFmpeg filter (see unlogical/audio.py)."""
from __future__ import annotations

from typing import Callable, Literal

import discord
from discord import app_commands
from discord.ext import commands

from .. import theme
from ..audio import EffectState
from ..helpers import send
from ..permissions import can_control
from ..utils import UserFacingError


class Effects(commands.Cog, name="Effects"):
    def __init__(self, bot) -> None:
        self.bot = bot

    async def cog_check(self, ctx: commands.Context) -> bool:
        if ctx.guild is None:
            raise commands.NoPrivateMessage()
        return True

    async def _player_for_effects(self, ctx: commands.Context):
        member = ctx.author
        assert isinstance(member, discord.Member) and ctx.guild is not None
        settings = await self.bot.store.get_settings(ctx.guild.id)
        player = await self.bot.players.get_or_create(ctx.guild)
        vc = player.voice
        channel = vc.channel if vc and vc.is_connected() else None
        if channel is not None and not (member.voice and member.voice.channel == channel):
            raise UserFacingError(f"Join {channel.mention} to change the audio effects.")
        if not can_control(member, settings, channel):
            raise UserFacingError("DJ-only mode is on — ask a DJ or an admin to change effects.")
        return player

    async def _apply(self, ctx: commands.Context, mutate: Callable[[EffectState], None]) -> None:
        await ctx.defer()
        player = await self._player_for_effects(ctx)
        state = player.effects.copy()
        try:
            mutate(state)
        except ValueError as exc:
            raise UserFacingError(str(exc)) from None
        live = await player.apply_effects(state)
        labels = state.active_labels()
        active = ", ".join(labels) if labels else "none (clean signal)"
        if live:
            text = f"Applied to the live stream.\n**Active effects:** {active}"
        elif player.current is not None:
            text = f"Saved, but couldn't re-start the stream yet.\n**Configured:** {active}"
        else:
            text = f"Saved — nothing is playing, so it will apply from the next track.\n**Configured:** {active}"
        await send(ctx, embed=theme.ok(text, "◈ AUDIO CORE"))

    # ------------------------------------------------------------------ commands
    @commands.hybrid_group(name="effect", aliases=["fx"], fallback="status", description="Audio effects")
    async def effect(self, ctx: commands.Context) -> None:
        player = await self.bot.players.get_or_create(ctx.guild)  # type: ignore[arg-type]
        await send(ctx, embed=theme.effects_embed(player))

    @effect.command(name="bass", description="Bass boost level")
    @app_commands.describe(level="off / low / medium / high")
    async def effect_bass(self, ctx: commands.Context, level: Literal["off", "low", "medium", "high"]) -> None:
        await self._apply(ctx, lambda s: s.set_bass(level))

    @effect.command(name="nightcore", description="Nightcore (faster + higher pitch)")
    @app_commands.describe(enabled="Turn on or off")
    async def effect_nightcore(self, ctx: commands.Context, enabled: bool) -> None:
        await self._apply(ctx, lambda s: s.set_nightcore(enabled))

    @effect.command(name="vaporwave", description="Vaporwave (slower + lower pitch)")
    @app_commands.describe(enabled="Turn on or off")
    async def effect_vaporwave(self, ctx: commands.Context, enabled: bool) -> None:
        await self._apply(ctx, lambda s: s.set_vaporwave(enabled))

    @effect.command(name="8d", description="8D audio (sound rotates between your ears — use headphones)")
    @app_commands.describe(enabled="Turn on or off")
    async def effect_8d(self, ctx: commands.Context, enabled: bool) -> None:
        def mutate(s: EffectState) -> None:
            s.eight_d = enabled
        await self._apply(ctx, mutate)

    @effect.command(name="karaoke", description="Karaoke: reduces centre-panned vocals (approximate)")
    @app_commands.describe(enabled="Turn on or off")
    async def effect_karaoke(self, ctx: commands.Context, enabled: bool) -> None:
        def mutate(s: EffectState) -> None:
            s.karaoke = enabled
        await self._apply(ctx, mutate)

    @effect.command(name="normalize", description="Volume normalizer (evens out loud and quiet parts)")
    @app_commands.describe(enabled="Turn on or off")
    async def effect_normalize(self, ctx: commands.Context, enabled: bool) -> None:
        def mutate(s: EffectState) -> None:
            s.normalize = enabled
        await self._apply(ctx, mutate)

    @effect.command(name="speed", description="Playback speed without changing pitch (0.5-2.0)")
    @app_commands.describe(value="1.0 = normal")
    async def effect_speed(self, ctx: commands.Context, value: commands.Range[float, 0.5, 2.0]) -> None:
        await self._apply(ctx, lambda s: s.set_speed(float(value)))

    @effect.command(name="pitch", description="Pitch shift in semitones (-12 to +12) without changing speed")
    @app_commands.describe(semitones="0 = normal")
    async def effect_pitch(self, ctx: commands.Context, semitones: commands.Range[int, -12, 12]) -> None:
        await self._apply(ctx, lambda s: s.set_pitch(int(semitones)))

    @effect.command(name="eq", description="Equalizer preset")
    @app_commands.describe(preset="flat, bass, treble, vocal, pop, rock, electronic, classical, lofi")
    async def effect_eq(
        self,
        ctx: commands.Context,
        preset: Literal["flat", "bass", "treble", "vocal", "pop", "rock", "electronic", "classical", "lofi"],
    ) -> None:
        await self._apply(ctx, lambda s: s.set_eq_preset(preset))

    @effect.command(name="eqband", description="Fine-tune one equalizer band (gain in dB, -12 to +12)")
    @app_commands.describe(band="Frequency band", gain="Gain in dB")
    async def effect_eqband(
        self,
        ctx: commands.Context,
        band: Literal["60hz", "250hz", "1khz", "4khz", "12khz"],
        gain: commands.Range[float, -12.0, 12.0],
    ) -> None:
        await self._apply(ctx, lambda s: s.set_eq_band(band, float(gain)))

    @effect.command(name="reset", description="Turn off all effects")
    async def effect_reset(self, ctx: commands.Context) -> None:
        await self._apply(ctx, lambda s: s.reset())


async def setup(bot) -> None:
    await bot.add_cog(Effects(bot))
