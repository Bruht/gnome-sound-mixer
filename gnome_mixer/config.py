"""Persistent user configuration for GNOME Sound Mixer."""

from __future__ import annotations

import json
import os
import subprocess
from dataclasses import dataclass, field
from pathlib import Path

from .app_slots import RememberedApp

STANDARD_MAX_VOLUME = 100
AMPLIFIED_MAX_VOLUME = 150


def default_config_path() -> Path:
    xdg_config = os.environ.get("XDG_CONFIG_HOME")
    base = Path(xdg_config) if xdg_config else Path.home() / ".config"
    return base / "gnome-mixer" / "config.json"


@dataclass
class MixerConfig:
    """User preferences persisted in ~/.config/gnome-mixer/config.json."""

    amplification: bool = False
    hidden_devices: set[str] = field(default_factory=set)
    # Remember known device labels so hidden devices remain visible in Config even if unplugged.
    device_labels: dict[str, dict[str, str]] = field(default_factory=dict)
    # Remember last non-"off" profile per card so toggling a card back on restores it.
    last_card_profiles: dict[str, str] = field(default_factory=dict)
    # Track stereo channels where the user enabled MONO (centered & locked L/R).
    mono_locked_keys: set[str] = field(default_factory=set)
    # Cache last seen LAN Cast speakers so cold start connects in ~20ms before mDNS completes.
    known_cast_devices: list[dict[str, object]] = field(default_factory=list)
    # Fixed-position rolling window of recent apps shown in the Mixer.
    recent_apps: list[RememberedApp] = field(default_factory=list)

    @property
    def max_volume(self) -> int:
        return AMPLIFIED_MAX_VOLUME if self.amplification else STANDARD_MAX_VOLUME

    def is_device_visible(self, device_key: str) -> bool:
        return device_key not in self.hidden_devices

    def set_device_visible(self, device_key: str, visible: bool) -> None:
        if visible:
            self.hidden_devices.discard(device_key)
        else:
            self.hidden_devices.add(device_key)

    def remember_device(self, device_key: str, label: str, kind: str) -> None:
        self.device_labels[device_key] = {"label": label, "kind": kind}

    def to_dict(self) -> dict[str, object]:
        return {
            "amplification": self.amplification,
            "hidden_devices": sorted(self.hidden_devices),
            "device_labels": self.device_labels,
            "last_card_profiles": self.last_card_profiles,
            "mono_locked_keys": sorted(self.mono_locked_keys),
            "known_cast_devices": self.known_cast_devices,
            "recent_apps": [app.to_dict() for app in self.recent_apps],
        }

    @classmethod
    def from_dict(cls, data: dict[str, object]) -> "MixerConfig":
        raw_hidden = data.get("hidden_devices", [])
        raw_labels = data.get("device_labels", {})
        raw_profiles = data.get("last_card_profiles", {})
        raw_mono = data.get("mono_locked_keys", [])
        raw_cast = data.get("known_cast_devices", [])
        raw_recent = data.get("recent_apps", [])
        parsed_recent: list[RememberedApp] = []
        if isinstance(raw_recent, list):
            for entry in raw_recent:
                if isinstance(entry, dict):
                    item = RememberedApp.from_dict(entry)
                    if item is not None:
                        parsed_recent.append(item)
        return cls(
            amplification=bool(data.get("amplification", False)),
            hidden_devices={str(x) for x in raw_hidden} if isinstance(raw_hidden, list) else set(),
            device_labels={
                str(k): {"label": str(v.get("label", k)), "kind": str(v.get("kind", "output"))}
                for k, v in raw_labels.items()
                if isinstance(v, dict)
            }
            if isinstance(raw_labels, dict)
            else {},
            last_card_profiles={str(k): str(v) for k, v in raw_profiles.items()}
            if isinstance(raw_profiles, dict)
            else {},
            mono_locked_keys={str(x) for x in raw_mono} if isinstance(raw_mono, list) else set(),
            known_cast_devices=[d for d in raw_cast if isinstance(d, dict)]
            if isinstance(raw_cast, list)
            else [],
            recent_apps=parsed_recent,
        )


def read_gnome_amplification() -> bool | None:
    """Read GNOME's allow-volume-above-100-percent setting if available."""
    try:
        out = subprocess.check_output(
            ["gsettings", "get", "org.gnome.desktop.sound", "allow-volume-above-100-percent"],
            text=True,
            stderr=subprocess.DEVNULL,
            timeout=2,
        ).strip()
        if out == "true":
            return True
        if out == "false":
            return False
    except (OSError, subprocess.SubprocessError):
        return None
    return None


def write_gnome_amplification(enabled: bool) -> None:
    """Sync over-amplification toggle to GNOME desktop sound settings."""
    try:
        subprocess.run(
            [
                "gsettings",
                "set",
                "org.gnome.desktop.sound",
                "allow-volume-above-100-percent",
                "true" if enabled else "false",
            ],
            check=False,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
            timeout=2,
        )
    except (OSError, subprocess.SubprocessError):
        pass


class ConfigStore:
    """Loads and atomically saves MixerConfig."""

    def __init__(self, path: Path | None = None, sync_gnome: bool = True) -> None:
        self.path = path or default_config_path()
        self.sync_gnome = sync_gnome

    def load(self) -> MixerConfig:
        config = MixerConfig()
        if self.path.exists():
            try:
                data = json.loads(self.path.read_text(encoding="utf-8"))
                if isinstance(data, dict):
                    config = MixerConfig.from_dict(data)
            except (OSError, json.JSONDecodeError):
                pass
        elif self.sync_gnome:
            gnome_amp = read_gnome_amplification()
            if gnome_amp is not None:
                config.amplification = gnome_amp
        return config

    def save(self, config: MixerConfig) -> None:
        self.path.parent.mkdir(parents=True, exist_ok=True)
        tmp_path = self.path.with_suffix(".json.tmp")
        tmp_path.write_text(json.dumps(config.to_dict(), indent=2) + "\n", encoding="utf-8")
        tmp_path.replace(self.path)
        if self.sync_gnome:
            write_gnome_amplification(config.amplification)
