from PySide6.QtCore import Qt, Signal
from PySide6.QtGui import QKeySequence, QShortcut
from PySide6.QtWidgets import QStackedWidget, QWidget


class Page(QWidget):
    back = Signal()
    open_page = Signal(QWidget)


class PageStack(QStackedWidget):
    def __init__(self, parent=None):
        super().__init__(parent)
        self.trail = []

    def add_root(self, page):
        self.addWidget(page)
        if isinstance(page, Page):
            page.open_page.connect(self.push)

    def show_root(self, page):
        while self.trail:
            self.pop()
        self.setCurrentWidget(page)

    def push(self, page):
        self.trail.append(self.currentWidget())
        self.addWidget(page)
        page.back.connect(self.pop)
        page.open_page.connect(self.push)
        self.setCurrentWidget(page)

    def pop(self):
        if self.trail:
            page = self.currentWidget()
            self.setCurrentWidget(self.trail.pop())
            self.removeWidget(page)
            page.deleteLater()


def on_enter(view, callback):
    for key in (Qt.Key.Key_Return, Qt.Key.Key_Enter):
        QShortcut(QKeySequence(key), view, activated=callback, context=Qt.ShortcutContext.WidgetShortcut)
