"""Rolling fixed-position app slot manager (keeps at least 5 recent apps in stable columns)."""

from __future__ import annotations

import time
from dataclasses import dataclass

from .models import AudioChannel

MIN_RECENT_APP_SLOTS = 5


@dataclass
class RememberedApp:
    """Persisted metadata for one slot in the Apps rolling window."""

    slot_key: str  # Stable key, e.g. "app:youtube music"
    display_name: str
    raw_name: str
    volume_percent: int = 100
    muted: bool = False
    last_active_ts: float = 0.0
    # True if the user changed volume/mute while idle and we should apply it on next playback.
    pending_apply: bool = False

    def to_dict(self) -> dict[str, object]:
        return {
            "slot_key": self.slot_key,
            "display_name": self.display_name,
            "raw_name": self.raw_name,
            "volume_percent": self.volume_percent,
            "muted": self.muted,
            "last_active_ts": self.last_active_ts,
            "pending_apply": self.pending_apply,
        }

    @classmethod
    def from_dict(cls, data: dict[str, object]) -> "RememberedApp | None":
        slot_key = str(data.get("slot_key") or "").strip()
        display_name = str(data.get("display_name") or "").strip()
        if not slot_key or not display_name:
            return None
        try:
            vol = max(0, min(150, int(data.get("volume_percent", 100))))
        except (TypeError, ValueError):
            vol = 100
        try:
            ts = float(data.get("last_active_ts", 0.0))
        except (TypeError, ValueError):
            ts = 0.0
        return cls(
            slot_key=slot_key,
            display_name=display_name,
            raw_name=str(data.get("raw_name") or display_name),
            volume_percent=vol,
            muted=bool(data.get("muted", False)),
            last_active_ts=ts,
            pending_apply=bool(data.get("pending_apply", False)),
        )


def app_slot_key(display_name: str) -> str:
    """Stable slot identifier for an application across PipeWire stream restarts."""
    return f"app:{display_name.strip().lower()}"


def merge_rolling_apps(
    slots: list[RememberedApp],
    live_streams: tuple[AudioChannel, ...],
    now: float | None = None,
    min_slots: int = MIN_RECENT_APP_SLOTS,
    seen_stream_indices: set[int] | None = None,
) -> tuple[list[RememberedApp], tuple[AudioChannel, ...], list[tuple[AudioChannel, RememberedApp]]]:
    """Update fixed-position app slots with live PipeWire streams.

    Rules:
    - Apps already in `slots` stay at their exact column index (no shuffling).
    - New apps fill free slots up to `min_slots`.
    - When `min_slots` is full and a new app starts, it replaces the least-recently-used
      INACTIVE slot in place (leaving all other columns untouched).
    - If more than `min_slots` apps are simultaneously playing, all live apps are shown;
      once extra apps go idle, only inactive slots beyond `min_slots` are trimmed.
    - When a remembered app opens a brand-new PipeWire stream at PipeWire's default
      (100% unmuted) while the user had a custom saved volume/mute, restore the saved
      volume/mute onto the new stream automatically.

    Returns:
      (updated_slots, display_channels, pending_to_apply)
      where `pending_to_apply` lists (live_channel, slot) pairs to apply to PipeWire.
    """
    ts = time.time() if now is None else now
    known_indices = seen_stream_indices if seen_stream_indices is not None else set()

    # Collapse multiple simultaneous streams from the same normalized app into one live channel.
    live_by_key: dict[str, AudioChannel] = {}
    live_order: list[str] = []
    for ch in live_streams:
        skey = app_slot_key(ch.display_name)
        existing = live_by_key.get(skey)
        if existing is None:
            live_by_key[skey] = AudioChannel(
                **{
                    **ch.__dict__,
                    "key": skey,
                    "stream_indices": (ch.index,),
                    "is_idle": False,
                }
            )
            live_order.append(skey)
        else:
            merged_indices = existing.stream_indices + (ch.index,)
            live_by_key[skey] = AudioChannel(
                **{
                    **existing.__dict__,
                    "stream_indices": merged_indices,
                    "muted": existing.muted and ch.muted,
                }
            )

    updated = [RememberedApp(**s.__dict__) for s in slots]
    index_by_key = {s.slot_key: idx for idx, s in enumerate(updated)}
    pending_to_apply: list[tuple[AudioChannel, RememberedApp]] = []

    # 1. Update already-remembered live apps in place at their exact slot index.
    for skey in live_order:
        live_ch = live_by_key[skey]
        if skey in index_by_key:
            slot = updated[index_by_key[skey]]
            slot.display_name = live_ch.display_name
            slot.raw_name = live_ch.raw_name
            slot.last_active_ts = ts

            has_new_stream = any(idx not in known_indices for idx in live_ch.stream_indices)
            has_saved_override = slot.volume_percent != 100 or slot.muted
            stream_is_default = live_ch.volume_percent == 100 and not live_ch.muted

            if slot.pending_apply or (has_new_stream and has_saved_override and stream_is_default):
                pending_to_apply.append((live_ch, RememberedApp(**slot.__dict__)))
                slot.pending_apply = False
                # Keep displayed strip at saved level while PipeWire applies it (no flash to 100%).
                live_by_key[skey] = AudioChannel(
                    **{
                        **live_ch.__dict__,
                        "volume_percent": slot.volume_percent,
                        "channel_percents": (slot.volume_percent, slot.volume_percent),
                        "muted": slot.muted,
                        "is_default": (slot.volume_percent == 100 and live_ch.is_default),
                    }
                )
            else:
                slot.volume_percent = live_ch.volume_percent
                slot.muted = live_ch.muted

    # 2. Place newly seen live apps into free slots or replace least-recently-used idle slot in place.
    for skey in live_order:
        if skey in index_by_key:
            continue
        live_ch = live_by_key[skey]
        new_slot = RememberedApp(
            slot_key=skey,
            display_name=live_ch.display_name,
            raw_name=live_ch.raw_name,
            volume_percent=live_ch.volume_percent,
            muted=live_ch.muted,
            last_active_ts=ts,
            pending_apply=False,
        )
        if len(updated) < min_slots:
            index_by_key[skey] = len(updated)
            updated.append(new_slot)
        else:
            idle_indices = [i for i, s in enumerate(updated) if s.slot_key not in live_by_key]
            if idle_indices:
                victim_idx = min(idle_indices, key=lambda i: updated[i].last_active_ts)
                old_key = updated[victim_idx].slot_key
                del index_by_key[old_key]
                updated[victim_idx] = new_slot
                index_by_key[skey] = victim_idx
            else:
                # All existing slots are actively playing simultaneously — expand beyond min_slots.
                index_by_key[skey] = len(updated)
                updated.append(new_slot)

    # 3. If we expanded above min_slots earlier, trim oldest idle overflow slots back down to min_slots.
    while len(updated) > min_slots:
        idle_indices = [i for i, s in enumerate(updated) if s.slot_key not in live_by_key]
        if not idle_indices:
            break
        victim_idx = min(idle_indices, key=lambda i: updated[i].last_active_ts)
        updated.pop(victim_idx)

    # 4. Build display channels in exact slot order.
    channels: list[AudioChannel] = []
    for slot in updated:
        live_ch = live_by_key.get(slot.slot_key)
        if live_ch is not None:
            channels.append(live_ch)
        else:
            channels.append(
                AudioChannel(
                    kind="app",
                    index=-1,
                    key=slot.slot_key,
                    raw_name=slot.raw_name,
                    display_name=slot.display_name,
                    subtitle="Idle",
                    volume_percent=slot.volume_percent,
                    channel_percents=(slot.volume_percent, slot.volume_percent),
                    muted=slot.muted,
                    is_default=(slot.volume_percent == 100),
                    is_mono_hardware=False,
                    is_balanced=True,
                    stream_indices=(),
                    is_idle=True,
                )
            )

    return updated, tuple(channels), pending_to_apply
