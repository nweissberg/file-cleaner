#!/usr/bin/env python3
"""MCP server (and CLI) exposing File Cleaner state, storage analysis, embedded Chromium tabs,
Chromium DevTools Protocol (CDP), live DOM/console/network inspection, and separate-cursor AI browser control.
"""

from collections import Counter
from datetime import datetime, timezone
import json
import os
from pathlib import Path
import plistlib
import stat
import sys
from threading import Event
from time import monotonic

sys.dont_write_bytecode = True

RESOURCES_DIR = Path(__file__).resolve().parent
if str(RESOURCES_DIR) not in sys.path:
    sys.path.insert(0, str(RESOURCES_DIR))

from browser_mcp_bridge import bridge_call, read_bridge_state
from scan_cache import APP_ID, ScanCache, read_json
from scanner import Scan, folder_size, read_folder
from storage import DATA_VOLUME, format_size, volume_for


SERVER_NAME = "file-cleaner"
SERVER_VERSION = "2.0.0"
PROTOCOL_VERSION = "2024-11-05"

APP_SUPPORT_DIR = Path.home() / "Library/Application Support" / APP_ID
UI_STATE_PATH = APP_SUPPORT_DIR / "ui_state.json"
SIDEBAR_PATH = APP_SUPPORT_DIR / "sidebar.json"

_CACHE = ScanCache()


def _iso_time(ts):
    if ts is None:
        return None
    try:
        return datetime.fromtimestamp(ts, tz=timezone.utc).isoformat()
    except (OSError, OverflowError, ValueError):
        return None


def _pid_alive(pid):
    if not isinstance(pid, int) or pid <= 0:
        return False
    try:
        os.kill(pid, 0)
        return True
    except ProcessLookupError:
        return False
    except PermissionError:
        return True


def _resolve_target(path_str):
    if not path_str:
        state = read_json(UI_STATE_PATH)
        if isinstance(state, dict) and state.get("current_path"):
            return Path(state["current_path"])
        return Path.home()
    return Path(os.path.abspath(os.path.expanduser(path_str)))


def tool_get_ui_context():
    state = read_json(UI_STATE_PATH)
    sidebar = read_json(SIDEBAR_PATH)
    bridge = read_bridge_state()
    pins = sidebar.get("pins", []) if isinstance(sidebar, dict) else []
    if not isinstance(state, dict):
        return {
            "ui_open": False,
            "note": "No live File Cleaner UI state recorded yet. Open File Cleaner or pass an explicit path to other tools.",
            "pins": pins,
            "browser_bridge_connected": bridge is not None,
        }
    pid = state.get("pid")
    ui_open = bool(state.get("ui_open")) and _pid_alive(pid)
    browser_info = state.get("browser")
    if ui_open and bridge is not None:
        live = bridge_call("browser_get_state", {}, timeout=3.0)
        if live.get("ok"):
            browser_info = {k: v for k, v in live.items() if k != "ok"}
    return {
        "ui_open": ui_open,
        "updated_at": _iso_time(state.get("updated_at")),
        "current_path": state.get("current_path"),
        "selected_items": state.get("selected_items", []),
        "top_items_in_current_folder": state.get("top_items", []),
        "item_count": state.get("item_count"),
        "pins": state.get("pins", pins),
        "browser_bridge_connected": bridge is not None,
        "browser": browser_info,
    }


def tool_get_storage_summary(path=None):
    volumes = []
    seen_devices = set()
    targets = []
    if path:
        targets.append(_resolve_target(path))
    else:
        targets.append(Path("/"))
        volumes_dir = Path("/Volumes")
        try:
            for entry in sorted(volumes_dir.iterdir()):
                targets.append(entry)
        except OSError:
            pass

    for target in targets:
        try:
            vol = volume_for(target)
        except OSError as exc:
            if path:
                return {"error": f"Could not read volume for {target}: {exc}"}
            continue
        if vol.device in seen_devices:
            continue
        seen_devices.add(vol.device)
        volumes.append({
            "name": vol.name,
            "mount_root": str(vol.root),
            "startup": vol.startup,
            "total_bytes": vol.total,
            "used_bytes": vol.used,
            "available_bytes": vol.available,
            "total_human": format_size(vol.total),
            "used_human": format_size(vol.used),
            "available_human": format_size(vol.available),
            "used_percent": round(vol.used_percent, 1),
        })
    return {"volumes": volumes}


def _cached_folder_bytes(path: Path):
    try:
        info = path.lstat()
    except OSError:
        return None
    if not stat.S_ISDIR(info.st_mode):
        return info.st_blocks * 512
    stamp = [info.st_dev, info.st_ino, info.st_mtime_ns, info.st_ctime_ns]
    saved = _CACHE.get("sizes", path, stamp)
    if saved:
        _scanned, data = saved
        if isinstance(data, list) and data and isinstance(data[0], int):
            return data[0]
    return None


def tool_list_folder(path=None, sort_by="size", limit=50, include_hidden=True, measure_folders=False, max_seconds=5.0):
    target = _resolve_target(path)
    if not target.exists():
        return {"error": f"Path does not exist: {target}"}
    if not target.is_dir():
        return {"error": f"Path is not a directory: {target}"}

    cancel = Event()
    scan = Scan(target, cancel, max_age=3600)
    listing = read_folder(scan, _CACHE)
    if listing.error and not listing.items:
        return {"path": str(target), "error": listing.error, "blocked": listing.blocked}

    deadline = monotonic() + max(0.5, min(float(max_seconds), 20.0))
    rows = []
    for item in listing.items:
        if not include_hidden and item.hidden:
            continue
        item_path = target / item.name
        size_bytes = item.size.bytes
        size_note = item.size.note
        if item.kind == "Folder" and size_bytes is None:
            cached = _cached_folder_bytes(item_path)
            if cached is not None:
                size_bytes = cached
                size_note = "cached"
            elif measure_folders and monotonic() < deadline:
                _scanned, measured = folder_size(item_path, scan, _CACHE)
                size_bytes = measured.bytes
                size_note = measured.note or "measured"
        rows.append({
            "name": item.name,
            "path": str(item_path),
            "kind": item.kind,
            "hidden": item.hidden,
            "size_bytes": size_bytes,
            "size_human": format_size(size_bytes) if size_bytes is not None else (size_note or "unknown"),
            "modified_at": _iso_time(item.modified),
            "size_errors": item.size.errors,
        })

    if measure_folders:
        _CACHE.save()

    if sort_by == "name":
        rows.sort(key=lambda r: r["name"].casefold())
    elif sort_by == "modified":
        rows.sort(key=lambda r: r["modified_at"] or "", reverse=True)
    else:
        rows.sort(key=lambda r: (r["size_bytes"] is not None, r["size_bytes"] or -1), reverse=True)

    limit = max(1, min(int(limit), 200))
    return {
        "path": str(target),
        "total_items": len(rows),
        "returned_items": min(len(rows), limit),
        "items": rows[:limit],
        "error": listing.error or None,
    }


def _classify_path(path: Path):
    home = Path.home().resolve()
    resolved = path
    try:
        resolved = path.resolve()
    except OSError:
        pass
    s = str(path)
    rs = str(resolved)
    name_low = path.name.casefold()

    critical_prefixes = ("/System", "/usr", "/bin", "/sbin", "/Library/Apple", "/private/etc", "/private/var/db")
    for prefix in critical_prefixes:
        if s == prefix or s.startswith(prefix + "/") or rs == prefix or rs.startswith(prefix + "/"):
            if not (s.startswith(str(DATA_VOLUME) + "/Users") or rs.startswith(str(DATA_VOLUME) + "/Users")):
                return {
                    "category": "critical_system",
                    "deletion_risk": "critical",
                    "summary": "macOS system directory (often SIP-protected). Do not delete.",
                }

    if name_low in {".trash", ".trashes"} or "/.Trash/" in s or s.endswith("/.Trash"):
        return {
            "category": "trash",
            "deletion_risk": "low",
            "summary": "macOS Trash folder. Items here were already queued for deletion.",
        }

    regenerable_names = {
        "node_modules": "Node.js dependency folder; regenerable via npm/yarn/pnpm install.",
        ".venv": "Python virtual environment; regenerable from requirements/pyproject.",
        "venv": "Python virtual environment; regenerable from requirements/pyproject.",
        "__pycache__": "Python bytecode cache; automatically regenerated.",
        ".pytest_cache": "Pytest cache; automatically regenerated.",
        ".mypy_cache": "Mypy type-checker cache; automatically regenerated.",
        ".ruff_cache": "Ruff linter cache; automatically regenerated.",
        "deriveddata": "Xcode build intermediates and indexes; safely regenerable by Xcode.",
        ".gradle": "Gradle build cache; regenerable on next build.",
        ".next": "Next.js build output/cache; regenerable via build.",
        ".nuxt": "Nuxt build output/cache; regenerable via build.",
        ".cache": "Generic application/tool cache directory; usually regenerable.",
        "caches": "Cache directory; typically regenerable by the owning app or OS.",
    }
    if name_low in regenerable_names:
        return {
            "category": "regenerable_cache_or_build",
            "deletion_risk": "low",
            "summary": regenerable_names[name_low],
        }

    try:
        rel_home = resolved.relative_to(home)
        parts = rel_home.parts
    except ValueError:
        parts = ()

    if parts:
        if parts[0] == "Library":
            sub = parts[1] if len(parts) > 1 else ""
            if sub in {"Caches", "Logs", "Saved Application State"}:
                return {
                    "category": "user_cache_or_logs",
                    "deletion_risk": "low",
                    "summary": f"User Library '{sub}' folder. Usually safe to clear (apps recreate caches/logs), though closing the owning app first is best.",
                }
            if sub in {"Keychains", "Accounts", "Mail", "Messages", "Safari", "Calendars", "Contacts", "Preferences", "Group Containers", "Containers", "Application Support"}:
                risk = "high" if sub in {"Keychains", "Accounts", "Mail", "Messages", "Preferences"} else "medium"
                return {
                    "category": "user_library_data",
                    "deletion_risk": risk,
                    "summary": f"User Library '{sub}' stores app data, settings, or user state. Deleting may lose app data or reset configuration.",
                }
            if sub in {"CloudStorage", "Mobile Documents"}:
                return {
                    "category": "cloud_storage",
                    "deletion_risk": "high",
                    "summary": "Cloud-synced storage (iCloud/Drive/etc.). Deleting files here can delete them across synced devices.",
                }
            if sub == "Developer":
                return {
                    "category": "developer_library",
                    "deletion_risk": "low_to_medium",
                    "summary": "Xcode / Apple Developer data (DerivedData, Archives, CoreSimulator, DeviceSupport). Caches and old simulators are usually safe to remove; Archives contain app builds.",
                }
            return {
                "category": "user_library_other",
                "deletion_risk": "medium",
                "summary": "Inside ~/Library. Verify which app owns this folder before deleting.",
            }
        if parts[0] in {"Desktop", "Documents", "Pictures", "Movies", "Music"}:
            return {
                "category": "user_personal_data",
                "deletion_risk": "high",
                "summary": f"Inside user's {parts[0]} folder. Likely personal/project files — verify contents before deleting.",
            }
        if parts[0] == "Downloads":
            return {
                "category": "downloads",
                "deletion_risk": "low_to_medium",
                "summary": "Inside ~/Downloads. Often contains installers or temporary downloads, but verify no needed files are inside.",
            }

    if s.startswith("/Applications") or name_low.endswith(".app"):
        return {
            "category": "application_bundle",
            "deletion_risk": "medium",
            "summary": "macOS application bundle. Safe to remove only if you no longer use the app.",
        }
    if s.startswith("/Library"):
        return {
            "category": "local_library",
            "deletion_risk": "high",
            "summary": "System-wide /Library data shared across users (drivers, frameworks, LaunchDaemons, app support). Check carefully before removing.",
        }
    if s.startswith("/private/var/folders") or s.startswith("/tmp") or s.startswith("/private/tmp"):
        return {
            "category": "temporary_data",
            "deletion_risk": "low_to_medium",
            "summary": "Temporary system/app scratch space. macOS cleans this automatically; deleting active temp files while apps run can disrupt them.",
        }

    return {
        "category": "general",
        "deletion_risk": "unknown",
        "summary": "General folder or file. Inspect its contents, modification date, and owning project/app before deleting.",
    }


def _read_bundle_info(path: Path):
    plist_path = path / "Contents" / "Info.plist"
    if not plist_path.is_file():
        plist_path = path / "Info.plist"
    if not plist_path.is_file():
        return None
    try:
        with plist_path.open("rb") as handle:
            data = plistlib.load(handle)
        keys = ("CFBundleName", "CFBundleDisplayName", "CFBundleIdentifier", "CFBundleShortVersionString")
        info = {k: data[k] for k in keys if k in data and isinstance(data[k], str)}
        return info or None
    except Exception:
        return None


def tool_inspect_path(path=None, measure_size=True, max_seconds=4.0):
    target = _resolve_target(path)
    try:
        st = target.lstat()
    except OSError as exc:
        return {"path": str(target), "exists": False, "error": str(exc)}

    is_dir = stat.S_ISDIR(st.st_mode)
    is_link = stat.S_ISLNK(st.st_mode)
    kind = "Link" if is_link else ("Folder" if is_dir else ("File" if stat.S_ISREG(st.st_mode) else "Other"))

    result = {
        "path": str(target),
        "resolved_path": str(target.resolve()) if target.exists() else None,
        "name": target.name or "/",
        "kind": kind,
        "hidden": target.name.startswith(".") or bool(getattr(st, "st_flags", 0) & stat.UF_HIDDEN),
        "modified_at": _iso_time(st.st_mtime),
        "created_at": _iso_time(getattr(st, "st_birthtime", None)),
        "permissions_octal": oct(stat.S_IMODE(st.st_mode)),
        "classification": _classify_path(target),
    }
    if is_link:
        try:
            result["symlink_target"] = os.readlink(target)
        except OSError:
            pass

    if not is_dir:
        result["logical_bytes"] = st.st_size
        result["allocated_bytes"] = st.st_blocks * 512
        result["size_human"] = format_size(st.st_blocks * 512)
        return result

    bundle_info = _read_bundle_info(target)
    if bundle_info:
        result["bundle_info"] = bundle_info

    result["is_git_repo"] = (target / ".git").exists()

    cached = _cached_folder_bytes(target)
    if cached is not None:
        result["allocated_bytes"] = cached
        result["size_human"] = format_size(cached)
        result["size_source"] = "cache"
    elif measure_size:
        cancel = Event()
        scan = Scan(target, cancel, max_age=3600)
        import threading
        timer = threading.Timer(max(0.5, min(float(max_seconds), 15.0)), cancel.set)
        timer.daemon = True
        timer.start()
        try:
            _scanned, measured = folder_size(target, scan, _CACHE)
        finally:
            timer.cancel()
        if measured.bytes is not None:
            result["allocated_bytes"] = measured.bytes
            result["size_human"] = format_size(measured.bytes)
            result["size_source"] = "measured"
            result["size_errors"] = measured.errors
            _CACHE.save()
        else:
            result["size_source"] = measured.note or "timed_out"

    ext_counts = Counter()
    ext_bytes = Counter()
    children = []
    child_count = 0
    subdir_count = 0
    file_count = 0
    try:
        with os.scandir(target) as entries:
            for entry in entries:
                child_count += 1
                try:
                    est = entry.stat(follow_symlinks=False)
                except OSError:
                    continue
                if stat.S_ISDIR(est.st_mode):
                    subdir_count += 1
                    c_bytes = _cached_folder_bytes(target / entry.name)
                    children.append({
                        "name": entry.name,
                        "kind": "Folder",
                        "size_bytes": c_bytes,
                        "size_human": format_size(c_bytes) if c_bytes is not None else "uncached",
                    })
                else:
                    file_count += 1
                    alloc = est.st_blocks * 512
                    ext = Path(entry.name).suffix.lower() or "(no ext)"
                    ext_counts[ext] += 1
                    ext_bytes[ext] += alloc
                    children.append({
                        "name": entry.name,
                        "kind": "Link" if stat.S_ISLNK(est.st_mode) else "File",
                        "size_bytes": alloc,
                        "size_human": format_size(alloc),
                    })
    except OSError as exc:
        result["scan_error"] = str(exc)

    children.sort(key=lambda c: (c["size_bytes"] is not None, c["size_bytes"] or -1), reverse=True)
    result["immediate_counts"] = {
        "total": child_count,
        "folders": subdir_count,
        "files": file_count,
    }
    result["top_immediate_children"] = children[:20]
    result["top_file_extensions"] = [
        {"extension": ext, "count": ext_counts[ext], "size_human": format_size(ext_bytes[ext])}
        for ext, _ in ext_bytes.most_common(10)
    ]
    return result


def tool_find_large_items(prefix=None, limit=30, min_mb=50):
    with _CACHE.lock:
        if _CACHE.records is None:
            _CACHE.load()
        prefix_str = str(_resolve_target(prefix)) if prefix else None
        min_bytes = max(0, int(min_mb * 1_000_000))
        combined = {}
        for table in ("sizes", "visible_sizes"):
            for path_str, record in _CACHE.records[table].items():
                scanned, _stamp, data = record
                if not isinstance(data, list) or not data or not isinstance(data[0], int):
                    continue
                size_bytes = data[0]
                if size_bytes < min_bytes:
                    continue
                if prefix_str and not (path_str == prefix_str or path_str.startswith(prefix_str.rstrip("/") + "/")):
                    continue
                prev = combined.get(path_str)
                if prev is None or scanned > prev[0]:
                    combined[path_str] = (scanned, size_bytes)

    ranked = sorted(combined.items(), key=lambda kv: kv[1][1], reverse=True)
    limit = max(1, min(int(limit), 100))
    return {
        "prefix": prefix_str,
        "min_mb": min_mb,
        "total_matching_cached_folders": len(ranked),
        "items": [
            {
                "path": p,
                "size_bytes": sz,
                "size_human": format_size(sz),
                "scanned_at": _iso_time(ts),
            }
            for p, (ts, sz) in ranked[:limit]
        ],
    }


# ----------------------------------------------------------------------
# Embedded Chromium Browser, DevTools (CDP), & Separate-Cursor AI Tools
# ----------------------------------------------------------------------

_BROWSER_BRIDGE_METHODS = frozenset({
    "browser_get_state",
    "browser_open_tab",
    "browser_switch_tab",
    "browser_close_tab",
    "browser_navigate",
    "browser_toggle_devtools",
    "browser_get_console",
    "browser_get_network",
    "browser_inspect_dom",
    "browser_inspect_storage",
    "browser_eval_js",
    "browser_screenshot",
    "browser_cdp_targets",
    "browser_cdp_send",
    "browser_ai_control",
    "browser_ai_interact",
})

_TAB_TARGET_PROPS = {
    "tab_id": {
        "type": "string",
        "description": "Target tab ID (from browser_get_state, e.g. 'tab-1'). Defaults to the active tab.",
    },
    "tab_index": {
        "type": "integer",
        "minimum": 0,
        "description": "Optional 0-based tab index if tab_id is not supplied.",
    },
}

TOOLS = [
    {
        "name": "get_ui_context",
        "description": (
            "Read the live state of the File Cleaner macOS app: whether it is open, "
            "the folder currently displayed, currently selected files/folders, pinned folders, "
            "top items in the current folder, AND live embedded Chromium browser status (all tabs, CDP port, AI control state)."
        ),
        "inputSchema": {"type": "object", "properties": {}, "additionalProperties": False},
    },
    {
        "name": "get_storage_summary",
        "description": (
            "Get disk capacity, used space, available space, and usage percentage for the "
            "startup disk, all mounted volumes, or the volume containing a specific path."
        ),
        "inputSchema": {
            "type": "object",
            "properties": {
                "path": {"type": "string", "description": "Optional path to inspect its volume. Omit to list startup disk and mounted volumes."}
            },
            "additionalProperties": False,
        },
    },
    {
        "name": "list_folder",
        "description": (
            "List files and subfolders in a directory with sizes (from File Cleaner's scan cache "
            "or live scan), modification dates, and kinds. Read-only."
        ),
        "inputSchema": {
            "type": "object",
            "properties": {
                "path": {"type": "string", "description": "Directory path. Defaults to File Cleaner's current folder."},
                "sort_by": {"type": "string", "enum": ["size", "name", "modified"], "default": "size"},
                "limit": {"type": "integer", "default": 50, "minimum": 1, "maximum": 200},
                "include_hidden": {"type": "boolean", "default": True},
                "measure_folders": {"type": "boolean", "default": False, "description": "Measure uncached subfolder sizes on demand (bounded by max_seconds)."},
                "max_seconds": {"type": "number", "default": 5.0},
            },
            "additionalProperties": False,
        },
    },
    {
        "name": "inspect_path",
        "description": (
            "Perform a deep read-only analysis of a file or folder to determine what it is, "
            "whether it is important to macOS or an application, whether it is safe to delete "
            "(e.g., cache, build artifact, system folder, user data, git repo, app bundle), "
            "its size, top children, and file type breakdown."
        ),
        "inputSchema": {
            "type": "object",
            "properties": {
                "path": {"type": "string", "description": "Path to inspect. Defaults to File Cleaner's current folder."},
                "measure_size": {"type": "boolean", "default": True},
                "max_seconds": {"type": "number", "default": 4.0},
            },
            "additionalProperties": False,
        },
    },
    {
        "name": "find_large_items",
        "description": (
            "Search File Cleaner's persistent scan cache for the largest known folders "
            "(optionally filtered under a path prefix)."
        ),
        "inputSchema": {
            "type": "object",
            "properties": {
                "prefix": {"type": "string", "description": "Optional folder prefix to restrict results (e.g. '~/Library')."},
                "limit": {"type": "integer", "default": 30, "minimum": 1, "maximum": 100},
                "min_mb": {"type": "number", "default": 50},
            },
            "additionalProperties": False,
        },
    },
    # ---- Embedded Chromium Browser & Multi-Tab Tools ----
    {
        "name": "browser_get_state",
        "description": (
            "Get live state of File Cleaner's embedded Chromium browser: visibility, EVERY open tab "
            "(tab_id, index, title, URL, active/loading/zoom/muted/scroll/viewport/DevTools status, "
            "console error & network counts), Chromium DevTools Protocol (CDP) port, and AI cursor control state."
        ),
        "inputSchema": {"type": "object", "properties": {}, "additionalProperties": False},
    },
    {
        "name": "browser_open_tab",
        "description": (
            "Open a new tab in File Cleaner's embedded Chromium browser (automatically opening the browser pane if closed). "
            "Blocked if the user has taken back control."
        ),
        "inputSchema": {
            "type": "object",
            "properties": {
                "url": {"type": "string", "description": "URL, localhost address, local file path, or search query. Omit for New Tab."},
                "switch": {"type": "boolean", "default": True, "description": "Whether to switch focus to the newly opened tab."},
            },
            "additionalProperties": False,
        },
    },
    {
        "name": "browser_switch_tab",
        "description": "Switch the active tab in File Cleaner's embedded Chromium browser by tab_id or tab_index.",
        "inputSchema": {
            "type": "object",
            "properties": {**_TAB_TARGET_PROPS},
            "additionalProperties": False,
        },
    },
    {
        "name": "browser_close_tab",
        "description": "Close a tab in File Cleaner's embedded Chromium browser by tab_id or tab_index.",
        "inputSchema": {
            "type": "object",
            "properties": {**_TAB_TARGET_PROPS},
            "additionalProperties": False,
        },
    },
    {
        "name": "browser_navigate",
        "description": (
            "Navigate any tab in File Cleaner's embedded Chromium browser: go to a URL/search/file, "
            "or perform back, forward, reload, or stop. Respects user Take Back Control."
        ),
        "inputSchema": {
            "type": "object",
            "properties": {
                **_TAB_TARGET_PROPS,
                "action": {"type": "string", "enum": ["goto", "back", "forward", "reload", "stop"], "default": "goto"},
                "url": {"type": "string", "description": "Target URL, localhost:port, local path, or search terms (required when action='goto')."},
                "switch": {"type": "boolean", "default": True, "description": "Switch to the tab when navigating."},
            },
            "additionalProperties": False,
        },
    },
    # ---- DevTools & Full Live Inspection Tools ----
    {
        "name": "browser_toggle_devtools",
        "description": "Show, hide, or toggle the docked Chromium DevTools inspector panel inside any browser tab.",
        "inputSchema": {
            "type": "object",
            "properties": {
                **_TAB_TARGET_PROPS,
                "visible": {"type": "boolean", "description": "True to open DevTools, False to hide, omit to toggle."},
            },
            "additionalProperties": False,
        },
    },
    {
        "name": "browser_get_console",
        "description": (
            "Inspect live console output (log/info/warn/error) and uncaught JavaScript errors/promise rejections "
            "(with stack traces, source files, and line numbers) for any tab or ALL open tabs simultaneously."
        ),
        "inputSchema": {
            "type": "object",
            "properties": {
                **_TAB_TARGET_PROPS,
                "all_tabs": {"type": "boolean", "default": False, "description": "If true, return console logs and errors from every open tab."},
                "level": {"type": "string", "enum": ["info", "warning", "error"], "description": "Optional log level filter."},
                "limit": {"type": "integer", "default": 120, "minimum": 1, "maximum": 500},
                "clear": {"type": "boolean", "default": False, "description": "Clear captured console buffers after reading."},
            },
            "additionalProperties": False,
        },
    },
    {
        "name": "browser_get_network",
        "description": (
            "Inspect live network activity (fetch, XHR requests with status, duration, headers, response previews, "
            "and failures, plus Chromium Performance Resource timings) for any tab or ALL open tabs."
        ),
        "inputSchema": {
            "type": "object",
            "properties": {
                **_TAB_TARGET_PROPS,
                "all_tabs": {"type": "boolean", "default": False, "description": "If true, inspect network logs across every open tab."},
                "url_contains": {"type": "string", "description": "Optional case-insensitive URL substring filter."},
                "failed_only": {"type": "boolean", "default": False, "description": "Return only failed/4xx/5xx requests."},
                "include_resources": {"type": "boolean", "default": True, "description": "Include PerformanceResourceTiming entries (scripts, CSS, images, etc.)."},
                "limit": {"type": "integer", "default": 100, "minimum": 1, "maximum": 400},
                "clear": {"type": "boolean", "default": False, "description": "Clear captured network buffers after reading."},
            },
            "additionalProperties": False,
        },
    },
    {
        "name": "browser_inspect_dom",
        "description": (
            "Inspect the live DOM of any browser tab: query elements by CSS selector with bounding rects, "
            "attributes, text, optional computed CSS styles and outerHTML, or omit selector for a full page outline "
            "and list of visible interactive elements."
        ),
        "inputSchema": {
            "type": "object",
            "properties": {
                **_TAB_TARGET_PROPS,
                "selector": {"type": "string", "description": "Optional CSS selector to query. Omit for full page outline + interactive elements."},
                "interactive_only": {"type": "boolean", "default": False, "description": "List only visible clickable/editable elements."},
                "include_styles": {"type": "boolean", "default": False, "description": "Include key computed CSS properties for each matched element."},
                "include_html": {"type": "boolean", "default": False, "description": "Include outerHTML preview."},
                "limit": {"type": "integer", "default": 60, "minimum": 1, "maximum": 200},
            },
            "additionalProperties": False,
        },
    },
    {
        "name": "browser_inspect_storage",
        "description": (
            "Inspect cookies (including HttpOnly via CDP), localStorage, sessionStorage, "
            "navigation timing, and Chromium Performance metrics for any tab."
        ),
        "inputSchema": {
            "type": "object",
            "properties": {**_TAB_TARGET_PROPS},
            "additionalProperties": False,
        },
    },
    {
        "name": "browser_eval_js",
        "description": (
            "Execute JavaScript inside any browser tab (supports async/await via CDP Runtime.evaluate) "
            "and return the serialized result or exception details."
        ),
        "inputSchema": {
            "type": "object",
            "properties": {
                **_TAB_TARGET_PROPS,
                "expression": {"type": "string", "description": "JavaScript expression or IIFE to evaluate in the tab."},
                "await_promise": {"type": "boolean", "default": True},
                "timeout": {"type": "number", "default": 10.0},
            },
            "required": ["expression"],
            "additionalProperties": False,
        },
    },
    {
        "name": "browser_screenshot",
        "description": (
            "Capture a live PNG screenshot of any browser tab (even background tabs via CDP, or with the AI cursor visible) "
            "and return it directly as an image for visual inspection."
        ),
        "inputSchema": {
            "type": "object",
            "properties": {
                **_TAB_TARGET_PROPS,
                "full_page": {"type": "boolean", "default": False, "description": "Capture beyond the visible viewport via CDP."},
                "include_cursor": {"type": "boolean", "default": False, "description": "Grab the Qt view including the separate AI cursor overlay."},
                "save_path": {"type": "string", "description": "Optional local path to also save the PNG file."},
            },
            "additionalProperties": False,
        },
    },
    {
        "name": "browser_cdp_targets",
        "description": (
            "List EVERY live Chromium DevTools Protocol (CDP) target in the embedded browser "
            "(all tabs, iframes, workers, service workers, DevTools pages) with their target_id, mapped tab_id, and WebSocket URL."
        ),
        "inputSchema": {"type": "object", "properties": {}, "additionalProperties": False},
    },
    {
        "name": "browser_cdp_send",
        "description": (
            "Send ANY raw Chrome DevTools Protocol (CDP) command (or sequential batch of commands on one WebSocket session) "
            "to any tab or CDP target — full DevTools access including DOM, CSS, Network, Runtime, Performance, Accessibility, "
            "Debugger, Storage, Emulation, Log, Page, and Input domains."
        ),
        "inputSchema": {
            "type": "object",
            "properties": {
                **_TAB_TARGET_PROPS,
                "target_id": {"type": "string", "description": "Optional raw CDP target_id from browser_cdp_targets (for iframes/workers/etc.)."},
                "method": {"type": "string", "description": "Single CDP method name (e.g. 'Performance.getMetrics', 'DOM.getDocument', 'Accessibility.getFullAXTree')."},
                "params": {"type": "object", "description": "Parameters object for the single CDP method."},
                "commands": {
                    "type": "array",
                    "description": "Optional list of {method, params} objects executed sequentially on the same CDP session.",
                    "items": {
                        "type": "object",
                        "properties": {
                            "method": {"type": "string"},
                            "params": {"type": "object"},
                        },
                        "required": ["method"],
                    },
                },
                "collect_events": {"type": "boolean", "default": False, "description": "Collect CDP events emitted during the session."},
                "wait_after_ms": {"type": "integer", "default": 0, "minimum": 0, "maximum": 5000, "description": "Optional milliseconds to listen for CDP events after commands finish."},
                "timeout": {"type": "number", "default": 10.0},
            },
            "additionalProperties": False,
        },
    },
    # ---- Separate AI Cursor & User Take Back Control Tools ----
    {
        "name": "browser_ai_control",
        "description": (
            "Manage AI browser control and the separate AI virtual cursor. "
            "When AI takes control, a glowing border, separate animated AI cursor, and 'Take Back Control' banner appear; "
            "the user can click 'Take Back Control', press Esc, or click/scroll/type in the page at any instant to reclaim control. "
            "If the user reclaimed control, do NOT pass resume_after_user_takeover=true unless the user explicitly asked you to resume."
        ),
        "inputSchema": {
            "type": "object",
            "properties": {
                "action": {"type": "string", "enum": ["status", "take", "release"], "default": "status"},
                "reason": {"type": "string", "description": "Short label shown in the browser's AI control banner."},
                "resume_after_user_takeover": {
                    "type": "boolean",
                    "default": False,
                    "description": "Only set true if the user explicitly asked you to resume controlling the browser after taking back control.",
                },
            },
            "additionalProperties": False,
        },
    },
    {
        "name": "browser_ai_interact",
        "description": (
            "Control any browser tab using the separate animated AI virtual cursor without touching the user's real OS mouse cursor. "
            "Dispatches real trusted Chromium input events via CDP (click, hover, move, double_click, right_click, drag, type, press_key, scroll, select_option, focus). "
            "Immediately aborts and returns control_reclaimed_by_user=true if the user takes back control."
        ),
        "inputSchema": {
            "type": "object",
            "properties": {
                **_TAB_TARGET_PROPS,
                "action": {
                    "type": "string",
                    "enum": [
                        "move", "hover", "click", "double_click", "right_click",
                        "drag", "type", "press_key", "scroll", "select_option", "focus",
                    ],
                    "description": "Interaction to perform with the separate AI cursor.",
                },
                "selector": {"type": "string", "description": "CSS selector (supports '>>>' for shadow DOM) to scroll into view, highlight, and target."},
                "x": {"type": "number", "description": "Viewport X coordinate (CSS pixels) if not using selector."},
                "y": {"type": "number", "description": "Viewport Y coordinate (CSS pixels) if not using selector."},
                "to_selector": {"type": "string", "description": "Destination CSS selector for action='drag'."},
                "to_x": {"type": "number", "description": "Destination viewport X for action='drag'."},
                "to_y": {"type": "number", "description": "Destination viewport Y for action='drag'."},
                "text": {"type": "string", "description": "Text to type when action='type'."},
                "clear_first": {"type": "boolean", "default": False, "description": "Select-all and clear field before typing."},
                "press_enter": {"type": "boolean", "default": False, "description": "Press Enter after typing."},
                "key": {"type": "string", "description": "Key name for action='press_key' (e.g. 'Enter', 'Tab', 'Escape', 'ArrowDown', 'a')."},
                "modifiers": {
                    "type": "array",
                    "items": {"type": "string", "enum": ["alt", "ctrl", "meta", "shift"]},
                    "description": "Optional modifier keys held during click/key/scroll.",
                },
                "delta_x": {"type": "number", "default": 0, "description": "Horizontal scroll delta for action='scroll'."},
                "delta_y": {"type": "number", "default": 360, "description": "Vertical scroll delta for action='scroll' (positive scrolls down)."},
                "value": {"type": "string", "description": "Option value for action='select_option'."},
                "status_label": {"type": "string", "description": "Optional short label displayed beside the AI cursor (e.g. 'AI · Submitting form')."},
                "animate": {"type": "boolean", "default": True, "description": "Smoothly animate the separate AI cursor to the target."},
            },
            "required": ["action"],
            "additionalProperties": False,
        },
    },
]


def _dispatch_tool(name, arguments):
    args = arguments if isinstance(arguments, dict) else {}
    if name == "get_ui_context":
        return tool_get_ui_context()
    if name == "get_storage_summary":
        return tool_get_storage_summary(path=args.get("path"))
    if name == "list_folder":
        return tool_list_folder(
            path=args.get("path"),
            sort_by=args.get("sort_by", "size"),
            limit=args.get("limit", 50),
            include_hidden=args.get("include_hidden", True),
            measure_folders=args.get("measure_folders", False),
            max_seconds=args.get("max_seconds", 5.0),
        )
    if name == "inspect_path":
        return tool_inspect_path(
            path=args.get("path"),
            measure_size=args.get("measure_size", True),
            max_seconds=args.get("max_seconds", 4.0),
        )
    if name == "find_large_items":
        return tool_find_large_items(
            prefix=args.get("prefix"),
            limit=args.get("limit", 30),
            min_mb=args.get("min_mb", 50),
        )
    if name in _BROWSER_BRIDGE_METHODS:
        timeout = float(args.get("timeout", 15.0)) + 4.0 if "timeout" in args else 18.0
        return bridge_call(name, args, timeout=timeout)
    raise KeyError(f"Unknown tool: {name}")


def _write_message(message):
    payload = json.dumps(message, separators=(",", ":"), ensure_ascii=False)
    sys.stdout.write(payload + "\n")
    sys.stdout.flush()


def _format_tool_content(tool_name, data):
    if tool_name == "browser_screenshot" and isinstance(data, dict) and data.get("ok") and data.get("png_base64"):
        b64 = data["png_base64"]
        meta = {k: v for k, v in data.items() if k != "png_base64"}
        return [
            {"type": "text", "text": json.dumps(meta, indent=2, ensure_ascii=False)},
            {"type": "image", "data": b64, "mimeType": "image/png"},
        ]
    return [{"type": "text", "text": json.dumps(data, indent=2, ensure_ascii=False)}]


def _handle_request(msg):
    req_id = msg.get("id")
    method = msg.get("method")
    params = msg.get("params") or {}

    if method == "notifications/initialized" or method == "notifications/cancelled":
        return None
    if method == "initialize":
        client_version = params.get("protocolVersion") or PROTOCOL_VERSION
        return {
            "jsonrpc": "2.0",
            "id": req_id,
            "result": {
                "protocolVersion": client_version,
                "capabilities": {"tools": {}},
                "serverInfo": {"name": SERVER_NAME, "version": SERVER_VERSION},
            },
        }
    if method == "ping":
        return {"jsonrpc": "2.0", "id": req_id, "result": {}}
    if method == "tools/list":
        return {"jsonrpc": "2.0", "id": req_id, "result": {"tools": TOOLS}}
    if method == "tools/call":
        tool_name = params.get("name")
        arguments = params.get("arguments") or {}
        try:
            data = _dispatch_tool(tool_name, arguments)
            return {
                "jsonrpc": "2.0",
                "id": req_id,
                "result": {
                    "content": _format_tool_content(tool_name, data),
                    "isError": False,
                },
            }
        except Exception as exc:
            return {
                "jsonrpc": "2.0",
                "id": req_id,
                "result": {
                    "content": [{"type": "text", "text": f"Error running {tool_name}: {exc}"}],
                    "isError": True,
                },
            }
    if req_id is not None:
        return {
            "jsonrpc": "2.0",
            "id": req_id,
            "error": {"code": -32601, "message": f"Method not found: {method}"},
        }
    return None


def run_stdio_server():
    for raw_line in sys.stdin:
        line = raw_line.strip()
        if not line:
            continue
        try:
            msg = json.loads(line)
        except json.JSONDecodeError:
            continue
        response = _handle_request(msg)
        if response is not None:
            _write_message(response)


def run_cli(argv):
    cmd = argv[0] if argv else "context"
    arg = argv[1] if len(argv) > 1 else None
    if cmd == "context":
        out = tool_get_ui_context()
    elif cmd == "storage":
        out = tool_get_storage_summary(path=arg)
    elif cmd == "list":
        out = tool_list_folder(path=arg)
    elif cmd == "inspect":
        out = tool_inspect_path(path=arg)
    elif cmd == "large":
        out = tool_find_large_items(prefix=arg)
    elif cmd == "browser":
        out = bridge_call("browser_get_state")
    elif cmd == "cdp":
        out = bridge_call("browser_cdp_targets")
    else:
        out = {
            "error": f"Unknown CLI command: {cmd}",
            "usage": "file_cleaner_mcp.py --cli [context|storage|list|inspect|large|browser|cdp] [path]",
        }
    print(json.dumps(out, indent=2, ensure_ascii=False))


if __name__ == "__main__":
    if len(sys.argv) > 1 and sys.argv[1] == "--cli":
        run_cli(sys.argv[2:])
    else:
        run_stdio_server()
