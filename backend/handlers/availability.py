
"""Обработчики настройки доступности через LLM."""

import asyncio
import logging

from aiogram import F, Router
from aiogram.filters import Command, StateFilter
from aiogram.fsm.context import FSMContext
from aiogram.types import (
    CallbackQuery,
    InlineKeyboardButton,
    InlineKeyboardMarkup,
    Message,
)

from keyboards.keyboards import main_menu
from services.database import save_availability
from services.llm_service import (
    parse_user_availability,
    get_availability_preview,
)
from states.availability import Availability


logger = logging.getLogger(__name__)
router = Router(name="availability")


def confirm_availability_keyboard() -> InlineKeyboardMarkup:
    return InlineKeyboardMarkup(
        inline_keyboard=[
            [
                InlineKeyboardButton(
                    text="Да, верно",
                    callback_data="avail:confirm",
                ),
                InlineKeyboardButton(
                    text="Изменить",
                    callback_data="avail:change",
                ),
            ],
            [
                InlineKeyboardButton(
                    text="Отмена",
                    callback_data="avail:cancel",
                )
            ],
        ]
    )


@router.message(Command("availability"))
@router.message(F.text == "Моя доступность")
async def start_availability(
    message: Message,
    state: FSMContext,
) -> None:
    await state.clear()
    await state.set_state(Availability.waiting_text)

    await message.answer(
        "Напиши, в какие дни и часы ты обычно свободен.\n\n"
        "Примеры:\n"
        "• по будням с 18:00 до 21:00\n"
        "• вторник и четверг после 17:00\n"
        "• суббота весь день, воскресенье до 15:00\n\n"
        "Можно писать как удобно — я разберу."
    )

@router.message(Command("cancel"), StateFilter(Availability))
async def cancel_availability_msg(
    message: Message,
    state: FSMContext,
) -> None:
    await state.clear()
    await message.answer(
        "Действие отменено.",
        reply_markup=main_menu,
    )


@router.message(Command("cancel"), StateFilter(Availability))
async def cancel_availability_msg(
    message: Message,
    state: FSMContext,
) -> None:
    await state.clear()

    await message.answer(
        "Действие отменено.",
        reply_markup=main_menu,
    )


@router.message(Availability.waiting_text)
async def process_availability_text(
    message: Message,
    state: FSMContext,
) -> None:
    if not message.text:
        await message.answer(
            "Пришли текстовое описание расписания."
        )
        return

    data = await state.get_data()
    history = list(data.get("llm_history", []))

    wait_msg = await message.answer(
        "Разбираю расписание..."
    )

    try:
        result = await parse_user_availability(
            text=message.text,
            timezone=data.get(
                "timezone",
                "Europe/Moscow",
            ),
            history=history,
        )

    except ValueError as exc:
        logger.error(
            "LLM configuration error: %s",
            exc,
        )

        await wait_msg.delete()
        await state.set_state(
            Availability.waiting_manual
        )

        await message.answer(
            "Не удалось настроить LLM. Проверь GROQ_API_KEY "
            "в файле .env.\n\n"
            "Можешь попробовать ручной ввод "
            "или отправить /cancel."
        )
        return

    except Exception:
        logger.exception("LLM call failed")

        await wait_msg.delete()
        await state.set_state(
            Availability.waiting_manual
        )

        await message.answer(
            "Не удалось обработать расписание.\n\n"
            "Попробуй ручной ввод или отправь /cancel."
        )
        return

    await wait_msg.delete()

    if result.status == "success":
        if not result.intervals and not result.exceptions:
            await message.answer(
                "Не удалось определить интервалы доступности. "
                "Попробуй описать расписание подробнее."
            )
            return

        preview = get_availability_preview(result)

        await state.update_data(
            availability_intervals=[
                slot.model_dump()
                for slot in result.intervals
            ],
            availability_exceptions=[
                slot.model_dump(mode="json")
                for slot in result.exceptions
            ],
            availability_summary=(
                result.summary_ru or preview
            ),
            availability_raw_text=message.text,
            llm_history=[],
        )

        await state.set_state(
            Availability.confirming
        )

        await message.answer(
            "Вот что я понял:\n\n"
            f"{preview}\n\n"
            "Всё верно?",
            reply_markup=confirm_availability_keyboard(),
        )
        return

    if result.status == "needs_clarification":
        clarification = (
            result.clarification_message
            or "Уточни, пожалуйста, конкретные дни "
               "и временные интервалы."
        )

        history.extend([
            {
                "role": "user",
                "content": message.text,
            },
            {
                "role": "assistant",
                "content": clarification,
            },
        ])

        await state.update_data(
            llm_history=history
        )

        await message.answer(clarification)
        return

    if result.status == "error":
        error_message = (
            result.error_message
            or result.log.error_message
            or "Не удалось разобрать расписание."
        )

        logger.error(
            "Availability parsing error: code=%s, message=%s",
            result.error_code,
            error_message,
        )

        await state.set_state(
            Availability.waiting_manual
        )

        await message.answer(
            f"{error_message}\n\n"
            "Попробуй ручной ввод или отправь /cancel."
        )
        return

    logger.warning(
        "Unknown availability parsing status: %s",
        result.status,
    )

    await message.answer(
        "Получен неизвестный статус разбора расписания. "
        "Попробуй отправить описание ещё раз."
    )


@router.callback_query(
    Availability.confirming,
    F.data == "avail:confirm",
)
async def confirm_availability(
    callback: CallbackQuery,
    state: FSMContext,
) -> None:
    data = await state.get_data()

    intervals = data.get(
        "availability_intervals",
        [],
    )

    exceptions = data.get(
        "availability_exceptions",
        [],
    )

    if not intervals and not exceptions:
        await callback.answer(
            "Нет данных для сохранения.",
            show_alert=True,
        )
        return

    await callback.answer(
        "Сохраняю расписание..."
    )

    try:
        await asyncio.to_thread(
            save_availability,
            telegram_user_id=callback.from_user.id,
            username=callback.from_user.username,
            recurring_slots=intervals,
            exceptions=exceptions,
            timezone=data.get(
                "timezone",
                "Europe/Moscow",
            ),
        )

    except Exception:
        logger.exception(
            "Failed to save availability"
        )

        await callback.message.answer(
            "Не удалось сохранить расписание в PostgreSQL. "
            "Попробуй подтвердить ещё раз."
        )
        return

    summary = data.get(
        "availability_summary",
        "",
    )

    await state.clear()

    await callback.message.edit_text(
        "Готово! Доступность сохранена:\n\n"
        f"{summary}"
    )

    await callback.message.answer(
        "Что дальше?",
        reply_markup=main_menu,
    )


@router.callback_query(
    Availability.confirming,
    F.data == "avail:change",
)
async def change_availability(
    callback: CallbackQuery,
    state: FSMContext,
) -> None:
    await callback.answer()

    await state.clear()
    await state.set_state(
        Availability.waiting_text
    )

    await callback.message.edit_text(
        "Напиши расписание заново."
    )


@router.callback_query(
    F.data == "avail:cancel",
)
async def cancel_availability_cb(
    callback: CallbackQuery,
    state: FSMContext,
) -> None:
    await callback.answer()

    await state.clear()

    await callback.message.edit_text(
        "Действие отменено."
    )

    await callback.message.answer(
        "Главное меню",
        reply_markup=main_menu,
    )


@router.message(Availability.waiting_manual)
async def manual_stub(
    message: Message,
    state: FSMContext,
) -> None:
    await message.answer(
        "Ручной ввод пока в разработке. "
        "Попробуй описать доступность обычным текстом "
        "или отправь /cancel."
    )

    await state.set_state(
        Availability.waiting_text
    )
