from datetime import date
from hashlib import sha256
from pathlib import Path
from tempfile import TemporaryDirectory
from types import SimpleNamespace
import unittest
from unittest.mock import Mock, patch

from openpyxl import Workbook
from openpyxl.workbook.defined_name import DefinedName

from arshin_generator.arshin import NS, PORTAL_BYTES, TARGET_BYTES, Schema, export, format_packets, split_paths
from arshin_generator.confirmations import YEAR_SCOPE, protocol_key
from arshin_generator.domain import Datum, PdfError
from arshin_generator.pdf_export import plan_pdf, print_reader
from arshin_generator.readers import read_protocol, rtd, rtd_v2
from arshin_generator.readers.rtd_print import prepare_pdf, prepare_pdf_v2
from arshin_generator.readers.serial_input import serial_input
from arshin_generator.readers.tpp_print import prepare_pdf as prepare_tpp
from arshin_generator.storage import Storage
from arshin_generator.validation import check, empty_protocol_issues
from tests.test_workflow import equipment, fixture, seed_lab


RTD_NAMES = {
    "Count": "J27", "DeviceModel": "A27", "Execution": "B27", "Ex": "C27", "Length": "D27", "Class": "G27",
    "Wiring": "H27", "Interval": "K27", "Registry": "L27", "VerificationKind": "B1", "VerificationDate": "B24",
    "Temperature": "B5", "Pressure": "B6", "Humidity": "B7", "Voltage": "B8", "Owner": "C6",
    "Metrologist": "B23", "Sticker": "B20", "SignMi": "B21", "SignPass": "B22", "Reasons": "F20",
    "DisplayNumber": "D1", "Conclusion": "C19", "SerialInput": "C2", "DateCode": "J3",
}
TPP_NAMES = {
    "Count": "I3", "DeviceModel": "A3", "Execution": "C3", "Interval": "J3", "Registry": "K3",
    "VerificationKind": "I1", "VerificationDate": "D15", "Temperature": "E6", "Pressure": "E7", "Humidity": "E8",
    "Owner": "E5", "Metrologist": "D14", "Sticker": "D11", "SignMi": "D12", "SignPass": "D13",
    "DisplayNumber": "D1", "Conclusion": "D10", "SerialInput": "D4", "DateCode": "L4",
    "SerialCount": "P2", "SerialsValid": "P106", "Serials": "P5:P104", "PointCount": "L16",
    "FormatVersion": "P116", "Number": "P114",
}


def names(book, sheet, fields, values):
    for field, cell in fields.items():
        book.defined_names.add(DefinedName("Protocol_" + field, attr_text=f"'{sheet.title}'!{cell}"))
        if field in values:
            sheet[cell] = values[field]


def named_fixture(path, *, model="ТПП-0392", raw="0001B6", serials=("0001B6",), code="", execution="",
                  dual=False, primary=True, points=2, customize=None):
    book = Workbook()
    tables = book.active
    tables.title = "Таблицы"
    report, catalog = (book.create_sheet(title) for title in ("Отчёт", "Оборудование"))
    catalog.append(("№ госреестра / ФИФ", "Средство", "Номер", "Тип", "Строка для протокола", "Используется"))
    catalog.append(("10000-10", "Учебное средство", "001", "СИ", "Средство", "+"))
    resistance = model.startswith(("ТСП", "ТСМ"))
    count = len(serials)
    values = {
        "Count": count, "SerialCount": count, "SerialsValid": True,
        "DeviceModel": model, "Execution": execution, "Interval": 4 if resistance else 1,
        "Registry": "56560-14" if resistance else "32632-11",
        "VerificationKind": "первичной" if primary else "периодической",
        "VerificationDate": date(2026, 1, 15), "Temperature": 21.3, "Pressure": 99.3, "Humidity": 30,
        "Owner": "Фактический владелец", "Metrologist": "Тестова А.В.",
        "SignMi": "-", "SignPass": "V", "DisplayNumber": path.stem,
        "Conclusion": "годны к применению" if resistance else "Годен", "SerialInput": raw, "DateCode": code,
        "Class": "B", "Wiring": "2х4" if dual else "4", "Voltage": 220, "PointCount": points,
    }
    if resistance:
        names(book, tables, RTD_NAMES, values)
        data = book.create_sheet("Данные")
        for title in ("Списки", "Эталоны"):
            book.create_sheet(title)
        names(book, data, {"FormatVersion": "AA13", "SerialCount": "AA8", "SerialsValid": "AA9",
                           "Serials": "AB2:AB501", "Number": "AA5"}, {**values, "FormatVersion": "TSP_TSM_V2"})
        data["AA1"] = "NAMED_RANGES_V1"
        report["A32"] = "Методика поверки:"
        book["Эталоны"]["G1"] = "Поверен до"
        tables["A2"], tables["A34"], tables["H26"], tables["J26"] = (
            "Заводские номера", "Серийный №", "Схема соединения", "Кол-во")
        for column, title in enumerate(("Блок", "Прибор №", "ЧЭ №", "", "", "", "Номер с кодом", "", "Статус ЧЭ"), 1):
            data.cell(1, column, title)
        for index, serial in enumerate(serials):
            data[f"AB{index + 2}"] = serial
            digits = serial[:4]
            for part in range(2 if dual else 1):
                block = index * (2 if dual else 1) + part
                entry = (block + 1, index, part + 1, int(digits), serial[4:], digits, serial, serial, "СООТВЕТСТВУЕТ")
                for col, value in enumerate(entry, 1):
                    data.cell(block + 2, col, value)
                for point in (0, 1):
                    row = 35 + block * 2 + point
                    for col, value in {3: point * 100, 4: 100, 7: 100, 8: 0.1, 9: -0.1, 10: 1.0}.items():
                        tables.cell(row, col, value)
        header_rows, method, conclusion = (20, 345), 33, 336
        report["J24"] = "Организация-поверитель"
    else:
        names(book, tables, TPP_NAMES, {**values, "FormatVersion": "TPP_TPR_V1"})
        for index, serial in enumerate(serials):
            start = 20 + index * 10
            tables.cell(5 + index, 16, serial)
            tables.cell(start, 1, serial)
            for point in range(points):
                for col, value in enumerate((600, 5.2, 600, 5.2, 5.2, 600, 0, 0, 0.1, 1.0), 2):
                    tables.cell(start + point, col, value)
            if primary and points >= 2:
                tables.cell(start, 12, 0)
                tables.cell(start, 13, 0.05)
            report.cell(2364 + index, 5, serial)
            report.cell(2364 + index, 8, "Удовлетворяет заданному классу допуска/удовлетворяет классу 1")
        header_rows, method, conclusion = (17, 646), 30, 635
        report["A19"] = f"{model}-{execution}-1250 B/2"
    report[f"A{method}"] = "Синтетическая методика поверки"
    report[f"A{conclusion}"] = "Заключение: СИ годны к применению."
    for row in header_rows:
        report[f"A{row}"] = f"Протокол № {path.stem}"
    if customize:
        customize(book)
    book.save(path)
    book.close()
    return read_protocol(path)


class SerialInputTests(unittest.TestCase):
    def test_ranges_codes_separators_and_suffixes_match_templates(self):
        self.assertEqual(serial_input('0001–0003; 0005Ж7-1 / "1-2"\n0007B6', "", 100),
                         ["0001", "0002", "0003", "0005Ж7-1", "1-2", "0007B6"])
        self.assertEqual(serial_input('0001-1 — 0002A6-1, 0003', "A6", 100), ["0001A6-1", "0002A6-1", "0003A6"])
        self.assertEqual(serial_input("1 - 2", "", 100), ["1", "2"])
        self.assertEqual(serial_input("0001–0500", "", 500)[-1], "0500")

    def test_ambiguous_mismatched_and_excess_entries_are_rejected(self):
        for raw, code, limit in (("1-2", "", 100), ("001–02", "", 100), ("001A1–002B1", "", 100),
                                 ("001-1–003-2", "", 100), ("01,01", "L1", 100),
                                 ("0001–0101", "", 100), ("001B6", "b6", 100), ("001,,002", "", 100)):
            with self.subTest(raw=raw, code=code), self.assertRaises(ValueError):
                serial_input(raw, code, limit)


class NamedProtocolTests(unittest.TestCase):
    def setUp(self):
        folder = TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.root = Path(folder.name)
        self.storage = Storage(self.root / "test.sqlite3")
        seed_lab(self.storage)
        self.storage.save_equipment(equipment())

    def checked(self, *protocols):
        return check(protocols, self.storage.confirmations(), self.storage.entries(),
                     laboratory=self.storage.laboratory())

    def test_all_41_rtd_models_and_their_alternative_spellings(self):
        models = {
            "56560-14": {
                "ТСП": "0193 0193М 0196 0196Б 0196М 0196БМ 0395 0397 1193 1193М 1195 1195М 1293 1393",
                "ТСМ": "0193 0193М 0196 0196Б 0196М 0196БМ 0395 1193 1193М 1293 1393",
            },
            "49258-12": dict.fromkeys(("ТСП", "ТСМ"), "01 02 03 04 05 06 07"),
            "32458-11": dict.fromkeys(("ТСП", "ТСМ"), "0595"),
        }
        self.assertEqual(sum(len(codes.split()) for families in models.values() for codes in families.values()), 41)
        for number, families in models.items():
            for family, codes in families.items():
                prefixes = ("ТСП", "TSP", "TСП") if family == "ТСП" else ("ТСМ", "TCM", "TSM", "ТCМ")
                for code in codes.split():
                    for prefix in prefixes:
                        name = f"{prefix}-{code if prefix == family else code.replace('М', 'M')}"
                        with self.subTest(number=number, name=name):
                            self.assertEqual(rtd._modification(number, name, "", ""), (name, ""))
        for number, model in (("56560-14", "ТСП-04"), ("49258-12", "ТСМ-08"), ("32458-11", "ТСП-0193")):
            with self.subTest(number=number, model=model):
                value, issue = rtd._modification(number, model, "02", "Ex")
                self.assertEqual(value, "")
                for fragment in (number, model, "A27", "L27"):
                    self.assertIn(fragment, issue)

    def test_rtd_modifications_preserve_special_executions_and_alphabet(self):
        examples = (
            ("56560-14", "ТСП-0193", "01/8AL", "", "ТСП-0193-01/8AL"),
            ("56560-14", "ТСП-0193", "03AL/DS", "Ex", "ТСП-0193-03AL/DS-Ex"),
            ("56560-14", "ТСП-0193", "ПМУ", "", "ТСП-0193-ПМУ"),
            ("56560-14", "ТСП-0196", "07BUZ", "", "ТСП-0196-07BUZ"),
            ("56560-14", "ТСП-0196", "01БМ", "", "ТСП-0196-01БМ"),
            ("56560-14", "ТСП-0196", "12-1", "", "ТСП-0196-12-1"),
            ("56560-14", "ТСП-1193", "04М/М", "Ех", "ТСП-1193-04М/М-Ех"),
            ("56560-14", "ТСМ-1193", "М/М", "", "ТСМ-1193-М/М"),
            ("56560-14", "ТСП-1193", "ДЭП", "", "ТСП-1193-ДЭП"),
            ("56560-14", "ТСП-1393", "03БГ/М/М", "Ех", "ТСП-1393-03БГ/М/М-Ех"),
            ("49258-12", "ТСП-04", "02", "Ех", "ТСП-04-02-Ех"),
            ("32458-11", "ТСП-0595", "01", "", "ТСП-0595-01"),
            ("56560-14", "Tsp-0193m", " Нoв-12 / Xа-3 ", "eX", "Tsp-0193m-Нoв-12/Xа-3-eX"),
            ("56560-14", "ТСП-0193", "17М/РЭД", "Ex", "ТСП-0193-17М-Ex"),
            ("56560-14", "TSP-0193", "17M/РЭД", "", "TSP-0193-17M"),
            ("56560-14", "ТСМ-0193", "17М/РЭД", "", "ТСМ-0193-17М/РЭД"),
            ("56560-14", "ТСП-0193М", "17М/РЭД", "", "ТСП-0193М-17М/РЭД"),
        )
        for number, model, execution, ex, expected in examples:
            with self.subTest(model=model, execution=execution, ex=ex):
                self.assertEqual(rtd._modification(number, model, execution, ex), (expected, ""))
        for number, model in (("56560-14", "ТСП-0196"), ("49258-12", "ТСП-04"), ("32458-11", "ТСМ-0595")):
            for ex in ("", "Ex", "Ех"):
                with self.subTest(number=number, ex=ex):
                    self.assertEqual(rtd._modification(number, model, "", ex), ("-".join(filter(None, (model, ex))), ""))

    def test_rtd_exports_excel_type_and_interval_for_all_three_registrations(self):
        expected = (("56560-14", "ТСП-1195М", 7), ("49258-12", "ТСМ-07", 6), ("32458-11", "ТСП-0595", 9))
        schema = Schema()
        for old in (True, False):
            for number, model, interval in expected:
                with self.subTest(old=old, number=number):
                    def customize(book):
                        sheet = book["Таблицы"]
                        sheet["K27"], sheet["L27"], sheet["D27"] = interval, number, 250
                        sheet["B27"], sheet["C27"] = "ПМУ-4/aL", "Ех"

                    path = self.root / "Протокол.xlsx"
                    protocol = (fixture(path, path.stem, "0001b6", model=model, customize=customize) if old
                                else named_fixture(path, model=model, raw="0001b6", serials=("0001b6",), customize=customize))
                    self.assertEqual(protocol.reader, rtd.VERSION if old else rtd_v2.VERSION)
                    self.assertEqual(protocol.fields["type_number"].source, "Таблицы!L27")
                    self.assertEqual(protocol.fields["interval"].value, str(interval))
                    self.assertEqual(protocol.fields["interval"].source, "Таблицы!K27")
                    records = self.checked(protocol)
                    [(payload, _)] = format_packets(records, schema)
                    root, issues, _ = schema.inspect(payload)
                    self.assertFalse(issues)
                    for field, value in (("mitypeNumber", number), ("validDate", f"{2026 + interval}-01-14"),
                                         ("manufactureNum", "0001b6"), ("modification", f"{model}-ПМУ-4/aL-Ех")):
                        self.assertEqual(root.findtext(f".//{{{NS}}}{field}"), value)

    def test_rtd_missing_or_invalid_interval_does_not_get_a_default(self):
        for value in (None, "#REF!"):
            for old in (True, False):
                with self.subTest(value=value, old=old):
                    def customize(book):
                        book["Таблицы"]["K27"].value = value
                        book["Таблицы"]["L27"] = "49258-12"

                    path = self.root / "Интервал.xlsx"
                    protocol = (fixture(path, path.stem, "0001b6", model="ТСП-04", customize=customize) if old
                                else named_fixture(path, model="ТСП-04", customize=customize))
                    self.assertNotIn("valid_date", protocol.fields)
                    [record] = self.checked(protocol)
                    self.assertIn("интервал", " ".join(record.blockers))

    def test_protocol_readers_reject_cyrillic_in_input_and_saved_numbers(self):
        invalid = "0001В6-2"
        path = self.root / "Кириллица.xlsx"
        legacy = fixture(path, path.stem, invalid)
        self.assertIn(invalid, legacy.serial_issue)
        self.assertIn("кириллицу", legacy.serial_issue)
        self.assertNotEqual(legacy.instruments[0].serial, "0001B6-2")
        self.assertTrue(self.checked(legacy)[0].blockers)

        def legacy_range(book):
            book["Таблицы"]["D2"], book["Таблицы"]["G2"], book["Таблицы"]["I2"] = 1, "В6-2", "Да"

        legacy = fixture(path, path.stem, "001B6-2", customize=legacy_range)
        self.assertIn("001В6-2", legacy.serial_issue)
        for model in ("ТСП-0193", "ТПП-0392", "ТПР-0192"):
            for raw, code, serials in ((invalid, "", ("0001B6-2",)), ("0001-2", "В6", ("0001B6-2",)),
                                       ("0001B6-2", "", (invalid,))):
                with self.subTest(model=model, raw=raw, code=code, serials=serials):
                    protocol = named_fixture(path, model=model, raw=raw, code=code, serials=serials)
                    self.assertFalse(protocol.error)
                    self.assertIn(invalid, protocol.serial_issue)
                    self.assertIn("кириллицу", protocol.serial_issue)
                    self.assertIn(protocol.serial_issue, empty_protocol_issues(protocol, self.storage.laboratory(), {}))
                    with self.assertRaises(ValueError):
                        format_packets(self.checked(protocol), Schema())

    def test_cyrillic_in_saved_measurement_number_is_reported(self):
        for model, sheet, cell in (("ТСП-0193", "Данные", "G2"), ("ТПП-0392", "Таблицы", "A20"),
                                   ("ТПР-0192", "Отчёт", "E2364")):
            with self.subTest(model=model):
                def customize(book):
                    book[sheet][cell] = "0001В6"

                protocol = named_fixture(self.root / "Измерения.xlsx", model=model, customize=customize)
                issues = [protocol.serial_issue, *(issue for record in self.checked(protocol) for issue in record.blockers)]
                self.assertIn("0001В6» содержит кириллицу", " ".join(issues))

    def test_serial_alphabet_cannot_be_bypassed_at_xml_boundary(self):
        schema = Schema()
        path = self.root / "Испытание.xlsx"
        for model in (None, "ТСП-0193", "ТПП-0392", "ТПР-0192"):
            for field, invalid in (("serial", "0001В6"), ("raw", "0001В6"), ("serial", "0001B6_2")):
                with self.subTest(model=model, field=field, invalid=invalid):
                    protocol = (fixture(path, path.stem, "0001B6") if not model
                                else named_fixture(path, model=model, execution="02" if model == "ТПР-0192" else ""))
                    [record] = self.checked(protocol)
                    self.assertFalse(record.blockers)
                    setattr(record.instrument, field, invalid)
                    with self.assertRaisesRegex(ValueError, "заводской номер|Заводской номер"):
                        format_packets([record], schema)

        protocol = named_fixture(path)
        [record] = self.checked(protocol)
        record.instrument.serial = "0001В6"
        with patch("arshin_generator.arshin.validate_serial"):
            packets = format_packets([record], schema)
        output = self.root / "Неверный.xml"
        with self.assertRaisesRegex(ValueError, "0001В6» содержит кириллицу"):
            export(packets, schema, [output], self.storage, "Тест")
        self.assertFalse(output.exists())

    def test_named_readers_export_ranges_and_suffixes_with_original_case(self):
        serials = ("0001aB6-1", "0002aB6-1", "0004aB6-2")
        for model in ("ТСП-0193", "ТПП-0392", "ТПР-0192"):
            with self.subTest(model=model):
                protocol = named_fixture(self.root / "Партия.xlsx", model=model,
                                         raw="0001-1 — 0002-1; 0004-2", code="aB6", serials=serials,
                                         execution="02" if model == "ТПР-0192" else "")
                schema = Schema()
                [(payload, _)] = format_packets(self.checked(protocol), schema)
                root, issues, _ = schema.inspect(payload)
                self.assertFalse(issues)
                self.assertEqual(tuple(root.xpath(".//g:singleMI/g:manufactureNum/text()", namespaces={"g": NS})),
                                 serials)

    def test_rtd_distinguishes_measurement_and_conclusion_problems(self):
        cases = (
            ("Таблицы", "G36", None, "incomplete", "Не завершены измерения"),
            ("Таблицы", "H35", "-----", "incomplete", "Не завершены измерения"),
            ("Таблицы", "G35", "число", "invalid", "Некорректные результаты измерений"),
            ("Таблицы", "G35", "#DIV/0!", "invalid", "Некорректные результаты измерений"),
            ("Таблицы", "J37", -1, "invalid", "Некорректные результаты измерений"),
            ("Данные", "I3", None, "conclusion", "Не определено заключение"),
            ("Данные", "I3", "НЕ СООТВЕТСТВУЕТ", "conclusion", "Результаты измерений не соответствуют заключению"),
            ("Таблицы", "C19", None, "conclusion", "Не заполнено итоговое заключение"),
        )
        for modern in (False, True):
            for sheet, cell, value, kind, message in cases:
                with self.subTest(modern=modern, cell=cell, value=value):
                    def customize(book):
                        book[sheet][cell].value = value

                    path = self.root / "Измерения.xlsx"
                    protocol = (named_fixture(path, model="ТСП-0193", dual=True, customize=customize) if modern
                                else fixture(path, "Измерения", "001B6", dual=True, customize=customize))
                    self.assertEqual(protocol.reader, rtd_v2.VERSION if modern else rtd.VERSION)
                    records = self.checked(protocol)
                    self.assertEqual(records[0].instrument.problem_kind, kind)
                    self.assertTrue(any(message in issue for issue in records[0].data_issues))
                    with self.assertRaisesRegex(ValueError, "без блокирующих замечаний"):
                        format_packets(records, Schema())

    def test_rtd_one_point_ignores_unused_row_in_both_formats(self):
        def one_point(book):
            book["Таблицы"]["G27"] = "С"
            book["Таблицы"]["G36"] = "#REF!"
        path = self.root / "Точка.xlsx"
        for protocol in (fixture(path, "Точка", "001B6", customize=one_point),
                         named_fixture(path, model="ТСП-0193", customize=one_point)):
            with self.subTest(reader=protocol.reader):
                self.assertEqual(protocol.instruments[0].outcome, "pass")
                self.assertEqual(protocol.instruments[0].problem_kind, "")

    def test_legacy_exchange_marker_keeps_legacy_reader_and_pdf_adapter(self):
        from tests.test_workflow import RtdTemplateTests

        def legacy_exchange(book):
            tables, data = book["Таблицы"], book["Данные"]
            names(book, tables, {
                "Count": "J27", "Humidity": "B7", "Pressure": "B6", "Range": "I27", "Registry": "L27",
                "Temperature": "B5", "VerificationDate": "B24", "Voltage": "B8",
            }, {})
            names(book, data, {
                "ExchangeVersion": "AA1", "RecordId": "AA2", "JournalPath": "AA3", "JournalId": "AA4",
                "Number": "AA5", "Order": "AA6",
            }, {"ExchangeVersion": "NAMED_RANGES_V1", "Number": "Старый"})
            tables["I2"] = "Да"
            for row, start, end in ((2, 1, 2), (3, 3, 3), (4, 4, 4)):
                tables[f"D{row}"], tables[f"F{row}"], tables[f"G{row}"] = start, end, "B6"
            tables["B19"] = "№001B6-002B6, 003B6, 004B6"
            RtdTemplateTests.extended_layout(book, 1)

        p = fixture(self.root / "Старый.xlsx", "Старый", "001B6", count=4, sticker="", customize=legacy_exchange)
        self.assertEqual(p.reader, "rtd-v1")
        self.assertFalse(p.error or p.issues or p.serial_issue)
        self.assertEqual([i.serial for i in p.instruments], ["001B6", "002B6", "003B6", "004B6"])
        self.assertTrue(all(i.outcome == "pass" for i in p.instruments))
        reader = print_reader(p.path)
        self.assertIs(reader, rtd)
        self.assertIs(reader.prepare_pdf, prepare_pdf)

    def test_damaged_new_rtd_never_uses_legacy_adapter(self):
        signals = ("Protocol_FormatVersion", "Protocol_SerialInput", "Protocol_Serials", "AA13", "J2")

        def retain_signal(book, signal):
            for name in signals[:3]:
                if name != signal:
                    del book.defined_names[name]
            book["Данные"]["AA1"] = None
            book["Данные"]["AA13"] = "TSP_TSM_V99" if signal == "AA13" else None
            book["Таблицы"]["J2"] = "Код даты (при наличии)" if signal == "J2" else None

        for signal in signals:
            with self.subTest(signal=signal):
                p = named_fixture(self.root / f"{signal}.xlsx", model="ТСП-0193",
                                  customize=lambda book: retain_signal(book, signal))
                self.assertTrue(p.unsupported)
                self.assertEqual(p.reader, "")
                with self.assertRaisesRegex(PdfError, "Не удалось определить тип протокола"):
                    print_reader(p.path)

        valid = named_fixture(self.root / "Новый.xlsx", model="ТСП-0193")
        self.assertIs(print_reader(valid.path), rtd_v2)

    def test_new_rtd_requires_valid_marker_keeps_owner_and_checks_element_indexes(self):
        def malformed_marker(book):
            book["Данные"]["AA13"] = "TSP_TSM_V99"

        rejected = named_fixture(self.root / "Маркер.xlsx", model="ТСП-0193", customize=malformed_marker)
        self.assertTrue(rejected.unsupported)
        self.assertEqual(rejected.reader, "")
        valid = named_fixture(self.root / "Двойной.xlsx", model="ТСМ-0193", dual=True)
        self.assertEqual(valid.reader, "TSP_TSM_V2")
        self.assertEqual(valid.fields["owner"], Datum("Фактический владелец", "Таблицы!C6", "Фактический владелец"))
        self.assertEqual(len(valid.instruments), 1)
        self.assertEqual([reading.index for reading in valid.instruments[0].elements], [1, 2])
        self.assertFalse(self.checked(valid)[0].blockers)
        bad = named_fixture(self.root / "ЧЭ.xlsx", model="ТСП-0193", dual=True,
                            customize=lambda b: b["Данные"].__setitem__("C3", 1))
        self.assertTrue(bad.issues)
        self.assertIn("Не удалось сопоставить номера", bad.issues[0])
        extra = named_fixture(self.root / "Резерв.xlsx", model="ТСП-0193",
                              customize=lambda b: b["Таблицы"].__setitem__("G37", 100))
        self.assertIn("Есть измерение вне списка партии (Таблицы, G37). Проверьте количество приборов.", extra.issues)

    def test_serials_cache_tail_count_owner_and_error_cells(self):
        for address, value in (("P6", "0002B6"), ("P2", 2), ("P106", False)):
            bad = named_fixture(self.root / f"{address}.xlsx",
                                customize=lambda book: book["Таблицы"].__setitem__(address, value))
            self.assertTrue(bad.serial_issue)
            self.assertFalse(bad.instruments)
        missing = named_fixture(self.root / "Владелец.xlsx",
                                customize=lambda b: b["Таблицы"].__setitem__("E5", None))
        self.assertIn("Не указан владелец СИ (Таблицы, E5).", " ".join(self.checked(missing)[0].blockers))
        error = named_fixture(self.root / "Ошибка.xlsx", customize=lambda b: b["Таблицы"].__setitem__("D11", "#REF!"))
        self.assertIn("Исправьте ошибку Excel в ячейке D11 на листе «Таблицы».", error.issues)

        def relocated_owner(book):
            book.defined_names["Protocol_Owner"].attr_text = "'Таблицы'!$N$5"
            book["Таблицы"]["N5"] = "Владелец из именованного диапазона"

        moved = named_fixture(self.root / "Именованный.xlsx", customize=relocated_owner)
        self.assertEqual(moved.fields["owner"].value, "Владелец из именованного диапазона")
        self.assertEqual(moved.fields["owner"].source, "Таблицы!N5")

    def test_owner_is_required_and_only_comes_from_excel(self):
        for model, address in (("ТСП-0193", "C6"), ("ТПП-0392", "E5")):
            for value in (None, "  \xa0 ", "-", "— ‑", "#REF!"):
                with self.subTest(model=model, owner=value):
                    p = named_fixture(self.root / f"{model}.xlsx", model=model,
                                      customize=lambda b: b["Таблицы"].__setitem__(address, value))
                    self.storage.save_confirmation("protocol", protocol_key(p), {"owner": "Прежний владелец"},
                                                   "Тест", "Тест")
                    results = check([p], self.storage.confirmations(), self.storage.entries(),
                                    laboratory={**self.storage.laboratory(), "owner": "ООО «ЧТП»"})
                    self.assertFalse(results[0].value("owner"))
                    self.assertEqual(results[0].blockers, (f"Не указан владелец СИ (Таблицы, {address}).",))
                    with self.assertRaisesRegex(ValueError, "блокирующих замечаний"):
                        format_packets(results, Schema())

    def test_journal_number_accepts_filename_separator_but_checks_number(self):
        for model, sheet, address in (("ТСМ-0193", "Данные", "AA5"), ("ТПР-0192", "Таблицы", "P114")):
            for number, matches in (("П-Т1-з2-1331/26", True), ("П‑Т1-з2-1331 — 26", True),
                                    ("П-Т1-з2-1330/26", False), ("П-Т1-з2-1331/25", False)):
                with self.subTest(model=model, number=number):
                    p = named_fixture(self.root / "П-Т1-з2-1331-26.xlsx", model=model,
                                      customize=lambda b: b[sheet].__setitem__(address, number))
                    self.assertEqual(p.number, "П-Т1-з2-1331-26")
                    self.assertEqual(not p.issues, matches)
                    if not matches:
                        self.assertIn("Номер протокола отличается от номера в журнале.", p.issues[0])

    def test_tpp_tpr_modifications_and_only_active_measurements(self):
        for model, execution, points, primary in (
            ("ТПП-0392", "", 1, True), ("ТПП-0192", "01М", 3, True), ("ТПП-0192А1", "01/БК", 2, True),
            ("ТПР-0192", "02", 10, False),
        ):
            with self.subTest(model=model, points=points):
                p = named_fixture(self.root / f"{model}-{points}.xlsx", model=model, execution=execution,
                                  points=points, primary=primary)
                self.assertEqual(p.reader, "TPP_TPR_V1")
                self.assertEqual(p.fields["modification"].value, "-".join(filter(None, (model, execution))))
                self.assertEqual(p.fields["owner"].source, "Таблицы!E5")
                self.assertNotIn("other", p.fields)
                self.assertEqual(len(p.instruments[0].elements[0].measurements[0]), points)
                self.assertFalse(p.instruments[0].problem)
                self.assertEqual(p.instruments[0].outcome, "pass")
                self.assertFalse(p.issues)

    def test_individual_and_general_conclusions_and_stability(self):
        def changed(sheet, address, value):
            return lambda book: book[sheet].__setitem__(address, value)

        for address, value, message in (("F21", None, "не завершены измерения"), ("H21", 0.2, "проверки нестабильности"),
                                         ("L20", None, "проверки нестабильности"), ("D10", "Не годен", "расходятся")):
            p = named_fixture(self.root / f"{address}.xlsx", customize=changed("Таблицы", address, value))
            issues = " ".join(self.checked(p)[0].blockers).casefold()
            self.assertIn(message, issues)
        periodic = named_fixture(self.root / "Заключение.xlsx", primary=False,
                                 customize=changed("Таблицы", "H21", 0.2))
        self.assertIn("Результаты измерений не соответствуют заключению", periodic.instruments[0].problem)
        primary = named_fixture(self.root / "Разные точки.xlsx", primary=True,
                                customize=lambda b: [b["Таблицы"].__setitem__(c, v)
                                                     for c, v in (("B21", 900), ("L20", "–"), ("M20", "–"))])
        self.assertEqual(primary.instruments[0].outcome, "pass")

        def failed_stability(book):
            tables, report = book["Таблицы"], book["Отчёт"]
            tables["H20"], tables["H21"], tables["L20"] = -0.07, 0.07, 0.14
            tables["D10"] = "Не годен"
            report["A635"] = "Заключение: СИ не годны к применению."
            report["H2364"] = "Не удовлетворяет заданному классу допуска"

        failed = named_fixture(self.root / "Нестабильность.xlsx", customize=failed_stability)
        self.assertEqual(failed.instruments[0].outcome, "fail")
        self.assertFalse(failed.issues)
        self.assertIn("Укажите причину непригодности", " ".join(self.checked(failed)[0].blockers))

    def test_equipment_family_and_registry_number(self):
        def mark(book, identifier, label):
            for cell, value in zip("ABCD", (identifier, label, "001", "Эталон")):
                book["Оборудование"][f"{cell}2"] = value

        for model, identifier, label, correct in (
            ("ТПП-0392", "1442.1", "ППО", True), ("ТПР-0192", "41201-77", "ПРО", True),
            ("ТПП-0392", "41201-77", "СИ", False), ("ТПР-0192", "1442.1", "ППО", False),
        ):
            with self.subTest(model=model, identifier=identifier):
                p = named_fixture(self.root / "Эталон.xlsx", model=model,
                                  customize=lambda b: mark(b, identifier, label))
                self.assertEqual(not p.issues, correct)
                if not correct:
                    self.assertIn(f"Для {model[:3]} нельзя использовать эталон "
                                  f"{'ПРО' if model.startswith('ТПП') else 'ППО'}.", p.issues)
        p = named_fixture(self.root / "Тип.xlsx",
                          customize=lambda b: b["Таблицы"].__setitem__("K3", "12345-12"))
        self.assertIn("32632-11", p.modification_issue)

    def test_mixed_xml_packet_sizes_and_old_confirmation(self):
        old = fixture(self.root / "Старый.xlsx", "Старый", "999B6", count=250, sticker="")
        self.assertEqual(old.reader, "rtd-v1")
        self.storage.save_confirmation(YEAR_SCOPE, protocol_key(old), {"manufacture_year": "2025"}, "Тест", "Тест")
        rtd = named_fixture(self.root / "ТСП.xlsx", model="ТСП-0193", dual=True, raw="0001–0500", code="B6",
                            serials=tuple(f"{i:04d}B6" for i in range(1, 501)))
        tpp = named_fixture(self.root / "ТПП.xlsx", raw="0001j7-1, 0002–0100j7",
                            serials=("0001j7-1", *(f"{i:04d}j7" for i in range(2, 101))))
        for protocol in (old, rtd, tpp):
            for key in ("additional", "structure", "brief"):
                protocol.fields[key] = Datum("П" * 1000, "Испытание размера")
        original = {p.path: sha256(p.path.read_bytes()).digest() for p in (old, rtd, tpp)}
        results = self.checked(old, rtd, tpp)
        self.assertEqual(len(results), 850)
        self.assertEqual(results[0].value("manufacture_year"), "2025")
        self.assertTrue(all(not r.blockers for r in results), [r.blockers for r in results if r.blockers][:3])
        schema = Schema()
        packets = format_packets(results, schema)
        self.assertGreater(len(packets), 1)
        self.assertTrue(all(len(payload) <= TARGET_BYTES < PORTAL_BYTES for payload, _ in packets))
        paths = split_paths(self.root, "Смешанный", len(packets))
        export(packets, schema, paths, self.storage, "Тест")
        numbers = []
        for path in paths:
            root, issues, _ = schema.inspect(path.read_bytes())
            self.assertFalse(issues)
            numbers.extend(root.xpath("g:result/g:miInfo/g:singleMI/g:manufactureNum/text()", namespaces={"g": NS}))
            self.assertIn("Фактический владелец", [node.text for node in root.findall(f".//{{{NS}}}miOwner")])
        self.assertEqual(numbers, [r.instrument.serial for r in results])
        history, _ = self.storage.export_page()
        self.assertEqual(history[0]["instruments"], 850)
        self.assertEqual(history[0]["protocols"], 3)
        self.assertTrue(self.storage.laboratory())
        self.assertEqual(original, {path: sha256(path.read_bytes()).digest() for path in original})

    def test_pdf_routing_checks_new_versions_and_preserves_input(self):
        paths = [named_fixture(self.root / "ТСП.xlsx", model="ТСП-0193").path,
                 named_fixture(self.root / "ТПР.xlsx", model="ТПР-0192").path]
        before = [path.read_bytes() for path in paths]
        jobs = plan_pdf(paths, self.root)
        self.assertEqual([job.source for job in jobs], paths)
        self.assertEqual([path.read_bytes() for path in paths], before)


class NamedPrintTests(unittest.TestCase):
    def test_tpp_print_layout_keeps_only_active_ranges_including_signature(self):
        for kind in ("первичной", "периодической"):
            with self.subTest(kind=kind):
                book, report, catalog = Mock(), Mock(), Mock()
                book.Worksheets.side_effect = {"Отчёт": report, "Оборудование": catalog}.__getitem__
                numbers = (("001A6",), ("002A6",)) + ((None,),) * 98
                values = {"DisplayNumber": "Партия", "SerialInput": "001–002A6", "DateCode": "", "SerialCount": 2,
                          "SerialsValid": True, "Serials": numbers, "Count": 2, "PointCount": 3, "VerificationKind": kind}
                book.Names.side_effect = lambda name: SimpleNamespace(
                    RefersToRange=SimpleNamespace(Value2=values[name.removeprefix("Protocol_")]))
                catalog.Range.return_value.Value2 = (("+", 1),)
                cell_values = {"A17": "Протокол № Партия", "A646": "Приложение № Партия", "B657": "Зав. №",
                               "B2362": "Заключение", "E2364:E2463": numbers, "H20": "001–002A6"}
                ranges = {}
                report.Range.side_effect = lambda key: ranges.setdefault(key, Mock(Value2=cell_values.get(key), Width=300))
                rows = {}
                report.Rows.side_effect = lambda key: rows.setdefault(key, Mock(Height=40))
                report.ProtectContents = True
                report.HPageBreaks.Count = 0
                self.assertEqual(prepare_tpp(book, Path("Партия.xlsm")), ("Отчёт",))
                report.Unprotect.assert_called_once_with()
                self.assertEqual(report.PageSetup.PrintArea, "$A$1:$Z$2467")
                self.assertEqual(report.PageSetup.PaperSize, 9)
                self.assertFalse(rows["659:661"].Hidden)
                self.assertFalse(rows["671:673"].Hidden)
                self.assertFalse(rows["2464:2467"].Hidden)
                self.assertEqual("1857:1861" in rows, kind == "первичной")

    def test_rtd_v2_print_rejects_bad_cache_before_modifying_report(self):
        book, report = Mock(), Mock()
        book.Worksheets.side_effect = {"Отчёт": report, "Оборудование": Mock(), "Таблицы": Mock()}.__getitem__
        values = {"DisplayNumber": "Партия", "SerialInput": "001", "DateCode": "", "SerialCount": 1,
                  "SerialsValid": True, "Serials": (("002",),) + ((None,),) * 499, "Count": 1}
        book.Names.side_effect = lambda name: SimpleNamespace(
            RefersToRange=SimpleNamespace(Value2=values[name.removeprefix("Protocol_")]))
        report.Range.return_value.Value2 = "Протокол № Партия"
        with self.assertRaisesRegex(PdfError, "заводские номера различаются"):
            prepare_pdf_v2(book, Path("Партия.xlsm"))
        report.Unprotect.assert_not_called()
        report.Rows.assert_not_called()
