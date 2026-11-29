"""Проверки согласованности моделей и централизованные конвейеры сборки."""

import logging
from collections.abc import Mapping, Sequence
from datetime import datetime, timedelta
from zoneinfo import ZoneInfo

from ..schemas import (
    ErrorCode,
    ExceptionSlot,
    IntervalSlot,
    LLMResponse,
    LLMStatus,
    ParseLogData,
    ParseStatus,
)
from .formatting import format_exception_range_ru
from .normalization import (
    deduplicate_exceptions,
    deduplicate_intervals,
    normalize_exception_data,
    normalize_interval_data,
    normalize_llm_payload,
)
from .validators import (
    MAX_CLARIFICATION_LENGTH,
    MAX_LOG_ERROR_LENGTH,
    MAX_LOG_INPUT_LENGTH,
    MAX_LOG_TIMEZONE_LENGTH,
    MAX_SUMMARY_LENGTH,
    DomainValidationError,
    clean_text,
    is_exception_partially_past,
    is_suspicious_overnight_interval,
    next_whole_minute,
    to_utc,
    validate_datetime_not_numeric,
    validate_datetime_range,
    validate_exception_bounds,
    validate_exception_duration,
    validate_exception_not_in_past,
    validate_exception_tz_offset,
    validate_optional_text_length,
    validate_slot_counts,
    validate_time_hhmm,
    validate_time_range,
    validate_timezone,
)

logger = logging.getLogger(__name__)


def validate_interval_slot_rules(slot: IntervalSlot) -> None:
    """Проверяет формат времени и бизнес-правило несовпадения границ интервала."""
    validate_time_hhmm(slot.start_time)
    validate_time_hhmm(slot.end_time)
    validate_time_range(slot.start_time, slot.end_time)


def validate_exception_slot_rules(
    slot: ExceptionSlot,
    *,
    tz: ZoneInfo | None = None,
    now: datetime | None = None,
) -> None:
    """Проверяет корректность временного диапазона разового исключения по UTC и контексту."""
    validate_datetime_range(slot.start_datetime, slot.end_datetime)
    if now is not None:
        validate_exception_not_in_past(slot.end_datetime, now)
        validate_exception_bounds(
            slot.start_datetime,
            slot.end_datetime,
            now,
            is_free=slot.is_free,
            tz=tz,
        )
    else:
        validate_exception_duration(
            slot.start_datetime, slot.end_datetime, is_free=slot.is_free
        )
    if tz is not None:
        validate_exception_tz_offset(slot.start_datetime, slot.end_datetime, tz)


def _sanitize_pg_text(value: str) -> str:
    """Удаляет NUL-байты и непарные UTF-16 суррогаты (Cs) для безопасной UTF-8 записи в PostgreSQL."""
    return value.replace("\x00", "").encode("utf-8", errors="ignore").decode("utf-8")


def build_parse_log(
    *,
    input_text: object,
    user_timezone: object,
    model_name: str,
    status: ParseStatus,
    parsed_result: dict[str, object] | None = None,
    error_code: ErrorCode | None = None,
    error_message: str | None = None,
    max_input_length: int = MAX_LOG_INPUT_LENGTH,
) -> ParseLogData:
    """Единая точка сборки ParseLogData с очисткой NUL-байтов/суррогатов и усечением полей под лимиты БД."""
    safe_text = _sanitize_pg_text(input_text) if isinstance(input_text, str) else ""
    if len(safe_text) > max_input_length:
        safe_text = safe_text[:max_input_length]
    raw_tz = (
        ""
        if user_timezone is None
        else (user_timezone if isinstance(user_timezone, str) else str(user_timezone))
    )
    safe_tz = _sanitize_pg_text(raw_tz)
    if len(safe_tz) > MAX_LOG_TIMEZONE_LENGTH:
        safe_tz = safe_tz[:MAX_LOG_TIMEZONE_LENGTH]
    safe_model_name = (
        _sanitize_pg_text(model_name) if isinstance(model_name, str) else model_name
    )
    cleaned_error = (
        _sanitize_pg_text(error_message)
        if isinstance(error_message, str)
        else error_message
    )
    safe_error = (
        cleaned_error[:MAX_LOG_ERROR_LENGTH]
        if isinstance(cleaned_error, str) and len(cleaned_error) > MAX_LOG_ERROR_LENGTH
        else cleaned_error
    )
    # По контракту таблицы llm_parse_logs при ошибке в parsed_result всегда записывается {}.
    log_parsed_result = {} if status == "error" else (parsed_result or {})
    return ParseLogData(
        input_text=safe_text,
        parsed_result=log_parsed_result,
        user_timezone=safe_tz,
        model_name=safe_model_name,
        status=status,
        error_code=error_code,
        error_message=safe_error,
    )


def build_parsed_result_dict(
    *,
    status: LLMStatus,
    intervals: Sequence[IntervalSlot] = (),
    exceptions: Sequence[ExceptionSlot] = (),
    summary_ru: str | None = None,
    clarification_message: str | None = None,
) -> dict[str, object]:
    """Формирует JSON-совместимый словарь нормализованного результата для llm_parse_logs."""
    return {
        "status": status,
        "intervals": [slot.model_dump(mode="json") for slot in intervals],
        "exceptions": [exc.model_dump(mode="json") for exc in exceptions],
        "summary_ru": summary_ru,
        "clarification_message": clarification_message,
    }


def _check_response_invariants(
    response: LLMResponse,
    *,
    validate_slots: bool,
) -> None:
    """Проверяет вложенные слоты и согласованность полей LLMResponse со статусом и с логом."""
    if validate_slots:
        validate_slot_counts(response.intervals, response.exceptions)
        for slot in response.intervals:
            validate_interval_slot_rules(slot)
        for exc in response.exceptions:
            validate_exception_slot_rules(exc)

    validate_optional_text_length("summary_ru", response.summary_ru, MAX_SUMMARY_LENGTH)
    validate_optional_text_length(
        "clarification_message",
        response.clarification_message,
        MAX_CLARIFICATION_LENGTH,
    )

    if response.log.status != response.status:
        raise DomainValidationError(
            f"Статус в ответе ({response.status}) не совпадает со статусом в логе ({response.log.status})"
        )
    if response.log.error_code != response.error_code:
        raise DomainValidationError(
            f"Код ошибки в ответе ({response.error_code}) не совпадает с кодом ошибки в логе ({response.log.error_code})"
        )

    if response.status == "success":
        if not response.intervals and not response.exceptions:
            raise DomainValidationError(
                "При status='success' должен быть заполнен хотя бы один "
                "интервал или исключение"
            )
        if not response.summary_ru or not response.summary_ru.strip():
            raise DomainValidationError(
                "При status='success' поле summary_ru обязательно"
            )
        if response.clarification_message is not None:
            raise DomainValidationError(
                "При status='success' поле clarification_message должно быть None"
            )
        if response.error_message is not None or response.error_code is not None:
            raise DomainValidationError(
                "При status='success' поля error_code и error_message должны быть None"
            )
        if response.log.error_message is not None:
            raise DomainValidationError(
                "При status='success' поле log.error_message должно быть None"
            )
        expected_parsed = build_parsed_result_dict(
            status="success",
            intervals=response.intervals,
            exceptions=response.exceptions,
            summary_ru=response.summary_ru,
            clarification_message=None,
        )
        if response.log.parsed_result != expected_parsed:
            raise DomainValidationError(
                "При status='success' поле log.parsed_result должно совпадать с нормализованным ответом"
            )

    elif response.status == "needs_clarification":
        if (
            not response.clarification_message
            or not response.clarification_message.strip()
        ):
            raise DomainValidationError(
                "При status='needs_clarification' поле clarification_message обязательно"
            )
        if response.intervals or response.exceptions:
            raise DomainValidationError(
                "При status='needs_clarification' списки intervals и exceptions "
                "должны быть пустыми"
            )
        if response.summary_ru is not None:
            raise DomainValidationError(
                "При status='needs_clarification' поле summary_ru должно быть None"
            )
        if response.error_message is not None or response.error_code is not None:
            raise DomainValidationError(
                "При status='needs_clarification' поля error_code и error_message "
                "должны быть None"
            )
        if response.log.error_message is not None:
            raise DomainValidationError(
                "При status='needs_clarification' поле log.error_message должно быть None"
            )
        expected_parsed = build_parsed_result_dict(
            status="needs_clarification",
            clarification_message=response.clarification_message,
        )
        if response.log.parsed_result != expected_parsed:
            raise DomainValidationError(
                "При status='needs_clarification' поле log.parsed_result должно совпадать с нормализованным ответом"
            )

    elif response.status == "error":
        if response.error_code is None:
            raise DomainValidationError(
                "При status='error' поле error_code обязательно"
            )
        if not response.error_message or not response.error_message.strip():
            raise DomainValidationError(
                "При status='error' поле error_message обязательно"
            )
        if response.intervals or response.exceptions:
            raise DomainValidationError(
                "При status='error' списки intervals и exceptions должны быть пустыми"
            )
        if (
            response.summary_ru is not None
            or response.clarification_message is not None
        ):
            raise DomainValidationError(
                "При status='error' поля summary_ru и clarification_message "
                "должны быть None"
            )
        if response.log.parsed_result != {}:
            raise DomainValidationError(
                "При status='error' поле log.parsed_result должно быть пустым словарём"
            )
        if not response.log.error_message or not response.log.error_message.strip():
            raise DomainValidationError(
                "При status='error' поле log.error_message обязательно"
            )


def validate_llm_response_rules(response: LLMResponse) -> None:
    """Проверяет вложенные слоты и согласованность полей LLMResponse со статусом и с логом."""
    _check_response_invariants(response, validate_slots=True)


def parse_interval_slot(data: object) -> IntervalSlot:
    """Полный конвейер нормализации, валидации и создания IntervalSlot."""
    if not isinstance(data, Mapping):
        raise DomainValidationError("Элемент intervals должен быть словарём")

    normalized = normalize_interval_data(data)
    slot = IntervalSlot.model_validate(normalized)
    validate_interval_slot_rules(slot)
    return slot


def build_interval_slot(day: int, start_time: str, end_time: str) -> IntervalSlot:
    """Создаёт и валидирует IntervalSlot из типизированных аргументов."""
    return parse_interval_slot(
        {"day": day, "start_time": start_time, "end_time": end_time}
    )


def parse_exception_slot(
    data: object,
    *,
    tz: ZoneInfo | None = None,
    now: datetime | None = None,
) -> ExceptionSlot:
    """Полный конвейер нормализации, валидации и создания ExceptionSlot."""
    if not isinstance(data, Mapping):
        raise DomainValidationError("Элемент exceptions должен быть словарём")

    normalized = normalize_exception_data(data)
    for field_name in ("start_datetime", "end_datetime"):
        if field_name in normalized:
            validate_datetime_not_numeric(normalized[field_name], field_name)
    slot = ExceptionSlot.model_validate(normalized)
    validate_exception_slot_rules(slot, tz=tz, now=now)
    return slot


def build_exception_slot(
    is_free: bool,
    start_datetime: str | datetime,
    end_datetime: str | datetime,
    *,
    tz: ZoneInfo | None = None,
    now: datetime | None = None,
) -> ExceptionSlot:
    """Создаёт и валидирует ExceptionSlot из типизированных аргументов."""
    return parse_exception_slot(
        {
            "is_free": is_free,
            "start_datetime": start_datetime,
            "end_datetime": end_datetime,
        },
        tz=tz,
        now=now,
    )


def _validate_and_merge_slots(
    intervals: Sequence[IntervalSlot],
    exceptions: Sequence[ExceptionSlot],
    *,
    tz: ZoneInfo | None = None,
    now: datetime | None = None,
    freshness_now: datetime | None = None,
    slots_prevalidated: bool = False,
) -> tuple[list[IntervalSlot], list[ExceptionSlot], list[ExceptionSlot]]:
    """Проверяет слоты, дедуплицирует их и выделяет частично прошедшие свободные исключения."""
    effective_now = freshness_now if freshness_now is not None else now
    if not slots_prevalidated:
        validate_slot_counts(intervals, exceptions)
        for slot in intervals:
            validate_interval_slot_rules(slot)
        for exc in exceptions:
            validate_exception_slot_rules(exc, tz=tz, now=now)

    merged_intervals = deduplicate_intervals(intervals)
    merged_exceptions = deduplicate_exceptions(exceptions)

    # Повторно проверяем инварианты ПОСЛЕ слияния (лимит 31/90 дн. и актуальность на effective_now).
    for exc in merged_exceptions:
        validate_exception_slot_rules(exc, tz=tz, now=now)
        if effective_now is not None and effective_now is not now:
            validate_exception_not_in_past(exc.end_datetime, effective_now)

    partially_past_free = [
        exc
        for exc in merged_exceptions
        if effective_now is not None
        and exc.is_free
        and is_exception_partially_past(
            exc.start_datetime, exc.end_datetime, effective_now
        )
    ]
    return merged_intervals, merged_exceptions, partially_past_free


def _assemble_llm_response(
    *,
    status: ParseStatus,
    log: ParseLogData,
    intervals: list[IntervalSlot] | None = None,
    exceptions: list[ExceptionSlot] | None = None,
    summary_ru: str | None = None,
    clarification_message: str | None = None,
    error_code: ErrorCode | None = None,
    error_message: str | None = None,
) -> LLMResponse:
    """Нормализует тексты, синхронизирует пустой лог и собирает проверенный LLMResponse."""
    # Проверяем длину текстовых полей до strip(), чтобы пробелы не обходили лимит.
    validate_optional_text_length("summary_ru", summary_ru, MAX_SUMMARY_LENGTH)
    validate_optional_text_length(
        "clarification_message",
        clarification_message,
        MAX_CLARIFICATION_LENGTH,
    )
    cleaned_summary = clean_text(summary_ru) if summary_ru is not None else None
    cleaned_clarification = (
        clean_text(clarification_message)
        if clarification_message is not None
        else None
    )

    resolved_intervals = intervals if intervals is not None else []
    resolved_exceptions = exceptions if exceptions is not None else []

    if status in ("success", "needs_clarification") and log.parsed_result == {}:
        synced_parsed = build_parsed_result_dict(
            status=status,
            intervals=resolved_intervals,
            exceptions=resolved_exceptions,
            summary_ru=cleaned_summary or None,
            clarification_message=cleaned_clarification or None,
        )
        log = log.model_copy(update={"parsed_result": synced_parsed})

    response = LLMResponse(
        status=status,
        intervals=resolved_intervals,
        exceptions=resolved_exceptions,
        summary_ru=cleaned_summary,
        clarification_message=cleaned_clarification,
        error_code=error_code,
        error_message=error_message,
        log=log,
    )
    _check_response_invariants(response, validate_slots=False)
    return response


def build_llm_response(
    *,
    status: ParseStatus,
    log: ParseLogData,
    intervals: Sequence[IntervalSlot] = (),
    exceptions: Sequence[ExceptionSlot] = (),
    summary_ru: str | None = None,
    clarification_message: str | None = None,
    error_code: ErrorCode | None = None,
    error_message: str | None = None,
    tz: ZoneInfo | None = None,
    now: datetime | None = None,
) -> LLMResponse:
    """Собирает LLMResponse из типизированных объектов с валидацией до и после слияния."""
    merged_intervals, merged_exceptions, partially_past_free = (
        _validate_and_merge_slots(
            intervals,
            exceptions,
            tz=tz,
            now=now,
            slots_prevalidated=False,
        )
    )
    if status == "success" and partially_past_free:
        raise DomainValidationError(
            "Свободное исключение не может начинаться в прошлом (start_datetime < now)"
        )

    return _assemble_llm_response(
        status=status,
        log=log,
        intervals=merged_intervals,
        exceptions=merged_exceptions,
        summary_ru=summary_ru,
        clarification_message=clarification_message,
        error_code=error_code,
        error_message=error_message,
    )


_WEEKDAY_SHORT_RU: dict[int, str] = {
    1: "Пн",
    2: "Вт",
    3: "Ср",
    4: "Чт",
    5: "Пт",
    6: "Сб",
    7: "Вс",
}


def _find_suspicious_overnight_intervals(
    intervals: Sequence[IntervalSlot],
) -> list[IntervalSlot]:
    """Находит сырые ночные слоты > 14 ч в днях без покрытия полных суток 00:00–23:59."""
    full_days = {
        slot.day
        for slot in intervals
        if slot.start_time == "00:00" and slot.end_time == "23:59"
    }
    return [
        slot
        for slot in intervals
        if slot.day not in full_days
        and is_suspicious_overnight_interval(slot.start_time, slot.end_time)
    ]


def _format_bounded_clarification(
    items: Sequence[str],
    *,
    prefix: str,
    suffix: str,
    fallback: str,
    max_length: int | None = None,
) -> str:
    """Склеивает элементы через '; ' в пределах лимита с откатом на ' и др.' или fallback."""
    limit = MAX_CLARIFICATION_LENGTH if max_length is None else max_length
    ellipsis = " и др."
    formatted: list[str] = []
    for item in items:
        candidate = f"{prefix}{'; '.join([*formatted, item])}{suffix}"
        if len(candidate) > limit:
            while (
                formatted
                and len(f"{prefix}{'; '.join(formatted)}{ellipsis}{suffix}") > limit
            ):
                formatted.pop()
            if formatted:
                return f"{prefix}{'; '.join(formatted)}{ellipsis}{suffix}"
            return fallback
        formatted.append(item)
    if not formatted:
        return fallback
    return f"{prefix}{'; '.join(formatted)}{suffix}"


def _build_suspicious_overnight_clarification(
    slots: Sequence[IntervalSlot],
) -> str:
    """Формирует вопрос пользователю о подозрительно длинных ночных интервалах."""
    items = [
        f"{_WEEKDAY_SHORT_RU[slot.day]} {slot.start_time}–{slot.end_time}"
        for slot in slots
    ]
    return _format_bounded_clarification(
        items,
        prefix="Обнаружен подозрительно длинный интервал через полночь: ",
        suffix=". Уточните, пожалуйста, точное время начала и окончания (возможно, границы перепутаны).",
        fallback=(
            "Обнаружены подозрительно длинные интервалы через полночь. "
            "Уточните, пожалуйста, точное время начала и окончания (возможно, границы перепутаны)."
        ),
    )


def _validate_success_conversion_contract(
    summary_ru: str | None,
    clarification_message: str | None,
) -> None:
    """Проверяет текстовые поля success до программной конвертации в needs_clarification."""
    if not summary_ru or not summary_ru.strip():
        raise DomainValidationError(
            "При status='success' поле summary_ru обязательно"
        )
    if clarification_message is not None:
        raise DomainValidationError(
            "При status='success' поле clarification_message должно быть None"
        )


def _convert_success_to_clarification(
    *,
    summary_ru: str | None,
    clarification_message: str | None,
    clarification_text: str,
    reason: str,
    count: int,
    input_text: str,
    user_timezone: str | None,
    model_name: str,
    max_input_length: int,
) -> LLMResponse:
    """Программно переводит проверенный ответ success в needs_clarification с логированием."""
    _validate_success_conversion_contract(summary_ru, clarification_message)
    logger.warning(
        "Программная конвертация success -> needs_clarification: %s: %d",
        reason,
        count,
    )
    log = build_parse_log(
        input_text=input_text,
        user_timezone=user_timezone,
        model_name=model_name,
        status="needs_clarification",
        max_input_length=max_input_length,
    )
    return _assemble_llm_response(
        status="needs_clarification",
        clarification_message=clarification_text,
        log=log,
    )


def _build_partial_past_clarification(
    partially_past: Sequence[ExceptionSlot],
    suggested_start: datetime,
    tz: ZoneInfo,
) -> str:
    """Формирует вопрос пользователю о сохранении оставшейся части свободных исключений."""
    items = [
        format_exception_range_ru(suggested_start, exc.end_datetime, tz)
        for exc in partially_past
    ]
    return _format_bounded_clarification(
        items,
        prefix="Часть указанного свободного времени уже прошла. Сохранить оставшуюся часть: ",
        suffix="?",
        fallback=(
            "Часть указанного свободного времени уже прошла. "
            "Уточните, с какого времени сохранить оставшуюся часть."
        ),
    )


def parse_llm_response(
    data: Mapping[str, object],
    *,
    input_text: str,
    user_timezone: str,
    model_name: str,
    tz: ZoneInfo | None = None,
    now: datetime | None = None,
    clarification_now: datetime | None = None,
    max_input_length: int = MAX_LOG_INPUT_LENGTH,
) -> LLMResponse:
    """Централизованный конвейер разбора сырого JSON-словаря модели в LLMResponse."""
    resolved_tz = tz if tz is not None else validate_timezone(user_timezone)
    normalized = normalize_llm_payload(data)
    effective_now = (
        clarification_now
        if now is not None
        and clarification_now is not None
        and to_utc(clarification_now) > to_utc(now)
        else now
    )

    intervals = [parse_interval_slot(item) for item in normalized["intervals"]]
    exceptions = [
        parse_exception_slot(item, tz=resolved_tz, now=now)
        for item in normalized["exceptions"]
    ]

    merged_intervals, merged_exceptions, partially_past_free = (
        _validate_and_merge_slots(
            intervals,
            exceptions,
            tz=resolved_tz,
            now=now,
            freshness_now=effective_now,
            slots_prevalidated=True,
        )
    )

    # Если модель вернула success с подозрительно длинным сырым ночным слотом
    # (> 14 ч без покрытия полных суток), переводим ответ в needs_clarification.
    suspicious_overnight = _find_suspicious_overnight_intervals(intervals)
    if normalized["status"] == "success" and suspicious_overnight:
        return _convert_success_to_clarification(
            summary_ru=normalized["summary_ru"],
            clarification_message=normalized["clarification_message"],
            clarification_text=_build_suspicious_overnight_clarification(
                suspicious_overnight
            ),
            reason="подозрительных ночных интервалов",
            count=len(suspicious_overnight),
            input_text=input_text,
            user_timezone=resolved_tz.key,
            model_name=model_name,
            max_input_length=max_input_length,
        )

    # Если модель вернула success со свободным исключением, начало которого уже прошло
    # (в пределах текущих суток, end > effective_now), программно переводим ответ в needs_clarification.
    if (
        normalized["status"] == "success"
        and partially_past_free
        and effective_now is not None
    ):
        # Сначала убеждаемся, что сам ответ success не нарушает контракт полей.
        _validate_success_conversion_contract(
            normalized["summary_ru"], normalized["clarification_message"]
        )

        suggested_start = next_whole_minute(effective_now).astimezone(resolved_tz)
        suggested_start_utc = to_utc(suggested_start)
        for exc in partially_past_free:
            if to_utc(exc.end_datetime) - suggested_start_utc < timedelta(minutes=1):
                raise DomainValidationError(
                    "Свободное исключение уже завершается: до конца интервала осталось менее минуты"
                )

        return _convert_success_to_clarification(
            summary_ru=normalized["summary_ru"],
            clarification_message=normalized["clarification_message"],
            clarification_text=_build_partial_past_clarification(
                partially_past_free, suggested_start, resolved_tz
            ),
            reason="частично прошедших свободных исключений",
            count=len(partially_past_free),
            input_text=input_text,
            user_timezone=resolved_tz.key,
            model_name=model_name,
            max_input_length=max_input_length,
        )

    log = build_parse_log(
        input_text=input_text,
        user_timezone=resolved_tz.key,
        model_name=model_name,
        status=normalized["status"],
        max_input_length=max_input_length,
    )
    return _assemble_llm_response(
        status=normalized["status"],
        intervals=merged_intervals,
        exceptions=merged_exceptions,
        summary_ru=normalized["summary_ru"],
        clarification_message=normalized["clarification_message"],
        log=log,
    )
