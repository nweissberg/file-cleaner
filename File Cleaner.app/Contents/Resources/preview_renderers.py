"""Pure-Python preview classification, inspection, and HTML rendering helpers.

Shared by both preview_panel.py (UI process) and preview_worker.py (off-GIL worker process).
Imports NO Qt/PySide6 modules so worker processes start fast and stay tiny in memory.
"""

import codecs
from datetime import datetime
try:
    import grp
except ImportError:
    grp = None
import html
import json
import os
from pathlib import Path
import plistlib
try:
    import pwd
except ImportError:
    pwd = None
import re
import stat
import subprocess
import urllib.parse
import zipfile

try:
    from pygments import highlight as pygments_highlight
    from pygments.formatters import HtmlFormatter
    from pygments.lexers import TextLexer, get_lexer_by_name, get_lexer_for_filename
    from pygments.style import Style as PygmentsStyle
    from pygments.styles import get_style_by_name
    from pygments.token import Comment as PygComment, Name as PygName, Operator as PygOperator
    from pygments.util import ClassNotFound
except ImportError:
    pygments_highlight = None
    HtmlFormatter = None
    TextLexer = None
    get_lexer_by_name = None
    get_lexer_for_filename = None
    PygmentsStyle = None
    get_style_by_name = None
    PygComment = None
    PygName = None
    PygOperator = None
    ClassNotFound = Exception

from archive_preview import ARCHIVE_SUFFIXES
from storage import format_size
from data_preview import (
    DATABASE_EXTENSIONS,
    SQLITE_MAGIC,
    is_binary_plist_header,
    is_sqlite_header,
    render_binary_plist_html,
    render_binary_tile_html,
    render_binary_visual_sections,
    render_color_hex_table,
    render_plist_tile_html,
    render_sqlite_preview_html,
)


def is_fast_imaginy_3d_path(path: Path) -> bool:
    """Zero-I/O extension check for 3D model paths (never reads .zip or .json from disk)."""
    lower_name = path.name.lower()
    if lower_name.endswith(".gcode.3mf"):
        return True
    return path.suffix.lower() in IMAGINY_3D_EXTENSIONS


IMAGE_EXTENSIONS = {
    ".png", ".jpg", ".jpeg", ".webp", ".bmp", ".tif", ".tiff", ".ico", ".svg", ".icns", ".jfif", ".exr", ".kra",
}
ANIMATED_EXTENSIONS = {".gif"}
PDF_EXTENSIONS = {".pdf"}
VIDEO_EXTENSIONS = {".mp4", ".mov", ".m4v", ".webm", ".mkv", ".avi", ".mpg", ".mpeg"}
AUDIO_EXTENSIONS = {".mp3", ".m4a", ".wav", ".flac", ".aac", ".ogg", ".opus", ".aif", ".aiff", ".caf"}
TEXT_EXTENSIONS = {
    ".txt", ".md", ".markdown", ".rst", ".log", ".csv", ".tsv",
    ".json", ".jsonl", ".yaml", ".yml", ".toml", ".ini", ".cfg", ".conf", ".env",
    ".xml", ".plist", ".entitlements", ".xib", ".storyboard", ".xhtml", ".xaml",
    ".rss", ".atom", ".xsl", ".xslt", ".html", ".htm", ".css", ".scss", ".less",
    ".py", ".pyi", ".js", ".mjs", ".cjs", ".ts", ".tsx", ".jsx",
    ".c", ".cc", ".cpp", ".cxx", ".h", ".hpp", ".m", ".mm", ".swift",
    ".rs", ".go", ".java", ".kt", ".rb", ".php", ".lua", ".sql", ".ddl", ".dml",
    ".sh", ".zsh", ".bash",
    ".dockerfile", ".makefile", ".gitignore", ".editorconfig", ".cmake", ".gradle",
}
TEXT_FILENAMES = {
    "makefile", "dockerfile", "readme", "license", "copying", "changelog",
    "podfile", "gemfile", "rakefile", "procfile", ".gitignore", ".zshrc", ".bashrc",
}
IMAGINY_3D_EXTENSIONS = {
    ".blend", ".blend1", ".glb", ".gltf", ".obj", ".fbx", ".dae", ".usdz", ".stl", ".3mf", ".ply",
    ".spz", ".splat", ".ksplat", ".sog", ".gcode", ".gco",
}
IMAGINY_ZIP_INNER_EXTENSIONS = (".glb", ".gltf", ".ply", ".spz", ".splat", ".ksplat", ".sog")


PROSE_EXTENSIONS = {".txt", ".md", ".markdown", ".rst", ".log"}
CODE_EXTENSIONS = TEXT_EXTENSIONS - PROSE_EXTENSIONS
DOCUMENT_FILENAMES = {"readme", "license", "copying", "changelog"}
QUICK_LOOK_DOCUMENT_PACKAGES = {".rtfd", ".pages", ".numbers", ".key"}
QUICK_LOOK_DOCUMENT_EXTENSIONS = QUICK_LOOK_DOCUMENT_PACKAGES | {
    ".doc", ".docx", ".docm", ".dot", ".dotx", ".dotm",
    ".ppt", ".pptx", ".pptm", ".pps", ".ppsx", ".ppsm", ".pot", ".potx", ".potm",
    ".xls", ".xlsx", ".xlsm", ".xlsb", ".xlt", ".xltx", ".xltm",
    ".rtf", ".odt", ".ods", ".odp", ".epub",
}
DOCUMENT_EXTENSIONS = PDF_EXTENSIONS | PROSE_EXTENSIONS | QUICK_LOOK_DOCUMENT_EXTENSIONS | {".csv", ".tsv"}
FILE_KINDS = (
    ("Image", IMAGE_EXTENSIONS | ANIMATED_EXTENSIONS | {
        ".heic", ".heif", ".avif", ".dng", ".cr2", ".cr3", ".nef", ".nrw", ".arw", ".raf", ".orf", ".rw2", ".psd",
    }),
    ("3D Model", IMAGINY_3D_EXTENSIONS),
    ("Database", DATABASE_EXTENSIONS),
    ("Document", DOCUMENT_EXTENSIONS),
    ("Video", VIDEO_EXTENSIONS),
    ("Audio", AUDIO_EXTENSIONS),
    ("Code", CODE_EXTENSIONS),
)


def file_kind(name: str, entry_kind: str = "File") -> str:
    """Classify regular files by name without opening them."""
    if entry_kind != "File":
        return entry_kind
    name = name.casefold()
    if name.endswith(ARCHIVE_SUFFIXES):
        return "Archive"
    if name in DOCUMENT_FILENAMES:
        return "Document"
    if name in TEXT_FILENAMES:
        return "Code"
    suffix = Path(name).suffix or name
    return next((kind for kind, extensions in FILE_KINDS if suffix in extensions), "File")


def _is_readable_text_file(path: Path) -> bool:
    if not path.is_file():
        return False
    suffix = path.suffix.lower()
    if suffix in TEXT_EXTENSIONS or path.name.lower() in TEXT_FILENAMES:
        return True
    # Sniff small files (<= 512 KB) that might be plain text / scripts even with unknown extension
    try:
        st = path.stat()
        if st.st_size == 0 or st.st_size > 512_000:
            return False
        with path.open("rb") as handle:
            sample = handle.read(1024)
        if b"\x00" in sample:
            return False
        sample.decode("utf-8")
        return True
    except (OSError, UnicodeDecodeError):
        return False


_EXPLICIT_CODE_LEXERS: dict[str, tuple[str, str]] = {
    ".plist": ("xml", "Property List (XML)"),
    ".entitlements": ("xml", "Entitlements (XML)"),
    ".xib": ("xml", "Interface Builder (XML)"),
    ".storyboard": ("xml", "Storyboard (XML)"),
    ".xml": ("xml", "XML"),
    ".xhtml": ("xml", "XHTML"),
    ".xaml": ("xml", "XAML"),
    ".csproj": ("xml", "XML Project"),
    ".vbproj": ("xml", "XML Project"),
    ".rss": ("xml", "RSS (XML)"),
    ".atom": ("xml", "Atom (XML)"),
    ".xsl": ("xml", "XSLT"),
    ".xslt": ("xml", "XSLT"),
    ".kml": ("xml", "KML (XML)"),
    ".gpx": ("xml", "GPX (XML)"),
    ".sql": ("sql", "SQL"),
    ".ddl": ("sql", "SQL (DDL)"),
    ".dml": ("sql", "SQL (DML)"),
    ".psql": ("sql", "SQL"),
    ".plsql": ("sql", "PL/SQL"),
    ".tsql": ("sql", "T-SQL"),
}
_PYGMENTS_STYLE_CACHE: dict[bool, object] = {}


def _get_code_pygments_style(dark_mode: bool):
    """Return a refined Pygments style with vivid tag/attribute/SQL highlighting in both themes."""
    if dark_mode in _PYGMENTS_STYLE_CACHE:
        return _PYGMENTS_STYLE_CACHE[dark_mode]
    base_name = "one-dark" if dark_mode else "xcode"
    fallback_name = "monokai" if dark_mode else "default"
    if get_style_by_name is None or PygmentsStyle is None or PygName is None:
        return base_name
    try:
        base_cls = get_style_by_name(base_name)
    except ClassNotFound:
        try:
            base_cls = get_style_by_name(fallback_name)
        except ClassNotFound:
            return fallback_name

    overrides = (
        {
            PygName.Tag: "#E06C75",
            PygName.Attribute: "#D19A66",
            PygComment.Preproc: "#C678DD",
            PygOperator: "#56B6C2",
        }
        if dark_mode
        else {
            PygName.Tag: "#0B63B8",
            PygName.Attribute: "#9C5D27",
            PygComment.Preproc: "#7A3E9D",
        }
    )
    merged = dict(getattr(base_cls, "styles", {}))
    merged.update(overrides)
    custom_cls = type(
        "_FileCleanerDarkStyle" if dark_mode else "_FileCleanerLightStyle",
        (PygmentsStyle,),
        {
            "background_color": getattr(base_cls, "background_color", "#1E1F24" if dark_mode else "#FFFFFF"),
            "default_style": getattr(base_cls, "default_style", ""),
            "styles": merged,
        },
    )
    _PYGMENTS_STYLE_CACHE[dark_mode] = custom_cls
    return custom_cls


def _get_code_lexer(path: Path, code: str):
    suffix = path.suffix.lower()
    if suffix in {".txt", ".log"} or get_lexer_for_filename is None:
        return None, None

    explicit = _EXPLICIT_CODE_LEXERS.get(suffix)
    lexer = None
    lang_label = None
    if explicit is not None and get_lexer_by_name is not None:
        try:
            lexer = get_lexer_by_name(explicit[0], stripnl=False)
            lang_label = explicit[1]
        except ClassNotFound:
            lexer = None
    if lexer is None:
        try:
            lexer = get_lexer_for_filename(path.name, code, stripnl=False)
        except ClassNotFound:
            stripped = code.lstrip()
            if stripped.startswith(("<?xml", "<!DOCTYPE plist", "<plist")) and get_lexer_by_name is not None:
                try:
                    lexer = get_lexer_by_name("xml", stripnl=False)
                    lang_label = "XML"
                except ClassNotFound:
                    lexer = TextLexer(stripnl=False)
            else:
                lexer = TextLexer(stripnl=False)
    return lexer, lang_label


def _render_code_html(path: Path, code: str, dark_mode: bool, colors: dict, with_line_numbers: bool = True, font_size: int = 12, wrap_lines: bool = False) -> tuple[str, str]:
    """Highlight code using Pygments (500+ languages) into Qt-friendly inline-styled HTML."""
    suffix = path.suffix.lower()
    is_prose = suffix in {".txt", ".log"}
    bg = colors["window"] if with_line_numbers else colors["surface"]
    fg = colors["text"]
    gutter_fg = colors["quiet"]
    border = colors["line"]
    lexer, lang_label = _get_code_lexer(path, code)
    if lexer is None:
        safe = html.escape(code).replace("\n", "<br>")
        font_family = "-apple-system, BlinkMacSystemFont, sans-serif" if is_prose else "Menlo, Monaco, monospace"
        return (
            f'<div style="color:{fg}; font-family:{font_family}; font-size:{font_size}px; line-height:1.45;">{safe}</div>',
            "Plain Text" if is_prose else (suffix.lstrip(".").upper() or "Text"),
        )

    style_obj = _get_code_pygments_style(dark_mode)
    try:
        formatter = HtmlFormatter(noclasses=True, nowrap=True, style=style_obj)
    except Exception:
        formatter = HtmlFormatter(noclasses=True, nowrap=True, style="monokai" if dark_mode else "default")

    highlighted = pygments_highlight(code, lexer, formatter)
    lang_label = lang_label or getattr(lexer, "name", None) or (suffix.lstrip(".").upper() or "Code")

    ws_style = "white-space:pre-wrap; word-break:break-word;" if wrap_lines else "white-space:pre;"
    if not with_line_numbers:
        return (
            f'<pre style="margin:0; color:{fg}; font-family:Menlo,Monaco,monospace; '
            f'font-size:{font_size}px; line-height:1.35; {ws_style}">{highlighted}</pre>',
            lang_label,
        )

    code_lines = highlighted.splitlines() or [""]
    even_bg = colors["surface"]
    odd_bg = colors["alternate"]
    rows = []
    for idx, line_html in enumerate(code_lines, start=1):
        row_bg = even_bg if idx % 2 else odd_bg
        rows.append(
            f'<tr style="background:{row_bg};">'
            f'<td style="background:{row_bg}; color:{gutter_fg}; text-align:right; padding:1px 10px 1px 6px; '
            f'border-right:1px solid {border}; user-select:none; vertical-align:top;">{idx}</td>'
            f'<td style="background:{row_bg}; padding:1px 10px 1px 10px; {ws_style} vertical-align:top;">{line_html or " "}</td>'
            f'</tr>'
        )
    table = (
        f'<table cellspacing="0" cellpadding="0" style="width:100%; background:{even_bg}; color:{fg}; '
        f'font-family:Menlo,Monaco,monospace; font-size:{font_size}px; line-height:1.45;">'
        f'{"".join(rows)}</table>'
    )
    return table, f"{lang_label} · {len(code_lines):,} {'line' if len(code_lines) == 1 else 'lines'}"


def _normalize_md_link_href(raw_escaped_href: str) -> str | None:
    raw = html.unescape(raw_escaped_href).strip()
    if not raw:
        return None
    if raw.startswith("<") and raw.endswith(">") and len(raw) > 2:
        raw = raw[1:-1].strip()
    low = raw.lower()
    if low.startswith(("javascript:", "vbscript:", "data:")):
        return None
    if low.startswith(("http://", "https://", "file://", "about:", "view-source:")):
        return html.escape(raw, quote=True)
    if re.match(r"^(?:localhost|127\.0\.0\.1)(?::\d+)?(?:/|\?|#|$)", low):
        return html.escape(f"http://{raw}", quote=True)
    if low.startswith("www."):
        return html.escape(f"https://{raw}", quote=True)
    if raw.startswith(("/", "~/")):
        return html.escape(raw, quote=True)
    if re.match(r"^[a-z0-9](?:[a-z0-9-]*[a-z0-9])?(?:\.[a-z0-9](?:[a-z0-9-]*[a-z0-9])?)+(?::\d+)?(?:/|\?|#|$)", low):
        return html.escape(f"https://{raw}", quote=True)
    return None


def _split_trailing_url_punct(raw_escaped: str) -> tuple[str, str]:
    url = raw_escaped
    trailing = ""
    while url:
        matched_entity = False
        for ent in ("&quot;", "&#x27;", "&gt;", "&lt;"):
            if url.endswith(ent):
                url = url[: -len(ent)]
                trailing = ent + trailing
                matched_entity = True
                break
        if matched_entity:
            continue
        ch = url[-1]
        if ch in ".,;:!?":
            url = url[:-1]
            trailing = ch + trailing
        elif ch == ")" and url.count(")") > url.count("("):
            url = url[:-1]
            trailing = ch + trailing
        elif ch == "]" and url.count("]") > url.count("["):
            url = url[:-1]
            trailing = ch + trailing
        elif ch == "}" and url.count("}") > url.count("{"):
            url = url[:-1]
            trailing = ch + trailing
        else:
            break
    return url, trailing


def _apply_inline_md_emphasis(text: str) -> str:
    text = re.sub(r"\*\*(.+?)\*\*", r"<b>\1</b>", text)
    text = re.sub(r"__(.+?)__", r"<b>\1</b>", text)
    text = re.sub(r"(?<!\*)\*(?!\s)(.+?)(?<!\s)\*(?!\*)", r"<i>\1</i>", text)
    text = re.sub(r"(?<!\w)_(.+?)_(?!\w)", r"<i>\1</i>", text)
    return text


def _format_inline_md(text: str, c: dict, font_size: int) -> str:
    code_tokens = []
    link_tokens = []
    link_style = f'color:{c["icon_light"]}; text-decoration:underline;'

    def _stash_code(match):
        code_html = (
            f'<code style="background:{c["alternate"]}; color:{c["text"]}; '
            f'font-family:Menlo,Monaco,monospace; font-size:{max(9, font_size - 1)}px; padding:1px 4px;">'
            f'{match.group(1)}</code>'
        )
        code_tokens.append(code_html)
        return f"\x00CODE{len(code_tokens) - 1}\x00"

    def _stash_link(href: str, label_html: str) -> str:
        link_tokens.append(f'<a href="{href}" style="{link_style}">{label_html}</a>')
        return f"\x00LINK{len(link_tokens) - 1}\x00"

    def _replace_md_link(match):
        label_html = _apply_inline_md_emphasis(match.group(1))
        href = _normalize_md_link_href(match.group(2))
        if href is None:
            return f'<span style="{link_style}">{label_html}</span>'
        return _stash_link(href, label_html)

    def _replace_angle_link(match):
        raw_url = match.group(1)
        href = _normalize_md_link_href(raw_url)
        if href is None:
            return match.group(0)
        return _stash_link(href, raw_url)

    def _replace_bare_url(match):
        raw_url, trailing = _split_trailing_url_punct(match.group(1))
        if not raw_url:
            return match.group(0)
        href = _normalize_md_link_href(raw_url)
        if href is None:
            return match.group(0)
        return f"{_stash_link(href, raw_url)}{trailing}"

    escaped = html.escape(text)
    escaped = re.sub(r"`([^`]+)`", _stash_code, escaped)
    escaped = re.sub(
        r"\[([^\]]+)\]\(([^)\s]+(?:\([^)]*\)[^)\s]*)*)(?:\s+&quot;.*?&quot;)?\)",
        _replace_md_link,
        escaped,
    )
    escaped = re.sub(r"&lt;((?:https?://|file://)[^\s<>]+?)&gt;", _replace_angle_link, escaped)
    escaped = re.sub(r'(?<!["\'=>/])((?:https?://|file://|www\.)[^\s<>\x00]+)', _replace_bare_url, escaped)
    escaped = _apply_inline_md_emphasis(escaped)
    for idx, token in enumerate(link_tokens):
        escaped = escaped.replace(f"\x00LINK{idx}\x00", token)
    for idx, token in enumerate(code_tokens):
        escaped = escaped.replace(f"\x00CODE{idx}\x00", token)
    return escaped


def _render_markdown_preview_html(text: str, dark_mode: bool, c: dict, font_size: int = 13) -> str:
    """Render Markdown to clean styled HTML with Pygments-highlighted fenced code blocks."""
    lines = text.replace("\r\n", "\n").split("\n")
    out = []
    in_code = False
    code_lang = ""
    code_lines: list[str] = []
    list_tag = None

    def close_list():
        nonlocal list_tag
        if list_tag is not None:
            out.append(f"</{list_tag}>")
            list_tag = None

    def flush_code():
        nonlocal code_lines, code_lang
        raw_code = "\n".join(code_lines)
        if pygments_highlight is not None and code_lang:
            try:
                from pygments.lexers import get_lexer_by_name
                lexer = get_lexer_by_name(code_lang, stripnl=False)
                style_name = "one-dark" if dark_mode else "xcode"
                fmt = HtmlFormatter(noclasses=True, nowrap=True, style=style_name)
                body = pygments_highlight(raw_code, lexer, fmt)
            except Exception:
                body = html.escape(raw_code)
        else:
            body = html.escape(raw_code)
        out.append(
            f'<pre style="background:{c["surface"]}; color:{c["text"]}; '
            f'border:1px solid {c["line"]}; padding:8px 10px; margin:8px 0; '
            f'font-family:Menlo,Monaco,monospace; font-size:{max(9, font_size - 1)}px; '
            f'line-height:1.45; white-space:pre-wrap;">{body}</pre>'
        )
        code_lines = []
        code_lang = ""

    for line in lines:
        stripped = line.strip()
        if stripped.startswith("```"):
            if in_code:
                flush_code()
                in_code = False
            else:
                close_list()
                in_code = True
                code_lang = stripped[3:].strip().split()[0] if len(stripped) > 3 else ""
            continue
        if in_code:
            code_lines.append(line)
            continue
        if not stripped:
            close_list()
            continue
        if re.match(r"^([-*_])\1{2,}$", stripped):
            close_list()
            out.append(f'<hr style="border:none; border-top:1px solid {c["line"]}; margin:10px 0;">')
            continue
        heading = re.match(r"^(#{1,4})\s+(.+)$", stripped)
        if heading:
            close_list()
            level = len(heading.group(1))
            boost = {1: 8, 2: 5, 3: 3, 4: 1}[level]
            border_css = f" border-bottom:1px solid {c['line']}; padding-bottom:4px;" if level <= 2 else ""
            body = _format_inline_md(heading.group(2), c, font_size)
            out.append(
                f'<div style="font-size:{font_size + boost}px; font-weight:700; '
                f'margin:12px 0 6px 0;{border_css}">{body}</div>'
            )
            continue
        quote = re.match(r"^>\s?(.*)$", stripped)
        if quote:
            close_list()
            body = _format_inline_md(quote.group(1), c, font_size)
            out.append(
                f'<div style="border-left:3px solid {c["icon"]}; padding-left:10px; '
                f'margin:6px 0; color:{c["muted"]};">{body}</div>'
            )
            continue
        bullet = re.match(r"^[-*•]\s+(.+)$", stripped)
        if bullet:
            if list_tag != "ul":
                close_list()
                list_tag = "ul"
                out.append('<ul style="margin:4px 0 8px 0; padding-left:20px;">')
            out.append(f'<li style="margin:3px 0;">{_format_inline_md(bullet.group(1), c, font_size)}</li>')
            continue
        ordered = re.match(r"^\d+\.\s+(.+)$", stripped)
        if ordered:
            if list_tag != "ol":
                close_list()
                list_tag = "ol"
                out.append('<ol style="margin:4px 0 8px 0; padding-left:20px;">')
            out.append(f'<li style="margin:3px 0;">{_format_inline_md(ordered.group(1), c, font_size)}</li>')
            continue
        close_list()
        out.append(f'<div style="margin:5px 0;">{_format_inline_md(line, c, font_size)}</div>')

    if in_code and code_lines:
        flush_code()
    close_list()
    return (
        f'<div style="padding:10px 14px; color:{c["text"]}; '
        f'font-family:-apple-system,BlinkMacSystemFont,sans-serif; font-size:{font_size}px; line-height:1.55;">'
        f'{"".join(out)}</div>'
    )


MACHO_MAGICS = (
    b"\xfe\xed\xfa\xce",  # MH_MAGIC
    b"\xce\xfa\xed\xfe",  # MH_CIGAM
    b"\xfe\xed\xfa\xcf",  # MH_MAGIC_64
    b"\xcf\xfa\xed\xfe",  # MH_CIGAM_64
    b"\xca\xfe\xba\xbe",  # FAT_MAGIC
    b"\xbe\xba\xfe\xca",  # FAT_CIGAM
    b"\xca\xfe\xba\xbf",  # FAT_MAGIC_64
    b"\xbf\xba\xfe\xca",  # FAT_CIGAM_64
)
BINARY_INSPECT_EXTENSIONS = {
    ".dylib", ".so", ".o", ".a", ".bin", ".dat", ".exe", ".dll", ".wasm", ".elf", ".out", ".class", ".pyc",
} | DATABASE_EXTENSIONS
BIN_SAMPLE_BYTES = 64 * 1024


def _is_binary_executable_or_lowlevel(path: Path) -> bool:
    """Detect Mach-O/ELF executables, databases, binary plists, .DS_Store, dotfiles, and low-level binary artifacts."""
    try:
        st = path.lstat()
        if not stat.S_ISREG(st.st_mode):
            return False
        name = path.name
        suffix = path.suffix.lower()
        if name in {".DS_Store", ".localized"} or name.startswith("._"):
            return True
        if st.st_size == 0:
            return name.startswith(".")
        if suffix in BINARY_INSPECT_EXTENSIONS:
            return True
        with path.open("rb") as handle:
            head = handle.read(16)
        if is_sqlite_header(head):
            return True
        if head[:4] in MACHO_MAGICS or head[:4] == b"\x7fELF" or head[:4] == b"\x00asm":
            return True
        if is_binary_plist_header(head) or head[:8] == b"\x00\x00\x00\x01Bud1" or head[:4] == b"\x00\x05\x16\x07":
            return True
        if name.startswith("."):
            return True
        # Executable bit set on an extensionless binary file
        if not suffix and (st.st_mode & 0o111):
            return True
        return False
    except OSError:
        return False


_DS_STORE_TAGS = {
    b"bwsp": "Browser window settings (bounds, sidebar, toolbar)",
    b"icvp": "Icon view settings (grid, icon size, background)",
    b"lsvp": "List view settings (columns, sort order, widths)",
    b"lsvP": "List view settings (extended plist)",
    b"Iloc": "Icon position (x, y)",
    b"fwi0": "Finder window rectangle & view style",
    b"fwsw": "Finder sidebar width",
    b"fwvh": "Finder window vertical height",
    b"vSrn": "Finder view version",
    b"vstl": "Default view style (icon/list/column/gallery)",
    b"cmmt": "Finder Spotlight comment",
    b"BKGD": "Folder background color/image",
    b"dilc": "Desktop icon location",
    b"lg1S": "Logical folder size cache",
    b"ph1S": "Physical folder size cache",
    b"ptbL": "Trash put-back original path",
    b"ptbN": "Trash put-back original filename",
}


def _extract_ds_store_insights(raw: bytes) -> tuple[list[str], list[str]]:
    """Extract recognized Finder record types and UTF-16BE entry names from a .DS_Store file."""
    found_tags = []
    for tag, desc in _DS_STORE_TAGS.items():
        if tag in raw:
            found_tags.append(f"{tag.decode('ascii')} — {desc}")

    # Extract readable UTF-16BE strings (how .DS_Store stores referenced filenames)
    names = []
    seen = set()
    for match in re.finditer(rb"(?:\x00[\x20-\x7e]){3,80}", raw):
        try:
            text = match.group(0).decode("utf-16-be").strip()
        except UnicodeDecodeError:
            continue
        if len(text) < 3 or text in seen or text in {"Bud1", "DSDB"}:
            continue
        if any(ch in text for ch in ("\x00", "\n", "\r")):
            continue
        seen.add(text)
        names.append(text)
        if len(names) >= 40:
            break
    return found_tags, names


def _dotfile_note(path: Path, head: bytes) -> tuple[str, str] | None:
    name = path.name
    if name == ".DS_Store" or head[:8] == b"\x00\x00\x00\x01Bud1":
        return (
            "macOS Finder Metadata (.DS_Store)",
            "Stores Finder folder preferences (window size, view mode, icon positions, sort order). "
            "Safe to delete — Finder automatically recreates it when you customize the folder.",
        )
    if name.startswith("._") or head[:4] == b"\x00\x05\x16\x07":
        return (
            "AppleDouble Metadata File (._*)",
            "Stores macOS extended attributes, tags, or resource forks alongside a file (commonly created on external/non-APFS drives). Usually safe to delete.",
        )
    if name == ".localized":
        return (
            "macOS Localization Marker (.localized)",
            "Empty marker file telling Finder to display this folder's name in your macOS system language (e.g., Desktop, Downloads, Applications).",
        )
    if name.startswith("."):
        return (
            f"Hidden Dotfile ({name})",
            "Hidden macOS or application metadata/configuration file.",
        )
    return None


def _run_quick_cmd(args: list[str], timeout: float = 0.8) -> tuple[str, str]:
    try:
        res = subprocess.run(args, capture_output=True, text=True, timeout=timeout)
        return (res.stdout or "").strip(), (res.stderr or "").strip()
    except (OSError, subprocess.SubprocessError):
        return "", ""


def _decode_bin_text(raw: bytes, truncated: bool, *, force: bool = False) -> str | None:
    encoding = "utf-16" if raw.startswith((codecs.BOM_UTF16_LE, codecs.BOM_UTF16_BE)) else "utf-8-sig"
    try:
        errors = "replace" if force else "strict"
        text = codecs.getincrementaldecoder(encoding)(errors).decode(raw, final=not truncated)
    except UnicodeDecodeError:
        return None
    if force:
        return text.replace("\x00", "\ufffd")
    if all(char.isprintable() or char in "\t\r\n" for char in text):
        return text
    return None


def _embedded_bin_strings(raw: bytes) -> str:
    decoded = raw.decode("utf-8", errors="replace")
    strings = []
    for match in re.finditer(r"[^\x00-\x1f\x7f-\x9f\ufffd]{4,}", decoded):
        snippet = match.group().strip()
        if len(snippet) >= 4:
            strings.append(snippet[:240])
            if len(strings) == 24:
                break
    return "\n".join(strings)


def _render_binary_preview_html(path: Path, dark_mode: bool, c: dict, font_size: int = 12) -> tuple[str, str]:
    """Build a human-readable binary/executable inspector + hex/ASCII preview."""
    try:
        st = path.lstat()
        with path.open("rb") as handle:
            raw_full = handle.read(BIN_SAMPLE_BYTES)
        head = raw_full[:4096]
    except OSError as exc:
        return f'<div style="padding:12px; color:{c["muted"]};">Cannot read binary: {html.escape(str(exc))}</div>', "Binary"

    # Binary macOS plist -> decode with summary header + highlighted JSON
    if is_binary_plist_header(head):
        plist_rendered = render_binary_plist_html(path, dark_mode, c, _render_code_html, font_size=font_size)
        if plist_rendered is not None:
            return plist_rendered

    # SQLite 3 database -> visual dashboard with tables, row bars, sample data, and highlighted SQL schema
    if is_sqlite_header(head):
        sqlite_rendered = render_sqlite_preview_html(path, dark_mode, c, _render_code_html, font_size=font_size)
        if sqlite_rendered is not None:
            return sqlite_rendered

    file_desc, _ = _run_quick_cmd(["/usr/bin/file", "-b", str(path)])
    is_macho = head[:4] in MACHO_MAGICS
    is_exec = bool(st.st_mode & 0o111)
    perms = stat.filemode(st.st_mode)

    sign_info = {}
    linked_libs = []
    if is_macho:
        _out, err = _run_quick_cmd(["/usr/bin/codesign", "-dv", str(path)])
        for line in err.splitlines():
            if "=" in line:
                k, v = line.split("=", 1)
                k = k.strip()
                if k in ("Identifier", "Format", "TeamIdentifier", "Authority", "Signature"):
                    sign_info.setdefault(k, []).append(v.strip())
        otool_out, _ = _run_quick_cmd(["/usr/bin/otool", "-L", str(path)])
        for line in otool_out.splitlines()[1:22]:
            lib = line.strip().split(" (")[0]
            if lib:
                linked_libs.append(lib)

    sections = []
    dot_info = _dotfile_note(path, head)
    if dot_info is not None:
        dot_title, dot_desc = dot_info
        sections.append(
            f'<div style="background:{c["surface"]}; border:1px solid {c["icon"]}; padding:10px 12px; margin-bottom:10px;">'
            f'<div style="font-size:{font_size + 1}px; font-weight:700; color:{c["text"]}; margin-bottom:4px;">{html.escape(dot_title)}</div>'
            f'<div style="font-family:-apple-system,BlinkMacSystemFont,sans-serif; font-size:{max(10, font_size - 1)}px; color:{c["muted"]}; line-height:1.45;">{html.escape(dot_desc)}</div>'
            f'</div>'
        )

    if path.name == ".DS_Store" or head[:8] == b"\x00\x00\x00\x01Bud1":
        ds_tags, ds_names = _extract_ds_store_insights(raw_full)
        if ds_tags:
            tags_html = "".join(f'<div style="padding:1px 0; color:{c["text"]};">• {html.escape(t)}</div>' for t in ds_tags)
            sections.append(
                f'<div style="background:{c["surface"]}; border:1px solid {c["line"]}; padding:10px 12px; margin-bottom:10px;">'
                f'<div style="font-size:{font_size}px; font-weight:700; color:{c["text"]}; margin-bottom:5px;">Stored Finder Properties ({len(ds_tags)})</div>'
                f'<div style="font-family:Menlo,Monaco,monospace; font-size:{max(9, font_size - 2)}px;">{tags_html}</div></div>'
            )
        if ds_names:
            names_html = "".join(f'<div style="padding:1px 0; color:{c["text"]};">• {html.escape(n)}</div>' for n in ds_names)
            sections.append(
                f'<div style="background:{c["surface"]}; border:1px solid {c["line"]}; padding:10px 12px; margin-bottom:10px;">'
                f'<div style="font-size:{font_size}px; font-weight:700; color:{c["text"]}; margin-bottom:5px;">Referenced Items ({len(ds_names)})</div>'
                f'<div style="font-family:Menlo,Monaco,monospace; font-size:{max(9, font_size - 2)}px;">{names_html}</div></div>'
            )

    # Summary metadata table
    meta_rows = [
        ("Format", file_desc or "Binary data"),
        ("Permissions", f"{perms} ({'Executable' if is_exec else 'Non-executable'})"),
        ("Magic", " ".join(f"{b:02X}" for b in head[:8]) if head else "—"),
    ]
    if sign_info:
        if "Identifier" in sign_info:
            meta_rows.append(("Identifier", sign_info["Identifier"][0]))
        if "Authority" in sign_info:
            meta_rows.append(("Signed By", " → ".join(sign_info["Authority"][:2])))
        elif "Signature" in sign_info:
            meta_rows.append(("Signature", sign_info["Signature"][0]))
        if "TeamIdentifier" in sign_info:
            meta_rows.append(("Team ID", sign_info["TeamIdentifier"][0]))

    meta_html = "".join(
        f'<tr>'
        f'<td style="color:{c["muted"]}; font-weight:600; padding:3px 12px 3px 0; white-space:nowrap; vertical-align:top;">{html.escape(k)}</td>'
        f'<td style="color:{c["text"]}; padding:3px 0; vertical-align:top;">{html.escape(v)}</td>'
        f'</tr>'
        for k, v in meta_rows
    )
    sections.append(
        f'<div style="background:{c["surface"]}; border:1px solid {c["line"]}; padding:10px 12px; margin-bottom:10px;">'
        f'<div style="font-size:{font_size + 1}px; font-weight:700; color:{c["text"]}; margin-bottom:6px;">Binary Summary</div>'
        f'<table cellspacing="0" cellpadding="0" style="font-family:-apple-system,BlinkMacSystemFont,sans-serif; font-size:{max(10, font_size - 1)}px;">'
        f'{meta_html}</table></div>'
    )

    if linked_libs:
        libs_html = "".join(
            f'<div style="padding:1px 0; color:{c["text"]};">• {html.escape(lib)}</div>'
            for lib in linked_libs
        )
        sections.append(
            f'<div style="background:{c["surface"]}; border:1px solid {c["line"]}; padding:10px 12px; margin-bottom:10px;">'
            f'<div style="font-size:{font_size}px; font-weight:700; color:{c["text"]}; margin-bottom:5px;">Linked Libraries ({len(linked_libs)})</div>'
            f'<div style="font-family:Menlo,Monaco,monospace; font-size:{max(9, font_size - 2)}px;">{libs_html}</div></div>'
        )

    if path.suffix.lower() == ".bin" and (strings := _embedded_bin_strings(raw_full)):
        rendered, _ = _render_code_html(path, strings, dark_mode, c, with_line_numbers=False, font_size=font_size)
        sections.append(
            f'<div style="font-size:{font_size}px; font-weight:700; color:{c["text"]}; margin:6px 0 4px 2px;">'
            f'Readable strings (first {len(raw_full):,} bytes)</div>{rendered}'
        )

    # Visual byte fingerprint, file structure map, and extracted clues (especially helpful for opaque .db / binary data)
    show_sig_card = (dot_info is None) and (not is_macho)
    visual_sections = render_binary_visual_sections(
        path,
        raw_full,
        st.st_size,
        dark_mode,
        c,
        font_size=font_size,
        include_signature_card=show_sig_card,
    )
    if show_sig_card and visual_sections:
        sections.insert(0, visual_sections[0])
        sections.extend(visual_sections[1:])
    else:
        sections.extend(visual_sections)

    # Color-coded Hex + ASCII dump (first 4 KB, 16 bytes per row)
    sections.append(render_color_hex_table(head, st.st_size, dark_mode, c, font_size=font_size))

    if path.suffix.lower() in DATABASE_EXTENSIONS:
        kind_label = file_desc.split(",")[0][:42] if (file_desc and file_desc.lower() != "data") else "Binary Database"
    else:
        kind_label = "Mach-O Executable" if is_macho else (file_desc.split(",")[0][:42] if file_desc else "Binary File")
    return f'<div style="padding:10px; background:{c["window"]};">{"".join(sections)}</div>', kind_label


def _fmt_date(ts):
    if ts is None:
        return "—"
    try:
        return datetime.fromtimestamp(ts).strftime("%d %b %Y  %H:%M")
    except (OSError, OverflowError, ValueError):
        return "—"


LINK_SHORTCUT_EXTENSIONS = {".webloc", ".inetloc", ".url", ".desktop"}
SUSPICIOUS_URL_SCHEMES = {"javascript", "vbscript", "data", "file", "ssh", "smb", "afp", "vnc", "rdp", "terminal"}
SCRIPT_RUN_EXTENSIONS = {
    ".sh", ".zsh", ".bash", ".command", ".tool", ".py", ".rb", ".pl", ".php", ".js", ".mjs", ".cjs",
    ".ts", ".scpt", ".applescript", ".osascript", ".awk", ".lua", ".bat", ".cmd", ".ps1",
}


def _detect_link_kind(path: Path) -> str | None:
    """Detect POSIX symlinks, macOS Finder Aliases, and web/desktop shortcut files without following links."""
    try:
        st = path.lstat()
    except OSError:
        return None
    if stat.S_ISLNK(st.st_mode):
        return "symlink"
    if not stat.S_ISREG(st.st_mode):
        return None
    suffix = path.suffix.lower()
    if suffix in {".webloc", ".inetloc"}:
        return "webloc"
    if suffix == ".url":
        return "url"
    if suffix == ".desktop":
        return "desktop"
    if 16 <= st.st_size <= 10 * 1024 * 1024:
        try:
            with path.open("rb") as handle:
                head = handle.read(16)
            if head == b"book\x00\x00\x00\x00mark\x00\x00\x00\x00":
                return "alias"
        except OSError:
            pass
    return None


def _format_owner(st) -> str:
    if pwd is None or grp is None:
        return "Unavailable"
    try:
        user = pwd.getpwuid(st.st_uid).pw_name
    except (KeyError, AttributeError):
        user = str(getattr(st, "st_uid", "?"))
    try:
        group = grp.getgrgid(st.st_gid).gr_name
    except (KeyError, AttributeError):
        group = str(getattr(st, "st_gid", "?"))
    return f"{user}:{group}"


def _read_xattrs(path: Path, follow_symlinks: bool = False) -> dict[str, bytes]:
    attrs: dict[str, bytes] = {}
    if not hasattr(os, "listxattr"):
        return attrs
    try:
        names = os.listxattr(path, follow_symlinks=follow_symlinks)
    except OSError:
        return attrs
    for name in names:
        try:
            attrs[name] = os.getxattr(path, name, follow_symlinks=follow_symlinks)
        except OSError:
            attrs[name] = b""
    return attrs


def _parse_quarantine(raw: bytes) -> str:
    text = raw.decode("utf-8", errors="replace").strip().strip("\x00")
    if not text:
        return "Present (com.apple.quarantine)"
    parts = text.split(";")
    flags = parts[0] if len(parts) > 0 else ""
    agent = parts[2] if len(parts) > 2 and parts[2] else ""
    ts_str = ""
    if len(parts) > 1 and parts[1]:
        try:
            ts_str = _fmt_date(int(parts[1], 16))
        except ValueError:
            ts_str = ""
    bits = []
    if agent:
        bits.append(f"via {agent}")
    if ts_str and ts_str != "—":
        bits.append(f"on {ts_str}")
    if flags:
        bits.append(f"flags {flags}")
    return "Quarantined (" + ", ".join(bits) + ")" if bits else f"Quarantined ({text})"


def _parse_where_froms(raw: bytes) -> list[str]:
    if not raw:
        return []
    try:
        parsed = plistlib.loads(raw)
        if isinstance(parsed, list):
            return [str(v).strip() for v in parsed if str(v).strip()]
        if isinstance(parsed, str) and parsed.strip():
            return [parsed.strip()]
    except Exception:
        pass
    return []


def _resolve_symlink_chain(path: Path, max_hops: int = 16) -> tuple[str, list[Path], Path | None, bool, bool]:
    """Walk a symlink chain safely without following infinite loops."""
    raw_first = ""
    hops: list[Path] = []
    seen: set[str] = set()
    cur = path
    is_loop = False
    for step in range(max_hops):
        key = os.path.abspath(cur)
        if key in seen:
            is_loop = True
            break
        seen.add(key)
        try:
            raw = os.readlink(cur)
        except OSError:
            break
        if step == 0:
            raw_first = raw
        nxt = Path(raw) if os.path.isabs(raw) else (cur.parent / raw)
        nxt_norm = Path(os.path.normpath(str(nxt)))
        hops.append(nxt_norm)
        cur = nxt_norm
        try:
            if not stat.S_ISLNK(cur.lstat().st_mode):
                break
        except OSError:
            break
    else:
        is_loop = True

    resolved = hops[-1] if hops else None
    exists = False
    if resolved is not None and not is_loop:
        try:
            resolved.stat()
            exists = True
        except OSError:
            exists = False
    return raw_first, hops, resolved, exists, is_loop


def _resolve_macos_alias(path: Path) -> Path | None:
    """Resolve a macOS Finder Alias bookmark read-only without mounting volumes or launching UI."""
    try:
        from Foundation import NSData, NSURL  # type: ignore

        raw = path.read_bytes()
        ns_data = NSData.dataWithBytes_length_(raw, len(raw))
        # NSURLBookmarkResolutionWithoutUI (1<<8) | NSURLBookmarkResolutionWithoutMounting (1<<9)
        opts = (1 << 8) | (1 << 9)
        res = NSURL.URLByResolvingBookmarkData_options_relativeToURL_bookmarkDataIsStale_error_(
            ns_data, opts, None, None, None
        )
        ns_url = res[0] if isinstance(res, tuple) else res
        if ns_url is not None and ns_url.path():
            return Path(str(ns_url.path()))
    except Exception:
        pass

    # Pure-Python fallback: extract POSIX path strings embedded in macOS bookmark blobs
    try:
        raw = path.read_bytes()[:262144]
        candidates = []
        for match in re.finditer(rb"/(?:Users|Applications|System|Library|Volumes|opt|usr|etc|var|private|tmp)/[\x20-\x7e]{2,260}", raw):
            text = match.group(0).decode("utf-8", errors="ignore").rstrip("\x00")
            if text and "\x00" not in text:
                candidates.append(text)
        for cand in sorted(set(candidates), key=len, reverse=True):
            p = Path(cand)
            if p.exists():
                return p
        if candidates:
            return Path(max(candidates, key=len))
    except OSError:
        pass
    return None


def _parse_shortcut_file(path: Path, link_kind: str) -> dict:
    """Safely extract destination URL / Exec / metadata from .webloc, .inetloc, .url, or .desktop files."""
    out: dict = {"url": "", "exec_cmd": "", "extra": [], "raw_text": ""}
    try:
        raw = path.read_bytes()[:65536]
    except OSError as exc:
        out["error"] = str(exc)
        return out

    if link_kind == "webloc":
        try:
            parsed = plistlib.loads(raw)
            if isinstance(parsed, dict):
                out["url"] = str(parsed.get("URL") or parsed.get("url") or "").strip()
                for k, v in parsed.items():
                    if k.lower() != "url":
                        out["extra"].append((str(k), str(v)))
                out["raw_text"] = json.dumps(parsed, indent=2, default=str, ensure_ascii=False)
                return out
        except Exception:
            pass

    text = raw.decode("utf-8", errors="replace")
    out["raw_text"] = text
    for line in text.splitlines():
        s = line.strip()
        if not s or s.startswith(("#", ";", "[")):
            continue
        if "=" not in s:
            continue
        k, v = s.split("=", 1)
        k_low = k.strip().lower()
        v = v.strip()
        if k_low == "url" and not out["url"]:
            out["url"] = v
        elif k_low == "exec" and not out["exec_cmd"]:
            out["exec_cmd"] = v
        elif k_low in {"name", "type", "path", "workingdirectory", "terminal", "comment"}:
            out["extra"].append((k.strip(), v))
    return out


def _read_codesign_summary(path: Path) -> dict[str, list[str]]:
    info: dict[str, list[str]] = {}
    _out, err = _run_quick_cmd(["/usr/bin/codesign", "-dv", str(path)], timeout=1.0)
    for line in err.splitlines():
        if "=" in line:
            k, v = line.split("=", 1)
            k = k.strip()
            if k in ("Identifier", "Format", "TeamIdentifier", "Authority", "Signature"):
                info.setdefault(k, []).append(v.strip())
    return info


def _inspect_link(path: Path, link_kind: str) -> dict:
    """Gather comprehensive read-only security & metadata details about a link or shortcut."""
    info: dict = {
        "source_path": path,
        "link_kind": link_kind,
        "link_label": {
            "symlink": "Symbolic Link",
            "alias": "macOS Finder Alias",
            "webloc": "macOS Web Shortcut",
            "url": "Internet Shortcut (.url)",
            "desktop": "Desktop Shortcut (.desktop)",
        }.get(link_kind, "Link"),
        "raw_target": "",
        "hops": [],
        "resolved_target": None,
        "target_exists": False,
        "target_is_dir": False,
        "is_loop": False,
        "url": "",
        "exec_cmd": "",
        "shortcut_extra": [],
        "link_meta": [],
        "target_meta": [],
        "what_runs_summary": "",
        "shebang": "",
        "code_path": None,
        "code_snippet": "",
        "code_truncated": False,
        "linked_libs": [],
        "sign_info": {},
        "warnings": [],
        "notes": [],
        "risk_level": "info",
    }

    # 1. Link file's own metadata (never following symlink)
    try:
        lst = path.lstat()
        info["link_meta"].extend([
            ("Created", _fmt_date(getattr(lst, "st_birthtime", None))),
            ("Modified", _fmt_date(lst.st_mtime)),
            ("Last opened", _fmt_date(lst.st_atime)),
            ("Owner", _format_owner(lst)),
            ("Permissions", stat.filemode(lst.st_mode)),
            ("Link size", format_size(lst.st_size)),
        ])
    except OSError as exc:
        info["warnings"].append(f"Cannot inspect link metadata: {exc}")

    link_xattrs = _read_xattrs(path, follow_symlinks=False)
    if "com.apple.quarantine" in link_xattrs:
        q_str = _parse_quarantine(link_xattrs["com.apple.quarantine"])
        info["link_meta"].append(("Quarantine", q_str))
        info["warnings"].append(f"Link itself is quarantined ({q_str})")
    if "com.apple.metadata:kMDItemWhereFroms" in link_xattrs:
        wf = _parse_where_froms(link_xattrs["com.apple.metadata:kMDItemWhereFroms"])
        if wf:
            info["link_meta"].append(("Downloaded from", " · ".join(wf[:2])))
    other_link_xattrs = [k for k in link_xattrs if k not in {"com.apple.quarantine", "com.apple.metadata:kMDItemWhereFroms"}]
    if other_link_xattrs:
        info["link_meta"].append(("Extended attrs", ", ".join(other_link_xattrs[:6])))

    # 2. Resolve destination depending on link kind
    if link_kind == "symlink":
        raw, hops, resolved, exists, is_loop = _resolve_symlink_chain(path)
        info["raw_target"] = raw
        info["hops"] = hops
        info["resolved_target"] = resolved
        info["target_exists"] = exists
        info["is_loop"] = is_loop
        is_abs = os.path.isabs(raw)
        info["link_label"] = "Symbolic Link (Absolute)" if is_abs else "Symbolic Link (Relative)"
        if is_loop:
            info["warnings"].append("Symbolic link forms a circular loop (cannot resolve to a real target)")
        elif not exists:
            info["warnings"].append("Broken symbolic link — destination path does not exist on disk")
        if len(hops) > 1:
            info["warnings"].append(f"Multi-hop symlink chain ({len(hops)} hops) — verify every intermediate step")
    elif link_kind == "alias":
        resolved = _resolve_macos_alias(path)
        info["resolved_target"] = resolved
        info["raw_target"] = str(resolved) if resolved is not None else "(Unable to decode Finder Alias bookmark)"
        if resolved is not None:
            info["target_exists"] = resolved.exists()
            if not info["target_exists"]:
                info["warnings"].append("Alias target does not currently exist on disk (or is on an unmounted volume)")
        else:
            info["warnings"].append("Could not decode target path from macOS Alias bookmark data")
    elif link_kind in {"webloc", "url", "desktop"}:
        sc = _parse_shortcut_file(path, link_kind)
        info["url"] = sc.get("url", "")
        info["exec_cmd"] = sc.get("exec_cmd", "")
        info["shortcut_extra"] = sc.get("extra", [])
        info["code_path"] = path
        info["code_snippet"] = (sc.get("raw_text") or "")[:16000]
        if info["url"]:
            info["raw_target"] = info["url"]
            parsed_url = urllib.parse.urlparse(info["url"])
            scheme = (parsed_url.scheme or "").lower()
            host = parsed_url.hostname or ""
            if scheme == "file":
                local_path = Path(urllib.parse.unquote(parsed_url.path))
                info["resolved_target"] = local_path
                info["target_exists"] = local_path.exists()
                info["warnings"].append("Shortcut points to a local file:// URI instead of a web page")
            elif scheme in SUSPICIOUS_URL_SCHEMES:
                info["warnings"].append(f"Potentially dangerous URI scheme: {scheme}:")
            elif scheme == "http":
                info["warnings"].append("Unencrypted http:// URL (not HTTPS)")
            if host and "xn--" in host.lower():
                info["warnings"].append(f"Internationalized punycode domain ({host}) — inspect carefully for lookalike phishing")
            if host and re.match(r"^\d{1,3}(?:\.\d{1,3}){3}$", host):
                info["warnings"].append(f"Points directly to raw IP address ({host}) instead of a domain name")
            if scheme in {"http", "https"}:
                info["what_runs_summary"] = f"Opens web address in your default browser ({scheme}://{host or parsed_url.netloc})"
            elif scheme:
                info["what_runs_summary"] = f"Invokes macOS handler for {scheme}:// URI"
        if info["exec_cmd"]:
            info["warnings"].append(f"Executes command on launch: {info['exec_cmd']}")
            info["what_runs_summary"] = f"Runs shell/application command: {info['exec_cmd']}"

    # 3. Inspect resolved local filesystem target (if any)
    target: Path | None = info["resolved_target"]
    if target is not None and not info["is_loop"]:
        target_str = str(target)
        home_str = str(Path.home())
        if target_str.startswith(("/tmp/", "/private/tmp/", "/var/tmp/")):
            info["warnings"].append("Target lives in a temporary directory (/tmp) — common location for dropped payloads")
        if "/LaunchAgents/" in target_str or "/LaunchDaemons/" in target_str:
            info["warnings"].append("Target lives in a macOS LaunchAgents/LaunchDaemons persistence folder")
        if any(part.startswith(".") for part in target.parts[1:]):
            info["notes"].append("Target path includes a hidden dot-file or dot-folder")
        if not target_str.startswith(home_str + "/") and target_str != home_str:
            info["notes"].append("Points outside your Home folder")

    if target is not None and info["target_exists"] and not info["is_loop"]:
        try:
            tst = target.stat()
        except OSError as exc:
            info["warnings"].append(f"Cannot read target metadata: {exc}")
            tst = None

        if tst is not None:
            is_dir = stat.S_ISDIR(tst.st_mode)
            is_reg = stat.S_ISREG(tst.st_mode)
            is_app = is_dir and target.suffix.lower() == ".app"
            is_exec = is_reg and bool(tst.st_mode & 0o111)
            info["target_is_dir"] = is_dir

            file_desc, _ = _run_quick_cmd(["/usr/bin/file", "-b", str(target)], timeout=0.8) if not is_dir else ("", "")
            kind_desc = "macOS Application Bundle (.app)" if is_app else ("Folder" if is_dir else (file_desc or file_kind(target.name)))
            info["target_meta"].extend([
                ("Target kind", kind_desc),
                ("Target size", format_size(tst.st_size) if is_reg else "Folder"),
                ("Created", _fmt_date(getattr(tst, "st_birthtime", None))),
                ("Modified", _fmt_date(tst.st_mtime)),
                ("Last opened", _fmt_date(tst.st_atime)),
                ("Owner", _format_owner(tst)),
                ("Permissions", f"{stat.filemode(tst.st_mode)} ({'Executable' if is_exec else 'Non-executable'})" if is_reg else stat.filemode(tst.st_mode)),
            ])

            target_xattrs = _read_xattrs(target, follow_symlinks=True)
            if "com.apple.quarantine" in target_xattrs:
                q_str = _parse_quarantine(target_xattrs["com.apple.quarantine"])
                info["target_meta"].append(("Quarantine", q_str))
                info["warnings"].append(f"Target is quarantined ({q_str})")
            if "com.apple.metadata:kMDItemWhereFroms" in target_xattrs:
                wf = _parse_where_froms(target_xattrs["com.apple.metadata:kMDItemWhereFroms"])
                if wf:
                    info["target_meta"].append(("Downloaded from", " · ".join(wf[:2])))

            # Inspect what actually executes when this target is opened/clicked
            if is_app:
                plist_path = target / "Contents" / "Info.plist"
                bundle_exec = ""
                bundle_id = ""
                bundle_name = target.stem
                if plist_path.is_file():
                    try:
                        with plist_path.open("rb") as fh:
                            plist = plistlib.load(fh)
                        bundle_exec = str(plist.get("CFBundleExecutable") or "")
                        bundle_id = str(plist.get("CFBundleIdentifier") or "")
                        bundle_name = str(plist.get("CFBundleName") or target.stem)
                        bundle_ver = str(plist.get("CFBundleShortVersionString") or plist.get("CFBundleVersion") or "")
                        if bundle_id:
                            info["target_meta"].append(("Bundle ID", bundle_id))
                        if bundle_ver:
                            info["target_meta"].append(("Version", bundle_ver))
                        if bundle_exec:
                            info["target_meta"].append(("Executable", f"Contents/MacOS/{bundle_exec}"))
                    except Exception:
                        pass
                sign_info = _read_codesign_summary(target)
                info["sign_info"] = sign_info
                if "Authority" in sign_info:
                    info["target_meta"].append(("Signed by", " → ".join(sign_info["Authority"][:2])))
                elif "Signature" in sign_info:
                    sig = sign_info["Signature"][0]
                    info["target_meta"].append(("Signature", sig))
                    if "adhoc" in sig.lower():
                        info["warnings"].append("Application is ad-hoc signed (no verified Apple/Developer certificate)")
                else:
                    info["warnings"].append("Application bundle has no valid macOS code signature")
                if "TeamIdentifier" in sign_info:
                    info["target_meta"].append(("Team ID", sign_info["TeamIdentifier"][0]))
                info["what_runs_summary"] = f"Launches macOS application {bundle_name}.app" + (f" ({bundle_id})" if bundle_id else "")

                # Inspect the bundle's actual executable — catches disguised shell-script .app payloads!
                if bundle_exec:
                    exec_path = target / "Contents" / "MacOS" / bundle_exec
                    if exec_path.is_file():
                        try:
                            with exec_path.open("rb") as fh:
                                head = fh.read(16384)
                            if head[:4] not in MACHO_MAGICS and b"\x00" not in head[:1024]:
                                snippet = head.decode("utf-8", errors="replace")
                                info["code_path"] = exec_path
                                info["code_snippet"] = snippet
                                info["code_truncated"] = exec_path.stat().st_size > len(head)
                                if snippet.startswith("#!"):
                                    info["shebang"] = snippet.splitlines()[0].strip()
                                info["warnings"].append(
                                    f"App bundle executable (Contents/MacOS/{bundle_exec}) is a script rather than a compiled binary — inspect the code below!"
                                )
                        except OSError:
                            pass

            elif is_dir:
                subfolders = 0
                files = 0
                try:
                    with os.scandir(target) as it:
                        for entry in it:
                            if entry.name.startswith("."):
                                continue
                            try:
                                if entry.is_dir(follow_symlinks=False):
                                    subfolders += 1
                                else:
                                    files += 1
                            except OSError:
                                files += 1
                except OSError:
                    pass
                info["what_runs_summary"] = (
                    f"Opens folder in Finder / File Cleaner ({subfolders:,} "
                    f"{'folder' if subfolders == 1 else 'folders'}, {files:,} {'file' if files == 1 else 'files'})"
                )

            elif is_reg:
                head = b""
                try:
                    with target.open("rb") as fh:
                        head = fh.read(16384)
                except OSError:
                    pass
                is_macho = head[:4] in MACHO_MAGICS
                is_elf = head[:4] == b"\x7fELF"
                is_script_ext = target.suffix.lower() in SCRIPT_RUN_EXTENSIONS
                is_text_like = bool(head) and (b"\x00" not in head[:2048])
                if is_text_like:
                    try:
                        decoded = head.decode("utf-8", errors="replace")
                    except Exception:
                        decoded = ""
                else:
                    decoded = ""

                if decoded.startswith("#!"):
                    info["shebang"] = decoded.splitlines()[0].strip()

                if is_macho or is_elf:
                    sign_info = _read_codesign_summary(target) if is_macho else {}
                    info["sign_info"] = sign_info
                    if "Authority" in sign_info:
                        info["target_meta"].append(("Signed by", " → ".join(sign_info["Authority"][:2])))
                    elif "Signature" in sign_info:
                        sig = sign_info["Signature"][0]
                        info["target_meta"].append(("Signature", sig))
                        if "adhoc" in sig.lower():
                            info["warnings"].append("Compiled binary is ad-hoc signed (no verified Apple/Developer certificate)")
                    elif is_macho:
                        info["warnings"].append("Compiled Mach-O binary is unsigned")
                    if "TeamIdentifier" in sign_info:
                        info["target_meta"].append(("Team ID", sign_info["TeamIdentifier"][0]))
                    if is_macho:
                        otool_out, _ = _run_quick_cmd(["/usr/bin/otool", "-L", str(target)], timeout=0.8)
                        for line in otool_out.splitlines()[1:18]:
                            lib = line.strip().split(" (")[0]
                            if lib:
                                info["linked_libs"].append(lib)
                    info["warnings"].append("Points to a compiled executable binary — running it executes native machine code")
                    info["what_runs_summary"] = f"Executes native compiled binary ({file_desc.split(',')[0] if file_desc else 'Executable'})"

                elif info["shebang"] or is_exec or is_script_ext:
                    if is_exec or info["shebang"] or target.suffix.lower() in {".command", ".tool", ".sh", ".zsh", ".bash"}:
                        info["warnings"].append(
                            f"Target is an executable script ({info['shebang'] or target.suffix or 'executable permission set'}) — review the code below before opening"
                        )
                    if info["shebang"]:
                        info["what_runs_summary"] = f"Runs script via {info['shebang'][2:].strip()}"
                    elif is_script_ext:
                        info["what_runs_summary"] = f"Script / source file ({target.suffix.lstrip('.').upper()}) — opens in default handler or executes if run"
                    else:
                        info["what_runs_summary"] = "File has executable permission bit (+x) set"
                    if decoded:
                        info["code_path"] = target
                        info["code_snippet"] = decoded
                        info["code_truncated"] = tst.st_size > len(head)

                else:
                    # Regular non-executable file (image, document, text, archive, etc.)
                    fk = file_kind(target.name)
                    ext_lbl = target.suffix.lstrip(".").upper() or "file"
                    info["what_runs_summary"] = f"Opens non-executable {fk} ({ext_lbl}) in its default macOS application"
                    if decoded and (target.suffix.lower() in TEXT_EXTENSIONS or target.name.lower() in TEXT_FILENAMES):
                        info["code_path"] = target
                        info["code_snippet"] = decoded
                        info["code_truncated"] = tst.st_size > len(head)

    # 4. Determine overall risk level for banner color
    if info["is_loop"] or any(
        kw in w.lower()
        for w in info["warnings"]
        for kw in ("quarantined", "dangerous uri", "launchagents", "launchdaemons", "disguised", "script rather than", "unsigned", "executes command", "/tmp")
    ):
        info["risk_level"] = "high"
    elif info["warnings"]:
        info["risk_level"] = "broken" if (not info["target_exists"] and not info["url"] and not info["exec_cmd"]) else "caution"
    else:
        info["risk_level"] = "safe"

    return info


def _render_link_inspector_html(info: dict, dark_mode: bool, c: dict, font_size: int = 12) -> str:
    """Render a clean, security-oriented HTML report for a symlink, alias, or shortcut."""
    risk = info["risk_level"]
    if risk == "high":
        banner_border = "#E05A5A"
        banner_bg = "rgba(224, 90, 90, 0.14)" if dark_mode else "rgba(224, 90, 90, 0.10)"
        badge_bg = "#D94848"
        badge_text = "REVIEW CAREFULLY"
        banner_title = "Potential Risk Signals Detected"
    elif risk == "caution":
        banner_border = "#D99B26"
        banner_bg = "rgba(217, 155, 38, 0.14)" if dark_mode else "rgba(217, 155, 38, 0.10)"
        badge_bg = "#C58617"
        badge_text = "CAUTION"
        banner_title = "Check Destination & Behavior Before Opening"
    elif risk == "broken":
        banner_border = c["muted"]
        banner_bg = c["surface"]
        badge_bg = c["quiet"]
        badge_text = "BROKEN LINK"
        banner_title = "Target Not Found on Disk"
    else:
        banner_border = "#35A866"
        banner_bg = "rgba(53, 168, 102, 0.13)" if dark_mode else "rgba(53, 168, 102, 0.09)"
        badge_bg = "#2A8F55"
        badge_text = "LOOKS NORMAL"
        banner_title = "No Suspicious Signals Found"

    link_color = c["icon_light"] if dark_mode else c["accent"]
    sections = []

    # 1. Security assessment banner
    bullets_html = ""
    for w in info["warnings"]:
        bullets_html += f'<div style="padding:2px 0; color:{c["text"]};">• {html.escape(w)}</div>'
    for n in info["notes"]:
        bullets_html += f'<div style="padding:2px 0; color:{c["muted"]};">• {html.escape(n)}</div>'
    if not bullets_html:
        bullets_html = f'<div style="padding:2px 0; color:{c["muted"]};">• Local target exists, no quarantine attribute, and no unsigned executable detected.</div>'

    sections.append(
        f'<div style="background:{banner_bg}; border:1px solid {banner_border}; padding:10px 12px; margin-bottom:10px;">'
        f'<div style="margin-bottom:5px;">'
        f'<span style="background:{badge_bg}; color:#FFFFFF; font-size:{max(9, font_size - 2)}px; font-weight:700; '
        f'padding:2px 6px; letter-spacing:0.4px;">{badge_text}</span> '
        f'<span style="font-size:{font_size + 1}px; font-weight:700; color:{c["text"]}; margin-left:6px;">{html.escape(banner_title)}</span>'
        f'</div>'
        f'<div style="font-family:-apple-system,BlinkMacSystemFont,sans-serif; font-size:{max(10, font_size - 1)}px; line-height:1.45;">'
        f'{bullets_html}</div></div>'
    )

    # 2. Destination / Route card (clickable links to jump to folder/target in File Cleaner)
    route_rows = [("Link Type", html.escape(info["link_label"]))]
    if info["raw_target"]:
        if info["url"] and not info["url"].lower().startswith("file://"):
            u_href = "copyurl:" + urllib.parse.quote(info["url"], safe="")
            route_rows.append((
                "Destination URL",
                f'<a href="{u_href}" style="color:{link_color}; text-decoration:underline; word-break:break-all;">'
                f'{html.escape(info["url"])}</a>'
                f' <span style="color:{c["muted"]}; font-size:{max(9, font_size - 2)}px;">(click to copy safely)</span>',
            ))
        else:
            route_rows.append((
                "Raw Target",
                f'<span style="font-family:Menlo,Monaco,monospace; font-size:{max(10, font_size - 1)}px; word-break:break-all;">'
                f'{html.escape(info["raw_target"])}</span>',
            ))

    target: Path | None = info["resolved_target"]
    if target is not None:
        t_href = "goto:" + urllib.parse.quote(str(target), safe="")
        parent_dir = target.parent
        p_href = "gotodir:" + urllib.parse.quote(str(parent_dir), safe="")
        status_tag = "Exists" if info["target_exists"] else ("Loop" if info["is_loop"] else "Missing")
        route_rows.append((
            "Resolved Route",
            f'<a href="{t_href}" style="color:{link_color}; text-decoration:underline; '
            f'font-family:Menlo,Monaco,monospace; font-size:{max(10, font_size - 1)}px; word-break:break-all;">'
            f'{html.escape(str(target))}</a>'
            f' <span style="color:{c["muted"]};">({status_tag})</span>',
        ))
        route_rows.append((
            "Containing Folder",
            f'<a href="{p_href}" style="color:{link_color}; text-decoration:underline; '
            f'font-family:Menlo,Monaco,monospace; font-size:{max(10, font_size - 1)}px; word-break:break-all;">'
            f'{html.escape(str(parent_dir))}</a>',
        ))

    if len(info["hops"]) > 1:
        hop_lines = []
        for idx, hop in enumerate(info["hops"], start=1):
            h_href = "goto:" + urllib.parse.quote(str(hop), safe="")
            hop_lines.append(
                f'{idx}. <a href="{h_href}" style="color:{link_color}; text-decoration:underline; '
                f'font-family:Menlo,Monaco,monospace; font-size:{max(9, font_size - 2)}px;">{html.escape(str(hop))}</a>'
            )
        route_rows.append(("Redirect Chain", "<br>".join(hop_lines)))

    if info["exec_cmd"]:
        route_rows.append((
            "Exec Command",
            f'<span style="font-family:Menlo,Monaco,monospace; color:#E05A5A;">{html.escape(info["exec_cmd"])}</span>',
        ))
    for k, v in info["shortcut_extra"]:
        route_rows.append((k, html.escape(v)))

    route_table = "".join(
        f'<tr>'
        f'<td style="color:{c["muted"]}; font-weight:600; padding:3px 12px 3px 0; white-space:nowrap; vertical-align:top;">{html.escape(k)}</td>'
        f'<td style="color:{c["text"]}; padding:3px 0; vertical-align:top;">{v_html}</td>'
        f'</tr>'
        for k, v_html in route_rows
    )
    sections.append(
        f'<div style="background:{c["surface"]}; border:1px solid {c["line"]}; padding:10px 12px; margin-bottom:10px;">'
        f'<div style="font-size:{font_size + 1}px; font-weight:700; color:{c["text"]}; margin-bottom:6px;">Where This Link Goes</div>'
        f'<table cellspacing="0" cellpadding="0" style="width:100%; font-family:-apple-system,BlinkMacSystemFont,sans-serif; font-size:{max(10, font_size - 1)}px;">'
        f'{route_table}</table></div>'
    )

    # 3. What Runs When Clicked / Opened + Code Inspection
    what_summary = info["what_runs_summary"] or (
        "Broken link — nothing executes because the target does not exist."
        if not info["target_exists"] and not info["url"] else "Inspect target metadata below."
    )
    run_inner = (
        f'<div style="font-family:-apple-system,BlinkMacSystemFont,sans-serif; font-size:{max(10, font_size - 1)}px; '
        f'color:{c["text"]}; margin-bottom:6px; line-height:1.45;">{html.escape(what_summary)}</div>'
    )
    if info["shebang"]:
        run_inner += (
            f'<div style="font-family:Menlo,Monaco,monospace; font-size:{max(9, font_size - 1)}px; '
            f'color:{c["muted"]}; margin-bottom:6px;">Interpreter: <b style="color:{c["text"]};">{html.escape(info["shebang"])}</b></div>'
        )
    if info["code_snippet"] and info["code_path"] is not None:
        code_html, _lang = _render_code_html(
            info["code_path"],
            info["code_snippet"],
            dark_mode,
            c,
            with_line_numbers=True,
            font_size=max(10, font_size - 1),
            wrap_lines=True,
        )
        trunc_lbl = " (first 16 KB)" if info["code_truncated"] else ""
        run_inner += (
            f'<div style="font-size:{max(10, font_size - 1)}px; font-weight:600; color:{c["muted"]}; margin:4px 0 4px 0;">'
            f'Code / Contents ({html.escape(info["code_path"].name)}{trunc_lbl})</div>'
            f'<div style="border:1px solid {c["line"]};">{code_html}</div>'
        )
    if info["linked_libs"]:
        libs_html = "".join(
            f'<div style="padding:1px 0; color:{c["text"]};">• {html.escape(lib)}</div>'
            for lib in info["linked_libs"]
        )
        run_inner += (
            f'<div style="font-size:{max(10, font_size - 1)}px; font-weight:600; color:{c["muted"]}; margin:6px 0 3px 0;">'
            f'Linked Libraries ({len(info["linked_libs"])})</div>'
            f'<div style="font-family:Menlo,Monaco,monospace; font-size:{max(9, font_size - 2)}px;">{libs_html}</div>'
        )
    sections.append(
        f'<div style="background:{c["surface"]}; border:1px solid {c["line"]}; padding:10px 12px; margin-bottom:10px;">'
        f'<div style="font-size:{font_size + 1}px; font-weight:700; color:{c["text"]}; margin-bottom:6px;">What Runs When Opened</div>'
        f'{run_inner}</div>'
    )

    # 4. Link Metadata & Target Metadata tables
    def _meta_card(title: str, rows: list[tuple[str, str]]) -> str:
        if not rows:
            return ""
        body = "".join(
            f'<tr>'
            f'<td style="color:{c["muted"]}; font-weight:600; padding:3px 12px 3px 0; white-space:nowrap; vertical-align:top;">{html.escape(k)}</td>'
            f'<td style="color:{c["text"]}; padding:3px 0; vertical-align:top; word-break:break-word;">{html.escape(v)}</td>'
            f'</tr>'
            for k, v in rows
        )
        return (
            f'<div style="background:{c["surface"]}; border:1px solid {c["line"]}; padding:10px 12px; margin-bottom:10px;">'
            f'<div style="font-size:{font_size + 1}px; font-weight:700; color:{c["text"]}; margin-bottom:6px;">{html.escape(title)}</div>'
            f'<table cellspacing="0" cellpadding="0" style="width:100%; font-family:-apple-system,BlinkMacSystemFont,sans-serif; font-size:{max(10, font_size - 1)}px;">'
            f'{body}</table></div>'
        )

    sections.append(_meta_card("Link Metadata", info["link_meta"]))
    if info["target_meta"]:
        sections.append(_meta_card("Target Metadata", info["target_meta"]))

    return f'<div style="padding:10px; background:{c["window"]};">{"".join(sections)}</div>'


def _is_imaginy_3d_file(path: Path) -> bool:
    try:
        if not path.is_file():
            return False
    except OSError:
        return False
    lower_name = path.name.lower()
    if lower_name.endswith(".gcode.3mf"):
        return True
    suffix = path.suffix.lower()
    if suffix in IMAGINY_3D_EXTENSIONS:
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
        try:
            with zipfile.ZipFile(path, "r") as archive:
                return any(
                    not member.lower().endswith("/")
                    and "__macosx/" not in member.lower()
                    and member.lower().endswith(IMAGINY_ZIP_INNER_EXTENSIONS)
                    for member in archive.namelist()
                )
        except (OSError, zipfile.BadZipFile):
            return False
    return False

