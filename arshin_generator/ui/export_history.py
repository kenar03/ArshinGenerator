from datetime import date, timedelta
import logging
from pathlib import Path
import sqlite3

from PySide6.QtCore import QDate, QSignalBlocker, QTimer, Qt, QUrl
from PySide6.QtGui import QDesktopServices
from PySide6.QtWidgets import (
    QComboBox, QDateEdit, QDialog, QFileDialog, QHBoxLayout, QLineEdit, QPlainTextEdit, QSplitter,
    QTabWidget, QTreeWidget, QTreeWidgetItem, QVBoxLayout, QWidget,
)

from .. import readers
from ..domain import OUTCOMES
from ..registry import CATEGORIES, iso_date
from ..storage import EXPORT_MODES, PORTAL_STATES, decode
from ..validation import LABELS
from .common import Form, apply_dialog_icon, button, display, export_time, fit_window, label, message, selected, table
from .file_tasks import FileTask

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


class HistoryDialog(QDialog):
    def __init__(self, parent, storage, schema):
        super().__init__(parent)
        apply_dialog_icon(self)
        self.setWindowTitle("История экспорта")
        fit_window(self, 1010, 595)
        self.storage, self.schema = storage, schema
        self.offset = 0
        self.generation = 0
        self.task = None
        self.timer = QTimer(self, singleShot=True, interval=220)
        self.timer.timeout.connect(self.load_page)

        layout = QVBoxLayout(self)
        layout.setContentsMargins(18, 16, 18, 16)
        layout.addWidget(label("История экспорта", "heading"))
        self.search = QLineEdit()
        self.search.setAccessibleName("Поиск по истории экспорта")
        self.search.setPlaceholderText("Номер протокола, заводской номер, тип СИ, имя файла или номер пакета…")
        self.search.setClearButtonEnabled(True)
        layout.addWidget(self.search)

        filters = QHBoxLayout()
        self.period_filter = combo("Период", (("", "Весь период"), ("today", "Сегодня"), ("week", "Последние 7 дней"),
                                              ("month", "Текущий месяц"), ("range", "Указать даты")))
        self.status_filter = combo("Статус пакета", (("", "Все статусы"), *((s, s) for s in PORTAL_STATES)))
        self.mode_filter = combo("Режим выгрузки", ((None, "Все режимы"), *EXPORT_MODES.items(), ("", UNKNOWN_MODE)))
        for widget in (self.period_filter, self.status_filter, self.mode_filter):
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
            ("Дата и время", "Протоколов", "Приборов", "XML", "Режим", "Статус", "Папка сохранения"),
            (147, 91, 79, 51, 128, 162),
        )
        layout.addWidget(self.table, 1)
        navigation = QHBoxLayout()
        self.page_notice = label("")
        navigation.addWidget(self.page_notice, 1)
        self.previous_btn = button("Назад", lambda: self.turn_page(-PAGE_SIZE))
        self.next_btn = button("Далее", lambda: self.turn_page(PAGE_SIZE))
        navigation.addWidget(self.previous_btn)
        navigation.addWidget(self.next_btn)
        layout.addLayout(navigation)
        layout.addWidget(label("Статусы загрузки и публикации подтверждаются вручную по сведениям из личного кабинета."))

        row = QHBoxLayout()
        self.details_btn = button("Подробности", self.details, primary=True)
        self.xml_btn = button("Открыть XML", self.open)
        self.folder_btn = button("Открыть папку", self.open_folder)
        self.status_btn = button("Подтвердить статус в кабинете", self.status)
        for widget in (self.details_btn, self.xml_btn, self.folder_btn, self.status_btn):
            row.addWidget(widget)
        row.addStretch()
        row.addWidget(button("Резервная копия базы", self.backup))
        row.addWidget(button("Закрыть", self.accept))
        layout.addLayout(row)
        self.search.textChanged.connect(self.filters_changed)
        self.table.doubleClicked.connect(self.details)
        self.table.selectionModel().currentChanged.connect(self.update_actions)
        self.refresh()

    def filters_changed(self, *_):
        self.offset = 0
        self.generation += 1
        self.date_range.setVisible(self.period_filter.currentData() == "range")
        if self.task is not None:
            self.task.requestInterruption()
        self.timer.start()

    def reset_filters(self):
        for widget in (self.search, self.period_filter, self.status_filter, self.mode_filter):
            with QSignalBlocker(widget):
                if widget is self.search:
                    self.search.clear()
                else:
                    widget.setCurrentIndex(0)
        self.filters_changed()

    def turn_page(self, step):
        self.offset = max(0, self.offset + step)
        self.refresh()

    def refresh(self):
        self.generation += 1
        self.timer.stop()
        self.load_page()

    def load_page(self):
        if self.task is not None:
            self.task.requestInterruption()
            return
        period = self.period_filter.currentData()
        today = date.today()
        first, last = None, None
        if period == "range":
            first, last = self.first_day.date().toPython(), self.last_day.date().toPython()
        elif period:
            first = {"today": today, "week": today - timedelta(days=6), "month": today.replace(day=1)}[period]
            last = today
        self.previous_btn.setEnabled(False)
        self.next_btn.setEnabled(False)
        self.model.update([])
        self.update_actions()
        if first and last < first:
            self.page_notice.setText("Начальная дата должна быть раньше конечной или совпадать с ней.")
            return
        self.page_notice.setText("Читаем историю…")
        options = dict(query=self.search.text(), first_day=first, end_day=last + timedelta(days=1) if last else None,
                       status=self.status_filter.currentData(), mode=self.mode_filter.currentData(), offset=self.offset,
                       limit=PAGE_SIZE)
        task = self.task = FileTask(lambda cancelled: self.storage.export_page(**options, cancelled=cancelled), self)
        task.generation = self.generation
        task.finished.connect(self.page_loaded)
        task.start()

    def page_loaded(self):
        task, self.task = self.task, None
        if task is None:
            return
        task.deleteLater()
        if task.generation != self.generation:
            if not self.timer.isActive():
                self.load_page()
            return
        if task.error:
            logging.error("Не удалось прочитать историю экспорта", exc_info=task.error)
            self.page_notice.setText("Не удалось прочитать историю экспорта.")
            return
        rows, has_next = task.value
        if not rows and self.offset:
            self.turn_page(-PAGE_SIZE)
            return
        self.model.update([
            (row, (export_time(row["created"]), row["protocols"], row["instruments"], len(files) if files is not None else None,
                   EXPORT_MODES.get(row["export_mode"], UNKNOWN_MODE), row["status"], row["directory"]))
            for row in rows for files in [xml_names(row["files"])]
        ])
        self.previous_btn.setEnabled(bool(self.offset))
        self.next_btn.setEnabled(has_next)
        if rows:
            self.table.selectRow(0)
            self.page_notice.setText(f"Пакеты {self.offset + 1}–{self.offset + len(rows)}")
        else:
            self.page_notice.setText("Подходящих выгрузок нет." if self.search.text().strip() or
                                     any(w.currentIndex() for w in (self.period_filter, self.status_filter, self.mode_filter))
                                     else "В этой базе пока нет выгрузок.")
        self.update_actions()

    def update_actions(self, *_):
        row = selected(self.table)
        self.details_btn.setEnabled(row is not None)
        self.status_btn.setEnabled(row is not None)
        self.folder_btn.setEnabled(bool(row and folder_path(row)))
        self.xml_btn.setEnabled(bool(row and folder_path(row) and xml_names(row["files"])))

    def done(self, result):
        self.timer.stop()
        if self.task is not None:
            task, self.task = self.task, None
            task.requestInterruption()
            task.wait()
            task.deleteLater()
        super().done(result)

    def details(self, *_):
        if row := selected(self.table):
            dialog = ExportDetailsDialog(self, self.storage, row)
            dialog.exec()
            dialog.deleteLater()

    def open(self, *_):
        from .dialogs import XmlDialog

        row = selected(self.table)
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
        dialog = XmlDialog(self, paths, self.schema, context, file_hashes=hashes or {})
        dialog.exec()
        dialog.deleteLater()

    def open_folder(self):
        row = selected(self.table)
        if row and (folder := folder_path(row)):
            try:
                if folder.is_dir() and QDesktopServices.openUrl(QUrl.fromLocalFile(str(folder))):
                    return
            except (OSError, ValueError):
                pass
            message(self, "Открыть папку", "Папка сохранения отсутствует или недоступна.", error=True)

    def status(self):
        row = selected(self.table)
        if not row:
            return
        form = Form(self, "Статус пакета", "Укажите фактический статус из личного кабинета.",
                    size=(540, 300), save="Подтвердить")
        form.field("status", "Статус", value=row["status"], choices=[(state, state) for state in PORTAL_STATES])
        form.field("evidence", "Ссылка или номер заявки")
        form.field("confirmer", "Сотрудник", value=self.storage.setting("confirmer"))

        def validate(values):
            if not values["evidence"] or not values["confirmer"]:
                raise ValueError("Укажите подтверждение из личного кабинета и имя сотрудника.")

        form.validate = validate
        if form.exec():
            values = form.values()
            try:
                self.storage.change_status(row["id"], values["status"], values["evidence"], values["confirmer"])
            except (ValueError, sqlite3.Error) as exc:
                message(self, "Статус пакета", str(exc), error=True)
            else:
                self.refresh()
        form.deleteLater()

    def backup(self):
        path, _ = QFileDialog.getSaveFileName(self, "Сохранить резервную копию", "arshin-backup.sqlite3",
                                              "Резервная копия SQLite (*.sqlite3)")
        if path:
            try:
                self.storage.backup(Path(path))
            except (ValueError, OSError, sqlite3.Error) as exc:
                message(self, "Резервная копия", str(exc), error=True)
            else:
                message(self, "Резервная копия", "Резервная копия создана.")


def package_text(row, instruments):
    files = xml_names(row["files"])
    lines = [
        f"Сформирован {export_time(row['created'])}", f"Пакет {row['id']}",
        EXPORT_MODES.get(row["export_mode"], UNKNOWN_MODE), f"Статус: {display(row['status'])}",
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


class ExportDetailsDialog(QDialog):
    def __init__(self, parent, storage, summary):
        super().__init__(parent)
        apply_dialog_icon(self)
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
        layout.addWidget(button("Закрыть", self.accept), alignment=Qt.AlignmentFlag.AlignRight)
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
