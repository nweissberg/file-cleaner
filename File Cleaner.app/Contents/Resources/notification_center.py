"""macOS-grade Notification System & Notification Center for File Cleaner.

Replaces QtWebEngine's basic text-only DefaultNotificationPresenter with rich,
frosted-glass floating macOS-style banners and an in-app Notification Center
history popover supporting:
- Large hero preview images (Web Notification `image`, local image previews, data URIs)
- Rounded squircle avatars + corner site/app badge cutouts
- Interactive action buttons + hover Close (`×`) & `Options ▾` menus
- Swipe-right to dismiss, hover pause, click-to-focus tab/app, tag replacement
- Native macOS sound effects (NSSound), Do Not Disturb, per-site Mute/Snooze
- Stacking up to 4 banners with floating Clear All pill & persistent preferences
"""

from __future__ import annotations

import base64
from collections import OrderedDict
from dataclasses import dataclass, field
import os
from pathlib import Path
import sys
import time
from typing import Callable
from urllib.parse import urlparse
import uuid

from PySide6.QtCore import (
    QEasingCurve,
    QEvent,
    QObject,
    QParallelAnimationGroup,
    QPoint,
    QPointF,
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
    QFont,
    QFontMetrics,
    QGuiApplication,
    QIcon,
    QImage,
    QImageReader,
    QLinearGradient,
    QPainter,
    QPainterPath,
    QPen,
    QPixmap,
    QRegion,
)
from PySide6.QtNetwork import QNetworkAccessManager, QNetworkReply, QNetworkRequest
from PySide6.QtWidgets import (
    QApplication,
    QFileIconProvider,
    QFrame,
    QGraphicsOpacityEffect,
    QHBoxLayout,
    QLabel,
    QMenu,
    QPushButton,
    QScrollArea,
    QSizePolicy,
    QToolButton,
    QVBoxLayout,
    QWidget,
)

from scan_cache import APP_ID, read_json, write_json
from ui_widgets import make_ui_icon


# Injected into Chromium pages at DocumentCreation to capture rich Web Notification
# fields (image, badge, icon, actions, silent, requireInteraction, tag, dir) that
# QtWebEngine's QWebEngineNotification wrapper omits natively.
NOTIFICATION_BRIDGE_INJECT_JS = r"""
(() => {
  try {
    if (window.__fcNotifBridgeInstalled) return;
    window.__fcNotifBridgeInstalled = true;

    const PREFIX = "__FC_NOTIF_META__";
    const resolveUrl = (raw) => {
      try {
        if (!raw || typeof raw !== "string") return "";
        return new URL(raw, window.location.href).href;
      } catch (_e) {
        return typeof raw === "string" ? raw : "";
      }
    };

    const emitMeta = (title, opts) => {
      try {
        const o = (opts && typeof opts === "object") ? opts : {};
        const rawActions = Array.isArray(o.actions) ? o.actions : [];
        const actions = rawActions.slice(0, 4).map((a) => ({
          action: String((a && a.action) || ""),
          title: String((a && a.title) || ""),
          icon: resolveUrl(a && a.icon),
        })).filter((a) => a.title || a.action);

        const payload = {
          title: String(title ?? ""),
          body: o.body != null ? String(o.body) : "",
          tag: o.tag != null ? String(o.tag) : "",
          icon: resolveUrl(o.icon),
          image: resolveUrl(o.image),
          badge: resolveUrl(o.badge),
          silent: Boolean(o.silent),
          requireInteraction: Boolean(o.requireInteraction),
          timestamp: typeof o.timestamp === "number" ? o.timestamp : Date.now(),
          dir: o.dir ? String(o.dir) : "auto",
          actions,
          origin: window.location.origin || "",
          pageUrl: window.location.href || "",
          pageTitle: document.title || "",
        };
        console.debug(PREFIX + JSON.stringify(payload));
      } catch (_e) {}
    };

    const NativeNotification = window.Notification;
    if (typeof NativeNotification === "function") {
      const WrappedNotification = function Notification(title, options) {
        emitMeta(title, options);
        return new NativeNotification(title, options);
      };
      try {
        Object.setPrototypeOf(WrappedNotification, NativeNotification);
      } catch (_e) {}
      WrappedNotification.prototype = NativeNotification.prototype;
      for (const prop of ["permission", "maxActions", "requestPermission"]) {
        try {
          if (prop in NativeNotification) {
            Object.defineProperty(WrappedNotification, prop, {
              configurable: true,
              enumerable: true,
              get: () => {
                const v = NativeNotification[prop];
                return typeof v === "function" ? v.bind(NativeNotification) : v;
              },
            });
          }
        } catch (_e) {}
      }
      try {
        window.Notification = WrappedNotification;
      } catch (_e) {}
    }

    if (window.ServiceWorkerRegistration && ServiceWorkerRegistration.prototype) {
      const origShow = ServiceWorkerRegistration.prototype.showNotification;
      if (typeof origShow === "function") {
        ServiceWorkerRegistration.prototype.showNotification = function(title, options) {
          emitMeta(title, options);
          return origShow.apply(this, arguments);
        };
      }
    }
  } catch (_e) {}
})();
"""


_MAX_HISTORY = 50
_MAX_VISIBLE_BANNERS = 4
_BANNER_CARD_WIDTH = 356
_BANNER_OUTER_PAD_LEFT = 8
_BANNER_OUTER_PAD_TOP = 8
_BANNER_OUTER_PAD_RIGHT = 6
_BANNER_OUTER_PAD_BOTTOM = 6
_BANNER_RADIUS = 16
_IMAGE_MAX_BYTES = 5 * 1024 * 1024
_IMAGE_CACHE_LIMIT = 40
_IMAGE_EXTENSIONS = frozenset({
    ".png", ".jpg", ".jpeg", ".gif", ".webp", ".bmp", ".ico", ".avif", ".apng",
    ".svg", ".tif", ".tiff", ".heic", ".heif",
})


@dataclass
class NotificationAction:
    action_id: str
    title: str
    callback: Callable[[], None] | None = None
    primary: bool = False
    destructive: bool = False


@dataclass
class NotificationItem:
    uid: str
    title: str
    message: str = ""
    subtitle: str = "File Cleaner"
    origin: str = "app://file-cleaner"
    host: str = "file-cleaner"
    tag: str = ""
    timestamp: float = field(default_factory=time.time)
    icon_pixmap: QPixmap | None = None
    badge_pixmap: QPixmap | None = None
    image_pixmap: QPixmap | None = None
    icon_url: str = ""
    image_url: str = ""
    badge_url: str = ""
    actions: list[NotificationAction] = field(default_factory=list)
    silent: bool = False
    require_interaction: bool = False
    rtl: bool = False
    on_click: Callable[[], None] | None = None
    on_close: Callable[[], None] | None = None
    web_notification: object | None = None
    tab_id: str | None = None
    read: bool = False
    dismissed: bool = False


def format_relative_time(ts: float) -> str:
    delta = max(0.0, time.time() - float(ts or 0.0))
    if delta < 45:
        return "now"
    mins = int(delta // 60)
    if mins < 60:
        return f"{mins}m"
    hours = int(mins // 60)
    if hours < 24:
        return f"{hours}h"
    days = int(hours // 24)
    if days == 1:
        return "Yesterday"
    if days < 7:
        return f"{days}d"
    return time.strftime("%b %d", time.localtime(ts))


def _extract_host(origin: str) -> str:
    raw = (origin or "").strip()
    if not raw:
        return "file-cleaner"
    if raw.startswith("app://"):
        return "file-cleaner"
    try:
        parsed = urlparse(raw)
        if parsed.hostname:
            return parsed.hostname.lower()
        if parsed.scheme == "file":
            return "local-file"
    except Exception:
        pass
    return raw.lower()


def _friendly_source(origin: str, page_title: str = "", fallback: str = "") -> str:
    if fallback:
        return fallback
    host = _extract_host(origin)
    if host == "file-cleaner":
        return "File Cleaner"
    if host == "local-file":
        return page_title.strip() or "Local Page"
    if host.startswith("www."):
        host = host[4:]
    return host


def make_rounded_pixmap(
    source: QPixmap,
    width: int,
    height: int,
    radius: float,
    *,
    cover: bool = True,
    dpr: int = 2,
) -> QPixmap:
    """Render a crisp Retina rounded-corner pixmap using cover or aspect-fit scaling."""
    if source.isNull() or width <= 0 or height <= 0:
        return QPixmap()
    tw = width * dpr
    th = height * dpr
    mode = (
        Qt.AspectRatioMode.KeepAspectRatioByExpanding
        if cover
        else Qt.AspectRatioMode.KeepAspectRatio
    )
    scaled = source.scaled(tw, th, mode, Qt.TransformationMode.SmoothTransformation)
    canvas = QPixmap(tw, th)
    canvas.setDevicePixelRatio(dpr)
    canvas.fill(Qt.GlobalColor.transparent)

    painter = QPainter(canvas)
    painter.setRenderHint(QPainter.RenderHint.Antialiasing)
    painter.setRenderHint(QPainter.RenderHint.SmoothPixmapTransform)

    target_rect = QRectF(0.0, 0.0, float(width), float(height))
    clip = QPainterPath()
    clip.addRoundedRect(target_rect, radius, radius)
    painter.setClipPath(clip)

    if cover:
        sx = max(0.0, (scaled.width() - tw) / 2.0)
        sy = max(0.0, (scaled.height() - th) / 2.0)
        painter.drawPixmap(target_rect, scaled, QRectF(sx, sy, float(tw), float(th)))
    else:
        dw = scaled.width() / dpr
        dh = scaled.height() / dpr
        dx = (width - dw) / 2.0
        dy = (height - dh) / 2.0
        painter.drawPixmap(QRectF(dx, dy, dw, dh), scaled, QRectF(scaled.rect()))
    painter.end()
    return canvas


def load_local_file_preview(path: Path) -> tuple[QPixmap | None, QPixmap | None]:
    """Return (icon_pixmap, hero_image_pixmap) for a local file path."""
    icon_pix: QPixmap | None = None
    hero_pix: QPixmap | None = None
    try:
        provider = QFileIconProvider()
        from PySide6.QtCore import QFileInfo

        qicon = provider.icon(QFileInfo(str(path)))
        if not qicon.isNull():
            icon_pix = qicon.pixmap(96, 96)
    except Exception:
        icon_pix = None

    try:
        if path.is_file() and path.suffix.lower() in _IMAGE_EXTENSIONS and path.stat().st_size <= 25 * 1024 * 1024:
            reader = QImageReader(str(path))
            reader.setAutoTransform(True)
            src_size = reader.size()
            if src_size.isValid() and src_size.width() > 0 and src_size.height() > 0:
                reader.setScaledSize(src_size.scaled(680, 360, Qt.AspectRatioMode.KeepAspectRatio))
            img = reader.read()
            if not img.isNull():
                hero_pix = QPixmap.fromImage(img)
    except Exception:
        hero_pix = None
    return icon_pix, hero_pix


def _configure_macos_floating_panel(widget: QWidget) -> None:
    """Keep floating notification banners above all Spaces & fullscreen apps even when inactive."""
    if sys.platform != "darwin":
        return
    try:
        from ctypes import c_void_p
        import objc
        from AppKit import (
            NSColor,
            NSStatusWindowLevel,
            NSWindowCollectionBehaviorCanJoinAllSpaces,
            NSWindowCollectionBehaviorFullScreenAuxiliary,
            NSWindowCollectionBehaviorIgnoresCycle,
        )

        nsview = objc.objc_object(c_void_p=int(widget.winId()))
        nswindow = nsview.window()
        if nswindow is not None:
            nswindow.setLevel_(NSStatusWindowLevel)
            nswindow.setHidesOnDeactivate_(False)
            nswindow.setCanHide_(False)
            nswindow.setOpaque_(False)
            nswindow.setBackgroundColor_(NSColor.clearColor())
            nswindow.setHasShadow_(True)
            nswindow.setCollectionBehavior_(
                NSWindowCollectionBehaviorCanJoinAllSpaces
                | NSWindowCollectionBehaviorFullScreenAuxiliary
                | NSWindowCollectionBehaviorIgnoresCycle
            )
    except Exception:
        pass


def _activate_macos_app() -> None:
    if sys.platform != "darwin":
        return
    try:
        from AppKit import NSApp

        NSApp.activateIgnoringOtherApps_(True)
    except Exception:
        pass


def _play_macos_sound(sound_name: str = "Glass") -> None:
    if sys.platform != "darwin":
        return
    try:
        from AppKit import NSSound

        snd = NSSound.soundNamed_(sound_name)
        if snd is not None:
            snd.play()
            return
    except Exception:
        pass
    try:
        QApplication.beep()
    except Exception:
        pass


class _AvatarBadgeWidget(QWidget):
    """46x46 rounded-squircle avatar/icon with an optional 18x18 bottom-right cutout badge."""

    def __init__(self, parent: QWidget | None = None, *, size: int = 44):
        super().__init__(parent)
        self._icon_size = size
        self._avatar: QPixmap | None = None
        self._badge: QPixmap | None = None
        self._fallback_text = "FC"
        self._dark = False
        self._accent = QColor("#2164CC")
        self._surface = QColor("#FFFFFF")
        self.setFixedSize(size + 4, size + 4)
        self.setAttribute(Qt.WidgetAttribute.WA_TransparentForMouseEvents, True)

    def set_data(
        self,
        *,
        avatar: QPixmap | None,
        badge: QPixmap | None,
        fallback_text: str,
        dark: bool,
        accent: str,
        surface: str,
    ) -> None:
        self._avatar = avatar
        self._badge = badge
        self._fallback_text = (fallback_text or "FC").strip()[:2].upper()
        self._dark = dark
        self._accent = QColor(accent)
        self._surface = QColor(surface)
        self.update()

    def paintEvent(self, _event) -> None:
        painter = QPainter(self)
        painter.setRenderHint(QPainter.RenderHint.Antialiasing)
        painter.setRenderHint(QPainter.RenderHint.SmoothPixmapTransform)

        s = float(self._icon_size)
        rect = QRectF(0.0, 0.0, s, s)
        radius = round(s * 0.24, 1)

        if self._avatar is not None and not self._avatar.isNull():
            rounded = make_rounded_pixmap(self._avatar, int(s), int(s), radius, cover=True)
            painter.drawPixmap(rect, rounded, QRectF(rounded.rect()))
        else:
            grad = QLinearGradient(0, 0, s, s)
            c1 = QColor(self._accent)
            c2 = c1.darker(135) if self._dark else c1.lighter(120)
            grad.setColorAt(0.0, c1)
            grad.setColorAt(1.0, c2)
            painter.setPen(Qt.PenStyle.NoPen)
            painter.setBrush(grad)
            painter.drawRoundedRect(rect, radius, radius)

            font = QFont()
            font.setPointSize(max(11, int(s * 0.34)))
            font.setWeight(QFont.Weight.Bold)
            painter.setFont(font)
            painter.setPen(QColor(255, 255, 255, 240))
            painter.drawText(rect, Qt.AlignmentFlag.AlignCenter, self._fallback_text)

        border_col = QColor(255, 255, 255, 36 if self._dark else 26)
        painter.setPen(QPen(border_col, 1.0))
        painter.setBrush(Qt.BrushStyle.NoBrush)
        painter.drawRoundedRect(rect.adjusted(0.5, 0.5, -0.5, -0.5), radius, radius)

        if self._badge is not None and not self._badge.isNull():
            bs = 18.0
            bx = float(self.width()) - bs - 0.5
            by = float(self.height()) - bs - 0.5
            cut_rect = QRectF(bx - 2.0, by - 2.0, bs + 4.0, bs + 4.0)
            painter.setPen(Qt.PenStyle.NoPen)
            painter.setBrush(self._surface)
            painter.drawEllipse(cut_rect)

            badge_rect = QRectF(bx, by, bs, bs)
            badge_pix = make_rounded_pixmap(self._badge, int(bs), int(bs), bs / 2.0, cover=True)
            painter.drawPixmap(badge_rect, badge_pix, QRectF(badge_pix.rect()))
            painter.setPen(QPen(QColor(255, 255, 255, 45), 0.9))
            painter.setBrush(Qt.BrushStyle.NoBrush)
            painter.drawEllipse(badge_rect.adjusted(0.4, 0.4, -0.4, -0.4))

        painter.end()


class _HeroImageWidget(QWidget):
    """Full-width rounded hero image preview inside a notification banner or popover card."""

    def __init__(self, parent: QWidget | None = None, *, max_height: int = 168):
        super().__init__(parent)
        self._max_height = max_height
        self._source: QPixmap | None = None
        self._rendered: QPixmap | None = None
        self._target_w = 0
        self._target_h = 0
        self._dark = False
        self.setAttribute(Qt.WidgetAttribute.WA_TransparentForMouseEvents, True)
        self.setSizePolicy(QSizePolicy.Policy.Expanding, QSizePolicy.Policy.Fixed)
        self.hide()

    def set_pixmap(self, pixmap: QPixmap | None, *, dark: bool) -> bool:
        changed = (pixmap is not self._source) or (dark != self._dark)
        self._source = pixmap
        self._dark = dark
        self._rendered = None
        if pixmap is None or pixmap.isNull():
            self.setFixedHeight(0)
            self.hide()
            return changed
        self._recompute_height()
        self.show()
        self.update()
        return changed

    def _recompute_height(self) -> None:
        if self._source is None or self._source.isNull():
            return
        w = max(220, self.width() or (_BANNER_CARD_WIDTH - 28))
        sw = max(1, self._source.width())
        sh = max(1, self._source.height())
        ideal_h = int(round(w * (sh / sw)))
        h = max(64, min(self._max_height, ideal_h))
        if h != self._target_h or w != self._target_w:
            self._target_w = w
            self._target_h = h
            self._rendered = None
            self.setFixedHeight(h)

    def resizeEvent(self, event) -> None:
        super().resizeEvent(event)
        if self._source is not None and not self._source.isNull():
            self._recompute_height()

    def paintEvent(self, _event) -> None:
        if self._source is None or self._source.isNull():
            return
        w = self.width()
        h = self.height()
        if w <= 4 or h <= 4:
            return
        if self._rendered is None or self._target_w != w or self._target_h != h:
            self._target_w = w
            self._target_h = h
            self._rendered = make_rounded_pixmap(self._source, w, h, 10.0, cover=True)

        painter = QPainter(self)
        painter.setRenderHint(QPainter.RenderHint.Antialiasing)
        painter.setRenderHint(QPainter.RenderHint.SmoothPixmapTransform)
        rect = QRectF(0.0, 0.0, float(w), float(h))
        painter.drawPixmap(rect, self._rendered, QRectF(self._rendered.rect()))
        painter.setPen(QPen(QColor(255, 255, 255, 36 if self._dark else 26), 1.0))
        painter.setBrush(Qt.BrushStyle.NoBrush)
        painter.drawRoundedRect(rect.adjusted(0.5, 0.5, -0.5, -0.5), 10.0, 10.0)
        painter.end()


class _CardGlassSurface(QFrame):
    """Frosted-glass rounded card surface with subtle top sheen and bottom dismiss hairline."""

    def __init__(self, parent: QWidget):
        super().__init__(parent)
        self._dark = False
        self._accent = QColor("#2164CC")
        self._progress = 1.0
        self._show_progress = True
        self._hovered = False
        self.setObjectName("NotifGlassCard")

    def set_visual_state(
        self,
        *,
        dark: bool,
        accent: str,
        progress: float,
        show_progress: bool,
        hovered: bool,
    ) -> None:
        self._dark = dark
        self._accent = QColor(accent)
        self._progress = max(0.0, min(1.0, progress))
        self._show_progress = show_progress
        self._hovered = hovered
        self.update()

    def paintEvent(self, _event) -> None:
        painter = QPainter(self)
        painter.setRenderHint(QPainter.RenderHint.Antialiasing)

        rect = QRectF(0.5, 0.5, max(1.0, self.width() - 1.0), max(1.0, self.height() - 1.0))
        clip = QPainterPath()
        clip.addRoundedRect(rect, _BANNER_RADIUS, _BANNER_RADIUS)

        # Frosted multi-stop translucent glass fill
        grad = QLinearGradient(0, 0, 0, self.height())
        if self._dark:
            alpha_top = 236 if self._hovered else 224
            alpha_bot = 242 if self._hovered else 232
            grad.setColorAt(0.0, QColor(42, 45, 56, alpha_top))
            grad.setColorAt(1.0, QColor(28, 30, 38, alpha_bot))
        else:
            alpha_top = 246 if self._hovered else 236
            alpha_bot = 240 if self._hovered else 228
            grad.setColorAt(0.0, QColor(255, 255, 255, alpha_top))
            grad.setColorAt(1.0, QColor(244, 246, 250, alpha_bot))

        painter.save()
        painter.setClipPath(clip)
        painter.setPen(Qt.PenStyle.NoPen)
        painter.setBrush(grad)
        painter.drawRoundedRect(rect, _BANNER_RADIUS, _BANNER_RADIUS)

        # Subtle top specular highlight
        sheen = QLinearGradient(0, 0, 0, 26)
        sheen.setColorAt(0.0, QColor(255, 255, 255, 24 if self._dark else 90))
        sheen.setColorAt(1.0, QColor(255, 255, 255, 0))
        painter.setBrush(sheen)
        painter.drawRect(QRectF(0, 0, self.width(), 26))

        # Auto-dismiss hairline progress bar at very bottom
        if self._show_progress and self._progress > 0.01:
            bar_col = QColor(self._accent)
            bar_col.setAlpha(185 if self._hovered else 140)
            painter.setBrush(bar_col)
            painter.drawRect(QRectF(0, self.height() - 2.0, self.width() * self._progress, 2.0))
        painter.restore()

        # Crisp outer hairline
        border_col = (
            QColor(255, 255, 255, 48 if self._hovered else 32)
            if self._dark
            else QColor(0, 0, 0, 32 if self._hovered else 22)
        )
        painter.setPen(QPen(border_col, 1.0))
        painter.setBrush(Qt.BrushStyle.NoBrush)
        painter.drawRoundedRect(rect, _BANNER_RADIUS, _BANNER_RADIUS)
        painter.end()


class NotificationBannerWindow(QWidget):
    """Floating macOS-style frosted-glass notification banner."""

    def __init__(self, manager: "NotificationCenterManager", item: NotificationItem):
        super().__init__(
            None,
            Qt.WindowType.Window
            | Qt.WindowType.FramelessWindowHint
            | Qt.WindowType.WindowStaysOnTopHint,
        )
        self.manager = manager
        self.item = item
        self._hovered = False
        self._expanded_body = False
        self._closing = False
        self._macos_configured = False
        self._drag_start_x: int | None = None
        self._drag_dx = 0
        self._rest_pos = QPoint(0, 0)

        self._duration_ms = 0 if item.require_interaction else (8500 if (item.image_pixmap or item.image_url) else 6500)
        self._remaining_ms = self._duration_ms
        self._last_tick = time.monotonic()

        self.setAttribute(Qt.WidgetAttribute.WA_ShowWithoutActivating, True)
        self.setAttribute(Qt.WidgetAttribute.WA_QuitOnClose, False)
        self.setAttribute(Qt.WidgetAttribute.WA_TranslucentBackground, True)
        self.setAttribute(Qt.WidgetAttribute.WA_Hover, True)
        self.setMouseTracking(True)
        self.setFixedWidth(_BANNER_CARD_WIDTH + _BANNER_OUTER_PAD_LEFT + _BANNER_OUTER_PAD_RIGHT)

        self._tick_timer = QTimer(self)
        self._tick_timer.setInterval(40)
        self._tick_timer.timeout.connect(self._on_tick)

        self._pos_anim: QPropertyAnimation | None = None
        self._enter_anim: QParallelAnimationGroup | None = None
        self._exit_anim: QParallelAnimationGroup | None = None

        self._build_ui()
        self.apply_theme()
        self.update_item(item, reset_timer=True)

    def _build_ui(self) -> None:
        outer = QVBoxLayout(self)
        outer.setContentsMargins(
            _BANNER_OUTER_PAD_LEFT,
            _BANNER_OUTER_PAD_TOP,
            _BANNER_OUTER_PAD_RIGHT,
            _BANNER_OUTER_PAD_BOTTOM,
        )
        outer.setSpacing(0)

        self.card = _CardGlassSurface(self)
        self.card.setFixedWidth(_BANNER_CARD_WIDTH)
        card_layout = QVBoxLayout(self.card)
        card_layout.setContentsMargins(13, 11, 13, 12)
        card_layout.setSpacing(8)

        # Top row: Avatar + Text Content
        top_row = QHBoxLayout()
        top_row.setContentsMargins(0, 0, 0, 0)
        top_row.setSpacing(10)

        self.avatar_widget = _AvatarBadgeWidget(self.card, size=44)
        top_row.addWidget(self.avatar_widget, 0, Qt.AlignmentFlag.AlignTop)

        text_col = QVBoxLayout()
        text_col.setContentsMargins(0, 0, 0, 0)
        text_col.setSpacing(2)

        # Meta header: Source / Subtitle · Time · Options ▾
        meta_row = QHBoxLayout()
        meta_row.setContentsMargins(0, 0, 0, 0)
        meta_row.setSpacing(6)

        self.source_lbl = QLabel("", self.card)
        self.source_lbl.setObjectName("NotifSource")
        self.source_lbl.setSizePolicy(QSizePolicy.Policy.Ignored, QSizePolicy.Policy.Fixed)
        meta_row.addWidget(self.source_lbl, 1)

        self.time_lbl = QLabel("now", self.card)
        self.time_lbl.setObjectName("NotifTime")
        meta_row.addWidget(self.time_lbl, 0)

        self.options_btn = QPushButton("Options ▾", self.card)
        self.options_btn.setObjectName("NotifOptionsBtn")
        self.options_btn.setCursor(Qt.CursorShape.PointingHandCursor)
        self.options_btn.setFocusPolicy(Qt.FocusPolicy.NoFocus)
        self.options_btn.clicked.connect(self._show_options_menu)
        self.options_btn.hide()
        meta_row.addWidget(self.options_btn, 0)

        text_col.addLayout(meta_row)

        self.title_lbl = QLabel("", self.card)
        self.title_lbl.setObjectName("NotifTitle")
        self.title_lbl.setWordWrap(True)
        text_col.addWidget(self.title_lbl)

        self.body_lbl = QLabel("", self.card)
        self.body_lbl.setObjectName("NotifBody")
        self.body_lbl.setWordWrap(True)
        text_col.addWidget(self.body_lbl)

        self.expand_btn = QPushButton("Show more", self.card)
        self.expand_btn.setObjectName("NotifExpandBtn")
        self.expand_btn.setCursor(Qt.CursorShape.PointingHandCursor)
        self.expand_btn.setFocusPolicy(Qt.FocusPolicy.NoFocus)
        self.expand_btn.clicked.connect(self._toggle_expand_body)
        self.expand_btn.hide()
        text_col.addWidget(self.expand_btn, 0, Qt.AlignmentFlag.AlignLeft)

        top_row.addLayout(text_col, 1)
        card_layout.addLayout(top_row)

        # Hero Preview Image
        self.hero_widget = _HeroImageWidget(self.card, max_height=168)
        card_layout.addWidget(self.hero_widget)

        # Action Pills Row
        self.actions_holder = QWidget(self.card)
        self.actions_layout = QHBoxLayout(self.actions_holder)
        self.actions_layout.setContentsMargins(0, 2, 0, 0)
        self.actions_layout.setSpacing(6)
        self.actions_holder.hide()
        card_layout.addWidget(self.actions_holder)

        outer.addWidget(self.card)

        # Floating macOS-style circular Close Pill overlapping top-left corner of card
        self.close_pill = QToolButton(self)
        self.close_pill.setObjectName("NotifClosePill")
        self.close_pill.setText("×")
        self.close_pill.setToolTip("Dismiss notification")
        self.close_pill.setFixedSize(22, 22)
        self.close_pill.setCursor(Qt.CursorShape.PointingHandCursor)
        self.close_pill.setFocusPolicy(Qt.FocusPolicy.NoFocus)
        self.close_pill.move(0, 0)
        self.close_pill.clicked.connect(self._dismiss_clicked)
        self.close_pill.hide()

    def apply_theme(self) -> None:
        c = self.manager.colors
        dark = self.manager.dark_mode
        close_bg = "rgba(48, 52, 64, 245)" if dark else "rgba(255, 255, 255, 248)"
        close_border = "rgba(255, 255, 255, 45)" if dark else "rgba(0, 0, 0, 28)"
        btn_bg = "rgba(255, 255, 255, 18)" if dark else "rgba(0, 0, 0, 12)"
        btn_hover = "rgba(255, 255, 255, 32)" if dark else "rgba(0, 0, 0, 22)"
        self.setStyleSheet(f"""
            #NotifSource {{
                color: {c["muted"]};
                font-size: 11px;
                font-weight: 600;
                background: transparent;
            }}
            #NotifTime {{
                color: {c["quiet"]};
                font-size: 11px;
                font-weight: 500;
                background: transparent;
            }}
            #NotifTitle {{
                color: {c["text"]};
                font-size: 13px;
                font-weight: 700;
                background: transparent;
            }}
            #NotifBody {{
                color: {c["text"]};
                font-size: 12.5px;
                font-weight: 400;
                background: transparent;
            }}
            #NotifExpandBtn {{
                color: {c["accent"]};
                background: transparent;
                border: none;
                padding: 1px 0px;
                font-size: 11px;
                font-weight: 600;
            }}
            #NotifExpandBtn:hover {{
                text-decoration: underline;
            }}
            #NotifOptionsBtn {{
                background: {btn_bg};
                color: {c["text"]};
                border: none;
                border-radius: 6px;
                font-size: 10.5px;
                font-weight: 600;
                padding: 2px 7px;
            }}
            #NotifOptionsBtn:hover {{
                background: {btn_hover};
            }}
            #NotifClosePill {{
                background: {close_bg};
                color: {c["text"]};
                border: 1px solid {close_border};
                border-radius: 11px;
                font-size: 14px;
                font-weight: 600;
                padding: 0px 0px 1px 0px;
            }}
            #NotifClosePill:hover {{
                background: #E05A5A;
                color: #FFFFFF;
                border-color: #E05A5A;
            }}
            QPushButton[role="notif_action"] {{
                background: {btn_bg};
                color: {c["text"]};
                border: 1px solid {"rgba(255,255,255,24)" if dark else "rgba(0,0,0,18)"};
                border-radius: 8px;
                font-size: 11.5px;
                font-weight: 600;
                padding: 5px 10px;
            }}
            QPushButton[role="notif_action"]:hover {{
                background: {btn_hover};
            }}
            QPushButton[role="notif_action"][primary="true"] {{
                background: {c["accent"]};
                color: #FFFFFF;
                border-color: {c["accent"]};
            }}
            QPushButton[role="notif_action"][primary="true"]:hover {{
                background: {c["accent_hover"]};
            }}
        """)
        self._sync_card_visual()

    def _sync_card_visual(self) -> None:
        progress = (
            (self._remaining_ms / self._duration_ms)
            if self._duration_ms > 0
            else 1.0
        )
        self.card.set_visual_state(
            dark=self.manager.dark_mode,
            accent=self.manager.colors["accent"],
            progress=progress,
            show_progress=self._duration_ms > 0,
            hovered=self._hovered,
        )

    def update_item(self, item: NotificationItem, *, reset_timer: bool = False) -> None:
        self.item = item
        c = self.manager.colors
        dark = self.manager.dark_mode
        direction = Qt.LayoutDirection.RightToLeft if item.rtl else Qt.LayoutDirection.LeftToRight
        self.card.setLayoutDirection(direction)

        source_text = item.subtitle or _friendly_source(item.origin)
        fm = self.source_lbl.fontMetrics()
        self.source_lbl.setText(fm.elidedText(source_text, Qt.TextElideMode.ElideRight, 195))
        self.refresh_timestamp()

        title_text = (item.title or source_text).strip()
        self.title_lbl.setText(title_text)
        self.title_lbl.setVisible(bool(title_text))

        self._render_body_text()

        initials = (source_text[:2] or "FC").upper()
        self.avatar_widget.set_data(
            avatar=item.icon_pixmap,
            badge=item.badge_pixmap,
            fallback_text=initials,
            dark=dark,
            accent=c["accent"],
            surface=c["surface"],
        )

        self.hero_widget.set_pixmap(item.image_pixmap, dark=dark)
        self._rebuild_action_buttons()

        if reset_timer:
            self._duration_ms = 0 if item.require_interaction else (
                8500 if (item.image_pixmap or item.image_url) else 6500
            )
            self._remaining_ms = self._duration_ms
            self._last_tick = time.monotonic()
            if self._duration_ms > 0 and not self._tick_timer.isActive():
                self._tick_timer.start()
            elif self._duration_ms <= 0:
                self._tick_timer.stop()

        self._sync_card_visual()
        self._recalc_size()

    def _render_body_text(self) -> None:
        raw = (self.item.message or "").strip()
        if not raw:
            self.body_lbl.hide()
            self.expand_btn.hide()
            return
        self.body_lbl.show()
        limit = 165
        if len(raw) > limit and not self._expanded_body:
            short = raw[:limit].rstrip() + "…"
            self.body_lbl.setText(short)
            self.expand_btn.setText("Show more")
            self.expand_btn.show()
        elif len(raw) > limit:
            self.body_lbl.setText(raw)
            self.expand_btn.setText("Show less")
            self.expand_btn.show()
        else:
            self.body_lbl.setText(raw)
            self.expand_btn.hide()

    def _toggle_expand_body(self) -> None:
        self._expanded_body = not self._expanded_body
        self._render_body_text()
        self._recalc_size()
        self.manager.reflow_banners()

    def _rebuild_action_buttons(self) -> None:
        while self.actions_layout.count():
            child = self.actions_layout.takeAt(0)
            w = child.widget()
            if w is not None:
                w.deleteLater()

        actions = list(self.item.actions)
        if not actions and self.item.on_click is not None:
            actions = [NotificationAction("open", "Open", callback=None, primary=False)]
            self._hover_only_actions = True
        else:
            self._hover_only_actions = False

        for act in actions[:3]:
            btn = QPushButton(act.title, self.actions_holder)
            btn.setProperty("role", "notif_action")
            btn.setProperty("primary", "true" if act.primary else "false")
            btn.setCursor(Qt.CursorShape.PointingHandCursor)
            btn.setFocusPolicy(Qt.FocusPolicy.NoFocus)
            btn.setSizePolicy(QSizePolicy.Policy.Expanding, QSizePolicy.Policy.Fixed)
            btn.clicked.connect(lambda _=False, a=act: self._trigger_action(a))
            self.actions_layout.addWidget(btn)

        has_actions = bool(actions)
        should_show = has_actions and (not self._hover_only_actions or self._hovered)
        self.actions_holder.setVisible(should_show)

    def _trigger_action(self, action: NotificationAction) -> None:
        if callable(action.callback):
            try:
                action.callback()
            except Exception:
                pass
        else:
            self.manager.activate_item(self.item)
            return
        self.item.read = True
        self.manager.dismiss_banner(self.item.uid, user_closed=False)

    def _recalc_size(self) -> None:
        self.card.adjustSize()
        h = self.card.sizeHint().height() + _BANNER_OUTER_PAD_TOP + _BANNER_OUTER_PAD_BOTTOM
        self.setFixedHeight(max(78, h))
        self.close_pill.raise_()

    def refresh_timestamp(self) -> None:
        self.time_lbl.setText(format_relative_time(self.item.timestamp))

    def _show_options_menu(self) -> None:
        menu = QMenu(self)
        host = self.item.host
        is_web = host not in ("file-cleaner", "local-file", "")
        if is_web:
            menu.addAction(f"Mute {host} for 1 hour", lambda: self.manager.snooze_host(host, 3600))
            menu.addAction(f"Mute notifications from {host}", lambda: self.manager.mute_host(host))
            menu.addSeparator()
        dnd_label = "Turn Off Do Not Disturb" if self.manager.dnd else "Turn On Do Not Disturb"
        menu.addAction(dnd_label, self.manager.toggle_dnd)
        menu.addAction("Open Notification Center", lambda: self.manager.show_popover())
        if len(self.manager.visible_banners) > 1:
            menu.addAction("Clear All Visible Banners", self.manager.dismiss_all_banners)
        menu.exec(self.options_btn.mapToGlobal(self.options_btn.rect().bottomRight()))

    def _dismiss_clicked(self) -> None:
        self.manager.dismiss_banner(self.item.uid, user_closed=True)

    def _on_tick(self) -> None:
        now = time.monotonic()
        elapsed = max(0.0, (now - self._last_tick) * 1000.0)
        self._last_tick = now
        if self._hovered or self._drag_start_x is not None or self._duration_ms <= 0:
            return
        self._remaining_ms = max(0.0, self._remaining_ms - elapsed)
        self._sync_card_visual()
        if self._remaining_ms <= 0.0:
            self._tick_timer.stop()
            self.manager.dismiss_banner(self.item.uid, user_closed=False)

    def animate_enter(self, target_pos: QPoint) -> None:
        self._rest_pos = QPoint(target_pos)
        start_pos = QPoint(target_pos.x() + 44, target_pos.y())
        self.move(start_pos)
        self.setWindowOpacity(0.0)
        self.show()
        self.raise_()

        group = QParallelAnimationGroup(self)
        pos_anim = QPropertyAnimation(self, b"pos", group)
        pos_anim.setDuration(240)
        pos_anim.setStartValue(start_pos)
        pos_anim.setEndValue(target_pos)
        pos_anim.setEasingCurve(QEasingCurve.Type.OutCubic)

        op_anim = QPropertyAnimation(self, b"windowOpacity", group)
        op_anim.setDuration(210)
        op_anim.setStartValue(0.0)
        op_anim.setEndValue(1.0)
        op_anim.setEasingCurve(QEasingCurve.Type.OutCubic)

        group.addAnimation(pos_anim)
        group.addAnimation(op_anim)
        self._enter_anim = group
        group.start()

    def animate_move_to(self, target_pos: QPoint) -> None:
        self._rest_pos = QPoint(target_pos)
        if self._drag_start_x is not None:
            return
        if self._pos_anim is not None:
            self._pos_anim.stop()
        anim = QPropertyAnimation(self, b"pos", self)
        anim.setDuration(200)
        anim.setStartValue(self.pos())
        anim.setEndValue(target_pos)
        anim.setEasingCurve(QEasingCurve.Type.OutCubic)
        self._pos_anim = anim
        anim.start()

    def animate_exit(self, on_finished: Callable[[], None]) -> None:
        if self._closing:
            return
        self._closing = True
        self._tick_timer.stop()
        if self._enter_anim is not None:
            self._enter_anim.stop()
        if self._pos_anim is not None:
            self._pos_anim.stop()

        group = QParallelAnimationGroup(self)
        end_pos = QPoint(self.x() + 64, self.y())
        pos_anim = QPropertyAnimation(self, b"pos", group)
        pos_anim.setDuration(180)
        pos_anim.setStartValue(self.pos())
        pos_anim.setEndValue(end_pos)
        pos_anim.setEasingCurve(QEasingCurve.Type.InCubic)

        op_anim = QPropertyAnimation(self, b"windowOpacity", group)
        op_anim.setDuration(170)
        op_anim.setStartValue(self.windowOpacity())
        op_anim.setEndValue(0.0)
        op_anim.setEasingCurve(QEasingCurve.Type.InCubic)

        group.addAnimation(pos_anim)
        group.addAnimation(op_anim)
        group.finished.connect(on_finished)
        self._exit_anim = group
        group.start()

    def showEvent(self, event) -> None:
        super().showEvent(event)
        if not self._macos_configured:
            self._macos_configured = True
            _configure_macos_floating_panel(self)

    def enterEvent(self, event) -> None:
        self._hovered = True
        self.close_pill.show()
        self.close_pill.raise_()
        self.options_btn.show()
        if self._hover_only_actions:
            self.actions_holder.show()
            self._recalc_size()
            self.manager.reflow_banners()
        self._sync_card_visual()
        super().enterEvent(event)

    def leaveEvent(self, event) -> None:
        if not self.rect().contains(self.mapFromGlobal(self.cursor().pos())):
            self._hovered = False
            self.close_pill.hide()
            self.options_btn.hide()
            if self._hover_only_actions:
                self.actions_holder.hide()
                self._recalc_size()
                self.manager.reflow_banners()
            if self._duration_ms > 0:
                self._remaining_ms = max(self._remaining_ms, 1500.0)
                self._last_tick = time.monotonic()
            self._sync_card_visual()
        super().leaveEvent(event)

    def mousePressEvent(self, event) -> None:
        if event.button() == Qt.MouseButton.LeftButton:
            self._drag_start_x = int(event.globalPosition().x())
            self._drag_dx = 0
            event.accept()
            return
        super().mousePressEvent(event)

    def mouseMoveEvent(self, event) -> None:
        if self._drag_start_x is not None and (event.buttons() & Qt.MouseButton.LeftButton):
            dx = max(0, int(event.globalPosition().x()) - self._drag_start_x)
            self._drag_dx = dx
            if dx > 8:
                self.move(self._rest_pos.x() + dx, self._rest_pos.y())
                self.setWindowOpacity(max(0.25, 1.0 - (dx / 170.0)))
            event.accept()
            return
        super().mouseMoveEvent(event)

    def mouseReleaseEvent(self, event) -> None:
        if event.button() == Qt.MouseButton.LeftButton and self._drag_start_x is not None:
            dx = self._drag_dx
            self._drag_start_x = None
            self._drag_dx = 0
            if dx >= 85:
                self.manager.dismiss_banner(self.item.uid, user_closed=True)
            elif dx > 8:
                anim = QPropertyAnimation(self, b"pos", self)
                anim.setDuration(150)
                anim.setStartValue(self.pos())
                anim.setEndValue(self._rest_pos)
                anim.setEasingCurve(QEasingCurve.Type.OutCubic)
                self._pos_anim = anim
                anim.start()
                self.setWindowOpacity(1.0)
            else:
                child = self.childAt(event.position().toPoint())
                if not isinstance(child, (QPushButton, QToolButton)):
                    self.manager.activate_item(self.item)
            event.accept()
            return
        super().mouseReleaseEvent(event)


class _ClearAllPillWindow(QWidget):
    """Floating macOS-style 'Clear All' pill shown when 2+ banners are stacked."""

    def __init__(self, manager: "NotificationCenterManager"):
        super().__init__(
            None,
            Qt.WindowType.Window
            | Qt.WindowType.FramelessWindowHint
            | Qt.WindowType.WindowStaysOnTopHint,
        )
        self.manager = manager
        self._macos_configured = False
        self.setAttribute(Qt.WidgetAttribute.WA_ShowWithoutActivating, True)
        self.setAttribute(Qt.WidgetAttribute.WA_QuitOnClose, False)
        self.setAttribute(Qt.WidgetAttribute.WA_TranslucentBackground, True)

        layout = QHBoxLayout(self)
        layout.setContentsMargins(0, 0, 0, 0)
        self.btn = QPushButton("Clear All", self)
        self.btn.setObjectName("NotifClearAllPill")
        self.btn.setCursor(Qt.CursorShape.PointingHandCursor)
        self.btn.setFocusPolicy(Qt.FocusPolicy.NoFocus)
        self.btn.clicked.connect(self.manager.dismiss_all_banners)
        layout.addWidget(self.btn)
        self.apply_theme()

    def apply_theme(self) -> None:
        c = self.manager.colors
        dark = self.manager.dark_mode
        bg = "rgba(38, 40, 50, 225)" if dark else "rgba(255, 255, 255, 232)"
        hover = "rgba(56, 60, 74, 240)" if dark else "rgba(240, 243, 248, 246)"
        border = "rgba(255, 255, 255, 36)" if dark else "rgba(0, 0, 0, 22)"
        self.setStyleSheet(f"""
            #NotifClearAllPill {{
                background: {bg};
                color: {c["text"]};
                border: 1px solid {border};
                border-radius: 12px;
                font-size: 11px;
                font-weight: 600;
                padding: 4px 12px;
            }}
            #NotifClearAllPill:hover {{
                background: {hover};
            }}
        """)
        self.adjustSize()

    def showEvent(self, event) -> None:
        super().showEvent(event)
        if not self._macos_configured:
            self._macos_configured = True
            _configure_macos_floating_panel(self)


class NotificationBellButton(QPushButton):
    """Toolbar bell button with an auto-painted red unread count badge."""

    def __init__(self, parent: QWidget | None = None):
        super().__init__("", parent)
        self._unread_count = 0
        self._dnd = False
        self.setObjectName("NotifBellBtn")
        self.setCursor(Qt.CursorShape.PointingHandCursor)
        self.setFocusPolicy(Qt.FocusPolicy.NoFocus)
        self.setFixedSize(30, 28)
        self.setIconSize(QSize(15, 15))
        self.setAccessibleName("Notifications")
        self.icon_provider = None

    def set_state(self, *, unread: int, dnd: bool, color: str) -> None:
        self._unread_count = max(0, int(unread))
        self._dnd = bool(dnd)
        icon = self.icon_provider(dnd=dnd, color=color) if callable(self.icon_provider) else None
        self.setIcon(icon if icon is not None else make_ui_icon("bell_off" if dnd else "bell", color, 15))
        if dnd:
            self.setToolTip("Notifications off — click to turn on, or when you have items")
        elif self._unread_count > 0:
            self.setToolTip(f"Notifications ({self._unread_count} unread) — Click to open Notification Center")
        else:
            self.setToolTip("Notifications on — click to mute, or open the center when you have items")
        self.update()

    def paintEvent(self, event) -> None:
        super().paintEvent(event)
        if self._unread_count <= 0:
            return
        painter = QPainter(self)
        painter.setRenderHint(QPainter.RenderHint.Antialiasing)
        text = "9+" if self._unread_count > 9 else str(self._unread_count)
        font = QFont()
        font.setPointSize(8)
        font.setWeight(QFont.Weight.Bold)
        painter.setFont(font)
        fm = QFontMetrics(font)
        bw = max(13, fm.horizontalAdvance(text) + 6)
        bh = 13
        rect = QRectF(self.width() - bw - 1.5, 2.0, float(bw), float(bh))
        painter.setPen(Qt.PenStyle.NoPen)
        painter.setBrush(QColor("#6E7280" if self._dnd else "#E05A5A"))
        painter.drawRoundedRect(rect, bh / 2.0, bh / 2.0)
        painter.setPen(QColor("#FFFFFF"))
        painter.drawText(rect, Qt.AlignmentFlag.AlignCenter, text)
        painter.end()


class _HistoryCard(QFrame):
    """Single notification card inside the Notification Center history popover."""

    def __init__(self, manager: "NotificationCenterManager", item: NotificationItem, parent: QWidget):
        super().__init__(parent)
        self.manager = manager
        self.item = item
        self.setObjectName("NotifHistoryCard")
        self.setCursor(Qt.CursorShape.PointingHandCursor)

        c = manager.colors
        dark = manager.dark_mode
        root = QVBoxLayout(self)
        root.setContentsMargins(10, 9, 10, 9)
        root.setSpacing(6)

        row = QHBoxLayout()
        row.setContentsMargins(0, 0, 0, 0)
        row.setSpacing(9)

        avatar = _AvatarBadgeWidget(self, size=36)
        source_text = item.subtitle or _friendly_source(item.origin)
        avatar.set_data(
            avatar=item.icon_pixmap,
            badge=item.badge_pixmap,
            fallback_text=source_text[:2],
            dark=dark,
            accent=c["accent"],
            surface=c["surface"],
        )
        row.addWidget(avatar, 0, Qt.AlignmentFlag.AlignTop)

        col = QVBoxLayout()
        col.setContentsMargins(0, 0, 0, 0)
        col.setSpacing(2)

        meta = QHBoxLayout()
        meta.setContentsMargins(0, 0, 0, 0)
        meta.setSpacing(5)
        if not item.read:
            dot = QLabel("●", self)
            dot.setObjectName("NotifUnreadDot")
            meta.addWidget(dot, 0)
        src_lbl = QLabel(source_text, self)
        src_lbl.setObjectName("NotifHistSource")
        src_lbl.setSizePolicy(QSizePolicy.Policy.Ignored, QSizePolicy.Policy.Fixed)
        meta.addWidget(src_lbl, 1)

        t_lbl = QLabel(format_relative_time(item.timestamp), self)
        t_lbl.setObjectName("NotifHistTime")
        meta.addWidget(t_lbl, 0)

        del_btn = QToolButton(self)
        del_btn.setObjectName("NotifHistClose")
        del_btn.setText("×")
        del_btn.setToolTip("Remove from Notification Center")
        del_btn.setFixedSize(18, 18)
        del_btn.setCursor(Qt.CursorShape.PointingHandCursor)
        del_btn.clicked.connect(lambda: manager.remove_history_item(item.uid))
        meta.addWidget(del_btn, 0)
        col.addLayout(meta)

        title_lbl = QLabel((item.title or source_text).strip(), self)
        title_lbl.setObjectName("NotifHistTitle")
        title_lbl.setWordWrap(True)
        col.addWidget(title_lbl)

        if item.message:
            body_lbl = QLabel(item.message.strip(), self)
            body_lbl.setObjectName("NotifHistBody")
            body_lbl.setWordWrap(True)
            col.addWidget(body_lbl)

        row.addLayout(col, 1)
        root.addLayout(row)

        if item.image_pixmap is not None and not item.image_pixmap.isNull():
            hero = _HeroImageWidget(self, max_height=118)
            hero.set_pixmap(item.image_pixmap, dark=dark)
            root.addWidget(hero)

    def mouseReleaseEvent(self, event) -> None:
        if event.button() == Qt.MouseButton.LeftButton:
            child = self.childAt(event.position().toPoint())
            if not isinstance(child, (QPushButton, QToolButton)):
                self.manager.activate_item(self.item)
                return
        super().mouseReleaseEvent(event)


class NotificationCenterPopover(QFrame):
    """In-app Notification Center popover listing recent rich notifications & controls."""

    def __init__(self, manager: "NotificationCenterManager"):
        super().__init__(None, Qt.WindowType.Popup | Qt.WindowType.FramelessWindowHint)
        self.manager = manager
        self.setObjectName("NotifPopover")
        self.setFixedWidth(382)
        self.setMaximumHeight(540)
        self.setAttribute(Qt.WidgetAttribute.WA_TranslucentBackground, True)
        self.setAttribute(Qt.WidgetAttribute.WA_StyledBackground, True)
        self.setAutoFillBackground(False)
        self._corner_radius = 14.0
        self._glass_fill = QColor("#2A2D38")
        self._glass_border = QColor("#3A3D4A")
        self._glass_alpha = 242
        self._native_glass = False
        self._native_glass_is_liquid = False
        self._glass_view = None

        root = QVBoxLayout(self)
        root.setContentsMargins(12, 11, 12, 12)
        root.setSpacing(8)

        # Header
        hdr = QHBoxLayout()
        hdr.setContentsMargins(2, 0, 2, 0)
        hdr.setSpacing(6)

        self.title_lbl = QLabel("Notifications", self)
        self.title_lbl.setObjectName("NotifPopoverTitle")
        hdr.addWidget(self.title_lbl, 1)

        self.alert_btn = QPushButton("", self)
        self.alert_btn.setObjectName("NotifPopoverPill")
        self.alert_btn.setCheckable(True)
        self.alert_btn.setFixedSize(28, 24)
        self.alert_btn.setIconSize(QSize(14, 14))
        self.alert_btn.setCursor(Qt.CursorShape.PointingHandCursor)
        self.alert_btn.clicked.connect(self.manager.toggle_alert_mode)
        hdr.addWidget(self.alert_btn)

        self.clear_btn = QPushButton("Clear", self)
        self.clear_btn.setObjectName("NotifPopoverPill")
        self.clear_btn.setToolTip("Clear notification history")
        self.clear_btn.setCursor(Qt.CursorShape.PointingHandCursor)
        self.clear_btn.clicked.connect(self.manager.clear_history)
        hdr.addWidget(self.clear_btn)

        root.addLayout(hdr)

        # Muted hosts strip
        self.muted_strip = QFrame(self)
        self.muted_strip.setObjectName("NotifMutedStrip")
        self.muted_layout = QHBoxLayout(self.muted_strip)
        self.muted_layout.setContentsMargins(8, 5, 8, 5)
        self.muted_layout.setSpacing(6)
        self.muted_strip.hide()
        root.addWidget(self.muted_strip)

        # Scrollable feed
        self.scroll = QScrollArea(self)
        self.scroll.setObjectName("NotifPopoverScroll")
        self.scroll.setWidgetResizable(True)
        self.scroll.setFrameShape(QFrame.Shape.NoFrame)
        self.scroll.setHorizontalScrollBarPolicy(Qt.ScrollBarPolicy.ScrollBarAlwaysOff)

        self.feed_host = QWidget(self.scroll)
        self.feed_layout = QVBoxLayout(self.feed_host)
        self.feed_layout.setContentsMargins(0, 0, 2, 0)
        self.feed_layout.setSpacing(7)
        self.scroll.setWidget(self.feed_host)
        root.addWidget(self.scroll, 1)

        self.apply_theme()

    def showEvent(self, event) -> None:
        super().showEvent(event)
        self._install_native_glass()
        if sys.platform == "darwin":
            QTimer.singleShot(0, self._install_native_glass)

    def hideEvent(self, event) -> None:
        self._remove_native_glass()
        super().hideEvent(event)

    def _remove_native_glass(self) -> None:
        effect = self._glass_view
        self._glass_view = None
        self._native_glass = False
        self._native_glass_is_liquid = False
        self._glass_alpha = 246 if self.manager.dark_mode else 250
        if effect is not None:
            try:
                effect.removeFromSuperview()
            except Exception:
                pass

    def _install_native_glass(self) -> None:
        if sys.platform != "darwin" or not self.isVisible():
            return
        try:
            import objc
            import AppKit
            from AppKit import (
                NSAppearance,
                NSColor,
                NSVisualEffectBlendingModeBehindWindow,
                NSVisualEffectStateActive,
                NSVisualEffectView,
            )

            nsview = objc.objc_object(c_void_p=int(self.winId()))
            nswindow = nsview.window() if nsview is not None else None
            host = nsview.superview() if nsview is not None else None
            if nswindow is None or host is None:
                return

            nswindow.setOpaque_(False)
            nswindow.setBackgroundColor_(NSColor.clearColor())
            nswindow.setHasShadow_(True)
            appearance_name = (
                getattr(AppKit, "NSAppearanceNameDarkAqua", "NSAppearanceNameDarkAqua")
                if self.manager.dark_mode
                else getattr(AppKit, "NSAppearanceNameAqua", "NSAppearanceNameAqua")
            )
            appearance = NSAppearance.appearanceNamed_(appearance_name)
            if appearance is not None:
                nswindow.setAppearance_(appearance)

            frame = nsview.frame()
            below = getattr(AppKit, "NSWindowBelow", -1)
            autoresize = (
                getattr(AppKit, "NSViewWidthSizable", 2)
                | getattr(AppKit, "NSViewHeightSizable", 16)
            )

            effect = self._glass_view
            if effect is not None and (effect.superview() != host or effect.window() != nswindow):
                try:
                    effect.removeFromSuperview()
                except Exception:
                    pass
                effect = None
                self._glass_view = None

            if effect is None:
                is_liquid = False
                glass_cls = getattr(AppKit, "NSGlassEffectView", None)
                if glass_cls is not None:
                    try:
                        effect = glass_cls.alloc().initWithFrame_(frame)
                        if hasattr(effect, "setCornerRadius_"):
                            effect.setCornerRadius_(self._corner_radius)
                        is_liquid = True
                    except Exception:
                        effect = None
                if effect is None:
                    hud = getattr(
                        AppKit,
                        "NSVisualEffectMaterialHUDWindow",
                        getattr(AppKit, "NSVisualEffectMaterialMenu", 13),
                    )
                    effect = NSVisualEffectView.alloc().initWithFrame_(frame)
                    effect.setMaterial_(hud)
                    effect.setBlendingMode_(NSVisualEffectBlendingModeBehindWindow)
                    effect.setState_(NSVisualEffectStateActive)
                    if hasattr(effect, "setEmphasized_"):
                        effect.setEmphasized_(True)
                    effect.setWantsLayer_(True)
                    layer = effect.layer()
                    if layer is not None:
                        layer.setCornerRadius_(self._corner_radius)
                        layer.setMasksToBounds_(True)
                effect.setAutoresizingMask_(autoresize)
                # Insert as a sibling below QNSView so Qt widgets paint on top of the glass
                host.addSubview_positioned_relativeTo_(effect, below, nsview)
                self._glass_view = effect
                self._native_glass_is_liquid = is_liquid
            else:
                effect.setFrame_(frame)
                try:
                    subviews = host.subviews()
                    if subviews.indexOfObject_(effect) > subviews.indexOfObject_(nsview):
                        effect.removeFromSuperview()
                        host.addSubview_positioned_relativeTo_(effect, below, nsview)
                except Exception:
                    pass

            nswindow.invalidateShadow()
            self._native_glass = True
            self._glass_alpha = 0
            self.update()
        except Exception:
            self._native_glass = False
            self._native_glass_is_liquid = False
            self._glass_alpha = 246 if self.manager.dark_mode else 250

    def _sync_native_glass_frame(self) -> None:
        if self._glass_view is None or sys.platform != "darwin":
            return
        try:
            import objc

            nsview = objc.objc_object(c_void_p=int(self.winId()))
            if nsview is not None:
                self._glass_view.setFrame_(nsview.frame())
                nswindow = nsview.window()
                if nswindow is not None:
                    nswindow.invalidateShadow()
        except Exception:
            pass

    def resizeEvent(self, event) -> None:
        super().resizeEvent(event)
        self._sync_native_glass_frame()

    def paintEvent(self, _event) -> None:
        painter = QPainter(self)
        painter.setRenderHint(QPainter.RenderHint.Antialiasing)
        rect = QRectF(0.5, 0.5, max(1.0, self.width() - 1.0), max(1.0, self.height() - 1.0))
        path = QPainterPath()
        path.addRoundedRect(rect, self._corner_radius, self._corner_radius)
        dark = self.manager.dark_mode
        if self._glass_alpha > 0:
            fill = QColor(self._glass_fill)
            fill.setAlpha(self._glass_alpha)
            painter.setPen(Qt.PenStyle.NoPen)
            painter.setBrush(fill)
            painter.drawPath(path)
        if not self._native_glass_is_liquid:
            rim = QColor(self._glass_border)
            rim.setAlpha(90 if dark else 120)
            painter.setBrush(Qt.BrushStyle.NoBrush)
            painter.setPen(QPen(rim, 1.0))
            painter.drawPath(path)
        painter.end()

    def apply_theme(self) -> None:
        c = self.manager.colors
        dark = self.manager.dark_mode
        card_bg = c["alternate"] if dark else "#F7F8FB"
        self._glass_fill = QColor(c["surface"])
        self._glass_border = QColor(c["line"])
        if self._native_glass:
            self._glass_alpha = 0
            if self.isVisible():
                self._install_native_glass()
        else:
            self._glass_alpha = 246 if dark else 250
        self.setStyleSheet(f"""
            #NotifPopover {{
                background: transparent;
                border: none;
                border-radius: 14px;
            }}
            #NotifPopoverTitle {{
                color: {c["text"]};
                font-size: 14px;
                font-weight: 700;
                background: transparent;
            }}
            #NotifPopoverPill {{
                background: {c["button_bg"]};
                color: {c["text"]};
                border: 1px solid {c["button_border"]};
                border-radius: 7px;
                font-size: 11px;
                font-weight: 600;
                padding: 3px 6px;
            }}
            #NotifPopoverPill:hover {{
                background: {c["button_hover"]};
            }}
            #NotifPopoverPill:checked {{
                background: {c["accent"]};
                color: #FFFFFF;
                border-color: {c["accent"]};
            }}
            #NotifMutedStrip {{
                background: {card_bg};
                border: 1px solid {c["line"]};
                border-radius: 8px;
            }}
            #NotifPopoverScroll, #NotifPopoverScroll > QWidget > QWidget {{
                background: transparent;
            }}
            #NotifPopoverScroll QScrollBar:vertical {{
                background: transparent;
                width: 10px;
                margin: 2px;
            }}
            #NotifPopoverScroll QScrollBar::handle:vertical {{
                background: {c["line"]};
                border-radius: 4px;
                min-height: 24px;
            }}
            #NotifPopoverScroll QScrollBar::add-line:vertical,
            #NotifPopoverScroll QScrollBar::sub-line:vertical {{
                height: 0px;
            }}
            #NotifPopoverScroll QScrollBar::add-page:vertical,
            #NotifPopoverScroll QScrollBar::sub-page:vertical {{
                background: transparent;
            }}
            #NotifHistoryCard {{
                background: {card_bg};
                border: 1px solid {c["line"]};
                border-radius: 12px;
            }}
            #NotifHistoryCard:hover {{
                border-color: {c["accent"]};
            }}
            #NotifUnreadDot {{
                color: {c["accent"]};
                font-size: 9px;
                background: transparent;
            }}
            #NotifHistSource {{
                color: {c["muted"]};
                font-size: 11px;
                font-weight: 600;
                background: transparent;
            }}
            #NotifHistTime {{
                color: {c["quiet"]};
                font-size: 11px;
                background: transparent;
            }}
            #NotifHistTitle {{
                color: {c["text"]};
                font-size: 12.5px;
                font-weight: 700;
                background: transparent;
            }}
            #NotifHistBody {{
                color: {c["muted"]};
                font-size: 12px;
                background: transparent;
            }}
            #NotifHistClose {{
                background: transparent;
                color: {c["quiet"]};
                border: none;
                border-radius: 9px;
                font-size: 13px;
                font-weight: 600;
            }}
            #NotifHistClose:hover {{
                background: {c["button_hover"]};
                color: {c["text"]};
            }}
            #NotifEmptyTitle {{
                color: {c["text"]};
                font-size: 13px;
                font-weight: 600;
            }}
            #NotifEmptySub {{
                color: {c["muted"]};
                font-size: 11.5px;
            }}
        """)
        self.refresh_contents()

    def _sync_alert_btn(self) -> None:
        dnd = bool(self.manager.dnd)
        color = self.manager.colors["text"]
        self.alert_btn.setChecked(dnd)
        self.alert_btn.setIcon(make_ui_icon("bell_off" if dnd else "bell", color, 14))
        if dnd:
            self.alert_btn.setToolTip("Do Not Disturb is on — click for sound and banners")
            self.alert_btn.setAccessibleName("Turn off Do Not Disturb")
        else:
            self.alert_btn.setToolTip("Sound on — click for Do Not Disturb")
            self.alert_btn.setAccessibleName("Turn on Do Not Disturb")

    def refresh_contents(self) -> None:
        self._sync_alert_btn()
        self.clear_btn.setEnabled(bool(self.manager.history))

        # Rebuild muted strip
        while self.muted_layout.count():
            w = self.muted_layout.takeAt(0).widget()
            if w is not None:
                w.deleteLater()
        muted = self.manager.active_muted_hosts()
        if muted:
            lbl = QLabel("Muted:", self.muted_strip)
            lbl.setObjectName("NotifHistSource")
            self.muted_layout.addWidget(lbl)
            for host in muted[:3]:
                chip = QPushButton(f"{host} ×", self.muted_strip)
                chip.setObjectName("NotifPopoverPill")
                chip.setCursor(Qt.CursorShape.PointingHandCursor)
                chip.clicked.connect(lambda _=False, h=host: self.manager.unmute_host(h))
                self.muted_layout.addWidget(chip)
            self.muted_layout.addStretch(1)
            self.muted_strip.show()
        else:
            self.muted_strip.hide()

        # Rebuild feed
        while self.feed_layout.count():
            item = self.feed_layout.takeAt(0)
            w = item.widget()
            if w is not None:
                w.deleteLater()

        if not self.manager.history:
            empty = QWidget(self.feed_host)
            el = QVBoxLayout(empty)
            el.setContentsMargins(16, 36, 16, 36)
            el.setSpacing(6)
            el.setAlignment(Qt.AlignmentFlag.AlignCenter)
            t = QLabel("No Notifications", empty)
            t.setObjectName("NotifEmptyTitle")
            t.setAlignment(Qt.AlignmentFlag.AlignCenter)
            s = QLabel("Rich alerts from File Cleaner and websites\nyou allow will appear here with previews.", empty)
            s.setObjectName("NotifEmptySub")
            s.setAlignment(Qt.AlignmentFlag.AlignCenter)
            s.setWordWrap(True)
            el.addWidget(t)
            el.addWidget(s)
            self.feed_layout.addWidget(empty)
        else:
            for item in self.manager.history:
                self.feed_layout.addWidget(_HistoryCard(self.manager, item, self.feed_host))
            self.feed_layout.addStretch(1)

        desired_h = min(540, max(210, 110 + len(self.manager.history) * 98))
        if not self.manager.history:
            desired_h = 220
        self.setFixedHeight(desired_h)


class NotificationCenterManager(QObject):
    """Central macOS-caliber notification coordinator for File Cleaner & Chromium WebEngine."""

    def __init__(self, app):
        super().__init__(app)
        self.app = app
        self.prefs_path = Path.home() / "Library" / "Application Support" / APP_ID / "notifications.json"
        self.dnd = False
        self.sound_enabled = True
        self.sound_name = "Glass"
        self.muted_hosts: set[str] = set()
        self.snoozed_hosts: dict[str, float] = {}
        self._load_prefs()

        self.history: list[NotificationItem] = []
        self.visible_banners: list[NotificationBannerWindow] = []
        self._clear_pill: _ClearAllPillWindow | None = None
        self._popover: NotificationCenterPopover | None = None
        self._bell_button: NotificationBellButton | None = None

        self._net = QNetworkAccessManager(self)
        self._pending_replies: set[QNetworkReply] = set()
        self._image_cache: OrderedDict[str, QPixmap] = OrderedDict()

        self._age_timer = QTimer(self)
        self._age_timer.setInterval(15_000)
        self._age_timer.timeout.connect(self._refresh_timestamps)
        self._age_timer.start()

        self._app_icon_pixmap = self._load_app_icon_pixmap()

    @property
    def colors(self) -> dict:
        return self.app.colors

    @property
    def dark_mode(self) -> bool:
        return bool(self.app.dark_mode)

    @staticmethod
    def _load_app_icon_pixmap() -> QPixmap | None:
        try:
            icns = Path(__file__).resolve().parent / "FileCleaner.icns"
            if icns.is_file():
                icon = QIcon(str(icns))
                pix = icon.pixmap(96, 96)
                if not pix.isNull():
                    return pix
        except Exception:
            pass
        return None

    def _load_prefs(self) -> None:
        data = read_json(self.prefs_path)
        if not isinstance(data, dict):
            return
        self.dnd = bool(data.get("dnd", False))
        self.sound_enabled = bool(data.get("sound_enabled", True))
        self.sound_name = str(data.get("sound_name") or "Glass")
        muted = data.get("muted_hosts")
        if isinstance(muted, list):
            self.muted_hosts = {str(h).lower() for h in muted if h}
        snoozed = data.get("snoozed_hosts")
        if isinstance(snoozed, dict):
            now = time.time()
            self.snoozed_hosts = {
                str(k).lower(): float(v)
                for k, v in snoozed.items()
                if isinstance(v, (int, float)) and float(v) > now
            }

    def _save_prefs(self) -> None:
        write_json(
            self.prefs_path,
            {
                "dnd": self.dnd,
                "sound_enabled": self.sound_enabled,
                "sound_name": self.sound_name,
                "muted_hosts": sorted(self.muted_hosts),
                "snoozed_hosts": self.snoozed_hosts,
            },
        )

    def attach_bell_button(self, button: NotificationBellButton) -> None:
        self._bell_button = button
        self._sync_bell_button()

    def _unread_count(self) -> int:
        return sum(1 for item in self.history if not item.read)

    def _sync_bell_button(self) -> None:
        if self._bell_button is None:
            return
        try:
            self._bell_button.set_state(
                unread=self._unread_count(),
                dnd=self.dnd,
                color=self.colors["text"],
            )
        except RuntimeError:
            self._bell_button = None

    def apply_theme(self) -> None:
        self._sync_bell_button()
        for banner in list(self.visible_banners):
            banner.apply_theme()
        if self._clear_pill is not None:
            self._clear_pill.apply_theme()
        if self._popover is not None:
            self._popover.apply_theme()

    def toggle_dnd(self) -> None:
        self.dnd = not self.dnd
        self._save_prefs()
        self._sync_bell_button()
        if self._popover is not None and self._popover.isVisible():
            self._popover.refresh_contents()

    def toggle_sound(self) -> None:
        self.sound_enabled = not self.sound_enabled
        self._save_prefs()
        if self._popover is not None and self._popover.isVisible():
            self._popover.refresh_contents()

    def toggle_alert_mode(self) -> None:
        self.dnd = not self.dnd
        self.sound_enabled = not self.dnd
        self._save_prefs()
        self._sync_bell_button()
        if self._popover is not None and self._popover.isVisible():
            self._popover.refresh_contents()

    def is_host_muted(self, host: str) -> bool:
        h = (host or "").lower()
        if not h or h in ("file-cleaner", "local-file"):
            return False
        if h in self.muted_hosts:
            return True
        until = self.snoozed_hosts.get(h, 0.0)
        if until > time.time():
            return True
        if h in self.snoozed_hosts:
            self.snoozed_hosts.pop(h, None)
            self._save_prefs()
        return False

    def active_muted_hosts(self) -> list[str]:
        now = time.time()
        snoozed = [h for h, until in self.snoozed_hosts.items() if until > now]
        return sorted(self.muted_hosts | set(snoozed))

    def mute_host(self, host: str) -> None:
        h = (host or "").lower()
        if not h:
            return
        self.muted_hosts.add(h)
        self._save_prefs()
        for b in list(self.visible_banners):
            if b.item.host == h:
                self.dismiss_banner(b.item.uid, user_closed=True)
        if self._popover is not None and self._popover.isVisible():
            self._popover.refresh_contents()

    def snooze_host(self, host: str, seconds: int = 3600) -> None:
        h = (host or "").lower()
        if not h:
            return
        self.snoozed_hosts[h] = time.time() + max(60, int(seconds))
        self._save_prefs()
        for b in list(self.visible_banners):
            if b.item.host == h:
                self.dismiss_banner(b.item.uid, user_closed=True)
        if self._popover is not None and self._popover.isVisible():
            self._popover.refresh_contents()

    def unmute_host(self, host: str) -> None:
        h = (host or "").lower()
        self.muted_hosts.discard(h)
        self.snoozed_hosts.pop(h, None)
        self._save_prefs()
        if self._popover is not None and self._popover.isVisible():
            self._popover.refresh_contents()

    # ------------------------------------------------------------------
    # Public Notification Dispatch
    # ------------------------------------------------------------------

    def notify(
        self,
        title: str,
        message: str = "",
        *,
        subtitle: str = "File Cleaner",
        origin: str = "app://file-cleaner",
        tag: str = "",
        icon_pixmap: QPixmap | None = None,
        badge_pixmap: QPixmap | None = None,
        image_pixmap: QPixmap | None = None,
        image_url: str = "",
        icon_url: str = "",
        badge_url: str = "",
        file_path: Path | None = None,
        actions: list[NotificationAction] | None = None,
        silent: bool = False,
        require_interaction: bool = False,
        rtl: bool = False,
        on_click: Callable[[], None] | None = None,
        on_close: Callable[[], None] | None = None,
        tab_id: str | None = None,
    ) -> NotificationItem | None:
        host = _extract_host(origin)
        if self.is_host_muted(host):
            return None

        if file_path is not None:
            f_icon, f_hero = load_local_file_preview(Path(file_path))
            if icon_pixmap is None:
                icon_pixmap = f_icon
            if image_pixmap is None:
                image_pixmap = f_hero

        if icon_pixmap is None:
            icon_pixmap = self._app_icon_pixmap
        elif badge_pixmap is None and origin.startswith("app://"):
            badge_pixmap = self._app_icon_pixmap

        item = NotificationItem(
            uid=uuid.uuid4().hex,
            title=str(title or ""),
            message=str(message or ""),
            subtitle=str(subtitle or _friendly_source(origin)),
            origin=origin,
            host=host,
            tag=str(tag or ""),
            timestamp=time.time(),
            icon_pixmap=icon_pixmap,
            badge_pixmap=badge_pixmap,
            image_pixmap=image_pixmap,
            icon_url=str(icon_url or ""),
            image_url=str(image_url or ""),
            badge_url=str(badge_url or ""),
            actions=list(actions or []),
            silent=bool(silent),
            require_interaction=bool(require_interaction),
            rtl=bool(rtl),
            on_click=on_click,
            on_close=on_close,
            tab_id=tab_id,
        )
        self._dispatch_item(item)
        return item

    def present_web_notification(
        self,
        notification,
        *,
        browser,
        meta: dict | None = None,
        tab=None,
    ) -> None:
        """QtWebEngine QWebEngineProfile.setNotificationPresenter callback."""
        try:
            origin_url = notification.origin()
            origin = origin_url.toString() if hasattr(origin_url, "toString") else str(origin_url or "")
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

        host = _extract_host(origin)
        if self.is_host_muted(host):
            try:
                notification.close()
            except Exception:
                pass
            return

        meta = meta or {}
        if not tag and meta.get("tag"):
            tag = str(meta.get("tag") or "")
        if not message and meta.get("body"):
            message = str(meta.get("body") or "")

        web_icon_pix: QPixmap | None = None
        try:
            qimg = notification.icon()
            if isinstance(qimg, QImage) and not qimg.isNull():
                web_icon_pix = QPixmap.fromImage(qimg)
        except Exception:
            web_icon_pix = None

        tab_favicon_pix: QPixmap | None = None
        tab_id = getattr(tab, "tab_id", None) if tab is not None else None
        if tab is not None and hasattr(tab, "site_icon") and not tab.site_icon.isNull():
            tab_favicon_pix = tab.site_icon.pixmap(64, 64)

        if web_icon_pix is not None and not web_icon_pix.isNull():
            avatar_pix = web_icon_pix
            badge_pix = tab_favicon_pix or self._app_icon_pixmap
        else:
            avatar_pix = tab_favicon_pix
            badge_pix = self._app_icon_pixmap

        rtl = False
        try:
            rtl = notification.direction() == Qt.LayoutDirection.RightToLeft
        except Exception:
            rtl = str(meta.get("dir", "")).lower() == "rtl"

        actions: list[NotificationAction] = []
        raw_actions = meta.get("actions") if isinstance(meta.get("actions"), list) else []
        for idx, act in enumerate(raw_actions[:3]):
            if not isinstance(act, dict):
                continue
            atitle = str(act.get("title") or act.get("action") or "").strip()
            aid = str(act.get("action") or f"action-{idx}")
            if atitle:
                actions.append(NotificationAction(action_id=aid, title=atitle, primary=(idx == 0)))

        page_title = str(meta.get("pageTitle") or "")
        subtitle = _friendly_source(origin, page_title=page_title)
        tab_id_copy = tab_id

        def _activate_web() -> None:
            try:
                notification.click()
            except RuntimeError:
                pass
            if browser is not None and hasattr(browser, "focus_tab_for_origin"):
                browser.focus_tab_for_origin(origin, tab_id=tab_id_copy)

        def _close_web() -> None:
            try:
                notification.close()
            except RuntimeError:
                pass

        item = NotificationItem(
            uid=uuid.uuid4().hex,
            title=title or subtitle,
            message=message,
            subtitle=subtitle,
            origin=origin or "https://web",
            host=host,
            tag=tag,
            timestamp=time.time(),
            icon_pixmap=avatar_pix,
            badge_pixmap=badge_pix,
            image_pixmap=None,
            icon_url=str(meta.get("icon") or "") if avatar_pix is None else "",
            image_url=str(meta.get("image") or ""),
            badge_url=str(meta.get("badge") or ""),
            actions=actions,
            silent=bool(meta.get("silent", False)),
            require_interaction=bool(meta.get("requireInteraction", False)),
            rtl=rtl,
            on_click=_activate_web,
            on_close=_close_web,
            web_notification=notification,
            tab_id=tab_id_copy,
        )

        if hasattr(notification, "closed"):
            try:
                notification.closed.connect(lambda uid=item.uid: self._on_web_closed(uid))
            except Exception:
                pass

        try:
            notification.show()
        except RuntimeError:
            pass

        self._dispatch_item(item)

    def _on_web_closed(self, uid: str) -> None:
        self.dismiss_banner(uid, user_closed=False)

    def _dispatch_item(self, item: NotificationItem) -> None:
        # Tag replacement in history + visible banner
        replaced_banner: NotificationBannerWindow | None = None
        if item.tag:
            for idx, old in enumerate(self.history):
                if old.origin == item.origin and old.tag == item.tag:
                    item.uid = old.uid
                    self.history[idx] = item
                    break
            else:
                self.history.insert(0, item)
            for banner in self.visible_banners:
                if not banner._closing and banner.item.origin == item.origin and banner.item.tag == item.tag:
                    replaced_banner = banner
                    break
        else:
            self.history.insert(0, item)

        if len(self.history) > _MAX_HISTORY:
            for stale in self.history[_MAX_HISTORY:]:
                stale.web_notification = None
            self.history = self.history[:_MAX_HISTORY]

        self._fetch_item_media(item)

        if not self.dnd:
            if replaced_banner is not None:
                replaced_banner.update_item(item, reset_timer=True)
                self.reflow_banners()
            else:
                self._show_banner(item)
            if self.sound_enabled and not item.silent:
                _play_macos_sound(self.sound_name)

        self._sync_bell_button()
        if self._popover is not None and self._popover.isVisible():
            self._popover.refresh_contents()

    # ------------------------------------------------------------------
    # Async Image / Data-URI / Local File Loading
    # ------------------------------------------------------------------

    def _fetch_item_media(self, item: NotificationItem) -> None:
        for attr_url, attr_pix in (
            ("image_url", "image_pixmap"),
            ("icon_url", "icon_pixmap"),
            ("badge_url", "badge_pixmap"),
        ):
            url = getattr(item, attr_url, "")
            if not url or getattr(item, attr_pix) is not None:
                continue
            self._resolve_media_url(url, item, attr_pix)

    def _resolve_media_url(self, raw_url: str, item: NotificationItem, target_attr: str) -> None:
        if raw_url in self._image_cache:
            pix = self._image_cache[raw_url]
            self._image_cache.move_to_end(raw_url)
            setattr(item, target_attr, pix)
            self._on_item_media_updated(item)
            return

        if raw_url.startswith("data:image/"):
            pix = self._decode_data_uri(raw_url)
            if pix is not None:
                self._cache_pixmap(raw_url, pix)
                setattr(item, target_attr, pix)
                self._on_item_media_updated(item)
            return

        qurl = QUrl(raw_url)
        if qurl.isLocalFile():
            local_path = Path(qurl.toLocalFile())
            if local_path.is_file():
                pix = QPixmap(str(local_path))
                if not pix.isNull():
                    self._cache_pixmap(raw_url, pix)
                    setattr(item, target_attr, pix)
                    self._on_item_media_updated(item)
            return

        if qurl.scheme().lower() not in ("http", "https"):
            return

        req = QNetworkRequest(qurl)
        req.setTransferTimeout(6000)
        reply = self._net.get(req)
        self._pending_replies.add(reply)

        def _done(r=reply, u=raw_url, target_item=item, attr=target_attr):
            self._pending_replies.discard(r)
            try:
                if r.error() == QNetworkReply.NetworkError.NoError:
                    data = r.read(_IMAGE_MAX_BYTES + 1)
                    if len(data) <= _IMAGE_MAX_BYTES:
                        pix = QPixmap()
                        if pix.loadFromData(bytes(data)):
                            self._cache_pixmap(u, pix)
                            setattr(target_item, attr, pix)
                            self._on_item_media_updated(target_item)
            finally:
                r.deleteLater()

        reply.finished.connect(_done)

    @staticmethod
    def _decode_data_uri(uri: str) -> QPixmap | None:
        try:
            header, payload = uri.split(",", 1)
            if ";base64" not in header.lower():
                return None
            raw = base64.b64decode(payload, validate=False)
            if len(raw) > _IMAGE_MAX_BYTES:
                return None
            pix = QPixmap()
            return pix if pix.loadFromData(raw) else None
        except Exception:
            return None

    def _cache_pixmap(self, key: str, pix: QPixmap) -> None:
        self._image_cache[key] = pix
        self._image_cache.move_to_end(key)
        while len(self._image_cache) > _IMAGE_CACHE_LIMIT:
            self._image_cache.popitem(last=False)

    def _on_item_media_updated(self, item: NotificationItem) -> None:
        for banner in self.visible_banners:
            if banner.item.uid == item.uid:
                banner.update_item(item, reset_timer=False)
                self.reflow_banners()
                break
        if self._popover is not None and self._popover.isVisible():
            self._popover.refresh_contents()

    # ------------------------------------------------------------------
    # Floating Banner Stack Layout & Lifecycle
    # ------------------------------------------------------------------

    def _target_screen_geometry(self) -> QRect:
        screen = None
        try:
            screen = QGuiApplication.screenAt(self.app.frameGeometry().center())
        except Exception:
            screen = None
        if screen is None:
            screen = QApplication.primaryScreen()
        if screen is not None:
            return screen.availableGeometry()
        return QRect(0, 0, 1440, 900)

    def _show_banner(self, item: NotificationItem) -> None:
        while len(self.visible_banners) >= _MAX_VISIBLE_BANNERS:
            oldest = self.visible_banners[-1]
            self.dismiss_banner(oldest.item.uid, user_closed=False)

        banner = NotificationBannerWindow(self, item)
        self.visible_banners.insert(0, banner)

        geom = self._target_screen_geometry()
        x = geom.right() - banner.width() - 12
        y = geom.top() + 12 + (32 if len(self.visible_banners) >= 2 else 0)
        banner.animate_enter(QPoint(x, y))
        self.reflow_banners()

    def reflow_banners(self) -> None:
        if not self.visible_banners:
            if self._clear_pill is not None:
                self._clear_pill.hide()
            return

        geom = self._target_screen_geometry()
        show_pill = len(self.visible_banners) >= 2
        y = geom.top() + 12

        if show_pill:
            if self._clear_pill is None:
                self._clear_pill = _ClearAllPillWindow(self)
            self._clear_pill.apply_theme()
            px = geom.right() - self._clear_pill.width() - 18
            self._clear_pill.move(px, y)
            self._clear_pill.show()
            self._clear_pill.raise_()
            y += self._clear_pill.height() + 6
        elif self._clear_pill is not None:
            self._clear_pill.hide()

        for banner in self.visible_banners:
            if banner._closing:
                continue
            bx = geom.right() - banner.width() - 12
            target = QPoint(bx, y)
            if banner.isVisible() and banner.pos() != target:
                banner.animate_move_to(target)
            y += banner.height() + 6

    def dismiss_banner(self, uid: str, *, user_closed: bool = False) -> None:
        target: NotificationBannerWindow | None = None
        for b in self.visible_banners:
            if b.item.uid == uid:
                target = b
                break
        if target is None:
            return

        if user_closed and callable(target.item.on_close):
            try:
                target.item.on_close()
            except Exception:
                pass
        target.item.dismissed = True
        target.item.web_notification = None

        def _finalize(win=target):
            if win in self.visible_banners:
                self.visible_banners.remove(win)
            win.close()
            win.deleteLater()
            self.reflow_banners()

        target.animate_exit(_finalize)

    def dismiss_all_banners(self) -> None:
        for b in list(self.visible_banners):
            self.dismiss_banner(b.item.uid, user_closed=True)

    def activate_item(self, item: NotificationItem) -> None:
        item.read = True
        self._sync_bell_button()
        _activate_macos_app()
        try:
            if self.app.isMinimized():
                self.app.showNormal()
            self.app.raise_()
            self.app.activateWindow()
        except Exception:
            pass
        if callable(item.on_click):
            try:
                item.on_click()
            except Exception:
                pass
        if self._popover is not None and self._popover.isVisible():
            self._popover.hide()
        self.dismiss_banner(item.uid, user_closed=False)

    # ------------------------------------------------------------------
    # Notification Center Popover & History
    # ------------------------------------------------------------------

    def toggle_popover(self, anchor: QWidget | None = None) -> None:
        if self._popover is not None and self._popover.isVisible():
            self._popover.hide()
            return
        if not self.history:
            self.toggle_alert_mode()
            return
        self.show_popover(anchor=anchor)

    def show_popover(self, anchor: QWidget | None = None) -> None:
        if self._popover is None:
            self._popover = NotificationCenterPopover(self)
        for item in self.history:
            item.read = True
        self._sync_bell_button()
        self._popover.refresh_contents()

        ref = anchor or self._bell_button
        screen_rect = self._target_screen_geometry()
        pop_w = self._popover.width()
        pop_h = self._popover.height()
        if ref is not None and ref.isVisible():
            g = ref.mapToGlobal(ref.rect().bottomRight())
            x = g.x() - pop_w
            y = g.y() + 6
        else:
            x = self.app.geometry().right() - pop_w - 14
            y = self.app.geometry().top() + 54

        x = max(screen_rect.left() + 8, min(x, screen_rect.right() - pop_w - 8))
        y = max(screen_rect.top() + 8, min(y, screen_rect.bottom() - pop_h - 8))
        self._popover.move(x, y)
        self._popover.show()
        self._popover.raise_()

    def remove_history_item(self, uid: str) -> None:
        self.dismiss_banner(uid, user_closed=True)
        self.history = [it for it in self.history if it.uid != uid]
        self._sync_bell_button()
        if self._popover is not None and self._popover.isVisible():
            if not self.history:
                self._popover.hide()
            else:
                self._popover.refresh_contents()

    def clear_history(self) -> None:
        self.dismiss_all_banners()
        for it in self.history:
            it.web_notification = None
        self.history.clear()
        self._sync_bell_button()
        if self._popover is not None and self._popover.isVisible():
            self._popover.hide()

    def _refresh_timestamps(self) -> None:
        for b in self.visible_banners:
            b.refresh_timestamp()
        if self._popover is not None and self._popover.isVisible():
            self._popover.refresh_contents()

    # ------------------------------------------------------------------
    # Rich Test Notification (Hero Preview Image + Avatar + Actions)
    # ------------------------------------------------------------------

    def send_test_notification(self) -> None:
        dpr = 2
        w, h = 330, 148
        hero = QPixmap(w * dpr, h * dpr)
        hero.setDevicePixelRatio(dpr)
        painter = QPainter(hero)
        painter.setRenderHint(QPainter.RenderHint.Antialiasing)

        grad = QLinearGradient(0, 0, w, h)
        grad.setColorAt(0.0, QColor("#1D4ED8"))
        grad.setColorAt(0.55, QColor("#6D28D9"))
        grad.setColorAt(1.0, QColor("#0F172A"))
        painter.fillRect(QRectF(0, 0, w, h), grad)

        # Subtle decorative rings
        painter.setPen(QPen(QColor(255, 255, 255, 36), 1.5))
        painter.setBrush(QColor(255, 255, 255, 18))
        painter.drawEllipse(QRectF(214, -22, 130, 130))
        painter.drawEllipse(QRectF(248, 44, 96, 96))

        f_tag = QFont()
        f_tag.setPointSize(10)
        f_tag.setWeight(QFont.Weight.Bold)
        painter.setFont(f_tag)
        painter.setPen(QColor(191, 219, 254))
        painter.drawText(QRectF(18, 22, w - 36, 18), Qt.AlignmentFlag.AlignLeft, "RICH IMAGE NOTIFICATION")

        f_big = QFont()
        f_big.setPointSize(17)
        f_big.setWeight(QFont.Weight.Bold)
        painter.setFont(f_big)
        painter.setPen(QColor(255, 255, 255))
        painter.drawText(QRectF(18, 48, w - 36, 30), Qt.AlignmentFlag.AlignLeft, "File Cleaner Preview Ready")

        f_sub = QFont()
        f_sub.setPointSize(11)
        painter.setFont(f_sub)
        painter.setPen(QColor(226, 232, 240, 220))
        painter.drawText(
            QRectF(18, 82, w - 36, 44),
            Qt.AlignmentFlag.AlignLeft | Qt.TextFlag.TextWordWrap,
            "Supports hero images, site badges, interactive action buttons, swipe-to-dismiss, and Do Not Disturb.",
        )
        painter.end()

        if self._popover is not None and self._popover.isVisible():
            self._popover.hide()

        self.notify(
            "Rich macOS-Style Notifications Active",
            "Banners now render hero preview images, sender avatars with corner badges, and interactive actions.",
            subtitle="File Cleaner",
            origin="app://file-cleaner/test",
            tag="fc-test-notification",
            image_pixmap=hero,
            actions=[
                NotificationAction("open_nc", "Notification Center", callback=self.show_popover, primary=True),
                NotificationAction("ok", "Got It", callback=lambda: None),
            ],
        )

    # ------------------------------------------------------------------
    # Teardown
    # ------------------------------------------------------------------

    def cleanup(self) -> None:
        self._age_timer.stop()
        for reply in list(self._pending_replies):
            try:
                reply.abort()
                reply.deleteLater()
            except Exception:
                pass
        self._pending_replies.clear()

        for banner in list(self.visible_banners):
            try:
                banner._tick_timer.stop()
                banner.item.web_notification = None
                banner.close()
                banner.deleteLater()
            except Exception:
                pass
        self.visible_banners.clear()

        if self._clear_pill is not None:
            self._clear_pill.close()
            self._clear_pill.deleteLater()
            self._clear_pill = None
        if self._popover is not None:
            self._popover.close()
            self._popover.deleteLater()
            self._popover = None
        for item in self.history:
            item.web_notification = None
