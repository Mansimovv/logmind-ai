import ipaddress

import httpx2
import pytest

from app.integrations.errors import UnsafeDestinationError
from app.integrations.http import build_http_client
from app.integrations.url_safety import OutboundPolicy, UnsafeURLError, validate_base_url

strict = OutboundPolicy()


@pytest.mark.parametrize(
    "url",
    [
        "https://10.0.0.5",
        "https://127.0.0.1:3000",
        "https://169.254.169.254/latest/meta-data",
        "https://[::1]",
        "https://192.168.1.10",
        "https://100.64.0.1",
    ],
)
def test_private_and_reserved_literals_are_rejected(url: str) -> None:
    with pytest.raises(UnsafeURLError):
        validate_base_url(url, strict)


@pytest.mark.parametrize(
    ("url", "reason"),
    [
        ("ftp://grafana.example.com", "scheme"),
        ("http://grafana.example.com", "plain http"),
        ("https://admin:pw@grafana.example.com", "credentials"),
        ("https://grafana.example.com/?x=1", "query"),
        ("https:///nohost", "host"),
    ],
)
def test_malformed_or_unsafe_urls_are_rejected(url: str, reason: str) -> None:
    with pytest.raises(UnsafeURLError, match=reason):
        validate_base_url(url, strict)


def test_valid_url_is_normalised() -> None:
    assert validate_base_url("HTTPS://Grafana.Example.com/grafana/", strict) == (
        "https://grafana.example.com/grafana"
    )


def test_metadata_address_is_blocked_even_when_private_networks_are_allowed() -> None:
    permissive = OutboundPolicy(
        allow_private_networks=True,
        allowed_networks=(ipaddress.ip_network("169.254.0.0/16"),),
    )

    with pytest.raises(UnsafeURLError):
        permissive.check_ip("169.254.169.254")


def test_allowlisted_cidr_permits_private_target() -> None:
    policy = OutboundPolicy(allowed_networks=(ipaddress.ip_network("10.20.0.0/16"),))

    policy.check_ip("10.20.3.4")
    with pytest.raises(UnsafeURLError):
        policy.check_ip("10.21.0.1")


def test_ipv4_mapped_ipv6_cannot_bypass_checks() -> None:
    with pytest.raises(UnsafeURLError):
        strict.check_ip("::ffff:127.0.0.1")


async def test_guarded_transport_pins_resolved_ip_and_keeps_host_and_sni() -> None:
    seen: list[httpx2.Request] = []

    def handler(request: httpx2.Request) -> httpx2.Response:
        seen.append(request)
        return httpx2.Response(200, json={"ok": True})

    async def resolver(host: str, port: int) -> list[str]:
        assert (host, port) == ("grafana.example.com", 443)
        return ["93.184.216.34"]

    client = build_http_client(
        base_url="https://grafana.example.com",
        policy=strict,
        timeout=5,
        transport=httpx2.MockTransport(handler),
        resolver=resolver,
    )
    response = await client.get("/api/health")

    assert response.status_code == 200
    assert seen[0].url.host == "93.184.216.34"
    assert seen[0].headers["host"] == "grafana.example.com"
    assert seen[0].extensions["sni_hostname"] == "grafana.example.com"


async def test_guarded_transport_blocks_dns_answers_pointing_inside() -> None:
    called = False

    def handler(request: httpx2.Request) -> httpx2.Response:
        nonlocal called
        called = True
        return httpx2.Response(200)

    async def rebinding_resolver(host: str, port: int) -> list[str]:
        return ["93.184.216.34", "127.0.0.1"]

    client = build_http_client(
        base_url="https://evil.example.com",
        policy=strict,
        timeout=5,
        transport=httpx2.MockTransport(handler),
        resolver=rebinding_resolver,
    )

    with pytest.raises(UnsafeDestinationError, match=r"127\.0\.0\.1"):
        await client.get("/")
    assert called is False


async def test_redirects_are_not_followed() -> None:
    def handler(request: httpx2.Request) -> httpx2.Response:
        return httpx2.Response(302, headers={"location": "http://169.254.169.254/"})

    async def resolver(host: str, port: int) -> list[str]:
        return ["93.184.216.34"]

    client = build_http_client(
        base_url="https://grafana.example.com",
        policy=strict,
        timeout=5,
        transport=httpx2.MockTransport(handler),
        resolver=resolver,
    )
    response = await client.get("/")

    assert response.status_code == 302
