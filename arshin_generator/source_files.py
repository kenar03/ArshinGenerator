from contextlib import contextmanager
from dataclasses import dataclass
from hashlib import file_digest
import os
from pathlib import Path
import stat


MAX_SOURCE_BYTES = 80_000_000
CHANGED = "changed"
UNAVAILABLE = "unavailable"
RESTORED = "restored"
SOURCE_MESSAGES = {
    CHANGED: "Исходный файл Excel изменён после последнего чтения. Нажмите «Перепроверить».",
    UNAVAILABLE: "Исходный файл Excel недоступен. Проверьте его расположение и доступ, затем нажмите «Перепроверить».",
    RESTORED: "Исходный файл Excel снова доступен. Нажмите «Перепроверить», чтобы обновить данные.",
}


@dataclass(frozen=True)
class FileStamp:
    device: int
    inode: int
    size: int
    modified_ns: int
    changed_ns: int

    @classmethod
    def from_stat(cls, info):
        if not stat.S_ISREG(info.st_mode):
            raise OSError("Исходный путь не указывает на файл.")
        return cls(info.st_dev, info.st_ino, info.st_size, info.st_mtime_ns, info.st_ctime_ns)


class SourceChanged(OSError):
    pass


class StaleSources(Exception):
    def __init__(self, issues):
        super().__init__("Устарели исходные данные Excel.")
        self.issues = issues


def absolute_path(path):
    return Path(os.path.abspath(path))


def path_stamp(path):
    # On Windows stat and fstat can expose different meanings of st_ctime.
    with path.open("rb", buffering=0) as stream:
        return FileStamp.from_stat(os.fstat(stream.fileno()))


def observe(path):
    try:
        # Opening without reading data also detects sharing and read permission errors.
        return path_stamp(path)
    except OSError:
        return None


@contextmanager
def stable_source(path):
    with path.open("rb") as stream:
        stamp = FileStamp.from_stat(os.fstat(stream.fileno()))
        yield stream, stamp
        if FileStamp.from_stat(os.fstat(stream.fileno())) != stamp or path_stamp(path) != stamp:
            raise SourceChanged()


def source_issue(original, observed, previous=None):
    if observed is None:
        return UNAVAILABLE
    if previous in {UNAVAILABLE, RESTORED}:
        return RESTORED
    if original is not None and original != observed:
        return CHANGED
    return previous


def paths_to_reload(protocols, issues, *, full=False):
    return [p.path for p in protocols if full or p.error or p.source_stamp is None or
            source_issue(p.source_stamp, observe(p.path), issues.get(p.path))]


def check_stamps(stamps):
    issues = {}
    for path, expected in stamps.items():
        if issue := source_issue(expected, observe(path)):
            issues[path] = issue
    if issues:
        raise StaleSources(issues)


def check_content(protocols):
    issues, verified = {}, {}
    for protocol in protocols:
        path = protocol.path
        try:
            with stable_source(path) as (stream, stamp):
                if stamp != protocol.source_stamp or file_digest(stream, "sha256").hexdigest() != protocol.digest:
                    raise SourceChanged()
            verified[path] = stamp
        except SourceChanged:
            issues[path] = CHANGED
        except OSError:
            issues[path] = UNAVAILABLE
    try:
        check_stamps(verified)
    except StaleSources as exc:
        issues.update(exc.issues)
    if issues:
        raise StaleSources(issues)
    return verified
