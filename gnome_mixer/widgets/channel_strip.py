"""Vertical channel strip widget with slider and DEFAULT | MONO | MUTE controls."""

from __future__ import annotations

from typing import Callable

import gi

gi.require_version("Gtk", "4.0")
gi.require_version("Adw", "1")
from gi.repository import GLib, Gtk, Pango

from ..models import AudioChannel
from .slider_wave import SliderWave


class ChannelStrip(Gtk.Box):
    """One vertical audio fader strip for an app stream, input, or output."""

    def __init__(
        self,
        channel: AudioChannel,
        max_volume: int,
        mono_locked: bool,
        on_volume_change: Callable[[AudioChannel, int], None],
        on_default_click: Callable[[AudioChannel], None],
        on_mono_toggle: Callable[[AudioChannel, bool], None],
        on_mute_toggle: Callable[[AudioChannel, bool], None],
    ) -> None:
        super().__init__(orientation=Gtk.Orientation.VERTICAL, spacing=10)
        self.add_css_class("card")
        self.add_css_class("channel-strip")
        self.set_size_request(168, -1)
        self.set_vexpand(True)

        self.channel = channel
        self._max_volume = max_volume
        self._mono_locked = mono_locked
        self._on_volume_change = on_volume_change
        self._on_default_click = on_default_click
        self._on_mono_toggle = on_mono_toggle
        self._on_mute_toggle = on_mute_toggle

        self._updating_ui = False
        self._dragging = False
        self._pending_volume_source_id: int | None = None
        self._pending_volume_value: int | None = None

        # Top percentage readout
        self._pct_label = Gtk.Label(label=f"{channel.volume_percent}%")
        self._pct_label.add_css_class("strip-percent")
        self._pct_label.add_css_class("numeric")
        self._pct_label.set_halign(Gtk.Align.CENTER)
        self.append(self._pct_label)

        # Vertical volume slider (0 at bottom, max_volume at top)
        self._adjustment = Gtk.Adjustment(
            value=min(channel.volume_percent, max_volume),
            lower=0,
            upper=max_volume,
            step_increment=2,
            page_increment=10,
            page_size=0,
        )
        self._scale = Gtk.Scale(orientation=Gtk.Orientation.VERTICAL, adjustment=self._adjustment)
        self._scale.set_inverted(True)
        self._scale.set_draw_value(False)
        self._scale.set_vexpand(True)
        self._scale.set_halign(Gtk.Align.CENTER)
        self._scale.set_size_request(44, 220)
        self._scale.add_css_class("mixer-fader")
        self._scale.connect("value-changed", self._handle_scale_changed)

        # Track pointer press/release so external PipeWire events don't jump the thumb mid-drag.
        press = Gtk.GestureClick()
        press.set_button(0)
        press.set_propagation_phase(Gtk.PropagationPhase.CAPTURE)
        press.connect("pressed", self._handle_drag_start)
        press.connect("released", self._handle_drag_end)
        press.connect("cancel", self._handle_drag_end)
        self._scale.add_controller(press)

        self._update_scale_marks()

        # Overlay minimalistic vertical sound wave hugging both sides of the slider
        slider_overlay = Gtk.Overlay()
        slider_overlay.set_vexpand(True)
        slider_overlay.set_hexpand(True)
        self._wave = SliderWave()
        slider_overlay.set_child(self._wave)
        slider_overlay.add_overlay(self._scale)
        self.append(slider_overlay)

        # Channel name (normalized, centered, fixed 2-line height for crisp row alignment)
        self._name_label = Gtk.Label(label=channel.display_name)
        self._name_label.add_css_class("strip-title")
        self._name_label.set_justify(Gtk.Justification.CENTER)
        self._name_label.set_halign(Gtk.Align.FILL)
        self._name_label.set_wrap(True)
        self._name_label.set_wrap_mode(Pango.WrapMode.WORD_CHAR)
        self._name_label.set_lines(2)
        self._name_label.set_ellipsize(Pango.EllipsizeMode.END)
        self._name_label.set_size_request(-1, 36)
        self.append(self._name_label)

        # Bottom controls: DEFAULT | MONO | MUTE
        controls = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=0)
        controls.add_css_class("linked")
        controls.add_css_class("strip-controls")
        controls.set_halign(Gtk.Align.CENTER)

        self._default_btn = Gtk.ToggleButton(label="DEFAULT")
        self._default_btn.add_css_class("strip-btn")
        self._default_btn.connect("toggled", self._handle_default_toggled)

        self._mono_btn = Gtk.ToggleButton(label="MONO")
        self._mono_btn.add_css_class("strip-btn")
        self._mono_btn.connect("toggled", self._handle_mono_toggled)

        self._mute_btn = Gtk.ToggleButton(label="MUTE")
        self._mute_btn.add_css_class("strip-btn")
        self._mute_btn.connect("toggled", self._handle_mute_toggled)

        controls.append(self._default_btn)
        controls.append(self._mono_btn)
        controls.append(self._mute_btn)
        self.append(controls)

        self.update_channel(channel, max_volume=max_volume, mono_locked=mono_locked)

    def set_audio_level(self, level: float) -> None:
        fill = self._adjustment.get_value() / max(1.0, float(self._max_volume))
        self._wave.set_level(0.0 if self.channel.muted else level, fill)

    def step_wave(self, dt: float) -> bool:
        return self._wave.step(dt)

    def _update_scale_marks(self) -> None:
        self._scale.clear_marks()
        if self._max_volume > 100:
            self._scale.add_mark(100, Gtk.PositionType.RIGHT, "100%")

    def update_channel(self, channel: AudioChannel, max_volume: int, mono_locked: bool) -> None:
        """Refresh widget state in place without destroying the strip."""
        self.channel = channel
        self._mono_locked = mono_locked
        effective_max = (
            min(max_volume, channel.max_volume_cap)
            if channel.max_volume_cap is not None
            else max_volume
        )
        self._updating_ui = True
        try:
            if effective_max != self._max_volume:
                self._max_volume = effective_max
                self._adjustment.set_upper(effective_max)
                self._update_scale_marks()

            if not self._dragging and self._pending_volume_source_id is None:
                display_vol = min(channel.volume_percent, effective_max)
                self._adjustment.set_value(display_vol)
                self._pct_label.set_text(f"{channel.volume_percent}%")

            self._name_label.set_text(channel.display_name)
            tooltip_parts = [channel.display_name]
            if channel.raw_name and channel.raw_name != channel.display_name:
                tooltip_parts.append(channel.raw_name)
            if channel.is_idle:
                tooltip_parts.append("Not currently playing — changes apply next time it plays")
            elif channel.subtitle and channel.subtitle not in ("Output", "Input"):
                tooltip_parts.append(channel.subtitle)
            self._name_label.set_tooltip_text("\n".join(tooltip_parts))

            # Idle visuals (remembered app not currently playing)
            if channel.is_idle:
                self.add_css_class("is-idle")
            else:
                self.remove_css_class("is-idle")

            # Muted visuals
            if channel.muted:
                self.add_css_class("is-muted")
                self._mute_btn.add_css_class("strip-mute-active")
            else:
                self.remove_css_class("is-muted")
                self._mute_btn.remove_css_class("strip-mute-active")
            self._mute_btn.set_active(channel.muted)
            self._mute_btn.set_tooltip_text("Unmute" if channel.muted else "Mute")

            # Over-100% readout highlight
            if channel.volume_percent > 100:
                self._pct_label.add_css_class("is-amplified")
            else:
                self._pct_label.remove_css_class("is-amplified")

            # DEFAULT button
            self._default_btn.set_sensitive(not channel.is_network)
            self._default_btn.set_active(channel.is_default and not channel.is_network)
            if channel.is_default and not channel.is_network:
                self._default_btn.add_css_class("strip-default-active")
            else:
                self._default_btn.remove_css_class("strip-default-active")

            if channel.is_network:
                self._default_btn.set_tooltip_text("Network speaker — audio routes via your PC's AUX output")
            elif channel.kind == "output":
                self._default_btn.set_tooltip_text(
                    "Default output device" if channel.is_default else "Set as default output"
                )
            elif channel.kind == "input":
                self._default_btn.set_tooltip_text(
                    "Default input device" if channel.is_default else "Set as default input"
                )
            elif channel.is_idle:
                self._default_btn.set_tooltip_text(
                    "Set to 100% for next playback"
                    if not channel.is_default
                    else "At 100% for next playback"
                )
            else:
                self._default_btn.set_tooltip_text(
                    "At 100% on default output"
                    if channel.is_default
                    else "Reset to 100% and route to default output"
                )

            # MONO button: disabled on hardware-mono / network speakers; clear toggle on stereo
            can_toggle_mono = not channel.is_mono_hardware and not channel.is_network
            self._mono_btn.set_sensitive(can_toggle_mono)
            mono_active = (
                (channel.is_mono_hardware and not channel.is_network)
                or (can_toggle_mono and mono_locked and channel.is_balanced)
            )
            self._mono_btn.set_active(mono_active)
            if mono_active and can_toggle_mono:
                self._mono_btn.add_css_class("strip-mono-active")
            else:
                self._mono_btn.remove_css_class("strip-mono-active")

            if channel.is_network:
                self._mono_btn.set_tooltip_text("Network speaker master volume (no stereo balance control)")
            elif channel.is_mono_hardware:
                self._mono_btn.set_tooltip_text("Hardware is mono-only")
            elif mono_active:
                self._mono_btn.set_tooltip_text("Mono balance lock ON — click to turn off")
            else:
                self._mono_btn.set_tooltip_text("Center L/R balance & lock channels")
        finally:
            self._updating_ui = False

    def _handle_drag_start(self, *_args: object) -> None:
        self._dragging = True

    def _handle_drag_end(self, *_args: object) -> None:
        self._dragging = False
        if self._pending_volume_value is not None:
            self._flush_pending_volume()

    def _handle_scale_changed(self, _scale: Gtk.Scale) -> None:
        if self._updating_ui:
            return
        value = int(round(self._adjustment.get_value()))
        self._pct_label.set_text(f"{value}%")
        if value > 100:
            self._pct_label.add_css_class("is-amplified")
        else:
            self._pct_label.remove_css_class("is-amplified")

        self._pending_volume_value = value
        if self._pending_volume_source_id is None:
            self._pending_volume_source_id = GLib.timeout_add(35, self._flush_pending_volume)

    def _flush_pending_volume(self) -> bool:
        if self._pending_volume_source_id is not None:
            source_id = self._pending_volume_source_id
            self._pending_volume_source_id = None
            # Only remove if called manually from drag_end rather than the timer callback itself.
            if not self._dragging:
                try:
                    GLib.source_remove(source_id)
                except ValueError:
                    pass
        value = self._pending_volume_value
        self._pending_volume_value = None
        if value is not None:
            self._on_volume_change(self.channel, value)
        return False

    def _handle_default_toggled(self, button: Gtk.ToggleButton) -> None:
        if self._updating_ui:
            return
        # Prevent un-toggling the active default directly; keep visual sync with backend.
        if not button.get_active() and self.channel.is_default:
            self._updating_ui = True
            button.set_active(True)
            self._updating_ui = False
            return
        self._on_default_click(self.channel)

    def _handle_mono_toggled(self, button: Gtk.ToggleButton) -> None:
        if self._updating_ui:
            return
        if self.channel.is_mono_hardware:
            self._updating_ui = True
            button.set_active(True)
            self._updating_ui = False
            return
        self._on_mono_toggle(self.channel, button.get_active())

    def _handle_mute_toggled(self, button: Gtk.ToggleButton) -> None:
        if self._updating_ui:
            return
        self._on_mute_toggle(self.channel, button.get_active())
