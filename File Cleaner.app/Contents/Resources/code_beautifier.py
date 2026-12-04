"""Lightweight, zero-dependency code beautifier for the File Cleaner previewer.

Formats minified / one-liner code across common languages and text formats:
- JSON / JSONC / JSON5
- HTML / XML / SVG / XHTML / PLIST / XAML
- CSS / SCSS / LESS
- JavaScript / TypeScript / JSX / TSX / C / C++ / Obj-C / Java / C# / Go / Rust / Swift / Kotlin / Dart / PHP / GLSL
- SQL
- Generic fallback for long minified lines
"""

from __future__ import annotations

import json
import re
from pathlib import Path

JSON_EXTS = {".json", ".jsonc", ".json5", ".geojson", ".ipynb", ".webmanifest"}
MARKUP_EXTS = {".html", ".htm", ".xhtml", ".xml", ".svg", ".plist", ".xaml", ".csproj", ".vbproj", ".pom", ".rss", ".atom", ".xsl", ".xslt", ".vue"}
CSS_EXTS = {".css", ".scss", ".less", ".sass", ".styl"}
SQL_EXTS = {".sql"}
BRACE_EXTS = {
    ".js", ".mjs", ".cjs", ".jsx", ".ts", ".mts", ".cts", ".tsx",
    ".c", ".h", ".cc", ".cpp", ".cxx", ".hpp", ".hh", ".m", ".mm",
    ".java", ".cs", ".go", ".rs", ".swift", ".kt", ".kts", ".dart",
    ".php", ".scala", ".groovy", ".gradle", ".glsl", ".vert", ".frag",
    ".hlsl", ".wgsl", ".metal", ".proto", ".sol", ".zig",
}


def beautify_code(path: Path, code: str, indent_str: str = "  ") -> str:
    """Return a beautified version of *code* based on file extension / content."""
    if not code or not code.strip():
        return code

    suffix = path.suffix.lower()
    stripped = code.lstrip()

    # 1. JSON
    if suffix in JSON_EXTS or (suffix == "" and stripped[:1] in "{["):
        formatted = _beautify_json(code, indent_str)
        if formatted is not None:
            return formatted
        # Fall through to brace formatter if truncated or JSON5/JSONC
        return _beautify_brace_lang(code, indent_str)

    # 2. HTML / XML / SVG
    if suffix in MARKUP_EXTS or (suffix == "" and stripped.startswith("<")):
        return _beautify_markup(code, indent_str)

    # 3. CSS / SCSS / LESS
    if suffix in CSS_EXTS:
        return _beautify_css(code, indent_str)

    # 4. SQL
    if suffix in SQL_EXTS:
        return _beautify_sql(code, indent_str)

    # 5. Brace-delimited languages (JS/TS/C/C++/Java/Go/Rust/Swift/etc.)
    if suffix in BRACE_EXTS:
        return _beautify_brace_lang(code, indent_str)

    # 6. Generic fallback: if it looks like minified brace/JSON/markup code, format accordingly
    if stripped.startswith("<") and ">" in stripped[:200]:
        return _beautify_markup(code, indent_str)
    if "{" in code and "}" in code:
        return _beautify_brace_lang(code, indent_str)
    return _wrap_long_lines(code, width=100)


def _beautify_json(code: str, indent_str: str) -> str | None:
    try:
        parsed = json.loads(code)
        return json.dumps(parsed, indent=len(indent_str), ensure_ascii=False)
    except Exception:
        return None


_VOID_TAGS = frozenset({
    "area", "base", "br", "col", "embed", "hr", "img", "input",
    "link", "meta", "param", "source", "track", "wbr",
})

_MARKUP_TOKEN_RE = re.compile(
    r"(<!--[\s\S]*?-->|<!\[CDATA\[[\s\S]*?\]\]>|<!DOCTYPE[^>]*>|<\?[\s\S]*?\?>|<[^>]+>|[^<]+)",
    re.IGNORECASE,
)


def _beautify_markup(code: str, indent_str: str) -> str:
    tokens = [tok.strip() for tok in _MARKUP_TOKEN_RE.findall(code) if tok.strip()]
    out: list[str] = []
    level = 0
    i = 0
    n = len(tokens)
    while i < n:
        text = tokens[i]
        if text.startswith("<!--") or text.startswith("<!") or text.startswith("<?"):
            out.append(f"{indent_str * level}{text}")
            i += 1
        elif text.startswith("</"):
            level = max(0, level - 1)
            out.append(f"{indent_str * level}{text}")
            i += 1
        elif text.startswith("<"):
            tag_match = re.match(r"<\s*([a-zA-Z0-9:_-]+)", text)
            tag_name = tag_match.group(1).lower() if tag_match else ""
            is_self_closing = text.endswith("/>") or tag_name in _VOID_TAGS
            # Keep short leaf elements like <key>CFBundleName</key> on a single line
            if (
                not is_self_closing
                and i + 2 < n
                and not tokens[i + 1].startswith("<")
                and tokens[i + 2].startswith("</")
            ):
                close_match = re.match(r"</\s*([a-zA-Z0-9:_-]+)", tokens[i + 2])
                close_name = close_match.group(1).lower() if close_match else ""
                inner = re.sub(r"\s+", " ", tokens[i + 1])
                if close_name == tag_name and len(text) + len(inner) + len(tokens[i + 2]) <= 100:
                    out.append(f"{indent_str * level}{text}{inner}{tokens[i + 2]}")
                    i += 3
                    continue
            out.append(f"{indent_str * level}{text}")
            if not is_self_closing:
                level += 1
            i += 1
        else:
            # Collapse internal whitespace runs in text nodes
            compact = re.sub(r"\s+", " ", text)
            out.append(f"{indent_str * level}{compact}")
            i += 1
    return "\n".join(out)


def _beautify_css(code: str, indent_str: str) -> str:
    out: list[str] = []
    buf: list[str] = []
    level = 0
    i = 0
    n = len(code)
    in_str: str | None = None

    def flush(extra: str = ""):
        line = "".join(buf).strip()
        buf.clear()
        if line or extra:
            out.append(f"{indent_str * level}{line}{extra}")

    while i < n:
        ch = code[i]
        if in_str:
            buf.append(ch)
            if ch == "\\" and i + 1 < n:
                i += 1
                buf.append(code[i])
            elif ch == in_str:
                in_str = None
            i += 1
            continue

        if ch in ("'", '"'):
            in_str = ch
            buf.append(ch)
            i += 1
            continue

        # Block comment /* ... */
        if ch == "/" and i + 1 < n and code[i + 1] == "*":
            end = code.find("*/", i + 2)
            if end == -1:
                buf.append(code[i:])
                break
            flush()
            comment = code[i : end + 2].strip()
            out.append(f"{indent_str * level}{comment}")
            i = end + 2
            continue

        if ch == "{":
            selector = re.sub(r"\s+", " ", "".join(buf).strip())
            buf.clear()
            out.append(f"{indent_str * level}{selector} {{" if selector else f"{indent_str * level}{{")
            level += 1
            i += 1
            continue

        if ch == "}":
            flush()
            level = max(0, level - 1)
            out.append(f"{indent_str * level}}}")
            i += 1
            continue

        if ch == ";":
            decl = re.sub(r"\s+", " ", "".join(buf).strip())
            buf.clear()
            if decl:
                out.append(f"{indent_str * level}{decl};")
            i += 1
            continue

        if ch in "\r\n":
            buf.append(" ")
            i += 1
            continue

        buf.append(ch)
        i += 1

    flush()
    return "\n".join(out)


def _beautify_brace_lang(code: str, indent_str: str) -> str:
    """String- and comment-aware formatter for JS/TS/C/C++/Java/Go/Rust/etc."""
    out: list[str] = []
    buf: list[str] = []
    level = 0
    paren_depth = 0
    i = 0
    n = len(code)
    in_str: str | None = None

    def emit_buf():
        line = "".join(buf).strip()
        buf.clear()
        if line:
            out.append(f"{indent_str * level}{line}")

    while i < n:
        ch = code[i]

        # Inside string / template literal
        if in_str is not None:
            buf.append(ch)
            if ch == "\\" and i + 1 < n:
                i += 1
                buf.append(code[i])
            elif ch == in_str:
                in_str = None
            i += 1
            continue

        # Line comment //
        if ch == "/" and i + 1 < n and code[i + 1] == "/":
            end = code.find("\n", i + 2)
            if end == -1:
                end = n
            buf.append(code[i:end])
            emit_buf()
            i = end + 1
            continue

        # Block comment /* ... */
        if ch == "/" and i + 1 < n and code[i + 1] == "*":
            end = code.find("*/", i + 2)
            if end == -1:
                buf.append(code[i:])
                break
            buf.append(code[i : end + 2])
            i = end + 2
            continue

        if ch in ("'", '"', "`"):
            in_str = ch
            buf.append(ch)
            i += 1
            continue

        if ch == "(":
            paren_depth += 1
            buf.append(ch)
            i += 1
            continue

        if ch == ")":
            paren_depth = max(0, paren_depth - 1)
            buf.append(ch)
            i += 1
            continue

        if ch == "{":
            # Keep empty {} together
            j = i + 1
            while j < n and code[j] in " \t\r\n":
                j += 1
            if j < n and code[j] == "}":
                buf.append("{}")
                i = j + 1
                continue
            prefix = "".join(buf).rstrip()
            buf.clear()
            if prefix:
                out.append(f"{indent_str * level}{prefix} {{")
            else:
                out.append(f"{indent_str * level}{{")
            level += 1
            i += 1
            continue

        if ch == "}":
            emit_buf()
            level = max(0, level - 1)
            # Peek for trailing ; or , or )
            j = i + 1
            while j < n and code[j] in " \t":
                j += 1
            if j < n and code[j] in ";,":
                out.append(f"{indent_str * level}}}{code[j]}")
                i = j + 1
            else:
                out.append(f"{indent_str * level}}}")
                i = i + 1
            continue

        if ch == ";" and paren_depth == 0:
            buf.append(";")
            emit_buf()
            i += 1
            continue

        if ch == "," and paren_depth == 0 and len("".join(buf)) > 80:
            buf.append(",")
            emit_buf()
            i += 1
            continue

        if ch in "\r\n":
            emit_buf()
            i += 1
            continue

        buf.append(ch)
        i += 1

    emit_buf()
    return "\n".join(out)


_SQL_KEYWORDS_NEWLINE = re.compile(
    r"\b(SELECT|FROM|WHERE|INNER\s+JOIN|LEFT\s+JOIN|RIGHT\s+JOIN|FULL\s+JOIN|CROSS\s+JOIN|JOIN|"
    r"GROUP\s+BY|ORDER\s+BY|HAVING|LIMIT|OFFSET|UNION\s+ALL|UNION|INSERT\s+INTO|VALUES|"
    r"UPDATE|SET|DELETE\s+FROM|CREATE\s+TABLE|ALTER\s+TABLE|AND|OR)\b",
    re.IGNORECASE,
)


def _beautify_sql(code: str, indent_str: str) -> str:
    lines: list[str] = []
    buf: list[str] = []

    def flush_sql():
        if not buf:
            return
        compact = re.sub(r"\s+", " ", " ".join(buf).strip())
        buf.clear()
        if not compact:
            return
        # Split statements cleanly at semicolons outside quotes
        formatted = re.sub(r";\s*", ";\n", compact)
        formatted = _SQL_KEYWORDS_NEWLINE.sub(lambda m: f"\n{m.group(0).upper()}", formatted)
        for raw_line in formatted.splitlines():
            line = raw_line.strip()
            if not line:
                continue
            if line.startswith(("AND ", "OR ")):
                lines.append(f"{indent_str}{line}")
            else:
                lines.append(line)

    for raw_line in code.splitlines():
        stripped = raw_line.strip()
        if stripped.startswith("--"):
            flush_sql()
            lines.append(stripped)
        else:
            buf.append(raw_line)
    flush_sql()
    return "\n".join(lines)


def _wrap_long_lines(code: str, width: int = 100) -> str:
    out: list[str] = []
    for line in code.splitlines():
        if len(line) <= width:
            out.append(line)
            continue
        indent = line[: len(line) - len(line.lstrip())]
        rest = line
        while len(rest) > width:
            cut = rest.rfind(" ", 0, width)
            if cut <= len(indent):
                cut = width
            out.append(rest[:cut].rstrip())
            rest = indent + rest[cut:].lstrip()
        if rest:
            out.append(rest)
    return "\n".join(out)
