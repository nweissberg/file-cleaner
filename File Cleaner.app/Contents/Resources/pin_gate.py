"""Keep the storage browser behind a per-user PIN on each launch."""

from contextlib import contextmanager
try:
    import fcntl
except ImportError:
    fcntl = None
try:
    import msvcrt
except ImportError:
    msvcrt = None
import hashlib
import hmac
import json
from math import ceil, isfinite
import os
from pathlib import Path
import re
import secrets
import subprocess
from time import time

from PySide6.QtCore import QPropertyAnimation, QPoint, QRectF, QRegularExpression, Qt, QTimer
from PySide6.QtGui import QColor, QPainter, QPixmap, QRegularExpressionValidator
from PySide6.QtWidgets import (
    QDialog,
    QFrame,
    QLabel,
    QLineEdit,
    QMessageBox,
    QVBoxLayout,
    QWidget,
)

from scan_cache import APP_ID, write_json


LIGHT = {
    "window": "#F5F5F7",
    "surface": "#FFFFFF",
    "line": "#E1E2E7",
    "text": "#1D1D1F",
    "muted": "#515563",
    "accent": "#2164CC",
    "accent_hover": "#1A54B0",
    "icon": "#2D77D8",
    "icon_light": "#6FA9F0",
    "button_bg": "#FFFFFF",
    "button_border": "#D5D7DE",
    "button_hover": "#ECEEF4",
    "dot_empty": "#D5D8E0",
}

DARK = {
    "window": "#1E1F24",
    "surface": "#26272E",
    "line": "#3A3C47",
    "text": "#F2F5FA",
    "muted": "#A4B0C2",
    "accent": "#2A6FD1",
    "accent_hover": "#377EE3",
    "icon": "#5596E8",
    "icon_light": "#9AC7FF",
    "button_bg": "#2E303A",
    "button_border": "#414452",
    "button_hover": "#383B47",
    "dot_empty": "#3E414F",
}


def _is_dark_mode(app=None):
    if app is not None:
        scheme = app.styleHints().colorScheme()
        if scheme == Qt.ColorScheme.Dark:
            return True
        if scheme == Qt.ColorScheme.Light:
            return False
    try:
        res = subprocess.run(
            ["/usr/bin/defaults", "read", "-g", "AppleInterfaceStyle"],
            capture_output=True, text=True, timeout=1,
        )
        return res.stdout.strip() == "Dark"
    except Exception:
        return True


def _brand_pixmap(colors, size=44):
    dpr = 2
    pix = QPixmap(size * dpr, size * dpr)
    pix.setDevicePixelRatio(dpr)
    pix.fill(Qt.GlobalColor.transparent)
    p = QPainter(pix)
    p.setRenderHint(QPainter.RenderHint.Antialiasing)
    p.setPen(Qt.PenStyle.NoPen)
    s = size / 26.0
    p.setBrush(QColor(colors["icon"]))
    p.drawRoundedRect(QRectF(1.5 * s, 1.5 * s, 23.0 * s, 23.0 * s), 6.0 * s, 6.0 * s)
    p.setBrush(QColor("#EDF5FF"))
    p.drawRoundedRect(QRectF(5.5 * s, 7.5 * s, 7.0 * s, 4.5 * s), 1.5 * s, 1.5 * s)
    p.drawRoundedRect(QRectF(5.5 * s, 9.8 * s, 15.0 * s, 9.2 * s), 2.2 * s, 2.2 * s)
    p.setBrush(QColor("#9AC7FF"))
    p.drawRoundedRect(QRectF(6.8 * s, 12.0 * s, 12.4 * s, 5.8 * s), 1.5 * s, 1.5 * s)
    p.end()
    return pix


def valid_pin(pin):
    return re.fullmatch(r"[0-9]{6}", pin) is not None


def pin_digest(pin, salt):
    return hashlib.scrypt(pin.encode("ascii"), salt=salt, n=2**15, r=8, p=1,
                          maxmem=64 * 1024**2, dklen=32)


class PinStore:
    def __init__(self, path):
        self.path = path
        self.record = None

    @contextmanager
    def open(self):
        self.path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
        lock = self.path.with_suffix(".lock")
        open_flags = os.O_CREAT | os.O_RDWR | getattr(os, "O_NOFOLLOW", 0)
        with os.fdopen(os.open(lock, open_flags, 0o600), "r+") as guard:
            if fcntl is not None:
                fcntl.flock(guard, fcntl.LOCK_EX | fcntl.LOCK_NB)
            elif msvcrt is not None:
                guard.seek(0)
                msvcrt.locking(guard.fileno(), msvcrt.LK_NBLCK, 1)
            try:
                read_flags = os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0) | getattr(os, "O_NONBLOCK", 0)
                descriptor = os.open(self.path, read_flags)
            except FileNotFoundError:
                self.record = None
            else:
                with os.fdopen(descriptor, "r", encoding="utf-8") as stream:
                    record = json.load(stream)
                if (not isinstance(record, dict) or record.get("version") != 1
                        or not re.fullmatch(r"[0-9a-f]{32}", str(record.get("salt")))
                        or not re.fullmatch(r"[0-9a-f]{64}", str(record.get("digest")))
                        or type(record.get("attempts")) is not int
                        or not 0 <= record["attempts"] <= 9
                        or type(record.get("retry_at")) not in (int, float)
                        or not 0 <= record["retry_at"] < 2**53
                        or not isfinite(record["retry_at"])):
                    raise ValueError("Invalid PIN record")
                self.record = record
            yield

    def save(self, record):
        write_json(self.path, record)
        self.record = record

    def create(self, pin):
        if self.record is not None or not valid_pin(pin):
            raise ValueError("Can’t create PIN")
        salt = secrets.token_bytes(16)
        self.save({"version": 1, "salt": salt.hex(), "digest": pin_digest(pin, salt).hex(),
                   "attempts": 0, "retry_at": 0})

    def seconds_left(self):
        return max(0, ceil(self.record["retry_at"] - time())) if self.record else 0

    def verify(self, pin):
        if not valid_pin(pin) or self.seconds_left():
            return False
        record = self.record
        digest = pin_digest(pin, bytes.fromhex(record["salt"]))
        if hmac.compare_digest(digest, bytes.fromhex(record["digest"])):
            if record["attempts"]:
                self.save(dict(record, attempts=0, retry_at=0))
            return True
        attempts = min(record["attempts"] + 1, 9)
        delay = min(60, 5 * 2**(attempts - 5)) if attempts >= 5 else 0
        self.save(dict(record, attempts=attempts, retry_at=time() + delay if delay else 0))
        return False


def _default_pin_path(path=None):
    return path or Path.home() / "Library/Application Support" / APP_ID / "pin.json"


def unlock_at_launch(app=None, path=None):
    store = PinStore(_default_pin_path(path))
    try:
        with store.open():
            return prompt(app, store)
    except BlockingIOError:
        QMessageBox.critical(None, "File Cleaner is locked",
                             "Another File Cleaner window is asking for your PIN.")
    except (OSError, ValueError, RecursionError):
        QMessageBox.critical(None, "File Cleaner is locked",
                             "The PIN settings couldn’t be read or verified.")
    return False


def verify_pin(app=None, *, parent=None, path=None, title=None, heading=None, subtitle=None):
    """Prompt for the user's launch PIN to authorize a sensitive action."""
    store = PinStore(_default_pin_path(path))
    try:
        with store.open():
            return prompt(
                app,
                store,
                parent=parent,
                title=title,
                heading=heading,
                subtitle=subtitle,
            )
    except BlockingIOError:
        QMessageBox.critical(parent, title or "PIN Required",
                             "Another File Cleaner window is asking for your PIN.")
    except (OSError, ValueError, RecursionError):
        QMessageBox.critical(parent, title or "PIN Required",
                             "The PIN settings couldn’t be read or verified.")
    return False


def check_pin(store, creating, pin, confirmation):
    wait = store.seconds_left()
    if wait:
        return False, f"Try again in {wait} seconds.", False
    if not valid_pin(pin):
        return False, "Enter exactly six digits.", False
    if creating and pin != confirmation:
        return False, "The PINs must match.", False
    try:
        if creating:
            store.create(pin)
            return True, "", False
        if store.verify(pin):
            return True, "", False
    except (OSError, ValueError):
        return False, "The PIN settings couldn’t be saved. File Cleaner is still locked.", False
    wait = store.seconds_left()
    return False, f"Incorrect PIN. Try again in {wait} seconds." if wait else "Incorrect PIN.", True


class _PinDots(QWidget):
    """Six sleek rounded PIN dots that fill smoothly as digits are typed."""

    def __init__(self, colors, parent=None):
        super().__init__(parent)
        self.colors = colors
        self.count = 0
        self.focused = False
        self.setFixedHeight(32)

    def set_state(self, count: int, focused: bool):
        if self.count != count or self.focused != focused:
            self.count = count
            self.focused = focused
            self.update()

    def paintEvent(self, _event):
        p = QPainter(self)
        p.setRenderHint(QPainter.RenderHint.Antialiasing)
        dot_d = 14.0
        gap = 14.0
        total_w = 6 * dot_d + 5 * gap
        start_x = (self.width() - total_w) / 2.0
        y = (self.height() - dot_d) / 2.0
        for idx in range(6):
            rect = QRectF(start_x + idx * (dot_d + gap), y, dot_d, dot_d)
            if idx < self.count:
                p.setPen(Qt.PenStyle.NoPen)
                p.setBrush(QColor(self.colors["accent"]))
                p.drawEllipse(rect)
            else:
                border_col = self.colors["icon"] if (self.focused and idx == self.count) else self.colors["dot_empty"]
                pen = p.pen()
                pen.setColor(QColor(border_col))
                pen.setWidthF(1.8 if (self.focused and idx == self.count) else 1.4)
                p.setPen(pen)
                p.setBrush(Qt.BrushStyle.NoBrush)
                p.drawEllipse(rect)


class _PinField(QFrame):
    """Minimal six-sphere PIN input that auto-triggers when the 6th digit is typed."""

    def __init__(self, colors, on_complete, parent=None):
        super().__init__(parent)
        self.setObjectName("PinFieldCard")
        self.setCursor(Qt.CursorShape.IBeamCursor)
        self._on_complete = on_complete

        layout = QVBoxLayout(self)
        layout.setContentsMargins(12, 10, 12, 10)
        layout.setSpacing(0)

        self.dots = _PinDots(colors, self)
        layout.addWidget(self.dots)

        self.edit = QLineEdit(self)
        self.edit.setEchoMode(QLineEdit.EchoMode.Password)
        self.edit.setMaxLength(6)
        self.edit.setValidator(QRegularExpressionValidator(QRegularExpression(r"[0-9]{0,6}"), self))
        self.edit.setFixedHeight(1)
        self.edit.setStyleSheet("background: transparent; border: none; color: transparent;")
        self.edit.textChanged.connect(self._on_text_changed)
        self.edit.returnPressed.connect(on_complete)
        self.edit.installEventFilter(self)
        layout.addWidget(self.edit)

    def eventFilter(self, obj, event):
        if obj is self.edit and event.type() in (event.Type.FocusIn, event.Type.FocusOut):
            self._sync()
        return super().eventFilter(obj, event)

    def mousePressEvent(self, event):
        self.edit.setFocus()
        super().mousePressEvent(event)

    def _on_text_changed(self, text):
        self._sync()
        if len(text) == 6:
            QTimer.singleShot(80, self._on_complete)

    def _sync(self):
        self.dots.set_state(len(self.edit.text()), self.edit.hasFocus())

    def text(self):
        return self.edit.text()

    def clear(self):
        self.edit.clear()
        self._sync()

    def focus_input(self):
        self.edit.setFocus()
        self._sync()


class _PinDialog(QDialog):
    """Theme-matched PySide6 PIN prompt matching File Cleaner's Light/Dark UI."""

    def __init__(self, store, app=None, parent=None, *, title=None, heading=None, subtitle=None):
        super().__init__(parent)
        self.store = store
        self.creating = store.record is None
        self.accepted_pin = False
        self.colors = (DARK if _is_dark_mode(app) else LIGHT).copy()

        self.setWindowTitle(title or "File Cleaner")
        self.setFixedWidth(356)
        self.setWindowModality(Qt.WindowModality.ApplicationModal)

        c = self.colors
        self.setStyleSheet(f"""
            QDialog {{
                background: {c["window"]};
            }}
            #PinCard {{
                background: {c["surface"]};
                border: 1px solid {c["line"]};
                border-radius: 14px;
            }}
            #PinHeading {{
                color: {c["text"]};
                font-size: 18px;
                font-weight: 700;
                background: transparent;
            }}
            #PinSubtitle {{
                color: {c["muted"]};
                font-size: 12px;
                background: transparent;
            }}
            #PinFieldLabel {{
                color: {c["muted"]};
                font-size: 11px;
                font-weight: 600;
                background: transparent;
            }}
            #PinFieldCard {{
                background: {c["window"]};
                border: 1px solid {c["line"]};
                border-radius: 10px;
            }}
            #PinError {{
                color: #E05A5A;
                font-size: 12px;
                background: transparent;
            }}
            #PinPrimaryBtn {{
                background: {c["accent"]};
                color: #FFFFFF;
                border: none;
                border-radius: 8px;
                padding: 8px 18px;
                font-size: 13px;
                font-weight: 600;
            }}
            #PinPrimaryBtn:hover {{
                background: {c["accent_hover"]};
            }}
            #PinSecondaryBtn {{
                background: {c["button_bg"]};
                color: {c["text"]};
                border: 1px solid {c["button_border"]};
                border-radius: 8px;
                padding: 8px 16px;
                font-size: 13px;
            }}
            #PinSecondaryBtn:hover {{
                background: {c["button_hover"]};
            }}
        """)

        outer = QVBoxLayout(self)
        outer.setContentsMargins(16, 16, 16, 16)

        card = QFrame(self)
        card.setObjectName("PinCard")
        layout = QVBoxLayout(card)
        layout.setContentsMargins(24, 24, 24, 20)
        layout.setSpacing(10)

        icon_lbl = QLabel("", card)
        icon_lbl.setPixmap(_brand_pixmap(c, 44))
        icon_lbl.setAlignment(Qt.AlignmentFlag.AlignCenter)
        icon_lbl.setStyleSheet("background: transparent;")
        layout.addWidget(icon_lbl)

        heading_text = "Set File Cleaner PIN" if self.creating else (heading or "Unlock File Cleaner")
        heading_lbl = QLabel(heading_text, card)
        heading_lbl.setObjectName("PinHeading")
        heading_lbl.setAlignment(Qt.AlignmentFlag.AlignCenter)
        layout.addWidget(heading_lbl)

        subtitle_text = (
            "Choose a 6-digit PIN to protect File Cleaner."
            if self.creating
            else (subtitle or "Enter your 6-digit PIN to continue.")
        )
        subtitle_lbl = QLabel(subtitle_text, card)
        subtitle_lbl.setObjectName("PinSubtitle")
        subtitle_lbl.setAlignment(Qt.AlignmentFlag.AlignCenter)
        subtitle_lbl.setWordWrap(True)
        layout.addWidget(subtitle_lbl)
        layout.addSpacing(4)

        self.pin_field = _PinField(c, self._on_primary_return, card)
        layout.addWidget(self.pin_field)

        self.confirm_field = None
        if self.creating:
            confirm_lbl = QLabel("Confirm PIN", card)
            confirm_lbl.setObjectName("PinFieldLabel")
            confirm_lbl.setAlignment(Qt.AlignmentFlag.AlignCenter)
            layout.addWidget(confirm_lbl)
            self.confirm_field = _PinField(c, self._submit, card)
            layout.addWidget(self.confirm_field)

        self.error_label = QLabel("", card)
        self.error_label.setObjectName("PinError")
        self.error_label.setAlignment(Qt.AlignmentFlag.AlignCenter)
        self.error_label.setWordWrap(True)
        self.error_label.setMinimumHeight(18)
        layout.addWidget(self.error_label)

        outer.addWidget(card)
        self._shake_anim = None
        self.pin_field.focus_input()

    def _shake(self):
        start = self.pos()
        anim = QPropertyAnimation(self, b"pos", self)
        anim.setDuration(260)
        anim.setKeyValueAt(0.0, start)
        anim.setKeyValueAt(0.2, start + QPoint(-10, 0))
        anim.setKeyValueAt(0.4, start + QPoint(10, 0))
        anim.setKeyValueAt(0.6, start + QPoint(-6, 0))
        anim.setKeyValueAt(0.8, start + QPoint(6, 0))
        anim.setKeyValueAt(1.0, start)
        self._shake_anim = anim
        anim.start()

    def _on_primary_return(self):
        if self.confirm_field is not None:
            if len(self.pin_field.text()) == 6:
                self.confirm_field.focus_input()
        else:
            self._submit()

    def _submit(self):
        pin = self.pin_field.text()
        confirmation = self.confirm_field.text() if self.confirm_field is not None else ""
        if len(pin) < 6 or (self.confirm_field is not None and len(confirmation) < 6):
            return
        ok, message, clear = check_pin(self.store, self.creating, pin, confirmation)
        if ok:
            self.accepted_pin = True
            self.accept()
            return
        self.error_label.setText(message)
        self._shake()
        self.pin_field.clear()
        if self.confirm_field is not None:
            self.confirm_field.clear()
        self.pin_field.focus_input()


def prompt(app, store, *, parent=None, title=None, heading=None, subtitle=None):
    dialog = _PinDialog(store, app=app, parent=parent, title=title, heading=heading, subtitle=subtitle)
    dialog.exec()
    return dialog.accepted_pin


def qt_prompt(store):
    return prompt(None, store)
