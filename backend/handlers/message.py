
"""Обработчики главного меню и поиска встреч."""

import re
import asyncio
import logging

from aiogram import Router, F
from aiogram.filters import Command, CommandStart, StateFilter
from aiogram.fsm.context import FSMContext
from aiogram.types import Message

from services.database import (
    get_existing_usernames,
    get_user_meetings,
)

from states.state import Meeting
from keyboards.keyboards import (
    main_menu,
    participants_keyboard,
    date_keyboard,
    confirm_keyboard,
)

from services.meeting import (
    parse_date_period,
    validate_date_period,
    parse_time_period,
    validate_and_search,
)


router = Router()
logger = logging.getLogger(__name__)


@router.message(CommandStart())
async def start(message: Message, state: FSMContext):
    await state.clear()

    await message.answer(
        "Привет! Я MeetSync. "
        "Помогу найти общее свободное время для встречи.",
        reply_markup=main_menu,
    )


@router.message(Command("help"))
@router.message(F.text == "Помощь")
async def help_command(message: Message, state: FSMContext):
    await state.clear()

    await message.answer(
        "«Моя доступность» — настройка расписания.\n"
        "«Найти время» — создание встречи.\n"
        "«Просмотр запланированных встреч» — список твоих встреч.\n"
        "Для отмены отправь /cancel.",
        reply_markup=main_menu,
    )


@router.message(Command("cancel"))
async def cancel(message: Message, state: FSMContext):
    await state.clear()

    await message.answer(
        "Действие отменено.",
        reply_markup=main_menu,
    )

@router.message(F.text == "Просмотр запланированных встреч")
async def show_planned_meetings(
    message: Message,
    state: FSMContext,
):
    await state.clear()

    try:
        meetings = await asyncio.to_thread(
            get_user_meetings,
            message.from_user.id,
        )

    except Exception:
        logger.exception("Failed to load user meetings")

        await message.answer(
            "Не удалось загрузить запланированные встречи. "
            "Попробуй ещё раз.",
            reply_markup=main_menu,
        )
        return

    if not meetings:
        await message.answer(
            "Запланированных встреч нет.",
            reply_markup=main_menu,
        )
        return

    status_labels = {
        "proposed": "Ожидает подтверждения",
        "confirmed": "Подтверждена",
    }

    result = ["Твои запланированные встречи:\n"]

    for index, meeting in enumerate(meetings, start=1):
        start = meeting["start_datetime"]

        date_label = start.strftime("%d.%m.%Y")
        time_label = start.strftime("%H:%M")

        organizer = meeting["organizer_username"]

        if organizer:
            organizer = f"@{organizer}"
        else:
            organizer = "Не указан"

        status = status_labels.get(
            meeting["status"],
            meeting["status"],
        )

        result.append(
            f"{index}. Встреча №{meeting['meeting_id']}\n"
            f"Дата: {date_label}\n"
            f"Время: {time_label}\n"
            f"Продолжительность: {meeting['duration_minutes']} мин.\n"
            f"Организатор: {organizer}\n"
            f"Статус: {status}\n"
            f"Участники: {meeting['participants']}\n"
        )

    await message.answer(
        "\n".join(result),
        reply_markup=main_menu,
    )


@router.message(F.text == "Найти время")
async def find_time_start(
    message: Message,
    state: FSMContext,
):
    await state.clear()
    await state.set_state(Meeting.waiting_participants)

    await message.answer(
        "Давай подберём время. "
        "Выбери способ добавления участников.\n"
        "Указывай Telegram username через @.",
        reply_markup=participants_keyboard,
    )


@router.message(Meeting.waiting_participants)
async def save_participants(
    message: Message,
    state: FSMContext,
):
    if not message.text:
        await message.answer(
            "Отправь Telegram username текстом."
        )
        return

    raw_names = re.split(r"[,;]+", message.text)

    names = []
    seen = set()

    for item in raw_names:
        username = (
            item.strip()
            .lstrip("@")
            .strip()
            .lower()
        )

        if not username:
            continue

        if not re.fullmatch(r"[a-z0-9_]{5,32}", username):
            await message.answer(
                f"Некорректный Telegram username: @{username}.\n"
                "Проверь написание и попробуй ещё раз."
            )
            return

        if username not in seen:
            names.append(username)
            seen.add(username)

    if not names:
        await message.answer(
            "Введи хотя бы один Telegram username."
        )
        return

    if len(names) > 20:
        await message.answer(
            "Можно добавить не больше 20 участников."
        )
        return

    try:
        # Проверяем всех пользователей одним запросом к БД.
        existing_users = await asyncio.to_thread(
            get_existing_usernames,
            names,
        )

    except Exception:
        logger.exception("User existence check failed")

        await message.answer(
            "Не удалось проверить пользователей в базе данных. "
            "Попробуй ещё раз."
        )
        return

    missing_users = [
        username
        for username in names
        if username not in existing_users
    ]

    if missing_users:
        await message.answer(
            "Следующие пользователи не найдены в MeetSync:\n"
            + "\n".join(
                "• @" + username
                for username in missing_users
            )
            + "\n\nПроверь username или попроси пользователей "
              "зарегистрироваться в боте."
        )
        return

    await state.update_data(
        participants=names
    )

    await state.set_state(Meeting.waiting_date)

    await message.answer(
        "Участники найдены и добавлены:\n"
        + "\n".join(
            "• @" + name
            for name in names
        )
        + "\n\nНа какие дни искать время?",
        reply_markup=date_keyboard,
    )


@router.message(Meeting.waiting_date)
async def manual_date(
    message: Message,
    state: FSMContext,
):
    text = (message.text or "").strip()

    try:
        start, end = parse_date_period(text)
    except ValueError:
        await message.answer(
            "Введи дату или период в формате ДД.ММ-ДД.ММ, "
            "например 10.12-15.12."
        )
        return

    valid, error = validate_date_period(start, end)

    if not valid:
        await message.answer(error)
        return

    await state.update_data(
        date_period=text,
        date_start=start.isoformat(),
        date_end=end.isoformat(),
    )

    await state.set_state(Meeting.confirming_date)

    await message.answer(
        f"Ищем с {start:%d.%m.%Y} "
        f"по {end:%d.%m.%Y}. Верно?",
        reply_markup=confirm_keyboard("date"),
    )


@router.message(Meeting.waiting_custom_time)
async def manual_time(
    message: Message,
    state: FSMContext,
):
    text = (message.text or "").strip()

    try:
        start, end = parse_time_period(text)
    except ValueError:
        await message.answer(
            "Введи время в формате ЧЧ:ММ-ЧЧ:ММ, "
            "например 14:00-18:00."
        )
        return

    normalized_period = (
        f"{start.strftime('%H:%M')}-"
        f"{end.strftime('%H:%M')}"
    )

    await state.update_data(
        time_period=normalized_period,
        time_start=start.strftime("%H:%M"),
        time_end=end.strftime("%H:%M"),
        time_label="свой период",
    )

    await state.set_state(Meeting.confirming_time)

    await message.answer(
        f"Ищем время с {start:%H:%M} "
        f"до {end:%H:%M}. Верно?",
        reply_markup=confirm_keyboard("time"),
    )


@router.message(Meeting.waiting_custom_duration)
async def custom_duration(
    message: Message,
    state: FSMContext,
):
    value = (message.text or "").strip()

    try:
        duration = int(value)
    except ValueError:
        await message.answer(
            "Введи целое число минут от 1 до 1440."
        )
        return

    if not 1 <= duration <= 1440:
        await message.answer(
            "Введи целое число минут от 1 до 1440."
        )
        return

    await validate_and_search(
        message,
        state,
        duration,
        initiator_telegram_user_id=message.from_user.id,
    )


@router.message(StateFilter(None))
async def unknown(message: Message):
    await message.answer(
        "Не понял сообщение. Используй кнопки меню или /help. "
        "Для отмены — /cancel.",
        reply_markup=main_menu,
    )
