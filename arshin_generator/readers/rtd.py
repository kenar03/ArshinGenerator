from collections import defaultdict
from datetime import date, datetime
import logging
from math import isfinite
import re

from ..dates import expiry_before_anniversary
from ..domain import Datum, ElementReading, Equipment, Instrument, Protocol
from ..normalization import DASHES, VISUAL, family_prefix, serial, serial_list, validate_serial
from ..public_registry import TYPE_NUMBER
from .equipment import catalog_fields, equipment_item, marked_equipment
from .named_protocol import FORMAT_NAME, check_conclusions, condition, matrix as _matrix, sign
from .rtd_print import prepare_pdf

VERSION = "rtd-v1"
DISPLAY_NAME = "ТСП/ТСМ"
PASS = "СООТВЕТСТВУЕТ"
FAIL = "НЕ СООТВЕТСТВУЕТ"
DATA_LAST_ROW = 1001
MEASUREMENT_LAST_ROW = 2034
MEASUREMENT_COLUMNS = (2, 3, 6, 7, 8, 9)


# Confirmed composition of the designation for this type. Registry lookup is independent.

MODELS_BY_TYPE = {
    "56560-14": {
        "ТСП": {
            "0193", "0193М", "0196", "0196Б", "0196М", "0196БМ", "0395", "0397",
            "1193", "1193М", "1195", "1195М", "1293", "1393",
        },
        "ТСМ": {
            "0193", "0193М", "0196", "0196Б", "0196М", "0196БМ", "0395", "1193", "1193М", "1293", "1393",
        },
    },
    "49258-12": {family: {f"{index:02d}" for index in range(1, 8)} for family in ("ТСП", "ТСМ")},
    "32458-11": {"ТСП": {"0595"}, "ТСМ": {"0595"}},
}

EXPLOSION_PROTECTION = {"ex", "ех"}


def _component(value: str) -> str:
    value = re.sub(r"^[\s\-‐‑–—−]+|[\s\-‐‑–—−]+$", "", value)
    return re.sub(r"\s*([-/])\s*", r"\1", value)


def _modification(type_number: str, model: str, execution: str, ex: str) -> tuple[str, str]:
    model, execution, ex = (_component(value) for value in (model, execution, ex))
    if not model:
        return "", "Укажите модель в листе «Таблицы», ячейка A27."
    if ex and ex.casefold() not in EXPLOSION_PROTECTION:
        return "", (f"Взрывозащита «{ex}» в Таблицы!C27 не распознана. "
                    "Сверьте обозначение с паспортом СИ. Поддерживаются Ex и Ех.")
    if not TYPE_NUMBER.fullmatch(type_number):
        return "", ""
    models = MODELS_BY_TYPE.get(type_number)
    if models is None:
        return "", (f"Для типа «{type_number}» и модели «{model}» нет подтверждённого правила модификации. "
                    "Сверьте Таблицы!L27 и A27 с паспортом СИ.")
    family, _, code = family_prefix(model.translate(DASHES)).upper().partition("-")
    family = {"TCП": "ТСП", "TCM": "ТСМ"}.get(family.translate(VISUAL), family)
    code = code.replace("M", "М")
    if code not in models.get(family, ()):
        return "", (f"Модель «{model}» не поддерживается для типа «{type_number}». "
                    "Сверьте Таблицы!A27 и L27 с паспортом СИ.")
    # РЭД is a customer designation only for this documented execution of ТСП-0193.
    if type_number == "56560-14" and (family, code) == ("ТСП", "0193") and execution in {"17М/РЭД", "17M/РЭД"}:
        execution = execution.removesuffix("/РЭД")
    marking = model
    if execution:
        marking += execution if execution.startswith("/") else f"-{execution}"
    return (f"{marking}-{ex}" if ex else marking), ""


def confirmed_rtd_modification(type_number: str, model: str, execution: str, ex: str) -> str:
    return _modification(type_number, model, execution, ex)[0]


def _conclusion(text: str) -> str:
    if re.match(r"^(?:заключение:\s*(?:си\s+)?)?не годн(?:ы|ен|а)\b", text, re.I):
        return "fail"
    if re.match(r"^(?:заключение:\s*(?:си\s+)?)?годн(?:ы|ен|а)\b", text, re.I):
        return "pass"
    return ""


def _text(value) -> str:
    return "" if value is None else str(value).strip()


def _present(value) -> str:
    text = _text(value)
    return "" if not text or re.fullmatch(r"[-–—]+", text) or text.startswith("#") else text


def matches(book) -> bool:
    required = {"Таблицы", "Отчёт", "Данные", "Списки", "Эталоны", "Оборудование"}
    if not required.issubset(book.sheetnames) or (
        {FORMAT_NAME, "Protocol_SerialInput", "Protocol_Serials"} & book.defined_names.keys()
        or _text(book["Данные"]["AA13"].value)
        or _text(book["Таблицы"]["J2"].value) == "Код даты (при наличии)"
    ):
        return False
    t = _matrix(book["Таблицы"], 34, 12)
    d = _matrix(book["Данные"], 1, 9)[1]
    return (
        "Заводские номера" == _text(t[2][0])
        and "Схема соединения" == _text(t[26][7])
        and "Кол-во" == _text(t[26][9])
        and "Серийный №" == _text(t[34][0])
        and tuple(_text(d[i]) for i in (0, 1, 2, 6, 8))
        == ("Блок", "Прибор №", "ЧЭ №", "Номер с кодом", "Статус ЧЭ")
        and _text(book["Отчёт"]["A32"].value) == "Методика поверки:"
        and _text(book["Эталоны"]["G1"].value) == "Поверен до"
        and _text(book["Оборудование"]["E1"].value) == "Строка для протокола"
    )


def _condition(value, unit: str) -> str:
    return condition(_present(value), unit)


def _sign(value) -> bool | None:
    return sign(value)


def _catalog_label(text: str) -> str:
    return " ".join(re.sub(r"\s*№\s*", " № ", text).split())


def _equipment_labels(number, name, factory):
    if number and name and factory:
        return (f"{number} {name} № {factory}", f"г/р № {number} {name} № {factory}", f"{number} {name} {factory}")
    return ()


def _legacy_equipment(protocol, t, catalog):
    lookup = defaultdict(set)
    labels = defaultdict(set)
    for r, row in enumerate(catalog[2:], 2):
        fields = catalog_fields(row)
        entry = (*fields, r)
        if label := _present(row[4]):
            lookup[label].add(entry)
            labels[_catalog_label(label)].add(entry)
        local_id, factory, name, _ = fields
        for alias in _equipment_labels(local_id, name, factory):
            labels[_catalog_label(alias)].add(entry)
    result = []
    for r in range(10, 19):
        text = _present(t[r][0])
        if not text:
            continue
        matches = lookup.get(text) or labels.get(_catalog_label(text), set())
        identities = {entry[:4] for entry in matches}
        source = f"Таблицы!A{r}"
        if len(identities) == 1:
            catalog_rows = sorted(k for *_, k in matches)
            source += " / " + ", ".join(f"Оборудование!A{k}:E{k}" for k in catalog_rows)
            cells = ", ".join(f"Оборудование!D{k}" for k in catalog_rows)
            result.append(equipment_item(protocol, text, source, next(iter(identities)), cells))
        else:
            result.append(Equipment(text, source))
    return result


def _extended_report_rows(report):
    # The appendix and its column titles distinguish report contents from equipment list text.
    appendix = next((r for r, row in enumerate(report[35:], 35)
                     if _text(row[0]).casefold().startswith("приложение к протоколу поверки")), 0)
    if not appendix:
        return 0, 0, 0
    results = next((r for r in range(appendix - 1, 34, -1)
                    if _text(report[r][0]).casefold().startswith("результаты поверки:")), 0)
    conclusion = next((r for r in range(results + 1, appendix)
                       if _text(report[r][0]).casefold().startswith("заключение:")), 0) if results else 0
    measurements = next((r for r in range(appendix + 1, len(report))
                         if _text(report[r][0]) == "№"
                         and _text(report[r][2]).replace(" ", "").casefold() in {"т,°с", "т,°c"}
                         and _text(report[r][3]).casefold().startswith("rэт")), 0)
    return results, conclusion, measurements - 1 if measurements else 0


def read(book, protocol: Protocol) -> None:
    protocol.measurement_hint = "Проверьте измерения на листе «Таблицы» и сохраните книгу."
    data = _matrix(book["Данные"], DATA_LAST_ROW, 12)
    t = _matrix(book["Таблицы"], MEASUREMENT_LAST_ROW, 12)
    catalog = _matrix(book["Оборудование"], 301, 6)
    modern = _text(catalog[1][5]).casefold() == "используется"
    report = _matrix(book["Отчёт"], 420 if modern else 61, 10)
    results_row, conclusion_row, marking_row = _extended_report_rows(report) if modern else (0, 45, 61)
    conclusion_cell = f"Отчёт!A{conclusion_row or 336}"
    protocol.number = _present(t[1][3])
    protocol.evidence = _present(report[conclusion_row][0]) if conclusion_row else ""
    protocol.conclusion = _text(t[19][2]).casefold()
    protocol.report_outcome = _conclusion(protocol.evidence)
    protocol.conclusion_outcome = _conclusion(protocol.conclusion)
    declared = t[27][9]
    if type(declared) is int and 1 <= declared <= 1000:
        protocol.declared = declared
    else:
        protocol.issues.append("Укажите положительное целое количество приборов в Таблицы!J27.")
    if not protocol.number or "!!!!!" in protocol.number:
        protocol.issues.append("Нет номера готового протокола (Таблицы!D1). Сохраните завершённую книгу в Excel.")
    if protocol.number and protocol.number not in _text(report[20][0]):
        protocol.issues.append("Номер протокола отличается от номера в отчёте. Сверьте заголовок и сохраните книгу в Excel.")
        protocol.report_outcome = ""
    scheme = _text(t[27][7]).casefold().replace("x", "х").replace("×", "х")
    if scheme in {"2", "3", "4", "2х2", "2х3", "2х4"}:
        protocol.elements = 2 if "х" in scheme else 1
    else:
        protocol.issues.append("Укажите поддерживаемую схему соединения в Таблицы!H27.")
    if protocol.declared and protocol.elements and protocol.declared * protocol.elements > DATA_LAST_ROW - 1:
        protocol.issues.append("Слишком много приборов для выбранной схемы соединения. Проверьте количество и схему.")

    def put(key, value, source, raw=None):
        protocol.fields[key] = Datum(value, source, _text(value if raw is None else raw))

    raw_date = t[24][1]
    actual = raw_date.date() if isinstance(raw_date, datetime) else raw_date
    put("verification_date", actual.isoformat() if type(actual) is date else None, "Таблицы!B24", raw_date)
    put("type_number", _present(t[27][11]), "Таблицы!L27", t[27][11])
    kind = _text(t[1][1]).casefold()
    put("verification_type", {"первичной": "1", "первичная": "1",
                              "периодической": "2", "периодическая": "2"}.get(kind), "Таблицы!B1", kind)
    if protocol.fields["verification_type"].value == "1" and type(actual) is date:
        put("manufacture_year", f"{actual.year:04d}", "Предполагаемый год из Таблицы!B24")
    put("method", " ".join(_present(report[33][0]).split()), "Отчёт!A33", report[33][0])
    put("owner", _present(report[24][9]), "Отчёт!J24")
    put("metrologist", _present(t[23][1]), "Таблицы!B23")
    put("sticker", _present(t[20][1]), "Таблицы!B20", t[20][1])
    put("sign_mi", _sign(t[21][1]), "Таблицы!B21", t[21][1])
    put("sign_pass", _sign(t[22][1]), "Таблицы!B22", t[22][1])
    put("reasons", _present(t[20][5]), "Таблицы!F20")
    for r, key, unit in [(5, "temperature", "°C"), (6, "pressure", "кПа"),
                         (7, "humidity", "%"), (8, "other", "В")]:
        put(key, _condition(t[r][1], unit), f"Таблицы!B{r}", t[r][1])
    model, execution, ex, length = (_present(v) for v in t[27][:4])
    full = _present(report[marking_row][0]) if marking_row else ""
    put("marking", full or " / ".join(v for v in (model, execution, ex, length) if v),
        f"Отчёт!A{marking_row}" if full else "Таблицы!A27:D27")
    put("wiring", scheme, "Таблицы!H27")
    put("interval", _present(t[27][10]), "Таблицы!K27")
    component_issues = []
    for column, key, caption, raw in zip("ABC", ("model", "execution", "explosion_protection"),
                                         ("Модель", "Исполнение", "Взрывозащита"), t[27][:3]):
        put(key, _component(_present(raw)), f"Таблицы!{column}27", raw)
        if _text(raw).startswith("#"):
            component_issues.append(f"{caption} в Таблицы!{column}27 содержит ошибку Excel «{_text(raw)}».")
    interval = protocol.fields["interval"].value
    if not re.fullmatch(r"[1-9][0-9]*", interval):
        protocol.issues.append("Укажите межповерочный интервал в полных годах (Таблицы, K27).")
    elif type(actual) is date:
        try:
            if len(interval) > 4:
                raise ValueError("МПИ выводит дату окончания за допустимый диапазон дат.")
            expiry = expiry_before_anniversary(actual, int(interval))
            put("valid_date", expiry.isoformat(), "Таблицы!B24 и K27 · дата поверки + МПИ − 1 день")
        except ValueError as exc:
            protocol.issues.append(f"{exc} Проверьте дату поверки и межповерочный интервал.")
    put("serial_list", _present(t[19][1]), "Таблицы!B19 / D2:G4")
    put("aggregate", _present(t[19][2]), f"Таблицы!C19 / {conclusion_cell}")
    if results_row:
        put("report_results", _present(report[results_row][0]), f"Отчёт!A{results_row}")
    put("equipment_list", None, "Оборудование!F2:F301" if modern else "Таблицы!A10:A18")
    type_number = protocol.fields["type_number"].value
    if component_issues:
        modification, modification_issue = "", " ".join((*component_issues, "Исправьте ячейки и сохраните книгу."))
    else:
        modification, modification_issue = _modification(type_number, model, execution, ex)
    protocol.modification_issue = modification_issue
    if modification_issue:
        logging.warning("Модификация Excel [%s]: Таблицы!L27=%r, A27=%r, B27=%r, C27=%r. Причина: %r",
                        protocol.digest[:12], _text(t[27][11])[:128], _text(t[27][0])[:128],
                        _text(t[27][1])[:128], _text(t[27][2])[:128], modification_issue[:300])
    put("modification", modification, "Таблицы!A27:C27", " / ".join(part for part in (model, execution, ex) if part))
    if modern:
        protocol.equipment = marked_equipment(protocol, catalog)
    else:
        protocol.equipment = _legacy_equipment(protocol, t, catalog)
        for row in range(10, 19):
            if _text(t[row][0]).startswith("#"):
                protocol.issues.append(f"Ошибка Excel в строке средства поверки Таблицы!A{row}.")
    points = 1 if _text(t[27][6]).upper() in {"C", "С"} else 2
    _instruments(protocol, t, data, points)
    check_rtd_conclusions(protocol, f"Таблицы!C19 и {conclusion_cell}")


def check_rtd_conclusions(protocol, source):
    if check_conclusions(protocol, source):
        for instrument in protocol.instruments:
            if instrument.outcome:
                instrument.problem_kind = "conclusion"


def _source_ranges(t, declared):
    zero = _text(t[2][8]).casefold()
    single = declared == 1 and _text(t[2][3]) and not _text(t[2][5])
    if not single and zero not in {"да", "нет"}:
        return None
    names, ranges = [], []
    width = 3 if zero == "да" else 0
    for index, row in enumerate(t[2:5]):
        start, end, suffix = row[3], row[5], _text(row[6])
        if start is None and end is None and not suffix:
            continue
        if single and index == 0:
            end = start  # The template stores the numeric part in D2 and the suffix in G2.
        if type(start) is not int or type(end) is not int or not 0 <= start <= end:
            raise ValueError("Уточните границы диапазонов заводских номеров в протоколе.")
        if len(names) + end - start + 1 > DATA_LAST_ROW - 1:
            raise ValueError("Диапазоны заводских номеров превышают вместимость протокола.")
        formatted = [f"{number:0{width}d}{suffix}" for number in range(start, end + 1)]
        ranges.append(formatted[0] if start == end else f"{formatted[0]}-{formatted[-1]}")
        names.extend(serial(number) for number in formatted)
    return (names, ", ".join(ranges)) if names else None


def _instruments(protocol: Protocol, t: list, data: list, points: int, named_serials=None) -> None:
    named = named_serials is not None
    by_index = defaultdict(list)
    malformed = []
    invalid_measurements = set()
    for r, row in enumerate(data[2:], 2):
        block, index, part, entry, suffix, padded, combined, _, status = row[:9]
        raw = _text(combined)
        split_number = _text(padded) + _text(suffix)
        number = ""
        try:
            if raw and isinstance(combined, str):
                if named:
                    validate_serial(raw)
                    number = raw
                else:
                    number = serial(raw)
            if split_number and split_number != raw:
                validate_serial(split_number)
        except ValueError as exc:
            if not protocol.serial_issue:
                protocol.serial_issue = f"{exc} Проверьте заводские номера на листе «Данные»."
            number = ""
        if named and protocol.elements:
            expected_index, expected_part = divmod(r - 2, protocol.elements)
            if expected_index < len(named_serials):
                expected = (r - 1, expected_index, expected_part + 1, named_serials[expected_index])
                digits = _text(padded)
                if ((block, index, part, combined) != expected or type(entry) not in (int, float)
                        or not re.fullmatch(r"[0-9]{1,15}", digits) or entry != int(digits)):
                    malformed.append(r)
                    continue
            elif entry not in ("", None) or combined not in ("", None):
                malformed.append(r)
                continue
        if entry in ("", None) and combined in ("", None):
            continue
        if type(index) is not int or type(part) is not int:
            malformed.append(r)
            continue
        first = 35 + (r - 2) * 2
        rows = t[first:first + points]
        if not number or raw != split_number:
            malformed.append(r)
        values = tuple(tuple(line[c] for c in MEASUREMENT_COLUMNS) for line in rows)
        measured = len(values) == points and (points != 1 or values[0][0] == 0) and all(
            type(value) in (int, float) and isfinite(value) for line in values for value in line
        ) and all(line[-1] >= 0 for line in values)
        source = f"Данные!I{r}, Таблицы!C{first}:J{first + points - 1}"
        if not measured and (
            any(type(line[-1]) in (int, float) and line[-1] < 0 for line in values)
            or any(_invalid_measurement(value) for line in values for value in line)
            or (points == 1 and values and type(values[0][0]) in (int, float) and values[0][0] != 0)
        ):
            invalid_measurements.add(index)
            logging.info("Протокол [%s], СИ %s: некорректные измерения (%s): %r.",
                         protocol.digest[:12], number, source, values)
        by_index[index].append((number, raw, ElementReading(part, _text(status), measured, source,
                                                          values if measured else ())))
    if malformed:
        logging.info("Протокол [%s]: ошибочные номера или индексы ЧЭ в строках «Данные»: %s.",
                     protocol.digest[:12], malformed[:12])
        protocol.issues.append("Не удалось сопоставить номера с измерениями. Проверьте номера и сохраните книгу в Excel.")
    if protocol.declared and set(by_index) != set(range(protocol.declared)):
        protocol.issues.append(f"Указано {protocol.declared} СИ, найдено измерений для {len(by_index)}. "
                               "Проверьте количество приборов и измерения.")
    for index, parts in sorted(by_index.items()):
        numbers = {item[0] for item in parts}
        number = parts[0][0]
        elements = tuple(item[2] for item in parts)
        problem = ""
        problem_kind = ""
        outcome = ""
        if len(numbers) != 1 or len({item[1] for item in parts}) != 1:
            problem = "У чувствительных элементов одного прибора расходятся заводские номера."
        elif sorted(item[2].index for item in parts) != list(range(1, protocol.elements + 1)):
            problem = "Недостающий или повторный чувствительный элемент."
        else:
            mismatched = next((e for e in elements if _status_disagrees(e)), None)
            if index in invalid_measurements and mismatched is None:
                problem = "Некорректные результаты измерений. Проверьте измерения и допуски."
                problem_kind = "invalid"
            elif mismatched:
                logging.info("Протокол [%s], СИ %s: заключение ЧЭ расходится с допусками (%s).",
                             protocol.digest[:12], number, mismatched.source)
                problem = "Результаты измерений не соответствуют заключению. Проверьте измерения и допуски."
                problem_kind = "conclusion"
            elif all(e.complete and e.status in {PASS, FAIL} for e in elements):
                outcome = "fail" if any(e.status == FAIL for e in elements) else "pass"
        source = ", ".join(item.source.split(", ", 1)[0] for item in elements)
        source += " / Protocol_Serials" if named else " / Таблицы!B19"
        if not outcome and not problem_kind:
            if problem:
                problem_kind = "invalid"
            elif all(element.complete for element in elements):
                problem_kind = "conclusion"
                problem = "Не определено заключение. Проверьте заключение в Excel."
            else:
                problem_kind = "incomplete"
        protocol.instruments.append(Instrument(number, parts[0][1], source, elements, problem, outcome, problem_kind))
    if named:
        return
    try:
        source = _source_ranges(t, protocol.declared)
        raw_list = _text(t[19][1])
        if source and re.sub(r"\s+", "", raw_list.lstrip("№")) == re.sub(r"\s+", "", source[1]):
            batch = source[0]
        else:
            batch = serial_list(raw_list)
            if source and batch != source[0]:
                raise ValueError("Диапазоны и итоговый список заводских номеров в Excel различаются.")
        if protocol.declared and len(batch) != protocol.declared:
            raise ValueError(f"Указано {protocol.declared} СИ, в строке партии найдено {len(batch)} номеров.")
        if batch != [item.serial for item in protocol.instruments]:
            raise ValueError("Список партии и номера в сохранённых строках измерений различаются.")
    except ValueError as exc:
        if not protocol.serial_issue:
            protocol.serial_issue = f"{exc} Проверьте заводские номера на листе «Таблицы»."
        if not protocol.instruments and _present(t[19][1]):
            try:
                # The original batch text remains in the serial_list field. Each fallback row has only a parsed number.
                protocol.instruments = [Instrument(n, "", "Таблицы!B19") for n in serial_list(_text(t[19][1]))]
            except ValueError:
                pass


def _invalid_measurement(value):
    if type(value) in (int, float):
        return not isfinite(value)
    # В незаполненных ячейках формулы шаблона могут возвращать «-----».
    return bool(_text(value).strip("-‐‑–—− \t\n\r"))


def _status_disagrees(reading: ElementReading) -> bool:
    if not reading.complete or reading.status not in {PASS, FAIL}:
        return False
    # Compare H/I with the saved tolerance J for each required point.
    within_limits = all(upper <= limit and lower >= -limit
                        for _, _, _, upper, lower, limit in reading.measurements)
    return within_limits != (reading.status == PASS)
