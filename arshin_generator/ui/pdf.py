from collections import Counter
from dataclasses import dataclass
from pathlib import Path

from PySide6.QtCore import QObject, QThread, Qt, QUrl, Signal
from PySide6.QtGui import QDesktopServices
from PySide6.QtWidgets import QFileDialog, QHBoxLayout, QMenu, QMessageBox, QProgressBar, QToolButton, QWidget

from ..pdf_export import check_folder, create_pdfs, plan_pdf
from ..readers import EXTENSIONS
from .common import apply_dialog_icon, button, label, message


class PdfThread(QThread):
    progress = Signal(object, int, int)
    completed = Signal(object)

    def __init__(self, parent, jobs, replace):
        super().__init__(parent)
        self.jobs = jobs
        self.replace = replace

    def run(self):
        results = create_pdfs(self.jobs, replace_existing=self.replace, progress=self.progress.emit)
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
        self.action = QToolButton()
        self.action.setText("Создать PDF")
        self.action.setObjectName("pdfAction")
        self.arrow = QToolButton()
        self.arrow.setObjectName("pdfMenu")
        self.arrow.setArrowType(Qt.ArrowType.DownArrow)
        self.arrow.setMinimumWidth(18)
        self.arrow.setMaximumWidth(22)
        self.arrow.setAccessibleName("Выбор протоколов для PDF")
        self.arrow.setPopupMode(QToolButton.ToolButtonPopupMode.InstantPopup)
        self.buttons = QHBoxLayout()
        self.buttons.setSpacing(0)
        self.buttons.addWidget(self.action)
        self.buttons.addWidget(self.arrow)
        self.action.clicked.connect(lambda: self.start())
        menu = QMenu(self.arrow)
        menu.addAction("Выбрать файлы…", lambda: self.start(self.window.choose_input_files()))
        menu.addAction("Выбрать папку с протоколами…", self.source_folder)
        self.arrow.setMenu(menu)

        self.footer = QWidget()
        row = QHBoxLayout(self.footer)
        row.setContentsMargins(0, 0, 0, 0)
        self.status = label("")
        row.addWidget(self.status, 1)
        self.progress = QProgressBar()
        self.progress.setFixedWidth(110)
        self.progress.setTextVisible(False)
        self.progress.setAccessibleName("Выполнение экспорта PDF")
        row.addWidget(self.progress)
        self.details = button("Замечания…", self.show_details)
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

    def update_actions(self):
        self.action.setEnabled(bool(self.window.protocols) and not self.busy)
        self.arrow.setEnabled(not self.busy)

    def show_workspace(self, workspace_id):
        batch = self.batches.get(workspace_id)
        self.footer.setVisible(batch is not None)
        if batch is not None:
            self.display_results(batch.results)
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
        self.batches[workspace.id] = BatchResult(folder, [])
        self.details.hide()
        self.open.hide()
        self.progress.setRange(0, len(jobs))
        self.progress.setValue(0)
        self.progress.show()
        self.footer.show()
        self.status.setText("Подготавливаем экспорт PDF…")
        self.update_actions()
        self.thread = PdfThread(self, jobs, replace)
        self.thread.workspace_id = workspace.id
        self.thread.progress.connect(self.show_progress)
        self.thread.completed.connect(self.record_results)
        self.thread.finished.connect(self.finished)
        self.thread.start()

    def show_progress(self, source, index, total):
        self.status.setText(f"Создаётся PDF: {source.name} ({index} из {total})")
        self.progress.setValue(index - 1)

    def record_results(self, results):
        self.batches[self.thread.workspace_id].results = results

    def finished(self):
        assert self.thread.workspace_id == self.window.workspace.id
        self.thread.deleteLater()
        self.thread = None
        self.show_workspace(self.window.workspace.id)
        self.window.tabs.update_controls()

    def display_results(self, results):
        counts = Counter(item.status for item in results)
        self.status.setText(f"Создано PDF: {counts['created']} · Пропущено: {counts['skipped']} · Ошибок: {counts['error']}")
        self.progress.hide()
        self.details.setVisible(bool(counts["error"] or counts["skipped"]))
        self.open.show()

    def show_details(self):
        notes = [f"{item.source.name} — {item.detail}" for item in self.batch.results if item.detail]
        text = "\n".join(notes[:12])
        if len(notes) > 12:
            text += f"\nОстальные замечания ({len(notes) - 12}) указаны в журнале."
        message(self.window, "Результаты создания PDF", text, error=any(item.status == "error" for item in self.batch.results))

    def open_folder(self):
        if self.batch and not QDesktopServices.openUrl(QUrl.fromLocalFile(str(self.batch.folder))):
            message(self.window, "Папка для PDF", "Не удалось открыть папку с результатами.", error=True)
