from datetime import date, datetime
import logging
from math import isfinite
import re

from openpyxl.utils.cell import get_column_letter, range_boundaries

from ..dates import expiry_before_anniversary
from ..domain import Datum
from ..normalization import validate_serial
from .serial_input import serial_input


FORMAT_NAME = "Protocol_FormatVersion"
VERIFICATION_KINDS = {"первичной": "1", "первичная": "1", "периодической": "2", "периодическая": "2"}


def text(value):
    return "" if value is None else str(value).strip()


def _journal_number_key(value):
    # Журнал использует «/» перед годом, а имя файла — дефис.
    separators = str.maketrans("/‐‑–—−\xa0", "------ ")
    return re.sub(r" *- *", "-", text(value).translate(separators)).strip()


def present(value):
    value = text(value)
    return "" if re.fullmatch(r"[-–—]+", value) else value


def condition(value, unit):
    value = text(value)
    return f"{value.replace('.', ',')} {unit}" if re.fullmatch(r"[+-]?[0-9]+(?:[.,][0-9]+)?", value) else ""


def sign(value):
    if type(value) is bool:
        return value
    return {"v": True, "✓": True, "да": True, "-": False, "–": False, "—": False, "нет": False}.get(
        text(value).casefold()
    )


def integer(value, maximum):
    if type(value) is str and (match := re.fullmatch(r"([0-9]{1,8})(?:[.,]0+)?", value.strip())):
        value = int(match[1])
    return int(value) if type(value) in (int, float) and 1 <= value <= maximum and value == int(value) else None


def number(value):
    return type(value) in (int, float) and isfinite(value)


def matrix(sheet, end, columns):
    rows = [()] + list(sheet.iter_rows(max_row=end, max_col=columns, values_only=True))
    rows.extend([(None,) * columns] * (end + 1 - len(rows)))
    return rows


def cell_value(book, name):
    worksheet, address = destination(book, name, single=True)
    return book[worksheet][address]


def destination(book, name, *, single):
    try:
        [(worksheet, address)] = book.defined_names[name].destinations
        left, top, right, bottom = range_boundaries(address)
        if worksheet not in book.sheetnames or None in (left, top, right, bottom):
            raise ValueError
        if single and (left != right or top != bottom):
            raise ValueError
        return worksheet, f"{get_column_letter(left)}{top}" if single else address.replace("$", "")
    except (AttributeError, IndexError, KeyError, TypeError, ValueError):
        raise ValueError(f"Проверьте именованный диапазон {name}.") from None


def matches_version(book, version, required_sheets):
    if not required_sheets.issubset(book.sheetnames):
        return False
    try:
        return cell_value(book, FORMAT_NAME).value == version
    except ValueError:
        return False


def checked_serials(raw, code, declared, count, valid, cached, limit, *, require_ascii=False):
    if require_ascii:
        # Указываем ошибочный номер даже тогда, когда Excel не подтвердил список.
        for value in cached:
            if isinstance(value, str) and value:
                validate_serial(value)
        parsed = serial_input(raw, code, limit)
        for value in parsed:
            validate_serial(value)
    if not (valid is True or type(valid) in (int, float) and valid == 1):
        raise ValueError("Шаблон не подтвердил список заводских номеров. Сохраните книгу в Excel.")
    if not require_ascii:
        parsed = serial_input(raw, code, limit)
    if declared != len(parsed) or integer(count, limit) != len(parsed):
        raise ValueError("Введённое, разобранное и сохранённое количество приборов различаются.")
    if cached[:len(parsed)] != parsed or any(value not in (None, "") for value in cached[len(parsed):]):
        raise ValueError("Введённые и сохранённые заводские номера различаются.")
    return parsed


def check_conclusions(protocol, source):
    report, aggregate = protocol.report_outcome, protocol.conclusion_outcome
    if not report or not aggregate:
        issue = "Не заполнено итоговое заключение."
    elif report != aggregate:
        issue = "Итоговые заключения расходятся."
    elif protocol.instruments and all(item.outcome for item in protocol.instruments):
        measured = "fail" if any(item.outcome == "fail" for item in protocol.instruments) else "pass"
        issue = "Результаты измерений не соответствуют итоговому заключению." if measured != report else ""
    else:
        issue = ""
    if issue:
        logging.info("Протокол [%s]: %s %s", protocol.digest[:12], issue, source)
        protocol.issues.append(issue + " Сверьте заключение на листах «Таблицы» и «Отчёт».")
    return bool(issue)


class NamedProtocol:
    def __init__(self, book, protocol):
        self.book = book
        self.protocol = protocol
        self.cells = {}

    def field(self, name):
        if name not in self.cells:
            full = f"Protocol_{name}"
            try:
                sheet, address = destination(self.book, full, single=True)
                cell = self.book[sheet][address]
                source = f"{sheet}!{address}"
                if cell.data_type == "e":
                    logging.info("Протокол [%s]: %s (%s) содержит %s.",
                                 self.protocol.digest[:12], source, full, cell.value)
                    if name != "Owner":
                        self.protocol.issues.append(f"Исправьте ошибку Excel в ячейке {address} на листе «{sheet}».")
                    value = None
                else:
                    value = cell.value
                self.cells[name] = value, source
            except ValueError as exc:
                logging.info("Протокол [%s]: %s", self.protocol.digest[:12], exc)
                self.protocol.issues.append("Нарушена структура протокола. Проверьте, что книга создана из утверждённого шаблона.")
                self.cells[name] = None, full
        return self.cells[name]

    def put(self, key, name, transform=present):
        raw, source = self.field(name)
        value = transform(raw)
        self.protocol.fields[key] = Datum(value, source, text(raw))
        return value

    def read_fields(self, limit):
        protocol = self.protocol
        protocol.number = present(self.field("DisplayNumber")[0])
        journal_number, _ = self.field("Number")
        if present(journal_number) and _journal_number_key(journal_number) != _journal_number_key(protocol.number):
            logging.info("Протокол [%s]: Protocol_Number=%r, печатный номер=%r.",
                         protocol.digest[:12], journal_number, protocol.number)
            protocol.issues.append("Номер протокола отличается от номера в журнале. Сверьте номер в журнале и имя книги.")
        if not protocol.number or "!!!!!" in protocol.number:
            protocol.issues.append("Нет номера готового протокола. Проверьте " + self.field("DisplayNumber")[1] + ".")
        raw, address = self.field("Count")
        protocol.declared = integer(raw, limit)
        if protocol.declared is None:
            protocol.issues.append(f"Укажите целое количество приборов от 1 до {limit} в {address}.")
        self.put("type_number", "Registry")
        kind = self.put("verification_type", "VerificationKind", lambda v: VERIFICATION_KINDS.get(text(v).casefold()))
        when, origin = self.field("VerificationDate")
        actual = when.date() if isinstance(when, datetime) else when
        actual = actual if type(actual) is date else None
        protocol.fields["verification_date"] = Datum(actual.isoformat() if actual else None, origin, text(when))
        if kind == "1" and actual:
            protocol.fields["manufacture_year"] = Datum(f"{actual.year:04d}", f"Предполагаемый год из {origin}")
        interval = self.put("interval", "Interval")
        if not re.fullmatch(r"[1-9][0-9]{0,3}", interval):
            protocol.issues.append("Не указан межповерочный интервал. Укажите его в полных годах."
                                   if not interval else "Укажите межповерочный интервал в полных годах.")
        elif actual:
            interval_source = self.field("Interval")[1]
            try:
                end = expiry_before_anniversary(actual, int(interval))
                protocol.fields["valid_date"] = Datum(end.isoformat(), f"{origin} и {interval_source} · дата + МПИ − 1 день")
            except ValueError as exc:
                protocol.issues.append(f"{exc} Проверьте {origin} и {interval_source}.")
        for key, name in (("owner", "Owner"), ("metrologist", "Metrologist"), ("sticker", "Sticker")):
            self.put(key, name)
        owner = protocol.fields["owner"]
        if re.fullmatch(r"[-‐‑‒–—−\s]+", owner.value):
            protocol.fields["owner"] = Datum("", owner.source, owner.raw)
        self.put("sign_mi", "SignMi", sign)
        self.put("sign_pass", "SignPass", sign)
        for key, name, unit in (("temperature", "Temperature", "°C"), ("pressure", "Pressure", "кПа"),
                                ("humidity", "Humidity", "%")):
            self.put(key, name, lambda v: condition(v, unit))
        self.put("serial_list", "SerialInput", text)
        protocol.fields["equipment_list"] = Datum(None, "Оборудование!F2:F301")

    def read_serials(self, limit):
        raw, source = self.field("SerialInput")
        code, code_source = self.field("DateCode")
        count, _ = self.field("SerialCount")
        valid, _ = self.field("SerialsValid")
        try:
            sheet, address = destination(self.book, "Protocol_Serials", single=False)
            left, top, right, bottom = range_boundaries(address)
            if left != right or bottom - top + 1 != limit:
                raise ValueError("Неверный размер диапазона Protocol_Serials.")
            cached = [row[0] for row in self.book[sheet].iter_rows(
                min_row=top, max_row=bottom, min_col=left, max_col=right, values_only=True
            )]
            return checked_serials(raw, code, self.protocol.declared, count, valid, cached, limit, require_ascii=True)
        except ValueError as exc:
            logging.info("Протокол [%s]: %s Источники: %s, %s, Protocol_Serials.",
                         self.protocol.digest[:12], exc, source, code_source)
            reason = str(exc) if "Protocol_" not in str(exc) else "Нарушена структура списка заводских номеров."
            self.protocol.serial_issue = reason + " Проверьте номера на листе «Таблицы» и сохраните книгу."
            return []
