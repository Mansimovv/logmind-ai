import logging

import pytest

from app.core.redaction import REDACTED, RedactingFilter, Redactor

redactor = Redactor()


@pytest.mark.parametrize(
    ("line", "secret"),
    [
        ("Authorization: Bearer abcdefghijklmnop123", "abcdefghijklmnop123"),
        ('{"authorization": "Basic dXNlcjpwYXNz"}', "dXNlcjpwYXNz"),
        ("token=eyJhbGciOiJIUzI1NiJ9.eyJzdWIiOiIxMjMifQ.c2lnbmF0dXJlMTIz", "eyJzdWIiOiIxMjMifQ"),
        ("login failed password=hunter2 user=bob", "hunter2"),
        ('{"api_key": "abc123xyz789"}', "abc123xyz789"),
        ("connecting to postgres://app:s3cr3t@db:5432/app", "s3cr3t"),
        ("using key glsa_AbCdEfGhIjKlMnOpQrStUvWxYz012345_abcdef12", "glsa_AbCdEf"),
        ("aws key AKIAIOSFODNN7EXAMPLE leaked", "AKIAIOSFODNN7EXAMPLE"),
        ("client_secret: 'q8w7e6r5t4'", "q8w7e6r5t4"),
        ("GET /cb?code=1&access_token=zzz111yyy222 HTTP/1.1", "zzz111yyy222"),
        ("-----BEGIN RSA PRIVATE KEY-----\nMIIEow\n-----END RSA PRIVATE KEY-----", "MIIEow"),
    ],
)
def test_secrets_are_removed(line: str, secret: str) -> None:
    redacted = redactor.redact(line)

    assert secret not in redacted
    assert "REDACTED" in redacted


def test_non_sensitive_content_is_preserved() -> None:
    line = 'level=error msg="db timeout after 30s" service=auth-api request_id=7f3a9c'

    assert redactor.redact(line) == line


def test_luhn_valid_card_numbers_are_masked_but_other_numbers_are_not() -> None:
    assert redactor.redact("card 4111 1111 1111 1111 charged") == "card [REDACTED CARD] charged"
    assert redactor.redact("ts=1700000000000000000") == "ts=1700000000000000000"


def test_emails_are_masked_when_enabled() -> None:
    assert Redactor(redact_emails=True).redact("user alice@example.com") == "user a***@example.com"
    assert (
        Redactor(redact_emails=False).redact("user alice@example.com") == "user alice@example.com"
    )


def test_known_literals_are_scrubbed_even_without_a_pattern() -> None:
    custom = Redactor().with_literals("plainvalue-42")

    assert custom.redact("upstream said plainvalue-42") == f"upstream said {REDACTED}"


def test_redact_mapping_hides_sensitive_keys_recursively() -> None:
    result = redactor.redact_mapping(
        {"name": "grafana", "token": "abc", "nested": {"password": "p", "url": "https://x"}}
    )

    assert result == {
        "name": "grafana",
        "token": REDACTED,
        "nested": {"password": REDACTED, "url": "https://x"},
    }


def test_logging_filter_scrubs_interpolated_arguments() -> None:
    record = logging.LogRecord(
        "t",
        logging.INFO,
        __file__,
        1,
        "calling with %s",
        ("Authorization: Bearer abcdefgh123456",),
        None,
    )

    RedactingFilter().filter(record)

    assert "abcdefgh123456" not in record.getMessage()
