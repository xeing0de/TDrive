"""Read-only details for the current explorer selection."""
from datetime import datetime
from pathlib import Path

from PySide6.QtCore import QSize, Qt
from PySide6.QtWidgets import QApplication, QDialog, QGridLayout, QHBoxLayout, QLabel, QVBoxLayout, QWidget

from .operations import location, subtree
from .views import file_size, object_count


class PropertiesDialog(QDialog):
    def __init__(self, owner, ids):
        super().__init__(owner)
        self.setObjectName("properties")
        self.setWindowTitle("Свойства")
        self.setFixedWidth(456)
        entries = owner.disk.entries
        single = len(ids) == 1
        entry = entries[ids[0]]
        is_file = single and entry["kind"] == "file"
        files = folders = size = 0
        for key in ids if is_file else subtree(entries, ids):
            item = entries[key]
            if item["kind"] == "file":
                files += 1
                size += item["size"]
            elif not single or key != ids[0]:
                folders += 1

        layout = QVBoxLayout(self)
        layout.setContentsMargins(22, 22, 22, 18)
        layout.setSpacing(18)
        header = QHBoxLayout()
        header.setSpacing(16)
        picture = QLabel(objectName="propertyIcon", alignment=Qt.AlignmentFlag.AlignCenter)
        picture.setFixedSize(88, 80)
        icon = owner.folder_icon
        if single:
            icon = owner.thumbnails.get(ids[0]) or owner.entry_icon(entry)
        picture.setPixmap(icon.pixmap(QSize(76, 66), self.devicePixelRatioF()))
        header.addWidget(picture)
        summary = QVBoxLayout()
        summary.setSpacing(5)
        summary.addStretch()
        name = entry["name"] if single else object_count(len(ids))
        summary.addWidget(self.label(name, "propertyName", 304))
        if is_file:
            ext = Path(name).suffix[1:].upper()
            kind = f"Файл {ext}" if ext else "Файл"
        else:
            kind = "Папка" if single else "Выделенные объекты"
        summary.addWidget(self.label(f"{kind}  ·  {file_size(size)}", "muted", 304))
        summary.addStretch()
        header.addLayout(summary, 1)
        layout.addLayout(header)

        card = QWidget(objectName="propertyCard")
        card.setAttribute(Qt.WidgetAttribute.WA_StyledBackground)
        grid = QGridLayout(card)
        grid.setContentsMargins(16, 16, 16, 16)
        grid.setHorizontalSpacing(14)
        grid.setVerticalSpacing(14)
        grid.setColumnMinimumWidth(0, 112)
        grid.setColumnStretch(1, 1)
        parents = {entries[key]["parent"] for key in ids}
        folder = location(owner.disk, entry["parent"]) if len(parents) == 1 else "Разные папки"
        rows = [("Расположение", folder)]
        if is_file:
            rows.append(("Тип", entry.get("mime", "Файл")))
        else:
            rows.append(("Содержимое", f"Файлов — {files}   ·   Папок — {folders}"))
        exact = f"{size:,} Б".replace(",", "\u202f")
        rows.append(("Размер", f"{file_size(size)} ({exact})" if size >= 1024 else exact))
        if is_file:
            stamp = datetime.fromtimestamp(entry["mtime_ns"] / 1e9)
            rows.extend([("Изменён", stamp.strftime("%d.%m.%Y  ·  %H:%M")),
                         ("Частей", str(len(entry["chunks"])))])
        for i, (title, value) in enumerate(rows):
            grid.addWidget(QLabel(title, objectName="muted"), i, 0)
            grid.addWidget(self.label(value, "propertyValue", 248), i, 1)
        layout.addWidget(card)
        footer = QHBoxLayout()
        if single:
            path = location(owner.disk, ids[0])
            copy = owner.button("Копировать путь", lambda: QApplication.clipboard().setText(path), footer)
            copy.setAutoDefault(False)
            copy.clicked.connect(lambda: copy.setText("Путь скопирован"))
        footer.addStretch()
        close = owner.button("Закрыть", self.accept, footer, primary=True)
        close.setMinimumWidth(104)
        close.setDefault(True)
        close.setFocus()
        layout.addLayout(footer)
        self.setFixedHeight(self.sizeHint().height())

    @staticmethod
    def label(value, style, width):
        label = QLabel(objectName=style, textFormat=Qt.TextFormat.PlainText)
        label.setTextInteractionFlags(Qt.TextInteractionFlag.TextSelectableByMouse)
        label.ensurePolished()
        text = label.fontMetrics().elidedText(value, Qt.TextElideMode.ElideMiddle, width)
        label.setText(text)
        if value != text:
            label.setToolTip(value)
        return label
