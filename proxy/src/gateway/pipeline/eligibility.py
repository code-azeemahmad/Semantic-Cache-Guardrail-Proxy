"""Read-time cache eligibility (docs/design.md step 6, section 3). Pure: no I/O, no clock.

A request may use the cache only if every rule holds; otherwise the first failing rule names
the reason. When equivalence is uncertain, skip the cache: an unknown field, an unset
temperature or any guard flag makes the request ineligible. Write-time checks (complete,
non-empty, no refusal, no output PII) belong to the output checks, not here.

Policy values come only from the authenticated tenant's policy argument. Reasons are fixed
labels, safe for logs and metrics; nothing here reads or returns user text.
"""

from collections.abc import Iterator
from dataclasses import dataclass
from enum import StrEnum
from typing import Final

from gateway.api.schemas import ChatCompletionRequest, ChatMessage
from gateway.auth.tenant_state import TenantPolicy
from gateway.guardrails.base import GuardAction, GuardCategory, GuardResult

# Extra fields that cannot change the answer: `user` is end-user metadata; `n` is already
# validated to be 1 (api/schemas.py). Any other extra field might change it (ADR-014: the
# key covers only the six sampling parameters).
_HARMLESS_EXTRA_FIELDS: Final = frozenset({"user", "n"})


class IneligibleReason(StrEnum):
    """Why a request skips the cache, in the order the rules are checked."""

    BYPASS = "bypass"  # client asked; X-Cache: BYPASS rather than INELIGIBLE
    CACHE_DISABLED = "cache_disabled"
    MULTI_TURN = "multi_turn"  # ADR-004
    UNSUPPORTED_PARAM = "unsupported_param"
    TEMPERATURE = "temperature"
    PII = "pii"  # ADR-005
    GUARD_TIMEOUT = "guard_timeout"
    GUARD_FLAG = "guard_flag"


@dataclass(frozen=True, slots=True)
class Eligibility:
    """`(eligible, reason)`: reason is None exactly when eligible. Unpacks as a pair."""

    eligible: bool
    reason: IneligibleReason | None

    def __post_init__(self) -> None:
        if self.eligible != (self.reason is None):
            raise ValueError("an ineligible result has a reason and an eligible one has none")

    def __iter__(self) -> Iterator[object]:
        return iter((self.eligible, self.reason))


ELIGIBLE: Final = Eligibility(True, None)


def _ineligible(reason: IneligibleReason) -> Eligibility:
    return Eligibility(False, reason)


def _is_single_turn(messages: list[ChatMessage]) -> bool:
    """One user message plus at most one system message, nothing else (ADR-004)."""
    roles = [m.role for m in messages]
    return roles.count("user") == 1 and roles.count("system") <= 1 and "assistant" not in roles


def _has_unsupported_fields(request: ChatCompletionRequest) -> bool:
    extra = set(request.model_extra or {}) - _HARMLESS_EXTRA_FIELDS
    return bool(extra) or any(m.model_extra for m in request.messages)


def _temperature_allowed(request: ChatCompletionRequest, policy: TenantPolicy) -> bool:
    # Unset is not 0: the field is left out upstream and Ollama samples at its own default.
    return request.temperature is not None and request.temperature <= policy.max_cache_temperature


def _guard_reason(guard: GuardResult) -> IneligibleReason | None:
    if guard.action is GuardAction.ALLOW:
        return None
    if GuardCategory.PII in guard.categories:
        return IneligibleReason.PII
    if GuardCategory.TIMEOUT in guard.categories:
        return IneligibleReason.GUARD_TIMEOUT
    return IneligibleReason.GUARD_FLAG


def check_eligibility(
    request: ChatCompletionRequest, policy: TenantPolicy, guard: GuardResult
) -> Eligibility:
    """Decide whether `request` may read and write the cache. `guard` is the combined input
    guardrail result for this request; a block never reaches here. Inputs are not changed."""
    if request.cache == "bypass":
        return _ineligible(IneligibleReason.BYPASS)
    if not policy.cache_enabled:
        return _ineligible(IneligibleReason.CACHE_DISABLED)
    if not _is_single_turn(request.messages):
        return _ineligible(IneligibleReason.MULTI_TURN)
    if _has_unsupported_fields(request):
        return _ineligible(IneligibleReason.UNSUPPORTED_PARAM)
    if not _temperature_allowed(request, policy):
        return _ineligible(IneligibleReason.TEMPERATURE)
    guard_reason = _guard_reason(guard)
    if guard_reason is not None:
        return _ineligible(guard_reason)
    return ELIGIBLE
