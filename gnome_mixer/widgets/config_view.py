"""Config view: Over-Amplification, Device mixer visibility toggles, and PipeWire Cards."""

from __future__ import annotations

from typing import Callable

import gi

gi.require_version("Gtk", "4.0")
gi.require_version("Adw", "1")
from gi.repository import Adw, Gtk

from ..config import AMPLIFIED_MAX_VOLUME, MixerConfig
from ..models import AudioCard, MixerState
from ..omni_state import cetra_status_label


class ConfigView(Adw.PreferencesPage):
    """Configuration page for Amplification, Device visibility, and Hardware Cards."""

    def __init__(
        self,
        on_amplification_change: Callable[[bool], None],
        on_device_visibility_change: Callable[[str, bool], None],
        on_card_profile_change: Callable[[str, str], None],
        on_card_power_toggle: Callable[[AudioCard, bool], None],
    ) -> None:
        super().__init__()
        self._on_amplification_change = on_amplification_change
        self._on_device_visibility_change = on_device_visibility_change
        self._on_card_profile_change = on_card_profile_change
        self._on_card_power_toggle = on_card_power_toggle
        self._updating_ui = False

        # Group 1: Amplification
        amp_group = Adw.PreferencesGroup(title="Sound Levels")
        self._amp_row = Adw.SwitchRow(
            title="Over-Amplification",
            subtitle=f"Allow volume sliders up to {AMPLIFIED_MAX_VOLUME}%",
        )
        self._amp_row.connect("notify::active", self._handle_amp_changed)
        amp_group.add(self._amp_row)
        self.add(amp_group)

        # Group 2: Devices (show/hide sliders in Mixer)
        self._devices_group = Adw.PreferencesGroup(
            title="Devices",
            description="Toggle which hardware inputs and outputs appear in the Mixer",
        )
        self._device_rows: list[Gtk.Widget] = []
        self._last_device_signature: tuple[object, ...] = ()
        self.add(self._devices_group)

        # Group 3: Cards (PipeWire card power & profile selection)
        self._cards_group = Adw.PreferencesGroup(
            title="Cards",
            description="Turn hardware audio cards on or off and select their active profile",
        )
        self._card_rows: list[Gtk.Widget] = []
        self._last_card_signature: tuple[object, ...] = ()
        self.add(self._cards_group)

    def sync(self, state: MixerState, config: MixerConfig) -> None:
        self._updating_ui = True
        try:
            if self._amp_row.get_active() != config.amplification:
                self._amp_row.set_active(config.amplification)

            self._sync_devices(state, config)
            self._sync_cards(state)
        finally:
            self._updating_ui = False

    def _sync_devices(self, state: MixerState, config: MixerConfig) -> None:
        entries: list[tuple[str, str, str, bool]] = []
        seen_keys: set[str] = set()

        for ch in state.outputs:
            seen_keys.add(ch.key)
            parts = ["Output"]
            if ch.is_network:
                parts.append(ch.subtitle)
            else:
                if ch.is_default:
                    parts.append("Default")
                cetra_badge = cetra_status_label(ch.key, state.cetra_buds)
                if cetra_badge:
                    parts.append(cetra_badge)
            entries.append((ch.key, ch.display_name, " · ".join(parts), config.is_device_visible(ch.key)))

        for ch in state.inputs:
            seen_keys.add(ch.key)
            parts = ["Input"]
            if ch.is_default:
                parts.append("Default")
            cetra_badge = cetra_status_label(ch.key, state.cetra_buds)
            if cetra_badge:
                parts.append(cetra_badge)
            entries.append((ch.key, ch.display_name, " · ".join(parts), config.is_device_visible(ch.key)))

        # Keep previously hidden devices reachable even when disconnected/card is off.
        for hidden_key in sorted(config.hidden_devices):
            if hidden_key not in seen_keys:
                meta = config.device_labels.get(hidden_key, {})
                label = meta.get("label", hidden_key)
                kind = "Input" if meta.get("kind") == "input" else "Output"
                entries.append((hidden_key, label, f"{kind} · Disconnected", False))

        signature = tuple(entries)
        if signature == self._last_device_signature:
            return
        self._last_device_signature = signature

        for row in self._device_rows:
            self._devices_group.remove(row)
        self._device_rows.clear()

        if not entries:
            empty_row = Adw.ActionRow(title="No active audio devices", subtitle="Enable a card below to add devices")
            self._devices_group.add(empty_row)
            self._device_rows.append(empty_row)
            return

        for key, label, subtitle, visible in entries:
            row = Adw.SwitchRow(title=label, subtitle=subtitle)
            row.set_active(visible)
            row.connect("notify::active", self._make_device_handler(key))
            self._devices_group.add(row)
            self._device_rows.append(row)

    def _sync_cards(self, state: MixerState) -> None:
        signature = tuple(
            (
                card.name,
                card.display_name,
                card.active_profile,
                tuple((p.name, p.description) for p in card.profiles),
            )
            for card in state.cards
        )
        if signature == self._last_card_signature:
            return
        self._last_card_signature = signature

        for row in self._card_rows:
            self._cards_group.remove(row)
        self._card_rows.clear()

        if not state.cards:
            empty_row = Adw.ActionRow(title="No audio cards detected")
            self._cards_group.add(empty_row)
            self._card_rows.append(empty_row)
            return

        for card in state.cards:
            combo = Adw.ComboRow(title=card.display_name)
            profile_descriptions = [p.description for p in card.profiles]
            profile_names = [p.name for p in card.profiles]
            model = Gtk.StringList.new(profile_descriptions)
            combo.set_model(model)

            try:
                active_idx = profile_names.index(card.active_profile)
            except ValueError:
                active_idx = 0
            combo.set_selected(active_idx)
            combo.connect("notify::selected", self._make_profile_handler(card.name, profile_names))

            # Inline On/Off switch right on the card row so toggling a card adds/removes its sliders.
            power_switch = Gtk.Switch()
            power_switch.set_valign(Gtk.Align.CENTER)
            power_switch.set_active(card.is_enabled)
            power_switch.set_tooltip_text(
                f"Turn {card.display_name} off" if card.is_enabled else f"Turn {card.display_name} on"
            )
            power_switch.connect("notify::active", self._make_card_power_handler(card))
            combo.add_suffix(power_switch)

            self._cards_group.add(combo)
            self._card_rows.append(combo)

    def _handle_amp_changed(self, row: Adw.SwitchRow, _param: object) -> None:
        if self._updating_ui:
            return
        self._on_amplification_change(row.get_active())

    def _make_device_handler(self, device_key: str) -> Callable[[Adw.SwitchRow, object], None]:
        def _handler(row: Adw.SwitchRow, _param: object) -> None:
            if self._updating_ui:
                return
            self._on_device_visibility_change(device_key, row.get_active())

        return _handler

    def _make_profile_handler(
        self, card_name: str, profile_names: list[str]
    ) -> Callable[[Adw.ComboRow, object], None]:
        def _handler(row: Adw.ComboRow, _param: object) -> None:
            if self._updating_ui:
                return
            idx = row.get_selected()
            if 0 <= idx < len(profile_names):
                self._on_card_profile_change(card_name, profile_names[idx])

        return _handler

    def _make_card_power_handler(self, card: AudioCard) -> Callable[[Gtk.Switch, object], None]:
        def _handler(switch: Gtk.Switch, _param: object) -> None:
            if self._updating_ui:
                return
            self._on_card_power_toggle(card, switch.get_active())

        return _handler
