import pytest
from pydantic import ValidationError

from gateway.config import Settings, get_settings


@pytest.fixture(autouse=True)
def clean_env(monkeypatch: pytest.MonkeyPatch) -> None:
    for name in Settings.model_fields:
        monkeypatch.delenv(name.upper(), raising=False)
    get_settings.cache_clear()


def make() -> Settings:
    return Settings(_env_file=None)  # type: ignore[call-arg]


def test_defaults_match_design_tunables() -> None:
    settings = make()

    assert settings.max_inflight == 1
    assert settings.max_queue == 2  # ADR-020
    assert settings.queue_timeout_s == 6  # ADR-020
    assert settings.ttft_timeout_s == 20
    assert settings.total_timeout_s == 120
    assert settings.l2_timeout_ms == 250
    assert settings.guard_timeout_ms == 300
    assert settings.log_prompts is False
    assert settings.spacy_model == "en_core_web_md"
    assert settings.pii_queue_max == 24


@pytest.mark.parametrize("value", [0, 1])
def test_pii_queue_needs_room_for_two_tenants(value: int) -> None:
    # A share is half the queue (ADR-013): with 1 slot, one tenant would hold all of it.
    with pytest.raises(ValueError):
        Settings(_env_file=None, pii_queue_max=value)  # type: ignore[call-arg]


def test_model_names_default_to_tech_stack_assignments() -> None:
    settings = make()

    assert settings.primary_model == "gemma2:2b"
    assert settings.fallback_model == "qwen2.5:0.5b"
    assert settings.embed_model == "nomic-embed-text"
    assert settings.verifier_model == "qwen2.5:0.5b"
    assert settings.embed_dim == 768  # nomic-embed-text


def test_env_var_overrides_default(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("PRIMARY_MODEL", "other-model")
    monkeypatch.setenv("MAX_QUEUE", "4")

    settings = make()

    assert settings.primary_model == "other-model"
    assert settings.max_queue == 4


def test_secrets_are_masked_in_repr(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("ADMIN_TOKEN", "super-secret-token-0123456789abcdef")
    monkeypatch.setenv("API_KEY_PEPPER", "super-secret-pepper-0123456789abcdef")
    monkeypatch.setenv("DATABASE_URL", "postgresql://u:hunter2@db/x")

    settings = make()

    text = repr(settings) + str(settings)
    assert "super-secret-token-0123456789abcdef" not in text
    assert "super-secret-pepper" not in text
    assert "hunter2" not in text
    assert settings.admin_token is not None
    assert settings.admin_token.get_secret_value() == "super-secret-token-0123456789abcdef"


def test_secrets_default_to_none_until_their_phase() -> None:
    settings = make()

    assert settings.admin_token is None
    assert settings.api_key_pepper is None


def test_short_pepper_is_rejected_without_echoing_it(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("API_KEY_PEPPER", "tooshort-pepper")

    with pytest.raises(ValidationError) as excinfo:
        make()

    assert "at least 32 characters" in str(excinfo.value)
    assert "tooshort-pepper" not in str(excinfo.value)


def test_short_admin_token_is_rejected_without_echoing_it(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("ADMIN_TOKEN", "tooshort-admin")

    with pytest.raises(ValidationError) as excinfo:
        make()

    assert "at least 32 characters" in str(excinfo.value)
    assert "tooshort-admin" not in str(excinfo.value)


def test_short_metrics_token_is_rejected_without_echoing_it(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("METRICS_TOKEN", "tooshort-metrics")

    with pytest.raises(ValidationError) as excinfo:
        make()

    assert "at least 32 characters" in str(excinfo.value)
    assert "tooshort-metrics" not in str(excinfo.value)


def test_metrics_token_must_differ_from_the_admin_token(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    shared = "same-token-for-both-0123456789abcdef"
    monkeypatch.setenv("ADMIN_TOKEN", shared)
    monkeypatch.setenv("METRICS_TOKEN", shared)

    with pytest.raises(ValidationError) as excinfo:
        make()

    assert "METRICS_TOKEN must differ from ADMIN_TOKEN" in str(excinfo.value)
    assert shared not in str(excinfo.value)


def test_prod_forces_prompt_logging_off(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("ENV", "prod")
    monkeypatch.setenv("LOG_PROMPTS", "true")

    assert make().log_prompts is False


def test_dev_allows_prompt_logging(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("ENV", "dev")
    monkeypatch.setenv("LOG_PROMPTS", "true")

    assert make().log_prompts is True


@pytest.mark.parametrize(
    "name", ["MAX_INFLIGHT", "MAX_QUEUE", "TTFT_TIMEOUT_S", "L2_TIMEOUT_MS", "EMBED_DIM"]
)
def test_non_positive_limits_are_rejected(monkeypatch: pytest.MonkeyPatch, name: str) -> None:
    monkeypatch.setenv(name, "0")

    with pytest.raises(ValidationError):
        make()


def test_unknown_env_value_is_rejected(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("ENV", "staging")

    with pytest.raises(ValidationError):
        make()


def test_get_settings_is_cached() -> None:
    assert get_settings() is get_settings()


def test_blank_values_from_copied_env_example_fall_back_to_defaults(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    for name in ("ENV", "MAX_INFLIGHT", "QUEUE_TIMEOUT_S", "LOG_PROMPTS", "PRIMARY_MODEL"):
        monkeypatch.setenv(name, "")

    settings = make()

    assert settings.env == "dev"
    assert settings.max_inflight == 1
    assert settings.queue_timeout_s == 6  # ADR-020
    assert settings.log_prompts is False
    assert settings.primary_model == "gemma2:2b"


def test_breaker_defaults_match_design_and_build_a_valid_config() -> None:
    from gateway.providers.breaker import BreakerConfig
    from gateway.providers.router import breaker_config

    assert breaker_config(make()) == BreakerConfig()


@pytest.mark.parametrize(
    "overrides",
    [
        {"breaker_min_calls": 21},  # more than the window holds
        {"breaker_max_cooldown_s": 10},  # below the base cooldown
        {"breaker_failure_ratio": 0},
        {"breaker_failure_ratio": 1.5},
        {"breaker_window": 0},
        {"breaker_probe_lease_s": 0},
    ],
)
def test_inconsistent_breaker_settings_fail_at_startup(overrides: dict[str, float]) -> None:
    with pytest.raises(ValueError):
        Settings(_env_file=None, **overrides)  # type: ignore[call-arg]
