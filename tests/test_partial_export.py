import json
from datetime import date
import os
from threading import get_ident
import unittest
from unittest.mock import patch

from PySide6.QtWidgets import QDialog, QLabel, QPlainTextEdit

from arshin_generator import readers
from arshin_generator.arshin import NS, format_packets, open_xml, verify_disk_content
from arshin_generator.registry import lookup_key
from arshin_generator.source_files import CHANGED, UNAVAILABLE, check_content
from tests import test_workspaces
from tests.other_reader import OtherReader, write_other_book
from tests.test_public_registry import registry_http
from tests.test_workflow import fixture


class PartialExportTests(unittest.TestCase):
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

    def book(self, number, serial, **kwargs):
        return fixture(self.root / f"{number}.xlsx", number, serial, sticker="", **kwargs)

    def serials(self, path, main):
        root, errors, _ = open_xml(path, main.schema)
        self.assertFalse(errors)
        return [entry.findtext(f".//{{{NS}}}manufactureNum") for entry in root]

    def test_ready_only_leaves_out_protocol_with_cyrillic_serial(self):
        with registry_http() as server:
            main = self.window(server.opener)
            good = self.book("Готовый", "008b6")
            bad = self.book("С кириллицей", "009В6")
            self.open_files(main, good.path, bad.path)
            self.assertFalse(main.export_all_action.isEnabled())
            self.assertTrue(main.export_ready_action.isEnabled())
            destination = self.root / "Готовые.xml"
            with patch("arshin_generator.ui.main.confirm_export_plan", return_value=True) as confirm, \
                    patch.object(main, "choose_xml_path", return_value=destination):
                main.export_ready_action.trigger()
                self.wait(main)
                [omitted] = confirm.call_args.args[1].excluded
                self.assertIn("009В6» содержит кириллицу", omitted.reason)
            self.assertEqual(self.serials(destination, main), ["008b6"])

    def test_mixed_export_uses_complete_protocols_ignores_filter_marks_and_other_tabs(self):
        def invalid_measurement(book):
            book["Таблицы"]["G37"] = None

        with registry_http() as server:
            main = self.window(server.opener)
            good = self.book("Готовый", "008B6")
            bad = self.book("Партия", "", count=2, customize=invalid_measurement)
            outside = self.book("Другая вкладка", "010B6", owner="")
            self.open_files(main, outside.path)
            main.tabs.new_tab()
            self.open_files(main, good.path, bad.path)
            self.assertTrue(main.export_btn.isEnabled())
            self.assertFalse(main.export_all_action.isEnabled())
            self.assertTrue(main.export_ready_action.isEnabled())
            main.search_input.setText(bad.number)
            self.mark(main, 0)
            before = server.calls.copy()
            destination = self.root / "one.xml"
            with patch("arshin_generator.ui.main.confirm_export_plan", return_value=True) as confirm, \
                    patch.object(main, "choose_xml_path", return_value=destination) as choose:
                main.export_btn.click()
                choose.assert_not_called()
                self.assertFalse(main.busy)
                main.export_ready_action.trigger()
                self.wait(main)
                plan = confirm.call_args.args[1]
                self.assertEqual([p.path for p in plan.protocols], [good.path])
                self.assertEqual(len(plan.results), 1)
                [omitted] = plan.excluded
                self.assertEqual((omitted.protocol, omitted.instruments), (bad.number, 2))
                self.assertIn("измерения", omitted.reason)
                self.assertIn(good.number, choose.call_args.args[0].name)
            self.assertEqual(self.serials(destination, main), ["008B6"])
            self.assertEqual(main.search_input.text(), bad.number)
            self.assertEqual(main.source_model.marked_paths, {bad.path})
            self.assertEqual([p.path for p in main.protocols], [good.path, bad.path])
            self.assertEqual(server.calls, before)
            [entry] = main.storage.history()
            self.assertEqual(json.loads(entry["excluded"])[0]["source"], str(bad.path))
            self.assertEqual(list(main.storage.export_context(entry["id"]).values()), [good.number])
            with self.storage.session() as db:
                [row] = db.execute("select data from export_items where export_id=?", (entry["id"],)).fetchall()
                self.assertEqual(json.loads(row[0])["digest"], good.digest)
                self.assertEqual(json.loads(row[0])["export_mode"], "ready_only")
            self.assertIn("XML сохранён: 1 записей из 1 протоколов", main.pdf.status.text())

    def test_preflight_limits_disk_reads_and_lists_unavailable_changed_and_unready_before_cancel(self):
        with registry_http() as server:
            main = self.window(server.opener)
            good = self.book("Готовый", "008B6")
            changed = self.book("Изменённый", "009B6")
            unavailable = self.book("Перемещённый", "010B6")
            bad = self.book("Без владельца", "011B6", owner="")
            self.open_files(main, *(p.path for p in (good, changed, unavailable, bad)))
            with changed.path.open("ab") as stream:
                stream.write(b"modified")
            unavailable.path.unlink()
            self.mark(main, 0)
            calls = []
            current_thread = get_ident()

            def preflight(protocols):
                calls.append((get_ident(), [p.path for p in protocols]))
                return check_content(protocols)

            def dismiss(dialog):
                self.assertIn("Протоколов к выгрузке: 1 из 4", "\n".join(w.text() for w in dialog.findChildren(QLabel)))
                text = dialog.findChild(QPlainTextEdit).toPlainText()
                for name, reason in ((changed.number, "изменён"), (unavailable.number, "недоступен"),
                                     (bad.number, "владельца")):
                    self.assertTrue(any(name in line and reason in line for line in text.splitlines()), text)
                return QDialog.DialogCode.Rejected

            before = server.calls.copy()
            with patch("arshin_generator.ui.main.check_content", side_effect=preflight), \
                    patch.object(QDialog, "exec", dismiss), \
                    patch.object(main, "choose_xml_path") as choose:
                main.export_ready_action.trigger()
                self.wait(main)
                choose.assert_not_called()
            self.assertEqual([paths for _, paths in calls], [[good.path, changed.path, unavailable.path]])
            self.assertNotEqual(calls[0][0], current_thread)
            self.assertEqual(main.workspace.file_issues, {changed.path: CHANGED, unavailable.path: UNAVAILABLE})
            self.assertIn("Готово СИ: 1", main.summary.text())
            self.assertFalse(main.storage.history())
            self.assertEqual(main.source_model.marked_paths, {good.path})
            self.assertEqual(server.calls, before)

    def test_no_ready_protocol_disables_partial_and_all_stale_stops_before_confirmation(self):
        with registry_http() as server:
            main = self.window(server.opener)
            bad = self.book("Неготовый", "008B6", owner="")
            self.open_files(main, bad.path)
            self.assertFalse(main.export_ready_action.isEnabled() or main.export_btn.isEnabled())
            good = self.book("Готовый", "009B6")
            self.open_files(main, good.path)
            good.path.unlink()
            with patch("arshin_generator.ui.main.confirm_export_plan") as confirm:
                main.export_ready_action.trigger()
                self.wait(main)
                confirm.assert_not_called()
            self.assertIn("готовых протоколов нет", main.notice.text())
            self.assertFalse(main.export_ready_action.isEnabled() or main.storage.history())

    def test_source_changes_after_confirmation_cancel_atomic_export_and_keep_existing_file(self):
        for phase in ("confirmation", "destination", "format", "audit"):
            with self.subTest(phase=phase), registry_http() as server:
                main = self.window(server.opener)
                ready = self.book(f"Готовый-{phase}", "008B6")
                bad = self.book(f"Неготовый-{phase}", "009B6", owner="")
                self.open_files(main, ready.path, bad.path)
                output = self.root / f"{phase}.xml"
                original = b"previous XML"
                output.write_bytes(original)

                def change():
                    with ready.path.open("ab") as stream:
                        stream.write(b"modified")

                def confirm(_, plan):
                    self.assertEqual([p.path for p in plan.protocols], [ready.path])
                    if phase == "confirmation":
                        change()
                    return True

                def choose(_):
                    if phase == "destination":
                        change()
                    return output

                def format_xml(records, schema):
                    packets = format_packets(records, schema)
                    if phase == "format":
                        change()
                    return packets

                def verify(payload, items, schema):
                    verify_disk_content(payload, items, schema)
                    if phase == "audit" and output.read_bytes() != original:
                        change()

                with patch("arshin_generator.ui.main.confirm_export_plan", side_effect=confirm), \
                        patch.object(main, "choose_xml_path", side_effect=choose), \
                        patch("arshin_generator.ui.main.format_packets", side_effect=format_xml), \
                        patch("arshin_generator.arshin.verify_disk_content", side_effect=verify):
                    main.export_ready_action.trigger()
                    self.wait(main)
                self.assertEqual(output.read_bytes(), original)
                self.assertFalse(main.storage.history())
                self.assertFalse(list(self.root.glob(".arshin-*")))
                self.assertEqual(main.workspace.file_issues, {ready.path: CHANGED})
                self.assertIn("XML не сформирован", main.notice.text())

    def test_expired_excluded_cache_ignored_and_included_expiry_cancels_without_requests(self):
        with registry_http() as server:
            main = self.window(server.opener)
            ready = self.book("Действующий", "008B6")
            late = self.book("Просроченный", "009B6", equipment_serial="099")
            self.open_files(main, ready.path, late.path)
            session = main.registry
            day = late.fields["verification_date"].value
            key = lookup_key(late.equipment[0], day)
            session.equipment[key] = session.clock() - 1, session.equipment[key][1]
            before = server.calls.copy()
            server.response = lambda *_: (503, {})
            output = self.root / "partial.xml"
            with patch("arshin_generator.ui.main.confirm_export_plan", return_value=True) as confirm, \
                    patch.object(main, "choose_xml_path", return_value=output):
                main.export_ready_action.trigger()
                self.wait(main)
                self.assertIn("актуальная проверка", confirm.call_args.args[1].excluded[0].reason)
            self.assertEqual(self.serials(output, main), ["008B6"])
            self.assertEqual(server.calls, before)

            destination = self.root / "never.xml"

            def expire_in_dialog(_):
                key = lookup_key(ready.equipment[0], day)
                session.equipment[key] = session.clock() - 1, session.equipment[key][1]
                return destination

            with patch("arshin_generator.ui.main.confirm_export_plan", return_value=True), \
                    patch("arshin_generator.ui.main.confirm_repeat_export", return_value=True), \
                    patch.object(main, "choose_xml_path", side_effect=expire_in_dialog):
                main.export_ready_action.trigger()
                self.wait(main)
            self.assertFalse(destination.exists())
            self.assertEqual(len(main.storage.history()), 1)
            self.assertEqual(server.calls, before)
            self.assertIn("Истёк срок проверки включённых сведений", main.notice.text())

    def test_automatic_multi_packet_ready_export_and_shared_sticker_rule(self):
        with registry_http() as server:
            main = self.window(server.opener)
            first = self.book("Первый", "008B6")
            second = self.book("Второй", "009B6")
            twins = [fixture(self.root / f"sticker-{i}.xlsx", f"Наклейка {i}", f"01{i}B6", sticker="А10")
                     for i in (1, 2)]
            self.open_files(main, *(p.path for p in (first, second, *twins)))
            main.storage.save_xml_output(True, str(self.root))
            limit = max(len(format_packets([record], main.schema)[0][0]) for record in main.results[:2])
            with patch("arshin_generator.ui.main.confirm_export_plan", return_value=True), \
                    patch("arshin_generator.ui.main.format_packets", side_effect=lambda r, s: format_packets(r, s, limit)):
                main.export_ready_action.trigger()
                self.wait(main)
            [entry] = main.storage.history()
            filenames = json.loads(entry["files"])
            self.assertEqual(filenames, [f"СИ-Экспорт_{date.today().isoformat()}_{i:03d}.xml" for i in (1, 2)])
            self.assertEqual([self.serials(self.root / file, main) for file in filenames], [["008B6"], ["009B6"]])
            self.assertEqual(len(json.loads(entry["excluded"])), 2)
            self.assertIn("файлов 2", main.pdf.status.text())

    def test_mixed_readers_full_and_partial_xml_and_history(self):
        with registry_http() as server, patch.object(readers, "READERS", (*readers.READERS, OtherReader)):
            main = self.window(server.opener)
            rtd = self.book("ТСП", "008B6")
            other = self.root / "other.xlsx"
            write_other_book(other)
            self.open_files(main, rtd.path, other)
            self.assertTrue(main.can_export)
            full = self.root / "full.xml"
            with patch.object(main, "choose_xml_path", return_value=full):
                main.export_btn.click()
                self.wait(main)
            self.assertEqual(self.serials(full, main), ["008B6", "00018Z"])
            for other_ready, expected in ((True, "00018Z"), (False, "008B6")):
                fixture(rtd.path, rtd.number, "008B6", owner="" if other_ready else "Лаборатория", sticker="")
                write_other_book(other, owner="Лаборатория" if other_ready else "")
                main.reload_protocols(full=True)
                self.wait(main)
                self.assertTrue(main.export_ready_action.isEnabled())
                output = self.root / f"{expected}.xml"
                with patch.object(main, "choose_xml_path", return_value=output), \
                        patch("arshin_generator.ui.main.confirm_export_plan", return_value=True), \
                        patch("arshin_generator.ui.main.confirm_repeat_export", return_value=True) as confirm:
                    main.export_ready_action.trigger()
                    self.wait(main)
                    [match] = confirm.call_args.args[1]
                    self.assertEqual(match.source, other if other_ready else rtd.path)
                self.assertEqual(self.serials(output, main), [expected])
                entry = next(row for row in main.storage.history() if output.name in json.loads(row["files"]))
                self.assertEqual(list(main.storage.export_context(entry["id"]).values()),
                                 ["Протокол 45" if other_ready else rtd.number])
                [excluded] = json.loads(entry["excluded"])
                self.assertEqual(excluded["source"], str(rtd.path if other_ready else other))
            main.search_input.setText("00018Z")
            self.assertEqual([protocol.path for protocol, _ in main.source_model.rows], [other])
            main.status_filter.setCurrentIndex(main.status_filter.findData("errors"))
            self.assertEqual([protocol.path for protocol, _ in main.source_model.rows], [other])
            self.mark(main, 0)
            source = main.workspace
            main.tabs.new_tab()
            target = main.workspace
            self.switch(main, source)
            main.tabs.transfer(target.id, move=False)
            self.assertEqual(target.protocols[0].reader, OtherReader.VERSION)
