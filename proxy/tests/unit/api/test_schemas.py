from typing import Any

import pytest
from pydantic import ValidationError

from gateway.api.schemas import ChatCompletionRequest


def body(**overrides: Any) -> dict[str, Any]:
    base: dict[str, Any] = {
        "model": "default",
        "messages": [{"role": "user", "content": "What is semantic caching?"}],
    }
    base.update(overrides)
    return base


def test_minimal_request_gets_defaults() -> None:
    request = ChatCompletionRequest.model_validate(body())

    assert request.stream is False
    assert request.cache == "default"
    assert request.messages[0].role == "user"


def test_all_documented_fields_are_accepted() -> None:
    request = ChatCompletionRequest.model_validate(
        body(
            messages=[
                {"role": "system", "content": "Be brief."},
                {"role": "user", "content": "Hi"},
                {"role": "assistant", "content": "Hello"},
                {"role": "user", "content": "Again"},
            ],
            stream=True,
            temperature=0.2,
            top_p=0.9,
            max_tokens=128,
            stop=["\n\n"],
            seed=7,
            response_format={"type": "json_object"},
            stream_options={"include_usage": True},
            cache="bypass",
        )
    )

    assert request.max_tokens == 128
    assert request.cache == "bypass"


def test_unknown_harmless_fields_are_kept() -> None:
    request = ChatCompletionRequest.model_validate(body(user="client-side-id"))

    assert request.model_extra == {"user": "client-side-id"}


@pytest.mark.parametrize(
    "overrides",
    [
        {"messages": []},
        {"messages": [{"role": "tool", "content": "x"}]},
        {"messages": [{"role": "user"}]},
        {"model": ""},
        {"temperature": -0.1},
        {"temperature": 2.01},
        {"top_p": 1.5},
        {"max_tokens": 0},
        {"max_tokens": 4097},
        {"stop": ["a", "b", "c", "d", "e"]},
        {"cache": "sometimes"},
    ],
)
def test_out_of_range_values_are_rejected(overrides: dict[str, Any]) -> None:
    with pytest.raises(ValidationError):
        ChatCompletionRequest.model_validate(body(**overrides))


@pytest.mark.parametrize(
    "overrides",
    [
        {"tools": [{"type": "function", "function": {"name": "f"}}]},
        {"tool_choice": "auto"},
        {"functions": [{"name": "f"}]},
        {"n": 2},
        {"logprobs": True},
        {
            "messages": [
                {
                    "role": "user",
                    "content": [{"type": "image_url", "image_url": {"url": "http://x"}}],
                }
            ]
        },
    ],
)
def test_unsupported_features_are_rejected_not_ignored(overrides: dict[str, Any]) -> None:
    with pytest.raises(ValidationError, match="not supported"):
        ChatCompletionRequest.model_validate(body(**overrides))


def test_n_equal_to_one_is_allowed() -> None:
    assert ChatCompletionRequest.model_validate(body(n=1)).model_extra == {"n": 1}
