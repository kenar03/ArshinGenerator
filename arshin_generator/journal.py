from dataclasses import dataclass
from io import BytesIO
import json
import logging
import ntpath
from pathlib import Path
from urllib.parse import unquote
from zipfile import ZipFile

from lxml import etree
from openpyxl import load_workbook
from openpyxl.utils.cell import range_boundaries

from .source_files import stable_source


SETTING = "verification_journal"
FILE_FILTER = "Книги Excel (*.xlsm *.xlsx *.xltm *.xltx)"


def journal_settings(storage):
    try:
        mode, path = json.loads(storage.setting(SETTING) or '["choose", ""]')
        if mode in {"choose", "fixed"} and isinstance(path, str):
            return mode, path
    except (ValueError, TypeError):
        logging.info("Не удалось восстановить настройки журнала.", exc_info=True)
    return "choose", ""


@dataclass(frozen=True)
class JournalLink:
    number: str
    target: str
    path: Path | None


def journal_file_problem(error):
    if isinstance(error, FileNotFoundError) and getattr(error, "winerror", None) in (None, 2, 3):
        return "Не найдено"
    return "Нет доступа"


def _file_path(target, base):
    value = target
    if value[:5].lower() == "file:":
        value = unquote(value[5:]).replace("\\", "/")
        # Excel сохраняет как file://server/share, так и file:///\\server\share.
        if value.startswith("//"):
            stripped = value.lstrip("/")
            value = stripped if ntpath.splitdrive(stripped)[0] else "//" + stripped
    elif "://" in value:
        raise ValueError("Ссылка ведёт не к файлу.")
    else:
        value = unquote(value)
    if not value or "\0" in value or ":" in ntpath.splitdrive(value)[1]:
        raise ValueError("Недопустимый путь к файлу.")
    if ntpath.splitdrive(value)[0] and not ntpath.isabs(value):
        raise ValueError("Путь к файлу должен быть абсолютным.")
    return ntpath.normpath(ntpath.join(base, value))


def journal_links(path):
    # Снимок нужен для чтения гиперссылок и освобождения рабочей книги до импорта.
    with stable_source(path) as (stream, _):
        snapshot = stream.read()
    with ZipFile(BytesIO(snapshot)) as archive:
        base = str(path.parent)
        if "docProps/app.xml" in archive.namelist():
            parser = etree.XMLParser(resolve_entities=False, load_dtd=False, no_network=True)
            properties = etree.fromstring(archive.read("docProps/app.xml"), parser)
            if configured := properties.findtext("{*}HyperlinkBase"):
                base = _file_path(configured.strip(), base)
    book = load_workbook(BytesIO(snapshot), data_only=True, keep_links=False)
    try:
        sheet = book["Журнал поверок"]
        left, header, right, last = range_boundaries(sheet.tables["JournalRecords"].ref)
        headings = {str(cell.value).strip().casefold(): cell.column
                    for cell in sheet[header][left - 1:right]}
        status = headings["статус"]
        number = headings["№ протокола поверки"]
        links = []
        for row in sheet.iter_rows(min_row=header + 1, max_row=last, max_col=max(status, number)):
            if str(row[status - 1].value).strip().casefold() != "обработан":
                continue
            cell = row[number - 1]
            caption = str(cell.value or "").strip() or f"Строка {cell.row}"
            target = (cell.hyperlink.target or "") if cell.hyperlink else ""
            try:
                file = Path(_file_path(target, base))
            except ValueError:
                file = None
            links.append(JournalLink(caption, target, file))
        return links
    finally:
        book.close()
