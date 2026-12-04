"""Reusable animated shimmer skeleton components for File Cleaner.

Provides lightweight, theme-aware loading placeholders driven by a single shared
animation clock that pauses automatically when no animated skeleton widgets are visible.

Usage:
    from skeleton import SkeletonBlock, SkeletonTile, SkeletonListPlaceholder

    block = SkeletonBlock(app=app, radius=6)
    tile = SkeletonTile(variant="media", app=app)
    rows = SkeletonListPlaceholder(rows=6, app=app)
"""

from time import monotonic
import weakref

from PySide6.QtCore import QObject, QRectF, Qt, QTimer
from PySide6.QtGui import QColor, QFont, QLinearGradient, QPainter, QPainterPath
from PySide6.QtWidgets import QFrame, QHBoxLayout, QSizePolicy, QVBoxLayout, QWidget


class _SkeletonClock(QObject):
    """Single shared animation clock for all animated Skeleton widgets across the app."""

    INTERVAL_MS = 33       # ~30 FPS shimmer
    CYCLE_SECONDS = 1.35   # full sweep duration

    def __init__(self):
        super().__init__()
        self._widgets: weakref.WeakSet[QWidget] = weakref.WeakSet()
        self._phase = 0.0
        self._started_at = monotonic()
        self._timer = QTimer(self)
        self._timer.setInterval(self.INTERVAL_MS)
        self._timer.timeout.connect(self._tick)

    @property
    def phase(self) -> float:
        return self._phase

    def register(self, widget: QWidget):
        self._widgets.add(widget)
        if not self._timer.isActive():
            self._started_at = monotonic()
            self._timer.start()

    def unregister(self, widget: QWidget):
        self._widgets.discard(widget)
        if not self._widgets and self._timer.isActive():
            self._timer.stop()

    def _tick(self):
        elapsed = monotonic() - self._started_at
        self._phase = (elapsed % self.CYCLE_SECONDS) / self.CYCLE_SECONDS
        any_visible = False
        for widget in list(self._widgets):
            try:
                if widget.isVisible() and not widget.visibleRegion().isEmpty():
                    any_visible = True
                    widget.update()
            except RuntimeError:
                self._widgets.discard(widget)
        if not any_visible and not self._widgets:
            self._timer.stop()


_SHARED_CLOCK: _SkeletonClock | None = None


def _clock() -> _SkeletonClock:
    global _SHARED_CLOCK
    if _SHARED_CLOCK is None:
        _SHARED_CLOCK = _SkeletonClock()
    return _SHARED_CLOCK


def _skeleton_palette(app=None, dark_mode: bool | None = None) -> tuple[QColor, QColor, QColor]:
    """Return (base_color, highlight_color, border_color) for the active theme."""
    is_dark = bool(getattr(app, "dark_mode", False)) if dark_mode is None else bool(dark_mode)
    if is_dark:
        return (
            QColor("#2F323D"),
            QColor("#3E4352"),
            QColor("#3A3C47"),
        )
    return (
        QColor("#E5E7EE"),
        QColor("#F4F5F9"),
        QColor("#DCDFE7"),
    )


def _fill_skeleton_rect(
    painter: QPainter,
    rect: QRectF,
    radius: float,
    base: QColor,
    highlight: QColor,
    phase: float,
    animated: bool,
):
    if rect.width() <= 1.0 or rect.height() <= 1.0:
        return
    r = min(radius, rect.width() / 2.0, rect.height() / 2.0)
    path = QPainterPath()
    path.addRoundedRect(rect, r, r)
    if not animated:
        painter.fillPath(path, base)
        return
    w = float(rect.width())
    center = rect.left() + (-0.6 + phase * 2.2) * w
    band = max(48.0, w * 0.55)
    grad = QLinearGradient(center - band, rect.top(), center + band, rect.top() + float(rect.height()) * 0.25)
    grad.setColorAt(0.0, base)
    grad.setColorAt(0.5, highlight)
    grad.setColorAt(1.0, base)
    painter.fillPath(path, grad)


class SkeletonBlock(QWidget):
    """Reusable rounded-rectangle shimmer block."""

    def __init__(
        self,
        parent: QWidget | None = None,
        *,
        app=None,
        dark_mode: bool | None = None,
        radius: float = 6.0,
        fixed_height: int | None = None,
        fixed_width: int | None = None,
        animated: bool = True,
    ):
        super().__init__(parent)
        self.app = app
        self._dark_mode = dark_mode
        self._radius = float(radius)
        self._animated = bool(animated)
        self.setAttribute(Qt.WidgetAttribute.WA_TransparentForMouseEvents, True)
        self.setSizePolicy(QSizePolicy.Policy.Expanding, QSizePolicy.Policy.Expanding)
        if fixed_height is not None:
            self.setFixedHeight(fixed_height)
            self.setSizePolicy(QSizePolicy.Policy.Expanding, QSizePolicy.Policy.Fixed)
        if fixed_width is not None:
            self.setFixedWidth(fixed_width)
            self.setSizePolicy(
                QSizePolicy.Policy.Fixed,
                QSizePolicy.Policy.Fixed if fixed_height is not None else QSizePolicy.Policy.Expanding,
            )

    def set_dark_mode(self, dark_mode: bool | None):
        self._dark_mode = dark_mode
        self.update()

    def set_animated(self, animated: bool):
        animated = bool(animated)
        if animated == self._animated:
            return
        self._animated = animated
        if animated and self.isVisible():
            _clock().register(self)
        else:
            _clock().unregister(self)
        self.update()

    def showEvent(self, event):
        super().showEvent(event)
        if self._animated:
            _clock().register(self)

    def hideEvent(self, event):
        _clock().unregister(self)
        super().hideEvent(event)

    def paintEvent(self, _event):
        rect = self.rect()
        if rect.width() <= 1 or rect.height() <= 1:
            return
        base, highlight, _border = _skeleton_palette(self.app, self._dark_mode)
        phase = _clock().phase if self._animated else 0.0

        painter = QPainter(self)
        painter.setRenderHint(QPainter.RenderHint.Antialiasing)
        painter.setPen(Qt.PenStyle.NoPen)
        _fill_skeleton_rect(painter, QRectF(rect), self._radius, base, highlight, phase, self._animated)
        painter.end()


class SkeletonTile(QFrame):
    """Lightweight single-widget card/tile skeleton (zero child widgets).

    Variants: media, image, text, folder, 3d, generic.
    When animated=False, consumes zero timer/CPU overhead until activated.
    """

    def __init__(
        self,
        variant: str = "generic",
        *,
        app=None,
        dark_mode: bool | None = None,
        animated: bool = True,
        hint: str = "",
        parent: QWidget | None = None,
    ):
        super().__init__(parent)
        self.app = app
        self._dark_mode = dark_mode
        self.variant = variant
        self._animated = bool(animated)
        self._hint = hint
        self.setObjectName("SkeletonTile")
        self.setAttribute(Qt.WidgetAttribute.WA_TransparentForMouseEvents, True)
        self.setSizePolicy(QSizePolicy.Policy.Expanding, QSizePolicy.Policy.Expanding)

    def set_variant(self, variant: str):
        if variant != self.variant:
            self.variant = variant
            self.update()

    def set_animated(self, animated: bool):
        animated = bool(animated)
        if animated == self._animated:
            return
        self._animated = animated
        if animated and self.isVisible():
            _clock().register(self)
        else:
            _clock().unregister(self)
        self.update()

    def set_hint(self, hint: str):
        if hint != self._hint:
            self._hint = hint
            self.update()

    def showEvent(self, event):
        super().showEvent(event)
        if self._animated:
            _clock().register(self)

    def hideEvent(self, event):
        _clock().unregister(self)
        super().hideEvent(event)

    def paintEvent(self, _event):
        rect = self.rect()
        w = float(rect.width())
        h = float(rect.height())
        if w <= 2.0 or h <= 2.0:
            return

        base, highlight, border = _skeleton_palette(self.app, self._dark_mode)
        is_dark = bool(getattr(self.app, "dark_mode", False)) if self._dark_mode is None else bool(self._dark_mode)
        phase = _clock().phase if self._animated else 0.0

        painter = QPainter(self)
        painter.setRenderHint(QPainter.RenderHint.Antialiasing)

        if self.variant in ("text", "folder"):
            bg = QColor("#26272E" if is_dark else "#FFFFFF")
            painter.setBrush(bg)
            painter.setPen(border)
            painter.drawRoundedRect(QRectF(rect).adjusted(0.5, 0.5, -0.5, -0.5), 7.0, 7.0)

        painter.setPen(Qt.PenStyle.NoPen)

        if self.variant == "text":
            pad_x, pad_y = 8.0, 9.0
            avail_w = max(8.0, w - pad_x * 2.0)
            y = pad_y
            for frac in (0.90, 0.70, 1.00, 0.80, 0.50):
                if y + 8.0 > h - pad_y:
                    break
                _fill_skeleton_rect(
                    painter, QRectF(pad_x, y, avail_w * frac, 8.0), 3.5, base, highlight, phase, self._animated
                )
                y += 14.0
        elif self.variant == "folder":
            block_h = 30.0 + 7.0 + 10.0 + 5.0 + 8.0
            top = max(6.0, (h - block_h) / 2.0)
            icon_w = min(38.0, max(16.0, w - 16.0))
            _fill_skeleton_rect(
                painter, QRectF((w - icon_w) / 2.0, top, icon_w, 30.0), 7.0, base, highlight, phase, self._animated
            )
            title_w = max(12.0, w - 32.0)
            _fill_skeleton_rect(
                painter, QRectF((w - title_w) / 2.0, top + 37.0, title_w, 10.0), 4.0, base, highlight, phase, self._animated
            )
            meta_w = max(10.0, w - 52.0)
            _fill_skeleton_rect(
                painter, QRectF((w - meta_w) / 2.0, top + 52.0, meta_w, 8.0), 3.5, base, highlight, phase, self._animated
            )
        elif self.variant == "media":
            bar_h = min(22.0, max(14.0, h * 0.22))
            gap = 3.0
            main_h = max(4.0, h - bar_h - gap)
            _fill_skeleton_rect(
                painter, QRectF(0.0, 0.0, w, main_h), 6.0, base, highlight, phase, self._animated
            )
            btn_w = max(4.0, (w - 4.0) / 2.0)
            y = main_h + gap
            _fill_skeleton_rect(painter, QRectF(0.0, y, btn_w, bar_h), 5.0, base, highlight, phase, self._animated)
            _fill_skeleton_rect(painter, QRectF(btn_w + 4.0, y, btn_w, bar_h), 5.0, base, highlight, phase, self._animated)
        elif self.variant in ("image", "3d"):
            _fill_skeleton_rect(
                painter, QRectF(0.0, 0.0, w, h), 6.0, base, highlight, phase, self._animated
            )
        else:
            pad = 6.0
            inner_w = max(4.0, w - pad * 2.0)
            main_h = max(4.0, h - pad * 2.0 - 13.0)
            _fill_skeleton_rect(
                painter, QRectF(pad, pad, inner_w, main_h), 6.0, base, highlight, phase, self._animated
            )
            _fill_skeleton_rect(
                painter, QRectF(pad, pad + main_h + 5.0, inner_w * 0.72, 8.0), 3.5, base, highlight, phase, self._animated
            )

        if self._hint and w >= 72.0 and h >= 44.0:
            fg = QColor("#A6ACBC" if is_dark else "#5E6472")
            painter.setPen(fg)
            font = QFont()
            font.setPointSize(10)
            painter.setFont(font)
            painter.drawText(
                QRectF(6.0, 6.0, w - 12.0, h - 12.0),
                Qt.AlignmentFlag.AlignCenter | Qt.TextFlag.TextWordWrap,
                self._hint,
            )

        painter.end()


class SkeletonListPlaceholder(QWidget):
    """Reusable multi-row skeleton placeholder for lists, tables, and sidebars."""

    def __init__(
        self,
        rows: int = 6,
        *,
        app=None,
        dark_mode: bool | None = None,
        parent: QWidget | None = None,
    ):
        super().__init__(parent)
        layout = QVBoxLayout(self)
        layout.setContentsMargins(10, 10, 10, 10)
        layout.setSpacing(8)
        widths = (7, 5, 8, 6, 7, 4)
        for idx in range(max(1, rows)):
            row = QHBoxLayout()
            row.setContentsMargins(0, 0, 0, 0)
            row.setSpacing(8)
            row.addWidget(
                SkeletonBlock(self, app=app, dark_mode=dark_mode, radius=4.0, fixed_width=18, fixed_height=18)
            )
            w = widths[idx % len(widths)]
            row.addWidget(
                SkeletonBlock(self, app=app, dark_mode=dark_mode, radius=4.0, fixed_height=12),
                w,
            )
            row.addStretch(10 - w)
            row.addWidget(
                SkeletonBlock(self, app=app, dark_mode=dark_mode, radius=4.0, fixed_width=54, fixed_height=12)
            )
            layout.addLayout(row)
        layout.addStretch(1)
