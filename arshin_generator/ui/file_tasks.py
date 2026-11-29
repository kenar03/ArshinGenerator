from PySide6.QtCore import QThread


class FileTask(QThread):
    def __init__(self, operation, parent):
        super().__init__(parent)
        self.operation = operation
        self.value = self.error = None

    def run(self):
        try:
            self.value = self.operation(self.isInterruptionRequested)
        except Exception as exc:
            self.error = exc
