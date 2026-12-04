"""One-shot visual DOM selection for the embedded browser."""

import json
import math

from PySide6.QtCore import QEvent, QRectF, Qt, Signal
from PySide6.QtGui import QColor, QPainter, QPen
from PySide6.QtWidgets import QWidget


_HIT_TEST = r"""
((x, y, depth, includeDetails) => {
    const hits = [];
    const seen = new Set();

    function addHits(root, px, py, offsetX, offsetY, frames) {
        for (const element of root.elementsFromPoint(px, py)) {
            if (hits.length >= 80) break;
            if (seen.has(element) || element.getRootNode() !== root) continue;
            seen.add(element);
            const rect = element.getBoundingClientRect();
            if (!rect.width || !rect.height) continue;

            if (element.shadowRoot) {
                addHits(element.shadowRoot, px, py, offsetX, offsetY, frames);
            }
            if (element.localName === "iframe" && frames.length < 8) {
                const nestedDocument = element.contentDocument;
                if (nestedDocument) {
                    const left = rect.left + element.clientLeft;
                    const top = rect.top + element.clientTop;
                    addHits(nestedDocument, px - left, py - top,
                            offsetX + left, offsetY + top, [...frames, selector(element).slice(0, 1000)]);
                }
            }
            hits.push({ element, rect, offsetX, offsetY, frames });
        }
    }

    function selector(element) {
        const path = [];
        let current = element;
        while (current && path.length < 32) {
            const root = current.getRootNode();
            const id = current.id && "#" + CSS.escape(current.id);
            if (id && root.querySelectorAll(id).length === 1) {
                path.unshift(id);
            } else {
                let index = 1;
                for (let sibling = current.previousElementSibling; sibling; sibling = sibling.previousElementSibling) {
                    if (sibling.localName === current.localName) index++;
                }
                path.unshift(CSS.escape(current.localName) + ":nth-of-type(" + index + ")");
            }
            if ((id && path[0] === id) || !current.parentElement) {
                return (root.host ? selector(root.host) + " >>> " : "") + path.join(" > ");
            }
            current = current.parentElement;
        }
        return path.join(" > ");
    }

    function clean(value, limit) {
        return (value || "").trim().replace(/\s+/g, " ").slice(0, limit);
    }

    function hierarchy(element) {
        const path = [];
        for (let current = element; current && path.length < 80;) {
            const label = current.localName + (current.id ? "#" + CSS.escape(current.id) : "");
            path.unshift(label);
            const parent = current.parentElement;
            if (!parent && current.getRootNode().host) path.unshift("::shadow");
            current = parent || current.getRootNode().host;
        }
        return path.join(" > ").slice(0, 3000);
    }

    addHits(document, x, y, 0, 0, []);
    if (!hits.length) return "";
    const index = Math.min(Math.max(depth, 0), hits.length - 1);
    const { element, rect, offsetX, offsetY, frames } = hits[index];
    const result = {
        rect: [rect.x + offsetX, rect.y + offsetY, rect.width, rect.height],
        depth: index
    };
    if (includeDetails) {
        const editable = element.closest("input, textarea, select, [contenteditable]");
        const containsEditable = element.querySelector("input, textarea, select, [contenteditable]");
        result.element = {
            tag: clean(element.localName, 80),
            selector: selector(element).slice(0, 1000),
            hierarchy: hierarchy(element),
            frames,
            role: clean(element.getAttribute("role"), 80),
            label: clean(element.getAttribute("aria-label"), 160),
            text: editable || containsEditable ? "" : clean(element.innerText, 240)
        };
    }
    return JSON.stringify(result);
})
"""


class ElementPicker(QWidget):
    """Keep picking input away from the page and paint only the selected bounds."""

    picked = Signal(dict)
    cancelled = Signal()

    def __init__(self, view, accent):
        super().__init__(view)
        self.view = view
        self.accent = QColor(accent)
        self.point = None
        self.depth = 0
        self.wheel_delta = 0
        self.outline = QRectF()
        self.active = True
        self.pending = False
        self.picking = False
        self.revision = 0
        self.setMouseTracking(True)
        self.setCursor(Qt.CursorShape.CrossCursor)
        self.setFocusPolicy(Qt.FocusPolicy.StrongFocus)
        self.setAttribute(Qt.WidgetAttribute.WA_NoSystemBackground)
        self.setGeometry(view.rect())
        view.installEventFilter(self)
        self.show()
        self.raise_()
        self.setFocus()

    def finish(self):
        self.active = False
        self.view.removeEventFilter(self)
        self.hide()
        self.deleteLater()

    def eventFilter(self, obj, event):
        if obj is self.view and event.type() == QEvent.Type.Resize:
            self.setGeometry(self.view.rect())
            self._changed()
        return super().eventFilter(obj, event)

    def paintEvent(self, _event):
        if not self.outline.isEmpty():
            painter = QPainter(self)
            painter.setPen(QPen(self.accent, 2))
            painter.drawRect(self.outline)

    def enterEvent(self, event):
        if self.picking:
            return
        self.point = event.position()
        self._changed()

    def leaveEvent(self, _event):
        if self.picking:
            return
        self.point = None
        self._changed()
        self.outline = QRectF()
        self.update()

    def mouseMoveEvent(self, event):
        if self.picking:
            return
        point = event.position()
        if self.point is None or (point - self.point).manhattanLength() > 2:
            self.depth = 0
            self.wheel_delta = 0
        self.point = point
        self._changed()

    def mousePressEvent(self, event):
        event.accept()

    def mouseDoubleClickEvent(self, event):
        event.accept()

    def mouseReleaseEvent(self, event):
        event.accept()
        if event.button() == Qt.MouseButton.RightButton:
            self.cancelled.emit()
        elif event.button() == Qt.MouseButton.LeftButton and not self.picking:
            self.point = event.position()
            self.picking = True
            self._changed()

    def wheelEvent(self, event):
        event.accept()
        delta = event.angleDelta().y() or 8 * event.pixelDelta().y()
        if not delta or self.picking:
            return
        self.wheel_delta += delta
        steps = int(self.wheel_delta / 120)
        if steps:
            self.wheel_delta -= steps * 120
            self.depth = max(0, min(79, self.depth - steps))
            self.point = event.position()
            self._changed()

    def keyPressEvent(self, event):
        if event.key() == Qt.Key.Key_Escape:
            event.accept()
            self.cancelled.emit()
        else:
            super().keyPressEvent(event)

    def _changed(self):
        self.revision += 1
        if self.active and not self.pending and self.point is not None:
            self._inspect()

    def _inspect(self):
        zoom = self.view.zoomFactor()
        include_details = self.picking
        args = json.dumps([self.point.x() / zoom, self.point.y() / zoom, self.depth, include_details])
        self.pending = True
        revision = self.revision

        def receive(value):
            if not self.active:
                return
            self.pending = False
            if revision != self.revision:
                if self.point is not None:
                    self._inspect()
                return
            try:
                data = json.loads(value) if value else {}
            except (TypeError, ValueError):
                data = {}
            rect = data.get("rect")
            if (isinstance(rect, list) and len(rect) == 4
                    and all(type(v) in (int, float) and math.isfinite(v) for v in rect)):
                bounds = QRectF(*(value * zoom for value in rect))
                self.outline = bounds.intersected(QRectF(self.rect()).adjusted(1, 1, -1, -1))
                self.depth = data["depth"]
            else:
                self.outline = QRectF()
            self.update()
            if include_details:
                self.picking = False
                if isinstance(data.get("element"), dict):
                    self.picked.emit(data["element"])

        # Qt's ApplicationWorld isolates hit testing from page scripts.
        self.view.page().runJavaScript(f"{_HIT_TEST}(...{args})", 1, receive)
