from contextlib import closing
from dataclasses import replace
from datetime import date
from hashlib import sha256
import json
from pathlib import Path
import runpy
import sqlite3
from tempfile import TemporaryDirectory
from types import SimpleNamespace
import unittest
from unittest.mock import Mock, patch

from openpyxl import Workbook, load_workbook

from arshin_generator.arshin import (
    NS, PORTAL_BYTES, SCHEMA_HASH, TARGET_BYTES, RollbackError, Schema, export, format_packets, open_xml, signature,
    split_paths,
)
from arshin_generator.confirmations import YEAR_SCOPE, get_confirmation, individual_key, legacy_key, protocol_key, with_guards
from arshin_generator.dates import expiry_before_anniversary
from arshin_generator.domain import Datum, RegistryEntry
from arshin_generator.normalization import modification_candidate, metrologist, serial_list
from arshin_generator.public_registry import exact_records
from arshin_generator.readers import read_protocol, rtd
from arshin_generator.registry import EquipmentCandidate, EquipmentLookup, iso_date, lookup_key, resolve
from arshin_generator.storage import Storage
from arshin_generator.validation import INVALID_STICKER, check, empty_protocol_issues

ROOT = Path(__file__).resolve().parents[1]
MATERIALS = ROOT / "Файлы для задания"
TEMPLATE = MATERIALS / "TSP_TSM_Reference_Template.xltm"
JOURNAL = MATERIALS / "Journal_Reference.xlsm"
REFERENCE_SCHEMA = ROOT / "arshin_generator" / "schemas" / "import.2022-12-21.xsd"
SAMPLE_METHOD = "ГОСТ 8.461-2009 Термопреобразователи сопротивления из платины, меди и никеля. Методика поверки"
CONTROL_EQUIPMENT = (
    ("101", "10000-10", "СИ"), ("201", "90001.06.2Р.00000001", "Эталон"),
    ("201", "90001.06.2Р.00000002", "Эталон"), ("102", "10001-10", "СИ"),
    ("202", "90002.06.2Р.00000001", "Эталон"), ("203", "90003.06.2Р.00000001", "Эталон"),
    ("203", "90003.06.2Р.00000002", "Эталон"), ("103", "10002-10", "СИ"),
)


class NormalizationTests(unittest.TestCase):
    def test_ranges_and_lists(self):
        examples = {
            "№009W6–033W6": [f"{i:03d}W6" for i in range(9, 34)],
            "058-059M6": ["058M6", "059M6"],
            "900b6-927b6": [f"{i}b6" for i in range(900, 928)],
            "005-014": [f"{i:03d}" for i in range(5, 15)],
            "227-266A6 268-293A6": [f"{i}A6" for i in range(227, 294) if i != 267],
            "243,246-247A6": ["243", "246A6", "247A6"],
            "419R6, 422R6": ["419R6", "422R6"],
            "1548-3-1": ["1548-3-1"],
            "0010538": ["0010538"],
            "009b6-1, 010B6-2": ["009b6-1", "010B6-2"],
            "045M6": ["045M6"],
            "62-77E6, 79-81E6": [f"{i}E6" for i in range(62, 82) if i != 78],
        }
        for value, expected in examples.items():
            with self.subTest(value=value):
                self.assertEqual(serial_list(value), expected)

    def test_ambiguity_and_duplicates(self):
        for value in ("02511026-03311026", "900В6 + 900B6", "900B6, 900B6", "1Ж6", "001—07", "62-77E6, ..."):
            with self.subTest(value=value), self.assertRaises(ValueError):
                serial_list(value)
        self.assertEqual(serial_list("02511026-03311026", explicit=True), ["02511026-03311026"])
        self.assertEqual(serial_list("6c 8164047\n345A6", explicit=True), ["6c 8164047", "345A6"])
        for value in ("900В6", "001А6-2", "227-266А6", "6С 8164047"):
            with self.subTest(value=value), self.assertRaisesRegex(ValueError, "кириллицу"):
                serial_list(value, explicit=value.startswith("6С"))

    def test_profiles_preserve_unconfirmed_fragments(self):
        examples = {
            "ТСП-0193-01-Ex-30(3000)": "ТСП-0193-01-Ex",
            "ТСМ-0193-01-30(3000)": "ТСМ-0193-01",
            "TSP-0193-17М/РЭД-Ex-30(30/3000)": "ТСП-0193-17М-Ex",
            "ТСП-0193-17M/РЭД-Ex-30(30/3000)": "ТСП-0193-17M-Ex",
            "ТСП-0196-17РЭД-Ех-225(5000)": "ТСП-0196-17РЭД-Ех-225(5000)",
            "ТСП-0193/8AL/DS-Ex-110": "ТСП-0193/8AL/DS-Ex-110",
            "ТСП-1393-04AL/DS-100(40)": "ТСП-1393-04AL/DS-100(40)",
        }
        for value, expected in examples.items():
            with self.subTest(value=value):
                self.assertEqual(modification_candidate(value), expected)

    def test_metrologist(self):
        for value in ("Еремеева Анна Викторовна", "А.В. Еремеева", "Еремеева А. В."):
            self.assertEqual(metrologist(value), "Еремеева А.В.")
        self.assertEqual(metrologist("Иванова-Петрова Анна Ильинична"), "Иванова-Петрова А.И.")
        for value in ("Еремеева А.", "Еремеева Анна", "", "Еремеева А.В., Петров А.Б."):
            with self.assertRaises(ValueError):
                metrologist(value)


class MaterialTests(unittest.TestCase):
    def test_supplied_workbooks_are_read_only(self):
        with TemporaryDirectory() as directory:
            self.check_workbooks(Path(directory))

    def check_workbooks(self, root):
        sample_path = control_protocol(root / "Контрольный.xlsx")
        incomplete_path = control_protocol(root / "Незавершённый.xlsx", complete=False)
        before = {path: sha256(path.read_bytes()).hexdigest() for path in (sample_path, incomplete_path, TEMPLATE, JOURNAL)}
        sample = read_protocol(sample_path)
        self.assertEqual(sample.digest, before[sample_path])
        self.assertEqual(sample.reader, "rtd-v1")
        self.assertEqual(sample.declared, 25)
        self.assertEqual([r.serial for r in sample.instruments], [f"{i:03d}W6" for i in range(9, 34)])
        self.assertTrue(all(i.elements[0].complete and i.elements[0].status == "СООТВЕТСТВУЕТ"
                            for i in sample.instruments))
        self.assertEqual(sample.reader_name, "ТСП/ТСМ")
        self.assertEqual(sample.fields["modification"].value, "ТСМ-0193-01")
        self.assertCountEqual([(e.serial, e.registration or e.type_number) for e in sample.equipment],
                              [(serial, identifier) for serial, identifier, _ in CONTROL_EQUIPMENT[:7]])
        results = check([sample], {}, [])
        self.assertTrue(all(r.value("outcome") == "pass" for r in results))
        for key, value in {
            "modification": "ТСМ-0193-01", "sign_pass": True, "sign_mi": False,
            "valid_date": "2030-11-21",
            "owner": "Синтетический владелец", "metrologist": "Тестова А.В.", "verification_date": "2026-11-22",
            "temperature": "21,6 °C", "pressure": "99,83 кПа", "humidity": "30 %", "other": "220 В",
            "type_number": "56560-14", "method": SAMPLE_METHOD,
        }.items():
            with self.subTest(field=key):
                self.assertEqual([r.value(key) for r in results], [value] * 25)
        self.assertTrue(all(not r.value("sticker") for r in results))
        self.assertFalse(any("средство испытаний" in issue.casefold() for r in results for issue in r.issues))
        template = read_protocol(TEMPLATE)
        self.assertEqual(template.reader, "TSP_TSM_V2")
        self.assertEqual(template.instruments, [])
        self.assertEqual(len(template.equipment), 9)
        self.assertEqual(template.fields["equipment_list"].source, "Оборудование!F2:F301")
        self.assertEqual(template.fields["report_results"].source, "Отчёт!A335")
        self.assertEqual(template.fields["marking"].source, "Отчёт!A352")
        self.assertEqual(template.fields["aggregate"].source, "Таблицы!C19")
        self.assertTrue(template.issues)
        self.assertIn("ячейку B5", " ".join(empty_protocol_issues(template, {}, {})))
        incomplete = read_protocol(incomplete_path)
        self.assertEqual(len(incomplete.instruments), 25)
        self.assertEqual(sum(len(item.elements) for item in incomplete.instruments), 50)
        records = check([incomplete], {}, [], check_registry=False)
        self.assertTrue(all(result.incomplete_measurements for result in records))
        for cell in ("B1", "B5", "B6", "B7"):
            self.assertIn(f"ячейку {cell}", " ".join(records[0].blockers))
        self.assertTrue(read_protocol(JOURNAL).unsupported)
        self.assertEqual(before, {path: sha256(path.read_bytes()).hexdigest() for path in before})

    def test_schema_and_supplied_xml(self):
        schema = Schema()
        self.assertEqual(schema.hash, SCHEMA_HASH)
        self.assertEqual(schema.path.read_bytes(), (MATERIALS / "import.2020-06-19.xsd").read_bytes())
        # Самостоятельный образец с одним дефектом: средства поверки не перечислены.
        payload = f'''<gost:application xmlns:gost="{NS}"><gost:result>
            <gost:miInfo><gost:singleMI><gost:mitypeNumber>56560-14</gost:mitypeNumber>
            <gost:manufactureNum>001B6</gost:manufactureNum><gost:modification>ТСМ-0193-01</gost:modification>
            </gost:singleMI></gost:miInfo><gost:signCipher>ВЦЯ</gost:signCipher><gost:miOwner>Учебная лаборатория</gost:miOwner>
            <gost:vrfDate>2026-11-22</gost:vrfDate><gost:validDate>2030-11-21</gost:validDate>
            <gost:type>1</gost:type><gost:calibration>false</gost:calibration>
            <gost:applicable><gost:signPass>true</gost:signPass><gost:signMi>false</gost:signMi></gost:applicable>
            <gost:docTitle>Методика для испытаний</gost:docTitle><gost:metrologist>Тестова А.В.</gost:metrologist><gost:means/>
            <gost:conditions><gost:temperature>21 °C</gost:temperature><gost:pressure>100 кПа</gost:pressure>
            <gost:hymidity>30 %</gost:hymidity></gost:conditions></gost:result></gost:application>'''
        with TemporaryDirectory() as directory:
            path = Path(directory) / "Неполный.xml"
            path.write_text(payload, encoding="utf-8")
            _, messages, details = open_xml(path, schema)
        self.assertEqual(len(messages), 1)
        self.assertIn("наличие средств", messages[0])
        self.assertTrue(details)
        reference = Schema(REFERENCE_SCHEMA)
        self.assertEqual(reference.hash, "71843c9544546ce2a319f14f8fd645c6d18c080ad73007070815e2a33e2c5911")
        with self.assertRaisesRegex(ValueError, "19.06.2020"):
            format_packets([], reference)


def fixture(path, number, serial, *, dual=False, outcome="СООТВЕТСТВУЕТ", complete=True,
            count=1, print_limit=None, sticker="01234567890", owner="Синтетический владелец", interval=4,
            method="Методика для испытаний XML", day=date(2026, 1, 15), kind="первичной",
            temperature=21.3, model="ТСП-0193", execution="01", ex="", length=None, inconsistent=None,
            positive_report=None, serial_start=1, equipment_serial="001", customize=None):
    book = Workbook()
    t = book.active
    t.title = "Таблицы"
    r = book.create_sheet("Отчёт")
    d = book.create_sheet("Данные")
    e = book.create_sheet("Эталоны")
    o = book.create_sheet("Оборудование")
    book.create_sheet("Списки")
    fail = outcome == "НЕ СООТВЕТСТВУЕТ"
    positive = not fail if positive_report is None else positive_report
    conclusion = "годны" if positive else "не годны"
    cells = {
        "B1": kind, "D1": number, "A2": "Заводские номера", "B5": temperature, "B6": 99.3,
        "B7": 30, "B8": 220, "A10": f"г/р № 10000-10 Учебное средство № {equipment_serial}",
        "B19": f"№{serial}", "C19": f"{conclusion} к применению",
        "B20": sticker, "B21": "-", "B22": "V", "B23": "Тестова Анна Викторовна",
        "B24": day, "H26": "Схема соединения", "J26": "Кол-во",
        "A27": model, "B27": execution, "C27": ex, "D27": length,
        "L27": "56560-14", "H27": "2х4" if dual else "4",
        "J27": count, "K27": interval, "A34": "Серийный №",
    }
    for cell, value in cells.items():
        t[cell] = value
    r["A20"] = f"Протокол {number}"
    r["J24"] = owner
    r["A32"] = "Методика поверки:"
    r["A33"] = method
    r["A45"] = f"Заключение: СИ {conclusion} к применению."
    if fail and not positive:
        t["F20"] = "Отклонение за пределами допуска"
    r["A61"] = "ТСП-0193-01-100"
    e["G1"] = "Поверен до"
    o["E1"] = "Строка для протокола"
    o.append(["10000-10", "Учебное средство", equipment_serial, "г/р", t["A10"].value])
    for col, value in {1: "Блок", 2: "Прибор №", 3: "ЧЭ №", 7: "Номер с кодом", 9: "Статус ЧЭ"}.items():
        d.cell(1, col, value)
    if print_limit is not None:
        d["L1"] = print_limit
    names = [serial] if count == 1 else [f"{i:03d}B6" for i in range(serial_start, serial_start + count)]
    t["B19"] = "№" + ", ".join(names)
    per_device = 2 if dual else 1
    for instrument, name in enumerate(names):
        for part in range(1, per_device + 1):
            block = instrument * per_device + part
            for col, value in enumerate((block, instrument, part, name, "", name, name, name,
                                         outcome if part == per_device else "СООТВЕТСТВУЕТ"), 1):
                d.cell(block + 1, col, value)
            for point, row in enumerate((33 + block * 2, 34 + block * 2)):
                for col in (3, 4, 7, 8, 9, 10):
                    if complete or col != 7:
                        outside = (fail and part == per_device) != (inconsistent == (instrument, part))
                        t.cell(row, col, point * 100 if col == 3 else 101 if col == 8 and outside else 100)
    if customize:
        customize(book)
    book.save(path)
    book.close()
    return read_protocol(path)


class RtdTemplateTests(unittest.TestCase):
    def setUp(self):
        folder = TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.root = Path(folder.name)

    @staticmethod
    def extended_layout(book, count, *, shift=0):
        catalog, table, report = book["Оборудование"], book["Таблицы"], book["Отчёт"]
        catalog["F1"] = "Используется"
        table["A10"] = "#REF!"  # Old print range is irrelevant for the new format.
        for r in range(302 - count, 302):
            fields = (("10000-10", f"СИ {r}", f"{r:04d}", "СИ") if r % 2 == 0 else
                      (f"32777.06.2Р.{r:08d}", f"Эталон {r}", f"{r:04d}", "Эталон"))
            for col, value in enumerate((*fields, "Устаревшее печатное обозначение", "+"), 1):
                catalog.cell(r, col, value)
        if count < 299:
            catalog["F3"] = "+"  # A marker on an otherwise empty row is ignored.
        result_row = 335 + shift
        report["A45"] = "Заключение: СИ не годны к применению. Эта строка относится к перечню оборудования."
        report[f"A{result_row}"] = f"Результаты поверки: см. приложение к протоколу № {table['D1'].value}"
        report[f"A{result_row + 1}"] = f"Заключение: СИ {table['C19'].value}."
        report[f"A{result_row + 10}"] = f"Приложение к протоколу поверки № {table['D1'].value}"
        report[f"A{result_row + 17}"] = "ТСП-0193-01-100/100П/С/4"
        report[f"A{result_row + 18}"] = "№"
        report[f"C{result_row + 18}"] = "Т,°С"
        report[f"D{result_row + 18}"] = "Rэт, Ом"

    def test_marked_catalog_supports_full_range_and_only_exports_marked_rows(self):
        schema = Schema()
        for count in (1, 5, 9, 15, 300):
            with self.subTest(count=count):
                p = fixture(self.root / f"units-{count}.xlsx", "Новый", "001B6", sticker="",
                            customize=lambda book: self.extended_layout(book, count))
                self.assertFalse(p.issues)
                self.assertEqual(p.report_outcome, "pass")
                self.assertEqual(p.fields["marking"].value, "ТСП-0193-01-100/100П/С/4")
                self.assertEqual(p.fields["modification"].value, "ТСП-0193-01")
                self.assertEqual([item.serial for item in p.equipment], [f"{r:04d}" for r in range(302 - count, 302)])
                day = p.fields["verification_date"].value
                lookups = {}
                for item in p.equipment:
                    entry = replace(equipment(), local_id=item.source_id, serial=item.serial, category=item.category,
                                    registry_serial=item.serial, type_number=item.type_number, identifier=item.registration)
                    lookups[lookup_key(item, day)] = EquipmentLookup("found", "", (EquipmentCandidate(entry, "", True),))
                records = check([p], {}, [], lookups, require_public=True)
                self.assertFalse(records[0].blockers)
                root, errors, _ = schema.inspect(format_packets(records, schema)[0][0])
                self.assertFalse(errors)
                self.assertEqual(len(root.xpath(".//g:means/g:mis/g:mi | .//g:means/g:mieta/g:number", namespaces={"g": NS})), count)

    def test_new_catalog_empty_or_invalid_category_reports_cell(self):
        empty = fixture(self.root / "empty.xlsx", "Новый", "001B6", customize=lambda b: self.extended_layout(b, 0))
        self.assertFalse(empty.equipment)
        self.assertIn("знаком «+» на листе «Оборудование»", " ".join(check([empty], {}, [], check_registry=False)[0].blockers))

        def incorrect(book):
            self.extended_layout(book, 1)
            book["Оборудование"]["D301"] = "ФИФ"  # This alias belongs to older workbooks.

        invalid = fixture(self.root / "invalid.xlsx", "Новый", "001B6", customize=incorrect)
        issues = check([invalid], {}, [], check_registry=False)[0].blockers
        self.assertEqual(sum("Оборудование!D301" in issue for issue in issues), 1)

    def test_extended_report_finds_sections_by_headings_and_blocks_contradictions(self):
        def shifted(book):
            self.extended_layout(book, 1, shift=4)
            book["Отчёт"]["A340"] = "Заключение: СИ не годны к применению."

        p = fixture(self.root / "extended.xlsx", "Новый", "001B6", customize=shifted)
        self.assertEqual(p.fields["marking"].source, "Отчёт!A356")
        self.assertEqual(p.fields["report_results"].source, "Отчёт!A339")
        self.assertEqual(p.report_outcome, "fail")
        self.assertIn("Итоговые заключения расходятся", " ".join(p.issues))
        self.assertIn("Отчёт!A340", p.fields["aggregate"].source)

    def test_class_c_validates_only_point_zero_for_each_sensitive_element(self):
        for grade in ("AA", "A", "B", "С", "C"):
            for dual in (False, True):
                with self.subTest(grade=grade, dual=dual):
                    def customize(book):
                        self.extended_layout(book, 1)
                        table = book["Таблицы"]
                        table["G27"] = grade
                        for row in (36, 38):
                            table[f"G{row}"].value = None
                            table[f"H{row}"] = 101

                    p = fixture(self.root / "class.xlsx", "Допуск", "001B6", dual=dual, customize=customize)
                    i, = p.instruments
                    self.assertEqual(len(i.elements), 2 if dual else 1)
                    self.assertEqual(i.outcome, "pass" if grade in {"C", "С"} else "")
                    self.assertTrue(all(e.complete == (grade in {"C", "С"}) for e in i.elements))

    def test_class_c_rejects_missing_zero_measurement_and_saved_status_conflict(self):
        def class_c(book):
            self.extended_layout(book, 1)
            table = book["Таблицы"]
            table["G27"] = "C"
            for row in (36, 38):
                table[f"G{row}"].value = None

        p = fixture(self.root / "bad.xlsx", "Допуск", "001B6", dual=True, inconsistent=(0, 2), customize=class_c)
        self.assertIn("Результаты измерений не соответствуют заключению", p.instruments[0].problem)
        self.assertEqual(p.instruments[0].elements[1].source, "Данные!I3, Таблицы!C37:J37")
        fail = fixture(self.root / "failed.xlsx", "Допуск", "001B6", outcome=rtd.FAIL, dual=True, customize=class_c)
        self.assertEqual(fail.instruments[0].outcome, "fail")
        self.assertFalse(fail.issues)

        def missing(book):
            class_c(book)
            book["Таблицы"]["G37"].value = None

        absent = fixture(self.root / "missing.xlsx", "Допуск", "001B6", dual=True, customize=missing)
        self.assertTrue(check([absent], {}, [], check_registry=False)[0].incomplete_measurements)

    def test_equipment_category_comes_from_column_d_for_both_label_formats(self):
        rows = [
            ("10000-10", "Эталонный прибор", "001", "СИ", "10000-10 Эталонный прибор № 001"),
            ("32777-06", "ПТСВ-1-2", "3342", "Эталон", "г/р № 32777-06 ПТСВ-1-2 № 3342"),
            ("4542-74", "Ф4101", "83046", "г/р", "4542-74 Ф4101 № 83046"),
            ("32777.06.2Р.01504902", "ПТСВ-1-2", "3343", "ФИФ", "32777.06.2Р.01504902 ПТСВ-1-2 № 3343"),
            ("80030.20.3Р.01538249", "КТ-200К", "21-5558L", "ФИФ без №", "80030.20.3Р.01538249 КТ-200К 21-5558L"),
            ("3745-73", "Барометр-анероид M-110", "42", "Прибор", "3745-73 Барометр-анероид M-110 № 42"),
        ]

        def customize(book):
            catalog, table = book["Оборудование"], book["Таблицы"]
            catalog["D1"] = "Тип прибора"
            for index, row in enumerate(rows):
                number, name, factory, kind, label = row
                for column, value in enumerate((number, name, factory, kind, f"{number} {name} № {factory}"), 1):
                    catalog.cell(2 + index, column, value)
                table[f"A{10 + index}"] = label

        protocol = fixture(self.root / "equipment.xlsx", "ТЕСТ", "009B6", customize=customize)
        self.assertEqual([(item.category, item.type_number, item.registration) for item in protocol.equipment], [
            ("mis", "10000-10", ""), ("mieta", "32777-06", ""), ("mis", "4542-74", ""),
            ("mieta", "", rows[3][0]), ("mieta", "", rows[4][0]), ("", "", ""),
        ])
        self.assertIn("Барометр-анероид M-110", " ".join(protocol.issues))
        self.assertIn("Оборудование!D7", " ".join(protocol.issues))

    def test_new_template_checks_both_points_and_used_overrides_in_dual_batches(self):
        def customize(book):
            table, catalog = book["Таблицы"], book["Оборудование"]
            table["L34"] = "Эталон для измерения"
            catalog["D1"] = "Тип прибора"
            for index, (factory, kind) in enumerate((("10", "Эталон"), ("20", "ФИФ"), ("30", "ФИФ без №")), 3):
                number = f"32777.06.2Р.015049{index:02}"
                label = f"{number} Термометр ПТСВ-1-2 № {factory}"
                catalog.append([number, "Термометр ПТСВ-1-2", factory, kind, label])
                table[f"A{8 + index}"] = label
            table["H30"] = "ПТСВ-1-2 №10"
            table["H31"] = "ПТСВ-1-2 №20"
            table["L35"] = "ПТСВ-1-2 №30"
            table["L42"] = "ПТСВ-1-2 №30"
            table["L43"] = "Чужой эталон №999"

        protocol = fixture(self.root / "dual.xlsx", "ТЕСТ", "", count=2, dual=True, customize=customize)
        self.assertEqual([(item.serial, item.category) for item in protocol.equipment],
                         [("001", "mis"), ("10", "mieta"), ("20", "mieta"), ("30", "mieta")])
        self.assertEqual([len(item.elements) for item in protocol.instruments], [2, 2])
        self.assertEqual(protocol.issues, [])
        self.assertFalse(protocol.serial_issue)

    def test_calculation_standards_are_independent_of_used_equipment(self):
        def customize(book):
            table, catalog = book["Таблицы"], book["Оборудование"]
            table["L34"] = "Эталон для измерения"
            table["H30"] = "Неиспользованный эталон № 10"
            table["H31"] = "Отсутствующий эталон № 20"
            table["L35"] = "Учебное средство №001"
            catalog["D2"] = "СИ"

        protocol = fixture(self.root / "errors.xlsx", "ТЕСТ", "009B6", customize=customize)
        self.assertFalse(protocol.issues)
        self.assertEqual([(item.category, item.serial) for item in protocol.equipment], [("mis", "001")])

    def test_ignoring_calculation_labels_does_not_skip_missing_measurements(self):
        def customize(book):
            table = book["Таблицы"]
            table["L34"] = "Эталон для измерения"
            table["G35"] = 100
            table["L35"] = "Нет в перечне №1"
            table["L36"] = "Строка ещё не измерена №2"

        protocol = fixture(self.root / "partial.xlsx", "ТЕСТ", "009B6", complete=False, customize=customize)
        self.assertFalse(protocol.issues)
        self.assertFalse(protocol.instruments[0].elements[0].complete)

    def test_individual_choices_replace_unused_defaults_and_ignore_legacy_l(self):
        def customize(book):
            table, catalog = book["Таблицы"], book["Оборудование"]
            catalog["D1"] = "Формат идентификатора"
            catalog["D2"] = "Эталон"
            table["H30"] = "Учебное средство №001"
            table["H31"] = "Неиспользованный эталон № 2"
            table["L35"] = "ЧЭ1"
            table["L36"] = "ЧЭ2"

        legacy = fixture(self.root / "legacy.xlsx", "ТЕСТ-СТАРЫЙ", "009B6", customize=customize)
        self.assertFalse(legacy.issues)

        def new_layout(book):
            customize(book)
            table = book["Таблицы"]
            table["L34"] = "Эталон для измерения"
            table["H30"] = "Неиспользованный эталон № 1"
            table["L35"] = table["L36"] = "Учебное средство №001"

        modern = fixture(self.root / "modern.xlsx", "ТЕСТ-НОВЫЙ", "010B6", customize=new_layout)
        self.assertFalse(modern.issues)
        self.assertEqual(read_protocol(legacy.path).equipment, legacy.equipment)
        self.assertEqual([legacy.reader, modern.reader], [rtd.VERSION, rtd.VERSION])

    def test_single_start_number_retains_zeroes_and_suffix(self):
        for leading_zeroes, input_serial in (("Да", "009b6"), ("Нет", "9B6")):
            with self.subTest(leading_zeroes=leading_zeroes):
                def customize(book):
                    table = book["Таблицы"]
                    table["D2"] = 9
                    table["G2"] = input_serial[-2:]
                    table["I2"] = leading_zeroes

                protocol = fixture(self.root / "single.xlsx", "ТЕСТ", input_serial, customize=customize)
                self.assertFalse(protocol.serial_issue)
                self.assertEqual([item.serial for item in protocol.instruments], [input_serial])

    def test_single_start_still_requires_match_with_b19_and_measurement_cache(self):
        def customize(book):
            table, data = book["Таблицы"], book["Данные"]
            table["D2"], table["G2"], table["I2"] = 9, "B6", "Да"
            data["F2"] = data["G2"] = "010B6"

        protocol = fixture(self.root / "cache.xlsx", "ТЕСТ", "009B6", customize=customize)
        self.assertIn("номера в сохранённых строках измерений различаются", protocol.serial_issue)
        protocol = fixture(self.root / "b19.xlsx", "ТЕСТ", "010B6", customize=customize)
        self.assertIn("Диапазоны и итоговый список заводских номеров", protocol.serial_issue)

        def range_end(book):
            customize(book)
            book["Таблицы"]["F2"] = 10

        protocol = fixture(self.root / "range.xlsx", "ТЕСТ", "009B6", customize=range_end)
        self.assertTrue(protocol.serial_issue)
        protocol = fixture(self.root / "batch.xlsx", "ТЕСТ", "", count=2, customize=customize)
        self.assertIn("Уточните границы диапазонов", protocol.serial_issue)


def control_protocol(path, *, complete=True, kind="первичной"):
    """Воспроизводимый старый протокол на 25 СИ с двумя ЧЭ и двумя точками."""
    def customize(book):
        table, data, catalog = (book[name] for name in ("Таблицы", "Данные", "Оборудование"))
        serials = [f"{index:03d}W6" for index in range(9, 34)]
        table["B19"] = "№009W6–033W6"
        table["B6"] = 99.83
        for index, serial in enumerate(serials):
            for row in (index * 2 + 2, index * 2 + 3):
                for column in "DFGH":
                    data[f"{column}{row}"] = serial
        catalog["F1"] = "Используется"
        for row, (serial, identifier, category) in enumerate(CONTROL_EQUIPMENT[:7 if complete else 8], 2):
            for column, value in zip("ABCDF", (identifier, f"Средство испытаний {row}", serial, category, "+")):
                catalog[f"{column}{row}"] = value
        report = book["Отчёт"]
        report["A335"] = "Результаты поверки: см. приложение"
        report["A336"] = "Заключение: СИ годны к применению."
        report["A345"] = "Приложение к протоколу поверки"
        report["A352"] = "ТСМ-0193-01-100"
        report["A353"], report["C353"], report["D353"] = "№", "Т, °С", "Rэт"
        if not complete:
            for cell in ("B1", "B5", "B6", "B7"):
                table[cell] = None

    fixture(path, "П-Т1-з2-1260-26", "", count=25, dual=True, complete=complete, sticker="",
            model="ТСМ-0193", method=SAMPLE_METHOD, day=date(2026, 11, 22), kind=kind,
            temperature=21.6, customize=customize)
    return path


def equipment():
    return RegistryEntry("г/р № 10000-10 Учебное средство № 001", "10000-10", "001", "Учебное средство",
                         "mis", "", "10000-10", "001", "manufactureNum",
                         "2025-01-01", "2027-01-01", "Условная запись для теста", "Тест")


def seed_lab(storage):
    storage.save_laboratory({"sign_cipher": "ВЯ", "calibration": False}, "Тест")


class WorkflowTests(unittest.TestCase):
    def setUp(self):
        self.tmp = TemporaryDirectory()
        self.root = Path(self.tmp.name)
        self.storage = Storage(self.root / "test.sqlite3")
        self.schema = Schema()

    def tearDown(self):
        self.tmp.cleanup()

    def test_release_upgrade_fixture_seeds_current_history_schema(self):
        script = ROOT / "packaging" / "seed-upgrade.py"
        with patch("sys.argv", [str(script), str(self.storage.path), str(self.root), "3.0.0"]):
            runpy.run_path(str(script))
        [batch] = self.storage.history()
        self.assertEqual(batch["rules"], "3.0.0")
        self.assertEqual(json.loads(batch["files"]), ["Контрольный XML.xml"])
        self.assertEqual(batch["mode"], "")

    def checked(self, *protocols):
        return check(protocols, self.storage.confirmations(), self.storage.entries(), laboratory=self.storage.laboratory())

    def test_manufacture_year_comes_from_primary_date_and_empty_override_omits_xml(self):
        seed_lab(self.storage)
        self.storage.save_equipment(equipment())
        day = date(2026, 11, 23)
        primary = fixture(self.root / "primary.xlsx", "ТЕСТ-ПЕРВИЧНАЯ", "021B6", day=day, sticker="")
        periodic = fixture(self.root / "periodic.xlsx", "ТЕСТ-ПЕРИОДИЧЕСКАЯ", "022B6", day=day, sticker="",
                           kind="периодической")
        primary_result, periodic_result = self.checked(primary, periodic)
        self.assertEqual(primary_result.value("manufacture_year"), "2026")
        self.assertFalse(periodic_result.value("manufacture_year"))
        schema = self.schema
        root, issues, _ = schema.inspect(format_packets([primary_result, periodic_result], schema)[0][0])
        self.assertFalse(issues)
        self.assertEqual([node.text for node in root.findall(f".//{{{NS}}}manufactureYear")], ["2026"])

        subject = individual_key(primary, primary.instruments[0].serial)
        self.storage.save_confirmation(YEAR_SCOPE, subject, {"manufacture_year": ""}, "Тест", "Тест")
        [result] = self.checked(primary)
        self.assertFalse(result.blockers)
        root, issues, _ = schema.inspect(format_packets([result], schema)[0][0])
        self.assertFalse(issues)
        self.assertIsNone(root.find(f".//{{{NS}}}manufactureYear"))

        other = fixture(self.root / "other.xlsx", primary.number, "023B6", day=day)
        self.assertEqual(self.checked(other)[0].value("manufacture_year"), "2026")
        self.storage.save_confirmation(YEAR_SCOPE, protocol_key(primary), {"manufacture_year": "2027"}, "Тест", "Тест")
        self.assertIn("Проверьте год партии", " ".join(self.checked(primary)[0].blockers))

    def test_batch_corrections_are_atomic(self):
        rows = [("protocol", "A", {"sign_cipher": "ТСТ"}, "Тест", "Тест"),
                ("instrument", "B", {"sign_mi": False}, "Тест", "Тест")]
        with patch.object(self.storage, "_audit", side_effect=[None, sqlite3.OperationalError("disk")]):
            with self.assertRaises(sqlite3.OperationalError):
                self.storage.save_confirmations(rows)
        self.assertEqual(self.storage.confirmations(), {})
        self.storage.save_confirmations(rows)
        self.assertEqual(len(self.storage.confirmations()), 2)

    def test_lab_defaults_leave_excel_kind_authoritative_and_ignore_legacy_expiry(self):
        day = date(2026, 11, 23)
        protocol = fixture(self.root / "source.xlsx", "ТЕСТ-СРОК", "001B6", day=day)
        seed_lab(self.storage)
        settings = {**self.storage.laboratory(), "verification_type": "2",
                    "expiry_rules": {"56560-14": {"years": 2}}}
        self.storage.save_laboratory(settings, "Тест")
        self.storage.save_confirmation("protocol", protocol_key(protocol),
            {"valid_date": "2027-01-14", "verification_type": "2"}, "Старые сведения", "Тест")
        self.storage.save_confirmation("expiry_exception", protocol_key(protocol),
            {"valid_date": "2038-11-23"}, "Старое исключение", "Тест")
        self.storage.save_confirmation("instrument", individual_key(protocol, "001B6"),
            {"valid_date": "2028-11-23", "outcome": "fail"}, "Старые сведения", "Тест")
        self.storage.save_equipment(equipment())
        result = self.checked(protocol)[0]
        self.assertEqual(result.value("verification_type"), "1")
        self.assertIs(result.value("calibration"), False)
        self.assertEqual(result.value("outcome"), "pass")
        self.assertEqual(result.value("valid_date"), "2030-11-22")
        self.assertIn("Таблицы!B24 и K27", result.fields["valid_date"].source)
        self.assertFalse(result.blockers)

        protocol.fields["verification_type"] = Datum(None, "Таблицы!B1")
        result = self.checked(protocol)[0]
        self.assertIsNone(result.value("verification_type"))
        self.assertIn("ячейку B1", " ".join(result.blockers))

    def test_modification_comes_from_structured_excel_values(self):
        self.storage.save_equipment(equipment())
        seed_lab(self.storage)
        examples = (
            ("ТСП-0193", "01", "Ex", "ТСП-0193-01-Ex"),
            ("ТСМ-0193", "М", None, "ТСМ-0193-М"),
            ("ТСП-0193", "M", None, "ТСП-0193-M"),
            ("ТСП-0193", None, "Ex", "ТСП-0193-Ex"),
            ("ТСМ-0193", None, None, "ТСМ-0193"),
            ("ТСП-0193", "17М", None, "ТСП-0193-17М"),
            ("ТСП-0193", "17M", None, "ТСП-0193-17M"),
            ("ТСП-0193", "17Б", None, "ТСП-0193-17Б"),
            ("ТСП-0193", "  - 01Б - ", " - Ex- ", "ТСП-0193-01Б-Ex"),
            ("ТСП-0193", "17М/РЭД", "Ex", "ТСП-0193-17М-Ex"),
            ("ТСП-0193", "17M/РЭД", "Ex", "ТСП-0193-17M-Ex"),
            ("ТСП-0193", "/8AL/DS", "Ex", "ТСП-0193/8AL/DS-Ex"),
            ("ТСП-0196", "04/РЭД", "Ех", "ТСП-0196-04/РЭД-Ех"),
            ("ТСП-0193", "01Заказ", None, "ТСП-0193-01Заказ"),
        )
        for model, execution, ex, expected in examples:
            with self.subTest(model=model, execution=execution, ex=ex):
                protocol = fixture(self.root / "marking.xlsx", "ТЕСТ-ИСПОЛНЕНИЕ", "011B6", model=model,
                                   execution=execution, ex=ex, length="987(654)", sticker="")
                [record] = self.checked(protocol)
                self.assertEqual(record.value("modification"), expected)
                self.assertFalse(record.blockers)
                [(payload, _)] = format_packets([record], self.schema)
                root, issues, _ = self.schema.inspect(payload)
                self.assertFalse(issues)
                self.assertEqual(root.findtext(f".//{{{NS}}}modification"), expected)
                self.assertNotIn("987", protocol.fields["modification"].raw)
                self.assertNotIn("100", protocol.fields["modification"].raw)

    def test_invalid_type_and_saved_excel_errors_cannot_be_substituted(self):
        unknown = fixture(self.root / "unknown.xlsx", "ТЕСТ-АЛЬТЕРНАТИВА", "012B6", model=None)
        self.storage.save_confirmation("protocol", protocol_key(unknown),
            {"modification": "ТСП-0193-Произвольное"}, "Старое значение", "Тест")
        record = self.checked(unknown)[0]
        self.assertFalse(record.value("modification"))
        self.assertIn("Укажите модель", " ".join(record.blockers))
        self.assertIn("A27", " ".join(record.blockers))
        for execution, ex, cell, expected in (("#N/A", "", "B27", "Исполнение"), ("", "#REF!", "C27", "Взрывозащита"),
                                               ("", "неизвестно", "C27", "не распознана")):
            with self.subTest(execution=execution, ex=ex):
                invalid = fixture(self.root / "invalid.xlsx", "ТЕСТ-ОШИБКА", "013B6", execution=execution, ex=ex)
                result = self.checked(invalid)[0]
                self.assertFalse(result.value("modification"))
                self.assertIn(cell, invalid.modification_issue)
                self.assertIn(expected, invalid.modification_issue)
                self.assertIn(execution or ex, invalid.modification_issue)

    def test_registration_syntax_and_modification_rule_are_independent(self):
        seed_lab(self.storage)
        self.storage.save_equipment(equipment())
        for number, model, diagnostic in (
            ("56560-14", "ТСП-9204", "не поддерживается для типа"),
            ("34039-07", "ТСП-9204", "нет подтверждённого правила"),
            ("34039-07", "ТСП-0193", "нет подтверждённого правила"),
            ("34039/07", "ТСП-0193", "имеет неверный формат"),
        ):
            with self.subTest(number=number, model=model):
                def customize(book):
                    book["Таблицы"]["L27"] = number

                p = fixture(self.root / "numbers.xlsx", "ТЕСТ-НОМЕР", "012B6", model=model, customize=customize)
                result = self.checked(p)[0]
                self.assertEqual(result.value("type_number"), number)
                self.assertFalse(result.value("modification"))
                blocker, = result.blockers
                self.assertIn(number, blocker)
                self.assertIn("L27", blocker)
                self.assertIn(diagnostic, blocker)
                if "/" not in number:
                    self.assertIn(model, blocker)
                    self.assertIn("A27", blocker)
                with self.assertRaises(ValueError):
                    format_packets([result], self.schema)

    def test_reader_dispatch_detects_unknown_and_ambiguous_workbooks(self):
        path = self.root / "ТПР.xlsx"
        recognized = fixture(path, "ТЕСТ-ФОРМАТ", "012B6")
        self.assertEqual(recognized.reader_name, rtd.DISPLAY_NAME)
        self.assertTrue(read_protocol(JOURNAL).unsupported)
        other = SimpleNamespace(DISPLAY_NAME="Тестовый формат", matches=lambda book: True, read=Mock())
        with patch("arshin_generator.readers.READERS", (rtd, other)), patch.object(rtd, "read") as read_rtd:
            rejected = read_protocol(path)
        self.assertIn("Книга подходит под несколько форматов", rejected.error)
        self.assertIn("ТСП/ТСМ, Тестовый формат", rejected.error)
        self.assertFalse(rejected.reader_name)
        read_rtd.assert_not_called()
        other.read.assert_not_called()

    def test_mixed_formats_preserve_order_across_the_actual_packet_limit(self):
        first = fixture(self.root / "first.xlsx", "ТЕСТ-1", "unused", count=450, sticker="")
        second_path = self.root / "second.xlsx"
        fixture(second_path, "ТЕСТ-2", "unused", count=450, serial_start=451, sticker="")
        book = load_workbook(second_path)
        book["Таблицы"]["A2"] = "Другой формат для теста"
        book.save(second_path)
        book.close()
        other = SimpleNamespace(
            VERSION="test-other", DISPLAY_NAME="Тестовый формат",
            matches=lambda book: book["Таблицы"]["A2"].value == "Другой формат для теста", read=rtd.read,
        )
        with patch("arshin_generator.readers.READERS", (other, rtd)):
            second = read_protocol(second_path)
        self.assertEqual(second.reader, "test-other")
        self.assertEqual(second.reader_name, other.DISPLAY_NAME)
        for protocol in (first, second):
            for key in ("additional", "structure", "brief"):
                protocol.fields[key] = Datum("П" * 1000, "Испытание размера")
        seed_lab(self.storage)
        self.storage.save_equipment(equipment())
        ready = self.checked(first, second)
        packets = format_packets(ready, self.schema)
        self.assertGreater(len(packets), 1)
        self.assertTrue(all(len(payload) <= TARGET_BYTES < PORTAL_BYTES for payload, _ in packets))
        paths = split_paths(self.root, "Аршин", len(packets))
        export(packets, self.schema, paths, self.storage, "Тест")
        numbers = []
        for path in paths:
            root, issues, _ = open_xml(path, self.schema)
            self.assertFalse(issues)
            numbers.extend(root.xpath("g:result/g:miInfo/g:singleMI/g:manufactureNum/text()", namespaces={"g": NS}))
        self.assertEqual(numbers, [f"{i:03d}B6" for i in range(1, 901)])
        self.assertEqual([r.protocol.reader for _, items in packets for r, _ in items],
                         [rtd.VERSION] * 450 + [other.VERSION] * 450)

    def test_full_batch_without_stickers_roundtrips_with_method_and_equipment_identity(self):
        protocol = fixture(self.root / "batch.xlsx", "ТЕСТ-ПАКЕТ", "001B6", count=25, dual=True, sticker="",
                           method="  ГОСТ 8.461-2009\n Термопреобразователи   СИ  ")
        self.storage.save_equipment(replace(equipment(), identity_kind="inventoryNum"))
        self.storage.save_confirmation("protocol", protocol_key(protocol), {
            "sign_cipher": "ТСТ", "calibration": False, "valid_date": "2027-01-14",
        }, "Синтетический срок для проверки", "Тест")
        results = self.checked(protocol)
        self.assertTrue(all(not result.blockers for result in results))
        [file] = export(format_packets(results, self.schema), self.schema, [self.root / "Контрольный.xml"],
                        self.storage, "Тест")
        root, issues, _ = open_xml(file, self.schema)
        ns = {"g": NS}
        self.assertFalse(issues)
        self.assertEqual(len(root), 25)
        self.assertEqual([r.findtext(f".//{{{NS}}}manufactureNum") for r in root],
                         [f"{i:03d}B6" for i in range(1, 26)])
        self.assertEqual(root.xpath("g:result/g:docTitle/text()", namespaces=ns),
                         ["ГОСТ 8.461-2009 Термопреобразователи СИ"] * 25)
        self.assertEqual(root.xpath("g:result/g:means/g:mis/g:mi/g:inventoryNum/text()", namespaces=ns), ["001"] * 25)
        self.assertFalse(root.xpath("g:result/g:means/g:mis/g:mi/g:manufactureNum", namespaces=ns))
        self.assertFalse(root.xpath("g:result/g:applicable/g:stickerNum", namespaces=ns))

    def test_optional_sticker_uses_original_schema_format(self):
        p = fixture(self.root / "one.xlsx", "ТЕСТ-НАКЛЕЙКА", "034C6", sticker="00А-12")
        self.storage.save_equipment(equipment())
        self.storage.save_confirmation("protocol", protocol_key(p), {
            "sign_cipher": "ТСТ", "calibration": False, "valid_date": "2027-01-14",
        }, "Тест", "Тест")
        payload, _ = format_packets(self.checked(p), self.schema)[0]
        root, issues, _ = self.schema.inspect(payload)
        self.assertFalse(issues)
        self.assertEqual(root.findtext(f".//{{{NS}}}stickerNum"), "00А-12")
        p.fields["sticker"] = Datum("A" * 129, "Таблицы!B20")
        self.assertIn(INVALID_STICKER, " ".join(self.checked(p)[0].blockers))

    def test_batch_sticker_requires_a_specific_instrument(self):
        p = fixture(self.root / "batch.xlsx", "ТЕСТ-НАКЛЕЙКА", "001B6", sticker="00А-12", count=2)
        self.storage.save_equipment(equipment())
        self.storage.save_confirmation("protocol", protocol_key(p), {
            "sign_cipher": "ТСТ", "calibration": False, "valid_date": "2027-01-14",
        }, "Тест", "Тест")
        self.assertTrue(all("Один номер наклейки указан на партию" in " ".join(r.blockers) for r in self.checked(p)))
        self.storage.save_confirmation("instrument", individual_key(p, p.instruments[1].serial),
                                       {"sticker": "00А-12"}, "Документ", "Тест")
        payload, _ = format_packets(self.checked(p), self.schema)[0]
        root, issues, _ = self.schema.inspect(payload)
        self.assertFalse(issues)
        self.assertIsNone(root[0].find(f".//{{{NS}}}stickerNum"))
        self.assertEqual(root[1].findtext(f".//{{{NS}}}stickerNum"), "00А-12")

    def test_dual_group_and_negative(self):
        self.storage.save_equipment(equipment())
        seed_lab(self.storage)
        p = fixture(self.root / "two.xlsm", "ТЕСТ-ДВА", "019B6", dual=True, outcome="НЕ СООТВЕТСТВУЕТ")
        self.assertEqual(len(p.instruments), 1)
        self.assertEqual([r.index for r in p.instruments[0].elements], [1, 2])
        result = self.checked(p)[0]
        self.assertEqual(result.value("outcome"), "fail")
        self.assertFalse(result.blockers)
        payload, _ = format_packets([result], self.schema)[0]
        self.assertIn(b"gost:inapplicable", payload)
        self.assertNotIn(b"gost:stickerNum", payload)
        self.assertNotIn(b"gost:validDate", payload)

        opposite = fixture(self.root / "opposite.xlsx", "ТЕСТ-ПРОТИВОРЕЧИЕ", "019B6", dual=True,
                           outcome="НЕ СООТВЕТСТВУЕТ", positive_report=True)
        self.assertIn("Результаты измерений не соответствуют итоговому заключению", " ".join(self.checked(opposite)[0].blockers))
        stale = fixture(self.root / "stale.xlsx", "ТЕСТ-КЭШ-ФОРМУЛЫ", "019B6", dual=True, inconsistent=(0, 2))
        self.assertIn("Результаты измерений не соответствуют заключению", " ".join(self.checked(stale)[0].blockers))

        positive = fixture(self.root / "positive.xlsx", "ТЕСТ-ДВА-ПРИГОДЕН", "019B6", dual=True, sticker="")
        result = self.checked(positive)[0]
        self.assertFalse(result.blockers)
        root, issues, _ = self.schema.inspect(format_packets([result], self.schema)[0][0])
        self.assertFalse(issues)
        self.assertEqual(len(root), 1)
        self.assertEqual(root.findtext(f".//{{{NS}}}manufactureNum"), "019B6")

    def test_incomplete_measurements_block(self):
        p = fixture(self.root / "incomplete.xlsx", "ТЕСТ-НЕПОЛНЫЙ", "023B6", complete=False)
        self.storage.save_equipment(equipment())
        seed_lab(self.storage)
        result = self.checked(p)[0]
        self.assertFalse(result.value("outcome"))
        self.assertTrue(result.incomplete_measurements)
        self.assertEqual(sum("измерения" in issue for issue in result.issues), 1)

    def test_exact_equipment_and_expiration(self):
        p = fixture(self.root / "match.xlsx", "ТЕСТ-РЕЕСТР", "035K6")
        item = p.equipment[0]
        exact = equipment()
        wrong = replace(exact, serial="1", registry_serial="1")
        self.assertIsNone(resolve(item, [wrong], iso_date("2026-01-15"))[0])
        self.assertIsNone(resolve(item, [exact], iso_date("2027-01-02"))[0])
        self.assertIsNone(resolve(item, [exact, exact], iso_date("2026-01-15"))[0])
        self.assertEqual(resolve(item, [exact], iso_date("2026-01-15"))[0], exact)

    def test_export_two_protocols_readback_and_history(self):
        p = fixture(self.root / "one.xlsx", "ТЕСТ-1", "001B6")
        q = fixture(self.root / "two.xlsx", "ТЕСТ-2", "002B6", sticker="01234567891")
        self.storage.save_equipment(equipment())
        seed_lab(self.storage)
        seed_lab(self.storage)
        results = self.checked(p, q)
        self.assertEqual([r.blockers for r in results], [(), ()])
        big_packets = format_packets(results, self.schema)
        split_limit = max(len(format_packets([r], self.schema)[0][0]) for r in results)
        split = format_packets(results, self.schema, split_limit)
        self.assertEqual([len(items) for _, items in split], [1, 1])
        self.assertTrue(all(len(payload) <= split_limit for payload, _ in split))
        paths = export(big_packets, self.schema, [self.root / "Итоговый.xml"], self.storage, "Тест")
        self.assertEqual(len(paths), 1)
        root, issues, _ = open_xml(paths[0], self.schema)
        self.assertFalse(issues)
        self.assertEqual([signature(r) for r in root], [item[1] for item in big_packets[0][1]])
        self.assertEqual(root[0].findtext(f"{{{NS}}}metrologist"), "Тестова А.В.")
        self.assertEqual(self.storage.seen([r.identity for r in results]), {r.identity for r in results})
        history = self.storage.history()[0]
        self.assertEqual(history["status"], "Сформирован")
        self.assertEqual(set(self.storage.export_context(history["id"]).values()), {"ТЕСТ-1", "ТЕСТ-2"})
        self.storage.change_status(history["id"], "Загружен", "Учебный сценарий", "Тест")
        self.assertEqual(self.storage.history()[0]["status"], "Загружен")
        backup = self.root / "backup.sqlite3"
        self.storage.backup(backup)
        with closing(sqlite3.connect(backup)) as db:
            self.assertEqual(db.execute("select count(*) from export_items").fetchone()[0], 2)

    def test_public_lookup_checks_both_exact_identifiers(self):
        response = {"result": {"items": [
            {"vri_id": "test-001", "mit_number": "10000-10", "mi_number": "001", "applicability": True},
            {"vri_id": "test-002", "mit_number": "10000-10", "mi_number": "1"},
            {"vri_id": "test-003", "mit_number": "10001-10", "mi_number": "001"},
        ]}}
        self.assertEqual([x.record_id for x in exact_records(response, "10000-10", "001")], ["test-001"])

    def test_positive_without_sticker_or_registry_and_wrong_fio(self):
        p = fixture(self.root / "one.xlsx", "ТЕСТ-НАКЛЕЙКА", "034C6")
        seed_lab(self.storage)
        p.fields["metrologist"] = Datum("Тестова Анна", "Таблицы!B23")
        results = self.checked(p)
        issues = " ".join(results[0].blockers)
        self.assertNotIn("наклейки", issues)
        self.assertIn("ФИФ ОЕИ", issues)
        self.assertIn("поверителя", issues)
        with self.assertRaises(ValueError):
            format_packets(results, self.schema)

    def test_xml_layer_rejects_reversed_metrologist(self):
        p = fixture(self.root / "ready.xlsx", "ТЕСТ-ФИО", "034C6")
        self.storage.save_equipment(equipment())
        seed_lab(self.storage)
        results = self.checked(p)
        self.assertFalse(results[0].blockers)
        results[0].fields["metrologist"] = Datum("А.В. Тестова", "Таблицы!B23")
        with self.assertRaisesRegex(ValueError, "Фамилия И.О."):
            format_packets(results, self.schema)

    def test_same_serial_can_be_exported_from_distinct_protocols_and_audited(self):
        p = fixture(self.root / "one.xlsx", "ТЕСТ-А", "034C6", dual=True, sticker="")
        q = fixture(self.root / "two.xlsx", "ТЕСТ-Б", "034C6", execution="02", sticker="")
        self.storage.save_equipment(equipment())
        seed_lab(self.storage)
        results = self.checked(p, q)
        self.assertEqual([r.instrument.serial for r in results], ["034C6", "034C6"])
        self.assertTrue(all(not r.blockers for r in results))
        packets = format_packets(results, self.schema)
        xml = self.root / "repeat.xml"
        export(packets, self.schema, [xml], self.storage, "Тест")
        root, issues, _ = open_xml(xml, self.schema)
        self.assertFalse(issues)
        self.assertEqual(len(root), 2)
        context = self.storage.export_context(self.storage.history()[0]["id"])
        self.assertEqual(context[(xml.name, 0, "034C6", "2026-01-15", "56560-14")], "ТЕСТ-А")
        self.assertEqual(context[(xml.name, 1, "034C6", "2026-01-15", "56560-14")], "ТЕСТ-Б")
        with self.assertRaisesRegex(ValueError, "В одном протоколе"):
            format_packets([results[0], results[0]], self.schema)

    def test_same_full_serial_in_two_groups_of_one_protocol_is_blocked(self):
        def duplicate(book):
            data = book["Данные"]
            for cell in ("D3", "F3", "G3"):
                data[cell] = "001B6"
            book["Таблицы"]["B19"] = "№001B6, 001B6"

        p = fixture(self.root / "one.xlsx", "Один", "", count=2, sticker="", customize=duplicate)
        self.storage.save_equipment(equipment())
        results = self.checked(p)
        self.assertEqual(len(results), 2)
        self.assertTrue(all(r.instrument.serial == "001B6" for r in results))
        self.assertTrue(all(any("Повтор заводского номера" in issue for issue in r.blockers) for r in results))
        with self.assertRaises(ValueError):
            format_packets(results, self.schema)

    def test_completed_workbook_exports_without_individual_outcome_confirmation(self):
        p = fixture(self.root / "automatic.xlsx", "ТЕСТ-АВТО", "056B6")
        self.storage.save_equipment(equipment())
        fields = {"sign_cipher": "ВЯ", "calibration": False, "valid_date": "2027-01-14"}
        self.storage.save_confirmation("protocol", protocol_key(p), with_guards(p, fields),
                                       "Протокол", "Тест")
        result = self.checked(p)[0]
        self.assertEqual(result.value("outcome"), "pass")
        self.assertIn("Данные!", result.fields["outcome"].source)
        self.assertFalse(result.blockers)
        self.assertEqual(len(format_packets([result], self.schema)), 1)

    def test_print_limit_does_not_warn_and_block_63_is_read(self):
        p = fixture(self.root / "batch.xlsx", "ТЕСТ-ВМЕСТИМОСТЬ", "unused", count=63, print_limit=62)
        self.assertEqual(len(p.instruments), 63)
        self.assertEqual(p.instruments[-1].serial, "063B6")
        self.assertTrue(p.instruments[-1].elements[0].complete)
        self.assertFalse(p.issues)
        self.assertFalse(p.notices)

    def test_confirmation_migrates_and_only_changed_evidence_is_invalidated(self):
        p = fixture(self.root / "one.xlsx", "ТЕСТ-ПЕРЕНОС", "034C6")
        instrument = p.instruments[0]
        self.storage.save_confirmation("instrument", legacy_key(p, instrument),
                                       {"sticker": "01234567890", "outcome": "pass"}, "Документ", "Тест")
        self.storage.migrate_confirmation(p)
        changed = replace(p, digest="updated-sha")
        fields = get_confirmation(self.storage.confirmations(), "instrument", changed, instrument)[0]
        self.assertEqual(fields, {"outcome": "pass", "sticker": "01234567890"})
        first = instrument.elements[0]
        new_instrument = replace(instrument, elements=(replace(first, status="НЕ СООТВЕТСТВУЕТ"),))
        fields = get_confirmation(self.storage.confirmations(), "instrument", changed, new_instrument)[0]
        self.assertEqual(fields, {"sticker": "01234567890"})
        changed_day = replace(changed, fields={**p.fields, "verification_date": Datum("2026-03-11", "B24")})
        self.assertIsNone(get_confirmation(self.storage.confirmations(), "instrument", changed_day, new_instrument))

    def test_untrusted_xml_dtd_not_read(self):
        path = self.root / "dtd.xml"
        path.write_text("<!DOCTYPE foo><foo/>", encoding="utf-8")
        with self.assertRaisesRegex(ValueError, "DTD"):
            open_xml(path, self.schema)

    def test_disk_audit_failure_rolls_back_export(self):
        p = fixture(self.root / "one.xlsx", "ТЕСТ-ОТКАТ", "034C6")
        self.storage.save_equipment(equipment())
        seed_lab(self.storage)
        results = self.checked(p)

        class NoAudit:
            def record_export(self, *args, **kwargs):
                raise OSError("disk")

        with self.assertRaises(OSError):
            export(format_packets(results, self.schema), self.schema, [self.root / "Аршин_Тест.xml"], NoAudit(), "Тест")
        self.assertFalse(list(self.root.glob("Аршин_*")))
        self.assertFalse(list(self.root.glob(".arshin*")))

    def test_existing_file_requires_permission_and_is_restored_on_audit_failure(self):
        protocol = fixture(self.root / "one.xlsx", "ТЕСТ-ЗАМЕНА", "034C6")
        self.storage.save_equipment(equipment())
        seed_lab(self.storage)
        packets = format_packets(self.checked(protocol), self.schema)
        path = self.root / "Выбранный файл.xml"
        path.write_bytes(b"previous contents")
        with self.assertRaises(FileExistsError):
            export(packets, self.schema, [path], self.storage, "Тест")
        self.assertEqual(path.read_bytes(), b"previous contents")
        with patch.object(self.storage, "record_export", side_effect=sqlite3.OperationalError("disk")):
            with self.assertRaises(sqlite3.OperationalError):
                export(packets, self.schema, [path], self.storage, "Тест", overwrite=path.stat())
        self.assertEqual(path.read_bytes(), b"previous contents")
        self.assertFalse(list(self.root.glob(".arshin*")))
        export(packets, self.schema, [path], self.storage, "Тест", overwrite=path.stat())
        self.assertFalse(open_xml(path, self.schema)[1])

    def test_split_collision_rolls_back_parts_already_written(self):
        first = fixture(self.root / "first.xlsx", "ТЕСТ-1", "034C6")
        second = fixture(self.root / "second.xlsx", "ТЕСТ-2", "035C6", sticker="01234567891")
        self.storage.save_equipment(equipment())
        seed_lab(self.storage)
        seed_lab(self.storage)
        results = self.checked(first, second)
        packets = format_packets(results, self.schema, max(len(format_packets([r], self.schema)[0][0]) for r in results))
        paths = split_paths(self.root, "Аршин", len(packets))
        paths[1].write_bytes(b"new external file")
        with self.assertRaises(FileExistsError):
            export(packets, self.schema, paths, self.storage, "Тест")
        self.assertFalse(paths[0].exists())
        self.assertEqual(paths[1].read_bytes(), b"new external file")
        self.assertEqual(self.storage.history(), [])
        self.assertTrue(all(not path.exists() for path in split_paths(self.root, "Аршин", len(packets))))

    def test_failed_rollback_keeps_backup_and_reports_original_location(self):
        protocol = fixture(self.root / "one.xlsx", "ТЕСТ-ОТКАТ-СБОЙ", "034C6")
        self.storage.save_equipment(equipment())
        seed_lab(self.storage)
        packets = format_packets(self.checked(protocol), self.schema)
        path = self.root / "Выбранный файл.xml"
        path.write_bytes(b"previous contents")

        def corrupt_then_fail(*args, **kwargs):
            path.write_bytes(b"modified by another process")
            raise sqlite3.OperationalError("disk")

        with patch.object(self.storage, "record_export", side_effect=corrupt_then_fail):
            with self.assertRaises(RollbackError) as caught:
                export(packets, self.schema, [path], self.storage, "Тест", overwrite=path.stat())
        self.assertIn("Сохранённый оригинал", str(caught.exception))
        self.assertEqual(path.read_bytes(), b"modified by another process")
        backups = list(self.root.glob(".arshin-original-*.bak"))
        self.assertEqual(len(backups), 1)
        self.assertEqual(backups[0].read_bytes(), b"previous contents")
        self.assertEqual([entry for entry in self.root.glob(".arshin-*") if entry.is_dir()], [])

    def test_permission_error_during_rollback_keeps_original_backup(self):
        protocol = fixture(self.root / "one.xlsx", "ТЕСТ-ОТКАТ-ДОСТУП", "034C6")
        self.storage.save_equipment(equipment())
        seed_lab(self.storage)
        packets = format_packets(self.checked(protocol), self.schema)
        path = self.root / "Выбранный файл.xml"
        path.write_bytes(b"previous contents")
        original_replace = Path.replace

        def fail_for_backup(instance, target):
            if instance.name.startswith(".arshin-original-"):
                raise PermissionError("нет доступа")
            return original_replace(instance, target)

        with patch.object(Path, "replace", fail_for_backup), \
                patch.object(self.storage, "record_export", side_effect=sqlite3.OperationalError("disk")):
            with self.assertRaises(RollbackError) as caught:
                export(packets, self.schema, [path], self.storage, "Тест", overwrite=path.stat())
        self.assertIn("Сохранённый оригинал", str(caught.exception))
        backups = list(self.root.glob(".arshin-original-*.bak"))
        self.assertEqual(len(backups), 1)
        self.assertEqual(backups[0].read_bytes(), b"previous contents")
        self.assertTrue(path.is_file())
        self.assertEqual(self.storage.history(), [])

    def test_compound_rollback_continues_after_one_file_failure(self):
        first = fixture(self.root / "first.xlsx", "ТЕСТ-СОСТАВ-1", "034C6")
        second = fixture(self.root / "second.xlsx", "ТЕСТ-СОСТАВ-2", "035C6", sticker="01234567891")
        self.storage.save_equipment(equipment())
        seed_lab(self.storage)
        results = self.checked(first, second)
        packets = format_packets(results, self.schema,
                                 max(len(format_packets([r], self.schema)[0][0]) for r in results))
        paths = [self.root / "Пакет_001.xml", self.root / "Пакет_002.xml"]
        original_unlink = Path.unlink

        def fail_for_first(instance, missing_ok=False):
            if instance == paths[0]:
                raise PermissionError("нет доступа")
            return original_unlink(instance, missing_ok=missing_ok)

        with patch.object(Path, "unlink", fail_for_first), \
                patch.object(self.storage, "record_export", side_effect=sqlite3.OperationalError("disk")):
            with self.assertRaises(RollbackError) as caught:
                export(packets, self.schema, paths, self.storage, "Тест")
        self.assertIn(str(paths[0]), str(caught.exception))
        self.assertTrue(paths[0].is_file())
        self.assertFalse(paths[1].exists())
        self.assertEqual(self.storage.history(), [])

    def test_successful_export_leaves_no_temporary_artifacts(self):
        protocol = fixture(self.root / "one.xlsx", "ТЕСТ-УСПЕХ", "034C6")
        self.storage.save_equipment(equipment())
        seed_lab(self.storage)
        path = self.root / "Аршин_Тест.xml"
        export(format_packets(self.checked(protocol), self.schema), self.schema, [path], self.storage, "Тест")
        self.assertTrue(path.is_file())
        self.assertFalse(list(self.root.glob(".arshin-*")))

    def test_expiry_calendar_and_invalid_rtd_inputs(self):
        self.assertEqual(expiry_before_anniversary(date(2026, 11, 22), 4), date(2030, 11, 21))
        self.assertEqual(expiry_before_anniversary(date(2026, 11, 23), 4), date(2030, 11, 22))
        self.assertEqual(expiry_before_anniversary(date(2024, 2, 29), 4), date(2028, 2, 28))
        with self.assertRaisesRegex(ValueError, "29 февраля"):
            expiry_before_anniversary(date(2024, 2, 29), 1)

        for given, interval, expected in ((None, 4, "ячейку B24"), (date(2026, 11, 22), None, "межповерочный интервал в полных годах (Таблицы, K27)"),
                                           (date(2026, 11, 22), 1.5, "межповерочный интервал в полных годах (Таблицы, K27)"), (date(2024, 2, 29), 1, "29 февраля")):
            with self.subTest(given=given, interval=interval):
                protocol = fixture(self.root / "expiry.xlsx", "ТЕСТ-СРОК", "001B6", day=given, interval=interval)
                self.assertIn(expected, " ".join(self.checked(protocol)[0].blockers))

    def test_two_elements_require_same_serial_and_both_blocks(self):
        from openpyxl import load_workbook
        path = self.root / "channels.xlsx"
        for cell, value, issue in (("G3", "020B6", "расходятся заводские номера"),
                                   ("C3", 1, "повторный чувствительный элемент")):
            with self.subTest(cell=cell):
                fixture(path, "ТЕСТ-ЧЭ", "019B6", dual=True)
                book = load_workbook(path)
                book["Данные"][cell] = value
                if cell == "G3":
                    book["Данные"]["F3"] = value
                book.save(path)
                book.close()
                self.assertIn(issue, " ".join(self.checked(read_protocol(path))[0].blockers))


if __name__ == "__main__":
    unittest.main()
