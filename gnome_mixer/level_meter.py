"""Real-time audio energy monitor using lightweight parec streams (active only while visible)."""

from __future__ import annotations

import array
import math
import os
import subprocess
import threading
from dataclasses import dataclass

from .models import AudioChannel

_SAMPLE_RATE = 2000
_CHUNK_SAMPLES = 80  # 40ms @ 2000 Hz
_CHUNK_BYTES = _CHUNK_SAMPLES * 2  # s16le mono
_WARMUP_CHUNKS = 2  # Ignore hardware wake-up transient on newly opened ALSA sources
_NOISE_FLOOR_RMS = 0.0035


def compute_normalized_energy(pcm_s16le: bytes) -> float:
    """Compute DC-removed perceptual audio energy in [0.0, 1.0] from s16le mono PCM."""
    usable = len(pcm_s16le) - (len(pcm_s16le) % 2)
    if usable <= 0:
        return 0.0
    samples = array.array("h")
    samples.frombytes(pcm_s16le[:usable])
    if not samples:
        return 0.0

    mean = sum(samples) / len(samples)
    variance = sum((x - mean) ** 2 for x in samples) / len(samples)
    rms = math.sqrt(variance) / 32768.0
    if rms <= _NOISE_FLOOR_RMS:
        return 0.0

    # Gentle perceptual curve so normal listening levels and speech read clearly.
    scaled = (rms - _NOISE_FLOOR_RMS) / 0.11
    return max(0.0, min(1.0, scaled**0.5))


@dataclass(frozen=True)
class _StreamTarget:
    key: str
    cmd: tuple[str, ...]


class _ChannelMeter:
    """Background reader for one parec monitor stream."""

    def __init__(self, target: _StreamTarget) -> None:
        self.target = target
        self._stop = threading.Event()
        self._proc: subprocess.Popen[bytes] | None = None
        self._lock = threading.Lock()
        self._level: float = 0.0
        self._thread = threading.Thread(
            target=self._run, name=f"meter-{target.key[:24]}", daemon=True
        )
        self._thread.start()

    @property
    def level(self) -> float:
        with self._lock:
            return self._level

    def _run(self) -> None:
        try:
            env = dict(os.environ)
            env["PULSE_PROP"] = "application.id=org.gnome.VolumeControl"
            proc = subprocess.Popen(
                list(self.target.cmd),
                stdout=subprocess.PIPE,
                stderr=subprocess.DEVNULL,
                env=env,
            )
            self._proc = proc
            assert proc.stdout is not None
            warmup = _WARMUP_CHUNKS
            while not self._stop.is_set():
                chunk = proc.stdout.read(_CHUNK_BYTES)
                if not chunk:
                    break
                if warmup > 0:
                    warmup -= 1
                    continue
                energy = compute_normalized_energy(chunk)
                with self._lock:
                    self._level = energy
        except OSError:
            pass
        finally:
            self._terminate_proc()
            with self._lock:
                self._level = 0.0

    def _terminate_proc(self) -> None:
        proc = self._proc
        self._proc = None
        if proc is not None:
            try:
                proc.terminate()
                proc.wait(timeout=0.5)
            except (OSError, subprocess.SubprocessError):
                try:
                    proc.kill()
                except OSError:
                    pass

    def stop(self) -> None:
        self._stop.set()
        self._terminate_proc()


def _build_parec_cmd(channel: AudioChannel) -> tuple[str, ...] | None:
    if channel.is_network or channel.is_idle:
        return None
    base = (
        "parec",
        "--format=s16le",
        "--channels=1",
        f"--rate={_SAMPLE_RATE}",
        "--latency-msec=40",
        "--raw",
        "--client-name=Sound Mixer Meter",
        "--stream-name=Peak detect",
        "--property=application.id=org.gnome.VolumeControl",
    )
    if channel.kind == "app":
        idx = channel.stream_indices[0] if channel.stream_indices else channel.index
        if idx < 0:
            return None
        return (*base, f"--monitor-stream={idx}")
    if channel.kind == "output":
        return (*base, "-d", f"{channel.key}.monitor")
    if channel.kind == "input":
        return (*base, "-d", channel.key)
    return None


class AudioLevelMonitor:
    """Manages live audio energy meters for currently visible Mixer channels."""

    def __init__(self) -> None:
        self._lock = threading.Lock()
        self._active = False
        self._channels: dict[str, AudioChannel] = {}
        self._meters: dict[str, _ChannelMeter] = {}
        self._default_sink_key: str = ""

    def set_active(self, active: bool) -> None:
        with self._lock:
            if active == self._active:
                return
            self._active = active
            if not active:
                meters = list(self._meters.values())
                self._meters.clear()
            else:
                meters = []
                self._reconcile_locked()
        for meter in meters:
            meter.stop()

    def sync_channels(self, channels: list[AudioChannel], default_sink_key: str) -> None:
        with self._lock:
            self._channels = {ch.key: ch for ch in channels}
            self._default_sink_key = default_sink_key
            to_stop = self._reconcile_locked() if self._active else []
        for meter in to_stop:
            meter.stop()

    def _reconcile_locked(self) -> list[_ChannelMeter]:
        desired: dict[str, _StreamTarget] = {}
        for ch in self._channels.values():
            if ch.muted:
                continue
            cmd = _build_parec_cmd(ch)
            if cmd is not None:
                desired[ch.key] = _StreamTarget(key=ch.key, cmd=cmd)

        to_stop: list[_ChannelMeter] = []
        for key in list(self._meters.keys()):
            existing = self._meters[key]
            target = desired.get(key)
            if target is None or existing.target.cmd != target.cmd:
                to_stop.append(self._meters.pop(key))

        for key, target in desired.items():
            if key not in self._meters:
                self._meters[key] = _ChannelMeter(target)

        return to_stop

    def get_levels(self) -> dict[str, float]:
        """Return current raw energy levels keyed by channel.key."""
        with self._lock:
            if not self._active:
                return {}
            raw_levels = {key: meter.level for key, meter in self._meters.items()}
            return resolve_output_wave_levels(
                channels=self._channels,
                raw_levels=raw_levels,
                default_sink_key=self._default_sink_key,
            )

    def stop(self) -> None:
        self.set_active(False)


def resolve_output_wave_levels(
    channels: dict[str, AudioChannel],
    raw_levels: dict[str, float],
    default_sink_key: str = "",
) -> dict[str, float]:
    """Assign live wave levels so sound animates only on the physical output producing audio.

    When a wired HDMI/analog output feeds a LAN Cast speaker currently in AUX mode,
    transfer the wave from the intermediate wired sink to the physical Cast speaker.
    """
    aux_cast_keys = [
        key
        for key, ch in channels.items()
        if ch.kind == "output" and ch.is_network and "AUX" in ch.subtitle.upper()
    ]

    # Identify the wired sink feeding the AUX cable (prefer HDMI/analog over virtual sinks).
    aux_feeder_key: str | None = None
    if aux_cast_keys:
        for key, ch in channels.items():
            if ch.kind == "output" and not ch.is_network and ("hdmi" in key or "analog" in key):
                aux_feeder_key = key
                break
        if aux_feeder_key is None and default_sink_key in channels:
            ch = channels[default_sink_key]
            if ch.kind == "output" and not ch.is_network:
                aux_feeder_key = default_sink_key

    feeder_level = 0.0
    if aux_feeder_key is not None:
        feeder_ch = channels.get(aux_feeder_key)
        if feeder_ch is not None and not feeder_ch.muted:
            feeder_level = raw_levels.get(aux_feeder_key, 0.0)

    levels: dict[str, float] = {}
    for key, ch in channels.items():
        if ch.muted:
            levels[key] = 0.0
            continue
        if ch.is_network:
            if key in aux_cast_keys and feeder_level > 0.0 and ch.volume_percent > 0:
                vol_scale = 0.35 + 0.65 * (ch.volume_percent / 100.0)
                levels[key] = min(1.0, feeder_level * vol_scale)
            else:
                levels[key] = 0.0
        elif key == aux_feeder_key:
            # Sound is physically exiting the downstream AUX Cast speaker, not this intermediate jack.
            levels[key] = 0.0
        else:
            levels[key] = raw_levels.get(key, 0.0)
    return levels
