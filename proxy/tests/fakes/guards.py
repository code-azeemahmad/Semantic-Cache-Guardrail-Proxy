"""A real guard runner for apps built without a lifespan (httpx.ASGITransport skips it)."""

from gateway.config import Settings
from gateway.guardrails.pii import shared_pii_detector
from gateway.guardrails.runner import GuardRunner


def make_guards(timeout_s: float = 0.3) -> GuardRunner:
    model = Settings.model_fields["spacy_model"].default
    return GuardRunner(shared_pii_detector(model), timeout_s=timeout_s)
