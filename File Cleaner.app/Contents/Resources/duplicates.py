"""Exact content-based duplicate file finder and review dialog for File Cleaner.

Verification pipeline:
1. Recursive folder scan grouping regular files (> 0 bytes) by exact byte size (st_size).
2. Fast partial SHA-256 fingerprint (64 KB head + middle + tail) for large candidates,
   or single-pass full SHA-256 for small files (<= 192 KB).
3. Full byte-for-byte SHA-256 verification of remaining candidates.

Only files with identical byte length and identical full SHA-256 digest are grouped as
duplicates, guaranteeing exact content equality regardless of filename or timestamps.
"""

from collections import defaultdict
from concurrent.futures import ThreadPoolExecutor, as_completed
from dataclasses import dataclass
from datetime import datetime
import hashlib
import os
from pathlib import Path
from queue import Empty, SimpleQueue
import re
import stat
import subprocess
from threading import Event, Lock, Thread
from time import monotonic

from PySide6.QtCore import QPoint, QSize, Qt, QTimer
from PySide6.QtGui import QColor, QKeySequence, QShortcut
from PySide6.QtWidgets import (
    QAbstractItemView,
    QApplication,
    QComboBox,
    QDialog,
    QFrame,
    QHBoxLayout,
    QHeaderView,
    QLabel,
    QLineEdit,
    QMenu,
    QMessageBox,
    QProgressBar,
    QPushButton,
    QSizePolicy,
    QStackedWidget,
    QTreeWidget,
    QTreeWidgetItem,
    QVBoxLayout,
    QWidget,
)

from preview_panel import file_kind
from skeleton import SkeletonListPlaceholder
from storage import format_size
from ui_widgets import ResponsiveBarController, ResponsiveButton


PARTIAL_CHUNK = 64 * 1024          # 64 KB head / mid / tail sample
SMALL_FILE_LIMIT = PARTIAL_CHUNK * 3  # <= 192 KB: single-pass full hash
HASH_BUFFER = 1024 * 1024          # 1 MB streaming buffer for full SHA-256
LAZY_SELECT_THRESHOLD = 200        # Above this many duplicates, use lazy selection instead of expanding/selecting all QTreeWidgetItems
MAX_EXPAND_ALL_GROUPS = 100        # Cap Expand All so thousands of groups never freeze the UI

ROLE_NODE_TYPE = Qt.ItemDataRole.UserRole
ROLE_GROUP_HASH = Qt.ItemDataRole.UserRole + 1
ROLE_FILE_PATH = Qt.ItemDataRole.UserRole + 2
ROLE_IS_ORIGINAL = Qt.ItemDataRole.UserRole + 3
ROLE_IS_HARDLINK = Qt.ItemDataRole.UserRole + 4
ROLE_SIZE_BYTES = Qt.ItemDataRole.UserRole + 5


def _natural_key(text: str):
    return tuple(
        int(part) if idx % 2 else part
        for idx, part in enumerate(re.split(r"([0-9]+)", text.casefold()))
    )


def _date_text(timestamp: float | None) -> str:
    if timestamp is None:
        return "—"
    try:
        return datetime.fromtimestamp(timestamp).strftime("%d %b %Y  %H:%M")
    except (OSError, OverflowError, ValueError):
        return "—"


@dataclass(frozen=True)
class DuplicateEntry:
    path: Path
    relative_path: str
    name: str
    size: int
    allocated_bytes: int
    modified: float | None
    created: float | None
    inode: tuple[int, int]
    is_hardlink: bool = False


@dataclass
class DuplicateGroup:
    size: int
    sha256: str
    kind: str
    entries: list[DuplicateEntry]

    @property
    def count(self) -> int:
        return len(self.entries)

    @property
    def distinct_inodes(self) -> int:
        return len({e.inode for e in self.entries})

    @property
    def wasted_bytes(self) -> int:
        return self.size * max(0, self.distinct_inodes - 1)

    @property
    def representative(self) -> DuplicateEntry:
        return self.entries[0]

    @property
    def has_different_names(self) -> bool:
        return len({e.name for e in self.entries}) > 1

    @property
    def has_different_dates(self) -> bool:
        dates = {int(e.modified) for e in self.entries if e.modified is not None}
        return len(dates) > 1

    def ordered_entries(self, keep_policy: str = "oldest") -> list[DuplicateEntry]:
        """Return entries ordered so index 0 is the copy to keep under keep_policy."""
        if keep_policy == "newest":
            return sorted(
                self.entries,
                key=lambda e: (
                    -(e.modified if e.modified is not None else float("-inf")),
                    -(e.created if e.created is not None else float("-inf")),
                    len(e.relative_path),
                    _natural_key(e.relative_path),
                ),
            )
        return sorted(
            self.entries,
            key=lambda e: (
                e.created if e.created is not None else float("inf"),
                e.modified if e.modified is not None else float("inf"),
                len(e.relative_path),
                _natural_key(e.relative_path),
            ),
        )


@dataclass(frozen=True)
class ScanProgress:
    stage: str
    message: str
    current: int = 0
    total: int = 0
    bytes_done: int = 0
    bytes_total: int = 0
    percent: int | None = None


@dataclass(frozen=True)
class ScanComplete:
    groups: list[DuplicateGroup]
    total_files: int
    total_bytes: int
    unreadable: int
    elapsed: float
    cancelled: bool


def _partial_hash(path: Path, size: int) -> str:
    """Compute a fast head + middle + tail SHA-256 fingerprint for files > SMALL_FILE_LIMIT."""
    hasher = hashlib.sha256()
    hasher.update(size.to_bytes(8, "little", signed=False))
    with path.open("rb") as handle:
        hasher.update(handle.read(PARTIAL_CHUNK))
        mid_offset = max(0, (size // 2) - (PARTIAL_CHUNK // 2))
        handle.seek(mid_offset)
        hasher.update(handle.read(PARTIAL_CHUNK))
        tail_offset = max(0, size - PARTIAL_CHUNK)
        handle.seek(tail_offset)
        hasher.update(handle.read(PARTIAL_CHUNK))
    return hasher.hexdigest()


def _full_sha256(path: Path, cancelled: Event, on_chunk=None) -> str | None:
    """Stream the entire file and compute its full SHA-256 content hash."""
    hasher = hashlib.sha256()
    with path.open("rb") as handle:
        while True:
            if cancelled.is_set():
                return None
            chunk = handle.read(HASH_BUFFER)
            if not chunk:
                break
            hasher.update(chunk)
            if on_chunk is not None:
                on_chunk(len(chunk))
    return hasher.hexdigest()


def _probe_media_metadata(path: Path) -> str:
    """Read lightweight macOS Spotlight metadata (dimensions, duration, codecs, type) for a file."""
    attrs = (
        "kMDItemKind",
        "kMDItemPixelWidth",
        "kMDItemPixelHeight",
        "kMDItemDurationSeconds",
        "kMDItemCodecs",
        "kMDItemAudioBitRate",
        "kMDItemVideoBitRate",
        "kMDItemNumberOfPages",
        "kMDItemAcquisitionMake",
        "kMDItemAcquisitionModel",
    )
    cmd = ["/usr/bin/mdls"]
    for attr in attrs:
        cmd.extend(["-name", attr])
    cmd.append(str(path))
    try:
        proc = subprocess.run(cmd, capture_output=True, text=True, timeout=2.5)
    except (OSError, subprocess.SubprocessError):
        return ""
    if proc.returncode != 0 or not proc.stdout:
        return ""

    values: dict[str, str] = {}
    current_key = None
    buffer: list[str] = []
    for raw_line in proc.stdout.splitlines():
        line = raw_line.strip()
        if " = " in raw_line and not raw_line.startswith(" "):
            if current_key is not None:
                values[current_key] = " ".join(buffer).strip()
            key, val = raw_line.split(" = ", 1)
            current_key = key.strip()
            buffer = [val.strip()]
        elif current_key is not None:
            buffer.append(line)
    if current_key is not None:
        values[current_key] = " ".join(buffer).strip()

    def clean(key: str) -> str | None:
        val = values.get(key)
        if not val or val == "(null)":
            return None
        val = val.strip()
        if val.startswith('"') and val.endswith('"') and len(val) >= 2:
            val = val[1:-1]
        return val or None

    parts: list[str] = []
    pw = clean("kMDItemPixelWidth")
    ph = clean("kMDItemPixelHeight")
    if pw and ph:
        parts.append(f"{pw}×{ph}")

    dur = clean("kMDItemDurationSeconds")
    if dur:
        try:
            secs = float(dur)
            if secs >= 3600:
                h = int(secs // 3600)
                m = int((secs % 3600) // 60)
                s = int(secs % 60)
                parts.append(f"{h}:{m:02d}:{s:02d}")
            elif secs >= 60:
                m = int(secs // 60)
                s = int(secs % 60)
                parts.append(f"{m}:{s:02d}")
            elif secs > 0:
                parts.append(f"{secs:.1f}s")
        except ValueError:
            pass

    codecs_raw = clean("kMDItemCodecs")
    if codecs_raw:
        found_codecs = re.findall(r'"([^"]+)"', codecs_raw)
        if found_codecs:
            parts.append(", ".join(found_codecs[:4]))

    pages = clean("kMDItemNumberOfPages")
    if pages:
        parts.append(f"{pages} pages")

    make = clean("kMDItemAcquisitionMake")
    model = clean("kMDItemAcquisitionModel")
    if model:
        if make and make.casefold() not in model.casefold():
            parts.append(f"{make} {model}")
        else:
            parts.append(model)

    return "  ·  ".join(parts)


class DuplicateScanner:
    """Runs exact content duplicate detection on a background thread."""

    def __init__(self, root: Path):
        self.root = Path(os.path.abspath(root))
        self.cancelled = Event()
        self.queue: SimpleQueue = SimpleQueue()
        self._thread: Thread | None = None

    def start(self):
        self._thread = Thread(
            target=self._run,
            name=f"Duplicate scanner ({self.root.name})",
            daemon=True,
        )
        self._thread.start()

    def stop(self):
        self.cancelled.set()

    def _emit(self, event):
        self.queue.put(event)

    def _run(self):
        started = monotonic()
        total_files = 0
        total_bytes = 0
        unreadable = 0

        # Stage 1: Walk directory tree and bucket regular files (> 0 bytes) by exact byte size.
        by_size: dict[int, list[tuple[Path, os.stat_result]]] = defaultdict(list)
        stack: list[Path] = [self.root]
        last_report = 0.0

        self._emit(ScanProgress("walk", "Stage 1/3 · Scanning folder structure…", 0, 0, 0, 0, None))

        while stack and not self.cancelled.is_set():
            current_dir = stack.pop()
            try:
                with os.scandir(current_dir) as entries:
                    for entry in entries:
                        if self.cancelled.is_set():
                            break
                        try:
                            info = entry.stat(follow_symlinks=False)
                        except OSError:
                            unreadable += 1
                            continue
                        mode = info.st_mode
                        if stat.S_ISDIR(mode):
                            stack.append(Path(entry.path))
                        elif stat.S_ISREG(mode):
                            total_files += 1
                            size = info.st_size
                            total_bytes += size
                            if size > 0:
                                by_size[size].append((Path(entry.path), info))
            except OSError:
                unreadable += 1

            now = monotonic()
            if now - last_report >= 0.12:
                last_report = now
                self._emit(
                    ScanProgress(
                        "walk",
                        f"Stage 1/3 · Scanning files… {total_files:,} files found ({format_size(total_bytes)})",
                        0,
                        0,
                        0,
                        0,
                        None,
                    )
                )

        if self.cancelled.is_set():
            self._emit(ScanComplete([], total_files, total_bytes, unreadable, monotonic() - started, True))
            return

        # Keep only sizes shared by at least 2 files.
        size_candidates = [(size, files) for size, files in by_size.items() if len(files) >= 2]
        # Process larger size groups first so progress feels responsive and heavy work is visible.
        size_candidates.sort(key=lambda pair: pair[0] * len(pair[1]), reverse=True)

        small_candidates = []
        large_candidates = []
        for size, files in size_candidates:
            if size <= SMALL_FILE_LIMIT:
                small_candidates.append((size, files))
            else:
                large_candidates.append((size, files))

        max_workers = min(8, max(2, os.cpu_count() or 4))

        # Stage 2: Multi-core partial fingerprint on large files + single-pass full hash on small files.
        stage2_total = sum(len(files) for _, files in small_candidates) + sum(len(files) for _, files in large_candidates)
        confirmed_by_key: dict[tuple[int, str], list[tuple[Path, os.stat_result]]] = defaultdict(list)
        partial_buckets: dict[tuple[int, str], list[tuple[Path, os.stat_result]]] = defaultdict(list)
        inode_full_hash: dict[tuple[int, int], str] = {}
        inode_partial_hash: dict[tuple[int, int], str] = {}

        # Group by unique inode so hard links are hashed only once.
        large_inode_entries: dict[tuple[int, int], tuple[int, list[tuple[Path, os.stat_result]]]] = {}
        for size, files in large_candidates:
            for path, info in files:
                inode = (info.st_dev, info.st_ino)
                if inode not in large_inode_entries:
                    large_inode_entries[inode] = (size, [(path, info)])
                else:
                    large_inode_entries[inode][1].append((path, info))

        small_inode_entries: dict[tuple[int, int], tuple[int, list[tuple[Path, os.stat_result]]]] = {}
        for size, files in small_candidates:
            for path, info in files:
                inode = (info.st_dev, info.st_ino)
                if inode not in small_inode_entries:
                    small_inode_entries[inode] = (size, [(path, info)])
                else:
                    small_inode_entries[inode][1].append((path, info))

        stage2_bytes_total = (
            sum(min(size, SMALL_FILE_LIMIT) for size, _ in large_inode_entries.values())
            + sum(size for size, _ in small_inode_entries.values())
        )
        stage2_done = 0
        stage2_bytes_done = 0

        if stage2_total > 0:
            self._emit(
                ScanProgress(
                    "fingerprint",
                    f"Stage 2/3 · Fingerprinting {stage2_total:,} candidates — 0%",
                    0,
                    stage2_total,
                    0,
                    stage2_bytes_total,
                    0,
                )
            )

            def _stage2_worker(kind: str, inode: tuple[int, int], size: int, path: Path):
                if self.cancelled.is_set():
                    return kind, inode, size, None, False
                try:
                    if kind == "large":
                        digest = _partial_hash(path, size)
                    else:
                        digest = _full_sha256(path, self.cancelled)
                    return kind, inode, size, digest, False
                except OSError:
                    return kind, inode, size, None, True

            with ThreadPoolExecutor(max_workers=max_workers) as pool:
                futures = []
                for inode, (size, entries) in large_inode_entries.items():
                    if self.cancelled.is_set():
                        break
                    futures.append(pool.submit(_stage2_worker, "large", inode, size, entries[0][0]))
                for inode, (size, entries) in small_inode_entries.items():
                    if self.cancelled.is_set():
                        break
                    futures.append(pool.submit(_stage2_worker, "small", inode, size, entries[0][0]))

                for future in as_completed(futures):
                    if self.cancelled.is_set():
                        for pending in futures:
                            pending.cancel()
                        break
                    kind, inode, size, digest, had_error = future.result()
                    if kind == "large":
                        entries = large_inode_entries[inode][1]
                        work_bytes = min(size, SMALL_FILE_LIMIT)
                    else:
                        entries = small_inode_entries[inode][1]
                        work_bytes = size

                    stage2_bytes_done += work_bytes
                    stage2_done += len(entries)

                    if had_error:
                        unreadable += len(entries)
                    elif digest is not None:
                        if kind == "large":
                            inode_partial_hash[inode] = digest
                            partial_buckets[(size, digest)].extend(entries)
                        else:
                            inode_full_hash[inode] = digest
                            confirmed_by_key[(size, digest)].extend(entries)

                    now = monotonic()
                    if now - last_report >= 0.08 or stage2_done >= stage2_total:
                        last_report = now
                        pct = int(min(100, (stage2_bytes_done * 100) // max(1, stage2_bytes_total)))
                        self._emit(
                            ScanProgress(
                                "fingerprint",
                                f"Stage 2/3 · Fingerprinting — {pct}% ({stage2_done:,} / {stage2_total:,})",
                                stage2_done,
                                stage2_total,
                                stage2_bytes_done,
                                stage2_bytes_total,
                                pct,
                            )
                        )

        if self.cancelled.is_set():
            self._emit(ScanComplete([], total_files, total_bytes, unreadable, monotonic() - started, True))
            return

        # Stage 3: Multi-core full byte-for-byte SHA-256 verification on large files matching partial fingerprints.
        verify_buckets = [
            (size, files)
            for (size, _partial), files in partial_buckets.items()
            if len(files) >= 2
        ]
        verify_buckets.sort(key=lambda pair: pair[0] * len(pair[1]), reverse=True)
        verify_total = sum(len(files) for _, files in verify_buckets)

        verify_inode_entries: dict[tuple[int, int], tuple[int, list[tuple[Path, os.stat_result]]]] = {}
        for size, files in verify_buckets:
            for path, info in files:
                inode = (info.st_dev, info.st_ino)
                cached_digest = inode_full_hash.get(inode)
                if cached_digest is not None:
                    confirmed_by_key[(size, cached_digest)].append((path, info))
                    continue
                if inode not in verify_inode_entries:
                    verify_inode_entries[inode] = (size, [(path, info)])
                else:
                    verify_inode_entries[inode][1].append((path, info))

        verify_bytes_total = sum(size for size, _ in verify_inode_entries.values())
        verify_done = verify_total - sum(len(entries) for _, entries in verify_inode_entries.values())
        verify_bytes_done = 0

        if verify_inode_entries:
            self._emit(
                ScanProgress(
                    "verify",
                    f"Stage 3/3 · Verifying SHA-256 — 0% (0 B / {format_size(verify_bytes_total)})",
                    verify_done,
                    verify_total,
                    0,
                    verify_bytes_total,
                    0,
                )
            )

            progress_lock = Lock()

            def _report_verify_progress(force: bool = False):
                nonlocal last_report
                now = monotonic()
                if not force and now - last_report < 0.08:
                    return
                last_report = now
                pct = int(min(100, (verify_bytes_done * 100) // max(1, verify_bytes_total)))
                self._emit(
                    ScanProgress(
                        "verify",
                        f"Stage 3/3 · Verifying SHA-256 — {pct}% ({format_size(verify_bytes_done)} / {format_size(verify_bytes_total)})",
                        verify_done,
                        verify_total,
                        verify_bytes_done,
                        verify_bytes_total,
                        pct,
                    )
                )

            def _on_chunk(nbytes: int):
                nonlocal verify_bytes_done
                with progress_lock:
                    verify_bytes_done += nbytes
                    _report_verify_progress(force=False)

            def _stage3_worker(inode: tuple[int, int], size: int, path: Path):
                if self.cancelled.is_set():
                    return inode, size, None, False
                try:
                    digest = _full_sha256(path, self.cancelled, on_chunk=_on_chunk)
                    return inode, size, digest, False
                except OSError:
                    return inode, size, None, True

            with ThreadPoolExecutor(max_workers=max_workers) as pool:
                futures = []
                for inode, (size, entries) in verify_inode_entries.items():
                    if self.cancelled.is_set():
                        break
                    futures.append(pool.submit(_stage3_worker, inode, size, entries[0][0]))

                for future in as_completed(futures):
                    if self.cancelled.is_set():
                        for pending in futures:
                            pending.cancel()
                        break
                    inode, size, digest, had_error = future.result()
                    entries = verify_inode_entries[inode][1]
                    with progress_lock:
                        verify_done += len(entries)
                        if had_error:
                            unreadable += len(entries)
                        elif digest is not None:
                            inode_full_hash[inode] = digest
                            confirmed_by_key[(size, digest)].extend(entries)
                        _report_verify_progress(force=(verify_done >= verify_total))

        if self.cancelled.is_set():
            self._emit(ScanComplete([], total_files, total_bytes, unreadable, monotonic() - started, True))
            return

        # Stage 4: Build sorted DuplicateGroup objects.
        groups: list[DuplicateGroup] = []
        root_str = str(self.root)
        for (size, sha256), files in confirmed_by_key.items():
            if len(files) < 2:
                continue
            raw_entries = []
            for path, info in files:
                try:
                    rel = os.path.relpath(str(path), root_str)
                except ValueError:
                    rel = str(path)
                created = getattr(info, "st_birthtime", None)
                if created is None or created <= 0:
                    created = info.st_ctime
                raw_entries.append((
                    path,
                    rel,
                    path.name,
                    size,
                    info.st_blocks * 512,
                    info.st_mtime,
                    created,
                    (info.st_dev, info.st_ino),
                ))

            # Oldest copy first (earliest creation/modification time, then shortest path).
            raw_entries.sort(
                key=lambda e: (
                    e[6] if e[6] is not None else float("inf"),
                    e[5] if e[5] is not None else float("inf"),
                    len(e[1]),
                    _natural_key(e[1]),
                )
            )

            seen_inodes: set[tuple[int, int]] = set()
            entries: list[DuplicateEntry] = []
            for path, rel, name, sz, alloc, mtime, ctime, inode in raw_entries:
                is_hl = inode in seen_inodes
                seen_inodes.add(inode)
                entries.append(
                    DuplicateEntry(
                        path=path,
                        relative_path=rel,
                        name=name,
                        size=sz,
                        allocated_bytes=alloc,
                        modified=mtime,
                        created=ctime,
                        inode=inode,
                        is_hardlink=is_hl,
                    )
                )

            kind = file_kind(entries[0].name, "File")
            groups.append(DuplicateGroup(size=size, sha256=sha256, kind=kind, entries=entries))

        groups.sort(
            key=lambda g: (-g.wasted_bytes, -g.count, -g.size, _natural_key(g.representative.name))
        )
        self._emit(
            ScanComplete(
                groups=groups,
                total_files=total_files,
                total_bytes=total_bytes,
                unreadable=unreadable,
                elapsed=monotonic() - started,
                cancelled=False,
            )
        )


class DuplicatesDialog(QDialog):
    """Window listing exact content-verified duplicate files inside a folder."""

    COLUMNS = (
        "Name",
        "Location / Verification",
        "Kind",
        "Size",
        "Wasted / Status",
        "Date Modified",
    )

    def __init__(self, folder_path: Path, browser):
        super().__init__(browser)
        self.folder_path = Path(os.path.abspath(folder_path))
        self.browser = browser
        self.scanner: DuplicateScanner | None = None
        self.groups: list[DuplicateGroup] = []
        self.groups_by_hash: dict[str, DuplicateGroup] = {}
        self._visible_groups: list[DuplicateGroup] = []
        self._lazy_selected_entries: list[DuplicateEntry] = []
        self.scan_meta = (0, 0, 0, 0.0)  # total_files, total_bytes, unreadable, elapsed
        self.expanded_all = False
        self._meta_cache: dict[str, str] = {}
        self._meta_queue: SimpleQueue = SimpleQueue()
        self._meta_generation = 0

        self.setWindowFlag(Qt.WindowType.Window, True)
        self.setAttribute(Qt.WidgetAttribute.WA_DeleteOnClose, True)
        self.setWindowTitle(f"Duplicate Files — {self.folder_path.name or str(self.folder_path)}")
        self.resize(1120, 680)
        self.setMinimumSize(820, 480)

        self._build_ui()
        self._bind_shortcuts()
        self.apply_theme()

        self.poll_timer = QTimer(self)
        self.poll_timer.timeout.connect(self._poll_scanner)

        self.meta_timer = QTimer(self)
        self.meta_timer.timeout.connect(self._poll_metadata)
        self.meta_timer.start(80)

        self.start_scan()

    def _build_ui(self):
        self._responsive_buttons = []
        self._bar_controllers = []
        root = QVBoxLayout(self)
        root.setContentsMargins(16, 14, 16, 14)
        root.setSpacing(10)

        # Header
        header_bar = QWidget(self)
        header = QHBoxLayout(header_bar)
        header.setContentsMargins(0, 0, 0, 0)
        header.setSpacing(10)

        title_col = QVBoxLayout()
        title_col.setSpacing(2)
        self.title_label = QLabel(f"Duplicate Files in “{self.folder_path.name or str(self.folder_path)}”", header_bar)
        self.title_label.setObjectName("DupTitle")
        self.path_label = QLabel(str(self.folder_path), header_bar)
        self.path_label.setObjectName("DupSubtitle")
        self.path_label.setTextInteractionFlags(Qt.TextInteractionFlag.TextSelectableByMouse)
        title_col.addWidget(self.title_label)
        title_col.addWidget(self.path_label)
        header.addLayout(title_col, 1)

        self.scan_btn = self._make_btn("Stop Scan", self._scan_or_stop, icon_name="stop")
        header.addWidget(self.scan_btn, 0, Qt.AlignmentFlag.AlignTop)
        root.addWidget(header_bar)
        self._bar_controllers.append(
            ResponsiveBarController(header_bar, [self.scan_btn], reserve_width=240, spacing=10, margins=0)
        )

        # Summary + Progress banner
        self.summary_frame = QFrame(self)
        self.summary_frame.setObjectName("DupCard")
        sum_layout = QVBoxLayout(self.summary_frame)
        sum_layout.setContentsMargins(12, 9, 12, 9)
        sum_layout.setSpacing(6)

        sum_top = QHBoxLayout()
        sum_top.setSpacing(8)
        self.summary_label = QLabel("Preparing scan…", self.summary_frame)
        self.summary_label.setObjectName("DupSummary")
        self.percent_label = QLabel("", self.summary_frame)
        self.percent_label.setObjectName("DupPercent")
        self.percent_label.hide()
        self.verify_badge = QLabel("Exact Size + Full SHA-256 Content Match", self.summary_frame)
        self.verify_badge.setObjectName("DupBadge")
        sum_top.addWidget(self.summary_label, 1)
        sum_top.addWidget(self.percent_label, 0)
        sum_top.addWidget(self.verify_badge, 0)
        sum_layout.addLayout(sum_top)

        self.progress_bar = QProgressBar(self.summary_frame)
        self.progress_bar.setObjectName("DupProgress")
        self.progress_bar.setTextVisible(False)
        self.progress_bar.setFixedHeight(6)
        self.progress_bar.setRange(0, 0)
        sum_layout.addWidget(self.progress_bar)
        root.addWidget(self.summary_frame)

        # Toolbar: Filter, Keep Policy, Sort, Quick Select, Expand/Collapse
        toolbar_bar = QWidget(self)
        toolbar = QHBoxLayout(toolbar_bar)
        toolbar.setContentsMargins(0, 0, 0, 0)
        toolbar.setSpacing(8)

        self.filter_entry = QLineEdit(toolbar_bar)
        self.filter_entry.setPlaceholderText("Filter by name, subfolder, or kind (e.g. mp4, image)…")
        self.filter_entry.setClearButtonEnabled(True)
        self.filter_entry.textChanged.connect(self._render_tree)
        toolbar.addWidget(self.filter_entry, 1)

        keep_lbl = QLabel("Keep:", toolbar_bar)
        keep_lbl.setObjectName("DupMuted")
        self.keep_combo = QComboBox(toolbar_bar)
        self.keep_combo.setObjectName("DupCombo")
        self.keep_combo.addItem("Keep Oldest", "oldest")
        self.keep_combo.addItem("Keep Newest", "newest")
        self.keep_combo.currentIndexChanged.connect(self._on_keep_policy_changed)
        toolbar.addWidget(keep_lbl)
        toolbar.addWidget(self.keep_combo)

        sort_lbl = QLabel("Sort:", toolbar_bar)
        sort_lbl.setObjectName("DupMuted")
        self.sort_combo = QComboBox(toolbar_bar)
        self.sort_combo.setObjectName("DupCombo")
        self.sort_combo.addItem("Most Wasted Space", "wasted")
        self.sort_combo.addItem("Most Copies", "copies")
        self.sort_combo.addItem("Largest File Size", "size")
        self.sort_combo.addItem("File Type", "kind")
        self.sort_combo.addItem("Name", "name")
        self.sort_combo.currentIndexChanged.connect(self._render_tree)
        toolbar.addWidget(sort_lbl)
        toolbar.addWidget(self.sort_combo)

        self.select_dups_btn = self._make_btn("Select Duplicates (Keep Oldest)", self.select_all_duplicates, icon_name="select_dups")
        self.select_dups_btn.setEnabled(False)
        toolbar.addWidget(self.select_dups_btn)

        self.expand_btn = self._make_btn("Expand All", self.toggle_expand_all, icon_name="expand")
        self.expand_btn.setEnabled(False)
        toolbar.addWidget(self.expand_btn)
        root.addWidget(toolbar_bar)
        self._bar_controllers.append(
            ResponsiveBarController(
                toolbar_bar,
                [self.select_dups_btn, self.expand_btn],
                static_widgets=[keep_lbl, self.keep_combo, sort_lbl, self.sort_combo],
                reserve_width=180,
                spacing=8,
                margins=0,
                mode="progressive",
            )
        )

        # Grouped Results Tree (with Skeleton Placeholder while scanning)
        self.table_frame = QFrame(self)
        self.table_frame.setObjectName("DupTableFrame")
        table_layout = QVBoxLayout(self.table_frame)
        table_layout.setContentsMargins(1, 1, 1, 1)
        table_layout.setSpacing(0)

        self.results_stack = QStackedWidget(self.table_frame)
        self.skeleton_placeholder = SkeletonListPlaceholder(rows=10, app=self.browser, parent=self.results_stack)
        self.results_stack.addWidget(self.skeleton_placeholder)

        self.tree = QTreeWidget(self.results_stack)
        self.tree.setObjectName("DupTree")
        self.tree.setColumnCount(len(self.COLUMNS))
        self.tree.setHeaderLabels(list(self.COLUMNS))
        self.tree.setAlternatingRowColors(True)
        self.tree.setSelectionMode(QAbstractItemView.SelectionMode.ExtendedSelection)
        self.tree.setSelectionBehavior(QAbstractItemView.SelectionBehavior.SelectRows)
        self.tree.setUniformRowHeights(True)
        self.tree.setIconSize(QSize(16, 16))
        self.tree.setContextMenuPolicy(Qt.ContextMenuPolicy.CustomContextMenu)
        self.tree.setFrameShape(QFrame.Shape.NoFrame)
        self.tree.setIndentation(20)

        hdr = self.tree.header()
        hdr.setHighlightSections(False)
        hdr.setStretchLastSection(True)
        hdr.setSectionResizeMode(QHeaderView.ResizeMode.Interactive)
        self.tree.setColumnWidth(0, 270)
        self.tree.setColumnWidth(1, 300)
        self.tree.setColumnWidth(2, 110)
        self.tree.setColumnWidth(3, 95)
        self.tree.setColumnWidth(4, 150)

        self.tree.itemSelectionChanged.connect(self._selection_changed)
        self.tree.itemDoubleClicked.connect(self._item_double_clicked)
        self.tree.itemExpanded.connect(self._on_item_expanded)
        self.tree.customContextMenuRequested.connect(self._show_context_menu)
        self.results_stack.addWidget(self.tree)
        table_layout.addWidget(self.results_stack)
        root.addWidget(self.table_frame, 1)

        # Selected-item Verification & Metadata Strip
        self.details_frame = QFrame(self)
        self.details_frame.setObjectName("DupCard")
        details_layout = QVBoxLayout(self.details_frame)
        details_layout.setContentsMargins(12, 8, 12, 8)
        details_layout.setSpacing(3)
        self.details_primary = QLabel("Select a duplicate group or file to inspect exact verification details.", self.details_frame)
        self.details_primary.setObjectName("DupDetailPrimary")
        self.details_primary.setTextInteractionFlags(Qt.TextInteractionFlag.TextSelectableByMouse)
        self.details_secondary = QLabel("", self.details_frame)
        self.details_secondary.setObjectName("DupDetailSecondary")
        self.details_secondary.setTextInteractionFlags(Qt.TextInteractionFlag.TextSelectableByMouse)
        self.details_secondary.hide()
        details_layout.addWidget(self.details_primary)
        details_layout.addWidget(self.details_secondary)
        root.addWidget(self.details_frame)

        # Footer Actions
        footer_bar = QWidget(self)
        footer = QHBoxLayout(footer_bar)
        footer.setContentsMargins(0, 0, 0, 0)
        footer.setSpacing(6)
        self.status_label = QLabel("", footer_bar)
        self.status_label.setObjectName("DupMuted")
        self.status_label.setSizePolicy(QSizePolicy.Policy.Expanding, QSizePolicy.Policy.Preferred)

        self.preview_btn = self._make_btn("Preview", self.preview_selection, icon_name="preview")
        self.open_folder_btn = self._make_btn("Show in File Cleaner", self.show_in_browser, icon_name="folder")
        self.reveal_btn = self._make_btn("Reveal in Finder", self.reveal_selection, icon_name="finder")
        self.trash_btn = self._make_btn("Move to Trash", self.trash_selection, role="danger", icon_name="trash")
        self.delete_btn = self._make_btn("Delete Permanently", self.permanently_delete_selection, role="danger", icon_name="close")

        for btn in (self.preview_btn, self.open_folder_btn, self.reveal_btn, self.trash_btn, self.delete_btn):
            btn.setEnabled(False)

        footer.addWidget(self.status_label, 1)
        footer.addWidget(self.preview_btn)
        footer.addWidget(self.open_folder_btn)
        footer.addWidget(self.reveal_btn)
        footer.addWidget(self.trash_btn)
        footer.addWidget(self.delete_btn)
        root.addWidget(footer_bar)
        self._bar_controllers.append(
            ResponsiveBarController(
                footer_bar,
                [self.preview_btn, self.open_folder_btn, self.reveal_btn, self.trash_btn, self.delete_btn],
                reserve_width=160,
                spacing=6,
                margins=0,
                mode="progressive",
            )
        )

    def _make_btn(self, text: str, slot, width: int | None = None, role: str = "tool", icon_name: str | None = None) -> ResponsiveButton:
        btn = ResponsiveButton(text, icon_name=icon_name, parent=self)
        btn.setProperty("role", role)
        if width is not None:
            btn.setFixedWidth(width)
        if icon_name:
            self._responsive_buttons.append(btn)
        btn.clicked.connect(slot)
        return btn

    def _bind_shortcuts(self):
        QShortcut(QKeySequence("Ctrl+F"), self).activated.connect(self.filter_entry.setFocus)
        QShortcut(QKeySequence("Ctrl+C"), self).activated.connect(self.copy_selected_paths)
        QShortcut(QKeySequence(Qt.Key.Key_Space), self.tree).activated.connect(self.preview_selection)
        QShortcut(QKeySequence("Ctrl+Backspace"), self.tree).activated.connect(self.trash_selection)
        QShortcut(QKeySequence("Shift+Delete"), self.tree).activated.connect(self.permanently_delete_selection)
        QShortcut(QKeySequence("Shift+Backspace"), self.tree).activated.connect(self.permanently_delete_selection)

    def apply_theme(self):
        c = self.browser.colors
        wasted_accent = "#E08B3E" if self.browser.dark_mode else "#C25E00"
        self._wasted_color = QColor(wasted_accent)
        self._orig_color = QColor("#4CAF7D" if self.browser.dark_mode else "#1E7A48")
        self._muted_color = QColor(c["muted"])
        self._text_color = QColor(c["text"])

        self.setStyleSheet(f"""
            QDialog {{
                background: {c["window"]};
                color: {c["text"]};
            }}
            #DupTitle {{
                color: {c["text"]};
                font-size: 18px;
                font-weight: 700;
                background: transparent;
            }}
            #DupSubtitle {{
                color: {c["muted"]};
                font-size: 11px;
                background: transparent;
            }}
            #DupCard {{
                background: {c["surface"]};
                border: 1px solid {c["line"]};
                border-radius: 9px;
            }}
            #DupSummary {{
                color: {c["text"]};
                font-size: 12px;
                font-weight: 600;
                background: transparent;
            }}
            #DupPercent {{
                color: {c["icon"]};
                font-size: 12px;
                font-weight: 700;
                background: transparent;
            }}
            #DupBadge {{
                color: {c["icon"]};
                font-size: 11px;
                font-weight: 600;
                background: {c["highlight"]};
                border-radius: 5px;
                padding: 2px 8px;
            }}
            #DupProgress {{
                background: {c["line"]};
                border: none;
                border-radius: 3px;
            }}
            #DupProgress::chunk {{
                background: {c["icon"]};
                border-radius: 3px;
            }}
            #DupMuted {{
                color: {c["muted"]};
                font-size: 11px;
                background: transparent;
            }}
            #DupDetailPrimary {{
                color: {c["text"]};
                font-size: 12px;
                background: transparent;
            }}
            #DupDetailSecondary {{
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
            }}
            QLineEdit:focus {{
                border: 1px solid {c["icon"]};
            }}
            #DupCombo {{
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
            #DupTableFrame {{
                background: {c["surface"]};
                border: 1px solid {c["line"]};
                border-radius: 10px;
            }}
            #DupTree {{
                background: {c["surface"]};
                alternate-background-color: {c["alternate"]};
                color: {c["text"]};
                border: none;
                border-radius: 9px;
                font-size: 12px;
                outline: none;
            }}
            #DupTree::item {{
                height: 28px;
                padding: 0 4px;
            }}
            #DupTree::item:selected {{
                background: {c["accent"]};
                color: {c["selected_text"]};
            }}
            #DupTree QHeaderView::section {{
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
        if self.groups:
            self._render_tree()

    # ── Scanning lifecycle ───────────────────────────────────────────────

    def start_scan(self):
        if self.scanner is not None:
            self.scanner.stop()
        self.groups = []
        self.groups_by_hash = {}
        self.tree.clear()
        self.results_stack.setCurrentIndex(0)
        self.expanded_all = False
        self.expand_btn.setText("Expand All")
        self.expand_btn.setEnabled(False)
        self.select_dups_btn.setText(self._select_dups_button_text())
        self.select_dups_btn.setEnabled(False)
        self.scan_btn.setText("Stop Scan")
        self.progress_bar.setRange(0, 0)
        self.progress_bar.show()
        self.percent_label.setText("")
        self.percent_label.hide()
        self.summary_label.setText("Stage 1/3 · Scanning folder for exact duplicate files…")
        self.details_primary.setText("Comparing exact byte size, partial fingerprints, and full SHA-256 content hashes…")
        self.details_secondary.hide()
        self._selection_changed()

        self.scanner = DuplicateScanner(self.folder_path)
        self.scanner.start()
        if not self.poll_timer.isActive():
            self.poll_timer.start(60)

    def _scan_or_stop(self):
        if self.scanner is not None:
            self.scanner.stop()
            self.scan_btn.setText("Stopping…")
            self.scan_btn.setEnabled(False)
        else:
            self.start_scan()

    def _poll_scanner(self):
        if self.scanner is None:
            self.poll_timer.stop()
            return
        latest_progress = None
        complete = None
        while True:
            try:
                event = self.scanner.queue.get_nowait()
            except Empty:
                break
            if isinstance(event, ScanProgress):
                latest_progress = event
            elif isinstance(event, ScanComplete):
                complete = event

        if latest_progress is not None and complete is None:
            self.summary_label.setText(latest_progress.message)
            if latest_progress.percent is not None:
                pct = max(0, min(100, int(latest_progress.percent)))
                self.progress_bar.setRange(0, 100)
                self.progress_bar.setValue(pct)
                self.percent_label.setText(f"{pct}%")
                self.percent_label.show()
            else:
                self.progress_bar.setRange(0, 0)
                self.percent_label.hide()

        if complete is not None:
            self.scanner = None
            self.poll_timer.stop()
            self.progress_bar.hide()
            self.percent_label.hide()
            self.results_stack.setCurrentIndex(1)
            self.scan_btn.setEnabled(True)
            self.scan_btn.setText("Rescan")
            self.scan_meta = (
                complete.total_files,
                complete.total_bytes,
                complete.unreadable,
                complete.elapsed,
            )
            if complete.cancelled:
                self.summary_label.setText(
                    f"Scan stopped after checking {complete.total_files:,} files."
                )
                self.details_primary.setText("Click Rescan to search this folder for duplicates again.")
                return

            self.groups = complete.groups
            self.groups_by_hash = {g.sha256: g for g in self.groups}
            record = getattr(self.browser, "record_duplicate_scan", None)
            if callable(record):
                record(self.folder_path, self.groups)
            self._update_summary()
            self._render_tree()

    def _update_summary(self):
        total_files, total_bytes, unreadable, elapsed = self.scan_meta
        group_count = len(self.groups)
        repeated_files = sum(g.count for g in self.groups)
        extra_copies = sum(max(0, g.count - 1) for g in self.groups)
        wasted = sum(g.wasted_bytes for g in self.groups)

        if group_count == 0:
            msg = f"No exact duplicate files found across {total_files:,} files ({format_size(total_bytes)}) in {elapsed:.1f}s."
        else:
            msg = (
                f"{group_count:,} duplicate {'group' if group_count == 1 else 'groups'}  ·  "
                f"{repeated_files:,} identical files ({extra_copies:,} extra)  ·  "
                f"{format_size(wasted)} reclaimable"
            )
            if total_files:
                msg += f"  (scanned {total_files:,} files in {elapsed:.1f}s)"
        if unreadable:
            msg += f"  ·  {unreadable:,} unreadable skipped"
        self.summary_label.setText(msg)

    # ── Keep policy helpers ──────────────────────────────────────────────

    def _keep_policy(self) -> str:
        return self.keep_combo.currentData() or "oldest"

    def _keep_label(self) -> str:
        return "Keep Newest" if self._keep_policy() == "newest" else "Keep Oldest"

    def _select_dups_button_text(self) -> str:
        return f"Select Duplicates ({self._keep_label()})"

    def _on_keep_policy_changed(self):
        self.select_dups_btn.setText(self._select_dups_button_text())
        self._render_tree()

    # ── Tree rendering & filtering ───────────────────────────────────────

    def _sorted_filtered_groups(self) -> list[DuplicateGroup]:
        query = self.filter_entry.text().strip().casefold()
        result = []
        for grp in self.groups:
            if not query:
                result.append(grp)
                continue
            if (
                query in grp.kind.casefold()
                or query in grp.sha256.casefold()
                or any(
                    query in entry.name.casefold() or query in entry.relative_path.casefold()
                    for entry in grp.entries
                )
            ):
                result.append(grp)

        mode = self.sort_combo.currentData()
        if mode == "copies":
            result.sort(key=lambda g: (-g.count, -g.wasted_bytes, -g.size))
        elif mode == "size":
            result.sort(key=lambda g: (-g.size, -g.count))
        elif mode == "kind":
            result.sort(key=lambda g: (g.kind.casefold(), -g.wasted_bytes))
        elif mode == "name":
            result.sort(key=lambda g: _natural_key(g.representative.name))
        else:
            result.sort(key=lambda g: (-g.wasted_bytes, -g.count, -g.size))
        return result

    def _populate_group_children(self, group_item: QTreeWidgetItem, grp: DuplicateGroup):
        """Lazily populate child file rows for a group when it is expanded."""
        if group_item.childCount() > 0:
            return
        policy = self._keep_policy()
        orig_label = "Original (newest)" if policy == "newest" else "Original (oldest)"
        for copy_idx, entry in enumerate(grp.ordered_entries(policy)):
            is_original = copy_idx == 0
            rel_parent = os.path.dirname(entry.relative_path) or "."
            if is_original:
                role_label = orig_label
            elif entry.is_hardlink:
                role_label = "Duplicate (hard link)"
            else:
                role_label = "Duplicate"

            child = QTreeWidgetItem([
                entry.name,
                rel_parent,
                file_kind(entry.name, "File"),
                format_size(entry.size),
                role_label,
                _date_text(entry.modified),
            ])
            child.setData(0, ROLE_NODE_TYPE, "file")
            child.setData(0, ROLE_GROUP_HASH, grp.sha256)
            child.setData(0, ROLE_FILE_PATH, str(entry.path))
            child.setData(0, ROLE_IS_ORIGINAL, is_original)
            child.setData(0, ROLE_IS_HARDLINK, entry.is_hardlink)
            child.setData(0, ROLE_SIZE_BYTES, entry.size)
            child.setTextAlignment(3, Qt.AlignmentFlag.AlignRight | Qt.AlignmentFlag.AlignVCenter)
            child.setForeground(1, self._muted_color)
            if is_original:
                child.setForeground(4, self._orig_color)
            elif entry.is_hardlink:
                child.setForeground(4, self._muted_color)
            else:
                child.setForeground(4, self._wasted_color)
            child.setToolTip(0, str(entry.path))
            child.setToolTip(1, str(entry.path))
            group_item.addChild(child)

    def _on_item_expanded(self, item: QTreeWidgetItem):
        if item is None or item.data(0, ROLE_NODE_TYPE) != "group":
            return
        if item.childCount() == 0:
            grp = self.groups_by_hash.get(item.data(0, ROLE_GROUP_HASH))
            if grp is not None:
                self._populate_group_children(item, grp)

    def _clear_lazy_selection(self):
        if self._lazy_selected_entries:
            self._lazy_selected_entries = []
            self.select_dups_btn.setText(self._select_dups_button_text())

    def _render_tree(self):
        self.tree.blockSignals(True)
        self.tree.clear()
        self._clear_lazy_selection()

        visible_groups = self._sorted_filtered_groups()
        self._visible_groups = visible_groups
        has_groups = bool(visible_groups)
        self.select_dups_btn.setEnabled(has_groups)
        self.expand_btn.setEnabled(has_groups)

        file_icon = self.browser.icons.get("file")
        auto_expand_count = 15 if len(visible_groups) <= 50 else 5

        for idx, grp in enumerate(visible_groups):
            rep = grp.representative
            group_title = f"{rep.name}  ({grp.count:,} copies)"
            notes = []
            if grp.has_different_names:
                notes.append("diff. names")
            if grp.has_different_dates:
                notes.append("diff. dates")
            note_suffix = f" · {', '.join(notes)}" if notes else ""
            verify_text = f"SHA-256 {grp.sha256[:12]}…{note_suffix}"

            wasted_text = (
                f"{format_size(grp.wasted_bytes)} wasted"
                if grp.wasted_bytes > 0
                else "Hard-linked (0 B extra)"
            )
            dates = [e.modified for e in grp.entries if e.modified is not None]
            if dates:
                oldest_s = _date_text(min(dates))
                newest_s = _date_text(max(dates))
                date_summary = oldest_s if oldest_s == newest_s else f"{oldest_s} → {newest_s}"
            else:
                date_summary = "—"

            group_item = QTreeWidgetItem([
                group_title,
                verify_text,
                grp.kind,
                format_size(grp.size),
                wasted_text,
                date_summary,
            ])
            group_item.setData(0, ROLE_NODE_TYPE, "group")
            group_item.setData(0, ROLE_GROUP_HASH, grp.sha256)
            group_item.setData(0, ROLE_SIZE_BYTES, grp.size)
            group_item.setChildIndicatorPolicy(QTreeWidgetItem.ChildIndicatorPolicy.ShowIndicator)
            if file_icon is not None:
                group_item.setIcon(0, file_icon)
            font = group_item.font(0)
            font.setBold(True)
            group_item.setFont(0, font)
            group_item.setTextAlignment(3, Qt.AlignmentFlag.AlignRight | Qt.AlignmentFlag.AlignVCenter)
            group_item.setForeground(1, self._muted_color)
            if grp.wasted_bytes > 0:
                group_item.setForeground(4, self._wasted_color)
                wfont = group_item.font(4)
                wfont.setBold(True)
                group_item.setFont(4, wfont)
            else:
                group_item.setForeground(4, self._muted_color)

            tooltip = (
                f"Exact byte size: {grp.size:,} bytes\n"
                f"Full SHA-256: {grp.sha256}\n"
                f"Copies: {grp.count:,} ({grp.distinct_inodes:,} distinct on disk)"
            )
            for col in range(len(self.COLUMNS)):
                group_item.setToolTip(col, tooltip)

            self.tree.addTopLevelItem(group_item)
            should_expand = (
                (self.expanded_all and idx < MAX_EXPAND_ALL_GROUPS)
                or idx < auto_expand_count
            )
            if should_expand:
                self._populate_group_children(group_item, grp)
                group_item.setExpanded(True)

        self.tree.blockSignals(False)
        if not visible_groups and self.scanner is None:
            if self.groups:
                self.details_primary.setText("No duplicate groups match your current filter.")
            else:
                self.details_primary.setText("Every scanned file in this folder has unique content.")
            self.details_secondary.hide()
        self._selection_changed()

    # ── Selection helpers ────────────────────────────────────────────────

    def _selected_file_items(self) -> list[QTreeWidgetItem]:
        return [
            item for item in self.tree.selectedItems()
            if item.data(0, ROLE_NODE_TYPE) == "file"
        ]

    def _selected_group_items(self) -> list[QTreeWidgetItem]:
        return [
            item for item in self.tree.selectedItems()
            if item.data(0, ROLE_NODE_TYPE) == "group"
        ]

    def _effective_paths(self, include_group_children: bool = True) -> list[Path]:
        if self._lazy_selected_entries and not self.tree.selectedItems():
            return [e.path for e in self._lazy_selected_entries]
        seen: set[str] = set()
        paths: list[Path] = []
        for item in self.tree.selectedItems():
            ntype = item.data(0, ROLE_NODE_TYPE)
            if ntype == "file":
                p = item.data(0, ROLE_FILE_PATH)
                if p and p not in seen:
                    seen.add(p)
                    paths.append(Path(p))
            elif ntype == "group" and include_group_children:
                if item.childCount() > 0:
                    for i in range(item.childCount()):
                        p = item.child(i).data(0, ROLE_FILE_PATH)
                        if p and p not in seen:
                            seen.add(p)
                            paths.append(Path(p))
                else:
                    grp = self.groups_by_hash.get(item.data(0, ROLE_GROUP_HASH))
                    if grp is not None:
                        for entry in grp.entries:
                            p = str(entry.path)
                            if p not in seen:
                                seen.add(p)
                                paths.append(entry.path)
        return paths

    def select_all_duplicates(self):
        """Select every duplicate copy in all visible groups, keeping the policy-selected copy unselected.

        For large sets (> LAZY_SELECT_THRESHOLD), uses lazy logical selection so thousands of
        groups are never expanded or selected in Qt at once.
        """
        if self._lazy_selected_entries:
            self._clear_lazy_selection()
            self._selection_changed()
            return

        policy = self._keep_policy()
        dup_entries: list[DuplicateEntry] = [
            entry
            for grp in self._visible_groups
            for entry in grp.ordered_entries(policy)[1:]
        ]
        if not dup_entries:
            return

        if len(dup_entries) > LAZY_SELECT_THRESHOLD:
            self.tree.blockSignals(True)
            self.tree.clearSelection()
            self.tree.blockSignals(False)
            self._lazy_selected_entries = dup_entries
            self.select_dups_btn.setText(f"Clear Lazy Selection ({len(dup_entries):,})")
            self._selection_changed()
            return

        self.tree.blockSignals(True)
        self.tree.clearSelection()
        for i in range(self.tree.topLevelItemCount()):
            group_item = self.tree.topLevelItem(i)
            grp = self.groups_by_hash.get(group_item.data(0, ROLE_GROUP_HASH))
            if grp is not None:
                self._populate_group_children(group_item, grp)
            group_item.setExpanded(True)
            for j in range(group_item.childCount()):
                child = group_item.child(j)
                if not child.data(0, ROLE_IS_ORIGINAL):
                    child.setSelected(True)
        self.expanded_all = True
        self.expand_btn.setText("Collapse All")
        self.tree.blockSignals(False)
        self._selection_changed()

    def _select_group_duplicates(self, group_item: QTreeWidgetItem, policy: str | None = None):
        self._clear_lazy_selection()
        self.tree.blockSignals(True)
        self.tree.clearSelection()
        grp = self.groups_by_hash.get(group_item.data(0, ROLE_GROUP_HASH))
        keep_path: str | None = None
        if grp is not None:
            self._populate_group_children(group_item, grp)
            if policy is not None:
                ordered = grp.ordered_entries(policy)
                if ordered:
                    keep_path = str(ordered[0].path)
        group_item.setExpanded(True)
        for j in range(group_item.childCount()):
            child = group_item.child(j)
            if keep_path is not None:
                if child.data(0, ROLE_FILE_PATH) != keep_path:
                    child.setSelected(True)
            elif not child.data(0, ROLE_IS_ORIGINAL):
                child.setSelected(True)
        self.tree.blockSignals(False)
        self._selection_changed()

    def toggle_expand_all(self):
        self.expanded_all = not self.expanded_all
        if self.expanded_all:
            total = self.tree.topLevelItemCount()
            limit = min(total, MAX_EXPAND_ALL_GROUPS)
            self.tree.blockSignals(True)
            for i in range(limit):
                group_item = self.tree.topLevelItem(i)
                grp = self.groups_by_hash.get(group_item.data(0, ROLE_GROUP_HASH))
                if grp is not None:
                    self._populate_group_children(group_item, grp)
                group_item.setExpanded(True)
            self.tree.blockSignals(False)
            self.expand_btn.setText("Collapse All")
            if total > MAX_EXPAND_ALL_GROUPS:
                self.status_label.setText(
                    f"Expanded first {MAX_EXPAND_ALL_GROUPS:,} of {total:,} groups to keep scrolling smooth"
                )
        else:
            self.tree.collapseAll()
            self.expand_btn.setText("Expand All")

    def _count_fully_selected_groups(self, file_items: list[QTreeWidgetItem]) -> int:
        selected_by_hash: dict[str, int] = defaultdict(int)
        for item in file_items:
            h = item.data(0, ROLE_GROUP_HASH)
            if h:
                selected_by_hash[h] += 1
        fully = 0
        for h, cnt in selected_by_hash.items():
            grp = self.groups_by_hash.get(h)
            if grp is not None and cnt >= grp.count:
                fully += 1
        return fully

    def _selection_changed(self):
        tree_selected = self.tree.selectedItems()
        if tree_selected and self._lazy_selected_entries:
            self._clear_lazy_selection()

        if self._lazy_selected_entries:
            cnt = len(self._lazy_selected_entries)
            sel_bytes = sum(e.size for e in self._lazy_selected_entries)
            self.reveal_btn.setEnabled(False)
            self.preview_btn.setEnabled(False)
            self.open_folder_btn.setEnabled(False)
            self.trash_btn.setEnabled(True)
            self.delete_btn.setEnabled(True)
            kept_word = "newest" if self._keep_policy() == "newest" else "oldest"
            self.status_label.setText(
                f"{cnt:,} duplicate files queued (lazy batch mode — {kept_word} copy kept in each group)  ·  {format_size(sel_bytes)}"
            )
            self.details_primary.setText(
                f"Lazy selection ready: {cnt:,} extra copies ({format_size(sel_bytes)}) will be moved to Trash in safe batches."
            )
            self.details_secondary.hide()
            return

        file_items = self._selected_file_items()
        group_items = self._selected_group_items()
        any_paths = self._effective_paths(include_group_children=True)

        self.reveal_btn.setEnabled(bool(any_paths))
        self.preview_btn.setEnabled(len(any_paths) >= 1)
        self.open_folder_btn.setEnabled(len(any_paths) == 1 or (len(file_items) == 1))
        # Only allow Move to Trash when specific file copies are selected (never accidentally on collapsed group headers).
        can_delete = bool(file_items)
        self.trash_btn.setEnabled(can_delete)
        self.delete_btn.setEnabled(can_delete)

        if file_items:
            sel_bytes = sum(int(it.data(0, ROLE_SIZE_BYTES) or 0) for it in file_items)
            fully_selected = self._count_fully_selected_groups(file_items)
            status = f"{len(file_items):,} {'file' if len(file_items) == 1 else 'files'} selected ({format_size(sel_bytes)})"
            if fully_selected:
                status += f"  ·  Warning: all copies of {fully_selected} {'group' if fully_selected == 1 else 'groups'} selected"
            self.status_label.setText(status)
        elif group_items:
            total_copies = 0
            for it in group_items:
                grp = self.groups_by_hash.get(it.data(0, ROLE_GROUP_HASH))
                total_copies += grp.count if grp is not None else it.childCount()
            self.status_label.setText(
                f"{len(group_items):,} {'group' if len(group_items) == 1 else 'groups'} selected ({total_copies:,} files)  ·  Select individual copies or use “{self._select_dups_button_text()}” to trash"
            )
        else:
            shown = self.tree.topLevelItemCount()
            self.status_label.setText(f"{shown:,} {'group' if shown == 1 else 'groups'} shown")

        self._update_details_strip(file_items, group_items)

    def _update_details_strip(self, file_items: list[QTreeWidgetItem], group_items: list[QTreeWidgetItem]):
        focus = file_items[0] if file_items else (group_items[0] if group_items else None)
        if focus is None:
            return
        sha = focus.data(0, ROLE_GROUP_HASH)
        grp = self.groups_by_hash.get(sha)
        if grp is None:
            return

        target_path = (
            Path(focus.data(0, ROLE_FILE_PATH))
            if focus.data(0, ROLE_NODE_TYPE) == "file"
            else grp.representative.path
        )
        primary = (
            f"Verified exact match: {grp.size:,} bytes ({format_size(grp.size)})  ·  "
            f"{grp.count:,} copies  ·  SHA-256: {grp.sha256}"
        )
        self.details_primary.setText(primary)

        cached = self._meta_cache.get(str(target_path))
        if cached is not None:
            self._show_secondary_meta(target_path, cached)
        else:
            self.details_secondary.setText(f"Path: {target_path}")
            self.details_secondary.show()
            self._meta_generation += 1
            gen = self._meta_generation
            Thread(
                target=self._fetch_metadata_bg,
                args=(target_path, gen),
                daemon=True,
            ).start()

    def _fetch_metadata_bg(self, path: Path, generation: int):
        meta = _probe_media_metadata(path)
        self._meta_queue.put((generation, str(path), meta))

    def _poll_metadata(self):
        latest = None
        while True:
            try:
                latest = self._meta_queue.get_nowait()
            except Empty:
                break
        if latest is None:
            return
        generation, path_str, meta = latest
        self._meta_cache[path_str] = meta
        if generation == self._meta_generation:
            self._show_secondary_meta(Path(path_str), meta)

    def _show_secondary_meta(self, path: Path, meta: str):
        if meta:
            self.details_secondary.setText(f"Metadata: {meta}  ·  Path: {path}")
        else:
            self.details_secondary.setText(f"Path: {path}")
        self.details_secondary.show()

    # ── Actions ──────────────────────────────────────────────────────────

    def _item_double_clicked(self, item: QTreeWidgetItem, _column: int):
        if item is not None and item.data(0, ROLE_NODE_TYPE) == "file":
            self.preview_selection()

    def reveal_selection(self):
        paths = self._effective_paths(include_group_children=True)
        if paths:
            self.browser.reveal_paths(*paths[:50])

    def preview_selection(self):
        paths = self._effective_paths(include_group_children=True)
        if paths:
            self.browser.preview_external_file(paths[0])

    def show_in_browser(self):
        paths = self._effective_paths(include_group_children=True)
        if paths:
            self.browser.reveal_in_browser(paths[0])

    def copy_selected_paths(self):
        paths = self._effective_paths(include_group_children=True)
        if paths:
            QApplication.clipboard().setText("\n".join(str(p) for p in paths))

    def copy_selected_hash(self):
        items = self.tree.selectedItems()
        if not items:
            return
        sha = items[0].data(0, ROLE_GROUP_HASH)
        if sha:
            QApplication.clipboard().setText(sha)

    def permanently_delete_selection(self):
        if self._lazy_selected_entries:
            paths = [e.path for e in self._lazy_selected_entries]
        else:
            file_items = self._selected_file_items()
            if not file_items:
                return
            paths = [Path(it.data(0, ROLE_FILE_PATH)) for it in file_items if it.data(0, ROLE_FILE_PATH)]
            fully_selected = self._count_fully_selected_groups(file_items)
            if fully_selected:
                reply = QMessageBox.warning(
                    self,
                    "All Copies Selected",
                    f"You selected every copy in {fully_selected} duplicate "
                    f"{'group' if fully_selected == 1 else 'groups'}.\n\n"
                    "Permanently deleting all of them will leave no copy of that file. This cannot be undone. "
                    "Do you still want to continue?",
                    QMessageBox.StandardButton.Yes | QMessageBox.StandardButton.Cancel,
                    QMessageBox.StandardButton.Cancel,
                )
                if reply != QMessageBox.StandardButton.Yes:
                    return
        if not paths:
            return

        removed = set(paths)

        def on_done():
            self._clear_lazy_selection()
            updated_groups: list[DuplicateGroup] = []
            for grp in self.groups:
                remaining = [e for e in grp.entries if e.path not in removed]
                if len(remaining) >= 2:
                    seen: set[tuple[int, int]] = set()
                    rebuilt: list[DuplicateEntry] = []
                    for e in remaining:
                        is_hl = e.inode in seen
                        seen.add(e.inode)
                        rebuilt.append(
                            DuplicateEntry(
                                path=e.path,
                                relative_path=e.relative_path,
                                name=e.name,
                                size=e.size,
                                allocated_bytes=e.allocated_bytes,
                                modified=e.modified,
                                created=e.created,
                                inode=e.inode,
                                is_hardlink=is_hl,
                            )
                        )
                    updated_groups.append(
                        DuplicateGroup(size=grp.size, sha256=grp.sha256, kind=grp.kind, entries=rebuilt)
                    )
            self.groups = updated_groups
            self.groups_by_hash = {g.sha256: g for g in self.groups}
            self._update_summary()
            self._render_tree()

        self.browser.permanently_delete_paths(paths, parent=self, on_done=on_done)

    def trash_selection(self):
        if self._lazy_selected_entries:
            paths = [e.path for e in self._lazy_selected_entries]
            total_bytes = sum(e.size for e in self._lazy_selected_entries)
        else:
            file_items = self._selected_file_items()
            if not file_items:
                return
            paths = [Path(it.data(0, ROLE_FILE_PATH)) for it in file_items if it.data(0, ROLE_FILE_PATH)]
            if not paths:
                return

            fully_selected = self._count_fully_selected_groups(file_items)
            if fully_selected:
                reply = QMessageBox.warning(
                    self,
                    "All Copies Selected",
                    f"You selected every copy in {fully_selected} duplicate "
                    f"{'group' if fully_selected == 1 else 'groups'}.\n\n"
                    "Moving all of them to Trash will leave no copy of that file in this folder. "
                    "Do you still want to continue?",
                    QMessageBox.StandardButton.Yes | QMessageBox.StandardButton.Cancel,
                    QMessageBox.StandardButton.Cancel,
                )
                if reply != QMessageBox.StandardButton.Yes:
                    return

            total_bytes = sum(int(it.data(0, ROLE_SIZE_BYTES) or 0) for it in file_items)

        trashed, _failed = self.browser.trash_paths(
            paths,
            confirm=True,
            size_hint=f" ({format_size(total_bytes)})",
            parent=self,
        )
        if not trashed:
            return

        self._clear_lazy_selection()

        trashed_set = set(trashed)
        updated_groups: list[DuplicateGroup] = []
        for grp in self.groups:
            remaining = [e for e in grp.entries if e.path not in trashed_set]
            if len(remaining) >= 2:
                # Recompute hard-link flags after removals.
                seen: set[tuple[int, int]] = set()
                rebuilt: list[DuplicateEntry] = []
                for e in remaining:
                    is_hl = e.inode in seen
                    seen.add(e.inode)
                    rebuilt.append(
                        DuplicateEntry(
                            path=e.path,
                            relative_path=e.relative_path,
                            name=e.name,
                            size=e.size,
                            allocated_bytes=e.allocated_bytes,
                            modified=e.modified,
                            created=e.created,
                            inode=e.inode,
                            is_hardlink=is_hl,
                        )
                    )
                updated_groups.append(
                    DuplicateGroup(size=grp.size, sha256=grp.sha256, kind=grp.kind, entries=rebuilt)
                )

        self.groups = updated_groups
        self.groups_by_hash = {g.sha256: g for g in self.groups}
        self._update_summary()
        self._render_tree()

    def _show_context_menu(self, pos: QPoint):
        item = self.tree.itemAt(pos)
        if item is None:
            return
        if not item.isSelected():
            self.tree.clearSelection()
            item.setSelected(True)

        menu = QMenu(self)
        ntype = item.data(0, ROLE_NODE_TYPE)

        if ntype == "group":
            act_sel_oldest = menu.addAction("Select Duplicate Copies (Keep Oldest)")
            act_sel_oldest.triggered.connect(lambda: self._select_group_duplicates(item, "oldest"))

            act_sel_newest = menu.addAction("Select Duplicate Copies (Keep Newest)")
            act_sel_newest.triggered.connect(lambda: self._select_group_duplicates(item, "newest"))

            act_preview = menu.addAction("Preview File")
            act_preview.triggered.connect(self.preview_selection)

            act_reveal_all = menu.addAction("Reveal All Copies in Finder")
            act_reveal_all.triggered.connect(self.reveal_selection)

            menu.addSeparator()
            act_copy_paths = menu.addAction("Copy All Paths")
            act_copy_paths.triggered.connect(self.copy_selected_paths)

            act_copy_hash = menu.addAction("Copy SHA-256 Hash")
            act_copy_hash.triggered.connect(self.copy_selected_hash)
        else:
            act_reveal = menu.addAction("Reveal in Finder")
            act_reveal.triggered.connect(self.reveal_selection)

            act_preview = menu.addAction("Preview")
            act_preview.triggered.connect(self.preview_selection)

            act_show = menu.addAction("Show in File Cleaner")
            act_show.triggered.connect(self.show_in_browser)

            menu.addSeparator()
            act_copy_paths = menu.addAction("Copy Paths")
            act_copy_paths.triggered.connect(self.copy_selected_paths)

            act_copy_hash = menu.addAction("Copy SHA-256 Hash")
            act_copy_hash.triggered.connect(self.copy_selected_hash)

            menu.addSeparator()
            act_trash = menu.addAction("Move to Trash")
            act_trash.triggered.connect(self.trash_selection)
            act_perm = menu.addAction("Delete Permanently…")
            act_perm.triggered.connect(self.permanently_delete_selection)

        menu.exec(self.tree.viewport().mapToGlobal(pos))

    def closeEvent(self, event):
        if self.scanner is not None:
            self.scanner.stop()
            self.scanner = None
        self.poll_timer.stop()
        self.meta_timer.stop()
        if hasattr(self.browser, "_unregister_duplicates_dialog"):
            self.browser._unregister_duplicates_dialog(self)
        super().closeEvent(event)
