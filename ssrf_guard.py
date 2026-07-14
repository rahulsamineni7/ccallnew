"""SSRF guard for outbound tool URLs. Bolna pattern verbatim.

Use before any HTTP call where the URL came from LLM output or external config:

    from ssrf_guard import validate_outbound_url, SSRFError
    try:
        await validate_outbound_url(url)
    except SSRFError:
        return "ERROR CALLING API: request blocked by outbound URL policy"
    # safe to fetch
    async with session.get(url, allow_redirects=False, timeout=ClientTimeout(total=10)) as r:
        ...

Blocks:
- Non-http/https schemes
- Private/loopback/link-local/reserved/multicast IPs
- 169.254.169.254 (AWS/GCP IMDS) via is_link_local
- IPv4-mapped IPv6 bypass attempts (::ffff:127.0.0.1)
- DNS lookups timing out (5s)
- Redirect-based SSRF (call site must set allow_redirects=False)
"""
import asyncio
import ipaddress
import os
import socket
from urllib.parse import urlsplit


class SSRFError(Exception):
    """Raised when an outbound URL fails policy validation."""


ALLOWED_URL_SCHEMES = {"http", "https"}

# Optional allowlist for internal hosts that intentionally bypass IP checks.
# Set via env: SSRF_HOST_ALLOWLIST="api.example.com,internal.svc"
_ALLOWLISTED_HOSTS = frozenset(
    h.strip().lower() for h in os.environ.get("SSRF_HOST_ALLOWLIST", "").split(",") if h.strip()
)


def _is_disallowed_ip(ip):
    # Unwrap IPv4-mapped IPv6 (e.g. ::ffff:127.0.0.1) to prevent bypass
    if isinstance(ip, ipaddress.IPv6Address) and ip.ipv4_mapped is not None:
        ip = ip.ipv4_mapped
    return (
        not ip.is_global
        or ip.is_private
        or ip.is_loopback
        or ip.is_link_local   # 169.254.0.0/16 covers AWS/GCP IMDS
        or ip.is_reserved
        or ip.is_multicast
        or ip.is_unspecified
    )


async def validate_outbound_url(url):
    """Resolves URL, validates scheme + every resolved IP. Raises SSRFError on policy violation."""
    if not isinstance(url, str) or not url.strip():
        raise SSRFError("Missing or invalid request URL")
    url = url.strip()

    parsed = urlsplit(url)
    scheme = (parsed.scheme or "").lower()
    if scheme not in ALLOWED_URL_SCHEMES:
        raise SSRFError(f"Blocked URL scheme {scheme!r}; only http/https are allowed")

    host = parsed.hostname
    if not host:
        raise SSRFError("Request URL has no host")
    if host.lower() in _ALLOWLISTED_HOSTS:
        return

    try:
        port = parsed.port
    except ValueError:
        raise SSRFError("Request URL has an invalid port")

    loop = asyncio.get_running_loop()
    try:
        infos = await asyncio.wait_for(
            loop.getaddrinfo(host, port, type=socket.SOCK_STREAM), timeout=5
        )
    except asyncio.TimeoutError:
        raise SSRFError(f"DNS resolution timed out")
    except socket.gaierror:
        raise SSRFError(f"Could not resolve host")

    for info in infos:
        addr = info[4][0]
        try:
            ip = ipaddress.ip_address(addr)
        except ValueError:
            raise SSRFError("Resolved address could not be parsed")
        if _is_disallowed_ip(ip):
            raise SSRFError("Blocked request to non-public address")
