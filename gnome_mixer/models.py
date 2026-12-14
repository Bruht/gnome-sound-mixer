"""Data models for PipeWire mixer channels, cards, and state."""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Literal

ChannelKind = Literal["app", "input", "output"]


@dataclass(frozen=True)
class AudioChannel:
    """Represents one vertical strip in the mixer (app stream, input, or output)."""

    kind: ChannelKind
    index: int
    key: str  # Stable identifier (sink/source name or app stream id)
    raw_name: str
    display_name: str
    subtitle: str
    volume_percent: int  # 0..150 average across channels
    channel_percents: tuple[int, ...]
    muted: bool
    is_default: bool
    is_mono_hardware: bool
    is_balanced: bool  # True when all channels share the same volume
    sink_index: int | None = None  # For app streams: currently routed sink index
    stream_indices: tuple[int, ...] = ()  # All live PipeWire sink-input indices for this app
    is_idle: bool = False  # True for remembered recent apps not currently playing
    is_network: bool = False  # True for LAN Cast speakers (volume/mute over network)
    max_volume_cap: int | None = None  # Optional hardware ceiling (e.g. 100 for Cast)
    is_running: bool = True  # For inputs: True only when already RUNNING in PipeWire


@dataclass(frozen=True)
class CardProfile:
    """One selectable profile on a PipeWire audio card."""

    name: str
    description: str
    available: bool


@dataclass(frozen=True)
class AudioCard:
    """Hardware audio card exposed by PipeWire."""

    index: int
    name: str
    raw_name: str
    display_name: str
    active_profile: str
    profiles: tuple[CardProfile, ...]

    @property
    def is_enabled(self) -> bool:
        return self.active_profile != "off"


@dataclass(frozen=True)
class MixerState:
    """Snapshot of the current PipeWire audio graph."""

    apps: tuple[AudioChannel, ...] = field(default_factory=tuple)
    inputs: tuple[AudioChannel, ...] = field(default_factory=tuple)
    outputs: tuple[AudioChannel, ...] = field(default_factory=tuple)
    cards: tuple[AudioCard, ...] = field(default_factory=tuple)
    default_sink_name: str = ""
    default_source_name: str = ""
    default_sink_index: int | None = None
    cetra_buds: int | None = None
    error: str | None = None
