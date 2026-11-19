"""SSRF protection for user-supplied Grafana/Loki URLs.

Validation happens twice: when a URL is saved (syntax and scheme) and on every request, where
the hostname is resolved, every resolved address is checked, and the connection is pinned to a
checked address (see app.integrations.http.GuardedTransport). Checking on each request is what
defeats DNS rebinding: a name that resolved to a public IP at save time cannot later be pointed
at 127.0.0.1 or a cloud metadata service.
"""

from __future__ import annotations

import ipaddress
from dataclasses import dataclass, field
from typing import TYPE_CHECKING
from urllib.parse import urlsplit, urlunsplit

if TYPE_CHECKING:
    from app.core.config import Settings

IPAddress = ipaddress.IPv4Address | ipaddress.IPv6Address
IPNetwork = ipaddress.IPv4Network | ipaddress.IPv6Network

# Never reachable, whatever the configuration says: instance metadata endpoints and addresses
# that are meaningless or dangerous as destinations.
_ALWAYS_BLOCKED: tuple[IPNetwork, ...] = (
    ipaddress.ip_network("169.254.0.0/16"),  # link-local, includes 169.254.169.254 metadata
    ipaddress.ip_network("fe80::/10"),
    ipaddress.ip_network("fd00:ec2::254/128"),  # AWS IMDS over IPv6
    ipaddress.ip_network("0.0.0.0/8"),
    ipaddress.ip_network("::/128"),
    ipaddress.ip_network("224.0.0.0/4"),  # multicast
    ipaddress.ip_network("ff00::/8"),
    ipaddress.ip_network("255.255.255.255/32"),
)

_MAX_URL_LENGTH = 2048


class UnsafeURLError(ValueError):
    """The URL is malformed or targets a destination outbound policy forbids."""


@dataclass(frozen=True)
class OutboundPolicy:
    allow_http: bool = False
    allow_private_networks: bool = False
    allowed_networks: tuple[IPNetwork, ...] = field(default_factory=tuple)

    @classmethod
    def from_settings(cls, settings: Settings) -> OutboundPolicy:
        try:
            networks = tuple(
                ipaddress.ip_network(cidr, strict=False) for cidr in settings.outbound_allowed_cidrs
            )
        except ValueError as exc:
            raise ValueError(f"invalid OUTBOUND_ALLOWED_CIDRS entry: {exc}") from exc
        return cls(
            allow_http=settings.outbound_allow_http,
            allow_private_networks=settings.outbound_allow_private_networks,
            allowed_networks=networks,
        )

    def check_ip(self, address: str | IPAddress) -> None:
        ip = ipaddress.ip_address(address) if isinstance(address, str) else address
        if isinstance(ip, ipaddress.IPv6Address) and ip.ipv4_mapped is not None:
            ip = ip.ipv4_mapped
        if any(ip in network for network in _ALWAYS_BLOCKED):
            raise UnsafeURLError(f"destination address {ip} is not allowed")
        if any(ip in network for network in self.allowed_networks):
            return
        if ip.is_global:
            return
        if self.allow_private_networks and (ip.is_private or ip.is_loopback):
            return
        raise UnsafeURLError(
            f"destination address {ip} is in a private or reserved range; allow it explicitly "
            "with OUTBOUND_ALLOWED_CIDRS"
        )


def validate_base_url(url: str, policy: OutboundPolicy) -> str:
    """Check URL syntax/scheme and return it normalised (no trailing slash).

    Host resolution is deliberately not done here; it happens per request.
    """
    candidate = url.strip()
    if not candidate or len(candidate) > _MAX_URL_LENGTH:
        raise UnsafeURLError("URL must be between 1 and 2048 characters")
    try:
        parts = urlsplit(candidate)
        port = parts.port
    except ValueError as exc:
        raise UnsafeURLError("URL is malformed") from exc
    scheme = parts.scheme.lower()
    if scheme not in ("https", "http"):
        raise UnsafeURLError("URL scheme must be https (or http when explicitly allowed)")
    if scheme == "http" and not policy.allow_http:
        raise UnsafeURLError("plain http is disabled; use https or set OUTBOUND_ALLOW_HTTP")
    if not parts.hostname:
        raise UnsafeURLError("URL must include a host")
    if parts.username is not None or parts.password is not None:
        raise UnsafeURLError("credentials must not be embedded in the URL")
    if parts.query or parts.fragment:
        raise UnsafeURLError("URL must not contain a query string or fragment")
    if port == 0:
        raise UnsafeURLError("URL port is invalid")
    try:
        literal_ip = ipaddress.ip_address(parts.hostname)
    except ValueError:
        literal_ip = None
    if literal_ip is not None:
        policy.check_ip(literal_ip)
    path = parts.path.rstrip("/")
    return urlunsplit((scheme, parts.netloc.lower(), path, "", ""))
