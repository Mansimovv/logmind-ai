"""Errors raised by Grafana/Loki clients. Messages are sanitised and safe to show users and the
AI agent; they never include credentials or raw response bodies beyond a short excerpt."""

from __future__ import annotations


class IntegrationError(Exception):
    retryable = False

    def __init__(self, message: str, *, status_code: int | None = None) -> None:
        super().__init__(message)
        self.message = message
        self.status_code = status_code


class UpstreamAuthError(IntegrationError):
    """401/403: credentials are wrong or lack permission."""


class UpstreamNotFoundError(IntegrationError):
    pass


class UpstreamBadRequestError(IntegrationError):
    """400/422: the upstream rejected the request (e.g. a LogQL parse error)."""


class UpstreamRateLimitedError(IntegrationError):
    retryable = True


class UpstreamUnavailableError(IntegrationError):
    """Timeouts, connection failures, 5xx."""

    retryable = True


class UpstreamResponseError(IntegrationError):
    """The upstream answered with something we cannot interpret."""


class UnsafeDestinationError(IntegrationError):
    """Outbound policy (SSRF protection) blocked the request."""
