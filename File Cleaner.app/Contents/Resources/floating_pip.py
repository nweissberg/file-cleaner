"""Unified floating Picture-in-Picture (PiP) windows and tab tear-off helpers.

Provides:
- FloatingPiPWindow: Standalone frameless, always-on-top Qt window (with macOS
  NSFloatingWindowLevel + JoinAllSpaces) hosting any live QWidget reparented out
  of a tab bar or docked column, with 8-edge resize, drag-by-header, edge
  tiling, double-click dock-back, and compact pill collapse mode.
- is_outside_tear_off_bounds / TearOffDragSession: Shared drag-out-of-container
  detection and cursor-following handoff reused by WorkspaceTabBar, FileTabStrip,
  and draggable panel headers.
- FloatingFileTabView: Interactive compact folder browser used when a File
  Browser tab is dragged out into a floating PiP window.
"""

from __future__ import annotations

import os
import sys
from collections.abc import Iterable
from datetime import datetime
from pathlib import Path

from PySide6.QtCore import (
    QAbstractAnimation,
    QEasingCurve,
    QEvent,
    QMimeData,
    QPoint,
    QPropertyAnimation,
    QRect,
    QRectF,
    QSize,
    Qt,
    QTimer,
    QUrl,
)
from PySide6.QtGui import (
    QColor,
    QCursor,
    QDrag,
    QFont,
    QGuiApplication,
    QIcon,
    QKeySequence,
    QMouseEvent,
    QPainter,
    QPainterPath,
    QPen,
    QRegion,
    QShortcut,
)
from PySide6.QtWidgets import (
    QAbstractItemView,
    QApplication,
    QFileDialog,
    QFileIconProvider,
    QFrame,
    QHBoxLayout,
    QHeaderView,
    QLabel,
    QLineEdit,
    QMenu,
    QPushButton,
    QSizePolicy,
    QTreeWidget,
    QTreeWidgetItem,
    QVBoxLayout,
    QWidget,
)

from ui_widgets import CollapsibleFilterInput, make_ui_icon


_RESIZE_MARGIN = 7
_CORNER_RADIUS = 10
_SCREEN_PADDING = 6
_SNAP_EDGE_DISTANCE = 28

TEAR_OFF_VERTICAL_MARGIN = 26
TEAR_OFF_HORIZONTAL_MARGIN = 40


def _configure_macos_floating(widget: QWidget) -> None:
    if sys.platform != "darwin" or QGuiApplication.platformName() != "cocoa":
        return
    try:
        from ctypes import c_void_p
        import objc
        from AppKit import (
            NSFloatingWindowLevel,
            NSWindowCollectionBehaviorCanJoinAllSpaces,
            NSWindowCollectionBehaviorFullScreenAuxiliary,
        )

        nsview = objc.objc_object(c_void_p=int(widget.winId()))
        nswindow = nsview.window()
        if nswindow is not None:
            nswindow.setLevel_(NSFloatingWindowLevel)
            nswindow.setCollectionBehavior_(
                NSWindowCollectionBehaviorCanJoinAllSpaces
                | NSWindowCollectionBehaviorFullScreenAuxiliary
            )
    except Exception:
        pass


class _PiPSnapPreview(QWidget):
    """A screen overlay that leaves the drag and keyboard focus with the PiP."""

    def __init__(self, accent: str):
        super().__init__(
            None,
            Qt.WindowType.Tool
            | Qt.WindowType.FramelessWindowHint
            | Qt.WindowType.WindowStaysOnTopHint
            | Qt.WindowType.WindowTransparentForInput
            | Qt.WindowType.WindowDoesNotAcceptFocus
            | Qt.WindowType.NoDropShadowWindowHint,
        )
        self.setAttribute(Qt.WidgetAttribute.WA_ShowWithoutActivating)
        self.setAttribute(Qt.WidgetAttribute.WA_TranslucentBackground)
        self.setAttribute(Qt.WidgetAttribute.WA_TransparentForMouseEvents)
        self.setAttribute(Qt.WidgetAttribute.WA_MacAlwaysShowToolWindow)
        self._accent = QColor(accent)
        self._targets: tuple[QRect, ...] = ()

    def set_accent(self, accent: str) -> None:
        self._accent = QColor(accent)
        self.update()

    def show_targets(self, targets: tuple[QRect, ...]) -> None:
        if targets == self._targets and self.isVisible():
            return
        self._targets = targets
        bounds = targets[0]
        for rect in targets[1:]:
            bounds = bounds.united(rect)
        self.setGeometry(bounds)
        if not self.isVisible():
            self.show()
            _configure_macos_floating(self)
        self.raise_()
        self.update()

    def paintEvent(self, event) -> None:
        painter = QPainter(self)
        painter.setRenderHint(QPainter.RenderHint.Antialiasing)
        fill = QColor(self._accent)
        fill.setAlpha(68)
        painter.setBrush(fill)
        painter.setPen(QPen(self._accent, 2))
        for target in self._targets:
            outline = QRectF(target.translated(-self.x(), -self.y())).adjusted(1, 1, -1, -1)
            painter.drawRoundedRect(outline, _CORNER_RADIUS, _CORNER_RADIUS)


def is_outside_tear_off_bounds(
    bar_widget: QWidget,
    local_pos: QPoint,
    global_pos: QPoint,
    *,
    strip_widget: QWidget | None = None,
    vertical_margin: int = TEAR_OFF_VERTICAL_MARGIN,
    horizontal_margin: int = TEAR_OFF_HORIZONTAL_MARGIN,
) -> bool:
    """Return True once the pointer leaves the tab bar's tear-off envelope."""
    bar_rect = bar_widget.rect()
    if (
        local_pos.y() < -vertical_margin
        or local_pos.y() > bar_rect.height() + vertical_margin
    ):
        return True
    strip = strip_widget or bar_widget.parentWidget()
    if strip is not None:
        spos = strip.mapFromGlobal(global_pos)
        if (
            spos.x() < -horizontal_margin
            or spos.x() > strip.width() + horizontal_margin
        ):
            return True
    return False


class TearOffDragSession:
    """Tracks an active tear-off drag after a tab/panel pops into a FloatingPiPWindow.

    Uses a lightweight 60fps cursor/button tracker so the floating window keeps
    following the pointer even if the originating tab strip or drawer auto-hides
    mid-drag (e.g. when tearing off the 2nd-to-last tab).
    """

    def __init__(self) -> None:
        self.pip_win: FloatingPiPWindow | None = None
        self.drag_offset: QPoint | None = None
        self._source_widget: QWidget | None = None
        self._track_timer: QTimer | None = None

    @property
    def active(self) -> bool:
        return self.pip_win is not None

    def begin(self, source_widget: QWidget, pip_win: "FloatingPiPWindow", global_pos: QPoint) -> None:
        self.pip_win = pip_win
        self._source_widget = source_widget
        self.drag_offset = pip_win.move_for_drag(global_pos, preview_snap=True)
        try:
            source_widget.setCursor(Qt.CursorShape.ClosedHandCursor)
        except RuntimeError:
            pass
        if self._track_timer is None:
            self._track_timer = QTimer()
            self._track_timer.setInterval(16)
            self._track_timer.timeout.connect(self._on_track_tick)
        self._track_timer.start()

    def _on_track_tick(self) -> None:
        if self.pip_win is None:
            if self._track_timer is not None:
                self._track_timer.stop()
            return
        if not (QApplication.mouseButtons() & Qt.MouseButton.LeftButton):
            self.finish(self._source_widget)
            return
        self.move(self._source_widget, QCursor.pos())

    def move(self, source_widget: QWidget | None, global_pos: QPoint) -> None:
        if self.pip_win is None:
            return
        try:
            self.drag_offset = self.pip_win.move_for_drag(global_pos, self.drag_offset, preview_snap=True)
        except RuntimeError:
            self.finish(source_widget, snap=False)

    def finish(self, source_widget: QWidget | None = None, *, snap: bool = True) -> None:
        if self._track_timer is not None:
            self._track_timer.stop()
        pip_win = self.pip_win
        offset = self.drag_offset
        src = source_widget or self._source_widget
        self.pip_win = None
        self.drag_offset = None
        self._source_widget = None
        if src is not None:
            try:
                src.unsetCursor()
            except RuntimeError:
                pass
        if pip_win is not None:
            try:
                pip_win.end_drag_detach(QCursor.pos() if snap else None, offset)
            except RuntimeError:
                pass


class _TrafficLightButton(QPushButton):
    """macOS-style circular window control (close / minimize / zoom)."""

    def __init__(self, fill: str, glyph: str, tooltip: str, parent: QWidget, slot) -> None:
        super().__init__("", parent)
        self._fill = QColor(fill)
        self._glyph = glyph
        self.setFixedSize(14, 14)
        self.setCursor(Qt.CursorShape.PointingHandCursor)
        self.setFocusPolicy(Qt.FocusPolicy.NoFocus)
        self.setToolTip(tooltip)
        self.setAccessibleName(tooltip)
        self.setFlat(True)
        if slot is not None:
            self.clicked.connect(slot)

    def enterEvent(self, event) -> None:
        super().enterEvent(event)
        self.update()

    def leaveEvent(self, event) -> None:
        super().leaveEvent(event)
        self.update()

    def paintEvent(self, _event) -> None:
        painter = QPainter(self)
        painter.setRenderHint(QPainter.RenderHint.Antialiasing)
        fill = QColor(self._fill)
        if self.underMouse() or self.isDown():
            fill = fill.lighter(112)
        painter.setPen(QPen(fill.darker(118), 0.8))
        painter.setBrush(fill)
        painter.drawEllipse(QRectF(0.6, 0.6, 12.8, 12.8))
        if self.underMouse() or self.isDown():
            painter.setPen(QPen(QColor(60, 60, 60, 200), 1.2))
            font = QFont()
            font.setPixelSize(8)
            font.setWeight(QFont.Weight.Bold)
            painter.setFont(font)
            painter.drawText(self.rect(), Qt.AlignmentFlag.AlignCenter, self._glyph)
        painter.end()


class FloatingPiPWindow(QFrame):
    """Standalone frameless, always-on-top Picture-in-Picture window for any QWidget."""

    DEFAULT_W = 420
    DEFAULT_H = 300
    MIN_W = 236
    MIN_H = 148
    MINI_W = 316
    MINI_H = 36

    def __init__(
        self,
        host_parent: QWidget | None,
        app,
        *,
        title: str = "Picture in Picture",
        icon: QIcon | None = None,
        icon_name: str | None = None,
        on_dock_back=None,
        on_close_pip=None,
        slot_index: int = 0,
        anchor_global_pos: QPoint | None = None,
        default_size: tuple[int, int] | None = None,
        min_size: tuple[int, int] | None = None,
        mini_size: tuple[int, int] | None = None,
        dock_tooltip: str = "Return to Tab",
        close_tooltip: str = "Close Picture in Picture",
        mini_tooltip: str = "Collapse to compact bar",
        expand_tooltip: str = "Expand Picture in Picture view",
        keep_alive_when_mini: bool = False,
        body_bg: str | None = None,
        on_state_changed=None,
        show_without_activating: bool = False,
    ):
        super().__init__(
            None,
            Qt.WindowType.Window
            | Qt.WindowType.FramelessWindowHint
            | Qt.WindowType.WindowStaysOnTopHint,
        )
        self.setObjectName("FloatingPiPWindow")
        self.setAttribute(Qt.WidgetAttribute.WA_QuitOnClose, False)
        self.host_parent = host_parent
        self.app = app
        self._on_dock_back_cb = on_dock_back
        self._on_close_pip_cb = on_close_pip
        self._on_state_changed_cb = on_state_changed
        self._show_without_activating = show_without_activating
        self._content: QWidget | None = None
        self._closing_via_cleanup = False
        self._extra_icon_buttons: list[tuple[QPushButton, str, bool]] = []

        self._default_w, self._default_h = default_size or (self.DEFAULT_W, self.DEFAULT_H)
        self._min_w, self._min_h = min_size or (self.MIN_W, self.MIN_H)
        self._mini_w, self._mini_h = mini_size or (self.MINI_W, self.MINI_H)
        self._dock_tooltip = dock_tooltip
        self._close_tooltip = close_tooltip
        self._mini_tooltip = mini_tooltip
        self._expand_tooltip = expand_tooltip
        self._keep_alive_when_mini = bool(keep_alive_when_mini)
        self._body_bg_override = body_bg
        self._icon_name = icon_name
        self._custom_icon: QIcon | None = icon
        self._title_text = title

        self._mini_mode = False
        self._maximized = False
        self._restore_geom: QRect | None = None
        self._expanded_size = (self._default_w, self._default_h)
        self._unsnapped_size: QSize | None = None
        self._snap_preview: _PiPSnapPreview | None = None
        self._drag_offset: QPoint | None = None
        self._drag_press_pos: QPoint | None = None
        self._resize_edges: int = 0
        self._resize_start_geom: QRect | None = None
        self._resize_start_global: QPoint | None = None
        self._macos_floating_applied = False
        self._geom_anim: QPropertyAnimation | None = None
        self._geom_anim_gen = 0

        self.setMouseTracking(True)
        self.setAttribute(Qt.WidgetAttribute.WA_TranslucentBackground, True)
        self.setAttribute(Qt.WidgetAttribute.WA_StyledBackground, True)
        self.setAttribute(Qt.WidgetAttribute.WA_ShowWithoutActivating, show_without_activating)

        self._build_ui()
        self.apply_theme()
        self._place_initial_geometry(slot_index, anchor_global_pos=anchor_global_pos)

    def _make_bar_btn(self, text: str, tooltip: str, parent: QWidget, slot=None) -> QPushButton:
        btn = QPushButton(text, parent)
        btn.setProperty("role", "pip_btn")
        btn.setAccessibleName(tooltip)
        btn.setToolTip(tooltip)
        btn.setCursor(Qt.CursorShape.PointingHandCursor)
        btn.setFixedSize(24, 22)
        if slot is not None:
            btn.clicked.connect(slot)
        return btn

    def _build_extra_controls(self, controls_parent: QWidget, controls_row: QHBoxLayout) -> None:
        """Subclass hook to inject extra controls before mini/dock/close."""

    def _trigger_dock_back(self) -> None:
        if callable(self._on_dock_back_cb):
            self._on_dock_back_cb()

    def _trigger_close_pip(self) -> bool:
        if callable(self._on_close_pip_cb):
            res = self._on_close_pip_cb()
            return res is not False
        self.cleanup_pip()
        return True

    def _build_ui(self) -> None:
        self._root_layout = QVBoxLayout(self)
        root = self._root_layout
        root.setContentsMargins(2, 2, 2, 2)
        root.setSpacing(0)

        self.header = QFrame(self)
        self.header.setObjectName("FloatingPiPHeader")
        self.header.setFixedHeight(32)
        self.header.setCursor(Qt.CursorShape.OpenHandCursor)

        h_row = QHBoxLayout(self.header)
        h_row.setContentsMargins(8, 3, 5, 3)
        h_row.setSpacing(6)

        lights = QWidget(self.header)
        lights.setCursor(Qt.CursorShape.ArrowCursor)
        lights_row = QHBoxLayout(lights)
        lights_row.setContentsMargins(0, 0, 2, 0)
        lights_row.setSpacing(6)
        self.close_btn = _TrafficLightButton(
            "#FF5F57", "×", self._close_tooltip, lights, self._trigger_close_pip
        )
        self.mini_btn = _TrafficLightButton(
            "#FEBC2E", "−", self._mini_tooltip, lights, self.toggle_mini_mode
        )
        self.max_btn = _TrafficLightButton(
            "#28C840", "+", "Fill the screen", lights, self.toggle_maximize
        )
        lights_row.addWidget(self.close_btn)
        lights_row.addWidget(self.mini_btn)
        lights_row.addWidget(self.max_btn)
        h_row.addWidget(lights)

        self.site_icon_lbl = QLabel(self.header)
        self.site_icon_lbl.setFixedSize(16, 16)
        self.site_icon_lbl.setAttribute(Qt.WidgetAttribute.WA_TransparentForMouseEvents, True)
        h_row.addWidget(self.site_icon_lbl)

        self.title_lbl = QLabel(self._title_text, self.header)
        self.title_lbl.setObjectName("FloatingPiPTitle")
        self.title_lbl.setTextFormat(Qt.TextFormat.PlainText)
        self.title_lbl.setSizePolicy(QSizePolicy.Policy.Ignored, QSizePolicy.Policy.Preferred)
        self.title_lbl.setAttribute(Qt.WidgetAttribute.WA_TransparentForMouseEvents, True)
        h_row.addWidget(self.title_lbl, 1)

        self.badge_lbl = QLabel("", self.header)
        self.badge_lbl.setObjectName("FloatingPiPBadge")
        self.badge_lbl.setAttribute(Qt.WidgetAttribute.WA_TransparentForMouseEvents, True)
        self.badge_lbl.hide()
        h_row.addWidget(self.badge_lbl)

        self.controls = QWidget(self.header)
        self.controls_row = QHBoxLayout(self.controls)
        self.controls_row.setContentsMargins(0, 0, 0, 0)
        self.controls_row.setSpacing(3)
        self.controls.hide()
        h_row.addWidget(self.controls)

        self.more_btn = self._make_bar_btn("⋯", "Show or hide Picture-in-Picture controls", self.header)
        self.more_btn.setCheckable(True)
        self.more_btn.toggled.connect(self._on_more_toggled)
        h_row.addWidget(self.more_btn)

        self._build_extra_controls(self.controls, self.controls_row)

        self.dock_btn = self._make_bar_btn(
            "↖",
            self._dock_tooltip,
            self.controls,
            self._trigger_dock_back,
        )
        self.controls_row.addWidget(self.dock_btn)

        root.addWidget(self.header)

        self.body = QWidget(self)
        self.body.setObjectName("FloatingPiPBody")
        self.body_layout = QVBoxLayout(self.body)
        self.body_layout.setContentsMargins(0, 0, 0, 0)
        self.body_layout.setSpacing(0)
        root.addWidget(self.body, 1)

        self.set_title(self._title_text)
        self.header.installEventFilter(self)

    def _on_more_toggled(self, checked: bool) -> None:
        self.controls.setVisible(checked)
        self._notify_state_changed()

    def _notify_state_changed(self) -> None:
        if self._closing_via_cleanup:
            return
        if callable(self._on_state_changed_cb):
            try:
                self._on_state_changed_cb(self)
            except Exception:
                pass
        if self.app is not None and hasattr(self.app, "schedule_pip_workspace_save"):
            try:
                self.app.schedule_pip_workspace_save()
            except Exception:
                pass

    def add_extra_control(self, text: str, tooltip: str, slot, *, danger: bool = False) -> QPushButton:
        """Insert a button into the collapsible PiP header controls before mini/dock/close."""
        btn = self._make_bar_btn(text, tooltip, self.controls, slot)
        if danger:
            btn.setProperty("danger", "true")
        insert_at = max(0, self.controls_row.indexOf(self.dock_btn))
        self.controls_row.insertWidget(insert_at, btn)
        return btn

    def add_extra_icon_control(self, icon_name: str, tooltip: str, slot, *, danger: bool = False) -> QPushButton:
        """Insert a themed vector icon button into the collapsible ⋯ controls row."""
        btn = self.add_extra_control("", tooltip, slot, danger=danger)
        btn.setIconSize(QSize(13, 13))
        color = "#E05A5A" if danger else self.app.colors["text"]
        btn.setIcon(make_ui_icon(icon_name, color, size=13))
        self._extra_icon_buttons.append((btn, icon_name, danger))
        return btn

    def window_state(self) -> dict:
        """Serialize geometry, collapse state, and controls toggle for session persistence."""
        geom = self.geometry()
        if self._maximized and self._restore_geom is not None:
            geom = QRect(self._restore_geom)
        if self._mini_mode:
            exp_w, exp_h = self._expanded_size
        else:
            exp_w = max(self._min_w, geom.width())
            exp_h = max(self._min_h, geom.height())
        state = {
            "x": int(geom.x()),
            "y": int(geom.y()),
            "w": int(geom.width()),
            "h": int(geom.height()),
            "expanded_w": int(exp_w),
            "expanded_h": int(exp_h),
            "mini": bool(self._mini_mode),
            "controls_open": bool(self.more_btn.isChecked()),
            "maximized": bool(self._maximized),
        }
        if self._restore_geom is not None:
            state["restore_x"] = int(self._restore_geom.x())
            state["restore_y"] = int(self._restore_geom.y())
            state["restore_w"] = int(self._restore_geom.width())
            state["restore_h"] = int(self._restore_geom.height())
        if self._unsnapped_size is not None:
            state["floating_w"] = self._unsnapped_size.width()
            state["floating_h"] = self._unsnapped_size.height()
        return state

    def restore_window_state(self, state: dict | None, *, apply_mini: bool = True) -> bool:
        """Restore geometry, collapse state, and controls toggle from a saved snapshot."""
        if not isinstance(state, dict):
            return False
        x = state.get("x")
        y = state.get("y")
        exp_w = state.get("expanded_w", state.get("w"))
        exp_h = state.get("expanded_h", state.get("h"))
        if not (type(x) is int and type(y) is int and type(exp_w) is int and type(exp_h) is int):
            return False
        exp_w = max(self._min_w, exp_w)
        exp_h = max(self._min_h, exp_h)
        self._expanded_size = (exp_w, exp_h)

        controls_open = state.get("controls_open") is True
        self.more_btn.blockSignals(True)
        self.more_btn.setChecked(controls_open)
        self.controls.setVisible(controls_open)
        self.more_btn.blockSignals(False)

        want_mini = apply_mini and (state.get("mini") is True)
        if want_mini and not self._mini_mode:
            self.setGeometry(x, y, exp_w, exp_h)
            self.toggle_mini_mode(animate=False)
            self.setGeometry(x, y, self._mini_w, self._mini_h)
        elif not want_mini and self._mini_mode:
            self.toggle_mini_mode(animate=False)
            self.setGeometry(x, y, exp_w, exp_h)
        else:
            w = self._mini_w if self._mini_mode else exp_w
            h = self._mini_h if self._mini_mode else exp_h
            self.setGeometry(x, y, w, h)
        free_w, free_h = state.get("floating_w"), state.get("floating_h")
        self._unsnapped_size = None
        if type(free_w) is int and type(free_h) is int:
            self._unsnapped_size = QSize(max(self._min_w, free_w), max(self._min_h, free_h))
        self.clamp_to_screen()
        if state.get("maximized") is True and not self._mini_mode:
            rx, ry, rw, rh = state.get("restore_x"), state.get("restore_y"), state.get("restore_w"), state.get("restore_h")
            if all(type(v) is int for v in (rx, ry, rw, rh)):
                saved_restore = QRect(rx, ry, rw, rh)
            else:
                saved_restore = QRect(x, y, exp_w, exp_h)
            self._maximized = False
            self.toggle_maximize(animate=False)
            self._restore_geom = saved_restore
        else:
            self._maximized = False
            self._restore_geom = None
            self._update_maximize_btn()
            self._update_corner_mask()
        return True

    def apply_theme(self) -> None:
        c = self.app.colors
        if self._snap_preview is not None:
            self._snap_preview.set_accent(c["accent"])
        body_bg = self._body_bg_override or c["surface"]
        self.setStyleSheet(f"""
            #FloatingPiPWindow {{
                background: {c["surface"]};
                border: 1px solid {c["line"]};
                border-radius: {_CORNER_RADIUS}px;
            }}
            #FloatingPiPHeader {{
                background: {c["heading"]};
                border-bottom: 1px solid {c["line"]};
                border-top-left-radius: {_CORNER_RADIUS - 2}px;
                border-top-right-radius: {_CORNER_RADIUS - 2}px;
            }}
            #FloatingPiPHeader[mini="true"] {{
                border-bottom: none;
                border-bottom-left-radius: {_CORNER_RADIUS - 2}px;
                border-bottom-right-radius: {_CORNER_RADIUS - 2}px;
            }}
            #FloatingPiPTitle {{
                color: {c["text"]};
                font-size: 11px;
                font-weight: 600;
                background: transparent;
                padding-right: 4px;
            }}
            #FloatingPiPBadge {{
                color: {c["accent"]};
                font-size: 10px;
                font-weight: 700;
                background: transparent;
                padding: 0 2px;
            }}
            #FloatingPiPBody {{
                background: {body_bg};
                border-bottom-left-radius: {_CORNER_RADIUS - 2}px;
                border-bottom-right-radius: {_CORNER_RADIUS - 2}px;
            }}
            #FloatingPiPBody QPlainTextEdit {{
                background: {c["surface"]};
                color: {c["text"]};
                border: none;
                selection-background-color: {c["accent"]};
                selection-color: {c["selected_text"]};
            }}
            QPushButton[role="pip_btn"] {{
                background: transparent;
                color: {c["text"]};
                border: 1px solid transparent;
                border-radius: 5px;
                font-size: 12px;
                font-weight: 600;
                padding: 0px;
            }}
            QPushButton[role="pip_btn"]:hover {{
                background: {c["button_hover"]};
            }}
            QPushButton[role="pip_btn"]:checked {{
                background: {c["sidebar_active"]};
                color: {c["sidebar_active_text"]};
            }}
            QPushButton[role="pip_btn"][danger="true"]:hover {{
                background: #E05A5A;
                color: #FFFFFF;
            }}
        """)
        self.refresh_icon()
        self._update_maximize_btn()
        alive_extra: list[tuple[QPushButton, str, bool]] = []
        for btn, icon_name, danger in self._extra_icon_buttons:
            try:
                color = "#E05A5A" if danger else c["text"]
                btn.setIcon(make_ui_icon(icon_name, color, size=13))
                alive_extra.append((btn, icon_name, danger))
            except RuntimeError:
                pass
        self._extra_icon_buttons = alive_extra
        if self._content is not None and hasattr(self._content, "apply_theme"):
            try:
                self._content.apply_theme()
            except TypeError:
                pass

    def set_title(self, title: str, tooltip: str | None = None) -> None:
        self._title_text = title or "Picture in Picture"
        self.title_lbl.setText(self._title_text)
        details = tooltip if tooltip is not None else f"{self._title_text}\nDrag to move · Double-click to dock back"
        self.header.setToolTip(f"{details}\nDrag to the left or right edge of the screen to snap")

    def set_icon(self, icon: QIcon | None = None, *, icon_name: str | None = None) -> None:
        if icon_name is not None:
            self._icon_name = icon_name
        self._custom_icon = icon
        self.refresh_icon()

    def refresh_icon(self) -> None:
        icon = self._custom_icon
        if icon is None or icon.isNull():
            name = self._icon_name or "pip"
            icon = make_ui_icon(name, self.app.colors["muted"], size=16)
        self.site_icon_lbl.setPixmap(icon.pixmap(self.site_icon_lbl.size(), self.devicePixelRatioF()))

    # ------------------------------------------------------------------
    # Content Attachment
    # ------------------------------------------------------------------

    @property
    def content_widget(self) -> QWidget | None:
        return self._content

    def attach_content(self, widget: QWidget) -> None:
        self._content = widget
        widget.setParent(self.body)
        self.body_layout.addWidget(widget, 1)
        widget.show()

    def detach_content(self) -> QWidget | None:
        widget = self._content
        self._content = None
        if widget is not None:
            self.body_layout.removeWidget(widget)
            widget.setMinimumSize(0, 0)
            widget.setMaximumSize(16777215, 16777215)
        return widget

    def _update_maximize_btn(self) -> None:
        btn = getattr(self, "max_btn", None)
        if btn is None:
            return
        if self._maximized:
            btn.setToolTip("Restore window size")
            btn.setAccessibleName("Restore window size")
        else:
            btn.setToolTip("Fill the screen")
            btn.setAccessibleName("Fill the screen")

    def _stop_geometry_anim(self) -> None:
        self._geom_anim_gen += 1
        anim = self._geom_anim
        self._geom_anim = None
        if anim is not None:
            anim.stop()

    def finish_geometry_anim(self) -> None:
        """Complete any in-flight geometry animation immediately so state snapshots are exact."""
        anim = self._geom_anim
        if anim is None:
            return
        end_val = anim.endValue()
        self._stop_geometry_anim()
        if isinstance(end_val, QRect) and end_val.isValid():
            self.setGeometry(end_val)
            self._notify_state_changed()

    def _animate_geometry(
        self,
        target: QRect,
        *,
        duration: int,
        easing: QEasingCurve.Type,
        on_done=None,
    ) -> None:
        self._stop_geometry_anim()
        target = QRect(target)
        current = QRect(self.geometry())
        if current == target:
            if callable(on_done):
                on_done()
            return
        gen = self._geom_anim_gen
        anim = QPropertyAnimation(self, b"geometry", self)
        anim.setDuration(duration)
        anim.setStartValue(current)
        anim.setEndValue(target)
        anim.setEasingCurve(QEasingCurve(easing))

        def _finished() -> None:
            if gen != self._geom_anim_gen:
                return
            self._geom_anim = None
            if callable(on_done):
                on_done()

        anim.finished.connect(_finished)
        self._geom_anim = anim
        anim.start(QAbstractAnimation.DeletionPolicy.DeleteWhenStopped)

    def _clamped_rect(self, rect: QRect, *, mini: bool | None = None) -> QRect:
        bounds = self._screen_rect_for(rect.center())
        pw, ph = bounds.width(), bounds.height()
        if pw <= 40 or ph <= 40:
            return QRect(rect)
        pad = _SCREEN_PADDING
        use_mini = self._mini_mode if mini is None else mini
        w = min(rect.width(), max(self._min_w, pw - pad * 2))
        h = self._mini_h if use_mini else min(rect.height(), max(self._min_h, ph - pad * 2))
        min_x = bounds.left() + pad
        max_x = max(min_x, bounds.left() + pw - w - pad)
        min_y = bounds.top() + pad
        max_y = max(min_y, bounds.top() + ph - h - pad)
        x = max(min_x, min(rect.x(), max_x))
        y = max(min_y, min(rect.y(), max_y))
        return QRect(x, y, w, h)

    def _set_mini_layout(self, mini: bool) -> None:
        self.header.setProperty("mini", "true" if mini else "false")
        self.header.style().unpolish(self.header)
        self.header.style().polish(self.header)
        if mini:
            if self._keep_alive_when_mini:
                self._root_layout.removeWidget(self.body)
                if self._content is not None:
                    self._content.setFixedSize(1, 1)
                self.body.setFixedSize(1, 1)
                self.body.move(8, 8)
                self.body.lower()
                self.header.raise_()
            else:
                self.body.hide()
            self.mini_btn.setToolTip(self._expand_tooltip)
            self.mini_btn.setAccessibleName(self._expand_tooltip)
        else:
            if self._keep_alive_when_mini:
                self.body.setMinimumSize(0, 0)
                self.body.setMaximumSize(16777215, 16777215)
                if self._content is not None:
                    self._content.setMinimumSize(0, 0)
                    self._content.setMaximumSize(16777215, 16777215)
                self._root_layout.addWidget(self.body, 1)
            else:
                self.body.show()
            self.mini_btn.setToolTip(self._mini_tooltip)
            self.mini_btn.setAccessibleName(self._mini_tooltip)

    def toggle_maximize(self, *, animate: bool = True) -> None:
        leaving_mini = self._mini_mode
        if leaving_mini:
            self._mini_mode = False
            self._set_mini_layout(False)
        if self._maximized:
            self._maximized = False
            geom = self._restore_geom
            self._restore_geom = None
            if geom is None or not geom.isValid():
                geom = QRect(self.geometry())
            target = self._clamped_rect(geom, mini=False)
            duration, easing = 320, QEasingCurve.Type.InOutCubic
        else:
            current = self.geometry()
            if leaving_mini and self._expanded_size:
                self._restore_geom = QRect(
                    current.x(),
                    current.y(),
                    self._expanded_size[0],
                    self._expanded_size[1],
                )
            else:
                self._restore_geom = QRect(current)
            self._maximized = True
            screen = QGuiApplication.screenAt(current.center()) or QApplication.primaryScreen()
            target = screen.availableGeometry() if screen is not None else current
            duration = 420 if leaving_mini else 340
            easing = QEasingCurve.Type.InOutCubic
        self._update_maximize_btn()
        self.raise_()

        def _done() -> None:
            self._notify_state_changed()

        if animate:
            self._animate_geometry(target, duration=duration, easing=easing, on_done=_done)
        else:
            self.setGeometry(target)
            _done()

    def toggle_mini_mode(self, *, animate: bool = True) -> None:
        going_mini = not self._mini_mode
        geom = QRect(self.geometry())
        right_edge = geom.right()
        bottom_edge = geom.bottom()
        from_max = self._maximized

        if going_mini:
            if from_max:
                if self._restore_geom is not None and self._restore_geom.isValid():
                    self._expanded_size = (
                        max(self._min_w, self._restore_geom.width()),
                        max(self._min_h, self._restore_geom.height()),
                    )
                else:
                    self._expanded_size = (max(self._min_w, geom.width()), max(self._min_h, geom.height()))
                self._maximized = False
                self._update_maximize_btn()
            else:
                self._expanded_size = (max(self._min_w, geom.width()), max(self._min_h, geom.height()))
            self._mini_mode = True
            new_w, new_h = self._mini_w, self._mini_h
            duration = 380 if from_max else 280
            easing = QEasingCurve.Type.InOutCubic
        else:
            self._mini_mode = False
            self._set_mini_layout(False)
            new_w, new_h = self._expanded_size
            duration, easing = 320, QEasingCurve.Type.OutCubic

        target = self._clamped_rect(
            QRect(right_edge - new_w + 1, bottom_edge - new_h + 1, new_w, new_h),
            mini=going_mini,
        )
        self.raise_()

        def _done() -> None:
            if going_mini:
                self._set_mini_layout(True)
            self._notify_state_changed()

        if animate:
            self._animate_geometry(target, duration=duration, easing=easing, on_done=_done)
            if going_mini:
                self.mini_btn.setToolTip(self._expand_tooltip)
                self.mini_btn.setAccessibleName(self._expand_tooltip)
        else:
            if going_mini:
                self._set_mini_layout(True)
            self.setGeometry(target)
            self._notify_state_changed()

    # ------------------------------------------------------------------
    # Positioning, Dragging & 8-Edge Resizing (Standalone Across Screens)
    # ------------------------------------------------------------------

    def showEvent(self, event) -> None:
        super().showEvent(event)
        watch = getattr(self.app, "_watch_nav_window", None)
        if callable(watch):
            watch(self)
        if not self._macos_floating_applied:
            _configure_macos_floating(self)
            self._macos_floating_applied = True

    def hideEvent(self, event) -> None:
        self.finish_geometry_anim()
        self._reset_header_drag()
        self._hide_snap_preview()
        super().hideEvent(event)

    def _update_corner_mask(self) -> None:
        outline = QPainterPath()
        radius = 0 if self._maximized else _CORNER_RADIUS
        outline.addRoundedRect(QRectF(self.rect()), radius, radius)
        self.setMask(QRegion(outline.toFillPolygon().toPolygon()))

    def resizeEvent(self, event) -> None:
        super().resizeEvent(event)
        self._update_corner_mask()

    def _screen_rect_for(self, point: QPoint | None = None) -> QRect:
        screen = None
        if point is not None:
            screen = QGuiApplication.screenAt(point)
        if screen is None:
            screen = QGuiApplication.screenAt(self.frameGeometry().center())
        if screen is None:
            screen = QApplication.primaryScreen()
        if screen is not None:
            return screen.availableGeometry()
        return QRect(0, 0, 1440, 900)

    def _target_screen_rect(self) -> QRect:
        screen = None
        if self.app is not None:
            try:
                screen = QGuiApplication.screenAt(self.app.frameGeometry().center())
            except Exception:
                screen = None
        if screen is None:
            screen = QApplication.primaryScreen()
        if screen is not None:
            return screen.availableGeometry()
        return QRect(0, 0, 1440, 900)

    def center_on_screen(self, slot_index: int = 0) -> None:
        self._restore_floating_size()
        bounds = self._target_screen_rect()
        w = max(self._min_w, self.width() or self._default_w)
        h = self._mini_h if self._mini_mode else max(self._min_h, self.height() or self._default_h)
        offset = (slot_index % 6) * 28
        x = bounds.center().x() - w // 2 + offset
        y = bounds.center().y() - h // 2 + offset
        self.setGeometry(x, y, w, h)
        self.clamp_to_screen()

    def anchor_offset_for_drag(self) -> QPoint:
        w = max(self._min_w, self.width() or self._default_w)
        hdr_h = self.header.height() if hasattr(self, "header") and self.header.height() > 0 else 32
        return QPoint(w // 2, max(12, hdr_h // 2))

    def _restore_floating_size(self) -> None:
        size = self._unsnapped_size
        self._unsnapped_size = None
        if size is None:
            return
        if self._mini_mode:
            self._expanded_size = (size.width(), size.height())
        else:
            self.resize(size)

    def _fits_snap_rect(self, rect: QRect) -> bool:
        min_size = self.minimumSize().expandedTo(self.minimumSizeHint())
        if not self._mini_mode:
            min_size = min_size.expandedTo(QSize(self._min_w, self._min_h))
        return (
            min_size.width() <= rect.width() <= self.maximumWidth()
            and min_size.height() <= rect.height() <= self.maximumHeight()
        )

    def _snap_plan_at(self, pos: QPoint) -> dict[FloatingPiPWindow, QRect]:
        screen = QGuiApplication.screenAt(pos)
        if screen is None:
            return {}
        pad = _SCREEN_PADDING
        bounds = screen.availableGeometry()
        if pos.x() <= bounds.left() + _SNAP_EDGE_DISTANCE:
            left = True
        elif pos.x() >= bounds.right() - _SNAP_EDGE_DISTANCE:
            left = False
        else:
            return {}
        bounds = bounds.adjusted(pad, pad, -pad, -pad)
        half_width = (bounds.width() - pad) // 2
        top_height = (bounds.height() - pad) // 2
        column = QRect(bounds)
        if left:
            column.setWidth(half_width)
        else:
            column.setLeft(bounds.left() + half_width + pad)
        top = QRect(column.x(), column.y(), column.width(), top_height)
        bottom = QRect(column)
        bottom.setTop(top.bottom() + 1 + pad)

        peers: dict[FloatingPiPWindow, QRect] = {}
        for win in QApplication.topLevelWidgets():
            if (
                win is self or not isinstance(win, FloatingPiPWindow)
                or win.app is not self.app or not win.isVisible() or win.isMinimized()
            ):
                continue
            rect = win.geometry()
            same_edge = rect.left() == bounds.left() if left else rect.right() == bounds.right()
            if win._mini_mode:
                if same_edge and bounds.intersects(rect):
                    peers[win] = rect
            elif win._unsnapped_size is not None and rect in (column, top, bottom):
                peers[win] = rect

        if self._mini_mode:
            rect = self._compact_snap_rect(bounds, left, peers.values())
            return {self: rect} if rect is not None else {}

        # The outer thirds along each edge pick a quarter directly. In the
        # middle, use the whole side or the free quarter beside a tiled PiP.
        relative_y = pos.y() - column.top()
        end_zone = column.height() // 3
        middle = end_zone <= relative_y < column.height() - end_zone
        target, other = (top, bottom) if pos.y() <= column.center().y() else (bottom, top)

        if middle and not peers and self._fits_snap_rect(column):
            return {self: column}
        for peer, rect in peers.items():
            if rect == column:
                if len(peers) == 1 and self._fits_snap_rect(target) and peer._fits_snap_rect(other):
                    return {self: target, peer: other}
                return {}
        slots = (target, other) if middle else (target,)
        for slot in slots:
            if self._fits_snap_rect(slot) and not any(slot.intersects(rect) for rect in peers.values()):
                return {self: slot}
        return {}

    def _compact_snap_rect(self, bounds: QRect, left: bool, peers: Iterable[QRect]) -> QRect | None:
        w, h = self.width(), self.height()
        x = bounds.left() if left else bounds.right() - w + 1
        if w > bounds.width() or h > bounds.height():
            return None
        min_y = bounds.top()
        max_y = bounds.bottom() - h + 1
        y = max(min_y, min(self.y(), max_y))
        candidates = {y, min_y, max_y}
        blockers = []
        for rect in peers:
            if x <= rect.right() and x + w - 1 >= rect.left():
                candidates.add(rect.top() - h - _SCREEN_PADDING)
                candidates.add(rect.bottom() + 1 + _SCREEN_PADDING)
                blockers.append(rect.adjusted(0, -_SCREEN_PADDING, 0, _SCREEN_PADDING))
        for row in sorted(candidates, key=lambda row: (abs(row - y), row)):
            rect = QRect(x, row, w, h)
            if min_y <= row <= max_y and not any(rect.intersects(blocker) for blocker in blockers):
                return rect
        return None

    def _hide_snap_preview(self) -> None:
        if self._snap_preview is not None:
            self._snap_preview.hide()

    def move_for_drag(
        self, global_pos: QPoint, offset: QPoint | None = None, *, preview_snap: bool = False,
    ) -> QPoint:
        off = offset if offset is not None else self.anchor_offset_for_drag()
        old_width = self.width()
        if self._maximized:
            self._maximized = False
            restore = self._restore_geom
            self._restore_geom = None
            if restore is not None and restore.isValid():
                self.resize(max(self._min_w, restore.width()), max(self._min_h, restore.height()))
            else:
                self.resize(self._default_w, self._default_h)
            self._update_maximize_btn()
            self._update_corner_mask()
        self._restore_floating_size()
        if self.width() != old_width and old_width > 0:
            off = QPoint(round(off.x() * self.width() / old_width), off.y())
        self.move(global_pos - off)
        plan = self._snap_plan_at(global_pos) if preview_snap and self.isVisible() else {}
        if plan:
            if self._snap_preview is None:
                self._snap_preview = _PiPSnapPreview(self.app.colors["accent"])
                self.destroyed.connect(self._snap_preview.deleteLater)
            self._snap_preview.show_targets(tuple(plan.values()))
        else:
            self._hide_snap_preview()
        return off

    def _finish_move(self, global_pos: QPoint | None, offset: QPoint | None = None) -> None:
        self._hide_snap_preview()
        if not self.isVisible() or self._closing_via_cleanup:
            return
        if global_pos is not None and offset is not None:
            self.move(global_pos - offset)
        plan = self._snap_plan_at(global_pos) if global_pos is not None else {}
        if plan:
            for win, rect in plan.items():
                if win._maximized:
                    win._maximized = False
                    win._restore_geom = None
                    win._update_maximize_btn()
                    win._update_corner_mask()
                if win._unsnapped_size is None and not win._mini_mode:
                    win._unsnapped_size = win.size()
                win.setGeometry(rect)
            for win in plan:
                win._notify_state_changed()
        else:
            self.clamp_to_screen()
            self._notify_state_changed()

    def show_for_open(
        self,
        *,
        slot_index: int = 0,
        anchor_global_pos: QPoint | None = None,
        drag_detach: bool = False,
        saved_window_state: dict | None = None,
        apply_mini: bool = True,
    ) -> None:
        """Position and show this PiP window from drag anchor, saved memory, or centered."""
        if anchor_global_pos is not None:
            if isinstance(saved_window_state, dict):
                w = saved_window_state.get("expanded_w", saved_window_state.get("w"))
                h = saved_window_state.get("expanded_h", saved_window_state.get("h"))
                if type(w) is int and type(h) is int:
                    self.resize(max(self._min_w, w), max(self._min_h, h))
            self.move_for_drag(anchor_global_pos)
            if drag_detach:
                self.setAttribute(Qt.WidgetAttribute.WA_ShowWithoutActivating, True)
                self.header.setCursor(Qt.CursorShape.ClosedHandCursor)
            self.show()
            self.raise_()
        elif saved_window_state is not None and self.restore_window_state(saved_window_state, apply_mini=apply_mini):
            self.show()
            self.raise_()
        else:
            self.center_on_screen(slot_index)
            self.show()
            self.raise_()
            QTimer.singleShot(
                0,
                lambda s=slot_index: (self.center_on_screen(s), self.show(), self.raise_())
                if not self._closing_via_cleanup and self.isVisible()
                else None,
            )

    def end_drag_detach(self, global_pos: QPoint | None = None, offset: QPoint | None = None) -> None:
        self.setAttribute(Qt.WidgetAttribute.WA_ShowWithoutActivating, self._show_without_activating)
        self.header.setCursor(Qt.CursorShape.OpenHandCursor)
        self._finish_move(global_pos, offset)
        if self.isVisible():
            self.raise_()

    def _place_initial_geometry(self, slot_index: int, *, anchor_global_pos: QPoint | None = None) -> None:
        self.resize(self._default_w, self._default_h)
        if anchor_global_pos is not None:
            self.move_for_drag(anchor_global_pos)
        else:
            self.center_on_screen(slot_index)

    def clamp_to_screen(self) -> None:
        bounds = self._screen_rect_for(self.frameGeometry().center())
        pw = bounds.width()
        ph = bounds.height()
        if pw <= 40 or ph <= 40:
            return
        pad = _SCREEN_PADDING
        w = min(self.width(), max(self._min_w, pw - pad * 2))
        h = self._mini_h if self._mini_mode else min(self.height(), max(self._min_h, ph - pad * 2))
        min_x = bounds.left() + pad
        max_x = max(min_x, bounds.left() + pw - w - pad)
        min_y = bounds.top() + pad
        max_y = max(min_y, bounds.top() + ph - h - pad)
        x = max(min_x, min(self.x(), max_x))
        y = max(min_y, min(self.y(), max_y))
        if (x, y, w, h) != (self.x(), self.y(), self.width(), self.height()):
            self.setGeometry(x, y, w, h)

    def _reset_header_drag(self) -> bool:
        moved = self._drag_offset is not None and self._drag_press_pos is None
        if self._drag_offset is not None:
            self.header.setCursor(Qt.CursorShape.OpenHandCursor)
        self._drag_offset = None
        self._drag_press_pos = None
        return moved

    def eventFilter(self, obj, event) -> bool:
        etype = event.type()
        header = getattr(self, "header", None)

        if header is not None and obj is header:
            if etype == QEvent.Type.MouseButtonDblClick and event.button() == Qt.MouseButton.LeftButton:
                self._reset_header_drag()
                self._hide_snap_preview()
                self._trigger_dock_back()
                return True
            if etype == QEvent.Type.MouseButtonPress and event.button() == Qt.MouseButton.LeftButton:
                self.raise_()
                self._stop_geometry_anim()
                self._drag_press_pos = event.globalPosition().toPoint()
                self._drag_offset = self._drag_press_pos - self.frameGeometry().topLeft()
                header.setCursor(Qt.CursorShape.ClosedHandCursor)
                return True
            if etype == QEvent.Type.MouseMove and self._drag_offset is not None:
                pos = event.globalPosition().toPoint()
                if self._drag_press_pos is not None:
                    if (pos - self._drag_press_pos).manhattanLength() < QApplication.startDragDistance():
                        return True
                    self._drag_press_pos = None
                self._drag_offset = self.move_for_drag(pos, self._drag_offset, preview_snap=True)
                return True
            if (
                etype == QEvent.Type.MouseButtonRelease
                and event.button() == Qt.MouseButton.LeftButton
                and self._drag_offset is not None
            ):
                offset = self._drag_offset
                if self._reset_header_drag():
                    self._finish_move(event.globalPosition().toPoint(), offset)
                return True
            if etype == QEvent.Type.UngrabMouse and self._reset_header_drag():
                self._finish_move(None)

        return super().eventFilter(obj, event)

    def _hit_resize_edges(self, pos: QPoint) -> int:
        if self._mini_mode or self._maximized:
            return 0
        m = _RESIZE_MARGIN
        r = self.rect()
        edges = 0
        if pos.x() <= m:
            edges |= 1  # left
        elif pos.x() >= r.width() - m:
            edges |= 2  # right
        if pos.y() <= m:
            edges |= 4  # top
        elif pos.y() >= r.height() - m:
            edges |= 8  # bottom
        return edges

    def _update_resize_cursor(self, edges: int) -> None:
        if edges in (1 | 4, 2 | 8):
            self.setCursor(Qt.CursorShape.SizeFDiagCursor)
        elif edges in (2 | 4, 1 | 8):
            self.setCursor(Qt.CursorShape.SizeBDiagCursor)
        elif edges in (1, 2):
            self.setCursor(Qt.CursorShape.SizeHorCursor)
        elif edges in (4, 8):
            self.setCursor(Qt.CursorShape.SizeVerCursor)
        else:
            self.unsetCursor()

    def mousePressEvent(self, event: QMouseEvent) -> None:
        self.raise_()
        if event.button() == Qt.MouseButton.LeftButton:
            edges = self._hit_resize_edges(event.position().toPoint())
            if edges:
                self._stop_geometry_anim()
                self._resize_edges = edges
                self._resize_start_geom = QRect(self.geometry())
                self._resize_start_global = event.globalPosition().toPoint()
                event.accept()
                return
        super().mousePressEvent(event)

    def mouseMoveEvent(self, event: QMouseEvent) -> None:
        if self._resize_edges and self._resize_start_geom is not None and self._resize_start_global is not None:
            delta = event.globalPosition().toPoint() - self._resize_start_global
            if not delta.isNull():
                self._unsnapped_size = None
            g = QRect(self._resize_start_geom)
            if self._resize_edges & 1:
                new_left = min(g.right() - self._min_w, g.left() + delta.x())
                g.setLeft(new_left)
            if self._resize_edges & 2:
                g.setWidth(max(self._min_w, g.width() + delta.x()))
            if self._resize_edges & 4:
                new_top = min(g.bottom() - self._min_h, g.top() + delta.y())
                g.setTop(new_top)
            if self._resize_edges & 8:
                g.setHeight(max(self._min_h, g.height() + delta.y()))
            self.setGeometry(g)
            self.clamp_to_screen()
            event.accept()
            return
        self._update_resize_cursor(self._hit_resize_edges(event.position().toPoint()))
        super().mouseMoveEvent(event)

    def mouseReleaseEvent(self, event: QMouseEvent) -> None:
        if self._resize_edges:
            self._resize_edges = 0
            self._resize_start_geom = None
            self._resize_start_global = None
            self.unsetCursor()
            self._notify_state_changed()
            event.accept()
            return
        super().mouseReleaseEvent(event)

    def closeEvent(self, event) -> None:
        # Preserve open PiP windows during app quit / update relaunch so workspace_state captures them.
        if getattr(self.app, "closing", False) or getattr(self.app, "_app_quitting", False):
            super().closeEvent(event)
            return
        if not self._closing_via_cleanup and self._content is not None:
            if not self._trigger_close_pip():
                event.ignore()
                return
        super().closeEvent(event)

    def cleanup_pip(self) -> None:
        self._closing_via_cleanup = True
        if self._snap_preview is not None:
            self._snap_preview.hide()
            self._snap_preview.deleteLater()
            self._snap_preview = None
        header = getattr(self, "header", None)
        if header is not None:
            try:
                header.removeEventFilter(self)
            except Exception:
                pass
        self.detach_content()
        self.hide()
        self.close()


# ----------------------------------------------------------------------
# Floating File Browser Tab View (for torn-out FileTabStrip tabs)
# ----------------------------------------------------------------------

def _format_compact_size(size: int) -> str:
    if size < 0:
        return "—"
    for unit in ("B", "KB", "MB", "GB", "TB"):
        if size < 1024 or unit == "TB":
            return f"{size:.0f} {unit}" if unit == "B" else f"{size:.1f} {unit}"
        size /= 1024.0
    return ""


class _FloatingFileTree(QTreeWidget):
    """QTreeWidget supporting file drag-out and drop-into a floating folder tab."""

    def __init__(self, view: "FloatingFileTabView", parent: QWidget | None = None):
        super().__init__(parent)
        self._view = view
        self.setAcceptDrops(True)
        self.setDragEnabled(True)
        self.setSelectionMode(QAbstractItemView.SelectionMode.ExtendedSelection)
        self.setRootIsDecorated(False)
        self.setUniformRowHeights(True)
        self.setAlternatingRowColors(False)
        self.setIndentation(0)
        self.setSortingEnabled(False)
        self.setHeaderLabels(["Name", "Size", "Modified"])
        hdr = self.header()
        hdr.setStretchLastSection(False)
        hdr.setSectionResizeMode(0, QHeaderView.ResizeMode.Stretch)
        hdr.setSectionResizeMode(1, QHeaderView.ResizeMode.ResizeToContents)
        hdr.setSectionResizeMode(2, QHeaderView.ResizeMode.ResizeToContents)

    def startDrag(self, _supported_actions) -> None:
        paths = self._view.selected_paths()
        if not paths:
            return
        mime = QMimeData()
        mime.setUrls([QUrl.fromLocalFile(str(p)) for p in paths])
        drag = QDrag(self)
        drag.setMimeData(mime)
        drag.exec(Qt.DropAction.CopyAction | Qt.DropAction.MoveAction, Qt.DropAction.MoveAction)

    @staticmethod
    def _extract_paths(mime_data) -> list[Path]:
        if not mime_data or not mime_data.hasUrls():
            return []
        out: list[Path] = []
        for url in mime_data.urls():
            if url.isLocalFile():
                p = Path(url.toLocalFile())
                if p.exists() or p.is_symlink():
                    out.append(p)
        return out

    def _drop_target_dir(self, pos: QPoint) -> Path:
        item = self.itemAt(pos)
        if item is not None:
            raw = item.data(0, Qt.ItemDataRole.UserRole)
            if isinstance(raw, str):
                p = Path(raw)
                if p.is_dir():
                    return p
        return self._view.current_path

    def dragEnterEvent(self, event) -> None:
        if self._extract_paths(event.mimeData()):
            event.acceptProposedAction()
        else:
            event.ignore()

    def dragMoveEvent(self, event) -> None:
        if self._extract_paths(event.mimeData()):
            is_copy = bool(event.modifiers() & Qt.KeyboardModifier.AltModifier)
            action = Qt.DropAction.CopyAction if is_copy else Qt.DropAction.MoveAction
            if event.possibleActions() & action:
                event.setDropAction(action)
                event.accept()
            else:
                event.acceptProposedAction()
        else:
            event.ignore()

    def dropEvent(self, event) -> None:
        paths = self._extract_paths(event.mimeData())
        if not paths:
            event.ignore()
            return
        dest = self._drop_target_dir(event.position().toPoint())
        mods = event.modifiers()
        app = self._view.app
        is_copy = app._should_copy_on_drop(paths, dest, mods) if hasattr(app, "_should_copy_on_drop") else bool(mods & Qt.KeyboardModifier.AltModifier)
        if not is_copy and all(p.parent == dest for p in paths):
            event.ignore()
            return
        event.acceptProposedAction()
        if hasattr(app, "transfer_files"):
            QTimer.singleShot(
                0,
                lambda s=list(paths), d=dest, m=not is_copy: (
                    app.transfer_files(s, d, move=m),
                    QTimer.singleShot(250, self._view.refresh),
                ),
            )


class FloatingFileTabView(QWidget):
    """Compact interactive folder browser hosted inside a FloatingPiPWindow."""

    _SORT_COLS = ("name", "size", "modified")
    _SORT_TITLES = ("Name", "Size", "Modified")

    def __init__(
        self,
        app,
        tab,
        *,
        on_meta_changed=None,
        sort_col: str = "name",
        sort_desc: bool = False,
        parent: QWidget | None = None,
    ):
        super().__init__(parent)
        self.setObjectName("FloatingFileTabView")
        self.app = app
        self.tab = tab
        self._on_meta_changed = on_meta_changed
        self._icon_provider = QFileIconProvider()
        self.current_path: Path = Path(tab.path)
        self.history: list[Path] = list(tab.history) if tab.history else [self.current_path]
        self.history_index: int = max(0, min(tab.history_index, len(self.history) - 1))
        self.sort_col: str = sort_col if sort_col in self._SORT_COLS else "name"
        self.sort_desc: bool = bool(sort_desc)
        self._all_entries: list[tuple[Path, bool, int, float]] = []
        self._pip_action_buttons: dict[str, QPushButton] = {}
        self._bar_icon_buttons: list[tuple[QPushButton, str]] = []

        root = QVBoxLayout(self)
        root.setContentsMargins(0, 0, 0, 0)
        root.setSpacing(0)

        bar = QFrame(self)
        bar.setObjectName("FloatingFileBar")
        b_row = QHBoxLayout(bar)
        b_row.setContentsMargins(6, 4, 6, 4)
        b_row.setSpacing(4)

        self.back_btn = self._make_icon_btn("back", "Back (⌘[)", self.go_back)
        self.fwd_btn = self._make_icon_btn("forward", "Forward (⌘])", self.go_forward)
        self.up_btn = self._make_icon_btn("up", "Enclosing Folder (⌘↑)", self.go_up)

        self.path_entry = QLineEdit(bar)
        self.path_entry.setObjectName("FloatingFilePath")
        self.path_entry.setMinimumWidth(64)
        self.path_entry.setText(str(self.current_path))
        self.path_entry.returnPressed.connect(self._navigate_from_path_entry)

        self.filter_input = CollapsibleFilterInput(
            bar,
            placeholder="Filter by name",
            tooltip="Filter by name (⌘F)",
            button_size=(24, 22),
            min_expanded_width=100,
            button_role="floating_file_btn",
            line_edit_object_name="FloatingFileFilter",
            icon_size=13,
        )
        self.filter_input.setText(tab.filter_text or "")
        self.filter_input.textChanged.connect(self._on_filter_changed)
        self.filter_input.expandedChanged.connect(self._on_filter_expanded_changed)

        self.refresh_btn = self._make_icon_btn("refresh", "Refresh (⌘R)", self.refresh)
        self.menu_btn = self._make_icon_btn("menu", "File Browser actions & menus", self._open_toolbar_menu)

        for w in (self.back_btn, self.fwd_btn, self.up_btn):
            b_row.addWidget(w)
        b_row.addWidget(self.path_entry, 1)
        b_row.addWidget(self.filter_input, 0)
        b_row.addWidget(self.refresh_btn)
        b_row.addWidget(self.menu_btn)
        self._bar_layout = b_row
        root.addWidget(bar)

        self.tree = _FloatingFileTree(self, self)
        self.tree.setObjectName("FloatingFileTree")
        self.tree.setContextMenuPolicy(Qt.ContextMenuPolicy.CustomContextMenu)
        self.tree.header().setSectionsClickable(True)
        self.tree.header().sectionClicked.connect(self._on_header_clicked)
        self.tree.itemDoubleClicked.connect(self._on_item_double_clicked)
        self.tree.itemSelectionChanged.connect(self._on_selection_changed)
        self.tree.customContextMenuRequested.connect(self._show_context_menu)
        root.addWidget(self.tree, 1)

        self.status_lbl = QLabel("", self)
        self.status_lbl.setObjectName("FloatingFileStatus")
        self.status_lbl.setContentsMargins(8, 3, 8, 4)
        root.addWidget(self.status_lbl)

        # Keyboard shortcuts scoped to this floating File Explorer window
        self._bind_shortcut("Ctrl+F", lambda: self.filter_input.expand(focus=True))
        self._bind_shortcut("Ctrl+R", self.refresh)
        self._bind_shortcut("Ctrl+[", self.go_back)
        self._bind_shortcut("Ctrl+]", self.go_forward)
        self._bind_shortcut("Ctrl+Up", self.go_up)
        self._bind_shortcut("Ctrl+Backspace", self.trash_selected)

        esc_path = QShortcut(QKeySequence(Qt.Key.Key_Escape), self.path_entry)
        esc_path.setContext(Qt.ShortcutContext.WidgetShortcut)
        esc_path.activated.connect(self._restore_path_entry)

        esc_filter = QShortcut(QKeySequence(Qt.Key.Key_Escape), self.filter_input.line_edit)
        esc_filter.setContext(Qt.ShortcutContext.WidgetShortcut)
        esc_filter.activated.connect(self._clear_filter)

        self.apply_theme()
        self._update_column_headings()
        self.refresh()

    def _bind_shortcut(self, seq: str, slot) -> None:
        sc = QShortcut(QKeySequence(seq), self)
        sc.setContext(Qt.ShortcutContext.WidgetWithChildrenShortcut)
        sc.activated.connect(slot)

    def _make_icon_btn(self, icon_name: str, tooltip: str, slot) -> QPushButton:
        btn = QPushButton("", self)
        btn.setProperty("role", "floating_file_btn")
        btn.setToolTip(tooltip)
        btn.setAccessibleName(tooltip)
        btn.setCursor(Qt.CursorShape.PointingHandCursor)
        btn.setFixedSize(24, 22)
        btn.setIconSize(QSize(13, 13))
        btn.clicked.connect(slot)
        self._bar_icon_buttons.append((btn, icon_name))
        return btn

    def attach_pip_header_controls(self, pip_win: FloatingPiPWindow) -> None:
        """Expose File Browser toolbar actions and menus inside the PiP window's ⋯ controls."""
        self._pip_action_buttons["choose"] = pip_win.add_extra_icon_control(
            "folder_choose", "Choose folder…", self.choose_folder
        )
        self._pip_action_buttons["trash"] = pip_win.add_extra_icon_control(
            "trash", "Move selected items to Trash (⌘⌫)", self.trash_selected, danger=True
        )
        self._pip_action_buttons["delete"] = pip_win.add_extra_icon_control(
            "close", "Delete selected items permanently", self.permanently_delete_selected, danger=True
        )
        self._pip_action_buttons["reveal"] = pip_win.add_extra_icon_control(
            "finder", "Reveal in Finder", self.reveal_selected_or_current
        )
        if getattr(self.app, "browser_button", None) is not None and self.app.browser_button.isVisible():
            self._pip_action_buttons["browser"] = pip_win.add_extra_icon_control(
                "browser", "Toggle Web Browser (⌘B)", self.app.toggle_web_browser
            )
        self._pip_action_buttons["ai"] = pip_win.add_extra_icon_control(
            "ai", "Toggle AI Assistant (⌘J)", self.app.toggle_ai_chat
        )
        if getattr(self.app, "notifications", None) is not None:
            btn = pip_win.add_extra_icon_control(
                "bell",
                "Notifications",
                lambda: self.app.notifications.toggle_popover(self._pip_action_buttons["notifications"]),
            )
            self._pip_action_buttons["notifications"] = btn
        menu_btn = pip_win.add_extra_icon_control(
            "menu",
            "File Browser Menu (File, Scan, Project, View)",
            lambda: self._show_explorer_menu(self._pip_action_buttons["menu"]),
        )
        self._pip_action_buttons["menu"] = menu_btn
        self._sync_action_states()

    def _sync_action_states(self) -> None:
        has_sel = bool(self.selected_paths())
        for key in ("trash", "delete"):
            btn = self._pip_action_buttons.get(key)
            if btn is not None:
                try:
                    btn.setEnabled(has_sel)
                except RuntimeError:
                    pass

    def _on_filter_expanded_changed(self, expanded: bool) -> None:
        if hasattr(self, "_bar_layout"):
            self._bar_layout.setStretchFactor(self.filter_input, 1 if expanded else 0)
            self._bar_layout.setStretchFactor(self.path_entry, 1)

    def _on_filter_changed(self, _text: str = "") -> None:
        self._render_entries()
        self.sync_to_tab()
        if hasattr(self.app, "schedule_pip_workspace_save"):
            self.app.schedule_pip_workspace_save()

    def _clear_filter(self) -> None:
        self.filter_input.clear()
        self.tree.setFocus()
        self.filter_input.collapse_if_unused()

    def _restore_path_entry(self) -> None:
        self.path_entry.setText(str(self.current_path))
        self.tree.setFocus()

    def _navigate_from_path_entry(self) -> None:
        raw = self.path_entry.text().strip()
        if not raw:
            self._restore_path_entry()
            return
        candidate = Path(os.path.expanduser(raw))
        if not candidate.is_absolute():
            candidate = self.current_path / candidate
        if candidate.is_dir():
            self.navigate(candidate)
        else:
            self._restore_path_entry()
        self.tree.setFocus()

    def choose_folder(self) -> None:
        selected = QFileDialog.getExistingDirectory(self.window(), "Choose Folder", str(self.current_path))
        if selected:
            self.navigate(Path(selected))

    def trash_selected(self) -> None:
        paths = self.selected_paths()
        if not paths:
            return
        if hasattr(self.app, "trash_paths"):
            self.app.trash_paths(paths, confirm=True, parent=self.window())
            QTimer.singleShot(250, self.refresh)

    def permanently_delete_selected(self) -> None:
        paths = self.selected_paths()
        if not paths:
            return
        if hasattr(self.app, "permanently_delete_paths"):
            self.app.permanently_delete_paths(
                paths,
                parent=self.window(),
                on_done=self.refresh,
            )

    def reveal_selected_or_current(self) -> None:
        paths = self.selected_paths()
        if hasattr(self.app, "reveal_paths"):
            self.app.reveal_paths(paths if paths else self.current_path)

    def _open_toolbar_menu(self) -> None:
        self._show_explorer_menu(self.menu_btn)

    def _show_explorer_menu(self, anchor_btn: QPushButton) -> None:
        menu = QMenu(self)
        sel = self.selected_paths()

        # Quick File Browser toolbar actions
        menu.addAction("Choose Folder…", self.choose_folder)
        menu.addAction("Refresh", self.refresh)
        menu.addAction("Filter by Name…", lambda: self.filter_input.expand(focus=True))
        menu.addSeparator()

        act_trash = menu.addAction("Move to Trash", self.trash_selected)
        act_trash.setEnabled(bool(sel))
        act_del = menu.addAction("Delete Permanently…", self.permanently_delete_selected)
        act_del.setEnabled(bool(sel))
        menu.addAction("Reveal in Finder", self.reveal_selected_or_current)
        menu.addAction("Open Terminal Here", lambda p=self.current_path: self.app.open_in_terminal(p))
        menu.addSeparator()

        # Panels / Tools
        tools_menu = menu.addMenu("Workspace Panels")
        if getattr(self.app, "browser_button", None) is not None and self.app.browser_button.isVisible():
            tools_menu.addAction("Toggle Web Browser", self.app.toggle_web_browser)
        tools_menu.addAction("Toggle AI Assistant", self.app.toggle_ai_chat)
        if hasattr(self.app, "toggle_terminal_drawer"):
            tools_menu.addAction("Toggle Terminal Drawer", self.app.toggle_terminal_drawer)
        if hasattr(self.app, "toggle_preview"):
            tools_menu.addAction("Toggle Preview", self.app.toggle_preview)
        if getattr(self.app, "notifications", None) is not None:
            tools_menu.addAction(
                "Notifications",
                lambda: self.app.notifications.toggle_popover(anchor_btn),
            )

        # File menu actions
        file_menu = menu.addMenu("File")
        file_menu.addAction("Open Folder in Main Window", lambda p=self.current_path: (self.app.navigate(p), self.app.raise_()))
        if hasattr(self.app, "new_file_tab"):
            file_menu.addAction("Open Folder in New Main Tab", lambda p=self.current_path: (self.app.new_file_tab(p, switch=True), self.app.raise_()))
        if hasattr(self.app, "reopen_closed_file_tab") and getattr(self.app, "_closed_file_tabs", None):
            file_menu.addAction("Reopen Closed Tab", self.app.reopen_closed_file_tab)

        # View / Sort submenu
        view_menu = menu.addMenu("View & Sort")
        for key, label in zip(self._SORT_COLS, self._SORT_TITLES):
            mark = (" ▾" if self.sort_desc else " ▴") if self.sort_col == key else ""
            view_menu.addAction(f"Sort by {label}{mark}", lambda k=key: self.sort_by(k))
        if hasattr(self.app, "toggle_hidden"):
            view_menu.addSeparator()
            shown_lbl = "Hide Hidden Files" if getattr(self.app, "show_hidden", False) else "Show Hidden Files"
            view_menu.addAction(shown_lbl, lambda: (self.app.toggle_hidden(), self.refresh()))

        # Project menu
        if hasattr(self.app, "populate_project_menu"):
            proj_menu = menu.addMenu("Project")
            self.app.populate_project_menu(proj_menu)

        # Scan / Settings submenu
        scan_menu = menu.addMenu("Scan & Settings")
        if hasattr(self.app, "show_scan_settings"):
            scan_menu.addAction("Settings…", self.app.show_scan_settings)
        if hasattr(self.app, "show_agent_profile_settings"):
            scan_menu.addAction("Agent Profile…", self.app.show_agent_profile_settings)
        if hasattr(self.app, "relaunch_app"):
            scan_menu.addSeparator()
            scan_menu.addAction("Relaunch File Cleaner", self.app.relaunch_app)

        pos = anchor_btn.mapToGlobal(QPoint(0, anchor_btn.height()))
        menu.exec(pos)

    def apply_theme(self) -> None:
        c = self.app.colors
        self.setStyleSheet(f"""
            #FloatingFileTabView {{
                background: {c["surface"]};
            }}
            #FloatingFileBar {{
                background: {c["heading"]};
                border-bottom: 1px solid {c["line"]};
            }}
            QPushButton[role="floating_file_btn"] {{
                background: transparent;
                color: {c["text"]};
                border: 1px solid transparent;
                border-radius: 5px;
                font-size: 13px;
                font-weight: 600;
                padding: 0px;
            }}
            QPushButton[role="floating_file_btn"]:hover {{
                background: {c["button_hover"]};
            }}
            QPushButton[role="floating_file_btn"]:disabled {{
                color: {c["button_disabled_text"]};
            }}
            #FloatingFilePath, #FloatingFileFilter {{
                background: {c["window"]};
                color: {c["text"]};
                border: 1px solid {c["line"]};
                border-radius: 6px;
                padding: 2px 7px;
                font-size: 11px;
            }}
            #FloatingFileTree {{
                background: {c["surface"]};
                color: {c["text"]};
                border: none;
                font-size: 12px;
                outline: none;
            }}
            #FloatingFileTree::item {{
                padding: 3px 4px;
            }}
            #FloatingFileTree::item:selected {{
                background: {c["sidebar_active"]};
                color: {c["sidebar_active_text"]};
            }}
            #FloatingFileTree QHeaderView::section {{
                background: {c["heading"]};
                color: {c["muted"]};
                border: none;
                border-bottom: 1px solid {c["line"]};
                padding: 3px 6px;
                font-size: 11px;
                font-weight: 600;
            }}
            #FloatingFileStatus {{
                background: {c["heading"]};
                color: {c["muted"]};
                border-top: 1px solid {c["line"]};
                font-size: 10px;
            }}
        """)
        for btn, icon_name in self._bar_icon_buttons:
            try:
                btn.setIcon(make_ui_icon(icon_name, c["text"], size=13))
            except RuntimeError:
                pass
        self.filter_input.refresh_icon(c["text"], c["muted"])

    def sync_to_tab(self):
        self.tab.path = self.current_path
        self.tab.history = list(self.history)
        self.tab.history_index = self.history_index
        self.tab.filter_text = self.filter_input.text()
        self.tab.selected_names = [p.name for p in self.selected_paths()]
        return self.tab

    def navigate(self, path: Path, *, record_history: bool = True) -> None:
        target = Path(os.path.abspath(path))
        if not target.is_dir():
            return
        self.current_path = target
        if record_history:
            self.history = self.history[: self.history_index + 1]
            if not self.history or self.history[-1] != target:
                self.history.append(target)
                self.history_index = len(self.history) - 1
        self.path_entry.setText(str(self.current_path))
        self.filter_input.clear()
        self.refresh()
        self.sync_to_tab()
        if callable(self._on_meta_changed):
            self._on_meta_changed(self)
        if hasattr(self.app, "schedule_pip_workspace_save"):
            self.app.schedule_pip_workspace_save()

    def go_back(self) -> None:
        if self.history_index > 0:
            self.history_index -= 1
            self.navigate(self.history[self.history_index], record_history=False)

    def go_forward(self) -> None:
        if self.history_index < len(self.history) - 1:
            self.history_index += 1
            self.navigate(self.history[self.history_index], record_history=False)

    def go_up(self) -> None:
        parent = self.current_path.parent
        if parent != self.current_path and parent.is_dir():
            self.navigate(parent)

    def _on_header_clicked(self, logical_index: int) -> None:
        if 0 <= logical_index < len(self._SORT_COLS):
            self.sort_by(self._SORT_COLS[logical_index])

    def sort_by(self, col_key: str) -> None:
        if col_key not in self._SORT_COLS:
            return
        if col_key == self.sort_col:
            self.sort_desc = not self.sort_desc
        else:
            self.sort_col = col_key
            self.sort_desc = col_key in {"size", "modified"}
        self._update_column_headings()
        self._sort_entries()
        self._render_entries()
        if hasattr(self.app, "schedule_pip_workspace_save"):
            self.app.schedule_pip_workspace_save()

    def _update_column_headings(self) -> None:
        labels = []
        for key, title in zip(self._SORT_COLS, self._SORT_TITLES):
            ind = (" ▾" if self.sort_desc else " ▴") if key == self.sort_col else ""
            labels.append(title + ind)
        self.tree.setHeaderLabels(labels)

    def _sort_entries(self) -> None:
        if self.sort_col == "name":
            self._all_entries.sort(key=lambda e: (not e[1], e[0].name.lower()), reverse=self.sort_desc)
            if self.sort_desc:
                self._all_entries.sort(key=lambda e: (not e[1],), reverse=False)
                # Keep folders first while reversing name order within folders and files
                folders = sorted((e for e in self._all_entries if e[1]), key=lambda e: e[0].name.lower(), reverse=True)
                files = sorted((e for e in self._all_entries if not e[1]), key=lambda e: e[0].name.lower(), reverse=True)
                self._all_entries = folders + files
        elif self.sort_col == "size":
            self._all_entries.sort(key=lambda e: (e[2], e[0].name.lower()), reverse=self.sort_desc)
        elif self.sort_col == "modified":
            self._all_entries.sort(key=lambda e: (e[3], e[0].name.lower()), reverse=self.sort_desc)

    def refresh(self) -> None:
        self.back_btn.setEnabled(self.history_index > 0)
        self.fwd_btn.setEnabled(self.history_index < len(self.history) - 1)
        self.up_btn.setEnabled(self.current_path.parent != self.current_path)
        self.path_entry.setText(str(self.current_path))
        show_hidden = bool(getattr(self.app, "show_hidden", False))
        entries: list[tuple[Path, bool, int, float]] = []
        try:
            with os.scandir(self.current_path) as it:
                for entry in it:
                    name = entry.name
                    if not show_hidden and name.startswith("."):
                        continue
                    try:
                        is_dir = entry.is_dir(follow_symlinks=False)
                        st = entry.stat(follow_symlinks=False)
                        size = -1 if is_dir else st.st_size
                        mtime = st.st_mtime
                    except OSError:
                        is_dir = False
                        size = -1
                        mtime = 0.0
                    entries.append((Path(entry.path), is_dir, size, mtime))
        except OSError:
            entries = []
        self._all_entries = entries
        self._sort_entries()
        self._render_entries()

    def _render_entries(self) -> None:
        needle = self.filter_input.text().strip().lower()
        self.tree.clear()
        shown = 0
        folder_icon = self._icon_provider.icon(QFileIconProvider.IconType.Folder)
        file_icon = self._icon_provider.icon(QFileIconProvider.IconType.File)
        for path, is_dir, size, mtime in self._all_entries:
            if needle and needle not in path.name.lower():
                continue
            date_str = datetime.fromtimestamp(mtime).strftime("%Y-%m-%d %H:%M") if mtime > 0 else ""
            item = QTreeWidgetItem([path.name, "—" if is_dir else _format_compact_size(size), date_str])
            item.setData(0, Qt.ItemDataRole.UserRole, str(path))
            item.setIcon(0, folder_icon if is_dir else file_icon)
            item.setTextAlignment(1, Qt.AlignmentFlag.AlignRight | Qt.AlignmentFlag.AlignVCenter)
            self.tree.addTopLevelItem(item)
            shown += 1
        total = len(self._all_entries)
        pretty = str(self.current_path).replace(str(Path.home()), "~", 1)
        count_txt = f"{shown}/{total} items" if needle else f"{total} items"
        self.status_lbl.setText(f"{count_txt} · {pretty}")
        self.status_lbl.setToolTip(str(self.current_path))
        self._sync_action_states()

    def selected_paths(self) -> list[Path]:
        out: list[Path] = []
        for item in self.tree.selectedItems():
            raw = item.data(0, Qt.ItemDataRole.UserRole)
            if isinstance(raw, str):
                out.append(Path(raw))
        return out

    def _on_selection_changed(self) -> None:
        self._sync_action_states()
        paths = self.selected_paths()
        if len(paths) == 1 and hasattr(self.app, "is_preview_active") and self.app.is_preview_active():
            if self.app.preview_panel is not None:
                self.app.preview_panel.preview_item(paths[0])

    def _on_item_double_clicked(self, item: QTreeWidgetItem, _col: int) -> None:
        raw = item.data(0, Qt.ItemDataRole.UserRole)
        if not isinstance(raw, str):
            return
        p = Path(raw)
        if p.is_dir():
            self.navigate(p)
        elif hasattr(self.app, "preview_panel") and self.app.preview_panel is not None:
            if hasattr(self.app, "show_preview_panel"):
                self.app.show_preview_panel()
            self.app.preview_panel.preview_item(p)

    def _show_context_menu(self, pos: QPoint) -> None:
        row = self.tree.itemAt(pos)
        if row is not None and not row.isSelected():
            self.tree.clearSelection()
            row.setSelected(True)
        paths = self.selected_paths()
        menu = QMenu(self)
        if len(paths) == 1:
            p = paths[0]
            if p.is_dir():
                menu.addAction("Open Folder Here", lambda target=p: self.navigate(target))
                menu.addAction("Open in Main Window", lambda target=p: self.app.navigate(target))
            else:
                menu.addAction("Preview", lambda target=p: (self.app.show_preview_panel(), self.app.preview_panel.preview_item(target)))
                self.app.add_extract_archive_action(menu, p)
            menu.addAction("Reveal in Finder", lambda target=p: self.app.reveal_paths(target))
            if p.is_dir():
                menu.addAction("Open Terminal Here", lambda target=p: self.app.open_in_terminal(target))
            menu.addAction("Rename…", lambda target=p: self.app.rename_path(target, dialog_parent=self))
            menu.addSeparator()
        if paths:
            menu.addAction("Move to Trash", self.trash_selected)
            menu.addAction("Delete Permanently…", self.permanently_delete_selected)
            menu.addSeparator()
        menu.addAction("New Folder…", lambda p=self.current_path: self.app.create_new_folder(p, dialog_parent=self))
        menu.addAction("Open Folder in Main Window", lambda p=self.current_path: self.app.navigate(p))
        menu.addAction("Reveal Current Folder in Finder", lambda p=self.current_path: self.app.reveal_paths(p))
        menu.addAction("Open Terminal Here", lambda p=self.current_path: self.app.open_in_terminal(p))
        menu.addSeparator()
        menu.addAction("Refresh", self.refresh)
        menu.exec(self.tree.viewport().mapToGlobal(pos))
