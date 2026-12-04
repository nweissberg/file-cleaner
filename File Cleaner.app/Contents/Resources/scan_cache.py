"""Keep a bounded folder map in memory and in a compact, replaceable JSON file."""

from collections import OrderedDict
import json
import os
from pathlib import Path
from tempfile import NamedTemporaryFile
from threading import Lock


APP_ID = "local.nyco3d.file-cleaner"
DEFAULT_REFRESH_MINUTES = 60
MAX_REFRESH_MINUTES = 10_080
DEFAULT_GRID_MAX_SIMULTANEOUS = 1
MIN_GRID_MAX_SIMULTANEOUS = 1
MAX_GRID_MAX_SIMULTANEOUS = 24
GRID_PLAYBACK_MODES = ("sequential", "visible", "manual")
DEFAULT_GRID_PLAYBACK_MODE = "sequential"
DEFAULT_PREVIEW_MEMORY_LIMIT_MB = 256
MIN_PREVIEW_MEMORY_LIMIT_MB = 64
MAX_PREVIEW_MEMORY_LIMIT_MB = 2048
MAX_FOLDER_SIZES = 20_000
MAX_VISIBLE_SIZES = 2_000
MAX_LISTINGS = 100
MAX_LISTING_ITEMS = 20_000


def read_json(path):
    try:
        return json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError, RecursionError):
        return None


def write_json(path, value):
    path.parent.mkdir(parents=True, exist_ok=True)
    temporary = None
    try:
        with NamedTemporaryFile(dir=path.parent, mode="w", encoding="utf-8", delete=False) as stream:
            temporary = Path(stream.name)
            json.dump(value, stream, separators=(",", ":"))
        os.replace(temporary, path)
        temporary = None
    finally:
        if temporary is not None:
            temporary.unlink(missing_ok=True)


def refresh_minutes(settings_path):
    settings = read_json(settings_path)
    value = settings.get("refresh_minutes") if isinstance(settings, dict) else None
    if type(value) is int and 0 <= value <= MAX_REFRESH_MINUTES:
        return value
    return DEFAULT_REFRESH_MINUTES


def grid_preview_settings(settings_path) -> tuple[int, str]:
    settings = read_json(settings_path)
    if not isinstance(settings, dict):
        return DEFAULT_GRID_MAX_SIMULTANEOUS, DEFAULT_GRID_PLAYBACK_MODE
    raw_max = settings.get("grid_max_simultaneous")
    if type(raw_max) is int and MIN_GRID_MAX_SIMULTANEOUS <= raw_max <= MAX_GRID_MAX_SIMULTANEOUS:
        max_sim = raw_max
    else:
        max_sim = DEFAULT_GRID_MAX_SIMULTANEOUS
    raw_mode = settings.get("grid_playback_mode")
    mode = raw_mode if raw_mode in GRID_PLAYBACK_MODES else DEFAULT_GRID_PLAYBACK_MODE
    return max_sim, mode


def preview_memory_limit_mb(settings_path) -> int:
    settings = read_json(settings_path)
    raw = settings.get("preview_memory_limit_mb") if isinstance(settings, dict) else None
    if type(raw) is int and MIN_PREVIEW_MEMORY_LIMIT_MB <= raw <= MAX_PREVIEW_MEMORY_LIMIT_MB:
        return raw
    return DEFAULT_PREVIEW_MEMORY_LIMIT_MB


class ScanCache:
    def __init__(self, path=None):
        self.path = path if path is not None else Path.home() / "Library/Caches" / APP_ID / "scan.json"
        self.lock = Lock()
        self.write_lock = Lock()
        self.records = None
        self.listing_items = 0
        self.revision = self.saved_revision = 0

    def load(self):
        self.records = {table: OrderedDict() for table in ("sizes", "visible_sizes", "listings")}
        document = read_json(self.path)
        if not isinstance(document, dict) or document.get("version") != 1:
            return
        for table in self.records:
            records = document.get(table)
            if not isinstance(records, dict):
                continue
            for path, record in records.items():
                if not isinstance(record, list) or len(record) != 3:
                    continue
                scanned, stamp, data = record
                if not isinstance(scanned, (int, float)) or not isinstance(stamp, list) or not isinstance(data, list):
                    continue
                self.store(table, path, record)

    def get(self, table, path, stamp):
        with self.lock:
            if self.records is None:
                self.load()
            key = os.fspath(path)
            if table == "sizes" and key in self.records["visible_sizes"]:
                table = "visible_sizes"
            records = self.records[table]
            record = records.get(key)
            if record:
                scanned, saved_stamp, data = record
                if saved_stamp == stamp:
                    records.move_to_end(key)
                    return scanned, data
        return None

    def put(self, table, path, stamp, data, scanned):
        with self.lock:
            if self.records is None:
                self.load()
            self.store(table, os.fspath(path), [scanned, stamp, data])
            self.revision += 1

    def store(self, table, path, record):
        # A large subtree should not evict the sizes shown in the browser.
        if table == "sizes" and path in self.records["visible_sizes"]:
            table = "visible_sizes"
        elif table == "visible_sizes":
            self.records["sizes"].pop(path, None)
        records = self.records[table]
        if table != "listings":
            records[path] = record
            records.move_to_end(path)
            limit = MAX_VISIBLE_SIZES if table == "visible_sizes" else MAX_FOLDER_SIZES
            if len(records) > limit:
                records.popitem(last=False)
            return

        previous = records.pop(path, None)
        if previous is not None:
            self.listing_items -= len(previous[2])
        count = len(record[2])
        if count > MAX_LISTING_ITEMS:
            return
        records[path] = record
        self.listing_items += count
        while len(records) > MAX_LISTINGS or self.listing_items > MAX_LISTING_ITEMS:
            _, oldest = records.popitem(last=False)
            self.listing_items -= len(oldest[2])

    def clear(self) -> int:
        """Thread-safely reset all in-memory cache records and remove scan.json on disk."""
        freed = 0
        with self.write_lock:
            with self.lock:
                self.records = {table: OrderedDict() for table in ("sizes", "visible_sizes", "listings")}
                self.listing_items = 0
                self.revision = 0
                self.saved_revision = 0
            try:
                if self.path.exists():
                    freed = self.path.stat().st_size
                    self.path.unlink(missing_ok=True)
            except OSError:
                pass
        return freed

    def save(self):
        with self.write_lock:
            with self.lock:
                if self.saved_revision == self.revision:
                    return
                revision = self.revision
                document = {"version": 1, **{table: dict(records) for table, records in self.records.items()}}
            try:
                write_json(self.path, document)
            except OSError:
                return
            self.saved_revision = revision
