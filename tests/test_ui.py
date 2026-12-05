import json
import os
from dataclasses import replace
from datetime import date
from errno import ENOSPC
from pathlib import Path
import sqlite3
from tempfile import TemporaryDirectory
from threading import Event
from time import perf_counter
from types import SimpleNamespace
import unittest
from unittest.mock import patch
from urllib.error import URLError

from openpyxl import load_workbook
from PySide6.QtCore import QEventLoop, QPoint, QTimer, Qt
from PySide6.QtGui import QColor, QPalette
from PySide6.QtTest import QTest
from PySide6.QtWidgets import (
    QApplication, QComboBox, QDialog, QFileDialog, QFormLayout, QLabel, QLineEdit, QPushButton, QRadioButton, QStyle,
    QStyleOptionButton, QTableView, QToolButton, QTreeWidget,
)

from arshin_generator.arshin import (NS, SCHEMA_HASH, Schema, export, format_packets, open_xml, result_element,
                                      signature, verify_disk_content)
from arshin_generator.confirmations import protocol_key
from arshin_generator.domain import Datum, RegistryEntry
from arshin_generator.readers import read_protocol
from arshin_generator.public_registry import REGISTRY_TTL
from arshin_generator.pdf_export import PdfResult
from arshin_generator.storage import Storage
from arshin_generator.source_files import CHANGED, UNAVAILABLE, check_content
from arshin_generator.registry import EquipmentCandidate, EquipmentLookup, lookup_equipment, lookup_key
from arshin_generator.ui.export_history import HistoryPage
from arshin_generator.ui.dialogs import XmlPage
from arshin_generator.ui.main import ImportThread, MainWindow
from arshin_generator.ui.style import apply_theme
from arshin_generator.ui.protocols import ProtocolPage, serial_summary
from arshin_generator.verification import RegistrySession, TypeLookup
from tests.qt_environment import application
from tests.test_workflow import SAMPLE_METHOD, control_protocol, equipment, fixture, seed_lab
from tests.test_public_registry import FixtureClient, etalon, mieta, registry_http


def contrast(foreground, background):
    def luminance(color):
        red, green, blue, _ = color.getRgbF()
        linear = [value / 12.92 if value <= 0.04045 else ((value + 0.055) / 1.055) ** 2.4
                  for value in (red, green, blue)]
        return sum(weight * value for weight, value in zip((0.2126, 0.7152, 0.0722), linear))

    lower, upper = sorted([luminance(foreground), luminance(background)])
    return (upper + 0.05) / (lower + 0.05)


def preview_fields(dialog):
    rows = {}
    for form in dialog.scroll.widget().findChildren(QFormLayout):
        for index in range(form.rowCount()):
            caption = form.itemAt(index, QFormLayout.ItemRole.LabelRole).widget()
            field = form.itemAt(index, QFormLayout.ItemRole.FieldRole).widget()
            rows[caption.text()] = field.text()
    return rows


class InterfaceTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")
        cls.app = application()
        apply_theme(cls.app)

    def test_selection_contrast_is_independent_of_system_palette(self):
        role = QPalette.ColorRole
        group = QPalette.ColorGroup
        dark = QPalette()
        dark.setColor(role.Window, QColor("#172239"))
        dark.setColor(role.WindowText, QColor("#080a10"))
        dark.setColor(role.Highlight, QColor("#002754"))
        dark.setColor(role.HighlightedText, QColor("#101419"))
        self.app.setPalette(dark)
        apply_theme(self.app)

        combo = QComboBox()
        combo.addItems(["Первичная", "Периодическая"])
        widgets = [QLineEdit(), QTableView(), QTreeWidget(), combo, combo.view()]
        for widget in widgets:
            widget.ensurePolished()
            palette = widget.palette()
            for state in (group.Active, group.Inactive, group.Disabled):
                with self.subTest(widget=widget.metaObject().className(), state=state):
                    self.assertGreaterEqual(contrast(palette.color(state, role.HighlightedText),
                                                     palette.color(state, role.Highlight)), 4.5)


    def window(self, folder, *, online=False, registry_session=None):
        main = MainWindow(Storage(folder / "ui.sqlite3"), Schema(), online=online, registry_session=registry_session)

        def close():
            if folder.is_dir():
                main.close()
            else:
                main.expiry_timer.stop()
                main.hide()

        self.addCleanup(close)
        return main

    def wait_for_import(self, main):
        while task := main.thread or main.lookup_thread or main.xml_thread or main.source_open_task:
            loop = QEventLoop()
            task.finished.connect(loop.quit)
            QTimer.singleShot(5000, loop.quit)
            loop.exec()
            self.assertFalse(task in (main.thread, main.lookup_thread, main.xml_thread, main.source_open_task))

    def test_journal_adds_only_new_protocols_and_reports_bad_links(self):
        from tests.test_journal import saved_journal

        with TemporaryDirectory() as directory:
            root = Path(directory)
            main = self.window(root)
            first = fixture(root / "Первый.xlsx", "Первый", "001B6")
            second = fixture(root / "Второй.xlsx", "Второй", "002B6")
            main.protocols = [first]
            main.recheck()
            journal = root / "Журнал.xlsx"
            saved_journal(journal, [
                ("Обработан", "Первый", first.path.name), ("Обработан", "Второй", second.path.name),
                ("Обработан", "Потерян", "Потерян.xlsx"), ("Обработан", "Нет ссылки", ""),
            ])
            with patch("arshin_generator.ui.main.QFileDialog.getOpenFileName", return_value=(str(journal), "")):
                main.journal_btn.click()
                self.wait_for_import(main)
                self.assertIs(main.protocols[0], first)
                self.assertEqual(len(main.protocols), 2)
                self.assertIn("добавлено: 1 · Уже загружено: 1 · Не найдено: 1", main.journal_status.text())
                main.journal_btn.click()
                self.wait_for_import(main)
                self.assertEqual(len(main.protocols), 2)
                self.assertIn("добавлено: 0 · Уже загружено: 2", main.journal_status.text())
            main.close()

    def test_sorting_restores_path_selection_marks_and_saved_type(self):
        with TemporaryDirectory() as directory:
            root = Path(directory)
            main = self.window(root)
            high = fixture(root / "П-10.xlsx", "П-10", "005B6", count=10)
            low = fixture(root / "П-2.xlsx", "П-2", "002B6", count=2)
            main.protocols = [high, low]
            main.recheck()
            main.source.selectRow(0)
            main.source_model.set_marks({low.path})
            main.sort_protocols(1)
            self.assertEqual([p for p, _ in main.source_model.rows], [low, high])
            self.assertEqual(main.source.currentIndex().row(), 1)
            self.assertEqual(main.source_model.visible_marks(), {low.path})
            main.sort_protocols(3)
            main.sort_protocols(3)
            self.assertEqual([p for p, _ in main.source_model.rows], [high, low])
            main.close()
            reopened = self.window(root)
            self.assertEqual(reopened.workspace.sort_column, 3)
            self.assertTrue(reopened.workspace.sort_descending)
            self.assertEqual([values[2] for _, values in reopened.source_model.rows], ["ТСП/ТСМ"] * 2)
            self.assertFalse(reopened.can_export)
            reopened.close()

    def test_status_column_alignment_and_sort_indicator(self):
        with TemporaryDirectory() as directory:
            root = Path(directory)
            main = self.window(root)
            loaded = fixture(root / "Книга.xlsx", "Книга", "001B6")
            failed = replace(loaded, path=root / "Ошибка.xlsx", error="Ошибка чтения")
            main.protocols = [loaded, failed]
            main.recheck()
            main.show()
            self.app.processEvents()
            header = main.source.horizontalHeader()
            model = main.source_model
            role = Qt.ItemDataRole.TextAlignmentRole
            for value in (model.headerData(4, Qt.Orientation.Horizontal, role), model.index(0, 4).data(role)):
                self.assertEqual(value, Qt.AlignmentFlag.AlignLeft | Qt.AlignmentFlag.AlignVCenter)
            self.assertFalse(model.index(0, 4).data(Qt.ItemDataRole.DecorationRole).isNull())
            pos = QPoint(header.sectionViewportPosition(4) + 10, header.height() // 2)
            QTest.mouseClick(header.viewport(), Qt.MouseButton.LeftButton, pos=pos)
            self.assertEqual(header.sortIndicatorSection(), 4)
            order = header.sortIndicatorOrder()
            first = model.rows[0][0].path
            QTest.mouseClick(header.viewport(), Qt.MouseButton.LeftButton, pos=pos)
            self.assertNotEqual(header.sortIndicatorOrder(), order)
            self.assertNotEqual(model.rows[0][0].path, first)

    def test_protocol_columns_fill_viewport_and_keep_preferences(self):
        with TemporaryDirectory() as directory:
            root = Path(directory)
            main = self.window(root)
            main.protocols = [fixture(root / "Книга.xlsx", "Книга", "001B6")]
            main.recheck()
            main.show()
            header = main.source.horizontalHeader()
            main.resize(1100, 620)
            self.app.processEvents()
            self.app.processEvents()
            self.assertEqual(header.length(), main.source.viewport().width())
            header.resizeSection(2, 165)
            header.resizeSection(1, 225)
            self.app.processEvents()
            self.assertEqual(header.sectionSize(2), 165)
            self.assertEqual(header.sectionSize(1), 225)
            main.close()
            reopened = self.window(root)
            self.assertEqual(reopened.protocol_columns.preferred[2], 165)
            self.assertEqual(reopened.protocol_columns.preferred[1], 225)
            self.assertEqual(reopened.protocol_columns.fill_column, 4)
            reopened.close()

    def test_fixed_journal_setting_and_fallback_keep_saved_path(self):
        from arshin_generator.journal import journal_settings
        from tests.test_journal import saved_journal

        with TemporaryDirectory() as directory:
            root = Path(directory)
            main = self.window(root)
            journal = root / "Журнал.xlsx"
            book = fixture(root / "Книга.xlsx", "Книга", "001B6")
            saved_journal(journal, [("Обработан", "Книга", book.path.name)])
            main.laboratory_settings()
            settings = main.settings_page
            settings.fixed_journal.click()
            settings.journal_path.setText(str(journal))
            settings.save()
            self.assertEqual(journal_settings(main.storage), ("fixed", str(journal)))
            with patch("arshin_generator.ui.main.QFileDialog.getOpenFileName") as choose:
                main.journal_btn.click()
                self.wait_for_import(main)
                choose.assert_not_called()
            self.assertEqual([p.path for p in main.protocols], [book.path])
            journal.rename(root / "Резерв.xlsx")
            with patch("arshin_generator.ui.main.QFileDialog.getOpenFileName", return_value=("", "")) as choose:
                main.journal_btn.click()
                self.wait_for_import(main)
                choose.assert_called_once()
            self.assertEqual(journal_settings(main.storage), ("fixed", str(journal)))
            main.close()

    def test_one_output_button_tracks_successful_formats_and_workspaces(self):
        with TemporaryDirectory() as directory:
            root = Path(directory)
            main = self.window(root)
            first = fixture(root / "Первая.xlsx", "Первая", "001B6")
            second = fixture(root / "Вторая.xlsx", "Вторая", "002B6")
            pdf_folder = root / "PDF"
            pdf_folder.mkdir()
            main.storage.set_setting("pdf_folder", str(pdf_folder))
            plan = SimpleNamespace(ready_only=False, results=[None])
            exporter = main.workspace.id

            def pdf_batch(items):
                def render(jobs, *, replace_existing, progress):
                    progress(jobs[0].source, 1, len(jobs))
                    return items

                with patch("arshin_generator.ui.pdf.create_pdfs", side_effect=render):
                    main.pdf.start([first.path, second.path])
                    self.assertFalse(main.pdf.indicator.isHidden())
                    loop = QEventLoop()
                    main.pdf.thread.finished.connect(loop.quit)
                    QTimer.singleShot(5000, loop.quit)
                    loop.exec()
                    self.assertIsNone(main.pdf.thread)
                    self.assertTrue(main.pdf.indicator.isHidden())

            main.report_saved_xml([root / "Пакет.xml"], False, plan)
            self.assertEqual(main.pdf.open.toolTip(), str(root))
            main.activity.update_progress("Чтение протоколов Excel", 2, 5)
            pdf_batch([PdfResult(first.path, "created"), PdfResult(second.path, "error", "Ошибка второго файла")])
            self.assertFalse(main.activity.isHidden())
            main.activity.hide()
            self.assertEqual(main.pdf.open.toolTip(), str(pdf_folder))
            self.assertIn("Ошибок: 1", main.pdf.status.text())
            main.report_saved_xml([root / "Пакет_001.xml", root / "Пакет_002.xml"], False, plan)
            self.assertEqual(main.pdf.open.toolTip(), str(root))
            self.assertIn("файлов 2", main.pdf.status.text())
            pdf_batch([PdfResult(first.path, "error", "Ошибка")])
            self.assertEqual(main.pdf.open.toolTip(), str(root))
            self.assertIn("Последнее сохранение — XML", main.pdf.status.text())
            with patch("arshin_generator.ui.pdf.QDesktopServices.openUrl", return_value=True) as open_url:
                main.pdf.open.click()
                self.assertEqual(Path(open_url.call_args.args[0].toLocalFile()), root)
            main.tabs.new_tab()
            self.assertTrue(main.pdf.footer.isHidden())
            main.tabs.bar.setCurrentIndex(main.tabs.index(exporter))
            self.assertFalse(main.pdf.footer.isHidden())
            main.close()

    def test_preview_remembers_collapsed_sections_and_explains_measurements(self):
        with TemporaryDirectory() as directory:
            root = Path(directory)
            main = self.window(root)
            protocol = fixture(root / "Книга.xlsx", "Книга", "001B6", complete=False)
            main.protocols = [protocol]
            main.recheck()
            page = ProtocolPage(main, protocol)
            page.show()
            self.app.processEvents()
            def section():
                return next(b for b in page.scroll.widget().findChildren(QToolButton)
                            if b.text() == "Сведения о поверке")

            self.assertEqual(page.instrument_model.rows[0][1][2], "Не завершены измерения")
            self.assertTrue(section().isChecked())
            self.assertEqual(section().arrowType(), Qt.ArrowType.DownArrow)
            self.assertGreater(section().width(), section().sizeHint().width())
            self.assertIn("background: transparent", section().styleSheet())
            self.assertNotIn("protocolSectionHeader", page.open_excel_btn.styleSheet())
            QTest.mouseClick(section(), Qt.MouseButton.LeftButton,
                             pos=QPoint(section().width() - 3, section().height() // 2))
            self.assertEqual(section().arrowType(), Qt.ArrowType.RightArrow)
            page.refresh()
            self.assertFalse(section().isChecked())
            self.assertEqual(section().arrowType(), Qt.ArrowType.RightArrow)
            self.assertTrue(any("Не завершены измерения" in item.text() for item in page.findChildren(QLabel)))
            page.close()
            main.close()

    def test_import_progress_for_small_and_large_batches(self):
        with TemporaryDirectory() as directory:
            root = Path(directory)
            main = self.window(root)
            for size, stride in ((50, 1), (51, 8)):
                for mode in ("files", "reload", "journal"):
                    with self.subTest(size=size, mode=mode):
                        paths = [root / f"{i}.xlsx" for i in range(size)]
                        options = {"reload": ([], {}, True)} if mode == "reload" else {}
                        if mode == "journal":
                            options["journal"] = root / "Журнал.xlsm"
                        thread = ImportThread(paths, main.storage, main, **options)
                        events = []
                        thread.progress.connect(lambda done, total: events.append((done, total)))
                        with patch.object(thread, "input_files", return_value=paths), \
                                patch.object(thread, "read_journal_protocol", return_value=None), \
                                patch("arshin_generator.ui.main.paths_to_reload", return_value=paths), \
                                patch("arshin_generator.ui.main.read_protocol", return_value=None), \
                                patch("arshin_generator.ui.main.journal_links",
                                      return_value=[SimpleNamespace(path=path) for path in paths]):
                            thread.run()
                        self.assertEqual(events, [(n, size) for n in [*range(0, size, stride), size]])

    def test_imports_old_and_new_protocol_formats_into_one_workspace(self):
        from tests.test_named_protocols import named_fixture

        with TemporaryDirectory() as directory:
            root = Path(directory)
            main = self.window(root)
            old = fixture(root / "Старый.xlsx", "Старый", "999B6", sticker="")
            rtd = named_fixture(root / "ТСМ.xlsx", model="ТСМ-0193", dual=True)
            tpp = named_fixture(root / "ТПП.xlsx", model="ТПП-0392", points=1)
            tpr = named_fixture(root / "ТПР.xlsx", model="ТПР-0192", execution="02", primary=False)
            main.import_paths([p.path for p in (old, rtd, tpp, tpr)])
            self.wait_for_import(main)
            self.assertEqual(main.tabs.bar.count(), 1)
            self.assertEqual([p.reader for p in main.protocols], [p.reader for p in (old, rtd, tpp, tpr)])
            table_formats = [values[1][2] for values in main.source_model.rows]
            self.assertEqual(table_formats, ["ТСП/ТСМ", "ТСП/ТСМ", "ТПП/ТПР", "ТПП/ТПР"])
            preview = ProtocolPage(main, main.protocols[-1])
            texts = [label.text() for label in preview.findChildren(QLabel)]
            self.assertIn("ТПР-0192-02", texts)
            self.assertIn("Фактический владелец", texts)
            preview.deleteLater()
            main.close()

    def test_tpp_preview_groups_incomplete_measurements_without_block_addresses(self):
        from tests.test_named_protocols import named_fixture

        with TemporaryDirectory() as directory:
            root = Path(directory)
            main = self.window(root)

            def missing_measurements(book):
                for row in (20, 30, 40, 50, 60):
                    book["Таблицы"][f"F{row}"] = None
                book["Оборудование"]["F2"] = None

            protocol = named_fixture(root / "ТПП.xlsx", raw="0001–0005B6", primary=False,
                                     serials=tuple(f"{i:04d}B6" for i in range(1, 6)),
                                     customize=missing_measurements)
            main.protocols = [protocol]
            main.recheck()
            page = ProtocolPage(main, protocol)
            detail = "\n".join(label.text() for label in page.findChildren(QLabel))
            self.assertEqual(detail.count("Не завершены измерения"), 1)
            self.assertIn("5 СИ (0001B6, 0002B6, 0003B6, 0004B6 и ещё 1)", detail)
            self.assertEqual(detail.count("Не выбраны средства поверки"), 1)
            self.assertNotIn("Таблицы!A20", detail)
            self.assertNotIn("Отчёт!E2364", detail)
            self.assertFalse(main.can_export)
            page.close()
            main.close()

    def verify_protocols(self, main):
        main.workspace.type_lookups = {"56560-14": TypeLookup(title="Термопреобразователи сопротивления")}
        main.workspace.lookups = {
            lookup_key(item, p.fields["verification_date"].value): EquipmentLookup("found", "", (
                EquipmentCandidate(RegistryEntry(
                    item.description, item.source_id, item.serial, item.name, item.category, item.registration,
                    item.type_number, item.serial, "manufactureNum", "2025-01-01", "2027-01-14",
                    "Ответ реестра для теста", "Публичный ФИФ ОЕИ", public_id=f"карточка-{item.serial}",
                    automatic=True, version_hash=f"версия-{item.serial}",
                ), "", True),
            ))
            for p in main.protocols for item in p.equipment
        }
        main.recheck()

    def test_control_protocol_repeat_export_with_confirmation(self):
        with TemporaryDirectory() as directory:
            path = Path(directory)
            main = self.window(path)
            file = path / "Мой XML.xml"
            main.import_paths([control_protocol(path / "Изолированное испытание.xlsx", kind="периодической")])
            self.wait_for_import(main)
            [protocol] = main.protocols
            main.storage.save_confirmation("protocol", protocol_key(protocol), {
                "verification_type": "2", "sign_cipher": "ТСТ", "calibration": False, "valid_date": "2027-01-14",
            }, "Сохранившиеся реквизиты", "Тест")
            self.assertEqual(main.source_model.headers, ("", "Протокол", "Тип протокола", "Приборов", "Состояние"))
            self.assertEqual(main.source.verticalHeader().defaultSectionSize(), 36)
            self.verify_protocols(main)
            self.assertTrue(main.export_btn.isEnabled())
            self.assertEqual(main.source_model.rows[0][1][2:], ("ТСП/ТСМ", 25, "Готов"))
            self.assertFalse(main.notice.text())
            overview = ProtocolPage(main, protocol)
            self.assertEqual(overview.findChildren(QLineEdit), [overview.year_input])
            self.assertEqual(overview.year_input.text(), "")
            texts = "\n".join(label.text() for label in overview.findChildren(QLabel))
            self.assertIn("56560-14 · Термопреобразователи сопротивления", texts)
            self.assertIn("Тип СИ в реестре ФИФ ОЕИ", texts)
            self.assertIn("ТСМ-0193-01", texts)
            self.assertIn("Модификация СИ", texts)
            self.assertNotIn("Модель и модификация", texts)
            self.assertIn("Готов к выгрузке", texts)
            self.assertIn("Владелец СИ", texts)
            self.assertIn("ФИО поверителя", texts)
            self.assertIn("Документ на методику поверки", texts)
            self.assertIn("22.11.2026", texts)
            self.assertIn("Приборов: 25 · Пригодны: 25 · Непригодны: 0", texts)
            self.assertIn("009W6–033W6 (25 приборов)", texts)
            self.assertNotIn("Причины непригодности", texts)
            self.assertIn("Средства поверки: проверено 7 из 7",
                          [button.text() for button in overview.findChildren(QToolButton)])
            self.assertEqual(set(overview.equipment_models), {"mieta", "mis"})
            self.assertEqual(overview.instrument_model.rowCount(), 3)
            overview.serial_toggle.click()
            self.assertEqual(overview.serial_toggle.text(), "Свернуть")
            preview_serials = [row[1][0] for row in overview.instrument_model.rows]
            overview.serial_toggle.click()
            self.assertEqual(overview.instrument_model.rowCount(), 3)
            reviewed_equipment = [row[1][2] for model in overview.equipment_models.values() for row in model.rows]
            self.assertIn("90001.06.2Р.00000001", reviewed_equipment)
            overview.close()

            with patch.object(main, "choose_xml_path", return_value=file) as dialog, \
                    patch("arshin_generator.ui.main.message") as prompt:
                main.export_btn.click()
                self.wait_for_import(main)
                self.assertEqual(dialog.call_args.args[0].name, "СИ-Экспорт_П-Т1-з2-1260-26.xml")
                prompt.assert_not_called()
            self.assertEqual(main.pdf.status.text(), f"XML сохранён: 25 записей · файлов 1 · {file.name}")
            self.assertEqual(main.pdf.open.toolTip(), str(file.parent))
            root, issues, _ = open_xml(file, main.schema)
            self.assertFalse(issues)
            self.assertEqual([signature(r) for r in root], [signature(result_element(r)) for r in main.results])
            self.assertFalse(root.findall(f".//{{{NS}}}stickerNum"))
            self.assertEqual(root.findtext(f".//{{{NS}}}docTitle"), SAMPLE_METHOD)
            self.assertEqual(root.xpath("g:result/g:miInfo/g:singleMI/g:manufactureNum/text()", namespaces={"g": NS}),
                             preview_serials)
            exported_equipment = root[0].xpath("g:means/g:mieta/g:number/text() | g:means/g:mis/g:mi/g:typeNum/text()",
                                               namespaces={"g": NS})
            self.assertCountEqual(exported_equipment, reviewed_equipment)
            self.assertEqual([r.instrument.serial for r in main.results], [f"{i:03d}W6" for i in range(9, 34)])
            for record in main.results:
                self.assertEqual(len(record.equipment), 7)
                self.assertIs(record.value("sign_pass"), True)
                self.assertIs(record.value("sign_mi"), False)
                self.assertEqual(record.value("valid_date"), "2030-11-21")
            [history] = main.storage.history()
            self.assertEqual(history["schema_hash"], SCHEMA_HASH)
            self.assertEqual(history["directory"], str(path))
            self.assertEqual(json.loads(history["files"]), [file.name])
            viewer = XmlPage(main, [file], main.schema, main.storage.export_context(history["id"]))
            viewer.search.setText("009W6")
            self.assertEqual(viewer.model.rowCount(), 1)
            self.assertIn("соответствует", viewer.status.text())
            viewer.close()
            repeated = path / "Повтор.xml"
            with patch.object(main, "choose_xml_path", return_value=repeated) as dialog, \
                    patch("arshin_generator.ui.main.message") as prompt, \
                    patch("arshin_generator.ui.main.confirm_repeat_export", return_value=True) as confirm:
                main.export_btn.click()
                self.wait_for_import(main)
                prompt.assert_not_called()
                dialog.assert_called_once()
                confirm.assert_called_once()
                [match] = confirm.call_args.args[1]
                self.assertEqual((match.matched, match.total, match.identical), (25, 25, 25))
            self.assertEqual(repeated.read_bytes(), file.read_bytes())
            self.assertEqual(len(main.storage.history()), 2)
            main.close()

    def test_open_excel_uses_current_original_without_rechecking(self):
        with TemporaryDirectory() as directory:
            path = Path(directory)
            main = self.window(path)
            first = fixture(path / "Первый файл.xlsx", "ТЕСТ-1", "001B6")
            second = fixture(path / "Второй файл.xlsm", "ТЕСТ-2", "002B6")
            main.protocols = [first, second]
            main.recheck()
            dialog = ProtocolPage(main, first)
            before = {p.path: p.path.read_bytes() for p in (first, second)}
            with patch("arshin_generator.ui.protocols.QDesktopServices.openUrl", return_value=True) as launch, \
                    patch("arshin_generator.ui.protocols.message") as error, \
                    patch.object(main, "recheck") as recheck, \
                    patch.object(main, "start_registry_checks") as check:
                dialog.open_excel_btn.click()
                self.wait_for_import(main)
                dialog.selector.setCurrentIndex(1)
                dialog.open_excel_btn.click()
                self.wait_for_import(main)
                self.assertEqual([Path(call.args[0].toLocalFile()) for call in launch.call_args_list],
                                 [first.path, second.path])
                error.assert_not_called()
                check.assert_not_called()
                recheck.assert_not_called()
            self.assertEqual({p: p.read_bytes() for p in before}, before)
            dialog.close()

    def test_open_excel_reports_missing_file_and_failed_association(self):
        with TemporaryDirectory() as directory:
            path = Path(directory)
            main = self.window(path)
            protocol = fixture(path / "Файл.xltm", "ТЕСТ", "001B6")
            main.protocols = [protocol]
            main.recheck()
            dialog = ProtocolPage(main)
            with patch("arshin_generator.ui.protocols.QDesktopServices.openUrl", return_value=False) as launch, \
                    patch("arshin_generator.ui.protocols.message") as error:
                dialog.open_excel_btn.click()
                self.wait_for_import(main)
                launch.assert_called_once()
                error.assert_called_once()
                protocol.path.rename(path / "Перемещённый.xltm")
                launch.reset_mock()
                error.reset_mock()
                dialog.open_excel_btn.click()
                self.wait_for_import(main)
                launch.assert_not_called()
                self.assertEqual(error.call_args.args[2],
                                 "Не удалось открыть исходный протокол. Проверьте, существует ли файл.")
                error.assert_called_once()
            dialog.close()

    def test_preview_identifies_only_failed_instruments_in_a_separate_section(self):
        with TemporaryDirectory() as directory:
            path = Path(directory)
            file = path / "mixed.xlsx"
            fixture(file, "ТЕСТ-СМЕШАННЫЙ", "unused", count=2, sticker="")
            workbook = load_workbook(file)
            workbook["Таблицы"]["C19"] = "не годны к применению"
            workbook["Таблицы"]["F20"] = "Отклонение за пределами допуска"
            workbook["Таблицы"]["H37"] = 101
            workbook["Данные"]["I3"] = "НЕ СООТВЕТСТВУЕТ"
            workbook["Отчёт"]["A45"] = "Заключение: СИ не годны к применению."
            workbook.save(file)
            workbook.close()
            protocol = read_protocol(file)
            main = self.window(path)
            seed_lab(main.storage)
            main.protocols = [protocol]
            self.verify_protocols(main)
            self.assertTrue(main.can_export)
            dialog = ProtocolPage(main, protocol)
            texts = [label.text() for label in dialog.findChildren(QLabel)]
            self.assertIn("Приборов: 2 · Пригодны: 1 · Непригодны: 1", texts)
            self.assertEqual([row[1] for row in dialog.instrument_model.rows],
                             [("001B6", "2026", "Пригодно"), ("002B6", "2026", "Непригодно")])
            self.assertEqual(preview_fields(dialog)["Причины непригодности"], "Отклонение за пределами допуска")
            self.assertIsNone(dialog.serial_toggle)
            payload, _ = format_packets(main.results, main.schema)[0]
            root, issues, _ = main.schema.inspect(payload)
            self.assertFalse(issues)
            self.assertEqual(root.xpath("g:result[g:inapplicable]/g:miInfo/g:singleMI/g:manufactureNum/text()",
                                        namespaces={"g": NS}), ["002B6"])
            self.assertIsNone(root[1].find(f"{{{NS}}}validDate"))
            dialog.close()

    def test_large_batch_keeps_exact_numbers_in_one_scroll_area(self):
        with TemporaryDirectory() as directory:
            path = Path(directory)
            protocol = fixture(path / "large.xlsx", "ТЕСТ-ПАРТИЯ", "unused", count=500, sticker="")
            irregular = (("003412", "003412"), ("005412", "005412"), ("1548-3-1", "1548-3-1"), ("900В6", "900B6"))
            for index, (original, normalized) in enumerate(irregular):
                protocol.instruments[index] = replace(protocol.instruments[index], raw=original, serial=normalized)
            main = self.window(path)
            seed_lab(main.storage)
            main.protocols = [protocol]
            self.verify_protocols(main)
            main.resize(680, 440)
            main.show()
            main.open_protocol(protocol)
            dialog = main.pages.currentWidget()
            self.app.processEvents()
            labels = dialog.findChildren(QLabel)
            self.assertEqual(dialog.instrument_model.rowCount(), 3)
            self.assertIn("003412, 005412, 1548-3-1 и ещё 497", [label.text() for label in labels])
            dialog.serial_toggle.click()
            self.app.processEvents()
            self.assertEqual(len(dialog.findChildren(QLabel)), len(labels))
            numbers = [row[1][0] for row in dialog.instrument_model.rows]
            self.assertEqual(len(numbers), 500)
            self.assertEqual(numbers[3], "900B6")
            self.assertEqual(numbers[-1], "500B6")
            self.assertGreater(dialog.scroll.verticalScrollBar().maximum(), 0)
            self.assertEqual(dialog.scroll.horizontalScrollBar().maximum(), 0)
            self.assertTrue(all(view.verticalScrollBarPolicy() == Qt.ScrollBarPolicy.ScrollBarAlwaysOff
                                for view in dialog.findChildren(QTableView)))
            dialog.close()

    def test_range_requires_uninterrupted_sequence_and_exact_format(self):
        for numbers in (
            ["009W6", "010W6", "012W6", "013W6"],
            ["001", "002", "003", "0004"],
            ["9W6", "10W6", "11W6", "12W6"],
            ["1A6", "2A6", "3A7", "4A6"],
            ["001-1-2", "002-1-2", "003-1-2", "004-1-2"],
            ["013W6", "012W6", "011W6", "010W6"],
        ):
            with self.subTest(numbers=numbers):
                self.assertEqual(serial_summary(numbers), ", ".join(numbers[:3]) + " и ещё 1")
        self.assertEqual(serial_summary(["009W6", "010W6", "011W6", "012W6"]), "009W6–012W6 (4 прибора)")

    def test_missing_fields_and_measurements_allow_registry_checks_and_correction_reuses_cache(self):
        with TemporaryDirectory() as directory, registry_http() as server:
            path = Path(directory)
            file = path / "Проверка.xlsx"
            fixture(file, "ТЕСТ-ПОВТОР", "001B6", complete=False, sticker="", owner="", method="")
            main = self.window(path, online=True, registry_session=RegistrySession(opener=server.opener))
            main.import_paths([file])
            self.wait_for_import(main)
            self.assertEqual(sum(server.calls.values()), 3)
            self.assertFalse(main.export_all_action.isEnabled())
            [record] = main.results
            self.assertTrue(record.incomplete_measurements)
            common = " ".join(record.shared_issues)
            self.assertIn("Не указан владелец СИ", common)
            self.assertIn("Не указана методика поверки", common)
            self.assertIn("лист «Отчёт», ячейку A33", common)
            self.assertTrue(record.equipment)
            self.assertFalse(record.registry_issues or record.registry_pending)
            overview = ProtocolPage(main, main.protocols[0])
            self.assertEqual(overview.findChildren(QLineEdit), [overview.year_input])
            self.assertEqual(overview.equipment_models["mis"].rows[0][1][-1], "Проверено")
            overview.close()

            updated = fixture(file, "ТЕСТ-ПОВТОР", "001B6", sticker="")
            self.assertNotEqual(updated.digest, record.protocol.digest)
            main.recheck_btn.click()
            self.wait_for_import(main)
            self.assertEqual([p.digest for p in main.protocols], [updated.digest])
            self.assertEqual(sum(server.calls.values()), 3)
            self.assertTrue(main.can_export)
            main.close()

    def test_local_and_registry_diagnostics_show_partial_equipment_results(self):
        def customize(book):
            catalog, tables = book["Оборудование"], book["Таблицы"]
            catalog["A2"], catalog["C2"] = "11111-11", "#N/A"
            for row, fields in enumerate((
                ("32777-06", "Эталон", "003342", "ФИФ без №"),
                ("10000-10", "Просроченное средство", "002", "г/р"),
                ("22222-22", "Средство без категории", "003", "неверно"),
            ), 3):
                number, name, serial, _ = fields
                caption = f"{number} {name} № {serial}"
                catalog.append((*fields, caption))
                tables[f"A{row + 8}"] = caption

        with TemporaryDirectory() as directory, registry_http() as server:
            path = Path(directory)
            main = self.window(path, online=True, registry_session=RegistrySession(opener=server.opener))
            standard = mieta("41", "32777.06.2Р.01000001", "ГПС 1")
            standard[1]["cresults"][0]["verification_date"] = "01.01.2026"
            server.standards = [standard]
            server.valid_until = "2026-01-01"
            workbook = fixture(path / "both.xlsx", "Обе проверки", "001B6", owner="", complete=False,
                               sticker="", customize=customize)
            main.import_paths([workbook.path])
            self.wait_for_import(main)
            [record] = main.results
            self.assertEqual({entry.category for entry in record.equipment}, {"mieta"})
            self.assertIn("Не указан владелец СИ", " ".join(record.data_issues))
            self.assertNotIn("срок поверки средства истёк", " ".join(record.data_issues).lower())
            self.assertIn("Срок поверки средства истёк", " ".join(record.registry_issues))
            self.assertNotIn("владельца", " ".join(record.registry_issues))
            self.assertEqual(len(main.workspace.requests), 2)
            for prefix in ("/mit?number=56560-14", "/mieta?", "/vri?", "/vri/1-41"):
                self.assertTrue(any(url.startswith(prefix) for url in server.calls), prefix)
            self.assertFalse(any("11111-11" in url or "22222-22" in url for url in server.calls))
            self.assertFalse(main.export_all_action.isEnabled())
            self.assertFalse(main.can_refresh_for_export())
            dialog = ProtocolPage(main)
            labels = [widget.text() for widget in dialog.scroll.widget().findChildren(QLabel)]
            excel = labels[labels.index("Проверка протокола Excel") + 1]
            registry = labels[labels.index("Проверка ФИФ ОЕИ") + 1]
            self.assertIn("Не завершены измерения: 1 СИ", excel)
            self.assertIn("Не указан владелец СИ (Отчёт, J24).", excel)
            self.assertIn("Оборудование!D5", excel)
            self.assertIn("Срок поверки средства истёк", registry)
            self.assertIn("с неверными или неполными реквизитами не проверены", registry)
            self.assertIn("Средства поверки: проверено 1 из 4",
                          [button.text() for button in dialog.findChildren(QToolButton)])
            self.assertEqual([row[-1] for _, row in dialog.equipment_models["mis"].rows],
                             ["Нет корректных реквизитов", "Срок истёк"])
            self.assertEqual(dialog.equipment_models["mieta"].rows[0][1][-1], "Проверено")
            dialog.close()

    def test_registry_queries_require_only_the_relevant_type_number_or_equipment_date(self):
        with TemporaryDirectory() as directory, registry_http() as server:
            path = Path(directory)
            main = self.window(path, online=True, registry_session=RegistrySession(opener=server.opener))
            file = path / "date.xlsx"
            for day in (None, "не дата"):
                with self.subTest(day=day):
                    fixture(file, "Дата", "001B6", day=day, sticker="")
                    main.import_paths([file])
                    self.wait_for_import(main)
                    self.assertFalse(main.workspace.requests)
                    self.assertEqual(sum(server.calls.values()), 1)
                    self.assertEqual(main.workspace.type_lookups["56560-14"].title, "Тип 56560-14")
                    self.assertFalse(main.can_export)
                    dialog = ProtocolPage(main)
                    texts = "\n".join(widget.text() for widget in dialog.scroll.widget().findChildren(QLabel))
                    self.assertIn("Укажите корректную дату поверки", texts)
                    self.assertIn("нужна корректная дата поверки из Excel", texts)
                    self.assertEqual(dialog.equipment_models["mis"].rows[0][1][-1], "Нет корректной даты")
                    dialog.close()

            def invalid_type(book):
                book["Таблицы"]["L27"] = "не номер"
                book["Таблицы"]["C19"] = "не годны к применению"
                book["Таблицы"]["B19"] = "ошибочный номер"

            fixture(file, "Тип", "001B6", sticker="", customize=invalid_type)
            main.import_paths([file])
            self.wait_for_import(main)
            self.assertFalse(main.workspace.type_numbers)
            self.assertEqual([key[1] for key in main.workspace.requests], ["10000-10"])
            self.assertEqual(sum(server.calls.values()), 3)
            self.assertFalse(main.can_export)
            [record] = main.results
            self.assertEqual(len(record.equipment), 1)
            self.assertIn("имеет неверный формат", " ".join(record.data_issues))
            self.assertIn("заключения расходятся", " ".join(record.data_issues))
            self.assertTrue(record.protocol.serial_issue)
            dialog = ProtocolPage(main)
            texts = "\n".join(widget.text() for widget in dialog.scroll.widget().findChildren(QLabel))
            self.assertIn("нужен корректный регистрационный номер из Excel", texts)
            self.assertIn("Средства поверки: проверено 1 из 1",
                          [button.text() for button in dialog.findChildren(QToolButton)])
            self.assertNotIn("Сведения ФИФ ОЕИ подтверждены", texts)
            dialog.close()

    def test_unreadable_files_are_excluded_but_recognized_protocol_without_records_is_checked(self):
        def no_instruments(book):
            book["Данные"]["D2"] = book["Данные"]["G2"] = None
            book["Таблицы"]["B19"] = None

        with TemporaryDirectory() as directory, registry_http() as server:
            path = Path(directory)
            main = self.window(path, online=True, registry_session=RegistrySession(opener=server.opener))
            unsupported = fixture(path / "unsupported.xlsx", "Чужая книга", "001B6",
                                  customize=lambda book: book.remove(book["Списки"]))
            broken = path / "broken.xlsx"
            broken.write_bytes(b"not a workbook")
            main.import_paths([unsupported.path, broken])
            self.wait_for_import(main)
            self.assertFalse(server.calls)
            self.assertFalse(main.workspace.requests or main.workspace.type_numbers or main.results)
            for protocol in main.protocols:
                dialog = ProtocolPage(main, protocol)
                texts = "\n".join(widget.text() for widget in dialog.scroll.widget().findChildren(QLabel))
                self.assertIn("книга не прочитана или её формат не распознан", texts)
                dialog.close()

            workbook = fixture(path / "no-instruments.xlsx", "Без строк", "001B6", sticker="", owner="",
                               customize=no_instruments)
            main.import_paths([workbook.path])
            self.wait_for_import(main)
            self.assertEqual(sum(server.calls.values()), 3)
            self.assertFalse(main.results or main.can_export or main.can_refresh_for_export())
            dialog = ProtocolPage(main, main.protocols[-1])
            texts = "\n".join(widget.text() for widget in dialog.scroll.widget().findChildren(QLabel))
            self.assertIn("Нет результатов измерений", texts)
            self.assertIn("Не указан владелец СИ", texts)
            self.assertIn("Сведения ФИФ ОЕИ подтверждены", texts)
            self.assertIn("Средства поверки: проверено 1 из 1",
                          [button.text() for button in dialog.findChildren(QToolButton)])
            self.assertIsNone(dialog.instrument_model)
            dialog.close()

    def test_outage_does_not_hide_local_errors_or_offer_xml_export(self):
        with TemporaryDirectory() as directory, registry_http() as server:
            path = Path(directory)
            main = self.window(path, online=True, registry_session=RegistrySession(opener=server.opener))
            workbook = fixture(path / "offline.xlsx", "Нет связи", "001B6", owner="", sticker="")
            server.response = lambda *_: (401, {})
            main.import_paths([workbook.path])
            self.wait_for_import(main)
            [record] = main.results
            self.assertIn("Не указан владелец СИ", " ".join(record.data_issues))
            self.assertFalse(record.registry_issues)
            self.assertTrue(record.registry_pending)
            self.assertFalse(main.export_all_action.isEnabled())
            self.assertFalse(main.can_refresh_for_export())
            dialog = ProtocolPage(main)
            labels = [widget.text() for widget in dialog.scroll.widget().findChildren(QLabel)]
            excel = labels[labels.index("Проверка протокола Excel") + 1]
            registry = labels[labels.index("Проверка ФИФ ОЕИ") + 1]
            self.assertIn("Не указан владелец СИ", excel)
            self.assertIn("Нет связи с ФИФ ОЕИ", registry)
            self.assertNotIn("не найден", registry)
            self.assertEqual(dialog.equipment_models["mis"].rows[0][1][-1], "Не удалось проверить")
            dialog.close()

    def test_duplicate_stickers_are_checked_across_ready_and_incomplete_protocols(self):
        with TemporaryDirectory() as directory, registry_http() as server:
            path = Path(directory)
            main = self.window(path, online=True, registry_session=RegistrySession(opener=server.opener))
            first = fixture(path / "first.xlsx", "Один", "001B6")
            second = fixture(path / "second.xlsx", "Два", "002B6", owner="")
            main.import_paths([first.path, second.path])
            self.wait_for_import(main)
            self.assertEqual(sum(server.calls.values()), 3)
            self.assertEqual(len(main.results), 2)
            for record in main.results:
                self.assertIn("Один номер наклейки указан у нескольких результатов.", record.data_issues)
                self.assertFalse(record.registry_issues or record.registry_pending)
            self.assertFalse(main.can_export)
            self.assertFalse(main.can_refresh_for_export())
            with patch.object(main, "choose_xml_path") as chooser:
                main.export_xml()
                chooser.assert_not_called()

    def test_all_or_nothing_and_removal_using_button_and_delete(self):
        with TemporaryDirectory() as directory:
            path = Path(directory)
            first = fixture(path / "a.xlsx", "ТЕСТ-1", "001B6", sticker="")
            second = fixture(path / "b.xlsx", "ТЕСТ-2", "002B6", sticker="", method="")
            third = fixture(path / "c.xlsx", "ТЕСТ-3", "003B6", sticker="")
            main = self.window(path)
            for protocol in (first, second, third):
                seed_lab(main.storage)
            main.show()
            main.import_paths([first.path, second.path, third.path])
            self.wait_for_import(main)
            self.verify_protocols(main)
            self.assertEqual(len(main.protocols), 3)
            self.assertFalse(main.remove_btn.isEnabled())
            self.assertEqual(sum(not item.blockers for item in main.results), 2)
            self.assertFalse(main.export_all_action.isEnabled())
            with patch.object(main, "choose_xml_path") as dialog:
                main.export_xml()
                dialog.assert_not_called()
            main.source.selectRow(1)
            self.assertFalse(main.remove_btn.isEnabled())
            state = Qt.CheckState
            model = main.source_model
            header = main.source.horizontalHeader().select_all
            main.source.setCurrentIndex(model.index(1, 0))
            self.app.processEvents()
            rect = main.source.visualRect(model.index(1, 0))
            QTest.mouseClick(main.source.viewport(), Qt.MouseButton.LeftButton,
                             pos=rect.center())
            self.assertEqual(model.marked_paths, {second.path})
            self.assertEqual(header.checkState(), state.PartiallyChecked)
            self.assertTrue(main.remove_btn.isEnabled())
            main.source.selectRow(0)
            main.source.setFocus()
            QTest.keyClick(main.source, Qt.Key.Key_Delete)
            self.assertEqual([p.path for p in main.protocols], [first.path, third.path])
            self.assertEqual(header.checkState(), state.Unchecked)
            self.assertTrue(main.export_btn.isEnabled())
            model.setData(model.index(0, 0), state.Checked, Qt.ItemDataRole.CheckStateRole)
            with patch.object(main, "choose_xml_path", return_value=path / "all.xml"):
                main.export_btn.click()
                self.wait_for_import(main)
            root, issues, _ = open_xml(path / "all.xml", main.schema)
            self.assertFalse(issues)
            self.assertEqual(root.xpath("g:result/g:miInfo/g:singleMI/g:manufactureNum/text()", namespaces={"g": NS}),
                             ["001B6", "003B6"])
            QTest.mouseClick(header, Qt.MouseButton.LeftButton)
            self.assertEqual(header.checkState(), state.Checked)
            QTest.mouseClick(header, Qt.MouseButton.LeftButton)
            self.assertEqual(header.checkState(), state.Unchecked)
            self.assertFalse(main.remove_btn.isEnabled())
            self.assertTrue(main.export_btn.isEnabled())
            QTest.mouseClick(header, Qt.MouseButton.LeftButton)
            main.remove_btn.click()
            self.assertIn("Протоколов: 0", main.summary.text())
            self.assertFalse(main.remove_btn.isEnabled())
            self.assertFalse(main.export_all_action.isEnabled())
            self.assertTrue(all(protocol.path.is_file() for protocol in (first, second, third)))
            main.close()

    def test_offline_and_unknown_mit_block_despite_saved_equipment(self):
        with TemporaryDirectory() as directory:
            path = Path(directory)
            p = fixture(path / "one.xlsx", "ТЕСТ-ТИП", "001B6", sticker="")
            main = self.window(path)
            seed_lab(main.storage)
            main.storage.save_equipment(equipment())
            main.protocols = [p]
            self.verify_protocols(main)
            self.assertTrue(main.can_export)
            main.workspace.type_lookups["56560-14"] = TypeLookup(issue="В реестре не найден точный тип СИ 56560-14.")
            main.recheck()
            self.assertEqual(main.source_model.rows[0][1][-1], "Требуется исправление")
            type_dialog = ProtocolPage(main, p)
            self.assertIn("не найден точный тип СИ", "\n".join(label.text() for label in type_dialog.findChildren(QLabel)))
            type_dialog.close()
            self.assertFalse(main.can_export)
            item = p.equipment[0]
            key = lookup_key(item, p.fields["verification_date"].value)
            main.workspace.type_lookups["56560-14"] = TypeLookup(title="Термопреобразователи сопротивления")
            main.workspace.lookups[key] = EquipmentLookup("unavailable", "Не удалось подключиться к реестру")
            main.recheck()
            self.assertEqual(main.source_model.rows[0][1][-1], "Не удалось проверить")
            self.assertFalse(main.results[0].data_issues)
            self.assertFalse(main.can_export)
            dialog = ProtocolPage(main, p)
            texts = "\n".join(label.text() for label in dialog.findChildren(QLabel))
            self.assertIn("Средства поверки: проверено 0 из 1",
                          [button.text() for button in dialog.findChildren(QToolButton)])
            self.assertIn("Проверьте связь с ФИФ ОЕИ и нажмите «Перепроверить»", texts)
            self.assertIn("Ошибок в протоколе Excel не обнаружено", texts)
            self.assertNotIn("Сведения ФИФ ОЕИ подтверждены", texts)
            dialog.close()
            main.close()

    def test_incomplete_workbook_groups_measurements_and_short_settings(self):
        with TemporaryDirectory() as directory:
            path = Path(directory)
            main = self.window(path)
            seed_lab(main.storage)
            main.import_paths([control_protocol(path / "Незавершённый.xlsx", complete=False)])
            self.wait_for_import(main)
            self.verify_protocols(main)
            self.assertFalse(main.can_export)
            self.assertIsNone(main.settings_btn.menu())
            dialog = ProtocolPage(main, main.protocols[0])
            detail = "\n".join(label.text() for label in dialog.findChildren(QLabel))
            self.assertEqual(detail.count("Не завершены измерения: 25 СИ"), 1)
            self.assertIn("Приборов: 25 · Пригодны: 0 · Непригодны: 0 · Проблемных: 25", detail)
            self.assertIn("Проверка протокола Excel", detail)
            self.assertNotIn("Готов к выгрузке", detail)
            self.assertIn("Средства поверки: проверено 8 из 8",
                          [button.text() for button in dialog.findChildren(QToolButton)])
            self.assertIn("и ещё 21", detail)
            self.assertEqual(dialog.findChildren(QLineEdit), [dialog.year_input])
            dialog.close()
            main.close()

    def test_other_registered_type_is_verified_separately_and_export_stays_blocked(self):
        def customize(book):
            book["Таблицы"]["L27"] = "34039-07"

        with TemporaryDirectory() as directory, registry_http() as server:
            path = Path(directory)
            main = self.window(path, online=True, registry_session=RegistrySession(opener=server.opener))
            seed_lab(main.storage)
            p = fixture(path / "other.xlsx", "ТЕСТ-ТИП", "009B6", model="ТСП-9204", sticker="", customize=customize)
            main.import_paths([p.path])
            self.wait_for_import(main)
            self.assertTrue(any("/mit?number=34039-07" in url for url in server.calls))
            self.assertEqual(sum(server.calls.values()), 3)
            self.assertEqual(main.workspace.type_lookups, {"34039-07": TypeLookup(title="Тип 34039-07")})
            self.assertFalse(main.export_all_action.isEnabled())
            preview = ProtocolPage(main)
            texts = "\n".join(label.text() for label in preview.findChildren(QLabel))
            self.assertIn("34039-07 · Тип 34039-07", texts)
            self.assertEqual(texts.count("нет подтверждённого правила"), 1)
            self.assertNotIn("не найден", texts)
            self.assertNotIn("имеет неверный формат", texts)
            preview.close()

    def test_preview_groups_instrument_errors_without_print_limit_notice(self):
        def customize(book):
            table = book["Таблицы"]
            table["H35"] = table["H37"] = 101

        with TemporaryDirectory() as directory:
            path = Path(directory)
            main = self.window(path)
            p = fixture(path / "rows.xlsx", "ТЕСТ-ГРУППА", "", count=2, print_limit=1, customize=customize)
            seed_lab(main.storage)
            main.protocols = [p]
            main.recheck()
            preview = ProtocolPage(main)
            texts = "\n".join(label.text() for label in preview.findChildren(QLabel))
            self.assertEqual(texts.count("Результаты измерений не соответствуют заключению"), 1)
            self.assertIn("2 СИ (001B6, 002B6)", texts)
            self.assertNotIn("Данные!I", texts)
            self.assertNotIn("Таблицы!C35:J36", texts)
            self.assertNotIn("Печатная вместимость", texts)
            self.assertEqual(texts.count("Проверка протокола Excel"), 1)
            self.assertFalse(main.can_export)
            preview.close()

    def test_equipment_preview_accepts_model_differences_but_reports_serial_mismatch(self):
        with TemporaryDirectory() as directory:
            path = Path(directory)
            main = self.window(path)
            seed_lab(main.storage)
            p = fixture(path / "equipment.xlsx", "ТЕСТ-СРЕДСТВО", "009B6", sticker="")
            main.protocols = [p]
            self.verify_protocols(main)
            item, = p.equipment
            day = date.fromisoformat(p.fields["verification_date"].value)
            client = FixtureClient(verifications=[{
                "vri_id": "1-111", "mit_number": item.type_number, "mi_number": item.serial,
                "mi_modification": "Другое исполнение А1", "verification_date": "2025-01-01",
                "valid_date": "2027-01-01", "applicability": True,
            }])
            main.workspace.lookups[lookup_key(item, day.isoformat())] = lookup_equipment(item, day, client)
            main.recheck()
            preview = ProtocolPage(main)
            texts = "\n".join(label.text() for label in preview.findChildren(QLabel))
            self.assertIn("Сведения ФИФ ОЕИ подтверждены", texts)
            self.assertEqual(preview.equipment_models["mis"].rows[0][1][-1], "Проверено")
            self.assertTrue(main.can_export)

            client.verifications[0]["mi_number"] = "не совпадает"
            main.workspace.lookups[lookup_key(item, day.isoformat())] = lookup_equipment(item, day, client)
            main.recheck()
            texts = "\n".join(label.text() for label in preview.scroll.widget().findChildren(QLabel))
            for value in ("Учебное средство:", "ФИФ ОЕИ не подтвердил", "Оборудование!A2:E2"):
                self.assertIn(value, texts)
            self.assertNotIn("(VRI", texts)
            self.assertEqual(preview.equipment_models["mis"].rows[0][1][-1], "Нет записи")
            self.assertFalse(main.can_export)
            preview.close()

    def test_http_counts_for_reimport_settings_and_shared_equipment(self):
        with TemporaryDirectory() as directory, registry_http() as server:
            path = Path(directory)
            main = self.window(path, online=True, registry_session=RegistrySession(opener=server.opener))
            seed_lab(main.storage)
            self.assertFalse(server.calls)
            file = path / "first.xlsx"
            second = path / "second.xlsx"
            fixture(file, "ТЕСТ-ПЕРВЫЙ", "001B6", sticker="")
            fixture(second, "ТЕСТ-ВТОРОЙ", "002B6", sticker="")
            main.import_paths([file])
            self.wait_for_import(main)
            self.assertTrue(main.can_export)
            self.assertEqual(sum(server.calls.values()), 3)
            main.source_model.set_all_checked(True)
            main.import_paths([file, second])
            self.wait_for_import(main)
            self.assertEqual(len(main.protocols), 2)
            self.assertTrue(main.can_export)
            self.assertEqual(sum(server.calls.values()), 3)
            self.assertEqual(main.source_model.marked_paths, {file})
            self.assertEqual(main.source.horizontalHeader().select_all.checkState(), Qt.CheckState.PartiallyChecked)

            main.source.selectRow(0)
            main.open_selected()
            self.assertIs(main.pages.currentWidget().protocol, main.protocols[0])
            main.pages.pop()
            main.source.doubleClicked.emit(main.source_model.index(1, 1))
            self.assertIs(main.pages.currentWidget().protocol, main.protocols[1])
            main.pages.pop()
            dialog = ProtocolPage(main)
            self.assertEqual(dialog.instrument_model.rows[0][1][0], "001B6")
            dialog.selector.setCurrentIndex(1)
            texts = [label.text() for label in dialog.scroll.widget().findChildren(QLabel)]
            self.assertEqual(dialog.instrument_model.rows[0][1][0], "002B6")
            self.assertIn("Протокол ТЕСТ-ВТОРОЙ · ТСП/ТСМ", texts)
            dialog.close()
            apply_theme(self.app)
            main.settings_btn.click()
            main.protocols_btn.click()
            main.recheck()
            self.assertEqual(sum(server.calls.values()), 3)
            self.assertEqual(main.source_model.marked_paths, {file})

            third = path / "third.xlsx"
            fixture(third, "ТЕСТ-НОВОЕ-СРЕДСТВО", "003B6", sticker="", equipment_serial="0002")
            main.import_paths([third])
            self.wait_for_import(main)
            self.assertTrue(main.can_export)
            self.assertEqual(sum(server.calls.values()), 4)
            self.assertTrue(any("mi_number=0002" in url for url in server.calls))
            fixture(file, "ТЕСТ-ПЕРВЫЙ", "001B6", sticker="", day=date(2027, 1, 2))
            main.import_paths([file])
            self.wait_for_import(main)
            self.assertEqual(main.source_model.marked_paths, {file})
            self.assertEqual(sum(server.calls.values()), 5)
            self.assertFalse(main.can_export)
            self.assertFalse(main.export_all_action.isEnabled())
            self.assertEqual(main.source_model.rows[0][1][-1], "Требуется исправление")
            self.assertEqual(main.source_model.rows[1][1][-1], "Готов")
            details = ProtocolPage(main, main.protocols[0])
            self.assertIn("Срок поверки средства истёк", "\n".join(label.text() for label in details.findChildren(QLabel)))
            self.assertEqual(details.equipment_models["mis"].rows[0][1][-1], "Срок истёк")
            details.close()

    def test_expiry_is_passive_and_export_renews_only_stale_entries(self):
        with TemporaryDirectory() as directory, registry_http() as server:
            path = Path(directory)
            ticks = [0]
            session = RegistrySession(clock=lambda: ticks[0], opener=server.opener)
            main = self.window(path, online=True, registry_session=session)
            seed_lab(main.storage)
            first = fixture(path / "first.xlsx", "ТЕСТ-1", "001B6", sticker="")
            second = fixture(path / "second.xlsx", "ТЕСТ-2", "002B6", sticker="", equipment_serial="002")
            main.import_paths([first.path])
            self.wait_for_import(main)
            self.assertEqual(sum(server.calls.values()), 3)
            ticks[0] = REGISTRY_TTL // 2
            main.import_paths([second.path])
            self.wait_for_import(main)
            self.assertEqual(sum(server.calls.values()), 4)
            self.assertTrue(main.can_export)
            initial = server.calls.copy()

            ticks[0] = REGISTRY_TTL
            main.expiry_timer.start(1)
            QTest.qWait(20)
            self.assertFalse(main.can_export)
            self.assertTrue(main.export_btn.isEnabled())
            self.assertTrue(all(row[-1] == "Требуется повторная проверка" for _, row in main.source_model.rows))
            self.assertTrue(all(r.registry_pending and not r.data_issues for r in main.results))
            details = ProtocolPage(main, main.protocols[0])
            texts = "\n".join(label.text() for label in details.scroll.widget().findChildren(QLabel))
            self.assertIn("Требуется повторная проверка", texts)
            self.assertIn("Нужна актуальная проверка типа СИ", texts)
            self.assertNotIn("Проблемных", texts)
            self.assertIn("Ошибок в протоколе Excel не обнаружено", texts)
            details.close()
            self.assertEqual(main.expiry_timer.interval(), REGISTRY_TTL * 500)
            for protocol in main.protocols:
                main.open_protocol(protocol)
                self.assertIs(main.pages.currentWidget().protocol, protocol)
                main.pages.pop()
            self.assertEqual(server.calls, initial)

            output = path / "verified.xml"
            with patch.object(main, "choose_xml_path", return_value=output) as chooser:
                main.export_btn.click()
                self.assertTrue(main.busy)
                self.assertFalse(main.export_all_action.isEnabled())
                chooser.assert_not_called()
                self.wait_for_import(main)
                chooser.assert_called_once()
            new_requests = server.calls - initial
            self.assertEqual(sum(new_requests.values()), 3)
            self.assertFalse(any("mi_number=002" in url for url in new_requests))
            root, issues, _ = open_xml(output, main.schema)
            self.assertEqual(len(root), 2)
            self.assertFalse(issues)

    def test_reload_reads_changed_paths_and_keeps_marks_selection_and_fresh_cache(self):
        with TemporaryDirectory() as directory, registry_http() as server:
            path = Path(directory)
            main = self.window(path, online=True, registry_session=RegistrySession(opener=server.opener))
            seed_lab(main.storage)
            files = [path / f"{i}.xlsx" for i in range(1, 4)]
            for index, file in enumerate(files, 1):
                fixture(file, f"ТЕСТ-{index}", f"00{index}B6", sticker="")
            main.import_paths(files)
            self.wait_for_import(main)
            self.assertTrue(main.can_export)
            self.assertEqual(sum(server.calls.values()), 3)
            model = main.source_model
            main.source.selectRow(0)
            model.setData(model.index(1, 0), Qt.CheckState.Checked, Qt.ItemDataRole.CheckStateRole)
            overview = ProtocolPage(main, main.protocols[0])

            fixture(files[0], "ТЕСТ-1-ИСПРАВЛЕН", "011B6", sticker="")
            files[1].unlink()
            files[2].write_bytes(b"bad workbook")
            before = files[0].read_bytes()
            main.recheck_btn.click()
            self.wait_for_import(main)
            self.assertEqual([p.path for p in main.protocols], files)
            self.assertEqual(main.protocols[0].instruments[0].serial, "011B6")
            self.assertEqual(overview.protocol, main.protocols[0])
            self.assertIn("ИСПРАВЛЕН", overview.selector.currentText())
            self.assertIn("недоступна", main.protocols[1].error)
            self.assertIn("не прочитана", main.protocols[2].error)
            self.assertEqual(model.marked_paths, {files[1]})
            self.assertEqual([i.row() for i in main.source.selectionModel().selectedRows()], [0])
            self.assertEqual(sum(server.calls.values()), 3)
            self.assertIn("Несохранённые изменения не учтены", main.notice.text())
            self.assertEqual(files[0].read_bytes(), before)
            self.assertFalse(main.can_export)
            overview.close()

    def test_manual_reload_detects_replacement_without_rereading_other_protocols(self):
        with TemporaryDirectory() as directory, registry_http() as server:
            root = Path(directory)
            main = self.window(root, online=True, registry_session=RegistrySession(opener=server.opener))
            files = [fixture(root / f"{i}.xlsx", f"Протокол {i}", f"{i:03d}B6", sticker="").path
                     for i in range(1, 13)]
            main.import_paths(files)
            self.wait_for_import(main)
            main.show()
            main.source.selectRow(10)
            model = main.source_model
            model.setData(model.index(8, 0), Qt.CheckState.Checked, Qt.ItemDataRole.CheckStateRole)
            scrollbar = main.source.verticalScrollBar()
            scrollbar.setValue(scrollbar.maximum())
            position = scrollbar.value()
            original = tuple(main.protocols)
            count = server.calls.copy()
            watched = files[10]
            replacement = fixture(root / "replacement.xlsx", "Исправленный", "090B6", sticker="")
            replacement.path.replace(watched)
            with patch("arshin_generator.ui.main.read_protocol", wraps=read_protocol) as reader, \
                    patch.object(model, "beginResetModel", wraps=model.beginResetModel) as reset:
                reader.assert_not_called()
                self.assertEqual(tuple(main.protocols), original)
                main.recheck_btn.click()
                self.wait_for_import(main)
                reader.assert_called_once_with(watched)
                reset.assert_not_called()
                self.assertEqual(model.marked_paths, {files[8]})
                self.assertEqual([i.row() for i in main.source.selectionModel().selectedRows()], [10])
                self.assertEqual(scrollbar.value(), position)
                self.assertFalse(main.workspace.file_issues)
                self.assertIs(main.protocols[9], original[9])
                self.assertEqual(main.protocols[10].number, "Исправленный")
                self.assertTrue(main.can_export)
                self.assertEqual(server.calls, count)

            saved = watched.with_name("moved.xlsx")
            watched.rename(saved)
            main.reload_protocols()
            self.wait_for_import(main)
            self.assertEqual(main.workspace.file_issues[watched], UNAVAILABLE)
            self.assertEqual(len(main.protocols), 12)
            saved.rename(watched)
            self.assertFalse(main.can_export)
            main.reload_protocols()
            self.wait_for_import(main)
            self.assertTrue(main.can_export)
            model.setData(model.index(8, 0), Qt.CheckState.Unchecked, Qt.ItemDataRole.CheckStateRole)
            model.setData(model.index(10, 0), Qt.CheckState.Checked, Qt.ItemDataRole.CheckStateRole)
            main.remove_protocols()
            with patch("arshin_generator.ui.main.read_protocol", wraps=read_protocol) as reader:
                main.reload_protocols(full=True)
                self.wait_for_import(main)
            self.assertEqual(reader.call_count, 11)
            self.assertNotIn(watched, [call.args[0] for call in reader.call_args_list])

    def test_slow_manual_metadata_check_does_not_block_event_loop(self):
        entered, release = Event(), Event()

        def inaccessible(_):
            entered.set()
            release.wait(3)
            return None

        with TemporaryDirectory() as directory:
            root = Path(directory)
            main = self.window(root)
            main.protocols = [fixture(root / "one.xlsx", "Протокол", "001B6", sticker="")]
            self.verify_protocols(main)
            main.show()
            event_loop_alive = []
            with patch("arshin_generator.source_files.observe", side_effect=inaccessible):
                main.reload_protocols()
                try:
                    self.assertTrue(entered.wait(2))
                    QTimer.singleShot(0, lambda: event_loop_alive.append(True))
                    QTest.qWait(20)
                    self.assertTrue(event_loop_alive)
                    self.assertTrue(main.busy)
                finally:
                    release.set()
                    self.wait_for_import(main)
            self.assertTrue(main.close())

    def test_selective_and_full_reload_excel_read_counts(self):
        with TemporaryDirectory() as directory:
            root = Path(directory)
            main = self.window(root)
            protocols = [fixture(root / f"{i}.xlsx", f"Протокол {i}", f"{i:03d}B6", sticker="")
                         for i in range(1, 101)]
            measurements = []
            for total, changed in ((10, 0), (10, 1), (50, 1), (50, 5), (100, 10), (100, None)):
                with self.subTest(total=total, changed=changed):
                    main.protocols = protocols[:total]
                    main.recheck()
                    for protocol in main.protocols[:changed or 0]:
                        metadata = protocol.path.stat()
                        os.utime(protocol.path, ns=(metadata.st_atime_ns, metadata.st_mtime_ns + 1_000_000_000))
                    started = perf_counter()
                    with patch("arshin_generator.ui.main.read_protocol", wraps=read_protocol) as reader:
                        if changed is None:
                            main.recheck_btn.menu().actions()[1].trigger()
                        else:
                            main.recheck_btn.click()
                        self.wait_for_import(main)
                    measurements.append((total, changed, reader.call_count, round(perf_counter() - started, 3)))
                    self.assertEqual(reader.call_count, total if changed is None else changed)
                    protocols[:total] = main.protocols
            started = perf_counter()
            check_content(protocols)
            print(f"Excel reload (loaded, changed, reads, seconds): {measurements}; "
                  f"one SHA-256 pass for 100 books: {perf_counter() - started:.3f} s")

    def test_failed_read_is_retried_and_duplicate_stickers_are_revalidated_across_models(self):
        with TemporaryDirectory() as directory, registry_http() as server:
            root = Path(directory)
            main = self.window(root, online=True, registry_session=RegistrySession(opener=server.opener))
            files = [fixture(root / f"{i}.xlsx", f"Протокол {i}", f"{i:03d}B6", sticker="AB").path
                     for i in (1, 2)]
            broken = root / "broken.xlsx"
            broken.write_bytes(b"not an Excel book")
            main.import_paths([*files, broken])
            self.wait_for_import(main)
            first = main.protocols[0]
            self.assertTrue(main.protocols[-1].error)
            self.assertTrue(all("Один номер наклейки" in " ".join(r.data_issues) for r in main.results))
            count = server.calls.copy()
            fixture(files[1], "Протокол 2", "002B6", sticker="CD")
            with patch("arshin_generator.ui.main.read_protocol", wraps=read_protocol) as reader:
                main.reload_protocols()
                self.wait_for_import(main)
            self.assertEqual([call.args[0] for call in reader.call_args_list], [files[1], broken])
            self.assertIs(main.protocols[0], first)
            self.assertFalse(any("Один номер наклейки" in " ".join(r.data_issues) for r in main.results))
            self.assertEqual(server.calls, count)

    def test_recheck_reuses_fresh_cache_for_all_files_and_queries_changed_or_expired_keys(self):
        with TemporaryDirectory() as directory, registry_http() as server:
            root = Path(directory)
            ticks = [0]
            session = RegistrySession(clock=lambda: ticks[0], opener=server.opener)
            main = self.window(root, online=True, registry_session=session)
            files = [fixture(root / f"{i}.xlsx", f"Протокол {i}", f"{i:03d}B6", sticker="").path
                     for i in (1, 2)]
            main.import_paths(files)
            self.wait_for_import(main)
            self.assertTrue(main.can_export)
            count = server.calls.copy()
            with patch("arshin_generator.ui.main.read_protocol", wraps=read_protocol) as reader:
                main.recheck_btn.menu().actions()[1].trigger()
                self.wait_for_import(main)
                self.assertEqual([call.args[0] for call in reader.call_args_list], files)
                self.assertEqual(server.calls, count)

                reader.reset_mock()
                fixture(files[0], "Протокол 1", "001B6", sticker="", equipment_serial="002")
                main.recheck_btn.click()
                self.wait_for_import(main)
                reader.assert_called_once_with(files[0])
                [new_request] = (server.calls - count).elements()
                self.assertIn("mi_number=002", new_request)

                reader.reset_mock()
                count = server.calls.copy()
                ticks[0] += REGISTRY_TTL
                main.recheck_btn.click()
                self.wait_for_import(main)
                reader.assert_not_called()
                self.assertEqual(sum((server.calls - count).values()), 4)
                self.assertTrue(main.can_export)

    def test_xml_rejects_source_changes_before_export_during_dialog_and_during_packet_preparation(self):
        for phase in ("before", "unavailable", "dialog", "prepare", "published"):
            with self.subTest(phase=phase), TemporaryDirectory() as directory:
                root = Path(directory)
                main = self.window(root)
                protocol = fixture(root / "original.xlsx", "Исходный", "001B6", sticker="")
                main.protocols = [protocol]
                self.verify_protocols(main)
                output = root / "output.xml"
                previous = b"previous XML"
                output.write_bytes(previous)
                edited = False

                def change():
                    nonlocal edited
                    edited = True
                    with protocol.path.open("ab") as file:
                        file.write(b"edited")

                def choose(_):
                    if phase == "dialog":
                        change()
                    return output

                def prepare(results, schema):
                    packets = format_packets(results, schema)
                    if phase == "prepare":
                        change()
                    return packets

                def verify(payload, items, schema):
                    verify_disk_content(payload, items, schema)
                    if phase == "published" and output.read_bytes() != previous and not edited:
                        change()

                if phase == "before":
                    change()
                elif phase == "unavailable":
                    protocol.path.unlink()
                with patch.object(main, "choose_xml_path", side_effect=choose) as chooser, \
                        patch("arshin_generator.ui.main.format_packets", side_effect=prepare), \
                        patch("arshin_generator.arshin.verify_disk_content", side_effect=verify):
                    main.export_btn.click()
                    self.wait_for_import(main)
                self.assertEqual(chooser.call_count, 0 if phase in {"before", "unavailable"} else 1)
                self.assertFalse(main.can_export)
                self.assertEqual(main.workspace.file_issues, {protocol.path: UNAVAILABLE if phase == "unavailable" else CHANGED})
                self.assertIn("Нажмите «Перепроверить»", main.notice.text())
                self.assertEqual(output.read_bytes(), previous)
                self.assertFalse(main.storage.history())
                self.assertFalse(list(root.glob(".arshin-*")))

    def test_xlsx_changed_while_refreshing_registry_cancels_xml(self):
        with TemporaryDirectory() as directory, registry_http() as server:
            root = Path(directory)
            ticks = [0]
            session = RegistrySession(clock=lambda: ticks[0], opener=server.opener)
            main = self.window(root, online=True, registry_session=session)
            protocol = fixture(root / "original.xlsx", "Исходный", "001B6", sticker="")
            main.import_paths([protocol.path])
            self.wait_for_import(main)
            self.assertTrue(main.can_export)
            ticks[0] += REGISTRY_TTL

            def change_and_respond(*args, **kwargs):
                if "/vri?" in args[0].full_url:
                    with protocol.path.open("ab") as stream:
                        stream.write(b"edited during registry check")
                return server.opener(*args, **kwargs)

            with patch.object(session, "opener", side_effect=change_and_respond), \
                    patch.object(main, "choose_xml_path") as chooser:
                main.export_btn.click()
                self.wait_for_import(main)
                chooser.assert_not_called()
            self.assertEqual(main.workspace.file_issues, {protocol.path: CHANGED})
            self.assertFalse(main.can_export or main.storage.history())

    def test_year_editor_saves_batch_and_individual_years_then_exports_after_reload(self):
        with TemporaryDirectory() as directory, registry_http() as server:
            path = Path(directory)
            main = self.window(path, online=True, registry_session=RegistrySession(opener=server.opener))
            seed_lab(main.storage)
            file = path / "batch.xlsx"
            fixture(file, "ТЕСТ-ГОД", "", count=2, dual=True, sticker="")
            main.import_paths([file])
            self.wait_for_import(main)
            preview = ProtocolPage(main)
            self.assertEqual(preview.year_input.text(), "2026")
            self.assertIn("Предполагаемый год — год поверки.",
                          [label.text() for label in preview.scroll.widget().findChildren(QLabel)])

            def save(year):
                preview.year_input.setText(year)
                next(btn for btn in preview.scroll.widget().findChildren(QPushButton)
                     if btn.text() == "Сохранить год").click()

            save("2024")
            preview.year_selector.setCurrentIndex(preview.year_selector.findData("002B6"))
            self.assertEqual(preview.year_input.text(), "2024")
            for invalid in ("2027", "20х5"):
                save(invalid)
                self.assertFalse(main.can_export)
                self.assertIn("Год изготовления должен", " ".join(main.results[1].blockers))
                self.assertFalse(main.results[0].data_issues)
            save("2025")
            self.assertTrue(main.can_export)
            preview.close()
            fixture(file, "ТЕСТ-ГОД", "", count=2, dual=True, sticker="", owner="Другой владелец")
            main.recheck_btn.click()
            self.wait_for_import(main)
            self.assertEqual([r.value("manufacture_year") for r in main.results], ["2024", "2025"])
            self.assertEqual(sum(server.calls.values()), 3)
            out = path / "years.xml"
            with patch.object(main, "choose_xml_path", return_value=out):
                main.export_btn.click()
                self.wait_for_import(main)
            root, issues, _ = open_xml(out, main.schema)
            self.assertFalse(issues)
            self.assertEqual([node.text for node in root.findall(f".//{{{NS}}}manufactureYear")], ["2024", "2025"])

    def test_protocol_table_aligns_each_header_with_its_values(self):
        with TemporaryDirectory() as directory:
            path = Path(directory)
            main = self.window(path)
            main.protocols = [fixture(path / "long.xlsx", "Протокол " + "Х" * 190, "001B6")]
            main.recheck()
            main.show()
            header = main.source.horizontalHeader()
            model = main.source_model
            for width in (740, 1000):
                main.resize(width, 600)
                self.app.processEvents()
                for column, horizontal in enumerate((
                    Qt.AlignmentFlag.AlignHCenter, Qt.AlignmentFlag.AlignLeft, Qt.AlignmentFlag.AlignLeft,
                    Qt.AlignmentFlag.AlignHCenter, Qt.AlignmentFlag.AlignLeft,
                )):
                    alignment = horizontal | Qt.AlignmentFlag.AlignVCenter
                    self.assertEqual(model.index(0, column).data(Qt.ItemDataRole.TextAlignmentRole), alignment)
                    self.assertEqual(model.headerData(column, Qt.Orientation.Horizontal, Qt.ItemDataRole.TextAlignmentRole),
                                     alignment)
                self.assertLessEqual(abs(header.select_all.geometry().center().x() - header.sectionSize(0) // 2), 1)
                self.assertEqual(main.source.columnWidth(3), 80)
                self.assertEqual(main.source.rowHeight(0), 36)

    def test_expiry_during_save_dialog_preserves_destination_and_continues(self):
        with TemporaryDirectory() as directory, registry_http() as server:
            path = Path(directory)
            ticks = [0]
            session = RegistrySession(clock=lambda: ticks[0], opener=server.opener)
            main = self.window(path, online=True, registry_session=session)
            seed_lab(main.storage)
            protocol = fixture(path / "input.xlsx", "ТЕСТ-ДИАЛОГ", "001B6", sticker="")
            main.import_paths([protocol.path])
            self.wait_for_import(main)
            output = path / "after dialog.xml"

            def choose(_):
                ticks[0] += REGISTRY_TTL
                return output

            with patch.object(main, "choose_xml_path", side_effect=choose) as chooser:
                main.export_btn.click()
                self.assertFalse(output.exists())
                self.wait_for_import(main)
                chooser.assert_called_once()
            self.assertTrue(output.is_file())
            self.assertEqual(sum(server.calls.values()), 6)

    def test_export_retry_after_connection_error_and_http_429(self):
        for failure, attempts, http_requests in (("connection", 3, 0), ("rate", 1, 1)):
            with self.subTest(failure=failure), TemporaryDirectory() as directory, registry_http() as server:
                path = Path(directory)
                ticks, wall = [0], [10000]
                session = RegistrySession(clock=lambda: ticks[0], wall_clock=lambda: wall[0], opener=server.opener)
                main = self.window(path, online=True, registry_session=session)
                seed_lab(main.storage)
                protocol = fixture(path / "input.xlsx", "ТЕСТ-СБОЙ", "001B6", sticker="")
                main.import_paths([protocol.path])
                self.wait_for_import(main)
                self.assertTrue(main.can_export)
                ticks[0] = REGISTRY_TTL
                before = server.calls.copy()
                server.failure = 429 if failure == "rate" else 0

                def opener(request, *args, **kwargs):
                    if failure == "connection" and "/vri?" in request.full_url:
                        raise URLError("Соединение отсутствует")
                    return server.opener(request, *args, **kwargs)

                output = path / "retry.xml"
                with patch.object(session, "opener", side_effect=opener) as requests, \
                        patch("arshin_generator.public_registry.sleep") as delay, \
                        patch.object(main, "choose_xml_path", return_value=output) as chooser:
                    main.export_btn.click()
                    self.wait_for_import(main)
                    chooser.assert_not_called()
                    self.assertFalse(output.exists())
                    self.assertFalse(main.can_export)
                    self.assertTrue(main.export_btn.isEnabled())
                    self.assertIn("ограничил частоту запросов" if failure == "rate" else
                                  "Не удалось завершить проверку", main.notice.text())
                    self.assertEqual(sum("/vri?" in call.args[0].full_url for call in requests.call_args_list), attempts)
                    self.assertEqual(sum((server.calls - before).values()), 2 + http_requests)
                    self.assertEqual(delay.call_count, 2 if failure == "connection" else 0)
                    before = server.calls.copy()
                    wall[0] += 3600
                    server.failure = 0
                    requests.side_effect = server.opener
                    main.export_btn.click()
                    self.wait_for_import(main)
                    chooser.assert_called_once()
                    self.assertTrue(output.exists())
                    self.assertEqual(sum((server.calls - before).values()), 1)

    def test_batch_pause_keeps_ready_protocol_and_allows_manual_recovery_and_force(self):
        with TemporaryDirectory() as directory, registry_http() as server, \
                patch("arshin_generator.public_registry.sleep"):
            path = Path(directory)
            storage = Storage(path / "ui.sqlite3")
            session = RegistrySession(storage=storage, opener=server.opener)
            main = self.window(path, online=True, registry_session=session)
            cached = fixture(path / "cached.xlsx", "Проверенный", "001B6", sticker="")
            files = [fixture(path / f"sample{i}.xlsx", f"Протокол {i}", f"{i:03d}B6", sticker="",
                             owner="" if i == 8 else "Владелец", equipment_serial=f"{i:03d}").path
                     for i in range(2, 9)]
            main.import_paths([cached.path])
            self.wait_for_import(main)
            self.assertTrue(main.can_export)
            initial = server.calls.copy()
            server.failure = 503
            main.import_paths(files)
            self.wait_for_import(main)
            self.assertEqual(session.pause_reason, "server")
            self.assertIn("Сетевая проверка приостановлена", main.notice.text())
            self.assertTrue(main.pdf.action.isEnabled())
            self.assertFalse(main.can_export)
            self.assertEqual(main.source_model.rows[0][1][-1], "Готов")
            self.assertEqual(main.summary.text(), "Протоколов: 8  ·  Приборов: 8  ·  Готово СИ: 1")
            self.assertFalse(any("mi_number=001" in url for url in server.calls - initial))
            dialog = ProtocolPage(main, main.protocols[-1])
            texts = "\n".join(label.text() for label in dialog.scroll.widget().findChildren(QLabel))
            self.assertIn("Не указан владелец СИ", texts)
            self.assertIn("пропущена из-за приостановки", texts)
            self.assertEqual(dialog.equipment_models["mis"].rows[0][1][-1], "Проверка отложена")
            dialog.close()

            server.failure = 0
            initial = server.calls.copy()
            with patch("arshin_generator.ui.main.read_protocol", wraps=read_protocol) as reader:
                main.recheck_btn.click()
                self.wait_for_import(main)
                reader.assert_not_called()
            self.assertFalse(session.pause_reason)
            self.assertFalse(main.can_export)  # The local owner error still blocks the whole export.
            self.assertEqual(sum((server.calls - initial).values()), 7)
            fixture(files[-1], "Протокол 8", "008B6", sticker="", equipment_serial="008")
            main.recheck_btn.click()
            self.wait_for_import(main)
            self.assertTrue(main.can_export)
            self.assertEqual(sum((server.calls - initial).values()), 7)
            persisted = [tuple(row) for row in storage.registry_cache(0, session.wall_clock())]
            self.assertEqual(len(persisted), 9)

            server.failure = 503
            self.assertTrue(main.force_registry_refresh())
            self.wait_for_import(main)
            self.assertIn("Сетевая проверка приостановлена", main.notice.text())
            self.assertFalse(main.can_export)
            after = [tuple(row) for row in storage.registry_cache(0, session.wall_clock())]
            self.assertEqual([row for row in after if row[0] == "equipment"],
                             [row for row in persisted if row[0] == "equipment"])

    def test_single_missing_excel_fields_keep_blocking_export_with_confirmed_registry_results(self):
        with TemporaryDirectory() as directory, registry_http() as server:
            path = Path(directory)
            main = self.window(path, online=True, registry_session=RegistrySession(opener=server.opener))
            seed_lab(main.storage)
            file = path / "unchecked.xlsx"
            for fields, cell in (({"temperature": None}, "B5"), ({"kind": None}, "B1")):
                with self.subTest(cell=cell):
                    fixture(file, "ТЕСТ-ПОЛЕ", "001B6", sticker="", **fields)
                    main.import_paths([file])
                    self.wait_for_import(main)
                    self.assertEqual(main.source_model.rows[0][1][-1], "Требуется исправление")
                    details = ProtocolPage(main, main.protocols[0])
                    self.assertIn(f"ячейку {cell}", "\n".join(label.text() for label in details.findChildren(QLabel)))
                    details.close()
                    self.assertFalse(main.can_export)
                    self.assertEqual(sum(server.calls.values()), 3)
                    self.assertFalse(main.results[0].registry_pending or main.results[0].registry_issues)

    def test_preview_keeps_reader_name_and_uses_exported_modification(self):
        with TemporaryDirectory() as directory:
            path = Path(directory)
            main = self.window(path)
            seed_lab(main.storage)
            first = fixture(path / "rtd.xlsx", "ТЕСТ-ТСП", "001B6", execution=None, ex=None, sticker="")
            second = fixture(path / "other.xlsx", "ТЕСТ-ДРУГОЙ", "002B6", sticker="")
            second.reader_name = "Тестовый формат"
            main.protocols = [first, second]
            self.verify_protocols(main)
            self.assertEqual([row[1][2] for row in main.source_model.rows], ["ТСП/ТСМ", "Тестовый формат"])
            preview = ProtocolPage(main, first)
            texts = [label.text() for label in preview.scroll.widget().findChildren(QLabel)]
            self.assertIn("Протокол ТЕСТ-ТСП · ТСП/ТСМ", texts)
            self.assertIn("ТСП-0193", texts)
            self.assertNotIn("Исполнение", texts)
            self.assertNotIn("Взрывозащита", texts)
            preview.selector.setCurrentIndex(1)
            texts = [label.text() for label in preview.scroll.widget().findChildren(QLabel)]
            self.assertIn("Протокол ТЕСТ-ДРУГОЙ · Тестовый формат", texts)
            self.assertIn("Модификация СИ", texts)
            self.assertNotIn("Модель и модификация", texts)
            preview.close()

    def test_history_has_no_manual_status_controls_and_keeps_saved_data(self):
        with TemporaryDirectory() as directory:
            path = Path(directory)
            main = self.window(path)
            main.storage.record_export("batch", path, ["test.xml"], SCHEMA_HASH, "Тест", [], "Тест", [])
            main.storage.change_status("batch", "Загружен", "Заявка 123", "Сотрудник")
            history = HistoryPage(main, main.storage, main.schema)
            loop = QEventLoop()
            history.task.finished.connect(loop.quit)
            QTimer.singleShot(5000, loop.quit)
            loop.exec()
            self.assertIsNone(history.task)
            # Управление статусами удалено из интерфейса, данные базы сохранены.
            buttons = [widget.text() for widget in history.findChildren(QPushButton)]
            self.assertNotIn("Подтвердить статус в кабинете", buttons)
            self.assertNotIn("Статус", history.model.headers)
            self.assertEqual(main.storage.history()[0]["status"], "Загружен")
            with main.storage.session() as db:
                events = [row["event"] for row in db.execute("select event from audit order by id")]
            self.assertIn("Статус пакета подтверждён вручную", events)
            self.assertIn("XML сформирован", events)
            history.shutdown()

    def test_single_window_navigation_preserves_protocol_state_without_reread(self):
        with TemporaryDirectory() as directory:
            path = Path(directory)
            main = self.window(path)
            protocol = fixture(path / "one.xlsx", "ТЕСТ-НАВИГАЦИЯ", "001B6", sticker="")
            main.protocols = [protocol]
            self.verify_protocols(main)
            main.search_input.setText("001B6")
            main.status_filter.setCurrentIndex(main.status_filter.findData("ready"))
            main.source.selectRow(0)
            main.source_model.set_marks({protocol.path})

            main.history_btn.click()
            self.assertIs(main.pages.currentWidget(), main.history_page)
            self.assertTrue(main.history_btn.isChecked())
            self.assertFalse(main.protocols_btn.isChecked())
            with patch("arshin_generator.ui.main.read_protocol") as reader:
                main.protocols_btn.click()
            reader.assert_not_called()
            self.assertIs(main.pages.currentWidget(), main.protocol_page)
            self.assertTrue(main.protocols_btn.isChecked())
            self.assertFalse(main.history_btn.isChecked())
            self.assertEqual(main.search_input.text(), "001B6")
            self.assertEqual(main.status_filter.currentData(), "ready")
            self.assertEqual(main.source_model.marked_paths, {protocol.path})
            self.assertEqual(main.source.currentIndex().row(), 0)

            main.source.doubleClicked.emit(main.source_model.index(0, 1))
            self.assertIsInstance(main.pages.currentWidget(), ProtocolPage)
            main.pages.currentWidget().back.emit()
            self.app.processEvents()
            self.assertIs(main.pages.currentWidget(), main.protocol_page)

    def test_settings_unsaved_warning_keeps_or_discards_changes(self):
        with TemporaryDirectory() as directory:
            main = self.window(Path(directory))
            main.settings_btn.click()
            settings = main.settings_page
            self.assertIsNotNone(settings)
            settings.editor.controls["sign_cipher"].setText("ХХ")
            self.assertTrue(settings.dirty())
            with patch("arshin_generator.ui.main.message", return_value=False) as prompt:
                main.protocols_btn.click()
                prompt.assert_called_once()
            self.assertIs(main.settings_page, settings)
            self.assertIs(main.pages.currentWidget(), settings)
            self.assertTrue(main.settings_btn.isChecked())
            with patch("arshin_generator.ui.main.message", return_value=True):
                main.protocols_btn.click()
            self.assertIsNone(main.settings_page)
            self.assertIs(main.pages.currentWidget(), main.protocol_page)
            self.assertTrue(main.protocols_btn.isChecked())
            self.assertFalse(main.settings_btn.isChecked())

    def test_split_pdf_button_states_and_menu_on_empty_tab(self):
        with TemporaryDirectory() as directory:
            root = Path(directory)
            main = self.window(root)
            self.assertFalse(main.pdf.action.isEnabled())
            self.assertTrue(main.pdf.arrow.isEnabled())

            protocol = fixture(root / "one.xlsx", "ТЕСТ-PDF", "001B6")
            files = [protocol.path]
            with patch.object(main, "choose_input_files", return_value=files), \
                    patch.object(main.pdf, "destination", return_value=None) as destination:
                main.pdf.arrow.menu().actions()[0].trigger()
                destination.assert_called_once()
                self.assertIsNone(main.pdf.thread)
            with patch.object(main, "choose_input_folder", return_value=root), \
                    patch.object(main.pdf, "destination", return_value=None) as destination:
                main.pdf.arrow.menu().actions()[1].trigger()
                destination.assert_called_once()
                self.assertFalse(main.protocols)

            main.protocols = [protocol]
            main.recheck()
            self.assertTrue(main.pdf.action.isEnabled())
            self.assertTrue(main.pdf.arrow.isEnabled())
            main.pdf.thread = object()
            try:
                main.pdf.update_actions()
                self.assertFalse(main.pdf.action.isEnabled())
                self.assertFalse(main.pdf.arrow.isEnabled())
            finally:
                main.pdf.thread = None

    def test_import_audit_failure_keeps_queue_and_database_consistent(self):
        with TemporaryDirectory() as directory:
            path = Path(directory)
            main = self.window(path)
            first = fixture(path / "first.xlsx", "ТЕСТ-1", "001B6")
            second = fixture(path / "second.xlsx", "ТЕСТ-2", "002B6")
            original = main.storage._audit

            def audit(db, event, data):
                if data["number"] == second.number:
                    raise sqlite3.OperationalError("Испытание сбоя записи")
                original(db, event, data)

            with patch.object(main.storage, "_audit", side_effect=audit):
                main.import_paths([first.path, second.path])
                self.wait_for_import(main)
            self.assertFalse(main.protocols)
            self.assertIn("Не удалось записать историю импорта", main.notice.text())
            with main.storage.session() as db:
                self.assertEqual(db.execute("select count(*) from audit").fetchone()[0], 0)

    def test_native_save_configuration_and_split_path(self):
        with TemporaryDirectory() as directory:
            path = Path(directory)
            main = self.window(path)
            save_as = path / "Выбранное имя.xml"

            def accept(dialog):
                self.assertEqual(dialog.acceptMode(), QFileDialog.AcceptMode.AcceptSave)
                self.assertEqual(dialog.fileMode(), QFileDialog.FileMode.AnyFile)
                self.assertFalse(dialog.testOption(QFileDialog.Option.DontUseNativeDialog))
                self.assertFalse(dialog.testOption(QFileDialog.Option.DontConfirmOverwrite))
                self.assertFalse(self.app.testAttribute(Qt.ApplicationAttribute.AA_DontUseNativeDialogs))
                self.assertEqual(dialog.defaultSuffix(), "xml")
                return QDialog.DialogCode.Accepted

            with patch.object(QFileDialog, "exec", new=accept), \
                    patch.object(QFileDialog, "selectFile") as suggested, \
                    patch.object(QFileDialog, "selectedFiles", return_value=[str(save_as)]):
                self.assertEqual(main.choose_xml_path(path / "Предложенное.xml"), save_as)
                suggested.assert_called_once_with("Предложенное.xml")

            for i in range(1, 3):
                protocol = fixture(path / f"{i}.xlsx", f"ТЕСТ-{i}", f"{i:03d}B6", sticker="")
                seed_lab(main.storage)
                main.protocols.append(protocol)
            self.verify_protocols(main)
            limit = max(len(format_packets([r], main.schema)[0][0]) for r in main.results)
            with patch("arshin_generator.ui.main.format_packets", side_effect=lambda r, s: format_packets(r, s, limit)), \
                    patch.object(main, "choose_xml_path") as dialog, \
                    patch.object(QFileDialog, "getExistingDirectory", return_value=str(path)) as chooser:
                main.export_xml()
                self.wait_for_import(main)
                dialog.assert_not_called()
                chooser.assert_called_once()
            [entry] = main.storage.history()
            names = json.loads(entry["files"])
            stem = f"СИ-Экспорт_{date.today().isoformat()}"
            self.assertEqual(names, [f"{stem}_001.xml", f"{stem}_002.xml"])
            self.assertEqual(entry["directory"], str(path))
            for name in names:
                root, issues, _ = open_xml(path / name, main.schema)
                self.assertEqual(len(root), 1)
                self.assertFalse(issues)
            main.close()

    def test_save_settings_reopen_without_lab_audit_or_registry_check(self):
        with TemporaryDirectory() as directory:
            path = Path(directory)
            main = self.window(path, online=True)
            automatic = path / "Автоматическая"
            automatic.mkdir()
            previous = path / "Ручная"
            previous.mkdir()
            main.storage.set_setting("output_folder", str(previous))
            self.assertEqual(main.storage.xml_output(), (False, ""))
            self.assertEqual(main.output_folder(), previous)

            def configure(form):
                auto = form.automatic
                manual = auto.group().buttons()[0]
                self.assertTrue(manual.isChecked())
                choose = next(widget for widget in form.findChildren(QPushButton) if widget.text() == "Обзор…")
                self.assertFalse(choose.isEnabled())
                auto.click()
                self.assertTrue(choose.isEnabled())
                choose.click()
                form.save()

            with patch.object(QFileDialog, "getExistingDirectory", return_value=str(automatic)) as directory_dialog, \
                    patch.object(main, "recheck") as recheck, \
                    patch.object(main, "start_registry_checks") as registry:
                main.settings_btn.click()
                configure(main.settings_page)
                directory_dialog.assert_called_once()
                recheck.assert_not_called()
                registry.assert_not_called()
            main.close()
            reopened = self.window(path)
            self.assertEqual(reopened.storage.xml_output(), (True, str(automatic)))
            self.assertEqual(reopened.output_folder(), previous)
            self.assertEqual(reopened.storage.laboratory(), {})
            with reopened.storage.session() as db:
                self.assertEqual(db.execute("select count(*) from audit").fetchone()[0], 0)

            def switch_to_manual(form):
                auto = form.automatic
                manual = auto.group().buttons()[0]
                self.assertTrue(auto.isChecked())
                manual.click()
                form.save()

            reopened.settings_btn.click()
            switch_to_manual(reopened.settings_page)
            self.assertEqual(reopened.storage.xml_output(), (False, str(automatic)))
            self.assertEqual(reopened.output_folder(), previous)

    def test_force_button_bypasses_cache_reports_outage_and_preserves_previous_checks(self):
        with TemporaryDirectory() as directory, registry_http() as server:
            path = Path(directory)
            storage = Storage(path / "ui.sqlite3")
            session = RegistrySession(storage=storage, opener=server.opener)
            main = self.window(path, online=True, registry_session=session)
            workbook = fixture(path / "protocol.xlsx", "Обновление", "001B6", dual=True, sticker="")
            main.import_paths([workbook.path])
            self.wait_for_import(main)
            self.assertTrue(main.can_export)
            self.assertEqual(sum(server.calls.values()), 3)
            self.assertEqual(main.summary.text(), "Протоколов: 1  ·  Приборов: 1  ·  Готово СИ: 1")

            def open_settings(form):
                self.assertEqual(sum(server.calls.values()), 3)
                main.cancel_settings()

            main.settings_btn.click()
            open_settings(main.settings_page)
            main.recheck_btn.click()
            self.wait_for_import(main)
            self.assertEqual(sum(server.calls.values()), 3)

            def force(form):
                refresh = next(button for button in form.findChildren(QPushButton)
                               if button.text() == "Принудительно обновить данные ФИФ ОЕИ")
                self.assertTrue(refresh.isEnabled())
                refresh.click()
                self.assertFalse(refresh.isEnabled())
                self.assertTrue(main.busy)
                self.wait_for_import(main)
                self.assertTrue(refresh.isEnabled())
                self.assertIn(main.notice.text(), [label.text() for label in form.findChildren(QLabel)])
                main.cancel_settings()

            main.settings_btn.click()
            force(main.settings_page)
            self.assertEqual(sum(server.calls.values()), 6)
            self.assertIn("Обновлено: 2 · Не удалось проверить: 0", main.notice.text())
            self.assertTrue(main.can_export)
            previous = [tuple(row) for row in storage.registry_cache(0, session.wall_clock())]
            server.response = lambda *_: (401, {})
            main.settings_btn.click()
            force(main.settings_page)
            self.assertIn("Данные ФИФ ОЕИ не обновлены", main.notice.text())
            self.assertIn("Не удалось проверить: 2", main.notice.text())
            self.assertFalse(main.can_export)
            self.assertEqual(main.summary.text(), "Протоколов: 1  ·  Приборов: 1  ·  Готово СИ: 0")
            self.assertEqual(previous, [tuple(row) for row in storage.registry_cache(0, session.wall_clock())])
            main.show()
            self.app.processEvents()
            self.assertGreater(main.summary.geometry().top(), main.source.geometry().bottom())
            self.assertEqual(main.summary.geometry().right(), main.source.geometry().right())
            main.close()

            # A fresh application instance reuses the unexpired successful records.
            reopened = self.window(path, online=True, registry_session=RegistrySession(storage=storage, opener=server.opener))
            before = server.calls.copy()
            reopened.import_paths([workbook.path])
            self.wait_for_import(reopened)
            self.assertEqual(server.calls, before)
            self.assertTrue(reopened.can_export)
            reopened.close()

    def test_action_toolbar_fits_full_text_and_wraps_whole_groups(self):
        with TemporaryDirectory() as directory:
            main = self.window(Path(directory))
            main.show()
            split_buttons = (main.add_btn, main.recheck_btn, main.export_btn, main.pdf.button)
            labels = [control.action for control in split_buttons] + [main.remove_btn, main.journal_btn]
            left = (main.add_btn, main.journal_btn, main.remove_btn, main.recheck_btn)
            right = (main.export_btn, main.pdf.button)
            for width, wrapped in ((900, True), (main.minimumWidth(), True), (1100, False)):
                with self.subTest(width=width):
                    main.resize(width, 550)
                    self.app.processEvents()
                    for button in labels:
                        option = QStyleOptionButton()
                        button.initStyleOption(option)
                        area = button.style().subElementRect(QStyle.SubElement.SE_PushButtonContents, option, button)
                        metrics = button.fontMetrics()
                        self.assertGreaterEqual(area.width(), metrics.horizontalAdvance(button.text()), button.text())
                        self.assertGreaterEqual(area.width(), metrics.boundingRect(button.text()).width(), button.text())
                        self.assertGreaterEqual(area.height(), metrics.height(), button.text())
                        self.assertEqual(button.font(), main.remove_btn.font())
                        self.assertEqual(button.height(), main.remove_btn.height())
                    for control in split_buttons:
                        self.assertEqual(control.arrow.width(), split_buttons[0].arrow.width())
                        self.assertEqual(control.arrow.height(), control.action.height())
                        self.assertEqual(control.arrow.y(), control.action.y())
                        self.assertEqual(control.arrow.x(), control.action.geometry().right() + 1)
                    for group in (left, right):
                        self.assertEqual(len({control.y() for control in group}), 1)
                        for control in group:
                            self.assertTrue(main.protocol_page.rect().contains(control.geometry()))
                        for before, after in zip(group, group[1:]):
                            self.assertLess(before.geometry().right(), after.x())
                    if wrapped:
                        self.assertGreater(right[0].y(), left[0].geometry().bottom())
                    else:
                        self.assertEqual(right[0].y(), left[0].y())
                        self.assertLess(left[-1].geometry().right(), right[0].x())

    def test_split_button_opens_menu_with_mouse_and_keyboard(self):
        with TemporaryDirectory() as directory:
            main = self.window(Path(directory))
            main.show()
            self.app.processEvents()
            control = main.add_btn
            menu = control.menu()
            openings = []

            def close_menu():
                openings.append(menu)
                QTimer.singleShot(0, menu.close)

            menu.aboutToShow.connect(close_menu)
            with patch.object(main, "choose_input_files", return_value=[]) as choose_files:
                control.action.setFocus()
                QTest.keyClick(control.action, Qt.Key.Key_Space)
                choose_files.assert_called_once()
                self.assertFalse(openings)
                QTest.keyClick(control.action, Qt.Key.Key_Tab)
                self.assertTrue(control.arrow.hasFocus())
                QTest.keyClick(control.arrow, Qt.Key.Key_Space)
                self.assertEqual(len(openings), 1)
                QTest.mouseClick(control.arrow, Qt.MouseButton.LeftButton)
                self.assertEqual(len(openings), 2)
                choose_files.assert_called_once()

    def test_pdf_selects_destination_runs_with_xml_unavailable_and_reports_progress(self):
        with TemporaryDirectory() as directory:
            folder = Path(directory)
            main = self.window(folder)
            protocol = fixture(folder / "Выбранный.xlsx", "Недостаточно данных для XML", "001B6", temperature=None)
            main.protocols = [protocol]
            main.recheck()
            self.assertFalse(main.export_all_action.isEnabled())
            notices = []

            def batch(jobs, *, replace_existing, progress):
                self.assertEqual([job.source for job in jobs], [protocol.path])
                self.assertFalse(replace_existing)
                progress(protocol.path, 1, 1)
                return [PdfResult(protocol.path, "created")]

            show_progress = main.pdf.show_progress

            def track(source, index, total):
                show_progress(source, index, total)
                notices.append(main.pdf.status.text())

            with patch.object(main.pdf, "show_progress", side_effect=track), \
                    patch.object(QFileDialog, "getExistingDirectory", return_value=str(folder)) as choose, \
                    patch("arshin_generator.ui.pdf.message", return_value=False), \
                    patch("arshin_generator.ui.pdf.create_pdfs", side_effect=batch) as exporter:
                main.pdf.action.click()
                self.assertFalse(main.pdf.action.isEnabled())
                main.pdf.start([protocol.path])
                loop = QEventLoop()
                main.pdf.thread.finished.connect(loop.quit)
                QTimer.singleShot(5000, loop.quit)
                loop.exec()
                exporter.assert_called_once()
                choose.assert_called_once()
            self.assertEqual(main.storage.setting("pdf_folder"), "")
            self.assertTrue(main.pdf.action.isEnabled())
            self.assertEqual(notices, ["Создание PDF… 0 из 1"])
            self.assertIn("Создано PDF: 1", main.pdf.status.text())
            self.assertFalse(main.pdf.open.isHidden())

    def test_pdf_folder_can_be_saved_in_settings_and_reused(self):
        with TemporaryDirectory() as directory:
            root = Path(directory)
            main = self.window(root)

            def configure(form):
                field = next(w for w in form.findChildren(QLineEdit) if w.accessibleName() == "Папка для сохранения PDF")
                picker = next(w for w in field.parentWidget().findChildren(QPushButton) if w.text() == "Обзор…")
                picker.click()
                form.save()

            with patch.object(QFileDialog, "getExistingDirectory", return_value=str(root)):
                main.settings_btn.click()
                configure(main.settings_page)
            main.close()
            reopened = self.window(root)
            with patch.object(QFileDialog, "getExistingDirectory") as choose:
                self.assertEqual(reopened.pdf.destination(), root)
                choose.assert_not_called()
            reopened.storage.set_setting("pdf_folder", str(root / "пропавшая папка"))
            with patch("arshin_generator.ui.pdf.message", return_value=True), \
                    patch.object(QFileDialog, "getExistingDirectory", return_value="") as choose:
                self.assertIsNone(reopened.pdf.destination())
                choose.assert_called_once()

    def test_automatic_single_export_uses_next_unused_name_and_keeps_manual_folder(self):
        with TemporaryDirectory() as directory:
            path = Path(directory)
            main = self.window(path)
            seed_lab(main.storage)
            main.protocols = [fixture(path / "first.xlsx", "ТЕСТ-1", "001B6", sticker="")]
            self.verify_protocols(main)
            old_path = path / "СИ-Экспорт_ТЕСТ-1.xml"
            old_path.write_bytes(b"existing file")
            main.storage.save_xml_output(True, str(path))
            manual = path / "Последняя ручная папка"
            manual.mkdir()
            main.storage.set_setting("output_folder", str(manual))
            with patch.object(main, "choose_xml_path") as single_dialog, \
                    patch.object(QFileDialog, "getExistingDirectory") as folder_dialog, \
                    patch("arshin_generator.ui.main.message") as prompt, \
                    patch("arshin_generator.ui.main.confirm_repeat_export", return_value=True) as confirm:
                main.export_btn.click()
                self.wait_for_import(main)
                main.export_btn.click()
                self.wait_for_import(main)
                single_dialog.assert_not_called()
                folder_dialog.assert_not_called()
                prompt.assert_not_called()
                confirm.assert_called_once()
            for number in (2, 3):
                xml = path / f"СИ-Экспорт_ТЕСТ-1_{number}.xml"
                root, issues, _ = open_xml(xml, main.schema)
                self.assertEqual(len(root), 1)
                self.assertFalse(issues)
            self.assertEqual(old_path.read_bytes(), b"existing file")
            self.assertEqual(len(main.storage.history()), 2)
            self.assertEqual(main.output_folder(), manual)
            self.assertIn("СИ-Экспорт_ТЕСТ-1_3.xml", main.pdf.status.text())

    def test_automatic_split_reserves_all_parts_and_retries_atomic_collision(self):
        with TemporaryDirectory() as directory:
            path = Path(directory)
            main = self.window(path)
            seed_lab(main.storage)
            main.protocols = [fixture(path / f"{i}.xlsx", f"ТЕСТ-{i}", f"00{i}B6", sticker="") for i in (1, 2)]
            self.verify_protocols(main)
            main.storage.save_xml_output(True, str(path))
            stem = f"СИ-Экспорт_{date.today().isoformat()}"
            old_part = path / f"{stem}_009.xml"
            old_part.write_bytes(b"existing series")
            limit = max(len(format_packets([r], main.schema)[0][0]) for r in main.results)

            def collide(packets, schema, paths, storage, confirmer, **options):
                if paths[0].name == f"{stem}_2_001.xml":
                    paths[1].write_bytes(b"created meanwhile")
                return export(packets, schema, paths, storage, confirmer, **options)

            with patch("arshin_generator.ui.main.format_packets", side_effect=lambda r, s: format_packets(r, s, limit)), \
                    patch("arshin_generator.ui.main.export", side_effect=collide) as write, \
                    patch.object(QFileDialog, "getExistingDirectory") as dialog:
                main.export_btn.click()
                self.wait_for_import(main)
                self.assertEqual(write.call_count, 2)
                dialog.assert_not_called()
            self.assertEqual(old_part.read_bytes(), b"existing series")
            self.assertFalse((path / f"{stem}_2_001.xml").exists())
            self.assertEqual((path / f"{stem}_2_002.xml").read_bytes(), b"created meanwhile")
            [entry] = main.storage.history()
            names = json.loads(entry["files"])
            self.assertEqual(names, [f"{stem}_3_001.xml", f"{stem}_3_002.xml"])
            for filename in names:
                root, issues, _ = open_xml(path / filename, main.schema)
                self.assertEqual(len(root), 1)
                self.assertFalse(issues)
            self.assertIn("файлов 2", main.pdf.status.text())
            self.assertEqual(main.pdf.open.toolTip(), str(path))

    def test_automatic_folder_fallback_is_explicit_and_does_not_change_settings(self):
        for failure in ("missing", "no_space", "permission"):
            with self.subTest(failure=failure), TemporaryDirectory() as directory:
                path = Path(directory)
                main = self.window(path)
                seed_lab(main.storage)
                main.protocols = [fixture(path / "first.xlsx", "ТЕСТ-1", "001B6", sticker="")]
                self.verify_protocols(main)
                unavailable = path / "Постоянная"
                temporary = path / "Разовая"
                temporary.mkdir()
                if failure != "missing":
                    unavailable.mkdir()
                main.storage.save_xml_output(True, str(unavailable))
                main.storage.set_setting("output_folder", str(path))

                def write(packets, schema, paths, storage, confirmer, **options):
                    if paths[0].parent == unavailable:
                        if failure == "no_space":
                            raise OSError(ENOSPC, "Недостаточно места")
                        raise PermissionError("Папка недоступна на запись")
                    return export(packets, schema, paths, storage, confirmer, **options)

                with patch("arshin_generator.ui.main.export", side_effect=write), \
                        patch("arshin_generator.ui.main.message", return_value=False) as prompt, \
                        patch.object(QFileDialog, "getExistingDirectory", return_value=str(temporary)) as chooser:
                    main.export_btn.click()
                    self.wait_for_import(main)
                    prompt.assert_called_once()
                    chooser.assert_not_called()
                    self.assertFalse(main.storage.history())
                    self.assertEqual(list(temporary.iterdir()), [])
                    prompt.return_value = True
                    main.export_btn.click()
                    self.wait_for_import(main)
                    chooser.assert_called_once()
                [entry] = main.storage.history()
                self.assertEqual(entry["directory"], str(temporary))
                xml = temporary / "СИ-Экспорт_ТЕСТ-1.xml"
                _, issues, _ = open_xml(xml, main.schema)
                self.assertFalse(issues)
                self.assertEqual(main.storage.xml_output(), (True, str(unavailable)))
                self.assertEqual(main.storage.setting("output_folder"), str(path))

    def test_automatic_export_continues_after_refreshing_registry(self):
        with TemporaryDirectory() as directory, registry_http() as server:
            path = Path(directory)
            ticks = [0]
            session = RegistrySession(clock=lambda: ticks[0], opener=server.opener)
            main = self.window(path, online=True, registry_session=session)
            seed_lab(main.storage)
            main.storage.save_xml_output(True, str(path))
            protocol = fixture(path / "first.xlsx", "ТЕСТ-1", "001B6", sticker="")
            main.import_paths([protocol.path])
            self.wait_for_import(main)
            self.assertEqual(sum(server.calls.values()), 3)
            ticks[0] += REGISTRY_TTL
            xml = path / "СИ-Экспорт_ТЕСТ-1.xml"
            with patch.object(main, "choose_xml_path") as file_dialog, \
                    patch.object(QFileDialog, "getExistingDirectory") as folder_dialog:
                main.export_btn.click()
                self.assertFalse(xml.exists())
                self.assertFalse(main.storage.history())
                self.wait_for_import(main)
                file_dialog.assert_not_called()
                folder_dialog.assert_not_called()
            self.assertEqual(sum(server.calls.values()), 6)
            root, issues, _ = open_xml(xml, main.schema)
            self.assertEqual(len(root), 1)
            self.assertFalse(issues)
            self.assertEqual(len(main.storage.history()), 1)


    def test_ambiguous_mieta_can_only_be_corrected_in_excel(self):
        with TemporaryDirectory() as directory:
            path = Path(directory)
            main = self.window(path)
            protocol = fixture(path / "ui.xlsx", "ТЕСТ-КАРТОЧКИ", "001B6")
            item = etalon()
            protocol.equipment = [item]
            main.protocols = [protocol]
            main.workspace.type_lookups["56560-14"] = TypeLookup(title="Термопреобразователи сопротивления")
            day = date.fromisoformat(protocol.fields["verification_date"].value)
            first = ("41", "32777.06.2Р.01000001", "ГПС 1")
            second = ("42", "32777.06.2Р.01000002", "ГПС 2")
            cases = []
            for args in (first, second):
                row, detail = mieta(*args)
                detail["cresults"][0]["verification_date"] = "01.01.2026"
                cases.append((row, detail))
            found = lookup_equipment(item, day, FixtureClient(cases))
            self.assertEqual(found.state, "choice")
            key = lookup_key(item, day.isoformat())
            main.workspace.lookups[key] = found
            main.recheck()
            dialog = ProtocolPage(main, protocol)
            texts = "\n".join(label.text() for label in dialog.scroll.widget().findChildren(QLabel))
            self.assertEqual(texts.count("Не удалось однозначно подтвердить запись"), 1)
            self.assertIn(item.source, texts)
            self.assertNotIn(first[1], texts)
            self.assertNotIn(second[1], texts)
            self.assertNotIn("Выбрать запись", [button.text() for button in dialog.findChildren(QPushButton)])
            self.assertEqual(len(dialog.scroll.widget().findChildren(QTableView)), 2)
            self.assertEqual(dialog.equipment_models["mieta"].rows[0][1][-1], "Не подтверждено")
            self.assertFalse(main.can_export)
            self.assertFalse(main.storage.entries())
            number = first[1].replace("Р", "P")
            changed = replace(item, source_id=number, type_number="", registration=number)
            protocol.equipment = [changed]
            main.workspace.lookups[lookup_key(changed, day.isoformat())] = lookup_equipment(changed, day, FixtureClient(cases))
            main.recheck()
            texts = "\n".join(label.text() for label in dialog.scroll.widget().findChildren(QLabel))
            self.assertEqual(texts.count("ФИФ ОЕИ не подтвердил средство поверки с указанными реквизитами"), 1)
            self.assertNotIn("латинская", texts)
            self.assertFalse(main.can_export)
            dialog.close()

    def test_protocol_preview_shows_all_values_emitted_to_xml(self):
        with TemporaryDirectory() as directory:
            path = Path(directory)
            main = self.window(path)
            method = "ГОСТ 8.461-2009 ГСИ. Термопреобразователи сопротивления. Методика поверки для испытаний"
            good = fixture(path / "good.xlsx", "Первичный", "001B6", method=method)
            bad = fixture(path / "bad.xlsx", "Периодический", "002B6", outcome="НЕ СООТВЕТСТВУЕТ", kind="периодической")
            for key, value in (("structure", "Три части"), ("brief", "Проверен указанный диапазон"),
                               ("additional", "Контрольные сведения")):
                good.fields[key] = Datum(value, "Данные испытания")
            main.protocols = [good, bad]
            self.verify_protocols(main)
            self.assertTrue(main.can_export)
            dialog = ProtocolPage(main, good)
            [good_xml, bad_xml], errors, _ = main.schema.inspect(format_packets(main.results, main.schema)[0][0])
            self.assertFalse(errors)
            fields = preview_fields(dialog)
            tags = {
                "Модификация СИ": "modification", "Условный шифр знака поверки": "signCipher",
                "Владелец СИ": "miOwner", "Документ на методику поверки": "docTitle", "ФИО поверителя": "metrologist",
                "Номер наклейки": "stickerNum", "Температура": "temperature", "Атмосферное давление": "pressure",
                "Относительная влажность": "hymidity", "Другие факторы": "other",
                "Состав СИ, представленного на поверку": "structure", "Краткая характеристика объема поверки": "characteristics",
                "Прочие сведения": "additional_info",
            }
            for title, tag in tags.items():
                with self.subTest(field=title):
                    self.assertEqual(fields[title], good_xml.findtext(f".//{{{NS}}}{tag}"))
            for title, tag in (("Использование результатов калибровки", "calibration"),
                               ("Знак поверки в паспорте", "signPass"), ("Знак поверки на СИ", "signMi")):
                self.assertEqual(fields[title], {"false": "Нет", "true": "Да"}[good_xml.findtext(f".//{{{NS}}}{tag}")])
            for title, tag in (("Дата поверки", "vrfDate"), ("Действительна до", "validDate")):
                self.assertEqual(fields[title], date.fromisoformat(good_xml.findtext(f"{{{NS}}}{tag}")).strftime("%d.%m.%Y"))
            self.assertEqual(fields["Поверка в сокращенном объеме"], "Да")
            self.assertEqual(fields["Тип поверки"], "Первичная")
            self.assertEqual(good_xml.findtext(f"{{{NS}}}type"), "1")
            self.assertEqual(fields["Условный шифр знака поверки"], "ВЦЯ")
            self.assertEqual(fields["ФИО поверителя"], "Тестова А.В.")
            self.assertEqual(fields["Тип СИ в реестре ФИФ ОЕИ"], "56560-14 · Термопреобразователи сопротивления")
            self.assertEqual(dialog.instrument_model.headers, ("Заводской №", "Год выпуска", "Результат поверки"))
            self.assertEqual(dialog.instrument_model.rows[0][1], (good_xml.findtext(f".//{{{NS}}}manufactureNum"),
                             good_xml.findtext(f".//{{{NS}}}manufactureYear"), "Пригодно"))

            dialog.selector.setCurrentIndex(1)
            fields = preview_fields(dialog)
            self.assertEqual(fields["Тип поверки"], "Периодическая")
            self.assertEqual(bad_xml.findtext(f"{{{NS}}}type"), "2")
            self.assertEqual(fields["Причины непригодности"], bad_xml.findtext(f".//{{{NS}}}reasons"))
            self.assertEqual(dialog.instrument_model.rows[0][1], ("002B6", None, "Непригодно"))
            for title in ("Действительна до", "Номер наклейки", "Знак поверки в паспорте", "Знак поверки на СИ",
                          "Поверка в сокращенном объеме", "Состав СИ, представленного на поверку", "Прочие сведения"):
                self.assertNotIn(title, fields)
            self.assertIsNone(bad_xml.find(f"{{{NS}}}validDate"))
            for record in (good_xml, bad_xml):
                self.assertFalse(any("certificate" in node.tag.lower() for node in record.iter()))
            texts = [widget.text() for widget in dialog.scroll.widget().findChildren(QLabel)]
            self.assertNotIn("№ свидетельства", texts)
            dialog.close()

    def test_settings_default_edit_restart_and_preserve_saved_values(self):
        with TemporaryDirectory() as directory:
            path = Path(directory)
            main = self.window(path)
            p = fixture(path / "original.xlsx", "Один", "001B6", sticker="")
            main.protocols = [p]
            self.verify_protocols(main)
            dialog = ProtocolPage(main, p)

            def edit(form):
                self.assertEqual(form.editor.values(), {"sign_cipher": "ВЦЯ", "calibration": False})
                cipher = form.editor.controls["sign_cipher"]
                calibration = form.editor.controls["calibration"]
                self.assertEqual(calibration.currentText(), "Нет")
                cipher.setText("ТСТ")
                calibration.setCurrentText("Да")
                form.save()

            main.settings_btn.click()
            edit(main.settings_page)
            self.assertEqual(preview_fields(dialog)["Условный шифр знака поверки"], "ТСТ")
            self.assertEqual(preview_fields(dialog)["Использование результатов калибровки"], "Да")
            xml = result_element(main.results[0])
            self.assertEqual(xml.findtext(f"{{{NS}}}signCipher"), "ТСТ")
            self.assertEqual(xml.findtext(f"{{{NS}}}calibration"), "true")
            dialog.close()
            main.close()

            reopened = self.window(path)
            self.assertEqual(reopened.storage.laboratory(), {"sign_cipher": "ТСТ", "calibration": True})
            p.fields["sign_cipher"] = Datum("ЛАБ", "Таблицы!F22")
            p.fields["calibration"] = Datum(False, "Таблицы!F21")
            reopened.protocols = [p]
            self.verify_protocols(reopened)
            xml = result_element(reopened.results[0])
            self.assertEqual(xml.findtext(f"{{{NS}}}signCipher"), "ЛАБ")
            self.assertEqual(xml.findtext(f"{{{NS}}}calibration"), "false")

            # A pre-existing database with only one saved field receives the new fallback for the other.
            reopened.storage.save_laboratory({"sign_cipher": "МВ"}, "Тест")
            for key in ("sign_cipher", "calibration"):
                p.fields.pop(key)
            reopened.recheck()
            self.assertEqual(reopened.storage.laboratory(), {"sign_cipher": "МВ"})
            xml = result_element(reopened.results[0])
            self.assertEqual(xml.findtext(f"{{{NS}}}signCipher"), "МВ")
            self.assertEqual(xml.findtext(f"{{{NS}}}calibration"), "false")


if __name__ == "__main__":
    unittest.main()
