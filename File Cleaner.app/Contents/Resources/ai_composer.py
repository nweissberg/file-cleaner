"""Anchored model, effort and usage controls for the AI chat composer."""

from datetime import datetime
import re
from time import time

from PySide6.QtCore import QEvent, QPoint, QPointF, QRectF, Qt, QTimer
from PySide6.QtGui import QColor, QKeySequence, QPainter, QPen, QShortcut
from PySide6.QtWidgets import (
    QApplication, QFrame, QGridLayout, QHBoxLayout, QLabel, QListWidget, QListWidgetItem,
    QPushButton, QScrollArea, QSlider, QVBoxLayout, QWidget,
)


from ui_widgets import make_ui_icon


def _level_name(value):
    return "Extra high" if value == "xhigh" else value.title()


class ComposerCard(QFrame):
    card_width = 270

    def __init__(self, panel, anchor):
        super().__init__(panel.window())
        self.panel = panel
        self.anchor = anchor
        self._observing = False
        self.setObjectName("ComposerCard")
        self.setFixedWidth(self.card_width)
        self.setFocusPolicy(Qt.FocusPolicy.StrongFocus)
        self.escape = QShortcut(QKeySequence(Qt.Key.Key_Escape), self)
        self.escape.setContext(Qt.ShortcutContext.WidgetWithChildrenShortcut)
        self.escape.activated.connect(self._dismiss)
        self.body = QVBoxLayout(self)
        self.body.setContentsMargins(12, 10, 12, 10)
        self.body.setSpacing(6)
        self.hide()

    def apply_theme(self):
        c = self.panel.app.colors
        self.setStyleSheet(f"""
            #ComposerCard {{ background: {c["alternate"]}; border: 1px solid {c["button_border"]}; border-radius: 12px; }}
            #ComposerCard QLabel {{ color: {c["text"]}; background: transparent; border: none; font-size: 12px; }}
            #ComposerCard QLabel[muted="true"] {{ color: {c["muted"]}; font-size: 11px; }}
            #ComposerCard QLabel#EffortTitle {{ color: {c["icon"]}; font-size: 16px; font-weight: 650; }}
            #ComposerCard QPushButton {{ color: {c["text"]}; background: transparent; border: none;
                padding: 4px 7px; border-radius: 6px; font-size: 12px; }}
            #ComposerCard QPushButton:hover, #ComposerCard QPushButton:focus {{ background: {c["sidebar_hover"]}; }}
            #ComposerCard QPushButton:disabled {{ color: {c["quiet"]}; }}
            #ComposerCard QListWidget {{ background: transparent; color: {c["text"]}; border: none; outline: none; }}
            #ComposerCard QListWidget::item {{ padding: 5px 7px; border-radius: 6px; }}
            #ComposerCard QListWidget::item:selected {{ background: {c["sidebar_active"]}; color: {c["sidebar_active_text"]}; }}
            #ComposerCard QListWidget::item:hover {{ background: {c["sidebar_hover"]}; }}
            #ComposerCard QScrollArea, #UsageRows {{ background: transparent; border: none; }}
            #CardDivider {{ background: {c["line"]}; border: none; }}
        """)

    def divider(self):
        line = QFrame(self)
        line.setObjectName("CardDivider")
        line.setFixedHeight(1)
        self.body.addWidget(line)
        return line

    def place(self):
        if not self.isVisible():
            return
        parent = self.parentWidget()
        self.setFixedWidth(max(100, min(self.card_width, parent.width() - 12)))
        self.body.activate()
        self.adjustSize()
        point = self.anchor.mapTo(parent, QPoint(0, 0))
        x = max(5, min(point.x() + self.anchor.width() - self.width(), parent.width() - self.width() - 5))
        y = point.y() - self.height() - 5
        if y < 5:
            y = min(point.y() + self.anchor.height() + 5, parent.height() - self.height() - 5)
        self.move(x, max(5, y))

    def open_at_button(self):
        if self.isVisible():
            self.hide()
            return
        self.apply_theme()
        self.refresh()
        self.show()
        self.raise_()
        self.place()
        # Observe only our owned widgets. A global Python filter also receives
        # private Qt Quick objects while the embedded browser transfers focus.
        self.anchor.installEventFilter(self)
        self.parentWidget().installEventFilter(self)
        self._observing = True
        QApplication.instance().focusChanged.connect(self._focus_changed)
        self.setFocus(Qt.FocusReason.PopupFocusReason)

    def _focus_changed(self, previous, current):
        if current is not self.anchor and (current is None or (current is not self and not self.isAncestorOf(current))):
            self.hide()

    def _dismiss(self):
        self.hide()
        self.anchor.setFocus()

    def hideEvent(self, event):
        self.anchor.removeEventFilter(self)
        self.parentWidget().removeEventFilter(self)
        if self._observing:
            QApplication.instance().focusChanged.disconnect(self._focus_changed)
            self._observing = False
        super().hideEvent(event)

    def eventFilter(self, watched, event):
        kind = event.type()
        if watched is self.parentWidget() and kind == QEvent.Type.MouseButtonPress:
            self.hide()
        elif watched is self.anchor and kind == QEvent.Type.Hide:
            self.hide()
        elif watched is self.parentWidget() and kind == QEvent.Type.WindowDeactivate:
            self.hide()
        elif watched in (self.anchor, self.parentWidget()) and kind in (QEvent.Type.Move, QEvent.Type.Resize):
            QTimer.singleShot(0, self.place)
        return False


class EffortSlider(QSlider):
    """Discrete, directly clickable stops with the standard slider's keyboard actions."""
    def __init__(self, panel, parent):
        super().__init__(Qt.Orientation.Horizontal, parent)
        self.panel = panel
        self.setAccessibleName("Reasoning effort")
        self.setFixedHeight(30)
        self.setFocusPolicy(Qt.FocusPolicy.StrongFocus)
        self.setCursor(Qt.CursorShape.PointingHandCursor)
        self.setPageStep(1)

    def paintEvent(self, event):
        c = self.panel.app.colors
        painter = QPainter(self)
        painter.setRenderHint(QPainter.RenderHint.Antialiasing)
        painter.setPen(Qt.PenStyle.NoPen)
        y = self.height() / 2
        last = max(1, self.maximum())
        span = max(1, self.width() - 26)
        x = 13 + span * self.value() / last
        painter.setBrush(QColor(c["button_border"]))
        painter.drawRoundedRect(QRectF(2, y - 8, self.width() - 4, 16), 8, 8)
        painter.setBrush(QColor(c["accent"]))
        painter.drawRoundedRect(QRectF(2, y - 8, x + 5, 16), 8, 8)
        for i in range(self.maximum() + 1):
            painter.setBrush(QColor(c["icon_light"] if i < self.value() else c["quiet"]))
            painter.drawEllipse(QPointF(13 + span * i / last, y), 1.8, 1.8)
        painter.setPen(QPen(QColor(c["icon"] if self.hasFocus() else c["accent"]), 2))
        painter.setBrush(QColor(c["selected_text"]))
        painter.drawEllipse(QPointF(x, y), 9.5, 9.5)

    def _set_from_pointer(self, event):
        self.setValue(round((event.position().x() - 13) * self.maximum() / max(1, self.width() - 26)))

    def mousePressEvent(self, event):
        if event.button() == Qt.MouseButton.LeftButton:
            self.setSliderDown(True)
            self._set_from_pointer(event)
            event.accept()
        else:
            super().mousePressEvent(event)

    def mouseMoveEvent(self, event):
        if self.isSliderDown():
            self._set_from_pointer(event)

    def mouseReleaseEvent(self, event):
        if event.button() == Qt.MouseButton.LeftButton:
            self.setSliderDown(False)
            event.accept()


class ModelPicker(ComposerCard):
    def __init__(self, panel):
        super().__init__(panel, panel.model_btn)
        self.title = QLabel(self)
        self.title.setObjectName("EffortTitle")
        self.title.setAlignment(Qt.AlignmentFlag.AlignCenter)
        self.body.addWidget(self.title)
        self.model = QPushButton(self)
        self.model.setAccessibleName("Choose model")
        self.model.clicked.connect(self._toggle_models)
        self.body.addWidget(self.model)
        self.slider = EffortSlider(panel, self)
        self.slider.valueChanged.connect(self._effort_changed)
        self.body.addWidget(self.slider)
        self.list = QListWidget(self)
        self.list.setAccessibleName("Available models")
        self.list.setFixedHeight(164)
        self.list.itemClicked.connect(self._select)
        self.list.itemActivated.connect(self._select)
        self.body.addWidget(self.list)
        self.divider()
        actions = QHBoxLayout()
        self.custom = QPushButton("Model ID…", self)
        self.custom.clicked.connect(self._custom)
        actions.addWidget(self.custom)
        actions.addStretch(1)
        self.reload = QPushButton("Refresh models", self)
        self.reload.clicked.connect(self._reload)
        actions.addWidget(self.reload)
        self.body.addLayout(actions)
        self.levels = []
        self.choosing = False

    def open_at_button(self):
        self.choosing = False
        self.panel._load_catalog()
        super().open_at_button()
        if self.isVisible():
            (self.slider if self.slider.isVisible() else self.model).setFocus()

    def _reload(self):
        self.panel._load_catalog(refresh=True)
        self.refresh()

    def _custom(self):
        self.hide()
        self.panel._custom_model()

    def _toggle_models(self):
        self.choosing = not self.choosing
        self.refresh()
        if self.choosing:
            self.list.setFocus()

    def refresh(self):
        p = self.panel
        models, current, name, levels, effort = p._model_info()
        mutable = not (p.busy or p._project_sending)
        loading = p._catalog_key() in p.loading_catalogs
        self.model.setText(("‹  " if self.choosing else "") + name + ("" if self.choosing else "  ›"))
        title = _level_name(effort) or ("Default effort" if levels else "Model")
        if loading and not models:
            title = "Loading…"
        self.title.setText("Choose model" if self.choosing else title)
        self.levels = list(levels)
        if self.levels and effort not in self.levels:
            self.levels.insert(0, "")
        self.slider.blockSignals(True)
        self.slider.setRange(0, max(0, len(self.levels) - 1))
        self.slider.setValue(self.levels.index(effort) if effort in self.levels else 0)
        self.slider.blockSignals(False)
        self.slider.setVisible(bool(levels) and not self.choosing)
        self.slider.setEnabled(mutable and len(self.levels) > 1)
        self.slider.setAccessibleDescription(" · ".join(_level_name(v) or "Default" for v in self.levels))
        self.slider.setToolTip(self.slider.accessibleDescription())
        self.list.setVisible(self.choosing)
        self.list.setEnabled(mutable)
        self.custom.setEnabled(mutable)
        self.reload.setEnabled(not loading)
        if self.choosing:
            self.list.clear()
            options = [("", "Use provider default")]
            seen = set()
            for slug, (label, variants, tier) in models.items():
                if p.connected_provider["id"] == "agy" and variants:
                    base = slug.rsplit("-", 1)[0]
                    if base in seen:
                        continue
                    seen.add(base)
                    label = re.sub(r"\s*\((low|medium|high|xhigh|max)\)$", "", label, flags=re.I)
                    if effort in variants:
                        tier = effort
                    elif "medium" in variants:
                        tier = "medium"
                    slug = f"{base}-{tier}"
                options.append((slug, label))
            for slug, label in options:
                item = QListWidgetItem(label, self.list)
                item.setData(Qt.ItemDataRole.UserRole, slug)
                if slug == p.model:
                    self.list.setCurrentItem(item)
        self.place()

    def _select(self, item):
        if not self.choosing:
            return
        self.panel._choose_model(item.data(Qt.ItemDataRole.UserRole))
        self.choosing = False
        self.refresh()
        (self.slider if self.slider.isVisible() else self.model).setFocus()

    def _effort_changed(self, index):
        level = self.levels[index]
        _, target, _, _, _ = self.panel._model_info()
        if self.panel.connected_provider["id"] == "agy" and level:
            target = f"{target.rsplit('-', 1)[0]}-{level}"
        self.panel._choose_model(target, level)
        self.title.setText(_level_name(level) or "Default effort")


class UsageIndicator(QPushButton):
    def __init__(self, panel, parent):
        super().__init__(parent)
        self.panel = panel
        self.remaining = None
        self.setFixedSize(30, 27)
        self.setAccessibleName("Account usage")
        self.setToolTip("Account usage")
        self.setCursor(Qt.CursorShape.PointingHandCursor)

    def paintEvent(self, event):
        c = self.panel.app.colors
        painter = QPainter(self)
        painter.setRenderHint(QPainter.RenderHint.Antialiasing)
        painter.setPen(Qt.PenStyle.NoPen)
        if self.underMouse() or self.hasFocus():
            painter.setBrush(QColor(c["button_hover"]))
            painter.drawRoundedRect(QRectF(self.rect()), 6, 6)
        painter.setBrush(Qt.BrushStyle.NoBrush)
        ring = QRectF((self.width() - 16) / 2, (self.height() - 16) / 2, 16, 16)
        painter.setPen(QPen(QColor(c["quiet"]), 2))
        painter.drawEllipse(ring)
        painter.setPen(QPen(QColor(c["icon"]), 2.6, Qt.PenStyle.SolidLine, Qt.PenCapStyle.RoundCap))
        if self.remaining is not None:
            painter.drawArc(ring, 90 * 16, -round(360 * 16 * self.remaining / 100))
        painter.setPen(Qt.PenStyle.NoPen)
        painter.setBrush(QColor(c["text"]))
        painter.drawEllipse(ring.center(), 1.7, 1.7)


class _QuotaRing(QWidget):
    def __init__(self, percent, panel, parent):
        super().__init__(parent)
        self.percent = percent
        self.panel = panel
        self.setFixedSize(16, 16)
        self.setAccessibleName(f"{percent:g}% remaining")

    def paintEvent(self, event):
        colors = self.panel.app.colors
        painter = QPainter(self)
        painter.setRenderHint(QPainter.RenderHint.Antialiasing)
        circle = QRectF(1.75, 1.75, 12.5, 12.5)
        painter.setPen(QPen(QColor(colors["button_border"]), 1.6))
        painter.drawEllipse(circle)
        if self.percent > 0:
            color = "#78AD67" if self.panel.app.dark_mode else "#427C39"
            if self.percent < 15:
                color = "#D8937B" if self.panel.app.dark_mode else "#A95339"
            painter.setPen(QPen(QColor(color), 1.8, Qt.PenStyle.SolidLine, Qt.PenCapStyle.RoundCap))
            painter.drawArc(circle, 90 * 16, -round(360 * 16 * self.percent / 100))


def _reset_caption(timestamp):
    seconds = timestamp - time()
    if seconds <= 0:
        return "Reset due"
    if seconds < 60:
        return "Resets in <1m"
    hours, minutes = divmod(int(seconds // 60), 60)
    days, hours = divmod(hours, 24)
    if days:
        duration = f"{days}d {hours}h" if hours else f"{days}d"
    elif hours:
        duration = f"{hours}h {minutes}m" if minutes else f"{hours}h"
    else:
        duration = f"{minutes}m"
    return f"Resets in {duration}"


class UsageCard(ComposerCard):
    card_width = 320

    def __init__(self, panel):
        super().__init__(panel, panel.usage_btn)
        self.body.setContentsMargins(13, 8, 13, 12)
        self.body.setSpacing(5)
        header = QHBoxLayout()
        header.setSpacing(3)
        self.source = QLabel("Usage", self)
        self.source.setObjectName("UsageHeading")
        header.addWidget(self.source, 1)
        self.manage = QPushButton(self)
        self.manage.setObjectName("UsageLink")
        self.manage.clicked.connect(self._manage)
        header.addWidget(self.manage)
        self.reload = QPushButton(self)
        self.reload.setAccessibleName("Refresh usage")
        self.reload.setFixedSize(24, 24)
        self.reload.clicked.connect(lambda: panel._load_usage(force=True))
        header.addWidget(self.reload)
        self.body.addLayout(header)
        self.scroll = QScrollArea(self)
        self.scroll.setWidgetResizable(True)
        self.scroll.setFrameShape(QFrame.Shape.NoFrame)
        self.scroll.setHorizontalScrollBarPolicy(Qt.ScrollBarPolicy.ScrollBarAlwaysOff)
        self.body.addWidget(self.scroll)
        self.reset_labels = []
        self.clock = QTimer(self)
        self.clock.setInterval(60_000)
        self.clock.timeout.connect(self._update_countdowns)

    def apply_theme(self):
        super().apply_theme()
        c = self.panel.app.colors
        self.setStyleSheet(self.styleSheet() + f"""
            #ComposerCard {{ background: {c["surface"]}; }}
            #ComposerCard QLabel#UsageHeading {{ color: {c["muted"]}; font-weight: 600; }}
            #ComposerCard QLabel#QuotaGroup {{ font-size: 13px; font-weight: 650; }}
            #ComposerCard QLabel#QuotaReset, #ComposerCard QPushButton#UsageLink {{
                color: {c["muted"]}; font-size: 12px; }}
        """)
        self.reload.setIcon(make_ui_icon("refresh", c["muted"], 13))

    def open_at_button(self):
        if not self.isVisible():
            self.panel._load_usage()
        super().open_at_button()
        if self.isVisible():
            self.clock.start()

    def hideEvent(self, event):
        if hasattr(self, "clock"):
            self.clock.stop()
        super().hideEvent(event)

    def _update_countdowns(self):
        for label, stamp in self.reset_labels:
            label.setText(_reset_caption(stamp))

    def _manage(self):
        self.hide()
        self.panel._open_usage_terminal()

    def refresh(self):
        p = self.panel
        provider = p.connected_provider
        if not provider:
            self.hide()
            return
        pid = provider["id"]
        report = p._current_usage()
        self.source.setText("Usage" if not report.get("source") else f"Usage · {report['source']}")
        self.source.setToolTip(provider["label"])
        loading = p._catalog_key() in p.loading_usage
        self.reload.setVisible(pid in ("codex", "agy"))
        self.reload.setEnabled(not loading)
        self.reload.setToolTip("Refreshing usage…" if loading else "Refresh usage")
        self.manage.setVisible(pid in ("agy", "gemini", "claude"))
        self.manage.setText("Credits" if pid == "agy" else "Terminal")
        self.manage.setToolTip("View credit balance in Terminal" if pid == "agy" else "View usage in Terminal")

        widget = QWidget()
        widget.setObjectName("UsageRows")
        grid = QGridLayout(widget)
        grid.setContentsMargins(0, 0, 0, 0)
        grid.setHorizontalSpacing(6)
        grid.setVerticalSpacing(1)
        grid.setColumnStretch(0, 1)
        self.reset_labels.clear()

        def label(text, name="", wrap=False):
            field = QLabel(widget)
            field.setTextFormat(Qt.TextFormat.PlainText)
            field.setText(text)
            field.setObjectName(name)
            field.setWordWrap(wrap)
            return field

        row = 0
        for group, rows in report.get("groups", []):
            if row:
                grid.setRowMinimumHeight(row, 8)
                row += 1
            if group:
                grid.addWidget(label(group, "QuotaGroup", wrap=True), row, 0, 1, 3)
                grid.setRowMinimumHeight(row + 1, 3)
                row += 2
            for idx, (title, value, stamp) in enumerate(rows):
                if idx:
                    grid.setRowMinimumHeight(row, 5)
                    row += 1
                grid.addWidget(label(title, wrap=True), row, 0)
                percent = re.fullmatch(r"(\d+(?:\.\d+)?)% left", value)
                grid.addWidget(label(value), row, 1, 1, 1 if percent else 2, Qt.AlignmentFlag.AlignRight)
                if percent:
                    grid.addWidget(_QuotaRing(float(percent[1]), p, widget), row, 2)
                row += 1
                if isinstance(stamp, (int, float)):
                    reset = label(_reset_caption(stamp), "QuotaReset")
                    reset.setToolTip(datetime.fromtimestamp(stamp).astimezone().strftime("%a %b %d, %H:%M %Z"))
                    self.reset_labels.append((reset, stamp))
                    grid.addWidget(reset, row, 0, 1, 3)
                    row += 1
        note = report.get("note") or ("Reading account usage…" if loading and not row else "")
        if note:
            grid.addWidget(label(note, "QuotaReset", wrap=True), row, 0, 1, 3)
        self.scroll.setWidget(widget)
        widget.ensurePolished()
        height = max(24, grid.heightForWidth(self.width() - 30), grid.sizeHint().height())
        self.scroll.setFixedHeight(min(300, height + 2))
        self.place()
