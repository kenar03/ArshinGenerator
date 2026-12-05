from pathlib import Path
from tempfile import TemporaryDirectory
import unittest
from zipfile import ZipFile

from openpyxl import Workbook
from openpyxl.worksheet.table import Table

from arshin_generator.journal import _file_path, journal_file_problem, journal_links


def saved_journal(file, entries):
    book = Workbook()
    sheet = book.active
    sheet.title = "Журнал поверок"
    sheet.append(("Сводка",))
    sheet["A5"], sheet["B5"] = "Статус", "№ Протокола поверки"
    for row, (status, number, href) in enumerate(entries, 6):
        sheet.cell(row, 1, status)
        cell = sheet.cell(row, 2, number)
        if href:
            cell.hyperlink = href
        sheet.row_dimensions[row].hidden = True
    sheet.add_table(Table(displayName="JournalRecords", ref=f"A5:B{sheet.max_row}"))
    sheet.auto_filter.ref = f"A5:B{sheet.max_row}"
    sheet.auto_filter.add_filter_column(0, ["Передан"])
    book.save(file)


class JournalTests(unittest.TestCase):
    def test_reads_saved_links_ignoring_hidden_rows_and_preserves_book(self):
        with TemporaryDirectory() as directory:
            root = Path(directory)
            path = root / "Журнал.xlsx"
            saved_journal(path, [("Обработан", "001", "Книги/Протокол #1.xlsx"),
                                 ("Передан", "002", "Пропустить.xlsx"), ("Обработан", "003", "")])
            before = path.read_bytes()
            first, second = journal_links(path)
            self.assertEqual(first.path, root / "Книги" / "Протокол #1.xlsx")
            self.assertEqual(second.number, "003")
            self.assertIsNone(second.path)
            self.assertEqual(path.read_bytes(), before)

    def test_file_uris_and_unc(self):
        base = r"D:\журнал"
        self.assertEqual(_file_path("file:///C:/Поверки/A%20%23.xlsx", base), r"C:\Поверки\A #.xlsx")
        self.assertEqual(_file_path("file://server/share/A%20B.xlsx", base), r"\\server\share\A B.xlsx")
        self.assertEqual(_file_path(r"file:///\\server\share\A.xlsx", base), r"\\server\share\A.xlsx")
        self.assertEqual(_file_path(r"..\A.xlsx", base), r"D:\A.xlsx")
        with self.assertRaises(ValueError):
            _file_path("https://server/A.xlsx", base)

    def test_uses_workbook_hyperlink_base(self):
        with TemporaryDirectory() as directory:
            root = Path(directory)
            generated, source = root / "Исходный.xlsx", root / "Журнал.xlsx"
            saved_journal(generated, [("Обработан", "001", "Протокол.xlsx")])
            with ZipFile(generated) as original, ZipFile(source, "w") as modified:
                for part in original.namelist():
                    payload = original.read(part)
                    if part == "docProps/app.xml":
                        payload = payload.replace(b"</Properties>", b"<HyperlinkBase>Books</HyperlinkBase></Properties>")
                    modified.writestr(part, payload)
            self.assertEqual(journal_links(source)[0].path, root / "Books" / "Протокол.xlsx")

    def test_denied_or_disconnected_share_is_not_a_missing_book(self):
        self.assertEqual(journal_file_problem(PermissionError()), "Нет доступа")
        disconnected = FileNotFoundError()
        disconnected.winerror = 53
        self.assertEqual(journal_file_problem(disconnected), "Нет доступа")
        self.assertEqual(journal_file_problem(FileNotFoundError()), "Не найдено")
