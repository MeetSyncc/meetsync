"""Очистка, нормализация входных данных и дедупликация слотов."""

import json
import logging
import re
from collections.abc import Mapping, Sequence
from datetime import datetime, timedelta
from typing import TypedDict

from ..schemas import ExceptionSlot, IntervalSlot, LLMStatus
from .validators import (
    MAX_CLARIFICATION_LENGTH,
    MAX_SUMMARY_LENGTH,
    DomainValidationError,
    clean_text,
    minutes_to_hhmm,
    time_to_minutes,
    to_utc,
    validate_datetime_range,
    validate_optional_text_length,
    validate_slot_counts,
    validate_time_range,
)

logger = logging.getLogger(__name__)

# Закрывающий ``` ищется на границе строки или в конце текста, чтобы не обрезать
# тройные обратные кавычки внутри строковых значений JSON.
_FENCED_BLOCK_RE = re.compile(
    r"```[ \t]*(?:json)?[ \t]*\r?\n?(.*?)(?:\r?\n[ \t]*```[ \t]*(?=\r?\n|$)|```[ \t]*$)",
    re.IGNORECASE | re.DOTALL,
)

FALLBACK_CLARIFICATION = (
    "Не удалось однозначно разобрать расписание. "
    "Уточните, пожалуйста, конкретные дни и время."
)
ALLOWED_PAYLOAD_KEYS: frozenset[str] = frozenset(
    {"status", "intervals", "exceptions", "summary_ru", "clarification_message"}
)


class NormalizedLLMPayload(TypedDict):
    """Нормализованная структура ответа модели до сборки Pydantic-схем."""

    status: LLMStatus
    intervals: list[object]
    exceptions: list[object]
    summary_ru: str | None
    clarification_message: str | None


def _is_inside_json_string(
    text: str,
    lower: str,
    lo: int,
    target_idx: int,
) -> bool:
    """Линейно за O(N) проверяет, находится ли индекс внутри незакрытой JSON-строки."""
    in_string = False
    escaped = False
    idx = lo
    while idx < target_idx:
        ch = text[idx]
        if in_string:
            if escaped:
                escaped = False
            elif ch == "\\":
                escaped = True
            elif ch == '"':
                in_string = False
        elif ch == '"':
            in_string = True
        elif ch == "<" and lower.startswith("<think>", idx):
            close_idx = lower.find("</think>", idx + 7, target_idx)
            if close_idx != -1:
                idx = close_idx + 8
                continue
        idx += 1
    return in_string


# ASCII-таблица 1:1 для регистронезависимого поиска <think>/</think> без сдвига
# индексов на расширяющихся при .lower() символах Unicode (например, 'İ' -> 'i\u0307').
_THINK_TAG_TRANS = str.maketrans("THINK", "think")


def _strip_edge_think(text: str) -> str:
    """Линейно за O(N) удаляет ведущие и хвостовые блоки <think>...</think> без бэктрекинга."""
    lower = text.translate(_THINK_TAG_TRANS)
    n = len(text)
    lo = 0
    while lo < n:
        while lo < n and text[lo].isspace():
            lo += 1
        if not lower.startswith("<think>", lo):
            break
        close_idx = lower.find("</think>", lo + 7)
        if close_idx == -1:
            break
        lo = close_idx + 8

    hi = n
    while hi > lo:
        while hi > lo and text[hi - 1].isspace():
            hi -= 1
        if not lower.endswith("</think>", lo, hi):
            break
        open_idx = lower.rfind("<think>", lo, hi - 8)
        if open_idx == -1:
            break
        if lower.find("</think>", open_idx + 7, hi - 8) != -1:
            break
        if _is_inside_json_string(text, lower, lo, open_idx):
            break
        hi = open_idx

    return text[lo:hi].strip()


def _is_valid_json(text: str) -> bool:
    try:
        json.loads(text)
    except (json.JSONDecodeError, RecursionError):
        return False
    return True


def _extract_json_objects(text: str, *, limit: int = 2) -> list[str]:
    """Извлекает до ``limit`` валидных JSON-объектов (dict), пропуская внешние блоки <think>."""
    decoder = json.JSONDecoder()
    lower = text.translate(_THINK_TAG_TRANS)
    pos = 0
    found: list[str] = []
    while len(found) < limit:
        brace_start = text.find("{", pos)
        if brace_start == -1:
            break
        think_start = lower.find("<think>", pos)
        if think_start != -1 and think_start < brace_start:
            think_end = lower.find("</think>", think_start + 7)
            if think_end != -1:
                pos = think_end + 8
                continue
            break
        try:
            obj, end = decoder.raw_decode(text, brace_start)
        except (json.JSONDecodeError, RecursionError):
            pos = brace_start + 1
            continue
        if isinstance(obj, dict):
            found.append(text[brace_start:end])
            pos = end
            continue
        pos = brace_start + 1
    return found


def strip_model_wrappers(raw: str) -> str:
    """Удаляет ведущие/хвостовые теги <think>, одиночную markdown-обёртку и посторонний текст.

    Если в ответе найдено несколько конкурирующих JSON-объектов (dict), не выбирает
    первый молча и возвращает очищенный исходник, чтобы декодер отклонил ответ.
    """
    cleaned = _strip_edge_think(raw)
    if _is_valid_json(cleaned):
        return cleaned

    fence_candidates: list[tuple[str, re.Match[str]]] = []
    for match in _FENCED_BLOCK_RE.finditer(cleaned):
        candidate = _strip_edge_think(match.group(1))
        if _is_valid_json(candidate):
            fence_candidates.append((candidate, match))
        else:
            objs = _extract_json_objects(candidate, limit=2)
            if len(objs) > 1:
                return cleaned
            if len(objs) == 1:
                fence_candidates.append((objs[0], match))
        if len(fence_candidates) > 1:
            return cleaned

    if len(fence_candidates) == 1:
        extracted_fence, fence_match = fence_candidates[0]
        outside_text = f"{cleaned[:fence_match.start()]}\n{cleaned[fence_match.end():]}"
        if _extract_json_objects(outside_text, limit=1):
            return cleaned
        return extracted_fence

    objs = _extract_json_objects(cleaned, limit=2)
    if len(objs) == 1:
        return objs[0]
    return cleaned


def normalize_optional_text(value: object) -> str | None:
    """Возвращает очищенную от невидимых и управляющих символов непустую строку или None."""
    if isinstance(value, str):
        return clean_text(value) or None
    return None


def normalize_interval_data(data: Mapping[str, object]) -> dict[str, object]:
    """Очищает строковые границы времени в сырых данных интервала."""
    normalized = dict(data)
    for field_name in ("start_time", "end_time"):
        value = normalized.get(field_name)
        if isinstance(value, str):
            normalized[field_name] = value.strip()
    return normalized


def normalize_exception_data(data: Mapping[str, object]) -> dict[str, object]:
    """Очищает строковые даты в сырых данных исключения."""
    normalized = dict(data)
    for field_name in ("start_datetime", "end_datetime"):
        value = normalized.get(field_name)
        if isinstance(value, str):
            normalized[field_name] = value.strip()
    return normalized


def parse_llm_status(raw_status: object) -> LLMStatus:
    """Проверяет статус из ответа модели: допустимы только LLMStatus.

    Статус "error" и любые неизвестные значения — ошибка валидации; в
    needs_clarification они не преобразуются.
    """
    if not isinstance(raw_status, str):
        raise DomainValidationError(
            "Поле 'status' в ответе модели должно быть строкой"
        )
    if raw_status == "success":
        return "success"
    if raw_status == "needs_clarification":
        return "needs_clarification"
    raise DomainValidationError(
        "Недопустимый статус в ответе модели "
        "(разрешены только 'success' и 'needs_clarification')"
    )


def normalize_llm_payload(data: Mapping[str, object]) -> NormalizedLLMPayload:
    """Приводит сырой словарь ответа модели к согласованному виду по статусу."""
    unknown_keys = set(data.keys()) - ALLOWED_PAYLOAD_KEYS
    if unknown_keys:
        raise DomainValidationError(
            f"Недопустимые поля в ответе модели (количество: {len(unknown_keys)})"
        )

    if "status" not in data:
        raise DomainValidationError(
            "В ответе модели отсутствует обязательное поле 'status'"
        )

    status = parse_llm_status(data["status"])

    for field_name, max_len in (
        ("summary_ru", MAX_SUMMARY_LENGTH),
        ("clarification_message", MAX_CLARIFICATION_LENGTH),
    ):
        if field_name in data:
            validate_optional_text_length(field_name, data[field_name], max_len)

    raw_intervals = data.get("intervals")
    raw_exceptions = data.get("exceptions")
    if raw_intervals is not None and not isinstance(raw_intervals, list):
        raise DomainValidationError("Поле intervals должно быть списком или null")
    if raw_exceptions is not None and not isinstance(raw_exceptions, list):
        raise DomainValidationError("Поле exceptions должно быть списком или null")

    if status == "needs_clarification":
        dropped_fields: list[str] = []
        if raw_intervals:
            dropped_fields.append("intervals")
        if raw_exceptions:
            dropped_fields.append("exceptions")
        if normalize_optional_text(data.get("summary_ru")) is not None:
            dropped_fields.append("summary_ru")
        if dropped_fields:
            logger.warning(
                "При status='needs_clarification' отброшены непустые поля: %s",
                ", ".join(dropped_fields),
            )

        raw_clarification = normalize_optional_text(data.get("clarification_message"))
        if raw_clarification is None:
            logger.warning(
                "При status='needs_clarification' отсутствует clarification_message; "
                "подставлен FALLBACK_CLARIFICATION"
            )
        clarification = raw_clarification or FALLBACK_CLARIFICATION
        return NormalizedLLMPayload(
            status="needs_clarification",
            intervals=[],
            exceptions=[],
            summary_ru=None,
            clarification_message=clarification,
        )

    intervals_val = [] if raw_intervals is None else raw_intervals
    exceptions_val = [] if raw_exceptions is None else raw_exceptions
    validate_slot_counts(intervals_val, exceptions_val)

    return NormalizedLLMPayload(
        status="success",
        intervals=intervals_val,
        exceptions=exceptions_val,
        summary_ru=normalize_optional_text(data.get("summary_ru")),
        clarification_message=normalize_optional_text(
            data.get("clarification_message")
        ),
    )


_MINUTES_PER_DAY = 1440
_LAST_MINUTE_OF_DAY = 1439
_MAX_WEEK_CARRY_PASSES = 8


def _interval_to_minutes(slot: IntervalSlot) -> tuple[int, int]:
    """Переводит start_time и end_time интервала в минуты с учётом перехода через полночь."""
    validate_time_range(slot.start_time, slot.end_time)
    start_m = time_to_minutes(slot.start_time)
    end_m = time_to_minutes(slot.end_time)
    if end_m <= start_m:
        end_m += _MINUTES_PER_DAY
    return start_m, end_m


def _merge_day_spans(spans: list[list[int]]) -> list[list[int]]:
    """Сливает пересекающиеся и смежные интервалы [start_m, end_m] одного дня."""
    ordered = sorted(spans, key=lambda span: (span[0], span[1]))
    merged: list[list[int]] = []
    for start_m, end_m in ordered:
        if not merged:
            merged.append([start_m, end_m])
            continue
        _, last_end = merged[-1]
        if start_m <= last_end:
            merged[-1][1] = max(last_end, end_m)
        else:
            merged.append([start_m, end_m])
    return merged


def _carry_over_full_days(spans_by_day: dict[int, list[list[int]]]) -> None:
    """Сливает окна внутри дней и переносит избыток >= 24 ч на следующий день недели."""
    for _ in range(_MAX_WEEK_CARRY_PASSES):
        carried = False
        carries: dict[int, list[list[int]]] = {}
        for day in sorted(spans_by_day):
            merged = _merge_day_spans(spans_by_day[day])
            kept: list[list[int]] = []
            next_day = day % 7 + 1
            for start_m, end_m in merged:
                if end_m - start_m >= _MINUTES_PER_DAY and end_m > _MINUTES_PER_DAY:
                    kept.append([start_m, _MINUTES_PER_DAY])
                    carries.setdefault(next_day, []).append(
                        [0, end_m - _MINUTES_PER_DAY]
                    )
                    carried = True
                else:
                    kept.append([start_m, end_m])
            spans_by_day[day] = kept

        if not carried:
            break
        for next_day, extra_spans in carries.items():
            spans_by_day.setdefault(next_day, []).extend(extra_spans)


def _trim_overnight_tails(spans_by_day: dict[int, list[list[int]]]) -> None:
    """Обрезает утренние окна дня N % 7 + 1, уже покрытые ночным хвостом дня N."""
    overnight_tail_for_day: dict[int, int] = {}
    for day, spans in spans_by_day.items():
        next_day = day % 7 + 1
        for _, end_m in spans:
            if end_m > _MINUTES_PER_DAY:
                tail_end = end_m - _MINUTES_PER_DAY
                prev_tail = overnight_tail_for_day.get(next_day, 0)
                if tail_end > prev_tail:
                    overnight_tail_for_day[next_day] = tail_end

    for day, tail_end in overnight_tail_for_day.items():
        if day not in spans_by_day:
            continue
        trimmed: list[list[int]] = []
        for start_m, end_m in spans_by_day[day]:
            if start_m < tail_end:
                if end_m <= tail_end:
                    continue
                trimmed.append([tail_end, end_m])
            else:
                trimmed.append([start_m, end_m])
        spans_by_day[day] = trimmed


def deduplicate_intervals(
    intervals: Sequence[IntervalSlot],
) -> list[IntervalSlot]:
    """Сливает пересекающиеся и смежные интервалы с учётом переходов через полночь.

    - Дни возвращаются в каноническом ISO-порядке (1..7).
    - В рамках одного дня смежные и перекрывающиеся слоты объединяются.
    - При покрытии 24 часов и более избыточный хвост за 24:00 переносится
      на следующий день ``day % 7 + 1`` и сливается с его слотами.
    - Хвост ночного интервала дня N (после 00:00) не дублируется с утренними
      слотами дня N % 7 + 1: перекрывающаяся утренняя часть следующего дня
      обрезается или удаляется без потери доступности.
    - Полное покрытие суток [00:00, 00:00 след. дня] (0..1440) нормализуется
      в «весь день» 00:00–23:59 только после вычитания утреннего хвоста.
    """
    if not intervals:
        return []

    spans_by_day: dict[int, list[list[int]]] = {}
    for slot in intervals:
        start_m, end_m = _interval_to_minutes(slot)
        spans_by_day.setdefault(slot.day, []).append([start_m, end_m])

    _carry_over_full_days(spans_by_day)
    _trim_overnight_tails(spans_by_day)

    result: list[IntervalSlot] = []
    for day in sorted(spans_by_day):
        for start_m, end_m in spans_by_day[day]:
            if start_m == 0 and end_m == _MINUTES_PER_DAY:
                end_m = _LAST_MINUTE_OF_DAY
            start_str = minutes_to_hhmm(start_m)
            end_str = minutes_to_hhmm(end_m)
            validate_time_range(start_str, end_str)
            result.append(
                IntervalSlot(
                    day=day,
                    start_time=start_str,
                    end_time=end_str,
                )
            )

    return result


def _is_midnight_seam(
    prev_end: datetime,
    prev_end_utc: datetime,
    curr_start_utc: datetime,
) -> bool:
    """Проверяет 1-секундный суточный стык: конец в 23:59:59 и старт ровно через 1 секунду."""
    return (
        curr_start_utc - prev_end_utc == timedelta(seconds=1)
        and prev_end.hour == 23
        and prev_end.minute == 59
        and prev_end.second == 59
        and prev_end.microsecond == 0
    )


def _merge_same_flag_exceptions(slots: list[ExceptionSlot]) -> list[ExceptionSlot]:
    """Сливает пересекающиеся, стыкующиеся встык и смежные через 23:59:59->00:00:00 слоты с одинаковым is_free."""
    if not slots:
        return []
    sorted_slots = sorted(
        slots,
        key=lambda s: (to_utc(s.start_datetime), to_utc(s.end_datetime)),
    )
    merged: list[ExceptionSlot] = [sorted_slots[0]]
    for current in sorted_slots[1:]:
        prev = merged[-1]
        prev_end_utc = to_utc(prev.end_datetime)
        curr_start_utc = to_utc(current.start_datetime)
        curr_end_utc = to_utc(current.end_datetime)

        if curr_start_utc <= prev_end_utc or _is_midnight_seam(
            prev.end_datetime, prev_end_utc, curr_start_utc
        ):
            new_start = prev.start_datetime
            new_end = (
                prev.end_datetime
                if prev_end_utc >= curr_end_utc
                else current.end_datetime
            )
            validate_datetime_range(new_start, new_end)
            merged[-1] = ExceptionSlot(
                is_free=prev.is_free,
                start_datetime=new_start,
                end_datetime=new_end,
            )
        else:
            merged.append(current)
    return merged


def deduplicate_exceptions(
    exceptions: Sequence[ExceptionSlot],
) -> list[ExceptionSlot]:
    """Проверяет конфликты разных is_free за O(N log N) и сливает пересекающиеся/смежные слоты."""
    if not exceptions:
        return []

    indexed: list[tuple[datetime, datetime, ExceptionSlot]] = [
        (to_utc(e.start_datetime), to_utc(e.end_datetime), e)
        for e in exceptions
    ]
    indexed.sort(key=lambda item: (item[0], item[1]))

    max_free_end: datetime | None = None
    max_busy_end: datetime | None = None

    for start_utc, end_utc, slot in indexed:
        if slot.is_free:
            if max_busy_end is not None and start_utc < max_busy_end:
                raise DomainValidationError(
                    "Конфликт исключений: пересекаются слоты с is_free=False и is_free=True"
                )
            if max_free_end is None or end_utc > max_free_end:
                max_free_end = end_utc
        else:
            if max_free_end is not None and start_utc < max_free_end:
                raise DomainValidationError(
                    "Конфликт исключений: пересекаются слоты с is_free=True и is_free=False"
                )
            if max_busy_end is None or end_utc > max_busy_end:
                max_busy_end = end_utc

    free_slots = [e for e in exceptions if e.is_free]
    busy_slots = [e for e in exceptions if not e.is_free]

    merged_free = _merge_same_flag_exceptions(free_slots)
    merged_busy = _merge_same_flag_exceptions(busy_slots)

    combined = merged_free + merged_busy
    combined.sort(key=lambda s: (to_utc(s.start_datetime), to_utc(s.end_datetime)))
    return combined
