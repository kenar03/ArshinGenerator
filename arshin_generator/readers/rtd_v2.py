import logging

from ..domain import Datum
from . import rtd
from .equipment import marked_equipment
from .named_protocol import NamedProtocol, check_conclusions, condition, matches_version, matrix, present, text
from .rtd_print import prepare_pdf_v2 as prepare_pdf


VERSION = "TSP_TSM_V2"
DISPLAY_NAME = "ТСП/ТСМ"
MAX_DEVICES = 500
REQUIRED_SHEETS = {"Таблицы", "Отчёт", "Данные", "Оборудование"}


def matches(book):
    return matches_version(book, VERSION, REQUIRED_SHEETS)


def read(book, protocol):
    protocol.measurement_hint = "Проверьте измерения на листе «Таблицы» и сохраните книгу."
    named = NamedProtocol(book, protocol)
    named.read_fields(MAX_DEVICES)
    serials = named.read_serials(MAX_DEVICES)
    named.put("other", "Voltage", lambda v: condition(v, "В"))
    named.put("reasons", "Reasons")
    scheme = named.put("wiring", "Wiring", lambda v: text(v).casefold().replace("x", "х").replace("×", "х"))
    if scheme in {"2", "3", "4", "2х2", "2х3", "2х4"}:
        protocol.elements = 2 if "х" in scheme else 1
    else:
        protocol.issues.append(f"Проверьте схему соединения в {named.field('Wiring')[1]}.")
    model, execution, ex = (
        named.put(key, name, lambda v: rtd._component(present(v)))
        for key, name in (("model", "DeviceModel"), ("execution", "Execution"), ("explosion_protection", "Ex"))
    )
    marking = book["Отчёт"]["A352"].value
    length, length_source = named.field("Length")
    sources = " / ".join(named.field(name)[1] for name in ("DeviceModel", "Execution", "Ex"))
    fallback = " / ".join(part for part in (model, execution, ex, present(length)) if part)
    protocol.fields["marking"] = Datum(rtd._present(marking) or fallback,
                                       "Отчёт!A352" if rtd._present(marking) else f"{sources} / {length_source}")
    modification, protocol.modification_issue = rtd._modification(protocol.fields["type_number"].value,
                                                                  model, execution, ex)
    protocol.fields["modification"] = Datum(modification, sources, " / ".join(filter(None, (model, execution, ex))))

    report = matrix(book["Отчёт"], 353, 1)
    protocol.conclusion = named.put("aggregate", "Conclusion")
    protocol.evidence = rtd._present(report[336][0])
    protocol.report_outcome = rtd._conclusion(protocol.evidence)
    protocol.conclusion_outcome = rtd._conclusion(protocol.conclusion)
    protocol.fields["method"] = Datum(" ".join(rtd._present(report[33][0]).split()), "Отчёт!A33", text(report[33][0]))
    protocol.fields["report_results"] = Datum(rtd._present(report[335][0]), "Отчёт!A335")
    for row in (20, 345):
        if protocol.number and protocol.number != text(report[row][0]).partition("№")[2].strip():
            logging.info("Протокол [%s]: номер расходится с Отчёт!A%s.", protocol.digest[:12], row)
            protocol.issues.append("Номер протокола отличается от номера в отчёте. Сверьте заголовки на листе «Отчёт».")

    catalog = matrix(book["Оборудование"], 301, 6)
    protocol.equipment = marked_equipment(protocol, catalog, strict=True)
    points = 1 if text(named.field("Class")[0]).upper() in {"C", "С"} else 2
    tables = matrix(book["Таблицы"], rtd.MEASUREMENT_LAST_ROW, 12)
    data = matrix(book["Данные"], rtd.DATA_LAST_ROW, 9)
    rtd._instruments(protocol, tables, data, points, named_serials=serials)
    if serials and protocol.elements:
        reserve = 35 + 2 * len(serials) * protocol.elements
        extra = next((row for row in range(reserve, len(tables)) if tables[row][6] not in ("", None)), None)
        if extra is not None:
            protocol.issues.append(f"Есть измерение вне списка партии (Таблицы, G{extra}). Проверьте количество приборов.")
    check_conclusions(protocol, f"{named.field('Conclusion')[1]} и Отчёт!A336")
