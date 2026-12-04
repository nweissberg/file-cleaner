"""Visual preview renderers for databases (.sqlite/.sqllite/.db), binary plists, and structured binary files.

All HTML output uses Qt QTextEdit-compatible tables and inline CSS so it renders cleanly
in both dark and light themes without external dependencies.
"""

from __future__ import annotations

from collections import Counter
from datetime import date, datetime
import html
import json
import math
from pathlib import Path
import plistlib
import re
import sqlite3
import stat
import struct
from urllib.parse import quote

from storage import format_size


SQLITE_MAGIC = b"SQLite format 3\x00"
SQLITE_WAL_MAGICS = (b"\x37\x7f\x06\x82", b"\x37\x7f\x06\x83")
SQLITE_JOURNAL_MAGIC = b"\xd9\xd5\x05\xf9\x20\xa1\x63\xd7"

DATABASE_EXTENSIONS = {
    ".db",
    ".sqlite",
    ".sqlite3",
    ".sqllite",
    ".db3",
    ".s3db",
    ".sl3",
    ".sqlite-wal",
    ".sqlite-shm",
}

_SQLITE_ENCODINGS = {
    1: "UTF-8",
    2: "UTF-16LE",
    3: "UTF-16BE",
}


def is_sqlite_header(head: bytes) -> bool:
    return len(head) >= 16 and head[:16] == SQLITE_MAGIC


def is_binary_plist_header(head: bytes) -> bool:
    return len(head) >= 6 and head[:6] == b"bplist"


def is_database_file(path: Path, head: bytes | None = None) -> bool:
    if path.suffix.lower() in DATABASE_EXTENSIONS:
        return True
    if head is not None and is_sqlite_header(head):
        return True
    return False


def _json_plist_default(value):
    if isinstance(value, (bytes, bytearray)):
        preview_hex = value[:12].hex(" ").upper()
        suffix = "…" if len(value) > 12 else ""
        return f"<data {len(value):,} B: {preview_hex}{suffix}>"
    if isinstance(value, (datetime, date)):
        return value.isoformat()
    return str(value)


def decode_binary_plist(path: Path, max_chars: int = 120_000) -> tuple[str, dict] | None:
    """Decode a binary macOS plist into pretty JSON text plus summary metadata."""
    try:
        with path.open("rb") as handle:
            parsed = plistlib.load(handle)
    except Exception:
        return None

    info: dict = {"root_type": type(parsed).__name__}
    if isinstance(parsed, dict):
        info["count"] = len(parsed)
        info["count_label"] = f"{len(parsed):,} {'key' if len(parsed) == 1 else 'keys'}"
        info["sample_keys"] = [str(k) for k in list(parsed.keys())[:8]]
    elif isinstance(parsed, list):
        info["count"] = len(parsed)
        info["count_label"] = f"{len(parsed):,} {'item' if len(parsed) == 1 else 'items'}"
        info["sample_keys"] = []
    else:
        info["count"] = 1
        info["count_label"] = type(parsed).__name__
        info["sample_keys"] = []

    pretty = json.dumps(parsed, indent=2, default=_json_plist_default, ensure_ascii=False)
    if len(pretty) > max_chars:
        pretty = pretty[:max_chars] + "\n\n… (truncated)"
    return pretty, info


def render_binary_plist_html(
    path: Path,
    dark_mode: bool,
    c: dict,
    render_code_fn,
    font_size: int = 12,
) -> tuple[str, str] | None:
    """Render a decoded binary plist with a summary header card + syntax-highlighted JSON."""
    decoded = decode_binary_plist(path)
    if decoded is None:
        return None
    pretty, info = decoded
    badge_bg = "#2A4B7C" if dark_mode else "#DCEBFA"
    badge_fg = "#9AC7FF" if dark_mode else "#154B99"
    pill_bg = c["alternate"]

    keys_html = ""
    if info["sample_keys"]:
        pills = " ".join(
            f'<span style="background:{pill_bg}; color:{c["text"]}; '
            f'font-family:Menlo,Monaco,monospace; font-size:{max(9, font_size - 2)}px; '
            f'padding:1px 5px;">{html.escape(k)}</span>'
            for k in info["sample_keys"]
        )
        more = (
            f' <span style="color:{c["quiet"]}; font-size:{max(9, font_size - 2)}px;">'
            f'+{info["count"] - len(info["sample_keys"]):,} more</span>'
            if info["count"] > len(info["sample_keys"])
            else ""
        )
        keys_html = f'<div style="margin-top:6px; line-height:1.7;">{pills}{more}</div>'

    header = (
        f'<div style="background:{c["surface"]}; border-bottom:1px solid {c["line"]}; '
        f'padding:10px 12px; font-family:-apple-system,BlinkMacSystemFont,sans-serif;">'
        f'<div>'
        f'<span style="background:{badge_bg}; color:{badge_fg}; font-weight:700; '
        f'font-size:{max(9, font_size - 2)}px; padding:2px 6px;">BINARY PLIST</span>'
        f'&nbsp;&nbsp;<span style="color:{c["text"]}; font-weight:600; font-size:{font_size}px;">'
        f'Decoded {html.escape(info["root_type"])} · {html.escape(info["count_label"])}</span>'
        f'</div>'
        f'{keys_html}'
        f'</div>'
    )
    table, _ = render_code_fn(
        Path(path.name + ".json"),
        pretty,
        dark_mode,
        c,
        with_line_numbers=True,
        font_size=font_size,
    )
    return f'<div style="background:{c["window"]};">{header}{table}</div>', f"Property List (Binary · {info['count_label']})"


def render_plist_tile_html(path: Path, dark_mode: bool, c: dict, render_code_fn) -> str | None:
    """Compact syntax-highlighted tile preview for a binary plist."""
    decoded = decode_binary_plist(path, max_chars=2400)
    if decoded is None:
        return None
    pretty, info = decoded
    badge_bg = "#2A4B7C" if dark_mode else "#DCEBFA"
    badge_fg = "#9AC7FF" if dark_mode else "#154B99"
    code_html, _ = render_code_fn(
        Path(path.name + ".json"),
        pretty[:2000],
        dark_mode,
        c,
        with_line_numbers=False,
        font_size=10,
    )
    return (
        f'<div style="padding:4px 6px; background:{c["surface"]};">'
        f'<div style="margin-bottom:4px; font-family:-apple-system,BlinkMacSystemFont,sans-serif; font-size:9px;">'
        f'<span style="background:{badge_bg}; color:{badge_fg}; font-weight:700; padding:1px 4px;">BPLIST</span>'
        f'&nbsp;<span style="color:{c["muted"]};">{html.escape(info["count_label"])}</span>'
        f'</div>'
        f'{code_html}'
        f'</div>'
    )


def _parse_sqlite_header(head: bytes) -> dict:
    """Parse the standard 100-byte SQLite 3 database header."""
    if len(head) < 100 or head[:16] != SQLITE_MAGIC:
        return {}
    raw_page_size = struct.unpack(">H", head[16:18])[0]
    page_size = 65536 if raw_page_size == 1 else raw_page_size
    write_ver = head[18]
    read_ver = head[19]
    journal_mode = "WAL" if (write_ver == 2 or read_ver == 2) else "Rollback Journal"
    change_counter, page_count, _first_freelist, freelist_count = struct.unpack(">IIII", head[24:40])
    schema_cookie, schema_format = struct.unpack(">II", head[40:48])
    encoding_code = struct.unpack(">I", head[56:60])[0]
    user_version = struct.unpack(">I", head[60:64])[0]
    app_id = struct.unpack(">I", head[68:72])[0]
    sqlite_ver_num = struct.unpack(">I", head[96:100])[0]
    ver_str = ""
    if sqlite_ver_num:
        major = sqlite_ver_num // 1_000_000
        minor = (sqlite_ver_num // 1_000) % 1_000
        patch = sqlite_ver_num % 1_000
        ver_str = f"{major}.{minor}.{patch}"
    return {
        "page_size": page_size,
        "journal_mode": journal_mode,
        "page_count": page_count,
        "freelist_count": freelist_count,
        "free_bytes": freelist_count * page_size,
        "encoding": _SQLITE_ENCODINGS.get(encoding_code, f"Code {encoding_code}"),
        "user_version": user_version,
        "schema_format": schema_format,
        "schema_cookie": schema_cookie,
        "change_counter": change_counter,
        "app_id": app_id,
        "sqlite_version": ver_str,
    }


def _open_sqlite_readonly(path: Path) -> sqlite3.Connection | None:
    """Open a SQLite file strictly read-only without ever creating WAL/SHM files."""
    encoded = quote(str(path), safe="/:")
    has_wal = path.with_name(path.name + "-wal").exists()
    uris = (
        [f"file:{encoded}?mode=ro", f"file:{encoded}?mode=ro&immutable=1"]
        if has_wal
        else [f"file:{encoded}?mode=ro&immutable=1", f"file:{encoded}?mode=ro"]
    )
    for uri in uris:
        try:
            conn = sqlite3.connect(uri, uri=True, timeout=0.35)
            conn.execute("PRAGMA query_only = ON;")
            # Verify sqlite_master is readable
            conn.execute("SELECT 1 FROM sqlite_master LIMIT 1;").fetchone()
            return conn
        except sqlite3.Error:
            try:
                conn.close()  # type: ignore[possibly-undefined]
            except Exception:
                pass
    return None


def _quote_ident(name: str) -> str:
    return '"' + name.replace('"', '""') + '"'


def inspect_sqlite(path: Path, max_sample_tables: int = 4, sample_rows: int = 5) -> dict | None:
    """Collect schema, table row counts, and sample rows from a SQLite 3 database."""
    try:
        st = path.lstat()
        with path.open("rb") as handle:
            head = handle.read(100)
    except OSError:
        return None

    if not is_sqlite_header(head):
        return None

    header = _parse_sqlite_header(head)
    result: dict = {
        "file_size": st.st_size,
        "header": header,
        "tables": [],
        "views": [],
        "indexes": [],
        "triggers": [],
        "ddl_blocks": [],
        "samples": [],
        "total_rows": 0,
        "rows_estimated": False,
        "error": "",
    }

    conn = _open_sqlite_readonly(path)
    if conn is None:
        result["error"] = "Database is locked, encrypted, or unreadable — showing header metadata."
        return result

    try:
        # Guard against slow counts on huge tables (cap SQLite VM steps per query)
        step_budget = [0]

        def _progress():
            step_budget[0] += 1
            return 1 if step_budget[0] > 40 else 0

        master_rows = conn.execute(
            "SELECT type, name, tbl_name, sql FROM sqlite_master "
            "WHERE name NOT LIKE 'sqlite_%' ORDER BY type, name LIMIT 200;"
        ).fetchall()

        large_db = st.st_size > 40_000_000
        for obj_type, name, tbl_name, ddl in master_rows:
            if ddl:
                result["ddl_blocks"].append(ddl.strip().rstrip(";") + ";")
            if obj_type == "view":
                result["views"].append(name)
            elif obj_type == "index":
                result["indexes"].append((name, tbl_name))
            elif obj_type == "trigger":
                result["triggers"].append((name, tbl_name))
            elif obj_type == "table":
                cols = []
                pk_cols = []
                try:
                    for _cid, col_name, col_type, _notnull, _dflt, pk in conn.execute(
                        f"PRAGMA table_info({_quote_ident(name)});"
                    ).fetchall():
                        cols.append((col_name, (col_type or "").upper()))
                        if pk:
                            pk_cols.append(col_name)
                except sqlite3.Error:
                    pass

                row_count: int | None = None
                estimated = False
                if len(result["tables"]) < 40:
                    step_budget[0] = 0
                    conn.set_progress_handler(_progress, 25_000)
                    try:
                        if large_db:
                            est = conn.execute(f"SELECT MAX(rowid) FROM {_quote_ident(name)};").fetchone()
                            if est and isinstance(est[0], int):
                                row_count = est[0]
                                estimated = True
                            else:
                                row_count = conn.execute(f"SELECT COUNT(*) FROM {_quote_ident(name)};").fetchone()[0]
                        else:
                            row_count = conn.execute(f"SELECT COUNT(*) FROM {_quote_ident(name)};").fetchone()[0]
                    except sqlite3.Error:
                        row_count = None
                    finally:
                        conn.set_progress_handler(None, 0)

                if row_count is not None:
                    result["total_rows"] += row_count
                    if estimated:
                        result["rows_estimated"] = True
                result["tables"].append({
                    "name": name,
                    "cols": cols,
                    "pk_cols": pk_cols,
                    "rows": row_count,
                    "estimated": estimated,
                })

        # Sort tables by row count descending (keeping empty tables after populated ones)
        result["tables"].sort(key=lambda t: (t["rows"] is None, -(t["rows"] or 0), t["name"].casefold()))

        # Grab sample rows from the top populated tables
        if max_sample_tables > 0 and sample_rows > 0:
            picked = [t for t in result["tables"] if (t["rows"] or 0) > 0][:max_sample_tables]
            for tbl in picked:
                col_names = [col[0] for col in tbl["cols"][:8]]
                if not col_names:
                    continue
                select_cols = ", ".join(_quote_ident(cn) for cn in col_names)
                try:
                    step_budget[0] = 0
                    conn.set_progress_handler(_progress, 25_000)
                    rows = conn.execute(
                        f"SELECT {select_cols} FROM {_quote_ident(tbl['name'])} LIMIT {int(sample_rows)};"
                    ).fetchall()
                except sqlite3.Error:
                    rows = []
                finally:
                    conn.set_progress_handler(None, 0)
                if rows:
                    result["samples"].append({
                        "table": tbl["name"],
                        "columns": tbl["cols"][:8],
                        "truncated_cols": max(0, len(tbl["cols"]) - 8),
                        "rows": rows,
                        "total_rows": tbl["rows"],
                    })
    except sqlite3.Error as exc:
        result["error"] = f"Partial read ({exc})"
    finally:
        try:
            conn.close()
        except Exception:
            pass
    return result


def _format_cell_html(val, dark_mode: bool, c: dict) -> str:
    if val is None:
        return f'<span style="color:{c["quiet"]}; font-style:italic;">NULL</span>'
    if isinstance(val, (bytes, bytearray)):
        badge_bg = "#352C44" if dark_mode else "#F1E8FF"
        badge_fg = "#C678DD" if dark_mode else "#7C3AED"
        return (
            f'<span style="background:{badge_bg}; color:{badge_fg}; '
            f'padding:0 4px; font-size:90%;">&lt;BLOB {format_size(len(val))}&gt;</span>'
        )
    if isinstance(val, bool):
        color = "#D19A66" if dark_mode else "#A90D91"
        return f'<span style="color:{color}; font-weight:600;">{"true" if val else "false"}</span>'
    if isinstance(val, (int, float)):
        color = "#61AFEF" if dark_mode else "#1C01CE"
        return f'<span style="color:{color};">{html.escape(str(val))}</span>'
    text = str(val).replace("\r\n", " ").replace("\n", " ").replace("\r", " ")
    if len(text) > 72:
        text = text[:71] + "…"
    return f'<span style="color:{c["text"]};">{html.escape(text)}</span>'


def render_sqlite_preview_html(
    path: Path,
    dark_mode: bool,
    c: dict,
    render_code_fn,
    font_size: int = 12,
) -> tuple[str, str] | None:
    """Build a visual, syntax-styled SQLite database preview."""
    info = inspect_sqlite(path, max_sample_tables=4, sample_rows=5)
    if info is None:
        return None

    hdr = info["header"]
    tables = info["tables"]
    views = info["views"]
    indexes = info["indexes"]
    triggers = info["triggers"]

    accent_bg = "#1E3A5F" if dark_mode else "#DCEBFA"
    accent_fg = "#7CC0FF" if dark_mode else "#154B99"
    bar_fill = "#5596E8" if dark_mode else "#2164CC"
    bar_track = c["alternate"]
    tbl_name_color = "#61AFEF" if dark_mode else "#0B63B8"
    pk_fg = "#E5C07B" if dark_mode else "#B45309"
    even_bg = c["surface"]
    odd_bg = c["alternate"]

    sections: list[str] = []

    # 1. Header Banner + KPI Strip
    subtitle_parts = []
    if hdr.get("sqlite_version"):
        subtitle_parts.append(f"SQLite {hdr['sqlite_version']}")
    if hdr.get("encoding"):
        subtitle_parts.append(hdr["encoding"])
    if hdr.get("journal_mode"):
        subtitle_parts.append(hdr["journal_mode"])
    if hdr.get("page_size"):
        subtitle_parts.append(f"{hdr['page_size']:,} B pages")
    if hdr.get("user_version"):
        subtitle_parts.append(f"user_version {hdr['user_version']}")

    row_prefix = "~" if info["rows_estimated"] else ""
    free_bytes = hdr.get("free_bytes", 0)
    free_pct = (free_bytes / info["file_size"] * 100.0) if (info["file_size"] > 0 and free_bytes > 0) else 0.0
    size_sub = f"{free_pct:.0f}% free" if free_pct >= 1.0 else f"{hdr.get('page_count', 0):,} pages"

    kpis = [
        ("TABLES", f"{len(tables):,}", f"{len(views):,} views" if views else "user tables"),
        ("ROWS", f"{row_prefix}{info['total_rows']:,}", "estimated" if info["rows_estimated"] else "total records"),
        ("INDEXES", f"{len(indexes):,}", f"{len(triggers):,} triggers" if triggers else "schema indexes"),
        ("SIZE", format_size(info["file_size"]), size_sub),
    ]
    kpi_cells = []
    for k_label, k_val, k_sub in kpis:
        kpi_cells.append(
            f'<td style="width:25%; background:{c["alternate"]}; border:1px solid {c["line"]}; '
            f'padding:7px 8px; vertical-align:top;">'
            f'<div style="font-size:{max(8, font_size - 3)}px; font-weight:700; color:{c["quiet"]}; letter-spacing:0.4px;">{k_label}</div>'
            f'<div style="font-size:{font_size + 3}px; font-weight:700; color:{c["text"]}; margin-top:2px;">{html.escape(k_val)}</div>'
            f'<div style="font-size:{max(8, font_size - 3)}px; color:{c["muted"]}; margin-top:1px;">{html.escape(k_sub)}</div>'
            f'</td>'
        )

    warn_html = ""
    if info["error"]:
        warn_bg = "#3D311E" if dark_mode else "#FEF3C7"
        warn_fg = "#F6C177" if dark_mode else "#92400E"
        warn_html = (
            f'<div style="margin-top:8px; background:{warn_bg}; color:{warn_fg}; '
            f'padding:6px 8px; font-size:{max(9, font_size - 2)}px;">{html.escape(info["error"])}</div>'
        )

    sections.append(
        f'<div style="background:{c["surface"]}; border:1px solid {c["line"]}; padding:10px 12px; margin-bottom:10px; '
        f'font-family:-apple-system,BlinkMacSystemFont,sans-serif;">'
        f'<div style="margin-bottom:8px;">'
        f'<span style="background:{accent_bg}; color:{accent_fg}; font-weight:700; '
        f'font-size:{max(9, font_size - 2)}px; padding:2px 6px;">SQLITE 3</span>'
        f'&nbsp;&nbsp;<span style="color:{c["muted"]}; font-size:{max(10, font_size - 1)}px;">'
        f'{html.escape(" · ".join(subtitle_parts) or "SQLite Database")}</span>'
        f'</div>'
        f'<table cellspacing="4" cellpadding="0" style="width:100%; margin:0 -4px;"><tr>{"".join(kpi_cells)}</tr></table>'
        f'{warn_html}'
        f'</div>'
    )

    # 2. Tables Overview with Proportional Volume Bars
    if tables:
        max_rows = max((t["rows"] or 0) for t in tables) or 1
        table_rows_html = []
        for idx, tbl in enumerate(tables[:30]):
            row_bg = even_bg if idx % 2 == 0 else odd_bg
            cnt = tbl["rows"]
            cnt_str = "—" if cnt is None else (f"~{cnt:,}" if tbl["estimated"] else f"{cnt:,}")
            pct = int(round(((cnt or 0) / max_rows) * 100)) if (cnt and cnt > 0) else 0
            bar_w = max(3, pct) if pct > 0 else 0
            col_names = ", ".join(col[0] for col in tbl["cols"][:4])
            if len(tbl["cols"]) > 4:
                col_names += f", +{len(tbl['cols']) - 4}"
            bar_cell = (
                f'<table cellspacing="0" cellpadding="0" style="width:100%; background:{bar_track}; height:7px;">'
                f'<tr>'
                + (f'<td style="width:{bar_w}%; background:{bar_fill}; height:7px;"></td>' if bar_w > 0 else "")
                + f'<td style="width:{100 - bar_w}%; height:7px;"></td>'
                f'</tr></table>'
            )
            table_rows_html.append(
                f'<tr style="background:{row_bg};">'
                f'<td style="padding:4px 8px; font-family:Menlo,Monaco,monospace; color:{tbl_name_color}; '
                f'font-weight:600; white-space:nowrap; vertical-align:middle;">{html.escape(tbl["name"])}</td>'
                f'<td style="padding:4px 8px; color:{c["muted"]}; font-family:Menlo,Monaco,monospace; '
                f'font-size:{max(9, font_size - 2)}px; vertical-align:middle;">'
                f'{len(tbl["cols"])} cols'
                + (f' <span style="color:{c["quiet"]};">({html.escape(col_names)})</span>' if col_names else "")
                + '</td>'
                f'<td style="padding:4px 8px; width:76px; vertical-align:middle;">{bar_cell}</td>'
                f'<td style="padding:4px 8px; text-align:right; font-family:Menlo,Monaco,monospace; '
                f'color:{c["text"]}; white-space:nowrap; vertical-align:middle;">{html.escape(cnt_str)}</td>'
                f'</tr>'
            )
        extra_note = (
            f'<div style="color:{c["quiet"]}; font-size:{max(9, font_size - 2)}px; margin-top:5px;">'
            f'Showing top 30 of {len(tables):,} tables.</div>'
            if len(tables) > 30
            else ""
        )
        sections.append(
            f'<div style="background:{c["surface"]}; border:1px solid {c["line"]}; padding:10px 12px; margin-bottom:10px;">'
            f'<div style="font-family:-apple-system,BlinkMacSystemFont,sans-serif; font-size:{font_size}px; '
            f'font-weight:700; color:{c["text"]}; margin-bottom:6px;">Tables ({len(tables):,})</div>'
            f'<table cellspacing="0" cellpadding="0" style="width:100%; border:1px solid {c["line"]}; '
            f'font-size:{max(10, font_size - 1)}px;">'
            f'<tr style="background:{c["heading"]};">'
            f'<th style="text-align:left; padding:4px 8px; color:{c["muted"]}; font-weight:600; border-bottom:1px solid {c["line"]};">Table</th>'
            f'<th style="text-align:left; padding:4px 8px; color:{c["muted"]}; font-weight:600; border-bottom:1px solid {c["line"]};">Columns</th>'
            f'<th style="text-align:left; padding:4px 8px; color:{c["muted"]}; font-weight:600; border-bottom:1px solid {c["line"]};">Volume</th>'
            f'<th style="text-align:right; padding:4px 8px; color:{c["muted"]}; font-weight:600; border-bottom:1px solid {c["line"]};">Rows</th>'
            f'</tr>'
            f'{"".join(table_rows_html)}</table>{extra_note}</div>'
        )

    # 3. Sample Rows Preview for top populated tables
    for sample in info["samples"]:
        col_headers = []
        for col_name, col_type in sample["columns"]:
            type_hint = f' <span style="color:{c["quiet"]}; font-weight:400;">{html.escape(col_type[:12])}</span>' if col_type else ""
            col_headers.append(
                f'<th style="text-align:left; padding:4px 7px; color:{c["muted"]}; font-weight:600; '
                f'border-bottom:1px solid {c["line"]}; border-right:1px solid {c["line"]}; white-space:nowrap;">'
                f'{html.escape(col_name)}{type_hint}</th>'
            )
        data_rows_html = []
        for r_idx, row in enumerate(sample["rows"]):
            r_bg = even_bg if r_idx % 2 == 0 else odd_bg
            cells = "".join(
                f'<td style="padding:3px 7px; border-right:1px solid {c["line"]}; '
                f'white-space:nowrap; vertical-align:top;">{_format_cell_html(val, dark_mode, c)}</td>'
                for val in row
            )
            data_rows_html.append(f'<tr style="background:{r_bg};">{cells}</tr>')

        extra_cols = f" · +{sample['truncated_cols']} more cols" if sample["truncated_cols"] else ""
        total_note = f" of {sample['total_rows']:,}" if sample["total_rows"] is not None else ""
        sections.append(
            f'<div style="background:{c["surface"]}; border:1px solid {c["line"]}; padding:10px 12px; margin-bottom:10px;">'
            f'<div style="font-family:-apple-system,BlinkMacSystemFont,sans-serif; font-size:{font_size}px; '
            f'font-weight:700; color:{c["text"]}; margin-bottom:6px;">'
            f'<span style="color:{tbl_name_color}; font-family:Menlo,Monaco,monospace;">{html.escape(sample["table"])}</span>'
            f' <span style="color:{c["muted"]}; font-weight:400; font-size:{max(9, font_size - 2)}px;">'
            f'· first {len(sample["rows"])}{total_note} rows{extra_cols}</span></div>'
            f'<table cellspacing="0" cellpadding="0" style="width:100%; border:1px solid {c["line"]}; '
            f'font-family:Menlo,Monaco,monospace; font-size:{max(9, font_size - 1)}px;">'
            f'<tr style="background:{c["heading"]};">{"".join(col_headers)}</tr>'
            f'{"".join(data_rows_html)}</table></div>'
        )

    # 4. Syntax-Highlighted SQL Schema DDL
    if info["ddl_blocks"]:
        ddl_text = "\n\n".join(info["ddl_blocks"])
        if len(ddl_text) > 16_000:
            ddl_text = ddl_text[:16_000] + "\n\n-- … (schema truncated)"
        ddl_html, _ = render_code_fn(
            Path("schema.sql"),
            ddl_text,
            dark_mode,
            c,
            with_line_numbers=True,
            font_size=max(10, font_size - 1),
            wrap_lines=False,
        )
        sections.append(
            f'<div style="background:{c["surface"]}; border:1px solid {c["line"]}; margin-bottom:10px;">'
            f'<div style="font-family:-apple-system,BlinkMacSystemFont,sans-serif; font-size:{font_size}px; '
            f'font-weight:700; color:{c["text"]}; padding:8px 12px; border-bottom:1px solid {c["line"]};">'
            f'Schema SQL ({len(info["ddl_blocks"]):,} definitions)</div>'
            f'{ddl_html}</div>'
        )

    # Keep pk_fg referenced if views/indexes exist as a compact footer pill list
    if views:
        view_pills = " ".join(
            f'<span style="background:{c["alternate"]}; color:{pk_fg}; '
            f'font-family:Menlo,Monaco,monospace; font-size:{max(9, font_size - 2)}px; padding:1px 5px;">'
            f'{html.escape(v)}</span>'
            for v in views[:16]
        )
        sections.append(
            f'<div style="background:{c["surface"]}; border:1px solid {c["line"]}; padding:8px 12px; margin-bottom:10px;">'
            f'<div style="font-family:-apple-system,BlinkMacSystemFont,sans-serif; font-size:{max(10, font_size - 1)}px; '
            f'font-weight:700; color:{c["text"]}; margin-bottom:5px;">Views ({len(views):,})</div>'
            f'<div style="line-height:1.7;">{view_pills}</div></div>'
        )

    kind_label = f"SQLite Database · {len(tables):,} {'table' if len(tables) == 1 else 'tables'}"
    if info["total_rows"]:
        kind_label += f" · {row_prefix}{info['total_rows']:,} rows"
    return f'<div style="padding:10px; background:{c["window"]};">{"".join(sections)}</div>', kind_label


def render_sqlite_tile_html(path: Path, dark_mode: bool, c: dict) -> str | None:
    """Compact visual database card for folder/multi-select grid tiles."""
    info = inspect_sqlite(path, max_sample_tables=0, sample_rows=0)
    if info is None:
        return None

    tables = info["tables"]
    accent_bg = "#1E3A5F" if dark_mode else "#DCEBFA"
    accent_fg = "#7CC0FF" if dark_mode else "#154B99"
    bar_fill = "#5596E8" if dark_mode else "#2164CC"
    tbl_color = "#61AFEF" if dark_mode else "#0B63B8"
    max_rows = max((t["rows"] or 0) for t in tables) if tables else 1
    max_rows = max(max_rows, 1)

    rows_html = []
    for tbl in tables[:7]:
        cnt = tbl["rows"]
        cnt_str = "—" if cnt is None else f"{cnt:,}"
        pct = int(round(((cnt or 0) / max_rows) * 100)) if (cnt and cnt > 0) else 0
        bar_w = max(5, pct) if pct > 0 else 0
        rows_html.append(
            f'<tr>'
            f'<td style="padding:2px 4px 2px 0; font-family:Menlo,Monaco,monospace; font-size:9px; '
            f'color:{tbl_color}; white-space:nowrap;">{html.escape(tbl["name"][:22])}</td>'
            f'<td style="padding:2px 4px; width:44px; vertical-align:middle;">'
            f'<table cellspacing="0" cellpadding="0" style="width:100%; background:{c["alternate"]}; height:5px;"><tr>'
            + (f'<td style="width:{bar_w}%; background:{bar_fill}; height:5px;"></td>' if bar_w > 0 else "")
            + f'<td style="width:{100 - bar_w}%; height:5px;"></td></tr></table></td>'
            f'<td style="padding:2px 0 2px 4px; text-align:right; font-family:Menlo,Monaco,monospace; '
            f'font-size:9px; color:{c["muted"]}; white-space:nowrap;">{cnt_str}</td>'
            f'</tr>'
        )
    if not rows_html:
        rows_html.append(
            f'<tr><td style="color:{c["quiet"]}; font-size:10px; padding:4px 0;">Empty schema</td></tr>'
        )

    row_prefix = "~" if info["rows_estimated"] else ""
    summary = f"{len(tables):,} {'table' if len(tables) == 1 else 'tables'} · {row_prefix}{info['total_rows']:,} rows"
    return (
        f'<div style="padding:7px 8px; background:{c["surface"]}; font-family:-apple-system,BlinkMacSystemFont,sans-serif;">'
        f'<div style="margin-bottom:5px;">'
        f'<span style="background:{accent_bg}; color:{accent_fg}; font-weight:700; font-size:9px; padding:1px 5px;">SQLITE</span>'
        f'&nbsp;<span style="color:{c["text"]}; font-weight:600; font-size:10px;">{html.escape(path.name)}</span>'
        f'</div>'
        f'<div style="color:{c["muted"]}; font-size:9px; margin-bottom:5px;">{html.escape(summary)}</div>'
        f'<table cellspacing="0" cellpadding="0" style="width:100%;">{"".join(rows_html)}</table>'
        f'</div>'
    )


# ---------------------------------------------------------------------------
# Visual Binary Fingerprint & Clue Extractor (for non-SQLite .db / binary data)
# ---------------------------------------------------------------------------


def _shannon_entropy(data: bytes) -> float:
    if not data:
        return 0.0
    total = len(data)
    counts = Counter(data)
    return -sum((n / total) * math.log2(n / total) for n in counts.values())


def _entropy_verdict(entropy: float) -> tuple[str, str]:
    if entropy < 1.5:
        return "Sparse / Mostly Zero", "#6E7280"
    if entropy < 5.0:
        return "Text-Rich / Structured", "#4EC9B0"
    if entropy < 6.8:
        return "Structured Binary", "#5596E8"
    if entropy < 7.6:
        return "Dense / Packed Binary", "#E5C07B"
    return "Encrypted or Compressed", "#C678DD"


def _byte_composition(data: bytes) -> dict:
    total = len(data)
    if total == 0:
        return {"text": 0.0, "null": 0.0, "ctrl": 0.0, "high": 0.0}
    nulls = data.count(0)
    printable = sum(1 for b in data if (32 <= b < 127) or b in (9, 10, 13))
    high = sum(1 for b in data if b >= 128)
    ctrl = max(0, total - nulls - printable - high)
    return {
        "text": printable / total * 100.0,
        "null": nulls / total * 100.0,
        "ctrl": ctrl / total * 100.0,
        "high": high / total * 100.0,
    }


def detect_binary_signature(path: Path, head: bytes, entropy: float) -> tuple[str, str, str]:
    """Return (badge_text, title, description) for known binary / database formats."""
    suffix = path.suffix.lower()
    if head[:4] in SQLITE_WAL_MAGICS or suffix == ".sqlite-wal":
        return (
            "SQLITE WAL",
            "SQLite Write-Ahead Log (.sqlite-wal)",
            "Journal file holding uncommitted database transactions alongside a SQLite database. "
            "Deleting it while the main database is open can cause data loss.",
        )
    if head[:8] == SQLITE_JOURNAL_MAGIC:
        return (
            "SQLITE JOURNAL",
            "SQLite Rollback Journal",
            "Temporary transaction rollback journal created by SQLite during writes.",
        )
    if suffix == ".sqlite-shm":
        return (
            "SQLITE SHM",
            "SQLite Shared-Memory Index (.sqlite-shm)",
            "Memory-mapped WAL index companion file recreated automatically by SQLite.",
        )
    if head[:4] in (b"\x00\x05\x31\x62", b"\x62\x31\x05\x00", b"\x00\x06\x15\x61", b"\x61\x15\x06\x00"):
        return (
            "BERKELEY DB",
            "Berkeley DB Key-Value Store",
            "Embedded binary B-Tree / Hash key-value database file.",
        )
    if head[:4] in (b"\x13\x57\x9a\xce", b"\xce\x9a\x57\x13", b"\x13\x57\x9a\xcf"):
        return (
            "GDBM",
            "GNU DBM Key-Value Database",
            "Indexed binary key-value store used by Unix/macOS tools.",
        )
    if head[:4] == b"T-DB":
        return (
            "REALM DB",
            "Realm Mobile / App Database",
            "Structured binary object database used by macOS/iOS apps.",
        )
    if head[:2] == b"\x1f\x8b":
        return ("GZIP", "Gzip-Compressed Binary Data", "Compressed stream stored with a database/binary extension.")
    if head[:4] == b"\x28\xb5\x2f\xfd":
        return ("ZSTD", "Zstandard-Compressed Data", "Zstd-compressed binary payload or cache.")
    if head[:6] == b"bplist":
        return ("BPLIST", "Apple Binary Property List", "Binary-encoded macOS property list configuration.")
    if suffix in DATABASE_EXTENSIONS:
        if entropy >= 7.6:
            return (
                "ENCRYPTED DB",
                "Encrypted or Compressed Database (e.g. SQLCipher)",
                "Very high byte entropy indicates this database is encrypted or compressed — "
                "its table structure cannot be read without a key.",
            )
        return (
            "BINARY DB",
            "Proprietary / Structured Binary Database",
            "Non-SQLite binary database or app cache. Check the byte map and extracted clues below to see what app or data it stores.",
        )
    return (
        "BINARY",
        "Binary Data File",
        "Non-text binary file — inspect its byte composition, visual map, and readable strings below.",
    )


def _sample_file_blocks(path: Path, file_size: int, num_blocks: int = 48, block_size: int = 256) -> list[str]:
    """Sample evenly spaced blocks across the file and classify each block for the visual map."""
    if file_size <= 0:
        return []
    blocks: list[str] = []
    try:
        with path.open("rb") as handle:
            actual_blocks = min(num_blocks, max(1, (file_size + block_size - 1) // block_size))
            for i in range(actual_blocks):
                if actual_blocks == 1:
                    offset = 0
                else:
                    offset = int(i * max(0, file_size - block_size) / (actual_blocks - 1))
                handle.seek(offset)
                chunk = handle.read(block_size)
                if not chunk:
                    continue
                comp = _byte_composition(chunk)
                ent = _shannon_entropy(chunk)
                if comp["null"] >= 80.0:
                    blocks.append("zero")
                elif comp["text"] >= 58.0:
                    blocks.append("text")
                elif ent >= 7.3:
                    blocks.append("dense")
                else:
                    blocks.append("struct")
    except OSError:
        return []
    return blocks


_CLUE_PATTERNS = (
    ("URL", re.compile(r"https?://[A-Za-z0-9._~:/?#\[\]@!$&'()*+,;=%-]{6,120}")),
    ("BUNDLE / ID", re.compile(r"\b(?:com|org|net|io|app|dev|apple)\.[A-Za-z0-9_-]+(?:\.[A-Za-z0-9_-]+){1,5}\b")),
    ("PATH", re.compile(r"(?:/(?:Users|Applications|Library|System|var|private|Volumes)/[A-Za-z0-9._/@ -]{4,90})")),
    ("SQL / SCHEMA", re.compile(r"\b(?:CREATE\s+TABLE|CREATE\s+INDEX|SELECT\s+.{3,60}\s+FROM|PRAGMA\s+\w+)", re.IGNORECASE)),
)


def extract_binary_clues(path: Path, raw_head: bytes, file_size: int, limit: int = 24) -> list[tuple[str, str]]:
    """Extract human-readable strings & categorized clues (URLs, bundle IDs, paths, SQL, identifiers)."""
    samples = [raw_head]
    # Also sample middle & tail for larger files so clues buried past the header still surface
    if file_size > len(raw_head) * 2:
        try:
            with path.open("rb") as handle:
                handle.seek(file_size // 2)
                samples.append(handle.read(16_384))
                handle.seek(max(0, file_size - 16_384))
                samples.append(handle.read(16_384))
        except OSError:
            pass

    blob = b"\x00".join(samples)
    clues: list[tuple[str, str]] = []
    seen: set[str] = set()

    # 1. High-signal categorized clues first
    ascii_text = blob.decode("latin-1", errors="ignore")
    for tag, pattern in _CLUE_PATTERNS:
        for match in pattern.finditer(ascii_text):
            val = match.group(0).strip()
            if val not in seen:
                seen.add(val)
                clues.append((tag, val[:140]))
                if len(clues) >= limit // 2:
                    break

    # 2. Clean ASCII strings (favor readable words/identifiers over random noise)
    for match in re.finditer(rb"[\x20-\x7e]{5,120}", blob):
        text = match.group(0).decode("ascii", errors="ignore").strip()
        if len(text) < 5 or text in seen:
            continue
        alpha = sum(1 for ch in text if ch.isalpha())
        if alpha < 3 or (alpha / len(text)) < 0.45:
            continue
        seen.add(text)
        clues.append(("TEXT", text[:140]))
        if len(clues) >= limit:
            break

    # 3. UTF-16LE strings if we still have room (common in macOS/Windows DBs)
    if len(clues) < limit:
        for match in re.finditer(rb"(?:[\x20-\x7e]\x00){5,80}", blob):
            text = match.group(0).decode("utf-16-le", errors="ignore").strip()
            if len(text) < 5 or text in seen:
                continue
            alpha = sum(1 for ch in text if ch.isalpha())
            if alpha < 3 or (alpha / len(text)) < 0.5:
                continue
            seen.add(text)
            clues.append(("UTF-16", text[:140]))
            if len(clues) >= limit:
                break

    return clues


def render_binary_visual_sections(
    path: Path,
    raw_full: bytes,
    file_size: int,
    dark_mode: bool,
    c: dict,
    font_size: int = 12,
    include_signature_card: bool = True,
) -> list[str]:
    """Build visual fingerprint HTML sections (signature banner, byte composition bar, file map, clues)."""
    head = raw_full[:4096]
    entropy = _shannon_entropy(raw_full)
    verdict_text, verdict_color = _entropy_verdict(entropy)
    comp = _byte_composition(raw_full)
    badge, sig_title, sig_desc = detect_binary_signature(path, head, entropy)

    col_text = "#4EC9B0" if dark_mode else "#2E7D32"
    col_struct = "#5596E8" if dark_mode else "#2164CC"
    col_ctrl = "#E5C07B" if dark_mode else "#D97706"
    col_high = "#C678DD" if dark_mode else "#7C3AED"
    col_zero = "#3A3D4A" if dark_mode else "#D5D7DE"

    badge_bg = "#352C44" if dark_mode else "#EDE9FE"
    badge_fg = "#C792EA" if dark_mode else "#6D28D9"

    sections: list[str] = []

    if include_signature_card:
        sections.append(
            f'<div style="background:{c["surface"]}; border:1px solid {c["icon"]}; padding:10px 12px; margin-bottom:10px; '
            f'font-family:-apple-system,BlinkMacSystemFont,sans-serif;">'
            f'<div style="margin-bottom:4px;">'
            f'<span style="background:{badge_bg}; color:{badge_fg}; font-weight:700; '
            f'font-size:{max(9, font_size - 2)}px; padding:2px 6px;">{html.escape(badge)}</span>'
            f'&nbsp;&nbsp;<span style="font-size:{font_size + 1}px; font-weight:700; color:{c["text"]};">'
            f'{html.escape(sig_title)}</span></div>'
            f'<div style="font-size:{max(10, font_size - 1)}px; color:{c["muted"]}; line-height:1.45;">'
            f'{html.escape(sig_desc)}</div>'
            f'</div>'
        )

    # Visual Byte Composition Bar + Entropy Meter + File Map
    segs = [
        ("Printable Text", comp["text"], col_text),
        ("High / Binary", comp["high"], col_high),
        ("Control", comp["ctrl"], col_ctrl),
        ("Zero / Padding", comp["null"], col_zero),
    ]
    bar_tds = []
    for _lbl, pct, col in segs:
        if pct >= 0.8:
            bar_tds.append(f'<td style="width:{pct:.1f}%; background:{col}; height:10px;"></td>')
    if not bar_tds:
        bar_tds.append(f'<td style="width:100%; background:{col_zero}; height:10px;"></td>')

    legend_items = " &nbsp; ".join(
        f'<span style="color:{col}; font-weight:700;">■</span> '
        f'<span style="color:{c["muted"]};">{lbl} <b style="color:{c["text"]};">{pct:.0f}%</b></span>'
        for lbl, pct, col in segs
    )

    ent_pct = max(2, min(100, int(round(entropy / 8.0 * 100))))
    ent_bar = (
        f'<table cellspacing="0" cellpadding="0" style="width:100%; background:{c["alternate"]}; height:7px; margin-top:4px;">'
        f'<tr><td style="width:{ent_pct}%; background:{verdict_color}; height:7px;"></td>'
        f'<td style="width:{100 - ent_pct}%; height:7px;"></td></tr></table>'
    )

    # File Structure Map (48 sampled blocks across start -> end of file)
    blocks = _sample_file_blocks(path, file_size, num_blocks=48)
    block_colors = {
        "zero": col_zero,
        "text": col_text,
        "struct": col_struct,
        "dense": col_high,
    }
    map_html = ""
    if blocks:
        half = min(24, len(blocks))
        row1 = "".join(
            f'<td style="background:{block_colors[b]}; height:10px; border:1px solid {c["surface"]};"></td>'
            for b in blocks[:half]
        )
        row2 = ""
        if len(blocks) > half:
            row2 = "<tr>" + "".join(
                f'<td style="background:{block_colors[b]}; height:10px; border:1px solid {c["surface"]};"></td>'
                for b in blocks[half:]
            ) + "</tr>"
        map_html = (
            f'<div style="margin-top:10px;">'
            f'<div style="font-size:{max(9, font_size - 2)}px; font-weight:600; color:{c["muted"]}; margin-bottom:4px;">'
            f'Visual File Map (Start → End · {format_size(file_size)})</div>'
            f'<table cellspacing="0" cellpadding="0" style="width:100%;"><tr>{row1}</tr>{row2}</table>'
            f'<div style="font-size:{max(8, font_size - 3)}px; color:{c["quiet"]}; margin-top:4px;">'
            f'<span style="color:{col_text};">■</span> Text &nbsp; '
            f'<span style="color:{col_struct};">■</span> Structured &nbsp; '
            f'<span style="color:{col_high};">■</span> Dense/Encrypted &nbsp; '
            f'<span style="color:{col_zero};">■</span> Empty/Padding'
            f'</div></div>'
        )

    sections.append(
        f'<div style="background:{c["surface"]}; border:1px solid {c["line"]}; padding:10px 12px; margin-bottom:10px; '
        f'font-family:-apple-system,BlinkMacSystemFont,sans-serif;">'
        f'<div style="font-size:{font_size}px; font-weight:700; color:{c["text"]}; margin-bottom:6px;">Visual Binary Fingerprint</div>'
        f'<div style="font-size:{max(9, font_size - 2)}px; color:{c["muted"]}; margin-bottom:4px;">'
        f'Entropy: <b style="color:{c["text"]};">{entropy:.2f} / 8.00 bits</b> · '
        f'<span style="color:{verdict_color}; font-weight:600;">{verdict_text}</span></div>'
        f'{ent_bar}'
        f'<div style="font-size:{max(9, font_size - 2)}px; color:{c["muted"]}; margin:9px 0 4px 0;">Byte Composition</div>'
        f'<table cellspacing="0" cellpadding="0" style="width:100%;"><tr>{"".join(bar_tds)}</tr></table>'
        f'<div style="font-size:{max(9, font_size - 2)}px; margin-top:5px; line-height:1.5;">{legend_items}</div>'
        f'{map_html}'
        f'</div>'
    )

    # Extracted Human-Readable Clues
    clues = extract_binary_clues(path, raw_full, file_size, limit=24)
    if clues:
        tag_colors = {
            "URL": ("#61AFEF" if dark_mode else "#0B63B8"),
            "BUNDLE / ID": ("#C678DD" if dark_mode else "#7C3AED"),
            "PATH": ("#E5C07B" if dark_mode else "#B45309"),
            "SQL / SCHEMA": ("#98C379" if dark_mode else "#2E7D32"),
            "TEXT": c["muted"],
            "UTF-16": ("#56B6C2" if dark_mode else "#0E7490"),
        }
        clue_rows = []
        for idx, (tag, text) in enumerate(clues):
            r_bg = c["surface"] if idx % 2 == 0 else c["alternate"]
            t_col = tag_colors.get(tag, c["muted"])
            clue_rows.append(
                f'<tr style="background:{r_bg};">'
                f'<td style="padding:2px 8px 2px 6px; color:{t_col}; font-weight:700; white-space:nowrap; '
                f'font-size:{max(8, font_size - 3)}px; vertical-align:top;">{html.escape(tag)}</td>'
                f'<td style="padding:2px 6px; color:{c["text"]}; font-family:Menlo,Monaco,monospace; '
                f'font-size:{max(9, font_size - 2)}px; vertical-align:top;">{html.escape(text)}</td>'
                f'</tr>'
            )
        sections.append(
            f'<div style="background:{c["surface"]}; border:1px solid {c["line"]}; padding:10px 12px; margin-bottom:10px;">'
            f'<div style="font-family:-apple-system,BlinkMacSystemFont,sans-serif; font-size:{font_size}px; '
            f'font-weight:700; color:{c["text"]}; margin-bottom:6px;">Detected Clues &amp; Strings ({len(clues)})</div>'
            f'<table cellspacing="0" cellpadding="0" style="width:100%; border:1px solid {c["line"]};">'
            f'{"".join(clue_rows)}</table></div>'
        )

    return sections


def render_color_hex_table(head: bytes, total_size: int, dark_mode: bool, c: dict, font_size: int = 12) -> str:
    """Render a color-coded Hex & ASCII table where nulls, text, control, and high bytes are visually distinct."""
    c_addr = "#C792EA" if dark_mode else "#7C3AED"
    c_zero = c["quiet"]
    c_text = "#98C379" if dark_mode else "#2E7D32"
    c_ctrl = "#E5C07B" if dark_mode else "#B45309"
    c_high = "#61AFEF" if dark_mode else "#1D4ED8"
    even_bg = c["surface"]
    odd_bg = c["alternate"]

    def _color_byte(b: int) -> str:
        hx = f"{b:02X}"
        if b == 0:
            return f'<span style="color:{c_zero};">{hx}</span>'
        if 32 <= b < 127:
            return f'<span style="color:{c_text};">{hx}</span>'
        if b >= 128:
            return f'<span style="color:{c_high};">{hx}</span>'
        return f'<span style="color:{c_ctrl};">{hx}</span>'

    hex_rows = []
    for offset in range(0, len(head), 16):
        chunk = head[offset:offset + 16]
        row_bg = even_bg if (offset // 16) % 2 == 0 else odd_bg
        left = " ".join(_color_byte(b) for b in chunk[:8])
        if len(chunk) < 8:
            left += "   " * (8 - len(chunk))
        right = " ".join(_color_byte(b) for b in chunk[8:])
        if len(chunk) < 16:
            right += "   " * (16 - max(8, len(chunk)))
        ascii_parts = []
        for b in chunk:
            if 32 <= b < 127:
                ascii_parts.append(f'<span style="color:{c_text};">{html.escape(chr(b))}</span>')
            else:
                ascii_parts.append(f'<span style="color:{c_zero};">·</span>')
        hex_rows.append(
            f'<tr style="background:{row_bg};">'
            f'<td style="background:{row_bg}; color:{c_addr}; padding:1px 10px 1px 6px; border-right:1px solid {c["line"]}; white-space:pre;">{offset:08X}</td>'
            f'<td style="background:{row_bg}; padding:1px 10px; border-right:1px solid {c["line"]}; white-space:pre;">{left}  {right}</td>'
            f'<td style="background:{row_bg}; padding:1px 8px; white-space:pre;">{"".join(ascii_parts)}</td>'
            f'</tr>'
        )

    trunc_note = f" (first {len(head):,} of {total_size:,} bytes)" if total_size > len(head) else f" ({len(head):,} bytes)"
    return (
        f'<div style="font-family:-apple-system,BlinkMacSystemFont,sans-serif; font-size:{font_size}px; '
        f'font-weight:700; color:{c["text"]}; margin:6px 0 4px 2px;">Hex &amp; ASCII{trunc_note}</div>'
        f'<table cellspacing="0" cellpadding="0" style="width:100%; border:1px solid {c["line"]}; '
        f'font-family:Menlo,Monaco,monospace; font-size:{max(9, font_size - 1)}px; line-height:1.4;">'
        f'{"".join(hex_rows)}</table>'
    )


def render_binary_tile_html(path: Path, dark_mode: bool, c: dict) -> str:
    """Compact visual card for non-SQLite .db/.sqllite or binary database tiles in grid view."""
    try:
        st = path.lstat()
        with path.open("rb") as handle:
            raw = handle.read(16_384)
    except OSError:
        return (
            f'<div style="padding:8px; color:{c["muted"]}; font-size:10px;">'
            f'{html.escape(path.name)}</div>'
        )

    if is_sqlite_header(raw):
        sqlite_tile = render_sqlite_tile_html(path, dark_mode, c)
        if sqlite_tile is not None:
            return sqlite_tile

    entropy = _shannon_entropy(raw)
    verdict_text, verdict_color = _entropy_verdict(entropy)
    comp = _byte_composition(raw)
    badge, _title, _desc = detect_binary_signature(path, raw[:64], entropy)
    clues = extract_binary_clues(path, raw, st.st_size, limit=5)

    col_text = "#4EC9B0" if dark_mode else "#2E7D32"
    col_high = "#C678DD" if dark_mode else "#7C3AED"
    col_ctrl = "#E5C07B" if dark_mode else "#D97706"
    col_zero = "#3A3D4A" if dark_mode else "#D5D7DE"
    badge_bg = "#352C44" if dark_mode else "#EDE9FE"
    badge_fg = "#C792EA" if dark_mode else "#6D28D9"

    bar_tds = "".join(
        f'<td style="width:{pct:.1f}%; background:{col}; height:6px;"></td>'
        for pct, col in (
            (comp["text"], col_text),
            (comp["high"], col_high),
            (comp["ctrl"], col_ctrl),
            (comp["null"], col_zero),
        )
        if pct >= 1.0
    ) or f'<td style="width:100%; background:{col_zero}; height:6px;"></td>'

    clues_html = "".join(
        f'<div style="font-family:Menlo,Monaco,monospace; font-size:9px; color:{c["muted"]}; '
        f'white-space:nowrap; overflow:hidden;">· {html.escape(txt[:30])}</div>'
        for _tag, txt in clues[:4]
    ) or f'<div style="font-size:9px; color:{c["quiet"]};">No plain strings found</div>'

    return (
        f'<div style="padding:7px 8px; background:{c["surface"]}; font-family:-apple-system,BlinkMacSystemFont,sans-serif;">'
        f'<div style="margin-bottom:4px;">'
        f'<span style="background:{badge_bg}; color:{badge_fg}; font-weight:700; font-size:9px; padding:1px 5px;">{html.escape(badge)}</span>'
        f'&nbsp;<span style="color:{c["text"]}; font-weight:600; font-size:10px;">{html.escape(path.name)}</span>'
        f'</div>'
        f'<div style="font-size:9px; color:{verdict_color}; font-weight:600; margin-bottom:4px;">'
        f'{html.escape(verdict_text)} · {entropy:.1f} b/B</div>'
        f'<table cellspacing="0" cellpadding="0" style="width:100%; margin-bottom:6px;"><tr>{bar_tds}</tr></table>'
        f'{clues_html}'
        f'</div>'
    )
