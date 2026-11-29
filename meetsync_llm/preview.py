"""Детерминированное форматирование предпросмотра расписания для подтверждения пользователем."""

from zoneinfo import ZoneInfo

from .schemas import IntervalSlot, LLMResponse
from .validation import DomainValidationError, format_exception_range_ru, validate_timezone

_WEEKDAY_NAMES_RU: dict[int, str] = {
    1: "Понедельник",
    2: "Вторник",
    3: "Среда",
    4: "Четверг",
    5: "Пятница",
    6: "Суббота",
    7: "Воскресенье",
}


def _format_interval_slot(slot: IntervalSlot) -> str:
    text = f"{slot.start_time}–{slot.end_time}"
    if slot.end_time < slot.start_time and slot.end_time != "00:00":
        return f"{text} (через полночь)"
    return text


def format_preview_ru(
    response: LLMResponse,
    timezone: str | ZoneInfo | None = None,
) -> str:
    """Строит детерминированный plain-text предпросмотр из слотов ``LLMResponse``.

    - Работает строго со статусом ``"success"``; для остальных статусов или при
      отсутствии слотов выбрасывает ``DomainValidationError``.
    - При ``timezone=None`` берёт ``response.log.user_timezone`` и проверяет его
      через ``validate_timezone`` (без молчаливой подмены).
    - Отображает уже нормализованные ``intervals`` и ``exceptions`` в двух явных
      разделах (с пометкой приоритета исключений), не изменяя и не вычитая слоты.
    - Возвращает чистый plain-text без Telegram HTML/Markdown разметки.
    """
    if not isinstance(response, LLMResponse):
        raise DomainValidationError("response должен быть экземпляром LLMResponse")
    if response.status != "success":
        raise DomainValidationError(
            "Предпросмотр доступен только для ответа со статусом 'success'"
        )
    if not response.intervals and not response.exceptions:
        raise DomainValidationError("Нет интервалов и исключений для предпросмотра")

    if timezone is None:
        tz = validate_timezone(response.log.user_timezone)
    elif isinstance(timezone, ZoneInfo):
        if not timezone.key:
            raise DomainValidationError(
                "Объект ZoneInfo должен содержать непустой ключ часового пояса (key)"
            )
        tz = timezone
    else:
        tz = validate_timezone(timezone)

    if response.intervals and timezone is not None:
        source_tz = validate_timezone(response.log.user_timezone)
        if tz.key != source_tz.key:
            raise DomainValidationError(
                "Нельзя менять часовой пояс предпросмотра при наличии повторяющихся "
                "интервалов: недельный шаблон привязан к поясу профиля"
            )

    sections: list[str] = [f"Часовой пояс: {tz.key}"]

    if response.intervals:
        slots_by_day: dict[int, list[str]] = {}
        for slot in response.intervals:
            slots_by_day.setdefault(slot.day, []).append(_format_interval_slot(slot))
        interval_lines = ["Повторяющееся свободное время:"]
        for day in sorted(slots_by_day):
            day_name = _WEEKDAY_NAMES_RU[day]
            interval_lines.append(f"- {day_name}: {', '.join(slots_by_day[day])}")
        sections.append("\n".join(interval_lines))

    if response.exceptions:
        exception_lines = [
            "Разовые исключения (имеют приоритет над повторяющимся расписанием):"
        ]
        for exc in response.exceptions:
            label = "Свободен" if exc.is_free else "Занят"
            range_text = format_exception_range_ru(
                exc.start_datetime, exc.end_datetime, tz
            )
            exception_lines.append(f"- {label}: {range_text}")
        sections.append("\n".join(exception_lines))

    return "\n\n".join(sections)
