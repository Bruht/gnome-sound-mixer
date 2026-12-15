"""Main GTK4 / libadwaita application and window orchestration."""

from __future__ import annotations

import sys
import threading
import time
from pathlib import Path
from typing import Callable

import gi

gi.require_version("Gtk", "4.0")
gi.require_version("Adw", "1")
from gi.repository import Adw, Gdk, Gio, GLib, Gtk

from .app_slots import merge_rolling_apps
from .audio_backend import PipeWireBackend, reconcile_exclusive_inputs
from .cast_backend import CastBackend
from .config import ConfigStore, MixerConfig
from .level_meter import AudioLevelMonitor
from .models import AudioCard, AudioChannel, MixerState
from .omni_state import cetra_state_path, cetra_status_label, read_cetra_buds
from .widgets.config_view import ConfigView
from .widgets.mixer_view import MixerView

APP_ID = "dev.local.GnomeSoundMixer"


def should_toggle_hide(is_visible: bool, is_active: bool) -> bool:
    """Only hide on Super+G when the window is currently visible AND focused in front."""
    return is_visible and is_active


def should_auto_hide_on_blur(
    is_visible: bool,
    is_active: bool,
    had_focus_since_show: bool,
    elapsed_since_show: float,
    in_wm_drag: bool,
    pointer_pressed: bool,
) -> bool:
    """Decide whether focus loss should hide the overlay (never hide during a Wayland move/resize)."""
    if not is_visible or is_active:
        return False
    if in_wm_drag or pointer_pressed:
        return False
    if not had_focus_since_show and elapsed_since_show < 0.45:
        return False
    return True


class MixerWindow(Adw.ApplicationWindow):
    """Single-window GNOME Sound Mixer overlay with auto-hide on focus loss."""

    def __init__(
        self,
        app: Adw.Application,
        backend: PipeWireBackend,
        cast_backend: CastBackend,
        config_store: ConfigStore,
    ) -> None:
        super().__init__(application=app, title="Sound Mixer")
        self.set_default_size(680, 560)
        self.set_size_request(560, 440)
        self.set_hide_on_close(True)

        self._backend = backend
        self._cast_backend = cast_backend
        self._config_store = config_store
        self._config: MixerConfig = config_store.load()
        self._state: MixerState = MixerState()
        self._refresh_scheduled = False
        self._fetch_in_flight = False
        self._fetch_pending = False
        self._fetch_pending_wait_cast = False
        self._quitting = False
        self._pending_show: tuple[str | None, str | None] | None = None
        self._pending_show_timeout_id: int | None = None
        self._last_unmuted_input_key: str | None = None
        self._prev_default_source_name: str = ""
        self._muted_all_inputs_by_user = False
        self._seen_app_stream_indices: set[int] = set()

        # Auto-hide on focus loss so the mixer never lingers behind windows or in Alt+Tab.
        self._had_focus_since_show = False
        self._shown_at: float = 0.0
        self._blur_hide_timeout_id: int | None = None
        # Track Wayland WM move/resize grabs (Mutter drops is-active while dragging the HeaderBar).
        self._pointer_pressed = False
        self._in_wm_drag = False
        self._last_press_at: float = 0.0

        self._level_monitor = AudioLevelMonitor()
        self._meter_tick_id: int | None = None
        self._last_meter_tick: float = time.monotonic()
        self._cetra_monitor: Gio.FileMonitor | None = None

        # Main stack switching between Mixer and Config
        self._stack = Adw.ViewStack()
        self._mixer_view = MixerView(
            on_volume_change=self._handle_volume_change,
            on_default_click=self._handle_default_click,
            on_mono_toggle=self._handle_mono_toggle,
            on_mute_toggle=self._handle_mute_toggle,
        )
        self._config_view = ConfigView(
            on_amplification_change=self._handle_amplification_change,
            on_device_visibility_change=self._handle_device_visibility_change,
            on_card_profile_change=self._handle_card_profile_change,
            on_card_power_toggle=self._handle_card_power_toggle,
        )
        self._stack.add_named(self._mixer_view, "mixer")
        self._stack.add_named(self._config_view, "config")
        self._stack.set_visible_child_name("mixer")

        # HeaderBar with top-right Mixer <> Config segmented toggle
        header = Adw.HeaderBar()
        title_widget = Adw.WindowTitle(title="Sound Mixer", subtitle="")
        header.set_title_widget(title_widget)

        self._mode_toggle = Adw.ToggleGroup()
        self._mode_toggle.add(Adw.Toggle(name="mixer", label="Mixer"))
        self._mode_toggle.add(Adw.Toggle(name="config", label="Config"))
        self._mode_toggle.set_active_name("mixer")
        self._mode_toggle.connect("notify::active-name", self._handle_mode_changed)
        header.pack_end(self._mode_toggle)

        toolbar_view = Adw.ToolbarView()
        toolbar_view.add_top_bar(header)
        toolbar_view.set_content(self._stack)
        self.set_content(toolbar_view)

        # Pressing Escape hides the overlay immediately.
        key_ctrl = Gtk.EventControllerKey()
        key_ctrl.connect("key-pressed", self._handle_key_pressed)
        self.add_controller(key_ctrl)

        # Capture pointer presses on the window so Wayland move/resize grabs don't trigger blur-hide.
        drag_watch = Gtk.GestureClick()
        drag_watch.set_button(0)
        drag_watch.set_propagation_phase(Gtk.PropagationPhase.CAPTURE)
        drag_watch.connect("pressed", self._handle_window_press)
        drag_watch.connect("released", self._handle_window_release)
        drag_watch.connect("cancel", self._handle_window_cancel)
        self.add_controller(drag_watch)

        self.connect("close-request", self._handle_close)
        self.connect("notify::visible", self._handle_visible_notify)
        self.connect("notify::is-active", self._handle_active_notify)
        self._update_max_width_from_monitor()
        self._start_cetra_state_watch()
        self._backend.start_watching(self._schedule_refresh_from_thread)
        self._cast_backend.start(self._schedule_refresh_from_thread)
        self._trigger_async_refresh()

    def _start_cetra_state_watch(self) -> None:
        try:
            gfile = Gio.File.new_for_path(str(cetra_state_path()))
            monitor = gfile.monitor_file(Gio.FileMonitorFlags.NONE, None)
            monitor.connect("changed", lambda *_: self._schedule_debounced_refresh())
            self._cetra_monitor = monitor
        except GLib.Error:
            self._cetra_monitor = None

    def switch_mode(self, mode: str) -> None:
        if mode in ("mixer", "config"):
            self._mode_toggle.set_active_name(mode)

    def show_overlay(self, startup_id: str | None = None, mode: str | None = None) -> None:
        """Pre-load fresh audio state and final width BEFORE mapping so Mutter centers it cleanly."""
        self._cancel_blur_hide()
        if self.is_visible():
            if mode in ("mixer", "config"):
                self.switch_mode(mode)
            if startup_id:
                self.set_startup_id(startup_id)
            self._shown_at = time.monotonic()
            self.present()
            return

        self._pending_show = (startup_id, mode)
        if self._pending_show_timeout_id is not None:
            GLib.source_remove(self._pending_show_timeout_id)
        # Safety cap so the UI still appears promptly even if PipeWire/Cast takes unexpectedly long.
        self._pending_show_timeout_id = GLib.timeout_add(300, self._on_reveal_timeout)
        self._trigger_async_refresh(wait_for_cast=True)

    def _on_reveal_timeout(self) -> bool:
        self._pending_show_timeout_id = None
        self._reveal_pending_window()
        return False

    def _reveal_pending_window(self) -> None:
        if self._pending_show_timeout_id is not None:
            timeout_id = self._pending_show_timeout_id
            self._pending_show_timeout_id = None
            GLib.source_remove(timeout_id)

        pending = self._pending_show
        if pending is None:
            return
        self._pending_show = None
        startup_id, mode = pending

        if mode in ("mixer", "config"):
            self.switch_mode(mode)
        self._expand_to_fit_mixer(force=True)
        self._had_focus_since_show = False
        self._shown_at = time.monotonic()
        if startup_id:
            self.set_startup_id(startup_id)
        self.set_visible(True)
        self.present()

    def hide_overlay(self) -> None:
        """Unmap the window completely so it disappears from Alt+Tab and stops live metering."""
        self._cancel_blur_hide()
        self._had_focus_since_show = False
        self._pointer_pressed = False
        self._in_wm_drag = False
        self.set_visible(False)

    def _handle_window_press(self, *_args: object) -> None:
        self._pointer_pressed = True
        self._last_press_at = time.monotonic()
        self._cancel_blur_hide()

    def _handle_window_release(self, *_args: object) -> None:
        self._pointer_pressed = False
        self._in_wm_drag = False

    def _handle_window_cancel(self, *_args: object) -> None:
        # On Wayland, starting a HeaderBar move or border resize cancels our click gesture
        # while Mutter holds the interactive grab and temporarily clears window is-active.
        if self._pointer_pressed:
            self._in_wm_drag = True
            self._pointer_pressed = False
            self._cancel_blur_hide()

    def _cancel_blur_hide(self) -> None:
        if self._blur_hide_timeout_id is not None:
            GLib.source_remove(self._blur_hide_timeout_id)
            self._blur_hide_timeout_id = None

    def _handle_active_notify(self, *_args: object) -> None:
        if not self.is_visible():
            self._cancel_blur_hide()
            return

        if self.is_active():
            self._had_focus_since_show = True
            self._in_wm_drag = False
            self._cancel_blur_hide()
            return

        now = time.monotonic()
        if not should_auto_hide_on_blur(
            is_visible=self.is_visible(),
            is_active=self.is_active(),
            had_focus_since_show=self._had_focus_since_show,
            elapsed_since_show=now - self._shown_at,
            in_wm_drag=self._in_wm_drag,
            pointer_pressed=self._pointer_pressed,
        ):
            return

        self._cancel_blur_hide()
        self._blur_hide_timeout_id = GLib.timeout_add(140, self._on_blur_hide_timeout)

    def _on_blur_hide_timeout(self) -> bool:
        self._blur_hide_timeout_id = None
        now = time.monotonic()
        if should_auto_hide_on_blur(
            is_visible=self.is_visible(),
            is_active=self.is_active(),
            had_focus_since_show=self._had_focus_since_show,
            elapsed_since_show=now - self._shown_at,
            in_wm_drag=self._in_wm_drag,
            pointer_pressed=self._pointer_pressed,
        ):
            self.hide_overlay()
        return False

    def shutdown_backends(self) -> None:
        self._quitting = True
        self._cancel_blur_hide()
        self._stop_metering()
        if self._cetra_monitor is not None:
            self._cetra_monitor.cancel()
            self._cetra_monitor = None
        self._backend.stop_watching()
        self._cast_backend.stop()

    def _sync_metering_active(self) -> None:
        should_meter = self.is_visible() and self._stack.get_visible_child_name() == "mixer"
        if should_meter:
            self._level_monitor.sync_channels(
                self._mixer_view.visible_channels(self._state, self._config),
                self._state.default_sink_name,
            )
            self._level_monitor.set_active(True)
            if self._meter_tick_id is None:
                self._last_meter_tick = time.monotonic()
                self._meter_tick_id = GLib.timeout_add(33, self._on_meter_tick)
        else:
            self._stop_metering()

    def _stop_metering(self) -> None:
        self._level_monitor.set_active(False)
        if self._meter_tick_id is not None:
            GLib.source_remove(self._meter_tick_id)
            self._meter_tick_id = None
        self._mixer_view.update_levels({}, 1.0)

    def _on_meter_tick(self) -> bool:
        now = time.monotonic()
        dt = max(0.01, min(0.1, now - self._last_meter_tick))
        self._last_meter_tick = now
        levels = self._level_monitor.get_levels()
        self._mixer_view.update_levels(levels, dt)
        return True

    def _max_window_width(self) -> int:
        display = Gdk.Display.get_default()
        if display is not None:
            monitors = display.get_monitors()
            if monitors.get_n_items() > 0:
                monitor = monitors.get_item(0)
                if monitor is not None:
                    geom = monitor.get_geometry()
                    if geom.width > 0:
                        return max(680, geom.width - 64)
        return 1800

    def _update_max_width_from_monitor(self) -> None:
        self._mixer_view.set_max_content_width(self._max_window_width())

    def _expand_to_fit_mixer(self, force: bool = False) -> None:
        if not force and self._stack.get_visible_child_name() != "mixer":
            return
        max_w = self._max_window_width()
        self._mixer_view.set_max_content_width(max_w)
        needed_w = max(680, min(self._mixer_view.preferred_width() + 2, max_w))
        current_w = self.get_width()
        current_h = self.get_height() if self.get_height() > 0 else 560
        if force or needed_w != current_w:
            self.set_default_size(needed_w, current_h)

    def _handle_mode_changed(self, group: Adw.ToggleGroup, _param: object) -> None:
        active = group.get_active_name()
        if active in ("mixer", "config"):
            self._stack.set_visible_child_name(active)
            if active == "mixer":
                self._expand_to_fit_mixer()
            self._sync_metering_active()

    def _handle_key_pressed(
        self, _ctrl: Gtk.EventControllerKey, keyval: int, _keycode: int, _state: Gdk.ModifierType
    ) -> bool:
        if keyval == Gdk.KEY_Escape:
            self.hide_overlay()
            return True
        return False

    def _handle_visible_notify(self, *_args: object) -> None:
        self._sync_metering_active()

    def _handle_close(self, *_args: object) -> bool:
        if self._quitting:
            self.shutdown_backends()
            return False
        self.hide_overlay()
        return True

    def _schedule_refresh_from_thread(self) -> None:
        GLib.idle_add(self._schedule_debounced_refresh)

    def _schedule_debounced_refresh(self) -> bool:
        if not self._refresh_scheduled:
            self._refresh_scheduled = True
            GLib.timeout_add(75, self._run_debounced_refresh)
        return False

    def _run_debounced_refresh(self) -> bool:
        self._refresh_scheduled = False
        self._trigger_async_refresh()
        return False

    def _trigger_async_refresh(self, wait_for_cast: bool = False) -> None:
        if self._fetch_in_flight:
            self._fetch_pending = True
            self._fetch_pending_wait_cast = self._fetch_pending_wait_cast or wait_for_cast
            return
        self._fetch_in_flight = True
        self._fetch_pending = False
        self._fetch_pending_wait_cast = False

        def _worker() -> None:
            pw_state = self._backend.fetch_state()
            cetra_buds = read_cetra_buds()
            if wait_for_cast:
                self._cast_backend.wait_initial_ready(timeout=0.18)
            cast_outputs = self._cast_backend.get_channels()

            def _with_cetra_badge(ch: AudioChannel) -> AudioChannel:
                badge = cetra_status_label(ch.key, cetra_buds)
                if not badge:
                    return ch
                return AudioChannel(
                    **{**ch.__dict__, "subtitle": badge},
                )

            merged = MixerState(
                apps=pw_state.apps,
                inputs=tuple(_with_cetra_badge(ch) for ch in pw_state.inputs),
                outputs=tuple(_with_cetra_badge(ch) for ch in pw_state.outputs) + cast_outputs,
                cards=pw_state.cards,
                default_sink_name=pw_state.default_sink_name,
                default_source_name=pw_state.default_source_name,
                default_sink_index=pw_state.default_sink_index,
                cetra_buds=cetra_buds,
                error=pw_state.error,
            )
            GLib.idle_add(self._apply_state, merged)

        threading.Thread(target=_worker, name="pipewire-fetch", daemon=True).start()

    def _apply_state(self, state: MixerState) -> bool:
        self._fetch_in_flight = False

        # Merge live PipeWire app streams into our fixed-position rolling 5-app window.
        updated_slots, rolled_apps, pending_apply = merge_rolling_apps(
            self._config.recent_apps,
            state.apps,
            seen_stream_indices=self._seen_app_stream_indices,
        )
        self._seen_app_stream_indices = {
            idx for ch in rolled_apps for idx in ch.stream_indices
        }
        def _slot_sig(items):
            return [
                (s.slot_key, s.display_name, s.volume_percent, s.muted, s.pending_apply)
                for s in items
            ]

        config_dirty = False
        if _slot_sig(updated_slots) != _slot_sig(self._config.recent_apps):
            config_dirty = True
        self._config.recent_apps = updated_slots

        state = MixerState(
            apps=rolled_apps,
            inputs=state.inputs,
            outputs=state.outputs,
            cards=state.cards,
            default_sink_name=state.default_sink_name,
            default_source_name=state.default_source_name,
            default_sink_index=state.default_sink_index,
            cetra_buds=state.cetra_buds,
            error=state.error,
        )
        self._state = state

        # Apply any volume/mute adjustments the user made while an app was idle.
        if pending_apply:
            max_vol = self._config.max_volume

            def _apply_saved_app_prefs() -> None:
                for live_ch, saved_slot in pending_apply:
                    self._backend.set_volume(live_ch, saved_slot.volume_percent, max_vol)
                    self._backend.set_mute(live_ch, saved_slot.muted)

            self._run_backend_action(_apply_saved_app_prefs)

        # Remember active device names & non-off card profiles so Config stays helpful.
        for ch in state.outputs:
            if self._config.device_labels.get(ch.key) != {"label": ch.display_name, "kind": "output"}:
                self._config.remember_device(ch.key, ch.display_name, "output")
                config_dirty = True
        for ch in state.inputs:
            if self._config.device_labels.get(ch.key) != {"label": ch.display_name, "kind": "input"}:
                self._config.remember_device(ch.key, ch.display_name, "input")
                config_dirty = True
        for card in state.cards:
            if card.is_enabled and self._config.last_card_profiles.get(card.name) != card.active_profile:
                self._config.last_card_profiles[card.name] = card.active_profile
                config_dirty = True
        known_cast = self._cast_backend.get_known_device_records()
        if known_cast and known_cast != self._config.known_cast_devices:
            self._config.known_cast_devices = known_cast
            config_dirty = True
        if config_dirty:
            self._config_store.save(self._config)

        self._mixer_view.sync(state, self._config)
        self._config_view.sync(state, self._config)
        self._expand_to_fit_mixer()
        self._sync_metering_active()

        # Enforce single-active-microphone invariant & transfer unmuted state on default mic switch.
        to_mute, to_unmute, next_preferred = reconcile_exclusive_inputs(
            state.inputs,
            default_source_name=state.default_source_name,
            prev_default_source_name=self._prev_default_source_name,
            preferred_key=self._last_unmuted_input_key,
            cetra_buds=state.cetra_buds,
            muted_all_by_user=self._muted_all_inputs_by_user,
        )
        self._prev_default_source_name = state.default_source_name
        self._last_unmuted_input_key = next_preferred
        if next_preferred is not None:
            self._muted_all_inputs_by_user = False
        if to_mute or to_unmute:
            def _apply_mic_handoff() -> None:
                for ch in to_mute:
                    self._backend.set_mute(ch, True)
                for ch in to_unmute:
                    self._backend.set_mute(ch, False)

            self._run_backend_action(_apply_mic_handoff)

        if self._fetch_pending:
            wait_cast = self._fetch_pending_wait_cast
            self._trigger_async_refresh(wait_for_cast=wait_cast)
            return False

        if self._pending_show is not None:
            self._reveal_pending_window()
        return False

    def _run_backend_action(self, fn: Callable[[], object]) -> None:
        def _worker() -> None:
            fn()
            self._schedule_refresh_from_thread()

        threading.Thread(target=_worker, daemon=True).start()

    def _update_idle_app_slot(
        self,
        slot_key: str,
        *,
        volume_percent: int | None = None,
        muted: bool | None = None,
    ) -> None:
        changed = False
        for slot in self._config.recent_apps:
            if slot.slot_key == slot_key:
                if volume_percent is not None:
                    slot.volume_percent = max(0, min(self._config.max_volume, volume_percent))
                    slot.pending_apply = True
                    changed = True
                if muted is not None:
                    slot.muted = muted
                    slot.pending_apply = True
                    changed = True
                break
        if changed:
            self._config_store.save(self._config)
            live_apps = tuple(ch for ch in self._state.apps if not ch.is_idle)
            _slots, rolled_apps, _pending = merge_rolling_apps(self._config.recent_apps, live_apps)
            self._state = MixerState(**{**self._state.__dict__, "apps": rolled_apps})
            self._mixer_view.sync(self._state, self._config)

    def _record_live_app_pref(
        self,
        slot_key: str,
        *,
        volume_percent: int | None = None,
        muted: bool | None = None,
    ) -> None:
        changed = False
        for slot in self._config.recent_apps:
            if slot.slot_key == slot_key:
                if volume_percent is not None:
                    val = max(0, min(self._config.max_volume, int(round(volume_percent))))
                    if slot.volume_percent != val:
                        slot.volume_percent = val
                        changed = True
                if muted is not None and slot.muted != muted:
                    slot.muted = muted
                    changed = True
                break
        if changed:
            self._config_store.save(self._config)

    def _handle_volume_change(self, channel: AudioChannel, percent: int) -> None:
        if channel.kind == "app":
            if channel.is_idle:
                self._update_idle_app_slot(channel.key, volume_percent=percent)
                return
            self._record_live_app_pref(channel.key, volume_percent=percent)
        if self._cast_backend.handles(channel.key):
            self._run_backend_action(lambda: self._cast_backend.set_volume(channel.key, percent))
            return
        max_vol = self._config.max_volume
        self._run_backend_action(lambda: self._backend.set_volume(channel, percent, max_vol))

    def _handle_default_click(self, channel: AudioChannel) -> None:
        if self._cast_backend.handles(channel.key):
            return
        if channel.kind == "app":
            if channel.is_idle:
                self._update_idle_app_slot(channel.key, volume_percent=100)
                return
            self._record_live_app_pref(channel.key, volume_percent=100)
        if channel.kind == "input":
            any_unmuted = any(not ch.muted for ch in self._state.inputs)
            others = [ch for ch in self._state.inputs if ch.key != channel.key and not ch.muted]
            if any_unmuted:
                self._last_unmuted_input_key = channel.key

            def _switch_input_default() -> None:
                self._backend.set_default(channel, self._state.default_sink_name)
                if any_unmuted:
                    for other in others:
                        self._backend.set_mute(other, True)
                    if channel.muted:
                        self._backend.set_mute(channel, False)

            self._run_backend_action(_switch_input_default)
            return

        default_sink = self._state.default_sink_name
        self._run_backend_action(lambda: self._backend.set_default(channel, default_sink))

    def _handle_mono_toggle(self, channel: AudioChannel, active: bool) -> None:
        if self._cast_backend.handles(channel.key) or channel.is_mono_hardware:
            return
        if active:
            self._config.mono_locked_keys.add(channel.key)
            self._config_store.save(self._config)
            self._mixer_view.sync(self._state, self._config)
            max_vol = self._config.max_volume
            self._run_backend_action(lambda: self._backend.center_mono(channel, max_vol))
        else:
            self._config.mono_locked_keys.discard(channel.key)
            self._config_store.save(self._config)
            self._mixer_view.sync(self._state, self._config)

    def _handle_mute_toggle(self, channel: AudioChannel, muted: bool) -> None:
        if channel.kind == "app":
            if channel.is_idle:
                self._update_idle_app_slot(channel.key, muted=muted)
                return
            self._record_live_app_pref(channel.key, muted=muted)
        if self._cast_backend.handles(channel.key):
            self._run_backend_action(lambda: self._cast_backend.set_mute(channel.key, muted))
            return

        if channel.kind == "input":
            if not muted:
                self._muted_all_inputs_by_user = False
                self._last_unmuted_input_key = channel.key
                others = [ch for ch in self._state.inputs if ch.key != channel.key and not ch.muted]

                def _unmute_exclusive() -> None:
                    for other in others:
                        self._backend.set_mute(other, True)
                    self._backend.set_mute(channel, False)

                self._run_backend_action(_unmute_exclusive)
                return
            other_unmuted = any(ch.key != channel.key and not ch.muted for ch in self._state.inputs)
            if not other_unmuted:
                self._muted_all_inputs_by_user = True
            if self._last_unmuted_input_key == channel.key:
                self._last_unmuted_input_key = None

        self._run_backend_action(lambda: self._backend.set_mute(channel, muted))

    def _handle_amplification_change(self, enabled: bool) -> None:
        self._config.amplification = enabled
        self._config_store.save(self._config)
        # If over-amplification is turned off, clamp any channels above 100% back to 100%.
        if not enabled:
            over_channels = [
                ch
                for ch in (*self._state.apps, *self._state.inputs, *self._state.outputs)
                if ch.volume_percent > 100
            ]
            if over_channels:
                self._run_backend_action(
                    lambda: [self._backend.set_volume(ch, 100, 100) for ch in over_channels]
                )
        self._mixer_view.sync(self._state, self._config)

    def _handle_device_visibility_change(self, device_key: str, visible: bool) -> None:
        self._config.set_device_visible(device_key, visible)
        self._config_store.save(self._config)
        self._mixer_view.sync(self._state, self._config)
        self._config_view.sync(self._state, self._config)
        self._expand_to_fit_mixer()

    def _handle_card_profile_change(self, card_name: str, profile_name: str) -> None:
        if profile_name != "off":
            self._config.last_card_profiles[card_name] = profile_name
            self._config_store.save(self._config)
        self._run_backend_action(lambda: self._backend.set_card_profile(card_name, profile_name))

    def _handle_card_power_toggle(self, card: AudioCard, enabled: bool) -> None:
        if not enabled:
            if card.active_profile != "off":
                self._config.last_card_profiles[card.name] = card.active_profile
                self._config_store.save(self._config)
            self._run_backend_action(lambda: self._backend.set_card_profile(card.name, "off"))
            return

        # Restore previous non-off profile, or fall back to the first available non-off profile.
        available_names = [p.name for p in card.profiles if p.name != "off" and p.available]
        preferred = self._config.last_card_profiles.get(card.name)
        if preferred and preferred in available_names:
            target = preferred
        elif available_names:
            target = available_names[0]
        else:
            non_off = [p.name for p in card.profiles if p.name != "off"]
            target = non_off[0] if non_off else "off"
        self._run_backend_action(lambda: self._backend.set_card_profile(card.name, target))


def _extract_startup_token(command_line: Gio.ApplicationCommandLine) -> str | None:
    token = command_line.getenv("XDG_ACTIVATION_TOKEN") or command_line.getenv("DESKTOP_STARTUP_ID")
    if token:
        return str(token)
    platform_data = command_line.get_platform_data()
    if platform_data is not None:
        unpacked = platform_data.unpack()
        if isinstance(unpacked, dict):
            raw = unpacked.get("desktop-startup-id") or unpacked.get("activation-token")
            if isinstance(raw, str) and raw:
                return raw
    return None


class SoundMixerApplication(Adw.Application):
    """Single-instance background overlay application (no tray icon, hidden when unfocused)."""

    def __init__(self) -> None:
        super().__init__(
            application_id=APP_ID,
            flags=Gio.ApplicationFlags.HANDLES_COMMAND_LINE,
        )
        self._window: MixerWindow | None = None
        self._css_loaded = False
        self._holding = False

    def _load_css(self) -> None:
        if self._css_loaded:
            return
        css_path = Path(__file__).with_name("style.css")
        provider = Gtk.CssProvider()
        provider.load_from_path(str(css_path))
        display = Gdk.Display.get_default()
        if display is not None:
            Gtk.StyleContext.add_provider_for_display(
                display, provider, Gtk.STYLE_PROVIDER_PRIORITY_APPLICATION
            )
        self._css_loaded = True

    def _ensure_initialized(self) -> MixerWindow:
        self._load_css()
        if not self._holding:
            self.hold()
            self._holding = True

        if self._window is None:
            config_store = ConfigStore()
            initial_cfg = config_store.load()
            self._window = MixerWindow(
                self,
                PipeWireBackend(),
                CastBackend(initial_devices=initial_cfg.known_cast_devices),
                config_store,
            )

            hide_action = Gio.SimpleAction.new("hide", None)
            hide_action.connect("activate", lambda *_: self._hide_window())
            self.add_action(hide_action)
            self.set_accels_for_action("app.hide", ["<Primary>w"])

            quit_action = Gio.SimpleAction.new("quit", None)
            quit_action.connect("activate", lambda *_: self._quit_app())
            self.add_action(quit_action)
            self.set_accels_for_action("app.quit", ["<Primary>q"])

        return self._window

    def _toggle_window(self, startup_id: str | None = None, mode: str | None = None) -> None:
        win = self._ensure_initialized()
        if should_toggle_hide(win.is_visible(), win.is_active()):
            win.hide_overlay()
        else:
            win.show_overlay(startup_id=startup_id, mode=mode)

    def _hide_window(self) -> None:
        if self._window is not None:
            self._window.hide_overlay()

    def _quit_app(self) -> None:
        if self._window is not None:
            self._window.shutdown_backends()
            self._window.destroy()
            self._window = None
        if self._holding:
            self.release()
            self._holding = False
        self.quit()

    def do_activate(self) -> None:
        win = self._ensure_initialized()
        win.show_overlay()

    def do_command_line(self, command_line: Gio.ApplicationCommandLine) -> int:
        args = command_line.get_arguments()[1:]
        token = _extract_startup_token(command_line)
        win = self._ensure_initialized()

        if "--quit" in args:
            self._quit_app()
            return 0

        if "--background" in args or "--tray" in args:
            # Start silently in the background, invisible in Alt+Tab until Super+G.
            return 0

        mode: str | None = None
        if "--config" in args:
            mode = "config"
        elif "--mixer" in args:
            mode = "mixer"

        if "--toggle" in args:
            self._toggle_window(startup_id=token, mode=mode)
        else:
            win.show_overlay(startup_id=token, mode=mode)
        return 0

    def do_shutdown(self) -> None:
        if self._window is not None:
            self._window.shutdown_backends()
        Adw.Application.do_shutdown(self)


def main(argv: list[str] | None = None) -> int:
    args = list(sys.argv if argv is None else argv)
    app = SoundMixerApplication()
    return int(app.run(args))
