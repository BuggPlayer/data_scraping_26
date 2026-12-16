"""
Outbound-request safety (SSRF guard) and API-key auth helpers.

Every URL that originates from scraped/third-party data or user input
must pass is_safe_url() before we fetch it, otherwise a crafted "website"
value could make this server hit localhost, cloud metadata endpoints
(169.254.169.254) or internal network hosts.
"""

import hmac
import ipaddress
import os
import socket
from functools import wraps
from urllib.parse import urlparse

from flask import jsonify, request

ALLOWED_SCHEMES = ("http", "https")


def _ip_is_public(ip_str: str) -> bool:
    ip = ipaddress.ip_address(ip_str)
    return not (
        ip.is_private or ip.is_loopback or ip.is_link_local or ip.is_multicast
        or ip.is_reserved or ip.is_unspecified
    )


def is_safe_url(url: str) -> bool:
    """True only for http(s) URLs whose host resolves exclusively to public IPs."""
    try:
        parsed = urlparse(url)
        if parsed.scheme not in ALLOWED_SCHEMES or not parsed.hostname:
            return False
        port = parsed.port or (443 if parsed.scheme == "https" else 80)
        infos = socket.getaddrinfo(parsed.hostname, port, proto=socket.IPPROTO_TCP)
        if not infos:
            return False
        return all(_ip_is_public(info[4][0]) for info in infos)
    except (ValueError, socket.gaierror, OSError):
        return False


def host_matches(url: str, allowed_suffixes) -> bool:
    """Exact-domain-or-subdomain match (indiamart.com, www.indiamart.com; NOT evilindiamart.com)."""
    try:
        host = (urlparse(url).hostname or "").lower()
    except ValueError:
        return False
    return any(host == s or host.endswith("." + s) for s in allowed_suffixes)


def require_api_key(fn):
    """Protect a Flask route with the API_KEY env var (header X-API-Key or ?api_key=).
    If API_KEY is unset the server refuses mutating requests unless
    ALLOW_INSECURE_NO_AUTH=1 (local dev only)."""
    @wraps(fn)
    def wrapper(*args, **kwargs):
        from flask import g
        if g.get("user"):        # signed in (or valid API key): core/authweb.guard already checked role + CSRF
            return fn(*args, **kwargs)
        expected = os.environ.get("API_KEY", "")
        if not expected:
            if os.environ.get("ALLOW_INSECURE_NO_AUTH") == "1":
                return fn(*args, **kwargs)
            return jsonify({"error": "server has no API_KEY configured"}), 503
        supplied = request.headers.get("X-API-Key") or request.args.get("api_key", "")
        if not hmac.compare_digest(supplied.encode(), expected.encode()):
            return jsonify({"error": "unauthorized"}), 401
        return fn(*args, **kwargs)
    return wrapper
