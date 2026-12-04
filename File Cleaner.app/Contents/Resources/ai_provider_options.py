"""Model discovery and read-only usage reports from the installed AI providers."""

from contextlib import contextmanager
from datetime import datetime
import json
import re
import subprocess
from threading import Timer


def _output(provider, args, env, cwd):
    result = subprocess.run(
        [provider["executable"], *args], env=env, cwd=cwd, stdin=subprocess.DEVNULL,
        capture_output=True, text=True, errors="replace", timeout=15, check=True,
    )
    return re.sub(r"\x1b\[[0-?]*[ -/]*[@-~]", "", result.stdout).strip()


@contextmanager
def _codex(provider, env, cwd):
    """Read metadata through the same CLI and configuration used by codex exec."""
    with subprocess.Popen(
        [provider["executable"], "app-server"], env=env, cwd=cwd, stdin=subprocess.PIPE,
        stdout=subprocess.PIPE, stderr=subprocess.DEVNULL, text=True, errors="replace",
    ) as proc:
        timeout = Timer(20, proc.kill)
        timeout.daemon = True
        timeout.start()
        sequence = 0

        def call(method, params, notify=False):
            nonlocal sequence
            message = {"method": method, "params": params}
            if not notify:
                sequence += 1
                message["id"] = sequence
            proc.stdin.write(json.dumps(message) + "\n")
            proc.stdin.flush()
            if notify:
                return
            for line in proc.stdout:
                reply = json.loads(line)
                if reply.get("id") == sequence:
                    if "error" in reply:
                        raise ValueError(reply["error"].get("message") or "Codex request failed.")
                    return reply["result"]
            raise OSError("Codex did not return account information.")

        try:
            call("initialize", {"clientInfo": {"name": "file_cleaner", "version": "1"}})
            call("initialized", {}, notify=True)
            yield call
        finally:
            timeout.cancel()
            proc.kill()


def model_catalog(provider, env, cwd):
    """Return choices, active default model, and active default effort."""
    pid = provider["id"]
    models = {}
    default = effort = ""
    if pid == "codex":
        with _codex(provider, env, cwd) as call:
            config = call("config/read", {"cwd": str(cwd) if cwd else None}).get("config", {})
            default = config.get("model") or ""
            effort = config.get("model_reasoning_effort") or ""
            cursor = None
            while True:
                page = call("model/list", {"cursor": cursor, "limit": 100})
                for row in page["data"]:
                    model = row["model"]
                    models[model] = (row.get("displayName") or model,
                                     [level["reasoningEffort"] for level in row["supportedReasoningEfforts"]],
                                     row.get("defaultReasoningEffort") or "")
                    if row.get("isDefault") and not default:
                        default = model
                cursor = page.get("nextCursor")
                if not cursor:
                    break
    elif pid == "agy":
        # The listing contains exact runnable slugs, including each available effort variant.
        for line in _output(provider, ["models"], env, cwd).splitlines():
            fields = line.split(None, 1)
            if len(fields) != 2 or not re.fullmatch(r"[a-z0-9][\w.:-]*", fields[0]):
                continue
            slug, name = fields
            models[slug] = (name.strip(), [], "")
        for slug, (name, _, _) in list(models.items()):
            base, _, level = slug.rpartition("-")
            if level in ("low", "medium", "high", "xhigh", "max"):
                levels = [v for v in ("low", "medium", "high", "xhigh", "max") if f"{base}-{v}" in models]
                models[slug] = (name, levels, level)
        try:
            report = _output(provider, ["-p", "/model"], env, cwd)
            for line in report.splitlines():
                value = re.sub(r"^(?:(?:current|active|selected)\s+)?model\s*:\s*", "", line.strip(), flags=re.I)
                if value == line.strip() and len(report.splitlines()) > 1:
                    continue
                default = next((slug for slug, (name, _, _) in models.items()
                                if value.casefold() in (slug.casefold(), name.casefold())
                                or re.search(rf"(?<![\w-]){re.escape(slug)}(?![\w-])", value, re.I)), "")
                if default:
                    break
        except (OSError, subprocess.SubprocessError):
            pass
    elif pid == "ollama":
        for line in _output(provider, ["list"], env, cwd).splitlines()[1:]:
            if line.strip():
                model = line.split()[0]
                models[model] = (model, [], "")
        default = next(iter(models), "")
    elif pid == "claude":
        models = {alias: (alias.title(), [], "") for alias in ("sonnet", "opus", "haiku")}
        help_text = _output(provider, ["--help"], env, cwd)
        flag = next((line for line in help_text.splitlines() if "--effort " in line), "")
        levels = [v for v in ("low", "medium", "high", "xhigh", "max") if re.search(rf"\b{v}\b", flag)]
        for alias in ("sonnet", "opus"):
            models[alias] = (alias.title(), levels, "")
        default = env.get("ANTHROPIC_MODEL", "")
    elif pid == "gemini":
        models = {alias: (alias.title(), [], "") for alias in ("auto", "pro", "flash")}
        default = env.get("GEMINI_MODEL", "")
    return models, default, effort


def _usage_window(label, used, reset):
    remaining = max(0, min(100, 100 - used)) if isinstance(used, (int, float)) else None
    value = f"{remaining:g}% left" if remaining is not None else ""
    timestamp = reset if isinstance(reset, (int, float)) else None
    return (label, value, timestamp), remaining


def claude_usage(info):
    windows = info.get("unifiedWindows") or {info.get("rateLimitType"): info}
    rows = []
    remaining = None
    for key, data in windows.items():
        if key and isinstance(data, dict):
            value = data.get("utilization")
            label = {"five_hour": "5-hour limit", "seven_day": "Weekly limit"}.get(key, key.replace("_", " ").title())
            row, percent = _usage_window(label, round(value * 100, 1) if isinstance(value, (int, float)) else None,
                                         data.get("resetsAt"))
            if row[1] or row[2]:
                rows.append(row)
                if key == "five_hour" or remaining is None:
                    remaining = percent
    if rows:
        return {"groups": [("", rows)], "remaining": remaining}


def _antigravity_usage(report):
    # The CLI emits one table row per model group and quota window.
    table = re.sub(r"[│|\t]", " ", report)
    records = re.finditer(
        r"^[^\S\n]*(?:(?P<group>[^\n]+?)[^\S\n]+)?"
        r"(?P<window>weekly|(?:five|5)[ -]*h(?:our)?)\s+limit(?:\s+remaining)?[\s:]+"
        r"(?P<value>\d+(?:\.\d+)?\s*%|disabled|unlimited|unavailable)"
        r"(?:\s+(?P<reset>\d{4}-\d{2}-\d{2}T[\d:.]+(?:Z|[+-]\d{2}:\d{2})))?",
        table, re.I | re.M,
    )
    groups = {}
    remaining = None
    group = ""
    for record in records:
        if record["group"]:
            group = " ".join(record["group"].strip(" :").split())
        window = "Weekly limit" if record["window"].lower() == "weekly" else "5h limit"
        raw = record["value"]
        reset = None
        if record["reset"]:
            try:
                reset = datetime.fromisoformat(record["reset"].replace("Z", "+00:00")).timestamp()
            except ValueError:
                pass
        if raw.endswith("%"):
            percent = max(0, min(100, float(raw[:-1])))
            value = f"{percent:g}% left"
            if remaining is None:
                remaining = percent
        else:
            value = raw.capitalize()
        groups.setdefault(group, []).append((window, value, reset))
    return {"groups": list(groups.items()), "remaining": remaining,
            "note": "" if groups else "Antigravity did not report readable usage limits."}


def usage_report(provider, env, cwd):
    if provider["id"] == "agy":
        return _antigravity_usage(_output(provider, ["-p", "/usage"], env, cwd))
    with _codex(provider, env, cwd) as call:
        report = call("account/rateLimits/read", {})
    main = report.get("rateLimits") or {}
    buckets = report.get("rateLimitsByLimitId") or {"Codex": main}
    groups = []
    remaining = None
    for key, bucket in buckets.items():
        if not bucket:
            continue
        rows = []
        for field in ("primary", "secondary"):
            window = bucket.get(field)
            if window:
                mins = window.get("windowDurationMins")
                label = {300: "5-hour limit", 10080: "Weekly limit"}.get(mins, f"{mins}-minute limit" if mins else field.title())
                row, percent = _usage_window(label, window.get("usedPercent"), window.get("resetsAt"))
                if row[1] or row[2]:
                    rows.append(row)
                    if remaining is None or (field == "primary" and key == main.get("limitId")):
                        remaining = percent
        credits = bucket.get("credits") or {}
        if credits.get("unlimited"):
            rows.append(("Credits", "Unlimited", ""))
        elif credits.get("balance") is not None:
            rows.append(("Credits", str(credits["balance"]), ""))
        if rows:
            groups.append(((bucket.get("limitName") or key) if len(buckets) > 1 else "", rows))
    plan = main.get("planType")
    source = f"Your {plan.title()} plan" if isinstance(plan, str) and plan else "Codex"
    return {"source": source, "groups": groups, "remaining": remaining,
            "note": "" if groups else "No account limits or credit balance reported."}
