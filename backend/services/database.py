"""Работа с PostgreSQL: пользователи, доступность, приватность и встречи."""

from __future__ import annotations
import logging
from contextlib import contextmanager
from datetime import date, datetime, time, timedelta, timezone
from typing import Any
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

import psycopg
from psycopg.rows import dict_row
from config import DATABASE_URL


logger = logging.getLogger(__name__)

DAY_MAP = {
    "monday": 1, "mon": 1, "понедельник": 1, "пн": 1,
    "tuesday": 2, "tue": 2, "вторник": 2, "вт": 2,
    "wednesday": 3, "wed": 3, "среда": 3, "ср": 3,
    "thursday": 4, "thu": 4, "четверг": 4, "чт": 4,
    "friday": 5, "fri": 5, "пятница": 5, "пт": 5,
    "saturday": 6, "sat": 6, "суббота": 6, "сб": 6,
    "sunday": 7, "sun": 7, "воскресенье": 7, "вс": 7,
}

DAY_NAMES = {
    1: "понедельник",
    2: "вторник",
    3: "среда",
    4: "четверг",
    5: "пятница",
    6: "суббота",
    7: "воскресенье",
}


@contextmanager
def get_connection():
    """Открывает соединение и транзакцию с PostgreSQL."""
    if not DATABASE_URL:
        raise RuntimeError("Не задан DATABASE_URL")

    with psycopg.connect(
        DATABASE_URL,
        row_factory=dict_row,
    ) as connection:
        yield connection


def normalize_day(value: Any) -> int | None:
    """Преобразует день недели в ISO-номер от 1 до 7."""
    if isinstance(value, int) and not isinstance(value, bool):
        return value if 1 <= value <= 7 else None

    if value is None:
        return None

    normalized = str(value).strip().lower().rstrip(".")

    if normalized.isdigit():
        number = int(normalized)
        return number if 1 <= number <= 7 else None

    return DAY_MAP.get(normalized)


def normalize_time(value: Any) -> time | None:
    """Преобразует значение в datetime.time."""
    if isinstance(value, time):
        return value.replace(tzinfo=None)

    if value is None:
        return None

    try:
        return time.fromisoformat(str(value).strip())
    except (TypeError, ValueError):
        return None


def _validate_timezone(timezone_name: str) -> str:
    """Проверяет существование часового пояса IANA."""
    try:
        ZoneInfo(timezone_name)
    except (ZoneInfoNotFoundError, TypeError):
        raise ValueError(
            f"Некорректный часовой пояс: {timezone_name}"
        )

    return timezone_name


def _parse_aware_datetime(value: Any) -> datetime:
    """Преобразует значение в datetime с часовым поясом."""
    if isinstance(value, datetime):
        result = value
    else:
        text = str(value).strip().replace("Z", "+00:00")
        result = datetime.fromisoformat(text)

    if result.tzinfo is None or result.utcoffset() is None:
        raise ValueError(
            "Дата и время исключения должны содержать часовой пояс"
        )

    return result


def _normalize_exception(
    item: dict[str, Any],
    timezone_name: str,
) -> dict[str, Any]:
    """Нормализует разовое исключение доступности."""
    if not isinstance(item, dict):
        raise ValueError("Исключение должно быть словарём")

    if "start_datetime" in item and "end_datetime" in item:
        start = _parse_aware_datetime(item["start_datetime"])
        end = _parse_aware_datetime(item["end_datetime"])

        is_free = item.get("is_free")
        if is_free is None:
            is_free = item.get("is_available")

    else:
        date_value = item.get("date")
        time_value = item.get("time")

        if isinstance(date_value, date):
            exception_date = date_value
        else:
            exception_date = date.fromisoformat(str(date_value))

        if not isinstance(time_value, dict):
            raise ValueError(
                "В старом формате поле time должно быть словарём"
            )

        start_time = normalize_time(
            time_value.get("start", time_value.get("start_time"))
        )
        end_time = normalize_time(
            time_value.get("end", time_value.get("end_time"))
        )

        if start_time is None or end_time is None:
            raise ValueError("Некорректное время исключения")

        local_timezone = ZoneInfo(timezone_name)

        start = datetime.combine(
            exception_date,
            start_time,
            tzinfo=local_timezone,
        )
        end = datetime.combine(
            exception_date,
            end_time,
            tzinfo=local_timezone,
        )

        if end <= start:
            end += timedelta(days=1)

        is_free = item.get(
            "is_free",
            item.get("is_available", False),
        )

    if not isinstance(is_free, bool):
        raise ValueError("Поле is_free должно иметь тип bool")

    if end <= start:
        raise ValueError(
            "Окончание исключения должно быть позже начала"
        )

    return {
        "is_free": is_free,
        "start_datetime": start.astimezone(timezone.utc),
        "end_datetime": end.astimezone(timezone.utc),
    }


def _normalize_recurring_slots(
    recurring_slots: list[dict[str, Any]],
) -> list[dict[str, Any]]:
    """Нормализует регулярные интервалы доступности."""
    normalized = []

    for slot in recurring_slots:
        if not isinstance(slot, dict):
            raise ValueError("Интервал должен быть словарём")

        if "day" in slot:
            days = [slot["day"]]
            start_value = slot.get("start_time")
            end_value = slot.get("end_time")
        else:
            days = slot.get("days", [])
            time_data = slot.get("time", {})

            if not isinstance(time_data, dict):
                raise ValueError("Поле time должно быть словарём")

            start_value = time_data.get(
                "start",
                time_data.get("start_time"),
            )
            end_value = time_data.get(
                "end",
                time_data.get("end_time"),
            )

        if not isinstance(days, (list, tuple)):
            days = [days]

        start_time = normalize_time(start_value)
        end_time = normalize_time(end_value)

        if start_time is None or end_time is None:
            raise ValueError(
                "Некорректное время регулярного интервала"
            )

        if start_time == end_time:
            raise ValueError(
                "Начало и окончание интервала не могут совпадать"
            )

        for day_value in days:
            day_number = normalize_day(day_value)

            if day_number is None:
                raise ValueError(
                    f"Некорректный день недели: {day_value}"
                )

            normalized.append({
                "day": day_number,
                "start_time": start_time,
                "end_time": end_time,
            })

    return normalized


def _ensure_user(
    cursor,
    telegram_user_id: int,
    username: str | None,
    timezone_name: str | None = None,
) -> dict[str, Any]:
    """Создаёт пользователя или обновляет его данные."""
    if timezone_name is not None:
        _validate_timezone(timezone_name)

    cursor.execute(
        """
        INSERT INTO users (
            telegram_user_id,
            telegram_username,
            timezone
        )
        VALUES (%s, %s, COALESCE(%s, 'Europe/Moscow'))
        ON CONFLICT (telegram_user_id)
        DO UPDATE SET
            telegram_username = COALESCE(
                EXCLUDED.telegram_username,
                users.telegram_username
            ),
            timezone = COALESCE(
                %s,
                users.timezone
            )
        RETURNING
            user_id,
            telegram_user_id,
            telegram_username,
            timezone,
            basic_privacy_type
        """,
        (
            telegram_user_id,
            username,
            timezone_name,
            timezone_name,
        ),
    )

    return cursor.fetchone()


def ensure_user(
    telegram_user_id: int,
    username: str | None = None,
    timezone_name: str | None = None,
) -> dict[str, Any]:
    """Создаёт пользователя или обновляет его данные."""
    with get_connection() as connection:
        with connection.cursor() as cursor:
            return _ensure_user(
                cursor,
                telegram_user_id,
                username,
                timezone_name,
            )


def _insert_exceptions(
    cursor,
    user_id: int,
    exceptions: list[dict[str, Any]],
    timezone_name: str,
) -> None:
    """Сохраняет исключения доступности."""
    normalized = [
        _normalize_exception(item, timezone_name)
        for item in exceptions
    ]

    for item in normalized:
        cursor.execute(
            """
            DELETE FROM availability_exceptions
            WHERE user_id = %s
              AND start_datetime < %s
              AND end_datetime > %s
            """,
            (
                user_id,
                item["end_datetime"],
                item["start_datetime"],
            ),
        )

        cursor.execute(
            """
            INSERT INTO availability_exceptions (
                user_id,
                is_free,
                start_datetime,
                end_datetime
            )
            VALUES (%s, %s, %s, %s)
            """,
            (
                user_id,
                item["is_free"],
                item["start_datetime"],
                item["end_datetime"],
            ),
        )


def save_availability(
    telegram_user_id: int,
    username: str | None,
    recurring_slots: list[dict[str, Any]] | None = None,
    timezone: str = "Europe/Moscow",
    exceptions: list[dict[str, Any]] | None = None,
) -> None:
    """Сохраняет регулярную доступность и разовые исключения."""
    _validate_timezone(timezone)

    recurring_slots = recurring_slots or []
    exceptions = exceptions or []

    normalized_slots = _normalize_recurring_slots(recurring_slots)

    if not normalized_slots and not exceptions:
        raise ValueError(
            "Не переданы интервалы или исключения доступности"
        )

    with get_connection() as connection:
        with connection.cursor() as cursor:
            user = _ensure_user(
                cursor,
                telegram_user_id,
                username,
                timezone,
            )
            user_id = user["user_id"]

            if normalized_slots:
                cursor.execute(
                    """
                    DELETE FROM intervals
                    WHERE user_id = %s
                      AND group_id IS NULL
                    """,
                    (user_id,),
                )

                for slot in normalized_slots:
                    cursor.execute(
                        """
                        INSERT INTO intervals (
                            user_id,
                            group_id,
                            day,
                            start_time,
                            end_time
                        )
                        VALUES (%s, NULL, %s, %s, %s)
                        """,
                        (
                            user_id,
                            slot["day"],
                            slot["start_time"],
                            slot["end_time"],
                        ),
                    )

            if exceptions:
                _insert_exceptions(
                    cursor,
                    user_id,
                    exceptions,
                    timezone,
                )

    logger.info(
        "Доступность сохранена: user_id=%s, intervals=%d, exceptions=%d",
        telegram_user_id,
        len(normalized_slots),
        len(exceptions),
    )


def get_user_intervals(
    telegram_user_id: int,
) -> dict[str, Any] | None:
    """Возвращает расписание пользователя."""
    with get_connection() as connection:
        with connection.cursor() as cursor:
            cursor.execute(
                """
                SELECT
                    user_id,
                    timezone,
                    basic_privacy_type
                FROM users
                WHERE telegram_user_id = %s
                """,
                (telegram_user_id,),
            )
            user = cursor.fetchone()

            if user is None:
                return None

            user_id = user["user_id"]

            cursor.execute(
                """
                SELECT day, start_time, end_time, group_id
                FROM intervals
                WHERE user_id = %s
                ORDER BY day, start_time
                """,
                (user_id,),
            )
            intervals = cursor.fetchall()

            cursor.execute(
                """
                SELECT
                    is_free,
                    start_datetime,
                    end_datetime
                FROM availability_exceptions
                WHERE user_id = %s
                ORDER BY start_datetime
                """,
                (user_id,),
            )
            exceptions = cursor.fetchall()

            return {
                "timezone": user["timezone"],
                "basic_privacy_type": user["basic_privacy_type"],
                "intervals": intervals,
                "exceptions": exceptions,
            }


def get_existing_usernames(
    usernames: list[str],
) -> set[str]:
    """Одним SQL-запросом проверяет существование Telegram username."""
    normalized = {
        str(username).strip().lstrip("@").lower()
        for username in usernames
        if username
    }

    if not normalized:
        return set()

    with get_connection() as connection:
        with connection.cursor() as cursor:
            cursor.execute(
                """
                SELECT LOWER(telegram_username) AS username
                FROM users
                WHERE LOWER(telegram_username) = ANY(%s)
                  AND telegram_username IS NOT NULL
                """,
                (list(normalized),),
            )

            return {
                row["username"]
                for row in cursor.fetchall()
            }


def _get_group_id(cursor, chat_id: int | None) -> int | None:
    """Возвращает внутренний ID Telegram-группы."""
    if chat_id is None or chat_id >= 0:
        return None

    cursor.execute(
        """
        SELECT group_id
        FROM groups
        WHERE telegram_chat_id = %s
        """,
        (chat_id,),
    )
    row = cursor.fetchone()

    return row["group_id"] if row else None


def get_intervals_by_usernames(
    usernames: list[str],
    *,
    initiator_telegram_user_id: int | None = None,
    chat_id: int | None = None,
    range_start: datetime | None = None,
    range_end: datetime | None = None,
) -> dict[str, Any]:
    """Возвращает доступность участников с учётом приватности."""
    normalized_names = list(dict.fromkeys(
        str(username).strip().lstrip("@").lower()
        for username in usernames
        if username
    ))

    result = {
        "participants": {},
        "access_denied": [],
        "initiator_timezone": "Europe/Moscow",
    }

    if not normalized_names:
        return result

    if range_start is not None:
        if range_start.tzinfo is None or range_start.utcoffset() is None:
            raise ValueError("range_start должен содержать часовой пояс")

    if range_end is not None:
        if range_end.tzinfo is None or range_end.utcoffset() is None:
            raise ValueError("range_end должен содержать часовой пояс")

    if (
        range_start is not None
        and range_end is not None
        and range_end <= range_start
    ):
        raise ValueError("range_end должен быть позже range_start")

    with get_connection() as connection:
        with connection.cursor() as cursor:
            initiator = None

            if initiator_telegram_user_id is not None:
                cursor.execute(
                    """
                    SELECT user_id, timezone
                    FROM users
                    WHERE telegram_user_id = %s
                    """,
                    (initiator_telegram_user_id,),
                )
                initiator = cursor.fetchone()

            if initiator:
                result["initiator_timezone"] = initiator["timezone"]

            cursor.execute(
                """
                SELECT
                    user_id,
                    telegram_username,
                    timezone,
                    basic_privacy_type
                FROM users
                WHERE LOWER(telegram_username) = ANY(%s)
                  AND telegram_username IS NOT NULL
                """,
                (normalized_names,),
            )
            users = cursor.fetchall()

            if not users:
                return result

            group_id = _get_group_id(cursor, chat_id)

            initiator_id = (
                initiator["user_id"]
                if initiator is not None
                else None
            )

            active_group_user_ids: set[int] = set()

            if group_id is not None:
                cursor.execute(
                    """
                    SELECT user_id
                    FROM group_memberships
                    WHERE group_id = %s
                      AND status = 'active'
                    """,
                    (group_id,),
                )
                active_group_user_ids = {
                    row["user_id"]
                    for row in cursor.fetchall()
                }

            allowed_users = []
            denied_names = []

            for user in users:
                user_id = user["user_id"]
                username = user["telegram_username"].lower()
                privacy = user["basic_privacy_type"]

                if initiator_id is None:
                    if privacy == "open":
                        allowed_users.append(user)
                    else:
                        denied_names.append(username)
                    continue

                if user_id == initiator_id:
                    allowed_users.append(user)
                    continue

                cursor.execute(
                    """
                    SELECT
                        user_id,
                        target_id,
                        relation_type
                    FROM user_relations
                    WHERE (
                        user_id = %s AND target_id = %s
                    )
                    OR (
                        user_id = %s AND target_id = %s
                    )
                    """,
                    (
                        user_id,
                        initiator_id,
                        initiator_id,
                        user_id,
                    ),
                )
                relations = cursor.fetchall()

                is_blocked = any(
                    row["relation_type"] == "blocked"
                    for row in relations
                )

                if is_blocked or privacy == "unavailable":
                    denied_names.append(username)
                    continue

                # Дружба направленная:
                # владелец расписания должен добавить инициатора.
                is_friend = any(
                    row["user_id"] == user_id
                    and row["target_id"] == initiator_id
                    and row["relation_type"] == "friend"
                    for row in relations
                )

                same_group = (
                    initiator_id in active_group_user_ids
                    and user_id in active_group_user_ids
                )

                can_view = (
                    privacy == "open"
                    or (
                        privacy == "private"
                        and (is_friend or same_group)
                    )
                )

                if can_view:
                    allowed_users.append(user)
                else:
                    denied_names.append(username)

            result["access_denied"] = denied_names

            if not allowed_users:
                return result

            allowed_ids = [
                user["user_id"]
                for user in allowed_users
            ]

            if group_id is None:
                cursor.execute(
                    """
                    SELECT
                        user_id,
                        day,
                        start_time,
                        end_time,
                        group_id
                    FROM intervals
                    WHERE user_id = ANY(%s)
                      AND group_id IS NULL
                    ORDER BY user_id, day, start_time
                    """,
                    (allowed_ids,),
                )
            else:
                cursor.execute(
                    """
                    SELECT
                        user_id,
                        day,
                        start_time,
                        end_time,
                        group_id
                    FROM intervals
                    WHERE user_id = ANY(%s)
                      AND (
                          group_id IS NULL
                          OR group_id = %s
                      )
                    ORDER BY user_id, day, start_time
                    """,
                    (allowed_ids, group_id),
                )

            intervals_by_user = {
                user_id: [] for user_id in allowed_ids
            }

            for row in cursor.fetchall():
                intervals_by_user[row["user_id"]].append({
                    "day": row["day"],
                    "start_time": row["start_time"],
                    "end_time": row["end_time"],
                    "group_id": row["group_id"],
                })

            exception_query = """
                SELECT
                    user_id,
                    is_free,
                    start_datetime,
                    end_datetime
                FROM availability_exceptions
                WHERE user_id = ANY(%s)
            """
            exception_params: list[Any] = [allowed_ids]

            if range_start is not None:
                exception_query += " AND end_datetime > %s"
                exception_params.append(range_start)

            if range_end is not None:
                exception_query += " AND start_datetime < %s"
                exception_params.append(range_end)

            exception_query += " ORDER BY user_id, start_datetime"

            cursor.execute(exception_query, exception_params)

            exceptions_by_user = {
                user_id: [] for user_id in allowed_ids
            }

            for row in cursor.fetchall():
                exceptions_by_user[row["user_id"]].append({
                    "is_free": row["is_free"],
                    "start_datetime": row["start_datetime"],
                    "end_datetime": row["end_datetime"],
                })

            meetings_query = """
                SELECT
                    mp.user_id,
                    m.start_datetime,
                    m.duration_minutes
                FROM meeting_participants mp
                JOIN meetings m
                  ON m.meeting_id = mp.meeting_id
                WHERE mp.user_id = ANY(%s)
                  AND m.status = 'confirmed'
                  AND m.start_datetime IS NOT NULL
            """
            meetings_params: list[Any] = [allowed_ids]

            if range_start is not None:
                meetings_query += """
                    AND (
                        m.start_datetime
                        + m.duration_minutes * INTERVAL '1 minute'
                    ) > %s
                """
                meetings_params.append(range_start)

            if range_end is not None:
                meetings_query += " AND m.start_datetime < %s"
                meetings_params.append(range_end)

            meetings_query += " ORDER BY mp.user_id, m.start_datetime"

            cursor.execute(meetings_query, meetings_params)

            meetings_by_user = {
                user_id: [] for user_id in allowed_ids
            }

            for row in cursor.fetchall():
                meetings_by_user[row["user_id"]].append({
                    "start_datetime": row["start_datetime"],
                    "duration_minutes": row["duration_minutes"],
                })

            for user in allowed_users:
                user_id = user["user_id"]
                username = user["telegram_username"].lower()

                result["participants"][username] = {
                    "user_id": user_id,
                    "timezone": user["timezone"],
                    "basic_privacy_type": user["basic_privacy_type"],
                    "intervals": intervals_by_user[user_id],
                    "exceptions": exceptions_by_user[user_id],
                    "meetings": meetings_by_user[user_id],
                }

        if range_end is None:
            range_end = datetime.max.replace(
                tzinfo=timezone.utc
            )

        interval_rows = conn.execute(
            """
            SELECT
                user_id,
                day,
                start_time::text AS start_time,
                end_time::text AS end_time,
                group_id
            FROM intervals
            WHERE user_id = ANY(%s)
              AND (
                    group_id IS NULL
                    OR (
                        group_id = %s
                        AND user_id IN (
                            SELECT user_id
                            FROM group_memberships
                            WHERE group_id = %s
                              AND status = 'active'
                        )
                    )
              )
            ORDER BY user_id, day, start_time
            """,
            (
                ids,
                group["group_id"] if group else None,
                group["group_id"] if group else None,
            ),
        ).fetchall()

        exception_rows = conn.execute(
            """
            SELECT
                user_id,
                is_free,
                start_datetime,
                end_datetime
            FROM availability_exceptions
            WHERE user_id = ANY(%s)
              AND start_datetime < %s
              AND end_datetime > %s
            ORDER BY user_id, start_datetime
            """,
            (
                ids,
                range_end,
                range_start,
            ),
        ).fetchall()

        meeting_rows = conn.execute(
            """
            SELECT
                mp.user_id,
                m.start_datetime,
                m.start_datetime
                    + make_interval(mins => m.duration_minutes)
                    AS end_datetime
            FROM meeting_participants mp
            JOIN meetings m
                ON m.meeting_id = mp.meeting_id
            WHERE mp.user_id = ANY(%s)
              AND mp.status <> 'declined'
              AND m.status = 'confirmed'
              AND m.start_datetime < %s
              AND m.start_datetime
                    + make_interval(mins => m.duration_minutes) > %s
            ORDER BY mp.user_id, m.start_datetime
            """,
            (
                ids,
                range_end,
                range_start,
            ),
        ).fetchall()

    result = {}

    for username, user in allowed.items():
        user_id = user["user_id"]

        result[username] = {
            "user_id": user_id,
            "timezone": user["timezone"],
            "basic_privacy_type": user["basic_privacy_type"],
            "intervals": [
                dict(row)
                for row in interval_rows
                if row["user_id"] == user_id
            ],
            "exceptions": [
                dict(row)
                for row in exception_rows
                if row["user_id"] == user_id
            ],
            "meetings": [
                dict(row)
                for row in meeting_rows
                if row["user_id"] == user_id
            ],
        }

    return {
        "participants": result,
        "access_denied": denied,
        "initiator_timezone": initiator_timezone,
    }


def healthcheck() -> bool:
    """Проверяет доступность PostgreSQL."""
    try:
        with get_connection() as connection:
            with connection.cursor() as cursor:
                cursor.execute("SELECT 1")
                return cursor.fetchone() is not None
    except Exception:
        logger.exception("Ошибка проверки подключения к БД")
        return False


def create_meeting(
    creator_telegram_id: int,
    creator_username: str | None,
    participants: list[str],
    start_datetime: datetime,
    duration: int,
    chat_id: int | None = None,
) -> dict[str, Any]:
    """Создаёт встречу и приглашения её участникам."""
    if (
        not isinstance(duration, int)
        or isinstance(duration, bool)
        or duration <= 0
    ):
        raise ValueError(
            "Продолжительность должна быть положительным целым числом"
        )

    if not isinstance(start_datetime, datetime):
        raise ValueError("start_datetime должен быть datetime")

    with get_connection() as connection:
        with connection.cursor() as cursor:
            creator = _ensure_user(
                cursor,
                creator_telegram_id,
                creator_username,
            )

            creator_timezone = ZoneInfo(creator["timezone"])

            if (
                start_datetime.tzinfo is None
                or start_datetime.utcoffset() is None
            ):
                start_datetime = start_datetime.replace(
                    tzinfo=creator_timezone
                )

            start_utc = start_datetime.astimezone(timezone.utc)

            normalized_names = list(dict.fromkeys(
                str(username).strip().lstrip("@").lower()
                for username in participants
                if username
            ))

            if creator_username:
                creator_name = (
                    creator_username.strip().lstrip("@").lower()
                )
                normalized_names = [
                    name
                    for name in normalized_names
                    if name != creator_name
                ]

            invitees = []

            if normalized_names:
                cursor.execute(
                    """
                    SELECT user_id, telegram_username
                    FROM users
                    WHERE LOWER(telegram_username) = ANY(%s)
                      AND telegram_username IS NOT NULL
                    """,
                    (normalized_names,),
                )
                invitees = cursor.fetchall()

            found_names = {
                row["telegram_username"].lower()
                for row in invitees
            }
            missing_names = set(normalized_names) - found_names

            if missing_names:
                raise ValueError(
                    "Не найдены пользователи: "
                    + ", ".join(sorted(missing_names))
                )

            # Не добавляем организатора в список приглашённых повторно.
            invitees = [
                invitee
                for invitee in invitees
                if invitee["user_id"] != creator["user_id"]
            ]

            group_id = None

            if chat_id is not None and chat_id < 0:
                cursor.execute(
                    """
                    INSERT INTO groups (telegram_chat_id)
                    VALUES (%s)
                    ON CONFLICT (telegram_chat_id)
                    DO UPDATE SET
                        telegram_chat_id = EXCLUDED.telegram_chat_id
                    RETURNING group_id
                    """,
                    (chat_id,),
                )
                group_id = cursor.fetchone()["group_id"]

            cursor.execute(
                """
                INSERT INTO meetings (
                    created_by,
                    group_id,
                    status,
                    start_datetime,
                    duration_minutes
                )
                VALUES (%s, %s, 'proposed', %s, %s)
                RETURNING meeting_id
                """,
                (
                    creator["user_id"],
                    group_id,
                    start_utc,
                    duration,
                ),
            )

            meeting_id = cursor.fetchone()["meeting_id"]

            cursor.execute(
                """
                INSERT INTO meeting_participants (
                    meeting_id,
                    user_id,
                    status,
                    is_required
                )
                VALUES (%s, %s, 'accepted', TRUE)
                """,
                (
                    meeting_id,
                    creator["user_id"],
                ),
            )

            for invitee in invitees:
                cursor.execute(
                    """
                    INSERT INTO meeting_participants (
                        meeting_id,
                        user_id,
                        status,
                        is_required
                    )
                    VALUES (%s, %s, 'invited', TRUE)
                    """,
                    (
                        meeting_id,
                        invitee["user_id"],
                    ),
                )

            if not invitees:
                cursor.execute(
                    """
                    UPDATE meetings
                    SET status = 'confirmed'
                    WHERE meeting_id = %s
                    """,
                    (meeting_id,),
                )

            return {
                "meeting_id": meeting_id,
                "invitees": [
                    row["telegram_username"]
                    for row in invitees
                ],
                "creator_user_id": creator["user_id"],
            }


def respond_to_meeting_invitation(
    meeting_id: int,
    telegram_user_id: int,
    accepted: bool,
) -> dict[str, Any] | None:
    """Принимает или отклоняет приглашение на встречу."""
    if not isinstance(accepted, bool):
        raise ValueError("accepted должен иметь тип bool")

    with get_connection() as connection:
        with connection.cursor() as cursor:
            cursor.execute(
                """
                SELECT user_id
                FROM users
                WHERE telegram_user_id = %s
                """,
                (telegram_user_id,),
            )
            user = cursor.fetchone()

            if user is None:
                return None

            cursor.execute(
                """
                SELECT
                    mp.status,
                    mp.is_required,
                    m.status AS meeting_status,
                    creator.telegram_user_id AS creator_telegram_id
                FROM meeting_participants mp
                JOIN meetings m
                  ON m.meeting_id = mp.meeting_id
                JOIN users creator
                  ON creator.user_id = m.created_by
                WHERE mp.meeting_id = %s
                  AND mp.user_id = %s
                FOR UPDATE OF mp, m
                """,
                (
                    meeting_id,
                    user["user_id"],
                ),
            )
            invitation = cursor.fetchone()

            if invitation is None:
                return None

            creator_telegram_id = invitation["creator_telegram_id"]

            if invitation["meeting_status"] != "proposed":
                return {
                    "status": invitation["meeting_status"],
                    "updated": False,
                    "creator_telegram_id": creator_telegram_id,
                }

            if invitation["status"] != "invited":
                return {
                    "status": invitation["meeting_status"],
                    "updated": False,
                    "creator_telegram_id": creator_telegram_id,
                }

            new_status = "accepted" if accepted else "declined"

            cursor.execute(
                """
                UPDATE meeting_participants
                SET status = %s
                WHERE meeting_id = %s
                  AND user_id = %s
                """,
                (
                    new_status,
                    meeting_id,
                    user["user_id"],
                ),
            )

            if not accepted and invitation["is_required"]:
                cursor.execute(
                    """
                    UPDATE meetings
                    SET status = 'cancelled'
                    WHERE meeting_id = %s
                    """,
                    (meeting_id,),
                )

                return {
                    "status": "cancelled",
                    "updated": True,
                    "creator_telegram_id": creator_telegram_id,
                }

            cursor.execute(
                """
                SELECT COUNT(*) AS pending_count
                FROM meeting_participants
                WHERE meeting_id = %s
                  AND is_required = TRUE
                  AND status <> 'accepted'
                """,
                (meeting_id,),
            )
            pending = cursor.fetchone()["pending_count"]

            if pending == 0:
                cursor.execute(
                    """
                    UPDATE meetings
                    SET status = 'confirmed'
                    WHERE meeting_id = %s
                    """,
                    (meeting_id,),
                )

                return {
                    "status": "confirmed",
                    "updated": True,
                    "creator_telegram_id": creator_telegram_id,
                }

            return {
                "status": "proposed",
                "updated": True,
                "creator_telegram_id": creator_telegram_id,
            }


def save_availability_exceptions(
    telegram_user_id: int,
    username: str | None,
    exceptions: list[dict[str, Any]],
) -> None:
    """Сохраняет разовые исключения доступности пользователя."""
    if not exceptions:
        return

    with get_connection() as connection:
        with connection.cursor() as cursor:
            user = _ensure_user(
                cursor,
                telegram_user_id,
                username,
            )

            _insert_exceptions(
                cursor,
                user["user_id"],
                exceptions,
                user["timezone"],
            )
