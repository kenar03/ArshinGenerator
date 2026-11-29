from getpass import getuser
from pathlib import Path

from PySide6.QtWidgets import (
    QFileDialog, QFrame, QHBoxLayout, QLineEdit, QRadioButton, QScrollArea, QVBoxLayout, QWidget,
)

from ..laboratory import DEFAULT_FIELDS, LABORATORY_DEFAULTS, validate_defaults
from .common import Fields, button, label, message


class SettingsPage(QWidget):
    def __init__(self, parent, storage):
        super().__init__(parent)
        self.window = parent
        self.storage = storage
        self.laboratory = storage.laboratory()
        self.xml_output = storage.xml_output()
        self.editor = Fields()
        outer = QVBoxLayout(self)
        outer.setContentsMargins(0, 0, 0, 0)
        self.editor.form.setVerticalSpacing(16)
        scroll = QScrollArea()
        scroll.setObjectName("settingsScroll")
        scroll.setFrameShape(QFrame.Shape.NoFrame)
        scroll.setWidgetResizable(True)
        scroll.setWidget(self.editor)
        outer.addWidget(scroll, 1)
        actions = QHBoxLayout()
        actions.addStretch()
        actions.addWidget(button("Отмена", parent.cancel_settings))
        actions.addWidget(button("Сохранить настройки", self.save, primary=True))
        outer.addLayout(actions)
        fields = self.editor.form
        fields.addRow(label("Реквизиты лаборатории", "heading"))
        fields.addRow(label("Программа использует эти сведения, когда соответствующее поле в Excel пустое."))
        for key, title, kind in DEFAULT_FIELDS:
            value = self.laboratory.get(key, LABORATORY_DEFAULTS[key])
            choices = [("Да", True), ("Нет", False)] if kind == "bool" and type(value) is bool else None
            control = self.editor.field(key, title, kind, value, choices=choices)
            if key == "sign_cipher":
                control.setPlaceholderText("Например, ВЦЯ")
        self.initial_fields = self.editor.values()

        fields.addRow(label("Сохранение XML", "heading"))
        manual = QRadioButton("Каждый раз выбирать место сохранения", self.editor)
        automatic = QRadioButton("Автоматически сохранять в папку", self.editor)
        fields.addRow(manual)
        fields.addRow(automatic)
        destination = QWidget(self.editor)
        row = QHBoxLayout(destination)
        row.setContentsMargins(0, 0, 0, 0)
        folder = QLineEdit(self.xml_output[1])
        folder.setReadOnly(True)
        folder.setAccessibleName("Папка автоматического сохранения")
        folder.setPlaceholderText("Выберите папку")
        row.addWidget(folder, 1)

        def browse():
            path = QFileDialog.getExistingDirectory(self, "Папка для XML", folder.text() or str(parent.output_folder()))
            if path:
                folder.setText(str(Path(path)))

        row.addWidget(button("Обзор…", browse))
        fields.addRow(destination)
        (automatic if self.xml_output[0] else manual).setChecked(True)
        destination.setEnabled(automatic.isChecked())
        automatic.toggled.connect(destination.setEnabled)

        fields.addRow(label("Папка для сохранения PDF", "heading"))
        pdf_destination = QWidget(self.editor)
        pdf_row = QHBoxLayout(pdf_destination)
        pdf_row.setContentsMargins(0, 0, 0, 0)
        saved_pdf = storage.setting("pdf_folder")
        pdf_folder = QLineEdit(saved_pdf)
        pdf_folder.setReadOnly(True)
        pdf_folder.setAccessibleName("Папка для сохранения PDF")
        pdf_folder.setPlaceholderText("Выбирать папку при создании PDF")
        pdf_row.addWidget(pdf_folder, 1)

        def browse_pdf():
            path = QFileDialog.getExistingDirectory(self, "Папка для сохранения PDF",
                                                    pdf_folder.text() or str(parent.output_folder()))
            if path:
                pdf_folder.setText(str(Path(path)))

        pdf_row.addWidget(button("Обзор…", browse_pdf))
        pdf_row.addWidget(button("Сбросить", pdf_folder.clear))
        fields.addRow(pdf_destination)

        refresh_status = label("")
        refresh_status.hide()

        self.refresh_status = refresh_status
        self.refresh = button("Принудительно обновить данные ФИФ ОЕИ", self.start_refresh)
        self.refresh.setEnabled(bool(parent.protocols) and not parent.busy and parent.online)
        fields.addRow(self.refresh)
        fields.addRow(refresh_status)
        self.automatic, self.folder = automatic, folder
        self.pdf_folder, self.saved_pdf = pdf_folder, saved_pdf
        parent.registry_refreshed.connect(self.finish_refresh)

    def finish_refresh(self, text):
        self.refresh_status.setText(text)
        self.refresh_status.show()
        self.refresh.setEnabled(bool(self.window.protocols) and not self.window.busy and self.window.online)

    def start_refresh(self):
        if self.window.force_registry_refresh():
            self.refresh.setEnabled(False)
            self.refresh_status.setText("Обновляем сведения в ФИФ ОЕИ…")
            self.refresh_status.show()

    def dirty(self):
        return (self.editor.values() != self.initial_fields or self.pdf_folder.text() != self.saved_pdf
                or (self.automatic.isChecked(), self.folder.text()) != self.xml_output)

    def save(self):
        values = self.editor.values()
        output = self.automatic.isChecked(), self.folder.text()
        changed = values != self.initial_fields
        try:
            if changed:
                validate_defaults(values)
            if output[0] and not Path(output[1]).is_absolute():
                raise ValueError("Выберите папку автоматического сохранения XML.")
        except ValueError as exc:
            message(self, "Проверьте введённые данные", str(exc), error=True)
            return
        if output != self.xml_output:
            self.storage.save_xml_output(*output)
        if self.pdf_folder.text() != self.saved_pdf:
            self.storage.set_setting("pdf_folder", self.pdf_folder.text())
        if changed:
            edits = {key: value for key, value in values.items() if value != self.initial_fields[key]}
            self.storage.save_laboratory({**self.laboratory, **edits}, getuser())
        self.window.cancel_settings()
        if changed:
            self.window.start_registry_checks()
