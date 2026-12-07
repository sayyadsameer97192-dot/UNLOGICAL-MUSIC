"""Audio effects.

Every effect here is implemented as a real FFmpeg filter. ``EffectState.chain()`` returns the exact
``-af`` string that is handed to FFmpeg, and ``EffectState.active_labels()`` is derived from the same
data, so the UI can never claim an effect that is not part of the filter chain.
"""
from __future__ import annotations

import json
from dataclasses import asdict, dataclass, field
from typing import Any

SAMPLE_RATE = 48000

BASS_LEVELS: dict[str, float] = {"off": 0.0, "low": 5.0, "medium": 9.0, "high": 14.0}

EQ_FREQS: tuple[int, ...] = (60, 250, 1000, 4000, 12000)
EQ_BAND_NAMES: tuple[str, ...] = ("60hz", "250hz", "1khz", "4khz", "12khz")

# 5-band presets, gains in dB for EQ_FREQS
EQ_PRESETS: dict[str, tuple[float, ...]] = {
    "flat": (0, 0, 0, 0, 0),
    "bass": (6, 4, 0, -1, -1),
    "treble": (-2, -1, 0, 4, 6),
    "vocal": (-3, 0, 4, 3, -1),
    "pop": (-1, 2, 4, 2, -1),
    "rock": (5, 3, -2, 3, 5),
    "electronic": (5, 2, -1, 3, 4),
    "classical": (3, 2, -1, 2, 3),
    "lofi": (3, 2, -1, -4, -7),
}

PRESET_FACTOR = {"nightcore": 1.25, "vaporwave": 0.8}

SPEED_RANGE = (0.5, 2.0)
PITCH_RANGE = (-12, 12)


def _atempo_chain(factor: float) -> list[str]:
    """atempo only accepts 0.5-2.0 per stage in older FFmpeg builds, so chain stages."""
    stages: list[str] = []
    while factor > 2.0:
        stages.append("atempo=2.0")
        factor /= 2.0
    while factor < 0.5:
        stages.append("atempo=0.5")
        factor /= 0.5
    stages.append(f"atempo={factor:.4f}")
    return stages


@dataclass
class EffectState:
    bass: str = "off"  # off | low | medium | high
    nightcore: bool = False
    vaporwave: bool = False
    eight_d: bool = False
    karaoke: bool = False
    normalize: bool = False
    speed: float = 1.0
    pitch: int = 0  # semitones
    eq_name: str = "flat"  # flat | <preset> | custom
    eq: list[float] = field(default_factory=lambda: [0.0] * len(EQ_FREQS))

    # ---- validation / mutation -------------------------------------------------
    def set_bass(self, level: str) -> None:
        if level not in BASS_LEVELS:
            raise ValueError(f"bass level must be one of {', '.join(BASS_LEVELS)}")
        self.bass = level

    def set_nightcore(self, on: bool) -> None:
        self.nightcore = on
        if on:
            self.vaporwave = False

    def set_vaporwave(self, on: bool) -> None:
        self.vaporwave = on
        if on:
            self.nightcore = False

    def set_speed(self, value: float) -> None:
        if not SPEED_RANGE[0] <= value <= SPEED_RANGE[1]:
            raise ValueError(f"speed must be between {SPEED_RANGE[0]} and {SPEED_RANGE[1]}")
        self.speed = round(float(value), 2)

    def set_pitch(self, semitones: int) -> None:
        if not PITCH_RANGE[0] <= semitones <= PITCH_RANGE[1]:
            raise ValueError(f"pitch must be between {PITCH_RANGE[0]} and {PITCH_RANGE[1]} semitones")
        self.pitch = int(semitones)

    def set_eq_preset(self, name: str) -> None:
        if name not in EQ_PRESETS:
            raise ValueError(f"unknown preset; choose from {', '.join(EQ_PRESETS)}")
        self.eq_name = name
        self.eq = [float(g) for g in EQ_PRESETS[name]]

    def set_eq_band(self, band: str, gain: float) -> None:
        if band not in EQ_BAND_NAMES:
            raise ValueError(f"band must be one of {', '.join(EQ_BAND_NAMES)}")
        if not -12 <= gain <= 12:
            raise ValueError("gain must be between -12 and +12 dB")
        self.eq[EQ_BAND_NAMES.index(band)] = round(float(gain), 1)
        self.eq_name = "custom" if any(abs(g) > 0.04 for g in self.eq) else "flat"

    def reset(self) -> None:
        self.__init__()  # type: ignore[misc]

    # ---- derived values --------------------------------------------------------
    def _resample_ratio(self) -> float:
        preset = PRESET_FACTOR["nightcore"] if self.nightcore else PRESET_FACTOR["vaporwave"] if self.vaporwave else 1.0
        return preset * (2 ** (self.pitch / 12))

    def tempo_factor(self) -> float:
        """How many seconds of media are consumed per second of wall-clock playback."""
        preset = PRESET_FACTOR["nightcore"] if self.nightcore else PRESET_FACTOR["vaporwave"] if self.vaporwave else 1.0
        return preset * self.speed

    def has_eq(self) -> bool:
        return any(abs(g) > 0.04 for g in self.eq)

    def chain(self) -> str | None:
        """Return the exact FFmpeg ``-af`` filter chain, or ``None`` when no effect is active."""
        parts: list[str] = []

        for freq, gain in zip(EQ_FREQS, self.eq):
            if abs(gain) > 0.04:
                parts.append(f"equalizer=f={freq}:t=o:w=1.2:g={gain:.1f}")
        if self.bass != "off":
            parts.append(f"bass=g={BASS_LEVELS[self.bass]:.1f}:f=110:w=0.7")
        if self.karaoke:
            parts.append("stereotools=mlev=0.03")

        ratio = self._resample_ratio()
        tempo_target = self.tempo_factor()
        if abs(ratio - 1.0) > 0.001:
            parts.append(f"asetrate={int(round(SAMPLE_RATE * ratio))}")
            parts.append(f"aresample={SAMPLE_RATE}")
        residual = tempo_target / ratio
        if abs(residual - 1.0) > 0.001:
            parts.extend(_atempo_chain(residual))

        if self.eight_d:
            parts.append("apulsator=hz=0.125")
        if self.normalize:
            parts.append("dynaudnorm=f=200:g=15")
        if self.bass != "off" or self.has_eq() or self.nightcore:
            parts.append("alimiter=limit=0.95:level=false")

        if not parts:
            return None
        # Normalise the input to 48 kHz stereo first so asetrate/stereotools/apulsator behave predictably.
        prefix = [f"aresample={SAMPLE_RATE}", "aformat=sample_fmts=fltp:channel_layouts=stereo"]
        return ",".join(prefix + parts)

    def active_labels(self) -> list[str]:
        labels: list[str] = []
        if self.bass != "off":
            labels.append(f"Bass Boost ({self.bass})")
        if self.nightcore:
            labels.append("Nightcore")
        if self.vaporwave:
            labels.append("Vaporwave")
        if self.eight_d:
            labels.append("8D")
        if self.karaoke:
            labels.append("Karaoke")
        if self.normalize:
            labels.append("Normalizer")
        if self.has_eq():
            labels.append(f"EQ ({self.eq_name})")
        if abs(self.speed - 1.0) > 0.001:
            labels.append(f"Speed x{self.speed:g}")
        if self.pitch:
            labels.append(f"Pitch {self.pitch:+d} st")
        return labels

    # ---- persistence -----------------------------------------------------------
    def to_json(self) -> str:
        return json.dumps(asdict(self))

    @classmethod
    def from_json(cls, raw: str | None) -> "EffectState":
        state = cls()
        if not raw:
            return state
        try:
            data: dict[str, Any] = json.loads(raw)
            state.set_bass(str(data.get("bass", "off")))
            state.nightcore = bool(data.get("nightcore", False))
            state.vaporwave = bool(data.get("vaporwave", False)) and not state.nightcore
            state.eight_d = bool(data.get("eight_d", False))
            state.karaoke = bool(data.get("karaoke", False))
            state.normalize = bool(data.get("normalize", False))
            state.set_speed(float(data.get("speed", 1.0)))
            state.set_pitch(int(data.get("pitch", 0)))
            eq = [float(x) for x in data.get("eq", [])]
            if len(eq) == len(EQ_FREQS) and all(-12 <= x <= 12 for x in eq):
                state.eq = eq
                state.eq_name = str(data.get("eq_name", "custom"))
        except (ValueError, TypeError, json.JSONDecodeError):
            return cls()
        return state

    def copy(self) -> "EffectState":
        return EffectState.from_json(self.to_json())


_HEADER_KEYS = ("User-Agent", "Referer", "Origin")


def build_ffmpeg_options(
    chain: str | None,
    start_seconds: float = 0.0,
    headers: dict[str, str] | None = None,
) -> tuple[str, str]:
    """Return ``(before_options, options)`` for ``discord.FFmpegPCMAudio``.

    Both strings are parsed with ``shlex.split`` by discord.py, so values are quoted. Header values come from
    yt-dlp, but they're still filtered so a malformed value can never break out of the argument.
    """
    before = [
        "-nostdin",
        "-loglevel error",
        "-threads 1",
        "-filter_threads 1",
        "-protocol_whitelist http,https,tcp,tls,crypto,httpproxy",
        "-reconnect 1",
        "-reconnect_streamed 1",
        "-reconnect_delay_max 5",
    ]
    if headers:
        lines = []
        for key in _HEADER_KEYS:
            value = headers.get(key) or headers.get(key.lower())
            if value and all(ch not in value for ch in '"\\') and value.isprintable():
                lines.append(f"{key}: {value}\r\n")
        if lines:
            before.append(f'-headers "{"".join(lines)}"')
    if start_seconds and start_seconds > 0.5:
        before.append(f"-ss {start_seconds:.2f}")

    options = ["-vn", "-sn", "-dn"]
    if chain:
        options.append(f'-af "{chain}"')
    return " ".join(before), " ".join(options)
