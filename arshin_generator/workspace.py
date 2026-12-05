from collections import defaultdict
from dataclasses import dataclass, field
import json
from pathlib import Path
from uuid import UUID, uuid4

from .domain import Protocol, Result
from .registry import has_registry_identity, lookup_key
from .source_files import absolute_path
from .validation import RegistryAssessment, assess_registry, check, empty_protocol_issues, registry_inputs


SESSION_SETTING = "working_session"
SESSION_VERSION = 1
RESTORED_PROTOCOL_HINT = "Данные ещё не прочитаны в этом сеансе. Нажмите «Перепроверить»."


def registry_requirements(protocols):
    requests, numbers = {}, set()
    for protocol in protocols:
        number, when = registry_inputs(protocol)
        if number:
            numbers.add(number)
        if when:
            day = when.isoformat()
            requests.update((lookup_key(item, day), (item, when)) for item in protocol.equipment
                            if has_registry_identity(item))
    return requests, numbers


@dataclass
class Workspace:
    title: str
    id: str = field(default_factory=lambda: uuid4().hex)
    protocols: list[Protocol] = field(default_factory=list)
    marks: set[Path] = field(default_factory=set)
    selected: Path | None = None
    scroll: tuple[int, int] = (0, 0)
    notice: str = ""
    journal_report: tuple | None = None
    saved_output: tuple[Path, str] | None = None
    output_result: str = ""
    query: str = ""
    status_filter: str = ""
    sort_column: int | None = None
    sort_descending: bool = False
    search_index: dict[int, tuple[Protocol, str]] = field(default_factory=dict, repr=False)
    file_issues: dict = field(default_factory=dict)
    results: list[Result] = field(default_factory=list)
    local_group: dict = field(default_factory=dict)
    group: dict = field(default_factory=dict)
    source_issues: dict = field(default_factory=dict)
    registry_assessments: dict = field(default_factory=dict)
    requests: dict = field(default_factory=dict)
    type_numbers: set[str] = field(default_factory=set)
    lookups: dict = field(default_factory=dict)
    type_lookups: dict = field(default_factory=dict)

    def prepare(self, confirmations, entries, laboratory):
        if self.search_index:
            retained = {id(protocol) for protocol in self.protocols}
            self.search_index = {key: value for key, value in self.search_index.items() if key in retained}
        records = check(self.protocols, confirmations, entries, laboratory=laboratory, check_registry=False)
        self.local_group = defaultdict(list)
        for record in records:
            self.local_group[id(record.protocol)].append(record)
        self.source_issues = {id(p): ((RESTORED_PROTOCOL_HINT,) if p.restore_pending else
                                     empty_protocol_issues(p, laboratory, confirmations))
                              for p in self.protocols if not self.local_group[id(p)]}
        self.requests, self.type_numbers = registry_requirements(self.protocols)

    def assess(self, entries):
        self.registry_assessments = {}
        self.group = {}
        self.results = []
        for protocol in self.protocols:
            key = id(protocol)
            assessment = (RegistryAssessment(notices=("Сведения ФИФ ОЕИ будут проверены после чтения Excel.",),
                                             pending=True) if protocol.restore_pending else
                          assess_registry(protocol, entries, self.lookups, types=self.type_lookups))
            self.registry_assessments[key] = assessment
            self.group[key] = assessment.apply(self.local_group[key])
            self.results.extend(self.group[key])

    def matches_query(self, protocol, query):
        if not query:
            return True
        key = id(protocol)
        if key not in self.search_index:
            fields = (protocol.fields.get(name) for name in ("type_number", "modification"))
            values = (protocol.number, protocol.path.name, protocol.reader_name,
                      *(datum.value for datum in fields if datum and datum.value is not None),
                      *(number for instrument in protocol.instruments
                        for number in dict.fromkeys((instrument.raw, instrument.serial)) if number))
            # Keep a reference to the indexed object so its identity cannot be reused after a reread.
            self.search_index[key] = (protocol, "\0".join(str(value).casefold() for value in values))
        return query in self.search_index[key][1]

    @staticmethod
    def complete(protocol, records):
        return (not protocol.error and bool(protocol.reader and records) and len(records) == protocol.declared
                and not any(record.blockers for record in records))

    def ready(self, protocol):
        return (protocol.source_stamp is not None and protocol.path not in self.file_issues
                and self.complete(protocol, self.group[id(protocol)]))

    def remove(self, paths):
        self.protocols = [p for p in self.protocols if p.path not in paths]
        for path in paths:
            self.file_issues.pop(path, None)
        self.marks.difference_update(paths)
        if self.selected in paths:
            self.selected = None


def session_data(workspaces, active):
    return {"version": SESSION_VERSION, "active": active, "tabs": [
        {"id": tab.id, "title": tab.title, "selected": str(tab.selected) if tab.selected else None,
         "scroll": list(tab.scroll), "sort": [tab.sort_column, tab.sort_descending], "protocols": [
             {"path": str(p.path), "number": p.number, "declared": p.declared, "marked": p.path in tab.marks,
              "reader": p.reader, "reader_name": p.reader_name}
             for p in tab.protocols]}
        for tab in workspaces]}


def restore_session(raw):
    data = json.loads(raw)
    if (not isinstance(data, dict) or type(data.get("version")) is not int or data["version"] != SESSION_VERSION
            or not isinstance(data.get("tabs"), list) or not data["tabs"]):
        raise ValueError("Неизвестный формат рабочей сессии.")
    tabs = {}
    for saved in data["tabs"]:
        if not isinstance(saved, dict):
            raise ValueError("Недопустимая вкладка в рабочей сессии.")
        identifier, title = saved.get("id"), saved.get("title")
        if (not isinstance(identifier, str) or UUID(identifier).hex != identifier or identifier in tabs
                or not isinstance(title, str) or not title.strip() or not isinstance(saved.get("protocols"), list)):
            raise ValueError("Недопустимые реквизиты вкладки в рабочей сессии.")
        tab = Workspace(title, identifier)
        sort = saved.get("sort")
        if (isinstance(sort, list) and len(sort) == 2 and type(sort[0]) is int
                and 1 <= sort[0] <= 4 and type(sort[1]) is bool):
            tab.sort_column, tab.sort_descending = sort
        tabs[identifier] = tab
        paths = {}
        for item in saved["protocols"]:
            if not isinstance(item, dict) or not isinstance(item.get("path"), str) or "\0" in item["path"]:
                raise ValueError("Не указан путь к протоколу рабочей сессии.")
            path = Path(item["path"])
            number, declared = item.get("number"), item.get("declared")
            if (not path.is_absolute() or path != absolute_path(path) or path in paths or not isinstance(number, str)
                    or (declared is not None and (type(declared) is not int or declared < 1))
                    or type(item.get("marked")) is not bool):
                raise ValueError("Недопустимые или повторные реквизиты протокола рабочей сессии.")
            paths[path] = None
            reader, reader_name = item.get("reader"), item.get("reader_name")
            tab.protocols.append(Protocol(path, "", number=number, declared=declared, restore_pending=True,
                                          reader=reader if isinstance(reader, str) else "",
                                          reader_name=reader_name if isinstance(reader_name, str) else ""))
            if item["marked"]:
                tab.marks.add(path)
        selected, scroll = saved.get("selected"), saved.get("scroll", [0, 0])
        if (not isinstance(scroll, list) or len(scroll) != 2
                or any(type(v) is not int or not 0 <= v <= 2**31 - 1 for v in scroll)):
            raise ValueError("Недопустимое положение списка в рабочей сессии.")
        if selected is not None:
            if not isinstance(selected, str) or Path(selected) not in paths:
                raise ValueError("Неизвестный выделенный протокол в рабочей сессии.")
            tab.selected = Path(selected)
        tab.scroll = tuple(scroll)
    active = data.get("active")
    if not isinstance(active, str) or active not in tabs:
        raise ValueError("Неизвестная активная вкладка в рабочей сессии.")
    return tabs, active
