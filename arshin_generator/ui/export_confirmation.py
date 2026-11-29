from PySide6.QtWidgets import QDialog, QDialogButtonBox, QPlainTextEdit, QVBoxLayout

from .common import apply_dialog_icon, export_time, fit_window, label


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
    return confirm(dialog, layout, "Сформировать XML", size=(620, 365))


def confirm_repeat_export(parent, matches):
    dialog = QDialog(parent)
    apply_dialog_icon(dialog)
    dialog.setWindowTitle("Повторная выгрузка")
    layout = QVBoxLayout(dialog)
    layout.addWidget(label("Обнаружены ранее выгруженные результаты поверки.", "heading"))
    layout.addWidget(label(f"Протоколов с совпадениями: {len(matches)} · "
                           f"Приборов с совпадениями: {sum(item.matched for item in matches)}"))
    lines = []
    for item in matches:
        text = (f"{item.protocol} — ранее выгружены {item.matched} из {item.total} приборов.\n"
                f"{item.source}")
        if item.latest:
            text += f"\nПоследняя совпадающая выгрузка: {export_time(item.latest)}."
        if item.identical:
            text += f"\nСовпадают все реквизиты записи XML у {item.identical} из {item.matched} приборов."
        lines.append(text)
    details = QPlainTextEdit()
    details.setReadOnly(True)
    details.setAccessibleName("Протоколы с ранее выгруженными результатами")
    details.setPlainText("\n\n".join(lines))
    layout.addWidget(details, 1)
    layout.addWidget(label("Найденные приборы ранее включались в XML, сформированные в этой программе. "
                           "Сведениями об их фактической публикации в «АРШИНЕ» программа не располагает."))
    return confirm(dialog, layout, "Продолжить выгрузку", size=(650, 405))


def confirm(dialog, layout, action_text, *, size):
    buttons = QDialogButtonBox(QDialogButtonBox.StandardButton.Cancel)
    cancel = buttons.button(QDialogButtonBox.StandardButton.Cancel)
    cancel.setText("Отмена")
    action = buttons.addButton(action_text, QDialogButtonBox.ButtonRole.AcceptRole)
    action.setAutoDefault(False)
    cancel.setDefault(True)
    buttons.accepted.connect(dialog.accept)
    buttons.rejected.connect(dialog.reject)
    layout.addWidget(buttons)
    fit_window(dialog, *size)
    try:
        return dialog.exec() == QDialog.DialogCode.Accepted
    finally:
        dialog.deleteLater()
