from pathlib import Path

from app.core.config import Settings

ROOT = Path(__file__).resolve().parents[2]


def test_env_example_parses_once_required_secrets_are_filled(tmp_path: Path, monkeypatch) -> None:
    for name in (
        "CREDENTIALS_ENCRYPTION_KEYS",
        "JWT_SECRET_KEY",
        "DATABASE_URL",
        "APP_ENV",
        "LOG_JSON",
    ):
        monkeypatch.delenv(name, raising=False)
    text = (ROOT / ".env.example").read_text()
    text = text.replace(
        "CREDENTIALS_ENCRYPTION_KEYS=\n",
        "CREDENTIALS_ENCRYPTION_KEYS=k1:2lXgJ3wGmY0jA2pXzF3rM9sL0q8xR7tV6uW5yZ4aB3c=\n",
    )
    text = text.replace("JWT_SECRET_KEY=\n", f"JWT_SECRET_KEY={'x' * 40}\n")
    env_file = tmp_path / ".env"
    env_file.write_text(text)

    settings = Settings(_env_file=env_file)  # type: ignore[call-arg]

    assert settings.ai_pricing_overrides == {}
    assert settings.api_cors_origins == [] and settings.outbound_allowed_cidrs == []
    assert settings.ai_model is None and settings.resolved_ai_model == "claude-opus-5-5"
    # Empty secret lines mean "not configured", not an empty key.
    assert settings.telegram_bot_token is None
    assert settings.anthropic_api_key is None and settings.openai_api_key is None


def test_pricing_overrides_parse_from_json(monkeypatch) -> None:
    monkeypatch.setenv("AI_PRICING_OVERRIDES", '{"my-model": {"input": "1", "output": "2"}}')

    settings = Settings(_env_file=None)  # type: ignore[call-arg]

    assert str(settings.ai_pricing_overrides["my-model"].output) == "2"
