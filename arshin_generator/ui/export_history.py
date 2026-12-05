from datetime import date, timedelta
import logging
from pathlib import Path

from PySide6.QtCore import QDate, QModelIndex, Signal, QSignalBlocker, QTimer, Qt, QUrl
from PySide6.QtGui import QDesktopServices
from PySide6.QtWidgets import (
    QComboBox, QDateEdit, QHBoxLayout, QLineEdit, QPlainTextEdit, QSplitter,
    QMainWindow, QTabWidget, QTreeWidget, QTreeWidgetItem, QVBoxLayout, QWidget,
)

from .. import readers
from ..domain import OUTCOMES
from ..registry import CATEGORIES, iso_date
from ..storage import EXPORT_MODES, decode
from ..validation import LABELS
from .common import TableModel, button, display, export_time, fit_window, label, message, selected, table
from .file_tasks import FileTask
from .pages import Page, PageStack, on_enter
from .window_preferences import AdaptiveColumns

PAGE_SIZE = 100
UNKNOWN_MODE = "Режим не указан"
SNAPSHOT_FIELDS = {
    **LABELS, "valid_date": "Действительна до", "verification_type": "Вид поверки",
    "sign_cipher": "Шифр знака поверки", "calibration": "Использование результатов калибровки",
    "manufacture_year": "Год выпуска", "sticker": "Номер наклейки", "sign_pass": "Знак поверки в паспорте",
    "sign_mi": "Знак поверки на СИ",
}
EQUIPMENT_FIELDS = {
    "type_number": "Регистрационный номер типа", "serial": "Заводской номер из протокола",
    "registry_serial": "Заводской номер по реестру", "identifier": "Номер записи",
    "model": "Модификация", "valid_from": "Поверено с", "valid_until": "Действительно до",
    "evidence": "Подтверждение", "confirmer": "Подтвердил",
}


def xml_names(raw):
    files = decode(raw, list)
    if files is not None and all(isinstance(name, str) and name for name in files):
        return files
    return None


def folder_path(row):
    value = row["directory"]
    return Path(value) if value and Path(value).is_absolute() else None


def display_day(value):
    day = iso_date(value)
    return day.strftime("%d.%m.%Y") if day else value


def combo(name, choices):
    widget = QComboBox()
    widget.setAccessibleName(name)
    for key, caption in choices:
        widget.addItem(caption, key)
    return widget


class HistoryModel(TableModel):
    @staticmethod
    def alignment(column):
        return Qt.AlignmentFlag.AlignCenter if column < 5 else Qt.AlignmentFlag.AlignLeft | Qt.AlignmentFlag.AlignVCenter

    def headerData(self, section, orientation, role):
        if orientation == Qt.Orientation.Horizontal and role == Qt.ItemDataRole.TextAlignmentRole:
            return self.alignment(section)
        return super().headerData(section, orientation, role)

    def data(self, index, role):
        if index.isValid() and role == Qt.ItemDataRole.TextAlignmentRole:
            return self.alignment(index.column())
        return super().data(index, role)

    def insert(self, position, rows):
        if rows:
            self.beginInsertRows(QModelIndex(), position, position + len(rows) - 1)
            self.rows[position:position] = rows
            self.endInsertRows()

    def insert_export(self, item, has_more):
        record = item[0]
        key = record["sort_date"], record["id"]
        for pos, (other, _) in enumerate(self.rows):
            if other["id"] == record["id"]:
                return
            if (other["sort_date"], other["id"]) < key:
                self.insert(pos, [item])
                return
        if not has_more:
            self.insert(len(self.rows), [item])


class HistoryPage(Page):
    def __init__(self, parent, storage, schema):
        super().__init__(parent)
        self.setWindowTitle("История экспорта")
        fit_window(self, 1010, 595)
        self.storage, self.schema = storage, schema
        self.has_more = False
        self.watermark = 0
        self.closed = False
        self.generation = 0
        self.task = None
        self.timer = QTimer(self, singleShot=True, interval=220)
        self.timer.timeout.connect(self.load_page)

        layout = QVBoxLayout(self)
        layout.setContentsMargins(*(0, 0, 0, 0) if isinstance(parent, QMainWindow) else (18, 16, 18, 16))
        self.search = QLineEdit()
        self.search.setAccessibleName("Поиск по истории экспорта")
        self.search.setPlaceholderText("Номер протокола, заводской номер, тип СИ, имя файла или номер пакета…")
        self.search.setClearButtonEnabled(True)
        layout.addWidget(self.search)

        filters = QHBoxLayout()
        self.period_filter = combo("Период", (("", "Весь период"), ("today", "Сегодня"), ("week", "Последние 7 дней"),
                                              ("month", "Текущий месяц"), ("range", "Указать даты")))
        self.mode_filter = combo("Режим выгрузки", ((None, "Все режимы"), *EXPORT_MODES.items(), ("", UNKNOWN_MODE)))
        for widget in (self.period_filter, self.mode_filter):
            filters.addWidget(widget)
            widget.currentIndexChanged.connect(self.filters_changed)
        filters.addStretch()
        filters.addWidget(button("Сбросить", self.reset_filters))
        layout.addLayout(filters)
        self.date_range = QWidget()
        dates = QHBoxLayout(self.date_range)
        dates.setContentsMargins(0, 0, 0, 0)
        today = QDate.currentDate()
        self.first_day = QDateEdit(QDate(today.year(), today.month(), 1))
        self.last_day = QDateEdit(today)
        for caption, control in (("С даты", self.first_day), ("По дату", self.last_day)):
            control.setAccessibleName(caption)
            control.setDisplayFormat("dd.MM.yyyy")
            control.setCalendarPopup(True)
            control.setMaximumDate(QDate(9998, 12, 31))
            control.dateChanged.connect(self.filters_changed)
            dates.addWidget(label(caption))
            dates.addWidget(control)
        dates.addStretch()
        self.date_range.hide()
        layout.addWidget(self.date_range)

        self.table, self.model = table(
            ("Дата и время", "Протоколов", "Приборов", "XML", "Режим", "Папка сохранения"),
            (147, 100, 90, 51, 128, 180), model_class=HistoryModel,
        )
        self.table.horizontalHeader().setStretchLastSection(False)
        self.columns = AdaptiveColumns(self.table, storage, flexible=(5, 0), setting="history_column_widths", first=0)
        layout.addWidget(self.table, 1)
        self.page_notice = label("")
        layout.addWidget(self.page_notice)
        row = QHBoxLayout()
        self.xml_btn = button("Открыть XML", self.open)
        self.folder_btn = button("Открыть папку", self.open_folder)
        row.addWidget(self.xml_btn)
        row.addWidget(self.folder_btn)
        row.addStretch()
        layout.addLayout(row)
        self.table.verticalScrollBar().valueChanged.connect(self.near_end)
        on_enter(self.table, self.details)
        self.search.textChanged.connect(self.filters_changed)
        self.table.doubleClicked.connect(self.details)
        self.table.selectionModel().currentChanged.connect(self.update_actions)
        self.refresh()

    def filters_changed(self, *_):
        self.has_more = False
        self.model.update([])
        self.update_actions()
        self.generation += 1
        self.date_range.setVisible(self.period_filter.currentData() == "range")
        if self.task is not None:
            self.task.requestInterruption()
        self.timer.start()

    def reset_filters(self):
        for widget in (self.search, self.period_filter, self.mode_filter):
            with QSignalBlocker(widget):
                if widget is self.search:
                    self.search.clear()
                else:
                    widget.setCurrentIndex(0)
        self.filters_changed()

    def near_end(self, value):
        bar = self.table.verticalScrollBar()
        if self.has_more and self.task is None and value >= bar.maximum() - 3:
            self.load_page()

    def refresh(self):
        self.generation += 1
        self.timer.stop()
        if self.task is not None:
            self.task.requestInterruption()
        else:
            self.load_page(newest=True)

    def load_page(self, newest=False):
        if self.closed or self.task is not None:
            return
        period = self.period_filter.currentData()
        today = date.today()
        first, last = None, None
        if period == "range":
            first, last = self.first_day.date().toPython(), self.last_day.date().toPython()
        elif period:
            first = {"today": today, "week": today - timedelta(days=6), "month": today.replace(day=1)}[period]
            last = today
        self.update_actions()
        self.page_notice.setVisible(not self.model.rows)
        if first and last < first:
            self.page_notice.setText("Начальная дата должна быть раньше конечной или совпадать с ней.")
            return
        self.page_notice.setText("Читаем историю…")
        options = dict(query=self.search.text(), first_day=first, end_day=last + timedelta(days=1) if last else None,
                       mode=self.mode_filter.currentData(), limit=PAGE_SIZE)
        if self.model.rows:
            if newest:
                options["since_rowid"] = self.watermark
            else:
                anchor = self.model.rows[-1][0]
                options["before"] = (anchor["created"], anchor["id"])
        task = self.task = FileTask(lambda cancelled: self.storage.export_page(**options, cancelled=cancelled), self)
        task.prepend = newest and bool(self.model.rows)
        task.generation = self.generation
        task.finished.connect(self.page_loaded)
        task.start()

    def page_loaded(self):
        task = self.task
        if task is None:
            return
        task.deleteLater()
        if task.generation != self.generation:
            self.task = None
            if not self.timer.isActive():
                self.load_page(newest=True)
            return
        if task.error:
            self.task = None
            self.page_notice.show()
            self.has_more = False
            logging.error("Не удалось прочитать историю экспорта", exc_info=task.error)
            self.page_notice.setText("Не удалось прочитать историю экспорта.")
            return
        rows, has_next = task.value
        first_load = not self.model.rows
        items = [
            (row, (export_time(row["created"]), row["protocols"], row["instruments"],
                   len(files) if files is not None else None, EXPORT_MODES.get(row["export_mode"], UNKNOWN_MODE),
                   row["directory"]))
            for row in rows for files in [xml_names(row["files"])]
        ]
        if task.prepend:
            # Несколько выгрузок за секунду могут попасть внутрь уже показанного списка.
            for item in items:
                self.model.insert_export(item, self.has_more)
            if rows:
                self.watermark = rows[-1]["sequence"]
        else:
            self.model.insert(len(self.model.rows), items)
            self.has_more = has_next
            if first_load and rows:
                self.watermark = rows[0]["watermark"]
        if self.model.rows:
            if first_load:
                self.table.selectRow(0)
            self.page_notice.clear()
            self.page_notice.hide()
        else:
            if self.search.text().strip() or any(w.currentIndex() for w in (self.period_filter, self.mode_filter)):
                self.page_notice.setText("По заданным условиям ничего не найдено. Измените поиск или фильтры.")
            else:
                self.page_notice.setText("История пуста. После формирования XML здесь появятся записи о выгрузках.")
        self.update_actions()
        self.task = None
        if task.prepend and has_next:
            self.load_page(newest=True)
        else:
            self.fill_viewport()

    def fill_viewport(self):
        if self.isVisible() and self.has_more and not self.table.verticalScrollBar().maximum():
            self.near_end(0)

    def showEvent(self, event):
        super().showEvent(event)
        QTimer.singleShot(0, self, self.fill_viewport)

    def update_actions(self, *_):
        row = selected(self.table)
        self.folder_btn.setEnabled(bool(row and folder_path(row)))
        self.xml_btn.setEnabled(bool(row and folder_path(row) and xml_names(row["files"])))

    def shutdown(self):
        self.columns.save()
        self.closed = True
        self.timer.stop()
        if self.task is not None:
            task, self.task = self.task, None
            task.requestInterruption()
            task.wait()
            task.deleteLater()

    def details(self, *_):
        if row := selected(self.table):
            details = ExportDetailsPage(self, self.storage, row)
            details.xml_requested.connect(lambda: self.open_row(row))
            self.open_page.emit(details)

    def open(self):
        self.open_row(selected(self.table))

    def open_row(self, row):
        from .dialogs import XmlPage

        if not row or not (folder := folder_path(row)):
            return
        paths = [folder / name for name in xml_names(row["files"]) or []
                 if "\\" not in name and "/" not in name and ":" not in name and "\0" not in name
                 and Path(name).suffix.casefold() == ".xml"]
        if not paths:
            message(self, "Открыть XML", "В истории нет имён XML для этого пакета.", error=True)
            return
        details = self.storage.export_details(row["id"])
        hashes = decode(details["file_hashes"], dict) if details else None
        context = self.storage.export_context(row["id"]) if hashes else {}
        self.open_page.emit(XmlPage(self, paths, self.schema, context, file_hashes=hashes or {}))

    def open_folder(self):
        row = selected(self.table)
        if row and (folder := folder_path(row)):
            try:
                if folder.is_dir() and QDesktopServices.openUrl(QUrl.fromLocalFile(str(folder))):
                    return
            except (OSError, ValueError):
                pass
            message(self, "Открыть папку", "Папка сохранения отсутствует или недоступна.", error=True)


class HistoryWindow(PageStack):
    def __init__(self, storage, schema):
        super().__init__()
        self.history = HistoryPage(self, storage, schema)
        self.add_root(self.history)
        self.setWindowTitle(self.history.windowTitle())
        fit_window(self, 1010, 595)

    def closeEvent(self, event):
        self.history.shutdown()
        super().closeEvent(event)


def package_text(row, instruments):
    files = xml_names(row["files"])
    lines = [
        f"Сформирован {export_time(row['created'])}", f"Пакет {row['id']}",
        EXPORT_MODES.get(row["export_mode"], UNKNOWN_MODE),
        f"Папка сохранения: {display(row['directory'])}", "",
        f"Протоколов: {display(row['protocols'])} · Приборов: {display(row['instruments'])}", "",
        "Сформированные XML", *(files or ["Сведения о файлах отсутствуют."]), "", "Включённые протоколы",
    ]
    names = {reader.VERSION: reader.DISPLAY_NAME for reader in readers.READERS}
    protocols = {}
    for item in instruments:
        source, number = item["source"], item["protocol"]
        if source or number:
            name = item["reader_name"] or names.get(item["reader"])
            details = " · ".join(str(value) for value in (number, name, source) if value)
            protocols[source or number] = details
    lines.extend(protocols.values() or ["Сведения о протоколах отсутствуют."])
    lines.extend(("", "Исключённые протоколы"))
    excluded = decode(row["excluded"], list)
    if excluded:
        for item in excluded:
            if isinstance(item, dict):
                lines.append(" · ".join(str(value) for value in (item.get("protocol"), item.get("source"),
                                                                 item.get("reason")) if value) or "Нет сведений.")
                if isinstance(item.get("instruments"), int):
                    lines.append(f"Количество приборов: {item['instruments']}")
            elif isinstance(item, str):
                lines.append(item)
            else:
                lines.append("Сведения об исключении не удалось прочитать.")
    elif excluded == [] and row["export_mode"]:
        lines.append("Исключений нет.")
    else:
        lines.append("Сведения об исключениях отсутствуют.")
    return "\n".join(lines)


class ExportDetailsPage(Page):
    xml_requested = Signal()

    def __init__(self, parent, storage, summary):
        super().__init__(parent)
        self.setWindowTitle("Подробности выгрузки")
        fit_window(self, 900, 640)
        self.storage = storage
        self.batch_id = summary["id"]
        row = storage.export_details(self.batch_id) or dict(summary, excluded=None)
        row.update(protocols=summary["protocols"], instruments=summary["instruments"])
        instruments = storage.export_instruments(self.batch_id)
        layout = QVBoxLayout(self)
        layout.addWidget(label("Сохранённые сведения на момент формирования XML", "heading"))
        tabs = QTabWidget()
        self.package = QPlainTextEdit(package_text(row, instruments))
        self.package.setReadOnly(True)
        tabs.addTab(self.package, "Пакет")
        split = QSplitter(Qt.Orientation.Vertical)
        self.instruments, model = table(("Протокол", "Заводской №", "Тип СИ", "Дата поверки", "Результат", "XML"),
                                        (160, 116, 102, 109, 106))
        model.update([(item, (item["protocol"], item["serial"], item["type_number"], display_day(item["day"]),
                              OUTCOMES.get(item["outcome"]) if item["outcome"] else None, item["file"]))
                      for item in instruments])
        split.addWidget(self.instruments)
        self.snapshot = QTreeWidget()
        self.snapshot.setHeaderLabels(["Сведения о приборе", "Значение"])
        self.snapshot.setColumnWidth(0, 310)
        self.snapshot.setAlternatingRowColors(True)
        self.snapshot.setWordWrap(True)
        split.addWidget(self.snapshot)
        split.setStretchFactor(1, 1)
        split.setSizes([220, 320])
        tabs.addTab(split, "Приборы")
        layout.addWidget(tabs, 1)
        actions = QHBoxLayout()
        open_xml = button("Открыть XML", self.xml_requested.emit)
        open_xml.setEnabled(bool(folder_path(summary) and xml_names(summary["files"])))
        actions.addWidget(open_xml)
        actions.addStretch()
        actions.addWidget(button("Назад", self.back.emit))
        layout.addLayout(actions)
        self.instruments.selectionModel().currentChanged.connect(self.show_instrument)
        if instruments:
            self.instruments.selectRow(0)
        else:
            self.show_instrument()

    def show_instrument(self, *_):
        self.snapshot.clear()
        item = selected(self.instruments)
        data = self.storage.export_instrument(self.batch_id, item["identity"]) if item else None
        if not data:
            QTreeWidgetItem(self.snapshot, ["Сохранённые сведения о приборе недоступны."])
            return
        serial = data.get("serial")
        if isinstance(serial, dict):
            self.add_values(self.snapshot, (("Заводской номер", serial.get("serial")),
                                            ("Заводской номер из Excel", serial.get("raw"))))
        self.add_values(self.snapshot, (("Результат поверки", OUTCOMES.get(item["outcome"]) if item["outcome"] else None),))
        fields = data.get("fields")
        if isinstance(fields, dict):
            for key, title in SNAPSHOT_FIELDS.items():
                datum = fields.get(key)
                if not isinstance(datum, dict):
                    continue
                value = datum.get("value")
                if key == "verification_type":
                    value = {"1": "Первичная", "2": "Периодическая"}.get(str(value), value)
                if key in {"verification_date", "valid_date"}:
                    value = display_day(value)
                self.add_values(self.snapshot, ((title, value),))
        if (equipment := data.get("equipment")) and isinstance(equipment, list):
            group = QTreeWidgetItem(self.snapshot, ["Средства поверки"])
            for entry in equipment:
                if isinstance(entry, dict):
                    title = str(entry.get("name") or entry.get("description") or "Средство поверки")
                    caption = CATEGORIES.get(str(entry.get("category")), "")
                    node = QTreeWidgetItem(group, [title, caption])
                    self.add_values(node, ((title, entry.get(key)) for key, title in EQUIPMENT_FIELDS.items()))
            group.setExpanded(True)
        else:
            QTreeWidgetItem(self.snapshot, ["Средства поверки", "Сведения отсутствуют."])

    @staticmethod
    def add_values(parent, pairs):
        for title, value in pairs:
            if isinstance(value, (str, int, bool)) and value != "":
                node = QTreeWidgetItem(parent, [title, display(value)])
                node.setToolTip(1, display(value))
