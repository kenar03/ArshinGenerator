from collections import Counter
from dataclasses import dataclass
import logging
from pathlib import Path

from PySide6.QtCore import QObject, QThread, QUrl, Signal
from PySide6.QtGui import QDesktopServices
from PySide6.QtWidgets import QFileDialog, QHBoxLayout, QMessageBox, QWidget

from ..pdf_export import PdfResult, check_folder, create_pdfs, plan_pdf
from ..readers import EXTENSIONS
from .common import apply_dialog_icon, button, label, message
from .operation_progress import OperationProgress
from .split_button import SplitButton


class PdfThread(QThread):
    progress = Signal(object, int, int)
    completed = Signal(object)

    def __init__(self, parent, jobs, replace):
        super().__init__(parent)
        self.jobs = jobs
        self.replace = replace

    def run(self):
        try:
            results = create_pdfs(self.jobs, replace_existing=self.replace, progress=self.progress.emit)
        except Exception:
            logging.exception("Ошибка создания PDF")
            results = [PdfResult(job.source, "error", "Не удалось создать PDF.") for job in self.jobs]
        self.completed.emit(results)


@dataclass
class BatchResult:
    folder: Path
    results: list


class PdfControls(QObject):
    def __init__(self, window):
        super().__init__(window)
        self.window = window
        self.thread = None
        self.selecting = False
        self.batches = {}
        self.button = SplitButton("Создать PDF", lambda: self.start(),
                                  color="pdf", menu_label="Выбор протоколов для PDF")
        self.action = self.button.action
        self.arrow = self.button.arrow
        menu = self.button.menu()
        menu.addAction("Выбрать файлы…", lambda: self.start(self.window.choose_input_files()))
        menu.addAction("Выбрать папку с протоколами…", self.source_folder)

        self.footer = QWidget()
        row = QHBoxLayout(self.footer)
        row.setContentsMargins(0, 0, 0, 0)
        self.result_label = label("")
        row.addWidget(self.result_label, 1)
        self.indicator = OperationProgress()
        self.details = button("Замечания PDF…", self.show_details)
        self.open = button("Открыть папку", self.open_folder)
        row.addWidget(self.details)
        row.addWidget(self.open)
        self.footer.hide()

    def source_folder(self):
        folder = self.window.choose_input_folder()
        if folder:
            try:
                files = sorted(path for path in folder.iterdir() if path.is_file() and
                               path.suffix.casefold() in EXTENSIONS and not path.name.startswith("~$"))
            except OSError:
                message(self.window, "Выбор протоколов", "Не удалось открыть выбранную папку.", error=True)
                return
            if not files:
                message(self.window, "Выбор протоколов", "В папке нет поддерживаемых книг Excel.")
            self.start(files)

    def destination(self):
        configured = self.window.storage.setting("pdf_folder")
        if configured:
            try:
                check_folder(Path(configured))
                return Path(configured)
            except OSError:
                if not message(self.window, "Папка для PDF", "Сохранённая папка для PDF недоступна.",
                               ask=True, confirm_text="Выбрать другую папку…"):
                    return None
        chosen = QFileDialog.getExistingDirectory(self.window, "Папка для сохранения PDF", str(self.window.output_folder()))
        if not chosen:
            return None
        folder = Path(chosen)
        try:
            check_folder(folder)
        except OSError:
            message(self.window, "Папка для PDF", "Не удалось записать файл в выбранную папку. Выберите доступную папку.",
                    error=True)
            return None
        return folder

    def collision_decision(self, jobs):
        existing = sum(job.existing is not None and not job.duplicate for job in jobs)
        duplicates = sum(job.duplicate for job in jobs)
        if not (existing or duplicates):
            return False
        dialog = QMessageBox(self.window)
        apply_dialog_icon(dialog)
        dialog.setWindowTitle("Совпадающие имена PDF")
        text = f"PDF с такими именами уже есть в папке: {existing}." if existing else ""
        if duplicates:
            text = (text + "\n" if text else "") + (
                f"Среди исходников есть совпадающие имена ({duplicates}). Для каждого имени берётся первый файл в списке.")
        dialog.setText(text)
        replace = dialog.addButton("Заменить существующие", QMessageBox.ButtonRole.AcceptRole) if existing else None
        skip = dialog.addButton("Пропустить совпадающие" if existing else "Продолжить", QMessageBox.ButtonRole.AcceptRole)
        dialog.addButton("Отмена", QMessageBox.ButtonRole.RejectRole)
        dialog.setDefaultButton(skip)
        dialog.exec()
        pressed = dialog.clickedButton()
        if pressed is skip:
            return False
        return True if replace is not None and pressed is replace else None

    @property
    def busy(self):
        return self.thread is not None or self.selecting

    @property
    def batch(self):
        return self.batches.get(self.window.workspace.id)

    @property
    def status(self):
        return self.indicator.status if self.thread is not None else self.result_label

    def update_actions(self):
        self.action.setEnabled(bool(self.window.protocols) and not self.busy)
        self.arrow.setEnabled(not self.busy)

    def show_workspace(self, workspace_id):
        workspace = self.window.tabs.workspaces[workspace_id]
        batch = self.batches.get(workspace_id)
        text = workspace.output_result or (self.result_text(batch.results) if batch is not None else "")
        saved = workspace.saved_output
        if saved and saved[1] != text:
            text = f"{text}\nПоследнее сохранение — {saved[1]}"
        self.result_label.setText(text)
        self.open.setVisible(saved is not None)
        self.open.setToolTip(str(saved[0]) if saved else "")
        self.details.setVisible(bool(batch and any(item.status != "created" for item in batch.results)))
        self.footer.setVisible(bool(text))
        self.update_actions()

    def start(self, paths=None):
        if self.busy:
            return
        workspace = self.window.workspace
        self.selecting = True
        self.update_actions()
        self.window.tabs.update_controls()
        try:
            self.start_batch(workspace, paths)
        finally:
            self.selecting = False
            self.update_actions()
            self.window.tabs.update_controls()

    def start_batch(self, workspace, paths):
        if paths is None:
            paths = [protocol.path for protocol in workspace.protocols]
        if not paths or (folder := self.destination()) is None:
            return
        try:
            jobs = plan_pdf(paths, folder)
        except OSError:
            message(self.window, "Папка для PDF", "Не удалось проверить имена файлов в папке назначения.", error=True)
            return
        replace = self.collision_decision(jobs)
        if replace is None:
            return
        if str(folder) != self.window.storage.setting("pdf_folder") and message(
            self.window, "Папка для PDF", "Запомнить эту папку для следующих выгрузок PDF?", ask=True,
            confirm_text="Запомнить папку", cancel_text="Только сейчас",
        ):
            self.window.storage.set_setting("pdf_folder", str(folder))
        self.indicator.update_progress("Создание PDF", 0, len(jobs))
        self.update_actions()
        self.thread = PdfThread(self, jobs, replace)
        self.thread.workspace_id = workspace.id
        self.thread.folder = folder
        self.thread.progress.connect(self.show_progress)
        self.thread.completed.connect(self.record_results)
        self.thread.finished.connect(self.finished)
        self.thread.start()

    def show_progress(self, source, index, total):
        self.indicator.update_progress("Создание PDF", index - 1, total)
        self.indicator.status.setToolTip(source.name)

    def record_results(self, results):
        self.batches[self.thread.workspace_id] = BatchResult(self.thread.folder, results)

    def finished(self):
        assert self.thread.workspace_id == self.window.workspace.id
        self.thread.deleteLater()
        self.thread = None
        self.indicator.hide()
        workspace = self.window.workspace
        batch = self.batch
        workspace.output_result = self.result_text(batch.results)
        if any(item.status == "created" for item in batch.results):
            workspace.saved_output = batch.folder, workspace.output_result
        self.show_workspace(workspace.id)
        self.window.tabs.update_controls()

    @staticmethod
    def result_text(results):
        counts = Counter(item.status for item in results)
        return f"Создано PDF: {counts['created']} · Пропущено: {counts['skipped']} · Ошибок: {counts['error']}"

    def show_details(self):
        notes = [f"{item.source.name} — {item.detail}" for item in self.batch.results if item.detail]
        self.window.show_operation_details("Результаты создания PDF", "\n".join(notes))

    def open_folder(self):
        if saved := self.window.workspace.saved_output:
            folder, _ = saved
            try:
                exists = folder.is_dir()
            except OSError:
                exists = False
            if not exists or not QDesktopServices.openUrl(QUrl.fromLocalFile(str(folder))):
                message(self.window, "Папка с результатами", "Не удалось открыть папку. Проверьте путь и права доступа.",
                        error=True)
