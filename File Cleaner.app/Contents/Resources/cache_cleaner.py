"""Background Cache & Temporary Memory Cleaner dialog and workers for File Cleaner."""

from __future__ import annotations

from concurrent.futures import ThreadPoolExecutor, as_completed
import ctypes
from dataclasses import dataclass, field
import gc
import os
from pathlib import Path
from queue import Empty, SimpleQueue
import shutil
import subprocess
import sys
import tempfile
from threading import Event, Thread
from time import monotonic

from PySide6.QtCore import QStandardPaths, Qt, QTimer
from PySide6.QtWidgets import (
    QCheckBox,
    QDialog,
    QFrame,
    QHBoxLayout,
    QLabel,
    QProgressBar,
    QPushButton,
    QScrollArea,
    QSizePolicy,
    QStackedWidget,
    QVBoxLayout,
    QWidget,
)

from scan_cache import APP_ID
from skeleton import SkeletonListPlaceholder


IS_MACOS = sys.platform == "darwin"
IS_WINDOWS = sys.platform == "win32"

# Protected / active prefixes to never delete inside ~/Library/Caches or ~/.cache.
_PROTECTED_CACHE_NAMES = {
    APP_ID.lower(),
    "file cleaner",
    "filecleaner",
    "com.apple.bird",
    "com.apple.cloudd",
    "com.apple.nsurlsessiond",
    "com.apple.icloudhelper",
    "com.apple.spotlight",
    "com.apple.metadata",
    "cloudkit",
    "familycircled",
    "passkit",
}


def _fmt_bytes(size: int) -> str:
    value = float(max(0, size))
    for unit in ("B", "KB", "MB", "GB", "TB"):
        if value < 1024.0 or unit == "TB":
            if unit == "B":
                return f"{int(value)} B"
            return f"{value:.1f} {unit}" if value < 100 else f"{value:.0f} {unit}"
        value /= 1024.0
    return f"{int(size)} B"


def _get_process_rss_bytes() -> int:
    """Return current process resident memory in bytes (best-effort, cross-platform)."""
    if IS_MACOS:
        try:
            out = subprocess.check_output(
                ["/bin/ps", "-o", "rss=", "-p", str(os.getpid())],
                stderr=subprocess.DEVNULL,
                timeout=1.5,
            )
            kb = int(out.decode("utf-8", errors="ignore").strip() or "0")
            if kb > 0:
                return kb * 1024
        except Exception:
            pass
    elif sys.platform.startswith("linux"):
        try:
            statm = Path("/proc/self/statm").read_text(encoding="utf-8").split()
            if len(statm) >= 2:
                return int(statm[1]) * os.sysconf("SC_PAGE_SIZE")
        except Exception:
            pass
    try:
        import resource

        usage = resource.getrusage(resource.RUSAGE_SELF).ru_maxrss
        return int(usage) if IS_MACOS else int(usage) * 1024
    except Exception:
        return 0


def _release_malloc_pressure() -> bool:
    """Ask macOS malloc zones to release free pages back to the OS."""
    if not IS_MACOS:
        return False
    try:
        libc = ctypes.CDLL("/usr/lib/libSystem.B.dylib")
        fn = libc.malloc_zone_pressure_relief
        fn.argtypes = [ctypes.c_void_p, ctypes.c_size_t]
        fn.restype = ctypes.c_size_t
        fn(None, 0)
        return True
    except Exception:
        return False


def _measure_tree(root: Path, cancel: Event, *, only_owned: bool = False, skip_names: set[str] | None = None) -> tuple[int, int, int]:
    """Measure (total_bytes, item_count, skipped_count) under *root* safely."""
    total_bytes = 0
    item_count = 0
    skipped = 0
    uid = os.getuid() if hasattr(os, "getuid") else None

    if not root.exists():
        return 0, 0, 0

    if root.is_file() or root.is_symlink():
        try:
            st = root.lstat()
            if only_owned and uid is not None and st.st_uid != uid:
                return 0, 0, 0
            return st.st_size, 1, 0
        except OSError:
            return 0, 0, 1

    stack = [root]
    is_root_level = True
    while stack and not cancel.is_set():
        current = stack.pop()
        try:
            with os.scandir(current) as it:
                for entry in it:
                    if cancel.is_set():
                        break
                    name_low = entry.name.lower()
                    if is_root_level and skip_names and (
                        name_low in skip_names or name_low.startswith("com.apple.")
                    ):
                        continue
                    try:
                        st = entry.stat(follow_symlinks=False)
                    except OSError:
                        skipped += 1
                        continue
                    if only_owned and uid is not None and st.st_uid != uid:
                        continue
                    if entry.is_dir(follow_symlinks=False):
                        stack.append(Path(entry.path))
                    else:
                        total_bytes += st.st_size
                        item_count += 1
        except OSError:
            skipped += 1
        is_root_level = False

    return total_bytes, item_count, skipped


def _delete_children(
    root: Path,
    cancel: Event,
    *,
    only_owned: bool = False,
    skip_names: set[str] | None = None,
    on_progress=None,
) -> tuple[int, int, int]:
    """Safely delete children of *root*. Returns (freed_bytes, removed_items, skipped_items)."""
    freed = 0
    removed = 0
    skipped = 0
    uid = os.getuid() if hasattr(os, "getuid") else None

    if not root.exists():
        return 0, 0, 0

    if root.is_file() or root.is_symlink():
        try:
            st = root.lstat()
            if only_owned and uid is not None and st.st_uid != uid:
                return 0, 0, 0
            size = st.st_size
            root.unlink(missing_ok=True)
            return size, 1, 0
        except OSError:
            return 0, 0, 1

    try:
        entries = list(os.scandir(root))
    except OSError:
        return 0, 0, 1

    for entry in entries:
        if cancel.is_set():
            break
        name_low = entry.name.lower()
        if skip_names and (name_low in skip_names or name_low.startswith("com.apple.")):
            continue
        try:
            st = entry.stat(follow_symlinks=False)
        except OSError:
            skipped += 1
            continue
        if only_owned and uid is not None and st.st_uid != uid:
            continue

        entry_path = Path(entry.path)
        if entry.is_dir(follow_symlinks=False):
            sub_freed, sub_removed, sub_skipped = _delete_children(
                entry_path, cancel, only_owned=only_owned, skip_names=None, on_progress=on_progress
            )
            freed += sub_freed
            removed += sub_removed
            skipped += sub_skipped
            if not cancel.is_set():
                try:
                    entry_path.rmdir()
                except OSError:
                    # Directory may still contain locked/in-use files; skip silently.
                    pass
        else:
            size = st.st_size
            try:
                entry_path.unlink()
                freed += size
                removed += 1
                if on_progress is not None:
                    on_progress(size, entry.name)
            except OSError:
                skipped += 1

    return freed, removed, skipped


@dataclass
class CacheCategory:
    key: str
    title: str
    description: str
    checked_by_default: bool = True
    requires_admin: bool = False
    size_bytes: int = 0
    item_count: int = 0
    skipped_count: int = 0
    paths: list[Path] = field(default_factory=list)
    detail_text: str = ""
    scanned: bool = False
    error: str = ""


@dataclass
class ScanUpdate:
    category: CacheCategory
    done: int
    total: int


@dataclass
class ScanFinished:
    categories: list[CacheCategory]
    cancelled: bool
    elapsed: float


@dataclass
class CleanProgress:
    percent: int
    status: str
    freed_bytes: int
    removed_items: int
    skipped_items: int


@dataclass
class CleanFinished:
    freed_bytes: int
    removed_items: int
    skipped_items: int
    ram_before: int
    ram_after: int
    purge_ran: bool
    purge_error: str
    cancelled: bool
    elapsed: float


def _build_default_categories(app_cache_paths: list[Path]) -> list[CacheCategory]:
    home = Path.home()
    temp_paths: list[Path] = []
    tmpdir = Path(tempfile.gettempdir())
    temp_paths.append(tmpdir)
    if not IS_WINDOWS:
        slash_tmp = Path("/tmp")
        try:
            if slash_tmp.resolve() != tmpdir.resolve():
                temp_paths.append(slash_tmp)
        except OSError:
            temp_paths.append(slash_tmp)

    if IS_MACOS:
        user_cache_paths = [home / "Library" / "Caches"]
        user_cache_desc = "Clear user-writable caches in ~/Library/Caches (skips protected & active system files)."
    elif IS_WINDOWS:
        local_app = os.environ.get("LOCALAPPDATA")
        user_cache_paths = [Path(local_app) / "Temp"] if local_app else []
        user_cache_desc = "Clear user-writable caches in %LOCALAPPDATA%\\Temp."
    else:
        user_cache_paths = [home / ".cache"]
        user_cache_desc = "Clear user-writable caches in ~/.cache (skips active runtime files)."

    categories = [
        CacheCategory(
            key="app_caches",
            title="File Cleaner App Caches",
            description="Clears folder scan cache, icon/stat/preview caches, OSM map tiles, and embedded browser HTTP cache.",
            checked_by_default=True,
            paths=list(app_cache_paths),
        ),
        CacheCategory(
            key="temp_files",
            title="Temporary Files",
            description="Removes user-owned temporary files in $TMPDIR and /tmp, safely skipping locked or in-use files.",
            checked_by_default=True,
            paths=temp_paths,
        ),
        CacheCategory(
            key="user_caches",
            title="User Application Caches",
            description=user_cache_desc,
            checked_by_default=True,
            paths=user_cache_paths,
        ),
        CacheCategory(
            key="app_memory",
            title="Release App Temporary Memory (RAM)",
            description="Runs garbage collection, drops transient in-memory caches, and returns free heap pages to the OS.",
            checked_by_default=True,
        ),
    ]

    if IS_MACOS:
        categories.append(
            CacheCategory(
                key="macos_purge",
                title="macOS System Inactive Memory Purge (Optional)",
                description="Runs /usr/sbin/purge to flush disk cache and inactive system RAM. Requires administrator password.",
                checked_by_default=False,
                requires_admin=True,
            )
        )

    return categories


class CacheScanWorker:
    """Scans cache categories in parallel on a background thread without blocking Qt."""

    def __init__(self, app_cache_paths: list[Path], queue: SimpleQueue):
        self._app_cache_paths = list(app_cache_paths)
        self._queue = queue
        self.cancelled = Event()
        self._thread: Thread | None = None

    def start(self):
        self._thread = Thread(target=self._run, name="CacheScanWorker", daemon=True)
        self._thread.start()

    def cancel(self):
        self.cancelled.set()

    def _scan_category(self, cat: CacheCategory) -> CacheCategory:
        if self.cancelled.is_set():
            return cat

        if cat.key == "app_memory":
            rss = _get_process_rss_bytes()
            cat.size_bytes = rss
            cat.item_count = 0
            cat.detail_text = f"Current app RAM: {_fmt_bytes(rss)}" if rss > 0 else "In-memory caches & heap"
            cat.scanned = True
            return cat

        if cat.key == "macos_purge":
            cat.size_bytes = 0
            cat.item_count = 0
            cat.detail_text = "Requires admin password"
            cat.scanned = True
            return cat

        total_bytes = 0
        total_items = 0
        total_skipped = 0
        only_owned = cat.key == "temp_files"
        skip_names = _PROTECTED_CACHE_NAMES if cat.key == "user_caches" else None

        for path in cat.paths:
            if self.cancelled.is_set():
                break
            b, cnt, sk = _measure_tree(path, self.cancelled, only_owned=only_owned, skip_names=skip_names)
            total_bytes += b
            total_items += cnt
            total_skipped += sk

        cat.size_bytes = total_bytes
        cat.item_count = total_items
        cat.skipped_count = total_skipped
        if cat.key == "app_caches" and total_bytes == 0:
            cat.detail_text = "In-memory caches ready"
        else:
            cat.detail_text = f"{_fmt_bytes(total_bytes)} · {total_items:,} item{'s' if total_items != 1 else ''}"
        cat.scanned = True
        return cat

    def _run(self):
        started = monotonic()
        categories = _build_default_categories(self._app_cache_paths)
        total = len(categories)
        done = 0
        results: dict[str, CacheCategory] = {}

        max_workers = min(6, max(2, os.cpu_count() or 4))
        with ThreadPoolExecutor(max_workers=max_workers) as pool:
            future_map = {pool.submit(self._scan_category, cat): cat.key for cat in categories}
            for fut in as_completed(future_map):
                if self.cancelled.is_set():
                    break
                try:
                    cat = fut.result()
                except Exception as exc:
                    key = future_map[fut]
                    cat = next(c for c in categories if c.key == key)
                    cat.error = str(exc)
                    cat.scanned = True
                results[cat.key] = cat
                done += 1
                self._queue.put(ScanUpdate(category=cat, done=done, total=total))

        ordered = [results.get(c.key, c) for c in categories]
        self._queue.put(ScanFinished(categories=ordered, cancelled=self.cancelled.is_set(), elapsed=monotonic() - started))


class CacheCleanWorker:
    """Cleans selected cache categories on a background thread with live percentage progress."""

    def __init__(
        self,
        categories: list[CacheCategory],
        queue: SimpleQueue,
        *,
        initial_freed: int = 0,
        ram_before: int = 0,
    ):
        self._categories = list(categories)
        self._queue = queue
        self._initial_freed = max(0, int(initial_freed))
        self._ram_before = max(0, int(ram_before))
        self.cancelled = Event()
        self._thread: Thread | None = None

    def start(self):
        self._thread = Thread(target=self._run, name="CacheCleanWorker", daemon=True)
        self._thread.start()

    def cancel(self):
        self.cancelled.set()

    def _run(self):
        started = monotonic()
        freed_bytes = self._initial_freed
        removed_items = 0
        skipped_items = 0
        purge_ran = False
        purge_error = ""

        # Weight progress by bytes across filesystem categories + fixed weights for memory steps.
        total_weight = 0
        weights: list[tuple[CacheCategory, int]] = []
        for cat in self._categories:
            if cat.key in ("app_memory", "macos_purge"):
                w = 10_000_000
            else:
                w = max(1_000_000, cat.size_bytes)
            weights.append((cat, w))
            total_weight += w
        total_weight = max(1, total_weight)

        completed_weight = 0
        last_emit = 0.0

        def emit_progress(status: str, extra_weight: int = 0, force: bool = False):
            nonlocal last_emit
            now = monotonic()
            if not force and now - last_emit < 0.06:
                return
            last_emit = now
            pct = min(99, int(((completed_weight + extra_weight) / total_weight) * 100))
            self._queue.put(
                CleanProgress(
                    percent=pct,
                    status=status,
                    freed_bytes=freed_bytes,
                    removed_items=removed_items,
                    skipped_items=skipped_items,
                )
            )

        for cat, weight in weights:
            if self.cancelled.is_set():
                break

            if cat.key == "app_memory":
                emit_progress("Releasing Python & heap memory…", force=True)
                gc.collect()
                _release_malloc_pressure()
                completed_weight += weight
                emit_progress("Released temporary application memory", force=True)
                continue

            if cat.key == "macos_purge":
                emit_progress("Waiting for macOS administrator authorization to run purge…", force=True)
                try:
                    proc = subprocess.run(
                        [
                            "/usr/bin/osascript",
                            "-e",
                            'do shell script "/usr/sbin/purge" with administrator privileges',
                        ],
                        capture_output=True,
                        text=True,
                        timeout=120,
                    )
                    if proc.returncode == 0:
                        purge_ran = True
                    else:
                        err = (proc.stderr or proc.stdout or "").strip()
                        if "User canceled" in err or "(-128)" in err:
                            purge_error = "System memory purge canceled by user."
                        else:
                            purge_error = err or f"purge exited with code {proc.returncode}"
                except Exception as exc:
                    purge_error = str(exc)
                completed_weight += weight
                emit_progress("Completed macOS memory purge step", force=True)
                continue

            # Filesystem category: app_caches, temp_files, user_caches
            emit_progress(f"Cleaning {cat.title}…", force=True)
            only_owned = cat.key == "temp_files"
            skip_names = _PROTECTED_CACHE_NAMES if cat.key == "user_caches" else None
            cat_freed_so_far = 0

            def _on_item(size: int, name: str, _cat_title=cat.title, _w=weight, _cat_size=max(1, cat.size_bytes)):
                nonlocal cat_freed_so_far
                cat_freed_so_far += size
                frac = min(1.0, cat_freed_so_far / _cat_size)
                emit_progress(f"Cleaning {_cat_title}: {name}", extra_weight=int(_w * frac))

            for path in cat.paths:
                if self.cancelled.is_set():
                    break
                b, cnt, sk = _delete_children(
                    path,
                    self.cancelled,
                    only_owned=only_owned,
                    skip_names=skip_names,
                    on_progress=_on_item,
                )
                freed_bytes += b
                removed_items += cnt
                skipped_items += sk

            completed_weight += weight
            emit_progress(f"Finished {cat.title}", force=True)

        ram_after = _get_process_rss_bytes()
        self._queue.put(
            CleanFinished(
                freed_bytes=freed_bytes,
                removed_items=removed_items,
                skipped_items=skipped_items,
                ram_before=self._ram_before,
                ram_after=ram_after,
                purge_ran=purge_ran,
                purge_error=purge_error,
                cancelled=self.cancelled.is_set(),
                elapsed=monotonic() - started,
            )
        )


class CacheCleanerDialog(QDialog):
    """Theme-matched dialog to scan and clear File Cleaner & user caches and temporary memory."""

    def __init__(self, browser, parent: QWidget | None = None):
        super().__init__(parent or browser)
        self.browser = browser
        self.setWindowTitle("Clear Cache & Temporary Memory")
        self.setMinimumSize(620, 500)
        self.resize(680, 560)

        self._queue: SimpleQueue = SimpleQueue()
        self._scan_worker: CacheScanWorker | None = None
        self._clean_worker: CacheCleanWorker | None = None
        self._categories: list[CacheCategory] = []
        self._checkboxes: dict[str, QCheckBox] = {}
        self._size_labels: dict[str, QLabel] = {}
        self._busy_mode: str = "idle"  # "idle" | "scanning" | "cleaning"

        self._poll_timer = QTimer(self)
        self._poll_timer.setInterval(45)
        self._poll_timer.timeout.connect(self._drain_queue)

        self._build_ui()
        self.apply_theme()
        self.start_scan()

    def _build_ui(self):
        root = QVBoxLayout(self)
        root.setContentsMargins(16, 16, 16, 14)
        root.setSpacing(10)

        # Header
        header_row = QHBoxLayout()
        header_row.setSpacing(10)
        title_col = QVBoxLayout()
        title_col.setSpacing(2)
        self.title_label = QLabel("Clear Cache & Temporary Memory", self)
        self.title_label.setObjectName("CacheTitle")
        self.subtitle_label = QLabel(
            "Reclaim disk space and temporary RAM without affecting your personal documents.",
            self,
        )
        self.subtitle_label.setObjectName("CacheSubtitle")
        title_col.addWidget(self.title_label)
        title_col.addWidget(self.subtitle_label)
        header_row.addLayout(title_col, 1)

        self.rescan_btn = QPushButton("Rescan", self)
        self.rescan_btn.setProperty("role", "tool")
        self.rescan_btn.clicked.connect(self.start_scan)
        header_row.addWidget(self.rescan_btn)
        root.addLayout(header_row)

        # Summary + Progress Card
        self.summary_card = QFrame(self)
        self.summary_card.setObjectName("CacheCard")
        summary_layout = QVBoxLayout(self.summary_card)
        summary_layout.setContentsMargins(12, 10, 12, 10)
        summary_layout.setSpacing(7)

        top_summary = QHBoxLayout()
        top_summary.setSpacing(8)
        self.summary_label = QLabel("Scanning cache locations…", self.summary_card)
        self.summary_label.setObjectName("CacheSummary")
        self.percent_badge = QLabel("0%", self.summary_card)
        self.percent_badge.setObjectName("CacheBadge")
        top_summary.addWidget(self.summary_label, 1)
        top_summary.addWidget(self.percent_badge)
        summary_layout.addLayout(top_summary)

        self.progress_bar = QProgressBar(self.summary_card)
        self.progress_bar.setObjectName("CacheProgress")
        self.progress_bar.setFixedHeight(6)
        self.progress_bar.setTextVisible(False)
        self.progress_bar.setRange(0, 0)
        summary_layout.addWidget(self.progress_bar)
        root.addWidget(self.summary_card)

        # Main Content Frame (Skeleton vs Category List)
        self.content_frame = QFrame(self)
        self.content_frame.setObjectName("CacheListFrame")
        content_layout = QVBoxLayout(self.content_frame)
        content_layout.setContentsMargins(0, 0, 0, 0)
        content_layout.setSpacing(0)

        self.stack = QStackedWidget(self.content_frame)
        self.skeleton_view = SkeletonListPlaceholder(rows=5, app=self.browser, parent=self.stack)
        self.stack.addWidget(self.skeleton_view)

        self.scroll_area = QScrollArea(self.stack)
        self.scroll_area.setObjectName("CacheScroll")
        self.scroll_area.setWidgetResizable(True)
        self.scroll_area.setFrameShape(QFrame.Shape.NoFrame)
        self.list_container = QWidget(self.scroll_area)
        self.list_layout = QVBoxLayout(self.list_container)
        self.list_layout.setContentsMargins(10, 10, 10, 10)
        self.list_layout.setSpacing(8)
        self.list_layout.addStretch(1)
        self.scroll_area.setWidget(self.list_container)
        self.stack.addWidget(self.scroll_area)

        content_layout.addWidget(self.stack)
        root.addWidget(self.content_frame, 1)

        # Activity / Result Strip
        self.activity_card = QFrame(self)
        self.activity_card.setObjectName("CacheCard")
        activity_layout = QVBoxLayout(self.activity_card)
        activity_layout.setContentsMargins(12, 8, 12, 8)
        activity_layout.setSpacing(2)
        self.activity_primary = QLabel("Ready to scan cache and temporary memory.", self.activity_card)
        self.activity_primary.setObjectName("CacheDetailPrimary")
        self.activity_secondary = QLabel("", self.activity_card)
        self.activity_secondary.setObjectName("CacheDetailSecondary")
        self.activity_secondary.hide()
        activity_layout.addWidget(self.activity_primary)
        activity_layout.addWidget(self.activity_secondary)
        root.addWidget(self.activity_card)

        # Footer Actions
        footer = QHBoxLayout()
        footer.setSpacing(8)
        self.select_safe_btn = QPushButton("Select Recommended", self)
        self.select_safe_btn.setProperty("role", "tool")
        self.select_safe_btn.clicked.connect(self._select_recommended)
        footer.addWidget(self.select_safe_btn)
        footer.addStretch(1)

        self.cancel_btn = QPushButton("Close", self)
        self.cancel_btn.setProperty("role", "tool")
        self.cancel_btn.clicked.connect(self._on_cancel_or_close)
        footer.addWidget(self.cancel_btn)

        self.clean_btn = QPushButton("Clean Selected", self)
        self.clean_btn.setProperty("role", "primary")
        self.clean_btn.setEnabled(False)
        self.clean_btn.clicked.connect(self.start_clean)
        footer.addWidget(self.clean_btn)
        root.addLayout(footer)

    def apply_theme(self):
        c = self.browser.colors
        accent = c.get("icon", "#3B82F6")
        self.setStyleSheet(f"""
            QDialog {{
                background: {c["window"]};
                color: {c["text"]};
            }}
            #CacheTitle {{
                color: {c["text"]};
                font-size: 18px;
                font-weight: 700;
                background: transparent;
            }}
            #CacheSubtitle {{
                color: {c["muted"]};
                font-size: 11px;
                background: transparent;
            }}
            #CacheCard {{
                background: {c["surface"]};
                border: 1px solid {c["line"]};
                border-radius: 9px;
            }}
            #CacheSummary {{
                color: {c["text"]};
                font-size: 12px;
                font-weight: 600;
                background: transparent;
            }}
            #CacheBadge {{
                color: {accent};
                font-size: 11px;
                font-weight: 600;
                background: {c["highlight"]};
                border-radius: 5px;
                padding: 2px 8px;
            }}
            #CacheAdminBadge {{
                color: #D97706;
                font-size: 10px;
                font-weight: 600;
                background: rgba(217, 119, 6, 0.14);
                border-radius: 4px;
                padding: 1px 6px;
            }}
            #CacheProgress {{
                background: {c["line"]};
                border: none;
                border-radius: 3px;
            }}
            #CacheProgress::chunk {{
                background: {accent};
                border-radius: 3px;
            }}
            #CacheListFrame {{
                background: {c["surface"]};
                border: 1px solid {c["line"]};
                border-radius: 9px;
            }}
            #CacheScroll, #CacheScroll > QWidget > QWidget {{
                background: transparent;
            }}
            #CacheRowCard {{
                background: {c["window"]};
                border: 1px solid {c["line"]};
                border-radius: 8px;
            }}
            #CacheRowTitle {{
                color: {c["text"]};
                font-size: 13px;
                font-weight: 600;
                background: transparent;
            }}
            #CacheRowDesc {{
                color: {c["muted"]};
                font-size: 11px;
                background: transparent;
            }}
            #CacheRowSize {{
                color: {c["text"]};
                font-size: 12px;
                font-weight: 600;
                background: transparent;
            }}
            #CacheDetailPrimary {{
                color: {c["text"]};
                font-size: 12px;
                background: transparent;
            }}
            #CacheDetailSecondary {{
                color: {c["muted"]};
                font-size: 11px;
                background: transparent;
            }}
            QPushButton[role="tool"] {{
                background: {c["button_bg"]};
                color: {c["text"]};
                border: 1px solid {c["button_border"]};
                border-radius: 7px;
                padding: 5px 12px;
                font-size: 12px;
            }}
            QPushButton[role="tool"]:hover {{
                background: {c["button_hover"]};
            }}
            QPushButton[role="tool"]:disabled {{
                color: {c["button_disabled_text"]};
            }}
            QPushButton[role="primary"] {{
                background: {accent};
                color: #FFFFFF;
                border: 1px solid {accent};
                border-radius: 7px;
                padding: 5px 14px;
                font-size: 12px;
                font-weight: 600;
            }}
            QPushButton[role="primary"]:hover {{
                opacity: 0.92;
            }}
            QPushButton[role="primary"]:disabled {{
                background: {c["button_bg"]};
                color: {c["button_disabled_text"]};
                border: 1px solid {c["button_border"]};
            }}
        """)

    def _collect_app_cache_paths(self) -> list[Path]:
        paths: list[Path] = []
        # ScanCache file
        scanner = getattr(self.browser, "scanner", None)
        cache = getattr(scanner, "cache", None) if scanner is not None else None
        cache_path = getattr(cache, "path", None)
        if isinstance(cache_path, Path):
            paths.append(cache_path)
        else:
            paths.append(Path.home() / "Library" / "Caches" / APP_ID / "scan.json")

        # OSM map tile cache
        qt_cache_root = QStandardPaths.writableLocation(QStandardPaths.StandardLocation.CacheLocation)
        if qt_cache_root:
            osm_dir = Path(qt_cache_root) / "osm-tiles"
            if osm_dir.exists():
                paths.append(osm_dir)

        # Deduplicate while preserving order
        seen: set[str] = set()
        unique: list[Path] = []
        for p in paths:
            key = os.fspath(p)
            if key not in seen:
                seen.add(key)
                unique.append(p)
        return unique

    def start_scan(self):
        self.stop_workers()
        self._busy_mode = "scanning"
        self._categories = []
        self._checkboxes.clear()
        self._size_labels.clear()

        self.stack.setCurrentWidget(self.skeleton_view)
        self.summary_label.setText("Calculating cache and temporary file sizes…")
        self.percent_badge.setText("0%")
        self.progress_bar.setRange(0, 100)
        self.progress_bar.setValue(0)
        self.activity_primary.setText("Scanning cache directories in parallel…")
        self.activity_secondary.hide()
        self.rescan_btn.setEnabled(False)
        self.select_safe_btn.setEnabled(False)
        self.clean_btn.setEnabled(False)
        self.cancel_btn.setText("Cancel")

        self._queue = SimpleQueue()
        self._scan_worker = CacheScanWorker(self._collect_app_cache_paths(), self._queue)
        self._scan_worker.start()
        self._poll_timer.start()

    def _populate_category_rows(self, categories: list[CacheCategory]):
        # Clear existing row widgets
        while self.list_layout.count() > 1:
            item = self.list_layout.takeAt(0)
            widget = item.widget()
            if widget is not None:
                widget.deleteLater()

        self._checkboxes.clear()
        self._size_labels.clear()

        for cat in categories:
            row_card = QFrame(self.list_container)
            row_card.setObjectName("CacheRowCard")
            row_layout = QHBoxLayout(row_card)
            row_layout.setContentsMargins(12, 10, 12, 10)
            row_layout.setSpacing(10)

            cb = QCheckBox(row_card)
            cb.setChecked(cat.checked_by_default)
            cb.stateChanged.connect(self._update_selection_summary)
            self._checkboxes[cat.key] = cb
            row_layout.addWidget(cb, 0, Qt.AlignmentFlag.AlignTop)

            text_col = QVBoxLayout()
            text_col.setSpacing(3)
            title_row = QHBoxLayout()
            title_row.setSpacing(6)
            title_lbl = QLabel(cat.title, row_card)
            title_lbl.setObjectName("CacheRowTitle")
            title_row.addWidget(title_lbl)
            if cat.requires_admin:
                admin_badge = QLabel("Admin Password", row_card)
                admin_badge.setObjectName("CacheAdminBadge")
                title_row.addWidget(admin_badge)
            title_row.addStretch(1)
            text_col.addLayout(title_row)

            desc_lbl = QLabel(cat.description, row_card)
            desc_lbl.setObjectName("CacheRowDesc")
            desc_lbl.setWordWrap(True)
            text_col.addWidget(desc_lbl)
            row_layout.addLayout(text_col, 1)

            size_lbl = QLabel(cat.detail_text or _fmt_bytes(cat.size_bytes), row_card)
            size_lbl.setObjectName("CacheRowSize")
            size_lbl.setAlignment(Qt.AlignmentFlag.AlignRight | Qt.AlignmentFlag.AlignVCenter)
            size_lbl.setSizePolicy(QSizePolicy.Policy.Minimum, QSizePolicy.Policy.Preferred)
            self._size_labels[cat.key] = size_lbl
            row_layout.addWidget(size_lbl)

            self.list_layout.insertWidget(self.list_layout.count() - 1, row_card)

        self.stack.setCurrentWidget(self.scroll_area)
        self._update_selection_summary()

    def _selected_categories(self) -> list[CacheCategory]:
        return [
            cat for cat in self._categories
            if (cb := self._checkboxes.get(cat.key)) is not None and cb.isChecked()
        ]

    def _select_recommended(self):
        for cat in self._categories:
            cb = self._checkboxes.get(cat.key)
            if cb is not None:
                cb.setChecked(cat.checked_by_default)
        self._update_selection_summary()

    def _update_selection_summary(self):
        if self._busy_mode != "idle":
            return
        selected = self._selected_categories()
        disk_bytes = sum(c.size_bytes for c in selected if c.key not in ("app_memory", "macos_purge"))
        total_items = sum(c.item_count for c in selected if c.key not in ("app_memory", "macos_purge"))
        self.clean_btn.setEnabled(bool(selected))
        if not selected:
            self.summary_label.setText("Select at least one category to clean.")
            return
        parts = [f"{len(selected)} categor{'ies' if len(selected) != 1 else 'y'} selected"]
        if disk_bytes > 0:
            parts.append(f"~{_fmt_bytes(disk_bytes)} ({total_items:,} files)")
        if any(c.key == "app_memory" for c in selected):
            parts.append("RAM release")
        if any(c.key == "macos_purge" for c in selected):
            parts.append("macOS purge")
        self.summary_label.setText(" · ".join(parts))

    def _clear_qt_main_thread_caches(self, selected_keys: set[str]) -> int:
        """Safely clear Qt/main-thread caches before the background clean worker runs."""
        freed = 0
        if "app_caches" in selected_keys:
            # 1. ScanCache
            scanner = getattr(self.browser, "scanner", None)
            cache = getattr(scanner, "cache", None) if scanner is not None else None
            if cache is not None and hasattr(cache, "clear"):
                try:
                    freed += int(cache.clear() or 0)
                except Exception:
                    pass
            # 2. In-memory icon cache
            icon_cache = getattr(self.browser, "_icon_cache", None)
            if isinstance(icon_cache, dict):
                icon_cache.clear()
            # 3. Preview panel transient caches (if present)
            preview = getattr(self.browser, "preview_panel", None)
            if preview is not None:
                for attr in ("_thumb_cache", "_pixmap_cache", "_preview_cache", "_stat_cache"):
                    obj = getattr(preview, attr, None)
                    if hasattr(obj, "clear"):
                        try:
                            obj.clear()
                        except Exception:
                            pass
            # 4. Embedded QWebEngineProfile HTTP disk cache (if browser panel exists)
            bp = getattr(self.browser, "browser_panel", None)
            wb = getattr(bp, "web_browser", None) if bp is not None else None
            profile = getattr(wb, "_profile", None) if wb is not None else None
            if profile is not None and hasattr(profile, "clearHttpCache"):
                try:
                    profile.clearHttpCache()
                except Exception:
                    pass

        if "app_memory" in selected_keys:
            icon_cache = getattr(self.browser, "_icon_cache", None)
            if isinstance(icon_cache, dict):
                icon_cache.clear()
            gc.collect()

        return freed

    def start_clean(self):
        selected = self._selected_categories()
        if not selected or self._busy_mode != "idle":
            return

        self._busy_mode = "cleaning"
        selected_keys = {c.key for c in selected}
        ram_before = _get_process_rss_bytes()
        initial_freed = self._clear_qt_main_thread_caches(selected_keys)

        # Avoid double-counting scan.json in the background worker since ScanCache.clear() just removed it.
        worker_categories: list[CacheCategory] = []
        for cat in selected:
            if cat.key == "app_caches":
                remaining_paths = [p for p in cat.paths if p.name != "scan.json"]
                worker_categories.append(
                    CacheCategory(
                        key=cat.key,
                        title=cat.title,
                        description=cat.description,
                        size_bytes=cat.size_bytes,
                        item_count=cat.item_count,
                        paths=remaining_paths,
                    )
                )
            else:
                worker_categories.append(cat)

        for cb in self._checkboxes.values():
            cb.setEnabled(False)
        self.rescan_btn.setEnabled(False)
        self.select_safe_btn.setEnabled(False)
        self.clean_btn.setEnabled(False)
        self.cancel_btn.setText("Cancel")
        self.summary_label.setText("Cleaning selected caches…")
        self.percent_badge.setText("0%")
        self.progress_bar.setRange(0, 100)
        self.progress_bar.setValue(0)
        self.activity_primary.setText("Starting cleanup…")
        self.activity_secondary.hide()

        self._queue = SimpleQueue()
        self._clean_worker = CacheCleanWorker(
            worker_categories,
            self._queue,
            initial_freed=initial_freed,
            ram_before=ram_before,
        )
        self._clean_worker.start()
        self._poll_timer.start()

    def _drain_queue(self):
        while True:
            try:
                msg = self._queue.get_nowait()
            except Empty:
                break

            if isinstance(msg, ScanUpdate):
                pct = int((msg.done / max(1, msg.total)) * 100)
                self.progress_bar.setValue(pct)
                self.percent_badge.setText(f"{pct}%")
                self.activity_primary.setText(f"Scanned {msg.category.title} ({msg.done}/{msg.total})")

            elif isinstance(msg, ScanFinished):
                self._poll_timer.stop()
                self._scan_worker = None
                self._busy_mode = "idle"
                self._categories = msg.categories
                self.progress_bar.setValue(100)
                self.percent_badge.setText("100%")
                self.rescan_btn.setEnabled(True)
                self.select_safe_btn.setEnabled(True)
                self.cancel_btn.setText("Close")
                self._populate_category_rows(msg.categories)
                total_disk = sum(
                    c.size_bytes for c in msg.categories if c.key not in ("app_memory", "macos_purge")
                )
                if msg.cancelled:
                    self.activity_primary.setText("Scan canceled.")
                else:
                    self.activity_primary.setText(
                        f"Scan complete in {msg.elapsed:.1f}s — {_fmt_bytes(total_disk)} cleanable cache & temp files found."
                    )

            elif isinstance(msg, CleanProgress):
                self.progress_bar.setValue(msg.percent)
                self.percent_badge.setText(f"{msg.percent}%")
                self.summary_label.setText(
                    f"Cleaning… {_fmt_bytes(msg.freed_bytes)} reclaimed ({msg.removed_items:,} items)"
                )
                self.activity_primary.setText(msg.status)

            elif isinstance(msg, CleanFinished):
                self._poll_timer.stop()
                self._clean_worker = None
                self._busy_mode = "idle"
                self.progress_bar.setValue(100)
                self.percent_badge.setText("100%")
                for cb in self._checkboxes.values():
                    cb.setEnabled(True)
                self.rescan_btn.setEnabled(True)
                self.select_safe_btn.setEnabled(True)
                self.cancel_btn.setText("Close")
                self._on_clean_finished(msg)

    def _on_clean_finished(self, result: CleanFinished):
        ram_delta = max(0, result.ram_before - result.ram_after)
        summary_parts = [f"Reclaimed {_fmt_bytes(result.freed_bytes)}"]
        if result.removed_items > 0:
            summary_parts.append(f"{result.removed_items:,} items removed")
        if result.skipped_items > 0:
            summary_parts.append(f"{result.skipped_items:,} locked skipped")
        if ram_delta >= 1024 * 1024:
            summary_parts.append(f"RAM -{(_fmt_bytes(ram_delta))}")
        if result.purge_ran:
            summary_parts.append("macOS memory purged")

        headline = "Cleanup canceled" if result.cancelled else "Cleanup complete"
        detail = " · ".join(summary_parts)
        self.summary_label.setText(f"{headline} — {detail}")
        self.activity_primary.setText(f"{headline} in {result.elapsed:.1f}s. {detail}.")

        if result.purge_error:
            self.activity_secondary.setText(result.purge_error)
            self.activity_secondary.show()
        else:
            self.activity_secondary.hide()

        # Refresh the disk storage bar immediately
        storage = getattr(self.browser, "storage", None)
        path = getattr(self.browser, "path", None)
        if storage is not None and hasattr(storage, "update_path"):
            try:
                storage.update_path(path)
            except Exception:
                pass

        # Emit an app notification
        notify = getattr(self.browser, "notify", None)
        if callable(notify) and not result.cancelled:
            try:
                notify("Cache & Memory Cleaned", detail, subtitle="File Cleaner")
            except Exception:
                pass

        self.clean_btn.setEnabled(bool(self._selected_categories()))

    def _on_cancel_or_close(self):
        if self._busy_mode in ("scanning", "cleaning"):
            self.stop_workers()
            self._busy_mode = "idle"
            self.rescan_btn.setEnabled(True)
            self.select_safe_btn.setEnabled(True)
            for cb in self._checkboxes.values():
                cb.setEnabled(True)
            self.clean_btn.setEnabled(bool(self._selected_categories()))
            self.cancel_btn.setText("Close")
            self.activity_primary.setText("Operation canceled.")
        else:
            self.close()

    def stop_workers(self):
        self._poll_timer.stop()
        if self._scan_worker is not None:
            self._scan_worker.cancel()
            self._scan_worker = None
        if self._clean_worker is not None:
            self._clean_worker.cancel()
            self._clean_worker = None

    def closeEvent(self, event):
        self.stop_workers()
        super().closeEvent(event)
