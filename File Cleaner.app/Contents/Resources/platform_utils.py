"""Cross-platform OS helpers for File Cleaner (macOS, Windows, Linux)."""

from __future__ import annotations

import os
from pathlib import Path
import shutil
import subprocess
import sys
import webbrowser


def open_path(path: str | Path) -> None:
    target = str(path)
    if sys.platform == "darwin":
        subprocess.Popen(["/usr/bin/open", target], stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
    elif sys.platform == "win32":
        os.startfile(target)  # type: ignore[attr-defined]
    else:
        subprocess.Popen(["xdg-open", target], stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)


def open_url(url: str) -> None:
    if sys.platform == "darwin":
        subprocess.Popen(["/usr/bin/open", url], stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
    elif sys.platform == "win32":
        try:
            os.startfile(url)  # type: ignore[attr-defined]
        except OSError:
            webbrowser.open(url)
    else:
        if shutil.which("xdg-open"):
            subprocess.Popen(["xdg-open", url], stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
        else:
            webbrowser.open(url)


def reveal_in_file_manager(paths: str | Path | list[str | Path]) -> None:
    if isinstance(paths, (str, Path)):
        items = [Path(paths)]
    else:
        items = [Path(p) for p in paths]
    if not items:
        return

    if sys.platform == "darwin":
        subprocess.Popen(
            ["/usr/bin/open", "-R", *map(str, items)],
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
        )
    elif sys.platform == "win32":
        for item in items[:5]:
            subprocess.Popen(
                ["explorer", f"/select,{os.path.normpath(str(item))}"],
                stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL,
            )
    else:
        seen_parents: set[Path] = set()
        for item in items[:5]:
            parent = item if item.is_dir() else item.parent
            if parent in seen_parents:
                continue
            seen_parents.add(parent)
            subprocess.Popen(
                ["xdg-open", str(parent)],
                stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL,
            )


def open_in_terminal(target: str | Path) -> None:
    directory = Path(target)
    if directory.is_file():
        directory = directory.parent
    dir_str = str(directory)

    if sys.platform == "darwin":
        subprocess.Popen(
            ["/usr/bin/open", "-a", "Terminal", dir_str],
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
        )
    elif sys.platform == "win32":
        if shutil.which("wt"):
            subprocess.Popen(["wt", "-d", dir_str], stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
        else:
            subprocess.Popen(
                ["cmd", "/c", "start", "powershell", "-NoExit", "-Command", f"Set-Location -LiteralPath '{dir_str}'"],
                stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL,
            )
    else:
        candidates = [
            (["x-terminal-emulator"], {"cwd": dir_str}),
            (["gnome-terminal", f"--working-directory={dir_str}"], {}),
            (["konsole", "--workdir", dir_str], {}),
            (["xfce4-terminal", f"--working-directory={dir_str}"], {}),
            (["xterm"], {"cwd": dir_str}),
        ]
        for cmd, kwargs in candidates:
            if shutil.which(cmd[0]):
                subprocess.Popen(cmd, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, **kwargs)
                return


def move_to_trash_windows(paths: list[Path]) -> tuple[bool, str]:
    """Move files to the Windows Recycle Bin using SHFileOperationW."""
    import ctypes
    from ctypes import wintypes

    FO_DELETE = 3
    FOF_SILENT = 0x0004
    FOF_NOCONFIRMATION = 0x0010
    FOF_ALLOWUNDO = 0x0040
    FOF_NOERRORUI = 0x0400

    class SHFILEOPSTRUCTW(ctypes.Structure):
        _fields_ = [
            ("hwnd", wintypes.HWND),
            ("wFunc", wintypes.UINT),
            ("pFrom", wintypes.LPCWSTR),
            ("pTo", wintypes.LPCWSTR),
            ("fFlags", wintypes.WORD),
            ("fAnyOperationsAborted", wintypes.BOOL),
            ("hNameMappings", ctypes.c_void_p),
            ("lpszProgressTitle", wintypes.LPCWSTR),
        ]

    joined = "\0".join(os.path.normpath(str(p)) for p in paths) + "\0\0"
    op = SHFILEOPSTRUCTW()
    op.wFunc = FO_DELETE
    op.pFrom = joined
    op.fFlags = FOF_ALLOWUNDO | FOF_NOCONFIRMATION | FOF_NOERRORUI | FOF_SILENT
    res = ctypes.windll.shell32.SHFileOperationW(ctypes.byref(op))  # type: ignore[attr-defined]
    if res != 0 or op.fAnyOperationsAborted:
        return False, f"Recycle Bin operation failed (code {res})."
    return True, ""


def move_to_trash_linux(paths: list[Path]) -> tuple[bool, str]:
    """Move files to the FreeDesktop Trash via gio or trash-put."""
    if shutil.which("gio"):
        proc = subprocess.run(["gio", "trash", *map(str, paths)], capture_output=True, text=True)
        if proc.returncode == 0:
            return True, ""
        return False, (proc.stderr or proc.stdout or "gio trash failed").strip()
    if shutil.which("trash-put"):
        proc = subprocess.run(["trash-put", *map(str, paths)], capture_output=True, text=True)
        if proc.returncode == 0:
            return True, ""
        return False, (proc.stderr or proc.stdout or "trash-put failed").strip()
    return False, "No trash utility found (install glib2/gio or trash-cli)."
