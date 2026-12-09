import logging
from math import isclose
import re

from ..domain import Datum, ElementReading, Instrument
from ..normalization import validate_serial
from .equipment import marked_equipment
from .named_protocol import NamedProtocol, check_conclusions, integer, matches_version, matrix, number, text


VERSION = "TPP_TPR_V1"
DISPLAY_NAME = "ТПП/ТПР"
MAX_DEVICES = 100
MAX_POINTS = 10
FIRST_MEASUREMENT = 20
FIRST_CONCLUSION = 2364
REQUIRED_SHEETS = {"Таблицы", "Отчёт", "Оборудование"}
TYPE_NUMBER = "32632-11"
PASS = "СООТВЕТСТВУЕТ"
FAIL = "НЕ СООТВЕТСТВУЕТ"
MEASUREMENT_HINT = "Проверьте измерения на листе «Таблицы» и сохраните книгу."


def matches(book):
    return matches_version(book, VERSION, REQUIRED_SHEETS)


def prepare_pdf(book, source):
    from .tpp_print import prepare_pdf as prepare

    return prepare(book, source)


def _outcome(value, pattern):
    match = re.match(pattern, text(value), flags=re.IGNORECASE)
    if not match:
        return ""
    return "fail" if match[1] else "pass"


def _reference_family(identifier, name):
    identifier = identifier.upper().replace("№", "").strip()
    tokens = set(re.split(r'[ ,.;:()\[\]/–—"\s-]+', name.upper()))
    ppo = bool(tokens & {"ППО", "PPO"}) or identifier.startswith(("1442.", "1442-"))
    pro = bool(tokens & {"ПРО", "PRO"}) or identifier.startswith(("41201.", "41201-"))
    return "!" if ppo and pro else "ТПП" if ppo else "ТПР" if pro else ""


def _check_equipment(protocol, catalog, family):
    protocol.equipment = marked_equipment(protocol, catalog, strict=True)
    for row, values in enumerate(catalog[2:], 2):
        identifier, name, _, kind, _, flag = map(text, values)
        if flag == "+" and (reference := _reference_family(identifier, name)):
            if reference != family or kind != "Эталон":
                logging.info("Протокол [%s]: несовместимое средство на листе «Оборудование», строка %s.",
                             protocol.digest[:12], row)
                if family in {"ТПП", "ТПР"} and reference in {"ТПП", "ТПР"} and reference != family:
                    protocol.issues.append(f"Для {family} нельзя использовать эталон {'ППО' if reference == 'ТПП' else 'ПРО'}.")
                else:
                    protocol.issues.append("Проверьте тип выбранного эталона на листе «Оборудование».")


def _stability(active, primary):
    value, limit = active[0][11:13]
    required = primary and len(active) >= 2 and active[-2][1] == active[-1][1]
    if not required:
        return (), value in (None, "", "–") and limit in (None, "", "–")
    if not (number(value) and number(limit)):
        return (), False
    expected_value = abs(active[-1][7] - active[-2][7])
    expected_limit = min(active[-2][9], active[-1][9]) / 2
    consistent = (expected_limit > 0 and isclose(value, expected_value, rel_tol=1e-12, abs_tol=1e-12)
                  and isclose(limit, expected_limit, rel_tol=1e-12, abs_tol=1e-12))
    return (value, limit), consistent


def _instrument(index, serial, tables, report, points, primary):
    first = FIRST_MEASUREMENT + index * MAX_POINTS
    conclusion = FIRST_CONCLUSION + index
    source = f"Таблицы!A{first}:M{first + points - 1}, Отчёт!E{conclusion}:H{conclusion}"
    active = tables[first:first + points]
    values = tuple(tuple(row[1:11]) for row in active)
    saved = _outcome(report[conclusion][7], r"^(не\s+)?удовлетворяет\b")
    problem = ""
    problem_kind = ""
    outcome = ""
    complete = all(number(value) for row in values for value in row)
    stability = ()
    saved_numbers = (tables[first][0], report[conclusion][4])
    if saved_numbers != (serial, serial):
        problem = "Номер прибора отличается от списка партии. Проверьте заводские номера в Excel."
        try:
            for value in saved_numbers:
                if isinstance(value, str) and value != serial and value:
                    validate_serial(value)
        except ValueError as exc:
            problem = str(exc)
        problem_kind = "invalid"
    elif not complete:
        if any(value not in (None, "", "-", "–", "—") and not number(value) for row in values for value in row):
            problem = "Некорректные результаты измерений. Проверьте значения на листе «Таблицы»."
            problem_kind = "invalid"
        else:
            problem = "Не завершены измерения. " + MEASUREMENT_HINT
            problem_kind = "incomplete"
    elif any(row[8] < 0 or row[9] < 0 for row in values):
        problem = "Указан отрицательный допуск. Проверьте измерения на листе «Таблицы»."
        problem_kind = "invalid"
    else:
        stability, consistent = _stability(active, primary)
        if not consistent:
            complete = False
            problem = "Результат проверки нестабильности отсутствует или неверен. Проверьте измерения на листе «Таблицы»."
            problem_kind = "invalid"
        else:
            # В заключении шаблона сравниваются отклонение и допуск в мВ (H и J).
            failed = any(abs(row[6]) > row[8] for row in values) or bool(stability and stability[0] > stability[1])
            measured = "fail" if failed else "pass"
            if not saved:
                problem = "Не указано заключение о пригодности. Проверьте лист «Отчёт»."
                problem_kind = "conclusion"
            elif saved != measured:
                problem = "Результаты измерений не соответствуют заключению. Проверьте измерения и лист «Отчёт»."
                problem_kind = "conclusion"
            else:
                outcome = measured
    reading = ElementReading(1, {"pass": PASS, "fail": FAIL}.get(saved, ""), complete, source,
                             (values, stability) if complete else ())
    return Instrument(serial, serial, source, (reading,), problem, outcome, problem_kind)


def read(book, protocol):
    protocol.elements = 1
    protocol.measurement_hint = MEASUREMENT_HINT
    named = NamedProtocol(book, protocol)
    named.read_fields(MAX_DEVICES)
    serials = named.read_serials(MAX_DEVICES)
    model = named.put("model", "DeviceModel")
    execution = named.put("execution", "Execution")
    family = model.upper().partition("-")[0]
    model_source = named.field("DeviceModel")[1]
    execution_source = named.field("Execution")[1]
    registry_source = named.field("Registry")[1]
    modification = ""
    if protocol.fields["type_number"].value != TYPE_NUMBER:
        protocol.modification_issue = f"Для ТПП/ТПР проверьте номер типа 32632-11 в {registry_source}."
    elif not re.fullmatch(r"ТП[ПР]-[0-9]{4}[А-ЯЁA-Z0-9]*", model, re.IGNORECASE):
        protocol.modification_issue = f"Проверьте модель ТПП или ТПР в {model_source}."
    else:
        modification = "-".join(part for part in (model, execution) if part)
    protocol.fields["modification"] = Datum(modification, f"{model_source} и {execution_source}", modification)

    report = matrix(book["Отчёт"], FIRST_CONCLUSION + MAX_DEVICES - 1, 8)
    tables = matrix(book["Таблицы"], FIRST_MEASUREMENT + MAX_DEVICES * MAX_POINTS - 1, 13)
    marking = text(report[19][0])
    protocol.fields["marking"] = Datum(marking, "Отчёт!A19", marking)
    protocol.fields["method"] = Datum(" ".join(text(report[30][0]).split()) if not text(report[30][0]).startswith("#")
                                      else "", "Отчёт!A30", text(report[30][0]))
    protocol.fields["report_results"] = Datum(text(report[634][0]), "Отчёт!A634")
    protocol.conclusion = named.put("aggregate", "Conclusion")
    protocol.evidence = text(report[635][0])
    protocol.conclusion_outcome = _outcome(protocol.conclusion, r"^(не\s*)?год(?:ен|на|ны)\b")
    protocol.report_outcome = _outcome(protocol.evidence, r"^заключение:\s*си\s+(не\s+)?год(?:ен|на|ны)\b")
    for row in (17, 646):
        if protocol.number and protocol.number != text(report[row][0]).partition("№")[2].strip():
            logging.info("Протокол [%s]: номер расходится с Отчёт!A%s.", protocol.digest[:12], row)
            protocol.issues.append("Номер протокола отличается от номера в отчёте. Сверьте заголовки на листе «Отчёт».")

    _check_equipment(protocol, matrix(book["Оборудование"], 301, 6), family)
    points = integer(named.field("PointCount")[0], MAX_POINTS)
    if points is None:
        protocol.issues.append(f"Укажите от 1 до 10 измерительных строк в {named.field('PointCount')[1]}.")
    else:
        primary = protocol.fields["verification_type"].value == "1"
        protocol.instruments = [_instrument(i, serial, tables, report, points, primary)
                                for i, serial in enumerate(serials)]
        for instrument in protocol.instruments:
            if instrument.problem:
                logging.info("Протокол [%s], СИ %s: %s Источник: %s",
                             protocol.digest[:12], instrument.serial, instrument.problem, instrument.source)
        for i in range(len(serials), MAX_DEVICES):
            first, conclusion = FIRST_MEASUREMENT + i * MAX_POINTS, FIRST_CONCLUSION + i
            if any(text(value) for value in (tables[first][0], report[conclusion][4], report[conclusion][7])):
                logging.info("Протокол [%s]: лишний прибор в Таблицы!A%s и Отчёт!E%s:H%s.",
                             protocol.digest[:12], first, conclusion, conclusion)
                protocol.issues.append("В измерениях или отчёте есть прибор вне списка партии. Проверьте заводские номера.")
                break
    check_conclusions(protocol, f"{named.field('Conclusion')[1]} и Отчёт!A635")
