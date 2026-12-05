import json
from pathlib import Path
from tempfile import TemporaryDirectory
from threading import Event
import unittest
from unittest.mock import patch

from PySide6.QtCore import QEventLoop, QTimer, Qt
from PySide6.QtTest import QTest
from PySide6.QtWidgets import QApplication, QLabel, QInputDialog, QToolButton

from arshin_generator.arshin import NS, Schema, open_xml
from arshin_generator.domain import Datum, Protocol, RECHECK
from arshin_generator.pdf_export import PdfResult
from arshin_generator.readers import read_protocol
from arshin_generator.source_files import UNAVAILABLE
from arshin_generator.storage import Storage, encode
from arshin_generator.ui.main import MainWindow
from arshin_generator.ui.pdf import BatchResult
from arshin_generator.ui.protocols import ProtocolPage
from arshin_generator.ui.style import apply_theme
from arshin_generator.verification import RegistrySession
from arshin_generator.workspace import SESSION_SETTING, Workspace, session_data
from tests import test_ui
from tests.test_public_registry import registry_http
from tests.qt_environment import application
from tests.test_workflow import fixture


class WorkspaceTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.app = application()
        apply_theme(cls.app)

    def setUp(self):
        folder = TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.root = Path(folder.name)
        self.storage = Storage(self.root / "session.sqlite3")

    def window(self, opener=None):
        session = RegistrySession(opener=opener, storage=self.storage)
        window = MainWindow(self.storage, Schema(), online=opener is not None, registry_session=session)
        self.addCleanup(window.close)
        return window

    def open_files(self, window, *paths):
        window.import_paths(paths)
        self.wait(window)

    def wait(self, window):
        test_ui.InterfaceTests.wait_for_import(self, window)

    @staticmethod
    def switch(window, workspace):
        window.tabs.bar.setCurrentIndex(window.tabs.index(workspace.id))

    @staticmethod
    def mark(window, row):
        model = window.source_model
        model.setData(model.index(row, 0), Qt.CheckState.Checked, Qt.ItemDataRole.CheckStateRole)

    def test_new_rename_reorder_and_close_tabs(self):
        main = self.window()
        bar = main.tabs.bar
        first = main.workspace
        self.assertEqual(bar.count(), 1)
        self.assertFalse(first.protocols)
        self.assertTrue(bar.isMovable())
        main.tabs.plus.click()
        second = main.workspace
        self.assertNotEqual(first.id, second.id)
        self.assertNotEqual(first.title, second.title)
        with patch.object(QInputDialog, "getText", return_value=("Поверка утром", True)):
            main.tabs.rename_tab(1)
        self.assertEqual(bar.tabText(1), "Поверка утром")
        self.assertEqual(main.workspace.id, second.id)
        bar.moveTab(1, 0)
        self.assertEqual([tab.id for tab in main.tabs.ordered()], [second.id, first.id])
        self.assertEqual(main.workspace.id, second.id)
        saved = json.loads(self.storage.setting(SESSION_SETTING))
        self.assertEqual([tab["id"] for tab in saved["tabs"]], [second.id, first.id])
        self.assertEqual(saved["active"], second.id)

        book = fixture(self.root / "source.xlsx", "Сеанс", "001B6", sticker="")
        self.open_files(main, book.path)
        with patch("arshin_generator.ui.workspace_tabs.message", return_value=False) as confirm:
            main.tabs.close_tab(0)
            confirm.assert_called_once()
        self.assertEqual(bar.count(), 2)
        with patch("arshin_generator.ui.workspace_tabs.message", return_value=True):
            main.tabs.close_tab(0)
        with patch("arshin_generator.ui.workspace_tabs.message") as confirm:
            main.tabs.close_tab(0)
            confirm.assert_not_called()
        self.assertEqual(bar.count(), 1)
        self.assertFalse(main.protocols)
        self.assertNotIn(main.workspace.id, (first.id, second.id))
        self.assertTrue(book.path.is_file())

    def test_tabs_reserve_no_extra_width_and_are_separated_from_actions(self):
        main = self.window()
        main.resize(1000, 620)
        main.show()
        self.app.processEvents()
        bar = main.tabs.bar
        # Панель вкладок не резервирует пустое место правее вкладок.
        self.assertTrue(bar.usesScrollButtons())
        self.assertFalse(bar.drawBase())
        self.assertLessEqual(abs(bar.width() - bar.sizeHint().width()), 2)
        self.assertEqual(main.tab_line.geometry().top(), bar.geometry().bottom() + 1)
        self.assertEqual(main.tab_line.width(), main.protocol_page.width())
        self.assertIn(main.add_btn.y() - main.tab_line.y() - 1, range(6, 9))
        tab = bar.tabRect(0).translated(bar.pos())
        self.assertEqual(main.tabs.plus.geometry().top(), tab.top())
        self.assertEqual(main.tabs.plus.geometry().bottom(), tab.bottom())
        # Несколько вкладок не растягивают панель за размер вкладок.
        for _ in range(3):
            main.tabs.new_tab()
        self.app.processEvents()
        self.assertEqual(bar.count(), 4)
        self.assertLessEqual(bar.width(), bar.sizeHint().width() + 2)

    def test_many_tabs_fit_narrow_window_without_overflow(self):
        main = self.window()
        for _ in range(12):
            main.tabs.new_tab()
        main.resize(680, 440)
        main.show()
        self.app.processEvents()
        bar = main.tabs.bar
        self.assertLessEqual(bar.width(), main.width() - 32)
        self.assertLessEqual(main.tabs.plus.geometry().right(), main.width() - 16)
        tab = bar.tabRect(bar.currentIndex()).translated(bar.pos())
        self.assertEqual(main.tabs.plus.geometry().top(), tab.top())
        self.assertEqual(main.tabs.plus.geometry().bottom(), tab.bottom())

    def test_all_tabs_can_be_selected_when_narrow(self):
        main = self.window()
        for _ in range(15):
            main.tabs.new_tab()
        main.resize(680, 440)
        main.show()
        self.app.processEvents()
        bar = main.tabs.bar
        for index in range(bar.count()):
            identifier = bar.tabData(index)
            self.switch(main, main.tabs.workspaces[identifier])
            self.assertEqual(main.workspace.id, identifier)
            self.assertEqual(bar.currentIndex(), index)
        self.assertLessEqual(bar.width(), main.width() - 32)

    def test_tabs_reachable_via_qt_scroll_buttons_when_narrow(self):
        main = self.window()
        for _ in range(15):
            main.tabs.new_tab()
        main.resize(680, 440)
        main.show()
        self.app.processEvents()
        bar = main.tabs.bar
        buttons = bar.findChildren(QToolButton)
        left = next(button for button in buttons if "Scroll Left" in button.accessibleName())
        right = next(button for button in buttons if "Scroll Right" in button.accessibleName())

        for _ in range(bar.count() + 2):
            if not left.isEnabled():
                break
            QTest.mouseClick(left, Qt.MouseButton.LeftButton)
            self.app.processEvents()
        first = bar.tabRect(0)
        QTest.mouseClick(bar, Qt.MouseButton.LeftButton, pos=first.center())
        self.app.processEvents()
        self.assertEqual(bar.currentIndex(), 0)
        self.assertEqual(main.workspace.id, bar.tabData(0))

        for _ in range(bar.count() + 2):
            if not right.isEnabled():
                break
            QTest.mouseClick(right, Qt.MouseButton.LeftButton)
            self.app.processEvents()
        last = bar.tabRect(bar.count() - 1)
        QTest.mouseClick(bar, Qt.MouseButton.LeftButton, pos=last.center())
        self.app.processEvents()
        self.assertEqual(bar.currentIndex(), bar.count() - 1)
        self.assertEqual(main.workspace.id, bar.tabData(bar.count() - 1))

    def test_pdf_results_are_independent_per_tab_and_cleaned_on_close(self):
        main = self.window()
        first = main.workspace
        main.tabs.new_tab()
        second = main.workspace
        first_book = fixture(self.root / "first.xlsx", "Первая", "001B6")
        second_book = fixture(self.root / "second.xlsx", "Вторая", "002B6")
        main.pdf.batches[first.id] = BatchResult(self.root, [
            PdfResult(first_book.path, "created"), PdfResult(first_book.path, "error", "сбой")])
        main.pdf.batches[second.id] = BatchResult(self.root / "out", [PdfResult(second_book.path, "created")])

        main.pdf.show_workspace(first.id)
        self.assertFalse(main.pdf.footer.isHidden())
        self.assertIn("Создано PDF: 1", main.pdf.status.text())
        self.assertIn("Ошибок: 1", main.pdf.status.text())

        main.pdf.show_workspace(second.id)
        self.assertIn("Создано PDF: 1", main.pdf.status.text())
        self.assertIn("Ошибок: 0", main.pdf.status.text())

        with patch("arshin_generator.ui.workspace_tabs.message", return_value=True):
            main.tabs.close_tab(main.tabs.index(second.id))
        self.assertNotIn(second.id, main.pdf.batches)
        self.assertIn(first.id, main.pdf.batches)
        self.assertIn("Ошибок: 1", main.pdf.status.text())

    def test_restored_protocol_keeps_declared_instrument_count_until_read(self):
        saved = Workspace("Смена")
        protocol = Protocol(self.root / "missing.xlsx", "", number="П-1", declared=5, restore_pending=True)
        saved.protocols = [protocol]
        saved.selected = protocol.path
        saved.marks = {protocol.path}
        self.storage.set_setting(SESSION_SETTING, encode(session_data([saved], saved.id)))
        main = MainWindow(self.storage, Schema(), online=False, registry_session=RegistrySession(storage=self.storage))
        self.addCleanup(main.close)
        self.assertEqual(main.source_model.rows[0][1][3], 5)
        self.assertEqual(main.summary.text(), "Протоколов: 1  ·  Приборов: 5  ·  Готово СИ: 0")
        self.assertEqual(main.source_model.rows[0][1][4], RECHECK)
        self.assertEqual(main.source_model.marked_paths, {protocol.path})
        self.assertEqual(main.source.currentIndex().row(), 0)

    def test_same_file_has_independent_view_state_and_dialog_keeps_its_workspace(self):
        with registry_http() as server:
            main = self.window(server.opener)
            first = main.workspace
            files = [fixture(self.root / f"p{i}.xlsx", f"Утро {i}", f"{i:03d}B6", sticker="").path
                     for i in range(1, 15)]
            self.open_files(main, *files)
            main.show()
            self.app.processEvents()
            self.mark(main, 2)
            main.source.selectRow(11)
            scroll = main.source.verticalScrollBar()
            scroll.setValue(scroll.maximum())
            expected_scroll = scroll.value()
            self.assertGreater(expected_scroll, 0)
            first_model = first.protocols[0]
            first_view = ProtocolPage(main, first_model)
            before = server.calls.copy()
            main.tabs.new_tab()
            second = main.workspace
            self.open_files(main, files[0], files[1])
            self.assertEqual(server.calls, before)
            self.assertEqual(main.summary.text(), "Протоколов: 2  ·  Приборов: 2  ·  Готово СИ: 2")
            self.assertIsNot(first_model, main.protocols[0])
            self.assertFalse(main.source_model.marked_paths)
            self.mark(main, 0)
            main.source.selectRow(0)
            main.remove_protocols()
            self.assertEqual([p.path for p in second.protocols], files[1:2])
            self.assertEqual(len(first.protocols), 14)
            self.assertEqual(first_view.workspace.id, first.id)
            self.assertIs(first_view.protocol, first_model)
            self.switch(main, first)
            self.assertEqual(main.source_model.marked_paths, {files[2]})
            self.assertEqual(main.source.currentIndex().row(), 11)
            self.assertEqual(scroll.value(), expected_scroll)
            self.assertEqual(main.summary.text(), "Протоколов: 14  ·  Приборов: 14  ·  Готово СИ: 14")
            self.assertEqual(server.calls, before)
            first_view.close()

    def test_idle_focus_switch_and_rename_do_not_touch_excel_or_registry(self):
        with registry_http() as server:
            main = self.window(server.opener)
            first = main.workspace
            workbook = fixture(self.root / "one.xlsx", "Понедельник", "001B6", sticker="")
            self.open_files(main, workbook.path)
            main.tabs.new_tab()
            second = main.workspace
            self.open_files(main, workbook.path)
            before = server.calls.copy()
            original_open = Path.open
            original_stat = Path.stat
            file_access = []

            def guarded_open(path, *args, **kwargs):
                if path == workbook.path:
                    file_access.append("open")
                return original_open(path, *args, **kwargs)

            def guarded_stat(path, *args, **kwargs):
                if path == workbook.path:
                    file_access.append("stat")
                return original_stat(path, *args, **kwargs)

            with patch.object(Path, "open", guarded_open), patch.object(Path, "stat", guarded_stat), \
                    patch("arshin_generator.ui.main.read_protocol", wraps=read_protocol) as reader:
                main.show()
                main.activateWindow()
                self.switch(main, first)
                with patch.object(QInputDialog, "getText", return_value=("Поверка", True)):
                    main.tabs.rename_tab(main.tabs.bar.currentIndex())
                self.switch(main, second)
                # Wait beyond the interval of the removed timer while processing Qt events.
                QTest.qWait(2150)
                reader.assert_not_called()
            self.assertEqual(file_access, [])
            self.assertEqual(server.calls, before)

    def test_copy_and_move_validate_each_set_and_do_not_touch_disk(self):
        with registry_http() as server:
            main = self.window(server.opener)
            source = main.workspace
            first = fixture(self.root / "one.xlsx", "Один", "001B6", sticker="AB")
            second = fixture(self.root / "two.xlsx", "Два", "002B6", sticker="CD")
            third = fixture(self.root / "three.xlsx", "Три", "003B6", sticker="AB")
            originals = {p.path: p.path.read_bytes() for p in (first, second, third)}
            self.open_files(main, first.path, second.path)
            main.tabs.new_tab()
            target = main.workspace
            self.open_files(main, third.path)
            before = server.calls.copy()
            self.switch(main, source)
            self.mark(main, 0)
            with patch("arshin_generator.ui.main.read_protocol") as reader, \
                    patch("arshin_generator.source_files.observe") as metadata:
                main.tabs.transfer(target.id, move=False)
                self.assertEqual([p.path for p in source.protocols], [first.path, second.path])
                self.assertEqual([p.path for p in target.protocols], [third.path, first.path])
                self.assertTrue(all(p.value("sticker") == "AB" for p in target.results))
                self.assertTrue(all("Один номер наклейки" in " ".join(p.data_issues) for p in target.results))
                self.assertTrue(main.can_export)
                self.assertIsNot(target.protocols[1], source.protocols[0])
                target.protocols[1].fields["owner"] = Datum("Другой владелец", "Тест")
                self.assertNotEqual(source.protocols[0].fields["owner"], target.protocols[1].fields["owner"])

                self.mark(main, 1)
                main.tabs.transfer(target.id, move=True)
                self.assertEqual([p.path for p in source.protocols], [first.path])
                self.assertEqual(main.source_model.marked_paths, {first.path})
                self.assertEqual([p.path for p in target.protocols], [third.path, first.path, second.path])
                self.assertIn("Уже есть в целевой вкладке: 1", main.notice.text())
                reader.assert_not_called()
                metadata.assert_not_called()
            self.assertEqual(server.calls, before)
            self.assertEqual({path: path.read_bytes() for path in originals}, originals)

    def test_xml_and_pdf_use_active_set_and_operations_lock_tab_switch_and_close(self):
        with registry_http() as server:
            main = self.window(server.opener)
            valid_tab = main.workspace
            valid = fixture(self.root / "valid.xlsx", "Готов", "001B6", sticker="AB")
            invalid = fixture(self.root / "invalid.xlsx", "Требуется исправление", "002B6", owner="", sticker="AB")
            self.open_files(main, valid.path)
            main.tabs.new_tab()
            other_tab = main.workspace
            self.open_files(main, invalid.path)
            self.assertFalse(main.can_export)
            self.switch(main, valid_tab)
            self.assertTrue(main.can_export)
            output = self.root / "out.xml"
            with patch.object(main, "choose_xml_path", return_value=output):
                main.export_btn.click()
                self.assertEqual(main.xml_thread.workspace_id, valid_tab.id)
                self.switch(main, other_tab)
                main.tabs.close_tab(main.tabs.index(valid_tab.id))
                self.assertEqual(main.workspace.id, valid_tab.id)
                self.assertEqual(main.tabs.bar.count(), 2)
                self.wait(main)
            root, errors, _ = open_xml(output, main.schema)
            self.assertFalse(errors)
            self.assertEqual([record.findtext(f".//{{{NS}}}manufactureNum") for record in root], ["001B6"])
            self.assertEqual(len(self.storage.history()), 1)

            self.switch(main, other_tab)
            main.search_input.setText("Ни одного совпадения")
            self.assertFalse(main.source_model.rows)
            self.storage.set_setting("pdf_folder", str(self.root))
            with patch("arshin_generator.ui.pdf.create_pdfs", return_value=[PdfResult(invalid.path, "created")]) as pdf:
                main.pdf.action.click()
                self.assertEqual(main.pdf.thread.workspace_id, other_tab.id)
                self.switch(main, valid_tab)
                self.assertEqual(main.workspace.id, other_tab.id)
                loop = QEventLoop()
                main.pdf.thread.finished.connect(loop.quit)
                QTimer.singleShot(5000, loop.quit)
                loop.exec()
                self.assertIsNone(main.pdf.thread)
                self.assertEqual([job.source for job in pdf.call_args.args[0]], [invalid.path])
            self.switch(main, valid_tab)
            self.assertIn("XML сохранён", main.pdf.status.text())
            self.assertFalse(main.pdf.open.isHidden())

    def test_import_and_lookup_keep_tab_owner_during_slow_read_and_registry_round(self):
        with registry_http() as server:
            entered, release = Event(), Event()

            def opener(request, *args, **kwargs):
                entered.set()
                release.wait(3)
                return server.opener(request, *args, **kwargs)

            main = self.window(opener)
            idle = main.workspace
            main.tabs.new_tab()
            owner = main.workspace
            book = fixture(self.root / "source.xlsx", "Тест", "001B6", sticker="")
            main.import_paths([book.path])
            self.assertEqual(main.thread.workspace_id, owner.id)
            self.switch(main, idle)
            self.assertEqual(main.workspace.id, owner.id)
            try:
                for _ in range(250):
                    if entered.is_set():
                        break
                    QTest.qWait(5)
                self.assertTrue(entered.is_set())
                self.assertEqual(main.lookup_thread.workspace_id, owner.id)
                self.switch(main, idle)
                main.tabs.close_tab(main.tabs.bar.currentIndex())
                self.assertEqual(main.workspace.id, owner.id)
                self.assertEqual(main.tabs.bar.count(), 2)
            finally:
                release.set()
                self.wait(main)
            self.assertEqual([p.path for p in owner.protocols], [book.path])
            self.assertFalse(idle.protocols)
            self.assertTrue(main.can_export)

    def test_force_refresh_only_uses_active_keys_and_settings_are_shared(self):
        with registry_http() as server:
            main = self.window(server.opener)
            one = main.workspace
            first = fixture(self.root / "one.xlsx", "Один", "001B6", sticker="", equipment_serial="001")
            second = fixture(self.root / "two.xlsx", "Два", "002B6", sticker="", equipment_serial="002")
            self.open_files(main, first.path)
            main.tabs.new_tab()
            self.open_files(main, second.path)
            before = server.calls.copy()
            with patch("arshin_generator.ui.main.read_protocol") as reader:
                main.force_registry_refresh()
                self.wait(main)
                reader.assert_not_called()
            calls = server.calls - before
            self.assertTrue(any("mi_number=002" in url for url in calls))
            self.assertFalse(any("mi_number=001" in url for url in calls))
            self.storage.save_laboratory({"sign_cipher": "ВЯ", "calibration": True}, "Тест")
            before = server.calls.copy()
            self.switch(main, one)
            self.assertEqual(main.results[0].value("sign_cipher"), "ВЯ")
            self.assertTrue(main.results[0].value("calibration"))
            self.assertEqual(server.calls, before)

    def test_restores_session_without_accessing_files_and_reads_only_requested_set(self):
        with registry_http() as server:
            old = self.window(server.opener)
            first = old.workspace
            one = fixture(self.root / "one.xlsx", "Один", "001B6", sticker="")
            two = fixture(self.root / "two.xlsx", "Два", "002B6", sticker="")
            self.open_files(old, one.path, two.path)
            self.mark(old, 1)
            old.source.selectRow(1)
            old.tabs.new_tab()
            second = old.workspace
            self.open_files(old, two.path)
            self.mark(old, 0)
            with patch.object(QInputDialog, "getText", return_value=("Вторая смена", True)):
                old.tabs.rename_tab(1)
            old.tabs.bar.moveTab(1, 0)
            old.close()
            before = server.calls.copy()
            self.storage.set_setting("pdf_folder", str(self.root))
            with patch("arshin_generator.ui.main.read_protocol") as read, \
                    patch("arshin_generator.source_files.observe") as metadata, \
                    patch("arshin_generator.ui.main.check_content") as checksum:
                main = self.window(server.opener)
                self.assertEqual([tab.id for tab in main.tabs.ordered()], [second.id, first.id])
                self.assertEqual([tab.title for tab in main.tabs.ordered()], ["Вторая смена", first.title])
                self.assertEqual(main.workspace.id, second.id)
                self.assertEqual(main.source_model.marked_paths, {two.path})
                self.assertFalse(main.can_export or main.export_btn.isEnabled())
                self.assertTrue(main.protocols[0].restore_pending)
                self.assertEqual(main.source_model.rows[0][1][-1], RECHECK)
                self.assertIn("Готово СИ: 0", main.summary.text())
                read.assert_not_called()
                checksum.assert_not_called()
                metadata.assert_not_called()
            self.assertEqual(server.calls, before)
            with patch("arshin_generator.ui.main.read_protocol", wraps=read_protocol) as read:
                main.recheck_btn.click()
                self.wait(main)
                read.assert_called_once_with(two.path)
            self.assertTrue(main.can_export)
            self.assertEqual(server.calls, before)
            one.path.unlink()
            self.switch(main, main.tabs.workspaces[first.id])
            self.assertEqual(main.source_model.marked_paths, {two.path})
            self.assertEqual(main.source.currentIndex().row(), 1)
            self.assertFalse(main.can_export)
            self.assertTrue(all(p.restore_pending for p in main.protocols))
            main.recheck_btn.click()
            self.wait(main)
            self.assertEqual([p.path for p in main.protocols], [one.path, two.path])
            self.assertEqual(main.workspace.file_issues, {one.path: UNAVAILABLE})
            self.assertFalse(main.can_export)
            self.assertEqual(self.storage.setting("pdf_folder"), str(self.root))

    def test_corrupt_session_leaves_existing_settings_and_history_usable(self):
        self.storage.set_setting("pdf_folder", str(self.root))
        self.storage.set_setting(SESSION_SETTING, '{"version":1,"tabs":[{}]}')
        self.storage.record_export("old", self.root, ["old.xml"], "schema", "rules", [], "Поверитель", [])
        with self.assertLogs(level="ERROR") as journal:
            main = self.window()
        self.assertEqual(main.tabs.bar.count(), 1)
        self.assertFalse(main.protocols)
        self.assertIn("Не удалось восстановить рабочую сессию", " ".join(journal.output))
        self.assertEqual(self.storage.setting("pdf_folder"), str(self.root))
        self.assertEqual(len(self.storage.history()), 1)
