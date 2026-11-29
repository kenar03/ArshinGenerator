from concurrent.futures import Future, ThreadPoolExecutor
from collections import OrderedDict
from dataclasses import dataclass
from datetime import date, datetime
from email.utils import parsedate_to_datetime
from http.client import HTTPException
import json
import logging
import re
import sys
from threading import Lock
from time import monotonic, sleep, time
from urllib.parse import quote, urlencode
from urllib.error import HTTPError, URLError
from urllib.request import Request, urlopen

from .http_transport import MAX_RESPONSE, windows_get

API = "https://fgis.gost.ru/fundmetrology/eapi/"
ENDPOINT = API + "vri"
PUBLIC_CARD = "https://fgis.gost.ru/fundmetrology/cm/results/"
TYPE_NUMBER = re.compile(r"[0-9]{2,9}-[0-9]{2,4}")
PAGE_SIZE = 50
MAX_RECORDS = 250
REGISTRY_TTL = 24 * 60 * 60
AVAILABILITY_FAILURE_LIMIT = 3
MAX_RETRY_WAIT = 15
RETRY_WAIT_SLICE = 0.25
PAUSED_CHECK = "Проверка пропущена из-за приостановки запросов к ФИФ ОЕИ."


class PublicDataError(ValueError):
    """The API was unreachable or the response cannot support an exact decision."""

    def __init__(self, message, *, kind="response", reason="connection"):
        super().__init__(message)
        self.kind = kind
        self.reason = reason


class RegistryCycle:
    """One batch's shared request gate and counter, updated by HTTP request owners only."""

    def __init__(self, cancelled, *, retry_until=0, wall_clock=time, remember_limit=lambda _: None, recovering=False):
        self.cancelled = cancelled
        self.retry_until = retry_until
        self.wall_clock = wall_clock
        self.remember_limit = remember_limit
        self.recovering = recovering
        self.failures = 0
        self.pause_reason = ""
        self.lock = Lock()

    def _pause(self, reason):
        if not self.pause_reason:
            self.pause_reason = reason
            logging.warning("Приостановлены запросы ФИФ ОЕИ: причина=%s, последовательных ошибок=%d",
                            reason, self.failures)

    def before_attempt(self, deadline):
        while True:
            with self.lock:
                if self.cancelled():
                    raise PublicDataError("Проверка ФИФ ОЕИ остановлена.", kind="cancelled")
                wait = self.retry_until - self.wall_clock()
                if wait > MAX_RETRY_WAIT:
                    self._pause("rate_limit")
                if self.pause_reason:
                    raise PublicDataError(PAUSED_CHECK, kind="paused")
                if wait <= 0:
                    return  # Authorize this in-flight attempt without locking over network I/O.
                if wait >= deadline - monotonic():
                    raise PublicDataError("Истекло время проверки публичного реестра.", kind="budget")
            sleep(min(wait, RETRY_WAIT_SLICE))

    def rate_limited(self, delay):
        with self.lock:
            until = self.wall_clock() + delay
            if until > self.retry_until:
                self.retry_until = until
                self.remember_limit(until)
            if delay > MAX_RETRY_WAIT:
                self._pause("rate_limit")
            return bool(self.pause_reason)

    def reached(self):
        with self.lock:
            if self.pause_reason:
                return
            if self.recovering or self.failures:
                logging.info("Восстановлено взаимодействие с ФИФ ОЕИ")
            self.failures = 0
            self.recovering = False

    def failed(self, error):
        with self.lock:
            if self.pause_reason:
                return
            self.failures += 1
            logging.info("Ошибка доступности ФИФ ОЕИ %d/%d: %s", self.failures, AVAILABILITY_FAILURE_LIMIT, error)
            if self.failures >= AVAILABILITY_FAILURE_LIMIT:
                self._pause(error.reason)


class SharedResponses:
    """Share in-flight requests and reuse completed responses for a bounded time."""

    def __init__(self, ttl=REGISTRY_TTL, clock=monotonic, *, cache_errors=False):
        self.ttl = ttl
        self.clock = clock
        self.cache_errors = cache_errors
        self.lock = Lock()
        self.ready = OrderedDict()
        self.pending = {}

    def discard(self, keys):
        with self.lock:
            for key in keys:
                self.ready.pop(key, None)

    def get(self, key, fetch):
        with self.lock:
            now = self.clock()
            while self.ready and next(iter(self.ready.values()))[0] <= now:
                self.ready.popitem(last=False)
            if key in self.ready:
                return self.ready[key][1].result()
            existing = self.pending.get(key)
            if existing is None:
                self.pending[key] = future = Future()
        if existing is not None:
            return existing.result()
        try:
            future.set_result(fetch())
        except BaseException as exc:
            future.set_exception(exc)
        finally:
            with self.lock:
                if self.cache_errors or (future.exception() is None and future.result() is not None):
                    self.ready[key] = self.clock() + self.ttl, future
                self.pending.pop(key)
        return future.result()


def _retry_delay(header, attempt, wall_clock=time):
    header = header.strip()
    if re.fullmatch(r"[0-9]+", header):
        digits = header.lstrip("0") or "0"
        return int(digits) if len(digits) <= 12 else 10 ** 12
    if header:
        try:
            until = parsedate_to_datetime(header)
            if until.tzinfo is not None:
                return max(0, until.timestamp() - wall_clock())
        except (ValueError, TypeError, OverflowError):
            pass
    return 2 ** attempt


def public_date(value) -> str:
    if isinstance(value, str):
        for fmt in ("%d.%m.%Y", "%Y-%m-%d"):
            try:
                return datetime.strptime(value, fmt).date().isoformat()
            except ValueError:
                pass
    return ""


class PublicClient:
    def __init__(self, opener=None, budget=100, *, type_cache=None, response_cache=None, cycle=None):
        self.opener = opener or urlopen
        self.native = opener is None and sys.platform == "win32"
        self.deadline = monotonic() + budget
        self.type_cache = type_cache
        self.response_cache = response_cache
        self.cycle = cycle

    def _request(self, url, timeout):
        agent = "ArshinGenerator/1.2"
        if self.native:
            status, body, retry_after = windows_get(url, agent, timeout)
            if status != 200:
                raise HTTPError(url, status, "", {"Retry-After": retry_after}, None)
            return body
        request = Request(url, headers={"Accept": "application/json", "User-Agent": agent})
        with self.opener(request, timeout=timeout) as response:
            return response.read(MAX_RESPONSE + 1)

    def get(self, resource, filters=None):
        if self.response_cache is not None and resource != "mit":
            key = resource, tuple(sorted((filters or {}).items()))
            return self.response_cache.get(key, lambda: self._get(resource, filters))
        return self._get(resource, filters)

    def _get(self, resource, filters=None):
        try:
            return self._fetch(resource, filters)
        except PublicDataError as exc:
            if self.cycle is not None and exc.kind == "connection":
                self.cycle.failed(exc)
            raise

    def _fetch(self, resource, filters):
        url = API + resource
        if filters:
            url += "?" + urlencode(filters)
        transport = "WinHTTP" if self.native else "urllib"
        for attempt in range(3):
            if self.cycle is not None:
                self.cycle.before_attempt(self.deadline)
            remaining = self.deadline - monotonic()
            if remaining <= 0:
                raise PublicDataError("Истекло время проверки публичного реестра.",
                                      kind="connection" if attempt else "budget")
            started = monotonic()
            try:
                raw = self._request(url, timeout=min(20, remaining))
                if self.cycle is not None:
                    self.cycle.reached()
                if len(raw) > MAX_RESPONSE:
                    raise ValueError("Ответ превышает допустимый размер")
                result = json.loads(raw)["result"]
                if not isinstance(result, dict):
                    raise ValueError("Нет объекта result")
                logging.info("ФИФ ОЕИ %s GET %s HTTP 200 %.2f с", transport, url, monotonic() - started)
                return result
            except HTTPError as exc:
                logging.warning("ФИФ ОЕИ %s GET %s HTTPError %s %.2f с", transport, url, exc.code, monotonic() - started)
                retry_after = str(exc.headers.get("Retry-After", "")) if exc.headers else ""
                exc.close()
                server_error = 500 <= exc.code <= 599
                if exc.code == 429 and self.cycle is not None:
                    delay = max(1, _retry_delay(retry_after, attempt, self.cycle.wall_clock))
                    paused = self.cycle.rate_limited(delay)
                    if attempt < 2 and not paused and delay < self.deadline - monotonic():
                        continue  # The shared gate waits before the next attempt.
                    raise PublicDataError("ФИФ ОЕИ ограничил частоту запросов.", kind="connection",
                                          reason="rate_limit") from exc
                if attempt == 2 or not (exc.code == 429 or server_error):
                    reason = ("rate_limit" if exc.code == 429 else "server" if server_error else
                              "access" if exc.code in {401, 403, 407} else "")
                    if not reason and self.cycle is not None:
                        self.cycle.reached()
                    raise PublicDataError(f"Государственный реестр вернул HTTP {exc.code}.",
                                          kind="connection" if reason else "response", reason=reason) from exc
                delay = max(1, _retry_delay(retry_after, attempt))
                if delay > min(MAX_RETRY_WAIT, self.deadline - monotonic()):
                    raise PublicDataError("Государственный реестр просит повторить запрос позже.", kind="connection",
                                          reason="rate_limit" if exc.code == 429 else "server") from exc
                sleep(delay)
            except (URLError, OSError, HTTPException) as exc:
                reason = getattr(exc, "reason", exc)
                detail = re.sub(r"(https?://)[^/\s]+@", r"\1[скрыто]@", str(reason))
                code = getattr(reason, "winerror", None)
                logging.warning("ФИФ ОЕИ %s GET %s %s/%s winerror=%s %s %.2f с",
                                transport, url, type(exc).__name__, type(reason).__name__, code,
                                detail, monotonic() - started)
                if attempt == 2 or (code is not None and code not in {12002, 12007, 12029, 12030, 12031, 12152}):
                    raise PublicDataError("Нет ответа от государственного реестра.", kind="connection") from exc
                delay = 2 ** attempt
                if delay >= self.deadline - monotonic():
                    raise PublicDataError("Нет ответа от государственного реестра.", kind="connection") from exc
                sleep(delay)
            except (ValueError, TypeError, KeyError) as exc:
                logging.warning("ФИФ ОЕИ %s GET %s %s: %s", transport, url, type(exc).__name__, exc)
                raise PublicDataError("Государственный реестр вернул неполные данные.") from exc

    def items(self, resource, **filters):
        start = 0
        expected = None
        records = []
        while True:
            page = self.get(resource, {**filters, "rows": PAGE_SIZE, "start": start})
            items, count = page.get("items"), page.get("count")
            if (not isinstance(items, list) or type(count) is not int or count < 0
                    or page.get("start") != start or not all(isinstance(item, dict) for item in items)
                    or (expected is not None and count != expected)):
                raise PublicDataError("Государственный реестр вернул неполную выдачу.")
            if count > MAX_RECORDS:
                raise PublicDataError("Государственный реестр вернул слишком много вариантов. Уточните реквизиты.")
            expected = count
            records.extend(items)
            if len(records) == count:
                return records
            if not items or len(records) > count:
                raise PublicDataError("Государственный реестр вернул неполную выдачу.")
            start += len(items)

    def detail(self, resource, record_id):
        if not record_id:
            raise PublicDataError("В государственном реестре отсутствует идентификатор карточки.")
        return self.get(resource + "/" + quote(str(record_id), safe=""))


def exact_type(client: PublicClient, number: str) -> dict | None:
    def fetch():
        matches = [item for item in client.items("mit", number=number) if item.get("number") == number]
        if matches and (len(matches) != 1 or not matches[0].get("mit_uuid")):
            raise PublicDataError("ФИФ ОЕИ вернул неполные или неоднозначные сведения об утверждённом типе.")
        return matches[0] if matches else None

    def shared():
        cache = getattr(client, "type_cache", None)
        return cache.get(number, fetch) if cache is not None else fetch()

    wave = getattr(client, "response_cache", None)
    return wave.get(("mit", number), shared) if wave is not None else shared()


def official_type_title(number: str, client: PublicClient | None = None) -> str:
    if not TYPE_NUMBER.fullmatch(number):
        return ""
    record = exact_type(client or PublicClient(budget=12), number)
    title = record.get("title") if record else None
    return title.strip() if isinstance(title, str) else ""


def check_connection():
    checks = [
        ("MIT", "mit", {"number": "32777-06"}, "number", "32777-06"),
        ("MIETA", "mieta", {"number": "32777.06.2Р.01504902"}, "number", "32777.06.2Р.01504902"),
        ("VRI", "vri", {"mit_number": "4542-74", "mi_number": "83046",
                        "verification_date_end": "2026-11-22"}, "mi_number", "83046"),
    ]
    def probe(check):
        name, resource, query, field, expected = check
        try:
            items = PublicClient(budget=45).items(resource, **query)
            status = "Доступен" if any(item.get(field) == expected for item in items) else "Ответ без контрольной записи"
        except PublicDataError as exc:
            status = "Нет связи" if exc.kind == "connection" else "Ответ не удалось проверить"
        return name, status

    with ThreadPoolExecutor(max_workers=len(checks)) as workers:
        return dict(workers.map(probe, checks))


@dataclass(frozen=True)
class PublishedVerification:
    record_id: str
    type_number: str
    serial: str
    title: str
    verification_date: str
    valid_date: str
    document: str
    outcome: str


def exact_records(response: dict, type_number: str, serial: str) -> list[PublishedVerification]:
    records = []
    seen = set()
    for item in response["result"]["items"]:
        if item.get("mit_number") != type_number or item.get("mi_number") != serial:
            continue
        record_id = str(item.get("vri_id") or "")
        if not record_id or record_id in seen:
            continue
        seen.add(record_id)
        applicable = item.get("applicability")
        status = "Пригодно" if applicable is True else "Непригодно" if applicable is False else str(applicable or "")
        records.append(PublishedVerification(
            record_id, type_number, serial, str(item.get("mit_title") or ""),
            public_date(item.get("verification_date")), public_date(item.get("valid_date")),
            str(item.get("result_docnum") or ""), status
        ))
    return records


def find_public_verifications(type_number: str, serial: str) -> list[PublishedVerification]:
    if not TYPE_NUMBER.fullmatch(type_number) or not 1 <= len(serial) <= 128:
        raise ValueError("Укажите регистрационный номер типа и точный заводской номер.")
    try:
        items = PublicClient().items("vri", mit_number=type_number, mi_number=serial,
                                    verification_date_end=date.today().isoformat())
        return exact_records({"result": {"items": items}}, type_number, serial)
    except PublicDataError as exc:
        raise ValueError("Публичный поиск сейчас недоступен. Проверьте подключение или используйте "
                         "подтверждённое соответствие из локального справочника.") from exc
