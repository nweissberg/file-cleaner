"""Privacy route for File Cleaner's browser.

A loopback SOCKS5 forwarder is the only proxy Chromium is pointed at.
Direct, Tor, a SOCKS chain, paired devices, and a WireGuard exit are
upstream modes. Incognito refuses to stay on an exit that is this Mac.
"""

from __future__ import annotations

import base64
import json
import os
from pathlib import Path
import secrets
import select
import shutil
import socket
import ssl
import struct
import subprocess
import threading
import time
from typing import Any
from urllib.parse import urlsplit
from urllib.request import urlopen

SUPPORT_DIR = Path.home() / "Library" / "Application Support" / "File Cleaner"
SETTINGS_PATH = SUPPORT_DIR / "browser_privacy.json"
WG_DIR = SUPPORT_DIR / "wireguard"

TYPE_HELLO = 1
TYPE_WELCOME = 2
TYPE_PING = 3
TYPE_PONG = 4
TYPE_OPEN = 5
TYPE_OPEN_OK = 6
TYPE_OPEN_FAIL = 7
TYPE_DATA = 8
TYPE_CLOSE = 9
TYPE_ECHO = 10

EXIT_COUNTRIES = (
    ("", "Any"),
    ("us", "United States"),
    ("ca", "Canada"),
    ("mx", "Mexico"),
    ("br", "Brazil"),
    ("gb", "United Kingdom"),
    ("de", "Germany"),
    ("fr", "France"),
    ("nl", "Netherlands"),
    ("se", "Sweden"),
    ("ch", "Switzerland"),
    ("es", "Spain"),
    ("it", "Italy"),
    ("pl", "Poland"),
    ("ro", "Romania"),
    ("ua", "Ukraine"),
    ("jp", "Japan"),
    ("sg", "Singapore"),
    ("au", "Australia"),
    ("kr", "South Korea"),
    ("in", "India"),
)

FINGERPRINT_JS = r"""
(() => {
  if (window.__fcFingerprint) return;
  window.__fcFingerprint = true;
  try {
    Date.prototype.getTimezoneOffset = function () { return 0; };
    const resolved = Intl.DateTimeFormat.prototype.resolvedOptions;
    Intl.DateTimeFormat.prototype.resolvedOptions = function () {
      const out = resolved.call(this);
      try { out.timeZone = "UTC"; } catch (e) {}
      return out;
    };
  } catch (e) {}
  try {
    Object.defineProperty(Document.prototype, "referrer", { configurable: true, get() { return ""; } });
  } catch (e) {}
  try {
    const blockRtc = function () {
      throw new DOMException("WebRTC is disabled in Incognito mode.", "SecurityError");
    };
    for (const key of ["RTCPeerConnection", "webkitRTCPeerConnection", "mozRTCPeerConnection", "RTCDataChannel"]) {
      if (key in window) {
        Object.defineProperty(window, key, { configurable: true, get: () => blockRtc });
      }
    }
    if (navigator.mediaDevices && navigator.mediaDevices.enumerateDevices) {
      navigator.mediaDevices.enumerateDevices = () => Promise.resolve([]);
    }
  } catch (e) {}
  try {
    Object.defineProperty(Navigator.prototype, "hardwareConcurrency", { configurable: true, get: () => 4 });
    Object.defineProperty(Navigator.prototype, "deviceMemory", { configurable: true, get: () => 4 });
    Object.defineProperty(Navigator.prototype, "platform", { configurable: true, get: () => "MacIntel" });
    Object.defineProperty(Navigator.prototype, "vendor", { configurable: true, get: () => "Google Inc." });
    Object.defineProperty(Navigator.prototype, "language", { configurable: true, get: () => "en-US" });
    Object.defineProperty(Navigator.prototype, "languages", { configurable: true, get: () => Object.freeze(["en-US", "en"]) });
    Object.defineProperty(Navigator.prototype, "doNotTrack", { configurable: true, get: () => null });
  } catch (e) {}
  try {
    const blank = function () { return "data:,"; };
    HTMLCanvasElement.prototype.toDataURL = blank;
    HTMLCanvasElement.prototype.toBlob = function (cb) { if (typeof cb === "function") cb(null); };
    const gid = CanvasRenderingContext2D.prototype.getImageData;
    CanvasRenderingContext2D.prototype.getImageData = function (x, y, w, h) {
      const image = gid.call(this, x, y, w, h);
      image.data.fill(0);
      return image;
    };
  } catch (e) {}
  const patchGl = (proto) => {
    if (!proto || proto.__fcGl) return;
    proto.__fcGl = true;
    const orig = proto.getParameter;
    proto.getParameter = function (param) {
      if (param === 37445 || param === 37446) return "Incognito";
      return orig.call(this, param);
    };
  };
  try { patchGl(WebGLRenderingContext.prototype); } catch (e) {}
  try { patchGl(WebGL2RenderingContext.prototype); } catch (e) {}
  try {
    AnalyserNode.prototype.getFloatFrequencyData = function (array) { array.fill(-100); };
    AnalyserNode.prototype.getByteFrequencyData = function (array) { array.fill(0); };
  } catch (e) {}
  try {
    const bw = Math.max(800, Math.round(screen.width / 200) * 200);
    const bh = Math.max(600, Math.round(screen.height / 200) * 200);
    Object.defineProperty(screen, "width", { configurable: true, get: () => bw });
    Object.defineProperty(screen, "height", { configurable: true, get: () => bh });
    Object.defineProperty(screen, "availWidth", { configurable: true, get: () => bw });
    Object.defineProperty(screen, "availHeight", { configurable: true, get: () => bh });
    Object.defineProperty(window, "devicePixelRatio", { configurable: true, get: () => 1 });
  } catch (e) {}
})();
"""


def _support() -> Path:
    SUPPORT_DIR.mkdir(parents=True, exist_ok=True)
    return SUPPORT_DIR


def _recvall(sock: socket.socket, n: int) -> bytes:
    buf = bytearray()
    while len(buf) < n:
        chunk = sock.recv(n - len(buf))
        if not chunk:
            raise ConnectionError("short read")
        buf.extend(chunk)
    return bytes(buf)


def _send_frame(sock: socket.socket, kind: int, payload: bytes = b"") -> None:
    sock.sendall(struct.pack("!BI", kind, len(payload)) + payload)


def _read_frame(sock: socket.socket) -> tuple[int, bytes]:
    kind, size = struct.unpack("!BI", _recvall(sock, 5))
    if size > 1024 * 1024:
        raise ConnectionError("frame too large")
    payload = _recvall(sock, size) if size else b""
    return kind, payload


def find_brew() -> str:
    for candidate in ("/opt/homebrew/bin/brew", "/usr/local/bin/brew"):
        if os.path.isfile(candidate) and os.access(candidate, os.X_OK):
            return candidate
    return shutil.which("brew") or ""


def find_tor() -> str:
    for candidate in ("/opt/homebrew/bin/tor", "/usr/local/bin/tor"):
        if os.path.isfile(candidate) and os.access(candidate, os.X_OK):
            return candidate
    return shutil.which("tor") or ""


def find_wg() -> str:
    for candidate in ("/opt/homebrew/bin/wg", "/usr/local/bin/wg"):
        if os.path.isfile(candidate) and os.access(candidate, os.X_OK):
            return candidate
    return shutil.which("wg") or ""


def find_wg_quick() -> str:
    for candidate in ("/opt/homebrew/bin/wg-quick", "/usr/local/bin/wg-quick"):
        if os.path.isfile(candidate) and os.access(candidate, os.X_OK):
            return candidate
    return shutil.which("wg-quick") or ""


def find_snowflake() -> str:
    for candidate in ("/opt/homebrew/bin/snowflake-client", "/usr/local/bin/snowflake-client"):
        if os.path.isfile(candidate) and os.access(candidate, os.X_OK):
            return candidate
    return shutil.which("snowflake-client") or ""


def find_obfs4() -> str:
    for name in ("lyrebird", "obfs4proxy"):
        for base in ("/opt/homebrew/bin", "/usr/local/bin"):
            candidate = f"{base}/{name}"
            if os.path.isfile(candidate) and os.access(candidate, os.X_OK):
                return candidate
        found = shutil.which(name)
        if found:
            return found
    return ""


def find_tor_browser() -> str:
    for candidate in ("/Applications/Tor Browser.app", str(Path.home() / "Applications" / "Tor Browser.app")):
        if os.path.isdir(candidate):
            return candidate
    return ""


def launch_tor_browser() -> str:
    app = find_tor_browser()
    if not app:
        return "Tor Browser is not installed yet."
    try:
        subprocess.Popen(["/usr/bin/open", app])
        return ""
    except OSError as exc:
        return str(exc)


DEFAULT_SNOWFLAKE_BRIDGES = (
    "Bridge snowflake 192.0.2.3:80 2B280B23E1107BB62ABFC40DDCC8824814F80A72 "
    "fingerprint=2B280B23E1107BB62ABFC40DDCC8824814F80A72 "
    "url=https://1098762253.rsc.cdn77.org/ "
    "fronts=www.cdn77.com,www.phpmyadmin.net "
    "ice=stun:stun.l.google.com:19302,stun:stun.antisip.com:3478,stun:stun.bluesip.net:3478,"
    "stun:stun.dus.net:3478,stun:stun.epygi.com:3478,stun:stun.sonetel.com:3478,"
    "stun:stun.uls.co.za:3478,stun:stun.voipgate.com:3478,stun:stun.voys.nl:3478 "
    "utls-imitate=hellorandomizedalpn",
)


def install_command(tool: str) -> str:
    """Return a shell command to install privacy tools inside File Cleaner's Terminal."""
    path_export = 'export PATH="/opt/homebrew/bin:/usr/local/bin:$PATH" HOMEBREW_NO_AUTO_UPDATE=1 HOMEBREW_NO_ENV_HINTS=1'
    brew_install = '/bin/bash -c "$(curl -fsSL https://raw.githubusercontent.com/Homebrew/install/HEAD/install.sh)"'
    ensure_brew = f"{path_export}; command -v brew >/dev/null 2>&1 || {brew_install}; {path_export}"
    if tool == "homebrew":
        return f"{path_export}; {brew_install}"
    if tool == "tor":
        return f"{ensure_brew} && brew install tor"
    if tool == "vpn":
        return f"{ensure_brew} && brew install wireguard-tools"
    if tool == "bridges":
        return f"{ensure_brew} && (brew install snowflake lyrebird || brew install snowflake)"
    if tool == "tor-browser":
        return f"{ensure_brew} && brew install --cask tor-browser"
    if tool == "all":
        return f"{ensure_brew} && brew install tor wireguard-tools"
    return ""


def lan_ip() -> str:
    try:
        sock = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
        sock.connect(("192.0.2.1", 9))
        ip = sock.getsockname()[0]
        sock.close()
        return ip
    except OSError:
        return "127.0.0.1"


def _free_port() -> int:
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as sock:
        sock.bind(("127.0.0.1", 0))
        return int(sock.getsockname()[1])


class _StreamAdapter:
    """Byte pipe for one multiplexed device stream."""

    def __init__(self) -> None:
        self._buf = bytearray()
        self._cond = threading.Condition()
        self._closed = False
        self._send = lambda _data: None

    def feed(self, data: bytes) -> None:
        with self._cond:
            if data:
                self._buf.extend(data)
            else:
                self._closed = True
            self._cond.notify_all()

    def recv(self, n: int) -> bytes:
        with self._cond:
            while not self._buf and not self._closed:
                self._cond.wait(timeout=1)
            if not self._buf:
                return b""
            take = min(n, len(self._buf))
            data = bytes(self._buf[:take])
            del self._buf[:take]
            return data

    def sendall(self, data: bytes) -> None:
        if data:
            self._send(data)

    def close(self) -> None:
        self.feed(b"")


class _Hairpin:
    """Round-trip each chunk through intermediate devices, then the exit."""

    def __init__(self, inner: _StreamAdapter, mids: list["DeviceSession"]) -> None:
        self._inner = inner
        self._mids = mids

    def sendall(self, data: bytes) -> None:
        for mid in self._mids:
            mid.echo(data)
        self._inner.sendall(data)

    def recv(self, n: int) -> bytes:
        data = self._inner.recv(n)
        if data:
            for mid in reversed(self._mids):
                mid.echo(data)
        return data

    def close(self) -> None:
        self._inner.close()


class DeviceSession:
    def __init__(self, router: "PrivacyRouter", sock: ssl.SSLSocket, info: dict) -> None:
        self.router = router
        self.sock = sock
        self.info = info
        self.alive = True
        self.public_ip = ""
        self._write_lock = threading.Lock()
        self._streams: dict[int, _StreamAdapter] = {}
        self._waiters: dict[int, tuple[threading.Event, dict]] = {}
        self._echo_wait: dict[int, tuple[threading.Event, bytearray]] = {}
        self._next_id = 1
        self._id_lock = threading.Lock()
        self.last_pong = time.time()
        threading.Thread(target=self._read_loop, name="fc-device-read", daemon=True).start()

    def _send(self, kind: int, payload: bytes = b"") -> None:
        with self._write_lock:
            _send_frame(self.sock, kind, payload)

    def echo(self, data: bytes) -> None:
        with self._id_lock:
            eid = self._next_id
            self._next_id += 1
        event = threading.Event()
        bucket = bytearray()
        self._echo_wait[eid] = (event, bucket)
        self._send(TYPE_ECHO, struct.pack("!I", eid) + data)
        if not event.wait(timeout=30):
            self._echo_wait.pop(eid, None)
            raise TimeoutError("device echo timed out")
        got = bytes(self._echo_wait.pop(eid, (event, bucket))[1])
        if got != data:
            raise ConnectionError("device echo mismatch")

    def open_stream(self, host: str, port: int) -> _StreamAdapter:
        with self._id_lock:
            stream_id = self._next_id
            self._next_id += 1
        adapter = _StreamAdapter()
        self._streams[stream_id] = adapter
        event = threading.Event()
        box: dict[str, Any] = {}
        self._waiters[stream_id] = (event, box)
        payload = json.dumps({"stream": stream_id, "host": host, "port": port}).encode()
        self._send(TYPE_OPEN, payload)
        if not event.wait(timeout=25):
            self._waiters.pop(stream_id, None)
            self._streams.pop(stream_id, None)
            raise TimeoutError("device did not open the exit")
        if not box.get("ok"):
            self._streams.pop(stream_id, None)
            raise ConnectionError(box.get("error") or "device refused the exit")

        def _send_data(data: bytes) -> None:
            self._send(TYPE_DATA, struct.pack("!I", stream_id) + data)

        adapter._send = _send_data
        return adapter

    def ping(self) -> None:
        try:
            self._send(TYPE_PING, b"")
        except OSError:
            self.alive = False

    def close(self) -> None:
        self.alive = False
        try:
            self.sock.close()
        except OSError:
            pass

    def _read_loop(self) -> None:
        try:
            while self.alive:
                kind, payload = _read_frame(self.sock)
                if kind == TYPE_PONG:
                    self.last_pong = time.time()
                    try:
                        self.public_ip = str(json.loads(payload.decode() or "{}").get("ip") or "")
                    except (json.JSONDecodeError, UnicodeError):
                        pass
                elif kind == TYPE_ECHO and len(payload) >= 4:
                    eid = struct.unpack("!I", payload[:4])[0]
                    waiter = self._echo_wait.get(eid)
                    if waiter is not None:
                        waiter[1].extend(payload[4:])
                        waiter[0].set()
                elif kind == TYPE_OPEN_OK:
                    self._finish_open(payload, ok=True)
                elif kind == TYPE_OPEN_FAIL:
                    self._finish_open(payload, ok=False)
                elif kind == TYPE_DATA and len(payload) >= 4:
                    stream_id = struct.unpack("!I", payload[:4])[0]
                    adapter = self._streams.get(stream_id)
                    if adapter is not None:
                        adapter.feed(payload[4:])
                elif kind == TYPE_CLOSE and len(payload) >= 4:
                    stream_id = struct.unpack("!I", payload[:4])[0]
                    adapter = self._streams.pop(stream_id, None)
                    if adapter is not None:
                        adapter.feed(b"")
        except Exception:
            self.alive = False
        for adapter in list(self._streams.values()):
            adapter.feed(b"")
        self._streams.clear()

    def _finish_open(self, payload: bytes, *, ok: bool) -> None:
        try:
            body = json.loads(payload.decode() or "{}")
        except json.JSONDecodeError:
            return
        stream_id = int(body.get("stream") or 0)
        waiter = self._waiters.pop(stream_id, None)
        if waiter is None:
            return
        waiter[1]["ok"] = ok
        waiter[1]["error"] = str(body.get("error") or "")
        waiter[0].set()


class PrivacyRouter:
    def __init__(self) -> None:
        self.port = 0
        self._mode = "direct"
        self._settings = self._load()
        self._state_lock = threading.RLock()
        self._stop = False
        self._tor_proc: subprocess.Popen | None = None
        self._tor_socks_port = 0
        self._tor_control_port = 0
        self._tor_data = _support() / "TorData"
        self._bootstrap = 0
        self._bootstrap_summary = ""
        self._circuit = ""
        self._tor_error = ""
        self._exit_ip = ""
        self._local_ip = ""
        self._chain_note = ""
        self._saved_mode = "direct"
        self._incognito_hold = False
        self._incognito_mode = "tor"
        self._proxy_secret = secrets.token_hex(12)
        self._sessions: dict[str, DeviceSession] = {}
        self._dialing: set[str] = set()
        self._pair_code = ""
        self._pair_until = 0.0
        self._listen_port = 0
        self._cert_fingerprint = ""
        self._wg_started = False
        self._server_sock: socket.socket | None = None
        self._pair_error = ""
        self._tor_lock = threading.Lock()

    def start(self) -> int:
        sock = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
        sock.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
        sock.bind(("127.0.0.1", 0))
        sock.listen(64)
        sock.settimeout(1.0)
        self.port = int(sock.getsockname()[1])
        self._server_sock = sock
        threading.Thread(target=self._accept_loop, args=(sock,), name="fc-socks", daemon=True).start()
        threading.Thread(target=self._learn_local_ip, name="fc-local-ip", daemon=True).start()
        self._start_listener()
        threading.Thread(target=self._ping_loop, name="fc-device-ping", daemon=True).start()
        if self._mode == "tor":
            threading.Thread(target=self.start_tor, name="fc-tor", daemon=True).start()
        return self.port

    def shutdown(self) -> None:
        self._stop = True
        self.stop_tor()
        if self._wg_started:
            self.stop_mac_tunnel()
        for session in list(self._sessions.values()):
            session.close()
        if self._server_sock is not None:
            try:
                self._server_sock.close()
            except OSError:
                pass

    def snapshot(self) -> dict[str, Any]:
        with self._state_lock:
            hops = list(self._settings.get("hops") or [])
            devices = []
            for device in self._settings.get("devices") or []:
                if not isinstance(device, dict):
                    continue
                session = self._sessions.get(str(device.get("id") or ""))
                online = bool(session and session.alive and time.time() - session.last_pong < 45)
                devices.append({
                    "id": device.get("id"),
                    "name": device.get("name") or "Device",
                    "kind": device.get("kind") or "computer",
                    "online": online,
                    "ip": session.public_ip if session else "",
                    "host": device.get("host") or "",
                    "port": device.get("port") or "",
                    "dial": bool(device.get("dial")),
                })
            mode = self._incognito_mode if self._incognito_hold else self._mode
            same = bool(self._exit_ip and self._local_ip and self._exit_ip == self._local_ip)
            return {
                "mode": mode,
                "incognito_hold": self._incognito_hold,
                "bootstrap": self._bootstrap,
                "bootstrap_summary": self._bootstrap_summary,
                "circuit": self._circuit,
                "tor_installed": bool(find_tor()),
                "tor_error": self._tor_error,
                "exit_ip": self._exit_ip,
                "local_ip": self._local_ip,
                "same_network": same,
                "hops": hops,
                "hop_count": int(self._settings.get("hop_count") or 1),
                "devices": devices,
                "chain_note": self._chain_note,
                "country": str(self._settings.get("exit_country") or ""),
                "fingerprint_effective": self.fingerprint_for_normal(),
                "fingerprint_override": self._settings.get("fingerprint_override", None),
                "vpn_host": str(self._settings.get("vpn_socks_host") or "10.8.0.1"),
                "vpn_port": int(self._settings.get("vpn_socks_port") or 1080),
                "hub_host": str(self._settings.get("hub_host") or ""),
                "hub_port": int(self._settings.get("hub_port") or 51820),
                "listen_port": self._listen_port,
                "lan_ip": lan_ip(),
                "fingerprint_cert": self._cert_fingerprint,
                "pair_error": self._pair_error,
                "pair_code": self.pairing_code(),
                "status_line": self._status_line(mode, same),
                "incognito_route": self.incognito_route(),
                "incognito_configured": self.is_incognito_configured(),
                "bridge_mode": self.bridge_mode(),
                "custom_bridges": self.custom_bridges(),
                "snowflake_installed": bool(find_snowflake()),
                "obfs4_installed": bool(find_obfs4()),
                "tor_browser_installed": bool(find_tor_browser()),
                "brew_installed": bool(find_brew()),
                "wg_present": bool(find_wg_quick()),
                "wg_installed": bool(find_wg() and find_wg_quick()),
                "wg_configured": bool(self.wg_configs().get("mac")),
                "wg_started": bool(self._wg_started),
            }

    def _status_line(self, mode: str, same: bool) -> str:
        if self._incognito_hold:
            where = self._exit_ip or "checking the exit"
            return f"Incognito · {mode} · site sees {where}"
        if mode == "direct":
            return "Direct · this Mac’s address"
        if mode == "tor":
            if self._bootstrap < 100:
                return f"Tor · {self._bootstrap}% {self._bootstrap_summary}".strip()
            hops = self._circuit or "3 hops"
            exit_ip = self._exit_ip or "exit hidden until refresh"
            if same:
                return f"Tor · {hops} · {exit_ip} is still this Mac’s address"
            return f"Tor · {hops} · {exit_ip}"
        if mode == "chain":
            count = len(self._usable_hops())
            exit_ip = self._exit_ip or "exit not checked"
            note = f" · {self._chain_note}" if self._chain_note else ""
            same_note = " · same network as this Mac" if same else ""
            return f"Chain · {count} hop{'s' if count != 1 else ''} · {exit_ip}{same_note}{note}"
        if mode == "vpn":
            exit_ip = self._exit_ip or "exit not checked"
            return f"VPN · {exit_ip}"
        return mode

    def set_route(self, mode: str) -> None:
        if mode not in {"direct", "tor", "chain", "vpn"}:
            return
        with self._state_lock:
            if not self._incognito_hold:
                self._saved_mode = mode
            self._mode = mode
            self._settings["route"] = mode
            self._save()
        if mode == "tor":
            threading.Thread(target=self.start_tor, name="fc-tor", daemon=True).start()

    def proxy_secret(self) -> str:
        return self._proxy_secret

    def route_is_tor(self) -> bool:
        with self._state_lock:
            active = self._incognito_mode if self._incognito_hold else self._mode
            return active in ("tor", "vpn+tor") and self._bootstrap >= 100 and self._tor_socks_port > 0

    def fingerprint_for_normal(self) -> bool:
        override = self._settings.get("fingerprint_override", None)
        if isinstance(override, bool):
            return override
        return False

    def set_fingerprint_override(self, value: bool | None) -> None:
        with self._state_lock:
            if value is None:
                self._settings.pop("fingerprint_override", None)
            else:
                self._settings["fingerprint_override"] = bool(value)
            self._save()

    def set_country(self, code: str) -> None:
        code = (code or "").lower().strip()
        with self._state_lock:
            self._settings["exit_country"] = code
            self._save()
        if self._tor_control_port:
            if code:
                self._tor_command(f"SETCONF ExitNodes={{{code}}} StrictNodes=1")
            else:
                self._tor_command("RESETCONF ExitNodes StrictNodes")
            self._tor_command("SIGNAL NEWNYM")
            with self._state_lock:
                self._exit_ip = ""
            threading.Thread(target=self.check_exit, name="fc-country-check", daemon=True).start()

    def new_circuit(self) -> str:
        if not self._tor_control_port:
            return "Tor is not running."
        reply = self._tor_command("SIGNAL NEWNYM")
        self.refresh_circuit()
        if reply.startswith("250"):
            with self._state_lock:
                self._exit_ip = ""
            threading.Thread(target=self.check_exit, name="fc-newnym-check", daemon=True).start()
            return "Switched to a new IP circuit."
        return reply.strip() or "Tor did not accept the new circuit."

    def set_hop_count(self, count: int) -> None:
        with self._state_lock:
            self._settings["hop_count"] = max(1, int(count))
            self._save()

    def set_hops(self, hops: list[dict]) -> None:
        clean = []
        for hop in hops:
            if not isinstance(hop, dict):
                continue
            if hop.get("type") == "socks":
                host = str(hop.get("host") or "").strip()
                if not host:
                    continue
                clean.append({
                    "type": "socks",
                    "host": host,
                    "port": int(hop.get("port") or 1080),
                    "user": str(hop.get("user") or ""),
                    "password": str(hop.get("password") or ""),
                })
            elif hop.get("type") == "device":
                clean.append({"type": "device", "id": str(hop.get("id") or "")})
        with self._state_lock:
            self._settings["hops"] = clean
            count = int(self._settings.get("hop_count") or 1)
            self._settings["hop_count"] = max(1, min(count, max(1, len(clean))))
            self._save()

    def move_hop(self, index: int, delta: int) -> None:
        with self._state_lock:
            hops = list(self._settings.get("hops") or [])
            target = index + delta
            if 0 <= index < len(hops) and 0 <= target < len(hops):
                hops[index], hops[target] = hops[target], hops[index]
                self._settings["hops"] = hops
                self._save()

    def remove_hop(self, index: int) -> None:
        with self._state_lock:
            hops = list(self._settings.get("hops") or [])
            if 0 <= index < len(hops):
                del hops[index]
                self._settings["hops"] = hops
                self._save()

    def add_socks(self, host: str, port: int, user: str = "", password: str = "") -> str:
        host = host.strip()
        if not host:
            return "Enter a proxy host."
        if not (1 <= int(port) <= 65535):
            return "Enter a port from 1 to 65535."
        with self._state_lock:
            hops = list(self._settings.get("hops") or [])
            hops.append({
                "type": "socks",
                "host": host,
                "port": int(port),
                "user": user,
                "password": password,
            })
            self._settings["hops"] = hops
            self._settings["hop_count"] = max(1, len(hops))
            self._save()
        return ""

    def update_socks(self, index: int, host: str, port: int, user: str = "", password: str = "") -> str:
        host = host.strip()
        if not host:
            return "Enter a proxy host."
        if not (1 <= int(port) <= 65535):
            return "Enter a port from 1 to 65535."
        with self._state_lock:
            hops = list(self._settings.get("hops") or [])
            if 0 <= index < len(hops) and hops[index].get("type") == "socks":
                hops[index] = {
                    "type": "socks",
                    "host": host,
                    "port": int(port),
                    "user": user,
                    "password": password,
                }
                self._settings["hops"] = hops
                self._save()
        return ""

    def update_dial_device(self, device_id: str, name: str, kind: str, host: str, port: int) -> str:
        host = host.strip()
        if not host:
            return "Enter the public host of that device."
        if not (1 <= int(port) <= 65535):
            return "Enter a port from 1 to 65535."
        target = None
        with self._state_lock:
            for dev in self._settings.get("devices") or []:
                if isinstance(dev, dict) and str(dev.get("id")) == device_id:
                    dev["name"] = name.strip() or host
                    dev["kind"] = kind or "cloud"
                    dev["host"] = host
                    dev["port"] = int(port)
                    dev["dial"] = True
                    target = dict(dev)
                    break
            self._save()
        if target is not None:
            threading.Thread(target=self._dial_device, args=(target,), name="fc-dial", daemon=True).start()
        return ""

    def pairing_code(self) -> str:
        now = time.time()
        if not self._pair_code or now > self._pair_until:
            self._pair_code = f"{secrets.randbelow(1000000):06d}"
            self._pair_until = now + 600
        return self._pair_code

    def rotate_pairing_code(self) -> str:
        self._pair_code = ""
        return self.pairing_code()

    def add_dial_device(self, name: str, kind: str, host: str, port: int) -> str:
        host = host.strip()
        if not host:
            return "Enter the public host of that virtual machine."
        if not (1 <= int(port) <= 65535):
            return "Enter a port from 1 to 65535."
        device = {
            "id": secrets.token_hex(8),
            "name": name.strip() or host,
            "kind": kind or "cloud",
            "token": secrets.token_hex(16),
            "host": host,
            "port": int(port),
            "dial": True,
        }
        with self._state_lock:
            devices = list(self._settings.get("devices") or [])
            devices.append(device)
            hops = list(self._settings.get("hops") or [])
            hops.append({"type": "device", "id": device["id"]})
            self._settings["devices"] = devices
            self._settings["hops"] = hops
            self._save()
        threading.Thread(target=self._dial_device, args=(device,), name="fc-dial", daemon=True).start()
        return ""

    def remove_device(self, device_id: str) -> None:
        with self._state_lock:
            self._settings["devices"] = [
                device for device in (self._settings.get("devices") or [])
                if str(device.get("id")) != device_id
            ]
            self._settings["hops"] = [
                hop for hop in (self._settings.get("hops") or [])
                if not (hop.get("type") == "device" and hop.get("id") == device_id)
            ]
            self._save()
        session = self._sessions.pop(device_id, None)
        if session is not None:
            session.close()

    def set_vpn_socks(self, host: str, port: int) -> None:
        with self._state_lock:
            self._settings["vpn_socks_host"] = host.strip() or "10.8.0.1"
            self._settings["vpn_socks_port"] = int(port or 1080)
            self._save()

    def set_hub(self, host: str, port: int) -> None:
        with self._state_lock:
            self._settings["hub_host"] = host.strip()
            self._settings["hub_port"] = int(port or 51820)
            self._save()

    def check_exit(self) -> str:
        try:
            ip = self._fetch_exit_ip()
        except Exception as exc:
            with self._state_lock:
                self._exit_ip = ""
            return f"No exit address yet. {exc}"
        with self._state_lock:
            self._exit_ip = ip
            local = self._local_ip
        if local and ip == local:
            return f"Exit {ip} is still this Mac’s address."
        return f"Exit address is {ip}."

    def prepare_incognito(self) -> str:
        choice = str(self._settings.get("incognito_route") or "auto")
        route = self._resolve_incognito_route(choice)
        if not route:
            if not find_tor():
                return "Tor is not installed yet. Click Install Tor to set it up in File Cleaner’s Terminal, or connect a VPN."
            return "Incognito stays closed until Tor is up, or a chain or VPN exit is different from this Mac."
        previous = self._mode
        try:
            if route == "vpn+tor":
                if not self.vpn_handshake_up():
                    return "Start the Mac VPN tunnel first (under Advanced → VPN Hub) to chain VPN → Tor, or switch to Tor."
                error = self.start_tor(wait=True, via_vpn=True)
                if error:
                    return error
            elif route == "tor":
                error = self.start_tor(wait=True, via_vpn=False)
                if error:
                    return error
            else:
                if route == "vpn" and not self.vpn_handshake_up():
                    return "Start the Mac VPN tunnel and wait until the handshake is up. Incognito stays closed until then."
                with self._state_lock:
                    self._incognito_mode = route
                    self._incognito_hold = True
                message = self.check_exit()
                if message.startswith("Exit ") and "still this Mac" in message:
                    with self._state_lock:
                        self._incognito_hold = False
                    return "That exit is still this Mac’s address. Incognito stays closed."
                if message.startswith("No exit"):
                    with self._state_lock:
                        self._incognito_hold = False
                    return message
            with self._state_lock:
                self._saved_mode = "direct"
                self._incognito_hold = True
                self._incognito_mode = route
                self._mode = "direct"
                self._settings["route"] = "direct"
                self._settings["incognito_configured"] = True
                self._save()
        except Exception as exc:
            with self._state_lock:
                self._mode = previous
            return str(exc)
        return ""

    def restore_route(self) -> None:
        with self._state_lock:
            self._incognito_hold = False
            self._mode = "direct"
            self._saved_mode = "direct"
            self._settings["route"] = "direct"
            self._save()

    def set_incognito_route(self, choice: str) -> None:
        if choice not in {"auto", "tor", "chain", "vpn", "vpn+tor"}:
            return
        with self._state_lock:
            self._settings["incognito_route"] = choice
            self._save()

    def incognito_route(self) -> str:
        return str(self._settings.get("incognito_route") or "auto")

    def bridge_mode(self) -> str:
        val = str(self._settings.get("bridge_mode") or "off")
        return val if val in {"off", "snowflake", "custom"} else "off"

    def set_bridge_mode(self, mode: str) -> None:
        if mode not in {"off", "snowflake", "custom"}:
            return
        changed = False
        with self._state_lock:
            if self._settings.get("bridge_mode") != mode:
                self._settings["bridge_mode"] = mode
                self._save()
                changed = True
        if changed and self._tor_proc is not None and self._tor_proc.poll() is None:
            self.stop_tor()
            threading.Thread(
                target=self.start_tor,
                kwargs={"wait": False, "via_vpn": self._incognito_mode == "vpn+tor"},
                name="fc-tor-bridge-restart",
                daemon=True,
            ).start()

    def custom_bridges(self) -> str:
        return str(self._settings.get("custom_bridges") or "")

    def set_custom_bridges(self, text: str) -> None:
        clean = (text or "").strip()
        with self._state_lock:
            self._settings["custom_bridges"] = clean
            self._save()
        if self.bridge_mode() == "custom" and self._tor_proc is not None and self._tor_proc.poll() is None:
            self.stop_tor()
            threading.Thread(
                target=self.start_tor,
                kwargs={"wait": False, "via_vpn": self._incognito_mode == "vpn+tor"},
                name="fc-tor-custom-bridge",
                daemon=True,
            ).start()

    def is_incognito_configured(self) -> bool:
        return bool(self._settings.get("incognito_configured", False))

    def mark_incognito_configured(self, value: bool = True) -> None:
        with self._state_lock:
            self._settings["incognito_configured"] = bool(value)
            self._save()

    def wg_configs(self) -> dict[str, str]:
        wg = self._settings.get("wg") if isinstance(self._settings.get("wg"), dict) else {}
        return {
            "mac": str(wg.get("mac_conf") or ""),
            "hub": str(wg.get("hub_conf") or ""),
            "phone": str(wg.get("phone_conf") or ""),
        }

    def generate_wg(self) -> str:
        hub_host = str(self._settings.get("hub_host") or "").strip()
        if not hub_host:
            return "Enter the public address of the cloud virtual machine first."
        hub_port = int(self._settings.get("hub_port") or 51820)
        mac_priv, mac_pub = _wg_keypair()
        hub_priv, hub_pub = _wg_keypair()
        phone_priv, phone_pub = _wg_keypair()
        if not mac_priv or not hub_priv or not phone_priv:
            return "Install WireGuard tools (brew install wireguard-tools) so File Cleaner can create keys."
        mac_conf = (
            "[Interface]\n"
            f"PrivateKey = {mac_priv}\n"
            "Address = 10.8.0.2/24\n"
            "\n"
            "[Peer]\n"
            f"PublicKey = {hub_pub}\n"
            f"Endpoint = {hub_host}:{hub_port}\n"
            "AllowedIPs = 10.8.0.0/24\n"
            "PersistentKeepalive = 25\n"
        )
        hub_conf = (
            "[Interface]\n"
            f"PrivateKey = {hub_priv}\n"
            "Address = 10.8.0.1/24\n"
            f"ListenPort = {hub_port}\n"
            "\n"
            "# Run a SOCKS5 server on 10.8.0.1:1080 after WireGuard is up.\n"
            "# The browser reaches that address through this tunnel.\n"
            "\n"
            "[Peer]\n"
            f"PublicKey = {mac_pub}\n"
            "AllowedIPs = 10.8.0.2/32\n"
            "\n"
            "[Peer]\n"
            f"PublicKey = {phone_pub}\n"
            "AllowedIPs = 10.8.0.3/32\n"
        )
        phone_conf = (
            "[Interface]\n"
            f"PrivateKey = {phone_priv}\n"
            "Address = 10.8.0.3/24\n"
            "DNS = 1.1.1.1\n"
            "\n"
            "[Peer]\n"
            f"PublicKey = {hub_pub}\n"
            f"Endpoint = {hub_host}:{hub_port}\n"
            "AllowedIPs = 0.0.0.0/0, ::/0\n"
            "PersistentKeepalive = 25\n"
        )
        with self._state_lock:
            self._settings["wg"] = {
                "mac_private": mac_priv,
                "mac_public": mac_pub,
                "hub_public": hub_pub,
                "mac_conf": mac_conf,
                "hub_conf": hub_conf,
                "phone_conf": phone_conf,
            }
            self._save()
        self._write_secret(WG_DIR / "mac.conf", mac_conf)
        self._write_secret(WG_DIR / "hub.conf", hub_conf)
        self._write_secret(WG_DIR / "phone.conf", phone_conf)
        return ""

    def all_apps_config(self) -> str:
        wg = self._settings.get("wg") if isinstance(self._settings.get("wg"), dict) else {}
        mac_priv = str(wg.get("mac_private") or "")
        hub_pub = str(wg.get("hub_public") or "")
        hub_host = str(self._settings.get("hub_host") or "")
        hub_port = int(self._settings.get("hub_port") or 51820)
        if not mac_priv or not hub_pub or not hub_host:
            return ""
        return (
            "[Interface]\n"
            f"PrivateKey = {mac_priv}\n"
            "Address = 10.8.0.2/24\n"
            "DNS = 1.1.1.1\n"
            "\n"
            "[Peer]\n"
            f"PublicKey = {hub_pub}\n"
            f"Endpoint = {hub_host}:{hub_port}\n"
            "AllowedIPs = 0.0.0.0/0, ::/0\n"
            "PersistentKeepalive = 25\n"
        )

    def start_mac_tunnel(self, *, all_apps: bool = False) -> str:
        if not find_wg_quick():
            return "Install WireGuard tools with: brew install wireguard-tools"
        if all_apps:
            text = self.all_apps_config()
            name = "filecleaner-all.conf"
            if not text:
                return "Generate the VPN configs after you set the hub address."
        else:
            text = self.wg_configs().get("mac") or ""
            name = "filecleaner.conf"
            if not text:
                return "Generate the VPN configs after you set the hub address."
        path = WG_DIR / name
        self._write_secret(path, text)
        error = _admin_shell(f"{find_wg_quick()} up {path}")
        if error:
            return error
        self._wg_started = True
        return "The Mac tunnel is up." if not all_apps else "All Mac apps are using the VPN exit. DNS is set to 1.1.1.1 through the tunnel."

    def stop_mac_tunnel(self) -> str:
        quick = find_wg_quick()
        if not quick:
            self._wg_started = False
            return ""
        messages = []
        for name in ("filecleaner-all.conf", "filecleaner.conf"):
            path = WG_DIR / name
            if path.is_file():
                error = _admin_shell(f"{quick} down {path}")
                if error and "is not a WireGuard interface" not in error:
                    messages.append(error)
        self._wg_started = False
        return messages[0] if messages else "The Mac tunnel is down."

    def vpn_handshake_up(self) -> bool:
        wg = find_wg()
        if not wg:
            return False
        try:
            result = subprocess.run([wg, "show", "all"], capture_output=True, text=True, timeout=5)
        except (OSError, subprocess.TimeoutExpired):
            return False
        text = result.stdout.lower()
        return "latest handshake" in text

    def start_tor(self, wait: bool = False, *, via_vpn: bool = False) -> str:
        with self._tor_lock:
            return self._start_tor_locked(wait, via_vpn=via_vpn)

    def _write_torrc(self, socks_port: int, control_port: int, *, via_vpn: bool = False) -> Path:
        self._tor_data.mkdir(parents=True, exist_ok=True)
        lines = [
            f"DataDirectory {self._tor_data}",
            f"SocksPort 127.0.0.1:{socks_port} IsolateSOCKSAuth",
            f"ControlPort 127.0.0.1:{control_port}",
            "CookieAuthentication 1",
            "SafeLogging 1",
            "ClientUseIPv6 0",
        ]
        country = str(self._settings.get("exit_country") or "").lower().strip()
        if country:
            lines.append(f"ExitNodes {{{country}}}")
            lines.append("StrictNodes 1")
        if via_vpn:
            vpn_host = str(self._settings.get("vpn_socks_host") or "10.8.0.1")
            vpn_port = int(self._settings.get("vpn_socks_port") or 1080)
            lines.append(f"Socks5Proxy {vpn_host}:{vpn_port}")
        bmode = self.bridge_mode()
        if bmode == "snowflake":
            sf = find_snowflake()
            if sf:
                lines.append("UseBridges 1")
                lines.append(f"ClientTransportPlugin snowflake exec {sf}")
                lines.extend(DEFAULT_SNOWFLAKE_BRIDGES)
        elif bmode == "custom":
            raw_bridges = [ln.strip() for ln in self.custom_bridges().splitlines() if ln.strip()]
            if raw_bridges:
                lines.append("UseBridges 1")
                obfs = find_obfs4()
                if obfs:
                    lines.append(f"ClientTransportPlugin obfs4 exec {obfs}")
                sf = find_snowflake()
                if sf:
                    lines.append(f"ClientTransportPlugin snowflake exec {sf}")
                for ln in raw_bridges:
                    lines.append(ln if ln.lower().startswith("bridge ") else f"Bridge {ln}")
        torrc = self._tor_data / "torrc"
        torrc.write_text("\n".join(lines) + "\n", encoding="utf-8")
        return torrc

    def _start_tor_locked(self, wait: bool, *, via_vpn: bool = False) -> str:
        if (
            self._tor_proc is not None
            and self._tor_proc.poll() is None
            and self._bootstrap >= 100
            and getattr(self, "_tor_via_vpn", False) == bool(via_vpn)
        ):
            self.refresh_circuit()
            return ""
        if self._tor_proc is not None and self._tor_proc.poll() is None and getattr(self, "_tor_via_vpn", False) != bool(via_vpn):
            self.stop_tor()
        binary = find_tor()
        if not binary:
            self._tor_error = "Tor is not installed."
            return "Tor is not installed. Install it with Homebrew: brew install tor"
        if self._tor_proc is None or self._tor_proc.poll() is not None:
            socks_port = _free_port()
            control_port = _free_port()
            torrc = self._write_torrc(socks_port, control_port, via_vpn=via_vpn)
            try:
                self._tor_proc = subprocess.Popen(
                    [binary, "-f", str(torrc)],
                    stdout=subprocess.DEVNULL,
                    stderr=subprocess.DEVNULL,
                )
            except OSError as exc:
                self._tor_error = str(exc)
                return f"Tor did not start. {exc}"
            self._tor_socks_port = socks_port
            self._tor_control_port = control_port
            self._tor_via_vpn = bool(via_vpn)
            self._bootstrap = 0
            self._tor_error = ""
        deadline = time.time() + (60 if wait else 0)
        while True:
            self._read_bootstrap()
            if self._bootstrap >= 100:
                country = str(self._settings.get("exit_country") or "")
                if country:
                    self.set_country(country)
                self.refresh_circuit()
                return ""
            if self._tor_proc is not None and self._tor_proc.poll() is not None:
                self._tor_error = "Tor stopped while it was connecting."
                return self._tor_error
            if not wait:
                threading.Thread(target=self._watch_tor_bootstrap, name="fc-tor-watch", daemon=True).start()
                return ""
            if time.time() > deadline:
                return "Tor is still connecting. Try Incognito again in a moment."
            time.sleep(0.4)

    def _watch_tor_bootstrap(self) -> None:
        deadline = time.time() + 60
        while not self._stop and time.time() < deadline:
            proc = self._tor_proc
            if proc is None or proc.poll() is not None:
                return
            self._read_bootstrap()
            if self._bootstrap >= 100:
                country = str(self._settings.get("exit_country") or "")
                if country:
                    self.set_country(country)
                self.refresh_circuit()
                return
            time.sleep(0.5)

    def stop_tor(self) -> None:
        proc = self._tor_proc
        self._tor_proc = None
        self._bootstrap = 0
        self._tor_socks_port = 0
        self._tor_control_port = 0
        if proc is None or proc.poll() is not None:
            return
        proc.terminate()
        try:
            proc.wait(timeout=3)
        except subprocess.TimeoutExpired:
            proc.kill()

    def refresh_circuit(self) -> None:
        reply = self._tor_command("GETINFO circuit-status")
        circuit = ""
        for line in reply.splitlines():
            if " BUILT " in line and "PURPOSE=GENERAL" in line:
                hops = []
                for part in line.split():
                    if part.startswith("$") and "~" in part:
                        hops.append(part.split("~", 1)[1].split(",")[0])
                if hops:
                    circuit = " → ".join(hops[:3])
                    break
        self._circuit = circuit

    def _resolve_incognito_route(self, choice: str) -> str:
        if choice == "vpn+tor":
            return "vpn+tor" if find_tor() else ""
        if choice == "tor":
            return "tor" if find_tor() else ""
        if choice == "chain":
            return "chain" if self._usable_hops() else ""
        if choice == "vpn":
            return "vpn" if self.vpn_handshake_up() or self.wg_configs().get("mac") else ""
        if find_tor():
            return "tor"
        if self._usable_hops():
            return "chain"
        if self.vpn_handshake_up():
            return "vpn"
        return ""

    def _usable_hops(self) -> list[dict]:
        with self._state_lock:
            hops = list(self._settings.get("hops") or [])
            count = max(1, int(self._settings.get("hop_count") or 1))
        usable = []
        for hop in hops:
            if hop.get("type") == "device":
                session = self._sessions.get(str(hop.get("id") or ""))
                if session is None or not session.alive:
                    continue
            usable.append(hop)
            if len(usable) >= count:
                break
        return usable

    def _accept_loop(self, server: socket.socket) -> None:
        while not self._stop:
            try:
                client, _addr = server.accept()
            except socket.timeout:
                continue
            except OSError:
                break
            threading.Thread(target=self._handle_client, args=(client,), daemon=True).start()

    def _handle_client(self, client: socket.socket) -> None:
        remote = None
        try:
            client.settimeout(20)
            first = _recvall(client, 1)
            if first == b"\x05":
                remote = self._handle_socks5_client(client)
            else:
                remote = self._handle_http_proxy_client(client, first)
            if remote is not None:
                client.settimeout(None)
                _splice(client, remote)
                remote = None
        except Exception:
            pass
        finally:
            for sock in (client, remote):
                if sock is not None:
                    try:
                        sock.close()
                    except OSError:
                        pass

    def _handle_socks5_client(self, client: socket.socket):
        try:
            nmethods = _recvall(client, 1)[0]
            methods = _recvall(client, nmethods) if nmethods else b""
            if 0 not in methods:
                client.sendall(b"\x05\xff")
                return None
            client.sendall(b"\x05\x00")
            req = _recvall(client, 4)
            if req[1] != 1:
                client.sendall(b"\x05\x07\x00\x01\x00\x00\x00\x00\x00\x00")
                return None
            host = _read_socks_host(client, req[3])
            port = struct.unpack("!H", _recvall(client, 2))[0]
            remote = self._connect_upstream(host, port, force_mode="direct")
            client.sendall(b"\x05\x00\x00\x01\x00\x00\x00\x00\x00\x00")
            return remote
        except Exception:
            try:
                client.sendall(b"\x05\x05\x00\x01\x00\x00\x00\x00\x00\x00")
            except OSError:
                pass
            return None

    def _handle_http_proxy_client(self, client: socket.socket, first: bytes):
        buf = bytearray(first)
        while b"\r\n\r\n" not in buf:
            if len(buf) > 65536:
                return None
            chunk = client.recv(4096)
            if not chunk:
                return None
            buf.extend(chunk)
        head_bytes, remainder = bytes(buf).split(b"\r\n\r\n", 1)
        lines = head_bytes.decode("latin-1", "replace").split("\r\n")
        if not lines or " " not in lines[0]:
            return None
        parts = lines[0].split(" ", 2)
        if len(parts) < 3:
            return None
        method, target, version = parts[0], parts[1], parts[2]

        auth_user = ""
        for line in lines[1:]:
            if ":" not in line:
                continue
            k, v = line.split(":", 1)
            if k.strip().lower() == "proxy-authorization":
                val = v.strip()
                if val.lower().startswith("basic "):
                    try:
                        decoded = base64.b64decode(val[6:].strip()).decode("utf-8", "replace")
                        if ":" in decoded:
                            u, p = decoded.split(":", 1)
                            if secrets.compare_digest(p, self._proxy_secret) and (
                                u == "direct" or u == "incognito" or u.startswith("incognito-")
                            ):
                                auth_user = u
                    except Exception:
                        pass
                break

        if not auth_user:
            client.sendall(
                b"HTTP/1.1 407 Proxy Authentication Required\r\n"
                b'Proxy-Authenticate: Basic realm="FileCleaner"\r\n'
                b"Content-Length: 0\r\n"
                b"Connection: close\r\n\r\n"
            )
            return None

        if method.upper() == "CONNECT":
            host, port = _split_host_port(target, 443)
            if not host:
                return None
            try:
                remote = self._connect_upstream(host, port, force_mode=auth_user)
            except Exception:
                client.sendall(b"HTTP/1.1 502 Bad Gateway\r\nContent-Length: 0\r\nConnection: close\r\n\r\n")
                return None
            client.sendall(b"HTTP/1.1 200 Connection Established\r\n\r\n")
            if remainder:
                remote.sendall(remainder)
            return remote

        parsed = urlsplit(target)
        host = parsed.hostname or ""
        port = parsed.port or (443 if parsed.scheme == "https" else 80)
        if not host:
            for line in lines[1:]:
                if line.lower().startswith("host:"):
                    host, port = _split_host_port(line.split(":", 1)[1].strip(), 80)
                    break
        if not host:
            return None
        origin_path = (parsed.path or "/") + (f"?{parsed.query}" if parsed.query else "")
        out_headers = [f"{method} {origin_path} {version}"]
        for line in lines[1:]:
            low = line.lower()
            if low.startswith("proxy-authorization:") or low.startswith("proxy-connection:"):
                continue
            out_headers.append(line)
        payload = ("\r\n".join(out_headers) + "\r\n\r\n").encode("latin-1") + remainder
        try:
            remote = self._connect_upstream(host, port, force_mode=auth_user)
        except Exception:
            client.sendall(b"HTTP/1.1 502 Bad Gateway\r\nContent-Length: 0\r\nConnection: close\r\n\r\n")
            return None
        remote.sendall(payload)
        return remote

    def _connect_upstream(self, host: str, port: int, *, force_mode: str | None = None):
        stream_user = ""
        with self._state_lock:
            if force_mode == "direct":
                mode = "direct"
            elif force_mode and (force_mode == "incognito" or force_mode.startswith("incognito-")):
                stream_user = force_mode
                mode = self._incognito_mode if self._incognito_hold else self._resolve_incognito_route(
                    str(self._settings.get("incognito_route") or "auto")
                ) or "tor"
            else:
                mode = self._incognito_mode if self._incognito_hold else self._mode
            tor_port = self._tor_socks_port
            vpn_host = str(self._settings.get("vpn_socks_host") or "10.8.0.1")
            vpn_port = int(self._settings.get("vpn_socks_port") or 1080)
        if mode in ("tor", "vpn+tor"):
            if not tor_port:
                raise ConnectionError("Tor is not ready")
            # Per-tab SOCKS5 username triggers Tor IsolateSOCKSAuth -> separate circuit & exit IP per Incognito tab
            tor_hop = {
                "host": "127.0.0.1",
                "port": tor_port,
                "user": stream_user,
                "password": "1" if stream_user else "",
            }
            return _socks_chain([tor_hop], host, port)
        if mode == "vpn":
            return _socks_chain([{"host": vpn_host, "port": vpn_port, "user": "", "password": ""}], host, port)
        if mode == "chain":
            hops = self._usable_hops()
            devices = [hop for hop in hops if hop.get("type") == "device"]
            socks = [hop for hop in hops if hop.get("type") == "socks"]
            if devices:
                note = "SOCKS hops stay unused while a paired device is the exit." if socks else ""
                with self._state_lock:
                    self._chain_note = note
                return self._connect_devices(devices, host, port)
            with self._state_lock:
                self._chain_note = ""
            if not socks:
                raise ConnectionError("the chain has no usable hop")
            return _socks_chain(socks, host, port)
        return socket.create_connection((host, port), timeout=20)

    def _connect_devices(self, devices: list[dict], host: str, port: int):
        sessions = []
        for device in devices:
            session = self._sessions.get(str(device.get("id") or ""))
            if session is None or not session.alive:
                raise ConnectionError("A selected device is offline.")
            sessions.append(session)
        inner = sessions[-1].open_stream(host, port)
        if len(sessions) == 1:
            return inner
        return _Hairpin(inner, sessions[:-1])

    def _fetch_exit_ip(self) -> str:
        sock = self._connect_upstream("api.ipify.org", 443, force_mode="incognito" if self._incognito_hold else None)
        try:
            tls = ssl.create_default_context().wrap_socket(sock, server_hostname="api.ipify.org")
            tls.sendall(b"GET / HTTP/1.1\r\nHost: api.ipify.org\r\nConnection: close\r\n\r\n")
            raw = b""
            while True:
                chunk = tls.recv(4096)
                if not chunk:
                    break
                raw += chunk
            body = raw.split(b"\r\n\r\n", 1)[-1].decode().strip()
            if not body or len(body) > 64:
                raise ConnectionError("unexpected address check")
            return body
        finally:
            try:
                sock.close()
            except OSError:
                pass

    def _learn_local_ip(self) -> None:
        try:
            with urlopen("https://api.ipify.org", timeout=8) as response:
                ip = response.read().decode().strip()
        except Exception:
            return
        if ip and len(ip) < 64:
            with self._state_lock:
                self._local_ip = ip

    def _read_bootstrap(self) -> None:
        reply = self._tor_command("GETINFO status/bootstrap-phase")
        for part in reply.replace("\r", "").split():
            if part.startswith("PROGRESS="):
                try:
                    self._bootstrap = int(part.split("=", 1)[1])
                except ValueError:
                    pass
            if part.startswith("SUMMARY="):
                self._bootstrap_summary = part.split("=", 1)[1].strip('"')

    def _tor_command(self, command: str) -> str:
        port = self._tor_control_port
        if not port:
            return ""
        cookie = self._tor_data / "control_auth_cookie"
        if not cookie.is_file():
            return ""
        try:
            sock = socket.create_connection(("127.0.0.1", port), timeout=5)
        except OSError:
            return ""
        try:
            token = cookie.read_bytes().hex()
            sock.sendall(f"AUTHENTICATE {token}\r\n".encode())
            auth = _read_control(sock)
            if not auth.startswith("250"):
                return auth
            sock.sendall(f"{command}\r\n".encode())
            return _read_control(sock)
        except OSError:
            return ""
        finally:
            try:
                sock.close()
            except OSError:
                pass

    def _start_listener(self) -> None:
        try:
            cert, key, fingerprint = _ensure_cert(_support() / "tunnel")
        except Exception as exc:
            self._pair_error = f"Device pairing is unavailable. {exc}"
            return
        self._cert_fingerprint = fingerprint
        saved = int(self._settings.get("listen_port") or 0)
        sock = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
        sock.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
        try:
            sock.bind(("0.0.0.0", saved if 1 <= saved <= 65535 else 0))
        except OSError:
            sock.bind(("0.0.0.0", 0))
        sock.listen(16)
        sock.settimeout(1.0)
        self._listen_port = int(sock.getsockname()[1])
        with self._state_lock:
            self._settings["listen_port"] = self._listen_port
            self._save()
        context = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
        context.load_cert_chain(cert, key)
        threading.Thread(
            target=self._listen_loop, args=(sock, context), name="fc-pair", daemon=True,
        ).start()
        for device in list(self._settings.get("devices") or []):
            if isinstance(device, dict) and device.get("dial"):
                threading.Thread(target=self._dial_device, args=(device,), daemon=True).start()

    def _listen_loop(self, server: socket.socket, context: ssl.SSLContext) -> None:
        while not self._stop:
            try:
                client, _addr = server.accept()
            except socket.timeout:
                continue
            except OSError:
                break
            try:
                tls = context.wrap_socket(client, server_side=True)
            except ssl.SSLError:
                client.close()
                continue
            threading.Thread(target=self._accept_device, args=(tls,), daemon=True).start()

    def _accept_device(self, tls: ssl.SSLSocket) -> None:
        try:
            tls.settimeout(20)
            kind, payload = _read_frame(tls)
            if kind != TYPE_HELLO:
                tls.close()
                return
            hello = json.loads(payload.decode() or "{}")
            device = self._authorize(hello)
            if device is None:
                _send_frame(tls, TYPE_WELCOME, json.dumps({"ok": False}).encode())
                tls.close()
                return
            _send_frame(tls, TYPE_WELCOME, json.dumps({"ok": True, "token": device["token"]}).encode())
            tls.settimeout(None)
            self._attach_session(device, tls)
        except Exception:
            try:
                tls.close()
            except OSError:
                pass

    def _authorize(self, hello: dict) -> dict | None:
        token = str(hello.get("token") or "")
        code = str(hello.get("code") or "")
        with self._state_lock:
            devices = list(self._settings.get("devices") or [])
            if token:
                for device in devices:
                    saved = str(device.get("token") or "") if isinstance(device, dict) else ""
                    if saved and len(saved) == len(token) and secrets.compare_digest(saved, token):
                        return device
            if not code or code != self._pair_code or time.time() > self._pair_until:
                return None
            device = {
                "id": secrets.token_hex(8),
                "name": str(hello.get("name") or "Device").strip()[:40] or "Device",
                "kind": str(hello.get("kind") or "computer"),
                "token": secrets.token_hex(16),
                "host": "",
                "port": 0,
                "dial": False,
            }
            devices.append(device)
            hops = list(self._settings.get("hops") or [])
            hops.append({"type": "device", "id": device["id"]})
            self._settings["devices"] = devices
            self._settings["hops"] = hops
            self._pair_code = ""
            self._save()
            return device

    def _dial_device(self, device: dict) -> None:
        device_id = str(device.get("id") or "")
        if not device_id or device_id in self._dialing:
            return
        self._dialing.add(device_id)
        try:
            self._dial_until_connected(device)
        finally:
            self._dialing.discard(device_id)

    def _dial_until_connected(self, device: dict) -> None:
        host = str(device.get("host") or "")
        port = int(device.get("port") or 0)
        if not host or not port:
            return
        while not self._stop:
            try:
                raw = socket.create_connection((host, port), timeout=15)
                tls = ssl.create_default_context()
                tls.check_hostname = False
                tls.verify_mode = ssl.CERT_NONE
                sock = tls.wrap_socket(raw, server_hostname=host)
                hello = {
                    "op": "hello",
                    "token": device.get("token") or "",
                    "code": self.pairing_code(),
                    "name": device.get("name") or "Mac",
                }
                _send_frame(sock, TYPE_HELLO, json.dumps(hello).encode())
                kind, payload = _read_frame(sock)
                if kind != TYPE_WELCOME:
                    sock.close()
                else:
                    body = json.loads(payload.decode() or "{}")
                    if body.get("ok"):
                        welcome_token = str(body.get("token") or "")
                        if welcome_token:
                            self._remember_token(str(device.get("id") or ""), welcome_token)
                            device["token"] = welcome_token
                        sock.settimeout(None)
                        self._attach_session(device, sock)
                        return
                    sock.close()
            except Exception:
                pass
            time.sleep(5)

    def _remember_token(self, device_id: str, token: str) -> None:
        with self._state_lock:
            for device in self._settings.get("devices") or []:
                if isinstance(device, dict) and str(device.get("id")) == device_id:
                    device["token"] = token
            self._save()

    def _attach_session(self, device: dict, sock: ssl.SSLSocket) -> None:
        device_id = str(device.get("id") or "")
        previous = self._sessions.get(device_id)
        if previous is not None:
            previous.close()
        session = DeviceSession(self, sock, device)
        self._sessions[device_id] = session
        session.ping()

    def _ping_loop(self) -> None:
        while not self._stop:
            time.sleep(20)
            for session in list(self._sessions.values()):
                if time.time() - session.last_pong > 50:
                    session.alive = False
                else:
                    session.ping()
            for device in list(self._settings.get("devices") or []):
                if isinstance(device, dict) and device.get("dial"):
                    session = self._sessions.get(str(device.get("id") or ""))
                    if session is None or not session.alive:
                        threading.Thread(target=self._dial_device, args=(device,), daemon=True).start()

    def _load(self) -> dict:
        try:
            data = json.loads(SETTINGS_PATH.read_text(encoding="utf-8"))
        except (OSError, json.JSONDecodeError):
            data = {}
        if not isinstance(data, dict):
            data = {}
        data.setdefault("route", "direct")
        data.setdefault("hops", [])
        data.setdefault("hop_count", 1)
        data.setdefault("devices", [])
        data.setdefault("incognito_route", "auto")
        data.setdefault("incognito_configured", False)
        # Always start normal browsing on Direct so normal tabs never get stuck on Tor/VPN.
        data["route"] = "direct"
        self._mode = "direct"
        self._saved_mode = "direct"
        return data

    def _save(self) -> None:
        _support()
        blob = json.dumps(self._settings, indent=2).encode()
        tmp = SETTINGS_PATH.with_suffix(".json.tmp")
        tmp.write_bytes(blob)
        os.chmod(tmp, 0o600)
        tmp.replace(SETTINGS_PATH)

    def _write_secret(self, path: Path, text: str) -> None:
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(text, encoding="utf-8")
        os.chmod(path, 0o600)


def _split_host_port(authority: str, default_port: int) -> tuple[str, int]:
    authority = authority.strip()
    if not authority:
        return "", default_port
    if authority.startswith("["):
        end = authority.find("]")
        if end < 0:
            return "", default_port
        host = authority[1:end]
        rest = authority[end + 1:]
        if rest.startswith(":"):
            try:
                return host, int(rest[1:])
            except ValueError:
                return host, default_port
        return host, default_port
    if ":" in authority:
        host, port_s = authority.rsplit(":", 1)
        try:
            return host, int(port_s)
        except ValueError:
            return host, default_port
    return authority, default_port


def _read_socks_host(sock: socket.socket, atyp: int) -> str:
    if atyp == 1:
        return socket.inet_ntoa(_recvall(sock, 4))
    if atyp == 4:
        return socket.inet_ntop(socket.AF_INET6, _recvall(sock, 16))
    if atyp == 3:
        length = _recvall(sock, 1)[0]
        return _recvall(sock, length).decode()
    raise ConnectionError("unsupported address")


def _consume_socks_bound(sock: socket.socket, atyp: int) -> None:
    if atyp == 1:
        _recvall(sock, 6)
    elif atyp == 4:
        _recvall(sock, 18)
    elif atyp == 3:
        _recvall(sock, _recvall(sock, 1)[0] + 2)


def _socks_greet(sock: socket.socket, user: str, password: str) -> None:
    if user:
        sock.sendall(b"\x05\x02\x00\x02")
    else:
        sock.sendall(b"\x05\x01\x00")
    reply = _recvall(sock, 2)
    if reply[0] != 5:
        raise ConnectionError("upstream is not SOCKS5")
    if reply[1] == 2:
        user_b = user.encode()
        pass_b = password.encode()
        sock.sendall(bytes([1, len(user_b)]) + user_b + bytes([len(pass_b)]) + pass_b)
        if _recvall(sock, 2)[1] != 0:
            raise ConnectionError("proxy refused the username")
    elif reply[1] != 0:
        raise ConnectionError("proxy requires authentication")


def _socks_connect(sock: socket.socket, host: str, port: int) -> None:
    try:
        ip = socket.inet_aton(host)
        addr = b"\x01" + ip
    except OSError:
        try:
            ip6 = socket.inet_pton(socket.AF_INET6, host)
            addr = b"\x04" + ip6
        except OSError:
            host_b = host.encode("idna")
            if len(host_b) > 255:
                raise ConnectionError("hostname too long")
            addr = b"\x03" + bytes([len(host_b)]) + host_b
    sock.sendall(b"\x05\x01\x00" + addr + struct.pack("!H", port))
    head = _recvall(sock, 4)
    if head[1] != 0:
        raise ConnectionError("proxy could not connect")
    _consume_socks_bound(sock, head[3])


def _socks_chain(hops: list[dict], host: str, port: int) -> socket.socket:
    first = hops[0]
    sock = socket.create_connection((first["host"], int(first["port"])), timeout=20)
    _socks_greet(sock, str(first.get("user") or ""), str(first.get("password") or ""))
    for hop in hops[1:]:
        _socks_connect(sock, str(hop["host"]), int(hop["port"]))
        _socks_greet(sock, str(hop.get("user") or ""), str(hop.get("password") or ""))
    _socks_connect(sock, host, port)
    return sock


def _splice(left, right) -> None:
    def pump(src, dst) -> None:
        try:
            while True:
                data = src.recv(65536)
                if not data:
                    break
                dst.sendall(data)
        except Exception:
            pass
        finally:
            try:
                dst.close()
            except Exception:
                pass

    if _can_select(left) and _can_select(right):
        sockets = [left, right]
        try:
            while True:
                ready, _, _ = select.select(sockets, [], [], 60)
                if not ready:
                    continue
                for item in ready:
                    data = item.recv(65536)
                    if not data:
                        return
                    other = right if item is left else left
                    other.sendall(data)
        except Exception:
            return
        finally:
            for item in sockets:
                try:
                    item.close()
                except Exception:
                    pass
        return
    other = threading.Thread(target=pump, args=(right, left), daemon=True)
    other.start()
    pump(left, right)


def _can_select(sock) -> bool:
    try:
        select.select([sock], [], [], 0)
        return True
    except Exception:
        return False


def _read_control(sock: socket.socket) -> str:
    sock.settimeout(8)
    buf = b""
    while len(buf) < 200_000:
        chunk = sock.recv(4096)
        if not chunk:
            break
        buf += chunk
        text = buf.decode("utf-8", "replace")
        if "\n" not in text:
            continue
        lines = text.splitlines()
        if any(line.startswith("250+") or line.startswith("650+") for line in lines):
            if not text.rstrip().endswith("\n.") and "\n.\n" not in text and not text.rstrip().endswith("\r\n."):
                if not any(line == "." for line in lines):
                    continue
        if lines[-1].startswith("250") or lines[-1].startswith("5") or lines[-1].startswith("4"):
            return text
    return buf.decode("utf-8", "replace")


def _wg_keypair() -> tuple[str, str]:
    try:
        from cryptography.hazmat.primitives.asymmetric.x25519 import X25519PrivateKey
        from cryptography.hazmat.primitives import serialization
        key = X25519PrivateKey.generate()
        private = base64.b64encode(key.private_bytes(
            encoding=serialization.Encoding.Raw,
            format=serialization.PrivateFormat.Raw,
            encryption_algorithm=serialization.NoEncryption(),
        )).decode()
        public = base64.b64encode(key.public_key().public_bytes(
            encoding=serialization.Encoding.Raw,
            format=serialization.PublicFormat.Raw,
        )).decode()
        return private, public
    except Exception:
        pass
    wg = find_wg()
    if not wg:
        return "", ""
    try:
        private = subprocess.check_output([wg, "genkey"], text=True, timeout=5).strip()
        public = subprocess.check_output([wg, "pubkey"], input=private + "\n", text=True, timeout=5).strip()
    except (OSError, subprocess.TimeoutExpired, subprocess.CalledProcessError):
        return "", ""
    return private, public


def _ensure_cert(directory: Path) -> tuple[Path, Path, str]:
    directory.mkdir(parents=True, exist_ok=True)
    cert = directory / "tunnel.pem"
    key = directory / "tunnel.key"
    if not cert.is_file() or not key.is_file():
        subprocess.run(
            [
                "openssl", "req", "-x509", "-newkey", "rsa:2048",
                "-keyout", str(key), "-out", str(cert),
                "-days", "3650", "-nodes", "-subj", "/CN=FileCleanerTunnel",
            ],
            check=True,
            capture_output=True,
        )
        os.chmod(key, 0o600)
    fingerprint = subprocess.check_output(
        ["openssl", "x509", "-in", str(cert), "-noout", "-fingerprint", "-sha256"],
        text=True,
        timeout=5,
    ).strip()
    return cert, key, fingerprint


def _admin_shell(command: str) -> str:
    quoted = command.replace("\\", "\\\\").replace('"', '\\"')
    try:
        result = subprocess.run(
            ["osascript", "-e", f'do shell script "{quoted}" with administrator privileges'],
            capture_output=True,
            text=True,
            timeout=180,
        )
    except (OSError, subprocess.TimeoutExpired) as exc:
        return str(exc)
    if result.returncode != 0:
        message = (result.stderr or result.stdout or "The administrator prompt was cancelled.").strip()
        return message
    return ""


_router: PrivacyRouter | None = None
_router_lock = threading.Lock()


def ensure_forwarder() -> int:
    global _router
    with _router_lock:
        if _router is None:
            _router = PrivacyRouter()
            try:
                return _router.start()
            except Exception:
                _router = None
                return 0
        return _router.port


def router() -> PrivacyRouter:
    ensure_forwarder()
    if _router is None:
        raise RuntimeError("privacy forwarder did not start")
    return _router


def forwarder_port() -> int:
    return ensure_forwarder()


def shutdown_privacy() -> None:
    if _router is not None:
        _router.shutdown()


def attach_direct_proxy_auth(page) -> None:
    """Authenticate non-browser QWebEnginePages with the local privacy forwarder in direct mode."""
    if page is None or not hasattr(page, "proxyAuthenticationRequired"):
        return
    if getattr(page, "_fc_direct_proxy_auth_cb", None) is not None:
        return

    def _on_proxy_auth(_request_url, authenticator, _proxy_host) -> None:
        try:
            secret = router().proxy_secret()
        except Exception:
            return
        authenticator.setUser("direct")
        authenticator.setPassword(secret)

    page._fc_direct_proxy_auth_cb = _on_proxy_auth
    page.proxyAuthenticationRequired.connect(_on_proxy_auth)
