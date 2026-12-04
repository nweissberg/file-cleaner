"""Read directory metadata and measure allocated bytes off the UI thread."""

from dataclasses import dataclass, field, replace
import os
from pathlib import Path
from queue import SimpleQueue
import stat
from threading import Event, Thread
from time import time
from typing import NamedTuple

from scan_cache import DEFAULT_REFRESH_MINUTES, ScanCache


DIRECTORY_FLAGS = os.O_RDONLY | os.O_DIRECTORY
CALCULATING = "Calculating…"


class Size(NamedTuple):
    bytes: int | None = None
    note: str = ""
    errors: int = 0
    blocked: str = ""


@dataclass(frozen=True)
class Item:
    name: str
    kind: str
    modified: float | None
    hidden: bool
    size: Size
    stamp: list[int] | None = None
    scanned_at: float | None = None
    accessed: float | None = None


@dataclass(frozen=True)
class Scan:
    path: Path
    cancelled: Event
    max_age: int = DEFAULT_REFRESH_MINUTES * 60

    def can_reuse(self, scanned_at):
        return 0 <= time() - scanned_at < self.max_age


@dataclass(frozen=True)
class Listing:
    items: list[Item]
    error: str = ""
    blocked: str = ""
    cached_at: float | None = None
    cached_sizes: int = 0


@dataclass(frozen=True)
class Measured:
    name: str
    size: Size
    scanned_at: float | None = None


def folder_stamp(info):
    return [info.st_dev, info.st_ino, info.st_mtime_ns, info.st_ctime_ns]


def unavailable(error, path):
    if isinstance(error, PermissionError):
        return Size(note="Access denied", errors=1, blocked=str(path))
    return Size(note="Unavailable", errors=1)


def read_folder(scan: Scan, cache: ScanCache) -> Listing:
    items = []
    try:
        descriptor = os.open(scan.path, DIRECTORY_FLAGS)
        try:
            # Checking '.' also requires permission to search the directory.
            info = os.stat(".", dir_fd=descriptor)
            stamp = folder_stamp(info)
            saved = cache.get("listings", scan.path, stamp)
            if saved and scan.can_reuse(saved[0]):
                scanned, rows = saved
                try:
                    items = [
                        Item(
                            row[0], row[1], row[2], row[3], Size(*row[4]), row[5],
                            scanned if row[1] != "Folder" else None,
                            row[6] if len(row) > 6 else None,
                        )
                        for row in rows
                    ]
                    return Listing(items, cached_at=scanned)
                except (TypeError, ValueError, IndexError):
                    pass

            scanned = time()
            with os.scandir(descriptor) as entries:
                for entry in entries:
                    if scan.cancelled.is_set():
                        break
                    hidden = entry.name.startswith(".")
                    try:
                        entry_info = entry.stat(follow_symlinks=False)
                    except OSError as error:
                        size = unavailable(error, scan.path / entry.name)
                        items.append(Item(entry.name, "—", None, hidden, size))
                        continue

                    hidden |= bool(getattr(entry_info, "st_flags", 0) & stat.UF_HIDDEN)
                    key = None
                    if stat.S_ISDIR(entry_info.st_mode):
                        kind = "Folder"
                        if entry_info.st_dev == info.st_dev:
                            key = folder_stamp(entry_info)
                        size = Size(note=CALCULATING if key else "Open to scan")
                    else:
                        if stat.S_ISLNK(entry_info.st_mode):
                            kind = "Link"
                        else:
                            kind = "File" if stat.S_ISREG(entry_info.st_mode) else "Other"
                        size = Size(entry_info.st_blocks * 512)
                    items.append(Item(entry.name, kind, entry_info.st_mtime, hidden, size, key,
                                      scanned if kind != "Folder" else None, entry_info.st_atime))

            if not scan.cancelled.is_set() and not any(item.size.errors for item in items):
                rows = [[item.name, item.kind, item.modified, item.hidden, item.size, item.stamp, item.accessed] for item in items]
                cache.put("listings", scan.path, stamp, rows, scanned)
        finally:
            os.close(descriptor)
    except OSError as error:
        return Listing(items, error.strerror or "Unable to read folder", unavailable(error, scan.path).blocked)

    return Listing(items)


@dataclass
class FolderMeasurement:
    path: Path
    info: os.stat_result
    children: list | None = None
    bytes: int = 0
    hard_links: dict[int, int] = field(default_factory=dict)
    hard_link_bytes: int = 0
    errors: int = 0
    blocked: str = ""
    unreadable: Size | None = None

    def read_entries(self, cancelled):
        self.children = []
        self.bytes = self.info.st_blocks * 512
        try:
            descriptor = os.open(self.path, DIRECTORY_FLAGS | os.O_NOFOLLOW)
            try:
                opened = os.fstat(descriptor)
                if (opened.st_dev, opened.st_ino) != (self.info.st_dev, self.info.st_ino):
                    raise OSError("Folder changed during scan")
                os.stat(".", dir_fd=descriptor)
                with os.scandir(descriptor) as entries:
                    for entry in entries:
                        if cancelled.is_set():
                            return
                        try:
                            info = entry.stat(follow_symlinks=False)
                        except OSError as error:
                            self.errors += 1
                            self.blocked = self.blocked or unavailable(error, self.path / entry.name).blocked
                            continue

                        if info.st_dev != self.info.st_dev:
                            continue
                        if stat.S_ISDIR(info.st_mode):
                            self.children.append((self.path / entry.name, info))
                        elif info.st_nlink > 1:
                            self.add_link(info.st_ino, info.st_blocks * 512)
                        else:
                            self.bytes += info.st_blocks * 512
            finally:
                os.close(descriptor)
        except OSError as error:
            self.unreadable = unavailable(error, self.path)
            self.errors += 1
            self.blocked = self.blocked or self.unreadable.blocked

    def add_link(self, inode, size):
        if inode not in self.hard_links:
            self.hard_links[inode] = size
            self.hard_link_bytes += size

    def absorb(self, child):
        self.bytes += child.bytes
        self.errors += child.errors
        self.blocked = self.blocked or child.blocked
        # Move the smaller inode map into the larger one to avoid repeated copies.
        if len(self.hard_links) < len(child.hard_links):
            self.hard_links, child.hard_links = child.hard_links, self.hard_links
            self.hard_link_bytes, child.hard_link_bytes = child.hard_link_bytes, self.hard_link_bytes
        for inode, size in child.hard_links.items():
            self.add_link(inode, size)

    def size(self):
        return self.unreadable or Size(self.bytes + self.hard_link_bytes, errors=self.errors, blocked=self.blocked)


def cached_size(cache, path, stamp):
    saved = cache.get("sizes", path, stamp)
    if saved:
        scanned, data = saved
        try:
            size = Size(*data)
        except TypeError:
            return None
        if size.bytes is not None and not size.errors:
            return scanned, size
    return None


def folder_size(path: Path, scan: Scan, cache: ScanCache) -> tuple[float | None, Size]:
    """Measure every visited folder while counting each hard link once per subtree."""
    try:
        info = path.lstat()
    except OSError as error:
        return None, unavailable(error, path)
    if not stat.S_ISDIR(info.st_mode):
        return None, Size(note="Unavailable", errors=1)

    saved = cached_size(cache, path, folder_stamp(info))
    if saved and scan.can_reuse(saved[0]):
        return saved

    pending = [FolderMeasurement(path, info)]
    while pending and not scan.cancelled.is_set():
        folder = pending[-1]
        if folder.children is None:
            folder.read_entries(scan.cancelled)
        elif folder.children:
            child, child_info = folder.children.pop()
            pending.append(FolderMeasurement(child, child_info))
        else:
            size = folder.size()
            table = "visible_sizes" if len(pending) == 1 else "sizes"
            scanned = time()
            cache.put(table, folder.path, folder_stamp(folder.info), size, scanned)
            pending.pop()
            if not pending:
                return scanned, size
            pending[-1].absorb(folder)
    return None, Size(note="Stopped")


class Scanner:
    def __init__(self, cache=None):
        self.cache = cache if cache is not None else ScanCache()
        self.results = SimpleQueue()

    def start(self, scan):
        # A slow or disconnected mount must not hold up browsing another location.
        Thread(target=self.run, args=(scan,), name="Directory scanner", daemon=True).start()

    def run(self, scan):
        try:
            if scan.cancelled.is_set():
                return
            listing = read_folder(scan, self.cache)
            items = []
            reused = 0
            for item in listing.items:
                if scan.cancelled.is_set():
                    return
                if item.stamp:
                    saved = cached_size(self.cache, scan.path / item.name, item.stamp)
                    if saved:
                        scanned, size = saved
                        if size.bytes is not None:
                            item = replace(item, scanned_at=scanned)
                        if scan.can_reuse(scanned):
                            item = replace(item, size=size)
                            reused += 1
                items.append(item)

            if scan.cancelled.is_set():
                return
            self.results.put((scan, replace(listing, items=items, cached_sizes=reused)))
            checkpoint = time()
            for item in items:
                if scan.cancelled.is_set():
                    return
                if item.size.note == CALCULATING:
                    scanned, size = folder_size(scan.path / item.name, scan, self.cache)
                    if not scan.cancelled.is_set():
                        self.results.put((scan, Measured(item.name, size, scanned if size.bytes is not None else None)))
                    if time() - checkpoint >= 10:
                        self.cache.save()
                        checkpoint = time()
        finally:
            self.cache.save()
            self.results.put((scan, None))
