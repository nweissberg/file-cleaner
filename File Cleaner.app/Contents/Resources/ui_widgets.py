"""Shared responsive icon-button widgets, crisp vector UI icons, and resize splitter handles."""

from __future__ import annotations

import math
import os
from pathlib import Path
import re

from PySide6.QtCore import (
    QEvent,
    QMimeData,
    QObject,
    QPoint,
    QPointF,
    QRectF,
    QSize,
    Qt,
    QTimer,
    QUrl,
    Signal,
)
from PySide6.QtGui import (
    QColor,
    QDrag,
    QFont,
    QFontMetrics,
    QIcon,
    QImageReader,
    QMouseEvent,
    QPainter,
    QPainterPath,
    QPen,
    QPixmap,
    QWheelEvent,
)
from PySide6.QtWidgets import (
    QApplication,
    QHBoxLayout,
    QLineEdit,
    QPushButton,
    QSizePolicy,
    QSplitter,
    QSplitterHandle,
    QTabBar,
    QToolButton,
    QWidget,
)


def natural_name(name: str):
    return tuple(int(part) if index % 2 else part for index, part in
                 enumerate(re.split(r"([0-9]+)", name.casefold())))


def make_ui_icon(name: str, color: str | QColor, size: int = 15) -> QIcon:
    """Draw a crisp 2x Retina vector icon tinted to the given color."""
    dpr = 2
    px = max(12, int(size))
    pixmap = QPixmap(px * dpr, px * dpr)
    pixmap.setDevicePixelRatio(dpr)
    pixmap.fill(Qt.GlobalColor.transparent)

    painter = QPainter(pixmap)
    painter.setRenderHint(QPainter.RenderHint.Antialiasing)

    qcolor = color if isinstance(color, QColor) else QColor(color)
    # Normalize drawing onto a 16x16 logical coordinate space
    scale = px / 16.0
    painter.scale(scale, scale)

    stroke = QPen(
        qcolor,
        1.55,
        Qt.PenStyle.SolidLine,
        Qt.PenCapStyle.RoundCap,
        Qt.PenJoinStyle.RoundJoin,
    )
    thin = QPen(
        qcolor,
        1.3,
        Qt.PenStyle.SolidLine,
        Qt.PenCapStyle.RoundCap,
        Qt.PenJoinStyle.RoundJoin,
    )
    painter.setPen(stroke)
    painter.setBrush(Qt.BrushStyle.NoBrush)

    if name == "back":
        painter.drawLine(QPointF(10.0, 3.5), QPointF(5.5, 8.0))
        painter.drawLine(QPointF(5.5, 8.0), QPointF(10.0, 12.5))

    elif name == "forward":
        painter.drawLine(QPointF(6.0, 3.5), QPointF(10.5, 8.0))
        painter.drawLine(QPointF(10.5, 8.0), QPointF(6.0, 12.5))

    elif name == "up":
        painter.drawLine(QPointF(8.0, 12.8), QPointF(8.0, 3.6))
        painter.drawLine(QPointF(4.2, 7.2), QPointF(8.0, 3.4))
        painter.drawLine(QPointF(11.8, 7.2), QPointF(8.0, 3.4))

    elif name == "folder_choose" or name == "folder":
        path = QPainterPath()
        path.moveTo(2.0, 4.2)
        path.lineTo(6.3, 4.2)
        path.lineTo(7.7, 5.7)
        path.lineTo(13.8, 5.7)
        path.quadTo(14.3, 5.7, 14.3, 6.4)
        path.lineTo(14.3, 12.3)
        path.quadTo(14.3, 13.0, 13.6, 13.0)
        path.lineTo(2.4, 13.0)
        path.quadTo(1.7, 13.0, 1.7, 12.3)
        path.lineTo(1.7, 4.9)
        path.quadTo(1.7, 4.2, 2.0, 4.2)
        painter.drawPath(path)

    elif name == "refresh" or name == "rescan":
        painter.drawArc(QRectF(2.8, 2.8, 10.4, 10.4), 35 * 16, 295 * 16)
        painter.drawLine(QPointF(12.6, 3.0), QPointF(13.1, 6.1))
        painter.drawLine(QPointF(10.0, 5.7), QPointF(13.1, 6.1))

    elif name == "stop":
        painter.setBrush(qcolor)
        painter.setPen(Qt.PenStyle.NoPen)
        painter.drawRoundedRect(QRectF(4.0, 4.0, 8.0, 8.0), 1.8, 1.8)

    elif name == "browser" or name == "web":
        painter.drawEllipse(QRectF(2.2, 2.2, 11.6, 11.6))
        painter.setPen(thin)
        painter.drawEllipse(QRectF(5.2, 2.2, 5.6, 11.6))
        painter.drawLine(QPointF(2.4, 8.0), QPointF(13.6, 8.0))

    elif name == "ai" or name == "sparkle" or name == "agent_profile":
        path = QPainterPath()
        path.moveTo(8.0, 1.8)
        path.quadTo(8.2, 7.6, 14.2, 8.0)
        path.quadTo(8.2, 8.4, 8.0, 14.2)
        path.quadTo(7.8, 8.4, 1.8, 8.0)
        path.quadTo(7.8, 7.6, 8.0, 1.8)
        painter.setPen(Qt.PenStyle.NoPen)
        painter.setBrush(qcolor)
        painter.drawPath(path)

    elif name == "trash":
        painter.drawLine(QPointF(3.0, 4.6), QPointF(13.0, 4.6))
        painter.drawLine(QPointF(6.0, 4.6), QPointF(6.5, 2.6))
        painter.drawLine(QPointF(6.5, 2.6), QPointF(9.5, 2.6))
        painter.drawLine(QPointF(9.5, 2.6), QPointF(10.0, 4.6))
        painter.drawRoundedRect(QRectF(4.1, 4.6, 7.8, 8.9), 1.4, 1.4)
        painter.setPen(thin)
        painter.drawLine(QPointF(6.6, 7.2), QPointF(6.6, 11.2))
        painter.drawLine(QPointF(9.4, 7.2), QPointF(9.4, 11.2))

    elif name == "finder" or name == "reveal" or name == "open_ext":
        painter.drawRoundedRect(QRectF(2.4, 4.6, 8.6, 8.6), 1.8, 1.8)
        painter.drawLine(QPointF(8.0, 8.0), QPointF(13.5, 2.5))
        painter.drawLine(QPointF(9.4, 2.5), QPointF(13.5, 2.5))
        painter.drawLine(QPointF(13.5, 2.5), QPointF(13.5, 6.6))

    elif name == "settings":
        painter.drawEllipse(QRectF(5.6, 5.6, 4.8, 4.8))
        for deg in range(0, 360, 45):
            rad = math.radians(deg)
            x1 = 8.0 + 4.3 * math.cos(rad)
            y1 = 8.0 + 4.3 * math.sin(rad)
            x2 = 8.0 + 6.1 * math.cos(rad)
            y2 = 8.0 + 6.1 * math.sin(rad)
            painter.drawLine(QPointF(x1, y1), QPointF(x2, y2))

    elif name == "lock" or name == "access":
        painter.drawRoundedRect(QRectF(3.4, 7.2, 9.2, 6.4), 1.6, 1.6)
        painter.drawArc(QRectF(5.2, 2.6, 5.6, 7.2), 0, 180 * 16)

    elif name == "profile":
        painter.drawEllipse(QRectF(5.5, 2.5, 5.0, 5.0))
        path = QPainterPath()
        path.moveTo(2.8, 13.5)
        path.quadTo(3.4, 9.4, 8.0, 9.4)
        path.quadTo(12.6, 9.4, 13.2, 13.5)
        painter.drawPath(path)

    elif name == "switch":
        painter.drawLine(QPointF(3.0, 5.5), QPointF(12.8, 5.5))
        painter.drawLine(QPointF(10.0, 3.0), QPointF(12.8, 5.5))
        painter.drawLine(QPointF(10.0, 8.0), QPointF(12.8, 5.5))
        painter.drawLine(QPointF(13.0, 10.7), QPointF(3.2, 10.7))
        painter.drawLine(QPointF(6.0, 8.2), QPointF(3.2, 10.7))
        painter.drawLine(QPointF(6.0, 13.2), QPointF(3.2, 10.7))

    elif name == "new_chat" or name == "plus":
        painter.drawLine(QPointF(8.0, 3.2), QPointF(8.0, 12.8))
        painter.drawLine(QPointF(3.2, 8.0), QPointF(12.8, 8.0))

    elif name == "close" or name == "dismiss" or name == "cancel":
        painter.drawLine(QPointF(4.0, 4.0), QPointF(12.0, 12.0))
        painter.drawLine(QPointF(12.0, 4.0), QPointF(4.0, 12.0))

    elif name == "send":
        path = QPainterPath()
        path.moveTo(2.3, 8.0)
        path.lineTo(13.7, 2.8)
        path.lineTo(10.2, 13.5)
        path.lineTo(7.4, 9.2)
        path.closeSubpath()
        painter.drawPath(path)
        painter.drawLine(QPointF(7.4, 9.2), QPointF(13.4, 3.0))

    elif name == "connect":
        painter.drawLine(QPointF(6.2, 9.8), QPointF(9.8, 6.2))
        painter.drawArc(QRectF(2.2, 6.4, 5.4, 5.4), 135 * 16, 180 * 16)
        painter.drawArc(QRectF(8.4, 4.2, 5.4, 5.4), -45 * 16, 180 * 16)

    elif name == "totp" or name == "key":
        painter.drawArc(QRectF(2.2, 2.2, 11.6, 11.6), 45 * 16, 285 * 16)
        painter.drawLine(QPointF(12.2, 2.5), QPointF(13.2, 5.2))
        painter.drawLine(QPointF(10.4, 4.7), QPointF(13.2, 5.2))
        painter.setPen(thin)
        painter.drawLine(QPointF(8.0, 5.0), QPointF(8.0, 8.2))
        painter.drawLine(QPointF(8.0, 8.2), QPointF(10.3, 9.6))

    elif name == "chip_safe" or name == "shield":
        path = QPainterPath()
        path.moveTo(8.0, 2.0)
        path.lineTo(13.2, 4.1)
        path.lineTo(13.2, 8.2)
        path.quadTo(13.2, 12.0, 8.0, 14.0)
        path.quadTo(2.8, 12.0, 2.8, 8.2)
        path.lineTo(2.8, 4.1)
        path.closeSubpath()
        painter.drawPath(path)
        painter.setPen(thin)
        painter.drawLine(QPointF(5.6, 8.2), QPointF(7.3, 9.9))
        painter.drawLine(QPointF(7.3, 9.9), QPointF(10.6, 6.4))

    elif name == "chip_explain" or name == "info":
        painter.drawEllipse(QRectF(2.3, 2.3, 11.4, 11.4))
        painter.drawLine(QPointF(8.0, 7.2), QPointF(8.0, 11.2))
        painter.setPen(Qt.PenStyle.NoPen)
        painter.setBrush(qcolor)
        painter.drawEllipse(QRectF(7.1, 4.5, 1.8, 1.8))

    elif name == "chip_hogs" or name == "sort_size":
        painter.drawLine(QPointF(3.5, 12.8), QPointF(3.5, 8.6))
        painter.drawLine(QPointF(8.0, 12.8), QPointF(8.0, 3.4))
        painter.drawLine(QPointF(12.5, 12.8), QPointF(12.5, 6.2))

    elif name == "sort_type" or name == "grid":
        painter.drawRoundedRect(QRectF(2.5, 2.5, 4.5, 4.5), 1.0, 1.0)
        painter.drawRoundedRect(QRectF(9.0, 2.5, 4.5, 4.5), 1.0, 1.0)
        painter.drawRoundedRect(QRectF(2.5, 9.0, 4.5, 4.5), 1.0, 1.0)
        painter.drawRoundedRect(QRectF(9.0, 9.0, 4.5, 4.5), 1.0, 1.0)

    elif name == "sort_name":
        painter.drawLine(QPointF(3.0, 4.5), QPointF(12.8, 4.5))
        painter.drawLine(QPointF(3.0, 8.0), QPointF(10.2, 8.0))
        painter.drawLine(QPointF(3.0, 11.5), QPointF(7.4, 11.5))

    elif name == "preview" or name == "eye":
        path = QPainterPath()
        path.moveTo(1.8, 8.0)
        path.quadTo(8.0, 2.6, 14.2, 8.0)
        path.quadTo(8.0, 13.4, 1.8, 8.0)
        painter.drawPath(path)
        painter.drawEllipse(QRectF(6.2, 6.2, 3.6, 3.6))

    elif name == "code" or name == "html":
        painter.drawLine(QPointF(5.5, 4.5), QPointF(2.2, 8.0))
        painter.drawLine(QPointF(2.2, 8.0), QPointF(5.5, 11.5))
        painter.drawLine(QPointF(10.5, 4.5), QPointF(13.8, 8.0))
        painter.drawLine(QPointF(13.8, 8.0), QPointF(10.5, 11.5))
        painter.setPen(thin)
        painter.drawLine(QPointF(9.0, 3.4), QPointF(7.0, 12.6))

    elif name == "terminal":
        painter.drawRoundedRect(QRectF(2.0, 2.8, 12.0, 10.4), 2.0, 2.0)
        painter.drawLine(QPointF(4.6, 6.2), QPointF(7.0, 8.2))
        painter.drawLine(QPointF(7.0, 8.2), QPointF(4.6, 10.2))
        painter.drawLine(QPointF(8.4, 10.2), QPointF(11.4, 10.2))

    elif name == "beautify":
        painter.drawLine(QPointF(3.0, 13.0), QPointF(10.2, 5.8))
        painter.setPen(thin)
        painter.drawLine(QPointF(11.6, 2.2), QPointF(11.6, 4.6))
        painter.drawLine(QPointF(10.4, 3.4), QPointF(12.8, 3.4))
        painter.drawLine(QPointF(6.2, 2.6), QPointF(6.2, 4.4))
        painter.drawLine(QPointF(5.3, 3.5), QPointF(7.1, 3.5))

    elif name == "wrap":
        painter.drawLine(QPointF(2.5, 4.2), QPointF(13.2, 4.2))
        painter.drawLine(QPointF(2.5, 8.0), QPointF(11.4, 8.0))
        painter.drawArc(QRectF(9.2, 8.0, 4.0, 4.2), -90 * 16, 180 * 16)
        painter.drawLine(QPointF(8.6, 12.2), QPointF(11.4, 12.2))
        painter.drawLine(QPointF(10.0, 10.6), QPointF(8.4, 12.2))
        painter.drawLine(QPointF(10.0, 13.8), QPointF(8.4, 12.2))

    elif name == "contents" or name == "list":
        painter.drawLine(QPointF(5.5, 4.5), QPointF(13.2, 4.5))
        painter.drawLine(QPointF(5.5, 8.0), QPointF(13.2, 8.0))
        painter.drawLine(QPointF(5.5, 11.5), QPointF(13.2, 11.5))
        painter.setPen(Qt.PenStyle.NoPen)
        painter.setBrush(qcolor)
        for y in (3.7, 7.2, 10.7):
            painter.drawEllipse(QRectF(2.2, y, 1.7, 1.7))

    elif name == "cube_3d":
        painter.drawLine(QPointF(8.0, 2.0), QPointF(13.4, 5.0))
        painter.drawLine(QPointF(13.4, 5.0), QPointF(13.4, 11.0))
        painter.drawLine(QPointF(13.4, 11.0), QPointF(8.0, 14.0))
        painter.drawLine(QPointF(8.0, 14.0), QPointF(2.6, 11.0))
        painter.drawLine(QPointF(2.6, 11.0), QPointF(2.6, 5.0))
        painter.drawLine(QPointF(2.6, 5.0), QPointF(8.0, 2.0))
        painter.setPen(thin)
        painter.drawLine(QPointF(2.6, 5.0), QPointF(8.0, 8.0))
        painter.drawLine(QPointF(13.4, 5.0), QPointF(8.0, 8.0))
        painter.drawLine(QPointF(8.0, 8.0), QPointF(8.0, 14.0))

    elif name == "save" or name == "allow" or name == "check":
        painter.drawLine(QPointF(3.0, 8.4), QPointF(6.5, 11.9))
        painter.drawLine(QPointF(6.5, 11.9), QPointF(13.2, 4.4))

    elif name == "block":
        painter.drawEllipse(QRectF(2.5, 2.5, 11.0, 11.0))
        painter.drawLine(QPointF(4.4, 11.6), QPointF(11.6, 4.4))

    elif name == "reset" or name == "undo":
        painter.drawArc(QRectF(3.2, 3.6, 9.8, 9.4), -125 * 16, 260 * 16)
        painter.drawLine(QPointF(3.4, 4.4), QPointF(3.4, 7.6))
        painter.drawLine(QPointF(3.4, 7.6), QPointF(6.6, 7.6))

    elif name == "select_dups":
        painter.drawRoundedRect(QRectF(2.4, 2.4, 7.2, 7.2), 1.4, 1.4)
        painter.drawRoundedRect(QRectF(6.4, 6.4, 7.2, 7.2), 1.4, 1.4)

    elif name == "expand":
        painter.drawLine(QPointF(4.2, 5.6), QPointF(8.0, 2.4))
        painter.drawLine(QPointF(11.8, 5.6), QPointF(8.0, 2.4))
        painter.drawLine(QPointF(4.2, 10.4), QPointF(8.0, 13.6))
        painter.drawLine(QPointF(11.8, 10.4), QPointF(8.0, 13.6))

    elif name == "update":
        painter.drawEllipse(QRectF(2.2, 2.2, 11.6, 11.6))
        painter.drawLine(QPointF(8.0, 11.0), QPointF(8.0, 5.2))
        painter.drawLine(QPointF(5.4, 7.8), QPointF(8.0, 5.2))
        painter.drawLine(QPointF(10.6, 7.8), QPointF(8.0, 5.2))

    elif name == "bell":
        painter.drawArc(QRectF(7.0, 1.8, 2.0, 2.0), 0, 180 * 16)
        bell = QPainterPath()
        bell.moveTo(4.2, 7.2)
        bell.quadTo(4.2, 3.6, 8.0, 3.6)
        bell.quadTo(11.8, 3.6, 11.8, 7.2)
        bell.lineTo(12.2, 10.0)
        bell.quadTo(12.5, 11.4, 13.4, 11.8)
        bell.lineTo(2.6, 11.8)
        bell.quadTo(3.5, 11.4, 3.8, 10.0)
        bell.closeSubpath()
        painter.drawPath(bell)
        painter.setPen(thin)
        painter.drawArc(QRectF(6.3, 10.9, 3.4, 2.9), 195 * 16, 150 * 16)

    elif name == "bell_off":
        painter.drawArc(QRectF(7.0, 1.8, 2.0, 2.0), 0, 180 * 16)
        bell = QPainterPath()
        bell.moveTo(4.2, 7.2)
        bell.quadTo(4.2, 3.6, 8.0, 3.6)
        bell.quadTo(11.8, 3.6, 11.8, 7.2)
        bell.lineTo(12.2, 10.0)
        bell.quadTo(12.5, 11.4, 13.4, 11.8)
        bell.lineTo(2.6, 11.8)
        bell.quadTo(3.5, 11.4, 3.8, 10.0)
        bell.closeSubpath()
        painter.drawPath(bell)
        painter.setPen(thin)
        painter.drawArc(QRectF(6.3, 10.9, 3.4, 2.9), 195 * 16, 150 * 16)
        painter.setPen(stroke)
        painter.drawLine(QPointF(2.8, 2.8), QPointF(13.2, 13.2))

    elif name == "pip":
        painter.drawRoundedRect(QRectF(1.8, 2.6, 12.4, 10.8), 1.8, 1.8)
        painter.setBrush(qcolor)
        painter.setPen(Qt.PenStyle.NoPen)
        painter.drawRoundedRect(QRectF(7.6, 7.6, 5.2, 4.2), 1.0, 1.0)

    elif name == "pip_dock":
        painter.drawRoundedRect(QRectF(1.8, 2.6, 12.4, 10.8), 1.8, 1.8)
        painter.drawLine(QPointF(10.8, 10.2), QPointF(5.6, 5.8))
        painter.drawLine(QPointF(5.6, 5.8), QPointF(8.8, 5.8))
        painter.drawLine(QPointF(5.6, 5.8), QPointF(5.6, 8.8))

    elif name == "search" or name == "filter":
        painter.drawEllipse(QRectF(2.4, 2.4, 8.4, 8.4))
        painter.drawLine(QPointF(9.8, 9.8), QPointF(13.5, 13.5))

    elif name == "menu" or name == "bars":
        painter.drawLine(QPointF(2.6, 4.4), QPointF(13.4, 4.4))
        painter.drawLine(QPointF(2.6, 8.0), QPointF(13.4, 8.0))
        painter.drawLine(QPointF(2.6, 11.6), QPointF(13.4, 11.6))

    elif name == "more" or name == "dots_vertical":
        painter.setPen(Qt.PenStyle.NoPen)
        painter.setBrush(qcolor)
        for cy in (3.6, 8.0, 12.4):
            painter.drawEllipse(QRectF(6.9, cy - 1.1, 2.2, 2.2))

    elif name == "play":
        tri = QPainterPath()
        tri.moveTo(4.6, 3.0)
        tri.lineTo(12.8, 8.0)
        tri.lineTo(4.6, 13.0)
        tri.closeSubpath()
        painter.setPen(Qt.PenStyle.NoPen)
        painter.setBrush(qcolor)
        painter.drawPath(tri)

    elif name == "pause":
        painter.setPen(Qt.PenStyle.NoPen)
        painter.setBrush(qcolor)
        painter.drawRoundedRect(QRectF(4.0, 3.1, 2.7, 9.8), 0.7, 0.7)
        painter.drawRoundedRect(QRectF(9.3, 3.1, 2.7, 9.8), 0.7, 0.7)

    elif name in ("volume", "volume_high", "volume_med", "volume_low", "volume_muted"):
        body = QPainterPath()
        body.moveTo(2.2, 6.1)
        body.lineTo(5.0, 6.1)
        body.lineTo(8.3, 3.4)
        body.lineTo(8.3, 12.6)
        body.lineTo(5.0, 9.9)
        body.lineTo(2.2, 9.9)
        body.closeSubpath()
        painter.setPen(Qt.PenStyle.NoPen)
        painter.setBrush(qcolor)
        painter.drawPath(body)
        painter.setBrush(Qt.BrushStyle.NoBrush)
        if name == "volume_muted":
            painter.setPen(thin)
            painter.drawLine(QPointF(10.3, 6.1), QPointF(13.7, 9.9))
            painter.drawLine(QPointF(13.7, 6.1), QPointF(10.3, 9.9))
        elif name == "volume_med":
            painter.setPen(thin)
            painter.drawArc(QRectF(6.0, 5.7, 4.6, 4.6), -48 * 16, 96 * 16)
        elif name in ("volume", "volume_high"):
            painter.setPen(thin)
            painter.drawArc(QRectF(6.0, 5.7, 4.6, 4.6), -48 * 16, 96 * 16)
            painter.drawArc(QRectF(3.8, 3.5, 9.0, 9.0), -50 * 16, 100 * 16)

    elif name == "incognito":
        # Classic incognito hat + glasses silhouette
        hat = QPainterPath()
        hat.moveTo(4.4, 6.4)
        hat.lineTo(5.6, 2.5)
        hat.lineTo(10.4, 2.5)
        hat.lineTo(11.6, 6.4)
        hat.closeSubpath()
        painter.setBrush(qcolor)
        painter.setPen(Qt.PenStyle.NoPen)
        painter.drawPath(hat)
        painter.setBrush(Qt.BrushStyle.NoBrush)
        painter.setPen(stroke)
        painter.drawLine(QPointF(1.8, 6.6), QPointF(14.2, 6.6))
        painter.drawEllipse(QRectF(2.8, 8.6, 4.4, 4.4))
        painter.drawEllipse(QRectF(8.8, 8.6, 4.4, 4.4))
        painter.drawLine(QPointF(7.2, 10.6), QPointF(8.8, 10.6))

    else:
        painter.drawEllipse(QRectF(4.5, 4.5, 7.0, 7.0))

    painter.end()
    return QIcon(pixmap)


def workspace_tab_styles(colors):
    c = colors
    return f"""
        #WorkspaceTabBar {{ background: transparent; border: none; }}
        #WorkspaceTabBar::tab {{
            background: transparent;
            color: {c["muted"]};
            border: 1px solid transparent;
            border-bottom: none;
            border-top-left-radius: 7px;
            border-top-right-radius: 7px;
            padding: 5px 8px;
            margin-right: 2px;
            min-width: 0px;
            max-width: 300px;
            font-size: 11px;
            font-weight: 500;
        }}
        #WorkspaceTabBar::tab:hover:!selected {{
            background: {c["sidebar_hover"]};
            color: {c["text"]};
        }}
        #WorkspaceTabBar::tab:selected {{
            background: {c["surface"]};
            color: {c["text"]};
            border-color: {c["line"]};
            font-weight: 600;
        }}
        #WorkspaceTabCloseSlot {{ background: transparent; border: none; }}
        #WorkspaceTabClose {{
            background: transparent;
            border: none;
            border-radius: 4px;
            padding: 0;
            color: {c["muted"]};
            font-size: 13px;
        }}
        #WorkspaceTabClose:hover {{
            background: {c["button_hover"]};
            color: {c["text"]};
        }}
    """


def tab_scroll_pixels(event: QWheelEvent) -> int:
    """Convert the dominant wheel axis into a horizontal scroll distance."""
    pixels = event.pixelDelta()
    if not pixels.isNull():
        return -(pixels.x() if abs(pixels.x()) >= abs(pixels.y()) else pixels.y())
    angle = event.angleDelta()
    delta = angle.x() if abs(angle.x()) >= abs(angle.y()) else angle.y()
    if abs(delta) < 2:
        return -delta
    return int(-delta * 0.5)


class ScrollingTabBar(QTabBar):
    """Use Qt's overflow buttons for wheel gestures without changing selection."""

    def wheelEvent(self, event: QWheelEvent) -> None:
        delta = tab_scroll_pixels(event)
        if delta:
            name = "ScrollRightButton" if delta > 0 else "ScrollLeftButton"
            button = self.findChild(QToolButton, name)
            if button is not None and button.isVisible():
                if button.isEnabled():
                    button.click()
                event.accept()
                return
        event.ignore()


class WorkspaceTabBar(ScrollingTabBar):
    """Size tabs to the available space and keep labels visible when scrolling."""

    MIN_TAB_WIDTH = 112
    MAX_TAB_WIDTH = 190
    TAB_HEIGHT = 30

    def __init__(self, parent=None):
        super().__init__(parent)
        self.setObjectName("WorkspaceTabBar")
        self.setMouseTracking(True)
        self._available_width_override: int = 0
        self._tear_off_tab_for_index = None
        self._tear_off_can = None
        self._tear_off_handler = None
        self._tear_off_strip_widget = None
        self._tear_off_drag_tab = None
        self._tear_off_start_global: QPoint | None = None
        self._tear_off_session = None

    def configure_tear_off(
        self,
        *,
        tab_for_index,
        can_tear_off,
        on_tear_off,
        strip_widget=None,
    ) -> None:
        """Enable dragging a tab out of this tab bar to pop it into a FloatingPiPWindow."""
        from floating_pip import TearOffDragSession

        self._tear_off_tab_for_index = tab_for_index
        self._tear_off_can = can_tear_off
        self._tear_off_handler = on_tear_off
        self._tear_off_strip_widget = strip_widget
        if self._tear_off_session is None:
            self._tear_off_session = TearOffDragSession()

    def _finish_torn_drag(self, *, snap: bool = True) -> None:
        self._tear_off_drag_tab = None
        self._tear_off_start_global = None
        if self._tear_off_session is not None and self._tear_off_session.active:
            self._tear_off_session.finish(self, snap=snap)

    def _effective_available_width(self) -> int:
        if self._available_width_override > 0:
            return self._available_width_override
        parent = self.parentWidget()
        if parent is not None and parent.width() > 0:
            return parent.width()
        return max(1, self.width())

    def set_available_width(self, width: int) -> None:
        w = max(0, int(width))
        if w != self._available_width_override:
            self._available_width_override = w
            self.updateGeometry()

    def _tab_width(self) -> int:
        available = self._effective_available_width() - max(0, self.count() - 1) * 2
        share = available // max(1, self.count())
        return max(self.MIN_TAB_WIDTH, min(self.MAX_TAB_WIDTH, share))

    def tabSizeHint(self, index: int) -> QSize:
        return QSize(self._tab_width(), self.TAB_HEIGHT)

    def sizeHint(self) -> QSize:
        return QSize(self.count() * self._tab_width(), self.TAB_HEIGHT)

    def tabInserted(self, index):
        super().tabInserted(index)
        holder = QWidget(self)
        holder.setObjectName("WorkspaceTabCloseSlot")
        holder.setFixedSize(22, 16)
        layout = QHBoxLayout(holder)
        layout.setContentsMargins(0, 0, 6, 0)
        layout.setSpacing(0)

        close = QToolButton(holder)
        close.setObjectName("WorkspaceTabClose")
        close.setText("×")
        close.setToolTip("Close tab")
        close.setAccessibleName("Close tab")
        close.setFixedSize(16, 16)
        close.setCursor(Qt.CursorShape.PointingHandCursor)
        close.setFocusPolicy(Qt.FocusPolicy.NoFocus)
        layout.addWidget(close, 0, Qt.AlignmentFlag.AlignVCenter)
        side = QTabBar.ButtonPosition.RightSide

        def close_tab():
            for idx in range(self.count()):
                if self.tabButton(idx, side) is holder:
                    self.tabCloseRequested.emit(idx)
                    break

        close.clicked.connect(close_tab)
        self.setTabButton(index, side, holder)

    def mousePressEvent(self, event: QMouseEvent) -> None:
        if (
            self._tear_off_handler is not None
            and event.button() == Qt.MouseButton.LeftButton
        ):
            pos = event.position().toPoint()
            idx = self.tabAt(pos)
            child = self.childAt(pos)
            if idx >= 0 and (child is None or child.objectName() == "WorkspaceTabCloseSlot"):
                self._tear_off_drag_tab = (
                    self._tear_off_tab_for_index(idx)
                    if callable(self._tear_off_tab_for_index)
                    else idx
                )
                self._tear_off_start_global = event.globalPosition().toPoint()
            else:
                self._tear_off_drag_tab = None
                self._tear_off_start_global = None
        super().mousePressEvent(event)

    def mouseMoveEvent(self, event: QMouseEvent) -> None:
        if self._tear_off_session is not None and self._tear_off_session.active:
            if not (event.buttons() & Qt.MouseButton.LeftButton):
                self._finish_torn_drag()
                event.accept()
                return
            self._tear_off_session.move(self, event.globalPosition().toPoint())
            event.accept()
            return

        if (
            self._tear_off_handler is not None
            and self._tear_off_drag_tab is not None
            and self._tear_off_start_global is not None
            and (event.buttons() & Qt.MouseButton.LeftButton)
        ):
            global_pos = event.globalPosition().toPoint()
            local_pos = event.position().toPoint()
            moved = (global_pos - self._tear_off_start_global).manhattanLength() >= QApplication.startDragDistance()
            if moved and (self._tear_off_can is None or self._tear_off_can(self._tear_off_drag_tab)):
                from floating_pip import is_outside_tear_off_bounds

                if is_outside_tear_off_bounds(
                    self,
                    local_pos,
                    global_pos,
                    strip_widget=self._tear_off_strip_widget,
                ):
                    tab = self._tear_off_drag_tab
                    self._tear_off_drag_tab = None
                    self._tear_off_start_global = None

                    # End QTabBar's internal movable-tab state cleanly before removing the tab
                    cancel_local = QPointF(self.rect().center())
                    cancel_global = QPointF(self.mapToGlobal(self.rect().center()))
                    cancel_ev = QMouseEvent(
                        QEvent.Type.MouseButtonRelease,
                        cancel_local,
                        cancel_global,
                        Qt.MouseButton.LeftButton,
                        Qt.MouseButton.NoButton,
                        Qt.KeyboardModifier.NoModifier,
                    )
                    super().mouseReleaseEvent(cancel_ev)

                    pip_win = self._tear_off_handler(tab, global_pos)
                    if pip_win is not None and self._tear_off_session is not None:
                        self._tear_off_session.begin(self, pip_win, global_pos)
                    event.accept()
                    return

        super().mouseMoveEvent(event)

    def mouseReleaseEvent(self, event: QMouseEvent) -> None:
        if self._tear_off_session is not None and self._tear_off_session.active:
            self._finish_torn_drag()
            event.accept()
            return
        self._tear_off_drag_tab = None
        self._tear_off_start_global = None
        super().mouseReleaseEvent(event)

    def keyPressEvent(self, event) -> None:
        if (
            self._tear_off_session is not None
            and self._tear_off_session.active
            and event.key() == Qt.Key.Key_Escape
        ):
            self._finish_torn_drag(snap=False)
            event.accept()
            return
        super().keyPressEvent(event)

    def hideEvent(self, event) -> None:
        if self._tear_off_session is None or not self._tear_off_session.active:
            self._finish_torn_drag()
        super().hideEvent(event)


class ResponsiveButton(QPushButton):
    """QPushButton with a leading icon that collapses cleanly to icon-only when tight."""

    def __init__(
        self,
        text: str = "",
        icon_name: str | None = None,
        parent: QWidget | None = None,
        *,
        icon_size: int = 14,
        compact_width: int = 30,
        text_padding: int = 26,
        custom_icon: QIcon | None = None,
    ):
        super().__init__(text, parent)
        self._full_label: str = text
        self._icon_name: str | None = icon_name
        self._icon_size: int = icon_size
        self._compact_width: int = compact_width
        self._text_padding: int = text_padding
        self._icon_only: bool = False
        self._bar_forced_icon_only: bool = False
        self._custom_tooltip: str = ""
        self._last_icon_color: str | None = None

        self.setIconSize(QSize(icon_size, icon_size))
        self.setSizePolicy(QSizePolicy.Policy.Preferred, QSizePolicy.Policy.Fixed)
        self.setCursor(Qt.CursorShape.PointingHandCursor)

        if custom_icon is not None:
            self.setIcon(custom_icon)
        if text:
            super().setToolTip(text)
        self.setProperty("iconOnly", False)

    @property
    def full_label(self) -> str:
        return self._full_label

    @property
    def is_icon_only(self) -> bool:
        return self._icon_only

    def setToolTip(self, tip: str) -> None:
        self._custom_tooltip = tip or ""
        super().setToolTip(self._custom_tooltip or self._full_label)

    def setText(self, text: str) -> None:
        self._full_label = text or ""
        if not self._custom_tooltip:
            super().setToolTip(self._full_label)
        self._apply_display_text()
        self.updateGeometry()

    def set_icon_name(self, icon_name: str, color: str | QColor | None = None) -> None:
        self._icon_name = icon_name
        if color is not None:
            self.refresh_icon(color)
        elif self._last_icon_color is not None:
            self.refresh_icon(self._last_icon_color)

    def refresh_icon(self, color: str | QColor) -> None:
        if not self._icon_name:
            return
        self._last_icon_color = color.name() if isinstance(color, QColor) else str(color)
        self.setIcon(make_ui_icon(self._icon_name, color, self._icon_size))

    def expanded_width(self) -> int:
        """Full pixel width needed to display both the icon and label comfortably."""
        if not self._full_label:
            return self._compact_width
        text_w = self.fontMetrics().horizontalAdvance(self._full_label)
        icon_w = self._icon_size + 6 if (self._icon_name or not self.icon().isNull()) else 0
        return max(self._compact_width, text_w + icon_w + self._text_padding)

    def compact_width(self) -> int:
        return self._compact_width

    def minimumSizeHint(self) -> QSize:
        base = super().minimumSizeHint()
        return QSize(self._compact_width, base.height())

    def sizeHint(self) -> QSize:
        base = super().sizeHint()
        if self._icon_only or not self._full_label:
            return QSize(self._compact_width, base.height())
        return QSize(max(base.width(), self.expanded_width()), base.height())

    def set_bar_icon_only(self, icon_only: bool) -> None:
        """Called by ResponsiveBarController when its container is too narrow."""
        self._bar_forced_icon_only = bool(icon_only)
        self._set_icon_only_state(self._bar_forced_icon_only)

    def _set_icon_only_state(self, icon_only: bool) -> None:
        if not self._icon_name and self.icon().isNull():
            icon_only = False
        if self._icon_only == icon_only:
            return
        self._icon_only = icon_only
        self.setProperty("iconOnly", icon_only)
        self._apply_display_text()
        style = self.style()
        if style is not None:
            style.unpolish(self)
            style.polish(self)
        self.updateGeometry()

    def _apply_display_text(self) -> None:
        shown = "" if (self._icon_only and (self._icon_name or not self.icon().isNull())) else self._full_label
        if super().text() != shown:
            super().setText(shown)

    def resizeEvent(self, event) -> None:
        super().resizeEvent(event)
        # Safety net: if the button itself is squeezed narrower than its label needs,
        # collapse to icon-only so text is never clipped.
        if not self._bar_forced_icon_only and self._full_label and (self._icon_name or not self.icon().isNull()):
            need = self.expanded_width()
            w = self.width()
            if not self._icon_only and w > 0 and w < need - 4:
                self._set_icon_only_state(True)
            elif self._icon_only and w >= need + 6:
                self._set_icon_only_state(False)


class CollapsibleFilterInput(QWidget):
    """Magnifying-glass button that expands into a QLineEdit on click/focus and collapses when empty & unfocused."""

    textChanged = Signal(str)
    expandedChanged = Signal(bool)

    def __init__(
        self,
        parent: QWidget | None = None,
        *,
        placeholder: str = "Filter by name",
        tooltip: str = "Filter by name (⌘F)",
        button_size: tuple[int, int] = (32, 30),
        min_expanded_width: int = 110,
        button_role: str = "tool",
        line_edit_object_name: str = "",
        icon_size: int = 14,
    ):
        super().__init__(parent)
        self._expanded = False
        self._button_size = button_size
        self._icon_size = icon_size

        layout = QHBoxLayout(self)
        layout.setContentsMargins(0, 0, 0, 0)
        layout.setSpacing(0)

        self.button = QPushButton("", self)
        self.button.setProperty("role", button_role)
        self.button.setProperty("iconOnly", True)
        self.button.setToolTip(tooltip)
        self.button.setAccessibleName(placeholder)
        self.button.setCursor(Qt.CursorShape.PointingHandCursor)
        self.button.setFixedSize(*button_size)
        self.button.setIconSize(QSize(icon_size, icon_size))
        self.button.clicked.connect(lambda: self.expand(focus=True))
        layout.addWidget(self.button)

        self.line_edit = QLineEdit(self)
        if line_edit_object_name:
            self.line_edit.setObjectName(line_edit_object_name)
        self.line_edit.setPlaceholderText(placeholder)
        self.line_edit.setClearButtonEnabled(True)
        self.line_edit.setMinimumWidth(min_expanded_width)
        self.line_edit.setSizePolicy(QSizePolicy.Policy.Expanding, QSizePolicy.Policy.Fixed)
        self._leading_action = self.line_edit.addAction(
            make_ui_icon("search", "#8A94A6", icon_size - 1),
            QLineEdit.ActionPosition.LeadingPosition,
        )
        self.line_edit.textChanged.connect(self._on_text_changed)
        self.line_edit.installEventFilter(self)
        self.line_edit.hide()
        layout.addWidget(self.line_edit, 1)

        self.setSizePolicy(QSizePolicy.Policy.Fixed, QSizePolicy.Policy.Fixed)

    @property
    def is_expanded(self) -> bool:
        return self._expanded

    def has_input_focus(self) -> bool:
        fw = QApplication.focusWidget()
        return fw is not None and (fw is self or self.isAncestorOf(fw))

    def _set_expanded(self, expanded: bool) -> None:
        expanded = bool(expanded)
        if self._expanded == expanded:
            return
        self._expanded = expanded
        self.button.setVisible(not expanded)
        self.line_edit.setVisible(expanded)
        self.setSizePolicy(
            QSizePolicy.Policy.Expanding if expanded else QSizePolicy.Policy.Fixed,
            QSizePolicy.Policy.Fixed,
        )
        self.updateGeometry()
        self.expandedChanged.emit(expanded)

    def expand(self, *, focus: bool = True) -> None:
        self._set_expanded(True)
        if focus:
            self.line_edit.setFocus()
            self.line_edit.selectAll()

    def collapse_if_unused(self) -> None:
        if not self.line_edit.text().strip() and not self.has_input_focus():
            self._set_expanded(False)

    def _on_text_changed(self, text: str) -> None:
        if text and not self._expanded:
            self._set_expanded(True)
        self.textChanged.emit(text)
        if not text and not self.has_input_focus():
            self._set_expanded(False)

    def eventFilter(self, obj, event) -> bool:
        if obj is self.line_edit and event.type() == QEvent.Type.FocusOut:
            QTimer.singleShot(0, self.collapse_if_unused)
        return super().eventFilter(obj, event)

    def refresh_icon(
        self,
        text_color: str | QColor,
        muted_color: str | QColor | None = None,
        *,
        icon: QIcon | None = None,
        leading_icon: QIcon | None = None,
    ) -> None:
        if icon is not None:
            self.button.setIcon(icon)
        else:
            self.button.setIcon(make_ui_icon("search", text_color, self._icon_size))
        if leading_icon is not None:
            self._leading_action.setIcon(leading_icon)
        else:
            lead_col = muted_color if muted_color is not None else text_color
            self._leading_action.setIcon(make_ui_icon("search", lead_col, max(12, self._icon_size - 1)))

    # QLineEdit-compatible convenience API
    def text(self) -> str:
        return self.line_edit.text()

    def setText(self, text: str) -> None:
        val = text or ""
        if val:
            self._set_expanded(True)
        self.line_edit.setText(val)
        if not val and not self.has_input_focus():
            self._set_expanded(False)

    def clear(self) -> None:
        self.line_edit.clear()
        if not self.has_input_focus():
            self._set_expanded(False)

    def blockSignals(self, block: bool) -> bool:
        return self.line_edit.blockSignals(block)

    def setFocus(self, reason: Qt.FocusReason = Qt.FocusReason.OtherFocusReason) -> None:
        self._set_expanded(True)
        self.line_edit.setFocus(reason)


class ResponsiveBarController(QObject):
    """Watches a container widget's width and toggles its ResponsiveButtons to icon-only when tight."""

    def __init__(
        self,
        container: QWidget,
        buttons: list[ResponsiveButton],
        *,
        reserve_width: int = 0,
        spacing: int = 6,
        margins: int = 12,
        hysteresis: int = 8,
        static_widgets: list[QWidget] | None = None,
        mode: str = "group",
    ):
        super().__init__(container)
        self.container = container
        self.buttons = list(buttons)
        self.reserve_width = reserve_width
        self.spacing = spacing
        self.margins = margins
        self.hysteresis = hysteresis
        self.static_widgets = list(static_widgets or [])
        self.mode = mode  # "group" (all buttons in bar collapse together) or "progressive"
        self._collapsed = False

        container.installEventFilter(self)
        QTimer.singleShot(0, self.update_layout)

    def set_buttons(self, buttons: list[ResponsiveButton]) -> None:
        self.buttons = list(buttons)
        self.update_layout()

    def eventFilter(self, obj, event) -> bool:
        if obj is self.container and event.type() in (
            QEvent.Type.Resize,
            QEvent.Type.Show,
            QEvent.Type.LayoutRequest,
        ):
            self.update_layout()
        return super().eventFilter(obj, event)

    def update_layout(self) -> None:
        if not self.container.isVisible():
            return
        avail = self.container.width() - self.margins - self.reserve_width
        if avail <= 0:
            return

        # Subtract visible non-responsive sibling widths (e.g., fixed icon buttons or comboboxes)
        visible_static = [w for w in self.static_widgets if w.isVisible()]
        for w in visible_static:
            avail -= max(w.minimumWidth(), w.sizeHint().width()) + self.spacing

        visible_btns = [b for b in self.buttons if b.isVisible()]
        if not visible_btns:
            return

        total_spacing = max(0, len(visible_btns) - 1) * self.spacing
        total_expanded = sum(b.expanded_width() for b in visible_btns) + total_spacing

        if self.mode == "group":
            threshold = total_expanded + (self.hysteresis if self._collapsed else 0)
            should_collapse = avail < threshold
            self._collapsed = should_collapse
            for btn in visible_btns:
                btn.set_bar_icon_only(should_collapse)
        else:
            # Progressive: collapse buttons from the end until everything fits
            current_w = total_expanded
            for btn in reversed(visible_btns):
                if current_w > avail:
                    btn.set_bar_icon_only(True)
                    current_w -= max(0, btn.expanded_width() - btn.compact_width())
                else:
                    btn.set_bar_icon_only(False)


class SplitResizeHandle(QSplitterHandle):
    """Reliable macOS splitter handle with visible hover pill and guaranteed resize cursor."""

    def __init__(self, orientation: Qt.Orientation, parent: QSplitter, color_provider=None, pill_thickness: int = 4):
        super().__init__(orientation, parent)
        self._color_provider = color_provider
        self._pill_thickness = pill_thickness
        self._hovered = False
        self._pressed = False
        self._cursor_shape = (
            Qt.CursorShape.SplitHCursor
            if orientation == Qt.Orientation.Horizontal
            else Qt.CursorShape.SplitVCursor
        )
        self.setAttribute(Qt.WidgetAttribute.WA_Hover, True)
        self.setMouseTracking(True)
        self.setCursor(self._cursor_shape)

    def _ensure_cursor(self) -> None:
        if self.cursor().shape() != self._cursor_shape:
            self.setCursor(self._cursor_shape)

    def event(self, event) -> bool:
        etype = event.type()
        if etype in (QEvent.Type.HoverEnter, QEvent.Type.Enter):
            self._hovered = True
            self._ensure_cursor()
            self.update()
        elif etype == QEvent.Type.HoverMove:
            self._ensure_cursor()
        elif etype in (QEvent.Type.HoverLeave, QEvent.Type.Leave):
            self._hovered = False
            self.update()
        elif etype == QEvent.Type.Polish:
            self._ensure_cursor()
        return super().event(event)

    def mousePressEvent(self, event) -> None:
        self._pressed = True
        self._ensure_cursor()
        self.update()
        super().mousePressEvent(event)

    def mouseMoveEvent(self, event) -> None:
        self._ensure_cursor()
        super().mouseMoveEvent(event)

    def mouseReleaseEvent(self, event) -> None:
        was_pressed = self._pressed
        self._pressed = False
        self._ensure_cursor()
        self.update()
        super().mouseReleaseEvent(event)
        if was_pressed:
            splitter = self.splitter()
            if splitter is not None and hasattr(splitter, "_notify_handle_released"):
                splitter._notify_handle_released(self)

    def mouseDoubleClickEvent(self, event) -> None:
        if event.button() == Qt.MouseButton.LeftButton:
            splitter = self.splitter()
            if splitter is not None and hasattr(splitter, "_notify_handle_double_clicked"):
                splitter._notify_handle_double_clicked(self)
                event.accept()
                return
        super().mouseDoubleClickEvent(event)

    def paintEvent(self, _event) -> None:
        painter = QPainter(self)
        painter.setRenderHint(QPainter.RenderHint.Antialiasing)
        # Paint a 1/255 alpha fill so macOS hit-testing never treats the handle as click-through.
        painter.fillRect(self.rect(), QColor(0, 0, 0, 1))
        if not (self._hovered or self._pressed):
            return
        pill_color = QColor("#888888")
        if callable(self._color_provider):
            try:
                colors = self._color_provider()
                if isinstance(colors, dict):
                    key = "icon" if self._pressed else "line"
                    if key in colors:
                        pill_color = QColor(colors[key])
            except Exception:
                pass
        painter.setPen(Qt.PenStyle.NoPen)
        painter.setBrush(pill_color)
        t = self._pill_thickness
        if self.orientation() == Qt.Orientation.Horizontal:
            pill_h = min(56, max(24, self.height() // 6))
            x = (self.width() - t) / 2.0
            y = (self.height() - pill_h) / 2.0
            painter.drawRoundedRect(QRectF(x, y, t, pill_h), t / 2.0, t / 2.0)
        else:
            pill_w = min(56, max(24, self.width() // 6))
            x = (self.width() - pill_w) / 2.0
            y = (self.height() - t) / 2.0
            painter.drawRoundedRect(QRectF(x, y, pill_w, t), t / 2.0, t / 2.0)


class SplitResizeSplitter(QSplitter):
    """QSplitter that creates SplitResizeHandle instances with reliable macOS resize cursors."""

    handleReleased = Signal(int)
    handleDoubleClicked = Signal(int)

    def __init__(
        self,
        orientation: Qt.Orientation = Qt.Orientation.Horizontal,
        parent: QWidget | None = None,
        *,
        color_provider=None,
        handle_width: int = 12,
        pill_thickness: int = 4,
    ):
        super().__init__(orientation, parent)
        self._color_provider = color_provider
        self._pill_thickness = pill_thickness
        self.setChildrenCollapsible(False)
        self.setHandleWidth(handle_width)

    def createHandle(self) -> QSplitterHandle:
        return SplitResizeHandle(
            self.orientation(),
            self,
            color_provider=self._color_provider,
            pill_thickness=self._pill_thickness,
        )

    def _notify_handle_released(self, handle: QSplitterHandle) -> None:
        for i in range(1, self.count()):
            if self.handle(i) is handle:
                self.handleReleased.emit(i)
                return

    def _notify_handle_double_clicked(self, handle: QSplitterHandle) -> None:
        for i in range(1, self.count()):
            if self.handle(i) is handle:
                self.handleDoubleClicked.emit(i)
                return


_DRAG_IMAGE_EXTENSIONS = frozenset({
    ".png", ".jpg", ".jpeg", ".gif", ".webp", ".bmp", ".ico", ".svg", ".avif", ".apng", ".tif", ".tiff", ".heic", ".heif",
})


def _load_drag_thumbnail(path: Path, max_dim: int = 72) -> QPixmap | None:
    """Fast scaled thumbnail for image drag previews without decoding full-res images."""
    if path.suffix.lower() not in _DRAG_IMAGE_EXTENSIONS:
        return None
    try:
        if not path.is_file() or path.stat().st_size > 25 * 1024 * 1024:
            return None
        reader = QImageReader(str(path))
        reader.setAutoTransform(True)
        src_size = reader.size()
        if src_size.isValid() and src_size.width() > 0 and src_size.height() > 0:
            scaled = src_size.scaled(max_dim * 2, max_dim * 2, Qt.AspectRatioMode.KeepAspectRatio)
            reader.setScaledSize(scaled)
        img = reader.read()
        if img.isNull():
            return None
        return QPixmap.fromImage(img)
    except Exception:
        return None


def _build_file_drag_pixmap(
    paths: list[Path],
    fallback_icon: QIcon | None = None,
    preview_pixmap: QPixmap | None = None,
) -> QPixmap:
    """Render a crisp 2x Retina drag thumbnail or filename badge."""
    dpr = 2
    count = len(paths)
    first = paths[0]

    thumb = None
    if preview_pixmap is not None and not preview_pixmap.isNull():
        thumb = preview_pixmap
    elif count == 1:
        thumb = _load_drag_thumbnail(first, max_dim=76)

    if thumb is not None and not thumb.isNull():
        max_dim = 76
        scaled = thumb.scaled(
            max_dim * dpr,
            max_dim * dpr,
            Qt.AspectRatioMode.KeepAspectRatio,
            Qt.TransformationMode.SmoothTransformation,
        )
        lw = max(32, int(round(scaled.width() / dpr)))
        lh = max(32, int(round(scaled.height() / dpr)))
        pad = 4
        canvas = QPixmap((lw + pad * 2) * dpr, (lh + pad * 2) * dpr)
        canvas.setDevicePixelRatio(dpr)
        canvas.fill(Qt.GlobalColor.transparent)
        painter = QPainter(canvas)
        painter.setRenderHint(QPainter.RenderHint.Antialiasing)
        painter.setRenderHint(QPainter.RenderHint.SmoothPixmapTransform)

        rect = QRectF(pad, pad, lw, lh)
        clip = QPainterPath()
        clip.addRoundedRect(rect, 8.0, 8.0)
        painter.save()
        painter.setClipPath(clip)
        painter.drawPixmap(rect, scaled, QRectF(scaled.rect()))
        painter.restore()
        painter.setPen(QPen(QColor(255, 255, 255, 110), 1.0))
        painter.drawRoundedRect(rect.adjusted(0.5, 0.5, -0.5, -0.5), 8.0, 8.0)

        if count > 1:
            badge_text = str(count)
            font = QFont()
            font.setPointSize(10)
            font.setBold(True)
            painter.setFont(font)
            fm = QFontMetrics(font)
            bw = max(20, fm.horizontalAdvance(badge_text) + 12)
            bh = 18
            brect = QRectF(lw + pad - bw + 2, pad - 2, bw, bh)
            painter.setPen(Qt.PenStyle.NoPen)
            painter.setBrush(QColor(37, 99, 235, 235))
            painter.drawRoundedRect(brect, bh / 2.0, bh / 2.0)
            painter.setPen(QColor(255, 255, 255))
            painter.drawText(brect, Qt.AlignmentFlag.AlignCenter, badge_text)

        painter.end()
        return canvas

    label = first.name if count == 1 else f"{first.name}  +{count - 1}"
    font = QFont()
    font.setPointSize(12)
    font.setWeight(QFont.Weight.Medium)
    fm = QFontMetrics(font)
    text = fm.elidedText(label, Qt.TextElideMode.ElideMiddle, 220)
    text_w = fm.horizontalAdvance(text)
    has_icon = fallback_icon is not None and not fallback_icon.isNull()
    icon_w = 22 if has_icon else 0
    lw = min(280, max(72, 20 + icon_w + text_w))
    lh = 30

    canvas = QPixmap(lw * dpr, lh * dpr)
    canvas.setDevicePixelRatio(dpr)
    canvas.fill(Qt.GlobalColor.transparent)
    painter = QPainter(canvas)
    painter.setRenderHint(QPainter.RenderHint.Antialiasing)

    rect = QRectF(0.5, 0.5, lw - 1.0, lh - 1.0)
    painter.setBrush(QColor(28, 32, 42, 225))
    painter.setPen(QPen(QColor(255, 255, 255, 55), 1.0))
    painter.drawRoundedRect(rect, 8.0, 8.0)

    x = 10
    if has_icon:
        icon_pix = fallback_icon.pixmap(16, 16)
        painter.drawPixmap(QPoint(x, (lh - 16) // 2), icon_pix)
        x += 22
    painter.setFont(font)
    painter.setPen(QColor(244, 246, 250))
    painter.drawText(QRectF(x, 0, lw - x - 10, lh), Qt.AlignmentFlag.AlignVCenter | Qt.AlignmentFlag.AlignLeft, text)
    painter.end()
    return canvas


def start_file_drag(
    widget: QWidget,
    paths,
    *,
    fallback_icon: QIcon | None = None,
    preview_pixmap: QPixmap | None = None,
    allow_move: bool = False,
) -> Qt.DropAction:
    """Start a native macOS file-URL drag compatible with Chromium websites, Finder, and File Cleaner."""
    clean_paths: list[Path] = []
    seen: set[str] = set()
    for raw in paths or ():
        if raw is None:
            continue
        abs_str = os.path.abspath(str(raw))
        if abs_str in seen:
            continue
        p = Path(abs_str)
        try:
            if not p.exists():
                continue
        except OSError:
            continue
        seen.add(abs_str)
        clean_paths.append(p)

    if not clean_paths:
        return Qt.DropAction.IgnoreAction

    drag = QDrag(widget)
    mime = QMimeData()
    mime.setUrls([QUrl.fromLocalFile(str(p)) for p in clean_paths])
    drag.setMimeData(mime)

    pix = _build_file_drag_pixmap(clean_paths, fallback_icon=fallback_icon, preview_pixmap=preview_pixmap)
    if not pix.isNull():
        dpr = max(1.0, pix.devicePixelRatio())
        drag.setPixmap(pix)
        drag.setHotSpot(QPoint(int(pix.width() / dpr) // 2, int(pix.height() / dpr) // 2))

    supported = Qt.DropAction.CopyAction | Qt.DropAction.LinkAction
    if allow_move:
        supported |= Qt.DropAction.MoveAction
    return drag.exec(supported, Qt.DropAction.CopyAction)
