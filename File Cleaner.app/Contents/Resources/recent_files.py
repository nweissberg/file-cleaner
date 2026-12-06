"""Native Recent Files view for File Cleaner's sidebar navigator.

Matches File Cleaner's folder table (`fileTable="true"`, `#FileTree`) and uses
File Cleaner's own path bar, filter input, refresh button, and footer status bar
so Recents looks and behaves identically to every other folder in the app.
"""

from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime
import heapq
import os
from pathlib import Path
from queue import Empty, SimpleQueue
import subprocess
import sys
from threading import Event, Thread
from time import time

from PySide6.QtCore import QFileInfo, QMimeData, QSize, Qt, QTimer, QUrl
from PySide6.QtGui import QDesktopServices
from PySide6.QtWidgets import (
    QAbstractItemView,
    QApplication,
    QFileIconProvider,
    QFrame,
    QHeaderView,
    QLabel,
    QMenu,
    QTreeWidget,
    QTreeWidgetItem,
    QVBoxLayout,
    QWidget,
)

from preview_renderers import file_kind
from storage import format_size
from ui_widgets import natural_name


ROLE_PATH = Qt.ItemDataRole.UserRole
ROLE_MTIME = Qt.ItemDataRole.UserRole + 1
ROLE_SIZE = Qt.ItemDataRole.UserRole + 2

MAX_RECENT_RESULTS = 250

TIMEFRAME_OPTIONS = (
    (1, "Today"),
    (7, "Last 7 Days"),
    (30, "Last 30 Days"),
    (0, "All Recent"),
)

COLUMNS = (
    ("name", "Name"),
    ("kind", "Kind"),
    ("size", "Size"),
    ("modified", "Date modified"),
    ("location", "Location"),
)

FALLBACK_FOLDERS = (
    "Downloads",
    "Desktop",
    "Documents",
    "Pictures",
    "Movies",
    "Music",
)

SKIP_DIR_NAMES = frozenset({
    "Library",
    "node_modules",
    ".git",
    ".next",
    "__pycache__",
    ".Trash",
    ".cache",
    ".npm",
    ".cargo",
    ".Spotlight-V100",
    ".fseventsd",
})


@dataclass(slots=True)
class RecentFileEntry:
    path: Path
    name: str
    folder: str
    kind: str
    size: int
    modified: float


def _format_date(ts: float | None) -> str:
    if ts is None:
        return "—"
    try:
        return datetime.fromtimestamp(ts).strftime("%d %b %Y  %H:%M")
    except (OSError, OverflowError, ValueError):
        return "—"


def _relative_folder(path: Path, home: Path) -> str:
    parent = path.parent
    if parent == home:
        return "~"
    try:
        rel = parent.relative_to(home)
        return f"~/{rel.as_posix()}"
    except ValueError:
        return str(parent)


def _should_skip_path(path: Path, home: Path) -> bool:
    try:
        parts = path.relative_to(home).parts
    except ValueError:
        parts = path.parts
    for part in parts[:-1]:
        if part.startswith(".") or part in SKIP_DIR_NAMES:
            return True
    name = path.name
    if not name or name.startswith("."):
        return True
    return False


def _query_spotlight_recent(home: Path, days: int, cancel: Event) -> list[Path]:
    if sys.platform != "darwin":
        return []
    lookback = days if days > 0 else 180
    query = (
        f"kMDItemFSContentChangeDate >= $time.today(-{lookback}) "
        f"&& kMDItemContentTypeTree != 'public.folder'"
    )
    try:
        proc = subprocess.Popen(
            ["mdfind", "-onlyin", str(home), query],
            stdout=subprocess.PIPE,
            stderr=subprocess.DEVNULL,
            text=True,
        )
    except OSError:
        return []

    paths: list[Path] = []
    try:
        assert proc.stdout is not None
        for line in proc.stdout:
            if cancel.is_set():
                proc.terminate()
                return []
            raw = line.strip()
            if not raw:
                continue
            p = Path(raw)
            if _should_skip_path(p, home):
                continue
            paths.append(p)
            if len(paths) >= 2500:
                break
        proc.wait(timeout=4)
    except Exception:
        try:
            proc.terminate()
        except Exception:
            pass
    return paths


def _fallback_scan_recent(home: Path, cancel: Event) -> list[Path]:
    found: list[Path] = []
    roots = [home / name for name in FALLBACK_FOLDERS if (home / name).is_dir()]
    roots.append(home)
    seen_dirs: set[Path] = set()

    def walk(directory: Path, depth: int):
        if cancel.is_set() or depth < 0 or directory in seen_dirs:
            return
        seen_dirs.add(directory)
        try:
            with os.scandir(directory) as it:
                for entry in it:
                    if cancel.is_set():
                        return
                    name = entry.name
                    if name.startswith(".") or name in SKIP_DIR_NAMES:
                        continue
                    try:
                        if entry.is_symlink():
                            continue
                        if entry.is_file(follow_symlinks=False):
                            found.append(Path(entry.path))
                        elif entry.is_dir(follow_symlinks=False) and depth > 0:
                            if not name.endswith(".app"):
                                walk(Path(entry.path), depth - 1)
                    except OSError:
                        continue
        except OSError:
            return

    for root in roots:
        walk(root, 0 if root == home else 2)
    return found


def collect_recent_files(home: Path, days: int, cancel: Event) -> list[RecentFileEntry]:
    cutoff = (time() - days * 86400) if days > 0 else 0.0
    candidates = _query_spotlight_recent(home, days, cancel)
    if cancel.is_set():
        return []
    if len(candidates) < 25:
        seen = set(candidates)
        for p in _fallback_scan_recent(home, cancel):
            if p not in seen:
                candidates.append(p)
                seen.add(p)
    if cancel.is_set():
        return []

    heap: list[tuple[float, str, RecentFileEntry]] = []
    seen_paths: set[str] = set()
    for path in candidates:
        if cancel.is_set():
            return []
        key = str(path)
        if key in seen_paths:
            continue
        seen_paths.add(key)
        try:
            st = path.lstat()
        except OSError:
            continue
        if not os.path.isfile(path):
            continue
        mtime = float(st.st_mtime)
        if cutoff and mtime < cutoff:
            continue
        entry = RecentFileEntry(
            path=path,
            name=path.name,
            folder=_relative_folder(path, home),
            kind=file_kind(path.name, "file"),
            size=int(st.st_size),
            modified=mtime,
        )
        item = (mtime, key, entry)
        if len(heap) < MAX_RECENT_RESULTS:
            heapq.heappush(heap, item)
        elif mtime > heap[0][0]:
            heapq.heapreplace(heap, item)

    heap.sort(key=lambda t: t[0], reverse=True)
    return [t[2] for t in heap]


class _NativeRecentTree(QTreeWidget):
    """QTreeWidget styled identically to FileTreeWidget with file drag-out support."""

    def __init__(self, parent=None):
        super().__init__(parent)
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
        self.setDragEnabled(True)
        self.setDragDropMode(QAbstractItemView.DragDropMode.DragOnly)

    def mimeTypes(self) -> list[str]:
        return ["text/uri-list"]

    def mimeData(self, items) -> QMimeData:
        mime = QMimeData()
        urls: list[QUrl] = []
        seen: set[str] = set()
        for item in items:
            raw = item.data(0, ROLE_PATH)
            if raw and raw not in seen:
                seen.add(raw)
                urls.append(QUrl.fromLocalFile(raw))
        mime.setUrls(urls)
        return mime


class RecentFilesWidget(QWidget):
    """Native Recent Files table inheriting File Cleaner's exact folder UI & QSS."""

    def __init__(self, browser, parent=None):
        super().__init__(parent)
        self.browser = browser
        self.setObjectName("RecentFilesView")
        self._days = 30
        self._entries: list[RecentFileEntry] = []
        self._scanning = False
        self._cancel: Event | None = None
        self._queue: SimpleQueue = SimpleQueue()
        self._icon_provider = QFileIconProvider()
        self._sort_col = "modified"
        self._sort_desc = True

        root = QVBoxLayout(self)
        root.setContentsMargins(0, 0, 0, 0)
        root.setSpacing(0)

        self.tree = _NativeRecentTree(self)
        self.tree.setColumnCount(len(COLUMNS))
        header = self.tree.header()
        header.setSectionsClickable(True)
        header.setHighlightSections(False)
        header.setStretchLastSection(False)
        header.setSectionResizeMode(QHeaderView.ResizeMode.Interactive)
        header.setSectionResizeMode(0, QHeaderView.ResizeMode.Stretch)
        self.tree.setColumnWidth(1, 115)
        self.tree.setColumnWidth(2, 92)
        self.tree.setColumnWidth(3, 148)
        self.tree.setColumnWidth(4, 175)
        header.sectionClicked.connect(self._on_header_clicked)
        self.tree.itemSelectionChanged.connect(self._on_selection_changed)
        self.tree.itemDoubleClicked.connect(self._on_double_clicked)
        self.tree.customContextMenuRequested.connect(self._show_context_menu)
        root.addWidget(self.tree, 1)

        # Native Empty / Scanning overlay matching File Cleaner's #EmptyOverlay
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
        empty_layout.addWidget(self.empty_title)
        empty_layout.addWidget(self.empty_detail)
        self.empty_overlay.hide()

        self._poll_timer = QTimer(self)
        self._poll_timer.setInterval(60)
        self._poll_timer.timeout.connect(self._poll_results)

        self._update_headings()

    def resizeEvent(self, event):
        super().resizeEvent(event)
        self._layout_empty_overlay()

    def _layout_empty_overlay(self):
        vp = self.tree.viewport()
        if vp is not None:
            self.empty_overlay.setGeometry(vp.rect())

    def sync_tabs_visible(self, visible: bool):
        if self.tree.property("tabsVisible") != visible:
            self.tree.setProperty("tabsVisible", visible)
            self.tree.style().unpolish(self.tree)
            self.tree.style().polish(self.tree)

    def apply_theme(self):
        # Inherits File Cleaner's exact #FileTree / QTreeWidget[fileTable="true"] QSS.
        self.tree.style().unpolish(self.tree)
        self.tree.style().polish(self.tree)

    def timeframe_label(self) -> str:
        for days, label in TIMEFRAME_OPTIONS:
            if days == self._days:
                return label
        return "Recent"

    def set_timeframe(self, days: int):
        if days == self._days and self._entries:
            return
        self._days = days
        self.refresh()

    def refresh(self):
        self.cancel_scan()
        cancel = Event()
        self._cancel = cancel
        self._scanning = True
        self._update_empty_overlay()
        self._update_browser_status()
        home = self.browser.home
        days = self._days

        def worker():
            entries = collect_recent_files(home, days, cancel)
            if not cancel.is_set():
                self._queue.put((cancel, entries))

        Thread(target=worker, name="recent-files-scan", daemon=True).start()
        if not self._poll_timer.isActive():
            self._poll_timer.start()

    def cancel_scan(self):
        self._scanning = False
        if self._cancel is not None:
            self._cancel.set()
            self._cancel = None
        if self._poll_timer.isActive():
            self._poll_timer.stop()

    def _poll_results(self):
        latest = None
        while True:
            try:
                token, entries = self._queue.get_nowait()
            except Empty:
                break
            if token is self._cancel:
                latest = entries
        if latest is not None:
            self._entries = latest
            self._scanning = False
            self._poll_timer.stop()
            self.render_rows()

    def _update_headings(self):
        labels = []
        for col_key, title in COLUMNS:
            indicator = ("  ▾" if self._sort_desc else "  ▴") if col_key == self._sort_col else ""
            labels.append(title + indicator)
        self.tree.setHeaderLabels(labels)

    def _on_header_clicked(self, col_index: int):
        if not (0 <= col_index < len(COLUMNS)):
            return
        col_key = COLUMNS[col_index][0]
        if col_key == self._sort_col:
            self._sort_desc = not self._sort_desc
        else:
            self._sort_col = col_key
            self._sort_desc = col_key in {"size", "modified"}
        self._update_headings()
        self.render_rows()

    def _current_filter(self) -> str:
        filter_entry = getattr(self.browser, "filter_entry", None)
        if filter_entry is None:
            return ""
        return filter_entry.text().strip().casefold()

    def render_rows(self):
        query = self._current_filter()
        filtered = [
            e for e in self._entries
            if not query
            or query in e.name.casefold()
            or query in e.folder.casefold()
            or query in e.kind.casefold()
        ]

        col = self._sort_col
        if col == "name":
            filtered.sort(key=lambda e: natural_name(e.name), reverse=self._sort_desc)
        elif col == "kind":
            filtered.sort(key=lambda e: (e.kind.casefold(), -e.modified), reverse=self._sort_desc)
        elif col == "size":
            filtered.sort(key=lambda e: e.size, reverse=self._sort_desc)
        elif col == "location":
            filtered.sort(key=lambda e: (e.folder.casefold(), -e.modified), reverse=self._sort_desc)
        else:
            filtered.sort(key=lambda e: e.modified, reverse=self._sort_desc)

        self.tree.setUpdatesEnabled(False)
        try:
            self.tree.clear()
            for entry in filtered:
                row = QTreeWidgetItem([
                    entry.name,
                    entry.kind,
                    format_size(entry.size),
                    _format_date(entry.modified),
                    entry.folder,
                ])
                row.setData(0, ROLE_PATH, str(entry.path))
                row.setData(0, ROLE_MTIME, entry.modified)
                row.setData(0, ROLE_SIZE, entry.size)
                row.setToolTip(0, str(entry.path))
                row.setToolTip(4, str(entry.path.parent))
                row.setTextAlignment(2, Qt.AlignmentFlag.AlignRight | Qt.AlignmentFlag.AlignVCenter)
                row.setTextAlignment(3, Qt.AlignmentFlag.AlignCenter)
                try:
                    row.setIcon(0, self._icon_provider.icon(QFileInfo(str(entry.path))))
                except Exception:
                    pass
                self.tree.addTopLevelItem(row)
        finally:
            self.tree.setUpdatesEnabled(True)

        self._update_empty_overlay()
        self._update_browser_status()

    def _update_empty_overlay(self):
        self._layout_empty_overlay()
        if self._scanning and not self._entries:
            self.empty_title.setText("Loading recent files…")
            self.empty_detail.setText(f"Scanning recently modified files ({self.timeframe_label().lower()}).")
            self.empty_overlay.show()
            return
        if self.tree.topLevelItemCount() == 0:
            if self._current_filter():
                self.empty_title.setText("No matching recent files")
                self.empty_detail.setText("Try clearing the filter or choosing a wider timeframe from the context menu.")
            else:
                self.empty_title.setText("No recent files found")
                self.empty_detail.setText(f"No files modified in {self.timeframe_label().lower()}.")
            self.empty_overlay.show()
            return
        self.empty_overlay.hide()

    def _update_browser_status(self):
        if not getattr(self.browser, "_recent_files_active", False):
            return
        status_label = getattr(self.browser, "status_label", None)
        if status_label is None:
            return
        if self._scanning and not self._entries:
            status_label.setText("Reading recent files…")
            return
        shown = self.tree.topLevelItemCount()
        total = len(self._entries)
        label = f"{shown:,} {'item' if shown == 1 else 'items'}"
        if shown != total:
            label = f"{shown:,} of {total:,} items"
        total_bytes = sum(
            int(self.tree.topLevelItem(i).data(0, ROLE_SIZE) or 0)
            for i in range(shown)
        )
        if shown:
            label = f"{label} ({format_size(total_bytes)})"
        parts = [label]
        selected_items = self.tree.selectedItems()
        if selected_items:
            sel_bytes = sum(int(it.data(0, ROLE_SIZE) or 0) for it in selected_items)
            parts.append(f"{len(selected_items):,} selected ({format_size(sel_bytes)})")
        parts.append(f"Recents · {self.timeframe_label()}")
        if self._scanning:
            parts.append("Refreshing…")
        status_label.setText("  ·  ".join(parts))

    def selected_paths(self) -> list[Path]:
        paths: list[Path] = []
        for item in self.tree.selectedItems():
            raw = item.data(0, ROLE_PATH)
            if raw:
                paths.append(Path(raw))
        return paths

    def _on_selection_changed(self):
        self._update_browser_status()
        paths = self.selected_paths()
        if len(paths) == 1 and hasattr(self.browser, "is_preview_active") and self.browser.is_preview_active():
            self.browser.preview_panel.preview_item(paths[0])

    def _on_double_clicked(self, item: QTreeWidgetItem, _col: int):
        raw = item.data(0, ROLE_PATH)
        if not raw:
            return
        QDesktopServices.openUrl(QUrl.fromLocalFile(raw))

    def _show_context_menu(self, pos):
        item = self.tree.itemAt(pos)
        if item is not None and not item.isSelected():
            self.tree.clearSelection()
            item.setSelected(True)
        paths = self.selected_paths()
        menu = QMenu(self)
        if paths:
            first = paths[0]
            menu.addAction("Open", lambda: QDesktopServices.openUrl(QUrl.fromLocalFile(str(first))))
            menu.addAction("Preview", lambda: self.browser.preview_external_file(first))
            menu.addAction("Reveal in File Cleaner", lambda: self.browser.reveal_in_browser(first))
            if sys.platform == "darwin":
                menu.addAction("Reveal in Finder", lambda: subprocess.Popen(["open", "-R", str(first)]))
            menu.addSeparator()
            menu.addAction("Copy Path", lambda: QApplication.clipboard().setText("\n".join(str(p) for p in paths)))
            if hasattr(self.browser, "trash_paths"):
                menu.addSeparator()
                menu.addAction("Move to Trash", lambda: self._trash_selected(paths))
            menu.addSeparator()

        tf_menu = menu.addMenu(f"Timeframe ({self.timeframe_label()})")
        for days, label in TIMEFRAME_OPTIONS:
            act = tf_menu.addAction(label, lambda d=days: self.set_timeframe(d))
            act.setCheckable(True)
            act.setChecked(days == self._days)
        menu.addAction("Refresh", self.refresh)

        menu.exec(self.tree.viewport().mapToGlobal(pos))
        menu.deleteLater()

    def _trash_selected(self, paths: list[Path]):
        if hasattr(self.browser, "trash_paths"):
            self.browser.trash_paths(paths)
            QTimer.singleShot(350, self.refresh)
