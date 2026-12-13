"""Gateway settings, loaded from the environment (and a git-ignored .env in dev).

This is the only module that names models. Variable names are documented in
docs/dev-environment.md section 7; defaults are the tunables in docs/design.md section 10.
"""

from functools import lru_cache
from typing import Literal, Self

from pydantic import Field, SecretStr, field_validator, model_validator
from pydantic_settings import BaseSettings, SettingsConfigDict

MIN_SECRET_LENGTH = (
    32  # API_KEY_PEPPER and ADMIN_TOKEN; shorter ones are guessable or weak HMAC keys
)
MIN_PEPPER_LENGTH = MIN_SECRET_LENGTH


class Settings(BaseSettings):
    # env_ignore_empty: a blank NAME= line (as in a copied .env.example) keeps the default.
    # hide_input_in_errors: a rejected value (e.g. a short pepper) is never echoed in errors.
    model_config = SettingsConfigDict(
        env_file=".env",
        env_file_encoding="utf-8",
        env_ignore_empty=True,
        extra="ignore",
        hide_input_in_errors=True,
    )

    env: Literal["dev", "prod"] = "dev"

    # Upstream models (docs/tech-stack.md section 1)
    ollama_base_url: str = "http://localhost:11434"
    primary_model: str = "gemma2:2b"
    fallback_model: str = "qwen2.5:0.5b"
    embed_model: str = "nomic-embed-text"
    embed_dim: int = Field(default=768, gt=0)  # EMBED_MODEL's output size; checked per call
    verifier_model: str = "qwen2.5:0.5b"
    # spaCy model for Presidio and the mismatch guard; installed as a dependency, never
    # downloaded at startup. md, not lg: lg needs ~800 MB more than the dev machine has.
    spacy_model: str = "en_core_web_md"

    # Stores
    redis_url: SecretStr = SecretStr("redis://localhost:6379/0")  # may hold a password
    qdrant_url: str = "http://localhost:6333"
    database_url: SecretStr | None = None

    # Secrets: optional until the phase that uses them makes them required
    admin_token: SecretStr | None = None
    metrics_token: SecretStr | None = None  # Prometheus scrape bearer; unset → /metrics is 401
    api_key_pepper: SecretStr | None = None
    grafana_admin_password: SecretStr | None = None
    tunnel_token: SecretStr | None = None

    # Admission and timeouts (docs/design.md section 10)
    max_inflight: int = Field(default=1, gt=0)  # matches OLLAMA_NUM_PARALLEL=1 (CPU)
    max_queue: int = Field(default=2, gt=0)  # ADR-020: wait + miss p95 within AT-6's 12 s
    queue_timeout_s: float = Field(default=6, gt=0)  # ADR-020
    ttft_timeout_s: float = Field(default=20, gt=0)
    total_timeout_s: float = Field(default=120, gt=0)
    l2_timeout_ms: int = Field(default=250, gt=0)
    guard_timeout_ms: int = Field(default=300, gt=0)
    # Circuit breaker, one per model (docs/design.md section 6)
    breaker_window: int = Field(default=20, gt=0)
    breaker_min_calls: int = Field(default=10, gt=0)
    breaker_failure_ratio: float = Field(default=0.5, gt=0, le=1)
    breaker_consecutive_timeouts: int = Field(default=3, gt=0)
    breaker_cooldown_s: float = Field(default=30, gt=0)
    breaker_max_cooldown_s: float = Field(default=300, gt=0)
    breaker_probe_lease_s: float = Field(default=150, gt=0)  # above TOTAL_TIMEOUT_S
    # PII scans in flight; more get 503 overloaded. >= 2: one tenant may hold half (ADR-013).
    pii_queue_max: int = Field(default=24, ge=2)

    # Logging
    log_level: Literal["DEBUG", "INFO", "WARNING", "ERROR", "CRITICAL"] = "INFO"
    log_prompts: bool = False

    @field_validator("log_level", mode="before")
    @classmethod
    def upper_log_level(cls, value: object) -> object:
        return value.upper() if isinstance(value, str) else value

    @field_validator("api_key_pepper", "admin_token", "metrics_token")
    @classmethod
    def secret_is_long_enough(cls, value: SecretStr | None) -> SecretStr | None:
        # Fixed message: never echo the value. Same minimum as gateway.auth.keys.
        if value is not None and len(value.get_secret_value()) < MIN_SECRET_LENGTH:
            raise ValueError(f"must be at least {MIN_SECRET_LENGTH} characters")
        return value

    @model_validator(mode="after")
    def metrics_token_is_not_the_admin_token(self) -> Self:
        # The metrics token sits in Prometheus' secret file; it must never grant admin rights.
        admin, metrics = self.admin_token, self.metrics_token
        if admin is not None and metrics is not None:
            if admin.get_secret_value() == metrics.get_secret_value():
                raise ValueError("METRICS_TOKEN must differ from ADMIN_TOKEN")
        return self

    @model_validator(mode="after")
    def breaker_thresholds_are_consistent(self) -> Self:
        if self.breaker_min_calls > self.breaker_window:
            raise ValueError("BREAKER_MIN_CALLS must not exceed BREAKER_WINDOW")
        if self.breaker_max_cooldown_s < self.breaker_cooldown_s:
            raise ValueError("BREAKER_MAX_COOLDOWN_S must not be below BREAKER_COOLDOWN_S")
        return self

    @model_validator(mode="after")
    def force_prompt_logging_off_in_prod(self) -> Self:
        if self.env == "prod":
            self.log_prompts = False  # in-place on purpose: validators must return self
        return self


@lru_cache
def get_settings() -> Settings:
    return Settings()
