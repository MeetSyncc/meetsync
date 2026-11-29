"""Асинхронный парсер доступности через Groq Cloud API."""

import asyncio
import json
import logging
import math
import os
import random
import re
import time
from collections.abc import Sequence
from datetime import datetime, timedelta
from datetime import timezone as dt_timezone
from types import TracebackType
from zoneinfo import ZoneInfo

import pydantic
from groq import (
    APITimeoutError,
    AsyncGroq,
    BadRequestError,
    GroqError,
    InternalServerError,
    NotFoundError,
    RateLimitError,
)

from .prompts import SYSTEM_PROMPT
from .schemas import (
    ErrorCode,
    ExceptionSlot,
    IntervalSlot,
    LLMResponse,
    ParseLogData,
    ParseStatus,
    ReasoningEffort,
    ReasoningFormat,
)
from .validation import (
    DEFAULT_MAX_HISTORY_CHARS,
    DEFAULT_RATE_LIMIT_MAX_WAIT,
    MAX_LOG_INPUT_LENGTH,
    DomainValidationError,
    build_llm_response,
    build_parse_log,
    clean_text,
    format_utc_offset,
    parse_llm_response,
    strip_invisible_chars,
    strip_model_wrappers,
    validate_fallback_models_seq,
    validate_history,
    validate_input_length,
    validate_json_object,
    validate_parser_config,
    validate_timezone,
)

logger = logging.getLogger(__name__)

_WEEKDAYS_RU: tuple[str, ...] = (
    "понедельник",
    "вторник",
    "среда",
    "четверг",
    "пятница",
    "суббота",
    "воскресенье",
)

# Перехватывает открывающие и закрывающие маркеры user_input независимо от регистра
# и пробелов, не поглощая произвольный текст до следующего символа '>'.
_USER_INPUT_TAG_RE = re.compile(r"<\s*(/?)\s*user_input\b(?:\s*>)?", re.IGNORECASE)


def _escape_user_input_tag(match: re.Match[str]) -> str:
    is_closing = bool(match.group(1))
    suffix = ">" if match.group(0).endswith(">") else ""
    if is_closing:
        return rf"<\/user_input{suffix}"
    return rf"\<user_input{suffix}"


_MAX_ERROR_META_FIELD_LENGTH = 64

_KNOWN_SCHEMA_FIELDS: frozenset[str] = frozenset(
    {
        *IntervalSlot.model_fields,
        *ExceptionSlot.model_fields,
        *ParseLogData.model_fields,
        *LLMResponse.model_fields,
    }
)


class _RateLimitCooldownError(Exception):
    """Внутреннее исключение: все доступные модели находятся в активном 429-cooldown."""

    def __init__(self, wait_sec: float) -> None:
        super().__init__(f"Rate limit cooldown active ({wait_sec:.1f}s)")
        self.wait_sec = wait_sec


def _sanitize_validation_loc(loc: Sequence[object]) -> str:
    """Оставляет в пути ошибки Pydantic только известные поля схем и целочисленные индексы."""
    parts: list[str] = []
    for part in loc:
        if isinstance(part, int) and not isinstance(part, bool):
            parts.append(str(part))
        elif isinstance(part, str) and part in _KNOWN_SCHEMA_FIELDS:
            parts.append(part)
        else:
            parts.append("<unknown_field>")
    return ".".join(parts)


def _reject_duplicate_json_keys(
    pairs: list[tuple[str, object]],
) -> dict[str, object]:
    """Отклоняет повторяющиеся ключи на любом уровне вложенности JSON-объекта."""
    result: dict[str, object] = {}
    for key, value in pairs:
        if key in result:
            raise json.JSONDecodeError("Повторяющийся ключ в JSON-объекте", "", 0)
        result[key] = value
    return result


def _sanitize_error_meta(value: object) -> str | None:
    if not isinstance(value, str):
        return None
    cleaned = " ".join(value.split())
    if not cleaned:
        return None
    return cleaned[:_MAX_ERROR_META_FIELD_LENGTH]


def _format_groq_error(exc: GroqError) -> str:
    """Форматирует ошибку Groq без сырого текста пользователя и тела ответа API."""
    parts = [type(exc).__name__]
    status_code = getattr(exc, "status_code", None)
    if isinstance(status_code, int) and not isinstance(status_code, bool):
        parts.append(f"status_code={status_code}")
    body = getattr(exc, "body", None)
    error_obj = body.get("error") if isinstance(body, dict) else None
    if isinstance(error_obj, dict):
        err_type = _sanitize_error_meta(error_obj.get("type"))
        err_code = _sanitize_error_meta(error_obj.get("code"))
        if err_type:
            parts.append(f"type={err_type}")
        if err_code:
            parts.append(f"code={err_code}")
    return ", ".join(parts)


def _is_json_validate_failed(exc: BaseException) -> bool:
    """Проверяет, является ли ошибка Groq 400 BadRequestError с code='json_validate_failed'."""
    if not isinstance(exc, BadRequestError):
        return False
    body = getattr(exc, "body", None)
    error_obj = body.get("error") if isinstance(body, dict) else None
    return (
        isinstance(error_obj, dict)
        and error_obj.get("code") == "json_validate_failed"
    )


def _find_dst_transitions(
    tz: ZoneInfo,
    now: datetime,
    *,
    horizon_days: int = 366,
    max_transitions: int = 4,
) -> list[tuple[datetime, str]]:
    """Находит до ``max_transitions`` ближайших переходов DST в поясе ``tz`` в пределах года."""
    base_utc = now.astimezone(dt_timezone.utc)
    current_offset = base_utc.astimezone(tz).utcoffset()
    transitions: list[tuple[datetime, str]] = []

    prev_utc = base_utc
    step_days = 15
    for days in range(step_days, horizon_days + step_days, step_days):
        probe_utc = base_utc + timedelta(days=min(days, horizon_days))
        probe_offset = probe_utc.astimezone(tz).utcoffset()
        if probe_offset != current_offset:
            lo = prev_utc
            hi = probe_utc
            while (hi - lo) > timedelta(seconds=1):
                mid = lo + (hi - lo) // 2
                if mid.astimezone(tz).utcoffset() == current_offset:
                    lo = mid
                else:
                    hi = mid
            transition_local = hi.astimezone(tz)
            transitions.append((transition_local, format_utc_offset(transition_local)))
            current_offset = probe_offset
            if len(transitions) >= max_transitions:
                break
        prev_utc = probe_utc
        if days >= horizon_days:
            break
    return transitions


_DURATION_HEADER_RE = re.compile(
    r"^\s*(?:(\d+)m)?(\d+(?:\.\d+)?)(ms|s)?\s*$",
    re.IGNORECASE,
)


def _parse_duration_seconds(raw: object) -> float | None:
    """Разбирает длительность из заголовков retry-after / x-ratelimit-reset-tokens ('4', '650ms', '1m2.5s')."""
    if not isinstance(raw, str):
        return None
    match = _DURATION_HEADER_RE.match(raw)
    if not match:
        return None
    minutes_str, value_str, unit = match.groups()
    minutes = int(minutes_str) if minutes_str else 0
    value = float(value_str)
    if unit and unit.lower() == "ms":
        total = minutes * 60.0 + value / 1000.0
    else:
        total = minutes * 60.0 + value
    if not math.isfinite(total) or total <= 0.0:
        return None
    return total


def _extract_rate_limit_wait_sec(exc: RateLimitError) -> float | None:
    """Извлекает рекомендуемое время ожидания (в секундах) из HTTP-заголовков ответа Groq 429."""
    response = getattr(exc, "response", None)
    headers = getattr(response, "headers", None)
    getter = getattr(headers, "get", None)
    if not callable(getter):
        return None
    for header_name in ("retry-after", "x-ratelimit-reset-tokens"):
        parsed = _parse_duration_seconds(getter(header_name))
        if parsed is not None:
            return parsed
    return None


# Подтверждённые живые модели Groq с независимыми пулами по 8 000 TPM (24 000 TPM суммарно).
_DEFAULT_MODEL = "openai/gpt-oss-120b"
_DEFAULT_FALLBACK_MODELS: tuple[str, ...] = (
    "qwen/qwen3.8-27b",
    "openai/gpt-oss-20b",
)

_EMPTY_INPUT_CLARIFICATION = (
    "Вы отправили пустое сообщение. "
    "Укажите, в какие дни и часы вы свободны."
)

_DEFAULT_USER_MESSAGES: dict[ErrorCode, str] = {
    "invalid_timezone": "Указан некорректный часовой пояс.",
    "input_too_long": "Сообщение слишком длинное. Сократите описание расписания.",
    "invalid_history": "Некорректная история диалога.",
    "rate_limit": "Сервис временно перегружен. Введите расписание вручную.",
    "api_error": "Ошибка сервиса распознавания. Попробуйте позже.",
    "empty_response": "Сервис вернул пустой ответ. Попробуйте позже.",
    "invalid_json": "Не удалось обработать ответ модели. Повторите запрос.",
    "validation_error": (
        "Ответ модели не прошёл валидацию. "
        "Попробуйте повторить или введите вручную."
    ),
    "internal_error": "Внутренняя ошибка сервиса.",
}


def _resolve_fallback_models(
    primary_model: str,
    fallback_models: Sequence[str] | None,
) -> tuple[str, ...]:
    """Формирует упорядоченный список уникальных резервных моделей без дублирования основной."""
    if fallback_models is not None:
        raw_candidates = validate_fallback_models_seq(
            fallback_models, allow_none_msg=True
        )
    else:
        env_raw = os.environ.get("GROQ_FALLBACK_MODELS")
        if env_raw is not None:
            stripped_env = env_raw.strip()
            if not stripped_env or stripped_env.lower() == "none":
                raw_candidates = []
            else:
                raw_candidates = [
                    part.strip() for part in stripped_env.split(",") if part.strip()
                ]
        else:
            raw_candidates = list(_DEFAULT_FALLBACK_MODELS)

    deduped: list[str] = []
    seen: set[str] = {primary_model}
    for candidate in raw_candidates:
        if candidate not in seen:
            seen.add(candidate)
            deduped.append(candidate)
    return tuple(deduped)


class AvailabilityParser:
    """Преобразование текста о доступности в структурированные данные через Groq API."""

    DEFAULT_MODEL = _DEFAULT_MODEL
    DEFAULT_FALLBACK_MODELS: tuple[str, ...] = _DEFAULT_FALLBACK_MODELS
    DEFAULT_TEMPERATURE = 0.0
    DEFAULT_TIMEOUT = 15.0
    DEFAULT_MAX_COMPLETION_TOKENS = 1024
    DEFAULT_MAX_INPUT_LENGTH = 1000
    DEFAULT_MAX_HISTORY_MESSAGES = 6
    DEFAULT_MAX_HISTORY_CHARS = DEFAULT_MAX_HISTORY_CHARS
    DEFAULT_MAX_RETRIES = 0
    DEFAULT_RATE_LIMIT_MAX_WAIT = DEFAULT_RATE_LIMIT_MAX_WAIT
    _TOTAL_TIMEOUT_BUFFER_SEC = 5.0
    _MODEL_COOLDOWN_SEC = 8.0
    _MAX_RATE_LIMIT_COOLDOWN_SEC = 300.0
    _NOT_FOUND_QUARANTINE_SEC = 300.0
    _TIMEOUT_FALLBACK_MIN_REMAINING_SEC = 2.0

    def __init__(
        self,
        api_key: str | None = None,
        model: str | None = None,
        temperature: float = DEFAULT_TEMPERATURE,
        timeout: float = DEFAULT_TIMEOUT,
        max_completion_tokens: int = DEFAULT_MAX_COMPLETION_TOKENS,
        max_input_length: int = DEFAULT_MAX_INPUT_LENGTH,
        max_history_messages: int = DEFAULT_MAX_HISTORY_MESSAGES,
        max_history_chars: int = DEFAULT_MAX_HISTORY_CHARS,
        max_retries: int = DEFAULT_MAX_RETRIES,
        reasoning_format: ReasoningFormat | None = None,
        reasoning_effort: ReasoningEffort | None = None,
        total_timeout: float | None = None,
        fallback_models: Sequence[str] | None = None,
        rate_limit_max_wait: float = DEFAULT_RATE_LIMIT_MAX_WAIT,
        client: AsyncGroq | None = None,
    ) -> None:
        if api_key is not None and not isinstance(api_key, str):
            raise DomainValidationError(
                f"api_key должен быть строкой или None, получено {type(api_key).__name__}"
            )
        if model is not None and not isinstance(model, str):
            raise DomainValidationError(
                f"model должен быть строкой или None, получено {type(model).__name__}"
            )

        resolved_key = ""
        if client is None:
            param_key = api_key.strip() if api_key is not None else ""
            env_key = (os.environ.get("GROQ_API_KEY") or "").strip()
            resolved_key = param_key or env_key
            if not resolved_key:
                raise ValueError(
                    "GROQ_API_KEY не найден ни в параметрах, ни в переменных окружения"
                )

        param_model = model.strip() if model is not None else ""
        env_model = (os.environ.get("GROQ_MODEL") or "").strip()
        resolved_model = param_model or env_model or self.DEFAULT_MODEL
        resolved_fallbacks = _resolve_fallback_models(resolved_model, fallback_models)

        # Конфигурацию проверяем до создания HTTP-клиента, чтобы при ошибке
        # не оставлять незакрытое соединение.
        validate_parser_config(
            model=resolved_model,
            temperature=temperature,
            timeout=timeout,
            max_completion_tokens=max_completion_tokens,
            max_input_length=max_input_length,
            max_history_messages=max_history_messages,
            max_history_chars=max_history_chars,
            max_retries=max_retries,
            reasoning_format=reasoning_format,
            reasoning_effort=reasoning_effort,
            total_timeout=total_timeout,
            fallback_models=resolved_fallbacks,
            rate_limit_max_wait=rate_limit_max_wait,
        )

        self.model = resolved_model
        self.fallback_models = resolved_fallbacks
        self.rate_limit_max_wait = float(rate_limit_max_wait)
        self.temperature = temperature
        self.timeout = timeout
        self.max_completion_tokens = max_completion_tokens
        self.max_input_length = max_input_length
        self.max_history_messages = max_history_messages
        self.max_history_chars = max_history_chars
        self.max_retries = max_retries
        self.reasoning_format = reasoning_format
        self.reasoning_effort = reasoning_effort
        models_count = 1 + len(resolved_fallbacks)
        self.total_timeout = (
            float(total_timeout)
            if total_timeout is not None
            else (
                float(timeout) * (max_retries + 1) * models_count
                + self.rate_limit_max_wait
                + self._TOTAL_TIMEOUT_BUFFER_SEC
            )
        )

        if client is not None:
            self.client = client
            self._owns_client = False
        else:
            self.client = AsyncGroq(
                api_key=resolved_key,
                timeout=self.timeout,
                max_retries=self.max_retries,
            )
            self._owns_client = True
        self._closed: bool = False
        self._cooldown_until: dict[str, float] = {}
        self._cooldown_set_epoch: dict[str, int] = {}
        self._rate_limit_until: dict[str, float] = {}
        self._rate_limit_set_epoch: dict[str, int] = {}
        self._not_found_until: dict[str, float] = {}
        self._not_found_set_epoch: dict[str, int] = {}
        self._cooldown_epoch: int = 0
        self._in_flight: dict[str, int] = {}

    def _now(self, tz: ZoneInfo) -> datetime:
        """Возвращает текущее время в часовом поясе ``tz``."""
        return datetime.now(tz)

    async def aclose(self) -> None:
        """Закрывает внутренний HTTP-клиент Groq (внешний ``client`` не закрывает)."""
        if self._closed:
            return
        self._closed = True
        if self._owns_client:
            await self.client.close()

    async def __aenter__(self) -> "AvailabilityParser":
        return self

    async def __aexit__(
        self,
        exc_type: type[BaseException] | None,
        exc_val: BaseException | None,
        exc_tb: TracebackType | None,
    ) -> None:
        await self.aclose()

    def _build_context_block(
        self,
        tz: ZoneInfo,
        now: datetime | None = None,
    ) -> str:
        """Формирует доверенный блок контекста с текущей датой, временем, днём недели и часовым поясом.

        Имя пояса берётся из проверенного объекта ``tz`` — единый источник для
        названия, смещения и текущей даты. Для поясов с сезонным переводом часов
        дополнительно указывается дата ближайшего перехода DST и новое смещение.
        """
        if now is None:
            now = self._now(tz)
        weekday = _WEEKDAYS_RU[now.weekday()]
        offset_str = format_utc_offset(now, prefix="UTC")
        time_str = now.strftime("%H:%M:%S")

        dst_hint = ""
        dst_transitions = _find_dst_transitions(tz, now)
        if dst_transitions:
            formatted = "; ".join(
                f"с {trans_dt.strftime('%Y-%m-%d %H:%M')} UTC{next_offset}"
                for trans_dt, next_offset in dst_transitions
            )
            dst_hint = f", переходы времени: {formatted}"

        next_mon = now.date() + timedelta(days=7 - now.weekday())
        next_sun = next_mon + timedelta(days=6)
        next_week_days = ", ".join(
            f"{short} {(next_mon + timedelta(days=offset)):%d.%m}"
            for offset, short in enumerate(("пн", "вт", "ср", "чт", "пт", "сб", "вс"))
        )

        return (
            f"[Дата: {now.strftime('%Y-%m-%d')}, время: {time_str}, {weekday}, "
            f"часовой пояс: {tz.key} ({offset_str}), "
            f"след. неделя ({next_mon:%Y-%m-%d}..{next_sun:%Y-%m-%d}): {next_week_days}{dst_hint}]"
        )

    def _build_system_message(
        self,
        tz: ZoneInfo,
        now: datetime | None = None,
    ) -> str:
        """Объединяет базовый SYSTEM_PROMPT с доверенным контекстом текущего времени и пояса."""
        context_block = self._build_context_block(tz, now)
        return f"{SYSTEM_PROMPT}\n\nКОНТЕКСТ ТЕКУЩЕГО ВРЕМЕНИ:\n{context_block}"

    def _build_user_message(self, text: str) -> str:
        """Оборачивает недоверенный ввод пользователя в теги <user_input> с экранированием.

        Невидимые символы форматирования (Cf) удаляются до экранирования тегов,
        чтобы их нельзя было вставить внутрь ``</user_input>``.
        """
        cleaned_text = strip_invisible_chars(text)
        escaped_text = _USER_INPUT_TAG_RE.sub(_escape_user_input_tag, cleaned_text)
        return f"<user_input>\n{escaped_text}\n</user_input>"

    def _make_log(
        self,
        text: str,
        timezone: str,
        *,
        status: ParseStatus,
        parsed_result: dict[str, object] | None = None,
        error_code: ErrorCode | None = None,
        error_message: str | None = None,
        model_name: str | None = None,
    ) -> ParseLogData:
        """Формирует данные лога для таблицы llm_parse_logs."""
        return build_parse_log(
            input_text=text,
            user_timezone=timezone,
            model_name=model_name or self.model,
            status=status,
            parsed_result=parsed_result,
            error_code=error_code,
            error_message=error_message,
            max_input_length=min(self.max_input_length, MAX_LOG_INPUT_LENGTH),
        )

    def _error_response(
        self,
        text: str,
        timezone: str,
        error_code: ErrorCode,
        user_message: str | None = None,
        technical_error: str | None = None,
        model_name: str | None = None,
    ) -> LLMResponse:
        """Единая точка сборки ошибочного LLMResponse и связанного лога."""
        resolved_user_message = (
            user_message if user_message is not None else _DEFAULT_USER_MESSAGES[error_code]
        )
        return build_llm_response(
            status="error",
            error_code=error_code,
            error_message=resolved_user_message,
            log=self._make_log(
                text=text,
                timezone=timezone,
                status="error",
                error_code=error_code,
                error_message=technical_error or resolved_user_message,
                model_name=model_name,
            ),
        )

    def _empty_input_response(self, log_text: str, canonical_tz: str) -> LLMResponse:
        """Собирает ответ needs_clarification для пустого сообщения пользователя."""
        return build_llm_response(
            status="needs_clarification",
            clarification_message=_EMPTY_INPUT_CLARIFICATION,
            log=self._make_log(
                log_text,
                canonical_tz,
                status="needs_clarification",
            ),
        )

    def _ordered_models_for_call(
        self,
        *,
        skip_cooling_if_ready: bool = False,
    ) -> list[str]:
        """Упорядочивает модели: исключает 404-карантин, балансирует готовые по _in_flight, уважает 429-cooldown."""
        all_models = (self.model, *self.fallback_models)
        now_mono = time.monotonic()
        non_dead = [
            m for m in all_models if self._not_found_until.get(m, 0.0) <= now_mono
        ]
        pool = non_dead if non_dead else list(all_models)

        ready_indexed = [
            (idx, m)
            for idx, m in enumerate(pool)
            if self._cooldown_until.get(m, 0.0) <= now_mono
            and self._rate_limit_until.get(m, 0.0) <= now_mono
        ]
        ready_indexed.sort(key=lambda item: (self._in_flight.get(item[1], 0), item[0]))
        ready = [m for _, m in ready_indexed]

        if skip_cooling_if_ready and ready:
            return ready

        non_rl_cooling = [
            m
            for m in pool
            if self._cooldown_until.get(m, 0.0) > now_mono
            and self._rate_limit_until.get(m, 0.0) <= now_mono
        ]
        non_rl_cooling.sort(key=lambda m: self._cooldown_until.get(m, 0.0))

        if ready:
            return ready + non_rl_cooling
        if non_rl_cooling:
            return non_rl_cooling

        rl_cooling = [m for m in pool if self._rate_limit_until.get(m, 0.0) > now_mono]
        rl_cooling.sort(key=lambda m: self._rate_limit_until.get(m, 0.0))
        return rl_cooling

    def _set_model_cooldown(
        self,
        model_name: str,
        until_mono: float,
        *,
        rate_limit: bool = False,
    ) -> None:
        """Выставляет cooldown модели без сокращения уже более длительной блокировки."""
        self._cooldown_epoch += 1
        self._cooldown_until[model_name] = max(
            self._cooldown_until.get(model_name, 0.0), until_mono
        )
        self._cooldown_set_epoch[model_name] = self._cooldown_epoch
        if rate_limit:
            self._rate_limit_until[model_name] = max(
                self._rate_limit_until.get(model_name, 0.0), until_mono
            )
            self._rate_limit_set_epoch[model_name] = self._cooldown_epoch

    def _set_model_not_found(self, model_name: str, until_mono: float) -> None:
        """Переводит модель в 404-карантин с одновременным обновлением cooldown."""
        self._cooldown_epoch += 1
        self._not_found_until[model_name] = max(
            self._not_found_until.get(model_name, 0.0), until_mono
        )
        self._not_found_set_epoch[model_name] = self._cooldown_epoch
        self._cooldown_until[model_name] = max(
            self._cooldown_until.get(model_name, 0.0), until_mono
        )
        self._cooldown_set_epoch[model_name] = self._cooldown_epoch

    def _build_request_kwargs(
        self,
        candidate_model: str,
        messages: list[dict[str, str]],
    ) -> dict[str, object]:
        """Собирает параметры вызова Groq с учётом ограничений семейства модели."""
        kwargs: dict[str, object] = {
            "model": candidate_model,
            "messages": messages,
            "response_format": {"type": "json_object"},
            "temperature": self.temperature,
            "max_completion_tokens": self.max_completion_tokens,
        }
        lower_model = candidate_model.lower()
        if "gpt-oss" in lower_model:
            effort = self.reasoning_effort
            kwargs["reasoning_effort"] = (
                effort if effort in ("low", "medium", "high") else "low"
            )
        elif lower_model.startswith("qwen/qwen3"):
            kwargs["reasoning_format"] = self.reasoning_format or "hidden"
            kwargs["reasoning_effort"] = self.reasoning_effort or "none"
        elif candidate_model == self.model:
            if self.reasoning_format is not None:
                kwargs["reasoning_format"] = self.reasoning_format
            if self.reasoning_effort is not None:
                kwargs["reasoning_effort"] = self.reasoning_effort
        return kwargs

    def _validate_request(
        self,
        text: str | None,
        timezone: str,
        history: list[dict[str, str]] | None,
    ) -> tuple[ZoneInfo, str, list[dict[str, str]], str, str] | LLMResponse:
        """Проверяет состояние парсера, часовой пояс, историю и входной текст до вызова API."""
        safe_tz = (
            ""
            if timezone is None
            else (timezone if isinstance(timezone, str) else str(timezone))
        )
        log_text = text if isinstance(text, str) else ""

        if self._closed:
            return self._error_response(
                text=log_text,
                timezone=safe_tz,
                error_code="internal_error",
                technical_error="Клиент AvailabilityParser уже закрыт",
            )

        try:
            tz = validate_timezone(timezone)
        except DomainValidationError as exc:
            return self._error_response(
                text=log_text,
                timezone=safe_tz,
                error_code="invalid_timezone",
                technical_error=str(exc),
            )

        canonical_tz = tz.key

        try:
            safe_history = validate_history(
                history,
                self.max_history_messages,
                self.max_history_chars,
            )
        except DomainValidationError as exc:
            return self._error_response(
                text=log_text,
                timezone=canonical_tz,
                error_code="invalid_history",
                technical_error=str(exc),
            )

        if text is None:
            return self._empty_input_response("", canonical_tz)

        if not isinstance(text, str):
            return self._error_response(
                text="",
                timezone=canonical_tz,
                error_code="validation_error",
                user_message="Текст сообщения должен быть строкой.",
                technical_error=f"Expected str for text, got {type(text).__name__}",
            )

        try:
            validate_input_length(text, self.max_input_length)
        except DomainValidationError as exc:
            return self._error_response(
                text=text[: self.max_input_length],
                timezone=canonical_tz,
                error_code="input_too_long",
                user_message=(
                    f"Сообщение слишком длинное (максимум {self.max_input_length} символов). "
                    "Сократите описание расписания."
                ),
                technical_error=str(exc),
            )

        text_clean = clean_text(text)
        if not text_clean:
            return self._empty_input_response(text, canonical_tz)

        return tz, canonical_tz, safe_history, text, text_clean

    def _build_messages(
        self,
        tz: ZoneInfo,
        now: datetime,
        safe_history: list[dict[str, str]],
        text_clean: str,
    ) -> list[dict[str, str]]:
        """Формирует список сообщений для Groq API с доверенным системным контекстом и тегами ввода."""
        system_content = self._build_system_message(tz, now)
        formatted_history = [
            {
                "role": item["role"],
                "content": (
                    self._build_user_message(item["content"])
                    if item["role"] == "user"
                    else clean_text(item["content"])
                ),
            }
            for item in safe_history
        ]
        return [
            {"role": "system", "content": system_content},
            *formatted_history,
            {
                "role": "user",
                "content": self._build_user_message(text_clean),
            },
        ]

    async def _call_with_fallback(
        self,
        messages: list[dict[str, str]],
        call_started_mono: float,
        active_model_ref: list[str],
        tz: ZoneInfo,
    ) -> tuple[object, str]:
        """Выполняет запрос по каскаду моделей с балансировкой _in_flight, карантином 404 и retry-after."""
        waited_total = 0.0
        json_validate_fallbacks = 0
        tiny_sleep_streak = 0

        while True:
            models_to_try = self._ordered_models_for_call(
                skip_cooling_if_ready=waited_total > 0.0
            )
            now_before_round = time.monotonic()
            if models_to_try and all(
                self._rate_limit_until.get(m, 0.0) > now_before_round
                for m in models_to_try
            ):
                earliest_model = min(
                    models_to_try, key=lambda m: self._rate_limit_until[m]
                )
                wait_needed = self._rate_limit_until[earliest_model] - now_before_round
                remaining_wait_budget = self.rate_limit_max_wait - waited_total
                elapsed_total = now_before_round - call_started_mono
                remaining_timeout = self.total_timeout - elapsed_total - 1.5
                allowed_sleep = min(remaining_wait_budget, remaining_timeout)
                if allowed_sleep > 0.0 and wait_needed <= allowed_sleep:
                    if wait_needed < 0.5:
                        backoff_floor = (
                            min(0.25 * (2 ** min(tiny_sleep_streak - 1, 3)), 2.0)
                            if tiny_sleep_streak >= 1
                            else 0.0
                        )
                        effective_wait = max(wait_needed, backoff_floor)
                        if effective_wait > allowed_sleep:
                            active_model_ref[0] = earliest_model
                            raise _RateLimitCooldownError(effective_wait)
                        sleep_sec = min(effective_wait + 0.005, allowed_sleep)
                        tiny_sleep_streak += 1
                    else:
                        tiny_sleep_streak = 0
                        jitter = random.uniform(0.05, 0.25)
                        sleep_sec = min(wait_needed + jitter, allowed_sleep)
                    logger.warning(
                        "All Groq models are in rate-limit cooldown; waiting %.2fs",
                        sleep_sec,
                    )
                    await asyncio.sleep(sleep_sec)
                    waited_total += sleep_sec
                    messages = [
                        {"role": "system", "content": self._build_system_message(tz, self._now(tz))},
                        *messages[1:],
                    ]
                    continue
                active_model_ref[0] = earliest_model
                raise _RateLimitCooldownError(wait_needed)

            min_retry_hint: float | None = None
            last_exc: Exception | None = None
            last_rate_limit_exc: RateLimitError | None = None
            last_rate_limit_model = active_model_ref[0]

            for idx, candidate_model in enumerate(models_to_try):
                active_model_ref[0] = candidate_model
                request_kwargs = self._build_request_kwargs(
                    candidate_model,
                    messages,
                )
                attempt_epoch = self._cooldown_epoch
                try:
                    self._in_flight[candidate_model] = (
                        self._in_flight.get(candidate_model, 0) + 1
                    )
                    try:
                        response = await self.client.chat.completions.create(  # type: ignore[call-overload]
                            **request_kwargs,  # pyright: ignore[reportArgumentType]
                        )
                    finally:
                        remaining_inflight = self._in_flight.get(candidate_model, 0) - 1
                        if remaining_inflight > 0:
                            self._in_flight[candidate_model] = remaining_inflight
                        else:
                            self._in_flight.pop(candidate_model, None)
                    if self._cooldown_set_epoch.get(candidate_model, 0) <= attempt_epoch:
                        self._cooldown_until.pop(candidate_model, None)
                        self._cooldown_set_epoch.pop(candidate_model, None)
                    if (
                        self._rate_limit_set_epoch.get(candidate_model, 0)
                        <= attempt_epoch
                    ):
                        self._rate_limit_until.pop(candidate_model, None)
                        self._rate_limit_set_epoch.pop(candidate_model, None)
                    if (
                        self._not_found_set_epoch.get(candidate_model, 0)
                        <= attempt_epoch
                    ):
                        self._not_found_until.pop(candidate_model, None)
                        self._not_found_set_epoch.pop(candidate_model, None)
                    return response, candidate_model
                except (
                    RateLimitError,
                    NotFoundError,
                    InternalServerError,
                    APITimeoutError,
                    BadRequestError,
                ) as fb_exc:
                    last_exc = fb_exc
                    now_mono = time.monotonic()

                    if isinstance(fb_exc, BadRequestError):
                        if (
                            not _is_json_validate_failed(fb_exc)
                            or json_validate_fallbacks >= 1
                            or idx + 1 >= len(models_to_try)
                        ):
                            raise
                        json_validate_fallbacks += 1
                    elif isinstance(fb_exc, APITimeoutError):
                        remaining_after_timeout = self.total_timeout - (
                            now_mono - call_started_mono
                        )
                        if (
                            idx + 1 >= len(models_to_try)
                            or remaining_after_timeout
                            <= self._TIMEOUT_FALLBACK_MIN_REMAINING_SEC
                        ):
                            raise
                        self._set_model_cooldown(
                            candidate_model, now_mono + self._MODEL_COOLDOWN_SEC
                        )
                    elif isinstance(fb_exc, RateLimitError):
                        last_rate_limit_exc = fb_exc
                        last_rate_limit_model = candidate_model
                        hint = _extract_rate_limit_wait_sec(fb_exc)
                        if hint is not None and (
                            min_retry_hint is None or hint < min_retry_hint
                        ):
                            min_retry_hint = hint
                        cooldown = (
                            min(hint, self._MAX_RATE_LIMIT_COOLDOWN_SEC)
                            if hint is not None
                            else self._MODEL_COOLDOWN_SEC
                        )
                        self._set_model_cooldown(
                            candidate_model, now_mono + cooldown, rate_limit=True
                        )
                    elif isinstance(fb_exc, NotFoundError):
                        self._set_model_not_found(
                            candidate_model, now_mono + self._NOT_FOUND_QUARANTINE_SEC
                        )
                    else:
                        self._set_model_cooldown(
                            candidate_model, now_mono + self._MODEL_COOLDOWN_SEC
                        )

                    if idx + 1 < len(models_to_try):
                        logger.warning(
                            "Groq fallback from %s (%s) to %s",
                            candidate_model,
                            _format_groq_error(fb_exc),
                            models_to_try[idx + 1],
                        )
                        continue

            remaining_wait_budget = self.rate_limit_max_wait - waited_total
            elapsed_total = time.monotonic() - call_started_mono
            remaining_timeout = self.total_timeout - elapsed_total - 1.5
            allowed_sleep = min(remaining_wait_budget, remaining_timeout)

            if (
                last_rate_limit_exc is not None
                and min_retry_hint is not None
                and allowed_sleep > 0.0
                and min_retry_hint <= allowed_sleep
            ):
                if min_retry_hint < 0.5:
                    backoff_floor = (
                        min(0.25 * (2 ** min(tiny_sleep_streak - 1, 3)), 2.0)
                        if tiny_sleep_streak >= 1
                        else 0.0
                    )
                    effective_wait = max(min_retry_hint, backoff_floor)
                    if effective_wait > allowed_sleep:
                        active_model_ref[0] = last_rate_limit_model
                        raise last_rate_limit_exc
                    sleep_sec = min(effective_wait, allowed_sleep)
                    tiny_sleep_streak += 1
                    if backoff_floor > 0.0:
                        self._set_model_cooldown(
                            last_rate_limit_model,
                            time.monotonic() + sleep_sec,
                            rate_limit=True,
                        )
                else:
                    tiny_sleep_streak = 0
                    jitter = random.uniform(0.05, 0.45)
                    sleep_sec = min(min_retry_hint + jitter, allowed_sleep)
                logger.warning(
                    "All Groq models hit rate limit; waiting %.2fs for token refill",
                    sleep_sec,
                )
                await asyncio.sleep(sleep_sec)
                waited_total += sleep_sec
                messages = [
                    {"role": "system", "content": self._build_system_message(tz, self._now(tz))},
                    *messages[1:],
                ]
                continue

            if last_rate_limit_exc is not None:
                active_model_ref[0] = last_rate_limit_model
                raise last_rate_limit_exc
            if last_exc is not None:
                raise last_exc
            raise RuntimeError("No models configured for Groq cascade")

    def _extract_raw_content(
        self,
        response: object,
        *,
        text: str,
        canonical_tz: str,
        active_model: str,
    ) -> str | LLMResponse:
        """Проверяет choices, finish_reason и извлекает непустой текст ответа модели."""
        choices = getattr(response, "choices", None)
        if not choices:
            return self._error_response(
                text=text,
                timezone=canonical_tz,
                error_code="empty_response",
                user_message="Сервис не вернул ответ. Попробуйте позже.",
                technical_error="Groq API returned empty choices list",
                model_name=active_model,
            )

        choice = choices[0]
        finish_reason = getattr(choice, "finish_reason", None)
        message = getattr(choice, "message", None)

        if finish_reason == "length":
            return self._error_response(
                text=text,
                timezone=canonical_tz,
                error_code="invalid_json",
                technical_error="Генерация оборвана по лимиту max_completion_tokens (finish_reason='length')",
                model_name=active_model,
            )

        if finish_reason == "content_filter":
            return self._error_response(
                text=text,
                timezone=canonical_tz,
                error_code="api_error",
                technical_error="Ответ модели заблокирован фильтром (finish_reason='content_filter')",
                model_name=active_model,
            )

        if finish_reason not in (None, "stop"):
            safe_reason = _sanitize_error_meta(str(finish_reason)) or "unknown"
            return self._error_response(
                text=text,
                timezone=canonical_tz,
                error_code="api_error",
                technical_error=f"Неожиданный finish_reason модели: {safe_reason!r}",
                model_name=active_model,
            )

        if message is None:
            return self._error_response(
                text=text,
                timezone=canonical_tz,
                error_code="empty_response",
                technical_error="Groq API returned choice with message=None",
                model_name=active_model,
            )

        raw = getattr(message, "content", None)
        if not isinstance(raw, str) or not raw.strip():
            return self._error_response(
                text=text,
                timezone=canonical_tz,
                error_code="empty_response",
                technical_error="Groq API returned empty message content",
                model_name=active_model,
            )

        return raw

    async def parse_availability(
        self,
        text: str | None,
        timezone: str = "Europe/Moscow",
        history: list[dict[str, str]] | None = None,
    ) -> LLMResponse:
        """Асинхронный разбор текста доступности.

        Неверные типы входных аргументов перехватываются защитно и возвращают
        ``LLMResponse`` со статусом ``"error"`` без выброса исключений.
        """
        validated = self._validate_request(text, timezone, history)
        if isinstance(validated, LLMResponse):
            return validated

        tz, canonical_tz, safe_history, orig_text, text_clean = validated
        now = self._now(tz)
        messages = self._build_messages(tz, now, safe_history, text_clean)

        active_model_ref = [self.model]
        call_started_mono = time.monotonic()

        try:
            async with asyncio.timeout(self.total_timeout):
                response, active_model = await self._call_with_fallback(
                    messages, call_started_mono, active_model_ref, tz
                )
                active_model_ref[0] = active_model
                completed_now = self._now(tz)

                raw_or_error = self._extract_raw_content(
                    response,
                    text=orig_text,
                    canonical_tz=canonical_tz,
                    active_model=active_model,
                )
                if isinstance(raw_or_error, LLMResponse):
                    return raw_or_error

                cleaned_raw = strip_model_wrappers(raw_or_error)
                parsed = json.loads(
                    cleaned_raw,
                    object_pairs_hook=_reject_duplicate_json_keys,
                )

                try:
                    data = validate_json_object(parsed)
                except DomainValidationError as exc:
                    return self._error_response(
                        text=orig_text,
                        timezone=canonical_tz,
                        error_code="invalid_json",
                        technical_error=str(exc),
                        model_name=active_model,
                    )

                return parse_llm_response(
                    data,
                    input_text=orig_text,
                    user_timezone=canonical_tz,
                    model_name=active_model,
                    tz=tz,
                    now=now,
                    clarification_now=completed_now,
                    max_input_length=min(self.max_input_length, MAX_LOG_INPUT_LENGTH),
                )

        except _RateLimitCooldownError as exc:
            technical = f"RateLimitCooldown, retry_after={exc.wait_sec:.1f}s"
            logger.warning("Groq rate limit cooldown active: %s", technical)
            return self._error_response(
                text=orig_text,
                timezone=canonical_tz,
                error_code="rate_limit",
                technical_error=technical,
                model_name=active_model_ref[0],
            )

        except RateLimitError as exc:
            technical = _format_groq_error(exc)
            logger.warning("Groq rate limit: %s", technical)
            return self._error_response(
                text=orig_text,
                timezone=canonical_tz,
                error_code="rate_limit",
                technical_error=technical,
                model_name=active_model_ref[0],
            )

        except pydantic.ValidationError as exc:
            # Не логируем input_value и неизвестные имена ключей в системные логи и БД.
            safe_errors = exc.errors(include_input=False)
            sanitized_parts = [
                f"{_sanitize_validation_loc(err.get('loc', ()))}: "
                f"{_sanitize_error_meta(err.get('msg')) or 'validation error'} "
                f"({_sanitize_error_meta(err.get('type')) or 'unknown'})"
                for err in safe_errors
            ]
            technical = "; ".join(sanitized_parts) or "Pydantic validation error"
            logger.error("Validation error: %s", technical)
            return self._error_response(
                text=orig_text,
                timezone=canonical_tz,
                error_code="validation_error",
                technical_error=technical,
                model_name=active_model_ref[0],
            )

        except DomainValidationError as exc:
            logger.error("Domain validation error: %s", type(exc).__name__)
            return self._error_response(
                text=orig_text,
                timezone=canonical_tz,
                error_code="validation_error",
                technical_error=str(exc),
                model_name=active_model_ref[0],
            )

        except TimeoutError:
            logger.error("Groq API total timeout exceeded (%.1fs)", self.total_timeout)
            return self._error_response(
                text=orig_text,
                timezone=canonical_tz,
                error_code="api_error",
                technical_error=f"Превышен общий таймаут запроса ({self.total_timeout}s)",
                model_name=active_model_ref[0],
            )

        except GroqError as exc:
            technical = _format_groq_error(exc)
            error_code: ErrorCode = (
                "invalid_json" if _is_json_validate_failed(exc) else "api_error"
            )
            logger.error("Groq API error: %s", technical)
            return self._error_response(
                text=orig_text,
                timezone=canonical_tz,
                error_code=error_code,
                technical_error=technical,
                model_name=active_model_ref[0],
            )

        except json.JSONDecodeError as exc:
            logger.error("JSON decode error: %s", exc.msg)
            return self._error_response(
                text=orig_text,
                timezone=canonical_tz,
                error_code="invalid_json",
                technical_error=f"{exc.msg} (line {exc.lineno}, col {exc.colno})",
                model_name=active_model_ref[0],
            )

        except RecursionError:
            logger.error("JSON recursion limit exceeded")
            return self._error_response(
                text=orig_text,
                timezone=canonical_tz,
                error_code="invalid_json",
                technical_error="Превышена допустимая глубина вложенности JSON",
                model_name=active_model_ref[0],
            )

        except Exception as exc:
            logger.error("Unexpected error: %s", type(exc).__name__)
            return self._error_response(
                text=orig_text,
                timezone=canonical_tz,
                error_code="internal_error",
                technical_error=type(exc).__name__,
                model_name=active_model_ref[0],
            )
