"""Pydantic-схемы данных модуля MeetSync-LLM."""

from typing import Literal

from pydantic import AwareDatetime, BaseModel, ConfigDict, Field, StrictBool, StrictInt

# Статусы, которые вправе вернуть сама LLM. Это подмножество ParseStatus.
LLMStatus = Literal["success", "needs_clarification"]

# Статусы итогового ответа модуля. "error" выставляет только приложение
# (ошибки API, валидации, внутренние ошибки) — модель его возвращать не может.
ParseStatus = Literal["success", "needs_clarification", "error"]

ReasoningFormat = Literal["parsed", "hidden"]

ReasoningEffort = Literal["none", "default", "low", "medium", "high"]

ErrorCode = Literal[
    "invalid_timezone",
    "input_too_long",
    "invalid_history",
    "rate_limit",
    "api_error",
    "empty_response",
    "invalid_json",
    "validation_error",
    "internal_error",
]

# Совместим с JSON Schema (ECMA-262), Pydantic v2 и Python re (3.11+).
# Сочетание pattern + min_length=5 + max_length=5 исключает завершающий '\n'
# и не-ASCII цифры Unicode.
TIME_24H_PATTERN = r"^(?:[01][0-9]|2[0-3]):[0-5][0-9]$"


class IntervalSlot(BaseModel):
    """Одно повторяющееся окно доступности (строка таблицы intervals)."""

    model_config = ConfigDict(extra="forbid", frozen=True)

    day: StrictInt = Field(ge=1, le=7, description="ISO день недели: 1=Пн, 7=Вс")
    start_time: str = Field(
        min_length=5,
        max_length=5,
        pattern=TIME_24H_PATTERN,
        description="Начало в формате ЧЧ:ММ (24ч, 00:00–23:59)",
    )
    end_time: str = Field(
        min_length=5,
        max_length=5,
        pattern=TIME_24H_PATTERN,
        description="Конец в формате ЧЧ:ММ (24ч, 00:00–23:59)",
    )


class ExceptionSlot(BaseModel):
    """Разовое изменение доступности (строка таблицы availability_exceptions)."""

    model_config = ConfigDict(extra="forbid", frozen=True)

    is_free: StrictBool = Field(description="True — свободен, False — занят")
    start_datetime: AwareDatetime = Field(
        description="ISO 8601 дата-время с часовым поясом"
    )
    end_datetime: AwareDatetime = Field(
        description="ISO 8601 дата-время с часовым поясом"
    )


class ParseLogData(BaseModel):
    """Данные для таблицы llm_parse_logs."""

    model_config = ConfigDict(extra="forbid", frozen=True)

    input_text: str
    parsed_result: dict[str, object] = Field(default_factory=dict)
    user_timezone: str
    model_name: str = Field(min_length=1)
    status: ParseStatus
    error_code: ErrorCode | None = None
    error_message: str | None = None

    def to_db_dict(self) -> dict[str, object]:
        """Возвращает словарь полей, строго соответствующий колонкам llm_parse_logs.

        Колонка ``is_correct`` заполняется бэкендом отдельно (изначально NULL).
        Служебное поле приложения ``error_code`` исключается.
        """
        return self.model_dump(exclude={"error_code"})


class LLMResponse(BaseModel):
    """Итоговый ответ LLM-модуля для бэкенда.

    Согласованность статуса, полей и лога (см. ``validate_llm_response_rules``)
    проверяется на уровне фабрики ``build_llm_response``: она единственная
    точка сборки ответа и заодно выполняет дедупликацию слотов.
    """

    model_config = ConfigDict(extra="forbid", frozen=True)

    status: ParseStatus
    intervals: list[IntervalSlot] = Field(default_factory=list)
    exceptions: list[ExceptionSlot] = Field(default_factory=list)
    summary_ru: str | None = None
    clarification_message: str | None = None
    error_code: ErrorCode | None = None
    error_message: str | None = None
    log: ParseLogData
