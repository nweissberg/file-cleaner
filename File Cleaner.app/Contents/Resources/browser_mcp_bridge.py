"""Live Browser & DevTools MCP Bridge for File Cleaner's embedded Chromium browser.

Provides:
- Loopback Chromium DevTools Protocol (CDP) setup (QTWEBENGINE_REMOTE_DEBUGGING)
  and zero-dependency RFC 6455 WebSocket CDP client (single & batched commands)
- Always-on per-tab DevTools telemetry (console logs, JS errors, fetch/XHR/resource network)
- Separate animated AI virtual cursor overlay (AICursorOverlay) that never touches
  the user's real OS cursor
- Instant User Take Back Control state machine (banner button, Esc, or clicking/typing
  inside the browser immediately reclaims control and pauses AI actions)
- Authenticated loopback HTTP JSON-RPC bridge server connecting file_cleaner_mcp.py
  directly to every tab in the live File Cleaner app
"""

from __future__ import annotations

import base64
from collections import deque
import hmac
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import json
import math
import os
from pathlib import Path
import secrets
import socket
import struct
import threading
import time
from typing import Any, Callable
from urllib.error import URLError
from urllib.parse import urlsplit
from urllib.request import Request, urlopen

from scan_cache import APP_ID, read_json, write_json

try:
    from PySide6.QtCore import QBuffer, QEvent, QIODevice, QObject, QPointF, QRectF, Qt, QTimer, Signal
    from PySide6.QtGui import (
        QColor,
        QFont,
        QFontMetricsF,
        QLinearGradient,
        QPainter,
        QPainterPath,
        QPen,
        QPolygonF,
    )
    from PySide6.QtWidgets import QApplication, QWidget
    HAS_QT = True
except ImportError:
    HAS_QT = False


APP_SUPPORT_DIR = Path.home() / "Library/Application Support" / APP_ID
BRIDGE_STATE_PATH = APP_SUPPORT_DIR / "browser_bridge.json"

_DEFAULT_CDP_PORT_START = 9229
_DEFAULT_CDP_PORT_END = 9245

_SPECIAL_KEYS: dict[str, tuple[str, str, int, str]] = {
    # name_lower: (key, code, windowsVirtualKeyCode, text)
    "enter": ("Enter", "Enter", 13, "\r"),
    "return": ("Enter", "Enter", 13, "\r"),
    "tab": ("Tab", "Tab", 9, ""),
    "escape": ("Escape", "Escape", 27, ""),
    "esc": ("Escape", "Escape", 27, ""),
    "backspace": ("Backspace", "Backspace", 8, ""),
    "delete": ("Delete", "Delete", 46, ""),
    "space": (" ", "Space", 32, " "),
    " ": (" ", "Space", 32, " "),
    "arrowup": ("ArrowUp", "ArrowUp", 38, ""),
    "up": ("ArrowUp", "ArrowUp", 38, ""),
    "arrowdown": ("ArrowDown", "ArrowDown", 40, ""),
    "down": ("ArrowDown", "ArrowDown", 40, ""),
    "arrowleft": ("ArrowLeft", "ArrowLeft", 37, ""),
    "left": ("ArrowLeft", "ArrowLeft", 37, ""),
    "arrowright": ("ArrowRight", "ArrowRight", 39, ""),
    "right": ("ArrowRight", "ArrowRight", 39, ""),
    "home": ("Home", "Home", 36, ""),
    "end": ("End", "End", 35, ""),
    "pageup": ("PageUp", "PageUp", 33, ""),
    "pagedown": ("PageDown", "PageDown", 34, ""),
}


# ======================================================================
# 1. QtWebEngine Remote Debugging (CDP) Startup Configuration
# ======================================================================

def _pick_free_loopback_port(preferred_start: int = _DEFAULT_CDP_PORT_START, preferred_end: int = _DEFAULT_CDP_PORT_END) -> int:
    for port in range(preferred_start, preferred_end + 1):
        with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as sock:
            sock.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
            try:
                sock.bind(("127.0.0.1", port))
                return port
            except OSError:
                continue
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as sock:
        sock.bind(("127.0.0.1", 0))
        return int(sock.getsockname()[1])


def _configure_qtwebengine_chromium_flags() -> None:
    """Enable Chromium features required by modern web apps (e.g. WhatsApp Web calls).

    WhatsApp Web's VoIP engine requires SharedArrayBuffer via Document-Isolation-Policy,
    which in Chromium depends on strict site isolation (--site-per-process) and the
    DocumentIsolationPolicy feature being enabled before QApplication initializes.
    """
    existing = (os.environ.get("QTWEBENGINE_CHROMIUM_FLAGS") or "").strip()
    tokens = existing.split() if existing else []

    if "--site-per-process" not in tokens:
        tokens.append("--site-per-process")

    required_features = ("DocumentIsolationPolicy",)
    feature_idx = None
    for idx, tok in enumerate(tokens):
        if tok.startswith("--enable-features="):
            feature_idx = idx
            break

    if feature_idx is None:
        tokens.append("--enable-features=" + ",".join(required_features))
    else:
        current = [f for f in tokens[feature_idx].split("=", 1)[1].split(",") if f]
        for feat in required_features:
            if feat not in current:
                current.append(feat)
        tokens[feature_idx] = "--enable-features=" + ",".join(current)

    os.environ["QTWEBENGINE_CHROMIUM_FLAGS"] = " ".join(tokens)
    _pin_privacy_proxy()


def _pin_privacy_proxy() -> None:
    """Point Chromium at the loopback forwarder before QApplication starts."""
    try:
        from browser_privacy import ensure_forwarder
        port = ensure_forwarder()
    except Exception:
        return
    if not port:
        return
    import shlex
    existing = (os.environ.get("QTWEBENGINE_CHROMIUM_FLAGS") or "").strip()
    try:
        tokens = shlex.split(existing) if existing else []
    except ValueError:
        tokens = existing.split() if existing else []
    # Always drop any stale proxy / resolver flags inherited from an older File Cleaner instance
    managed_prefixes = (
        "--proxy-server=",
        "--proxy-bypass-list=",
        "--host-resolver-rules=",
        "--force-webrtc-ip-handling-policy=",
        "--disable-quic",
    )
    tokens = [tok for tok in tokens if not tok.startswith(managed_prefixes)]
    tokens.append(f"--proxy-server=http://127.0.0.1:{port}")
    # Keep loopback (127.0.0.1 / localhost / ::1) off the privacy proxy so local 3D previews and dev servers connect directly.
    tokens.append("--proxy-bypass-list=localhost;127.0.0.1;[::1]")
    tokens.append("--disable-quic")
    tokens.append("--force-webrtc-ip-handling-policy=disable_non_proxied_udp")
    os.environ["QTWEBENGINE_CHROMIUM_FLAGS"] = " ".join(tokens)


def configure_qtwebengine_remote_debugging() -> int:
    """Enable loopback-only Chromium DevTools Protocol and modern Chromium flags before QApplication starts."""
    _configure_qtwebengine_chromium_flags()
    existing = (os.environ.get("QTWEBENGINE_REMOTE_DEBUGGING") or "").strip()
    if existing:
        if ":" in existing:
            host_part, port_part = existing.rsplit(":", 1)
            try:
                port = int(port_part)
                if 1 <= port <= 65535:
                    return port
            except ValueError:
                pass
        else:
            try:
                port = int(existing)
                if 1 <= port <= 65535:
                    os.environ["QTWEBENGINE_REMOTE_DEBUGGING"] = f"127.0.0.1:{port}"
                    return port
            except ValueError:
                pass

    port = _pick_free_loopback_port()
    os.environ["QTWEBENGINE_REMOTE_DEBUGGING"] = f"127.0.0.1:{port}"
    return port


# ======================================================================
# 2. Pure-Python Loopback CDP Client (RFC 6455 WebSocket + HTTP /json)
# ======================================================================

class CDPError(RuntimeError):
    """Error communicating with the local Chromium DevTools Protocol endpoint."""


class _BufferedSocket:
    def __init__(self, sock: socket.socket, initial: bytes = b""):
        self._sock = sock
        self._buf = bytearray(initial)

    def recv_exact(self, n: int) -> bytes:
        while len(self._buf) < n:
            chunk = self._sock.recv(max(4096, n - len(self._buf)))
            if not chunk:
                raise CDPError("CDP WebSocket closed unexpectedly.")
            self._buf.extend(chunk)
        out = bytes(self._buf[:n])
        del self._buf[:n]
        return out


def _ws_send_frame(sock: socket.socket, opcode: int, payload: bytes) -> None:
    mask = os.urandom(4)
    header = bytearray([0x80 | (opcode & 0x0F)])
    length = len(payload)
    if length < 126:
        header.append(0x80 | length)
    elif length < 65536:
        header.append(0x80 | 126)
        header.extend(struct.pack("!H", length))
    else:
        header.append(0x80 | 127)
        header.extend(struct.pack("!Q", length))
    header.extend(mask)
    masked = bytes(b ^ mask[i & 3] for i, b in enumerate(payload))
    sock.sendall(bytes(header) + masked)


def _ws_recv_text(reader: _BufferedSocket, sock: socket.socket) -> str:
    message = bytearray()
    while True:
        first, second = reader.recv_exact(2)
        fin = bool(first & 0x80)
        opcode = first & 0x0F
        masked = bool(second & 0x80)
        length = second & 0x7F
        if length == 126:
            length = struct.unpack("!H", reader.recv_exact(2))[0]
        elif length == 127:
            length = struct.unpack("!Q", reader.recv_exact(8))[0]
        mask_key = reader.recv_exact(4) if masked else None
        payload = reader.recv_exact(length)
        if mask_key:
            payload = bytes(b ^ mask_key[i & 3] for i, b in enumerate(payload))
        if opcode == 0x8:
            raise CDPError("CDP target closed the WebSocket connection.")
        if opcode == 0x9:
            _ws_send_frame(sock, 0xA, payload)
            continue
        if opcode == 0xA:
            continue
        message.extend(payload)
        if fin:
            return message.decode("utf-8", errors="replace")


def cdp_version(port: int, timeout: float = 1.5) -> dict | None:
    if not port:
        return None
    try:
        with urlopen(f"http://127.0.0.1:{int(port)}/json/version", timeout=timeout) as resp:
            data = json.loads(resp.read().decode("utf-8", errors="replace"))
            return data if isinstance(data, dict) else None
    except Exception:
        return None


def cdp_list_targets(port: int, timeout: float = 2.0) -> list[dict]:
    if not port:
        return []
    try:
        with urlopen(f"http://127.0.0.1:{int(port)}/json/list", timeout=timeout) as resp:
            data = json.loads(resp.read().decode("utf-8", errors="replace"))
            return [t for t in data if isinstance(t, dict)] if isinstance(data, list) else []
    except Exception:
        return []


def cdp_send_batch(
    ws_url: str,
    commands: list[dict[str, Any]],
    *,
    timeout: float = 10.0,
    collect_events: bool = False,
    wait_after_ms: int = 0,
) -> dict[str, Any]:
    """Execute one or more CDP commands sequentially over a single WebSocket session."""
    parsed = urlsplit(ws_url)
    host = parsed.hostname or "127.0.0.1"
    if host not in ("127.0.0.1", "localhost", "::1"):
        raise CDPError("Only local loopback CDP WebSocket URLs are permitted.")
    port = parsed.port
    if not port:
        raise CDPError("Missing port in CDP WebSocket URL.")
    path = parsed.path or "/"
    if parsed.query:
        path = f"{path}?{parsed.query}"

    ws_key = base64.b64encode(os.urandom(16)).decode("ascii")
    handshake = (
        f"GET {path} HTTP/1.1\r\n"
        f"Host: {host}:{port}\r\n"
        "Upgrade: websocket\r\n"
        "Connection: Upgrade\r\n"
        f"Sec-WebSocket-Key: {ws_key}\r\n"
        "Sec-WebSocket-Version: 13\r\n\r\n"
    ).encode("ascii")

    results: list[dict[str, Any]] = []
    events: list[dict[str, Any]] = []
    with socket.create_connection((host, port), timeout=timeout) as sock:
        sock.settimeout(timeout)
        sock.sendall(handshake)
        resp = b""
        while b"\r\n\r\n" not in resp:
            chunk = sock.recv(4096)
            if not chunk:
                raise CDPError("CDP WebSocket handshake failed.")
            resp += chunk
            if len(resp) > 65536:
                raise CDPError("Invalid HTTP upgrade response from CDP.")
        head, leftover = resp.split(b"\r\n\r\n", 1)
        status_line = head.split(b"\r\n", 1)[0].decode("ascii", errors="ignore")
        if "101" not in status_line:
            raise CDPError(f"CDP rejected WebSocket upgrade: {status_line}")

        reader = _BufferedSocket(sock, leftover)
        for idx, cmd in enumerate(commands, start=1):
            method = str(cmd.get("method") or "").strip()
            params = cmd.get("params") if isinstance(cmd.get("params"), dict) else {}
            if not method:
                results.append({"error": "Missing CDP method"})
                continue
            payload = json.dumps({"id": idx, "method": method, "params": params}).encode("utf-8")
            _ws_send_frame(sock, 0x1, payload)
            while True:
                raw_text = _ws_recv_text(reader, sock)
                msg = json.loads(raw_text)
                if msg.get("id") == idx:
                    if "error" in msg:
                        results.append({"method": method, "error": msg["error"]})
                    else:
                        results.append({"method": method, "result": msg.get("result", {})})
                    break
                elif collect_events and "method" in msg:
                    if len(events) < 200:
                        events.append(msg)

        if collect_events and wait_after_ms > 0:
            deadline = time.monotonic() + min(wait_after_ms, 5000) / 1000.0
            while time.monotonic() < deadline and len(events) < 200:
                remaining = deadline - time.monotonic()
                if remaining <= 0:
                    break
                sock.settimeout(min(0.25, remaining))
                try:
                    raw_text = _ws_recv_text(reader, sock)
                    msg = json.loads(raw_text)
                    if "method" in msg:
                        events.append(msg)
                except socket.timeout:
                    continue
                except CDPError:
                    break

        try:
            _ws_send_frame(sock, 0x8, b"")
        except OSError:
            pass

    out: dict[str, Any] = {"results": results}
    if collect_events:
        out["events"] = events
    return out


def cdp_send_command(ws_url: str, method: str, params: dict | None = None, *, timeout: float = 10.0) -> dict[str, Any]:
    out = cdp_send_batch(ws_url, [{"method": method, "params": params or {}}], timeout=timeout)
    entry = out["results"][0] if out.get("results") else {}
    if "error" in entry:
        err = entry["error"]
        raise CDPError(str(err.get("message") if isinstance(err, dict) else err))
    return entry.get("result") or {}


# ======================================================================
# 3. MCP <-> File Cleaner Live Bridge Client (used by file_cleaner_mcp.py)
# ======================================================================

def _pid_alive(pid: Any) -> bool:
    if not isinstance(pid, int) or pid <= 0:
        return False
    try:
        os.kill(pid, 0)
        return True
    except ProcessLookupError:
        return False
    except PermissionError:
        return True


def read_bridge_state() -> dict[str, Any] | None:
    data = read_json(BRIDGE_STATE_PATH)
    if not isinstance(data, dict):
        return None
    if not data.get("running"):
        return None
    if not _pid_alive(data.get("pid")):
        return None
    if not data.get("bridge_url") or not data.get("token"):
        return None
    return data


def bridge_call(method: str, params: dict[str, Any] | None = None, *, timeout: float = 15.0) -> dict[str, Any]:
    """Call a live File Cleaner bridge RPC method from the standalone MCP server."""
    state = read_bridge_state()
    if state is None:
        return {
            "ok": False,
            "error": (
                "File Cleaner live browser bridge is not running. "
                "Open File Cleaner.app (and restart it if it was already open before this update) "
                "so the embedded Chromium browser and DevTools bridge connect automatically."
            ),
        }

    url = str(state["bridge_url"]).rstrip("/") + "/rpc"
    parsed = urlsplit(url)
    if parsed.hostname not in ("127.0.0.1", "localhost", "::1"):
        return {"ok": False, "error": "Refusing to connect to non-loopback bridge URL."}

    body = json.dumps({"method": method, "params": params or {}}, ensure_ascii=False).encode("utf-8")
    req = Request(
        url,
        data=body,
        headers={
            "Content-Type": "application/json",
            "X-Bridge-Token": str(state["token"]),
        },
        method="POST",
    )
    try:
        with urlopen(req, timeout=timeout) as resp:
            raw = resp.read().decode("utf-8", errors="replace")
            data = json.loads(raw)
            return data if isinstance(data, dict) else {"ok": False, "error": "Invalid bridge response."}
    except URLError as exc:
        return {"ok": False, "error": f"Could not reach File Cleaner bridge: {exc}"}
    except Exception as exc:
        return {"ok": False, "error": f"Bridge call failed ({method}): {exc}"}


# ======================================================================
# 4. Always-On Per-Tab DevTools Telemetry (Console, Errors, Network)
# ======================================================================

TELEMETRY_INJECT_JS = r"""
(() => {
  if (window.__fcMcpTelemetryInstalled) return;
  try {
    Object.defineProperty(window, "__fcMcpTelemetryInstalled", {
      value: true,
      configurable: false,
      enumerable: false,
      writable: false
    });
  } catch (e) {
    window.__fcMcpTelemetryInstalled = true;
  }

  const MAX_NET = 250;
  const MAX_ERR = 150;
  const netQueue = [];
  const errQueue = [];

  const pushNet = (entry) => {
    netQueue.push(entry);
    if (netQueue.length > MAX_NET) netQueue.shift();
  };
  const pushErr = (entry) => {
    errQueue.push(entry);
    if (errQueue.length > MAX_ERR) errQueue.shift();
  };

  const clip = (val, maxLen) => {
    if (val === undefined || val === null) return "";
    const s = typeof val === "string" ? val : String(val);
    return s.length > maxLen ? s.slice(0, maxLen) + "…" : s;
  };

  window.addEventListener("error", (ev) => {
    try {
      const target = ev.target;
      if (target && target !== window && target.tagName) {
        pushErr({
          ts: Date.now() / 1000,
          kind: "resource_error",
          message: "Failed to load " + target.tagName.toLowerCase() + ": " + (target.src || target.href || ""),
          source: target.src || target.href || "",
          line: 0,
          col: 0,
          stack: ""
        });
        return;
      }
      pushErr({
        ts: Date.now() / 1000,
        kind: "error",
        message: clip(ev.message || (ev.error && ev.error.message) || "Uncaught error", 1200),
        source: clip(ev.filename || "", 400),
        line: ev.lineno || 0,
        col: ev.colno || 0,
        stack: clip(ev.error && ev.error.stack ? ev.error.stack : "", 2400)
      });
    } catch (_) {}
  }, true);

  window.addEventListener("unhandledrejection", (ev) => {
    try {
      const reason = ev.reason;
      const msg = reason && typeof reason === "object"
        ? (reason.message || String(reason))
        : String(reason);
      pushErr({
        ts: Date.now() / 1000,
        kind: "unhandledrejection",
        message: clip(msg, 1200),
        source: "",
        line: 0,
        col: 0,
        stack: clip(reason && reason.stack ? reason.stack : "", 2400)
      });
    } catch (_) {}
  });

  if (typeof window.fetch === "function") {
    const origFetch = window.fetch.bind(window);
    window.fetch = function(input, init) {
      const started = performance.now();
      const ts = Date.now() / 1000;
      let url = "";
      let method = "GET";
      try {
        if (typeof input === "string") {
          url = input;
        } else if (input && typeof input.url === "string") {
          url = input.url;
          if (input.method) method = String(input.method);
        } else {
          url = String(input || "");
        }
        if (init && init.method) method = String(init.method);
        method = method.toUpperCase();
      } catch (_) {}

      return origFetch(input, init).then((resp) => {
        const durationMs = Math.round((performance.now() - started) * 10) / 10;
        const headers = {};
        let contentType = "";
        try {
          resp.headers.forEach((v, k) => {
            if (Object.keys(headers).length < 24) headers[k] = clip(v, 240);
            if (k.toLowerCase() === "content-type") contentType = v.toLowerCase();
          });
        } catch (_) {}

        const entry = {
          ts,
          kind: "fetch",
          method,
          url: clip(resp.url || url, 1000),
          status: resp.status,
          status_text: resp.statusText || "",
          ok: Boolean(resp.ok),
          duration_ms: durationMs,
          content_type: clip(contentType, 120),
          response_headers: headers,
          response_preview: ""
        };
        pushNet(entry);

        if (contentType && (contentType.includes("json") || contentType.includes("text/") || contentType.includes("xml") || contentType.includes("javascript"))) {
          try {
            resp.clone().text().then((txt) => {
              entry.response_preview = clip(txt, 1500);
            }).catch(() => {});
          } catch (_) {}
        }
        return resp;
      }, (err) => {
        const durationMs = Math.round((performance.now() - started) * 10) / 10;
        pushNet({
          ts,
          kind: "fetch",
          method,
          url: clip(url, 1000),
          status: 0,
          status_text: "",
          ok: false,
          duration_ms: durationMs,
          error: clip(err && err.message ? err.message : String(err), 500)
        });
        throw err;
      });
    };
  }

  if (typeof window.XMLHttpRequest === "function") {
    const origOpen = XMLHttpRequest.prototype.open;
    const origSend = XMLHttpRequest.prototype.send;
    XMLHttpRequest.prototype.open = function(method, url) {
      this.__fcNet = {
        method: String(method || "GET").toUpperCase(),
        url: clip(String(url || ""), 1000)
      };
      return origOpen.apply(this, arguments);
    };
    XMLHttpRequest.prototype.send = function() {
      const meta = this.__fcNet || { method: "GET", url: "" };
      const started = performance.now();
      const ts = Date.now() / 1000;
      const done = (kindErr) => {
        try {
          const durationMs = Math.round((performance.now() - started) * 10) / 10;
          let preview = "";
          if (!kindErr && (!this.responseType || this.responseType === "text" || this.responseType === "json")) {
            try {
              preview = clip(typeof this.responseText === "string" ? this.responseText : JSON.stringify(this.response), 1500);
            } catch (_) {}
          }
          pushNet({
            ts,
            kind: "xhr",
            method: meta.method,
            url: clip(this.responseURL || meta.url, 1000),
            status: this.status || 0,
            status_text: this.statusText || "",
            ok: this.status >= 200 && this.status < 400 && !kindErr,
            duration_ms: durationMs,
            response_preview: preview,
            error: kindErr || ""
          });
        } catch (_) {}
      };
      this.addEventListener("load", () => done(""), { once: true });
      this.addEventListener("error", () => done("network_error"), { once: true });
      this.addEventListener("timeout", () => done("timeout"), { once: true });
      this.addEventListener("abort", () => done("aborted"), { once: true });
      return origSend.apply(this, arguments);
    };
  }

  const drainFn = () => {
    const net = netQueue.splice(0, netQueue.length);
    const errs = errQueue.splice(0, errQueue.length);
    let resources = [];
    try {
      if (performance && typeof performance.getEntriesByType === "function") {
        resources = performance.getEntriesByType("resource").slice(-150).map((r) => ({
          name: clip(r.name, 800),
          initiator_type: r.initiatorType || "",
          duration_ms: Math.round((r.duration || 0) * 10) / 10,
          transfer_size: r.transferSize || 0,
          encoded_body_size: r.encodedBodySize || 0,
          response_status: r.responseStatus || 0
        }));
      }
    } catch (_) {}
    return JSON.stringify({ network: net, errors: errs, resources });
  };

  try {
    Object.defineProperty(window, "__fcMcpDrain", {
      value: drainFn,
      configurable: false,
      enumerable: false,
      writable: false
    });
  } catch (e) {
    window.__fcMcpDrain = drainFn;
  }
})();
"""


class TabTelemetry:
    """In-memory DevTools telemetry buffer attached to every _BrowserTab."""

    def __init__(self, tab_id: str):
        self.tab_id = tab_id
        self.console: deque[dict[str, Any]] = deque(maxlen=500)
        self.errors: deque[dict[str, Any]] = deque(maxlen=250)
        self.network: deque[dict[str, Any]] = deque(maxlen=400)
        self.resources: list[dict[str, Any]] = []
        self.events: deque[dict[str, Any]] = deque(maxlen=200)

    def record_console(self, level: str, message: str, line: int = 0, source_id: str = "") -> None:
        entry = {
            "ts": round(time.time(), 3),
            "level": level,
            "message": str(message or "")[:2400],
            "line": int(line or 0),
            "source": str(source_id or "")[:400],
        }
        self.console.append(entry)
        if level == "error":
            self.errors.append({
                "ts": entry["ts"],
                "kind": "console_error",
                "message": entry["message"],
                "source": entry["source"],
                "line": entry["line"],
                "col": 0,
                "stack": "",
            })

    def record_event(self, kind: str, detail: Any = None) -> None:
        self.events.append({
            "ts": round(time.time(), 3),
            "kind": kind,
            "detail": detail,
        })

    def ingest_js_drain(self, raw_json: Any) -> None:
        if not raw_json or not isinstance(raw_json, str):
            return
        try:
            data = json.loads(raw_json)
        except (TypeError, ValueError):
            return
        if not isinstance(data, dict):
            return
        for item in data.get("network") or []:
            if isinstance(item, dict):
                self.network.append(item)
        for err in data.get("errors") or []:
            if isinstance(err, dict):
                self.errors.append(err)
                self.console.append({
                    "ts": err.get("ts") or round(time.time(), 3),
                    "level": "error",
                    "message": str(err.get("message") or ""),
                    "line": int(err.get("line") or 0),
                    "source": str(err.get("source") or ""),
                    "stack": str(err.get("stack") or ""),
                })
        res = data.get("resources")
        if isinstance(res, list):
            self.resources = res

    def clear(self, category: str = "all") -> None:
        if category in ("all", "console"):
            self.console.clear()
        if category in ("all", "errors"):
            self.errors.clear()
        if category in ("all", "network"):
            self.network.clear()
            self.resources = []
        if category in ("all", "events"):
            self.events.clear()

    def error_count(self) -> int:
        return len(self.errors)


# ======================================================================
# 5. Separate AI Virtual Cursor Overlay & Instant Takeback Manager (Qt)
# ======================================================================

if HAS_QT:
    class AICursorOverlay(QWidget):
        """Transparent overlay painting a separate animated AI cursor & viewport glow.

        WA_TransparentForMouseEvents is always True so the user's real OS mouse
        and clicks pass straight through to the webpage (and trigger instant takeover).
        """

        def __init__(self, view: QWidget):
            super().__init__(view)
            self.view = view
            self.setAttribute(Qt.WidgetAttribute.WA_TransparentForMouseEvents, True)
            self.setAttribute(Qt.WidgetAttribute.WA_NoSystemBackground, True)
            self.setAttribute(Qt.WidgetAttribute.WA_TranslucentBackground, True)
            self.setGeometry(view.rect())
            view.installEventFilter(self)

            self._active = False
            self._cursor_visible = False
            self._cur_pos = QPointF(60.0, 60.0)
            self._start_pos = QPointF(60.0, 60.0)
            self._target_pos = QPointF(60.0, 60.0)
            self._move_t0 = 0.0
            self._move_dur = 0.0
            self._on_arrived: Callable[[], None] | None = None

            self._status_text = "AI"
            self._ripple_pos: QPointF | None = None
            self._ripple_t0 = 0.0
            self._ripple_dur = 0.42

            self._highlight_rect: QRectF | None = None
            self._highlight_t0 = 0.0
            self._highlight_dur = 1.0

            self._anim_timer = QTimer(self)
            self._anim_timer.setInterval(16)
            self._anim_timer.timeout.connect(self._tick)
            self.hide()

        def eventFilter(self, obj, event):
            if obj is self.view and event.type() == QEvent.Type.Resize:
                self.setGeometry(self.view.rect())
            return super().eventFilter(obj, event)

        def set_ai_active(self, active: bool, *, label: str | None = None) -> None:
            self._active = bool(active)
            if label is not None:
                self._status_text = label
            if self._active:
                self.setGeometry(self.view.rect())
                self.show()
                self.raise_()
                self.update()
            else:
                self._cursor_visible = False
                self._on_arrived = None
                self._highlight_rect = None
                self._ripple_pos = None
                self._anim_timer.stop()
                self.hide()

        def set_status_label(self, label: str) -> None:
            self._status_text = (label or "AI")[:36]
            if self._active:
                self.update()

        def highlight_rect(self, rect: tuple[float, float, float, float] | None) -> None:
            if rect is None:
                self._highlight_rect = None
            else:
                x, y, w, h = rect
                self._highlight_rect = QRectF(x, y, max(2.0, w), max(2.0, h))
                self._highlight_t0 = time.monotonic()
                if not self._anim_timer.isActive():
                    self._anim_timer.start()
            if self._active:
                self.update()

        def trigger_click_ripple(self, x: float | None = None, y: float | None = None) -> None:
            if x is not None and y is not None:
                self._ripple_pos = QPointF(x, y)
            else:
                self._ripple_pos = QPointF(self._cur_pos)
            self._ripple_t0 = time.monotonic()
            if not self._anim_timer.isActive():
                self._anim_timer.start()
            self.update()

        def move_to(
            self,
            x: float,
            y: float,
            *,
            label: str | None = None,
            animate: bool = True,
            on_arrived: Callable[[], None] | None = None,
        ) -> None:
            self._active = True
            self._cursor_visible = True
            if label is not None:
                self._status_text = label[:36]
            self.setGeometry(self.view.rect())
            self.show()
            self.raise_()

            w = max(1, self.width())
            h = max(1, self.height())
            tx = max(2.0, min(float(x), float(w - 2)))
            ty = max(2.0, min(float(y), float(h - 2)))

            dist = math.hypot(tx - self._cur_pos.x(), ty - self._cur_pos.y())
            if not animate or dist < 3.0:
                self._cur_pos = QPointF(tx, ty)
                self._target_pos = QPointF(tx, ty)
                self._move_dur = 0.0
                self._on_arrived = None
                self.update()
                if callable(on_arrived):
                    QTimer.singleShot(0, on_arrived)
                return

            self._start_pos = QPointF(self._cur_pos)
            self._target_pos = QPointF(tx, ty)
            self._move_t0 = time.monotonic()
            self._move_dur = max(0.10, min(0.28, 0.09 + dist / 2600.0))
            self._on_arrived = on_arrived
            if not self._anim_timer.isActive():
                self._anim_timer.start()
            self.update()

        def cancel_animation(self) -> None:
            self._on_arrived = None
            self._move_dur = 0.0

        def cursor_pos(self) -> tuple[float, float]:
            return (round(self._cur_pos.x(), 1), round(self._cur_pos.y(), 1))

        def _tick(self) -> None:
            now = time.monotonic()
            keep_running = False

            if self._move_dur > 0.0:
                t = min(1.0, (now - self._move_t0) / self._move_dur)
                # Cubic ease-out
                ease = 1.0 - (1.0 - t) ** 3
                nx = self._start_pos.x() + (self._target_pos.x() - self._start_pos.x()) * ease
                ny = self._start_pos.y() + (self._target_pos.y() - self._start_pos.y()) * ease
                self._cur_pos = QPointF(nx, ny)
                if t >= 1.0:
                    self._move_dur = 0.0
                    cb, self._on_arrived = self._on_arrived, None
                    if callable(cb):
                        cb()
                else:
                    keep_running = True

            if self._ripple_pos is not None:
                if (now - self._ripple_t0) >= self._ripple_dur:
                    self._ripple_pos = None
                else:
                    keep_running = True

            if self._highlight_rect is not None:
                if (now - self._highlight_t0) >= self._highlight_dur:
                    self._highlight_rect = None
                else:
                    keep_running = True

            if not keep_running:
                self._anim_timer.stop()
            self.update()

        def paintEvent(self, _event) -> None:
            if not self._active:
                return
            now = time.monotonic()
            painter = QPainter(self)
            painter.setRenderHint(QPainter.RenderHint.Antialiasing, True)

            # 1. Subtle glowing AI-active viewport border
            outer = QRectF(self.rect()).adjusted(1.0, 1.0, -1.0, -1.0)
            border_grad = QLinearGradient(outer.topLeft(), outer.bottomRight())
            border_grad.setColorAt(0.0, QColor(99, 102, 241, 210))
            border_grad.setColorAt(1.0, QColor(6, 182, 212, 210))
            painter.setPen(QPen(border_grad, 2.5))
            painter.setBrush(Qt.BrushStyle.NoBrush)
            painter.drawRect(outer)

            # 2. Target element highlight box
            if self._highlight_rect is not None:
                frac = max(0.0, 1.0 - (now - self._highlight_t0) / self._highlight_dur)
                if frac > 0.0:
                    fill_alpha = int(42 * frac)
                    pen_alpha = int(220 * frac)
                    painter.setBrush(QColor(6, 182, 212, fill_alpha))
                    painter.setPen(QPen(QColor(99, 102, 241, pen_alpha), 2.0))
                    painter.drawRoundedRect(self._highlight_rect, 4.0, 4.0)

            # 3. Click ripple ring
            if self._ripple_pos is not None:
                prog = min(1.0, (now - self._ripple_t0) / self._ripple_dur)
                radius = 5.0 + 24.0 * prog
                alpha = int(215 * (1.0 - prog))
                painter.setBrush(QColor(99, 102, 241, int(alpha * 0.22)))
                painter.setPen(QPen(QColor(6, 182, 212, alpha), 2.2))
                painter.drawEllipse(self._ripple_pos, radius, radius)

            # 4. Separate AI virtual cursor pointer + floating badge
            if self._cursor_visible:
                cx, cy = self._cur_pos.x(), self._cur_pos.y()
                arrow = QPolygonF([
                    QPointF(cx, cy),
                    QPointF(cx, cy + 20.0),
                    QPointF(cx + 5.2, cy + 15.2),
                    QPointF(cx + 9.2, cy + 22.5),
                    QPointF(cx + 12.2, cy + 21.0),
                    QPointF(cx + 8.4, cy + 13.8),
                    QPointF(cx + 14.8, cy + 13.6),
                ])

                # Soft drop shadow
                shadow = arrow.translated(1.2, 2.0)
                painter.setPen(Qt.PenStyle.NoPen)
                painter.setBrush(QColor(0, 0, 0, 85))
                painter.drawPolygon(shadow)

                # Gradient cursor body with crisp white outline
                grad = QLinearGradient(cx, cy, cx + 16.0, cy + 22.0)
                grad.setColorAt(0.0, QColor("#6366F1"))
                grad.setColorAt(1.0, QColor("#06B6D4"))
                painter.setBrush(grad)
                painter.setPen(QPen(QColor("#FFFFFF"), 1.6, Qt.PenStyle.SolidLine, Qt.PenCapStyle.RoundCap, Qt.PenJoinStyle.RoundJoin))
                painter.drawPolygon(arrow)

                # Floating pill label
                label = self._status_text or "AI"
                font = QFont("SF Pro Text", 10)
                font.setWeight(QFont.Weight.DemiBold)
                painter.setFont(font)
                fm = QFontMetricsF(font)
                tw = fm.horizontalAdvance(label)
                th = fm.height()
                pill_w = tw + 14.0
                pill_h = max(18.0, th + 5.0)
                px = cx + 15.0
                py = cy + 16.0
                if px + pill_w > self.width() - 6:
                    px = max(6.0, cx - pill_w - 6.0)
                if py + pill_h > self.height() - 6:
                    py = max(6.0, cy - pill_h - 6.0)
                pill_rect = QRectF(px, py, pill_w, pill_h)
                path = QPainterPath()
                path.addRoundedRect(pill_rect, pill_h / 2.0, pill_h / 2.0)
                painter.setBrush(QColor(22, 24, 34, 232))
                painter.setPen(QPen(QColor(99, 102, 241, 220), 1.1))
                painter.drawPath(path)
                painter.setPen(QColor("#F8FAFC"))
                painter.drawText(pill_rect, Qt.AlignmentFlag.AlignCenter, label)

        def cleanup(self) -> None:
            self._anim_timer.stop()
            self._on_arrived = None
            try:
                self.view.removeEventFilter(self)
            except Exception:
                pass
            self.hide()
            self.deleteLater()


    class BrowserControlManager(QObject):
        """Coordinates AI browser control, separate cursor state, and instant user takeover."""

        stateChanged = Signal(str, str)  # (state, status_message)

        def __init__(self, browser):
            super().__init__(browser)
            self.browser = browser
            self.state = "idle"  # "idle" | "ai" | "user_reclaimed"
            self.control_epoch = 0
            self.last_action = ""
            self.last_reason = ""
            self.cursor_tab_id: str | None = None
            self.cursor_pos: list[float] = [60.0, 60.0]
            self._dispatching_internal = False
            self._watcher_installed = False

        def _install_watcher(self) -> None:
            app = QApplication.instance()
            if app is not None and not self._watcher_installed:
                app.installEventFilter(self)
                self._watcher_installed = True

        def _remove_watcher(self) -> None:
            app = QApplication.instance()
            if app is not None and self._watcher_installed:
                try:
                    app.removeEventFilter(self)
                except Exception:
                    pass
                self._watcher_installed = False

        def _widget_in_browser_viewport(self, obj) -> bool:
            if not isinstance(obj, QWidget):
                return False
            container = getattr(self.browser, "content_container", None)
            if container is None:
                return False
            return obj is container or container.isAncestorOf(obj)

        def eventFilter(self, obj, event):
            if self.state == "ai" and not self._dispatching_internal:
                etype = event.type()
                if etype in (
                    QEvent.Type.MouseButtonPress,
                    QEvent.Type.Wheel,
                    QEvent.Type.KeyPress,
                ):
                    if etype == QEvent.Type.KeyPress and event.key() == Qt.Key.Key_Escape:
                        if obj is self.browser or (isinstance(obj, QWidget) and self.browser.isAncestorOf(obj)):
                            self.reclaim_control("escape_key")
                            return False
                    if self._widget_in_browser_viewport(obj):
                        # Real human interaction inside the browser viewport immediately reclaims control.
                        if event.spontaneous() or etype in (QEvent.Type.MouseButtonPress, QEvent.Type.Wheel, QEvent.Type.KeyPress):
                            self.reclaim_control("user_input")
            return super().eventFilter(obj, event)

        def status_dict(self) -> dict[str, Any]:
            return {
                "state": self.state,
                "ai_active": self.state == "ai",
                "control_reclaimed_by_user": self.state == "user_reclaimed",
                "control_epoch": self.control_epoch,
                "last_action": self.last_action,
                "last_reason": self.last_reason,
                "cursor_tab_id": self.cursor_tab_id,
                "cursor_pos": list(self.cursor_pos),
            }

        def _sync_overlays(self) -> None:
            active_tab = self.browser.current_tab()
            for tab in getattr(self.browser, "_tabs", []):
                overlay = getattr(tab, "cursor_overlay", None)
                if overlay is None:
                    continue
                if self.state == "ai" and tab is active_tab:
                    overlay.set_ai_active(True, label=self.last_action or "AI")
                else:
                    overlay.set_ai_active(False)

        def take_control(self, reason: str = "", *, resume_after_user_takeover: bool = False) -> dict[str, Any]:
            if self.state == "user_reclaimed" and not resume_after_user_takeover:
                return {
                    "ok": False,
                    **self.status_dict(),
                    "message": (
                        "The user took back control of the browser. "
                        "Do not override user control automatically — wait for the user to click "
                        "'Hand Back to AI' in the browser bar or explicitly ask you to resume."
                    ),
                }
            self.control_epoch += 1
            self.state = "ai"
            self.last_reason = reason or "AI browser control active"
            self.last_action = reason or "AI Ready"
            self._install_watcher()
            self._sync_overlays()
            self.stateChanged.emit(self.state, self.last_action)
            return {"ok": True, **self.status_dict()}

        def ensure_ai_control(self, action_label: str) -> dict[str, Any] | None:
            """Return an error dict if user reclaimed control; otherwise ensure AI mode is active."""
            if self.state == "user_reclaimed":
                return {
                    "ok": False,
                    **self.status_dict(),
                    "message": (
                        "The user took back control of the browser. AI control actions are paused "
                        "until the user clicks 'Hand Back to AI' or asks you to resume."
                    ),
                }
            if self.state != "ai":
                self.control_epoch += 1
                self.state = "ai"
                self._install_watcher()
            self.last_action = action_label
            self._sync_overlays()
            self.stateChanged.emit(self.state, action_label)
            return None

        def set_action_label(self, label: str) -> None:
            self.last_action = label
            if self.state == "ai":
                tab = self.browser.current_tab()
                if tab is not None and getattr(tab, "cursor_overlay", None) is not None:
                    tab.cursor_overlay.set_status_label(label)
                self.stateChanged.emit(self.state, label)

        def reclaim_control(self, reason: str = "user_button") -> dict[str, Any]:
            self.control_epoch += 1
            self.state = "user_reclaimed"
            self.last_reason = reason
            self.last_action = "User reclaimed control"
            self._remove_watcher()
            for tab in getattr(self.browser, "_tabs", []):
                overlay = getattr(tab, "cursor_overlay", None)
                if overlay is not None:
                    overlay.cancel_animation()
                    overlay.set_ai_active(False)
            self.stateChanged.emit(self.state, "You took back control — AI actions are paused.")
            return {"ok": True, **self.status_dict()}

        def hand_back_to_ai(self) -> dict[str, Any]:
            return self.take_control("AI ready (handed back by user)", resume_after_user_takeover=True)

        def release_control(self, reason: str = "released") -> dict[str, Any]:
            self.control_epoch += 1
            self.state = "idle"
            self.last_reason = reason
            self.last_action = ""
            self._remove_watcher()
            for tab in getattr(self.browser, "_tabs", []):
                overlay = getattr(tab, "cursor_overlay", None)
                if overlay is not None:
                    overlay.cancel_animation()
                    overlay.set_ai_active(False)
            self.stateChanged.emit(self.state, "")
            return {"ok": True, **self.status_dict()}

        def cleanup(self) -> None:
            self._remove_watcher()


# ======================================================================
# 6. Live In-App HTTP JSON-RPC Bridge Server (runs inside File Cleaner)
# ======================================================================

if HAS_QT:
    class _MainThreadInvoker(QObject):
        """Marshals bridge HTTP requests onto the Qt GUI thread safely without blocking."""

        dispatchRequested = Signal(object)

        def __init__(self, handler: Callable[[dict[str, Any]], None]):
            super().__init__()
            self._handler = handler
            self.dispatchRequested.connect(self._on_dispatch, Qt.ConnectionType.QueuedConnection)

        def _on_dispatch(self, task: dict[str, Any]) -> None:
            self._handler(task)


    class _BridgeHTTPServer(ThreadingHTTPServer):
        allow_reuse_address = True
        daemon_threads = True


    class BrowserMCPBridgeServer:
        """Authenticated loopback HTTP JSON-RPC server bridging MCP -> File Cleaner & Chromium."""

        def __init__(self, main_window, *, cdp_port: int = 0):
            self.app_window = main_window
            self.cdp_port = int(cdp_port or 0)
            self.token = secrets.token_hex(24)
            self._server: _BridgeHTTPServer | None = None
            self._thread: threading.Thread | None = None
            self._port = 0
            self._invoker = _MainThreadInvoker(self._execute_on_main_thread)
            self._stopped = False

        @property
        def bridge_url(self) -> str:
            return f"http://127.0.0.1:{self._port}" if self._port else ""

        def start(self) -> None:
            bridge = self

            class Handler(BaseHTTPRequestHandler):
                def log_message(self, _format, *_args):
                    pass

                def _send_json(self, status: int, payload: dict[str, Any]) -> None:
                    raw = json.dumps(payload, ensure_ascii=False).encode("utf-8")
                    self.send_response(status)
                    self.send_header("Content-Type", "application/json; charset=utf-8")
                    self.send_header("Content-Length", str(len(raw)))
                    self.end_headers()
                    self.wfile.write(raw)

                def do_POST(self):
                    if self.path != "/rpc":
                        self._send_json(404, {"ok": False, "error": "Not found"})
                        return
                    supplied = self.headers.get("X-Bridge-Token") or ""
                    if not hmac.compare_digest(supplied, bridge.token):
                        self._send_json(403, {"ok": False, "error": "Unauthorized"})
                        return
                    try:
                        length = int(self.headers.get("Content-Length") or "0")
                    except ValueError:
                        self._send_json(400, {"ok": False, "error": "Invalid Content-Length"})
                        return
                    if length <= 0 or length > 8 * 1024 * 1024:
                        self._send_json(400, {"ok": False, "error": "Invalid payload size"})
                        return
                    try:
                        req = json.loads(self.rfile.read(length).decode("utf-8", errors="replace"))
                    except (ValueError, UnicodeDecodeError):
                        self._send_json(400, {"ok": False, "error": "Invalid JSON body"})
                        return
                    if not isinstance(req, dict):
                        self._send_json(400, {"ok": False, "error": "JSON object expected"})
                        return

                    method = str(req.get("method") or "")
                    params = req.get("params") if isinstance(req.get("params"), dict) else {}

                    # Pure-network CDP commands that don't require touching Qt objects can run directly
                    # if target_id / ws_url is provided; everything else marshals cleanly to Qt main thread.
                    done = threading.Event()
                    box: dict[str, Any] = {}
                    task = {
                        "method": method,
                        "params": params,
                        "done": done,
                        "box": box,
                    }
                    bridge._invoker.dispatchRequested.emit(task)
                    wait_sec = max(2.0, min(float(params.get("timeout", 15.0)) + 3.0, 45.0))
                    if not done.wait(wait_sec):
                        self._send_json(504, {"ok": False, "error": f"Timed out waiting for '{method}'."})
                        return
                    result = box.get("result", {"ok": False, "error": "Empty bridge result."})
                    self._send_json(200, result)

            try:
                self._server = _BridgeHTTPServer(("127.0.0.1", 0), Handler)
                self._port = int(self._server.server_address[1])
                self._thread = threading.Thread(target=self._server.serve_forever, name="MCPBrowserBridge", daemon=True)
                self._thread.start()
                self._write_state(running=True)
            except OSError:
                self._server = None
                self._port = 0

        def stop(self) -> None:
            if self._stopped:
                return
            self._stopped = True
            if self._server is not None:
                try:
                    self._server.shutdown()
                    self._server.server_close()
                except Exception:
                    pass
                self._server = None
            self._write_state(running=False)

        def _write_state(self, *, running: bool) -> None:
            payload = {
                "running": running,
                "pid": os.getpid(),
                "bridge_url": self.bridge_url if running else "",
                "token": self.token if running else "",
                "cdp_port": self.cdp_port,
                "cdp_url": f"http://127.0.0.1:{self.cdp_port}" if self.cdp_port else "",
                "updated_at": round(time.time(), 3),
            }
            try:
                write_json(BRIDGE_STATE_PATH, payload)
                try:
                    os.chmod(BRIDGE_STATE_PATH, 0o600)
                except OSError:
                    pass
            except OSError:
                pass

        # --------------------------------------------------------------
        # Qt Main-Thread Dispatch & Async Completion Helpers
        # --------------------------------------------------------------

        def _finish(self, task: dict[str, Any], result: dict[str, Any]) -> None:
            if not task["done"].is_set():
                task["box"]["result"] = result
                task["done"].set()

        def _get_browser(self, *, auto_open: bool = False):
            bp = getattr(self.app_window, "browser_panel", None)
            if bp is not None and hasattr(bp, "open_browser"):
                browser = getattr(bp, "web_browser", None)
                if browser is not None:
                    if auto_open and not bp.isVisible():
                        self.app_window.open_web_browser_panel(focus_url=False)
                        browser = getattr(bp, "web_browser", None)
                    return browser
                if auto_open:
                    self.app_window.open_web_browser_panel(focus_url=False)
                    return getattr(bp, "web_browser", None)
                return None

            panel = getattr(self.app_window, "preview_panel", None)
            if panel is None:
                return None
            browser = getattr(panel, "web_browser", None)
            if browser is not None:
                if auto_open and not panel.is_browser_active():
                    self.app_window.toggle_web_browser(url=None)
                    browser = getattr(panel, "web_browser", None)
                return browser
            if auto_open:
                self.app_window.toggle_web_browser(url=None)
                return getattr(panel, "web_browser", None)
            return None

        def _resolve_tab(self, browser, tab_id: str | None = None, tab_index: int | None = None):
            if browser is None:
                return None
            tabs = getattr(browser, "_tabs", [])
            if not tabs:
                return None
            if tab_id:
                for tab in tabs:
                    if getattr(tab, "tab_id", None) == tab_id:
                        return tab
                return None
            if isinstance(tab_index, int):
                if 0 <= tab_index < len(tabs):
                    return tabs[tab_index]
                return None
            return browser.current_tab()

        def _serialize_tab(self, browser, tab, index: int) -> dict[str, Any]:
            view = tab.view
            url_str = ""
            title = "New Tab"
            zoom = 1.0
            muted = False
            audible = False
            scroll = [0, 0]
            viewport = [0, 0]
            can_back = False
            can_fwd = False
            if view is not None:
                url_str = "" if tab.is_newtab else view.url().toString()
                title = "New Tab" if tab.is_newtab else (view.title().strip() or view.url().host() or url_str or "Tab")
                zoom = round(float(view.zoomFactor()), 2)
                viewport = [int(view.width()), int(view.height())]
                hist = view.history()
                can_back = bool(hist.canGoBack())
                can_fwd = bool(hist.canGoForward())
                page = view.page()
                if page is not None:
                    if hasattr(page, "isAudioMuted"):
                        muted = bool(page.isAudioMuted())
                    if hasattr(page, "recentlyAudible"):
                        audible = bool(page.recentlyAudible())
                    pt = page.scrollPosition()
                    scroll = [round(pt.x()), round(pt.y())]
            telemetry = getattr(tab, "telemetry", None)
            return {
                "tab_id": getattr(tab, "tab_id", f"tab-{index + 1}"),
                "index": index,
                "title": title,
                "url": url_str,
                "is_active": tab is browser.current_tab(),
                "is_newtab": bool(tab.is_newtab),
                "is_file_preview": bool(tab.is_file_preview),
                "is_loading": bool(tab.is_loading),
                "load_progress": int(tab.load_progress),
                "devtools_visible": bool(tab.devtools_visible),
                "zoom": zoom,
                "muted": muted,
                "audible": audible,
                "can_go_back": can_back,
                "can_go_forward": can_fwd,
                "scroll": scroll,
                "viewport": viewport,
                "console_count": len(telemetry.console) if telemetry else 0,
                "error_count": telemetry.error_count() if telemetry else 0,
                "network_count": len(telemetry.network) if telemetry else 0,
            }

        def _match_cdp_target(self, tab, targets: list[dict] | None = None) -> dict[str, Any] | None:
            if not self.cdp_port or tab is None or tab.view is None:
                return None
            if targets is None:
                targets = cdp_list_targets(self.cdp_port)
            page_targets = [t for t in targets if t.get("type") == "page" and t.get("webSocketDebuggerUrl")]
            if not page_targets:
                return None

            # 1. Cached target id still alive?
            cached_id = getattr(tab, "_cdp_target_id", None)
            if cached_id:
                for t in page_targets:
                    if t.get("id") == cached_id:
                        return t

            tab_url = tab.view.url().toString()
            tab_id = getattr(tab, "tab_id", "")

            # 2. Unique URL match
            url_matches = [t for t in page_targets if t.get("url") == tab_url]
            if len(url_matches) == 1:
                tab._cdp_target_id = url_matches[0].get("id")
                return url_matches[0]

            # 3. Disambiguate via window.__FC_TAB_ID__ injected into every tab
            candidates = url_matches if url_matches else page_targets
            if tab_id:
                for t in candidates:
                    try:
                        res = cdp_send_command(
                            t["webSocketDebuggerUrl"],
                            "Runtime.evaluate",
                            {"expression": "window.__FC_TAB_ID__ || ''", "returnByValue": True},
                            timeout=2.0,
                        )
                        val = (res.get("result") or {}).get("value")
                        if val == tab_id:
                            tab._cdp_target_id = t.get("id")
                            return t
                    except Exception:
                        continue

            if url_matches:
                tab._cdp_target_id = url_matches[0].get("id")
                return url_matches[0]
            return page_targets[0] if len(page_targets) == 1 else None

        def _execute_on_main_thread(self, task: dict[str, Any]) -> None:
            method = task["method"]
            params = task["params"]
            try:
                if method == "ping":
                    self._finish(task, {
                        "ok": True,
                        "pid": os.getpid(),
                        "cdp_port": self.cdp_port,
                        "cdp_alive": cdp_version(self.cdp_port) is not None,
                    })
                    return

                if method == "browser_get_state":
                    self._handle_get_state(task)
                    return

                if method == "browser_open_tab":
                    self._handle_open_tab(task, params)
                    return

                if method == "browser_switch_tab":
                    self._handle_switch_tab(task, params)
                    return

                if method == "browser_close_tab":
                    self._handle_close_tab(task, params)
                    return

                if method == "browser_navigate":
                    self._handle_navigate(task, params)
                    return

                if method == "browser_toggle_devtools":
                    self._handle_toggle_devtools(task, params)
                    return

                if method == "browser_get_console":
                    self._handle_get_console(task, params)
                    return

                if method == "browser_get_network":
                    self._handle_get_network(task, params)
                    return

                if method == "browser_inspect_dom":
                    self._handle_inspect_dom(task, params)
                    return

                if method == "browser_inspect_storage":
                    self._handle_inspect_storage(task, params)
                    return

                if method == "browser_eval_js":
                    self._handle_eval_js(task, params)
                    return

                if method == "browser_screenshot":
                    self._handle_screenshot(task, params)
                    return

                if method == "browser_cdp_targets":
                    self._handle_cdp_targets(task)
                    return

                if method == "browser_cdp_send":
                    self._handle_cdp_send(task, params)
                    return

                if method == "browser_ai_control":
                    self._handle_ai_control(task, params)
                    return

                if method == "browser_ai_interact":
                    self._handle_ai_interact(task, params)
                    return

                self._finish(task, {"ok": False, "error": f"Unknown bridge method: {method}"})
            except Exception as exc:
                self._finish(task, {"ok": False, "error": f"{type(exc).__name__}: {exc}"})

        # --------------------------------------------------------------
        # Individual Bridge Handlers
        # --------------------------------------------------------------

        def _handle_get_state(self, task: dict[str, Any]) -> None:
            bp = getattr(self.app_window, "browser_panel", None)
            panel = getattr(self.app_window, "preview_panel", None)
            if bp is not None and hasattr(bp, "web_browser"):
                browser = getattr(bp, "web_browser", None)
                visible = bool(bp.isVisible() and browser is not None)
            else:
                browser = getattr(panel, "web_browser", None) if panel is not None else None
                visible = bool(panel is not None and hasattr(panel, "is_browser_active") and panel.is_browser_active())
            tabs = []
            active_tab_id = None
            ai_control = {
                "state": "idle",
                "ai_active": False,
                "control_reclaimed_by_user": False,
                "control_epoch": 0,
            }
            if browser is not None:
                for idx, tab in enumerate(browser._tabs):
                    info = self._serialize_tab(browser, tab, idx)
                    if info["is_active"]:
                        active_tab_id = info["tab_id"]
                    tabs.append(info)
                ctrl = getattr(browser, "ai_control", None)
                if ctrl is not None:
                    ai_control = ctrl.status_dict()
            self._finish(task, {
                "ok": True,
                "browser_initialized": browser is not None,
                "browser_visible": visible,
                "active_tab_id": active_tab_id,
                "tab_count": len(tabs),
                "tabs": tabs,
                "cdp_port": self.cdp_port,
                "cdp_url": f"http://127.0.0.1:{self.cdp_port}" if self.cdp_port else "",
                "ai_control": ai_control,
            })

        def _handle_open_tab(self, task: dict[str, Any], params: dict[str, Any]) -> None:
            browser = self._get_browser(auto_open=True)
            if browser is None:
                self._finish(task, {"ok": False, "error": "Embedded Chromium browser is unavailable."})
                return
            ctrl = getattr(browser, "ai_control", None)
            if ctrl is not None:
                blocked = ctrl.ensure_ai_control("Opening tab")
                if blocked is not None:
                    self._finish(task, blocked)
                    return
            url = params.get("url")
            switch = bool(params.get("switch", True))
            tab = browser.new_tab(url=url, switch=switch, load_newtab_page=(url is None))
            if tab is None:
                self._finish(task, {"ok": False, "error": "Failed to create browser tab."})
                return
            idx = browser._tabs.index(tab)
            self._finish(task, {
                "ok": True,
                "tab": self._serialize_tab(browser, tab, idx),
                "ai_control": ctrl.status_dict() if ctrl else {},
            })

        def _handle_switch_tab(self, task: dict[str, Any], params: dict[str, Any]) -> None:
            browser = self._get_browser(auto_open=True)
            if browser is None:
                self._finish(task, {"ok": False, "error": "Browser is not open."})
                return
            tab = self._resolve_tab(browser, params.get("tab_id"), params.get("tab_index"))
            if tab is None:
                self._finish(task, {"ok": False, "error": "Tab not found."})
                return
            idx = browser._tabs.index(tab)
            browser.select_tab(tab)
            self._finish(task, {"ok": True, "tab": self._serialize_tab(browser, tab, idx)})

        def _handle_close_tab(self, task: dict[str, Any], params: dict[str, Any]) -> None:
            browser = self._get_browser(auto_open=False)
            if browser is None:
                self._finish(task, {"ok": False, "error": "Browser is not open."})
                return
            ctrl = getattr(browser, "ai_control", None)
            if ctrl is not None:
                blocked = ctrl.ensure_ai_control("Closing tab")
                if blocked is not None:
                    self._finish(task, blocked)
                    return
            tab = self._resolve_tab(browser, params.get("tab_id"), params.get("tab_index"))
            if tab is None:
                self._finish(task, {"ok": False, "error": "Tab not found."})
                return
            tid = tab.tab_id
            browser.close_tab_widget(tab)
            self._finish(task, {"ok": True, "closed_tab_id": tid, "remaining_tabs": len(browser._tabs)})

        def _handle_navigate(self, task: dict[str, Any], params: dict[str, Any]) -> None:
            action = str(params.get("action") or "goto").lower()
            browser = self._get_browser(auto_open=True)
            if browser is None:
                self._finish(task, {"ok": False, "error": "Embedded Chromium browser is unavailable."})
                return
            ctrl = getattr(browser, "ai_control", None)
            if ctrl is not None:
                label = f"Navigating: {params.get('url') or action}"[:36]
                blocked = ctrl.ensure_ai_control(label)
                if blocked is not None:
                    self._finish(task, blocked)
                    return
            tab = self._resolve_tab(browser, params.get("tab_id"), params.get("tab_index"))
            if tab is None:
                if action == "goto":
                    tab = browser.new_tab(url=params.get("url"), switch=True)
                    idx = browser._tabs.index(tab)
                    self._finish(task, {"ok": True, "tab": self._serialize_tab(browser, tab, idx)})
                    return
                self._finish(task, {"ok": False, "error": "Tab not found."})
                return

            idx = browser._tabs.index(tab)
            if action == "goto":
                raw_url = str(params.get("url") or "").strip()
                if not raw_url:
                    self._finish(task, {"ok": False, "error": "Missing 'url' for navigation."})
                    return
                if params.get("switch", True):
                    browser.select_tab(tab)
                from web_browser import normalize_address
                qurl = normalize_address(raw_url)
                if qurl is None:
                    browser._load_newtab_into(tab)
                else:
                    tab.is_newtab = False
                    tab.view.setUrl(qurl)
            elif action == "back":
                tab.view.back()
            elif action == "forward":
                tab.view.forward()
            elif action == "reload":
                if tab.is_newtab:
                    browser._load_newtab_into(tab)
                else:
                    tab.view.reload()
            elif action == "stop":
                tab.view.stop()
            else:
                self._finish(task, {"ok": False, "error": f"Unsupported navigation action: {action}"})
                return

            self._finish(task, {
                "ok": True,
                "action": action,
                "tab": self._serialize_tab(browser, tab, idx),
                "ai_control": ctrl.status_dict() if ctrl else {},
            })

        def _handle_toggle_devtools(self, task: dict[str, Any], params: dict[str, Any]) -> None:
            browser = self._get_browser(auto_open=True)
            if browser is None:
                self._finish(task, {"ok": False, "error": "Browser is not open."})
                return
            tab = self._resolve_tab(browser, params.get("tab_id"), params.get("tab_index"))
            if tab is None:
                self._finish(task, {"ok": False, "error": "Tab not found."})
                return
            visible_param = params.get("visible")
            force = None if visible_param is None else bool(visible_param)
            now_visible = tab.toggle_devtools(force=force)
            self._finish(task, {
                "ok": True,
                "tab_id": tab.tab_id,
                "devtools_visible": now_visible,
            })

        def _drain_tabs_and_run(self, tabs: list, callback: Callable[[], None]) -> None:
            pending = [len(tabs)]
            if pending[0] == 0:
                callback()
                return

            called = [False]

            def finish_once():
                if not called[0]:
                    called[0] = True
                    callback()

            # Safety guard so unresponsive pages never stall drain
            QTimer.singleShot(1500, finish_once)

            for tab in tabs:
                view = tab.view
                if view is None or view.page() is None:
                    pending[0] -= 1
                    if pending[0] <= 0:
                        finish_once()
                    continue

                def on_res(val, t=tab):
                    try:
                        t.telemetry.ingest_js_drain(val)
                    except Exception:
                        pass
                    pending[0] -= 1
                    if pending[0] <= 0:
                        finish_once()

                try:
                    view.page().runJavaScript(
                        "(typeof window.__fcMcpDrain === 'function') ? window.__fcMcpDrain() : ''",
                        on_res,
                    )
                except Exception:
                    pending[0] -= 1
                    if pending[0] <= 0:
                        finish_once()

        def _handle_get_console(self, task: dict[str, Any], params: dict[str, Any]) -> None:
            browser = self._get_browser(auto_open=False)
            if browser is None:
                self._finish(task, {"ok": True, "tabs": [], "note": "Embedded browser is not open yet."})
                return
            all_tabs = bool(params.get("all_tabs", False))
            if all_tabs:
                target_tabs = list(browser._tabs)
            else:
                tab = self._resolve_tab(browser, params.get("tab_id"), params.get("tab_index"))
                target_tabs = [tab] if tab is not None else []
            if not target_tabs:
                self._finish(task, {"ok": False, "error": "Tab not found."})
                return

            level_filter = str(params.get("level") or "").lower().strip()
            limit = max(1, min(int(params.get("limit", 120)), 500))
            clear_after = bool(params.get("clear", False))

            def done():
                out_tabs = []
                for t in target_tabs:
                    logs = list(t.telemetry.console)
                    if level_filter:
                        logs = [m for m in logs if m.get("level") == level_filter]
                    errs = list(t.telemetry.errors)
                    out_tabs.append({
                        "tab_id": t.tab_id,
                        "url": "" if t.is_newtab else (t.view.url().toString() if t.view else ""),
                        "title": t.view.title() if t.view else "",
                        "console": logs[-limit:],
                        "errors": errs[-limit:],
                        "total_console": len(logs),
                        "total_errors": len(errs),
                    })
                    if clear_after:
                        t.telemetry.clear("console")
                        t.telemetry.clear("errors")
                self._finish(task, {"ok": True, "tabs": out_tabs})

            self._drain_tabs_and_run(target_tabs, done)

        def _handle_get_network(self, task: dict[str, Any], params: dict[str, Any]) -> None:
            browser = self._get_browser(auto_open=False)
            if browser is None:
                self._finish(task, {"ok": True, "tabs": [], "note": "Embedded browser is not open yet."})
                return
            all_tabs = bool(params.get("all_tabs", False))
            if all_tabs:
                target_tabs = list(browser._tabs)
            else:
                tab = self._resolve_tab(browser, params.get("tab_id"), params.get("tab_index"))
                target_tabs = [tab] if tab is not None else []
            if not target_tabs:
                self._finish(task, {"ok": False, "error": "Tab not found."})
                return

            url_contains = str(params.get("url_contains") or "").lower().strip()
            failed_only = bool(params.get("failed_only", False))
            include_resources = bool(params.get("include_resources", True))
            limit = max(1, min(int(params.get("limit", 100)), 400))
            clear_after = bool(params.get("clear", False))

            def done():
                out_tabs = []
                for t in target_tabs:
                    reqs = list(t.telemetry.network)
                    if url_contains:
                        reqs = [r for r in reqs if url_contains in str(r.get("url", "")).lower()]
                    if failed_only:
                        reqs = [r for r in reqs if not r.get("ok") or int(r.get("status", 0)) >= 400]
                    resources = list(t.telemetry.resources) if include_resources else []
                    if url_contains and resources:
                        resources = [r for r in resources if url_contains in str(r.get("name", "")).lower()]
                    out_tabs.append({
                        "tab_id": t.tab_id,
                        "url": "" if t.is_newtab else (t.view.url().toString() if t.view else ""),
                        "requests": reqs[-limit:],
                        "total_requests": len(reqs),
                        "resources": resources[-limit:] if include_resources else [],
                    })
                    if clear_after:
                        t.telemetry.clear("network")
                self._finish(task, {"ok": True, "tabs": out_tabs})

            self._drain_tabs_and_run(target_tabs, done)

        def _handle_inspect_dom(self, task: dict[str, Any], params: dict[str, Any]) -> None:
            browser = self._get_browser(auto_open=False)
            if browser is None:
                self._finish(task, {"ok": False, "error": "Browser is not open."})
                return
            tab = self._resolve_tab(browser, params.get("tab_id"), params.get("tab_index"))
            if tab is None or tab.view is None:
                self._finish(task, {"ok": False, "error": "Tab not found."})
                return

            selector = params.get("selector") or ""
            include_styles = bool(params.get("include_styles", False))
            include_html = bool(params.get("include_html", False))
            interactive_only = bool(params.get("interactive_only", False))
            limit = max(1, min(int(params.get("limit", 60)), 200))

            js = r"""
            ((selector, includeStyles, includeHtml, interactiveOnly, limit) => {
              const clip = (s, n) => {
                if (s === undefined || s === null) return "";
                s = String(s).trim().replace(/\s+/g, " ");
                return s.length > n ? s.slice(0, n) + "…" : s;
              };
              const buildSelector = (el) => {
                const parts = [];
                let cur = el;
                while (cur && parts.length < 16) {
                  if (cur.id) {
                    const idSel = "#" + CSS.escape(cur.id);
                    if (document.querySelectorAll(idSel).length === 1) {
                      parts.unshift(idSel);
                      break;
                    }
                  }
                  let idx = 1;
                  for (let sib = cur.previousElementSibling; sib; sib = sib.previousElementSibling) {
                    if (sib.localName === cur.localName) idx++;
                  }
                  parts.unshift(CSS.escape(cur.localName) + ":nth-of-type(" + idx + ")");
                  cur = cur.parentElement;
                }
                return parts.join(" > ");
              };
              const describe = (el) => {
                const r = el.getBoundingClientRect();
                const attrs = {};
                if (el.attributes) {
                  for (let i = 0; i < Math.min(el.attributes.length, 20); i++) {
                    const a = el.attributes[i];
                    attrs[a.name] = clip(a.value, 180);
                  }
                }
                const info = {
                  tag: el.localName,
                  id: el.id || "",
                  classes: typeof el.className === "string" ? clip(el.className, 160) : "",
                  selector: buildSelector(el),
                  text: clip(el.innerText || el.textContent || "", 260),
                  role: el.getAttribute("role") || "",
                  aria_label: el.getAttribute("aria-label") || "",
                  href: el.getAttribute("href") || "",
                  type: el.getAttribute("type") || "",
                  placeholder: el.getAttribute("placeholder") || "",
                  value: (el.tagName === "INPUT" || el.tagName === "TEXTAREA" || el.tagName === "SELECT")
                    ? (el.type === "password" ? "••••" : clip(el.value || "", 200))
                    : undefined,
                  visible: r.width > 0 && r.height > 0,
                  rect: [Math.round(r.x), Math.round(r.y), Math.round(r.width), Math.round(r.height)],
                  center: [Math.round(r.x + r.width / 2), Math.round(r.y + r.height / 2)],
                  attributes: attrs
                };
                if (includeStyles) {
                  const cs = window.getComputedStyle(el);
                  info.computed_style = {
                    display: cs.display,
                    position: cs.position,
                    visibility: cs.visibility,
                    opacity: cs.opacity,
                    color: cs.color,
                    backgroundColor: cs.backgroundColor,
                    fontSize: cs.fontSize,
                    fontFamily: clip(cs.fontFamily, 80),
                    zIndex: cs.zIndex,
                    overflow: cs.overflow,
                    pointerEvents: cs.pointerEvents
                  };
                }
                if (includeHtml) {
                  info.outer_html = (el.outerHTML || "").slice(0, 3000);
                }
                return info;
              };

              let nodes = [];
              if (selector) {
                nodes = Array.from(document.querySelectorAll(selector));
              } else if (interactiveOnly) {
                nodes = Array.from(document.querySelectorAll(
                  "a[href], button, input, textarea, select, [role='button'], [role='link'], [role='tab'], [role='menuitem'], [contenteditable='true'], [onclick]"
                )).filter((el) => {
                  const r = el.getBoundingClientRect();
                  return r.width > 0 && r.height > 0;
                });
              } else {
                const outline = {
                  url: location.href,
                  title: document.title,
                  ready_state: document.readyState,
                  viewport: [window.innerWidth, window.innerHeight],
                  scroll: [Math.round(window.scrollX), Math.round(window.scrollY)],
                  document_size: [document.documentElement.scrollWidth, document.documentElement.scrollHeight],
                  active_element: document.activeElement ? buildSelector(document.activeElement) : "",
                  iframe_count: document.querySelectorAll("iframe").length,
                  form_count: document.querySelectorAll("form").length,
                  headings: Array.from(document.querySelectorAll("h1,h2,h3")).slice(0, 25).map((h) => ({
                    tag: h.localName,
                    text: clip(h.innerText, 120),
                    selector: buildSelector(h)
                  })),
                  interactive_elements: Array.from(document.querySelectorAll(
                    "a[href], button, input, textarea, select, [role='button'], [role='tab'], [contenteditable='true']"
                  )).filter((el) => {
                    const r = el.getBoundingClientRect();
                    return r.width > 0 && r.height > 0;
                  }).slice(0, limit).map(describe),
                  body_text_preview: clip(document.body ? document.body.innerText : "", 2500)
                };
                if (includeHtml && document.documentElement) {
                  outline.html_preview = document.documentElement.outerHTML.slice(0, 12000);
                }
                return JSON.stringify(outline);
              }

              return JSON.stringify({
                url: location.href,
                title: document.title,
                selector,
                total_matches: nodes.length,
                elements: nodes.slice(0, limit).map(describe)
              });
            })
            """
            args = json.dumps([selector, include_styles, include_html, interactive_only, limit])

            def on_res(val):
                try:
                    parsed = json.loads(val) if isinstance(val, str) and val else {}
                except ValueError:
                    parsed = {"raw": val}
                self._finish(task, {"ok": True, "tab_id": tab.tab_id, "dom": parsed})

            tab.view.page().runJavaScript(f"{js}(...{args})", on_res)

        def _handle_inspect_storage(self, task: dict[str, Any], params: dict[str, Any]) -> None:
            browser = self._get_browser(auto_open=False)
            if browser is None:
                self._finish(task, {"ok": False, "error": "Browser is not open."})
                return
            tab = self._resolve_tab(browser, params.get("tab_id"), params.get("tab_index"))
            if tab is None or tab.view is None:
                self._finish(task, {"ok": False, "error": "Tab not found."})
                return

            js = r"""
            (() => {
              const dumpStorage = (s) => {
                const out = {};
                try {
                  for (let i = 0; i < Math.min(s.length, 150); i++) {
                    const k = s.key(i);
                    const v = s.getItem(k);
                    out[k] = v && v.length > 400 ? v.slice(0, 400) + "…" : v;
                  }
                } catch (e) {
                  return { error: String(e) };
                }
                return out;
              };
              const nav = (performance.getEntriesByType && performance.getEntriesByType("navigation")[0]) || null;
              return JSON.stringify({
                url: location.href,
                origin: location.origin,
                title: document.title,
                ready_state: document.readyState,
                document_cookie: document.cookie || "",
                local_storage: dumpStorage(window.localStorage),
                session_storage: dumpStorage(window.sessionStorage),
                navigation_timing: nav ? {
                  type: nav.type,
                  dom_interactive_ms: Math.round(nav.domInteractive || 0),
                  dom_complete_ms: Math.round(nav.domComplete || 0),
                  load_event_end_ms: Math.round(nav.loadEventEnd || 0),
                  transfer_size: nav.transferSize || 0
                } : null
              });
            })()
            """

            def on_res(val):
                try:
                    data = json.loads(val) if isinstance(val, str) and val else {}
                except ValueError:
                    data = {}

                # Enrich with CDP cookies + performance metrics in background thread so Qt UI never stalls
                target = self._match_cdp_target(tab)
                if target and target.get("webSocketDebuggerUrl"):
                    ws_url = target["webSocketDebuggerUrl"]
                    tab_url = tab.view.url().toString()

                    def worker():
                        cdp_extra: dict[str, Any] = {}
                        try:
                            batch = cdp_send_batch(ws_url, [
                                {"method": "Network.getCookies", "params": {"urls": [tab_url]} if tab_url else {}},
                                {"method": "Performance.enable", "params": {}},
                                {"method": "Performance.getMetrics", "params": {}},
                            ], timeout=5.0)
                            res_list = batch.get("results") or []
                            if len(res_list) >= 1 and "result" in res_list[0]:
                                cookies = (res_list[0]["result"] or {}).get("cookies") or []
                                cdp_extra["cookies"] = [
                                    {
                                        "name": c.get("name"),
                                        "domain": c.get("domain"),
                                        "path": c.get("path"),
                                        "httpOnly": c.get("httpOnly"),
                                        "secure": c.get("secure"),
                                        "sameSite": c.get("sameSite"),
                                        "expires": c.get("expires"),
                                        "value_preview": str(c.get("value") or "")[:80],
                                    }
                                    for c in cookies[:150]
                                ]
                            if len(res_list) >= 3 and "result" in res_list[2]:
                                metrics = (res_list[2]["result"] or {}).get("metrics") or []
                                cdp_extra["performance_metrics"] = {
                                    m["name"]: m["value"] for m in metrics if "name" in m and "value" in m
                                }
                        except Exception as exc:
                            cdp_extra["cdp_note"] = str(exc)
                        data.update(cdp_extra)
                        self._finish(task, {"ok": True, "tab_id": tab.tab_id, "storage": data})

                    threading.Thread(target=worker, daemon=True).start()
                else:
                    self._finish(task, {"ok": True, "tab_id": tab.tab_id, "storage": data})

            tab.view.page().runJavaScript(js, on_res)

        def _handle_eval_js(self, task: dict[str, Any], params: dict[str, Any]) -> None:
            browser = self._get_browser(auto_open=False)
            if browser is None:
                self._finish(task, {"ok": False, "error": "Browser is not open."})
                return
            tab = self._resolve_tab(browser, params.get("tab_id"), params.get("tab_index"))
            if tab is None or tab.view is None:
                self._finish(task, {"ok": False, "error": "Tab not found."})
                return
            expression = str(params.get("expression") or "").strip()
            if not expression:
                self._finish(task, {"ok": False, "error": "Missing JavaScript 'expression'."})
                return
            await_promise = bool(params.get("await_promise", True))

            # Prefer CDP Runtime.evaluate when available (handles async/await, rich exceptions, background tabs!)
            target = self._match_cdp_target(tab)
            if target and target.get("webSocketDebuggerUrl"):
                ws_url = target["webSocketDebuggerUrl"]
                timeout = max(1.0, min(float(params.get("timeout", 10.0)), 30.0))

                def worker():
                    try:
                        res = cdp_send_command(
                            ws_url,
                            "Runtime.evaluate",
                            {
                                "expression": expression,
                                "returnByValue": True,
                                "awaitPromise": await_promise,
                                "userGesture": True,
                            },
                            timeout=timeout,
                        )
                        exc_details = res.get("exceptionDetails")
                        if exc_details:
                            self._finish(task, {
                                "ok": False,
                                "tab_id": tab.tab_id,
                                "exception": exc_details,
                            })
                            return
                        r = res.get("result") or {}
                        self._finish(task, {
                            "ok": True,
                            "tab_id": tab.tab_id,
                            "type": r.get("type"),
                            "value": r.get("value") if "value" in r else r.get("description"),
                        })
                    except Exception as exc:
                        self._finish(task, {"ok": False, "tab_id": tab.tab_id, "error": str(exc)})

                threading.Thread(target=worker, daemon=True).start()
                return

            # Fallback to QtWebEngine runJavaScript
            wrapped = (
                "(() => { try { const v = (0, eval)(" + json.dumps(expression) + "); "
                "return JSON.stringify({ok: true, value: v}); } "
                "catch (e) { return JSON.stringify({ok: false, error: String(e && e.stack || e)}); } })()"
            )

            def on_res(val):
                try:
                    parsed = json.loads(val) if isinstance(val, str) and val else {"ok": True, "value": val}
                except ValueError:
                    parsed = {"ok": True, "value": val}
                parsed["tab_id"] = tab.tab_id
                self._finish(task, parsed)

            tab.view.page().runJavaScript(wrapped, on_res)

        def _handle_screenshot(self, task: dict[str, Any], params: dict[str, Any]) -> None:
            browser = self._get_browser(auto_open=False)
            if browser is None:
                self._finish(task, {"ok": False, "error": "Browser is not open."})
                return
            tab = self._resolve_tab(browser, params.get("tab_id"), params.get("tab_index"))
            if tab is None or tab.view is None:
                self._finish(task, {"ok": False, "error": "Tab not found."})
                return
            full_page = bool(params.get("full_page", False))
            include_cursor = bool(params.get("include_cursor", False))
            save_path = params.get("save_path")

            # If active tab & include_cursor requested (or no CDP target), grab Qt widget directly
            target = None if include_cursor else self._match_cdp_target(tab)
            if target and target.get("webSocketDebuggerUrl"):
                ws_url = target["webSocketDebuggerUrl"]
                tab_url = "" if tab.is_newtab else tab.view.url().toString()
                tab_title = tab.view.title()
                vp = [int(tab.view.width()), int(tab.view.height())]

                def worker():
                    try:
                        cdp_params: dict[str, Any] = {"format": "png"}
                        if full_page:
                            cdp_params["captureBeyondViewport"] = True
                        res = cdp_send_command(ws_url, "Page.captureScreenshot", cdp_params, timeout=12.0)
                        b64 = res.get("data") or ""
                        if not b64:
                            raise CDPError("Empty screenshot data returned by CDP.")
                        saved = None
                        if save_path:
                            out_p = Path(os.path.abspath(os.path.expanduser(str(save_path))))
                            out_p.parent.mkdir(parents=True, exist_ok=True)
                            out_p.write_bytes(base64.b64decode(b64))
                            saved = str(out_p)
                        self._finish(task, {
                            "ok": True,
                            "tab_id": tab.tab_id,
                            "url": tab_url,
                            "title": tab_title,
                            "viewport": vp,
                            "saved_path": saved,
                            "png_base64": b64,
                        })
                    except Exception as exc:
                        self._finish(task, {"ok": False, "error": str(exc)})

                threading.Thread(target=worker, daemon=True).start()
                return

            # Qt widget grab fallback (captures visible view including AI cursor if active)
            pixmap = tab.view.grab()
            buf = QBuffer()
            buf.open(QIODevice.OpenModeFlag.WriteOnly)
            pixmap.save(buf, "PNG")
            raw_bytes = bytes(buf.data())
            b64 = base64.b64encode(raw_bytes).decode("ascii")
            saved = None
            if save_path:
                out_p = Path(os.path.abspath(os.path.expanduser(str(save_path))))
                out_p.parent.mkdir(parents=True, exist_ok=True)
                out_p.write_bytes(raw_bytes)
                saved = str(out_p)
            self._finish(task, {
                "ok": True,
                "tab_id": tab.tab_id,
                "url": "" if tab.is_newtab else tab.view.url().toString(),
                "title": tab.view.title(),
                "viewport": [pixmap.width(), pixmap.height()],
                "saved_path": saved,
                "png_base64": b64,
            })

        def _handle_cdp_targets(self, task: dict[str, Any]) -> None:
            if not self.cdp_port:
                self._finish(task, {"ok": False, "error": "CDP remote debugging port is not configured."})
                return
            browser = self._get_browser(auto_open=False)
            tabs = list(browser._tabs) if browser is not None else []
            tab_snapshot = [
                (t.tab_id, t.view.url().toString() if t.view else "", getattr(t, "_cdp_target_id", None))
                for t in tabs
            ]

            def worker():
                ver = cdp_version(self.cdp_port)
                targets = cdp_list_targets(self.cdp_port)
                enriched = []
                for t in targets:
                    matched_tab_id = None
                    tid = t.get("id")
                    turl = t.get("url")
                    for tab_id, tab_url, cached_id in tab_snapshot:
                        if cached_id and cached_id == tid:
                            matched_tab_id = tab_id
                            break
                        if t.get("type") == "page" and tab_url and tab_url == turl:
                            matched_tab_id = tab_id
                    enriched.append({
                        "target_id": tid,
                        "type": t.get("type"),
                        "title": t.get("title"),
                        "url": turl,
                        "tab_id": matched_tab_id,
                        "webSocketDebuggerUrl": t.get("webSocketDebuggerUrl"),
                        "devtoolsFrontendUrl": t.get("devtoolsFrontendUrl"),
                    })
                self._finish(task, {
                    "ok": True,
                    "cdp_port": self.cdp_port,
                    "version": ver,
                    "targets": enriched,
                })

            threading.Thread(target=worker, daemon=True).start()

        def _handle_cdp_send(self, task: dict[str, Any], params: dict[str, Any]) -> None:
            if not self.cdp_port:
                self._finish(task, {"ok": False, "error": "CDP remote debugging port is not configured."})
                return
            browser = self._get_browser(auto_open=False)
            target_id = params.get("target_id")
            ws_url = params.get("ws_url")
            tab = None if (target_id or ws_url) else self._resolve_tab(browser, params.get("tab_id"), params.get("tab_index"))
            commands = params.get("commands")
            if not isinstance(commands, list) or not commands:
                method = str(params.get("method") or "").strip()
                if not method:
                    self._finish(task, {"ok": False, "error": "Provide 'method' (or 'commands' list) for CDP call."})
                    return
                commands = [{"method": method, "params": params.get("params") or {}}]
            collect_events = bool(params.get("collect_events", False))
            wait_after_ms = int(params.get("wait_after_ms", 0))
            timeout = max(1.0, min(float(params.get("timeout", 10.0)), 30.0))

            # Resolve target on background thread if needed
            tab_ref = tab

            def worker():
                try:
                    resolved_ws = ws_url
                    resolved_target_id = target_id
                    if not resolved_ws:
                        targets = cdp_list_targets(self.cdp_port)
                        if resolved_target_id:
                            match = next((t for t in targets if t.get("id") == resolved_target_id), None)
                        else:
                            match = self._match_cdp_target(tab_ref, targets=targets)
                        if not match or not match.get("webSocketDebuggerUrl"):
                            self._finish(task, {
                                "ok": False,
                                "error": "No matching CDP target found. Call browser_cdp_targets to list available targets.",
                            })
                            return
                        resolved_ws = match["webSocketDebuggerUrl"]
                        resolved_target_id = match.get("id")
                    out = cdp_send_batch(
                        resolved_ws,
                        commands,
                        timeout=timeout,
                        collect_events=collect_events,
                        wait_after_ms=wait_after_ms,
                    )
                    self._finish(task, {
                        "ok": True,
                        "target_id": resolved_target_id,
                        "tab_id": getattr(tab_ref, "tab_id", None),
                        **out,
                    })
                except Exception as exc:
                    self._finish(task, {"ok": False, "error": str(exc)})

            threading.Thread(target=worker, daemon=True).start()

        def _handle_ai_control(self, task: dict[str, Any], params: dict[str, Any]) -> None:
            action = str(params.get("action") or "status").lower()
            auto_open = action == "take"
            browser = self._get_browser(auto_open=auto_open)
            if browser is None:
                self._finish(task, {
                    "ok": True,
                    "state": "idle",
                    "ai_active": False,
                    "control_reclaimed_by_user": False,
                    "note": "Embedded browser is not open yet.",
                })
                return
            ctrl = browser.ai_control
            if action == "status":
                self._finish(task, {"ok": True, **ctrl.status_dict()})
            elif action == "take":
                res = ctrl.take_control(
                    reason=str(params.get("reason") or "AI browser session"),
                    resume_after_user_takeover=bool(params.get("resume_after_user_takeover", False)),
                )
                self._finish(task, res)
            elif action == "release":
                res = ctrl.release_control(reason=str(params.get("reason") or "AI finished"))
                self._finish(task, res)
            else:
                self._finish(task, {"ok": False, "error": f"Unknown control action: {action}"})

        def _handle_ai_interact(self, task: dict[str, Any], params: dict[str, Any]) -> None:
            action = str(params.get("action") or "").lower().strip()
            valid = {
                "move", "hover", "click", "double_click", "right_click",
                "drag", "type", "press_key", "scroll", "select_option", "focus",
            }
            if action not in valid:
                self._finish(task, {"ok": False, "error": f"Unsupported action '{action}'. Valid: {sorted(valid)}"})
                return

            browser = self._get_browser(auto_open=True)
            if browser is None:
                self._finish(task, {"ok": False, "error": "Embedded Chromium browser is unavailable."})
                return

            ctrl = browser.ai_control
            status_label = str(params.get("status_label") or f"AI · {action.replace('_', ' ').title()}")
            blocked = ctrl.ensure_ai_control(status_label)
            if blocked is not None:
                self._finish(task, blocked)
                return

            tab = self._resolve_tab(browser, params.get("tab_id"), params.get("tab_index"))
            if tab is None or tab.view is None:
                self._finish(task, {"ok": False, "error": "Tab not found."})
                return

            # Bring the targeted tab into view so the user can watch the separate AI cursor and take over anytime
            if browser.current_tab() is not tab:
                browser.select_tab(tab)

            epoch = ctrl.control_epoch
            selector = params.get("selector")
            to_selector = params.get("to_selector")
            zoom = float(tab.view.zoomFactor() or 1.0)
            overlay: AICursorOverlay = tab.cursor_overlay
            overlay.set_ai_active(True, label=status_label)

            def check_epoch() -> bool:
                if ctrl.control_epoch != epoch or ctrl.state != "ai":
                    self._finish(task, {
                        "ok": False,
                        **ctrl.status_dict(),
                        "message": "The user took back control of the browser while the action was running.",
                    })
                    return False
                return True

            def resolve_selector_js(sel: str, cb: Callable[[dict[str, Any]], None]) -> None:
                js = r"""
                ((sel) => {
                  const queryDeep = (root, selector) => {
                    if (!selector.includes(">>>")) return root.querySelector(selector);
                    const parts = selector.split(">>>").map(s => s.trim()).filter(Boolean);
                    let curRoot = root;
                    let el = null;
                    for (const part of parts) {
                      if (!curRoot) return null;
                      el = curRoot.querySelector(part);
                      if (!el) return null;
                      curRoot = el.shadowRoot || (el.contentDocument ? el.contentDocument : null);
                    }
                    return el;
                  };
                  const el = queryDeep(document, sel);
                  if (!el) return JSON.stringify({ found: false });
                  try { el.scrollIntoView({ behavior: "instant", block: "center", inline: "center" }); } catch (_) {}
                  const r = el.getBoundingClientRect();
                  return JSON.stringify({
                    found: true,
                    rect: [r.x, r.y, r.width, r.height],
                    cx: r.x + r.width / 2,
                    cy: r.y + r.height / 2,
                    tag: el.localName,
                    text: (el.innerText || el.value || "").trim().slice(0, 120)
                  });
                })
                """
                tab.view.page().runJavaScript(
                    f"{js}({json.dumps(sel)})",
                    lambda val: cb(json.loads(val) if isinstance(val, str) and val else {"found": False}),
                )

            def dispatch_with_coords(css_x: float, css_y: float, rect: list[float] | None, target_meta: dict[str, Any], dest_coords: tuple[float, float] | None = None):
                if not check_epoch():
                    return
                widget_x = css_x * zoom
                widget_y = css_y * zoom
                ctrl.cursor_tab_id = tab.tab_id
                ctrl.cursor_pos = [round(css_x, 1), round(css_y, 1)]
                if rect and len(rect) == 4:
                    overlay.highlight_rect((rect[0] * zoom, rect[1] * zoom, rect[2] * zoom, rect[3] * zoom))

                def after_cursor_arrived():
                    if not check_epoch():
                        return
                    if action in ("click", "double_click", "right_click", "type"):
                        overlay.trigger_click_ripple(widget_x, widget_y)

                    if action == "move":
                        self._finish(task, {
                            "ok": True,
                            "action": action,
                            "tab_id": tab.tab_id,
                            "x": round(css_x, 1),
                            "y": round(css_y, 1),
                            "target": target_meta,
                            "ai_control": ctrl.status_dict(),
                        })
                        return

                    if action == "select_option":
                        val = params.get("value")
                        js_sel = r"""
                        ((sel, val) => {
                          const el = document.querySelector(sel);
                          if (!el) return JSON.stringify({ ok: false, error: "Select element not found" });
                          el.value = val;
                          el.dispatchEvent(new Event("input", { bubbles: true }));
                          el.dispatchEvent(new Event("change", { bubbles: true }));
                          return JSON.stringify({ ok: true, value: el.value });
                        })
                        """
                        tab.view.page().runJavaScript(
                            f"{js_sel}({json.dumps(selector or '')}, {json.dumps(val)})",
                            lambda out: self._finish(task, {
                                **(json.loads(out) if isinstance(out, str) and out else {"ok": False}),
                                "action": action,
                                "tab_id": tab.tab_id,
                                "ai_control": ctrl.status_dict(),
                            }),
                        )
                        return

                    # Dispatch real trusted Chromium input events via CDP so user's physical OS mouse is untouched!
                    cdp_target = self._match_cdp_target(tab)
                    if cdp_target and cdp_target.get("webSocketDebuggerUrl"):
                        ws_url = cdp_target["webSocketDebuggerUrl"]

                        def cdp_worker():
                            try:
                                cmds = self._build_cdp_input_commands(
                                    action=action,
                                    x=css_x,
                                    y=css_y,
                                    dest_coords=dest_coords,
                                    params=params,
                                )
                                if cmds:
                                    cdp_send_batch(ws_url, cmds, timeout=10.0)
                                self._finish(task, {
                                    "ok": True,
                                    "action": action,
                                    "tab_id": tab.tab_id,
                                    "x": round(css_x, 1),
                                    "y": round(css_y, 1),
                                    "target": target_meta,
                                    "input_mode": "cdp_trusted",
                                    "ai_control": ctrl.status_dict(),
                                })
                            except Exception as exc:
                                self._finish(task, {
                                    "ok": False,
                                    "action": action,
                                    "tab_id": tab.tab_id,
                                    "error": f"CDP input dispatch failed: {exc}",
                                })

                        # For drag, also animate the AI cursor smoothly to the destination!
                        if action == "drag" and dest_coords is not None:
                            overlay.move_to(
                                dest_coords[0] * zoom,
                                dest_coords[1] * zoom,
                                label="AI · Dragging",
                                animate=True,
                            )
                            ctrl.cursor_pos = [round(dest_coords[0], 1), round(dest_coords[1], 1)]

                        threading.Thread(target=cdp_worker, daemon=True).start()
                    else:
                        # Clean JS fallback if CDP isn't attached to this page (e.g. about:blank)
                        self._fallback_js_interact(tab, action, css_x, css_y, selector, params, task, ctrl)

                animate = bool(params.get("animate", True))
                overlay.move_to(widget_x, widget_y, label=status_label, animate=animate, on_arrived=after_cursor_arrived)

            # Actions that don't require coordinates (press_key without selector/xy)
            if action == "press_key" and selector is None and params.get("x") is None:
                cx, cy = ctrl.cursor_pos
                dispatch_with_coords(cx, cy, None, {})
                return

            if action == "scroll" and selector is None and params.get("x") is None:
                cx = max(20.0, (tab.view.width() / zoom) * 0.5)
                cy = max(20.0, (tab.view.height() / zoom) * 0.5)
                dispatch_with_coords(cx, cy, None, {})
                return

            def continue_with_source(sx: float, sy: float, rect: list[float] | None, meta: dict[str, Any]):
                if action == "drag":
                    if to_selector:
                        resolve_selector_js(str(to_selector), lambda d: (
                            dispatch_with_coords(sx, sy, rect, meta, (float(d["cx"]), float(d["cy"])))
                            if d.get("found")
                            else self._finish(task, {"ok": False, "error": f"Destination selector not found: {to_selector}"})
                        ))
                        return
                    tx = params.get("to_x")
                    ty = params.get("to_y")
                    if tx is None or ty is None:
                        self._finish(task, {"ok": False, "error": "Drag requires 'to_selector' or ('to_x', 'to_y')."})
                        return
                    dispatch_with_coords(sx, sy, rect, meta, (float(tx), float(ty)))
                    return
                dispatch_with_coords(sx, sy, rect, meta)

            if selector:
                resolve_selector_js(str(selector), lambda info: (
                    continue_with_source(float(info["cx"]), float(info["cy"]), info.get("rect"), info)
                    if info.get("found")
                    else self._finish(task, {"ok": False, "error": f"Element not found for selector: {selector}"})
                ))
                return

            if params.get("x") is not None and params.get("y") is not None:
                continue_with_source(float(params["x"]), float(params["y"]), None, {})
                return

            if action == "type":
                cx, cy = ctrl.cursor_pos
                continue_with_source(cx, cy, None, {})
                return

            self._finish(task, {"ok": False, "error": f"Action '{action}' requires a 'selector' or ('x', 'y') coordinates."})

        def _modifier_bitmask(self, modifiers: list[str] | None) -> int:
            mask = 0
            for m in modifiers or []:
                low = str(m).lower().strip()
                if low in ("alt", "option"):
                    mask |= 1
                elif low in ("ctrl", "control"):
                    mask |= 2
                elif low in ("meta", "cmd", "command", "super"):
                    mask |= 4
                elif low == "shift":
                    mask |= 8
            return mask

        def _build_key_commands(self, key_name: str, modifiers: list[str] | None = None) -> list[dict[str, Any]]:
            mask = self._modifier_bitmask(modifiers)
            low = key_name.lower().strip()
            if low in _SPECIAL_KEYS:
                key, code, vk, text = _SPECIAL_KEYS[low]
            elif len(key_name) == 1:
                key = key_name
                upper = key_name.upper()
                code = f"Key{upper}" if upper.isalpha() else (f"Digit{upper}" if upper.isdigit() else "")
                vk = ord(upper)
                text = key_name if (mask & (2 | 4)) == 0 else ""
            else:
                key = key_name
                code = key_name
                vk = 0
                text = ""

            down: dict[str, Any] = {
                "type": "keyDown" if text else "rawKeyDown",
                "key": key,
                "code": code,
                "windowsVirtualKeyCode": vk,
                "nativeVirtualKeyCode": vk,
                "modifiers": mask,
            }
            if text:
                down["text"] = text
                down["unmodifiedText"] = text
            up: dict[str, Any] = {
                "type": "keyUp",
                "key": key,
                "code": code,
                "windowsVirtualKeyCode": vk,
                "nativeVirtualKeyCode": vk,
                "modifiers": mask,
            }
            return [
                {"method": "Input.dispatchKeyEvent", "params": down},
                {"method": "Input.dispatchKeyEvent", "params": up},
            ]

        def _build_cdp_input_commands(
            self,
            *,
            action: str,
            x: float,
            y: float,
            dest_coords: tuple[float, float] | None,
            params: dict[str, Any],
        ) -> list[dict[str, Any]]:
            mods = self._modifier_bitmask(params.get("modifiers"))
            cmds: list[dict[str, Any]] = []
            if action == "hover":
                cmds.append({"method": "Input.dispatchMouseEvent", "params": {
                    "type": "mouseMoved", "x": x, "y": y, "modifiers": mods,
                }})
            elif action in ("click", "focus"):
                cmds.extend([
                    {"method": "Input.dispatchMouseEvent", "params": {"type": "mouseMoved", "x": x, "y": y, "modifiers": mods}},
                    {"method": "Input.dispatchMouseEvent", "params": {"type": "mousePressed", "x": x, "y": y, "button": "left", "clickCount": 1, "modifiers": mods}},
                    {"method": "Input.dispatchMouseEvent", "params": {"type": "mouseReleased", "x": x, "y": y, "button": "left", "clickCount": 1, "modifiers": mods}},
                ])
            elif action == "double_click":
                cmds.extend([
                    {"method": "Input.dispatchMouseEvent", "params": {"type": "mouseMoved", "x": x, "y": y, "modifiers": mods}},
                    {"method": "Input.dispatchMouseEvent", "params": {"type": "mousePressed", "x": x, "y": y, "button": "left", "clickCount": 1, "modifiers": mods}},
                    {"method": "Input.dispatchMouseEvent", "params": {"type": "mouseReleased", "x": x, "y": y, "button": "left", "clickCount": 1, "modifiers": mods}},
                    {"method": "Input.dispatchMouseEvent", "params": {"type": "mousePressed", "x": x, "y": y, "button": "left", "clickCount": 2, "modifiers": mods}},
                    {"method": "Input.dispatchMouseEvent", "params": {"type": "mouseReleased", "x": x, "y": y, "button": "left", "clickCount": 2, "modifiers": mods}},
                ])
            elif action == "right_click":
                cmds.extend([
                    {"method": "Input.dispatchMouseEvent", "params": {"type": "mouseMoved", "x": x, "y": y, "modifiers": mods}},
                    {"method": "Input.dispatchMouseEvent", "params": {"type": "mousePressed", "x": x, "y": y, "button": "right", "clickCount": 1, "modifiers": mods}},
                    {"method": "Input.dispatchMouseEvent", "params": {"type": "mouseReleased", "x": x, "y": y, "button": "right", "clickCount": 1, "modifiers": mods}},
                ])
            elif action == "drag" and dest_coords is not None:
                tx, ty = dest_coords
                cmds.append({"method": "Input.dispatchMouseEvent", "params": {"type": "mouseMoved", "x": x, "y": y}})
                cmds.append({"method": "Input.dispatchMouseEvent", "params": {"type": "mousePressed", "x": x, "y": y, "button": "left", "clickCount": 1}})
                steps = 10
                for step in range(1, steps + 1):
                    frac = step / steps
                    cmds.append({"method": "Input.dispatchMouseEvent", "params": {
                        "type": "mouseMoved",
                        "x": x + (tx - x) * frac,
                        "y": y + (ty - y) * frac,
                        "button": "left",
                        "buttons": 1,
                    }})
                cmds.append({"method": "Input.dispatchMouseEvent", "params": {"type": "mouseReleased", "x": tx, "y": ty, "button": "left", "clickCount": 1}})
            elif action == "scroll":
                dx = float(params.get("delta_x", 0))
                dy = float(params.get("delta_y", 360))
                cmds.append({"method": "Input.dispatchMouseEvent", "params": {
                    "type": "mouseWheel", "x": x, "y": y, "deltaX": dx, "deltaY": dy, "modifiers": mods,
                }})
            elif action == "type":
                if params.get("selector") or (params.get("x") is not None and params.get("y") is not None):
                    cmds.extend([
                        {"method": "Input.dispatchMouseEvent", "params": {"type": "mouseMoved", "x": x, "y": y}},
                        {"method": "Input.dispatchMouseEvent", "params": {"type": "mousePressed", "x": x, "y": y, "button": "left", "clickCount": 1}},
                        {"method": "Input.dispatchMouseEvent", "params": {"type": "mouseReleased", "x": x, "y": y, "button": "left", "clickCount": 1}},
                    ])
                if params.get("clear_first"):
                    # Cmd+A on macOS + Backspace
                    cmds.extend(self._build_key_commands("a", ["meta"]))
                    cmds.extend(self._build_key_commands("Backspace", []))
                text = str(params.get("text") or "")
                if text:
                    cmds.append({"method": "Input.insertText", "params": {"text": text}})
                if params.get("press_enter"):
                    cmds.extend(self._build_key_commands("Enter", []))
            elif action == "press_key":
                if params.get("selector") or (params.get("x") is not None and params.get("y") is not None):
                    cmds.extend([
                        {"method": "Input.dispatchMouseEvent", "params": {"type": "mouseMoved", "x": x, "y": y}},
                        {"method": "Input.dispatchMouseEvent", "params": {"type": "mousePressed", "x": x, "y": y, "button": "left", "clickCount": 1}},
                        {"method": "Input.dispatchMouseEvent", "params": {"type": "mouseReleased", "x": x, "y": y, "button": "left", "clickCount": 1}},
                    ])
                key_name = str(params.get("key") or "Enter")
                cmds.extend(self._build_key_commands(key_name, params.get("modifiers")))
            return cmds

        def _fallback_js_interact(self, tab, action, x, y, selector, params, task, ctrl) -> None:
            js = r"""
            ((action, x, y, selector, text, clearFirst, dx, dy) => {
              const el = selector ? document.querySelector(selector) : document.elementFromPoint(x, y);
              if (action === "scroll") {
                window.scrollBy(dx, dy);
                return JSON.stringify({ ok: true });
              }
              if (!el) return JSON.stringify({ ok: false, error: "No element at target" });
              if (action === "click" || action === "double_click") {
                el.focus && el.focus();
                el.click && el.click();
                return JSON.stringify({ ok: true });
              }
              if (action === "focus") {
                el.focus && el.focus();
                return JSON.stringify({ ok: true });
              }
              if (action === "type") {
                el.focus && el.focus();
                if ("value" in el) {
                  el.value = clearFirst ? text : (el.value + text);
                  el.dispatchEvent(new Event("input", { bubbles: true }));
                  el.dispatchEvent(new Event("change", { bubbles: true }));
                }
                return JSON.stringify({ ok: true });
              }
              return JSON.stringify({ ok: true });
            })
            """
            args = json.dumps([
                action, x, y, selector or "",
                str(params.get("text") or ""),
                bool(params.get("clear_first", False)),
                float(params.get("delta_x", 0)),
                float(params.get("delta_y", 360)),
            ])
            tab.view.page().runJavaScript(
                f"{js}(...{args})",
                lambda val: self._finish(task, {
                    **(json.loads(val) if isinstance(val, str) and val else {"ok": True}),
                    "action": action,
                    "tab_id": tab.tab_id,
                    "input_mode": "js_fallback",
                    "ai_control": ctrl.status_dict(),
                }),
            )
