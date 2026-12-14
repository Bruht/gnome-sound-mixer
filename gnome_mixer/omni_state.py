"""Live ASUS Omni Unified ROG Cetra earbud presence reader (optional, zero-config)."""

from __future__ import annotations

import json
import os
from pathlib import Path

CETRA_DEVICE_KEYS: frozenset[str] = frozenset(
    {
        "omni_unified_cetra",
        "omni_unified_cetra_mic",
    }
)


def cetra_state_path(runtime_dir: Path | None = None) -> Path:
    if runtime_dir is not None:
        return runtime_dir / "omni_cetra_state.json"
    xdg_runtime = os.environ.get("XDG_RUNTIME_DIR")
    base = Path(xdg_runtime) if xdg_runtime else Path(f"/run/user/{os.getuid()}")
    return base / "omni_cetra_state.json"


def _pid_is_alive(pid: int) -> bool:
    if pid <= 0:
        return False
    try:
        os.kill(pid, 0)
        return True
    except ProcessLookupError:
        return False
    except PermissionError:
        return True
    except OSError:
        return False


def read_cetra_buds(runtime_dir: Path | None = None) -> int | None:
    """Return active earbud count (0, 1, 2) or None if no Omni Unified state file exists."""
    path = cetra_state_path(runtime_dir)
    if not path.exists():
        return None
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        return None
    if not isinstance(data, dict):
        return None

    raw_pid = data.get("pid")
    if isinstance(raw_pid, int) and not _pid_is_alive(raw_pid):
        return 0

    raw_buds = data.get("buds", 0)
    try:
        return max(0, int(raw_buds))
    except (TypeError, ValueError):
        return 0


def is_cetra_hidden_in_case(channel_key: str, cetra_buds: int | None) -> bool:
    """Single rule: hide Cetra virtual mixer strips whenever both earbuds are in the case."""
    return channel_key in CETRA_DEVICE_KEYS and cetra_buds == 0


def cetra_status_label(channel_key: str, cetra_buds: int | None) -> str | None:
    """Human-readable presence badge for Cetra devices in tooltips and Config."""
    if channel_key not in CETRA_DEVICE_KEYS or cetra_buds is None:
        return None
    if cetra_buds <= 0:
        return "In case"
    if cetra_buds == 1:
        return "1 bud"
    return f"{cetra_buds} buds"
