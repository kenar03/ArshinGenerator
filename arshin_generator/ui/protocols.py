import re
import sqlite3
from getpass import getuser

from PySide6.QtCore import Qt, QTimer, QUrl
from PySide6.QtGui import QDesktopServices
from PySide6.QtWidgets import (
    QComboBox, QFormLayout, QFrame, QHBoxLayout, QHeaderView, QLineEdit, QScrollArea, QSizePolicy,
    QSizePolicy, QStyle, QStyleOptionToolButton, QStylePainter, QToolButton, QVBoxLayout, QWidget,
)
from shiboken6 import isValid

from ..arshin import result_values
from ..confirmations import YEAR_SCOPE, individual_key, manufacture_year, protocol_key
from ..domain import READY, RECHECK, UNVERIFIED
from ..registry import CATEGORIES, iso_date
from ..source_files import SOURCE_MESSAGES, observe, source_issue
from .common import button, display, fit_window, label, message, table
from .dialogs import TAGS, field_text
from .file_tasks import FileTask
from .pages import Page
from .style import BORDER, FOCUS, HOVER, SELECTION

SERIES_NUMBER = re.compile(r"([0-9]+)([A-Za-zА-Яа-яЁё][A-Za-zА-Яа-яЁё0-9]*)?")
SERIAL_PREVIEW_COUNT = 3


class SectionHeader(QToolButton):
    def __init__(self, title):
        super().__init__()
        self.setObjectName("protocolSectionHeader")
        self.setText(title)
        self.setCheckable(True)
        self.setSizePolicy(QSizePolicy.Policy.Expanding, QSizePolicy.Policy.Fixed)
        self.setToolButtonStyle(Qt.ToolButtonStyle.ToolButtonTextBesideIcon)
        self.setStyleSheet(f"""
            QToolButton#protocolSectionHeader {{
                background: transparent; border: 0; border-top: 1px solid {BORDER};
                border-radius: 0; padding: 2px 6px; min-height: 0;
            }}
            QToolButton#protocolSectionHeader:hover {{ background: {HOVER}; }}
            QToolButton#protocolSectionHeader:pressed {{ background: {SELECTION}; }}
            QToolButton#protocolSectionHeader:focus {{ border-top-color: {FOCUS}; }}
        """)

    def paintEvent(self, event):
        option = QStyleOptionToolButton()
        self.initStyleOption(option)
        background = QStyleOptionToolButton(option)
        background.text = ""
        background.features &= ~QStyleOptionToolButton.ToolButtonFeature.Arrow
        painter = QStylePainter(self)
        painter.drawComplexControl(QStyle.ComplexControl.CC_ToolButton, background)
        # Стандартная подпись со стрелкой центрируется внутри выделенной ей области.
        option.rect.setWidth(min(option.rect.width(), self.sizeHint().width()))
        painter.drawControl(QStyle.ControlElement.CE_ToolButtonLabel, option)


def display_day(value):
    day = iso_date(value)
    return day.strftime("%d.%m.%Y") if day else value


def examples(serials, limit=4):
    names = ", ".join(serial for serial in serials[:limit] if serial)
    rest = len(serials) - limit
    return names + (f" и ещё {rest}" if rest > 0 else "") if names else ""


def serial_text(instrument):
    return instrument.serial or (instrument.raw if instrument.elements else "")


def instrument_status(record):
    instrument = record.instrument
    if instrument.problem_kind == "conclusion":
        return "Проверьте заключение"
    if instrument.outcome == "pass":
        return TAGS["applicable"]
    if instrument.outcome == "fail":
        return TAGS["inapplicable"]
    if instrument.problem_kind == "invalid" or instrument.problem and not instrument.problem_kind:
        return "Некорректные результаты измерений"
    if instrument.problem_kind == "incomplete" or record.incomplete_measurements and instrument.elements:
        return "Не завершены измерения"
    return "Сведения ещё не прочитаны"


def serial_summary(serials):
    if len(serials) <= SERIAL_PREVIEW_COUNT:
        return ", ".join(serials)
    matches = [SERIES_NUMBER.fullmatch(number) for number in serials]
    first = matches[0]
    if first:
        digits, suffix = first.groups()
        start = int(digits)
        if all(match and len(match[1]) == len(digits) and match[2] == suffix and int(match[1]) == start + index
               for index, match in enumerate(matches)):
            count = len(serials)
            form = "приборов"
            if not 11 <= count % 100 <= 14:
                form = {1: "прибор", 2: "прибора", 3: "прибора", 4: "прибора"}.get(count % 10, form)
            return f"{serials[0]}–{serials[-1]} ({count} {form})"
    return examples(serials, SERIAL_PREVIEW_COUNT)


def section_label(text):
    widget = label(text)
    widget.setStyleSheet("font-weight: 600;")
    return widget


def show_fields(box, rows):
    rows = [(title, value) for title, value in rows if value not in (None, "")]
    if not rows:
        return
    details = QFormLayout()
    details.setHorizontalSpacing(14)
    details.setVerticalSpacing(3)
    details.setRowWrapPolicy(QFormLayout.RowWrapPolicy.WrapLongRows)
    details.setFieldGrowthPolicy(QFormLayout.FieldGrowthPolicy.AllNonFixedFieldsGrow)
    for title, value in rows:
        caption = label(title)
        caption.setWordWrap(False)
        widget = label(display(value))
        widget.setSizePolicy(QSizePolicy.Policy.Ignored, QSizePolicy.Policy.Preferred)
        widget.setTextInteractionFlags(Qt.TextInteractionFlag.TextSelectableByMouse)
        details.addRow(caption, widget)
    box.addLayout(details)


def compact_table(box, headers, rows):
    view, model = table(headers, ())
    view.setHorizontalScrollBarPolicy(Qt.ScrollBarPolicy.ScrollBarAlwaysOff)
    view.setVerticalScrollBarPolicy(Qt.ScrollBarPolicy.ScrollBarAlwaysOff)
    view.setWordWrap(True)
    header = view.horizontalHeader()
    header.setObjectName("previewHeader")
    header.setDefaultAlignment(Qt.AlignmentFlag.AlignLeft | Qt.AlignmentFlag.AlignVCenter)
    header.setStretchLastSection(False)
    header.setSectionResizeMode(QHeaderView.ResizeMode.Fixed)
    view.verticalHeader().setMinimumSectionSize(view.fontMetrics().height() + 10)

    def adjust_table():
        if not isValid(view) or not isValid(header):
            return
        minimums = [header.sectionSizeHint(column) for column in range(len(headers))]
        share, extra = divmod(max(0, view.viewport().width() - sum(minimums)), len(headers))
        for column, width in enumerate(minimums):
            view.setColumnWidth(column, width + share + (column < extra))
        view.resizeRowsToContents()
        view.setFixedHeight(header.sizeHint().height() + view.verticalHeader().length() + 2 * view.frameWidth())

    timer = QTimer(view)
    timer.setSingleShot(True)
    timer.timeout.connect(adjust_table)
    header.geometriesChanged.connect(timer.start)
    model.modelReset.connect(adjust_table)
    model.update(rows)
    box.addWidget(view)
    return model


class ProtocolPage(Page):
    def __init__(self, window, protocol=None):
        super().__init__(window)
        self.window = window
        self.workspace = window.workspace
        self.open_task = None
        self.setWindowTitle("Сведения о поверке")
        self.setMinimumWidth(min(510, self.screen().availableGeometry().width() - 24))
        fit_window(self, 835, 600)
        self.protocol = None
        self.expanded_sections = {}
        self.serial_toggle = None
        self.year_selector = self.year_input = None
        layout = QVBoxLayout(self)
        layout.setContentsMargins(18, 12, 18, 12)
        self.selector = QComboBox()
        self.selector.setSizeAdjustPolicy(QComboBox.SizeAdjustPolicy.AdjustToMinimumContentsLengthWithIcon)
        for item in self.workspace.protocols:
            self.selector.addItem(item.number or item.path.name, item.path)
        if protocol is not None:
            self.selector.setCurrentIndex(next(i for i, item in enumerate(self.workspace.protocols) if item is protocol))
        layout.addWidget(self.selector)
        self.selector.setVisible(len(self.workspace.protocols) > 1)
        self.scroll = QScrollArea()
        self.scroll.setWidgetResizable(True)
        self.scroll.setFrameShape(QFrame.Shape.NoFrame)
        self.scroll.setHorizontalScrollBarPolicy(Qt.ScrollBarPolicy.ScrollBarAlwaysOff)
        layout.addWidget(self.scroll, 1)
        row = QHBoxLayout()
        row.addStretch()
        self.open_excel_btn = button("Открыть в Excel", self.open_excel)
        row.addWidget(self.open_excel_btn)
        row.addWidget(button("Назад", self.go_back))
        layout.addLayout(row)
        self.selector.currentIndexChanged.connect(self.refresh)
        window.checked.connect(self.refresh)
        self.refresh()

    def open_excel(self):
        if self.protocol is None or self.window.busy:
            return
        protocol = self.protocol
        self.open_task = self.window.source_open_task = FileTask(lambda _: (protocol, observe(protocol.path)), self)
        self.open_excel_btn.setEnabled(False)
        self.window.render(clear_notice=False)
        self.open_task.finished.connect(self.excel_source_checked)
        self.open_task.start()

    def excel_source_checked(self):
        task, self.open_task = self.open_task, None
        self.window.source_open_task = None
        task.deleteLater()
        self.window.render(clear_notice=False)
        self.window.schedule_expiry()
        self.open_excel_btn.setEnabled(self.protocol is not None)
        if task.value is not None:
            protocol, stamp = task.value
            path = protocol.path
            if issue := source_issue(protocol.source_stamp, stamp, self.workspace.file_issues.get(path)):
                self.window.mark_sources({path: issue}, workspace=self.workspace)
            if stamp is not None and QDesktopServices.openUrl(QUrl.fromLocalFile(str(path))):
                return
        message(self, "Исходный протокол", "Не удалось открыть исходный протокол. Проверьте, существует ли файл.",
                error=True)

    def go_back(self):
        if self.open_task is None:
            self.back.emit()

    def refresh(self):
        path = self.selector.currentData()
        protocol = next((p for p in self.workspace.protocols if p.path == path), None)
        same = self.protocol is protocol
        same_path = protocol is not None and self.protocol is not None and self.protocol.path == protocol.path
        expanded = same_path and self.serial_toggle is not None and self.serial_toggle.isChecked()
        target = self.year_selector.currentData() if same_path and self.year_selector else None
        draft = self.year_input.text() if same and self.year_input and self.year_input.isModified() else None
        scroll_position = self.scroll.verticalScrollBar().value() if same_path else 0
        self.protocol = protocol
        self.open_excel_btn.setEnabled(protocol is not None and self.open_task is None)
        self.serial_toggle = None
        self.year_selector = self.year_input = None
        self.records = self.workspace.group.get(id(protocol), [])
        self.equipment_models = {}
        self.instrument_model = None
        page = QWidget()
        box = QVBoxLayout(page)
        box.setContentsMargins(6, 6, 10, 8)
        box.setSpacing(8)
        if protocol:
            self.selector.setItemText(self.selector.currentIndex(), protocol.number or protocol.path.name)
            heading = f"Протокол {protocol.number or protocol.path.name}"
            if protocol.reader_name:
                heading += f" · {protocol.reader_name}"
            box.addWidget(section_label(heading))
            state = self.window.state(protocol, workspace=self.workspace)
            if file_issue := self.workspace.file_issues.get(protocol.path):
                box.addWidget(label(SOURCE_MESSAGES[file_issue]))
                if not protocol.error:
                    box.addWidget(label("Ниже показаны данные предыдущего чтения файла."))
            elif protocol.restore_pending:
                box.addWidget(label(state))
                box.addWidget(label("Показаны предварительные сведения из сохранённой сессии."))
            elif self.window.workspace is self.workspace and self.window.busy:
                box.addWidget(label("Проверяем сведения…"))
            elif state == READY:
                box.addWidget(label("Готов к выгрузке"))
            elif state in (RECHECK, UNVERIFIED):
                box.addWidget(label(state))
                box.addWidget(label("Проверьте связь с ФИФ ОЕИ и нажмите «Перепроверить»." if state == UNVERIFIED
                                    else "Сведения ФИФ ОЕИ будут проверены перед выгрузкой."))
            else:
                box.addWidget(label(state))
            self.show_issues(box, protocol)
            if not protocol.error and not protocol.restore_pending:
                values = [result_values(record) for record in self.records]
                self.show_instruments(box, protocol, values, expanded, target, draft)
                if values:
                    self.show_verification(box, values)
                self.show_equipment(box, protocol)
                if values:
                    self.show_other(box, values[0])
        box.addStretch()
        old = self.scroll.takeWidget()
        self.scroll.setWidget(page)
        if old:
            old.deleteLater()
        if scroll_position:
            QTimer.singleShot(0, page, lambda: self.scroll.verticalScrollBar().setValue(scroll_position))

    def show_instruments(self, box, protocol, values, expanded, target, draft):
        box.addWidget(section_label("Сведения о СИ"))
        first = values[0] if values else {}
        number = first.get("mitypeNumber")
        if not values and "type_number" in protocol.fields:
            number = protocol.fields["type_number"].value
        if number and (official := self.workspace.type_lookups.get(number)) and official.title:
            number = f"{number} · {official.title}"
        show_fields(box, ((TAGS["mitypeNumber"], number), (TAGS["modification"], first.get("modification"))))

        passed = sum("signPass" in value for value in values)
        failed = sum("reasons" in value for value in values)
        total = max(protocol.declared or 0, len(self.records))
        problems = total - len(self.records) + sum(bool(r.data_issues or r.registry_issues) for r in self.records)
        totals = f"Приборов: {total} · Пригодны: {passed} · Непригодны: {failed}"
        if problems:
            totals += f" · Проблемных: {problems}"
        box.addWidget(section_label(totals))
        if not values:
            return

        sticker_column = len(values) > 1 and any("stickerNum" in value for value in values)
        headers = (TAGS["manufactureNum"], TAGS["manufactureYear"], "Результат поверки")
        if sticker_column:
            headers += (TAGS["stickerNum"],)
        rows = []
        for record, value in zip(self.records, values):
            outcome = instrument_status(record)
            row = (value["manufactureNum"], value.get("manufactureYear"), outcome)
            if sticker_column:
                row += (value.get("stickerNum"),)
            rows.append((record, row))

        if len(rows) > SERIAL_PREVIEW_COUNT:
            row = QHBoxLayout()
            row.addWidget(label(serial_summary([value["manufactureNum"] for value in values])), 1)
            toggle = button("Показать все")
            toggle.setStyleSheet("padding: 2px 8px;")
            toggle.setCheckable(True)
            toggle.setChecked(expanded)
            if expanded:
                toggle.setText("Свернуть")
            row.addWidget(toggle, alignment=Qt.AlignmentFlag.AlignTop)
            box.addLayout(row)
            self.serial_toggle = toggle

        model = compact_table(box, headers, rows if expanded else rows[:SERIAL_PREVIEW_COUNT])
        self.instrument_model = model
        if self.serial_toggle:
            def show_all(visible):
                model.update(rows if visible else rows[:SERIAL_PREVIEW_COUNT])
                toggle.setText("Свернуть" if visible else "Показать все")

            toggle.toggled.connect(show_all)
        self.show_year_editor(box, protocol, target, draft)

    def section(self, parent, title, key):
        state_key = self.protocol.path, key
        header = SectionHeader(title)
        parent.addWidget(header)
        body = QWidget()
        box = QVBoxLayout(body)
        box.setContentsMargins(0, 0, 0, 0)
        parent.addWidget(body)

        def display(expanded):
            self.expanded_sections[state_key] = expanded
            header.setArrowType(Qt.ArrowType.DownArrow if expanded else Qt.ArrowType.RightArrow)
            body.setVisible(expanded)

        expanded = self.expanded_sections.get(state_key, True)
        header.setChecked(expanded)
        display(expanded)
        header.toggled.connect(display)
        return box

    def show_verification(self, box, values):
        box = self.section(box, "Сведения о поверке", "verification")
        fields = values[0]
        show_fields(box, ((TAGS[tag], display_day(fields[tag]) if tag == "vrfDate" else field_text(tag, fields[tag]))
                          for tag in ("signCipher", "miOwner", "vrfDate", "docTitle", "type", "calibration", "metrologist")
                          if tag in fields))

        if applicable := next((value for value in values if "signPass" in value), None):
            box.addWidget(section_label(TAGS["applicable"]))
            show_fields(box, ((TAGS["validDate"], display_day(applicable.get("validDate"))),
                              (TAGS["stickerNum"], applicable.get("stickerNum") if len(values) == 1 else None),
                              (TAGS["signPass"], applicable.get("signPass")), (TAGS["signMi"], applicable.get("signMi"))))
        if inapplicable := [value for value in values if "reasons" in value]:
            box.addWidget(section_label(TAGS["inapplicable"]))
            show_fields(box, ((TAGS["reasons"], value["reasons"]) for value in inapplicable))

    def show_equipment(self, box, protocol):
        if not protocol.equipment:
            return
        assessment = self.workspace.registry_assessments[id(protocol)]
        resolutions = assessment.resolutions
        checked = sum(bool(resolutions.get(item)) for item in protocol.equipment)
        box = self.section(box, f"Средства поверки: проверено {checked} из {len(protocol.equipment)}", "equipment")
        grouped = {}
        for item in protocol.equipment:
            if entries := resolutions.get(item):
                for entry in entries:
                    number = entry.type_number if entry.category == "mis" else entry.identifier
                    inventory = entry.registry_serial if entry.category == "mis" and entry.identity_kind == "inventoryNum" else ""
                    row = (item.name or entry.name, "" if inventory else entry.registry_serial, number, inventory, "Проверено")
                    grouped.setdefault(entry.category, []).append((entry, row))
            else:
                status = assessment.equipment_states[item]
                number = item.registration if item.category == "mieta" else item.type_number
                row = (item.name or item.description, item.serial, number, "", status)
                grouped.setdefault(item.category, []).append((item, row))
        for category in ("npe", "uve", "mieta", "mis", ""):
            if not (rows := grouped.get(category)):
                continue
            box.addWidget(section_label(CATEGORIES.get(category, "Категория не подтверждена")))
            number_label = {"mieta": "№ СИ по перечню", "mis": "Регистрационный\n№ типа СИ"}.get(category, "Номер эталона")
            headers = ("Наименование", "Заводской\nномер", number_label)
            if any(row[3] for _, row in rows):
                headers += ("Буквенно-\nцифровое\nобозначение",)
            else:
                rows = [(item, row[:3] + row[4:]) for item, row in rows]
            self.equipment_models[category] = compact_table(box, headers + ("Состояние",), rows)

    def show_other(self, box, values):
        condition_tags = ("temperature", "pressure", "hymidity", "other")
        other_tags = ("structure", "characteristics", "additional_info")
        has_conditions = any(values.get(tag) for tag in condition_tags)
        if not has_conditions and not any(tag in values for tag in other_tags):
            return
        if has_conditions:
            conditions = self.section(box, TAGS["conditions"], "conditions")
            show_fields(conditions, ((TAGS[tag], values.get(tag)) for tag in condition_tags))
        if not any(tag in values for tag in other_tags):
            return
        box = self.section(box, "Прочие сведения", "other")
        show_fields(box, ((TAGS["structure"], values.get("structure")),
                          (TAGS["brief_procedure"], True if "characteristics" in values else None),
                          (TAGS["characteristics"], values.get("characteristics")),
                          (TAGS["additional_info"], values.get("additional_info"))))

    def show_year_editor(self, box, protocol, target, draft):
        if protocol.path in self.workspace.file_issues or not self.records or not protocol.number or not all(
            protocol.fields.get(key) and protocol.fields[key].value for key in ("verification_date", "type_number")
        ):
            return
        row = QHBoxLayout()
        self.year_selector = QComboBox()
        self.year_selector.setAccessibleName("К какому прибору относится год выпуска")
        self.year_selector.setSizeAdjustPolicy(QComboBox.SizeAdjustPolicy.AdjustToMinimumContentsLengthWithIcon)
        self.year_selector.addItem("Вся партия", None)
        instruments = {r.instrument.serial: r.instrument for r in self.records if r.instrument.serial}
        for serial in instruments:
            self.year_selector.addItem(f"№ {serial}", serial)
        overrides = sum((YEAR_SCOPE, individual_key(protocol, serial)) in self.window.confirmations
                        for serial in instruments)
        self.year_selector.setCurrentIndex(max(0, self.year_selector.findData(target)))
        self.year_input = QLineEdit()
        self.year_input.setAccessibleName("Год выпуска")
        self.year_input.setPlaceholderText("ГГГГ")
        self.year_input.setMaxLength(32)
        self.year_input.setMaximumWidth(105)
        year_source = label("")
        year_save = button("Сохранить год")
        year_save.setAutoDefault(False)
        row.addWidget(self.year_selector, 1)
        row.addWidget(self.year_input)
        row.addWidget(year_save)
        box.addLayout(row)
        box.addWidget(year_source)

        def show_value():
            instrument = instruments.get(self.year_selector.currentData())
            year = manufacture_year(protocol, self.window.confirmations, instrument)
            self.year_input.setText(str(year.value) if year.value is not None else "")
            description = ("Предполагаемый год — год поверки." if year.source.startswith("Предполагаемый") else
                           year.source + "." if year.source else "Год не указан. Его можно оставить пустым.")
            if instrument is None and overrides:
                description += f" Индивидуальный ввод: {overrides} СИ."
            year_source.setText(description)

        def save_value():
            instrument = instruments.get(self.year_selector.currentData())
            subject = individual_key(protocol, instrument.serial) if instrument else protocol_key(protocol)
            try:
                self.window.storage.save_confirmation(YEAR_SCOPE, subject, {"manufacture_year": self.year_input.text().strip()},
                                                      "Ручной ввод года изготовления", getuser())
            except sqlite3.Error:
                year_source.setText("Не удалось сохранить год. Проверьте доступ к папке данных.")
                return
            self.year_input.setModified(False)
            if self.window.workspace is self.workspace:
                self.window.recheck()
            else:
                self.window.refresh_workspace(self.workspace)
                self.refresh()

        self.year_selector.currentIndexChanged.connect(show_value)
        year_save.clicked.connect(save_value)
        show_value()
        if draft is not None:
            self.year_input.setText(draft)
            self.year_input.setModified(True)

    def show_issues(self, box, protocol):
        issues = dict.fromkeys(issue for record in self.records for issue in record.shared_issues)
        group = {}
        for record in self.records:
            for issue in record.issues:
                if issue in issues:
                    continue
                title, _, hint = issue.partition(" Проверьте ")
                affected, hints = group.setdefault(title, ({}, set()))
                affected[id(record.instrument)] = serial_text(record.instrument)
                hints.add(hint)
        for title, (affected, hints) in group.items():
            names = examples(list(dict.fromkeys(filter(None, affected.values()))))
            detail = f" ({names})" if names else ""
            summary = f"{title.rstrip('.')}: {len(affected)} СИ{detail}."
            if len(hints) == 1 and (hint := next(iter(hints))):
                summary += f" Проверьте {hint}"
            elif any(hints):
                summary += " Проверьте данные этих приборов в Excel."
            issues[summary] = None
        if not self.records:
            issues.update(dict.fromkeys(self.workspace.source_issues.get(id(protocol), ())))
        box.addWidget(section_label("Проверка протокола Excel"))
        box.addWidget(label("\n".join(f"• {issue}" for issue in issues) or "Ошибок в протоколе Excel не обнаружено."))
        if protocol.notices:
            box.addWidget(label("\n".join(dict.fromkeys(protocol.notices))))
        assessment = self.workspace.registry_assessments[id(protocol)]
        registry = dict.fromkeys((*assessment.issues, *assessment.notices))
        registry.pop("Средства поверки не проверены: в протоколе нет перечня.", None)
        status = "Проверка ФИФ ОЕИ не завершена." if assessment.pending else "Сведения ФИФ ОЕИ подтверждены."
        box.addWidget(section_label("Проверка ФИФ ОЕИ"))
        box.addWidget(label("\n".join(f"• {issue}" for issue in registry) or status))
