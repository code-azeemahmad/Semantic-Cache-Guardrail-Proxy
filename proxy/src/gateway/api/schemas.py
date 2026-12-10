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


class ChatMessage(BaseModel):
    model_config = ConfigDict(extra="allow")

    role: Literal["system", "user", "assistant"]
    content: str

    @field_validator("content", mode="before")
    @classmethod
    def text_only(cls, value: Any) -> Any:
        if isinstance(value, list):
            raise ValueError("non-text message content (e.g. images) is not supported")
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

    @model_validator(mode="after")
    def reject_unsupported_features(self) -> Self:
        extra = self.model_extra or {}
        for name in sorted(UNSUPPORTED_FIELDS & extra.keys()):
            raise ValueError(f"field '{name}' is not supported")
        if extra.get("n", 1) != 1:
            raise ValueError("n > 1 is not supported")
        return self
