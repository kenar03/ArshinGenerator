import os
from pathlib import Path
import sys

from PySide6.QtGui import QFontDatabase
from PySide6.QtWidgets import QApplication


def application():
    os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")
    app = QApplication.instance() or QApplication([])
    if sys.platform == "win32" and app.platformName() == "offscreen" and not QFontDatabase.families():
        # Плагин offscreen на Windows может запускаться с полностью пустым каталогом шрифтов.
        fonts = Path(os.environ["SystemRoot"]) / "Fonts"
        for filename in ("segoeui.ttf", "seguisb.ttf", "segoeuib.ttf"):
            QFontDatabase.addApplicationFont(str(fonts / filename))
    return app
