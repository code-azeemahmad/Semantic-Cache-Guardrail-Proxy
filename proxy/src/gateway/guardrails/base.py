"""Guard result type, action ordering and combining (docs/design.md section 2). Pure.

Every guard returns a `GuardResult`; the runner merges them with `combine`, where the
strongest action wins (`allow < flag < redact < block`). Results hold categories and
actions only, never the matched text; `redacted_messages` holds every message's content
(in request order) with placeholders, ready to send upstream instead of the originals.
"""

from collections.abc import Iterable, Mapping
from dataclasses import dataclass, field
from enum import IntEnum, StrEnum
from types import MappingProxyType
from typing import Final


class GuardAction(IntEnum):
    """Ordered so that `max()` picks the strongest action."""

    ALLOW = 0
    FLAG = 1
    REDACT = 2
    BLOCK = 3


class GuardCategory(StrEnum):
    """What a guard found. The first three may name a 403 (`api.errors.GuardrailCategory`);
    a `length` block becomes 400 `prompt_too_long`; `timeout` is a flag (non-cacheable)."""

    PII = "pii"
    PROMPT_INJECTION = "prompt_injection"
    BANNED_PATTERN = "banned_pattern"
    LENGTH = "length"
    TIMEOUT = "timeout"


@dataclass(frozen=True, slots=True)
class GuardResult:
    """One guard's (or the combined) verdict. `categories` maps each category to its action."""

    action: GuardAction
    categories: Mapping[GuardCategory, GuardAction]
    redacted_messages: tuple[str, ...] | None = field(repr=False)  # may hold PII Presidio missed

    def __post_init__(self) -> None:
        categories = MappingProxyType(dict(self.categories))
        object.__setattr__(self, "categories", categories)
        if self.action is GuardAction.ALLOW:
            if categories:
                raise ValueError("an allow result has no categories")
        else:
            if not categories:
                raise ValueError("a non-allow result names at least one category")
            if GuardAction.ALLOW in categories.values():
                raise ValueError("a category's action must be flag, redact or block")
            if max(categories.values()) is not self.action:
                raise ValueError("action must equal the strongest category action")
        if (self.redacted_messages is not None) != (self.action is GuardAction.REDACT):
            raise ValueError("redacted_messages is set exactly when the action is redact")


ALLOW: Final = GuardResult(GuardAction.ALLOW, {}, None)


def combine(results: Iterable[GuardResult]) -> GuardResult:
    """Merge guard results: strongest action wins, per category too. Inputs are not changed."""
    categories: dict[GuardCategory, GuardAction] = {}
    redactions: list[tuple[str, ...]] = []
    for result in results:
        for category, action in result.categories.items():
            categories[category] = max(action, categories.get(category, GuardAction.ALLOW))
        if result.redacted_messages is not None:
            redactions.append(result.redacted_messages)
    if len(redactions) > 1:
        raise ValueError("at most one guard may redact")
    action = max(categories.values(), default=GuardAction.ALLOW)
    if action is GuardAction.ALLOW:
        return ALLOW
    redacted = redactions[0] if action is GuardAction.REDACT else None
    return GuardResult(action, categories, redacted)
