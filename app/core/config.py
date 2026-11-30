"""Application configuration, loaded exclusively from environment variables (and `.env` in dev).

Every variable is documented in `.env.example` and `docs/ARCHITECTURE.md`.
"""

from __future__ import annotations

import json
from decimal import Decimal
from enum import StrEnum
from functools import lru_cache
from typing import Annotated, Any

from pydantic import BaseModel, Field, SecretStr, field_validator, model_validator
from pydantic_settings import BaseSettings, NoDecode, SettingsConfigDict


class Environment(StrEnum):
    DEVELOPMENT = "development"
    TEST = "test"
    PRODUCTION = "production"


class AIProviderName(StrEnum):
    ANTHROPIC = "anthropic"
    OPENAI = "openai"
    CLAUDE_CODE = "claude_code"  # Claude subscription via the Claude Agent SDK


DEFAULT_MODELS: dict[AIProviderName, str] = {
    AIProviderName.ANTHROPIC: "claude-opus-5-5",
    AIProviderName.OPENAI: "gpt-5",
    AIProviderName.CLAUDE_CODE: "claude-sonnet-5-5",
}


class ModelPrice(BaseModel):
    """USD per one million tokens."""

    input: Decimal
    output: Decimal
    cache_read: Decimal | None = None
    cache_write: Decimal | None = None


def _split_csv(value: Any) -> Any:
    if isinstance(value, str):
        return [item.strip() for item in value.split(",") if item.strip()]
    return value


class Settings(BaseSettings):
    model_config = SettingsConfigDict(
        env_file=".env",
        env_file_encoding="utf-8",
        extra="ignore",
        case_sensitive=False,
    )

    # --- application -------------------------------------------------------------------------
    app_env: Environment = Environment.DEVELOPMENT
    log_level: str = "INFO"
    log_json: bool = True
    api_docs_enabled: bool = True
    api_cors_origins: Annotated[list[str], NoDecode] = Field(default_factory=list)

    # --- storage -----------------------------------------------------------------------------
    database_url: str = "postgresql+asyncpg://logmind:logmind@localhost:5432/logmind"
    database_pool_size: int = Field(default=10, ge=1)
    database_max_overflow: int = Field(default=10, ge=0)
    database_echo: bool = False
    redis_url: str = "redis://localhost:6379/0"

    # --- secrets -----------------------------------------------------------------------------
    # Comma separated "key_id:base64url(32 bytes)" entries. The first entry encrypts new data;
    # the others remain valid for decryption, which is how key rotation works.
    credentials_encryption_keys: SecretStr
    jwt_secret_key: SecretStr
    jwt_access_token_ttl_minutes: int = Field(default=60, ge=5, le=24 * 60)

    # --- telegram ----------------------------------------------------------------------------
    telegram_bot_token: SecretStr | None = None
    telegram_link_code_ttl_seconds: int = Field(default=900, ge=60, le=86400)
    # IANA zone used to read times the user mentions in chat ("since 14:00") and to show times.
    chat_timezone: str = "UTC"

    # --- AI ----------------------------------------------------------------------------------
    ai_provider: AIProviderName = AIProviderName.ANTHROPIC
    ai_model: str | None = None
    ai_reasoning_effort: str | None = None
    ai_max_output_tokens: int = Field(default=16000, ge=1024, le=128000)
    ai_request_timeout_seconds: float = Field(default=300.0, gt=0)
    ai_max_retries: int = Field(default=2, ge=0, le=10)
    ai_pricing_overrides: Annotated[dict[str, ModelPrice], NoDecode] = Field(default_factory=dict)
    anthropic_api_key: SecretStr | None = None
    anthropic_refusal_fallback: bool = True
    openai_api_key: SecretStr | None = None
    openai_base_url: str | None = None
    # From `claude setup-token`; usage counts against that Claude subscription.
    claude_code_oauth_token: SecretStr | None = None

    # --- investigation budgets ---------------------------------------------------------------
    investigation_max_tool_calls: int = Field(default=25, ge=1, le=200)
    investigation_max_llm_turns: int = Field(default=20, ge=2, le=200)
    investigation_max_duration_seconds: int = Field(default=300, ge=30, le=3600)
    investigation_max_total_tokens: int = Field(default=600_000, ge=10_000)
    investigation_max_context_tokens: int = Field(default=150_000, ge=10_000)
    investigation_tool_result_max_chars: int = Field(default=12_000, ge=1_000, le=100_000)
    investigation_max_concurrent_per_org: int = Field(default=3, ge=1)
    investigation_default_lookback_minutes: int = Field(default=60, ge=5)
    worker_max_jobs: int = Field(default=4, ge=1)

    # --- Loki query guard rails --------------------------------------------------------------
    loki_max_query_range_hours: int = Field(default=24, ge=1, le=24 * 31)
    loki_max_lookback_days: int = Field(default=30, ge=1, le=3650)
    loki_max_entries_limit: int = Field(default=1000, ge=10, le=5000)
    loki_default_entries_limit: int = Field(default=200, ge=1)
    loki_max_query_length: int = Field(default=2000, ge=100, le=20_000)
    loki_max_series: int = Field(default=50, ge=1, le=1000)

    # --- outbound HTTP (Grafana / Loki) ------------------------------------------------------
    http_timeout_seconds: float = Field(default=30.0, gt=0)
    http_max_response_bytes: int = Field(default=20 * 1024 * 1024, ge=1024)
    outbound_allow_http: bool = False
    outbound_allow_private_networks: bool = False
    outbound_allowed_cidrs: Annotated[list[str], NoDecode] = Field(default_factory=list)

    # --- abuse protection --------------------------------------------------------------------
    rate_limit_api_per_minute: int = Field(default=120, ge=1)
    rate_limit_login_per_minute: int = Field(default=10, ge=1)
    rate_limit_telegram_per_minute: int = Field(default=20, ge=1)
    rate_limit_investigations_per_hour: int = Field(default=30, ge=1)

    # --- privacy -----------------------------------------------------------------------------
    redact_emails: bool = True

    @field_validator("api_cors_origins", "outbound_allowed_cidrs", mode="before")
    @classmethod
    def _parse_csv(cls, value: Any) -> Any:
        return _split_csv(value)

    @field_validator("ai_pricing_overrides", mode="before")
    @classmethod
    def _parse_pricing(cls, value: Any) -> Any:
        if isinstance(value, str):
            return json.loads(value) if value.strip() else {}
        return value

    @field_validator(
        "ai_model",
        "ai_reasoning_effort",
        "openai_base_url",
        "anthropic_api_key",
        "openai_api_key",
        "claude_code_oauth_token",
        "telegram_bot_token",
        mode="before",
    )
    @classmethod
    def _blank_is_none(cls, value: Any) -> Any:
        if isinstance(value, str) and not value.strip():
            return None
        return value

    @model_validator(mode="after")
    def _check_production_safety(self) -> Settings:
        if self.is_production and len(self.jwt_secret_key.get_secret_value()) < 32:
            raise ValueError("JWT_SECRET_KEY must be at least 32 characters in production")
        return self

    @property
    def resolved_ai_model(self) -> str:
        return self.ai_model or DEFAULT_MODELS[self.ai_provider]

    @property
    def is_production(self) -> bool:
        return self.app_env is Environment.PRODUCTION


@lru_cache(maxsize=1)
def get_settings() -> Settings:
    return Settings()  # required values come from the environment
