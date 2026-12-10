from typing import Any

import pytest

from gateway.api.schemas import ChatCompletionRequest
from gateway.auth.tenant_state import TenantPolicy
from gateway.guardrails.base import ALLOW, GuardAction, GuardCategory, GuardResult
from gateway.pipeline.eligibility import (
    ELIGIBLE,
    Eligibility,
    IneligibleReason,
    check_eligibility,
)

SYSTEM = ("system", "You are terse.")
USER = ("user", "What is the capital of France?")
ASSISTANT = ("assistant", "Paris.")


def policy(**overrides: Any) -> TenantPolicy:
    values: dict[str, Any] = {
        "rpm": 60,
        "burst": 10,
        "daily_token_budget": 100_000,
        "max_prompt_tokens": 4096,
        "pii_mode": "redact",
        "injection_mode": "flag",
        "banned_patterns": (),
        "cache_enabled": True,
        "semantic_enabled": True,
        "similarity_threshold": 0.9,
        "verify_band": 0.0,
        "max_cache_temperature": 0.3,
        "exact_ttl_seconds": 3600,
        "semantic_ttl_seconds": 3600,
        "output_mode": "streaming",
    }
    return TenantPolicy(**{**values, **overrides})


def request(
    *messages: tuple[str, str], extra_message_fields: dict[str, Any] | None = None, **params: Any
) -> ChatCompletionRequest:
    body = {
        "model": "default",
        "messages": [
            {"role": role, "content": content, **(extra_message_fields or {})}
            for role, content in (messages or (USER,))
        ],
        **{"temperature": 0.0, **params},
    }
    return ChatCompletionRequest.model_validate(body)


def flagged(*categories: tuple[GuardCategory, GuardAction]) -> GuardResult:
    found = dict(categories)
    action = max(found.values())
    redacted = ("<EMAIL_ADDRESS>",) if action is GuardAction.REDACT else None
    return GuardResult(action, found, redacted)


def check(
    req: ChatCompletionRequest | None = None,
    pol: TenantPolicy | None = None,
    guard: GuardResult = ALLOW,
) -> Eligibility:
    return check_eligibility(req or request(), pol or policy(), guard)


# --- eligible shapes -----------------------------------------------------------------------


@pytest.mark.parametrize(
    "messages",
    [(USER,), (SYSTEM, USER)],
    ids=["user-only", "system-then-user"],
)
def test_single_turn_request_is_eligible(messages: tuple[tuple[str, str], ...]) -> None:
    assert check(request(*messages)) == ELIGIBLE


def test_eligible_result_unpacks_as_a_pair() -> None:
    eligible, reason = check()

    assert eligible is True
    assert reason is None


@pytest.mark.parametrize("temperature", [0.0, 0.3])
def test_temperature_at_or_below_the_tenant_limit_is_eligible(temperature: float) -> None:
    assert check(request(temperature=temperature)) == ELIGIBLE


def test_refresh_mode_is_eligible_so_the_answer_is_rewritten() -> None:
    assert check(request(cache="refresh")) == ELIGIBLE


def test_supported_parameters_and_delivery_options_stay_eligible() -> None:
    req = request(
        top_p=0.9,
        max_tokens=64,
        stop=["\n"],
        seed=7,
        response_format={"type": "json_object"},
        stream=True,
        stream_options={"include_usage": True},
    )

    assert check(req) == ELIGIBLE


@pytest.mark.parametrize("extra", [{"user": "end-user-42"}, {"n": 1}])
def test_fields_that_cannot_change_the_answer_stay_eligible(extra: dict[str, Any]) -> None:
    assert check(request(**extra)) == ELIGIBLE


def test_pii_mode_off_has_no_scan_so_a_clean_result_is_eligible() -> None:
    assert check(pol=policy(pii_mode="off")) == ELIGIBLE


# --- one rule each -------------------------------------------------------------------------


def test_cache_disabled_for_tenant_is_ineligible() -> None:
    assert check(pol=policy(cache_enabled=False)) == Eligibility(
        False, IneligibleReason.CACHE_DISABLED
    )


def test_bypass_mode_is_ineligible_with_its_own_reason() -> None:
    assert check(request(cache="bypass")) == Eligibility(False, IneligibleReason.BYPASS)


@pytest.mark.parametrize(
    "messages",
    [
        (USER, ASSISTANT, USER),
        (SYSTEM, USER, ASSISTANT, USER),
        (USER, USER),
        (SYSTEM, SYSTEM, USER),
        (SYSTEM,),
        (ASSISTANT,),
        (USER, ASSISTANT),
        (ASSISTANT, USER),
    ],
    ids=[
        "history",
        "system-and-history",
        "two-user",
        "two-system",
        "system-only",
        "assistant-only",
        "trailing-assistant",
        "assistant-prefix",
    ],
)
def test_anything_but_one_user_and_an_optional_system_is_multi_turn(
    messages: tuple[tuple[str, str], ...],
) -> None:
    assert check(request(*messages)) == Eligibility(False, IneligibleReason.MULTI_TURN)


def test_unset_temperature_is_ineligible_because_upstream_samples_by_default() -> None:
    req = ChatCompletionRequest.model_validate(
        {"model": "default", "messages": [dict(role="user", content="hi")]}
    )

    assert check(req) == Eligibility(False, IneligibleReason.TEMPERATURE)


@pytest.mark.parametrize("temperature", [0.31, 0.7, 2.0])
def test_temperature_above_the_tenant_limit_is_ineligible(temperature: float) -> None:
    assert check(request(temperature=temperature)) == Eligibility(
        False, IneligibleReason.TEMPERATURE
    )


def test_temperature_limit_comes_from_the_tenant_policy() -> None:
    req = request(temperature=0.7)

    assert check(req, policy(max_cache_temperature=1.0)) == ELIGIBLE
    assert check(req, policy(max_cache_temperature=0.0)) == Eligibility(
        False, IneligibleReason.TEMPERATURE
    )


@pytest.mark.parametrize(
    "extra",
    [
        {"frequency_penalty": 0.5},
        {"presence_penalty": 0.5},
        {"logit_bias": {"50256": -100}},
        {"max_completion_tokens": 16},
        {"reasoning_effort": "high"},
        {"some_future_field": True},
    ],
)
def test_unknown_or_answer_changing_fields_are_ineligible(extra: dict[str, Any]) -> None:
    assert check(request(**extra)) == Eligibility(False, IneligibleReason.UNSUPPORTED_PARAM)


def test_extra_fields_on_a_message_are_ineligible() -> None:
    req = request(SYSTEM, USER, extra_message_fields={"name": "alice"})

    assert check(req) == Eligibility(False, IneligibleReason.UNSUPPORTED_PARAM)


@pytest.mark.parametrize("action", [GuardAction.FLAG, GuardAction.REDACT])
def test_pii_found_is_ineligible_whatever_the_mode_did(action: GuardAction) -> None:
    guard = flagged((GuardCategory.PII, action))

    assert check(guard=guard) == Eligibility(False, IneligibleReason.PII)


def test_guard_timeout_is_ineligible() -> None:
    guard = flagged((GuardCategory.TIMEOUT, GuardAction.FLAG))

    assert check(guard=guard) == Eligibility(False, IneligibleReason.GUARD_TIMEOUT)


@pytest.mark.parametrize(
    "category",
    [GuardCategory.PROMPT_INJECTION, GuardCategory.BANNED_PATTERN, GuardCategory.LENGTH],
)
def test_any_other_guard_flag_is_ineligible(category: GuardCategory) -> None:
    guard = flagged((category, GuardAction.FLAG))

    assert check(guard=guard) == Eligibility(False, IneligibleReason.GUARD_FLAG)


# --- precedence and contract ---------------------------------------------------------------


def test_bypass_wins_over_every_other_reason() -> None:
    req = request(USER, ASSISTANT, USER, cache="bypass", temperature=1.0, frequency_penalty=1)
    guard = flagged((GuardCategory.PII, GuardAction.REDACT))

    assert check(req, policy(cache_enabled=False), guard) == Eligibility(
        False, IneligibleReason.BYPASS
    )


def test_pii_is_reported_before_a_timeout_or_injection_flag() -> None:
    guard = flagged(
        (GuardCategory.TIMEOUT, GuardAction.FLAG),
        (GuardCategory.PROMPT_INJECTION, GuardAction.FLAG),
        (GuardCategory.PII, GuardAction.REDACT),
    )

    assert check(guard=guard).reason is IneligibleReason.PII


def test_reasons_are_fixed_snake_case_labels() -> None:
    assert {r.value for r in IneligibleReason} == {
        "bypass",
        "cache_disabled",
        "multi_turn",
        "unsupported_param",
        "temperature",
        "pii",
        "guard_timeout",
        "guard_flag",
    }


def test_inputs_are_not_changed() -> None:
    req = request(SYSTEM, USER, user="u1")
    before = req.model_dump()

    check(req)

    assert req.model_dump() == before


def test_eligibility_rejects_inconsistent_pairs() -> None:
    with pytest.raises(ValueError, match="reason"):
        Eligibility(True, IneligibleReason.PII)
    with pytest.raises(ValueError, match="reason"):
        Eligibility(False, None)
