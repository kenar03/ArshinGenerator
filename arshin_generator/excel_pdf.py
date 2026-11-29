import logging
from multiprocessing import get_context
import os
from pathlib import Path
import sys
from time import monotonic
import traceback

from pypdf import PdfWriter

from . import readers
from .domain import PdfError
from .pdf_export import ExcelInterrupted, ExcelUnavailable, sheet_path

try:
    import winreg
except ImportError:  # Не-Windows окружения и среда тестов без winreg.
    winreg = None

logger = logging.getLogger(__name__)


class DiagnosticHandler(logging.Handler):
    def __init__(self, connection):
        super().__init__()
        self.connection = connection

    def emit(self, record):
        self.connection.send(("diagnostic", record.levelno, self.format(record)))


START_TIMEOUT = 35
BOOK_TIMEOUT = 120
CLOSE_TIMEOUT = 5
PROCESS_TERMINATE_AND_WAIT = 0x00100001

# Характерные коды COM, достаточные для осторожной классификации причин.
CO_E_CLASSSTRING = -2147221005            # 0x800401F3 — неверная или повреждённая регистрация
REGDB_E_CLASSNOTREG = -2147221164         # 0x80040154 — класс не зарегистрирован
CO_E_SERVER_EXEC_FAILURE = -2146959355    # 0x80080005 — сервер не запускается
RPC_E_CALL_REJECTED = -2147418111         # 0x80010001 — сервер отклонил вызов
RPC_E_SERVERCALL_RETRYLATER = -2147417846 # 0x8001010A — сервер занят, повторить позже
RPC_E_SERVERFAULT = -2147417851           # 0x80010105 — сбой сервера
RPC_E_DISCONNECTED = -2147417848          # 0x80010108
CO_E_OBJNOTCONNECTED = -2147220995        # 0x800401FD
RPC_S_SERVER_UNAVAILABLE = -2147023174    # 0x800706BA
RPC_S_CALL_FAILED = -2147023170           # 0x800706BE

BUSY_HRESULTS = {RPC_E_CALL_REJECTED, RPC_E_SERVERCALL_RETRYLATER}
LOST_HRESULTS = {RPC_E_DISCONNECTED, CO_E_OBJNOTCONNECTED, RPC_S_SERVER_UNAVAILABLE, RPC_S_CALL_FAILED}


def windows_platform():
    try:
        import platform
        return platform.platform()
    except Exception:
        return "неизвестна"


def excel_registry_info():
    """Сведения об установленном Excel из реестра — только для журнала, без COM-вызовов."""
    if winreg is None:
        return {}
    def read_key(path, access):
        try:
            with winreg.OpenKey(winreg.HKEY_CLASSES_ROOT, path, 0, access) as key:
                value = winreg.QueryValueEx(key, None)[0]
                return value if isinstance(value, str) else ""
        except OSError:
            return ""

    best = {}
    for flag, label in ((winreg.KEY_WOW64_64KEY, "64-разрядный вид"),
                        (winreg.KEY_WOW64_32KEY, "32-разрядный вид")):
        access = winreg.KEY_READ | flag
        version = read_key(r"Excel.Application\CurVer", access)
        clsid = read_key(r"Excel.Application\CLSID", access)
        if version and not clsid:
            clsid = read_key(version + r"\CLSID", access)
        if not (clsid or version):
            continue
        info = {"ProgID": version or "Excel.Application", "вид": label}
        if clsid:
            info["CLSID"] = clsid
            server = read_key(rf"CLSID\{clsid}\LocalServer32", access)
            if server:
                info["LocalServer32"] = server
                return info
        if len(info) > len(best):
            best = info
    return best


def hresult_of(exc):
    value = getattr(exc, "hresult", None)
    if value is None:
        value = getattr(exc, "winerror", None)
    return value if isinstance(value, int) else None


def log_com_failure(stage, exc):
    hr = hresult_of(exc)
    number = hr if hr is not None else "—"
    hexa = f"0x{hr & 0xFFFFFFFF:08X}" if hr is not None else "—"
    logger.error("Excel COM: этап=%s, HRESULT=%s (%s), сообщение=%r", stage, number, hexa, str(exc), exc_info=True)


def user_message(stage, hr, registered=True):
    """Короткое пояснение для пользователя; выводы — только при достаточных сведениях."""
    if hr == RPC_E_SERVERFAULT:
        return "Сбой COM-сервера Excel. Проверьте работу Excel и повторите операцию."
    if stage == "запуск COM":
        if hr == CO_E_CLASSSTRING:
            return ("Не удалось запустить Microsoft Excel через COM. Возможна проблема с регистрацией или "
                    "установкой Excel. Попробуйте восстановить Microsoft Office.")
        if hr == REGDB_E_CLASSNOTREG:
            return ("Microsoft Excel не зарегистрирован для автоматизации COM. "
                    "Восстановите или переустановите Microsoft Office.")
        if hr == CO_E_SERVER_EXEC_FAILURE:
            return "Excel найден, но его COM-сервер не запускается. Закройте другие окна Excel и повторите попытку."
        if hr in BUSY_HRESULTS:
            return "Excel занят и не запустил отдельный экземпляр для печати. Закройте другие окна Excel и повторите."
        if not registered:
            return "Не удалось запустить Excel. Проверьте установку Excel и его регистрацию COM."
        return "Не удалось запустить Microsoft Excel через COM. Проверьте установку Excel и повторите попытку."
    if stage == "открытие книги":
        if hr in BUSY_HRESULTS:
            return "Excel занят и не открыл книгу. Закройте другие окна Excel и повторите экспорт."
        return "Excel не открыл книгу. Проверьте права доступа, пароль и целостность файла."
    if stage == "подготовка листов":
        if hr in BUSY_HRESULTS:
            return "Excel занят и не подготовил листы к печати. Закройте другие окна Excel и повторите экспорт."
        return "Excel не подготовил листы к печати. Проверьте область печати и содержимое книги."
    if stage == "экспорт PDF":
        if hr in BUSY_HRESULTS:
            return "Excel занят и не сохранил PDF. Закройте другие окна Excel и повторите экспорт."
        return "Excel не сохранил PDF. Проверьте область печати книги и доступ к папке сохранения."
    if stage == "закрытие книги":
        return "Excel не закрыл книгу. Сеанс печати будет перезапущен."
    return "Microsoft Excel не выполнил операцию. Подробности записаны в журнал."


def stage_failure(stage, exc):
    log_com_failure(stage, exc)
    hr = hresult_of(exc)
    if hr == RPC_E_SERVERFAULT:
        raise ExcelInterrupted("Сбой COM-сервера Excel. Сеанс печати будет перезапущен.") from exc
    if hr in LOST_HRESULTS:
        raise ExcelInterrupted("Потеряна связь с Excel. Сеанс печати будет перезапущен.") from exc
    raise PdfError(user_message(stage, hr)) from exc


def excel_process_handle(app, win32api, win32process, existing):
    """Проверить, что COM создал новый отдельный процесс Excel, и вернуть его дескриптор."""
    _, pid = win32process.GetWindowThreadProcessId(app.Hwnd)
    if not pid or pid in existing:
        raise ExcelUnavailable("Excel не создал отдельный экземпляр для печати.")
    handle = win32api.OpenProcess(PROCESS_TERMINATE_AND_WAIT | 0x410, False, pid)
    try:
        executable = Path(win32process.GetModuleFileNameEx(handle, 0)).name.casefold()
    except Exception:
        handle.Close()
        raise
    if executable != "excel.exe":
        handle.Close()
        raise ExcelUnavailable("Не удалось подтвердить отдельный экземпляр Excel.")
    return handle, pid


def render_workbook(app, adapter, source, output, missing):
    try:
        # Positional values give the same Open signature with either dynamic or generated COM bindings.
        book = app.Workbooks.Open(str(source), 0, True, missing, "", "", True, missing, missing,
                                  True, False, missing, False, False, 0)
    except Exception as exc:
        stage_failure("открытие книги", exc)
    try:
        if not book.ReadOnly or os.path.normcase(os.path.abspath(book.FullName)) != os.path.normcase(str(source)):
            raise PdfError("Excel не открыл исходную книгу в режиме чтения. Используйте сохранённый протокол.")
        try:
            app.CalculateFull()
            sheets = adapter(book, source)
        except PdfError:
            raise
        except Exception as exc:
            stage_failure("подготовка листов", exc)
        if not sheets:
            raise PdfError("Модуль протокола не указал листы для печати.")
        parts = []
        for index, name in enumerate(sheets):
            try:
                sheet = book.Worksheets(name)
            except Exception as exc:
                stage_failure("подготовка листов", exc)
            try:
                part = output if len(sheets) == 1 else sheet_path(output, index)
                # Type=PDF, Quality=standard, respect the print area and keep each document closed.
                sheet.ExportAsFixedFormat(0, str(part), 0, True, False, missing, missing, False)
            except Exception as exc:
                stage_failure("экспорт PDF", exc)
            finally:
                sheet = None
            parts.append(part)
        if len(parts) > 1:
            with PdfWriter() as writer:
                for part in parts:
                    writer.append(part, import_outline=False)
                writer.write(output)
    finally:
        try:
            book.Close(False)
        except Exception as exc:
            log_com_failure("закрытие книги", exc)
            raise ExcelInterrupted(user_message("закрытие книги", hresult_of(exc))) from exc
        finally:
            book = None


def _worker(connection):
    handler = DiagnosticHandler(connection)
    level = logger.level
    logger.setLevel(logging.INFO)
    logger.addHandler(handler)
    app = owner = None
    initialized = False
    try:
        registry = excel_registry_info()
        logger.info("Среда печати: Windows %s; сведения реестра об Excel: %s",
                    windows_platform(), registry or "не найдены")
        try:
            import pythoncom
            import win32api
            import win32com.client
            import win32process
            pythoncom.CoInitializeEx(pythoncom.COINIT_APARTMENTTHREADED)
            initialized = True
        except Exception as exc:
            log_com_failure("инициализация компонентов автоматизации", exc)
            raise ExcelUnavailable("Компоненты автоматизации Excel недоступны. Переустановите «СИ-Экспорт».") from exc
        existing = set(win32process.EnumProcesses())
        try:
            app = win32com.client.DispatchEx("Excel.Application")
        except Exception as exc:
            log_com_failure("запуск COM", exc)
            raise ExcelUnavailable(user_message("запуск COM", hresult_of(exc), bool(registry))) from exc
        owner, pid = excel_process_handle(app, win32api, win32process, existing)
        connection.send(("owner", pid))
        app.Visible = False
        app.DisplayAlerts = False
        app.EnableEvents = False
        app.ScreenUpdating = False
        app.AskToUpdateLinks = False
        app.AutomationSecurity = 3  # msoAutomationSecurityForceDisable
        connection.send(("ready", ""))
        while (request := connection.recv()) is not None:
            version, source, output = request
            module = next((module for module in readers.READERS if module.VERSION == version), None)
            adapter = getattr(module, "prepare_pdf", None)
            if not callable(adapter):
                connection.send(("error", "Модуль протокола не поддерживает PDF.", ""))
                continue
            try:
                render_workbook(app, adapter, source, output, pythoncom.Missing)
            except ExcelInterrupted as exc:
                connection.send(("restart", str(exc), traceback.format_exc()))
                break
            except PdfError as exc:
                connection.send(("error", str(exc), traceback.format_exc()))
            except Exception as exc:
                log_com_failure("печать книги", exc)
                lost = hresult_of(exc) in LOST_HRESULTS
                reason = ("Потеряна связь с Excel. Сеанс печати будет перезапущен." if lost else
                          "Excel не подготовил или не сохранил печатную форму. Проверьте область печати и настройки листа.")
                connection.send(("restart" if lost else "error", reason, traceback.format_exc()))
                if lost:
                    break
            else:
                connection.send(("done", "", ""))
    except (BrokenPipeError, EOFError):
        pass
    except Exception as exc:
        log_com_failure("подготовка сеанса печати", exc)
        reason = str(exc) if isinstance(exc, ExcelUnavailable) else "Не удалось подготовить отдельный сеанс Excel."
        connection.send(("unavailable", reason, traceback.format_exc()))
    finally:
        try:
            if owner is not None:
                app.Quit()
        finally:
            app = None
            if owner is not None:
                owner.Close()
            if initialized:
                pythoncom.CoUninitialize()
            logger.removeHandler(handler)
            logger.setLevel(level)
            connection.close()


class ExcelSession:
    """Supervise blocking COM calls in an isolated child and retain a handle to its verified Excel process."""

    def __init__(self):
        if sys.platform != "win32":
            raise ExcelUnavailable("Для создания PDF нужен Microsoft Excel для Windows.")
        try:
            import win32api, win32event, pywintypes
        except (ImportError, OSError) as exc:
            logging.exception("Не удалось загрузить компоненты управления процессом Excel")
            raise ExcelUnavailable("Компоненты автоматизации Excel недоступны. Переустановите «СИ-Экспорт».") from exc

        self.owner = None
        context = get_context("spawn")
        self.connection, endpoint = context.Pipe()
        self.process = context.Process(target=_worker, args=(endpoint,), daemon=True)
        try:
            self.process.start()
            endpoint.close()
            deadline = monotonic() + START_TIMEOUT
            reply = self._receive(deadline - monotonic())
            if reply[0] == "owner":
                self.owner = win32api.OpenProcess(PROCESS_TERMINATE_AND_WAIT, False, reply[1])
                reply = self._receive(deadline - monotonic())
            if reply[0] != "ready" or self.owner is None:
                if len(reply) > 2:
                    logging.warning("Запуск COM Excel: %s", reply[2])
                raise ExcelUnavailable(reply[1] or "Не удалось запустить отдельный экземпляр Excel.")
        except ExcelInterrupted as exc:
            self.close(force=True)
            raise ExcelUnavailable(str(exc)) from exc
        except Exception as exc:
            self.close()
            if isinstance(exc, ExcelUnavailable):
                raise
            raise ExcelUnavailable("Не удалось запустить отдельный экземпляр Excel.") from exc
        finally:
            endpoint.close()

    def _receive(self, timeout):
        try:
            deadline = monotonic() + timeout
            while self.connection.poll(max(0, deadline - monotonic())):
                reply = self.connection.recv()
                if reply[0] != "diagnostic":
                    return reply
                _, level, details = reply
                logger.log(level, "%s", details)
                if monotonic() >= deadline:
                    break
        except (OSError, EOFError) as exc:
            logger.exception("Прервана связь с процессом печати Excel")
            raise ExcelInterrupted("Связь с Excel прервалась. Сеанс печати будет перезапущен.") from exc
        logger.error("Истекло время ожидания процесса печати Excel (%.1f с)", timeout)
        raise ExcelInterrupted("Excel не ответил вовремя. Сеанс печати будет перезапущен.")

    def render(self, version, source, output):
        try:
            self.connection.send((version, source, output))
        except OSError as exc:
            logger.exception("Прервана связь с процессом печати Excel")
            raise ExcelInterrupted("Связь с Excel прервалась. Сеанс печати будет перезапущен.") from exc
        try:
            state, message, details = self._receive(BOOK_TIMEOUT)
        except ExcelInterrupted:
            self.close(force=True)
            raise
        if details:
            logging.warning("Отчёт Excel %s: %s", source.name, details)
        if state != "done":
            raise (ExcelInterrupted if state == "restart" else PdfError)(message)

    def close(self, *, force=False):
        if self.process is None:
            return
        import win32api
        import win32event
        from pywintypes import error as WindowsError

        process, self.process = self.process, None
        try:
            if process.pid is not None and not force:
                if process.is_alive():
                    try:
                        self.connection.send(None)
                    except (OSError, EOFError):
                        pass
                process.join(CLOSE_TIMEOUT)
            if self.owner is not None:
                wait = 0 if force else 1000
                if win32event.WaitForSingleObject(self.owner, wait) == win32event.WAIT_TIMEOUT:
                    logging.warning("Завершаем принадлежащий генератору экземпляр Excel по открытому дескриптору")
                    try:
                        win32api.TerminateProcess(self.owner, 1)
                        win32event.WaitForSingleObject(self.owner, 2000)
                    except WindowsError:
                        if win32event.WaitForSingleObject(self.owner, 0) == win32event.WAIT_TIMEOUT:
                            logging.exception("Не удалось завершить экземпляр Excel")
        finally:
            if process.pid is not None:
                if process.is_alive():
                    process.terminate()
                    process.join(CLOSE_TIMEOUT)
                if not process.is_alive():
                    process.close()
            if self.owner is not None:
                self.owner.Close()
                self.owner = None
            self.connection.close()
