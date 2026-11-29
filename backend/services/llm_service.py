
"""Обёртка над MeetSync-LLM."""

from __future__ import annotations

import logging

from meetsync_llm import (
    AvailabilityParser,
    LLMResponse,
    format_preview_ru,
)

logger = logging.getLogger(__name__)

_parser: AvailabilityParser | None = None


def get_parser() -> AvailabilityParser:
    """Возвращает единственный экземпляр парсера."""
    global _parser

    if _parser is None:
        _parser = AvailabilityParser()

    return _parser


async def parse_user_availability(
    text: str,
    timezone: str = "Europe/Moscow",
    history: list[dict[str, str]] | None = None,
) -> LLMResponse:
    """Разбирает текст пользователя о доступности."""

    parser = get_parser()

    result = await parser.parse_availability(
        text=text,
        timezone=timezone,
        history=history,
    )

    logger.info(
        "LLM parse: status=%s, intervals=%d, exceptions=%d",
        result.status,
        len(result.intervals),
        len(result.exceptions),
    )

    if result.status == "error":
        logger.error(
            "LLM error: code=%s, message=%s",
            result.error_code,
            result.log.error_message,
        )

    return result


def get_availability_preview(result: LLMResponse) -> str:
    """Возвращает текстовое описание распознанной доступности."""
    return format_preview_ru(result)


async def close_parser() -> None:
    """Закрывает парсер при завершении работы бота."""
    global _parser

    if _parser is not None:
        await _parser.aclose()
        _parser = None
        logger.info("MeetSync-LLM parser closed")
