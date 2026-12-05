from copy import deepcopy
import logging
import sqlite3

from PySide6.QtCore import QSignalBlocker, Qt
from PySide6.QtGui import QColor, QPainter
from PySide6.QtWidgets import QFrame, QHBoxLayout, QInputDialog, QMenu, QTabBar, QToolButton

from ..storage import encode
from ..workspace import SESSION_SETTING, Workspace, restore_session, session_data
from .common import message, selected
from .style import BORDER, CANVAS


DEFAULT_TAB_TITLE = "Новая вкладка"


class WorkspaceTabLine(QFrame):
    def __init__(self, bar):
        super().__init__()
        self.bar = bar
        self.setFixedHeight(1)
        bar.currentChanged.connect(lambda *_: self.update())
        bar.tabMoved.connect(lambda *_: self.update())

    def paintEvent(self, event):
        painter = QPainter(self)
        painter.fillRect(self.rect(), QColor(BORDER))
        if self.bar.currentIndex() >= 0:
            tab = self.bar.tabRect(self.bar.currentIndex())
            bound = min((child.x() for child in self.bar.findChildren(QToolButton) if child.isVisible()),
                        default=self.bar.width()) if self.bar.width() < self.bar.sizeHint().width() else self.bar.width()
            left = max(0, tab.left()) + self.bar.x()
            right = min(bound, tab.right() - 2) + self.bar.x()
            if right > left:
                painter.fillRect(left, 0, right - left, 1, QColor(CANVAS))


class WorkspaceTabBar(QTabBar):
    def __init__(self, plus):
        super().__init__()
        self.plus = plus
        self.setObjectName("workspaceTabBar")

    def tabLayoutChange(self):
        super().tabLayoutChange()
        self.align_plus()

    def showEvent(self, event):
        super().showEvent(event)
        self.align_plus()

    def align_plus(self):
        if self.count():
            height = self.tabRect(0).height()
            if height > 0:
                self.plus.setFixedSize(height, height)


class WorkspaceTabs:
    def __init__(self, window):
        self.window = window
        self.workspaces, self.active = self.load()
        self.layout = QHBoxLayout()
        self.layout.setSpacing(4)
        self.plus = QToolButton()
        self.plus.setText("+")
        self.plus.setObjectName("newWorkspaceTab")
        self.plus.setAccessibleName("Создать вкладку")
        self.plus.setToolTip("Создать вкладку")
        self.plus.clicked.connect(lambda: self.new_tab())
        self.bar = WorkspaceTabBar(self.plus)
        self.line = WorkspaceTabLine(self.bar)
        self.bar.setExpanding(False)
        self.bar.setUsesScrollButtons(True)
        self.bar.setDrawBase(False)
        self.bar.setElideMode(Qt.TextElideMode.ElideRight)
        self.bar.setMovable(True)
        self.bar.setTabsClosable(True)
        self.bar.setAccessibleName("Рабочие вкладки")
        self.bar.setContextMenuPolicy(Qt.ContextMenuPolicy.CustomContextMenu)
        for workspace in self.workspaces.values():
            self.add_tab(workspace)
        self.bar.setCurrentIndex(self.index(self.active.id))
        self.bar.currentChanged.connect(self.select_tab)
        self.bar.tabCloseRequested.connect(self.close_tab)
        self.bar.tabMoved.connect(lambda *_: self.save())
        self.bar.customContextMenuRequested.connect(self.tab_menu)
        self.bar.tabBarDoubleClicked.connect(self.rename_tab)
        self.layout.addWidget(self.bar, alignment=Qt.AlignmentFlag.AlignBottom)
        self.layout.addWidget(self.plus, alignment=Qt.AlignmentFlag.AlignBottom)
        self.layout.addStretch(1)

    def load(self):
        try:
            if raw := self.window.storage.setting(SESSION_SETTING):
                workspaces, active_id = restore_session(raw)
                return workspaces, workspaces[active_id]
        except (sqlite3.Error, ValueError, RecursionError):
            logging.exception("Не удалось восстановить рабочую сессию")
        workspace = Workspace(DEFAULT_TAB_TITLE)
        return {workspace.id: workspace}, workspace

    def capture(self):
        table = self.window.source
        self.active.marks = self.window.source_model.marked_paths.copy()
        protocol = selected(table)
        self.active.selected = protocol.path if protocol else None
        self.active.scroll = (table.horizontalScrollBar().value(), table.verticalScrollBar().value())

    def ordered(self):
        return [self.workspaces[self.bar.tabData(i)] for i in range(self.bar.count())]

    def save(self, *, capture=True):
        if capture:
            self.capture()
        try:
            self.window.storage.set_setting(SESSION_SETTING, encode(session_data(self.ordered(), self.active.id)))
        except sqlite3.Error:
            logging.exception("Не удалось сохранить рабочую сессию")

    @property
    def locked(self):
        return self.window.busy or self.window.pdf.busy

    def update_controls(self):
        unlocked = not self.locked
        self.plus.setEnabled(unlocked)
        self.bar.setEnabled(unlocked)

    def index(self, identifier):
        return next(i for i in range(self.bar.count()) if self.bar.tabData(i) == identifier)

    def add_tab(self, workspace):
        index = self.bar.addTab(workspace.title)
        self.bar.setTabData(index, workspace.id)
        self.bar.setTabToolTip(index, workspace.title)
        return index

    def new_tab(self):
        if self.locked:
            return
        used = {tab.title for tab in self.workspaces.values()}
        title = DEFAULT_TAB_TITLE
        suffix = 2
        while title in used:
            title = f"{DEFAULT_TAB_TITLE} {suffix}"
            suffix += 1
        workspace = Workspace(title)
        self.workspaces[workspace.id] = workspace
        self.bar.setCurrentIndex(self.add_tab(workspace))

    def select_tab(self, index):
        if index < 0 or self.bar.tabData(index) == self.active.id:
            return
        if self.locked:
            with QSignalBlocker(self.bar):
                self.bar.setCurrentIndex(self.index(self.active.id))
            return
        self.capture()
        self.activate(self.workspaces[self.bar.tabData(index)])

    def activate(self, workspace):
        self.active = workspace
        self.window.recheck(restore_view=True)
        self.window.pdf.show_workspace(workspace.id)
        self.save(capture=False)

    def close_tab(self, index):
        if self.locked or not 0 <= index < self.bar.count():
            return
        identifier = self.bar.tabData(index)
        workspace = self.workspaces[identifier]
        if workspace.protocols and not message(
            self.window, "Закрыть вкладку", f"Закрыть вкладку «{workspace.title}» и убрать её протоколы из рабочего списка?",
            ask=True, confirm_text="Закрыть вкладку",
        ):
            return
        self.capture()
        with QSignalBlocker(self.bar):
            self.bar.removeTab(self.index(identifier))
            del self.workspaces[identifier]
            self.window.pdf.batches.pop(identifier, None)
            if not self.workspaces:
                empty = Workspace(DEFAULT_TAB_TITLE)
                self.workspaces[empty.id] = empty
                self.add_tab(empty)
        if workspace is self.active:
            self.activate(self.workspaces[self.bar.tabData(self.bar.currentIndex())])
        else:
            self.save(capture=False)

    def rename_tab(self, index):
        if self.locked or not 0 <= index < self.bar.count():
            return
        workspace = self.workspaces[self.bar.tabData(index)]
        title, accepted = QInputDialog.getText(self.window, "Переименовать вкладку", "Название вкладки", text=workspace.title)
        if accepted and (title := title.strip()) and title != workspace.title:
            workspace.title = title
            index = self.index(workspace.id)
            self.bar.setTabText(index, title)
            self.bar.setTabToolTip(index, title)
            self.save()

    def tab_menu(self, position):
        if self.locked or (index := self.bar.tabAt(position)) < 0:
            return
        menu = QMenu(self.bar)
        menu.addAction("Переименовать…", lambda: self.rename_tab(index))
        menu.addAction("Закрыть вкладку", lambda: self.close_tab(index))
        menu.exec(self.bar.mapToGlobal(position))
        menu.deleteLater()

    def protocol_menu(self, position):
        if self.locked or not self.window.source_model.visible_marks() or len(self.workspaces) < 2:
            return
        table = self.window.source
        menu = QMenu(table)
        for label, move in (("Переместить во вкладку", True), ("Копировать во вкладку", False)):
            targets = menu.addMenu(label)
            for index, workspace in enumerate(self.ordered(), 1):
                if workspace is not self.active:
                    targets.addAction(f"{index}. {workspace.title}",
                                      lambda checked=False, target=workspace.id, move=move: self.transfer(target, move=move))
        menu.exec(table.viewport().mapToGlobal(position))
        menu.deleteLater()

    def transfer(self, target_id, *, move):
        target = self.workspaces.get(target_id)
        if self.locked or target is None or target is self.active:
            return
        self.capture()
        visible_marks = self.window.source_model.visible_marks()
        source = self.active
        target_paths = {p.path for p in target.protocols}
        target_digests = {p.digest for p in target.protocols if p.digest}
        accepted = set()
        duplicates = 0
        for protocol in source.protocols:
            if protocol.path not in visible_marks:
                continue
            if protocol.path in target_paths or protocol.digest and protocol.digest in target_digests:
                duplicates += 1
                continue
            target.protocols.append(protocol if move else deepcopy(protocol))
            target_paths.add(protocol.path)
            if protocol.digest:
                target_digests.add(protocol.digest)
            if issue := source.file_issues.get(protocol.path):
                target.file_issues[protocol.path] = issue
            accepted.add(protocol.path)
        if accepted:
            self.window.refresh_workspace(target)
            if move:
                source.remove(accepted)
                self.window.source_model.marked_paths.difference_update(accepted)
                self.window.recheck()
            self.save()
        title = "Перемещено" if move else "Скопировано"
        self.window.set_notice(f"{title} протоколов: {len(accepted)} · Уже есть в целевой вкладке: {duplicates}.")
