from PySide6.QtCore import QPointF, QRectF, Qt
from PySide6.QtGui import QColor, QIcon, QLinearGradient, QPainter, QPainterPath, QPixmap, QRadialGradient
from PySide6.QtWidgets import QComboBox, QWidget


class Choice(QComboBox):
    def paintEvent(self, event):
        super().paintEvent(event)
        painter = QPainter(self)
        painter.setRenderHint(QPainter.RenderHint.Antialiasing)
        painter.setPen(self.palette().windowText().color())
        painter.translate(self.width() - 14, self.height() / 2)
        painter.drawLine(-4, -2, 0, 2)
        painter.drawLine(0, 2, 4, -2)


def document_icon(extension):
    color = {
        "PDF": "#d75a57", "DOC": "#578acb", "DOCX": "#578acb",
        "CSV": "#409778", "XLSX": "#409778", "ZIP": "#b37539",
        "MP3": "#9964c4", "MP4": "#a8547c", "MOV": "#a8547c", "PPTX": "#c85b33",
        "JPG": "#447fa5", "JPEG": "#447fa5", "PNG": "#447fa5", "WEBP": "#447fa5",
        "PY": "#386693", "OGG": "#9964c4", "WAV": "#9964c4", "RAR": "#b37539",
    }.get(extension, "#66788d")
    pixmap = QPixmap(144, 144)
    pixmap.fill(Qt.GlobalColor.transparent)
    painter = QPainter(pixmap)
    painter.setRenderHint(QPainter.RenderHint.Antialiasing)
    painter.setPen(Qt.PenStyle.NoPen)
    painter.setBrush(QColor("#dadce3"))
    painter.drawRoundedRect(QRectF(26, 10, 92, 124), 10, 10)
    painter.setBrush(QColor("#a4aab7"))
    for y in (32, 48, 64):
        painter.drawRoundedRect(QRectF(42, y, 60, 6), 3, 3)
    painter.setBrush(QColor(color))
    painter.drawRoundedRect(QRectF(16, 81, 95, 40), 8, 8)
    font = painter.font()
    font.setPixelSize(25)
    font.setBold(True)
    painter.setFont(font)
    painter.setPen(Qt.GlobalColor.white)
    painter.drawText(QRectF(16, 81, 95, 40), Qt.AlignmentFlag.AlignCenter, extension)
    painter.end()
    return QIcon(pixmap)


class LoginBackdrop(QWidget):
    """Scale the landscape to the available window without stretching the sun."""

    def paintEvent(self, event):
        painter = QPainter(self)
        painter.setRenderHint(QPainter.RenderHint.Antialiasing)
        width, height = self.width(), self.height()
        dark = self.window().theme.currentIndex() == 0
        center = QPointF(width * .145, height * .49)
        glow = QRadialGradient(center, max(width * .52, height * .8))
        glow.setColorAt(0, QColor("#99f59b5c" if dark else "#90ffb165"))
        glow.setColorAt(.55, QColor("#30462e35" if dark else "#40f5ae92"))
        glow.setColorAt(1, QColor("transparent"))
        painter.fillRect(self.rect(), glow)
        painter.setPen(Qt.PenStyle.NoPen)
        painter.setBrush(QColor("#ffdaa1" if dark else "#fff6d8"))
        radius = min(width * .035, height * .06)
        painter.drawEllipse(center, radius, radius)
        layers = [
            ("#995e4c53", "#90e8b59f", [.68, .54, .62, .49, .60, .66, .54, .42, .53, .38, .52]),
            ("#ab3b3644", "#a8c0b1b0", [.57, .66, .59, .68, .61, .73, .65, .54, .62, .56, .46]),
            ("#c0292934", "#ad979bae", [.68, .75, .70, .78, .65, .80, .76, .72, .66, .71, .60]),
            ("#d11b1c23", "#b0798399", [.76, .82, .84, .88, .81, .88, .86, .81, .74, .78, .70]),
        ]
        for night, day, points in layers:
            ridge = QPainterPath(QPointF(0, height))
            for i, value in enumerate(points):
                ridge.lineTo(width * i / (len(points) - 1), value * height)
            ridge.lineTo(width, height)
            painter.fillPath(ridge, QColor(night if dark else day))


def folder_icon():
    pixmap = QPixmap(192, 144)
    pixmap.fill(Qt.GlobalColor.transparent)
    painter = QPainter(pixmap)
    painter.setRenderHint(QPainter.RenderHint.Antialiasing)
    painter.setPen(Qt.PenStyle.NoPen)
    painter.setBrush(QColor("#df9146"))
    painter.drawRoundedRect(QRectF(10, 12, 78, 50), 12, 12)
    painter.drawRoundedRect(QRectF(10, 28, 172, 104), 12, 12)
    painter.setBrush(QColor("#fff0cf"))
    painter.drawRoundedRect(QRectF(19, 36, 154, 78), 7, 7)
    front = QLinearGradient(0, 46, 0, 132)
    front.setColorAt(0, QColor("#ffda8e"))
    front.setColorAt(1, QColor("#efa451"))
    painter.setBrush(front)
    painter.drawRoundedRect(QRectF(10, 46, 172, 86), 12, 12)
    painter.end()
    return QIcon(pixmap)


def accent_color(dark):
    return "#ffb974" if dark else "#a8490e"


def stylesheet(dark, transparent):
    if dark:
        bg, panel, field, hover, border = "#191a20", "#212228", "#15161b", "#303139", "#383940"
        fg, muted, accent, ink = "#f5f3ef", "#b6b5be", accent_color(dark), "#35200e"
        glass, card = "rgba(27,28,33,205)", "rgba(35,36,42,242)"
        selected, disabled = "#534338", "#85858f"
    else:
        bg, panel, field, hover, border = "#fdfdfe", "#f3f3f6", "#ffffff", "#e8e8ee", "#dcdee5"
        fg, muted, accent, ink = "#25242b", "#605e69", accent_color(dark), "#ffffff"
        glass, card = "rgba(246,246,248,211)", "rgba(255,254,252,242)"
        selected, disabled = "#f6dfcd", "#86828c"
    return f"""
    QWidget {{ color: {fg}; font-size: 13px; }}
    QWidget#shell {{ background: {glass if transparent else bg}; border: 1px solid {border}; }}
    QWidget#title, QWidget#footer {{ background: {'#27282f' if dark else '#ebecf1'}; }}
    QWidget#footer {{ border-top: 1px solid {border}; }}
    QWidget#title {{ border-bottom: 1px solid {border}; }}
    QWidget#sidebar {{ background: {glass if transparent else panel}; }}
    QSplitter::handle {{ background: {border}; width: 4px; }}
    QSplitter::handle:hover {{ background: {accent}; }}
    QWidget#transfers {{ background: {panel}; border-top: 1px solid {border}; }}
    QTabBar::tab {{ background: transparent; padding: 5px 13px 5px 12px; color: {muted};
        border-radius: 8px; margin-right: 4px; min-width: 80px; max-width: 206px; }}
    QDialog#properties {{ background: {panel}; }}
    QLabel#propertyName {{ font-size: 18px; font-weight: 600; }}
    QLabel#propertyIcon {{ background: {field}; border-radius: 12px; }}
    QLabel#propertyValue {{ font-weight: 500; }}
    QWidget#propertyCard {{ background: {field}; border: 1px solid {border}; border-radius: 12px; }}
    QTabBar::tab:hover {{ background: {hover}; color: {fg}; }}
    QTabBar::tab:selected {{ background: {selected}; color: {fg}; }}
    QHeaderView::section {{ background: {panel}; color: {fg}; border: 0;
        border-right: 1px solid {border}; padding: 4px; }}
    QHeaderView::section:hover {{ background: {hover}; }}
    QWidget#transfers QListWidget::item {{ padding: 5px; border-radius: 5px; }}
    QWidget#transfers QListWidget::item:selected {{ background: {selected}; }}
    QWidget#loginCard {{ background: {card}; border: 1px solid {border}; border-radius: 18px; }}
    QLabel#brand {{ font-size: 17px; font-weight: 700; }}
    QPushButton#home {{ text-align: left; font-size: 13px; padding: 7px 10px;
        background: transparent; border: 1px solid transparent; font-weight: 600; }}
    QPushButton#home:hover {{ background: {hover}; }}
    QPushButton#home:focus {{ border-color: {accent}; }}
    QLabel#emptyTitle {{ font-size: 17px; font-weight: 600; }}
    QWidget#separator {{ background: {border}; }}
    QWidget#comparison {{ background: {bg}; border: 1px solid {border}; border-radius: 12px; }}
    QLabel#comparisonImage {{ background: {field}; border-radius: 8px; }}
    QWidget#summary {{ background: {field}; border-radius: 9px; }}
    QLineEdit#search {{ min-height: 20px; padding: 6px; border-radius: 10px; }}
    QLabel#heading {{ font-size: 24px; font-weight: 650; }}
    QLabel#muted, QLabel#status, QCheckBox {{ color: {muted}; }}
    QLabel#status {{ font-size: 12px; }}
    QCheckBox {{ spacing: 9px; }}
    QCheckBox::indicator:unchecked {{
        width: 14px; height: 14px; border: 1px solid {disabled};
        background: {field}; border-radius: 3px;
    }}
    QCheckBox::indicator:checked {{
        width: 10px; height: 10px; border: 3px solid {selected};
        background: {accent}; border-radius: 4px;
    }}
    QLabel#error {{ color: {'#ffab9d' if dark else '#a92521'}; }}
    QLabel#fieldLabel {{ font-weight: 600; }}
    QLineEdit, QPushButton, QComboBox {{
        background: {field}; border: 1px solid {border}; border-radius: 7px;
        padding: 6px 10px; min-height: 18px;
    }}
    QLineEdit {{ selection-background-color: {selected}; selection-color: {fg}; placeholder-text-color: {disabled}; }}
    QLineEdit:focus {{ border-color: {accent}; }}
    QWidget#loginCard QLineEdit {{ min-height: 25px; padding: 6px 12px; }}
    QPushButton, QComboBox {{ background: {panel}; }}
    QComboBox::drop-down {{ border: none; width: 20px; }}
    QComboBox {{ padding-right: 21px; }}
    QWidget#title QPushButton, QWidget#title QComboBox, QPushButton#nav, QPushButton#link {{
        background: transparent; border-color: transparent;
    }}
    QPushButton#link {{ color: {accent}; }}
    QPushButton:hover, QComboBox:hover, QWidget#title QPushButton:hover,
    QWidget#title QComboBox:hover, QPushButton#nav:hover, QPushButton#link:hover {{ background: {hover}; }}
    QPushButton:disabled {{ color: {disabled}; }}
    QPushButton#primary, QPushButton#primarySplit, QPushButton#primaryMore {{ background: {accent}; color: {ink}; border-color: transparent; font-weight: 600; }}
    QPushButton#primary:hover, QPushButton#primarySplit:hover, QPushButton#primaryMore:hover {{ background: {'#ffd5aa' if dark else '#ac531b'}; }}
    QPushButton#primary:disabled, QPushButton#primarySplit:disabled, QPushButton#primaryMore:disabled {{ background: {hover}; color: {disabled}; }}
    QPushButton#primarySplit, QPushButton#action {{ min-height: 20px; }}
    QPushButton#action {{ background: transparent; border-color: transparent; }}
    QPushButton#action:hover {{ background: {hover}; }}
    QPushButton#primarySplit {{ border-top-right-radius: 0; border-bottom-right-radius: 0; }}
    QPushButton#primaryMore {{ padding: 0; border-top-left-radius: 0; border-bottom-left-radius: 0;
        border-left: 1px solid rgba(60,35,20,65); }}
    QPushButton#nav, QPushButton#resume, QPushButton#close {{ padding: 0 5px; }}
    QPushButton#nav:checked, QPushButton#resume {{
        background: {selected}; color: {accent}; border-color: transparent; font-weight: 600;
    }}
    QPushButton#crumb, QPushButton#current {{ border: none; padding: 6px; background: transparent; }}
    QPushButton#crumb {{ color: {muted}; }}
    QPushButton#current {{ font-weight: 600; }}
    QPushButton#crumb:hover, QPushButton#action:hover {{ background: {hover}; }}
    QWidget#title QPushButton#close:hover {{ background: #cf4646; }}
    QPushButton:focus, QPushButton#nav:focus, QPushButton#action:focus {{ border-color: {accent}; }}
    QWidget#loginCard QPushButton#primary {{ min-height: 26px; }}
    QFileDialog QAbstractItemView, QDialog QAbstractItemView {{
        background: {field}; alternate-background-color: {panel}; color: {fg};
        selection-color: {fg}; selection-background-color: {selected}; border: 1px solid {border};
    }}
    QFileDialog QHeaderView::section {{ background: {panel}; color: {fg}; padding: 5px; border: 0; }}
    QScrollBar {{ background: transparent; border: none; margin: 0; }}
    QScrollBar:vertical {{ width: 10px; }}
    QScrollBar:horizontal {{ height: 10px; }}
    QScrollBar::handle {{ background: {disabled}; border-radius: 3px; }}
    QScrollBar::handle:vertical {{ min-height: 32px; margin: 2px; }}
    QScrollBar::handle:horizontal {{ min-width: 32px; margin: 2px; }}
    QScrollBar::handle:hover {{ background: {muted}; }}
    QScrollBar::add-line, QScrollBar::sub-line {{ width: 0; height: 0; border: 0; }}
    QScrollBar::add-page, QScrollBar::sub-page {{ background: transparent; }}
    QTreeWidget, QListWidget {{ background: transparent; border: 0; outline: 0; }}
    QTreeWidget::item {{ height: 34px; padding: 0 4px; border-radius: 7px; }}
    QLabel#activity {{ font-size: 13px; font-weight: 500; }}
    QLabel#waiting {{ color: {accent}; font-size: 13px; font-weight: 600; }}
    QToolTip {{ color: {fg}; background: {panel}; padding: 5px; border: 1px solid {border}; }}
    QDialog, QMenu, QComboBox QAbstractItemView {{ background: {panel}; color: {fg}; }}
    QMenu {{ border: 1px solid {border}; padding: 4px; }}
    QMenu::separator {{ height: 1px; background: {border}; margin: 4px 8px; }}
    QMenu::item {{ padding: 8px 30px; border-radius: 4px; }}
    QMenu::item:selected {{ background: {hover}; }}
    QProgressBar {{ background: {hover}; border: 0; border-radius: 3px; min-height: 6px; }}
    QProgressBar::chunk {{ background: {accent}; border-radius: 3px; }}
    """


def disk_icon():
    image = QPixmap(96, 96)
    image.fill(Qt.GlobalColor.transparent)
    painter = QPainter(image)
    painter.setRenderHint(QPainter.RenderHint.Antialiasing)
    painter.setPen(Qt.PenStyle.NoPen)
    painter.setBrush(QColor("#bd7b38"))
    painter.drawRoundedRect(QRectF(4, 12, 88, 73), 14, 14)
    painter.setBrush(QColor("#f7c47b"))
    painter.drawRoundedRect(QRectF(4, 12, 88, 46), 12, 12)
    painter.setBrush(QColor("#fff4dc"))
    painter.drawEllipse(QPointF(72, 71), 6, 6)
    painter.drawRoundedRect(QRectF(15, 68, 32, 6), 3, 3)
    painter.end()
    return QIcon(image)


def set_palette(app, dark):
    from PySide6.QtGui import QPalette

    palette = QPalette()
    colors = {
        "Window": ("#26272f", "#f3f2f5"),
        "Base": ("#1b1c21", "#ffffff"),
        "AlternateBase": ("#23242b", "#f4f3f5"),
        "Button": ("#292a31", "#eeeef3"),
        "Link": (accent_color(True), accent_color(False)),
        "Mid": ("#afb1bc", "#616370"),
        "PlaceholderText": ("#aaaeba", "#646575"),
        "Highlight": ("#41352d", "#fcead9"),
        "ToolTipBase": ("#303139", "#fffefc"),
    }
    for role, pair in colors.items():
        palette.setColor(getattr(QPalette.ColorRole, role), QColor(pair[0 if dark else 1]))
    for role in ("Text", "WindowText", "ButtonText", "HighlightedText", "ToolTipText"):
        palette.setColor(getattr(QPalette.ColorRole, role), QColor("#f5f3ef" if dark else "#25242b"))
    app.setPalette(palette)
