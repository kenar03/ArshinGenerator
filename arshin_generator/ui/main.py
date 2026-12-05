from dataclasses import asdict
from datetime import date
from getpass import getuser
import logging
from math import ceil
from os.path import normcase
from pathlib import Path
import re
import sqlite3

from PySide6.QtCore import QEvent, QModelIndex, QSignalBlocker, QStandardPaths, QThread, QTimer, Qt, Signal
from PySide6.QtGui import QKeySequence, QShortcut
from PySide6.QtWidgets import (
    QBoxLayout, QComboBox, QDialog, QFileDialog, QHBoxLayout, QHeaderView, QLineEdit, QMainWindow,
    QPlainTextEdit, QVBoxLayout, QWidget,
)

from .. import APP_NAME
from ..arshin import RollbackError, automatic_paths, export, format_packets, split_paths
from ..domain import CHECKING, CORRECTION, READY, RECHECK, UNVERIFIED
from ..export_plan import ExportPlan
from ..journal import FILE_FILTER, journal_file_problem, journal_links, journal_settings
from ..readers import EXTENSIONS, read_protocol
from ..registry import resolve_many
from ..source_files import (CHANGED, SOURCE_MESSAGES, UNAVAILABLE, StaleSources, absolute_path, check_content, check_stamps,
                            paths_to_reload)
from ..verification import RegistrySession
from .common import apply_dialog_icon, button, fit_window, label, message, selected, table
from .export_history import HistoryPage
from .pages import Page, PageStack, on_enter
from .operation_progress import OperationProgress
from .file_tasks import FileTask
from .export_confirmation import confirm_export_plan, confirm_repeat_export
from .protocol_list import STATUS_FILTERS, ProtocolCheckDelegate, ProtocolHeader, ProtocolStatusDelegate, ProtocolTableModel
from .protocols import ProtocolPage
from .pdf import PdfControls
from .split_button import SplitButton
from .workflow import SettingsPage
from .workspace_tabs import WorkspaceTabs
from .window_preferences import AdaptiveColumns, restore_geometry, save_preferences

class RegistryExpired(Exception):
    pass


class ImportThread(QThread):
    imported = Signal(object)
    progress = Signal(int, int)

    def __init__(self, paths, storage, parent, *, reload=None, journal=None, journal_fallback=False):
        super().__init__(parent)
        self.paths = paths
        self.storage = storage
        self.workspace_id = parent.workspace.id
        self.audit_failed = False
        self.folder_failed = False
        self.no_files = False
        self.reload = reload
        self.reread = 0
        self.read_protocols = []
        self.journal = journal
        self.journal_fallback = journal_fallback
        self.journal_failed = False
        self.journal_issues = []
        self.duplicates = 0
        self.existing_paths = {normcase(str(p.path)) for p in parent.protocols} if journal else set()

    def run(self):
        protocols = self.read_protocols
        paths = self.paths
        if self.reload:
            existing, issues, full = self.reload
            paths = paths_to_reload(existing, issues, full=full)
            self.reread = len(paths)
            logging.info("Перепроверка Excel (%s): перечитываем=%d, неизменённых=%d",
                         "полная" if full else "выборочная", self.reread, len(existing) - self.reread)
        elif self.journal:
            try:
                links = journal_links(self.journal)
            except Exception:
                logging.exception("Не удалось прочитать журнал поверок")
                self.journal_failed = True
                return
            paths = [link.path for link in links]
        else:
            paths = self.input_files()
            if not paths:
                self.no_files = True
                return
        total = len(paths)
        step = 1 if total <= 50 else 8
        self.progress.emit(0, total)
        for done, path in enumerate(paths, 1):
            if self.journal:
                protocol = self.read_journal_protocol(links[done - 1])
            else:
                protocol = read_protocol(path)
            if done % step == 0 or done == total:
                self.progress.emit(done, total)
            if protocol is None:
                continue
            protocols.append(protocol)
            logging.info("%s Excel [%s]: формат=%s, приборы=%d, средства=%d, результат=%s",
                         "Повторное чтение" if self.reload else "Импорт", protocol.digest[:12] or "без снимка",
                         protocol.reader or "не определён", len(protocol.instruments), len(protocol.equipment),
                         protocol.error or "прочитан сохранённый файл")
        try:
            if not self.reload and not self.journal:
                self.storage.set_setting("input_folder", str(paths[0].parent))
            if protocols:
                self.storage.record_imports(protocols)
        except (sqlite3.Error, ValueError):
            self.audit_failed = True
            logging.exception("Ошибка записи истории импорта")
            return
        self.imported.emit(protocols)

    def read_journal_protocol(self, link):
        path = link.path
        shown = str(path or link.target or "Ссылка отсутствует")
        problem = "Неверная ссылка" if link.target else "Нет ссылки"
        if path is not None:
            path = absolute_path(path)
            key = normcase(str(path))
            if key in self.existing_paths:
                self.duplicates += 1
                return None
            try:
                path.stat()
            except OSError as exc:
                problem = journal_file_problem(exc)
            else:
                protocol = read_protocol(path)
                if not protocol.error:
                    self.existing_paths.add(key)
                    return protocol
                problem = "Нет доступа" if protocol.source_problem == UNAVAILABLE else "Ошибка чтения"
                if protocol.source_problem == UNAVAILABLE:
                    try:
                        path.stat()
                    except OSError as exc:
                        problem = journal_file_problem(exc)
        self.journal_issues.append((problem, link.number, shown))
        return None

    def input_files(self):
        files = []
        for path in self.paths:
            try:
                if path.is_dir():
                    files.extend(sorted(p for p in path.iterdir() if p.is_file() and not p.name.startswith("~$")
                                        and p.suffix.lower() in EXTENSIONS | {".xls", ".xlsb"}))
                elif not path.name.startswith("~$"):
                    files.append(path)
            except OSError:
                self.folder_failed = True
                logging.exception("Не удалось обработать выбранный путь Excel: %s", path)
        return list(dict.fromkeys(absolute_path(path) for path in files))


class RegistryCheckThread(QThread):
    assessed = Signal(object)
    progress = Signal(int, int)

    def __init__(self, session, requests, type_numbers, parent, *, force=False):
        super().__init__(parent)
        self.requests = requests
        self.type_numbers = type_numbers
        self.session = session
        self.force = force
        self.storage = parent.storage
        self.entries = parent.entries
        self.workspace_id = parent.workspace.id

    def run(self):
        lookups, types = self.session.check(self.requests, self.type_numbers, self.isInterruptionRequested,
                                            force=self.force, progress=self.progress.emit)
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
        self.tabs = WorkspaceTabs(self)
        self.thread = None
        self.lookup_thread = None
        self.source_open_task = None
        self.xml_thread = None
        self.xml_callback = None
        self.exporting = False
        self.history_page = None
        self.settings_page = None
        self.after_registry_check = None
        self.registry_report = None
        self.reload_notice_pending = None
        self.window_was_maximized = False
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
        self.protocols_btn = button("Протоколы", self.show_protocols)
        self.history_btn = button("История экспорта", self.show_history)
        self.settings_btn = button("Настройки", self.laboratory_settings)
        self.navigation = (self.protocols_btn, self.history_btn, self.settings_btn)
        for control in self.navigation:
            control.setCheckable(True)
            header.addWidget(control)
        self.protocols_btn.setChecked(True)
        header.addStretch()
        layout.addLayout(header)
        self.pages = PageStack()
        layout.addWidget(self.pages)
        self.activity = OperationProgress()
        layout.addWidget(self.activity)
        self.protocol_page = QWidget()
        self.pages.add_root(self.protocol_page)
        layout = QVBoxLayout(self.protocol_page)
        layout.setContentsMargins(0, 0, 0, 0)
        layout.setSpacing(7)
        tab_strip = QVBoxLayout()
        tab_strip.setSpacing(0)
        tab_strip.addLayout(self.tabs.layout)
        self.tab_line = self.tabs.line
        tab_strip.addWidget(self.tab_line)
        layout.addLayout(tab_strip)

        self.action_bar = QHBoxLayout()
        self.file_actions = QHBoxLayout()
        self.export_actions = QHBoxLayout()
        self.add_btn = SplitButton("Добавить протоколы", self.pick_files)
        self.add_btn.menu().addAction("Выбрать папку…", self.pick_folder)
        self.file_actions.addWidget(self.add_btn)
        self.journal_btn = button("Из журнала", self.pick_journal)
        self.file_actions.addWidget(self.journal_btn)
        self.remove_btn = button("Удалить выбранные", self.remove_protocols)
        self.file_actions.addWidget(self.remove_btn)
        self.recheck_btn = SplitButton("Перепроверить", lambda: self.reload_protocols())
        reload_menu = self.recheck_btn.menu()
        reload_menu.addAction("Перепроверить изменённые", lambda: self.reload_protocols())
        reload_menu.addAction("Перепроверить все протоколы", lambda: self.reload_protocols(full=True))
        self.file_actions.addWidget(self.recheck_btn)
        self.file_actions.addStretch()
        self.export_btn = SplitButton("Сформировать XML", self.export_xml, color="xml")
        export_menu = self.export_btn.menu()
        self.export_all_action = export_menu.addAction("Все протоколы", self.export_xml)
        self.export_ready_action = export_menu.addAction("Только готовые протоколы", self.export_ready_xml)
        self.export_actions.addStretch()
        self.export_actions.addWidget(self.export_btn)
        self.pdf = PdfControls(self)
        central.layout().addWidget(self.pdf.indicator)
        self.export_actions.addWidget(self.pdf.button)
        self.action_bar.setSpacing(14)
        self.action_bar.addLayout(self.file_actions)
        self.action_bar.addLayout(self.export_actions)
        layout.addLayout(self.action_bar)

        search_row = QHBoxLayout()
        self.search_input = QLineEdit()
        self.search_input.setAccessibleName("Поиск по протоколам")
        self.search_input.setPlaceholderText("Поиск по протоколам и номерам СИ…")
        self.search_input.setClearButtonEnabled(True)
        self.status_filter = QComboBox()
        self.status_filter.setAccessibleName("Фильтр по состоянию")
        for key, (caption, _) in STATUS_FILTERS.items():
            self.status_filter.addItem(caption, key)
        self.search_input.textChanged.connect(self.search_changed)
        self.status_filter.currentIndexChanged.connect(self.search_changed)
        search_row.addWidget(self.search_input, 1)
        search_row.addWidget(self.status_filter)
        layout.addLayout(search_row)

        self.empty = label("Добавьте протоколы Excel или перетащите их сюда.")
        self.empty.setAlignment(Qt.AlignmentFlag.AlignCenter)
        layout.addWidget(self.empty, 1)

        self.source, self.source_model = table(("", "Протокол", "Тип протокола", "Приборов", "Состояние"),
                                               (34, 250, 128, 80, 230), model_class=ProtocolTableModel,
                                               header_class=ProtocolHeader)
        self.source.setWordWrap(False)
        self.source.setItemDelegateForColumn(0, ProtocolCheckDelegate(self.source))
        self.source.setItemDelegateForColumn(4, ProtocolStatusDelegate(self.source))
        sizes = self.source.horizontalHeader()
        sizes.setStretchLastSection(False)
        sizes.setSectionResizeMode(0, QHeaderView.ResizeMode.Fixed)
        sizes.setSectionsClickable(True)
        sizes.sectionClicked.connect(self.sort_protocols)
        sizes.select_all.clicked.connect(self.source_model.set_all_checked)
        self.source_model.marks_changed.connect(self.changed_marks)
        self.source.setContextMenuPolicy(Qt.ContextMenuPolicy.CustomContextMenu)
        self.source.customContextMenuRequested.connect(self.tabs.protocol_menu)
        self.source.verticalHeader().setDefaultSectionSize(36)
        layout.addWidget(self.source, 1)
        self.source.doubleClicked.connect(self.open_row)
        on_enter(self.source, self.open_selected)

        self.notice = label("")
        self.summary = label("")
        self.summary.setWordWrap(False)
        footer = QHBoxLayout()
        footer.addWidget(self.notice, 1)
        footer.addWidget(self.summary, alignment=Qt.AlignmentFlag.AlignRight | Qt.AlignmentFlag.AlignBottom)
        layout.addLayout(footer)
        journal_row = QHBoxLayout()
        self.journal_status = label("")
        self.journal_details = button("Подробности…", self.show_journal_details)
        journal_row.addWidget(self.journal_status, 1)
        journal_row.addWidget(self.journal_details)
        layout.addLayout(journal_row)
        layout.addWidget(self.pdf.footer)
        QShortcut(QKeySequence("Ctrl+O"), self.protocol_page, activated=self.pick_files,
                  context=Qt.ShortcutContext.WidgetWithChildrenShortcut)
        QShortcut(QKeySequence(Qt.Key.Key_Delete), self.source, activated=self.remove_protocols,
                  context=Qt.ShortcutContext.WidgetWithChildrenShortcut)
        sizes.resizeSection(1, 150)
        self.protocol_columns = AdaptiveColumns(self.source, self.storage, flexible=(1, 4))
        restore_geometry(self, self.storage, self.action_row_width())
        self.window_was_maximized = self.isMaximized()
        self.recheck(restore_view=True)

    @property
    def workspace(self):
        return self.tabs.active

    @property
    def protocols(self):
        return self.workspace.protocols

    @protocols.setter
    def protocols(self, protocols):
        self.workspace.protocols = protocols

    @property
    def results(self):
        return self.workspace.results

    @property
    def busy(self):
        return (self.thread is not None or self.lookup_thread is not None or self.source_open_task is not None
                or self.exporting)

    def set_notice(self, text):
        self.workspace.notice = text
        self.notice.setText(text)
        self.notice.setVisible(bool(text))

    def action_row_width(self):
        margins = self.centralWidget().layout().contentsMargins()
        return (self.file_actions.sizeHint().width() + self.export_actions.sizeHint().width()
                + margins.left() + margins.right() + self.action_bar.spacing())

    def resizeEvent(self, event):
        super().resizeEvent(event)
        direction = (QBoxLayout.Direction.LeftToRight if event.size().width() >= self.action_row_width()
                     else QBoxLayout.Direction.TopToBottom)
        self.action_bar.setDirection(direction)

    def closeEvent(self, event):
        if self.pdf.busy:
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
            if not self.leave_settings():
                event.ignore()
                return
            self.expiry_timer.stop()
            if self.history_page is not None:
                self.history_page.shutdown()
            self.tabs.save()
            save_preferences(self, self.protocol_columns, self.storage,
                             self.window_was_maximized if self.isMinimized() else self.isMaximized())
            super().closeEvent(event)

    def changeEvent(self, event):
        super().changeEvent(event)
        if event.type() == QEvent.Type.WindowStateChange and not self.isMinimized():
            self.window_was_maximized = self.isMaximized()

    def dragEnterEvent(self, event):
        if self.pages.currentWidget() is self.protocol_page and not self.busy and any(url.isLocalFile() for url in event.mimeData().urls()):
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
        if paths and not self.busy:
            self.start_import(tuple(paths))

    def reload_protocols(self, *, full=False):
        if self.workspace.protocols and not self.busy:
            self.start_import((), reload=(tuple(self.workspace.protocols), self.workspace.file_issues.copy(), full))

    def pick_journal(self, *, manual=False):
        if self.busy:
            return
        mode, saved = journal_settings(self.storage)
        fixed = not manual and mode == "fixed" and bool(saved)
        if fixed:
            path = saved
        else:
            path, _ = QFileDialog.getOpenFileName(self, "Выберите журнал поверок", saved, FILE_FILTER)
        if path:
            self.workspace.journal_report = None
            self.start_import((), journal=absolute_path(path), journal_fallback=fixed)

    def show_journal_details(self):
        if not self.workspace.journal_report:
            return
        summary, issues = self.workspace.journal_report
        self.show_operation_details(summary, "\n\n".join(f"{kind} · {number}\n{path}" for kind, number, path in issues))

    def show_operation_details(self, title, text):
        page = Page()
        layout = QVBoxLayout(page)
        layout.addWidget(label(title, "heading"))
        detail = QPlainTextEdit(text)
        detail.setReadOnly(True)
        layout.addWidget(detail, 1)
        layout.addWidget(button("Назад", page.back.emit), alignment=Qt.AlignmentFlag.AlignRight)
        self.pages.push(page)

    def start_import(self, paths, *, reload=None, journal=None, journal_fallback=False):
        stage = "Чтение журнала" if journal else "Повторное чтение Excel" if reload else "Чтение протоколов Excel"
        self.set_notice("")
        self.activity.update_progress(stage)
        self.thread = ImportThread(paths, self.storage, self, reload=reload, journal=journal,
                                   journal_fallback=journal_fallback)
        self.thread.imported.connect(self.append_protocols)
        self.thread.progress.connect(self.show_import_progress)
        self.thread.finished.connect(self.import_finished)
        self.render()
        self.thread.start()

    def show_import_progress(self, done, total):
        task = self.thread
        if task is not None:
            stage = ("Загрузка протоколов из журнала" if task.journal else
                     "Повторное чтение Excel" if task.reload else "Чтение протоколов Excel")
            self.activity.update_progress(stage, done, total)

    def append_protocols(self, incoming):
        workspace = self.tabs.workspaces[self.thread.workspace_id]
        if self.thread.reload:
            replacements = {p.path: p for p in incoming}
            workspace.protocols = [replacements.get(p.path, p) for p in workspace.protocols]
            for protocol in incoming:
                self.update_source_after_read(workspace, protocol)
            return
        paths = {protocol.path: index for index, protocol in enumerate(workspace.protocols)}
        digests = {protocol.digest: index for index, protocol in enumerate(workspace.protocols) if protocol.digest}
        for protocol in incoming:
            index = paths.get(protocol.path)
            if protocol.digest in digests and digests[protocol.digest] != index:
                if self.thread.journal:
                    self.thread.duplicates += 1
                continue
            if index is None:
                index = len(workspace.protocols)
                paths[protocol.path] = index
                workspace.protocols.append(protocol)
            else:
                digests.pop(workspace.protocols[index].digest, None)
                workspace.protocols[index] = protocol
            if protocol.digest:
                digests[protocol.digest] = index
            self.update_source_after_read(workspace, protocol)

    @staticmethod
    def update_source_after_read(workspace, protocol):
        if protocol.source_problem:
            workspace.file_issues[protocol.path] = protocol.source_problem
        else:
            workspace.file_issues.pop(protocol.path, None)

    def import_finished(self):
        task = self.thread
        assert task.workspace_id == self.workspace.id
        audit_failed = task.audit_failed
        folder_failed = task.folder_failed
        reload = self.thread.reload is not None
        reread = self.thread.reread
        self.thread.deleteLater()
        self.thread = None
        self.activity.hide()
        if task.journal_failed:
            self.recheck()
            self.set_notice("Не удалось прочитать журнал. Проверьте доступ к файлу и повторите загрузку.")
            if task.journal_fallback:
                self.pick_journal(manual=True)
        elif task.no_files:
            self.recheck()
            self.set_notice("В выбранной папке нет книг Excel.")
        elif audit_failed:
            self.recheck()
            prior = {p.path: p for p in self.workspace.protocols}
            self.mark_sources({p.path: p.source_problem or CHANGED for p in task.read_protocols
                               if (old := prior.get(p.path)) and
                               (p.source_stamp != old.source_stamp or p.digest != old.digest or p.source_problem)})
            self.set_notice("Не удалось записать историю импорта. Проверьте доступ к папке данных.")
        else:
            if task.journal:
                issues = task.journal_issues
                counts = {kind: sum(item[0] == kind for item in issues) for kind in
                          ("Не найдено", "Нет доступа", "Ошибка чтения", "Нет ссылки", "Неверная ссылка")}
                current = {id(p) for p in self.protocols}
                added = sum(id(p) in current for p in task.read_protocols)
                summary = f"Из журнала добавлено: {added} · Уже загружено: {task.duplicates}"
                summary += "".join(f" · {label}: {count}" for label, count in counts.items() if count)
                self.workspace.journal_report = summary, issues
            self.reload_notice_pending = reread if reload else None
            self.tabs.save()
            self.start_registry_checks(retry_failed=reload)
        if folder_failed:
            message(self, "Выбор папки", "Не удалось открыть выбранную папку.", error=True)

    def mark_sources(self, issues, *, workspace=None):
        workspace = self.workspace if workspace is None else workspace
        changed = False
        for path, issue in issues.items():
            if workspace.file_issues.get(path) != issue:
                workspace.file_issues[path] = issue
                logging.info("%s [%s]", SOURCE_MESSAGES[issue], path)
                changed = True
        if changed:
            if workspace is self.workspace:
                self.render(clear_notice=False)
            self.checked.emit()

    def check_inputs(self, workspace):
        self.entries = self.storage.entries()
        self.confirmations = self.storage.confirmations()
        self.laboratory = self.storage.laboratory()
        workspace.prepare(self.confirmations, self.entries, self.laboratory)

    def schedule_expiry(self):
        self.expiry_timer.stop()
        if self.online and not self.busy:
            expiry = self.registry.next_expiry(self.workspace.requests, self.workspace.type_numbers)
            if expiry is not None:
                self.expiry_timer.start(max(1, ceil((expiry - self.registry.clock()) * 1_000)))

    def force_registry_refresh(self):
        return self.start_registry_checks(force=True)

    def start_registry_checks(self, *, retry=None, retry_failed=False, after_check=None, force=False):
        if self.busy:
            return False
        self.check_inputs(self.workspace)
        if force:
            requests, type_numbers = self.workspace.requests, self.workspace.type_numbers
        else:
            if retry_failed:
                retry = self.workspace.requests, self.workspace.type_numbers
            requests, type_numbers = self.registry.pending(self.workspace.requests, self.workspace.type_numbers, retry)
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
        self.lookup_thread.progress.connect(self.show_registry_progress)
        self.lookup_thread.finished.connect(self.registry_checks_finished)
        self.set_notice("")
        self.show_registry_progress(0, len(requests) + len(type_numbers))
        self.recheck(inputs_checked=True)
        self.lookup_thread.start()
        return True

    def show_registry_progress(self, done, total):
        if self.lookup_thread is not None:
            title = "Обновление сведений ФИФ ОЕИ" if self.lookup_thread.force else "Проверка ФИФ ОЕИ"
            self.activity.update_progress(title, done, total)

    def accept_registry_checks(self, result):
        self.registry_report = result

    def report_registry_refresh(self, text):
        self.set_notice(text)
        self.registry_refreshed.emit(text)

    def registry_checks_finished(self):
        assert self.lookup_thread.workspace_id == self.workspace.id
        force = self.lookup_thread.force
        self.lookup_thread.deleteLater()
        self.lookup_thread = None
        self.activity.hide()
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
        if self.reload_notice_pending is not None:
            reread, self.reload_notice_pending = self.reload_notice_pending, None
            self.set_notice(f"Перечитано протоколов: {reread} · Без повторного чтения: {len(self.workspace.protocols) - reread}. "
                            "Несохранённые изменения не учтены.")
            logging.info("Повторная проверка: протоколов=%d, приборов=%d, ошибок чтения=%d, готовых протоколов=%d",
                         len(self.workspace.protocols), len(self.workspace.results), sum(bool(p.error) for p in self.workspace.protocols),
                         sum(self.workspace.ready(p) for p in self.workspace.protocols))

    def continue_export(self, save):
        if self.workspace.file_issues:
            self.reject_stale_export(self.workspace.file_issues.copy())
        elif self.can_export:
            save()
        elif self.can_refresh_for_export():
            self.set_notice("Не удалось завершить проверку ФИФ ОЕИ. Проверьте подключение и повторите формирование XML.")
        else:
            self.set_notice("XML не сформирован. Откройте просмотр, чтобы проверить сведения ФИФ ОЕИ.")

    def refresh_workspace(self, workspace, *, inputs_checked=False):
        if not inputs_checked:
            self.check_inputs(workspace)
        if self.online:
            workspace.lookups, workspace.type_lookups = self.registry.snapshot(workspace.requests, workspace.type_numbers)
        workspace.assess(self.entries)

    def recheck(self, *, inputs_checked=False, restore_view=False):
        self.refresh_workspace(self.workspace, inputs_checked=inputs_checked)
        self.render(restore_view=restore_view)
        self.schedule_expiry()
        self.checked.emit()

    @property
    def can_export(self):
        return not self.busy and bool(self.workspace.protocols) and all(self.workspace.ready(p) for p in self.workspace.protocols)

    def can_refresh_for_export(self):
        return (
            self.online and not self.busy and bool(self.workspace.protocols)
            and not self.workspace.file_issues
            and all(self.workspace.complete(p, self.workspace.local_group[id(p)]) for p in self.workspace.protocols)
            and not any(assessment.issues for assessment in self.workspace.registry_assessments.values())
            and any(self.registry.pending(self.workspace.requests, self.workspace.type_numbers, (self.workspace.requests, self.workspace.type_numbers)))
        )

    def state(self, protocol, *, workspace=None):
        workspace = workspace if workspace is not None else self.workspace
        if protocol.restore_pending or protocol.path in workspace.file_issues:
            return RECHECK
        if workspace is self.workspace and (self.thread is not None or self.lookup_thread is not None):
            return CHECKING
        assessment = workspace.registry_assessments[id(protocol)]
        if not workspace.complete(protocol, workspace.local_group[id(protocol)]) or assessment.issues:
            return CORRECTION
        if workspace.ready(protocol):
            return READY
        return UNVERIFIED if assessment.retryable else RECHECK

    def update_marks(self):
        select_all = self.source.horizontalHeader().select_all
        select_all.setCheckState(self.source_model.all_check_state())
        select_all.setEnabled(bool(self.source_model.rows) and not self.busy)
        self.remove_btn.setEnabled(bool(self.source_model.visible_marks()) and not self.busy)

    def changed_marks(self):
        self.update_marks()
        self.tabs.save()

    def remove_protocols(self):
        if self.busy:
            return
        removed = self.source_model.visible_marks()
        if not removed:
            return
        self.workspace.remove(removed)
        self.recheck()
        self.tabs.save()

    def render(self, *, clear_notice=True, restore_view=False):
        if restore_view:
            with QSignalBlocker(self.search_input), QSignalBlocker(self.status_filter):
                self.search_input.setText(self.workspace.query)
                self.status_filter.setCurrentIndex(self.status_filter.findData(self.workspace.status_filter))
            self.source_model.set_marks(self.workspace.marks)
        self.source_model.marked_paths.intersection_update(p.path for p in self.workspace.protocols)
        self.render_protocol_rows(restore_view=restore_view)
        ready = sum(len(self.workspace.group[id(protocol)]) for protocol in self.workspace.protocols
                    if self.workspace.ready(protocol))
        counts = [self.instrument_count(protocol) for protocol in self.workspace.protocols]
        total = "—" if None in counts else sum(counts)
        self.summary.setText(f"Протоколов: {len(self.workspace.protocols)}  ·  Приборов: {total}  ·  Готово СИ: {ready}")
        self.pdf.update_actions()
        self.add_btn.setEnabled(not self.busy)
        self.journal_btn.setEnabled(not self.busy)
        journal_summary, journal_errors = self.workspace.journal_report or ("", ())
        self.journal_status.setText(journal_summary)
        self.journal_status.setVisible(bool(journal_summary))
        self.journal_details.setVisible(bool(journal_errors))
        self.recheck_btn.setEnabled(bool(self.workspace.protocols) and not self.busy)
        self.settings_btn.setEnabled(not self.busy)
        self.tabs.update_controls()
        refreshable = self.can_refresh_for_export()
        all_enabled = self.can_export or refreshable
        ready_enabled = not self.busy and ready > 0
        self.export_all_action.setEnabled(all_enabled)
        self.export_ready_action.setEnabled(ready_enabled)
        self.export_btn.setEnabled(all_enabled or ready_enabled)
        self.export_btn.setToolTip(
            "Перед сохранением программа проверит сведения в ФИФ ОЕИ." if refreshable else
            "Обновите исходные протоколы кнопкой «Перепроверить»." if self.workspace.file_issues else
            "" if self.can_export else
            "Для выгрузки части протоколов выберите «Только готовые протоколы» в меню." if ready_enabled else
            "Для выгрузки должны быть готовы все протоколы."
        )
        if restore_view:
            self.set_notice(self.workspace.notice)
        elif clear_notice and not self.busy:
            self.set_notice("")

    def search_changed(self):
        self.workspace.query = self.search_input.text()
        self.workspace.status_filter = self.status_filter.currentData()
        self.render_protocol_rows()

    def sort_protocols(self, column):
        if not 1 <= column <= 4:
            return
        workspace = self.workspace
        workspace.sort_descending = workspace.sort_column == column and not workspace.sort_descending
        workspace.sort_column = column
        self.render_protocol_rows()
        self.tabs.save()

    def render_protocol_rows(self, *, restore_view=False):
        horizontal, vertical = self.source.horizontalScrollBar(), self.source.verticalScrollBar()
        if restore_view:
            chosen_path = self.workspace.selected
            position = self.workspace.scroll
            self.source.clearSelection()
            self.source.setCurrentIndex(QModelIndex())
        else:
            chosen = selected(self.source)
            chosen_path = chosen.path if chosen else None
            position = horizontal.value(), vertical.value()
        rows = []
        query = self.workspace.query.strip().casefold()
        _, statuses = STATUS_FILTERS[self.workspace.status_filter]
        for protocol in self.workspace.protocols:
            if not self.workspace.matches_query(protocol, query):
                continue
            state = self.state(protocol)
            if statuses and state not in statuses:
                continue
            rows.append((protocol, ("", protocol.number or protocol.path.name, protocol.reader_name,
                                    self.instrument_count(protocol), state)))
        column = self.workspace.sort_column
        header = self.source.horizontalHeader()
        if column is not None:
            def sort_key(row):
                value = row[1][column]
                if column == 3:
                    return value is None, value or 0
                if column == 1:
                    return tuple(int(part) if i % 2 else part for i, part in enumerate(re.split(r"([0-9]+)", value.casefold())))
                return value.casefold()

            descending = self.workspace.sort_descending
            rows.sort(key=sort_key, reverse=descending)
            header.setSortIndicator(column, Qt.SortOrder.DescendingOrder if descending else Qt.SortOrder.AscendingOrder)
        header.setSortIndicatorShown(column is not None)
        reset = self.source_model.update(rows)
        self.empty.setText("Протоколы по заданным условиям не найдены" if self.workspace.protocols else
                           "Добавьте протоколы Excel или перетащите их сюда.")
        self.empty.setVisible(not rows)
        self.source.setVisible(bool(rows))
        if (reset or restore_view) and chosen_path:
            for row, (protocol, _) in enumerate(rows):
                if protocol.path == chosen_path:
                    self.source.selectRow(row)
                    break
            else:
                self.source.clearSelection()
                self.source.setCurrentIndex(QModelIndex())
        if reset or restore_view:
            horizontal.setValue(position[0])
            vertical.setValue(position[1])
        self.update_marks()

    @staticmethod
    def instrument_count(protocol):
        if protocol.declared is not None:
            return protocol.declared
        return len(protocol.instruments) if protocol.instruments else None

    def open_row(self, index):
        if index.isValid() and index.column() != 0:
            self.open_protocol(self.source_model.rows[index.row()][0])

    def open_selected(self):
        if self.source.selectionModel().hasSelection():
            self.open_protocol(selected(self.source))

    def open_protocol(self, protocol):
        if protocol is not None and not self.busy and self.pages.currentWidget() is self.protocol_page:
            self.pages.push(ProtocolPage(self, protocol))

    def leave_settings(self):
        if self.settings_page is None or not self.settings_page.dirty():
            return True
        return message(self, "Настройки", "Выйти без сохранения изменений?", ask=True,
                       confirm_text="Выйти без сохранения", cancel_text="Остаться")

    def set_section(self, page, control):
        self.pages.show_root(page)
        for nav in self.navigation:
            nav.setChecked(nav is control)
        if self.settings_page is not None and page is not self.settings_page:
            self.pages.removeWidget(self.settings_page)
            self.settings_page.deleteLater()
            self.settings_page = None

    def may_switch(self):
        if self.source_open_task is not None or not self.leave_settings():
            for nav in self.navigation:
                nav.setChecked(nav is self.section_button())
            return False
        return True

    def section_button(self):
        root = self.pages.trail[0] if self.pages.trail else self.pages.currentWidget()
        if root is self.settings_page:
            return self.settings_btn
        return self.history_btn if root is self.history_page else self.protocols_btn

    def cancel_settings(self):
        self.set_section(self.protocol_page, self.protocols_btn)

    def show_protocols(self):
        if self.may_switch():
            self.set_section(self.protocol_page, self.protocols_btn)

    def laboratory_settings(self):
        if self.settings_page is not None:
            self.settings_btn.setChecked(True)
            return
        if self.may_switch():
            self.settings_page = SettingsPage(self, self.storage)
            self.pages.add_root(self.settings_page)
            self.set_section(self.settings_page, self.settings_btn)

    def show_history(self):
        if self.may_switch():
            if self.history_page is None:
                self.history_page = HistoryPage(self, self.storage, self.schema)
                self.pages.add_root(self.history_page)
            self.set_section(self.history_page, self.history_btn)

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
            self.start_registry_checks(retry=(self.workspace.requests, self.workspace.type_numbers), after_check=self.save_xml)
        elif self.export_ready_action.isEnabled():
            self.set_notice("Для общего XML должны быть готовы все протоколы. Можно отдельно выгрузить готовые через меню.")

    def export_ready_xml(self):
        if self.busy:
            return
        self.recheck()
        workspace = self.workspace
        candidates = tuple(p for p in workspace.protocols if workspace.ready(p))
        if not candidates:
            self.set_notice("Нет полностью готовых протоколов для выгрузки.")
            return
        self.begin_xml("Проверяем исходные файлы готовых протоколов…")

        def checked(_, error):
            if isinstance(error, StaleSources):
                self.mark_sources(error.issues)
            elif error is not None:
                self.finish_xml(error)
                return
            self.recheck()
            protocols = tuple(p for p in candidates if workspace.ready(p))
            if not protocols:
                self.finish_xml()
                self.set_notice("После проверки исходных файлов готовых протоколов нет. Уточните замечания и нажмите «Перепроверить».")
                return
            plan = ExportPlan.create(workspace, protocols, ready_only=True)
            if plan.excluded and not confirm_export_plan(self, plan):
                self.finish_xml()
                return
            self.prepare_xml(plan)

        self.start_xml_task(lambda _: check_content(candidates), checked)

    def begin_xml(self, notice):
        self.exporting = True
        self.expiry_timer.stop()
        self.render()
        self.set_notice(notice)

    def save_xml(self, destination=None, *, alternate_folder=None, refresh_after_dialog=True, repeat_approval=None):
        if not self.can_export:
            return
        plan = ExportPlan.create(self.workspace, self.workspace.protocols)
        self.begin_xml("Проверяем исходные файлы Excel и готовим XML…")
        self.prepare_xml(plan, destination, alternate_folder=alternate_folder, refresh_after_dialog=refresh_after_dialog,
                         repeat_approval=repeat_approval)

    def prepare_xml(self, plan, destination=None, *, alternate_folder=None, refresh_after_dialog=True,
                    repeat_approval=None):
        workspace = self.tabs.workspaces[plan.workspace_id]
        self.set_notice("Готовим XML…" if plan.ready_only else "Проверяем исходные файлы Excel и готовим XML…")

        def prepare(_):
            if not plan.ready_only:
                check_content(plan.sources)
            elif self.online and not plan.registry_current(self.registry):
                raise RegistryExpired()
            packets = format_packets(plan.results, self.schema)
            key = plan.approval_key(packets)
            matches = [] if key == repeat_approval else plan.previous_exports(packets, self.storage, self.schema.hash)
            return packets, key, matches

        def prepared(value, error):
            issues = self.plan_file_issues(workspace, plan)
            if error is not None or issues:
                self.finish_xml(error or StaleSources(issues), plan=plan)
                return
            packets, key, matches = value
            approved = repeat_approval if key == repeat_approval else None
            if matches:
                if not confirm_repeat_export(self, matches):
                    self.finish_xml()
                    self.set_notice("Выгрузка отменена.")
                    return
                if self.online and not plan.registry_current(self.registry):
                    self.finish_xml(RegistryExpired(), plan=plan)
                    return
                approved = key
            self.select_xml_output(workspace, plan, packets, destination, alternate_folder, refresh_after_dialog,
                                   approved)

        self.start_xml_task(prepare, prepared)

    @staticmethod
    def plan_file_issues(workspace, plan):
        return {p.path: workspace.file_issues[p.path] for p in plan.protocols if p.path in workspace.file_issues}

    def start_xml_task(self, operation, completed):
        self.set_notice("")
        self.activity.update_progress("Формирование XML")
        task = self.xml_thread = FileTask(operation, self)
        task.workspace_id = self.workspace.id
        self.xml_callback = completed
        task.finished.connect(self.xml_task_finished)
        task.start()

    def xml_task_finished(self):
        task, self.xml_thread = self.xml_thread, None
        assert task.workspace_id == self.workspace.id
        completed, self.xml_callback = self.xml_callback, None
        task.deleteLater()
        self.activity.hide()
        completed(task.value, task.error)

    def xml_stem(self, protocols):
        name = protocols[0].number if len(protocols) == 1 else ""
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
        if not self.online or not any(self.registry.pending(self.workspace.requests, self.workspace.type_numbers)):
            return False
        if refresh_after_dialog:
            self.start_registry_checks(after_check=resume)
        else:
            self.recheck()
            self.set_notice("Срок проверки сведений ФИФ ОЕИ истёк. Нажмите «Сформировать XML» ещё раз.")
        return True

    def select_xml_output(self, workspace, plan, packets, destination, alternate_folder, refresh_after_dialog,
                          repeat_approval):
        stem = self.xml_stem(plan.protocols)
        try:
            automatic, configured_folder = self.storage.xml_output()
            if not automatic and (destination is None or len(destination[0]) != len(packets)):
                destination = self.choose_destination(stem, len(packets))
        except (OSError, sqlite3.Error) as exc:
            self.finish_xml(exc)
            return
        if not automatic and destination is None:
            self.finish_xml()
            return
        if issues := self.plan_file_issues(workspace, plan):
            self.finish_xml(StaleSources(issues), plan=plan)
            return

        def commit(folder=None):
            def resume():
                self.save_xml(destination, alternate_folder=folder, refresh_after_dialog=False,
                              repeat_approval=repeat_approval)

            def expired():
                return self.online and not plan.registry_current(self.registry)

            def registry_expired():
                if plan.ready_only:
                    self.finish_xml(RegistryExpired(), plan=plan)
                else:
                    self.finish_xml()
                    self.defer_stale_export(resume, refresh_after_dialog)

            if expired():
                registry_expired()
                return

            def check_registry():
                if expired():
                    raise RegistryExpired()

            def write(_):
                verified = {}

                def freshness_check():
                    if issues := self.plan_file_issues(workspace, plan):
                        raise StaleSources(issues)
                    check_registry()

                def before_publish():
                    freshness_check()
                    verified.update(check_content(plan.sources))
                    freshness_check()

                def before_audit():
                    check_stamps(verified)
                    freshness_check()

                target = (folder if folder is not None else Path(configured_folder)) if automatic else None
                if automatic and not target.is_absolute():
                    raise OSError("Не указана папка автоматического сохранения.")
                for attempt in range(3 if automatic else 1):
                    paths, overwrite = (automatic_paths(target, stem, len(packets)), None) if automatic else destination
                    try:
                        return export(packets, self.schema, paths, self.storage, f"Сеанс Windows: {getuser()}",
                                      overwrite=overwrite, before_publish=before_publish, before_audit=before_audit,
                                      excluded=tuple(asdict(item) for item in plan.excluded), ready_only=plan.ready_only)
                    except FileExistsError:
                        if not automatic or attempt == 2:
                            raise

            def completed(files, error):
                if isinstance(error, RegistryExpired):
                    registry_expired()
                elif isinstance(error, RollbackError):
                    self.finish_xml(error)
                elif isinstance(error, OSError) and automatic and folder is None:
                    logging.warning("Не удалось сохранить XML в настроенную папку", exc_info=error)
                    if message(self, "Сохранение XML",
                               f"Не удалось сохранить XML в настроенную папку. Проверьте доступ и свободное место.\n"
                               f"{configured_folder}\n\nВыбрать другую папку для этой выгрузки?",
                               ask=True, confirm_text="Выбрать папку…"):
                        chosen = QFileDialog.getExistingDirectory(self, "Папка для этой выгрузки", str(self.output_folder()))
                        if chosen:
                            commit(Path(chosen))
                            return
                    self.finish_xml()
                    self.set_notice("XML не сохранён.")
                else:
                    self.finish_xml(error, files, manual=not automatic, plan=plan)

            self.set_notice("Проверяем актуальность исходных файлов и сохраняем XML…")
            self.start_xml_task(write, completed)

        commit(alternate_folder)

    def finish_xml(self, error=None, files=None, *, manual=False, plan=None):
        self.exporting = False
        self.recheck(inputs_checked=True, restore_view=True)
        if isinstance(error, StaleSources):
            self.reject_stale_export(error.issues, ready_only=bool(plan and plan.ready_only))
        elif isinstance(error, RegistryExpired):
            self.set_notice("XML не сформирован. Истёк срок проверки включённых сведений ФИФ ОЕИ. Нажмите «Перепроверить».")
        elif isinstance(error, ValueError):
            logging.error("Ошибка проверки формата XML", exc_info=error)
            message(self, "Проверка формата XML", str(error), error=True)
        elif isinstance(error, RollbackError):
            message(self, "Сохранение XML", str(error), error=True)
        elif error is not None:
            logging.error("Ошибка формирования XML", exc_info=error)
            message(self, "Сохранение XML", "Не удалось сохранить XML. Проверьте права доступа и свободное место.", error=True)
        elif files:
            if self.history_page is not None:
                self.history_page.refresh()
            self.report_saved_xml(files, manual, plan)

    def reject_stale_export(self, issues, *, ready_only=False):
        self.mark_sources(issues)
        logging.info("Формирование XML остановлено: изменились или недоступны исходные файлы (%d)", len(issues))
        retry = " Затем запустите выгрузку снова." if ready_only else ""
        self.set_notice("XML не сформирован. Исходные файлы изменились или недоступны. Нажмите «Перепроверить»." + retry)

    def report_saved_xml(self, files, manual, plan):
        if manual:
            try:
                self.storage.set_setting("output_folder", str(files[0].parent))
            except sqlite3.Error:
                logging.exception("Не удалось запомнить папку ручного сохранения")
        suffix = f" из {len(plan.protocols)} протоколов · исключено {len(plan.excluded)}" if plan.ready_only else ""
        if len(files) > 1:
            suffix += f" · файлов {len(files)}"
        folder = files[0].parent
        text = f"XML сохранён: {len(plan.results)} записей{suffix}"
        if len(files) == 1:
            text += f" · файлов 1 · {files[0].name}"
        self.workspace.saved_output = folder, text
        self.workspace.output_result = text
        self.set_notice("")
        self.pdf.show_workspace(self.workspace.id)
