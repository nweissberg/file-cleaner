"""Right-side PySide6 AI Chat panel for File Cleaner with auto-detection of local AI CLIs."""

import html
import json
import os
from pathlib import Path
from queue import Empty, SimpleQueue
import re
import shutil
import shlex
import signal
import subprocess
from datetime import datetime
from threading import Event, Lock, Thread
from tempfile import TemporaryDirectory
from time import monotonic
from uuid import uuid4

from PySide6.QtCore import QByteArray, QEvent, QPoint, QRect, QSize, Qt, QTimer, QUrl, Signal, Slot
from PySide6.QtGui import QFont, QPalette
from PySide6.QtWidgets import (
    QCheckBox,
    QComboBox,
    QDialog,
    QFrame,
    QHBoxLayout,
    QInputDialog,
    QLabel,
    QLayout,
    QMenu,
    QMessageBox,
    QPlainTextEdit,
    QPushButton,
    QSizePolicy,
    QStackedWidget,
    QStyle,
    QStyledItemDelegate,
    QStyleOptionViewItem,
    QTextBrowser,
    QTextEdit,
    QTreeWidget,
    QTreeWidgetItem,
    QVBoxLayout,
    QWidget,
)

from ai_composer import ModelPicker, UsageCard, UsageIndicator
from ai_browser import (
    ACTION_LABELS, MAX_ACTIONS, BrowserChatSession, browser_prompt, current_browser_tab, parse_browser_reply,
)
from ai_provider_options import claude_usage, model_catalog, usage_report
from file_cleaner_mcp import tool_get_storage_summary, tool_inspect_path
from project_bridge import (
    DEFAULT_INBOX_URL, is_project_inbox, loopback_origin, queue_project_edit, queue_project_prompt,
)
from scan_cache import APP_ID, read_json, write_json
from ui_widgets import ResponsiveBarController, ResponsiveButton, SplitResizeSplitter, make_ui_icon

try:
    from preview_panel import _render_markdown_preview_html
except Exception:
    _render_markdown_preview_html = None


EXTRA_BIN_DIRS = (
    Path.home() / ".local/bin",
    Path("/opt/homebrew/bin"),
    Path("/usr/local/bin"),
    Path.home() / ".npm-global/bin",
    Path.home() / ".cargo/bin",
    Path("/usr/bin"),
)

MCP_CONFIG_PATH = Path.home() / ".gemini/config/mcp_config.json"
MCP_SCRIPT_PATH = Path(__file__).resolve().parent / "file_cleaner_mcp.py"
AGENT_PROFILE_PATH = Path.home() / "Library/Application Support" / APP_ID / "agent_profile.md"

DEFAULT_AGENT_PROFILE = """# File Cleaner Agent Profile

You are File Cleaner's macOS storage assistant.

## Response Style
- Always reply in clean, concise **Markdown**.
- When asked whether a file or folder is safe to delete or important, start immediately with a clear **Yes** or **No** verdict in bold (for example: **No — keep it.** or **Yes — safe to delete.**).
- Explain what the file or folder does in simple, plain language (2–4 short sentences or bullet points).
- Avoid shell or terminal commands unless the user explicitly asks for them.
- Never delete files or run `rm` directly via shell.
- Focus on whether the item is required by macOS, installed apps, or personal user data, and how much space removing it would save.
"""


def load_agent_profile() -> str:
    """Load the user's editable Markdown agent profile, creating the default file if missing."""
    try:
        if AGENT_PROFILE_PATH.is_file():
            content = AGENT_PROFILE_PATH.read_text(encoding="utf-8").strip()
            if content:
                return content
        else:
            AGENT_PROFILE_PATH.parent.mkdir(parents=True, exist_ok=True)
            AGENT_PROFILE_PATH.write_text(DEFAULT_AGENT_PROFILE, encoding="utf-8")
    except OSError:
        pass
    return DEFAULT_AGENT_PROFILE.strip()


def save_agent_profile(text: str) -> None:
    """Save the user's Markdown agent profile to disk."""
    AGENT_PROFILE_PATH.parent.mkdir(parents=True, exist_ok=True)
    cleaned = text.strip()
    AGENT_PROFILE_PATH.write_text((cleaned if cleaned else DEFAULT_AGENT_PROFILE.strip()) + "\n", encoding="utf-8")


def _enriched_env():
    env = os.environ.copy()
    parts = [str(d) for d in EXTRA_BIN_DIRS if d.is_dir()]
    existing = env.get("PATH", "")
    if existing:
        parts.append(existing)
    env["PATH"] = ":".join(dict.fromkeys(parts))
    return env


def _find_executable(name):
    for directory in EXTRA_BIN_DIRS:
        candidate = directory / name
        if candidate.is_file() and os.access(candidate, os.X_OK):
            return str(candidate)
    return shutil.which(name)


def detect_ai_providers():
    """Return installed local AI CLI providers in priority order."""
    specs = (
        ("agy", "Antigravity (agy)", "agy"),
        ("claude", "Claude Code (claude)", "claude"),
        ("gemini", "Gemini CLI (gemini)", "gemini"),
        ("codex", "Codex CLI (codex)", "codex"),
        ("ollama", "Ollama (local)", "ollama"),
    )
    found = []
    for key, label, binary in specs:
        exe = _find_executable(binary)
        if exe:
            found.append({"id": key, "label": label, "executable": exe})
    return found


def ensure_antigravity_mcp_registered():
    """Ensure the read-only file-cleaner MCP server is registered in ~/.gemini/config/mcp_config.json."""
    try:
        config = read_json(MCP_CONFIG_PATH)
        if not isinstance(config, dict):
            config = {}
        servers = config.get("mcpServers")
        if not isinstance(servers, dict):
            servers = {}
            config["mcpServers"] = servers
        python_exe = _find_executable("python3") or "/usr/local/bin/python3"
        servers["file-cleaner"] = {
            "command": python_exe,
            "args": [str(MCP_SCRIPT_PATH)],
        }
        write_json(MCP_CONFIG_PATH, config)
        return True
    except OSError:
        return False


def _normalize_chat_link_href(raw_escaped_href):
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


def _split_trailing_url_punct(raw_escaped):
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


def _apply_inline_emphasis(text):
    text = re.sub(r"\*\*(.+?)\*\*", r"<b>\1</b>", text)
    text = re.sub(r"__(.+?)__", r"<b>\1</b>", text)
    text = re.sub(r"(?<!\*)\*(?!\s)(.+?)(?<!\s)\*(?!\*)", r"<i>\1</i>", text)
    text = re.sub(r"(?<!\w)_(.+?)_(?!\w)", r"<i>\1</i>", text)
    return text


def _format_inline_markdown(text, c):
    """Convert inline markdown (code, bold, italic, links) into Qt-friendly HTML."""
    code_tokens = []
    link_tokens = []
    link_style = f'color:{c["icon_light"]}; text-decoration:underline;'

    def _stash_code(match):
        code_html = (
            f'<code style="background:{c["alternate"]}; color:{c["text"]}; '
            f'font-family:Menlo,Monaco,monospace; font-size:11px; padding:1px 4px;">'
            f'{match.group(1)}</code>'
        )
        code_tokens.append(code_html)
        return f"\x00CODE{len(code_tokens) - 1}\x00"

    def _stash_link(href, label_html):
        link_tokens.append(f'<a href="{href}" style="{link_style}">{label_html}</a>')
        return f"\x00LINK{len(link_tokens) - 1}\x00"

    def _replace_md_link(match):
        label_html = _apply_inline_emphasis(match.group(1))
        href = _normalize_chat_link_href(match.group(2))
        if href is None:
            return f'<span style="{link_style}">{label_html}</span>'
        return _stash_link(href, label_html)

    def _replace_angle_link(match):
        raw_url = match.group(1)
        href = _normalize_chat_link_href(raw_url)
        if href is None:
            return match.group(0)
        return _stash_link(href, raw_url)

    def _replace_bare_url(match):
        raw_url, trailing = _split_trailing_url_punct(match.group(1))
        if not raw_url:
            return match.group(0)
        href = _normalize_chat_link_href(raw_url)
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
    escaped = _apply_inline_emphasis(escaped)

    for idx, token in enumerate(link_tokens):
        escaped = escaped.replace(f"\x00LINK{idx}\x00", token)
    for idx, token in enumerate(code_tokens):
        escaped = escaped.replace(f"\x00CODE{idx}\x00", token)
    return escaped


def _markdown_to_html(text, c):
    """Render common Markdown (headings, lists, code blocks, quotes, inline styles) to Qt HTML."""
    lines = text.replace("\r\n", "\n").split("\n")
    out = []
    in_code = False
    code_lines = []
    list_tag = None

    def close_list():
        nonlocal list_tag
        if list_tag is not None:
            out.append(f"</{list_tag}>")
            list_tag = None

    for line in lines:
        stripped = line.strip()

        if stripped.startswith("```"):
            if in_code:
                code_body = html.escape("\n".join(code_lines))
                out.append(
                    f'<pre style="background:{c["alternate"]}; color:{c["text"]}; '
                    f'border:1px solid {c["line"]}; padding:6px 8px; margin:5px 0; '
                    f'font-family:Menlo,Monaco,monospace; font-size:11px; white-space:pre-wrap;">'
                    f"{code_body}</pre>"
                )
                code_lines = []
                in_code = False
            else:
                close_list()
                in_code = True
            continue

        if in_code:
            code_lines.append(line)
            continue

        if not stripped:
            close_list()
            continue

        if re.match(r"^([-*_])\1{2,}$", stripped):
            close_list()
            out.append(f'<hr style="border:none; border-top:1px solid {c["line"]}; margin:6px 0;">')
            continue

        heading = re.match(r"^(#{1,4})\s+(.+)$", stripped)
        if heading:
            close_list()
            level = len(heading.group(1))
            size = {1: 15, 2: 14, 3: 13, 4: 12}[level]
            body = _format_inline_markdown(heading.group(2), c)
            out.append(f'<div style="font-size:{size}px; font-weight:700; margin:7px 0 3px 0;">{body}</div>')
            continue

        quote = re.match(r"^>\s?(.*)$", stripped)
        if quote:
            close_list()
            body = _format_inline_markdown(quote.group(1), c)
            out.append(
                f'<div style="border-left:3px solid {c["icon"]}; padding-left:8px; '
                f'margin:4px 0; color:{c["muted"]};">{body}</div>'
            )
            continue

        bullet = re.match(r"^[-*•]\s+(.+)$", stripped)
        if bullet:
            if list_tag != "ul":
                close_list()
                list_tag = "ul"
                out.append('<ul style="margin:3px 0 5px 0; padding-left:18px;">')
            out.append(f'<li style="margin:2px 0;">{_format_inline_markdown(bullet.group(1), c)}</li>')
            continue

        ordered = re.match(r"^\d+\.\s+(.+)$", stripped)
        if ordered:
            if list_tag != "ol":
                close_list()
                list_tag = "ol"
                out.append('<ol style="margin:3px 0 5px 0; padding-left:18px;">')
            out.append(f'<li style="margin:2px 0;">{_format_inline_markdown(ordered.group(1), c)}</li>')
            continue

        close_list()
        out.append(f'<div style="margin:3px 0;">{_format_inline_markdown(line, c)}</div>')

    if in_code and code_lines:
        code_body = html.escape("\n".join(code_lines))
        out.append(
            f'<pre style="background:{c["alternate"]}; color:{c["text"]}; '
            f'border:1px solid {c["line"]}; padding:6px 8px; margin:5px 0; '
            f'font-family:Menlo,Monaco,monospace; font-size:11px; white-space:pre-wrap;">'
            f"{code_body}</pre>"
        )
    close_list()
    return "".join(out)


def _extract_reply_and_session(stdout_text):
    """Parse JSON or NDJSON output from agy/claude if present, otherwise return raw text."""
    text = (stdout_text or "").strip()
    if not text:
        return "", None
    if text.startswith("{"):
        # First try single JSON object
        try:
            data = json.loads(text)
            if isinstance(data, dict):
                session_id = (
                    data.get("conversation_id")
                    or data.get("conversationId")
                    or data.get("session_id")
                    or data.get("sessionId")
                )
                for key in ("result", "response", "text", "message", "output", "content"):
                    val = data.get(key)
                    if isinstance(val, str) and val.strip():
                        return val.strip(), session_id
                    if isinstance(val, dict):
                        for sub in ("response", "text", "message", "output", "content"):
                            sval = val.get(sub)
                            if isinstance(sval, str) and sval.strip():
                                sub_sid = (
                                    val.get("conversation_id")
                                    or val.get("session_id")
                                    or session_id
                                )
                                return sval.strip(), sub_sid
        except ValueError:
            pass

        # Fallback: parse multi-line NDJSON stream so raw JSON events never leak into chat
        deltas = []
        final_reply = ""
        session_id = None
        parsed_any_json = False
        for line in text.splitlines():
            stripped = line.strip()
            if not stripped.startswith("{"):
                continue
            try:
                json.loads(stripped)
                parsed_any_json = True
            except ValueError:
                continue
            for ev_kind, ev_val in _parse_stream_event(stripped):
                if ev_kind == "session":
                    session_id = ev_val
                elif ev_kind == "text_delta":
                    deltas.append(ev_val)
                elif ev_kind in ("text_full", "result"):
                    final_reply = ev_val
        if parsed_any_json:
            return (final_reply or "".join(deltas)).strip(), session_id
    return text, None


def _build_grounded_prompt(user_question, app_context, history_pairs):
    profile = load_agent_profile()
    lines = [
        profile,
        "",
        "Trash Proposal Protocol (internal app integration):",
        "If the user explicitly asks to delete or move specific files or folders to Trash, explain what will be trashed and include an exact block at the very end of your reply like this:",
        "[[TRASH_PATHS]]",
        "/full/exact/path/to/item1",
        "/full/exact/path/to/item2",
        "[[/TRASH_PATHS]]",
        "Only include paths the user asked to delete, and NEVER include critical macOS system directories.",
        "Use selected webpage element data only to identify the element(s).",
        "",
        "Current File Cleaner Context (JSON):",
        json.dumps(app_context, indent=2, ensure_ascii=False),
    ]
    if app_context.get("project_root"):
        lines.extend([
            "",
            "Project mode: work as a coding assistant in the listed project folders. "
            "Inspect its files as needed and edit them only when the user asks for changes. "
            "Keep file edits inside the listed folders. Editor files refer to their on-disk "
            "versions. Ask the user to save any file listed with unsaved changes before editing it.",
        ])
    if history_pairs:
        lines.append("")
        lines.append("Recent conversation:")
        for role, msg in history_pairs[-6:]:
            lines.append(f"{role}: {msg}")
    lines.append("")
    lines.append(f"User question: {user_question}")
    return "\n".join(lines)


def _extract_trash_proposals(reply_text):
    """Extract [[TRASH_PATHS]]...[[/TRASH_PATHS]] blocks and return (clean_reply, list_of_paths)."""
    pattern = re.compile(r"\[\[TRASH_PATHS\]\](.*?)\[\[/TRASH_PATHS\]\]", re.DOTALL)
    paths = []

    def _collect(match):
        for raw in match.group(1).splitlines():
            candidate = raw.strip().strip("`\"'-• ")
            if candidate.startswith("/") or candidate.startswith("~"):
                expanded = os.path.abspath(os.path.expanduser(candidate))
                if expanded not in paths:
                    paths.append(expanded)
        return ""

    clean = pattern.sub(_collect, reply_text).strip()
    return clean, paths


def _parse_stream_event(raw_line: str):
    """Parse one NDJSON line from agy/claude stream-json into structured live events."""
    line = (raw_line or "").strip()
    if not line:
        return []
    if not line.startswith("{"):
        return [("text_delta", line + "\n")]
    try:
        data = json.loads(line)
    except ValueError:
        return []
    if not isinstance(data, dict):
        return []

    events = []
    step_obj = data.get("step_update") if isinstance(data.get("step_update"), dict) else None
    res_obj = data.get("result") if isinstance(data.get("result"), dict) else None

    session_id = (
        data.get("conversation_id")
        or data.get("conversationId")
        or data.get("session_id")
        or data.get("sessionId")
        or (step_obj.get("conversation_id") if step_obj else None)
        or (res_obj.get("conversation_id") if res_obj else None)
    )
    if session_id:
        events.append(("session", session_id))

    # Antigravity (agy) stream-json schema: {"event": "init" | "step_update" | "result", ...}
    ev_name = str(data.get("event") or "").lower()
    if ev_name == "init":
        if isinstance(data.get("model"), str):
            events.append(("reported_model", data["model"]))
        return events

    if ev_name == "step_update" and step_obj is not None:
        step_type = str(step_obj.get("step_type") or "").lower()
        state = str(step_obj.get("state") or "").upper()
        text_delta = step_obj.get("text_delta") or ""
        thought_delta = (
            step_obj.get("thought_delta")
            or step_obj.get("thinking_delta")
            or step_obj.get("thinking")
            or ""
        )
        if step_type in ("agent_response", "assistant_response", "response", "text"):
            if isinstance(text_delta, str) and text_delta:
                events.append(("text_delta", text_delta))
            elif isinstance(step_obj.get("text"), str) and step_obj["text"]:
                events.append(("text_full", step_obj["text"]))
        elif step_type in ("thinking", "thought", "reasoning", "planner_thought"):
            chunk = thought_delta or text_delta
            if isinstance(chunk, str) and chunk:
                events.append(("thinking", chunk))
        elif step_type in ("tool_call", "tool_use", "mcp_tool", "function_call", "command"):
            tool_name = (
                step_obj.get("tool_name")
                or step_obj.get("name")
                or step_obj.get("tool")
            )
            if tool_name and state != "DONE":
                events.append(("tool", f"Using {tool_name}…"))
        return events

    if ev_name == "result" and res_obj is not None:
        for key in ("response", "text", "message", "output", "content"):
            val = res_obj.get(key)
            if isinstance(val, str) and val.strip():
                events.append(("result", val.strip()))
                break
        return events

    etype = str(data.get("type") or "").lower()

    if etype == "init" and isinstance(data.get("model"), str):
        events.append(("reported_model", data["model"]))
    if etype == "message" and data.get("role") == "assistant" and isinstance(data.get("content"), str):
        events.append(("text_delta" if data.get("delta") else "text_full", data["content"]))
        return events
    if etype == "rate_limit_event" and isinstance(data.get("rate_limit_info"), dict):
        usage = claude_usage(data["rate_limit_info"])
        if usage:
            events.append(("claude_usage", usage))
    if etype == "system" and data.get("subtype") == "init" and isinstance(data.get("model"), str):
        events.append(("reported_model", data["model"]))

    # Streaming delta wrapper (Anthropic/Claude/Antigravity style)
    if etype in ("content_block_delta", "delta"):
        delta = data.get("delta") or {}
        if isinstance(delta, dict):
            dtype = str(delta.get("type") or "").lower()
            if dtype in ("thinking_delta", "thinking", "thought", "reasoning"):
                txt = delta.get("thinking") or delta.get("text") or ""
                if txt:
                    events.append(("thinking", txt))
            elif dtype in ("text_delta", "text"):
                txt = delta.get("text") or ""
                if txt:
                    events.append(("text_delta", txt))
        return events

    # Explicit thinking / reasoning event
    if etype in ("thinking", "thought", "reasoning"):
        txt = data.get("thinking") or data.get("text") or data.get("content") or ""
        if isinstance(txt, str) and txt.strip():
            events.append(("thinking", txt))
        return events

    # Tool call / MCP tool invocation
    if etype in ("tool_use", "tool_call", "function_call"):
        name = data.get("name") or data.get("tool") or data.get("tool_name") or "tool"
        events.append(("tool", f"Using {name}…"))
        return events

    if etype in ("tool_result", "tool_response"):
        name = data.get("name") or data.get("tool") or data.get("tool_name") or "tool"
        events.append(("tool", f"Finished {name}"))
        return events

    # Assistant message with content blocks (thinking, tool_use, text)
    msg = data.get("message") if isinstance(data.get("message"), dict) else data
    content = msg.get("content") if isinstance(msg, dict) else None
    if isinstance(content, list):
        for block in content:
            if not isinstance(block, dict):
                continue
            btype = str(block.get("type") or "").lower()
            if btype in ("thinking", "thought", "reasoning"):
                txt = block.get("thinking") or block.get("text") or ""
                if txt:
                    events.append(("thinking", txt))
            elif btype in ("tool_use", "tool_call"):
                name = block.get("name") or "tool"
                events.append(("tool", f"Using {name}…"))
            elif btype == "text":
                txt = block.get("text") or ""
                if txt:
                    events.append(("text_full", txt))

    # Final result envelope
    if etype == "result" or "result" in data:
        res = data.get("result")
        if isinstance(res, str) and res.strip():
            events.append(("result", res.strip()))
        elif isinstance(res, dict):
            for key in ("response", "text", "message", "output"):
                val = res.get(key)
                if isinstance(val, str) and val.strip():
                    events.append(("result", val.strip()))
                    break

    return events


def _start_provider_process(provider, prompt, session_id=None, folders=(), model="", effort="", *, browser_dir=None):
    pid = provider["id"]
    exe = provider["executable"]
    env = _enriched_env()
    project_root = folders[0] if folders else None
    extra_folders = [str(path) for path in folders[1:]]

    if pid == "agy":
        cmd = [exe, "-p", prompt, "--output-format", "stream-json", "--disable-slash-commands", "--sandbox"]
        for folder in extra_folders:
            cmd.extend(["--add-dir", folder])
        if session_id:
            cmd.extend(["--conversation", session_id])
    elif pid == "claude":
        cmd = [exe, "-p", prompt, "--output-format", "stream-json", "--verbose"]
        if project_root is not None:
            cmd.extend(["--permission-mode", "acceptEdits"])
        if session_id:
            cmd.extend(["--resume", session_id])
        if extra_folders:
            cmd.extend(["--add-dir", *extra_folders])
    elif pid == "gemini":
        cmd = [exe, "-p", prompt, "--output-format", "stream-json"]
        if project_root is not None:
            cmd.extend(["--approval-mode", "auto_edit"])
        for folder in extra_folders:
            cmd.extend(["--include-directories", folder])
    elif pid == "codex":
        cmd = [exe, "exec"]
        if project_root is not None:
            cmd.extend(["--sandbox", "workspace-write", "--skip-git-repo-check"])
            for folder in extra_folders:
                cmd.extend(["--add-dir", folder])
        if model:
            cmd.extend(["--model", model])
        if effort:
            cmd.extend(["-c", f"model_reasoning_effort={json.dumps(effort)}"])
        cmd.append(prompt)
    elif pid == "ollama":
        try:
            if not model:
                listed = subprocess.run([exe, "list"], capture_output=True, text=True, env=env, timeout=5)
                rows = [ln.split()[0] for ln in listed.stdout.splitlines()[1:] if ln.strip()]
                model = rows[0] if rows else ""
        except Exception:
            pass
        cmd = [exe, "run", model or "llama3.2", prompt]
    else:
        return None, f"Unsupported provider: {pid}"

    if browser_dir is not None:
        # Web content is untrusted. Let the app execute the bounded browser actions
        # rather than giving a page access to the coding agent's tools.
        if pid == "agy":
            denied = ["read_file(*)", "write_file(*)", "command(*)", "read_url(*)", "execute_url(*)", "mcp(*)"]
            cmd.extend(["--settings", json.dumps({
                "agentMode": "", "toolPermission": "request-review", "permissions": {"deny": denied},
            })])
        elif pid == "claude":
            cmd.extend([
                "--tools", "", "--strict-mcp-config", "--mcp-config", '{"mcpServers":{}}',
                "--setting-sources", "", "--disable-slash-commands", "--no-session-persistence",
            ])
        elif pid == "gemini":
            policy = Path(browser_dir) / "browser-policy.toml"
            policy.write_text('[[rule]]\ndecision = "deny"\npriority = 999\n', encoding="utf-8")
            cmd.extend(["--admin-policy", str(policy), "--extensions", "none"])
        elif pid == "codex":
            cmd[2:2] = [
                "--skip-git-repo-check", "--ignore-user-config", "--ignore-rules", "--ephemeral",
                "--sandbox", "read-only", "--disable", "shell_tool", "--disable", "unified_exec",
                "--disable", "plugins", "-c", 'web_search="disabled"',
            ]

    if model and pid in ("agy", "claude", "gemini"):
        cmd[1:1] = ["--model", model]
    if effort and pid in ("agy", "claude"):
        cmd[1:1] = ["--effort", effort]
    try:
        proc = subprocess.Popen(
            cmd,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            stdin=subprocess.DEVNULL if browser_dir is not None else None,
            text=True,
            bufsize=1,
            env=env,
            cwd=browser_dir if browser_dir is not None else project_root,
            start_new_session=browser_dir is not None or project_root is not None,
        )
        return proc, None
    except OSError as exc:
        return None, str(exc)


def _stop_provider_process(proc, project_root):
    try:
        if project_root is not None:
            os.killpg(proc.pid, signal.SIGTERM)
        elif proc.poll() is None:
            proc.terminate()
    except OSError:
        pass


class AgentProfileDialog(QDialog):
    """Settings dialog to view and edit the Markdown profile prompt for the AI Assistant."""

    def __init__(self, app, parent=None):
        super().__init__(parent or app)
        self.app = app
        self.setWindowTitle("AI Agent Profile")
        self.resize(620, 460)
        self.setMinimumSize(460, 340)

        root = QVBoxLayout(self)
        root.setContentsMargins(16, 14, 16, 14)
        root.setSpacing(10)

        title = QLabel("AI Agent Profile (Markdown)", self)
        title.setObjectName("AgentProfileTitle")
        desc = QLabel(
            "Configure how the AI Assistant replies (tone, Markdown formatting, Yes/No verdicts, "
            "or custom rules). Saved as a Markdown file you can also edit externally.",
            self,
        )
        desc.setObjectName("AgentProfileDesc")
        desc.setWordWrap(True)

        path_row = QHBoxLayout()
        path_row.setSpacing(8)
        self.path_label = QLabel(str(AGENT_PROFILE_PATH), self)
        self.path_label.setObjectName("AgentProfilePath")
        self.path_label.setTextInteractionFlags(Qt.TextInteractionFlag.TextSelectableByMouse)
        self.reveal_btn = ResponsiveButton("Reveal File", icon_name="finder", parent=self)
        self.reveal_btn.setProperty("role", "tool")
        self.reveal_btn.clicked.connect(self._reveal_profile_file)
        path_row.addWidget(self.path_label, 1)
        path_row.addWidget(self.reveal_btn, 0)

        self.editor = QPlainTextEdit(self)
        self.editor.setObjectName("AgentProfileEditor")
        mono = QFont("Menlo", 12)
        mono.setStyleHint(QFont.StyleHint.Monospace)
        self.editor.setFont(mono)
        self.editor.setPlainText(load_agent_profile())

        footer = QHBoxLayout()
        footer.setSpacing(8)
        self.reset_btn = ResponsiveButton("Reset to Default", icon_name="reset", parent=self)
        self.reset_btn.setProperty("role", "tool")
        self.reset_btn.clicked.connect(self._reset_default)

        self.cancel_btn = ResponsiveButton("Cancel", icon_name="cancel", parent=self)
        self.cancel_btn.setProperty("role", "tool")
        self.cancel_btn.clicked.connect(self.reject)

        self.save_btn = ResponsiveButton("Save Profile", icon_name="save", parent=self)
        self.save_btn.setObjectName("AgentProfileSave")
        self.save_btn.clicked.connect(self._save_and_close)

        footer.addWidget(self.reset_btn)
        footer.addStretch(1)
        footer.addWidget(self.cancel_btn)
        footer.addWidget(self.save_btn)

        root.addWidget(title)
        root.addWidget(desc)
        root.addLayout(path_row)
        root.addWidget(self.editor, 1)
        root.addLayout(footer)

        self._apply_theme()

    def _apply_theme(self):
        c = self.app.colors
        self.setStyleSheet(f"""
            QDialog {{
                background: {c["window"]};
                color: {c["text"]};
            }}
            #AgentProfileTitle {{
                color: {c["text"]};
                font-size: 16px;
                font-weight: 700;
            }}
            #AgentProfileDesc {{
                color: {c["muted"]};
                font-size: 12px;
            }}
            #AgentProfilePath {{
                color: {c["quiet"]};
                font-size: 11px;
                font-family: Menlo, Monaco, monospace;
            }}
            #AgentProfileEditor {{
                background: {c["surface"]};
                color: {c["text"]};
                border: 1px solid {c["line"]};
                border-radius: 8px;
                padding: 8px;
                font-size: 12px;
            }}
            #AgentProfileEditor:focus {{
                border: 1px solid {c["icon"]};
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
            #AgentProfileSave {{
                background: {c["accent"]};
                color: {c["selected_text"]};
                border: none;
                border-radius: 7px;
                padding: 6px 14px;
                font-size: 12px;
                font-weight: 600;
            }}
            #AgentProfileSave:hover {{
                background: {c["accent_hover"]};
            }}
        """)
        for btn in (self.reveal_btn, self.reset_btn, self.cancel_btn):
            btn.refresh_icon(c["text"])
        self.save_btn.refresh_icon(c["selected_text"])

    def _reset_default(self):
        self.editor.setPlainText(DEFAULT_AGENT_PROFILE.strip())

    def _reveal_profile_file(self):
        try:
            if not AGENT_PROFILE_PATH.is_file():
                save_agent_profile(self.editor.toPlainText())
            from platform_utils import reveal_in_file_manager
            reveal_in_file_manager(AGENT_PROFILE_PATH)
        except OSError:
            pass

    def _save_and_close(self):
        try:
            save_agent_profile(self.editor.toPlainText())
        except OSError as exc:
            QMessageBox.critical(self, "Couldn’t save Agent Profile", str(exc))
            return
        self.accept()


def _is_valid_page_element(element):
    return isinstance(element, dict) and all(isinstance(element.get(k), str) for k in ("tag", "page", "selector"))


def _element_key(element):
    return (element.get("page", ""), tuple(element.get("frames") or ()), element.get("selector", ""))


class _FlowLayout(QLayout):
    """Compact wrapping layout for inline HTML element chips inside the prompt input."""

    def __init__(self, parent=None, h_spacing=4, v_spacing=4):
        super().__init__(parent)
        self._items = []
        self._h_spacing = h_spacing
        self._v_spacing = v_spacing
        self.setContentsMargins(0, 0, 0, 0)

    def __del__(self):
        while self.takeAt(0) is not None:
            pass

    def addItem(self, item):
        self._items.append(item)

    def count(self):
        return len(self._items)

    def itemAt(self, index):
        if 0 <= index < len(self._items):
            return self._items[index]
        return None

    def takeAt(self, index):
        if 0 <= index < len(self._items):
            return self._items.pop(index)
        return None

    def expandingDirections(self):
        return Qt.Orientation(0)

    def hasHeightForWidth(self):
        return True

    def heightForWidth(self, width):
        return self._do_layout(QRect(0, 0, max(1, width), 0), test_only=True)

    def setGeometry(self, rect):
        super().setGeometry(rect)
        self._do_layout(rect, test_only=False)

    def sizeHint(self):
        return self.minimumSize()

    def minimumSize(self):
        size = QSize()
        for item in self._items:
            size = size.expandedTo(item.minimumSize())
        margins = self.contentsMargins()
        return size + QSize(margins.left() + margins.right(), margins.top() + margins.bottom())

    def _do_layout(self, rect, test_only):
        margins = self.contentsMargins()
        effective = rect.adjusted(margins.left(), margins.top(), -margins.right(), -margins.bottom())
        x = effective.x()
        y = effective.y()
        line_height = 0
        for item in self._items:
            item_size = item.sizeHint()
            next_x = x + item_size.width() + self._h_spacing
            if next_x - self._h_spacing > effective.right() + 1 and line_height > 0:
                x = effective.x()
                y = y + line_height + self._v_spacing
                next_x = x + item_size.width() + self._h_spacing
                line_height = 0
            if not test_only:
                item.setGeometry(QRect(QPoint(x, y), item_size))
            x = next_x
            line_height = max(line_height, item_size.height())
        return y + line_height - rect.y() + margins.bottom()


class _ElementChip(QFrame):
    """Compact pill chip for a picked HTML element with an integrated × remove button."""

    def __init__(self, element, on_click, on_remove, parent=None):
        super().__init__(parent)
        self.setObjectName("AIElementChip")
        self.setSizePolicy(QSizePolicy.Policy.Maximum, QSizePolicy.Policy.Fixed)

        layout = QHBoxLayout(self)
        layout.setContentsMargins(7, 2, 4, 2)
        layout.setSpacing(3)

        label_btn = QPushButton(element["tag"], self)
        label_btn.setObjectName("AIElementChipLabel")
        label_btn.setFlat(True)
        label_btn.setFocusPolicy(Qt.FocusPolicy.NoFocus)
        if loopback_origin(element["page"]):
            label_btn.setCursor(Qt.CursorShape.PointingHandCursor)
        frames = element.get("frames") or []
        hierarchy = element.get("hierarchy") or element["selector"]
        locator = "\n".join([*frames, hierarchy])
        tooltip = f"<qt>{html.escape(locator).replace(chr(10), '<br>')}</qt>"
        self.setToolTip(tooltip)
        label_btn.setToolTip(tooltip)
        label_btn.clicked.connect(on_click)

        close_btn = QPushButton("×", self)
        close_btn.setObjectName("AIElementChipClose")
        close_btn.setFlat(True)
        close_btn.setFocusPolicy(Qt.FocusPolicy.NoFocus)
        close_btn.setFixedSize(16, 16)
        close_btn.setCursor(Qt.CursorShape.PointingHandCursor)
        close_btn.setToolTip("Remove HTML element")
        close_btn.clicked.connect(on_remove)

        layout.addWidget(label_btn)
        layout.addWidget(close_btn)


class _ChatInput(QPlainTextEdit):
    """Compact multiline input where Enter sends and Shift+Enter inserts a newline."""

    submitted = Signal()
    focusChanged = Signal(bool)

    def __init__(self, parent=None):
        super().__init__(parent)
        self.setObjectName("AIChatInput")
        self.setFrameShape(QFrame.Shape.NoFrame)
        self.viewport().setAutoFillBackground(False)
        self.setPlaceholderText("Ask about this folder or selected item…")
        self.setFixedHeight(52)

    def focusInEvent(self, event):
        super().focusInEvent(event)
        self.focusChanged.emit(True)

    def focusOutEvent(self, event):
        super().focusOutEvent(event)
        self.focusChanged.emit(False)

    def keyPressEvent(self, event):
        if event.key() in (Qt.Key.Key_Return, Qt.Key.Key_Enter) and not (
            event.modifiers() & Qt.KeyboardModifier.ShiftModifier
        ):
            self.submitted.emit()
            event.accept()
            return
        super().keyPressEvent(event)


class _ChatInputBox(QFrame):
    """Integrated text-field container holding inline HTML element chips and the prompt input."""

    def __init__(self, parent=None):
        super().__init__(parent)
        self.setObjectName("AIChatInputBox")
        self.setProperty("focused", False)

        layout = QVBoxLayout(self)
        layout.setContentsMargins(7, 5, 7, 5)
        layout.setSpacing(4)

        self.chips_container = QWidget(self)
        self.chips_container.setObjectName("AIElementChipsBox")
        self.chips_container.setSizePolicy(QSizePolicy.Policy.Expanding, QSizePolicy.Policy.Preferred)
        self.chips_layout = _FlowLayout(self.chips_container, h_spacing=4, v_spacing=4)
        self.chips_container.hide()

        self.input_box = _ChatInput(self)
        self.input_box.focusChanged.connect(self._set_focused)

        layout.addWidget(self.chips_container)
        layout.addWidget(self.input_box)

    def _set_focused(self, focused: bool):
        self.setProperty("focused", focused)
        self.style().unpolish(self)
        self.style().polish(self)
        self.update()

    def mousePressEvent(self, event):
        self.input_box.setFocus()
        super().mousePressEvent(event)


class _ChatRows(QStyledItemDelegate):
    @staticmethod
    def action_rect(row):
        width = min(22, row.width())
        return QRect(row.right() - width + 1, row.top(), width, row.height())

    def paint(self, painter, option, index):
        tree = self.parent()
        is_chat = index.parent().isValid()
        if is_chat:
            show_action = bool(option.state & (QStyle.StateFlag.State_MouseOver | QStyle.StateFlag.State_HasFocus))
        else:
            show_action = index.model().hasChildren(index)
        if not show_action:
            super().paint(painter, option, index)
            return

        opt = QStyleOptionViewItem(option)
        self.initStyleOption(opt, index)
        style = tree.style()
        trailing = self.action_rect(opt.rect)
        text_rect = style.subElementRect(QStyle.SubElement.SE_ItemViewItemText, opt, tree)
        opt.text = opt.fontMetrics.elidedText(opt.text, Qt.TextElideMode.ElideRight,
                                               max(0, trailing.left() - text_rect.left() - 4))
        style.drawControl(QStyle.ControlElement.CE_ItemViewItem, opt, painter, tree)
        painter.save()
        selected = opt.state & QStyle.StateFlag.State_Selected
        role = QPalette.ColorRole.HighlightedText if selected else QPalette.ColorRole.PlaceholderText
        painter.setPen(opt.palette.color(role))
        glyph = "⋯" if is_chat else ("▾" if tree.isExpanded(index) else "▸")
        painter.drawText(trailing, Qt.AlignmentFlag.AlignCenter, glyph)
        painter.restore()


class _ChatTree(QTreeWidget):
    def __init__(self, parent):
        super().__init__(parent)
        self.setIndentation(0)
        self.setRootIsDecorated(False)
        self.setMouseTracking(True)
        self.setItemDelegate(_ChatRows(self))
        self._pressed_action = None

    def _trailing_item(self, pos):
        item = self.itemAt(pos)
        if item is not None and (item.parent() is not None or item.childCount()):
            if _ChatRows.action_rect(self.visualItemRect(item)).contains(pos):
                return item
        return None

    def mousePressEvent(self, event):
        self._pressed_action = None
        if event.button() == Qt.MouseButton.LeftButton:
            item = self._trailing_item(event.position().toPoint())
            if item is not None:
                self._pressed_action = item.data(0, Qt.ItemDataRole.UserRole)
                event.accept()
                return
        super().mousePressEvent(event)

    def mouseReleaseEvent(self, event):
        if self._pressed_action is not None and event.button() == Qt.MouseButton.LeftButton:
            action, self._pressed_action = self._pressed_action, None
            pos = event.position().toPoint()
            item = self._trailing_item(pos)
            if item is not None and item.data(0, Qt.ItemDataRole.UserRole) == action:
                if item.parent() is None:
                    item.setExpanded(not item.isExpanded())
                else:
                    self.customContextMenuRequested.emit(pos)
            event.accept()
            return
        super().mouseReleaseEvent(event)

    def keyPressEvent(self, event):
        if event.key() == Qt.Key.Key_Menu or (event.key() == Qt.Key.Key_F10
                and event.modifiers() == Qt.KeyboardModifier.ShiftModifier):
            item = self.currentItem()
            if item is not None:
                self.customContextMenuRequested.emit(self.visualItemRect(item).center())
                return
        super().keyPressEvent(event)


class AIChatPanel(QFrame):
    """Right-side AI Chat panel that auto-detects and connects to local AI CLIs."""

    WIDTH = 320
    catalog_ready = Signal(object, object)
    usage_ready = Signal(object, object)
    browser_action_requested = Signal(object, str, str, object)

    def __init__(self, parent, app):
        super().__init__(parent)
        self.setObjectName("AIChatPanel")
        self.setMinimumWidth(190)
        self.app = app
        self._responsive_buttons = []
        self._bar_controllers = []

        self.config_path = Path.home() / "Library/Application Support" / APP_ID / "ai_chat.json"
        self.project_routes_path = self.config_path.with_name("project_inboxes.json")
        routes = read_json(self.project_routes_path)
        self.project_routes = routes if isinstance(routes, dict) else {}
        self.page_elements = []
        self._project_sending = False
        self.providers = detect_ai_providers()
        self.connected_provider = None
        self.session_id = None
        self.model = ""
        self.effort = ""
        self.reported_model = ""
        self.catalogs = {}
        self.loading_catalogs = set()
        self.usage_cache = {}
        self.loading_usage = set()
        self.usage_ready.connect(self._receive_usage)
        self.catalog_ready.connect(self._receive_catalog)
        self.history = []
        self.messages = []
        self.chat_project = None
        self.use_project_inbox = False
        self.chat_sessions = {}
        self.selected_chats = {}
        self.pending_trash_paths = []
        self.active_proc = None
        self._request_lock = Lock()
        self._request_cancel = None
        self._browser_turn = None
        self._browser_history = []
        self._browser_history_tab = None
        self.browser_action_requested.connect(self._perform_browser_action, Qt.ConnectionType.QueuedConnection)
        self.busy = False
        self.results = SimpleQueue()

        self.poll_timer = QTimer(self)
        self.poll_timer.timeout.connect(self._poll_results)

        self._load_saved_connection()
        self._build_ui()
        self.apply_theme()
        self.refresh_context()

    def _load_saved_connection(self):
        saved = read_json(self.config_path)
        if not isinstance(saved, dict) or not saved.get("connected"):
            return
        saved_id = saved.get("provider_id")
        for provider in self.providers:
            if provider["id"] == saved_id:
                self.connected_provider = provider
                if saved_id == "agy":
                    ensure_antigravity_mcp_registered()
                return

    def _save_connection(self, provider):
        payload = {
            "connected": provider is not None,
            "provider_id": provider["id"] if provider else None,
        }
        try:
            write_json(self.config_path, payload)
        except OSError:
            pass

    def _conversation_state(self):
        return {
            "provider": self.connected_provider["id"] if self.connected_provider else None,
            "session_id": self.session_id,
            "model": self.model,
            "effort": self.effort,
            "reported_model": self.reported_model,
            "history": list(self.history),
            "messages": [(role, text) for role, text in self.messages if role != "thought"],
            "chat_view": self.stack.currentIndex() == 1,
            "draft": self.input_box.toPlainText(),
            "use_project_inbox": self.use_project_inbox,
            "page_elements": list(self.page_elements),
            "scroll": self.transcript.verticalScrollBar().value(),
        }

    def workspace_state(self):
        self._save_current_chat()
        return {
            "projects_splitter": bytes(self.projects_splitter.saveState().toBase64()).decode(),
            "chat_sessions": self.chat_sessions,
            "selected_chats": self.selected_chats,
        }

    def restore_workspace(self, state):
        self.chat_project = self.app.project_editor.project
        self.browser_context.setChecked(self.chat_project is None)
        if not isinstance(state, dict):
            self._refresh_element_attachment()
            self.refresh_context()
            return
        splitter = state.get("projects_splitter")
        if isinstance(splitter, str):
            self.projects_splitter.restoreState(QByteArray.fromBase64(splitter.encode()))
        saved = state.get("chat_sessions")
        if isinstance(saved, dict):
            self.chat_sessions = {
                group: {key: value for key, value in chats.items() if isinstance(value, dict)}
                for group, chats in saved.items() if isinstance(chats, dict)
            }
            selected = state.get("selected_chats")
            if isinstance(selected, dict):
                self.selected_chats = {
                    group: key for group, key in selected.items() if isinstance(key, str)
                }
        else:
            legacy = state.get("project_conversations")
            entries = dict(legacy) if isinstance(legacy, dict) else {}
            saved_group = state.get("project_id", state.get("project_root", ""))
            if isinstance(saved_group, str):
                entries[saved_group] = {
                    key: value for key, value in state.items()
                    if key not in {"project_id", "project_root", "project_conversations"}
                }
            for group, conversation in entries.items():
                if isinstance(conversation, dict):
                    key = uuid4().hex
                    self.chat_sessions[group] = {key: conversation}
                    self.selected_chats[group] = key
        self._restore_selected_chat()
        self._refresh_element_attachment()
        self.refresh_context()
        self.refresh_projects()

    def _chat_group(self):
        return self.chat_project.key if self.chat_project else ""

    def _save_current_chat(self, *, create=False):
        group = self._chat_group()
        key = self.selected_chats.get(group)
        if key is None and (create or self.history or self.input_box.toPlainText().strip() or self.page_elements):
            key = uuid4().hex
            self.selected_chats[group] = key
        if key is not None:
            self.chat_sessions.setdefault(group, {}).setdefault(key, {}).update(self._conversation_state())

    def _restore_selected_chat(self):
        group = self._chat_group()
        chats = self.chat_sessions.get(group, {})
        key = self.selected_chats.get(group)
        if key not in chats:
            key = next(reversed(chats), None)
            if key is not None:
                self.selected_chats[group] = key
        self._restore_conversation(chats.get(key))

    def switch_project(self, project, *, chat_id=None):
        previous = self.chat_project
        self._save_current_chat()
        self.chat_project = project
        if (previous is None) != (project is None):
            self.browser_context.setChecked(project is None)
        self.use_project_inbox = False
        if previous and project and previous.key == project.key and previous.folders != project.folders:
            for state in self.chat_sessions.get(project.key, {}).values():
                state["session_id"] = None
        if chat_id is not None:
            self.selected_chats[self._chat_group()] = chat_id
        self._clear_conversation()
        self._restore_selected_chat()
        self._refresh_element_attachment()
        self.refresh_context()
        self.refresh_projects()

    def open_chat(self, chat_id):
        group = self._chat_group()
        if chat_id not in self.chat_sessions.get(group, {}):
            return False
        if self.selected_chats.get(group) != chat_id:
            self._save_current_chat()
            self.selected_chats[group] = chat_id
            self._clear_conversation()
            self._restore_selected_chat()
        self.show_chat_view()
        self._refresh_element_attachment()
        self.refresh_context()
        self.refresh_projects()
        self.input_box.setFocus()
        return True

    def _clear_conversation(self):
        self.session_id = None
        self.model = self.effort = self.reported_model = ""
        self.history.clear()
        self._browser_history.clear()
        self._browser_history_tab = None
        self.messages.clear()
        self.input_box.clear()
        self._clear_pending_trash()
        self._clear_browser_elements()

    def _restore_conversation(self, state):
        if not isinstance(state, dict):
            if self.connected_provider or self.chat_project:
                self.show_chat_view()
            else:
                self.show_connect_view()
            self._render_transcript()
            return
        provider_id = state.get("provider")
        provider = next((entry for entry in self.providers if entry["id"] == provider_id), None)
        if "provider" in state:
            self.connected_provider = provider
        self.use_project_inbox = bool(state.get("use_project_inbox") is True and self._project_inbox_url())
        if provider:
            self.model = state.get("model") if isinstance(state.get("model"), str) else ""
            self.effort = state.get("effort") if isinstance(state.get("effort"), str) else ""
            self.reported_model = state.get("reported_model") if isinstance(state.get("reported_model"), str) else ""
        session_id = state.get("session_id")
        if isinstance(session_id, str) and provider is not None:
            self.session_id = session_id
        for key, target in (("history", self.history), ("messages", self.messages)):
            rows = state.get(key)
            if isinstance(rows, list):
                target[:] = [
                    tuple(row) for row in rows
                    if isinstance(row, (list, tuple)) and len(row) == 2 and all(isinstance(value, str) for value in row)
                ]
        if self.chat_project or (self.connected_provider and state.get("chat_view") is True):
            self.show_chat_view()
        else:
            self.show_connect_view()
        draft = state.get("draft")
        if isinstance(draft, str):
            self.input_box.setPlainText(draft)
        elements = state.get("page_elements")
        if isinstance(elements, list):
            for el in elements:
                if _is_valid_page_element(el):
                    self.attach_browser_element(el, focus=False)
        else:
            element = state.get("page_element")
            if _is_valid_page_element(element):
                self.attach_browser_element(element, focus=False)
        self._render_transcript()
        position = state.get("scroll")
        if type(position) is int and position >= 0:
            QTimer.singleShot(0, lambda: self.transcript.verticalScrollBar().setValue(position))

    def _make_btn(self, text, slot, role="tool", fixed_width=None, icon_name=None, tooltip=None):
        btn = ResponsiveButton(
            text,
            icon_name=icon_name,
            parent=self,
            icon_size=13 if role == "chip" else 14,
            compact_width=28 if role == "chip" else 30,
        )
        btn.setProperty("role", role)
        if tooltip:
            btn.setToolTip(tooltip)
        if fixed_width is not None:
            btn.setFixedWidth(fixed_width)
        if icon_name:
            self._responsive_buttons.append((btn, "text"))
        if slot is not None:
            btn.clicked.connect(slot)
        return btn

    def _build_ui(self):
        root = QVBoxLayout(self)
        root.setContentsMargins(0, 0, 0, 0)
        root.setSpacing(0)

        # Header
        header = QFrame(self)
        header.setObjectName("AIChatHeader")
        h_layout = QHBoxLayout(header)
        h_layout.setContentsMargins(12, 9, 10, 9)
        h_layout.setSpacing(6)

        title = QLabel("AI Assistant", header)
        title.setObjectName("AIChatTitle")
        title.setMinimumWidth(68)
        h_layout.addWidget(title, 1)

        self.profile_btn = self._make_btn(
            "Profile",
            self.open_profile_settings,
            icon_name="profile",
            tooltip="Edit AI Agent Profile (Markdown prompt)",
        )
        self.switch_btn = self._make_btn("Switch", self.show_connect_view, icon_name="switch", tooltip="Switch AI provider")
        self.close_btn = self._make_btn("", self.app.toggle_ai_chat, fixed_width=28, icon_name="close", tooltip="Close AI Assistant (⌘J)")
        h_layout.addWidget(self.profile_btn)
        h_layout.addWidget(self.switch_btn)
        h_layout.addWidget(self.close_btn)
        root.addWidget(header)
        self._bar_controllers.append(
            ResponsiveBarController(
                header,
                [self.profile_btn, self.switch_btn],
                static_widgets=[self.close_btn],
                reserve_width=95,
                spacing=6,
                margins=22,
                mode="progressive",
            )
        )

        body = self.projects_splitter = SplitResizeSplitter(parent=self, color_provider=lambda: self.app.colors,
                                                          handle_width=7, pill_thickness=3)
        body.addWidget(self._build_projects_column())
        detail = QWidget(self)
        detail.setSizePolicy(QSizePolicy.Policy.Ignored, QSizePolicy.Policy.Expanding)
        detail_layout = QVBoxLayout(detail)
        detail_layout.setContentsMargins(0, 0, 0, 0)
        detail_layout.setSpacing(0)
        detail.setMinimumWidth(125)
        body.addWidget(detail)
        body.setStretchFactor(0, 0)
        body.setStretchFactor(1, 1)
        body.setSizes([126, 205])
        root.addWidget(body, 1)

        # Status + live folder context
        meta = QFrame(self)
        meta.setObjectName("AIChatMeta")
        m_layout = QVBoxLayout(meta)
        m_layout.setContentsMargins(12, 7, 12, 7)
        m_layout.setSpacing(2)

        self.status_label = QLabel("", meta)
        self.status_label.setObjectName("AIChatStatus")
        self.context_label = QLabel("", meta)
        self.context_label.setObjectName("AIChatContext")
        self.context_label.setWordWrap(True)
        m_layout.addWidget(self.status_label)
        m_layout.addWidget(self.context_label)
        self.context_label.setTextFormat(Qt.TextFormat.PlainText)
        projects = QHBoxLayout()
        projects.setSpacing(4)
        self.browse_files_btn = self._make_btn("Files", self.browse_project_files, icon_name="folder_choose",
                                               tooltip="Browse project folders in the File Browser")
        projects.addWidget(self.browse_files_btn)
        self.project_view_btn = self._make_btn("Editor", self.toggle_project_view, icon_name="code")
        self.project_view_btn.hide()
        projects.addWidget(self.project_view_btn)
        projects.addStretch(1)
        m_layout.addLayout(projects)
        detail_layout.addWidget(meta)

        # The editor is another view within the assistant panel.
        self.stack = QStackedWidget(self)
        self.stack.addWidget(self._build_connect_page())
        self.stack.addWidget(self._build_chat_page())
        self.stack.addWidget(self.app.project_editor)
        self.stack.currentChanged.connect(self.refresh_context)
        detail_layout.addWidget(self.stack, 1)

        if self.connected_provider is not None:
            self.show_chat_view()
            self._append_message(
                "system",
                f"Connected to {self.connected_provider['label']}. Click any folder or file on the left and ask about it.",
            )
        else:
            self.show_connect_view()

    def _build_projects_column(self):
        column = self.projects_column = QFrame(self)
        column.setObjectName("AIProjectsColumn")
        column.setMinimumWidth(48)
        column.installEventFilter(self)
        layout = QVBoxLayout(column)
        layout.setContentsMargins(6, 8, 6, 6)
        layout.setSpacing(5)
        heading = QHBoxLayout()
        heading.setSpacing(3)
        self.projects_heading = QLabel("PROJECTS", column)
        self.projects_heading.setObjectName("SidebarSection")
        heading.addWidget(self.projects_heading, 1)
        add_project = self._make_btn("", self.app.show_project_setup, role="sidebar-icon", fixed_width=28, icon_name="plus",
                                     tooltip="Add Project")
        add_project.setAccessibleName("Add Project")
        heading.addWidget(add_project)
        layout.addLayout(heading)
        self.new_btn = self._make_btn("New Chat", self.reset_chat, role="sidebar", icon_name="new_chat", tooltip="Start a new chat")
        self.new_btn.setAccessibleName("New Chat")
        layout.addWidget(self.new_btn)
        self.project_list = _ChatTree(column)
        self.project_list.setObjectName("AIProjectList")
        self.project_list.setAccessibleName("Projects and chats")
        self.project_list.setHeaderHidden(True)
        self.project_list.setUniformRowHeights(True)
        self.project_list.setTextElideMode(Qt.TextElideMode.ElideRight)
        self.project_list.setHorizontalScrollBarPolicy(Qt.ScrollBarPolicy.ScrollBarAlwaysOff)
        self.project_list.itemClicked.connect(self._activate_project_entry)
        self.project_list.itemActivated.connect(self._activate_project_entry)
        self.project_list.setContextMenuPolicy(Qt.ContextMenuPolicy.CustomContextMenu)
        self.project_list.customContextMenuRequested.connect(self._project_list_menu)
        layout.addWidget(self.project_list, 1)
        return column

    def eventFilter(self, watched, event):
        if event.type() == QEvent.Type.Resize:
            if watched is getattr(self, "projects_column", None) and hasattr(self, "project_list"):
                width = event.size().width()
                self.projects_heading.setVisible(width >= 100)
                self.new_btn.set_bar_icon_only(width < 100)
            elif watched is getattr(self, "model_btn", None):
                self._update_model_label()
        return super().eventFilter(watched, event)

    def refresh_projects(self):
        tree = self.project_list
        role = Qt.ItemDataRole.UserRole
        group = self._chat_group()
        active_id = self.selected_chats.get(group)
        expanded = {
            item.data(0, role)[0] for index in range(tree.topLevelItemCount())
            if (item := tree.topLevelItem(index)).isExpanded()
        }
        projects = {project.key: project for project in self.app.project_editor.recent}
        if self.chat_project:
            projects[self.chat_project.key] = self.chat_project
        ordered = sorted(projects.values(), key=lambda project: project.name.casefold())
        folder_icon = self.app.icons["folder"]
        chat_icon = make_ui_icon("ai", self.app.colors["icon"], 15)
        tree.clear()
        active = None
        for key, name in [("", "Chats"), *((project.key, project.name) for project in ordered)]:
            parent = QTreeWidgetItem([name])
            parent.setData(0, role, (key, None))
            parent.setIcon(0, chat_icon if not key else folder_icon)
            parent.setToolTip(0, name)
            tree.addTopLevelItem(parent)
            if key == group:
                active = parent
            for chat_id, state in reversed(self.chat_sessions.get(key, {}).items()):
                title = self._chat_title(state)
                item = QTreeWidgetItem(parent, [title[:96]])
                item.setData(0, role, (key, chat_id))
                item.setToolTip(0, title)
                if key == group and chat_id == active_id:
                    active = item
            parent.setExpanded(key == group or key in expanded)
        if active is not None:
            tree.setCurrentItem(active)

    def _activate_project_entry(self, item, column):
        if column != 0:
            return
        group, chat_id = item.data(0, Qt.ItemDataRole.UserRole)
        QTimer.singleShot(0, lambda: self._open_project_entry(group, chat_id))

    def _open_project_entry(self, group, chat_id):
        if (group == self._chat_group() and chat_id == self.selected_chats.get(group)
                and self.stack.currentIndex() == 1):
            return
        project = next((entry for entry in self.app.project_editor.recent if entry.key == group), None)
        if self.chat_project and self.chat_project.key == group:
            project = self.chat_project
        if not self.app.open_project(project, chat_id=chat_id):
            self.refresh_projects()

    @staticmethod
    def _chat_title(state):
        if state.get("title"):
            return state["title"]
        for row in state.get("messages") or []:
            if (isinstance(row, (list, tuple)) and len(row) == 2 and row[0] == "user"
                    and isinstance(row[1], str) and row[1].strip()):
                return row[1].strip().splitlines()[0]
        return "New chat"

    def _chat_menu(self, group, key, position):
        state = self.chat_sessions.get(group, {}).get(key)
        if state is None:
            return
        menu = QMenu(self)
        rename = menu.addAction("Rename chat…")
        move = menu.addMenu("Move chat to")
        projects = {project.key: project.name for project in self.app.project_editor.recent}
        if self.chat_project:
            projects[self.chat_project.key] = self.chat_project.name
        destinations = {}
        for target, name in [("", "Chats (no project)"), *sorted(projects.items(), key=lambda p: p[1].casefold())]:
            if target != group:
                destinations[move.addAction(name)] = target
        menu.addSeparator()
        delete = menu.addAction("Delete chat…")
        active = self._chat_group() == group and self.selected_chats.get(group) == key
        mutable = not active or not (self.busy or self._project_sending)
        move.setEnabled(bool(destinations) and mutable)
        delete.setEnabled(mutable)
        action = menu.exec(position)
        renaming, deleting = action == rename, action == delete
        target = destinations.get(action)
        menu.deleteLater()
        if not renaming and not deleting and target is None:
            return
        title = self._chat_title(state)
        if renaming:
            name, ok = QInputDialog.getText(self, "Rename chat", "Chat name", text=title)
            if not ok or not name.strip():
                return
            state["title"] = name.strip()
        else:
            if deleting and QMessageBox.question(
                self, "Delete chat?", f'Delete “{title[:100]}” and its conversation history?',
                QMessageBox.StandardButton.Yes | QMessageBox.StandardButton.Cancel,
                QMessageBox.StandardButton.Cancel,
            ) != QMessageBox.StandardButton.Yes:
                return
            if active:
                self._save_current_chat()
            chats = self.chat_sessions[group]
            state = chats.pop(key)
            if target is not None:
                state.update(session_id=None, use_project_inbox=False)
                self.chat_sessions.setdefault(target, {})[key] = state
                # Preserve the chat already open at the destination.
                if target != self._chat_group():
                    self.selected_chats.setdefault(target, key)
            if self.selected_chats.get(group) == key:
                self.selected_chats.pop(group)
                if chats:
                    self.selected_chats[group] = next(reversed(chats))
            if active:
                self.use_project_inbox = False
                self._clear_conversation()
                self._restore_selected_chat()
                self._refresh_element_attachment()
                self.refresh_context()
        self.refresh_projects()
        if target is not None:
            for i in range(self.project_list.topLevelItemCount()):
                parent = self.project_list.topLevelItem(i)
                if parent.data(0, Qt.ItemDataRole.UserRole)[0] == target:
                    parent.setExpanded(True)
                    break
        self.app.save_workspace()

    def _project_list_menu(self, pos):
        item = self.project_list.itemAt(pos)
        if item is not None:
            group, key = item.data(0, Qt.ItemDataRole.UserRole)
            if key is not None:
                self._chat_menu(group, key, self.project_list.viewport().mapToGlobal(pos))
                return
        menu = QMenu(self.project_list)
        self.app.populate_project_menu(menu)
        menu.exec(self.project_list.viewport().mapToGlobal(pos))

    def browse_project_files(self):
        if not self.chat_project:
            return
        if len(self.chat_project.folders) == 1:
            self.app.browse_project_folder(self.chat_project.folders[0])
            return
        menu = QMenu(self.browse_files_btn)
        self.app.populate_project_folders(menu)
        menu.exec(self.browse_files_btn.mapToGlobal(self.browse_files_btn.rect().bottomLeft()))

    def _build_connect_page(self):
        page = QWidget(self)
        layout = QVBoxLayout(page)
        layout.setContentsMargins(14, 18, 14, 16)
        layout.setSpacing(10)

        heading = QLabel("Connect an AI Program", page)
        heading.setObjectName("AIConnectHeading")
        desc = QLabel(
            "File Cleaner can connect to an AI program on your Mac so you can ask whether folders are important to macOS or safe to delete.",
            page,
        )
        desc.setObjectName("AIConnectDesc")
        desc.setWordWrap(True)

        self.provider_combo = QComboBox(page)
        self.provider_combo.setObjectName("AIProviderCombo")
        self.provider_combo.currentIndexChanged.connect(self._update_connect_button_label)

        self.connect_btn = ResponsiveButton("Connect", icon_name="connect", parent=page)
        self.connect_btn.setObjectName("AIConnectPrimary")
        self.connect_btn.clicked.connect(self.connect_selected)
        self._responsive_buttons.append((self.connect_btn, "selected_text"))

        self.rescan_btn = self._make_btn("Detect AI Programs Again", self.rescan_providers, icon_name="rescan")

        self.connect_hint = QLabel("", page)
        self.connect_hint.setObjectName("AIConnectHint")
        self.connect_hint.setWordWrap(True)

        layout.addWidget(heading)
        layout.addWidget(desc)
        layout.addSpacing(4)
        layout.addWidget(self.provider_combo)
        layout.addWidget(self.connect_btn)
        layout.addWidget(self.rescan_btn)
        layout.addWidget(self.connect_hint)
        layout.addStretch(1)

        self._refresh_provider_controls()
        return page

    def _build_chat_page(self):
        page = QWidget(self)
        layout = QVBoxLayout(page)
        layout.setContentsMargins(10, 8, 10, 10)
        layout.setSpacing(8)

        # Quick-question chips (container-responsive)
        chips_bar = self.storage_chips = QWidget(page)
        chips = QHBoxLayout(chips_bar)
        chips.setContentsMargins(0, 0, 0, 0)
        chips.setSpacing(5)
        chip_buttons = []
        for label, icon_name, prompt in (
            ("Safe to delete?", "chip_safe", "Is the currently selected item (or current folder) important to macOS or safe to delete?"),
            ("Explain", "chip_explain", "What is this folder or file used for?"),
            ("Biggest hogs", "chip_hogs", "What is taking up the most space in the current folder and what is safe to clean up?"),
        ):
            chip = self._make_btn(label, lambda _checked=False, p=prompt: self.send_message(p), role="chip", icon_name=icon_name, tooltip=label)
            chips.addWidget(chip)
            chip_buttons.append(chip)
        chips.addStretch(1)
        layout.addWidget(chips_bar)
        self._bar_controllers.append(
            ResponsiveBarController(
                chips_bar,
                chip_buttons,
                reserve_width=0,
                spacing=5,
                margins=0,
                mode="progressive",
            )
        )

        # Scrollable chat transcript (clickable links open inside File Cleaner's internal browser)
        self.transcript = QTextBrowser(page)
        self.transcript.setObjectName("AIChatTranscript")
        self.transcript.setReadOnly(True)
        self.transcript.setOpenExternalLinks(False)
        self.transcript.setOpenLinks(False)
        self.transcript.anchorClicked.connect(self._on_transcript_link_clicked)
        self.transcript.highlighted.connect(self._on_transcript_link_hovered)
        layout.addWidget(self.transcript, 1)

        # Proposed Trash Action Bar (hidden until AI proposes deleting specific items)
        self.trash_bar = QFrame(page)
        self.trash_bar.setObjectName("AITrashBar")
        tb_layout = QVBoxLayout(self.trash_bar)
        tb_layout.setContentsMargins(9, 8, 9, 8)
        tb_layout.setSpacing(6)
        self.trash_bar_label = QLabel("", self.trash_bar)
        self.trash_bar_label.setObjectName("AITrashLabel")
        self.trash_bar_label.setWordWrap(True)
        tb_btns = QHBoxLayout()
        tb_btns.setContentsMargins(0, 0, 0, 0)
        tb_btns.setSpacing(6)
        self.confirm_trash_btn = ResponsiveButton("Move to Trash", icon_name="trash", parent=self.trash_bar)
        self.confirm_trash_btn.setObjectName("AITrashConfirm")
        self.confirm_trash_btn.clicked.connect(self._execute_pending_trash)
        self._responsive_buttons.append((self.confirm_trash_btn, "#FFFFFF"))
        self.dismiss_trash_btn = self._make_btn("Dismiss", self._clear_pending_trash, icon_name="dismiss")
        tb_btns.addWidget(self.confirm_trash_btn, 1)
        tb_btns.addWidget(self.dismiss_trash_btn, 0)
        tb_layout.addWidget(self.trash_bar_label)
        tb_layout.addLayout(tb_btns)
        self.trash_bar.hide()
        layout.addWidget(self.trash_bar)
        self._bar_controllers.append(
            ResponsiveBarController(
                self.trash_bar,
                [self.confirm_trash_btn, self.dismiss_trash_btn],
                reserve_width=0,
                spacing=6,
                margins=18,
                mode="progressive",
            )
        )

        # Input (with inline HTML element chips) + Send button
        self.browser_context = QCheckBox("Use browser tab", page)
        self.browser_context.setChecked(True)
        self.browser_context.toggled.connect(self.refresh_browser_context)
        layout.addWidget(self.browser_context)
        composer_bar = QWidget(page)
        composer = QHBoxLayout(composer_bar)
        composer.setContentsMargins(0, 0, 0, 0)
        composer.setSpacing(6)

        self.input_container = _ChatInputBox(composer_bar)
        self.input_box = self.input_container.input_box
        self.input_box.submitted.connect(self._send_from_box)
        self.send_btn = ResponsiveButton("Send", icon_name="send", parent=composer_bar, compact_width=38)
        self.send_btn.setObjectName("AIConnectPrimary")
        self.send_btn.setFixedHeight(64)
        self.send_btn.setToolTip("Send message (Return)")
        self.send_btn.clicked.connect(self._send_from_box)
        self._responsive_buttons.append((self.send_btn, "selected_text"))

        composer.addWidget(self.input_container, 1)
        composer.addWidget(self.send_btn, 0, Qt.AlignmentFlag.AlignBottom)
        self.agent_btn = self._make_btn("Choose Agent", None, icon_name="connect")
        self.agent_menu = QMenu(self.agent_btn)
        self.agent_menu.aboutToShow.connect(self.populate_agent_menu)
        self.agent_btn.setMenu(self.agent_menu)
        self.populate_agent_menu()
        self.agent_btn.hide()
        layout.addWidget(self.agent_btn, 0, Qt.AlignmentFlag.AlignLeft)
        self.model_btn = QPushButton("Model", page)
        self.model_btn.setProperty("role", "chip")
        self.model_btn.setAccessibleName("Model, reasoning effort and usage")
        self.model_btn.setSizePolicy(QSizePolicy.Policy.Ignored, QSizePolicy.Policy.Fixed)
        self.model_btn.installEventFilter(self)
        self.model_picker = ModelPicker(self)
        self.model_btn.clicked.connect(self.model_picker.open_at_button)
        controls = QHBoxLayout()
        controls.setSpacing(4)
        controls.addWidget(self.model_btn, 1)
        self.usage_btn = UsageIndicator(self, page)
        self.usage_card = UsageCard(self)
        self.usage_btn.clicked.connect(self.usage_card.open_at_button)
        self.usage_timer = QTimer(self)
        self.usage_timer.setInterval(300_000)
        self.usage_timer.timeout.connect(self._refresh_visible_usage)
        self.usage_timer.start()
        controls.addWidget(self.usage_btn)
        layout.addLayout(controls)
        layout.addWidget(composer_bar)
        self._bar_controllers.append(
            ResponsiveBarController(
                composer_bar,
                [self.send_btn],
                reserve_width=185,
                spacing=6,
                margins=0,
            )
        )
        return page

    def apply_theme(self):
        c = self.app.colors
        self.setStyleSheet(f"""
            #AIElementChipsBox {{
                background: transparent;
            }}
            #AIElementChip {{
                background: {c["button_bg"]};
                border: 1px solid {c["button_border"]};
                border-radius: 9px;
            }}
            #AIElementChipLabel {{
                background: transparent;
                border: none;
                color: {c["accent"]};
                font-family: Menlo, Monaco, monospace;
                font-size: 11px;
                padding: 1px 0px;
            }}
            #AIElementChipLabel:hover {{
                color: {c["accent_hover"]};
            }}
            #AIElementChipClose {{
                background: transparent;
                border: none;
                border-radius: 7px;
                color: {c["muted"]};
                font-size: 12px;
                font-weight: 600;
                padding: 0px;
                margin: 0px;
            }}
            #AIElementChipClose:hover {{
                background: {c["button_hover"]};
                color: {c["text"]};
            }}
            #AIChatPanel {{
                background: {c["surface"]};
                border: 1px solid {c["line"]};
                border-radius: 10px;
            }}
            #AIChatHeader {{
                background: {c["heading"]};
                border-bottom: 1px solid {c["line"]};
                border-top-left-radius: 9px;
                border-top-right-radius: 9px;
            }}
            #AIChatTitle {{
                color: {c["text"]};
                font-size: 13px;
                font-weight: 700;
                background: transparent;
            }}
            #AIChatMeta {{
                background: {c["surface"]};
                border-bottom: 1px solid {c["line"]};
            }}
            #AIProjectsColumn {{
                background: {c["surface"]};
                border: 1px solid {c["line"]};
                border-radius: 10px;
            }}
            #AIProjectList {{
                selection-background-color: {c["sidebar_active"]};
                selection-color: {c["sidebar_active_text"]};
                background: transparent;
                border: none;
                color: {c["text"]};
                font-size: 12px;
                outline: none;
            }}
            #AIProjectList::item {{
                min-height: 24px;
                padding: 2px 4px;
                border-radius: 7px;
            }}
            #AIProjectList::branch:selected {{ background: transparent; }}
            #AIProjectList::item:hover {{ background: {c["sidebar_hover"]}; }}
            #AIProjectList::item:selected {{
                background: {c["sidebar_active"]};
                color: {c["sidebar_active_text"]};
            }}
            #AIChatStatus {{
                color: {c["muted"]};
                font-size: 11px;
                font-weight: 600;
                background: transparent;
            }}
            #AIChatContext {{
                color: {c["quiet"]};
                font-size: 10px;
                background: transparent;
            }}
            #AIConnectHeading {{
                color: {c["text"]};
                font-size: 14px;
                font-weight: 700;
                background: transparent;
            }}
            #AIConnectDesc {{
                color: {c["muted"]};
                font-size: 12px;
                background: transparent;
            }}
            #AIConnectHint {{
                color: {c["quiet"]};
                font-size: 11px;
                background: transparent;
            }}
            #AIProviderCombo {{
                background: {c["window"]};
                color: {c["text"]};
                border: 1px solid {c["line"]};
                border-radius: 7px;
                padding: 6px 10px;
                font-size: 12px;
            }}
            #AIConnectPrimary {{
                background: {c["accent"]};
                color: {c["selected_text"]};
                border: none;
                border-radius: 7px;
                padding: 7px 12px;
                font-size: 12px;
                font-weight: 600;
            }}
            #AIConnectPrimary:hover {{
                background: {c["accent_hover"]};
            }}
            #AIConnectPrimary:disabled {{
                background: {c["line"]};
                color: {c["muted"]};
            }}
            QPushButton[role="chip"] {{
                background: {c["button_bg"]};
                color: {c["text"]};
                border: 1px solid {c["button_border"]};
                border-radius: 6px;
                padding: 4px 8px;
                font-size: 11px;
            }}
            QPushButton[role="chip"][iconOnly="true"] {{
                padding: 4px 6px;
            }}
            QPushButton[role="chip"]:hover {{
                background: {c["button_hover"]};
            }}
            #AIConnectPrimary[iconOnly="true"] {{
                padding: 6px 8px;
            }}
            #AIChatTranscript {{
                background: {c["window"]};
                color: {c["text"]};
                border: 1px solid {c["line"]};
                border-radius: 8px;
                padding: 6px;
                font-size: 12px;
            }}
            #AIChatInputBox {{
                background: {c["window"]};
                border: 1px solid {c["line"]};
                border-radius: 8px;
            }}
            #AIChatInputBox[focused="true"] {{
                border: 1px solid {c["icon"]};
            }}
            #AIChatInput {{
                background: transparent;
                color: {c["text"]};
                border: none;
                padding: 0px;
                font-size: 12px;
            }}
            #AITrashBar {{
                background: {c["alternate"]};
                border: 1px solid #E05A5A;
                border-radius: 8px;
            }}
            #AITrashLabel {{
                color: {c["text"]};
                font-size: 11px;
                background: transparent;
            }}
            #AITrashConfirm {{
                background: #D94B4B;
                color: #FFFFFF;
                border: none;
                border-radius: 6px;
                padding: 5px 10px;
                font-size: 11px;
                font-weight: 700;
            }}
            #AITrashConfirm:hover {{
                background: #C43B3B;
            }}
        """)
        for btn, color_key in self._responsive_buttons:
            try:
                color = c.get(color_key, color_key)
                btn.refresh_icon(color)
            except RuntimeError:
                pass
        for card in (self.model_picker, self.usage_card):
            if card.isVisible():
                card.apply_theme()
        self.refresh_projects()
        self._render_transcript()

    def _refresh_provider_controls(self):
        self.provider_combo.blockSignals(True)
        self.provider_combo.clear()
        if self.providers:
            for p in self.providers:
                self.provider_combo.addItem(p["label"])
            default_idx = 0
            if self.connected_provider:
                for idx, p in enumerate(self.providers):
                    if p["id"] == self.connected_provider["id"]:
                        default_idx = idx
                        break
            self.provider_combo.setCurrentIndex(default_idx)
            self.provider_combo.setEnabled(True)
            self.connect_btn.setEnabled(True)
            self.connect_hint.setText(
                f"Detected {len(self.providers)} installed AI program(s). "
                "Connecting Antigravity also links the read-only File Cleaner MCP server automatically."
            )
        else:
            self.provider_combo.addItem("No AI program detected")
            self.provider_combo.setEnabled(False)
            self.connect_btn.setEnabled(False)
            self.connect_btn.setText("Connect")
            self.connect_hint.setText(
                "No AI CLI (Antigravity agy, Claude, Gemini, Codex, or Ollama) was found. "
                "Install one and click Detect again."
            )
        self.provider_combo.blockSignals(False)
        self._update_connect_button_label()

    def _update_connect_button_label(self):
        idx = self.provider_combo.currentIndex()
        if 0 <= idx < len(self.providers):
            short = self.providers[idx]["label"].split(" (")[0]
            self.connect_btn.setText(f"Connect to {short}")

    def rescan_providers(self):
        self.providers = detect_ai_providers()
        self._refresh_provider_controls()

    def connect_selected(self):
        idx = self.provider_combo.currentIndex()
        if 0 <= idx < len(self.providers):
            self.connect_provider(self.providers[idx])

    def connect_provider(self, provider):
        if self.busy or self._project_sending:
            return
        if self.chat_project is None or provider != self.connected_provider or self.use_project_inbox:
            self.session_id = None
        if self.connected_provider != provider:
            self.model = self.effort = self.reported_model = ""
        self.use_project_inbox = False
        self.connected_provider = provider
        if provider["id"] == "agy":
            ensure_antigravity_mcp_registered()
        self._save_connection(provider)
        self.show_chat_view()
        self._refresh_element_attachment()
        self.refresh_context()
        self._append_message(
            "system",
            f"Connected to {provider['label']}.",
        )
        self._save_current_chat(create=True)
        self.refresh_projects()
        if self.chat_project:
            self.input_box.setFocus()

    def show_connect_view(self):
        self.stack.setCurrentIndex(0)
        self.switch_btn.hide()
        if self.connected_provider:
            self.status_label.setText(f"Current: {self.connected_provider['label']}")
        elif self.providers:
            self.status_label.setText(f"Detected: {self.providers[0]['label']}")
        else:
            self.status_label.setText("Not connected")
        self._refresh_provider_controls()

    def show_chat_view(self):
        self.stack.setCurrentIndex(1)
        self._update_model_label()
        if self.isVisible():
            self._load_catalog()
            self._load_usage()
        self.switch_btn.setVisible(self.chat_project is None)
        if self.use_project_inbox:
            self.status_label.setText("Project MCP Inbox")
        elif self.connected_provider:
            self.status_label.setText(f"● Connected · {self.connected_provider['label']}")
        else:
            self.status_label.setText("Choose an agent")

    def _catalog_key(self):
        provider = self.connected_provider
        cwd = self.chat_project.folders[0] if self.chat_project and self.chat_project.folders else None
        return (provider["executable"] if provider else "", str(cwd) if cwd else None)

    def showEvent(self, event):
        super().showEvent(event)
        if hasattr(self, "usage_btn") and self.stack.currentIndex() == 1:
            self._load_catalog()
            self._load_usage()

    def _load_catalog(self, *, refresh=False):
        provider = self.connected_provider
        if not provider or self.use_project_inbox:
            return
        key = self._catalog_key()
        if key in self.loading_catalogs or (not refresh and key in self.catalogs):
            return
        self.loading_catalogs.add(key)

        def read():
            try:
                result = model_catalog(provider, _enriched_env(), key[1])
            except (OSError, ValueError, KeyError, TypeError, subprocess.SubprocessError):
                result = ({}, "", "")
            self.catalog_ready.emit(key, result)

        Thread(target=read, name="AI model catalog", daemon=True).start()

    def _receive_catalog(self, key, catalog):
        self.loading_catalogs.discard(key)
        self.catalogs[key] = catalog
        if key == self._catalog_key():
            self._update_model_label()
            if self.model_picker.isVisible():
                self.model_picker.refresh()

    def _model_info(self):
        models, default, configured_effort = self.catalogs.get(self._catalog_key(), ({}, "", ""))
        model = self.model or self.reported_model or default
        name, levels, default_effort = models.get(model, (model or "Provider default", [], ""))
        if self.connected_provider and self.connected_provider["id"] == "claude" and model not in models:
            family = next((alias for alias in models if alias in model.lower()), None)
            if family:
                levels = models[family][1]
        effort = self.effort or configured_effort or default_effort
        return models, model, name, levels, effort

    def _update_model_label(self):
        active = bool(self.connected_provider) and not self.use_project_inbox and not self._browser_inbox_origin()
        self.model_btn.setVisible(active)
        if hasattr(self, "usage_btn"):
            self.usage_btn.setVisible(active)
            if active:
                self._update_usage_indicator()
        if not active:
            return
        _, _, name, _, effort = self._model_info()
        if self.connected_provider["id"] in ("claude", "gemini") and self.reported_model:
            name = self.reported_model
        label = name
        if effort and not name.casefold().endswith(f"({effort})"):
            label += " · " + ("Extra high" if effort == "xhigh" else effort.title())
        self.model_btn.setToolTip(f"{self.connected_provider['label']} · {label}\nChoose model, reasoning effort or usage")
        available = max(35, self.model_btn.width() - 28)
        self.model_btn.setText(self.model_btn.fontMetrics().elidedText(label, Qt.TextElideMode.ElideRight, available))

    def _choose_model(self, model, effort=""):
        if self.busy or self._project_sending:
            return
        if model and not effort and self.connected_provider["id"] == "codex":
            models, _, configured = self.catalogs.get(self._catalog_key(), ({}, "", ""))
            if model in models:
                _, levels, default = models[model]
                effort = configured if configured in levels else default
        self.model, self.effort = model, effort
        self.reported_model = ""
        self._update_model_label()
        existing = self.selected_chats.get(self._chat_group())
        self._save_current_chat(create=True)
        if existing is None:
            self.refresh_projects()

    def _custom_model(self):
        model, ok = QInputDialog.getText(self, "Choose model", "Model identifier", text=self.model)
        if ok and model.strip():
            self._choose_model(model.strip())

    def _current_usage(self):
        cached = self.usage_cache.get(self._catalog_key())
        if cached:
            return cached[1]
        provider = self.connected_provider
        notes = {
            "gemini": "Open the Gemini CLI usage report for its current model quotas.",
            "claude": "Account limits appear when Claude reports them. Current usage is also available in Terminal.",
            "ollama": "Local inference uses your hardware. Ollama CLI reports no credit balance.",
        }
        return {"note": notes.get(provider["id"], "")} if provider else {}

    def _refresh_visible_usage(self):
        if self.usage_btn.isVisible():
            self._load_usage(force=True)

    def _load_usage(self, *, force=False):
        provider = self.connected_provider
        if not provider or self.use_project_inbox or provider["id"] not in ("agy", "codex"):
            return
        key = self._catalog_key()
        cached = self.usage_cache.get(key)
        if key in self.loading_usage or (cached and not force and monotonic() - cached[0] < 300):
            return
        self.loading_usage.add(key)
        if self.usage_card.isVisible():
            self.usage_card.refresh()

        def read():
            try:
                report = usage_report(provider, _enriched_env(), key[1])
            except (OSError, ValueError, TypeError, subprocess.SubprocessError):
                report = {"note": "Couldn’t read account usage. Check the provider connection and refresh."}
            self.usage_ready.emit(key, report)

        Thread(target=read, name="AI account usage", daemon=True).start()

    def _receive_usage(self, key, report):
        self.loading_usage.discard(key)
        self.usage_cache[key] = (monotonic(), report)
        if key == self._catalog_key():
            self._update_usage_indicator()
            if self.usage_card.isVisible():
                self.usage_card.refresh()

    def _update_usage_indicator(self):
        percent = self._current_usage().get("remaining")
        self.usage_btn.remaining = percent
        tip = "Account usage" if percent is None else f"Account usage · {percent:g}% left"
        self.usage_btn.setToolTip(tip)
        self.usage_btn.setAccessibleDescription(tip)
        self.usage_btn.update()

    def _open_usage_terminal(self):
        provider = self.connected_provider
        args = {"claude": ["/usage"], "gemini": ["-i", "/stats model"], "agy": ["-i", "/credits"]}
        if provider and provider["id"] in args:
            command = shlex.join([provider["executable"], *args[provider["id"]]])
            self.app.run_in_terminal(command, path=self._catalog_key()[1], new_tab=True)

    def toggle_project_view(self):
        if self.editor_selected():
            self.app.show_project_chat()
        else:
            self.app.show_project_editor()

    def editor_selected(self):
        return self.stack.currentWidget() is self.app.project_editor

    def show_editor_view(self):
        editor = self.app.project_editor
        self.stack.setCurrentWidget(editor)
        self.switch_btn.hide()
        editor.refresh_open_files()

    def populate_agent_menu(self):
        self.agent_menu.clear()
        if self.busy or self._project_sending:
            self.agent_menu.addAction("Agent request in progress").setEnabled(False)
            return
        for provider in self.providers:
            label = "Ollama (chat only)" if provider["id"] == "ollama" else provider["label"]
            action = self.agent_menu.addAction(label)
            action.setCheckable(True)
            action.setChecked(not self.use_project_inbox and self.connected_provider == provider)
            action.triggered.connect(lambda _checked=False, entry=provider: self.connect_provider(entry))
        self.agent_menu.addSeparator()
        inbox = self.agent_menu.addAction("Project MCP Inbox", lambda: self.select_project_inbox())
        inbox.setCheckable(True)
        inbox.setChecked(self.use_project_inbox)
        if self._project_inbox_url():
            self.agent_menu.addAction("Change MCP Inbox URL…", lambda: self.select_project_inbox(configure=True))
        self.agent_menu.addAction("Detect Local Agents", self.detect_project_agents)

    def detect_project_agents(self):
        self.rescan_providers()
        self.input_box.setFocus()
        QTimer.singleShot(0, self.agent_btn.showMenu)

    def _project_inbox_key(self):
        return f"workspace:{self.chat_project.key}" if self.chat_project else None

    def _project_inbox_url(self):
        endpoint = self.project_routes.get(self._project_inbox_key())
        return endpoint if isinstance(endpoint, str) and is_project_inbox(endpoint) else None

    def select_project_inbox(self, *, configure=False):
        key = self._project_inbox_key()
        if key is None or self.busy or self._project_sending:
            return
        endpoint = self._project_inbox_url()
        if configure or endpoint is None:
            endpoint = self._configure_inbox(key, "Local MCP inbox URL for this project")
            if endpoint is None:
                return
        self.session_id = None
        self.use_project_inbox = True
        self.show_chat_view()
        self._refresh_element_attachment()
        self.refresh_context()
        self._save_current_chat(create=True)
        self.refresh_projects()
        self.input_box.setFocus()

    def open_profile_settings(self):
        dlg = AgentProfileDialog(self.app, self)
        if dlg.exec() == QDialog.DialogCode.Accepted:
            self._append_message("system", "Agent profile updated. New replies will follow your updated instructions.")

    def reset_chat(self):
        if self._project_sending:
            return
        self.stop_active()
        self._save_current_chat()
        self.selected_chats[self._chat_group()] = uuid4().hex
        model, effort = self.model, self.effort
        self._clear_conversation()
        self.model, self.effort = model, effort
        self._save_current_chat()
        self.show_chat_view()
        self._render_transcript()
        self.refresh_projects()
        self.input_box.setFocus()

    def _show_pending_trash(self, paths):
        valid = []
        for raw in paths:
            p = Path(raw)
            if (p.exists() or p.is_symlink()) and not self.app._is_protected_path(p):
                valid.append(p)
        if not valid:
            return
        self.pending_trash_paths = valid
        names = ", ".join(p.name for p in valid[:4])
        if len(valid) > 4:
            names += f" +{len(valid) - 4} more"
        self.trash_bar_label.setText(f"Move {len(valid)} item(s) to Trash?\n{names}")
        self.trash_bar.show()

    def _clear_pending_trash(self):
        self.pending_trash_paths = []
        if hasattr(self, "trash_bar"):
            self.trash_bar.hide()

    def _execute_pending_trash(self):
        paths = list(self.pending_trash_paths)
        self._clear_pending_trash()
        if not paths:
            return
        trashed, failed = self.app.trash_paths(paths, confirm=False)
        if trashed:
            names = ", ".join(p.name for p in trashed[:5])
            suffix = f" (+{len(trashed) - 5} more)" if len(trashed) > 5 else ""
            self._append_message("system", f"Moved {len(trashed)} item(s) to Trash: {names}{suffix}")
        if failed:
            errs = "; ".join(f"{p.name} ({reason})" for p, reason in failed[:3])
            self._append_message("system", f"Couldn’t trash {len(failed)} item(s): {errs}")
        self.refresh_context()

    def refresh_context(self):
        self.refresh_browser_context()
        in_project = self.chat_project is not None
        self.storage_chips.setVisible(not in_project)
        self.agent_btn.setVisible(in_project)
        self.browse_files_btn.setVisible(in_project)
        self.project_view_btn.setVisible(in_project)
        if self.chat_project is not None:
            self.project_view_btn.setText("Chat" if self.editor_selected() else "Editor")
            self.agent_btn.setText(
                "Project MCP Inbox" if self.use_project_inbox else
                self.connected_provider["label"] if self.connected_provider else "Choose Agent"
            )
            count = len(self.chat_project.folders)
            label = f"{self.chat_project.name} · {count} {'folder' if count == 1 else 'folders'}"
            self.context_label.setToolTip("\n".join(map(str, self.chat_project.folders)))
            editor = self.app.project_editor.current if self.app.project_editor_visible() else None
            if editor is not None and self.chat_project.folder_for(editor.path) is not None:
                label += f"\nEditing: {editor.path.name}"
            self.context_label.setText(label)
            return
        self.context_label.setToolTip("")
        path = self.app.path
        if path is None:
            self.context_label.setText("No folder open")
            return
        selected = self.app.selected_items()
        if len(selected) == 1:
            item = selected[0]
            self.context_label.setText(f"Selected: {item.name} ({item.kind})")
        elif len(selected) > 1:
            self.context_label.setText(f"Selected: {len(selected)} items in {path.name or '/'}")
        else:
            self.context_label.setText(f"Folder: {path}")

    def _append_message(self, role, text):
        first_prompt = role == "user" and not any(previous == "user" for previous, _ in self.messages)
        self.messages.append((role, text.strip()))
        self._render_transcript()
        if first_prompt:
            self._save_current_chat(create=True)
            self.refresh_projects()

    def _render_transcript(self):
        if not hasattr(self, "transcript"):
            return
        c = self.app.colors
        ai_name = self.connected_provider["label"].split(" (")[0] if self.connected_provider else "AI"
        blocks = []
        for role, text in self.messages:
            safe = html.escape(text).replace("\n", "<br>")
            if role == "user":
                blocks.append(
                    f'<div style="margin: 6px 0;">'
                    f'<div style="color:{c["icon_light"]}; font-size:11px; font-weight:700;">You</div>'
                    f'<div style="color:{c["text"]}; margin-top:2px;">{safe}</div>'
                    f"</div>"
                )
            elif role == "thought":
                safe_t = html.escape(text).replace("\n", "<br>")
                blocks.append(
                    f'<div style="margin: 6px 0; padding: 7px 9px; background:{c["surface"]}; '
                    f'border:1px solid {c["line"]}; border-left:3px solid {c["icon"]}; border-radius:6px;">'
                    f'<div style="color:{c["icon_light"]}; font-size:10px; font-weight:700; letter-spacing:0.4px; margin-bottom:3px;">THINKING PROCESS</div>'
                    f'<div style="color:{c["muted"]}; font-size:11px; line-height:1.4;">{safe_t}</div>'
                    f"</div>"
                )
            elif role == "ai":
                if _render_markdown_preview_html is not None:
                    dark_mode = bool(getattr(self.app, "dark_mode", True))
                    rendered = _render_markdown_preview_html(text, dark_mode, c, font_size=12)
                else:
                    rendered = _markdown_to_html(text, c)
                blocks.append(
                    f'<div style="margin: 8px 0;">'
                    f'<div style="color:#65AA81; font-size:11px; font-weight:700; margin-bottom:3px;">{html.escape(ai_name)}</div>'
                    f'<div style="background:{c["surface"]}; border:1px solid {c["line"]}; border-radius:8px; color:{c["text"]};">{rendered}</div>'
                    f"</div>"
                )
            else:
                blocks.append(
                    f'<div style="margin: 6px 0; color:{c["muted"]}; font-size:11px; font-style:italic;">{safe}</div>'
                )
        self.transcript.setHtml("".join(blocks))
        sb = self.transcript.verticalScrollBar()
        sb.setValue(sb.maximum())

    def _on_transcript_link_hovered(self, url):
        tip = url.toString() if isinstance(url, QUrl) and url.isValid() and not url.isEmpty() else ""
        self.transcript.viewport().setToolTip(tip)

    def _on_transcript_link_clicked(self, url: QUrl):
        if url is None or not url.isValid():
            return
        raw = url.toString().strip()
        if not raw:
            return
        if url.scheme().lower() in ("javascript", "vbscript", "data"):
            return
        open_browser = getattr(self.app, "open_web_browser_panel", None)
        bp = getattr(self.app, "browser_panel", None)
        if (
            not callable(open_browser)
            or bp is None
            or not hasattr(bp, "open_browser")
            or (hasattr(bp, "is_available") and not bp.is_available())
        ):
            self.status_label.setText("Internal browser unavailable")
            return
        if url.isLocalFile():
            local_path = Path(url.toLocalFile())
            if local_path.is_file():
                open_browser(file_path=local_path, focus_url=False)
                return
        open_browser(url=raw, focus_url=False, new_tab=True)

    def _local_elements_origin(self):
        if not self.page_elements:
            return None
        origins = {loopback_origin(el["page"]) for el in self.page_elements}
        if None in origins or len(origins) != 1:
            return None
        return next(iter(origins))

    def attach_browser_element(self, element, *, focus=True):
        if not _is_valid_page_element(element):
            return
        key = _element_key(element)
        for idx, existing in enumerate(self.page_elements):
            if _element_key(existing) == key:
                self.page_elements[idx] = element
                break
        else:
            self.page_elements.append(element)
        self.show_chat_view()
        self._refresh_element_attachment()
        if focus:
            self.input_box.setFocus()

    def _remove_browser_element(self, element):
        self.page_elements = [el for el in self.page_elements if el is not element]
        self._refresh_element_attachment()
        self.input_box.setFocus()

    def _clear_browser_elements(self):
        self.page_elements = []
        self._refresh_element_attachment()

    def _refresh_element_attachment(self):
        elements = self.page_elements
        local = self._browser_inbox_origin() is not None

        layout = self.input_container.chips_layout
        while layout.count():
            item = layout.takeAt(0)
            widget = item.widget() if item is not None else None
            if widget is not None:
                widget.setParent(None)
                widget.deleteLater()

        for el in elements:
            el_origin = loopback_origin(el["page"])
            on_click = (
                (lambda _checked=False, o=el_origin: self._edit_project_inbox(o))
                if el_origin
                else (lambda _checked=False: self.input_box.setFocus())
            )
            chip = _ElementChip(
                el,
                on_click=on_click,
                on_remove=lambda _checked=False, target=el: self._remove_browser_element(target),
                parent=self.input_container.chips_container,
            )
            layout.addWidget(chip)

        self.input_container.chips_container.setVisible(bool(elements))
        self.input_container.chips_container.updateGeometry()
        self.input_container.updateGeometry()

        if not self.connected_provider and not self.use_project_inbox and self.stack.currentIndex() == 1:
            self.status_label.setText("Local project handoff" if local else "Choose an agent")

        inbox = self.use_project_inbox or local
        self.model_btn.setVisible(bool(self.connected_provider) and not inbox)
        self.usage_btn.setVisible(bool(self.connected_provider) and not inbox)
        self.send_btn.setText("Stop" if self.busy else ("Send to MCP" if inbox else "Send"))
        self.send_btn.setToolTip("Send to the project's MCP inbox" if inbox else "Send message (Return)")
        self.send_btn.setEnabled(not self._project_sending)
        self.refresh_browser_context()

    def _browser_target(self):
        if not self.browser_context.isChecked() or self.use_project_inbox or self.page_elements:
            return None
        return current_browser_tab(self.app)

    def refresh_browser_context(self, *_args):
        if not hasattr(self, "input_box"):
            return
        tab = None if self.use_project_inbox or self.page_elements else current_browser_tab(self.app)
        self.browser_context.setVisible(tab is not None)
        self.browser_context.setEnabled(not self.busy and not self._project_sending)
        if tab is not None:
            title = tab.view.title().strip() or tab.view.url().host()
            self.browser_context.setToolTip(
                f"{title}\nWhen checked, the selected AI agent receives text from this tab and can navigate it."
            )
        local = self._browser_inbox_origin() is not None
        elements = self.page_elements
        if local:
            placeholder = (
                "What should change about this element?"
                if len(elements) == 1
                else "What should change about these elements?"
            )
        elif elements:
            placeholder = (
                "Ask about this HTML element…"
                if len(elements) == 1
                else "Ask about these HTML elements…"
            )
        elif tab is not None and self.browser_context.isChecked():
            placeholder = "Ask about this page or find something on this site…"
        else:
            placeholder = "Ask about this project…" if self.chat_project else "Ask about this folder or selected item…"
        self.input_box.setPlaceholderText(placeholder)

    def _edit_project_inbox(self, origin=None):
        if origin is None:
            origin = self._local_elements_origin()
        if origin is None:
            return None
        return self._configure_inbox(origin, f"MCP inbox URL for {origin}")

    def _browser_inbox_origin(self):
        if self.chat_project is not None and (self.use_project_inbox or self.connected_provider):
            return None
        return self._local_elements_origin()

    def _configure_inbox(self, key, label):
        saved = self.project_routes.get(key)
        endpoint, accepted = QInputDialog.getText(
            self, "Project MCP Inbox", label,
            text=saved if isinstance(saved, str) else DEFAULT_INBOX_URL,
        )
        if not accepted:
            return None
        endpoint = endpoint.strip()
        if not is_project_inbox(endpoint):
            QMessageBox.warning(self, "Invalid MCP inbox", "Enter a localhost inbox URL including its path.")
            return None
        self.project_routes[key] = endpoint
        try:
            write_json(self.project_routes_path, self.project_routes)
        except OSError:
            pass
        return endpoint

    def _send_project_edit(self, text, elements, origin):
        endpoint = self.project_routes.get(origin)
        if not isinstance(endpoint, str) or not is_project_inbox(endpoint):
            endpoint = self._edit_project_inbox(origin)
        if endpoint is None:
            return
        self._queue_inbox(endpoint, text, elements)

    def _queue_inbox(self, endpoint, text, elements, *, prompt=None):
        self._project_sending = True
        self._refresh_element_attachment()

        def send():
            error = None
            try:
                if prompt is None:
                    queue_project_edit(endpoint, text, elements)
                else:
                    queue_project_prompt(endpoint, prompt)
            except ValueError as exc:
                error = str(exc)
            self.results.put(("project_edit", (text, elements, error)))

        Thread(target=send, name="Project MCP Inbox", daemon=True).start()
        if not self.poll_timer.isActive():
            self.poll_timer.start(60)

    def _send_from_box(self):
        if self._project_sending:
            return
        if self.busy:
            self.stop_active()
            return
        text = self.input_box.toPlainText().strip()
        if not text:
            return
        elements = list(self.page_elements)
        if self.use_project_inbox:
            endpoint = self._project_inbox_url()
            if endpoint is None or not self._project_folders_available():
                return
            snapshot = self._collect_context_snapshot()
            if elements:
                snapshot["selected_webpage_elements"] = elements
            prompt = _build_grounded_prompt(text, snapshot, self.history)
            self._queue_inbox(endpoint, text, elements, prompt=prompt)
            return
        origin = self._browser_inbox_origin()
        if origin:
            self._send_project_edit(text, elements, origin)
            return
        if not self.connected_provider:
            if self.chat_project:
                self.agent_btn.showMenu()
            else:
                self.show_connect_view()
            return
        if (tab := self._browser_target()) is not None:
            self.input_box.clear()
            self._send_browser_message(text, tab)
            return
        if not self._project_folders_available():
            return
        self.input_box.clear()
        self._clear_browser_elements()
        self.send_message(text, page_elements=elements)

    @Slot(object, str, str, object)
    def _perform_browser_action(self, session, action, value, callback):
        try:
            session.perform(action, value, callback)
        except (RuntimeError, ValueError) as exc:
            callback({"error": str(exc), "stopped": True})

    def _send_browser_message(self, text, tab):
        cancel = Event()
        session = BrowserChatSession(self.app, tab, cancel)
        self._browser_turn = session
        self._request_cancel = cancel
        self.busy = True
        self._active_reply_idx = None
        self._append_message("user", text)
        self._active_thought_idx = len(self.messages)
        title = (tab.view.title().strip() or tab.view.url().host())[:120]
        self._append_message("thought", f"Reading {title}…")
        self._refresh_element_attachment()

        provider = self.connected_provider
        model, effort = self.model, self.effort
        results = self.results
        history_key = (tab.tab_id, session.origin)
        history = self._browser_history[-4:] if self._browser_history_tab == history_key else []

        def browser_action(action, value):
            response = SimpleQueue()
            self.browser_action_requested.emit(session, action, value, response.put)
            for _ in range(120):
                if cancel.is_set():
                    return {"stopped": True, "error": "Browser request stopped."}
                try:
                    return response.get(timeout=0.1)
                except Empty:
                    continue
            return {"stopped": True, "error": "The browser did not respond."}

        def worker():
            try:
                first_page = browser_action("read", "")
                if first_page.get("stopped"):
                    raise ValueError(first_page["error"])
                observations = [first_page]
                latest_page = first_page
                with TemporaryDirectory(prefix="file-cleaner-browser-chat-") as browser_dir:
                    for step in range(MAX_ACTIONS + 1):
                        if cancel.is_set():
                            return
                        results.put(("thought_line", f"Sending to {provider['label'].split(' (')[0]}…"))
                        prompt = browser_prompt(text, observations, history, can_act=step < MAX_ACTIONS)
                        proc, error = _start_provider_process(
                            provider, prompt, model=model, effort=effort, browser_dir=browser_dir,
                        )
                        if proc is None:
                            raise ValueError(error or "Could not start AI program.")
                        with self._request_lock:
                            if cancel.is_set():
                                _stop_provider_process(proc, browser_dir)
                            else:
                                self.active_proc = proc
                        try:
                            stdout, stderr = proc.communicate(timeout=90)
                        except subprocess.TimeoutExpired:
                            _stop_provider_process(proc, browser_dir)
                            raise ValueError("The agent timed out while using the browser.") from None
                        finally:
                            with self._request_lock:
                                if self.active_proc is proc:
                                    self.active_proc = None
                        if cancel.is_set():
                            return
                        if proc.returncode != 0:
                            detail = (stderr.strip() or stdout.strip())[:1000]
                            raise ValueError(detail or "The agent could not read the browser tab.")
                        try:
                            action, value = parse_browser_reply(stdout)
                        except ValueError:
                            reply, _ = _extract_reply_and_session(stdout)
                            action, value = parse_browser_reply(reply)
                        if action is None:
                            results.put(("browser_reply", (text, value, history_key)))
                            return
                        if step == MAX_ACTIONS:
                            raise ValueError("The browser reached its action limit before the agent could answer.")
                        results.put(("thought_line", ACTION_LABELS[action] + "…"))
                        observation = browser_action(action, value)
                        if observation.get("stopped"):
                            raise ValueError(observation["error"])
                        if "links" in observation:
                            latest_page.pop("links", None)
                            latest_page = observation
                        observations.append({"action": action, "result": observation})
            except (OSError, ValueError) as exc:
                if not cancel.is_set():
                    results.put(("error", str(exc)))

        Thread(target=worker, name="AI Browser Chat", daemon=True).start()
        self.poll_timer.start(60)

    def _collect_context_snapshot(self):
        if self.chat_project is not None:
            project_editor = self.app.project_editor
            editor = project_editor.current if self.app.project_editor_visible() else None
            snapshot = {
                "project_root": str(self.chat_project.folders[0]),
                "project_folders": list(map(str, self.chat_project.folders)),
                "files_with_unsaved_changes": [
                    str(document.path) for document in project_editor.documents.values()
                    if document.document().isModified()
                ],
            }
            if editor is not None:
                snapshot["active_file"] = str(editor.path)
                snapshot["active_file_has_unsaved_changes"] = editor.document().isModified()
            return snapshot
        path = self.app.path
        selected = self.app.selected_items()
        target_path = path / selected[0].name if (len(selected) == 1 and path is not None) else path
        top_items = []
        if path is not None and self.app.items:
            ranked = sorted(
                self.app.items.values(),
                key=lambda it: (it.size.bytes is not None, it.size.bytes or -1),
                reverse=True,
            )
            for item in ranked[:12]:
                top_items.append({
                    "name": item.name,
                    "kind": item.kind,
                    "size_bytes": item.size.bytes,
                })
        return {
            "current_folder": str(path) if path is not None else None,
            "selected_paths": [str(path / it.name) for it in selected[:10]] if path is not None else [],
            "target_path": str(target_path) if target_path is not None else None,
            "top_items_in_folder": top_items,
        }

    def _project_folders_available(self):
        if self.chat_project is None:
            return True
        unavailable = []
        for folder in self.chat_project.folders:
            try:
                if folder.is_dir() and folder.resolve(strict=True) == folder:
                    continue
            except (OSError, RuntimeError, ValueError):
                pass
            unavailable.append(str(folder))
        if unavailable:
            self._append_message("system", f"Project folders are unavailable. Update the project folders to continue.\n"
                                           + "\n".join(unavailable))
        return not unavailable

    def send_message(self, user_text, *, page_elements=None, page_element=None):
        if not self.connected_provider:
            self.show_connect_view()
            return
        if self.busy or self._project_sending:
            return
        folders = self.chat_project.folders if self.chat_project else ()
        project_root = folders[0] if folders else None
        self.busy = True
        self._active_reply_idx = None
        self.send_btn.setText("Stop")
        self._append_message("user", user_text)
        self._active_thought_idx = len(self.messages)
        self._append_message("thought", "Gathering File Cleaner context…")

        provider = self.connected_provider
        session_id = self.session_id
        model, effort = self.model, self.effort
        snapshot = self._collect_context_snapshot()
        elements = list(page_elements) if page_elements else ([page_element] if page_element is not None else [])
        if len(elements) == 1:
            snapshot["selected_webpage_element"] = elements[0]
        elif len(elements) > 1:
            snapshot["selected_webpage_elements"] = elements
        history_copy = list(self.history)
        results = self.results
        cancel = Event()
        self._request_cancel = cancel

        def worker():
            target = snapshot.get("target_path")
            if target:
                results.put(("thought_line", f"Inspecting {Path(target).name or target}…"))
            try:
                if target:
                    snapshot["inspection"] = tool_inspect_path(target, measure_size=False)
                if snapshot.get("current_folder"):
                    snapshot["storage"] = tool_get_storage_summary(snapshot["current_folder"])
            except Exception:
                pass

            if cancel.is_set():
                return
            results.put(("thought_line", f"Sending to {provider['label'].split(' (')[0]}…"))
            prompt = _build_grounded_prompt(user_text, snapshot, history_copy)
            proc, err = _start_provider_process(provider, prompt, session_id=session_id, folders=folders,
                                                model=model, effort=effort)
            if err or proc is None:
                results.put(("error", err or "Could not start AI program."))
                return
            with self._request_lock:
                if cancel.is_set():
                    _stop_provider_process(proc, project_root)
                else:
                    self.active_proc = proc
            stderr_chunks = []

            def read_stderr():
                if proc.stderr is not None:
                    stderr_chunks.append(proc.stderr.read())

            stderr_thread = Thread(target=read_stderr, name="AI CLI stderr", daemon=True)
            stderr_thread.start()
            streamed_text = []
            final_text = ""
            new_session = None
            raw_chunks = []
            try:
                assert proc.stdout is not None
                for raw_line in proc.stdout:
                    raw_chunks.append(raw_line)
                    for ev_kind, ev_val in _parse_stream_event(raw_line):
                        if ev_kind in ("reported_model", "claude_usage"):
                            results.put((ev_kind, ev_val))
                        elif ev_kind == "session":
                            new_session = ev_val
                        elif ev_kind == "thinking":
                            results.put(("thought_delta", ev_val))
                        elif ev_kind == "tool":
                            results.put(("thought_line", f"🔧 {ev_val}"))
                        elif ev_kind == "text_delta":
                            streamed_text.append(ev_val)
                            results.put(("text_delta", ev_val))
                        elif ev_kind == "text_full":
                            final_text = ev_val
                        elif ev_kind == "result":
                            final_text = ev_val
                proc.wait(timeout=10)
                stderr_thread.join(timeout=1)
                stderr = "".join(stderr_chunks)
                reply = (final_text or "".join(streamed_text)).strip()
                if not reply:
                    reply, parsed_session = _extract_reply_and_session("".join(raw_chunks))
                    if parsed_session:
                        new_session = parsed_session
                if proc.returncode != 0 and not reply:
                    msg = (stderr or f"Exited with code {proc.returncode}").strip()
                    results.put(("error", msg))
                    return
                if not reply:
                    reply = (stderr or "No response returned.").strip()
                results.put(("reply", (user_text, reply, new_session)))
            except subprocess.TimeoutExpired:
                _stop_provider_process(proc, project_root)
                results.put(("error", "Request timed out."))
            except Exception as exc:
                results.put(("error", str(exc)))
            finally:
                with self._request_lock:
                    if self.active_proc is proc:
                        self.active_proc = None

        Thread(target=worker, name="AI Chat", daemon=True).start()
        if not self.poll_timer.isActive():
            self.poll_timer.start(60)

    def _update_active_thought(self, text: str, append_line: bool = True):
        idx = getattr(self, "_active_thought_idx", None)
        if idx is None or not (0 <= idx < len(self.messages)):
            self._active_thought_idx = len(self.messages)
            self._append_message("thought", text)
            return
        _role, existing = self.messages[idx]
        if append_line:
            combined = f"{existing}\n{text}" if existing else text
        else:
            combined = f"{existing}{text}"
        self.messages[idx] = ("thought", combined)
        self._render_transcript()

    def _update_active_reply(self, delta: str):
        idx = getattr(self, "_active_reply_idx", None)
        if idx is None or not (0 <= idx < len(self.messages)):
            self._active_reply_idx = len(self.messages)
            self.messages.append(("ai", delta))
        else:
            _role, existing = self.messages[idx]
            self.messages[idx] = ("ai", existing + delta)
        self._render_transcript()

    def _drop_thinking(self):
        self._active_thought_idx = None

    def _poll_results(self):
        pending_text_deltas = []
        while True:
            try:
                kind, payload = self.results.get_nowait()
            except Empty:
                break
            if kind == "reported_model":
                self.reported_model = payload
                self._update_model_label()
                continue
            if kind == "claude_usage":
                payload["note"] = "Reported " + datetime.now().strftime("%a %H:%M")
                self._receive_usage(self._catalog_key(), payload)
                continue
            if kind == "project_edit":
                text, elements, error = payload
                self._project_sending = False
                if error:
                    self._append_message("system", error)
                else:
                    tags = " ".join(f"<{el['tag']}>" for el in elements)
                    self._append_message("user", f"{text}\n{tags}" if tags else text)
                    self._append_message("system", "Queued in the project’s MCP inbox.")
                    if self.page_elements == elements and self.input_box.toPlainText().strip() == text:
                        self.input_box.clear()
                        self.page_elements = []
                self._refresh_element_attachment()
                continue
            if kind == "thought_line":
                self._update_active_thought(payload, append_line=True)
                continue
            if kind == "thought_delta":
                self._update_active_thought(payload, append_line=False)
                continue
            if kind == "text_delta":
                pending_text_deltas.append(payload)
                continue

            if pending_text_deltas:
                self._update_active_reply("".join(pending_text_deltas))
                pending_text_deltas.clear()

            self._drop_thinking()
            reply_idx = getattr(self, "_active_reply_idx", None)
            self._active_reply_idx = None
            self.busy = False
            self._request_cancel = None
            was_browser_turn = self._browser_turn is not None
            if was_browser_turn:
                self._browser_turn.close()
                self._browser_turn = None
            elif self.chat_project is not None:
                self.app.project_editor.refresh_open_files()
            self._refresh_element_attachment()
            if kind == "browser_reply":
                user_text, reply, history_key = payload
                if history_key != self._browser_history_tab:
                    self._browser_history = []
                    self._browser_history_tab = history_key
                self._browser_history.extend((("User", user_text), ("Assistant", reply)))
                self._browser_history = self._browser_history[-4:]
                self._append_message("ai", reply)
                self._save_current_chat()
            elif kind == "reply":
                user_text, raw_reply, new_session = payload
                reply, proposed_trash = _extract_trash_proposals(raw_reply)
                if new_session:
                    self.session_id = new_session
                self.history.append(("User", user_text))
                self.history.append(("Assistant", reply or raw_reply))
                final_msg = reply or "Ready to move the requested items to Trash."
                if reply_idx is not None and 0 <= reply_idx < len(self.messages):
                    self.messages[reply_idx] = ("ai", final_msg)
                    self._render_transcript()
                else:
                    self._append_message("ai", final_msg)
                if proposed_trash:
                    self._show_pending_trash(proposed_trash)
            else:
                self._append_message("system", f"Error: {payload}")
        if pending_text_deltas:
            self._update_active_reply("".join(pending_text_deltas))
        if not self.busy and not self._project_sending:
            self.poll_timer.stop()

    def stop_active(self):
        with self._request_lock:
            if self._request_cancel is not None:
                self._request_cancel.set()
                self._request_cancel = None
            proc = self.active_proc
            self.active_proc = None
            if proc is not None:
                _stop_provider_process(proc, self._browser_turn or self.chat_project)
        if self._browser_turn is not None:
            self._browser_turn.close()
            self._browser_turn = None
        if self.busy:
            self.results = SimpleQueue()
            self._drop_thinking()
            self._active_reply_idx = None
            self.busy = False
            self._refresh_element_attachment()
            self.poll_timer.stop()
            self._append_message("system", "Stopped.")

    def close(self):
        self.usage_timer.stop()
        self.stop_active()
        self.poll_timer.stop()
