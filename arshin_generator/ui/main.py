from collections import defaultdict
from datetime import date
from getpass import getuser
import logging
from math import ceil
from pathlib import Path
import re
import sqlite3

from PySide6.QtCore import QStandardPaths, QThread, QTimer, Qt, Signal
from PySide6.QtGui import QKeySequence, QShortcut
from PySide6.QtWidgets import (
    QBoxLayout, QDialog, QFileDialog, QHBoxLayout, QHeaderView, QMainWindow, QMenu, QToolButton,
    QVBoxLayout, QWidget,
)

from .. import APP_NAME
from ..arshin import automatic_paths, export, format_packets, split_paths
from ..domain import CHECKING, CORRECTION, READY, RECHECK, UNVERIFIED
from ..readers import EXTENSIONS, read_protocol
from ..registry import has_registry_identity, lookup_key, resolve_many
from ..validation import assess_registry, check, empty_protocol_issues, registry_inputs
from ..verification import RegistrySession
from .common import apply_dialog_icon, button, fit_window, label, message, selected, table
from .protocol_list import ProtocolCheckDelegate, ProtocolHeader, ProtocolTableModel
from .protocols import ProtocolDialog
from .pdf import PdfControls
from .workflow import laboratory_settings


class ImportThread(QThread):
    imported = Signal(object)

    def __init__(self, paths, storage, parent, *, reload=False):
        super().__init__(parent)
        self.paths = paths
        self.storage = storage
        self.audit_failed = False
        self.reload = reload

    def run(self):
        protocols = []
        for path in self.paths:
            protocol = read_protocol(path)
            if self.reload:
                protocol.path = path
            protocols.append(protocol)
            logging.info("%s Excel [%s]: формат=%s, приборы=%d, средства=%d, результат=%s",
                         "Повторное чтение" if self.reload else "Импорт", protocol.digest[:12] or "без снимка",
                         protocol.reader or "не определён", len(protocol.instruments), len(protocol.equipment),
                         protocol.error or "прочитан сохранённый файл")
        try:
            self.storage.record_imports(protocols)
        except (sqlite3.Error, ValueError):
            self.audit_failed = True
            logging.exception("Ошибка записи истории импорта")
            return
        self.imported.emit(protocols)


class RegistryCheckThread(QThread):
    assessed = Signal(object)

    def __init__(self, session, requests, type_numbers, parent, *, force=False):
        super().__init__(parent)
        self.requests = requests
        self.type_numbers = type_numbers
        self.session = session
        self.force = force
        self.storage = parent.storage
        self.entries = parent.entries

    def run(self):
        lookups, types = self.session.check(self.requests, self.type_numbers, self.isInterruptionRequested, force=self.force)
        verified = {}
        for key, lookup in lookups.items():
            item, day = self.requests[key]
            entries, _ = resolve_many(item, self.entries, day, lookup, require_public=True)
            if entries:
                verified[key] = entries
        counts = self.session.remember(lookups, types, confirmed=verified.keys())
        pending = sum(result.retryable for result in (*lookups.values(), *types.values()))
        skipped = sum(result.state == "paused" for result in lookups.values()) + sum(r.paused for r in types.values())
        logging.info("Цикл ФИФ ОЕИ завершён: подтверждено=%d, замечаний и сбоев=%d, не проверено=%d, пропущено=%d",
                     *counts, pending, skipped)
        try:
            self.storage.save_registry_checks(entry for key, entries in verified.items()
                                              if lookups[key].state == "found" for entry in entries)
        except sqlite3.Error:
            logging.exception("Не удалось записать историю сверки с реестром")
        self.assessed.emit((counts, self.session.pause_reason, pending))


class MainWindow(QMainWindow):
    checked = Signal()
    registry_refreshed = Signal(str)

    def __init__(self, storage, schema, *, online=True, registry_session=None):
        super().__init__()
        self.storage = storage
        self.schema = schema
        self.online = online
        self.registry = registry_session or RegistrySession(storage=storage)
        self.protocols = []
        self.results = []
        self.thread = None
        self.lookup_thread = None
        self.after_registry_check = None
        self.registry_report = None
        self.reload_notice_pending = False
        self.lookups = {}
        self.type_lookups = {}
        self.expiry_timer = QTimer(self)
        self.expiry_timer.setSingleShot(True)
        self.expiry_timer.setTimerType(Qt.TimerType.PreciseTimer)
        self.expiry_timer.timeout.connect(self.recheck)
        self.setWindowTitle(APP_NAME)
        self.setMinimumSize(680, 440)
        fit_window(self, 900, 600)
        self.setAcceptDrops(True)
        central = QWidget()
        self.setCentralWidget(central)
        layout = QVBoxLayout(central)
        layout.setContentsMargins(16, 12, 16, 12)
        layout.setSpacing(8)

        header = QHBoxLayout()
        header.addWidget(label("Протоколы поверки", "workTitle"), 1)
        self.settings_btn = button("Настройки", self.laboratory_settings)
        header.addWidget(self.settings_btn, alignment=Qt.AlignmentFlag.AlignTop)
        layout.addLayout(header)

        self.action_bar = QHBoxLayout()
        self.file_actions = QHBoxLayout()
        self.export_actions = QHBoxLayout()
        self.add_btn = QToolButton()
        self.add_btn.setText("Добавить протоколы")
        self.add_btn.clicked.connect(self.pick_files)
        self.add_btn.setPopupMode(QToolButton.ToolButtonPopupMode.MenuButtonPopup)
        add = QMenu(self.add_btn)
        add.addAction("Выбрать папку…", self.pick_folder)
        self.add_btn.setMenu(add)
        self.file_actions.addWidget(self.add_btn)
        self.remove_btn = button("Удалить выбранные", self.remove_protocols)
        self.file_actions.addWidget(self.remove_btn)
        self.recheck_btn = button("Перепроверить", self.reload_protocols)
        self.file_actions.addWidget(self.recheck_btn)
        self.file_actions.addStretch()
        self.preview_btn = button("Просмотреть", self.show_results)
        self.export_btn = button("Сформировать XML", self.export_xml, primary=True)
        self.export_actions.addStretch()
        self.export_actions.addWidget(self.preview_btn)
        self.export_actions.addWidget(self.export_btn)
        self.pdf = PdfControls(self)
        self.export_actions.addWidget(self.pdf.action)
        self.action_bar.addLayout(self.file_actions)
        self.action_bar.addLayout(self.export_actions)
        layout.addLayout(self.action_bar)

        self.empty = label("Добавьте протоколы Excel или перетащите их сюда.")
        self.empty.setAlignment(Qt.AlignmentFlag.AlignCenter)
        layout.addWidget(self.empty, 1)

        self.source, self.source_model = table(("", "Протокол", "Тип протокола", "Приборов", "Состояние"),
                                               (34, 250, 128, 80, 230), model_class=ProtocolTableModel,
                                               header_class=ProtocolHeader)
        self.source.setWordWrap(False)
        self.source.setItemDelegateForColumn(0, ProtocolCheckDelegate(self.source))
        sizes = self.source.horizontalHeader()
        sizes.setStretchLastSection(False)
        sizes.setSectionResizeMode(0, QHeaderView.ResizeMode.Fixed)
        sizes.setSectionResizeMode(1, QHeaderView.ResizeMode.Stretch)
        sizes.select_all.clicked.connect(self.source_model.set_all_checked)
        self.source_model.marks_changed.connect(self.update_marks)
        self.source.verticalHeader().setDefaultSectionSize(36)
        layout.addWidget(self.source, 1)
        self.source.doubleClicked.connect(self.open_row)

        self.notice = label("")
        self.summary = label("")
        self.summary.setWordWrap(False)
        footer = QHBoxLayout()
        footer.addWidget(self.notice, 1)
        footer.addWidget(self.summary, alignment=Qt.AlignmentFlag.AlignRight | Qt.AlignmentFlag.AlignBottom)
        layout.addLayout(footer)
        layout.addWidget(self.pdf.footer)
        QShortcut(QKeySequence("Ctrl+O"), self, activated=self.pick_files)
        QShortcut(QKeySequence(Qt.Key.Key_Delete), self, activated=self.remove_protocols)
        self.recheck()

    @property
    def busy(self):
        return self.thread is not None or self.lookup_thread is not None

    def set_notice(self, text):
        self.notice.setText(text)
        self.notice.setVisible(bool(text))

    def resizeEvent(self, event):
        super().resizeEvent(event)
        margins = self.centralWidget().layout().contentsMargins()
        needed = (self.file_actions.sizeHint().width() + self.export_actions.sizeHint().width()
                  + margins.left() + margins.right() + self.action_bar.spacing())
        direction = QBoxLayout.Direction.LeftToRight if event.size().width() >= needed else QBoxLayout.Direction.TopToBottom
        self.action_bar.setDirection(direction)

    def closeEvent(self, event):
        if self.pdf.thread is not None:
            self.pdf.status.setToolTip("Дождитесь окончания создания PDF.")
            event.ignore()
            return
        if self.busy:
            self.set_notice("Дождитесь окончания проверки.")
            if self.lookup_thread:
                self.after_registry_check = None
                self.lookup_thread.requestInterruption()
            event.ignore()
        else:
            super().closeEvent(event)

    def dragEnterEvent(self, event):
        if not self.busy and any(url.isLocalFile() for url in event.mimeData().urls()):
            event.acceptProposedAction()

    def dropEvent(self, event):
        self.import_paths([Path(url.toLocalFile()) for url in event.mimeData().urls() if url.isLocalFile()])
        event.acceptProposedAction()

    def pick_files(self):
        paths = self.choose_input_files()
        if paths:
            self.import_paths(paths)

    def choose_input_files(self):
        paths, _ = QFileDialog.getOpenFileNames(self, "Выбрать протоколы", self.storage.setting("input_folder"),
                                                "Книги Excel (*.xlsm *.xlsx *.xltm *.xltx *.xls *.xlsb)")
        return [Path(path) for path in paths]

    def pick_folder(self):
        folder = self.choose_input_folder()
        if folder:
            self.import_paths([folder])

    def choose_input_folder(self):
        folder = QFileDialog.getExistingDirectory(self, "Выбрать папку с протоколами",
                                                   self.storage.setting("input_folder"))
        return Path(folder) if folder else None

    def import_paths(self, paths):
        if self.busy:
            return
        files = []
        for path in paths:
            if path.is_dir():
                try:
                    files.extend(sorted(p for p in path.iterdir() if p.is_file() and not p.name.startswith("~$")
                                        and p.suffix.lower() in EXTENSIONS | {".xls", ".xlsb"}))
                except OSError:
                    message(self, "Выбор папки", "Не удалось открыть выбранную папку.", error=True)
            elif not path.name.startswith("~$"):
                files.append(path)
        if not files:
            self.set_notice("В выбранной папке нет книг Excel.")
            return
        self.storage.set_setting("input_folder", str(files[0].parent))
        self.start_import(list(dict.fromkeys(path.resolve() for path in files)))

    def reload_protocols(self):
        if self.protocols and not self.busy:
            self.start_import([p.path for p in self.protocols], reload=True)

    def start_import(self, paths, *, reload=False):
        self.set_notice("Перечитываем сохранённые книги Excel…" if reload else "Читаем протоколы…")
        self.thread = ImportThread(paths, self.storage, self, reload=reload)
        self.thread.imported.connect(self.append_protocols)
        self.thread.finished.connect(self.import_finished)
        self.render()
        self.thread.start()

    def append_protocols(self, incoming):
        if self.thread.reload:
            self.protocols = incoming
            return
        paths = {protocol.path: index for index, protocol in enumerate(self.protocols)}
        digests = {protocol.digest: index for index, protocol in enumerate(self.protocols) if protocol.digest}
        for protocol in incoming:
            index = paths.get(protocol.path)
            if protocol.digest in digests and digests[protocol.digest] != index:
                continue
            if index is None:
                index = len(self.protocols)
                paths[protocol.path] = index
                self.protocols.append(protocol)
            else:
                digests.pop(self.protocols[index].digest, None)
                self.protocols[index] = protocol
            if protocol.digest:
                digests[protocol.digest] = index

    def import_finished(self):
        audit_failed = self.thread.audit_failed
        reload = self.thread.reload
        self.thread.deleteLater()
        self.thread = None
        if audit_failed:
            self.recheck()
            self.set_notice("Не удалось записать историю импорта. Проверьте доступ к папке данных.")
        else:
            self.reload_notice_pending = reload
            self.start_registry_checks(retry_failed=reload)

    def check_inputs(self):
        self.entries = self.storage.entries()
        self.confirmations = self.storage.confirmations()
        self.laboratory = self.storage.laboratory()
        local = check(self.protocols, self.confirmations, self.entries, laboratory=self.laboratory,
                      check_registry=False)
        self.local_group = defaultdict(list)
        for record in local:
            self.local_group[id(record.protocol)].append(record)
        self.source_issues = {id(p): empty_protocol_issues(p, self.laboratory, self.confirmations)
                              for p in self.protocols if not self.local_group[id(p)]}
        self.requests = {}
        self.type_numbers = set()
        for protocol in self.protocols:
            number, when = registry_inputs(protocol)
            if number:
                self.type_numbers.add(number)
            if when:
                day = when.isoformat()
                self.requests.update((lookup_key(item, day), (item, when)) for item in protocol.equipment
                                     if has_registry_identity(item))

    @staticmethod
    def complete(protocol, records):
        return (not protocol.error and bool(protocol.reader and records) and len(records) == protocol.declared
                and not any(record.blockers for record in records))

    def schedule_expiry(self):
        self.expiry_timer.stop()
        if self.online and not self.busy:
            expiry = self.registry.next_expiry(self.requests, self.type_numbers)
            if expiry is not None:
                self.expiry_timer.start(max(1, ceil((expiry - self.registry.clock()) * 1_000)))

    def force_registry_refresh(self):
        return self.start_registry_checks(force=True)

    def start_registry_checks(self, *, retry=None, retry_failed=False, after_check=None, force=False):
        if self.busy:
            return False
        self.check_inputs()
        if force:
            requests, type_numbers = self.requests, self.type_numbers
        else:
            if retry_failed:
                retry = self.requests, self.type_numbers
            requests, type_numbers = self.registry.pending(self.requests, self.type_numbers, retry)
        if not self.online or not (requests or type_numbers):
            self.recheck(inputs_checked=True)
            self.finish_reload()
            if after_check:
                self.continue_export(after_check)
            if force:
                self.report_registry_refresh("Нет реквизитов для обновления. Проверьте загруженные протоколы.")
            return False
        self.expiry_timer.stop()
        self.after_registry_check = after_check
        self.lookup_thread = RegistryCheckThread(self.registry, requests, type_numbers, self, force=force)
        self.lookup_thread.assessed.connect(self.accept_registry_checks)
        self.lookup_thread.finished.connect(self.registry_checks_finished)
        self.set_notice("Обновляем сведения в ФИФ ОЕИ…" if force else "Проверяем сведения в ФИФ ОЕИ…")
        self.recheck(inputs_checked=True)
        self.lookup_thread.start()
        return True

    def accept_registry_checks(self, result):
        self.registry_report = result

    def report_registry_refresh(self, text):
        self.set_notice(text)
        self.registry_refreshed.emit(text)

    def registry_checks_finished(self):
        force = self.lookup_thread.force
        self.lookup_thread.deleteLater()
        self.lookup_thread = None
        after_check, self.after_registry_check = self.after_registry_check, None
        self.recheck()
        self.finish_reload()
        paused = ""
        if self.registry_report is not None:
            (updated, failed), paused, pending = self.registry_report
            self.registry_report = None
            if paused:
                reason = {"rate_limit": "ФИФ ОЕИ ограничил частоту запросов.",
                          "server": "ФИФ ОЕИ возвращает серверные ошибки.",
                          "access": "Не удалось получить доступ к ФИФ ОЕИ."}.get(
                              paused, "Не удалось установить связь с ФИФ ОЕИ.")
                retry = "Для продолжения нажмите «Перепроверить»."
                if paused == "rate_limit":
                    seconds = ceil(self.registry.retry_until - self.registry.wall_clock())
                    if seconds > 0:
                        wait = f"{seconds} с" if seconds < 60 else f"{ceil(seconds / 60)} мин"
                        retry = f"Примерно через {wait} нажмите «Перепроверить»."
                notice = (f"{reason} Сетевая проверка приостановлена. Полученные результаты сохранены. "
                          f"Подтверждено за цикл: {updated} · Не проверено: {pending}. {retry}")
                (self.report_registry_refresh if force else self.set_notice)(notice)
            elif force:
                counts = f"Обновлено: {updated} · Не удалось проверить: {failed}."
                self.report_registry_refresh(counts if updated else f"Данные ФИФ ОЕИ не обновлены. {counts}")
        if after_check and (not paused or self.can_export):
            self.continue_export(after_check)

    def finish_reload(self):
        if self.reload_notice_pending:
            self.reload_notice_pending = False
            self.set_notice("Прочитаны последние сохранённые версии Excel. Несохранённые изменения не учтены.")
            logging.info("Повторная проверка: протоколов=%d, приборов=%d, ошибок чтения=%d, готовых протоколов=%d",
                         len(self.protocols), len(self.results), sum(bool(p.error) for p in self.protocols),
                         sum(self.complete(p, self.group[id(p)]) for p in self.protocols))

    def continue_export(self, save):
        if self.can_export:
            save()
        elif self.can_refresh_for_export():
            self.set_notice("Не удалось завершить проверку ФИФ ОЕИ. Проверьте подключение и повторите формирование XML.")
        else:
            self.set_notice("XML не сформирован. Откройте просмотр, чтобы проверить сведения ФИФ ОЕИ.")

    def recheck(self, *, inputs_checked=False):
        if not inputs_checked:
            self.check_inputs()
        if self.online:
            self.lookups, self.type_lookups = self.registry.snapshot(self.requests, self.type_numbers)
        self.registry_assessments = {}
        self.group = {}
        for protocol in self.protocols:
            key = id(protocol)
            assessment = assess_registry(protocol, self.entries, self.lookups, types=self.type_lookups)
            self.registry_assessments[key] = assessment
            self.group[key] = assessment.apply(self.local_group[key])
        self.results = [record for protocol in self.protocols for record in self.group[id(protocol)]]
        self.render()
        self.schedule_expiry()
        self.checked.emit()

    @property
    def can_export(self):
        return not self.busy and bool(self.protocols) and all(
            self.complete(protocol, self.group[id(protocol)]) for protocol in self.protocols
        )

    def can_refresh_for_export(self):
        return (
            self.online and not self.busy and bool(self.protocols)
            and all(self.complete(p, self.local_group[id(p)]) for p in self.protocols)
            and not any(assessment.issues for assessment in self.registry_assessments.values())
            and any(self.registry.pending(self.requests, self.type_numbers, (self.requests, self.type_numbers)))
        )

    def state(self, protocol, records):
        if self.busy:
            return CHECKING
        assessment = self.registry_assessments[id(protocol)]
        if not self.complete(protocol, self.local_group[id(protocol)]) or assessment.issues:
            return CORRECTION
        if self.complete(protocol, records):
            return READY
        return UNVERIFIED if assessment.retryable else RECHECK

    def update_marks(self):
        select_all = self.source.horizontalHeader().select_all
        select_all.setCheckState(self.source_model.all_check_state())
        select_all.setEnabled(bool(self.protocols) and not self.busy)
        self.remove_btn.setEnabled(bool(self.source_model.marked_paths) and not self.busy)

    def remove_protocols(self):
        if self.busy:
            return
        removed = self.source_model.marked_paths
        if not removed:
            return
        self.protocols = [p for p in self.protocols if p.path not in removed]
        self.recheck()

    def render(self):
        chosen = selected(self.source)
        rows = []
        for protocol in self.protocols:
            records = self.group[id(protocol)]
            rows.append((protocol, ("", protocol.number or protocol.path.name, protocol.reader_name,
                                    protocol.declared or len(records),
                                    self.state(protocol, records))))
        self.source_model.update(rows)
        if chosen:
            for row, (protocol, _) in enumerate(rows):
                if protocol.path == chosen.path:
                    self.source.selectRow(row)
                    break
        ready = sum(len(self.group[id(protocol)]) for protocol in self.protocols
                    if self.complete(protocol, self.group[id(protocol)]))
        total = sum(len(protocol.instruments) for protocol in self.protocols)
        self.summary.setText(f"Протоколов {len(rows)}  ·  Приборов {total}  ·  Готово {ready}")
        self.empty.setVisible(not rows)
        self.source.setVisible(bool(rows))
        self.add_btn.setEnabled(not self.busy)
        self.recheck_btn.setEnabled(bool(rows) and not self.busy)
        self.settings_btn.setEnabled(not self.busy)
        self.preview_btn.setEnabled(bool(rows) and not self.busy)
        refreshable = self.can_refresh_for_export()
        self.export_btn.setEnabled(self.can_export or refreshable)
        self.export_btn.setToolTip(
            "Перед сохранением программа проверит сведения в ФИФ ОЕИ." if refreshable else
            "" if self.can_export else "Для выгрузки должны быть готовы все протоколы."
        )
        if not self.busy:
            self.set_notice("")

    def open_row(self, index):
        if index.column() != 0:
            self.open_protocol(self.source_model.rows[index.row()][0])

    def open_protocol(self, protocol):
        if not self.busy:
            dialog = ProtocolDialog(self, protocol)
            dialog.exec()
            dialog.deleteLater()

    def show_results(self):
        if self.protocols and not self.busy:
            self.open_protocol(selected(self.source))

    def laboratory_settings(self):
        if laboratory_settings(self, self.storage):
            self.start_registry_checks()

    def output_folder(self):
        documents = QStandardPaths.writableLocation(QStandardPaths.StandardLocation.DocumentsLocation)
        saved = self.storage.setting("output_folder")
        if saved:
            try:
                folder = Path(saved)
                if folder.is_dir():
                    return folder
            except OSError:
                pass
        return Path(documents) if documents and Path(documents).is_dir() else Path.home()

    def choose_xml_path(self, proposed):
        dialog = QFileDialog(self, "Сохранить как", str(proposed.parent))
        apply_dialog_icon(dialog)
        dialog.setAcceptMode(QFileDialog.AcceptMode.AcceptSave)
        dialog.setFileMode(QFileDialog.FileMode.AnyFile)
        dialog.setNameFilter("Файлы XML (*.xml)")
        dialog.setDefaultSuffix("xml")
        dialog.selectFile(proposed.name)
        try:
            if dialog.exec() == QDialog.DialogCode.Accepted:
                return Path(dialog.selectedFiles()[0])
            return None
        finally:
            dialog.deleteLater()

    def export_xml(self):
        if self.busy:
            return
        self.recheck()
        if self.can_export:
            self.save_xml()
        elif self.can_refresh_for_export():
            self.start_registry_checks(retry=(self.requests, self.type_numbers), after_check=self.save_xml)

    def save_xml(self, destination=None, *, alternate_folder=None, refresh_after_dialog=True):
        self.expiry_timer.stop()
        try:
            self.write_xml(destination, alternate_folder=alternate_folder, refresh_after_dialog=refresh_after_dialog)
        finally:
            self.schedule_expiry()

    def xml_stem(self):
        name = self.protocols[0].number if len(self.protocols) == 1 else ""
        name = name or date.today().isoformat()
        return APP_NAME + "_" + re.sub(r'[<>:"/\\|?*\x00-\x1f]', "_", name).rstrip(". ")[:100]

    def choose_destination(self, stem, packet_count):
        folder = self.output_folder()
        if packet_count == 1:
            path = self.choose_xml_path(folder / f"{stem}.xml")
            return ([path], path.stat() if path.exists() else None) if path is not None else None
        chosen = QFileDialog.getExistingDirectory(self, f"Папка для XML ({packet_count} файлов)", str(folder))
        return (split_paths(Path(chosen), stem, packet_count), None) if chosen else None

    def defer_stale_export(self, resume, refresh_after_dialog):
        if not self.online or not any(self.registry.pending(self.requests, self.type_numbers)):
            return False
        if refresh_after_dialog:
            self.start_registry_checks(after_check=resume)
        else:
            self.recheck()
            self.set_notice("Срок проверки сведений ФИФ ОЕИ истёк. Нажмите «Сформировать XML» ещё раз.")
        return True

    def write_in_folder(self, packets, stem, folder, *, alternate_folder, refresh_after_dialog):
        if not folder.is_absolute():
            raise OSError("Не указана папка автоматического сохранения.")
        for attempt in range(3):
            paths = automatic_paths(folder, stem, len(packets))
            if self.defer_stale_export(
                lambda: self.save_xml(alternate_folder=alternate_folder, refresh_after_dialog=False),
                refresh_after_dialog,
            ):
                return None
            try:
                return export(packets, self.schema, paths, self.storage, f"Сеанс Windows: {getuser()}")
            except FileExistsError:
                if attempt == 2:
                    raise

    def save_automatically(self, packets, stem, configured_folder, alternate_folder, refresh_after_dialog):
        folder = alternate_folder if alternate_folder is not None else Path(configured_folder)
        try:
            return self.write_in_folder(packets, stem, folder, alternate_folder=alternate_folder,
                                        refresh_after_dialog=refresh_after_dialog)
        except OSError:
            if alternate_folder is not None:
                raise
            logging.warning("Не удалось сохранить XML в настроенную папку", exc_info=True)
        if message(self, "Сохранение XML",
                   f"Не удалось сохранить XML в настроенную папку. Проверьте доступ и свободное место.\n"
                   f"{configured_folder}\n\nВыбрать другую папку для этой выгрузки?",
                   ask=True, confirm_text="Выбрать папку…"):
            chosen = QFileDialog.getExistingDirectory(self, "Папка для этой выгрузки", str(self.output_folder()))
            if chosen:
                folder = Path(chosen)
                return self.write_in_folder(packets, stem, folder, alternate_folder=folder,
                                            refresh_after_dialog=refresh_after_dialog)
        self.set_notice("XML не сохранён.")
        return None

    def write_xml(self, destination, *, alternate_folder, refresh_after_dialog):
        try:
            packets = format_packets(self.results, self.schema)
            stem = self.xml_stem()
            automatic, configured_folder = self.storage.xml_output()
            if automatic:
                files = self.save_automatically(packets, stem, configured_folder, alternate_folder, refresh_after_dialog)
            else:
                if destination is None or len(destination[0]) != len(packets):
                    destination = self.choose_destination(stem, len(packets))
                if destination is None or self.defer_stale_export(
                    lambda: self.save_xml(destination, refresh_after_dialog=False), refresh_after_dialog
                ):
                    return
                paths, overwrite = destination
                files = export(packets, self.schema, paths, self.storage, f"Сеанс Windows: {getuser()}",
                               overwrite=overwrite)
        except ValueError as exc:
            logging.exception("Ошибка проверки формата XML")
            message(self, "Проверка формата XML", str(exc), error=True)
            return
        except (OSError, sqlite3.Error):
            logging.exception("Ошибка формирования XML")
            message(self, "Сохранение XML", "Не удалось сохранить XML. Проверьте права доступа и свободное место.", error=True)
            return
        if not files:
            return
        if not automatic:
            try:
                self.storage.set_setting("output_folder", str(files[0].parent))
            except sqlite3.Error:
                logging.exception("Не удалось запомнить папку ручного сохранения")
        suffix = f" · файлов {len(files)}" if len(files) > 1 else ""
        location = files[0].parent if len(files) > 1 else files[0]
        self.set_notice(f"XML сохранён: {len(self.results)} записей{suffix}\n{location}")
