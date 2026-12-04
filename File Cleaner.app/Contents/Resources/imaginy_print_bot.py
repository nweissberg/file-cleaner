"""Native File Cleaner integration for the Imaginy Print WhatsApp AI Bot.

Connects File Cleaner's embedded Chromium browser (WhatsApp Web + Print Admin)
and built-in Terminal drawer to ``services/print-whatsapp-bot`` over loopback
CDP so the bot reuses File Cleaner's WhatsApp Web tab without spawning Chrome.
"""

from __future__ import annotations

import os
from pathlib import Path
import re
from shlex import quote
from urllib.parse import urlsplit

from PySide6.QtCore import Qt, QTimer
from PySide6.QtWidgets import (
    QApplication,
    QDialog,
    QFileDialog,
    QFrame,
    QHBoxLayout,
    QLabel,
    QLineEdit,
    QMessageBox,
    QPushButton,
    QVBoxLayout,
    QWidget,
)

from scan_cache import APP_ID, read_json, write_json


APP_SUPPORT_DIR = Path.home() / "Library/Application Support" / APP_ID
CONFIG_PATH = APP_SUPPORT_DIR / "imaginy_print_bot.json"

DEFAULT_BOT_DIR = Path.home() / "Documents/Imaginy-master/source/services/print-whatsapp-bot"
DEFAULT_REPLY_URL = "https://my-works-3d.web.app/api/prints/bot/reply"
DEFAULT_ADMIN_URL = "https://my-works-3d.web.app/prints/admin?tab=bot"
DEFAULT_WHATSAPP_URL = "https://web.whatsapp.com/"

_KEY_RE = re.compile(r"^[0-9a-f]{64}$")

PRINT_BOT_TERMINAL_PREFIX = "__FC_PRINT_BOT_TERMINAL__"
PRINT_BOT_FOCUS_WA_SIGNAL = "__FC_PRINT_BOT_FOCUS_WA__"

_ALLOWED_PRINT_ADMIN_HOSTS = frozenset({
    "my-works-3d.web.app",
    "my-works-3d.firebaseapp.com",
    "localhost",
    "127.0.0.1",
})

IMAGINY_PRINT_BOT_BRIDGE_INJECT_JS = r"""
(() => {
  if (typeof location === "undefined" || !location) return;
  const host = (location.hostname || "").toLowerCase();
  const isAllowedHost = (
    host === "my-works-3d.web.app" ||
    host === "my-works-3d.firebaseapp.com" ||
    host === "localhost" ||
    host === "127.0.0.1"
  );
  if (!isAllowedHost) return;
  if (window.__fcPrintBotBridgeInstalled) return;
  window.__fcPrintBotBridgeInstalled = true;

  function emitStartBridge(payload) {
    try {
      const safe = payload && typeof payload === "object" ? payload : {};
      console.info("__FC_PRINT_BOT_TERMINAL__" + JSON.stringify(safe));
    } catch (_) {}
  }

  window.__fcPrintBotBridge = {
    startBridge: emitStartBridge,
    focusWhatsApp() {
      try {
        console.info("__FC_PRINT_BOT_FOCUS_WA__");
      } catch (_) {}
    },
  };

  function readVisibleConnectionKey(scope) {
    try {
      const root = scope || document;
      const inputs = root.querySelectorAll("input[readonly]");
      for (const input of inputs) {
        const val = (input.value || "").trim().toLowerCase();
        if (/^[0-9a-f]{64}$/.test(val)) return val;
      }
    } catch (_) {}
    return "";
  }

  function ensureTerminalButton() {
    if (!location.pathname.startsWith("/prints/admin")) return;
    const qrLinks = document.querySelectorAll('a[href="http://127.0.0.1:47831/"]');
    for (const link of qrLinks) {
      const section = link.closest("section") || link.parentElement;
      if (!section) continue;
      if (section.querySelector('[data-fc-print-bot-terminal="true"]')) continue;

      const btn = document.createElement("button");
      btn.type = "button";
      btn.className = link.className || "";
      btn.dataset.fcPrintBotTerminal = "true";
      const isPt = (document.documentElement.lang || "").toLowerCase().startsWith("pt") ||
        (link.textContent || "").toLowerCase().includes("mostrar");
      btn.textContent = isPt ? "Iniciar conexão no Terminal" : "Start bridge in Terminal";
      btn.addEventListener("click", () => {
        emitStartBridge({ connectionKey: readVisibleConnectionKey(section) });
      });

      const parent = link.parentElement;
      if (parent && getComputedStyle(parent).display === "flex") {
        link.insertAdjacentElement("afterend", btn);
      } else {
        const row = document.createElement("div");
        row.style.display = "flex";
        row.style.alignItems = "center";
        row.style.gap = "12px";
        row.style.flexWrap = "wrap";
        link.parentNode.insertBefore(row, link);
        row.appendChild(link);
        row.appendChild(btn);
      }
    }
  }

  if (document.readyState === "loading") {
    document.addEventListener("DOMContentLoaded", ensureTerminalButton, { once: true });
  } else {
    ensureTerminalButton();
  }
  const observer = new MutationObserver(ensureTerminalButton);
  observer.observe(document.documentElement, { childList: true, subtree: true });
})();
"""


def is_authorized_print_admin_url(url: str) -> bool:
    try:
        parts = urlsplit((url or "").strip())
    except ValueError:
        return False
    host = (parts.hostname or "").lower()
    if host not in _ALLOWED_PRINT_ADMIN_HOSTS:
        return False
    if host in {"localhost", "127.0.0.1"}:
        if parts.scheme not in {"http", "https"}:
            return False
    elif parts.scheme != "https":
        return False
    return (parts.path or "").startswith("/prints/admin")


def is_valid_connection_key(value: str) -> bool:
    return bool(_KEY_RE.fullmatch((value or "").strip()))


def is_valid_reply_url(value: str) -> bool:
    raw = (value or "").strip()
    if not raw:
        return False
    try:
        parts = urlsplit(raw)
    except ValueError:
        return False
    if parts.scheme == "https" and parts.netloc:
        return True
    if parts.scheme == "http" and parts.hostname in {"127.0.0.1", "localhost"}:
        return True
    return False


def _default_bot_dir() -> str:
    if DEFAULT_BOT_DIR.is_dir():
        return str(DEFAULT_BOT_DIR)
    return str(DEFAULT_BOT_DIR)


def load_bot_config() -> dict:
    raw = read_json(CONFIG_PATH)
    data = raw if isinstance(raw, dict) else {}
    bot_dir = str(data.get("bot_dir") or "").strip() or _default_bot_dir()
    connection_key = str(data.get("connection_key") or "").strip()
    reply_url = str(data.get("reply_url") or "").strip() or DEFAULT_REPLY_URL
    admin_url = str(data.get("admin_url") or "").strip() or DEFAULT_ADMIN_URL
    whatsapp_url = str(data.get("whatsapp_url") or "").strip() or DEFAULT_WHATSAPP_URL
    return {
        "bot_dir": bot_dir,
        "connection_key": connection_key,
        "reply_url": reply_url,
        "admin_url": admin_url,
        "whatsapp_url": whatsapp_url,
    }


def save_bot_config(config: dict) -> Path:
    payload = {
        "bot_dir": str(config.get("bot_dir") or _default_bot_dir()).strip(),
        "connection_key": str(config.get("connection_key") or "").strip().lower(),
        "reply_url": str(config.get("reply_url") or DEFAULT_REPLY_URL).strip(),
        "admin_url": str(config.get("admin_url") or DEFAULT_ADMIN_URL).strip(),
        "whatsapp_url": str(config.get("whatsapp_url") or DEFAULT_WHATSAPP_URL).strip(),
    }
    write_json(CONFIG_PATH, payload)
    try:
        os.chmod(CONFIG_PATH, 0o600)
    except OSError:
        pass
    return CONFIG_PATH


def get_cdp_port(app) -> int:
    bridge = getattr(app, "mcp_bridge", None)
    port = int(getattr(bridge, "cdp_port", 0) or 0) if bridge is not None else 0
    if port > 0:
        return port
    raw = (os.environ.get("QTWEBENGINE_REMOTE_DEBUGGING") or "").strip()
    if not raw:
        return 0
    try:
        return int(raw.rsplit(":", 1)[-1])
    except ValueError:
        return 0


def _get_browser(app, *, ensure_open: bool = False):
    bp = getattr(app, "browser_panel", None)
    if bp is None or not hasattr(bp, "ensure_browser"):
        return None
    if ensure_open:
        app.open_web_browser_panel(focus_url=False)
        return bp.ensure_browser()
    return getattr(bp, "web_browser", None)


def _tab_url_string(tab) -> str:
    view = getattr(tab, "view", None)
    if view is None:
        return ""
    try:
        return view.url().toString()
    except Exception:
        return ""


def find_browser_tab(app, *, match_host: str | None = None, match_prefix: str | None = None):
    browser = _get_browser(app, ensure_open=False)
    if browser is None:
        return None
    for tab in list(getattr(browser, "_tabs", [])):
        url_str = _tab_url_string(tab)
        if not url_str:
            continue
        if match_prefix and url_str.startswith(match_prefix):
            return tab
        if match_host:
            try:
                if urlsplit(url_str).hostname == match_host:
                    return tab
            except ValueError:
                pass
    return None


def open_or_focus_browser_url(
    app,
    url: str,
    *,
    match_host: str | None = None,
    match_prefix: str | None = None,
    switch: bool = True,
):
    browser = _get_browser(app, ensure_open=True)
    if browser is None:
        return None
    existing = find_browser_tab(app, match_host=match_host, match_prefix=match_prefix)
    if existing is not None:
        if switch:
            browser.select_tab(existing)
        return existing
    tabs = list(getattr(browser, "_tabs", []))
    if len(tabs) == 1 and getattr(tabs[0], "is_newtab", False):
        browser.select_tab(tabs[0])
        browser.navigate_to(url)
        return tabs[0]
    return browser.new_tab(url, switch=switch)


class ImaginyPrintBotController:
    """Manages the Imaginy Print WhatsApp Bot inside File Cleaner."""

    def __init__(self, app):
        self.app = app
        self._session = None
        self._dialog: ImaginyPrintBotDialog | None = None

    def _active_session(self):
        tp = getattr(self.app, "terminal_panel", None)
        if tp is None or self._session is None:
            self._session = None
            return None
        if self._session not in getattr(tp, "_sessions", []):
            self._session = None
            return None
        return self._session

    def has_terminal_session(self) -> bool:
        return self._active_session() is not None

    def is_bot_running(self) -> bool:
        session = self._active_session()
        if session is None:
            return False
        return bool(getattr(session, "is_running", False) and not session.is_shell_idle())

    def is_whatsapp_tab_open(self) -> bool:
        return find_browser_tab(self.app, match_host="web.whatsapp.com") is not None

    def open_whatsapp_tab(self, *, switch: bool = True):
        cfg = load_bot_config()
        return open_or_focus_browser_url(
            self.app,
            cfg["whatsapp_url"],
            match_host="web.whatsapp.com",
            switch=switch,
        )

    def open_admin_tab(self, *, switch: bool = True):
        cfg = load_bot_config()
        admin_url = cfg["admin_url"]
        parts = urlsplit(admin_url)
        prefix = f"{parts.scheme}://{parts.netloc}/prints/admin" if parts.scheme and parts.netloc else None
        return open_or_focus_browser_url(
            self.app,
            admin_url,
            match_prefix=prefix,
            switch=switch,
        )

    def focus_bot_terminal(self) -> bool:
        tp = getattr(self.app, "terminal_panel", None)
        session = self._active_session()
        if tp is None or session is None:
            return False
        if session in getattr(tp, "_bar_sessions", []):
            tp._select_session(session)
        if not tp.isVisible():
            self.app._animate_terminal_drawer(opening=True)
        else:
            self.app._sync_terminal_footer_button()
        session.focus_terminal()
        return True

    def stop_bot(self) -> bool:
        session = self._active_session()
        if session is None or not getattr(session, "is_running", False):
            return False
        try:
            session.write_pty(b"\x03")
        except Exception:
            return False
        self.focus_bot_terminal()
        return True

    def start_bot(self, *, open_tabs: bool = True) -> tuple[bool, str]:
        cfg = load_bot_config()
        bot_dir = Path(cfg["bot_dir"]).expanduser()
        if not (bot_dir / "bot.js").is_file():
            return False, f"bot.js not found in:\n{bot_dir}"

        if not is_valid_connection_key(cfg["connection_key"]):
            if open_tabs:
                self.open_admin_tab(switch=True)
            return False, "Paste the 64-character connection key from Print administration → AI Bot."

        if not is_valid_reply_url(cfg["reply_url"]):
            return False, "Reply API URL must use HTTPS (or HTTP on localhost)."

        save_bot_config(cfg)

        if open_tabs:
            self.open_admin_tab(switch=False)
            self.open_whatsapp_tab(switch=True)

        if self.is_bot_running():
            self.focus_bot_terminal()
            return True, "Bot is already running in File Cleaner's Terminal."

        tp = getattr(self.app, "terminal_panel", None)
        if tp is None:
            return False, "File Cleaner's Terminal drawer is unavailable."

        cdp_port = get_cdp_port(self.app)
        env_parts = [
            "PRINTS_BOT_TRANSPORT=file-cleaner",
            f"PRINTS_BOT_CONFIG_FILE={quote(str(CONFIG_PATH))}",
        ]
        if cdp_port > 0:
            env_parts.insert(0, f"FILE_CLEANER_CDP_URL={quote(f'http://127.0.0.1:{cdp_port}')}")
        env_prefix = " ".join(env_parts)

        if (bot_dir / "node_modules").is_dir():
            command = f"{env_prefix} npm start"
        else:
            command = f"npm install && {env_prefix} npm start"

        session = self._active_session()
        if session is not None and session.is_shell_idle():
            if session in getattr(tp, "_bar_sessions", []):
                tp._select_session(session)
            session.run_command(f"cd {quote(str(bot_dir))} && {command}", execute=True)
            self._session = session
        else:
            self._session = tp.run_command(command, folder=bot_dir, execute=True, new_tab=True)

        if not tp.isVisible():
            self.app._animate_terminal_drawer(opening=True)
        else:
            self.app._sync_terminal_footer_button()
            tp.focus_active()

        return True, "Started Imaginy Print AI Bot in File Cleaner's Terminal."

    def launch_bridge_from_web(self, payload: dict | None = None) -> tuple[bool, str]:
        """Start the WhatsApp bridge in File Cleaner's Terminal when triggered from Print Admin."""
        data = payload if isinstance(payload, dict) else {}
        cfg = load_bot_config()
        web_key = str(data.get("connectionKey") or data.get("connection_key") or "").strip().lower()
        if is_valid_connection_key(web_key):
            cfg["connection_key"] = web_key
            save_bot_config(cfg)

        bot_dir = Path(cfg["bot_dir"]).expanduser()
        if not (bot_dir / "bot.js").is_file():
            self.open_dialog()
            return False, f"bot.js not found in {bot_dir}"

        if self.is_bot_running():
            self.focus_bot_terminal()
            return True, "Bot is already running in File Cleaner's Terminal."

        self.open_whatsapp_tab(switch=False)

        tp = getattr(self.app, "terminal_panel", None)
        if tp is None:
            return False, "File Cleaner's Terminal drawer is unavailable."

        cdp_port = get_cdp_port(self.app)
        env_parts = ["PRINTS_BOT_TRANSPORT=file-cleaner"]
        if cdp_port > 0:
            env_parts.insert(0, f"FILE_CLEANER_CDP_URL={quote(f'http://127.0.0.1:{cdp_port}')}")

        has_key = is_valid_connection_key(cfg["connection_key"])
        if has_key:
            save_bot_config(cfg)
            env_parts.append(f"PRINTS_BOT_CONFIG_FILE={quote(str(CONFIG_PATH))}")
            start_cmd = f"{' '.join(env_parts)} npm start"
        else:
            start_cmd = (
                "read -rs 'PRINTS_BOT_CONNECTION_KEY?Paste connection key from Print Admin and press Return: '; "
                f"echo; {' '.join(env_parts)} PRINTS_BOT_CONNECTION_KEY=\"$PRINTS_BOT_CONNECTION_KEY\" npm start"
            )

        if (bot_dir / "node_modules").is_dir():
            command = start_cmd
        else:
            command = f"npm install && {start_cmd}"

        session = self._active_session()
        if session is not None and session.is_shell_idle():
            if session in getattr(tp, "_bar_sessions", []):
                tp._select_session(session)
            session.run_command(f"cd {quote(str(bot_dir))} && {command}", execute=True)
            self._session = session
        else:
            self._session = tp.run_command(command, folder=bot_dir, execute=True, new_tab=True)

        if not tp.isVisible():
            self.app._animate_terminal_drawer(opening=True)
        else:
            self.app._sync_terminal_footer_button()
            tp.focus_active()

        if self._dialog is not None and self._dialog.isVisible():
            self._dialog.load_from_config()
            self._dialog.refresh_status()

        return True, "Opened File Cleaner Terminal to start the WhatsApp bridge."

    def open_dialog(self) -> None:
        if self._dialog is None:
            self._dialog = ImaginyPrintBotDialog(self, parent=self.app)
        else:
            self._dialog.load_from_config()
            self._dialog.apply_theme()
        self._dialog.refresh_status()
        self._dialog.show()
        self._dialog.raise_()
        self._dialog.activateWindow()

    def apply_theme(self) -> None:
        if self._dialog is not None:
            self._dialog.apply_theme()


class ImaginyPrintBotDialog(QDialog):
    """Configuration & launcher dialog for the Imaginy Print WhatsApp AI Bot."""

    def __init__(self, controller: ImaginyPrintBotController, parent: QWidget | None = None):
        super().__init__(parent)
        self.controller = controller
        self.app = controller.app
        self.setWindowTitle("Imaginy Print AI Bot")
        self.setMinimumWidth(520)
        self.setModal(False)

        root = QVBoxLayout(self)
        root.setContentsMargins(18, 16, 18, 16)
        root.setSpacing(12)

        header = QLabel("Imaginy Print WhatsApp AI Bot", self)
        header.setObjectName("PrintBotTitle")
        root.addWidget(header)

        subtitle = QLabel(
            "Connects directly to File Cleaner's WhatsApp Web tab over local CDP and runs in File Cleaner's Terminal drawer.",
            self,
        )
        subtitle.setObjectName("PrintBotSubtitle")
        subtitle.setWordWrap(True)
        root.addWidget(subtitle)

        # Live status card
        status_card = QFrame(self)
        status_card.setObjectName("PrintBotStatusCard")
        status_layout = QHBoxLayout(status_card)
        status_layout.setContentsMargins(12, 8, 12, 8)
        status_layout.setSpacing(14)

        self.cdp_badge = QLabel("CDP: —", status_card)
        self.wa_badge = QLabel("WhatsApp Web: —", status_card)
        self.bot_badge = QLabel("Bot: —", status_card)
        for badge in (self.cdp_badge, self.wa_badge, self.bot_badge):
            badge.setObjectName("PrintBotBadge")
            status_layout.addWidget(badge)
        status_layout.addStretch(1)
        root.addWidget(status_card)

        # Connection Key
        key_lbl = QLabel("Connection Key (from Print administration → AI Bot)", self)
        key_lbl.setObjectName("PrintBotFieldLabel")
        root.addWidget(key_lbl)

        key_row = QHBoxLayout()
        key_row.setSpacing(6)
        self.key_input = QLineEdit(self)
        self.key_input.setPlaceholderText("64-character hex connection key")
        self.key_input.setEchoMode(QLineEdit.EchoMode.Password)
        self.key_input.textChanged.connect(self._sync_validation)
        key_row.addWidget(self.key_input, 1)

        self.show_key_btn = QPushButton("Show", self)
        self.show_key_btn.setCheckable(True)
        self.show_key_btn.toggled.connect(self._toggle_key_visibility)
        key_row.addWidget(self.show_key_btn)

        self.paste_key_btn = QPushButton("Paste", self)
        self.paste_key_btn.clicked.connect(self._paste_key)
        key_row.addWidget(self.paste_key_btn)
        root.addLayout(key_row)

        self.key_hint = QLabel("", self)
        self.key_hint.setObjectName("PrintBotHint")
        root.addWidget(self.key_hint)

        # Bot folder
        dir_lbl = QLabel("Bot Service Folder", self)
        dir_lbl.setObjectName("PrintBotFieldLabel")
        root.addWidget(dir_lbl)

        dir_row = QHBoxLayout()
        dir_row.setSpacing(6)
        self.dir_input = QLineEdit(self)
        self.dir_input.setPlaceholderText(str(DEFAULT_BOT_DIR))
        dir_row.addWidget(self.dir_input, 1)

        self.browse_dir_btn = QPushButton("Browse…", self)
        self.browse_dir_btn.clicked.connect(self._browse_bot_dir)
        dir_row.addWidget(self.browse_dir_btn)
        root.addLayout(dir_row)

        # Reply API URL
        url_lbl = QLabel("Print Bot Reply API URL", self)
        url_lbl.setObjectName("PrintBotFieldLabel")
        root.addWidget(url_lbl)

        self.reply_url_input = QLineEdit(self)
        self.reply_url_input.setPlaceholderText(DEFAULT_REPLY_URL)
        root.addWidget(self.reply_url_input)

        # Quick browser / terminal buttons
        quick_row = QHBoxLayout()
        quick_row.setSpacing(8)
        self.open_wa_btn = QPushButton("Open WhatsApp Web", self)
        self.open_wa_btn.clicked.connect(self._open_whatsapp)
        quick_row.addWidget(self.open_wa_btn)

        self.open_admin_btn = QPushButton("Open Print Admin", self)
        self.open_admin_btn.clicked.connect(self._open_admin)
        quick_row.addWidget(self.open_admin_btn)

        self.focus_term_btn = QPushButton("Show Bot Terminal", self)
        self.focus_term_btn.clicked.connect(self._focus_terminal)
        quick_row.addWidget(self.focus_term_btn)
        quick_row.addStretch(1)
        root.addLayout(quick_row)

        self.feedback_lbl = QLabel("", self)
        self.feedback_lbl.setObjectName("PrintBotFeedback")
        self.feedback_lbl.setWordWrap(True)
        root.addWidget(self.feedback_lbl)

        # Action footer
        footer = QHBoxLayout()
        footer.setSpacing(8)
        self.save_btn = QPushButton("Save", self)
        self.save_btn.clicked.connect(self._save_clicked)
        footer.addWidget(self.save_btn)

        footer.addStretch(1)

        self.stop_btn = QPushButton("Stop Bot", self)
        self.stop_btn.setObjectName("PrintBotStopBtn")
        self.stop_btn.clicked.connect(self._stop_clicked)
        footer.addWidget(self.stop_btn)

        self.start_btn = QPushButton("Start Bot in Terminal", self)
        self.start_btn.setObjectName("PrintBotPrimaryBtn")
        self.start_btn.clicked.connect(self._start_clicked)
        footer.addWidget(self.start_btn)
        root.addLayout(footer)

        self._poll_timer = QTimer(self)
        self._poll_timer.setInterval(1500)
        self._poll_timer.timeout.connect(self.refresh_status)

        self.load_from_config()
        self.apply_theme()
        self.refresh_status()

    def showEvent(self, event) -> None:
        super().showEvent(event)
        self.refresh_status()
        self._poll_timer.start()

    def hideEvent(self, event) -> None:
        self._poll_timer.stop()
        super().hideEvent(event)

    def load_from_config(self) -> None:
        cfg = load_bot_config()
        self.key_input.setText(cfg["connection_key"])
        self.dir_input.setText(cfg["bot_dir"])
        self.reply_url_input.setText(cfg["reply_url"])
        self._sync_validation()

    def _current_config(self) -> dict:
        existing = load_bot_config()
        return {
            **existing,
            "connection_key": self.key_input.text().strip().lower(),
            "bot_dir": self.dir_input.text().strip() or _default_bot_dir(),
            "reply_url": self.reply_url_input.text().strip() or DEFAULT_REPLY_URL,
        }

    def _toggle_key_visibility(self, checked: bool) -> None:
        self.key_input.setEchoMode(
            QLineEdit.EchoMode.Normal if checked else QLineEdit.EchoMode.Password
        )
        self.show_key_btn.setText("Hide" if checked else "Show")

    def _paste_key(self) -> None:
        clipboard = QApplication.clipboard()
        if clipboard is not None:
            text = (clipboard.text() or "").strip()
            if text:
                self.key_input.setText(text)

    def _browse_bot_dir(self) -> None:
        start_dir = self.dir_input.text().strip() or str(Path.home())
        chosen = QFileDialog.getExistingDirectory(self, "Select print-whatsapp-bot folder", start_dir)
        if chosen:
            self.dir_input.setText(chosen)

    def _sync_validation(self) -> None:
        raw = self.key_input.text().strip().lower()
        if not raw:
            self.key_hint.setText("Saved privately in Application Support (chmod 600); never printed to terminal history.")
        elif is_valid_connection_key(raw):
            self.key_hint.setText("Key format valid (64 hex characters).")
        else:
            self.key_hint.setText(f"Expected 64 lowercase hex characters (currently {len(raw)}).")

    def _set_feedback(self, message: str, *, is_error: bool = False) -> None:
        self.feedback_lbl.setProperty("error", "true" if is_error else "false")
        self.feedback_lbl.setText(message)
        self.feedback_lbl.style().unpolish(self.feedback_lbl)
        self.feedback_lbl.style().polish(self.feedback_lbl)

    def refresh_status(self) -> None:
        cdp_port = get_cdp_port(self.app)
        wa_open = self.controller.is_whatsapp_tab_open()
        running = self.controller.is_bot_running()
        has_term = self.controller.has_terminal_session()

        self.cdp_badge.setText(f"CDP: 127.0.0.1:{cdp_port}" if cdp_port else "CDP: Off")
        self.wa_badge.setText("WhatsApp Web: Open" if wa_open else "WhatsApp Web: Not open")
        self.bot_badge.setText("Bot: Running" if running else "Bot: Stopped")

        self.cdp_badge.setProperty("ok", "true" if cdp_port else "false")
        self.wa_badge.setProperty("ok", "true" if wa_open else "false")
        self.bot_badge.setProperty("ok", "true" if running else "false")
        for badge in (self.cdp_badge, self.wa_badge, self.bot_badge):
            badge.style().unpolish(badge)
            badge.style().polish(badge)

        self.stop_btn.setEnabled(running)
        self.focus_term_btn.setEnabled(has_term)
        self.start_btn.setText("Focus Running Bot" if running else "Start Bot in Terminal")

    def _save_clicked(self) -> None:
        cfg = self._current_config()
        if cfg["connection_key"] and not is_valid_connection_key(cfg["connection_key"]):
            self._set_feedback("Connection key must be 64 lowercase hex characters.", is_error=True)
            return
        if not is_valid_reply_url(cfg["reply_url"]):
            self._set_feedback("Reply API URL must use HTTPS (or HTTP on localhost).", is_error=True)
            return
        save_bot_config(cfg)
        self._set_feedback("Saved bot configuration.")

    def _open_whatsapp(self) -> None:
        self.controller.open_whatsapp_tab(switch=True)
        self.refresh_status()

    def _open_admin(self) -> None:
        self.controller.open_admin_tab(switch=True)
        self.refresh_status()

    def _focus_terminal(self) -> None:
        self.controller.focus_bot_terminal()
        self.refresh_status()

    def _start_clicked(self) -> None:
        cfg = self._current_config()
        save_bot_config(cfg)
        ok, message = self.controller.start_bot(open_tabs=True)
        self._set_feedback(message, is_error=not ok)
        if not ok and "connection key" in message.lower():
            self.key_input.setFocus()
            self.key_input.selectAll()
        self.refresh_status()

    def _stop_clicked(self) -> None:
        if self.controller.stop_bot():
            self._set_feedback("Sent stop signal (Ctrl+C) to bot terminal.")
        else:
            self._set_feedback("Bot is not currently running.", is_error=True)
        QTimer.singleShot(400, self.refresh_status)

    def apply_theme(self) -> None:
        c = self.app.colors
        ok_color = "#3FB950" if getattr(self.app, "dark_mode", True) else "#1E8E3E"
        err_color = "#F85149" if getattr(self.app, "dark_mode", True) else "#C62828"
        self.setStyleSheet(f"""
            QDialog {{
                background: {c["window"]};
                color: {c["text"]};
            }}
            #PrintBotTitle {{
                font-size: 16px;
                font-weight: 700;
                color: {c["text"]};
            }}
            #PrintBotSubtitle {{
                font-size: 12px;
                color: {c["muted"]};
            }}
            #PrintBotStatusCard {{
                background: {c["surface"]};
                border: 1px solid {c["line"]};
                border-radius: 8px;
            }}
            #PrintBotBadge {{
                font-size: 11px;
                font-weight: 600;
                color: {c["muted"]};
            }}
            #PrintBotBadge[ok="true"] {{
                color: {ok_color};
            }}
            #PrintBotFieldLabel {{
                font-size: 12px;
                font-weight: 600;
                color: {c["text"]};
            }}
            #PrintBotHint {{
                font-size: 11px;
                color: {c["muted"]};
            }}
            #PrintBotFeedback {{
                font-size: 12px;
                color: {ok_color};
            }}
            #PrintBotFeedback[error="true"] {{
                color: {err_color};
            }}
            QLineEdit {{
                background: {c["surface"]};
                color: {c["text"]};
                border: 1px solid {c["line"]};
                border-radius: 6px;
                padding: 6px 8px;
                font-size: 12px;
            }}
            QPushButton {{
                background: {c["button_bg"]};
                color: {c["text"]};
                border: 1px solid {c["button_border"]};
                border-radius: 6px;
                padding: 6px 12px;
                font-size: 12px;
                font-weight: 600;
            }}
            QPushButton:hover {{
                background: {c["button_hover"]};
            }}
            QPushButton:disabled {{
                color: {c["muted"]};
                border-color: {c["line"]};
            }}
            #PrintBotPrimaryBtn {{
                background: {c["accent"]};
                color: #FFFFFF;
                border: 1px solid {c["accent"]};
            }}
            #PrintBotStopBtn {{
                color: {err_color};
            }}
        """)
