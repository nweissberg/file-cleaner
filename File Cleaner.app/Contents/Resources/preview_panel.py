"""Fast inline Preview Sidebar for File Cleaner.

Supports:
- Single-item & multi-item proportional grid preview
- Cursor-anchored zoom & pan (wheel + macOS trackpad pinch) on images, GIFs, and PDF thumbnails
- Interactive video & audio playback in both single view and grid tiles (single active audio focus)
- Interactive embedded Imaginy 3D WebView iframes in both single view and grid tiles
- Multi-page PDFs, text/code, folders, and native macOS QuickLook thumbnails
"""

import base64
import codecs
from collections import Counter, deque
from concurrent.futures import ThreadPoolExecutor
import ctypes
from datetime import datetime
try:
    import grp
except ImportError:
    grp = None
import html
import json
import math
import os
from pathlib import Path
import plistlib
try:
    import pwd
except ImportError:
    pwd = None
from queue import Empty, SimpleQueue
import re
try:
    import resource
except ImportError:
    resource = None
import stat
import subprocess
import sys
import tempfile
import threading
from time import monotonic
import urllib.parse
import zipfile

from PySide6.QtCore import (
    QBuffer, QByteArray, QEvent, QIODevice, QObject, QPoint, QPointF, QProcess, QRect, QRectF, QSize, Qt, QTemporaryDir, QTimer, QUrl, Signal,
)
from PySide6.QtGui import (
    QBrush, QColor, QFont, QFontMetrics, QIcon, QImage, QImageReader, QKeySequence, QMovie, QPainter, QPen, QPixmap,
    QShortcut, QSyntaxHighlighter, QTextCharFormat, QTextCursor,
)

# Cap any single decoded image allocation to 64 MB so giant/corrupt images cannot freeze macOS.
try:
    QImageReader.setAllocationLimit(64)
except Exception:
    pass
from PySide6.QtWidgets import (
    QAbstractItemView,
    QApplication,
    QFrame,
    QGridLayout,
    QHeaderView,
    QHBoxLayout,
    QLabel,
    QListView,
    QListWidget,
    QListWidgetItem,
    QMenu,
    QPlainTextEdit,
    QPushButton,
    QScrollArea,
    QSizePolicy,
    QSlider,
    QSplitter,
    QStackedWidget,
    QTextBrowser,
    QTextEdit,
    QTreeWidget,
    QTreeWidgetItem,
    QVBoxLayout,
    QWidget,
)
from ui_widgets import ResponsiveBarController, ResponsiveButton, SplitResizeSplitter, natural_name, start_file_drag

try:
    from pygments import highlight as pygments_highlight
    from pygments.formatters import HtmlFormatter
    from pygments.lexers import TextLexer, get_lexer_by_name, get_lexer_for_filename
    from pygments.style import Style as PygmentsStyle
    from pygments.styles import get_style_by_name
    from pygments.token import Comment as PygComment, Name as PygName, Operator as PygOperator
    from pygments.util import ClassNotFound
except ImportError:
    pygments_highlight = None
    HtmlFormatter = None
    TextLexer = None
    get_lexer_by_name = None
    get_lexer_for_filename = None
    PygmentsStyle = None
    get_style_by_name = None
    PygComment = None
    PygName = None
    PygOperator = None
    ClassNotFound = Exception

try:
    from PySide6.QtWebEngineWidgets import QWebEngineView
    from PySide6.QtWebEngineCore import QWebEnginePage, QWebEngineSettings
    try:
        from PySide6.QtWebEngineCore import QWebEnginePermission
    except ImportError:
        QWebEnginePermission = None
except ImportError:
    QWebEngineView = None
    QWebEnginePage = None
    QWebEngineSettings = None
    QWebEnginePermission = None

try:
    from PySide6.QtPdf import QPdfDocument
    from PySide6.QtPdfWidgets import QPdfView
except ImportError:
    QPdfDocument = None
    QPdfView = None

try:
    from PySide6.QtMultimedia import QAudioOutput, QMediaMetaData, QMediaPlayer
    from PySide6.QtMultimediaWidgets import QVideoWidget
except ImportError:
    QAudioOutput = None
    QMediaMetaData = None
    QMediaPlayer = None
    QVideoWidget = None

from archive_preview import ARCHIVE_SUFFIXES, PREVIEW_LIMIT, THUMBNAIL_MEMBER_LIMIT
from platform_utils import open_path as _platform_open_path
from image_exif import image_exif_text
from skeleton import SkeletonTile
from scanner import Scan, Size, folder_size, folder_stamp
from storage import format_size
from code_beautifier import beautify_code
from pointer_lock import install_pointer_lock_on_view
from web_browser import ChromiumBrowserWidget, HTML_WEB_EXTENSIONS, LocalHtmlPreviewWidget
from data_preview import (
    DATABASE_EXTENSIONS,
    SQLITE_MAGIC,
    is_binary_plist_header,
    is_sqlite_header,
    render_binary_plist_html,
    render_binary_tile_html,
    render_binary_visual_sections,
    render_color_hex_table,
    render_plist_tile_html,
    render_sqlite_preview_html,
)


from preview_renderers import (
    ANIMATED_EXTENSIONS,
    AUDIO_EXTENSIONS,
    BIN_SAMPLE_BYTES,
    CODE_EXTENSIONS,
    DOCUMENT_EXTENSIONS,
    DOCUMENT_FILENAMES,
    FILE_KINDS,
    IMAGINY_3D_EXTENSIONS,
    IMAGINY_ZIP_INNER_EXTENSIONS,
    IMAGE_EXTENSIONS,
    PDF_EXTENSIONS,
    PROSE_EXTENSIONS,
    QUICK_LOOK_DOCUMENT_EXTENSIONS,
    QUICK_LOOK_DOCUMENT_PACKAGES,
    TEXT_EXTENSIONS,
    TEXT_FILENAMES,
    VIDEO_EXTENSIONS,
    _EXPLICIT_CODE_LEXERS,
    _decode_bin_text,
    _detect_link_kind,
    _embedded_bin_strings,
    _fmt_date,
    _get_code_pygments_style,
    _inspect_link,
    _is_binary_executable_or_lowlevel,
    _is_imaginy_3d_file,
    _is_readable_text_file,
    _render_binary_preview_html,
    _render_code_html,
    _render_link_inspector_html,
    _render_markdown_preview_html,
    file_kind,
    is_fast_imaginy_3d_path,
)


def _configure_web_view(view):
    view.setFocusPolicy(Qt.FocusPolicy.ClickFocus)
    page = install_pointer_lock_on_view(view) or view.page()
    try:
        import browser_privacy
        browser_privacy.attach_direct_proxy_auth(page)
    except Exception:
        pass
    page.setBackgroundColor(QColor("#111620"))
    settings = view.settings()
    if QWebEngineSettings is not None:
        settings.setAttribute(QWebEngineSettings.WebAttribute.WebGLEnabled, True)
        settings.setAttribute(QWebEngineSettings.WebAttribute.Accelerated2dCanvasEnabled, True)
        settings.setAttribute(QWebEngineSettings.WebAttribute.LocalContentCanAccessRemoteUrls, True)
        settings.setAttribute(QWebEngineSettings.WebAttribute.FullScreenSupportEnabled, True)

    # Grant HTML5 Pointer Lock (MouseLock) so playable Imaginy 3D scenes can capture the mouse on click
    if QWebEnginePage is not None:
        def _on_feature_permission(origin, feature, p=page):
            if feature == QWebEnginePage.Feature.MouseLock:
                p.setFeaturePermission(
                    origin,
                    feature,
                    QWebEnginePage.PermissionPolicy.PermissionGrantedByUser,
                )

        page.featurePermissionRequested.connect(_on_feature_permission)

    if QWebEnginePermission is not None and hasattr(page, "permissionRequested"):
        def _on_permission_requested(permission):
            if permission.permissionType() == QWebEnginePermission.PermissionType.MouseLock:
                permission.grant()

        page.permissionRequested.connect(_on_permission_requested)


class _ZoomableImageWidget(QWidget):
    """Cursor-anchored zoomable & pannable image/GIF canvas (wheel + macOS trackpad pinch)."""

    MIN_ZOOM = 1.0
    MAX_ZOOM = 12.0

    def __init__(self, parent=None, on_double_click=None, scroll_parent_fn=None, drag_path_fn=None):
        super().__init__(parent)
        self.setObjectName("PreviewImageCanvas")
        self.setMinimumSize(40, 40)
        self.setFocusPolicy(Qt.FocusPolicy.ClickFocus)
        self.setMouseTracking(True)
        self._pixmap: QPixmap | None = None
        self._movie: QMovie | None = None
        self._zoom = 1.0
        self._pan = QPointF(0.0, 0.0)
        self._dragging = False
        self._drag_last = QPointF(0.0, 0.0)
        self._file_drag_start = None
        self._on_double_click = on_double_click
        self._scroll_parent_fn = scroll_parent_fn
        self._drag_path_fn = drag_path_fn

    def clear_media(self):
        if self._movie is not None:
            self._movie.stop()
            self._movie.deleteLater()
            self._movie = None
        self._pixmap = None
        self._zoom = 1.0
        self._pan = QPointF(0.0, 0.0)
        self._dragging = False
        self.update()

    def show_pixmap(self, pixmap: QPixmap):
        self.clear_media()
        self._pixmap = pixmap
        self.update()

    def show_movie(self, path: Path) -> bool:
        self.clear_media()
        movie = QMovie(str(path))
        if not movie.isValid():
            movie.deleteLater()
            return False
        self._movie = movie
        movie.frameChanged.connect(self.update)
        movie.start()
        self.update()
        return True

    def reset_zoom(self):
        self._zoom = 1.0
        self._pan = QPointF(0.0, 0.0)
        self.setCursor(Qt.CursorShape.ArrowCursor)
        self.update()

    def _active_pixmap(self) -> QPixmap | None:
        if self._movie is not None:
            pix = self._movie.currentPixmap()
            return pix if not pix.isNull() else None
        if self._pixmap is not None and not self._pixmap.isNull():
            return self._pixmap
        return None

    def _base_fit_rect(self, pix: QPixmap) -> QRectF:
        w = max(1.0, float(self.width()))
        h = max(1.0, float(self.height()))
        pw = max(1.0, float(pix.width()))
        ph = max(1.0, float(pix.height()))
        scale = min(w / pw, h / ph)
        if pw <= 64 and ph <= 64:
            scale = min(scale, 1.0)
        rw = pw * scale
        rh = ph * scale
        return QRectF((self.width() - rw) / 2.0, (self.height() - rh) / 2.0, rw, rh)

    def _clamp_pan(self, pix: QPixmap):
        if self._zoom <= 1.001:
            self._zoom = 1.0
            self._pan = QPointF(0.0, 0.0)
            return
        base = self._base_fit_rect(pix)
        zw = base.width() * self._zoom
        zh = base.height() * self._zoom
        max_dx = max(0.0, (zw - self.width()) / 2.0 + 16.0)
        max_dy = max(0.0, (zh - self.height()) / 2.0 + 16.0)
        self._pan = QPointF(
            max(-max_dx, min(max_dx, self._pan.x())),
            max(-max_dy, min(max_dy, self._pan.y())),
        )

    def _apply_zoom_at(self, factor: float, anchor: QPointF):
        pix = self._active_pixmap()
        if pix is None:
            return
        old_zoom = self._zoom
        new_zoom = max(self.MIN_ZOOM, min(self.MAX_ZOOM, old_zoom * factor))
        if abs(new_zoom - old_zoom) < 1e-4:
            return
        center = QPointF(self.width() / 2.0, self.height() / 2.0)
        # Keep the image point currently under `anchor` stationary as zoom changes
        rel = anchor - center - self._pan
        ratio = new_zoom / old_zoom
        self._pan = anchor - center - rel * ratio
        self._zoom = new_zoom
        self._clamp_pan(pix)
        self.setCursor(Qt.CursorShape.OpenHandCursor if self._zoom > 1.01 else Qt.CursorShape.ArrowCursor)
        self.update()

    def event(self, ev):
        if ev.type() == QEvent.Type.NativeGesture:
            try:
                if ev.gestureType() == Qt.NativeGestureType.ZoomNativeGesture:
                    factor = max(0.5, min(2.0, 1.0 + float(ev.value())))
                    pos = ev.position()
                    self._apply_zoom_at(factor, QPointF(pos.x(), pos.y()))
                    ev.accept()
                    return True
            except Exception:
                pass
        return super().event(ev)

    def wheelEvent(self, event):
        pix = self._active_pixmap()
        if pix is None:
            event.ignore()
            return
        # Inside a scrollable grid that has vertical overflow, let normal wheel scroll unless
        # modifier is held or tile is already zoomed in; when grid fits without scrolling, wheel zooms directly!
        if callable(self._scroll_parent_fn):
            scroll_area = self._scroll_parent_fn()
            if scroll_area is not None:
                sb = scroll_area.verticalScrollBar()
                has_overflow = sb is not None and sb.maximum() > 0
                mods = event.modifiers()
                wants_zoom_mod = bool(
                    mods & (
                        Qt.KeyboardModifier.ControlModifier
                        | Qt.KeyboardModifier.MetaModifier
                        | Qt.KeyboardModifier.AltModifier
                    )
                )
                if has_overflow and not wants_zoom_mod and self._zoom <= 1.01:
                    event.ignore()
                    return

        delta = event.angleDelta().y()
        if delta == 0:
            delta = event.pixelDelta().y()
        if delta == 0:
            event.ignore()
            return
        factor = 1.16 if delta > 0 else (1.0 / 1.16)
        pos = event.position()
        self._apply_zoom_at(factor, QPointF(pos.x(), pos.y()))
        event.accept()

    def mousePressEvent(self, event):
        if event.button() == Qt.MouseButton.LeftButton:
            if self._zoom > 1.01:
                self._dragging = True
                self._drag_last = event.position()
                self._file_drag_start = None
                self.setCursor(Qt.CursorShape.ClosedHandCursor)
                event.accept()
                return
            if callable(self._drag_path_fn):
                self._file_drag_start = event.position().toPoint()
        super().mousePressEvent(event)

    def mouseMoveEvent(self, event):
        if self._dragging:
            pix = self._active_pixmap()
            if pix is not None:
                delta = event.position() - self._drag_last
                self._drag_last = event.position()
                self._pan += delta
                self._clamp_pan(pix)
                self.update()
            event.accept()
            return
        if (
            (event.buttons() & Qt.MouseButton.LeftButton)
            and self._file_drag_start is not None
            and self._zoom <= 1.01
            and callable(self._drag_path_fn)
        ):
            distance = (event.position().toPoint() - self._file_drag_start).manhattanLength()
            if distance >= QApplication.startDragDistance():
                self._file_drag_start = None
                path = self._drag_path_fn()
                if isinstance(path, Path) and path.exists():
                    start_file_drag(self, [path], preview_pixmap=self._active_pixmap())
                    event.accept()
                    return
        super().mouseMoveEvent(event)

    def mouseReleaseEvent(self, event):
        self._file_drag_start = None
        if self._dragging and event.button() == Qt.MouseButton.LeftButton:
            self._dragging = False
            self.setCursor(Qt.CursorShape.OpenHandCursor if self._zoom > 1.01 else Qt.CursorShape.ArrowCursor)
            event.accept()
            return
        super().mouseReleaseEvent(event)

    def mouseDoubleClickEvent(self, event):
        if event.button() == Qt.MouseButton.LeftButton:
            if self._zoom > 1.01:
                self.reset_zoom()
                event.accept()
                return
            if callable(self._on_double_click):
                self._on_double_click()
                event.accept()
                return
        super().mouseDoubleClickEvent(event)

    def paintEvent(self, _event):
        pix = self._active_pixmap()
        if pix is None:
            return
        painter = QPainter(self)
        painter.setRenderHint(QPainter.RenderHint.SmoothPixmapTransform)
        base = self._base_fit_rect(pix)
        cx = self.width() / 2.0 + self._pan.x()
        cy = self.height() / 2.0 + self._pan.y()
        w = base.width() * self._zoom
        h = base.height() * self._zoom
        target = QRectF(cx - w / 2.0, cy - h / 2.0, w, h)
        painter.drawPixmap(target, pix, QRectF(pix.rect()))

        # Subtle zoom badge when zoomed in
        if self._zoom > 1.02:
            badge = f"{int(round(self._zoom * 100))}%"
            painter.setPen(Qt.PenStyle.NoPen)
            painter.setBrush(QColor(0, 0, 0, 155))
            rect = QRectF(self.width() - 52, 6, 46, 20)
            painter.drawRoundedRect(rect, 5, 5)
            painter.setPen(QColor("#FFFFFF"))
            painter.drawText(rect, Qt.AlignmentFlag.AlignCenter, badge)


class _Embedded3DHost:
    """Lazy-started loopback Imaginy 3D Preview host supporting both single and multi-tile iframes."""

    def __init__(self):
        self._module = None
        self.embed_url = None
        self.static_server = None
        self.single_host = None
        self.tile_hosts = []
        self.error = ""

    def _ensure_static_bundle(self) -> bool:
        if self.embed_url is not None and self._module is not None:
            return True

        candidates = [
            Path(__file__).resolve().parents[1]
            / "Helpers"
            / "Imaginy 3D Preview.app"
            / "Contents"
            / "Resources",
            Path(sys.executable).resolve().parent / "helpers" / "imaginy",
        ]
        meipass = getattr(sys, "_MEIPASS", None)
        if meipass:
            candidates.append(Path(meipass) / "helpers" / "imaginy")
        helper_res = next((c for c in candidates if (c / "server.py").is_file()), None)
        if helper_res is None:
            self.error = "Imaginy 3D Preview helper not found."
            return False

        if str(helper_res) not in sys.path:
            sys.path.insert(0, str(helper_res))

        try:
            import server as imaginy_server  # type: ignore

            fallback_static = helper_res / "imaginy-static"
            if not (fallback_static / "3dworld" / "embed" / "preview.html").is_file():
                fallback_static = None
            env_dir = os.environ.get("IMAGINY_STATIC_DIR")
            if fallback_static is None and env_dir:
                cand = Path(env_dir).expanduser()
                if (cand / "3dworld" / "embed" / "preview.html").is_file():
                    fallback_static = cand
            if fallback_static is None:
                marker = helper_res / "default_static_dir.txt"
                if marker.is_file():
                    text = marker.read_text(encoding="utf-8").strip()
                    if text:
                        cand = Path(text).expanduser()
                        if (cand / "3dworld" / "embed" / "preview.html").is_file():
                            fallback_static = cand

            embed_url, static_srv = imaginy_server.resolve_embed_url(
                fallback_static_dir=fallback_static,
                controls=True,
            )
            self._module = imaginy_server
            self.embed_url = embed_url
            self.static_server = static_srv
            return True
        except Exception as exc:
            self.error = str(exc)
            return False

    def ensure_single_url(self, path: Path) -> str | None:
        if not self._ensure_static_bundle():
            return None
        if self.single_host is not None:
            self.single_host.set_file(path)
            return self.single_host.url
        try:
            self.single_host = self._module.PreviewHostServer(
                embed_url=self.embed_url,
                file_path=path,
                file_name=path.name,
            )
            return self.single_host.url
        except Exception as exc:
            self.error = str(exc)
            return None

    def clear_single(self):
        if self.single_host is not None and hasattr(self.single_host, "clear_file"):
            try:
                self.single_host.clear_file()
            except Exception:
                pass

    def create_tile_url(self, path: Path) -> str | None:
        if not self._ensure_static_bundle():
            return None
        try:
            host = self._module.PreviewHostServer(
                embed_url=self.embed_url,
                file_path=path,
                file_name=path.name,
            )
            self.tile_hosts.append(host)
            return host.url
        except Exception as exc:
            self.error = str(exc)
            return None

    def stop_tile_hosts(self):
        for host in self.tile_hosts:
            try:
                host.stop()
            except Exception:
                pass
        self.tile_hosts.clear()

    def release_tile_host(self, url: str | None):
        if not url:
            return
        remaining = []
        for host in self.tile_hosts:
            if getattr(host, "url", None) == url:
                try:
                    host.stop()
                except Exception:
                    pass
            else:
                remaining.append(host)
        self.tile_hosts = remaining

    def stop(self):
        self.stop_tile_hosts()
        if self.single_host is not None:
            try:
                self.single_host.stop()
            except Exception:
                pass
            self.single_host = None
        if self.static_server is not None:
            try:
                self.static_server.stop()
            except Exception:
                pass
            self.static_server = None
        self.embed_url = None


class _EXRPreview:
    """Convert EXR files to displayable images without blocking the preview UI."""

    def __init__(self, parent):
        self._parent = parent
        self._process = None

    def cancel(self):
        process = self._process
        self._process = None
        if process is not None:
            process.kill()

    def load(self, path: Path, max_dim: int, on_finished, data: QByteArray | None = None):
        self.cancel()
        directory = QTemporaryDir()
        if not directory.isValid():
            on_finished(QPixmap())
            return

        if data is not None:
            path = Path(directory.filePath("source.exr"))
            try:
                path.write_bytes(bytes(data))
            except OSError:
                on_finished(QPixmap())
                return

        output = directory.filePath("preview.png")
        process = QProcess(self._parent)
        self._process = process
        timeout = QTimer(process)
        timeout.setSingleShot(True)
        timeout.timeout.connect(process.kill)

        def finish(ok):
            timeout.stop()
            active = self._process is process
            if active:
                self._process = None
            pixmap = QPixmap(output) if active and ok else QPixmap()
            directory.remove()
            process.deleteLater()
            if active:
                on_finished(pixmap)

        def on_error(error):
            if error == QProcess.ProcessError.FailedToStart:
                finish(False)

        process.finished.connect(lambda code, status: finish(code == 0 and status == QProcess.ExitStatus.NormalExit))
        process.errorOccurred.connect(on_error)
        timeout.start(12_000)
        python = Path(sys.base_prefix) / "bin" / "python3"
        helper = Path(__file__).with_name("exr_preview.py")
        process.start(str(python), ["-I", "-B", str(helper), str(path), output, str(max_dim)])


class _TaskVMInfo(ctypes.Structure):
    _fields_ = [
        ("virtual_size", ctypes.c_uint64),
        ("region_count", ctypes.c_int32),
        ("page_size", ctypes.c_int32),
        ("resident_size", ctypes.c_uint64),
        ("resident_size_peak", ctypes.c_uint64),
        ("device", ctypes.c_uint64),
        ("device_peak", ctypes.c_uint64),
        ("internal", ctypes.c_uint64),
        ("internal_peak", ctypes.c_uint64),
        ("external", ctypes.c_uint64),
        ("external_peak", ctypes.c_uint64),
        ("reusable", ctypes.c_uint64),
        ("reusable_peak", ctypes.c_uint64),
        ("purgeable_volatile_pmap", ctypes.c_uint64),
        ("purgeable_volatile_resident", ctypes.c_uint64),
        ("purgeable_volatile_virtual", ctypes.c_uint64),
        ("compressed", ctypes.c_uint64),
        ("compressed_peak", ctypes.c_uint64),
        ("compressed_lifetime", ctypes.c_uint64),
        ("phys_footprint", ctypes.c_uint64),
    ]


_LIBC_MEM = None
_MEM_CACHE_AT = 0.0
_MEM_CACHE_BYTES = 0


def _process_memory_bytes(*, force: bool = False) -> int:
    """Return this process's macOS physical footprint in bytes (cached 150ms to stay zero-overhead)."""
    global _LIBC_MEM, _MEM_CACHE_AT, _MEM_CACHE_BYTES
    now = monotonic()
    if not force and _MEM_CACHE_BYTES and (now - _MEM_CACHE_AT) < 0.15:
        return _MEM_CACHE_BYTES
    mem = 0
    try:
        if _LIBC_MEM is None:
            _LIBC_MEM = ctypes.CDLL("/usr/lib/libSystem.B.dylib")
            _LIBC_MEM.mach_task_self.restype = ctypes.c_uint32
            _LIBC_MEM.task_info.argtypes = [
                ctypes.c_uint32,
                ctypes.c_int32,
                ctypes.c_void_p,
                ctypes.POINTER(ctypes.c_uint32),
            ]
            _LIBC_MEM.task_info.restype = ctypes.c_int32
        info = _TaskVMInfo()
        count = ctypes.c_uint32(ctypes.sizeof(info) // ctypes.sizeof(ctypes.c_uint32))
        if _LIBC_MEM.task_info(_LIBC_MEM.mach_task_self(), 22, ctypes.byref(info), ctypes.byref(count)) == 0:
            mem = int(info.phys_footprint)
    except Exception:
        pass
    if mem <= 0 and resource is not None:
        try:
            ru = resource.getrusage(resource.RUSAGE_SELF)
            mem = int(ru.ru_maxrss if sys.platform == "darwin" else ru.ru_maxrss * 1024)
        except Exception:
            mem = 0
    _MEM_CACHE_AT = now
    _MEM_CACHE_BYTES = mem
    return mem


def _quicklook_qimage(path: Path, max_dim: int) -> QImage | None:
    """Render a thumbnail via macOS QuickLook and decode to a thread-safe QImage."""
    if sys.platform != "darwin":
        return None
    try:
        with tempfile.TemporaryDirectory(prefix="fc_ql_") as tmp_dir:
            proc = subprocess.run(
                ["/usr/bin/qlmanage", "-t", "-s", str(max_dim), "-o", tmp_dir, str(path)],
                stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL,
                timeout=5.0,
            )
            if proc.returncode != 0:
                return None
            with os.scandir(tmp_dir) as entries:
                for entry in entries:
                    if entry.name.lower().endswith(".png"):
                        reader = QImageReader(entry.path)
                        reader.setAutoTransform(True)
                        img = reader.read()
                        if not img.isNull():
                            return img
    except (OSError, subprocess.SubprocessError):
        return None
    return None


def _read_scaled_qimage(reader: QImageReader, max_dim: int) -> tuple[QImage | None, int, int]:
    reader.setAutoTransform(True)
    size = reader.size()
    if size.isValid() and max(size.width(), size.height()) > max_dim:
        reader.setScaledSize(size.scaled(max_dim, max_dim, Qt.AspectRatioMode.KeepAspectRatio))
    image = reader.read()
    if not image.isNull():
        return image, max(0, size.width()), max(0, size.height())
    return None, 0, 0


def _decode_krita_qimage(path: Path, max_dim: int) -> tuple[QImage | None, int, int]:
    # Read only Krita's flattened canvas or its small preview, with a bounded PNG payload.
    max_bytes = 64 * 1024 * 1024
    try:
        with zipfile.ZipFile(path) as archive:
            for name in ("mergedimage.png", "preview.png"):
                try:
                    member = archive.getinfo(name)
                    if not 0 < member.file_size <= max_bytes:
                        continue
                    with archive.open(member) as stream:
                        data = stream.read(max_bytes + 1)
                    if len(data) > max_bytes:
                        continue
                except (KeyError, OSError, RuntimeError, zipfile.BadZipFile):
                    continue
                buffer = QBuffer()
                buffer.setData(QByteArray(data))
                buffer.open(QIODevice.OpenModeFlag.ReadOnly)
                image, width, height = _read_scaled_qimage(QImageReader(buffer, b"png"), max_dim)
                if image is not None:
                    return (image, width, height) if name == "mergedimage.png" else (image, 0, 0)
    except (OSError, zipfile.BadZipFile):
        pass
    return None, 0, 0


def _decode_image_file_qimage(path: Path, max_dim: int) -> tuple[QImage | None, int, int]:
    """Decode an image file in C++ downscaled to max_dim."""
    try:
        if path.suffix.lower() == ".kra":
            return _decode_krita_qimage(path, max_dim)
        return _read_scaled_qimage(QImageReader(str(path)), max_dim)
    except Exception:
        return None, 0, 0


def _prepare_grid_tile_payload(
    path: Path,
    tile_kind: str,
    max_dim: int,
    dark_mode: bool,
    colors: dict,
    folder_size_str: str = "",
) -> dict:
    """Fast background tile decoder executed on multi-core worker threads."""
    suffix = path.suffix.lower()

    if tile_kind == "folder":
        subfolders = 0
        files = 0
        err = ""
        scanned = 0
        try:
            with os.scandir(path) as it:
                for entry in it:
                    if entry.name.startswith("."):
                        continue
                    scanned += 1
                    try:
                        if entry.is_dir(follow_symlinks=False):
                            subfolders += 1
                        else:
                            files += 1
                    except OSError:
                        files += 1
                    if scanned >= 25_000:
                        break
        except OSError:
            err = "Access denied"
        return {
            "kind": "folder",
            "subfolders": subfolders,
            "files": files,
            "err": err,
            "size_str": folder_size_str,
        }

    if tile_kind == "video":
        return {"kind": "video", "qimage": _quicklook_qimage(path, max(240, min(max_dim, 512)))}

    if tile_kind in ("audio", "gif", "3d"):
        return {"kind": tile_kind}

    if tile_kind == "database":
        return {"kind": "database", "html": render_binary_tile_html(path, dark_mode, colors)}

    if tile_kind == "image":
        if suffix == ".exr":
            return {"kind": "exr", "max_dim": max_dim}
        img, _ow, _oh = _decode_image_file_qimage(path, max_dim)
        if img is not None:
            return {"kind": "image", "qimage": img}
        return {"kind": "image", "qimage": _quicklook_qimage(path, max(240, min(max_dim, 512)))}

    if tile_kind == "pdf":
        return {"kind": "pdf", "qimage": _quicklook_qimage(path, max(280, min(max_dim, 560))), "max_dim": max_dim}

    if tile_kind == "document":
        return {"kind": "image", "qimage": _quicklook_qimage(path, max_dim)}

    if suffix in (".json", ".zip") and _is_imaginy_3d_file(path):
        return {"kind": "3d"}

    is_text = tile_kind == "text"
    if tile_kind == "other":
        try:
            is_text = _is_readable_text_file(path)
        except OSError:
            is_text = False

    if is_text:
        is_prose = suffix in {".txt", ".log"}
        rendered = None
        if suffix == ".plist":
            try:
                with path.open("rb") as handle:
                    plist_head = handle.read(8)
                if is_binary_plist_header(plist_head):
                    rendered = render_plist_tile_html(path, dark_mode, colors, _render_code_html)
            except OSError:
                pass
        if rendered is None:
            try:
                with path.open("rb") as handle:
                    if suffix == ".bin":
                        raw = handle.read(BIN_SAMPLE_BYTES + 1)
                        sample = raw[:BIN_SAMPLE_BYTES]
                        snippet = _decode_bin_text(sample, truncated=len(raw) > BIN_SAMPLE_BYTES)
                        if snippet is None:
                            snippet = _embedded_bin_strings(sample) or "\n".join(
                                raw[offset:offset + 8].hex(" ").upper()
                                for offset in range(0, min(len(raw), 64), 8)
                            )
                        snippet = snippet[:1800] if raw else "Empty file"
                    else:
                        snippet = handle.read(1800).decode("utf-8", errors="replace")
            except OSError:
                snippet = "Cannot read file" if suffix == ".bin" else ""
            rendered, _lang = _render_code_html(
                path, snippet, dark_mode, colors, with_line_numbers=False, font_size=10
            )
        return {"kind": "text", "html": rendered, "is_prose": is_prose}

    img = _quicklook_qimage(path, max(240, min(max_dim, 480))) if path.is_file() else None
    return {"kind": "image", "qimage": img}


class _PreviewOffloadEngine(QObject):
    """Signal-driven multi-core background engine (zero subprocess startup lag, zero polling timers).

    Uses Qt queued signals to deliver results directly to the main UI thread in <0.1 ms,
    with GIL-releasing C++ QImageReader & OS scandir threads for smooth concurrency.
    """

    singleReady = Signal(int, str, object)
    gridReady = Signal(int, int, object)

    def __init__(self, memory_limit_mb: int = 256, parent: QObject | None = None):
        super().__init__(parent)
        self._closed = False
        self._memory_limit_mb = max(64, int(memory_limit_mb or 256))
        cpu = os.cpu_count() or 4
        # Dedicated priority pool for single-file/folder responsiveness (never blocked by grid work).
        self._priority_pool = ThreadPoolExecutor(max_workers=2, thread_name_prefix="PreviewPriority")
        # Multi-core C++ QImageReader pool (QImageReader releases the Python GIL).
        self._image_pool = ThreadPoolExecutor(max_workers=min(6, max(2, cpu)), thread_name_prefix="PreviewImgDecode")
        # Bounded pool for non-image grid tiles (QuickLook, folder counts, text snippets).
        self._grid_pool = ThreadPoolExecutor(max_workers=min(4, max(2, cpu // 2)), thread_name_prefix="PreviewGridTile")

    def set_memory_limit_mb(self, limit_mb: int):
        self._memory_limit_mb = max(64, int(limit_mb or 256))

    def worker_memory_bytes(self) -> int:
        return 0

    def submit_single_task(self, gen_fn, gen: int, tag: str, fn):
        """Run a single-file or folder task on the priority thread pool and emit singleReady."""
        if self._closed:
            return

        def _run():
            if self._closed or gen_fn() != gen:
                return
            try:
                result = fn()
            except Exception as exc:
                result = {"ok": False, "error": str(exc)}
            if not self._closed and gen_fn() == gen:
                self.singleReady.emit(gen, tag, result)

        self._priority_pool.submit(_run)

    def submit_single_image(self, gen_fn, gen: int, path: Path, max_dim: int):
        """Decode a single preview image on the multi-core C++ QImageReader pool."""
        if self._closed:
            return

        def _run():
            if self._closed or gen_fn() != gen:
                return
            img, orig_w, orig_h = _decode_image_file_qimage(path, max_dim)
            if img is None and not self._closed and gen_fn() == gen:
                img = _quicklook_qimage(path, min(max_dim, 640))
            if not self._closed and gen_fn() == gen:
                self.singleReady.emit(
                    gen,
                    "single_image",
                    {"path": path, "qimage": img, "orig_w": orig_w, "orig_h": orig_h},
                )

        self._image_pool.submit(_run)

    def submit_grid_tile(
        self,
        gen_fn,
        gen: int,
        idx: int,
        path: Path,
        tile_kind: str,
        max_dim: int,
        dark_mode: bool,
        colors: dict,
        folder_size_str: str,
    ):
        """Decode or format a grid tile off the UI thread and emit gridReady."""
        if self._closed:
            return

        if tile_kind in ("audio", "gif", "3d"):
            self.gridReady.emit(gen, idx, {"kind": tile_kind})
            return

        if tile_kind == "image" and path.suffix.lower() == ".exr":
            self.gridReady.emit(gen, idx, {"kind": "exr", "max_dim": max_dim})
            return

        pool = self._image_pool if tile_kind == "image" else self._grid_pool

        def _run():
            if self._closed or gen_fn() != gen:
                if not self._closed:
                    self.gridReady.emit(gen, idx, None)
                return
            try:
                payload = _prepare_grid_tile_payload(path, tile_kind, max_dim, dark_mode, colors, folder_size_str)
            except Exception:
                payload = {"kind": "image", "qimage": None}
            if not self._closed:
                self.gridReady.emit(gen, idx, payload if gen_fn() == gen else None)

        pool.submit(_run)

    def shutdown(self):
        self._closed = True
        self._priority_pool.shutdown(wait=False, cancel_futures=True)
        self._image_pool.shutdown(wait=False, cancel_futures=True)
        self._grid_pool.shutdown(wait=False, cancel_futures=True)


_IGNORED_MEDIA_LANGS = {"", "any", "anylanguage", "c", "none", "und", "unknown"}


def _media_meta_str(meta, key_name: str) -> str:
    if meta is None or QMediaMetaData is None:
        return ""
    key = getattr(QMediaMetaData.Key, key_name, None)
    if key is None:
        return ""
    try:
        val = meta.stringValue(key)
    except Exception:
        return ""
    return val.strip() if isinstance(val, str) else ""


def _media_track_detail(kind: str, meta) -> str:
    if kind == "video":
        res = _media_meta_str(meta, "Resolution").replace(" x ", "×")
        codec = _media_meta_str(meta, "VideoCodec")
        if res and codec:
            return f"{res} ({codec})"
        return res or codec
    if kind == "audio":
        return _media_meta_str(meta, "AudioCodec")
    return ""


def _format_media_track_label(kind: str, index: int, meta) -> str:
    title = _media_meta_str(meta, "Title")
    lang = _media_meta_str(meta, "Language")
    if lang.casefold() in _IGNORED_MEDIA_LANGS:
        lang = ""
    desc = _media_meta_str(meta, "Description")

    if title:
        label = title
        if lang and lang.casefold() not in title.casefold():
            label = f"{label} ({lang})"
        return label

    if lang:
        if desc and desc.casefold() not in lang.casefold():
            return f"{lang} · {desc}"
        return lang

    if desc:
        return desc

    base = f"{kind.title()} {index + 1}"
    detail = _media_track_detail(kind, meta)
    return f"{base} · {detail}" if detail else base


def _format_media_track_labels(kind: str, tracks) -> list[str]:
    labels = [_format_media_track_label(kind, i, meta) for i, meta in enumerate(tracks)]
    counts = Counter(labels)
    if any(count > 1 for count in counts.values()):
        resolved = []
        for i, (label, meta) in enumerate(zip(labels, tracks)):
            if counts[label] > 1:
                detail = _media_track_detail(kind, meta)
                suffix = f" ({detail})" if detail and detail not in label else ""
                resolved.append(f"{label}{suffix} #{i + 1}")
            else:
                resolved.append(label)
        return resolved
    return labels


def _compact_track_text(text: str, max_len: int = 24) -> str:
    clean = " ".join(text.split())
    if len(clean) <= max_len:
        return clean
    return clean[: max_len - 1].rstrip() + "…"


def _select_media_track(player, kind: str, index: int):
    if player is None:
        return
    try:
        if kind == "video":
            player.setActiveVideoTrack(index)
            if (
                QMediaPlayer is not None
                and player.playbackState() != QMediaPlayer.PlaybackState.PlayingState
                and player.duration() > 0
            ):
                player.setPosition(player.position())
        elif kind == "audio":
            player.setActiveAudioTrack(index)
        elif kind == "subtitle":
            player.setActiveSubtitleTrack(index)
    except Exception:
        pass


def _build_media_tracks_menu(parent, player, *, kind: str | None = None, on_selected=None) -> QMenu:
    menu = QMenu(parent)
    if player is None:
        return menu

    def _pick(track_kind: str, track_idx: int):
        _select_media_track(player, track_kind, track_idx)
        if callable(on_selected):
            on_selected()

    sections: list[tuple[str, str, list, int, bool]] = []
    if kind in (None, "video"):
        v_tracks = player.videoTracks()
        if len(v_tracks) > 1:
            sections.append(("video", "Video Track", v_tracks, player.activeVideoTrack(), False))
    if kind in (None, "audio"):
        a_tracks = player.audioTracks()
        if len(a_tracks) > 1:
            sections.append(("audio", "Audio Track", a_tracks, player.activeAudioTrack(), False))
    if kind in (None, "subtitle"):
        s_tracks = player.subtitleTracks()
        if len(s_tracks) >= 1:
            sections.append(("subtitle", "Subtitles", s_tracks, player.activeSubtitleTrack(), True))

    show_headers = kind is None and len(sections) > 1
    for track_kind, header, tracks, active_idx, allow_off in sections:
        if show_headers:
            menu.addSection(header)
        if allow_off:
            off_act = menu.addAction("Off")
            off_act.setCheckable(True)
            off_act.setChecked(active_idx < 0)
            off_act.triggered.connect(lambda _checked=False, tk=track_kind: _pick(tk, -1))
        for idx, label in enumerate(_format_media_track_labels(track_kind, tracks)):
            act = menu.addAction(label)
            act.setCheckable(True)
            act.setChecked(idx == active_idx)
            act.triggered.connect(lambda _checked=False, tk=track_kind, i=idx: _pick(tk, i))

    return menu


class _GridTile(QFrame):
    """Lazy-loaded interactive tile in the multi-item preview grid.

    Starts as a lightweight zero-child SkeletonTile and swaps in decoded content once visible
    and within the preview memory budget. Off-screen or over-budget tiles stay as static
    zero-CPU skeletons and can be loaded on demand with a click.
    """

    def __init__(
        self,
        path: Path,
        item,
        app,
        grid_ref,
        host_3d: _Embedded3DHost,
        grid_index: int,
        on_activate,
        on_audio_focus,
        on_media_request,
        on_media_finished,
        on_deferred_click=None,
        on_memory_changed=None,
        is_dir_hint: bool | None = None,
        parent=None,
    ):
        super().__init__(parent)
        self.path = path
        self.item = item
        self.app = app
        self._grid_ref = grid_ref
        self._host_3d = host_3d
        self.grid_index = grid_index
        self._on_activate = on_activate
        self._on_audio_focus = on_audio_focus
        self._on_media_request = on_media_request
        self._on_media_finished = on_media_finished
        self._on_deferred_click = on_deferred_click
        self._on_memory_changed = on_memory_changed

        self.media_player = None
        self.audio_output = None
        self.video_widget = None
        self.is_audio_only = False
        self.media_active = False
        self.media_failed = False
        self._video_loop = False
        self._poster_pixmap: QPixmap | None = None
        self._media_stack: QStackedWidget | None = None
        self._poster_label: QLabel | None = None
        self.play_btn: QPushButton | None = None
        self.mute_btn: QPushButton | None = None
        self.tracks_btn: QPushButton | None = None
        self.image_widget: _ZoomableImageWidget | None = None
        self.web_view = None
        self._3d_url: str | None = None
        self._load_3d_btn = None
        self._3d_container = None
        self._3d_layout = None
        self._skeleton: SkeletonTile | None = None
        self.load_state = "skeleton"  # "skeleton" | "queued" | "loading" | "loaded" | "deferred"
        self.memory_bytes = 0
        self.last_used_at = 0.0
        self._base_memory_bytes = 0
        self._media_memory_bytes = 0
        self._3d_memory_bytes = 0

        self.tile_kind = self._classify_kind(path, item, is_dir_hint=is_dir_hint)
        self._skeleton_variant = {
            "video": "media",
            "audio": "media",
            "image": "image",
            "gif": "image",
            "pdf": "image",
            "text": "text",
            "database": "text",
            "folder": "folder",
            "3d": "3d",
        }.get(self.tile_kind, "generic")

        self.setObjectName("PreviewGridTile")
        self.setSizePolicy(QSizePolicy.Policy.Ignored, QSizePolicy.Policy.Fixed)
        size_hint = f" · {format_size(item.size.bytes)}" if (item is not None and item.size.bytes is not None) else ""
        self._default_tooltip = f"{path.name}{size_hint}\nDouble-click to open solo"
        self.setToolTip(self._default_tooltip)

        self._layout = QVBoxLayout(self)
        self._layout.setContentsMargins(0, 0, 0, 0)
        self._layout.setSpacing(2)

        self._mount_skeleton(animated=False)

    @staticmethod
    def _classify_kind(path: Path, item, *, is_dir_hint: bool | None = None) -> str:
        """Zero-disk-I/O classification so creating hundreds of tiles never stalls the UI."""
        suffix = path.suffix.lower()
        if is_dir_hint is True or (item is not None and getattr(item, "kind", None) == "Folder"):
            return "document" if suffix in QUICK_LOOK_DOCUMENT_PACKAGES else "folder"
        if suffix in QUICK_LOOK_DOCUMENT_EXTENSIONS:
            return "document"
        if is_dir_hint is None and item is None and not suffix:
            try:
                if path.is_dir():
                    return "folder"
            except OSError:
                pass
        if suffix in VIDEO_EXTENSIONS and QMediaPlayer is not None:
            return "video"
        if suffix in AUDIO_EXTENSIONS and QMediaPlayer is not None:
            return "audio"
        if is_fast_imaginy_3d_path(path) and QWebEngineView is not None:
            return "3d"
        if suffix in DATABASE_EXTENSIONS:
            return "database"
        if suffix in IMAGE_EXTENSIONS:
            return "image"
        if suffix in ANIMATED_EXTENSIONS:
            return "gif"
        if suffix in PDF_EXTENSIONS:
            return "pdf"
        if suffix in TEXT_EXTENSIONS or path.name.lower() in TEXT_FILENAMES or suffix == ".bin":
            return "text"
        return "other"

    def _set_memory_parts(self, *, base: int | None = None, media: int | None = None, web3d: int | None = None):
        old_total = self.memory_bytes
        if base is not None:
            self._base_memory_bytes = max(0, int(base))
        if media is not None:
            self._media_memory_bytes = max(0, int(media))
        if web3d is not None:
            self._3d_memory_bytes = max(0, int(web3d))
        new_total = self._base_memory_bytes + self._media_memory_bytes + self._3d_memory_bytes
        self.memory_bytes = new_total
        if new_total != old_total and callable(self._on_memory_changed):
            self._on_memory_changed(self, new_total - old_total)

    def _clear_layout_widgets(self):
        self._skeleton = None
        self.image_widget = None
        self.web_view = None
        self._load_3d_btn = None
        self._3d_container = None
        self._3d_layout = None
        self._media_stack = None
        self._poster_label = None
        self.play_btn = None
        self.mute_btn = None
        self.tracks_btn = None
        while self._layout.count():
            child = self._layout.takeAt(0)
            if child.widget() is not None:
                child.widget().hide()
                child.widget().deleteLater()
            elif child.layout() is not None:
                sub = child.layout()
                while sub.count():
                    sc = sub.takeAt(0)
                    if sc.widget() is not None:
                        sc.widget().hide()
                        sc.widget().deleteLater()

    def _mount_skeleton(self, *, animated: bool = False, hint: str = ""):
        self.setObjectName("PreviewGridTile")
        self.unsetCursor()
        self.setToolTip(self._default_tooltip)
        self._layout.setContentsMargins(0, 0, 0, 0)
        self._layout.setSpacing(2)
        self._skeleton = SkeletonTile(
            variant=self._skeleton_variant,
            app=self.app,
            animated=animated,
            hint=hint,
            parent=self,
        )
        self._layout.addWidget(self._skeleton, 1)
        self.load_state = "deferred" if hint else "skeleton"

    def set_loading_visual(self, active: bool):
        if self._skeleton is not None:
            self._skeleton.set_animated(active)
            if active:
                self._skeleton.set_hint("")
                self.unsetCursor()
                self.setToolTip(self._default_tooltip)

    def mark_memory_deferred(self):
        """Leave tile as a zero-CPU static skeleton when the preview memory cap is reached."""
        if self.load_state == "loaded":
            return
        self.load_state = "deferred"
        if self._skeleton is not None:
            self._skeleton.set_animated(False)
            self._skeleton.set_hint("Memory limit\nClick to load")
        self.setCursor(Qt.CursorShape.PointingHandCursor)
        self.setToolTip(f"{self.path.name}\nPaused by preview memory limit — click to load on demand")

    def reset_to_idle_skeleton(self):
        if self.load_state in ("queued", "loading", "deferred"):
            self.load_state = "skeleton"
            if self._skeleton is not None:
                self._skeleton.set_animated(False)
                self._skeleton.set_hint("")
            self.unsetCursor()
            self.setToolTip(self._default_tooltip)

    def lookup_folder_size_text(self) -> str:
        if self.item is not None and self.item.size.bytes is not None:
            prefix = "≥ " if self.item.size.errors else ""
            return f"{prefix}{format_size(self.item.size.bytes)}"
        try:
            st = self.path.lstat()
            stamp = [st.st_dev, st.st_ino, st.st_mtime_ns, st.st_ctime_ns]
            saved = self.app.scanner.cache.get("sizes", self.path, stamp)
            if saved:
                _ts, data = saved
                if isinstance(data, list) and data and isinstance(data[0], int):
                    prefix = "≥ " if (len(data) > 2 and data[2]) else ""
                    return f"{prefix}{format_size(data[0])}"
        except Exception:
            pass
        return ""

    def apply_loaded_payload(self, payload: dict, auto_load_3d: bool = False, allow_gif_anim: bool = True):
        """Swap the SkeletonTile out for the background-prepared content."""
        self.release_media_player()
        self._clear_layout_widgets()
        self.unsetCursor()
        self.setToolTip(self._default_tooltip)
        self.load_state = "loaded"
        self.last_used_at = monotonic()
        kind = payload.get("kind", "image")
        est_bytes = 64 * 1024

        if kind == "folder":
            self._build_folder_body(
                payload.get("subfolders", 0),
                payload.get("files", 0),
                payload.get("err", ""),
                payload.get("size_str", ""),
            )
            est_bytes = 64 * 1024
        elif kind == "video":
            qimg = payload.get("qimage")
            self._poster_pixmap = QPixmap.fromImage(qimg) if (qimg is not None and not qimg.isNull()) else None
            if self._poster_pixmap is not None and not self._poster_pixmap.isNull():
                est_bytes = max(128 * 1024, self._poster_pixmap.width() * self._poster_pixmap.height() * 8)
            self._build_media_shell(is_audio=False)
        elif kind == "audio":
            self._build_media_shell(is_audio=True)
            est_bytes = 64 * 1024
        elif kind == "3d":
            self._build_3d_body(auto_load=auto_load_3d)
            est_bytes = 64 * 1024
        elif kind == "database":
            rendered = payload.get("html", "")
            self._build_html_body(rendered, wrap_prose=True)
            est_bytes = max(256 * 1024, len(rendered) * 4)
        elif kind == "text":
            rendered = payload.get("html", "")
            self._build_html_body(rendered, wrap_prose=bool(payload.get("is_prose", False)))
            est_bytes = max(256 * 1024, len(rendered) * 4)
        elif kind == "gif":
            self.image_widget = _ZoomableImageWidget(
                self,
                on_double_click=lambda: self._on_activate(self.path),
                scroll_parent_fn=lambda: self._grid_ref,
                drag_path_fn=lambda: self.path,
            )
            try:
                gif_size = self.path.stat().st_size
            except OSError:
                gif_size = 0
            # Only animate GIFs under 12 MB and within the active GIF cap; otherwise show static frame.
            if allow_gif_anim and 0 < gif_size <= 12 * 1024 * 1024 and self.image_widget.show_movie(self.path):
                est_bytes = max(4 * 1024 * 1024, min(32 * 1024 * 1024, gif_size * 4))
            else:
                qimg, _ow, _oh = _decode_image_file_qimage(self.path, 360)
                if qimg is not None and not qimg.isNull():
                    pix = QPixmap.fromImage(qimg)
                    self.image_widget.show_pixmap(pix)
                    est_bytes = max(128 * 1024, pix.width() * pix.height() * 8)
                else:
                    self._show_fallback_icon()
            self._layout.addWidget(self.image_widget, 1)
        else:
            # image / pdf / generic thumbnail (never runs synchronous PDF decoding on UI thread)
            self.image_widget = _ZoomableImageWidget(
                self,
                on_double_click=lambda: self._on_activate(self.path),
                scroll_parent_fn=lambda: self._grid_ref,
                drag_path_fn=lambda: self.path,
            )
            qimg = payload.get("qimage")
            if qimg is not None and not qimg.isNull():
                pix = QPixmap.fromImage(qimg)
                self.image_widget.show_pixmap(pix)
                est_bytes = max(128 * 1024, pix.width() * pix.height() * 8)
            else:
                self._show_fallback_icon()
            self._layout.addWidget(self.image_widget, 1)

        self._set_memory_parts(base=est_bytes)

    def _show_fallback_icon(self):
        if self.image_widget is None:
            return
        icon_key = "link" if self.path.is_symlink() else "file"
        self.image_widget.show_pixmap(self.app.icons[icon_key].pixmap(48, 48))

    def _build_folder_body(self, subfolders: int, files: int, err: str, size_str: str):
        self.setObjectName("PreviewFolderTile")
        self.setCursor(Qt.CursorShape.PointingHandCursor)
        self._layout.setContentsMargins(10, 10, 10, 10)
        self._layout.setSpacing(4)

        total = subfolders + files
        self._layout.addStretch(1)
        icon_lbl = QLabel("", self)
        icon_lbl.setPixmap(self.app.icons["folder"].pixmap(38, 38))
        icon_lbl.setAlignment(Qt.AlignmentFlag.AlignCenter)
        icon_lbl.setStyleSheet("background: transparent;")
        self._layout.addWidget(icon_lbl)

        self._folder_name_lbl = QLabel(self.path.name, self)
        self._folder_name_lbl.setObjectName("PreviewFolderTileName")
        self._folder_name_lbl.setAlignment(Qt.AlignmentFlag.AlignCenter)
        self._folder_name_lbl.setWordWrap(True)
        self._layout.addWidget(self._folder_name_lbl)

        if err:
            counts_text = err
        else:
            f_lbl = "folder" if subfolders == 1 else "folders"
            fi_lbl = "file" if files == 1 else "files"
            counts_text = f"{total:,} {'item' if total == 1 else 'items'} · {subfolders:,} {f_lbl}, {files:,} {fi_lbl}"
        counts_lbl = QLabel(counts_text, self)
        counts_lbl.setObjectName("PreviewFolderTileMeta")
        counts_lbl.setAlignment(Qt.AlignmentFlag.AlignCenter)
        counts_lbl.setWordWrap(True)
        self._layout.addWidget(counts_lbl)

        if size_str:
            size_lbl = QLabel(size_str, self)
            size_lbl.setObjectName("PreviewFolderTileSize")
            size_lbl.setAlignment(Qt.AlignmentFlag.AlignCenter)
            self._layout.addWidget(size_lbl)

        self._layout.addStretch(1)
        self.setToolTip(
            f"{self.path.name}\n{counts_text}" + (f"\nSize: {size_str}" if size_str else "") + "\nRight-click for actions · Double-click to open"
        )
        self.style().unpolish(self)
        self.style().polish(self)

    def _open_folder_actions_menu(self, global_pos):
        menu = QMenu(self)
        act_open = menu.addAction("Open Folder")
        act_open.triggered.connect(lambda: self.app.navigate(self.path))

        act_dups = menu.addAction("Find Duplicate Files…")
        if hasattr(self.app, "find_duplicates"):
            act_dups.triggered.connect(lambda: self.app.find_duplicates(self.path))

        act_reveal = menu.addAction("Reveal in Finder")
        act_reveal.triggered.connect(lambda: self.app.reveal_paths(self.path))

        act_terminal = menu.addAction("Open in Terminal")
        act_terminal.triggered.connect(lambda: self.app.open_in_terminal(self.path))

        menu.addSeparator()
        act_trash = menu.addAction("Move to Trash")
        act_trash.triggered.connect(self._trash_this_folder)
        menu.exec(global_pos)

    def _trash_this_folder(self):
        trashed, _failed = self.app.trash_paths([self.path], confirm=True)
        if trashed and self.app.preview_panel is not None:
            cur = self.app.preview_panel.current_path
            cur_item = self.app.preview_panel.current_item
            if cur is not None and cur.exists():
                self.app.preview_panel.current_path = None
                self.app.preview_panel.preview_item(cur, cur_item)

    def mousePressEvent(self, event):
        if self.load_state == "deferred" and event.button() == Qt.MouseButton.LeftButton:
            if callable(self._on_deferred_click):
                self._on_deferred_click(self)
                event.accept()
                return
        if self.tile_kind == "folder" and self.load_state == "loaded" and event.button() == Qt.MouseButton.RightButton:
            self._open_folder_actions_menu(event.globalPosition().toPoint())
            event.accept()
            return
        super().mousePressEvent(event)

    def _build_html_body(self, rendered_html: str, wrap_prose: bool):
        self.setObjectName("PreviewTextTile")
        self._layout.setContentsMargins(0, 0, 0, 0)
        self._layout.setSpacing(0)
        preview = QTextEdit(self)
        preview.setObjectName("PreviewTextTileEditor")
        preview.setReadOnly(True)
        preview.setVerticalScrollBarPolicy(Qt.ScrollBarPolicy.ScrollBarAlwaysOff)
        preview.setHorizontalScrollBarPolicy(Qt.ScrollBarPolicy.ScrollBarAlwaysOff)
        preview.setLineWrapMode(
            QTextEdit.LineWrapMode.WidgetWidth if wrap_prose else QTextEdit.LineWrapMode.NoWrap
        )
        preview.setHtml(rendered_html)
        preview.viewport().setCursor(Qt.CursorShape.PointingHandCursor)
        preview.mouseDoubleClickEvent = lambda _e: self._on_activate(self.path)
        self._layout.addWidget(preview, 1)
        self.style().unpolish(self)
        self.style().polish(self)

    def _build_media_shell(self, is_audio: bool):
        """Lightweight poster/banner + controls shell. QMediaPlayer is mounted only while playing."""
        self.is_audio_only = is_audio
        self._layout.setContentsMargins(0, 0, 0, 0)
        self._layout.setSpacing(2)

        if is_audio:
            banner = QLabel("🎵", self)
            banner.setObjectName("PreviewAudioBanner")
            banner.setAlignment(Qt.AlignmentFlag.AlignCenter)
            banner.setCursor(Qt.CursorShape.PointingHandCursor)
            banner.mousePressEvent = lambda _e: self.toggle_play_with_audio()
            self._layout.addWidget(banner, 1)
        else:
            self._media_stack = QStackedWidget(self)
            self._poster_label = QLabel(self._media_stack)
            self._poster_label.setObjectName("PreviewVideoPoster")
            self._poster_label.setAlignment(Qt.AlignmentFlag.AlignCenter)
            self._poster_label.setCursor(Qt.CursorShape.PointingHandCursor)
            self._poster_label.mousePressEvent = lambda _e: self._on_video_clicked()
            self._poster_label.mouseDoubleClickEvent = lambda _e: self._on_activate(self.path)
            self._media_stack.addWidget(self._poster_label)
            self._layout.addWidget(self._media_stack, 1)
            self._refresh_poster_pixmap()

        controls = QHBoxLayout()
        controls.setContentsMargins(0, 0, 0, 0)
        controls.setSpacing(4)
        self.play_btn = QPushButton("▶", self)
        self.play_btn.setProperty("role", "mini")
        self.play_btn.setCursor(Qt.CursorShape.PointingHandCursor)
        self.play_btn.setFixedHeight(22)
        self.play_btn.clicked.connect(self.toggle_play)

        self.mute_btn = QPushButton("🔇", self)
        self.mute_btn.setProperty("role", "mini")
        self.mute_btn.setCursor(Qt.CursorShape.PointingHandCursor)
        self.mute_btn.setFixedHeight(22)
        self.mute_btn.clicked.connect(self.toggle_mute)

        self.tracks_btn = QPushButton("⋯", self)
        self.tracks_btn.setProperty("role", "mini")
        self.tracks_btn.setCursor(Qt.CursorShape.PointingHandCursor)
        self.tracks_btn.setFixedHeight(22)
        self.tracks_btn.setFixedWidth(26)
        self.tracks_btn.setToolTip("Select video, audio, or subtitle tracks")
        self.tracks_btn.clicked.connect(self._open_tracks_menu)
        self.tracks_btn.hide()

        controls.addWidget(self.play_btn, 1)
        controls.addWidget(self.mute_btn, 1)
        controls.addWidget(self.tracks_btn)
        self._layout.addLayout(controls)
        self._sync_media_buttons()

    def _refresh_poster_pixmap(self):
        if self._poster_label is None:
            return
        if self._poster_pixmap is not None and not self._poster_pixmap.isNull():
            avail_w = max(48, self.width() - 2)
            avail_h = max(48, self.height() - 26)
            scaled = self._poster_pixmap.scaled(
                avail_w,
                avail_h,
                Qt.AspectRatioMode.KeepAspectRatio,
                Qt.TransformationMode.SmoothTransformation,
            )
            self._poster_label.setText("")
            self._poster_label.setPixmap(scaled)
        else:
            self._poster_label.setPixmap(QPixmap())
            self._poster_label.setText("🎬")

    def start_media_playback(self, *, loop: bool = False, unmute: bool = False):
        """Instantiate QMediaPlayer on demand and begin playback."""
        if QMediaPlayer is None or self.load_state != "loaded":
            return
        self._video_loop = bool(loop)
        self.last_used_at = monotonic()
        if self.media_player is not None:
            self.media_player.setLoops(QMediaPlayer.Loops.Infinite if loop else 1)
            if unmute and self.audio_output is not None:
                self._on_audio_focus(self)
                self.audio_output.setMuted(False)
            if self.media_player.playbackState() != QMediaPlayer.PlaybackState.PlayingState:
                self.media_player.play()
            if self._media_stack is not None and self.video_widget is not None:
                self._media_stack.setCurrentWidget(self.video_widget)
            self.media_active = True
            self._sync_media_buttons()
            self._apply_tile_media_restore()
            return

        if unmute:
            self._on_audio_focus(self)
        self.media_player = QMediaPlayer(self)
        self.audio_output = QAudioOutput(self)
        self.audio_output.setMuted(not unmute)
        self.media_player.setAudioOutput(self.audio_output)
        self.media_player.setLoops(QMediaPlayer.Loops.Infinite if loop else 1)

        if not self.is_audio_only and self._media_stack is not None and QVideoWidget is not None:
            self.video_widget = QVideoWidget(self._media_stack)
            self.video_widget.setCursor(Qt.CursorShape.PointingHandCursor)
            self.video_widget.mousePressEvent = lambda _e: self._on_video_clicked()
            self.video_widget.mouseDoubleClickEvent = lambda _e: self._on_activate(self.path)
            self._media_stack.addWidget(self.video_widget)
            self.media_player.setVideoOutput(self.video_widget)
            self._media_stack.setCurrentWidget(self.video_widget)

        self.media_player.playbackStateChanged.connect(self._sync_media_buttons)
        self.media_player.mediaStatusChanged.connect(self._on_media_status_changed)
        self.media_player.errorOccurred.connect(self._on_media_error)
        self.media_player.tracksChanged.connect(self._sync_media_tracks)
        self.media_player.activeTracksChanged.connect(self._sync_media_tracks)
        self.media_player.setSource(QUrl.fromLocalFile(str(self.path)))
        self.media_active = True
        self._set_memory_parts(media=4 * 1024 * 1024 if self.is_audio_only else 36 * 1024 * 1024)
        self.media_player.play()
        self._sync_media_buttons()
        self._sync_media_tracks()
        self._apply_tile_media_restore()

    def _apply_tile_media_restore(self, _attempt: int = 0):
        restore = getattr(self, "_restore_media", None)
        if not isinstance(restore, dict) or self.media_player is None:
            return
        pos = restore.get("position")
        duration = int(self.media_player.duration() or 0)
        if type(pos) is int and pos > 0 and duration <= 0 and _attempt < 25:
            QTimer.singleShot(80, lambda: self._apply_tile_media_restore(_attempt + 1))
            return
        if type(pos) is int and pos > 0:
            self.media_player.setPosition(min(pos, duration) if duration > 0 else pos)
        if restore.get("playing") is False:
            self.media_player.pause()
        self._restore_media = None
        self._sync_media_buttons()

    def set_loop_mode(self, loop: bool):
        self._video_loop = bool(loop)
        if self.media_player is not None:
            self.media_player.setLoops(QMediaPlayer.Loops.Infinite if loop else 1)

    def _on_media_status_changed(self, status):
        if status == QMediaPlayer.MediaStatus.EndOfMedia:
            if not self._video_loop and callable(self._on_media_finished):
                QTimer.singleShot(0, lambda: self._on_media_finished(self))
        elif status == QMediaPlayer.MediaStatus.InvalidMedia:
            self.media_failed = True
            if callable(self._on_media_finished):
                QTimer.singleShot(0, lambda: self._on_media_finished(self))

    def _on_media_error(self, *_args):
        self.media_failed = True
        if callable(self._on_media_finished):
            QTimer.singleShot(0, lambda: self._on_media_finished(self))

    def release_media_player(self):
        """Stop and destroy QMediaPlayer so hardware decoder slots & memory are freed immediately."""
        self.media_active = False
        self._set_memory_parts(media=0)
        player = self.media_player
        audio = self.audio_output
        vid = self.video_widget
        self.media_player = None
        self.audio_output = None
        self.video_widget = None

        if player is not None:
            try:
                player.playbackStateChanged.disconnect()
                player.mediaStatusChanged.disconnect()
                player.errorOccurred.disconnect()
                player.tracksChanged.disconnect()
                player.activeTracksChanged.disconnect()
            except Exception:
                pass
            player.stop()
            player.setVideoOutput(None)
            player.setAudioOutput(None)
            player.setSource(QUrl())
            player.deleteLater()
        if self.tracks_btn is not None:
            self.tracks_btn.hide()
        if audio is not None:
            audio.deleteLater()
        if vid is not None:
            if self._media_stack is not None:
                self._media_stack.removeWidget(vid)
            vid.hide()
            vid.deleteLater()
        if self._media_stack is not None and self._poster_label is not None:
            self._media_stack.setCurrentWidget(self._poster_label)
            self._refresh_poster_pixmap()
        self._sync_media_buttons()

    def _on_video_clicked(self):
        if self.media_player is None:
            if callable(self._on_media_request):
                self._on_media_request(self, True)
            else:
                self.start_media_playback(loop=True, unmute=True)
            return
        if self.audio_output is not None and self.audio_output.isMuted():
            self._on_audio_focus(self)
            self.audio_output.setMuted(False)
            if self.media_player.playbackState() != QMediaPlayer.PlaybackState.PlayingState:
                self.media_player.play()
        else:
            self.toggle_play()
        self._sync_media_buttons()

    def toggle_play_with_audio(self):
        if self.media_player is None:
            if callable(self._on_media_request):
                self._on_media_request(self, True)
            else:
                self.start_media_playback(loop=True, unmute=True)
            return
        if self.media_player.playbackState() == QMediaPlayer.PlaybackState.PlayingState:
            self.media_player.pause()
        else:
            self._on_audio_focus(self)
            if self.audio_output is not None:
                self.audio_output.setMuted(False)
            self.media_player.play()
        self._sync_media_buttons()

    def toggle_play(self):
        if self.media_player is None:
            if callable(self._on_media_request):
                self._on_media_request(self, self.is_audio_only)
            else:
                self.start_media_playback(loop=True, unmute=self.is_audio_only)
            return
        if self.media_player.playbackState() == QMediaPlayer.PlaybackState.PlayingState:
            self.media_player.pause()
        else:
            if self.is_audio_only and self.audio_output is not None:
                self._on_audio_focus(self)
                self.audio_output.setMuted(False)
            self.media_player.play()
        self._sync_media_buttons()

    def toggle_mute(self):
        if self.media_player is None or self.audio_output is None:
            if callable(self._on_media_request):
                self._on_media_request(self, True)
            else:
                self.start_media_playback(loop=True, unmute=True)
            return
        if self.audio_output.isMuted():
            self._on_audio_focus(self)
            self.audio_output.setMuted(False)
            if self.media_player.playbackState() != QMediaPlayer.PlaybackState.PlayingState:
                self.media_player.play()
        else:
            self.audio_output.setMuted(True)
        self._sync_media_buttons()

    def mute_and_quiet(self):
        if self.audio_output is not None:
            self.audio_output.setMuted(True)
        if self.is_audio_only and self.media_player is not None:
            self.media_player.pause()
        self._sync_media_buttons()

    def _sync_media_buttons(self, *_args):
        if self.play_btn is None or self.mute_btn is None:
            return
        playing = (
            self.media_player is not None
            and self.media_player.playbackState() == QMediaPlayer.PlaybackState.PlayingState
        )
        muted = self.audio_output is None or self.audio_output.isMuted()
        self.play_btn.setText("⏸" if playing else "▶")
        self.mute_btn.setText("🔇" if muted else "🔊")
        self.mute_btn.setProperty("activeAudio", playing and not muted)
        self.mute_btn.style().unpolish(self.mute_btn)
        self.mute_btn.style().polish(self.mute_btn)

    def _sync_media_tracks(self, *_args):
        if self.tracks_btn is None:
            return
        player = self.media_player
        if player is None:
            self.tracks_btn.hide()
            return
        v_count = len(player.videoTracks())
        a_count = len(player.audioTracks())
        s_count = len(player.subtitleTracks())
        has_options = v_count > 1 or a_count > 1 or s_count >= 1
        self.tracks_btn.setVisible(has_options)
        if has_options:
            parts = []
            if v_count > 1:
                parts.append(f"{v_count} video")
            if a_count > 1:
                parts.append(f"{a_count} audio")
            if s_count >= 1:
                parts.append(f"{s_count} {'subtitle' if s_count == 1 else 'subtitles'}")
            self.tracks_btn.setToolTip(f"Tracks: {' · '.join(parts)}")

    def _open_tracks_menu(self):
        if self.media_player is None or self.tracks_btn is None:
            return
        menu = _build_media_tracks_menu(self, self.media_player, on_selected=self._sync_media_tracks)
        if not menu.isEmpty():
            menu.exec(self.tracks_btn.mapToGlobal(QPoint(0, self.tracks_btn.height())))

    def _build_3d_body(self, auto_load: bool):
        self._3d_container = QWidget(self)
        self._3d_layout = QVBoxLayout(self._3d_container)
        self._3d_layout.setContentsMargins(0, 0, 0, 0)
        self._layout.addWidget(self._3d_container, 1)

        if auto_load:
            self._mount_3d_webview()
        else:
            self._load_3d_btn = ResponsiveButton("Load 3D", icon_name="cube_3d", parent=self._3d_container)
            self._load_3d_btn.setProperty("role", "tool")
            self._load_3d_btn.refresh_icon(self.app.colors["text"])
            self._load_3d_btn.clicked.connect(self._mount_3d_webview)
            self._3d_layout.addWidget(self._load_3d_btn, 0, Qt.AlignmentFlag.AlignCenter)

    def _mount_3d_webview(self):
        if self.web_view is not None or QWebEngineView is None or self._3d_container is None:
            return
        if self._load_3d_btn is not None:
            self._load_3d_btn.hide()
            self._load_3d_btn.deleteLater()
            self._load_3d_btn = None
        url = self._host_3d.create_tile_url(self.path)
        if not url:
            lbl = QLabel("3D unavailable", self._3d_container)
            lbl.setObjectName("PreviewMuted")
            lbl.setAlignment(Qt.AlignmentFlag.AlignCenter)
            self._3d_layout.addWidget(lbl)
            return
        view = QWebEngineView(self._3d_container)
        _configure_web_view(view)
        view.installEventFilter(self)
        fp = view.focusProxy()
        if fp is not None:
            fp.installEventFilter(self)
        for child in view.findChildren(QWidget):
            child.installEventFilter(self)
        view.loadFinished.connect(
            lambda ok, v=view: ok and v.page().runJavaScript(
                "var tb = document.querySelector('.toolbar'); if (tb) tb.style.display = 'none';"
            )
        )
        view.setUrl(QUrl(url))
        self._3d_url = url
        self.web_view = view
        self._3d_layout.addWidget(view, 1)
        self._set_memory_parts(web3d=80 * 1024 * 1024)

    def set_gif_visible(self, visible: bool):
        if self.tile_kind != "gif" or self.image_widget is None:
            return
        movie = getattr(self.image_widget, "_movie", None)
        if movie is not None:
            movie.setPaused(not visible)

    def set_thumbnail(self, pixmap: QPixmap):
        if self.image_widget is not None:
            self.image_widget.show_pixmap(pixmap)

    def resizeEvent(self, event):
        super().resizeEvent(event)
        if self._poster_label is not None and not self.media_active:
            self._refresh_poster_pixmap()

    def unload_to_skeleton(self, *, deferred: bool = False):
        """Release heavy widgets & media decoders back to a static zero-CPU skeleton."""
        if self.load_state == "skeleton" and not deferred:
            return
        self.cleanup()
        self._poster_pixmap = None
        self._set_memory_parts(base=0, media=0, web3d=0)
        self._clear_layout_widgets()
        self._mount_skeleton(animated=False, hint="Memory limit\nClick to load" if deferred else "")
        if deferred:
            self.setCursor(Qt.CursorShape.PointingHandCursor)
            self.setToolTip(f"{self.path.name}\nPaused by preview memory limit — click to load on demand")

    def cleanup(self):
        self.release_media_player()
        if self.image_widget is not None:
            self.image_widget.clear_media()
        if self.web_view is not None:
            self.web_view.setUrl(QUrl("about:blank"))
            self._host_3d.release_tile_host(self._3d_url)
            self._3d_url = None
            self._set_memory_parts(web3d=0)

    def eventFilter(self, obj, event):
        if self.web_view is not None:
            if obj is self.web_view and event.type() == QEvent.Type.ChildAdded:
                child = event.child()
                if isinstance(child, QWidget):
                    child.installEventFilter(self)
            elif event.type() == QEvent.Type.MouseButtonDblClick and event.button() == Qt.MouseButton.LeftButton:
                if obj is self.web_view or (isinstance(obj, QWidget) and self.web_view.isAncestorOf(obj)):
                    if callable(self._on_activate):
                        self._on_activate(self.path)
                        return True
        return super().eventFilter(obj, event)

    def mouseDoubleClickEvent(self, event):
        if event.button() == Qt.MouseButton.LeftButton and callable(self._on_activate):
            self._on_activate(self.path)
            event.accept()
            return
        super().mouseDoubleClickEvent(event)


class _MultiPreviewGrid(QScrollArea):
    """Viewport-lazy, memory-capped proportional grid with progressive chunked skeletons,
    off-process decoding (zero Python GIL contention), and LRU eviction back to skeletons.
    """

    MAX_TILES = 400
    PRELOAD_MARGIN_PX = 180
    INITIAL_MOUNT_CHUNK = 24
    MOUNT_CHUNK_SIZE = 24
    MAX_INFLIGHT_TILES = 4
    MAX_ACTIVE_GIFS = 4
    FRAME_DRAIN_BUDGET_SEC = 0.008  # Keep UI event loop locked at 60 FPS

    def __init__(self, app, host_3d: _Embedded3DHost, on_activate, parent=None, offload_engine: _PreviewOffloadEngine | None = None):
        super().__init__(parent)
        self.app = app
        self._host_3d = host_3d
        self._on_activate = on_activate
        self._owns_offload = offload_engine is None
        self._offload = offload_engine if offload_engine is not None else _PreviewOffloadEngine(self._memory_limit_mb())

        self.setObjectName("PreviewGridScroll")
        self.setWidgetResizable(True)
        self.setFrameShape(QFrame.Shape.NoFrame)
        self.setHorizontalScrollBarPolicy(Qt.ScrollBarPolicy.ScrollBarAlwaysOff)

        self._container = QWidget(self)
        self._container.setObjectName("PreviewGridContainer")
        self._outer = QVBoxLayout(self._container)
        self._outer.setContentsMargins(2, 2, 2, 2)
        self._outer.setSpacing(3)

        self._memory_banner = QLabel("", self._container)
        self._memory_banner.setObjectName("PreviewMuted")
        self._memory_banner.setAlignment(Qt.AlignmentFlag.AlignCenter)
        self._memory_banner.setWordWrap(True)
        self._memory_banner.hide()
        self._outer.addWidget(self._memory_banner)

        self._grid_host = QWidget(self._container)
        self._grid_host.setObjectName("PreviewGridHost")
        self._grid = QGridLayout(self._grid_host)
        self._grid.setContentsMargins(0, 0, 0, 0)
        self._grid.setSpacing(3)
        # Keep mounted rows together while the scroll area reserves space for later batches.
        self._grid.setAlignment(Qt.AlignmentFlag.AlignTop)
        self._grid.setColumnStretch(0, 1)
        self._outer.addWidget(self._grid_host)

        self._overflow_label = QLabel("", self._container)
        self._overflow_label.setObjectName("PreviewMuted")
        self._overflow_label.setAlignment(Qt.AlignmentFlag.AlignCenter)
        self._overflow_label.hide()
        self._outer.addWidget(self._overflow_label)
        self._outer.addStretch(1)

        self.setWidget(self._container)

        self._tiles: list[_GridTile] = []
        self._pending_entries: list[tuple[Path, object, bool | None]] = []
        self._mounted_count = 0
        self._cols = 1
        self._tile_w = 120
        self._tile_h = 120
        self.zoom_level = 0
        self._active_media_tiles: list[_GridTile] = []
        self._user_pinned_media: _GridTile | None = None
        self._pending_grid_media: list[dict] | None = None
        self._media_cursor = 0
        self._loaded_3d_count = 0
        self._loaded_memory_bytes = 0
        self._baseline_rss_bytes = _process_memory_bytes(force=True)
        self._generation = 0
        self._inflight_count = 0
        self._load_queue: deque[_GridTile] = deque()
        self._exr_queue: list[tuple[int, _GridTile, int]] = []
        self._exr_busy = False
        self._exr_preview = _EXRPreview(self)
        self._pending_results: deque[tuple[int, int, object]] = deque()
        self._drain_scheduled = False
        self._offload.gridReady.connect(self._on_grid_result_ready)

        self._mount_timer = QTimer(self)
        self._mount_timer.setInterval(16)
        self._mount_timer.timeout.connect(self._mount_next_chunk)

        self._viewport_timer = QTimer(self)
        self._viewport_timer.setSingleShot(True)
        self._viewport_timer.setInterval(45)
        self._viewport_timer.timeout.connect(self._sync_viewport)

        self.verticalScrollBar().valueChanged.connect(self._schedule_viewport_sync)

    def _memory_limit_mb(self) -> int:
        raw = int(getattr(self.app, "preview_memory_limit_mb", 256) or 256)
        return max(64, min(2048, raw))

    def _memory_limit_bytes(self) -> int:
        return self._memory_limit_mb() * 1024 * 1024

    def _effective_memory_bytes(self) -> int:
        """Track the higher of exact tile byte accounting and real OS RSS growth above baseline."""
        rss_delta = max(0, _process_memory_bytes() - self._baseline_rss_bytes)
        worker_mem = self._offload.worker_memory_bytes()
        return max(self._loaded_memory_bytes, rss_delta + worker_mem)

    def _estimate_tile_cost(self, tile: _GridTile) -> int:
        if tile.tile_kind == "3d":
            return 2 * 1024 * 1024
        if tile.tile_kind == "gif":
            return 6 * 1024 * 1024
        if tile.tile_kind in ("image", "video", "pdf", "document"):
            dim = self._tile_target_dim(tile)
            return max(512 * 1024, dim * dim * 6)
        if tile.tile_kind in ("text", "database"):
            return 512 * 1024
        return 256 * 1024

    def _tile_target_dim(self, tile: _GridTile) -> int:
        dpr = min(2.0, max(1.0, float(self.devicePixelRatioF() or 1.0)))
        total_items = max(len(self._tiles), len(self._pending_entries))
        cap = 340 if total_items > 24 else 480
        side = max(tile.width(), tile.height(), self._tile_w, self._tile_h, 96)
        return max(180, min(cap, int(side * dpr * 1.15)))

    def _on_tile_memory_changed(self, _tile: _GridTile, delta: int):
        self._loaded_memory_bytes = max(0, self._loaded_memory_bytes + delta)

    def _grid_settings(self) -> tuple[int, str]:
        max_sim = max(1, int(getattr(self.app, "grid_max_simultaneous", 1) or 1))
        mode = getattr(self.app, "grid_playback_mode", "sequential")
        if mode not in ("sequential", "visible", "manual"):
            mode = "sequential"
        return max_sim, mode

    def apply_settings(self):
        """Immediately apply updated simultaneous-preview / playback / memory-limit settings."""
        self._offload.set_memory_limit_mb(self._memory_limit_mb())
        if not self._tiles:
            return
        visible, _pre, _far = self._classify_viewport_tiles()
        self._evict_for_budget(self._memory_limit_bytes(), set(visible), allow_evict_visible=True)
        self._sync_viewport()

    def pause_all_media(self):
        for tile in list(self._active_media_tiles):
            tile.release_media_player()
        self._active_media_tiles.clear()
        self._user_pinned_media = None
        for tile in self._tiles:
            tile.mute_and_quiet()
            tile.set_gif_visible(False)

    def clear_grid(self):
        self._mount_timer.stop()
        self._viewport_timer.stop()
        self._pending_entries.clear()
        self._mounted_count = 0
        self._load_queue.clear()
        self._pending_results.clear()
        self._drain_scheduled = False
        self._inflight_count = 0
        self._exr_queue.clear()
        self._exr_busy = False
        self._exr_preview.cancel()
        self._generation += 1
        self._active_media_tiles.clear()
        self._user_pinned_media = None
        self._media_cursor = 0
        self._loaded_3d_count = 0
        self._loaded_memory_bytes = 0
        for tile in self._tiles:
            tile.cleanup()
        self._host_3d.stop_tile_hosts()
        while self._grid.count():
            child = self._grid.takeAt(0)
            if child.widget() is not None:
                child.widget().deleteLater()
        self._tiles.clear()
        self._grid_host.setMinimumHeight(0)
        self._memory_banner.hide()
        self._overflow_label.hide()
        self._baseline_rss_bytes = _process_memory_bytes(force=True)

    def _focus_audio_tile(self, active_tile: _GridTile):
        for tile in self._tiles:
            if tile is not active_tile:
                tile.mute_and_quiet()

    def set_items(self, entries: list[tuple[Path, object]], stat_map: dict[Path, tuple[bool, int]] | None = None):
        self.clear_grid()
        shown = entries[:self.MAX_TILES]
        if len(entries) > self.MAX_TILES:
            self._overflow_label.setText(f"Showing first {self.MAX_TILES:,} of {len(entries):,} items")
            self._overflow_label.show()

        self._pending_entries = [
            (path, item, (stat_map[path][0] if (stat_map is not None and path in stat_map) else None))
            for path, item in shown
        ]
        self._mounted_count = 0
        self._baseline_rss_bytes = _process_memory_bytes(force=True)

        self._relayout()

        self.verticalScrollBar().setValue(0)
        # Mount first screenful immediately so skeletons appear on frame 1, then stream the rest.
        self._mount_chunk(self.INITIAL_MOUNT_CHUNK)
        if self._mounted_count < len(self._pending_entries):
            self._mount_timer.start()
        QTimer.singleShot(0, self._sync_viewport)

    def _mount_chunk(self, limit: int):
        end = min(len(self._pending_entries), self._mounted_count + limit)
        cols = self._cols
        for idx in range(self._mounted_count, end):
            path, item, is_dir_hint = self._pending_entries[idx]
            tile = _GridTile(
                path=path,
                item=item,
                app=self.app,
                grid_ref=self,
                host_3d=self._host_3d,
                grid_index=idx,
                on_activate=self._on_activate,
                on_audio_focus=self._focus_audio_tile,
                on_media_request=self._on_tile_media_requested,
                on_media_finished=self._on_tile_media_finished,
                on_deferred_click=self._on_deferred_tile_clicked,
                on_memory_changed=self._on_tile_memory_changed,
                is_dir_hint=is_dir_hint,
                parent=self._grid_host,
            )
            tile.setFixedHeight(self._tile_h)
            self._tiles.append(tile)
            self._grid.addWidget(tile, idx // cols, idx % cols)
        self._mounted_count = end

    def _mount_next_chunk(self):
        if self._mounted_count >= len(self._pending_entries):
            self._mount_timer.stop()
            self._schedule_viewport_sync()
            return
        self._mount_chunk(self.MOUNT_CHUNK_SIZE)
        if self._mounted_count >= len(self._pending_entries):
            self._mount_timer.stop()
            self._schedule_viewport_sync()

    def _compute_layout_for_entries(
        self,
        entries: list[tuple[Path, object, bool | None]],
        avail_w: int,
        avail_h: int,
    ) -> tuple[int, int, int]:
        count = len(entries)
        if count == 0:
            return 1, 120, 120
        gap = self._grid.spacing()
        margins = self._outer.contentsMargins()
        usable_w = max(1, avail_w - margins.left() - margins.right())
        usable_h = max(120, avail_h - margins.top() - margins.bottom())
        has_interactive = any(
            (p.suffix.lower() in VIDEO_EXTENSIONS or p.suffix.lower() in AUDIO_EXTENSIONS or is_fast_imaginy_3d_path(p))
            for p, _item, _is_dir in entries[:48]
        )
        min_tile_w = 120 if has_interactive else 80
        min_tile_h = 110 if has_interactive else 76
        max_cols_by_width = max(1, (usable_w + gap) // (min_tile_w + gap))

        if count <= 16:
            best_score = -1.0
            best = (1, usable_w, usable_h)
            for cols in range(1, min(count, max_cols_by_width) + 1):
                rows = math.ceil(count / cols)
                cell_w = (usable_w - gap * (cols - 1)) // cols
                cell_h = (usable_h - gap * (rows - 1)) // rows
                tile_w = cell_w
                tile_h = max(min_tile_h, cell_h)
                total_h = rows * tile_h + gap * (rows - 1)
                overflow_penalty = 0.72 if total_h > usable_h else 1.0
                score = min(tile_w, tile_h) * overflow_penalty
                if score > best_score:
                    best_score = score
                    best = (cols, tile_w, tile_h)
            cols, tile_w, tile_h = best
        else:
            target_w = 148 if has_interactive else 112
            target_cols = max(2, (usable_w + gap) // (target_w + gap))
            cols = min(count, max_cols_by_width, target_cols)
            tile_w = (usable_w - gap * (cols - 1)) // cols
            tile_h = max(108 if has_interactive else 92, int(tile_w * 0.95))

        if self.zoom_level:
            scale = 1.25 ** self.zoom_level
            tile_w = min(usable_w, max(min(min_tile_w, tile_w), round(tile_w * scale)))
            tile_h = max(min(min_tile_h, tile_h), round(tile_h * scale))
            cols = max(1, min(count, (usable_w + gap) // (tile_w + gap)))
        stretched_width = math.ceil((usable_w - gap * (cols - 1)) / cols)
        return cols, stretched_width, tile_h

    def set_zoom_level(self, level: int):
        level = max(-3, min(3, level))
        if level == self.zoom_level:
            return
        self.zoom_level = level
        self._relayout()
        self._schedule_viewport_sync()

    def _relayout(self):
        total = len(self._pending_entries)
        if not total:
            return
        vp = self.viewport().size()
        cols, tile_w, tile_h = self._compute_layout_for_entries(self._pending_entries, vp.width(), vp.height())
        self._tile_w = tile_w
        total_rows = math.ceil(total / cols)
        gap = self._grid.spacing()
        self._grid_host.setMinimumHeight(total_rows * tile_h + (total_rows - 1) * gap)

        if tile_h != self._tile_h:
            self._tile_h = tile_h
            for tile in self._tiles:
                tile.setFixedHeight(tile_h)
        if cols != self._cols:
            for col in range(max(cols, self._cols)):
                self._grid.setColumnStretch(col, int(col < cols))
            self._cols = cols
            while self._grid.count():
                self._grid.takeAt(0)
            for idx, tile in enumerate(self._tiles):
                self._grid.addWidget(tile, idx // cols, idx % cols)

    def _schedule_viewport_sync(self, *_args):
        if self._tiles:
            self._viewport_timer.start()

    def _classify_viewport_tiles(self) -> tuple[list[_GridTile], list[_GridTile], list[_GridTile]]:
        """Partition tiles into (visible, preload_band, far_offscreen) relative to the scroll viewport."""
        if not self._tiles:
            return [], [], []
        scroll_y = self.verticalScrollBar().value()
        vp_h = max(120, self.viewport().height())
        vp_top = scroll_y
        vp_bottom = scroll_y + vp_h
        pre_top = vp_top - self.PRELOAD_MARGIN_PX
        pre_bottom = vp_bottom + self.PRELOAD_MARGIN_PX
        evict_top = vp_top - int(vp_h * 1.6)
        evict_bottom = vp_bottom + int(vp_h * 1.6)
        cols = max(1, self._cols)
        stride = self._tile_h + self._grid.spacing()

        visible: list[_GridTile] = []
        preload: list[_GridTile] = []
        far: list[_GridTile] = []
        for tile in self._tiles:
            row = tile.grid_index // cols
            top = row * stride
            bottom = top + self._tile_h
            if bottom >= vp_top and top <= vp_bottom:
                visible.append(tile)
            elif bottom >= pre_top and top <= pre_bottom:
                preload.append(tile)
            elif bottom < evict_top or top > evict_bottom:
                far.append(tile)
        return visible, preload, far

    def _evict_tile(self, tile: _GridTile, *, deferred: bool = False):
        if tile in self._active_media_tiles:
            self._active_media_tiles.remove(tile)
        if tile is self._user_pinned_media:
            self._user_pinned_media = None
        if tile.web_view is not None:
            self._loaded_3d_count = max(0, self._loaded_3d_count - 1)
        tile.unload_to_skeleton(deferred=deferred)

    def _evict_for_budget(self, target_bytes: int, protected: set[_GridTile], *, allow_evict_visible: bool = False) -> bool:
        """Evict least-recently-used loaded tiles back to skeletons until within target_bytes."""
        if self._effective_memory_bytes() <= target_bytes:
            return True
        candidates = [t for t in self._tiles if t.load_state == "loaded" and t not in protected]
        candidates.sort(key=lambda t: t.last_used_at)
        for tile in candidates:
            self._evict_tile(tile, deferred=False)
            if self._loaded_memory_bytes <= target_bytes and self._effective_memory_bytes() <= target_bytes:
                return True
        if allow_evict_visible and self._effective_memory_bytes() > target_bytes:
            vis_candidates = [t for t in self._tiles if t.load_state == "loaded" and t in protected]
            vis_candidates.sort(key=lambda t: t.last_used_at)
            for tile in vis_candidates:
                self._evict_tile(tile, deferred=True)
                if self._loaded_memory_bytes <= target_bytes:
                    return True
        return self._effective_memory_bytes() <= target_bytes

    def _update_memory_banner(self):
        deferred_count = sum(1 for t in self._tiles if t.load_state == "deferred")
        if deferred_count <= 0:
            self._memory_banner.hide()
            return
        loaded_count = sum(1 for t in self._tiles if t.load_state == "loaded")
        limit_mb = self._memory_limit_mb()
        self._memory_banner.setText(
            f"Memory limit active ({limit_mb} MB) · {loaded_count:,} loaded, {deferred_count:,} kept as skeletons · Click any skeleton to load"
        )
        self._memory_banner.show()

    def shutdown(self):
        self.clear_grid()
        if self._owns_offload:
            self._offload.shutdown()

    def _sync_viewport(self):
        if not self._tiles:
            return
        visible, preload, far = self._classify_viewport_tiles()
        visible_set = set(visible)
        preload_set = set(preload)
        keep_set = visible_set | preload_set
        now = monotonic()
        budget = self._memory_limit_bytes()

        # Touch visible loaded tiles so LRU always protects what the user is looking at.
        active_gifs = 0
        for tile in self._tiles:
            if tile.load_state == "loaded":
                if tile in visible_set:
                    tile.last_used_at = now
                if tile.tile_kind == "gif":
                    can_play = (tile in visible_set) and (active_gifs < self.MAX_ACTIVE_GIFS)
                    if can_play:
                        active_gifs += 1
                    tile.set_gif_visible(can_play)

        # Cancel queued tiles that scrolled out of view before ever touching disk.
        if self._load_queue:
            kept_queue: deque[_GridTile] = deque()
            while self._load_queue:
                q_tile = self._load_queue.popleft()
                if q_tile in keep_set and q_tile.load_state == "queued":
                    kept_queue.append(q_tile)
                elif q_tile.load_state == "queued":
                    q_tile.reset_to_idle_skeleton()
            self._load_queue = kept_queue

        # Always release far off-screen tiles when memory exceeds 65% of limit OR grid is large.
        if len(self._tiles) > 24 or self._effective_memory_bytes() > int(budget * 0.65):
            for tile in far:
                if tile.load_state == "loaded":
                    self._evict_tile(tile, deferred=False)

        # Re-open deferred visible tiles if memory headroom became available after scrolling.
        for tile in visible:
            if tile.load_state == "deferred":
                est = self._estimate_tile_cost(tile)
                if self._evict_for_budget(max(0, budget - est), visible_set):
                    tile.reset_to_idle_skeleton()

        # Enqueue visible tiles first; only preload neighbors when under 70% of memory limit.
        candidates = list(visible)
        if self._effective_memory_bytes() < int(budget * 0.70):
            candidates.extend(preload)

        queued_set = set(self._load_queue)
        for tile in candidates:
            if tile.load_state == "skeleton" and tile not in queued_set:
                tile.load_state = "queued"
                self._load_queue.append(tile)
                queued_set.add(tile)

        self._pump_load_queue(visible_set)
        self._update_memory_banner()
        self._sync_media_playback(visible)

    def _on_deferred_tile_clicked(self, tile: _GridTile):
        """User explicitly clicked a memory-capped skeleton: evict oldest tile and load this one."""
        if tile.load_state != "deferred":
            return
        budget = self._memory_limit_bytes()
        est = self._estimate_tile_cost(tile)
        self._evict_for_budget(max(0, budget - est), {tile}, allow_evict_visible=True)
        tile.reset_to_idle_skeleton()
        tile.load_state = "queued"
        self._load_queue.appendleft(tile)
        self._pump_load_queue({tile}, force_one=True)
        self._update_memory_banner()

    def _pump_load_queue(self, visible_set: set[_GridTile] | None = None, *, force_one: bool = False):
        if visible_set is None:
            visible, _pre, _far = self._classify_viewport_tiles()
            visible_set = set(visible)
        budget = self._memory_limit_bytes()
        forced_used = False

        while self._inflight_count < self.MAX_INFLIGHT_TILES and self._load_queue:
            tile = self._load_queue.popleft()
            if tile.load_state != "queued":
                continue
            est = self._estimate_tile_cost(tile)
            has_room = self._evict_for_budget(max(0, budget - est), visible_set)
            if not has_room and not (force_one and not forced_used):
                tile.mark_memory_deferred()
                continue
            if force_one and not forced_used:
                forced_used = True
            self._dispatch_tile_load(tile)

    def _dispatch_tile_load(self, tile: _GridTile):
        tile.load_state = "loading"
        tile.set_loading_visual(True)
        self._inflight_count += 1
        gen = self._generation
        max_dim = self._tile_target_dim(tile)
        dark_mode = bool(self.app.dark_mode)
        colors = self.app.colors.copy()
        folder_size_str = tile.lookup_folder_size_text() if tile.tile_kind == "folder" else ""
        self._offload.submit_grid_tile(
            gen_fn=lambda: self._generation,
            gen=gen,
            idx=tile.grid_index,
            path=tile.path,
            tile_kind=tile.tile_kind,
            max_dim=max_dim,
            dark_mode=dark_mode,
            colors=colors,
            folder_size_str=folder_size_str,
        )

    def _on_grid_result_ready(self, gen: int, idx: int, payload):
        if gen != self._generation:
            return
        self._pending_results.append((gen, idx, payload))
        if not self._drain_scheduled:
            self._drain_scheduled = True
            QTimer.singleShot(0, self._drain_worker_results)

    def _drain_worker_results(self):
        self._drain_scheduled = False
        processed = 0
        any_video_loaded = False
        max_sim, _mode = self._grid_settings()
        started = monotonic()
        visible, preload, _far = self._classify_viewport_tiles()
        visible_set = set(visible)
        keep_set = visible_set | set(preload)
        budget = self._memory_limit_bytes()
        active_gifs = sum(1 for t in visible if t.tile_kind == "gif" and t.load_state == "loaded")

        while self._pending_results and processed < 4 and (monotonic() - started) < self.FRAME_DRAIN_BUDGET_SEC:
            gen, idx, payload = self._pending_results.popleft()
            if gen != self._generation:
                continue
            self._inflight_count = max(0, self._inflight_count - 1)
            if payload is None or not (0 <= idx < len(self._tiles)):
                continue
            tile = self._tiles[idx]
            if tile.load_state != "loading":
                continue

            # If the tile already scrolled out of view while decoding, drop the decoded payload immediately.
            if tile not in keep_set:
                tile.reset_to_idle_skeleton()
                processed += 1
                continue

            if payload.get("kind") == "exr":
                self._exr_queue.append((gen, tile, int(payload.get("max_dim", 360))))
                self._pump_exr_queue()
                processed += 1
                continue

            # Enforce memory budget right before committing new QPixmap / QMovie / WebView memory.
            if self._effective_memory_bytes() > budget:
                if not self._evict_for_budget(budget, visible_set):
                    tile.mark_memory_deferred()
                    processed += 1
                    continue

            auto_3d = False
            if payload.get("kind") == "3d" and self._loaded_3d_count < max_sim and self._effective_memory_bytes() < int(budget * 0.65):
                auto_3d = True
                self._loaded_3d_count += 1

            allow_gif = active_gifs < self.MAX_ACTIVE_GIFS
            tile.apply_loaded_payload(payload, auto_load_3d=auto_3d, allow_gif_anim=allow_gif)
            if tile.tile_kind == "gif" and allow_gif:
                active_gifs += 1
            if tile.tile_kind == "video":
                any_video_loaded = True
            processed += 1

        if self._load_queue and self._inflight_count < self.MAX_INFLIGHT_TILES:
            self._pump_load_queue(visible_set)

        self._update_memory_banner()

        if any_video_loaded:
            self._sync_media_playback(visible)

        if self._pending_results and not self._drain_scheduled:
            self._drain_scheduled = True
            QTimer.singleShot(16, self._drain_worker_results)

    def _pump_exr_queue(self):
        if self._exr_busy or not self._exr_queue:
            return
        gen, tile, max_dim = self._exr_queue.pop(0)
        if gen != self._generation:
            self._pump_exr_queue()
            return
        self._exr_busy = True
        self._exr_preview.load(
            tile.path,
            max_dim,
            lambda pixmap, g=gen, t=tile: self._finish_exr_tile(g, t, pixmap),
        )

    def _finish_exr_tile(self, gen: int, tile: _GridTile, pixmap: QPixmap):
        self._exr_busy = False
        if gen == self._generation and tile.load_state == "loading":
            qimg = pixmap.toImage() if not pixmap.isNull() else None
            tile.apply_loaded_payload({"kind": "image", "qimage": qimg})
        self._pump_exr_queue()

    # ── Smart visible-only & sequential media playback scheduler ─────────

    def _sync_media_playback(self, visible_tiles: list[_GridTile] | None = None):
        if not self._tiles:
            return
        if visible_tiles is None:
            visible_tiles, _pre, _far = self._classify_viewport_tiles()
        visible_set = set(visible_tiles)
        max_sim, mode = self._grid_settings()

        # 1. Immediately release players on tiles that scrolled out of the visible viewport.
        still_active: list[_GridTile] = []
        for tile in self._active_media_tiles:
            if tile in visible_set and tile.load_state == "loaded" and not tile.media_failed:
                still_active.append(tile)
            else:
                tile.release_media_player()
                if tile is self._user_pinned_media:
                    self._user_pinned_media = None
        self._active_media_tiles = still_active

        # 2. Enforce the simultaneous live preview limit.
        while len(self._active_media_tiles) > max_sim:
            drop_idx = 0
            if self._active_media_tiles[0] is self._user_pinned_media and len(self._active_media_tiles) > 1:
                drop_idx = 1
            dropped = self._active_media_tiles.pop(drop_idx)
            dropped.release_media_player()

        visible_videos = [
            t for t in visible_tiles
            if t.tile_kind == "video" and t.load_state == "loaded" and not t.media_failed
        ]

        if mode == "manual":
            for tile in self._active_media_tiles:
                tile.set_loop_mode(True)
            self._apply_pending_grid_media()
            return

        if not visible_videos:
            self._apply_pending_grid_media()
            return

        if mode == "visible":
            for tile in self._active_media_tiles:
                tile.set_loop_mode(True)
            for tile in visible_videos:
                if len(self._active_media_tiles) >= max_sim:
                    break
                if tile not in self._active_media_tiles:
                    tile.start_media_playback(loop=True, unmute=False)
                    self._active_media_tiles.append(tile)
            self._apply_pending_grid_media()
            return

        # Sequential mode ("sequential"): play up to max_sim visible videos; when one finishes, start the next!
        should_loop = len(visible_videos) <= max_sim
        for tile in self._active_media_tiles:
            if tile.tile_kind == "video":
                tile.set_loop_mode(should_loop)

        if len(self._active_media_tiles) < min(max_sim, len(visible_videos)):
            cursor = self._media_cursor
            ordered = [t for t in visible_videos if t.grid_index >= cursor] + [
                t for t in visible_videos if t.grid_index < cursor
            ]
            for tile in ordered:
                if len(self._active_media_tiles) >= max_sim:
                    break
                if tile not in self._active_media_tiles:
                    tile.start_media_playback(loop=should_loop, unmute=False)
                    self._active_media_tiles.append(tile)
                    self._media_cursor = (tile.grid_index + 1) % max(1, len(self._tiles))
        self._apply_pending_grid_media()

    def _apply_pending_grid_media(self):
        pending = self._pending_grid_media
        if not pending:
            return
        remaining = []
        by_path = {str(tile.path): tile for tile in self._tiles}
        for rec in pending:
            if not isinstance(rec, dict):
                continue
            tile = by_path.get(str(rec.get("path") or ""))
            if tile is None or tile.load_state != "loaded":
                remaining.append(rec)
                continue
            tile._restore_media = rec
            unmute = rec.get("muted") is not True
            self._on_tile_media_requested(tile, unmute)
        self._pending_grid_media = remaining or None

    def _on_tile_media_finished(self, tile: _GridTile):
        if tile in self._active_media_tiles:
            self._active_media_tiles.remove(tile)
        if tile is self._user_pinned_media:
            self._user_pinned_media = None
        tile.release_media_player()
        if self._tiles:
            self._media_cursor = (tile.grid_index + 1) % len(self._tiles)
            self._sync_media_playback()

    def _on_tile_media_requested(self, tile: _GridTile, unmute: bool):
        max_sim, mode = self._grid_settings()
        self._user_pinned_media = tile
        if tile not in self._active_media_tiles:
            while len(self._active_media_tiles) >= max_sim:
                dropped = self._active_media_tiles.pop(0)
                dropped.release_media_player()
            self._active_media_tiles.append(tile)
        visible_tiles, _pre, _far = self._classify_viewport_tiles()
        visible_videos = [
            t for t in visible_tiles
            if t.tile_kind == "video" and t.load_state == "loaded" and not t.media_failed
        ]
        should_loop = (
            mode != "sequential"
            or tile.tile_kind == "audio"
            or len(visible_videos) <= max_sim
        )
        tile.start_media_playback(loop=should_loop, unmute=unmute)

    def resizeEvent(self, event):
        super().resizeEvent(event)
        if self._tiles or self._pending_entries:
            self._relayout()
            self._schedule_viewport_sync()


class _ZoomableTextView(QTextEdit):
    """Read-only rich HTML viewer (Markdown preview / binary cards) supporting Cmd+Scroll and pinch zoom."""

    def __init__(self, on_font_step, parent=None):
        super().__init__(parent)
        self._on_font_step = on_font_step
        self._pinch_accum = 0.0

    def event(self, ev):
        if ev.type() == QEvent.Type.NativeGesture:
            try:
                if ev.gestureType() == Qt.NativeGestureType.ZoomNativeGesture:
                    self._pinch_accum += float(ev.value())
                    if abs(self._pinch_accum) >= 0.08:
                        step = 1 if self._pinch_accum > 0 else -1
                        self._pinch_accum = 0.0
                        self._on_font_step(step)
                    ev.accept()
                    return True
            except Exception:
                pass
        return super().event(ev)

    def wheelEvent(self, event):
        mods = event.modifiers()
        if mods & (Qt.KeyboardModifier.ControlModifier | Qt.KeyboardModifier.MetaModifier):
            delta = event.angleDelta().y() or event.pixelDelta().y()
            if delta != 0:
                self._on_font_step(1 if delta > 0 else -1)
                event.accept()
                return
        super().wheelEvent(event)


_HIGHLIGHTER_STYLE_CACHE: dict[bool, dict] = {}


def _pygments_qformat_map(dark_mode: bool) -> dict:
    """Build a compact cached {PygmentsToken: QTextCharFormat} table for fast viewport highlighting."""
    if dark_mode in _HIGHLIGHTER_STYLE_CACHE:
        return _HIGHLIGHTER_STYLE_CACHE[dark_mode]
    fmt_map: dict = {}
    style_cls = _get_code_pygments_style(dark_mode)
    styles = getattr(style_cls, "styles", None)
    if isinstance(styles, dict):
        for token, spec in styles.items():
            if not spec:
                continue
            fmt = QTextCharFormat()
            for part in str(spec).split():
                if part == "bold":
                    fmt.setFontWeight(QFont.Weight.Bold)
                elif part == "italic":
                    fmt.setFontItalic(True)
                elif part == "underline":
                    fmt.setFontUnderline(True)
                elif part.startswith("#") and len(part) in (4, 7):
                    fmt.setForeground(QColor(part))
            fmt_map[token] = fmt
    _HIGHLIGHTER_STYLE_CACHE[dark_mode] = fmt_map
    return fmt_map


class _PygmentsLineHighlighter(QSyntaxHighlighter):
    """Fast per-line QSyntaxHighlighter backed by Pygments (skips long minified lines so UI never freezes)."""

    MAX_LINE_HIGHLIGHT_CHARS = 3000

    def __init__(self, document):
        super().__init__(document)
        self._lexer = None
        self._formats: dict = {}
        self._enabled = False

    def configure(self, path: Path | None, sample: str, dark_mode: bool, enabled: bool):
        self._enabled = bool(enabled) and get_lexer_for_filename is not None
        self._lexer = None
        self._formats = _pygments_qformat_map(dark_mode) if self._enabled else {}
        if self._enabled and path is not None:
            suffix = path.suffix.lower()
            explicit = _EXPLICIT_CODE_LEXERS.get(suffix)
            if explicit and get_lexer_by_name is not None:
                try:
                    self._lexer = get_lexer_by_name(explicit[0], stripnl=False)
                except ClassNotFound:
                    self._lexer = None
            if self._lexer is None:
                try:
                    self._lexer = get_lexer_for_filename(path.name, sample[:4096], stripnl=False)
                except ClassNotFound:
                    self._lexer = None
            if self._lexer is not None and TextLexer is not None and isinstance(self._lexer, TextLexer):
                self._lexer = None
                self._enabled = False
        self.rehighlight()

    def _format_for_token(self, token):
        cur = token
        while cur is not None:
            fmt = self._formats.get(cur)
            if fmt is not None:
                return fmt
            cur = getattr(cur, "parent", None)
        return None

    def highlightBlock(self, text: str):
        if not self._enabled or self._lexer is None or not text or len(text) > self.MAX_LINE_HIGHLIGHT_CHARS:
            return
        pos = 0
        try:
            for token, value in self._lexer.get_tokens(text):
                length = len(value)
                if length:
                    fmt = self._format_for_token(token)
                    if fmt is not None:
                        self.setFormat(pos, length, fmt)
                    pos += length
        except Exception:
            pass


class _LineNumberGutter(QWidget):
    """Lightweight line-number gutter painting only currently visible blocks."""

    def __init__(self, editor: "_StreamingCodeView"):
        super().__init__(editor)
        self._editor = editor

    def sizeHint(self):
        return QSize(self._editor.gutter_width(), 0)

    def paintEvent(self, event):
        self._editor.paint_gutter(event)


class _StreamingCodeView(QPlainTextEdit):
    """Instant, chunk-streaming code & plain-text viewer built on QPlainTextEdit.

    Reads only the first 48 KB immediately (<2 ms even on 500 MB files) and streams
    additional 64 KB chunks smoothly on scroll up to a 4 MB in-memory window.
    """

    INITIAL_CHUNK_BYTES = 48 * 1024
    STREAM_CHUNK_BYTES = 64 * 1024
    MAX_STREAM_BYTES = 4 * 1024 * 1024

    def __init__(self, app, on_font_step, parent=None):
        super().__init__(parent)
        self.app = app
        self._on_font_step = on_font_step
        self._pinch_accum = 0.0
        self.setObjectName("PreviewCode")
        self.setReadOnly(True)
        self.setLineWrapMode(QPlainTextEdit.LineWrapMode.NoWrap)

        self._show_line_numbers = True
        self._font_size = 12
        self._is_prose = False
        self._stream_path: Path | None = None
        self._stream_offset = 0
        self._stream_total_bytes = 0
        self._stream_eof = True
        self._stream_is_bin = False
        self._streaming_busy = False
        self._raw_loaded_text = ""

        self._gutter = _LineNumberGutter(self)
        self._highlighter = _PygmentsLineHighlighter(self.document())

        self.blockCountChanged.connect(self._update_gutter_margins)
        self.updateRequest.connect(self._update_gutter_area)
        self.verticalScrollBar().valueChanged.connect(self._maybe_stream_more)
        self._apply_font()
        self._update_gutter_margins()

    def _apply_font(self):
        family = "-apple-system" if self._is_prose else "Menlo"
        font = QFont(family, self._font_size)
        if not self._is_prose:
            font.setStyleHint(QFont.StyleHint.Monospace)
        self.setFont(font)
        self._update_gutter_margins()

    def set_font_size(self, size: int):
        self._font_size = max(8, min(28, int(size)))
        self._apply_font()

    def set_wrap(self, wrap: bool):
        self.setLineWrapMode(
            QPlainTextEdit.LineWrapMode.WidgetWidth if wrap else QPlainTextEdit.LineWrapMode.NoWrap
        )

    def set_show_line_numbers(self, show: bool):
        self._show_line_numbers = bool(show)
        self._gutter.setVisible(self._show_line_numbers)
        self._update_gutter_margins()

    def gutter_width(self) -> int:
        if not self._show_line_numbers:
            return 0
        digits = max(3, len(str(max(1, self.blockCount()))))
        return 14 + self.fontMetrics().horizontalAdvance("9") * digits

    def _update_gutter_margins(self, *_args):
        self.setViewportMargins(self.gutter_width(), 0, 0, 0)

    def _update_gutter_area(self, rect: QRect, dy: int):
        if not self._show_line_numbers:
            return
        if dy:
            self._gutter.scroll(0, dy)
        else:
            self._gutter.update(0, rect.y(), self._gutter.width(), rect.height())
        if rect.contains(self.viewport().rect()):
            self._update_gutter_margins()

    def resizeEvent(self, event):
        super().resizeEvent(event)
        cr = self.contentsRect()
        self._gutter.setGeometry(QRect(cr.left(), cr.top(), self.gutter_width(), cr.height()))

    def paint_gutter(self, event):
        if not self._show_line_numbers:
            return
        c = self.app.colors
        painter = QPainter(self._gutter)
        painter.fillRect(event.rect(), QColor(c["alternate"]))
        painter.setPen(QColor(c["line"]))
        painter.drawLine(self._gutter.width() - 1, event.rect().top(), self._gutter.width() - 1, event.rect().bottom())

        block = self.firstVisibleBlock()
        block_num = block.blockNumber()
        top = round(self.blockBoundingGeometry(block).translated(self.contentOffset()).top())
        bottom = top + round(self.blockBoundingRect(block).height())
        painter.setPen(QColor(c["quiet"]))
        painter.setFont(self.font())
        lh = self.fontMetrics().height()
        gw = self._gutter.width() - 8

        while block.isValid() and top <= event.rect().bottom():
            if block.isVisible() and bottom >= event.rect().top():
                painter.drawText(0, top, gw, lh, Qt.AlignmentFlag.AlignRight | Qt.AlignmentFlag.AlignVCenter, str(block_num + 1))
            block = block.next()
            top = bottom
            bottom = top + round(self.blockBoundingRect(block).height())
            block_num += 1
        painter.end()

    def apply_theme(self, path: Path | None = None):
        if path is not None and not self._is_prose:
            self._highlighter.configure(path, self._raw_loaded_text[:4096], bool(self.app.dark_mode), True)
        self._gutter.update()

    def load_file(self, path: Path, *, beautify: bool = False, wrap: bool = False, font_size: int = 12) -> tuple[bool, str, str]:
        """Synchronously read ONLY the first 48 KB chunk (<2 ms) and stream the rest on scroll."""
        suffix = path.suffix.lower()
        self._is_prose = suffix in {".txt", ".log"}
        self._font_size = font_size
        self._stream_path = path
        self._stream_offset = 0
        self._stream_eof = True
        self._stream_is_bin = (suffix == ".bin")
        try:
            total_size = path.stat().st_size
        except OSError:
            return False, "", ""
        self._stream_total_bytes = total_size

        read_len = min(total_size, self.INITIAL_CHUNK_BYTES)
        try:
            with path.open("rb") as handle:
                raw = handle.read(read_len + 1)
        except OSError:
            return False, "", ""

        if not self._stream_is_bin and b"\x00" in raw[:4096]:
            return False, "", ""

        more_available = len(raw) > read_len
        chunk_bytes = raw[:read_len]
        if more_available and not self._stream_is_bin:
            # Trim back to last clean newline (avoiding splitting multi-byte UTF-8 or mid-line).
            nl = chunk_bytes.rfind(b"\n")
            if nl > read_len // 2:
                chunk_bytes = chunk_bytes[:nl + 1]

        if self._stream_is_bin:
            decoded = _decode_bin_text(chunk_bytes, truncated=more_available)
            if decoded is None:
                return False, "", ""
        else:
            decoded = chunk_bytes.decode("utf-8", errors="replace")

        self._stream_offset = len(chunk_bytes)
        self._stream_eof = (self._stream_offset >= total_size) or self._stream_is_bin or beautify
        self._raw_loaded_text = decoded

        display = beautify_code(path, decoded) if (beautify and not self._is_prose) else decoded
        self._apply_font()
        self.set_show_line_numbers(not self._is_prose)
        self.set_wrap(self._is_prose or wrap)
        self._highlighter.configure(path, display[:4096], bool(self.app.dark_mode), enabled=(not self._is_prose))
        self.setPlainText(display)
        self.verticalScrollBar().setValue(0)
        self.horizontalScrollBar().setValue(0)

        lang = self._lang_label_for(path, display, total_size)
        return True, decoded, lang

    def load_text(self, path: Path, text: str, *, beautify: bool = False, wrap: bool = False, font_size: int = 12, preserve_scroll: bool = False) -> str:
        """Display an already-loaded string (e.g. archive member or re-formatted toggle)."""
        suffix = path.suffix.lower()
        self._is_prose = suffix in {".txt", ".log"}
        self._font_size = font_size
        self._stream_path = path if path.exists() else None
        self._stream_eof = True
        self._raw_loaded_text = text

        v_sb = self.verticalScrollBar()
        h_sb = self.horizontalScrollBar()
        v_ratio = (v_sb.value() / v_sb.maximum()) if (preserve_scroll and v_sb.maximum() > 0) else 0.0
        h_val = h_sb.value() if preserve_scroll else 0

        display = beautify_code(path, text) if (beautify and not self._is_prose) else text
        self._apply_font()
        self.set_show_line_numbers(not self._is_prose)
        self.set_wrap(self._is_prose or wrap)
        self._highlighter.configure(path, display[:4096], bool(self.app.dark_mode), enabled=(not self._is_prose))
        self.setPlainText(display)

        if preserve_scroll and v_sb.maximum() > 0:
            v_sb.setValue(int(round(v_ratio * v_sb.maximum())))
        else:
            v_sb.setValue(0)
        h_sb.setValue(h_val)
        return self._lang_label_for(path, display, len(display.encode("utf-8", errors="ignore")))

    def _lang_label_for(self, path: Path, text: str, total_size: int) -> str:
        suffix = path.suffix.lower()
        explicit = _EXPLICIT_CODE_LEXERS.get(suffix)
        if explicit:
            name = explicit[1]
        elif self._is_prose:
            name = "Plain Text" if suffix == ".txt" else "Log"
        elif self._highlighter._lexer is not None:
            name = getattr(self._highlighter._lexer, "name", None) or suffix.lstrip(".").upper() or "Code"
        else:
            name = suffix.lstrip(".").upper() or "Text"
        if not self._stream_eof and total_size > self._stream_offset:
            return f"{name} · Streaming ({format_size(self._stream_offset)} / {format_size(total_size)})"
        lines = text.count("\n") + 1
        return f"{name} · {lines:,} {'line' if lines == 1 else 'lines'}"

    def _maybe_stream_more(self, value: int):
        if self._stream_eof or self._streaming_busy or self._stream_path is None:
            return
        sb = self.verticalScrollBar()
        if sb.maximum() <= 0 or value < int(sb.maximum() * 0.72):
            return
        self._streaming_busy = True
        try:
            if self._stream_offset >= self.MAX_STREAM_BYTES:
                self._stream_eof = True
                cursor = self.textCursor()
                cursor.movePosition(QTextCursor.MoveOperation.End)
                cursor.insertText(
                    f"\n\n… (streaming paused at {format_size(self._stream_offset)} of {format_size(self._stream_total_bytes)} to protect memory)"
                )
                return
            remaining = min(self.STREAM_CHUNK_BYTES, self.MAX_STREAM_BYTES - self._stream_offset)
            with self._stream_path.open("rb") as handle:
                handle.seek(self._stream_offset)
                raw = handle.read(remaining)
            if not raw:
                self._stream_eof = True
                return
            if len(raw) == remaining and (self._stream_offset + len(raw)) < self._stream_total_bytes:
                nl = raw.rfind(b"\n")
                if nl > len(raw) // 2:
                    raw = raw[:nl + 1]
            chunk_text = raw.decode("utf-8", errors="replace")
            self._stream_offset += len(raw)
            if self._stream_offset >= self._stream_total_bytes:
                self._stream_eof = True
            self._raw_loaded_text += chunk_text
            cursor = self.textCursor()
            cursor.movePosition(QTextCursor.MoveOperation.End)
            cursor.insertText(chunk_text)
        except OSError:
            self._stream_eof = True
        finally:
            self._streaming_busy = False

    def event(self, ev):
        if ev.type() == QEvent.Type.NativeGesture:
            try:
                if ev.gestureType() == Qt.NativeGestureType.ZoomNativeGesture:
                    self._pinch_accum += float(ev.value())
                    if abs(self._pinch_accum) >= 0.08:
                        step = 1 if self._pinch_accum > 0 else -1
                        self._pinch_accum = 0.0
                        self._on_font_step(step)
                    ev.accept()
                    return True
            except Exception:
                pass
        return super().event(ev)

    def wheelEvent(self, event):
        mods = event.modifiers()
        if mods & (Qt.KeyboardModifier.ControlModifier | Qt.KeyboardModifier.MetaModifier):
            delta = event.angleDelta().y() or event.pixelDelta().y()
            if delta != 0:
                self._on_font_step(1 if delta > 0 else -1)
                event.accept()
                return
        super().wheelEvent(event)


class _FolderTreeWidget(QTreeWidget):
    def __init__(self, app, parent):
        super().__init__(parent)
        self.app = app
        self._drag_start_pos = None

    def mousePressEvent(self, event):
        if event.button() == Qt.MouseButton.LeftButton:
            self._drag_start_pos = event.position().toPoint()
        super().mousePressEvent(event)

    def mouseMoveEvent(self, event):
        if (event.buttons() & Qt.MouseButton.LeftButton) and self._drag_start_pos is not None:
            distance = (event.position().toPoint() - self._drag_start_pos).manhattanLength()
            if distance >= QApplication.startDragDistance():
                item = self.itemAt(self._drag_start_pos)
                self._drag_start_pos = None
                if item is not None:
                    path = item.data(0, _FolderHierarchyPanel.ROLE_PATH)
                    if isinstance(path, Path) and path.exists():
                        start_file_drag(self, [path], fallback_icon=item.icon(0))
                        return
        super().mouseMoveEvent(event)

    def mouseReleaseEvent(self, event):
        self._drag_start_pos = None
        super().mouseReleaseEvent(event)

    def drawBranches(self, painter, rect, index):
        colors = self.app.colors
        selected = self.selectionModel().isSelected(index)
        if selected:
            painter.fillRect(rect, QColor(colors["accent"]))
        if not self.model().hasChildren(index):
            return

        rtl = self.isRightToLeft()
        x = rect.left() + self.indentation() / 2 if rtl else rect.right() + 1 - self.indentation() / 2
        y = rect.center().y() + 0.5
        painter.save()
        painter.setRenderHint(QPainter.RenderHint.Antialiasing)
        pen = QPen(QColor(colors["selected_text"] if selected else colors["muted"]), 1.5)
        pen.setCapStyle(Qt.PenCapStyle.RoundCap)
        painter.setPen(pen)
        if self.isExpanded(index):
            tip = QPointF(x, y + 2)
            painter.drawLine(QPointF(x - 3.5, y - 1.5), tip)
            painter.drawLine(tip, QPointF(x + 3.5, y - 1.5))
        else:
            direction = -1 if rtl else 1
            tip = QPointF(x + 2 * direction, y)
            painter.drawLine(QPointF(x - 1.5 * direction, y - 3.5), tip)
            painter.drawLine(tip, QPointF(x - 1.5 * direction, y + 3.5))
        painter.restore()


class _FolderHierarchyPanel(QFrame):
    """Left-side expandable folder/file tree inside PreviewPanel for nested folder-only directories."""

    _size_ready = Signal(object, object, object)

    ROLE_PATH = Qt.ItemDataRole.UserRole
    ROLE_IS_DIR = Qt.ItemDataRole.UserRole + 1
    ROLE_POPULATED = Qt.ItemDataRole.UserRole + 2
    ROLE_PLACEHOLDER = Qt.ItemDataRole.UserRole + 3
    ROLE_INFO = Qt.ItemDataRole.UserRole + 4
    ROLE_NUMBER = Qt.ItemDataRole.UserRole + 5
    COLUMN_LABELS = ("Name", "Size", "Items", "Dirs")

    MAX_TREE_CHILDREN = 200
    MAX_DRILL_FOLDERS = 200
    MAX_DRILL_DEPTH = 10
    MAX_EMPTY_EXPAND_NODES = 30
    MAX_EMPTY_EXPAND_DEPTH = 4

    def __init__(self, app, on_select_node, on_open_folder, on_refresh, parent=None):
        super().__init__(parent)
        self.app = app
        self._on_select_node = on_select_node
        self._on_open_folder = on_open_folder
        self._on_refresh = on_refresh
        self.root_path: Path | None = None
        self.sort_column = 0
        self.sort_descending = False
        self._suppress_selection = False
        self._size_cancelled = threading.Event()
        self._size_nodes: dict[Path, QTreeWidgetItem | None] = {}
        self._size_queue: list[Path] = []
        self._measuring_sizes = False
        self._root_counts = ""
        self._size_timer = QTimer(self)
        self._size_timer.setSingleShot(True)
        self._size_timer.timeout.connect(self._start_folder_sizes)
        self._size_ready.connect(self._apply_folder_size)

        self.setObjectName("PreviewFolderTreePanel")
        self.setMinimumWidth(235)

        layout = QVBoxLayout(self)
        layout.setContentsMargins(0, 0, 0, 0)
        layout.setSpacing(0)

        self._root_size_label = QLabel(self)
        self._root_size_label.setObjectName("PreviewTreeMeta")

        self.tree = _FolderTreeWidget(app, self)
        self.tree.setObjectName("PreviewFolderTree")
        self.tree.setProperty("fileTable", True)
        self._update_headings()
        self.tree.headerItem().setToolTip(2, "Items shown directly in the folder, including directories")
        self.tree.headerItem().setToolTip(3, "Directories shown directly in the folder")
        self.tree.setRootIsDecorated(True)
        self.tree.setIndentation(16)
        self.tree.setIconSize(QSize(18, 18))
        self.tree.setAlternatingRowColors(True)
        self.tree.setSelectionBehavior(QAbstractItemView.SelectionBehavior.SelectRows)
        self.tree.setUniformRowHeights(True)
        self.tree.setAnimated(True)
        self.tree.setExpandsOnDoubleClick(False)
        self.tree.setTextElideMode(Qt.TextElideMode.ElideRight)
        self.tree.setContextMenuPolicy(Qt.ContextMenuPolicy.CustomContextMenu)
        tree_hdr = self.tree.header()
        tree_hdr.setSectionsClickable(True)
        tree_hdr.setHighlightSections(False)
        tree_hdr.setStretchLastSection(False)
        tree_hdr.setSectionResizeMode(0, QHeaderView.ResizeMode.Stretch)
        for column in (1, 2, 3):
            tree_hdr.setSectionResizeMode(column, QHeaderView.ResizeMode.ResizeToContents)
        tree_hdr.sectionClicked.connect(self._header_clicked)

        self.tree.itemExpanded.connect(self._on_item_expanded)
        self.tree.currentItemChanged.connect(self._on_current_changed)
        self.tree.itemDoubleClicked.connect(self._on_item_double_clicked)
        self.tree.customContextMenuRequested.connect(self._on_context_menu)
        layout.addWidget(self.tree, 1)
        layout.addWidget(self._root_size_label)

    def clear_tree(self):
        self._size_cancelled.set()
        self._size_nodes.clear()
        self._size_queue.clear()
        self._size_timer.stop()
        self._measuring_sizes = False
        self._suppress_selection = True
        try:
            self.tree.clear()
        finally:
            self._suppress_selection = False
        self.root_path = None
        self._root_size_label.setText("")
        self._root_size_label.setToolTip("")

    def _lookup_cached_folder_size(self, path: Path) -> tuple[int | None, bool]:
        try:
            saved = self.app.scanner.cache.get("sizes", path, folder_stamp(path.lstat()))
            if saved and saved[1] and isinstance(saved[1][0], int):
                return saved[1][0], bool(len(saved[1]) > 2 and saved[1][2])
        except Exception:
            pass
        return None, False

    @staticmethod
    def _scan_dir(path: Path) -> tuple[list[Path], list[tuple[Path, int]], int, str]:
        dirs: list[Path] = []
        files: list[tuple[Path, int]] = []
        direct_file_bytes = 0
        try:
            with os.scandir(path) as it:
                for entry in it:
                    if entry.name.startswith("."):
                        continue
                    child_path = path / entry.name
                    try:
                        est = entry.stat(follow_symlinks=False)
                        if stat.S_ISDIR(est.st_mode):
                            dirs.append(child_path)
                        else:
                            size = est.st_size if stat.S_ISREG(est.st_mode) else 0
                            files.append((child_path, size))
                            direct_file_bytes += size
                    except OSError:
                        files.append((child_path, 0))
        except OSError as exc:
            return [], [], 0, exc.strerror or str(exc)
        dirs.sort(key=lambda p: p.name.casefold())
        files.sort(key=lambda pair: pair[0].name.casefold())
        return dirs, files, direct_file_bytes, ""

    def _numeric_sort_key(self, value):
        if value is None:
            return (1, 0)
        return (0, -value if self.sort_descending else value)

    def _folder_sort_bytes(self, path: Path) -> int:
        cached_bytes, _cached_err = self._lookup_cached_folder_size(path)
        if cached_bytes is not None:
            return cached_bytes
        return -1

    @staticmethod
    def _folder_size_text(size: Size) -> str:
        if size.bytes is None:
            return "…" if not size.errors else "—"
        return f"{'≥ ' if size.errors else ''}{format_size(size.bytes)}"

    def _queue_folder_size(self, path: Path, node: QTreeWidgetItem | None):
        self._size_nodes[path] = node
        self._size_queue.append(path)
        if not self._measuring_sizes:
            self._size_timer.start(0)

    def _start_folder_sizes(self):
        if self._measuring_sizes or not self._size_queue or self.root_path is None:
            return
        self._measuring_sizes = True
        paths, self._size_queue = self._size_queue, []
        cache = self.app.scanner.cache
        scan = Scan(self.root_path, self._size_cancelled, self.app.refresh_minutes * 60)

        def measure():
            try:
                for path in paths:
                    if scan.cancelled.is_set():
                        break
                    try:
                        _, size = folder_size(path, scan, cache)
                    except Exception:
                        size = Size(note="Unavailable", errors=1)
                    if not scan.cancelled.is_set():
                        self._size_ready.emit(scan.cancelled, path, size)
            finally:
                if not scan.cancelled.is_set():
                    self._size_ready.emit(scan.cancelled, None, None)

        threading.Thread(target=measure, name="Preview folder sizes", daemon=True).start()

    def _apply_folder_size(self, cancelled, path, size):
        if cancelled is not self._size_cancelled or cancelled.is_set():
            return
        if path is None:
            self._measuring_sizes = False
            if self.sort_column == 1:
                self._resort_tree()
            self._start_folder_sizes()
            return

        node = self._size_nodes.pop(path)
        text = self._folder_size_text(size)
        detail = size.note or f"Size: {text}"
        if size.blocked:
            detail += f"\n{size.blocked}"
        if node is None:
            self._root_size_label.setText(f"{text} · {self._root_counts}")
            self._root_size_label.setToolTip(f"{self._root_counts}\n{detail}")
        else:
            node.setText(1, text)
            node.setToolTip(1, f"{node.toolTip(0)}\n{detail}")
            node.setData(1, self.ROLE_NUMBER, size.bytes)

    def _muted_brush(self) -> QBrush:
        return QBrush(QColor(self.app.colors["muted"]))

    def _make_folder_node(self, path: Path) -> QTreeWidgetItem:
        dirs, files, _, error = self._scan_dir(path)
        total = len(dirs) + len(files)
        size_bytes, partial = self._lookup_cached_folder_size(path)
        size = Size(size_bytes, errors=int(partial))
        counts = ["—", "—"] if error else [f"{total:,}", f"{len(dirs):,}"]
        node = QTreeWidgetItem([path.name, self._folder_size_text(size), *counts])
        node.setIcon(0, self.app.icons["folder"])
        count_details = error or f"{total:,} items · {len(dirs):,} directories"
        tooltip = f"{path.name}\n{count_details}"
        tooltip += "\nClick to preview · Double-click to open folder"
        node.setToolTip(0, tooltip)
        for column in (1, 2, 3):
            node.setTextAlignment(column, Qt.AlignmentFlag.AlignRight | Qt.AlignmentFlag.AlignVCenter)
            node.setToolTip(column, tooltip)
        node.setData(0, self.ROLE_PATH, path)
        node.setData(0, self.ROLE_IS_DIR, True)
        node.setData(0, self.ROLE_POPULATED, total == 0)
        node.setData(1, self.ROLE_NUMBER, size_bytes)
        if not error:
            node.setData(2, self.ROLE_NUMBER, total)
            node.setData(3, self.ROLE_NUMBER, len(dirs))
        if total > 0:
            placeholder = QTreeWidgetItem(["", ""])
            placeholder.setData(0, self.ROLE_PLACEHOLDER, True)
            node.addChild(placeholder)
        if size_bytes is None or partial:
            self._queue_folder_size(path, node)
        return node

    def _make_file_node(self, path: Path, size_bytes: int) -> QTreeWidgetItem:
        icon_key = "link" if path.is_symlink() else "file"
        size_str = format_size(size_bytes) if size_bytes >= 0 else ""
        tooltip = f"{path.name}\n{file_kind(path.name)}" + (f" · {size_str}" if size_str else "")
        node = QTreeWidgetItem([path.name, size_str])
        node.setIcon(0, self.app.icons[icon_key])
        node.setTextAlignment(1, Qt.AlignmentFlag.AlignRight | Qt.AlignmentFlag.AlignVCenter)
        node.setToolTip(0, tooltip)
        node.setToolTip(1, tooltip)
        node.setData(0, self.ROLE_PATH, path)
        node.setData(0, self.ROLE_IS_DIR, False)
        node.setData(0, self.ROLE_POPULATED, True)
        if size_bytes >= 0:
            node.setData(1, self.ROLE_NUMBER, size_bytes)
        return node

    def _sorted_entries(self, dirs: list[Path], files: list[tuple[Path, int]]) -> list[tuple[Path, bool, int]]:
        combined = [(path, True, self._folder_sort_bytes(path) if self.sort_column == 1 else -1)
                    for path in dirs]
        combined.extend((path, False, size) for path, size in files)
        combined.sort(key=lambda entry: natural_name(entry[0].name),
                      reverse=self.sort_column == 0 and self.sort_descending)
        if self.sort_column == 1:
            combined.sort(key=lambda entry: self._numeric_sort_key(entry[2] if entry[2] >= 0 else None))
        return combined

    def _populate_node(self, node: QTreeWidgetItem):
        if node.data(0, self.ROLE_POPULATED):
            return
        node.setData(0, self.ROLE_POPULATED, True)
        while node.childCount():
            node.removeChild(node.child(0))
        path = node.data(0, self.ROLE_PATH)
        if not isinstance(path, Path):
            return
        dirs, files, _direct_bytes, _err = self._scan_dir(path)
        ordered = self._sorted_entries(dirs, files)
        children: list[QTreeWidgetItem] = []
        shown = ordered[:self.MAX_TREE_CHILDREN]
        for child_path, is_dir, size_bytes in shown:
            if is_dir:
                children.append(self._make_folder_node(child_path))
            else:
                children.append(self._make_file_node(child_path, size_bytes))
        omitted = len(ordered) - len(shown)
        if omitted > 0:
            more = QTreeWidgetItem([f"… +{omitted:,} more", ""])
            more.setForeground(0, self._muted_brush())
            more.setFlags(Qt.ItemFlag.ItemIsEnabled)
            more.setData(0, self.ROLE_INFO, True)
            children.append(more)
        if children:
            node.addChildren(self._sorted_nodes(children))

    def _sorted_nodes(self, items: list[QTreeWidgetItem]) -> list[QTreeWidgetItem]:
        nodes, notices = [], []
        for item in items:
            (nodes if item.data(0, self.ROLE_PATH) is not None else notices).append(item)
        nodes.sort(key=lambda node: natural_name(node.text(0)),
                   reverse=self.sort_column == 0 and self.sort_descending)
        if self.sort_column != 0:
            nodes.sort(key=lambda node: self._numeric_sort_key(node.data(self.sort_column, self.ROLE_NUMBER)))
        return nodes + notices

    def _resort_children_in_place(self, parent_item: QTreeWidgetItem | None):
        if parent_item is None:
            parent_item = self.tree.invisibleRootItem()
        elif not parent_item.data(0, self.ROLE_POPULATED):
            return
        items = [parent_item.child(i) for i in range(parent_item.childCount())]
        if len(items) > 1:
            ordered = self._sorted_nodes(items)
            if ordered != items:
                parent_item.takeChildren()
                parent_item.addChildren(ordered)
        for item in items:
            if item.data(0, self.ROLE_POPULATED) and item.childCount() > 0:
                self._resort_children_in_place(item)

    def _update_headings(self):
        labels = list(self.COLUMN_LABELS)
        labels[self.sort_column] += "  ▾" if self.sort_descending else "  ▴"
        self.tree.setHeaderLabels(labels)

    def _header_clicked(self, column):
        descending = not self.sort_descending if column == self.sort_column else column != 0
        self.set_sort_column(column, descending)

    def set_sort_column(self, column, descending):
        if type(column) is not int or not 0 <= column < len(self.COLUMN_LABELS):
            return
        self.sort_column = column
        self.sort_descending = descending
        self._update_headings()
        self._resort_tree(scroll_to_current=True)

    def _resort_tree(self, scroll_to_current: bool = False):
        if self.root_path is None or self.tree.topLevelItemCount() == 0:
            return
        current = self.tree.currentItem()
        expanded = []
        pending = [self.tree.invisibleRootItem()]
        while pending:
            item = pending.pop()
            if item.isExpanded():
                expanded.append(item)
            pending.extend(item.child(i) for i in range(item.childCount()))
        scroll = self.tree.verticalScrollBar()
        position = scroll.value()
        self._suppress_selection = True
        try:
            self._resort_children_in_place(None)
            for item in expanded:
                item.setExpanded(True)
            if current is not None:
                self.tree.setCurrentItem(current)
                if scroll_to_current:
                    self.tree.scrollToItem(current)
            if not scroll_to_current:
                scroll.setValue(position)
        finally:
            self._suppress_selection = False

    def find_first_descendant_with_files(self, start_path: Path) -> Path | None:
        """Bounded BFS to find the shallowest descendant folder containing at least one non-folder file."""
        queue: list[tuple[Path, int]] = [(start_path, 0)]
        visited = 0
        while queue and visited < self.MAX_DRILL_FOLDERS:
            cur, depth = queue.pop(0)
            visited += 1
            dirs, files, _direct_bytes, err = self._scan_dir(cur)
            if err:
                continue
            if cur != start_path and files:
                return cur
            if depth < self.MAX_DRILL_DEPTH:
                ordered_dirs = sorted(dirs, key=lambda directory: natural_name(directory.name))
                for child_dir in ordered_dirs:
                    queue.append((child_dir, depth + 1))
        return None

    def _expand_to_path(self, target_path: Path, expand_target: bool = False) -> QTreeWidgetItem | None:
        if self.root_path is None:
            return None
        try:
            rel_parts = target_path.relative_to(self.root_path).parts
        except ValueError:
            return None
        if not rel_parts:
            return None

        cur_node: QTreeWidgetItem | None = None
        for idx, part in enumerate(rel_parts):
            if idx == 0:
                found = None
                for i in range(self.tree.topLevelItemCount()):
                    cand = self.tree.topLevelItem(i)
                    cand_path = cand.data(0, self.ROLE_PATH)
                    if isinstance(cand_path, Path) and cand_path.name == part:
                        found = cand
                        break
                cur_node = found
            else:
                if cur_node is None:
                    return None
                self._populate_node(cur_node)
                cur_node.setExpanded(True)
                found = None
                for i in range(cur_node.childCount()):
                    cand = cur_node.child(i)
                    cand_path = cand.data(0, self.ROLE_PATH)
                    if isinstance(cand_path, Path) and cand_path.name == part:
                        found = cand
                        break
                cur_node = found
            if cur_node is None:
                return None

        if cur_node is not None and expand_target and cur_node.data(0, self.ROLE_IS_DIR):
            self._populate_node(cur_node)
            if cur_node.childCount() > 0:
                cur_node.setExpanded(True)
        return cur_node

    def _expand_empty_tree(self):
        """Auto-expand nested folders-in-folders so the family tree is immediately visible."""
        expanded = 0
        queue: list[tuple[QTreeWidgetItem, int]] = []
        for i in range(self.tree.topLevelItemCount()):
            queue.append((self.tree.topLevelItem(i), 1))
        while queue and expanded < self.MAX_EMPTY_EXPAND_NODES:
            node, depth = queue.pop(0)
            if depth > self.MAX_EMPTY_EXPAND_DEPTH or not node.data(0, self.ROLE_IS_DIR):
                continue
            self._populate_node(node)
            if node.childCount() > 0:
                node.setExpanded(True)
                expanded += 1
                for i in range(node.childCount()):
                    child = node.child(i)
                    if child.data(0, self.ROLE_IS_DIR):
                        queue.append((child, depth + 1))

    def load_root(self, root_path: Path, root_item=None) -> Path | None:
        self.clear_tree()
        self.root_path = root_path
        self._size_cancelled = threading.Event()

        if root_item is not None and root_item.size.bytes is not None and not root_item.size.errors:
            size = root_item.size
        else:
            cached_bytes, cached_err = self._lookup_cached_folder_size(root_path)
            size = Size(cached_bytes, errors=int(cached_err))
            if cached_bytes is None and root_item is not None and root_item.size.bytes is not None:
                size = root_item.size

        dirs, files, _, error = self._scan_dir(root_path)
        self._root_counts = "— items · — dirs" if error else f"{len(dirs) + len(files):,} items · {len(dirs):,} dirs"
        self._root_size_label.setText(f"{self._folder_size_text(size)} · {self._root_counts}")
        self._root_size_label.setToolTip(error or self._root_size_label.text())

        self._suppress_selection = True
        try:
            ordered = self._sorted_entries(dirs, [])
            shown_top = [self._make_folder_node(path) for path, _, _ in ordered[:self.MAX_TREE_CHILDREN]]
            if len(ordered) > self.MAX_TREE_CHILDREN:
                more = QTreeWidgetItem([f"… +{len(ordered) - self.MAX_TREE_CHILDREN:,} more", ""])
                more.setForeground(0, self._muted_brush())
                more.setFlags(Qt.ItemFlag.ItemIsEnabled)
                more.setData(0, self.ROLE_INFO, True)
                shown_top.append(more)
            self.tree.addTopLevelItems(self._sorted_nodes(shown_top))

            target_dir = self.find_first_descendant_with_files(root_path)
            if target_dir is not None:
                target_node = self._expand_to_path(target_dir, expand_target=True)
                if target_node is not None:
                    self.tree.setCurrentItem(target_node)
                    self.tree.scrollToItem(target_node)
                return target_dir

            self._expand_empty_tree()
            return None
        finally:
            self._suppress_selection = False
            if size.bytes is None or size.errors:
                self._queue_folder_size(root_path, None)

    def select_path(self, target_path: Path) -> bool:
        node = self._expand_to_path(target_path, expand_target=False)
        if node is None:
            return False
        self.tree.setCurrentItem(node)
        self.tree.scrollToItem(node)
        return True

    def refresh_icons(self):
        brush = self._muted_brush()

        def _walk(item: QTreeWidgetItem):
            if item.data(0, self.ROLE_INFO):
                item.setForeground(0, brush)
            else:
                path = item.data(0, self.ROLE_PATH)
                is_dir = bool(item.data(0, self.ROLE_IS_DIR))
                if isinstance(path, Path):
                    if is_dir:
                        item.setIcon(0, self.app.icons["folder"])
                    else:
                        item.setIcon(0, self.app.icons["link" if path.is_symlink() else "file"])
            for i in range(item.childCount()):
                _walk(item.child(i))

        for i in range(self.tree.topLevelItemCount()):
            _walk(self.tree.topLevelItem(i))

    def _on_item_expanded(self, item: QTreeWidgetItem):
        self._populate_node(item)

    def _on_current_changed(self, current: QTreeWidgetItem | None, _previous):
        if self._suppress_selection or current is None:
            return
        if current.data(0, self.ROLE_PLACEHOLDER) or current.data(0, self.ROLE_INFO):
            return
        path = current.data(0, self.ROLE_PATH)
        if isinstance(path, Path):
            self._on_select_node(path, bool(current.data(0, self.ROLE_IS_DIR)))

    def _on_item_double_clicked(self, item: QTreeWidgetItem, _column: int):
        if item is None or item.data(0, self.ROLE_PLACEHOLDER) or item.data(0, self.ROLE_INFO):
            return
        path = item.data(0, self.ROLE_PATH)
        if not isinstance(path, Path):
            return
        if item.data(0, self.ROLE_IS_DIR):
            self._on_open_folder(path)
        else:
            self._on_open_folder(path.parent)

    def _on_context_menu(self, pos):
        item = self.tree.itemAt(pos)
        if item is None:
            if self.root_path is None or not self.root_path.is_dir():
                return
            menu = QMenu(self)
            menu.addAction(
                "New Folder…",
                lambda: self.app.create_new_folder(self.root_path, dialog_parent=self, on_done=lambda _p: self._on_refresh()),
            )
            menu.exec(self.tree.viewport().mapToGlobal(pos))
            return
        if item.data(0, self.ROLE_PLACEHOLDER) or item.data(0, self.ROLE_INFO):
            return
        path = item.data(0, self.ROLE_PATH)
        if not isinstance(path, Path):
            return
        is_dir = bool(item.data(0, self.ROLE_IS_DIR))
        menu = QMenu(self)
        if is_dir:
            act_open = menu.addAction("Open Folder")
            act_open.triggered.connect(lambda: self._on_open_folder(path))
        else:
            act_open = menu.addAction("Open")
            act_open.triggered.connect(lambda: _platform_open_path(path))
            self.app.add_extract_archive_action(menu, path, on_done=self._on_refresh)
            if not path.suffix and not path.is_symlink() and path.is_file():
                text_action = menu.addAction("Preview as Text")
                text_action.triggered.connect(lambda: self._preview_item_as(item, path, "text"))
                binary_action = menu.addAction("Preview as Binary")
                binary_action.triggered.connect(lambda: self._preview_item_as(item, path, "binary"))
        act_reveal = menu.addAction("Reveal in Finder")
        act_reveal.triggered.connect(lambda: self.app.reveal_paths(path))
        if is_dir:
            act_term = menu.addAction("Open in Terminal")
            act_term.triggered.connect(lambda: self.app.open_in_terminal(path))
        menu.addSeparator()
        new_folder_parent = path if is_dir else path.parent
        menu.addAction(
            "New Folder…",
            lambda target=new_folder_parent: self.app.create_new_folder(target, dialog_parent=self, on_done=lambda _p: self._on_refresh()),
        )
        menu.addAction(
            "Rename…",
            lambda target=path: self.app.rename_path(target, dialog_parent=self, on_done=lambda _p: self._on_refresh()),
        )
        menu.addSeparator()
        act_trash = menu.addAction("Move to Trash")
        act_trash.triggered.connect(lambda: self._trash_path(path))
        menu.exec(self.tree.viewport().mapToGlobal(pos))

    def _preview_item_as(self, item: QTreeWidgetItem, path: Path, mode: str):
        self._suppress_selection = True
        try:
            self.tree.setCurrentItem(item)
        finally:
            self._suppress_selection = False
        self._on_select_node(path, False, preview_mode=mode)

    def _trash_path(self, path: Path):
        trashed, _failed = self.app.trash_paths([path], confirm=True)
        if trashed:
            self._on_refresh()


def _is_preview_folder(path: Path) -> bool:
    return path.suffix.lower() not in QUICK_LOOK_DOCUMENT_PACKAGES and path.is_dir()


class _QuickLookPreview(QWidget):
    """Host a live AppKit Quick Look view in the Qt preview stack."""

    def __init__(self, parent: QWidget):
        super().__init__(parent)
        self.setAttribute(Qt.WidgetAttribute.WA_DontCreateNativeAncestors, True)
        self._preview_class = None
        self._preview = None

    def show_item(self, path: Path, *, autoplay: bool = False) -> bool:
        if sys.platform != "darwin":
            return False
        self.clear_item()
        try:
            import objc
            from AppKit import NSViewHeightSizable, NSViewWidthSizable
            from Foundation import NSURL

            if self._preview_class is None:
                objc.loadBundle(
                    "QuickLookUI", {},
                    bundle_path="/System/Library/Frameworks/QuickLookUI.framework",
                    scan_classes=False,
                )
                self._preview_class = objc.lookUpClass("QLPreviewView")

            host = objc.objc_object(c_void_p=int(self.winId()))
            preview = self._preview_class.alloc().initWithFrame_(host.bounds())
            if preview is None:
                return False
            self._preview = preview
            preview.setShouldCloseWithWindow_(False)
            preview.setAutostarts_(autoplay)
            preview.setAutoresizingMask_(NSViewWidthSizable | NSViewHeightSizable)
            host.addSubview_(preview)
            preview.setPreviewItem_(NSURL.fileURLWithPath_(str(path)))
            return True
        except Exception:
            self.clear_item()
            return False

    def clear_item(self) -> None:
        preview, self._preview = self._preview, None
        if preview is not None:
            try:
                preview.close()
            finally:
                preview.removeFromSuperview()


class PreviewPanel(QFrame):
    """Unified inline right-side Preview Sidebar that tracks selection immediately on Up/Down."""

    PAGE_EMPTY = 0
    PAGE_IMAGE = 1
    PAGE_TEXT = 2
    PAGE_PDF = 3
    PAGE_MEDIA = 4
    PAGE_3D = 5
    PAGE_FOLDER = 6
    PAGE_GRID = 7
    PAGE_ARCHIVE = 8
    PAGE_BROWSER = 9
    PAGE_LINK = 10
    PAGE_LOADING = 11
    PAGE_CODE = 12

    def __init__(self, parent, app):
        super().__init__(parent)
        self.setObjectName("PreviewPanel")
        self.setMinimumWidth(200)
        self.app = app
        self._responsive_buttons = []
        self._segment_buttons = []
        self._bar_controllers = []

        self.current_path: Path | None = None
        self.current_item = None
        self._active_path: Path | None = None
        self.in_pip: bool = False
        self._pip_window = None
        self._preview_media_unloaded = False
        self._header_drag_start: QPoint | None = None
        self._header_tear_off = None
        self._active_preview_mode = "auto"
        self._workspace_preview = {}
        self._pending_media_restore = None
        self._hierarchy_splitter_state = None
        self._link_info: dict | None = None
        self._splitter_sized = False
        self._multi_paths = None
        self._grid_entries: list[tuple[Path, object]] = []
        self._entry_stat_cache: dict[Path, tuple[bool, int]] = {}
        self._preview_back_stack: list[dict] = []
        self._preview_forward_stack: list[dict] = []
        self._restoring_nav = False
        self._hierarchy_state: tuple[Path, bool] | None = None
        self._expanded_from_grid = False
        self.grid_sort_mode = "type"
        self.markdown_mode = "preview"
        self.html_mode = "web"
        self.code_beautify = False
        self.code_wrap = False
        self.code_font_size = 12
        self._text_source: tuple[Path, str | None] | None = None
        self._html_preview_path: Path | None = None
        self.html_preview_widget: LocalHtmlPreviewWidget | None = None
        self._exr_preview = _EXRPreview(self)
        self._archive_process = None
        self._archive_loading_thumbnails = False
        self._archive_thumbnail_indices = ()
        self._archive_stamp = None
        self._archive_member = None
        self._archive_pdf_buffer = None
        self._archive_timeout = QTimer(self)
        self._archive_timeout.setSingleShot(True)
        self._archive_timeout.timeout.connect(self._archive_request_timed_out)
        self.generation = 0
        self._3d_host = _Embedded3DHost()
        self._3d_loaded_url: str | None = None
        self._3d_page_ready = False
        self._3d_pending_reload = False

        mem_limit_mb = max(64, int(getattr(app, "preview_memory_limit_mb", 256) or 256))
        self._offload = _PreviewOffloadEngine(memory_limit_mb=mem_limit_mb, parent=self)
        self._offload.singleReady.connect(self._on_single_worker_result)

        # Delayed skeleton timer: only shows a loading skeleton if an async load exceeds 90 ms.
        self._pending_skeleton: tuple[int, str, str] | None = None
        self._skeleton_delay_timer = QTimer(self)
        self._skeleton_delay_timer.setSingleShot(True)
        self._skeleton_delay_timer.timeout.connect(self._fire_delayed_skeleton)

        self._heavy_timer = QTimer(self)
        self._heavy_timer.setSingleShot(True)
        self._heavy_timer.timeout.connect(self._run_pending_heavy_load)
        self._pending_heavy = None
        self._pending_media_tracks = None
        self._footer_visible = True

        self.setFocusPolicy(Qt.FocusPolicy.ClickFocus)
        self._build_ui()
        self._toggle_footer_shortcut = QShortcut(QKeySequence(Qt.Key.Key_I), self)
        self._toggle_footer_shortcut.setContext(Qt.ShortcutContext.WidgetWithChildrenShortcut)
        self._toggle_footer_shortcut.activated.connect(self._on_toggle_footer_shortcut)
        self.stack.currentChanged.connect(self._schedule_workspace_view_restore)
        self.apply_theme()

    def set_footer_visible(self, visible: bool):
        self._footer_visible = bool(visible)
        if hasattr(self, "meta_frame"):
            self.meta_frame.setVisible(self._footer_visible)

    def toggle_footer(self):
        self.set_footer_visible(not self._footer_visible)

    def _on_toggle_footer_shortcut(self):
        fw = QApplication.focusWidget()
        if fw is not None and hasattr(fw, "isReadOnly") and not fw.isReadOnly():
            return
        self.toggle_footer()

    def _make_btn(self, text, slot, fixed_width=None, icon_name=None, tooltip=None):
        btn = ResponsiveButton(text, icon_name=icon_name, parent=self)
        btn.setProperty("role", "tool")
        if tooltip:
            btn.setToolTip(tooltip)
        if fixed_width is not None:
            btn.setFixedWidth(fixed_width)
        if icon_name:
            self._responsive_buttons.append(btn)
        btn.clicked.connect(slot)
        return btn

    def _make_segment_btn(self, text, icon_name, parent, active=False, tooltip=None):
        btn = ResponsiveButton(
            text,
            icon_name=icon_name,
            parent=parent,
            icon_size=12,
            compact_width=26,
            text_padding=18,
        )
        btn.setProperty("role", "segment")
        btn.setProperty("active", active)
        if tooltip:
            btn.setToolTip(tooltip)
        self._segment_buttons.append(btn)
        return btn

    def _refresh_segment_icons(self):
        c = self.app.colors
        for btn in self._segment_buttons:
            try:
                is_active = bool(btn.property("active"))
                btn.refresh_icon(c["selected_text"] if is_active else c["muted"])
            except RuntimeError:
                pass

    def _build_ui(self):
        root = QVBoxLayout(self)
        root.setContentsMargins(0, 0, 0, 0)
        root.setSpacing(0)

        # Top header (container-responsive)
        header = QFrame(self)
        header.setObjectName("PreviewHeader")
        header.setCursor(Qt.CursorShape.OpenHandCursor)
        header.setToolTip("Drag header out to pop Preview into Picture in Picture")
        self.header = header
        h_layout = QHBoxLayout(header)
        h_layout.setContentsMargins(12, 8, 10, 8)
        h_layout.setSpacing(6)

        self.nav_back_btn = self._make_btn("", self.go_back, fixed_width=28, icon_name="back", tooltip="Back to folder / grid (Mouse Back or ⌘[)")
        self.nav_back_btn.hide()
        h_layout.addWidget(self.nav_back_btn)

        self.nav_forward_btn = self._make_btn("", self.go_forward, fixed_width=28, icon_name="forward", tooltip="Forward (Mouse Forward or ⌘])")
        self.nav_forward_btn.hide()
        h_layout.addWidget(self.nav_forward_btn)

        self.header_title = QLabel("Preview", header)
        self.header_title.setObjectName("PreviewHeaderTitle")
        self.header_title.setMinimumWidth(46)
        self.header_title.setAttribute(Qt.WidgetAttribute.WA_TransparentForMouseEvents, True)
        h_layout.addWidget(self.header_title, 1)

        header_responsive = []

        # Sleek macOS-style segmented sort control (Type | Size | A–Z)
        self.sort_bar = QFrame(header)
        self.sort_bar.setObjectName("PreviewSortSegmented")
        sb_layout = QHBoxLayout(self.sort_bar)
        sb_layout.setContentsMargins(2, 2, 2, 2)
        sb_layout.setSpacing(2)
        self._sort_buttons = {}
        for mode_key, label, icon_name in (("type", "Type", "sort_type"), ("size", "Size", "sort_size"), ("name", "A–Z", "sort_name")):
            btn = self._make_segment_btn(label, icon_name, self.sort_bar, active=(mode_key == self.grid_sort_mode), tooltip=f"Sort by {label}")
            btn.clicked.connect(lambda _checked=False, m=mode_key: self._set_grid_sort(m))
            sb_layout.addWidget(btn)
            self._sort_buttons[mode_key] = btn
            header_responsive.append(btn)
        self.sort_bar.hide()
        h_layout.addWidget(self.sort_bar)

        # Sleek segmented toggle for Markdown files (Preview | Code)
        self.md_bar = QFrame(header)
        self.md_bar.setObjectName("PreviewSortSegmented")
        md_layout = QHBoxLayout(self.md_bar)
        md_layout.setContentsMargins(2, 2, 2, 2)
        md_layout.setSpacing(2)
        self._md_buttons = {}
        for mode_key, label, icon_name in (("preview", "Preview", "preview"), ("code", "Code", "code")):
            btn = self._make_segment_btn(label, icon_name, self.md_bar, active=(mode_key == self.markdown_mode), tooltip=f"Markdown {label}")
            btn.clicked.connect(lambda _checked=False, m=mode_key: self._set_markdown_mode(m))
            md_layout.addWidget(btn)
            self._md_buttons[mode_key] = btn
            header_responsive.append(btn)
        self.md_bar.hide()
        h_layout.addWidget(self.md_bar)

        # Sleek segmented toggle for HTML files (Web | Code)
        self.html_bar = QFrame(header)
        self.html_bar.setObjectName("PreviewSortSegmented")
        html_layout = QHBoxLayout(self.html_bar)
        html_layout.setContentsMargins(2, 2, 2, 2)
        html_layout.setSpacing(2)
        self._html_buttons = {}
        for mode_key, label, icon_name in (("web", "Web", "web"), ("code", "Code", "code")):
            btn = self._make_segment_btn(label, icon_name, self.html_bar, active=(mode_key == self.html_mode), tooltip=f"HTML {label}")
            btn.clicked.connect(lambda _checked=False, m=mode_key: self._set_html_mode(m))
            html_layout.addWidget(btn)
            self._html_buttons[mode_key] = btn
            header_responsive.append(btn)
        self.html_open_browser_btn = self._make_segment_btn(
            "In Browser",
            "web",
            self.html_bar,
            active=False,
            tooltip="Open this HTML file in the standalone Web Browser panel",
        )
        self.html_open_browser_btn.clicked.connect(self._open_html_in_standalone_browser)
        html_layout.addWidget(self.html_open_browser_btn)
        header_responsive.append(self.html_open_browser_btn)
        self.html_bar.hide()
        h_layout.addWidget(self.html_bar)

        # Sleek segmented toggles for Code / Text files (Beautify | Wrap)
        self.code_bar = QFrame(header)
        self.code_bar.setObjectName("PreviewSortSegmented")
        code_layout = QHBoxLayout(self.code_bar)
        code_layout.setContentsMargins(2, 2, 2, 2)
        code_layout.setSpacing(2)
        self.beautify_btn = self._make_segment_btn(
            "Beautify",
            "beautify",
            self.code_bar,
            active=self.code_beautify,
            tooltip="Format minified / one-liner code with indentation & line breaks",
        )
        self.beautify_btn.clicked.connect(self._toggle_code_beautify)
        code_layout.addWidget(self.beautify_btn)
        header_responsive.append(self.beautify_btn)

        self.wrap_btn = self._make_segment_btn(
            "Wrap",
            "wrap",
            self.code_bar,
            active=self.code_wrap,
            tooltip="Wrap long lines to fit the preview width",
        )
        self.wrap_btn.clicked.connect(self._toggle_code_wrap)
        code_layout.addWidget(self.wrap_btn)
        header_responsive.append(self.wrap_btn)

        self.code_bar.hide()
        h_layout.addWidget(self.code_bar)

        self.archive_back_btn = self._make_btn("Contents", self._show_archive_contents, icon_name="contents", tooltip="Show archive contents")
        self.archive_back_btn.hide()
        h_layout.addWidget(self.archive_back_btn)
        header_responsive.append(self.archive_back_btn)

        self.edit_in_ide_btn = self._make_btn(
            "Edit", self._edit_active_file, icon_name="code", tooltip="Edit this file in the project IDE"
        )
        self.edit_in_ide_btn.hide()
        h_layout.addWidget(self.edit_in_ide_btn)
        header_responsive.append(self.edit_in_ide_btn)

        self.open_external_btn = self._make_btn("Open", self.open_externally, icon_name="open_ext", tooltip="Open with default macOS app")
        self.open_external_btn.setEnabled(False)
        h_layout.addWidget(self.open_external_btn)
        header_responsive.append(self.open_external_btn)

        self.pip_btn = self._make_btn(
            "",
            self._toggle_pip_clicked,
            fixed_width=28,
            icon_name="pip",
            tooltip="Pop out Preview into Picture in Picture",
        )
        h_layout.addWidget(self.pip_btn)
        self.max_btn = self._make_btn(
            "",
            self._maximize_preview_clicked,
            fixed_width=28,
            icon_name="expand",
            tooltip="Fill the screen",
        )
        h_layout.addWidget(self.max_btn)
        root.addWidget(header)

        header.installEventFilter(self)

        self._bar_controllers.append(
            ResponsiveBarController(
                header,
                header_responsive,
                static_widgets=[self.nav_back_btn, self.nav_forward_btn, self.pip_btn, self.max_btn],
                reserve_width=113,
                spacing=6,
                margins=24,
                mode="progressive",
            )
        )

        # Main preview area: optional left Folder Hierarchy Tree + right Preview Stack
        self.content_splitter = SplitResizeSplitter(
            Qt.Orientation.Horizontal,
            self,
            color_provider=lambda: self.app.colors,
            handle_width=6,
            pill_thickness=3,
        )
        self.content_splitter.setObjectName("PreviewContentSplitter")

        self.folder_tree_panel = _FolderHierarchyPanel(
            self.app,
            on_select_node=self._on_hierarchy_select,
            on_open_folder=self._on_hierarchy_open_folder,
            on_refresh=self._refresh_current_preview,
            parent=self.content_splitter,
        )
        self.folder_tree_panel.hide()
        self.content_splitter.addWidget(self.folder_tree_panel)

        self.stack = QStackedWidget(self.content_splitter)
        self.stack.setObjectName("PreviewStack")
        self.stack.setMinimumWidth(140)
        self.content_splitter.addWidget(self.stack)
        self.content_splitter.setStretchFactor(0, 0)
        self.content_splitter.setStretchFactor(1, 1)
        root.addWidget(self.content_splitter, 1)

        # Page 0: Empty / placeholder
        empty_page = QWidget(self)
        empty_layout = QVBoxLayout(empty_page)
        empty_layout.setAlignment(Qt.AlignmentFlag.AlignCenter)
        empty_layout.setContentsMargins(20, 20, 20, 20)
        self.empty_icon = QLabel("", empty_page)
        self.empty_icon.setAlignment(Qt.AlignmentFlag.AlignCenter)
        self.empty_label = QLabel("Select a file or folder\nto preview it here.", empty_page)
        self.empty_label.setObjectName("PreviewMuted")
        self.empty_label.setAlignment(Qt.AlignmentFlag.AlignCenter)
        self.empty_label.setWordWrap(True)
        empty_layout.addWidget(self.empty_icon)
        empty_layout.addWidget(self.empty_label)
        self.stack.addWidget(empty_page)

        # Page 1: Zoomable Image / GIF / QuickLook thumbnail
        self.image_view = _ZoomableImageWidget(self, drag_path_fn=lambda: self.current_path)
        self.stack.addWidget(self.image_view)

        # Page 2: Text / Code / Markdown / JSON (Pygments IDE-styled HTML + Ctrl/Cmd+Scroll font scaling)
        self.text_view = _ZoomableTextView(self._step_code_font_size, self)
        self.text_view.setObjectName("PreviewText")
        self.text_view.setReadOnly(True)
        self.text_view.setLineWrapMode(QTextEdit.LineWrapMode.NoWrap)
        self.stack.addWidget(self.text_view)

        # Page 3: PDF
        pdf_page = QWidget(self)
        pdf_layout = QVBoxLayout(pdf_page)
        pdf_layout.setContentsMargins(0, 0, 0, 0)
        if QPdfDocument is not None and QPdfView is not None:
            self.pdf_doc = QPdfDocument(self)
            self.pdf_view = QPdfView(pdf_page)
            self.pdf_view.setDocument(self.pdf_doc)
            self.pdf_view.setPageMode(QPdfView.PageMode.MultiPage)
            self.pdf_view.setZoomMode(QPdfView.ZoomMode.FitToWidth)
            self.pdf_view.setFocusPolicy(Qt.FocusPolicy.ClickFocus)
            pdf_layout.addWidget(self.pdf_view)
        else:
            self.pdf_doc = None
            self.pdf_view = None
            pdf_layout.addWidget(QLabel("PDF preview unavailable", pdf_page))
        self.stack.addWidget(pdf_page)

        # Page 4: Audio / Video player
        media_page = QWidget(self)
        media_layout = QVBoxLayout(media_page)
        media_layout.setContentsMargins(8, 8, 8, 8)
        media_layout.setSpacing(8)
        if QMediaPlayer is not None and QAudioOutput is not None and QVideoWidget is not None:
            self.media_player = QMediaPlayer(self)
            self.audio_output = QAudioOutput(self)
            self.media_player.setAudioOutput(self.audio_output)
            self.video_widget = QVideoWidget(media_page)
            self.media_player.setVideoOutput(self.video_widget)
            media_layout.addWidget(self.video_widget, 1)

            self.audio_banner = QLabel("", media_page)
            self.audio_banner.setObjectName("PreviewAudioBanner")
            self.audio_banner.setAlignment(Qt.AlignmentFlag.AlignCenter)
            self.audio_banner.setWordWrap(True)
            self.audio_banner.hide()
            media_layout.addWidget(self.audio_banner, 1)

            controls = QHBoxLayout()
            controls.setContentsMargins(0, 0, 0, 0)
            controls.setSpacing(6)
            self.play_btn = self._make_btn("Play", self._toggle_media_playback, fixed_width=58)
            self.mute_btn = self._make_btn("🔊", self._toggle_media_mute, fixed_width=34)
            self.media_slider = QSlider(Qt.Orientation.Horizontal, media_page)
            self.media_slider.setRange(0, 0)
            self.media_slider.sliderMoved.connect(self.media_player.setPosition)
            self.media_time = QLabel("0:00", media_page)
            self.media_time.setObjectName("PreviewMuted")
            controls.addWidget(self.play_btn)
            controls.addWidget(self.mute_btn)
            controls.addWidget(self.media_slider, 1)
            controls.addWidget(self.media_time)
            media_layout.addLayout(controls)

            self.media_tracks_bar = QWidget(media_page)
            tracks_layout = QHBoxLayout(self.media_tracks_bar)
            tracks_layout.setContentsMargins(0, 0, 0, 0)
            tracks_layout.setSpacing(6)

            self.video_track_btn = QPushButton("Video", self.media_tracks_bar)
            self.video_track_btn.setProperty("role", "tool")
            self.video_track_btn.setCursor(Qt.CursorShape.PointingHandCursor)
            self.video_track_btn.setFixedHeight(24)
            self.video_track_btn.clicked.connect(lambda: self._open_media_track_menu("video"))
            self.video_track_btn.hide()

            self.audio_track_btn = QPushButton("Audio", self.media_tracks_bar)
            self.audio_track_btn.setProperty("role", "tool")
            self.audio_track_btn.setCursor(Qt.CursorShape.PointingHandCursor)
            self.audio_track_btn.setFixedHeight(24)
            self.audio_track_btn.clicked.connect(lambda: self._open_media_track_menu("audio"))
            self.audio_track_btn.hide()

            self.subtitle_track_btn = QPushButton("Subtitles", self.media_tracks_bar)
            self.subtitle_track_btn.setProperty("role", "tool")
            self.subtitle_track_btn.setCursor(Qt.CursorShape.PointingHandCursor)
            self.subtitle_track_btn.setFixedHeight(24)
            self.subtitle_track_btn.clicked.connect(lambda: self._open_media_track_menu("subtitle"))
            self.subtitle_track_btn.hide()

            tracks_layout.addWidget(self.video_track_btn)
            tracks_layout.addWidget(self.audio_track_btn)
            tracks_layout.addWidget(self.subtitle_track_btn)
            tracks_layout.addStretch(1)
            self.media_tracks_bar.hide()
            media_layout.addWidget(self.media_tracks_bar)

            self.media_player.durationChanged.connect(self._on_media_duration)
            self.media_player.positionChanged.connect(self._on_media_position)
            self.media_player.playbackStateChanged.connect(self._on_media_state)
            self.media_player.tracksChanged.connect(self._sync_media_tracks)
            self.media_player.activeTracksChanged.connect(self._sync_media_tracks)
            self.media_player.mediaStatusChanged.connect(self._on_media_status_changed)
        else:
            self.media_player = None
            self.audio_output = None
            self.media_tracks_bar = None
            self.video_track_btn = None
            self.audio_track_btn = None
            self.subtitle_track_btn = None
            media_layout.addWidget(QLabel("Media preview unavailable", media_page))
        self.stack.addWidget(media_page)

        # Page 5: Embedded Imaginy 3D WebView iframe
        web_page = QWidget(self)
        web_layout = QVBoxLayout(web_page)
        web_layout.setContentsMargins(0, 0, 0, 0)
        if QWebEngineView is not None:
            self.web_view = QWebEngineView(web_page)
            _configure_web_view(self.web_view)
            self.web_view.loadFinished.connect(self._on_3d_load_finished)
            web_layout.addWidget(self.web_view)
        else:
            self.web_view = None
            web_layout.addWidget(QLabel("3D WebView unavailable", web_page))
        self.stack.addWidget(web_page)

        # Page 6: Folder summary
        folder_page = QWidget(self)
        folder_layout = QVBoxLayout(folder_page)
        folder_layout.setContentsMargins(16, 18, 16, 12)
        folder_layout.setSpacing(8)
        self.folder_icon = QLabel("", folder_page)
        self.folder_icon.setAlignment(Qt.AlignmentFlag.AlignCenter)
        self.folder_summary = QLabel("", folder_page)
        self.folder_summary.setObjectName("PreviewFolderSummary")
        self.folder_summary.setAlignment(Qt.AlignmentFlag.AlignCenter)
        self.folder_summary.setWordWrap(True)
        self.folder_contents = QPlainTextEdit(folder_page)
        self.folder_contents.setObjectName("PreviewFolderList")
        self.folder_contents.setReadOnly(True)
        folder_layout.addWidget(self.folder_icon)
        folder_layout.addWidget(self.folder_summary)
        folder_layout.addWidget(self.folder_contents, 1)
        self.stack.addWidget(folder_page)

        # Page 7: Proportional interactive multi-item grid
        self.grid_view = _MultiPreviewGrid(
            self.app, self._3d_host, self._focus_single_from_grid, self, offload_engine=self._offload
        )
        self.stack.addWidget(self.grid_view)

        archive_page = QWidget(self)
        archive_layout = QVBoxLayout(archive_page)
        archive_layout.setContentsMargins(10, 10, 10, 10)
        self.archive_status = QLabel(archive_page)
        self.archive_status.setTextFormat(Qt.TextFormat.PlainText)
        self.archive_status.setObjectName("PreviewMuted")
        self.archive_status.setWordWrap(True)
        self.archive_grid = QListWidget(archive_page)
        self.archive_grid.setObjectName("PreviewArchiveGrid")
        self.archive_grid.setViewMode(QListView.ViewMode.IconMode)
        self.archive_grid.setMovement(QListView.Movement.Static)
        self.archive_grid.setResizeMode(QListView.ResizeMode.Adjust)
        self.archive_grid.setWordWrap(True)
        self.archive_grid.setIconSize(QSize(92, 72))
        self.archive_grid.setGridSize(QSize(104, 108))
        self.archive_grid.itemActivated.connect(
            lambda tile: self._preview_archive_entry(tile.data(Qt.ItemDataRole.UserRole))
        )
        self.archive_entries = QTreeWidget(archive_page)
        self.archive_entries.setObjectName("PreviewArchiveList")
        self.archive_entries.setHeaderLabels(["Path in archive", "Size"])
        self.archive_entries.setRootIsDecorated(False)
        self.archive_entries.setUniformRowHeights(True)
        self.archive_entries.header().setStretchLastSection(False)
        self.archive_entries.header().setSectionResizeMode(0, QHeaderView.ResizeMode.Stretch)
        self.archive_entries.header().setSectionResizeMode(1, QHeaderView.ResizeMode.ResizeToContents)
        self.archive_entries.itemActivated.connect(
            lambda row, _column: self._preview_archive_entry(row.data(0, Qt.ItemDataRole.UserRole))
        )
        self.archive_entries.hide()
        self.archive_view_btn = self._make_btn("List View", self._toggle_archive_view)
        self.archive_view_btn.hide()
        self.archive_3d_btn = self._make_btn("Preview 3D Scene", self._preview_archive_3d)
        self.archive_3d_btn.hide()
        archive_layout.addWidget(self.archive_status)
        archive_layout.addWidget(self.archive_grid, 1)
        archive_layout.addWidget(self.archive_entries, 1)
        archive_actions = QHBoxLayout()
        archive_actions.addWidget(self.archive_view_btn)
        archive_actions.addWidget(self.archive_3d_btn)
        archive_actions.addStretch(1)
        archive_layout.addLayout(archive_actions)
        self.stack.addWidget(archive_page)

        # Page 9: Embedded Chromium Web Browser (lazy-instantiated on first use)
        self.browser_page = QWidget(self)
        self.browser_layout = QVBoxLayout(self.browser_page)
        self.browser_layout.setContentsMargins(0, 0, 0, 0)
        self.browser_layout.setSpacing(0)
        self.stack.addWidget(self.browser_page)

        # Page 10: Security-focused Link / Symlink / Alias / Shortcut Inspector
        link_page = QWidget(self)
        link_layout = QVBoxLayout(link_page)
        link_layout.setContentsMargins(0, 0, 0, 0)
        link_layout.setSpacing(0)

        self.link_action_bar = QFrame(link_page)
        self.link_action_bar.setObjectName("PreviewLinkBar")
        la_layout = QHBoxLayout(self.link_action_bar)
        la_layout.setContentsMargins(10, 7, 10, 7)
        la_layout.setSpacing(6)

        self.link_folder_btn = self._make_btn("Show Containing Folder", self._goto_link_target_folder)
        self.link_folder_btn.setToolTip("Go to the folder containing the link target in File Cleaner")
        self.link_open_dir_btn = self._make_btn("Open Target Folder", self._open_link_target_dir)
        self.link_open_dir_btn.setToolTip("Open the target folder directly in File Cleaner")
        self.link_preview_btn = self._make_btn("Preview Target", self._preview_link_target)
        self.link_preview_btn.setToolTip("Inspect the target contents safely inline")
        self.link_finder_btn = self._make_btn("Finder", self._reveal_link_target_finder)
        self.link_finder_btn.setToolTip("Reveal target in macOS Finder")
        self.link_copy_btn = self._make_btn("Copy Route", self._copy_link_route)
        self.link_copy_btn.setToolTip("Copy resolved destination path or URL")

        la_layout.addWidget(self.link_folder_btn)
        la_layout.addWidget(self.link_open_dir_btn)
        la_layout.addWidget(self.link_preview_btn)
        la_layout.addWidget(self.link_finder_btn)
        la_layout.addWidget(self.link_copy_btn)
        la_layout.addStretch(1)
        link_layout.addWidget(self.link_action_bar)

        self.link_view = QTextBrowser(link_page)
        self.link_view.setObjectName("PreviewLinkView")
        self.link_view.setReadOnly(True)
        self.link_view.setOpenExternalLinks(False)
        self.link_view.setOpenLinks(False)
        self.link_view.anchorClicked.connect(self._on_link_anchor_clicked)
        link_layout.addWidget(self.link_view, 1)
        self.stack.addWidget(link_page)

        # Page 11: Non-blocking animated skeleton loading placeholder
        loading_page = QWidget(self)
        loading_layout = QVBoxLayout(loading_page)
        loading_layout.setContentsMargins(14, 14, 14, 14)
        loading_layout.setSpacing(8)
        self._loading_skeleton = SkeletonTile(variant="generic", app=self.app, animated=True, parent=loading_page)
        loading_layout.addWidget(self._loading_skeleton, 1)
        self._loading_label = QLabel("Loading preview…", loading_page)
        self._loading_label.setObjectName("PreviewMuted")
        self._loading_label.setAlignment(Qt.AlignmentFlag.AlignCenter)
        loading_layout.addWidget(self._loading_label, 0)
        self.stack.addWidget(loading_page)

        # Page 12: Instant chunk-streaming Code & Plain Text viewer (QPlainTextEdit + native gutter)
        self.code_view = _StreamingCodeView(self.app, self._step_code_font_size, self)
        self.stack.addWidget(self.code_view)

        self.quick_look_view = _QuickLookPreview(self.stack)
        self.stack.addWidget(self.quick_look_view)

        # Compact Metadata Footer
        self.meta_frame = QFrame(self)
        meta = self.meta_frame
        meta.setObjectName("PreviewMeta")
        meta_layout = QHBoxLayout(meta)
        meta_layout.setContentsMargins(12, 10, 12, 10)
        meta_layout.setSpacing(12)
        file_details = QVBoxLayout()
        file_details.setSpacing(6)
        meta_layout.addLayout(file_details, 1)

        self.name_label = QLabel("—", meta)
        self.name_label.setObjectName("PreviewItemName")
        self.name_label.setTextFormat(Qt.TextFormat.PlainText)
        self.name_label.setWordWrap(True)
        file_details.addWidget(self.name_label)

        grid = QGridLayout()
        grid.setContentsMargins(0, 0, 0, 0)
        grid.setHorizontalSpacing(10)
        grid.setVerticalSpacing(3)
        self.meta_fields = {}
        for row_idx, field in enumerate(("Kind", "Size", "Last opened", "Modified", "Created")):
            k_lbl = QLabel(field, meta)
            k_lbl.setObjectName("PreviewMetaKey")
            v_lbl = QLabel("—", meta)
            v_lbl.setObjectName("PreviewMetaVal")
            v_lbl.setWordWrap(True)
            grid.addWidget(k_lbl, row_idx, 0, Qt.AlignmentFlag.AlignTop)
            grid.addWidget(v_lbl, row_idx, 1, Qt.AlignmentFlag.AlignTop)
            self.meta_fields[field] = v_lbl
        grid.setColumnStretch(1, 1)
        file_details.addLayout(grid)
        file_details.addStretch()
        self.exif_details = QPlainTextEdit(meta)
        self.exif_details.setObjectName("PreviewExif")
        self.exif_details.setReadOnly(True)
        self.exif_details.setFixedHeight(130)
        self.exif_details.hide()
        meta_layout.addWidget(self.exif_details, 1, Qt.AlignmentFlag.AlignTop)
        root.addWidget(meta)

    def apply_theme(self):
        c = self.app.colors
        self.setStyleSheet(f"""
            #PreviewPanel {{
                background: {c["surface"]};
                border: 1px solid {c["line"]};
                border-radius: 10px;
            }}
            #PreviewPanel[pip="true"] {{
                border: none;
                border-radius: 0px;
            }}
            #PreviewHeader {{
                background: {c["heading"]};
                border-bottom: 1px solid {c["line"]};
                border-top-left-radius: 9px;
                border-top-right-radius: 9px;
            }}
            #PreviewPanel[pip="true"] #PreviewHeader {{
                border-top-left-radius: 0px;
                border-top-right-radius: 0px;
            }}
            #PreviewHeaderTitle {{
                color: {c["text"]};
                font-size: 13px;
                font-weight: 700;
                background: transparent;
            }}
            #PreviewSortSegmented {{
                background: {c["window"]};
                border: 1px solid {c["line"]};
                border-radius: 7px;
            }}
            QPushButton[role="segment"] {{
                background: transparent;
                color: {c["muted"]};
                border: none;
                border-radius: 5px;
                padding: 3px 8px;
                font-size: 11px;
                font-weight: 600;
            }}
            QPushButton[role="segment"][iconOnly="true"] {{
                padding: 3px 5px;
            }}
            QPushButton[role="segment"]:hover {{
                color: {c["text"]};
                background: {c["button_hover"]};
            }}
            QPushButton[role="segment"][active="true"] {{
                background: {c["accent"]};
                color: {c["selected_text"]};
            }}
            #PreviewStack {{
                background: {c["window"]};
            }}
            #PreviewContentSplitter::handle {{
                background: {c["line"]};
            }}
            #PreviewFolderTreePanel {{
                background: {c["surface"]};
                border: none;
            }}
            #PreviewTreeMeta {{
                color: {c["muted"]};
                background: {c["surface"]};
                border-top: 1px solid {c["line"]};
                padding: 4px 8px;
                font-size: 11px;
            }}
            #PreviewImageCanvas {{
                background: {c["window"]};
            }}
            #PreviewText {{
                background: {c["window"]};
                color: {c["text"]};
                border: none;
                padding: 8px;
                font-family: Menlo, Monaco, monospace;
                font-size: 11px;
            }}
            #PreviewLinkBar {{
                background: {c["surface"]};
                border-bottom: 1px solid {c["line"]};
            }}
            #PreviewLinkView {{
                background: {c["window"]};
                color: {c["text"]};
                border: none;
            }}
            #PreviewFolderList, #PreviewArchiveList, #PreviewArchiveGrid {{
                background: {c["surface"]};
                color: {c["text"]};
                border: 1px solid {c["line"]};
                border-radius: 8px;
                padding: 6px;
                font-size: 11px;
            }}
            #PreviewFolderSummary {{
                color: {c["muted"]};
                font-size: 12px;
                background: transparent;
            }}
            #PreviewAudioBanner {{
                color: {c["text"]};
                font-size: 20px;
                font-weight: 600;
                background: transparent;
                padding: 8px;
            }}
            #PreviewMuted {{
                color: {c["muted"]};
                font-size: 12px;
                background: transparent;
            }}
            #PreviewGridScroll, #PreviewGridContainer, #PreviewGridHost {{
                background: {c["window"]};
                border: none;
            }}
            #PreviewGridTile {{
                background: transparent;
                border: none;
            }}
            #PreviewVideoPoster {{
                background: {c["alternate"]};
                color: {c["muted"]};
                border-radius: 6px;
                font-size: 24px;
            }}
            #PreviewFolderTile {{
                background: {c["surface"]};
                border: 1px solid {c["line"]};
                border-radius: 8px;
            }}
            #PreviewFolderTile:hover {{
                border: 1px solid {c["icon"]};
                background: {c["alternate"]};
            }}
            #PreviewFolderTileName {{
                color: {c["text"]};
                font-size: 12px;
                font-weight: 700;
                background: transparent;
            }}
            #PreviewFolderTileMeta {{
                color: {c["muted"]};
                font-size: 10px;
                background: transparent;
            }}
            #PreviewFolderTileSize {{
                color: {c["icon_light"]};
                font-size: 11px;
                font-weight: 600;
                background: transparent;
            }}
            #PreviewTextTile {{
                background: {c["surface"]};
                border: 1px solid {c["line"]};
                border-radius: 6px;
            }}
            #PreviewTextTileEditor {{
                background: transparent;
                color: {c["text"]};
                border: none;
                padding: 5px 6px;
                font-family: Menlo, Monaco, monospace;
                font-size: 10px;
            }}
            QPushButton[role="mini"] {{
                background: {c["button_bg"]};
                color: {c["text"]};
                border: 1px solid {c["button_border"]};
                border-radius: 5px;
                padding: 1px 4px;
                font-size: 11px;
            }}
            QPushButton[role="mini"]:hover {{
                background: {c["button_hover"]};
            }}
            QPushButton[role="mini"][activeAudio="true"] {{
                background: {c["accent"]};
                color: {c["selected_text"]};
                border: 1px solid {c["accent"]};
            }}
            #PreviewMeta {{
                background: {c["surface"]};
                border-top: 1px solid {c["line"]};
                border-bottom-left-radius: 9px;
                border-bottom-right-radius: 9px;
            }}
            #PreviewItemName {{
                color: {c["text"]};
                font-size: 13px;
                font-weight: 700;
                background: transparent;
            }}
            #PreviewMetaKey {{
                color: {c["muted"]};
                font-size: 11px;
                font-weight: 600;
                background: transparent;
            }}
            #PreviewMetaVal {{
                color: {c["text"]};
                font-size: 11px;
                background: transparent;
            }}
            #PreviewExif {{
                background: {c["window"]};
                color: {c["text"]};
                border: 1px solid {c["line"]};
                border-radius: 6px;
                font-size: 11px;
            }}
            #PreviewCode {{
                background: {c["surface"]};
                color: {c["text"]};
                border: none;
                selection-background-color: {c["accent"]};
                selection-color: {c["selected_text"]};
            }}
        """)
        for btn in self._responsive_buttons:
            try:
                btn.refresh_icon(c["text"])
            except RuntimeError:
                pass
        self._refresh_segment_icons()
        if hasattr(self, "folder_tree_panel"):
            self.folder_tree_panel.refresh_icons()
        if hasattr(self, "code_view"):
            src_path = self._text_source[0] if self._text_source is not None else self._active_path
            self.code_view.apply_theme(src_path)
        if hasattr(self, "link_view") and self._link_info is not None and self.stack.currentIndex() == self.PAGE_LINK:
            self.link_view.setHtml(
                _render_link_inspector_html(self._link_info, self.app.dark_mode, self.app.colors, font_size=self.code_font_size)
            )
        if self.html_preview_widget is not None:
            self.html_preview_widget.apply_theme()
        if hasattr(self, "grid_view"):
            self.grid_view.update()

    def apply_grid_settings(self):
        mem_limit_mb = max(64, int(getattr(self.app, "preview_memory_limit_mb", 256) or 256))
        if hasattr(self, "_offload"):
            self._offload.set_memory_limit_mb(mem_limit_mb)
        if hasattr(self, "grid_view"):
            self.grid_view.apply_settings()

    def zoom_grid(self, step: int):
        if self.grid_view.isVisible():
            self.grid_view.set_zoom_level(self.grid_view.zoom_level + step)

    def workspace_state(self):
        page = self.stack.currentIndex()
        if not self.folder_tree_panel.isHidden() and not self.stack.isHidden():
            self._hierarchy_splitter_state = bytes(self.content_splitter.saveState().toBase64()).decode()
        state = {
            "path": str(self.current_path) if self.current_path is not None else None,
            "active_path": str(self._active_path) if self._active_path is not None else None,
            "mode": self._active_preview_mode,
            "page": page,
            "expanded": self._expanded_from_grid,
            "sort": self.grid_sort_mode,
            "grid_zoom": self.grid_view.zoom_level,
            "markdown": self.markdown_mode,
            "html": self.html_mode,
            "wrap": self.code_wrap,
            "beautify": self.code_beautify,
            "font_size": self.code_font_size,
            "hierarchy_splitter": self._hierarchy_splitter_state,
            "hierarchy_sort": [self.folder_tree_panel.sort_column, self.folder_tree_panel.sort_descending],
        }
        if self._hierarchy_state is not None:
            path, is_dir = self._hierarchy_state
            tree = self.folder_tree_panel.tree
            expanded = []
            nodes = [tree.topLevelItem(i) for i in range(tree.topLevelItemCount())]
            while nodes:
                node = nodes.pop()
                if node.isExpanded():
                    path_value = node.data(0, self.folder_tree_panel.ROLE_PATH)
                    if path_value is not None:
                        expanded.append(str(path_value))
                nodes.extend(node.child(i) for i in range(node.childCount()))
            state["hierarchy"] = [str(path), is_dir, expanded, tree.verticalScrollBar().value()]
        if self._archive_stamp is not None:
            state["archive_list"] = not self.archive_entries.isHidden()
            state["archive_member"] = self._archive_member
            state["archive_scene"] = page == self.PAGE_3D and not self.archive_back_btn.isHidden()
        view = self._workspace_scroll_view(page)
        if view is not None:
            state["scroll"] = [view.horizontalScrollBar().value(), view.verticalScrollBar().value()]
        if page == self.PAGE_IMAGE:
            state["image"] = [self.image_view._zoom, self.image_view._pan.x(), self.image_view._pan.y()]
        if self.media_player is not None and not self.media_player.source().isEmpty():
            state["media"] = {
                "path": self.media_player.source().toLocalFile(),
                "position": int(self.media_player.position()),
                "playing": self.media_player.playbackState() == QMediaPlayer.PlaybackState.PlayingState,
                "muted": self.audio_output.isMuted() if self.audio_output is not None else False,
                "video_track": self.media_player.activeVideoTrack(),
                "audio_track": self.media_player.activeAudioTrack(),
                "subtitle_track": self.media_player.activeSubtitleTrack(),
            }
        grid_media = []
        if page == self.PAGE_GRID and hasattr(self, "grid_view"):
            for tile in list(getattr(self.grid_view, "_active_media_tiles", [])):
                player = getattr(tile, "media_player", None)
                if player is None or player.source().isEmpty():
                    continue
                muted = tile.audio_output.isMuted() if getattr(tile, "audio_output", None) is not None else True
                playing = player.playbackState() == QMediaPlayer.PlaybackState.PlayingState
                if not playing and muted:
                    continue
                grid_media.append({
                    "path": str(tile.path),
                    "position": int(player.position()),
                    "playing": playing,
                    "muted": muted,
                })
        if grid_media:
            state["grid_media"] = grid_media
        return state

    def restore_workspace_options(self, state):
        if not isinstance(state, dict):
            return
        for key, choices, apply in (
            ("sort", ("type", "size", "name"), self._set_grid_sort),
            ("markdown", ("preview", "code"), self._set_markdown_mode),
            ("html", ("web", "code"), self._set_html_mode),
        ):
            mode = state.get(key)
            if mode in choices:
                apply(mode)
        if state.get("wrap") is True:
            self._toggle_code_wrap()
        if state.get("beautify") is True:
            self._toggle_code_beautify()
        size = state.get("font_size")
        if type(size) is int and 8 <= size <= 28:
            self.code_font_size = size
        grid_zoom = state.get("grid_zoom")
        if type(grid_zoom) is int:
            self.grid_view.set_zoom_level(grid_zoom)
        splitter = state.get("hierarchy_splitter")
        if isinstance(splitter, str):
            self._hierarchy_splitter_state = splitter
        sort = state.get("hierarchy_sort")
        if isinstance(sort, list) and len(sort) == 2:
            self.folder_tree_panel.set_sort_column(sort[0], sort[1] is True)

    def restore_workspace(self, state, entries):
        state = state if isinstance(state, dict) else {}
        if state.get("browser") is True and ChromiumBrowserWidget.is_available():
            self.app.open_web_browser_panel(focus_url=False)
            if not entries:
                self.clear_preview()
                self.hide()
                return

        self._workspace_preview = state.copy()
        grid_media = state.get("grid_media")
        if isinstance(grid_media, list) and hasattr(self, "grid_view"):
            self.grid_view._pending_grid_media = [rec for rec in grid_media if isinstance(rec, dict)]
        mode = state.get("mode")
        mode = mode if mode in ("text", "binary") and state.get("path") == state.get("active_path") else "auto"
        path = self._existing_workspace_path(state.get("path"))
        if path is not None:
            self.preview_item(path, dict(entries).get(path), preview_mode=mode, restoring_workspace=True)
        elif len(entries) > 1:
            self.preview_items(entries, restoring_workspace=True)
        elif entries:
            self.preview_item(*entries[0], restoring_workspace=True)
        else:
            self.clear_preview()
            return

        active = self._existing_workspace_path(state.get("active_path"))
        if state.get("expanded") is True and active is not None and active != path:
            previous = self._capture_preview_nav_state()
            if previous is None and path is not None and _detect_link_kind(path) is not None:
                previous = {"kind": "link_inspector", "path": path, "item": self.current_item}
            if previous is not None:
                self._preview_back_stack.append(previous)
            self._show_expanded_file(active)
        self._schedule_workspace_view_restore()

    @staticmethod
    def _existing_workspace_path(value):
        if isinstance(value, str):
            path = Path(value)
            if path.is_absolute() and (path.is_symlink() or path.exists()):
                return path
        return None

    def _workspace_scroll_view(self, page):
        return {
            self.PAGE_GRID: self.grid_view,
            self.PAGE_CODE: self.code_view,
            self.PAGE_TEXT: self.text_view,
            self.PAGE_LINK: self.link_view,
            self.PAGE_PDF: self.pdf_view,
            self.PAGE_ARCHIVE: self.archive_grid if self.archive_entries.isHidden() else self.archive_entries,
        }.get(page)

    def _schedule_workspace_view_restore(self, _page=None):
        if self._workspace_preview:
            QTimer.singleShot(0, self._restore_workspace_view)

    def _restore_workspace_view(self):
        state = self._workspace_preview
        page = self.stack.currentIndex()
        if state.get("page") != page or state.get("active_path") != (
            str(self._active_path) if self._active_path is not None else None
        ):
            return
        if page == self.PAGE_ARCHIVE and self._archive_stamp is None:
            return
        view = self._workspace_scroll_view(page)
        scroll = state.pop("scroll", None)
        if view is not None and isinstance(scroll, list) and len(scroll) == 2 and all(type(v) is int for v in scroll):
            view.horizontalScrollBar().setValue(scroll[0])
            if page == self.PAGE_CODE:
                while scroll[1] > view.verticalScrollBar().maximum() and not view._stream_eof:
                    offset = view._stream_offset
                    view._maybe_stream_more(view.verticalScrollBar().maximum())
                    if view._stream_offset == offset:
                        break
            view.verticalScrollBar().setValue(scroll[1])
        image = state.pop("image", None)
        if (page == self.PAGE_IMAGE and isinstance(image, list) and len(image) == 3
                and all(type(v) in (int, float) and math.isfinite(v) for v in image)):
            pixmap = self.image_view._active_pixmap()
            if pixmap is not None:
                self.image_view._zoom = max(1.0, min(self.image_view.MAX_ZOOM, image[0]))
                self.image_view._pan = QPointF(image[1], image[2])
                self.image_view._clamp_pan(pixmap)
                self.image_view.update()

    def _toggle_pip_clicked(self) -> None:
        if hasattr(self.app, "toggle_preview_pip"):
            self.app.toggle_preview_pip()

    def _maximize_preview_clicked(self) -> None:
        if self.in_pip:
            win = self._pip_window
            if win is not None and hasattr(win, "toggle_maximize"):
                win.toggle_maximize()
            return
        enter = getattr(self.app, "enter_preview_pip", None)
        if not callable(enter):
            return
        pip = enter()
        if pip is not None and hasattr(pip, "toggle_maximize"):
            QTimer.singleShot(
                0,
                lambda p=pip: p.toggle_maximize() if not getattr(p, "_maximized", False) else None,
            )

    def set_pip_mode(self, in_pip: bool, pip_window=None) -> None:
        self.in_pip = bool(in_pip)
        self._pip_window = pip_window if self.in_pip else None
        self.setProperty("pip", "true" if self.in_pip else "false")
        style = self.style()
        if style is not None:
            style.unpolish(self)
            style.polish(self)
        self.header.setVisible(not self.in_pip)
        self.header_title.setVisible(not self.in_pip)
        if self.in_pip:
            self.header.unsetCursor()
            self.header.setToolTip("")
            self.pip_btn._icon_name = "pip_dock"
            self.pip_btn.setToolTip("Dock Preview back into window")
        else:
            self.header.setCursor(Qt.CursorShape.OpenHandCursor)
            self.header.setToolTip("Drag header out to pop Preview into Picture in Picture")
            self.pip_btn._icon_name = "pip"
            self.pip_btn.setToolTip("Pop out Preview into Picture in Picture")
        self.pip_btn.refresh_icon(self.app.colors["text"])
        self._sync_pip_title()

    def _sync_pip_title(self) -> None:
        win = self._pip_window
        if win is None or not self.in_pip:
            return
        target = self._active_path or self.current_path
        if target is not None:
            title = target.name or str(target)
            tip = f"{title}\n{target}\nDrag to move · Double-click to dock back"
            icon_name = "folder" if _is_preview_folder(target) else "preview"
            win.set_title(title, tooltip=tip)
            win.set_icon(icon_name=icon_name)
        elif self._multi_paths:
            title = f"Preview ({len(self._multi_paths)} items)"
            win.set_title(title)
            win.set_icon(icon_name="grid")
        else:
            win.set_title("Preview")
            win.set_icon(icon_name="preview")

    def eventFilter(self, obj, event) -> bool:
        if obj is getattr(self, "header", None) and not self.in_pip:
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
                    from floating_pip import TearOffDragSession, is_outside_tear_off_bounds

                    if is_outside_tear_off_bounds(
                        self.header,
                        local_pos,
                        global_pos,
                        strip_widget=self,
                    ):
                        self._header_drag_start = None
                        if hasattr(self.app, "enter_preview_pip"):
                            pip_win = self.app.enter_preview_pip(
                                anchor_global_pos=global_pos,
                                drag_detach=True,
                            )
                            if pip_win is not None:
                                if self._header_tear_off is None:
                                    self._header_tear_off = TearOffDragSession()
                                self._header_tear_off.begin(self.header, pip_win, global_pos)
                                return True
            if etype == QEvent.Type.MouseButtonRelease:
                self._header_drag_start = None
        return super().eventFilter(obj, event)

    def closeEvent(self, event):
        self.stop_media()
        if self.html_preview_widget is not None:
            self.html_preview_widget.cleanup()
        self.folder_tree_panel.clear_tree()
        if hasattr(self, "_skeleton_delay_timer"):
            self._skeleton_delay_timer.stop()
        if hasattr(self, "grid_view"):
            self.grid_view.shutdown()
        if hasattr(self, "_offload"):
            self._offload.shutdown()
        super().closeEvent(event)

    def stop_media(self):
        self._pending_media_tracks = None
        if self.media_player is not None:
            if not self.media_player.source().isEmpty():
                self._preview_media_unloaded = True
            self.media_player.stop()
            self.media_player.setSource(QUrl())
        self._hide_media_tracks_bar()
        if self.archive_back_btn.isHidden():
            if self.image_view._pixmap is not None or self.image_view._movie is not None:
                self._preview_media_unloaded = True
            self.image_view.clear_media()
        if hasattr(self, "grid_view"):
            self.grid_view.pause_all_media()
        if self.html_preview_widget is not None:
            self.html_preview_widget.pause_media()

    def _entry_size_bytes(self, path: Path, item=None) -> int:
        if item is not None and item.size.bytes is not None:
            return item.size.bytes
        cached = self._entry_stat_cache.get(path)
        if cached is not None:
            is_dir, size_b = cached
            if not is_dir:
                return size_b
            return -1
        try:
            st = path.lstat()
            if stat.S_ISDIR(st.st_mode):
                stamp = [st.st_dev, st.st_ino, st.st_mtime_ns, st.st_ctime_ns]
                saved = self.app.scanner.cache.get("sizes", path, stamp)
                if saved and isinstance(saved[1], list) and saved[1] and isinstance(saved[1][0], int):
                    return saved[1][0]
                return -1
            return st.st_size
        except OSError:
            return -1

    def _entry_type_rank(self, path: Path, item=None) -> tuple[int, str]:
        cached = self._entry_stat_cache.get(path)
        if cached is not None:
            is_dir = cached[0]
        elif item is not None and getattr(item, "kind", None) is not None:
            is_dir = item.kind == "Folder"
        else:
            try:
                is_dir = path.is_dir()
            except OSError:
                is_dir = False
        if is_dir:
            return (5, "folder")
        suffix = path.suffix.lower()
        if suffix in IMAGE_EXTENSIONS or suffix in ANIMATED_EXTENSIONS:
            return (0, suffix)
        if suffix in VIDEO_EXTENSIONS or suffix in AUDIO_EXTENSIONS:
            return (1, suffix)
        if suffix in IMAGINY_3D_EXTENSIONS or path.name.lower().endswith(".gcode.3mf"):
            return (2, suffix)
        if suffix in PDF_EXTENSIONS:
            return (3, suffix)
        if suffix in TEXT_EXTENSIONS or suffix in DATABASE_EXTENSIONS or suffix == ".bin" or path.name.lower() in TEXT_FILENAMES:
            return (4, suffix)
        return (6, suffix)

    def _sort_grid_entries(self, entries: list[tuple[Path, object]]) -> list[tuple[Path, object]]:
        mode = self.grid_sort_mode
        if mode == "name":
            return sorted(entries, key=lambda pair: pair[0].name.casefold())
        if mode == "size":
            return sorted(
                entries,
                key=lambda pair: (-self._entry_size_bytes(pair[0], pair[1]), pair[0].name.casefold()),
            )
        # Default: "type"
        return sorted(
            entries,
            key=lambda pair: (
                self._entry_type_rank(pair[0], pair[1]),
                -self._entry_size_bytes(pair[0], pair[1]),
                pair[0].name.casefold(),
            ),
        )

    def _apply_grid_entries(self, entries: list[tuple[Path, object]]):
        self._grid_entries = list(entries)
        ordered = self._sort_grid_entries(self._grid_entries)
        self.md_bar.hide()
        self.html_bar.hide()
        self.code_bar.hide()
        self.sort_bar.show()
        self.stack.setCurrentIndex(self.PAGE_GRID)
        self.grid_view.set_items(ordered, stat_map=self._entry_stat_cache)

    def _set_grid_sort(self, mode: str):
        if mode == self.grid_sort_mode:
            return
        self.grid_sort_mode = mode
        for key, btn in self._sort_buttons.items():
            btn.setProperty("active", key == mode)
            btn.style().unpolish(btn)
            btn.style().polish(btn)
        self._refresh_segment_icons()
        if self.stack.currentIndex() == self.PAGE_GRID and self._grid_entries:
            self.grid_view.set_items(self._sort_grid_entries(self._grid_entries), stat_map=self._entry_stat_cache)

    def _clear_3d_scene(self):
        """Immediately drop objects from the mounted 3D iframe without reloading the WebView."""
        self._3d_pending_reload = False
        self._3d_host.clear_single()
        if self.web_view is not None and self._3d_page_ready:
            self.web_view.page().runJavaScript(
                "window.__imaginyClearFile && window.__imaginyClearFile();"
            )

    def _hide_folder_hierarchy(self):
        if not self.folder_tree_panel.isHidden() and not self.stack.isHidden():
            self._hierarchy_splitter_state = bytes(self.content_splitter.saveState().toBase64()).decode()
        self.folder_tree_panel.hide()
        self.folder_tree_panel.clear_tree()
        self.stack.show()
        self._splitter_sized = False

    def _ensure_hierarchy_split_sizes(self):
        if self._splitter_sized:
            return
        self._splitter_sized = True
        if self._hierarchy_splitter_state and self.content_splitter.restoreState(
            QByteArray.fromBase64(self._hierarchy_splitter_state.encode())
        ):
            return
        total_w = self.content_splitter.width() or self.width() or 420
        left_w = max(235, min(300, int(total_w * 0.45)))
        right_w = max(160, total_w - left_w)
        self.content_splitter.setSizes([left_w, right_w])

    def _refresh_current_preview(self):
        cur = self.current_path
        cur_item = self.current_item
        if cur is not None and cur.exists():
            self.current_path = None
            self.preview_item(cur, cur_item)
        else:
            self.clear_preview()

    def _reset_preview_stage(self):
        self._heavy_timer.stop()
        self._skeleton_delay_timer.stop()
        self._pending_skeleton = None
        self._exr_preview.cancel()
        self._pending_heavy = None
        self._set_exif_source()
        self.quick_look_view.clear_item()
        self._clear_archive()
        self.stop_media()
        self._preview_media_unloaded = False
        self._clear_3d_scene()
        self.grid_view.clear_grid()
        self._grid_entries = []
        self._entry_stat_cache.clear()
        self.sort_bar.hide()
        self.md_bar.hide()
        self.html_bar.hide()
        self.code_bar.hide()
        self.edit_in_ide_btn.hide()
        self._text_source = None
        self._active_preview_mode = "auto"
        self._link_info = None
        self._html_preview_path = None
        self.header_title.setText("Preview")
        self.meta_frame.setVisible(self._footer_visible)
        self._sync_pip_title()

    def _show_loading_skeleton(self, variant: str = "generic", label: str = "Loading preview…", *, delay_ms: int = 0):
        """Show an animated skeleton immediately (delay_ms=0) or only if loading exceeds delay_ms."""
        self._skeleton_delay_timer.stop()
        if delay_ms > 0:
            self._pending_skeleton = (self.generation, variant, label)
            self._skeleton_delay_timer.start(delay_ms)
            return
        self._pending_skeleton = None
        self._loading_skeleton.set_variant(variant)
        self._loading_skeleton.set_animated(True)
        self._loading_label.setText(label)
        self._loading_label.setVisible(bool(label))
        self.stack.setCurrentIndex(self.PAGE_LOADING)

    def _cancel_delayed_skeleton(self):
        self._skeleton_delay_timer.stop()
        self._pending_skeleton = None

    def _fire_delayed_skeleton(self):
        pending = self._pending_skeleton
        self._pending_skeleton = None
        if pending is None:
            return
        gen, variant, label = pending
        if gen == self.generation:
            self._show_loading_skeleton(variant, label, delay_ms=0)

    def _on_single_worker_result(self, gen: int, tag: str, resp):
        if gen != self.generation:
            return
        if tag != "single_exif":
            self._cancel_delayed_skeleton()
        self._apply_single_worker_result(tag, resp)

    def _apply_single_worker_result(self, tag: str, resp):
        if tag == "single_exif":
            if isinstance(resp, dict) and resp.get("ok"):
                details = resp.get("details") or ""
                self.exif_details.setPlainText(details)
                self.exif_details.setVisible(bool(details))
            return

        if tag == "single_image":
            if not isinstance(resp, dict):
                return
            path = resp.get("path")
            qimg = resp.get("qimage")
            orig_w = int(resp.get("orig_w") or 0)
            orig_h = int(resp.get("orig_h") or 0)
            if qimg is not None and not qimg.isNull():
                self.image_view.show_pixmap(QPixmap.fromImage(qimg))
                if orig_w > 0 and orig_h > 0 and isinstance(path, Path):
                    self.meta_fields["Kind"].setText(f"{path.suffix.lstrip('.').upper()} Image · {orig_w}×{orig_h}")
                self.stack.setCurrentIndex(self.PAGE_IMAGE)
                if isinstance(path, Path):
                    self._request_native_thumbnail(path, metadata_only=True)
            elif isinstance(path, Path):
                if self._show_quick_look(path):
                    return
                self.image_view.show_pixmap(self.app.icons["file"].pixmap(64, 64))
                self.stack.setCurrentIndex(self.PAGE_IMAGE)
                self._request_native_thumbnail(path, metadata_only=False)
            return

        if tag == "extensionless":
            path = self._active_path
            if path is None:
                return
            if not isinstance(resp, dict) or not resp.get("ok"):
                self.empty_icon.setPixmap(QPixmap())
                self.empty_label.setText(f"Cannot read file\n{path.name}")
                self.stack.setCurrentIndex(self.PAGE_EMPTY)
            elif resp["text"] is None:
                if resp.get("is_binary") or not self._show_quick_look(path):
                    self._show_binary(path)
            elif resp["stream"] and self._show_text(path):
                return
            else:
                self._text_source = (path, resp["text"])
                self._render_current_text()
                self._request_native_thumbnail(path, metadata_only=True)
            return

        if tag == "single_binary":
            if not isinstance(resp, dict) or not resp.get("ok"):
                return
            path = self._active_path
            self.md_bar.hide()
            self.code_bar.hide()
            self.text_view.setLineWrapMode(QTextEdit.LineWrapMode.NoWrap)
            self.text_view.setHtml(resp.get("html", ""))
            self.text_view.verticalScrollBar().setValue(0)
            if resp.get("lang_label"):
                self.meta_fields["Kind"].setText(resp["lang_label"])
            self.stack.setCurrentIndex(self.PAGE_TEXT)
            if path is not None:
                self._request_native_thumbnail(path, metadata_only=True)
            return

        if tag == "single_link":
            if not isinstance(resp, dict) or not resp.get("ok") or not isinstance(resp.get("info"), dict):
                return
            info = resp["info"]
            self._link_info = info
            self.meta_fields["Kind"].setText(info["link_label"])
            if info["link_kind"] == "alias":
                self.app.show_alias_row_icon(info["source_path"])

            target: Path | None = info.get("resolved_target")
            has_existing_target = bool(isinstance(target, Path) and info.get("target_exists") and not info.get("is_loop"))
            has_existing_parent = bool(isinstance(target, Path) and target.parent.exists())
            has_route_str = bool(target is not None or info.get("url") or info.get("raw_target"))

            self.link_folder_btn.setVisible(has_existing_target or has_existing_parent)
            self.link_folder_btn.setText("Show Containing Folder" if has_existing_target else "Go to Parent Folder")
            self.link_open_dir_btn.setVisible(has_existing_target and bool(info.get("target_is_dir")))
            self.link_preview_btn.setVisible(has_existing_target)
            self.link_finder_btn.setVisible(has_existing_target)
            self.link_copy_btn.setVisible(has_route_str)
            self.link_copy_btn.setText("Copy URL" if (info.get("url") and not has_existing_target) else "Copy Route")

            self.link_view.setHtml(resp.get("html", ""))
            self.link_view.verticalScrollBar().setValue(0)
            self.stack.setCurrentIndex(self.PAGE_LINK)
            return

        if tag == "sniff_file":
            path = self._active_path
            if path is None or not isinstance(resp, dict) or not resp.get("ok"):
                if path is not None:
                    self.image_view.show_pixmap(self.app.icons["file"].pixmap(64, 64))
                    self.stack.setCurrentIndex(self.PAGE_IMAGE)
                    self._request_native_thumbnail(path, metadata_only=False)
                return
            if resp.get("is_3d") and self.web_view is not None:
                self._show_loading_skeleton("3d", f"Loading 3D preview…\n{path.name}", delay_ms=0)
                self._pending_heavy = ("3d", path, self.generation)
                self._heavy_timer.start(70)
                self._request_native_thumbnail(path, metadata_only=True)
                return
            if resp.get("is_text"):
                if self._show_text(path):
                    return
            if resp.get("is_binary"):
                self._show_binary(path)
                return
            if self._show_quick_look(path):
                return
            self.image_view.show_pixmap(self.app.icons["file"].pixmap(64, 64))
            self.stack.setCurrentIndex(self.PAGE_IMAGE)
            self._request_native_thumbnail(path, metadata_only=False)
            return

        if tag == "scan_folder":
            path = self._active_path
            if path is None or not isinstance(resp, dict) or not resp.get("ok"):
                return
            folders = int(resp.get("folders") or 0)
            files = int(resp.get("files") or 0)
            error_msg = resp.get("error") or ""
            raw_entries = resp.get("entries") or []

            total = folders + files
            self.meta_fields["Kind"].setText(
                f"Folder · {total:,} {'item' if total == 1 else 'items'} ({folders:,} folders, {files:,} files)"
                if not error_msg else "Folder"
            )
            if self.current_item is not None and self.current_item.size.bytes is not None:
                prefix = "≥ " if self.current_item.size.errors else ""
                self.meta_fields["Size"].setText(f"{prefix}{format_size(self.current_item.size.bytes)}")

            if error_msg:
                self.empty_icon.setPixmap(self.app.icons["folder"].pixmap(56, 56))
                self.empty_label.setText(f"Cannot read folder\n{error_msg}")
                self.stack.setCurrentIndex(self.PAGE_EMPTY)
                return

            if not raw_entries:
                self.empty_icon.setPixmap(self.app.icons["folder"].pixmap(56, 56))
                self.empty_label.setText("This folder is empty")
                self.stack.setCurrentIndex(self.PAGE_EMPTY)
                return

            if folders > 0 and files == 0:
                self._show_folder_hierarchy(path, self.current_item)
                return

            self._entry_stat_cache.clear()
            grid_items: list[tuple[Path, object]] = []
            for child_path, is_dir, size_b in raw_entries:
                self._entry_stat_cache[child_path] = (bool(is_dir), int(size_b))
                grid_items.append((child_path, None))
            self._apply_grid_entries(grid_items)
            return

        if tag == "inspect_multi":
            if isinstance(resp, dict) and resp.get("ok"):
                kinds = resp.get("kinds") or []
                kind_parts = [f"{cnt:,} {k}{'s' if cnt != 1 else ''}" for k, cnt in kinds]
                if kind_parts:
                    self.meta_fields["Kind"].setText(", ".join(kind_parts))
            return

    def _clear_preview_nav(self):
        self._preview_back_stack.clear()
        self._preview_forward_stack.clear()
        self._hierarchy_state = None
        self._expanded_from_grid = False
        self._update_nav_buttons()

    def _update_nav_buttons(self):
        can_back = self.can_go_back()
        can_fwd = self.can_go_forward()
        show_nav = can_back or can_fwd
        self.nav_back_btn.setVisible(show_nav)
        self.nav_forward_btn.setVisible(show_nav)
        self.nav_back_btn.setEnabled(can_back)
        self.nav_forward_btn.setEnabled(can_fwd)

    def can_go_back(self) -> bool:
        if self.stack.currentIndex() == self.PAGE_BROWSER and self.html_preview_widget is not None:
            if self.html_preview_widget.can_go_back():
                return True
        return bool(self._preview_back_stack) or (not self.archive_back_btn.isHidden())

    def can_go_forward(self) -> bool:
        if self.stack.currentIndex() == self.PAGE_BROWSER and self.html_preview_widget is not None:
            if self.html_preview_widget.can_go_forward():
                return True
        return bool(self._preview_forward_stack)

    def _capture_preview_nav_state(self) -> dict | None:
        if self.stack.currentIndex() == self.PAGE_LINK and self._link_info is not None:
            return {
                "kind": "link_inspector",
                "path": self._link_info["source_path"],
                "link_kind": self._link_info["link_kind"],
                "item": self.current_item if self._link_info["source_path"] == self.current_path else None,
            }
        if self.folder_tree_panel.isVisible() and self._hierarchy_state is not None:
            h_path, h_is_dir = self._hierarchy_state
            return {"kind": "hierarchy", "path": h_path, "is_dir": h_is_dir}
        if self._expanded_from_grid and self._active_path is not None:
            return {"kind": "expanded_file", "path": self._active_path}
        if self._multi_paths is not None and self._grid_entries:
            return {"kind": "multi_grid", "entries": list(self._grid_entries)}
        if self.current_path is not None and not self.current_path.is_symlink() and _is_preview_folder(self.current_path):
            return {"kind": "folder_grid", "root_path": self.current_path, "root_item": self.current_item}
        return None

    def _show_expanded_file(self, path: Path):
        self._reset_preview_stage()
        self._expanded_from_grid = True
        self._active_path = path
        self.generation += 1
        self.open_external_btn.setEnabled(True)
        kind = self._update_metadata_for(path, None)
        if not path.is_symlink() and _is_preview_folder(path):
            self._show_folder(path)
        else:
            self._render_file_in_stack(path, kind)
        self._update_nav_buttons()

    def _restore_preview_nav_state(self, state: dict):
        kind = state.get("kind")
        self._restoring_nav = True
        try:
            if kind == "hierarchy":
                target_path = state["path"]
                is_dir = bool(state["is_dir"])
                if not self.folder_tree_panel.isVisible():
                    return
                self._hierarchy_state = (target_path, is_dir)
                self.folder_tree_panel._suppress_selection = True
                try:
                    self.folder_tree_panel.select_path(target_path)
                finally:
                    self.folder_tree_panel._suppress_selection = False
                if is_dir:
                    self._preview_hierarchy_folder(target_path)
                else:
                    self._on_hierarchy_select(target_path, False)
            elif kind == "link_inspector":
                src_path = state["path"]
                lk = state.get("link_kind") or _detect_link_kind(src_path)
                self._reset_preview_stage()
                self._expanded_from_grid = False
                self._active_path = src_path
                self.generation += 1
                self.open_external_btn.setEnabled(True)
                self._update_metadata_for(src_path, state.get("item"))
                if lk is not None:
                    self._show_link_inspector(src_path, lk)
            elif kind == "expanded_file":
                self._show_expanded_file(state["path"])
            elif kind == "folder_grid":
                root_path = state["root_path"]
                root_item = state.get("root_item")
                self._reset_preview_stage()
                self._expanded_from_grid = False
                self._active_path = root_path
                self.generation += 1
                self.open_external_btn.setEnabled(True)
                self._update_metadata_for(root_path, root_item)
                self._show_folder(root_path, root_item)
            elif kind == "multi_grid":
                entries = state.get("entries") or []
                self._expanded_from_grid = False
                self._multi_paths = None
                self._render_multi_grid(entries)
        finally:
            self._restoring_nav = False
            self._update_nav_buttons()

    def go_back(self) -> bool:
        if self.stack.currentIndex() == self.PAGE_BROWSER and self.html_preview_widget is not None:
            if self.html_preview_widget.go_back():
                return True
        if not self.archive_back_btn.isHidden():
            self._show_archive_contents()
            return True
        if not self._preview_back_stack:
            return False
        current = self._capture_preview_nav_state()
        target = self._preview_back_stack.pop()
        if current is not None:
            self._preview_forward_stack.append(current)
        self._restore_preview_nav_state(target)
        return True

    def go_forward(self) -> bool:
        if self.stack.currentIndex() == self.PAGE_BROWSER and self.html_preview_widget is not None:
            if self.html_preview_widget.go_forward():
                return True
        if not self._preview_forward_stack:
            return False
        current = self._capture_preview_nav_state()
        target = self._preview_forward_stack.pop()
        if current is not None:
            self._preview_back_stack.append(current)
        self._restore_preview_nav_state(target)
        return True

    def clear_preview(self, message="Select a file or folder\nto preview it here."):
        self._workspace_preview = {}
        self._reset_preview_stage()
        self._hide_folder_hierarchy()
        self._clear_preview_nav()
        self.current_path = None
        self.current_item = None
        self._active_path = None
        self._multi_paths = None
        self.generation += 1
        self.open_external_btn.setEnabled(False)
        self.name_label.setText("—")
        for lbl in self.meta_fields.values():
            lbl.setText("—")
        self.empty_icon.setPixmap(QPixmap())
        self.empty_label.setText(message)
        self.stack.setCurrentIndex(self.PAGE_EMPTY)

    def _focus_single_from_grid(self, path: Path):
        if self.folder_tree_panel.isVisible() and (path.is_symlink() or not _is_preview_folder(path)):
            if not self.folder_tree_panel.select_path(path):
                self._on_hierarchy_select(path, False)
            return
        if not path.is_symlink() and _is_preview_folder(path):
            self.app.navigate(path)
            return
        prev = self._capture_preview_nav_state()
        if prev is not None:
            self._preview_back_stack.append(prev)
            self._preview_forward_stack.clear()
        self._show_expanded_file(path)

    def preview_items(self, entries: list[tuple[Path, object]], *, restoring_workspace=False):
        """Render a proportional interactive multi-item grid when 2+ items are selected."""
        if not restoring_workspace:
            self._workspace_preview = {}
        if not entries:
            self.clear_preview()
            return
        if len(entries) == 1:
            self.preview_item(entries[0][0], entries[0][1])
            return

        paths_key = tuple(p for p, _ in entries)
        if self._multi_paths == paths_key and not self._expanded_from_grid:
            return

        self._clear_preview_nav()
        self._render_multi_grid(entries)

    def _render_multi_grid(self, entries: list[tuple[Path, object]]):
        paths_key = tuple(p for p, _ in entries)
        self._reset_preview_stage()
        self._hide_folder_hierarchy()
        self.current_path = None
        self.current_item = None
        self._active_path = None
        self._multi_paths = paths_key
        self._expanded_from_grid = False
        self.generation += 1
        self.open_external_btn.setEnabled(False)

        self.name_label.setText(f"{len(entries):,} items selected")
        self._sync_pip_title()
        kinds = Counter()
        total_bytes = 0
        known = 0
        incomplete = False
        mtimes = []
        atimes = []
        needs_bg_inspect = False
        for path, item in entries:
            suffix = path.suffix.lower()
            is_dir = None
            if item is not None and getattr(item, "kind", None) is not None:
                is_dir = item.kind == "Folder"
                self._entry_stat_cache[path] = (is_dir, item.size.bytes if item.size.bytes is not None else -1)
            else:
                needs_bg_inspect = True
            if is_dir:
                kinds["Folder"] += 1
            elif suffix in IMAGE_EXTENSIONS or suffix in ANIMATED_EXTENSIONS:
                kinds["Image"] += 1
            elif suffix in VIDEO_EXTENSIONS:
                kinds["Video"] += 1
            elif suffix in AUDIO_EXTENSIONS:
                kinds["Audio"] += 1
            elif suffix in PDF_EXTENSIONS:
                kinds["PDF"] += 1
            elif is_fast_imaginy_3d_path(path):
                kinds["3D"] += 1
            else:
                kinds["File"] += 1

            if item is not None and item.size.bytes is not None:
                total_bytes += item.size.bytes
                known += 1
                if item.size.errors:
                    incomplete = True
            if item is not None and item.modified is not None:
                mtimes.append(item.modified)
            if item is not None and getattr(item, "accessed", None) is not None:
                atimes.append(item.accessed)

        kind_parts = [f"{cnt:,} {k}{'s' if cnt != 1 else ''}" for k, cnt in kinds.most_common(3)]
        self.meta_fields["Kind"].setText(", ".join(kind_parts) if kind_parts else "Multiple")
        if needs_bg_inspect and len(entries) <= 2000:
            gen = self.generation
            raw_paths = [p for p, _ in entries]

            def _inspect_multi():
                c = Counter()
                for p in raw_paths:
                    suf = p.suffix.lower()
                    try:
                        d = p.is_dir()
                    except OSError:
                        d = False
                    if d:
                        c["Folder"] += 1
                    elif suf in IMAGE_EXTENSIONS or suf in ANIMATED_EXTENSIONS:
                        c["Image"] += 1
                    elif suf in VIDEO_EXTENSIONS:
                        c["Video"] += 1
                    elif suf in AUDIO_EXTENSIONS:
                        c["Audio"] += 1
                    elif suf in PDF_EXTENSIONS:
                        c["PDF"] += 1
                    elif is_fast_imaginy_3d_path(p):
                        c["3D"] += 1
                    else:
                        c["File"] += 1
                return {"ok": True, "kinds": c.most_common(3)}

            self._offload.submit_single_task(lambda: self.generation, gen, "inspect_multi", _inspect_multi)
        if known:
            prefix = "≥ " if (incomplete or known < len(entries)) else ""
            self.meta_fields["Size"].setText(f"{prefix}{format_size(total_bytes)}")
        else:
            self.meta_fields["Size"].setText("—")
        self.meta_fields["Last opened"].setText(f"Latest {_fmt_date(max(atimes))}" if atimes else "—")
        self.meta_fields["Modified"].setText(f"Latest {_fmt_date(max(mtimes))}" if mtimes else "—")
        self.meta_fields["Created"].setText("—")

        self._apply_grid_entries(entries)

    def _update_metadata_for(self, path: Path, item=None) -> str:
        self.name_label.setText(path.name or str(path))
        self._sync_pip_title()
        link_kind = _detect_link_kind(path)
        if link_kind is not None:
            kind_labels = {
                "symlink": "Symbolic Link",
                "alias": "macOS Alias",
                "webloc": "Web Shortcut",
                "url": "Internet Shortcut",
                "desktop": "Desktop Shortcut",
            }
            entry_kind = kind_labels.get(link_kind, "Link")
        else:
            entry_kind = item.kind if item is not None else ("Folder" if path.is_dir() else "File")
            if entry_kind == "Folder" and path.suffix.lower() in QUICK_LOOK_DOCUMENT_PACKAGES:
                entry_kind = "File"
        kind = file_kind(path.name)
        self.meta_fields["Kind"].setText(kind if entry_kind == "File" else entry_kind)
        try:
            st = path.lstat()
            created = getattr(st, "st_birthtime", None)
            self.meta_fields["Created"].setText(_fmt_date(created))
            self.meta_fields["Modified"].setText(_fmt_date(st.st_mtime))
            self.meta_fields["Last opened"].setText(_fmt_date(st.st_atime))
            if stat.S_ISREG(st.st_mode) or stat.S_ISLNK(st.st_mode):
                self.meta_fields["Size"].setText(format_size(st.st_size))
            elif item is not None and item.size.bytes is not None:
                prefix = "≥ " if item.size.errors else ""
                self.meta_fields["Size"].setText(f"{prefix}{format_size(item.size.bytes)}")
            elif stat.S_ISDIR(st.st_mode):
                cached_bytes, cached_err = self.folder_tree_panel._lookup_cached_folder_size(path)
                if cached_bytes is not None:
                    prefix = "≥ " if cached_err else ""
                    self.meta_fields["Size"].setText(f"{prefix}{format_size(cached_bytes)}")
                else:
                    self.meta_fields["Size"].setText("—")
            else:
                self.meta_fields["Size"].setText("—")
        except OSError:
            self.meta_fields["Created"].setText("—")
            self.meta_fields["Modified"].setText(_fmt_date(item.modified) if item else "—")
            self.meta_fields["Last opened"].setText(_fmt_date(getattr(item, "accessed", None)) if item else "—")
            self.meta_fields["Size"].setText("—")
        return kind

    def _show_link_inspector(self, path: Path, link_kind: str):
        self._show_loading_skeleton("generic", f"Inspecting link…\n{path.name}", delay_ms=90)
        gen = self.generation
        dark_mode = bool(self.app.dark_mode)
        colors = self.app.colors.copy()
        font_size = self.code_font_size

        def _work():
            info = _inspect_link(path, link_kind)
            rendered = _render_link_inspector_html(info, dark_mode, colors, font_size=font_size)
            return {"ok": True, "info": info, "html": rendered}

        self._offload.submit_single_task(lambda: self.generation, gen, "single_link", _work)

    def _navigate_to_route(self, target: Path, open_dir: bool = False):
        if open_dir:
            dest = target
            while not dest.exists() and dest != dest.parent:
                dest = dest.parent
            if dest.is_dir():
                self.app.navigate(dest)
            return
        if target.exists() or target.is_symlink():
            if hasattr(self.app, "reveal_in_browser"):
                self.app.reveal_in_browser(target)
            else:
                self.app.navigate(target.parent)
            return
        dest = target.parent
        while not dest.exists() and dest != dest.parent:
            dest = dest.parent
        if dest.is_dir():
            self.app.navigate(dest)

    def _goto_link_target_folder(self):
        if self._link_info is None:
            return
        target = self._link_info.get("resolved_target")
        if isinstance(target, Path):
            self._navigate_to_route(target, open_dir=False)

    def _open_link_target_dir(self):
        if self._link_info is None:
            return
        target = self._link_info.get("resolved_target")
        if isinstance(target, Path) and target.is_dir():
            self.app.navigate(target)

    def _preview_link_target(self):
        if self._link_info is None:
            return
        target = self._link_info.get("resolved_target")
        if not isinstance(target, Path) or not target.exists():
            return
        prev = self._capture_preview_nav_state()
        if prev is not None:
            self._preview_back_stack.append(prev)
            self._preview_forward_stack.clear()
        self._reset_preview_stage()
        self._expanded_from_grid = True
        self._active_path = target
        self.generation += 1
        self.open_external_btn.setEnabled(True)
        kind = self._update_metadata_for(target, None)
        if _is_preview_folder(target):
            self._show_folder(target, None)
        else:
            self._render_file_in_stack(target, kind, follow_link=True)
        self._update_nav_buttons()

    def _reveal_link_target_finder(self):
        if self._link_info is None:
            return
        target = self._link_info.get("resolved_target")
        if isinstance(target, Path) and target.exists():
            self.app.reveal_paths(target)

    def _copy_link_route(self, explicit_text: str | None = None):
        if not isinstance(explicit_text, str):
            if self._link_info is None:
                return
            target = self._link_info.get("resolved_target")
            explicit_text = str(target) if isinstance(target, Path) else (self._link_info.get("url") or self._link_info.get("raw_target") or "")
        if not explicit_text:
            return
        clipboard = QApplication.clipboard()
        if clipboard is not None:
            clipboard.setText(explicit_text)
        prev_lbl = self.link_copy_btn.text()
        self.link_copy_btn.setText("Copied")
        QTimer.singleShot(1200, lambda lbl=prev_lbl: self.link_copy_btn.setText(lbl if lbl != "Copied" else "Copy Route"))

    def _on_link_anchor_clicked(self, url: QUrl):
        raw = url.toString()
        if raw.startswith("goto:"):
            target_str = urllib.parse.unquote(raw[5:])
            if target_str:
                self._navigate_to_route(Path(target_str), open_dir=False)
        elif raw.startswith("gotodir:"):
            dir_str = urllib.parse.unquote(raw[8:])
            if dir_str:
                self._navigate_to_route(Path(dir_str), open_dir=True)
        elif raw.startswith("copyurl:"):
            dest_url = urllib.parse.unquote(raw[8:])
            if dest_url:
                self._copy_link_route(dest_url)

    def _render_file_in_stack(
        self, path: Path, kind: str, follow_link: bool = False, *, preview_mode: str = "auto"
    ):
        self._active_preview_mode = preview_mode
        if not follow_link:
            link_kind = _detect_link_kind(path)
            if link_kind is not None:
                self._show_link_inspector(path, link_kind)
                return

        if not path.exists():
            self.empty_icon.setPixmap(self.app.icons["link"].pixmap(48, 48))
            self.empty_label.setText("Broken symbolic link")
            self.stack.setCurrentIndex(self.PAGE_EMPTY)
            return

        suffix = path.suffix.lower()
        name_low = path.name.lower()

        if suffix in QUICK_LOOK_DOCUMENT_EXTENSIONS:
            if not self._show_quick_look(path):
                self._show_image(path)
            return

        if not suffix and path.is_file():
            self._show_extensionless_file(path, preview_mode)
            return

        if kind == "Image" and path.is_file():
            self._set_exif_source(path)

        if name_low.endswith(ARCHIVE_SUFFIXES):
            self.meta_fields["Kind"].setText("Archive")
            self.archive_status.setText("Reading archive contents…")
            self.stack.setCurrentIndex(self.PAGE_ARCHIVE)
            self._start_archive_request()
            return

        if is_fast_imaginy_3d_path(path) and self.web_view is not None:
            self._show_loading_skeleton("3d", f"Loading 3D preview…\n{path.name}")
            self._pending_heavy = ("3d", path, self.generation)
            self._heavy_timer.start(110)
            self._request_native_thumbnail(path, metadata_only=True)
            return

        if suffix in ANIMATED_EXTENSIONS:
            if self.image_view.show_movie(path):
                self.stack.setCurrentIndex(self.PAGE_IMAGE)
                self._request_native_thumbnail(path, metadata_only=True)
                return

        if suffix == ".exr" and path.is_file():
            self._show_loading_skeleton("image", f"Loading image preview…\n{path.name}")
            self._pending_heavy = ("exr", path, self.generation)
            self._heavy_timer.start(70)
            return

        if suffix in IMAGE_EXTENSIONS:
            self._show_image(path)
            return

        if suffix in PDF_EXTENSIONS and self.pdf_doc is not None and self.pdf_view is not None:
            self._show_loading_skeleton("image", f"Loading PDF…\n{path.name}")
            self._pending_heavy = ("pdf", path, self.generation)
            self._heavy_timer.start(70)
            self._request_native_thumbnail(path, metadata_only=True)
            return

        if (suffix in VIDEO_EXTENSIONS or suffix in AUDIO_EXTENSIONS) and self.media_player is not None:
            self._show_media(path, is_audio=(suffix in AUDIO_EXTENSIONS))
            self._request_native_thumbnail(path, metadata_only=True)
            return

        if suffix in HTML_WEB_EXTENSIONS and ChromiumBrowserWidget.is_available():
            self._html_preview_path = path
            self.html_bar.show()
            if self.html_mode == "web":
                self._show_html_in_browser(path)
                self._request_native_thumbnail(path, metadata_only=True)
                return

        if suffix == ".json" and self.web_view is not None:
            # Fast peek (<1ms) for Imaginy 3D scene JSON; otherwise open immediately in streaming code view.
            try:
                with path.open("rb") as handle:
                    head = handle.read(4096).decode("utf-8", errors="ignore")
                if (
                    '"imaginy-3dworld-scene"' in head
                    or '"imaginy-3dworld-selection"' in head
                    or ('"fullScene"' in head and '"cubes"' in head)
                ):
                    self._show_loading_skeleton("3d", f"Loading 3D preview…\n{path.name}", delay_ms=0)
                    self._pending_heavy = ("3d", path, self.generation)
                    self._heavy_timer.start(110)
                    self._request_native_thumbnail(path, metadata_only=True)
                    return
            except OSError:
                pass
            if self._show_text(path):
                return

        if suffix in TEXT_EXTENSIONS or name_low in TEXT_FILENAMES or (suffix == ".bin" and path.is_file()):
            if self._show_text(path):
                return

        if suffix in DATABASE_EXTENSIONS:
            self._show_binary(path)
            return

        # Sniff unknown formats on a background thread.
        self._show_loading_skeleton("generic", f"Inspecting file…\n{path.name}", delay_ms=90)
        gen = self.generation

        def _sniff():
            return {
                "ok": True,
                "is_3d": _is_imaginy_3d_file(path),
                "is_text": _is_readable_text_file(path),
                "is_binary": _is_binary_executable_or_lowlevel(path),
            }

        self._offload.submit_single_task(lambda: self.generation, gen, "sniff_file", _sniff)

    def preview_item(self, path: Path | None, item=None, *, preview_mode: str = "auto", restoring_workspace=False):
        if path is None:
            self.clear_preview()
            return
        if (
            preview_mode == "auto"
            and path == self.current_path
            and item == self.current_item
            and not self._expanded_from_grid
            and not self._preview_media_unloaded
        ):
            return
        if not restoring_workspace:
            self._workspace_preview = {}

        self._reset_preview_stage()
        self._hide_folder_hierarchy()
        self._clear_preview_nav()
        self._multi_paths = None
        self.current_path = path
        self.current_item = item
        self._active_path = path
        self.generation += 1
        self.open_external_btn.setEnabled(True)

        kind = self._update_metadata_for(path, item)

        link_kind = _detect_link_kind(path)
        if link_kind is not None:
            self._show_link_inspector(path, link_kind)
            return

        if _is_preview_folder(path):
            self._show_folder(path, item)
            return

        self._render_file_in_stack(path, kind, preview_mode=preview_mode)

    def _cancel_archive_request(self):
        self._archive_timeout.stop()
        self._archive_loading_thumbnails = False
        process = self._archive_process
        self._archive_process = None
        if process is not None:
            process.kill()

    def _clear_archive(self):
        self._cancel_archive_request()
        if self._archive_pdf_buffer is not None:
            self.pdf_doc.close()
            self._archive_pdf_buffer = None
        self.archive_back_btn.hide()
        self.archive_3d_btn.hide()
        self.archive_view_btn.hide()
        self._archive_stamp = None
        self._archive_member = None
        self._archive_thumbnail_indices = ()
        self.archive_grid.clear()
        self.archive_grid.show()
        self.archive_entries.clear()
        self.archive_entries.hide()
        self.archive_view_btn.setText("List View")

    def _start_archive_request(self, member=None, *, thumbnails=()):
        self._cancel_archive_request()
        process = QProcess(self)
        self._archive_process = process
        self._archive_loading_thumbnails = bool(thumbnails)
        helper = Path(__file__).with_name("archive_preview.py")
        python = Path(sys.base_prefix) / "bin" / "python3"
        args = ["-I", "-B", str(helper), str(self._active_path)]
        if member is not None:
            args.extend((str(member[0]), json.dumps(self._archive_stamp)))
        elif thumbnails:
            args.extend(("--thumbnails", json.dumps(thumbnails), json.dumps(self._archive_stamp)))

        process.finished.connect(lambda code, status: self._finish_archive_request(
            process, member, thumbnails, code == 0 and status == QProcess.ExitStatus.NormalExit
        ))

        def on_error(error):
            if error == QProcess.ProcessError.FailedToStart:
                self._finish_archive_request(process, member, thumbnails, False)

        process.errorOccurred.connect(on_error)
        self._archive_timeout.start(12_000)
        process.start(str(python), args)

    def _archive_request_timed_out(self):
        was_loading_thumbnails = self._archive_loading_thumbnails
        self._cancel_archive_request()
        if was_loading_thumbnails:
            self._archive_thumbnail_indices = ()
        else:
            self.archive_status.setText("Reading the archive took too long.")

    def _finish_archive_request(self, process, member, thumbnails, succeeded):
        process.deleteLater()
        if process is not self._archive_process:
            return
        self._archive_process = None
        self._archive_loading_thumbnails = False
        self._archive_timeout.stop()
        if thumbnails:
            self._archive_thumbnail_indices = ()
            if succeeded:
                self._show_archive_thumbnails(bytes(process.readAllStandardOutput()))
            return
        if not succeeded:
            detail = bytes(process.readAllStandardError())[:512].decode("utf-8", "replace").strip()
            self.archive_status.setText(detail or "Could not read this archive.")
            return
        data = process.readAllStandardOutput()
        if member is None:
            try:
                self._show_archive_listing(*json.loads(bytes(data)))
            except (ValueError, TypeError):
                self.archive_status.setText("Could not read the archive listing.")
        else:
            self._show_archive_member(Path(member[1]), data)

    def _show_archive_listing(self, entries, stamp, truncated):
        self._archive_stamp = stamp
        rows = []
        thumbnail_indices = []
        has_3d_scene = False
        for index, (name, kind, size, encrypted) in enumerate(entries):
            lower_name = name.lower()
            has_3d_scene |= (
                kind == "file" and "__macosx/" not in lower_name
                and lower_name.endswith(IMAGINY_ZIP_INNER_EXTENSIONS)
            )
            display_size = format_size(size) if kind == "file" and size >= 0 else kind.capitalize()
            member = (index, name, kind, size, encrypted)
            label = name or "(Unnamed entry)"
            tooltip = f"<qt>{html.escape(label)}<br>{display_size}</qt>"
            row = QTreeWidgetItem([label, display_size])
            row.setToolTip(0, tooltip)
            row.setData(0, Qt.ItemDataRole.UserRole, member)
            rows.append(row)

            icon_key = "link" if kind == "link or special file" else kind
            tile = QListWidgetItem(self.app.icons[icon_key], Path(name).name or label)
            tile.setToolTip(tooltip)
            tile.setData(Qt.ItemDataRole.UserRole, member)
            self.archive_grid.addItem(tile)
            if (len(thumbnail_indices) < 24 and kind == "file" and not encrypted
                    and 0 < size <= THUMBNAIL_MEMBER_LIMIT
                    and Path(lower_name).suffix in IMAGE_EXTENSIONS | ANIMATED_EXTENSIONS):
                thumbnail_indices.append(index)

        self.archive_entries.addTopLevelItems(rows)
        self.archive_view_btn.setVisible(bool(rows))
        self.archive_3d_btn.setVisible(
            has_3d_scene and self._active_path is not None and self._active_path.suffix.lower() == ".zip" and self.web_view is not None
        )
        count = f"{len(rows):,} {'entry' if len(rows) == 1 else 'entries'}"
        self._archive_summary = f"Showing the first {count}." if truncated else count
        if rows:
            self._archive_summary += "\nDouble-click a file to preview it."
        self.archive_status.setText(self._archive_summary)
        self._archive_thumbnail_indices = tuple(thumbnail_indices)
        state = self._workspace_preview
        if state.get("active_path") == str(self._active_path):
            if state.pop("archive_list", False) is True:
                self._toggle_archive_view()
            member = state.pop("archive_member", None)
            if isinstance(member, list) and len(member) == 2:
                index, name = member
                if type(index) is int and 0 <= index < len(entries) and entries[index][0] == name:
                    self._preview_archive_entry(rows[index].data(0, Qt.ItemDataRole.UserRole))
                    return
            if state.pop("archive_scene", False) is True and not self.archive_3d_btn.isHidden():
                self._preview_archive_3d()
                return
            self._schedule_workspace_view_restore()
        self._start_archive_thumbnails()

    def _toggle_archive_view(self):
        show_list = self.archive_entries.isHidden()
        self.archive_entries.setVisible(show_list)
        self.archive_grid.setVisible(not show_list)
        self.archive_view_btn.setText("Grid View" if show_list else "List View")

    def _start_archive_thumbnails(self):
        if self._archive_thumbnail_indices:
            self._start_archive_request(thumbnails=self._archive_thumbnail_indices)

    def _show_archive_thumbnails(self, output):
        try:
            thumbnails = json.loads(output)
        except ValueError:
            return
        for index, encoded in thumbnails.items():
            tile = self.archive_grid.item(int(index))
            if tile is None:
                continue
            buffer = QBuffer()
            buffer.setData(QByteArray.fromBase64(encoded.encode("ascii")))
            buffer.open(QIODevice.OpenModeFlag.ReadOnly)
            reader = QImageReader(buffer)
            reader.setAutoTransform(True)
            size = reader.size()
            if not size.isValid() or size.width() * size.height() > 64_000_000:
                continue
            max_size = self.archive_grid.iconSize() * 2
            if size.width() > max_size.width() or size.height() > max_size.height():
                reader.setScaledSize(size.scaled(max_size, Qt.AspectRatioMode.KeepAspectRatio))
            image = reader.read()
            if not image.isNull():
                tile.setIcon(QIcon(QPixmap.fromImage(image)))

    def _preview_archive_entry(self, member):
        self._exr_preview.cancel()
        index, name, kind, size, encrypted = member
        if kind != "file":
            self.archive_status.setText("Select a file entry to preview.")
        elif encrypted:
            self.archive_status.setText("This file is encrypted.")
        elif size > PREVIEW_LIMIT:
            self.archive_status.setText("This file exceeds the 16 MB preview limit.")
        else:
            self._archive_member = [index, name]
            self.archive_status.setText("Reading file preview…")
            self._start_archive_request(member)
            return
        if not self._archive_loading_thumbnails:
            self._cancel_archive_request()

    def _show_archive_member(self, path: Path, data: QByteArray):
        suffix = path.suffix.lower()
        if suffix == ".exr":
            self._exr_preview.load(path, 2400, lambda pixmap: self._finish_archive_exr(path, pixmap), data)
            return
        if suffix in IMAGE_EXTENSIONS or suffix in ANIMATED_EXTENSIONS:
            if not self._show_image(path, data):
                self.archive_status.setText("Could not read the image.")
                return
            page = self.PAGE_IMAGE
        elif suffix in PDF_EXTENSIONS and self.pdf_doc is not None:
            buffer = QBuffer()
            buffer.setData(data)
            buffer.open(QIODevice.OpenModeFlag.ReadOnly)
            self.pdf_doc.load(buffer)
            if self.pdf_doc.status() == QPdfDocument.Status.Error:
                self.pdf_doc.close()
                self.archive_status.setText("Could not read the PDF.")
                return
            self._archive_pdf_buffer = buffer
            self.meta_fields["Kind"].setText("PDF Document")
            page = self.PAGE_PDF
        else:
            raw = bytes(data.left(120_001))
            if suffix != ".bin" and b"\x00" in raw[:4096]:
                self.archive_status.setText("Inline preview is available for text, images and PDFs.")
                return
            errors = "replace" if suffix in TEXT_EXTENSIONS or path.name.lower() in TEXT_FILENAMES else "strict"
            try:
                readable = self._set_text_preview(path, raw, errors=errors)
            except UnicodeDecodeError:
                readable = False
            if not readable:
                self.archive_status.setText("Inline preview is available for text, images and PDFs.")
                return
            page = self.PAGE_TEXT

        if page == self.PAGE_IMAGE:
            self._set_exif_source(path, data)
        else:
            self._set_exif_source()
        self.name_label.setText(path.name)
        self.archive_back_btn.show()
        self._update_nav_buttons()
        self.archive_status.setText(self._archive_summary)
        if page != self.PAGE_TEXT:
            self.stack.setCurrentIndex(page)

    def _finish_archive_exr(self, path: Path, pixmap: QPixmap):
        if pixmap.isNull():
            self.archive_status.setText("Could not preview this OpenEXR image.")
            return
        self.name_label.setText(path.name)
        self.archive_back_btn.show()
        self._update_nav_buttons()
        self.archive_status.setText(self._archive_summary)
        self._finish_exr_preview(pixmap)

    def _preview_archive_3d(self):
        if self._active_path is None:
            return
        self._archive_member = None
        self._exr_preview.cancel()
        self._cancel_archive_request()
        self.archive_back_btn.show()
        self._update_nav_buttons()
        self.archive_status.setText(self._archive_summary)
        self.empty_icon.setPixmap(QPixmap())
        self._load_3d(self._active_path)

    def _show_archive_contents(self):
        self._archive_member = None
        self._clear_3d_scene()
        self.image_view.clear_media()
        self._set_exif_source()
        if self._archive_pdf_buffer is not None:
            self.pdf_doc.close()
            self._archive_pdf_buffer = None
        self._text_source = None
        self.md_bar.hide()
        self.html_bar.hide()
        self.code_bar.hide()
        self.archive_back_btn.hide()
        self._update_nav_buttons()
        if self._active_path is not None:
            self.name_label.setText(self._active_path.name)
        self.meta_fields["Kind"].setText("Archive")
        self.stack.setCurrentIndex(self.PAGE_ARCHIVE)
        view = self.archive_grid if self.archive_entries.isHidden() else self.archive_entries
        view.setFocus()
        self._start_archive_thumbnails()

    def _set_exif_source(self, path: Path | None = None, data: QByteArray | None = None):
        if path is None:
            self.exif_details.setPlainText("")
            self.exif_details.setVisible(False)
            return
        if data is not None:
            details = image_exif_text(path, bytes(data))
            self.exif_details.setPlainText(details)
            self.exif_details.setVisible(bool(details))
            return
        self.exif_details.setPlainText("")
        self.exif_details.setVisible(False)
        gen = self.generation
        self._offload.submit_single_task(
            lambda: self.generation,
            gen,
            "single_exif",
            lambda: {"ok": True, "details": image_exif_text(path, None)},
        )

    def _show_image(self, path: Path, data: QByteArray | None = None) -> bool:
        if data is None:
            self._show_loading_skeleton("image", f"Loading image…\n{path.name}", delay_ms=90)
            gen = self.generation
            self._offload.submit_single_image(
                gen_fn=lambda: self.generation,
                gen=gen,
                path=path,
                max_dim=2048,
            )
            return True
        try:
            buffer = QBuffer()
            buffer.setData(data)
            buffer.open(QIODevice.OpenModeFlag.ReadOnly)
            reader = QImageReader(buffer)
            reader.setAutoTransform(True)
            size = reader.size()
            if size.isValid() and (size.width() > 2048 or size.height() > 2048):
                reader.setScaledSize(size.scaled(2048, 2048, Qt.AspectRatioMode.KeepAspectRatio))
            image = reader.read()
            if image.isNull():
                return False
            self.image_view.show_pixmap(QPixmap.fromImage(image))
            if size.isValid():
                self.meta_fields["Kind"].setText(f"{path.suffix.lstrip('.').upper()} Image · {size.width()}×{size.height()}")
            return True
        except Exception:
            return False

    def _show_quick_look(self, path: Path) -> bool:
        if not path.is_file() and not (path.suffix.lower() in QUICK_LOOK_DOCUMENT_PACKAGES and path.is_dir()):
            return False
        if not self.quick_look_view.show_item(path):
            return False
        self.stack.setCurrentWidget(self.quick_look_view)
        return True

    def _set_markdown_mode(self, mode: str):
        if mode == self.markdown_mode:
            return
        self.markdown_mode = mode
        for key, btn in self._md_buttons.items():
            btn.setProperty("active", key == mode)
            btn.style().unpolish(btn)
            btn.style().polish(btn)
        self._refresh_segment_icons()
        if self._text_source is not None and self.stack.currentIndex() in (self.PAGE_TEXT, self.PAGE_CODE):
            self._render_current_text(preserve_scroll=False)

    def _ensure_html_preview(self) -> LocalHtmlPreviewWidget | None:
        if self.html_preview_widget is not None:
            return self.html_preview_widget
        if LocalHtmlPreviewWidget is None or not ChromiumBrowserWidget.is_available():
            return None
        self.html_preview_widget = LocalHtmlPreviewWidget(self.app, parent=self.browser_page)
        self.browser_layout.addWidget(self.html_preview_widget, 1)
        return self.html_preview_widget

    def _open_html_in_standalone_browser(self):
        target = self._html_preview_path or self._active_path
        if target is not None and target.is_file():
            self.app.open_web_browser_panel(file_path=target, focus_url=False)

    def _edit_active_file(self):
        if self._active_path is not None:
            self.app.edit_project_file(self._active_path)

    def _show_html_in_browser(self, path: Path):
        viewer = self._ensure_html_preview()
        if viewer is None:
            return
        self.code_bar.hide()
        self.md_bar.hide()
        self.html_bar.show()
        self.edit_in_ide_btn.show()
        self.meta_frame.setVisible(self._footer_visible)
        self._sync_pip_title()
        self.meta_fields["Kind"].setText("HTML Web Page · Chromium")
        viewer.open_file(path)
        self.stack.setCurrentIndex(self.PAGE_BROWSER)

    def _set_html_mode(self, mode: str):
        if mode == self.html_mode:
            return
        self.html_mode = mode
        for key, btn in self._html_buttons.items():
            btn.setProperty("active", key == mode)
            btn.style().unpolish(btn)
            btn.style().polish(btn)
        self._refresh_segment_icons()
        target = self._html_preview_path or self._active_path
        if target is None or target.suffix.lower() not in HTML_WEB_EXTENSIONS:
            return
        if mode == "web" and ChromiumBrowserWidget.is_available():
            self._show_html_in_browser(target)
        else:
            if self.html_preview_widget is not None:
                self.html_preview_widget.pause_media()
            self.html_bar.show()
            self._show_text(target)

    def _toggle_code_beautify(self):
        self.code_beautify = not self.code_beautify
        self.beautify_btn.setProperty("active", self.code_beautify)
        self.beautify_btn.style().unpolish(self.beautify_btn)
        self.beautify_btn.style().polish(self.beautify_btn)
        self._refresh_segment_icons()
        if self._text_source is not None and self.stack.currentIndex() in (self.PAGE_TEXT, self.PAGE_CODE):
            self._render_current_text(preserve_scroll=False)

    def _toggle_code_wrap(self):
        self.code_wrap = not self.code_wrap
        self.wrap_btn.setProperty("active", self.code_wrap)
        self.wrap_btn.style().unpolish(self.wrap_btn)
        self.wrap_btn.style().polish(self.wrap_btn)
        self._refresh_segment_icons()
        if self._text_source is not None and self.stack.currentIndex() == self.PAGE_CODE:
            path, _text = self._text_source
            is_prose = path.suffix.lower() in {".txt", ".log"}
            self.code_view.set_wrap(is_prose or self.code_wrap)
        elif self._text_source is not None and self.stack.currentIndex() == self.PAGE_TEXT:
            self._render_current_text(preserve_scroll=True)

    def _render_current_text(self, preserve_scroll: bool = False):
        if self._text_source is None:
            return
        path, text = self._text_source
        if text is None:
            gen = self.generation
            dark_mode = bool(self.app.dark_mode)
            colors = self.app.colors.copy()
            font_size = self.code_font_size

            def _bin_work():
                rendered, lang_label = _render_binary_preview_html(path, dark_mode, colors, font_size=font_size)
                return {"ok": True, "html": rendered, "lang_label": lang_label}

            self._offload.submit_single_task(lambda: self.generation, gen, "single_binary", _bin_work)
            return

        suffix = path.suffix.lower()
        is_md = suffix in {".md", ".markdown"}
        self.md_bar.setVisible(is_md)

        if is_md and self.markdown_mode == "preview":
            self.code_bar.hide()
            v_scroll = self.text_view.verticalScrollBar()
            h_scroll = self.text_view.horizontalScrollBar()
            v_ratio = (v_scroll.value() / v_scroll.maximum()) if (preserve_scroll and v_scroll.maximum() > 0) else 0.0
            h_val = h_scroll.value() if preserve_scroll else 0
            self.text_view.setLineWrapMode(QTextEdit.LineWrapMode.WidgetWidth)
            rendered = _render_markdown_preview_html(
                text, self.app.dark_mode, self.app.colors, font_size=self.code_font_size + 1
            )
            self.text_view.setHtml(rendered)
            if preserve_scroll and v_scroll.maximum() > 0:
                v_scroll.setValue(int(round(v_ratio * v_scroll.maximum())))
            else:
                v_scroll.setValue(0)
            h_scroll.setValue(h_val)
            line_count = text.count("\n") + 1
            self.meta_fields["Kind"].setText(f"Markdown · {line_count:,} {'line' if line_count == 1 else 'lines'}")
            self.stack.setCurrentIndex(self.PAGE_TEXT)
            return

        self.code_bar.show()
        lang_label = self.code_view.load_text(
            path,
            text,
            beautify=self.code_beautify,
            wrap=self.code_wrap,
            font_size=self.code_font_size,
            preserve_scroll=preserve_scroll,
        )
        if lang_label:
            self.meta_fields["Kind"].setText(lang_label)
        self.stack.setCurrentIndex(self.PAGE_CODE)

    def _step_code_font_size(self, delta: int):
        new_size = max(8, min(28, self.code_font_size + delta))
        if new_size == self.code_font_size:
            return
        self.code_font_size = new_size
        if self.stack.currentIndex() == self.PAGE_CODE:
            self.code_view.set_font_size(self.code_font_size)
        elif self._text_source is not None and self.stack.currentIndex() == self.PAGE_TEXT:
            self._render_current_text(preserve_scroll=True)

    def _show_text(self, path: Path) -> bool:
        """Instant fast path (<2 ms) via chunk-streaming QPlainTextEdit (no subprocess or HTML table)."""
        suffix = path.suffix.lower()
        is_md = suffix in {".md", ".markdown"}
        if is_md and self.markdown_mode == "preview":
            try:
                with path.open("rb") as handle:
                    raw = handle.read(120_001)
                if b"\x00" in raw[:4096]:
                    return False
                shown = self._set_text_preview(path, raw)
                self.edit_in_ide_btn.setVisible(shown)
                return shown
            except OSError:
                return False

        ok, loaded_text, lang_label = self.code_view.load_file(
            path,
            beautify=self.code_beautify,
            wrap=self.code_wrap,
            font_size=self.code_font_size,
        )
        if not ok:
            return False
        self._text_source = (path, loaded_text)
        self.md_bar.setVisible(is_md)
        self.code_bar.show()
        self.edit_in_ide_btn.show()
        if lang_label:
            self.meta_fields["Kind"].setText(lang_label)
        self.stack.setCurrentIndex(self.PAGE_CODE)
        self._request_native_thumbnail(path, metadata_only=True)
        return True

    def _set_text_preview(self, path: Path, raw: bytes, errors: str = "replace") -> bool:
        truncated = len(raw) > 120_000
        if path.suffix.lower() == ".bin":
            text = _decode_bin_text(raw[:120_000], truncated)
            if text is None:
                return False
        else:
            text, _ = codecs.utf_8_decode(raw[:120_000], errors, not truncated)
        if truncated:
            text += "\n\n… (preview truncated at 120 KB)"
        self._text_source = (path, text)
        self._render_current_text(preserve_scroll=False)
        return True

    def _show_binary(self, path: Path):
        self._text_source = (path, None)
        self._show_loading_skeleton("text", f"Inspecting binary…\n{path.name}", delay_ms=90)
        self._render_current_text(preserve_scroll=False)

    def _show_extensionless_file(self, path: Path, mode: str):
        if mode == "binary":
            self._show_binary(path)
            return

        self._show_loading_skeleton("text", f"Inspecting file…\n{path.name}", delay_ms=90)
        gen = self.generation

        def _read_sample():
            with path.open("rb") as handle:
                raw = handle.read(120_001)
            truncated = len(raw) > 120_000
            text = _decode_bin_text(raw[:120_000], truncated, force=(mode == "text"))
            if text is not None and truncated:
                text += "\n\n… (preview truncated at 120 KB)"
            has_bom = raw.startswith((codecs.BOM_UTF8, codecs.BOM_UTF16_LE, codecs.BOM_UTF16_BE))
            stream = mode == "auto" and truncated and not has_bom
            is_binary = mode != "auto" or (text is None and _is_binary_executable_or_lowlevel(path))
            return {"ok": True, "text": text, "stream": stream, "is_binary": is_binary}

        self._offload.submit_single_task(lambda: self.generation, gen, "extensionless", _read_sample)

    def _try_sniff_text(self, path: Path) -> bool:
        try:
            if path.stat().st_size > 2_000_000:
                return False
            with path.open("rb") as handle:
                sample = handle.read(2048)
            if not sample or b"\x00" in sample:
                return False
            sample.decode("utf-8")
            return self._show_text(path)
        except (OSError, UnicodeDecodeError):
            return False

    def _show_folder(self, path: Path, item=None):
        """Scan immediate children of a folder on a background thread (delayed skeleton only if >90 ms)."""
        self._show_loading_skeleton("folder", f"Reading folder…\n{path.name}", delay_ms=90)
        gen = self.generation

        def _scan():
            folders = 0
            files = 0
            error_msg = ""
            entries: list[tuple[int, int, str, Path, bool, int]] = []
            try:
                with os.scandir(path) as it:
                    for entry in it:
                        if entry.name.startswith("."):
                            continue
                        child_path = path / entry.name
                        try:
                            est = entry.stat(follow_symlinks=False)
                            is_dir = stat.S_ISDIR(est.st_mode)
                            size_b = 0 if is_dir else int(est.st_size)
                            if is_dir:
                                folders += 1
                                priority = 2
                            else:
                                files += 1
                                suffix = child_path.suffix.lower()
                                is_visual = (
                                    suffix in IMAGE_EXTENSIONS
                                    or suffix in ANIMATED_EXTENSIONS
                                    or suffix in VIDEO_EXTENSIONS
                                    or suffix in AUDIO_EXTENSIONS
                                    or suffix in PDF_EXTENSIONS
                                    or suffix in IMAGINY_3D_EXTENSIONS
                                )
                                priority = 0 if is_visual else 1
                        except OSError:
                            files += 1
                            is_dir = False
                            size_b = -1
                            priority = 1
                        if len(entries) < 4000:
                            entries.append((priority, -size_b, entry.name.casefold(), child_path, is_dir, size_b))
            except OSError as exc:
                error_msg = exc.strerror or str(exc)
            entries.sort(key=lambda row: (row[0], row[1], row[2]))
            return {
                "ok": True,
                "folders": folders,
                "files": files,
                "error": error_msg,
                "entries": [(row[3], row[4], row[5]) for row in entries],
            }

        self._offload.submit_single_task(lambda: self.generation, gen, "scan_folder", _scan)

    def _show_folder_hierarchy(self, path: Path, item=None):
        """Display a left-aligned expandable folder hierarchy panel when a folder only contains subfolders."""
        panel = self.folder_tree_panel
        panel.show()
        target_folder = panel.load_root(path, item)
        saved = self._workspace_preview.pop("hierarchy", None)
        if isinstance(saved, list) and len(saved) == 4:
            target, is_dir, expanded, scroll = saved
            target = self._existing_workspace_path(target)
            panel._suppress_selection = True
            try:
                if isinstance(expanded, list):
                    panel.tree.collapseAll()
                    for value in sorted(value for value in expanded if isinstance(value, str)):
                        panel._expand_to_path(Path(value), expand_target=True)
                if target is not None and panel.select_path(target):
                    if target_folder is not None and target_folder != target:
                        self._preview_back_stack.append({"kind": "hierarchy", "path": target_folder, "is_dir": True})
                    mode = self._workspace_preview.get("mode")
                    self._on_hierarchy_select(
                        target, bool(is_dir), preview_mode=mode if mode in ("text", "binary") else "auto"
                    )
                    if type(scroll) is int:
                        panel.tree.doItemsLayout()
                        panel.tree.verticalScrollBar().setValue(scroll)
                    self._schedule_workspace_view_restore()
                    return
            finally:
                panel._suppress_selection = False
        if target_folder is not None:
            self._hierarchy_state = (target_folder, True)
            self.stack.show()
            self._ensure_hierarchy_split_sizes()
            self._preview_hierarchy_folder(target_folder)
        else:
            self._hierarchy_state = None
            self.stack.hide()

    def _on_hierarchy_select(self, path: Path, is_dir: bool, *, preview_mode: str = "auto"):
        if not self._restoring_nav and self._hierarchy_state is not None:
            prev_path, prev_is_dir = self._hierarchy_state
            if prev_path != path or prev_is_dir != is_dir:
                self._preview_back_stack.append({"kind": "hierarchy", "path": prev_path, "is_dir": prev_is_dir})
                self._preview_forward_stack.clear()
        self._hierarchy_state = (path, is_dir)
        self._update_nav_buttons()
        if is_dir and path.suffix.lower() not in QUICK_LOOK_DOCUMENT_PACKAGES:
            self._preview_hierarchy_folder(path)
            return
        self._reset_preview_stage()
        self.stack.show()
        self._ensure_hierarchy_split_sizes()
        self._active_path = path
        self.generation += 1
        self.open_external_btn.setEnabled(True)
        kind = self._update_metadata_for(path, None)
        self._render_file_in_stack(path, kind, preview_mode=preview_mode)

    def _preview_hierarchy_folder(self, folder_path: Path):
        self._reset_preview_stage()
        self._active_path = folder_path
        self.generation += 1
        self.open_external_btn.setEnabled(True)

        dirs, files, direct_bytes, err = self.folder_tree_panel._scan_dir(folder_path)
        n_dirs = len(dirs)
        n_files = len(files)
        total = n_dirs + n_files

        self._update_metadata_for(folder_path, None)
        self.meta_fields["Kind"].setText(
            f"Folder · {total:,} {'item' if total == 1 else 'items'} ({n_dirs:,} folders, {n_files:,} files)"
            if not err else "Folder"
        )
        if self.meta_fields["Size"].text() == "—" and n_dirs == 0 and n_files > 0:
            self.meta_fields["Size"].setText(format_size(direct_bytes))

        if err:
            if self.stack.isVisible():
                self.empty_icon.setPixmap(QPixmap())
                self.empty_label.setText(f"Cannot read folder\n{err}")
                self.stack.setCurrentIndex(self.PAGE_EMPTY)
            return

        if n_files == 1:
            only_file = files[0][0]
            self.stack.show()
            self._ensure_hierarchy_split_sizes()
            self._active_path = only_file
            kind = self._update_metadata_for(only_file, None)
            self._render_file_in_stack(only_file, kind)
            return

        if n_files > 1:
            self.stack.show()
            self._ensure_hierarchy_split_sizes()
            self._apply_grid_entries([(file_path, None) for file_path, _ in files])
            return

        # Folder contains only subfolders (or is empty): drill into first descendant with files if available
        if n_dirs > 0:
            nested = self.folder_tree_panel.find_first_descendant_with_files(folder_path)
            if nested is not None:
                _nd, nested_files, _nb, nested_err = self.folder_tree_panel._scan_dir(nested)
                if not nested_err and nested_files:
                    self.stack.show()
                    self._ensure_hierarchy_split_sizes()
                    if len(nested_files) == 1:
                        only_file = nested_files[0][0]
                        self._active_path = only_file
                        kind = self._update_metadata_for(only_file, None)
                        self._render_file_in_stack(only_file, kind)
                    else:
                        self._apply_grid_entries([(file_path, None) for file_path, _ in nested_files])
                    return

        if self.stack.isVisible():
            self.empty_icon.setPixmap(QPixmap())
            self.empty_label.setText("No files in this folder" if n_dirs > 0 else "This folder is empty")
            self.stack.setCurrentIndex(self.PAGE_EMPTY)

    def _on_hierarchy_open_folder(self, folder_path: Path):
        self.app.navigate(folder_path)

    def _show_media(self, path: Path, is_audio: bool):
        if self.media_player is None:
            return
        self.media_slider.setRange(0, 0)
        self.media_time.setText("0:00")
        self._pending_media_tracks = None
        self._hide_media_tracks_bar()
        if self.audio_output is not None:
            self.audio_output.setMuted(False)
            self.mute_btn.setText("🔊")
        if is_audio:
            self.video_widget.hide()
            self.audio_banner.setText(f"🎵  {path.name}")
            self.audio_banner.show()
        else:
            self.audio_banner.hide()
            self.video_widget.show()
        source = QUrl.fromLocalFile(str(path))
        state = self._workspace_preview
        saved = state.get("media") if isinstance(state, dict) else None
        if not isinstance(saved, dict) or (
            saved.get("path") not in (None, str(path), source.toLocalFile())
            and state.get("active_path") != str(path)
        ):
            saved = None
        self._pending_media_restore = None
        if isinstance(saved, dict):
            muted = saved.get("muted") is True
            self.audio_output.setMuted(muted)
            self.mute_btn.setText("🔇" if muted else "🔊")
            self._pending_media_tracks = (
                str(path),
                {
                    "video_track": saved.get("video_track"),
                    "audio_track": saved.get("audio_track"),
                    "subtitle_track": saved.get("subtitle_track"),
                },
            )
            position = saved.get("position")
            self._pending_media_restore = {
                "path": str(path),
                "position": position if type(position) is int and position > 0 else 0,
                "playing": saved.get("playing") is True,
                "attempts": 0,
            }
        self.media_player.setSource(source)
        self.stack.setCurrentIndex(self.PAGE_MEDIA)
        self._sync_media_tracks()
        if self._pending_media_restore is None:
            self.media_player.play()
        elif self._pending_media_restore["playing"] and self._pending_media_restore["position"] <= 0:
            self.media_player.play()
            self._pending_media_restore = None
        else:
            QTimer.singleShot(0, self._apply_pending_media_restore)

    def _hide_media_tracks_bar(self):
        if self.media_tracks_bar is not None:
            self.media_tracks_bar.hide()
        for btn in (self.video_track_btn, self.audio_track_btn, self.subtitle_track_btn):
            if btn is not None:
                btn.hide()

    def _on_media_status_changed(self, status):
        if QMediaPlayer is None:
            return
        if status in (
            QMediaPlayer.MediaStatus.LoadedMedia,
            QMediaPlayer.MediaStatus.BufferedMedia,
        ):
            self._apply_pending_media_restore()
            self._sync_media_tracks()
        elif status in (
            QMediaPlayer.MediaStatus.NoMedia,
            QMediaPlayer.MediaStatus.InvalidMedia,
        ):
            self._sync_media_tracks()

    def _apply_pending_media_restore(self):
        pending = self._pending_media_restore
        if not pending or self.media_player is None:
            return
        src = self.media_player.source().toLocalFile()
        want = pending.get("path") or ""
        if not src:
            attempts = int(pending.get("attempts") or 0)
            if attempts < 25:
                pending["attempts"] = attempts + 1
                QTimer.singleShot(80, self._apply_pending_media_restore)
            return
        if want and src != want and str(Path(src)) != str(Path(want)):
            return
        duration = int(self.media_player.duration() or 0)
        pos = pending.get("position") or 0
        if pos > 0 and duration <= 0:
            attempts = int(pending.get("attempts") or 0)
            if attempts < 25:
                pending["attempts"] = attempts + 1
                QTimer.singleShot(80, self._apply_pending_media_restore)
            return
        if pos > 0:
            self.media_player.setPosition(min(pos, duration) if duration > 0 else pos)
        if pending.get("playing") is True:
            self.media_player.play()
        elif self.media_player.playbackState() == QMediaPlayer.PlaybackState.PlayingState:
            self.media_player.pause()
        self._pending_media_restore = None

    def _sync_media_tracks(self, *_args):
        if self.media_player is None or self.media_tracks_bar is None:
            return
        player = self.media_player
        v_tracks = player.videoTracks()
        a_tracks = player.audioTracks()
        s_tracks = player.subtitleTracks()

        if self._pending_media_tracks is not None and (v_tracks or a_tracks or s_tracks):
            saved_path, saved_tracks = self._pending_media_tracks
            if player.source().toLocalFile() == saved_path:
                self._pending_media_tracks = None
                vt = saved_tracks.get("video_track")
                if type(vt) is int and 0 <= vt < len(v_tracks) and vt != player.activeVideoTrack():
                    _select_media_track(player, "video", vt)
                at = saved_tracks.get("audio_track")
                if type(at) is int and 0 <= at < len(a_tracks) and at != player.activeAudioTrack():
                    _select_media_track(player, "audio", at)
                st = saved_tracks.get("subtitle_track")
                if type(st) is int and -1 <= st < len(s_tracks) and st != player.activeSubtitleTrack():
                    _select_media_track(player, "subtitle", st)

        show_video = len(v_tracks) > 1
        show_audio = len(a_tracks) > 1
        show_sub = len(s_tracks) >= 1

        if self.video_track_btn is not None:
            self.video_track_btn.setVisible(show_video)
            if show_video:
                labels = _format_media_track_labels("video", v_tracks)
                active = player.activeVideoTrack()
                active_label = labels[active] if 0 <= active < len(labels) else labels[0]
                self.video_track_btn.setText(f"🎬 {_compact_track_text(active_label)} ▾")
                self.video_track_btn.setToolTip(f"Video track ({len(v_tracks)}): {active_label}")

        if self.audio_track_btn is not None:
            self.audio_track_btn.setVisible(show_audio)
            if show_audio:
                labels = _format_media_track_labels("audio", a_tracks)
                active = player.activeAudioTrack()
                active_label = labels[active] if 0 <= active < len(labels) else labels[0]
                self.audio_track_btn.setText(f"🎧 {_compact_track_text(active_label)} ▾")
                self.audio_track_btn.setToolTip(f"Audio track ({len(a_tracks)}): {active_label}")

        if self.subtitle_track_btn is not None:
            self.subtitle_track_btn.setVisible(show_sub)
            if show_sub:
                labels = _format_media_track_labels("subtitle", s_tracks)
                active = player.activeSubtitleTrack()
                active_label = labels[active] if 0 <= active < len(labels) else "Off"
                self.subtitle_track_btn.setText(f"💬 {_compact_track_text(active_label)} ▾")
                self.subtitle_track_btn.setToolTip(f"Subtitles ({len(s_tracks)}): {active_label}")

        self.media_tracks_bar.setVisible(show_video or show_audio or show_sub)

    def _open_media_track_menu(self, kind: str):
        if self.media_player is None:
            return
        btn = {
            "video": self.video_track_btn,
            "audio": self.audio_track_btn,
            "subtitle": self.subtitle_track_btn,
        }.get(kind)
        if btn is None:
            return
        menu = _build_media_tracks_menu(self, self.media_player, kind=kind, on_selected=self._sync_media_tracks)
        if not menu.isEmpty():
            menu.exec(btn.mapToGlobal(QPoint(0, btn.height())))

    def _toggle_media_playback(self):
        if self.media_player is None:
            return
        if self.media_player.playbackState() == QMediaPlayer.PlaybackState.PlayingState:
            self.media_player.pause()
        else:
            self.media_player.play()

    def _toggle_media_mute(self):
        if self.audio_output is None:
            return
        muted = not self.audio_output.isMuted()
        self.audio_output.setMuted(muted)
        self.mute_btn.setText("🔇" if muted else "🔊")

    def _on_media_duration(self, duration_ms):
        self.media_slider.setRange(0, duration_ms)
        if duration_ms > 0:
            self._apply_pending_media_restore()

    def _on_media_position(self, pos_ms):
        if not self.media_slider.isSliderDown():
            self.media_slider.setValue(pos_ms)
        secs = pos_ms // 1000
        self.media_time.setText(f"{secs // 60}:{secs % 60:02d}")

    def _on_media_state(self, state):
        playing = state == QMediaPlayer.PlaybackState.PlayingState
        self.play_btn.setText("Pause" if playing else "Play")

    def _run_pending_heavy_load(self):
        pending = self._pending_heavy
        self._pending_heavy = None
        if pending is None:
            return
        kind, path, gen = pending
        if gen != self.generation or path != self._active_path:
            return
        if kind == "pdf":
            self._load_pdf(path)
        elif kind == "3d":
            self._load_3d(path)
        elif kind == "exr":
            self._exr_preview.load(path, 2400, self._finish_exr_preview)

    def _finish_exr_preview(self, pixmap: QPixmap):
        if pixmap.isNull():
            self.empty_label.setText("Could not preview this OpenEXR image.")
            return
        self.meta_fields["Kind"].setText("OpenEXR Image")
        self.image_view.show_pixmap(pixmap)
        self.stack.setCurrentIndex(self.PAGE_IMAGE)

    def _load_pdf(self, path: Path):
        if self.pdf_doc is None or self.pdf_view is None:
            return
        self.pdf_doc.load(str(path))
        if self.pdf_doc.status() == QPdfDocument.Status.Error and self._show_quick_look(path):
            self.pdf_doc.close()
            return
        pages = self.pdf_doc.pageCount()
        if pages > 0:
            self.meta_fields["Kind"].setText(f"PDF Document · {pages} {'page' if pages == 1 else 'pages'}")
        self.stack.setCurrentIndex(self.PAGE_PDF)

    def _load_3d(self, path: Path):
        if self.web_view is None:
            return
        self._want_native_pixmap = False
        url = self._3d_host.ensure_single_url(path)
        if not url:
            self.empty_label.setText(f"3D preview unavailable\n{self._3d_host.error}")
            self.stack.setCurrentIndex(self.PAGE_EMPTY)
            return
        self.stack.setCurrentIndex(self.PAGE_3D)
        if self._3d_loaded_url != url:
            self._3d_loaded_url = url
            self._3d_page_ready = False
            self._3d_pending_reload = False
            self.web_view.setUrl(QUrl(url))
        elif self._3d_page_ready:
            self._3d_pending_reload = False
            gen = self.generation

            def _on_push_result(ok):
                if ok or gen != self.generation or self.web_view is None:
                    return
                if self.stack.currentIndex() == self.PAGE_3D and self._3d_loaded_url == url:
                    self._3d_page_ready = False
                    self._3d_pending_reload = False
                    self.web_view.setUrl(QUrl(url))

            self.web_view.page().runJavaScript(
                "(function(){ if (typeof window.__imaginyLoadCurrentFile === 'function') { window.__imaginyLoadCurrentFile(); return true; } return false; })()",
                _on_push_result,
            )
        else:
            self._3d_pending_reload = True

    def _on_3d_load_finished(self, ok):
        if not ok or self.web_view is None:
            self._3d_loaded_url = None
            self._3d_page_ready = False
            self._3d_pending_reload = False
            return
        self._3d_page_ready = True
        js = "var tb = document.querySelector('.toolbar'); if (tb) tb.style.display = 'none';"
        if self._3d_pending_reload and self.stack.currentIndex() == self.PAGE_3D:
            self._3d_pending_reload = False
            js += " if (typeof window.__imaginyLoadCurrentFile === 'function') { window.__imaginyLoadCurrentFile(); }"
        self.web_view.page().runJavaScript(js)

    def _request_native_thumbnail(self, path: Path, metadata_only: bool = False):
        self._want_native_pixmap = not metadata_only
        if self.app.next_native_event is not None:
            self.app.request_inspector_thumbnail(os.fsencode(path), self.generation)

    def handle_native_thumbnail(self, event):
        if event.get("generation") != self.generation or self._active_path is None:
            return
        if kind := event.get("kind"):
            cur = self.meta_fields["Kind"].text()
            if "·" not in cur:
                self.meta_fields["Kind"].setText(kind)
        if "bytes" in event:
            self.meta_fields["Size"].setText(format_size(event["bytes"]))
        if "created" in event:
            self.meta_fields["Created"].setText(_fmt_date(event["created"]))
        if getattr(self, "_want_native_pixmap", False) and (png := event.get("png")):
            pixmap = QPixmap()
            if pixmap.loadFromData(base64.b64decode(png), "PNG"):
                self.image_view.show_pixmap(pixmap)
                self.stack.setCurrentIndex(self.PAGE_IMAGE)

    def open_externally(self):
        target = self._active_path or self.current_path
        if target is not None and target.exists():
            if sys.platform == "darwin":
                command = ["/usr/bin/open"]
                if target.suffix.lower() == ".blend1":
                    command.extend(["-b", "org.blenderfoundation.blender"])
                command.append(str(target))
                subprocess.Popen(
                    command,
                    stdout=subprocess.DEVNULL,
                    stderr=subprocess.DEVNULL,
                )
            else:
                _platform_open_path(target)

    def close(self):
        self._heavy_timer.stop()
        self._skeleton_delay_timer.stop()
        self._exr_preview.cancel()
        self.quick_look_view.clear_item()
        self._clear_archive()
        self.stop_media()
        self.grid_view.shutdown()
        self._offload.shutdown()
        self.folder_tree_panel.clear_tree()
        if self.html_preview_widget is not None:
            self.html_preview_widget.cleanup()
            self.html_preview_widget = None
        self._3d_host.stop()
