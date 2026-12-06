"""File Cleaner's read-only macOS storage browser with PySide6 & Liquid Glass."""

import base64
import ctypes
from dataclasses import replace
from datetime import datetime
import hashlib
import json
import math
from operator import attrgetter
import os
from pathlib import Path
from queue import Empty, SimpleQueue
import shlex
import shutil
import signal
import stat
import subprocess
import sys
from threading import Event, Thread
from time import time

from PySide6.QtCore import (
    QByteArray,
    QEasingCurve,
    QEvent,
    QFile,
    QFileInfo,
    QItemSelectionModel,
    QMimeData,
    QPoint,
    QPointF,
    QRectF,
    QSize,
    Qt,
    QTimer,
    QUrl,
    QVariantAnimation,
)
from PySide6.QtGui import (
    QAction,
    QColor,
    QCursor,
    QDrag,
    QFont,
    QIcon,
    QKeySequence,
    QPainter,
    QPainterPath,
    QPen,
    QPixmap,
    QPolygonF,
    QShortcut,
    QWindow,
)
from PySide6.QtWidgets import (
    QAbstractItemView,
    QApplication,
    QColorDialog,
    QComboBox,
    QDialog,
    QFileDialog,
    QFileIconProvider,
    QFrame,
    QGridLayout,
    QHBoxLayout,
    QHeaderView,
    QInputDialog,
    QLabel,
    QLineEdit,
    QMainWindow,
    QMenu,
    QMessageBox,
    QProgressBar,
    QProgressDialog,
    QPushButton,
    QScrollArea,
    QSizePolicy,
    QSpinBox,
    QSplitter,
    QSplitterHandle,
    QTreeWidget,
    QTreeWidgetItem,
    QVBoxLayout,
    QWidget,
)

from ai_chat import AIChatPanel, AgentProfileDialog
from archive_preview import ARCHIVE_SUFFIXES, extract_archive
from cache_cleaner import CacheCleanerDialog
from duplicates import DuplicatesDialog
from large_files import LargeFilesDialog
from recent_files import RecentFilesWidget
from file_tabs import FileBrowserTab, FileTabStrip, FileTabVisual
from floating_pip import FloatingFileTabView, FloatingPiPWindow
from folder_access import FolderAccess
from notification_center import (
    NotificationAction,
    NotificationBellButton,
    NotificationCenterManager,
)
from pin_gate import unlock_at_launch, verify_pin
from project_editor import Project, ProjectEditor, ProjectSetup, decode_source, read_source
from terminal_panel import TerminalDrawerPanel
from web_browser import BrowserPanel, ChromiumBrowserWidget
try:
    from imaginy_print_bot import ImaginyPrintBotController
except ImportError:
    ImaginyPrintBotController = None
from ui_widgets import (
    CollapsibleFilterInput,
    ResponsiveButton,
    SplitResizeSplitter,
    make_ui_icon,
    natural_name,
    start_file_drag,
)
from preview_panel import PreviewPanel, file_kind
from preview_renderers import LINK_SHORTCUT_EXTENSIONS, QUICK_LOOK_DOCUMENT_PACKAGES, _is_readable_text_file
from scan_cache import (
    APP_ID,
    MAX_GRID_MAX_SIMULTANEOUS,
    MAX_PREVIEW_MEMORY_LIMIT_MB,
    MAX_REFRESH_MINUTES,
    MIN_GRID_MAX_SIMULTANEOUS,
    MIN_PREVIEW_MEMORY_LIMIT_MB,
    grid_preview_settings,
    preview_memory_limit_mb,
    read_json,
    refresh_minutes,
    write_json,
)
from scanner import CALCULATING, Listing, Measured, Scan, Scanner, Size
from storage import StorageBar
from browser_mcp_bridge import BrowserMCPBridgeServer, configure_qtwebengine_remote_debugging
from platform_utils import (
    open_in_terminal as _platform_open_in_terminal,
    open_path as _platform_open_path,
    open_url as _platform_open_url,
    reveal_in_file_manager as _platform_reveal_in_file_manager,
)

_CDP_PORT = 0


LIGHT = {
    "window": "#F5F5F7",
    "surface": "#FFFFFF",
    "alternate": "#F7F8FA",
    "line": "#E1E2E7",
    "heading": "#F2F2F5",
    "text": "#1D1D1F",
    "muted": "#515563",
    "quiet": "#6E7280",
    "accent": "#2164CC",
    "accent_hover": "#1A54B0",
    "highlight": "rgba(33, 100, 204, 0.16)",
    "sidebar_hover": "rgba(0, 0, 0, 0.06)",
    "sidebar_active": "rgba(33, 100, 204, 0.16)",
    "sidebar_active_text": "#1350B0",
    "sidebar_drop": "rgba(33, 100, 204, 0.14)",
    "hover": "#E6E9F0",
    "icon": "#2D77D8",
    "icon_light": "#6FA9F0",
    "selected_text": "#FFFFFF",
    "button_bg": "#FFFFFF",
    "button_border": "#D5D7DE",
    "button_hover": "#ECEEF4",
    "button_disabled_text": "#9BA0AE",
}

DARK = {
    "window": "#1E1F24",
    "surface": "#26272E",
    "alternate": "#2B2C34",
    "line": "#3A3C47",
    "heading": "#2F313A",
    "text": "#F2F5FA",
    "muted": "#A4B0C2",
    "quiet": "#8593A8",
    "accent": "#2A6FD1",
    "accent_hover": "#377EE3",
    "highlight": "rgba(74, 148, 255, 0.24)",
    "sidebar_hover": "rgba(255, 255, 255, 0.09)",
    "sidebar_active": "rgba(74, 148, 255, 0.26)",
    "sidebar_active_text": "#FFFFFF",
    "sidebar_drop": "rgba(74, 148, 255, 0.20)",
    "hover": "#323542",
    "icon": "#5596E8",
    "icon_light": "#9AC7FF",
    "selected_text": "#FFFFFF",
    "button_bg": "#2E303A",
    "button_border": "#414452",
    "button_hover": "#383B47",
    "button_disabled_text": "#636B7A",
}


def mac_dark_mode(app=None):
    if app is not None:
        scheme = app.styleHints().colorScheme()
        if scheme == Qt.ColorScheme.Dark:
            return True
        if scheme == Qt.ColorScheme.Light:
            return False
    if sys.platform != "darwin":
        return False
    try:
        result = subprocess.run(
            ["/usr/bin/defaults", "read", "-g", "AppleInterfaceStyle"],
            capture_output=True, text=True,
        )
        return result.stdout.strip() == "Dark"
    except OSError:
        return False


def size_text(size: Size):
    if size.bytes is None:
        return {CALCULATING: "Sizing…", "Open to scan": "Open",
                "Access denied": "Denied", "Unavailable": "N/A"}.get(size.note, size.note)
    amount = size.bytes
    units = ("B", "KB", "MB", "GB", "TB", "PB")
    for unit in units:
        if amount < 1000 or unit == units[-1]:
            break
        amount /= 1000
    number = f"{amount:d}" if unit == "B" else f"{amount:.1f}"
    return f"{'≥ ' if size.errors else ''}{number} {unit}"


def date_text(timestamp):
    if timestamp is None:
        return "—"
    try:
        return datetime.fromtimestamp(timestamp).strftime("%d %b %Y  %H:%M")
    except (OSError, OverflowError, ValueError):
        return "—"


def scan_age_text(timestamp, now):
    if timestamp is None:
        return "—"
    elapsed = max(0, now - timestamp)
    day = 86400
    for unit, seconds in (("y", 365 * day), ("mo", 30 * day), ("w", 7 * day),
                          ("d", day), ("h", 3600), ("m", 60)):
        if elapsed >= seconds:
            return f"{int(elapsed // seconds)}{unit} ago"
    return f"{int(elapsed)}s ago"


SIDEBAR_ICON_CATEGORIES = (
    ("Files & Storage", (
        ("folder", "Folder"),
        ("folder_open", "Open Folder"),
        ("folder_star", "Favorite Folder"),
        ("downloads", "Downloads"),
        ("upload", "Uploads / Export"),
        ("documents", "Documents"),
        ("notes", "Notes / Memo"),
        ("clipboard", "Clipboard"),
        ("archive", "Archive / Box"),
        ("trash", "Trash / Bin"),
        ("disk", "Hard Drive"),
        ("volumes", "Volumes / Drives"),
        ("usb", "USB / External Drive"),
        ("cloud", "Cloud / Sync"),
    )),
    ("Places & System", (
        ("home", "Home"),
        ("desktop", "Desktop / Display"),
        ("laptop", "Laptop / MacBook"),
        ("phone", "Phone / Mobile"),
        ("apps", "Applications"),
        ("library", "Library / Bookshelf"),
        ("layers", "System / Layers"),
        ("temp", "Temporary / Clock"),
        ("cpu", "Processor / Chip"),
        ("memory", "Memory / RAM"),
        ("wifi", "Network / Wi-Fi"),
        ("settings", "Settings / Gear"),
    )),
    ("Media & Creative", (
        ("pictures", "Pictures / Photos"),
        ("camera", "Camera / Photography"),
        ("music", "Music / Audio"),
        ("headphones", "Headphones / Podcasts"),
        ("mic", "Microphone / Voice"),
        ("movies", "Movies / Video"),
        ("film", "Film / Cinema"),
        ("palette", "Design / Palette"),
        ("brush", "Art / Brush"),
        ("pen", "Edit / Pen"),
        ("cube", "3D / Models"),
        ("font", "Typography / Fonts"),
        ("game", "Gaming / Controller"),
        ("wand", "Magic / Effects"),
    )),
    ("Dev & Tech", (
        ("code", "Code / Dev"),
        ("terminal", "Terminal / Shell"),
        ("git", "Git / Branch"),
        ("database", "Database / SQL"),
        ("server", "Server / Rack"),
        ("bug", "Bug / Debug"),
        ("wrench", "Tools / Wrench"),
        ("hammer", "Build / Hammer"),
        ("package", "Package / SDK"),
        ("plug", "Plugin / Integration"),
        ("robot", "Bot / Automation"),
        ("ai", "AI / Sparkle"),
        ("browser", "Browser / Globe"),
        ("link_chain", "Link / URL"),
    )),
    ("Work & Productivity", (
        ("briefcase", "Work / Briefcase"),
        ("calendar", "Calendar / Schedule"),
        ("checklist", "Tasks / Checklist"),
        ("inbox", "Inbox"),
        ("mail", "Mail / Email"),
        ("chat", "Chat / Messages"),
        ("bell", "Notifications / Bell"),
        ("chart", "Analytics / Chart"),
        ("wallet", "Finance / Wallet"),
        ("card", "Card / Billing"),
        ("receipt", "Receipts / Invoices"),
        ("tag", "Tag / Label"),
        ("pin", "Pin / Location"),
        ("book", "Book / Reading"),
    )),
    ("Security & People", (
        ("profile", "Profile / User"),
        ("users", "Team / Group"),
        ("shield", "Shield / Private"),
        ("lock", "Lock / Access"),
        ("key", "Key / Passwords"),
        ("eye", "Visibility / Preview"),
        ("fingerprint", "Identity / Biometrics"),
        ("vault", "Safe / Vault"),
        ("award", "Award / Certificate"),
        ("graduation", "Education / School"),
    )),
    ("Favorites & Lifestyle", (
        ("star", "Star / Favorite"),
        ("heart", "Heart / Love"),
        ("bolt", "Bolt / Quick"),
        ("flame", "Flame / Hot"),
        ("bookmark", "Bookmark / Saved"),
        ("flag", "Flag / Milestone"),
        ("trophy", "Trophy / Goals"),
        ("crown", "Crown / VIP"),
        ("diamond", "Diamond / Gem"),
        ("rocket", "Rocket / Launch"),
        ("compass", "Compass / Explore"),
        ("map", "Map / Travel"),
        ("plane", "Plane / Trips"),
        ("sun", "Sun / Light"),
        ("moon", "Moon / Night"),
        ("leaf", "Leaf / Nature"),
        ("coffee", "Coffee / Break"),
        ("shopping", "Shopping / Bag"),
    )),
)
SIDEBAR_ICON_CHOICES = tuple(
    item for _cat, items in SIDEBAR_ICON_CATEGORIES for item in items
)
SIDEBAR_ICON_LABELS = dict(SIDEBAR_ICON_CHOICES)
SIDEBAR_ICON_KEYS = frozenset(k for k, _ in SIDEBAR_ICON_CHOICES)

SIDEBAR_COLOR_PRESETS = (
    (None, "Default (Theme)"),
    ("#4A94FF", "Blue"),
    ("#5E5CE6", "Indigo"),
    ("#AF52DE", "Purple"),
    ("#FF375F", "Pink"),
    ("#FF453A", "Red"),
    ("#FF9F0A", "Orange"),
    ("#FFD60A", "Yellow"),
    ("#30D158", "Green"),
    ("#40C8E0", "Teal"),
    ("#8E8E93", "Gray"),
)

_SMART_FOLDER_ICONS = {
    "downloads": "downloads",
    "uploads": "upload",
    "desktop": "desktop",
    "documents": "documents",
    "notes": "notes",
    "pictures": "pictures",
    "photos": "pictures",
    "images": "pictures",
    "screenshots": "pictures",
    "camera": "camera",
    "music": "music",
    "audio": "music",
    "sounds": "music",
    "podcasts": "headphones",
    "movies": "movies",
    "videos": "movies",
    "video": "movies",
    "films": "film",
    "applications": "apps",
    "apps": "apps",
    "library": "library",
    "books": "book",
    "ebooks": "book",
    "fonts": "font",
    "design": "palette",
    "art": "brush",
    "games": "game",
    "gaming": "game",
    "python": "code",
    "code": "code",
    "dev": "code",
    "developer": "code",
    "projects": "code",
    "src": "code",
    "source": "code",
    "scripts": "terminal",
    "github": "git",
    "repos": "git",
    "git": "git",
    "database": "database",
    "databases": "database",
    "sql": "database",
    "servers": "server",
    "plugins": "plug",
    "ai": "ai",
    "work": "briefcase",
    "finance": "wallet",
    "invoices": "receipt",
    "receipts": "receipt",
    "school": "graduation",
    "university": "graduation",
    "study": "graduation",
    "travel": "plane",
    "icloud": "cloud",
    "icloud drive": "cloud",
    "dropbox": "cloud",
    "google drive": "cloud",
    "onedrive": "cloud",
    "cloud": "cloud",
    "3d": "cube",
    "models": "cube",
    "blender": "cube",
    "assets": "cube",
    "archives": "archive",
    "archive": "archive",
    "backups": "archive",
    "backup": "archive",
    "private": "shield",
    "vault": "vault",
    "inbox": "inbox",
}


def make_icon(name, colors, tint=None):
    """Draw crisp 2x vector icons tinted to the active system theme or a custom color."""
    if name in {"browser", "ai", "settings", "lock", "profile"}:
        return make_ui_icon(name, tint or colors["icon"], size=18)
    if tint:
        base_q = QColor(tint)
        if base_q.isValid():
            c = dict(colors)
            c["icon"] = base_q.name()
            c["icon_light"] = base_q.lighter(128).name()
            c["quiet"] = base_q.darker(120).name()
        else:
            c = colors
    else:
        c = colors
    logical = 26 if name == "brand" else 18
    dpr = 2
    pixmap = QPixmap(logical * dpr, logical * dpr)
    pixmap.setDevicePixelRatio(dpr)
    pixmap.fill(Qt.GlobalColor.transparent)

    painter = QPainter(pixmap)
    painter.setRenderHint(QPainter.RenderHint.Antialiasing)

    def solid(color_key):
        painter.setPen(Qt.PenStyle.NoPen)
        painter.setBrush(QColor(c.get(color_key, color_key)))

    def fill(color_key, x, y, w, h, radius=2.0):
        solid(color_key)
        painter.drawRoundedRect(QRectF(x, y, w, h), radius, radius)

    def dot(color_key, cx, cy, r):
        solid(color_key)
        painter.drawEllipse(QRectF(cx - r, cy - r, r * 2.0, r * 2.0))

    def stroke_pen(color_key, width=1.8):
        pen = QPen(
            QColor(c.get(color_key, color_key)),
            width,
            Qt.PenStyle.SolidLine,
            Qt.PenCapStyle.RoundCap,
            Qt.PenJoinStyle.RoundJoin,
        )
        painter.setPen(pen)
        painter.setBrush(Qt.BrushStyle.NoBrush)

    if name in {"folder", "hidden_folder"}:
        base = "quiet" if name.startswith("hidden") else "icon"
        front = "muted" if base == "quiet" else "icon_light"
        fill(base, 1.5, 3.5, 6.5, 4.0, 1.5)
        fill(base, 1.5, 5.5, 15.0, 10.0, 2.2)
        fill(front, 2.5, 7.5, 13.0, 7.0, 1.6)
    elif name == "folder_open":
        fill("icon", 1.8, 3.4, 5.8, 3.8, 1.4)
        fill("icon", 1.8, 5.2, 12.8, 7.4, 1.8)
        front = QPolygonF([
            QPointF(3.3, 8.0),
            QPointF(16.4, 8.0),
            QPointF(14.7, 15.2),
            QPointF(1.8, 15.2),
        ])
        solid("icon_light")
        painter.drawPolygon(front)
    elif name == "folder_star":
        fill("icon", 1.5, 3.5, 6.5, 4.0, 1.5)
        fill("icon", 1.5, 5.5, 15.0, 10.0, 2.2)
        solid("surface")
        pts = []
        for i in range(10):
            ang = math.radians(-90 + i * 36)
            rad = 3.5 if i % 2 == 0 else 1.55
            pts.append(QPointF(9.0 + rad * math.cos(ang), 10.6 + rad * math.sin(ang)))
        painter.drawPolygon(QPolygonF(pts))
    elif name == "folder_clean":
        fill("icon", 1.5, 3.5, 6.5, 4.0, 1.5)
        fill("icon", 1.5, 5.5, 15.0, 10.0, 2.2)
        fill("icon_light", 2.5, 7.5, 13.0, 7.0, 1.6)
        spark = QPainterPath()
        spark.moveTo(12.6, 4.2)
        spark.quadTo(12.75, 7.05, 15.5, 7.2)
        spark.quadTo(12.75, 7.35, 12.6, 10.2)
        spark.quadTo(12.45, 7.35, 9.7, 7.2)
        spark.quadTo(12.45, 7.05, 12.6, 4.2)
        solid("surface")
        painter.drawPath(spark)
        spark2 = QPainterPath()
        spark2.moveTo(8.4, 9.4)
        spark2.quadTo(8.5, 11.05, 10.1, 11.15)
        spark2.quadTo(8.5, 11.25, 8.4, 12.9)
        spark2.quadTo(8.3, 11.25, 6.7, 11.15)
        spark2.quadTo(8.3, 11.05, 8.4, 9.4)
        painter.drawPath(spark2)
    elif name in {"file", "hidden_file"}:
        base = "quiet" if name.startswith("hidden") else "icon_light"
        fill(base, 3.5, 2.0, 11.0, 14.0, 2.0)
        fill("surface", 5.5, 6.5, 7.0, 1.5, 0.7)
        fill("surface", 5.5, 9.5, 7.0, 1.5, 0.7)
        fill("surface", 5.5, 12.5, 4.5, 1.5, 0.7)
    elif name == "home":
        path = QPainterPath()
        path.moveTo(9.0, 2.5)
        path.lineTo(16.0, 8.8)
        path.lineTo(14.0, 8.8)
        path.lineTo(14.0, 15.5)
        path.lineTo(10.5, 15.5)
        path.lineTo(10.5, 11.2)
        path.lineTo(7.5, 11.2)
        path.lineTo(7.5, 15.5)
        path.lineTo(4.0, 15.5)
        path.lineTo(4.0, 8.8)
        path.lineTo(2.0, 8.8)
        path.closeSubpath()
        solid("icon")
        painter.drawPath(path)
    elif name == "downloads":
        # Classic downward arrow into tray
        stroke_pen("icon", 1.9)
        tray = QPainterPath()
        tray.moveTo(2.8, 11.6)
        tray.lineTo(2.8, 14.0)
        tray.quadTo(2.8, 15.2, 4.2, 15.2)
        tray.lineTo(13.8, 15.2)
        tray.quadTo(15.2, 15.2, 15.2, 14.0)
        tray.lineTo(15.2, 11.6)
        painter.drawPath(tray)
        fill("icon_light", 7.8, 2.4, 2.4, 6.6, 1.0)
        head = QPolygonF([QPointF(4.8, 7.8), QPointF(13.2, 7.8), QPointF(9.0, 12.6)])
        painter.drawPolygon(head)
    elif name == "upload":
        stroke_pen("icon", 1.9)
        tray = QPainterPath()
        tray.moveTo(2.8, 11.6)
        tray.lineTo(2.8, 14.0)
        tray.quadTo(2.8, 15.2, 4.2, 15.2)
        tray.lineTo(13.8, 15.2)
        tray.quadTo(15.2, 15.2, 15.2, 14.0)
        tray.lineTo(15.2, 11.6)
        painter.drawPath(tray)
        fill("icon_light", 7.8, 6.0, 2.4, 6.4, 1.0)
        head = QPolygonF([QPointF(4.8, 7.2), QPointF(13.2, 7.2), QPointF(9.0, 2.4)])
        painter.drawPolygon(head)
    elif name == "library":
        # Stacked books on shelf
        fill("icon", 2.2, 3.0, 3.3, 11.2, 1.0)
        fill("icon_light", 6.2, 4.4, 3.3, 9.8, 1.0)
        book = QPolygonF([
            QPointF(10.3, 3.8),
            QPointF(13.3, 3.2),
            QPointF(15.3, 13.8),
            QPointF(12.3, 14.3),
        ])
        solid("icon")
        painter.drawPolygon(book)
        fill("quiet", 1.8, 14.8, 14.4, 1.4, 0.7)
    elif name == "layers":
        # Stacked system layers
        diamond = QPolygonF([
            QPointF(9.0, 2.4),
            QPointF(15.8, 6.0),
            QPointF(9.0, 9.6),
            QPointF(2.2, 6.0),
        ])
        solid("icon_light")
        painter.drawPolygon(diamond)
        stroke_pen("icon", 1.8)
        mid = QPainterPath()
        mid.moveTo(2.6, 9.4)
        mid.lineTo(9.0, 12.8)
        mid.lineTo(15.4, 9.4)
        painter.drawPath(mid)
        stroke_pen("quiet", 1.8)
        bot = QPainterPath()
        bot.moveTo(2.6, 12.5)
        bot.lineTo(9.0, 15.8)
        bot.lineTo(15.4, 12.5)
        painter.drawPath(bot)
    elif name == "temp":
        # Clock / temporary cache badge
        stroke_pen("icon", 1.8)
        painter.drawEllipse(QRectF(2.3, 2.3, 13.4, 13.4))
        stroke_pen("icon_light", 1.8)
        hands = QPainterPath()
        hands.moveTo(9.0, 5.2)
        hands.lineTo(9.0, 9.3)
        hands.lineTo(12.1, 11.1)
        painter.drawPath(hands)
    elif name == "disk":
        fill("quiet", 2.5, 4.5, 13.0, 7.5, 2.2)
        fill("icon_light", 1.8, 9.2, 14.4, 5.3, 2.0)
        fill("surface", 12.2, 11.2, 2.0, 1.4, 0.7)
    elif name == "volumes":
        # Dual stacked drives
        fill("icon", 2.0, 3.0, 14.0, 5.2, 1.8)
        fill("surface", 12.4, 4.9, 1.8, 1.4, 0.7)
        fill("icon_light", 2.0, 9.8, 14.0, 5.2, 1.8)
        fill("surface", 12.4, 11.7, 1.8, 1.4, 0.7)
    elif name == "usb":
        fill("icon_light", 6.2, 1.9, 5.6, 4.0, 0.9)
        fill("surface", 7.3, 3.1, 1.2, 1.5, 0.4)
        fill("surface", 9.5, 3.1, 1.2, 1.5, 0.4)
        fill("icon", 4.6, 5.5, 8.8, 10.6, 2.4)
        dot("icon_light", 9.0, 13.3, 1.1)
    elif name == "desktop":
        # Display monitor
        fill("icon", 1.8, 2.6, 14.4, 9.8, 2.0)
        fill("icon_light", 3.3, 4.1, 11.4, 6.8, 1.0)
        fill("quiet", 7.6, 12.4, 2.8, 1.8, 0.4)
        fill("icon", 5.2, 14.2, 7.6, 1.5, 0.7)
    elif name == "laptop":
        fill("icon", 3.0, 3.4, 12.0, 8.8, 1.6)
        fill("icon_light", 4.4, 4.7, 9.2, 6.2, 0.9)
        fill("quiet", 1.4, 12.6, 15.2, 2.0, 1.0)
    elif name == "phone":
        fill("icon", 4.6, 1.8, 8.8, 14.4, 2.2)
        fill("icon_light", 5.9, 3.7, 6.2, 9.8, 1.0)
        fill("surface", 7.6, 14.3, 2.8, 1.0, 0.5)
    elif name == "cpu":
        stroke_pen("quiet", 1.5)
        for pos in (6.2, 9.0, 11.8):
            painter.drawLine(QPointF(pos, 1.8), QPointF(pos, 4.0))
            painter.drawLine(QPointF(pos, 14.0), QPointF(pos, 16.2))
            painter.drawLine(QPointF(1.8, pos), QPointF(4.0, pos))
            painter.drawLine(QPointF(14.0, pos), QPointF(16.2, pos))
        fill("icon", 4.0, 4.0, 10.0, 10.0, 2.0)
        fill("icon_light", 6.4, 6.4, 5.2, 5.2, 1.0)
    elif name == "memory":
        fill("icon", 1.8, 5.0, 14.4, 7.6, 1.6)
        fill("icon_light", 3.3, 6.5, 3.0, 4.2, 0.7)
        fill("icon_light", 7.5, 6.5, 3.0, 4.2, 0.7)
        fill("icon_light", 11.7, 6.5, 3.0, 4.2, 0.7)
        for x in (3.6, 6.0, 8.4, 10.8, 13.2):
            fill("quiet", x, 12.6, 1.2, 1.9, 0.4)
    elif name == "wifi":
        stroke_pen("icon", 1.75)
        painter.drawArc(QRectF(2.0, 3.6, 14.0, 14.0), 42 * 16, 96 * 16)
        stroke_pen("icon_light", 1.75)
        painter.drawArc(QRectF(4.6, 6.6, 8.8, 8.8), 42 * 16, 96 * 16)
        stroke_pen("icon", 1.75)
        painter.drawArc(QRectF(7.0, 9.5, 4.0, 4.0), 42 * 16, 96 * 16)
        dot("icon", 9.0, 14.0, 1.4)
    elif name == "documents":
        # Document with folded corner & text lines
        page = QPainterPath()
        page.moveTo(3.4, 3.6)
        page.quadTo(3.4, 2.0, 5.0, 2.0)
        page.lineTo(10.6, 2.0)
        page.lineTo(14.6, 6.0)
        page.lineTo(14.6, 14.4)
        page.quadTo(14.6, 16.0, 13.0, 16.0)
        page.lineTo(5.0, 16.0)
        page.quadTo(3.4, 16.0, 3.4, 14.4)
        page.closeSubpath()
        solid("icon_light")
        painter.drawPath(page)
        fold = QPolygonF([QPointF(10.6, 2.0), QPointF(14.6, 6.0), QPointF(10.6, 6.0)])
        solid("icon")
        painter.drawPolygon(fold)
        fill("surface", 5.4, 8.2, 7.2, 1.4, 0.7)
        fill("surface", 5.4, 10.8, 7.2, 1.4, 0.7)
        fill("surface", 5.4, 13.3, 4.6, 1.4, 0.7)
    elif name == "notes":
        fill("icon_light", 3.0, 2.2, 12.0, 13.8, 2.2)
        fill("icon", 3.0, 2.2, 12.0, 3.8, 1.8)
        fill("surface", 5.2, 8.2, 7.6, 1.4, 0.7)
        fill("surface", 5.2, 10.8, 7.6, 1.4, 0.7)
        fill("surface", 5.2, 13.3, 4.8, 1.4, 0.7)
    elif name == "clipboard":
        fill("icon", 3.2, 3.6, 11.6, 12.6, 2.2)
        fill("icon_light", 6.2, 1.8, 5.6, 3.2, 1.2)
        fill("surface", 5.6, 7.8, 6.8, 1.4, 0.7)
        fill("surface", 5.6, 10.4, 6.8, 1.4, 0.7)
        fill("surface", 5.6, 13.0, 4.4, 1.4, 0.7)
    elif name == "trash":
        fill("icon_light", 6.5, 2.0, 5.0, 2.0, 0.9)
        fill("icon_light", 2.8, 3.8, 12.4, 1.8, 0.9)
        fill("icon", 4.0, 5.8, 10.0, 10.2, 2.0)
        fill("surface", 6.6, 7.9, 1.4, 6.0, 0.7)
        fill("surface", 10.0, 7.9, 1.4, 6.0, 0.7)
    elif name == "pictures":
        fill("icon", 1.8, 3.0, 14.4, 12.0, 2.2)
        solid("icon_light")
        painter.drawEllipse(QRectF(4.6, 5.2, 2.6, 2.6))
        mt = QPolygonF([
            QPointF(3.2, 13.4),
            QPointF(7.4, 9.0),
            QPointF(10.0, 11.4),
            QPointF(12.2, 8.6),
            QPointF(15.0, 13.4),
        ])
        painter.drawPolygon(mt)
    elif name == "camera":
        fill("icon", 6.0, 3.0, 6.0, 3.0, 1.2)
        fill("icon", 1.8, 5.0, 14.4, 10.2, 2.4)
        dot("icon_light", 9.0, 10.2, 3.3)
        dot("surface", 9.0, 10.2, 1.5)
        dot("surface", 13.8, 7.2, 0.8)
    elif name == "music":
        solid("icon")
        beam = QPolygonF([
            QPointF(6.5, 3.8),
            QPointF(14.6, 2.3),
            QPointF(14.6, 5.0),
            QPointF(6.5, 6.5),
        ])
        painter.drawPolygon(beam)
        fill("icon", 6.5, 4.4, 1.8, 8.8, 0.6)
        fill("icon", 12.8, 2.8, 1.8, 8.8, 0.6)
        solid("icon_light")
        painter.drawEllipse(QRectF(3.2, 11.4, 5.0, 3.8))
        painter.drawEllipse(QRectF(9.6, 10.0, 5.0, 3.8))
    elif name == "headphones":
        stroke_pen("icon", 2.0)
        painter.drawArc(QRectF(2.8, 2.8, 12.4, 12.4), 0, 180 * 16)
        fill("icon_light", 2.0, 8.8, 3.6, 6.4, 1.6)
        fill("icon_light", 12.4, 8.8, 3.6, 6.4, 1.6)
    elif name == "mic":
        fill("icon_light", 6.4, 2.0, 5.2, 8.2, 2.6)
        stroke_pen("icon", 1.75)
        painter.drawArc(QRectF(4.2, 4.6, 9.6, 8.0), 190 * 16, 160 * 16)
        painter.drawLine(QPointF(9.0, 12.6), QPointF(9.0, 15.6))
        painter.drawLine(QPointF(6.0, 15.6), QPointF(12.0, 15.6))
    elif name == "movies":
        fill("icon", 1.8, 3.2, 14.4, 11.6, 2.4)
        play = QPolygonF([QPointF(7.3, 6.0), QPointF(12.7, 9.0), QPointF(7.3, 12.0)])
        solid("icon_light")
        painter.drawPolygon(play)
    elif name == "film":
        fill("icon", 2.0, 2.6, 14.0, 12.8, 2.0)
        fill("icon_light", 5.4, 4.2, 7.2, 4.1, 0.8)
        fill("icon_light", 5.4, 9.7, 7.2, 4.1, 0.8)
        for y in (4.2, 8.2, 12.2):
            fill("surface", 3.0, y, 1.5, 1.6, 0.4)
            fill("surface", 13.5, y, 1.5, 1.6, 0.4)
    elif name == "palette":
        solid("icon")
        pal = QPainterPath()
        pal.moveTo(9.0, 2.2)
        pal.cubicTo(13.6, 2.2, 16.0, 5.2, 15.8, 8.6)
        pal.cubicTo(15.6, 10.8, 13.6, 11.4, 12.2, 11.4)
        pal.cubicTo(10.8, 11.4, 10.6, 12.6, 11.2, 13.8)
        pal.cubicTo(11.6, 14.8, 10.4, 15.8, 8.8, 15.8)
        pal.cubicTo(4.4, 15.8, 2.0, 12.4, 2.0, 8.8)
        pal.cubicTo(2.0, 5.0, 4.8, 2.2, 9.0, 2.2)
        painter.drawPath(pal)
        dot("icon_light", 6.2, 6.4, 1.25)
        dot("surface", 9.6, 5.3, 1.15)
        dot("icon_light", 12.6, 7.3, 1.2)
        dot("surface", 5.5, 10.2, 1.15)
    elif name == "brush":
        stroke_pen("icon", 2.4)
        painter.drawLine(QPointF(14.8, 3.2), QPointF(8.4, 9.6))
        tip = QPainterPath()
        tip.moveTo(8.6, 9.4)
        tip.cubicTo(6.2, 9.2, 4.4, 10.8, 4.2, 12.6)
        tip.cubicTo(4.0, 14.0, 2.6, 14.8, 2.4, 15.0)
        tip.cubicTo(4.8, 15.6, 7.8, 14.8, 8.8, 12.8)
        tip.cubicTo(9.4, 11.6, 9.2, 10.2, 8.6, 9.4)
        solid("icon_light")
        painter.drawPath(tip)
    elif name == "pen":
        body = QPolygonF([
            QPointF(12.2, 2.4),
            QPointF(15.6, 5.8),
            QPointF(7.2, 14.2),
            QPointF(3.8, 10.8),
        ])
        solid("icon")
        painter.drawPolygon(body)
        nib = QPolygonF([
            QPointF(3.8, 10.8),
            QPointF(7.2, 14.2),
            QPointF(2.5, 15.5),
        ])
        solid("icon_light")
        painter.drawPolygon(nib)
    elif name == "font":
        stroke_pen("icon", 2.0)
        painter.drawLine(QPointF(3.6, 14.6), QPointF(8.8, 3.2))
        painter.drawLine(QPointF(8.8, 3.2), QPointF(14.0, 14.6))
        stroke_pen("icon_light", 1.9)
        painter.drawLine(QPointF(5.5, 10.8), QPointF(12.1, 10.8))
    elif name == "game":
        fill("icon", 1.8, 4.8, 14.4, 8.8, 4.2)
        fill("surface", 4.6, 8.4, 3.6, 1.4, 0.5)
        fill("surface", 5.7, 7.3, 1.4, 3.6, 0.5)
        dot("icon_light", 11.5, 8.2, 1.05)
        dot("icon_light", 13.4, 9.9, 1.05)
    elif name == "wand":
        stroke_pen("icon", 2.1)
        painter.drawLine(QPointF(3.0, 15.0), QPointF(11.6, 6.4))
        stroke_pen("icon_light", 2.3)
        painter.drawLine(QPointF(10.0, 8.0), QPointF(12.6, 5.4))
        stroke_pen("icon_light", 1.4)
        for cx, cy, arm in ((13.8, 3.6, 1.8), (7.6, 3.4, 1.4), (14.4, 9.6, 1.4)):
            painter.drawLine(QPointF(cx - arm, cy), QPointF(cx + arm, cy))
            painter.drawLine(QPointF(cx, cy - arm), QPointF(cx, cy + arm))
    elif name == "code":
        stroke_pen("icon", 1.9)
        left = QPainterPath()
        left.moveTo(6.0, 5.2)
        left.lineTo(2.4, 9.0)
        left.lineTo(6.0, 12.8)
        painter.drawPath(left)
        right = QPainterPath()
        right.moveTo(12.0, 5.2)
        right.lineTo(15.6, 9.0)
        right.lineTo(12.0, 12.8)
        painter.drawPath(right)
        stroke_pen("icon_light", 1.8)
        painter.drawLine(QPointF(10.1, 4.0), QPointF(7.9, 14.0))
    elif name == "terminal":
        fill("icon", 1.8, 3.0, 14.4, 12.0, 2.2)
        stroke_pen("surface", 1.7)
        prompt = QPainterPath()
        prompt.moveTo(4.8, 6.6)
        prompt.lineTo(7.6, 9.1)
        prompt.lineTo(4.8, 11.6)
        painter.drawPath(prompt)
        painter.drawLine(QPointF(9.4, 11.6), QPointF(13.2, 11.6))
    elif name == "git":
        stroke_pen("icon", 1.9)
        painter.drawLine(QPointF(5.4, 5.2), QPointF(5.4, 12.8))
        branch = QPainterPath()
        branch.moveTo(5.4, 11.6)
        branch.cubicTo(5.4, 8.8, 12.6, 9.2, 12.6, 6.4)
        stroke_pen("icon_light", 1.8)
        painter.drawPath(branch)
        dot("icon", 5.4, 4.2, 2.1)
        dot("icon", 5.4, 13.8, 2.1)
        dot("icon_light", 12.6, 5.4, 2.1)
    elif name == "database":
        fill("icon", 3.0, 4.4, 12.0, 9.4, 1.8)
        solid("icon")
        painter.drawEllipse(QRectF(3.0, 11.6, 12.0, 4.2))
        solid("icon_light")
        painter.drawEllipse(QRectF(3.0, 2.2, 12.0, 4.2))
        stroke_pen("surface", 1.35)
        painter.drawArc(QRectF(3.0, 6.4, 12.0, 4.0), 195 * 16, 150 * 16)
        painter.drawArc(QRectF(3.0, 9.8, 12.0, 4.0), 195 * 16, 150 * 16)
    elif name == "server":
        fill("icon", 2.0, 2.6, 14.0, 5.6, 1.6)
        fill("icon_light", 2.0, 9.8, 14.0, 5.6, 1.6)
        dot("surface", 4.6, 5.4, 1.0)
        fill("surface", 7.4, 4.7, 6.2, 1.4, 0.7)
        dot("surface", 4.6, 12.6, 1.0)
        fill("surface", 7.4, 11.9, 6.2, 1.4, 0.7)
    elif name == "bug":
        stroke_pen("icon", 1.45)
        painter.drawLine(QPointF(6.8, 4.0), QPointF(5.4, 2.2))
        painter.drawLine(QPointF(11.2, 4.0), QPointF(12.6, 2.2))
        for y in (7.4, 10.2, 13.0):
            painter.drawLine(QPointF(2.2, y), QPointF(5.2, y))
            painter.drawLine(QPointF(12.8, y), QPointF(15.8, y))
        solid("quiet")
        painter.drawEllipse(QRectF(6.5, 3.6, 5.0, 3.8))
        solid("icon")
        painter.drawEllipse(QRectF(4.8, 5.8, 8.4, 9.8))
        stroke_pen("surface", 1.3)
        painter.drawLine(QPointF(9.0, 6.4), QPointF(9.0, 15.0))
    elif name == "wrench":
        stroke_pen("icon", 2.6)
        painter.drawLine(QPointF(3.4, 14.6), QPointF(9.8, 8.2))
        head_path = QPainterPath()
        head_path.addEllipse(QRectF(8.2, 2.0, 7.6, 7.6))
        jaw_cut = QPainterPath()
        jaw_cut.addPolygon(QPolygonF([
            QPointF(11.6, 4.8),
            QPointF(15.2, 1.4),
            QPointF(16.8, 3.0),
            QPointF(13.2, 6.4),
        ]))
        jaw_cut.closeSubpath()
        solid("icon_light")
        painter.drawPath(head_path.subtracted(jaw_cut))
    elif name == "hammer":
        stroke_pen("quiet", 2.4)
        painter.drawLine(QPointF(3.2, 14.8), QPointF(10.6, 7.4))
        head = QPolygonF([
            QPointF(7.6, 4.4),
            QPointF(11.2, 2.0),
            QPointF(15.6, 6.4),
            QPointF(13.2, 9.6),
            QPointF(9.2, 5.6),
        ])
        solid("icon")
        painter.drawPolygon(head)
    elif name == "package":
        solid("icon_light")
        top = QPolygonF([QPointF(9.0, 2.0), QPointF(15.6, 5.5), QPointF(9.0, 9.0), QPointF(2.4, 5.5)])
        left = QPolygonF([QPointF(2.4, 5.5), QPointF(9.0, 9.0), QPointF(9.0, 16.0), QPointF(2.4, 12.5)])
        right = QPolygonF([QPointF(15.6, 5.5), QPointF(9.0, 9.0), QPointF(9.0, 16.0), QPointF(15.6, 12.5)])
        painter.drawPolygon(top)
        solid("icon")
        painter.drawPolygon(left)
        solid("quiet")
        painter.drawPolygon(right)
        stroke_pen("surface", 1.5)
        painter.drawLine(QPointF(5.7, 3.8), QPointF(12.3, 7.2))
    elif name == "plug":
        stroke_pen("icon_light", 1.9)
        painter.drawLine(QPointF(6.8, 2.2), QPointF(6.8, 6.0))
        painter.drawLine(QPointF(11.2, 2.2), QPointF(11.2, 6.0))
        fill("icon", 4.4, 5.8, 9.2, 5.8, 2.6)
        fill("quiet", 7.8, 11.4, 2.4, 4.4, 1.1)
    elif name == "robot":
        stroke_pen("icon_light", 1.6)
        painter.drawLine(QPointF(9.0, 3.0), QPointF(9.0, 5.6))
        dot("icon_light", 9.0, 2.7, 1.3)
        fill("icon", 2.6, 5.4, 12.8, 9.8, 2.8)
        dot("surface", 6.5, 9.6, 1.35)
        dot("surface", 11.5, 9.6, 1.35)
        fill("surface", 6.5, 12.4, 5.0, 1.2, 0.6)
    elif name == "link_chain":
        stroke_pen("icon", 1.9)
        painter.drawArc(QRectF(2.6, 7.6, 7.4, 7.4), 135 * 16, 180 * 16)
        stroke_pen("icon_light", 1.9)
        painter.drawArc(QRectF(8.0, 2.6, 7.4, 7.4), -45 * 16, 180 * 16)
        stroke_pen("icon", 1.9)
        painter.drawLine(QPointF(6.5, 11.5), QPointF(11.5, 6.5))
    elif name == "briefcase":
        stroke_pen("quiet", 1.8)
        painter.drawRoundedRect(QRectF(6.2, 2.6, 5.6, 3.8), 1.3, 1.3)
        fill("icon", 1.8, 5.4, 14.4, 10.2, 2.2)
        fill("icon_light", 1.8, 5.4, 14.4, 4.6, 2.0)
        fill("surface", 7.6, 8.8, 2.8, 2.2, 0.8)
    elif name == "calendar":
        fill("icon", 2.0, 3.6, 14.0, 12.4, 2.2)
        fill("icon_light", 2.0, 3.6, 14.0, 3.8, 1.8)
        fill("quiet", 5.2, 1.8, 1.6, 3.2, 0.7)
        fill("quiet", 11.2, 1.8, 1.6, 3.2, 0.7)
        for gx in (5.0, 9.0, 13.0):
            for gy in (10.0, 13.0):
                dot("surface", gx, gy, 1.0)
    elif name == "checklist":
        stroke_pen("icon_light", 1.85)
        for y in (5.6, 12.0):
            chk = QPainterPath()
            chk.moveTo(2.4, y)
            chk.lineTo(4.1, y + 1.7)
            chk.lineTo(7.0, y - 1.6)
            painter.drawPath(chk)
        stroke_pen("icon", 1.9)
        painter.drawLine(QPointF(9.2, 5.8), QPointF(15.6, 5.8))
        painter.drawLine(QPointF(9.2, 12.2), QPointF(15.6, 12.2))
    elif name == "inbox":
        fill("icon_light", 3.6, 2.6, 10.8, 7.6, 1.6)
        tray = QPainterPath()
        tray.moveTo(2.0, 9.4)
        tray.lineTo(6.2, 9.4)
        tray.lineTo(7.4, 11.6)
        tray.lineTo(10.6, 11.6)
        tray.lineTo(11.8, 9.4)
        tray.lineTo(16.0, 9.4)
        tray.lineTo(16.0, 13.8)
        tray.quadTo(16.0, 15.6, 14.2, 15.6)
        tray.lineTo(3.8, 15.6)
        tray.quadTo(2.0, 15.6, 2.0, 13.8)
        tray.closeSubpath()
        solid("icon")
        painter.drawPath(tray)
    elif name == "mail":
        fill("icon", 1.8, 3.6, 14.4, 10.8, 2.2)
        flap = QPolygonF([QPointF(2.8, 4.4), QPointF(15.2, 4.4), QPointF(9.0, 9.6)])
        solid("icon_light")
        painter.drawPolygon(flap)
        stroke_pen("surface", 1.2)
        painter.drawLine(QPointF(2.6, 4.6), QPointF(9.0, 9.8))
        painter.drawLine(QPointF(15.4, 4.6), QPointF(9.0, 9.8))
    elif name == "chat":
        fill("icon", 1.8, 2.6, 14.4, 10.6, 3.2)
        tail = QPolygonF([QPointF(4.2, 12.4), QPointF(3.0, 15.8), QPointF(7.4, 12.8)])
        solid("icon")
        painter.drawPolygon(tail)
        dot("surface", 5.8, 7.9, 1.05)
        dot("surface", 9.0, 7.9, 1.05)
        dot("surface", 12.2, 7.9, 1.05)
    elif name == "bell":
        dot("icon_light", 9.0, 2.8, 1.2)
        bell = QPainterPath()
        bell.moveTo(4.2, 8.0)
        bell.cubicTo(4.2, 4.2, 6.2, 3.2, 9.0, 3.2)
        bell.cubicTo(11.8, 3.2, 13.8, 4.2, 13.8, 8.0)
        bell.lineTo(14.6, 11.4)
        bell.quadTo(15.2, 12.8, 13.6, 13.2)
        bell.lineTo(4.4, 13.2)
        bell.quadTo(2.8, 12.8, 3.4, 11.4)
        bell.closeSubpath()
        solid("icon")
        painter.drawPath(bell)
        dot("icon_light", 9.0, 14.6, 1.6)
    elif name == "chart":
        fill("quiet", 2.4, 9.8, 3.4, 5.8, 1.0)
        fill("icon", 7.3, 6.2, 3.4, 9.4, 1.0)
        fill("icon_light", 12.2, 2.6, 3.4, 13.0, 1.0)
    elif name == "wallet":
        fill("icon", 1.8, 3.8, 14.0, 10.8, 2.4)
        fill("icon_light", 10.4, 7.2, 5.8, 4.2, 1.5)
        dot("surface", 12.6, 9.3, 1.0)
    elif name == "card":
        fill("icon", 1.6, 3.8, 14.8, 10.4, 2.0)
        fill("quiet", 1.6, 6.5, 14.8, 2.1, 0.0)
        fill("icon_light", 3.6, 10.2, 3.8, 2.2, 0.7)
    elif name == "receipt":
        rec = QPainterPath()
        rec.moveTo(3.6, 3.6)
        rec.quadTo(3.6, 2.0, 5.2, 2.0)
        rec.lineTo(12.8, 2.0)
        rec.quadTo(14.4, 2.0, 14.4, 3.6)
        rec.lineTo(14.4, 15.8)
        rec.lineTo(12.2, 14.2)
        rec.lineTo(10.0, 15.8)
        rec.lineTo(8.0, 14.2)
        rec.lineTo(5.8, 15.8)
        rec.lineTo(3.6, 14.2)
        rec.closeSubpath()
        solid("icon_light")
        painter.drawPath(rec)
        fill("surface", 5.6, 5.2, 6.8, 1.4, 0.7)
        fill("surface", 5.6, 8.0, 6.8, 1.4, 0.7)
        fill("icon", 5.6, 10.8, 4.6, 1.4, 0.7)
    elif name == "tag":
        poly = QPolygonF([
            QPointF(2.4, 3.4),
            QPointF(8.8, 3.4),
            QPointF(15.6, 10.2),
            QPointF(10.2, 15.6),
            QPointF(3.4, 8.8),
            QPointF(2.4, 7.8),
        ])
        solid("icon")
        painter.drawPolygon(poly)
        dot("surface", 6.2, 6.4, 1.35)
    elif name == "pin":
        pin = QPainterPath()
        pin.moveTo(9.0, 16.0)
        pin.cubicTo(4.0, 11.4, 3.4, 8.4, 3.4, 6.8)
        pin.cubicTo(3.4, 3.8, 5.9, 1.8, 9.0, 1.8)
        pin.cubicTo(12.1, 1.8, 14.6, 3.8, 14.6, 6.8)
        pin.cubicTo(14.6, 8.4, 14.0, 11.4, 9.0, 16.0)
        solid("icon")
        painter.drawPath(pin)
        dot("surface", 9.0, 7.0, 2.2)
    elif name == "book":
        left = QPainterPath()
        left.moveTo(2.0, 4.0)
        left.quadTo(5.5, 3.0, 8.8, 4.6)
        left.lineTo(8.8, 14.6)
        left.quadTo(5.5, 13.0, 2.0, 14.2)
        left.closeSubpath()
        solid("icon")
        painter.drawPath(left)
        right = QPainterPath()
        right.moveTo(16.0, 4.0)
        right.quadTo(12.5, 3.0, 9.2, 4.6)
        right.lineTo(9.2, 14.6)
        right.quadTo(12.5, 13.0, 16.0, 14.2)
        right.closeSubpath()
        solid("icon_light")
        painter.drawPath(right)
    elif name == "users":
        dot("icon_light", 12.2, 6.2, 2.1)
        back = QPainterPath()
        back.moveTo(9.6, 14.8)
        back.cubicTo(9.8, 10.6, 15.8, 10.6, 16.2, 14.8)
        back.closeSubpath()
        solid("icon_light")
        painter.drawPath(back)
        dot("icon", 6.8, 5.8, 2.5)
        front = QPainterPath()
        front.moveTo(2.0, 15.2)
        front.cubicTo(2.4, 10.0, 11.2, 10.0, 11.6, 15.2)
        front.closeSubpath()
        solid("icon")
        painter.drawPath(front)
    elif name == "key":
        stroke_pen("icon", 2.0)
        painter.drawEllipse(QRectF(2.2, 5.4, 6.4, 6.4))
        stroke_pen("icon_light", 2.0)
        painter.drawLine(QPointF(8.6, 8.6), QPointF(15.8, 8.6))
        painter.drawLine(QPointF(12.8, 8.6), QPointF(12.8, 11.6))
        painter.drawLine(QPointF(15.4, 8.6), QPointF(15.4, 11.0))
    elif name == "eye":
        eye = QPainterPath()
        eye.moveTo(1.8, 9.0)
        eye.quadTo(9.0, 2.8, 16.2, 9.0)
        eye.quadTo(9.0, 15.2, 1.8, 9.0)
        solid("icon")
        painter.drawPath(eye)
        dot("icon_light", 9.0, 9.0, 2.8)
        dot("surface", 9.0, 9.0, 1.3)
    elif name == "fingerprint":
        stroke_pen("icon", 1.55)
        painter.drawArc(QRectF(2.8, 2.6, 12.4, 12.8), 10 * 16, 160 * 16)
        stroke_pen("icon_light", 1.55)
        painter.drawArc(QRectF(5.0, 4.8, 8.0, 10.2), -20 * 16, 200 * 16)
        stroke_pen("icon", 1.55)
        painter.drawArc(QRectF(7.2, 7.2, 3.6, 7.4), -30 * 16, 210 * 16)
        painter.drawLine(QPointF(9.0, 9.4), QPointF(9.0, 14.8))
    elif name == "vault":
        fill("icon", 2.0, 2.4, 14.0, 13.2, 2.6)
        fill("quiet", 1.4, 5.2, 1.6, 2.4, 0.7)
        fill("quiet", 1.4, 10.6, 1.6, 2.4, 0.7)
        stroke_pen("icon_light", 1.7)
        painter.drawEllipse(QRectF(6.2, 6.2, 5.6, 5.6))
        dot("icon_light", 9.0, 9.0, 1.1)
    elif name == "award":
        ribbon = QPolygonF([
            QPointF(6.0, 10.0),
            QPointF(4.4, 16.0),
            QPointF(7.4, 14.5),
            QPointF(9.0, 15.8),
            QPointF(10.6, 14.5),
            QPointF(13.6, 16.0),
            QPointF(12.0, 10.0),
        ])
        solid("icon_light")
        painter.drawPolygon(ribbon)
        dot("icon", 9.0, 6.8, 4.6)
        dot("surface", 9.0, 6.8, 1.8)
    elif name == "graduation":
        cap = QPolygonF([
            QPointF(9.0, 3.0),
            QPointF(16.4, 6.8),
            QPointF(9.0, 10.6),
            QPointF(1.6, 6.8),
        ])
        solid("icon_light")
        painter.drawPolygon(cap)
        band = QPainterPath()
        band.moveTo(4.8, 8.8)
        band.lineTo(4.8, 12.6)
        band.quadTo(9.0, 15.2, 13.2, 12.6)
        band.lineTo(13.2, 8.8)
        band.lineTo(9.0, 11.0)
        band.closeSubpath()
        solid("icon")
        painter.drawPath(band)
        stroke_pen("quiet", 1.5)
        painter.drawLine(QPointF(15.2, 7.6), QPointF(15.2, 12.8))
    elif name == "cloud":
        solid("icon_light")
        painter.drawEllipse(QRectF(5.2, 3.8, 7.2, 7.2))
        solid("icon")
        painter.drawEllipse(QRectF(2.0, 7.4, 6.2, 6.2))
        painter.drawEllipse(QRectF(9.4, 6.8, 6.6, 6.8))
        fill("icon", 4.6, 9.2, 8.6, 4.4, 1.5)
    elif name == "cube":
        top = QPolygonF([QPointF(9.0, 2.2), QPointF(15.4, 5.6), QPointF(9.0, 9.0), QPointF(2.6, 5.6)])
        left = QPolygonF([QPointF(2.6, 5.6), QPointF(9.0, 9.0), QPointF(9.0, 15.8), QPointF(2.6, 12.4)])
        right = QPolygonF([QPointF(15.4, 5.6), QPointF(9.0, 9.0), QPointF(9.0, 15.8), QPointF(15.4, 12.4)])
        solid("icon_light")
        painter.drawPolygon(top)
        solid("icon")
        painter.drawPolygon(left)
        solid("quiet")
        painter.drawPolygon(right)
    elif name == "archive":
        fill("icon_light", 1.8, 3.0, 14.4, 3.6, 1.4)
        fill("icon", 2.8, 7.0, 12.4, 8.0, 1.8)
        fill("surface", 6.8, 9.3, 4.4, 1.5, 0.7)
    elif name == "star":
        pts = QPolygonF([
            QPointF(9.0, 2.0),
            QPointF(11.1, 6.5),
            QPointF(16.0, 7.1),
            QPointF(12.4, 10.5),
            QPointF(13.3, 15.4),
            QPointF(9.0, 13.0),
            QPointF(4.7, 15.4),
            QPointF(5.6, 10.5),
            QPointF(2.0, 7.1),
            QPointF(6.9, 6.5),
        ])
        solid("icon")
        painter.drawPolygon(pts)
    elif name == "heart":
        heart = QPainterPath()
        heart.moveTo(9.0, 15.2)
        heart.cubicTo(2.4, 11.2, 2.0, 6.8, 4.2, 4.4)
        heart.cubicTo(5.8, 2.7, 8.1, 3.4, 9.0, 5.2)
        heart.cubicTo(9.9, 3.4, 12.2, 2.7, 13.8, 4.4)
        heart.cubicTo(16.0, 6.8, 15.6, 11.2, 9.0, 15.2)
        solid("icon")
        painter.drawPath(heart)
    elif name == "bolt":
        bolt = QPolygonF([
            QPointF(10.4, 1.8),
            QPointF(4.2, 9.8),
            QPointF(8.6, 9.8),
            QPointF(7.4, 16.2),
            QPointF(13.8, 8.0),
            QPointF(9.4, 8.0),
        ])
        solid("icon_light")
        painter.drawPolygon(bolt)
    elif name == "flame":
        outer = QPainterPath()
        outer.moveTo(9.4, 1.8)
        outer.cubicTo(13.6, 5.4, 14.8, 8.6, 14.2, 11.8)
        outer.cubicTo(13.6, 14.6, 11.5, 16.0, 9.0, 16.0)
        outer.cubicTo(6.0, 16.0, 3.8, 14.0, 3.8, 11.0)
        outer.cubicTo(3.8, 8.4, 5.2, 6.6, 6.6, 5.6)
        outer.cubicTo(6.4, 7.2, 7.2, 8.0, 7.6, 8.2)
        outer.cubicTo(7.4, 5.8, 8.2, 3.4, 9.4, 1.8)
        solid("icon")
        painter.drawPath(outer)
        inner = QPainterPath()
        inner.moveTo(9.2, 8.4)
        inner.cubicTo(11.4, 10.2, 11.4, 13.8, 9.0, 14.6)
        inner.cubicTo(6.8, 13.8, 6.8, 10.8, 9.2, 8.4)
        solid("icon_light")
        painter.drawPath(inner)
    elif name == "bookmark":
        bm = QPainterPath()
        bm.moveTo(4.4, 3.8)
        bm.quadTo(4.4, 2.2, 6.0, 2.2)
        bm.lineTo(12.0, 2.2)
        bm.quadTo(13.6, 2.2, 13.6, 3.8)
        bm.lineTo(13.6, 15.6)
        bm.lineTo(9.0, 12.4)
        bm.lineTo(4.4, 15.6)
        bm.closeSubpath()
        solid("icon")
        painter.drawPath(bm)
    elif name == "flag":
        fill("quiet", 3.4, 2.2, 1.8, 13.8, 0.8)
        banner = QPainterPath()
        banner.moveTo(5.0, 2.8)
        banner.quadTo(9.6, 1.8, 14.6, 3.6)
        banner.lineTo(14.6, 10.2)
        banner.quadTo(9.6, 8.6, 5.0, 9.8)
        banner.closeSubpath()
        solid("icon")
        painter.drawPath(banner)
    elif name == "trophy":
        stroke_pen("icon_light", 1.7)
        painter.drawArc(QRectF(2.2, 4.0, 4.4, 5.0), 90 * 16, 180 * 16)
        painter.drawArc(QRectF(11.4, 4.0, 4.4, 5.0), -90 * 16, 180 * 16)
        cup = QPainterPath()
        cup.moveTo(4.6, 2.8)
        cup.lineTo(13.4, 2.8)
        cup.lineTo(12.6, 8.6)
        cup.quadTo(12.2, 11.4, 9.0, 11.6)
        cup.quadTo(5.8, 11.4, 5.4, 8.6)
        cup.closeSubpath()
        solid("icon")
        painter.drawPath(cup)
        fill("icon_light", 8.0, 11.4, 2.0, 2.6, 0.5)
        fill("icon_light", 5.4, 13.8, 7.2, 1.8, 0.8)
    elif name == "crown":
        crown = QPolygonF([
            QPointF(2.2, 5.6),
            QPointF(5.8, 9.2),
            QPointF(9.0, 3.8),
            QPointF(12.2, 9.2),
            QPointF(15.8, 5.6),
            QPointF(14.4, 13.2),
            QPointF(3.6, 13.2),
        ])
        solid("icon")
        painter.drawPolygon(crown)
        fill("icon_light", 3.4, 13.4, 11.2, 2.0, 0.9)
        dot("icon_light", 9.0, 3.5, 1.1)
    elif name == "diamond":
        top = QPolygonF([QPointF(5.0, 3.0), QPointF(13.0, 3.0), QPointF(16.0, 7.2), QPointF(2.0, 7.2)])
        bot_l = QPolygonF([QPointF(2.0, 7.2), QPointF(9.0, 7.2), QPointF(9.0, 15.6)])
        bot_r = QPolygonF([QPointF(9.0, 7.2), QPointF(16.0, 7.2), QPointF(9.0, 15.6)])
        solid("icon_light")
        painter.drawPolygon(top)
        solid("icon")
        painter.drawPolygon(bot_l)
        solid("quiet")
        painter.drawPolygon(bot_r)
    elif name == "rocket":
        fin_l = QPolygonF([QPointF(5.6, 9.2), QPointF(2.6, 10.0), QPointF(4.4, 12.2)])
        fin_r = QPolygonF([QPointF(8.8, 12.4), QPointF(8.0, 15.4), QPointF(5.8, 13.6)])
        solid("quiet")
        painter.drawPolygon(fin_l)
        painter.drawPolygon(fin_r)
        body = QPainterPath()
        body.moveTo(15.4, 2.6)
        body.cubicTo(11.4, 2.8, 7.8, 5.4, 5.2, 9.6)
        body.lineTo(8.4, 12.8)
        body.cubicTo(12.6, 10.2, 15.2, 6.6, 15.4, 2.6)
        solid("icon")
        painter.drawPath(body)
        dot("surface", 10.8, 7.2, 1.45)
        dot("icon_light", 3.4, 14.6, 1.4)
    elif name == "compass":
        stroke_pen("icon", 1.8)
        painter.drawEllipse(QRectF(2.2, 2.2, 13.6, 13.6))
        north = QPolygonF([QPointF(12.2, 5.8), QPointF(10.0, 10.0), QPointF(8.0, 8.0)])
        south = QPolygonF([QPointF(5.8, 12.2), QPointF(10.0, 10.0), QPointF(8.0, 8.0)])
        solid("icon_light")
        painter.drawPolygon(north)
        solid("quiet")
        painter.drawPolygon(south)
    elif name == "map":
        p1 = QPolygonF([QPointF(2.0, 4.4), QPointF(6.5, 2.8), QPointF(6.5, 13.8), QPointF(2.0, 15.4)])
        p2 = QPolygonF([QPointF(6.5, 2.8), QPointF(11.5, 4.4), QPointF(11.5, 15.4), QPointF(6.5, 13.8)])
        p3 = QPolygonF([QPointF(11.5, 4.4), QPointF(16.0, 2.8), QPointF(16.0, 13.8), QPointF(11.5, 15.4)])
        solid("icon")
        painter.drawPolygon(p1)
        solid("icon_light")
        painter.drawPolygon(p2)
        solid("quiet")
        painter.drawPolygon(p3)
    elif name == "plane":
        plane = QPolygonF([
            QPointF(9.0, 1.8),
            QPointF(10.5, 6.4),
            QPointF(16.0, 9.6),
            QPointF(16.0, 11.4),
            QPointF(10.4, 9.8),
            QPointF(10.2, 13.4),
            QPointF(12.4, 14.9),
            QPointF(12.4, 16.0),
            QPointF(9.0, 15.0),
            QPointF(5.6, 16.0),
            QPointF(5.6, 14.9),
            QPointF(7.8, 13.4),
            QPointF(7.6, 9.8),
            QPointF(2.0, 11.4),
            QPointF(2.0, 9.6),
            QPointF(7.5, 6.4),
        ])
        solid("icon")
        painter.drawPolygon(plane)
    elif name == "sun":
        dot("icon_light", 9.0, 9.0, 3.6)
        stroke_pen("icon", 1.7)
        for deg in range(0, 360, 45):
            rad = math.radians(deg)
            painter.drawLine(
                QPointF(9.0 + 5.2 * math.cos(rad), 9.0 + 5.2 * math.sin(rad)),
                QPointF(9.0 + 6.9 * math.cos(rad), 9.0 + 6.9 * math.sin(rad)),
            )
    elif name == "moon":
        outer = QPainterPath()
        outer.addEllipse(QRectF(2.8, 2.4, 12.6, 12.6))
        cut = QPainterPath()
        cut.addEllipse(QRectF(6.6, 1.4, 11.2, 11.2))
        solid("icon")
        painter.drawPath(outer.subtracted(cut))
    elif name == "leaf":
        leaf = QPainterPath()
        leaf.moveTo(3.2, 14.8)
        leaf.cubicTo(2.4, 8.2, 6.6, 3.0, 15.0, 2.6)
        leaf.cubicTo(14.8, 11.0, 9.8, 15.2, 3.2, 14.8)
        solid("icon")
        painter.drawPath(leaf)
        stroke_pen("surface", 1.4)
        vein = QPainterPath()
        vein.moveTo(3.6, 14.4)
        vein.quadTo(8.2, 9.6, 12.2, 5.8)
        painter.drawPath(vein)
    elif name == "coffee":
        stroke_pen("icon_light", 1.4)
        painter.drawLine(QPointF(6.0, 2.4), QPointF(6.0, 4.6))
        painter.drawLine(QPointF(9.2, 2.0), QPointF(9.2, 4.6))
        stroke_pen("icon", 1.75)
        painter.drawArc(QRectF(11.0, 7.2, 4.8, 4.8), -90 * 16, 180 * 16)
        fill("icon", 2.4, 6.2, 10.6, 9.2, 2.4)
        fill("icon_light", 4.0, 7.6, 7.4, 1.6, 0.8)
    elif name == "shopping":
        stroke_pen("icon_light", 1.8)
        painter.drawArc(QRectF(6.0, 2.2, 6.0, 6.2), 0, 180 * 16)
        bag = QPolygonF([
            QPointF(3.2, 6.0),
            QPointF(14.8, 6.0),
            QPointF(15.6, 15.6),
            QPointF(2.4, 15.6),
        ])
        solid("icon")
        painter.drawPolygon(bag)
        dot("surface", 6.5, 8.6, 0.9)
        dot("surface", 11.5, 8.6, 0.9)
    elif name == "shield":
        sh = QPainterPath()
        sh.moveTo(9.0, 2.0)
        sh.lineTo(14.8, 4.4)
        sh.lineTo(14.8, 9.2)
        sh.cubicTo(14.8, 12.8, 11.9, 14.9, 9.0, 16.0)
        sh.cubicTo(6.1, 14.9, 3.2, 12.8, 3.2, 9.2)
        sh.lineTo(3.2, 4.4)
        sh.closeSubpath()
        solid("icon")
        painter.drawPath(sh)
        stroke_pen("icon_light", 1.7)
        chk = QPainterPath()
        chk.moveTo(6.4, 9.2)
        chk.lineTo(8.3, 11.1)
        chk.lineTo(11.8, 7.2)
        painter.drawPath(chk)
    elif name == "apps":
        for x, y in ((2.5, 2.5), (9.8, 2.5), (2.5, 9.8), (9.8, 9.8)):
            fill("icon", x, y, 5.7, 5.7, 1.5)
    elif name == "link":
        stroke_pen("icon_light", 1.8)
        painter.drawRoundedRect(QRectF(3.0, 8.5, 6.5, 6.5), 1.5, 1.5)
        painter.drawLine(9.5, 8.5, 14.5, 3.5)
        painter.drawLine(10.0, 3.5, 14.5, 3.5)
        painter.drawLine(14.5, 3.5, 14.5, 8.0)
    elif name == "brand":
        fill("icon", 1.5, 1.5, 23.0, 23.0, 6.0)
        fill("#EDF5FF", 5.5, 7.5, 7.0, 4.5, 1.5)
        fill("#EDF5FF", 5.5, 9.8, 15.0, 9.2, 2.2)
        fill("#9AC7FF", 6.8, 12.0, 12.4, 5.8, 1.5)

    painter.end()
    return QIcon(pixmap)


class SidebarIconDialog(QDialog):
    """Dialog to customize a sidebar icon and color."""

    def __init__(
        self, browser, title: str, current_icon: str, current_color: str | None,
        default_icon: str, detail: str | None = None,
    ):
        super().__init__(browser)
        self.browser = browser
        self.default_icon = default_icon
        self.selected_icon = current_icon if current_icon in SIDEBAR_ICON_KEYS else default_icon
        self.selected_color = current_color
        self.reset_requested = False

        c = browser.colors
        self.setWindowTitle(f"Customize “{title}”")
        self.setModal(True)
        self.setFixedWidth(420)
        self.setStyleSheet(f"""
            QDialog {{
                background: {c["window"]};
                color: {c["text"]};
            }}
            QLabel {{
                color: {c["text"]};
                background: transparent;
            }}
            QLabel[muted="true"] {{
                color: {c["muted"]};
                font-size: 11px;
            }}
            QLabel[section="true"] {{
                color: {c["quiet"]};
                font-size: 10px;
                font-weight: 700;
                letter-spacing: 0.6px;
            }}
            QLabel[category="true"] {{
                color: {c["muted"]};
                font-size: 11px;
                font-weight: 600;
                padding-top: 4px;
            }}
            QLineEdit[kind="icon-search"] {{
                background: {c["surface"]};
                color: {c["text"]};
                border: 1px solid {c["line"]};
                border-radius: 7px;
                padding: 5px 10px;
                font-size: 12px;
            }}
            QLineEdit[kind="icon-search"]:focus {{
                border: 1px solid {c["accent"]};
            }}
            QScrollArea[kind="icon-scroll"] {{
                background: transparent;
                border: none;
            }}
            QScrollArea[kind="icon-scroll"] QScrollBar:vertical {{
                background: transparent;
                width: 7px;
                margin: 2px 0px;
            }}
            QScrollArea[kind="icon-scroll"] QScrollBar::handle:vertical {{
                background: {c["line"]};
                border-radius: 3px;
                min-height: 24px;
            }}
            QScrollArea[kind="icon-scroll"] QScrollBar::add-line:vertical,
            QScrollArea[kind="icon-scroll"] QScrollBar::sub-line:vertical {{
                height: 0px;
            }}
            QPushButton[kind="icon-choice"] {{
                background: {c["surface"]};
                border: 1px solid {c["line"]};
                border-radius: 8px;
                padding: 4px;
            }}
            QPushButton[kind="icon-choice"]:hover {{
                background: {c["sidebar_hover"]};
            }}
            QPushButton[kind="icon-choice"][selected="true"] {{
                background: {c["sidebar_active"]};
                border: 1.5px solid {c["accent"]};
            }}
            QPushButton[kind="action"] {{
                background: {c["surface"]};
                color: {c["text"]};
                border: 1px solid {c["line"]};
                border-radius: 7px;
                padding: 5px 12px;
                font-size: 12px;
            }}
            QPushButton[kind="action"]:hover {{
                background: {c["sidebar_hover"]};
            }}
            QPushButton[kind="color-custom"] {{
                background: {c["surface"]};
                color: {c["text"]};
                border: 1px solid {c["line"]};
                border-radius: 7px;
                padding: 0px;
                font-size: 13px;
            }}
            QPushButton[kind="color-custom"]:hover {{
                background: {c["sidebar_hover"]};
            }}
            QPushButton[kind="primary"] {{
                background: {c["accent"]};
                color: {c["selected_text"]};
                border: none;
                border-radius: 7px;
                padding: 5px 14px;
                font-size: 12px;
                font-weight: 600;
            }}
            QPushButton[kind="primary"]:hover {{
                background: {c["accent_hover"]};
            }}
        """)

        layout = QVBoxLayout(self)
        layout.setContentsMargins(16, 16, 16, 16)
        layout.setSpacing(10)

        # Live preview header
        preview_card = QFrame(self)
        preview_card.setStyleSheet(
            f"background: {c['surface']}; border: 1px solid {c['line']}; border-radius: 10px;"
        )
        preview_row = QHBoxLayout(preview_card)
        preview_row.setContentsMargins(12, 10, 12, 10)
        preview_row.setSpacing(10)
        self._preview_icon = QLabel(preview_card)
        self._preview_icon.setFixedSize(28, 28)
        self._preview_icon.setAlignment(Qt.AlignmentFlag.AlignCenter)
        self._preview_icon.setStyleSheet("border: none; background: transparent;")
        preview_row.addWidget(self._preview_icon)
        meta_col = QVBoxLayout()
        meta_col.setContentsMargins(0, 0, 0, 0)
        meta_col.setSpacing(1)
        title_lbl = QLabel(title, preview_card)
        title_lbl.setStyleSheet("font-size: 13px; font-weight: 600; border: none; background: transparent;")
        meta_col.addWidget(title_lbl)
        if detail is not None:
            detail_lbl = QLabel(detail, preview_card)
            detail_lbl.setProperty("muted", True)
            detail_lbl.setStyleSheet(f"color: {c['muted']}; font-size: 11px; border: none; background: transparent;")
            meta_col.addWidget(detail_lbl)
        preview_row.addLayout(meta_col, 1)
        self._preview_icon_name = QLabel(preview_card)
        self._preview_icon_name.setStyleSheet(
            f"color: {c['muted']}; font-size: 11px; border: none; background: transparent;"
        )
        preview_row.addWidget(self._preview_icon_name)
        layout.addWidget(preview_card)

        # Color picker row
        color_lbl = QLabel("COLOR", self)
        color_lbl.setProperty("section", True)
        layout.addWidget(color_lbl)

        color_row = QHBoxLayout()
        color_row.setContentsMargins(0, 0, 0, 0)
        color_row.setSpacing(6)
        self._color_buttons: list[tuple[str | None, QPushButton]] = []
        for hex_val, label in SIDEBAR_COLOR_PRESETS:
            sw = QPushButton(self)
            sw.setAttribute(Qt.WidgetAttribute.WA_LayoutUsesWidgetRect, True)
            sw.setFixedSize(22, 22)
            sw.setCursor(Qt.CursorShape.PointingHandCursor)
            sw.setToolTip(label)
            sw.clicked.connect(lambda _c=False, v=hex_val: self._select_color(v))
            color_row.addWidget(sw)
            self._color_buttons.append((hex_val, sw))

        custom_btn = QPushButton("…", self)
        custom_btn.setProperty("kind", "color-custom")
        custom_btn.setAttribute(Qt.WidgetAttribute.WA_LayoutUsesWidgetRect, True)
        custom_btn.setFixedSize(28, 22)
        custom_btn.setToolTip("Pick Custom Color…")
        custom_btn.setCursor(Qt.CursorShape.PointingHandCursor)
        custom_btn.clicked.connect(self._pick_custom_color)
        color_row.addWidget(custom_btn)
        self._custom_color_btn = custom_btn
        color_row.addStretch(1)
        layout.addLayout(color_row)

        # Icon section header + search filter
        icon_hdr = QHBoxLayout()
        icon_hdr.setContentsMargins(0, 2, 0, 0)
        icon_lbl = QLabel("ICON", self)
        icon_lbl.setProperty("section", True)
        icon_hdr.addWidget(icon_lbl)
        icon_hdr.addStretch(1)
        self._icon_count_lbl = QLabel(f"{len(SIDEBAR_ICON_CHOICES)} icons", self)
        self._icon_count_lbl.setProperty("muted", True)
        icon_hdr.addWidget(self._icon_count_lbl)
        layout.addLayout(icon_hdr)

        self._search_input = QLineEdit(self)
        self._search_input.setProperty("kind", "icon-search")
        self._search_input.setPlaceholderText("Search icons…")
        self._search_input.setClearButtonEnabled(True)
        self._search_input.textChanged.connect(self._filter_icons)
        layout.addWidget(self._search_input)

        # Scrollable categorized icon grid
        self._icon_scroll = QScrollArea(self)
        self._icon_scroll.setProperty("kind", "icon-scroll")
        self._icon_scroll.setWidgetResizable(True)
        self._icon_scroll.setHorizontalScrollBarPolicy(Qt.ScrollBarPolicy.ScrollBarAlwaysOff)
        self._icon_scroll.setFixedHeight(282)

        scroll_content = QWidget(self._icon_scroll)
        scroll_content.setStyleSheet("background: transparent;")
        scroll_layout = QVBoxLayout(scroll_content)
        scroll_layout.setContentsMargins(0, 0, 6, 4)
        scroll_layout.setSpacing(6)

        self._icon_cols = 7
        self._icon_buttons: dict[str, QPushButton] = {}
        self._category_sections: list[tuple[str, QWidget, QGridLayout, list[tuple[str, str, QPushButton]]]] = []
        for cat_name, items in SIDEBAR_ICON_CATEGORIES:
            sec = QWidget(scroll_content)
            sec.setStyleSheet("background: transparent;")
            sec_layout = QVBoxLayout(sec)
            sec_layout.setContentsMargins(0, 0, 0, 2)
            sec_layout.setSpacing(5)

            cat_lbl = QLabel(cat_name, sec)
            cat_lbl.setProperty("category", True)
            sec_layout.addWidget(cat_lbl)

            grid = QGridLayout()
            grid.setContentsMargins(0, 0, 0, 0)
            grid.setHorizontalSpacing(6)
            grid.setVerticalSpacing(6)
            grid.setAlignment(Qt.AlignmentFlag.AlignLeft | Qt.AlignmentFlag.AlignTop)

            sec_entries: list[tuple[str, str, QPushButton]] = []
            for idx, (key, label) in enumerate(items):
                btn = QPushButton(sec)
                btn.setProperty("kind", "icon-choice")
                btn.setAttribute(Qt.WidgetAttribute.WA_LayoutUsesWidgetRect, True)
                btn.setFixedSize(46, 38)
                btn.setIconSize(QSize(20, 20))
                btn.setToolTip(label)
                btn.setCursor(Qt.CursorShape.PointingHandCursor)
                btn.clicked.connect(lambda _c=False, k=key: self._select_icon(k))
                grid.addWidget(btn, idx // self._icon_cols, idx % self._icon_cols)
                self._icon_buttons[key] = btn
                sec_entries.append((key, label, btn))

            sec_layout.addLayout(grid)
            scroll_layout.addWidget(sec)
            self._category_sections.append((cat_name, sec, grid, sec_entries))

        self._empty_lbl = QLabel("No matching icons", scroll_content)
        self._empty_lbl.setProperty("muted", True)
        self._empty_lbl.setAlignment(Qt.AlignmentFlag.AlignCenter)
        self._empty_lbl.setContentsMargins(0, 28, 0, 28)
        self._empty_lbl.setVisible(False)
        scroll_layout.addWidget(self._empty_lbl)
        scroll_layout.addStretch(1)

        self._icon_scroll.setWidget(scroll_content)
        layout.addWidget(self._icon_scroll)

        # Action bar
        btn_row = QHBoxLayout()
        btn_row.setContentsMargins(0, 4, 0, 0)
        btn_row.setSpacing(8)
        reset_btn = QPushButton("Reset", self)
        reset_btn.setProperty("kind", "action")
        reset_btn.setCursor(Qt.CursorShape.PointingHandCursor)
        reset_btn.clicked.connect(self._on_reset)
        cancel_btn = QPushButton("Cancel", self)
        cancel_btn.setProperty("kind", "action")
        cancel_btn.setCursor(Qt.CursorShape.PointingHandCursor)
        cancel_btn.clicked.connect(self.reject)
        save_btn = QPushButton("Apply", self)
        save_btn.setProperty("kind", "primary")
        save_btn.setCursor(Qt.CursorShape.PointingHandCursor)
        save_btn.setDefault(True)
        save_btn.clicked.connect(self.accept)
        btn_row.addWidget(reset_btn)
        btn_row.addStretch(1)
        btn_row.addWidget(cancel_btn)
        btn_row.addWidget(save_btn)
        layout.addLayout(btn_row)

        self._refresh_visuals()
        sel_btn = self._icon_buttons.get(self.selected_icon)
        if sel_btn is not None:
            QTimer.singleShot(0, lambda b=sel_btn: self._icon_scroll.ensureWidgetVisible(b, 0, 24))

    def _filter_icons(self, query: str):
        tokens = [t for t in query.strip().lower().split() if t]
        total = len(SIDEBAR_ICON_CHOICES)
        shown = 0
        for cat_name, sec, grid, entries in self._category_sections:
            while grid.count():
                grid.takeAt(0)
            cat_l = cat_name.lower()
            visible_btns: list[QPushButton] = []
            for key, label, btn in entries:
                haystack = f"{key.replace('_', ' ')} {label} {cat_l}".lower()
                matched = all(tok in haystack for tok in tokens)
                btn.setVisible(matched)
                if matched:
                    visible_btns.append(btn)
            for idx, btn in enumerate(visible_btns):
                grid.addWidget(btn, idx // self._icon_cols, idx % self._icon_cols)
            sec.setVisible(bool(visible_btns))
            shown += len(visible_btns)
        self._empty_lbl.setVisible(shown == 0)
        self._icon_count_lbl.setText(f"{total} icons" if not tokens else f"{shown} of {total}")

    def _select_color(self, hex_val: str | None):
        self.selected_color = hex_val
        self.reset_requested = False
        self._refresh_visuals()

    def _pick_custom_color(self):
        initial = QColor(self.selected_color) if self.selected_color else QColor(self.browser.colors["icon"])
        chosen = QColorDialog.getColor(initial, self, "Choose Icon Color")
        if chosen.isValid():
            self._select_color(chosen.name())

    def _select_icon(self, key: str):
        self.selected_icon = key
        self.reset_requested = False
        self._refresh_visuals()

    def _on_reset(self):
        self.reset_requested = True
        self.selected_icon = self.default_icon
        self.selected_color = None
        self.accept()

    def _refresh_visuals(self):
        c = self.browser.colors
        preview_ic = make_icon(self.selected_icon, c, tint=self.selected_color)
        self._preview_icon.setPixmap(preview_ic.pixmap(24, 24))
        self._preview_icon_name.setText(SIDEBAR_ICON_LABELS.get(self.selected_icon, self.selected_icon))

        preset_matched = False
        for hex_val, sw in self._color_buttons:
            is_sel = (hex_val is None and self.selected_color is None) or (
                hex_val is not None and self.selected_color is not None
                and hex_val.lower() == self.selected_color.lower()
            )
            if is_sel:
                preset_matched = True
            fill_col = c["icon"] if hex_val is None else hex_val
            ring = c["text"] if is_sel else c["line"]
            border_w = "2px" if is_sel else "1px"
            sw.setStyleSheet(
                f"background: {fill_col}; border: {border_w} solid {ring}; border-radius: 11px;"
            )

        if self.selected_color and not preset_matched:
            self._custom_color_btn.setStyleSheet(
                f"background: {self.selected_color}; color: #FFFFFF; border: 2px solid {c['text']}; border-radius: 7px; font-weight: 700;"
            )
        else:
            self._custom_color_btn.setStyleSheet("")

        for key, btn in self._icon_buttons.items():
            btn.setIcon(make_icon(key, c, tint=self.selected_color))
            is_sel = key == self.selected_icon
            if btn.property("selected") != is_sel:
                btn.setProperty("selected", is_sel)
                style = btn.style()
                if style is not None:
                    style.unpolish(btn)
                    style.polish(btn)


class _ResizeSplitter(SplitResizeSplitter):
    def __init__(self, browser, parent=None):
        super().__init__(
            Qt.Orientation.Horizontal,
            parent,
            color_provider=lambda: browser.colors,
            handle_width=12,
            pill_thickness=4,
        )
        self.browser = browser


class SidebarButton(ResponsiveButton):
    """Sidebar button supporting vertical drag-and-drop reordering."""

    def __init__(
        self,
        text: str,
        *,
        sidebar: "SidebarWidget",
        section: str,
        item_key: str,
        icon_name: str | None = None,
        parent: QWidget | None = None,
        icon_size: int = 16,
        compact_width: int = 34,
        custom_icon: QIcon | None = None,
    ):
        super().__init__(
            text,
            icon_name=icon_name,
            parent=parent,
            icon_size=icon_size,
            compact_width=compact_width,
            custom_icon=custom_icon,
        )
        self.sidebar_widget = sidebar
        self.sidebar_section = section
        self.sidebar_item_key = item_key
        self._drag_start_global: QPoint | None = None
        self._dragging_reorder: bool = False

    def mousePressEvent(self, event):
        if event.button() == Qt.MouseButton.LeftButton:
            self._drag_start_global = event.globalPosition().toPoint()
            self._dragging_reorder = False
        super().mousePressEvent(event)

    def mouseMoveEvent(self, event):
        if (event.buttons() & Qt.MouseButton.LeftButton) and self._drag_start_global is not None:
            global_pos = event.globalPosition().toPoint()
            if not self._dragging_reorder:
                if (global_pos - self._drag_start_global).manhattanLength() >= QApplication.startDragDistance():
                    if self.sidebar_widget.can_reorder_button(self):
                        self._dragging_reorder = True
                        self.setDown(False)
                        self.sidebar_widget.begin_button_reorder(self, global_pos)
                        event.accept()
                        return
            else:
                self.sidebar_widget.update_button_reorder(global_pos)
                event.accept()
                return
        super().mouseMoveEvent(event)

    def mouseReleaseEvent(self, event):
        if self._dragging_reorder:
            self._dragging_reorder = False
            self._drag_start_global = None
            self.setDown(False)
            self.sidebar_widget.finish_button_reorder(event.globalPosition().toPoint())
            event.accept()
            return
        self._drag_start_global = None
        super().mouseReleaseEvent(event)

    def keyPressEvent(self, event):
        if self._dragging_reorder and event.key() == Qt.Key.Key_Escape:
            self._dragging_reorder = False
            self._drag_start_global = None
            self.sidebar_widget.cancel_button_reorder()
            event.accept()
            return
        super().keyPressEvent(event)

    def hideEvent(self, event):
        if self._dragging_reorder:
            self._dragging_reorder = False
            self._drag_start_global = None
            self.sidebar_widget.cancel_button_reorder()
        super().hideEvent(event)


class SidebarWidget(QFrame):
    """Sidebar supporting folder drag-and-drop pinning, button reordering, and responsive icon-only mode."""

    COLLAPSED_WIDTH = 62

    def __init__(self, browser):
        super().__init__(browser)
        self.browser = browser
        self.setObjectName("SidebarPanel")
        self.setAttribute(Qt.WidgetAttribute.WA_StyledBackground, True)
        self.setAcceptDrops(True)
        self._drop_active = False
        self._compact_mode = False
        self._compact_sync_timer = QTimer(self)
        self._compact_sync_timer.setSingleShot(True)
        self._compact_sync_timer.setInterval(0)
        self._compact_sync_timer.timeout.connect(self.sync_compact_mode)
        self._drag_btn: SidebarButton | None = None
        self._drag_section: str | None = None
        self._drag_insert_index: int = -1
        self._drag_grab_offset_y: int = 0
        self._drag_ghost: QLabel | None = None
        self._drop_indicator: QFrame | None = None
        self._override_cursor_active: bool = False
        self._drag_scroll_timer = QTimer(self)
        self._drag_scroll_timer.setInterval(30)
        self._drag_scroll_timer.timeout.connect(self._tick_drag_autoscroll)

    def _visible_section_buttons(self, section: str) -> list[SidebarButton]:
        result: list[SidebarButton] = []
        for btn in self.browser._sidebar_section_buttons.get(section, []):
            try:
                if not btn.isHidden():
                    result.append(btn)
            except RuntimeError:
                pass
        return result

    def can_reorder_button(self, btn: SidebarButton) -> bool:
        return len(self._visible_section_buttons(btn.sidebar_section)) >= 2

    def begin_button_reorder(self, btn: SidebarButton, global_pos: QPoint) -> None:
        self.cancel_button_reorder()
        if not self.can_reorder_button(btn):
            return
        self._drag_btn = btn
        self._drag_section = btn.sidebar_section
        self._drag_grab_offset_y = max(0, min(btn.height(), btn.mapFromGlobal(global_pos).y()))

        # Subtle floating ghost of the dragged button
        raw = btn.grab()
        ghost_pix = QPixmap(raw.size())
        ghost_pix.setDevicePixelRatio(raw.devicePixelRatio())
        ghost_pix.fill(Qt.GlobalColor.transparent)
        painter = QPainter(ghost_pix)
        painter.setOpacity(0.78)
        painter.drawPixmap(0, 0, raw)
        painter.end()

        if self._drag_ghost is None:
            self._drag_ghost = QLabel(self)
            self._drag_ghost.setAttribute(Qt.WidgetAttribute.WA_TransparentForMouseEvents, True)
            self._drag_ghost.setStyleSheet("background: transparent; border: none;")
        self._drag_ghost.setPixmap(ghost_pix)
        self._drag_ghost.resize(btn.size())
        self._drag_ghost.show()
        self._drag_ghost.raise_()

        if self._drop_indicator is None:
            self._drop_indicator = QFrame(self)
            self._drop_indicator.setObjectName("SidebarDropIndicator")
            self._drop_indicator.setFrameShape(QFrame.Shape.NoFrame)
            self._drop_indicator.setAttribute(Qt.WidgetAttribute.WA_StyledBackground, True)
            self._drop_indicator.setAttribute(Qt.WidgetAttribute.WA_TransparentForMouseEvents, True)
            self._drop_indicator.setFixedHeight(2)
        self._drop_indicator.show()
        self._drop_indicator.raise_()

        btn.setProperty("dragging", True)
        style = btn.style()
        if style is not None:
            style.unpolish(btn)
            style.polish(btn)

        if not self._override_cursor_active:
            QApplication.setOverrideCursor(Qt.CursorShape.ClosedHandCursor)
            self._override_cursor_active = True

        if self._drag_section != "configurations":
            self._drag_scroll_timer.start()

        self.update_button_reorder(global_pos)

    def _tick_drag_autoscroll(self) -> None:
        if self._drag_btn is None or self._drag_section == "configurations":
            self._drag_scroll_timer.stop()
            return
        scroll = getattr(self.browser, "sidebar_scroll", None)
        if scroll is None:
            return
        try:
            vp = scroll.viewport()
            bar = scroll.verticalScrollBar()
            if bar.maximum() <= 0:
                return
            local_vp = vp.mapFromGlobal(QCursor.pos())
            edge = 24
            step = 0
            if local_vp.y() < edge:
                step = -max(3, (edge - local_vp.y()) // 3)
            elif local_vp.y() > vp.height() - edge:
                step = max(3, (local_vp.y() - (vp.height() - edge)) // 3)
            if step != 0:
                prev = bar.value()
                bar.setValue(prev + step)
                if bar.value() != prev:
                    self.update_button_reorder(QCursor.pos())
        except RuntimeError:
            self._drag_scroll_timer.stop()

    def update_button_reorder(self, global_pos: QPoint) -> None:
        if self._drag_btn is None or not self._drag_section:
            return
        buttons = self._visible_section_buttons(self._drag_section)
        if len(buttons) < 2:
            self.cancel_button_reorder()
            return

        local_pos = self.mapFromGlobal(global_pos)
        y = local_pos.y()

        insert_idx = len(buttons)
        for idx, b in enumerate(buttons):
            top_y = b.mapTo(self, QPoint(0, 0)).y()
            mid_y = top_y + b.height() / 2.0
            if y < mid_y:
                insert_idx = idx
                break
        self._drag_insert_index = insert_idx

        if insert_idx == 0:
            line_y = buttons[0].mapTo(self, QPoint(0, 0)).y() - 1
        elif insert_idx == len(buttons):
            last_btn = buttons[-1]
            line_y = last_btn.mapTo(self, QPoint(0, 0)).y() + last_btn.height()
        else:
            prev_b = buttons[insert_idx - 1]
            next_b = buttons[insert_idx]
            prev_bot = prev_b.mapTo(self, QPoint(0, 0)).y() + prev_b.height()
            next_top = next_b.mapTo(self, QPoint(0, 0)).y()
            line_y = (prev_bot + next_top) // 2

        btn_left = buttons[0].mapTo(self, QPoint(0, 0)).x()
        btn_width = buttons[0].width()

        if self._drag_section != "configurations":
            scroll = getattr(self.browser, "sidebar_scroll", None)
            if scroll is not None:
                try:
                    vp = scroll.viewport()
                    vp_top = vp.mapTo(self, QPoint(0, 0)).y()
                    vp_bot = vp_top + vp.height()
                    line_y = max(vp_top, min(vp_bot - 2, line_y))
                except RuntimeError:
                    pass

        if self._drop_indicator is not None:
            self._drop_indicator.setGeometry(btn_left + 4, line_y, max(16, btn_width - 8), 2)
            self._drop_indicator.show()
            self._drop_indicator.raise_()

        if self._drag_ghost is not None:
            ghost_y = max(4, min(self.height() - self._drag_ghost.height() - 4, y - self._drag_grab_offset_y))
            self._drag_ghost.move(btn_left, ghost_y)
            self._drag_ghost.show()
            self._drag_ghost.raise_()

    def finish_button_reorder(self, global_pos: QPoint) -> None:
        if self._drag_btn is None or not self._drag_section:
            self.cancel_button_reorder()
            return
        self.update_button_reorder(global_pos)
        section = self._drag_section
        item_key = self._drag_btn.sidebar_item_key
        insert_idx = self._drag_insert_index
        self.cancel_button_reorder()
        if insert_idx >= 0:
            self.browser._reorder_sidebar_item(section, item_key, insert_idx)

    def cancel_button_reorder(self) -> None:
        self._drag_scroll_timer.stop()
        btn = self._drag_btn
        self._drag_btn = None
        self._drag_section = None
        self._drag_insert_index = -1
        if btn is not None:
            try:
                btn.setProperty("dragging", False)
                style = btn.style()
                if style is not None:
                    style.unpolish(btn)
                    style.polish(btn)
            except RuntimeError:
                pass
        if self._drag_ghost is not None:
            self._drag_ghost.hide()
        if self._drop_indicator is not None:
            self._drop_indicator.hide()
        if self._override_cursor_active:
            QApplication.restoreOverrideCursor()
            self._override_cursor_active = False

    def hideEvent(self, event):
        self.cancel_button_reorder()
        super().hideEvent(event)

    def schedule_compact_sync(self):
        if not self._compact_sync_timer.isActive():
            self._compact_sync_timer.start()

    def sync_compact_mode(self):
        w = self.width()
        if w <= 0 or not self.isVisible():
            return
        threshold = self.browser._sidebar_min_expanded_width()
        if not self._compact_mode:
            should_compact = w < threshold or self.browser._sidebar_any_button_collapsed()
        else:
            should_compact = w < threshold + 8
        if should_compact != self._compact_mode:
            self._compact_mode = should_compact
            self.browser._apply_sidebar_compact_mode(should_compact)

    def showEvent(self, event):
        super().showEvent(event)
        self.schedule_compact_sync()

    def resizeEvent(self, event):
        super().resizeEvent(event)
        self.sync_compact_mode()
        self.schedule_compact_sync()

    def mouseDoubleClickEvent(self, event):
        if event.button() == Qt.MouseButton.LeftButton:
            self.browser.toggle_sidebar_width()
            event.accept()
            return
        super().mouseDoubleClickEvent(event)

    def eventFilter(self, obj, event):
        if (
            event.type() == QEvent.Type.MouseButtonDblClick
            and event.button() == Qt.MouseButton.LeftButton
            and not isinstance(obj, QPushButton)
        ):
            child = obj.childAt(event.position().toPoint()) if hasattr(obj, "childAt") else None
            if not isinstance(child, QPushButton):
                self.browser.toggle_sidebar_width()
                return True
        return super().eventFilter(obj, event)

    def _folder_paths(self, mime_data):
        if not mime_data.hasUrls():
            return []
        folders = []
        for url in mime_data.urls():
            if url.isLocalFile():
                path = Path(url.toLocalFile())
                if path.is_dir():
                    folders.append(path)
        return folders

    def _set_drop_active(self, active):
        if self._drop_active != active:
            self._drop_active = active
            self.setProperty("dropActive", active)
            self.style().unpolish(self)
            self.style().polish(self)

    def dragEnterEvent(self, event):
        if self._folder_paths(event.mimeData()):
            self._set_drop_active(True)
            event.acceptProposedAction()
        else:
            event.ignore()

    def dragLeaveEvent(self, _event):
        self._set_drop_active(False)

    def dropEvent(self, event):
        self._set_drop_active(False)
        folders = self._folder_paths(event.mimeData())
        if folders:
            self.browser.add_pins(folders)
            event.acceptProposedAction()
        else:
            event.ignore()


class FileTreeWidget(QTreeWidget):
    """File listing table supporting file/folder drag-and-drop and macOS shortcuts."""

    def __init__(self, browser, parent=None):
        super().__init__(parent)
        self.browser = browser
        self._drag_start_pos = None
        self._pending_single_select = None
        self.setObjectName("FileTree")
        self.setProperty("fileTable", True)
        self.setRootIsDecorated(False)
        self.setItemsExpandable(False)
        self.setUniformRowHeights(True)
        self.setVerticalScrollMode(QAbstractItemView.ScrollMode.ScrollPerItem)
        self.setHorizontalScrollMode(QAbstractItemView.ScrollMode.ScrollPerPixel)
        self.setAlternatingRowColors(True)
        self.setSelectionMode(QAbstractItemView.SelectionMode.ExtendedSelection)
        self.setSelectionBehavior(QAbstractItemView.SelectionBehavior.SelectRows)
        self.setIconSize(QSize(18, 18))
        self.setContextMenuPolicy(Qt.ContextMenuPolicy.CustomContextMenu)
        self.setSortingEnabled(False)
        self.setIndentation(0)
        self.setFrameShape(QFrame.Shape.NoFrame)
        self.setAcceptDrops(True)
        self.viewport().setAcceptDrops(True)
        self._drop_hover_row = None
        self._drop_table_active = False

    def mousePressEvent(self, event):
        self._pending_single_select = None
        if event.button() == Qt.MouseButton.MiddleButton:
            item_widget = self.itemAt(event.position().toPoint())
            if item_widget is not None and self.browser.path is not None:
                name = item_widget.data(0, Qt.ItemDataRole.UserRole)
                entry = self.browser.items.get(name)
                if entry is not None and entry.kind == "Folder":
                    target = self.browser.path / entry.name
                    if target.suffix.lower() not in QUICK_LOOK_DOCUMENT_PACKAGES:
                        self.browser.open_folder_in_new_tab(target, switch=True)
                        event.accept()
                        return
        if event.button() == Qt.MouseButton.LeftButton:
            pos = event.position().toPoint()
            self._drag_start_pos = pos
            item_widget = self.itemAt(pos)
            mods = event.modifiers() & (
                Qt.KeyboardModifier.ShiftModifier
                | Qt.KeyboardModifier.ControlModifier
                | Qt.KeyboardModifier.MetaModifier
            )
            if (
                item_widget is not None
                and item_widget.isSelected()
                and len(self.selectedItems()) > 1
                and not mods
            ):
                self._pending_single_select = item_widget
                event.accept()
                return
        super().mousePressEvent(event)

    def mouseMoveEvent(self, event):
        if (event.buttons() & Qt.MouseButton.LeftButton) and self._drag_start_pos is not None:
            distance = (event.position().toPoint() - self._drag_start_pos).manhattanLength()
            if distance >= QApplication.startDragDistance():
                item_widget = self.itemAt(self._drag_start_pos)
                if item_widget is not None and self.browser.path is not None:
                    drag_rows = self.selectedItems() if item_widget.isSelected() else [item_widget]
                    paths = []
                    for row in drag_rows:
                        name = row.data(0, Qt.ItemDataRole.UserRole)
                        entry = self.browser.items.get(name)
                        if entry is not None:
                            paths.append(self.browser.path / entry.name)
                    self._drag_start_pos = None
                    self._pending_single_select = None
                    if paths:
                        start_file_drag(self, paths, fallback_icon=item_widget.icon(0), allow_move=True)
                        return
        super().mouseMoveEvent(event)

    @staticmethod
    def _extract_drop_paths(mime_data):
        if not mime_data or not mime_data.hasUrls():
            return []
        paths = []
        for url in mime_data.urls():
            if url.isLocalFile():
                p = Path(url.toLocalFile())
                if p.exists() or p.is_symlink():
                    paths.append(p)
        return paths

    def _drop_target_folder_for_pos(self, pos, paths):
        """Return (dest_dir, folder_row_or_None) for a drop at viewport position pos."""
        if self.browser.path is None:
            return None, None
        row = self.itemAt(pos)
        if row is not None:
            name = row.data(0, Qt.ItemDataRole.UserRole)
            entry = self.browser.items.get(name)
            if entry is not None and entry.kind == "Folder":
                candidate = self.browser.path / entry.name
                if candidate.suffix.lower() not in QUICK_LOOK_DOCUMENT_PACKAGES:
                    # Don't drop a folder onto itself
                    if not any(p == candidate or candidate in p.parents for p in paths):
                        return candidate, row
        return self.browser.path, None

    def _clear_drop_highlight(self):
        if self._drop_hover_row is not None:
            row = self._drop_hover_row
            self._drop_hover_row = None
            try:
                for col in range(self.columnCount()):
                    row.setData(col, Qt.ItemDataRole.BackgroundRole, None)
            except RuntimeError:
                pass
        if self._drop_table_active:
            self._drop_table_active = False
            frame = getattr(self.browser, "table_frame", None)
            if frame is not None:
                frame.setProperty("dropActive", False)
                style = frame.style()
                if style is not None:
                    style.unpolish(frame)
                    style.polish(frame)

    def _apply_drop_highlight(self, folder_row, *, is_copy=False):
        if folder_row is not self._drop_hover_row:
            if self._drop_hover_row is not None:
                try:
                    for col in range(self.columnCount()):
                        self._drop_hover_row.setData(col, Qt.ItemDataRole.BackgroundRole, None)
                except RuntimeError:
                    pass
            self._drop_hover_row = folder_row
            if folder_row is not None:
                tint = QColor(47, 168, 90, 52) if is_copy else QColor(self.browser.colors["accent"])
                if not is_copy:
                    tint.setAlpha(58 if self.browser.dark_mode else 40)
                for col in range(self.columnCount()):
                    folder_row.setBackground(col, tint)
        want_table = folder_row is None
        if want_table != self._drop_table_active:
            self._drop_table_active = want_table
            frame = getattr(self.browser, "table_frame", None)
            if frame is not None:
                frame.setProperty("dropActive", want_table)
                style = frame.style()
                if style is not None:
                    style.unpolish(frame)
                    style.polish(frame)

    def _handle_tree_drag(self, event):
        paths = self._extract_drop_paths(event.mimeData())
        if not paths or self.browser.path is None:
            self._clear_drop_highlight()
            event.ignore()
            return
        dest_dir, folder_row = self._drop_target_folder_for_pos(event.position().toPoint(), paths)
        if dest_dir is None:
            self._clear_drop_highlight()
            event.ignore()
            return
        is_copy = self.browser._should_copy_on_drop(paths, dest_dir, event.modifiers())
        # Moving items onto their own current directory is a no-op
        if not is_copy and all(p.parent == dest_dir for p in paths):
            self._clear_drop_highlight()
            event.ignore()
            return
        self._apply_drop_highlight(folder_row, is_copy=is_copy)
        action = Qt.DropAction.CopyAction if is_copy else Qt.DropAction.MoveAction
        if event.possibleActions() & action:
            event.setDropAction(action)
            event.accept()
        else:
            event.acceptProposedAction()

    def dragEnterEvent(self, event):
        self._handle_tree_drag(event)

    def dragMoveEvent(self, event):
        self._handle_tree_drag(event)

    def dragLeaveEvent(self, _event):
        self._clear_drop_highlight()

    def dropEvent(self, event):
        paths = self._extract_drop_paths(event.mimeData())
        pos = event.position().toPoint()
        mods = event.modifiers()
        self._clear_drop_highlight()
        if not paths or self.browser.path is None:
            event.ignore()
            return
        dest_dir, _folder_row = self._drop_target_folder_for_pos(pos, paths)
        if dest_dir is None:
            event.ignore()
            return
        is_copy = self.browser._should_copy_on_drop(paths, dest_dir, mods)
        if not is_copy and all(p.parent == dest_dir for p in paths):
            event.ignore()
            return
        action = Qt.DropAction.CopyAction if is_copy else Qt.DropAction.MoveAction
        if event.possibleActions() & action:
            event.setDropAction(action)
            event.accept()
        else:
            event.acceptProposedAction()
        QTimer.singleShot(0, lambda s=paths, d=dest_dir, m=not is_copy: self.browser.transfer_files(s, d, move=m))

    def mouseReleaseEvent(self, event):
        pending = self._pending_single_select
        self._pending_single_select = None
        self._drag_start_pos = None
        if pending is not None and event.button() == Qt.MouseButton.LeftButton:
            self.clearSelection()
            pending.setSelected(True)
            self.setCurrentItem(pending)
            event.accept()
            return
        super().mouseReleaseEvent(event)

    def keyPressEvent(self, event):
        key = event.key()
        mods = event.modifiers()
        if key in (Qt.Key.Key_Return, Qt.Key.Key_Enter) and not mods:
            self.browser.open_selection()
            event.accept()
            return
        if key == Qt.Key.Key_Down and (mods & Qt.KeyboardModifier.ControlModifier) and not (mods & Qt.KeyboardModifier.ShiftModifier):
            self.browser.open_selection()
            event.accept()
            return
        if key in (Qt.Key.Key_Return, Qt.Key.Key_Enter) and (mods & Qt.KeyboardModifier.ControlModifier):
            items = self.browser.selected_items()
            if len(items) == 1 and self.browser.path is not None and items[0].kind == "Folder":
                target = self.browser.path / items[0].name
                if target.suffix.lower() not in QUICK_LOOK_DOCUMENT_PACKAGES:
                    self.browser.open_folder_in_new_tab(target, switch=True)
                    event.accept()
                    return
        if key in (Qt.Key.Key_Space, Qt.Key.Key_I) and not (mods & (Qt.KeyboardModifier.ControlModifier | Qt.KeyboardModifier.MetaModifier)):
            self.browser.preview_selection()
            event.accept()
            return
        if key in (Qt.Key.Key_Backspace, Qt.Key.Key_Delete) and (mods & Qt.KeyboardModifier.ShiftModifier):
            self.browser.permanently_delete_selection()
            event.accept()
            return
        if (key == Qt.Key.Key_Backspace and (mods & Qt.KeyboardModifier.ControlModifier)) or (
            key == Qt.Key.Key_Delete and not (mods & Qt.KeyboardModifier.ShiftModifier)
        ):
            self.browser.trash_selection()
            event.accept()
            return
        super().keyPressEvent(event)


class FileCleaner(QMainWindow):
    NATIVE_ICON_ROLE = Qt.ItemDataRole.UserRole + 1
    columns = (
        ("name", "Name"),
        ("kind", "Kind"),
        ("size", "Size"),
        ("opened", "Last opened"),
        ("date", "Date modified"),
        ("scan", "Last scanned"),
    )
    IMAGINY_3D_EXTENSIONS = {
        ".blend", ".blend1", ".glb", ".gltf", ".obj", ".fbx", ".dae", ".usdz", ".stl", ".3mf", ".ply",
        ".spz", ".splat", ".ksplat", ".sog", ".gcode", ".gco",
    }
    IMAGINY_ZIP_INNER_EXTENSIONS = (".glb", ".gltf", ".ply", ".spz", ".splat", ".ksplat", ".sog")
    _UPDATE_CHECK_INTERVAL_MS = 5_000
    _UPDATE_SKIP_DIRS = frozenset({"__pycache__", "Third-Party Notices", "exr"})
    _UPDATE_TRACKED_SUFFIXES = frozenset({
        ".py", ".m", ".h", ".c", ".js", ".html", ".css", ".json", ".sh", ".plist", ".icns",
    })

    def __init__(self, app, start_path=None):
        super().__init__()
        self.qt_app = app
        self.file_icons = QFileIconProvider()
        self.dark_mode = mac_dark_mode(app)
        self.colors = (DARK if self.dark_mode else LIGHT).copy()
        self.home = Path.home()
        self.settings_path = self.home / "Library/Application Support" / APP_ID / "settings.json"
        self.refresh_minutes = refresh_minutes(self.settings_path)
        self.grid_max_simultaneous, self.grid_playback_mode = grid_preview_settings(self.settings_path)
        self.preview_memory_limit_mb = preview_memory_limit_mb(self.settings_path)
        self.sidebar_path = self.settings_path.with_name("sidebar.json")
        sidebar_data = read_json(self.sidebar_path)
        sidebar_data = sidebar_data if isinstance(sidebar_data, dict) else {}
        self.sidebar_collapsed = False
        self.preview_dock = None
        self._preview_dock_layout = None
        self.preview_panel = None
        self._preview_prefers_pip = False
        self._preview_pip_window: FloatingPiPWindow | None = None
        self._last_preview_pip_state: dict | None = None
        self._last_file_pip_state: dict | None = None
        self._file_tab_pip_windows: dict[int, tuple[FileBrowserTab, FloatingPiPWindow, FloatingFileTabView]] = {}
        self._app_quitting = False
        self.browser_panel = None
        self._browser_saved_width = 540
        self.ai_chat = None
        self._ai_chat_anim = None
        self._ai_chat_target_open = False
        self._ai_chat_saved_width = AIChatPanel.WIDTH
        self._responsive_buttons = []
        self._sidebar_responsive_buttons = []
        self._sidebar_text_widgets = []
        self._sidebar_compact_dividers = []
        self._sidebar_section_buttons: dict[str, list[SidebarButton]] = {}
        self._sidebar_brand_row = None
        self._sidebar_brand_icon = None
        self._sidebar_brand_title = None
        self.duplicate_dialogs = []
        self._dup_dirs_by_root: dict[Path, set[Path]] = {}
        self.cache_cleaner_dialog = None
        self.large_files_dialog = None
        self.recent_files_view = None
        self.recent_files_button = None
        self._recent_files_active = False
        self.pending_select_name = None
        pins = sidebar_data.get("pins")
        self.pins = []
        if isinstance(pins, list):
            self.pins = list(dict.fromkeys(
                Path(path) for path in pins if isinstance(path, str) and Path(path).is_absolute()
            ))
        raw_custom = sidebar_data.get("custom_icons")
        self.sidebar_custom_icons: dict[str, dict[str, str]] = {}
        if isinstance(raw_custom, dict):
            for k, v in raw_custom.items():
                if isinstance(k, str) and isinstance(v, dict):
                    entry: dict[str, str] = {}
                    if isinstance(v.get("icon"), str) and v["icon"] in SIDEBAR_ICON_KEYS:
                        entry["icon"] = v["icon"]
                    if isinstance(v.get("color"), str) and QColor(v["color"]).isValid():
                        entry["color"] = v["color"]
                    if entry:
                        self.sidebar_custom_icons[k] = entry
        raw_orders = sidebar_data.get("section_orders")
        self.sidebar_section_orders: dict[str, list[str]] = {}
        if isinstance(raw_orders, dict):
            for section_name in ("locations", "resources", "configurations"):
                items = raw_orders.get(section_name)
                if isinstance(items, list):
                    cleaned = list(dict.fromkeys(k for k in items if isinstance(k, str) and k))
                    if cleaned:
                        self.sidebar_section_orders[section_name] = cleaned
        self._icon_cache: dict[tuple[str, str | None], QIcon] = {}

        self.inspector_path = None
        self.inspector_generation = 0
        self.closing = False
        self.sidebar_glass_id = None
        self.location_buttons = {}

        self.locations = (
            ("Home", self.home, "home"),
            ("User Library", self.home / "Library", "library"),
            ("Downloads", self.home / "Downloads", "downloads"),
            ("Applications", Path("/Applications"), "apps"),
            ("Local Library", Path("/Library"), "layers"),
            ("Data Volume", Path("/System/Volumes/Data"), "disk"),
            ("Temporary Data", Path("/private/var"), "temp"),
            ("Volumes", Path("/Volumes"), "volumes"),
        )
        self.ui_state_path = self.settings_path.with_name("ui_state.json")
        self.workspace_path = self.settings_path.with_name("workspace.json")
        self._pending_workspace = None
        self.folder_access = FolderAccess(self.settings_path.with_name("folder-access"))
        self.scanner = Scanner()
        self.storage = None
        self.preview = None
        self.preview_path = None
        self.active_scan = None
        self.history = []
        self.history_index = -1
        self.file_tabs: list[FileBrowserTab] = []
        self.active_file_tab_index: int = -1
        self._closed_file_tabs: list[FileBrowserTab] = []
        self.always_show_tab_bar: bool = False
        self._pending_tab_restore = None
        self.file_tab_strip = None
        self._file_clipboard: dict | None = None
        self._transfer_progress = None
        self.folder_positions = {}
        self.pending_folder_scroll = None
        self.path = None
        self.items = {}
        self.rows = {}
        self.pending_total = 0
        self.measured = 0
        self.incomplete = 0
        self.list_error = ""
        self.list_blocked = ""
        self.cached_at = None
        self.cached_sizes = 0
        self.stopped = False
        self.sort_column = "size"
        self.descending = True
        self.main_vertical_splitter = None
        self.terminal_panel = None
        self.terminal_footer_btn = None
        self._terminal_saved_height = 240
        self._terminal_target_open = False
        self._terminal_anim = None
        self._update_hash_cache = {}
        self._update_available = False
        self._update_changed_files = []
        self._update_notified_once = False
        self.update_button = None
        self.relaunch_action = None
        self._running_app_bundle = self._current_app_bundle()
        self._startup_bundle_fingerprint = self._compute_bundle_fingerprint(self._running_app_bundle)

        self.setWindowTitle("File Cleaner")
        screen = app.primaryScreen().availableGeometry() if app.primaryScreen() else None
        if screen is not None:
            width = min(1360, max(1080, screen.width() - 40))
            height = min(720, max(520, screen.height() - 80))
            self.resize(width, height)
            self.move(
                screen.x() + max(0, (screen.width() - width) // 2),
                screen.y() + max(22, (screen.height() - height) // 2),
            )
        else:
            self.resize(1320, 700)
        self.setMinimumSize(980, 500)

        self.icons = self._build_icons()
        self.notifications = NotificationCenterManager(self)
        self._build_menus()
        self._build_widgets()
        self.populate_project_menu(self.project_menu)
        self._bind_shortcuts()

        # React live when macOS toggles Light / Dark mode
        app.styleHints().colorSchemeChanged.connect(self._on_color_scheme_changed)

        # Native Objective-C helpers when running inside File Cleaner.app
        try:
            self.next_native_event = ctypes.CDLL(None).nextBrowserEvent
        except AttributeError:
            self.next_native_event = None
        if self.next_native_event is not None:
            self.request_inspector_thumbnail = ctypes.CDLL(None).requestInspectorThumbnail
            self.request_inspector_thumbnail.argtypes = [ctypes.c_char_p, ctypes.c_int]
            self.request_inspector_thumbnail.restype = None
            self.next_native_event.argtypes = []
            self.next_native_event.restype = ctypes.c_char_p
            self.native_timer = QTimer(self)
            self.native_timer.timeout.connect(self.poll_native_events)
            self.native_timer.start(30)
        else:
            self.native_timer = None

        self.scan_timer = QTimer(self)
        self.scan_timer.timeout.connect(self.poll_scan)

        self.age_timer = QTimer(self)
        self.age_timer.timeout.connect(self.update_scan_ages)
        self.age_timer.start(30_000)

        self.update_timer = QTimer(self)
        self.update_timer.timeout.connect(self.check_for_app_update)
        self.update_timer.start(self._UPDATE_CHECK_INTERVAL_MS)
        QTimer.singleShot(800, self.check_for_app_update)

        self._pip_save_timer = QTimer(self)
        self._pip_save_timer.setSingleShot(True)
        self._pip_save_timer.setInterval(400)
        self._pip_save_timer.timeout.connect(self._flush_pip_workspace_save)
        if hasattr(self.qt_app, "on_app_quit_event"):
            self.qt_app.on_app_quit_event = self._on_app_quit_event

        self.mcp_bridge = BrowserMCPBridgeServer(self, cdp_port=_CDP_PORT)
        self.mcp_bridge.start()
        self.imaginy_print_bot = (
            ImaginyPrintBotController(self) if ImaginyPrintBotController is not None else None
        )

        self.apply_theme()
        self._restore_workspace(start_path)
        self.qt_app.aboutToQuit.connect(self._save_workspace_on_quit)

    def _on_app_quit_event(self) -> None:
        if not self._app_quitting:
            self._app_quitting = True
            if not self.closing:
                self.save_workspace()

    def schedule_pip_workspace_save(self) -> None:
        if self.closing or self._app_quitting or self.path is None or self._pending_workspace is not None:
            return
        timer = getattr(self, "_pip_save_timer", None)
        if timer is not None:
            timer.start()

    def _flush_pip_workspace_save(self) -> None:
        if self.closing or self._app_quitting or self.path is None:
            return
        self.save_workspace()

    def notify(self, *args, **kwargs):
        return self.notifications.notify(*args, **kwargs)

    def _build_icons(self):
        self._icon_cache = {}
        names = (
            "folder", "hidden_folder", "folder_clean", "file", "hidden_file",
            "link", "brand", *SIDEBAR_ICON_KEYS,
        )
        return {name: make_icon(name, self.colors) for name in dict.fromkeys(names)}

    def _on_color_scheme_changed(self, _scheme=None):
        dark = mac_dark_mode(self.qt_app)
        if dark != self.dark_mode:
            self.dark_mode = dark
            self.colors = (DARK if dark else LIGHT).copy()
            self.icons = self._build_icons()
            self.apply_theme()
            self.render_sidebar()
            self._refresh_tree_icons_and_colors()

    def changeEvent(self, event):
        if event.type() in (QEvent.Type.PaletteChange, QEvent.Type.ApplicationPaletteChange):
            self._on_color_scheme_changed()
        elif event.type() == QEvent.Type.ActivationChange and self.isActiveWindow():
            self.check_for_app_update()
        super().changeEvent(event)

    def apply_theme(self):
        c = self.colors
        self.setStyleSheet(f"""
            QMainWindow {{
                background: {c["window"]};
            }}
            #CentralRoot {{
                background: {c["window"]};
            }}
            #SidebarPanel {{
                background: {c["surface"]};
                border: 1px solid {c["line"]};
                border-radius: 10px;
            }}
            #SidebarPanel[dropActive="true"] {{
                background: {c["sidebar_drop"]};
                border: 1px solid {c["icon"]};
                border-radius: 10px;
            }}
            #SidebarScroll, #SidebarBody, #SidebarViewport, #SidebarConfigBox {{
                background: transparent;
                border: none;
            }}
            #BrandTitle {{
                color: {c["text"]};
                font-size: 14px;
                font-weight: 700;
                background: transparent;
            }}
            #SidebarSection {{
                color: {c["quiet"]};
                font-size: 10px;
                font-weight: 700;
                letter-spacing: 0.6px;
                background: transparent;
            }}
            #SidebarDividerWrap {{
                background: transparent;
            }}
            #SidebarCompactDivider {{
                background: {c["line"]};
                border: none;
            }}
            #SidebarDropIndicator {{
                background: {c["accent"]};
                border-radius: 1px;
                border: none;
            }}
            #SidebarHint, #SidebarMuted {{
                color: {c["muted"]};
                font-size: 11px;
                background: transparent;
            }}
            QPushButton[role="sidebar"] {{
                background: transparent;
                color: {c["text"]};
                border: none;
                border-radius: 7px;
                padding: 6px 9px;
                text-align: left;
                font-size: 12px;
            }}
            QPushButton[role="sidebar"]:hover {{
                background: {c["sidebar_hover"]};
            }}
            QPushButton[role="sidebar"][current="true"] {{
                background: {c["sidebar_active"]};
                color: {c["sidebar_active_text"]};
                font-weight: 600;
            }}
            QPushButton[role="sidebar-icon"] {{
                background: transparent;
                color: {c["text"]};
                border: none;
                border-radius: 7px;
                padding: 6px;
                font-size: 12px;
            }}
            QPushButton[role="sidebar-icon"]:hover {{
                background: {c["sidebar_hover"]};
            }}
            QPushButton[role="sidebar-icon"][current="true"] {{
                background: {c["sidebar_active"]};
                color: {c["sidebar_active_text"]};
            }}
            QPushButton[role="sidebar"][dragging="true"],
            QPushButton[role="sidebar-icon"][dragging="true"] {{
                background: {c["sidebar_hover"]};
                color: {c["muted"]};
            }}
            QPushButton[role="update"] {{
                background: {c["accent"]};
                color: {c["selected_text"]};
                border: none;
                border-radius: 7px;
                padding: 6px 10px;
                text-align: left;
                font-size: 12px;
                font-weight: 600;
            }}
            QPushButton[role="update"]:hover {{
                background: {c["accent_hover"]};
            }}
            QPushButton[role="update"]:disabled {{
                background: {c["line"]};
                color: {c["muted"]};
            }}
            QPushButton[role="update-icon"] {{
                background: {c["accent"]};
                color: {c["selected_text"]};
                border: none;
                border-radius: 7px;
                padding: 6px;
                font-size: 12px;
                font-weight: 600;
            }}
            QPushButton[role="update-icon"]:hover {{
                background: {c["accent_hover"]};
            }}
            QPushButton[role="update-icon"]:disabled {{
                background: {c["line"]};
                color: {c["muted"]};
            }}
            #WorkspaceContainer {{
                background: {c["window"]};
            }}
            #StorageBar {{
                background: {c["surface"]};
                border: 1px solid {c["line"]};
                border-radius: 10px;
            }}
            #StorageMenuBtn {{
                background: transparent;
                border: none;
                border-radius: 6px;
                padding: 2px;
            }}
            #StorageMenuBtn:hover {{
                background: {c["button_hover"]};
            }}
            #StorageMenuBtn:pressed {{
                background: {c["button_hover"]};
            }}
            #StorageMenuBtn::menu-indicator {{
                image: none;
                width: 0px;
            }}
            #StorageSummary {{
                color: {c["text"]};
                font-size: 11px;
                font-weight: 700;
                background: transparent;
            }}
            #StorageDetail {{
                color: {c["muted"]};
                font-size: 11px;
                background: transparent;
            }}
            #StatusLabel {{
                color: {c["muted"]};
                font-size: 11px;
                background: transparent;
            }}
            QLineEdit {{
                background: {c["surface"]};
                color: {c["text"]};
                border: 1px solid {c["line"]};
                border-radius: 7px;
                padding: 5px 9px;
                font-size: 12px;
                selection-background-color: {c["accent"]};
                selection-color: {c["selected_text"]};
            }}
            QLineEdit:focus {{
                border: 1px solid {c["icon"]};
            }}
            QPushButton[role="tool"] {{
                background: {c["button_bg"]};
                color: {c["text"]};
                border: 1px solid {c["button_border"]};
                border-radius: 7px;
                padding: 5px 10px;
                font-size: 12px;
            }}
            QPushButton[role="tool"][iconOnly="true"] {{
                padding: 0px;
                min-width: 32px;
                min-height: 32px;
            }}
            QPushButton[role="tool"]:hover {{
                background: {c["button_hover"]};
            }}
            QPushButton[role="tool"]:checked {{
                background: {c["button_hover"]};
                border: 1px solid {c["accent"]};
            }}
            QPushButton[role="tool"]:disabled {{
                color: {c["button_disabled_text"]};
            }}
            QPushButton[role="danger"] {{
                background: {c["button_bg"]};
                color: #E05A5A;
                border: 1px solid {c["button_border"]};
                border-radius: 7px;
                padding: 5px 10px;
                font-size: 12px;
                font-weight: 600;
            }}
            QPushButton[role="danger"][iconOnly="true"] {{
                padding: 5px 6px;
            }}
            QPushButton[role="danger"]:hover {{
                background: rgba(224, 90, 90, 0.14);
                border: 1px solid #E05A5A;
            }}
            QPushButton[role="danger"]:disabled {{
                color: {c["button_disabled_text"]};
                border: 1px solid {c["button_border"]};
                background: {c["button_bg"]};
            }}
            #TableFrame {{
                background: {c["surface"]};
                border: 1px solid {c["line"]};
                border-radius: 10px;
            }}
            #TableFrame[dropActive="true"] {{
                background: {c["surface"]};
                border: 2px solid {c["accent"]};
                border-radius: 10px;
            }}
            QTreeWidget[fileTable="true"] {{
                background: {c["surface"]};
                alternate-background-color: {c["alternate"]};
                color: {c["text"]};
                border: none;
                font-size: 13px;
                outline: none;
            }}
            #FileTree {{
                border-radius: 9px;
            }}
            #FileTree[tabsVisible="true"] {{
                border-top-left-radius: 0px;
                border-top-right-radius: 0px;
                border-bottom-left-radius: 9px;
                border-bottom-right-radius: 9px;
            }}
            QTreeWidget[fileTable="true"]::item {{
                height: 30px;
                padding: 0 6px;
            }}
            QTreeWidget[fileTable="true"]::item:selected {{
                background: {c["accent"]};
                color: {c["selected_text"]};
            }}
            QTreeWidget[fileTable="true"] QHeaderView::section {{
                background: {c["heading"]};
                color: {c["muted"]};
                border: none;
                border-bottom: 1px solid {c["line"]};
                padding: 7px 8px;
                font-size: 12px;
                font-weight: 700;
            }}
            QTreeWidget[fileTable="true"] QHeaderView::section:hover {{
                background: {c["hover"]};
            }}
            QScrollBar:vertical {{
                background: transparent;
                width: 10px;
                margin: 2px;
            }}
            QScrollBar::handle:vertical {{
                background: {c["line"]};
                border-radius: 4px;
                min-height: 24px;
            }}
            QScrollBar::add-line:vertical, QScrollBar::sub-line:vertical {{
                height: 0px;
            }}
            #EmptyOverlay {{
                background: transparent;
            }}
            #EmptyTitle {{
                color: {c["text"]};
                font-size: 15px;
                font-weight: 700;
                background: transparent;
            }}
            #EmptyDetail {{
                color: {c["muted"]};
                font-size: 12px;
                background: transparent;
            }}
            #InspectorPanel {{
                background: {c["surface"]};
                border: 1px solid {c["line"]};
                border-radius: 10px;
            }}
            #InspectorPreview {{
                background: {c["alternate"]};
                border-radius: 8px;
                color: {c["muted"]};
            }}
            #InspectorName {{
                color: {c["text"]};
                font-size: 14px;
                font-weight: 700;
                background: transparent;
            }}
            #InspectorFieldLabel {{
                color: {c["muted"]};
                font-size: 10px;
                font-weight: 700;
                background: transparent;
            }}
            #InspectorFieldValue {{
                color: {c["text"]};
                font-size: 12px;
                background: transparent;
            }}
        """)
        self._refresh_button_icons()
        if getattr(self, "notifications", None) is not None:
            self.notifications.apply_theme()
        if self.storage is not None:
            self.storage.apply_theme()
        if self.file_tab_strip is not None:
            self.file_tab_strip.apply_theme(self.colors, self.dark_mode)
            self._sync_file_tab_bar()
        if self.preview_panel is not None:
            self.preview_panel.apply_theme()
        if self._preview_pip_window is not None:
            self._preview_pip_window.apply_theme()
        for _tab, pip_win, _view in list(self._file_tab_pip_windows.values()):
            pip_win.apply_theme()
        if self.browser_panel is not None and hasattr(self.browser_panel, "apply_theme"):
            self.browser_panel.apply_theme()
        if self.ai_chat is not None:
            self.ai_chat.apply_theme()
        self.project_setup.apply_theme()
        self.project_editor.apply_theme()
        if self.terminal_panel is not None:
            self.terminal_panel.apply_theme()
        if getattr(self, "imaginy_print_bot", None) is not None:
            self.imaginy_print_bot.apply_theme()
        for dlg in list(self.duplicate_dialogs):
            dlg.apply_theme()
        if self.cache_cleaner_dialog is not None:
            self.cache_cleaner_dialog.apply_theme()
        if self.large_files_dialog is not None:
            self.large_files_dialog.apply_theme()
        if self.recent_files_view is not None:
            self.recent_files_view.apply_theme()

    def _refresh_button_icons(self):
        c = self.colors
        alive = []
        for btn in self._responsive_buttons:
            try:
                role = btn.property("role")
                color = "#E05A5A" if role == "danger" else c["text"]
                btn.refresh_icon(color)
                alive.append(btn)
            except RuntimeError:
                pass
        self._responsive_buttons = alive
        if getattr(self, "filter_entry", None) is not None and hasattr(self.filter_entry, "refresh_icon"):
            self.filter_entry.refresh_icon(c["text"], c["muted"])
        self._apply_toolbar_icons()
        sb_alive = []
        for btn in self._sidebar_responsive_buttons:
            try:
                btn.refresh_icon(c["text"])
                sb_alive.append(btn)
            except RuntimeError:
                pass
        self._sidebar_responsive_buttons = sb_alive
        if self.update_button is not None:
            try:
                self.update_button.refresh_icon(c["selected_text"])
            except RuntimeError:
                self.update_button = None

    def _refresh_tree_icons_and_colors(self):
        hidden_color = QColor(self.colors["muted"])
        normal_color = QColor(self.colors["text"])
        for name, row in self.rows.items():
            item = self.items.get(name)
            if item is None:
                continue
            row.setIcon(0, self._file_row_icon(item, row))
            is_cut = self.path is not None and self._is_cut_path(self.path / item.name)
            brush_color = hidden_color if (item.hidden or is_cut) else normal_color
            for col in range(len(self.columns)):
                row.setForeground(col, brush_color)

    def _file_row_icon(self, item, row):
        native_icon = row.data(0, self.NATIVE_ICON_ROLE)
        if native_icon is not None:
            return native_icon
        suffix = Path(item.name).suffix.lower()
        if (item.kind == "Link" or (item.kind == "Folder" and suffix == ".app")
                or suffix in LINK_SHORTCUT_EXTENSIONS or suffix in {".shortcut", ".alias", ".lnk"}):
            icon = self.file_icons.icon(QFileInfo(str(self.path / item.name)))
            if not icon.isNull():
                row.setData(0, self.NATIVE_ICON_ROLE, icon)
                return icon
        icon_key = {"Folder": "folder", "Link": "link"}.get(item.kind, "file")
        if item.kind == "Folder" and self.path is not None:
            folder_path = self.path / item.name
            if self._folder_has_no_duplicates(folder_path):
                icon_key = "folder_clean"
                row.setToolTip(0, "No duplicate files in this folder")
            else:
                row.setToolTip(0, "")
        if item.hidden and icon_key not in {"link", "folder_clean"}:
            icon_key = f"hidden_{icon_key}"
        return self.icons[icon_key]

    def show_alias_row_icon(self, path):
        if path.parent != self.path:
            return
        row = self.rows.get(path.name)
        if row is not None and row.data(0, self.NATIVE_ICON_ROLE) is None:
            icon = self.file_icons.icon(QFileInfo(str(path)))
            if not icon.isNull():
                row.setData(0, self.NATIVE_ICON_ROLE, icon)
                row.setIcon(0, icon)

    def _build_menus(self):
        menubar = self.menuBar()

        file_menu = menubar.addMenu("File")
        file_menu.aboutToShow.connect(self._sync_tab_menu_actions)

        new_tab_action = QAction("New Tab", self)
        new_tab_action.setShortcut(QKeySequence("Ctrl+T"))
        new_tab_action.triggered.connect(self._handle_new_tab_shortcut)
        file_menu.addAction(new_tab_action)

        duplicate_tab_action = QAction("Duplicate Tab", self)
        duplicate_tab_action.triggered.connect(self._handle_duplicate_tab_action)
        file_menu.addAction(duplicate_tab_action)

        self.reopen_tab_action = QAction("Reopen Closed Tab", self)
        self.reopen_tab_action.triggered.connect(self.reopen_closed_file_tab)
        file_menu.addAction(self.reopen_tab_action)

        file_menu.addSeparator()
        self.close_tab_action = QAction("Close Tab", self)
        self.close_tab_action.setShortcut(QKeySequence("Ctrl+W"))
        self.close_tab_action.triggered.connect(self._handle_close_tab_shortcut)
        file_menu.addAction(self.close_tab_action)

        self.close_other_tabs_action = QAction("Close Other Tabs", self)
        self.close_other_tabs_action.triggered.connect(self._handle_close_other_tabs_action)
        file_menu.addAction(self.close_other_tabs_action)

        file_menu.addSeparator()
        file_menu.addAction("Choose Folder…", self.choose_folder)

        scan_menu = menubar.addMenu("Scan")
        refresh_action = QAction("Refresh", self)
        refresh_action.setShortcut(QKeySequence("Ctrl+R"))
        refresh_action.triggered.connect(self._refresh_or_reload_browser)
        scan_menu.addAction(refresh_action)

        refresh_now_action = QAction("Refresh Now", self)
        refresh_now_action.triggered.connect(lambda: self.start_scan(force=True))
        scan_menu.addAction(refresh_now_action)

        scan_menu.addSeparator()
        settings_action = QAction("Settings…", self)
        settings_action.setShortcut(QKeySequence("Ctrl+,"))
        settings_action.triggered.connect(self.show_scan_settings)
        scan_menu.addAction(settings_action)

        agent_profile_action = QAction("Agent Profile…", self)
        agent_profile_action.triggered.connect(self.show_agent_profile_settings)
        scan_menu.addAction(agent_profile_action)

        relaunch_action = QAction("Relaunch", self)
        relaunch_action.setMenuRole(QAction.MenuRole.ApplicationSpecificRole)
        relaunch_action.setShortcut(QKeySequence("Ctrl+Alt+R"))
        relaunch_action.triggered.connect(self.relaunch_app)
        scan_menu.addAction(relaunch_action)
        self.relaunch_action = relaunch_action

        self.project_menu = menubar.addMenu("Project")
        self.project_menu.aboutToShow.connect(lambda: self.populate_project_menu(self.project_menu))

        view_menu = menubar.addMenu("View")
        view_menu.aboutToShow.connect(self._sync_tab_menu_actions)

        self.toggle_tab_bar_action = QAction("Show Tab Bar", self)
        self.toggle_tab_bar_action.setShortcut(QKeySequence("Ctrl+Shift+T"))
        self.toggle_tab_bar_action.triggered.connect(self._handle_shift_cmd_t_shortcut)
        view_menu.addAction(self.toggle_tab_bar_action)

        self.prev_tab_action = QAction("Show Previous Tab", self)
        self.prev_tab_action.setShortcut(QKeySequence("Ctrl+Shift+["))
        self.prev_tab_action.triggered.connect(lambda: self._handle_cycle_tab_shortcut(-1))
        view_menu.addAction(self.prev_tab_action)

        self.next_tab_action = QAction("Show Next Tab", self)
        self.next_tab_action.setShortcut(QKeySequence("Ctrl+Shift+]"))
        self.next_tab_action.triggered.connect(lambda: self._handle_cycle_tab_shortcut(1))
        view_menu.addAction(self.next_tab_action)

        view_menu.addSeparator()
        toggle_browser_action = QAction("Toggle Web Browser", self)
        toggle_browser_action.setShortcut(QKeySequence("Ctrl+B"))
        toggle_browser_action.triggered.connect(self.toggle_web_browser)
        view_menu.addAction(toggle_browser_action)

        toggle_ai_action = QAction("Toggle AI Assistant", self)
        toggle_ai_action.setShortcut(QKeySequence("Ctrl+J"))
        toggle_ai_action.triggered.connect(self.toggle_ai_chat)
        view_menu.addAction(toggle_ai_action)

        toggle_term_action = QAction("Toggle Terminal", self)
        toggle_term_action.setShortcut(QKeySequence("Meta+`"))
        toggle_term_action.triggered.connect(self.toggle_terminal_drawer)
        view_menu.addAction(toggle_term_action)

        if ImaginyPrintBotController is not None:
            print_bot_action = QAction("Imaginy Print AI Bot…", self)
            print_bot_action.triggered.connect(self.open_imaginy_print_bot)
            view_menu.addAction(print_bot_action)

        view_menu.addSeparator()
        for col_key, label in self.columns:
            sort_action = QAction(f"Sort by {label}", self)
            sort_action.triggered.connect(lambda _checked=False, k=col_key: self.sort_by(k))
            view_menu.addAction(sort_action)

    def _make_tool_button(self, text, slot, fixed_width=None, icon_name=None, role="tool", tooltip=None):
        btn = ResponsiveButton(text, icon_name=icon_name, parent=self)
        btn.setProperty("role", role)
        if tooltip:
            btn.setToolTip(tooltip)
        if fixed_width is not None:
            btn.setFixedWidth(fixed_width)
        if icon_name:
            color = "#E05A5A" if role == "danger" else self.colors["text"]
            btn.refresh_icon(color)
            self._responsive_buttons.append(btn)
        btn.clicked.connect(slot)
        return btn

    def _build_widgets(self):
        central = QWidget(self)
        central.setObjectName("CentralRoot")
        self.setCentralWidget(central)

        root_layout = QHBoxLayout(central)
        root_layout.setContentsMargins(14, 12, 14, 12)
        root_layout.setSpacing(12)

        # Resizable Horizontal Splitter: Left Sidebar | File List | Preview Sidebar (12px consistent gaps)
        self.workspace_splitter = _ResizeSplitter(self, central)
        self.workspace_splitter.handleReleased.connect(self._on_sidebar_splitter_released)
        self.workspace_splitter.handleDoubleClicked.connect(self._on_workspace_splitter_double_clicked)
        root_layout.addWidget(self.workspace_splitter, 1)

        # Left Sidebar (matches main UI, resizable down to icon-only)
        self.sidebar = SidebarWidget(self)
        self.sidebar.setMinimumWidth(SidebarWidget.COLLAPSED_WIDTH)
        self.sidebar.setMaximumWidth(360)
        self.sidebar_layout = QVBoxLayout(self.sidebar)
        self.sidebar_layout.setContentsMargins(10, 12, 10, 12)
        self.sidebar_layout.setSpacing(6)
        self.workspace_splitter.addWidget(self.sidebar)

        # Main Panel
        panel = QWidget(self.workspace_splitter)
        panel_layout = QVBoxLayout(panel)
        panel_layout.setContentsMargins(0, 0, 0, 0)
        panel_layout.setSpacing(10)
        self.workspace_splitter.addWidget(panel)

        self.storage = StorageBar(panel, self)
        panel_layout.addWidget(self.storage)

        # Directory toolbar
        nav_bar = QWidget(panel)
        nav_layout = QHBoxLayout(nav_bar)
        nav_layout.setContentsMargins(0, 0, 0, 0)
        nav_layout.setSpacing(6)
        nav_btn = 32
        self.back_button = self._make_tool_button("", lambda: self.go_history(-1), nav_btn, icon_name="back", tooltip="Back (⌘[)")
        self.forward_button = self._make_tool_button("", lambda: self.go_history(1), nav_btn, icon_name="forward", tooltip="Forward (⌘])")
        self.up_button = self._make_tool_button("", self.go_up, nav_btn, icon_name="up", tooltip="Enclosing Folder (⌘↑)")
        self.home_button = self._make_tool_button(
            "",
            lambda: self.navigate(self.home),
            nav_btn,
            icon_name="home",
            tooltip="Home",
        )
        self.home_button.setAccessibleName("Home")
        self.path_entry = QLineEdit(nav_bar)
        self.path_entry.setMinimumWidth(64)
        self.path_entry.setFixedHeight(nav_btn)
        self.path_entry.returnPressed.connect(self.navigate_from_entry)
        self.filter_entry = CollapsibleFilterInput(
            nav_bar,
            placeholder="Filter by name",
            tooltip="Filter by name (⌘F)",
            button_size=(nav_btn, nav_btn),
            min_expanded_width=110,
            button_role="tool",
            icon_size=14,
        )
        self.filter_entry.setFixedHeight(nav_btn)
        self.filter_entry.line_edit.setFixedHeight(nav_btn)
        self.filter_entry.textChanged.connect(self.filter_changed)
        self.permanent_delete_action = QAction("Delete Permanently…", self)
        self.permanent_delete_action.triggered.connect(self.permanently_delete_selection)
        self.permanent_delete_progress = None
        self.scan_button = self._make_tool_button(
            "", self.scan_or_stop, nav_btn, icon_name="refresh", tooltip="Refresh folder (⌘R)"
        )
        self.scan_button.setAccessibleName("Refresh folder")
        self.notifications_button = NotificationBellButton(nav_bar)
        self.notifications_button.setProperty("role", "tool")
        self.notifications_button.setProperty("iconOnly", True)
        self.notifications_button.setFixedSize(nav_btn, nav_btn)
        self.notifications_button.clicked.connect(lambda: self.notifications.toggle_popover(self.notifications_button))
        self.notifications.attach_bell_button(self.notifications_button)

        for button in (
            self.back_button, self.forward_button, self.up_button, self.home_button, self.scan_button
        ):
            button.set_bar_icon_only(True)
            button.setFixedSize(nav_btn, nav_btn)
        self._bind_toolbar_icon_menus()
        self._apply_toolbar_icons()
        nav_layout.addWidget(self.back_button)
        nav_layout.addWidget(self.forward_button)
        nav_layout.addWidget(self.up_button)
        nav_layout.addWidget(self.home_button)
        nav_layout.addWidget(self.filter_entry)
        nav_layout.addWidget(self.path_entry, 1)
        nav_layout.addWidget(self.scan_button)
        nav_layout.addWidget(self.notifications_button)
        self.filter_entry.expandedChanged.connect(
            lambda expanded: nav_layout.setStretchFactor(self.filter_entry, int(expanded))
        )
        panel_layout.addWidget(nav_bar)

        # Vertical Splitter: File Table (top) + Rising Footer Terminal Drawer (bottom)
        self.main_vertical_splitter = SplitResizeSplitter(
            Qt.Orientation.Vertical,
            panel,
            color_provider=lambda: self.colors,
            handle_width=8,
            pill_thickness=4,
        )

        # File Table + Empty Overlay
        self.table_frame = QFrame(self.main_vertical_splitter)
        self.table_frame.setObjectName("TableFrame")
        table_layout = QVBoxLayout(self.table_frame)
        table_layout.setContentsMargins(1, 1, 1, 1)
        table_layout.setSpacing(0)

        self.file_tab_strip = FileTabStrip(self.table_frame)
        self.file_tab_strip.tabClicked.connect(self.activate_file_tab)
        self.file_tab_strip.tabCloseRequested.connect(self.close_file_tab)
        self.file_tab_strip.tabMoved.connect(self.move_file_tab)
        self.file_tab_strip.tabContextMenuRequested.connect(self.show_file_tab_context_menu)
        self.file_tab_strip.newTabRequested.connect(lambda: self.new_file_tab(switch=True))
        self.file_tab_strip.foldersDropped.connect(self._open_dropped_folders_in_tabs)
        self.file_tab_strip.filesDroppedOnTab.connect(self._handle_files_dropped_on_tab)
        self.file_tab_strip.configure_tear_off(
            can_tear_off=lambda idx: 0 <= idx < len(self.file_tabs),
            on_tear_off=lambda idx, gpos: self.enter_file_tab_pip(idx, anchor_global_pos=gpos, drag_detach=True),
        )
        self.file_tab_strip.hide()
        table_layout.addWidget(self.file_tab_strip)

        self.project_setup = ProjectSetup(self, self.table_frame)
        table_layout.addWidget(self.project_setup)

        self.tree = FileTreeWidget(self, self.table_frame)
        self.tree.setColumnCount(len(self.columns))
        self.tree.setHeaderLabels([label for _k, label in self.columns])
        header = self.tree.header()
        header.setSectionsClickable(True)
        header.setHighlightSections(False)
        header.setStretchLastSection(False)
        header.setSectionResizeMode(QHeaderView.ResizeMode.Interactive)
        header.setResizeContentsPrecision(-1)
        self.manual_columns = set()
        self.scan_column_width = header.sectionSizeHint(len(self.columns) - 1)
        self.fitting_columns = False
        header.sectionResized.connect(self._column_resized)
        header.sectionHandleDoubleClicked.connect(self._reset_column_width)
        header.sectionClicked.connect(self._header_clicked)
        self.tree.itemSelectionChanged.connect(self.selection_changed)
        self.tree.itemDoubleClicked.connect(self._item_double_clicked)
        self.tree.customContextMenuRequested.connect(self.show_context)
        table_layout.addWidget(self.tree)
        self.recent_files_view = RecentFilesWidget(self, self.table_frame)
        self.recent_files_view.hide()
        table_layout.addWidget(self.recent_files_view)
        self.main_vertical_splitter.addWidget(self.table_frame)
        self.project_editor = ProjectEditor(self, self)

        # Embedded Terminal Drawer (rises smoothly from the footer)
        self.terminal_panel = TerminalDrawerPanel(
            self.main_vertical_splitter,
            self,
            on_hide_requested=self.hide_terminal_drawer,
            on_sessions_changed=self._sync_terminal_footer_button,
        )
        self.terminal_panel.hide()
        self.main_vertical_splitter.addWidget(self.terminal_panel)
        self.main_vertical_splitter.setStretchFactor(0, 3)
        self.main_vertical_splitter.setStretchFactor(1, 1)
        self.main_vertical_splitter.splitterMoved.connect(self._on_vertical_splitter_moved)
        panel_layout.addWidget(self.main_vertical_splitter, 1)

        # Empty State Overlay inside tree viewport
        self.empty_overlay = QFrame(self.tree.viewport())
        self.empty_overlay.setObjectName("EmptyOverlay")
        empty_layout = QVBoxLayout(self.empty_overlay)
        empty_layout.setAlignment(Qt.AlignmentFlag.AlignCenter)
        empty_layout.setSpacing(6)
        self.empty_title = QLabel("", self.empty_overlay)
        self.empty_title.setObjectName("EmptyTitle")
        self.empty_title.setAlignment(Qt.AlignmentFlag.AlignCenter)
        self.empty_detail = QLabel("", self.empty_overlay)
        self.empty_detail.setObjectName("EmptyDetail")
        self.empty_detail.setAlignment(Qt.AlignmentFlag.AlignCenter)
        self.empty_detail.setWordWrap(True)
        self.empty_detail.setMaximumWidth(340)
        self.empty_access_button = self._make_tool_button(
            "Request Access…", lambda: self.request_access(self.list_blocked), icon_name="lock"
        )
        self.empty_access_button.hide()
        empty_layout.addWidget(self.empty_title)
        empty_layout.addWidget(self.empty_detail)
        empty_layout.addSpacing(4)
        empty_layout.addWidget(self.empty_access_button, 0, Qt.AlignmentFlag.AlignCenter)
        self.empty_overlay.hide()
        self.tree.viewport().installEventFilter(self)

        # Footer Row
        footer_bar = QWidget(panel)
        footer_layout = QHBoxLayout(footer_bar)
        footer_layout.setContentsMargins(0, 0, 0, 0)
        footer_layout.setSpacing(6)
        self.status_label = QLabel("", footer_bar)
        self.status_label.setObjectName("StatusLabel")
        self.status_label.setMinimumWidth(40)
        footer_layout.addWidget(self.status_label, 1)
        self.terminal_footer_btn = self._make_tool_button(
            "Terminal",
            self.toggle_terminal_drawer,
            icon_name="terminal",
            tooltip="Toggle embedded Terminal drawer (⌃`)",
        )
        self.terminal_footer_btn.setCheckable(True)
        self.terminal_footer_btn.setFixedHeight(26)
        footer_layout.addWidget(self.terminal_footer_btn, 0)
        panel_layout.addWidget(footer_bar)

        # Inline Resizable Preview Sidebar (hosted in a persistent splitter slot so it can pop into PiP)
        self.preview_dock = QWidget(self.workspace_splitter)
        self.preview_dock.setObjectName("PreviewDock")
        self._preview_dock_layout = QVBoxLayout(self.preview_dock)
        self._preview_dock_layout.setContentsMargins(0, 0, 0, 0)
        self._preview_dock_layout.setSpacing(0)
        self.preview_panel = PreviewPanel(self.preview_dock, self)
        self._preview_dock_layout.addWidget(self.preview_panel, 1)
        self.preview_panel.hide()
        self.preview_dock.hide()
        self.workspace_splitter.addWidget(self.preview_dock)

        # Separate Resizable Web Browser Container (completely independent from File Preview)
        if BrowserPanel is not None:
            self.browser_panel = BrowserPanel(
                self.workspace_splitter,
                self,
                on_panel_closed=self.close_web_browser_panel,
            )
        else:
            self.browser_panel = QWidget(self.workspace_splitter)
        self.browser_panel.hide()
        self.workspace_splitter.addWidget(self.browser_panel)

        # Right-hand Resizable AI Assistant Chat Panel (toggleable via AI Assistant button or ⌘J)
        self.ai_chat = AIChatPanel(self.workspace_splitter, self)
        self.ai_chat.hide()
        self.workspace_splitter.addWidget(self.ai_chat)

        self.workspace_splitter.setStretchFactor(0, 0)
        self.workspace_splitter.setStretchFactor(1, 3)
        self.workspace_splitter.setStretchFactor(2, 2)
        self.workspace_splitter.setStretchFactor(3, 2)
        self.workspace_splitter.setStretchFactor(4, 0)
        self.workspace_splitter.setSizes([210, 680, 360, 540, 320])

        self.update_headings()
        self._fit_columns(range(len(self.columns)))
        self.render_sidebar()

    def showEvent(self, event):
        super().showEvent(event)
        # Catch mouse buttons before widget dispatch without filtering preview internals.
        self._watch_nav_window(self)

    def _watch_nav_window(self, widget) -> None:
        handle = widget.windowHandle() if widget is not None else None
        if handle is None or handle.property("_fcNavFilter"):
            return
        handle.setProperty("_fcNavFilter", True)
        handle.installEventFilter(self)

    def eventFilter(self, obj, event):
        event_type = event.type()
        if event_type == QEvent.Type.Resize and obj is self.tree.viewport():
            self.empty_overlay.setGeometry(obj.rect())
            self._fill_table_width()
        if (
            event_type in (QEvent.Type.MouseButtonPress, QEvent.Type.MouseButtonRelease)
            and isinstance(obj, QWindow)
            and not self.closing
            and self.qt_app.activePopupWidget() is None
        ):
            button = event.button()
            if button in (Qt.MouseButton.BackButton, Qt.MouseButton.ForwardButton):
                if event_type == QEvent.Type.MouseButtonPress:
                    self.navigate_back_or_forward(
                        -1 if button == Qt.MouseButton.BackButton else 1,
                        at_cursor=True,
                    )
                return True
        return super().eventFilter(obj, event)

    def navigate_back_or_forward(self, direction, at_cursor=False):
        """Route Back & Forward. Mouse buttons follow the cursor; keys prefer the preview."""
        if at_cursor:
            if not self._navigate_surface_at_cursor(direction):
                self.go_history(direction)
            return
        panel = self.preview_panel
        if panel is not None and panel.isVisible():
            if direction < 0 and panel.can_go_back():
                panel.go_back()
                return
            if direction > 0 and panel.can_go_forward():
                cursor_in_preview = panel.rect().contains(panel.mapFromGlobal(QCursor.pos()))
                if cursor_in_preview or self.history_index + 1 >= len(self.history):
                    panel.go_forward()
                    return
        self.go_history(direction)

    def _navigate_surface_at_cursor(self, direction: int) -> bool:
        """Mouse back/forward follows the widget under the cursor. True consumes the click."""
        pos = QCursor.pos()
        widget = QApplication.widgetAt(pos)
        while widget is not None:
            handled = self._navigate_widget(widget, direction)
            if handled is not None:
                return handled
            widget = widget.parentWidget()
        for candidate in self._nav_geometry_candidates():
            if candidate is None or not candidate.isVisible():
                continue
            try:
                inside = candidate.rect().contains(candidate.mapFromGlobal(pos))
            except RuntimeError:
                continue
            if not inside:
                continue
            handled = self._navigate_widget(candidate, direction)
            if handled is not None:
                return handled
        return False

    def _nav_geometry_candidates(self):
        browser = getattr(getattr(self, "browser_panel", None), "web_browser", None)
        if browser is not None:
            yield from browser._pip_windows.values()
        terminal = getattr(self, "terminal_panel", None)
        if terminal is not None:
            yield from getattr(terminal, "_pip_windows", {}).values()
        for _tab, pip, _view in getattr(self, "_file_tab_pip_windows", {}).values():
            yield pip
        yield getattr(self, "_preview_pip_window", None)
        yield browser
        yield terminal
        yield getattr(self, "preview_panel", None)

    def _navigate_widget(self, widget, direction: int):
        """True if this widget owns the button. None keeps walking up."""
        if isinstance(widget, FloatingFileTabView):
            if direction < 0:
                widget.go_back()
            else:
                widget.go_forward()
            return True
        if isinstance(widget, TerminalDrawerPanel) or widget.__class__.__name__ in {
            "_TerminalSession",
            "_TerminalCanvas",
            "_TerminalFavorites",
        }:
            return True
        if isinstance(widget, ChromiumBrowserWidget):
            if direction < 0:
                widget.go_back()
            else:
                widget.go_forward()
            return True
        if isinstance(widget, PreviewPanel):
            if direction < 0:
                widget.go_back()
            else:
                widget.go_forward()
            return True
        if isinstance(widget, FloatingPiPWindow):
            return self._navigate_pip_window(widget, direction)
        return None

    def _navigate_pip_window(self, window, direction: int) -> bool:
        tab = getattr(window, "tab", None)
        view = getattr(tab, "view", None) if tab is not None else None
        history_fn = getattr(view, "history", None)
        if callable(history_fn):
            hist = history_fn()
            if direction < 0 and hist.canGoBack():
                view.back()
            elif direction > 0 and hist.canGoForward():
                view.forward()
            return True
        content = window.content_widget
        if isinstance(content, (FloatingFileTabView, PreviewPanel, ChromiumBrowserWidget)):
            return self._navigate_widget(content, direction) is not False
        if content is not None and content.__class__.__name__.startswith("_Terminal"):
            return True
        return True

    def _bind_shortcuts(self):
        shortcuts = (
            ("Ctrl+L", self.focus_path),
            ("Ctrl+F", self.focus_filter_or_browser_find),
            ("Ctrl+Up", self.go_up),
            ("Ctrl+[", lambda: self.navigate_back_or_forward(-1)),
            ("Ctrl+]", lambda: self.navigate_back_or_forward(1)),
            ("Ctrl+A", self.select_all),
            ("Ctrl+C", self._handle_copy_shortcut),
            ("Meta+Tab", lambda: self._handle_cycle_tab_shortcut(1)),
            ("Meta+Shift+Tab", lambda: self._handle_cycle_tab_shortcut(-1)),
            ("Meta+Backtab", lambda: self._handle_cycle_tab_shortcut(-1)),
        )
        for seq, slot in shortcuts:
            sc = QShortcut(QKeySequence(seq), self)
            sc.activated.connect(slot)

        for seq, slot in (
            ("Ctrl+X", self.cut_selection),
            ("Ctrl+V", self.paste_clipboard),
            ("Ctrl+Alt+V", lambda: self.paste_clipboard(force_move=True)),
        ):
            sc = QShortcut(QKeySequence(seq), self.tree)
            sc.setContext(Qt.ShortcutContext.WidgetShortcut)
            sc.activated.connect(slot)

        for num in range(1, 10):
            sc = QShortcut(QKeySequence(f"Ctrl+{num}"), self)
            sc.activated.connect(lambda n=num: self._handle_tab_number_shortcut(n))

        for key, direction in ((Qt.Key.Key_Back, -1), (Qt.Key.Key_Forward, 1)):
            shortcut = QShortcut(QKeySequence(key), self)
            shortcut.activated.connect(lambda d=direction: self.navigate_back_or_forward(d))

        zoom_bindings = (("Ctrl++", 1), ("Ctrl+=", 1), ("Ctrl+-", -1), ("Meta++", 1), ("Meta+=", 1), ("Meta+-", -1))
        for scope in (self.tree, self.preview_panel.grid_view):
            for key, step in zoom_bindings:
                shortcut = QShortcut(QKeySequence(key), scope)
                shortcut.setContext(Qt.ShortcutContext.WidgetWithChildrenShortcut)
                shortcut.activated.connect(lambda delta=step: self.preview_panel.zoom_grid(delta))

        esc_path = QShortcut(QKeySequence(Qt.Key.Key_Escape), self.path_entry)
        esc_path.setContext(Qt.ShortcutContext.WidgetShortcut)
        esc_path.activated.connect(self.restore_path)

        esc_filter = QShortcut(QKeySequence(Qt.Key.Key_Escape), self.filter_entry.line_edit)
        esc_filter.setContext(Qt.ShortcutContext.WidgetShortcut)
        esc_filter.activated.connect(self.clear_filter)

    def _sidebar_default_section_keys(self, section: str) -> list[str]:
        if section == "pins":
            return [str(p) for p in self.pins]
        if section == "locations":
            return ["location:recents"] + [str(loc_path) for _title, loc_path, _icon_key in self.locations]
        if section == "resources":
            return ["resource:browser", "resource:ai"]
        if section == "configurations":
            return ["settings:settings", "settings:agent_profile", "settings:lock"]
        return []

    def _sidebar_section_order(self, section: str) -> list[str]:
        defaults = self._sidebar_default_section_keys(section)
        if section == "pins":
            return defaults
        saved = self.sidebar_section_orders.get(section, [])
        default_set = set(defaults)
        ordered = [k for k in saved if k in default_set]
        seen = set(ordered)
        for k in defaults:
            if k not in seen:
                ordered.append(k)
        return ordered

    def _reorder_sidebar_item(self, section: str, item_key: str, insert_index: int) -> None:
        visible_buttons = self.sidebar._visible_section_buttons(section)
        visible_keys = [b.sidebar_item_key for b in visible_buttons]
        if item_key not in visible_keys or len(visible_keys) < 2:
            return
        orig_idx = visible_keys.index(item_key)
        reordered = list(visible_keys)
        moved = reordered.pop(orig_idx)
        target_idx = insert_index - 1 if insert_index > orig_idx else insert_index
        target_idx = max(0, min(len(reordered), target_idx))
        reordered.insert(target_idx, moved)
        if reordered == visible_keys:
            return

        full_order = self._sidebar_section_order(section)
        hidden = [k for k in full_order if k not in reordered]
        final_order = reordered + hidden

        if section == "pins":
            pin_by_key = {str(p): p for p in self.pins}
            new_pins = [pin_by_key[k] for k in final_order if k in pin_by_key]
            for p in self.pins:
                if p not in new_pins:
                    new_pins.append(p)
            if new_pins != self.pins:
                self.save_sidebar(self.sidebar_collapsed, new_pins)
            return

        updated_orders = dict(self.sidebar_section_orders)
        updated_orders[section] = final_order
        self.save_sidebar(self.sidebar_collapsed, self.pins, section_orders=updated_orders)

    def render_sidebar(self):
        self.sidebar.cancel_button_reorder()
        prev_scroll = 0
        old_scroll = getattr(self, "sidebar_scroll", None)
        if old_scroll is not None:
            try:
                prev_scroll = old_scroll.verticalScrollBar().value()
            except RuntimeError:
                prev_scroll = 0

        collapsed = bool(getattr(self.sidebar, "_compact_mode", False))
        self._sidebar_responsive_buttons = []
        self._sidebar_text_widgets = []
        self._sidebar_compact_dividers = []
        self._sidebar_section_buttons = {
            "pins": [],
            "locations": [],
            "resources": [],
            "configurations": [],
        }

        def add_compact_divider(layout, parent):
            wrap = QWidget(parent)
            wrap.setObjectName("SidebarDividerWrap")
            wrap.setSizePolicy(QSizePolicy.Policy.Expanding, QSizePolicy.Policy.Fixed)
            wrap.installEventFilter(self.sidebar)
            wrap_layout = QHBoxLayout(wrap)
            wrap_layout.setContentsMargins(6, 5, 6, 5)
            wrap_layout.setSpacing(0)
            line = QFrame(wrap)
            line.setObjectName("SidebarCompactDivider")
            line.setFrameShape(QFrame.Shape.NoFrame)
            line.setAttribute(Qt.WidgetAttribute.WA_StyledBackground, True)
            line.setSizePolicy(QSizePolicy.Policy.Expanding, QSizePolicy.Policy.Fixed)
            line.setFixedHeight(1)
            line.installEventFilter(self.sidebar)
            wrap_layout.addWidget(line)
            wrap.setVisible(collapsed)
            self._sidebar_compact_dividers.append(wrap)
            layout.addWidget(wrap)
            return wrap

        while self.sidebar_layout.count():
            child = self.sidebar_layout.takeAt(0)
            if child.widget() is not None:
                child.widget().deleteLater()
            elif child.layout() is not None:
                self._clear_layout(child.layout())

        # Header row inside sidebar
        brand_row = QHBoxLayout()
        brand_row.setContentsMargins(0 if collapsed else 2, 2, 0 if collapsed else 2, 4)
        brand_row.setSpacing(0 if collapsed else 6)
        brand_icon = QLabel(self.sidebar)
        brand_icon.setPixmap(self.icons["brand"].pixmap(24, 24))
        brand_icon.setStyleSheet("background: transparent;")
        brand_icon.setToolTip("File Cleaner (Double-click to expand or collapse sidebar)")
        brand_icon.installEventFilter(self.sidebar)
        brand_icon.setAlignment(
            Qt.AlignmentFlag.AlignCenter
            if collapsed
            else (Qt.AlignmentFlag.AlignLeft | Qt.AlignmentFlag.AlignVCenter)
        )
        brand_icon.setSizePolicy(
            QSizePolicy.Policy.Expanding if collapsed else QSizePolicy.Policy.Fixed,
            QSizePolicy.Policy.Fixed,
        )
        brand_title = QLabel("File Cleaner", self.sidebar)
        brand_title.setObjectName("BrandTitle")
        brand_title.setVisible(not collapsed)
        brand_title.installEventFilter(self.sidebar)
        self._sidebar_text_widgets.append(brand_title)
        brand_row.addWidget(brand_icon)
        brand_row.addWidget(brand_title, 1)
        self._sidebar_brand_row = brand_row
        self._sidebar_brand_icon = brand_icon
        self._sidebar_brand_title = brand_title
        self.sidebar_layout.addLayout(brand_row)

        # Scrollable locations, pins, and resources
        scroll = QScrollArea(self.sidebar)
        self.sidebar_scroll = scroll
        scroll.setObjectName("SidebarScroll")
        scroll.setWidgetResizable(True)
        scroll.setFrameShape(QFrame.Shape.NoFrame)
        scroll.setHorizontalScrollBarPolicy(Qt.ScrollBarPolicy.ScrollBarAlwaysOff)
        scroll.viewport().setObjectName("SidebarViewport")
        scroll.viewport().setAttribute(Qt.WidgetAttribute.WA_StyledBackground, True)
        scroll.viewport().setAutoFillBackground(False)
        scroll.viewport().installEventFilter(self.sidebar)

        body = QWidget(scroll)
        body.setObjectName("SidebarBody")
        body.installEventFilter(self.sidebar)
        body_layout = QVBoxLayout(body)
        body_layout.setContentsMargins(0, 2, 0, 2)
        body_layout.setSpacing(2)

        self.location_buttons = {}

        def add_nav_button(section, title, icon, target_path, is_pin=False):
            btn = SidebarButton(
                f"  {title}",
                sidebar=self.sidebar,
                section=section,
                item_key=str(target_path),
                parent=body,
                icon_size=16,
                compact_width=34,
                custom_icon=icon,
            )
            btn.setFixedHeight(28)
            btn.setProperty("role", "sidebar-icon" if collapsed else "sidebar")
            btn.setToolTip(str(target_path) if is_pin else title)
            btn.set_bar_icon_only(collapsed)
            btn.clicked.connect(lambda _checked=False, p=target_path: self._open_sidebar_location(p))
            btn.setContextMenuPolicy(Qt.ContextMenuPolicy.CustomContextMenu)
            btn.customContextMenuRequested.connect(
                lambda pos, b=btn, p=target_path, pinned=is_pin: self.sidebar_folder_menu(b.mapToGlobal(pos), p, pinned)
            )
            body_layout.addWidget(btn)
            self.location_buttons[target_path] = btn
            self._sidebar_section_buttons[section].append(btn)
            return btn

        def add_sidebar_action(section, key, layout, parent, title, slot, *, icon_name=None, custom_icon=None, tooltip=None):
            btn = SidebarButton(
                f"  {title}",
                sidebar=self.sidebar,
                section=section,
                item_key=key,
                icon_name=icon_name,
                parent=parent,
                icon_size=15,
                compact_width=34,
                custom_icon=custom_icon,
            )
            btn.setFixedHeight(28)
            btn.refresh_icon(self.colors["text"])
            btn.setProperty("role", "sidebar-icon" if collapsed else "sidebar")
            btn.setToolTip(tooltip or title)
            btn.setAccessibleName(title)
            btn.set_bar_icon_only(collapsed)
            btn.clicked.connect(slot)
            layout.addWidget(btn)
            self._sidebar_responsive_buttons.append(btn)
            self._sidebar_section_buttons[section].append(btn)
            return btn

        def add_custom_sidebar_button(section, layout, parent, key, title, default_icon, slot, tooltip=None):
            btn = add_sidebar_action(
                section, key, layout, parent, title, slot,
                custom_icon=self._sidebar_icon_for_entry(key, default_icon), tooltip=tooltip,
            )

            def show_menu(pos):
                menu = QMenu(self)
                self._add_sidebar_icon_actions(menu, key, title, default_icon)
                menu.exec(btn.mapToGlobal(pos))
                menu.deleteLater()

            btn.setContextMenuPolicy(Qt.ContextMenuPolicy.CustomContextMenu)
            btn.customContextMenuRequested.connect(show_menu)
            return btn

        pins_lbl = QLabel("PINS", body)
        pins_lbl.setObjectName("SidebarSection")
        pins_lbl.setContentsMargins(8, 4, 0, 2)
        pins_lbl.setVisible(not collapsed)
        pins_lbl.installEventFilter(self.sidebar)
        self._sidebar_text_widgets.append(pins_lbl)
        body_layout.addWidget(pins_lbl)
        if self.pins:
            add_compact_divider(body_layout, body)
        else:
            hint = QLabel("Drop a folder or app here", body)
            hint.setObjectName("SidebarHint")
            hint.setWordWrap(True)
            hint.setContentsMargins(8, 0, 0, 4)
            hint.setVisible(not collapsed)
            hint.installEventFilter(self.sidebar)
            self._sidebar_text_widgets.append(hint)
            body_layout.addWidget(hint)

        for pin_path in self.pins:
            icon = self._sidebar_icon_for_path(pin_path)
            add_nav_button("pins", pin_path.name or str(pin_path), icon, pin_path, is_pin=True)

        loc_lbl = QLabel("LOCATIONS", body)
        loc_lbl.setObjectName("SidebarSection")
        loc_lbl.setContentsMargins(8, 10, 0, 2)
        loc_lbl.setVisible(not collapsed)
        loc_lbl.installEventFilter(self.sidebar)
        self._sidebar_text_widgets.append(loc_lbl)
        body_layout.addWidget(loc_lbl)
        add_compact_divider(body_layout, body)

        locations_by_key = {str(loc_path): (title, loc_path, icon_key) for title, loc_path, icon_key in self.locations}
        self.recent_files_button = None
        for key in self._sidebar_section_order("locations"):
            if key == "location:recents":
                self.recent_files_button = add_custom_sidebar_button(
                    "locations", body_layout, body, "location:recents", "Recents", "temp",
                    self.show_recent_files, "Show recently modified files",
                )
            elif key in locations_by_key:
                title, loc_path, icon_key = locations_by_key[key]
                add_nav_button("locations", title, self._sidebar_icon_for_path(loc_path, icon_key), loc_path, is_pin=False)
        self._update_sidebar_location()

        resources_lbl = QLabel("RESOURCES", body)
        resources_lbl.setObjectName("SidebarSection")
        resources_lbl.setContentsMargins(8, 10, 0, 2)
        resources_lbl.setVisible(not collapsed)
        resources_lbl.installEventFilter(self.sidebar)
        self._sidebar_text_widgets.append(resources_lbl)
        body_layout.addWidget(resources_lbl)
        add_compact_divider(body_layout, body)
        resource_specs = {
            "resource:browser": ("Browser", "browser", self.toggle_web_browser, "Toggle Web Browser (⌘B)"),
            "resource:ai": ("AI Assistant", "ai", self.toggle_ai_chat, "Toggle AI Assistant (⌘J)"),
        }
        self.browser_button = None
        for key in self._sidebar_section_order("resources"):
            spec = resource_specs.get(key)
            if spec is None:
                continue
            title, default_icon, slot, tooltip = spec
            btn = add_custom_sidebar_button("resources", body_layout, body, key, title, default_icon, slot, tooltip)
            if key == "resource:browser":
                self.browser_button = btn
                self.browser_button.setVisible(ChromiumBrowserWidget.is_available())

        body_layout.addStretch(1)
        self.sidebar_layout.addWidget(scroll, 1)

        # Bottom configurations section (matches body_layout spacing and button sizing)
        config_box = QWidget(self.sidebar)
        config_box.setObjectName("SidebarConfigBox")
        config_box.installEventFilter(self.sidebar)
        config_layout = QVBoxLayout(config_box)
        config_layout.setContentsMargins(0, 0, 0, 0)
        config_layout.setSpacing(2)

        config_lbl = QLabel("CONFIGURATIONS", config_box)
        config_lbl.setObjectName("SidebarSection")
        config_lbl.setContentsMargins(8, 6, 0, 2)
        config_lbl.setVisible(not collapsed)
        config_lbl.installEventFilter(self.sidebar)
        self._sidebar_text_widgets.append(config_lbl)
        config_layout.addWidget(config_lbl)
        add_compact_divider(config_layout, config_box)

        update_btn = ResponsiveButton(
            "  Restart to Update",
            icon_name="update",
            parent=config_box,
            icon_size=15,
            compact_width=34,
        )
        update_btn.setFixedHeight(28)
        update_btn.refresh_icon(self.colors["selected_text"])
        update_btn.setProperty("role", "update-icon" if collapsed else "update")
        update_btn.setToolTip(self._update_tooltip_text())
        update_btn.set_bar_icon_only(collapsed)
        update_btn.clicked.connect(self.relaunch_app)
        update_btn.setVisible(self._update_available)
        config_layout.addWidget(update_btn)
        self.update_button = update_btn
        self._sync_update_ui()

        config_specs = {
            "settings:settings": ("Settings…", "settings", self.show_scan_settings),
            "settings:agent_profile": ("Agent Profile…", "ai", self.show_agent_profile_settings),
            "settings:lock": ("Access Settings…", "lock", self.open_access_settings),
        }
        for key in self._sidebar_section_order("configurations"):
            spec = config_specs.get(key)
            if spec is None:
                continue
            title, default_icon, slot = spec
            add_custom_sidebar_button("configurations", config_layout, config_box, key, title, default_icon, slot)

        self.sidebar_layout.addWidget(config_box)

        # Lay out the scroll area at the sidebar's true width before attaching `body`
        # so freshly constructed buttons never receive a bogus 100px transient resize.
        self.sidebar_layout.activate()
        scroll.setWidget(body)
        body_layout.activate()
        if prev_scroll > 0:
            scroll.verticalScrollBar().setValue(prev_scroll)
        if not collapsed:
            for btn in self._sidebar_all_buttons():
                btn.set_bar_icon_only(False)

        self.sidebar.schedule_compact_sync()

    def _sidebar_all_buttons(self):
        buttons = []
        for btn in list(self.location_buttons.values()) + list(self._sidebar_responsive_buttons):
            if btn is None:
                continue
            try:
                btn.isHidden()
                buttons.append(btn)
            except RuntimeError:
                pass
        if self.update_button is not None:
            try:
                self.update_button.isHidden()
                buttons.append(self.update_button)
            except RuntimeError:
                self.update_button = None
        return buttons

    def _sidebar_layout_overheads(self):
        margins = self.sidebar_layout.contentsMargins()
        sb_w = self.sidebar.width()
        content_w = self.sidebar.contentsRect().width()
        frame_w = max(0, sb_w - content_w) if sb_w > 0 and content_w > 0 else 2
        outer_chrome = margins.left() + margins.right() + frame_w
        scroll_chrome = outer_chrome
        scroll = getattr(self, "sidebar_scroll", None)
        if scroll is not None:
            try:
                s_w = scroll.width()
                vp_w = scroll.viewport().width()
                if sb_w > 0 and s_w > 0 and vp_w > 0 and abs(sb_w - s_w - outer_chrome) <= 12:
                    scroll_chrome = max(outer_chrome, sb_w - vp_w)
                elif s_w > 0 and vp_w > 0 and s_w >= vp_w:
                    scroll_chrome = max(outer_chrome, outer_chrome + (s_w - vp_w))
            except RuntimeError:
                pass
        return outer_chrome, scroll_chrome

    def _sidebar_min_expanded_width(self) -> int:
        if not hasattr(self, "sidebar") or self.sidebar is None:
            return 126
        outer_chrome, scroll_chrome = self._sidebar_layout_overheads()
        need = 126
        brand_title = getattr(self, "_sidebar_brand_title", None)
        if brand_title is not None:
            try:
                title_w = brand_title.fontMetrics().horizontalAdvance(brand_title.text())
                need = max(need, 24 + 6 + title_w + 8 + outer_chrome)
            except RuntimeError:
                self._sidebar_brand_title = None
        for btn in self._sidebar_all_buttons():
            if btn.isHidden():
                continue
            overhead = scroll_chrome if self.sidebar_scroll.isAncestorOf(btn) else outer_chrome
            # ResponsiveButton hides its label when width < expanded_width() - 4;
            # switch the full sidebar to icon mode as soon as any visible option hits that threshold.
            need = max(need, btn.expanded_width() + overhead - 2)
        max_cap = max(126, self.sidebar.maximumWidth() - 16)
        return min(need, max_cap)

    def _sidebar_any_button_collapsed(self) -> bool:
        if not hasattr(self, "sidebar") or self.sidebar is None:
            return False
        outer_chrome, scroll_chrome = self._sidebar_layout_overheads()
        sb_w = self.sidebar.width()
        scroll = getattr(self, "sidebar_scroll", None)
        scroll_ready = (
            scroll is not None
            and sb_w > 0
            and abs(sb_w - scroll.width() - outer_chrome) <= 12
        )
        max_cap = max(126, self.sidebar.maximumWidth() - 16)
        for btn in self._sidebar_all_buttons():
            if btn.isHidden() or btn.width() <= 0:
                continue
            in_scroll = scroll is not None and scroll.isAncestorOf(btn)
            if in_scroll and not scroll_ready:
                continue
            overhead = scroll_chrome if in_scroll else outer_chrome
            if btn.expanded_width() + overhead - 2 > max_cap:
                continue
            if btn.is_icon_only:
                return True
        return False

    def _default_icon_key_for_path(self, path: Path, fallback: str | None = None) -> str:
        for _title, loc, icon_key in self.locations:
            if loc == path:
                return icon_key
        if fallback and fallback in SIDEBAR_ICON_KEYS:
            return fallback
        if path.suffix.lower() == ".app":
            return "apps"
        name_key = (path.name or "").strip().lower()
        return _SMART_FOLDER_ICONS.get(name_key, "folder")

    def _sidebar_icon_for_path(self, path: Path, default_icon_key: str | None = None) -> QIcon:
        key = str(path)
        if key not in self.sidebar_custom_icons and path.suffix.lower() == ".app":
            app_icon = self.file_icons.icon(QFileInfo(str(path)))
            if not app_icon.isNull():
                return app_icon
            return self.icons.get("apps", self.icons["folder"])
        return self._sidebar_icon_for_entry(key, self._default_icon_key_for_path(path, default_icon_key))

    def _sidebar_icon_for_entry(self, key: str, default_icon: str) -> QIcon:
        custom = self.sidebar_custom_icons.get(key, {})
        icon_key = custom.get("icon", default_icon)
        tint = custom.get("color")
        if not tint and icon_key in self.icons:
            return self.icons[icon_key]
        cache_key = (icon_key, tint)
        cached = self._icon_cache.get(cache_key)
        if cached is None:
            cached = make_icon(icon_key, self.colors, tint=tint)
            self._icon_cache[cache_key] = cached
        return cached

    def _collapse_sidebar_to_icons(self):
        if not hasattr(self, "sidebar") or self.sidebar is None:
            return
        if not self.sidebar._compact_mode:
            self.sidebar._compact_mode = True
            self._apply_sidebar_compact_mode(True)
        sizes = self.workspace_splitter.sizes()
        if len(sizes) < 2:
            return
        target = SidebarWidget.COLLAPSED_WIDTH
        if sizes[0] > target:
            delta = sizes[0] - target
            sizes[0] = target
            sizes[1] = max(0, sizes[1] + delta)
            self.workspace_splitter.setSizes(sizes)

    def _expand_sidebar_to_fit(self):
        if not hasattr(self, "sidebar") or self.sidebar is None:
            return
        sizes = self.workspace_splitter.sizes()
        if len(sizes) < 2:
            return
        fit_w = min(
            self.sidebar.maximumWidth(),
            max(180, self._sidebar_min_expanded_width() + 14),
        )
        old_w = sizes[0]
        needed = max(0, fit_w - old_w)
        panel_minimum = self.workspace_splitter.widget(1).minimumSizeHint().width()
        avail_from_panel = max(0, sizes[1] - panel_minimum)
        take = min(needed, avail_from_panel)
        target = old_w + take
        sizes[1] -= take
        if target < fit_w and len(sizes) > 2:
            rem = fit_w - target
            for idx in (2, 3):
                if rem <= 0 or idx >= len(sizes) or sizes[idx] <= 240:
                    continue
                spare = min(rem, sizes[idx] - 240)
                sizes[idx] -= spare
                target += spare
                rem -= spare
        sizes[0] = target
        self.sidebar._compact_mode = False
        self._apply_sidebar_compact_mode(False)
        self.workspace_splitter.setSizes(sizes)
        self.sidebar.schedule_compact_sync()

    def toggle_sidebar_width(self):
        if not hasattr(self, "sidebar") or self.sidebar is None:
            return
        if self.sidebar._compact_mode or self.sidebar.width() <= SidebarWidget.COLLAPSED_WIDTH + 6:
            self._expand_sidebar_to_fit()
        else:
            self._collapse_sidebar_to_icons()

    def _on_sidebar_splitter_released(self, _handle_index: int):
        if not hasattr(self, "sidebar") or self.sidebar is None:
            return
        self.sidebar.sync_compact_mode()
        if self.sidebar._compact_mode or self._sidebar_any_button_collapsed():
            self._collapse_sidebar_to_icons()

    def _on_workspace_splitter_double_clicked(self, handle_index: int):
        if handle_index == 1:
            self.toggle_sidebar_width()

    def _update_sidebar_location(self):
        active = None
        if not self._recent_files_active and self.path is not None:
            active = next((path for path in (self.path, *self.path.parents) if path in self.location_buttons), None)
        for path, btn in self.location_buttons.items():
            current = path == active
            if btn.property("current") != current:
                btn.setProperty("current", current)
                btn.style().unpolish(btn)
                btn.style().polish(btn)
        recents_btn = getattr(self, "recent_files_button", None)
        if recents_btn is not None:
            try:
                if recents_btn.property("current") != self._recent_files_active:
                    recents_btn.setProperty("current", self._recent_files_active)
                    recents_btn.style().unpolish(recents_btn)
                    recents_btn.style().polish(recents_btn)
            except RuntimeError:
                self.recent_files_button = None

    def _apply_sidebar_compact_mode(self, compact: bool):
        brand_row = getattr(self, "_sidebar_brand_row", None)
        if brand_row is not None:
            try:
                brand_row.setContentsMargins(0 if compact else 2, 2, 0 if compact else 2, 4)
                brand_row.setSpacing(0 if compact else 6)
            except RuntimeError:
                self._sidebar_brand_row = None
        brand_icon = getattr(self, "_sidebar_brand_icon", None)
        if brand_icon is not None:
            try:
                brand_icon.setAlignment(
                    Qt.AlignmentFlag.AlignCenter
                    if compact
                    else (Qt.AlignmentFlag.AlignLeft | Qt.AlignmentFlag.AlignVCenter)
                )
                brand_icon.setSizePolicy(
                    QSizePolicy.Policy.Expanding if compact else QSizePolicy.Policy.Fixed,
                    QSizePolicy.Policy.Fixed,
                )
                brand_icon.updateGeometry()
            except RuntimeError:
                self._sidebar_brand_icon = None
        for w in self._sidebar_text_widgets:
            try:
                w.setVisible(not compact)
            except RuntimeError:
                pass
        for div in getattr(self, "_sidebar_compact_dividers", ()):
            try:
                div.setVisible(compact)
            except RuntimeError:
                pass
        role = "sidebar-icon" if compact else "sidebar"
        for btn in list(self.location_buttons.values()) + list(self._sidebar_responsive_buttons):
            try:
                btn.setProperty("role", role)
                btn.set_bar_icon_only(compact)
                style = btn.style()
                if style is not None:
                    style.unpolish(btn)
                    style.polish(btn)
            except RuntimeError:
                pass
        if self.update_button is not None:
            try:
                self.update_button.setProperty("role", "update-icon" if compact else "update")
                self.update_button.set_bar_icon_only(compact)
                style = self.update_button.style()
                if style is not None:
                    style.unpolish(self.update_button)
                    style.polish(self.update_button)
            except RuntimeError:
                self.update_button = None

    def _clear_layout(self, layout):
        while layout.count():
            item = layout.takeAt(0)
            if item.widget() is not None:
                item.widget().deleteLater()
            elif item.layout() is not None:
                self._clear_layout(item.layout())

    def save_sidebar(self, collapsed, pins, custom_icons=None, section_orders=None):
        next_custom = self.sidebar_custom_icons if custom_icons is None else custom_icons
        next_orders = self.sidebar_section_orders if section_orders is None else section_orders
        payload = {
            "collapsed": collapsed,
            "pins": [str(p) for p in pins],
            "custom_icons": next_custom,
            "section_orders": next_orders,
        }
        try:
            write_json(self.sidebar_path, payload)
        except OSError as error:
            QMessageBox.critical(self, "Couldn’t save sidebar", str(error))
            return
        self.sidebar_collapsed = collapsed
        self.pins = pins
        self.sidebar_custom_icons = dict(next_custom)
        self.sidebar_section_orders = {k: list(v) for k, v in next_orders.items()}
        self.render_sidebar()
        self._apply_toolbar_icons()
        self._sync_file_tab_bar()
        self.publish_ui_state()

    def toggle_sidebar(self):
        self.toggle_sidebar_width()

    def is_preview_active(self) -> bool:
        if self.preview_panel is None:
            return False
        if self._preview_pip_window is not None:
            return self._preview_pip_window.isVisible()
        return self.is_preview_docked_visible()

    def is_preview_docked_visible(self) -> bool:
        if self.preview_panel is None or self.preview_panel.in_pip:
            return False
        return bool(self.preview_dock is not None and self.preview_dock.isVisible())

    def show_preview_panel(self) -> None:
        if self.preview_panel is None:
            return
        if self._preview_pip_window is not None:
            self._preview_pip_window.show()
            self._preview_pip_window.raise_()
            self.schedule_pip_workspace_save()
            return
        if self._preview_prefers_pip:
            self.enter_preview_pip(saved_window_state=self._last_preview_pip_state)
            return
        if self.preview_dock is not None:
            self.preview_dock.show()
        self.preview_panel.show()

    def hide_preview_panel(self) -> None:
        if self.preview_panel is None:
            return
        self.preview_panel.stop_media()
        if self._preview_pip_window is not None:
            self._preview_pip_window.finish_geometry_anim()
            self._last_preview_pip_state = self._preview_pip_window.window_state()
            self._preview_pip_window.hide()
            self.schedule_pip_workspace_save()
            return
        self.preview_panel.hide()
        if self.preview_dock is not None:
            self.preview_dock.hide()

    def _on_preview_pip_state_changed(self, pip_win: FloatingPiPWindow) -> None:
        self._last_preview_pip_state = pip_win.window_state()

    def enter_preview_pip(
        self,
        *,
        anchor_global_pos: QPoint | None = None,
        drag_detach: bool = False,
        saved_window_state: dict | None = None,
    ) -> FloatingPiPWindow | None:
        if self.preview_panel is None:
            return None
        existing = self._preview_pip_window
        if existing is not None:
            if anchor_global_pos is not None:
                existing.move_for_drag(anchor_global_pos)
            self.show_preview_panel()
            return existing

        pip_win = FloatingPiPWindow(
            self,
            self,
            title="Preview",
            icon_name="preview",
            on_dock_back=self.exit_preview_pip,
            on_close_pip=self.hide_preview_panel,
            slot_index=0,
            anchor_global_pos=anchor_global_pos,
            default_size=(480, 420),
            min_size=(260, 200),
            dock_tooltip="Dock Preview back into window",
            close_tooltip="Close Preview & stop media",
            mini_tooltip="Collapse Preview to compact bar",
            expand_tooltip="Expand Preview window",
            keep_alive_when_mini=True,
            on_state_changed=self._on_preview_pip_state_changed,
            show_without_activating=True,
        )

        focused = QApplication.focusWidget()
        if focused is self.preview_panel or (focused is not None and self.preview_panel.isAncestorOf(focused)):
            self.tree.setFocus()
        if self._preview_dock_layout is not None:
            self._preview_dock_layout.removeWidget(self.preview_panel)
        if self.preview_dock is not None:
            self.preview_dock.hide()

        self._preview_prefers_pip = True
        self._preview_pip_window = pip_win
        pip_win.add_extra_icon_control(
            "open_ext",
            "Open with default macOS app",
            self.preview_panel.open_externally,
        )
        pip_win.attach_content(self.preview_panel)
        self.preview_panel.set_pip_mode(True, pip_win)
        use_saved = saved_window_state if saved_window_state is not None else (
            self._last_preview_pip_state if anchor_global_pos is None else None
        )
        pip_win.show_for_open(
            slot_index=0,
            anchor_global_pos=anchor_global_pos,
            drag_detach=drag_detach,
            saved_window_state=use_saved,
            apply_mini=(saved_window_state is not None),
        )
        self.schedule_pip_workspace_save()
        return pip_win

    def exit_preview_pip(self, *, dock_visible: bool = True) -> None:
        pip_win = self._preview_pip_window
        self._preview_prefers_pip = False
        self._preview_pip_window = None
        if pip_win is not None:
            self._last_preview_pip_state = pip_win.window_state()
            pip_win.cleanup_pip()
            pip_win.deleteLater()
        if self.preview_panel is None:
            return
        self.preview_panel.set_pip_mode(False, None)
        if self._preview_dock_layout is not None and self.preview_dock is not None:
            self.preview_panel.setParent(self.preview_dock)
            if self._preview_dock_layout.indexOf(self.preview_panel) < 0:
                self._preview_dock_layout.addWidget(self.preview_panel, 1)
        if dock_visible:
            if self.preview_dock is not None:
                self.preview_dock.show()
            self.preview_panel.show()
        else:
            self.preview_panel.hide()
            if self.preview_dock is not None:
                self.preview_dock.hide()
        self.schedule_pip_workspace_save()

    def toggle_preview_pip(self) -> None:
        if self.preview_panel is None:
            return
        if self.preview_panel.in_pip:
            self.exit_preview_pip()
        else:
            if not self.is_preview_active():
                self.show_preview_panel()
                self._sync_preview_to_selection()
            self.enter_preview_pip()

    def toggle_preview(self):
        if self.preview_panel is None:
            return
        if self.is_preview_active():
            self.hide_preview_panel()
        else:
            self.show_preview_panel()
            self._sync_preview_to_selection()

    def toggle_ai_chat(self):
        if self.ai_chat is None:
            return
        # Determine desired state (allow reversing smoothly if toggled mid-animation)
        if self._ai_chat_anim is not None and self._ai_chat_anim.state() == QVariantAnimation.State.Running:
            opening = not self._ai_chat_target_open
            self._ai_chat_anim.stop()
        else:
            opening = not self.ai_chat.isVisible()

        self._ai_chat_target_open = opening
        splitter = self.workspace_splitter

        if opening:
            base_sizes = splitter.sizes()
            total_w = max(sum(base_sizes), self.width() - 40, 800)
            target_w = max(240, min(self._ai_chat_saved_width, max(240, int(total_w * 0.34))))
            start_w = self.ai_chat.width() if self.ai_chat.isVisible() else 0

            self.ai_chat.setMinimumWidth(0)
            self.ai_chat.setMaximumWidth(start_w)
            if not self.ai_chat.isVisible():
                self.ai_chat.show()
            self.ai_chat.refresh_context()

            # Snapshot visible panel widths before sliding in
            snap = splitter.sizes()
            if len(snap) < 5:
                return
            w0, w1, w2, w3, w4 = snap[0], snap[1], snap[2], snap[3], start_w
            preview_vis = self.is_preview_docked_visible()
            browser_vis = self.browser_panel is not None and self.browser_panel.isVisible()

            anim = QVariantAnimation(self)
            anim.setDuration(240)
            anim.setStartValue(start_w)
            anim.setEndValue(target_w)
            anim.setEasingCurve(QEasingCurve.Type.OutCubic)

            def _on_step(val):
                w = int(val)
                delta = w - w4
                self.ai_chat.setMaximumWidth(max(0, w))
                rem = delta
                new_w2 = w2
                new_w3 = w3
                if browser_vis and w3 > 300:
                    take_b = min(max(0, w3 - 300), int(rem * 0.35))
                    new_w3 = max(280, w3 - take_b)
                    rem -= take_b
                if preview_vis and w2 > 220:
                    take_p = min(max(0, w2 - 220), int(rem * 0.45))
                    new_w2 = max(200, w2 - take_p)
                    rem -= take_p
                new_w1 = max(240, w1 - rem)
                splitter.setSizes([
                    w0,
                    new_w1,
                    new_w2 if preview_vis else 0,
                    new_w3 if browser_vis else 0,
                    w,
                ])

            def _on_done():
                if self._ai_chat_target_open:
                    self.ai_chat.setMinimumWidth(190)
                    self.ai_chat.setMaximumWidth(16777215)
                self._ai_chat_anim = None

            anim.valueChanged.connect(_on_step)
            anim.finished.connect(_on_done)
            self._ai_chat_anim = anim
            anim.start()
        else:
            start_w = self.ai_chat.width()
            if start_w >= 200:
                self._ai_chat_saved_width = start_w
            snap = splitter.sizes()
            if len(snap) < 5:
                self.ai_chat.hide()
                return
            w0, w1, w2, w3, w4 = snap[0], snap[1], snap[2], snap[3], start_w
            preview_vis = self.is_preview_docked_visible()
            browser_vis = self.browser_panel is not None and self.browser_panel.isVisible()

            self.ai_chat.setMinimumWidth(0)
            self.ai_chat.setMaximumWidth(start_w)

            anim = QVariantAnimation(self)
            anim.setDuration(200)
            anim.setStartValue(start_w)
            anim.setEndValue(0)
            anim.setEasingCurve(QEasingCurve.Type.InOutCubic)

            def _on_step(val):
                w = int(val)
                freed = w4 - w
                self.ai_chat.setMaximumWidth(max(0, w))
                give_p = int(freed * 0.25) if preview_vis else 0
                give_b = int(freed * 0.25) if browser_vis else 0
                give_main = freed - give_p - give_b
                splitter.setSizes([
                    w0,
                    w1 + give_main,
                    (w2 + give_p) if preview_vis else 0,
                    (w3 + give_b) if browser_vis else 0,
                    w,
                ])

            def _on_done():
                if not self._ai_chat_target_open:
                    self.ai_chat.hide()
                    self.ai_chat.setMinimumWidth(190)
                    self.ai_chat.setMaximumWidth(16777215)
                self._ai_chat_anim = None

            anim.valueChanged.connect(_on_step)
            anim.finished.connect(_on_done)
            self._ai_chat_anim = anim
            anim.start()

    def _focus_in_web_browser(self) -> bool:
        bp = self.browser_panel
        if bp is None or not hasattr(bp, "contains_focus"):
            return False
        focused = QApplication.focusWidget()
        return bp.contains_focus(focused)

    def _focus_in_terminal(self) -> bool:
        tp = self.terminal_panel
        if tp is None or not hasattr(tp, "contains_focus"):
            return False
        focused = QApplication.focusWidget()
        return tp.contains_focus(focused)

    def attach_browser_element(self, element):
        if not self._ai_chat_target_open:
            self.toggle_ai_chat()
        self.ai_chat.attach_browser_element(element)

    def populate_project_menu(self, menu):
        editor = self.project_editor
        menu.clear()
        menu.addAction("Add Project…", self.show_project_setup)
        menu.addAction("New Project Folder…", lambda: self.show_project_setup(new_folder=True))
        if editor.recent:
            recent = menu.addMenu("Recent Projects")
            recent.setToolTipsVisible(True)
            for project in editor.recent:
                action = recent.addAction(project.name.replace("&", "&&"))
                action.setToolTip("\n".join(map(str, project.folders)))
                action.triggered.connect(lambda _checked=False, entry=project: self.open_project(entry))
        if editor.project is not None:
            menu.addSeparator()
            menu.addAction("Project Chat", self.show_project_chat)
            menu.addAction("Show Code Editor", self.show_project_editor)
            self.populate_project_folders(menu.addMenu("Browse Project Folders"))
            menu.addAction("Edit Project Folders…", lambda: self.show_project_setup(editing=True))
            terminal_menu = menu.addMenu("Open Project Terminal")
            for folder in editor.project.folders:
                action = terminal_menu.addAction(str(folder).replace("&", "&&"))
                action.triggered.connect(lambda _checked=False, path=folder: self.open_in_terminal(path))
            menu.addAction("Close Project", lambda: self.open_project(None))
        if getattr(self, "imaginy_print_bot", None) is not None:
            menu.addSeparator()
            bot_label = (
                "Imaginy Print AI Bot (Running)…"
                if self.imaginy_print_bot.is_bot_running()
                else "Imaginy Print AI Bot…"
            )
            menu.addAction(bot_label, self.open_imaginy_print_bot)

    def open_imaginy_print_bot(self):
        if getattr(self, "imaginy_print_bot", None) is not None:
            self.imaginy_print_bot.open_dialog()

    def populate_project_folders(self, menu):
        project = self.project_editor.project
        if project is not None:
            for folder in project.folders:
                action = menu.addAction(str(folder).replace("&", "&&"))
                action.triggered.connect(lambda _checked=False, path=folder: self.browse_project_folder(path))

    def browse_project_folder(self, folder):
        if not folder.is_dir():
            QMessageBox.warning(self, "Folder unavailable", str(folder))
            return
        self.navigate(folder)
        self.tree.setFocus()

    def show_project_setup(self, *, new_folder=False, editing=False):
        self.project_setup.begin(new_folder=new_folder,
                                 project=self.project_editor.project if editing else None)

    def show_project_chat(self):
        if self.project_editor.project is None:
            return
        self.ai_chat.show_chat_view()
        if not self._ai_chat_target_open:
            self.toggle_ai_chat()
        self.ai_chat.input_box.setFocus()

    def project_editor_visible(self):
        return self._ai_chat_target_open and self.ai_chat.editor_selected()

    def show_project_editor(self):
        if self.project_editor.project is None:
            return
        self.ai_chat.show_editor_view()
        if not self._ai_chat_target_open:
            self.toggle_ai_chat()
        if self.project_editor.current is not None:
            self.project_editor.current.setFocus()

    def can_switch_project(self):
        if not self.ai_chat.busy and not self.ai_chat._project_sending:
            return True
        QMessageBox.information(self, "AI request in progress", "Finish or stop the current request before switching chats or projects.")
        return False

    def open_project(self, project, *, show_editor=False, editor_confirmed=False, chat_id=None):
        editor = self.project_editor
        if isinstance(project, Path):
            try:
                root = project.resolve(strict=True)
                if not root.is_dir() or ".git" in root.parts:
                    raise ValueError("Choose a project folder outside Git’s internal directory.")
            except (OSError, RuntimeError, ValueError) as exc:
                QMessageBox.warning(self, "Couldn’t open project", str(exc))
                return False
            project = next((entry for entry in editor.recent if entry.key == str(root)), Project.single_folder(root))
        if project != editor.project:
            if not self.can_switch_project() or (not editor_confirmed and not editor.can_close()):
                return False
            editor.close_tabs()
            editor.set_project(project)
            self.ai_chat.switch_project(project, chat_id=chat_id)
        elif chat_id is not None:
            if not self.can_switch_project() or not self.ai_chat.open_chat(chat_id):
                return False
        if project is not None:
            editor.remember(project)
        self.project_setup.hide()
        if project is not None:
            if show_editor:
                self.show_project_editor()
            else:
                self.show_project_chat()
        self.ai_chat.refresh_projects()
        self.save_workspace()
        return True

    def edit_project_file(self, path, *, current_project_only=False):
        try:
            path = path.resolve(strict=True)
            if ".git" in path.parts:
                raise ValueError("Choose a project file outside Git’s internal directory.")
            project = self.project_editor.project
            if project is None or project.folder_for(path) is None:
                if current_project_only:
                    return False
                project = next((parent for parent in path.parents if (parent / ".git").exists()), path.parent)
                decode_source(read_source(path))
        except (OSError, RuntimeError, ValueError) as exc:
            if not current_project_only:
                QMessageBox.warning(self, "Couldn’t open file", str(exc))
            return False
        if project == self.project_editor.project:
            if not self.project_editor_visible():
                self.show_project_editor()
        elif not self.open_project(project, show_editor=True):
            return False
        return self.project_editor.open_file(path, quiet=current_project_only) is not None

    def _refresh_or_reload_browser(self):
        bp = self.browser_panel
        if bp is not None and bp.isVisible() and getattr(bp, "web_browser", None) is not None and self._focus_in_web_browser():
            bp.web_browser.reload_active_tab()
            return
        self.start_scan(force=False)

    def focus_filter_or_browser_find(self):
        bp = self.browser_panel
        if bp is not None and bp.isVisible() and getattr(bp, "web_browser", None) is not None and self._focus_in_web_browser():
            bp.web_browser.toggle_find_bar()
            return
        focused = QApplication.focusWidget()
        if self.project_editor_visible() and focused is not None and self.project_editor.isAncestorOf(focused):
            self.project_editor.show_find()
            return
        self.filter_entry.setFocus()

    def open_web_browser_panel(
        self,
        *,
        url: str | None = None,
        file_path: Path | None = None,
        focus_url: bool = True,
        new_tab: bool = False,
    ) -> None:
        bp = self.browser_panel
        if bp is None or not hasattr(bp, "open_browser") or not ChromiumBrowserWidget.is_available():
            return
        was_hidden = not bp.isVisible()
        if was_hidden:
            snap = self.workspace_splitter.sizes()
            bp.show()
            if len(snap) >= 5:
                w0, w1, w2, _w3, w4 = snap[0], snap[1], snap[2], snap[3], snap[4]
                preview_vis = self.is_preview_docked_visible()
                chat_vis = self.ai_chat is not None and self.ai_chat.isVisible()
                total = max(sum(snap), self.width() - 28, 1080)
                target_w = max(360, min(self._browser_saved_width, int(total * 0.48)))
                rem = target_w
                new_w2 = w2
                if preview_vis and w2 > 260:
                    take_p = min(w2 - 240, int(rem * 0.35))
                    new_w2 = w2 - take_p
                    rem -= take_p
                new_w1 = max(260, w1 - rem)
                self.workspace_splitter.setSizes([
                    w0,
                    new_w1,
                    new_w2 if preview_vis else 0,
                    target_w,
                    w4 if chat_vis else 0,
                ])
        bp.open_browser(url=url, file_path=file_path, focus_url=focus_url, new_tab=new_tab)
        if self.ai_chat is not None:
            self.ai_chat.refresh_browser_context()

    def close_web_browser_panel(self) -> None:
        bp = self.browser_panel
        if bp is None or not bp.isVisible() or not hasattr(bp, "close_panel"):
            return
        cur_w = bp.width()
        if cur_w >= 280:
            self._browser_saved_width = cur_w
        snap = self.workspace_splitter.sizes()
        bp.close_panel()
        if self.ai_chat is not None:
            self.ai_chat.refresh_browser_context()
        if len(snap) >= 5:
            w0, w1, w2, w3, w4 = snap[0], snap[1], snap[2], snap[3], snap[4]
            preview_vis = self.is_preview_docked_visible()
            chat_vis = self.ai_chat is not None and self.ai_chat.isVisible()
            self.workspace_splitter.setSizes([
                w0,
                w1 + max(0, w3),
                w2 if preview_vis else 0,
                0,
                w4 if chat_vis else 0,
            ])

    def toggle_web_browser(self, _checked=False, *, url: str | None = None):
        bp = self.browser_panel
        if bp is None or not hasattr(bp, "open_browser") or not ChromiumBrowserWidget.is_available():
            return
        if bp.isVisible() and url is None:
            self.close_web_browser_panel()
            return
        self.open_web_browser_panel(url=url, focus_url=(url is None))

    def add_pins(self, paths):
        pins = self.pins.copy()
        known = set(pins) | {path for _title, path, _icon in self.locations}
        for path in paths:
            path = Path(os.path.abspath(path))
            if path not in known and path.is_dir():
                known.add(path)
                pins.append(path)
        if pins != self.pins:
            self.save_sidebar(self.sidebar_collapsed, pins)

    def remove_pin(self, path):
        self.save_sidebar(self.sidebar_collapsed, [pin for pin in self.pins if pin != path])

    def _open_sidebar_location(self, path: Path):
        if QApplication.keyboardModifiers() & Qt.KeyboardModifier.ControlModifier:
            self.open_folder_in_new_tab(path, switch=True)
            return
        self.navigate(path)

    def _customize_sidebar_icon(self, key: str, title: str, default_icon: str, detail: str | None):
        current = self.sidebar_custom_icons.get(key, {})
        dlg = SidebarIconDialog(
            self,
            title=title,
            current_icon=current.get("icon", default_icon),
            current_color=current.get("color"),
            default_icon=default_icon,
            detail=detail,
        )
        if dlg.exec() != QDialog.DialogCode.Accepted:
            return
        updated = dict(self.sidebar_custom_icons)
        if dlg.reset_requested or (dlg.selected_icon == default_icon and not dlg.selected_color):
            updated.pop(key, None)
        else:
            entry: dict[str, str] = {}
            if dlg.selected_icon != default_icon:
                entry["icon"] = dlg.selected_icon
            if dlg.selected_color:
                entry["color"] = dlg.selected_color
            if entry:
                updated[key] = entry
            else:
                updated.pop(key, None)
        self.save_sidebar(self.sidebar_collapsed, self.pins, custom_icons=updated)

    def _reset_sidebar_icon(self, key: str):
        if key not in self.sidebar_custom_icons:
            return
        updated = dict(self.sidebar_custom_icons)
        updated.pop(key, None)
        self.save_sidebar(self.sidebar_collapsed, self.pins, custom_icons=updated)

    def _add_sidebar_icon_actions(self, menu: QMenu, key: str, title: str, default_icon: str, detail: str | None = None):
        menu.addAction("Customize Icon & Color…", lambda: self._customize_sidebar_icon(key, title, default_icon, detail))
        if key in self.sidebar_custom_icons:
            menu.addAction("Reset Icon to Default", lambda: self._reset_sidebar_icon(key))

    def _toolbar_icon_specs(self):
        return (
            ("toolbar:back", "Back", "back", self.back_button, "back"),
            ("toolbar:forward", "Forward", "forward", self.forward_button, "forward"),
            ("toolbar:up", "Enclosing Folder", "up", self.up_button, "up"),
            ("toolbar:home", "Home", "home", self.home_button, "home"),
            ("toolbar:filter", "Filter", "search", self.filter_entry, "search"),
            ("toolbar:refresh", "Refresh", "refresh", self.scan_button, "refresh"),
            ("toolbar:notifications", "Notifications", "bell", self.notifications_button, "bell"),
            ("toolbar:storage", "Storage tools", "wand", self.storage.menu_btn, "wand"),
        )

    def _toolbar_button_icon(self, key: str, default_icon: str, *, ui_name: str, size: int = 16):
        custom = self.sidebar_custom_icons.get(key, {})
        icon_key = custom.get("icon", default_icon)
        tint = custom.get("color")
        if icon_key in SIDEBAR_ICON_KEYS:
            fallback = default_icon if default_icon in SIDEBAR_ICON_KEYS else icon_key
            return self._sidebar_icon_for_entry(key, fallback)
        return make_ui_icon(ui_name, tint or self.colors["text"], size)

    def _apply_toolbar_icons(self):
        if not getattr(self, "back_button", None):
            return
        c = self.colors
        for key, _title, default_icon, widget, ui_name in self._toolbar_icon_specs():
            if widget is self.scan_button and getattr(self.scan_button, "_icon_name", "") == "stop":
                continue
            icon = self._toolbar_button_icon(key, default_icon, ui_name=ui_name, size=16)
            if widget is self.filter_entry:
                muted = self.sidebar_custom_icons.get(key, {}).get("color") or c["muted"]
                self.filter_entry.refresh_icon(c["text"], muted, icon=icon, leading_icon=icon)
            elif widget is self.notifications_button:
                if callable(getattr(widget, "icon_provider", None)):
                    self.notifications._sync_bell_button()
                else:
                    widget.setIcon(icon)
            else:
                widget.setIcon(icon)

    def _apply_storage_tool_icon(self):
        storage = getattr(self, "storage", None)
        if storage is None or not hasattr(storage, "menu_btn"):
            return
        storage.menu_btn.setIcon(self._toolbar_button_icon("toolbar:storage", "wand", ui_name="wand", size=14))

    def _bind_toolbar_icon_menus(self):
        def bind(widget, key, title, default_icon):
            target = widget.button if widget is self.filter_entry else widget
            target.setContextMenuPolicy(Qt.ContextMenuPolicy.CustomContextMenu)

            def show_menu(pos, w=target, k=key, t=title, d=default_icon):
                menu = QMenu(self)
                self._add_sidebar_icon_actions(menu, k, t, d)
                menu.exec(w.mapToGlobal(pos))
                menu.deleteLater()

            target.customContextMenuRequested.connect(show_menu)

        for key, title, default_icon, widget, _ui in self._toolbar_icon_specs():
            if widget is getattr(self.storage, "menu_btn", None):
                continue
            bind(widget, key, title, default_icon)

        def notification_icon(dnd=False, color="#FFFFFF"):
            key = "toolbar:notifications"
            custom = self.sidebar_custom_icons.get(key, {})
            if dnd and "icon" not in custom:
                return make_ui_icon("bell_off", custom.get("color") or color, 16)
            return self._toolbar_button_icon(key, "bell", ui_name="bell", size=16)

        self.notifications_button.icon_provider = notification_icon

    def sidebar_folder_menu(self, global_pos: QPoint, path: Path, is_pin: bool = False):
        menu = QMenu(self)
        open_tab = menu.addAction("Open in New Tab")
        open_tab.triggered.connect(lambda: self.open_folder_in_new_tab(path, switch=True))
        menu.addSeparator()
        self._add_sidebar_icon_actions(
            menu, str(path), self._tab_display_title(path), self._default_icon_key_for_path(path), detail=str(path)
        )
        menu.addSeparator()
        open_term = menu.addAction("Open Terminal Here")
        open_term.triggered.connect(lambda: self.open_in_terminal(path))
        find_dups = menu.addAction("Find Duplicate Files…")
        find_dups.triggered.connect(lambda: self.find_duplicates(path))
        if is_pin:
            menu.addSeparator()
            action = menu.addAction("Remove Pin")
            action.triggered.connect(lambda: self.remove_pin(path))
        menu.exec(global_pos)
        menu.deleteLater()

    def poll_native_events(self):
        if self.next_native_event is None:
            return
        while payload := self.next_native_event():
            event = json.loads(payload)
            etype = event.get("type")
            if etype == "folder":
                self.folder_access.receive_selection(event.get("path"), event.get("bookmark"))
            elif etype == "thumbnail":
                self.show_inspector_thumbnail(event)
            elif etype == "drop":
                self.add_pins(event.get("paths", []))

    # ------------------------------------------------------------------
    # Finder-Style File Browser Tabs
    # ------------------------------------------------------------------

    def current_file_tab(self) -> FileBrowserTab | None:
        if 0 <= self.active_file_tab_index < len(self.file_tabs):
            return self.file_tabs[self.active_file_tab_index]
        return None

    def _tab_display_title(self, path: Path) -> str:
        for title, loc, _icon_key in self.locations:
            if loc == path:
                return title
        return path.name or "/"

    def _tab_icon(self, path: Path) -> QIcon:
        return self._sidebar_icon_for_path(path)

    def _save_active_file_tab_state(self) -> None:
        tab = self.current_file_tab()
        if tab is None or self.path is None:
            return
        tab.path = self.path
        tab.history = list(self.history) if self.history else [self.path]
        tab.history_index = max(0, min(self.history_index, len(tab.history) - 1))
        tab.filter_text = self.filter_entry.text()
        if self.items:
            tab.scroll_pos = self._folder_scroll()
            tab.horizontal_scroll = self.tree.horizontalScrollBar().value()
            tab.selected_names = [item.name for item in self.selected_items()]
            current = self.tree.currentItem()
            tab.current_item = current.data(0, Qt.ItemDataRole.UserRole) if current is not None else None

    def _sync_tab_menu_actions(self) -> None:
        multi = len(self.file_tabs) > 1
        in_browser = self._focus_in_web_browser()
        in_terminal = self._focus_in_terminal()
        term_multi = bool(in_terminal and self.terminal_panel is not None and self.terminal_panel.session_count() > 1)
        if hasattr(self, "close_tab_action"):
            self.close_tab_action.setEnabled(in_browser or in_terminal or multi)
        if hasattr(self, "close_other_tabs_action"):
            self.close_other_tabs_action.setEnabled(term_multi if in_terminal else multi)
        if hasattr(self, "reopen_tab_action"):
            self.reopen_tab_action.setEnabled(bool(self._closed_file_tabs))
        if hasattr(self, "prev_tab_action"):
            self.prev_tab_action.setEnabled(in_browser or term_multi or multi)
        if hasattr(self, "next_tab_action"):
            self.next_tab_action.setEnabled(in_browser or term_multi or multi)
        if hasattr(self, "toggle_tab_bar_action"):
            if in_terminal and self.terminal_panel is not None:
                showing = term_multi or getattr(self.terminal_panel, "_always_show_tab_bar", False)
                self.toggle_tab_bar_action.setText("Hide Tab Bar" if showing else "Show Tab Bar")
                self.toggle_tab_bar_action.setEnabled(not term_multi)
            else:
                showing = multi or self.always_show_tab_bar
                self.toggle_tab_bar_action.setText("Hide Tab Bar" if showing else "Show Tab Bar")
                self.toggle_tab_bar_action.setEnabled(in_browser or not multi)

    def _sync_file_tab_bar(self) -> None:
        strip = self.file_tab_strip
        if strip is None:
            return
        visuals = []
        for tab in self.file_tabs:
            title = self._tab_display_title(tab.path)
            has_filter = bool(tab.filter_text.strip())
            tooltip = f"{tab.path}\nFilter: {tab.filter_text.strip()}" if has_filter else str(tab.path)
            visuals.append(FileTabVisual(
                title=title,
                tooltip=tooltip,
                icon=self._tab_icon(tab.path),
                has_filter=has_filter,
            ))
        strip.set_tabs(visuals, self.active_file_tab_index)
        should_show = len(self.file_tabs) > 1 or self.always_show_tab_bar
        if strip.isVisible() != should_show:
            strip.setVisible(should_show)
        if self.tree.property("tabsVisible") != should_show:
            self.tree.setProperty("tabsVisible", should_show)
            style = self.tree.style()
            if style is not None:
                style.unpolish(self.tree)
                style.polish(self.tree)
        self._sync_tab_menu_actions()

    def activate_file_tab(self, index: int) -> None:
        if not (0 <= index < len(self.file_tabs)):
            return
        if index == self.active_file_tab_index and self.path == self.file_tabs[index].path:
            self._sync_file_tab_bar()
            return
        self._save_active_file_tab_state()
        self.active_file_tab_index = index
        tab = self.file_tabs[index]
        self.history = list(tab.history) if tab.history else [tab.path]
        self.history_index = max(0, min(tab.history_index, len(self.history) - 1))
        self._pending_tab_restore = {
            "selected": list(tab.selected_names),
            "current_item": tab.current_item,
            "horizontal_scroll": tab.horizontal_scroll,
        }
        self.show_location(
            tab.path,
            from_tab_switch=True,
            tab_filter=tab.filter_text,
            tab_scroll=tab.scroll_pos,
        )

    def new_file_tab(self, path=None, *, switch: bool = True, after_current: bool = False) -> FileBrowserTab:
        target = Path(os.path.abspath(path)) if path is not None else (self.path or (self.home / "Library"))
        self._save_active_file_tab_state()
        tab = FileBrowserTab(path=target, history=[target], history_index=0)
        if after_current and 0 <= self.active_file_tab_index < len(self.file_tabs):
            insert_at = self.active_file_tab_index + 1
            self.file_tabs.insert(insert_at, tab)
        else:
            insert_at = len(self.file_tabs)
            self.file_tabs.append(tab)
        if switch or self.active_file_tab_index < 0:
            self.active_file_tab_index = insert_at
            self.history = list(tab.history)
            self.history_index = tab.history_index
            self._pending_tab_restore = None
            self.show_location(tab.path, from_tab_switch=True, tab_filter="", tab_scroll=None)
        else:
            self._sync_file_tab_bar()
            self.publish_ui_state()
        return tab

    def open_folder_in_new_tab(self, path: Path, *, switch: bool = True) -> FileBrowserTab:
        return self.new_file_tab(path, switch=switch, after_current=True)

    def duplicate_file_tab(self, index: int | None = None) -> FileBrowserTab | None:
        self._save_active_file_tab_state()
        idx = self.active_file_tab_index if index is None else index
        if not (0 <= idx < len(self.file_tabs)):
            return self.new_file_tab(switch=True)
        src = self.file_tabs[idx]
        clone = FileBrowserTab(
            path=src.path,
            history=list(src.history),
            history_index=src.history_index,
            filter_text=src.filter_text,
            scroll_pos=src.scroll_pos,
            horizontal_scroll=src.horizontal_scroll,
        )
        insert_at = idx + 1
        self.file_tabs.insert(insert_at, clone)
        self.active_file_tab_index = insert_at
        self.history = list(clone.history)
        self.history_index = clone.history_index
        self._pending_tab_restore = {
            "selected": [],
            "current_item": None,
            "horizontal_scroll": clone.horizontal_scroll,
        }
        self.show_location(
            clone.path,
            from_tab_switch=True,
            tab_filter=clone.filter_text,
            tab_scroll=clone.scroll_pos,
        )
        return clone

    def close_file_tab(self, index: int | None = None) -> None:
        if len(self.file_tabs) <= 1:
            return
        idx = self.active_file_tab_index if index is None else index
        if not (0 <= idx < len(self.file_tabs)):
            return
        closing_active = idx == self.active_file_tab_index
        if closing_active:
            self._save_active_file_tab_state()
        removed = self.file_tabs.pop(idx)
        self._closed_file_tabs.append(removed)
        if len(self._closed_file_tabs) > 20:
            self._closed_file_tabs = self._closed_file_tabs[-20:]

        if closing_active:
            next_idx = min(idx, len(self.file_tabs) - 1)
            self.active_file_tab_index = -1
            self.activate_file_tab(next_idx)
        else:
            if idx < self.active_file_tab_index:
                self.active_file_tab_index -= 1
            self._sync_file_tab_bar()
            self.publish_ui_state()

    def close_current_file_tab(self) -> None:
        self.close_file_tab(self.active_file_tab_index)

    def close_other_file_tabs(self, keep_index: int) -> None:
        if len(self.file_tabs) <= 1 or not (0 <= keep_index < len(self.file_tabs)):
            return
        self._save_active_file_tab_state()
        kept = self.file_tabs[keep_index]
        for i, tab in enumerate(self.file_tabs):
            if i != keep_index:
                self._closed_file_tabs.append(tab)
        if len(self._closed_file_tabs) > 20:
            self._closed_file_tabs = self._closed_file_tabs[-20:]
        was_active = keep_index == self.active_file_tab_index
        self.file_tabs = [kept]
        if was_active:
            self.active_file_tab_index = 0
            self._sync_file_tab_bar()
            self.publish_ui_state()
        else:
            self.active_file_tab_index = -1
            self.activate_file_tab(0)

    def close_file_tabs_to_right(self, index: int) -> None:
        if not (0 <= index < len(self.file_tabs) - 1):
            return
        self._save_active_file_tab_state()
        removed = self.file_tabs[index + 1:]
        self.file_tabs = self.file_tabs[:index + 1]
        self._closed_file_tabs.extend(removed)
        if len(self._closed_file_tabs) > 20:
            self._closed_file_tabs = self._closed_file_tabs[-20:]
        if self.active_file_tab_index > index:
            self.active_file_tab_index = -1
            self.activate_file_tab(index)
        else:
            self._sync_file_tab_bar()
            self.publish_ui_state()

    def reopen_closed_file_tab(self) -> None:
        while self._closed_file_tabs:
            tab = self._closed_file_tabs.pop()
            target = tab.path
            while not target.is_dir() and target != target.parent:
                target = target.parent
            if not target.is_dir():
                target = self.home
            tab.path = target
            self._save_active_file_tab_state()
            insert_at = self.active_file_tab_index + 1 if 0 <= self.active_file_tab_index < len(self.file_tabs) else len(self.file_tabs)
            self.file_tabs.insert(insert_at, tab)
            self.active_file_tab_index = insert_at
            self.history = list(tab.history) if tab.history else [target]
            self.history_index = max(0, min(tab.history_index, len(self.history) - 1))
            self._pending_tab_restore = {
                "selected": list(tab.selected_names),
                "current_item": tab.current_item,
                "horizontal_scroll": tab.horizontal_scroll,
            }
            self.show_location(
                target,
                from_tab_switch=True,
                tab_filter=tab.filter_text,
                tab_scroll=tab.scroll_pos,
            )
            return

    def move_file_tab(self, from_index: int, to_index: int) -> None:
        if not (0 <= from_index < len(self.file_tabs)) or not (0 <= to_index < len(self.file_tabs)):
            return
        if from_index == to_index:
            return
        tab = self.file_tabs.pop(from_index)
        self.file_tabs.insert(to_index, tab)
        if self.active_file_tab_index == from_index:
            self.active_file_tab_index = to_index
        elif from_index < self.active_file_tab_index <= to_index:
            self.active_file_tab_index -= 1
        elif to_index <= self.active_file_tab_index < from_index:
            self.active_file_tab_index += 1
        self._sync_file_tab_bar()

    def switch_file_tab(self, delta: int) -> None:
        count = len(self.file_tabs)
        if count <= 1:
            return
        self.activate_file_tab((self.active_file_tab_index + delta) % count)

    def toggle_tab_bar(self) -> None:
        if len(self.file_tabs) > 1:
            return
        self.always_show_tab_bar = not self.always_show_tab_bar
        self._sync_file_tab_bar()

    def _open_dropped_folders_in_tabs(self, folders: list[Path]) -> None:
        for i, folder in enumerate(folders):
            self.new_file_tab(folder, switch=(i == len(folders) - 1))

    def _handle_files_dropped_on_tab(self, tab_index: int, paths: list[Path], modifiers) -> None:
        if not (0 <= tab_index < len(self.file_tabs)) or not paths:
            return
        dest_dir = self.file_tabs[tab_index].path
        is_copy = self._should_copy_on_drop(paths, dest_dir, modifiers)
        if not is_copy and all(p.parent == dest_dir for p in paths):
            return
        QTimer.singleShot(0, lambda s=list(paths), d=dest_dir, m=not is_copy: self.transfer_files(s, d, move=m))

    def _on_file_pip_state_changed(self, pip_win: FloatingPiPWindow) -> None:
        self._last_file_pip_state = pip_win.window_state()

    def _spawn_file_tab_pip(
        self,
        tab: FileBrowserTab,
        *,
        anchor_global_pos: QPoint | None = None,
        drag_detach: bool = False,
        saved_window_state: dict | None = None,
        sort_col: str = "name",
        sort_desc: bool = False,
        _from_restore: bool = False,
    ) -> FloatingPiPWindow:
        slot_idx = len(self._file_tab_pip_windows)
        title = self._tab_display_title(tab.path)
        icon = self._tab_icon(tab.path)

        pip_win = FloatingPiPWindow(
            self,
            self,
            title=title,
            icon=icon,
            icon_name="folder",
            on_dock_back=lambda t=tab: self.exit_file_tab_pip(t, dock_back=True, focus_tab=True),
            on_close_pip=lambda t=tab: self.exit_file_tab_pip(t, dock_back=False, focus_tab=False),
            slot_index=slot_idx,
            anchor_global_pos=anchor_global_pos,
            default_size=(520, 380),
            min_size=(300, 200),
            dock_tooltip="Return to File Browser Tabs",
            close_tooltip="Close floating folder tab",
            mini_tooltip="Collapse folder tab to compact bar",
            expand_tooltip="Expand folder tab",
            on_state_changed=self._on_file_pip_state_changed,
        )

        def _on_view_meta(view_obj, win=pip_win):
            win.set_title(
                self._tab_display_title(view_obj.current_path),
                tooltip=f"{view_obj.current_path}\nDrag to move · Double-click to return to tabs",
            )
            win.set_icon(self._tab_icon(view_obj.current_path))

        view = FloatingFileTabView(
            self,
            tab,
            on_meta_changed=_on_view_meta,
            sort_col=sort_col,
            sort_desc=sort_desc,
        )
        view.attach_pip_header_controls(pip_win)
        pip_win.attach_content(view)
        pip_win.set_title(title, tooltip=f"{tab.path}\nDrag to move · Double-click to return to tabs")
        self._file_tab_pip_windows[id(tab)] = (tab, pip_win, view)
        use_saved = saved_window_state if saved_window_state is not None else (
            self._last_file_pip_state if (anchor_global_pos is None and slot_idx == 0) else None
        )
        pip_win.show_for_open(
            slot_index=slot_idx,
            anchor_global_pos=anchor_global_pos,
            drag_detach=drag_detach,
            saved_window_state=use_saved,
            apply_mini=(saved_window_state is not None),
        )
        if not _from_restore:
            self.publish_ui_state()
            self.schedule_pip_workspace_save()
        return pip_win

    def enter_file_tab_pip(
        self,
        index: int,
        *,
        anchor_global_pos: QPoint | None = None,
        drag_detach: bool = False,
    ) -> FloatingPiPWindow | None:
        if not (0 <= index < len(self.file_tabs)):
            return None
        self._save_active_file_tab_state()
        if len(self.file_tabs) > 1:
            closing_active = index == self.active_file_tab_index
            tab = self.file_tabs.pop(index)
            tab._pip_bar_index = index
            if closing_active:
                next_idx = min(index, len(self.file_tabs) - 1)
                self.active_file_tab_index = -1
                self.activate_file_tab(next_idx)
            else:
                if index < self.active_file_tab_index:
                    self.active_file_tab_index -= 1
                self._sync_file_tab_bar()
        else:
            src = self.file_tabs[index]
            tab = FileBrowserTab(
                path=src.path,
                history=list(src.history),
                history_index=src.history_index,
                filter_text=src.filter_text,
                scroll_pos=src.scroll_pos,
                horizontal_scroll=src.horizontal_scroll,
            )
            tab._pip_bar_index = len(self.file_tabs)

        return self._spawn_file_tab_pip(
            tab,
            anchor_global_pos=anchor_global_pos,
            drag_detach=drag_detach,
        )

    def exit_file_tab_pip(
        self,
        tab: FileBrowserTab,
        *,
        dock_back: bool = True,
        focus_tab: bool = True,
    ) -> None:
        entry = self._file_tab_pip_windows.pop(id(tab), None)
        if entry is not None:
            _tab, pip_win, view = entry
            self._last_file_pip_state = pip_win.window_state()
            view.sync_to_tab()
            pip_win.cleanup_pip()
            view.deleteLater()
            pip_win.deleteLater()
        if dock_back:
            self._save_active_file_tab_state()
            saved_idx = getattr(tab, "_pip_bar_index", None)
            insert_at = max(0, min(int(saved_idx), len(self.file_tabs))) if saved_idx is not None else len(self.file_tabs)
            self.file_tabs.insert(insert_at, tab)
            if focus_tab:
                self.active_file_tab_index = -1
                self.activate_file_tab(insert_at)
                self.raise_()
                self.activateWindow()
            else:
                if insert_at <= self.active_file_tab_index:
                    self.active_file_tab_index += 1
                self._sync_file_tab_bar()
        else:
            self._closed_file_tabs.append(tab)
            if len(self._closed_file_tabs) > 20:
                self._closed_file_tabs = self._closed_file_tabs[-20:]
        self.publish_ui_state()
        self.schedule_pip_workspace_save()

    def show_file_tab_context_menu(self, index: int, global_pos: QPoint) -> None:
        menu = QMenu(self)
        menu.addAction("New Tab", lambda: self.new_file_tab(switch=True))
        if 0 <= index < len(self.file_tabs):
            tab = self.file_tabs[index]
            menu.addAction("Duplicate Tab", lambda i=index: self.duplicate_file_tab(i))
            menu.addAction("Float in Picture in Picture", lambda i=index: self.enter_file_tab_pip(i))
            menu.addSeparator()
            menu.addAction("Reveal in Finder", lambda p=tab.path: self.reveal_paths(p))
            menu.addAction("Open Terminal Here", lambda p=tab.path: self.open_in_terminal(p))
            menu.addSeparator()
            act_close = menu.addAction("Close Tab", lambda i=index: self.close_file_tab(i))
            act_close.setEnabled(len(self.file_tabs) > 1)
            act_other = menu.addAction("Close Other Tabs", lambda i=index: self.close_other_file_tabs(i))
            act_other.setEnabled(len(self.file_tabs) > 1)
            act_right = menu.addAction("Close Tabs to the Right", lambda i=index: self.close_file_tabs_to_right(i))
            act_right.setEnabled(index < len(self.file_tabs) - 1)
        if self._closed_file_tabs:
            menu.addSeparator()
            menu.addAction("Reopen Closed Tab", self.reopen_closed_file_tab)
        menu.exec(global_pos)

    def _handle_new_tab_shortcut(self) -> None:
        bp = self.browser_panel
        if bp is not None and bp.isVisible() and getattr(bp, "web_browser", None) is not None and self._focus_in_web_browser():
            bp.web_browser.new_tab(switch=True)
            return
        if self._focus_in_terminal() and self.terminal_panel is not None:
            self.terminal_panel.new_tab()
            return
        self.new_file_tab(switch=True)

    def _handle_duplicate_tab_action(self) -> None:
        if self._focus_in_terminal() and self.terminal_panel is not None:
            self.terminal_panel.new_tab()
            return
        self.duplicate_file_tab()

    def _handle_close_other_tabs_action(self) -> None:
        if self._focus_in_terminal() and self.terminal_panel is not None:
            active = self.terminal_panel.active_session()
            if active in self.terminal_panel._bar_sessions:
                self.terminal_panel.close_other_tabs(self.terminal_panel._bar_sessions.index(active))
            return
        self.close_other_file_tabs(self.active_file_tab_index)

    def _handle_close_tab_shortcut(self) -> None:
        bp = self.browser_panel
        if bp is not None and bp.isVisible() and getattr(bp, "web_browser", None) is not None and self._focus_in_web_browser():
            bp.web_browser.close_current_tab()
            return
        if self._focus_in_terminal() and self.terminal_panel is not None:
            self.terminal_panel.close_active_tab()
            return
        self.close_current_file_tab()

    def _handle_shift_cmd_t_shortcut(self) -> None:
        bp = self.browser_panel
        if bp is not None and bp.isVisible() and getattr(bp, "web_browser", None) is not None and self._focus_in_web_browser():
            bp.web_browser.reopen_closed_tab()
            return
        if self._focus_in_terminal() and self.terminal_panel is not None:
            self.terminal_panel.toggle_tab_bar()
            return
        self.toggle_tab_bar()

    def _handle_cycle_tab_shortcut(self, delta: int) -> None:
        bp = self.browser_panel
        if bp is not None and bp.isVisible() and getattr(bp, "web_browser", None) is not None and self._focus_in_web_browser():
            wb = bp.web_browser
            if hasattr(wb, "tab_bar"):
                count = wb.tab_bar.count()
                if count > 1:
                    wb.tab_bar.setCurrentIndex((wb.tab_bar.currentIndex() + delta) % count)
            return
        if self._focus_in_terminal() and self.terminal_panel is not None:
            self.terminal_panel.switch_tab(delta)
            return
        self.switch_file_tab(delta)

    def _handle_tab_number_shortcut(self, number: int) -> None:
        bp = self.browser_panel
        if bp is not None and bp.isVisible() and getattr(bp, "web_browser", None) is not None and self._focus_in_web_browser():
            wb = bp.web_browser
            if hasattr(wb, "tab_bar"):
                count = wb.tab_bar.count()
                if count > 0:
                    idx = (count - 1) if number == 9 else (number - 1)
                    if 0 <= idx < count:
                        wb.tab_bar.setCurrentIndex(idx)
            return
        if self._focus_in_terminal() and self.terminal_panel is not None:
            self.terminal_panel.select_tab_number(number)
            return
        count = len(self.file_tabs)
        if count > 1:
            idx = (count - 1) if number == 9 else (number - 1)
            if 0 <= idx < count:
                self.activate_file_tab(idx)

    def navigate_from_entry(self):
        text = self.path_entry.text().strip()
        if text and self.path is not None:
            self.navigate(self.path / Path(os.path.expanduser(text)))
        else:
            self.restore_path()
        self.tree.setFocus()

    def choose_folder(self):
        if not self.project_setup.isHidden():
            self.focus_path()
            return
        start = str(self.path) if self.path is not None else str(self.home)
        selected = QFileDialog.getExistingDirectory(self, "Choose Folder", start)
        if selected:
            self.navigate(Path(selected))

    def navigate(self, path, force=False):
        path = Path(os.path.abspath(path))
        if path == self.path:
            if self._recent_files_active:
                self._hide_recent_files_view()
                self._update_sidebar_location()
                self.tree.setFocus()
                return
            self.restore_path()
            if force or not self.active_scan:
                self.start_scan(force=force)
            return
        self.history = self.history[:self.history_index + 1] + [path]
        self.history_index += 1
        self.show_location(path, force=force)

    def go_history(self, direction):
        index = self.history_index + direction
        if 0 <= index < len(self.history):
            self.history_index = index
            self.show_location(self.history[index])

    def go_up(self):
        if self.path is not None and self.path != self.path.parent:
            self.navigate(self.path.parent)

    def _restore_workspace(self, start_path):
        state = read_json(self.workspace_path)
        if not isinstance(state, dict) or state.get("version") != 1:
            self.navigate(start_path or self.home / "Library")
            return

        geometry = state.get("geometry")
        if isinstance(geometry, str):
            self.restoreGeometry(QByteArray.fromBase64(geometry.encode()))
        column = state.get("sort_column")
        if column in tuple(key for key, _ in self.columns):
            self.sort_column = column
            self.descending = state.get("descending") is True
            self.update_headings()
        widths = state.get("column_widths")
        if isinstance(widths, dict):
            self.fitting_columns = True
            try:
                for index, (key, _) in enumerate(self.columns):
                    # Older snapshots could record Qt's automatic stretch as a manual resize.
                    if key == "scan" and state.get("column_widths_version") != 2:
                        continue
                    width = widths.get(key)
                    if type(width) is int and width > 0:
                        self.manual_columns.add(index)
                        self.tree.setColumnWidth(index, width)
            finally:
                self.fitting_columns = False

        self.preview_panel.restore_workspace_options(state.get("preview"))
        project_state = state.get("project")
        self.project_editor.restore_workspace(project_state)
        self.ai_chat.restore_workspace(state.get("chat"))
        browser_width = state.get("browser_width")
        if type(browser_width) is int and browser_width >= 280:
            self._browser_saved_width = browser_width
        chat_width = state.get("chat_width")
        if type(chat_width) is int and chat_width >= 190:
            self._ai_chat_saved_width = chat_width
        self._ai_chat_target_open = state.get("chat_open") is True
        self.ai_chat.setVisible(self._ai_chat_target_open)
        if self._ai_chat_target_open and start_path is None and self.project_editor.project is not None:
            editor_open = project_state.get("editor_open", project_state.get("open"))
            if editor_open is True:
                self.ai_chat.show_editor_view()
        if isinstance(state.get("preview_pip_window"), dict):
            self._last_preview_pip_state = state.get("preview_pip_window")
        self._preview_prefers_pip = state.get("preview_pip_active") is True
        if isinstance(state.get("file_pip_window"), dict):
            self._last_file_pip_state = state.get("file_pip_window")
        if state.get("browser_open") is True and ChromiumBrowserWidget.is_available():
            self.open_web_browser_panel(focus_url=False)
        elif state.get("browser_has_pip") is True and self.browser_panel is not None and ChromiumBrowserWidget.is_available():
            if hasattr(self.browser_panel, "ensure_browser"):
                self.browser_panel.ensure_browser()
        if self.terminal_panel is not None and isinstance(state.get("terminal"), dict):
            QTimer.singleShot(0, lambda tstate=state.get("terminal"): self.terminal_panel.restore_workspace(tstate))
        if isinstance(state.get("floating_file_tabs"), list) and state.get("floating_file_tabs"):
            QTimer.singleShot(
                0,
                lambda fentries=list(state.get("floating_file_tabs")): self._restore_floating_file_tabs(fentries),
            )

        positions = state.get("folder_positions")
        if isinstance(positions, dict):
            for path, position in positions.items():
                if not Path(path).is_absolute() or not isinstance(position, list) or len(position) != 2:
                    continue
                query, scroll = position
                if (isinstance(query, str) and isinstance(scroll, list) and len(scroll) == 2
                        and (scroll[0] is None or isinstance(scroll[0], str))
                        and type(scroll[1]) is int):
                    self.folder_positions[Path(path)] = query, scroll

        self.always_show_tab_bar = state.get("always_show_tab_bar") is True

        saved_tabs = state.get("file_tabs")
        if start_path is None and isinstance(saved_tabs, list) and saved_tabs:
            restored_tabs: list[FileBrowserTab] = []
            saved_active = state.get("active_file_tab")
            mapped_active = 0
            for raw_idx, entry in enumerate(saved_tabs):
                if not isinstance(entry, dict):
                    continue
                raw_path = entry.get("path")
                if not isinstance(raw_path, str) or not Path(raw_path).is_absolute():
                    continue
                tab_path = Path(raw_path)
                if not tab_path.is_dir():
                    continue
                raw_hist = entry.get("history")
                raw_hidx = entry.get("history_index")
                if (isinstance(raw_hist, list)
                        and all(isinstance(p, str) and Path(p).is_absolute() for p in raw_hist)
                        and type(raw_hidx) is int and 0 <= raw_hidx < len(raw_hist)
                        and Path(raw_hist[raw_hidx]) == tab_path):
                    tab_history = [Path(p) for p in raw_hist]
                    tab_hidx = raw_hidx
                else:
                    tab_history = [tab_path]
                    tab_hidx = 0
                raw_scroll = entry.get("scroll_pos")
                tab_scroll = None
                if (isinstance(raw_scroll, list) and len(raw_scroll) == 2
                        and (raw_scroll[0] is None or isinstance(raw_scroll[0], str))
                        and type(raw_scroll[1]) is int):
                    tab_scroll = (raw_scroll[0], raw_scroll[1])
                raw_sel = entry.get("selected")
                tab_sel = [s for s in raw_sel if isinstance(s, str)] if isinstance(raw_sel, list) else []
                raw_cur = entry.get("current_item")
                tab_cur = raw_cur if isinstance(raw_cur, str) else None
                raw_hscroll = entry.get("horizontal_scroll")
                tab_hscroll = raw_hscroll if type(raw_hscroll) is int else 0
                tab_filter = entry.get("filter_text") if isinstance(entry.get("filter_text"), str) else ""
                if raw_idx == saved_active:
                    mapped_active = len(restored_tabs)
                restored_tabs.append(FileBrowserTab(
                    path=tab_path,
                    history=tab_history,
                    history_index=tab_hidx,
                    filter_text=tab_filter,
                    selected_names=tab_sel,
                    current_item=tab_cur,
                    scroll_pos=tab_scroll,
                    horizontal_scroll=tab_hscroll,
                ))
            if restored_tabs:
                self.file_tabs = restored_tabs
                self.active_file_tab_index = max(0, min(mapped_active, len(restored_tabs) - 1))
                active_tab = self.file_tabs[self.active_file_tab_index]
                self.history = list(active_tab.history)
                self.history_index = active_tab.history_index
                self._pending_workspace = state
                self.show_location(
                    active_tab.path,
                    from_tab_switch=True,
                    tab_filter=active_tab.filter_text,
                    tab_scroll=active_tab.scroll_pos,
                )
                if state.get("preview_open") is True and not self._preview_prefers_pip:
                    self.show_preview_panel()
                self._restore_workspace_splitter(state)
                return

        saved_path = state.get("path")
        target = Path(saved_path) if isinstance(saved_path, str) and Path(saved_path).is_absolute() else None
        if start_path is not None or target is None or not target.is_dir():
            self.navigate(start_path or self.home / "Library")
            self._restore_workspace_splitter(state)
            return

        history = state.get("history")
        index = state.get("history_index")
        if (isinstance(history, list) and all(isinstance(path, str) and Path(path).is_absolute() for path in history)
                and type(index) is int and 0 <= index < len(history) and Path(history[index]) == target):
            self.history = [Path(path) for path in history]
            self.history_index = index
        else:
            self.history = [target]
            self.history_index = 0
        self._pending_workspace = state
        self.show_location(target)
        if state.get("preview_open") is True and not self._preview_prefers_pip:
            self.show_preview_panel()
        self._restore_workspace_splitter(state)

    def _restore_workspace_splitter(self, state):
        splitter = state.get("splitter")
        if isinstance(splitter, str) and state.get("splitter_version") == 2:
            self.workspace_splitter.restoreState(QByteArray.fromBase64(splitter.encode()))
        project = state.get("project")
        if isinstance(project, dict) and project.get("chat") is True:
            sizes = self.workspace_splitter.sizes()
            if not sizes[0] or not sizes[1]:
                self.workspace_splitter.setSizes([
                    210, 680, sizes[2], self._browser_saved_width if state.get("browser_open") else 0,
                    self._ai_chat_saved_width if self._ai_chat_target_open else 0,
                ])
        scroll = state.get("sidebar_scroll")
        if type(scroll) is int:
            QTimer.singleShot(0, lambda: self.sidebar_scroll.verticalScrollBar().setValue(scroll))

    def _restore_floating_file_tabs(self, entries: list) -> None:
        for entry in entries:
            if not isinstance(entry, dict):
                continue
            raw_path = entry.get("path")
            if not isinstance(raw_path, str) or not Path(raw_path).is_absolute():
                continue
            tab_path = Path(raw_path)
            if not tab_path.is_dir():
                continue
            raw_hist = entry.get("history")
            raw_hidx = entry.get("history_index")
            if (
                isinstance(raw_hist, list)
                and all(isinstance(p, str) and Path(p).is_absolute() for p in raw_hist)
                and type(raw_hidx) is int
                and 0 <= raw_hidx < len(raw_hist)
                and Path(raw_hist[raw_hidx]) == tab_path
            ):
                tab_history = [Path(p) for p in raw_hist]
                tab_hidx = raw_hidx
            else:
                tab_history = [tab_path]
                tab_hidx = 0
            tab_filter = entry.get("filter_text") if isinstance(entry.get("filter_text"), str) else ""
            raw_sel = entry.get("selected")
            tab_sel = [s for s in raw_sel if isinstance(s, str)] if isinstance(raw_sel, list) else []
            tab = FileBrowserTab(
                path=tab_path,
                history=tab_history,
                history_index=tab_hidx,
                filter_text=tab_filter,
                selected_names=tab_sel,
            )
            if type(entry.get("bar_index")) is int:
                tab._pip_bar_index = entry["bar_index"]
            win_state = entry.get("window") if isinstance(entry.get("window"), dict) else None
            sort_col = entry.get("sort_col") if isinstance(entry.get("sort_col"), str) else "name"
            sort_desc = entry.get("sort_desc") is True
            self._spawn_file_tab_pip(
                tab,
                saved_window_state=win_state,
                sort_col=sort_col,
                sort_desc=sort_desc,
                _from_restore=True,
            )

    def _restore_workspace_listing(self, state):
        selection = state.get("selected")
        current = state.get("current_item")
        self.tree.blockSignals(True)
        try:
            if isinstance(selection, list):
                for name in selection:
                    row = self.rows.get(name) if isinstance(name, str) else None
                    if row is not None and row.treeWidget() is self.tree:
                        row.setSelected(True)
            row = self.rows.get(current) if isinstance(current, str) else None
            if row is not None and row.treeWidget() is self.tree:
                self.tree.setCurrentItem(row, 0, QItemSelectionModel.SelectionFlag.NoUpdate)
        finally:
            self.tree.blockSignals(False)
        self.selection_changed(update_preview=False)

        if state.get("preview_open") is True:
            self.show_preview_panel()
            entries = [(self.path / item.name, item) for item in self.selected_items()]
            self.preview_panel.restore_workspace(state.get("preview"), entries)
        self._restore_workspace_splitter(state)
        if self._ai_chat_target_open:
            self._ai_chat_saved_width = max(190, self.ai_chat.width())
        scroll = state.get("horizontal_scroll")
        if type(scroll) is int:
            self.tree.horizontalScrollBar().setValue(scroll)

    def save_workspace(self):
        if self.path is None:
            return
        self._save_active_file_tab_state()
        positions = self.folder_positions.copy()
        if self._pending_workspace is None:
            positions[self.path] = self.filter_entry.text(), self._folder_scroll()
        current = self.tree.currentItem()
        serialized_tabs = [
            {
                "path": str(tab.path),
                "history": [str(p) for p in tab.history],
                "history_index": tab.history_index,
                "filter_text": tab.filter_text,
                "selected": list(tab.selected_names),
                "current_item": tab.current_item,
                "scroll_pos": list(tab.scroll_pos) if tab.scroll_pos is not None else None,
                "horizontal_scroll": tab.horizontal_scroll,
            }
            for tab in self.file_tabs
        ]
        state = {
            "version": 1,
            "geometry": bytes(self.saveGeometry().toBase64()).decode(),
            "splitter_version": 2,
            "splitter": bytes(self.workspace_splitter.saveState().toBase64()).decode(),
            "sort_column": self.sort_column,
            "descending": self.descending,
            "column_widths_version": 2,
            "column_widths": {
                self.columns[index][0]: self.tree.columnWidth(index) for index in self.manual_columns
            },
            "path": str(self.path),
            "history": [str(path) for path in self.history],
            "history_index": self.history_index,
            "file_tabs": serialized_tabs,
            "active_file_tab": self.active_file_tab_index,
            "always_show_tab_bar": self.always_show_tab_bar,
            "folder_positions": {str(path): position for path, position in positions.items()},
            "horizontal_scroll": self.tree.horizontalScrollBar().value(),
            "sidebar_scroll": self.sidebar_scroll.verticalScrollBar().value(),
            "selected": [item.name for item in self.selected_items()],
            "current_item": current.data(0, Qt.ItemDataRole.UserRole) if current is not None else None,
            "preview_open": self.is_preview_active(),
            "preview_pip_active": self._preview_prefers_pip,
            "preview_pip_window": (
                self._preview_pip_window.window_state()
                if self._preview_pip_window is not None
                else self._last_preview_pip_state
            ),
            "preview": self.preview_panel.workspace_state(),
            "file_pip_window": self._last_file_pip_state,
            "floating_file_tabs": [
                {
                    "path": str(view.current_path),
                    "history": [str(p) for p in view.history],
                    "history_index": view.history_index,
                    "filter_text": view.filter_input.text(),
                    "selected": [p.name for p in view.selected_paths()],
                    "bar_index": getattr(tab, "_pip_bar_index", None),
                    "sort_col": view.sort_col,
                    "sort_desc": view.sort_desc,
                    "window": pip_win.window_state(),
                }
                for tab, pip_win, view in self._file_tab_pip_windows.values()
            ],
            "browser_open": bool(self.browser_panel is not None and not self.browser_panel.isHidden()),
            "browser_has_pip": bool(
                self.browser_panel is not None
                and hasattr(self.browser_panel, "has_pip_tabs")
                and self.browser_panel.has_pip_tabs()
            ),
            "browser_width": (
                self.browser_panel.width()
                if (self.browser_panel is not None and not self.browser_panel.isHidden())
                else self._browser_saved_width
            ),
            "terminal": (
                self.terminal_panel.workspace_state()
                if self.terminal_panel is not None and hasattr(self.terminal_panel, "workspace_state")
                else {}
            ),
            "chat_open": self._ai_chat_target_open,
            "chat_width": self.ai_chat.width() if self._ai_chat_target_open else self._ai_chat_saved_width,
            "chat": self.ai_chat.workspace_state(),
            "project": self.project_editor.workspace_state(),
        }
        if self._pending_workspace is not None:
            for key in (
                "splitter_version", "splitter", "selected", "current_item",
                "horizontal_scroll", "preview_open", "preview", "browser_open", "browser_has_pip",
                "browser_width", "floating_file_tabs", "file_pip_window", "terminal",
            ):
                if key in self._pending_workspace:
                    state[key] = self._pending_workspace.get(key)
        try:
            write_json(self.workspace_path, state)
        except OSError:
            pass
        if self.browser_panel is not None and hasattr(self.browser_panel, "save_workspace"):
            self.browser_panel.save_workspace()

    def _save_workspace_on_quit(self):
        if not self.closing:
            self.save_workspace()

    def show_recent_files(self):
        if self.recent_files_view is None:
            return
        self._recent_files_active = True
        self.tree.hide()
        self.recent_files_view.sync_tabs_visible(bool(self.tree.property("tabsVisible")))
        self.recent_files_view.show()
        self.path_entry.setText("Recents")
        self.path_entry.setCursorPosition(len("Recents"))
        self.recent_files_view.refresh()
        self.recent_files_view.tree.setFocus()
        self._update_sidebar_location()

    def _hide_recent_files_view(self):
        if not self._recent_files_active:
            return
        self._recent_files_active = False
        if self.recent_files_view is not None:
            self.recent_files_view.cancel_scan()
            self.recent_files_view.hide()
        self.tree.show()
        self.restore_path()
        self.update_status()

    def show_location(self, path, force=False, *, from_tab_switch=False, tab_filter=None, tab_scroll=None):
        self._hide_recent_files_view()
        if not from_tab_switch:
            self._pending_tab_restore = None
            if self.path is not None and self.path != path:
                self._pending_workspace = None
            if self.path is not None and self.items:
                self.folder_positions[self.path] = (self.filter_entry.text(), self._folder_scroll())
            filter_text, self.pending_folder_scroll = self.folder_positions.get(path, ("", None))
        else:
            filter_text = tab_filter if tab_filter is not None else ""
            self.pending_folder_scroll = tab_scroll
        self.close_preview()
        self.path = path
        self.restore_path()
        if not self.file_tabs:
            self.file_tabs = [FileBrowserTab(
                path=path,
                history=list(self.history) if self.history else [path],
                history_index=max(0, self.history_index),
                filter_text=filter_text,
            )]
            self.active_file_tab_index = 0
        else:
            active_tab = self.current_file_tab()
            if active_tab is not None:
                active_tab.path = path
                active_tab.history = list(self.history) if self.history else [path]
                active_tab.history_index = max(0, min(self.history_index, len(active_tab.history) - 1))
                active_tab.filter_text = filter_text

        self._update_sidebar_location()

        self.back_button.setEnabled(self.history_index > 0)
        self.forward_button.setEnabled(self.history_index + 1 < len(self.history))
        self.up_button.setEnabled(path != path.parent)

        if self.storage is not None:
            self.storage.update_path(path)
        self.filter_entry.blockSignals(True)
        self.filter_entry.setText(filter_text)
        self.filter_entry.blockSignals(False)
        self._sync_file_tab_bar()
        self.start_scan(force=force)
        self.project_setup.update_selection()
        self.tree.setFocus()
        self.publish_ui_state()
        if self.ai_chat is not None:
            self.ai_chat.refresh_context()

    def restore_path(self):
        if self.path is not None:
            self.path_entry.setText(str(self.path))
            self.path_entry.setCursorPosition(len(str(self.path)))

    def focus_path(self):
        bp = self.browser_panel
        if bp is not None and bp.isVisible() and getattr(bp, "web_browser", None) is not None and self._focus_in_web_browser():
            bp.web_browser.focus_url_bar()
            return
        self.path_entry.setFocus()
        self.path_entry.selectAll()

    def publish_ui_state(self, ui_open=True):
        if self.path is None and ui_open:
            return
        selected = []
        if ui_open and self.path is not None:
            for item in self.selected_items()[:25]:
                selected.append({
                    "name": item.name,
                    "path": str(self.path / item.name),
                    "kind": item.kind,
                    "size_bytes": item.size.bytes,
                    "size_human": size_text(item.size),
                })
        top_items = []
        if ui_open and self.path is not None and self.items:
            ranked = sorted(
                self.items.values(),
                key=lambda it: (it.size.bytes is not None, it.size.bytes or -1),
                reverse=True,
            )
            for item in ranked[:15]:
                top_items.append({
                    "name": item.name,
                    "path": str(self.path / item.name),
                    "kind": item.kind,
                    "size_bytes": item.size.bytes,
                    "size_human": size_text(item.size),
                })
        browser_summary = None
        bp = getattr(self, "browser_panel", None)
        panel = getattr(self, "preview_panel", None)
        if bp is not None and hasattr(bp, "web_browser"):
            browser = getattr(bp, "web_browser", None)
            browser_visible = bool(bp.isVisible() and browser is not None)
        else:
            browser = getattr(panel, "web_browser", None) if panel is not None else None
            browser_visible = bool(panel is not None and hasattr(panel, "is_browser_active") and panel.is_browser_active())
        bridge = getattr(self, "mcp_bridge", None)
        if ui_open:
            tabs_brief = []
            active_tab_id = None
            ai_ctrl = None
            if browser is not None:
                cur = browser.current_tab()
                for idx, tab in enumerate(getattr(browser, "_tabs", [])):
                    tid = getattr(tab, "tab_id", f"tab-{idx + 1}")
                    is_active = tab is cur
                    if is_active:
                        active_tab_id = tid
                    tabs_brief.append({
                        "tab_id": tid,
                        "index": idx,
                        "title": "New Tab" if tab.is_newtab else (tab.view.title().strip() if tab.view else ""),
                        "url": "" if tab.is_newtab else (tab.view.url().toString() if tab.view else ""),
                        "is_active": is_active,
                        "devtools_visible": bool(tab.devtools_visible),
                    })
                if getattr(browser, "ai_control", None) is not None:
                    ai_ctrl = browser.ai_control.status_dict()
            browser_summary = {
                "initialized": browser is not None,
                "visible": browser_visible,
                "active_tab_id": active_tab_id,
                "tab_count": len(tabs_brief),
                "tabs": tabs_brief,
                "cdp_port": getattr(bridge, "cdp_port", 0) if bridge is not None else 0,
                "bridge_connected": bool(bridge is not None and bridge.bridge_url),
                "ai_control": ai_ctrl,
            }

        payload = {
            "ui_open": ui_open,
            "pid": os.getpid(),
            "updated_at": time(),
            "current_path": str(self.path) if self.path is not None else None,
            "selected_items": selected,
            "top_items": top_items,
            "item_count": len(self.items),
            "pins": [str(p) for p in self.pins],
            "browser": browser_summary,
        }
        try:
            write_json(self.ui_state_path, payload)
        except OSError:
            pass

    def show_agent_profile_settings(self):
        dlg = AgentProfileDialog(self, self)
        if dlg.exec() == QDialog.DialogCode.Accepted:
            if getattr(self, "ai_chat", None) is not None and self.ai_chat.connected_provider is not None:
                self.ai_chat._append_message(
                    "system",
                    "Agent profile updated. New replies will follow your updated instructions.",
                )

    def show_scan_settings(self):
        c = self.colors
        dialog = QDialog(self)
        dialog.setWindowTitle("Settings")
        dialog.setFixedWidth(480)
        dialog.setStyleSheet(f"""
            QDialog {{
                background: {c["window"]};
                color: {c["text"]};
            }}
            #SettingsCard {{
                background: {c["surface"]};
                border: 1px solid {c["line"]};
                border-radius: 10px;
            }}
            #SettingsHeading {{
                color: {c["text"]};
                font-size: 13px;
                font-weight: 700;
                background: transparent;
            }}
            #SettingsLabel {{
                color: {c["text"]};
                font-size: 12px;
                background: transparent;
            }}
            #SettingsHint {{
                color: {c["muted"]};
                font-size: 11px;
                background: transparent;
            }}
            QSpinBox, QComboBox {{
                background: {c["button_bg"]};
                color: {c["text"]};
                border: 1px solid {c["button_border"]};
                border-radius: 6px;
                padding: 4px 8px;
                font-size: 12px;
            }}
        """)

        layout = QVBoxLayout(dialog)
        layout.setContentsMargins(18, 16, 18, 16)
        layout.setSpacing(12)

        # Preview Grid section
        preview_card = QFrame(dialog)
        preview_card.setObjectName("SettingsCard")
        p_layout = QVBoxLayout(preview_card)
        p_layout.setContentsMargins(14, 12, 14, 12)
        p_layout.setSpacing(8)

        p_title = QLabel("Preview Grid", preview_card)
        p_title.setObjectName("SettingsHeading")
        p_layout.addWidget(p_title)

        sim_row = QHBoxLayout()
        sim_lbl = QLabel("Simultaneous live previews:", preview_card)
        sim_lbl.setObjectName("SettingsLabel")
        sim_spin = QSpinBox(preview_card)
        sim_spin.setRange(MIN_GRID_MAX_SIMULTANEOUS, MAX_GRID_MAX_SIMULTANEOUS)
        sim_spin.setValue(self.grid_max_simultaneous)
        sim_spin.setFixedWidth(84)
        sim_row.addWidget(sim_lbl, 1)
        sim_row.addWidget(sim_spin, 0)
        p_layout.addLayout(sim_row)

        sim_hint = QLabel(
            "Maximum number of visible videos or 3D tiles playing/active at the same time in Grid Mode.",
            preview_card,
        )
        sim_hint.setObjectName("SettingsHint")
        sim_hint.setWordWrap(True)
        p_layout.addWidget(sim_hint)

        mode_row = QHBoxLayout()
        mode_lbl = QLabel("Grid video playback:", preview_card)
        mode_lbl.setObjectName("SettingsLabel")
        mode_combo = QComboBox(preview_card)
        mode_combo.addItem("One by one (auto-advance when finished)", "sequential")
        mode_combo.addItem("Simultaneous (visible items only)", "visible")
        mode_combo.addItem("Manual (click to play)", "manual")
        idx = mode_combo.findData(self.grid_playback_mode)
        if idx >= 0:
            mode_combo.setCurrentIndex(idx)
        mode_row.addWidget(mode_lbl, 0)
        mode_row.addWidget(mode_combo, 1)
        p_layout.addLayout(mode_row)

        mode_hint = QLabel(
            "Only tiles scrolled into view are loaded and played. In one-by-one mode, finishing a video automatically starts the next visible video.",
            preview_card,
        )
        mode_hint.setObjectName("SettingsHint")
        mode_hint.setWordWrap(True)
        p_layout.addWidget(mode_hint)

        mem_row = QHBoxLayout()
        mem_lbl = QLabel("Preview memory limit (MB):", preview_card)
        mem_lbl.setObjectName("SettingsLabel")
        mem_spin = QSpinBox(preview_card)
        mem_spin.setRange(MIN_PREVIEW_MEMORY_LIMIT_MB, MAX_PREVIEW_MEMORY_LIMIT_MB)
        mem_spin.setSingleStep(32)
        mem_spin.setSuffix(" MB")
        mem_spin.setValue(self.preview_memory_limit_mb)
        mem_spin.setFixedWidth(104)
        mem_row.addWidget(mem_lbl, 1)
        mem_row.addWidget(mem_spin, 0)
        p_layout.addLayout(mem_row)

        mem_hint = QLabel(
            "Caps memory used by loaded previews. Off-screen tiles unload automatically and extra tiles stay as lightweight skeletons until clicked or scrolled into view.",
            preview_card,
        )
        mem_hint.setObjectName("SettingsHint")
        mem_hint.setWordWrap(True)
        p_layout.addWidget(mem_hint)
        layout.addWidget(preview_card)

        # Scan Cache section
        scan_card = QFrame(dialog)
        scan_card.setObjectName("SettingsCard")
        s_layout = QVBoxLayout(scan_card)
        s_layout.setContentsMargins(14, 12, 14, 12)
        s_layout.setSpacing(8)

        s_title = QLabel("Folder Scan Cache", scan_card)
        s_title.setObjectName("SettingsHeading")
        s_layout.addWidget(s_title)

        cache_row = QHBoxLayout()
        cache_lbl = QLabel("Refresh cached sizes after (minutes):", scan_card)
        cache_lbl.setObjectName("SettingsLabel")
        cache_spin = QSpinBox(scan_card)
        cache_spin.setRange(0, MAX_REFRESH_MINUTES)
        cache_spin.setValue(self.refresh_minutes)
        cache_spin.setFixedWidth(96)
        cache_row.addWidget(cache_lbl, 1)
        cache_row.addWidget(cache_spin, 0)
        s_layout.addLayout(cache_row)

        cache_hint = QLabel("Use 0 to re-measure folders every time you open them.", scan_card)
        cache_hint.setObjectName("SettingsHint")
        cache_hint.setWordWrap(True)
        s_layout.addWidget(cache_hint)
        layout.addWidget(scan_card)

        actions = QHBoxLayout()
        actions.addStretch(1)
        btn_cancel = self._make_tool_button("Cancel", dialog.reject, icon_name="cancel")
        btn_save = self._make_tool_button("Save", dialog.accept, icon_name="save")
        btn_save.setDefault(True)
        actions.addWidget(btn_cancel)
        actions.addWidget(btn_save)
        layout.addLayout(actions)

        if dialog.exec() != QDialog.DialogCode.Accepted:
            return

        minutes = cache_spin.value()
        max_sim = sim_spin.value()
        playback_mode = mode_combo.currentData() or "sequential"
        mem_limit_mb = mem_spin.value()

        existing = read_json(self.settings_path)
        payload = existing if isinstance(existing, dict) else {}
        payload.update({
            "refresh_minutes": minutes,
            "grid_max_simultaneous": max_sim,
            "grid_playback_mode": playback_mode,
            "preview_memory_limit_mb": mem_limit_mb,
        })
        try:
            write_json(self.settings_path, payload)
        except OSError as error:
            QMessageBox.critical(self, "Couldn’t save settings", str(error))
            return

        self.refresh_minutes = minutes
        self.grid_max_simultaneous = max_sim
        self.grid_playback_mode = playback_mode
        self.preview_memory_limit_mb = mem_limit_mb
        if self.preview_panel is not None and hasattr(self.preview_panel, "apply_grid_settings"):
            self.preview_panel.apply_grid_settings()

    def start_scan(self, force=False):
        if self.active_scan:
            self.active_scan.cancelled.set()
        self.tree.clear()
        self.items.clear()
        self.rows.clear()
        self.pending_total = self.measured = self.incomplete = 0
        self.list_error = ""
        self.list_blocked = ""
        self.cached_at = None
        self.cached_sizes = 0
        self.stopped = False
        self.selection_changed()

        max_age = 0 if force else self.refresh_minutes * 60
        self.active_scan = Scan(self.path, Event(), max_age)
        self.scanner.start(self.active_scan)
        if self.storage is not None:
            self.storage.update_path(self.path)
        self.scan_button.set_icon_name("stop", self.colors["text"])
        self._apply_toolbar_icons()
        self.scan_button.setToolTip("Stop scan")
        self.scan_button.setAccessibleName("Stop scan")
        if not self.scan_timer.isActive():
            self.scan_timer.start(50)
        self.update_empty()
        self.update_status()

    def scan_or_stop(self):
        if self._recent_files_active and self.recent_files_view is not None:
            self.recent_files_view.refresh()
            return
        if not self.active_scan:
            self.start_scan()
            return
        self.active_scan.cancelled.set()
        self.active_scan = None
        self.stopped = True
        for item in self.items.values():
            if item.size.note == CALCULATING:
                self.update_size(item.name, Size(note="Stopped"))
        self.scan_finished()

    def scan_finished(self):
        self.active_scan = None
        self.scan_timer.stop()
        self.scan_button.set_icon_name("refresh", self.colors["text"])
        self._apply_toolbar_icons()
        self.scan_button.setToolTip("Refresh folder (⌘R)")
        self.scan_button.setAccessibleName("Refresh folder")
        if self.sort_column in {"size", "scan"}:
            scroll = self._folder_scroll()
            self.reorder_rows()
            self._restore_folder_scroll(scroll)
        else:
            self._fit_columns((2, 5))
            self.update_empty()
            self.update_status()
        self.publish_ui_state()

    def poll_scan(self):
        sizes_updated = False
        for _count in range(120):
            try:
                scan, result = self.scanner.results.get_nowait()
            except Empty:
                break
            if scan is not self.active_scan:
                continue
            if isinstance(result, Listing):
                self.show_listing(result)
            elif isinstance(result, Measured):
                self.update_size(result.name, result.size, result.scanned_at)
                self.measured += 1
                sizes_updated = True
            else:
                self.scan_finished()
                sizes_updated = False
        if sizes_updated:
            self._fit_columns((2, 5))
        self.update_status()
        if self.active_scan is None:
            self.scan_timer.stop()

    def show_listing(self, listing):
        self.list_error = listing.error
        self.list_blocked = listing.blocked
        self.cached_at = listing.cached_at
        self.cached_sizes = listing.cached_sizes
        self.pending_total = sum(item.size.note == CALCULATING for item in listing.items)
        self.incomplete = sum(bool(item.size.errors) for item in listing.items)
        now = time()
        hidden_color = QColor(self.colors["muted"])

        for item in listing.items:
            self.items[item.name] = item
            row = QTreeWidgetItem([
                item.name,
                file_kind(item.name, item.kind),
                size_text(item.size),
                date_text(item.accessed),
                date_text(item.modified),
                scan_age_text(item.scanned_at, now),
            ])
            row.setData(0, Qt.ItemDataRole.UserRole, item.name)
            row.setIcon(0, self._file_row_icon(item, row))
            row.setTextAlignment(2, Qt.AlignmentFlag.AlignRight | Qt.AlignmentFlag.AlignVCenter)
            if item.size.blocked:
                row.setToolTip(2, f"Access denied\n{item.size.blocked}")
            row.setTextAlignment(3, Qt.AlignmentFlag.AlignCenter)
            row.setTextAlignment(4, Qt.AlignmentFlag.AlignCenter)
            row.setTextAlignment(5, Qt.AlignmentFlag.AlignCenter)
            if item.hidden or (self.path is not None and self._is_cut_path(self.path / item.name)):
                for col in range(len(self.columns)):
                    row.setForeground(col, hidden_color)
            self.rows[item.name] = row
        self.reorder_rows()
        if self._pending_workspace is not None:
            state, self._pending_workspace = self._pending_workspace, None
            self._restore_workspace_listing(state)
        elif self._pending_tab_restore is not None:
            tab_state, self._pending_tab_restore = self._pending_tab_restore, None
            self._restore_tab_listing(tab_state)
        if self.pending_folder_scroll is not None:
            self._restore_folder_scroll(self.pending_folder_scroll)
            self.pending_folder_scroll = None
        if self.pending_select_name is not None:
            target_name = self.pending_select_name
            self.pending_select_name = None
            row = self.rows.get(target_name)
            if row is not None:
                self.tree.clearSelection()
                row.setSelected(True)
                self.tree.setCurrentItem(row)
                self.tree.scrollToItem(row)
                self.tree.setFocus()

    def _restore_tab_listing(self, tab_state: dict):
        selection = tab_state.get("selected")
        current = tab_state.get("current_item")
        self.tree.blockSignals(True)
        try:
            if isinstance(selection, list):
                for name in selection:
                    row = self.rows.get(name) if isinstance(name, str) else None
                    if row is not None and row.treeWidget() is self.tree:
                        row.setSelected(True)
            row = self.rows.get(current) if isinstance(current, str) else None
            if row is not None and row.treeWidget() is self.tree:
                self.tree.setCurrentItem(row, 0, QItemSelectionModel.SelectionFlag.NoUpdate)
        finally:
            self.tree.blockSignals(False)
        preview_visible = self.is_preview_active()
        self.selection_changed(update_preview=preview_visible)
        hscroll = tab_state.get("horizontal_scroll")
        if type(hscroll) is int:
            self.tree.horizontalScrollBar().setValue(hscroll)

    def _folder_scroll(self):
        offset = self.tree.verticalScrollBar().value()
        row = self.tree.topLevelItem(offset) if offset else None
        name = row.data(0, Qt.ItemDataRole.UserRole) if row is not None else None
        return name, offset

    def _restore_folder_scroll(self, position):
        name, offset = position
        row = self.rows.get(name)
        if row is not None:
            index = self.tree.indexOfTopLevelItem(row)
            if index >= 0:
                offset = index
        self.tree.doItemsLayout()
        self.tree.verticalScrollBar().setValue(offset)

    def update_size(self, name, size, scanned_at=None):
        item = self.items[name]
        row = self.rows[name]
        if scanned_at is not None:
            item = replace(item, scanned_at=scanned_at)
            row.setText(5, scan_age_text(scanned_at, time()))
        self.items[name] = replace(item, size=size)
        row.setText(2, size_text(size))
        row.setToolTip(2, f"Access denied\n{size.blocked}" if size.blocked else "")
        self.incomplete += bool(size.errors)

    def update_scan_ages(self):
        now = time()
        changed = False
        for name, row in self.rows.items():
            scanned_at = self.items[name].scanned_at
            if scanned_at is not None:
                age = scan_age_text(scanned_at, now)
                if row.text(5) != age:
                    row.setText(5, age)
                    changed = True
        if changed:
            self._fit_columns((5,))

    def update_empty(self):
        if self.tree.topLevelItemCount() > 0:
            self.empty_overlay.hide()
            return
        self.empty_access_button.hide()
        if self.list_blocked and not self.items:
            title, detail = "Access denied", "File Cleaner needs permission to read this folder."
            self.empty_access_button.show()
        elif self.list_error and not self.items:
            title, detail = "Folder unavailable", self.list_error
        elif self.items and self.filter_entry.text():
            title, detail = "No matching items", "Try a different name."
        elif self.active_scan:
            title, detail = "Reading folder…", ""
        elif self.stopped:
            title, detail = "Scan stopped", "Use Refresh to list this folder."
        else:
            title, detail = "This folder is empty", ""
        self.empty_title.setText(title)
        self.empty_detail.setText(detail)
        self.empty_overlay.setGeometry(self.tree.viewport().rect())
        self.empty_overlay.show()

    def _sync_preview_to_selection(self):
        if self.preview_panel is None or not self.is_preview_active():
            return
        items = self.selected_items()
        if len(items) == 1 and self.path is not None:
            item = items[0]
            self.preview_panel.preview_item(self.path / item.name, item)
        elif len(items) > 1 and self.path is not None:
            self.preview_panel.preview_items([(self.path / item.name, item) for item in items])
        elif not self.preview_panel.in_pip:
            self.preview_panel.clear_preview()
            self.hide_preview_panel()

    def selection_changed(self, *, update_preview=True):
        self.update_status()
        self.publish_ui_state()
        self.project_setup.update_selection()
        if self.ai_chat is not None:
            self.ai_chat.refresh_context()
        if update_preview:
            self._sync_preview_to_selection()

    def show_inspector_thumbnail(self, event):
        if self.preview_panel is not None:
            self.preview_panel.handle_native_thumbnail(event)

    def update_status(self):
        shown = self.tree.topLevelItemCount()
        selected_items = self.selected_items()
        selected = len(selected_items)
        self.permanent_delete_action.setEnabled(selected > 0 and self.permanent_delete_progress is None)
        if not self.items and self.active_scan and not self.list_error:
            self.status_label.setText("Reading folder…")
            return
        label = f"{shown:,} {'item' if shown == 1 else 'items'}"
        if shown != len(self.items):
            label = f"{shown:,} of {len(self.items):,} items"
        visible_items = [
            self.items[self.tree.topLevelItem(i).data(0, Qt.ItemDataRole.UserRole)]
            for i in range(shown)
            if self.tree.topLevelItem(i).data(0, Qt.ItemDataRole.UserRole) in self.items
        ]
        known_total = [item for item in visible_items if item.size.bytes is not None]
        if known_total:
            total_bytes = sum(item.size.bytes for item in known_total)
            total_incomplete = len(known_total) < len(visible_items) or any(item.size.errors for item in known_total)
            label = f"{label} ({size_text(Size(bytes=total_bytes, errors=1 if total_incomplete else 0))})"
        parts = [label]
        if selected:
            known_sel = [item for item in selected_items if item.size.bytes is not None]
            if known_sel:
                sel_bytes = sum(item.size.bytes for item in known_sel)
                sel_incomplete = len(known_sel) < selected or any(item.size.errors for item in known_sel)
                sel_size = size_text(Size(bytes=sel_bytes, errors=1 if sel_incomplete else 0))
                parts.append(f"{selected:,} selected ({sel_size})")
            else:
                parts.append(f"{selected:,} selected")
        if self.active_scan and self.pending_total:
            parts.append(f"Sizing folders {self.measured:,}/{self.pending_total:,}")
        elif self.stopped:
            parts.append("Scan stopped")
        if self.incomplete:
            parts.append(f"{self.incomplete:,} incomplete or unavailable")
        if self.list_error:
            parts.append("Folder could not be fully read")
        if self.cached_at is not None:
            parts.append(f"Listing cached {date_text(self.cached_at)}")
        elif self.cached_sizes:
            parts.append(f"{self.cached_sizes:,} cached sizes")
        self.status_label.setText("  ·  ".join(parts))

    def filter_changed(self, _text=""):
        if self._recent_files_active and self.recent_files_view is not None:
            self.recent_files_view.render_rows()
            return
        tab = self.current_file_tab()
        if tab is not None:
            had_filter = bool(tab.filter_text.strip())
            tab.filter_text = self.filter_entry.text()
            if had_filter != bool(tab.filter_text.strip()):
                self._sync_file_tab_bar()
        self.reorder_rows()

    def clear_filter(self):
        self.filter_entry.clear()
        self.tree.setFocus()
        if hasattr(self.filter_entry, "collapse_if_unused"):
            self.filter_entry.collapse_if_unused()

    def _column_resized(self, column, _old_width, _new_width):
        if not self.fitting_columns:
            self.manual_columns.add(column)

    def _reset_column_width(self, column):
        self.manual_columns.discard(column)
        self._fit_columns((column,))

    def _fit_columns(self, columns):
        last = len(self.columns) - 1
        self.fitting_columns = True
        try:
            for column in columns:
                if column not in self.manual_columns:
                    self.tree.resizeColumnToContents(column)
                    if column == last:
                        self.scan_column_width = self.tree.columnWidth(last)
            self._fill_table_width()
        finally:
            self.fitting_columns = False

    def _fill_table_width(self):
        viewport_w = self.tree.viewport().width()
        col_count = len(self.columns)
        if viewport_w <= 0 or col_count == 0:
            return
        was_fitting = self.fitting_columns
        self.fitting_columns = True
        try:
            last = col_count - 1
            available = viewport_w - sum(self.tree.columnWidth(c) for c in range(1, last))
            name_is_manual = 0 in self.manual_columns
            name_width = self.tree.columnWidth(0) if name_is_manual else 120
            scan_width = self.tree.columnWidth(last)
            if last not in self.manual_columns:
                spare = max(0, available - name_width - self.scan_column_width)
                scan_width = self.scan_column_width + (spare if name_is_manual else spare // col_count)
                self.tree.setColumnWidth(last, scan_width)
            if not name_is_manual:
                self.tree.setColumnWidth(0, max(name_width, available - scan_width))
        finally:
            self.fitting_columns = was_fitting

    def _header_clicked(self, logical_index):
        if 0 <= logical_index < len(self.columns):
            self.sort_by(self.columns[logical_index][0])

    def sort_by(self, column):
        if column == self.sort_column:
            self.descending = not self.descending
        else:
            self.sort_column = column
            self.descending = column in {"size", "opened", "date", "scan"}
        self.update_headings()
        self.reorder_rows()

    def update_headings(self):
        labels = []
        for col_key, title in self.columns:
            indicator = ("  ▾" if self.descending else "  ▴") if col_key == self.sort_column else ""
            labels.append(title + indicator)
        self.tree.setHeaderLabels(labels)

    def reorder_rows(self):
        query = self.filter_entry.text().casefold()
        ordered = sorted(
            (item for item in self.items.values() if query in item.name.casefold()),
            key=lambda item: natural_name(item.name),
        )
        if self.sort_column == "name":
            if self.descending:
                ordered.reverse()
        elif self.sort_column == "kind":
            ordered.sort(key=lambda item: self.rows[item.name].text(1), reverse=self.descending)
        else:
            getter = attrgetter({"size": "size.bytes", "opened": "accessed", "date": "modified", "scan": "scanned_at"}[self.sort_column])
            known, unknown = [], []
            for item in ordered:
                (unknown if getter(item) is None else known).append(item)
            known.sort(key=getter, reverse=self.descending)
            ordered = known + unknown

        selected_names = {item.name for item in self.selected_items()}
        current = self.tree.currentItem()
        self.tree.blockSignals(True)
        while self.tree.topLevelItemCount():
            self.tree.takeTopLevelItem(0)
        for item in ordered:
            row = self.rows[item.name]
            self.tree.addTopLevelItem(row)
            if item.name in selected_names:
                row.setSelected(True)
        if current is not None and current.treeWidget() is self.tree:
            self.tree.setCurrentItem(current, 0, QItemSelectionModel.SelectionFlag.NoUpdate)
        self.tree.blockSignals(False)
        self._fit_columns(range(len(self.columns)))
        self.update_empty()
        self.update_status()

    def select_all(self):
        if self._focus_in_web_browser() and getattr(self.browser_panel, "web_browser", None) is not None:
            self.browser_panel.web_browser.trigger_web_action("select_all")
            return
        self.tree.selectAll()

    def selected_items(self):
        result = []
        for row in self.tree.selectedItems():
            name = row.data(0, Qt.ItemDataRole.UserRole)
            if name in self.items:
                result.append(self.items[name])
        return result

    def _item_double_clicked(self, item_widget, _column):
        if item_widget is not None:
            self.tree.clearSelection()
            item_widget.setSelected(True)
            if QApplication.keyboardModifiers() & Qt.KeyboardModifier.ControlModifier:
                items = self.selected_items()
                if len(items) == 1 and self.path is not None and items[0].kind == "Folder":
                    target = self.path / items[0].name
                    if target.suffix.lower() not in QUICK_LOOK_DOCUMENT_PACKAGES:
                        self.open_folder_in_new_tab(target, switch=True)
                        return
            self.open_selection()

    def open_selection(self):
        items = self.selected_items()
        if len(items) == 1 and self.path is not None:
            path = self.path / items[0].name
            if items[0].kind == "Folder" and path.suffix.lower() not in QUICK_LOOK_DOCUMENT_PACKAGES:
                self.navigate(path)
            elif (items[0].kind == "File" and self.project_editor_visible()
                    and _is_readable_text_file(path) and self.edit_project_file(path, current_project_only=True)):
                self.project_editor.current.setFocus()
            elif self.preview_panel is not None:
                if not self.is_preview_active():
                    self.show_preview_panel()
                self.preview_panel.preview_item(path, items[0])

    def preview_selection(self):
        """Show or toggle the preview for the selected item."""
        if self.preview_panel is None:
            return
        items = self.selected_items()
        if not self.is_preview_active():
            self.show_preview_panel()
            self._sync_preview_to_selection()
            return
        if len(items) == 1 and self.path is not None:
            target = self.path / items[0].name
            if self.preview_panel.current_path == target:
                self.toggle_preview()
            else:
                self.preview_panel.preview_item(target, items[0])
        else:
            self.toggle_preview()

    def _preview_as(self, path: Path, item, mode: str):
        if self.preview_panel is not None:
            self.show_preview_panel()
            self.preview_panel.preview_item(path, item, preview_mode=mode)

    def imaginy_can_preview(self, executable, path):
        """Use the Imaginy 3D Preview app for 3D models, G-code, and exported Imaginy scenes."""
        if not executable.is_file():
            return False
        try:
            if not path.is_file():
                return False
        except OSError:
            return False
        lower_name = path.name.lower()
        if lower_name.endswith(".gcode.3mf"):
            return True
        suffix = path.suffix.lower()
        if suffix in self.IMAGINY_3D_EXTENSIONS:
            return True
        if suffix == ".json":
            try:
                with path.open("rb") as handle:
                    head = handle.read(65536).decode("utf-8", errors="ignore")
            except OSError:
                return False
            return (
                '"imaginy-3dworld-scene"' in head
                or '"imaginy-3dworld-selection"' in head
                or ('"fullScene"' in head and '"cubes"' in head)
            )
        if suffix == ".zip":
            import zipfile
            try:
                with zipfile.ZipFile(path, "r") as archive:
                    return any(
                        not member.lower().endswith("/")
                        and "__macosx/" not in member.lower()
                        and member.lower().endswith(self.IMAGINY_ZIP_INNER_EXTENSIONS)
                        for member in archive.namelist()
                    )
            except (OSError, zipfile.BadZipFile):
                return False
        return False

    def close_preview(self):
        if self.preview_panel is not None:
            self.preview_panel.stop_media()
        process = self.preview
        if process is not None and process.poll() is None:
            try:
                os.killpg(process.pid, signal.SIGTERM)
            except ProcessLookupError:
                pass
        self.preview = None
        self.preview_path = None

    def reveal_selection(self):
        if self.path is not None:
            self.reveal_paths(*(self.path / item.name for item in self.selected_items()))

    def reveal_paths(self, *paths):
        if paths:
            _platform_reveal_in_file_manager(list(paths))

    def _sync_terminal_footer_button(self):
        if self.terminal_footer_btn is None or self.terminal_panel is None:
            return
        count = self.terminal_panel.session_count()
        label = f"Terminal ({count})" if count > 1 else "Terminal"
        self.terminal_footer_btn.setText(label)
        self.terminal_footer_btn.setChecked(self.terminal_panel.isVisible())

    def _on_vertical_splitter_moved(self, _pos: int, _index: int):
        if self.terminal_panel is not None and self.terminal_panel.isVisible():
            h = self.terminal_panel.height()
            if h >= 110:
                self._terminal_saved_height = h
            self.schedule_pip_workspace_save()

    def restore_terminal_drawer(self, height: int | None = None):
        if self.terminal_panel is None or self.main_vertical_splitter is None:
            return
        if type(height) is int and height >= 110:
            self._terminal_saved_height = height
        self._terminal_target_open = True
        splitter = self.main_vertical_splitter
        total_h = max(240, splitter.height())
        target_h = max(110, min(int(total_h * 0.65), int(self._terminal_saved_height or 240)))
        self.terminal_panel.setMinimumHeight(110)
        self.terminal_panel.show()
        splitter.setChildrenCollapsible(False)
        splitter.setSizes([max(80, total_h - target_h), target_h])
        self._sync_terminal_footer_button()

    def _animate_terminal_drawer(self, *, opening: bool):
        if self.terminal_panel is None or self.main_vertical_splitter is None:
            return
        self._terminal_target_open = opening
        splitter = self.main_vertical_splitter
        if self._terminal_anim is not None:
            try:
                self._terminal_anim.stop()
                self._terminal_anim.deleteLater()
            except RuntimeError:
                pass
            self._terminal_anim = None

        total_h = max(240, splitter.height())
        target_h = max(130, min(int(total_h * 0.65), int(self._terminal_saved_height or 240)))

        if opening:
            self.terminal_panel.setMinimumHeight(0)
            splitter.setChildrenCollapsible(True)
            start_h = self.terminal_panel.height() if self.terminal_panel.isVisible() else 0
            if not self.terminal_panel.isVisible():
                self.terminal_panel.show()
                splitter.setSizes([total_h, 0])
            self._sync_terminal_footer_button()

            anim = QVariantAnimation(self)
            anim.setDuration(170)
            anim.setStartValue(float(start_h))
            anim.setEndValue(float(target_h))
            anim.setEasingCurve(QEasingCurve.Type.OutCubic)

            def _step(val):
                h = max(0, int(round(float(val))))
                cur_total = max(240, splitter.height())
                splitter.setSizes([max(80, cur_total - h), h])

            def _done():
                self._terminal_anim = None
                self.terminal_panel.setMinimumHeight(110)
                splitter.setChildrenCollapsible(False)
                self._sync_terminal_footer_button()
                self.schedule_pip_workspace_save()
                self.terminal_panel.focus_active()

            anim.valueChanged.connect(_step)
            anim.finished.connect(_done)
            self._terminal_anim = anim
            anim.start()
        else:
            if not self.terminal_panel.isVisible():
                self._sync_terminal_footer_button()
                return
            cur_h = self.terminal_panel.height()
            if cur_h >= 110:
                self._terminal_saved_height = cur_h
            self.terminal_panel.setMinimumHeight(0)
            splitter.setChildrenCollapsible(True)

            anim = QVariantAnimation(self)
            anim.setDuration(140)
            anim.setStartValue(float(cur_h))
            anim.setEndValue(0.0)
            anim.setEasingCurve(QEasingCurve.Type.InCubic)

            def _step(val):
                h = max(0, int(round(float(val))))
                cur_total = max(240, splitter.height())
                splitter.setSizes([max(80, cur_total - h), h])

            def _done():
                self._terminal_anim = None
                self.terminal_panel.hide()
                self.terminal_panel.setMinimumHeight(110)
                splitter.setChildrenCollapsible(False)
                self._sync_terminal_footer_button()
                self.schedule_pip_workspace_save()
                self.tree.setFocus()

            anim.valueChanged.connect(_step)
            anim.finished.connect(_done)
            self._terminal_anim = anim
            anim.start()

    def hide_terminal_drawer(self):
        self._animate_terminal_drawer(opening=False)

    def _selected_folder_paths(self) -> list[Path]:
        if self.path is None:
            return []
        return [
            Path(os.path.abspath(self.path / item.name))
            for item in self.selected_items()
            if item.kind == "Folder"
        ]

    def toggle_terminal_drawer(self):
        if self.terminal_panel is None:
            return
        selected_folders = self._selected_folder_paths()
        if len(selected_folders) >= 2:
            existing_cwds = {
                s.cwd for s in self.terminal_panel._bar_sessions if s.is_running
            }
            has_unopened = any(folder not in existing_cwds for folder in selected_folders)
            if not self.terminal_panel.isVisible() or has_unopened:
                for folder in selected_folders:
                    self.terminal_panel.open_in_folder(folder)
                if not self.terminal_panel.isVisible():
                    self._animate_terminal_drawer(opening=True)
                else:
                    self._sync_terminal_footer_button()
                    self.terminal_panel.focus_active()
                return
        if self.terminal_panel.isVisible():
            self.hide_terminal_drawer()
            return
        if self.terminal_panel.docked_session_count() == 0:
            target = selected_folders[0] if len(selected_folders) == 1 else (self.path or self.home)
            self.terminal_panel.open_in_folder(target)
        self._animate_terminal_drawer(opening=True)

    def open_in_terminal_selection(self):
        if self.path is None:
            return
        selected_folders = self._selected_folder_paths()
        if selected_folders:
            for folder in selected_folders:
                self.open_in_terminal(folder)
        else:
            self.open_in_terminal(self.path)

    def open_in_terminal(self, path):
        if not path:
            return
        target = Path(os.path.abspath(path))
        if not target.is_dir():
            target = target.parent
        if self.terminal_panel is None:
            _platform_open_in_terminal(target)
            return
        self.terminal_panel.open_in_folder(target)
        if not self.terminal_panel.isVisible():
            self._animate_terminal_drawer(opening=True)
        else:
            self._sync_terminal_footer_button()
            self.terminal_panel.focus_active()

    def run_in_terminal(self, command: str, *, path=None, execute: bool = True, new_tab: bool = False) -> bool:
        if not command or self.terminal_panel is None:
            return False
        target = Path(os.path.abspath(path)) if path else (self.path or self.home)
        if not target.is_dir():
            target = target.parent if target.parent.is_dir() else self.home
        self.terminal_panel.run_command(command, folder=target, execute=execute, new_tab=new_tab)
        if not self.terminal_panel.isVisible():
            self._animate_terminal_drawer(opening=True)
        else:
            self._sync_terminal_footer_button()
            self.terminal_panel.focus_active()
        return True

    def find_duplicates_selection(self):
        if self.path is None:
            return
        items = self.selected_items()
        if len(items) == 1 and items[0].kind == "Folder":
            self.find_duplicates(self.path / items[0].name)
        else:
            self.find_duplicates(self.path)

    def find_duplicates(self, folder_path: Path):
        target = Path(os.path.abspath(folder_path))
        for dlg in list(self.duplicate_dialogs):
            if dlg.folder_path == target:
                dlg.show()
                dlg.raise_()
                dlg.activateWindow()
                return
        dlg = DuplicatesDialog(target, self)
        self.duplicate_dialogs.append(dlg)
        dlg.show()
        dlg.raise_()
        dlg.activateWindow()

    def record_duplicate_scan(self, folder_path, groups) -> None:
        root = Path(os.path.abspath(folder_path))
        keep: dict[Path, set[Path]] = {}
        for existing, dirs in self._dup_dirs_by_root.items():
            try:
                existing.relative_to(root)
                continue
            except ValueError:
                keep[existing] = dirs
        dup_dirs: set[Path] = set()
        for group in groups or ():
            for entry in getattr(group, "entries", ()):
                parent = Path(os.path.abspath(entry.path)).parent
                while True:
                    dup_dirs.add(parent)
                    if parent == root or parent.parent == parent:
                        break
                    parent = parent.parent
        keep[root] = dup_dirs
        self._dup_dirs_by_root = keep
        self._refresh_tree_icons_and_colors()

    def _folder_has_no_duplicates(self, folder_path) -> bool:
        folder = Path(os.path.abspath(folder_path))
        for root, dup_dirs in self._dup_dirs_by_root.items():
            try:
                folder.relative_to(root)
            except ValueError:
                continue
            return folder not in dup_dirs
        return False

    def _unregister_duplicates_dialog(self, dlg):
        if dlg in self.duplicate_dialogs:
            self.duplicate_dialogs.remove(dlg)

    def open_cache_cleaner(self):
        if self.cache_cleaner_dialog is not None:
            self.cache_cleaner_dialog.show()
            self.cache_cleaner_dialog.raise_()
            self.cache_cleaner_dialog.activateWindow()
            return
        dlg = CacheCleanerDialog(self)
        self.cache_cleaner_dialog = dlg
        dlg.show()
        dlg.raise_()
        dlg.activateWindow()

    def _unregister_cache_cleaner_dialog(self, dlg):
        if self.cache_cleaner_dialog is dlg:
            self.cache_cleaner_dialog = None

    def open_large_files(self):
        if self.large_files_dialog is not None:
            self.large_files_dialog.show()
            self.large_files_dialog.raise_()
            self.large_files_dialog.activateWindow()
            return
        dlg = LargeFilesDialog(self)
        self.large_files_dialog = dlg
        dlg.show()
        dlg.raise_()
        dlg.activateWindow()

    def _unregister_large_files_dialog(self, dlg):
        if self.large_files_dialog is dlg:
            self.large_files_dialog = None
        self.recent_files_view = None
        self.recent_files_button = None
        self._recent_files_active = False

    def preview_external_file(self, file_path: Path):
        if self.preview_panel is None:
            return
        if not self.is_preview_active():
            self.show_preview_panel()
        self.preview_panel.preview_item(Path(file_path))
        self.raise_()
        self.activateWindow()

    def reveal_in_browser(self, file_path: Path):
        self._hide_recent_files_view()
        self._update_sidebar_location()
        target = Path(os.path.abspath(file_path))
        parent = target.parent
        self.raise_()
        self.activateWindow()
        changing_folder = self.path != parent
        if changing_folder:
            self.pending_select_name = target.name
            self.navigate(parent)
        if self.filter_entry.text().casefold() not in target.name.casefold():
            self.clear_filter()
        if changing_folder:
            return

        row = self.rows.get(target.name)
        if row is None:
            self.pending_select_name = target.name
            self.navigate(parent, force=True)
            return
        self.tree.clearSelection()
        row.setSelected(True)
        self.tree.setCurrentItem(row)
        self.tree.scrollToItem(row)
        self.tree.setFocus()

    def _is_cut_path(self, path: Path) -> bool:
        clip = self._file_clipboard
        if not clip or clip.get("mode") != "cut":
            return False
        return path in clip.get("paths", ())

    @staticmethod
    def _should_copy_on_drop(sources: list[Path], dest_dir: Path, modifiers) -> bool:
        """Follow macOS Finder drag rules: Move on same volume (⌥ forces Copy); Copy across volumes (⌘ forces Move)."""
        if modifiers & Qt.KeyboardModifier.AltModifier:
            return True
        if modifiers & Qt.KeyboardModifier.ControlModifier:
            return False
        try:
            dest_dev = os.stat(dest_dir).st_dev
            for src in sources:
                if os.lstat(src).st_dev != dest_dev:
                    return True
        except OSError:
            pass
        return False

    @staticmethod
    def _unique_dest_path(dest_dir: Path, name: str, *, copy_suffix: bool = False) -> Path:
        base_path = dest_dir / name
        if not copy_suffix and not (base_path.exists() or base_path.is_symlink()):
            return base_path
        p = Path(name)
        if p.name.startswith(".") and p.name.count(".") == 1:
            stem, suffix = p.name, ""
        else:
            stem, suffix = p.stem, p.suffix
        if copy_suffix:
            candidate = dest_dir / f"{stem} copy{suffix}"
            if not (candidate.exists() or candidate.is_symlink()):
                return candidate
            idx = 2
            while True:
                candidate = dest_dir / f"{stem} copy {idx}{suffix}"
                if not (candidate.exists() or candidate.is_symlink()):
                    return candidate
                idx += 1
        idx = 2
        while True:
            candidate = dest_dir / f"{stem} {idx}{suffix}"
            if not (candidate.exists() or candidate.is_symlink()):
                return candidate
            idx += 1

    def _clipboard_transfer_items(self) -> tuple[str, list[Path]]:
        """Return (mode, existing_paths) from internal cut/copy clipboard or macOS system file clipboard."""
        clip = self._file_clipboard
        if clip and clip.get("paths"):
            alive = [p for p in clip["paths"] if p.exists() or p.is_symlink()]
            if alive:
                return clip.get("mode", "copy"), alive
            self._file_clipboard = None
            self._refresh_tree_icons_and_colors()

        mime = QApplication.clipboard().mimeData()
        if mime is not None and mime.hasUrls():
            paths = []
            for url in mime.urls():
                if url.isLocalFile():
                    p = Path(url.toLocalFile())
                    if p.exists() or p.is_symlink():
                        paths.append(p)
            if paths:
                return "copy", paths
        return "", []

    def _set_system_file_clipboard(self, paths: list[Path]) -> None:
        mime = QMimeData()
        mime.setUrls([QUrl.fromLocalFile(str(p)) for p in paths])
        mime.setText("\n".join(str(p) for p in paths))
        QApplication.clipboard().setMimeData(mime)

    def _handle_copy_shortcut(self):
        if self._focus_in_web_browser() and getattr(self.browser_panel, "web_browser", None) is not None:
            self.browser_panel.web_browser.trigger_web_action("copy")
            return
        focused = QApplication.focusWidget()
        if focused is not None and focused is not self.tree and hasattr(focused, "copy"):
            focused.copy()
            return
        self.copy_selection()

    def copy_selection(self):
        if self.path is None:
            return
        paths = [self.path / item.name for item in self.selected_items()]
        if not paths:
            return
        self._file_clipboard = {"mode": "copy", "paths": paths}
        self._set_system_file_clipboard(paths)
        self._refresh_tree_icons_and_colors()

    def cut_selection(self):
        if self.path is None:
            return
        paths = [self.path / item.name for item in self.selected_items()]
        if not paths:
            return
        self._file_clipboard = {"mode": "cut", "paths": paths}
        self._set_system_file_clipboard(paths)
        self._refresh_tree_icons_and_colors()

    def paste_clipboard(self, dest_dir: Path | None = None, *, force_move: bool = False):
        target_dir = dest_dir if dest_dir is not None else self.path
        if target_dir is None or not target_dir.is_dir():
            return
        mode, paths = self._clipboard_transfer_items()
        if not paths:
            return
        move = force_move or (mode == "cut")
        self.transfer_files(paths, target_dir, move=move)

    def move_selection_to_folder(self):
        if self.path is None:
            return
        paths = [self.path / item.name for item in self.selected_items()]
        if not paths:
            return
        selected = QFileDialog.getExistingDirectory(self, "Move Items To…", str(self.path))
        if selected:
            self.transfer_files(paths, Path(selected), move=True)

    def copy_selection_to_folder(self):
        if self.path is None:
            return
        paths = [self.path / item.name for item in self.selected_items()]
        if not paths:
            return
        selected = QFileDialog.getExistingDirectory(self, "Copy Items To…", str(self.path))
        if selected:
            self.transfer_files(paths, Path(selected), move=False)

    def transfer_files(self, sources: list[Path], dest_dir: Path, *, move: bool = True):
        if self._transfer_progress is not None:
            return
        dest_dir = Path(os.path.abspath(dest_dir))
        if not dest_dir.is_dir():
            QMessageBox.warning(self, "Destination Unavailable", f"The destination folder does not exist:\n{dest_dir}")
            return

        # Deduplicate and validate sources before starting worker
        valid_sources: list[Path] = []
        seen: set[str] = set()
        errors: list[str] = []
        for raw in sources:
            src = Path(os.path.abspath(raw))
            key = str(src)
            if key in seen:
                continue
            seen.add(key)
            if not (src.exists() or src.is_symlink()):
                continue
            if move and self._is_protected_path(src):
                errors.append(f"{src.name}: Protected system path cannot be moved.")
                continue
            if src == dest_dir or src in dest_dir.parents:
                errors.append(f"{src.name}: Cannot {'move' if move else 'copy'} a folder into itself.")
                continue
            if move and src.parent == dest_dir:
                continue
            valid_sources.append(src)

        if errors and not valid_sources:
            QMessageBox.warning(self, "Transfer Blocked", "\n".join(errors[:6]))
            return
        if not valid_sources:
            return

        # Resolve destination paths and handle name conflicts up front on the UI thread
        plan: list[tuple[Path, Path, bool]] = []  # (src, dst, replace_existing)
        conflict_policy: str | None = None  # "keep_both" | "replace" | "skip"
        remaining_conflicts = sum(
            1 for s in valid_sources
            if s.parent != dest_dir and ((dest_dir / s.name).exists() or (dest_dir / s.name).is_symlink())
        )
        for src in valid_sources:
            if not move and src.parent == dest_dir:
                plan.append((src, self._unique_dest_path(dest_dir, src.name, copy_suffix=True), False))
                continue
            dst = dest_dir / src.name
            if dst.exists() or dst.is_symlink():
                choice = conflict_policy
                if choice is None:
                    box = QMessageBox(self)
                    box.setIcon(QMessageBox.Icon.Question)
                    box.setWindowTitle("Item Already Exists")
                    box.setText(f'An item named "{src.name}" already exists in "{dest_dir.name or str(dest_dir)}".')
                    box.setInformativeText("Do you want to keep both items, replace the existing one, or skip it?")
                    keep_btn = box.addButton("Keep Both", QMessageBox.ButtonRole.AcceptRole)
                    replace_btn = box.addButton("Replace", QMessageBox.ButtonRole.DestructiveRole)
                    skip_btn = box.addButton("Skip", QMessageBox.ButtonRole.RejectRole)
                    cancel_btn = box.addButton("Cancel", QMessageBox.ButtonRole.RejectRole)
                    box.setDefaultButton(keep_btn)
                    box.exec()
                    clicked = box.clickedButton()
                    if clicked is cancel_btn:
                        return
                    if clicked is keep_btn:
                        choice = "keep_both"
                    elif clicked is replace_btn:
                        choice = "replace"
                    else:
                        choice = "skip"
                    if remaining_conflicts > 1 and choice in {"keep_both", "replace", "skip"}:
                        # Offer single confirmation only if needed; keep per-item clear otherwise
                        pass
                if choice == "skip":
                    continue
                if choice == "keep_both":
                    plan.append((src, self._unique_dest_path(dest_dir, src.name), False))
                elif choice == "replace":
                    if self._is_protected_path(dst):
                        errors.append(f"{dst.name}: Protected destination cannot be replaced.")
                        continue
                    plan.append((src, dst, True))
            else:
                plan.append((src, dst, False))

        if not plan:
            if errors:
                QMessageBox.warning(self, "Transfer Incomplete", "\n".join(errors[:6]))
            return

        verb = "Moving" if move else "Copying"
        count = len(plan)
        noun = "item" if count == 1 else "items"
        progress = QProgressDialog(f"{verb} {count:,} {noun} to {dest_dir.name or str(dest_dir)}…", "", 0, 0, self)
        progress.setWindowTitle(f"{verb} Items")
        progress.setWindowModality(Qt.WindowModality.WindowModal)
        progress.setWindowFlag(Qt.WindowType.WindowCloseButtonHint, False)
        progress.setCancelButton(None)
        progress.setMinimumDuration(180)
        self._transfer_progress = progress

        source_parents = {src.parent for src, _dst, _rep in plan}
        results = SimpleQueue()

        def worker():
            failures = list(errors)
            succeeded_dsts: list[Path] = []
            for src, dst, replace_existing in plan:
                try:
                    if replace_existing and (dst.exists() or dst.is_symlink()):
                        if dst.is_symlink() or not dst.is_dir():
                            dst.unlink()
                        else:
                            shutil.rmtree(dst)
                    if move:
                        try:
                            os.rename(src, dst)
                        except OSError:
                            shutil.move(str(src), str(dst))
                    else:
                        if src.is_symlink():
                            os.symlink(os.readlink(src), dst)
                        elif src.is_dir():
                            shutil.copytree(src, dst, symlinks=True)
                        else:
                            shutil.copy2(src, dst)
                    succeeded_dsts.append(dst)
                except OSError as exc:
                    failures.append(f"{src.name}: {exc.strerror or exc}")
                except Exception as exc:
                    failures.append(f"{src.name}: {exc}")
            results.put((failures, succeeded_dsts))

        timer = QTimer(progress)

        def finish():
            try:
                failures, succeeded_dsts = results.get_nowait()
            except Empty:
                return
            timer.stop()
            self._transfer_progress = None
            progress.close()
            progress.deleteLater()

            if move and self._file_clipboard and self._file_clipboard.get("mode") == "cut":
                moved_srcs = {src for src, _dst, _rep in plan}
                remaining = [p for p in self._file_clipboard.get("paths", []) if p not in moved_srcs and (p.exists() or p.is_symlink())]
                self._file_clipboard = {"mode": "cut", "paths": remaining} if remaining else None

            if succeeded_dsts and self.path == dest_dir:
                self.pending_select_name = succeeded_dsts[-1].name

            if self.path == dest_dir or self.path in source_parents:
                self.start_scan(force=True)
            else:
                self._refresh_tree_icons_and_colors()

            if failures:
                details = "\n".join(failures[:6])
                warning = QMessageBox(
                    QMessageBox.Icon.Warning,
                    f"{'Move' if move else 'Copy'} Incomplete",
                    details[:2000],
                    parent=self,
                )
                warning.setTextFormat(Qt.TextFormat.PlainText)
                warning.exec()

        timer.timeout.connect(finish)
        timer.start(40)
        Thread(target=worker, name=f"File {verb}", daemon=True).start()

    def copy_paths(self):
        if self._focus_in_web_browser() and getattr(self.browser_panel, "web_browser", None) is not None:
            self.browser_panel.web_browser.trigger_web_action("copy")
            return
        if self.path is None:
            return
        paths = [str(self.path / item.name) for item in self.selected_items()]
        if paths:
            QApplication.clipboard().setText("\n".join(paths))

    PROTECTED_TRASH_ROOTS = (
        Path("/"),
        Path("/System"),
        Path("/usr"),
        Path("/bin"),
        Path("/sbin"),
        Path("/Library/Apple"),
        Path("/private/etc"),
        Path("/private/var/db"),
        Path("/Users"),
        Path("/Applications"),
    )

    def _is_protected_path(self, path: Path, *, permanent=False) -> bool:
        try:
            # Permanent deletion unlinks a symlink itself, so resolve only its parent.
            resolved = path.parent.resolve() / path.name if permanent else path.resolve()
        except OSError:
            resolved = path
        home = self.home.resolve()
        if resolved == home:
            return True
        for root in self.PROTECTED_TRASH_ROOTS:
            if path == root or resolved == root:
                return True
            if permanent and (path in root.parents or resolved in root.parents):
                return True
            if root in (Path("/System"), Path("/usr"), Path("/bin"), Path("/sbin"), Path("/Library/Apple"), Path("/private/etc"), Path("/private/var/db")):
                if str(resolved).startswith(str(root) + "/") and not str(resolved).startswith("/System/Volumes/Data/Users/"):
                    return True
        return False

    def permanently_delete_selection(self):
        folder = self.path
        if folder is None or self.permanent_delete_progress is not None:
            return
        targets = [folder / item.name for item in self.selected_items()]
        if not targets:
            return
        self.permanently_delete_paths(targets, parent=self)

    def permanently_delete_paths(self, targets, *, parent=None, on_done=None):
        targets = [Path(t) for t in targets]
        if not targets or self.permanent_delete_progress is not None:
            return
        folder = self.path
        dlg_parent = parent if parent is not None else self

        count = len(targets)
        noun = "item" if count == 1 else "items"
        if not verify_pin(
            self.qt_app,
            parent=dlg_parent,
            title="Delete Permanently",
            heading="Delete Permanently",
            subtitle=f"Enter your 6-digit PIN to permanently delete {count:,} selected {noun}. This cannot be undone.",
        ):
            return
        progress = QProgressDialog(f"Permanently deleting {count:,} selected {noun}…", "", 0, 0, dlg_parent)
        progress.setWindowTitle("Delete Permanently")
        progress.setWindowModality(Qt.WindowModality.WindowModal)
        progress.setWindowFlag(Qt.WindowType.WindowCloseButtonHint, False)
        progress.setCancelButton(None)
        self.permanent_delete_progress = progress
        self.permanent_delete_action.setEnabled(False)
        self.close_preview()

        results = SimpleQueue()

        def worker():
            failures = []
            admin_targets = []
            for target in targets:
                try:
                    if self._is_protected_path(target, permanent=True):
                        failures.append(f"{target.name}: Protected system path")
                        continue
                    if stat.S_ISDIR(target.lstat().st_mode):
                        shutil.rmtree(target)
                    else:
                        target.unlink()
                except FileNotFoundError as error:
                    if error.filename != str(target):
                        failures.append(str(error))
                except PermissionError:
                    admin_targets.append(str(target))
                except OSError as error:
                    failures.append(f"{target.name}: {error.strerror or error}")
                except RuntimeError as error:
                    failures.append(f"{target.name}: {error}")

            if admin_targets:
                if sys.platform == "darwin":
                    command = shlex.join(["/bin/rm", "-rf", "--", *admin_targets])
                    try:
                        result = subprocess.run(
                            ["/usr/bin/osascript", "-e", "on run argv",
                             "-e", "do shell script (item 1 of argv) with administrator privileges",
                             "-e", "end run", command],
                            capture_output=True, text=True, errors="replace",
                        )
                        if result.returncode:
                            failures.append(result.stderr.strip() or "Administrator deletion failed.")
                    except OSError as error:
                        failures.append(f"Administrator deletion failed. {error}")
                else:
                    failures.append("Administrator deletion is only available on macOS; remove protected files with elevated permissions.")
            results.put(failures)

        timer = QTimer(progress)

        def finish():
            try:
                failures = results.get_nowait()
            except Empty:
                return
            timer.stop()
            self.permanent_delete_progress = None
            progress.close()
            progress.deleteLater()
            if self.path == folder and folder is not None:
                self.start_scan(force=True)
            else:
                self.update_status()
            if callable(on_done):
                on_done()
            if failures:
                details = "\n".join(failures[:6])
                warning = QMessageBox(QMessageBox.Icon.Warning, "Deletion Incomplete", details[:2000], parent=dlg_parent)
                warning.setTextFormat(Qt.TextFormat.PlainText)
                warning.exec()

        timer.timeout.connect(finish)
        timer.start(50)
        progress.show()
        Thread(target=worker, name="Permanent Delete", daemon=True).start()

    def trash_selection(self, *, confirm=True):
        if self.path is None:
            return
        items = self.selected_items()
        if not items:
            return
        paths = [self.path / item.name for item in items]
        known = [item for item in items if item.size.bytes is not None]
        size_hint = ""
        if confirm and known:
            total = sum(item.size.bytes for item in known)
            incomplete = len(known) < len(items) or any(item.size.errors for item in known)
            size_hint = f" ({size_text(Size(bytes=total, errors=1 if incomplete else 0))})"
        self.trash_paths(paths, confirm=confirm, size_hint=size_hint)

    TRASH_BATCH_THRESHOLD = 25
    TRASH_BATCH_SIZE = 50
    TRASH_BATCH_PAUSE = 0.08

    @staticmethod
    def _objc_autorelease_pool():
        try:
            libobjc = ctypes.CDLL("/usr/lib/libobjc.A.dylib")
            push = libobjc.objc_autoreleasePoolPush
            push.restype = ctypes.c_void_p
            push.argtypes = []
            pop = libobjc.objc_autoreleasePoolPop
            pop.restype = None
            pop.argtypes = [ctypes.c_void_p]
            return push, pop
        except Exception:
            return None, None

    def _run_batched_trash(self, targets, parent=None):
        """Move large numbers of files to Trash on a background thread in controlled batches."""
        host = parent or self
        total = len(targets)
        batch_size = self.TRASH_BATCH_SIZE
        total_batches = (total + batch_size - 1) // batch_size
        cancel_event = Event()
        events = SimpleQueue()
        push_pool, pop_pool = self._objc_autorelease_pool()

        dlg = QDialog(host)
        dlg.setWindowTitle("Moving Items to Trash")
        dlg.setModal(True)
        dlg.setFixedWidth(440)
        dlg.setWindowFlag(Qt.WindowType.WindowCloseButtonHint, False)

        c = self.colors
        dlg.setStyleSheet(f"""
            QDialog {{ background: {c["window"]}; color: {c["text"]}; }}
            QLabel#TrashTitle {{ color: {c["text"]}; font-size: 13px; font-weight: 700; }}
            QLabel#TrashSub {{ color: {c["muted"]}; font-size: 11px; }}
            QProgressBar {{
                background: {c["line"]}; border: none; border-radius: 4px; height: 8px;
            }}
            QProgressBar::chunk {{ background: {c["icon"]}; border-radius: 4px; }}
            QPushButton {{
                background: {c["button_bg"]}; color: {c["text"]};
                border: 1px solid {c["button_border"]}; border-radius: 7px;
                padding: 5px 12px; font-size: 12px;
            }}
            QPushButton:hover {{ background: {c["button_hover"]}; }}
        """)

        layout = QVBoxLayout(dlg)
        layout.setContentsMargins(18, 16, 18, 14)
        layout.setSpacing(10)

        title_lbl = QLabel(f"Moving {total:,} items to Trash in safe batches…", dlg)
        title_lbl.setObjectName("TrashTitle")
        sub_lbl = QLabel(f"Batch 1 of {total_batches:,}  ·  0 / {total:,} processed", dlg)
        sub_lbl.setObjectName("TrashSub")

        bar = QProgressBar(dlg)
        bar.setTextVisible(False)
        bar.setRange(0, total)
        bar.setValue(0)

        btn_row = QHBoxLayout()
        btn_row.addStretch(1)
        stop_btn = ResponsiveButton("Stop After Current Batch", icon_name="stop", parent=dlg)
        stop_btn.refresh_icon(self.colors["text"])

        def request_stop():
            cancel_event.set()
            stop_btn.setEnabled(False)
            stop_btn.setText("Stopping…")

        stop_btn.clicked.connect(request_stop)
        btn_row.addWidget(stop_btn)

        layout.addWidget(title_lbl)
        layout.addWidget(sub_lbl)
        layout.addWidget(bar)
        layout.addLayout(btn_row)

        result_holder = {"trashed": [], "failed": [], "cancelled": False}

        def worker():
            trashed = []
            failed = []
            processed = 0
            for batch_idx in range(0, total, batch_size):
                if cancel_event.is_set():
                    break
                batch = targets[batch_idx : batch_idx + batch_size]
                batch_num = (batch_idx // batch_size) + 1
                pool = push_pool() if push_pool is not None else None
                try:
                    for target in batch:
                        if cancel_event.is_set():
                            break
                        processed += 1
                        if not target.exists() and not target.is_symlink():
                            failed.append((target, "Does not exist"))
                            continue
                        if QFile.moveToTrash(str(target)):
                            trashed.append(target)
                        else:
                            failed.append((target, "macOS denied or failed to move item to Trash"))
                finally:
                    if pool is not None and pop_pool is not None:
                        pop_pool(pool)
                events.put(("progress", (processed, batch_num, len(trashed), len(failed))))
                if batch_idx + batch_size < total and not cancel_event.is_set():
                    cancel_event.wait(self.TRASH_BATCH_PAUSE)
            events.put(("done", (trashed, failed, cancel_event.is_set())))

        timer = QTimer(dlg)

        def poll():
            latest_prog = None
            done_payload = None
            while True:
                try:
                    kind, payload = events.get_nowait()
                except Empty:
                    break
                if kind == "progress":
                    latest_prog = payload
                elif kind == "done":
                    done_payload = payload
            if latest_prog is not None:
                processed, batch_num, ok_cnt, fail_cnt = latest_prog
                bar.setValue(min(processed, total))
                fail_suffix = f" · {fail_cnt:,} failed" if fail_cnt else ""
                sub_lbl.setText(
                    f"Batch {batch_num:,} of {total_batches:,}  ·  "
                    f"{ok_cnt:,} / {total:,} moved{fail_suffix}"
                )
            if done_payload is not None:
                timer.stop()
                result_holder["trashed"], result_holder["failed"], result_holder["cancelled"] = done_payload
                dlg.accept()

        timer.timeout.connect(poll)
        timer.start(40)
        Thread(target=worker, name="Batch Trash", daemon=True).start()
        dlg.exec()
        return result_holder["trashed"], result_holder["failed"]

    def trash_paths(self, paths, confirm=True, size_hint="", parent=None):
        host = parent or self
        targets = [Path(p) for p in paths]
        if not targets:
            return [], []

        blocked = [p for p in targets if self._is_protected_path(p)]
        if blocked:
            QMessageBox.warning(
                host,
                "Protected System Path",
                "Refused to trash protected macOS or root path(s):\n" + "\n".join(str(p) for p in blocked[:5]),
            )
            targets = [p for p in targets if p not in blocked]
            if not targets:
                return [], [(p, "Protected system path") for p in blocked]

        if confirm:
            count = len(targets)
            heading = (
                f"Move “{targets[0].name}”{size_hint} to Trash?"
                if count == 1
                else f"Move {count:,} items{size_hint} to Trash?"
            )
            preview_lines = "\n".join(f"• {p.name}" for p in targets[:8])
            if count > 8:
                preview_lines += f"\n…and {count - 8:,} more"
            batch_note = (
                f"\n\nLarge selection will be moved in safe batches of {self.TRASH_BATCH_SIZE} "
                "so your Mac stays responsive."
                if count > self.TRASH_BATCH_THRESHOLD
                else ""
            )
            box = QMessageBox(host)
            box.setIcon(QMessageBox.Icon.Warning)
            box.setWindowTitle("Move to Trash")
            box.setText(heading)
            box.setInformativeText(
                f"{preview_lines}\n\nYou can restore trashed items from macOS Trash.{batch_note}"
            )
            trash_btn = box.addButton("Move to Trash", QMessageBox.ButtonRole.DestructiveRole)
            box.addButton("Cancel", QMessageBox.ButtonRole.RejectRole)
            box.setDefaultButton(trash_btn)
            box.exec()
            if box.clickedButton() != trash_btn:
                return [], []

        self.close_preview()
        if len(targets) > self.TRASH_BATCH_THRESHOLD:
            trashed, failed = self._run_batched_trash(targets, parent=host)
        else:
            trashed = []
            failed = []
            push_pool, pop_pool = self._objc_autorelease_pool()
            pool = push_pool() if push_pool is not None else None
            try:
                for target in targets:
                    if not target.exists() and not target.is_symlink():
                        failed.append((target, "Does not exist"))
                        continue
                    ok = QFile.moveToTrash(str(target))
                    if ok:
                        trashed.append(target)
                    else:
                        failed.append((target, "macOS denied or failed to move item to Trash"))
            finally:
                if pool is not None and pop_pool is not None:
                    pop_pool(pool)

        if trashed:
            trashed_set = set(trashed)
            if self.path is not None:
                removed_names = [name for name in list(self.items) if (self.path / name) in trashed_set]
                removed_indices = [
                    self.tree.indexOfTopLevelItem(self.rows[name])
                    for name in removed_names
                    if name in self.rows and self.tree.indexOfTopLevelItem(self.rows[name]) >= 0
                ]
                next_index = min(removed_indices) if removed_indices else None
                for name in removed_names:
                    row = self.rows.pop(name, None)
                    self.items.pop(name, None)
                    if row is not None:
                        idx = self.tree.indexOfTopLevelItem(row)
                        if idx >= 0:
                            self.tree.takeTopLevelItem(idx)
                if not removed_names and any(p.parent == self.path or str(self.path).startswith(str(p) + "/") for p in trashed):
                    if not self.path.exists():
                        self.navigate(self.path.parent, force=True)
                    else:
                        self.start_scan(force=True)
                else:
                    remaining = self.tree.topLevelItemCount()
                    if next_index is not None and remaining > 0:
                        target_row = self.tree.topLevelItem(min(next_index, remaining - 1))
                        if target_row is not None:
                            self.tree.clearSelection()
                            target_row.setSelected(True)
                            self.tree.setCurrentItem(target_row)
                            self.tree.scrollToItem(target_row)
                            self.tree.setFocus()
                    self.update_empty()
                    self.update_status()
                    self.selection_changed()
            if self.storage is not None and self.path is not None:
                self.storage.update_path(self.path)
            self.publish_ui_state()

        if failed and confirm:
            details = "\n".join(f"• {p.name}: {reason}" for p, reason in failed[:6])
            QMessageBox.warning(self, "Some items couldn’t be trashed", details)

        return trashed, failed

    def add_extract_archive_action(self, menu: QMenu, path: Path, *, on_done=None):
        if path.name.lower().endswith(ARCHIVE_SUFFIXES) and path.is_file():
            parent = menu.parentWidget().window()
            menu.addAction("Extract Here", lambda: self._extract_archive_here(path, parent, on_done))

    def _extract_archive_here(self, path: Path, parent: QWidget, on_done):
        progress = QProgressDialog(f"Extracting {path.name}…", "", 0, 0, parent)
        progress.setWindowTitle("Extract Archive")
        progress.setWindowModality(Qt.WindowModality.WindowModal)
        progress.setWindowFlag(Qt.WindowType.WindowCloseButtonHint, False)
        progress.setCancelButton(None)
        progress.setMinimumDuration(180)
        progress.setValue(0)

        results = SimpleQueue()

        def worker():
            try:
                results.put(extract_archive(path))
            except OSError as error:
                results.put(error)

        timer = QTimer(progress)

        def finish():
            try:
                result = results.get_nowait()
            except Empty:
                return
            timer.stop()
            progress.close()
            progress.deleteLater()
            if isinstance(result, OSError):
                warning = QMessageBox(
                    QMessageBox.Icon.Warning, "Couldn’t Extract Archive",
                    str(result)[:2000], parent=parent,
                )
                warning.setTextFormat(Qt.TextFormat.PlainText)
                warning.exec()
                return

            if on_done is not None:
                on_done()
            if self.path == result.parent:
                self.pending_select_name = result.name
                self.start_scan(force=True)
            for _tab, _window, view in self._file_tab_pip_windows.values():
                if view.current_path == result.parent:
                    view.refresh()
            self.notify("Archive Extracted", f"Created folder “{result.name}”.",
                        on_click=lambda: self.reveal_paths(result))

        timer.timeout.connect(finish)
        timer.start(50)
        Thread(target=worker, name="Extract Archive", daemon=False).start()

    @staticmethod
    def _remap_renamed_path(candidate: Path | None, old_path: Path, new_path: Path) -> Path | None:
        if candidate is None:
            return None
        if candidate == old_path:
            return new_path
        try:
            rel = candidate.relative_to(old_path)
            return new_path / rel
        except ValueError:
            return candidate

    def _prompt_entry_name(
        self,
        *,
        title: str,
        label: str,
        initial: str,
        select_stem: bool = False,
        parent: QWidget | None = None,
    ) -> str | None:
        dialog = QInputDialog(parent or self)
        dialog.setWindowTitle(title)
        dialog.setLabelText(label)
        dialog.setInputMode(QInputDialog.InputMode.TextInput)
        dialog.setTextValue(initial)
        dialog.setMinimumWidth(380)

        edit = dialog.findChild(QLineEdit)
        if edit is not None:
            def _apply_selection():
                if select_stem and "." in initial and not initial.startswith("."):
                    stem_len = len(Path(initial).stem)
                    if stem_len > 0:
                        edit.setSelection(0, stem_len)
                        return
                edit.selectAll()
            QTimer.singleShot(0, _apply_selection)

        if dialog.exec() != QDialog.DialogCode.Accepted:
            return None
        return dialog.textValue()

    @staticmethod
    def _validate_entry_name(raw_name: str) -> tuple[str | None, str | None]:
        cleaned = raw_name.strip()
        if not cleaned:
            return None, "Name cannot be empty."
        if cleaned in {".", ".."}:
            return None, "Name cannot be “.” or “..”."
        if "/" in cleaned or os.sep in cleaned or "\x00" in cleaned:
            return None, "Name cannot contain “/” or null characters."
        return cleaned, None

    def create_new_folder(
        self,
        parent_dir: Path | None = None,
        *,
        dialog_parent: QWidget | None = None,
        on_done=None,
    ) -> Path | None:
        host = dialog_parent or self
        base_dir = parent_dir if parent_dir is not None else self.path
        if base_dir is None or not base_dir.is_dir():
            return None

        default_name = "Untitled Folder"
        if (base_dir / default_name).exists() or (base_dir / default_name).is_symlink():
            idx = 2
            while (base_dir / f"Untitled Folder {idx}").exists() or (base_dir / f"Untitled Folder {idx}").is_symlink():
                idx += 1
            default_name = f"Untitled Folder {idx}"

        initial = default_name
        while True:
            raw = self._prompt_entry_name(
                title="New Folder",
                label="Folder name:",
                initial=initial,
                select_stem=False,
                parent=host,
            )
            if raw is None:
                return None
            name, err = self._validate_entry_name(raw)
            if err is not None:
                QMessageBox.warning(host, "Invalid Folder Name", err)
                initial = raw
                continue
            target = base_dir / name
            if target.exists() or target.is_symlink():
                QMessageBox.warning(
                    host,
                    "Folder Already Exists",
                    f"An item named “{name}” already exists in this folder.",
                )
                initial = name
                continue
            try:
                target.mkdir(parents=False, exist_ok=False)
            except OSError as exc:
                QMessageBox.warning(host, "Couldn’t Create Folder", str(exc))
                return None
            break

        if self.path == base_dir:
            self.pending_select_name = target.name
            self.start_scan(force=True)
        for _tab, _window, view in self._file_tab_pip_windows.values():
            if view.current_path == base_dir:
                view.refresh()
        if on_done is not None:
            on_done(target)
        return target

    def rename_path(
        self,
        src: Path,
        *,
        dialog_parent: QWidget | None = None,
        on_done=None,
    ) -> Path | None:
        host = dialog_parent or self
        if not (src.exists() or src.is_symlink()):
            QMessageBox.warning(host, "Item Not Found", f"“{src.name}” no longer exists.")
            return None

        is_dir = src.is_dir() and not src.is_symlink()
        select_stem = not is_dir
        initial = src.name
        while True:
            raw = self._prompt_entry_name(
                title="Rename",
                label=f"Rename “{src.name}” to:",
                initial=initial,
                select_stem=select_stem,
                parent=host,
            )
            if raw is None:
                return None
            new_name, err = self._validate_entry_name(raw)
            if err is not None:
                QMessageBox.warning(host, "Invalid Name", err)
                initial = raw
                continue
            if new_name == src.name:
                return None
            dst = src.parent / new_name
            if dst.exists() or dst.is_symlink():
                is_same_entry = False
                try:
                    st_src = os.lstat(src)
                    st_dst = os.lstat(dst)
                    is_same_entry = (st_src.st_ino == st_dst.st_ino and st_src.st_dev == st_dst.st_dev)
                except OSError:
                    pass
                if not is_same_entry:
                    QMessageBox.warning(
                        host,
                        "Name Already Exists",
                        f"An item named “{new_name}” already exists in this folder.",
                    )
                    initial = new_name
                    continue
            try:
                os.rename(src, dst)
            except OSError as exc:
                QMessageBox.warning(host, "Couldn’t Rename", str(exc))
                return None
            break

        updated_pins = [self._remap_renamed_path(pin, src, dst) for pin in self.pins]
        if updated_pins != self.pins:
            self.save_sidebar(self.sidebar_collapsed, updated_pins)

        tabs_changed = False
        for tab in self.file_tabs:
            remapped = self._remap_renamed_path(tab.path, src, dst)
            if remapped is not None and remapped != tab.path:
                tab.path = remapped
                tabs_changed = True
        if tabs_changed:
            self._sync_file_tab_bar()

        if self._file_clipboard and self._file_clipboard.get("paths"):
            self._file_clipboard["paths"] = [
                self._remap_renamed_path(p, src, dst) for p in self._file_clipboard["paths"]
            ]

        if hasattr(self, "preview_panel") and self.preview_panel is not None:
            prev_path = getattr(self.preview_panel, "current_path", None)
            remapped_prev = self._remap_renamed_path(prev_path, src, dst)
            if remapped_prev is not None and remapped_prev != prev_path:
                self.preview_panel.preview_item(remapped_prev)

        for _tab, _window, view in self._file_tab_pip_windows.values():
            if view.current_path == src.parent:
                view.refresh()
            else:
                remapped_pip = self._remap_renamed_path(view.current_path, src, dst)
                if remapped_pip is not None and remapped_pip != view.current_path:
                    view.navigate(remapped_pip)

        if self.path == src.parent:
            self.pending_select_name = dst.name
            self.start_scan(force=True)
        elif self.path is not None:
            remapped_cur = self._remap_renamed_path(self.path, src, dst)
            if remapped_cur is not None and remapped_cur != self.path:
                self.navigate(remapped_cur, force=True)

        if on_done is not None:
            on_done(dst)
        return dst

    def rename_selection(self):
        items = self.selected_items()
        if len(items) == 1 and self.path is not None:
            self.rename_path(self.path / items[0].name)

    def show_context(self, pos: QPoint):
        row = self.tree.itemAt(pos)
        if row is None:
            if self.path is None and not self.list_blocked:
                return
            menu = QMenu(self)
            if self.path is not None:
                act_new_folder = menu.addAction("New Folder…")
                act_new_folder.triggered.connect(lambda: self.create_new_folder(self.path))
                menu.addSeparator()
                clip_mode, clip_paths = self._clipboard_transfer_items()
                if clip_paths:
                    noun = "Item" if len(clip_paths) == 1 else f"{len(clip_paths)} Items"
                    if clip_mode == "cut":
                        act_paste = menu.addAction(f"Move {noun} Here")
                        act_paste.triggered.connect(lambda: self.paste_clipboard(self.path, force_move=True))
                    else:
                        act_paste = menu.addAction(f"Paste {noun}")
                        act_paste.triggered.connect(lambda: self.paste_clipboard(self.path, force_move=False))
                        act_move_here = menu.addAction(f"Move {noun} Here")
                        act_move_here.triggered.connect(lambda: self.paste_clipboard(self.path, force_move=True))
                    menu.addSeparator()
                act_term_here = menu.addAction("Open Terminal Here")
                act_term_here.triggered.connect(lambda: self.open_in_terminal(self.path))
                act_dups_here = menu.addAction("Find Duplicate Files in This Folder…")
                act_dups_here.triggered.connect(lambda: self.find_duplicates(self.path))
            if self.list_blocked:
                if self.path is not None:
                    menu.addSeparator()
                act_access = menu.addAction("Request Access…")
                act_access.triggered.connect(lambda: self.request_access(self.list_blocked))
            menu.exec(self.tree.viewport().mapToGlobal(pos))
            return
        blocked = self.list_blocked
        if not row.isSelected():
            self.tree.clearSelection()
            row.setSelected(True)
        name = row.data(0, Qt.ItemDataRole.UserRole)
        if name in self.items:
            blocked = self.items[name].size.blocked
        items = self.selected_items()
        can_open = len(items) == 1 and items[0].kind == "Folder"
        can_preview = len(items) == 1 and items[0].kind in {"File", "Folder", "Link"}
        access_path = blocked or (self.path / items[0].name if (can_open and self.path is not None) else None)

        menu = QMenu(self)
        act_open = menu.addAction("Open Folder")
        act_open.setEnabled(can_open)
        act_open.triggered.connect(self.open_selection)

        if can_open and self.path is not None:
            target = self.path / items[0].name
            if target.suffix.lower() not in QUICK_LOOK_DOCUMENT_PACKAGES:
                menu.addAction("Open in New Tab", lambda t=target: self.open_folder_in_new_tab(t, switch=True))
            menu.addAction("Open as Project", lambda: self.open_project(target))
            if target in self.pins:
                menu.addAction("Remove Sidebar Pin", lambda: self.remove_pin(target))
            elif all(target != location for _, location, _ in self.locations):
                menu.addAction("Pin to Sidebar", lambda: self.add_pins([target]))

        act_dups = menu.addAction("Find Duplicate Files…")
        act_dups.setEnabled(can_open)
        act_dups.triggered.connect(self.find_duplicates_selection)

        act_preview = menu.addAction("Preview")
        act_preview.setEnabled(can_preview)
        act_preview.triggered.connect(self.preview_selection)
        if can_preview and not can_open and self.path is not None:
            self.add_extract_archive_action(menu, self.path / items[0].name)
        if len(items) == 1 and items[0].kind == "File" and self.path is not None:
            item = items[0]
            path = self.path / item.name
            menu.addAction("Edit in IDE", lambda: self.edit_project_file(path))
            if not path.suffix:
                text_action = menu.addAction("Preview as Text")
                text_action.triggered.connect(lambda: self._preview_as(path, item, "text"))
                binary_action = menu.addAction("Preview as Binary")
                binary_action.triggered.connect(lambda: self._preview_as(path, item, "binary"))

        act_reveal = menu.addAction("Reveal in Finder")
        act_reveal.setEnabled(bool(items))
        act_reveal.triggered.connect(self.reveal_selection)

        selected_folders = [it for it in items if it.kind == "Folder"]
        term_label = (
            f"Open Terminals in Selected Folders ({len(selected_folders)})"
            if len(selected_folders) >= 2
            else "Open Terminal Here"
        )
        act_terminal = menu.addAction(term_label)
        act_terminal.setEnabled(bool(selected_folders) and self.path is not None)
        act_terminal.triggered.connect(self.open_in_terminal_selection)

        menu.addSeparator()
        act_new_folder = menu.addAction("New Folder…")
        act_new_folder.setEnabled(self.path is not None)
        if self.path is not None:
            act_new_folder.triggered.connect(lambda: self.create_new_folder(self.path))

        act_rename = menu.addAction("Rename…")
        act_rename.setEnabled(len(items) == 1 and self.path is not None)
        act_rename.triggered.connect(self.rename_selection)

        menu.addSeparator()
        act_cut = menu.addAction("Cut")
        act_cut.setEnabled(bool(items))
        act_cut.triggered.connect(self.cut_selection)

        act_copy_item = menu.addAction("Copy")
        act_copy_item.setEnabled(bool(items))
        act_copy_item.triggered.connect(self.copy_selection)

        clip_mode, clip_paths = self._clipboard_transfer_items()
        if clip_paths and self.path is not None:
            paste_dir = (
                self.path / items[0].name
                if (can_open and (self.path / items[0].name).suffix.lower() not in QUICK_LOOK_DOCUMENT_PACKAGES)
                else self.path
            )
            into_suffix = f' into "{paste_dir.name}"' if paste_dir != self.path else ""
            noun = "Item" if len(clip_paths) == 1 else f"{len(clip_paths)} Items"
            if clip_mode == "cut":
                menu.addAction(
                    f"Move {noun}{into_suffix or ' Here'}",
                    lambda d=paste_dir: self.paste_clipboard(d, force_move=True),
                )
            else:
                menu.addAction(
                    f"Paste {noun}{into_suffix}",
                    lambda d=paste_dir: self.paste_clipboard(d, force_move=False),
                )
                menu.addAction(
                    f"Move {noun}{into_suffix or ' Here'}",
                    lambda d=paste_dir: self.paste_clipboard(d, force_move=True),
                )

        act_move_to = menu.addAction("Move to…")
        act_move_to.setEnabled(bool(items))
        act_move_to.triggered.connect(self.move_selection_to_folder)

        act_copy_to = menu.addAction("Copy to…")
        act_copy_to.setEnabled(bool(items))
        act_copy_to.triggered.connect(self.copy_selection_to_folder)

        if items and self.path is not None and len(self.file_tabs) > 1:
            selected_paths = [self.path / it.name for it in items]
            other_tabs = [
                (i, tab) for i, tab in enumerate(self.file_tabs)
                if i != self.active_file_tab_index and tab.path != self.path
            ]
            if other_tabs:
                move_tab_menu = menu.addMenu("Move to Tab")
                copy_tab_menu = menu.addMenu("Copy to Tab")
                for _i, tab in other_tabs:
                    label = self._tab_display_title(tab.path).replace("&", "&&")
                    icon = self._tab_icon(tab.path)
                    a_mv = move_tab_menu.addAction(icon, label)
                    a_mv.setToolTip(str(tab.path))
                    a_mv.triggered.connect(lambda _c=False, s=selected_paths, d=tab.path: self.transfer_files(s, d, move=True))
                    a_cp = copy_tab_menu.addAction(icon, label)
                    a_cp.setToolTip(str(tab.path))
                    a_cp.triggered.connect(lambda _c=False, s=selected_paths, d=tab.path: self.transfer_files(s, d, move=False))

        act_copy = menu.addAction("Copy Paths")
        act_copy.setEnabled(bool(items))
        act_copy.triggered.connect(self.copy_paths)

        menu.addSeparator()
        act_trash = menu.addAction("Move to Trash")
        act_trash.setEnabled(bool(items))
        act_trash.triggered.connect(self.trash_selection)

        menu.addSeparator()
        act_access = menu.addAction("Request Access…")
        act_access.setEnabled(access_path is not None)
        if access_path is not None:
            act_access.triggered.connect(lambda: self.request_access(access_path))

        menu.exec(self.tree.viewport().mapToGlobal(pos))

    def request_access(self, blocked):
        path = Path(blocked)
        dialog = QDialog(self)
        dialog.setWindowTitle("Request Access")
        dialog.setFixedWidth(480)
        layout = QVBoxLayout(dialog)
        layout.setContentsMargins(18, 16, 18, 16)
        layout.setSpacing(10)

        path_lbl = QLabel(str(path), dialog)
        path_lbl.setWordWrap(True)
        path_lbl.setStyleSheet("font-size: 13px; font-weight: 700;")
        layout.addWidget(path_lbl)

        desc_lbl = QLabel(
            "Choose a folder to grant read-only access. If macOS privacy settings still block the scan, "
            "add File Cleaner in Full Disk Access and reopen the app.",
            dialog,
        )
        desc_lbl.setWordWrap(True)
        desc_lbl.setStyleSheet(f"color: {self.colors['muted']}; font-size: 12px;")
        layout.addWidget(desc_lbl)

        def choose():
            dialog.accept()
            if self.folder_access.choose_native is None:
                selected = QFileDialog.getExistingDirectory(self, "Choose Folder", str(path.parent))
                if selected:
                    self.navigate(Path(selected), force=True)
                return
            self.folder_access.choose(path.parent, folder_selected)

        def folder_selected(selected, bookmark):
            if not self.closing:
                QTimer.singleShot(0, lambda: remember_selection(selected, bookmark))

        def remember_selection(selected, bookmark):
            try:
                if bookmark is None:
                    raise OSError("macOS couldn’t save access to this folder.")
                self.folder_access.save(selected, bookmark)
            except OSError as error:
                QMessageBox.warning(self, "Folder access couldn’t be saved", str(error))
            self.navigate(Path(selected), force=True)

        actions = QHBoxLayout()
        actions.setSpacing(6)
        btn_choose = QPushButton("Choose Folder…", dialog)
        btn_choose.clicked.connect(choose)
        btn_reveal = QPushButton("Reveal in Finder", dialog)
        btn_reveal.clicked.connect(lambda: self.reveal_paths(path))
        btn_privacy = QPushButton("Full Disk Access…", dialog)
        btn_privacy.clicked.connect(self.open_access_settings)
        btn_done = QPushButton("Done", dialog)
        btn_done.setDefault(True)
        btn_done.clicked.connect(dialog.accept)

        actions.addWidget(btn_choose)
        actions.addWidget(btn_reveal)
        actions.addWidget(btn_privacy)
        actions.addStretch(1)
        actions.addWidget(btn_done)
        layout.addLayout(actions)

        dialog.exec()

    def open_access_settings(self):
        self.open_privacy_pane("Privacy_AllFiles")

    def open_privacy_pane(self, pane):
        if sys.platform == "darwin":
            _platform_open_url(f"x-apple.systempreferences:com.apple.preference.security?{pane}")

    def _current_app_bundle(self):
        script_path = Path(__file__).resolve()
        for parent in script_path.parents:
            if parent.suffix == ".app":
                return parent
        return None

    def _hash_file_cached(self, path: Path):
        try:
            st = os.stat(path)
        except OSError:
            return None
        key = str(path)
        stamp = (st.st_mtime_ns, st.st_size)
        cached = self._update_hash_cache.get(key)
        if cached is not None and cached[0] == stamp:
            return cached[1]
        try:
            digest = hashlib.sha256(path.read_bytes()).hexdigest()
        except OSError:
            return None
        self._update_hash_cache[key] = (stamp, digest)
        return digest

    def _compute_bundle_fingerprint(self, app_bundle: Path | None):
        if app_bundle is None or not app_bundle.is_dir():
            return {}
        fp = {}
        info_plist = app_bundle / "Contents" / "Info.plist"
        if info_plist.is_file():
            digest = self._hash_file_cached(info_plist)
            if digest is not None:
                fp["Contents/Info.plist"] = digest
        resources_dir = app_bundle / "Contents" / "Resources"
        if resources_dir.is_dir():
            for dirpath, dirnames, filenames in os.walk(resources_dir):
                dirnames[:] = [
                    d for d in dirnames
                    if d not in self._UPDATE_SKIP_DIRS and not d.startswith(".")
                ]
                for fname in filenames:
                    if fname.startswith("."):
                        continue
                    if Path(fname).suffix.lower() not in self._UPDATE_TRACKED_SUFFIXES:
                        continue
                    full_path = Path(dirpath) / fname
                    digest = self._hash_file_cached(full_path)
                    if digest is not None:
                        fp[full_path.relative_to(app_bundle).as_posix()] = digest
        return fp

    def _update_tooltip_text(self):
        base = "Restart to Update — Install pending changes and relaunch File Cleaner (⌘⌥R)"
        if not self._update_changed_files:
            return base
        names = [Path(p).name for p in self._update_changed_files[:5]]
        extra = f" (+{len(self._update_changed_files) - 5} more)" if len(self._update_changed_files) > 5 else ""
        return f"{base}\nUpdated: {', '.join(names)}{extra}"

    def _sync_update_ui(self):
        if self.update_button is not None:
            try:
                relaunching = getattr(self, "_relaunching", False)
                self.update_button.setVisible(self._update_available)
                self.update_button.setToolTip(self._update_tooltip_text())
                self.update_button.setText("  Updating…" if relaunching else "  Restart to Update")
                self.update_button.setEnabled(not relaunching)
            except RuntimeError:
                self.update_button = None
        if hasattr(self, "sidebar") and self.sidebar is not None:
            self.sidebar.schedule_compact_sync()
        if self.relaunch_action is not None:
            self.relaunch_action.setText("Restart to Update" if self._update_available else "Relaunch")

    def check_for_app_update(self):
        if self.closing or getattr(self, "_relaunching", False) or not self._startup_bundle_fingerprint:
            return
        _launch_app, src_app, _sign_script, _install_to_apps = self._resolve_relaunch_paths()
        bundles = []
        if src_app is not None and src_app != self._running_app_bundle and src_app.is_dir():
            bundles.append(src_app)
        if self._running_app_bundle is not None and self._running_app_bundle.is_dir():
            bundles.append(self._running_app_bundle)

        changed = set()
        startup = self._startup_bundle_fingerprint
        for bundle in bundles:
            fp = self._compute_bundle_fingerprint(bundle)
            if not fp:
                continue
            for rel in set(startup) | set(fp):
                if startup.get(rel) != fp.get(rel):
                    changed.add(rel)

        changed_files = sorted(changed)
        available = bool(changed_files)
        if available != self._update_available or changed_files != self._update_changed_files:
            was_available = self._update_available
            self._update_available = available
            self._update_changed_files = changed_files
            self._sync_update_ui()
            if available and not was_available and not self._update_notified_once and getattr(self, "notifications", None) is not None:
                self._update_notified_once = True
                count = len(changed_files)
                noun = "file" if count == 1 else "files"
                self.notify(
                    "File Cleaner Update Ready",
                    f"{count} updated {noun} ready to apply.",
                    subtitle="App Update",
                    origin="app://file-cleaner/update",
                    tag="fc-app-update",
                    actions=[NotificationAction("relaunch", "Restart to Update", callback=self.relaunch_app, primary=True)],
                    on_click=self.relaunch_app,
                )

    def _resolve_relaunch_paths(self):
        script_path = Path(__file__).resolve()
        current_app = None
        for parent in script_path.parents:
            if parent.suffix == ".app":
                current_app = parent
                break

        candidates = []
        if current_app is not None:
            candidates.append(current_app.parent)
        env_dir = os.environ.get("FILE_CLEANER_PROJECT_DIR", "").strip()
        if env_dir:
            candidates.append(Path(env_dir).expanduser())
        candidates.append(Path.home() / "Documents" / "Python" / "File Cleaner")

        project_root = None
        for cand in candidates:
            if (cand / "release" / "sign_app.sh").is_file() and (cand / "File Cleaner.app").is_dir():
                project_root = cand
                break

        src_app = (project_root / "File Cleaner.app") if project_root is not None else current_app
        sign_script = (project_root / "release" / "sign_app.sh") if project_root is not None else None
        launch_app = current_app if current_app is not None else src_app
        apps_dest = Path("/Applications/File Cleaner.app")
        install_to_apps = bool(
            project_root is not None
            and (
                (launch_app is not None and launch_app == apps_dest)
                or apps_dest.exists()
            )
        )
        return launch_app, src_app, sign_script, install_to_apps

    def relaunch_app(self):
        if getattr(self, "_relaunching", False):
            return
        if not self.project_editor.can_close():
            return
        self._relaunching = True
        self._sync_update_ui()

        launch_app, src_app, sign_script, install_to_apps = self._resolve_relaunch_paths()
        helper_script = r"""
export PATH="/usr/local/bin:/opt/homebrew/bin:/usr/bin:/bin:/usr/sbin:/sbin:${PATH:-}"
OLD_PID="$1"
LAUNCH_APP="$2"
SRC_APP="$3"
SIGN_SCRIPT="$4"
INSTALL_FLAG="$5"

i=0
while (( i < 150 )); do
    if ! kill -0 "$OLD_PID" 2>/dev/null; then
        break
    fi
    sleep 0.1
    i=$((i + 1))
done
sleep 0.25

if [[ -n "$SRC_APP" && -d "$SRC_APP" ]]; then
    LAUNCHER_BIN="$SRC_APP/Contents/MacOS/File Cleaner"
    LAUNCHER_M="$SRC_APP/Contents/Resources/launcher.m"
    GLASS_M="$SRC_APP/Contents/Resources/glass_views.m"
    if [[ -f "$LAUNCHER_M" && -f "$GLASS_M" ]] && command -v clang >/dev/null 2>&1; then
        if [[ ! -f "$LAUNCHER_BIN" || "$LAUNCHER_M" -nt "$LAUNCHER_BIN" || "$GLASS_M" -nt "$LAUNCHER_BIN" ]]; then
            clang -fobjc-arc -O2 \
                -framework AppKit -framework QuickLookThumbnailing \
                -framework UniformTypeIdentifiers -framework QuartzCore \
                "$LAUNCHER_M" "$GLASS_M" -o "$LAUNCHER_BIN" || true
        fi
    fi
    if [[ -n "$SIGN_SCRIPT" && -f "$SIGN_SCRIPT" ]]; then
        if [[ "$INSTALL_FLAG" == "1" ]]; then
            /bin/bash "$SIGN_SCRIPT" --install "$SRC_APP" || true
        else
            /bin/bash "$SIGN_SCRIPT" "$SRC_APP" || true
        fi
    fi
fi

if [[ -n "$LAUNCH_APP" && -d "$LAUNCH_APP" ]]; then
    /usr/bin/open "$LAUNCH_APP" || (sleep 0.5 && /usr/bin/open -n "$LAUNCH_APP")
elif [[ -n "$SRC_APP" && -d "$SRC_APP" ]]; then
    /usr/bin/open "$SRC_APP" || (sleep 0.5 && /usr/bin/open -n "$SRC_APP")
fi
"""
        log_fh = None
        try:
            log_path = Path.home() / "Library" / "Logs" / "FileCleaner-relaunch.log"
            log_path.parent.mkdir(parents=True, exist_ok=True)
            log_fh = open(log_path, "wb")
            subprocess.Popen(
                [
                    "/bin/bash",
                    "-c",
                    helper_script,
                    "file-cleaner-relaunch",
                    str(os.getpid()),
                    str(launch_app) if launch_app is not None else "",
                    str(src_app) if src_app is not None else "",
                    str(sign_script) if sign_script is not None else "",
                    "1" if install_to_apps else "0",
                ],
                stdin=subprocess.DEVNULL,
                stdout=log_fh,
                stderr=subprocess.STDOUT,
                start_new_session=True,
                close_fds=True,
            )
        except Exception:
            self._relaunching = False
            self._sync_update_ui()
            raise
        finally:
            if log_fh is not None:
                try:
                    log_fh.close()
                except OSError:
                    pass

        self.close()
        QTimer.singleShot(0, self.qt_app.quit)

    def closeEvent(self, event):
        if not getattr(self, "_relaunching", False) and not self.project_editor.can_close():
            event.ignore()
            return
        self.closing = True
        self.save_workspace()
        if self.native_timer is not None:
            self.native_timer.stop()
            self.request_inspector_thumbnail(None, self.inspector_generation)
        self.scan_timer.stop()
        self.age_timer.stop()
        if getattr(self, "update_timer", None) is not None:
            self.update_timer.stop()
        if getattr(self, "_pip_save_timer", None) is not None:
            self._pip_save_timer.stop()
        self.close_preview()
        for dlg in list(self.duplicate_dialogs):
            dlg.close()
        if self.cache_cleaner_dialog is not None:
            self.cache_cleaner_dialog.close()
        if self.large_files_dialog is not None:
            self.large_files_dialog.close()
        if self.recent_files_view is not None:
            self.recent_files_view.cancel_scan()
        if getattr(self, "mcp_bridge", None) is not None:
            self.mcp_bridge.stop()
        if self._preview_pip_window is not None:
            self.exit_preview_pip(dock_visible=False)
        for _key, (tab, pip_win, view) in list(self._file_tab_pip_windows.items()):
            self._file_tab_pip_windows.pop(_key, None)
            pip_win.cleanup_pip()
            view.deleteLater()
            pip_win.deleteLater()
        if self.preview_panel is not None:
            self.preview_panel.close()
        if hasattr(self, "project_editor") and self.project_editor is not None and hasattr(self.project_editor, "cleanup_pip_windows"):
            self.project_editor.cleanup_pip_windows()
        if getattr(self, "notifications", None) is not None:
            self.notifications.cleanup()
        if self.browser_panel is not None and hasattr(self.browser_panel, "cleanup"):
            self.browser_panel.cleanup()
        if self.terminal_panel is not None:
            self.terminal_panel.cleanup()
        if self.ai_chat is not None:
            self.ai_chat.close()
        self.publish_ui_state(ui_open=False)
        if self.active_scan:
            self.active_scan.cancelled.set()
        self.scanner.cache.save()
        self.folder_access.close()
        event.accept()


class _FileCleanerApp(QApplication):
    """QApplication subclass that intercepts app-level Quit without installing an event filter."""

    def __init__(self, argv):
        super().__init__(argv)
        self.on_app_quit_event = None

    def event(self, ev):
        if ev.type() == QEvent.Type.Quit and callable(self.on_app_quit_event):
            self.on_app_quit_event()
        return super().event(ev)


if __name__ == "__main__":
    _CDP_PORT = configure_qtwebengine_remote_debugging()
    QApplication.setAttribute(Qt.ApplicationAttribute.AA_ShareOpenGLContexts, True)
    qt_app = _FileCleanerApp(sys.argv)
    qt_app.setApplicationName("File Cleaner")
    qt_app.setQuitOnLastWindowClosed(True)
    if unlock_at_launch(qt_app):
        try:
            window = FileCleaner(qt_app)
            window.show()
        except Exception:
            import traceback
            tb = traceback.format_exc()
            try:
                crash_log = Path.home() / "Library" / "Logs" / "FileCleaner-startup.log"
                crash_log.parent.mkdir(parents=True, exist_ok=True)
                crash_log.write_text(tb, encoding="utf-8")
            except OSError:
                pass
            QMessageBox.critical(None, "File Cleaner couldn’t open", tb)
            sys.exit(1)
        sys.exit(qt_app.exec())
    sys.exit(0)
