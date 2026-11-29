import base64
import json
import logging
import sqlite3

from PySide6.QtCore import QByteArray, Qt
from PySide6.QtWidgets import QApplication


GEOMETRY_SETTING = "main_window_geometry"
COLUMNS_SETTING = "protocol_column_widths"


def restore_geometry(window, storage):
    fallback = window.geometry()
    try:
        if not (raw := storage.setting(GEOMETRY_SETTING)):
            return
        data = json.loads(raw)
        if not isinstance(data, dict) or type(data.get("maximized")) is not bool:
            raise ValueError("Неверный формат геометрии окна")
        geometry = base64.b64decode(data["qt"], validate=True)
        if not window.restoreGeometry(QByteArray(geometry)):
            raise ValueError("Qt не восстановил геометрию окна")
        normal = window.normalGeometry() if window.isMaximized() else window.geometry()
        window.setWindowState(Qt.WindowState.WindowNoState)
        if not any(screen.availableGeometry().contains(normal) for screen in QApplication.screens()):
            raise ValueError("Сохранённое окно не помещается на доступных экранах")
        window.setGeometry(normal)
        if data["maximized"]:
            window.setWindowState(Qt.WindowState.WindowMaximized)
    except (ValueError, TypeError, KeyError, sqlite3.Error):
        logging.info("Не удалось восстановить геометрию основного окна", exc_info=True)
        window.setWindowState(Qt.WindowState.WindowNoState)
        available = QApplication.primaryScreen().availableGeometry()
        fallback.setWidth(max(window.minimumWidth(), min(fallback.width(), available.width())))
        fallback.setHeight(max(window.minimumHeight(), min(fallback.height(), available.height())))
        fallback.moveCenter(available.center())
        window.setGeometry(fallback)


def restore_columns(header, storage):
    try:
        if not (raw := storage.setting(COLUMNS_SETTING)):
            return False
        widths = json.loads(raw)
        if (not isinstance(widths, list) or len(widths) != header.count() - 1 or any(
            type(width) is not int or not header.minimumSectionSize() <= width <= header.maximumSectionSize()
            for width in widths
        )):
            raise ValueError("Неверный формат ширины столбцов")
        for column, width in enumerate(widths, 1):
            header.resizeSection(column, width)
        return True
    except (ValueError, sqlite3.Error):
        logging.info("Не удалось восстановить ширину столбцов", exc_info=True)
        return False


def save_preferences(window, header, storage, maximized):
    geometry = {"qt": base64.b64encode(bytes(window.saveGeometry())).decode("ascii"), "maximized": maximized}
    widths = [header.sectionSize(column) for column in range(1, header.count())]
    try:
        storage.set_setting(GEOMETRY_SETTING, json.dumps(geometry))
        storage.set_setting(COLUMNS_SETTING, json.dumps(widths))
    except sqlite3.Error:
        logging.exception("Не удалось сохранить параметры интерфейса")
