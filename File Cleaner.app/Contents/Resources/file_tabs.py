"""Finder-style multi-tab bar and tab state model for File Cleaner."""

from dataclasses import dataclass, field
from pathlib import Path

from PySide6.QtCore import QEvent, QPoint, QPointF, QRect, QRectF, QSize, Qt, QTimer, Signal
from PySide6.QtGui import (
    QColor,
    QFont,
    QFontMetrics,
    QIcon,
    QPainter,
    QPainterPath,
    QPen,
    QWheelEvent,
)
from PySide6.QtWidgets import (
    QApplication,
    QFrame,
    QHBoxLayout,
    QSizePolicy,
    QToolButton,
    QToolTip,
    QWidget,
)

from ui_widgets import tab_scroll_pixels


@dataclass
class FileBrowserTab:
    """Per-tab browsing state for the File Browser."""

    path: Path
    history: list[Path] = field(default_factory=list)
    history_index: int = 0
    filter_text: str = ""
    selected_names: list[str] = field(default_factory=list)
    current_item: str | None = None
    scroll_pos: tuple[str | None, int] | None = None
    horizontal_scroll: int = 0

    def __post_init__(self) -> None:
        if not self.history:
            self.history = [self.path]
            self.history_index = 0
        else:
            self.history_index = max(0, min(self.history_index, len(self.history) - 1))


@dataclass
class FileTabVisual:
    title: str
    tooltip: str
    icon: QIcon
    has_filter: bool = False


class _FinderTabCanvas(QWidget):
    """Custom-painted Finder-style equal-width tab track with drag reorder and folder drops."""

    tabClicked = Signal(int)
    tabCloseRequested = Signal(int)
    tabMoved = Signal(int, int)
    tabContextMenuRequested = Signal(int, QPoint)
    newTabRequested = Signal()
    foldersDropped = Signal(list)
    filesDroppedOnTab = Signal(int, list, object)
    scrollStateChanged = Signal()

    MIN_TAB_WIDTH = 112
    BAR_HEIGHT = 33
    SPRING_LOAD_MS = 650

    def __init__(self, parent: QWidget | None = None, *, rounded_top: bool = True):
        super().__init__(parent)
        self._tabs: list[FileTabVisual] = []
        self._current_index: int = -1
        self._hover_index: int = -1
        self._hover_close_index: int = -1
        self._pressed_index: int = -1
        self._pressed_close_index: int = -1
        self._drag_start_pos: QPoint | None = None
        self._drag_start_global: QPoint | None = None
        self._dragging: bool = False
        self._drag_index: int = -1
        self._drag_offset_x: int = 0
        self._drag_visual_x: int = 0
        self._tear_off_can = None
        self._tear_off_handler = None
        self._tear_off_strip_widget = None
        self._tear_off_session = None
        self._scroll_x: int = 0
        self._drop_active: bool = False
        self._drop_tab_index: int = -1
        self._drop_copy_mode: bool = False
        self._spring_tab_index: int = -1
        self._spring_timer = QTimer(self)
        self._spring_timer.setSingleShot(True)
        self._spring_timer.timeout.connect(self._on_spring_load)
        self._allow_round_top_left: bool = rounded_top
        self._round_top_left: bool = rounded_top
        self._colors: dict[str, str] = {}
        self._dark_mode: bool = True

        self.setMouseTracking(True)
        self.setAcceptDrops(True)
        self.setFixedHeight(self.BAR_HEIGHT)
        self.setSizePolicy(QSizePolicy.Policy.Expanding, QSizePolicy.Policy.Fixed)
        self.setCursor(Qt.CursorShape.ArrowCursor)

    def set_round_top_left(self, enabled: bool) -> None:
        effective = bool(enabled and self._allow_round_top_left)
        if self._round_top_left != effective:
            self._round_top_left = effective
            self.update()

    def set_theme(self, colors: dict[str, str], dark_mode: bool) -> None:
        self._colors = colors
        self._dark_mode = dark_mode
        self.update()

    def configure_tear_off(self, *, can_tear_off=None, on_tear_off, strip_widget=None) -> None:
        """Enable dragging a tab out of this strip to float it in a FloatingPiPWindow."""
        from floating_pip import TearOffDragSession

        self._tear_off_can = can_tear_off
        self._tear_off_handler = on_tear_off
        self._tear_off_strip_widget = strip_widget
        if self._tear_off_session is None:
            self._tear_off_session = TearOffDragSession()

    def _finish_torn_drag(self, *, snap: bool = True) -> None:
        self._pressed_index = -1
        self._drag_index = -1
        self._dragging = False
        self._drag_start_pos = None
        self._drag_start_global = None
        if self._tear_off_session is not None and self._tear_off_session.active:
            self._tear_off_session.finish(self, snap=snap)

    def set_tabs(self, visuals: list[FileTabVisual], current_index: int) -> None:
        self._tabs = list(visuals)
        self._current_index = current_index if 0 <= current_index < len(self._tabs) else -1
        if self._hover_index >= len(self._tabs):
            self._hover_index = -1
            self._hover_close_index = -1
        self._clamp_scroll()
        if not self._dragging:
            self.ensure_visible(self._current_index)
        self.scrollStateChanged.emit()
        self.update()

    def count(self) -> int:
        return len(self._tabs)

    def _tab_label_font(self, is_selected: bool) -> QFont:
        font = QFont(self.font())
        font.setPointSize(11)
        font.setWeight(QFont.Weight.DemiBold if is_selected else QFont.Weight.Medium)
        return font

    def _layout_metrics(self) -> tuple[int, int]:
        """Return the standard tab width and the total content width."""
        count = len(self._tabs)
        width = max(self.MIN_TAB_WIDTH, self.width() // max(1, count))
        return width, max(self.width(), count * width) if count else 0

    def _tab_rect(self, index: int) -> QRect:
        if not (0 <= index < len(self._tabs)):
            return QRect()
        tab_width, total_width = self._layout_metrics()
        offset = index * tab_width
        width = total_width - offset if index == len(self._tabs) - 1 else tab_width
        return QRect(offset - self._scroll_x, 0, width, self.height())

    def _close_rect(self, tab_rect: QRect) -> QRect:
        size = 18
        x = tab_rect.right() - size - 7
        y = (tab_rect.height() - size) // 2
        return QRect(x, y, size, size)

    def _can_close_tabs(self) -> bool:
        return len(self._tabs) > 1

    def _show_close_for(self, index: int) -> bool:
        return self._can_close_tabs() and index in (self._hover_index, self._current_index)

    def _tab_at(self, pos: QPoint) -> int:
        for i in range(len(self._tabs)):
            if self._tab_rect(i).contains(pos):
                return i
        return -1

    def _clamp_scroll(self) -> None:
        _tab_w, total_w = self._layout_metrics()
        max_scroll = max(0, total_w - self.width())
        new_scroll = max(0, min(self._scroll_x, max_scroll))
        if new_scroll != self._scroll_x:
            self._scroll_x = new_scroll

    def can_scroll_left(self) -> bool:
        return self._scroll_x > 0

    def can_scroll_right(self) -> bool:
        _tab_w, total_w = self._layout_metrics()
        return self._scroll_x + self.width() < total_w

    def is_overflowing(self) -> bool:
        _tab_w, total_w = self._layout_metrics()
        return total_w > self.width()

    def scroll_by(self, delta_px: int) -> None:
        old = self._scroll_x
        self._scroll_x += delta_px
        self._clamp_scroll()
        if self._scroll_x != old:
            self.scrollStateChanged.emit()
            self.update()

    def ensure_visible(self, index: int) -> None:
        if not (0 <= index < len(self._tabs)):
            return
        rect = self._tab_rect(index)
        old = self._scroll_x
        if rect.left() < 0:
            self._scroll_x += rect.left()
        elif rect.right() >= self.width():
            self._scroll_x += rect.right() - self.width() + 1
        self._clamp_scroll()
        if self._scroll_x != old:
            self.scrollStateChanged.emit()
            self.update()

    def resizeEvent(self, event) -> None:
        super().resizeEvent(event)
        self._clamp_scroll()
        self.ensure_visible(self._current_index)
        self.scrollStateChanged.emit()

    def wheelEvent(self, event: QWheelEvent) -> None:
        if not self.is_overflowing():
            event.ignore()
            return
        step = tab_scroll_pixels(event)
        if step:
            self.scroll_by(step)
            self._update_hover(self.mapFromGlobal(event.globalPosition().toPoint()))
            event.accept()
            return
        event.ignore()

    def event(self, ev: QEvent) -> bool:
        if ev.type() == QEvent.Type.ToolTip:
            pos = ev.pos()
            idx = self._tab_at(pos)
            if 0 <= idx < len(self._tabs):
                rect = self._tab_rect(idx)
                if self._show_close_for(idx) and self._close_rect(rect).contains(pos):
                    QToolTip.showText(ev.globalPos(), "Close Tab (⌘W)", self)
                else:
                    QToolTip.showText(ev.globalPos(), self._tabs[idx].tooltip, self)
            else:
                QToolTip.hideText()
            return True
        return super().event(ev)

    def leaveEvent(self, event) -> None:
        super().leaveEvent(event)
        changed = self._hover_index != -1 or self._hover_close_index != -1
        self._hover_index = -1
        self._hover_close_index = -1
        if changed:
            self.setCursor(Qt.CursorShape.ArrowCursor)
            self.update()

    def mousePressEvent(self, event) -> None:
        pos = event.position().toPoint()
        idx = self._tab_at(pos)

        if event.button() == Qt.MouseButton.MiddleButton:
            if idx >= 0 and self._can_close_tabs():
                self.tabCloseRequested.emit(idx)
                event.accept()
                return
            super().mousePressEvent(event)
            return

        if event.button() == Qt.MouseButton.RightButton:
            self.tabContextMenuRequested.emit(idx, self.mapToGlobal(pos))
            event.accept()
            return

        if event.button() == Qt.MouseButton.LeftButton:
            if idx >= 0:
                rect = self._tab_rect(idx)
                if self._show_close_for(idx) and self._close_rect(rect).contains(pos):
                    self._pressed_close_index = idx
                    self._pressed_index = -1
                    self._drag_start_pos = None
                    event.accept()
                    self.update()
                    return
                self._pressed_close_index = -1
                self._pressed_index = idx
                self._drag_start_pos = pos
                self._drag_start_global = event.globalPosition().toPoint()
                self._drag_offset_x = pos.x() - rect.left()
                self._drag_visual_x = rect.left()
                if idx != self._current_index:
                    self.tabClicked.emit(idx)
                event.accept()
                return

        super().mousePressEvent(event)

    def mouseMoveEvent(self, event) -> None:
        if self._tear_off_session is not None and self._tear_off_session.active:
            if not (event.buttons() & Qt.MouseButton.LeftButton):
                self._finish_torn_drag()
                event.accept()
                return
            self._tear_off_session.move(self, event.globalPosition().toPoint())
            event.accept()
            return

        pos = event.position().toPoint()

        if (event.buttons() & Qt.MouseButton.LeftButton) and self._pressed_index >= 0 and self._drag_start_pos is not None:
            global_pos = event.globalPosition().toPoint()
            drag_dist = (
                (global_pos - self._drag_start_global).manhattanLength()
                if self._drag_start_global is not None
                else (pos - self._drag_start_pos).manhattanLength()
            )
            if self._tear_off_handler is not None and drag_dist >= QApplication.startDragDistance():
                from floating_pip import is_outside_tear_off_bounds

                tear_idx = self._drag_index if self._dragging and self._drag_index >= 0 else self._pressed_index
                if (
                    0 <= tear_idx < len(self._tabs)
                    and (self._tear_off_can is None or self._tear_off_can(tear_idx))
                    and is_outside_tear_off_bounds(
                        self,
                        pos,
                        global_pos,
                        strip_widget=self._tear_off_strip_widget,
                    )
                ):
                    self._dragging = False
                    self._drag_index = -1
                    self._pressed_index = -1
                    self._drag_start_pos = None
                    self._drag_start_global = None
                    pip_win = self._tear_off_handler(tear_idx, global_pos)
                    if pip_win is not None and self._tear_off_session is not None:
                        self._tear_off_session.begin(self, pip_win, global_pos)
                    self.update()
                    event.accept()
                    return

            if not self._dragging and len(self._tabs) > 1:
                if (pos - self._drag_start_pos).manhattanLength() >= QApplication.startDragDistance():
                    self._dragging = True
                    self._drag_index = self._pressed_index
                    drag_rect = self._tab_rect(self._drag_index)
                    self._drag_offset_x = min(max(0, pos.x() - drag_rect.left()), max(1, drag_rect.width()))
            if self._dragging and 0 <= self._drag_index < len(self._tabs):
                tab_w, _total_w = self._layout_metrics()
                self._drag_visual_x = max(0, min(self.width() - tab_w, pos.x() - self._drag_offset_x))
                center_x = self._drag_visual_x + tab_w // 2 + self._scroll_x
                target_idx = max(0, min(len(self._tabs) - 1, center_x // max(1, tab_w)))
                if target_idx != self._drag_index:
                    old_idx = self._drag_index
                    item = self._tabs.pop(old_idx)
                    self._tabs.insert(target_idx, item)
                    if self._current_index == old_idx:
                        self._current_index = target_idx
                    elif old_idx < self._current_index <= target_idx:
                        self._current_index -= 1
                    elif target_idx <= self._current_index < old_idx:
                        self._current_index += 1
                    self._drag_index = target_idx
                    self._pressed_index = target_idx
                    self._hover_index = target_idx
                    self.tabMoved.emit(old_idx, target_idx)
                self.update()
                event.accept()
                return

        self._update_hover(pos)

    def _update_hover(self, pos: QPoint) -> None:
        idx = self._tab_at(pos) if self.rect().contains(pos) else -1
        close_idx = -1
        if idx >= 0 and self._can_close_tabs() and self._close_rect(self._tab_rect(idx)).contains(pos):
            close_idx = idx
        if idx != self._hover_index or close_idx != self._hover_close_index:
            self._hover_index = idx
            self._hover_close_index = close_idx
            self.setCursor(Qt.CursorShape.PointingHandCursor if idx >= 0 else Qt.CursorShape.ArrowCursor)
            self.update()

    def mouseReleaseEvent(self, event) -> None:
        if self._tear_off_session is not None and self._tear_off_session.active:
            self._finish_torn_drag()
            event.accept()
            return
        pos = event.position().toPoint()
        if event.button() == Qt.MouseButton.LeftButton:
            if self._pressed_close_index >= 0:
                idx = self._pressed_close_index
                self._pressed_close_index = -1
                if 0 <= idx < len(self._tabs) and self._close_rect(self._tab_rect(idx)).contains(pos):
                    self.tabCloseRequested.emit(idx)
                self.update()
                event.accept()
                return
            was_dragging = self._dragging
            self._dragging = False
            self._drag_index = -1
            self._pressed_index = -1
            self._drag_start_pos = None
            self._drag_start_global = None
            if was_dragging:
                self.ensure_visible(self._current_index)
                self.update()
                event.accept()
                return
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
        # Don't abort an active tear-off drag when the strip auto-hides after
        # dropping from 2 tabs to 1; TearOffDragSession finishes on mouse release.
        if self._tear_off_session is None or not self._tear_off_session.active:
            self._finish_torn_drag()
        super().hideEvent(event)

    def mouseDoubleClickEvent(self, event) -> None:
        if event.button() == Qt.MouseButton.LeftButton:
            pos = event.position().toPoint()
            if self._tab_at(pos) < 0:
                self.newTabRequested.emit()
                event.accept()
                return
        super().mouseDoubleClickEvent(event)

    @staticmethod
    def _extract_dropped_paths(mime_data) -> list[Path]:
        if not mime_data or not mime_data.hasUrls():
            return []
        paths: list[Path] = []
        for url in mime_data.urls():
            if url.isLocalFile():
                p = Path(url.toLocalFile())
                if p.exists() or p.is_symlink():
                    paths.append(p)
        return paths

    @staticmethod
    def _extract_dropped_folders(mime_data) -> list[Path]:
        if not mime_data or not mime_data.hasUrls():
            return []
        folders: list[Path] = []
        for url in mime_data.urls():
            if url.isLocalFile():
                p = Path(url.toLocalFile())
                if p.is_dir():
                    folders.append(p)
        return folders

    def _on_spring_load(self) -> None:
        idx = self._spring_tab_index
        self._spring_tab_index = -1
        if 0 <= idx < len(self._tabs) and idx != self._current_index:
            self.tabClicked.emit(idx)

    def _clear_drop_state(self) -> None:
        self._spring_timer.stop()
        self._spring_tab_index = -1
        changed = self._drop_active or self._drop_tab_index != -1 or self._drop_copy_mode
        self._drop_active = False
        self._drop_tab_index = -1
        self._drop_copy_mode = False
        if changed:
            self.update()

    def _handle_drag_hover(self, event) -> None:
        paths = self._extract_dropped_paths(event.mimeData())
        if not paths:
            self._clear_drop_state()
            event.ignore()
            return
        pos = event.position().toPoint()
        idx = self._tab_at(pos)
        mods = event.modifiers()
        is_copy = bool(mods & Qt.KeyboardModifier.AltModifier)

        if 0 <= idx < len(self._tabs):
            self._drop_active = False
            self._drop_tab_index = idx
            self._drop_copy_mode = is_copy
            if idx != self._current_index:
                if self._spring_tab_index != idx:
                    self._spring_tab_index = idx
                    self._spring_timer.start(self.SPRING_LOAD_MS)
            else:
                self._spring_timer.stop()
                self._spring_tab_index = -1
            action = Qt.DropAction.CopyAction if is_copy else Qt.DropAction.MoveAction
            if event.possibleActions() & action:
                event.setDropAction(action)
                event.accept()
            else:
                event.acceptProposedAction()
            self.update()
            return

        # Hovering empty space on the tab bar: accept folders to open as new tabs
        self._spring_timer.stop()
        self._spring_tab_index = -1
        self._drop_tab_index = -1
        self._drop_copy_mode = False
        if self._extract_dropped_folders(event.mimeData()):
            self._drop_active = True
            event.setDropAction(Qt.DropAction.CopyAction)
            event.accept()
            self.update()
        else:
            self._drop_active = False
            self.update()
            event.ignore()

    def dragEnterEvent(self, event) -> None:
        self._handle_drag_hover(event)

    def dragMoveEvent(self, event) -> None:
        self._handle_drag_hover(event)

    def dragLeaveEvent(self, _event) -> None:
        self._clear_drop_state()

    def dropEvent(self, event) -> None:
        paths = self._extract_dropped_paths(event.mimeData())
        pos = event.position().toPoint()
        idx = self._tab_at(pos)
        mods = event.modifiers()
        self._clear_drop_state()

        if 0 <= idx < len(self._tabs) and paths:
            is_copy = bool(mods & Qt.KeyboardModifier.AltModifier)
            action = Qt.DropAction.CopyAction if is_copy else Qt.DropAction.MoveAction
            if event.possibleActions() & action:
                event.setDropAction(action)
                event.accept()
            else:
                event.acceptProposedAction()
            self.filesDroppedOnTab.emit(idx, paths, mods)
            return

        folders = self._extract_dropped_folders(event.mimeData())
        if folders:
            self.foldersDropped.emit(folders)
            event.acceptProposedAction()
        else:
            event.ignore()

    def _paint_tab(self, painter: QPainter, index: int, rect: QRect, *, is_drag_overlay: bool = False) -> None:
        c = self._colors
        dark = self._dark_mode
        tab = self._tabs[index]
        is_selected = index == self._current_index
        is_hovered = index == self._hover_index and not self._dragging

        surface = QColor(c.get("surface", "#26272E" if dark else "#FFFFFF"))
        heading = QColor(c.get("heading", "#2F313A" if dark else "#F2F2F5"))
        line = QColor(c.get("line", "#3A3C47" if dark else "#E1E2E7"))
        text_color = QColor(c.get("text", "#F2F5FA" if dark else "#1D1D1F"))
        muted_color = QColor(c.get("muted", "#A4B0C2" if dark else "#515563"))
        accent = QColor(c.get("accent", "#2A6FD1" if dark else "#2164CC"))

        if is_selected or is_drag_overlay:
            active_bg = QColor("#2D303A") if dark else surface
            painter.fillRect(rect, active_bg)

            # Subtle top accent bar matching macOS modern tab focus
            accent_rect = QRectF(rect.left() + 1, rect.top(), max(0, rect.width() - 2), 2.0)
            painter.fillRect(accent_rect, accent)

            # Crisp side hairlines
            painter.setPen(QPen(line, 1))
            if rect.left() > 0 or is_drag_overlay:
                painter.drawLine(rect.left(), rect.top(), rect.left(), rect.bottom())
            painter.drawLine(rect.right(), rect.top(), rect.right(), rect.bottom())
        else:
            if is_hovered:
                hover_bg = QColor(255, 255, 255, 16) if dark else QColor(0, 0, 0, 12)
                painter.fillRect(rect, hover_bg)

            # Bottom separator under inactive tabs
            painter.setPen(QPen(line, 1))
            painter.drawLine(rect.left(), rect.bottom(), rect.right(), rect.bottom())

            # Subtle Finder vertical divider between adjacent inactive tabs
            next_is_active = (index + 1 == self._current_index) or (index + 1 == self._hover_index and not self._dragging)
            if index + 1 < len(self._tabs) and not is_hovered and not next_is_active:
                div_color = QColor(255, 255, 255, 24) if dark else QColor(0, 0, 0, 28)
                painter.setPen(QPen(div_color, 1))
                painter.drawLine(rect.right(), rect.top() + 8, rect.right(), rect.bottom() - 8)

        # Reserve room for the close button so labels stay in place on hover.
        show_close = self._show_close_for(index) and not is_drag_overlay
        close_rect = self._close_rect(rect)
        right_pad = (rect.right() - close_rect.left() + 4) if self._can_close_tabs() else 10
        left_pad = 10
        content_left = rect.left() + left_pad
        content_right = rect.right() - right_pad
        avail_w = max(0, content_right - content_left)

        font = self._tab_label_font(is_selected)
        painter.setFont(font)
        fm = QFontMetrics(font)

        icon_sz = 14
        icon_gap = 6
        has_icon = not tab.icon.isNull()
        filter_dot_space = 10 if tab.has_filter else 0
        max_text_w = max(0, avail_w - (icon_sz + icon_gap if has_icon else 0) - filter_dot_space)
        elided = fm.elidedText(tab.title, Qt.TextElideMode.ElideRight, max_text_w)
        text_w = fm.horizontalAdvance(elided)

        total_content_w = (icon_sz + icon_gap if has_icon else 0) + text_w + filter_dot_space
        # Center inside the full tab rect when it fits cleanly without overlapping the close button
        centered_x = rect.left() + max(left_pad, (rect.width() - total_content_w) // 2)
        if centered_x + total_content_w > content_right:
            centered_x = max(content_left, content_right - total_content_w)
        x = centered_x

        if has_icon and avail_w >= icon_sz:
            iy = rect.top() + (rect.height() - icon_sz) // 2
            tab.icon.paint(painter, QRect(x, iy, icon_sz, icon_sz))
            x += icon_sz + icon_gap

        label_color = text_color if (is_selected or is_hovered) else muted_color
        painter.setPen(label_color)
        text_rect = QRect(x, rect.top(), max(0, content_right - x - filter_dot_space), rect.height())
        painter.drawText(text_rect, Qt.AlignmentFlag.AlignVCenter | Qt.AlignmentFlag.AlignLeft, elided)

        if tab.has_filter and content_right - (x + text_w) >= 8:
            dot_x = x + text_w + 5
            dot_y = rect.top() + rect.height() / 2.0
            painter.save()
            painter.setPen(Qt.PenStyle.NoPen)
            painter.setBrush(accent)
            painter.drawEllipse(QPointF(dot_x, dot_y), 2.5, 2.5)
            painter.restore()

        if show_close:
            close_hovered = index == self._hover_close_index
            close_pressed = index == self._pressed_close_index
            if close_hovered or close_pressed:
                pill_bg = (
                    QColor(255, 255, 255, 42 if close_pressed else 28)
                    if dark
                    else QColor(0, 0, 0, 32 if close_pressed else 18)
                )
                painter.save()
                painter.setPen(Qt.PenStyle.NoPen)
                painter.setBrush(pill_bg)
                painter.drawRoundedRect(QRectF(close_rect), 4.5, 4.5)
                painter.restore()

            if close_hovered or close_pressed:
                x_color = text_color
            elif is_selected:
                x_color = QColor(muted_color)
            else:
                x_color = QColor(muted_color)
                x_color.setAlpha(190)

            cx = close_rect.center().x() + 0.5
            cy = close_rect.center().y() + 0.5
            r = 3.2
            pen = QPen(x_color, 1.35, Qt.PenStyle.SolidLine, Qt.PenCapStyle.RoundCap)
            painter.setPen(pen)
            painter.drawLine(QPointF(cx - r, cy - r), QPointF(cx + r, cy + r))
            painter.drawLine(QPointF(cx + r, cy - r), QPointF(cx - r, cy + r))

    def paintEvent(self, _event) -> None:
        painter = QPainter(self)
        painter.setRenderHint(QPainter.RenderHint.Antialiasing)

        if self._round_top_left:
            r = 9.0
            w = float(self.width())
            h = float(self.height())
            clip = QPainterPath()
            clip.moveTo(0.0, h)
            clip.lineTo(0.0, r)
            clip.quadTo(0.0, 0.0, r, 0.0)
            clip.lineTo(w, 0.0)
            clip.lineTo(w, h)
            clip.closeSubpath()
            painter.setClipPath(clip)

        c = self._colors
        dark = self._dark_mode
        strip_bg = QColor("#1D1E24") if dark else QColor("#E9EAEE")
        line = QColor(c.get("line", "#3A3C47" if dark else "#E1E2E7"))
        accent = QColor(c.get("accent", "#2A6FD1" if dark else "#2164CC"))

        painter.fillRect(self.rect(), strip_bg)

        # Base bottom border across empty area if any
        painter.setPen(QPen(line, 1))
        painter.drawLine(0, self.height() - 1, self.width(), self.height() - 1)

        # Draw non-dragged tabs first
        for i in range(len(self._tabs)):
            if self._dragging and i == self._drag_index:
                continue
            rect = self._tab_rect(i)
            if rect.right() < 0 or rect.left() > self.width():
                continue
            self._paint_tab(painter, i, rect)

        # Draw dragged tab floating cleanly on top
        if self._dragging and 0 <= self._drag_index < len(self._tabs):
            tab_w, _total_w = self._layout_metrics()
            drag_rect = QRect(self._drag_visual_x, 0, tab_w, self.height())
            self._paint_tab(painter, self._drag_index, drag_rect, is_drag_overlay=True)

        # Drop highlight when dragging files/folders onto a specific tab
        if 0 <= self._drop_tab_index < len(self._tabs):
            drop_rect = self._tab_rect(self._drop_tab_index)
            drop_color = QColor("#2FA85A") if self._drop_copy_mode else accent
            tint = QColor(drop_color)
            tint.setAlpha(46 if dark else 34)
            painter.fillRect(drop_rect, tint)
            pen = QPen(drop_color, 2.0)
            painter.setPen(pen)
            painter.drawRect(QRectF(drop_rect.left() + 1.0, drop_rect.top() + 1.0,
                                    max(0.0, drop_rect.width() - 2.0), max(0.0, drop_rect.height() - 2.0)))

        # Drop highlight when dragging a folder onto empty tab bar space
        if self._drop_active:
            tint = QColor(accent)
            tint.setAlpha(34 if dark else 26)
            painter.fillRect(self.rect(), tint)
            pen = QPen(accent, 1.5)
            painter.setPen(pen)
            painter.drawRect(QRectF(0.75, 0.75, self.width() - 1.5, self.height() - 1.5))

        painter.end()


class FileTabStrip(QFrame):
    """Finder-style integrated tab strip sitting at the top of the File Browser table."""

    tabClicked = Signal(int)
    tabCloseRequested = Signal(int)
    tabMoved = Signal(int, int)
    tabContextMenuRequested = Signal(int, QPoint)
    newTabRequested = Signal()
    foldersDropped = Signal(list)
    filesDroppedOnTab = Signal(int, list, object)

    def __init__(self, parent: QWidget | None = None, *, rounded_top: bool = True):
        super().__init__(parent)
        self._rounded_top = rounded_top
        self.setObjectName("FileTabStrip")
        self.setAttribute(Qt.WidgetAttribute.WA_StyledBackground, True)
        self.setAcceptDrops(True)
        self.setFixedHeight(_FinderTabCanvas.BAR_HEIGHT)
        self._colors: dict[str, str] = {}
        self._dark_mode: bool = True

        layout = QHBoxLayout(self)
        layout.setContentsMargins(0, 0, 0, 0)
        layout.setSpacing(0)

        self.scroll_left_btn = self._make_strip_button("‹", "Scroll tabs left", lambda: self.canvas.scroll_by(-160))
        self.scroll_left_btn.setProperty("leftEdge", True)
        self.scroll_left_btn.setAutoRepeat(True)
        self.scroll_left_btn.hide()
        layout.addWidget(self.scroll_left_btn)

        self.canvas = _FinderTabCanvas(self, rounded_top=rounded_top)
        self.canvas.tabClicked.connect(self.tabClicked)
        self.canvas.tabCloseRequested.connect(self.tabCloseRequested)
        self.canvas.tabMoved.connect(self.tabMoved)
        self.canvas.tabContextMenuRequested.connect(self.tabContextMenuRequested)
        self.canvas.newTabRequested.connect(self.newTabRequested)
        self.canvas.foldersDropped.connect(self.foldersDropped)
        self.canvas.filesDroppedOnTab.connect(self.filesDroppedOnTab)
        self.canvas.scrollStateChanged.connect(self._update_scroll_buttons)
        layout.addWidget(self.canvas, 1)

        self.scroll_right_btn = self._make_strip_button("›", "Scroll tabs right", lambda: self.canvas.scroll_by(160))
        self.scroll_right_btn.setAutoRepeat(True)
        self.scroll_right_btn.hide()
        layout.addWidget(self.scroll_right_btn)

        self.add_divider = QFrame(self)
        self.add_divider.setObjectName("FileTabStripDivider")
        self.add_divider.setFixedWidth(1)
        layout.addWidget(self.add_divider)

        self.new_tab_btn = self._make_strip_button("+", "New Tab (⌘T)", self.newTabRequested.emit, width=32)
        self.new_tab_btn.setObjectName("FileTabNewBtn")
        layout.addWidget(self.new_tab_btn)

    def _make_strip_button(self, text: str, tooltip: str, slot, *, width: int = 24) -> QToolButton:
        btn = QToolButton(self)
        btn.setObjectName("FileTabScrollBtn")
        btn.setText(text)
        btn.setToolTip(tooltip)
        btn.setAccessibleName(tooltip)
        btn.setFixedSize(width, _FinderTabCanvas.BAR_HEIGHT)
        btn.setCursor(Qt.CursorShape.PointingHandCursor)
        btn.setFocusPolicy(Qt.FocusPolicy.NoFocus)
        btn.clicked.connect(slot)
        return btn

    def _update_scroll_buttons(self) -> None:
        tab_space = self.contentsRect().width() - self.new_tab_btn.width() - self.add_divider.width()
        overflow = self.canvas.count() * self.canvas.MIN_TAB_WIDTH > tab_space
        self.scroll_left_btn.setVisible(overflow)
        self.scroll_right_btn.setVisible(overflow)
        self.canvas.set_round_top_left(not overflow)
        if overflow:
            self.scroll_left_btn.setEnabled(self.canvas.can_scroll_left())
            self.scroll_right_btn.setEnabled(self.canvas.can_scroll_right())

    def set_tabs(self, visuals: list[FileTabVisual], current_index: int) -> None:
        self.canvas.set_tabs(visuals, current_index)

    def configure_tear_off(self, *, can_tear_off=None, on_tear_off) -> None:
        """Enable dragging a tab out of this strip into a floating PiP window."""
        self.canvas.configure_tear_off(
            can_tear_off=can_tear_off,
            on_tear_off=on_tear_off,
            strip_widget=self,
        )

    def apply_theme(self, colors: dict[str, str], dark_mode: bool) -> None:
        self._colors = colors
        self._dark_mode = dark_mode
        strip_bg = "#1D1E24" if dark_mode else "#E9EAEE"
        hover_bg = "rgba(255, 255, 255, 0.08)" if dark_mode else "rgba(0, 0, 0, 0.06)"
        pressed_bg = "rgba(255, 255, 255, 0.14)" if dark_mode else "rgba(0, 0, 0, 0.11)"
        top_radius = "9px" if self._rounded_top else "0px"
        c = colors
        self.setStyleSheet(f"""
            #FileTabStrip {{
                background: {strip_bg};
                border: none;
                border-top-left-radius: {top_radius};
                border-top-right-radius: {top_radius};
            }}
            #FileTabStripDivider {{
                background: {c["line"]};
                border: none;
            }}
            #FileTabNewBtn, #FileTabScrollBtn {{
                background: {strip_bg};
                color: {c["muted"]};
                border: none;
                border-bottom: 1px solid {c["line"]};
                font-size: 16px;
                font-weight: 500;
                padding-bottom: 1px;
            }}
            #FileTabScrollBtn[leftEdge="true"] {{
                border-top-left-radius: {top_radius};
            }}
            #FileTabNewBtn {{
                border-top-right-radius: {top_radius};
            }}
            #FileTabNewBtn:hover, #FileTabScrollBtn:hover {{
                background: {hover_bg};
                color: {c["text"]};
            }}
            #FileTabNewBtn:pressed, #FileTabScrollBtn:pressed {{
                background: {pressed_bg};
                color: {c["text"]};
            }}
            #FileTabScrollBtn:disabled {{
                color: {c["button_disabled_text"]};
            }}
        """)
        self.canvas.set_theme(colors, dark_mode)

    def wheelEvent(self, event: QWheelEvent) -> None:
        self.canvas.wheelEvent(event)

    def dragEnterEvent(self, event) -> None:
        if _FinderTabCanvas._extract_dropped_folders(event.mimeData()):
            event.acceptProposedAction()
        else:
            event.ignore()

    def dropEvent(self, event) -> None:
        folders = _FinderTabCanvas._extract_dropped_folders(event.mimeData())
        if folders:
            self.foldersDropped.emit(folders)
            event.acceptProposedAction()
        else:
            event.ignore()
