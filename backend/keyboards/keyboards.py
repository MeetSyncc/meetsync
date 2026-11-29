from datetime import datetime, timedelta, timezone
from zoneinfo import ZoneInfo

from aiogram.types import (
    ReplyKeyboardMarkup,
    KeyboardButton,
    InlineKeyboardMarkup,
    InlineKeyboardButton,
)


MOSCOW_TZ = ZoneInfo("Europe/Moscow")

WEEKDAYS_RU = [
    "Пн",
    "Вт",
    "Ср",
    "Чт",
    "Пт",
    "Сб",
    "Вс",
]


main_menu = ReplyKeyboardMarkup(
    keyboard=[
        [KeyboardButton(text="Моя доступность")],
        [KeyboardButton(text="Найти время")],
        [KeyboardButton(text="Просмотр запланированных встреч")],
        [KeyboardButton(text="Помощь")],
    ],
    resize_keyboard=True,
)


def make_inline(rows):
    return InlineKeyboardMarkup(
        inline_keyboard=[
            [
                InlineKeyboardButton(
                    text=title,
                    callback_data=data,
                )
                for title, data in row
            ]
            for row in rows
        ]
    )


participants_keyboard = make_inline([
    [("Список контактов", "participants:contacts")],
    [("Ввести вручную", "participants:manual")],
    [("Отмена", "cancel")],
])


date_keyboard = make_inline([
    [
        ("Сегодня", "date:today"),
        ("Завтра", "date:tomorrow"),
    ],
    [("На этой неделе", "date:week")],
    [("Выбрать дату вручную", "date:manual")],
    [("Отмена", "cancel")],
])


time_keyboard = make_inline([
    [("Любое время", "time:any")],
    [
        ("Утро", "time:morning"),
        ("День", "time:day"),
        ("Вечер", "time:evening"),
    ],
    [("Свой период", "time:custom")],
    [("Отмена", "cancel")],
])


duration_keyboard = make_inline([
    [
        ("30 минут", "duration:30"),
        ("1 час", "duration:60"),
    ],
    [("3 часа", "duration:180")],
    [("Свой вариант", "duration:custom")],
    [("Отмена", "cancel")],
])


def confirm_keyboard(prefix):
    if prefix == "invite":
        return make_inline([
            [
                ("Отправить", "invite:send"),
                ("Назад", "invite:back"),
            ],
            [("Отмена", "cancel")],
        ])

    return make_inline([
        [
            ("Да, верно", f"{prefix}:confirm"),
            ("Изменить", f"{prefix}:change"),
        ],
        [("Отмена", "cancel")],
    ])


def _timezone_label(value):
    offset = value.utcoffset()

    if offset is None:
        return "UTC"

    total_minutes = int(offset.total_seconds() // 60)
    sign = "+" if total_minutes >= 0 else "−"

    hours, minutes = divmod(abs(total_minutes), 60)

    return f"UTC{sign}{hours:02d}:{minutes:02d}"


def slots_keyboard(slots):
    rows = []

    for index, slot in enumerate(slots):
        start = datetime.fromisoformat(slot["start"])
        end = datetime.fromisoformat(slot["end"])

        if start.tzinfo is None:
            start = start.replace(tzinfo=MOSCOW_TZ)

        if end.tzinfo is None:
            end = end.replace(tzinfo=start.tzinfo)

        end = end.astimezone(start.tzinfo)

        weekday = WEEKDAYS_RU[start.weekday()]

        if start.date() == end.date():
            end_label = end.strftime("%H:%M")
        else:
            end_label = end.strftime("%d.%m %H:%M")

        timezone_label = _timezone_label(start)

        title = (
            f"{index + 1}. {weekday}, "
            f"{start:%d.%m %H:%M}–{end_label} "
            f"{timezone_label}"
        )

        rows.append([
            (title, f"slot:{index}")
        ])

    rows.append([
        ("Отмена", "cancel")
    ])

    return make_inline(rows)