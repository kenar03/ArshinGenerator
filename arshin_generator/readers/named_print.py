from ..domain import PdfError
from .named_protocol import checked_serials, integer, text


def named_value(book, name):
    return book.Names(f"Protocol_{name}").RefersToRange.Value2


def saved_serials(book, limit):
    raw = named_value(book, "SerialInput")
    # Value2 возвращает числа даже для целочисленного значения как Double.
    if type(raw) is float and raw.is_integer():
        raw = int(raw)
    declared = integer(named_value(book, "Count"), limit)
    cached = [value for (value,) in named_value(book, "Serials")]
    try:
        if len(cached) != limit:
            raise ValueError("Неверный размер диапазона Protocol_Serials.")
        return checked_serials(raw, named_value(book, "DateCode"), declared, named_value(book, "SerialCount"),
                               named_value(book, "SerialsValid"), cached, limit)
    except ValueError as exc:
        reason = str(exc) if "Protocol_" not in str(exc) else "Нарушена структура списка заводских номеров."
        raise PdfError(reason) from exc


def verify_number(book, report, source, *addresses):
    number = text(named_value(book, "DisplayNumber"))
    if not number or number != source.stem or "!!!!!" in number or any(
        text(report.Range(address).Value2).partition("№")[2].strip() != number for address in addresses
    ):
        raise PdfError("Номер протокола не совпадает с именем книги или заголовками отчёта. Проверьте Таблицы!D1.")


def unprotect_report(report):
    # Экземпляр Excel открыл книгу только для чтения и закроет её без сохранения.
    if report.ProtectContents:
        report.Unprotect()


def page_breaks(report):
    breaks = report.HPageBreaks
    return [breaks.Item(i) for i in range(1, breaks.Count + 1)]
