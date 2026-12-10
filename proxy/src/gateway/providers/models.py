"""Model alias map and allow-list (docs/design.md section 6). Pure logic, no I/O.

`default` routes to PRIMARY_MODEL with FALLBACK_MODEL behind it. The primary may also be
named directly, which pins it (no fallback). The fallback, embedding and verifier models
can never be requested by clients.
"""

from dataclasses import dataclass

from gateway.api.errors import ModelNotAllowedError
from gateway.config import Settings

DEFAULT_ALIAS = "default"


@dataclass(frozen=True)
class ModelRoute:
    requested: str
    primary: str
    fallback: str | None


def listed_models(settings: Settings) -> tuple[str, ...]:
    """Names a client may send, in the order `/v1/models` shows them."""
    return (DEFAULT_ALIAS, settings.primary_model)


def resolve_model(requested: str, settings: Settings) -> ModelRoute:
    if requested == DEFAULT_ALIAS:
        return ModelRoute(requested, settings.primary_model, settings.fallback_model)
    if requested == settings.primary_model:
        return ModelRoute(requested, settings.primary_model, None)
    raise ModelNotAllowedError("model is not allowed; use 'default' or one listed by /v1/models")
