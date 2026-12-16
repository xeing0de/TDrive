import asyncio
import os
import re
import shutil
import tempfile
import time
from collections import Counter
from concurrent.futures import Future
from pathlib import Path
from threading import Event

from dotenv import dotenv_values
from PySide6.QtCore import QMimeData, QSettings, QSize, Qt, QTimer, QUrl, Signal
from PySide6.QtGui import QDrag, QIcon, QKeySequence, QPixmap, QShortcut
from PySide6.QtWidgets import (
    QApplication, QCheckBox, QDialog, QFileDialog, QHBoxLayout, QInputDialog,
    QLabel, QLineEdit, QListView, QListWidget, QListWidgetItem, QMainWindow, QMenu, QMessageBox,
    QProgressBar, QPushButton, QSizeGrip, QSizePolicy, QSplitter, QStackedWidget,
    QTreeWidgetItem, QVBoxLayout, QWidget,
)

from .conflicts import ConflictDialog
from .containers import fragmented, read_previews
from .store import DriveStore
from .style import accent_color, Choice, LoginBackdrop, disk_icon, document_icon, folder_icon, set_palette, stylesheet
from .telegram import TelegramStorage
from .transfer import TransferStopped
from .views import CREATE_DISK, DiskTree, EmptyView, FileDelegate, ListHeading, PathBar, ROLE, file_size, natural_name, object_count, symbol

HOME = object()
COPY = Qt.DropAction.CopyAction
LEFT = Qt.MouseButton.LeftButton


class TitleBar(QWidget):
    def __init__(self, window):
        super().__init__()
        self.window = window
        self.setObjectName("title")
        self.setAttribute(Qt.WidgetAttribute.WA_StyledBackground)

    def mousePressEvent(self, event):
        if event.button() == LEFT and not self.window.isMaximized():
            self.window.windowHandle().startSystemMove()

    def mouseDoubleClickEvent(self, event):
        if event.button() == LEFT:
            self.window.toggle_maximized()


FILE_LIST_FORMATS = (
    "application/x-kde4-urilist",
    "application/x-kde-urilist",
    "x-special/gnome-copied-files",
    "x-special/gnome-icon-list",
)


def dropped_files(mime):
    """Read one representation of the drop. Never interpret ordinary text as a path."""
    urls = mime.urls() if mime.hasUrls() else []
    if not urls:
        for fmt in FILE_LIST_FORMATS:
            if not mime.hasFormat(fmt):
                continue
            lines = bytes(mime.data(fmt)).splitlines()
            # GNOME includes a copy/cut header or a geometry line after each URI.
            urls = [QUrl.fromEncoded(line) for line in lines
                    if re.match(rb"^[a-zA-Z][a-zA-Z0-9+.-]*:", line)]
            if urls:
                break
    paths = {}
    skipped = 0
    for url in urls:
        path = Path(url.toLocalFile())
        if not url.isValid() or not url.isLocalFile() or not path.is_absolute():
            skipped += 1
            continue
        paths[path] = None
    return list(paths), skipped


class FilesView(QListWidget):
    def __init__(self, window):
        super().__init__()
        self.window = window
        self.setSelectionMode(self.SelectionMode.ExtendedSelection)
        self.setResizeMode(QListView.ResizeMode.Adjust)
        self.set_default_drag_behavior()
        self.setUniformItemSizes(True)
        self.setVerticalScrollMode(self.ScrollMode.ScrollPerPixel)
        self.setHorizontalScrollBarPolicy(Qt.ScrollBarPolicy.ScrollBarAlwaysOff)
        self.setMouseTracking(True)
        self.setItemDelegate(FileDelegate(self))
        self.setContextMenuPolicy(Qt.ContextMenuPolicy.CustomContextMenu)

    def adjust_grid(self):
        width = max(1, self.viewport().width())
        cell = QSize(width // max(1, width // 132), 140) if self.viewMode() == self.ViewMode.IconMode else QSize()
        if self.gridSize() != cell:
            self.setGridSize(cell)

    def resizeEvent(self, event):
        super().resizeEvent(event)
        self.adjust_grid()
        if hasattr(self.window, "preview_timer"):
            self.window.adapt_toolbar()
            self.window.empty.setGeometry(self.viewport().rect())
            self.window.schedule_previews()

    def set_default_drag_behavior(self):
        self.setMovement(QListView.Movement.Static)
        self.setDragDropMode(self.DragDropMode.DragDrop)
        self.setDefaultDropAction(COPY)

    def keyPressEvent(self, event):
        if (event.key() in (Qt.Key.Key_Return, Qt.Key.Key_Enter, Qt.Key.Key_Space)
                and self.currentItem() and self.currentItem().data(ROLE) == CREATE_DISK):
            self.window.create_disk()
            return
        super().keyPressEvent(event)

    def startDrag(self, actions):
        self.window.drag_files()

    def dragEnterEvent(self, event):
        if self.accepts(event):
            event.setDropAction(COPY)
            event.accept()
        else:
            event.ignore()

    def dragMoveEvent(self, event):
        self.dragEnterEvent(event)

    def accepts(self, event):
        # On Wayland, reading the actual list on every mouse move can block the UI.
        if (event.source() is self or not self.window.active()
                or not event.possibleActions() & COPY):
            return False
        mime = event.mimeData()
        return mime.hasUrls() or any(mime.hasFormat(fmt) for fmt in FILE_LIST_FORMATS)

    def dropEvent(self, event):
        if not self.accepts(event):
            event.ignore()
            return
        paths, skipped = dropped_files(event.mimeData())
        if not paths:
            self.window.status.setText("В выделении нет доступных локальных файлов или папок.")
            event.ignore()
            return
        target = self.itemAt(event.position().toPoint())
        parent = self.window.folder
        if target is not None:
            candidate = target.data(ROLE)
            if self.window.disk.entries[candidate]["kind"] == "folder":
                parent = candidate
        self.window.upload(paths, parent, skipped_links=skipped)
        event.setDropAction(COPY)
        event.accept()


class DriveWindow(QMainWindow):
    finished = Signal(object, object, object)
    progress = Signal(str, object, object)
    thumbnail = Signal(object, str, bytes)
    conflicts_found = Signal(object, object)

    def __init__(self, loop, config, temp):
        super().__init__()
        self.loop = loop
        self.config = config
        self.temp = temp
        self.preferences = QSettings()
        self.storage = None
        self.store = None
        self.folder_rows = {}
        self.folder_counts = Counter()
        self.disk = None
        self.folder = None
        self.user = None
        self.busy = False
        self.drag_paths = {}
        self.thumbnails = {}
        self.visible_items = {}
        self.preview_job = None
        self.preview_generation = 0
        self.history = []
        self.position = -1
        self.setWindowTitle("TDrive")
        self.setWindowFlags(Qt.WindowType.Window | Qt.WindowType.FramelessWindowHint)
        self.setAttribute(Qt.WidgetAttribute.WA_TranslucentBackground)
        self.setMinimumSize(680, 460)
        self.resize(1110, 690)
        self.finished.connect(self.job_finished)
        self.progress.connect(self.show_progress)
        self.thumbnail.connect(self.on_thumbnail)
        self.conflicts_found.connect(self.compare_files)
        self.api_file = self.config / "telegram-api.env"
        self.folder_icon = folder_icon()
        self.disk_icon = disk_icon()
        self.document_icons = {}
        self.build()
        self.apply_appearance()
        QTimer.singleShot(0, self.connect_account)

    def button(self, text, callback, layout, primary=False):
        widget = QPushButton(text)
        if primary:
            widget.setObjectName("primary")
        widget.clicked.connect(callback)
        layout.addWidget(widget)
        return widget

    def build(self):
        shell = QWidget(objectName="shell")
        self.setCentralWidget(shell)
        frame = QVBoxLayout(shell)
        frame.setContentsMargins(1, 1, 1, 1)
        frame.setSpacing(0)

        title = TitleBar(self)
        title_row = QHBoxLayout(title)
        title_row.setContentsMargins(15, 7, 7, 7)
        title_row.setSpacing(6)
        self.mark = QLabel()
        title_row.addWidget(self.mark)
        title_row.addWidget(QLabel("TDrive", objectName="brand"))
        title_row.addStretch()
        self.tool(title_row, "settings", "Настройки", self.show_settings, text="Настройки")
        title_row.addSpacing(10)
        self.settings = QDialog(self)
        self.settings.setWindowTitle("Настройки TDrive")
        self.settings.setMinimumWidth(375)
        options = QVBoxLayout(self.settings)
        options.setContentsMargins(22, 20, 22, 20)
        options.setSpacing(12)
        options.addWidget(QLabel("Оформление", objectName="emptyTitle"))
        self.theme = Choice()
        self.theme.addItems(["Тёмная", "Светлая"])
        self.theme.setCurrentIndex(self.preferences.value("light", 0, type=int))
        self.theme.currentIndexChanged.connect(self.apply_appearance)
        options.addWidget(self.theme)
        self.transparency = QCheckBox("Прозрачность")
        self.transparency.setChecked(self.preferences.value("transparent", False, type=bool))
        self.transparency.toggled.connect(self.apply_appearance)
        options.addWidget(self.transparency)
        self.previews = QCheckBox("Миниатюры изображений и видео")
        self.previews.setChecked(self.preferences.value("previews", True, type=bool))
        self.previews.toggled.connect(self.toggle_previews)
        options.addWidget(self.previews)
        options.addWidget(QLabel("Вид файлов", objectName="emptyTitle"))
        self.layout_choice = Choice()
        self.layout_choice.addItems(["Миниатюры", "Список"])
        self.layout_choice.setCurrentIndex(self.preferences.value("file_view", 0, type=int))
        self.layout_choice.currentIndexChanged.connect(self.change_view)
        options.addWidget(self.layout_choice)

        self.account_label = QLabel("", objectName="muted")
        self.account_label.setTextFormat(Qt.TextFormat.PlainText)
        options.addWidget(self.account_label)
        self.compact_btn = self.button("Уплотнить контейнеры диска", self.compact, options)
        self.logout_btn = self.button("Выйти из Telegram", self.logout, options)
        self.button("Готово", self.settings.accept, options, primary=True)
        self.tool(title_row, "minimize", "Свернуть", self.showMinimized)
        self.maximize_btn = self.tool(title_row, "maximize", "Развернуть", self.toggle_maximized)
        self.tool(title_row, "close", "Закрыть", self.close, kind="close")
        frame.addWidget(title)

        self.pages = QStackedWidget()
        frame.addWidget(self.pages, 1)
        self.login_page = LoginBackdrop()
        center = QVBoxLayout(self.login_page)
        center.setContentsMargins(12, 6, 12, 6)
        card = QWidget(objectName="loginCard")
        card.setFixedWidth(416)
        center.addWidget(card, alignment=Qt.AlignmentFlag.AlignCenter)
        login_layout = QVBoxLayout(card)
        login_layout.setContentsMargins(30, 26, 30, 26)
        login_layout.setSpacing(10)
        self.login_heading = QLabel("Подключение к Telegram", objectName="heading")
        login_layout.addWidget(self.login_heading)
        self.login_hint = QLabel("", objectName="muted", wordWrap=True)
        login_layout.addWidget(self.login_hint)
        self.api_form = QWidget()
        fields = QVBoxLayout(self.api_form)
        fields.setContentsMargins(0, 2, 0, 0)
        fields.setSpacing(7)
        self.api_id = QLineEdit(placeholderText="Например, 12345678")
        self.api_hash = QLineEdit(placeholderText="32 символа")
        self.api_hash.setEchoMode(QLineEdit.EchoMode.Password)
        self.api_id.returnPressed.connect(self.api_hash.setFocus)
        self.api_hash.returnPressed.connect(self.submit_login)
        for name, edit in (("API ID", self.api_id), ("API Hash", self.api_hash)):
            label = QLabel(name, objectName="fieldLabel")
            label.setBuddy(edit)
            edit.setAccessibleName(name)
            fields.addWidget(label)
            fields.addWidget(edit)
        self.show_hash = QCheckBox("Показать API Hash")
        self.show_hash.toggled.connect(lambda show: self.api_hash.setEchoMode(
            QLineEdit.EchoMode.Normal if show else QLineEdit.EchoMode.Password))
        fields.addWidget(self.show_hash)
        self.api_error = QLabel(objectName="error", wordWrap=True)
        fields.addWidget(self.api_error)
        login_layout.addWidget(self.api_form)
        self.login_field = QLineEdit()
        self.login_field.setMaximumWidth(420)
        self.login_field.returnPressed.connect(self.submit_login)
        login_layout.addWidget(self.login_field)
        self.confirm_field = QLineEdit()
        self.confirm_field.setPlaceholderText("Повтори мастер-пароль")
        self.confirm_field.setEchoMode(QLineEdit.EchoMode.Password)
        self.confirm_field.setMaximumWidth(420)
        self.confirm_field.returnPressed.connect(self.submit_login)
        login_layout.addWidget(self.confirm_field)
        row = QHBoxLayout()
        self.login_button = self.button("Продолжить", self.submit_login, row, primary=True)
        self.account_button = self.button("Выйти из Telegram", self.logout, row)
        login_layout.addLayout(row)
        self.edit_api = self.button("Изменить API ID и Hash", self.edit_credentials, login_layout)
        self.edit_api.setObjectName("link")
        self.pages.addWidget(self.login_page)
        self.login_form("connect", "Подключение к Telegram", "")

        self.build_explorer()
        self.build_footer(frame)
        for key, action in (("Ctrl+U", self.choose_upload), ("Ctrl+S", self.choose_download),
                            ("Ctrl+Shift+N", self.mkdir), ("F2", self.rename),
                            ("F5", self.refresh), ("Ctrl+F", self.focus_search),
                            ("Ctrl+1", self.grid_btn.click), ("Ctrl+2", self.list_btn.click),
                            ("Alt+Left", self.back_btn.click), ("Alt+Right", self.forward_btn.click), ("Alt+Up", self.go_up)):
            QShortcut(QKeySequence(key), self, activated=action)
        QShortcut(QKeySequence("Ctrl+V"), self.explorer, context=Qt.ShortcutContext.WidgetWithChildrenShortcut,
                  activated=self.paste_files)
        QShortcut(QKeySequence("Delete"), self.files, context=Qt.ShortcutContext.WidgetShortcut,
                  activated=self.delete)
        self.change_view()
        self.update_buttons()

    def tool(self, layout, icon, title, action, *, text="", kind="nav"):
        button = self.button(text, action, layout)
        button.setProperty("symbol", icon)
        button.setObjectName(kind)
        button.setIconSize(QSize(18, 18))
        button.setToolTip(title)
        button.setAccessibleName(title)
        button.setCursor(Qt.CursorShape.PointingHandCursor)
        if not text:
            button.setFixedSize(34, 34)
        return button

    def update_icon(self, button):
        name = button.property("symbol")
        dark = self.theme.currentIndex() == 0
        normal = "#e0e1e8" if dark else "#44444e"
        ink = "#3b210e" if dark else "#ffffff"
        active = button.isChecked() or button.objectName() == "resume"
        color = accent_color(self.theme.currentIndex() == 0) if active else normal
        if button.objectName().startswith("primary"):
            color = ink
        icon = QIcon(symbol(name, color))
        icon.addPixmap(symbol(name, "#717581" if dark else "#92939d"), QIcon.Mode.Disabled)
        button.setIcon(icon)

    def build_explorer(self):
        self.explorer = QSplitter(Qt.Orientation.Horizontal)
        self.pages.addWidget(self.explorer)
        sidebar = QWidget(objectName="sidebar")
        sidebar.setMinimumWidth(155)
        side = QVBoxLayout(sidebar)
        side.setContentsMargins(12, 16, 12, 15)
        side.setSpacing(10)
        self.home_btn = self.button("Мои диски", lambda: self.navigate(None, None), side)
        self.home_btn.setObjectName("home")
        self.home_btn.setCursor(Qt.CursorShape.PointingHandCursor)
        self.home_btn.setToolTip("Показать все диски")
        self.tree = DiskTree()
        self.tree.setHeaderHidden(True)
        self.tree.setIndentation(17)
        self.tree.setIconSize(QSize(20, 20))
        self.tree.setUniformRowHeights(True)
        self.tree.setExpandsOnDoubleClick(False)
        self.tree.itemClicked.connect(self.tree_clicked)
        QShortcut(QKeySequence("Return"), self.tree, context=Qt.ShortcutContext.WidgetShortcut,
                  activated=lambda: self.tree_clicked(self.tree.currentItem()) if self.tree.currentItem() else None)
        side.addWidget(self.tree, 1)
        self.disk_summary = QWidget(objectName="summary")
        stats = QVBoxLayout(self.disk_summary)
        stats.setContentsMargins(10, 10, 10, 10)
        stats.setSpacing(5)
        self.disk_space = QLabel(objectName="fieldLabel")
        self.disk_count = QLabel(objectName="status")
        stats.addWidget(self.disk_space)
        stats.addWidget(self.disk_count)
        self.disk_summary.hide()
        side.addWidget(self.disk_summary)
        self.explorer.addWidget(sidebar)

        content = QWidget()
        right = QVBoxLayout(content)
        right.setContentsMargins(14, 12, 14, 5)
        right.setSpacing(8)
        nav = QHBoxLayout()
        nav.setSpacing(1)
        self.back_btn = self.tool(nav, "back", "Назад  ·  Alt+←", lambda: self.travel(-1))
        self.forward_btn = self.tool(nav, "next", "Вперёд  ·  Alt+→", lambda: self.travel(1))
        self.up_btn = self.tool(nav, "up", "На уровень выше  ·  Alt+↑", self.go_up)
        self.refresh_btn = self.tool(nav, "refresh", "Обновить диск  ·  F5", self.refresh)
        nav.addSpacing(8)
        self.path = PathBar()
        self.path.clicked.connect(lambda folder: self.navigate(None, None) if folder is HOME
                                  else self.navigate(self.disk.id, folder))
        nav.addWidget(self.path, 1)
        self.search = QLineEdit(placeholderText="Поиск в папке", objectName="search")
        self.search.setAccessibleName("Поиск в папке")
        self.search.setToolTip("Поиск в папке  ·  Ctrl+F")
        self.search_icon = self.search.addAction(QIcon(), QLineEdit.ActionPosition.LeadingPosition)
        self.search_icon.triggered.connect(self.search.setFocus)
        self.search.setClearButtonEnabled(True)
        self.search.setFixedWidth(195)
        self.search_timer = QTimer(self, singleShot=True, interval=130)
        self.search_timer.timeout.connect(self.render_files)
        self.search.textChanged.connect(lambda: self.search_timer.start())
        nav.addWidget(self.search)
        right.addLayout(nav)
        tools = QHBoxLayout()
        tools.setSpacing(6)
        split = QHBoxLayout()
        split.setSpacing(0)
        self.upload_btn = self.tool(split, "upload", "Загрузить файлы  ·  Ctrl+U", self.choose_upload,
                                    text="Загрузить", kind="primarySplit")
        self.upload_more = self.tool(split, "down", "Варианты загрузки", self.upload_menu, kind="primaryMore")
        self.upload_more.setFixedWidth(27)
        self.upload_more.setIconSize(QSize(14, 14))
        tools.addLayout(split)
        self.mkdir_btn = self.tool(tools, "folder", "Создать папку  ·  Ctrl+Shift+N", self.mkdir,
                                   text="Папка", kind="action")
        self.download_btn = self.tool(tools, "download", "Скачать выбранное  ·  Ctrl+S", self.choose_download,
                                      text="Скачать", kind="action")
        tools.addStretch()
        self.sort_field = self.preferences.value("sort_field", "name")
        self.descending = self.preferences.value("descending", False, type=bool)
        self.sort_btn = self.tool(tools, "sort", "Сортировка", self.sort_menu)
        self.grid_btn = self.tool(tools, "grid", "Миниатюры  ·  Ctrl+1", lambda: self.layout_choice.setCurrentIndex(0))
        self.list_btn = self.tool(tools, "list", "Список  ·  Ctrl+2", lambda: self.layout_choice.setCurrentIndex(1))
        for btn in (self.grid_btn, self.list_btn):
            btn.setCheckable(True)
            btn.setAutoExclusive(True)
        right.addLayout(tools)
        line = QWidget(objectName="separator")
        line.setFixedHeight(1)
        right.addWidget(line)
        self.headings = ListHeading()
        right.addWidget(self.headings)
        self.files = FilesView(self)
        self.empty = EmptyView(self.files.viewport())
        self.preview_timer = QTimer(self, singleShot=True, interval=100)
        self.preview_timer.timeout.connect(self.load_previews)
        self.files.verticalScrollBar().valueChanged.connect(self.schedule_previews)
        self.empty.create.clicked.connect(self.create_disk)
        self.files.itemClicked.connect(self.file_clicked)
        self.files.itemActivated.connect(self.open_item)
        self.files.itemSelectionChanged.connect(self.update_buttons)
        self.files.customContextMenuRequested.connect(self.context_menu)
        right.addWidget(self.files, 1)
        self.explorer.addWidget(content)
        self.explorer.setSizes([214, 896])
        self.explorer.setStretchFactor(0, 0)
        self.explorer.setStretchFactor(1, 1)
        self.explorer.setCollapsible(0, False)
        self.explorer.setCollapsible(1, False)
        self.explorer.splitterMoved.connect(self.adapt_toolbar)

    def adapt_toolbar(self, *_):
        narrow = self.explorer.widget(1).width() < 545
        self.search.setFixedWidth(151 if narrow else 195)
        self.mkdir_btn.setText("" if narrow else "Папка")
        self.download_btn.setText("" if narrow else "Скачать")

    def build_footer(self, frame):
        bottom = QWidget(objectName="footer")
        panel = QVBoxLayout(bottom)
        panel.setContentsMargins(16, 6, 8, 6)
        panel.setSpacing(5)
        footer = QHBoxLayout()
        footer.setSpacing(8)
        self.status_icon = QLabel()
        footer.addWidget(self.status_icon)
        self.status = QLabel("Готово", objectName="status")
        self.status.setSizePolicy(QSizePolicy.Policy.Ignored, QSizePolicy.Policy.Preferred)
        self.status.setMinimumHeight(22)
        self.status.setWordWrap(True)
        self.status.setTextFormat(Qt.TextFormat.PlainText)
        footer.addWidget(self.status, 1)
        self.selection = QLabel(objectName="status")
        footer.addWidget(self.selection)
        self.percent = QLabel(objectName="fieldLabel")
        footer.addWidget(self.percent)
        self.stop_transfer = Event()
        self.paused = Event()
        self.pause_button = self.tool(footer, "pause", "Приостановить передачу  ·  Ctrl+Пробел", self.toggle_pause)
        self.stop_button = self.tool(footer, "stop", "Остановить передачу", self.request_stop)
        self.pause_shortcut = QShortcut(QKeySequence("Ctrl+Space"), self, activated=self.pause_button.click)
        self.pause_shortcut.setEnabled(False)
        for button in (self.pause_button, self.stop_button):
            button.setFixedSize(30, 30)
            button.hide()
        footer.addWidget(QSizeGrip(self.centralWidget()))
        panel.addLayout(footer)
        self.bar = QProgressBar()
        self.bar.setTextVisible(False)
        self.bar.setFixedHeight(6)
        self.bar.hide()
        panel.addWidget(self.bar)
        frame.addWidget(bottom)

    def focus_search(self):
        if self.search.isEnabled() and self.search.isVisible():
            self.search.setFocus()
            self.search.selectAll()

    def toggle_maximized(self):
        if self.isMaximized():
            self.showNormal()
        else:
            self.showMaximized()
        self.maximize_btn.setProperty("symbol", "restore" if self.isMaximized() else "maximize")
        self.maximize_btn.setToolTip("Восстановить" if self.isMaximized() else "Развернуть")
        self.update_icon(self.maximize_btn)

    def show_settings(self):
        logged_in = self.user is not None
        self.account_label.setVisible(logged_in)
        self.logout_btn.setVisible(logged_in)
        self.compact_btn.setVisible(self.active() and any(fragmented(self.disk.entries)))
        self.settings.exec()

    def compact(self):
        if not self.active():
            return
        self.settings.accept()

        def finished(count):
            self.after_edit(None)
            self.status.setText(f"Уплотнено контейнеров: {count}")

        self.run(self.store.compact(self.disk, self.report), finished, label="Уплотнение контейнеров")

    def toggle_previews(self, enabled):
        self.preferences.setValue("previews", enabled)
        self.stop_previews()
        self.thumbnails.clear()
        self.render_files()

    def apply_appearance(self, *_):
        dark = not self.theme.currentIndex()
        transparent = self.transparency.isChecked()
        self.preferences.setValue("light", int(not dark))
        self.preferences.setValue("transparent", transparent)
        set_palette(QApplication.instance(), dark)
        QApplication.instance().setStyleSheet(stylesheet(dark, transparent))
        accent = accent_color(self.theme.currentIndex() == 0)
        self.mark.setPixmap(symbol("brand", accent, 24))
        self.setWindowIcon(QIcon(symbol("brand", accent, 64)))
        for button in self.findChildren(QPushButton):
            if button.property("symbol"):
                self.update_icon(button)
        self.search_icon.setIcon(QIcon(symbol("search", "#aaaeba" if dark else "#646575")))
        self.status_icon.setPixmap(symbol(self.status_icon.property("symbol") or "lock", accent, 16))
        self.login_page.update()
        self.files.viewport().update()
        if self.disk and not self.visible_items:
            self.render_files()

    def toggle_pause(self):
        if self.paused.is_set():
            self.paused.clear()
        else:
            self.paused.set()
        self.update_pause_button()

    def update_pause_button(self):
        paused = self.paused.is_set()
        self.pause_button.setProperty("symbol", "resume" if paused else "pause")
        self.pause_button.setObjectName("resume" if paused else "nav")
        self.pause_button.style().unpolish(self.pause_button)
        self.pause_button.style().polish(self.pause_button)
        name = "Продолжить передачу" if paused else "Приостановить передачу"
        self.pause_button.setToolTip(f"{name}  ·  Ctrl+Пробел")
        self.pause_button.setAccessibleName(name)
        self.update_icon(self.pause_button)

    def request_stop(self):
        self.stop_transfer.set()
        self.stop_button.setEnabled(False)
        self.pause_button.setEnabled(False)
        self.status.setText("Останавливаем передачу…")

    def show_progress(self, title, current, total):
        if not self.busy:
            return
        uploading = title.startswith(("Отправлено", "Подготовка загрузки"))
        downloading = title.startswith(("Скачано", "Подготовка скачивания"))
        self.pause_shortcut.setEnabled(uploading or downloading)
        self.pause_button.setVisible(uploading or downloading)
        self.stop_button.setVisible(uploading or downloading or title.startswith("Подсчёт файлов"))
        waiting = "повтор через" in title or "Приостановлено" in title
        icon = "pause" if waiting else "upload" if uploading else "download" if downloading else "refresh"
        self.set_status_icon(icon)
        self.set_status_style("waiting" if waiting else "activity")
        percent = min(100, current * 100 // total) if total else 0
        self.status.setText(title)
        self.percent.setText(f"{percent}%" if total else "")
        self.bar.setRange(0, 100 if total else 0)
        if total:
            self.bar.setValue(percent)
        self.bar.show()

    def set_status_style(self, name):
        if self.status.objectName() != name:
            self.status.setObjectName(name)
            self.status.style().unpolish(self.status)
            self.status.style().polish(self.status)

    def set_status_icon(self, name):
        if self.status_icon.property("symbol") != name:
            self.status_icon.setProperty("symbol", name)
            self.status_icon.setPixmap(symbol(name, accent_color(self.theme.currentIndex() == 0), 16))

    def run(self, operation, on_done=lambda _: None, *, label="Подключение к Telegram"):
        if self.busy:
            operation.close()
            return
        self.stop_previews()
        self.stop_transfer.clear()
        self.stop_button.setEnabled(True)
        self.busy = True
        self.update_buttons()
        self.show_progress(label, 0, 0)
        future = self.loop.submit(operation)

        def done(result):
            try:
                value = result.result()
            except Exception as error:
                self.finished.emit(on_done, None, error)
            else:
                self.finished.emit(on_done, value, None)

        future.add_done_callback(done)

    def report(self, label, done, total):
        # Throttle progress signals during transfers without hiding stage changes.
        now = time.monotonic()
        previous, last = getattr(self, "_last_progress", ("", 0))
        if label != previous or now - last > 0.08 or done == total:
            self._last_progress = label, now
            self.progress.emit(label, done, total)

    def job_finished(self, callback, value, error):
        self.busy = False
        self.stop_button.hide()
        self.paused.clear()
        self.pause_button.hide()
        self.pause_shortcut.setEnabled(False)
        self.pause_button.setEnabled(True)
        self.update_pause_button()
        self.percent.clear()
        self.set_status_icon("lock")
        self.set_status_style("status")
        self.bar.hide()
        self.update_buttons()
        if error is None:
            self.status.setText("Готово")
            callback(value)
            if self.disk and self.disk.cleanup_failed:
                self.status.setText("Индекс сохранён. Очистка старых версий повторится при следующей записи.")
        elif isinstance(error, TransferStopped):
            self.status.setText("Скачивание остановлено")
            self.schedule_previews()
        else:
            text = str(error) or type(error).__name__
            self.status.setText("Операция не завершена")
            if self.disk is not None:
                self.render_tree()
                self.render_files()
            QMessageBox.warning(self, "TDrive", text)
            if not self.login_field.isHidden() and self.pages.currentWidget() is self.login_page:
                self.login_field.setFocus()

    def login_form(self, mode, title, hint, placeholder=""):
        self.login_step = mode
        self.login_heading.setText(title)
        self.login_hint.setText(hint)
        self.login_hint.setVisible(bool(hint))
        self.api_form.setVisible(mode == "api")
        self.api_error.hide()
        self.show_hash.setChecked(False)
        self.edit_api.setVisible(mode in {"phone", "connect"})
        if mode != "api":
            self.api_hash.clear()
        self.login_field.clear()
        self.login_field.setPlaceholderText(placeholder)
        self.login_field.setEchoMode(QLineEdit.EchoMode.Password if mode in {"password", "new", "unlock"}
                                     else QLineEdit.EchoMode.Normal)
        self.login_field.setVisible(mode not in {"api", "connect", "inspect"})
        self.confirm_field.clear()
        self.confirm_field.setVisible(mode == "new")
        self.login_button.setText("Повторить" if mode in {"connect", "inspect"} else "Продолжить")
        if mode == "api":
            self.login_button.setText("Сохранить и подключиться")
            self.api_id.setFocus()
        self.account_button.setText("Изменить номер")
        self.account_button.setVisible(mode in {"code", "password"})
        if not self.login_field.isHidden():
            self.login_field.setFocus()

    def credentials(self):
        values = {
            **dotenv_values(Path.cwd() / ".env"),
            **dotenv_values(self.config / ".env"),
            **os.environ,
            **dotenv_values(self.api_file),
        }
        return tuple((values.get(key) or "").strip() for key in ("API_ID", "API_HASH"))

    def edit_credentials(self):
        if self.busy:
            return
        self.login_form("api", "Подключение к Telegram",
                        "Получить ключи можно в разделе API development tools на "
                        '<a href="https://my.telegram.org/apps" style="color:#d58948">my.telegram.org</a>.')
        self.login_hint.setOpenExternalLinks(True)
        api_id, api_hash = self.credentials()
        self.api_id.setText(api_id)
        self.api_hash.setText(api_hash)

    @staticmethod
    def credential_error(api_id, api_hash):
        if not re.fullmatch(r"[0-9]{1,10}", api_id) or not 0 < int(api_id) < 2**31:
            return "Введи числовой API ID."
        if not re.fullmatch(r"[a-fA-F0-9]{32}", api_hash):
            return "API Hash должен содержать 32 символа от 0 до 9 и от a до f."

    def save_credentials(self):
        api_id = self.api_id.text().strip()
        api_hash = self.api_hash.text().strip()
        error = self.credential_error(api_id, api_hash)
        if error:
            self.api_error.setText(error)
            self.api_error.show()
            return
        temporary = None
        try:
            with tempfile.NamedTemporaryFile(mode="w", dir=self.config, delete=False) as output:
                temporary = Path(output.name)
                output.write(f"API_ID={api_id}\nAPI_HASH={api_hash}\n")
            temporary.replace(self.api_file)
        except OSError:
            if temporary is not None:
                temporary.unlink(missing_ok=True)
            self.api_error.setText("Не удалось сохранить ключи. Проверь права на запись.")
            self.api_error.show()
            return
        self.login_form("connect", "Подключение к Telegram", "")
        self.connect_account()

    def connect_account(self):
        raw_id, api_hash = self.credentials()
        if self.credential_error(raw_id, api_hash):
            self.edit_credentials()
            return
        api_id = int(raw_id)
        previous = self.storage
        self.storage = self.store = None

        async def initialize():
            if previous is not None:
                await previous.client.disconnect()
            storage = TelegramStorage(self.config / "telegram.session", api_id, api_hash)
            try:
                user = await storage.connect()
            except Exception:
                await storage.client.disconnect()
                raise
            return storage, user

        def initialized(result):
            self.storage, user = result
            self.store = DriveStore(self.storage)
            self.connected(user)

        self.login_hint.clear()
        self.run(initialize(), initialized)

    def connected(self, user):
        self.user = user
        if user is None:
            self.login_form("phone", "Вход в Telegram", "Введи номер телефона в международном формате.", "+7…")
        else:
            self.login_form("inspect", "Проверка дисков", "Поиск дисков в аккаунте Telegram.")
            self.inspect_account()

    def inspect_account(self):
        self.run(self.store.inspect_account(self.user.id, self.report), self.account_ready,
                 label="Поиск дисков в Telegram")

    def account_ready(self, is_new):
        if is_new:
            self.login_form("new", "Создай мастер-пароль", "Один пароль для всех устройств. Проверочная запись хранится в General группы [Disk].",
                            "Мастер-пароль")
        else:
            self.login_form("unlock", "Открой диски", "Введи мастер-пароль TDrive для этого аккаунта Telegram.", "Мастер-пароль")

    def submit_login(self):
        if self.busy:
            return
        value = self.login_field.text()
        mode = self.login_step
        if mode == "api":
            self.save_credentials()
        elif mode == "connect":
            self.connect_account()
        elif mode == "inspect":
            self.inspect_account()
        elif mode == "phone" and value.strip():
            self.run(self.storage.send_code(value.strip()), lambda _: self.login_form(
                "code", "Код из Telegram", "Введи код входа, который прислал Telegram.", "Код"))
        elif mode == "code" and value.strip():
            self.run(self.storage.sign_in(value.strip()), self.code_accepted)
        elif mode == "password" and value:
            self.login_field.clear()
            self.run(self.storage.sign_in_2fa(value), self.connected)
        elif mode in {"new", "unlock"} and value:
            if mode == "new" and (len(value) < 8 or value != self.confirm_field.text()):
                self.status.setText("Введи одинаковые пароли длиной от 8 символов.")
                return
            self.login_field.clear()
            self.confirm_field.clear()
            self.run(self.store.unlock(value, self.report), self.unlocked, label="Открытие дисков")

    def code_accepted(self, user):
        if user is None:
            self.login_form("password", "Двухэтапная проверка", "Введи облачный пароль Telegram.", "Пароль Telegram")
        else:
            self.connected(user)

    def unlocked(self, problems):
        self.pages.setCurrentWidget(self.explorer)
        self.history = [(None, None)]
        self.position = 0
        self.adapt_toolbar()
        self.account_label.setText(f"@{self.user.username}" if self.user.username else self.user.first_name or "Telegram")
        self.render_tree()
        self.render_files()
        locked, missing = problems
        if locked or missing:
            self.status.setText(f"Пропущено дисков: {locked + missing} · проверь пароль и индексы в темах")

    def logout(self):
        if self.busy or self.storage is None:
            return
        if self.user and QMessageBox.question(self, "Выход из Telegram", "Выйти из аккаунта в TDrive?") != QMessageBox.StandardButton.Yes:
            return
        self.stop_previews()

        self.settings.accept()

        async def logout_account():
            if self.user is not None:
                if not await self.storage.logout():
                    raise OSError("Telegram не завершил сессию. Попробуй снова.")
            else:
                await self.storage.client.disconnect()
                self.storage.client.session.delete()
            self.store.lock()

        self.run(logout_account(), self.logged_out, label="Завершение сессии")

    def logged_out(self, _):
        self.storage = self.store = self.disk = self.folder = self.user = None
        self.history.clear()
        self.position = -1
        self.thumbnails.clear()
        self.drag_paths.clear()
        for child in self.temp.iterdir():
            if child.is_dir():
                shutil.rmtree(child, ignore_errors=True)
        self.tree.clear()
        self.folder_rows.clear()
        self.folder_counts.clear()
        self.visible_items.clear()
        self.files.clear()
        self.account_label.clear()
        self.search.clear()
        self.path.set_path([(None, "Диски")])
        self.disk_summary.hide()
        self.pages.setCurrentWidget(self.login_page)
        self.login_form("connect", "Подключение к Telegram", "")
        self.connect_account()

    def update_buttons(self):
        ready = not self.busy and self.disk is not None
        explorer = self.pages.currentWidget() is self.explorer
        self.login_button.setEnabled(not self.busy)
        self.edit_api.setEnabled(not self.busy)
        self.api_form.setEnabled(not self.busy)
        self.account_button.setEnabled(not self.busy)
        self.home_btn.setEnabled(explorer and not self.busy)
        self.empty.create.setEnabled(explorer and not self.busy)
        self.logout_btn.setEnabled(not self.busy)
        self.previews.setEnabled(not self.busy)
        self.layout_choice.setEnabled(not self.busy)
        self.tree.setEnabled(not self.busy)
        self.mkdir_btn.setEnabled(ready)
        self.upload_btn.setEnabled(ready)
        self.upload_more.setEnabled(ready)
        self.sort_btn.setEnabled(ready)
        browsing = explorer and not self.busy
        self.search.setPlaceholderText("Поиск в папке" if self.disk else "Поиск диска")
        self.search.setEnabled(browsing and bool(self.disk or (self.store and self.store.disks)))
        self.grid_btn.setEnabled(browsing)
        self.list_btn.setEnabled(browsing)
        selected = self.selected_ids() if ready else []
        self.selection.clear()
        if ready and selected:
            info = f"Выбрано {len(selected)} из {self.files.count()}"
            if all(self.disk.entries.get(key, {}).get("kind") == "file" for key in selected):
                info += "  ·  " + file_size(sum(self.disk.entries[key]["size"] for key in selected))
            self.selection.setText(info)
        elif ready:
            self.selection.setText(object_count(self.files.count()))
        elif browsing:
            self.selection.setText(f"Дисков  ·  {len(self.visible_items)}")
        self.download_btn.setEnabled(ready and bool(self.selected_files()))
        self.refresh_btn.setEnabled(ready)
        self.up_btn.setEnabled(ready)
        self.back_btn.setEnabled(browsing and self.position > 0)
        self.forward_btn.setEnabled(browsing and self.position < len(self.history) - 1)

    def render_tree(self):
        self.disk_summary.setVisible(self.disk is not None)
        if self.disk:
            sizes = [entry["size"] for entry in self.disk.entries.values() if entry["kind"] == "file"]
            self.disk_space.setText(f"На диске  ·  {file_size(sum(sizes))}")
            self.disk_count.setText(f"Файлов  ·  {len(sizes)}")
        self.folder_rows = {}
        self.tree.clear()
        for disk in sorted(self.store.disks.values(), key=lambda drive: drive.index["name"].casefold()):
            root = QTreeWidgetItem(self.tree, [disk.index["name"]])
            root.setData(0, ROLE, (disk.id, None))
            root.setIcon(0, self.disk_icon)
            if self.disk is None or self.disk.id != disk.id:
                continue
            self.folder_rows = folders = {None: root}
            self.folder_counts = Counter(entry["parent"] for entry in disk.entries.values())
            children = {}
            for entry_id, entry in disk.entries.items():
                if entry["kind"] == "folder":
                    children.setdefault(entry["parent"], []).append((entry_id, entry["name"]))
            pending = [None]
            while pending:
                parent = pending.pop()
                for entry_id, name in sorted(children.get(parent, []), key=lambda item: natural_name(item[1])):
                    item = QTreeWidgetItem(folders[parent], [name])
                    item.setData(0, ROLE, (disk.id, entry_id))
                    item.setIcon(0, self.folder_icon)
                    folders[entry_id] = item
                    pending.append(entry_id)
            root.setExpanded(True)
            self.select_folder()
        create = QTreeWidgetItem(self.tree, ["Новый диск"])
        create.setData(0, ROLE, CREATE_DISK)
        create.setFlags(Qt.ItemFlag.ItemIsEnabled)

    def select_folder(self):
        current = self.folder_rows[self.folder]
        self.tree.setCurrentItem(current)
        while current.parent() is not None:
            current = current.parent()
            current.setExpanded(True)

    def tree_clicked(self, item):
        target = item.data(0, ROLE)
        if target == CREATE_DISK:
            self.create_disk()
            return
        disk_id, parent = target
        self.navigate(disk_id, parent)

    def navigate(self, disk_id, parent, *, history_position=None, reload=False):
        if self.busy:
            return

        def opened(disk):
            rebuild = disk is None or self.disk is not disk or reload
            self.disk = disk
            self.folder = parent if disk and parent in disk.entries else None
            location = (disk_id, self.folder)
            if history_position is not None:
                self.position = history_position
            elif self.position == -1 or self.history[self.position] != location:
                del self.history[self.position + 1:]
                self.history.append(location)
                self.position = len(self.history) - 1
            self.search.blockSignals(True)
            self.search.clear()
            self.search.blockSignals(False)
            if rebuild:
                self.render_tree()
            else:
                self.select_folder()
            self.render_files()

        if disk_id is None:
            self.thumbnails.clear()
            opened(None)
        elif self.disk is None or self.disk.id != disk_id or reload:
            self.thumbnails.clear()
            self.run(self.store.open_disk(disk_id, self.report, reload=reload), opened, label="Открытие диска")
        else:
            opened(self.disk)

    def travel(self, direction):
        new = self.position + direction
        if not self.busy and 0 <= new < len(self.history):
            disk_id, parent = self.history[new]
            self.navigate(disk_id, parent, history_position=new)

    def go_up(self):
        if not self.busy and self.disk:
            if self.folder is None:
                self.navigate(None, None)
            else:
                self.navigate(self.disk.id, self.disk.entries[self.folder]["parent"])

    def refresh(self):
        if self.disk and not self.busy:
            self.navigate(self.disk.id, self.folder, reload=True)

    def sort_menu(self):
        menu = QMenu(self)
        for field, label in (("name", "По имени"), ("size", "По размеру"), ("mtime_ns", "По дате изменения")):
            action = menu.addAction(label)
            action.setCheckable(True)
            action.setChecked(self.sort_field == field)
            action.triggered.connect(lambda _, value=field: self.sort_files(value, self.descending))
        menu.addSeparator()
        for descending, label in ((False, "По возрастанию"), (True, "По убыванию")):
            action = menu.addAction(label)
            action.setCheckable(True)
            action.setChecked(self.descending == descending)
            action.triggered.connect(lambda _, reverse=descending: self.sort_files(self.sort_field, reverse))
        menu.exec(self.sort_btn.mapToGlobal(self.sort_btn.rect().bottomLeft()))
        menu.deleteLater()

    def sort_files(self, field, reverse):
        self.sort_field = field
        self.descending = reverse
        self.preferences.setValue("sort_field", field)
        self.preferences.setValue("descending", reverse)
        self.render_files()

    def change_view(self, *_):
        as_grid = self.layout_choice.currentIndex() == 0
        self.preferences.setValue("file_view", self.layout_choice.currentIndex())
        (self.grid_btn if as_grid else self.list_btn).setChecked(True)
        self.update_icon(self.grid_btn)
        self.update_icon(self.list_btn)
        self.files.setViewMode(QListView.ViewMode.IconMode if as_grid else QListView.ViewMode.ListMode)
        self.files.setWrapping(as_grid)
        self.files.set_default_drag_behavior()
        self.files.adjust_grid()
        self.headings.setVisible(not as_grid and bool(self.disk and self.visible_items))
        self.schedule_previews()

    def render_files(self, *_):
        self.search_timer.stop()
        self.stop_previews()
        selection = set(self.selected_ids())
        self.visible_items.clear()
        self.files.blockSignals(True)
        self.files.clear()
        self.headings.hide()
        term = self.search.text().strip().casefold()
        if self.disk is None:
            self.path.set_path([(HOME, "Диски")])
            self.disk_summary.hide()
            drives = self.store.disks if self.store else {}
            rows = [(key, {"kind": "disk", "name": drive.index["name"]}) for key, drive in drives.items()
                    if term in drive.index["name"].casefold()]
        else:
            chain = []
            cursor = self.folder
            while cursor is not None:
                entry = self.disk.entries.get(cursor)
                if entry is None:
                    self.folder = None
                    chain.clear()
                    break
                chain.append((cursor, entry["name"]))
                cursor = entry["parent"]
            self.path.set_path([(HOME, "Диски"), (None, self.disk.index["name"]), *reversed(chain)])
            rows = [(key, value) for key, value in self.disk.entries.items()
                    if value["parent"] == self.folder and term in value["name"].casefold()]

        def order(row):
            entry = row[1]
            name = natural_name(entry["name"])
            return name if self.sort_field == "name" else (entry.get(self.sort_field, 0), name)

        if self.disk:
            rows.sort(key=order, reverse=self.descending)
            rows.sort(key=lambda row: row[1]["kind"] != "folder")
        else:
            rows.sort(key=lambda row: natural_name(row[1]["name"]))
        self.headings.setVisible(bool(self.disk and rows) and self.layout_choice.currentIndex() == 1)
        self.empty.hide()
        for entry_id, entry in rows:
            if entry["kind"] == "disk":
                size = "Диск"
            elif entry["kind"] == "folder":
                size = object_count(self.folder_counts[entry_id])
            else:
                size = file_size(entry["size"])
            item = QListWidgetItem(entry["name"])
            item.setData(ROLE, entry_id)
            item.setData(ROLE + 1, size)
            item.setToolTip(f"{entry['name']}\n{size}" if size else entry["name"])
            item.setIcon(self.thumbnails.get(entry_id) or self.entry_icon(entry))
            self.files.addItem(item)
            self.visible_items[entry_id] = item
            if entry_id in selection:
                item.setSelected(True)
        if self.disk is None and rows and not term:
            create = QListWidgetItem("Новый диск")
            create.setData(ROLE, CREATE_DISK)
            create.setData(ROLE + 1, "")
            create.setFlags(Qt.ItemFlag.ItemIsEnabled)
            self.files.addItem(create)
        self.files.blockSignals(False)
        if not rows:
            if term:
                icon = QIcon(symbol("search", accent_color(self.theme.currentIndex() == 0), 48))
                self.empty.display(icon, "Совпадений нет", "Попробуй другое имя или очисти поиск.")
            elif self.disk is None:
                self.empty.display(self.disk_icon, "Создай первый диск",
                                   "На диске можно хранить файлы и папки в зашифрованном виде.", create=True)
            else:
                self.empty.display(self.folder_icon, "Папка пуста", "Перетащи сюда файлы или загрузи их с компьютера.")
        self.update_buttons()
        self.schedule_previews()

    def entry_icon(self, entry):
        if entry["kind"] == "disk":
            return self.disk_icon
        if entry["kind"] == "folder":
            return self.folder_icon
        extension = Path(entry["name"]).suffix[1:].upper()
        if not re.fullmatch("[A-Z0-9]{1,4}", extension):
            extension = "FILE"
        if extension not in self.document_icons:
            self.document_icons[extension] = document_icon(extension)
        return self.document_icons[extension]

    def stop_previews(self):
        self.preview_timer.stop()
        self.preview_generation += 1
        if self.preview_job is not None:
            self.preview_job.cancel()
            self.preview_job = None

    def schedule_previews(self, *_):
        if self.previews.isChecked() and self.disk and not self.busy:
            self.preview_timer.start()

    def load_previews(self):
        if not self.disk or self.busy or not self.previews.isChecked():
            return
        disk = self.disk
        viewport = self.files.viewport().rect()
        target = viewport.adjusted(0, 0, 0, viewport.height())
        visible = {}
        ahead = {}
        # Uniform cells and pixel scrolling let us skip every offscreen row.
        grid = self.files.viewMode() == QListView.ViewMode.IconMode
        height = self.files.gridSize().height() if grid else 48
        columns = max(1, viewport.width() // self.files.gridSize().width()) if grid else 1
        row = self.files.verticalScrollBar().value() // height
        first = max(0, row - 1) * columns
        last = (row + target.height() // height + 2) * columns
        for i in range(first, min(last, self.files.count())):
            item = self.files.item(i)
            file_id = item.data(ROLE)
            page = disk.entries[file_id].get("preview")
            if not page or file_id in self.thumbnails:
                continue
            rect = self.files.visualItemRect(item)
            if rect.intersects(viewport):
                visible[page] = None
            elif rect.intersects(target):
                ahead[page] = None
        self.stop_previews()
        pages = list(visible | ahead)
        if not pages:
            return
        generation = self.preview_generation

        async def fetch():
            for page in pages:
                try:
                    async for entry_id, raw in read_previews(self.store.transport, disk, page):
                        self.thumbnail.emit(generation, entry_id, raw)
                except Exception:
                    continue

        self.preview_job = self.loop.submit(fetch())

    def on_thumbnail(self, generation, entry_id, raw):
        if generation != self.preview_generation:
            return
        pixmap = QPixmap()
        if pixmap.loadFromData(raw):
            icon = QIcon(pixmap)
            self.thumbnails[entry_id] = icon
            while len(self.thumbnails) > 384:
                expired = next(iter(self.thumbnails))
                del self.thumbnails[expired]
                previous = self.visible_items.get(expired)
                if previous is not None:
                    previous.setIcon(self.entry_icon(self.disk.entries[expired]))
            item = self.visible_items.get(entry_id)
            if item is not None:
                item.setIcon(icon)

    def active(self):
        return self.disk is not None and not self.busy and self.pages.currentWidget() is self.explorer

    def selected_ids(self):
        return [item.data(ROLE) for item in self.files.selectedItems()]

    def selected_files(self):
        if self.disk is None:
            return []
        return [entry_id for entry_id in self.selected_ids()
                if self.disk.entries.get(entry_id, {}).get("kind") == "file"]

    def after_edit(self, _):
        self.render_tree()
        self.render_files()

    def create_disk(self):
        if self.busy or self.pages.currentWidget() is not self.explorer:
            return
        name, ok = QInputDialog.getText(self, "Новый диск", "Имя диска")
        if ok and name.strip():
            self.run(self.store.create_disk(name.strip(), self.report),
                     lambda disk: self.navigate(disk.id, None), label="Создание диска")

    def mkdir(self):
        if not self.active():
            return
        name, ok = QInputDialog.getText(self, "Новая папка", "Имя папки")
        if ok and name.strip():
            self.run(self.store.mkdir(self.disk, self.folder, name.strip(), self.report),
                     self.after_edit, label="Создание папки")

    def rename(self):
        selected = self.selected_ids()
        if not self.active() or len(selected) != 1:
            return
        entry_id = selected[0]
        entry = self.disk.entries[entry_id]
        name, ok = QInputDialog.getText(self, "Переименование", "Новое имя", text=entry["name"])
        if ok and name.strip() and name.strip() != entry["name"]:
            self.run(self.store.move(self.disk, entry_id, entry["parent"], name.strip(), self.report),
                     self.after_edit, label="Переименование")

    def move_selected(self):
        selected = self.selected_ids()
        if not self.active() or len(selected) != 1:
            return
        entry_id = selected[0]
        entry = self.disk.entries[entry_id]
        options = {"/": None}
        for candidate, folder in self.disk.entries.items():
            if folder["kind"] != "folder" or candidate == entry_id:
                continue
            parts = [folder["name"]]
            ancestor = folder["parent"]
            while ancestor is not None and ancestor != entry_id:
                item = self.disk.entries[ancestor]
                parts.append(item["name"])
                ancestor = item["parent"]
            if ancestor is None:
                options["/" + "/".join(reversed(parts))] = candidate
        path, ok = QInputDialog.getItem(self, "Перемещение", "Папка назначения", list(options), editable=False)
        if ok and options[path] != entry["parent"]:
            self.run(self.store.move(self.disk, entry_id, options[path], entry["name"], self.report),
                     self.after_edit, label="Перемещение")

    def delete(self):
        selected = self.selected_ids()
        if not self.active() or not selected:
            return
        answer = QMessageBox.question(
            self, "Удаление", f"Удалить выбранные объекты ({len(selected)}) вместе с содержимым папок?",
            QMessageBox.StandardButton.Yes | QMessageBox.StandardButton.No, QMessageBox.StandardButton.No,
        )
        if answer == QMessageBox.StandardButton.Yes:
            self.run(self.store.delete(self.disk, selected, self.report), self.after_edit, label="Удаление")

    def menu_action(self, menu, icon, title, action):
        image = symbol(icon, "#e0e1e8" if not self.theme.currentIndex() else "#44444e")
        menu.addAction(QIcon(image), title, action)

    def context_menu(self, position):
        if not self.active():
            return
        menu = QMenu(self)
        if self.files.itemAt(position) is None:
            self.files.clearSelection()
        if self.selected_files():
            self.menu_action(menu, "download", "Скачать\tCtrl+S", self.choose_download)
        if len(self.selected_ids()) == 1:
            self.menu_action(menu, "rename", "Переименовать\tF2", self.rename)
            self.menu_action(menu, "move", "Переместить…", self.move_selected)
        if self.selected_ids():
            self.menu_action(menu, "delete", "Удалить\tDel", self.delete)
            menu.addSeparator()
        self.menu_action(menu, "folder", "Новая папка\tCtrl+Shift+N", self.mkdir)
        self.menu_action(menu, "upload", "Загрузить файлы…\tCtrl+U", self.choose_upload)
        self.menu_action(menu, "folder", "Загрузить папку…", self.choose_folder)
        self.menu_action(menu, "upload", "Вставить файлы\tCtrl+V", self.paste_files)
        menu.exec(self.files.viewport().mapToGlobal(position))
        menu.deleteLater()

    def upload_menu(self):
        menu = QMenu(self)
        self.menu_action(menu, "upload", "Загрузить файлы…\tCtrl+U", self.choose_upload)
        self.menu_action(menu, "folder", "Загрузить папку…", self.choose_folder)
        self.menu_action(menu, "upload", "Вставить файлы\tCtrl+V", self.paste_files)
        menu.exec(self.upload_btn.mapToGlobal(self.upload_btn.rect().bottomLeft()))
        menu.deleteLater()

    def paste_files(self):
        if not self.active():
            return
        if self.search.hasFocus():
            self.search.paste()
            return
        mime = QApplication.clipboard().mimeData()
        paths, skipped = dropped_files(mime) if mime is not None else ([], 0)
        if not paths:
            self.status.setText("Скопируй файлы или папки в системном проводнике.")
            return
        self.upload(paths, self.folder, skipped_links=skipped)

    def choose_folder(self):
        if self.active():
            directory = QFileDialog.getExistingDirectory(self, "Загрузить папку",
                                                         options=QFileDialog.Option.DontUseNativeDialog)
            if directory:
                self.upload([Path(directory)], self.folder)

    def choose_upload(self):
        if self.active():
            names, _ = QFileDialog.getOpenFileNames(self, "Загрузить файлы", options=QFileDialog.Option.DontUseNativeDialog)
            self.upload([Path(name) for name in names], self.folder)

    async def resolve_conflicts(self, conflicts):
        answer = Future()
        self.conflicts_found.emit(conflicts, answer)
        return await asyncio.wrap_future(answer)

    def compare_files(self, conflicts, answer):
        try:
            dialog = ConflictDialog(self, conflicts)
            choices = dialog.choices if dialog.exec() == QDialog.DialogCode.Accepted else None
            dialog.deleteLater()
        except Exception as error:
            answer.set_exception(error)
        else:
            answer.set_result(choices)

    def upload(self, paths, parent, *, skipped_links=0):
        if not self.active() or not paths:
            return
        disk = self.disk

        def uploaded(result):
            if skipped_links:
                result += f" · Пропущено ссылок: {skipped_links}"
            self.after_edit(None)
            self.status.setText(result)

        self.run(self.store.upload_many(disk, parent, paths, self.report, self.stop_transfer, self.paused,
                                        resolve=self.resolve_conflicts), uploaded,
                 label="Подготовка загрузки")

    def file_clicked(self, item):
        if self.disk is None and item.data(ROLE) == CREATE_DISK:
            self.create_disk()

    def open_item(self, item):
        if item.data(ROLE) == CREATE_DISK:
            return
        if self.disk is None and not self.busy:
            self.navigate(item.data(ROLE), None)
            return
        if not self.active():
            return
        entry_id = item.data(ROLE)
        if self.disk.entries[entry_id]["kind"] == "folder":
            self.navigate(self.disk.id, entry_id)
        else:
            self.choose_download()

    def choose_download(self):
        files = self.selected_files()
        if not self.active() or not files:
            return
        directory = QFileDialog.getExistingDirectory(self, "Куда скачать файлы", options=QFileDialog.Option.DontUseNativeDialog | QFileDialog.Option.ShowDirsOnly)
        if not directory:
            return
        disk = self.disk

        def downloaded(_):
            self.status.setText(f"Скачано файлов: {len(files)}")
            self.render_files()

        self.run(self.store.download_many(disk, files, Path(directory), self.report, self.paused, self.stop_transfer),
                 downloaded, label="Подготовка скачивания")

    def drag_files(self):
        ids = self.selected_ids()
        if not self.active() or not ids or len(self.selected_files()) != len(ids):
            return
        disk = self.disk
        signature = (disk.id, tuple(sorted((entry_id, disk.entries[entry_id]["name"]) for entry_id in ids)))
        staged = self.drag_paths.get(signature)
        if staged and all(path.exists() for path in staged):
            self.start_native_drag(staged)
            return

        async def prepare():
            directory = Path(tempfile.mkdtemp(prefix="drop-", dir=self.temp))
            try:
                return await self.store.download_many(disk, ids, directory, self.report, self.paused, self.stop_transfer)
            except Exception:
                shutil.rmtree(directory, ignore_errors=True)
                raise

        def ready(paths):
            self.drag_paths[signature] = paths
            if QApplication.mouseButtons() & LEFT:
                self.start_native_drag(paths)
            else:
                self.status.setText("Файлы готовы. Перетащи выделение в системный проводник.")

        self.run(prepare(), ready, label="Подготовка файлов для перетаскивания")

    def start_native_drag(self, paths):
        mime = QMimeData()
        mime.setUrls([QUrl.fromLocalFile(str(path)) for path in paths])
        drag = QDrag(self.files)
        drag.setMimeData(mime)
        drag.exec(COPY, COPY)

    def resizeEvent(self, event):
        super().resizeEvent(event)
        if hasattr(self, "preview_timer"):
            self.adapt_toolbar()
            self.schedule_previews()

    def closeEvent(self, event):
        if self.busy:
            self.status.setText("Дождись завершения текущей операции.")
            event.ignore()
            return
        self.stop_previews()
        event.accept()
