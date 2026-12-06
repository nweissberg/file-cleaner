"""Find large files anywhere on this Mac and review them in a sortable list.

The table uses the same columns and header sorting as the file explorer:
Name, Kind, Size, Last opened, Date modified, and Last scanned, plus Location
so files from different folders stay identifiable.
"""

from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime
import heapq
import os
from pathlib import Path
from queue import Empty, SimpleQueue
import stat
import sys
from threading import Event, Thread
from time import monotonic, time

from PySide6.QtCore import QFileInfo, QSize, Qt, QTimer
from PySide6.QtGui import QKeySequence, QShortcut
from PySide6.QtWidgets import (
    QAbstractItemView,
    QApplication,
    QComboBox,
    QDialog,
    QFileIconProvider,
    QFrame,
    QHBoxLayout,
    QHeaderView,
    QLabel,
    QLineEdit,
    QMenu,
    QProgressBar,
    QSizePolicy,
    QStackedWidget,
    QTreeWidget,
    QTreeWidgetItem,
    QVBoxLayout,
    QWidget,
)

from preview_renderers import file_kind
from skeleton import SkeletonListPlaceholder
from storage import format_size
from ui_widgets import ResponsiveBarController, ResponsiveButton, natural_name


DATA_VOLUME = Path("/System/Volumes/Data")
MNT_LOCAL = 0x00001000
MAX_RESULTS = 5000
DEFAULT_MIN_BYTES = 100 * 1000 * 1000

SIZE_CHOICES = (
    (50 * 1000 * 1000, "50 MB"),
    (100 * 1000 * 1000, "100 MB"),
    (500 * 1000 * 1000, "500 MB"),
    (1000 ** 3, "1 GB"),
    (5 * 1000 ** 3, "5 GB"),
    (10 * 1000 ** 3, "10 GB"),
)

# Metadata and backup trees that are not useful file-by-file cleanup targets.
SKIP_DIR_NAMES = frozenset({
    ".Spotlight-V100",
    ".fseventsd",
    ".DocumentRevisions-V100",
    ".TemporaryItems",
    "Backups.backupdb",
    ".MobileBackups",
})

COLUMNS = (
    ("name", "Name"),
    ("location", "Location"),
    ("kind", "Kind"),
    ("size", "Size"),
    ("opened", "Last opened"),
    ("date", "Date modified"),
    ("scan", "Last scanned"),
)

ROLE_PATH = Qt.ItemDataRole.UserRole
ROLE_SCANNED = Qt.ItemDataRole.UserRole + 1


def _timestamp(value) -> float | None:
    try:
        value = float(value)
    except (TypeError, ValueError):
        return None
    if value <= 0:
        return None
    return value


def date_text(timestamp) -> str:
    if timestamp is None:
        return "—"
    try:
        return datetime.fromtimestamp(timestamp).strftime("%d %b %Y  %H:%M")
    except (OSError, OverflowError, ValueError):
        return "—"


def scan_age_text(timestamp, now) -> str:
    if timestamp is None:
        return "—"
    elapsed = max(0, now - timestamp)
    day = 86400
    for unit, seconds in (
        ("y", 365 * day), ("mo", 30 * day), ("w", 7 * day),
        ("d", day), ("h", 3600), ("m", 60),
    ):
        if elapsed >= seconds:
            return f"{int(elapsed // seconds)}{unit} ago"
    return f"{int(elapsed)}s ago"


def _short_path(path: str, limit: int = 72) -> str:
    if len(path) <= limit:
        return path
    return "…" + path[-(limit - 1):]


def _root_label(path: Path) -> str:
    if path == DATA_VOLUME or path == Path("/"):
        return "Startup disk"
    return path.name or str(path)


def system_scan_roots() -> list[Path]:
    """Local disks to search. Skips network volumes so a stalled share cannot hang the scan."""
    if sys.platform != "darwin":
        home = Path.home()
        return [home] if home.is_dir() else [Path("/")]

    roots: list[Path] = []
    if DATA_VOLUME.is_dir():
        roots.append(DATA_VOLUME)
    elif Path("/").is_dir():
        roots.append(Path("/"))

    try:
        data_dev = os.stat(roots[0]).st_dev if roots else None
    except OSError:
        data_dev = None

    volumes = Path("/Volumes")
    if not volumes.is_dir():
        return roots
    try:
        entries = list(os.scandir(volumes))
    except OSError:
        return roots
    for entry in entries:
        if entry.is_symlink():
            continue
        path = Path(entry.path)
        try:
            if not entry.is_dir(follow_symlinks=False):
                continue
            st = entry.stat(follow_symlinks=False)
        except OSError:
            continue
        if data_dev is not None and st.st_dev == data_dev:
            continue
        try:
            flags = os.statvfs(path).f_flag
        except (OSError, AttributeError):
            flags = MNT_LOCAL
        if not (flags & MNT_LOCAL):
            continue
        roots.append(path)
    return roots


@dataclass(frozen=True)
class LargeFile:
    path: Path
    name: str
    location: str
    kind: str
    size: int
    accessed: float | None
    modified: float | None
    scanned_at: float


@dataclass(frozen=True)
class ScanProgress:
    files_seen: int
    large_count: int
    unreadable: int
    current: str


@dataclass(frozen=True)
class ScanComplete:
    files: tuple
    files_seen: int
    unreadable: int
    elapsed: float
    cancelled: bool
    capped: bool
    min_bytes: int


class LargeFileScanner:
    """Walk local disks and keep regular files at or above a size floor."""

    def __init__(self, roots: list[Path], min_bytes: int):
        self.roots = roots
        self.min_bytes = max(0, int(min_bytes))
        self.cancel = Event()
        self.queue: SimpleQueue = SimpleQueue()
        self._thread = Thread(target=self._run, name="Large File Scan", daemon=True)

    def start(self) -> None:
        self._thread.start()

    def stop(self) -> None:
        self.cancel.set()

    def _run(self) -> None:
        started = monotonic()
        heap: list[tuple[int, int, LargeFile]] = []
        seq = 0
        seen_dirs: set[tuple[int, int]] = set()
        seen_files: set[tuple[int, int]] = set()
        files_seen = 0
        unreadable = 0
        capped = False
        last_emit = 0.0
        current = ""

        def emit_progress(force: bool = False) -> None:
            nonlocal last_emit
            now = monotonic()
            if not force and now - last_emit < 0.25:
                return
            last_emit = now
            self.queue.put(ScanProgress(files_seen, len(heap), unreadable, current))

        stack: list[tuple[str, int]] = []
        for root in self.roots:
            try:
                st = os.lstat(root)
            except OSError:
                unreadable += 1
                continue
            if stat.S_ISLNK(st.st_mode) or not stat.S_ISDIR(st.st_mode):
                continue
            key = (st.st_dev, st.st_ino)
            if key in seen_dirs:
                continue
            seen_dirs.add(key)
            stack.append((str(root), st.st_dev))

        while stack and not self.cancel.is_set():
            current, dev = stack.pop()
            emit_progress()
            try:
                iterator = os.scandir(current)
            except OSError:
                unreadable += 1
                continue
            with iterator:
                for entry in iterator:
                    if self.cancel.is_set():
                        break
                    try:
                        st = entry.stat(follow_symlinks=False)
                    except OSError:
                        unreadable += 1
                        continue
                    mode = st.st_mode
                    if stat.S_ISLNK(mode):
                        continue
                    if stat.S_ISDIR(mode):
                        if st.st_dev != dev or entry.name in SKIP_DIR_NAMES:
                            continue
                        key = (st.st_dev, st.st_ino)
                        if key in seen_dirs:
                            continue
                        seen_dirs.add(key)
                        stack.append((entry.path, dev))
                        continue
                    if not stat.S_ISREG(mode):
                        continue
                    files_seen += 1
                    if st.st_size < self.min_bytes:
                        continue
                    key = (st.st_dev, st.st_ino)
                    if key in seen_files:
                        continue
                    seen_files.add(key)
                    path = Path(entry.path)
                    item = LargeFile(
                        path=path,
                        name=entry.name or path.name,
                        location=str(path.parent),
                        kind=file_kind(entry.name, "File"),
                        size=int(st.st_size),
                        accessed=_timestamp(getattr(st, "st_atime", None)),
                        modified=_timestamp(getattr(st, "st_mtime", None)),
                        scanned_at=time(),
                    )
                    seq += 1
                    if len(heap) < MAX_RESULTS:
                        heapq.heappush(heap, (item.size, seq, item))
                    elif item.size > heap[0][0]:
                        heapq.heapreplace(heap, (item.size, seq, item))
                        capped = True
                    else:
                        capped = True

        files = tuple(entry for _size, _seq, entry in heap)
        self.queue.put(ScanComplete(
            files=files,
            files_seen=files_seen,
            unreadable=unreadable,
            elapsed=monotonic() - started,
            cancelled=self.cancel.is_set(),
            capped=capped and len(files) >= MAX_RESULTS,
            min_bytes=self.min_bytes,
        ))


class LargeFilesDialog(QDialog):
    """Window listing large files from local disks, sorted like the file explorer."""

    def __init__(self, browser):
        super().__init__(browser)
        self.browser = browser
        self.scanner: LargeFileScanner | None = None
        self.files: list[LargeFile] = []
        self.sort_column = "size"
        self.descending = True
        self._columns_sized = False
        self._scan_summary = ""
        self._rows: dict[str, QTreeWidgetItem] = {}
        self.icons = QFileIconProvider()

        self.setWindowFlag(Qt.WindowType.Window, True)
        self.setAttribute(Qt.WidgetAttribute.WA_DeleteOnClose, True)
        self.setWindowTitle("Large Files")
        self.resize(1180, 700)
        self.setMinimumSize(860, 500)

        self._build_ui()
        self._bind_shortcuts()
        self.apply_theme()

        self.poll_timer = QTimer(self)
        self.poll_timer.timeout.connect(self._poll_scanner)
        self.age_timer = QTimer(self)
        self.age_timer.timeout.connect(self._refresh_scan_ages)
        self.age_timer.start(30_000)

        self.start_scan()

    def _build_ui(self) -> None:
        self._responsive_buttons = []
        self._bar_controllers = []
        root = QVBoxLayout(self)
        root.setContentsMargins(16, 14, 16, 14)
        root.setSpacing(10)

        header_bar = QWidget(self)
        header = QHBoxLayout(header_bar)
        header.setContentsMargins(0, 0, 0, 0)
        header.setSpacing(10)

        title_col = QVBoxLayout()
        title_col.setSpacing(2)
        self.title_label = QLabel("Large Files", header_bar)
        self.title_label.setObjectName("BigTitle")
        self.path_label = QLabel("", header_bar)
        self.path_label.setObjectName("BigSubtitle")
        self.path_label.setTextInteractionFlags(Qt.TextInteractionFlag.TextSelectableByMouse)
        title_col.addWidget(self.title_label)
        title_col.addWidget(self.path_label)
        header.addLayout(title_col, 1)

        self.scan_btn = self._make_btn("Stop Scan", self._scan_or_stop, icon_name="stop")
        header.addWidget(self.scan_btn, 0, Qt.AlignmentFlag.AlignTop)
        root.addWidget(header_bar)
        self._bar_controllers.append(
            ResponsiveBarController(header_bar, [self.scan_btn], reserve_width=280, spacing=10, margins=0)
        )

        self.summary_frame = QFrame(self)
        self.summary_frame.setObjectName("BigCard")
        sum_layout = QVBoxLayout(self.summary_frame)
        sum_layout.setContentsMargins(12, 9, 12, 9)
        sum_layout.setSpacing(6)
        sum_top = QHBoxLayout()
        sum_top.setSpacing(8)
        self.summary_label = QLabel("Preparing scan…", self.summary_frame)
        self.summary_label.setObjectName("BigSummary")
        self.percent_label = QLabel("", self.summary_frame)
        self.percent_label.setObjectName("BigPercent")
        self.percent_label.hide()
        self.verify_badge = QLabel("", self.summary_frame)
        self.verify_badge.setObjectName("BigBadge")
        sum_top.addWidget(self.summary_label, 1)
        sum_top.addWidget(self.percent_label, 0)
        sum_top.addWidget(self.verify_badge, 0)
        sum_layout.addLayout(sum_top)
        self.progress_bar = self._progress_bar()
        sum_layout.addWidget(self.progress_bar)
        root.addWidget(self.summary_frame)

        toolbar_bar = QWidget(self)
        toolbar = QHBoxLayout(toolbar_bar)
        toolbar.setContentsMargins(0, 0, 0, 0)
        toolbar.setSpacing(8)
        self.filter_entry = QLineEdit(toolbar_bar)
        self.filter_entry.setPlaceholderText("Filter by name, folder, or kind…")
        self.filter_entry.setClearButtonEnabled(True)
        self.filter_entry.textChanged.connect(self._render_tree)
        toolbar.addWidget(self.filter_entry, 1)
        size_lbl = QLabel("At least:", toolbar_bar)
        size_lbl.setObjectName("BigMuted")
        self.size_combo = QComboBox(toolbar_bar)
        self.size_combo.setObjectName("BigCombo")
        for amount, label in SIZE_CHOICES:
            self.size_combo.addItem(label, amount)
        default_index = next(
            (i for i, (amount, _label) in enumerate(SIZE_CHOICES) if amount == DEFAULT_MIN_BYTES),
            1,
        )
        self.size_combo.setCurrentIndex(default_index)
        self.size_combo.currentIndexChanged.connect(self._on_min_size_changed)
        toolbar.addWidget(size_lbl)
        toolbar.addWidget(self.size_combo)
        root.addWidget(toolbar_bar)
        self._update_badge()

        self.table_frame = QFrame(self)
        self.table_frame.setObjectName("BigTableFrame")
        table_layout = QVBoxLayout(self.table_frame)
        table_layout.setContentsMargins(1, 1, 1, 1)
        table_layout.setSpacing(0)
        self.results_stack = QStackedWidget(self.table_frame)
        self.skeleton_placeholder = SkeletonListPlaceholder(rows=10, app=self.browser, parent=self.results_stack)
        self.results_stack.addWidget(self.skeleton_placeholder)

        self.tree = QTreeWidget(self.results_stack)
        self.tree.setObjectName("BigTree")
        self.tree.setColumnCount(len(COLUMNS))
        self.tree.setHeaderLabels([label for _key, label in COLUMNS])
        self.tree.setAlternatingRowColors(True)
        self.tree.setSelectionMode(QAbstractItemView.SelectionMode.ExtendedSelection)
        self.tree.setSelectionBehavior(QAbstractItemView.SelectionBehavior.SelectRows)
        self.tree.setUniformRowHeights(True)
        self.tree.setSortingEnabled(False)
        self.tree.setIconSize(QSize(16, 16))
        self.tree.setContextMenuPolicy(Qt.ContextMenuPolicy.CustomContextMenu)
        self.tree.setFrameShape(QFrame.Shape.NoFrame)
        self.tree.setIndentation(0)
        header = self.tree.header()
        header.setSectionsClickable(True)
        header.setSortIndicatorShown(False)
        header.setHighlightSections(False)
        header.setStretchLastSection(True)
        header.setSectionResizeMode(QHeaderView.ResizeMode.Interactive)
        header.sectionClicked.connect(self._header_clicked)
        self.tree.itemSelectionChanged.connect(self._selection_changed)
        self.tree.itemDoubleClicked.connect(lambda *_args: self.preview_selection())
        self.tree.customContextMenuRequested.connect(self._show_context_menu)
        self.results_stack.addWidget(self.tree)
        table_layout.addWidget(self.results_stack)
        root.addWidget(self.table_frame, 1)

        self.details_frame = QFrame(self)
        self.details_frame.setObjectName("BigCard")
        details_layout = QVBoxLayout(self.details_frame)
        details_layout.setContentsMargins(12, 8, 12, 8)
        self.details_primary = QLabel("Select a file to preview it, reveal it, or move it to Trash.", self.details_frame)
        self.details_primary.setObjectName("BigDetail")
        self.details_primary.setTextInteractionFlags(Qt.TextInteractionFlag.TextSelectableByMouse)
        details_layout.addWidget(self.details_primary)
        root.addWidget(self.details_frame)

        footer_bar = QWidget(self)
        footer = QHBoxLayout(footer_bar)
        footer.setContentsMargins(0, 0, 0, 0)
        footer.setSpacing(6)
        self.status_label = QLabel("", footer_bar)
        self.status_label.setObjectName("BigMuted")
        self.status_label.setSizePolicy(QSizePolicy.Policy.Expanding, QSizePolicy.Policy.Preferred)
        self.preview_btn = self._make_btn("Preview", self.preview_selection, icon_name="preview")
        self.open_folder_btn = self._make_btn("Show in File Cleaner", self.show_in_browser, icon_name="folder")
        self.reveal_btn = self._make_btn("Reveal in Finder", self.reveal_selection, icon_name="finder")
        self.trash_btn = self._make_btn("Move to Trash", self.trash_selection, role="danger", icon_name="trash")
        for btn in (self.preview_btn, self.open_folder_btn, self.reveal_btn, self.trash_btn):
            btn.setEnabled(False)
        footer.addWidget(self.status_label, 1)
        footer.addWidget(self.preview_btn)
        footer.addWidget(self.open_folder_btn)
        footer.addWidget(self.reveal_btn)
        footer.addWidget(self.trash_btn)
        root.addWidget(footer_bar)
        self._bar_controllers.append(
            ResponsiveBarController(
                footer_bar,
                [self.preview_btn, self.open_folder_btn, self.reveal_btn, self.trash_btn],
                reserve_width=180,
                spacing=6,
                margins=0,
                mode="progressive",
            )
        )

    def _progress_bar(self):
        bar = QProgressBar(self.summary_frame)
        bar.setObjectName("BigProgress")
        bar.setTextVisible(False)
        bar.setFixedHeight(6)
        bar.setRange(0, 0)
        return bar

    def _make_btn(self, text: str, slot, role: str = "tool", icon_name: str | None = None) -> ResponsiveButton:
        btn = ResponsiveButton(text, icon_name=icon_name, parent=self)
        btn.setProperty("role", role)
        if icon_name:
            self._responsive_buttons.append(btn)
        btn.clicked.connect(slot)
        return btn

    def _bind_shortcuts(self) -> None:
        QShortcut(QKeySequence("Ctrl+F"), self).activated.connect(self.filter_entry.setFocus)
        QShortcut(QKeySequence("Ctrl+C"), self).activated.connect(self.copy_selected_paths)
        QShortcut(QKeySequence(Qt.Key.Key_Space), self.tree).activated.connect(self.preview_selection)
        QShortcut(QKeySequence("Ctrl+Backspace"), self.tree).activated.connect(self.trash_selection)

    def _min_bytes(self) -> int:
        value = self.size_combo.currentData()
        return int(value) if value else DEFAULT_MIN_BYTES

    def _update_badge(self) -> None:
        self.verify_badge.setText(f"{format_size(self._min_bytes())}+  ·  Any file type")

    def _on_min_size_changed(self) -> None:
        self._update_badge()
        self.start_scan()

    def apply_theme(self) -> None:
        c = self.browser.colors
        self.setStyleSheet(f"""
            QDialog {{
                background: {c["window"]};
                color: {c["text"]};
            }}
            #BigTitle {{
                color: {c["text"]};
                font-size: 18px;
                font-weight: 700;
                background: transparent;
            }}
            #BigSubtitle, #BigMuted, #BigDetail {{
                color: {c["muted"]};
                font-size: 11px;
                background: transparent;
            }}
            #BigDetail {{
                color: {c["text"]};
                font-size: 12px;
            }}
            #BigCard {{
                background: {c["surface"]};
                border: 1px solid {c["line"]};
                border-radius: 9px;
            }}
            #BigSummary {{
                color: {c["text"]};
                font-size: 12px;
                font-weight: 600;
                background: transparent;
            }}
            #BigPercent {{
                color: {c["icon"]};
                font-size: 12px;
                font-weight: 700;
                background: transparent;
            }}
            #BigBadge {{
                color: {c["icon"]};
                font-size: 11px;
                font-weight: 600;
                background: {c["highlight"]};
                border-radius: 5px;
                padding: 2px 8px;
            }}
            #BigProgress {{
                background: {c["line"]};
                border: none;
                border-radius: 3px;
            }}
            #BigProgress::chunk {{
                background: {c["icon"]};
                border-radius: 3px;
            }}
            QLineEdit {{
                background: {c["surface"]};
                color: {c["text"]};
                border: 1px solid {c["line"]};
                border-radius: 7px;
                padding: 5px 9px;
                font-size: 12px;
            }}
            QLineEdit:focus {{
                border: 1px solid {c["icon"]};
            }}
            #BigCombo {{
                background: {c["button_bg"]};
                color: {c["text"]};
                border: 1px solid {c["button_border"]};
                border-radius: 7px;
                padding: 4px 10px;
                font-size: 12px;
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
                padding: 5px 6px;
            }}
            QPushButton[role="tool"]:hover {{
                background: {c["button_hover"]};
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
            #BigTableFrame {{
                background: {c["surface"]};
                border: 1px solid {c["line"]};
                border-radius: 10px;
            }}
            #BigTree {{
                background: {c["surface"]};
                alternate-background-color: {c["alternate"]};
                color: {c["text"]};
                border: none;
                border-radius: 9px;
                font-size: 12px;
                outline: none;
            }}
            #BigTree::item {{
                height: 28px;
                padding: 0 4px;
            }}
            #BigTree::item:selected {{
                background: {c["accent"]};
                color: {c["selected_text"]};
            }}
            #BigTree QHeaderView::section {{
                background: {c["heading"]};
                color: {c["muted"]};
                border: none;
                border-bottom: 1px solid {c["line"]};
                padding: 6px 8px;
                font-size: 11px;
                font-weight: 700;
            }}
        """)
        for btn in self._responsive_buttons:
            try:
                color = "#E05A5A" if btn.property("role") == "danger" else c["text"]
                btn.refresh_icon(color)
            except RuntimeError:
                pass
        if hasattr(self, "skeleton_placeholder"):
            self.skeleton_placeholder.update()

    def start_scan(self) -> None:
        if self.scanner is not None:
            self.scanner.stop()
            self.scanner = None
        roots = system_scan_roots()
        self.path_label.setText("  ·  ".join(_root_label(path) for path in roots) or "This Mac")
        self.files = []
        while self.tree.topLevelItemCount():
            self.tree.takeTopLevelItem(0)
        self._rows = {}
        self.results_stack.setCurrentIndex(0)
        self.scan_btn.setEnabled(True)
        self.scan_btn.setText("Stop Scan")
        self.scan_btn.set_icon_name("stop", self.browser.colors.get("text"))
        self.progress_bar.setRange(0, 0)
        self.progress_bar.show()
        self.percent_label.setText("0")
        self.percent_label.show()
        self.summary_label.setText("Scanning local disks for large files…")
        self._scan_summary = ""
        self._selection_changed()

        self.scanner = LargeFileScanner(roots, self._min_bytes())
        self.scanner.start()
        if not self.poll_timer.isActive():
            self.poll_timer.start(80)

    def _scan_or_stop(self) -> None:
        if self.scanner is not None:
            self.scanner.stop()
            self.scan_btn.setText("Stopping…")
            self.scan_btn.setEnabled(False)
        else:
            self.start_scan()

    def _poll_scanner(self) -> None:
        scanner = self.scanner
        if scanner is None:
            return
        latest = None
        complete = None
        while True:
            try:
                event = scanner.queue.get_nowait()
            except Empty:
                break
            if isinstance(event, ScanProgress):
                latest = event
            elif isinstance(event, ScanComplete):
                complete = event
        if latest is not None and complete is None:
            folder = _short_path(latest.current) if latest.current else "local disks"
            text = (
                f"Scanning {folder}  ·  {latest.files_seen:,} files checked"
                f"  ·  {latest.large_count:,} large"
            )
            if latest.unreadable:
                text += f"  ·  {latest.unreadable:,} skipped"
            self.summary_label.setText(text)
            self.percent_label.setText(f"{latest.large_count:,}")
            self.percent_label.show()
        if complete is not None and scanner is self.scanner:
            self._finish_scan(complete)

    def _finish_scan(self, result: ScanComplete) -> None:
        self.scanner = None
        self.poll_timer.stop()
        self.files = list(result.files)
        self.progress_bar.hide()
        self.percent_label.hide()
        self.results_stack.setCurrentIndex(1)
        self.scan_btn.setEnabled(True)
        self.scan_btn.setText("Rescan")
        self.scan_btn.set_icon_name("refresh", self.browser.colors.get("text"))
        self._scan_summary = self._summary_text(result)
        self.summary_label.setText(self._scan_summary)
        self._render_tree()

    def _summary_text(self, result: ScanComplete) -> str:
        count = len(result.files)
        total = sum(item.size for item in result.files)
        thresh = format_size(result.min_bytes)
        noun = "file" if count == 1 else "files"
        if count == 0:
            lead = f"No files of {thresh} or larger"
        elif result.capped:
            lead = f"Largest {count:,} {noun} · {format_size(total)} · {thresh} or larger"
        else:
            lead = f"{count:,} {noun} · {format_size(total)} · {thresh} or larger"
        parts = [lead]
        if result.cancelled:
            parts.insert(0, "Scan stopped")
        parts.append(f"{result.files_seen:,} files checked")
        if result.unreadable:
            parts.append(f"{result.unreadable:,} folders skipped")
        parts.append(f"{result.elapsed:.0f}s")
        return "  ·  ".join(parts)

    def _header_clicked(self, logical_index: int) -> None:
        if 0 <= logical_index < len(COLUMNS):
            self.sort_by(COLUMNS[logical_index][0])

    def sort_by(self, column: str) -> None:
        if column == self.sort_column:
            self.descending = not self.descending
        else:
            self.sort_column = column
            self.descending = column in {"size", "opened", "date", "scan"}
        self._render_tree()

    def _ordered(self, files: list[LargeFile]) -> list[LargeFile]:
        column = self.sort_column
        if column == "name":
            ordered = sorted(files, key=lambda item: natural_name(item.name))
            if self.descending:
                ordered.reverse()
            return ordered
        if column == "location":
            ordered = sorted(files, key=lambda item: natural_name(item.location))
            if self.descending:
                ordered.reverse()
            return ordered
        if column == "kind":
            return sorted(files, key=lambda item: item.kind.casefold(), reverse=self.descending)
        attr = {"size": "size", "opened": "accessed", "date": "modified", "scan": "scanned_at"}[column]
        known, unknown = [], []
        for item in files:
            (unknown if getattr(item, attr) is None else known).append(item)
        known.sort(key=lambda item: getattr(item, attr), reverse=self.descending)
        return known + unknown

    def _visible_files(self) -> list[LargeFile]:
        query = self.filter_entry.text().casefold().strip()
        files = self.files
        if query:
            files = [
                item for item in files
                if query in item.name.casefold()
                or query in item.location.casefold()
                or query in item.kind.casefold()
            ]
        return self._ordered(files)

    def _update_headings(self) -> None:
        labels = []
        for key, title in COLUMNS:
            mark = ("  ▾" if self.descending else "  ▴") if key == self.sort_column else ""
            labels.append(title + mark)
        self.tree.setHeaderLabels(labels)

    def _make_row(self, item: LargeFile, now: float) -> QTreeWidgetItem:
        path_str = str(item.path)
        row = QTreeWidgetItem([
            item.name,
            item.location,
            item.kind,
            format_size(item.size),
            date_text(item.accessed),
            date_text(item.modified),
            scan_age_text(item.scanned_at, now),
        ])
        row.setData(0, ROLE_PATH, path_str)
        row.setData(0, ROLE_SCANNED, item.scanned_at)
        row.setIcon(0, self.icons.icon(QFileInfo(path_str)))
        row.setToolTip(0, path_str)
        row.setToolTip(1, path_str)
        row.setTextAlignment(3, Qt.AlignmentFlag.AlignRight | Qt.AlignmentFlag.AlignVCenter)
        row.setTextAlignment(4, Qt.AlignmentFlag.AlignCenter)
        row.setTextAlignment(5, Qt.AlignmentFlag.AlignCenter)
        row.setTextAlignment(6, Qt.AlignmentFlag.AlignCenter)
        return row

    def _render_tree(self, *_args) -> None:
        if self.scanner is not None:
            return
        selected = {
            item.data(0, ROLE_PATH)
            for item in self.tree.selectedItems()
            if item.data(0, ROLE_PATH)
        }
        ordered = self._visible_files()
        now = time()
        living = {str(item.path) for item in self.files}
        for path in list(self._rows):
            if path not in living:
                self._rows.pop(path, None)
        for item in self.files:
            path_str = str(item.path)
            if path_str not in self._rows:
                self._rows[path_str] = self._make_row(item, now)
        self.tree.setUpdatesEnabled(False)
        self.tree.blockSignals(True)
        try:
            self._update_headings()
            while self.tree.topLevelItemCount():
                self.tree.takeTopLevelItem(0)
            if not self._columns_sized:
                self.tree.setColumnWidth(0, 240)
                self.tree.setColumnWidth(1, 320)
                self.tree.setColumnWidth(2, 110)
                self.tree.setColumnWidth(3, 90)
                self.tree.setColumnWidth(4, 140)
                self.tree.setColumnWidth(5, 140)
                self.tree.setColumnWidth(6, 110)
                self._columns_sized = True
            for item in ordered:
                path_str = str(item.path)
                row = self._rows[path_str]
                self.tree.addTopLevelItem(row)
                row.setSelected(path_str in selected)
        finally:
            self.tree.blockSignals(False)
            self.tree.setUpdatesEnabled(True)
        self._update_status(ordered)
        self._selection_changed()

    def _refresh_scan_ages(self) -> None:
        if self.scanner is not None or not self._rows:
            return
        now = time()
        for row in self._rows.values():
            row.setText(6, scan_age_text(row.data(0, ROLE_SCANNED), now))

    def _update_status(self, shown: list[LargeFile]) -> None:
        total = len(self.files)
        visible = len(shown)
        visible_bytes = sum(item.size for item in shown)
        if total == 0:
            self.status_label.setText("")
            return
        if visible != total:
            text = f"{visible:,} of {total:,} files"
        else:
            text = f"{visible:,} {'file' if visible == 1 else 'files'}"
        if visible:
            text += f"  ·  {format_size(visible_bytes)}"
        self.status_label.setText(text)

    def _selected_files(self) -> list[LargeFile]:
        paths = {
            item.data(0, ROLE_PATH)
            for item in self.tree.selectedItems()
            if item.data(0, ROLE_PATH)
        }
        if not paths:
            return []
        return [item for item in self.files if str(item.path) in paths]

    def _selection_changed(self) -> None:
        selected = self._selected_files()
        enabled = bool(selected)
        for btn in (self.preview_btn, self.open_folder_btn, self.reveal_btn, self.trash_btn):
            btn.setEnabled(enabled)
        if not selected:
            self.details_primary.setText("Select a file to preview it, reveal it, or move it to Trash.")
            return
        if len(selected) == 1:
            item = selected[0]
            self.details_primary.setText(
                f"{item.path}   ·   {format_size(item.size)}   ·   {item.kind}"
            )
            return
        total = sum(item.size for item in selected)
        self.details_primary.setText(f"{len(selected):,} files selected   ·   {format_size(total)}")

    def preview_selection(self) -> None:
        selected = self._selected_files()
        if selected:
            self.browser.preview_external_file(selected[0].path)

    def show_in_browser(self) -> None:
        selected = self._selected_files()
        if selected:
            self.browser.reveal_in_browser(selected[0].path)

    def reveal_selection(self) -> None:
        selected = self._selected_files()
        if selected:
            self.browser.reveal_paths(*(item.path for item in selected[:50]))

    def copy_selected_paths(self) -> None:
        selected = self._selected_files()
        if selected:
            QApplication.clipboard().setText("\n".join(str(item.path) for item in selected))

    def trash_selection(self) -> None:
        selected = self._selected_files()
        if not selected:
            return
        total = sum(item.size for item in selected)
        trashed, _failed = self.browser.trash_paths(
            [item.path for item in selected],
            confirm=True,
            size_hint=f" ({format_size(total)})",
            parent=self,
        )
        if not trashed:
            return
        gone = {os.path.abspath(path) for path in trashed}
        self.files = [item for item in self.files if os.path.abspath(item.path) not in gone]
        self._render_tree()

    def _show_context_menu(self, pos) -> None:
        item = self.tree.itemAt(pos)
        if item is None:
            return
        if not item.isSelected():
            self.tree.clearSelection()
            item.setSelected(True)
        menu = QMenu(self)
        menu.addAction("Preview", self.preview_selection)
        menu.addAction("Show in File Cleaner", self.show_in_browser)
        menu.addAction("Reveal in Finder", self.reveal_selection)
        menu.addSeparator()
        menu.addAction("Copy Path", self.copy_selected_paths)
        menu.addSeparator()
        menu.addAction("Move to Trash", self.trash_selection)
        menu.exec(self.tree.viewport().mapToGlobal(pos))

    def closeEvent(self, event) -> None:
        if self.scanner is not None:
            self.scanner.stop()
            self.scanner = None
        self.poll_timer.stop()
        self.age_timer.stop()
        if hasattr(self.browser, "_unregister_large_files_dialog"):
            self.browser._unregister_large_files_dialog(self)
        super().closeEvent(event)
