"""Независимые функции проверки полей и входных данных."""

import math
import re
import unicodedata
from collections.abc import Sequence
from datetime import datetime, timedelta
from datetime import timezone as dt_timezone
from typing import get_args
from zoneinfo import ZoneInfo

from ..schemas import TIME_24H_PATTERN, ReasoningEffort, ReasoningFormat

_TIME_RE = re.compile(TIME_24H_PATTERN, re.ASCII)
_NUMERIC_TIMESTAMP_STR_RE = re.compile(
    r"^[+-]?(?:\d[\d_]*(?:\.[\d_]*)?|\.\d[\d_]*)(?:[eE][+-]?\d[\d_]*)?\Z",
    re.ASCII,
)
_IANA_TIMEZONE_RE = re.compile(
    r"^[A-Za-z0-9_+-]+(?:/[A-Za-z0-9_+-]+)*\Z",
    re.ASCII,
)
_ALLOWED_CONTROL_CHARS: frozenset[str] = frozenset({"\t", "\n", "\r"})
_ALLOWED_HISTORY_ROLES: frozenset[str] = frozenset({"user", "assistant"})
_ALLOWED_REASONING_FORMATS: frozenset[str] = frozenset(get_args(ReasoningFormat))
_ALLOWED_REASONING_EFFORTS: frozenset[str] = frozenset(get_args(ReasoningEffort))

# Единые значения по умолчанию, разделяемые парсером и валидаторами.
DEFAULT_MAX_HISTORY_CHARS = 2500
DEFAULT_RATE_LIMIT_MAX_WAIT = 20.0

# Защитные верхние лимиты на структурированный ответ модели.
MAX_INTERVALS_COUNT = 50
MAX_EXCEPTIONS_COUNT = 50
MAX_SUMMARY_LENGTH = 1000
MAX_CLARIFICATION_LENGTH = 1000
MAX_EXCEPTION_HORIZON_DAYS = 365
MIN_EXCEPTION_DURATION_MINUTES = 1
MAX_OVERNIGHT_INTERVAL_HOURS = 14
MAX_FREE_EXCEPTION_DAYS = 31
MAX_BUSY_EXCEPTION_DAYS = 90
MAX_BUSY_EXCEPTION_PAST_START_DAYS = 90
MAX_LOG_INPUT_LENGTH = 4000
MAX_LOG_TIMEZONE_LENGTH = 128
MAX_LOG_ERROR_LENGTH = 1000


class DomainValidationError(ValueError):
    """Ошибка доменной или межполевой валидации данных."""


def strip_invisible_chars(text: str) -> str:
    """Удаляет невидимые символы форматирования (``Cf``), управляющие (``Cc``) и суррогаты (``Cs``).

    К удаляемым символам относятся zero-width символы (в том числе ZWJ), soft hyphen,
    маркеры направления и BiDi-управляющие символы, Unicode Tag Characters, непарные
    UTF-16 суррогаты (``\\ud800``–``\\udfff``), а также NUL-байт (``\\x00``) и прочие
    управляющие коды ``Cc``.
    Обычные пробелы, табуляция и переводы строк (``\\t``, ``\\n``, ``\\r``) не затрагиваются.
    """
    return "".join(
        char
        for char in text
        if char in _ALLOWED_CONTROL_CHARS
        or unicodedata.category(char) not in ("Cf", "Cc", "Cs")
    )


def clean_text(text: str) -> str:
    """Удаляет невидимые/управляющие символы и обрезает пробелы по краям."""
    return strip_invisible_chars(text).strip()


def validate_time_hhmm(value: str) -> str:
    """Проверяет строку времени в 24-часовом ASCII-формате ЧЧ:ММ (00:00–23:59)."""
    if not isinstance(value, str):
        raise DomainValidationError("Время должно быть строкой в формате ЧЧ:ММ")
    if not _TIME_RE.fullmatch(value):
        raise DomainValidationError("Время не соответствует формату ЧЧ:ММ")
    return value


def validate_time_range(start_time: str, end_time: str) -> None:
    """Проверяет, что начало и конец повторяющегося интервала не совпадают."""
    if start_time == end_time:
        raise DomainValidationError("start_time и end_time не должны совпадать")


def time_to_minutes(value: str) -> int:
    """Переводит время 'ЧЧ:ММ' в количество минут от начала суток (0..1439)."""
    validate_time_hhmm(value)
    return int(value[:2]) * 60 + int(value[3:])


def minutes_to_hhmm(minutes: int) -> str:
    """Переводит количество минут от начала суток в строку 'ЧЧ:ММ' (00:00..23:59)."""
    wrapped = minutes % 1440
    return f"{wrapped // 60:02d}:{wrapped % 60:02d}"


def is_suspicious_overnight_interval(
    start_time: str,
    end_time: str,
    *,
    max_overnight_hours: int = MAX_OVERNIGHT_INTERVAL_HOURS,
) -> bool:
    """Проверяет, является ли сырой ночной интервал подозрительно длинным (возможны перепутанные границы).

    Слоты с ``end_time == "00:00"`` трактуются как конец текущих суток (до полуночи)
    и подозрительными не считаются.
    """
    start_m = time_to_minutes(start_time)
    end_m = time_to_minutes(end_time)
    if end_m >= start_m or end_m == 0:
        return False
    duration_m = (1440 - start_m) + end_m
    return duration_m > max_overnight_hours * 60


def to_utc(value: datetime) -> datetime:
    """Приводит aware-datetime к UTC (абсолютному моменту времени).

    Для двух значений с одним и тем же ``tzinfo`` Python сравнивает и хэширует
    «настенное» время, игнорируя ``fold``. Поэтому повторяющийся час при
    переходе на зимнее время («02:30» дважды) нельзя сравнивать напрямую —
    только после приведения к UTC.
    """
    if value.tzinfo is None or value.utcoffset() is None:
        raise DomainValidationError("Дата-время должно содержать часовой пояс")
    return value.astimezone(dt_timezone.utc)


def validate_datetime_not_numeric(
    value: object,
    field_name: str = "datetime",
) -> None:
    """Запрещает числовые, булевы и строковые Unix-таймстемпы для полей даты-времени."""
    if isinstance(value, (int, float, bool)) or (
        isinstance(value, str)
        and bool(_NUMERIC_TIMESTAMP_STR_RE.fullmatch(value.strip()))
    ):
        raise DomainValidationError(
            f"Поле '{field_name}': числовые таймстемпы не поддерживаются, "
            "передайте ISO-строку или datetime"
        )


def validate_datetime_range(start_datetime: datetime, end_datetime: datetime) -> None:
    """Проверяет наличие часового пояса и строгий порядок моментов времени (UTC)."""
    try:
        start_utc = to_utc(start_datetime)
        end_utc = to_utc(end_datetime)
    except DomainValidationError as exc:
        raise DomainValidationError(
            "start_datetime и end_datetime должны содержать часовой пояс"
        ) from exc
    if end_utc <= start_utc:
        raise DomainValidationError(
            "end_datetime должен быть строго позже start_datetime"
        )


def validate_exception_not_in_past(end_datetime: datetime, now: datetime) -> None:
    """Проверяет, что исключение не находится полностью в прошлом (end_datetime > now в UTC)."""
    try:
        end_utc = to_utc(end_datetime)
        now_utc = to_utc(now)
    except DomainValidationError as exc:
        raise DomainValidationError(
            "end_datetime и now должны содержать часовой пояс"
        ) from exc
    if end_utc <= now_utc:
        raise DomainValidationError(
            "Исключение находится полностью в прошлом (end_datetime <= now)"
        )


def validate_exception_duration(
    start_datetime: datetime,
    end_datetime: datetime,
    *,
    is_free: bool,
    min_duration_minutes: int = MIN_EXCEPTION_DURATION_MINUTES,
    max_free_duration_days: int = MAX_FREE_EXCEPTION_DAYS,
    max_busy_duration_days: int = MAX_BUSY_EXCEPTION_DAYS,
) -> None:
    """Проверяет минимальную и максимальную длительность исключения."""
    duration = to_utc(end_datetime) - to_utc(start_datetime)
    if duration < timedelta(minutes=min_duration_minutes):
        raise DomainValidationError(
            f"Длительность исключения должна быть не менее {min_duration_minutes} мин."
        )
    max_duration_days = max_free_duration_days if is_free else max_busy_duration_days
    if duration > timedelta(days=max_duration_days):
        raise DomainValidationError(
            f"Длительность исключения превышает допустимый предел ({max_duration_days} дн.)"
        )


def next_whole_minute(now: datetime) -> datetime:
    """Возвращает ближайшую целую минуту строго позже ``now`` (18:06:00 -> 18:07:00).

    Арифметика выполняется в UTC, чтобы переход на зимнее время не сдвигал результат.
    """
    minute_start_utc = to_utc(now).replace(second=0, microsecond=0)
    return (minute_start_utc + timedelta(minutes=1)).astimezone(now.tzinfo)


def is_exception_partially_past(
    start_datetime: datetime,
    end_datetime: datetime,
    now: datetime,
) -> bool:
    """Проверяет, что слот уже начался (start < now), но ещё не закончился (end > now)."""
    return to_utc(start_datetime) < to_utc(now) < to_utc(end_datetime)


def validate_exception_bounds(
    start_datetime: datetime,
    end_datetime: datetime,
    now: datetime,
    *,
    is_free: bool = True,
    tz: ZoneInfo | None = None,
    max_horizon_days: int = MAX_EXCEPTION_HORIZON_DAYS,
    max_free_duration_days: int = MAX_FREE_EXCEPTION_DAYS,
    max_busy_duration_days: int = MAX_BUSY_EXCEPTION_DAYS,
    max_busy_past_start_days: int = MAX_BUSY_EXCEPTION_PAST_START_DAYS,
) -> None:
    """Проверяет нижнюю границу start_datetime, максимальную длительность и горизонт планирования."""
    start_utc = to_utc(start_datetime)
    end_utc = to_utc(end_datetime)
    now_utc = to_utc(now)

    ref_local = (
        now.astimezone(tz)
        if tz is not None
        else now.astimezone(start_datetime.tzinfo)
    )
    today_start_local = ref_local.replace(
        hour=0, minute=0, second=0, microsecond=0, fold=0
    )

    if is_free:
        min_start_utc = to_utc(today_start_local)
        if start_utc < min_start_utc:
            raise DomainValidationError(
                "Свободное исключение не может начинаться раньше начала текущих суток"
            )
    else:
        min_start_local = (
            today_start_local - timedelta(days=max_busy_past_start_days)
        ).replace(hour=0, minute=0, second=0, microsecond=0, fold=0)
        min_start_utc = to_utc(min_start_local)
        if start_utc < min_start_utc:
            raise DomainValidationError(
                f"Занятое исключение не может начинаться раньше чем за "
                f"{max_busy_past_start_days} дн. до начала текущих суток"
            )

    validate_exception_duration(
        start_datetime,
        end_datetime,
        is_free=is_free,
        max_free_duration_days=max_free_duration_days,
        max_busy_duration_days=max_busy_duration_days,
    )
    if end_utc > now_utc + timedelta(days=max_horizon_days):
        raise DomainValidationError(
            f"end_datetime превышает допустимый горизонт планирования ({max_horizon_days} дн.)"
        )


def validate_exception_tz_offset(
    start_datetime: datetime,
    end_datetime: datetime,
    tz: ZoneInfo,
) -> None:
    """Проверяет, что смещение start_datetime и end_datetime совпадает со смещением в tz."""
    for dt, name in (
        (start_datetime, "start_datetime"),
        (end_datetime, "end_datetime"),
    ):
        if dt.tzinfo is None or dt.utcoffset() is None:
            raise DomainValidationError(
                f"{name} должно содержать часовой пояс"
            )
        actual_offset = dt.utcoffset()
        expected_offset = dt.astimezone(tz).utcoffset()
        if actual_offset != expected_offset:
            raise DomainValidationError(
                f"Смещение {name} ({actual_offset}) не совпадает с часовым поясом {tz.key} ({expected_offset})"
            )


def validate_timezone(timezone: str) -> ZoneInfo:
    """Проверяет канонический формат идентификатора IANA-часового пояса и возвращает ZoneInfo."""
    if (
        not isinstance(timezone, str)
        or not timezone.strip()
        or not _IANA_TIMEZONE_RE.match(timezone)
    ):
        raise DomainValidationError("Неизвестный часовой пояс")
    try:
        return ZoneInfo(timezone)
    except (KeyError, ValueError, OSError) as exc:
        raise DomainValidationError("Неизвестный часовой пояс") from exc


def validate_input_length(text: str, max_length: int) -> None:
    """Проверяет, что длина входного текста не превышает лимит."""
    if len(text) > max_length:
        raise DomainValidationError(
            f"Input length {len(text)} exceeds limit {max_length}"
        )


def validate_slot_counts(
    intervals: Sequence[object],
    exceptions: Sequence[object],
) -> None:
    """Проверяет защитные верхние лимиты количества интервалов и исключений."""
    if len(intervals) > MAX_INTERVALS_COUNT:
        raise DomainValidationError(
            f"Превышено максимальное количество интервалов ({MAX_INTERVALS_COUNT})"
        )
    if len(exceptions) > MAX_EXCEPTIONS_COUNT:
        raise DomainValidationError(
            f"Превышено максимальное количество исключений ({MAX_EXCEPTIONS_COUNT})"
        )


def validate_optional_text_length(
    field_name: str,
    value: object,
    max_length: int,
) -> None:
    """Проверяет, что необязательное текстовое поле имеет тип str | None и не превышает лимит."""
    if value is None:
        return
    if not isinstance(value, str):
        raise DomainValidationError(
            f"Поле '{field_name}' должно быть строкой или null, получено {type(value).__name__}"
        )
    if len(value) > max_length:
        raise DomainValidationError(
            f"Поле '{field_name}' превышает допустимую длину ({max_length} символов)"
        )


def validate_fallback_models_seq(
    fallback_models: object,
    *,
    allow_none_msg: bool = False,
) -> list[str]:
    """Проверяет последовательность непустых имён резервных моделей."""
    if isinstance(fallback_models, (str, bytes)) or not isinstance(
        fallback_models, Sequence
    ):
        suffix = " или None" if allow_none_msg else ""
        raise DomainValidationError(
            f"fallback_models должен быть последовательностью строк{suffix}"
        )
    cleaned: list[str] = []
    for idx, fb_model in enumerate(fallback_models):
        if not isinstance(fb_model, str) or not fb_model.strip():
            raise DomainValidationError(
                f"fallback_models[{idx}] должен быть непустой строкой"
            )
        cleaned.append(fb_model.strip())
    return cleaned


def validate_history(
    history: list[dict[str, str]] | None,
    max_messages: int,
    max_history_chars: int = DEFAULT_MAX_HISTORY_CHARS,
) -> list[dict[str, str]]:
    """Проверяет структуру, допустимые роли и размер истории диалога."""
    if history is None:
        return []
    if not isinstance(history, list):
        raise DomainValidationError("history должен быть списком сообщений")
    if len(history) > max_messages:
        raise DomainValidationError(
            f"Превышен лимит сообщений в истории ({max_messages})"
        )

    total_chars = 0
    sanitized: list[dict[str, str]] = []
    for idx, item in enumerate(history):
        if not isinstance(item, dict):
            raise DomainValidationError(f"Элемент history[{idx}] должен быть словарём")
        if "role" not in item:
            raise DomainValidationError(
                f"В history[{idx}] отсутствует обязательное поле 'role'"
            )
        role = item["role"]
        if not isinstance(role, str):
            raise DomainValidationError(
                f"Поле role в history[{idx}] должно быть строкой"
            )
        if role not in _ALLOWED_HISTORY_ROLES:
            raise DomainValidationError(
                f"Недопустимая роль в history[{idx}] "
                "(разрешены только 'user' и 'assistant')"
            )
        if "content" not in item:
            raise DomainValidationError(
                f"В history[{idx}] отсутствует обязательное поле 'content'"
            )
        content = item["content"]
        if not isinstance(content, str):
            raise DomainValidationError(
                f"Поле content в history[{idx}] должно быть строкой"
            )
        if len(content) > max_history_chars:
            raise DomainValidationError(
                f"Превышен лимит длины сообщения в history[{idx}] ({max_history_chars} символов)"
            )
        total_chars += len(content)
        if total_chars > max_history_chars:
            raise DomainValidationError(
                f"Превышен лимит суммарной длины истории ({max_history_chars} символов)"
            )
        # Пустота проверяется после лимита длины, чтобы не сканировать заведомо длинную строку.
        if not clean_text(content):
            raise DomainValidationError(
                f"Поле content в history[{idx}] должно быть непустой строкой"
            )
        sanitized.append({"role": role, "content": content})
    return sanitized


def validate_json_object(parsed: object) -> dict[str, object]:
    """Гарантирует, что декодированный JSON является объектом (dict)."""
    if not isinstance(parsed, dict):
        raise DomainValidationError(
            f"Expected JSON object, got {type(parsed).__name__}"
        )
    return parsed


def _validate_int_setting(name: str, value: object, minimum: int) -> None:
    if isinstance(value, bool) or not isinstance(value, int):
        raise DomainValidationError(
            f"{name} должен быть целым числом, получено {value!r}"
        )
    if value < minimum:
        raise DomainValidationError(
            f"{name} должен быть не меньше {minimum}, получено {value}"
        )


def validate_parser_config(
    *,
    model: str,
    temperature: float,
    timeout: float,
    max_completion_tokens: int,
    max_input_length: int,
    max_history_messages: int,
    max_history_chars: int = DEFAULT_MAX_HISTORY_CHARS,
    max_retries: int = 0,
    reasoning_format: str | None = None,
    reasoning_effort: str | None = None,
    total_timeout: float | None = None,
    fallback_models: Sequence[str] = (),
    rate_limit_max_wait: float = DEFAULT_RATE_LIMIT_MAX_WAIT,
) -> None:
    """Проверяет параметры конфигурации парсера до создания HTTP-клиента."""
    if not isinstance(model, str) or not model.strip():
        raise DomainValidationError("model не должен быть пустым")

    validate_fallback_models_seq(fallback_models)

    if reasoning_format is not None:
        if (
            not isinstance(reasoning_format, str)
            or reasoning_format not in _ALLOWED_REASONING_FORMATS
        ):
            allowed = ", ".join(sorted(_ALLOWED_REASONING_FORMATS))
            raise DomainValidationError(
                f"reasoning_format должен быть одним из ({allowed}) или None, "
                f"получено {reasoning_format!r}"
            )

    if reasoning_effort is not None:
        if (
            not isinstance(reasoning_effort, str)
            or reasoning_effort not in _ALLOWED_REASONING_EFFORTS
        ):
            allowed = ", ".join(sorted(_ALLOWED_REASONING_EFFORTS))
            raise DomainValidationError(
                f"reasoning_effort должен быть одним из ({allowed}) или None, "
                f"получено {reasoning_effort!r}"
            )

    for name, number in (("temperature", temperature), ("timeout", timeout)):
        if isinstance(number, bool) or not isinstance(number, (int, float)):
            raise DomainValidationError(
                f"{name} должен быть числом, получено {number!r}"
            )
    if not (0.0 <= temperature <= 2.0):
        raise DomainValidationError(
            f"temperature должна быть в диапазоне 0.0–2.0, получено {temperature}"
        )
    if not (math.isfinite(timeout) and timeout > 0):
        raise DomainValidationError(
            f"timeout должен быть конечным положительным числом, получено {timeout}"
        )

    if total_timeout is not None:
        if isinstance(total_timeout, bool) or not isinstance(total_timeout, (int, float)):
            raise DomainValidationError(
                f"total_timeout должен быть числом или None, получено {total_timeout!r}"
            )
        if not (math.isfinite(total_timeout) and total_timeout > 0):
            raise DomainValidationError(
                f"total_timeout должен быть конечным положительным числом, получено {total_timeout}"
            )

    if isinstance(rate_limit_max_wait, bool) or not isinstance(
        rate_limit_max_wait, (int, float)
    ):
        raise DomainValidationError(
            f"rate_limit_max_wait должен быть числом, получено {rate_limit_max_wait!r}"
        )
    if not (math.isfinite(rate_limit_max_wait) and rate_limit_max_wait >= 0.0):
        raise DomainValidationError(
            f"rate_limit_max_wait должен быть конечным неотрицательным числом, получено {rate_limit_max_wait}"
        )

    _validate_int_setting("max_completion_tokens", max_completion_tokens, 1)
    _validate_int_setting("max_input_length", max_input_length, 1)
    _validate_int_setting("max_history_messages", max_history_messages, 0)
    _validate_int_setting("max_history_chars", max_history_chars, 1)
    _validate_int_setting("max_retries", max_retries, 0)
