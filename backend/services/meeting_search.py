
"""Поиск общих свободных слотов с учётом часовых поясов,
регулярной доступности, исключений и существующих встреч.
"""

from __future__ import annotations

from datetime import date, datetime, time, timedelta, timezone
from typing import Any
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

from services.database import get_intervals_by_usernames


class AvailabilityDataMissingError(Exception):
    """У одного или нескольких участников нет данных о доступности."""

    def __init__(self, usernames: list[str]):
        self.usernames = usernames
        super().__init__(
            "Нет данных о доступности: " + ", ".join(usernames)
        )


def _parse_date(value: Any) -> date:
    """Преобразует значение в date."""
    if isinstance(value, datetime):
        return value.date()

    if isinstance(value, date):
        return value

    return date.fromisoformat(str(value))


def _parse_time(value: Any) -> time:
    """Преобразует значение в time."""
    if isinstance(value, time):
        return value.replace(tzinfo=None)

    return time.fromisoformat(str(value))


def _get_timezone(value: str | None) -> ZoneInfo:
    """Возвращает часовой пояс участника."""
    try:
        return ZoneInfo(value or "Europe/Moscow")
    except (ZoneInfoNotFoundError, TypeError):
        return ZoneInfo("Europe/Moscow")


def _to_utc(value: datetime) -> datetime:
    """Переводит datetime в UTC после проверки часового пояса."""
    if value.tzinfo is None or value.utcoffset() is None:
        raise ValueError(
            "Дата и время должны содержать часовой пояс"
        )

    return value.astimezone(timezone.utc)


def _merge_intervals(
    intervals: list[tuple[datetime, datetime]],
) -> list[tuple[datetime, datetime]]:
    """Объединяет пересекающиеся и соприкасающиеся интервалы."""
    if not intervals:
        return []

    intervals = sorted(intervals, key=lambda item: item[0])
    merged = [intervals[0]]

    for start, end in intervals[1:]:
        previous_start, previous_end = merged[-1]

        if start <= previous_end:
            merged[-1] = (
                previous_start,
                max(previous_end, end),
            )
        else:
            merged.append((start, end))

    return merged


def _subtract_intervals(
    base_intervals: list[tuple[datetime, datetime]],
    busy_intervals: list[tuple[datetime, datetime]],
) -> list[tuple[datetime, datetime]]:
    """Вычитает занятые интервалы из свободных."""
    result = list(base_intervals)

    for busy_start, busy_end in _merge_intervals(busy_intervals):
        new_result = []

        for free_start, free_end in result:
            if (
                busy_end <= free_start
                or busy_start >= free_end
            ):
                new_result.append((free_start, free_end))
                continue

            if free_start < busy_start:
                new_result.append((free_start, busy_start))

            if busy_end < free_end:
                new_result.append((busy_end, free_end))

        result = new_result

        if not result:
            break

    return result

def _parse_time(value: str | time) -> time:
    if isinstance(value, time):
        return value
    return time.fromisoformat(str(value))

def _intersect_intervals(
    first: list[tuple[datetime, datetime]],
    second: list[tuple[datetime, datetime]],
) -> list[tuple[datetime, datetime]]:
    """Находит пересечение двух наборов интервалов."""
    first = _merge_intervals(first)
    second = _merge_intervals(second)

    result = []
    i = 0
    j = 0

    while i < len(first) and j < len(second):
        start = max(first[i][0], second[j][0])
        end = min(first[i][1], second[j][1])

        if start < end:
            result.append((start, end))

        if first[i][1] < second[j][1]:
            i += 1
        else:
            j += 1

    return _merge_intervals(result)


def _get_search_windows(
    start_date: date,
    end_date: date,
    start_time: time,
    end_time: time,
    timezone_name: str,
) -> list[tuple[datetime, datetime]]:
    """Создаёт временные окна поиска в UTC."""
    user_timezone = _get_timezone(timezone_name)
    windows = []

    current_date = start_date

    while current_date <= end_date:
        local_start = datetime.combine(
            current_date,
            start_time,
            tzinfo=user_timezone,
        )
        local_end = datetime.combine(
            current_date,
            end_time,
            tzinfo=user_timezone,
        )

        if local_end <= local_start:
            local_end += timedelta(days=1)

        start_utc = _to_utc(local_start)
        end_utc = _to_utc(local_end)

        if start_utc < end_utc:
            windows.append((start_utc, end_utc))

        current_date += timedelta(days=1)

    return _merge_intervals(windows)


def _has_availability_data(
    participant: dict[str, Any],
) -> bool:
    """Проверяет, есть ли у участника хотя бы один источник данных."""
    return bool(
        participant.get("intervals")
        or participant.get("exceptions")
    )


def _get_participant_availability(
    participant: dict[str, Any],
    search_windows: list[tuple[datetime, datetime]],
    range_start: datetime,
    range_end: datetime,
) -> list[tuple[datetime, datetime]]:
    """
    Формирует свободные интервалы участника.

    Учитывает:
    - регулярные интервалы;
    - ночные интервалы;
    - свободные исключения;
    - занятые исключения;
    - подтверждённые встречи.
    """
    user_timezone = _get_timezone(participant.get("timezone"))

    recurring_intervals = []

    current_date = range_start.astimezone(user_timezone).date()
    last_date = range_end.astimezone(user_timezone).date()

    # Дополнительный день нужен для интервалов,
    # начинающихся накануне и заканчивающихся после полуночи.
    current_date -= timedelta(days=1)

    while current_date <= last_date:
        weekday = current_date.isoweekday()

        for item in participant.get("intervals", []):
            try:
                item_day = int(item["day"])
                if item_day != weekday:
                    continue

                start_time = _parse_time(item["start_time"])
                end_time = _parse_time(item["end_time"])

                local_start = datetime.combine(
                    current_date,
                    start_time,
                    tzinfo=user_timezone,
                )
                local_end = datetime.combine(
                    current_date,
                    end_time,
                    tzinfo=user_timezone,
                )

                if end_time < start_time:
                    local_end += timedelta(days=1)

                start_utc = _to_utc(local_start)
                end_utc = _to_utc(local_end)

                if end_utc <= range_start or start_utc >= range_end:
                    continue

                recurring_intervals.append((
                    max(start_utc, range_start),
                    min(end_utc, range_end),
                ))

            except (KeyError, TypeError, ValueError):
                continue

        current_date += timedelta(days=1)

    free_intervals = _merge_intervals(recurring_intervals)

    # Свободные исключения добавляются к регулярному расписанию.
    free_exceptions = []
    busy_exceptions = []

    for item in participant.get("exceptions", []):
        try:
            start = _to_utc(item["start_datetime"])
            end = _to_utc(item["end_datetime"])

            start = max(start, range_start)
            end = min(end, range_end)

            if start >= end:
                continue

            if item["is_free"]:
                free_exceptions.append((start, end))
            else:
                busy_exceptions.append((start, end))

        except (KeyError, TypeError, ValueError):
            continue

    free_intervals = _merge_intervals(
        free_intervals + free_exceptions
    )

    # Подтверждённые встречи всегда исключаются из свободного времени.
    busy_meetings = []

    for meeting in participant.get("meetings", []):
        try:
            start = _to_utc(meeting["start_datetime"])
            duration = int(meeting["duration_minutes"])

            if duration <= 0:
                continue

            end = start + timedelta(minutes=duration)

            start = max(start, range_start)
            end = min(end, range_end)

            if start < end:
                busy_meetings.append((start, end))

        except (KeyError, TypeError, ValueError):
            continue

    busy_intervals = _merge_intervals(
        busy_exceptions + busy_meetings
    )

    free_intervals = _subtract_intervals(
        free_intervals,
        busy_intervals,
    )

    return _intersect_intervals(
        free_intervals,
        search_windows,
    )


def find_common_times(
    usernames: list[str],
    start_date: date,
    end_date: date,
    start_time: time,
    end_time: time,
    duration: int,
    initiator_telegram_user_id: int | None = None,
    chat_id: int | None = None,
    max_results: int = 5,
) -> list[dict[str, Any]]:
    """
    Находит общие свободные слоты участников.

    Результат возвращается в часовом поясе инициатора.
    """
    if not usernames:
        raise ValueError("Список участников пуст")

    if (
        not isinstance(duration, int)
        or isinstance(duration, bool)
        or duration <= 0
    ):
        raise ValueError("Некорректная продолжительность встречи")

    if (
        not isinstance(max_results, int)
        or isinstance(max_results, bool)
        or max_results <= 0
    ):
        raise ValueError("max_results должен быть положительным числом")

    if end_date < start_date:
        raise ValueError("Дата окончания раньше даты начала")

    if start_time == end_time:
        raise ValueError("Начало и конец временного окна совпадают")

    data = get_intervals_by_usernames(
        usernames,
        initiator_telegram_user_id=initiator_telegram_user_id,
        chat_id=chat_id,
        range_start=datetime.combine(
            start_date - timedelta(days=1),
            time.min,
            tzinfo=timezone.utc,
        ),
        range_end=datetime.combine(
            end_date + timedelta(days=2),
            time.min,
            tzinfo=timezone.utc,
        ),
    )

    participants = data.get("participants", {})
    access_denied = data.get("access_denied", [])

    if access_denied:
        raise PermissionError(
            "Нет доступа к расписанию пользователей: "
            + ", ".join(access_denied)
        )

    normalized_usernames = list(dict.fromkeys(
        str(username).strip().lstrip("@").lower()
        for username in usernames
    ))

    missing = [
        username
        for username in normalized_usernames
        if username not in participants
    ]

    if missing:
        raise ValueError(
            "Не найдены пользователи в базе данных: "
            + ", ".join(missing)
        )

    no_availability = [
        username
        for username in normalized_usernames
        if not _has_availability_data(participants[username])
    ]

    if no_availability:
        raise AvailabilityDataMissingError(no_availability)

    initiator_timezone_name = data.get(
        "initiator_timezone",
        "Europe/Moscow",
    )
    initiator_timezone = _get_timezone(initiator_timezone_name)

    search_windows = _get_search_windows(
        start_date,
        end_date,
        start_time,
        end_time,
        initiator_timezone_name,
    )

    if not search_windows:
        return []

    range_start = search_windows[0][0]
    range_end = search_windows[-1][1]

    common_intervals = None

    for username in normalized_usernames:
        participant = participants[username]

        participant_intervals = _get_participant_availability(
            participant,
            search_windows,
            range_start,
            range_end,
        )

        if common_intervals is None:
            common_intervals = participant_intervals
        else:
            common_intervals = _intersect_intervals(
                common_intervals,
                participant_intervals,
            )

        if not common_intervals:
            return []

    required_duration = timedelta(minutes=duration)
    results = []

    for interval_start, interval_end in common_intervals or []:
        current_start = interval_start

        while (
            current_start + required_duration <= interval_end
            and len(results) < max_results
        ):
            current_end = current_start + required_duration

            results.append({
                "start": current_start.astimezone(initiator_timezone),
                "end": current_end.astimezone(initiator_timezone),
                "duration": duration,
            })

            current_start = current_end

        if len(results) >= max_results:
            break

    return results
