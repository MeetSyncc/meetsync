
from __future__ import annotations

import logging
from contextlib import contextmanager
from datetime import date, datetime, time, timezone, timedelta
from typing import Any, Generator, Optional
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

import psycopg
from psycopg.rows import dict_row

from config import DATABASE_URL

logger = logging.getLogger(__name__)


DAY_MAP = {
    "monday": 1,
    "tuesday": 2,
    "wednesday": 3,
    "thursday": 4,
    "friday": 5,
    "saturday": 6,
    "sunday": 7,
    "понедельник": 1,
    "вторник": 2,
    "среда": 3,
    "четверг": 4,
    "пятница": 5,
    "суббота": 6,
    "воскресенье": 7,
    "пн": 1,
    "вт": 2,
    "ср": 3,
    "чт": 4,
    "пт": 5,
    "сб": 6,
    "вс": 7,
}

DAY_NAMES = {
    value: key for key, value in DAY_MAP.items() if len(key) > 2
}


def normalize_day(value) -> Optional[int]:
    if isinstance(value, int):
        return value if 1 <= value <= 7 else None

    normalized = str(value).strip().lower()

    if normalized.isdigit():
        number = int(normalized)
        return number if 1 <= number <= 7 else None

    return DAY_MAP.get(normalized)


def normalize_time(value) -> Optional[time]:
    if isinstance(value, time):
        return value

    if not value:
        return None

    try:
        return time.fromisoformat(str(value))
    except ValueError:
        return None


def _parse_aware_datetime(value) -> datetime:
    """Преобразует значение в datetime с обязательным часовым поясом."""

    if isinstance(value, datetime):
        result = value
    else:
        text = str(value).strip()

        if text.endswith("Z"):
            text = text[:-1] + "+00:00"

        try:
            result = datetime.fromisoformat(text)
        except ValueError as exc:
            raise ValueError(
                "Некорректный формат даты и времени исключения."
            ) from exc

    if result.tzinfo is None or result.utcoffset() is None:
        raise ValueError(
            "Дата и время исключения должны содержать часовой пояс."
        )

    return result


def _normalize_exception(item: dict) -> tuple[bool, datetime, datetime]:
    """Преобразует исключение из формата LLM или старого формата."""

    if not isinstance(item, dict):
        raise ValueError("Некорректный формат исключения.")

    if "start_datetime" in item and "end_datetime" in item:
        is_free = item.get("is_free")

        if not isinstance(is_free, bool):
            raise ValueError(
                "В исключении отсутствует корректное значение is_free."
            )

        start_dt = _parse_aware_datetime(item["start_datetime"])
        end_dt = _parse_aware_datetime(item["end_datetime"])

    else:
        date_value = item.get("date")
        time_value = item.get("time") or {}

        if not date_value or not isinstance(time_value, dict):
            raise ValueError(
                "Для исключения нужны конкретная дата и время."
            )

        try:
            exception_date = date.fromisoformat(str(date_value))
        except ValueError as exc:
            raise ValueError(
                "Дата должна иметь формат ГГГГ-ММ-ДД."
            ) from exc

        start_time = normalize_time(time_value.get("start_time"))
        end_time = normalize_time(time_value.get("end_time"))

        if start_time is None or end_time is None:
            raise ValueError(
                "Некорректный временной интервал исключения."
            )

        if start_time == end_time:
            raise ValueError(
                "Начало и окончание исключения не могут совпадать."
            )

        is_free = item.get("is_available")

        if not isinstance(is_free, bool):
            raise ValueError(
                "Не указано значение доступности исключения."
            )

        timezone_name = item.get("timezone", "Europe/Moscow")

        try:
            user_tz = ZoneInfo(timezone_name)
        except ZoneInfoNotFoundError as exc:
            raise ValueError(
                f"Неизвестный часовой пояс: {timezone_name}"
            ) from exc

        start_dt = datetime.combine(
            exception_date,
            start_time,
            tzinfo=user_tz,
        )

        end_date = exception_date

        if end_time < start_time:
            end_date += timedelta(days=1)

        end_dt = datetime.combine(
            end_date,
            end_time,
            tzinfo=user_tz,
        )

    if end_dt <= start_dt:
        raise ValueError(
            "Окончание исключения должно быть позже начала."
        )

    return is_free, start_dt, end_dt


@contextmanager
def get_connection() -> Generator[psycopg.Connection, None, None]:
    """Транзакция: commit при успехе, rollback при ошибке."""

    conn = psycopg.connect(
        DATABASE_URL,
        row_factory=dict_row,
    )

    try:
        yield conn
        conn.commit()

    except Exception:
        conn.rollback()
        raise

    finally:
        conn.close()


def _ensure_user(
    conn: psycopg.Connection,
    telegram_user_id: int,
    username: Optional[str],
    timezone: str,
) -> int:
    row = conn.execute(
        """
        INSERT INTO users (
            telegram_user_id,
            telegram_username,
            timezone
        )
        VALUES (%s, %s, %s)
        ON CONFLICT (telegram_user_id)
        DO UPDATE SET
            telegram_username = COALESCE(
                EXCLUDED.telegram_username,
                users.telegram_username
            ),
            timezone = COALESCE(
                EXCLUDED.timezone,
                users.timezone
            )
        RETURNING user_id
        """,
        (telegram_user_id, username, timezone),
    ).fetchone()

    return row["user_id"]


def ensure_user(
    telegram_user_id: int,
    username: Optional[str] = None,
    timezone: str = "Europe/Moscow",
) -> int:
    """Создаёт или обновляет пользователя. Возвращает user_id."""

    with get_connection() as conn:
        return _ensure_user(
            conn,
            telegram_user_id,
            username,
            timezone,
        )


def _normalize_recurring_slots(
    recurring_slots: list[dict],
) -> list[tuple[int, time, time]]:
    """Поддерживает формат LLM и прежний формат расписания."""

    normalized_slots = []

    for slot in recurring_slots:
        if not isinstance(slot, dict):
            raise ValueError("Некорректный формат регулярного интервала.")

        if "day" in slot:
            days = [slot["day"]]
            start_value = slot.get("start_time")
            end_value = slot.get("end_time")

        else:
            days = slot.get("days") or []
            time_info = slot.get("time") or {}

            if isinstance(days, str):
                days = [days]

            if not isinstance(days, list) or not isinstance(time_info, dict):
                raise ValueError("Некорректный формат регулярного интервала.")

            start_value = time_info.get("start_time")
            end_value = time_info.get("end_time")

        start = normalize_time(start_value)
        end = normalize_time(end_value)

        if start is None or end is None:
            raise ValueError(
                "Не удалось распознать время регулярного интервала."
            )

        if start == end:
            raise ValueError(
                "Начало и окончание регулярного интервала не могут совпадать."
            )

        for day in days:
            day_num = normalize_day(day)

            if day_num is None:
                raise ValueError(
                    f"Некорректный день недели: {day}"
                )

            normalized_slots.append((day_num, start, end))

    return normalized_slots


def _insert_exceptions(
    conn: psycopg.Connection,
    user_id: int,
    exceptions: list[dict],
) -> int:
    """Сохраняет исключения в рамках текущей транзакции."""

    normalized = [
        _normalize_exception(item)
        for item in exceptions
    ]

    for is_free, start_dt, end_dt in normalized:
        conn.execute(
            """
            DELETE FROM availability_exceptions
            WHERE user_id = %s
              AND start_datetime = %s
              AND end_datetime = %s
            """,
            (user_id, start_dt, end_dt),
        )

        conn.execute(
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
                is_free,
                start_dt,
                end_dt,
            ),
        )

    return len(normalized)


def save_availability(
    telegram_user_id: int,
    username: Optional[str],
    recurring_slots: list[dict] | None = None,
    timezone: str = "Europe/Moscow",
    exceptions: list[dict] | None = None,
) -> int:
    """
    Сохраняет регулярную доступность и исключения пользователя.

    При наличии новых регулярных интервалов заменяет старые глобальные.
    Если регулярных интервалов нет, существующее расписание сохраняется.
    Исключения добавляются отдельно.
    Все изменения выполняются в одной транзакции.
    """

    recurring_slots = recurring_slots or []
    exceptions = exceptions or []

    normalized_slots = _normalize_recurring_slots(recurring_slots)

    if not normalized_slots and not exceptions:
        raise ValueError(
            "В результате отсутствуют интервалы и исключения."
        )

    try:
        ZoneInfo(timezone)
    except ZoneInfoNotFoundError as exc:
        raise ValueError(
            f"Неизвестный часовой пояс: {timezone}"
        ) from exc

    with get_connection() as conn:
        user_id = _ensure_user(
            conn,
            telegram_user_id,
            username,
            timezone,
        )

        if normalized_slots:
            conn.execute(
                """
                DELETE FROM intervals
                WHERE user_id = %s
                  AND group_id IS NULL
                """,
                (user_id,),
            )

            for day_num, start, end in normalized_slots:
                conn.execute(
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
                    (user_id, day_num, start, end),
                )

        exception_count = 0

        if exceptions:
            exception_count = _insert_exceptions(
                conn,
                user_id,
                exceptions,
            )

    logger.info(
        "Availability saved: telegram_user_id=%s, intervals=%d, exceptions=%d",
        telegram_user_id,
        len(normalized_slots),
        exception_count,
    )

    return user_id


def get_user_intervals(
    telegram_user_id: int,
) -> list[dict[str, Any]]:
    """Возвращает текущие глобальные интервалы пользователя."""

    with get_connection() as conn:
        rows = conn.execute(
            """
            SELECT
                i.day,
                i.start_time::text AS start_time,
                i.end_time::text AS end_time
            FROM intervals i
            JOIN users u ON u.user_id = i.user_id
            WHERE u.telegram_user_id = %s
              AND i.group_id IS NULL
            ORDER BY i.day, i.start_time
            """,
            (telegram_user_id,),
        ).fetchall()

        return list(rows)


def get_existing_usernames(usernames: list[str]) -> set[str]:
    """Возвращает username пользователей, зарегистрированных в MeetSync."""

    clean = list({
        str(username).lstrip("@").strip().lower()
        for username in usernames
        if str(username).strip()
    })

    if not clean:
        return set()

    with get_connection() as conn:
        rows = conn.execute(
            """
            SELECT LOWER(telegram_username) AS username
            FROM users
            WHERE LOWER(telegram_username) = ANY(%s)
            """,
            (clean,),
        ).fetchall()

    return {
        row["username"]
        for row in rows
        if row["username"]
    }


def get_intervals_by_usernames(
    usernames: list[str],
    *,
    initiator_telegram_user_id: int | None = None,
    chat_id: int | None = None,
    range_start: Any = None,
    range_end: Any = None,
) -> dict[str, Any]:
    """Получает расписания всех зарегистрированных участников."""

    clean = list(dict.fromkeys(
        str(username).lstrip("@").strip().lower()
        for username in usernames
        if str(username).strip()
    ))

    if not clean:
        return {
            "participants": {},
            "access_denied": [],
            "initiator_timezone": "Europe/Moscow",
        }

    with get_connection() as conn:
        users = conn.execute(
            """
            SELECT
                user_id,
                lower(telegram_username) AS username,
                timezone
            FROM users
            WHERE lower(telegram_username) = ANY(%s)
            """,
            (clean,),
        ).fetchall()

        user_by_name = {
            row["username"]: row
            for row in users
            if row["username"]
        }

        participant_ids = [
            row["user_id"] for row in users
        ]

        initiator = None

        if initiator_telegram_user_id is not None:
            initiator = conn.execute(
                """
                SELECT user_id, timezone
                FROM users
                WHERE telegram_user_id = %s
                """,
                (initiator_telegram_user_id,),
            ).fetchone()

        group = None

        if chat_id is not None and chat_id < 0:
            group = conn.execute(
                """
                SELECT group_id
                FROM groups
                WHERE telegram_chat_id = %s
                """,
                (chat_id,),
            ).fetchone()

        initiator_timezone = (
            initiator["timezone"]
            if initiator and initiator["timezone"]
            else "Europe/Moscow"
        )

        if not participant_ids:
            return {
                "participants": {},
                "access_denied": [],
                "initiator_timezone": initiator_timezone,
            }

        if range_start is None:
            range_start = datetime.min.replace(
                tzinfo=timezone.utc
            )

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
                participant_ids,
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
                participant_ids,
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
                participant_ids,
                range_end,
                range_start,
            ),
        ).fetchall()

    result = {}

    for username in clean:
        user = user_by_name.get(username)

        if not user:
            continue

        user_id = user["user_id"]

        result[username] = {
            "user_id": user_id,
            "timezone": user["timezone"],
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
        "access_denied": [],
        "initiator_timezone": initiator_timezone,
    }


def healthcheck() -> bool:
    """Проверяет доступность PostgreSQL."""

    try:
        with get_connection() as conn:
            conn.execute("SELECT 1")
        return True

    except Exception as exc:
        logger.error("DB healthcheck failed: %s", exc)
        return False


def create_meeting(
    creator_telegram_id: int,
    creator_username: str | None,
    participants: list[str],
    start_datetime: datetime,
    duration: int,
) -> dict:
    """
    Создаёт встречу и добавляет её участников.

    Часовой пояс существующего организатора сохраняется.
    Для нового пользователя используется Europe/Moscow.
    """

    if not isinstance(start_datetime, datetime):
        raise ValueError("Некорректная дата и время встречи.")

    if not isinstance(duration, int) or isinstance(duration, bool) or duration <= 0:
        raise ValueError("Длительность встречи должна быть положительным числом.")

    usernames = list(dict.fromkeys(
        str(name).lstrip("@").strip().lower()
        for name in participants
        if name is not None and str(name).strip()
    ))

    if not usernames:
        raise ValueError("Список участников пуст.")

    with get_connection() as conn:
        # Ищем организатора до создания, чтобы не перезаписать его timezone.
        creator = conn.execute(
            """
            SELECT user_id, timezone
            FROM users
            WHERE telegram_user_id = %s
            """,
            (creator_telegram_id,),
        ).fetchone()

        if creator is None:
            creator_id = _ensure_user(
                conn,
                creator_telegram_id,
                creator_username,
                "Europe/Moscow",
            )
            creator_timezone = "Europe/Moscow"
        else:
            creator_id = creator["user_id"]
            creator_timezone = creator["timezone"] or "Europe/Moscow"

            if creator_username:
                conn.execute(
                    """
                    UPDATE users
                    SET telegram_username = %s
                    WHERE user_id = %s
                    """,
                    (creator_username, creator_id),
                )

        try:
            creator_tz = ZoneInfo(creator_timezone)
        except ZoneInfoNotFoundError as exc:
            raise ValueError(
                f"У организатора указан неизвестный часовой пояс: {creator_timezone}"
            ) from exc

        if start_datetime.tzinfo is None or start_datetime.utcoffset() is None:
            start_datetime = start_datetime.replace(tzinfo=creator_tz)

        rows = conn.execute(
            """
            SELECT
                user_id,
                telegram_user_id,
                telegram_username
            FROM users
            WHERE LOWER(telegram_username) = ANY(%s)
            """,
            (usernames,),
        ).fetchall()

        found = {
            row["telegram_username"].lower(): row
            for row in rows
            if row["telegram_username"]
        }

        missing = set(usernames) - set(found)

        if missing:
            raise ValueError(
                "Не зарегистрированы в боте: "
                + ", ".join(
                    "@" + name for name in sorted(missing)
                )
            )

        meeting = conn.execute(
            """
            INSERT INTO meetings (
                created_by,
                status,
                start_datetime,
                duration_minutes
            )
            VALUES (%s, 'proposed', %s, %s)
            RETURNING meeting_id
            """,
            (creator_id, start_datetime, duration),
        ).fetchone()

        meeting_id = meeting["meeting_id"]

        # Организатор автоматически подтверждает участие.
        conn.execute(
            """
            INSERT INTO meeting_participants (
                meeting_id,
                user_id,
                status,
                is_required
            )
            VALUES (%s, %s, 'accepted', TRUE)
            ON CONFLICT (meeting_id, user_id) DO NOTHING
            """,
            (meeting_id, creator_id),
        )

        invitees = []

        for user in found.values():
            if user["user_id"] == creator_id:
                continue

            conn.execute(
                """
                INSERT INTO meeting_participants (
                    meeting_id,
                    user_id,
                    status,
                    is_required
                )
                VALUES (%s, %s, 'invited', TRUE)
                ON CONFLICT (meeting_id, user_id) DO NOTHING
                """,
                (meeting_id, user["user_id"]),
            )

            invitees.append(user)

        # Если приглашённых нет, встреча сразу подтверждается.
        if not invitees:
            conn.execute(
                """
                UPDATE meetings
                SET status = 'confirmed'
                WHERE meeting_id = %s
                """,
                (meeting_id,),
            )

        logger.info(
            "Meeting created: meeting_id=%s, creator=%s, invitees=%d",
            meeting_id,
            creator_telegram_id,
            len(invitees),
        )

        return {
            "meeting_id": meeting_id,
            "invitees": invitees,
            "creator_telegram_id": creator_telegram_id,
        }


def respond_to_meeting_invitation(
    meeting_id: int,
    telegram_user_id: int,
    response: str,
) -> dict | None:
    """
    Сохраняет ответ участника.

    response:
        accepted — участник принимает приглашение;
        declined — участник отклоняет приглашение.

    После принятия всех обязательных приглашений встреча подтверждается.
    При отказе обязательного участника встреча отменяется.
    """

    if response not in ("accepted", "declined"):
        raise ValueError("Некорректный ответ.")

    with get_connection() as conn:
        result = conn.execute(
            """
            UPDATE meeting_participants mp
            SET status = %s
            FROM users u
            WHERE mp.user_id = u.user_id
              AND mp.meeting_id = %s
              AND u.telegram_user_id = %s
              AND mp.status = 'invited'
              AND EXISTS (
                  SELECT 1
                  FROM meetings m
                  WHERE m.meeting_id = mp.meeting_id
                    AND m.status = 'proposed'
              )
            RETURNING mp.meeting_id, mp.is_required
            """,
            (response, meeting_id, telegram_user_id),
        ).fetchone()

        if not result:
            return None

        meeting = conn.execute(
            """
            SELECT
                m.meeting_id,
                m.status,
                m.created_by,
                u.telegram_user_id AS creator_telegram_id
            FROM meetings m
            JOIN users u ON u.user_id = m.created_by
            WHERE m.meeting_id = %s
            """,
            (meeting_id,),
        ).fetchone()

        if not meeting:
            return None

        if response == "declined" and result["is_required"]:
            conn.execute(
                """
                UPDATE meetings
                SET status = 'cancelled'
                WHERE meeting_id = %s
                  AND status = 'proposed'
                """,
                (meeting_id,),
            )

            meeting["status"] = "cancelled"

        elif response == "accepted":
            remaining = conn.execute(
                """
                SELECT COUNT(*) AS count
                FROM meeting_participants
                WHERE meeting_id = %s
                  AND is_required = TRUE
                  AND status <> 'accepted'
                """,
                (meeting_id,),
            ).fetchone()

            if remaining["count"] == 0:
                conn.execute(
                    """
                    UPDATE meetings
                    SET status = 'confirmed'
                    WHERE meeting_id = %s
                      AND status = 'proposed'
                    """,
                    (meeting_id,),
                )

                meeting["status"] = "confirmed"

        logger.info(
            "Meeting invitation response: meeting_id=%s, user=%s, response=%s, status=%s",
            meeting_id,
            telegram_user_id,
            response,
            meeting["status"],
        )

        return {
            "meeting_id": meeting_id,
            "response": response,
            "creator_telegram_id": meeting["creator_telegram_id"],
            "status": meeting["status"],
        }


def save_availability_exceptions(
    telegram_user_id: int,
    username: Optional[str],
    exceptions: list[dict],
) -> int:
    """Сохраняет разовые изменения доступности пользователя."""

    if not exceptions:
        return 0

    normalized = [
        _normalize_exception(item)
        for item in exceptions
    ]

    with get_connection() as conn:
        user = conn.execute(
            """
            SELECT user_id, timezone
            FROM users
            WHERE telegram_user_id = %s
            """,
            (telegram_user_id,),
        ).fetchone()

        if user is None:
            user_id = _ensure_user(
                conn,
                telegram_user_id,
                username,
                "Europe/Moscow",
            )
        else:
            user_id = user["user_id"]

            if username:
                conn.execute(
                    """
                    UPDATE users
                    SET telegram_username = %s
                    WHERE user_id = %s
                    """,
                    (username, user_id),
                )

        for is_free, start_dt, end_dt in normalized:
            conn.execute(
                """
                DELETE FROM availability_exceptions
                WHERE user_id = %s
                  AND start_datetime = %s
                  AND end_datetime = %s
                """,
                (user_id, start_dt, end_dt),
            )

            conn.execute(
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
                    is_free,
                    start_dt,
                    end_dt,
                ),
            )

    logger.info(
        "Availability exceptions saved: user=%s, count=%d",
        telegram_user_id,
        len(normalized),
    )

    return len(normalized)
