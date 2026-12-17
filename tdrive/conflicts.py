"""Compare one pair at a time without fetching originals or preloading a whole batch."""
import asyncio
import mimetypes
from datetime import datetime

from PySide6.QtCore import Qt, QTimer
from PySide6.QtGui import QPixmap
from PySide6.QtWidgets import (
    QCheckBox, QDialog, QHBoxLayout, QLabel, QPushButton, QVBoxLayout, QWidget,
)

from .containers import read_previews
from .preview import create_preview
from .operations import location
from .views import file_size


class FileCard(QWidget):
    def __init__(self, title, action):
        super().__init__(objectName="comparison")
        self.setAttribute(Qt.WidgetAttribute.WA_StyledBackground)
        layout = QVBoxLayout(self)
        layout.setContentsMargins(14, 12, 14, 14)
        layout.setSpacing(8)
        layout.addWidget(QLabel(title, objectName="fieldLabel"))
        self.image = QLabel(alignment=Qt.AlignmentFlag.AlignCenter, objectName="comparisonImage")
        self.image.setFixedSize(246, 136)
        layout.addWidget(self.image)
        self.name = QLabel(textFormat=Qt.TextFormat.PlainText)
        self.name.setFixedWidth(246)
        layout.addWidget(self.name)
        self.details = QLabel(objectName="muted")
        layout.addWidget(self.details)
        self.button = QPushButton(action, autoDefault=False)
        layout.addWidget(self.button)

    def display(self, name, size, mtime_ns, icon):
        self.name.setText(self.name.fontMetrics().elidedText(name, Qt.TextElideMode.ElideMiddle, 246))
        self.name.setToolTip(name)
        details = [file_size(size) if size is not None else "Папка"]
        if mtime_ns is not None:
            details.append(datetime.fromtimestamp(mtime_ns / 1e9).strftime("%d.%m.%Y  %H:%M"))
        self.details.setText("   ·   ".join(details))
        self.image.setPixmap(icon.pixmap(82, 82))
        self.image.setToolTip("")

    def preview(self, raw):
        pixmap = QPixmap()
        if raw and pixmap.loadFromData(raw):
            self.image.setPixmap(pixmap.scaled(self.image.size(), Qt.AspectRatioMode.KeepAspectRatio,
                                               Qt.TransformationMode.SmoothTransformation))
        else:
            self.image.setToolTip("Миниатюра недоступна")


class ConflictDialog(QDialog):
    def __init__(self, window, conflicts, disk):
        super().__init__(window)
        self.owner = window
        self.disk = disk
        self.conflicts = conflicts
        self.choices = []
        self.pending = {}
        self.cached_page = None
        self.cached_images = {}
        self.setWindowTitle("Совпадение имён")
        layout = QVBoxLayout(self)
        layout.setContentsMargins(20, 18, 20, 18)
        layout.setSpacing(12)
        top = QHBoxLayout()
        top.addWidget(QLabel("Какой объект сохранить?", objectName="emptyTitle"))
        top.addStretch()
        self.counter = QLabel(objectName="muted")
        top.addWidget(self.counter)
        layout.addLayout(top)
        self.location = QLabel(objectName="muted", textFormat=Qt.TextFormat.PlainText)
        self.location.setFixedWidth(558)
        layout.addWidget(self.location)
        cards = QHBoxLayout()
        cards.setSpacing(12)
        self.remote = FileCard("В папке назначения", "Оставить существующий")
        self.local = FileCard("Источник", "Заменить")
        self.remote.button.clicked.connect(lambda: self.choose("keep"))
        self.local.button.clicked.connect(lambda: self.choose("replace"))
        cards.addWidget(self.remote)
        cards.addWidget(self.local)
        layout.addLayout(cards)
        self.warning = QLabel("Замена папки затронет всё её содержимое.", wordWrap=True, objectName="muted")
        layout.addWidget(self.warning)
        self.both = QPushButton(autoDefault=False)
        self.both.clicked.connect(lambda: self.choose("both"))
        layout.addWidget(self.both)
        bottom = QHBoxLayout()
        self.apply_all = QCheckBox()
        bottom.addWidget(self.apply_all)
        bottom.addStretch()
        cancel = QPushButton("Отменить операцию", autoDefault=False)
        cancel.clicked.connect(self.reject)
        bottom.addWidget(cancel)
        layout.addLayout(bottom)
        self.timer = QTimer(self, interval=50)
        self.timer.timeout.connect(self.poll)
        self.finished.connect(self.stop_loading)
        self.folder_ahead = [False] * (len(conflicts) + 1)
        for i in reversed(range(len(conflicts))):
            self.folder_ahead[i] = self.folder_ahead[i + 1] or conflicts[i].existing["kind"] == "folder"
        self.show_pair()

    def stop_loading(self):
        self.timer.stop()
        for job in self.pending.values():
            job.cancel()
        self.pending.clear()

    def show_pair(self):
        self.stop_loading()
        current = len(self.choices)
        conflict = self.conflicts[current]
        item, entry = conflict.incoming, conflict.existing
        total = len(self.conflicts)
        self.counter.setText(f"{current + 1} из {total}")
        self.apply_all.setVisible(total - current > 1)
        self.apply_all.setText(f"Применить ко всем оставшимся ({total - current})")
        path = location(self.disk, conflict.parent)
        self.location.setText(self.location.fontMetrics().elidedText(path, Qt.TextElideMode.ElideMiddle, 558))
        self.location.setToolTip(path)
        # Also show the warning before the user applies a decision to a batch.
        self.warning.setVisible(self.folder_ahead[current])
        self.remote.display(entry["name"], entry.get("size"), entry.get("mtime_ns"), self.owner.entry_icon(entry))
        self.local.display(item.name, item.size, item.mtime_ns,
                           self.owner.entry_icon({"kind": item.kind, "name": item.name}))
        if item.path:
            self.local.name.setToolTip(str(item.path))
        elif item.disk:
            self.local.name.setToolTip(location(item.disk, item.entry_id))
        name = self.both.fontMetrics().elidedText(conflict.copy_name, Qt.TextElideMode.ElideMiddle, 350)
        self.both.setText("Сохранить оба  ·  " + name.replace("&", "&&"))
        self.both.setToolTip(conflict.copy_name)
        if item.disk:
            self.load_preview(self.local, item.disk, item.entry_id)
        elif item.kind == "file":
            mime = mimetypes.guess_type(item.name)[0] or ""
            if mime.startswith(("video/", "image/")):
                self.pending[self.local] = self.owner.loop.submit(asyncio.to_thread(create_preview, item.path, mime))
        self.load_preview(self.remote, self.disk, conflict.existing_id)
        if self.pending:
            self.timer.start()

    def load_preview(self, card, disk, key):
        cached = self.owner.thumbnails.get(key) if self.owner.disk is disk else None
        page = disk.entries[key].get("preview")
        if cached:
            card.image.setPixmap(cached.pixmap(card.image.size()))
        elif page:
            self.pending[card] = self.owner.loop.submit(self.load_image(disk, page, key))

    async def load_image(self, disk, page, key):
        cache_key = disk.id, page
        if cache_key != self.cached_page:
            images = {k: data async for k, data in read_previews(self.owner.store.transport, disk, page)}
            self.cached_page, self.cached_images = cache_key, images
            return images.get(key)
        return self.cached_images.get(key)

    def poll(self):
        for card, future in list(self.pending.items()):
            if not future.done():
                continue
            del self.pending[card]
            try:
                raw = future.result()
            except Exception:
                # The user can still decide using the name, size and timestamps.
                raw = None
            card.preview(raw)
        if not self.pending:
            self.timer.stop()

    def choose(self, choice):
        count = len(self.conflicts) - len(self.choices) if self.apply_all.isChecked() else 1
        self.choices.extend([choice] * count)
        if len(self.choices) == len(self.conflicts):
            self.accept()
        else:
            self.show_pair()
