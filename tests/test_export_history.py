"""Задание 7: история экспорта и предупреждение о повторной выгрузке.

Проверяет локальную историю SQLite, поиск и фильтры, подробности выгрузки,
открытие XML и папки по явному действию, обратную совместимость базы,
а также определение повторных выгрузок по модели Result.identity.
"""

from contextlib import closing
from datetime import date
from hashlib import sha256
import json
import os
from pathlib import Path
import sqlite3
from tempfile import TemporaryDirectory
from time import perf_counter
import unittest
from unittest.mock import Mock, patch

from PySide6.QtCore import QDate, QEventLoop, QTimer, Qt, QUrl
from PySide6.QtGui import QDesktopServices, QKeySequence, QShortcut
from PySide6.QtTest import QTest
from PySide6.QtWidgets import QApplication, QDialog, QPushButton

from arshin_generator import readers
from arshin_generator.arshin import Schema, record_digest
from arshin_generator.domain import READY, Datum, Instrument, Protocol, Result
from arshin_generator.export_plan import ExportPlan, ExportSource
from arshin_generator.registry import lookup_key
from arshin_generator.storage import Storage
from arshin_generator.ui.export_history import ExportDetailsPage, HistoryPage
from arshin_generator.ui import export_history
from arshin_generator.ui.common import export_time
from arshin_generator.ui.dialogs import XmlPage
from arshin_generator.ui.style import apply_theme
from arshin_generator.validation import RULES
from tests import test_workspaces
from tests.other_reader import OtherReader, write_other_book
from tests.test_public_registry import registry_http
from tests.qt_environment import application
from tests.test_workflow import fixture


OLD_DDL = """
create table if not exists settings (key text primary key, value text not null);
create table if not exists exports (
    id text primary key, created text not null, directory text not null,
    files text not null, schema_hash text not null, rules text not null,
    excluded text not null, confirmer text not null, status text not null
);
create table if not exists export_items (
    export_id text not null references exports(id), identity text not null,
    record_hash text not null, data text not null, primary key(export_id, identity)
);
create index if not exists ix_export_identity on export_items(identity);
create table if not exists audit (
    id integer primary key, created text not null, event text not null, data text not null
);
"""


def item_data(serial, *, type_number="34039-07", day="2026-01-15", protocol="Протокол 77",
              position=0, source=None, modification="ТСП-0193-01", reader="rtd", reader_name="ТСП/ТСМ",
              outcome="pass", file="П-77.xml"):
    return {
        "protocol": protocol, "reader": reader, "reader_name": reader_name,
        "file": file, "position": position, "source": source,
        "digest": "book-digest",
        "serial": {"serial": serial, "raw": serial.lower()},
        "fields": {
            "type_number": {"value": type_number, "source": "Таблицы!A7"},
            "modification": {"value": modification, "source": "Таблицы!A27"},
            "verification_date": {"value": day, "source": "Таблицы!B8"},
            "outcome": {"value": outcome, "source": "Данные!I2"},
        },
    }


class StorageHistoryTests(unittest.TestCase):
    def setUp(self):
        folder = TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.root = Path(folder.name)
        self.storage = Storage(self.root / "ui.sqlite3")

    def record(self, batch, items, *, mode="all", excluded=None, files=None, directory=None):
        files = files or [f"{batch}-{index}.xml" for index in range(1, len(items) + 1)]
        self.storage.record_export(batch, directory or self.root, files, "schema-hash", RULES,
                                   excluded or [], "Тест", items, mode=mode)
        return files

    def entry(self, serial, **kwargs):
        type_number = kwargs.pop("type_number", "34039-07")
        day = kwargs.pop("day", "2026-01-15")
        data = item_data(serial, type_number=type_number, day=day, **kwargs)
        return ((type_number, serial.upper(), day), f"hash-{serial}", data)

    def test_legacy_database_gains_columns_and_keeps_old_rows(self):
        path = self.root / "old.sqlite3"
        with closing(sqlite3.connect(path)) as db, db:
            db.executescript(OLD_DDL)
            db.execute("""insert into exports (id,created,directory,files,schema_hash,rules,excluded,confirmer,status)
                          values (?,?,?,?,?,?,?,?,?)""",
                       ("old-all", "2026-11-20T10:00:00+05:00", str(self.root),
                        json.dumps(["old.xml"]), "schema-hash", "2.6.0", "[]", "Тест", "Сформирован"))
            db.execute("""insert into exports (id,created,directory,files,schema_hash,rules,excluded,confirmer,status)
                          values (?,?,?,?,?,?,?,?,?)""",
                       ("old-part", "2026-11-21T10:00:00+05:00", str(self.root),
                        json.dumps(["part.xml"]), "schema-hash", "2.6.0",
                        json.dumps([{"protocol": "П-78", "source": "нет", "reason": "не готов"}]), "Тест",
                        "Сформирован"))
            for batch, serial in (("old-all", "001B6"), ("old-part", "002B6")):
                identity = ["34039-07", serial, "2026-01-15"]
                db.execute("insert into export_items values (?,?,?,?)",
                           (batch, json.dumps(identity), "old-hash",
                            json.dumps(item_data(serial, source="missing.xlsx"))))
        storage = Storage(path)
        with storage.session() as db:
            columns = {row["name"] for row in db.execute("pragma table_info(exports)")}
        self.assertIn("mode", columns)
        self.assertIn("file_hashes", columns)
        rows, more = storage.export_page()
        self.assertEqual([row["id"] for row in rows], ["old-part", "old-all"])
        self.assertFalse(more)
        # Старые строки читаются; режим восстанавливается по признакам прошлых версий.
        self.assertEqual(storage.export_details("old-all")["export_mode"], "")
        self.assertEqual(storage.export_details("old-part")["export_mode"], "ready_only")
        self.assertEqual(storage.export_details("old-all")["file_hashes"], "{}")
        self.assertEqual(storage.export_details("old-all")["status"], "Сформирован")
        self.assertEqual(storage.export_instruments("old-all")[0]["serial"], "001B6")
        # Новая запись после миграции работает и сохраняет режим.
        storage.record_export("new", self.root, ["new.xml"], "schema-hash", RULES, [], "Тест",
                              [self.entry("003B6")], mode="all")
        rows, _ = storage.export_page(mode="all")
        self.assertEqual([row["id"] for row in rows], ["new"])

    def test_export_matches_uses_identity_only_and_compares_record_hash(self):
        first = self.entry("001B6")
        self.record("first", [first])
        later = self.entry("001B6")
        self.record("second", [later])
        identity = ("34039-07", "001B6", "2026-01-15")
        found = self.storage.export_matches([(identity, first[1])], rules=RULES, schema_hash="schema-hash")
        self.assertEqual(set(found), {(identity, first[1])})
        self.assertIs(found[(identity, first[1])][1], True)
        # Совпадение записи XML требует тот же хеш записи, версию правил и схему.
        unknown = self.storage.export_matches([(identity, "другой хеш")], rules=RULES, schema_hash="schema-hash")
        self.assertIs(unknown[(identity, "другой хеш")][1], False)
        other_rules = self.storage.export_matches([(identity, first[1])], rules="2.5.0", schema_hash="schema-hash")
        self.assertIs(other_rules[(identity, first[1])][1], False)
        other_schema = self.storage.export_matches([(identity, first[1])], rules=RULES, schema_hash="другая схема")
        self.assertIs(other_schema[(identity, first[1])][1], False)

    def test_export_matches_ignores_different_type_serial_or_date(self):
        self.record("first", [self.entry("001B6")])
        identity = ("34039-07", "001B6", "2026-01-15")
        for variation in (("34039-08", "001B6", "2026-01-15"), ("34039-07", "001b6x", "2026-01-15"),
                          ("34039-07", "001B6", "2026-01-16")):
            with self.subTest(variation=variation):
                self.assertEqual(self.storage.export_matches([(variation, "hash")], rules=RULES,
                                                             schema_hash="schema-hash"), {})
        # Регистр заводского номера нормализуется моделью до сравнения.
        self.assertIn((identity, "hash"), self.storage.export_matches([(identity, "hash")], rules=RULES,
                                                                      schema_hash="schema-hash"))

    def test_export_matches_supports_duplicated_identities_in_one_export(self):
        duplicate = self.entry("001B6")
        self.record("batch", [duplicate, duplicate])
        identity = ("34039-07", "001B6", "2026-01-15")
        with self.storage.session() as db:
            stored = [row[0] for row in db.execute("select identity from export_items order by identity")]
        self.assertCountEqual(stored, [json.dumps(list(identity)), json.dumps([*identity, 2])])
        self.assertEqual(self.storage.seen([identity]), {identity})
        found = self.storage.export_matches([(identity, duplicate[1])], rules=RULES, schema_hash="schema-hash")
        self.assertIn((identity, duplicate[1]), found)

    def test_export_page_search_filters_and_pagination(self):
        rows = [self.entry("001B6", protocol="Протокол 77", source=str(self.root / "книга 77.xlsx")),
                self.entry("002B6", protocol="Протокол 78", type_number="34039-08", day="2026-01-16",
                           source=str(self.root / "книга 78.xlsx")),
                self.entry("003B6", protocol="Протокол 79", modification="ТСМ-0193-01")]
        for index, row in enumerate(rows):
            self.record(f"batch-{index}", [row])
        for batch, day in (("batch-1", "2026-01-10T09:00:00+05:00"), ("batch-2", "2026-01-12T09:00:00+05:00")):
            with self.storage.session() as db:
                db.execute("update exports set created=? where id=?", (day, batch))
        self.storage.change_status("batch-1", "Загружен", "заявка 1", "Тест")
        queries = {
            "001B6": ["batch-0"], "002b6": ["batch-1"], "Протокол 78": ["batch-1"],
            "34039-08": ["batch-1"], "ТСМ-0193-01": ["batch-2"], "книга 77": ["batch-0"],
            "batch-0-1.xml": ["batch-0"], "batch-2": ["batch-2"], "ничего": [],
        }
        for term, expected in queries.items():
            with self.subTest(term=term):
                found, _ = self.storage.export_page(query=term)
                self.assertEqual([row["id"] for row in found], expected)
        self.assertEqual([row["id"] for row in self.storage.export_page(status="Загружен")[0]], ["batch-1"])
        self.assertEqual([row["id"] for row in self.storage.export_page(mode="all")[0]],
                         ["batch-0", "batch-2", "batch-1"])
        window, _ = self.storage.export_page(first_day=date(2026, 1, 11), end_day=date(2026, 1, 13))
        self.assertEqual([row["id"] for row in window], ["batch-2"])
        page, more = self.storage.export_page(limit=2)
        self.assertEqual([row["id"] for row in page], ["batch-0", "batch-2"])
        self.assertTrue(more)
        page, more = self.storage.export_page(offset=2, limit=2)
        self.assertEqual([row["id"] for row in page], ["batch-1"])
        self.assertFalse(more)

    def test_details_read_snapshots_without_source_files(self):
        equipment = [{"name": "Термометр ПТСВ-1-2", "description": "г/р № 32777-06", "category": "mieta",
                      "type_number": "32777-06", "serial": "3342", "identifier": "32777.06.2Р.01504903",
                      "valid_from": "2026-04-14", "valid_until": "2027-04-13"}]
        first = list(self.entry("001B6", protocol="Протокол 77"))
        first[2] = {**first[2], "equipment": equipment}
        second = list(self.entry("002B6", protocol="Протокол 78"))
        second[2] = {**second[2], "equipment": equipment}
        self.record("batch", [first, second],
                    excluded=[{"protocol": "Протокол 79", "source": "нет книги", "reason": "нет владельца",
                               "instruments": 3}], mode="ready_only")
        details = self.storage.export_details("batch")
        self.assertEqual(details["export_mode"], "ready_only")
        self.assertEqual(details["status"], "Сформирован")
        instruments = self.storage.export_instruments("batch")
        self.assertEqual([row["serial"] for row in instruments], ["001B6", "002B6"])
        self.assertEqual([row["protocol"] for row in instruments], ["Протокол 77", "Протокол 78"])
        self.assertEqual(instruments[0]["type_number"], "34039-07")
        self.assertEqual(instruments[0]["day"], "2026-01-15")
        self.assertEqual(instruments[0]["outcome"], "pass")
        saved = self.storage.export_instrument("batch", instruments[1]["identity"])
        self.assertEqual(saved["serial"]["serial"], "002B6")
        self.assertEqual(saved["equipment"][0]["serial"], "3342")
        context = self.storage.export_context("batch")
        self.assertEqual(set(context.values()), {"Протокол 77", "Протокол 78"})
        # Повреждённая строка JSON не должна ломать чтение страницы.
        with self.storage.session() as db:
            db.execute("insert into export_items values ('batch', 'damaged', '', 'не JSON')")
        rows, _ = self.storage.export_page(query="batch")
        self.assertEqual([row["id"] for row in rows], ["batch"])
        by_identity = {row["identity"]: row for row in self.storage.export_instruments("batch")}
        self.assertIsNone(by_identity["damaged"]["serial"])

    def test_history_survives_restart_without_source_files(self):
        missing = self.root / "несуществующая папка"
        self.record("batch", [self.entry("001B6", source=str(missing / "книга.xlsx"))], directory=missing)
        reopened = Storage(self.storage.path)
        self.assertEqual([row["id"] for row in reopened.export_page()[0]], ["batch"])
        self.assertEqual(reopened.export_instruments("batch")[0]["serial"], "001B6")
        self.assertEqual(reopened.export_details("batch")["directory"], str(missing))

    def test_batched_identity_lookup_stays_bounded(self):
        items = [self.entry(f"{index:04d}B6", type_number="34039-07" if index % 2 else "34039-08")
                 for index in range(1, 801)]
        self.record("first", items)
        self.record("second", items)
        records = [(identity, digest) for identity, digest, _ in items]
        started = perf_counter()
        found = self.storage.export_matches(records, rules=RULES, schema_hash="schema-hash")
        elapsed = perf_counter() - started
        self.assertEqual(len(found), 800)
        self.assertLess(elapsed, 30)


class RepeatPlanTests(unittest.TestCase):
    def setUp(self):
        folder = TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.root = Path(folder.name)
        self.storage = Storage(self.root / "ui.sqlite3")

    def result(self, serial, *, type_number="34039-07", day="2026-01-15", number="П-1", protocol=None):
        protocol = protocol or Protocol(self.root / f"{number}.xlsx", "digest", reader="rtd", number=number,
                                        reader_name="ТСП/ТСМ")
        instrument = Instrument(serial, serial, "Данные!A1", outcome="pass")
        fields = {"type_number": Datum(type_number, "Таблицы!A7"),
                  "verification_date": Datum(day, "Таблицы!B8")}
        return Result(protocol, instrument, fields)

    def plan(self, results):
        protocols = []
        for result in results:
            if all(result.protocol is not known for known in protocols):
                protocols.append(result.protocol)
        protocols = tuple(protocols)
        sources = tuple(ExportSource(protocol.path, protocol.source_stamp, protocol.digest)
                        for protocol in protocols)
        return ExportPlan("workspace", protocols, sources, tuple(results), (), (), frozenset(), False)

    def packets(self, results):
        return [(b"payload", [(result, ("подпись", result.instrument.serial)) for result in results])]

    def record_results(self, batch, results):
        items = [(result.identity, record_digest(("подпись", result.instrument.serial)),
                  {"protocol": result.protocol.number, "reader": result.protocol.reader,
                   "reader_name": result.protocol.reader_name, "file": f"{batch}.xml", "position": 0,
                   "source": str(result.protocol.path),
                   "serial": {"serial": result.instrument.serial, "raw": result.instrument.serial},
                   "fields": {"type_number": {"value": result.value("type_number")},
                              "verification_date": {"value": result.value("verification_date")}}})
                 for result in results]
        self.storage.record_export(batch, self.root, [f"{batch}.xml"], "schema-hash", RULES, [], "Тест", items)

    def test_previous_exports_full_partial_and_no_false_positives(self):
        exported = self.result("001B6")
        self.record_results("first", [exported])
        plan = self.plan([exported])
        [match] = plan.previous_exports(self.packets([exported]), self.storage, "schema-hash")
        self.assertEqual((match.protocol, match.matched, match.total, match.identical),
                         ("П-1", 1, 1, 1))
        self.assertTrue(match.latest)
        self.assertEqual(match.source, self.root / "П-1.xlsx")

        other = self.result("002B6", number="П-1", protocol=exported.protocol)
        plan = self.plan([exported, other])
        [match] = plan.previous_exports(self.packets([exported, other]), self.storage, "schema-hash")
        self.assertEqual((match.protocol, match.matched, match.total, match.identical), ("П-1", 1, 2, 1))

        for result in (self.result("001B6", type_number="34039-08"),
                       self.result("001B7"),
                       self.result("001B6", day="2026-01-16")):
            with self.subTest(identity=result.identity):
                self.assertEqual(self.plan([result]).previous_exports(self.packets([result]), self.storage,
                                                                      "schema-hash"), [])

    def test_previous_exports_reports_identical_only_for_same_record(self):
        exported = self.result("001B6")
        self.record_results("first", [exported])
        packets = [(b"payload", [(exported, ("другая подпись", exported.instrument.serial))])]
        [match] = self.plan([exported]).previous_exports(packets, self.storage, "schema-hash")
        self.assertEqual((match.matched, match.identical), (1, 0))

    def test_previous_exports_queries_only_the_local_database(self):
        storage = Mock()
        storage.export_matches.return_value = {}
        exported = self.result("001B6")
        plan = self.plan([exported])
        self.assertEqual(plan.previous_exports(self.packets([exported]), storage, "schema-hash"), [])
        storage.export_matches.assert_called_once()
        records, = storage.export_matches.call_args.args
        self.assertEqual([identity for identity, _ in records],
                         [("34039-07", "001B6", "2026-01-15")])
        self.assertEqual(storage.export_matches.call_args.kwargs,
                         {"rules": RULES, "schema_hash": "schema-hash"})

    def test_approval_key_changes_with_plan_and_payload(self):
        exported = self.result("001B6")
        plan = self.plan([exported])
        packets = self.packets([exported])
        key = plan.approval_key(packets)
        self.assertEqual(plan.approval_key(self.packets([exported])), key)
        modified = [(b"payload!", packets[0][1])]
        self.assertNotEqual(plan.approval_key(modified), key)
        partial = ExportPlan("workspace", plan.protocols, plan.sources, plan.results, plan.excluded,
                             plan.request_keys, plan.type_numbers, True)
        self.assertNotEqual(partial.approval_key(packets), key)


class HistoryPageTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")
        cls.app = application()
        apply_theme(cls.app)

    def setUp(self):
        folder = TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.root = Path(folder.name)
        self.storage = Storage(self.root / "ui.sqlite3")
        self.parent = QDialog()
        self.addCleanup(self.parent.deleteLater)

    def dialog(self):
        dialog = HistoryPage(self.parent, self.storage, Schema())
        dialog.timer.setInterval(10)
        self.addCleanup(dialog.shutdown)
        return dialog

    def wait_history(self, dialog):
        for _ in range(400):
            self.app.processEvents()
            QTest.qWait(5)
            if dialog.task is not None:
                loop = QEventLoop()
                dialog.task.finished.connect(loop.quit)
                QTimer.singleShot(5000, loop.quit)
                loop.exec()
            if dialog.task is None and not dialog.timer.isActive():
                self.app.processEvents()
                return
        self.fail("Не удалось дождаться загрузки истории")

    def seed_export(self, batch, *, serial, day, created, status="Сформирован", mode="all",
                    excluded=None, folder=None, files=None, item=None):
        day = day.isoformat() if isinstance(day, date) else day
        folder = folder or self.root
        data = item or item_data(serial, day=day, protocol=f"Протокол {batch}", file=f"{batch}.xml",
                                 source=str(folder / f"{batch}.xlsx"))
        items = [((data["fields"]["type_number"]["value"], serial.upper(), day), f"hash-{serial}", data)]
        self.storage.record_export(batch, folder, files or [f"{batch}.xml"], "schema-hash", RULES,
                                   excluded or [], "Тест", items, mode=mode)
        with self.storage.session() as db:
            db.execute("update exports set created=? where id=?", (created, batch))
        if status != "Сформирован":
            self.storage.change_status(batch, status, "заявка", "Тест")

    def test_search_filters_details_and_pagination(self):
        days = (date(2026, 1, 1), date(2026, 1, 5), date(2026, 1, 9), date(2026, 1, 10), date(2026, 1, 12))
        seeds = [
            ("a", "001B6", days[0], "Загружен", "all"),
            ("b", "002B6", days[1], "Загружен", "ready_only"),
            ("c", "003B6", days[2], "Опубликован", "all"),
            ("d", "004B6", days[3], "Сформирован", "ready_only"),
            ("e", "005B6", days[4], "Сформирован", ""),
        ]
        for batch, serial, day, status, mode in seeds:
            self.seed_export(batch, serial=serial, day=day, created=f"2026-01-{day.day:02d}T09:00:00+05:00",
                             status=status, mode=mode)
        with patch.object(export_history, "PAGE_SIZE", 2):
            dialog = self.dialog()
            self.wait_history(dialog)
            # Ручное управление статусами удалено: колонки и фильтра «Статус» нет.
            self.assertEqual(dialog.model.headers,
                             ("Дата и время", "Протоколов", "Приборов", "XML", "Режим", "Папка сохранения"))
            self.assertFalse(hasattr(dialog, "status_filter"))
            self.assertFalse(hasattr(dialog, "status_btn"))
            self.assertEqual([row[0]["id"] for row in dialog.model.rows], ["e", "d"])
            self.assertTrue(dialog.page_notice.isHidden())
            dialog.table.setFixedHeight(65)
            self.parent.show()
            dialog.show()
            self.app.processEvents()
            bar = dialog.table.verticalScrollBar()
            for expected in (["e", "d", "c", "b"], ["e", "d", "c", "b", "a"]):
                bar.setValue(bar.maximum())
                pos = bar.value()
                self.wait_history(dialog)
                self.assertEqual([row[0]["id"] for row in dialog.model.rows], expected)
                self.assertEqual(dialog.table.currentIndex().row(), 0)
                self.assertEqual(bar.value(), pos)
            self.assertFalse(dialog.has_more)

            dialog.search.setText("004B6")
            self.wait_history(dialog)
            self.assertEqual([row[0]["id"] for row in dialog.model.rows], ["d"])
            dialog.search.setText("")
            self.wait_history(dialog)

            dialog.mode_filter.setCurrentIndex(dialog.mode_filter.findData("ready_only"))
            self.wait_history(dialog)
            self.assertEqual([row[0]["id"] for row in dialog.model.rows], ["d", "b"])
            dialog.mode_filter.setCurrentIndex(dialog.mode_filter.findData(""))
            self.wait_history(dialog)
            self.assertEqual([row[0]["id"] for row in dialog.model.rows], ["e"])
            dialog.reset_filters()
            self.wait_history(dialog)

            dialog.period_filter.setCurrentIndex(dialog.period_filter.findData("range"))
            self.assertFalse(dialog.date_range.isHidden())
            dialog.first_day.setDate(QDate(2026, 1, 4))
            dialog.last_day.setDate(QDate(2026, 1, 11))
            self.wait_history(dialog)
            self.assertEqual([row[0]["id"] for row in dialog.model.rows], ["d", "c"])
            dialog.period_filter.setCurrentIndex(dialog.period_filter.findData("today"))
            self.assertTrue(dialog.date_range.isHidden())

            # Отдельное сообщение для пустого результата фильтров и для пустой истории.
            dialog.search.setText("нет такого прибора")
            self.wait_history(dialog)
            self.assertEqual(dialog.page_notice.text(), "По заданным условиям ничего не найдено. Измените поиск или фильтры.")

    def test_empty_history_uses_dedicated_message(self):
        dialog = self.dialog()
        self.wait_history(dialog)
        self.assertEqual(dialog.model.rows, [])
        self.assertEqual(dialog.page_notice.text(),
                         "История пуста. После формирования XML здесь появятся записи о выгрузках.")

    def test_history_columns_match_values_alignments_and_tooltips(self):
        folder = self.root / "экспорт"
        folder.mkdir()
        self.seed_export("batch", serial="001B6", day="2026-01-15",
                         created="2026-01-15T09:00:00+05:00", folder=folder)
        dialog = self.dialog()
        self.wait_history(dialog)
        model = dialog.model
        self.assertEqual(model.headers,
                         ("Дата и время", "Протоколов", "Приборов", "XML", "Режим", "Папка сохранения"))
        [(record, values)] = model.rows
        self.assertEqual(values[0], export_time(record["created"]))
        self.assertEqual(values[1], 1)
        self.assertEqual(values[2], 1)
        self.assertEqual(values[3], 1)
        self.assertEqual(values[4], "Все протоколы")
        self.assertEqual(values[5], str(folder))
        centered = Qt.AlignmentFlag.AlignCenter
        left = Qt.AlignmentFlag.AlignLeft | Qt.AlignmentFlag.AlignVCenter
        for column in range(5):
            expected = centered | Qt.AlignmentFlag.AlignVCenter
            self.assertEqual(model.index(0, column).data(Qt.ItemDataRole.TextAlignmentRole), expected)
            self.assertEqual(model.headerData(column, Qt.Orientation.Horizontal,
                                              Qt.ItemDataRole.TextAlignmentRole), expected)
        self.assertEqual(model.index(0, 5).data(Qt.ItemDataRole.TextAlignmentRole), left)
        self.assertEqual(model.headerData(5, Qt.Orientation.Horizontal, Qt.ItemDataRole.TextAlignmentRole), left)
        self.assertEqual(model.index(0, 5).data(Qt.ItemDataRole.ToolTipRole), str(folder))

    def test_history_details_open_by_double_click_and_enter(self):
        self.seed_export("batch", serial="001B6", day="2026-01-15",
                         created="2026-01-15T09:00:00+05:00")
        dialog = self.dialog()
        self.wait_history(dialog)
        opened = []
        dialog.open_page.connect(opened.append)

        dialog.table.doubleClicked.emit(dialog.model.index(0, 0))
        self.assertEqual(len(opened), 1)
        self.assertIsInstance(opened[0], ExportDetailsPage)
        opened[0].close()
        opened.clear()

        dialog.show()
        self.app.processEvents()
        shortcut = next(shortcut for shortcut in dialog.table.findChildren(QShortcut)
                        if shortcut.key() == QKeySequence(Qt.Key.Key_Return))
        shortcut.activated.emit()
        self.assertEqual(len(opened), 1)
        self.assertIsInstance(opened[0], ExportDetailsPage)
        opened[0].close()

    def test_new_exports_appear_during_pagination_without_duplicates(self):
        for batch, serial, day in (("a", "001B6", 3), ("b", "002B6", 2), ("c", "003B6", 1)):
            self.seed_export(batch, serial=serial, day=f"2026-01-0{day}",
                             created=f"2026-01-0{day}T09:00:00+05:00")
        with patch.object(export_history, "PAGE_SIZE", 2):
            dialog = self.dialog()
            self.wait_history(dialog)
            self.assertEqual([row[0]["id"] for row in dialog.model.rows], ["a", "b"])
            self.assertTrue(dialog.has_more)

            self.seed_export("d", serial="004B6", day="2026-01-04",
                             created="2026-01-04T09:00:00+05:00")
            dialog.refresh()
            self.wait_history(dialog)
            self.assertEqual([row[0]["id"] for row in dialog.model.rows], ["d", "a", "b"])
            self.assertEqual(len(dialog.model.rows), 3)
            self.assertTrue(dialog.has_more)

            dialog.table.setFixedHeight(65)
            self.parent.show()
            dialog.show()
            self.app.processEvents()
            bar = dialog.table.verticalScrollBar()
            bar.setValue(bar.maximum())
            position = bar.value()
            self.wait_history(dialog)
            self.assertEqual([row[0]["id"] for row in dialog.model.rows], ["d", "a", "b", "c"])
            self.assertFalse(dialog.has_more)
            current = dialog.model.rows[dialog.table.currentIndex().row()][0]
            self.assertEqual(current["id"], "a")
            self.assertEqual(bar.value(), position)

    def test_details_show_included_excluded_and_instrument_snapshot(self):
        folder = self.root / "экспорт"
        folder.mkdir()
        equipment = [{"name": "Термометр ПТСВ-1-2", "description": "г/р № 32777-06", "category": "mieta",
                      "type_number": "32777-06", "serial": "3342", "identifier": "32777.06.2Р.01504903",
                      "valid_from": "2026-04-14", "valid_until": "2027-04-13"}]
        data = item_data("001B6", protocol="Протокол 77", source=str(folder / "книга 77.xlsx"))
        data["equipment"] = equipment
        data["reader"] = "test-other"
        data["reader_name"] = "Другой тип"
        items = [(("34039-07", "001B6", "2026-01-15"), "hash", data)]
        self.storage.record_export("batch", folder, ["П-77.xml"], "schema-hash", RULES,
                                   [{"protocol": "Протокол 78", "source": str(folder / "книга 78.xlsx"),
                                     "reason": "нет владельца", "instruments": 3}],
                                   "Тест", items, mode="ready_only")
        rows, _ = self.storage.export_page()
        details = ExportDetailsPage(self.parent, self.storage, rows[0])
        package = details.package.toPlainText()
        self.assertIn("Пакет batch", package)
        self.assertIn("Только готовые", package)
        self.assertIn("Включённые протоколы", package)
        self.assertIn("Протокол 77", package)
        self.assertIn("Другой тип", package)
        self.assertIn("Исключённые протоколы", package)
        self.assertIn("Протокол 78", package)
        self.assertIn("нет владельца", package)
        self.assertIn("Количество приборов: 3", package)
        self.assertEqual([row[1][0] for row in details.instruments.model().rows], ["Протокол 77"])
        details.instruments.selectRow(0)
        self.app.processEvents()
        root = details.snapshot.invisibleRootItem()
        stack = [root]
        texts = []
        while stack:
            item = stack.pop()
            texts.append(item.text(0))
            texts.append(item.text(1))
            stack.extend(item.child(i) for i in range(item.childCount()))
        joined = "\n".join(texts)
        self.assertIn("Заводской номер", joined)
        self.assertIn("001B6", joined)
        self.assertIn("Средства поверки", joined)
        self.assertIn("Термометр ПТСВ-1-2", joined)
        self.assertIn("3342", joined)
        details.close()

    def test_history_readable_without_source_files_and_actions_disabled(self):
        missing = self.root / "недоступная папка"
        self.seed_export("batch", serial="001B6", day="2026-01-15",
                         created="2026-01-10T09:00:00+05:00", folder=missing)
        dialog = self.dialog()
        self.wait_history(dialog)
        self.assertEqual(len(dialog.model.rows), 1)
        self.assertTrue(dialog.folder_btn.isEnabled())
        self.assertTrue(dialog.xml_btn.isEnabled())
        self.assertTrue(dialog.table.currentIndex().isValid())
        labels = [button.text() for button in dialog.findChildren(QPushButton)]
        self.assertNotIn("Подтвердить статус в кабинете", labels)
        details = ExportDetailsPage(dialog, self.storage, dialog.model.rows[0][0])
        self.assertIn("Папка сохранения: " + str(missing), details.package.toPlainText())
        self.assertNotIn("Статус:", details.package.toPlainText())
        details.close()
        with patch("arshin_generator.ui.export_history.message") as prompt:
            dialog.folder_btn.click()
            prompt.assert_called_once()
            self.assertIn("недоступна", prompt.call_args.args[2])

    def test_open_xml_and_folder_only_by_explicit_action(self):
        folder = self.root / "экспорт"
        folder.mkdir()
        payload = (b"<?xml version='1.0' encoding='UTF-8'?>\n"
                   b"<gost:application xmlns:gost=\"urn://fgis-arshin.gost.ru/module-verifications/import/2020-06-19\">"
                   b"<gost:result><gost:miInfo><gost:singleMI>"
                   b"<gost:mitypeNumber>34039-07</gost:mitypeNumber>"
                   b"<gost:manufactureNum>001B6</gost:manufactureNum></gost:singleMI></gost:miInfo>"
                   b"<gost:vrfDate>2026-01-15</gost:vrfDate></gost:result></gost:application>\n")
        (folder / "П-77.xml").write_bytes(payload)
        data = item_data("001B6", protocol="Протокол 77", source=str(folder / "книга 77.xlsx"))
        items = [(("34039-07", "001B6", "2026-01-15"), "hash", data)]
        self.storage.record_export("batch", folder, ["П-77.xml"], "schema-hash", RULES, [], "Тест", items,
                                   mode="all", file_hashes={"П-77.xml": sha256(payload).hexdigest()})
        dialog = self.dialog()
        self.wait_history(dialog)
        self.assertTrue(dialog.xml_btn.isEnabled())
        self.assertTrue(dialog.folder_btn.isEnabled())

        opened = []

        dialog.open_page.connect(opened.append)
        dialog.xml_btn.click()
        [viewer] = opened
        self.assertEqual(viewer.provenance.text(), "Контрольная сумма совпадает с сохранённой при выгрузке.")
        self.assertEqual(viewer.model.rowCount(), 1)
        viewer.card()
        texts = [viewer.tree.topLevelItem(0).text(0)] if viewer.tree.topLevelItemCount() else []
        self.assertEqual(texts, ["Исходный протокол"])
        viewer.close()

        # Изменённый файл помечается как отличающийся от сохранённой выгрузки.
        (folder / "П-77.xml").write_bytes(payload + b"changed")
        opened.clear()
        dialog.xml_btn.click()
        self.assertEqual(opened[0].provenance.text(),
                         "Файл отличается от сохранённого при этой выгрузке. Открыта текущая версия файла.")
        opened[0].close()

        # Папка открывается только по кнопке.
        with patch.object(QDesktopServices, "openUrl", return_value=True) as launch:
            dialog.folder_btn.click()
            self.assertEqual(launch.call_args.args[0], QUrl.fromLocalFile(str(folder)))
        dialog.close()

    def test_legacy_row_without_file_hashes_opens_xml_with_notice(self):
        folder = self.root / "старый экспорт"
        folder.mkdir()
        (folder / "old.xml").write_bytes(b"<?xml version='1.0'?><application/>")
        data = item_data("001B6", file="old.xml", source=str(folder / "старая книга.xlsx"))
        items = [(("34039-07", "001B6", "2026-01-15"), "hash", data)]
        self.storage.record_export("legacy", folder, ["old.xml"], "schema-hash", RULES, [], "Тест", items,
                                   mode="", file_hashes={})
        dialog = self.dialog()
        self.wait_history(dialog)
        opened = []
        dialog.open_page.connect(opened.append)
        dialog.xml_btn.click()
        self.assertEqual(opened[0].provenance.text(),
                         "Открыт файл по сохранённому пути. Контрольная сумма этой выгрузки отсутствует.")
        opened[0].close()


class RepeatExportTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")
        test_workspaces.WorkspaceTests.setUpClass.__func__(cls)

    setUp = test_workspaces.WorkspaceTests.setUp
    window = test_workspaces.WorkspaceTests.window
    wait = test_workspaces.WorkspaceTests.wait
    open_files = test_workspaces.WorkspaceTests.open_files

    def book(self, number, serial, **kwargs):
        return fixture(self.root / f"{number}.xlsx", number, serial, sticker="", **kwargs)

    def test_first_export_no_warning_then_cancel_and_confirm(self):
        with registry_http() as server:
            main = self.window(server.opener)
            protocol = self.book("ТЕСТ-1", "001B6")
            self.open_files(main, protocol.path)
            first = self.root / "first.xml"
            with patch.object(main, "choose_xml_path", return_value=first), \
                    patch("arshin_generator.ui.main.confirm_repeat_export") as confirm:
                main.export_btn.click()
                self.wait(main)
                confirm.assert_not_called()
            self.assertTrue(first.is_file())
            self.assertEqual(len(main.storage.history()), 1)

            before = server.calls.copy()
            second = self.root / "second.xml"
            with patch.object(main, "choose_xml_path", return_value=second), \
                    patch("arshin_generator.ui.main.confirm_repeat_export", return_value=False) as confirm:
                main.export_btn.click()
                self.wait(main)
                confirm.assert_called_once()
            self.assertFalse(second.exists())
            self.assertEqual(len(main.storage.history()), 1)
            self.assertIn("Выгрузка отменена", main.notice.text())
            self.assertEqual(server.calls, before)

            third = self.root / "third.xml"
            with patch.object(main, "choose_xml_path", return_value=third), \
                    patch("arshin_generator.ui.main.confirm_repeat_export", return_value=True) as confirm:
                main.export_btn.click()
                self.wait(main)
                [match] = confirm.call_args.args[1]
                self.assertEqual((match.protocol, match.matched, match.total, match.identical),
                                 ("ТЕСТ-1", 1, 1, 1))
            self.assertTrue(third.is_file())
            self.assertEqual(len(main.storage.history()), 2)
            self.assertEqual(server.calls, before)

    def test_partial_export_warns_only_for_its_own_protocols(self):
        with registry_http() as server:
            main = self.window(server.opener)
            first = self.book("ТЕСТ-А", "001B6")
            second = self.book("ТЕСТ-Б", "002B6")
            self.open_files(main, first.path, second.path)
            full = self.root / "full.xml"
            with patch.object(main, "choose_xml_path", return_value=full), \
                    patch("arshin_generator.ui.main.confirm_repeat_export") as confirm:
                main.export_btn.click()
                self.wait(main)
                confirm.assert_not_called()
            fixture(first.path, first.number, "001B6", owner="", sticker="")
            main.reload_protocols(full=True)
            self.wait(main)
            output = self.root / "partial.xml"
            with patch.object(main, "choose_xml_path", return_value=output), \
                    patch("arshin_generator.ui.main.confirm_export_plan", return_value=True), \
                    patch("arshin_generator.ui.main.confirm_repeat_export", return_value=True) as confirm:
                main.export_ready_action.trigger()
                self.wait(main)
                [match] = confirm.call_args.args[1]
                self.assertEqual((match.protocol, match.matched, match.total), ("ТЕСТ-Б", 1, 1))
            self.assertEqual(output.read_text(encoding="utf-8").count("<gost:result>"), 1)
            self.assertIn("002B6", output.read_text(encoding="utf-8"))

    def test_repeat_check_adds_no_extra_file_or_network_requests(self):
        with registry_http() as server:
            main = self.window(server.opener)
            protocol = self.book("ТЕСТ-1", "001B6")
            self.open_files(main, protocol.path)
            first = self.root / "first.xml"
            opens = []
            original_open = Path.open

            def counting(path, *args, **kwargs):
                if path.suffix.casefold() in (".xlsx", ".xlsm"):
                    opens.append(path)
                return original_open(path, *args, **kwargs)

            with patch.object(main, "choose_xml_path", return_value=first), \
                    patch("arshin_generator.ui.main.confirm_repeat_export") as confirm, \
                    patch.object(Path, "open", counting):
                main.export_btn.click()
                self.wait(main)
                confirm.assert_not_called()
            baseline = len(opens)
            self.assertGreater(baseline, 0)
            before = server.calls.copy()
            second = self.root / "second.xml"
            with patch.object(main, "choose_xml_path", return_value=second), \
                    patch("arshin_generator.ui.main.confirm_repeat_export", return_value=True), \
                    patch("arshin_generator.ui.main.read_protocol") as reader, \
                    patch.object(Path, "open", counting):
                main.export_btn.click()
                self.wait(main)
                reader.assert_not_called()
            self.assertEqual(len(opens), 2 * baseline)
            self.assertEqual(server.calls, before)
            self.assertEqual(len(main.storage.history()), 2)

    def test_cancelled_export_refreshes_statuses_after_cache_expiry_without_requests(self):
        with registry_http() as server:
            main = self.window(server.opener)
            protocol = self.book("ТЕСТ-1", "001B6")
            self.open_files(main, protocol.path)
            self.assertEqual(main.source_model.rows[0][1][-1], READY)
            first = self.root / "first.xml"
            with patch.object(main, "choose_xml_path", return_value=first):
                main.export_btn.click()
                self.wait(main)
            session = main.registry
            day = protocol.fields["verification_date"].value

            def expire_and_cancel(_, _matches):
                key = lookup_key(protocol.equipment[0], day)
                session.equipment[key] = session.clock() - 1, session.equipment[key][1]
                return False

            before = server.calls.copy()
            second = self.root / "second.xml"
            with patch.object(main, "choose_xml_path", return_value=second), \
                    patch("arshin_generator.ui.main.confirm_repeat_export", side_effect=expire_and_cancel):
                main.export_btn.click()
                self.wait(main)
            self.assertIn("Выгрузка отменена", main.notice.text())
            self.assertNotEqual(main.source_model.rows[0][1][-1], READY)
            self.assertEqual(server.calls, before)
            self.assertFalse(second.exists())

    def test_source_change_during_repeat_warning_aborts_safely(self):
        with registry_http() as server:
            main = self.window(server.opener)
            protocol = self.book("ТЕСТ-1", "001B6")
            self.open_files(main, protocol.path)
            first = self.root / "first.xml"
            with patch.object(main, "choose_xml_path", return_value=first):
                main.export_btn.click()
                self.wait(main)
            second = self.root / "second.xml"

            def change_and_confirm(_, _matches):
                with protocol.path.open("ab") as stream:
                    stream.write(b"modified")
                return True

            with patch.object(main, "choose_xml_path", return_value=second), \
                    patch("arshin_generator.ui.main.confirm_repeat_export", side_effect=change_and_confirm):
                main.export_btn.click()
                self.wait(main)
            self.assertFalse(second.exists())
            self.assertEqual(len(main.storage.history()), 1)
            self.assertIn(protocol.path, main.workspace.file_issues)
            self.assertIn("XML не сформирован", main.notice.text())

    def test_history_survives_restart_and_warns_again(self):
        with registry_http() as server:
            main = self.window(server.opener)
            protocol = self.book("ТЕСТ-1", "001B6")
            self.open_files(main, protocol.path)
            first = self.root / "first.xml"
            with patch.object(main, "choose_xml_path", return_value=first):
                main.export_btn.click()
                self.wait(main)
            main.close()
            before = server.calls.copy()
            reopened = self.window(server.opener)
            self.open_files(reopened, protocol.path)
            self.assertEqual(server.calls, before)
            second = self.root / "second.xml"
            with patch.object(reopened, "choose_xml_path", return_value=second), \
                    patch("arshin_generator.ui.main.confirm_repeat_export", return_value=True) as confirm:
                reopened.export_btn.click()
                self.wait(reopened)
                [match] = confirm.call_args.args[1]
                self.assertEqual((match.matched, match.total, match.identical), (1, 1, 1))
            self.assertEqual(len(self.storage.history()), 2)
            self.assertEqual(server.calls, before)
            reopened.close()

    def test_mixed_readers_keep_history_without_reader_in_registry(self):
        with registry_http() as server, patch.object(readers, "READERS", (*readers.READERS, OtherReader)):
            main = self.window(server.opener)
            rtd = self.book("ТСП", "008B6")
            other = self.root / "other.xlsx"
            write_other_book(other)
            self.open_files(main, rtd.path, other)
            output = self.root / "mixed.xml"
            with patch.object(main, "choose_xml_path", return_value=output), \
                    patch("arshin_generator.ui.main.confirm_repeat_export") as confirm:
                main.export_btn.click()
                self.wait(main)
                confirm.assert_not_called()
        [row] = self.storage.history()
        self.assertEqual(set(self.storage.export_context(row["id"]).values()), {rtd.number, "Протокол 45"})
        details = self.storage.export_instruments(row["id"])
        self.assertEqual({item["reader_name"] for item in details}, {"ТСП/ТСМ", "Другой тип"})
        parent = QDialog()
        dialog = ExportDetailsPage(parent, self.storage, self.storage.export_page()[0][0])
        self.assertIn("Другой тип", dialog.package.toPlainText())
        dialog.close()
        parent.deleteLater()

