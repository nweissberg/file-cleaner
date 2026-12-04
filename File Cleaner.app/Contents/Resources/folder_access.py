"""Remember read-only access to explicitly selected folders across macOS, Windows, and Linux."""

import ctypes
from hashlib import sha256
import os
from pathlib import Path
import sys

from scan_cache import read_json, write_json


RESULT = ctypes.CFUNCTYPE(None, ctypes.c_char_p, ctypes.c_char_p)


class FolderAccess:
    def __init__(self, directory):
        self.directory = Path(directory)
        self.on_selected = None
        self.restored_paths: list[Path] = []
        self.choose_native = None
        self.restore_native = None
        self.close_native = None

        if sys.platform == "darwin":
            try:
                library = ctypes.CDLL(None)
                self.choose_native = library.chooseFolderAccess
                self.restore_native = library.restoreFolderAccess
                self.close_native = library.closeFolderAccess
            except (AttributeError, OSError):
                self.choose_native = None
                return
            self.restore_native.argtypes = [ctypes.c_char_p, RESULT]
            self.restore_native.restype = None
            self.choose_native.argtypes = [ctypes.c_char_p]
            self.choose_native.restype = ctypes.c_int
            self.close_native.argtypes = []
            self.close_native.restype = None

            for token_file in self.directory.glob("*.json"):
                bookmark = read_json(token_file)
                if not isinstance(bookmark, str) or not bookmark.isascii() or "\x00" in bookmark:
                    continue

                @RESULT
                def refresh(_path, replacement):
                    if replacement:
                        try:
                            write_json(token_file, replacement.decode("ascii"))
                        except OSError:
                            # Keep the previous bookmark so a later launch can retry.
                            pass

                self.restore_native(bookmark.encode("ascii"), refresh)
            return

        # Windows / Linux: restore persisted folder paths and prune missing/unreadable ones.
        self.directory.mkdir(parents=True, exist_ok=True)
        for token_file in sorted(self.directory.glob("*.json")):
            saved = read_json(token_file)
            if not isinstance(saved, str) or not saved:
                continue
            cand = Path(saved)
            if cand.is_dir() and os.access(cand, os.R_OK):
                self.restored_paths.append(cand)

    def choose(self, start, on_selected):
        if self.on_selected is not None:
            return
        if self.choose_native is not None:
            self.on_selected = on_selected
            if not self.choose_native(os.fsencode(start)):
                self.on_selected = None
            return

        # Windows / Linux fallback using Qt's native directory dialog.
        from PySide6.QtWidgets import QFileDialog

        start_dir = str(start) if start and Path(start).is_dir() else str(Path.home())
        picked = QFileDialog.getExistingDirectory(None, "Choose Folder", start_dir)
        if picked:
            resolved = str(Path(picked).resolve())
            self.save(resolved, resolved)
            if on_selected is not None:
                on_selected(resolved, resolved)

    def receive_selection(self, path, bookmark):
        on_selected, self.on_selected = self.on_selected, None
        if path is not None and on_selected is not None:
            on_selected(path, bookmark)

    def save(self, path, bookmark):
        self.directory.mkdir(parents=True, exist_ok=True)
        name = sha256(os.fsencode(path)).hexdigest()
        write_json(self.directory / f"{name}.json", bookmark)

    def close(self):
        if self.close_native is not None:
            self.close_native()
        self.on_selected = None
