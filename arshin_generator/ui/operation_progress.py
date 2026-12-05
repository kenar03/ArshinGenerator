from PySide6.QtWidgets import QHBoxLayout, QProgressBar, QWidget

from .common import label


class OperationProgress(QWidget):
    def __init__(self):
        super().__init__()
        row = QHBoxLayout(self)
        row.setContentsMargins(0, 0, 0, 0)
        self.status = label("")
        row.addWidget(self.status, 1)
        self.bar = QProgressBar()
        self.bar.setFixedWidth(110)
        self.bar.setTextVisible(False)
        self.bar.setAccessibleName("Выполнение операции")
        row.addWidget(self.bar)
        self.hide()

    def update_progress(self, title, done=0, total=0):
        self.status.setText(f"{title}… {done} из {total}" if total else f"{title}…")
        self.bar.setRange(0, total)
        if total:
            self.bar.setValue(done)
        self.show()
