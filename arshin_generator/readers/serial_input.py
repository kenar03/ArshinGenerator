import re


_CODE = r"[A-Za-zА-Яа-яЁё][A-Za-zА-Яа-яЁё0-9]*"
_ATOM = re.compile(rf"([0-9]{{1,15}})({_CODE})?(-[12])?")
_RANGE_DASHES = str.maketrans("‒–—−", "||||")


def _atom(token):
    match = _ATOM.fullmatch(token.strip(" "))
    if not match or len(match[0]) > 40:
        raise ValueError(f"Не распознан заводской номер «{token}».")
    return tuple(part or "" for part in match.groups())


def _range(token, separator, remaining):
    parts = token.split(separator)
    if len(parts) != 2:
        raise ValueError(f"Не распознан диапазон «{token}».")
    left, first_code, first_suffix = _atom(parts[0])
    right, last_code, last_suffix = _atom(parts[1])
    if first_code and last_code and first_code != last_code:
        raise ValueError("Разные коды даты на границах диапазона.")
    if first_suffix != last_suffix:
        raise ValueError("Разные суффиксы на границах диапазона.")
    padded = any(len(value) > 1 and value.startswith("0") for value in (left, right))
    if padded and len(left) != len(right):
        raise ValueError("Разная ширина номеров с ведущими нулями.")
    start, stop = int(left), int(right)
    if stop < start:
        raise ValueError("Границы диапазона убывают.")
    if stop - start + 1 > remaining:
        raise ValueError("Диапазоны превышают вместимость протокола.")
    width = len(left) if padded else 1
    return [(f"{number:0{width}d}", first_code or last_code, first_suffix) for number in range(start, stop + 1)]


def _token(token, remaining):
    if token.startswith('"') or token.endswith('"'):
        if len(token) < 3 or token[0] != token[-1]:
            raise ValueError(f"Проверьте кавычки в записи «{token}».")
        return [_atom(token[1:-1])]
    mark = token.translate(_RANGE_DASHES)
    if "|" in mark:
        return _range(mark, "|", remaining)
    if "-" not in mark:
        return [_atom(mark)]
    if _ATOM.fullmatch(mark):
        digits, code, suffix = _atom(mark)
        if code or len(digits) > 1 or int(digits) > int(suffix[1:]):
            return [(digits, code, suffix)]
        raise ValueError(f"Неоднозначная запись «{token}». Используйте тире для диапазона или кавычки для номера.")
    return _range(mark, "-", remaining)


def serial_input(raw, common_code, limit):
    # Оба шаблона сохраняют алфавит и регистр кода даты из ввода.
    code = str(common_code if common_code is not None else "").strip(" ")
    if code and (len(code) > 39 or not re.fullmatch(_CODE, code)):
        raise ValueError("Некорректный общий код даты.")
    if type(raw) not in (str, int):
        raise ValueError("Введите заводские номера.")
    text = str(raw).replace("\xa0", " ").replace("‑", "-").replace("\t", " ")
    text = text.replace("\r\n", "\n").replace("\r", "\n").strip(" \n")
    serials, seen = [], set()
    for token in re.split(r"[,;/\n]", text):
        token = token.strip(" ")
        if not token:
            raise ValueError("Пустой элемент в перечне заводских номеров.")
        for digits, individual, suffix in _token(token, limit - len(serials)):
            if code and individual and code != individual:
                raise ValueError(f"Код даты в номере «{digits}{individual}{suffix}» отличается от общего.")
            number = digits + (code or individual) + suffix
            if len(number) > 40:
                raise ValueError("Заводской номер длиннее 40 символов.")
            if len(serials) >= limit:
                raise ValueError("Перечень превышает вместимость протокола.")
            if number.casefold() in seen:
                raise ValueError(f"Повтор или пересечение заводских номеров: «{number}».")
            serials.append(number)
            seen.add(number.casefold())
    return serials
