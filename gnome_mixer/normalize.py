"""Single source of truth for normalizing app, device, and card names."""

from __future__ import annotations

import re

# Known technical prefixes/wrappers emitted by PipeWire, ALSA, Wine, and WebRTC.
_ALSA_WRAPPER_RE = re.compile(r"^PipeWire\s+ALSA\s*\[(.+?)\]\s*$", re.IGNORECASE)
_EXE_SUFFIX_RE = re.compile(r"\.exe$", re.IGNORECASE)
_CAMEL_BOUNDARY_RE = re.compile(r"(?<=[a-z0-9])(?=[A-Z])|(?<=[A-Z])(?=[A-Z][a-z])")
_WHITESPACE_RE = re.compile(r"\s+")
_OMNI_UNIFIED_RE = re.compile(r"\s*\(?\s*Omni[\s_]+Unified\s*\)?", re.IGNORECASE)

_KNOWN_APP_NAMES: dict[str, str] = {
    "ytm-rs": "YouTube Music",
    "youtube music desktop app": "YouTube Music",
    "google chrome": "Chrome",
    "google chrome input": "Chrome",
    "chromium": "Chromium",
    "chromium input": "Chromium",
    "firefox": "Firefox",
    "telegram desktop": "Telegram",
    "steam voice settings": "Steam Voice",
    "webrtc voiceengine": "WebRTC",
    "vlc media player": "VLC",
    "mpv": "mpv",
    "spotify": "Spotify",
    "discord": "Discord",
    "vesktop": "Vesktop",
    "chatgpt": "ChatGPT",
    "obs": "OBS Studio",
    "resolve": "DaVinci Resolve",
    "audacity": "Audacity",
    "totem": "Videos",
    "video player": "Videos",
    "audio player": "Music",
    "sound recorder": "Sound Recorder",
    "paplay": "System Sound",
    "pw-play": "System Sound",
    "pw-cat": "System Sound",
}

_DEVICE_SUFFIX_PATTERNS: tuple[tuple[re.Pattern[str], str], ...] = (
    (re.compile(r"\s+High Definition Audio Controller$", re.IGNORECASE), " Audio"),
    (re.compile(r"\s+Audio Controller$", re.IGNORECASE), " Audio"),
    (re.compile(r"\s+Analog Stereo$", re.IGNORECASE), ""),
    (re.compile(r"\s+Digital Stereo\s*\(HDMI\)$", re.IGNORECASE), " HDMI"),
    (re.compile(r"\s+Digital Stereo\s*\(IEC958\)$", re.IGNORECASE), " Digital"),
    (re.compile(r"\s+Stereo$", re.IGNORECASE), ""),
)


def normalize_app_name(
    app_name: str | None,
    binary_name: str | None = None,
    node_name: str | None = None,
    media_name: str | None = None,
) -> str:
    """Return a clean, human-readable application name for a playback stream."""
    raw = (app_name or "").strip()
    bin_clean = (binary_name or "").strip()
    # Many Electron apps report generic "Chromium" as application.name; prefer the real binary.
    if raw.lower() in ("chromium", "electron") and bin_clean and bin_clean.lower() not in (
        "chromium",
        "chromium-browser",
        "chrome",
        "google-chrome",
        "electron",
    ):
        raw = bin_clean
    if not raw and node_name:
        raw = node_name.strip()
        if raw.startswith("alsa_playback."):
            raw = raw.removeprefix("alsa_playback.")
    if not raw and binary_name:
        raw = binary_name.strip()
    if not raw and media_name:
        raw = media_name.strip()
    if not raw:
        return "Application"

    match = _ALSA_WRAPPER_RE.match(raw)
    if match:
        raw = match.group(1).strip()

    is_exe = bool(_EXE_SUFFIX_RE.search(raw))
    raw = _EXE_SUFFIX_RE.sub("", raw).strip()

    # Check exact known mapping before rewriting punctuation/casing.
    lookup = _WHITESPACE_RE.sub(" ", raw.replace("_", " ")).strip().lower()
    if lookup in _KNOWN_APP_NAMES:
        return _KNOWN_APP_NAMES[lookup]

    cleaned = raw.replace("_", " ")
    if is_exe or (" " not in cleaned and any(c.isupper() for c in cleaned[1:])):
        cleaned = _CAMEL_BOUNDARY_RE.sub(" ", cleaned)

    # Strip trailing store suffix on Windows game executables (e.g. "Path Of Exile Steam").
    if is_exe:
        cleaned = re.sub(r"\s+(Steam|Shipping|Win64|x64|Client)$", "", cleaned, flags=re.IGNORECASE)

    cleaned = _WHITESPACE_RE.sub(" ", cleaned).strip()
    if cleaned.lower() in _KNOWN_APP_NAMES:
        return _KNOWN_APP_NAMES[cleaned.lower()]

    if cleaned.islower() and len(cleaned) > 2:
        cleaned = cleaned.title()

    return cleaned or "Application"


def normalize_device_name(
    description: str | None,
    nick: str | None = None,
    fallback: str = "Audio Device",
    is_input: bool = False,
) -> str:
    """Return a concise, readable hardware device name while preserving user aliases."""
    raw = (description or nick or fallback).strip()
    if not raw:
        return fallback

    cleaned = raw.replace("_", " ")
    cleaned = _OMNI_UNIFIED_RE.sub("", cleaned)

    # Clarify generic "Built-in Audio Analog Stereo" into Laptop Mic / Built-in Audio.
    low = cleaned.lower()
    if low in ("built-in audio analog stereo", "built-in audio"):
        return "Built-in Mic" if is_input else "Built-in Audio"

    for pattern, repl in _DEVICE_SUFFIX_PATTERNS:
        cleaned = pattern.sub(repl, cleaned)

    cleaned = _WHITESPACE_RE.sub(" ", cleaned).strip(" -")
    return cleaned or fallback


def normalize_card_name(description: str | None, nick: str | None = None, name: str = "") -> str:
    """Return a clean card name for the Config view."""
    raw = (description or nick or name or "Audio Card").strip()
    cleaned = raw.replace("_", " ")
    cleaned = _OMNI_UNIFIED_RE.sub("", cleaned)
    for pattern, repl in _DEVICE_SUFFIX_PATTERNS:
        cleaned = pattern.sub(repl, cleaned)
    cleaned = _WHITESPACE_RE.sub(" ", cleaned).strip(" -")
    return cleaned or "Audio Card"
