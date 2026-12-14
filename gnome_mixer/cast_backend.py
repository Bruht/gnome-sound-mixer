"""Local Cast v2 speaker discovery and volume/mute control (zero third-party deps)."""

from __future__ import annotations

import json
import socket
import ssl
import struct
import subprocess
import threading
from dataclasses import dataclass
from typing import Callable

from .models import AudioChannel

_NS_CONNECTION = "urn:x-cast:com.google.cast.tp.connection"
_NS_HEARTBEAT = "urn:x-cast:com.google.cast.tp.heartbeat"
_NS_RECEIVER = "urn:x-cast:com.google.cast.receiver"
_SENDER_ID = "sender-0"
_RECEIVER_ID = "receiver-0"


@dataclass(frozen=True)
class CastDeviceInfo:
    """Discovered Cast audio device on the local network."""

    device_id: str
    host: str
    port: int
    friendly_name: str
    model: str
    status_text: str


def _encode_varint(value: int) -> bytes:
    out = bytearray()
    while value > 0x7F:
        out.append((value & 0x7F) | 0x80)
        value >>= 7
    out.append(value)
    return bytes(out)


def _encode_field(field_num: int, wire_type: int, value: int | str | bytes) -> bytes:
    tag = _encode_varint((field_num << 3) | wire_type)
    if wire_type == 0:
        return tag + _encode_varint(int(value))
    if wire_type == 2:
        raw = value.encode("utf-8") if isinstance(value, str) else bytes(value)
        return tag + _encode_varint(len(raw)) + raw
    raise ValueError(f"Unsupported protobuf wire type: {wire_type}")


def encode_cast_message(namespace: str, payload: dict[str, object]) -> bytes:
    """Encode a CastMessage (CASTV2_1_0) with 4-byte big-endian length prefix."""
    body = (
        _encode_field(1, 0, 0)  # protocol_version = CASTV2_1_0
        + _encode_field(2, 2, _SENDER_ID)
        + _encode_field(3, 2, _RECEIVER_ID)
        + _encode_field(4, 2, namespace)
        + _encode_field(5, 0, 0)  # payload_type = STRING
        + _encode_field(6, 2, json.dumps(payload, separators=(",", ":")))
    )
    return struct.pack(">I", len(body)) + body


def decode_cast_payload(frame: bytes) -> tuple[str, dict[str, object] | None]:
    """Decode (namespace, json_payload) from a CastMessage protobuf frame."""
    pos = 0
    length = len(frame)
    namespace = ""
    payload_utf8 = ""

    while pos < length:
        # Read tag varint
        tag = 0
        shift = 0
        while pos < length:
            byte = frame[pos]
            pos += 1
            tag |= (byte & 0x7F) << shift
            if not (byte & 0x80):
                break
            shift += 7
        field_num = tag >> 3
        wire_type = tag & 0x07

        if wire_type == 0:
            while pos < length and (frame[pos] & 0x80):
                pos += 1
            pos += 1
        elif wire_type == 2:
            size = 0
            shift = 0
            while pos < length:
                byte = frame[pos]
                pos += 1
                size |= (byte & 0x7F) << shift
                if not (byte & 0x80):
                    break
                shift += 7
            chunk = frame[pos : pos + size]
            pos += size
            if field_num == 4:
                namespace = chunk.decode("utf-8", errors="ignore")
            elif field_num == 6:
                payload_utf8 = chunk.decode("utf-8", errors="ignore")
        else:
            break

    if not payload_utf8:
        return namespace, None
    try:
        parsed = json.loads(payload_utf8)
        return namespace, parsed if isinstance(parsed, dict) else None
    except json.JSONDecodeError:
        return namespace, None


def parse_avahi_cast_output(output: str) -> list[CastDeviceInfo]:
    """Parse `avahi-browse -r -p -t _googlecast._tcp` lines into deduplicated devices."""
    devices: dict[str, CastDeviceInfo] = {}
    for line in output.splitlines():
        if not line.startswith("=;"):
            continue
        parts = line.split(";")
        if len(parts) < 10:
            continue
        proto = parts[2]
        if proto != "IPv4":
            continue
        host = parts[7].strip()
        try:
            port = int(parts[8].strip())
        except ValueError:
            continue
        txt_raw = ";".join(parts[9:])
        txt: dict[str, str] = {}
        for token in txt_raw.split('" "'):
            cleaned = token.strip().strip('"')
            if "=" in cleaned:
                k, v = cleaned.split("=", 1)
                txt[k] = v

        device_id = txt.get("id") or f"{host}:{port}"
        if device_id in devices:
            continue
        friendly_name = txt.get("fn") or parts[3]
        model = txt.get("md") or "Cast Speaker"
        status_text = txt.get("rs") or ""
        devices[device_id] = CastDeviceInfo(
            device_id=device_id,
            host=host,
            port=port,
            friendly_name=friendly_name,
            model=model,
            status_text=status_text,
        )
    return list(devices.values())


def _recv_exact(sock: ssl.SSLSocket, size: int) -> bytes | None:
    buf = bytearray()
    while len(buf) < size:
        chunk = sock.recv(size - len(buf))
        if not chunk:
            return None
        buf.extend(chunk)
    return bytes(buf)


def _read_frame(sock: ssl.SSLSocket) -> tuple[str, dict[str, object] | None] | None:
    hdr = _recv_exact(sock, 4)
    if hdr is None:
        return None
    length = struct.unpack(">I", hdr)[0]
    if length <= 0 or length > 1_048_576:
        return None
    body = _recv_exact(sock, length)
    if body is None:
        return None
    return decode_cast_payload(body)


def _open_cast_socket(host: str, port: int, timeout: float = 3.0) -> ssl.SSLSocket:
    ctx = ssl.create_default_context()
    # Cast devices use self-signed local certificates on LAN.
    ctx.check_hostname = False
    ctx.verify_mode = ssl.CERT_NONE
    raw = socket.create_connection((host, port), timeout=timeout)
    tls = ctx.wrap_socket(raw)
    tls.settimeout(timeout)
    tls.sendall(encode_cast_message(_NS_CONNECTION, {"type": "CONNECT"}))
    return tls


class _CastConnection:
    """Maintains one Cast speaker's live volume/mute state over a persistent TLS socket."""

    def __init__(self, info: CastDeviceInfo, on_change: Callable[[], None]) -> None:
        self.info = info
        self._on_change = on_change
        self._lock = threading.Lock()
        self._sock: ssl.SSLSocket | None = None
        self._stop = threading.Event()
        self._req_id = 1
        self.volume_percent: int = 50
        self.muted: bool = False
        self.status_text: str = info.status_text
        self.connected: bool = False
        self.initial_status_ready = threading.Event()
        self._thread = threading.Thread(
            target=self._run_loop, name=f"cast-{info.friendly_name}", daemon=True
        )
        self._thread.start()

    def _next_req_id(self) -> int:
        self._req_id += 1
        return self._req_id

    def _apply_receiver_status(self, payload: dict[str, object]) -> bool:
        status = payload.get("status")
        if not isinstance(status, dict):
            return False
        changed = False
        vol = status.get("volume")
        if isinstance(vol, dict):
            level = vol.get("level")
            if isinstance(level, (int, float)):
                pct = max(0, min(100, int(round(level * 100))))
                if pct != self.volume_percent:
                    self.volume_percent = pct
                    changed = True
            muted = vol.get("muted")
            if isinstance(muted, bool) and muted != self.muted:
                self.muted = muted
                changed = True
        apps = status.get("applications")
        if isinstance(apps, list) and apps and isinstance(apps[0], dict):
            st = str(apps[0].get("statusText") or "")
            if st != self.status_text:
                self.status_text = st
                changed = True
        return changed

    def _run_loop(self) -> None:
        while not self._stop.is_set():
            sock: ssl.SSLSocket | None = None
            try:
                sock = _open_cast_socket(self.info.host, self.info.port, timeout=5.0)
                with self._lock:
                    self._sock = sock
                    self.connected = True
                sock.sendall(
                    encode_cast_message(_NS_RECEIVER, {"type": "GET_STATUS", "requestId": self._next_req_id()})
                )
                while not self._stop.is_set():
                    try:
                        msg = _read_frame(sock)
                    except socket.timeout:
                        with self._lock:
                            sock.sendall(encode_cast_message(_NS_HEARTBEAT, {"type": "PING"}))
                        continue
                    if msg is None:
                        break
                    ns, payload = msg
                    if not payload:
                        continue
                    msg_type = payload.get("type")
                    if ns == _NS_HEARTBEAT and msg_type == "PING":
                        with self._lock:
                            sock.sendall(encode_cast_message(_NS_HEARTBEAT, {"type": "PONG"}))
                    elif ns == _NS_RECEIVER and msg_type == "RECEIVER_STATUS":
                        changed = self._apply_receiver_status(payload)
                        first = not self.initial_status_ready.is_set()
                        self.initial_status_ready.set()
                        if changed or first:
                            self._on_change()
            except OSError:
                pass
            finally:
                with self._lock:
                    self._sock = None
                    self.connected = False
                if sock is not None:
                    try:
                        sock.close()
                    except OSError:
                        pass
            if self._stop.wait(4.0):
                break

    def _send(self, payload: dict[str, object]) -> None:
        with self._lock:
            sock = self._sock
            if sock is None:
                return
            try:
                sock.sendall(encode_cast_message(_NS_RECEIVER, payload))
            except OSError:
                pass

    def set_volume(self, percent: int) -> None:
        clamped = max(0, min(100, int(round(percent))))
        self.volume_percent = clamped
        self._send(
            {
                "type": "SET_VOLUME",
                "volume": {"level": round(clamped / 100.0, 2)},
                "requestId": self._next_req_id(),
            }
        )

    def set_mute(self, muted: bool) -> None:
        self.muted = muted
        self._send(
            {
                "type": "SET_VOLUME",
                "volume": {"muted": bool(muted)},
                "requestId": self._next_req_id(),
            }
        )

    def to_channel(self) -> AudioChannel:
        subtitle_parts = [self.info.model]
        if self.status_text:
            subtitle_parts.append(self.status_text)
        subtitle_parts.append("Network Speaker")
        return AudioChannel(
            kind="output",
            index=-1,
            key=f"cast:{self.info.device_id}",
            raw_name=" · ".join(subtitle_parts),
            display_name=self.info.friendly_name,
            subtitle=f"Network ({self.status_text})" if self.status_text else "Network",
            volume_percent=self.volume_percent,
            channel_percents=(self.volume_percent,),
            muted=self.muted,
            is_default=False,
            is_mono_hardware=True,
            is_balanced=True,
            is_network=True,
            max_volume_cap=100,
        )

    def stop(self) -> None:
        self._stop.set()
        with self._lock:
            sock = self._sock
            self._sock = None
        if sock is not None:
            try:
                sock.close()
            except OSError:
                pass


class CastBackend:
    """Discovers local Cast audio speakers and exposes them as Output channels."""

    def __init__(self, initial_devices: list[dict[str, object]] | None = None) -> None:
        self._lock = threading.Lock()
        self._connections: dict[str, _CastConnection] = {}
        self._initial_devices = initial_devices or []
        self._on_change: Callable[[], None] | None = None
        self._stop = threading.Event()
        self._discover_thread: threading.Thread | None = None

    def start(self, on_change: Callable[[], None]) -> None:
        self._on_change = on_change
        # Seed known Cast speakers immediately so cold-start doesn't wait on mDNS.
        with self._lock:
            for raw in self._initial_devices:
                dev_id = str(raw.get("device_id") or "")
                host = str(raw.get("host") or "")
                port = int(raw.get("port") or 8009)
                name = str(raw.get("friendly_name") or "")
                model = str(raw.get("model") or "Cast Speaker")
                status_text = str(raw.get("status_text") or "")
                key = f"cast:{dev_id}"
                if dev_id and host and name and key not in self._connections:
                    info = CastDeviceInfo(dev_id, host, port, name, model, status_text)
                    self._connections[key] = _CastConnection(info, self._notify)

        if self._discover_thread and self._discover_thread.is_alive():
            return
        self._stop.clear()
        self._discover_thread = threading.Thread(
            target=self._discover_loop, name="cast-discovery", daemon=True
        )
        self._discover_thread.start()

    def wait_initial_ready(self, timeout: float = 0.25) -> None:
        with self._lock:
            conns = list(self._connections.values())
        for conn in conns:
            conn.initial_status_ready.wait(timeout=timeout)

    def get_known_device_records(self) -> list[dict[str, object]]:
        with self._lock:
            return [
                {
                    "device_id": c.info.device_id,
                    "host": c.info.host,
                    "port": c.info.port,
                    "friendly_name": c.info.friendly_name,
                    "model": c.info.model,
                    "status_text": c.status_text,
                }
                for c in self._connections.values()
                if c.connected or c.initial_status_ready.is_set()
            ]

    def _discover_loop(self) -> None:
        while not self._stop.is_set():
            self._scan_once()
            # Re-scan slowly to detect newly powered speakers without noisy polling.
            if self._stop.wait(45.0):
                break

    def _scan_once(self) -> None:
        try:
            out = subprocess.check_output(
                ["avahi-browse", "-r", "-p", "-t", "_googlecast._tcp"],
                text=True,
                stderr=subprocess.DEVNULL,
                timeout=6,
            )
        except (OSError, subprocess.SubprocessError):
            return

        discovered = parse_avahi_cast_output(out)
        changed = False
        with self._lock:
            for dev in discovered:
                key = f"cast:{dev.device_id}"
                existing = self._connections.get(key)
                if existing is None:
                    self._connections[key] = _CastConnection(dev, self._notify)
                    changed = True
                elif existing.info.host != dev.host or existing.info.port != dev.port:
                    existing.stop()
                    self._connections[key] = _CastConnection(dev, self._notify)
                    changed = True
        if changed:
            self._notify()

    def _notify(self) -> None:
        if self._on_change is not None:
            self._on_change()

    def get_channels(self) -> tuple[AudioChannel, ...]:
        with self._lock:
            return tuple(conn.to_channel() for conn in self._connections.values())

    def handles(self, channel_key: str) -> bool:
        return channel_key.startswith("cast:")

    def set_volume(self, channel_key: str, percent: int) -> None:
        with self._lock:
            conn = self._connections.get(channel_key)
        if conn is not None:
            conn.set_volume(percent)

    def set_mute(self, channel_key: str, muted: bool) -> None:
        with self._lock:
            conn = self._connections.get(channel_key)
        if conn is not None:
            conn.set_mute(muted)

    def stop(self) -> None:
        self._stop.set()
        with self._lock:
            conns = list(self._connections.values())
            self._connections.clear()
        for conn in conns:
            conn.stop()
