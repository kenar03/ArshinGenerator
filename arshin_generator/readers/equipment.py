import logging

from ..domain import Equipment
from ..public_registry import TYPE_NUMBER
from .named_protocol import text


EQUIPMENT_CATEGORIES = {"си": "mis", "г/р": "mis", "эталон": "mieta", "фиф": "mieta", "фиф без №": "mieta"}


def equipment_item(protocol, description, source, fields, category_cells, *, modern=False):
    local_id, factory, name, kind = fields
    categories = {"си": "mis", "эталон": "mieta"} if modern else EQUIPMENT_CATEGORIES
    category = categories.get(kind, "mieta" if not modern and kind.startswith("фиф без") else "")
    type_number, registration, input_issue = "", "", ""
    if not category:
        input_issue = f"Для средства «{name or description}» не указан допустимый тип прибора. Проверьте {category_cells}."
    elif category == "mis" or TYPE_NUMBER.fullmatch(local_id):
        type_number = local_id
    else:
        registration = local_id
    if input_issue:
        protocol.issues.append(input_issue)
    return Equipment(description, source, local_id, factory, name, category=category, type_number=type_number,
                     registration=registration, input_issue=input_issue)


def catalog_fields(row):
    number, name, factory, kind = (text(value) for value in row[:4])
    return number, factory, name, " ".join(kind.casefold().split())


def marked_equipment(protocol, catalog, *, strict=False):
    result = []
    for r, row in enumerate(catalog[2:], 2):
        flag = text(row[5])
        if flag != "+":
            if strict and flag:
                protocol.issues.append(f"Проверьте отметку об использовании в Оборудование!F{r}.")
            continue
        fields = catalog_fields(row)
        if not any(fields):
            if strict:
                protocol.issues.append(f"Заполните реквизиты выбранного средства поверки (Оборудование, строка {r}).")
            continue
        number, factory, name, _ = fields
        description = f"{number} {name} № {factory}" if number and name and factory else name or number or f"Строка {r}"
        source = f"Оборудование!A{r}:D{r}"
        errors = [f"Оборудование!{column}{r}" for column, value in zip("ABCD", row[:4])
                  if text(value).startswith("#")]
        if errors:
            logging.info("Протокол [%s]: ошибки Excel в %s.", protocol.digest[:12], ", ".join(errors))
            protocol.issues.append(f"Исправьте ошибки Excel в реквизитах средства поверки (Оборудование, строка {r}).")
        result.append(equipment_item(protocol, description, source, fields, f"Оборудование!D{r}", modern=True))
    return result
