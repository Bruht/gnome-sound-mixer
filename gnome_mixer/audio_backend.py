"""PipeWire / PulseAudio backend using pactl JSON and pactl subscribe."""

from __future__ import annotations

import json
import re
import subprocess
import threading
from typing import Callable

from .models import AudioCard, AudioChannel, CardProfile, MixerState
from .normalize import normalize_app_name, normalize_card_name, normalize_device_name
from .omni_state import is_cetra_hidden_in_case

_PERCENT_RE = re.compile(r"(\d+)%")
_RELEVANT_EVENT_RE = re.compile(r"\bon\s+(sink|source|sink-input|card|server)\b")


def reconcile_exclusive_inputs(
    inputs: tuple[AudioChannel, ...],
    default_source_name: str,
    prev_default_source_name: str = "",
    preferred_key: str | None = None,
    cetra_buds: int | None = None,
    muted_all_by_user: bool = False,
) -> tuple[list[AudioChannel], list[AudioChannel], str | None]:
    """Return (to_mute, to_unmute, next_preferred) enforcing one active mic + graceful handoff."""
    by_key = {ch.key: ch for ch in inputs}
    default_ch = by_key.get(default_source_name)
    default_switched = (
        bool(prev_default_source_name)
        and bool(default_source_name)
        and default_source_name != prev_default_source_name
    )
    unmuted = [ch for ch in inputs if not ch.muted]

    # If the previously active mic was unplugged (e.g. USB hub disconnected), unmuted becomes empty
    # even though the user never muted all mics: unmute the new default mic automatically.
    active_was_unplugged = (
        not unmuted
        and not muted_all_by_user
        and (default_switched or (preferred_key is not None and preferred_key not in by_key))
    )

    if not unmuted and not active_was_unplugged:
        return [], [], None

    active_went_in_case = any(is_cetra_hidden_in_case(ch.key, cetra_buds) for ch in unmuted)

    # Transfer the live mic gracefully when default switches, active mic is unplugged, or Cetra is cased.
    if (
        (default_switched or active_went_in_case or active_was_unplugged)
        and default_ch is not None
        and not is_cetra_hidden_in_case(default_ch.key, cetra_buds)
    ):
        to_mute = [ch for ch in unmuted if ch.key != default_ch.key]
        to_unmute = [default_ch] if default_ch.muted else []
        return to_mute, to_unmute, default_ch.key

    # Otherwise only intervene if more than one microphone is currently unmuted.
    if len(unmuted) <= 1:
        return [], [], (unmuted[0].key if unmuted else None)

    unmuted_keys = {ch.key for ch in unmuted}
    if preferred_key and preferred_key in unmuted_keys:
        keep_key = preferred_key
    elif default_source_name and default_source_name in unmuted_keys:
        keep_key = default_source_name
    else:
        keep_key = unmuted[0].key
    return [ch for ch in unmuted if ch.key != keep_key], [], keep_key


def parse_volume_map(volume_map: dict[str, dict[str, object]]) -> tuple[int, tuple[int, ...], bool]:
    """Extract (average_percent, per_channel_percents, is_balanced) from pactl JSON volume dict."""
    percents: list[int] = []
    for channel_data in volume_map.values():
        if not isinstance(channel_data, dict):
            continue
        raw_pct = str(channel_data.get("value_percent", "0%"))
        match = _PERCENT_RE.search(raw_pct)
        if match:
            percents.append(int(match.group(1)))

    if not percents:
        return 0, (0,), True

    avg = round(sum(percents) / len(percents))
    # Tolerance of 1% prevents rounding jitter from flagging stereo channels as unbalanced.
    balanced = (max(percents) - min(percents)) <= 1
    return avg, tuple(percents), balanced


def parse_state_from_payloads(
    info: dict[str, object],
    sinks_raw: list[dict[str, object]],
    sources_raw: list[dict[str, object]],
    sink_inputs_raw: list[dict[str, object]],
    cards_raw: list[dict[str, object]],
) -> MixerState:
    """Pure parser turning pactl JSON payloads into a clean MixerState."""
    default_sink_name = str(info.get("default_sink_name", ""))
    default_source_name = str(info.get("default_source_name", ""))
    default_sink_index: int | None = None

    outputs: list[AudioChannel] = []
    for sink in sinks_raw:
        name = str(sink.get("name", ""))
        index = int(sink.get("index", 0))
        props = sink.get("properties") if isinstance(sink.get("properties"), dict) else {}
        desc = str(sink.get("description") or props.get("node.description") or "")
        nick = str(props.get("node.nick") or "")
        vol_avg, vol_channels, balanced = parse_volume_map(
            sink.get("volume") if isinstance(sink.get("volume"), dict) else {}
        )
        is_default = name == default_sink_name
        if is_default:
            default_sink_index = index
        outputs.append(
            AudioChannel(
                kind="output",
                index=index,
                key=name,
                raw_name=desc or name,
                display_name=normalize_device_name(desc, nick, fallback=name, is_input=False),
                subtitle="Output",
                volume_percent=vol_avg,
                channel_percents=vol_channels,
                muted=bool(sink.get("mute", False)),
                is_default=is_default,
                is_mono_hardware=len(vol_channels) <= 1,
                is_balanced=balanced,
            )
        )

    inputs: list[AudioChannel] = []
    for source in sources_raw:
        name = str(source.get("name", ""))
        # Exclude loopback monitor sources (they mirror output sinks rather than real mics).
        if source.get("monitor_of_sink") is not None or name.endswith(".monitor"):
            continue
        index = int(source.get("index", 0))
        props = source.get("properties") if isinstance(source.get("properties"), dict) else {}
        desc = str(source.get("description") or props.get("node.description") or "")
        nick = str(props.get("node.nick") or "")
        vol_avg, vol_channels, balanced = parse_volume_map(
            source.get("volume") if isinstance(source.get("volume"), dict) else {}
        )
        inputs.append(
            AudioChannel(
                kind="input",
                index=index,
                key=name,
                raw_name=desc or name,
                display_name=normalize_device_name(desc, nick, fallback=name, is_input=True),
                subtitle="Input",
                volume_percent=vol_avg,
                channel_percents=vol_channels,
                muted=bool(source.get("mute", False)),
                is_default=(name == default_source_name),
                is_mono_hardware=len(vol_channels) <= 1,
                is_balanced=balanced,
                is_running=(str(source.get("state", "")).upper() == "RUNNING"),
            )
        )

    apps: list[AudioChannel] = []
    for stream in sink_inputs_raw:
        index = int(stream.get("index", 0))
        props = stream.get("properties") if isinstance(stream.get("properties"), dict) else {}
        app_raw = str(props.get("application.name") or "")
        binary = str(props.get("application.process.binary") or "")
        node = str(props.get("node.name") or "")
        media = str(props.get("media.name") or "")
        vol_avg, vol_channels, balanced = parse_volume_map(
            stream.get("volume") if isinstance(stream.get("volume"), dict) else {}
        )
        stream_sink_idx = int(stream["sink"]) if "sink" in stream and stream["sink"] is not None else None
        display = normalize_app_name(app_raw, binary, node, media)
        # "DEFAULT" on an app indicates 100% gain routed to the default output sink.
        on_default = (
            vol_avg == 100
            and balanced
            and (default_sink_index is None or stream_sink_idx == default_sink_index)
        )
        apps.append(
            AudioChannel(
                kind="app",
                index=index,
                key=f"sink-input:{index}",
                raw_name=app_raw or node or media or f"Stream {index}",
                display_name=display,
                subtitle=media if media and media.lower() not in ("alsa playback", "playback stream") else "",
                volume_percent=vol_avg,
                channel_percents=vol_channels,
                muted=bool(stream.get("mute", False)),
                is_default=on_default,
                is_mono_hardware=len(vol_channels) <= 1,
                is_balanced=balanced,
                sink_index=stream_sink_idx,
            )
        )

    cards: list[AudioCard] = []
    for card in cards_raw:
        index = int(card.get("index", 0))
        name = str(card.get("name", ""))
        props = card.get("properties") if isinstance(card.get("properties"), dict) else {}
        desc = str(props.get("device.description") or "")
        nick = str(props.get("device.nick") or "")
        active_profile = str(card.get("active_profile", "off"))
        raw_profiles = card.get("profiles") if isinstance(card.get("profiles"), dict) else {}

        parsed_profiles: list[CardProfile] = []
        for prof_name, prof_data in raw_profiles.items():
            if not isinstance(prof_data, dict):
                continue
            available = bool(prof_data.get("available", False))
            # Always keep the active profile and "off" selectable alongside available profiles.
            if available or prof_name == active_profile or prof_name == "off":
                parsed_profiles.append(
                    CardProfile(
                        name=str(prof_name),
                        description=str(prof_data.get("description") or prof_name),
                        available=available,
                    )
                )

        # Put non-off profiles first, with "Off" at the bottom of the dropdown.
        parsed_profiles.sort(key=lambda p: (p.name == "off", p.description.lower()))
        cards.append(
            AudioCard(
                index=index,
                name=name,
                raw_name=desc or nick or name,
                display_name=normalize_card_name(desc, nick, name),
                active_profile=active_profile,
                profiles=tuple(parsed_profiles),
            )
        )

    return MixerState(
        apps=tuple(apps),
        inputs=tuple(inputs),
        outputs=tuple(outputs),
        cards=tuple(cards),
        default_sink_name=default_sink_name,
        default_source_name=default_source_name,
        default_sink_index=default_sink_index,
    )


class PipeWireBackend:
    """Interfaces with PipeWire via pactl JSON queries, commands, and subscribe events."""

    def __init__(self) -> None:
        self._sub_proc: subprocess.Popen[str] | None = None
        self._sub_thread: threading.Thread | None = None
        self._stop_event = threading.Event()

    def _run_json(self, args: list[str]) -> object:
        out = subprocess.check_output(
            ["pactl", "--format=json", *args],
            text=True,
            stderr=subprocess.PIPE,
            timeout=4,
        )
        return json.loads(out)

    def _run_cmd(self, args: list[str]) -> None:
        subprocess.run(
            ["pactl", *args],
            check=False,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
            timeout=4,
        )

    def fetch_state(self) -> MixerState:
        """Query PipeWire for current sinks, sources, app streams, and cards."""
        try:
            info = self._run_json(["info"])
            sinks = self._run_json(["list", "sinks"])
            sources = self._run_json(["list", "sources"])
            sink_inputs = self._run_json(["list", "sink-inputs"])
            cards = self._run_json(["list", "cards"])
            return parse_state_from_payloads(
                info if isinstance(info, dict) else {},
                sinks if isinstance(sinks, list) else [],
                sources if isinstance(sources, list) else [],
                sink_inputs if isinstance(sink_inputs, list) else [],
                cards if isinstance(cards, list) else [],
            )
        except (OSError, subprocess.SubprocessError, json.JSONDecodeError) as exc:
            return MixerState(error=f"Could not read PipeWire audio state: {exc}")

    def _app_indices(self, channel: AudioChannel) -> tuple[int, ...]:
        if channel.is_idle:
            return ()
        if channel.stream_indices:
            return channel.stream_indices
        return (channel.index,) if channel.index >= 0 else ()

    def set_volume(self, channel: AudioChannel, percent: int, max_percent: int) -> None:
        clamped = max(0, min(max_percent, int(round(percent))))
        value = f"{clamped}%"
        if channel.kind == "output":
            self._run_cmd(["set-sink-volume", channel.key, value])
        elif channel.kind == "input":
            self._run_cmd(["set-source-volume", channel.key, value])
        else:
            for idx in self._app_indices(channel):
                self._run_cmd(["set-sink-input-volume", str(idx), value])

    def center_mono(self, channel: AudioChannel, max_percent: int) -> None:
        """Force all channels on this sink/source/stream to the same balanced percentage."""
        clamped = max(0, min(max_percent, channel.volume_percent))
        self.set_volume(channel, clamped, max_percent)

    def set_mute(self, channel: AudioChannel, muted: bool) -> None:
        flag = "1" if muted else "0"
        if channel.kind == "output":
            self._run_cmd(["set-sink-mute", channel.key, flag])
        elif channel.kind == "input":
            self._run_cmd(["set-source-mute", channel.key, flag])
        else:
            for idx in self._app_indices(channel):
                self._run_cmd(["set-sink-input-mute", str(idx), flag])

    def set_default(self, channel: AudioChannel, default_sink_name: str = "") -> None:
        """Set device as system default, or reset an app stream to 100% on the default output."""
        if channel.kind == "output":
            self._run_cmd(["set-default-sink", channel.key])
        elif channel.kind == "input":
            self._run_cmd(["set-default-source", channel.key])
        else:
            for idx in self._app_indices(channel):
                self._run_cmd(["set-sink-input-volume", str(idx), "100%"])
                if default_sink_name:
                    self._run_cmd(["move-sink-input", str(idx), default_sink_name])

    def set_card_profile(self, card_name: str, profile_name: str) -> None:
        self._run_cmd(["set-card-profile", card_name, profile_name])

    def start_watching(self, on_change: Callable[[], None]) -> None:
        """Subscribe to PipeWire change events in a background thread."""
        if self._sub_thread and self._sub_thread.is_alive():
            return
        self._stop_event.clear()

        def _watch() -> None:
            while not self._stop_event.is_set():
                try:
                    proc = subprocess.Popen(
                        ["pactl", "subscribe"],
                        stdout=subprocess.PIPE,
                        stderr=subprocess.DEVNULL,
                        text=True,
                        bufsize=1,
                    )
                    self._sub_proc = proc
                    assert proc.stdout is not None
                    for line in proc.stdout:
                        if self._stop_event.is_set():
                            break
                        if _RELEVANT_EVENT_RE.search(line):
                            on_change()
                    proc.wait()
                except OSError:
                    if self._stop_event.wait(1.0):
                        break
                finally:
                    self._sub_proc = None
                if not self._stop_event.is_set():
                    self._stop_event.wait(0.5)

        self._sub_thread = threading.Thread(target=_watch, name="pactl-subscribe", daemon=True)
        self._sub_thread.start()

    def stop_watching(self) -> None:
        self._stop_event.set()
        proc = self._sub_proc
        if proc is not None:
            try:
                proc.terminate()
            except OSError:
                pass
