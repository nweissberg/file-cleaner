"""Top-notch embedded Chromium Web Browser for File Cleaner's Preview Panel.

Powered by PySide6 QtWebEngine (Chromium Blink + V8) with:
- Multi-tab Chrome-style interface with live favicons, audio mute toggles, and target="_blank" tab routing
- Smart Omnibox (URLs, localhost, local file paths, search queries, history/bookmark autocomplete)
- Persistent Chromium profile (cookies, localStorage, IndexedDB, cache) with clean Chrome User-Agent
- Native local HTML file rendering & drag-and-drop (.html, .htm, .xhtml, .mhtml, .svg, .pdf)
- Inline Chrome-style Find-in-Page bar, Zoom controls, Permission infobar, and Download shelf
- Docked Chromium DevTools inspector (⌥⌘I)
- Native-themed Start / New Tab page with persistent bookmarks
"""

from __future__ import annotations

import html as html_lib
import json
import os
from pathlib import Path
import re
import subprocess
import sys
from tempfile import TemporaryDirectory
import time
from urllib.parse import quote_plus, urlsplit, urlunsplit

from PySide6.QtCore import (
    QByteArray,
    QDataStream,
    QEasingCurve,
    QEvent,
    QIODevice,
    QPoint,
    QPointF,
    QProcess,
    QSize,
    QSignalBlocker,
    QStringListModel,
    Qt,
    QTimer,
    QUrl,
    QVariantAnimation,
)
from PySide6.QtGui import QAction, QColor, QIcon, QKeySequence, QMouseEvent, QPixmap, QShortcut, QWheelEvent
from PySide6.QtNetwork import QNetworkAccessManager, QNetworkReply, QNetworkRequest
from PySide6.QtWidgets import (
    QApplication,
    QCompleter,
    QFileDialog,
    QFrame,
    QHBoxLayout,
    QLabel,
    QLineEdit,
    QMenu,
    QMessageBox,
    QProgressBar,
    QPushButton,
    QScrollArea,
    QSizePolicy,
    QSplitter,
    QStackedWidget,
    QVBoxLayout,
    QWidget,
)
from ui_widgets import (
    ResponsiveBarController, ResponsiveButton, SplitResizeSplitter, WorkspaceTabBar,
    make_ui_icon, tab_scroll_pixels, workspace_tab_styles,
)
from element_picker import ElementPicker
from browser_pip import AUDIO_MIXER_INJECT_JS, BrowserPiPWindow
from totp_manager import TOTPAuthenticatorDialog, TOTPVault
from chrome_sync import (
    ChromeConnectDialog,
    ChromeSyncWorker,
    apply_cookies_to_profile,
    discover_chrome_profiles,
    format_last_sync,
    registrable_domain,
)

try:
    from PySide6.QtWebEngineWidgets import QWebEngineView
    from PySide6.QtWebEngineCore import (
        QWebEngineDownloadRequest,
        QWebEnginePage,
        QWebEngineProfile,
        QWebEngineScript,
        QWebEngineSettings,
        qWebEngineChromiumVersion,
    )
    try:
        from PySide6.QtWebEngineCore import QWebEnginePermission
    except ImportError:
        QWebEnginePermission = None
except ImportError:
    QWebEngineView = None
    QWebEngineDownloadRequest = None
    QWebEnginePage = None
    QWebEngineProfile = None
    QWebEngineScript = None
    QWebEngineSettings = None
    QWebEnginePermission = None
    qWebEngineChromiumVersion = None

from scan_cache import APP_ID, read_json, write_json
from platform_utils import (
    open_path as _platform_open_path,
    open_url as _platform_open_url,
)
from browser_mcp_bridge import (
    AICursorOverlay,
    BrowserControlManager,
    TELEMETRY_INJECT_JS,
    TabTelemetry,
)
from pointer_lock import (
    handle_pointer_lock_console,
    install_pointer_lock_script,
    pointer_lock_controller,
)
try:
    from notification_center import NOTIFICATION_BRIDGE_INJECT_JS, NotificationAction
except ImportError:
    NOTIFICATION_BRIDGE_INJECT_JS = ""
    NotificationAction = None
try:
    from whatsapp_location import LocationDialog, WHATSAPP_LIVE_LOCATION_INJECT_JS
except ImportError:
    LocationDialog = None
    WHATSAPP_LIVE_LOCATION_INJECT_JS = ""
try:
    from whatsapp_video import PREVIEW_FILENAME, WHATSAPP_VIDEO_INJECT_JS, WhatsAppVideoDialog
except ImportError:
    WhatsAppVideoDialog = None
    WHATSAPP_VIDEO_INJECT_JS = ""
try:
    from imaginy_print_bot import (
        IMAGINY_PRINT_BOT_BRIDGE_INJECT_JS,
        PRINT_BOT_FOCUS_WA_SIGNAL,
        PRINT_BOT_TERMINAL_PREFIX,
        is_authorized_print_admin_url,
    )
except ImportError:
    IMAGINY_PRINT_BOT_BRIDGE_INJECT_JS = ""
    PRINT_BOT_FOCUS_WA_SIGNAL = "__FC_PRINT_BOT_FOCUS_WA__"
    PRINT_BOT_TERMINAL_PREFIX = "__FC_PRINT_BOT_TERMINAL__"
    is_authorized_print_admin_url = None


HTML_WEB_EXTENSIONS = frozenset({".html", ".htm", ".xhtml", ".mhtml", ".mht"})
IMAGE_WEB_EXTENSIONS = frozenset({
    ".png", ".jpg", ".jpeg", ".gif", ".webp", ".bmp", ".ico", ".avif", ".apng", ".svg", ".tif", ".tiff",
})
MEDIA_WEB_EXTENSIONS = frozenset({".mp4", ".webm", ".ogg", ".mp3", ".wav", ".m4a"})
BROWSABLE_FILE_EXTENSIONS = HTML_WEB_EXTENSIONS | IMAGE_WEB_EXTENSIONS | MEDIA_WEB_EXTENSIONS | frozenset({".pdf", ".xml"})

_NEWTAB_URL = "about:blank"
_NEWTAB_MARKER = "imaginy:newtab"
_DEFAULT_BOOKMARKS = [
    {"title": "Localhost :3000", "url": "http://localhost:3000"},
]

_DOMAIN_RE = re.compile(
    r"^(?:[a-zA-Z0-9-]+\.)+[a-zA-Z]{2,63}(?::\d{1,5})?(?:[/?#].*)?$"
)
_IPV4_RE = re.compile(
    r"^(?:\d{1,3}\.){3}\d{1,3}(?::\d{1,5})?(?:[/?#].*)?$"
)
_LOCALHOST_RE = re.compile(
    r"^(?:localhost|\[::1\])(?::\d{1,5})?(?:[/?#].*)?$", re.IGNORECASE
)


def chromium_version_string() -> str:
    if qWebEngineChromiumVersion is not None:
        try:
            ver = qWebEngineChromiumVersion()
            if ver:
                return str(ver)
        except Exception:
            pass
    return "Chromium"


def normalize_address(raw_text: str) -> QUrl | None:
    """Convert Omnibox input (URL, localhost, local file path, or search terms) to a QUrl."""
    text = (raw_text or "").strip()
    if not text:
        return None

    low = text.lower()
    if low in ("about:newtab", "chrome://newtab", "newtab"):
        return None

    if low.startswith(("http://", "https://", "file://", "data:", "about:", "view-source:")):
        return QUrl(text)

    # Local filesystem path (absolute or ~)
    if text.startswith(("/", "~/", "~")):
        candidate = Path(text).expanduser()
        if candidate.exists():
            return QUrl.fromLocalFile(str(candidate.resolve()))

    if " " not in text:
        if _LOCALHOST_RE.match(text) or _IPV4_RE.match(text):
            return QUrl(f"http://{text}")
        if _DOMAIN_RE.match(text):
            return QUrl(f"https://{text}")

    # Fallback: Google search just like Chrome's Omnibox
    return QUrl(f"https://www.google.com/search?q={quote_plus(text)}")


def _browser_support_dir() -> Path:
    base = Path.home() / "Library" / "Application Support" / "File Cleaner"
    base.mkdir(parents=True, exist_ok=True)
    return base


def _configure_chromium_profile(profile: "QWebEngineProfile") -> None:
    """Configure a persistent, Chrome-compatible Chromium profile."""
    profile_dir = _browser_support_dir() / "ChromiumProfile"
    cache_dir = profile_dir / "Cache"
    storage_dir = profile_dir / "Storage"
    cache_dir.mkdir(parents=True, exist_ok=True)
    storage_dir.mkdir(parents=True, exist_ok=True)

    profile.setCachePath(str(cache_dir))
    profile.setPersistentStoragePath(str(storage_dir))
    if hasattr(profile, "setHttpCacheType"):
        profile.setHttpCacheType(QWebEngineProfile.HttpCacheType.DiskHttpCache)
    if hasattr(profile, "setPersistentCookiesPolicy"):
        profile.setPersistentCookiesPolicy(
            QWebEngineProfile.PersistentCookiesPolicy.AllowPersistentCookies
        )

    # Strip the QtWebEngine token so strict web apps treat this identically to desktop Chrome
    ua = profile.httpUserAgent() or ""
    clean_ua = re.sub(r"\s*QtWebEngine/\S+", "", ua).strip()
    if clean_ua:
        profile.setHttpUserAgent(clean_ua)

    settings = profile.settings()
    if settings is not None and QWebEngineSettings is not None:
        _apply_browser_settings(settings)

    # Install lightweight DevTools network/error telemetry script on every tab at DocumentCreation
    if QWebEngineScript is not None and hasattr(profile, "scripts"):
        try:
            scripts = profile.scripts()
            if not scripts.find("file_cleaner_mcp_telemetry"):
                script = QWebEngineScript()
                script.setName("file_cleaner_mcp_telemetry")
                script.setSourceCode(TELEMETRY_INJECT_JS)
                script.setInjectionPoint(QWebEngineScript.InjectionPoint.DocumentCreation)
                script.setWorldId(QWebEngineScript.ScriptWorldId.MainWorld)
                script.setRunsOnSubFrames(False)
                scripts.insert(script)
            if not scripts.find("file_cleaner_pip_audio_mixer"):
                mixer = QWebEngineScript()
                mixer.setName("file_cleaner_pip_audio_mixer")
                mixer.setSourceCode(AUDIO_MIXER_INJECT_JS)
                mixer.setInjectionPoint(QWebEngineScript.InjectionPoint.DocumentCreation)
                mixer.setWorldId(QWebEngineScript.ScriptWorldId.MainWorld)
                mixer.setRunsOnSubFrames(True)
                scripts.insert(mixer)
            if NOTIFICATION_BRIDGE_INJECT_JS and not scripts.find("file_cleaner_notification_bridge"):
                notif_script = QWebEngineScript()
                notif_script.setName("file_cleaner_notification_bridge")
                notif_script.setSourceCode(NOTIFICATION_BRIDGE_INJECT_JS)
                notif_script.setInjectionPoint(QWebEngineScript.InjectionPoint.DocumentCreation)
                notif_script.setWorldId(QWebEngineScript.ScriptWorldId.MainWorld)
                notif_script.setRunsOnSubFrames(True)
                scripts.insert(notif_script)
            if WHATSAPP_LIVE_LOCATION_INJECT_JS and not scripts.find("file_cleaner_whatsapp_live_location"):
                wa_loc_script = QWebEngineScript()
                wa_loc_script.setName("file_cleaner_whatsapp_live_location")
                wa_loc_script.setSourceCode(WHATSAPP_LIVE_LOCATION_INJECT_JS)
                wa_loc_script.setInjectionPoint(QWebEngineScript.InjectionPoint.DocumentCreation)
                wa_loc_script.setWorldId(QWebEngineScript.ScriptWorldId.MainWorld)
                wa_loc_script.setRunsOnSubFrames(False)
                scripts.insert(wa_loc_script)
            if WHATSAPP_VIDEO_INJECT_JS and not scripts.find("file_cleaner_whatsapp_video"):
                wa_video_script = QWebEngineScript()
                wa_video_script.setName("file_cleaner_whatsapp_video")
                wa_video_script.setSourceCode(WHATSAPP_VIDEO_INJECT_JS)
                wa_video_script.setInjectionPoint(QWebEngineScript.InjectionPoint.DocumentCreation)
                wa_video_script.setWorldId(QWebEngineScript.ScriptWorldId.MainWorld)
                wa_video_script.setRunsOnSubFrames(False)
                scripts.insert(wa_video_script)
            if IMAGINY_PRINT_BOT_BRIDGE_INJECT_JS and not scripts.find("file_cleaner_imaginy_print_bot"):
                bot_script = QWebEngineScript()
                bot_script.setName("file_cleaner_imaginy_print_bot")
                bot_script.setSourceCode(IMAGINY_PRINT_BOT_BRIDGE_INJECT_JS)
                bot_script.setInjectionPoint(QWebEngineScript.InjectionPoint.DocumentCreation)
                bot_script.setWorldId(QWebEngineScript.ScriptWorldId.MainWorld)
                bot_script.setRunsOnSubFrames(False)
                scripts.insert(bot_script)
            install_pointer_lock_script(scripts)
        except Exception:
            pass


def _apply_browser_settings(settings) -> None:
    attr = QWebEngineSettings.WebAttribute
    enabled = (
        "JavascriptEnabled",
        "JavascriptCanOpenWindows",
        "JavascriptCanAccessClipboard",
        "JavascriptCanPaste",
        "LocalStorageEnabled",
        "AutoLoadIconsForPage",
        "TouchIconsEnabled",
        "LocalContentCanAccessFileUrls",
        "LocalContentCanAccessRemoteUrls",
        "WebGLEnabled",
        "Accelerated2dCanvasEnabled",
        "FullScreenSupportEnabled",
        "PluginsEnabled",
        "PdfViewerEnabled",
        "ScrollAnimatorEnabled",
        "FocusOnNavigationEnabled",
        "AllowWindowActivationFromJavaScript",
        "DnsPrefetchEnabled",
        "ScreenCaptureEnabled",
        "AllowRunningInsecureContent",
        "HyperlinkAuditingEnabled",
        "NavigateOnDropEnabled",
        "SpatialNavigationEnabled",
    )
    for name in enabled:
        if name == "SpatialNavigationEnabled":
            continue
        enum_val = getattr(attr, name, None)
        if enum_val is not None:
            try:
                settings.setAttribute(enum_val, True)
            except Exception:
                pass
    # Allow media playback on user click / standard web playback
    playback = getattr(attr, "PlaybackRequiresUserGesture", None)
    if playback is not None:
        try:
            settings.setAttribute(playback, False)
        except Exception:
            pass
    autoplay_audio = getattr(attr, "AutoLoadImages", None)
    if autoplay_audio is not None:
        try:
            settings.setAttribute(autoplay_audio, True)
        except Exception:
            pass


def _build_newtab_html(colors: dict, dark_mode: bool, bookmarks: list[dict], version: str) -> str:
    bg = colors["window"]
    surface = colors["surface"]
    alt = colors["alternate"]
    line = colors["line"]
    text = colors["text"]
    muted = colors["muted"]
    accent = colors["accent"]
    accent_hover = colors["accent_hover"]

    cards = []
    for bm in bookmarks[:12]:
        title = html_lib.escape(str(bm.get("title") or bm.get("url") or "Link"))
        url = str(bm.get("url") or "")
        safe_url = html_lib.escape(url, quote=True)
        host = url.replace("https://", "").replace("http://", "").split("/")[0] or url
        initial = html_lib.escape((title.strip()[:1] or "W").upper())
        cards.append(
            f'<a class="card" href="{safe_url}">'
            f'  <div class="badge">{initial}</div>'
            f'  <div class="card-meta">'
            f'    <div class="card-title">{title}</div>'
            f'    <div class="card-host">{html_lib.escape(host)}</div>'
            f'  </div>'
            f'</a>'
        )
    cards_html = "\n".join(cards)

    return f"""<!DOCTYPE html>
<html lang="en">
<head>
<meta charset="utf-8" />
<meta name="viewport" content="width=device-width, initial-scale=1" />
<title>New Tab</title>
<style>
  :root {{
    color-scheme: {"dark" if dark_mode else "light"};
    --bg: {bg};
    --surface: {surface};
    --alt: {alt};
    --line: {line};
    --text: {text};
    --muted: {muted};
    --accent: {accent};
    --accent-hover: {accent_hover};
  }}
  * {{ box-sizing: border-box; }}
  html, body {{
    margin: 0;
    padding: 0;
    min-height: 100%;
    background: var(--bg);
    color: var(--text);
    font-family: -apple-system, BlinkMacSystemFont, "SF Pro Text", "Segoe UI", Roboto, sans-serif;
    -webkit-font-smoothing: antialiased;
  }}
  .wrap {{
    max-width: 720px;
    margin: 0 auto;
    padding: 54px 24px 40px;
    display: flex;
    flex-direction: column;
    align-items: center;
    gap: 22px;
  }}
  .brand-row {{
    display: inline-flex;
    align-items: center;
    justify-content: center;
    flex-wrap: wrap;
    gap: 8px;
  }}
  .brand-pill {{
    display: inline-flex;
    align-items: center;
    gap: 8px;
    padding: 5px 12px;
    border-radius: 999px;
    background: var(--surface);
    border: 1px solid var(--line);
    color: var(--muted);
    font-size: 11px;
    font-weight: 600;
    letter-spacing: 0.02em;
  }}
  .update-btn {{
    display: inline-flex;
    align-items: center;
    gap: 6px;
    padding: 5px 12px;
    border-radius: 999px;
    background: var(--surface);
    border: 1px solid var(--line);
    color: var(--text);
    font-family: inherit;
    font-size: 11px;
    font-weight: 600;
    letter-spacing: 0.01em;
    cursor: pointer;
    transition: border-color 0.15s ease, background 0.15s ease, opacity 0.15s ease;
  }}
  .update-btn:hover:not(:disabled) {{
    border-color: var(--accent);
    background: var(--alt);
  }}
  .update-btn:disabled {{
    opacity: 0.6;
    cursor: default;
  }}
  .update-btn.primary {{
    background: var(--accent);
    border-color: var(--accent);
    color: #fff;
  }}
  .update-btn.primary:hover:not(:disabled) {{
    background: var(--accent-hover);
    border-color: var(--accent-hover);
  }}
  .update-status {{
    display: inline-flex;
    align-items: center;
    flex-wrap: wrap;
    justify-content: center;
    gap: 8px;
    padding: 6px 12px;
    border-radius: 10px;
    background: var(--surface);
    border: 1px solid var(--line);
    color: var(--muted);
    font-size: 11px;
    font-weight: 500;
    margin-top: -12px;
  }}
  .update-status[hidden] {{
    display: none;
  }}
  .update-status.ok {{
    border-color: color-mix(in srgb, #22c55e 45%, var(--line));
    color: var(--text);
  }}
  .update-status.avail {{
    border-color: color-mix(in srgb, var(--accent) 55%, var(--line));
    color: var(--text);
  }}
  .update-status.err {{
    border-color: color-mix(in srgb, #ef4444 45%, var(--line));
    color: var(--text);
  }}
  .dot {{
    width: 8px;
    height: 8px;
    border-radius: 50%;
    background: #22c55e;
  }}
  h1 {{
    margin: 0;
    font-size: 28px;
    font-weight: 700;
    letter-spacing: -0.02em;
    text-align: center;
  }}
  .search-form {{
    width: 100%;
    max-width: 560px;
    display: flex;
    gap: 8px;
    background: var(--surface);
    border: 1px solid var(--line);
    border-radius: 12px;
    padding: 6px 6px 6px 14px;
    transition: border-color 0.15s ease;
  }}
  .search-form:focus-within {{
    border-color: var(--accent);
  }}
  .search-input {{
    flex: 1;
    border: 0;
    outline: 0;
    background: transparent;
    color: var(--text);
    font-size: 14px;
    min-width: 0;
  }}
  .search-input::placeholder {{
    color: var(--muted);
  }}
  .go-btn {{
    border: 0;
    border-radius: 8px;
    padding: 8px 16px;
    background: var(--accent);
    color: #fff;
    font-size: 13px;
    font-weight: 600;
    cursor: pointer;
  }}
  .go-btn:hover {{
    background: var(--accent-hover);
  }}
  .section-label {{
    width: 100%;
    font-size: 11px;
    font-weight: 700;
    letter-spacing: 0.06em;
    text-transform: uppercase;
    color: var(--muted);
    margin-top: 8px;
  }}
  .grid {{
    width: 100%;
    display: grid;
    grid-template-columns: repeat(auto-fill, minmax(180px, 1fr));
    gap: 10px;
  }}
  .card {{
    display: flex;
    align-items: center;
    gap: 10px;
    padding: 11px 12px;
    border-radius: 10px;
    background: var(--surface);
    border: 1px solid var(--line);
    color: var(--text);
    text-decoration: none;
    transition: border-color 0.15s ease, background 0.15s ease;
    min-width: 0;
  }}
  .card:hover {{
    border-color: var(--accent);
    background: var(--alt);
  }}
  .badge {{
    width: 30px;
    height: 30px;
    border-radius: 8px;
    background: color-mix(in srgb, var(--accent) 18%, transparent);
    color: var(--accent);
    display: flex;
    align-items: center;
    justify-content: center;
    font-weight: 700;
    font-size: 13px;
    flex: 0 0 auto;
  }}
  .card-meta {{
    min-width: 0;
    flex: 1;
  }}
  .card-title {{
    font-size: 13px;
    font-weight: 600;
    white-space: nowrap;
    overflow: hidden;
    text-overflow: ellipsis;
  }}
  .card-host {{
    font-size: 11px;
    color: var(--muted);
    white-space: nowrap;
    overflow: hidden;
    text-overflow: ellipsis;
  }}
  .hint {{
    margin-top: 8px;
    font-size: 12px;
    color: var(--muted);
    text-align: center;
    line-height: 1.5;
  }}
  code {{
    padding: 2px 6px;
    border-radius: 5px;
    background: var(--surface);
    border: 1px solid var(--line);
    font-family: Menlo, Monaco, monospace;
    font-size: 11px;
  }}
</style>
</head>
<body>
<div class="wrap">
  <div class="brand-row">
    <div class="brand-pill"><span class="dot"></span>Chromium {html_lib.escape(version)}</div>
    <button type="button" class="update-btn" id="check-update-btn">Check for updates</button>
  </div>
  <div class="update-status" id="update-status" hidden></div>
  <h1>Web Browser</h1>
  <form class="search-form" id="omnibox-form">
    <input
      id="q"
      class="search-input"
      type="text"
      placeholder="Search Google or type a URL (e.g. github.com, localhost:3000)…"
      autocomplete="off"
      autofocus
    />
    <button class="go-btn" type="submit">Go</button>
  </form>
  <div class="section-label">Bookmarks &amp; Quick Links</div>
  <div class="grid">{cards_html}</div>
  <div class="hint">
    Tip: Drop any image or <code>.html</code> file here, use <code>HTML…</code> above, or press <code>⌥⌘I</code> for Chrome DevTools.
  </div>
</div>
<script>
(() => {{
  const form = document.getElementById("omnibox-form");
  const input = document.getElementById("q");
  form.addEventListener("submit", (e) => {{
    e.preventDefault();
    const raw = (input.value || "").trim();
    if (!raw) return;
    if (/^(https?:|file:|data:)/i.test(raw)) {{
      window.location.href = raw;
      return;
    }}
    if (!/\\s/.test(raw) && /^(localhost|\\[::1\\]|(\\d{{1,3}}\\.){{3}}\\d{{1,3}})(:\\d+)?(\\/.*)?$/i.test(raw)) {{
      window.location.href = "http://" + raw;
      return;
    }}
    if (!/\\s/.test(raw) && /^([a-z0-9-]+\\.)+[a-z]{{2,63}}(:\\d+)?(\\/.*)?$/i.test(raw)) {{
      window.location.href = "https://" + raw;
      return;
    }}
    window.location.href = "https://www.google.com/search?q=" + encodeURIComponent(raw);
  }});

  const checkBtn = document.getElementById("check-update-btn");
  const statusEl = document.getElementById("update-status");
  if (checkBtn) {{
    checkBtn.addEventListener("click", () => {{
      window.__fcUpdateStatus({{ state: "checking", message: "Checking for Chromium / PySide6 updates…" }});
      window.location.href = "fc-browser://check-update";
    }});
  }}
  window.__fcUpdateStatus = (info) => {{
    if (!statusEl || !checkBtn || !info) return;
    const state = info.state || "";
    statusEl.hidden = false;
    statusEl.className = "update-status";
    statusEl.textContent = "";

    const msg = document.createElement("span");
    msg.textContent = info.message || "";
    statusEl.appendChild(msg);

    if (state === "checking") {{
      checkBtn.disabled = true;
      checkBtn.textContent = "Checking…";
    }} else if (state === "installing") {{
      checkBtn.disabled = true;
      checkBtn.textContent = "Updating…";
      statusEl.classList.add("avail");
    }} else if (state === "up_to_date") {{
      checkBtn.disabled = false;
      checkBtn.textContent = "Check for updates";
      statusEl.classList.add("ok");
    }} else if (state === "update_available") {{
      checkBtn.disabled = false;
      checkBtn.textContent = "Check for updates";
      statusEl.classList.add("avail");
      const btn = document.createElement("button");
      btn.type = "button";
      btn.className = "update-btn primary";
      btn.textContent = "Update Now";
      btn.addEventListener("click", () => {{
        window.__fcUpdateStatus({{ state: "installing", message: "Updating Chromium engine (PySide6)…" }});
        window.location.href = "fc-browser://install-update";
      }});
      statusEl.appendChild(btn);
    }} else if (state === "updated") {{
      checkBtn.disabled = false;
      checkBtn.textContent = "Check for updates";
      statusEl.classList.add("ok");
      const btn = document.createElement("button");
      btn.type = "button";
      btn.className = "update-btn primary";
      btn.textContent = "Relaunch";
      btn.addEventListener("click", () => {{
        window.location.href = "fc-browser://relaunch";
      }});
      statusEl.appendChild(btn);
    }} else {{
      checkBtn.disabled = false;
      checkBtn.textContent = "Check for updates";
      statusEl.classList.add("err");
    }}
  }};
}})();
</script>
</body>
</html>"""


class _TabScrollArea(QScrollArea):
    """Frameless horizontal scroll viewport for the browser tab bar."""

    def __init__(self, parent, *, on_resized=None, on_wheel=None):
        super().__init__(parent)
        self._on_resized = on_resized
        self._on_wheel = on_wheel
        self.setObjectName("BrowserTabScroll")
        self.setFrameShape(QFrame.Shape.NoFrame)
        self.setHorizontalScrollBarPolicy(Qt.ScrollBarPolicy.ScrollBarAlwaysOff)
        self.setVerticalScrollBarPolicy(Qt.ScrollBarPolicy.ScrollBarAlwaysOff)
        self.setWidgetResizable(False)
        self.setSizePolicy(QSizePolicy.Policy.Expanding, QSizePolicy.Policy.Fixed)
        self.setFocusPolicy(Qt.FocusPolicy.NoFocus)
        self.viewport().setObjectName("BrowserTabScrollViewport")
        self.viewport().setAutoFillBackground(False)

    def resizeEvent(self, event) -> None:
        super().resizeEvent(event)
        if callable(self._on_resized):
            self._on_resized()

    def wheelEvent(self, event: QWheelEvent) -> None:
        if callable(self._on_wheel) and self._on_wheel(event):
            return
        super().wheelEvent(event)


class _BrowserTabBar(WorkspaceTabBar):
    """WorkspaceTabBar wrapper forwarding layout/wheel hooks and configuring PiP tear-off."""

    def __init__(
        self,
        parent,
        *,
        tab_for_index,
        can_tear_off,
        on_tear_off,
        strip_widget=None,
        on_layout_changed=None,
        on_wheel=None,
    ):
        super().__init__(parent)
        self._on_layout_changed = on_layout_changed
        self._on_wheel = on_wheel
        self.configure_tear_off(
            tab_for_index=tab_for_index,
            can_tear_off=can_tear_off,
            on_tear_off=on_tear_off,
            strip_widget=strip_widget,
        )

    def tabInserted(self, index: int) -> None:
        super().tabInserted(index)
        if callable(self._on_layout_changed):
            self._on_layout_changed()

    def tabRemoved(self, index: int) -> None:
        super().tabRemoved(index)
        if callable(self._on_layout_changed):
            self._on_layout_changed()

    def tabLayoutChange(self) -> None:
        super().tabLayoutChange()
        if callable(self._on_layout_changed):
            self._on_layout_changed()

    def wheelEvent(self, event: QWheelEvent) -> None:
        if callable(self._on_wheel) and self._on_wheel(event):
            return
        super().wheelEvent(event)


class _OmniboxLineEdit(QLineEdit):
    """Chrome-style address bar that selects all text on first focus click."""

    def __init__(self, parent=None):
        super().__init__(parent)
        self._select_all_on_release = False

    def focusInEvent(self, event):
        super().focusInEvent(event)
        if event.reason() == Qt.FocusReason.MouseFocusReason:
            self._select_all_on_release = True
        elif event.reason() in (
            Qt.FocusReason.TabFocusReason,
            Qt.FocusReason.BacktabFocusReason,
            Qt.FocusReason.ShortcutFocusReason,
        ):
            QTimer.singleShot(0, self.selectAll)

    def mouseReleaseEvent(self, event):
        super().mouseReleaseEvent(event)
        if self._select_all_on_release:
            self._select_all_on_release = False
            if not self.hasSelectedText():
                self.selectAll()


if QWebEnginePage is not None:
    class _ChromiumPage(QWebEnginePage):
        """QWebEnginePage subclass handling new tabs, permissions, and fullscreen cleanly."""

        def __init__(self, profile, browser: "ChromiumBrowserWidget", tab: "_BrowserTab"):
            super().__init__(profile, tab)
            self._browser = browser
            self._tab = tab
            self._location_dialog = None
            self.fullScreenRequested.connect(self._on_fullscreen_requested)
            if QWebEnginePermission is not None and hasattr(self, "permissionRequested"):
                self.permissionRequested.connect(self._on_permission_requested)
            else:
                self.featurePermissionRequested.connect(self._on_feature_permission)

        def acceptNavigationRequest(self, url: QUrl, nav_type, is_main_frame: bool) -> bool:
            # Handle internal New Tab actions (Chromium update check / install / relaunch)
            if is_main_frame and self._tab.is_newtab and url.scheme().lower() == "fc-browser":
                action = (url.host() or url.path().lstrip("/")).lower()
                if action == "check-update":
                    self._browser._check_chromium_update(self._tab)
                elif action == "install-update":
                    self._browser._install_chromium_update(self._tab)
                elif action == "relaunch":
                    relaunch = getattr(self._browser.app, "relaunch_app", None)
                    if callable(relaunch):
                        QTimer.singleShot(0, relaunch)
                return False

            # Allow web apps (e.g. Imaginy's QR/Phone sign-in handoff) to request opening
            # an approval link directly in macOS's default browser (Safari / Chrome).
            if (
                is_main_frame
                and url.scheme().lower() in ("http", "https")
                and "openExternal=1" in url.query()
            ):
                clean = QUrl(url)
                query = re.sub(r"(?:^|&)openExternal=1(?=&|$)", "", clean.query()).lstrip("&")
                clean.setQuery(query)
                _platform_open_url(clean.toString())
                if self._tab.is_newtab or not self._tab.view.url().toString() or self._tab.view.url().toString() == _NEWTAB_URL:
                    QTimer.singleShot(0, lambda t=self._tab: self._browser._close_empty_handoff_tab(t))
                return False
            return super().acceptNavigationRequest(url, nav_type, is_main_frame)

        def javaScriptConsoleMessage(self, level, message, lineNumber, sourceID):
            if isinstance(message, str) and handle_pointer_lock_console(self, message):
                return
            if message in ("__FC_WA_PIN_OPEN__", "__FC_WA_PIN_CHANGED__"):
                if LocationDialog and self.url().scheme() == "https" and self.url().host() == "web.whatsapp.com":
                    if self._location_dialog is None and message == "__FC_WA_PIN_OPEN__":
                        dialog = LocationDialog(self, self._tab)
                        self._location_dialog = dialog
                        dialog.finished.connect(self._location_closed)
                        dialog.open()
                    elif self._location_dialog is not None:
                        self._location_dialog.refresh()
                return
            if isinstance(message, str) and message.startswith("__FC_NOTIF_META__"):
                try:
                    payload = json.loads(message[len("__FC_NOTIF_META__"):])
                    if isinstance(payload, dict):
                        self._browser._record_web_notification_meta(self._tab, payload)
                except Exception:
                    pass
                return
            if message == PRINT_BOT_FOCUS_WA_SIGNAL:
                if is_authorized_print_admin_url and is_authorized_print_admin_url(self.url().toString()):
                    controller = getattr(self._browser.app, "imaginy_print_bot", None)
                    if controller is not None:
                        controller.open_whatsapp_tab(switch=True)
                return
            if isinstance(message, str) and message.startswith(PRINT_BOT_TERMINAL_PREFIX):
                if is_authorized_print_admin_url and is_authorized_print_admin_url(self.url().toString()):
                    controller = getattr(self._browser.app, "imaginy_print_bot", None)
                    if controller is not None:
                        try:
                            raw_payload = message[len(PRINT_BOT_TERMINAL_PREFIX):]
                            payload = json.loads(raw_payload) if raw_payload else {}
                        except Exception:
                            payload = {}
                        controller.launch_bridge_from_web(payload if isinstance(payload, dict) else {})
                return
            level_str = str(level).lower()
            if "error" in level_str:
                lvl = "error"
            elif "warning" in level_str:
                lvl = "warning"
            else:
                lvl = "info"
            try:
                self._tab.telemetry.record_console(lvl, message, lineNumber, sourceID)
            except Exception:
                pass
            super().javaScriptConsoleMessage(level, message, lineNumber, sourceID)

        def _location_closed(self, _result):
            self._location_dialog = None

        def createWindow(self, window_type):
            background = (
                window_type == QWebEnginePage.WebWindowType.WebBrowserBackgroundTab
            )
            new_tab = self._browser.new_tab(
                url=None,
                switch=not background,
                load_newtab_page=False,
            )
            return new_tab.view.page()

        def _on_fullscreen_requested(self, request):
            try:
                request.accept()
            except Exception:
                pass
            self._browser._set_web_fullscreen(request.toggleOn())

        def _on_feature_permission(self, origin: QUrl, feature):
            auto_grant = {
                getattr(QWebEnginePage.Feature, "MouseLock", None),
                getattr(QWebEnginePage.Feature, "ClipboardReadWrite", None),
            }
            if feature in auto_grant:
                self.setFeaturePermission(
                    origin,
                    feature,
                    QWebEnginePage.PermissionPolicy.PermissionGrantedByUser,
                )
                return
            self._browser._queue_legacy_permission(self, origin, feature)

        def _on_permission_requested(self, permission):
            ptype = permission.permissionType()
            auto_grant = {
                getattr(QWebEnginePermission.PermissionType, "MouseLock", None),
                getattr(QWebEnginePermission.PermissionType, "ClipboardReadWrite", None),
                getattr(QWebEnginePermission.PermissionType, "LocalFontsAccess", None),
            }
            if ptype in auto_grant:
                permission.grant()
                return
            self._browser._queue_permission(permission)
else:
    _ChromiumPage = None


class _BrowserTab(QWidget):
    """Single browser tab containing a Chromium QWebEngineView and optional docked DevTools."""

    def __init__(
        self,
        profile,
        browser: "ChromiumBrowserWidget",
        *,
        tab_id: str = "tab-1",
        is_file_preview: bool = False,
        parent=None,
    ):
        super().__init__(parent)
        self.browser = browser
        self.profile = profile
        self.tab_id = tab_id
        self.telemetry = TabTelemetry(tab_id)
        self._cdp_target_id: str | None = None
        self.is_file_preview = is_file_preview
        self.is_newtab = False
        self.in_pip = False
        self._pip_bar_index: int | None = None
        self.site_icon = QIcon()
        self.site_icon_origin: tuple[str, str, int] | None = None
        self.has_playing_dom_media = False
        self.media_title = ""
        self.load_progress = 100
        self.is_loading = False
        self.load_epoch = 0
        self.devtools_view = None
        self.devtools_visible = False
        self.restore_url = None
        self.restore_scroll = None

        layout = QVBoxLayout(self)
        layout.setContentsMargins(0, 0, 0, 0)
        layout.setSpacing(0)

        self.splitter = SplitResizeSplitter(
            Qt.Orientation.Vertical,
            self,
            color_provider=lambda: browser.app.colors if hasattr(browser, "app") else {},
            handle_width=6,
            pill_thickness=3,
        )
        layout.addWidget(self.splitter, 1)

        self.view_host = QStackedWidget(self.splitter)
        self.view = QWebEngineView(self.view_host)
        self.view.setFocusPolicy(Qt.FocusPolicy.StrongFocus)
        page = _ChromiumPage(profile, browser, self)
        self.view.setPage(page)
        _apply_browser_settings(self.view.settings())
        self.view_host.addWidget(self.view)
        self.cursor_overlay = AICursorOverlay(self.view)
        self._install_newtab_drop_filter()

        self.pip_placeholder = QFrame(self.view_host)
        self.pip_placeholder.setObjectName("BrowserPiPPlaceholder")
        ph_layout = QVBoxLayout(self.pip_placeholder)
        ph_layout.setAlignment(Qt.AlignmentFlag.AlignCenter)
        ph_layout.setSpacing(10)
        self.pip_ph_title = QLabel("Playing in Picture in Picture", self.pip_placeholder)
        self.pip_ph_title.setObjectName("BrowserPiPPlaceholderTitle")
        self.pip_ph_title.setAlignment(Qt.AlignmentFlag.AlignCenter)
        self.pip_ph_sub = QLabel(
            "This tab is floating inside File Cleaner so you can keep working while it plays.",
            self.pip_placeholder,
        )
        self.pip_ph_sub.setObjectName("BrowserMuted")
        self.pip_ph_sub.setAlignment(Qt.AlignmentFlag.AlignCenter)
        self.pip_ph_sub.setWordWrap(True)
        self.pip_ph_sub.setMaximumWidth(340)

        ph_btns = QHBoxLayout()
        ph_btns.setSpacing(8)
        self.pip_dock_here_btn = QPushButton("Return to Tab", self.pip_placeholder)
        self.pip_dock_here_btn.setProperty("role", "browser_primary")
        self.pip_dock_here_btn.setCursor(Qt.CursorShape.PointingHandCursor)
        self.pip_dock_here_btn.clicked.connect(lambda: self.browser.exit_tab_pip(self, focus_tab=True))
        self.pip_focus_btn = QPushButton("Bring PiP to Front", self.pip_placeholder)
        self.pip_focus_btn.setProperty("role", "browser_pill")
        self.pip_focus_btn.setCursor(Qt.CursorShape.PointingHandCursor)
        self.pip_focus_btn.clicked.connect(lambda: self.browser.focus_tab_pip(self))
        ph_btns.addStretch(1)
        ph_btns.addWidget(self.pip_dock_here_btn)
        ph_btns.addWidget(self.pip_focus_btn)
        ph_btns.addStretch(1)

        ph_layout.addWidget(self.pip_ph_title)
        ph_layout.addWidget(self.pip_ph_sub)
        ph_layout.addLayout(ph_btns)
        self.view_host.addWidget(self.pip_placeholder)

        self.splitter.addWidget(self.view_host)
        self.setAcceptDrops(True)

    def _install_newtab_drop_filter(self) -> None:
        if self.view is None:
            return
        self.view.installEventFilter(self)
        for child in self.view.findChildren(QWidget):
            if child is not getattr(self, "cursor_overlay", None):
                child.installEventFilter(self)

    def eventFilter(self, obj, event):
        if self.view is None:
            return super().eventFilter(obj, event)
        etype = event.type()
        if etype == QEvent.Type.ChildAdded:
            child = event.child()
            if isinstance(child, QWidget) and child is not getattr(self, "cursor_overlay", None):
                child.installEventFilter(self)
            return super().eventFilter(obj, event)
        # Only intercept drops on the built-in New Tab page; live websites receive
        # unmodified native Chromium drag-and-drop events (DataTransfer.files).
        if self.is_newtab and etype in (
            QEvent.Type.DragEnter,
            QEvent.Type.DragMove,
            QEvent.Type.Drop,
        ):
            mime = event.mimeData()
            if self.browser._has_droppable_urls(mime):
                if etype == QEvent.Type.Drop:
                    if self.browser._handle_dropped_urls(mime, target_tab=self):
                        event.acceptProposedAction()
                        return True
                else:
                    event.acceptProposedAction()
                    return True
        return super().eventFilter(obj, event)

    def inject_tab_identity(self) -> None:
        if self.view is None or self.view.page() is None:
            return
        try:
            tid = json.dumps(self.tab_id)
            self.view.page().runJavaScript(
                f"try {{ Object.defineProperty(window, '__FC_TAB_ID__', {{ value: {tid}, configurable: true, enumerable: false }}); }} catch (e) {{ window.__FC_TAB_ID__ = {tid}; }}"
            )
        except Exception:
            pass

    def detach_for_pip(self):
        if self.view is None:
            return None
        self.in_pip = True
        self.view_host.removeWidget(self.view)
        self.view_host.setCurrentWidget(self.pip_placeholder)
        return self.view

    def reattach_from_pip(self) -> None:
        self.in_pip = False
        if self.view is not None:
            if self.view_host.indexOf(self.view) < 0:
                self.view_host.insertWidget(0, self.view)
            self.view_host.setCurrentWidget(self.view)
            self.view.show()

    def pause_tab_media(self) -> None:
        if self.view is not None and self.view.page() is not None:
            js = "document.querySelectorAll('video,audio').forEach(el => { try { el.pause(); } catch(e) {} });"
            try:
                self.view.page().runJavaScript(js)
            except Exception:
                pass
        self.has_playing_dom_media = False

    def set_background_color(self, color: QColor) -> None:
        if self.view is not None and self.view.page() is not None:
            self.view.page().setBackgroundColor(color)
        if self.devtools_view is not None and self.devtools_view.page() is not None:
            self.devtools_view.page().setBackgroundColor(color)

    def toggle_devtools(self, force: bool | None = None) -> bool:
        target = (not self.devtools_visible) if force is None else bool(force)
        if target:
            if self.devtools_view is None:
                self.devtools_view = QWebEngineView(self.splitter)
                dev_page = QWebEnginePage(self.profile, self.devtools_view)
                self.devtools_view.setPage(dev_page)
                self.view.page().setDevToolsPage(dev_page)
                self.splitter.addWidget(self.devtools_view)
                self.splitter.setStretchFactor(0, 3)
                self.splitter.setStretchFactor(1, 2)
                self.devtools_view.setMinimumHeight(140)
            self.devtools_view.show()
            h = max(360, self.height())
            self.splitter.setSizes([int(h * 0.62), int(h * 0.38)])
            self.devtools_visible = True
        else:
            if self.devtools_view is not None:
                self.devtools_view.hide()
            self.devtools_visible = False
        return self.devtools_visible

    def destroy_web_objects(self) -> None:
        """Detach DevTools and delete QWebEnginePage before QWebEngineProfile teardown."""
        if getattr(self, "cursor_overlay", None) is not None:
            try:
                self.cursor_overlay.cleanup()
            except Exception:
                pass
            self.cursor_overlay = None
        if self.view is not None and self.view.page() is not None:
            try:
                self.view.page().setDevToolsPage(None)
            except Exception:
                pass
        if self.devtools_view is not None:
            dev_page = self.devtools_view.page()
            self.devtools_view.setParent(None)
            self.devtools_view.deleteLater()
            if dev_page is not None:
                dev_page.deleteLater()
            self.devtools_view = None
        if self.view is not None:
            page = self.view.page()
            self.view.setParent(None)
            self.view.deleteLater()
            if page is not None:
                page.deleteLater()
            self.view = None


class ChromiumBrowserWidget(QWidget):
    """Full-featured Chrome-like embedded Chromium browser widget for File Cleaner."""

    def __init__(
        self,
        app,
        parent=None,
        on_title_changed=None,
        on_last_tab_closed=None,
        on_element_picked=None,
        on_request_show_browser=None,
    ):
        super().__init__(parent)
        self.setObjectName("ChromiumBrowserWidget")
        self.app = app
        self._on_title_changed = on_title_changed
        self._on_last_tab_closed = on_last_tab_closed
        self._on_element_picked = on_element_picked
        self._on_request_show_browser = on_request_show_browser
        self._element_picker = None
        self.setAcceptDrops(True)

        self._tabs: list[_BrowserTab] = []
        self._bar_tabs: list[_BrowserTab] = []
        self._next_tab_seq = 1
        self._pip_windows: dict[_BrowserTab, BrowserPiPWindow] = {}
        self._last_pip_window_state: dict | None = None
        self._favicon_network = QNetworkAccessManager(self)
        self.ai_control = BrowserControlManager(self)
        self.ai_control.stateChanged.connect(self._on_ai_control_state_changed)
        self._closed_urls: list[str] = []
        self._history_urls: list[str] = []
        self._bookmarks_path = _browser_support_dir() / "browser_bookmarks.json"
        self._bookmarks: list[dict] = self._load_bookmarks()
        self._chrome_link_path = _browser_support_dir() / "chrome_profile_link.json"
        self._chrome_link: dict | None = self._load_chrome_link()
        self._chrome_sync_worker: ChromeSyncWorker | None = None
        self._chrome_connect_dlg: ChromeConnectDialog | None = None
        self._totp_vault = TOTPVault(_browser_support_dir())
        self._sync_bar_timer = QTimer(self)
        self._sync_bar_timer.setSingleShot(True)
        self._media_probe_timer = QTimer(self)
        self._media_probe_timer.setInterval(1100)
        self._media_probe_timer.timeout.connect(self._probe_tabs_media_state)
        self._pending_permission = None
        self._permission_queue: list[tuple] = []
        self._recent_notif_meta: list[dict] = []
        self._update_proc: QProcess | None = None
        self._active_downloads: list[object] = []
        self._was_maximized_before_fs = False
        self.workspace_path = self._bookmarks_path.with_name("browser_workspace.json")
        self.restored_workspace = False

        if QWebEngineProfile is not None and QWebEngineView is not None:
            self._profile = QWebEngineProfile("FileCleanerBrowser", self)
            _configure_chromium_profile(self._profile)
            if hasattr(self._profile, "setNotificationPresenter"):
                self._profile.setNotificationPresenter(self._on_web_notification)
            self._profile.downloadRequested.connect(self._on_download_requested)
            self._media_probe_timer.start()
        else:
            self._profile = None

        self._build_ui()
        self._bind_shortcuts()
        self.apply_theme()

        if self._profile is not None:
            self.restored_workspace = self._restore_workspace()
            if not self.restored_workspace:
                self.new_tab(switch=True, load_newtab_page=True)

    @staticmethod
    def is_available() -> bool:
        return QWebEngineView is not None and QWebEngineProfile is not None

    def save_workspace(self) -> None:
        tabs = []
        active_tab = self.current_tab()
        active_index = 0
        for tab in self._tabs:
            view = tab.view
            if view is None:
                continue
            if tab is active_tab:
                active_index = len(tabs)
            url = tab.restore_url or view.url()
            if url.isEmpty():
                url = view.page().requestedUrl()
            history = QByteArray()
            if view.history().count() and not url.isEmpty():
                stream = QDataStream(history, QIODevice.OpenModeFlag.WriteOnly)
                try:
                    stream << view.history()
                except TypeError:
                    history.clear()
            point = view.page().scrollPosition()
            pip_win = self._pip_windows.get(tab)
            tab_record = {
                "url": url.toString(),
                "history": bytes(history.toBase64()).decode(),
                "new_tab": tab.is_newtab,
                "file_preview": tab.is_file_preview,
                "zoom": view.zoomFactor(),
                "muted": view.page().isAudioMuted(),
                "scroll": tab.restore_scroll or [round(point.x()), round(point.y())],
                "devtools": tab.splitter.sizes() if tab.devtools_visible else None,
            }
            if tab.in_pip and pip_win is not None:
                tab_record["in_pip"] = True
                tab_record["pip_bar_index"] = tab._pip_bar_index
                tab_record["pip_window"] = pip_win.window_state()
            tabs.append(tab_record)
        state = {
            "version": 1,
            "tabs": tabs,
            "active": active_index,
            "history": self._history_urls,
            "closed": self._closed_urls,
            "find_open": not self.find_bar.isHidden(),
            "find_text": self.find_input.text(),
            "last_pip_window": self._last_pip_window_state,
        }
        try:
            write_json(self.workspace_path, state)
        except OSError:
            pass

    def _restore_workspace(self) -> bool:
        state = read_json(self.workspace_path)
        if not isinstance(state, dict) or state.get("version") != 1:
            return False
        last_pip = state.get("last_pip_window")
        if isinstance(last_pip, dict):
            self._last_pip_window_state = last_pip
        for key, limit, target in (("history", 200, self._history_urls), ("closed", 30, self._closed_urls)):
            urls = state.get(key)
            if isinstance(urls, list):
                target.extend(url for url in urls[:limit] if isinstance(url, str))
        self._refresh_completer()
        records = state.get("tabs")
        if not isinstance(records, list):
            return False
        pending_pip: list[tuple[_BrowserTab, dict | None, int | None]] = []
        for record in records:
            if isinstance(record, dict):
                tab = self._restore_tab(record)
                if tab is not None and record.get("in_pip") is True and not tab.is_newtab:
                    pstate = record.get("pip_window") if isinstance(record.get("pip_window"), dict) else None
                    pidx = record.get("pip_bar_index") if type(record.get("pip_bar_index")) is int else None
                    pending_pip.append((tab, pstate, pidx))
        if not self._tabs:
            return False
        active = state.get("active")
        if type(active) is int and 0 <= active < len(self._tabs):
            self.tab_bar.setCurrentIndex(active)
        self._on_tab_changed(self.tab_bar.currentIndex())
        find_text = state.get("find_text")
        if isinstance(find_text, str):
            self.find_input.setText(find_text)
        self.find_bar.setVisible(state.get("find_open") is True)
        if pending_pip:
            QTimer.singleShot(0, lambda items=pending_pip: self._restore_pip_tabs(items))
        return True

    def _restore_pip_tabs(self, items: list[tuple[_BrowserTab, dict | None, int | None]]) -> None:
        for tab, pstate, pidx in items:
            if tab not in self._tabs or tab.in_pip:
                continue
            pip_win = self.enter_tab_pip(
                tab,
                auto_triggered=True,
                saved_window_state=pstate,
            )
            if pip_win is not None and pidx is not None:
                tab._pip_bar_index = pidx

    def _restore_tab(self, record: dict) -> _BrowserTab:
        tab = self.new_tab(switch=False, load_newtab_page=False, is_file_preview=record.get("file_preview") is True)
        view = tab.view
        url = record.get("url")
        url = QUrl(url) if isinstance(url, str) else QUrl()
        tab.is_newtab = record.get("new_tab") is True
        tab.restore_url = url
        scroll = record.get("scroll")
        if isinstance(scroll, list) and len(scroll) == 2 and all(type(v) is int for v in scroll):
            tab.restore_scroll = scroll
        encoded = record.get("history")
        restored = False
        if isinstance(encoded, str) and encoded:
            data = QByteArray.fromBase64(encoded.encode())
            stream = QDataStream(data)
            try:
                stream >> view.history()
                restored = stream.status() == QDataStream.Status.Ok and view.history().count() > 0
            except TypeError:
                pass
        if not restored:
            if tab.is_newtab or url.isEmpty() or not url.isValid():
                self._load_newtab_into(tab)
            else:
                view.setUrl(url)
        zoom = record.get("zoom")
        if type(zoom) in (float, int) and 0.25 <= zoom <= 4.0:
            view.setZoomFactor(zoom)
        view.page().setAudioMuted(record.get("muted") is True)
        sizes = record.get("devtools")
        if isinstance(sizes, list) and len(sizes) == 2 and all(type(v) is int and v > 0 for v in sizes):
            tab.toggle_devtools(True)
            tab.splitter.setSizes(sizes)
        return tab

    # ------------------------------------------------------------------
    # Bookmarks & History persistence
    # ------------------------------------------------------------------

    def _load_bookmarks(self) -> list[dict]:
        data = read_json(self._bookmarks_path)
        if isinstance(data, list):
            cleaned = [
                {"title": str(item.get("title", "")), "url": str(item.get("url", ""))}
                for item in data
                if isinstance(item, dict) and item.get("url")
            ]
            if cleaned:
                return cleaned
        return [dict(item) for item in _DEFAULT_BOOKMARKS]

    def _save_bookmarks(self) -> None:
        try:
            write_json(self._bookmarks_path, self._bookmarks)
        except OSError:
            pass
        self._refresh_completer()

    def _is_bookmarked(self, url_str: str) -> bool:
        norm = url_str.rstrip("/")
        return any(str(b.get("url", "")).rstrip("/") == norm for b in self._bookmarks)

    def _record_history_url(self, url_str: str) -> None:
        if not url_str or url_str.startswith(("about:", "data:")):
            return
        if url_str in self._history_urls:
            self._history_urls.remove(url_str)
        self._history_urls.insert(0, url_str)
        if len(self._history_urls) > 200:
            del self._history_urls[200:]
        self._refresh_completer()

    def _refresh_completer(self) -> None:
        if not hasattr(self, "_completer_model"):
            return
        seen = set()
        items = []
        for url in self._history_urls:
            if url not in seen:
                seen.add(url)
                items.append(url)
        for bm in self._bookmarks:
            url = str(bm.get("url", ""))
            if url and url not in seen:
                seen.add(url)
                items.append(url)
        self._completer_model.setStringList(items)

    # ------------------------------------------------------------------
    # UI Construction
    # ------------------------------------------------------------------

    def _make_icon_btn(self, text: str, tooltip: str, slot, width: int = 28) -> QPushButton:
        btn = QPushButton(text, self)
        btn.setProperty("role", "browser_icon")
        btn.setToolTip(tooltip)
        btn.setCursor(Qt.CursorShape.PointingHandCursor)
        if width:
            btn.setFixedWidth(width)
        btn.setFixedHeight(26)
        btn.clicked.connect(slot)
        return btn

    def _build_ui(self) -> None:
        root = QVBoxLayout(self)
        root.setContentsMargins(0, 0, 0, 0)
        root.setSpacing(0)

        if self._profile is None:
            unavailable = QLabel(
                "Embedded Chromium (PySide6 QtWebEngine) is unavailable in this environment.",
                self,
            )
            unavailable.setAlignment(Qt.AlignmentFlag.AlignCenter)
            unavailable.setWordWrap(True)
            root.addWidget(unavailable, 1)
            return

        # 1. Chrome-style Tab Strip
        self.tab_strip = QFrame(self)
        self.tab_strip.setObjectName("BrowserTabStrip")
        self.tab_strip.setContextMenuPolicy(Qt.ContextMenuPolicy.CustomContextMenu)
        self.tab_strip.customContextMenuRequested.connect(self._show_tab_strip_context_menu)
        self.tab_strip.installEventFilter(self)
        tab_row = QHBoxLayout(self.tab_strip)
        tab_row.setContentsMargins(6, 5, 6, 0)
        tab_row.setSpacing(4)

        self.tab_scroll_left_btn = QPushButton(self.tab_strip)
        self.tab_scroll_left_btn.setObjectName("BrowserTabScrollBtn")
        self.tab_scroll_left_btn.setToolTip("Scroll tabs left")
        self.tab_scroll_left_btn.setAccessibleName("Scroll tabs left")
        self.tab_scroll_left_btn.setFixedSize(22, 24)
        self.tab_scroll_left_btn.setIconSize(QSize(12, 12))
        self.tab_scroll_left_btn.setCursor(Qt.CursorShape.PointingHandCursor)
        self.tab_scroll_left_btn.setFocusPolicy(Qt.FocusPolicy.NoFocus)
        self.tab_scroll_left_btn.setAutoRepeat(True)
        self.tab_scroll_left_btn.setAutoRepeatDelay(300)
        self.tab_scroll_left_btn.setAutoRepeatInterval(140)
        self.tab_scroll_left_btn.clicked.connect(lambda: self._scroll_tabs_by(-1))
        self.tab_scroll_left_btn.hide()
        tab_row.addWidget(self.tab_scroll_left_btn, 0, Qt.AlignmentFlag.AlignVCenter)

        self.tab_scroll = _TabScrollArea(
            self.tab_strip,
            on_resized=self._schedule_tab_bar_sync,
            on_wheel=self._handle_tab_strip_wheel,
        )
        self._tab_scroll_anim: QVariantAnimation | None = None
        self._tab_bar_sync_pending = False

        self.tab_bar = _BrowserTabBar(
            self.tab_scroll,
            tab_for_index=lambda idx: self._bar_tabs[idx] if 0 <= idx < len(self._bar_tabs) else None,
            can_tear_off=lambda t: bool(t is not None and t in self._bar_tabs and t.view is not None and not t.is_newtab),
            on_tear_off=lambda t, gpos: self.enter_tab_pip(t, anchor_global_pos=gpos, drag_detach=True),
            strip_widget=self.tab_strip,
            on_layout_changed=self._schedule_tab_bar_sync,
            on_wheel=self._handle_tab_strip_wheel,
        )
        self.tab_bar.setIconSize(QSize(16, 16))
        self.tab_bar.setMovable(True)
        self.tab_bar.setExpanding(False)
        self.tab_bar.setDrawBase(False)
        self.tab_bar.setElideMode(Qt.TextElideMode.ElideRight)
        self.tab_bar.setUsesScrollButtons(False)
        self.tab_bar.setDocumentMode(True)
        self.tab_bar.setContextMenuPolicy(Qt.ContextMenuPolicy.CustomContextMenu)
        self.tab_bar.currentChanged.connect(self._on_tab_changed)
        self.tab_bar.tabCloseRequested.connect(self.close_tab)
        self.tab_bar.tabMoved.connect(self._on_tab_moved)
        self.tab_bar.customContextMenuRequested.connect(self._show_tab_context_menu)
        self.tab_bar.installEventFilter(self)
        self.tab_scroll.setWidget(self.tab_bar)
        self.tab_scroll.horizontalScrollBar().valueChanged.connect(self._update_tab_scroll_buttons)
        self.tab_scroll.horizontalScrollBar().rangeChanged.connect(self._update_tab_scroll_buttons)
        tab_row.addWidget(self.tab_scroll, 1, Qt.AlignmentFlag.AlignBottom)

        self.tab_scroll_right_btn = QPushButton(self.tab_strip)
        self.tab_scroll_right_btn.setObjectName("BrowserTabScrollBtn")
        self.tab_scroll_right_btn.setToolTip("Scroll tabs right")
        self.tab_scroll_right_btn.setAccessibleName("Scroll tabs right")
        self.tab_scroll_right_btn.setFixedSize(22, 24)
        self.tab_scroll_right_btn.setIconSize(QSize(12, 12))
        self.tab_scroll_right_btn.setCursor(Qt.CursorShape.PointingHandCursor)
        self.tab_scroll_right_btn.setFocusPolicy(Qt.FocusPolicy.NoFocus)
        self.tab_scroll_right_btn.setAutoRepeat(True)
        self.tab_scroll_right_btn.setAutoRepeatDelay(300)
        self.tab_scroll_right_btn.setAutoRepeatInterval(140)
        self.tab_scroll_right_btn.clicked.connect(lambda: self._scroll_tabs_by(1))
        self.tab_scroll_right_btn.hide()
        tab_row.addWidget(self.tab_scroll_right_btn, 0, Qt.AlignmentFlag.AlignVCenter)

        self.pip_restore_btn = QPushButton("⧉ 0", self.tab_strip)
        self.pip_restore_btn.setProperty("role", "browser_pill")
        self.pip_restore_btn.setCursor(Qt.CursorShape.PointingHandCursor)
        self.pip_restore_btn.setFixedHeight(22)
        self.pip_restore_btn.setToolTip("Restore all Picture-in-Picture tabs back into the browser")
        self.pip_restore_btn.clicked.connect(lambda: self.dock_all_pip_tabs(focus_last=True))
        self.pip_restore_btn.hide()
        tab_row.addWidget(self.pip_restore_btn, 0, Qt.AlignmentFlag.AlignVCenter)

        self.new_tab_btn = self._make_icon_btn("+", "New Tab (⌘T)", lambda: self.new_tab(switch=True), width=26)
        tab_row.addWidget(self.new_tab_btn, 0, Qt.AlignmentFlag.AlignVCenter)
        root.addWidget(self.tab_strip)

        # 2. Navigation + Omnibox Toolbar
        self.nav_bar = QFrame(self)
        self.nav_bar.setObjectName("BrowserNavBar")
        nav_row = QHBoxLayout(self.nav_bar)
        nav_row.setContentsMargins(6, 5, 6, 5)
        nav_row.setSpacing(4)

        self.back_btn = self._make_icon_btn("‹", "Back (⌘[)", self.go_back, width=26)
        self.fwd_btn = self._make_icon_btn("›", "Forward (⌘])", self.go_forward, width=26)
        self.reload_btn = self._make_icon_btn("↻", "Reload (⌘R) — Right-click for reload options", self.reload_or_stop, width=26)
        self.reload_btn.setContextMenuPolicy(Qt.ContextMenuPolicy.CustomContextMenu)
        self.reload_btn.customContextMenuRequested.connect(self._show_reload_menu)
        self.home_btn = self._make_icon_btn("⌂", "New Tab / Bookmarks", self.go_home, width=26)
        nav_row.addWidget(self.back_btn)
        nav_row.addWidget(self.fwd_btn)
        nav_row.addWidget(self.reload_btn)
        nav_row.addWidget(self.home_btn)

        # Omnibox pill container
        self.omnibox_frame = QFrame(self.nav_bar)
        self.omnibox_frame.setObjectName("BrowserOmnibox")
        omni_row = QHBoxLayout(self.omnibox_frame)
        omni_row.setContentsMargins(8, 2, 4, 2)
        omni_row.setSpacing(4)

        self.security_badge = QLabel("✦", self.omnibox_frame)
        self.security_badge.setObjectName("BrowserSecurityBadge")
        self.security_badge.setToolTip("Page security / origin")
        omni_row.addWidget(self.security_badge)

        self.url_input = _OmniboxLineEdit(self.omnibox_frame)
        self.url_input.setObjectName("BrowserUrlInput")
        self.url_input.setPlaceholderText("Search Google, enter URL, or drop an HTML or image file…")
        self.url_input.setFrame(False)
        self.url_input.returnPressed.connect(self._navigate_from_omnibox)
        self._completer_model = QStringListModel(self)
        self._completer = QCompleter(self._completer_model, self.url_input)
        self._completer.setCaseSensitivity(Qt.CaseSensitivity.CaseInsensitive)
        self._completer.setFilterMode(Qt.MatchFlag.MatchContains)
        self._completer.activated.connect(lambda text: self.navigate_to(text))
        self.url_input.setCompleter(self._completer)
        self._refresh_completer()
        omni_row.addWidget(self.url_input, 1)

        self.zoom_badge = QPushButton("100%", self.omnibox_frame)
        self.zoom_badge.setObjectName("BrowserZoomBadge")
        self.zoom_badge.setCursor(Qt.CursorShape.PointingHandCursor)
        self.zoom_badge.setToolTip("Click to reset zoom to 100% (⌘0)")
        self.zoom_badge.clicked.connect(self.reset_zoom)
        self.zoom_badge.hide()
        omni_row.addWidget(self.zoom_badge)

        self.bookmark_btn = self._make_icon_btn("☆", "Bookmark this page (⌘D)", self.toggle_bookmark, width=24)
        self.bookmark_btn.setFixedHeight(22)
        omni_row.addWidget(self.bookmark_btn)

        nav_row.addWidget(self.omnibox_frame, 1)

        self.find_btn = self._make_icon_btn("⌕", "Find in page (⌘F)", self.toggle_find_bar, width=26)
        nav_row.addWidget(self.find_btn)

        self.pip_btn = self._make_icon_btn(
            "⧉",
            "Toggle Picture in Picture for this tab (right-click any tab for multi-tab PiP)",
            self.toggle_current_tab_pip,
            width=26,
        )
        self.pip_btn.setCheckable(True)
        nav_row.addWidget(self.pip_btn)

        self.picker_btn = self._make_icon_btn(
            "⌖", "Pick HTML element for chat. Scroll to change depth. Esc cancels.",
            self.toggle_element_picker, width=26,
        )
        self.picker_btn.setAccessibleName("Pick HTML element for chat")
        self.picker_btn.setCheckable(True)
        self.picker_btn.setEnabled(False)
        nav_row.addWidget(self.picker_btn)

        self.menu_btn = self._make_icon_btn("⋮", "Browser menu & DevTools", self._show_browser_menu, width=26)
        nav_row.addWidget(self.menu_btn)

        root.addWidget(self.nav_bar)
        self._bar_controllers = []

        # 3. Thin 2px Loading Progress Bar
        self.progress_bar = QProgressBar(self)
        self.progress_bar.setObjectName("BrowserProgress")
        self.progress_bar.setRange(0, 100)
        self.progress_bar.setTextVisible(False)
        self.progress_bar.setFixedHeight(2)
        self.progress_bar.hide()
        root.addWidget(self.progress_bar)

        # 4. Inline Permission Infobar (hidden unless a site requests Mic/Cam/Geo/Notifications)
        self.perm_bar = QFrame(self)
        self.perm_bar.setObjectName("BrowserInfoBar")
        perm_row = QHBoxLayout(self.perm_bar)
        perm_row.setContentsMargins(10, 6, 10, 6)
        perm_row.setSpacing(8)
        self.perm_label = QLabel("", self.perm_bar)
        self.perm_label.setWordWrap(True)
        self.perm_allow_btn = ResponsiveButton("Allow", icon_name="allow", parent=self.perm_bar, icon_size=13, compact_width=28, text_padding=20)
        self.perm_allow_btn.setProperty("role", "browser_primary")
        self.perm_allow_btn.clicked.connect(lambda: self._resolve_permission(True))
        self.perm_block_btn = ResponsiveButton("Block", icon_name="block", parent=self.perm_bar, icon_size=13, compact_width=28, text_padding=20)
        self.perm_block_btn.setProperty("role", "browser_pill")
        self.perm_block_btn.clicked.connect(lambda: self._resolve_permission(False))
        perm_row.addWidget(self.perm_label, 1)
        perm_row.addWidget(self.perm_allow_btn)
        perm_row.addWidget(self.perm_block_btn)
        self.perm_bar.hide()
        root.addWidget(self.perm_bar)
        self._bar_controllers.append(
            ResponsiveBarController(self.perm_bar, [self.perm_allow_btn, self.perm_block_btn], reserve_width=160, spacing=8, margins=20)
        )

        # 4b. Helpful Google OAuth Embedded-Browser Notice Bar
        self.oauth_bar = QFrame(self)
        self.oauth_bar.setObjectName("BrowserInfoBar")
        oauth_row = QHBoxLayout(self.oauth_bar)
        oauth_row.setContentsMargins(10, 6, 10, 6)
        oauth_row.setSpacing(8)
        self.oauth_label = QLabel(
            "Google blocks OAuth sign-in inside embedded browsers. Sync your logged-in Chrome user or open in your default browser.",
            self.oauth_bar,
        )
        self.oauth_label.setWordWrap(True)
        self.oauth_sync_btn = ResponsiveButton("Sync Chrome User", icon_name="profile", parent=self.oauth_bar, icon_size=13, compact_width=28, text_padding=20)
        self.oauth_sync_btn.setProperty("role", "browser_primary")
        self.oauth_sync_btn.clicked.connect(self.open_chrome_connect_dialog)
        self.oauth_open_btn = ResponsiveButton("Open in Default Browser", icon_name="open_ext", parent=self.oauth_bar, icon_size=13, compact_width=28, text_padding=20)
        self.oauth_open_btn.setProperty("role", "browser_pill")
        self.oauth_open_btn.clicked.connect(self.open_current_externally)
        self.oauth_close_btn = self._make_icon_btn("×", "Dismiss", self.oauth_bar.hide, width=22)
        oauth_row.addWidget(self.oauth_label, 1)
        oauth_row.addWidget(self.oauth_sync_btn)
        oauth_row.addWidget(self.oauth_open_btn)
        oauth_row.addWidget(self.oauth_close_btn)
        self.oauth_bar.hide()
        root.addWidget(self.oauth_bar)
        self._bar_controllers.append(
            ResponsiveBarController(self.oauth_bar, [self.oauth_sync_btn, self.oauth_open_btn], static_widgets=[self.oauth_close_btn], reserve_width=180, spacing=8, margins=20)
        )

        # 4c. Chrome Sync Status Bar
        self.sync_bar = QFrame(self)
        self.sync_bar.setObjectName("BrowserInfoBar")
        sync_row = QHBoxLayout(self.sync_bar)
        sync_row.setContentsMargins(10, 5, 10, 5)
        sync_row.setSpacing(8)
        self.sync_label = QLabel("", self.sync_bar)
        self.sync_label.setWordWrap(True)
        self.sync_close_btn = self._make_icon_btn("×", "Dismiss", self.sync_bar.hide, width=22)
        sync_row.addWidget(self.sync_label, 1)
        sync_row.addWidget(self.sync_close_btn)
        self.sync_bar.hide()
        self._sync_bar_timer.timeout.connect(self.sync_bar.hide)
        root.addWidget(self.sync_bar)
        self._refresh_chrome_button()

        # 4d. AI Browser Control & Instant Take Back Control Bar
        self.ai_control_bar = QFrame(self)
        self.ai_control_bar.setObjectName("BrowserAIControlBar")
        ai_row = QHBoxLayout(self.ai_control_bar)
        ai_row.setContentsMargins(10, 5, 10, 5)
        ai_row.setSpacing(8)
        self.ai_control_dot = QLabel("●", self.ai_control_bar)
        self.ai_control_dot.setObjectName("BrowserAIDot")
        self.ai_control_label = QLabel("AI is controlling this browser", self.ai_control_bar)
        self.ai_control_label.setWordWrap(True)
        self.ai_takeback_btn = QPushButton("Take Back Control", self.ai_control_bar)
        self.ai_takeback_btn.setProperty("role", "browser_primary")
        self.ai_takeback_btn.setCursor(Qt.CursorShape.PointingHandCursor)
        self.ai_takeback_btn.setToolTip("Immediately take back browser control from the AI (or press Esc / click inside the page)")
        self.ai_takeback_btn.clicked.connect(lambda: self.ai_control.reclaim_control("user_button"))
        self.ai_resume_btn = QPushButton("Hand Back to AI", self.ai_control_bar)
        self.ai_resume_btn.setProperty("role", "browser_pill")
        self.ai_resume_btn.setCursor(Qt.CursorShape.PointingHandCursor)
        self.ai_resume_btn.setToolTip("Allow the AI to resume controlling this browser")
        self.ai_resume_btn.clicked.connect(self.ai_control.hand_back_to_ai)
        self.ai_resume_btn.hide()
        self.ai_dismiss_btn = self._make_icon_btn("×", "Dismiss", lambda: self.ai_control.release_control("user_dismissed"), width=22)
        self.ai_dismiss_btn.hide()
        ai_row.addWidget(self.ai_control_dot)
        ai_row.addWidget(self.ai_control_label, 1)
        ai_row.addWidget(self.ai_takeback_btn)
        ai_row.addWidget(self.ai_resume_btn)
        ai_row.addWidget(self.ai_dismiss_btn)
        self.ai_control_bar.hide()
        root.addWidget(self.ai_control_bar)

        # 5. Inline Find-in-Page Bar (Chrome style)
        self.find_bar = QFrame(self)
        self.find_bar.setObjectName("BrowserFindBar")
        find_row = QHBoxLayout(self.find_bar)
        find_row.setContentsMargins(8, 4, 8, 4)
        find_row.setSpacing(4)
        self.find_input = QLineEdit(self.find_bar)
        self.find_input.setObjectName("BrowserFindInput")
        self.find_input.setPlaceholderText("Find in page…")
        self.find_input.setClearButtonEnabled(True)
        self.find_input.textChanged.connect(lambda text: self._run_find(text, backward=False))
        self.find_input.returnPressed.connect(lambda: self._run_find(self.find_input.text(), backward=False))
        self.find_count = QLabel("", self.find_bar)
        self.find_count.setObjectName("BrowserMuted")
        self.find_prev_btn = self._make_icon_btn("‹", "Previous match (⇧↩)", lambda: self._run_find(self.find_input.text(), backward=True), width=24)
        self.find_next_btn = self._make_icon_btn("›", "Next match (↩)", lambda: self._run_find(self.find_input.text(), backward=False), width=24)
        self.find_close_btn = self._make_icon_btn("×", "Close find bar (Esc)", self.close_find_bar, width=24)
        find_row.addWidget(self.find_input, 1)
        find_row.addWidget(self.find_count)
        find_row.addWidget(self.find_prev_btn)
        find_row.addWidget(self.find_next_btn)
        find_row.addWidget(self.find_close_btn)
        self.find_bar.hide()
        root.addWidget(self.find_bar)

        # 6. Tab Content Stack + Floating Hover URL Pill
        self.content_container = QWidget(self)
        content_layout = QVBoxLayout(self.content_container)
        content_layout.setContentsMargins(0, 0, 0, 0)
        content_layout.setSpacing(0)
        self.tab_stack = QStackedWidget(self.content_container)
        content_layout.addWidget(self.tab_stack, 1)
        root.addWidget(self.content_container, 1)

        self.hover_pill = QLabel("", self.content_container)
        self.hover_pill.setObjectName("BrowserHoverPill")
        self.hover_pill.setTextFormat(Qt.TextFormat.PlainText)
        self.hover_pill.hide()
        self.hover_pill.setAttribute(Qt.WidgetAttribute.WA_TransparentForMouseEvents, True)

        # 7. Download Shelf (bottom bar, shown when a file downloads)
        self.download_bar = QFrame(self)
        self.download_bar.setObjectName("BrowserDownloadBar")
        dl_row = QHBoxLayout(self.download_bar)
        dl_row.setContentsMargins(10, 5, 10, 5)
        dl_row.setSpacing(8)
        self.dl_label = QLabel("", self.download_bar)
        self.dl_label.setTextFormat(Qt.TextFormat.PlainText)
        self.dl_reveal_btn = ResponsiveButton(
            "Reveal File", icon_name="folder", parent=self.download_bar,
            icon_size=13, compact_width=28, text_padding=20,
        )
        self.dl_reveal_btn.setToolTip("Reveal in File Browser")
        self.dl_reveal_btn.setAccessibleName("Reveal in File Browser")
        self.dl_reveal_btn.setProperty("role", "browser_pill")
        self.dl_reveal_btn.clicked.connect(self._reveal_last_download)
        self.dl_reveal_btn.hide()
        self.dl_play_btn = QPushButton("Play", self.download_bar)
        self.dl_play_btn.setProperty("role", "browser_pill")
        self.dl_play_btn.clicked.connect(self._play_last_video_download)
        self.dl_play_btn.hide()
        self.dl_close_btn = self._make_icon_btn("×", "Dismiss", self.download_bar.hide, width=22)
        dl_row.addWidget(self.dl_label, 1)
        dl_row.addWidget(self.dl_play_btn)
        dl_row.addWidget(self.dl_reveal_btn)
        dl_row.addWidget(self.dl_close_btn)
        self.download_bar.hide()
        self._last_download_path: Path | None = None
        root.addWidget(self.download_bar)
        self._bar_controllers.append(
            ResponsiveBarController(self.download_bar, [self.dl_reveal_btn], static_widgets=[self.dl_play_btn, self.dl_close_btn], reserve_width=140, spacing=8, margins=20)
        )

    def _bind_shortcuts(self) -> None:
        if self._profile is None:
            return
        ctx = Qt.ShortcutContext.WidgetWithChildrenShortcut
        bindings = [
            ("Ctrl+Shift+R", self.hard_reload_active_tab),
            ("Meta+Ctrl+R", self.empty_cache_and_hard_reload),
            ("Ctrl+D", self.toggle_bookmark),
            ("Ctrl+O", self.pick_local_html_file),
            ("Ctrl+=", self.zoom_in),
            ("Ctrl++", self.zoom_in),
            ("Ctrl+-", self.zoom_out),
            ("Ctrl+0", self.reset_zoom),
            ("Alt+Ctrl+I", self.toggle_devtools),
            ("F12", self.toggle_devtools),
            ("Escape", self._handle_escape),
        ]
        # FileCleaner routes window-level tab shortcuts (⌘T, ⌘W, ⇧⌘T) to the
        # active panel so File Browser tabs and Web Browser tabs never collide.
        if not hasattr(self.app, "new_file_tab"):
            bindings[:0] = [
                ("Ctrl+T", lambda: self.new_tab(switch=True)),
                ("Ctrl+W", self.close_current_tab),
                ("Ctrl+Shift+T", self.reopen_closed_tab),
            ]
        for seq, slot in bindings:
            sc = QShortcut(QKeySequence(seq), self)
            sc.setContext(ctx)
            sc.activated.connect(slot)

    # ------------------------------------------------------------------
    # Theme
    # ------------------------------------------------------------------

    def apply_theme(self) -> None:
        c = self.app.colors
        dark = bool(getattr(self.app, "dark_mode", True))
        self.setStyleSheet(f"""
            #ChromiumBrowserWidget {{
                background: {c["window"]};
            }}
            #BrowserTabStrip {{
                background: {c["heading"]};
                border-bottom: 1px solid {c["line"]};
            }}
            #BrowserTabScroll, #BrowserTabScrollViewport {{
                background: transparent;
                border: none;
            }}
            #BrowserTabScrollBtn {{
                background: transparent;
                border: 1px solid transparent;
                border-radius: 6px;
                padding: 0px;
            }}
            #BrowserTabScrollBtn:hover {{
                background: {c["button_hover"]};
            }}
            #BrowserTabScrollBtn:pressed {{
                background: {c["button_bg"]};
            }}
            #BrowserTabScrollBtn:disabled {{
                background: transparent;
            }}
            {workspace_tab_styles(c)}
            #BrowserNavBar {{
                background: {c["surface"]};
                border-bottom: 1px solid {c["line"]};
            }}
            #BrowserOmnibox {{
                background: {c["window"]};
                border: 1px solid {c["line"]};
                border-radius: 13px;
            }}
            #BrowserOmnibox:focus-within {{
                border: 1px solid {c["accent"]};
            }}
            #BrowserSecurityBadge {{
                color: {c["muted"]};
                font-size: 12px;
                background: transparent;
                padding-right: 2px;
            }}
            #BrowserUrlInput {{
                background: transparent;
                color: {c["text"]};
                border: none;
                font-size: 12px;
                selection-background-color: {c["accent"]};
                selection-color: {c["selected_text"]};
            }}
            #BrowserZoomBadge {{
                background: {c["button_bg"]};
                color: {c["muted"]};
                border: 1px solid {c["button_border"]};
                border-radius: 9px;
                padding: 1px 6px;
                font-size: 10px;
                font-weight: 600;
            }}
            #BrowserZoomBadge:hover {{
                color: {c["text"]};
                background: {c["button_hover"]};
            }}
            QPushButton[role="browser_icon"] {{
                background: transparent;
                color: {c["text"]};
                border: 1px solid transparent;
                border-radius: 6px;
                font-size: 14px;
                font-weight: 500;
                padding: 0px;
            }}
            QPushButton[role="browser_icon"]:hover {{
                background: {c["button_hover"]};
            }}
            QPushButton[role="browser_icon"]:checked {{
                color: {c["accent"]};
                border-color: {c["accent"]};
            }}
            QPushButton[role="browser_icon"]:disabled {{
                color: {c["button_disabled_text"]};
            }}
            QPushButton[role="browser_pill"] {{
                background: {c["button_bg"]};
                color: {c["text"]};
                border: 1px solid {c["button_border"]};
                border-radius: 6px;
                font-size: 11px;
                font-weight: 600;
                padding: 2px 8px;
            }}
            QPushButton[role="browser_pill"][iconOnly="true"] {{
                padding: 2px 5px;
            }}
            QPushButton[role="browser_pill"]:hover {{
                background: {c["button_hover"]};
            }}
            QPushButton[role="browser_pill"][chromeConnected="true"],
            QPushButton[role="browser_pill"][totpMatched="true"] {{
                border-color: {c["accent"]};
            }}
            QPushButton[role="browser_primary"] {{
                background: {c["accent"]};
                color: {c["selected_text"]};
                border: 1px solid {c["accent"]};
                border-radius: 6px;
                font-size: 11px;
                font-weight: 600;
                padding: 3px 10px;
            }}
            QPushButton[role="browser_primary"][iconOnly="true"] {{
                padding: 3px 6px;
            }}
            QPushButton[role="browser_primary"]:hover {{
                background: {c["accent_hover"]};
            }}
            #BrowserProgress {{
                background: transparent;
                border: none;
            }}
            #BrowserProgress::chunk {{
                background: {c["accent"]};
            }}
            #BrowserFindBar, #BrowserInfoBar, #BrowserDownloadBar {{
                background: {c["alternate"]};
                border-bottom: 1px solid {c["line"]};
            }}
            #BrowserDownloadBar {{
                border-bottom: none;
                border-top: 1px solid {c["line"]};
            }}
            #BrowserFindInput {{
                background: {c["window"]};
                color: {c["text"]};
                border: 1px solid {c["line"]};
                border-radius: 6px;
                padding: 3px 8px;
                font-size: 12px;
            }}
            #BrowserFindInput:focus {{
                border-color: {c["accent"]};
            }}
            #BrowserMuted {{
                color: {c["muted"]};
                font-size: 11px;
                background: transparent;
                padding: 0 4px;
            }}
            #BrowserHoverPill {{
                background: {c["surface"]};
                color: {c["muted"]};
                border: 1px solid {c["line"]};
                border-top-right-radius: 6px;
                padding: 2px 8px;
                font-size: 11px;
            }}
            #BrowserPiPPlaceholder {{
                background: {c["window"]};
                border: none;
            }}
            #BrowserPiPPlaceholderTitle {{
                color: {c["text"]};
                font-size: 14px;
                font-weight: 700;
                background: transparent;
            }}
            #BrowserAIControlBar {{
                background: {c["alternate"]};
                border-bottom: 1px solid {c["accent"]};
            }}
            #BrowserAIControlBar[aiState="user_reclaimed"] {{
                border-bottom: 1px solid #F59E0B;
            }}
            #BrowserAIDot {{
                color: #6366F1;
                font-size: 12px;
                background: transparent;
            }}
            #BrowserAIDot[aiState="user_reclaimed"] {{
                color: #F59E0B;
            }}
        """)
        for btn in (self.perm_block_btn, self.oauth_open_btn, self.dl_reveal_btn):
            btn.refresh_icon(c["text"])
        for btn in (self.perm_allow_btn, self.oauth_sync_btn):
            btn.refresh_icon(c["selected_text"])
        self._update_tab_scroll_buttons()
        self._schedule_tab_bar_sync()
        bg_color = QColor(c["window"])
        for tab in self._tabs:
            tab.set_background_color(bg_color)
            if tab.is_newtab:
                self._load_newtab_into(tab)
        for pip_win in self._pip_windows.values():
            pip_win.apply_theme()

    # ------------------------------------------------------------------
    # Tab Management
    # ------------------------------------------------------------------

    def current_tab(self) -> _BrowserTab | None:
        idx = self.tab_bar.currentIndex() if hasattr(self, "tab_bar") else -1
        if 0 <= idx < len(self._bar_tabs):
            return self._bar_tabs[idx]
        return None

    def bar_index_of(self, tab: _BrowserTab) -> int:
        try:
            return self._bar_tabs.index(tab)
        except ValueError:
            return -1

    def select_tab(self, tab: _BrowserTab) -> bool:
        bar_idx = self.bar_index_of(tab)
        if bar_idx >= 0:
            self.tab_bar.setCurrentIndex(bar_idx)
            self.tab_stack.setCurrentWidget(tab)
            self._sync_toolbar_to_tab(tab)
            return True
        if tab in self._pip_windows:
            self.focus_tab_pip(tab)
            return True
        return False

    def new_tab(
        self,
        url: QUrl | str | None = None,
        *,
        switch: bool = True,
        load_newtab_page: bool = True,
        is_file_preview: bool = False,
    ) -> _BrowserTab | None:
        if self._profile is None:
            return None

        tab_id = f"tab-{self._next_tab_seq}"
        self._next_tab_seq += 1
        tab = _BrowserTab(
            self._profile,
            self,
            tab_id=tab_id,
            is_file_preview=is_file_preview,
            parent=self.tab_stack,
        )
        tab.set_background_color(QColor(self.app.colors["window"]))

        view = tab.view
        page = view.page()
        view.urlChanged.connect(lambda u, t=tab: self._on_tab_url_changed(t, u))
        view.titleChanged.connect(lambda title, t=tab: self._on_tab_title_changed(t, title))
        view.iconChanged.connect(lambda icon, t=tab: self._on_tab_icon_changed(t, icon))
        view.loadStarted.connect(lambda t=tab: self._on_tab_load_started(t))
        view.loadProgress.connect(lambda pct, t=tab: self._on_tab_load_progress(t, pct))
        view.loadFinished.connect(lambda ok, t=tab: self._on_tab_load_finished(t, ok))
        page.linkHovered.connect(lambda href, t=tab: self._on_link_hovered(t, href))
        if hasattr(page, "recentlyAudibleChanged"):
            page.recentlyAudibleChanged.connect(lambda _aud, t=tab: self._on_tab_audio_changed(t))
        if hasattr(page, "audioMutedChanged"):
            page.audioMutedChanged.connect(lambda _muted, t=tab: self._on_tab_audio_changed(t))
        if hasattr(page, "findTextFinished"):
            page.findTextFinished.connect(lambda res, t=tab: self._on_find_result(t, res))

        self._tabs.append(tab)
        self._bar_tabs.append(tab)
        self.tab_stack.addWidget(tab)
        default_icon = make_ui_icon("browser", self.app.colors["muted"], 14)
        idx = self.tab_bar.addTab(default_icon, "New Tab")

        if url is not None:
            qurl = url if isinstance(url, QUrl) else normalize_address(str(url))
            if qurl is not None:
                tab.is_newtab = False
                view.setUrl(qurl)
            elif load_newtab_page:
                self._load_newtab_into(tab)
        elif load_newtab_page:
            self._load_newtab_into(tab)

        if switch:
            self.tab_bar.setCurrentIndex(idx)
            self.tab_stack.setCurrentWidget(tab)
            self._sync_toolbar_to_tab(tab)
            if url is None and load_newtab_page:
                QTimer.singleShot(0, self.focus_url_bar)

        self._notify_mcp_ui_state()
        return tab

    def _notify_mcp_ui_state(self) -> None:
        chat = getattr(self.app, "ai_chat", None)
        if chat is not None:
            chat.refresh_browser_context()
        if hasattr(self.app, "publish_ui_state"):
            try:
                self.app.publish_ui_state()
            except Exception:
                pass

    def _on_ai_control_state_changed(self, state: str, message: str) -> None:
        if not hasattr(self, "ai_control_bar"):
            return
        self.ai_control_bar.setProperty("aiState", state)
        self.ai_control_dot.setProperty("aiState", state)
        for w in (self.ai_control_bar, self.ai_control_dot):
            w.style().unpolish(w)
            w.style().polish(w)
        if state == "ai":
            detail = f" — {message}" if message else ""
            self.ai_control_label.setText(f"AI is controlling the browser{detail}")
            self.ai_takeback_btn.show()
            self.ai_resume_btn.hide()
            self.ai_dismiss_btn.hide()
            self.ai_control_bar.show()
        elif state == "user_reclaimed":
            self.ai_control_label.setText(message or "You took back control — AI actions are paused.")
            self.ai_takeback_btn.hide()
            self.ai_resume_btn.show()
            self.ai_dismiss_btn.show()
            self.ai_control_bar.show()
        else:
            self.ai_control_bar.hide()
        self._notify_mcp_ui_state()

    def _load_newtab_into(self, tab: _BrowserTab) -> None:
        tab.is_newtab = True
        markup = _build_newtab_html(
            self.app.colors,
            bool(getattr(self.app, "dark_mode", True)),
            self._bookmarks,
            chromium_version_string(),
        )
        tab.view.setHtml(markup, QUrl(_NEWTAB_URL))
        self._refresh_tab_label(tab, override_title="New Tab")

    def close_tab(self, index: int) -> None:
        if not (0 <= index < len(self._bar_tabs)):
            return
        self.close_tab_widget(self._bar_tabs[index])

    def close_tab_widget(self, tab: _BrowserTab) -> None:
        if tab not in self._tabs:
            return
        if tab in self._pip_windows:
            pip_win = self._pip_windows.pop(tab, None)
            if pip_win is not None:
                pip_win.cleanup_pip()
                pip_win.deleteLater()
            tab.pause_tab_media()
            tab.reattach_from_pip()
            self._refresh_pip_strip_button()
        if self._element_picker is not None and self._element_picker.view is tab.view:
            self._cancel_element_picker()
        url_str = tab.view.url().toString() if tab.view is not None else ""
        if url_str and not tab.is_newtab and url_str != _NEWTAB_URL:
            self._closed_urls.append(url_str)
            if len(self._closed_urls) > 30:
                self._closed_urls.pop(0)

        self._tabs.remove(tab)
        bar_idx = self.bar_index_of(tab)
        if bar_idx >= 0:
            self._bar_tabs.pop(bar_idx)
            self.tab_bar.removeTab(bar_idx)
        self.tab_stack.removeWidget(tab)
        tab.destroy_web_objects()
        tab.deleteLater()

        if not self._bar_tabs:
            if callable(self._on_last_tab_closed):
                self._on_last_tab_closed()
        else:
            cur = self.current_tab()
            if cur is not None:
                self.tab_stack.setCurrentWidget(cur)
                self._sync_toolbar_to_tab(cur)
        self._notify_mcp_ui_state()

    def close_current_tab(self) -> None:
        idx = self.tab_bar.currentIndex()
        if idx >= 0:
            self.close_tab(idx)

    def reopen_closed_tab(self) -> None:
        if self._closed_urls:
            self.new_tab(self._closed_urls.pop(), switch=True)

    def _on_tab_moved(self, from_idx: int, to_idx: int) -> None:
        if 0 <= from_idx < len(self._bar_tabs) and 0 <= to_idx < len(self._bar_tabs):
            tab = self._bar_tabs.pop(from_idx)
            self._bar_tabs.insert(to_idx, tab)
            bar_iter = iter(self._bar_tabs)
            self._tabs = [t if t.in_pip else next(bar_iter) for t in self._tabs]

    def _on_tab_changed(self, index: int) -> None:
        if not (0 <= index < len(self._bar_tabs)):
            return
        tab = self._bar_tabs[index]
        current_page = tab.view.page() if tab.view is not None else None
        pointer_lock_controller().unlock_unless_page(current_page)
        if self._element_picker is not None and self._element_picker.view is not tab.view:
            self._cancel_element_picker()
        self.tab_stack.setCurrentWidget(tab)
        self._sync_toolbar_to_tab(tab)
        self.hover_pill.hide()
        if hasattr(self, "ai_control"):
            self.ai_control._sync_overlays()
        QTimer.singleShot(0, lambda i=index: self._ensure_tab_visible(i))
        self._notify_mcp_ui_state()

    def _schedule_tab_bar_sync(self) -> None:
        if not hasattr(self, "tab_scroll") or self._tab_bar_sync_pending:
            return
        self._tab_bar_sync_pending = True
        QTimer.singleShot(0, self._sync_tab_bar_geometry)

    def _sync_tab_bar_geometry(self) -> None:
        self._tab_bar_sync_pending = False
        if not hasattr(self, "tab_scroll") or not hasattr(self, "tab_bar"):
            return

        vp_w = max(0, self.tab_scroll.viewport().width())
        arrows_visible = not self.tab_scroll_left_btn.isHidden()
        arrow_reserve = (
            self.tab_scroll_left_btn.width()
            + self.tab_scroll_right_btn.width()
            + 2 * self.tab_strip.layout().spacing()
        )
        avail_without_arrows = vp_w + (arrow_reserve if arrows_visible else 0)
        if avail_without_arrows > 0:
            self.tab_bar.set_available_width(avail_without_arrows)

        hint = self.tab_bar.sizeHint()
        h = max(28, hint.height())
        if self.tab_scroll.minimumHeight() != h or self.tab_scroll.maximumHeight() != h:
            self.tab_scroll.setFixedHeight(h)

        overflows = avail_without_arrows > 0 and hint.width() > avail_without_arrows
        if overflows:
            avail_with_arrows = max(1, avail_without_arrows - arrow_reserve)
            self.tab_bar.set_available_width(avail_with_arrows)
            hint = self.tab_bar.sizeHint()

        if overflows != arrows_visible:
            self.tab_scroll_left_btn.setVisible(overflows)
            self.tab_scroll_right_btn.setVisible(overflows)
            vp_w = max(0, avail_without_arrows - (arrow_reserve if overflows else 0))

        target_w = max(vp_w, hint.width())
        if self.tab_bar.width() != target_w or self.tab_bar.height() != h:
            self.tab_bar.resize(target_w, h)
        self._update_tab_scroll_buttons()

    def _update_tab_scroll_buttons(self, *_args) -> None:
        if not hasattr(self, "tab_scroll_left_btn") or not hasattr(self, "tab_scroll"):
            return
        c = self.app.colors
        hbar = self.tab_scroll.horizontalScrollBar()
        val = hbar.value()
        maximum = hbar.maximum()
        can_left = val > hbar.minimum()
        can_right = val < maximum
        self.tab_scroll_left_btn.setEnabled(can_left)
        self.tab_scroll_right_btn.setEnabled(can_right)
        self.tab_scroll_left_btn.setIcon(
            make_ui_icon("back", c["text"] if can_left else c["button_disabled_text"], 12)
        )
        self.tab_scroll_right_btn.setIcon(
            make_ui_icon("forward", c["text"] if can_right else c["button_disabled_text"], 12)
        )

    def _stop_tab_scroll_anim(self) -> None:
        anim = getattr(self, "_tab_scroll_anim", None)
        if anim is not None:
            anim.stop()
            self._tab_scroll_anim = None

    def _scroll_tabs_by(self, direction: int) -> None:
        if not hasattr(self, "tab_scroll"):
            return
        hbar = self.tab_scroll.horizontalScrollBar()
        if hbar.maximum() <= 0:
            return
        step = max(150, int(self.tab_scroll.viewport().width() * 0.55))
        start = hbar.value()
        target = max(hbar.minimum(), min(hbar.maximum(), start + direction * step))
        if target == start:
            return
        self._stop_tab_scroll_anim()
        anim = QVariantAnimation(self)
        anim.setDuration(140)
        anim.setStartValue(start)
        anim.setEndValue(target)
        anim.setEasingCurve(QEasingCurve.Type.OutCubic)
        anim.valueChanged.connect(lambda v: hbar.setValue(int(v)))
        anim.finished.connect(lambda: setattr(self, "_tab_scroll_anim", None))
        self._tab_scroll_anim = anim
        anim.start()

    def _handle_tab_strip_wheel(self, event: QWheelEvent) -> bool:
        if not hasattr(self, "tab_scroll"):
            return False
        hbar = self.tab_scroll.horizontalScrollBar()
        delta = tab_scroll_pixels(event)
        if delta:
            self._stop_tab_scroll_anim()
            hbar.setValue(hbar.value() + delta)
            event.accept()
            return True
        return False

    def _ensure_tab_visible(self, index: int) -> None:
        if not hasattr(self, "tab_scroll") or not (0 <= index < self.tab_bar.count()):
            return
        self._sync_tab_bar_geometry()
        rect = self.tab_bar.tabRect(index)
        if rect.isNull():
            return
        hbar = self.tab_scroll.horizontalScrollBar()
        vp_w = self.tab_scroll.viewport().width()
        if vp_w <= 0 or hbar.maximum() <= 0:
            return
        cur = hbar.value()
        margin = 12
        if rect.left() < cur:
            self._stop_tab_scroll_anim()
            hbar.setValue(max(0, rect.left() - margin))
        elif rect.right() > cur + vp_w:
            self._stop_tab_scroll_anim()
            hbar.setValue(min(hbar.maximum(), rect.right() - vp_w + margin))

    def _refresh_tab_label(self, tab: _BrowserTab, override_title: str | None = None) -> None:
        if tab not in self._tabs or tab.view is None:
            return
        if override_title is not None:
            title = override_title
        elif tab.is_newtab:
            title = "New Tab"
        else:
            raw = tab.view.title().strip()
            if not raw:
                url = tab.view.url()
                raw = Path(url.toLocalFile()).name if url.isLocalFile() else (url.host() or url.toString() or "Loading…")
            title = raw
        bar_idx = self.bar_index_of(tab)
        if bar_idx >= 0:
            page = tab.view.page()
            prefix = ""
            if page is not None:
                if hasattr(page, "isAudioMuted") and page.isAudioMuted():
                    prefix += "🔇 "
                elif hasattr(page, "recentlyAudible") and page.recentlyAudible():
                    prefix += "🔊 "
            display = f"{prefix}{title}"
            self.tab_bar.setTabText(bar_idx, display)
            self.tab_bar.setTabToolTip(bar_idx, f"{title}\n{tab.view.url().toString()}")
        if tab in self._pip_windows:
            self._pip_windows[tab].refresh_info()
        if tab is self.current_tab() and callable(self._on_title_changed):
            self._on_title_changed(title)

    # ------------------------------------------------------------------
    # Navigation & File Opening
    # ------------------------------------------------------------------

    def focus_url_bar(self) -> None:
        if hasattr(self, "url_input"):
            self.url_input.setFocus()
            self.url_input.selectAll()

    def navigate_to(self, raw_address: str, *, new_tab: bool = False) -> None:
        if self._profile is None:
            return
        qurl = normalize_address(raw_address)
        if new_tab or self.current_tab() is None:
            self.new_tab(qurl, switch=True, load_newtab_page=(qurl is None))
            return
        tab = self.current_tab()
        if qurl is None:
            self._load_newtab_into(tab)
            return
        tab.is_newtab = False
        tab.view.setUrl(qurl)
        tab.view.setFocus()

    def open_file(self, path: Path, *, reuse_preview_tab: bool = True) -> None:
        """Open a local HTML / web file directly in Chromium."""
        if self._profile is None:
            return
        resolved = Path(path).expanduser().resolve()
        if not resolved.is_file():
            return
        qurl = QUrl.fromLocalFile(str(resolved))

        if reuse_preview_tab:
            for idx, tab in enumerate(self._bar_tabs):
                if tab.is_file_preview:
                    tab.is_newtab = False
                    self.tab_bar.setCurrentIndex(idx)
                    self.tab_stack.setCurrentWidget(tab)
                    if tab.view.url() != qurl and tab.restore_url != qurl:
                        tab.view.setUrl(qurl)
                    self._sync_toolbar_to_tab(tab)
                    return
            # Reuse an untouched initial New Tab if it is the only docked tab open
            if len(self._bar_tabs) == 1 and self._bar_tabs[0].is_newtab:
                tab = self._bar_tabs[0]
                tab.is_file_preview = True
                tab.is_newtab = False
                tab.view.setUrl(qurl)
                self._sync_toolbar_to_tab(tab)
                return

        self.new_tab(qurl, switch=True, is_file_preview=reuse_preview_tab)

    def pick_local_html_file(self) -> None:
        start_dir = str(getattr(self.app, "path", None) or Path.home())
        file_path, _ = QFileDialog.getOpenFileName(
            self,
            "Open HTML or Web File",
            start_dir,
            "Web & HTML Files (*.html *.htm *.xhtml *.mhtml *.mht *.svg *.pdf);;All Files (*)",
        )
        if file_path:
            self.open_file(Path(file_path), reuse_preview_tab=False)

    def current_url(self) -> QUrl:
        tab = self.current_tab()
        if tab is None or tab.view is None or tab.is_newtab:
            return QUrl()
        return tab.view.url()

    def open_current_externally(self) -> bool:
        url = self.current_url()
        if not url.isValid() or not url.toString():
            return False
        target = url.toLocalFile() if url.isLocalFile() else url.toString()
        if url.isLocalFile():
            _platform_open_path(target)
        else:
            _platform_open_url(target)
        return True

    def _navigate_from_omnibox(self) -> None:
        self.navigate_to(self.url_input.text())

    def can_go_back(self) -> bool:
        tab = self.current_tab()
        return bool(tab is not None and tab.view is not None and tab.view.history().canGoBack())

    def can_go_forward(self) -> bool:
        tab = self.current_tab()
        return bool(tab is not None and tab.view is not None and tab.view.history().canGoForward())

    def go_back(self) -> bool:
        tab = self.current_tab()
        if tab is not None and tab.view is not None and tab.view.history().canGoBack():
            tab.view.back()
            return True
        return False

    def go_forward(self) -> bool:
        tab = self.current_tab()
        if tab is not None and tab.view is not None and tab.view.history().canGoForward():
            tab.view.forward()
            return True
        return False

    def reload_or_stop(self) -> None:
        tab = self.current_tab()
        if tab is None or tab.view is None:
            return
        if tab.is_loading:
            tab.view.stop()
        elif tab.is_newtab:
            self._load_newtab_into(tab)
        else:
            tab.view.reload()

    def reload_active_tab(self) -> None:
        tab = self.current_tab()
        if tab is not None and tab.view is not None:
            if tab.is_newtab:
                self._load_newtab_into(tab)
            else:
                tab.view.reload()

    def hard_reload_active_tab(self) -> None:
        tab = self.current_tab()
        if tab is None or tab.view is None:
            return
        if tab.is_newtab:
            self._load_newtab_into(tab)
            return
        page = tab.view.page()
        if page is not None:
            page.triggerAction(QWebEnginePage.WebAction.ReloadAndBypassCache)
        else:
            tab.view.reload()

    def empty_cache_and_hard_reload(self) -> None:
        tab = self.current_tab()
        if tab is None or tab.view is None:
            return
        if tab.is_newtab:
            self._load_newtab_into(tab)
            return
        if self._profile is not None:
            try:
                self._profile.clearHttpCache()
            except Exception:
                pass

        def _do_hard_reload(target_tab=tab) -> None:
            try:
                if target_tab not in self._tabs or target_tab.view is None:
                    return
                page = target_tab.view.page()
                if page is not None:
                    page.triggerAction(QWebEnginePage.WebAction.ReloadAndBypassCache)
                else:
                    target_tab.view.reload()
            except RuntimeError:
                pass

        QTimer.singleShot(30, _do_hard_reload)

    def _show_reload_menu(self, _pos=None) -> None:
        menu = QMenu(self)
        menu.addAction("Normal Reload\t⌘R", self.reload_active_tab)
        menu.addAction("Hard Reload\t⇧⌘R", self.hard_reload_active_tab)
        menu.addAction("Empty Cache and Hard Reload\t⌃⌘R", self.empty_cache_and_hard_reload)
        pos = self.reload_btn.mapToGlobal(QPoint(0, self.reload_btn.height() + 2))
        menu.exec(pos)

    def go_home(self) -> None:
        tab = self.current_tab()
        if tab is not None:
            self._load_newtab_into(tab)
            self._sync_toolbar_to_tab(tab)

    # ------------------------------------------------------------------
    # Tab Signal Handlers & Toolbar Sync
    # ------------------------------------------------------------------

    def _close_empty_handoff_tab(self, tab: _BrowserTab) -> None:
        if tab in self._bar_tabs and len(self._bar_tabs) > 1:
            self.close_tab_widget(tab)

    def _on_tab_url_changed(self, tab: _BrowserTab, url: QUrl) -> None:
        url_str = url.toString()
        origin = (url.scheme(), url.host(), url.port())
        if tab.site_icon_origin != origin:
            tab.site_icon_origin = origin
            self._set_tab_icon(tab, QIcon())
        if url_str and url_str != _NEWTAB_URL:
            tab.is_newtab = False
            if tab.restore_url is None:
                self._record_history_url(url_str)
        if tab is self.current_tab():
            self._sync_toolbar_to_tab(tab)
            host = url.host().lower()
            if host == "accounts.google.com":
                self.oauth_bar.show()
            elif self.oauth_bar.isVisible():
                self.oauth_bar.hide()
            chat = getattr(self.app, "ai_chat", None)
            if chat is not None:
                chat.refresh_browser_context()

    def _on_tab_title_changed(self, tab: _BrowserTab, _title: str) -> None:
        self._refresh_tab_label(tab)

    def _on_tab_icon_changed(self, tab: _BrowserTab, icon: QIcon) -> None:
        if not icon.isNull():
            self._set_tab_icon(tab, icon)

    def _set_tab_icon(self, tab: _BrowserTab, icon: QIcon) -> None:
        tab.site_icon = icon
        bar_idx = self.bar_index_of(tab)
        if bar_idx >= 0:
            self.tab_bar.setTabIcon(bar_idx, icon)
        pip_win = self._pip_windows.get(tab)
        if pip_win is not None:
            pip_win.refresh_site_icon()

    def _load_tab_favicon(self, tab: _BrowserTab) -> None:
        view = tab.view
        if not view.icon().isNull():
            self._set_tab_icon(tab, view.icon())
            return
        url = view.url()
        origin = tab.site_icon_origin
        if url.scheme() not in ("http", "https") or not url.host() or not tab.site_icon.isNull():
            return
        icon_url = view.iconUrl()

        def needs_icon():
            return tab in self._tabs and tab.site_icon_origin == origin and tab.site_icon.isNull()

        def try_next_icon(candidates):
            if not needs_icon():
                return
            candidate = next(candidates, None)
            if candidate is None:
                return
            request = QNetworkRequest(candidate)
            request.setTransferTimeout(4000)
            reply = self._favicon_network.get(request)
            max_bytes = 512 * 1024

            def finish():
                if not needs_icon():
                    reply.deleteLater()
                    return
                pixmap = QPixmap()
                if reply.error() == QNetworkReply.NetworkError.NoError and reply.bytesAvailable() <= max_bytes:
                    pixmap.loadFromData(reply.readAll())
                reply.deleteLater()
                if pixmap.isNull():
                    try_next_icon(candidates)
                else:
                    self._set_tab_icon(tab, QIcon(pixmap))

            def limit_size(received, total):
                if received > max_bytes or total > max_bytes:
                    reply.abort()

            reply.downloadProgress.connect(limit_size)
            reply.finished.connect(finish)

        def load_declared_icons(links):
            urls = [icon_url]
            if isinstance(links, list):
                urls.extend(QUrl(link) for link in links if isinstance(link, str))
            candidates = []
            for candidate in urls + [url.resolved(QUrl("/favicon.ico"))]:
                web_icon = candidate.scheme() in ("https", "http") and bool(candidate.host())
                inline_icon = candidate.scheme() == "data" and candidate.toString().startswith("data:image/")
                if (web_icon or inline_icon) and candidate not in candidates:
                    candidates.append(candidate)
            try_next_icon(iter(candidates))

        # Use the site's declared icon when Chromium never supplies an icon pixmap.
        view.page().runJavaScript("""
            Array.from(document.querySelectorAll(
                'link[rel~="icon" i], link[rel="apple-touch-icon" i], link[rel="apple-touch-icon-precomposed" i]'
            ), link => link.href).slice(0, 4)
        """, load_declared_icons)

    def _on_tab_load_started(self, tab: _BrowserTab) -> None:
        if tab.view is not None and tab.view.page() is not None:
            pointer_lock_controller().unlock_if_page(tab.view.page())
        tab.is_loading = True
        tab.load_epoch += 1
        tab.load_progress = 8
        if tab is self.current_tab():
            self._cancel_element_picker()
            self._sync_toolbar_to_tab(tab)

    def _on_tab_load_progress(self, tab: _BrowserTab, pct: int) -> None:
        tab.load_progress = max(0, min(100, int(pct)))
        if tab is self.current_tab():
            self.progress_bar.setValue(tab.load_progress)
            self.progress_bar.setVisible(0 < tab.load_progress < 100)

    def _on_tab_load_finished(self, tab: _BrowserTab, _ok: bool) -> None:
        if tab not in self._tabs or tab.view is None:
            return
        tab.is_loading = False
        tab.load_progress = 100
        if _ok:
            self._load_tab_favicon(tab)
        tab.inject_tab_identity()
        tab.telemetry.record_event("load_finished", {"ok": bool(_ok), "url": tab.view.url().toString()})
        if tab.restore_url is not None:
            if _ok and tab.view.url() == tab.restore_url and tab.restore_scroll:
                x, y = tab.restore_scroll
                tab.view.page().runJavaScript(f"window.scrollTo({x}, {y});")
            tab.restore_url = None
            tab.restore_scroll = None
        self._refresh_tab_label(tab)
        if tab is self.current_tab():
            self._sync_toolbar_to_tab(tab)
            if _ok and not self.find_bar.isHidden() and self.find_input.text():
                self._run_find(self.find_input.text())
        self._notify_mcp_ui_state()

    def _sync_toolbar_to_tab(self, tab: _BrowserTab | None) -> None:
        if tab is None or tab.view is None:
            return
        hist = tab.view.history()
        self.back_btn.setEnabled(hist.canGoBack())
        self.fwd_btn.setEnabled(hist.canGoForward())
        self.reload_btn.setText("✕" if tab.is_loading else "↻")
        self.reload_btn.setToolTip(
            "Stop loading (Esc)" if tab.is_loading else "Reload (⌘R) — Right-click for reload options"
        )
        if tab.is_loading and 0 < tab.load_progress < 100:
            self.progress_bar.setValue(tab.load_progress)
            self.progress_bar.show()
        else:
            self.progress_bar.hide()

        url = tab.view.url()
        url_str = "" if tab.is_newtab else url.toString()
        completer_popup_open = (
            hasattr(self, "_completer")
            and self._completer.popup() is not None
            and self._completer.popup().isVisible()
        )
        if not self.url_input.hasFocus() and not completer_popup_open:
            self.url_input.setText(url_str)
            self.url_input.setCursorPosition(0)

        # Security / Origin badge
        scheme = url.scheme().lower() if not tab.is_newtab else ""
        if tab.is_newtab or not scheme:
            self.security_badge.setText("✦")
            self.security_badge.setToolTip("New Tab")
        elif scheme == "https":
            self.security_badge.setText("🔒")
            self.security_badge.setToolTip("Connection is secure (HTTPS)")
        elif scheme == "file":
            self.security_badge.setText("📄")
            self.security_badge.setToolTip("Local file")
        elif scheme == "http":
            self.security_badge.setText("🌐")
            self.security_badge.setToolTip("HTTP (unencrypted)")
        else:
            self.security_badge.setText("🌐")
            self.security_badge.setToolTip(scheme.upper())

        # Bookmark star
        bookmarked = bool(url_str and self._is_bookmarked(url_str))
        self.bookmark_btn.setText("★" if bookmarked else "☆")
        self.bookmark_btn.setStyleSheet(
            "color: #F5B041;" if bookmarked else ""
        )
        self.bookmark_btn.setEnabled(bool(url_str))
        if hasattr(self, "pip_btn"):
            can_pip = bool(not tab.is_newtab and url_str)
            self.pip_btn.setEnabled(can_pip or tab.in_pip)
            self.pip_btn.setChecked(tab.in_pip)
        self.picker_btn.setEnabled(
            callable(self._on_element_picked) and not tab.is_loading and not tab.is_newtab
            and not tab.in_pip and url.scheme() in ("http", "https", "file")
        )

        # Zoom pill & 2FA domain highlight
        self._sync_zoom_badge(tab)
        self._refresh_totp_button(url.host() if not tab.is_newtab else "")

        if callable(self._on_title_changed):
            title = "New Tab" if tab.is_newtab else (tab.view.title().strip() or url.host() or "Web Browser")
            self._on_title_changed(title)

    # ------------------------------------------------------------------
    # Bookmarks, Zoom, Find, DevTools, Clipboard
    # ------------------------------------------------------------------

    def toggle_bookmark(self) -> None:
        tab = self.current_tab()
        if tab is None or tab.view is None or tab.is_newtab:
            return
        url_str = tab.view.url().toString()
        if not url_str or url_str == _NEWTAB_URL:
            return
        norm = url_str.rstrip("/")
        if self._is_bookmarked(url_str):
            self._bookmarks = [b for b in self._bookmarks if str(b.get("url", "")).rstrip("/") != norm]
        else:
            title = tab.view.title().strip() or tab.view.url().host() or Path(tab.view.url().toLocalFile()).name or url_str
            self._bookmarks.insert(0, {"title": title, "url": url_str})
        self._save_bookmarks()
        self._sync_toolbar_to_tab(tab)
        for t in self._tabs:
            if t.is_newtab:
                self._load_newtab_into(t)

    def _sync_zoom_badge(self, tab: _BrowserTab) -> None:
        factor = tab.view.zoomFactor() if tab.view is not None else 1.0
        pct = int(round(factor * 100))
        if pct == 100:
            self.zoom_badge.hide()
        else:
            self.zoom_badge.setText(f"{pct}%")
            self.zoom_badge.show()

    def zoom_in(self) -> None:
        tab = self.current_tab()
        if tab is not None and tab.view is not None:
            tab.view.setZoomFactor(min(4.0, round(tab.view.zoomFactor() + 0.1, 2)))
            self._sync_zoom_badge(tab)

    def zoom_out(self) -> None:
        tab = self.current_tab()
        if tab is not None and tab.view is not None:
            tab.view.setZoomFactor(max(0.25, round(tab.view.zoomFactor() - 0.1, 2)))
            self._sync_zoom_badge(tab)

    def reset_zoom(self) -> None:
        tab = self.current_tab()
        if tab is not None and tab.view is not None:
            tab.view.setZoomFactor(1.0)
            self._sync_zoom_badge(tab)

    def toggle_element_picker(self) -> None:
        if self._element_picker is not None:
            self._cancel_element_picker()
            return
        tab = self.current_tab()
        if tab is None or tab.view is None or not self.picker_btn.isEnabled():
            self.picker_btn.setChecked(False)
            return
        picker = ElementPicker(tab.view, "#2583ff")
        picker.picked.connect(self._attach_element)
        picker.cancelled.connect(self._cancel_element_picker)
        self._element_picker = picker
        self.picker_btn.setChecked(True)

    def _cancel_element_picker(self) -> None:
        picker, self._element_picker = self._element_picker, None
        if picker is not None:
            picker.finish()
            self.picker_btn.setChecked(False)

    def _attach_element(self, element: dict) -> None:
        picker = self._element_picker
        if picker is None:
            return
        try:
            parts = urlsplit(bytes(picker.view.url().toEncoded()).decode("ascii"))
        except ValueError:
            self._cancel_element_picker()
            return
        element["page"] = urlunsplit((parts.scheme, parts.netloc.rsplit("@", 1)[-1], parts.path, "", ""))
        self._cancel_element_picker()
        if callable(self._on_element_picked):
            self._on_element_picked(element)

    def hideEvent(self, event):
        self._cancel_element_picker()
        super().hideEvent(event)

    def toggle_find_bar(self) -> None:
        if self.find_bar.isVisible() and self.find_input.hasFocus():
            self.close_find_bar()
            return
        self.find_bar.show()
        self.find_input.setFocus()
        self.find_input.selectAll()
        if self.find_input.text():
            self._run_find(self.find_input.text(), backward=False)

    def close_find_bar(self) -> None:
        self.find_bar.hide()
        self.find_count.setText("")
        tab = self.current_tab()
        if tab is not None and tab.view is not None:
            tab.view.findText("")
            tab.view.setFocus()

    def find_in_tab(self, text, callback):
        """Use the native Find bar and match counter without moving keyboard focus."""
        tab = self.current_tab()
        if tab is None or tab.view is None:
            callback(None)
            return
        self.find_bar.show()
        with QSignalBlocker(self.find_input):
            self.find_input.setText(text)
        tab.view.page().findText(text, QWebEnginePage.FindFlag(0), callback)

    def _run_find(self, text: str, *, backward: bool = False) -> None:
        tab = self.current_tab()
        if tab is None or tab.view is None:
            return
        if not text:
            tab.view.findText("")
            self.find_count.setText("")
            return
        flags = QWebEnginePage.FindFlag(0)
        if backward:
            flags |= QWebEnginePage.FindFlag.FindBackward
        tab.view.findText(text, flags)

    def _on_find_result(self, tab: _BrowserTab, result) -> None:
        if tab is not self.current_tab() or not self.find_bar.isVisible():
            return
        total = result.numberOfMatches()
        active = result.activeMatch()
        if not self.find_input.text():
            self.find_count.setText("")
        elif total <= 0:
            self.find_count.setText("0 / 0")
        else:
            self.find_count.setText(f"{active} / {total}")

    def toggle_devtools(self) -> None:
        tab = self.current_tab()
        if tab is not None:
            tab.toggle_devtools()

    def view_page_source(self) -> None:
        url = self.current_url()
        if url.isValid() and url.toString():
            self.new_tab(QUrl(f"view-source:{url.toString()}"), switch=True)

    def trigger_web_action(self, action_name: str) -> bool:
        """Forward standard shortcuts (Copy / SelectAll) cleanly to the focused widget or webpage."""
        focused = QApplication.focusWidget()
        if isinstance(focused, QLineEdit):
            if action_name == "copy":
                focused.copy()
                return True
            if action_name == "select_all":
                focused.selectAll()
                return True
        tab = self.current_tab()
        if tab is None or tab.view is None or QWebEnginePage is None:
            return False
        mapping = {
            "copy": QWebEnginePage.WebAction.Copy,
            "select_all": QWebEnginePage.WebAction.SelectAll,
        }
        web_action = mapping.get(action_name)
        if web_action is not None:
            tab.view.triggerPageAction(web_action)
            return True
        return False

    def _handle_escape(self) -> None:
        if pointer_lock_controller().unlock_if_held():
            return
        if hasattr(self, "ai_control") and self.ai_control.state == "ai":
            self.ai_control.reclaim_control("escape_key")
            return
        if self._element_picker is not None:
            self._cancel_element_picker()
            return
        if self.find_bar.isVisible():
            self.close_find_bar()
            return
        tab = self.current_tab()
        if tab is not None and tab.is_loading and tab.view is not None:
            tab.view.stop()

    # ------------------------------------------------------------------
    # Menus
    # ------------------------------------------------------------------

    def _show_browser_menu(self) -> None:
        menu = QMenu(self)
        tab = self.current_tab()

        menu.addAction("New Tab\t⌘T", lambda: self.new_tab(switch=True))
        if self._closed_urls:
            menu.addAction("Reopen Closed Tab\t⇧⌘T", self.reopen_closed_tab)
        menu.addAction("Open Local HTML File…\t⌘O", self.pick_local_html_file)
        menu.addSeparator()

        # Bookmarks submenu
        bm_menu = menu.addMenu("Bookmarks")
        if self._bookmarks:
            for bm in self._bookmarks[:20]:
                title = str(bm.get("title") or bm.get("url"))
                url = str(bm.get("url"))
                bm_menu.addAction(title, lambda u=url: self.navigate_to(u))
        else:
            empty_act = bm_menu.addAction("No bookmarks yet")
            empty_act.setEnabled(False)

        menu.addSeparator()
        menu.addAction("Zoom In\t⌘+", self.zoom_in)
        menu.addAction("Zoom Out\t⌘-", self.zoom_out)
        menu.addAction("Actual Size (100%)\t⌘0", self.reset_zoom)
        menu.addAction("Find in Page…\t⌘F", self.toggle_find_bar)
        menu.addSeparator()

        if tab is not None and (not tab.is_newtab or tab.in_pip):
            pip_label = "Exit Picture in Picture" if tab.in_pip else "Picture in Picture"
            menu.addAction(pip_label, self.toggle_current_tab_pip)
        if self._pip_windows:
            label = "Return All Picture-in-Picture Tabs" if len(self._pip_windows) > 1 else "Return Picture-in-Picture Tab"
            menu.addAction(label, self.dock_all_pip_tabs)
        dev_label = "Hide DevTools\t⌥⌘I" if (tab and tab.devtools_visible) else "Inspect / DevTools\t⌥⌘I"
        menu.addAction(dev_label, self.toggle_devtools)
        menu.addAction("View Page Source", self.view_page_source)
        menu.addAction("Open in Default Browser", self.open_current_externally)
        menu.addSeparator()

        menu.addAction("2FA Authenticator / Autofill…", self.open_totp_authenticator)
        if getattr(self.app, "imaginy_print_bot", None) is not None:
            bot_running = self.app.imaginy_print_bot.is_bot_running()
            bot_label = "Imaginy Print AI Bot (Running)…" if bot_running else "Imaginy Print AI Bot…"
            menu.addAction(bot_label, self.app.open_imaginy_print_bot)
        if getattr(self.app, "notifications", None) is not None:
            nc = self.app.notifications
            unread = sum(1 for item in nc.history if not item.read)
            nc_label = f"Notification Center ({unread})…" if unread else "Notification Center…"
            if nc.dnd:
                nc_label = f"{nc_label} [DND]"
            menu.addAction(nc_label, self._open_notification_center)
        if self._chrome_link:
            who = self._chrome_link.get("display_name") or self._chrome_link.get("email") or "Chrome"
            menu.addAction(f"Chrome User ({who}) — Sync / Settings…", self.open_chrome_connect_dialog)
        else:
            menu.addAction("Connect Chrome User / Sync Cookies…", self.open_chrome_connect_dialog)
        menu.addAction("Clear Cache & Cookies…", self.clear_browsing_data)
        ver_act = menu.addAction(f"Engine: Chromium {chromium_version_string()}")
        ver_act.setEnabled(False)

        pos = self.menu_btn.mapToGlobal(self.menu_btn.rect().bottomRight())
        menu.exec(pos)

    def _show_tab_strip_context_menu(self, pos) -> None:
        menu = QMenu(self)
        menu.addAction("New Tab", lambda: self.new_tab(switch=True))
        if self._closed_urls:
            menu.addAction("Reopen Closed Tab", self.reopen_closed_tab)
        if self._pip_windows:
            menu.addSeparator()
            count = len(self._pip_windows)
            label = f"Restore All Picture-in-Picture Tabs ({count})" if count > 1 else "Restore Picture-in-Picture Tab"
            menu.addAction(label, lambda: self.dock_all_pip_tabs(focus_last=True))
            menu.addAction("Center All Picture-in-Picture Windows", self.center_all_pip_windows)
        menu.exec(self.tab_strip.mapToGlobal(pos))

    def _show_tab_context_menu(self, pos) -> None:
        idx = self.tab_bar.tabAt(pos)
        if not (0 <= idx < len(self._bar_tabs)):
            self._show_tab_strip_context_menu(self.tab_strip.mapFromGlobal(self.tab_bar.mapToGlobal(pos)))
            return
        tab = self._bar_tabs[idx]
        menu = QMenu(self)
        menu.addAction("New Tab", lambda: self.new_tab(switch=True))
        menu.addAction("Reload Tab", lambda t=tab: t.view.reload() if t.view and not t.is_newtab else self._load_newtab_into(t))
        if tab.view is not None and (not tab.is_newtab or tab.in_pip):
            menu.addSeparator()
            menu.addAction("Picture in Picture", lambda t=tab: self.enter_tab_pip(t))
            if self._pip_windows:
                count = len(self._pip_windows)
                label = f"Restore All Picture-in-Picture Tabs ({count})" if count > 1 else "Restore Picture-in-Picture Tab"
                menu.addAction(label, lambda: self.dock_all_pip_tabs(focus_last=True))
                menu.addAction("Center All Picture-in-Picture Windows", self.center_all_pip_windows)
            menu.addSeparator()
            if not tab.is_newtab:
                menu.addAction("Duplicate Tab", lambda u=tab.view.url(): self.new_tab(u, switch=True))
            page = tab.view.page()
            if page is not None and hasattr(page, "isAudioMuted"):
                muted = page.isAudioMuted()
                menu.addAction(
                    "Unmute Tab" if muted else "Mute Tab",
                    lambda p=page, m=not muted: p.setAudioMuted(m),
                )
        elif self._pip_windows:
            menu.addSeparator()
            count = len(self._pip_windows)
            label = f"Restore All Picture-in-Picture Tabs ({count})" if count > 1 else "Restore Picture-in-Picture Tab"
            menu.addAction(label, lambda: self.dock_all_pip_tabs(focus_last=True))
            menu.addAction("Center All Picture-in-Picture Windows", self.center_all_pip_windows)
        menu.addSeparator()
        menu.addAction("Close Tab", lambda i=idx: self.close_tab(i))
        if len(self._bar_tabs) > 1:
            menu.addAction("Close Other Tabs", lambda keep=tab: self._close_other_tabs(keep))
        menu.exec(self.tab_bar.mapToGlobal(pos))

    def _close_other_tabs(self, keep_tab: _BrowserTab) -> None:
        for i in range(len(self._bar_tabs) - 1, -1, -1):
            if self._bar_tabs[i] is not keep_tab:
                self.close_tab(i)

    def clear_browsing_data(self) -> None:
        if self._profile is None:
            return
        try:
            self._profile.clearHttpCache()
            store = self._profile.cookieStore()
            if store is not None:
                store.deleteAllCookies()
        except Exception:
            pass
        self._history_urls.clear()
        self._closed_urls.clear()
        for tab in self._tabs:
            if tab.view is not None:
                tab.view.history().clear()
        self._refresh_completer()
        self.save_workspace()

    # ------------------------------------------------------------------
    # Chrome User / Cookie Sync Integration
    # ------------------------------------------------------------------

    def _load_chrome_link(self) -> dict | None:
        data = read_json(self._chrome_link_path)
        return data if isinstance(data, dict) and data.get("profile_dir_name") else None

    def _save_chrome_link(self, meta: dict | None) -> None:
        self._chrome_link = meta
        try:
            if meta is None:
                self._chrome_link_path.unlink(missing_ok=True)
            else:
                write_json(self._chrome_link_path, meta)
        except OSError:
            pass
        self._refresh_chrome_button()

    def _refresh_chrome_button(self) -> None:
        if not hasattr(self, "chrome_btn"):
            return
        meta = self._chrome_link
        if meta:
            name = str(meta.get("display_name") or "").strip()
            email = str(meta.get("email") or "").strip()
            badge = name
            if not badge or badge.lower() in ("default", "person 1", "your chrome"):
                badge = email.split("@", 1)[0] if email else (name or "Chrome")
            badge = badge[:14]
            synced_str = format_last_sync(meta.get("last_sync"))
            tip_lines = [f"Connected Chrome User: {name or badge}"]
            if email:
                tip_lines.append(email)
            if synced_str:
                tip_lines.append(f"Last synced: {synced_str}")
            tip_lines.append("Click to re-sync cookies or change Chrome profile")
            self.chrome_btn.setText(badge)
            self.chrome_btn.setToolTip("\n".join(tip_lines))
            self.chrome_btn.setProperty("chromeConnected", "true")
        else:
            self.chrome_btn.setText("Chrome")
            self.chrome_btn.setToolTip("Connect your logged-in Google Chrome user & sync cookies")
            self.chrome_btn.setProperty("chromeConnected", "false")
        self.chrome_btn.style().unpolish(self.chrome_btn)
        self.chrome_btn.style().polish(self.chrome_btn)
        if getattr(self, "_bar_controllers", None):
            self._bar_controllers[0].update_layout()

    def _show_sync_notice(self, message: str, *, auto_hide_ms: int = 6500) -> None:
        if not hasattr(self, "sync_bar"):
            return
        self._sync_bar_timer.stop()
        self.sync_label.setText(message)
        self.sync_bar.show()
        if auto_hide_ms > 0:
            self._sync_bar_timer.start(auto_hide_ms)

    def _on_chrome_button_clicked(self) -> None:
        if not self._chrome_link:
            self.open_chrome_connect_dialog()
            return
        meta = self._chrome_link
        menu = QMenu(self)
        who = meta.get("display_name") or meta.get("profile_dir_name") or "Chrome"
        email = meta.get("email") or ""
        header = f"✓ {who} ({email})" if email and email != who else f"✓ {who}"
        hdr_act = menu.addAction(header)
        hdr_act.setEnabled(False)
        synced_str = format_last_sync(meta.get("last_sync"))
        if synced_str:
            ts_act = menu.addAction(f"Last synced: {synced_str}")
            ts_act.setEnabled(False)
        menu.addSeparator()

        menu.addAction("Re-sync All Cookies Now", lambda: self._quick_resync_chrome(current_site_only=False))
        cur_host = self.current_url().host()
        base_domain = registrable_domain(cur_host) if cur_host else ""
        if base_domain:
            menu.addAction(
                f"Sync Current Site Only ({base_domain})",
                lambda: self._quick_resync_chrome(current_site_only=True),
            )
        menu.addAction("Chrome Connection Settings…", self.open_chrome_connect_dialog)
        menu.addSeparator()
        menu.addAction("Disconnect Chrome User", self.disconnect_chrome_profile)

        pos = self.chrome_btn.mapToGlobal(self.chrome_btn.rect().bottomLeft())
        menu.exec(pos)

    def open_chrome_connect_dialog(self) -> None:
        if self._profile is None:
            return
        if self._chrome_connect_dlg is not None:
            self._chrome_connect_dlg.raise_()
            self._chrome_connect_dlg.activateWindow()
            return
        dlg = ChromeConnectDialog(
            self.app,
            current_host=self.current_url().host(),
            linked_meta=self._chrome_link,
            on_synced=self._apply_chrome_sync_result,
            parent=self,
        )
        dlg.setAttribute(Qt.WidgetAttribute.WA_DeleteOnClose, True)
        dlg.finished.connect(self._on_chrome_connect_dlg_closed)
        self._chrome_connect_dlg = dlg
        dlg.show()
        dlg.raise_()
        dlg.activateWindow()

    def _on_chrome_connect_dlg_closed(self, _result: int = 0) -> None:
        self._chrome_connect_dlg = None

    def _quick_resync_chrome(self, *, current_site_only: bool = False) -> None:
        if self._profile is None or not self._chrome_link:
            self.open_chrome_connect_dialog()
            return
        if self._chrome_sync_worker is not None and self._chrome_sync_worker.isRunning():
            return
        meta = self._chrome_link
        domain_filter = self.current_url().host() if current_site_only else None
        method = meta.get("method") or "keychain"

        if method == "cdp":
            port = int(meta.get("cdp_port") or 9222)
            self._show_sync_notice(f"Re-syncing cookies from live Chrome on port {port}…", auto_hide_ms=0)
            worker = ChromeSyncWorker(mode="cdp", cdp_port=port, domain_filter=domain_filter, parent=self)
        else:
            target_profile = None
            for prof in discover_chrome_profiles():
                if (
                    prof.profile_dir_name == meta.get("profile_dir_name")
                    and prof.browser_name == meta.get("browser_name")
                ):
                    target_profile = prof
                    break
            if target_profile is None:
                self.open_chrome_connect_dialog()
                return
            self._show_sync_notice(
                f"Re-syncing cookies from Chrome ({target_profile.display_name})…",
                auto_hide_ms=0,
            )
            worker = ChromeSyncWorker(
                mode="keychain",
                profile=target_profile,
                domain_filter=domain_filter,
                parent=self,
            )

        self._chrome_sync_worker = worker
        worker.finished_ok.connect(self._on_quick_sync_ok)
        worker.failed.connect(self._on_quick_sync_failed)
        worker.start()

    def _on_quick_sync_ok(self, cookies, bookmarks, meta) -> None:
        self._chrome_sync_worker = None
        self._apply_chrome_sync_result(cookies, bookmarks, meta)

    def _on_quick_sync_failed(self, error_message: str) -> None:
        self._chrome_sync_worker = None
        self._show_sync_notice(f"Chrome sync failed: {error_message}", auto_hide_ms=9000)

    def _apply_chrome_sync_result(self, cookies, bookmarks, meta: dict) -> None:
        count, domain_count = apply_cookies_to_profile(self._profile, cookies)
        self._save_chrome_link(meta)

        added_bm = 0
        if bookmarks:
            existing = {str(b.get("url", "")).rstrip("/") for b in self._bookmarks}
            for bm in bookmarks:
                url = str(bm.get("url", "")).strip()
                if url and url.rstrip("/") not in existing:
                    existing.add(url.rstrip("/"))
                    self._bookmarks.append({"title": str(bm.get("title") or url), "url": url})
                    added_bm += 1
            if added_bm:
                self._save_bookmarks()
                for t in self._tabs:
                    if t.is_newtab:
                        self._load_newtab_into(t)

        if hasattr(self, "oauth_bar") and self.oauth_bar.isVisible():
            self.oauth_bar.hide()

        who = meta.get("display_name") or "Chrome"
        email = meta.get("email") or ""
        label = f"{who} ({email})" if email and email != who else who
        parts = [f"Synced {count:,} cookies across {domain_count:,} sites from {label}."]
        if added_bm:
            parts.append(f"Imported {added_bm} bookmarks.")
        self._show_sync_notice(" ".join(parts))

        tab = self.current_tab()
        if tab is not None and tab.view is not None and not tab.is_newtab:
            url = tab.view.url()
            if url.scheme().lower() in ("http", "https"):
                QTimer.singleShot(250, self.reload_active_tab)

    def disconnect_chrome_profile(self) -> None:
        self._save_chrome_link(None)
        self._show_sync_notice("Disconnected Chrome profile link. Use Clear Cache & Cookies in ⋮ to sign out of sites.")

    # ------------------------------------------------------------------
    # Built-in 2FA TOTP Authenticator
    # ------------------------------------------------------------------

    def _refresh_totp_button(self, host: str = "") -> None:
        if not hasattr(self, "totp_btn"):
            return
        matched = bool(host and self._totp_vault.has_matching_domain_hint(host))
        self.totp_btn.setProperty("totpMatched", "true" if matched else "false")
        if matched:
            base = registrable_domain(host) or host
            self.totp_btn.setToolTip(f"2FA rotary code ready for {base} — click to autofill")
        else:
            self.totp_btn.setToolTip("2FA Authenticator — rotating 6-digit codes & autofill")
        self.totp_btn.style().unpolish(self.totp_btn)
        self.totp_btn.style().polish(self.totp_btn)

    def open_totp_authenticator(self) -> None:
        tab = self.current_tab()
        active_view = tab.view if (tab is not None and not tab.is_newtab) else None
        host = self.current_url().host()
        dlg = TOTPAuthenticatorDialog(
            self.app,
            self._totp_vault,
            current_host=host,
            active_view=active_view,
            on_vault_changed=lambda: self._refresh_totp_button(self.current_url().host()),
            parent=self,
        )
        dlg.exec()

    # ------------------------------------------------------------------
    # Chromium Engine Update Check (New Tab)
    # ------------------------------------------------------------------

    @staticmethod
    def _parse_version_tuple(ver: str) -> tuple[int, ...]:
        parts = []
        for token in re.findall(r"\d+", ver or ""):
            parts.append(int(token))
        return tuple(parts)

    @staticmethod
    def _find_python_executable() -> str:
        candidates = (
            Path(sys.prefix) / "bin" / "python3",
            Path("/Library/Frameworks/Python.framework/Versions/Current/bin/python3"),
        )
        for cand in candidates:
            if cand.is_file() and os.access(cand, os.X_OK):
                return str(cand)
        return sys.executable

    def _push_newtab_update_status(self, tab: _BrowserTab, payload: dict) -> None:
        if tab not in self._tabs or not tab.is_newtab or tab.view is None:
            return
        try:
            page = tab.view.page()
            if page is not None:
                page.runJavaScript(
                    f"window.__fcUpdateStatus && window.__fcUpdateStatus({json.dumps(payload)});"
                )
        except RuntimeError:
            pass

    def _check_chromium_update(self, tab: _BrowserTab) -> None:
        try:
            import PySide6
            installed_pyside = getattr(PySide6, "__version__", "") or ""
        except Exception:
            installed_pyside = ""
        chromium_ver = chromium_version_string()

        request = QNetworkRequest(QUrl("https://pypi.org/pypi/PySide6/json"))
        request.setHeader(QNetworkRequest.KnownHeaders.UserAgentHeader, "FileCleaner-Browser/1.0")
        request.setTransferTimeout(8000)
        reply = self._favicon_network.get(request)

        def _on_finished() -> None:
            try:
                err = reply.error()
                raw = bytes(reply.readAll())
            finally:
                reply.deleteLater()

            if err != QNetworkReply.NetworkError.NoError:
                self._push_newtab_update_status(
                    tab,
                    {
                        "state": "error",
                        "message": "Couldn't check for updates (offline or request timed out).",
                    },
                )
                return

            try:
                data = json.loads(raw.decode("utf-8", errors="replace"))
                latest_pyside = str((data.get("info") or {}).get("version") or "").strip()
            except Exception:
                latest_pyside = ""

            if not latest_pyside:
                self._push_newtab_update_status(
                    tab,
                    {"state": "error", "message": "Couldn't read latest release version from PyPI."},
                )
                return

            if installed_pyside and self._parse_version_tuple(latest_pyside) > self._parse_version_tuple(installed_pyside):
                self._push_newtab_update_status(
                    tab,
                    {
                        "state": "update_available",
                        "message": f"Update available: PySide6 {latest_pyside} (installed: {installed_pyside}, Chromium {chromium_ver})",
                    },
                )
            else:
                suffix = f" (PySide6 {installed_pyside} is up to date)" if installed_pyside else ""
                self._push_newtab_update_status(
                    tab,
                    {
                        "state": "up_to_date",
                        "message": f"Up to date — Chromium {chromium_ver}{suffix}",
                    },
                )

        reply.finished.connect(_on_finished)

    def _install_chromium_update(self, tab: _BrowserTab) -> None:
        if self._update_proc is not None and self._update_proc.state() != QProcess.ProcessState.NotRunning:
            return
        py = self._find_python_executable()
        proc = QProcess(self)
        proc.setProcessChannelMode(QProcess.ProcessChannelMode.MergedChannels)
        self._update_proc = proc

        def _on_done(exit_code: int, _exit_status) -> None:
            output = bytes(proc.readAllStandardOutput()).decode("utf-8", errors="replace").strip()
            self._update_proc = None
            proc.deleteLater()
            if exit_code == 0:
                self._push_newtab_update_status(
                    tab,
                    {
                        "state": "updated",
                        "message": "Chromium engine updated! Relaunch File Cleaner to apply.",
                    },
                )
            else:
                last_line = next((ln.strip() for ln in reversed(output.splitlines()) if ln.strip()), "")
                detail = f" ({last_line[:110]})" if last_line else ""
                self._push_newtab_update_status(
                    tab,
                    {
                        "state": "error",
                        "message": f"Update failed{detail}",
                    },
                )

        proc.finished.connect(_on_done)
        proc.start(py, ["-m", "pip", "install", "--upgrade", "PySide6"])

    # ------------------------------------------------------------------
    # Permissions, Hover URL Pill, Downloads, Fullscreen
    # ------------------------------------------------------------------

    @staticmethod
    def _friendly_permission_name(raw_name: str) -> str:
        mapping = {
            "MediaAudioCapture": "Microphone",
            "MediaVideoCapture": "Camera",
            "MediaAudioVideoCapture": "Camera & Microphone",
            "DesktopVideoCapture": "Screen Sharing",
            "DesktopAudioVideoCapture": "Screen & Audio Sharing",
            "Notifications": "Notifications",
            "Geolocation": "Location",
            "ClipboardReadWrite": "Clipboard",
        }
        return mapping.get(raw_name, raw_name)

    def _show_next_permission(self) -> None:
        if self._pending_permission is not None or not self._permission_queue:
            return
        item = self._permission_queue.pop(0)
        self._pending_permission = item
        if item[0] == "modern":
            permission = item[1]
            origin = permission.origin().host() or permission.origin().toString()
            ptype = self._friendly_permission_name(str(permission.permissionType()).split(".")[-1])
            self.perm_label.setText(f"{origin} wants permission to use {ptype}.")
        else:
            _, _page, origin, feature = item
            host = origin.host() or origin.toString()
            fname = self._friendly_permission_name(str(feature).split(".")[-1])
            self.perm_label.setText(f"{host} wants permission to use {fname}.")
        self.perm_bar.show()

    def _queue_permission(self, permission) -> None:
        self._permission_queue.append(("modern", permission))
        self._show_next_permission()

    def _queue_legacy_permission(self, page, origin: QUrl, feature) -> None:
        self._permission_queue.append(("legacy", page, origin, feature))
        self._show_next_permission()

    def _resolve_permission(self, allow: bool) -> None:
        pending = self._pending_permission
        self._pending_permission = None
        if not self._permission_queue:
            self.perm_bar.hide()
        if pending is None:
            return
        try:
            if pending[0] == "modern":
                if allow:
                    pending[1].grant()
                else:
                    pending[1].deny()
            elif pending[0] == "legacy":
                _, page, origin, feature = pending
                policy = (
                    QWebEnginePage.PermissionPolicy.PermissionGrantedByUser
                    if allow
                    else QWebEnginePage.PermissionPolicy.PermissionDeniedByUser
                )
                page.setFeaturePermission(origin, feature, policy)
        except Exception:
            pass
        if self._permission_queue:
            self._show_next_permission()

    @staticmethod
    def _normalized_origin(raw_url: str) -> str:
        parsed = urlsplit((raw_url or "").strip())
        if not parsed.scheme:
            return ""
        if parsed.scheme.lower() == "file":
            return "file://"
        netloc = parsed.netloc.lower()
        return f"{parsed.scheme.lower()}://{netloc}" if netloc else ""

    def _record_web_notification_meta(self, tab: _BrowserTab, meta: dict) -> None:
        now = time.monotonic()
        self._recent_notif_meta = [
            entry for entry in self._recent_notif_meta if now - entry.get("ts", 0.0) <= 15.0
        ][-23:]
        origin = str(meta.get("origin") or "")
        if not origin and tab.view is not None:
            origin = self._normalized_origin(tab.view.url().toString())
        self._recent_notif_meta.append({
            "ts": now,
            "origin": self._normalized_origin(origin) or origin,
            "title": str(meta.get("title") or ""),
            "body": str(meta.get("body") or ""),
            "tag": str(meta.get("tag") or ""),
            "meta": meta,
            "tab": tab,
        })

    def _match_web_notification_meta(
        self,
        origin: str,
        title: str,
        message: str,
        tag: str,
    ) -> tuple[dict | None, _BrowserTab | None]:
        now = time.monotonic()
        self._recent_notif_meta = [
            entry for entry in self._recent_notif_meta if now - entry.get("ts", 0.0) <= 15.0
        ]
        norm_origin = self._normalized_origin(origin)
        matched_idx = None

        if tag:
            for idx in range(len(self._recent_notif_meta) - 1, -1, -1):
                entry = self._recent_notif_meta[idx]
                if entry["origin"] == norm_origin and entry["tag"] == tag:
                    matched_idx = idx
                    break
        if matched_idx is None:
            for idx in range(len(self._recent_notif_meta) - 1, -1, -1):
                entry = self._recent_notif_meta[idx]
                if entry["origin"] == norm_origin and entry["title"] == title and entry["body"] == message:
                    matched_idx = idx
                    break
        if matched_idx is None:
            for idx in range(len(self._recent_notif_meta) - 1, -1, -1):
                entry = self._recent_notif_meta[idx]
                if entry["origin"] == norm_origin and entry["title"] == title:
                    matched_idx = idx
                    break

        if matched_idx is not None:
            picked = self._recent_notif_meta.pop(matched_idx)
            tab = picked.get("tab")
            if tab not in self._tabs:
                tab = None
            return picked.get("meta"), tab

        for tab in self._tabs:
            if tab.view is not None and self._normalized_origin(tab.view.url().toString()) == norm_origin:
                return None, tab
        return None, None

    def _on_web_notification(self, notification) -> None:
        nc = getattr(self.app, "notifications", None)
        if nc is None:
            try:
                notification.show()
            except Exception:
                pass
            return
        try:
            origin = notification.origin().toString()
        except Exception:
            origin = ""
        try:
            title = str(notification.title() or "")
        except Exception:
            title = ""
        try:
            message = str(notification.message() or "")
        except Exception:
            message = ""
        try:
            tag = str(notification.tag() or "")
        except Exception:
            tag = ""

        meta, tab = self._match_web_notification_meta(origin, title, message, tag)
        nc.present_web_notification(notification, browser=self, meta=meta, tab=tab)

    def focus_tab_for_origin(self, origin: str, *, tab_id: str | None = None) -> None:
        if hasattr(self.app, "open_web_browser_panel"):
            self.app.open_web_browser_panel(focus_url=False)
        target: _BrowserTab | None = None
        if tab_id:
            for t in self._tabs:
                if t.tab_id == tab_id:
                    target = t
                    break
        if target is None and origin:
            norm_origin = self._normalized_origin(origin)
            for t in self._tabs:
                if t.view is not None and self._normalized_origin(t.view.url().toString()) == norm_origin:
                    target = t
                    break
        if target is None:
            return
        if target.in_pip and target in self._pip_windows:
            pip_win = self._pip_windows[target]
            pip_win.showNormal()
            pip_win.raise_()
            pip_win.activateWindow()
            return
        if target in self._bar_tabs:
            self.tab_bar.setCurrentIndex(self._bar_tabs.index(target))
            if target.view is not None:
                target.view.setFocus()

    def _open_notification_center(self) -> None:
        nc = getattr(self.app, "notifications", None)
        if nc is not None:
            nc.show_popover(anchor=self.menu_btn)

    def _on_link_hovered(self, tab: _BrowserTab, href: str) -> None:
        if tab is not self.current_tab():
            return
        if not href:
            self.hover_pill.hide()
            return
        display = href if len(href) <= 96 else f"{href[:93]}…"
        self.hover_pill.setText(display)
        self.hover_pill.adjustSize()
        max_w = max(120, self.content_container.width() - 24)
        if self.hover_pill.width() > max_w:
            self.hover_pill.setFixedWidth(max_w)
        y = max(0, self.content_container.height() - self.hover_pill.height())
        self.hover_pill.move(0, y)
        self.hover_pill.raise_()
        self.hover_pill.show()

    _IMAGE_DOWNLOAD_SUFFIXES = {
        ".png", ".jpg", ".jpeg", ".webp", ".gif", ".bmp", ".tif", ".tiff",
        ".svg", ".ico", ".heic", ".heif", ".avif", ".jfif", ".apng",
    }
    _IMAGE_MIME_TO_EXT = {
        "image/png": ".png",
        "image/jpeg": ".jpg",
        "image/jpg": ".jpg",
        "image/webp": ".webp",
        "image/gif": ".gif",
        "image/svg+xml": ".svg",
        "image/avif": ".avif",
        "image/bmp": ".bmp",
        "image/tiff": ".tiff",
        "image/heic": ".heic",
        "image/heif": ".heif",
        "image/x-icon": ".ico",
        "image/vnd.microsoft.icon": ".ico",
    }

    @classmethod
    def _is_image_download(cls, download, suggested: str) -> bool:
        mime = (download.mimeType() or "").split(";", 1)[0].strip().lower()
        if mime.startswith("image/"):
            return True
        if Path(suggested).suffix.lower() in cls._IMAGE_DOWNLOAD_SUFFIXES:
            return True
        url = download.url()
        if url.toString().lower().startswith("data:image/"):
            return True
        if Path(url.path()).suffix.lower() in cls._IMAGE_DOWNLOAD_SUFFIXES:
            return True
        return False

    @classmethod
    def _ensure_image_extension(cls, download, suggested: str) -> str:
        if Path(suggested).suffix:
            return suggested
        mime = (download.mimeType() or "").split(";", 1)[0].strip().lower()
        ext = cls._IMAGE_MIME_TO_EXT.get(mime)
        if not ext:
            url_str = download.url().toString().lower()
            if url_str.startswith("data:image/"):
                subtype = url_str[len("data:image/"):].split(";", 1)[0].split(",", 1)[0]
                ext = cls._IMAGE_MIME_TO_EXT.get(f"image/{subtype}")
        return f"{suggested}{ext}" if ext else suggested

    @staticmethod
    def _unique_download_path(directory: Path, filename: str) -> Path:
        candidate = directory / filename
        if not candidate.exists() and not candidate.is_symlink():
            return candidate
        stem = candidate.stem
        suffix = candidate.suffix
        index = 1
        while True:
            alt = directory / f"{stem} ({index}){suffix}"
            if not alt.exists() and not alt.is_symlink():
                return alt
            index += 1

    def _active_explorer_folder(self) -> Path | None:
        folder = getattr(self.app, "path", None)
        if isinstance(folder, Path) and folder.is_dir():
            return folder
        if hasattr(self.app, "current_file_tab"):
            tab = self.app.current_file_tab()
            tab_path = getattr(tab, "path", None)
            if isinstance(tab_path, Path) and tab_path.is_dir():
                return tab_path
        return None

    def _prompt_download_path(self, suggested: str, default_dir: Path) -> Path | None:
        active_folder = self._active_explorer_folder()
        if active_folder is None:
            try:
                default_dir.mkdir(parents=True, exist_ok=True)
            except OSError:
                pass
            return self._unique_download_path(default_dir, suggested)

        try:
            same_as_downloads = active_folder.resolve() == default_dir.resolve()
        except OSError:
            same_as_downloads = active_folder == default_dir
        if same_as_downloads:
            return self._unique_download_path(active_folder, suggested)

        box = QMessageBox(self)
        box.setIcon(QMessageBox.Icon.Question)
        box.setWindowTitle("Download File")
        box.setText(f"Where would you like to download “{suggested}”?")
        box.setInformativeText(f"Downloads folder: {default_dir}\nActive folder: {active_folder}")
        folder_label = active_folder.name or str(active_folder)
        active_btn = box.addButton(f"Active Folder (“{folder_label}”)", QMessageBox.ButtonRole.AcceptRole)
        downloads_btn = box.addButton("Downloads Folder", QMessageBox.ButtonRole.ActionRole)
        box.addButton("Cancel", QMessageBox.ButtonRole.RejectRole)
        box.setDefaultButton(active_btn)
        box.exec()

        clicked = box.clickedButton()
        if clicked == active_btn:
            return self._unique_download_path(active_folder, suggested)
        if clicked == downloads_btn:
            try:
                default_dir.mkdir(parents=True, exist_ok=True)
            except OSError:
                pass
            return self._unique_download_path(default_dir, suggested)
        return None

    def _on_download_requested(self, download) -> None:
        suggested = download.downloadFileName() or "download"
        page = download.page()
        whatsapp_blob = download.url().toString().startswith("blob:https://web.whatsapp.com/")
        whatsapp = whatsapp_blob or bool(page and self._normalized_origin(page.url().toString()) == "https://web.whatsapp.com")
        if (
            WhatsAppVideoDialog is not None
            and whatsapp
            and suggested == PREVIEW_FILENAME
            and whatsapp_blob
        ):
            self._play_whatsapp_preview_download(download)
            return
        playable = (
            WhatsAppVideoDialog is not None and whatsapp
            and (download.mimeType().startswith("video/") or Path(suggested).suffix.lower() in {".mp4", ".mov", ".webm", ".m4v", ".3gp"})
        )
        default_dir = Path.home() / "Downloads"
        if self._is_image_download(download, suggested):
            suggested = self._ensure_image_extension(download, suggested)
        dest_path = self._prompt_download_path(suggested, default_dir)
        if dest_path is None:
            download.cancel()
            return
        download.setDownloadDirectory(str(dest_path.parent))
        download.setDownloadFileName(dest_path.name)
        self._active_downloads.append(download)
        self._last_download_path = dest_path
        self.dl_reveal_btn.hide()
        self.dl_play_btn.hide()
        self.dl_label.setText(f"Downloading {dest_path.name}…")
        self.download_bar.show()

        if hasattr(download, "receivedBytesChanged"):
            def _on_progress(d=download, name=dest_path.name):
                rec = d.receivedBytes()
                tot = d.totalBytes()
                if tot > 0 and self._last_download_path == dest_path:
                    pct = int(min(100, (rec * 100) // tot))
                    self.dl_label.setText(f"Downloading {name}… {pct}%")
            download.receivedBytesChanged.connect(_on_progress)

        if hasattr(download, "stateChanged"):
            def _on_state(state, d=download, path=dest_path):
                if state == QWebEngineDownloadRequest.DownloadState.DownloadCompleted:
                    if self._last_download_path == path:
                        self.dl_label.setText(f"Downloaded {path.name}")
                        self.dl_reveal_btn.show()
                        self.dl_play_btn.setVisible(playable)
                    if getattr(self.app, "path", None) == path.parent:
                        self.app.pending_select_name = path.name
                        if hasattr(self.app, "start_scan"):
                            self.app.start_scan(force=True)
                    for _tab, _window, view in getattr(self.app, "_file_tab_pip_windows", {}).values():
                        if getattr(view, "current_path", None) == path.parent:
                            view.refresh()
                    if playable:
                        WhatsAppVideoDialog(path, self).open()
                    if hasattr(self.app, "notify") and NotificationAction is not None:
                        def _reveal(p=path):
                            self._reveal_download(p)

                        def _preview(p=path):
                            if p.exists():
                                self.app.preview_external_file(p)

                        size_str = ""
                        try:
                            b = path.stat().st_size if path.exists() else d.totalBytes()
                            if b > 0:
                                if b >= 1024 * 1024:
                                    size_str = f" · {b / (1024 * 1024):.1f} MB"
                                elif b >= 1024:
                                    size_str = f" · {b / 1024:.0f} KB"
                                else:
                                    size_str = f" · {b} B"
                        except OSError:
                            pass
                        self.app.notify(
                            "Download Complete",
                            f"{path.name}{size_str}",
                            subtitle=path.parent.name or "Downloads",
                            origin="app://file-cleaner/downloads",
                            file_path=path,
                            actions=[
                                NotificationAction("reveal", "Reveal File", callback=_reveal, primary=True),
                                NotificationAction("open", "Preview", callback=_preview),
                            ],
                            on_click=_reveal,
                        )
                elif state in (
                    QWebEngineDownloadRequest.DownloadState.DownloadCancelled,
                    QWebEngineDownloadRequest.DownloadState.DownloadInterrupted,
                ) and self._last_download_path == path:
                    self.dl_label.setText(f"Download failed or cancelled: {path.name}")
                    self.dl_reveal_btn.hide()
                    self.dl_play_btn.hide()
            download.stateChanged.connect(_on_state)
        download.accept()

    def _play_last_video_download(self) -> None:
        path = self._last_download_path
        if WhatsAppVideoDialog is not None and path is not None and path.is_file():
            WhatsAppVideoDialog(path, self).open()

    def _play_whatsapp_preview_download(self, download) -> None:
        try:
            scratch = TemporaryDirectory(prefix="file-cleaner-video-")
        except OSError:
            download.cancel()
            return
        path = Path(scratch.name) / "WhatsApp video.mp4"
        state = QWebEngineDownloadRequest.DownloadState
        self._last_download_path = None
        self.dl_play_btn.hide()
        self.dl_reveal_btn.hide()
        self.dl_label.setText("Preparing WhatsApp video…")
        self.download_bar.show()

        def finished(current):
            if current == state.DownloadCompleted:
                if self._last_download_path is None:
                    self.download_bar.hide()
                WhatsAppVideoDialog(path, self, scratch).open()
            elif current in (state.DownloadCancelled, state.DownloadInterrupted):
                scratch.cleanup()
                if self._last_download_path is None:
                    self.dl_label.setText("Video unavailable. Use Download in WhatsApp’s media viewer to save and play it.")

        download.setDownloadDirectory(str(path.parent))
        download.setDownloadFileName(path.name)
        download.stateChanged.connect(finished)
        download.accept()

    def _reveal_last_download(self) -> None:
        if self._last_download_path is not None:
            self._reveal_download(self._last_download_path)

    def _reveal_download(self, path: Path) -> None:
        if path.exists():
            self.app.reveal_in_browser(path)

    def _set_web_fullscreen(self, enabled: bool) -> None:
        win = self.window()
        if win is None:
            return
        if enabled:
            self._was_maximized_before_fs = win.isMaximized()
            win.showFullScreen()
        else:
            if self._was_maximized_before_fs:
                win.showMaximized()
            else:
                win.showNormal()

    # ------------------------------------------------------------------
    # Drag & Drop HTML files + Middle-Click tab close
    # ------------------------------------------------------------------

    def eventFilter(self, obj, event):
        if obj is getattr(self, "tab_strip", None):
            if event.type() == QEvent.Type.Wheel and self._handle_tab_strip_wheel(event):
                return True
        if obj is getattr(self, "tab_bar", None):
            if event.type() == QEvent.Type.MouseButtonRelease and event.button() == Qt.MouseButton.MiddleButton:
                idx = self.tab_bar.tabAt(event.position().toPoint())
                if idx >= 0:
                    self.close_tab(idx)
                    return True
            if event.type() == QEvent.Type.MouseButtonDblClick and event.button() == Qt.MouseButton.LeftButton:
                idx = self.tab_bar.tabAt(event.position().toPoint())
                if idx < 0:
                    self.new_tab(switch=True)
                    return True
        return super().eventFilter(obj, event)

    @staticmethod
    def _extract_droppable_urls(mime_data) -> tuple[list[Path], list[QUrl]]:
        files: list[Path] = []
        web_urls: list[QUrl] = []
        if mime_data is None or not mime_data.hasUrls():
            return files, web_urls
        for url in mime_data.urls():
            if url.isLocalFile():
                path = Path(url.toLocalFile())
                if path.suffix.lower() in BROWSABLE_FILE_EXTENSIONS and path.is_file():
                    files.append(path)
            elif url.scheme().lower() in ("http", "https"):
                web_urls.append(url)
        return files, web_urls

    @classmethod
    def _has_droppable_urls(cls, mime_data) -> bool:
        files, web_urls = cls._extract_droppable_urls(mime_data)
        return bool(files or web_urls)

    def _handle_dropped_urls(self, mime_data, *, target_tab: "_BrowserTab | None" = None) -> bool:
        files, web_urls = self._extract_droppable_urls(mime_data)
        if not files and not web_urls:
            return False
        reuse_tab = target_tab if (target_tab is not None and target_tab.is_newtab and target_tab.view is not None) else None
        if reuse_tab is None:
            cur = self.current_tab()
            if cur is not None and cur.is_newtab and cur.view is not None:
                reuse_tab = cur

        for path in files:
            resolved = path.expanduser().resolve()
            qurl = QUrl.fromLocalFile(str(resolved))
            if reuse_tab is not None:
                reuse_tab.is_newtab = False
                reuse_tab.view.setUrl(qurl)
                reuse_tab.view.setFocus()
                self._sync_toolbar_to_tab(reuse_tab)
                reuse_tab = None
            else:
                self.open_file(resolved, reuse_preview_tab=False)

        for url in web_urls:
            if reuse_tab is not None:
                reuse_tab.is_newtab = False
                reuse_tab.view.setUrl(url)
                reuse_tab.view.setFocus()
                self._sync_toolbar_to_tab(reuse_tab)
                reuse_tab = None
            else:
                self.new_tab(url, switch=True)
        return True

    def dragEnterEvent(self, event):
        if self._has_droppable_urls(event.mimeData()):
            event.acceptProposedAction()
            return
        super().dragEnterEvent(event)

    def dragMoveEvent(self, event):
        if self._has_droppable_urls(event.mimeData()):
            event.acceptProposedAction()
            return
        super().dragMoveEvent(event)

    def dropEvent(self, event):
        if self._handle_dropped_urls(event.mimeData()):
            event.acceptProposedAction()
            return
        super().dropEvent(event)

    # ------------------------------------------------------------------
    # Multi-Tab Picture in Picture & Media State
    # ------------------------------------------------------------------

    def _on_tab_audio_changed(self, tab: _BrowserTab) -> None:
        self._refresh_tab_label(tab)
        if tab in self._pip_windows:
            self._pip_windows[tab].refresh_info()

    def _probe_tabs_media_state(self) -> None:
        js = r"""
        (() => {
          const els = Array.from(document.querySelectorAll("video, audio"));
          const playing = els.some(el => !el.paused && !el.ended && el.readyState >= 2);
          let metaTitle = "";
          try {
            const m = navigator.mediaSession && navigator.mediaSession.metadata;
            if (m && m.title) {
              metaTitle = m.artist ? (m.title + " — " + m.artist) : m.title;
            }
          } catch (e) {}
          return { playing, metaTitle };
        })();
        """
        for tab in list(self._tabs):
            if tab.is_newtab or tab.is_loading or tab.view is None or tab.view.page() is None:
                continue
            page = tab.view.page()
            pip_win = self._pip_windows.get(tab)
            if pip_win is not None:
                pip_win.sync_video_spotlight()

            def _apply_probe(res, t=tab):
                if not isinstance(res, dict) or t not in self._tabs:
                    return
                t.has_playing_dom_media = bool(res.get("playing"))
                new_meta = str(res.get("metaTitle") or "").strip()
                if new_meta != t.media_title:
                    t.media_title = new_meta
                    if t in self._pip_windows:
                        self._pip_windows[t].refresh_info()

            try:
                if QWebEngineScript is not None:
                    page.runJavaScript(js, QWebEngineScript.ScriptWorldId.ApplicationWorld, _apply_probe)
                else:
                    page.runJavaScript(js, _apply_probe)
            except Exception:
                pass

    def is_tab_playing_media(self, tab: _BrowserTab) -> bool:
        if tab is None or tab.is_newtab or tab.view is None or tab.view.page() is None:
            return False
        page = tab.view.page()
        audible = bool(hasattr(page, "recentlyAudible") and page.recentlyAudible())
        return audible or tab.has_playing_dom_media

    def _pip_host_widget(self) -> QWidget:
        central = self.app.centralWidget() if hasattr(self.app, "centralWidget") else None
        return central if central is not None else self.window()

    def _refresh_pip_strip_button(self) -> None:
        if not hasattr(self, "pip_restore_btn"):
            return
        count = len(self._pip_windows)
        if count > 0:
            self.pip_restore_btn.setText(f"⧉ {count}")
            noun = "tab" if count == 1 else "tabs"
            self.pip_restore_btn.setToolTip(
                f"{count} Picture-in-Picture {noun} active — click to restore all to browser tabs"
            )
            self.pip_restore_btn.show()
        else:
            self.pip_restore_btn.hide()

    def center_all_pip_windows(self) -> None:
        for slot_idx, pip_win in enumerate(self._pip_windows.values()):
            pip_win.center_on_screen(slot_idx)
            pip_win.show()
            pip_win.raise_()

    def _on_pip_window_state_changed(self, pip_win: BrowserPiPWindow) -> None:
        self._last_pip_window_state = pip_win.window_state()

    def enter_tab_pip(
        self,
        tab: _BrowserTab,
        *,
        auto_triggered: bool = False,
        anchor_global_pos: QPoint | None = None,
        drag_detach: bool = False,
        saved_window_state: dict | None = None,
    ) -> BrowserPiPWindow | None:
        if tab is None or tab not in self._tabs or tab.view is None or tab.is_newtab:
            return None
        existing = self._pip_windows.get(tab)
        if existing is not None:
            if anchor_global_pos is not None:
                existing.move_for_drag(anchor_global_pos)
            else:
                existing.center_on_screen(0)
            existing.show()
            existing.raise_()
            return existing

        if self._element_picker is not None and self._element_picker.view is tab.view:
            self._cancel_element_picker()

        host = self._pip_host_widget()
        if host is None:
            return None

        slot_idx = len(self._pip_windows)
        pip_win = BrowserPiPWindow(
            host,
            self.app,
            tab,
            on_dock_back=lambda t: self.exit_tab_pip(t, focus_tab=True, pause_media=False),
            on_close_pip=lambda t: self.exit_tab_pip(t, focus_tab=False, pause_media=True),
            slot_index=slot_idx,
            anchor_global_pos=anchor_global_pos,
            on_state_changed=self._on_pip_window_state_changed,
        )

        view = tab.detach_for_pip()
        if view is None:
            pip_win.deleteLater()
            return None

        # Attach view to the PiP window before hiding the host tab container
        self._pip_windows[tab] = pip_win
        pip_win.attach_view(view)

        # Remove the tab from the top tab bar while it is floating in Picture in Picture
        bar_idx = self.bar_index_of(tab)
        if bar_idx >= 0:
            tab._pip_bar_index = bar_idx
            self._bar_tabs.pop(bar_idx)
            self.tab_bar.removeTab(bar_idx)
        self.tab_stack.removeWidget(tab)
        tab.hide()

        if self._bar_tabs:
            cur = self.current_tab()
            if cur is not None:
                self.tab_stack.setCurrentWidget(cur)
                self._sync_toolbar_to_tab(cur)
        elif not auto_triggered:
            self.new_tab(switch=True, load_newtab_page=True)

        use_saved = saved_window_state if saved_window_state is not None else (
            self._last_pip_window_state if (anchor_global_pos is None and slot_idx == 0) else None
        )
        pip_win.show_for_open(
            slot_index=slot_idx,
            anchor_global_pos=anchor_global_pos,
            drag_detach=drag_detach,
            saved_window_state=use_saved,
            apply_mini=(saved_window_state is not None),
        )

        self._refresh_pip_strip_button()
        self._notify_mcp_ui_state()
        if hasattr(self.app, "schedule_pip_workspace_save"):
            self.app.schedule_pip_workspace_save()
        return pip_win

    def exit_tab_pip(
        self,
        tab: _BrowserTab,
        *,
        focus_tab: bool = False,
        pause_media: bool = False,
    ) -> None:
        pip_win = self._pip_windows.pop(tab, None)
        if pip_win is not None:
            self._last_pip_window_state = pip_win.window_state()
            pip_win.cleanup_pip()
            pip_win.deleteLater()

        if tab in self._tabs:
            if pause_media:
                tab.pause_tab_media()
            tab.reattach_from_pip()
            if self.tab_stack.indexOf(tab) < 0:
                self.tab_stack.addWidget(tab)
            if tab not in self._bar_tabs:
                saved_idx = tab._pip_bar_index if tab._pip_bar_index is not None else len(self._bar_tabs)
                insert_idx = max(0, min(int(saved_idx), len(self._bar_tabs)))
                tab._pip_bar_index = None
                self._bar_tabs.insert(insert_idx, tab)
                self.tab_bar.insertTab(insert_idx, tab.site_icon, "Loading…")
            self._refresh_tab_label(tab)
            if focus_tab:
                bar_idx = self.bar_index_of(tab)
                if bar_idx >= 0:
                    self.tab_bar.setCurrentIndex(bar_idx)
                self.tab_stack.setCurrentWidget(tab)
                self._sync_toolbar_to_tab(tab)
                if callable(self._on_request_show_browser):
                    self._on_request_show_browser()
            elif tab is self.current_tab():
                self.tab_stack.setCurrentWidget(tab)
                self._sync_toolbar_to_tab(tab)
            self._refresh_pip_strip_button()
            self._notify_mcp_ui_state()
        else:
            self._refresh_pip_strip_button()
        if hasattr(self.app, "schedule_pip_workspace_save"):
            self.app.schedule_pip_workspace_save()

    def toggle_current_tab_pip(self) -> None:
        tab = self.current_tab()
        if tab is None:
            return
        if tab.in_pip:
            self.exit_tab_pip(tab, focus_tab=True)
        else:
            self.enter_tab_pip(tab)

    def focus_tab_pip(self, tab: _BrowserTab) -> None:
        pip_win = self._pip_windows.get(tab)
        if pip_win is not None:
            pip_win.show()
            pip_win.raise_()

    def dock_all_pip_tabs(self, *, focus_last: bool = False) -> None:
        tabs = list(self._pip_windows.keys())
        for i, tab in enumerate(tabs):
            self.exit_tab_pip(tab, focus_tab=(focus_last and i == len(tabs) - 1), pause_media=False)
        cur = self.current_tab()
        if cur is not None:
            self._sync_toolbar_to_tab(cur)
        self._refresh_pip_strip_button()

    def auto_pip_playing_tabs(self) -> int:
        """Pop any actively playing video/music tab into Picture in Picture when closing the browser."""
        popped = 0
        for tab in list(self._tabs):
            if not tab.in_pip and self.is_tab_playing_media(tab):
                if self.enter_tab_pip(tab, auto_triggered=True) is not None:
                    popped += 1
        return popped

    def contains_focus(self, widget: QWidget | None) -> bool:
        if widget is None:
            return False
        if widget is self or self.isAncestorOf(widget):
            return True
        for pip_win in self._pip_windows.values():
            if widget is pip_win or pip_win.isAncestorOf(widget):
                return True
        return False

    # ------------------------------------------------------------------
    # Lifecycle / Cleanup
    # ------------------------------------------------------------------

    def pause_media(self, *, include_pip: bool = False) -> None:
        """Pause active HTML5 video/audio on non-PiP tabs (or all tabs if include_pip=True)."""
        for tab in self._tabs:
            if tab.in_pip and not include_pip:
                continue
            tab.pause_tab_media()

    def cleanup(self) -> None:
        """Tear down all PiP windows and WebEngine pages before QWebEngineProfile destruction."""
        pointer_lock_controller().unlock()
        self._media_probe_timer.stop()
        self._cancel_element_picker()
        if hasattr(self, "ai_control") and self.ai_control is not None:
            self.ai_control.cleanup()
        for tab in list(self._pip_windows.keys()):
            pip_win = self._pip_windows.pop(tab, None)
            if pip_win is not None:
                pip_win.cleanup_pip()
                pip_win.deleteLater()
            tab.reattach_from_pip()
        if self._chrome_sync_worker is not None and self._chrome_sync_worker.isRunning():
            self._chrome_sync_worker.quit()
            self._chrome_sync_worker.wait(1000)
            self._chrome_sync_worker = None
        for tab in list(self._tabs):
            self.tab_stack.removeWidget(tab)
            tab.destroy_web_objects()
            tab.deleteLater()
        self._tabs.clear()
        self._bar_tabs.clear()
        if self._profile is not None:
            self._profile.deleteLater()
            self._profile = None


class LocalHtmlPreviewWidget(QWidget):
    """Lightweight single-page Chromium viewer strictly for previewing local .html files in PreviewPanel."""

    def __init__(self, app, parent=None):
        super().__init__(parent)
        self.app = app
        layout = QVBoxLayout(self)
        layout.setContentsMargins(0, 0, 0, 0)
        layout.setSpacing(0)
        if QWebEngineView is not None and QWebEngineProfile is not None:
            self._profile = QWebEngineProfile(self)
            settings = self._profile.settings()
            if settings is not None and QWebEngineSettings is not None:
                _apply_browser_settings(settings)
            self.view = QWebEngineView(self)
            page = QWebEnginePage(self._profile, self.view)
            self.view.setPage(page)
            layout.addWidget(self.view, 1)
        else:
            self._profile = None
            self.view = None
        self.apply_theme()

    def open_file(self, path: Path) -> None:
        if self.view is None:
            return
        resolved = Path(path).expanduser().resolve()
        if resolved.is_file():
            qurl = QUrl.fromLocalFile(str(resolved))
            if self.view.url() != qurl:
                self.view.setUrl(qurl)

    def can_go_back(self) -> bool:
        return bool(self.view is not None and self.view.history().canGoBack())

    def can_go_forward(self) -> bool:
        return bool(self.view is not None and self.view.history().canGoForward())

    def go_back(self) -> bool:
        if self.can_go_back():
            self.view.back()
            return True
        return False

    def go_forward(self) -> bool:
        if self.can_go_forward():
            self.view.forward()
            return True
        return False

    def pause_media(self) -> None:
        if self.view is not None and self.view.page() is not None:
            try:
                self.view.page().runJavaScript(
                    "document.querySelectorAll('video,audio').forEach(el => { try { el.pause(); } catch(e) {} });"
                )
            except Exception:
                pass

    def apply_theme(self) -> None:
        if self.view is not None and self.view.page() is not None:
            self.view.page().setBackgroundColor(QColor(self.app.colors["window"]))

    def cleanup(self) -> None:
        if self.view is not None:
            page = self.view.page()
            self.view.setParent(None)
            self.view.deleteLater()
            if page is not None:
                page.deleteLater()
            self.view = None
        if self._profile is not None:
            self._profile.deleteLater()
            self._profile = None


class BrowserPanel(QFrame):
    """Dedicated standalone container panel for the Web Browser (separate from File Preview)."""

    DEFAULT_WIDTH = 540

    def __init__(self, parent, app, *, on_panel_closed=None):
        super().__init__(parent)
        self.setObjectName("BrowserStandalonePanel")
        self.app = app
        self._on_panel_closed = on_panel_closed
        self.web_browser: ChromiumBrowserWidget | None = None
        self.setMinimumWidth(280)
        self.setAcceptDrops(True)

        root = QVBoxLayout(self)
        root.setContentsMargins(0, 0, 0, 0)
        root.setSpacing(0)

        self.header = QFrame(self)
        self.header.setObjectName("BrowserPanelHeader")
        h_layout = QHBoxLayout(self.header)
        h_layout.setContentsMargins(12, 8, 10, 8)
        h_layout.setSpacing(6)

        self.icon_lbl = QLabel(self.header)
        self.icon_lbl.setFixedSize(16, 16)
        h_layout.addWidget(self.icon_lbl)

        self.header_title = QLabel("Web Browser", self.header)
        self.header_title.setObjectName("BrowserPanelTitle")
        self.header_title.setSizePolicy(QSizePolicy.Policy.Expanding, QSizePolicy.Policy.Preferred)
        h_layout.addWidget(self.header_title, 1)

        self.close_btn = QPushButton("×", self.header)
        self.close_btn.setObjectName("BrowserPanelCloseBtn")
        self.close_btn.setCursor(Qt.CursorShape.PointingHandCursor)
        self.close_btn.setFixedSize(26, 26)
        self.close_btn.setToolTip("Close Web Browser (⌘B) — playing media continues in Picture in Picture")
        self.close_btn.clicked.connect(self.request_close)
        h_layout.addWidget(self.close_btn)

        root.addWidget(self.header)

        self.body = QWidget(self)
        self.body_layout = QVBoxLayout(self.body)
        self.body_layout.setContentsMargins(0, 0, 0, 0)
        self.body_layout.setSpacing(0)
        root.addWidget(self.body, 1)

        self.apply_theme()

    @staticmethod
    def is_available() -> bool:
        return ChromiumBrowserWidget.is_available()

    def ensure_browser(self) -> ChromiumBrowserWidget | None:
        if self.web_browser is not None:
            return self.web_browser
        if not ChromiumBrowserWidget.is_available():
            return None
        self.web_browser = ChromiumBrowserWidget(
            self.app,
            parent=self.body,
            on_title_changed=self._on_title_changed,
            on_last_tab_closed=self.request_close,
            on_element_picked=self.app.attach_browser_element,
            on_request_show_browser=lambda: self.app.open_web_browser_panel(focus_url=False),
        )
        self.body_layout.addWidget(self.web_browser, 1)
        return self.web_browser

    def _on_title_changed(self, title: str) -> None:
        clean = (title or "").strip()
        if clean and clean != "Web Browser":
            short = clean[:40] + ("…" if len(clean) > 40 else "")
            self.header_title.setText(f"Web Browser — {short}")
        else:
            self.header_title.setText("Web Browser")

    def open_browser(
        self,
        url: str | None = None,
        *,
        file_path: Path | None = None,
        focus_url: bool = True,
        new_tab: bool = False,
    ) -> None:
        browser = self.ensure_browser()
        if browser is None:
            return
        if file_path is not None:
            browser.open_file(Path(file_path), reuse_preview_tab=False)
        elif url:
            current = browser.current_tab()
            open_in_new_tab = bool(
                new_tab and current is not None and not getattr(current, "is_newtab", False)
            )
            browser.navigate_to(url, new_tab=open_in_new_tab)
        elif browser.current_tab() is None:
            browser.new_tab(switch=True)
        elif focus_url:
            QTimer.singleShot(0, browser.focus_url_bar)
        else:
            browser._sync_toolbar_to_tab(browser.current_tab())

    def open_current_externally(self) -> None:
        if self.web_browser is not None:
            self.web_browser.open_current_externally()

    def request_close(self) -> None:
        if callable(self._on_panel_closed):
            self._on_panel_closed()
        else:
            self.close_panel()

    def close_panel(self) -> None:
        """Close the browser container while automatically popping playing tabs into PiP."""
        if self.web_browser is not None:
            self.web_browser.auto_pip_playing_tabs()
            self.web_browser.pause_media(include_pip=False)
            self.web_browser.save_workspace()
        self.hide()

    def contains_focus(self, widget: QWidget | None) -> bool:
        if widget is None:
            return False
        if widget is self or self.isAncestorOf(widget):
            return True
        return bool(self.web_browser is not None and self.web_browser.contains_focus(widget))

    def has_pip_tabs(self) -> bool:
        return bool(self.web_browser is not None and self.web_browser._pip_windows)

    def save_workspace(self) -> None:
        if self.web_browser is not None:
            self.web_browser.save_workspace()

    def apply_theme(self) -> None:
        c = self.app.colors
        self.setStyleSheet(f"""
            #BrowserStandalonePanel {{
                background: {c["surface"]};
                border: 1px solid {c["line"]};
                border-radius: 10px;
            }}
            #BrowserPanelHeader {{
                background: {c["heading"]};
                border-top-left-radius: 9px;
                border-top-right-radius: 9px;
                border-bottom: 1px solid {c["line"]};
            }}
            #BrowserPanelTitle {{
                color: {c["text"]};
                font-size: 13px;
                font-weight: 700;
                background: transparent;
            }}
            QPushButton[role="panel_btn"] {{
                background: {c["button_bg"]};
                color: {c["text"]};
                border: 1px solid {c["button_border"]};
                border-radius: 6px;
                font-size: 11px;
                font-weight: 600;
                padding: 2px 8px;
            }}
            QPushButton[role="panel_btn"][iconOnly="true"] {{
                padding: 2px 5px;
            }}
            QPushButton[role="panel_btn"]:hover {{
                background: {c["button_hover"]};
            }}
            #BrowserPanelCloseBtn {{
                background: transparent;
                color: {c["muted"]};
                border: 1px solid transparent;
                border-radius: 6px;
                font-size: 16px;
                font-weight: 600;
                padding: 0px;
            }}
            #BrowserPanelCloseBtn:hover {{
                background: {c["button_hover"]};
                color: {c["text"]};
            }}
        """)
        self.icon_lbl.setPixmap(make_ui_icon("web", c["accent"], 15).pixmap(15, 15))
        if self.web_browser is not None:
            self.web_browser.apply_theme()

    def dragEnterEvent(self, event):
        if ChromiumBrowserWidget._has_droppable_urls(event.mimeData()):
            event.acceptProposedAction()
            return
        super().dragEnterEvent(event)

    def dragMoveEvent(self, event):
        if ChromiumBrowserWidget._has_droppable_urls(event.mimeData()):
            event.acceptProposedAction()
            return
        super().dragMoveEvent(event)

    def dropEvent(self, event):
        if ChromiumBrowserWidget._has_droppable_urls(event.mimeData()):
            browser = self.ensure_browser()
            if browser is not None and browser._handle_dropped_urls(event.mimeData()):
                event.acceptProposedAction()
                return
        super().dropEvent(event)

    def cleanup(self) -> None:
        if self.web_browser is not None:
            self.web_browser.cleanup()
            self.web_browser = None
