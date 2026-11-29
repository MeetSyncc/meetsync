
import asyncio
import logging
import re
from datetime import date, datetime, timedelta

from aiogram import Bot
from aiogram.exceptions import TelegramAPIError
from aiogram.fsm.context import FSMContext
from aiogram.types import Message, InlineKeyboardMarkup, InlineKeyboardButton

from states.state import Meeting
from keyboards.keyboards import make_inline, slots_keyboard
from services.meeting_search import (
    AvailabilityDataMissingError,
    find_common_times as search_common_times,
)
from services.database import create_meeting

logger = logging.getLogger(__name__)


def _parse_day_month(value: str, year: int) -> date | None:
    match = re.fullmatch(r"(\d{2})\.(\d{2})", value)

    if not match:
        return None

    day = int(match.group(1))
    month = int(match.group(2))

    try:
        return date(year, month, day)
    except ValueError:
        return None


def parse_date_period(value: str):
    value = (
        value.strip()
        .replace(" ", "")
        .replace("–", "-")
        .replace("—", "-")
    )

    match = re.fullmatch(
        r"(\d{2}\.\d{2})(?:-(\d{2}\.\d{2}))?",
        value,
    )

    if not match:
        return None

    today = date.today()
    start_text = match.group(1)
    end_text = match.group(2)

    # Ищем ближайший год, в котором существует указанная дата.
    start = None

    for year in range(today.year, today.year + 9):
        candidate = _parse_day_month(start_text, year)

        if candidate is not None:
            start = candidate
            break

    if start is None:
        return None

    if end_text is None:
        return start, start

    end = _parse_day_month(end_text, start.year)

    if end is None:
        # Например, 29.12–05.01.
        end = _parse_day_month(end_text, start.year + 1)

    elif end < start:
        end = _parse_day_month(end_text, start.year + 1)

    if end is None:
        return None

    return start, end


def validate_date_period(start, end):
    today = date.today()

    if end < start:
        return "Ошибка: конечная дата не может быть раньше начальной."

    if start < today:
        return "Ошибка: выбранная дата уже прошла. Укажи будущие даты."

    if (end - start).days > 30:
        return (
            "Период поиска слишком большой. "
            "Выбери диапазон не больше 30 дней."
        )

    return None


def parse_time_period(value):
    value = (
        value.strip()
        .replace(" ", "")
        .replace("–", "-")
        .replace("—", "-")
    )

    match = re.fullmatch(
        r"(\d{2}:\d{2})-(\d{2}:\d{2})",
        value,
    )

    if not match:
        return None

    try:
        start = datetime.strptime(
            match.group(1),
            "%H:%M",
        ).time()

        end = datetime.strptime(
            match.group(2),
            "%H:%M",
        ).time()

    except ValueError:
        return None

    if start == end:
        return None

    return start, end


def period_minutes(start, end):
    start_minutes = start.hour * 60 + start.minute
    end_minutes = end.hour * 60 + end.minute

    if end_minutes < start_minutes:
        end_minutes += 24 * 60

    return end_minutes - start_minutes


async def find_common_times(meeting_data):
    return await asyncio.to_thread(
        search_common_times,
        meeting_data,
    )


def filter_future_slots(slots):
    """Проверяет формат вариантов и исключает прошедшее время."""

    result = []

    for slot in slots:
        try:
            start = datetime.fromisoformat(slot["start"])
            end = datetime.fromisoformat(slot["end"])

            if start.tzinfo is None or end.tzinfo is None:
                continue

            if end <= start:
                continue

            if end <= datetime.now(start.tzinfo):
                continue

            result.append(slot)

        except (KeyError, TypeError, ValueError):
            continue

    return result


async def validate_and_search(
    message: Message,
    state: FSMContext,
    duration: int,
    initiator_telegram_user_id: int | None = None,
):
    if (
        not isinstance(duration, int)
        or isinstance(duration, bool)
        or duration < 1
        or duration > 1440
    ):
        await message.answer(
            "Длительность должна составлять от 1 до 1440 минут."
        )
        await state.set_state(Meeting.waiting_custom_duration)
        return

    data = await state.get_data()

    if not data.get("participants"):
        await message.answer("Сначала добавь участников.")
        await state.set_state(Meeting.waiting_participants)
        return

    if not data.get("date_start") or not data.get("date_end"):
        await message.answer("Сначала укажи дату поиска.")
        await state.set_state(Meeting.waiting_date)
        return

    if not data.get("time_start") or not data.get("time_end"):
        await message.answer("Сначала укажи время поиска.")
        await state.set_state(Meeting.waiting_time_choice)
        return

    try:
        date_start = date.fromisoformat(data["date_start"])
        date_end = date.fromisoformat(data["date_end"])

        start_time = datetime.strptime(
            data["time_start"],
            "%H:%M",
        ).time()

        end_time = datetime.strptime(
            data["time_end"],
            "%H:%M",
        ).time()

    except (TypeError, ValueError):
        await message.answer(
            "Не удалось прочитать дату или время. "
            "Введи данные заново."
        )
        await state.set_state(Meeting.waiting_date)
        return

    date_error = validate_date_period(
        date_start,
        date_end,
    )

    if date_error:
        await message.answer(date_error)
        await state.set_state(Meeting.waiting_date)
        return

    if period_minutes(start_time, end_time) < duration:
        await message.answer(
            "Выбранный период меньше длительности встречи. "
            "Увеличь период или сократи длительность.",
            reply_markup=make_inline([
                [("Изменить период", "fix:time")],
                [("Изменить длительность", "fix:duration")],
                [("Отмена", "cancel")],
            ]),
        )
        return

    await state.update_data(
        duration=duration,
        initiator_telegram_user_id=(
            initiator_telegram_user_id or message.from_user.id
        ),
        chat_id=(
            message.chat.id
            if message.chat.type in ("group", "supergroup")
            else None
        ),
    )

    await message.answer(
        "Проверяю доступность участников..."
    )

    data = await state.get_data()

    try:
        slots = await find_common_times(data)

    except AvailabilityDataMissingError as exc:
        usernames = ", ".join(
            "@" + username
            for username in exc.usernames
        )

        await message.answer(
            "Не хватает данных о доступности у следующих участников: "
            f"{usernames}.\n\n"
            "Попроси их заполнить расписание и повтори поиск."
        )
        return

    except PermissionError:
        logger.exception("Access denied during availability search")
        await message.answer(
            "Нет доступа к расписанию одного или нескольких участников."
        )
        return

    except Exception:
        logger.exception("Availability search failed")
        await message.answer(
            "Не удалось выполнить поиск. "
            "Проверь подключение к базе данных."
        )
        return

    slots = filter_future_slots(slots)

    if not slots:
        await message.answer(
            "К сожалению, общего времени не нашлось. Что делаем?",
            reply_markup=make_inline([
                [("Расширить период", "notfound:period")],
                [("Сократить длительность", "notfound:duration")],
                [("Уточнить участников", "notfound:participants")],
                [("Отмена", "cancel")],
            ]),
        )
        return

    slots.sort(
        key=lambda slot: datetime.fromisoformat(slot["start"])
    )

    slots = slots[:3]

    await state.update_data(slots=slots)
    await state.set_state(Meeting.choosing_slot)

    await message.answer(
        f"Нашёл {len(slots)} вариантов. Выбери удобный:",
        reply_markup=slots_keyboard(slots),
    )


async def send_invitations(
    meeting_data,
    bot: Bot,
    creator_telegram_user_id: int,
    creator_username=None,
):
    """Создаёт встречу в БД и отправляет приглашения участникам."""

    participants = meeting_data.get("participants") or []
    selected_slot = meeting_data.get("selected_slot")
    duration = meeting_data.get("duration")

    if not participants or not selected_slot or not duration:
        raise ValueError(
            "Не хватает данных для создания встречи."
        )

    try:
        duration = int(duration)

        if duration < 1 or duration > 1440:
            raise ValueError(
                "Некорректная длительность встречи."
            )

        start = datetime.fromisoformat(
            selected_slot["start"]
        )

        end = datetime.fromisoformat(
            selected_slot["end"]
        )

    except (KeyError, TypeError, ValueError) as exc:
        raise ValueError(
            "Некорректные данные выбранного времени."
        ) from exc

    if start.tzinfo is None or end.tzinfo is None:
        raise ValueError(
            "У времени встречи должен быть указан часовой пояс."
        )

    if end <= start:
        raise ValueError(
            "Время окончания должно быть позже начала."
        )

    actual_duration = int(
        (end - start).total_seconds() // 60
    )

    if actual_duration != duration:
        raise ValueError(
            "Длительность выбранного интервала "
            "не совпадает с заданной."
        )

    meeting = await asyncio.to_thread(
        create_meeting,
        creator_telegram_id=creator_telegram_user_id,
        creator_username=creator_username,
        participants=participants,
        start_datetime=start,
        duration=duration,
    )

    if not meeting or not meeting.get("meeting_id"):
        raise RuntimeError(
            "Не удалось создать встречу в базе данных."
        )

    meeting_id = meeting["meeting_id"]
    invitees = meeting.get("invitees", [])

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

    message_text = (
        "📅 Приглашение на встречу!\n\n"
        f"Дата: {start:%d.%m.%Y}\n"
        f"Время: {start:%H:%M}–{end:%H:%M}\n"
        f"Длительность: {duration} минут\n"
        f"Номер встречи: {meeting_id}\n\n"
        "Подтверди своё участие:"
    )

    sent = []
    failed = []

    for user in invitees:
        telegram_id = user.get("telegram_user_id")

        if not telegram_id:
            failed.append(
                user.get(
                    "telegram_username",
                    "неизвестный пользователь",
                )
            )
            continue

        try:
            await bot.send_message(
                chat_id=telegram_id,
                text=message_text,
                reply_markup=keyboard,
            )

            sent.append(telegram_id)

        except TelegramAPIError:
            logger.exception(
                "Не удалось отправить приглашение пользователю %s",
                telegram_id,
            )

            failed.append(
                user.get("telegram_username") or str(telegram_id)
            )

    logger.info(
        "Meeting %s created. Invitations sent: %s, failed: %s",
        meeting_id,
        len(sent),
        len(failed),
    )

    return {
        "meeting_id": meeting_id,
        "sent": sent,
        "failed": failed,
        "total": len(invitees),
    }
