"""Local project workspace and native code editor for File Cleaner."""

import codecs
from dataclasses import dataclass
import os
from pathlib import Path
import re
import stat
import subprocess
from uuid import uuid4

from PySide6.QtCore import (
    QFileSystemWatcher, QIODevice, QRect, QSaveFile,
    Qt, QTimer,
)
from PySide6.QtGui import (
    QColor, QFontDatabase, QKeySequence, QPainter, QShortcut, QSyntaxHighlighter,
    QTextCharFormat, QTextCursor, QTextDocument,
)
from PySide6.QtWidgets import (
    QCheckBox, QFileDialog, QFrame, QHBoxLayout, QLabel,
    QLineEdit, QListWidget, QListWidgetItem, QMenu, QMessageBox, QPlainTextEdit, QPushButton,
    QSizePolicy, QStackedWidget, QTabWidget, QToolButton, QVBoxLayout, QWidget,
)

from floating_pip import FloatingPiPWindow
from preview_renderers import _get_code_pygments_style, _get_code_lexer
from scan_cache import read_json, write_json
from ui_widgets import WorkspaceTabBar, make_ui_icon, workspace_tab_styles


MAX_FILE_BYTES = 4 * 1024 * 1024
MAX_HIGHLIGHT_CHARS = 128 * 1024
NEWLINES = re.compile(r"\r\n|\r|\n")
NON_TEXT = re.compile(r"[\x00-\x08\x0b\x0c\x0e-\x1f\x7f\u2028\u2029]")


@dataclass(frozen=True)
class Project:
    key: str
    name: str
    folders: tuple[Path, ...]

    @classmethod
    def single_folder(cls, path, name=None):
        return cls(str(path), name or path.name or str(path), (path,))

    @classmethod
    def load(cls, state):
        if not isinstance(state, dict):
            return None
        key, name, entries = state.get("id"), state.get("name"), state.get("folders")
        if not isinstance(key, str) or not key or not isinstance(name, str) or not isinstance(entries, list):
            return None
        folders = tuple(dict.fromkeys(
            Path(path) for path in entries
            if isinstance(path, str) and Path(path).is_absolute() and ".git" not in Path(path).parts
        ))
        if folders:
            return cls(key, name, folders)
        return None

    def state(self):
        return {"id": self.key, "name": self.name, "folders": list(map(str, self.folders))}

    def folder_for(self, path):
        return max((folder for folder in self.folders if path.is_relative_to(folder)),
                   key=lambda folder: len(folder.parts), default=None)


def read_source(path):
    descriptor = os.open(path, os.O_RDONLY | os.O_NONBLOCK | os.O_NOFOLLOW)
    try:
        if not stat.S_ISREG(os.fstat(descriptor).st_mode):
            raise ValueError("Choose a regular text file.")
        with os.fdopen(descriptor, "rb", closefd=False) as stream:
            data = stream.read(MAX_FILE_BYTES + 1)
    finally:
        os.close(descriptor)
    if len(data) > MAX_FILE_BYTES:
        raise ValueError("The editor supports text files up to 4 MiB.")
    return data


def decode_source(data):
    encoding, bom = "utf-8", b""
    for marker, codec in (
        (codecs.BOM_UTF32_LE, "utf-32-le"), (codecs.BOM_UTF32_BE, "utf-32-be"),
        (codecs.BOM_UTF8, "utf-8"), (codecs.BOM_UTF16_LE, "utf-16-le"),
        (codecs.BOM_UTF16_BE, "utf-16-be"),
    ):
        if data.startswith(marker):
            encoding, bom = codec, marker
            break
    try:
        source = data[len(bom):].decode(encoding)
    except UnicodeDecodeError as exc:
        raise ValueError("Choose a UTF-8 text file or a Unicode file with a byte order mark.") from exc
    if NON_TEXT.search(source):
        raise ValueError("This file contains binary data or unsupported control characters.")
    newline = NEWLINES.search(source)
    return NEWLINES.sub("\n", source), encoding, bom, newline[0] if newline else "\n"


class CodeHighlighter(QSyntaxHighlighter):
    def __init__(self, editor):
        self.lines = []
        self.editor = editor
        super().__init__(editor.document())

    def refresh(self):
        self.lines = []
        if self.editor.document().characterCount() <= MAX_HIGHLIGHT_CHARS:
            try:
                source = self.editor.source_text()
                lexer, _label = _get_code_lexer(self.editor.path, source)
                if lexer is not None:
                    style = _get_code_pygments_style(self.editor.app.dark_mode)
                    if not isinstance(style, str):
                        self.colorize(lexer, source, style)
            except (KeyError, NotImplementedError, ValueError):
                self.lines = []
        self.rehighlight()

    def colorize(self, lexer, source, style):
        self.lines = [[]]
        formats = {}
        column = 0
        for _, token, value in lexer.get_tokens_unprocessed(source):
            if token not in formats:
                details = style.style_for_token(token)
                color = details["color"]
                fmt = QTextCharFormat()
                if color:
                    fmt.setForeground(QColor(f"#{color}"))
                formats[token] = fmt if color else None
            fmt = formats[token]
            for index, chunk in enumerate(value.split("\n")):
                if index:
                    self.lines.append([])
                    column = 0
                width = len(chunk.encode("utf-16-le")) // 2
                if width and fmt is not None:
                    self.lines[-1].append((column, width, fmt))
                column += width

    def highlightBlock(self, text):
        number = self.currentBlock().blockNumber()
        if number < len(self.lines):
            for column, width, fmt in self.lines[number]:
                self.setFormat(column, width, fmt)


class LineNumbers(QWidget):
    def paintEvent(self, event):
        editor = self.parentWidget()
        painter = QPainter(self)
        painter.fillRect(event.rect(), QColor(editor.app.colors["alternate"]))
        painter.setPen(QColor(editor.app.colors["quiet"]))
        painter.setFont(editor.font())
        block = editor.firstVisibleBlock()
        bottom = event.rect().bottom()
        while block.isValid():
            top = round(editor.blockBoundingGeometry(block).translated(editor.contentOffset()).top())
            if top > bottom:
                break
            height = round(editor.blockBoundingRect(block).height())
            if block.isVisible():
                painter.drawText(0, top, self.width() - 7, height,
                                 Qt.AlignmentFlag.AlignRight | Qt.AlignmentFlag.AlignVCenter,
                                 str(block.blockNumber() + 1))
            block = block.next()


class CodeDocument(QPlainTextEdit):
    def __init__(self, path, app, data, parent):
        super().__init__(parent)
        self.path = path
        self.app = app
        self.setFont(QFontDatabase.systemFont(QFontDatabase.SystemFont.FixedFont))
        self.setLineWrapMode(QPlainTextEdit.LineWrapMode.NoWrap)
        self.setTabStopDistance(4 * self.fontMetrics().horizontalAdvance(" "))
        self.numbers = LineNumbers(self)
        self.blockCountChanged.connect(self.update_gutter)
        self.updateRequest.connect(self.scroll_gutter)
        self.highlighter = CodeHighlighter(self)
        self.highlight_delay = QTimer(self)
        self.highlight_delay.setInterval(180)
        self.highlight_delay.setSingleShot(True)
        self.highlight_delay.timeout.connect(self.highlighter.refresh)
        self.textChanged.connect(lambda: self.highlight_delay.start())
        self.load(data)
        self.update_gutter()

    def update_gutter(self):
        width = self.fontMetrics().horizontalAdvance("9") * max(2, len(str(self.blockCount()))) + 16
        self.setViewportMargins(width, 0, 0, 0)
        area = self.contentsRect()
        self.numbers.setGeometry(QRect(area.left(), area.top(), width, area.height()))
        self.numbers.update()

    def scroll_gutter(self, rect, dy):
        if dy:
            self.numbers.scroll(0, dy)
        else:
            self.numbers.update(0, rect.y(), self.numbers.width(), rect.height())

    def resizeEvent(self, event):
        super().resizeEvent(event)
        self.update_gutter()

    def source_text(self):
        lines = []
        block = self.document().begin()
        while block.isValid():
            lines.append(block.text())
            block = block.next()
        return "\n".join(lines)

    def load(self, data):
        source, self.encoding, self.bom, self.newline = decode_source(data)
        line = self.textCursor().blockNumber()
        self.original = data
        self.disk_error = ""
        self.setPlainText(source)
        block = self.document().findBlockByNumber(min(line, self.blockCount() - 1))
        self.setTextCursor(QTextCursor(block))
        self.document().setModified(False)

    def keyPressEvent(self, event):
        if event.key() in (Qt.Key.Key_Return, Qt.Key.Key_Enter) and not event.modifiers():
            cursor = self.textCursor()
            before = cursor.block().text().encode("utf-16-le")[:cursor.positionInBlock() * 2]
            indent = re.match(r"[ \t]*", before.decode("utf-16-le", errors="ignore"))[0]
            cursor.insertText("\n" + indent)
            self.setTextCursor(cursor)
            return
        super().keyPressEvent(event)


class ProjectSetup(QFrame):
    """Create a project using the current selection in File Cleaner's file browser."""

    def __init__(self, app, parent):
        super().__init__(parent)
        self.app = app
        self.folders = []
        self.parent_folder = None
        self.candidates = ()
        self.new_folder = False
        self.editing = None
        self.setObjectName("ProjectSetup")

        layout = QVBoxLayout(self)
        layout.setContentsMargins(14, 12, 14, 12)
        layout.setSpacing(8)
        self.heading = QLabel("Create Project", self)
        self.heading.setObjectName("ProjectSetupHeading")
        layout.addWidget(self.heading)

        self.name = QLineEdit(self)
        self.name.setPlaceholderText("Project name")
        self.name.setAccessibleName("Project name")
        self.name.textChanged.connect(self.update_create_button)
        layout.addWidget(self.name)

        self.folder_heading = QLabel("Source Folders", self)
        self.folder_heading.setObjectName("ProjectSourceHeading")
        layout.addWidget(self.folder_heading)
        folder_card = QFrame(self)
        folder_card.setObjectName("ProjectSource")
        folder_layout = QHBoxLayout(folder_card)
        folder_layout.setContentsMargins(10, 7, 8, 7)
        details = QVBoxLayout()
        details.setSpacing(2)
        self.hint = QLabel(folder_card)
        self.hint.setObjectName("ProjectSourceHint")
        self.hint.setWordWrap(True)
        self.location = QLabel(folder_card)
        self.location.setObjectName("ProjectSourcePath")
        self.location.setTextFormat(Qt.TextFormat.PlainText)
        self.location.setSizePolicy(QSizePolicy.Policy.Ignored, QSizePolicy.Policy.Preferred)
        details.addWidget(self.hint)
        details.addWidget(self.location)
        folder_layout.addLayout(details, 1)
        self.add_folder = QPushButton("Add Folders", folder_card)
        self.add_folder.clicked.connect(self.select_folder)
        folder_layout.addWidget(self.add_folder)
        layout.addWidget(folder_card)

        self.folder_list = QListWidget(self)
        self.folder_list.setMaximumHeight(84)
        self.folder_list.setAccessibleName("Selected project folders")
        layout.addWidget(self.folder_list)

        actions = QHBoxLayout()
        self.git = QCheckBox("Initialize Git", self)
        actions.addWidget(self.git)
        self.remove_folder = QPushButton("Remove Folder", self)
        self.remove_folder.clicked.connect(self.remove_selected_folder)
        self.folder_list.currentRowChanged.connect(lambda row: self.remove_folder.setEnabled(row >= 0))
        actions.addWidget(self.remove_folder)
        actions.addStretch(1)
        cancel = QPushButton("Cancel", self)
        cancel.clicked.connect(self.cancel)
        actions.addWidget(cancel)
        self.create = QPushButton("Create Project", self)
        self.create.setObjectName("ProjectCreate")
        self.create.clicked.connect(self.submit)
        self.name.returnPressed.connect(self.create.click)
        actions.addWidget(self.create)
        layout.addLayout(actions)
        self.hide()

    def begin(self, *, new_folder, project=None):
        self.new_folder = new_folder
        self.editing = project
        self.folders = list(project.folders) if project else []
        self.parent_folder = None
        self.candidates = ()
        self.heading.setText("Edit Project Folders" if project else "Create Project")
        self.create.setText("Save Project" if project else "Create Project")
        self.name.setText(project.name if project else "")
        self.git.setChecked(False)
        self.git.setVisible(new_folder)
        self.folder_heading.setText("Project Folders" if new_folder else "Source Folders")
        self.show()
        self.refresh_folder_list()
        self.update_selection()
        self.name.setFocus()

    def update_selection(self):
        if self.isHidden():
            return
        current = self.app.path
        selected = [current / item.name for item in self.app.selected_items() if item.kind == "Folder"] if current else []
        self.candidates = tuple(selected or ([current] if current else []))
        choosing_parent = self.new_folder and self.parent_folder is None
        if choosing_parent:
            self.hint.setText("Choose one parent folder for the new project folder.")
        else:
            self.hint.setText("Select folders below or add the folder you’re browsing.")
        self.add_folder.setText("Set Parent Folder" if choosing_parent else "Add Folders")
        self.add_folder.setEnabled(bool(self.candidates) and (not choosing_parent or len(self.candidates) == 1))
        self.update_location()
        self.update_create_button()

    def update_location(self):
        text = ", ".join(map(str, self.candidates)) or "Choose folders in File Cleaner"
        width = self.location.contentsRect().width()
        self.location.setText(self.location.fontMetrics().elidedText(text, Qt.TextElideMode.ElideMiddle, width))
        self.location.setToolTip(text)

    def resizeEvent(self, event):
        super().resizeEvent(event)
        self.update_location()

    def select_folder(self):
        if not self.add_folder.isEnabled():
            return
        try:
            additions = tuple(path.resolve(strict=True) for path in self.candidates)
            if any(not folder.is_dir() or ".git" in folder.parts for folder in additions):
                raise ValueError("Choose project folders outside Git’s internal directory.")
        except (OSError, RuntimeError, ValueError) as exc:
            QMessageBox.warning(self, "Couldn’t add folders", str(exc))
            return
        if self.new_folder and self.parent_folder is None:
            self.parent_folder = additions[0]
        else:
            self.folders = list(dict.fromkeys([*self.folders, *additions]))
        if self.folders and not self.new_folder and not self.name.text().strip():
            folder = self.folders[0]
            self.name.setText(folder.name or str(folder))
        self.refresh_folder_list()
        self.update_selection()

    def refresh_folder_list(self):
        self.folder_list.clear()
        if self.parent_folder is not None:
            item = QListWidgetItem(f"Parent folder · {self.parent_folder}")
            item.setToolTip(str(self.parent_folder))
            self.folder_list.addItem(item)
        for folder in self.folders:
            primary = not self.new_folder and folder == self.folders[0]
            item = QListWidgetItem(f"Default folder · {folder}" if primary else str(folder))
            item.setToolTip(str(folder))
            self.folder_list.addItem(item)
        self.folder_list.setVisible(self.folder_list.count() > 0)
        self.remove_folder.setVisible(self.folder_list.count() > 0)
        self.remove_folder.setEnabled(False)

    def remove_selected_folder(self):
        row = self.folder_list.currentRow()
        if row < 0:
            return
        if self.parent_folder is not None and row == 0:
            self.parent_folder = None
        else:
            del self.folders[row - int(self.parent_folder is not None)]
        self.refresh_folder_list()
        self.update_selection()

    def update_create_button(self):
        name = self.name.text().strip()
        valid = bool(name)
        if self.new_folder:
            valid = valid and name not in {".", "..", ".git"} and not any(char in name for char in "/:\x00")
        self.create.setEnabled(valid and bool(self.parent_folder if self.new_folder else self.folders))

    def submit(self):
        if not self.create.isEnabled():
            return
        name = self.name.text().strip()
        if self.new_folder:
            self.app.project_editor.create_project(self.parent_folder, name, self.git.isChecked(), self.folders)
        else:
            key = self.editing.key if self.editing else uuid4().hex
            self.app.open_project(Project(key, name, tuple(self.folders)))

    def cancel(self):
        self.hide()
        self.app.tree.setFocus()

    def apply_theme(self):
        c = self.app.colors
        self.add_folder.setIcon(make_ui_icon("folder_choose", c["text"], 14))
        self.setStyleSheet(f"""
            #ProjectSetup {{
                background: {c["surface"]}; border: 1px solid {c["line"]}; border-radius: 10px;
            }}
            #ProjectSetupHeading {{ color: {c["text"]}; font-size: 16px; font-weight: 700; }}
            #ProjectSourceHeading {{ color: {c["text"]}; font-size: 12px; font-weight: 600; }}
            #ProjectSource {{
                background: {c["alternate"]}; border: 1px solid {c["line"]}; border-radius: 8px;
            }}
            #ProjectSourceHint {{ color: {c["muted"]}; font-size: 11px; }}
            #ProjectSourcePath {{ color: {c["text"]}; font-size: 12px; }}
            #ProjectCreate {{
                background: {c["accent"]}; color: {c["selected_text"]}; border: none;
                border-radius: 7px; padding: 6px 12px; font-weight: 600;
            }}
            #ProjectCreate:hover {{ background: {c["accent_hover"]}; }}
            #ProjectCreate:disabled {{ background: {c["line"]}; color: {c["muted"]}; }}
        """)


class EditorTabs(QTabWidget):
    def __init__(self, parent=None):
        super().__init__(parent)
        self.setObjectName("EditorTabs")
        bar = WorkspaceTabBar(self)
        self.setTabBar(bar)
        self.setDocumentMode(True)
        self.setMovable(True)
        bar.setDrawBase(False)
        bar.setExpanding(False)
        bar.setElideMode(Qt.TextElideMode.ElideRight)
        bar.setUsesScrollButtons(True)


class ProjectEditor(QWidget):
    def __init__(self, app, parent):
        super().__init__(parent)
        self.app = app
        self.setSizePolicy(QSizePolicy.Policy.Ignored, QSizePolicy.Policy.Ignored)
        self.project = None
        self.documents = {}
        self._pip_windows = {}
        self._last_pip_window_state = None
        self.recent_path = app.settings_path.with_name("projects.json")
        saved = read_json(self.recent_path)
        projects = saved.get("projects") if isinstance(saved, dict) else None
        if isinstance(projects, list):
            self.recent = [project for entry in projects if (project := Project.load(entry)) is not None]
        else:
            paths = saved.get("recent") if isinstance(saved, dict) else saved
            names = saved.get("names") if isinstance(saved, dict) else None
            names = names if isinstance(names, dict) else {}
            self.recent = []
            if isinstance(paths, list):
                for path in dict.fromkeys(entry for entry in paths if isinstance(entry, str)):
                    if Path(path).is_absolute():
                        name = names.get(path)
                        self.recent.append(Project.single_folder(Path(path), name if isinstance(name, str) else None))

        self.watcher = QFileSystemWatcher(self)
        self.watcher.fileChanged.connect(self.refresh_file)
        self.tabs = EditorTabs(self)
        tab_bar = self.tabs.tabBar()
        tab_bar.tabCloseRequested.connect(self.close_tab)
        tab_bar.configure_tear_off(
            tab_for_index=lambda idx: self.tabs.widget(idx),
            can_tear_off=lambda ed: ed is not None,
            on_tear_off=lambda ed, gpos: self.enter_tab_pip(ed, anchor_global_pos=gpos, drag_detach=True),
            strip_widget=self.tabs,
        )
        tab_bar.setContextMenuPolicy(Qt.ContextMenuPolicy.CustomContextMenu)
        tab_bar.customContextMenuRequested.connect(self._show_tab_context_menu)
        self.tabs.currentChanged.connect(self.update_context)
        self.body = QStackedWidget()
        empty = QLabel("Open a code file from the File Browser.")
        empty.setAlignment(Qt.AlignmentFlag.AlignCenter)
        empty.setWordWrap(True)
        self.body.addWidget(empty)
        self.body.addWidget(self.tabs)

        toolbar = QHBoxLayout()
        self.add_button(toolbar, "New File", self.new_file)
        self.save_btn = self.add_button(toolbar, "Save", self.save_current)
        toolbar.addStretch(1)

        self.find_bar = QWidget()
        find_layout = QHBoxLayout(self.find_bar)
        find_layout.setContentsMargins(0, 0, 0, 0)
        self.query = QLineEdit()
        self.query.setPlaceholderText("Find in file")
        self.query.returnPressed.connect(self.find_next)
        find_layout.addWidget(self.query, 1)
        for direction, label, action in (
            (Qt.ArrowType.UpArrow, "Previous match", lambda: self.find_next(backward=True)),
            (Qt.ArrowType.DownArrow, "Next match", self.find_next),
            (Qt.ArrowType.NoArrow, "Close find", self.find_bar.hide),
        ):
            button = QToolButton(self.find_bar)
            button.setArrowType(direction)
            if direction == Qt.ArrowType.NoArrow:
                button.setText("×")
            button.setToolTip(label)
            button.setAccessibleName(label)
            button.clicked.connect(action)
            find_layout.addWidget(button)
        self.find_bar.hide()

        status_bar = QHBoxLayout()
        self.status = QLabel()
        self.status.setTextFormat(Qt.TextFormat.PlainText)
        self.status.setMinimumWidth(0)
        status_bar.addWidget(self.status, 1)
        self.reload_btn = self.add_button(status_bar, "Reload", self.reload_current)
        self.reload_btn.hide()

        layout = QVBoxLayout(self)
        layout.setContentsMargins(8, 6, 8, 6)
        layout.setSpacing(5)
        layout.addLayout(toolbar)
        layout.addWidget(self.find_bar)
        layout.addWidget(self.body, 1)
        layout.addLayout(status_bar)

        shortcut = QShortcut(QKeySequence(QKeySequence.StandardKey.Save), self)
        shortcut.setContext(Qt.ShortcutContext.WidgetWithChildrenShortcut)
        shortcut.activated.connect(self.save_current)
        self.apply_theme()
        self.update_context()

    def add_button(self, layout, text, slot):
        button = QPushButton(text, self)
        button.clicked.connect(slot)
        layout.addWidget(button)
        return button

    def apply_theme(self):
        c = self.app.colors
        self.setStyleSheet(f"""
            #EditorTabs {{ background: {c["heading"]}; }}
            #EditorTabs::pane {{ border: none; border-top: 1px solid {c["line"]}; }}
            {workspace_tab_styles(c)}
            QPlainTextEdit {{
                background: {c["surface"]}; color: {c["text"]};
                border: 1px solid {c["line"]}; selection-background-color: {c["accent"]};
                selection-color: {c["selected_text"]};
            }}
        """)
        for editor in self.documents.values():
            editor.numbers.update()
            editor.highlighter.refresh()
        for pip_win in list(self._pip_windows.values()):
            pip_win.apply_theme()

    @property
    def current(self):
        return self.tabs.currentWidget()

    @property
    def root(self):
        return self.project.folders[0] if self.project else None

    def set_project(self, project):
        self.project = project
        self.find_bar.hide()
        self.update_context()

    def remember(self, project):
        self.recent = [project] + [entry for entry in self.recent if entry.key != project.key]
        try:
            write_json(self.recent_path, {"projects": [entry.state() for entry in self.recent]})
        except OSError as exc:
            QMessageBox.warning(self.app, "Couldn’t save recent projects", str(exc))

    def create_project(self, parent, name, initialize_git, sources):
        if not self.app.can_switch_project() or not self.can_close():
            return
        root = parent / name
        try:
            root.mkdir()
        except OSError as exc:
            QMessageBox.warning(self.app, "Couldn’t create project", str(exc))
            return
        if initialize_git:
            try:
                result = subprocess.run(
                    ["/usr/bin/git", "init"], cwd=root, capture_output=True, text=True, timeout=8,
                    env={key: val for key, val in os.environ.items() if not key.startswith("GIT_")},
                )
                if result.returncode:
                    raise OSError(result.stderr.strip() or "Git could not initialize the repository.")
            except (OSError, subprocess.TimeoutExpired) as exc:
                QMessageBox.warning(self.app, "Project created without Git", str(exc))
        self.app.open_project(Project(uuid4().hex, name, (root, *sources)), editor_confirmed=True)

    def workspace_state(self):
        docked = [str(self.tabs.widget(i).path) for i in range(self.tabs.count())]
        floating = [str(ed.path) for ed in self._pip_windows if str(ed.path) not in docked]
        pip_files = {}
        for ed, pip_win in self._pip_windows.items():
            pip_files[str(ed.path)] = {
                "tab_index": getattr(ed, "_pip_tab_index", None),
                "window": pip_win.window_state(),
            }
        return {
            "root": str(self.root) if self.root else None,
            "definition": self.project.state() if self.project else None,
            "editor_open": self.app.ai_chat.editor_selected(),
            "files": docked + floating,
            "active": self.tabs.currentIndex(),
            "pip_files": pip_files,
            "last_pip_window": self._last_pip_window_state,
        }

    def restore_workspace(self, state):
        if not isinstance(state, dict):
            return
        last_pip = state.get("last_pip_window")
        if isinstance(last_pip, dict):
            self._last_pip_window_state = last_pip
        project = Project.load(state.get("definition"))
        if project is None and isinstance(state.get("root"), str):
            root = Path(state["root"])
            if root.is_absolute() and ".git" not in root.parts:
                project = next((entry for entry in self.recent if entry.key == str(root)), Project.single_folder(root))
        if project is None:
            return
        self.set_project(project)
        files = state.get("files")
        active = state.get("active")
        pip_files = state.get("pip_files") if isinstance(state.get("pip_files"), dict) else {}
        selected = None
        pending_pip = []
        if isinstance(files, list):
            for index, path in enumerate(files):
                if isinstance(path, str):
                    editor = self.open_file(self.root / path, quiet=True)
                    if editor is not None:
                        pip_meta = pip_files.get(str(editor.path)) or pip_files.get(path)
                        if isinstance(pip_meta, dict):
                            pending_pip.append((editor, pip_meta))
                        elif index == active:
                            selected = editor
        if selected is not None:
            self.tabs.setCurrentWidget(selected)
        if pending_pip:
            QTimer.singleShot(0, lambda items=pending_pip: self._restore_pip_editors(items))

    def _restore_pip_editors(self, items):
        for editor, meta in items:
            if editor.path not in self.documents or editor in self._pip_windows:
                continue
            win_state = meta.get("window") if isinstance(meta.get("window"), dict) else None
            pip_win = self.enter_tab_pip(editor, saved_window_state=win_state, _from_restore=True)
            if pip_win is not None and type(meta.get("tab_index")) is int:
                editor._pip_tab_index = meta["tab_index"]

    def checked_path(self, path, strict=True):
        candidate = path.resolve(strict=strict)
        folder = self.project.folder_for(candidate) if self.project else None
        if folder is None:
            raise ValueError("Choose a file inside one of the project folders.")
        if ".git" in candidate.parts:
            raise ValueError("Choose a project file outside Git’s internal directory.")
        return candidate

    def open_file(self, path, *, quiet=False):
        try:
            path = self.checked_path(path)
            existing = self.documents.get(path)
            if existing is not None:
                pip_win = self._pip_windows.get(existing)
                if pip_win is not None:
                    pip_win.show()
                    pip_win.raise_()
                    if not quiet:
                        self.refresh_file(str(path))
                        existing.setFocus()
                    return existing
                self.tabs.setCurrentWidget(existing)
                if not quiet:
                    self.refresh_file(str(path))
                    existing.setFocus()
                return existing
            editor = CodeDocument(path, self.app, read_source(path), self.tabs)
        except (OSError, RuntimeError, ValueError) as exc:
            if not quiet:
                QMessageBox.warning(self.app, "Couldn’t open file", str(exc))
            return None
        self.documents[path] = editor
        index = self.tabs.addTab(editor, path.name)
        self.tabs.setTabToolTip(index, str(path))
        editor.document().modificationChanged.connect(lambda _dirty: self.update_tab(editor))
        editor.cursorPositionChanged.connect(self.update_context)
        self.watch(path)
        self.tabs.setCurrentWidget(editor)
        if not quiet:
            editor.setFocus()
        return editor

    def new_file(self):
        folder = self.current.path.parent if self.current else self.root
        current = self.app.path
        selected = self.app.selected_items()
        if current is not None:
            if len(selected) == 1 and selected[0].kind == "Folder":
                current = current / selected[0].name
            try:
                folder = self.checked_path(current)
            except (OSError, RuntimeError, ValueError):
                pass
        name, _filter = QFileDialog.getSaveFileName(
            self.app, "New File", str(folder), options=QFileDialog.Option.DontConfirmOverwrite
        )
        if not name:
            return
        try:
            path = self.checked_path(Path(name), strict=False)
            with path.open("xb"):
                pass
        except (OSError, RuntimeError, ValueError) as exc:
            QMessageBox.warning(self.app, "Couldn’t create file", str(exc))
            return
        self.open_file(path)

    def watch(self, path):
        name = str(path)
        if name not in self.watcher.files() and path.is_file():
            self.watcher.addPath(name)

    def refresh_file(self, name):
        editor = self.documents.get(Path(name))
        if editor is None:
            return
        try:
            if self.checked_path(editor.path) != editor.path:
                raise ValueError("The file now points to a different location.")
            data = read_source(editor.path)
            self.watch(editor.path)
            if data == editor.original:
                editor.disk_error = ""
            elif editor.document().isModified():
                editor.disk_error = "Changed on disk. Copy your edits before reloading."
            else:
                editor.load(data)
        except (OSError, RuntimeError, ValueError) as exc:
            editor.disk_error = f"Couldn’t reload from disk. {exc}"
        self.update_tab(editor)

    def refresh_open_files(self):
        for path in self.documents:
            self.refresh_file(str(path))

    def reload_current(self):
        editor = self.current
        if editor is None:
            return
        if editor.document().isModified():
            answer = QMessageBox.question(
                self.app, "Reload from disk?", "Discard the unsaved changes in this tab?",
                QMessageBox.StandardButton.Discard | QMessageBox.StandardButton.Cancel,
                QMessageBox.StandardButton.Cancel,
            )
            if answer != QMessageBox.StandardButton.Discard:
                return
        try:
            if self.checked_path(editor.path) != editor.path:
                raise ValueError("The file now points to a different location.")
            editor.load(read_source(editor.path))
        except (OSError, RuntimeError, ValueError) as exc:
            QMessageBox.warning(self.app, "Couldn’t reload file", str(exc))
            return
        self.watch(editor.path)
        self.update_tab(editor)

    def save_current(self):
        if self.current is not None:
            self.save_file(self.current)

    def save_file(self, editor):
        if not editor.document().isModified():
            return True
        try:
            if self.checked_path(editor.path) != editor.path:
                raise ValueError("The file now points to a different location.")
            if read_source(editor.path) != editor.original:
                raise ValueError("The file has changed on disk. Copy your edits before reloading.")
            source = editor.source_text()
            if NON_TEXT.search(source):
                raise ValueError("The file contains unsupported control characters.")
            data = editor.bom + source.replace("\n", editor.newline).encode(editor.encoding)
            if len(data) > MAX_FILE_BYTES:
                raise ValueError("The editor supports text files up to 4 MiB.")
            output = QSaveFile(str(editor.path))
            if not output.open(QIODevice.OpenModeFlag.WriteOnly):
                raise OSError(output.errorString())
            if output.write(data) != len(data):
                raise OSError(output.errorString())
            if self.checked_path(editor.path) != editor.path or read_source(editor.path) != editor.original:
                output.cancelWriting()
                raise ValueError("The file has changed on disk. Copy your edits before reloading.")
            if not output.commit():
                raise OSError(output.errorString())
        except (OSError, RuntimeError, ValueError) as exc:
            QMessageBox.warning(self.app, "Couldn’t save file", str(exc))
            self.refresh_file(str(editor.path))
            return False
        editor.original = data
        editor.disk_error = ""
        editor.document().setModified(False)
        self.watch(editor.path)
        self.update_tab(editor)
        return True

    def update_tab(self, editor):
        dirty = " •" if editor.document().isModified() else ""
        label = editor.path.name + dirty
        index = self.tabs.indexOf(editor)
        if index >= 0:
            self.tabs.setTabText(index, label)
        pip_win = self._pip_windows.get(editor)
        if pip_win is not None:
            pip_win.set_title(
                label,
                tooltip=f"{editor.path}\nDrag to move · Double-click to return to Code Editor",
            )
        if editor is self.current:
            self.update_context()

    def update_context(self):
        editor = self.current
        self.body.setCurrentIndex(int(editor is not None))
        self.save_btn.setEnabled(editor is not None and editor.document().isModified())
        self.reload_btn.setVisible(editor is not None and bool(editor.disk_error))
        if editor is None:
            self.status.clear()
        else:
            cursor = editor.textCursor()
            position = f"Ln {cursor.blockNumber() + 1}, Col {cursor.positionInBlock() + 1}"
            folder = self.project.folder_for(editor.path)
            location = str(editor.path.relative_to(folder)) if folder else str(editor.path)
            if folder and len(self.project.folders) > 1:
                location = str(Path(folder.name) / location)
            self.status.setText(editor.disk_error or f"{location}   ·   {position}")
        if self.app.ai_chat is not None:
            self.app.ai_chat.refresh_context()

    def show_find(self):
        if self.current is not None:
            self.find_bar.show()
            self.query.setFocus()
            self.query.selectAll()

    def find_next(self, *, backward=False):
        editor = self.current
        query = self.query.text()
        if editor is None or not query:
            return
        flags = QTextDocument.FindFlag.FindBackward if backward else QTextDocument.FindFlag(0)
        if not editor.find(query, flags):
            edge = QTextCursor(editor.document())
            edge.movePosition(QTextCursor.MoveOperation.End if backward else QTextCursor.MoveOperation.Start)
            match = editor.document().find(query, edge, flags)
            if match.isNull():
                self.status.setText("No matches")
                return
            editor.setTextCursor(match)

    def confirm_close(self, editor):
        if not editor.document().isModified():
            return True
        answer = QMessageBox.question(
            self.app, "Unsaved changes", f"Save changes to {editor.path.name}?",
            QMessageBox.StandardButton.Save | QMessageBox.StandardButton.Discard | QMessageBox.StandardButton.Cancel,
            QMessageBox.StandardButton.Save,
        )
        return answer == QMessageBox.StandardButton.Discard or (
            answer == QMessageBox.StandardButton.Save and self.save_file(editor)
        )

    def can_close(self):
        return all(self.confirm_close(editor) for editor in list(self.documents.values()))

    def _show_tab_context_menu(self, pos):
        bar = self.tabs.tabBar()
        idx = bar.tabAt(pos)
        if idx < 0:
            return
        editor = self.tabs.widget(idx)
        if editor is None:
            return
        menu = QMenu(self)
        menu.addAction("Float in Picture in Picture", lambda e=editor: self.enter_tab_pip(e))
        menu.addSeparator()
        menu.addAction("Close Tab", lambda i=idx: self.close_tab(i))
        menu.exec(bar.mapToGlobal(pos))

    def _on_pip_window_state_changed(self, pip_win):
        self._last_pip_window_state = pip_win.window_state()

    def enter_tab_pip(
        self,
        editor,
        *,
        anchor_global_pos=None,
        drag_detach=False,
        saved_window_state=None,
        _from_restore=False,
    ):
        if editor is None or editor.path not in self.documents:
            return None
        existing = self._pip_windows.get(editor)
        if existing is not None:
            if anchor_global_pos is not None:
                existing.move_for_drag(anchor_global_pos)
            else:
                existing.center_on_screen(0)
            existing.show()
            existing.raise_()
            return existing

        idx = self.tabs.indexOf(editor)
        if idx >= 0:
            editor._pip_tab_index = idx
            self.tabs.removeTab(idx)

        dirty = " •" if editor.document().isModified() else ""
        label = editor.path.name + dirty
        slot_idx = len(self._pip_windows)
        pip_win = FloatingPiPWindow(
            self,
            self.app,
            title=label,
            icon_name="code",
            on_dock_back=lambda e=editor: self.exit_tab_pip(e, focus_tab=True),
            on_close_pip=lambda e=editor: self._close_pip_editor(e),
            slot_index=slot_idx,
            anchor_global_pos=anchor_global_pos,
            default_size=(560, 400),
            min_size=(280, 180),
            dock_tooltip="Return to Code Editor",
            close_tooltip="Close File Tab",
            mini_tooltip="Collapse editor to compact bar",
            expand_tooltip="Expand editor window",
            on_state_changed=self._on_pip_window_state_changed,
        )
        pip_win.add_extra_control("✓", "Save File (⌘S)", lambda e=editor: self.save_file(e))
        save_sc = QShortcut(QKeySequence(QKeySequence.StandardKey.Save), pip_win)
        save_sc.setContext(Qt.ShortcutContext.WidgetWithChildrenShortcut)
        save_sc.activated.connect(lambda e=editor: self.save_file(e))

        self._pip_windows[editor] = pip_win
        pip_win.attach_content(editor)
        pip_win.set_title(
            label,
            tooltip=f"{editor.path}\nDrag to move · Double-click to return to Code Editor",
        )
        use_saved = saved_window_state if saved_window_state is not None else (
            self._last_pip_window_state if (anchor_global_pos is None and slot_idx == 0) else None
        )
        pip_win.show_for_open(
            slot_index=slot_idx,
            anchor_global_pos=anchor_global_pos,
            drag_detach=drag_detach,
            saved_window_state=use_saved,
            apply_mini=(saved_window_state is not None),
        )
        self.update_context()
        if not _from_restore and hasattr(self.app, "schedule_pip_workspace_save"):
            self.app.schedule_pip_workspace_save()
        return pip_win

    def exit_tab_pip(self, editor, *, focus_tab=True):
        pip_win = self._pip_windows.pop(editor, None)
        if pip_win is not None:
            self._last_pip_window_state = pip_win.window_state()
            pip_win.cleanup_pip()
            pip_win.deleteLater()
        if editor.path not in self.documents:
            return
        dirty = " •" if editor.document().isModified() else ""
        saved_idx = getattr(editor, "_pip_tab_index", None)
        insert_at = (
            max(0, min(int(saved_idx), self.tabs.count()))
            if saved_idx is not None
            else self.tabs.count()
        )
        editor._pip_tab_index = None
        idx = self.tabs.insertTab(insert_at, editor, editor.path.name + dirty)
        self.tabs.setTabToolTip(idx, str(editor.path))
        if focus_tab:
            self.tabs.setCurrentWidget(editor)
            if hasattr(self.app, "show_project_editor"):
                self.app.show_project_editor()
            editor.setFocus()
        self.update_context()
        if hasattr(self.app, "schedule_pip_workspace_save"):
            self.app.schedule_pip_workspace_save()

    def _close_pip_editor(self, editor, *, confirmed=False):
        if not confirmed and not self.confirm_close(editor):
            return False
        pip_win = self._pip_windows.pop(editor, None)
        if pip_win is not None:
            self._last_pip_window_state = pip_win.window_state()
            pip_win.cleanup_pip()
            pip_win.deleteLater()
        name = str(editor.path)
        if name in self.watcher.files():
            self.watcher.removePath(name)
        self.documents.pop(editor.path, None)
        editor.deleteLater()
        self.update_context()
        if hasattr(self.app, "schedule_pip_workspace_save"):
            self.app.schedule_pip_workspace_save()
        return True

    def cleanup_pip_windows(self):
        for editor in list(self._pip_windows.keys()):
            pip_win = self._pip_windows.pop(editor, None)
            if pip_win is not None:
                pip_win.cleanup_pip()
                pip_win.deleteLater()

    def close_tab(self, index, *, confirmed=False):
        editor = self.tabs.widget(index)
        if editor is None or (not confirmed and not self.confirm_close(editor)):
            return
        name = str(editor.path)
        if name in self.watcher.files():
            self.watcher.removePath(name)
        del self.documents[editor.path]
        self.tabs.removeTab(index)
        editor.deleteLater()

    def close_tabs(self):
        for editor in list(self._pip_windows.keys()):
            self._close_pip_editor(editor, confirmed=True)
        while self.tabs.count():
            self.close_tab(self.tabs.count() - 1, confirmed=True)
