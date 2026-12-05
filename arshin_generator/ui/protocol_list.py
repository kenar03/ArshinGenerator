from PySide6.QtCore import QEvent, Qt, Signal, QSize
from PySide6.QtGui import QColor, QIcon, QPainter, QPixmap
from PySide6.QtWidgets import QCheckBox, QHeaderView, QStyle, QStyledItemDelegate, QStyleOptionViewItem

from .common import TableModel
from ..domain import CHECKING, CORRECTION, ERROR, READY, RECHECK, REVIEW, UNSUPPORTED, UNVERIFIED
from .style import ACCENT, ERROR_TEXT, MUTED, PDF_ACCENT, WARNING

STATUS_COLORS = {READY: PDF_ACCENT, CORRECTION: ERROR_TEXT, ERROR: ERROR_TEXT, UNSUPPORTED: ERROR_TEXT,
                 REVIEW: WARNING, RECHECK: WARNING, CHECKING: ACCENT, UNVERIFIED: MUTED}


def status_icon(color):
    pixmap = QPixmap(18, 18)
    pixmap.setDevicePixelRatio(2)
    pixmap.fill(Qt.GlobalColor.transparent)
    painter = QPainter(pixmap)
    painter.setRenderHint(QPainter.RenderHint.Antialiasing)
    painter.setPen(Qt.PenStyle.NoPen)
    painter.setBrush(QColor(color))
    painter.drawEllipse(1, 1, 7, 7)
    painter.end()
    return QIcon(pixmap)

ALIGNMENTS = (Qt.AlignmentFlag.AlignHCenter, Qt.AlignmentFlag.AlignLeft, Qt.AlignmentFlag.AlignLeft,
              Qt.AlignmentFlag.AlignHCenter, Qt.AlignmentFlag.AlignHCenter)
STATUS_FILTERS = {
    "": ("Все протоколы", ()),
    "ready": ("Готовые", (READY,)),
    "errors": ("С ошибками", (CORRECTION, ERROR, UNSUPPORTED, REVIEW)),
    "recheck": ("Требуют повторной проверки", (RECHECK, CHECKING)),
    "unverified": ("Не удалось проверить", (UNVERIFIED,)),
}


class ProtocolTableModel(TableModel):
    marks_changed = Signal()

    def __init__(self, headers, parent=None):
        super().__init__(headers, parent)
        self.marked_paths = set()
        self.status_icons = {state: status_icon(color) for state, color in STATUS_COLORS.items()}

    def update(self, rows):
        paths = [protocol.path for protocol, _ in rows]
        if paths == [protocol.path for protocol, _ in self.rows]:
            changed = [index for index, ((_, old), (_, new)) in enumerate(zip(self.rows, rows)) if old != new]
            self.rows = rows
            for index in changed:
                self.dataChanged.emit(self.index(index, 0), self.index(index, len(self.headers) - 1))
            return False
        super().update(rows)
        return True

    def set_marks(self, paths):
        self.marked_paths = set(paths)
        if self.rows:
            self.dataChanged.emit(self.index(0, 0), self.index(len(self.rows) - 1, 0),
                                  [Qt.ItemDataRole.CheckStateRole])

    def data(self, index, role):
        if index.isValid() and role == Qt.ItemDataRole.TextAlignmentRole:
            return ALIGNMENTS[index.column()] | Qt.AlignmentFlag.AlignVCenter
        if index.isValid() and index.column() == 0:
            if role == Qt.ItemDataRole.CheckStateRole:
                return (Qt.CheckState.Checked if self.rows[index.row()][0].path in self.marked_paths
                        else Qt.CheckState.Unchecked)
            return None
        if index.isValid() and index.column() == 4 and role == Qt.ItemDataRole.DecorationRole:
            return self.status_icons.get(self.rows[index.row()][1][4])
        return super().data(index, role)


    def headerData(self, section, orientation, role):
        if orientation == Qt.Orientation.Horizontal and role == Qt.ItemDataRole.TextAlignmentRole:
            return ALIGNMENTS[section] | Qt.AlignmentFlag.AlignVCenter
        return super().headerData(section, orientation, role)

    def flags(self, index):
        flags = super().flags(index)
        if index.isValid() and index.column() == 0:
            flags |= Qt.ItemFlag.ItemIsUserCheckable
        return flags

    def setData(self, index, value, role=Qt.ItemDataRole.EditRole):
        if not index.isValid() or index.column() != 0 or role != Qt.ItemDataRole.CheckStateRole:
            return False
        path = self.rows[index.row()][0].path
        if value in (Qt.CheckState.Checked, Qt.CheckState.Checked.value):
            self.marked_paths.add(path)
        else:
            self.marked_paths.discard(path)
        self.dataChanged.emit(index, index, [role])
        self.marks_changed.emit()
        return True

    def set_all_checked(self, checked):
        visible = {protocol.path for protocol, _ in self.rows}
        if checked:
            self.marked_paths.update(visible)
        else:
            self.marked_paths.difference_update(visible)
        if self.rows:
            self.dataChanged.emit(self.index(0, 0), self.index(len(self.rows) - 1, 0),
                                  [Qt.ItemDataRole.CheckStateRole])
        self.marks_changed.emit()

    def all_check_state(self):
        count = len(self.visible_marks())
        if not count:
            return Qt.CheckState.Unchecked
        return (Qt.CheckState.Checked if count == len(self.rows)
                else Qt.CheckState.PartiallyChecked)

    def visible_marks(self):
        return {protocol.path for protocol, _ in self.rows if protocol.path in self.marked_paths}


class ProtocolStatusDelegate(QStyledItemDelegate):
    def initStyleOption(self, option, index):
        super().initStyleOption(option, index)
        option.decorationSize = QSize(9, 9)
        option.decorationPosition = QStyleOptionViewItem.Position.Left
        option.displayAlignment = Qt.AlignmentFlag.AlignLeft | Qt.AlignmentFlag.AlignVCenter


class SelectAllCheckBox(QCheckBox):
    def nextCheckState(self):
        self.setCheckState(Qt.CheckState.Unchecked if self.checkState() == Qt.CheckState.Checked
                           else Qt.CheckState.Checked)


class ProtocolHeader(QHeaderView):
    def __init__(self, parent):
        super().__init__(Qt.Orientation.Horizontal, parent)
        self.setObjectName("protocolHeader")
        self.select_all = SelectAllCheckBox(self.viewport())
        self.select_all.setTristate(True)
        self.select_all.setAccessibleName("Выбрать все")
        self.select_all.setToolTip("Выбрать все")
        self.select_all.setFixedSize(self.select_all.sizeHint())
        self.geometriesChanged.connect(self.place_checkbox)
        self.sectionResized.connect(self.place_checkbox)
        parent.horizontalScrollBar().valueChanged.connect(self.place_checkbox)

    def place_checkbox(self, *_):
        margin = (self.sectionSize(0) - self.select_all.width()) // 2
        top = (self.height() - self.select_all.height()) // 2
        self.select_all.move(self.sectionViewportPosition(0) + margin, top)


class ProtocolCheckDelegate(QStyledItemDelegate):
    def check_options(self, option, index):
        item = QStyleOptionViewItem(option)
        self.initStyleOption(item, index)
        style = self.parent().style()
        rect = style.subElementRect(QStyle.SubElement.SE_ItemViewItemCheckIndicator, item, item.widget)
        return item, style, rect

    def paint(self, painter, option, index):
        item, style, rect = self.check_options(option, index)
        item.features &= ~QStyleOptionViewItem.ViewItemFeature.HasCheckIndicator
        style.drawControl(QStyle.ControlElement.CE_ItemViewItem, item, painter, item.widget)
        rect.moveCenter(item.rect.center())
        item.rect = rect
        item.state |= QStyle.StateFlag.State_On if item.checkState == Qt.CheckState.Checked else QStyle.StateFlag.State_Off
        style.drawPrimitive(QStyle.PrimitiveElement.PE_IndicatorItemViewItemCheck, item, painter, item.widget)

    def editorEvent(self, event, model, option, index):
        if event.type() in (QEvent.Type.MouseButtonPress, QEvent.Type.MouseButtonRelease, QEvent.Type.MouseButtonDblClick):
            item, _, rect = self.check_options(option, index)
            option = QStyleOptionViewItem(option)
            option.rect = option.rect.translated(item.rect.center() - rect.center())
        return super().editorEvent(event, model, option, index)
