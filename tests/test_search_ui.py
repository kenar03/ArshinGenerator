import os
from pathlib import Path
from types import SimpleNamespace
import unittest
from unittest.mock import Mock, patch

from pypdf import PdfReader
from PySide6.QtCore import QRect, Qt
from PySide6.QtTest import QTest

from arshin_generator import readers
from arshin_generator.excel_pdf import render_workbook
from arshin_generator.pdf_export import create_pdfs, plan_pdf
from arshin_generator.registry import EquipmentLookup, lookup_key
from arshin_generator.source_files import CHANGED
from arshin_generator.ui.window_preferences import COLUMNS_SETTING, GEOMETRY_SETTING
from tests import test_workspaces
from tests.other_reader import OtherReader, write_other_book
from tests.test_pdf import write_pdf
from tests.test_public_registry import registry_http
from tests.test_workflow import fixture


class SearchTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")
        test_workspaces.WorkspaceTests.setUpClass.__func__(cls)

    setUp = test_workspaces.WorkspaceTests.setUp
    window = test_workspaces.WorkspaceTests.window
    wait = test_workspaces.WorkspaceTests.wait
    open_files = test_workspaces.WorkspaceTests.open_files
    switch = staticmethod(test_workspaces.WorkspaceTests.switch)
    mark = staticmethod(test_workspaces.WorkspaceTests.mark)

    @staticmethod
    def visible(main):
        return [p.path for p, _ in main.source_model.rows]

    @staticmethod
    def filter(main, key):
        main.status_filter.setCurrentIndex(main.status_filter.findData(key))

    def test_search_fields_case_leading_zeros_and_no_file_or_validation_calls(self):
        with registry_http() as server:
            main = self.window(server.opener)
            batch = fixture(self.root / "Журнал-X55.xlsx", "Партия-АЛЬФА", "", count=3, sticker="")
            different = fixture(self.root / "other.xlsx", "БЕТА", "009С6", sticker="")
            self.open_files(main, batch.path, different.path)
            before = server.calls.copy()
            with patch.object(Path, "open", side_effect=AssertionError("source file accessed")), \
                    patch.object(Path, "stat", side_effect=AssertionError("source metadata accessed")), \
                    patch.object(main.workspace, "prepare") as prepare, \
                    patch.object(main.tabs, "save") as save:
                for query, expected in (
                    ("  партия-альФа  ", [batch.path]), ("АЛЬФ", [batch.path]), ("журнал-x55", [batch.path]),
                    ("002b6", [batch.path]), ("0002b6", []), ("009с6", [different.path]), ("009c6", [different.path]), ("009k6", []),
                    ("56560-14", [batch.path, different.path]), ("тсп/тсм", [batch.path, different.path]),
                    ("тсп-0193", [batch.path, different.path]), ("   ", [batch.path, different.path]),
                ):
                    main.search_input.setText(query)
                    self.assertEqual(self.visible(main), expected, query)
                    if not expected:
                        self.assertIn("по заданным условиям не найдены", main.empty.text())
                        self.assertFalse(main.source.horizontalHeader().select_all.isEnabled())
                self.filter(main, "ready")
                self.assertEqual(self.visible(main), [batch.path, different.path])
                prepare.assert_not_called()
                save.assert_not_called()
            self.assertEqual(server.calls, before)
            self.assertEqual(len(main.protocols), 2)

    def test_status_filters_combine_with_search_and_keep_full_scope(self):
        with registry_http() as server:
            main = self.window(server.opener)
            done = fixture(self.root / "ready.xlsx", "Альфа-1", "001B6", sticker="")
            error = fixture(self.root / "error.xlsx", "Альфа-2", "002B6", owner="", sticker="")
            again = fixture(self.root / "again.xlsx", "Бета-1", "003B6", sticker="", equipment_serial="003")
            offline = fixture(self.root / "offline.xlsx", "Бета-2", "004B6", sticker="", equipment_serial="004")
            self.open_files(main, *(p.path for p in (done, error, again, offline)))
            day = offline.fields["verification_date"].value
            key = lookup_key(offline.equipment[0], day)
            main.registry.equipment[key] = None, EquipmentLookup("unavailable", "Нет связи")
            main.workspace.file_issues[again.path] = CHANGED
            main.recheck()
            for status, expected in (("ready", done), ("errors", error), ("recheck", again), ("unverified", offline)):
                self.filter(main, status)
                self.assertEqual(self.visible(main), [expected.path])
            self.filter(main, "ready")
            main.search_input.setText("Бета")
            self.assertFalse(self.visible(main))
            self.assertTrue(main.recheck_btn.isEnabled())
            main.search_input.setText("альфа")
            self.assertEqual(self.visible(main), [done.path])
            self.assertFalse(main.export_all_action.isEnabled())
            self.assertEqual(main.summary.text(), "Протоколов: 4  ·  Приборов: 4  ·  Готово СИ: 1")
            fixed = fixture(error.path, "Альфа-2", "002B6", sticker="")
            with patch("arshin_generator.ui.main.read_protocol", wraps=readers.read_protocol) as reader:
                main.reload_protocols(full=True)
                self.wait(main)
            self.assertEqual({call.args[0] for call in reader.call_args_list}, {p.path for p in (done, error, again, offline)})
            self.assertEqual(self.visible(main), [done.path, fixed.path])
            self.filter(main, "")
            main.search_input.clear()
            self.assertEqual(len(self.visible(main)), 4)

    def test_hidden_duplicate_sticker_still_blocks_xml(self):
        with registry_http() as server:
            main = self.window(server.opener)
            first = fixture(self.root / "shown.xlsx", "Видимый", "001B6", sticker="АБ")
            second = fixture(self.root / "hidden.xlsx", "Скрытый", "002B6", sticker="АБ")
            self.open_files(main, first.path, second.path)
            main.search_input.setText("Видимый")
            self.assertEqual(self.visible(main), [first.path])
            self.assertTrue(all("Один номер наклейки" in " ".join(record.data_issues) for record in main.results))
            self.assertFalse(main.export_all_action.isEnabled())

    def test_marks_selection_actions_and_tab_filters(self):
        main = self.window()
        source = main.workspace
        files = [fixture(self.root / f"{name}.xlsx", name, f"{i:03d}B6").path
                 for i, name in enumerate(("Утро", "День", "Ночь"), 1)]
        self.open_files(main, *files)
        self.mark(main, 0)
        main.source.selectRow(2)
        main.search_input.setText("ночь")
        self.assertEqual(main.source.currentIndex().row(), 0)
        with patch.object(main, "open_protocol") as open_protocol:
            main.source.doubleClicked.emit(main.source_model.index(0, 2))
            self.assertEqual(open_protocol.call_args.args[0].path, files[2])
        self.assertFalse(main.remove_btn.isEnabled())
        header = main.source.horizontalHeader().select_all
        header.click()
        self.assertEqual(main.source_model.marked_paths, {files[0], files[2]})
        header.click()
        self.assertEqual(main.source_model.marked_paths, {files[0]})
        main.search_input.setText("день")
        self.assertFalse(main.source.currentIndex().isValid())
        header.click()
        main.show()
        main.search_input.setFocus()
        main.search_input.setCursorPosition(0)
        QTest.keyClick(main.search_input, Qt.Key.Key_Delete)
        self.assertEqual(len(source.protocols), 3)
        self.assertEqual(main.search_input.text(), "ень")
        main.search_input.setText("день")
        self.filter(main, "recheck")
        main.tabs.new_tab()
        target = main.workspace
        self.assertEqual(main.search_input.text(), "")
        self.assertEqual(main.status_filter.currentData(), "")
        main.search_input.setText("Ночь")
        self.filter(main, "errors")
        self.switch(main, source)
        self.assertEqual(main.search_input.text(), "день")
        self.assertEqual(main.status_filter.currentData(), "recheck")
        self.filter(main, "")
        main.tabs.transfer(target.id, move=False)
        self.assertEqual([p.path for p in target.protocols], files[1:2])
        self.assertEqual(main.source_model.marked_paths, {files[0], files[1]})
        main.tabs.transfer(target.id, move=True)  # Duplicate: nothing is removed.
        self.assertEqual(len(source.protocols), 3)
        main.remove_protocols()
        self.assertEqual([p.path for p in source.protocols], [files[0], files[2]])
        main.search_input.clear()
        self.assertEqual(main.source_model.visible_marks(), {files[0]})
        self.switch(main, target)
        self.assertEqual(main.search_input.text(), "Ночь")
        self.assertEqual(main.status_filter.currentData(), "errors")
        self.assertFalse(self.visible(main))
        main.search_input.clear()
        self.filter(main, "")
        self.assertEqual(self.visible(main), files[1:2])
        main.tabs.new_tab()
        destination = main.workspace
        self.switch(main, source)
        main.search_input.setText("Утро")
        main.tabs.transfer(destination.id, move=True)
        self.assertEqual([p.path for p in destination.protocols], files[:1])
        self.assertEqual([p.path for p in source.protocols], files[2:])

    def test_restored_search_is_preliminary_and_refreshes_after_loading(self):
        main = self.window()
        book = fixture(self.root / "saved.xlsx", "Исходный-9", "015B6")
        self.open_files(main, book.path)
        main.search_input.setText("другой")
        self.filter(main, "ready")
        main.close()
        reopened = self.window()
        self.assertEqual(self.visible(reopened), [book.path])
        self.assertEqual(reopened.search_input.text(), "")
        self.assertEqual(reopened.status_filter.currentData(), "")
        self.filter(reopened, "recheck")
        for term in ("сходный-9", "saved.xlsx"):
            reopened.search_input.setText(term)
            self.assertEqual(self.visible(reopened), [book.path])
        reopened.search_input.setText("015B6")
        self.assertFalse(self.visible(reopened))
        reopened.reload_protocols()
        self.wait(reopened)
        self.assertEqual(self.visible(reopened), [book.path])

    def test_geometry_and_column_widths_restore_and_use_safe_fallback(self):
        main = self.window()
        main.show()
        area = main.screen().availableGeometry()
        expected = QRect(0, 0, 750, 465)
        expected.moveCenter(area.center())
        main.setGeometry(expected)
        header = main.source.horizontalHeader()
        widths = [174, 155, 92, 277]
        for column, width in enumerate(widths, 1):
            header.resizeSection(column, width)
        main.tabs.new_tab()
        self.assertEqual([header.sectionSize(i) for i in range(5)], [34, *widths])
        main.close()
        large = SimpleNamespace(availableGeometry=lambda: QRect(0, 0, 1500, 900))
        with patch("arshin_generator.ui.window_preferences.QApplication.screens", return_value=[large]), \
                patch("arshin_generator.ui.window_preferences.QApplication.primaryScreen", return_value=large):
            reopened = self.window()
        fitted = QRect(expected)
        fitted.setWidth(reopened.action_row_width())
        self.assertEqual(reopened.geometry(), fitted)
        self.assertEqual([reopened.source.columnWidth(i) for i in range(5)], [34, *widths])
        saved = self.storage.setting(GEOMETRY_SETTING)
        smaller = QRect(1600, 100, 1000, 740)
        screen = SimpleNamespace(availableGeometry=lambda: smaller)
        with patch("arshin_generator.ui.window_preferences.QApplication.screens", return_value=[screen]), \
                patch("arshin_generator.ui.window_preferences.QApplication.primaryScreen", return_value=screen):
            moved = self.window()
        self.assertTrue(smaller.contains(moved.geometry()))
        self.storage.set_setting(GEOMETRY_SETTING, '{"qt":"invalid","maximized":true}')
        self.storage.set_setting(COLUMNS_SETTING, '["bad",120,80,230]')
        fallback = self.window()
        self.assertFalse(fallback.isMaximized())
        self.assertEqual(fallback.source.columnWidth(0), 34)
        self.assertEqual(fallback.source.columnWidth(2), 128)
        self.assertNotEqual(saved, self.storage.setting(GEOMETRY_SETTING))

    def test_action_row_width_at_startup_and_on_narrow_screen(self):
        large = SimpleNamespace(availableGeometry=lambda: QRect(0, 0, 1500, 900))
        with patch("arshin_generator.ui.window_preferences.QApplication.screens", return_value=[large]), \
                patch("arshin_generator.ui.window_preferences.QApplication.primaryScreen", return_value=large):
            main = self.window()
        main.show()
        self.app.processEvents()
        needed = main.action_row_width()
        self.assertGreaterEqual(main.width(), needed)
        self.assertEqual(main.add_btn.y(), main.export_btn.y())
        main.resize(needed + 40, 480)
        wide_geometry = main.geometry()
        main.close()

        def restore_on_large_screen(window, _):
            window.setGeometry(wide_geometry)
            return True

        with patch("arshin_generator.ui.window_preferences.QApplication.screens", return_value=[large]), \
                patch("arshin_generator.ui.window_preferences.QApplication.primaryScreen", return_value=large), \
                patch.object(type(main), "restoreGeometry", restore_on_large_screen):
            wide = self.window()
        self.assertEqual(wide.width(), needed + 40)

        area = QRect(0, 0, needed - 35, 740)
        screen = SimpleNamespace(availableGeometry=lambda: area)
        with patch("arshin_generator.ui.window_preferences.QApplication.screens", return_value=[screen]), \
                patch("arshin_generator.ui.window_preferences.QApplication.primaryScreen", return_value=screen):
            narrow = self.window()
        narrow.show()
        self.app.processEvents()
        self.assertTrue(area.contains(narrow.frameGeometry()))
        self.assertGreater(narrow.export_btn.y(), narrow.add_btn.y())

    def test_maximized_and_minimized_window_restore_to_usable_state(self):
        main = self.window()
        main.showMaximized()
        self.app.processEvents()
        main.showMinimized()
        self.app.processEvents()
        main.close()
        reopened = self.window()
        self.assertTrue(reopened.isMaximized())
        self.assertFalse(reopened.isMinimized())
        reopened.showNormal()
        self.app.processEvents()
        reopened.showMinimized()
        self.app.processEvents()
        reopened.close()
        restored = self.window()
        self.assertFalse(restored.isMinimized() or restored.isMaximized())

    def test_second_reader_integrates_with_search_filter_tabs_and_multipage_pdf(self):
        main = self.window()
        original = main.workspace
        first = fixture(self.root / "rtd.xlsx", "ТСП", "001B6", sticker="")
        other = self.root / "other.xlsx"
        write_other_book(other, owner="")
        with patch.object(readers, "READERS", (*readers.READERS, OtherReader)):
            self.open_files(main, first.path, other)
            self.assertEqual([p.reader for p in main.protocols], [first.reader, OtherReader.VERSION])
            self.assertEqual(main.protocols[-1].number, "Протокол 45")
            for query, expected in (("001b6", first.path), ("00018z", other), ("другой тип", other), ("34039-07", other)):
                main.search_input.setText(query)
                self.assertEqual(self.visible(main), [expected])
            self.filter(main, "errors")
            self.assertEqual(self.visible(main), [other])
            self.mark(main, 0)
            main.tabs.new_tab()
            copied = main.workspace
            main.tabs.new_tab()
            moved = main.workspace
            self.switch(main, original)
            main.tabs.transfer(copied.id, move=False)
            main.tabs.transfer(moved.id, move=True)
            self.assertEqual([p.path for p in original.protocols], [first.path])
            self.assertIsNot(copied.protocols[0], moved.protocols[0])
            self.assertEqual(copied.protocols[0].reader_name, OtherReader.DISPLAY_NAME)

            app, excel, sheet = Mock(), Mock(), Mock()
            app.Workbooks.Open.return_value = excel
            excel.ReadOnly, excel.FullName = True, str(other)
            excel.Worksheets.return_value = sheet
            sheet.ExportAsFixedFormat.side_effect = lambda _, output, *args: write_pdf(output)
            session = Mock()

            def render(version, source, path):
                reader = next(module for module in readers.READERS if module.VERSION == version)
                render_workbook(app, reader.prepare_pdf, source, path, object())

            session.render.side_effect = render
            with patch.object(OtherReader, "prepare_pdf", wraps=OtherReader.prepare_pdf) as adapter:
                [result] = create_pdfs(plan_pdf([other], self.root), session_factory=lambda: session)
                adapter.assert_called_once_with(excel, other)
            self.assertEqual(result.status, "created")
            self.assertEqual(session.render.call_args.args[0], OtherReader.VERSION)
            self.assertEqual([call.args[0] for call in excel.Worksheets.call_args_list], ["Лист печати", "Приложение"])
            self.assertEqual(len(PdfReader(self.root / "other.pdf").pages), 2)
