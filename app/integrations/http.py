"""Outbound HTTP for integrations: SSRF-guarded transport, bounded reads, retries, error mapping."""

from __future__ import annotations

import asyncio
import ipaddress
import json
import socket
from collections.abc import Awaitable, Callable, Mapping
from typing import Any

import httpx2

from app.core.redaction import default_redactor
from app.integrations.errors import (
    IntegrationError,
    UnsafeDestinationError,
    UpstreamAuthError,
    UpstreamBadRequestError,
    UpstreamNotFoundError,
    UpstreamRateLimitedError,
    UpstreamResponseError,
    UpstreamUnavailableError,
)
from app.integrations.url_safety import OutboundPolicy, UnsafeURLError

Resolver = Callable[[str, int], Awaitable[list[str]]]

_ERROR_EXCERPT_CHARS = 300
_RETRY_BASE_DELAY_SECONDS = 0.5
USER_AGENT = "LogMind/0.1 (+read-only observability agent)"


async def system_resolver(host: str, port: int) -> list[str]:
    loop = asyncio.get_running_loop()
    infos = await loop.getaddrinfo(host, port, type=socket.SOCK_STREAM)
    return list(dict.fromkeys(str(info[4][0]) for info in infos))


class GuardedTransport(httpx2.AsyncBaseTransport):
    """Resolves the target host, rejects any address outbound policy forbids, then pins the
    connection to the vetted address while keeping the original Host header and TLS SNI, so
    certificate verification still applies to the real hostname."""

    def __init__(
        self,
        inner: httpx2.AsyncBaseTransport,
        policy: OutboundPolicy,
        resolver: Resolver = system_resolver,
    ) -> None:
        self._inner = inner
        self._policy = policy
        self._resolver = resolver

    async def handle_async_request(self, request: httpx2.Request) -> httpx2.Response:
        url = request.url
        if url.scheme not in ("http", "https") or (
            url.scheme == "http" and not self._policy.allow_http
        ):
            raise UnsafeDestinationError(f"scheme '{url.scheme}' is not allowed")
        host = url.host
        try:
            literal = ipaddress.ip_address(host)
        except ValueError:
            literal = None
        try:
            if literal is not None:
                self._policy.check_ip(literal)
                return await self._inner.handle_async_request(request)
            port = url.port or (443 if url.scheme == "https" else 80)
            try:
                addresses = await self._resolver(host, port)
            except OSError as exc:
                raise httpx2.ConnectError(
                    f"could not resolve host {host}", request=request
                ) from exc
            if not addresses:
                raise httpx2.ConnectError(f"host {host} has no addresses", request=request)
            for address in addresses:
                self._policy.check_ip(address)
        except UnsafeURLError as exc:
            raise UnsafeDestinationError(str(exc)) from exc

        request.url = url.copy_with(host=addresses[0])
        if url.scheme == "https":
            request.extensions = {**request.extensions, "sni_hostname": host}
        return await self._inner.handle_async_request(request)

    async def aclose(self) -> None:
        await self._inner.aclose()


def build_http_client(
    *,
    base_url: str,
    policy: OutboundPolicy,
    timeout: float,
    verify_tls: bool = True,
    headers: Mapping[str, str] | None = None,
    transport: httpx2.AsyncBaseTransport | None = None,
    resolver: Resolver | None = None,
) -> httpx2.AsyncClient:
    inner = transport or httpx2.AsyncHTTPTransport(verify=verify_tls, retries=0)
    return httpx2.AsyncClient(
        base_url=base_url,
        headers={"User-Agent": USER_AGENT, "Accept": "application/json", **(headers or {})},
        transport=GuardedTransport(inner, policy, resolver or system_resolver),
        timeout=httpx2.Timeout(timeout, connect=min(10.0, timeout)),
        follow_redirects=False,  # a redirect could otherwise bounce us to an internal address
        trust_env=False,
    )


def _excerpt(body: bytes) -> str:
    text = body.decode("utf-8", errors="replace").strip()
    try:
        parsed = json.loads(text)
        if isinstance(parsed, dict):
            text = str(parsed.get("message") or parsed.get("error") or text)
    except ValueError:
        pass
    text = default_redactor.redact(" ".join(text.split()))
    return text[:_ERROR_EXCERPT_CHARS]


def map_status_error(service: str, status: int, body: bytes) -> IntegrationError:
    detail = _excerpt(body)
    if status == 401:
        return UpstreamAuthError(f"{service} rejected the credentials (401)", status_code=status)
    if status == 403:
        return UpstreamAuthError(
            f"{service} denied access (403): the credentials lack the required permission",
            status_code=status,
        )
    if status == 404:
        return UpstreamNotFoundError(f"{service} endpoint not found (404)", status_code=status)
    if status in (400, 422):
        return UpstreamBadRequestError(
            f"{service} rejected the request: {detail}" if detail else f"{service} bad request",
            status_code=status,
        )
    if status == 429:
        return UpstreamRateLimitedError(f"{service} is rate limiting requests", status_code=status)
    if status >= 500:
        return UpstreamUnavailableError(
            f"{service} returned a server error ({status})", status_code=status
        )
    return UpstreamResponseError(
        f"{service} returned unexpected status {status}", status_code=status
    )


async def _read_limited(response: httpx2.Response, max_bytes: int, service: str) -> bytes:
    declared = response.headers.get("content-length")
    if declared and declared.isdigit() and int(declared) > max_bytes:
        raise UpstreamResponseError(f"{service} response exceeds {max_bytes} bytes")
    chunks: list[bytes] = []
    size = 0
    async for chunk in response.aiter_bytes():
        size += len(chunk)
        if size > max_bytes:
            raise UpstreamResponseError(f"{service} response exceeds {max_bytes} bytes")
        chunks.append(chunk)
    return b"".join(chunks)


async def request_json(
    client: httpx2.AsyncClient,
    method: str,
    url: str,
    *,
    service: str,
    max_bytes: int,
    params: Mapping[str, Any] | list[tuple[str, Any]] | None = None,
    headers: Mapping[str, str] | None = None,
    retries: int = 2,
) -> Any:
    """Perform a request and decode its JSON body. Idempotent GETs are retried on transient
    failures with exponential backoff; everything else fails fast."""
    attempts = retries + 1 if method.upper() == "GET" else 1
    for attempt in range(attempts):
        error: IntegrationError
        try:
            async with client.stream(method, url, params=params, headers=headers) as response:
                body = await _read_limited(response, max_bytes, service)
                status = response.status_code
        except httpx2.TimeoutException:
            error = UpstreamUnavailableError(f"{service} request timed out")
        except httpx2.TransportError as exc:
            error = UpstreamUnavailableError(
                f"could not connect to {service}: {type(exc).__name__}"
            )
        else:
            if status < 400:
                try:
                    return json.loads(body) if body else None
                except ValueError as exc:
                    raise UpstreamResponseError(f"{service} returned invalid JSON") from exc
            error = map_status_error(service, status, body)
        if not error.retryable or attempt == attempts - 1:
            raise error
        await asyncio.sleep(_RETRY_BASE_DELAY_SECONDS * 2**attempt)
    raise AssertionError("unreachable")  # pragma: no cover
