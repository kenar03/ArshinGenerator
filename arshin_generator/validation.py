from collections import Counter
from dataclasses import dataclass, field, replace
import re

from .confirmations import get_confirmation, manufacture_year
from .domain import Datum, Protocol, RegistryEntry, Result, duplicate_serials
from .laboratory import LABORATORY_DEFAULTS, apply_defaults
from .normalization import metrologist, validate_serial
from .public_registry import TYPE_NUMBER
from .registry import equipment_diagnostic, has_registry_identity, iso_date, lookup_key, resolve_many

RULES = "2.6.0"
INVALID_STICKER = "Указанный номер наклейки должен содержать не более 128 символов, допустимых в XML."
INVALID_YEAR = "Год изготовления должен состоять из четырёх цифр и не превышать год поверки."
XML_FORBIDDEN = re.compile(r"[\x00-\x08\x0b\x0c\x0e-\x1f\ud800-\udfff\ufffe\uffff]")
LABELS = {
    "type_number": "Регистрационный номер типа",
    "verification_date": "Дата поверки",
    "temperature": "Температура",
    "pressure": "Атмосферное давление",
    "humidity": "Относительная влажность",
    "modification": "Модификация",
    "owner": "Владелец СИ",
    "method": "Методика поверки",
    "metrologist": "Поверитель",
    "other": "Другие факторы",
    "structure": "Состав СИ",
    "brief": "Характеристика сокращённого объёма",
    "additional": "Прочие сведения",
    "reasons": "Причина непригодности",
}


def location(datum):
    if not datum or not datum.source:
        return ""
    sheet, _, cell = datum.source.partition("!")
    if sheet and re.fullmatch(r"[A-Z]+[0-9]+", cell):
        return f" Проверьте лист «{sheet}», ячейку {cell}."
    return ""


def registry_inputs(protocol):
    if protocol.error or not protocol.reader:
        return "", None
    number = protocol.fields.get("type_number", Datum(None, "")).value
    when = iso_date(protocol.fields.get("verification_date", Datum(None, "")).value)
    return (number if isinstance(number, str) and TYPE_NUMBER.fullmatch(number) else ""), when


@dataclass
class RegistryAssessment:
    equipment: list[RegistryEntry] = field(default_factory=list)
    resolutions: dict = field(default_factory=dict)
    equipment_states: dict = field(default_factory=dict)
    equipment_issues: tuple[str, ...] = ()
    issues: tuple[str, ...] = ()
    notices: tuple[str, ...] = ()
    pending: bool = False
    retryable: bool = False

    def apply(self, records):
        return [replace(record, equipment=self.equipment, equipment_resolutions=self.resolutions,
                        equipment_issues=self.equipment_issues, registry_issues=self.issues,
                        registry_pending=self.pending) for record in records]


def assess_registry(protocol, registry, lookups, *, require_public=True, types=None):
    if protocol.error or not protocol.reader:
        return RegistryAssessment(notices=("Проверка ФИФ ОЕИ невозможна: книга не прочитана или её формат не распознан.",),
                                  pending=True)
    number, when = registry_inputs(protocol)
    assessment = RegistryAssessment()
    notices, issues, equipment_issues = [], [], []
    if types is not None:
        if not number:
            notices.append("Тип СИ не проверен: нужен корректный регистрационный номер из Excel.")
        elif (lookup := types.get(number)) is None:
            notices.append(f"Нужна актуальная проверка типа СИ «{number}».")
        elif lookup.retryable:
            assessment.retryable = True
            notices.append(lookup.issue)
        elif not lookup.title:
            issues.append(lookup.issue + location(protocol.fields.get("type_number")))

    unavailable = Counter()
    for item in protocol.equipment:
        if not has_registry_identity(item):
            assessment.equipment_states[item] = "Нет корректных реквизитов"
            continue
        if when is None:
            assessment.equipment_states[item] = "Нет корректной даты"
            continue
        online = lookups.get(lookup_key(item, when.isoformat()))
        if require_public and (online is None or online.retryable):
            if online is None:
                assessment.equipment_states[item] = "Не проверено"
            else:
                assessment.equipment_states[item] = ("Проверка отложена" if online.state == "paused" else
                                                      "Не удалось проверить")
                assessment.retryable = True
                unavailable[online.message] += 1
            continue
        entries, error = resolve_many(item, registry, when, online, require_public=require_public)
        assessment.resolutions[item] = tuple(entries)
        if entries:
            assessment.equipment.extend(entries)
            assessment.equipment_states[item] = "Проверено"
        else:
            equipment_issues.append(equipment_diagnostic(item, error or "Не удалось подтвердить сведения"))
            state = online.state if online else ""
            assessment.equipment_states[item] = {"expired": "Срок истёк", "missing": "Нет записи"}.get(
                state, "Не подтверждено")

    states = assessment.equipment_states.values()
    if require_public:
        if not protocol.equipment:
            notices.append("Средства поверки не проверены: в протоколе нет перечня.")
        if "Нет корректных реквизитов" in states:
            notices.append("Средства с неверными или неполными реквизитами не проверены. См. замечания к Excel.")
        if "Нет корректной даты" in states:
            notices.append("Средства поверки не проверены: нужна корректная дата поверки из Excel.")
        if "Не проверено" in states:
            notices.append("Нужна актуальная проверка сведений о средствах поверки.")
        for reason, count in unavailable.items():
            notices.append(f"Средства поверки ({count}): {reason.rstrip('.')}.")

    identities = [
        (e.category, e.type_number, e.registry_serial, e.identity_kind) if e.category == "mis"
        else (e.category, e.identifier) for e in assessment.equipment
    ]
    if len(set(identities)) != len(identities):
        issues.append("Несколько средств поверки сопоставлены с одной записью реестра.")
    assessment.equipment_issues = tuple(dict.fromkeys(equipment_issues))
    assessment.issues = tuple(dict.fromkeys([*issues, *equipment_issues]))
    assessment.notices = tuple(dict.fromkeys(notices))
    assessment.pending = bool(assessment.notices)
    return assessment


def _prepare(protocol, laboratory, confirmations):
    fields = protocol.fields.copy()
    # Settings replace an older per-protocol entry only when a laboratory value was actually supplied.
    apply_defaults(fields, laboratory)
    previous = get_confirmation(confirmations, "protocol", protocol)
    legacy = {}
    if previous:
        legacy = {key: value for key, value in previous[0].items() if key not in laboratory}
        apply_defaults(fields, legacy, source="Реквизиты лаборатории, сохранённые для протокола")
    apply_defaults(fields, {key: value for key, value in LABORATORY_DEFAULTS.items()
                            if key not in laboratory and key not in legacy}, source="Значение по умолчанию")
    issues = [protocol.serial_issue] if protocol.serial_issue else []
    issues.extend(protocol.issues)
    year = manufacture_year(protocol, confirmations)
    fields["manufacture_year"] = year
    if not valid_manufacture_year(year.value, iso_date(fields.get("verification_date", Datum(None, "")).value)):
        issues.append(INVALID_YEAR + " Проверьте год партии в просмотре протокола.")

    def field(name):
        return fields.get(name, Datum(None, ""))

    def issue(name, message):
        issues.append(message + location(protocol.fields.get(name)))

    for key in ("temperature", "pressure", "humidity"):
        if not field(key).value:
            issue(key, f"Заполните поле «{LABELS[key]}».")
    number = field("type_number").value
    valid_number = isinstance(number, str) and bool(TYPE_NUMBER.fullmatch(number))
    if not valid_number:
        raw = field("type_number").raw or number
        issue("type_number", f"Регистрационный номер типа СИ «{raw}» имеет неверный формат."
              if raw else "Укажите регистрационный номер типа СИ.")
    if not iso_date(field("verification_date").value):
        issue("verification_date", "Укажите корректную дату поверки.")
    if field("verification_type").value not in {"1", "2"}:
        issue("verification_type", "Укажите первичную или периодическую поверку." if field("verification_type").raw
              else "Не указан вид поверки.")
    if protocol.modification_issue:
        issues.append(protocol.modification_issue)
    elif valid_number and not field("modification").value:
        issue("modification", "Не удалось определить модификацию по данным протокола.")
    if not field("owner").value:
        owner = field("owner")
        sheet, _, cell = owner.source.partition("!")
        hint = f" ({sheet}, {cell})" if re.fullmatch(r"[A-Z]+[0-9]+", cell) else ""
        issues.append(f"Не указан владелец СИ{hint}.")
    if not field("method").value:
        issue("method", "Не указана методика поверки.")
    try:
        name = field("metrologist")
        fields["metrologist"] = Datum(metrologist(str(name.value or "")), name.source, name.raw)
    except ValueError:
        issue("metrologist", "Проверьте поверителя в формате «Фамилия И.О.».")
    if not re.fullmatch(r"[А-Я]{1,3}", str(field("sign_cipher").value or "")):
        issues.append("Укажите шифр знака поверки в настройках.")
    if type(field("calibration").value) is not bool:
        issues.append("Укажите в настройках, используются ли результаты калибровки.")
    if not protocol.equipment:
        if field("equipment_list").source.startswith("Оборудование!"):
            issues.append("Не выбраны средства поверки. Отметьте их знаком «+» на листе «Оборудование».")
        else:
            issue("equipment_list", "В протоколе не указаны средства поверки.")
    for item in protocol.equipment:
        if not has_registry_identity(item):
            issues.append(item.input_issue or
                          f"Уточните реквизиты средства «{item.name or item.description}». Проверьте {item.source}.")
    for key, limit in {
        "type_number": 32, "modification": 128, "owner": 512, "method": 128,
        "metrologist": 128, "temperature": 128, "pressure": 128, "humidity": 128,
        "other": 128, "structure": 1024, "brief": 1024, "additional": 1024, "reasons": 1024,
    }.items():
        value = str(field(key).value or "")
        if len(value) > limit:
            issue(key, f"Сократите поле «{LABELS[key]}» до {limit} символов.")
        if XML_FORBIDDEN.search(value):
            issue(key, f"Удалите недопустимые символы из поля «{LABELS[key]}».")
    return fields, issues


def empty_protocol_issues(protocol, laboratory, confirmations):
    if protocol.error:
        return (protocol.error,)
    _, issues = _prepare(protocol, laboratory, confirmations)
    hint = protocol.measurement_hint or "Проверьте и сохраните книгу в Excel."
    return tuple(dict.fromkeys([*issues, f"Нет результатов измерений. {hint}"]))


def valid_sticker(value) -> bool:
    number = str(value or "").strip()
    return len(number) <= 128 and not XML_FORBIDDEN.search(number)


def valid_manufacture_year(value, when) -> bool:
    if value in (None, ""):
        return True
    year = str(value)
    return bool(re.fullmatch(r"[0-9]{4}", year) and int(year) > 0 and (when is None or int(year) <= when.year))


def check(protocols: list[Protocol], confirmations: dict, registry: list[RegistryEntry],
          lookups: dict | None = None, *, laboratory=None, check_registry=True,
          require_public=False) -> list[Result]:
    results = []
    lookups = lookups or {}
    for protocol in protocols:
        if protocol.error or not protocol.instruments:
            continue
        shared, issues = _prepare(protocol, laboratory or {}, confirmations)
        repeated = duplicate_serials(protocol.instruments)
        if repeated and "Повтор заводского номера" not in protocol.serial_issue:
            numbers = ", ".join(repeated[:8]) + (f" и ещё {len(repeated) - 8}" if len(repeated) > 8 else "")
            issues.append(f"Повтор заводского номера в одном протоколе: {numbers}. Исправьте список номеров в Excel.")
        when = iso_date(shared.get("verification_date", Datum(None, "")).value)

        failing = sum(item.outcome == "fail" for item in protocol.instruments)
        all_passed = all(item.outcome == "pass" for item in protocol.instruments)
        if failing > 1:
            issues.append("Причина непригодности нужна для каждого из нескольких СИ." + location(protocol.fields.get("reasons")))
        if all_passed and shared.get("reasons") and shared["reasons"].value:
            issues.append("При положительном результате указана причина непригодности." + location(shared["reasons"]))
        shared_issues = tuple(dict.fromkeys(issues))
        batch = []
        for instrument in protocol.instruments:
            fields = shared.copy()
            fields["manufacture_year"] = manufacture_year(protocol, confirmations, instrument)
            fields["outcome"] = Datum(instrument.outcome, instrument.source, protocol.evidence)
            if instrument.outcome != "fail" or failing != 1:
                fields.pop("reasons", None)
            if protocol.declared != 1:
                sticker = fields.pop("sticker", None)
                previous = get_confirmation(confirmations, "instrument", protocol, instrument) if sticker and sticker.value else None
                if previous and previous[0].get("sticker") == sticker.value:
                    fields["sticker"] = Datum(sticker.value, f"{sticker.source} · сохранена привязка к номеру СИ",
                                             sticker.raw)
            result = Result(protocol, instrument, fields, shared_issues=shared_issues)
            if fields["manufacture_year"] != shared["manufacture_year"] and not valid_manufacture_year(
                result.value("manufacture_year"), when
            ):
                result.issues.append(INVALID_YEAR + " Проверьте год прибора в просмотре протокола.")
            if instrument.problem:
                result.issues.append(instrument.problem)
            elif not instrument.outcome:
                hint = protocol.measurement_hint or "Проверьте и сохраните книгу в Excel."
                result.issues.append(f"Не завершены измерения. {hint}")
                result.incomplete_measurements = True
            if not instrument.serial:
                result.issues.append("Не найден заводской номер. Проверьте список номеров в Excel.")
            elif not protocol.serial_issue:
                try:
                    validate_serial(instrument.serial, raw=instrument.raw)
                except ValueError as exc:
                    result.issues.append(str(exc))
            _check_fields(result, failing)
            batch.append(result)

        batch_sticker = shared.get("sticker")
        if protocol.declared != 1 and batch_sticker and batch_sticker.value and (
            any(result.value("outcome") == "pass" for result in batch)
            and not any(result.value("sticker") for result in batch if result.value("outcome") == "pass")
        ):
            for result in batch:
                result.issues.append("Один номер наклейки указан на партию приборов." + location(batch_sticker))
        if check_registry:
            batch = assess_registry(protocol, registry, lookups, require_public=require_public).apply(batch)
        results.extend(batch)

    stickers = Counter(result.value("sticker") for result in results
                       if result.value("outcome") == "pass" and result.value("sticker"))
    for result in results:
        if result.value("outcome") == "pass" and stickers[result.value("sticker")] > 1:
            result.issues.append("Один номер наклейки указан у нескольких результатов.")
    return results


def _check_fields(result, failing):
    value = result.value
    if value("outcome") == "pass":
        if not valid_sticker(value("sticker")):
            result.issues.append(INVALID_STICKER + location(result.fields.get("sticker")))
        for key, title in (("sign_pass", "в паспорте"), ("sign_mi", "на приборе")):
            if type(value(key)) is not bool:
                result.issues.append(f"Укажите наличие знака {title}." + location(result.fields.get(key)))
        if value("valid_date"):
            end, start = iso_date(value("valid_date")), iso_date(value("verification_date"))
            if not end or (start and end < start):
                result.issues.append("Дата окончания должна быть корректной и не раньше даты поверки.")
    elif value("outcome") == "fail" and not value("reasons") and failing == 1:
        result.issues.append("Укажите причину непригодности." + location(result.protocol.fields.get("reasons")))
