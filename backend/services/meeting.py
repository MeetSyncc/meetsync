"""Сервис поиска времени и создания встреч."""

from __future__ import annotations

import asyncio
import logging
import re
from datetime import date, datetime, time, timedelta
from typing import Any
from zoneinfo import ZoneInfo

from aiogram.types import InlineKeyboardButton, InlineKeyboardMarkup

from keyboards.keyboards import slots_keyboard
from services.database import create_meeting, get_connection
from services.meeting_search import (
    AvailabilityDataMissingError,
    find_common_times,
)
from states.state import Meeting


logger = logging.getLogger(__name__)


def parse_date_period(value: str) -> tuple[date, date]:
    """Разбирает одну дату или период дат формата ДД.ММ[-ДД.ММ]."""
    value = value.strip()
    parts = re.split(r"\s*-\s*", value)

    if len(parts) not in (1, 2):
        raise ValueError("Используй формат ДД.ММ или ДД.ММ-ДД.ММ.")

    today = date.today()

    def parse_one(part: str, year: int) -> date:
        part = part.strip()

        for fmt in ("%d.%m.%Y", "%d.%m"):
            try:
                if fmt == "%d.%m":
                    return datetime.strptime(
                        f"{part}.{year}",
                        "%d.%m.%Y",
                    ).date()

                return datetime.strptime(part, fmt).date()

            except ValueError:
                continue

        raise ValueError(f"Не удалось распознать дату: {part}")

    start = parse_one(parts[0], today.year)

    if len(parts) == 1:
        if start < today:
            start = start.replace(year=today.year + 1)
        return start, start

    end = parse_one(parts[1], start.year)

    if end < start and "%Y" not in parts[1]:
        end = parse_one(parts[1], start.year + 1)

    if start < today and "%Y" not in parts[0]:
        start = start.replace(year=today.year + 1)
        if end < start:
            end = end.replace(year=today.year + 1)

    return start, end


def validate_date_period(
    start: date,
    end: date,
) -> tuple[bool, str]:
    """Проверяет корректность периода поиска."""
    today = date.today()

    if not isinstance(start, date) or not isinstance(end, date):
        return False, "Не удалось распознать даты."

    if end < start:
        return False, "Дата окончания не может быть раньше даты начала."

    if start < today:
        return False, "Нельзя искать встречу в прошлом."

    if (end - start).days > 90:
        return False, "Период поиска не должен превышать 90 дней."

    return True, ""


def parse_time_period(value: str) -> tuple[time, time]:
    """Разбирает временной интервал формата ЧЧ:ММ-ЧЧ:ММ."""
    parts = re.split(r"\s*-\s*", value.strip())

    if len(parts) != 2:
        raise ValueError("Используй формат ЧЧ:ММ-ЧЧ:ММ.")

    try:
        start = time.fromisoformat(parts[0])
        end = time.fromisoformat(parts[1])
    except ValueError as error:
        raise ValueError(
            "Некорректное время. Пример: 14:00-18:00."
        ) from error

    if start == end:
        raise ValueError("Начало и конец периода не могут совпадать.")

    return start, end


def validate_time_period(
    start: time,
    end: time,
) -> tuple[bool, str]:
    """Проверяет временной интервал."""
    if start == end:
        return False, "Начало и конец периода не могут совпадать."

    return True, ""


async def find_common_times_async(
    usernames: list[str],
    start_date: date,
    end_date: date,
    start_time: time,
    end_time: time,
    duration: int,
    initiator_telegram_user_id: int,
    chat_id: int | None = None,
) -> list[dict[str, Any]]:
    """Запускает поиск общих интервалов в отдельном потоке."""
    return await asyncio.to_thread(
        find_common_times,
        usernames,
        start_date,
        end_date,
        start_time,
        end_time,
        duration,
        initiator_telegram_user_id,
        chat_id,
        5,
    )


def filter_future_slots(
    slots: list[dict[str, Any]],
) -> list[dict[str, Any]]:
    """Удаляет варианты, время которых уже прошло."""
    now = datetime.now().astimezone()
    result = []

    for slot in slots:
        start = slot.get("start")

        if not isinstance(start, datetime):
            continue

        if start.tzinfo is None:
            continue

        if start > now:
            result.append(slot)

    return result


def _serialize_slots(
    slots: list[dict[str, Any]],
) -> list[dict[str, Any]]:
    """Преобразует datetime в ISO-строки для хранения в FSM."""
    result = []

    for slot in slots:
        start = slot["start"]
        end = slot["end"]

        result.append({
            "start": start.isoformat(),
            "end": end.isoformat(),
            "duration": slot.get("duration"),
        })

    return result


def _get_search_parameters(
    data: dict[str, Any],
) -> tuple[date, date, time, time]:
    """Получает даты и время из данных FSM."""
    if data.get("date_start") and data.get("date_end"):
        start_date = date.fromisoformat(data["date_start"])
        end_date = date.fromisoformat(data["date_end"])
    elif data.get("date_period"):
        start_date, end_date = data["date_period"]
    else:
        raise ValueError("Сначала выбери период поиска.")

    if data.get("time_start") and data.get("time_end"):
        start_time = time.fromisoformat(data["time_start"])
        end_time = time.fromisoformat(data["time_end"])
    elif data.get("time_period"):
        start_time, end_time = data["time_period"]
    else:
        start_time = time(0, 0)
        end_time = time(23, 59)

    return start_date, end_date, start_time, end_time


async def validate_and_search(
    message,
    state,
    duration: int,
    initiator_telegram_user_id: int,
) -> None:
    """Проверяет параметры и запускает поиск общих свободных слотов."""
    data = await state.get_data()

    try:
        participants = data.get("participants", [])

        if not participants:
            await message.answer(
                "Список участников пуст. Добавь участников заново."
            )
            await state.set_state(Meeting.waiting_participants)
            return

        start_date, end_date, start_time, end_time = (
            _get_search_parameters(data)
        )

        valid, error = validate_date_period(start_date, end_date)
        if not valid:
            await message.answer(error)
            await state.set_state(Meeting.waiting_date)
            return

        valid, error = validate_time_period(start_time, end_time)
        if not valid:
            await message.answer(error)
            await state.set_state(Meeting.waiting_custom_time)
            return

        if not isinstance(duration, int) or duration <= 0:
            await message.answer("Некорректная длительность встречи.")
            return

        await message.answer("Ищу общие свободные интервалы...")

        slots = await find_common_times_async(
            usernames=participants,
            start_date=start_date,
            end_date=end_date,
            start_time=start_time,
            end_time=end_time,
            duration=duration,
            initiator_telegram_user_id=initiator_telegram_user_id,
            chat_id=message.chat.id,
        )

        slots = filter_future_slots(slots)

        if not slots:
            await message.answer(
                "Не удалось найти подходящее время.\n"
                "Можно расширить период поиска или выбрать "
                "меньшую длительность встречи.",
                reply_markup=InlineKeyboardMarkup(
                    inline_keyboard=[
                        [
                            InlineKeyboardButton(
                                text="Изменить период",
                                callback_data="notfound:period",
                            )
                        ],
                        [
                            InlineKeyboardButton(
                                text="Изменить длительность",
                                callback_data="notfound:duration",
                            )
                        ],
                        [
                            InlineKeyboardButton(
                                text="Изменить участников",
                                callback_data="notfound:participants",
                            )
                        ],
                    ]
                ),
            )
            return

        serialized_slots = _serialize_slots(slots[:5])

        await state.update_data(
            slots=serialized_slots,
            duration=duration,
        )
        await state.set_state(Meeting.choosing_slot)

        await message.answer(
            "Нашёл подходящие варианты. Выбери удобное время:",
            reply_markup=slots_keyboard(serialized_slots),
        )

    except AvailabilityDataMissingError as error:
        await message.answer(
            "У следующих участников ещё не заполнена доступность:\n"
            + ", ".join(f"@{name}" for name in error.usernames)
        )

    except PermissionError as error:
        await message.answer(
            f"Нет доступа к расписанию некоторых участников.\n{error}"
        )

    except ValueError as error:
        await message.answer(str(error))

    except Exception:
        logger.exception("Ошибка поиска общих свободных интервалов")
        await message.answer(
            "Во время поиска произошла ошибка. Попробуй позже."
        )


def _get_telegram_ids(usernames: list[str]) -> dict[str, int]:
    """Получает Telegram ID участников по username."""
    normalized = [
        str(username).strip().lstrip("@").lower()
        for username in usernames
        if username
    ]

    if not normalized:
        return {}

    with get_connection() as connection:
        with connection.cursor() as cursor:
            cursor.execute(
                """
                SELECT
                    LOWER(telegram_username) AS username,
                    telegram_user_id
                FROM users
                WHERE LOWER(telegram_username) = ANY(%s)
                  AND telegram_username IS NOT NULL
                """,
                (normalized,),
            )

            return {
                row["username"]: row["telegram_user_id"]
                for row in cursor.fetchall()
            }


async def send_invitations(
    data: dict[str, Any],
    bot,
    creator_telegram_user_id: int,
    creator_username: str | None,
) -> dict[str, Any]:
    """Создаёт встречу и отправляет приглашения участникам."""
    participants = data.get("participants", [])
    selected_slot = data.get("selected_slot")
    duration = data.get("duration")
    chat_id = data.get("chat_id")

    if not participants:
        raise ValueError("Не указаны участники встречи.")

    if not isinstance(selected_slot, dict):
        raise ValueError("Не выбран временной интервал.")

    start = datetime.fromisoformat(selected_slot["start"])
    end = datetime.fromisoformat(selected_slot["end"])

    if start.tzinfo is None or end.tzinfo is None:
        raise ValueError("Время встречи должно содержать часовой пояс.")
    if start <= datetime.now(start.tzinfo):
        raise ValueError(
            "Выбранное время уже прошло. Повтори поиск."
        )
    if end <= start:
        raise ValueError("Окончание встречи должно быть позже начала.")

    if not isinstance(duration, int) or duration <= 0:
        raise ValueError("Некорректная длительность встречи.")

    actual_duration = int((end - start).total_seconds() // 60)

    if actual_duration != duration:
        raise ValueError(
            "Длительность выбранного интервала не совпадает "
            "с заданной длительностью встречи."
        )

    meeting_result = await asyncio.to_thread(
        create_meeting,
        creator_telegram_user_id,
        creator_username,
        participants,
        start,
        duration,
        chat_id,
    )

    meeting_id = meeting_result["meeting_id"]
    invitees = meeting_result.get("invitees", [])

    telegram_ids = await asyncio.to_thread(
        _get_telegram_ids,
        invitees,
    )

    sent = []
    failed = []

    keyboard = InlineKeyboardMarkup(
        inline_keyboard=[
            [
                InlineKeyboardButton(
                    text="Принять",
                    callback_data=f"meeting:accept:{meeting_id}",
                ),
                InlineKeyboardButton(
                    text="Отклонить",
                    callback_data=f"meeting:decline:{meeting_id}",
                ),
            ]
        ]
    )

    timezone_label = start.strftime("%Z")
    invitation_text = (
        "Тебя пригласили на встречу!\n\n"
        f"Дата: {start:%d.%m.%Y}\n"
        f"Время: {start:%H:%M}–{end:%H:%M} ({timezone_label})\n"
        f"Продолжительность: {duration} мин.\n"
        f"Организатор: @{creator_username or 'пользователь'}\n"
        f"Номер встречи: {meeting_id}\n\n"
        "Подтверди или отклони участие."
    )

    for username in invitees:
        normalized = username.strip().lstrip("@").lower()
        telegram_id = telegram_ids.get(normalized)

        if telegram_id is None:
            failed.append(username)
            continue

        try:
            await bot.send_message(
                telegram_id,
                invitation_text,
                reply_markup=keyboard,
            )
            sent.append(username)

        except Exception:
            logger.exception(
                "Не удалось отправить приглашение пользователю %s",
                username,
            )
            failed.append(username)

    return {
        "meeting_id": meeting_id,
        "sent": sent,
        "failed": failed,
        "total": len(invitees),
    }
