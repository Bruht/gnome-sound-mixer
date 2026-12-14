"""Mixer view arranging Apps | Inputs | Output vertical faders from left to right."""

from __future__ import annotations

from typing import Callable

import gi

gi.require_version("Gtk", "4.0")
gi.require_version("Adw", "1")
from gi.repository import Gtk

from ..config import MixerConfig
from ..models import AudioChannel, MixerState
from ..omni_state import is_cetra_hidden_in_case
from .channel_strip import ChannelStrip


class _CategorySection(Gtk.Box):
    """One category column (Apps, Inputs, or Output) holding horizontal vertical strips."""

    def __init__(self, title: str, empty_message: str) -> None:
        super().__init__(orientation=Gtk.Orientation.VERTICAL, spacing=12)
        self.add_css_class("mixer-section")
        self.set_vexpand(True)

        header = Gtk.Label(label=title)
        header.add_css_class("mixer-section-title")
        header.set_halign(Gtk.Align.START)
        self.append(header)

        self._strips_box = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=10)
        self._strips_box.set_vexpand(True)
        self.append(self._strips_box)

        self._empty_card = Gtk.Box(orientation=Gtk.Orientation.VERTICAL)
        self._empty_card.add_css_class("card")
        self._empty_card.add_css_class("empty-strip-card")
        self._empty_card.set_size_request(168, -1)
        self._empty_card.set_vexpand(True)
        self._empty_card.set_valign(Gtk.Align.FILL)

        empty_label = Gtk.Label(label=empty_message)
        empty_label.add_css_class("dim-label")
        empty_label.set_wrap(True)
        empty_label.set_justify(Gtk.Justification.CENTER)
        empty_label.set_vexpand(True)
        empty_label.set_valign(Gtk.Align.CENTER)
        self._empty_card.append(empty_label)

        self._strips: dict[str, ChannelStrip] = {}
        self._ordered_keys: list[str] = []
        self._showing_empty = False
        self._show_empty()

    def _show_empty(self) -> None:
        if not self._showing_empty:
            self._strips_box.append(self._empty_card)
            self._showing_empty = True

    def _hide_empty(self) -> None:
        if self._showing_empty:
            self._strips_box.remove(self._empty_card)
            self._showing_empty = False

    def sync(
        self,
        channels: list[AudioChannel],
        config: MixerConfig,
        on_volume_change: Callable[[AudioChannel, int], None],
        on_default_click: Callable[[AudioChannel], None],
        on_mono_toggle: Callable[[AudioChannel, bool], None],
        on_mute_toggle: Callable[[AudioChannel, bool], None],
    ) -> None:
        new_keys = [ch.key for ch in channels]

        if not channels:
            for strip in self._strips.values():
                self._strips_box.remove(strip)
            self._strips.clear()
            self._ordered_keys = []
            self._show_empty()
            return

        self._hide_empty()

        # Fast path: same strips in same order — update in place with zero layout churn.
        if new_keys == self._ordered_keys:
            for ch in channels:
                self._strips[ch.key].update_channel(
                    ch,
                    max_volume=config.max_volume,
                    mono_locked=(ch.key in config.mono_locked_keys),
                )
            return

        # Remove departed strips
        new_key_set = set(new_keys)
        for old_key in list(self._strips.keys()):
            if old_key not in new_key_set:
                self._strips_box.remove(self._strips.pop(old_key))

        # Add new strips or update existing ones, keeping exact order
        prev_widget: Gtk.Widget | None = None
        for ch in channels:
            mono_locked = ch.key in config.mono_locked_keys
            strip = self._strips.get(ch.key)
            if strip is None:
                strip = ChannelStrip(
                    channel=ch,
                    max_volume=config.max_volume,
                    mono_locked=mono_locked,
                    on_volume_change=on_volume_change,
                    on_default_click=on_default_click,
                    on_mono_toggle=on_mono_toggle,
                    on_mute_toggle=on_mute_toggle,
                )
                self._strips[ch.key] = strip
                if prev_widget is None:
                    self._strips_box.prepend(strip)
                else:
                    self._strips_box.insert_child_after(strip, prev_widget)
            else:
                strip.update_channel(ch, max_volume=config.max_volume, mono_locked=mono_locked)
                self._strips_box.reorder_child_after(strip, prev_widget)
            prev_widget = strip

        self._ordered_keys = new_keys

    def iter_strips(self) -> list[tuple[str, ChannelStrip]]:
        return list(self._strips.items())


class MixerView(Gtk.Box):
    """Single-scroll horizontal mixer board with Apps, Inputs, and Output categories."""

    def __init__(
        self,
        on_volume_change: Callable[[AudioChannel, int], None],
        on_default_click: Callable[[AudioChannel], None],
        on_mono_toggle: Callable[[AudioChannel, bool], None],
        on_mute_toggle: Callable[[AudioChannel, bool], None],
    ) -> None:
        super().__init__(orientation=Gtk.Orientation.VERTICAL, spacing=0)
        self.set_vexpand(True)
        self.set_hexpand(True)

        self._on_volume_change = on_volume_change
        self._on_default_click = on_default_click
        self._on_mono_toggle = on_mono_toggle
        self._on_mute_toggle = on_mute_toggle

        self._error_banner = Gtk.Label()
        self._error_banner.add_css_class("error-banner")
        self._error_banner.set_wrap(True)
        self._error_banner.set_visible(False)
        self.append(self._error_banner)

        self._scroller = Gtk.ScrolledWindow()
        self._scroller.set_policy(Gtk.PolicyType.AUTOMATIC, Gtk.PolicyType.NEVER)
        self._scroller.set_propagate_natural_width(True)
        self._scroller.set_vexpand(True)
        self._scroller.set_hexpand(True)
        self.append(self._scroller)

        self._board = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=16)
        self._board.add_css_class("mixer-board")
        self._board.set_vexpand(True)
        self._board.set_hexpand(True)
        self._scroller.set_child(self._board)

        self._apps_section = _CategorySection("Apps", "No active apps")
        self._inputs_section = _CategorySection("Inputs", "No inputs enabled")
        self._outputs_section = _CategorySection("Output", "No outputs enabled")

        sep1 = Gtk.Separator(orientation=Gtk.Orientation.VERTICAL)
        sep1.add_css_class("mixer-divider")
        sep2 = Gtk.Separator(orientation=Gtk.Orientation.VERTICAL)
        sep2.add_css_class("mixer-divider")

        self._board.append(self._apps_section)
        self._board.append(sep1)
        self._board.append(self._inputs_section)
        self._board.append(sep2)
        self._board.append(self._outputs_section)

    def set_max_content_width(self, width: int) -> None:
        self._scroller.set_max_content_width(max(680, width))

    def preferred_width(self) -> int:
        _min_w, nat_w, _min_b, _nat_b = self._board.measure(Gtk.Orientation.HORIZONTAL, -1)
        return int(nat_w)

    @staticmethod
    def _is_device_shown(ch: AudioChannel, state: MixerState, config: MixerConfig) -> bool:
        return config.is_device_visible(ch.key) and not is_cetra_hidden_in_case(
            ch.key, state.cetra_buds
        )

    def sync(self, state: MixerState, config: MixerConfig) -> None:
        if state.error:
            self._error_banner.set_text(state.error)
            self._error_banner.set_visible(True)
            return
        self._error_banner.set_visible(False)

        visible_inputs = [ch for ch in state.inputs if self._is_device_shown(ch, state, config)]
        visible_outputs = [ch for ch in state.outputs if self._is_device_shown(ch, state, config)]

        self._apps_section.sync(
            list(state.apps),
            config,
            self._on_volume_change,
            self._on_default_click,
            self._on_mono_toggle,
            self._on_mute_toggle,
        )
        self._inputs_section.sync(
            visible_inputs,
            config,
            self._on_volume_change,
            self._on_default_click,
            self._on_mono_toggle,
            self._on_mute_toggle,
        )
        self._outputs_section.sync(
            visible_outputs,
            config,
            self._on_volume_change,
            self._on_default_click,
            self._on_mono_toggle,
            self._on_mute_toggle,
        )

    def visible_channels(self, state: MixerState, config: MixerConfig) -> list[AudioChannel]:
        return [
            *state.apps,
            *(ch for ch in state.inputs if self._is_device_shown(ch, state, config)),
            *(ch for ch in state.outputs if self._is_device_shown(ch, state, config)),
        ]

    def update_levels(self, levels: dict[str, float], dt: float) -> None:
        for section in (self._apps_section, self._inputs_section, self._outputs_section):
            for key, strip in section.iter_strips():
                strip.set_audio_level(levels.get(key, 0.0))
                strip.step_wave(dt)
