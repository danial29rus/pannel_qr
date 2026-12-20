"""HTTPS transport for untrusted callback/checkout URLs.

Resolve once, reject non-public addresses and connect to the validated IP while
preserving the original TLS SNI and Host. A second DNS lookup cannot rebind the
connection to a private address. Redirects and environment proxies stay disabled.
"""
import asyncio
import ipaddress
import socket
from urllib.parse import urlsplit

import httpx


def validate_public_https_url(value: str) -> str:
    parsed = urlsplit(value)
    if (parsed.scheme != "https" or not parsed.hostname or parsed.username or parsed.password
            or parsed.fragment or parsed.port not in (None, 443)
            or any(ord(char) < 33 for char in value) or "\\" in value):
        raise ValueError("An HTTPS URL on port 443 without credentials or fragment is required")
    host = parsed.hostname.lower()
    if host == "localhost" or host.endswith((".localhost", ".local", ".internal")):
        raise ValueError("Private network destinations are forbidden")
    try:
        address = ipaddress.ip_address(host)
    except ValueError:
        return value  # DNS addresses are validated immediately before connecting.
    transition_networks = ("64:ff9b::/96", "64:ff9b:1::/48", "2002::/16", "2001::/32")
    if (not address.is_global or address.version == 6 and (
            address.ipv4_mapped is not None or any(address in ipaddress.ip_network(net) for net in transition_networks))):
        raise ValueError("Private network destinations are forbidden")
    return value


class PublicHTTPSTransport(httpx.AsyncHTTPTransport):
    async def handle_async_request(self, request: httpx.Request) -> httpx.Response:
        try:
            validate_public_https_url(str(request.url))
            host = request.url.host
            addresses = await asyncio.wait_for(
                asyncio.get_running_loop().getaddrinfo(host, 443, type=socket.SOCK_STREAM), timeout=5,
            )
            ips = {item[4][0] for item in addresses}
            if not ips:
                raise ValueError("Destination has no public addresses")
            for ip in ips:
                validate_public_https_url(f"https://[{ip}]/" if ":" in ip else f"https://{ip}/")
        except (ValueError, OSError, TimeoutError) as exc:
            raise httpx.ConnectError("Blocked or unavailable outbound HTTPS destination", request=request) from exc
        headers = request.headers.copy()
        headers["Host"] = request.url.netloc.decode("ascii")
        pinned = httpx.Request(
            request.method, request.url.copy_with(host=min(ips, key=lambda ip: (":" in ip, ip))),
            headers=headers, stream=request.stream,
            extensions={**request.extensions, "sni_hostname": host},
        )
        return await super().handle_async_request(pinned)


def public_https_client(**kwargs) -> httpx.AsyncClient:
    return httpx.AsyncClient(transport=PublicHTTPSTransport(), trust_env=False, follow_redirects=False, **kwargs)
