from ..domain import PdfError
from .named_print import named_value, page_breaks, saved_serials, unprotect_report, verify_number
from .named_protocol import VERIFICATION_KINDS, integer, text
from .tpp import FIRST_CONCLUSION, MAX_DEVICES, MAX_POINTS


FIRST_APPENDIX = 644
FIRST_MEASUREMENT = 659
STABILITY_HEADER = 1857
FIRST_STABILITY = 1860
SIGNATURE = 2464
LAST_ROW = 2467
PAGE_CAPACITY = 2180  # Рабочая высота страницы при масштабе шаблона 32 %.
MANUAL = -4135  # xlPageBreakManual


def _rows(report, first, last):
    return report.Rows(f"{first}:{last}")


def _height(report, first, last):
    return _rows(report, first, last).Height


def _break(report, row):
    report.Rows(row).PageBreak = MANUAL


def _fit_serial_cell(report, first, points):
    cells = report.Range(f"B{first}:D{first + points - 1}")
    merge = report.Range(f"B{first}").MergeArea
    if merge.Rows.Count != points or merge.Columns.Count != 3:
        if merge.MergeCells:
            merge.UnMerge()
        cells.Merge()
    border = cells.Borders(9)  # xlEdgeBottom
    border.LineStyle = 1  # xlContinuous
    border.Weight = 2  # xlThin
    border.ColorIndex = -4105  # xlAutomatic


def _first_pages(report, equipment_count):
    tail = _height(report, 634, FIRST_APPENDIX - 1)
    height = _height(report, 1, 33)
    for row in range(34, 34 + 2 * equipment_count, 2):
        pair = _height(report, row, row + 1)
        if height + pair + (tail if row == 32 + 2 * equipment_count else 0) > PAGE_CAPACITY:
            _break(report, row)
            height = 0
        height += pair
    _break(report, FIRST_APPENDIX)


def _measurements(report, count, points):
    _rows(report, FIRST_APPENDIX, FIRST_MEASUREMENT - 1).Hidden = False
    height = _height(report, FIRST_APPENDIX, FIRST_MEASUREMENT - 1)
    used, limit = 0, 45 // points
    for index in range(count):
        first = FIRST_MEASUREMENT + index * (MAX_POINTS + 2)
        last = first + points - 1
        _fit_serial_cell(report, first, points)
        _rows(report, first, last).Hidden = False
        block = _height(report, first, last)
        if index and (used >= limit or height + block > PAGE_CAPACITY):
            _rows(report, first - 2, first - 1).Hidden = False
            _break(report, first - 2)
            height = _height(report, first - 2, first - 1)
            used, limit = 0, 55 // points
        used += 1
        height += block
    return height


def _summaries(report, count, primary, height):
    conclusion_header = FIRST_CONCLUSION - 3
    last_conclusion = FIRST_CONCLUSION + count - 1
    _rows(report, conclusion_header, last_conclusion).Hidden = False
    _rows(report, SIGNATURE, LAST_ROW).Hidden = False
    signature = _height(report, SIGNATURE, LAST_ROW)
    conclusion = _height(report, conclusion_header, last_conclusion) + signature
    if primary:
        last = FIRST_STABILITY + count - 1
        _rows(report, STABILITY_HEADER, last).Hidden = False
        stability = _height(report, STABILITY_HEADER, last)
        keep = stability + conclusion
        first = _height(report, STABILITY_HEADER, FIRST_STABILITY)
        if height + first > PAGE_CAPACITY or (keep <= PAGE_CAPACITY and height + keep > PAGE_CAPACITY):
            _break(report, STABILITY_HEADER)
            height = 0
        height += _height(report, STABILITY_HEADER, FIRST_STABILITY - 1)
        for row in range(FIRST_STABILITY, last + 1):
            row_height = _height(report, row, row)
            if height + row_height > PAGE_CAPACITY:
                _break(report, row)
                height = 0
            height += row_height

    first = conclusion if conclusion <= PAGE_CAPACITY or count == 1 else _height(report, conclusion_header, FIRST_CONCLUSION)
    if height + first > PAGE_CAPACITY:
        _break(report, conclusion_header)
        height = 0
    heading = _height(report, conclusion_header, FIRST_CONCLUSION - 1)
    height += heading
    group = last_conclusion - min(5, count) + 1
    for row in range(FIRST_CONCLUSION, last_conclusion + 1):
        row_height = _height(report, row, row)
        needed = _height(report, row, last_conclusion) + signature if row in (group, last_conclusion) else row_height
        if height + needed > PAGE_CAPACITY:
            _break(report, conclusion_header if row == FIRST_CONCLUSION else row)
            height = heading if row == FIRST_CONCLUSION else 0
        height += row_height
    return conclusion_header if group == FIRST_CONCLUSION else group


def prepare_pdf(book, source):
    report = book.Worksheets("Отчёт")
    equipment = book.Worksheets("Оборудование")
    verify_number(book, report, source, "A17", "A646")
    serials = saved_serials(book, MAX_DEVICES)
    points = integer(named_value(book, "PointCount"), MAX_POINTS)
    if points is None:
        raise PdfError("Укажите количество измерительных строк от 1 до 10 в Таблицы!L16.")
    kind = VERIFICATION_KINDS.get(text(named_value(book, "VerificationKind")).casefold())
    if not kind:
        raise PdfError("Проверьте вид поверки в Таблицы!I1.")
    flags = equipment.Range("F2:G301").Value2
    selected = sum(flag == "+" for flag, _ in flags)
    if sum(type(index) in (int, float) for _, index in flags) != selected:
        raise PdfError("Выбранные средства поверки отсутствуют в отчёте. Проверьте лист «Оборудование».")
    if text(report.Range("B657").Value2) != "Зав. №" or not text(report.Range("B2362").Value2).startswith("Заключение"):
        raise PdfError("Не найдены измерения или заключения на листе «Отчёт».")
    labels = report.Range(f"E{FIRST_CONCLUSION}:E{FIRST_CONCLUSION + MAX_DEVICES - 1}").Value2
    if [value for (value,) in labels[:len(serials)]] != serials:
        raise PdfError("Номера в заключениях отличаются от списка партии. Проверьте заводские номера в Excel.")

    unprotect_report(report)
    _rows(report, 34, LAST_ROW).Hidden = False
    setup = report.PageSetup
    setup.PrintArea = f"$A$1:$Z${LAST_ROW}"
    setup.PaperSize = 9  # xlPaperA4
    setup.Zoom = 32
    for item in reversed(page_breaks(report)):
        if item.Type == MANUAL:
            item.Delete()
    _rows(report, 34, 633).Hidden = True
    if selected:
        _rows(report, 34, 33 + 2 * selected).Hidden = False
    _rows(report, FIRST_APPENDIX, LAST_ROW).Hidden = True
    serial_summary = text(report.Range("H20").Value2)
    per_line = max(15, round(report.Range("H20:Y20").Width / 28))
    report.Rows(20).RowHeight = min(360, 36 * (1 + len(serial_summary) // per_line))

    _first_pages(report, selected)
    height = _measurements(report, len(serials), points)
    group_start = _summaries(report, len(serials), kind == "1", height)
    actual = [(item.Location.Row, item.Type) for item in page_breaks(report)]
    if any(group_start < row <= LAST_ROW for row, _ in actual):
        # Автоматические разрывы зависят от принтера. Подпись остаётся с последними заключениями.
        for item in reversed(page_breaks(report)):
            if item.Type == MANUAL and group_start < item.Location.Row <= LAST_ROW:
                item.Delete()
        _break(report, group_start)
    for row, _ in actual:
        index, offset = divmod(row - FIRST_MEASUREMENT, MAX_POINTS + 2)
        if 0 < offset < points and 0 <= index < len(serials):
            first = FIRST_MEASUREMENT + index * (MAX_POINTS + 2)
            _rows(report, first - 2, first - 1).Hidden = False
            _break(report, first - 2)
    return ("Отчёт",)
