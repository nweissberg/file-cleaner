"""Compact volume storage indicator for the top of the main window."""

from dataclasses import dataclass
import os
from pathlib import Path

try:
    from PySide6.QtCore import QSize, Qt
    from PySide6.QtGui import QColor, QPainter, QPainterPath
    from PySide6.QtWidgets import (
        QFrame,
        QHBoxLayout,
        QLabel,
        QMenu,
        QToolButton,
        QVBoxLayout,
        QWidget,
    )
    from ui_widgets import make_ui_icon
except ImportError:
    QSize = Qt = QColor = QPainter = QPainterPath = None
    QFrame = QHBoxLayout = QLabel = QMenu = QToolButton = QVBoxLayout = QWidget = object
    make_ui_icon = None


DATA_VOLUME = Path("/System/Volumes/Data")


@dataclass(frozen=True)
class Volume:
    root: Path
    device: int
    startup: bool
    total: int
    available: int

    @property
    def name(self):
        return "Startup disk" if self.startup else self.root.name or str(self.root)

    @property
    def used(self):
        return max(0, self.total - self.available)

    @property
    def used_percent(self):
        return (self.used / self.total * 100.0) if self.total else 0.0


def volume_for(path):
    path = Path(path).resolve(strict=True)
    root_device = Path("/").stat().st_dev
    device = path.stat().st_dev
    data_exists = DATA_VOLUME.is_mount()
    startup = device == root_device or (data_exists and device == DATA_VOLUME.stat().st_dev)
    if startup:
        path = DATA_VOLUME if data_exists else Path("/")
    else:
        while path != path.parent and path.parent.stat().st_dev == device:
            path = path.parent
    info = os.statvfs(path)
    block = info.f_frsize or info.f_bsize
    total = block * info.f_blocks
    available = min(total, max(0, block * info.f_bavail))
    return Volume(path, path.stat().st_dev, startup, total, available)


def format_size(amount):
    if amount < 1000:
        return f"{amount} B"
    value = float(amount)
    unit = "KB"
    for unit in ("KB", "MB", "GB", "TB", "PB"):
        value /= 1000.0
        if value < 1000.0:
            break
    return f"{value:.1f} {unit}"


class _StorageTrack(QWidget):
    """Rounded horizontal usage bar."""

    BAR_HEIGHT = 7

    def __init__(self, parent=None):
        super().__init__(parent)
        self.setFixedHeight(self.BAR_HEIGHT)
        self._fraction = 0.0
        self._track_color = QColor("#E1E2E7")
        self._fill_color = QColor("#3C83DC")

    def set_state(self, fraction: float, track_color: str, fill_color: str):
        self._fraction = max(0.0, min(1.0, fraction))
        self._track_color = QColor(track_color)
        self._fill_color = QColor(fill_color)
        self.update()

    def paintEvent(self, _event):
        painter = QPainter(self)
        painter.setRenderHint(QPainter.RenderHint.Antialiasing)
        rect = self.rect()
        radius = rect.height() / 2.0

        track_path = QPainterPath()
        track_path.addRoundedRect(rect.x(), rect.y(), rect.width(), rect.height(), radius, radius)
        painter.fillPath(track_path, self._track_color)

        if self._fraction > 0.0 and rect.width() > 1:
            used_w = max(rect.height(), round(rect.width() * self._fraction))
            fill_path = QPainterPath()
            fill_path.addRoundedRect(rect.x(), rect.y(), min(rect.width(), used_w), rect.height(), radius, radius)
            painter.fillPath(fill_path, self._fill_color)


class StorageBar(QFrame):
    """Slim inline storage bar displayed at the top of the main window."""

    def __init__(self, parent, app):
        super().__init__(parent)
        self.setObjectName("StorageBar")
        self.app = app
        self.volume = None

        layout = QVBoxLayout(self)
        layout.setContentsMargins(12, 8, 12, 8)
        layout.setSpacing(6)

        row = QHBoxLayout()
        row.setContentsMargins(0, 0, 0, 0)
        row.setSpacing(8)

        self.menu_btn = QToolButton(self)
        self.menu_btn.setObjectName("StorageMenuBtn")
        self.menu_btn.setFixedSize(22, 22)
        self.menu_btn.setIconSize(QSize(14, 14))
        self.menu_btn.setCursor(Qt.CursorShape.PointingHandCursor)
        self.menu_btn.setAutoRaise(True)
        self.menu_btn.setToolTip("Find duplicate files — right-click for large files and cache cleaning")
        self.menu_btn.setAccessibleName("Find duplicate files")
        self.menu_btn.clicked.connect(self._find_duplicates)
        self.menu_btn.setContextMenuPolicy(Qt.ContextMenuPolicy.CustomContextMenu)
        self.menu_btn.customContextMenuRequested.connect(self._open_menu)

        self.summary = QLabel("Reading storage…", self)
        self.summary.setObjectName("StorageSummary")
        self.detail = QLabel("", self)
        self.detail.setObjectName("StorageDetail")
        self.detail.setAlignment(Qt.AlignmentFlag.AlignRight | Qt.AlignmentFlag.AlignVCenter)
        row.addWidget(self.menu_btn, 0, Qt.AlignmentFlag.AlignVCenter)
        row.addWidget(self.summary, 1)
        row.addWidget(self.detail, 0)
        layout.addLayout(row)

        self.track = _StorageTrack(self)
        layout.addWidget(self.track)
        self.apply_theme()

    def _find_duplicates(self) -> None:
        self.app.find_duplicates(self.app.path)

    def _open_menu(self, pos=None):
        menu = QMenu(self.menu_btn)
        dup = menu.addAction("Find Duplicate Files…")
        dup.triggered.connect(self._find_duplicates)
        large = menu.addAction("Find Large Files…")
        large.triggered.connect(lambda: self.app.open_large_files())
        cache = menu.addAction("Clear Cache & Temporary Memory…")
        cache.triggered.connect(lambda: self.app.open_cache_cleaner())
        menu.addSeparator()
        refresh = menu.addAction("Refresh Disk Space")
        refresh.triggered.connect(lambda: self.update_path(self.app.path))
        customize = getattr(self.app, "_customize_sidebar_icon", None)
        if callable(customize):
            menu.addSeparator()
            menu.addAction(
                "Customize Icon & Color…",
                lambda: customize("toolbar:storage", "Storage tools", "wand", None),
            )
        origin = pos if pos is not None else self.menu_btn.rect().bottomLeft()
        menu.exec(self.menu_btn.mapToGlobal(origin))
        menu.deleteLater()

    def apply_theme(self):
        apply_icon = getattr(self.app, "_apply_storage_tool_icon", None)
        if callable(apply_icon):
            apply_icon()
        elif make_ui_icon is not None:
            icon_color = self.app.colors.get("muted") or self.app.colors.get("text", "#8A94A6")
            self.menu_btn.setIcon(make_ui_icon("wand", icon_color, 14))
        self._update_track()

    def update_path(self, path):
        if path is None:
            return
        try:
            self.volume = volume_for(path)
        except OSError:
            self.volume = None
            self.summary.setText("Storage unavailable")
            self.detail.setText("")
            self._update_track()
            return

        vol = self.volume
        pct = vol.used_percent
        self.summary.setText(f"{vol.name}  ·  {format_size(vol.used)} used of {format_size(vol.total)}")
        self.detail.setText(f"{format_size(vol.available)} available ({pct:.0f}% used)")
        self._update_track()

    def _update_track(self):
        c = self.app.colors
        if self.volume is None or not self.volume.total:
            self.track.set_state(0.0, c["line"], c["icon"])
            return
        pct = self.volume.used_percent
        if pct >= 90.0:
            fill = "#E05A5A"
        elif pct >= 80.0:
            fill = "#E6A23C"
        else:
            fill = c["icon"]
        self.track.set_state(self.volume.used / self.volume.total, c["line"], fill)
