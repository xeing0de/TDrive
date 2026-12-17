"""Small, theme-aware views used by the file browser."""
import re
from datetime import datetime

from PySide6.QtCore import QPoint, QRect, QRectF, QSize, Qt, Signal
from PySide6.QtGui import QStandardItemModel, QColor, QIcon, QPainter, QPainterPath, QPen, QPixmap
from PySide6.QtSvg import QSvgRenderer
from PySide6.QtWidgets import (
    QHeaderView, QHBoxLayout, QLabel, QListView, QMenu, QPushButton, QSizePolicy, QStyle,
    QStyledItemDelegate, QTabBar, QToolButton, QTreeWidget, QVBoxLayout, QWidget,
)

ROLE = Qt.ItemDataRole.UserRole
CREATE_DISK = "create-disk"
CENTER = Qt.AlignmentFlag.AlignCenter
LEFT = Qt.AlignmentFlag.AlignLeft | Qt.AlignmentFlag.AlignVCenter

# Stroke icons share a 24-unit grid. Rasterize at double density for HiDPI screens.
PATHS = {
    "back": "M15 5l-7 7 7 7",
    "next": "M9 5l7 7-7 7",
    "up": "M5 11l7-7 7 7M12 4v16",
    "down": "M5 9l7 7 7-7",
    "refresh": "M20 5v5h-5M20 10a8 8 0 1 0-.7 6",
    "search": "M17 10.5a6.5 6.5 0 1 1-13 0 6.5 6.5 0 1 1 13 0M15.2 15.2L21 21",
    "folder": "M2 7V5q0-1 2-1h5l3 3h8q2 0 2 2v9q0 2-2 2H4q-2 0-2-2ZM9 13h6m-3-3v6",
    "upload": "M4 15v3q0 2 2 2h12q2 0 2-2v-3M12 15V3M7 8l5-5 5 5",
    "download": "M4 15v3q0 2 2 2h12q2 0 2-2v-3M12 3v12M7 10l5 5 5-5",
    "sort": "M4 6h10M4 12h7M4 18h4M17.5 5v14m-4-4 4 4 4-4",
    "list": "M4 5h1m4 0h11M4 12h1m4 0h11M4 19h1m4 0h11",
    "grid": "M4 4h6v6H4ZM14 4h6v6h-6ZM4 14h6v6H4ZM14 14h6v6h-6Z",
    "plus": "M5 12h14M12 5v14",
    "settings": "M4 6h3m4 0h9M4 12h9m4 0h3M4 18h3m4 0h9M7 6a2 2 0 1 0 4 0 2 2 0 1 0-4 0M13 12a2 2 0 1 0 4 0 2 2 0 1 0-4 0M7 18a2 2 0 1 0 4 0 2 2 0 1 0-4 0",
    "minimize": "M5 12h14",
    "maximize": "M5 5h14v14H5Z",
    "restore": "M8 7V4h12v12h-3M4 8h12v12H4Z",
    "close": "M5 5l14 14M5 19L19 5",
    "pause": "M8 5v14M16 5v14",
    "resume": "M6 4l13 8-13 8Z",
    "stop": "M5 5h14v14H5Z",
    "lock": "M7 10V8a5 5 0 0 1 10 0v2M5 10h14q1 0 1 2v7q0 2-2 2H6q-2 0-2-2v-7q0-2 1-2ZM12 14v3",
    "check": "M4 12l5 5 11-11",
    "disk": "M4 14l2-8q.3-1 2-1h8q1.7 0 2 1l2 8M6 13h12a3 3 0 0 1 0 6H6a3 3 0 0 1 0-6ZM16.5 16h.5",
    "rename": "M4 16L16 4q1-1 2 0l2 2q1 1 0 2L8 20l-5 1ZM14 6l4 4",
    "delete": "M3 6h18M9 6V3h6v3M6 6l1 15h10l1-15M10 10v7m4-7v7",
    "move": "M3 12V5h6l3 3h9v12H10M2 17h9m-3-3 3 3-3 3",
}


def symbol(name, color, size=18):
    if name == "brand":
        body = (f'<path fill="{color}" d="M2 7l10-5 10 5-10 5Z"/>'
                f'<path stroke="{color}" stroke-width="2.6" d="M2 11.5l10 5 10-5M2 16.5l10 5 10-5"/>')
    else:
        body = f'<path d="{PATHS[name]}" stroke="{color}" stroke-width="1.85"/>'
    svg = ('<svg xmlns="http://www.w3.org/2000/svg" viewBox="0 0 24 24" fill="none" '
           f'stroke-linecap="round" stroke-linejoin="round">{body}</svg>')
    image = QPixmap(size * 2, size * 2)
    image.fill(Qt.GlobalColor.transparent)
    painter = QPainter(image)
    QSvgRenderer(svg.encode()).render(painter)
    painter.end()
    image.setDevicePixelRatio(2)
    return image


def file_size(size):
    for unit in ("Б", "КиБ", "МиБ", "ГиБ", "ТиБ"):
        if size < 1024 or unit == "ТиБ":
            return f"{size:.1f} {unit}" if unit != "Б" else f"{size} Б"
        size /= 1024


def object_count(count):
    if 11 <= count % 100 <= 14:
        noun = "объектов"
    elif count % 10 == 1:
        noun = "объект"
    elif count % 10 in (2, 3, 4):
        noun = "объекта"
    else:
        noun = "объектов"
    return f"{count} {noun}"


def natural_name(name):
    return [int(piece) if i % 2 else piece for i, piece in enumerate(re.split(r"([0-9]+)", name.casefold()))]


class TabClose(QToolButton):
    def __init__(self, parent):
        super().__init__(parent)
        self.setFixedSize(32, 22)
        self.setObjectName("tabClose")
        self.setFocusPolicy(Qt.FocusPolicy.NoFocus)
        self.setCursor(Qt.CursorShape.PointingHandCursor)
        self.setToolTip("Закрыть вкладку")
        self.setAccessibleName("Закрыть вкладку")

    def paintEvent(self, event):
        painter = QPainter(self)
        painter.setRenderHint(QPainter.RenderHint.Antialiasing)
        color = self.palette().text().color()
        if self.underMouse() or self.isDown():
            tint = QColor(color)
            tint.setAlpha(50 if self.isDown() else 28)
            painter.setBrush(tint)
            painter.setPen(Qt.PenStyle.NoPen)
            painter.drawRoundedRect(QRect(0, 0, 22, 22), 6, 6)
        else:
            color.setAlpha(185)
        painter.setPen(QPen(color, 1.6, Qt.PenStyle.SolidLine, Qt.PenCapStyle.RoundCap))
        painter.drawLine(7, 7, 15, 15)
        painter.drawLine(15, 7, 7, 15)


class BrowserTabs(QTabBar):
    def tabInserted(self, index):
        super().tabInserted(index)
        button = TabClose(self)
        self.setTabButton(index, self.ButtonPosition.RightSide, button)
        button.clicked.connect(self.close_clicked)

    def close_clicked(self):
        for index in range(self.count()):
            if self.tabButton(index, self.ButtonPosition.RightSide) is self.sender():
                self.tabCloseRequested.emit(index)
                return


class PathBar(QWidget):
    clicked = Signal(object)

    def __init__(self):
        super().__init__()
        self.setSizePolicy(QSizePolicy.Policy.Ignored, QSizePolicy.Policy.Fixed)
        self.setFixedHeight(34)
        self.crumbs = []
        self.row = QHBoxLayout(self)
        self.row.setContentsMargins(0, 0, 0, 0)
        self.row.setSpacing(0)

    def set_path(self, crumbs):
        self.crumbs = crumbs
        self.setToolTip(" / ".join(name for _, name in crumbs))
        self.rebuild()

    def resizeEvent(self, event):
        self.rebuild()

    def rebuild(self):
        while self.row.count():
            item = self.row.takeAt(0)
            if widget := item.widget():
                widget.hide()
                widget.deleteLater()
        if not self.crumbs:
            return
        width = self.width()
        metrics = self.fontMetrics()
        start = len(self.crumbs) - 1
        needed = metrics.horizontalAdvance(self.crumbs[-1][1]) + 22
        while start > 0:
            needed += metrics.horizontalAdvance(self.crumbs[start - 1][1]) + 32
            if needed + (40 if start > 1 else 0) > width:
                break
            start -= 1
        if start:
            more = QPushButton("…", objectName="nav")
            more.setFixedWidth(28)
            more.setToolTip("Родительские папки")
            more.clicked.connect(self.show_ancestors)
            self.row.addWidget(more)
            width -= 28
        for i, (key, name) in enumerate(self.crumbs[start:], start):
            if i:
                separator = QLabel("›", objectName="muted", alignment=CENTER)
                separator.setFixedWidth(12)
                self.row.addWidget(separator)
                width -= 12
            current = i == len(self.crumbs) - 1
            label = metrics.elidedText(name, Qt.TextElideMode.ElideMiddle, max(0, width - 18))
            button = QPushButton(label.replace("&", "&&"), objectName="current" if current else "crumb")
            button.setToolTip(name)
            button.setMaximumWidth(max(0, width))
            if current:
                button.setAttribute(Qt.WidgetAttribute.WA_TransparentForMouseEvents)
                button.setFocusPolicy(Qt.FocusPolicy.NoFocus)
            else:
                button.clicked.connect(lambda _, folder=key: self.clicked.emit(folder))
            self.row.addWidget(button)
            width -= button.sizeHint().width()
        self.row.addStretch()

    def show_ancestors(self):
        menu = QMenu(self)
        for key, name in self.crumbs[:-1]:
            menu.addAction(name.replace("&", "&&"), lambda checked=False, folder=key: self.clicked.emit(folder))
        menu.exec(self.mapToGlobal(QPoint(0, self.height())))
        menu.deleteLater()


def hover_color(palette):
    # The transparent item-view stylesheet also clears the Button brush.
    color = palette.text().color()
    color.setAlpha(23)
    return color


class DiskTree(QTreeWidget):
    def __init__(self):
        super().__init__()
        self.setMouseTracking(True)
        self.hovered = None

    def mouseMoveEvent(self, event):
        item = self.itemAt(event.position().toPoint())
        if self.hovered is not item:
            self.hovered = item
            self.viewport().update()
        super().mouseMoveEvent(event)

    def leaveEvent(self, event):
        self.hovered = None
        self.viewport().update()
        super().leaveEvent(event)

    def drawRow(self, painter, option, index):
        # Paint the indentation and the label together. Qt otherwise applies
        # hover/selection separately to the branch and to the item.
        selected = self.selectionModel().isSelected(index)
        hover = self.isEnabled() and self.hovered is self.itemFromIndex(index)
        create = index.data(ROLE) == CREATE_DISK
        palette = self.palette()
        accent = palette.link().color()
        rect = option.rect.adjusted(0, 1, 0, -1)
        painter.save()
        painter.setRenderHint(QPainter.RenderHint.Antialiasing)
        painter.setRenderHint(QPainter.RenderHint.SmoothPixmapTransform)
        if selected or hover:
            painter.setBrush(palette.highlight() if selected else hover_color(palette))
            painter.setPen(Qt.PenStyle.NoPen)
            painter.drawRoundedRect(rect, 7, 7)
        x = self.visualRect(index).left() + 5
        y = rect.center().y()
        if index.model().hasChildren(index):
            painter.save()
            painter.setPen(QPen(palette.mid().color(), 1.5))
            painter.translate(x - 12, y)
            if self.isExpanded(index):
                painter.rotate(90)
            painter.drawLine(-2, -4, 2, 0)
            painter.drawLine(-2, 4, 2, 0)
            painter.restore()
        if create:
            painter.setPen(QPen(accent, 2, Qt.PenStyle.SolidLine, Qt.PenCapStyle.RoundCap))
            painter.drawLine(x + 4, y, x + 16, y)
            painter.drawLine(x + 10, y - 6, x + 10, y + 6)
        else:
            icon = index.data(Qt.ItemDataRole.DecorationRole)
            icon.paint(painter, QRect(x, y - 10, 20, 20))
        label_rect = rect.adjusted(x + 27, 0, -6, 0)
        painter.setPen(accent if create else palette.text().color())
        label = painter.fontMetrics().elidedText(index.data(), Qt.TextElideMode.ElideRight, label_rect.width())
        painter.drawText(label_rect, LEFT, label)
        painter.restore()


class EmptyView(QWidget):
    def __init__(self, viewport):
        super().__init__(viewport)
        self.setAttribute(Qt.WidgetAttribute.WA_TransparentForMouseEvents)
        column = QVBoxLayout(self)
        column.setSpacing(8)
        column.addStretch()
        self.image = QLabel(alignment=CENTER)
        self.title = QLabel(objectName="emptyTitle", alignment=CENTER)
        self.hint = QLabel(objectName="muted", alignment=CENTER, wordWrap=True)
        for widget in (self.image, self.title, self.hint):
            column.addWidget(widget)
        self.create = QPushButton("Создать диск", objectName="primary")
        column.addSpacing(6)
        column.addWidget(self.create, alignment=CENTER)
        column.addStretch()

    def display(self, icon, title, hint, create=False):
        self.create.setVisible(create)
        self.setAttribute(Qt.WidgetAttribute.WA_TransparentForMouseEvents, not create)
        self.image.setPixmap(icon.pixmap(QSize(84, 64), 2.0))
        self.title.setText(title)
        self.hint.setText(hint)
        self.setGeometry(self.parentWidget().rect())
        self.show()


class ListHeading(QHeaderView):
    fields = ("name", "size", "mime", "mtime_ns")

    def __init__(self, owner):
        super().__init__(Qt.Orientation.Horizontal, owner)
        self.owner = owner
        self.setFixedHeight(32)
        model = QStandardItemModel(0, 4, self)
        model.setHorizontalHeaderLabels(["Имя", "Размер", "Тип", "Изменён"])
        self.setModel(model)
        self.setDefaultAlignment(LEFT)
        self.setSectionsClickable(True)
        self.setHighlightSections(False)
        self.setSortIndicatorShown(True)
        self.setMinimumSectionSize(78)
        self.setSectionResizeMode(0, self.ResizeMode.Stretch)
        for i, size in enumerate((0, 108, 108, 155)):
            if i:
                self.resizeSection(i, owner.preferences.value(f"column{i}", size, type=int))
        self.sectionClicked.connect(self.sort)
        self.sectionResized.connect(self.resize_column)

    def resize_column(self, section, old, size):
        if section and size:
            self.owner.preferences.setValue(f"column{section}", size)
        if hasattr(self.owner, "files"):
            self.owner.files.viewport().update()

    def resizeEvent(self, event):
        super().resizeEvent(event)
        self.setSectionHidden(2, self.width() < 630)
        self.setSectionHidden(3, self.width() < 510)
        self.setMaximumSectionSize(max(155, self.width() // 4))

    def set_sort(self, field, descending):
        if field in self.fields:
            self.setSortIndicator(self.fields.index(field), Qt.SortOrder.DescendingOrder if descending
                                  else Qt.SortOrder.AscendingOrder)

    def sort(self, section):
        field = self.fields[section]
        self.owner.sort_files(field, field == self.owner.sort_field and not self.owner.descending)


class FileDelegate(QStyledItemDelegate):
    def __init__(self, view):
        super().__init__(view)
        self.view = view

    def sizeHint(self, option, index):
        if self.view.viewMode() == QListView.ViewMode.IconMode:
            return self.view.gridSize()
        return QSize(0, 48)

    def paint(self, painter, option, index):
        key = index.data(ROLE)
        window = self.view.window
        entry = window.disk.entries.get(key) if window.disk else None
        if window.disk and not entry:
            return
        grid = self.view.viewMode() == QListView.ViewMode.IconMode
        selected = option.state & QStyle.StateFlag.State_Selected
        hover = option.state & QStyle.StateFlag.State_MouseOver
        palette = option.palette
        muted = palette.mid().color()
        accent = palette.link().color()
        rect = option.rect.adjusted(6, 6, -6, -6) if grid else option.rect.adjusted(7, 1, -7, -1)
        painter.save()
        painter.setRenderHint(QPainter.RenderHint.Antialiasing)
        painter.setRenderHint(QPainter.RenderHint.SmoothPixmapTransform)
        if selected or hover:
            painter.setBrush(palette.highlight() if selected else hover_color(palette))
            painter.setPen(QPen(accent, 1) if selected else Qt.PenStyle.NoPen)
            painter.drawRoundedRect(rect, 9, 9)
        if grid:
            bounds = rect.adjusted(10, 8, -10, -49)
        else:
            bounds = QRect(rect.left()+10, rect.top()+5, 36, 36)
        icon = index.data(Qt.ItemDataRole.DecorationRole)
        create = key == CREATE_DISK and window.disk is None
        if create:
            radius = 30 if grid else 14
            center = bounds.center()
            tint = QColor(accent)
            tint.setAlpha(42 if hover else 25)
            painter.setBrush(tint)
            painter.setPen(Qt.PenStyle.NoPen)
            painter.drawEllipse(center, radius, radius)
            painter.setPen(QPen(accent, 3 if grid else 2, Qt.PenStyle.SolidLine, Qt.PenCapStyle.RoundCap))
            arm = radius // 2
            painter.drawLine(center - QPoint(arm, 0), center + QPoint(arm, 0))
            painter.drawLine(center - QPoint(0, arm), center + QPoint(0, arm))
        elif isinstance(icon, QIcon):
            pixels = icon.pixmap(bounds.size() * 2)
            size = pixels.size().scaled(bounds.size(), Qt.AspectRatioMode.KeepAspectRatio)
            target = QRect(QPoint(), size)
            target.moveCenter(bounds.center())
            painter.save()
            if key in window.thumbnails:
                clip = QPainterPath()
                clip.addRoundedRect(QRectF(target), 5, 5)
                painter.setClipPath(clip)
            painter.drawPixmap(target, pixels)
            painter.restore()
        size = index.data(ROLE + 1)
        if grid:
            name_rect = QRect(rect.left()+6, rect.bottom()-44, rect.width()-12, 22)
            size_rect = name_rect.translated(0, 18)
        else:
            header = window.headings

            def cell(column):
                return QRect(header.sectionViewportPosition(column) + 6, rect.y(),
                             max(0, header.sectionSize(column) - 12), rect.height())

            name_rect = cell(0).adjusted(50, 0, 0, 0)
            size_rect = cell(1)
            if entry:
                painter.setPen(muted)
                if not header.isSectionHidden(2):
                    kind = "Папка" if entry["kind"] == "folder" else entry.get("mime", "")
                    painter.drawText(cell(2), LEFT, option.fontMetrics.elidedText(
                        kind, Qt.TextElideMode.ElideRight, cell(2).width()))
                if not header.isSectionHidden(3) and entry.get("mtime_ns"):
                    stamp = datetime.fromtimestamp(entry["mtime_ns"] / 1e9)
                    painter.drawText(cell(3), LEFT, stamp.strftime("%d.%m.%Y   %H:%M"))
        label = option.fontMetrics.elidedText(index.data(), Qt.TextElideMode.ElideMiddle, name_rect.width())
        painter.setPen(accent if create else palette.text().color())
        painter.drawText(name_rect, CENTER if grid else LEFT, label)
        if grid:
            font = painter.font()
            font.setPixelSize(12)
            painter.setFont(font)
        painter.setPen(muted)
        painter.drawText(size_rect, CENTER if grid else LEFT, size)
        painter.restore()
