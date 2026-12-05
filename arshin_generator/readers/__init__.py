from hashlib import sha256
from io import BytesIO
import logging
from pathlib import Path
from typing import Protocol as ReaderContract

from openpyxl import Workbook, load_workbook

from ..domain import Protocol
from ..source_files import CHANGED, MAX_SOURCE_BYTES, UNAVAILABLE, SourceChanged, absolute_path, path_stamp, stable_source
from . import rtd, rtd_v2, tpp

EXTENSIONS = {".xlsx", ".xlsm", ".xltm", ".xltx"}


class ProtocolReader(ReaderContract):
    VERSION: str
    DISPLAY_NAME: str

    def matches(self, book: Workbook) -> bool: ...

    def read(self, book: Workbook, protocol: Protocol) -> None: ...


READERS: tuple[ProtocolReader, ...] = (rtd, rtd_v2, tpp)


def matching_readers(book):
    return [reader for reader in READERS if reader.matches(book)]


def read_protocol(path: Path) -> Protocol:
    path = absolute_path(path)
    if path.suffix.casefold() not in EXTENSIONS:
        return Protocol(path.absolute(), "", error="Поддерживаются книги Excel XLSM, XLSX, XLTM и XLTX.", unsupported=True)
    protocol = Protocol(path, "")
    try:
        with stable_source(path) as (stream, stamp):
            snapshot = stream.read(MAX_SOURCE_BYTES + 1)
        if len(snapshot) > MAX_SOURCE_BYTES:
            protocol.error = "Книга превышает размер 80 МБ."
            return protocol
        protocol.digest = sha256(snapshot).hexdigest()
        workbook = load_workbook(BytesIO(snapshot), read_only=True, data_only=True, keep_links=False)
        try:
            matches = matching_readers(workbook)
            if len(matches) == 1:
                reader = matches[0]
                protocol.reader = reader.VERSION
                protocol.reader_name = reader.DISPLAY_NAME
                reader.read(workbook, protocol)
                if path_stamp(path) != stamp:
                    raise SourceChanged()
                protocol.source_stamp = stamp
                return protocol
        finally:
            workbook.close()
        protocol.unsupported = True
        if matches:
            names = ", ".join(reader.DISPLAY_NAME for reader in matches)
            protocol.error = f"Книга подходит под несколько форматов ({names}). Проверьте структуру протокола."
        else:
            protocol.error = "Структура книги не соответствует ни одному поддерживаемому формату протокола."
    except SourceChanged:
        logging.warning("Исходный Excel изменился во время чтения: %s", path)
        return Protocol(path, "", error="Файл Excel изменился во время чтения. Нажмите «Перепроверить».",
                        source_problem=CHANGED)
    except OSError as exc:
        logging.warning("Исходный Excel недоступен: %s, код %s", type(exc).__name__, exc.errno)
        return Protocol(path, "", error="Книга недоступна. Проверьте, что файл на месте и доступен для чтения.",
                        source_problem=UNAVAILABLE)
    except Exception as exc:
        logging.error("Ошибка чтения Excel [%s]: %s", protocol.digest[:12], type(exc).__name__)
        protocol.error = "Книга не прочитана. Проверьте формат, доступ к файлу и сохранение в Excel."
    return protocol
