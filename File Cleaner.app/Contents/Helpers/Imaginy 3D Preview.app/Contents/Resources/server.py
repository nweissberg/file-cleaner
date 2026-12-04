"""Loopback HTTP servers for the Imaginy iframe host and optional static bundle."""

from __future__ import annotations

from base64 import b64encode
from dataclasses import dataclass
from functools import partial
from http import HTTPStatus
from http.server import SimpleHTTPRequestHandler, ThreadingHTTPServer
import html
import json
import mimetypes
import os
from pathlib import Path
import secrets
import socket
from threading import Lock, Thread
from urllib.parse import parse_qs, quote, unquote, urlparse, urlsplit

from supported_formats import guess_mime_type

DEFAULT_REMOTE_EMBED_URL = "https://my-works-3d.web.app/3dworld/embed/preview"
LOCAL_DEV_EMBED_URL = "http://127.0.0.1:3000/3dworld/embed/preview"


def _format_bytes(num_bytes: int) -> str:
    amount = float(num_bytes)
    for unit in ("B", "KB", "MB", "GB"):
        if amount < 1000 or unit == "GB":
            return f"{int(amount)} {unit}" if unit == "B" else f"{amount:.1f} {unit}"
        amount /= 1000
    return f"{num_bytes} B"


def _is_port_open(host: str, port: int, timeout: float = 0.15) -> bool:
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as sock:
        sock.settimeout(timeout)
        try:
            return sock.connect_ex((host, port)) == 0
        except OSError:
            return False


def _read_all_from_fd(fd: int) -> bytes:
    size = os.fstat(fd).st_size
    if size <= 0:
        return b""
    chunks: list[bytes] = []
    offset = 0
    while offset < size:
        block = os.pread(fd, min(1024 * 1024, size - offset), offset)
        if not block:
            break
        chunks.append(block)
        offset += len(block)
    return b"".join(chunks)


def _inline_gltf_buffers(data: bytes, source_dir: Path) -> bytes:
    """Make local glTF buffers available when the viewer receives only the model bytes."""
    try:
        document = json.loads(data)
    except (ValueError, RecursionError):
        return data
    buffers = document.get("buffers") if isinstance(document, dict) else None
    if not isinstance(buffers, list):
        return data

    changed = False
    for buffer in buffers:
        uri = buffer.get("uri") if isinstance(buffer, dict) else None
        if not isinstance(uri, str) or not uri:
            continue
        try:
            location = urlsplit(uri)
            if location.scheme or location.netloc or not location.path:
                continue
            relative_path = Path(unquote(location.path))
            if relative_path.is_absolute():
                continue
            sidecar = (source_dir / relative_path).resolve()
            if not sidecar.is_relative_to(source_dir) or not sidecar.is_file():
                continue
            content = b64encode(sidecar.read_bytes()).decode("ascii")
        except (OSError, ValueError, RuntimeError):
            continue
        buffer["uri"] = f"data:application/octet-stream;base64,{content}"
        changed = True

    return json.dumps(document, separators=(",", ":")).encode("utf-8") if changed else data


class _CleanUrlStaticHandler(SimpleHTTPRequestHandler):
    """Serve Next.js static export (`out/`) with Firebase-style cleanUrls."""

    def end_headers(self) -> None:
        self.send_header("Content-Security-Policy", "frame-ancestors *;")
        asset = urlparse(self.path).path
        if self._static_cacheable and asset.startswith("/_next/static/"):
            self.send_header("Cache-Control", "public, max-age=31536000, immutable")
        else:
            self.send_header("Cache-Control", "no-store")
        super().end_headers()

    def send_response(self, code: int, message: str | None = None) -> None:
        self._static_cacheable = code in (HTTPStatus.OK, HTTPStatus.NOT_MODIFIED)
        super().send_response(code, message)

    def translate_path(self, path: str) -> str:
        raw_path = urlparse(path).path
        rel = raw_path.lstrip("/")
        base = Path(self.directory or ".")
        candidate = (base / rel).resolve()
        try:
            candidate.relative_to(base.resolve())
        except ValueError:
            return str(base / "__invalid__")

        if candidate.is_file():
            return str(candidate)
        if not rel:
            index = base / "index.html"
            if index.is_file():
                return str(index)
        html_candidate = base / f"{rel.rstrip('/')}.html"
        if html_candidate.is_file():
            return str(html_candidate)
        nested_index = base / rel.rstrip("/") / "index.html"
        if nested_index.is_file():
            return str(nested_index)
        return str(candidate)

    def guess_type(self, path: str) -> str:
        mime, _ = mimetypes.guess_type(path)
        if mime:
            return mime
        if path.endswith(".wasm"):
            return "application/wasm"
        return "application/octet-stream"

    def log_message(self, format: str, *args: object) -> None:  # noqa: A002
        return


class _StaticHTTPServer(ThreadingHTTPServer):
    request_queue_size = 64


class StaticAppServer:
    """Serve the built Imaginy `out/` folder from loopback root `/`."""

    def __init__(self, static_dir: Path) -> None:
        self.static_dir = static_dir.resolve()
        handler = partial(_CleanUrlStaticHandler, directory=str(self.static_dir))
        try:
            self._httpd = _StaticHTTPServer(("127.0.0.1", 41735), handler)
        except OSError:
            self._httpd = _StaticHTTPServer(("127.0.0.1", 0), handler)
        self._thread = Thread(
            target=self._httpd.serve_forever,
            name="imaginy-static-server",
            daemon=True,
        )
        self._thread.start()

    @property
    def port(self) -> int:
        return int(self._httpd.server_address[1])

    @property
    def embed_url(self) -> str:
        return f"http://127.0.0.1:{self.port}/3dworld/embed/preview"

    def stop(self) -> None:
        self._httpd.shutdown()
        self._httpd.server_close()


@dataclass
class _HostedFileState:
    path: Path | None
    fd: int | None = None
    display_name: str = ""
    version: int = 0


def _build_host_html(
    *,
    embed_url: str,
    token: str,
    initial_name: str,
    initial_size: int,
) -> str:
    escaped_url = html.escape(embed_url, quote=True)
    escaped_name = html.escape(initial_name or "No file selected")
    escaped_size = html.escape(
        _format_bytes(initial_size) if initial_name else "Drop or open a 3D / scene file"
    )

    return f"""<!DOCTYPE html>
<html lang="en">
<head>
<meta charset="utf-8" />
<meta name="viewport" content="width=device-width, initial-scale=1" />
<title>Imaginy 3D Preview</title>
<style>
  :root {{
    color-scheme: dark;
    --bg: #111620;
    --bar: #171d29;
    --border: rgba(255, 255, 255, 0.1);
    --text: #eef2f8;
    --muted: #93a4bc;
    --accent: #3b82f6;
    --btn: #232c3d;
    --btn-hover: #2d384d;
  }}
  * {{ box-sizing: border-box; }}
  html, body {{
    margin: 0;
    padding: 0;
    width: 100%;
    height: 100%;
    overflow: hidden;
    background: var(--bg);
    color: var(--text);
    font-family: -apple-system, BlinkMacSystemFont, "Segoe UI", Roboto, sans-serif;
  }}
  .shell {{
    display: flex;
    flex-direction: column;
    width: 100%;
    height: 100%;
  }}
  .toolbar {{
    display: flex;
    align-items: center;
    justify-content: space-between;
    gap: 12px;
    height: 44px;
    padding: 0 12px;
    background: var(--bar);
    border-bottom: 1px solid var(--border);
    flex: 0 0 auto;
    user-select: none;
  }}
  .meta {{
    display: flex;
    align-items: center;
    gap: 10px;
    min-width: 0;
  }}
  .brand {{
    font-size: 12px;
    font-weight: 700;
    letter-spacing: 0.02em;
    color: #93c5fd;
    padding: 3px 8px;
    border-radius: 6px;
    background: rgba(59, 130, 246, 0.14);
    border: 1px solid rgba(96, 165, 250, 0.25);
    flex: 0 0 auto;
  }}
  .filename {{
    font-size: 13px;
    font-weight: 600;
    white-space: nowrap;
    overflow: hidden;
    text-overflow: ellipsis;
  }}
  .details {{
    font-size: 12px;
    color: var(--muted);
    white-space: nowrap;
    flex: 0 0 auto;
  }}
  .status-pill {{
    font-size: 11px;
    font-weight: 600;
    padding: 3px 8px;
    border-radius: 999px;
    background: rgba(255, 255, 255, 0.08);
    color: var(--muted);
    flex: 0 0 auto;
  }}
  .status-pill[data-state="ready"] {{
    background: rgba(34, 197, 94, 0.16);
    color: #86efac;
  }}
  .status-pill[data-state="error"] {{
    background: rgba(239, 68, 68, 0.18);
    color: #fca5a5;
  }}
  .actions {{
    display: flex;
    align-items: center;
    gap: 8px;
    flex: 0 0 auto;
  }}
  button {{
    appearance: none;
    border: 1px solid var(--border);
    background: var(--btn);
    color: var(--text);
    font-size: 12px;
    font-weight: 500;
    padding: 6px 10px;
    border-radius: 7px;
    cursor: pointer;
  }}
  button:hover {{
    background: var(--btn-hover);
  }}
  button:disabled {{
    opacity: 0.45;
    cursor: default;
  }}
  .frame-wrap {{
    position: relative;
    flex: 1 1 auto;
    min-height: 0;
  }}
  iframe {{
    display: block;
    width: 100%;
    height: 100%;
    border: 0;
    background: var(--bg);
  }}
  .host-error {{
    position: absolute;
    inset: 0;
    display: grid;
    place-items: center;
    padding: 12px;
    text-align: center;
    background: var(--bg);
    color: var(--text);
    font-size: 13px;
  }}
  .host-error[hidden] {{
    display: none;
  }}
</style>
</head>
<body>
<div class="shell">
  <header class="toolbar">
    <div class="meta">
      <span class="brand">Imaginy 3D</span>
      <span id="file-name" class="filename">{escaped_name}</span>
      <span id="file-details" class="details">{escaped_size}</span>
      <span id="status-pill" class="status-pill" data-state="loading">Connecting…</span>
    </div>
    <div class="actions">
      <button id="open-btn" type="button">Open File…</button>
      <button id="reveal-btn" type="button"{" disabled" if not initial_name else ""}>Reveal in Finder</button>
    </div>
  </header>
  <div class="frame-wrap">
    <iframe
      id="imaginy-frame"
      data-src="{escaped_url}"
      allow="fullscreen; xr-spatial-tracking"
      allowfullscreen
      title="Imaginy 3D Preview"
    ></iframe>
    <div id="host-error" class="host-error" role="alert" hidden></div>
  </div>
</div>
<script>
(() => {{
  const TOKEN = {json.dumps(token)};
  const frame = document.getElementById("imaginy-frame");
  const TARGET_ORIGIN = new URL(frame.dataset.src, location.href).origin;
  const fileNameEl = document.getElementById("file-name");
  const fileDetailsEl = document.getElementById("file-details");
  const statusPill = document.getElementById("status-pill");
  const hostError = document.getElementById("host-error");
  const openBtn = document.getElementById("open-btn");
  const revealBtn = document.getElementById("reveal-btn");

  let frameReady = false;
  let requestCounter = 0;
  let activePushSeq = 0;
  let activeFetchController = null;

  function formatSize(bytes) {{
    let amount = Number(bytes) || 0;
    const units = ["B", "KB", "MB", "GB"];
    for (const unit of units) {{
      if (amount < 1000 || unit === "GB") {{
        return unit === "B" ? `${{Math.round(amount)}} B` : `${{amount.toFixed(1)}} ${{unit}}`;
      }}
      amount /= 1000;
    }}
    return `${{bytes}} B`;
  }}

  function setStatus(state, text) {{
    statusPill.dataset.state = state;
    statusPill.textContent = text;
  }}

  function showHostError(message) {{
    setStatus("error", message);
    hostError.textContent = message;
    hostError.hidden = false;
  }}

  function clearCurrentFile() {{
    activePushSeq += 1;
    if (activeFetchController) {{
      try {{ activeFetchController.abort(); }} catch (_e) {{}}
      activeFetchController = null;
    }}
    hostError.hidden = true;
    fileNameEl.textContent = "No file selected";
    fileDetailsEl.textContent = "Drop or open a 3D / scene file";
    revealBtn.disabled = true;
    setStatus("idle", "Ready");
    if (frameReady && frame.contentWindow) {{
      try {{
        frame.contentWindow.postMessage({{ type: "imaginy:preview-clear" }}, TARGET_ORIGIN);
      }} catch (_e) {{}}
    }}
  }}

  async function pushCurrentFile() {{
    if (!frameReady || !frame.contentWindow) return;
    hostError.hidden = true;
    const seq = ++activePushSeq;
    if (activeFetchController) {{
      try {{ activeFetchController.abort(); }} catch (_e) {{}}
      activeFetchController = null;
    }}
    const controller = new AbortController();
    activeFetchController = controller;
    try {{
      const metaRes = await fetch(`/api/meta?token=${{encodeURIComponent(TOKEN)}}`, {{
        cache: "no-store",
        signal: controller.signal,
      }});
      if (seq !== activePushSeq) return;
      if (!metaRes.ok) {{
        showHostError("Couldn’t read the selected file.");
        return;
      }}
      const meta = await metaRes.json();
      if (seq !== activePushSeq) return;
      if (!meta.hasFile) {{
        clearCurrentFile();
        return;
      }}
      fileNameEl.textContent = meta.fileName;
      fileDetailsEl.textContent = formatSize(meta.size);
      revealBtn.disabled = !meta.canReveal;

      // Drop previous scene objects immediately before streaming the new file
      try {{
        frame.contentWindow.postMessage({{ type: "imaginy:preview-clear" }}, TARGET_ORIGIN);
      }} catch (_e) {{}}

      setStatus("loading", "Loading…");
      const fileRes = await fetch(`/api/file?token=${{encodeURIComponent(TOKEN)}}&v=${{meta.version}}`, {{
        cache: "no-store",
        signal: controller.signal,
      }});
      if (seq !== activePushSeq) return;
      if (!fileRes.ok) {{
        showHostError("Couldn’t read the selected file.");
        return;
      }}
      const buffer = await fileRes.arrayBuffer();
      if (seq !== activePushSeq) return;
      const requestId = `req-${{++requestCounter}}`;
      frame.contentWindow.postMessage(
        {{
          type: "imaginy:preview-load",
          requestId,
          fileName: meta.fileName.replace(/[.]blend1$/i, ".blend"),
          mimeType: meta.mimeType,
          buffer,
        }},
        TARGET_ORIGIN,
        [buffer],
      );
    }} catch (err) {{
      if (err && err.name === "AbortError") return;
      if (seq === activePushSeq) showHostError("Couldn’t send the file to Imaginy.");
    }} finally {{
      if (activeFetchController === controller) {{
        activeFetchController = null;
      }}
    }}
  }}

  window.__imaginyLoadCurrentFile = pushCurrentFile;
  window.__imaginyClearFile = () => clearCurrentFile();

  window.addEventListener("message", (event) => {{
    if (event.source !== frame.contentWindow || event.origin !== TARGET_ORIGIN) return;
    const data = event.data;
    if (!data || typeof data !== "object") return;
    if (data.type === "imaginy:preview-ready") {{
      if (frameReady) return;
      frameReady = true;
      clearTimeout(startupTimeout);
      void pushCurrentFile();
    }} else if (data.type === "imaginy:preview-status") {{
      if (data.status === "loading") {{
        setStatus("loading", "Loading…");
      }} else if (data.status === "ready") {{
        setStatus("ready", "Ready");
      }} else if (data.status === "error") {{
        setStatus("error", data.message ? String(data.message).slice(0, 48) : "Preview error");
      }} else if (data.status === "idle") {{
        setStatus("idle", "Ready");
      }}
    }}
  }});

  // An iframe load event can fire before the viewer installs its message listener.
  const startupTimeout = setTimeout(() => {{
    if (!frameReady) showHostError("Imaginy 3D Preview couldn’t start.");
  }}, 20000);
  frame.src = frame.dataset.src;

  openBtn.addEventListener("click", () => {{
    window.pywebview?.api?.pick_file?.();
  }});
  revealBtn.addEventListener("click", () => {{
    window.pywebview?.api?.reveal_in_finder?.();
  }});
  window.addEventListener("keydown", (event) => {{
    if (event.key === "Escape") {{
      window.pywebview?.api?.close_window?.();
    }}
  }});
}})();
</script>
</body>
</html>
"""


class PreviewHostServer:
    """Loopback HTTP server hosting the iframe wrapper and pinned file bytes."""

    def __init__(
        self,
        embed_url: str,
        file_path: Path | None = None,
        *,
        file_fd: int | None = None,
        file_name: str | None = None,
    ) -> None:
        self.embed_url = embed_url
        self.token = secrets.token_urlsafe(24)
        self._lock = Lock()
        resolved_path = file_path.resolve() if file_path else None
        display = file_name or (resolved_path.name if resolved_path else "")
        has_initial = file_fd is not None or resolved_path is not None
        self._state = _HostedFileState(
            path=resolved_path,
            fd=file_fd,
            display_name=display,
            version=1 if has_initial else 0,
        )

        parent = self

        class _Handler(SimpleHTTPRequestHandler):
            def _check_token(self, query: dict[str, list[str]]) -> bool:
                supplied = (query.get("token") or [""])[0]
                return secrets.compare_digest(supplied, parent.token)

            def _state_info(self) -> tuple[bool, str, str, int, bool, int]:
                snap = parent.snapshot()
                if snap.fd is not None:
                    try:
                        size = os.fstat(snap.fd).st_size
                    except OSError:
                        return False, "", "", 0, False, snap.version
                    name = snap.display_name or (snap.path.name if snap.path else "model")
                    mime = guess_mime_type(Path(name))
                    return True, name, mime, size, bool(snap.path), snap.version
                if snap.path and snap.path.is_file():
                    name = snap.display_name or snap.path.name
                    return True, name, guess_mime_type(snap.path), snap.path.stat().st_size, True, snap.version
                return False, "", "", 0, False, snap.version

            def do_GET(self) -> None:  # noqa: N802
                parsed = urlparse(self.path)
                query = parse_qs(parsed.query)

                if parsed.path == "/":
                    has_file, name, _mime, size, _can_reveal, _ver = self._state_info()
                    body = _build_host_html(
                        embed_url=parent.embed_url,
                        token=parent.token,
                        initial_name=name if has_file else "",
                        initial_size=size if has_file else 0,
                    ).encode("utf-8")
                    self.send_response(HTTPStatus.OK)
                    self.send_header("Content-Type", "text/html; charset=utf-8")
                    self.send_header("Content-Length", str(len(body)))
                    self.send_header("Cache-Control", "no-store")
                    self.end_headers()
                    self.wfile.write(body)
                    return

                if parsed.path == "/api/meta":
                    if not self._check_token(query):
                        self.send_error(HTTPStatus.FORBIDDEN, "Invalid token")
                        return
                    has_file, name, mime, size, can_reveal, version = self._state_info()
                    payload = {
                        "hasFile": has_file,
                        "fileName": name,
                        "mimeType": mime,
                        "size": size,
                        "canReveal": can_reveal,
                        "version": version,
                        "embedUrl": parent.embed_url,
                    }
                    encoded = json.dumps(payload).encode("utf-8")
                    self.send_response(HTTPStatus.OK)
                    self.send_header("Content-Type", "application/json; charset=utf-8")
                    self.send_header("Content-Length", str(len(encoded)))
                    self.send_header("Cache-Control", "no-store")
                    self.end_headers()
                    self.wfile.write(encoded)
                    return

                if parsed.path == "/api/file":
                    if not self._check_token(query):
                        self.send_error(HTTPStatus.FORBIDDEN, "Invalid token")
                        return
                    snap = parent.snapshot()
                    try:
                        if snap.fd is not None:
                            data = _read_all_from_fd(snap.fd)
                            name = snap.display_name or (snap.path.name if snap.path else "model")
                            mime = guess_mime_type(Path(name))
                        elif snap.path and snap.path.is_file():
                            data = snap.path.read_bytes()
                            name = snap.display_name or snap.path.name
                            mime = guess_mime_type(snap.path)
                        else:
                            self.send_error(HTTPStatus.NOT_FOUND, "No file loaded")
                            return
                        if mime == "model/gltf+json" and snap.path is not None:
                            data = _inline_gltf_buffers(data, snap.path.parent)
                    except OSError as exc:
                        self.send_error(HTTPStatus.INTERNAL_SERVER_ERROR, str(exc))
                        return
                    self.send_response(HTTPStatus.OK)
                    self.send_header("Content-Type", mime)
                    self.send_header("Content-Length", str(len(data)))
                    self.send_header(
                        "Content-Disposition",
                        f"inline; filename*=UTF-8''{quote(name)}",
                    )
                    self.send_header("Cache-Control", "no-store")
                    self.end_headers()
                    self.wfile.write(data)
                    return

                self.send_error(HTTPStatus.NOT_FOUND, "Not found")

            def log_message(self, format: str, *args: object) -> None:  # noqa: A002
                return

        self._httpd = ThreadingHTTPServer(("127.0.0.1", 0), _Handler)
        self._thread = Thread(
            target=self._httpd.serve_forever,
            kwargs={"poll_interval": 0.05},
            name="imaginy-preview-host",
            daemon=True,
        )
        self._thread.start()

    @property
    def port(self) -> int:
        return int(self._httpd.server_address[1])

    @property
    def url(self) -> str:
        return f"http://127.0.0.1:{self.port}/"

    def snapshot(self) -> _HostedFileState:
        with self._lock:
            return _HostedFileState(
                path=self._state.path,
                fd=self._state.fd,
                display_name=self._state.display_name,
                version=self._state.version,
            )

    def _close_fd_locked(self) -> None:
        if self._state.fd is not None:
            try:
                os.close(self._state.fd)
            except OSError:
                pass
            self._state.fd = None

    def set_file(self, file_path: Path) -> None:
        with self._lock:
            self._close_fd_locked()
            resolved = file_path.resolve()
            self._state = _HostedFileState(
                path=resolved,
                fd=None,
                display_name=resolved.name,
                version=self._state.version + 1,
            )

    def clear_file(self) -> None:
        with self._lock:
            self._close_fd_locked()
            self._state = _HostedFileState(
                path=None,
                fd=None,
                display_name="",
                version=self._state.version + 1,
            )

    def stop(self) -> None:
        self._httpd.shutdown()
        self._httpd.server_close()
        with self._lock:
            self._close_fd_locked()


def _append_preview_query(base_url: str, *, controls: bool) -> str:
    sep = "&" if "?" in base_url else "?"
    if controls:
        return base_url
    return f"{base_url}{sep}controls=0"


def resolve_embed_url(
    *,
    explicit_url: str | None = None,
    remote: bool = False,
    prefer_dev: bool = False,
    static_dir: Path | None = None,
    fallback_static_dir: Path | None = None,
    controls: bool = True,
) -> tuple[str, StaticAppServer | None]:
    """Resolve the Imaginy `/3dworld/embed/preview` URL and optional static server.

    Prefers the pre-built minified Next.js static export (`out/`) over `next dev`
    so preview windows boot in ~250ms instead of waiting on dev webpack bundles.
    """
    if explicit_url:
        return _append_preview_query(explicit_url, controls=controls), None

    if remote:
        return _append_preview_query(DEFAULT_REMOTE_EMBED_URL, controls=controls), None

    if prefer_dev and _is_port_open("127.0.0.1", 3000):
        return _append_preview_query(LOCAL_DEV_EMBED_URL, controls=controls), None

    for candidate_dir in (
        static_dir,
        fallback_static_dir,
        Path(__file__).resolve().parents[2] / "out",
    ):
        if candidate_dir is not None and (candidate_dir / "3dworld" / "embed" / "preview.html").is_file():
            static_server = StaticAppServer(candidate_dir)
            return _append_preview_query(static_server.embed_url, controls=controls), static_server

    if _is_port_open("127.0.0.1", 3000):
        return _append_preview_query(LOCAL_DEV_EMBED_URL, controls=controls), None

    return _append_preview_query(DEFAULT_REMOTE_EMBED_URL, controls=controls), None
