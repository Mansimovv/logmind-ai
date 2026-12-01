"""Application configuration, loaded exclusively from environment variables (and `.env` in dev).

Every variable is documented in `.env.example` and `docs/ARCHITECTURE.md`.
"""

from __future__ import annotations

import hashlib
import hmac
import json
from decimal import Decimal
from enum import StrEnum
from functools import lru_cache
from typing import Annotated, Any
from urllib.parse import quote, unquote

from pydantic import BaseModel, Field, SecretStr, field_validator, model_validator
from pydantic_settings import BaseSettings, NoDecode, SettingsConfigDict
from sqlalchemy.engine import make_url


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


# On Vercel a function is killed at 300 s (Hobby); the agent may add a 90 s final-turn grace.
VERCEL_MAX_INVESTIGATION_SECONDS = 180
_MIN_CRON_SECRET = 16
# asyncpg dialect option; in a URL it also marks a transaction-mode pooler (see create_engine).
PGBOUNCER_MARKER = "prepared_statement_cache_size"


def normalize_database_url(value: str) -> str:
    """Managed PostgreSQL (Neon, Supabase, ...) hands out libpq URLs; rewrite them for asyncpg."""
    scheme, _, rest = value.partition("://")
    if scheme not in ("postgres", "postgresql"):
        return value
    # Dashboards paste the password unescaped; the last "@" is the one before the host.
    credentials, at, location = rest.rpartition("@")
    user, colon, password = credentials.partition(":")
    url = make_url(f"{scheme}://{user}{colon}{quote(unquote(password), safe='')}{at}{location}")
    query = {k: v for k, v in url.query.items() if k != "channel_binding"}
    if "sslmode" in query:
        query["ssl"] = query.pop("sslmode")
    if query.pop("pgbouncer", None) == "true":
        query[PGBOUNCER_MARKER] = "0"
    url = url.set(drivername="postgresql+asyncpg", query=query)
    return url.render_as_string(hide_password=False)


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

    # --- serverless (Vercel) -----------------------------------------------------------------
    # Vercel sets VERCEL=1 and VERCEL_PROJECT_PRODUCTION_URL itself. In this mode there is no
    # worker or polling bot: see docs/VERCEL.md.
    vercel: bool = False
    vercel_project_production_url: str | None = None
    # Overrides the URL this deployment is reached at (Telegram webhook, self-invocation).
    public_base_url: str | None = None
    # Authenticates Vercel Cron and the internal run endpoint; the webhook secret derives from it.
    cron_secret: SecretStr | None = None
    # The Upstash integration on Vercel exports the Redis URL under this name.
    kv_url: str | None = None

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

    @field_validator("database_url")
    @classmethod
    def _asyncpg_url(cls, value: str) -> str:
        return normalize_database_url(value)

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
        "public_base_url",
        "cron_secret",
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
        if self.kv_url and "redis_url" not in self.model_fields_set:
            self.redis_url = self.kv_url
        if self.vercel:
            secret = self.cron_secret.get_secret_value() if self.cron_secret else ""
            if len(secret) < _MIN_CRON_SECRET:
                raise ValueError("CRON_SECRET must be at least 16 characters on Vercel")
            if self.ai_provider is AIProviderName.CLAUDE_CODE:
                raise ValueError("AI_PROVIDER=claude_code is not available on Vercel")
            self.investigation_max_duration_seconds = min(
                self.investigation_max_duration_seconds, VERCEL_MAX_INVESTIGATION_SECONDS
            )
        return self

    @property
    def base_url(self) -> str:
        if self.public_base_url:
            return self.public_base_url.rstrip("/")
        if self.vercel_project_production_url:
            return f"https://{self.vercel_project_production_url}"
        raise RuntimeError("PUBLIC_BASE_URL is not set")

    @property
    def internal_secret(self) -> str:
        if self.cron_secret is None:
            raise RuntimeError("CRON_SECRET is not set")
        return self.cron_secret.get_secret_value()

    @property
    def telegram_webhook_secret(self) -> str:
        return hmac.new(
            self.internal_secret.encode(), b"telegram-webhook", hashlib.sha256
        ).hexdigest()

    @property
    def resolved_ai_model(self) -> str:
        return self.ai_model or DEFAULT_MODELS[self.ai_provider]

    @property
    def is_production(self) -> bool:
        return self.app_env is Environment.PRODUCTION


@lru_cache(maxsize=1)
def get_settings() -> Settings:
    return Settings()  # required values come from the environment
