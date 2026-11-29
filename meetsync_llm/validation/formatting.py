"""Форматирование дат и интервалов для сообщений пользователю (на русском, plain text)."""

from datetime import datetime
from zoneinfo import ZoneInfo

_WEEKDAY_SHORT_RU: dict[int, str] = {
    1: "пн",
    2: "вт",
    3: "ср",
    4: "чт",
    5: "пт",
    6: "сб",
    7: "вс",
}


def _format_date_ru(dt: datetime) -> str:
    """Форматирует дату с кратким русским названием дня недели: ``25.11.2026 (ср)``."""
    return f"{dt:%d.%m.%Y} ({_WEEKDAY_SHORT_RU[dt.isoweekday()]})"


def format_utc_offset(dt: datetime, *, prefix: str = "") -> str:
    """Форматирует смещение часового пояса в виде '+03:00' или 'UTC+03:00'."""
    raw = dt.strftime("%z")
    formatted = f"{raw[:3]}:{raw[3:]}" if len(raw) == 5 else raw
    return f"{prefix}{formatted}"


def _is_ambiguous_local_time(dt_local: datetime) -> bool:
    """Возвращает True, если локальное время попадает в повторяющийся час перевода часов (DST fold)."""
    return (
        dt_local.replace(fold=0).utcoffset()
        != dt_local.replace(fold=1).utcoffset()
    )


def _needs_seconds_precision(start_local: datetime, end_local: datetime) -> bool:
    """Возвращает True, если границы попадают в одну локальную минуту или содержат значимые секунды."""
    same_minute = (
        start_local.date() == end_local.date()
        and start_local.hour == end_local.hour
        and start_local.minute == end_local.minute
        and start_local.utcoffset() == end_local.utcoffset()
    )
    if same_minute:
        return True
    if start_local.second != 0:
        return True
    is_end_of_day = (
        end_local.hour == 23
        and end_local.minute == 59
        and end_local.second == 59
    )
    return end_local.second != 0 and not is_end_of_day


def format_exception_range_ru(
    start_datetime: datetime,
    end_datetime: datetime,
    tz: ZoneInfo,
) -> str:
    """Форматирует диапазон исключения в поясе ``tz``.

    Один календарный день: ``24.11.2026 (вт) с 18:07 до 23:59``.
    Несколько дней: ``24.11.2026 (вт) 18:07 — 26.11.2026 (чт) 12:00``.
    При смене смещения UTC или попадании границы в повторяющийся час DST явно добавляет
    UTC-смещения; при значимых ненулевых секундах отображает ``ЧЧ:ММ:СС``.
    """
    start_local = start_datetime.astimezone(tz)
    end_local = end_datetime.astimezone(tz)
    show_offsets = (
        start_local.utcoffset() != end_local.utcoffset()
        or _is_ambiguous_local_time(start_local)
        or _is_ambiguous_local_time(end_local)
    )
    time_fmt = (
        "%H:%M:%S" if _needs_seconds_precision(start_local, end_local) else "%H:%M"
    )
    start_time_str = start_local.strftime(time_fmt)
    end_time_str = end_local.strftime(time_fmt)
    if show_offsets:
        start_time_str = (
            f"{start_time_str} ({format_utc_offset(start_local, prefix='UTC')})"
        )
        end_time_str = (
            f"{end_time_str} ({format_utc_offset(end_local, prefix='UTC')})"
        )

    start_date = _format_date_ru(start_local)
    if start_local.date() == end_local.date():
        return f"{start_date} с {start_time_str} до {end_time_str}"

    end_date = _format_date_ru(end_local)
    return f"{start_date} {start_time_str} — {end_date} {end_time_str}"
