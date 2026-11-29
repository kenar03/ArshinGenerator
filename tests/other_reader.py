from openpyxl import Workbook

from arshin_generator.domain import Datum, Equipment, Instrument


CELLS = {
    "type_number": ("A7", "34039-07"), "owner": ("F4", "Лаборатория"),
    "verification_date": ("B8", "2026-01-15"), "verification_type": ("B9", "2"),
    "valid_date": ("B10", "2027-01-14"), "modification": ("F8", "Тест-М"),
    "method": ("F11", "Методика поверки"), "metrologist": ("F12", "Иванов И.И."),
    "temperature": ("C19", "20 °C"), "pressure": ("C20", "100 кПа"), "humidity": ("C21", "50 %"),
    "sign_pass": ("H14", True), "sign_mi": ("H15", False),
}


class OtherReader:
    VERSION = "test-other"
    DISPLAY_NAME = "Другой тип"

    @staticmethod
    def matches(book):
        return "Карточка" in book.sheetnames

    @staticmethod
    def read(book, protocol):
        card = book["Карточка"]
        protocol.number = card["C4"].value
        protocol.declared = 1
        for name, (cell, _) in CELLS.items():
            protocol.fields[name] = Datum(card[cell].value, f"Карточка!{cell}")
        serial = card["E9"].value
        protocol.instruments.append(Instrument(serial, serial, "Карточка!E9", outcome="pass"))
        protocol.equipment.append(Equipment("СИ", "Карточка!A12", "10000-10", "001", "СИ",
                                            category="mis", type_number="10000-10"))

    @staticmethod
    def prepare_pdf(book, source):
        return "Лист печати", "Приложение"


def write_other_book(path, *, owner="Лаборатория"):
    book = Workbook()
    book.active.title = "Карточка"
    book.active["C4"] = "Протокол 45"
    book.active["E9"] = "00018Z"
    for name, (cell, value) in CELLS.items():
        book.active[cell] = owner if name == "owner" else value
    book.create_sheet("Лист печати")
    book.create_sheet("Приложение")
    book.save(path)
    book.close()
