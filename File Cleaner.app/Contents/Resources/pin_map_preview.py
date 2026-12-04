"""Qt raster preview for a shared pin when the Chromium map cannot draw tiles."""

import math
from pathlib import Path

from PySide6.QtCore import QPointF, QStandardPaths, Qt, QUrl
from PySide6.QtGui import QColor, QPainter, QPen, QPixmap
from PySide6.QtNetwork import QNetworkAccessManager, QNetworkDiskCache, QNetworkReply, QNetworkRequest
from PySide6.QtWidgets import QApplication, QHBoxLayout, QLabel, QPushButton, QVBoxLayout, QWidget


class PinMapPreview(QWidget):
    def __init__(self, parent):
        super().__init__(parent)
        self.pin = None
        self.zoom = 16
        self.positions = {}
        self.tiles = {}
        self.pending = set()
        self.failed = set()
        app = QApplication.instance()
        if not hasattr(app, "_pin_tile_network"):
            manager = QNetworkAccessManager(app)
            cache = QNetworkDiskCache(manager)
            root = QStandardPaths.writableLocation(QStandardPaths.StandardLocation.CacheLocation)
            cache.setCacheDirectory(str(Path(root) / "osm-tiles"))
            manager.setCache(cache)
            app._pin_tile_network = manager
        self.network = app._pin_tile_network

        layout = QVBoxLayout(self)
        tools = QHBoxLayout()
        layout.addLayout(tools)
        for label, step in (("−", -1), ("+", 1)):
            button = QPushButton(label)
            button.setAccessibleName("Zoom out" if step < 0 else "Zoom in")
            button.setFixedWidth(32)
            button.clicked.connect(lambda checked=False, delta=step: self._zoom(delta))
            tools.addWidget(button)
        tools.addStretch()
        self.retry = QPushButton("Retry map tiles")
        self.retry.clicked.connect(self._retry)
        self.retry.hide()
        tools.addWidget(self.retry)
        layout.addStretch()
        credit = QLabel('<a href="https://www.openstreetmap.org/copyright">© OpenStreetMap contributors</a>')
        credit.setStyleSheet("background:white;padding:2px 4px")
        credit.setOpenExternalLinks(True)
        layout.addWidget(credit, 0, Qt.AlignmentFlag.AlignRight)

    def set_pin(self, lat, lng):
        if self.pin != (lat, lng):
            self.pin = (lat, lng)
            self._refresh()

    def _zoom(self, delta):
        self.zoom = max(1, min(19, self.zoom + delta))
        self._refresh()

    def _retry(self):
        self.failed.clear()
        self._refresh()

    def resizeEvent(self, event):
        super().resizeEvent(event)
        self._refresh()

    def _refresh(self):
        if self.pin is None:
            return
        lat, lng = self.pin
        count = 2 ** self.zoom
        latitude = math.radians(max(-85.05112878, min(85.05112878, lat)))
        center_x = (lng + 180) / 360 * count * 256
        center_y = (1 - math.asinh(math.tan(latitude)) / math.pi) / 2 * count * 256
        left = round(center_x - self.width() / 2)
        top = round(center_y - self.height() / 2)
        self.positions = {}
        for y in range(max(0, top // 256), min(count, (top + self.height() + 255) // 256)):
            for x in range(left // 256, (left + self.width() + 255) // 256):
                key = (self.zoom, x % count, y)
                self.positions.setdefault(key, []).append((x * 256 - left, y * 256 - top))
        self.tiles = {key: tile for key, tile in self.tiles.items() if key in self.positions}
        self.failed.intersection_update(self.positions)
        for key in self.positions.keys() - self.tiles.keys() - self.pending - self.failed:
            z, x, y = key
            request = QNetworkRequest(QUrl(f"https://tile.openstreetmap.org/{z}/{x}/{y}.png"))
            request.setRawHeader(b"User-Agent", b"FileCleaner/1.0 (desktop location viewer)")
            request.setTransferTimeout(10000)
            reply = self.network.get(request)
            self.pending.add(key)
            reply.setProperty("tileKey", list(key))
            reply.finished.connect(self._received)
            reply.finished.connect(reply.deleteLater)
        self.retry.setVisible(bool(self.failed))
        self.update()

    def _received(self):
        reply = self.sender()
        key = tuple(reply.property("tileKey"))
        self.pending.discard(key)
        if key not in self.positions:
            return
        image = QPixmap()
        if reply.error() == QNetworkReply.NetworkError.NoError and image.loadFromData(reply.readAll()):
            self.tiles[key] = image
        else:
            self.failed.add(key)
            self.retry.show()
        self.update()

    def paintEvent(self, event):
        painter = QPainter(self)
        painter.fillRect(self.rect(), QColor("#e5e9e8"))
        for key, image in self.tiles.items():
            for x, y in self.positions[key]:
                painter.drawPixmap(x, y, image)
        if self.pin is not None:
            painter.setRenderHint(QPainter.RenderHint.Antialiasing)
            painter.setPen(QPen(QColor("white"), 3))
            painter.setBrush(QColor("#007f67"))
            painter.drawEllipse(QPointF(self.width() / 2, self.height() / 2), 8, 8)
        if not self.tiles:
            painter.setPen(QColor("#263332"))
            message = "Waiting for coordinates from WhatsApp…"
            if self.pin is not None:
                message = "Map tiles unavailable" if self.failed else "Loading map…"
            painter.drawText(self.rect().adjusted(0, 48, 0, 0), Qt.AlignmentFlag.AlignCenter, message)
        painter.end()
