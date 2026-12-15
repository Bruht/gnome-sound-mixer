"""Unit tests for name normalization, PipeWire JSON parsing, and config storage."""

from __future__ import annotations

import tempfile
import unittest
from pathlib import Path

from gnome_mixer.audio_backend import (
    parse_state_from_payloads,
    parse_volume_map,
    reconcile_exclusive_inputs,
)
from gnome_mixer.cast_backend import (
    decode_cast_payload,
    encode_cast_message,
    parse_avahi_cast_output,
)
from gnome_mixer.config import ConfigStore, MixerConfig
from gnome_mixer.normalize import normalize_app_name, normalize_card_name, normalize_device_name


class NormalizationTests(unittest.TestCase):
    def test_app_name_normalization(self) -> None:
        self.assertEqual(normalize_app_name("PipeWire ALSA [ytm-rs]"), "YouTube Music")
        self.assertEqual(normalize_app_name("PathOfExileSteam.exe"), "Path Of Exile")
        self.assertEqual(normalize_app_name("Google Chrome"), "Chrome")
        self.assertEqual(normalize_app_name("Telegram Desktop"), "Telegram")
        self.assertEqual(normalize_app_name("SomeGame_Client.exe"), "Some Game")
        self.assertEqual(normalize_app_name("Chromium", binary_name="ChatGPT"), "ChatGPT")
        self.assertEqual(normalize_app_name("Chromium", binary_name="chromium"), "Chromium")
        self.assertEqual(normalize_app_name("", node_name="alsa_playback.spotify"), "Spotify")
        self.assertEqual(normalize_app_name(""), "Application")

    def test_device_name_normalization(self) -> None:
        self.assertEqual(normalize_device_name("Earthworks", is_input=True), "Earthworks")
        self.assertEqual(normalize_device_name("Built-in Audio Analog Stereo", is_input=True), "Built-in Mic")
        self.assertEqual(normalize_device_name("Built-in Audio Analog Stereo", is_input=False), "Built-in Audio")
        self.assertEqual(normalize_device_name("ROG_Cetra_(Omni_Unified)", is_input=False), "ROG Cetra")
        self.assertEqual(normalize_device_name("Speaker", is_input=False), "Speaker")

    def test_card_name_normalization(self) -> None:
        self.assertEqual(
            normalize_card_name("GB203 High Definition Audio Controller"),
            "GB203 Audio",
        )
        self.assertEqual(normalize_card_name("Built-in Audio"), "Built-in Audio")


class ParsingTests(unittest.TestCase):
    def test_volume_map_balanced_and_unbalanced(self) -> None:
        avg, chans, balanced = parse_volume_map(
            {"front-left": {"value_percent": "80%"}, "front-right": {"value_percent": "80%"}}
        )
        self.assertEqual((avg, chans, balanced), (80, (80, 80), True))

        avg2, chans2, balanced2 = parse_volume_map(
            {"front-left": {"value_percent": "40%"}, "front-right": {"value_percent": "90%"}}
        )
        self.assertEqual((avg2, chans2, balanced2), (65, (40, 90), False))

    def test_monitor_sources_filtered_and_cards_parsed(self) -> None:
        state = parse_state_from_payloads(
            info={
                "default_sink_name": "sink.speaker",
                "default_source_name": "source.earthworks",
            },
            sinks_raw=[
                {
                    "index": 10,
                    "name": "sink.speaker",
                    "description": "Speaker",
                    "mute": False,
                    "volume": {
                        "front-left": {"value_percent": "100%"},
                        "front-right": {"value_percent": "100%"},
                    },
                    "properties": {},
                }
            ],
            sources_raw=[
                {
                    "index": 20,
                    "name": "source.earthworks",
                    "description": "Earthworks",
                    "mute": False,
                    "volume": {"mono": {"value_percent": "55%"}},
                    "properties": {},
                },
                {
                    "index": 21,
                    "name": "sink.speaker.monitor",
                    "description": "Monitor of Speaker",
                    "monitor_of_sink": "sink.speaker",
                    "mute": False,
                    "volume": {"front-left": {"value_percent": "100%"}},
                    "properties": {},
                },
            ],
            sink_inputs_raw=[
                {
                    "index": 30,
                    "sink": 10,
                    "mute": False,
                    "volume": {
                        "front-left": {"value_percent": "100%"},
                        "front-right": {"value_percent": "100%"},
                    },
                    "properties": {
                        "application.name": "PipeWire ALSA [ytm-rs]",
                        "media.name": "ALSA Playback",
                    },
                }
            ],
            cards_raw=[
                {
                    "index": 1,
                    "name": "card.builtin",
                    "active_profile": "output:hdmi-stereo",
                    "properties": {"device.description": "Built-in Audio"},
                    "profiles": {
                        "off": {"description": "Off", "available": True},
                        "output:hdmi-stereo": {"description": "HDMI", "available": True},
                        "output:unavailable": {"description": "Dead", "available": False},
                    },
                }
            ],
        )

        self.assertEqual(len(state.outputs), 1)
        self.assertTrue(state.outputs[0].is_default)
        self.assertEqual(len(state.inputs), 1)
        self.assertEqual(state.inputs[0].display_name, "Earthworks")
        self.assertTrue(state.inputs[0].is_mono_hardware)
        self.assertEqual(len(state.apps), 1)
        self.assertEqual(state.apps[0].display_name, "YouTube Music")
        self.assertTrue(state.apps[0].is_default)
        self.assertEqual(len(state.cards), 1)
        self.assertEqual([p.name for p in state.cards[0].profiles], ["output:hdmi-stereo", "off"])


class ConfigStoreTests(unittest.TestCase):
    def test_roundtrip_config_persistence(self) -> None:
        with tempfile.TemporaryDirectory() as tmpdir:
            store = ConfigStore(path=Path(tmpdir) / "config.json", sync_gnome=False)
            cfg = MixerConfig(amplification=True)
            cfg.set_device_visible("sink.hdmi", False)
            cfg.remember_device("sink.hdmi", "HDMI", "output")
            cfg.last_card_profiles["card.1"] = "output:analog-stereo"
            store.save(cfg)

            loaded = store.load()
            self.assertTrue(loaded.amplification)
            self.assertEqual(loaded.max_volume, 150)
            self.assertFalse(loaded.is_device_visible("sink.hdmi"))
            self.assertEqual(loaded.last_card_profiles["card.1"], "output:analog-stereo")


class CastBackendTests(unittest.TestCase):
    def test_cast_message_roundtrip(self) -> None:
        raw = encode_cast_message("urn:x-cast:com.google.cast.receiver", {"type": "GET_STATUS", "requestId": 7})
        ns, payload = decode_cast_payload(raw[4:])
        self.assertEqual(ns, "urn:x-cast:com.google.cast.receiver")
        self.assertEqual(payload, {"type": "GET_STATUS", "requestId": 7})

    def test_avahi_parse_and_deduplicate(self) -> None:
        sample = (
            "+;eth0;IPv4;Living-Speaker;_googlecast._tcp;local\n"
            '=;eth0;IPv4;Living-Speaker;_googlecast._tcp;local;host.local;10.0.0.5;8009;"rs=AUX" "fn=Studio Speaker" "md=Smart Speaker" "id=abc123"\n'
            '=;wlan0;IPv4;Living-Speaker;_googlecast._tcp;local;host.local;10.0.0.5;8009;"rs=AUX" "fn=Studio Speaker" "md=Smart Speaker" "id=abc123"\n'
        )
        devices = parse_avahi_cast_output(sample)
        self.assertEqual(len(devices), 1)
        self.assertEqual(devices[0].device_id, "abc123")
        self.assertEqual(devices[0].friendly_name, "Studio Speaker")
        self.assertEqual(devices[0].status_text, "AUX")
        self.assertEqual((devices[0].host, devices[0].port), ("10.0.0.5", 8009))


class ToggleOverlayTests(unittest.TestCase):
    def test_toggle_only_hides_when_visible_and_focused(self) -> None:
        from gnome_mixer.app import should_toggle_hide

        self.assertTrue(should_toggle_hide(is_visible=True, is_active=True))
        self.assertFalse(should_toggle_hide(is_visible=True, is_active=False))
        self.assertFalse(should_toggle_hide(is_visible=False, is_active=False))

    def test_auto_hide_skips_wayland_wm_move_drag(self) -> None:
        from gnome_mixer.app import should_auto_hide_on_blur

        # Normal click outside after focus was granted -> hides
        self.assertTrue(
            should_auto_hide_on_blur(
                is_visible=True,
                is_active=False,
                had_focus_since_show=True,
                elapsed_since_show=2.0,
                in_wm_drag=False,
                pointer_pressed=False,
            )
        )
        # Active HeaderBar move drag on Wayland -> must NOT hide
        self.assertFalse(
            should_auto_hide_on_blur(
                is_visible=True,
                is_active=False,
                had_focus_since_show=True,
                elapsed_since_show=2.0,
                in_wm_drag=True,
                pointer_pressed=False,
            )
        )
        # Pointer currently held down inside window -> must NOT hide
        self.assertFalse(
            should_auto_hide_on_blur(
                is_visible=True,
                is_active=False,
                had_focus_since_show=True,
                elapsed_since_show=2.0,
                in_wm_drag=False,
                pointer_pressed=True,
            )
        )


class RollingAppSlotsTests(unittest.TestCase):
    def _live_app(self, index: int, name: str, vol: int = 100, muted: bool = False) -> object:
        from gnome_mixer.models import AudioChannel

        return AudioChannel(
            kind="app",
            index=index,
            key=f"sink-input:{index}",
            raw_name=name,
            display_name=name,
            subtitle="",
            volume_percent=vol,
            channel_percents=(vol, vol),
            muted=muted,
            is_default=(vol == 100),
            is_mono_hardware=False,
            is_balanced=True,
        )

    def test_slots_retain_positions_and_replace_lru_idle_in_place(self) -> None:
        from gnome_mixer.app_slots import merge_rolling_apps

        # Populate 5 apps over time
        slots = []
        slots, chs, _ = merge_rolling_apps(slots, (self._live_app(1, "YouTube Music", 80),), now=10)
        slots, chs, _ = merge_rolling_apps(slots, (self._live_app(2, "Chrome", 70),), now=20)
        slots, chs, _ = merge_rolling_apps(slots, (self._live_app(3, "Discord", 90),), now=30)
        slots, chs, _ = merge_rolling_apps(slots, (self._live_app(4, "Telegram", 60),), now=40)
        slots, chs, _ = merge_rolling_apps(slots, (self._live_app(5, "Path Of Exile", 50),), now=50)
        self.assertEqual(
            [c.display_name for c in chs],
            ["YouTube Music", "Chrome", "Discord", "Telegram", "Path Of Exile"],
        )

        # YouTube Music plays again later -> stays at index 0, doesn't jump to the end
        slots, chs, _ = merge_rolling_apps(slots, (self._live_app(11, "YouTube Music", 85),), now=60)
        self.assertEqual(
            [c.display_name for c in chs],
            ["YouTube Music", "Chrome", "Discord", "Telegram", "Path Of Exile"],
        )
        self.assertFalse(chs[0].is_idle)
        self.assertTrue(chs[1].is_idle)

        # 6th app ("Spotify") arrives -> replaces LRU idle slot ("Chrome" at index 1) IN PLACE
        slots, chs, _ = merge_rolling_apps(
            slots,
            (self._live_app(11, "YouTube Music", 85), self._live_app(12, "Spotify", 95)),
            now=70,
        )
        self.assertEqual(
            [c.display_name for c in chs],
            ["YouTube Music", "Spotify", "Discord", "Telegram", "Path Of Exile"],
        )

    def test_expands_beyond_five_when_six_play_simultaneously(self) -> None:
        from gnome_mixer.app_slots import merge_rolling_apps

        six_live = tuple(self._live_app(i, f"App {i}") for i in range(1, 7))
        slots, chs, _ = merge_rolling_apps([], six_live, now=100)
        self.assertEqual(len(chs), 6)

        # When App 2 goes idle, trims back to 5 keeping all 5 live apps in order
        five_live = tuple(c for c in six_live if c.display_name != "App 2")
        slots, chs, _ = merge_rolling_apps(slots, five_live, now=110)
        self.assertEqual([c.display_name for c in chs], ["App 1", "App 3", "App 4", "App 5", "App 6"])

    def test_idle_edit_applies_when_app_resumes(self) -> None:
        from gnome_mixer.app_slots import merge_rolling_apps

        slots, _chs, _ = merge_rolling_apps([], (self._live_app(1, "YouTube Music", 100),), now=10)
        # User lowers volume to 45% while idle
        slots[0].volume_percent = 45
        slots[0].pending_apply = True

        slots, _chs, pending = merge_rolling_apps(slots, (self._live_app(99, "YouTube Music", 100),), now=20)
        self.assertEqual(len(pending), 1)
        self.assertEqual(pending[0][1].volume_percent, 45)
        self.assertFalse(slots[0].pending_apply)

    def test_saved_live_volume_restores_when_app_reopens_new_stream_at_100(self) -> None:
        from gnome_mixer.app_slots import merge_rolling_apps

        # User lowers live YouTube Music stream #10 to 60%
        slots, chs, _ = merge_rolling_apps([], (self._live_app(10, "YouTube Music", 60),), now=10)
        seen = {10}
        self.assertEqual(slots[0].volume_percent, 60)

        # App pauses and closes its PipeWire stream (idle)
        slots, chs, _ = merge_rolling_apps(slots, (), now=20, seen_stream_indices=seen)
        seen = set()
        self.assertTrue(chs[0].is_idle)
        self.assertEqual(chs[0].volume_percent, 60)

        # App resumes later with a brand-new stream #250 at PipeWire default 100%
        slots, chs, pending = merge_rolling_apps(
            slots, (self._live_app(250, "YouTube Music", 100),), now=30, seen_stream_indices=seen
        )
        self.assertEqual(len(pending), 1)
        self.assertEqual(pending[0][0].stream_indices, (250,))
        self.assertEqual(pending[0][1].volume_percent, 60)
        self.assertEqual(chs[0].volume_percent, 60)

        # External change while SAME stream #250 stays live updates the slot normally
        seen = {250}
        slots, chs, pending2 = merge_rolling_apps(
            slots, (self._live_app(250, "YouTube Music", 75),), now=40, seen_stream_indices=seen
        )
        self.assertEqual(pending2, [])
        self.assertEqual(slots[0].volume_percent, 75)


class LevelMeterTests(unittest.TestCase):
    def test_energy_filters_dc_and_silence_and_detects_signal(self) -> None:
        import array
        import math
        from gnome_mixer.level_meter import compute_normalized_energy

        # Pure silence -> 0
        self.assertEqual(compute_normalized_energy(array.array("h", [0] * 80).tobytes()), 0.0)
        # Constant DC offset -> 0 (no false wave on idle mics)
        self.assertEqual(compute_normalized_energy(array.array("h", [12000] * 80).tobytes()), 0.0)
        # Real sine wave -> strong normalized energy
        sine = array.array("h", [int(10000 * math.sin(i * 0.5)) for i in range(80)])
        energy = compute_normalized_energy(sine.tobytes())
        self.assertGreater(energy, 0.5)
        self.assertLessEqual(energy, 1.0)

    def test_input_meter_tags_volume_control_app_id(self) -> None:
        from gnome_mixer.level_meter import _build_parec_cmd
        from gnome_mixer.models import AudioChannel

        mic = AudioChannel(
            kind="input",
            index=1,
            key="mic.earthworks",
            raw_name="Earthworks",
            display_name="Earthworks",
            subtitle="Input",
            volume_percent=60,
            channel_percents=(60,),
            muted=False,
            is_default=True,
            is_mono_hardware=True,
            is_balanced=True,
        )
        cmd = _build_parec_cmd(mic)
        self.assertIsNotNone(cmd)
        assert cmd is not None
        self.assertIn("--property=application.id=org.gnome.VolumeControl", cmd)
        self.assertIn("--stream-name=Peak detect", cmd)

    def test_aux_cast_speaker_takes_wave_exclusively_from_wired_feeder(self) -> None:
        from gnome_mixer.level_meter import resolve_output_wave_levels
        from gnome_mixer.models import AudioChannel

        speaker = AudioChannel(
            "output", 1, "alsa_output.pci.hdmi-stereo", "Speaker", "Speaker", "Output",
            100, (100, 100), False, True, False, True,
        )
        cetra = AudioChannel(
            "output", 2, "omni_unified_cetra", "ROG Cetra", "ROG Cetra", "Output",
            100, (100, 100), False, False, False, True,
        )
        home_max = AudioChannel(
            "output", -1, "cast:homemax", "Home Max", "Home Max", "Network (AUX)",
            50, (50,), False, False, True, True, is_network=True, max_volume_cap=100,
        )

        # Playing through HDMI->AUX->Home Max: ONLY Home Max gets the wave (Speaker stays quiet)
        levels = resolve_output_wave_levels(
            {speaker.key: speaker, cetra.key: cetra, home_max.key: home_max},
            {speaker.key: 0.7, cetra.key: 0.0},
            default_sink_key=speaker.key,
        )
        self.assertEqual(levels[speaker.key], 0.0)
        self.assertGreater(levels[home_max.key], 0.4)
        self.assertEqual(levels[cetra.key], 0.0)

        # Playing through ROG Cetra earbuds: ONLY ROG Cetra gets the wave
        levels_buds = resolve_output_wave_levels(
            {speaker.key: speaker, cetra.key: cetra, home_max.key: home_max},
            {speaker.key: 0.0, cetra.key: 0.6},
            default_sink_key=cetra.key,
        )
        self.assertEqual(levels_buds[speaker.key], 0.0)
        self.assertEqual(levels_buds[home_max.key], 0.0)
        self.assertEqual(levels_buds[cetra.key], 0.6)

        # Home Max muted while in AUX mode -> neither waves
        home_max_muted = AudioChannel(**{**home_max.__dict__, "muted": True})
        levels_muted = resolve_output_wave_levels(
            {speaker.key: speaker, home_max.key: home_max_muted},
            {speaker.key: 0.7},
            default_sink_key=speaker.key,
        )
        self.assertEqual(levels_muted[speaker.key], 0.0)
        self.assertEqual(levels_muted[home_max.key], 0.0)

        # Without Home Max in AUX mode -> Speaker waves directly
        levels_no_cast = resolve_output_wave_levels(
            {speaker.key: speaker},
            {speaker.key: 0.7},
            default_sink_key=speaker.key,
        )
        self.assertEqual(levels_no_cast[speaker.key], 0.7)


class ExclusiveInputTests(unittest.TestCase):
    def _make_input(self, key: str, muted: bool = False) -> object:
        from gnome_mixer.models import AudioChannel

        return AudioChannel(
            kind="input",
            index=1,
            key=key,
            raw_name=key,
            display_name=key,
            subtitle="Input",
            volume_percent=60,
            channel_percents=(60,),
            muted=muted,
            is_default=False,
            is_mono_hardware=True,
            is_balanced=True,
        )

    def test_exclusive_input_and_graceful_handoff(self) -> None:
        ew = self._make_input("mic.earthworks", muted=False)
        bi = self._make_input("mic.builtin", muted=False)
        cetra_muted = self._make_input("omni_unified_cetra_mic", muted=True)
        cetra_live = self._make_input("omni_unified_cetra_mic", muted=False)
        ew_muted = self._make_input("mic.earthworks", muted=True)

        # Prefers explicitly unmuted mic when multiple are unmuted
        to_mute, to_unmute, pref = reconcile_exclusive_inputs(
            (ew, bi, cetra_muted),
            default_source_name="mic.earthworks",
            preferred_key="mic.builtin",
        )
        self.assertEqual([ch.key for ch in to_mute], ["mic.earthworks"])
        self.assertEqual(to_unmute, [])
        self.assertEqual(pref, "mic.builtin")

        # Falls back to default source when no explicit preference
        to_mute, to_unmute, pref = reconcile_exclusive_inputs(
            (ew, bi, cetra_muted),
            default_source_name="mic.earthworks",
        )
        self.assertEqual([ch.key for ch in to_mute], ["mic.builtin"])
        self.assertEqual(to_unmute, [])
        self.assertEqual(pref, "mic.earthworks")

        # 2 buds -> 1 bud: default switches from Earthworks to Cetra Mic -> transfers unmute cleanly
        to_mute, to_unmute, pref = reconcile_exclusive_inputs(
            (ew, cetra_muted),
            default_source_name="omni_unified_cetra_mic",
            prev_default_source_name="mic.earthworks",
            cetra_buds=1,
        )
        self.assertEqual([ch.key for ch in to_mute], ["mic.earthworks"])
        self.assertEqual([ch.key for ch in to_unmute], ["omni_unified_cetra_mic"])
        self.assertEqual(pref, "omni_unified_cetra_mic")

        # 1 bud -> 0 buds in case: Cetra Mic cased, default back to Earthworks -> transfers unmute back
        to_mute, to_unmute, pref = reconcile_exclusive_inputs(
            (ew_muted, cetra_live),
            default_source_name="mic.earthworks",
            prev_default_source_name="omni_unified_cetra_mic",
            cetra_buds=0,
        )
        self.assertEqual([ch.key for ch in to_mute], ["omni_unified_cetra_mic"])
        self.assertEqual([ch.key for ch in to_unmute], ["mic.earthworks"])
        self.assertEqual(pref, "mic.earthworks")

        # All mics intentionally muted by user -> stays muted on device switch
        to_mute, to_unmute, pref = reconcile_exclusive_inputs(
            (ew_muted, cetra_muted),
            default_source_name="mic.earthworks",
            prev_default_source_name="omni_unified_cetra_mic",
            cetra_buds=0,
            muted_all_by_user=True,
        )
        self.assertEqual((to_mute, to_unmute, pref), ([], [], None))

        # Active USB mic unplugged (hub disconnected) -> new default Built-in Mic MUST unmute!
        bi_muted = self._make_input("mic.builtin", muted=True)
        to_mute, to_unmute, pref = reconcile_exclusive_inputs(
            (bi_muted, cetra_muted),
            default_source_name="mic.builtin",
            prev_default_source_name="mic.earthworks",
            preferred_key="mic.earthworks",
            cetra_buds=0,
            muted_all_by_user=False,
        )
        self.assertEqual(to_mute, [])
        self.assertEqual([ch.key for ch in to_unmute], ["mic.builtin"])
        self.assertEqual(pref, "mic.builtin")


class OmniCetraStateTests(unittest.TestCase):
    def test_cetra_presence_and_case_hiding(self) -> None:
        import json
        import os
        from gnome_mixer.omni_state import (
            cetra_status_label,
            is_cetra_hidden_in_case,
            read_cetra_buds,
        )

        with tempfile.TemporaryDirectory() as tmpdir:
            rt = Path(tmpdir)
            # Missing state file -> None (no hiding on machines without Omni Unified)
            self.assertIsNone(read_cetra_buds(rt))
            self.assertFalse(is_cetra_hidden_in_case("omni_unified_cetra", None))

            # Active daemon with 0 buds -> hidden in case
            (rt / "omni_cetra_state.json").write_text(
                json.dumps({"buds": 0, "cids": [], "pid": os.getpid(), "ts": 1.0}),
                encoding="utf-8",
            )
            self.assertEqual(read_cetra_buds(rt), 0)
            self.assertTrue(is_cetra_hidden_in_case("omni_unified_cetra", 0))
            self.assertTrue(is_cetra_hidden_in_case("omni_unified_cetra_mic", 0))
            self.assertFalse(is_cetra_hidden_in_case("alsa_output.speaker", 0))
            self.assertEqual(cetra_status_label("omni_unified_cetra", 0), "In case")

            # Active daemon with 2 buds -> shown with badge
            (rt / "omni_cetra_state.json").write_text(
                json.dumps({"buds": 2, "cids": [0, 1], "pid": os.getpid(), "ts": 2.0}),
                encoding="utf-8",
            )
            self.assertEqual(read_cetra_buds(rt), 2)
            self.assertFalse(is_cetra_hidden_in_case("omni_unified_cetra", 2))
            self.assertEqual(cetra_status_label("omni_unified_cetra", 2), "2 buds")
            self.assertEqual(cetra_status_label("omni_unified_cetra_mic", 1), "1 bud")

            # Dead PID -> treated as 0 buds
            (rt / "omni_cetra_state.json").write_text(
                json.dumps({"buds": 2, "cids": [0, 1], "pid": 99999999, "ts": 3.0}),
                encoding="utf-8",
            )
            self.assertEqual(read_cetra_buds(rt), 0)


if __name__ == "__main__":
    unittest.main()
