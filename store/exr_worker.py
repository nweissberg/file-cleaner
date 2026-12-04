"""Run the signed EXR decoder with an already-open input descriptor."""

from concurrent.futures import ThreadPoolExecutor
import os
from pathlib import Path
import subprocess
import tempfile

from PySide6.QtCore import QTimer
from PySide6.QtGui import QPixmap

_workers = ThreadPoolExecutor(max_workers=2, thread_name_prefix="Store EXR")


def _decode(path, data, max_dim):
    tool = Path(__file__).resolve().parents[1] / "Helpers" / "File Cleaner EXR"
    try:
        with tempfile.TemporaryDirectory(prefix="file-cleaner-exr-") as directory:
            output = Path(directory) / "preview.png"
            if data is not None:
                path = Path(directory) / "source.exr"
                path.write_bytes(data)
            fd = os.open(path, os.O_RDONLY | os.O_NONBLOCK)
            with os.fdopen(fd, "rb") as source:
                result = subprocess.run(
                    [tool, output, str(max_dim)], stdin=source, timeout=12,
                    stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, check=False,
                )
            if result.returncode == 0:
                return output.read_bytes()
    except (OSError, subprocess.SubprocessError):
        pass
    return None


class EXRPreview:
    def __init__(self, parent):
        self._task = None
        self._timer = QTimer(parent)
        self._timer.setInterval(35)

    def cancel(self):
        if self._task is not None:
            self._task.cancel()
            self._task = None
            self._timer.stop()
            self._timer.timeout.disconnect()

    def load(self, path, max_dim, on_finished, data=None):
        self.cancel()
        self._task = _workers.submit(_decode, path, bytes(data) if data is not None else None, max_dim)

        def finish():
            if not self._task.done():
                return
            payload = self._task.result()
            self.cancel()
            pixmap = QPixmap()
            if payload:
                pixmap.loadFromData(payload)
            on_finished(pixmap)

        self._timer.timeout.connect(finish)
        self._timer.start()
