from PySide6.QtCore import QPointF, Qt
from PySide6.QtGui import QColor, QPainter, QPen, QPolygonF
from PySide6.QtWidgets import QHBoxLayout, QMenu, QPushButton, QSizePolicy, QWidget

from .style import DISABLED_INK, INK, SURFACE


class MenuButton(QPushButton):
    def __init__(self, label, color, parent):
        super().__init__(parent)
        self.setAccessibleName(label)
        self.setProperty("splitPart", "menu")
        self.setProperty("splitColor", color)
        self.setFixedWidth(28)
        self.setMenu(QMenu(self))

    def paintEvent(self, event):
        super().paintEvent(event)
        color = (SURFACE if self.property("splitColor") else INK) if self.isEnabled() else DISABLED_INK
        # Половина пикселя учитывает разделительную рамку слева от стрелки.
        center = QPointF((self.width() + 1) / 2, self.height() / 2)
        painter = QPainter(self)
        painter.setRenderHint(QPainter.RenderHint.Antialiasing)
        pen = QPen(QColor(color))
        pen.setWidthF(1.5)
        pen.setCapStyle(Qt.PenCapStyle.RoundCap)
        pen.setJoinStyle(Qt.PenJoinStyle.RoundJoin)
        painter.setPen(pen)
        painter.drawPolyline(QPolygonF([center + QPointF(-4, -2), center + QPointF(0, 2), center + QPointF(4, -2)]))


class SplitButton(QWidget):
    def __init__(self, text, slot, *, color="", menu_label=None):
        super().__init__()
        self.action = QPushButton(text, self)
        self.action.setProperty("splitPart", "action")
        self.action.setProperty("splitColor", color)
        self.action.clicked.connect(slot)
        self.arrow = MenuButton(menu_label or f"Меню: {text}", color, self)
        self.setFocusProxy(self.action)

        row = QHBoxLayout(self)
        row.setContentsMargins(0, 0, 0, 0)
        row.setSpacing(0)
        row.addWidget(self.action)
        row.addWidget(self.arrow)
        self.setSizePolicy(QSizePolicy.Policy.Fixed, QSizePolicy.Policy.Fixed)

    def menu(self):
        return self.arrow.menu()

    def click(self):
        self.action.click()

    def setToolTip(self, text):
        super().setToolTip(text)
        self.action.setToolTip(text)
        self.arrow.setToolTip(text)
