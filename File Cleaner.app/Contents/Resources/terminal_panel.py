"""Embedded interactive PTY terminal drawer that rises from File Cleaner's footer.

Runs a real macOS login shell inside a POSIX PTY (pty.openpty + QSocketNotifier)
with an xterm-256color / truecolor VT100 screen emulator, scrollback, text selection,
multiple terminal tabs, and automatic dark/light theme adaptation.
"""

from __future__ import annotations

import codecs
from collections import deque
import errno
try:
    import fcntl
except ImportError:
    fcntl = None
from html import escape
from itertools import chain
import os
from pathlib import Path
try:
    import pty
except ImportError:
    pty = None
from shlex import quote
import signal
import struct
import subprocess
import sys
try:
    import termios
except ImportError:
    termios = None
from typing import TypedDict
import unicodedata
from urllib.parse import unquote, urlparse

from PySide6.QtCore import QDateTime, QEvent, QPoint, QRect, QSize, QSocketNotifier, Qt, QTimer
from PySide6.QtGui import (
    QActionGroup,
    QColor,
    QFont,
    QFontMetricsF,
    QKeyEvent,
    QMouseEvent,
    QPainter,
    QPen,
    QWheelEvent,
)
from PySide6.QtWidgets import (
    QApplication,
    QFileDialog,
    QFrame,
    QHBoxLayout,
    QInputDialog,
    QLabel,
    QLineEdit,
    QListWidget,
    QListWidgetItem,
    QMenu,
    QMessageBox,
    QPushButton,
    QScrollBar,
    QSizePolicy,
    QStackedWidget,
    QVBoxLayout,
    QWidget,
)

from file_tabs import FileTabStrip, FileTabVisual
from floating_pip import FloatingPiPWindow, TearOffDragSession, is_outside_tear_off_bounds
from scan_cache import read_json, write_json
from ui_widgets import make_ui_icon


_ATTR_BOLD = 1
_ATTR_DIM = 2
_ATTR_ITALIC = 4
_ATTR_UNDERLINE = 8
_ATTR_INVERSE = 16

_BLANK = (" ", None, None, 0)

_ANSI_DARK = [
    "#1E2128", "#E06C75", "#7CC379", "#E5C07B",
    "#61AFEF", "#C678DD", "#56B6C2", "#D0D7E2",
    "#5C6370", "#F28B94", "#98E095", "#F5D693",
    "#7CC4FF", "#DF96F5", "#72D3DF", "#FFFFFF",
]

_ANSI_LIGHT = [
    "#1D2129", "#C63B46", "#2B8A3E", "#B2750B",
    "#1C7ED6", "#9C36B5", "#0B8694", "#667080",
    "#5A6372", "#E03131", "#2F9E44", "#D98A00",
    "#228BE6", "#AE3EC9", "#1098AD", "#11141A",
]


def _xterm_256_color(idx: int, ansi16: list[QColor]) -> QColor:
    if 0 <= idx < 16:
        return ansi16[idx]
    if 16 <= idx <= 231:
        v = idx - 16
        r = v // 36
        g = (v // 6) % 6
        b = v % 6
        levels = (0, 95, 135, 175, 215, 255)
        return QColor(levels[r], levels[g], levels[b])
    if 232 <= idx <= 255:
        gray = 8 + (idx - 232) * 10
        return QColor(gray, gray, gray)
    return ansi16[7]


def _build_palette(dark: bool) -> list[QColor]:
    base = [QColor(hx) for hx in (_ANSI_DARK if dark else _ANSI_LIGHT)]
    return [_xterm_256_color(i, base) for i in range(256)]


class _TerminalLine(list[tuple]):
    def __init__(self, cells: list[tuple], wrap_at: int = 0):
        super().__init__(cells)
        self.wrap_at = wrap_at

    def fitted(self, cols: int, *, preserve_overflow: bool = False) -> _TerminalLine:
        if len(self) == cols or (preserve_overflow and len(self) > cols):
            return self
        cells = self[:cols] + [_BLANK] * max(0, cols - len(self))
        return _TerminalLine(cells, min(self.wrap_at, cols))


class _TerminalBuffer:
    """Compact VT100 / xterm-256color screen & scrollback buffer."""

    def __init__(
        self,
        cols: int = 80,
        rows: int = 16,
        *,
        on_reply=None,
        on_title=None,
        on_cwd=None,
    ):
        self.cols = max(20, int(cols))
        self.rows = max(4, int(rows))
        self._on_reply = on_reply
        self._on_title = on_title
        self._on_cwd = on_cwd

        self.scrollback: deque[_TerminalLine] = deque(maxlen=2500)
        self.grid = [_TerminalLine([_BLANK] * self.cols) for _ in range(self.rows)]
        self.cx = 0
        self.cy = 0
        self.pending_wrap = False

        self.fg = None
        self.bg = None
        self.attrs = 0

        self.scroll_top = 0
        self.scroll_bottom = self.rows - 1
        self.cursor_visible = True
        self.app_cursor_keys = False
        self.bracketed_paste = False
        self.autowrap = True

        self._saved_cursor = (0, 0, None, None, 0, False)
        self._alt_active = False
        self._primary_backup = None

        self._state = "NORMAL"
        self._csi_buf = ""
        self._osc_buf = ""

    def clear_scrollback(self) -> None:
        self.scrollback.clear()

    def clear_screen(self) -> None:
        self.grid = [_TerminalLine([_BLANK] * self.cols) for _ in range(self.rows)]
        self.cx = 0
        self.cy = 0
        self.pending_wrap = False

    def reset(self) -> None:
        self.fg = None
        self.bg = None
        self.attrs = 0
        self.scroll_top = 0
        self.scroll_bottom = self.rows - 1
        self.cursor_visible = True
        self.app_cursor_keys = False
        self.bracketed_paste = False
        self.autowrap = True
        if self._alt_active:
            self._leave_alt_screen()
        self.clear_screen()

    def resize(self, new_cols: int, new_rows: int) -> None:
        new_cols = max(20, int(new_cols))
        new_rows = max(4, int(new_rows))
        if new_cols == self.cols and new_rows == self.rows:
            return

        # Adjust column width on active screen
        resized_grid = [row.fitted(new_cols, preserve_overflow=not self._alt_active) for row in self.grid]

        if new_rows < self.rows:
            drop = self.rows - new_rows
            if not self._alt_active:
                # Push top rows above cursor into scrollback before trimming bottom
                push_top = min(drop, max(0, self.cy - (new_rows - 1)))
                for i in range(push_top):
                    self.scrollback.append(resized_grid[i])
                resized_grid = resized_grid[push_top:]
                self.cy = max(0, self.cy - push_top)
            resized_grid = resized_grid[:new_rows]
        elif new_rows > self.rows:
            add = new_rows - self.rows
            if not self._alt_active and self.scrollback:
                pull = min(add, len(self.scrollback))
                pulled = [self.scrollback.pop().fitted(new_cols, preserve_overflow=True) for _ in range(pull)]
                pulled.reverse()
                resized_grid = pulled + resized_grid
                self.cy += pull
                add -= pull
            for _ in range(add):
                resized_grid.append(_TerminalLine([_BLANK] * new_cols))

        self.cols = new_cols
        self.rows = new_rows
        self.grid = resized_grid
        self.scroll_top = 0
        self.scroll_bottom = self.rows - 1
        self.cx = max(0, min(self.cx, self.cols - 1))
        self.cy = max(0, min(self.cy, self.rows - 1))
        self.pending_wrap = False

    def _blank_cell(self) -> tuple:
        if self.bg is None:
            return _BLANK
        return (" ", None, self.bg, 0)

    def _blank_line(self) -> _TerminalLine:
        return _TerminalLine([self._blank_cell()] * self.cols)

    def _scroll_up(self, n: int = 1) -> None:
        n = max(1, min(n, self.scroll_bottom - self.scroll_top + 1))
        for _ in range(n):
            removed = self.grid.pop(self.scroll_top)
            if not self._alt_active and self.scroll_top == 0 and self.scroll_bottom == self.rows - 1:
                self.scrollback.append(removed)
            self.grid.insert(self.scroll_bottom, self._blank_line())

    def _scroll_down(self, n: int = 1) -> None:
        n = max(1, min(n, self.scroll_bottom - self.scroll_top + 1))
        for _ in range(n):
            self.grid.pop(self.scroll_bottom)
            self.grid.insert(self.scroll_top, self._blank_line())

    def _linefeed(self, *, wrapped: bool = False) -> None:
        self.pending_wrap = False
        line = self.grid[self.cy]
        if wrapped:
            del line[self.cols:]
        line.wrap_at = self.cols if wrapped else 0
        if self.cy == self.scroll_bottom:
            self._scroll_up(1)
        elif self.cy < self.rows - 1:
            self.cy += 1

    def _reverse_index(self) -> None:
        self.pending_wrap = False
        if self.cy == self.scroll_top:
            self._scroll_down(1)
        elif self.cy > 0:
            self.cy -= 1

    def _enter_alt_screen(self) -> None:
        if self._alt_active:
            return
        self._primary_backup = (
            self.grid,
            self.cx,
            self.cy,
            self.fg,
            self.bg,
            self.attrs,
            self.pending_wrap,
            self.scroll_top,
            self.scroll_bottom,
        )
        self._alt_active = True
        self.grid = [_TerminalLine([_BLANK] * self.cols) for _ in range(self.rows)]
        self.cx = 0
        self.cy = 0
        self.pending_wrap = False
        self.scroll_top = 0
        self.scroll_bottom = self.rows - 1

    def _leave_alt_screen(self) -> None:
        if not self._alt_active or self._primary_backup is None:
            return
        (
            grid,
            cx,
            cy,
            fg,
            bg,
            attrs,
            pending_wrap,
            scroll_top,
            scroll_bottom,
        ) = self._primary_backup
        self._primary_backup = None
        self._alt_active = False
        # Re-fit restored grid if terminal resized while in alt screen
        fitted = [row.fitted(self.cols, preserve_overflow=True) for row in grid[:self.rows]]
        while len(fitted) < self.rows:
            fitted.append(_TerminalLine([_BLANK] * self.cols))
        self.grid = fitted
        self.cx = max(0, min(cx, self.cols - 1))
        self.cy = max(0, min(cy, self.rows - 1))
        self.fg = fg
        self.bg = bg
        self.attrs = attrs
        self.pending_wrap = pending_wrap
        self.scroll_top = max(0, min(scroll_top, self.rows - 1))
        self.scroll_bottom = max(self.scroll_top, min(scroll_bottom, self.rows - 1))

    def _put_char(self, ch: str) -> None:
        if unicodedata.combining(ch):
            col = self.cx if self.pending_wrap else max(0, self.cx - 1)
            prev = self.grid[self.cy][col]
            if prev[0] != " ":
                self.grid[self.cy][col] = (prev[0] + ch, prev[1], prev[2], prev[3])
            return

        if self.pending_wrap:
            if self.autowrap:
                self.cx = 0
                self._linefeed(wrapped=True)
            else:
                self.cx = self.cols - 1
            self.pending_wrap = False

        self.grid[self.cy][self.cx] = (ch, self.fg, self.bg, self.attrs)
        if self.cx >= self.cols - 1:
            self.pending_wrap = True
        else:
            self.cx += 1

    def feed(self, text: str) -> None:
        for ch in text:
            state = self._state
            if state == "NORMAL":
                code = ord(ch)
                if code == 0x1B:  # ESC
                    self._state = "ESC"
                elif code == 0x0D:  # CR
                    self.cx = 0
                    self.pending_wrap = False
                elif code in (0x0A, 0x0B, 0x0C):  # LF, VT, FF
                    self._linefeed()
                elif code == 0x08:  # BS
                    self.pending_wrap = False
                    if self.cx > 0:
                        self.cx -= 1
                elif code == 0x09:  # TAB
                    self.pending_wrap = False
                    self.cx = min(self.cols - 1, ((self.cx // 8) + 1) * 8)
                elif code < 0x20 or code == 0x7F:
                    pass
                else:
                    self._put_char(ch)

            elif state == "ESC":
                if ch == "[":
                    self._csi_buf = ""
                    self._state = "CSI"
                elif ch == "]":
                    self._osc_buf = ""
                    self._state = "OSC"
                elif ch in ("(", ")", "*", "+", "#"):
                    self._state = "CHARSET"
                elif ch in ("P", "_", "^"):
                    self._state = "DCS"
                elif ch == "7":
                    self._saved_cursor = (self.cx, self.cy, self.fg, self.bg, self.attrs, self.pending_wrap)
                    self._state = "NORMAL"
                elif ch == "8":
                    self.cx, self.cy, self.fg, self.bg, self.attrs, self.pending_wrap = self._saved_cursor
                    self.cx = max(0, min(self.cx, self.cols - 1))
                    self.cy = max(0, min(self.cy, self.rows - 1))
                    self._state = "NORMAL"
                elif ch == "D":
                    self._linefeed()
                    self._state = "NORMAL"
                elif ch == "M":
                    self._reverse_index()
                    self._state = "NORMAL"
                elif ch == "E":
                    self.cx = 0
                    self._linefeed()
                    self._state = "NORMAL"
                elif ch == "c":
                    self.reset()
                    self._state = "NORMAL"
                else:
                    self._state = "NORMAL"

            elif state == "CHARSET":
                self._state = "NORMAL"

            elif state == "CSI":
                code = ord(ch)
                if 0x40 <= code <= 0x7E:
                    self._handle_csi(self._csi_buf, ch)
                    self._csi_buf = ""
                    self._state = "NORMAL"
                elif code == 0x1B:
                    self._csi_buf = ""
                    self._state = "ESC"
                elif len(self._csi_buf) < 128:
                    self._csi_buf += ch

            elif state == "OSC":
                if ch == "\x07":
                    self._handle_osc(self._osc_buf)
                    self._osc_buf = ""
                    self._state = "NORMAL"
                elif ch == "\x1b":
                    self._state = "OSC_ESC"
                elif len(self._osc_buf) < 1024:
                    self._osc_buf += ch

            elif state == "OSC_ESC":
                if ch == "\\":
                    self._handle_osc(self._osc_buf)
                    self._osc_buf = ""
                    self._state = "NORMAL"
                else:
                    self._osc_buf = ""
                    self._state = "NORMAL"

            elif state == "DCS":
                if ch == "\x1b":
                    self._state = "OSC_ESC"
                elif ch == "\x07":
                    self._state = "NORMAL"

    def _parse_params(self, raw: str) -> list[int]:
        if not raw:
            return []
        out = []
        for part in raw.split(";"):
            try:
                out.append(int(part) if part else 0)
            except ValueError:
                out.append(0)
        return out

    def _handle_osc(self, payload: str) -> None:
        if ";" not in payload:
            return
        code_str, data = payload.split(";", 1)
        if code_str in ("0", "2") and callable(self._on_title):
            self._on_title(data.strip())
        elif code_str == "7" and callable(self._on_cwd):
            try:
                parsed = urlparse(data.strip())
                if parsed.scheme == "file" and parsed.path:
                    cwd = unquote(parsed.path)
                    if os.path.isdir(cwd):
                        self._on_cwd(cwd)
            except Exception:
                pass

    def _handle_sgr(self, params: list[int]) -> None:
        if not params:
            params = [0]
        i = 0
        n = len(params)
        while i < n:
            p = params[i]
            if p == 0:
                self.fg = None
                self.bg = None
                self.attrs = 0
            elif p == 1:
                self.attrs |= _ATTR_BOLD
            elif p == 2:
                self.attrs |= _ATTR_DIM
            elif p == 3:
                self.attrs |= _ATTR_ITALIC
            elif p == 4:
                self.attrs |= _ATTR_UNDERLINE
            elif p == 7:
                self.attrs |= _ATTR_INVERSE
            elif p == 22:
                self.attrs &= ~(_ATTR_BOLD | _ATTR_DIM)
            elif p == 23:
                self.attrs &= ~_ATTR_ITALIC
            elif p == 24:
                self.attrs &= ~_ATTR_UNDERLINE
            elif p == 27:
                self.attrs &= ~_ATTR_INVERSE
            elif 30 <= p <= 37:
                self.fg = p - 30
            elif p == 39:
                self.fg = None
            elif 40 <= p <= 47:
                self.bg = p - 40
            elif p == 49:
                self.bg = None
            elif 90 <= p <= 97:
                self.fg = p - 90 + 8
            elif 100 <= p <= 107:
                self.bg = p - 100 + 8
            elif p in (38, 48) and i + 1 < n:
                is_fg = (p == 38)
                mode = params[i + 1]
                if mode == 5 and i + 2 < n:
                    val = max(0, min(255, params[i + 2]))
                    if is_fg:
                        self.fg = val
                    else:
                        self.bg = val
                    i += 2
                elif mode == 2 and i + 4 < n:
                    rgb = (
                        max(0, min(255, params[i + 2])),
                        max(0, min(255, params[i + 3])),
                        max(0, min(255, params[i + 4])),
                    )
                    if is_fg:
                        self.fg = rgb
                    else:
                        self.bg = rgb
                    i += 4
            i += 1

    def _handle_csi(self, raw: str, cmd: str) -> None:
        private = raw.startswith("?")
        clean = raw[1:] if private else raw
        # Strip intermediate characters like '>' or '!'
        if clean and clean[0] in (">", "!", "="):
            if cmd == "c" and callable(self._on_reply):
                self._on_reply(b"\x1b[>0;0;0c")
            return
        params = self._parse_params(clean)

        if private:
            if cmd in ("h", "l"):
                enable = (cmd == "h")
                for p in params:
                    if p == 25:
                        self.cursor_visible = enable
                    elif p == 1:
                        self.app_cursor_keys = enable
                    elif p == 7:
                        self.autowrap = enable
                    elif p == 2004:
                        self.bracketed_paste = enable
                    elif p in (47, 1047, 1049):
                        if enable:
                            self._enter_alt_screen()
                        else:
                            self._leave_alt_screen()
            return

        p0 = params[0] if params else 0
        n1 = max(1, p0)

        if cmd == "m":
            self._handle_sgr(params)
        elif cmd == "A":
            self.pending_wrap = False
            self.cy = max(self.scroll_top, self.cy - n1)
        elif cmd == "B":
            self.pending_wrap = False
            self.cy = min(self.scroll_bottom, self.cy + n1)
        elif cmd == "C":
            self.pending_wrap = False
            self.cx = min(self.cols - 1, self.cx + n1)
        elif cmd == "D":
            self.pending_wrap = False
            self.cx = max(0, self.cx - n1)
        elif cmd == "E":
            self.pending_wrap = False
            self.cx = 0
            self.cy = min(self.scroll_bottom, self.cy + n1)
        elif cmd == "F":
            self.pending_wrap = False
            self.cx = 0
            self.cy = max(self.scroll_top, self.cy - n1)
        elif cmd in ("G", "`"):
            self.pending_wrap = False
            self.cx = max(0, min(self.cols - 1, n1 - 1))
        elif cmd == "d":
            self.pending_wrap = False
            self.cy = max(0, min(self.rows - 1, n1 - 1))
        elif cmd in ("H", "f"):
            self.pending_wrap = False
            row = (params[0] if len(params) >= 1 and params[0] > 0 else 1) - 1
            col = (params[1] if len(params) >= 2 and params[1] > 0 else 1) - 1
            self.cy = max(0, min(self.rows - 1, row))
            self.cx = max(0, min(self.cols - 1, col))
        elif cmd == "J":
            blank = self._blank_cell()
            if p0 == 0:
                row = self.grid[self.cy]
                row[self.cx:] = [blank] * (self.cols - self.cx)
                row.wrap_at = 0
                for r in range(self.cy + 1, self.rows):
                    self.grid[r] = self._blank_line()
            elif p0 == 1:
                for r in range(0, self.cy):
                    self.grid[r] = self._blank_line()
                for c in range(0, self.cx + 1):
                    self.grid[self.cy][c] = blank
            elif p0 == 2:
                self.grid = [self._blank_line() for _ in range(self.rows)]
            elif p0 == 3:
                self.scrollback.clear()
                self.grid = [self._blank_line() for _ in range(self.rows)]
        elif cmd == "K":
            blank = self._blank_cell()
            row = self.grid[self.cy]
            if p0 == 0:
                row[self.cx:] = [blank] * (self.cols - self.cx)
                row.wrap_at = 0
            elif p0 == 1:
                for c in range(0, self.cx + 1):
                    row[c] = blank
            elif p0 == 2:
                self.grid[self.cy] = self._blank_line()
        elif cmd == "L":
            if self.scroll_top <= self.cy <= self.scroll_bottom:
                count = min(n1, self.scroll_bottom - self.cy + 1)
                for _ in range(count):
                    self.grid.pop(self.scroll_bottom)
                    self.grid.insert(self.cy, self._blank_line())
        elif cmd == "M":
            if self.scroll_top <= self.cy <= self.scroll_bottom:
                count = min(n1, self.scroll_bottom - self.cy + 1)
                for _ in range(count):
                    self.grid.pop(self.cy)
                    self.grid.insert(self.scroll_bottom, self._blank_line())
        elif cmd == "@":
            blank = self._blank_cell()
            row = self.grid[self.cy]
            count = min(n1, self.cols - self.cx)
            row[self.cx:] = ([blank] * count + row[self.cx:])[:self.cols - self.cx]
        elif cmd == "P":
            blank = self._blank_cell()
            row = self.grid[self.cy]
            count = min(n1, self.cols - self.cx)
            row[self.cx:] = row[self.cx + count:self.cols] + [blank] * count
        elif cmd == "X":
            blank = self._blank_cell()
            row = self.grid[self.cy]
            for c in range(self.cx, min(self.cols, self.cx + n1)):
                row[c] = blank
        elif cmd == "S":
            self._scroll_up(n1)
        elif cmd == "T":
            self._scroll_down(n1)
        elif cmd == "r":
            top = (params[0] if len(params) >= 1 and params[0] > 0 else 1) - 1
            bottom = (params[1] if len(params) >= 2 and params[1] > 0 else self.rows) - 1
            top = max(0, min(top, self.rows - 1))
            bottom = max(top, min(bottom, self.rows - 1))
            self.scroll_top = top
            self.scroll_bottom = bottom
            self.cx = 0
            self.cy = 0
            self.pending_wrap = False
        elif cmd == "s":
            self._saved_cursor = (self.cx, self.cy, self.fg, self.bg, self.attrs, self.pending_wrap)
        elif cmd == "u":
            self.cx, self.cy, self.fg, self.bg, self.attrs, self.pending_wrap = self._saved_cursor
            self.cx = max(0, min(self.cx, self.cols - 1))
            self.cy = max(0, min(self.cy, self.rows - 1))
        elif cmd == "n" and p0 == 6 and callable(self._on_reply):
            self._on_reply(f"\x1b[{self.cy + 1};{self.cx + 1}R".encode("ascii"))
        elif cmd == "c" and callable(self._on_reply):
            self._on_reply(b"\x1b[?1;2c")


def _preexec_ctty() -> None:
    os.setsid()
    try:
        fcntl.ioctl(0, termios.TIOCSCTTY, 0)
    except OSError:
        pass


def _query_pids_cwd(pids: list[int]) -> dict[int, Path]:
    """Query live working directories for shell PIDs via a single lsof call."""
    if not pids:
        return {}
    pid_arg = ",".join(str(p) for p in pids)
    try:
        proc = subprocess.run(
            ["/usr/sbin/lsof", "-a", "-d", "cwd", "-p", pid_arg, "-Fn"],
            capture_output=True,
            text=True,
            timeout=0.5,
            check=False,
        )
    except (OSError, subprocess.SubprocessError):
        return {}
    result: dict[int, Path] = {}
    cur_pid: int | None = None
    for line in proc.stdout.splitlines():
        if line.startswith("p"):
            try:
                cur_pid = int(line[1:])
            except ValueError:
                cur_pid = None
        elif line.startswith("n") and cur_pid is not None:
            raw = line[1:]
            if raw and os.path.isdir(raw):
                result[cur_pid] = Path(raw)
    return result


def _line_content_width(line: list[tuple]) -> int:
    end = len(line)
    while end > 0 and line[end - 1] == _BLANK:
        end -= 1
    return end


class _TerminalCanvas(QWidget):
    """QPainter-rendered terminal viewport with selection, mouse wheel, and keyboard handling."""

    def __init__(self, session: "_TerminalSession", parent: QWidget | None = None):
        super().__init__(parent)
        self.session = session
        self.setFocusPolicy(Qt.FocusPolicy.StrongFocus)
        self.setAttribute(Qt.WidgetAttribute.WA_InputMethodEnabled, True)
        self.setAttribute(Qt.WidgetAttribute.WA_OpaquePaintEvent, True)
        self.setCursor(Qt.CursorShape.IBeamCursor)
        self.setContextMenuPolicy(Qt.ContextMenuPolicy.CustomContextMenu)
        self.customContextMenuRequested.connect(self._show_context_menu)

        self._pad_x = 10
        self._pad_y = 6
        self._font_size = 12.5
        self._font = self._make_font(self._font_size)
        self._bold_font = self._make_font(self._font_size, bold=True)
        self._italic_font = self._make_font(self._font_size, italic=True)
        self._cell_w = 7.5
        self._cell_h = 16.0
        self._ascent = 12.5
        self._update_metrics()

        self._dark = True
        self._bg_color = QColor("#15181F")
        self._fg_color = QColor("#E6EAF2")
        self._cursor_color = QColor("#5B9DF9")
        self._sel_color = QColor(91, 157, 249, 95)
        self._palette = _build_palette(True)

        self.wrap_lines = False
        self._overflow_lines: list[list[tuple]] | None = None
        self._overflow_cursor = (0, 0)
        self._follow_cursor = False
        self._scroll_offset = 0  # lines scrolled up from bottom
        self._sel_start: tuple[int, int] | None = None
        self._sel_end: tuple[int, int] | None = None
        self._dragging_sel = False

    def _make_font(self, pt: float, *, bold: bool = False, italic: bool = False) -> QFont:
        font = QFont("Menlo")
        font.setStyleHint(QFont.StyleHint.Monospace)
        font.setFixedPitch(True)
        font.setPointSizeF(pt)
        font.setBold(bold)
        font.setItalic(italic)
        return font

    def _update_metrics(self) -> None:
        fm = QFontMetricsF(self._font)
        self._cell_w = max(5.0, fm.horizontalAdvance("M"))
        self._cell_h = max(12.0, fm.height() + 1.0)
        self._ascent = fm.ascent()

    def set_font_size(self, pt: float) -> None:
        clamped = max(9.5, min(22.0, float(pt)))
        if abs(clamped - self._font_size) < 0.05:
            return
        self._font_size = clamped
        self._font = self._make_font(clamped)
        self._bold_font = self._make_font(clamped, bold=True)
        self._italic_font = self._make_font(clamped, italic=True)
        self._update_metrics()
        self.session.sync_grid_size()
        self.session.notify_command_submitted()
        self.update()

    def apply_theme(self, colors: dict, dark: bool) -> None:
        self._dark = bool(dark)
        self._bg_color = QColor("#14171D" if dark else "#F7F8FA")
        self._fg_color = QColor(colors.get("text", "#E6EAF2" if dark else "#1D2129"))
        accent = QColor(colors.get("accent", "#5B9DF9"))
        self._cursor_color = QColor(accent)
        sel = QColor(accent)
        sel.setAlpha(95 if dark else 75)
        self._sel_color = sel
        self._palette = _build_palette(dark)
        self.update()

    def compute_grid_size(self) -> tuple[int, int]:
        avail_h = max(48, self.height() - self._pad_y * 2)
        cols = max(20, self.visible_columns())
        rows = max(4, int(avail_h // self._cell_h))
        return cols, rows

    def visible_columns(self) -> int:
        return max(1, int((self.width() - self._pad_x * 2) // self._cell_w))

    def overflow_active(self) -> bool:
        return not self.wrap_lines and not self.session.buf._alt_active

    def refresh_display_lines(self) -> None:
        if not self.overflow_active():
            self._overflow_lines = None
            return
        buf = self.session.buf
        cursor_row = len(buf.scrollback) + buf.cy
        lines = []
        continuation = []
        for index, line in enumerate(chain(buf.scrollback, buf.grid)):
            if index == cursor_row:
                self._overflow_cursor = (len(lines), len(continuation) + buf.cx)
            if line.wrap_at:
                continuation.extend(line[:line.wrap_at])
            elif continuation:
                continuation.extend(line)
                lines.append(continuation)
                continuation = []
            else:
                lines.append(line)
        if continuation:
            lines.append(continuation)
        self._overflow_lines = lines

    def scrollback_rows(self) -> int:
        buf = self.session.buf
        if self._overflow_lines is not None:
            return max(0, len(self._overflow_lines) - buf.rows)
        return 0 if buf._alt_active else len(buf.scrollback)

    def _first_column(self) -> int:
        return self.session.horizontal_scrollbar.value() if self._overflow_lines is not None else 0

    def clamp_scroll(self) -> None:
        self._scroll_offset = max(0, min(self._scroll_offset, self.scrollback_rows()))

    def scroll_to_bottom(self) -> None:
        self._follow_cursor = True
        if self._scroll_offset != 0:
            self._scroll_offset = 0
            self.session.sync_scrollbar()
            self.update()

    def _line_at_abs(self, abs_row: int) -> list[tuple] | None:
        if self._overflow_lines is not None:
            return self._overflow_lines[abs_row] if 0 <= abs_row < len(self._overflow_lines) else None
        buf = self.session.buf
        sb_len = 0 if buf._alt_active else len(buf.scrollback)
        if abs_row < 0:
            return None
        if not buf._alt_active and abs_row < sb_len:
            return buf.scrollback[abs_row]
        grid_row = abs_row - sb_len
        if 0 <= grid_row < len(buf.grid):
            return buf.grid[grid_row]
        return None

    def _pos_to_abs_cell(self, pos: QPoint) -> tuple[int, int]:
        buf = self.session.buf
        col = self._first_column() + int((pos.x() - self._pad_x) // self._cell_w)
        row = int((pos.y() - self._pad_y) // self._cell_h)
        row = max(0, min(buf.rows - 1, row))
        abs_row = self.scrollback_rows() - self._scroll_offset + row
        cols = buf.cols
        if self._overflow_lines is not None:
            abs_row = min(len(self._overflow_lines) - 1, abs_row)
            cols = len(self._overflow_lines[abs_row])
        return abs_row, max(0, min(cols - 1, col))

    def _normalized_selection(self) -> tuple[tuple[int, int], tuple[int, int]] | None:
        if self._sel_start is None or self._sel_end is None or self._sel_start == self._sel_end:
            return None
        return (
            (self._sel_start, self._sel_end)
            if self._sel_start <= self._sel_end
            else (self._sel_end, self._sel_start)
        )

    def selected_text(self) -> str:
        norm = self._normalized_selection()
        if norm is None:
            return ""
        (r1, c1), (r2, c2) = norm
        lines = []
        for abs_r in range(r1, r2 + 1):
            row = self._line_at_abs(abs_r)
            if row is None:
                continue
            start_c = c1 if abs_r == r1 else 0
            end_c = (c2 + 1) if abs_r == r2 else len(row)
            text = "".join(cell[0] for cell in row[start_c:end_c])
            lines.append(text.rstrip(" "))
        return "\n".join(lines)

    def copy_selection(self) -> bool:
        text = self.selected_text()
        if not text:
            return False
        QApplication.clipboard().setText(text)
        return True

    def paste_clipboard(self) -> None:
        self.paste_text(QApplication.clipboard().text())

    def paste_text(self, text: str) -> None:
        if not text:
            return
        self.scroll_to_bottom()
        data = text.replace("\r\n", "\r").replace("\n", "\r").encode("utf-8", errors="replace")
        if self.session.buf.bracketed_paste:
            data = b"\x1b[200~" + data + b"\x1b[201~"
        self.session.write_pty(data)

    def select_all_visible(self) -> None:
        buf = self.session.buf
        top_abs = self.scrollback_rows() - self._scroll_offset
        last_row = top_abs + buf.rows - 1
        last_col = buf.cols - 1
        if self._overflow_lines is not None:
            last_row = min(len(self._overflow_lines) - 1, last_row)
            last_col = len(self._overflow_lines[last_row]) - 1
        self._sel_start = (top_abs, 0)
        self._sel_end = (last_row, last_col)
        self.update()

    def clear_selection(self) -> None:
        if self._sel_start is not None or self._sel_end is not None:
            self._sel_start = None
            self._sel_end = None
            self.update()

    def _show_context_menu(self, pos: QPoint) -> None:
        menu = QMenu(self)
        selection = self.selected_text()
        act_copy = menu.addAction("Copy")
        act_copy.setEnabled(bool(selection))
        act_copy.triggered.connect(self.copy_selection)
        act_favorite = menu.addAction("Save Selection as Favorite…")
        act_favorite.setEnabled(bool(selection.strip()))
        act_favorite.triggered.connect(lambda: self.session.save_favorite(selection))
        act_paste = menu.addAction("Paste")
        act_paste.triggered.connect(self.paste_clipboard)
        menu.addSeparator()
        act_clear = menu.addAction("Clear")
        act_clear.triggered.connect(self.session.clear_terminal)
        act_ext = menu.addAction("Open in macOS Terminal")
        act_ext.triggered.connect(self.session.open_external_terminal)
        menu.exec(self.mapToGlobal(pos))

    def resizeEvent(self, event) -> None:
        super().resizeEvent(event)
        self.session.sync_grid_size()

    def mousePressEvent(self, event: QMouseEvent) -> None:
        self.setFocus()
        if event.button() == Qt.MouseButton.LeftButton:
            cell = self._pos_to_abs_cell(event.position().toPoint())
            self._sel_start = cell
            self._sel_end = cell
            self._dragging_sel = True
            self.update()
            event.accept()
            return
        super().mousePressEvent(event)

    def mouseDoubleClickEvent(self, event: QMouseEvent) -> None:
        if event.button() == Qt.MouseButton.LeftButton:
            abs_r, col = self._pos_to_abs_cell(event.position().toPoint())
            row = self._line_at_abs(abs_r)
            if row is not None and 0 <= col < len(row):
                is_word = lambda ch: ch.isalnum() or ch in "_-./:~@"
                if is_word(row[col][0]):
                    c1 = col
                    while c1 > 0 and is_word(row[c1 - 1][0]):
                        c1 -= 1
                    c2 = col
                    while c2 + 1 < len(row) and is_word(row[c2 + 1][0]):
                        c2 += 1
                    self._sel_start = (abs_r, c1)
                    self._sel_end = (abs_r, c2)
                    self._dragging_sel = False
                    self.update()
                    event.accept()
                    return
        super().mouseDoubleClickEvent(event)

    def mouseMoveEvent(self, event: QMouseEvent) -> None:
        if self._dragging_sel and (event.buttons() & Qt.MouseButton.LeftButton):
            self._sel_end = self._pos_to_abs_cell(event.position().toPoint())
            self.update()
            event.accept()
            return
        super().mouseMoveEvent(event)

    def mouseReleaseEvent(self, event: QMouseEvent) -> None:
        if event.button() == Qt.MouseButton.LeftButton and self._dragging_sel:
            self._dragging_sel = False
            if self._sel_start == self._sel_end:
                self._sel_start = None
                self._sel_end = None
                self.update()
            event.accept()
            return
        super().mouseReleaseEvent(event)

    def wheelEvent(self, event: QWheelEvent) -> None:
        if self.session.buf._alt_active:
            # Send arrow keys in alternate screen (e.g. less / vim)
            dy = event.angleDelta().y()
            if dy != 0:
                seq = b"\x1b[A" if dy > 0 else b"\x1b[B"
                steps = max(1, min(3, abs(dy) // 40))
                self.session.write_pty(seq * steps)
            event.accept()
            return

        pixel_delta = event.pixelDelta()
        angle_delta = event.angleDelta()
        pixel_dy = pixel_delta.y()
        angle_dy = angle_delta.y()
        if self._overflow_lines is not None:
            horizontal = pixel_delta.x() or angle_delta.x()
            vertical = pixel_dy or angle_dy
            if event.modifiers() & Qt.KeyboardModifier.ShiftModifier:
                horizontal = horizontal or vertical
            if horizontal and (abs(horizontal) >= abs(vertical) or not vertical):
                scale = self._cell_w if not pixel_delta.isNull() else 24
                step = round(horizontal / scale) or (1 if horizontal > 0 else -1)
                scrollbar = self.session.horizontal_scrollbar
                scrollbar.setValue(scrollbar.value() - step)
                event.accept()
                return
        if pixel_dy != 0:
            lines = int(round(pixel_dy / max(10.0, self._cell_h * 0.75)))
            if lines == 0:
                lines = 1 if pixel_dy > 0 else -1
        elif angle_dy != 0:
            lines = int(round((angle_dy / 120.0) * 3))
            if lines == 0:
                lines = 1 if angle_dy > 0 else -1
        else:
            return
        self._scroll_offset += lines
        self.clamp_scroll()
        self.session.sync_scrollbar()
        self.update()
        event.accept()

    def event(self, ev) -> bool:
        if ev.type() == QEvent.Type.KeyPress and ev.key() in (Qt.Key.Key_Tab, Qt.Key.Key_Backtab):
            ctrl_mod = Qt.KeyboardModifier.MetaModifier if sys.platform == "darwin" else Qt.KeyboardModifier.ControlModifier
            if not (ev.modifiers() & ctrl_mod):
                self.keyPressEvent(ev)
                return True
        return super().event(ev)

    def keyPressEvent(self, event: QKeyEvent) -> None:
        key = event.key()
        mods = event.modifiers()
        is_mac = (sys.platform == "darwin")
        cmd_mod = Qt.KeyboardModifier.ControlModifier if is_mac else Qt.KeyboardModifier.MetaModifier
        ctrl_mod = Qt.KeyboardModifier.MetaModifier if is_mac else Qt.KeyboardModifier.ControlModifier

        has_cmd = bool(mods & cmd_mod)
        has_ctrl = bool(mods & ctrl_mod)
        has_alt = bool(mods & Qt.KeyboardModifier.AltModifier)
        has_shift = bool(mods & Qt.KeyboardModifier.ShiftModifier)

        # macOS Command shortcuts (Copy/Paste/Clear/Zoom/Line nav)
        if has_cmd and not has_ctrl:
            if key == Qt.Key.Key_C:
                if self.copy_selection():
                    event.accept()
                    return
                event.ignore()
                return
            if key == Qt.Key.Key_V:
                self.paste_clipboard()
                event.accept()
                return
            if key == Qt.Key.Key_K:
                self.session.clear_terminal()
                event.accept()
                return
            if key == Qt.Key.Key_A:
                self.select_all_visible()
                event.accept()
                return
            if key in (Qt.Key.Key_Plus, Qt.Key.Key_Equal):
                self.set_font_size(self._font_size + 1.0)
                event.accept()
                return
            if key == Qt.Key.Key_Minus:
                self.set_font_size(self._font_size - 1.0)
                event.accept()
                return
            if key == Qt.Key.Key_0:
                self.set_font_size(12.5)
                event.accept()
                return
            if key == Qt.Key.Key_Left:
                self.scroll_to_bottom()
                self.session.write_pty(b"\x01")
                event.accept()
                return
            if key == Qt.Key.Key_Right:
                self.scroll_to_bottom()
                self.session.write_pty(b"\x05")
                event.accept()
                return
            if key == Qt.Key.Key_Backspace:
                self.scroll_to_bottom()
                self.session.write_pty(b"\x15")
                event.accept()
                return
            # Let app-level Cmd shortcuts (Cmd+B, Cmd+J, Cmd+Q, Cmd+R, etc.) bubble up
            event.ignore()
            return

        # Shift+PageUp / Shift+PageDown for scrollback
        if has_shift and key in (Qt.Key.Key_PageUp, Qt.Key.Key_PageDown):
            step = max(3, self.session.buf.rows - 2)
            self._scroll_offset += step if key == Qt.Key.Key_PageUp else -step
            self.clamp_scroll()
            self.session.sync_scrollbar()
            self.update()
            event.accept()
            return

        # If shell exited, Enter restarts it
        if not self.session.is_running:
            if key in (Qt.Key.Key_Return, Qt.Key.Key_Enter):
                self.session.restart()
                event.accept()
                return
            return

        # Physical Control key combinations (^C, ^D, ^Z, ^L, ^A..^Z, etc.)
        if has_ctrl:
            data = None
            if Qt.Key.Key_A <= key <= Qt.Key.Key_Z:
                data = bytes([key - Qt.Key.Key_A + 1])
            elif key == Qt.Key.Key_Space:
                data = b"\x00"
            elif key == Qt.Key.Key_BracketLeft:
                data = b"\x1b"
            elif key == Qt.Key.Key_Backslash:
                data = b"\x1c"
            elif key == Qt.Key.Key_BracketRight:
                data = b"\x1d"
            elif key == Qt.Key.Key_6:
                data = b"\x1e"
            elif key == Qt.Key.Key_Underscore or key == Qt.Key.Key_Minus:
                data = b"\x1f"
            elif key == Qt.Key.Key_QuoteLeft:
                # Let Ctrl+` bubble up to toggle the terminal drawer
                event.ignore()
                return
            if data is not None:
                self.clear_selection()
                self.scroll_to_bottom()
                self.session.write_pty(data)
                event.accept()
                return

        app_cur = self.session.buf.app_cursor_keys
        seq = None
        if key in (Qt.Key.Key_Return, Qt.Key.Key_Enter):
            seq = b"\r"
        elif key == Qt.Key.Key_Backspace:
            seq = b"\x1b\x7f" if has_alt else b"\x7f"
        elif key == Qt.Key.Key_Delete:
            seq = b"\x1b[3~"
        elif key == Qt.Key.Key_Tab:
            seq = b"\x1b[Z" if has_shift else b"\t"
        elif key == Qt.Key.Key_Backtab:
            seq = b"\x1b[Z"
        elif key == Qt.Key.Key_Escape:
            seq = b"\x1b"
        elif key == Qt.Key.Key_Up:
            seq = b"\x1bOA" if app_cur else b"\x1b[A"
        elif key == Qt.Key.Key_Down:
            seq = b"\x1bOB" if app_cur else b"\x1b[B"
        elif key == Qt.Key.Key_Right:
            seq = b"\x1bf" if has_alt else (b"\x1bOC" if app_cur else b"\x1b[C")
        elif key == Qt.Key.Key_Left:
            seq = b"\x1bb" if has_alt else (b"\x1bOD" if app_cur else b"\x1b[D")
        elif key == Qt.Key.Key_Home:
            seq = b"\x1bOH" if app_cur else b"\x1b[H"
        elif key == Qt.Key.Key_End:
            seq = b"\x1bOF" if app_cur else b"\x1b[F"
        elif key == Qt.Key.Key_PageUp:
            seq = b"\x1b[5~"
        elif key == Qt.Key.Key_PageDown:
            seq = b"\x1b[6~"
        elif key == Qt.Key.Key_Insert:
            seq = b"\x1b[2~"
        else:
            txt = event.text()
            if txt:
                encoded = txt.encode("utf-8")
                seq = (b"\x1b" + encoded) if (has_alt and len(txt) == 1 and ord(txt) < 128) else encoded

        if seq is not None:
            self.clear_selection()
            self.scroll_to_bottom()
            self.session.write_pty(seq)
            if seq == b"\r":
                self.session.notify_command_submitted()
            event.accept()
            return
        super().keyPressEvent(event)

    def _resolve_color(self, spec, default: QColor, *, bold_bright: bool = False) -> QColor:
        if spec is None:
            return default
        if isinstance(spec, int):
            idx = spec + 8 if (bold_bright and 0 <= spec < 8) else spec
            return self._palette[idx]
        if isinstance(spec, tuple) and len(spec) == 3:
            return QColor(spec[0], spec[1], spec[2])
        return default

    def paintEvent(self, _event) -> None:
        painter = QPainter(self)
        painter.fillRect(self.rect(), self._bg_color)

        buf = self.session.buf
        self.clamp_scroll()
        top_abs = self.scrollback_rows() - self._scroll_offset
        sel = self._normalized_selection()

        cw = self._cell_w
        ch = self._cell_h
        ascent = self._ascent
        first_col = self._first_column()
        last_col = first_col + self.visible_columns() if self._overflow_lines is not None else buf.cols
        px = self._pad_x - first_col * cw
        py = self._pad_y

        for r in range(buf.rows):
            abs_r = top_abs + r
            line = self._line_at_abs(abs_r)
            if line is None:
                continue
            y = py + r * ch
            y_int = int(y)
            h_int = int(ch) + 1
            limit = min(last_col, len(line))

            # Draw cell backgrounds & selection highlights
            for c in range(first_col, limit):
                char, fg_spec, bg_spec, attrs = line[c]
                is_inv = bool(attrs & _ATTR_INVERSE)
                cell_bg = None
                if is_inv:
                    cell_bg = self._resolve_color(fg_spec, self._fg_color, bold_bright=bool(attrs & _ATTR_BOLD))
                elif bg_spec is not None:
                    cell_bg = self._resolve_color(bg_spec, self._bg_color)

                if cell_bg is not None:
                    painter.fillRect(int(px + c * cw), y_int, int(cw) + 1, h_int, cell_bg)

                if sel is not None:
                    (sr1, sc1), (sr2, sc2) = sel
                    if sr1 <= abs_r <= sr2:
                        in_sel = True
                        if abs_r == sr1 and c < sc1:
                            in_sel = False
                        if abs_r == sr2 and c > sc2:
                            in_sel = False
                        if in_sel:
                            painter.fillRect(int(px + c * cw), y_int, int(cw) + 1, h_int, self._sel_color)

            # Draw text runs per row (grouped by style for fast painting)
            c = first_col
            while c < limit:
                char, fg_spec, bg_spec, attrs = line[c]
                if char == " " and not (attrs & _ATTR_UNDERLINE):
                    c += 1
                    continue
                run_start = c
                run_chars = [char]
                c += 1
                while c < limit:
                    nc, nfg, nbg, nattrs = line[c]
                    if nfg == fg_spec and nbg == bg_spec and nattrs == attrs:
                        run_chars.append(nc)
                        c += 1
                    else:
                        break
                text = "".join(run_chars)
                is_bold = bool(attrs & _ATTR_BOLD)
                is_dim = bool(attrs & _ATTR_DIM)
                is_italic = bool(attrs & _ATTR_ITALIC)
                is_inv = bool(attrs & _ATTR_INVERSE)

                fg_color = (
                    self._resolve_color(bg_spec, self._bg_color)
                    if is_inv
                    else self._resolve_color(fg_spec, self._fg_color, bold_bright=is_bold)
                )
                if is_dim:
                    fg_color = QColor(fg_color)
                    fg_color.setAlpha(155)

                if is_bold:
                    painter.setFont(self._bold_font)
                elif is_italic:
                    painter.setFont(self._italic_font)
                else:
                    painter.setFont(self._font)
                painter.setPen(fg_color)
                x = px + run_start * cw
                painter.drawText(int(x), int(y + ascent), text)
                if attrs & _ATTR_UNDERLINE:
                    u_y = int(y + ascent + 2)
                    painter.drawLine(int(x), u_y, int(x + len(run_chars) * cw), u_y)

        # Draw cursor when at bottom of scrollback and visible
        cursor_row, cursor_col = self._overflow_cursor if self._overflow_lines is not None else (top_abs + buf.cy, buf.cx)
        if (self._scroll_offset == 0 and buf.cursor_visible and self.session.is_running
                and top_abs <= cursor_row < top_abs + buf.rows and first_col <= cursor_col < last_col):
            cx = px + cursor_col * cw
            cy = py + (cursor_row - top_abs) * ch
            if self.hasFocus():
                cur_rect = QRect(int(cx), int(cy + 1), max(2, int(cw)), max(8, int(ch - 1)))
                cfill = QColor(self._cursor_color)
                cfill.setAlpha(210)
                painter.fillRect(cur_rect, cfill)
                # Re-draw character under solid cursor for high contrast
                cur_cell = buf.grid[buf.cy][buf.cx]
                if cur_cell[0] != " ":
                    painter.setFont(self._font)
                    painter.setPen(self._bg_color)
                    painter.drawText(int(cx), int(cy + ascent), cur_cell[0])
            else:
                painter.setPen(QPen(self._cursor_color, 1.2))
                painter.setBrush(Qt.BrushStyle.NoBrush)
                painter.drawRect(int(cx), int(cy + 1), max(2, int(cw - 1)), max(8, int(ch - 2)))


class _TerminalSession(QWidget):
    """One interactive shell tab: PTY process + VT100 buffer + canvas + scrollbar."""

    def __init__(
        self,
        cwd: Path,
        *,
        on_meta_changed,
        on_open_external,
        on_save_favorite,
        on_activity=None,
        restored_lines: list[str] | None = None,
        parent: QWidget | None = None,
    ):
        super().__init__(parent)
        self.cwd = Path(os.path.abspath(cwd)) if cwd else Path.home()
        self.title = self.cwd.name or str(self.cwd)
        self._on_meta_changed = on_meta_changed
        self._on_open_external = on_open_external
        self.save_favorite = on_save_favorite
        self._on_activity = on_activity
        self._initial_history_lines: list[str] | None = list(restored_lines) if restored_lines else None

        self._master_fd: int | None = None
        self._proc: subprocess.Popen | None = None
        self._notifier: QSocketNotifier | None = None
        self._win_pty = None
        self._win_poll_timer: QTimer | None = None
        self._decoder = codecs.getincrementaldecoder("utf-8")("replace")
        self.is_running = False
        self._has_output: bool = False
        self._pending_commands: list[tuple[str, bool]] = []
        self._pending_cmd_timer: QTimer | None = None

        self.buf = _TerminalBuffer(
            80,
            16,
            on_reply=self.write_pty,
            on_title=self._handle_title,
            on_cwd=self._handle_cwd,
        )

        layout = QVBoxLayout(self)
        layout.setContentsMargins(0, 0, 0, 0)
        layout.setSpacing(0)
        screen = QHBoxLayout()
        screen.setSpacing(0)

        self.canvas = _TerminalCanvas(self, self)
        self.scrollbar = QScrollBar(Qt.Orientation.Vertical, self)
        self.scrollbar.setRange(0, 0)
        self.scrollbar.valueChanged.connect(self._on_scrollbar_changed)
        self.horizontal_scrollbar = QScrollBar(Qt.Orientation.Horizontal, self)
        self.horizontal_scrollbar.setFocusPolicy(Qt.FocusPolicy.NoFocus)
        self.horizontal_scrollbar.hide()
        self.horizontal_scrollbar.valueChanged.connect(self._on_horizontal_scrollbar_changed)
        self._syncing_sb = False

        screen.addWidget(self.canvas, 1)
        screen.addWidget(self.scrollbar)
        layout.addLayout(screen, 1)
        layout.addWidget(self.horizontal_scrollbar)

        self._paint_timer = QTimer(self)
        self._paint_timer.setSingleShot(True)
        self._paint_timer.setInterval(16)
        self._paint_timer.timeout.connect(self._flush_paint)

        self._start_shell()

    def _handle_title(self, title: str) -> None:
        if title:
            self.title = title
            self._on_meta_changed(self)

    def _handle_cwd(self, new_cwd: str) -> None:
        p = Path(new_cwd)
        if p.is_dir():
            self.cwd = p
            self.title = p.name or str(p)
            self._on_meta_changed(self)

    def _start_shell(self) -> None:
        self.close_session()
        self._has_output = False
        self._pending_commands.clear()
        if self._pending_cmd_timer is not None:
            self._pending_cmd_timer.stop()
            self._pending_cmd_timer = None
        self._decoder = codecs.getincrementaldecoder("utf-8")("replace")
        cols, rows = self.canvas.compute_grid_size()
        self.buf.resize(cols, rows)
        if self._initial_history_lines:
            self._restore_history(self._initial_history_lines)
            self._initial_history_lines = None

        if sys.platform == "win32" or pty is None:
            self._start_windows_conpty(cols, rows)
            return

        master_fd, slave_fd = pty.openpty()
        try:
            fcntl.ioctl(slave_fd, termios.TIOCSWINSZ, struct.pack("HHHH", rows, cols, 0, 0))
        except OSError:
            pass

        shell = os.environ.get("SHELL", "").strip()
        if not shell or not os.path.isfile(shell):
            shell = "/bin/zsh" if os.path.isfile("/bin/zsh") else "/bin/bash"

        env = os.environ.copy()
        for key in ("PYTHONHOME", "PYTHONPATH", "PYTHONEXECUTABLE", "__PYVENV_LAUNCHER__"):
            env.pop(key, None)
        env["TERM"] = "xterm-256color"
        env["COLORTERM"] = "truecolor"
        env["TERM_PROGRAM"] = "FileCleaner"
        env.setdefault("LANG", "en_US.UTF-8")

        start_dir = str(self.cwd) if self.cwd.is_dir() else str(Path.home())
        try:
            self._proc = subprocess.Popen(
                [shell, "-l"],
                stdin=slave_fd,
                stdout=slave_fd,
                stderr=slave_fd,
                cwd=start_dir,
                env=env,
                preexec_fn=_preexec_ctty,
                close_fds=True,
            )
        except Exception as exc:
            os.close(slave_fd)
            os.close(master_fd)
            self.buf.feed(f"\r\n[Failed to start shell: {exc}]\r\n")
            self.canvas.update()
            return

        os.close(slave_fd)
        os.set_blocking(master_fd, False)
        self._master_fd = master_fd
        self.is_running = True

        self._notifier = QSocketNotifier(master_fd, QSocketNotifier.Type.Read, self)
        self._notifier.activated.connect(self._read_pty)

    def _start_windows_conpty(self, cols: int, rows: int) -> None:
        try:
            from winpty import PtyProcess  # type: ignore
        except ImportError:
            self.buf.feed("\r\n[Embedded terminal requires pywinpty on Windows.]\r\n")
            self.canvas.update()
            return

        start_dir = str(self.cwd) if self.cwd.is_dir() else str(Path.home())
        env = os.environ.copy()
        for key in ("PYTHONHOME", "PYTHONPATH", "PYTHONEXECUTABLE", "__PYVENV_LAUNCHER__"):
            env.pop(key, None)
        env["TERM"] = "xterm-256color"
        env["COLORTERM"] = "truecolor"
        env["TERM_PROGRAM"] = "FileCleaner"

        try:
            self._win_pty = PtyProcess.spawn(
                "powershell.exe",
                cwd=start_dir,
                env=env,
                dimensions=(max(4, rows), max(20, cols)),
            )
        except Exception as exc:
            self._win_pty = None
            self.buf.feed(f"\r\n[Failed to start PowerShell ConPTY: {exc}]\r\n")
            self.canvas.update()
            return

        self.is_running = True
        self._win_poll_timer = QTimer(self)
        self._win_poll_timer.setInterval(20)
        self._win_poll_timer.timeout.connect(self._read_win_pty)
        self._win_poll_timer.start()

    def _read_win_pty(self) -> None:
        if self._win_pty is None:
            return
        chunks: list[str] = []
        eof = False
        try:
            while self._win_pty.isalive():
                try:
                    chunk = self._win_pty.read(4096)
                except EOFError:
                    eof = True
                    break
                except Exception:
                    break
                if not chunk:
                    break
                chunks.append(chunk)
                if len(chunks) >= 8:
                    break
            if not self._win_pty.isalive():
                eof = True
        except Exception:
            eof = True

        if chunks:
            text = "".join(chunks)
            if not self._has_output:
                self._has_output = True
                if self._pending_commands:
                    QTimer.singleShot(120, self._flush_pending_commands)
            self.buf.feed(text)
            if not self._paint_timer.isActive():
                self._paint_timer.start()

        if eof:
            self._handle_eof()

    def notify_command_submitted(self) -> None:
        if callable(self._on_activity):
            self._on_activity()

    def export_history_lines(self, limit: int = 300) -> list[str]:
        all_rows = chain(self.buf.scrollback, self.buf.grid)
        lines = ["".join(cell[0] for cell in row).rstrip(" ")[:2000] for row in all_rows]
        while lines and not lines[-1]:
            lines.pop()
        if len(lines) > limit:
            lines = lines[-limit:]
        return lines

    def _restore_history(self, lines: list[str]) -> None:
        cols = self.buf.cols
        cleaned = [line[:2000] for line in lines[-300:] if isinstance(line, str)]
        while cleaned and not cleaned[-1]:
            cleaned.pop()
        if not cleaned:
            return
        for text in cleaned:
            cells = [(ch, None, None, _ATTR_DIM) for ch in text]
            if len(cells) < cols:
                cells.extend([_BLANK] * (cols - len(cells)))
            self.buf.scrollback.append(_TerminalLine(cells))
        self.sync_scrollbar()

    def restart(self) -> None:
        self._initial_history_lines = None
        self.buf.reset()
        self.buf.clear_scrollback()
        self._start_shell()
        self.horizontal_scrollbar.setValue(0)
        self.sync_scrollbar()
        self.canvas.setFocus()
        self.canvas.update()

    def clear_terminal(self) -> None:
        self.buf.clear_scrollback()
        self.canvas._scroll_offset = 0
        self.canvas.clear_selection()
        self.horizontal_scrollbar.setValue(0)
        if self.is_running:
            self.write_pty(b"\x0c")
        else:
            self.buf.clear_screen()
        self.sync_scrollbar()
        self.canvas.update()

    def open_external_terminal(self) -> None:
        if callable(self._on_open_external):
            self._on_open_external(self.cwd)

    def set_wrap_lines(self, wrap: bool) -> None:
        self.canvas.wrap_lines = wrap
        self.canvas._follow_cursor = False
        self.canvas.clear_selection()
        self.horizontal_scrollbar.setValue(0)
        self.sync_scrollbar()
        self.canvas.update()

    def sync_grid_size(self) -> None:
        cols, rows = self.canvas.compute_grid_size()
        if cols == self.buf.cols and rows == self.buf.rows:
            if self.canvas.overflow_active():
                self.sync_scrollbar()
            return
        self.buf.resize(cols, rows)
        if self._win_pty is not None and self.is_running:
            try:
                self._win_pty.setwinsize(max(4, rows), max(20, cols))
            except Exception:
                pass
        elif self._master_fd is not None and self.is_running and fcntl is not None and termios is not None:
            try:
                fcntl.ioctl(self._master_fd, termios.TIOCSWINSZ, struct.pack("HHHH", rows, cols, 0, 0))
            except OSError:
                pass
        self.sync_scrollbar()
        self.canvas.update()

    def sync_scrollbar(self, *, keep_scroll_position: bool = False) -> None:
        self._syncing_sb = True
        try:
            self.canvas.refresh_display_lines()
            max_scroll = self.canvas.scrollback_rows()
            if keep_scroll_position and self.canvas._scroll_offset:
                self.canvas._scroll_offset += max(0, max_scroll - self.scrollbar.maximum())
            self.canvas.clamp_scroll()
            self.scrollbar.setRange(0, max_scroll)
            self.scrollbar.setPageStep(max(1, self.buf.rows))
            self.scrollbar.setValue(max_scroll - self.canvas._scroll_offset)

            overflow_lines = self.canvas._overflow_lines
            horizontal = self.horizontal_scrollbar
            if overflow_lines is None:
                horizontal.setVisible(False)
                horizontal.setRange(0, 0)
                horizontal.setValue(0)
                return
            cols = self.canvas.visible_columns()
            _, cursor_col = self.canvas._overflow_cursor
            content_cols = max(cursor_col + 1, max((_line_content_width(line) for line in overflow_lines), default=0))
            max_h = max(0, content_cols - cols)
            horizontal.setVisible(max_h > 0)
            horizontal.setRange(0, max_h)
            horizontal.setPageStep(cols)
            if self.canvas._follow_cursor and not self.canvas._scroll_offset:
                first_col = horizontal.value()
                if not first_col <= cursor_col < first_col + cols:
                    horizontal.setValue(max(0, cursor_col - cols + 1))
        finally:
            self._syncing_sb = False

    def _on_scrollbar_changed(self, value: int) -> None:
        if self._syncing_sb:
            return
        max_scroll = self.scrollbar.maximum()
        self.canvas._scroll_offset = max(0, max_scroll - value)
        self.canvas.update()

    def _on_horizontal_scrollbar_changed(self, _value: int) -> None:
        if not self._syncing_sb:
            self.canvas._follow_cursor = False
        self.canvas.update()

    def write_pty(self, data: bytes) -> None:
        if not self.is_running or not data:
            return
        if self._win_pty is not None:
            try:
                self._win_pty.write(data.decode("utf-8", errors="replace"))
            except Exception:
                pass
            return
        if self._master_fd is None:
            return
        view = memoryview(data)
        total = 0
        while total < len(data):
            try:
                written = os.write(self._master_fd, view[total:])
                if written <= 0:
                    break
                total += written
            except BlockingIOError:
                break
            except OSError:
                break

    def _read_pty(self) -> None:
        if self._master_fd is None:
            return
        chunks = []
        eof = False
        for _ in range(16):
            try:
                chunk = os.read(self._master_fd, 65536)
                if not chunk:
                    eof = True
                    break
                chunks.append(chunk)
            except BlockingIOError:
                break
            except OSError as exc:
                if exc.errno in (errno.EAGAIN, errno.EWOULDBLOCK):
                    break
                eof = True
                break

        if chunks:
            text = self._decoder.decode(b"".join(chunks), final=False)
            if text:
                if not self._has_output:
                    self._has_output = True
                    if self._pending_commands:
                        QTimer.singleShot(120, self._flush_pending_commands)
                self.buf.feed(text)
                if not self._paint_timer.isActive():
                    self._paint_timer.start()

        if eof:
            self._handle_eof()

    def _flush_paint(self) -> None:
        self.sync_scrollbar(keep_scroll_position=True)
        self.canvas.update()

    def _handle_eof(self) -> None:
        if self._win_poll_timer is not None:
            self._win_poll_timer.stop()
            self._win_poll_timer.deleteLater()
            self._win_poll_timer = None
        if self._win_pty is not None:
            try:
                self._win_pty.close()
            except Exception:
                pass
            self._win_pty = None
        if self._notifier is not None:
            self._notifier.setEnabled(False)
            self._notifier.deleteLater()
            self._notifier = None
        if self._master_fd is not None:
            try:
                os.close(self._master_fd)
            except OSError:
                pass
            self._master_fd = None
        if self._proc is not None:
            try:
                self._proc.poll()
            except Exception:
                pass
            self._proc = None
        self.is_running = False
        self.buf.feed("\r\n\x1b[2m[Process exited — press Enter to restart shell]\x1b[0m\r\n")
        self._flush_paint()

    def apply_theme(self, colors: dict, dark: bool) -> None:
        self.canvas.apply_theme(colors, dark)

    def focus_terminal(self) -> None:
        self.canvas.setFocus()

    def is_shell_idle(self) -> bool:
        if not self.is_running or self._master_fd is None or self._proc is None or self.buf._alt_active:
            return False
        try:
            return os.tcgetpgrp(self._master_fd) == self._proc.pid
        except OSError:
            return False

    def _send_command_now(self, command: str, *, execute: bool = True) -> None:
        if not self.is_running or self._master_fd is None:
            return
        self.canvas.scroll_to_bottom()
        if execute:
            # Write directly without bracketed paste so trailing \r executes the command in zsh/bash.
            self.write_pty((command + "\r").encode("utf-8", errors="replace"))
        else:
            self.canvas.paste_text(command)

    def _flush_pending_commands(self) -> None:
        if self._pending_cmd_timer is not None:
            self._pending_cmd_timer.stop()
            self._pending_cmd_timer = None
        pending = list(self._pending_commands)
        self._pending_commands.clear()
        for cmd, exec_flag in pending:
            self._send_command_now(cmd, execute=exec_flag)

    def run_command(self, command: str, *, execute: bool = True) -> None:
        cleaned = command.rstrip("\r\n")
        if not cleaned:
            return
        if self._has_output:
            self._send_command_now(cleaned, execute=execute)
            return
        self._pending_commands.append((cleaned, execute))
        if self._pending_cmd_timer is None:
            timer = QTimer(self)
            timer.setSingleShot(True)
            timer.setInterval(900)
            timer.timeout.connect(self._flush_pending_commands)
            self._pending_cmd_timer = timer
            timer.start()

    def close_session(self) -> None:
        self._paint_timer.stop()
        if self._pending_cmd_timer is not None:
            self._pending_cmd_timer.stop()
            self._pending_cmd_timer = None
        self._pending_commands.clear()
        if self._notifier is not None:
            self._notifier.setEnabled(False)
            self._notifier.deleteLater()
            self._notifier = None
        if self._proc is not None:
            pid = self._proc.pid
            try:
                os.killpg(pid, signal.SIGHUP)
            except OSError:
                try:
                    self._proc.terminate()
                except OSError:
                    pass
            try:
                self._proc.poll()
            except Exception:
                pass
            self._proc = None
        if self._master_fd is not None:
            try:
                os.close(self._master_fd)
            except OSError:
                pass
            self._master_fd = None
        self.is_running = False


class _FavoriteCommand(TypedDict):
    added: int
    targets: dict[str, bool]  # Absolute path to whether the target is a file.


class _TerminalFavorites(QFrame):
    _SORT_OPTIONS = (
        ("newest", "Newest"),
        ("oldest", "Oldest"),
        ("ascending", "A–Z"),
        ("descending", "Z–A"),
    )

    def __init__(self, path: Path, on_insert, get_current_folder, parent: QWidget, *, on_sort_changed=None):
        super().__init__(parent)
        self._path = path
        self._on_insert = on_insert
        self._get_current_folder = get_current_folder
        self._on_sort_changed = on_sort_changed
        self._sort_order = "newest"
        self._commands: dict[str, _FavoriteCommand] = {}
        saved = read_json(path)
        if isinstance(saved, dict):
            for command, value in saved.items():
                entry = value if isinstance(value, dict) else {"added": value}
                added = entry.get("added")
                if type(added) is not int or not 0 < added < 2**63 or not self._valid_command(command):
                    continue
                saved_targets = entry.get("targets")
                targets = {
                    target: is_file for target, is_file in saved_targets.items()
                    if type(is_file) is bool and Path(target).is_absolute() and self._valid_command(target)
                } if isinstance(saved_targets, dict) else {}
                self._commands[command] = {"added": added, "targets": targets}

        self.setObjectName("TerminalFavorites")
        self.setFixedWidth(196)
        layout = QVBoxLayout(self)
        layout.setContentsMargins(7, 5, 7, 5)
        layout.setSpacing(4)

        header = QHBoxLayout()
        header.setSpacing(4)
        title = QLabel("Favorites", self)
        title.setObjectName("TerminalFavoritesTitle")
        header.addWidget(title, 1)

        self.sort_btn = QPushButton(self)
        self.sort_btn.setObjectName("TerminalFavoritesSortBtn")
        self.sort_btn.setAccessibleName("Sort favorite commands")
        self.sort_btn.setToolTip("Sort by date added or command name")
        self.sort_btn.setCursor(Qt.CursorShape.PointingHandCursor)
        self.sort_btn.setFixedHeight(22)
        self.sort_btn.clicked.connect(self._show_sort_menu)
        self._sync_sort_button()
        header.addWidget(self.sort_btn)

        add = QPushButton("+", self)
        add.setProperty("role", "term_hdr_btn")
        add.setFixedSize(22, 22)
        add.setCursor(Qt.CursorShape.PointingHandCursor)
        add.setAccessibleName("Add favorite command")
        add.setToolTip("Add favorite command")
        add.clicked.connect(lambda: self.add_favorite())
        header.addWidget(add)
        layout.addLayout(header)

        self.search = QLineEdit(self)
        self.search.setPlaceholderText("Search commands…")
        self.search.setAccessibleName("Search favorite commands")
        self.search.setClearButtonEnabled(True)
        self.search.textChanged.connect(self._refresh)
        layout.addWidget(self.search)

        self.commands = QListWidget(self)
        self.commands.setAccessibleName("Favorite commands")
        self.commands.setSizePolicy(QSizePolicy.Policy.Expanding, QSizePolicy.Policy.Ignored)
        self.commands.setHorizontalScrollBarPolicy(Qt.ScrollBarPolicy.ScrollBarAlwaysOff)
        self.commands.setTextElideMode(Qt.TextElideMode.ElideRight)
        self.commands.setContextMenuPolicy(Qt.ContextMenuPolicy.CustomContextMenu)
        self.commands.customContextMenuRequested.connect(self._show_menu)
        self.commands.itemActivated.connect(self._activate)
        layout.addWidget(self.commands, 1)
        self._refresh()

    def sort_order(self) -> str:
        return self._sort_order

    def set_sort_order(self, order: str, *, notify: bool = False) -> None:
        valid = {key for key, _ in self._SORT_OPTIONS}
        if order not in valid:
            return
        changed = order != self._sort_order
        self._sort_order = order
        self._sync_sort_button()
        self._refresh()
        if notify and changed and callable(self._on_sort_changed):
            self._on_sort_changed()

    def _sync_sort_button(self) -> None:
        label = dict(self._SORT_OPTIONS).get(self._sort_order, "Newest")
        self.sort_btn.setText(f"{label} ▾")

    def _show_sort_menu(self) -> None:
        menu = QMenu(self.sort_btn)
        group = QActionGroup(menu)
        group.setExclusive(True)
        for key, label in self._SORT_OPTIONS:
            action = menu.addAction(label)
            action.setCheckable(True)
            action.setChecked(key == self._sort_order)
            group.addAction(action)
            action.triggered.connect(lambda _checked=False, k=key: self.set_sort_order(k, notify=True))
        self.sort_btn.setProperty("menuOpen", "true")
        self.sort_btn.style().unpolish(self.sort_btn)
        self.sort_btn.style().polish(self.sort_btn)
        try:
            menu.exec(self.sort_btn.mapToGlobal(QPoint(0, self.sort_btn.height() + 2)))
        finally:
            self.sort_btn.setProperty("menuOpen", "false")
            self.sort_btn.style().unpolish(self.sort_btn)
            self.sort_btn.style().polish(self.sort_btn)

    @staticmethod
    def _valid_command(command: str) -> bool:
        return bool(command.strip()) and all(
            char in "\t\n" or unicodedata.category(char) != "Cc" for char in command
        )

    def add_favorite(self, command: str = "") -> None:
        command, accepted = QInputDialog.getMultiLineText(self, "Add Favorite", "Command", command)
        if not accepted or not command.strip():
            return
        command = command.replace("\r\n", "\n").replace("\r", "\n")
        if not self._valid_command(command):
            QMessageBox.warning(self, "Invalid Command", "Remove control characters from the command and try again.")
            return
        if command not in self._commands:
            favorite = _FavoriteCommand(added=QDateTime.currentMSecsSinceEpoch(), targets={})
            self._save({**self._commands, command: favorite})

    def _save(self, commands: dict[str, _FavoriteCommand]) -> None:
        try:
            write_json(self._path, commands)
        except OSError as exc:
            QMessageBox.warning(self, "Couldn’t Save Favorites", str(exc))
            return
        self._commands = commands
        self._refresh()

    def _refresh(self) -> None:
        query = self.search.text().strip().casefold()
        order = self._sort_order
        commands = sorted(self._commands, key=str.casefold, reverse=order == "descending")
        if order in ("newest", "oldest"):
            commands.sort(key=lambda command: self._commands[command]["added"], reverse=order == "newest")

        self.commands.clear()
        for command in commands:
            # Match query characters in order, allowing gaps in the command.
            chars = iter(command.casefold())
            if not all(char in chars for char in query):
                continue
            first_line, newline, _ = command.partition("\n")
            item = QListWidgetItem(first_line.expandtabs(4) + (" …" if newline else ""))
            item.setData(Qt.ItemDataRole.UserRole, command)
            favorite = self._commands[command]
            date = QDateTime.fromMSecsSinceEpoch(favorite["added"]).toString("yyyy-MM-dd hh:mm")
            count = len(favorite["targets"])
            targets = f"<br>Saved targets: {count}" if count else ""
            item.setToolTip(f"<pre>{escape(command)}</pre>Added {date}{targets}<br>Double-click to run · Right-click for options")
            self.commands.addItem(item)

        if not self.commands.count():
            empty = QListWidgetItem("No matching commands" if query else "No favorites yet")
            empty.setFlags(Qt.ItemFlag.NoItemFlags)
            self.commands.addItem(empty)

    def _activate(self, item: QListWidgetItem) -> None:
        command = item.data(Qt.ItemDataRole.UserRole)
        if command is None:
            return
        if not self._commands[command]["targets"]:
            self._on_insert(command, execute=True)
            return
        menu = QMenu(self.commands)
        menu.addAction("Run in Current Folder", lambda: self._on_insert(command, execute=True))
        menu.addSeparator()
        self._add_target_actions(menu, command, execute=True)
        pos = self.commands.visualItemRect(item).bottomLeft()
        menu.exec(self.commands.viewport().mapToGlobal(pos))

    @staticmethod
    def _target_label(path: str, is_file: bool) -> str:
        label = path.replace("&", "&&").replace("\n", "⏎").replace("\t", "⇥")
        return f"File · {label}" if is_file else f"Folder · {label}"

    def _add_target_actions(self, menu: QMenu, command: str, *, execute: bool = True) -> None:
        for path, is_file in self._commands[command]["targets"].items():
            menu.addAction(
                self._target_label(path, is_file),
                lambda _checked=False, p=path, f=is_file, ex=execute: self._on_insert(command, p, f, execute=ex),
            )

    def _choose_target(self, command: str, *, is_file: bool) -> None:
        start = str(self._get_current_folder())
        if is_file:
            path, _ = QFileDialog.getOpenFileName(self, "Add File Target", start)
        else:
            path = QFileDialog.getExistingDirectory(self, "Add Folder Target", start)
        if not path:
            return
        if not self._valid_command(path):
            QMessageBox.warning(self, "Invalid Target", "Choose a path without control characters.")
            return
        targets = self._commands[command]["targets"]
        if path not in targets or targets[path] != is_file:
            self._save_targets(command, {**targets, path: is_file})

    def _save_targets(self, command: str, targets: dict[str, bool]) -> None:
        favorite = _FavoriteCommand(added=self._commands[command]["added"], targets=targets)
        self._save({**self._commands, command: favorite})

    def _remove_target(self, command: str, path: str) -> None:
        targets = self._commands[command]["targets"].copy()
        targets.pop(path)
        self._save_targets(command, targets)

    def _show_menu(self, pos: QPoint) -> None:
        item = self.commands.itemAt(pos)
        command = item.data(Qt.ItemDataRole.UserRole) if item is not None else None
        if command is None:
            return
        menu = QMenu(self.commands)
        menu.addAction("Run in Current Folder", lambda: self._on_insert(command, execute=True))
        menu.addAction("Insert in Current Folder", lambda: self._on_insert(command, execute=False))
        menu.addAction("Copy Command", lambda: QApplication.clipboard().setText(command))
        menu.addSeparator()
        targets = self._commands[command]["targets"]
        if targets:
            self._add_target_actions(menu.addMenu("Run at Saved Target"), command, execute=True)
            self._add_target_actions(menu.addMenu("Insert at Saved Target"), command, execute=False)
        menu.addAction("Add Folder Target…", lambda: self._choose_target(command, is_file=False))
        menu.addAction("Add File Target…", lambda: self._choose_target(command, is_file=True))
        if targets:
            remove_target = menu.addMenu("Remove Target")
            for path, is_file in targets.items():
                remove_target.addAction(
                    self._target_label(path, is_file),
                    lambda _checked=False, p=path: self._remove_target(command, p),
                )
        menu.addSeparator()
        remove = menu.addAction("Remove Favorite")
        if menu.exec(self.commands.viewport().mapToGlobal(pos)) == remove:
            commands = self._commands.copy()
            commands.pop(command, None)
            self._save(commands)


class TerminalDrawerPanel(QFrame):
    """Multi-tab embedded terminal drawer rising from File Cleaner's footer."""

    def __init__(self, parent: QWidget, app, *, on_hide_requested, on_sessions_changed=None):
        super().__init__(parent)
        self.app = app
        self._on_hide_requested = on_hide_requested
        self._on_sessions_changed = on_sessions_changed
        self.setObjectName("TerminalDrawer")
        self.setMinimumHeight(110)

        self._sessions: list[_TerminalSession] = []
        self._bar_sessions: list[_TerminalSession] = []
        self._pip_windows: dict[_TerminalSession, FloatingPiPWindow] = {}
        self._last_pip_window_state: dict | None = None
        self._header_drag_start: QPoint | None = None
        self._header_tear_off: TearOffDragSession | None = None
        self._always_show_tab_bar: bool = False
        self._restoring: bool = False

        root = QVBoxLayout(self)
        root.setContentsMargins(1, 1, 1, 1)
        root.setSpacing(0)

        # Header bar
        self.header = QFrame(self)
        self.header.setObjectName("TerminalHeader")
        self.header.setFixedHeight(32)
        h_layout = QHBoxLayout(self.header)
        h_layout.setContentsMargins(8, 3, 6, 3)
        h_layout.setSpacing(4)

        self.icon_label = QLabel(self.header)
        self.icon_label.setFixedSize(16, 16)
        self.icon_label.setStyleSheet("background: transparent;")
        h_layout.addWidget(self.icon_label)

        self.cwd_label = QLabel("", self.header)
        self.cwd_label.setObjectName("TerminalCwdLabel")
        self.cwd_label.setSizePolicy(QSizePolicy.Policy.Ignored, QSizePolicy.Policy.Preferred)
        h_layout.addWidget(self.cwd_label, 1)

        self.new_btn = self._make_hdr_btn("+", "New Terminal Tab (⌘T)", self._new_tab_here)
        self.favorites_btn = self._make_hdr_btn("★", "Toggle Favorite Commands", self._toggle_favorites)
        self.favorites_btn.setAccessibleName("Toggle favorite commands")
        self.favorites_btn.setCheckable(True)
        self.favorites_btn.setChecked(False)
        self.wrap_btn = self._make_hdr_btn("↩", "Wrap Long Lines", self._toggle_wrap)
        self.wrap_btn.setAccessibleName("Wrap long lines")
        self.wrap_btn.setCheckable(True)
        self.wrap_btn.setChecked(False)
        self.wrap_btn.setEnabled(False)
        self.clear_btn = self._make_hdr_btn("⌫", "Clear Terminal (⌘K)", self._clear_active)
        self.pip_btn = self._make_hdr_btn("", "Pop out active terminal into Picture in Picture", self._pop_out_active_tab)
        self.ext_btn = self._make_hdr_btn("↗", "Open in macOS Terminal", self._open_active_external)
        self.hide_btn = self._make_hdr_btn("▾", "Hide Terminal Drawer (keeps shells running)", self._on_hide_requested)
        self.close_btn = self._make_hdr_btn("×", "Close Active Terminal Session (⌘W)", self._close_active_tab, danger=True)

        for btn in (
            self.new_btn, self.favorites_btn, self.wrap_btn, self.clear_btn,
            self.pip_btn, self.ext_btn, self.hide_btn, self.close_btn,
        ):
            h_layout.addWidget(btn)

        self.header.setCursor(Qt.CursorShape.OpenHandCursor)
        self.header.setToolTip("Drag header out to pop active terminal into Picture in Picture")
        self.cwd_label.setAttribute(Qt.WidgetAttribute.WA_TransparentForMouseEvents, True)
        self.icon_label.setAttribute(Qt.WidgetAttribute.WA_TransparentForMouseEvents, True)
        self.header.installEventFilter(self)

        root.addWidget(self.header)

        # Finder-style Terminal Tab Strip (auto-hidden when <= 1 tab unless toggled via ⇧⌘T)
        self.term_tab_strip = FileTabStrip(self, rounded_top=False)
        self.term_tab_strip.tabClicked.connect(self.activate_tab)
        self.term_tab_strip.tabCloseRequested.connect(self.close_tab_at)
        self.term_tab_strip.tabMoved.connect(self.move_tab)
        self.term_tab_strip.tabContextMenuRequested.connect(self._show_tab_context_menu)
        self.term_tab_strip.newTabRequested.connect(self._new_tab_here)
        self.term_tab_strip.foldersDropped.connect(self._open_dropped_folders)
        self.term_tab_strip.filesDroppedOnTab.connect(self._handle_files_dropped_on_tab)
        self.term_tab_strip.configure_tear_off(
            can_tear_off=lambda idx: 0 <= idx < len(self._bar_sessions),
            on_tear_off=lambda idx, gpos: self.enter_session_pip(
                self._bar_sessions[idx],
                anchor_global_pos=gpos,
                drag_detach=True,
            ),
        )
        self.term_tab_strip.hide()
        root.addWidget(self.term_tab_strip)

        self.stack = QStackedWidget(self)
        self.stack.setObjectName("TerminalStack")
        self.favorites = _TerminalFavorites(
            app.settings_path.with_name("terminal_favorites.json"),
            self._insert_favorite,
            self._current_folder,
            self,
            on_sort_changed=self._schedule_workspace_save,
        )
        self.favorites.hide()
        body = QHBoxLayout()
        body.setSpacing(0)
        body.addWidget(self.favorites)
        body.addWidget(self.stack, 1)
        root.addLayout(body, 1)

        self.apply_theme()

    def _schedule_workspace_save(self) -> None:
        if not self._restoring and hasattr(self.app, "schedule_pip_workspace_save"):
            self.app.schedule_pip_workspace_save()

    def _make_hdr_btn(self, text: str, tooltip: str, slot, *, danger: bool = False) -> QPushButton:
        btn = QPushButton(text, self.header)
        btn.setProperty("role", "term_hdr_btn")
        if danger:
            btn.setProperty("danger", "true")
        btn.setToolTip(tooltip)
        btn.setCursor(Qt.CursorShape.PointingHandCursor)
        btn.setFixedSize(24, 22)
        btn.clicked.connect(slot)
        return btn

    def session_count(self) -> int:
        return len(self._sessions)

    def docked_session_count(self) -> int:
        return len(self._bar_sessions)

    def active_session(self) -> _TerminalSession | None:
        w = self.stack.currentWidget()
        return w if isinstance(w, _TerminalSession) and w in self._bar_sessions else None

    def open_in_folder(self, folder: Path, *, force_new: bool = False) -> _TerminalSession:
        target = Path(os.path.abspath(folder)) if folder else Path.home()
        if not target.is_dir():
            target = target.parent if target.parent.is_dir() else Path.home()

        if not force_new:
            for s in self._bar_sessions:
                if s.is_running and s.cwd == target:
                    self._select_session(s)
                    s.focus_terminal()
                    return s

        session = _TerminalSession(
            target,
            on_meta_changed=self._on_session_meta,
            on_open_external=self._open_external_terminal,
            on_save_favorite=self.favorites.add_favorite,
            on_activity=self._schedule_workspace_save,
            parent=self.stack,
        )
        session.apply_theme(self.app.colors, bool(getattr(self.app, "dark_mode", True)))
        self._sessions.append(session)
        self._bar_sessions.append(session)
        self.stack.addWidget(session)
        self._rebuild_tabs()
        self._select_session(session)
        if callable(self._on_sessions_changed):
            self._on_sessions_changed()
        self._schedule_workspace_save()
        QTimer.singleShot(0, session.focus_terminal)
        return session

    def run_command(
        self,
        command: str,
        *,
        folder: Path | None = None,
        execute: bool = True,
        new_tab: bool = False,
    ) -> _TerminalSession:
        session: _TerminalSession | None = None
        if not new_tab:
            active = self.active_session()
            if active is not None and active.is_shell_idle():
                session = active
            else:
                for s in self._bar_sessions:
                    if s.is_shell_idle():
                        self._select_session(s)
                        session = s
                        break
        if session is None:
            session = self.open_in_folder(folder or self._current_folder(), force_new=True)
        session.run_command(command, execute=execute)
        session.focus_terminal()
        return session

    def _new_tab_here(self) -> None:
        self.open_in_folder(self._current_folder(), force_new=True)

    def _current_folder(self) -> Path:
        active = self.active_session()
        return active.cwd if active is not None else (self.app.path or Path.home())

    def _toggle_favorites(self, visible: bool) -> None:
        self.favorites.setVisible(visible)
        self._schedule_workspace_save()
        self.focus_active()

    def _toggle_wrap(self, wrap: bool) -> None:
        session = self.active_session()
        if session is not None:
            session.set_wrap_lines(wrap)
            self._schedule_workspace_save()
            session.focus_terminal()

    def _insert_favorite(
        self,
        command: str,
        target: str | None = None,
        is_file: bool = False,
        *,
        execute: bool = True,
    ) -> None:
        session = self.active_session()
        if session is None or not session.is_running or session.buf._alt_active:
            QMessageBox.information(self, "Run Favorite" if execute else "Insert Favorite", "Switch to an active shell to use this command.")
            return
        if target is not None:
            path = Path(target)
            try:
                available = path.is_file() if is_file else path.is_dir()
            except OSError:
                available = False
            if not available:
                QMessageBox.information(self, "Target Unavailable", "Choose an available saved folder or file.")
                return
            folder = path.parent if is_file else path
            if is_file:
                command = f"{command.rstrip()} {quote(target)}"
            # The directory change must guard the entire command, including compound commands.
            command = f"cd {quote(str(folder))} && eval {quote(command)}"
        has_special = "\n" in command or "\t" in command
        if not session.buf.bracketed_paste and has_special:
            QMessageBox.information(
                self, "Favorite Command", "Use Copy Command in the favorites menu for this command in the current shell."
            )
            return
        if execute:
            if has_special:
                session.canvas.paste_text(command)
                QTimer.singleShot(25, lambda s=session: s.write_pty(b"\r") if s.is_running else None)
            else:
                session.run_command(command, execute=True)
            session.notify_command_submitted()
        else:
            session.canvas.paste_text(command)
        session.focus_terminal()

    def _clear_active(self) -> None:
        s = self.active_session()
        if s is not None:
            s.clear_terminal()
            s.focus_terminal()

    def _open_external_terminal(self, path: Path) -> None:
        if path and path.is_dir():
            from platform_utils import open_in_terminal
            open_in_terminal(path)

    def _open_active_external(self) -> None:
        s = self.active_session()
        target = s.cwd if s is not None else (self.app.path or Path.home())
        self._open_external_terminal(target)

    def _select_session(self, session: _TerminalSession) -> None:
        if session not in self._bar_sessions:
            return
        changed = self.stack.currentWidget() is not session
        self.stack.setCurrentWidget(session)
        self._refresh_header_labels()
        if changed:
            self._schedule_workspace_save()
        QTimer.singleShot(0, session.sync_grid_size)

    def _close_session(self, session: _TerminalSession) -> None:
        if session not in self._sessions:
            return
        pip_win = self._pip_windows.pop(session, None)
        if pip_win is not None:
            self._last_pip_window_state = pip_win.window_state()
            pip_win.cleanup_pip()
            pip_win.deleteLater()
        idx = self._bar_sessions.index(session) if session in self._bar_sessions else -1
        if idx >= 0:
            self._bar_sessions.remove(session)
            self.stack.removeWidget(session)
        self._sessions.remove(session)
        session.close_session()
        session.deleteLater()
        self._rebuild_tabs()
        if idx >= 0:
            if self._bar_sessions:
                next_idx = min(idx, len(self._bar_sessions) - 1)
                self._select_session(self._bar_sessions[next_idx])
                self._bar_sessions[next_idx].focus_terminal()
            else:
                self._refresh_header_labels()
                if callable(self._on_hide_requested):
                    self._on_hide_requested()
        if callable(self._on_sessions_changed):
            self._on_sessions_changed()
        self._schedule_workspace_save()

    def _pop_out_active_tab(self) -> None:
        sess = self.active_session()
        if sess is not None:
            self.enter_session_pip(sess)

    def _on_pip_window_state_changed(self, pip_win: FloatingPiPWindow) -> None:
        self._last_pip_window_state = pip_win.window_state()

    def _refresh_live_cwds(self) -> None:
        pid_map: dict[int, _TerminalSession] = {}
        for sess in self._sessions:
            if sess.is_running and sess._proc is not None and sess._proc.pid:
                pid_map[sess._proc.pid] = sess
        if not pid_map:
            return
        live_cwds = _query_pids_cwd(list(pid_map))
        changed = False
        for pid, new_cwd in live_cwds.items():
            sess = pid_map.get(pid)
            if sess is not None and new_cwd != sess.cwd:
                sess.cwd = new_cwd
                sess.title = new_cwd.name or str(new_cwd)
                changed = True
                pip_win = self._pip_windows.get(sess)
                if pip_win is not None:
                    title = self._short_tab_name(sess)
                    pip_win.set_title(
                        title,
                        tooltip=f"{sess.cwd}\nDrag to move · Double-click to return to Terminal",
                    )
        if changed and not getattr(self.app, "closing", False) and not getattr(self.app, "_app_quitting", False):
            self._refresh_header_labels()

    def _serialize_session(self, sess: _TerminalSession) -> dict:
        return {
            "cwd": str(sess.cwd),
            "wrap": bool(sess.canvas.wrap_lines),
            "font_size": round(float(sess.canvas._font_size), 2),
            "history": sess.export_history_lines(),
        }

    def workspace_state(self) -> dict:
        self._refresh_live_cwds()
        active = self.active_session()
        active_idx = self._bar_sessions.index(active) if active in self._bar_sessions else 0
        docked_tabs = [self._serialize_session(sess) for sess in self._bar_sessions]
        pip_sessions = []
        for sess, pip_win in self._pip_windows.items():
            entry = self._serialize_session(sess)
            entry["bar_index"] = getattr(sess, "_pip_bar_index", None)
            entry["window"] = pip_win.window_state()
            pip_sessions.append(entry)
        saved_height = (
            self.height()
            if self.isVisible() and self.height() >= 110
            else int(getattr(self.app, "_terminal_saved_height", 240) or 240)
        )
        is_open = bool(getattr(self.app, "_terminal_target_open", self.isVisible()) and self._bar_sessions)
        return {
            "open": is_open,
            "height": saved_height,
            "always_show_tab_bar": bool(self._always_show_tab_bar),
            "favorites_open": bool(self.favorites_btn.isChecked()),
            "favorites_sort": self.favorites.sort_order(),
            "active_tab": active_idx,
            "tabs": docked_tabs,
            "last_pip_window": self._last_pip_window_state,
            "pip_sessions": pip_sessions,
        }

    def _create_restored_session(self, entry: dict) -> _TerminalSession:
        raw_cwd = entry.get("cwd")
        target = Path(raw_cwd) if isinstance(raw_cwd, str) and Path(raw_cwd).is_dir() else Path.home()
        raw_history = entry.get("history")
        restored_lines = [line for line in raw_history if isinstance(line, str)] if isinstance(raw_history, list) else None
        session = _TerminalSession(
            target,
            on_meta_changed=self._on_session_meta,
            on_open_external=self._open_external_terminal,
            on_save_favorite=self.favorites.add_favorite,
            on_activity=self._schedule_workspace_save,
            restored_lines=restored_lines,
            parent=self.stack,
        )
        session.apply_theme(self.app.colors, bool(getattr(self.app, "dark_mode", True)))
        if isinstance(entry.get("wrap"), bool):
            session.set_wrap_lines(entry["wrap"])
        font_size = entry.get("font_size")
        if isinstance(font_size, (int, float)):
            session.canvas.set_font_size(float(font_size))
        return session

    def restore_workspace(self, state: dict | None) -> None:
        if not isinstance(state, dict):
            return
        self._restoring = True
        try:
            last_pip = state.get("last_pip_window")
            if isinstance(last_pip, dict):
                self._last_pip_window_state = last_pip

            saved_height = state.get("height")
            if type(saved_height) is int and saved_height >= 110:
                self.app._terminal_saved_height = saved_height

            if isinstance(state.get("always_show_tab_bar"), bool):
                self._always_show_tab_bar = state["always_show_tab_bar"]

            if isinstance(state.get("favorites_open"), bool):
                fav_open = state["favorites_open"]
                self.favorites_btn.blockSignals(True)
                self.favorites_btn.setChecked(fav_open)
                self.favorites_btn.blockSignals(False)
                self.favorites.setVisible(fav_open)

            fav_sort = state.get("favorites_sort")
            if isinstance(fav_sort, str):
                self.favorites.set_sort_order(fav_sort, notify=False)

            restored_any = False
            docked_entries = state.get("tabs")
            if isinstance(docked_entries, list) and not self._bar_sessions:
                for entry in docked_entries:
                    if not isinstance(entry, dict):
                        continue
                    session = self._create_restored_session(entry)
                    self._sessions.append(session)
                    self._bar_sessions.append(session)
                    self.stack.addWidget(session)
                    restored_any = True
                if self._bar_sessions:
                    raw_active = state.get("active_tab")
                    active_idx = raw_active if type(raw_active) is int else 0
                    active_idx = max(0, min(active_idx, len(self._bar_sessions) - 1))
                    self._select_session(self._bar_sessions[active_idx])

            entries = state.get("pip_sessions")
            if isinstance(entries, list):
                for entry in entries:
                    if not isinstance(entry, dict):
                        continue
                    session = self._create_restored_session(entry)
                    self._sessions.append(session)
                    bar_idx = entry.get("bar_index")
                    if type(bar_idx) is int:
                        session._pip_bar_index = bar_idx
                    win_state = entry.get("window") if isinstance(entry.get("window"), dict) else None
                    self.enter_session_pip(session, saved_window_state=win_state, _from_restore=True)
                    restored_any = True

            if state.get("open") is True and self._bar_sessions and hasattr(self.app, "restore_terminal_drawer"):
                self.app.restore_terminal_drawer(saved_height if type(saved_height) is int else None)
            if restored_any and callable(self._on_sessions_changed):
                self._on_sessions_changed()
        finally:
            self._restoring = False

    def enter_session_pip(
        self,
        session: _TerminalSession,
        *,
        anchor_global_pos: QPoint | None = None,
        drag_detach: bool = False,
        saved_window_state: dict | None = None,
        _from_restore: bool = False,
    ) -> FloatingPiPWindow | None:
        if session is None or session not in self._sessions:
            return None
        existing = self._pip_windows.get(session)
        if existing is not None:
            if anchor_global_pos is not None:
                existing.move_for_drag(anchor_global_pos)
            else:
                existing.center_on_screen(0)
            existing.show()
            existing.raise_()
            return existing

        bar_idx = self._bar_sessions.index(session) if session in self._bar_sessions else -1
        if bar_idx >= 0:
            session._pip_bar_index = bar_idx
            self._bar_sessions.pop(bar_idx)
            self.stack.removeWidget(session)

        dark = bool(getattr(self.app, "dark_mode", True))
        slot_idx = len(self._pip_windows)
        title = self._short_tab_name(session)
        pip_win = FloatingPiPWindow(
            self,
            self.app,
            title=title,
            icon_name="terminal",
            on_dock_back=lambda s=session: self.exit_session_pip(s, focus_session=True),
            on_close_pip=lambda s=session: self._close_session(s),
            slot_index=slot_idx,
            anchor_global_pos=anchor_global_pos,
            default_size=(560, 340),
            min_size=(280, 160),
            dock_tooltip="Return to Terminal Drawer",
            close_tooltip="Close Terminal Session",
            mini_tooltip="Collapse terminal to compact bar",
            expand_tooltip="Expand terminal window",
            body_bg="#14171D" if dark else "#F7F8FA",
            on_state_changed=self._on_pip_window_state_changed,
        )
        self._pip_windows[session] = pip_win
        pip_win.attach_content(session)
        pip_win.set_title(
            title,
            tooltip=f"{session.cwd}\nDrag to move · Double-click to return to Terminal",
        )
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
        QTimer.singleShot(0, lambda s=session: (s.sync_grid_size(), s.focus_terminal() if not _from_restore else None))

        if not _from_restore:
            if self._bar_sessions:
                next_idx = min(max(0, bar_idx), len(self._bar_sessions) - 1)
                self._select_session(self._bar_sessions[next_idx])
            else:
                self._refresh_header_labels()
                if callable(self._on_hide_requested):
                    self._on_hide_requested()
            if hasattr(self.app, "schedule_pip_workspace_save"):
                self.app.schedule_pip_workspace_save()
        return pip_win

    def exit_session_pip(self, session: _TerminalSession, *, focus_session: bool = True) -> None:
        pip_win = self._pip_windows.pop(session, None)
        if pip_win is not None:
            self._last_pip_window_state = pip_win.window_state()
            pip_win.cleanup_pip()
            pip_win.deleteLater()
            if hasattr(self.app, "schedule_pip_workspace_save"):
                self.app.schedule_pip_workspace_save()
        if session not in self._sessions:
            return
        if session not in self._bar_sessions:
            saved_idx = getattr(session, "_pip_bar_index", None)
            insert_at = (
                max(0, min(int(saved_idx), len(self._bar_sessions)))
                if saved_idx is not None
                else len(self._bar_sessions)
            )
            session._pip_bar_index = None
            self._bar_sessions.insert(insert_at, session)
        session.setParent(self.stack)
        if self.stack.indexOf(session) < 0:
            self.stack.addWidget(session)
        self._select_session(session)
        if focus_session:
            if not self.isVisible() and hasattr(self.app, "_animate_terminal_drawer"):
                self.app._animate_terminal_drawer(opening=True)
            self.app.raise_()
            self.app.activateWindow()
            QTimer.singleShot(0, lambda s=session: (s.sync_grid_size(), s.focus_terminal()))

    def eventFilter(self, obj, event) -> bool:
        if obj is getattr(self, "header", None):
            etype = event.type()
            if self._header_tear_off is not None and self._header_tear_off.active:
                if etype == QEvent.Type.MouseMove:
                    if not (event.buttons() & Qt.MouseButton.LeftButton):
                        self._header_tear_off.finish(self.header)
                    else:
                        self._header_tear_off.move(self.header, event.globalPosition().toPoint())
                    return True
                if etype == QEvent.Type.MouseButtonRelease:
                    self._header_tear_off.finish(self.header)
                    return True
            if etype == QEvent.Type.MouseButtonPress and event.button() == Qt.MouseButton.LeftButton:
                self._header_drag_start = event.globalPosition().toPoint()
                return False
            if (
                etype == QEvent.Type.MouseMove
                and self._header_drag_start is not None
                and (event.buttons() & Qt.MouseButton.LeftButton)
            ):
                global_pos = event.globalPosition().toPoint()
                local_pos = event.position().toPoint()
                if (global_pos - self._header_drag_start).manhattanLength() >= QApplication.startDragDistance():
                    if is_outside_tear_off_bounds(self.header, local_pos, global_pos, strip_widget=self):
                        self._header_drag_start = None
                        sess = self.active_session()
                        if sess is not None:
                            pip_win = self.enter_session_pip(sess, anchor_global_pos=global_pos, drag_detach=True)
                            if pip_win is not None:
                                if self._header_tear_off is None:
                                    self._header_tear_off = TearOffDragSession()
                                self._header_tear_off.begin(self.header, pip_win, global_pos)
                                return True
            if etype == QEvent.Type.MouseButtonRelease:
                self._header_drag_start = None
        return super().eventFilter(obj, event)

    def _close_active_tab(self) -> None:
        s = self.active_session()
        if s is not None:
            self._close_session(s)
        elif callable(self._on_hide_requested):
            self._on_hide_requested()

    def contains_focus(self, widget: QWidget | None) -> bool:
        if widget is None:
            return False
        if self.isVisible() and (widget is self or self.isAncestorOf(widget)):
            return True
        for pip_win in self._pip_windows.values():
            if widget is pip_win or pip_win.isAncestorOf(widget):
                return True
        return False

    def new_tab(self) -> None:
        self._new_tab_here()

    def close_active_tab(self) -> None:
        self._close_active_tab()

    def activate_tab(self, index: int) -> None:
        if 0 <= index < len(self._bar_sessions):
            sess = self._bar_sessions[index]
            self._select_session(sess)
            sess.focus_terminal()

    def close_tab_at(self, index: int) -> None:
        if 0 <= index < len(self._bar_sessions):
            self._close_session(self._bar_sessions[index])

    def move_tab(self, from_index: int, to_index: int) -> None:
        if not (0 <= from_index < len(self._bar_sessions)) or not (0 <= to_index < len(self._bar_sessions)):
            return
        if from_index == to_index:
            return
        sess = self._bar_sessions.pop(from_index)
        self._bar_sessions.insert(to_index, sess)
        self._refresh_header_labels()
        self._schedule_workspace_save()

    def switch_tab(self, delta: int) -> None:
        count = len(self._bar_sessions)
        if count <= 1:
            return
        active = self.active_session()
        cur = self._bar_sessions.index(active) if active in self._bar_sessions else 0
        self.activate_tab((cur + delta) % count)

    def select_tab_number(self, number: int) -> None:
        count = len(self._bar_sessions)
        if count <= 1:
            return
        idx = (count - 1) if number == 9 else (number - 1)
        if 0 <= idx < count:
            self.activate_tab(idx)

    def toggle_tab_bar(self) -> None:
        if len(self._bar_sessions) > 1:
            return
        self._always_show_tab_bar = not self._always_show_tab_bar
        self._refresh_header_labels()
        self._schedule_workspace_save()

    def close_other_tabs(self, keep_index: int) -> None:
        if not (0 <= keep_index < len(self._bar_sessions)) or len(self._bar_sessions) <= 1:
            return
        kept = self._bar_sessions[keep_index]
        for s in list(self._bar_sessions):
            if s is not kept:
                self._bar_sessions.remove(s)
                if s in self._sessions:
                    self._sessions.remove(s)
                self.stack.removeWidget(s)
                s.close_session()
                s.deleteLater()
        self._select_session(kept)
        kept.focus_terminal()
        if callable(self._on_sessions_changed):
            self._on_sessions_changed()
        self._schedule_workspace_save()

    def close_tabs_to_right(self, index: int) -> None:
        if not (0 <= index < len(self._bar_sessions) - 1):
            return
        active = self.active_session()
        closing_active = active in self._bar_sessions[index + 1:]
        for s in list(self._bar_sessions[index + 1:]):
            self._bar_sessions.remove(s)
            if s in self._sessions:
                self._sessions.remove(s)
            self.stack.removeWidget(s)
            s.close_session()
            s.deleteLater()
        if closing_active and self._bar_sessions:
            self._select_session(self._bar_sessions[-1])
            self._bar_sessions[-1].focus_terminal()
        else:
            self._refresh_header_labels()
        if callable(self._on_sessions_changed):
            self._on_sessions_changed()
        self._schedule_workspace_save()

    def _open_dropped_folders(self, folders: list[Path]) -> None:
        for folder in folders:
            self.open_in_folder(folder, force_new=True)

    def _handle_files_dropped_on_tab(self, index: int, paths: list[Path], _modifiers) -> None:
        if not (0 <= index < len(self._bar_sessions)) or not paths:
            return
        sess = self._bar_sessions[index]
        self._select_session(sess)
        quoted = " ".join(quote(str(p)) for p in paths)
        sess.canvas.paste_text(quoted)
        sess.focus_terminal()

    def _show_tab_context_menu(self, index: int, global_pos: QPoint) -> None:
        menu = QMenu(self)
        menu.addAction("New Tab", self._new_tab_here)
        if 0 <= index < len(self._bar_sessions):
            sess = self._bar_sessions[index]
            menu.addAction("Duplicate Tab", lambda s=sess: self.open_in_folder(s.cwd, force_new=True))
            menu.addAction("Float in Picture in Picture", lambda s=sess: self.enter_session_pip(s))
            menu.addAction("Restart Shell", lambda s=sess: (self._select_session(s), s.restart(), s.focus_terminal()))
            menu.addAction("Clear Terminal", lambda s=sess: (self._select_session(s), s.clear_terminal(), s.focus_terminal()))
            menu.addSeparator()
            menu.addAction("Reveal in File Browser", lambda p=sess.cwd: self.app.navigate(p))
            menu.addAction("Open in macOS Terminal", lambda p=sess.cwd: self._open_external_terminal(p))
            menu.addSeparator()
            menu.addAction("Close Tab", lambda s=sess: self._close_session(s))
            act_other = menu.addAction("Close Other Tabs", lambda i=index: self.close_other_tabs(i))
            act_other.setEnabled(len(self._bar_sessions) > 1)
            act_right = menu.addAction("Close Tabs to the Right", lambda i=index: self.close_tabs_to_right(i))
            act_right.setEnabled(index < len(self._bar_sessions) - 1)
        menu.exec(global_pos)

    def _on_session_meta(self, session: _TerminalSession) -> None:
        pip_win = self._pip_windows.get(session)
        if pip_win is not None:
            title = self._short_tab_name(session)
            pip_win.set_title(
                title,
                tooltip=f"{session.cwd}\nDrag to move · Double-click to return to Terminal",
            )
        self._refresh_header_labels()
        self._schedule_workspace_save()

    def _rebuild_tabs(self) -> None:
        self._refresh_header_labels()

    def _short_tab_name(self, s: _TerminalSession) -> str:
        return s.cwd.name or str(s.cwd)

    def _pretty_cwd(self, path: Path) -> str:
        home = str(Path.home())
        full = str(path)
        if full == home:
            return "~"
        if full.startswith(home + "/"):
            return "~" + full[len(home):]
        return full

    def _refresh_header_labels(self) -> None:
        active = self.active_session()
        self.wrap_btn.setEnabled(active is not None)
        self.wrap_btn.setChecked(bool(active is not None and active.canvas.wrap_lines))
        if hasattr(self, "pip_btn"):
            self.pip_btn.setEnabled(active is not None)
        if hasattr(self, "term_tab_strip"):
            term_icon = make_ui_icon("terminal", self.app.colors["text"], size=14)
            visuals = []
            active_idx = -1
            for i, s in enumerate(self._bar_sessions):
                if s is active:
                    active_idx = i
                title = self._short_tab_name(s)
                busy = s.is_running and not s.is_shell_idle()
                tip = f"{s.title}\n{s.cwd}" if s.title and s.title != title else str(s.cwd)
                if not s.is_running:
                    tip += "\n(exited)"
                visuals.append(FileTabVisual(
                    title=title,
                    tooltip=tip,
                    icon=term_icon,
                    has_filter=busy,
                ))
            self.term_tab_strip.set_tabs(visuals, active_idx)
            should_show = len(self._bar_sessions) > 1 or (bool(self._bar_sessions) and self._always_show_tab_bar)
            if self.term_tab_strip.isVisible() != should_show:
                self.term_tab_strip.setVisible(should_show)
        if active is not None:
            pretty = self._pretty_cwd(active.cwd)
            self.cwd_label.setText(f"  {pretty}")
            self.cwd_label.setToolTip(str(active.cwd))
        else:
            self.cwd_label.setText("")
            self.cwd_label.setToolTip("")

    def focus_active(self) -> None:
        s = self.active_session()
        if s is not None:
            s.focus_terminal()

    def apply_theme(self) -> None:
        c = self.app.colors
        dark = bool(getattr(self.app, "dark_mode", True))
        self.icon_label.setPixmap(make_ui_icon("terminal", c["text"], size=14).pixmap(14, 14))
        self.setStyleSheet(f"""
            #TerminalDrawer {{
                background: {c["surface"]};
                border: 1px solid {c["line"]};
                border-radius: 10px;
            }}
            #TerminalHeader {{
                background: {c["heading"]};
                border-bottom: 1px solid {c["line"]};
                border-top-left-radius: 9px;
                border-top-right-radius: 9px;
            }}
            #TerminalCwdLabel {{
                color: {c["muted"]};
                font-size: 11px;
                background: transparent;
            }}
            #TerminalStack {{
                background: {"#14171D" if dark else "#F7F8FA"};
                border-bottom-left-radius: 9px;
                border-bottom-right-radius: 9px;
            }}
            #TerminalFavorites {{
                background: {c["surface"]};
                border-right: 1px solid {c["line"]};
                border-bottom-left-radius: 9px;
            }}
            #TerminalFavoritesTitle {{
                background: transparent;
                color: {c["text"]};
                font-size: 11px;
                font-weight: 700;
            }}
            #TerminalFavorites QLineEdit {{
                background: {c["alternate"]};
                color: {c["text"]};
                border: 1px solid {c["line"]};
                border-radius: 6px;
                font-size: 11px;
                padding: 3px 6px;
                selection-background-color: {c["accent"]};
                selection-color: {c["selected_text"]};
            }}
            #TerminalFavorites QLineEdit:focus {{
                border-color: {c["icon"]};
            }}
            #TerminalFavoritesSortBtn {{
                background: {c["button_bg"]};
                color: {c["text"]};
                border: 1px solid {c["button_border"]};
                border-radius: 6px;
                font-size: 11px;
                font-weight: 600;
                padding: 0px 7px;
            }}
            #TerminalFavoritesSortBtn:hover {{
                background: {c["button_hover"]};
            }}
            #TerminalFavoritesSortBtn:pressed, #TerminalFavoritesSortBtn[menuOpen="true"] {{
                background: {c["sidebar_active"]};
                color: {c["sidebar_active_text"]};
                border-color: {c["sidebar_active"]};
            }}
            #TerminalFavorites QAbstractItemView {{
                background: {c["surface"]};
                color: {c["text"]};
                selection-background-color: {c["sidebar_active"]};
                selection-color: {c["sidebar_active_text"]};
            }}
            #TerminalFavorites QListWidget {{
                border: none;
                font-family: Menlo;
                font-size: 11px;
                outline: none;
            }}
            #TerminalFavorites QListWidget::item {{
                border-radius: 5px;
                padding: 4px 5px;
            }}
            #TerminalFavorites QListWidget::item:hover:!selected:enabled {{
                background: {c["button_hover"]};
            }}
            #TerminalFavorites QListWidget::item:disabled {{
                color: {c["muted"]};
            }}
            QPushButton[role="term_tab"] {{
                background: transparent;
                color: {c["muted"]};
                border: 1px solid transparent;
                border-radius: 6px;
                padding: 0 8px;
                font-size: 11px;
                font-weight: 600;
            }}
            QPushButton[role="term_tab"]:hover {{
                background: {c["button_hover"]};
                color: {c["text"]};
            }}
            QPushButton[role="term_tab"]:checked {{
                background: {c["surface"]};
                color: {c["text"]};
                border: 1px solid {c["line"]};
            }}
            QPushButton[role="term_hdr_btn"] {{
                background: transparent;
                color: {c["text"]};
                border: 1px solid transparent;
                border-radius: 5px;
                font-size: 12px;
                font-weight: 600;
                padding: 0px;
            }}
            QPushButton[role="term_hdr_btn"]:hover {{
                background: {c["button_hover"]};
            }}
            QPushButton[role="term_hdr_btn"]:checked {{
                background: {c["sidebar_active"]};
                color: {c["sidebar_active_text"]};
            }}
            QPushButton[role="term_hdr_btn"][danger="true"]:hover {{
                background: #E05A5A;
                color: #FFFFFF;
            }}
        """)
        if hasattr(self, "pip_btn"):
            self.pip_btn.setIcon(make_ui_icon("pip", c["text"], size=13))
            self.pip_btn.setIconSize(QSize(13, 13))
        if hasattr(self, "term_tab_strip"):
            self.term_tab_strip.apply_theme(c, dark)
            self._refresh_header_labels()
        for s in self._sessions:
            s.apply_theme(c, dark)
        for pip_win in list(self._pip_windows.values()):
            pip_win._body_bg_override = "#14171D" if dark else "#F7F8FA"
            pip_win.apply_theme()

    def cleanup(self) -> None:
        for sess, pip_win in list(self._pip_windows.items()):
            self._pip_windows.pop(sess, None)
            pip_win.cleanup_pip()
            pip_win.deleteLater()
        for s in list(self._sessions):
            s.close_session()
            s.deleteLater()
        self._sessions.clear()
        self._bar_sessions.clear()
