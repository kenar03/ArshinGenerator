import base64
import json
import logging
import sqlite3

from PySide6.QtCore import QByteArray, QEvent, QObject, QTimer, Qt
from PySide6.QtWidgets import QApplication


GEOMETRY_SETTING = "main_window_geometry"
COLUMNS_SETTING = "protocol_column_widths"


def restore_geometry(window, storage, preferred_width):
    normal = window.geometry()
    areas = [screen.availableGeometry() for screen in QApplication.screens()]
    available = QApplication.primaryScreen().availableGeometry()
    maximized = restored = False
    try:
        if raw := storage.setting(GEOMETRY_SETTING):
            data = json.loads(raw)
            if not isinstance(data, dict) or type(data.get("maximized")) is not bool:
                raise ValueError("Неверный формат геометрии окна")
            geometry = base64.b64decode(data["qt"], validate=True)
            if not window.restoreGeometry(QByteArray(geometry)):
                raise ValueError("Qt не восстановил геометрию окна")
            normal = window.normalGeometry() if window.isMaximized() else window.geometry()
            area = next((area for area in areas if area.contains(normal.center())), None)
            if area is not None:
                available, restored = area, True
            maximized = data["maximized"]
    except (ValueError, TypeError, KeyError, sqlite3.Error):
        logging.info("Не удалось восстановить геометрию основного окна", exc_info=True)
    window.setWindowState(Qt.WindowState.WindowNoState)
    # Размеры виджетов и рабочей области Qt выражены в одних логических пикселях.
    window.winId()
    available = available.marginsRemoved(window.windowHandle().frameMargins())
    normal.setWidth(min(max(normal.width(), preferred_width), available.width()))
    normal.setHeight(min(normal.height(), available.height()))
    if not restored:
        normal.moveCenter(available.center())
    normal.moveLeft(max(available.left(), min(normal.left(), available.right() - normal.width() + 1)))
    normal.moveTop(max(available.top(), min(normal.top(), available.bottom() - normal.height() + 1)))
    window.setGeometry(normal)
    if maximized:
        window.setWindowState(Qt.WindowState.WindowMaximized)


def restore_columns(header, storage, setting, first):
    try:
        if not (raw := storage.setting(setting)):
            return None
        data = json.loads(raw)
        widths = data.get("widths") if isinstance(data, dict) else data
        if (not isinstance(widths, list) or len(widths) != header.count() - first or any(
            type(width) is not int or not header.minimumSectionSize() <= width <= header.maximumSectionSize()
            for width in widths
        )):
            raise ValueError("Неверный формат ширины столбцов")
        for column, width in enumerate(widths, first):
            header.resizeSection(column, width)
        return data.get("fill") if isinstance(data, dict) else None
    except (ValueError, sqlite3.Error):
        logging.info("Не удалось восстановить ширину столбцов", exc_info=True)
        return None


class AdaptiveColumns(QObject):
    def __init__(self, view, storage, *, flexible, setting=COLUMNS_SETTING, first=1):
        super().__init__(view)
        self.view = view
        self.header = view.horizontalHeader()
        self.storage = storage
        self.setting = setting
        self.first = first
        fill = restore_columns(self.header, storage, setting, first)
        self.preferred = [self.header.sectionSize(i) for i in range(self.header.count())]
        self.flexible = tuple(flexible)
        self.fill_column = fill if type(fill) is int and fill in self.flexible else self.flexible[0]
        self.applying = False
        self.timer = QTimer(self)
        self.timer.setSingleShot(True)
        self.timer.timeout.connect(self.fit)
        view.viewport().installEventFilter(self)
        self.header.sectionResized.connect(self.resized)
        self.schedule()

    def save(self):
        try:
            data = {"widths": self.preferred[self.first:], "fill": self.fill_column}
            self.storage.set_setting(self.setting, json.dumps(data))
        except sqlite3.Error:
            logging.exception("Не удалось сохранить ширину столбцов")

    def eventFilter(self, watched, event):
        if event.type() in (QEvent.Type.Resize, QEvent.Type.Show):
            self.schedule()
        return False

    def schedule(self):
        self.timer.start(0)

    def resized(self, column, old, new):
        if not self.applying:
            self.preferred[column] = new
            if column == self.fill_column:
                self.fill_column = next(index for index in self.flexible if index != column)
            self.schedule()

    def fit(self):
        widths = self.preferred.copy()
        extra = self.view.viewport().width() - sum(widths)
        widths[self.fill_column] += max(0, extra)
        self.applying = True
        try:
            for column, width in enumerate(widths):
                if width != self.header.sectionSize(column):
                    self.header.resizeSection(column, width)
        finally:
            self.applying = False


def save_preferences(window, columns, storage, maximized):
    geometry = {"qt": base64.b64encode(bytes(window.saveGeometry())).decode("ascii"), "maximized": maximized}
    try:
        storage.set_setting(GEOMETRY_SETTING, json.dumps(geometry))
    except sqlite3.Error:
        logging.exception("Не удалось сохранить параметры интерфейса")
    columns.save()
