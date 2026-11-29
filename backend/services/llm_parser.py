
from __future__ import annotations

import logging
import os
from pathlib import Path
from typing import Optional

from dotenv import load_dotenv
from meetsync_llm import AvailabilityParser, LLMResponse

logger = logging.getLogger(__name__)

# Загружаем .env из корня MeetSync.
PROJECT_ROOT = Path(__file__).resolve().parent.parent
load_dotenv(PROJECT_ROOT / ".env")

# Используем один экземпляр парсера на всё приложение.
_parser: Optional[AvailabilityParser] = None


def get_parser() -> AvailabilityParser:
    """Возвращает единственный экземпляр LLM-парсера."""
    global _parser

    if _parser is None:
        api_key = os.getenv("GROQ_API_KEY")

        if not api_key:
            raise ValueError(
                f"GROQ_API_KEY не найден. Проверь файл: "
                f"{PROJECT_ROOT / '.env'}"
            )

        _parser = AvailabilityParser(api_key=api_key)

    return _parser


async def parse_user_availability(
    text: str,
    history: list[dict] | None = None,
    timezone: str = "Europe/Moscow",
) -> LLMResponse:
    """
    Разбирает пользовательское расписание через LLM.

    timezone — часовой пояс в формате IANA.
    history — предыдущие реплики диалога с ролями user и assistant.
    """
    parser = get_parser()

    result = await parser.parse_availability(
        text,
        timezone=timezone,
        history=history,
    )

    logger.info(
        "LLM parse: status=%s, intervals=%d, exceptions=%d, error_code=%s",
        result.status,
        len(result.intervals or []),
        len(result.exceptions or []),
        getattr(result, "error_code", None),
    )

    if result.status == "error":
        logger.error(
            "LLM parsing error: %s",
            getattr(result.log, "error_message", None),
        )

    return result


async def close_parser() -> None:
    """Закрывает экземпляр парсера при остановке бота."""
    global _parser

    if _parser is not None:
        await _parser.aclose()
        _parser = None
        logger.info("LLM parser closed")
