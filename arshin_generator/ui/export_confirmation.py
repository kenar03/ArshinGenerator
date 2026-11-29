from PySide6.QtWidgets import QDialog, QDialogButtonBox, QPlainTextEdit, QVBoxLayout

from .common import apply_dialog_icon, fit_window, label


def confirm_export_plan(parent, plan):
    dialog = QDialog(parent)
    apply_dialog_icon(dialog)
    dialog.setWindowTitle("Выгрузка готовых протоколов")
    layout = QVBoxLayout(dialog)
    count = len(plan.protocols)
    excluded = len(plan.excluded)
    unknown = sum(item.instruments is None for item in plan.excluded)
    known = sum(item.instruments or 0 for item in plan.excluded)
    summary = (f"Протоколов к выгрузке: {count} из {count + excluded}\n"
               f"Приборов к выгрузке: {len(plan.results)}\nИсключено протоколов: {excluded}")
    if unknown:
        if known:
            summary += f"\nИзвестное число приборов в исключённых протоколах: {known}"
        summary += f"\nКоличество приборов не подтверждено в {unknown} искл. протоколах."
    else:
        summary += f"\nПриборов в исключённых протоколах: {known}"
    layout.addWidget(label(summary))
    details = QPlainTextEdit()
    details.setReadOnly(True)
    details.setAccessibleName("Исключённые протоколы и причины")
    details.setPlainText("\n".join(f"{item.protocol} ({item.source}) — {item.reason}" for item in plan.excluded))
    layout.addWidget(details)
    layout.addWidget(label("Исключённые протоколы останутся в текущей вкладке."))
    buttons = QDialogButtonBox(QDialogButtonBox.StandardButton.Cancel)
    cancel = buttons.button(QDialogButtonBox.StandardButton.Cancel)
    cancel.setText("Отмена")
    action = buttons.addButton("Сформировать XML", QDialogButtonBox.ButtonRole.AcceptRole)
    action.setAutoDefault(False)
    cancel.setDefault(True)
    buttons.accepted.connect(dialog.accept)
    buttons.rejected.connect(dialog.reject)
    layout.addWidget(buttons)
    fit_window(dialog, 620, 365)
    try:
        return dialog.exec() == QDialog.DialogCode.Accepted
    finally:
        dialog.deleteLater()
