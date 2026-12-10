from typing import Any

import pytest

from gateway.api.errors import ModelNotAllowedError
from gateway.config import Settings
from gateway.providers.models import DEFAULT_ALIAS, ModelRoute, listed_models, resolve_model


def settings(**overrides: Any) -> Settings:
    base = {"primary_model": "primary-x", "fallback_model": "fallback-y"}
    base.update(overrides)
    return Settings(_env_file=None, **base)  # type: ignore[call-arg]


def test_default_alias_routes_to_primary_with_fallback() -> None:
    route = resolve_model(DEFAULT_ALIAS, settings())

    assert route == ModelRoute(requested="default", primary="primary-x", fallback="fallback-y")


def test_primary_by_real_name_is_allowed_without_fallback() -> None:
    route = resolve_model("primary-x", settings())

    assert route == ModelRoute(requested="primary-x", primary="primary-x", fallback=None)


@pytest.mark.parametrize(
    "name", ["fallback-y", "nomic-embed-text", "gpt-4o", "DEFAULT", " default"]
)
def test_fallback_embeddings_and_unknown_names_are_rejected(name: str) -> None:
    with pytest.raises(ModelNotAllowedError):
        resolve_model(name, settings())


def test_rejection_message_does_not_echo_the_requested_name() -> None:
    probe = "my-secret-model-name-555"

    with pytest.raises(ModelNotAllowedError) as caught:
        resolve_model(probe, settings())

    assert probe not in caught.value.message


def test_listed_models_are_the_alias_and_the_primary_only() -> None:
    assert listed_models(settings()) == ("default", "primary-x")
