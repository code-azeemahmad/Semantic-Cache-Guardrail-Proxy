"""OpenAI-compatible request schemas (docs/api.md section 1).

Unknown harmless fields are kept (`extra="allow"`), but features the gateway cannot honour
are rejected with a clear message instead of being silently ignored.
"""

from typing import Annotated, Any, Literal, Self

from pydantic import BaseModel, ConfigDict, Field, field_validator, model_validator

MAX_STOP_SEQUENCES = 4
MAX_COMPLETION_TOKENS = 4096
UNSUPPORTED_FIELDS = frozenset(
    {"tools", "tool_choice", "functions", "function_call", "logprobs", "top_logprobs", "audio"}
)

CacheMode = Literal["default", "bypass", "refresh"]

NON_TEXT_CONTENT = "non-text message content (e.g. images) is not supported"
N_UNSUPPORTED = "n > 1 is not supported"
INVALID_TEXT = "request contains text that is not valid Unicode"


def unsupported_field(name: str) -> str:
    return f"field '{name}' is not supported"


# Validator messages the error handler may show (api/errors.py shows no other pydantic text).
VALIDATOR_MESSAGES = frozenset(
    {
        NON_TEXT_CONTENT,
        N_UNSUPPORTED,
        INVALID_TEXT,
        *(unsupported_field(n) for n in UNSUPPORTED_FIELDS),
    }
)


def has_lone_surrogate(value: Any) -> bool:
    """True if any string (or dict key) in a JSON value holds a UTF-16 surrogate: valid JSON
    ("\\ud800") but not text, so no guard, cache key or upstream call can encode it."""
    if isinstance(value, str):
        return any("\ud800" <= char <= "\udfff" for char in value)
    if isinstance(value, dict):
        return any(has_lone_surrogate(k) or has_lone_surrogate(v) for k, v in value.items())
    if isinstance(value, list):
        return any(has_lone_surrogate(item) for item in value)
    return False


class ChatMessage(BaseModel):
    model_config = ConfigDict(extra="allow")

    role: Literal["system", "user", "assistant"]
    content: str

    @field_validator("content", mode="before")
    @classmethod
    def text_only(cls, value: Any) -> Any:
        if isinstance(value, list):
            raise ValueError(NON_TEXT_CONTENT)
        return value


class ChatCompletionRequest(BaseModel):
    model_config = ConfigDict(extra="allow")

    model: str = Field(min_length=1)
    messages: list[ChatMessage] = Field(min_length=1)
    stream: bool = False
    temperature: float | None = Field(default=None, ge=0, le=2)
    top_p: float | None = Field(default=None, ge=0, le=1)
    max_tokens: int | None = Field(default=None, ge=1, le=MAX_COMPLETION_TOKENS)
    stop: str | Annotated[list[str], Field(max_length=MAX_STOP_SEQUENCES)] | None = None
    seed: int | None = None
    response_format: dict[str, Any] | None = None
    stream_options: dict[str, Any] | None = None
    cache: CacheMode = "default"

    @model_validator(mode="before")
    @classmethod
    def reject_invalid_text(cls, data: Any) -> Any:
        if has_lone_surrogate(data):
            raise ValueError(INVALID_TEXT)
        return data

    @model_validator(mode="after")
    def reject_unsupported_features(self) -> Self:
        extra = self.model_extra or {}
        for name in sorted(UNSUPPORTED_FIELDS & extra.keys()):
            raise ValueError(unsupported_field(name))
        if extra.get("n", 1) != 1:
            raise ValueError(N_UNSUPPORTED)
        return self


# Field names that may appear in a validation error's location (never client-chosen keys).
FIELD_NAMES = frozenset(ChatCompletionRequest.model_fields) | frozenset(ChatMessage.model_fields)
