from dataclasses import dataclass
from pathlib import Path

from .domain import Protocol, Result
from .source_files import FileStamp, SOURCE_MESSAGES
from .workspace import RESTORED_PROTOCOL_HINT, registry_requirements


@dataclass(frozen=True)
class ExcludedProtocol:
    protocol: str
    source: str
    reason: str
    instruments: int | None


@dataclass(frozen=True)
class ExportSource:
    path: Path
    source_stamp: FileStamp
    digest: str


@dataclass(frozen=True)
class ExportPlan:
    workspace_id: str
    protocols: tuple[Protocol, ...]
    sources: tuple[ExportSource, ...]
    results: tuple[Result, ...]
    excluded: tuple[ExcludedProtocol, ...]
    request_keys: tuple
    type_numbers: frozenset[str]
    ready_only: bool

    @classmethod
    def create(cls, workspace, protocols, *, ready_only=False):
        included = {id(p) for p in protocols}
        requests, numbers = registry_requirements(protocols)
        return cls(workspace.id, tuple(protocols),
                   tuple(ExportSource(p.path, p.source_stamp, p.digest) for p in protocols),
                   tuple(record for p in protocols for record in workspace.group[id(p)]),
                   tuple(explain_exclusion(workspace, p) for p in workspace.protocols if id(p) not in included),
                   tuple(requests), frozenset(numbers), ready_only)

    def registry_current(self, session):
        equipment, types = session.snapshot(self.request_keys, self.type_numbers)
        return (len(equipment) == len(self.request_keys) and len(types) == len(self.type_numbers)
                and all(lookup.state in {"found", "choice"} for lookup in equipment.values())
                and all(lookup.title for lookup in types.values()))


def explain_exclusion(workspace, protocol):
    file_issue = workspace.file_issues.get(protocol.path)
    records = workspace.local_group[id(protocol)]
    count = (len(records) if not file_issue and not protocol.error and not protocol.restore_pending
             and not protocol.serial_issue and protocol.declared == len(records) and records else None)
    if file_issue:
        reason = SOURCE_MESSAGES[file_issue]
    elif protocol.restore_pending:
        reason = RESTORED_PROTOCOL_HINT
    elif protocol.error:
        reason = protocol.error
    elif any(record.incomplete_measurements for record in records):
        reason = "Не завершены измерения в Excel."
    else:
        common = workspace.source_issues.get(id(protocol), ())
        local = common[0] if common else next((issue for r in records for issue in r.data_issues), "")
        assessment = workspace.registry_assessments[id(protocol)]
        if local:
            reason = local
        elif not workspace.complete(protocol, records):
            reason = "Количество сформированных записей не соответствует протоколу."
        elif assessment.issues:
            reason = assessment.issues[0]
        elif assessment.notices:
            reason = assessment.notices[0]
        else:
            reason = "Готовность протокола не подтверждена."
    return ExcludedProtocol(protocol.number or protocol.path.name, str(protocol.path), reason, count)
