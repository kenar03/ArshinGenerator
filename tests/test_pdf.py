from hashlib import sha256
import logging
import os
from pathlib import Path
import sys
from tempfile import TemporaryDirectory
from types import SimpleNamespace
import unittest
from unittest.mock import Mock, patch

from pypdf import PdfWriter

from arshin_generator.domain import PdfError
from arshin_generator.excel_pdf import (BUSY_HRESULTS, CO_E_CLASSSTRING, CO_E_SERVER_EXEC_FAILURE, ExcelSession,
                                        LOST_HRESULTS, PROCESS_TERMINATE_AND_WAIT, REGDB_E_CLASSNOTREG,
                                        RPC_E_CALL_REJECTED, RPC_E_DISCONNECTED, RPC_E_SERVERCALL_RETRYLATER,
                                        RPC_E_SERVERFAULT, RPC_S_CALL_FAILED, RPC_S_SERVER_UNAVAILABLE,
                                        excel_process_handle, excel_registry_info, hresult_of, render_workbook,
                                        stage_failure, user_message, windows_platform)
from arshin_generator.pdf_export import ExcelInterrupted, ExcelUnavailable, create_pdfs, plan_pdf, verify_pdf
from arshin_generator.readers.rtd_print import prepare_pdf
from tests.test_workflow import fixture


def write_pdf(path, *, pages=1):
    with PdfWriter() as writer:
        for _ in range(pages):
            writer.add_blank_page(595, 842)
        writer.write(path)


class BatchTests(unittest.TestCase):
    def setUp(self):
        temporary = TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.root = Path(temporary.name)
        self.destination = self.root / "PDF"
        self.destination.mkdir()

    def book(self, name):
        path = self.root / name
        path.parent.mkdir(parents=True, exist_ok=True)
        fixture(path, "Проверка", "001B6", temperature=None, owner="")
        return path

    def session(self):
        session = Mock()
        session.render.side_effect = lambda _, source, temporary: write_pdf(temporary)
        return session

    def test_batch_same_names_hashes_progress_and_error_continuation(self):
        first = self.book("П-Т1-з2-0260-26.xlsm")
        broken = self.root / "Битая.xlsx"
        broken.write_bytes(b"not a workbook")
        last = self.book("П-Т1-з2-0261-26.xlsx")
        paths = (first, broken, last)
        digests = [sha256(path.read_bytes()).digest() for path in paths]
        session = self.session()
        progress = Mock()
        results = create_pdfs(plan_pdf(paths, self.destination), session_factory=lambda: session, progress=progress)
        self.assertEqual([item.status for item in results], ["created", "error", "created"])
        self.assertEqual([call.args for call in progress.call_args_list], [(p, i, 3) for i, p in enumerate(paths, 1)])
        self.assertEqual({p.name for p in self.destination.iterdir()}, {first.stem + ".pdf", last.stem + ".pdf"})
        self.assertEqual([sha256(path.read_bytes()).digest() for path in paths], digests)
        self.assertEqual([call.args[1] for call in session.render.call_args_list], [first, last])
        session.close.assert_called_once()

    def test_existing_skip_duplicate_and_safe_replacement(self):
        files = [self.book("a/Повтор.xlsx"), self.book("b/Повтор.xlsm"), self.book("Другой.xlsx")]
        existing = self.destination / "Повтор.pdf"
        existing.write_bytes(b"previous report")
        session = self.session()
        jobs = plan_pdf(files, self.destination)
        results = create_pdfs(jobs, session_factory=lambda: session)
        self.assertEqual([item.status for item in results], ["skipped", "skipped", "created"])
        self.assertEqual(existing.read_bytes(), b"previous report")

        def malformed(_, __, target):
            target.write_bytes(b"invalid PDF")

        session.render.side_effect = malformed
        results = create_pdfs(jobs[:2], replace_existing=True, session_factory=lambda: session)
        self.assertEqual([item.status for item in results], ["error", "skipped"])
        self.assertEqual(existing.read_bytes(), b"previous report")

        results = create_pdfs(jobs[:2], replace_existing=True, session_factory=self.session)
        self.assertEqual([item.status for item in results], ["created", "skipped"])
        verify_pdf(existing)

    def test_lost_excel_restarts_and_does_not_stop_following_book(self):
        failed, working = self.book("a.xlsx"), self.book("b.xlsx")
        old, fresh = self.session(), self.session()
        old.render.side_effect = ExcelInterrupted("Excel завис")
        factory = Mock(side_effect=(old, fresh))
        results = create_pdfs(plan_pdf([failed, working], self.destination), session_factory=factory)
        self.assertEqual([item.status for item in results], ["error", "created"])
        old.close.assert_called_once()
        fresh.close.assert_called_once()

    def test_password_unsupported_module_and_unavailable_excel(self):
        plain = self.book("a.xlsx")
        password = self.root / "secret.xlsx"
        password.write_bytes(bytes.fromhex("d0cf11e0a1b11ae1"))
        module = SimpleNamespace(VERSION="different", DISPLAY_NAME="Другой", matches=lambda _: True)
        factory = Mock(side_effect=ExcelUnavailable("Нет Excel"))
        with patch("arshin_generator.readers.READERS", (module,)):
            results = create_pdfs(plan_pdf([password, plain], self.destination), session_factory=factory)
        self.assertIn("паролем", results[0].detail)
        self.assertIn("не поддерживает PDF", results[1].detail)
        factory.assert_not_called()
        self.assertEqual(create_pdfs(plan_pdf([plain], self.destination), session_factory=factory)[0].detail, "Нет Excel")

    def test_pdf_validation_rejects_empty_or_missing_pages(self):
        invalid = self.root / "invalid.pdf"
        invalid.write_bytes(b"")
        with self.assertRaises(PdfError):
            verify_pdf(invalid)
        write_pdf(invalid, pages=0)
        with self.assertRaises(PdfError):
            verify_pdf(invalid)
        write_pdf(invalid, pages=2)
        verify_pdf(invalid)

    def test_unexpected_failure_preserves_completed_jobs_and_marks_the_rest(self):
        first = self.book("a.xlsx")
        second = self.book("b.xlsx")
        third = self.book("c.xlsx")
        jobs = plan_pdf([first, second, third], self.destination)
        session = Mock()

        def render(version, source, temporary):
            if source == first:
                write_pdf(temporary)
            elif source == second:
                raise RuntimeError("внезапный сбой")
            else:
                write_pdf(temporary)

        session.render.side_effect = render
        with self.assertLogs(level="ERROR"):
            results = create_pdfs(jobs, session_factory=lambda: session)
        self.assertEqual([item.status for item in results], ["created", "error", "error"])
        self.assertEqual({p.name for p in self.destination.iterdir()}, {first.stem + ".pdf"})
        self.assertTrue(all("Экспорт PDF прерван" in item.detail for item in results[1:]))
        session.close.assert_called_once()


class ComContractTests(unittest.TestCase):
    def test_workbook_opens_readonly_and_uses_only_adapter_sheets(self):
        app, book, report = Mock(), Mock(), Mock()
        source = Path("protocol.xlsm").absolute()
        output = source.with_suffix(".pdf")
        book.ReadOnly = True
        book.FullName = str(source)
        book.Worksheets.return_value = report
        app.Workbooks.Open.return_value = book
        adapter = Mock(return_value=("Отчёт",))
        sentinel = object()

        render_workbook(app, adapter, source, output, sentinel)
        app.Workbooks.Open.assert_called_once_with(str(source), 0, True, sentinel, "", "", True,
                                                 sentinel, sentinel, True, False, sentinel, False, False, 0)
        app.CalculateFull.assert_called_once()
        adapter.assert_called_once_with(book, source)
        book.Worksheets.assert_called_once_with("Отчёт")
        report.ExportAsFixedFormat.assert_called_once_with(0, str(output), 0, True, False, sentinel, sentinel, False)
        book.Close.assert_called_once_with(False)

        book.Close.reset_mock()
        report.ExportAsFixedFormat.side_effect = RuntimeError("write")
        with self.assertRaisesRegex(PdfError, "не сохранил PDF"):
            render_workbook(app, adapter, source, output, sentinel)
        book.Close.assert_called_once_with(False)

        book.ReadOnly = False
        with self.assertRaisesRegex(PdfError, "в режиме чтения"):
            render_workbook(app, adapter, source, output, sentinel)

    def test_timeout_triggers_forced_cleanup(self):
        session = ExcelSession.__new__(ExcelSession)
        session.connection = Mock()
        session.connection.poll.return_value = False
        session.close = Mock()
        with self.assertRaisesRegex(ExcelInterrupted, "не ответил"):
            session.render("rtd-v1", Path("input.xlsm"), Path("output.pdf"))
        session.close.assert_called_once_with(force=True)

    def test_receive_skips_consecutive_diagnostics_without_extending_timeout(self):
        session = ExcelSession.__new__(ExcelSession)
        session.connection = Mock()
        session.connection.poll.side_effect = [True, True, True]
        session.connection.recv.side_effect = [
            ("diagnostic", logging.INFO, "сообщение 1"),
            ("diagnostic", logging.WARNING, "сообщение 2"),
            ("ready", "", ""),
        ]
        with patch("arshin_generator.excel_pdf.logger.log") as log:
            reply = session._receive(5)
        self.assertEqual(reply, ("ready", "", ""))
        self.assertEqual(log.call_count, 2)
        self.assertEqual(log.call_args_list[0][0][:2], (logging.INFO, "%s"))

    def test_receive_reports_unexpected_child_exit(self):
        session = ExcelSession.__new__(ExcelSession)
        session.connection = Mock()
        session.connection.poll.return_value = True
        session.connection.recv.side_effect = EOFError
        with self.assertRaisesRegex(ExcelInterrupted, "Связь с Excel прервалась"):
            session._receive(5)

    def test_diagnostics_do_not_extend_receive_deadline(self):
        session = ExcelSession.__new__(ExcelSession)
        session.connection = Mock()
        session.connection.poll.return_value = True
        session.connection.recv.return_value = ("diagnostic", logging.INFO, "сообщение")
        clock = [0.0, 0.01, 0.02, 0.03, 0.04, 0.05, 0.06, 0.07, 0.08]
        with patch("arshin_generator.excel_pdf.monotonic", side_effect=clock):
            with self.assertRaisesRegex(ExcelInterrupted, "не ответил"):
                session._receive(0.05)
        self.assertEqual(session.connection.recv.call_count, 3)


class ComError(Exception):
    """Подставная COM-ошибка с полем hresult, как у pywintypes.com_error."""

    def __init__(self, hr, message="com"):
        super().__init__(message)
        self.hresult = hr


class ComDiagnosticsTests(unittest.TestCase):
    def test_user_messages_distinguish_stages_and_characteristic_codes(self):
        self.assertIn("регистрацией или установкой", user_message("запуск COM", CO_E_CLASSSTRING))
        self.assertIn("не зарегистрирован", user_message("запуск COM", -2147221164))
        self.assertIn("не запускается", user_message("запуск COM", CO_E_SERVER_EXEC_FAILURE))
        self.assertIn("Проверьте установку", user_message("запуск COM", None, registered=False))
        self.assertIn("занят и не запустил", user_message("запуск COM", RPC_E_CALL_REJECTED, registered=True))
        self.assertIn("не открыл книгу", user_message("открытие книги", None))
        self.assertIn("занят и не открыл книгу", user_message("открытие книги", -2147417846))
        self.assertIn("не подготовил листы", user_message("подготовка листов", None))
        self.assertIn("не сохранил PDF", user_message("экспорт PDF", None))
        self.assertIn("занят и не сохранил PDF", user_message("экспорт PDF", RPC_E_CALL_REJECTED))
        self.assertIn("перезапущен", user_message("закрытие книги", None))

    def test_hresult_reads_com_error_and_windows_error(self):
        self.assertEqual(hresult_of(ComError(-2147221005)), -2147221005)
        self.assertEqual(hresult_of(ComError(0)), 0)
        self.assertIsNone(hresult_of(ValueError("просто ошибка")))

    def test_render_workbook_reports_stage_specific_errors_and_logs_details(self):
        app, book, report = Mock(), Mock(), Mock()
        source = Path("protocol.xlsm").absolute()
        output = source.with_suffix(".pdf")
        book.ReadOnly = True
        book.FullName = str(source)
        book.Worksheets.return_value = report
        app.Workbooks.Open.return_value = book
        adapter = Mock(return_value=("Отчёт",))
        sentinel = object()

        # Ошибка открытия книги с характерным кодом «занято».
        app.Workbooks.Open.side_effect = ComError(-2147417846)
        with self.assertRaisesRegex(PdfError, "занят и не открыл книгу"):
            render_workbook(app, adapter, source, output, sentinel)

        # Ошибка подготовки листов из адаптера обработчика.
        app.Workbooks.Open.side_effect = None
        adapter.side_effect = ComError(0)
        with self.assertRaisesRegex(PdfError, "не подготовил листы"):
            render_workbook(app, adapter, source, output, sentinel)
        adapter.side_effect = None

        # Ошибка экспорта PDF.
        report.ExportAsFixedFormat.side_effect = ComError(0x800A03EC)
        with self.assertRaisesRegex(PdfError, "не сохранил PDF"):
            render_workbook(app, adapter, source, output, sentinel)

        # Потеря связи с Excel перезапускает сеанс.
        report.ExportAsFixedFormat.side_effect = ComError(RPC_E_DISCONNECTED)
        with self.assertRaisesRegex(ExcelInterrupted, "перезапущен"):
            with self.assertLogs(level="ERROR") as journal:
                render_workbook(app, adapter, source, output, sentinel)
        self.assertTrue(any("этап=экспорт PDF" in line and "HRESULT=-2147417848" in line and "0x80010108" in line
                            for line in journal.output), journal.output)

    def test_registry_info_reports_excel_without_com_calls(self):
        fake_key = Mock()
        with patch("arshin_generator.excel_pdf.winreg") as winreg:
            winreg.HKEY_CLASSES_ROOT = "HKCR"
            winreg.KEY_WOW64_64KEY = 4
            winreg.KEY_READ = 1
            winreg.KEY_WOW64_32KEY = 2
            winreg.OpenKey.return_value.__enter__.return_value = fake_key
            winreg.QueryValueEx.side_effect = [("Excel.Application.16", None), ("{CLSID}", None),
                                               (r"C:\Program Files\Microsoft Office\EXCEL.EXE", None)]
            info = excel_registry_info()
        self.assertEqual(info["ProgID"], "Excel.Application.16")
        self.assertEqual(info["CLSID"], "{CLSID}")
        self.assertIn("EXCEL.EXE", info["LocalServer32"])

        with patch("arshin_generator.excel_pdf.winreg") as winreg:
            winreg.HKEY_CLASSES_ROOT = "HKCR"
            winreg.KEY_WOW64_64KEY = 4
            winreg.KEY_READ = 1
            winreg.KEY_WOW64_32KEY = 2
            winreg.OpenKey.side_effect = OSError()
            self.assertEqual(excel_registry_info(), {})

    def test_registry_info_reads_versioned_progid_and_both_views(self):
        fake_key = Mock()
        with patch("arshin_generator.excel_pdf.winreg") as winreg:
            winreg.HKEY_CLASSES_ROOT = "HKCR"
            winreg.KEY_WOW64_64KEY = 4
            winreg.KEY_READ = 1
            winreg.KEY_WOW64_32KEY = 2
            winreg.OpenKey.return_value.__enter__.return_value = fake_key
            # CurVer есть, но CLSID под Excel.Application отсутствует — берётся ProgID версии.
            winreg.QueryValueEx.side_effect = [("Excel.Application.16", None), ("", None),
                                               ("{CLSID-versioned}", None),
                                               (r"C:\Program Files\Microsoft Office\root\Office16\EXCEL.EXE", None)]
            info = excel_registry_info()
        self.assertEqual(info["ProgID"], "Excel.Application.16")
        self.assertEqual(info["CLSID"], "{CLSID-versioned}")
        self.assertIn("EXCEL.EXE", info["LocalServer32"])

    def test_hresult_hex_values_and_stage_classification(self):
        expected = {
            CO_E_CLASSSTRING: "0x800401F3",
            REGDB_E_CLASSNOTREG: "0x80040154",
            CO_E_SERVER_EXEC_FAILURE: "0x80080005",
            RPC_E_CALL_REJECTED: "0x80010001",
            RPC_E_SERVERCALL_RETRYLATER: "0x8001010A",
            RPC_E_SERVERFAULT: "0x80010105",
            RPC_E_DISCONNECTED: "0x80010108",
            RPC_S_SERVER_UNAVAILABLE: "0x800706BA",
            RPC_S_CALL_FAILED: "0x800706BE",
        }
        for hr, hexa in expected.items():
            self.assertEqual(f"0x{hr & 0xFFFFFFFF:08X}", hexa)
        with self.assertRaisesRegex(ExcelInterrupted, "перезапущен"):
            stage_failure("экспорт PDF", ComError(RPC_E_DISCONNECTED))
        with self.assertRaisesRegex(PdfError, "занят"):
            stage_failure("запуск COM", ComError(RPC_E_SERVERCALL_RETRYLATER))
        with self.assertRaisesRegex(ExcelInterrupted, "Сбой COM-сервера"):
            stage_failure("запуск COM", ComError(RPC_E_SERVERFAULT))
        self.assertIn(RPC_E_DISCONNECTED, LOST_HRESULTS)
        self.assertIn(RPC_E_SERVERCALL_RETRYLATER, BUSY_HRESULTS)

    @unittest.skipUnless(os.name == "nt", "требуется Windows")
    def test_missing_pywin32_component_reports_export_reinstall(self):
        with patch.dict(sys.modules, {"win32api": None}):
            with self.assertRaisesRegex(ExcelUnavailable, "Компоненты автоматизации Excel недоступны"):
                ExcelSession()

    def test_windows_platform_is_a_description(self):
        self.assertIsInstance(windows_platform(), str)
        self.assertTrue(windows_platform())

    def test_excel_process_verification_rejects_user_instances(self):
        app, api, process = Mock(), Mock(), Mock()
        app.Hwnd = 123
        process.GetWindowThreadProcessId.return_value = (1, 999)
        process.GetModuleFileNameEx.return_value = r"C:\Program Files\Microsoft Office\EXCEL.EXE"
        handle = Mock()
        api.OpenProcess.return_value = handle

        # Свежий отдельный процесс принимается и возвращается его дескриптор.
        owner, pid = excel_process_handle(app, api, process, existing={111})
        self.assertEqual(pid, 999)
        self.assertIs(owner, handle)
        api.OpenProcess.assert_called_once_with(PROCESS_TERMINATE_AND_WAIT | 0x410, False, 999)

        # Уже запущенный пользовательский процесс Excel отклоняется.
        with self.assertRaisesRegex(ExcelUnavailable, "отдельный экземпляр"):
            excel_process_handle(app, api, process, existing={999})

        # Процесс без идентификатора отклоняется.
        process.GetWindowThreadProcessId.return_value = (1, 0)
        with self.assertRaisesRegex(ExcelUnavailable, "отдельный экземпляр"):
            excel_process_handle(app, api, process, existing=set())

        # Другой исполняемый файл отклоняется, дескриптор закрывается.
        process.GetWindowThreadProcessId.return_value = (1, 999)
        process.GetModuleFileNameEx.return_value = r"C:\Windows\System32\notepad.exe"
        handle.reset_mock()
        with self.assertRaisesRegex(ExcelUnavailable, "подтвердить отдельный"):
            excel_process_handle(app, api, process, existing=set())
        handle.Close.assert_called_once()


class PrintAdapterTests(unittest.TestCase):
    def workbook(self, count, scheme, modern, flags):
        book, report, tables, catalog = Mock(), Mock(), Mock(), Mock()
        book.Worksheets.side_effect = {"Отчёт": report, "Таблицы": tables, "Оборудование": catalog}.__getitem__
        header = 353 if modern else 62
        appendix = 345 if modern else 54
        tables.Range.side_effect = lambda a: SimpleNamespace(Value2={"D1": "Протокол", "J27": count, "H27": scheme}[a])
        catalog.Range.side_effect = lambda a: SimpleNamespace(Value2={"F1": "Используется" if modern else "Примечание",
                                                                    "F2:F301": tuple((v,) for v in flags)}[a])
        report.PageSetup.PrintArea = "$A$1:$Y$2364" if modern else "$A$1:$Y$2073"
        report.PageSetup.PaperSize = 1
        original_area = report.PageSetup.PrintArea
        print_range = SimpleNamespace(Areas=SimpleNamespace(Count=1), Row=1, Column=1,
                                      Rows=SimpleNamespace(Count=header + 2011), Columns=SimpleNamespace(Count=25))
        report.Cells.side_effect = lambda r, c: (r, c)
        values = {"A20": "Протокол поверки № Протокол", f"A{appendix}": "Приложение № Протокол",
                  f"A{header}": "№", f"D{header}": "Rэт, Ом", "A35:A334": (("Средство",),) * 300}

        def range_(start, end=None):
            if start == original_area:
                return print_range
            if end is None:
                return SimpleNamespace(Value2=values[start])
            return SimpleNamespace(Value2=((None,),), Address=f"$A$1:$Y${end[0]}")

        report.Range.side_effect = range_
        rows = {}
        report.Rows.side_effect = lambda key: rows.setdefault(key, SimpleNamespace(Hidden=None))
        return book, report, rows

    def test_layout_uses_only_reserved_rows_and_a4(self):
        for count, scheme, modern in ((1.0, 4.0, True), (20, "2х4", True), (100, "3", False)):
            with self.subTest(count=count, modern=modern):
                book, report, rows = self.workbook(count, scheme, modern, ["+", "", "+"])
                self.assertEqual(prepare_pdf(book, Path("Протокол.xlsm")), ("Отчёт",))
                top = 353 if modern else 62
                last = top + int(count) * (4 if scheme == "2х4" else 2)
                self.assertFalse(rows[f"{top + 1}:{last}"].Hidden)
                self.assertTrue(rows[f"{last + 1}:{top + 2000}"].Hidden)
                self.assertEqual(report.PageSetup.PrintArea, f"$A$1:$Y${last}")
                self.assertEqual(report.PageSetup.PaperSize, 9)
                if modern:
                    self.assertFalse(rows["35:36"].Hidden)
                    self.assertTrue(rows["37:334"].Hidden)
                self.assertNotIn("1:34", rows)

    def test_wrong_protocol_number_is_blocked(self):
        book, _, rows = self.workbook(1, 4, True, ["+"])
        with self.assertRaisesRegex(PdfError, "номер протокола"):
            prepare_pdf(book, Path("Переименован.xlsm"))
        self.assertFalse(rows)
