"""Email + website verification (cheap, network-polite; SMTP probing intentionally not done)."""

import logging
import re
from functools import lru_cache

from core import config
from core.http import build_session, polite_get
from core.security import is_safe_url

log = logging.getLogger(__name__)

SYNTAX_RE = re.compile(r"^[a-z0-9._%+-]+@[a-z0-9-]+(\.[a-z0-9-]+)*\.[a-z]{2,}$")
DISPOSABLE = {"mailinator.com", "guerrillamail.com", "10minutemail.com", "tempmail.com", "yopmail.com",
              "trashmail.com", "sharklasers.com"}
FREE_PROVIDERS = {"gmail.com", "yahoo.com", "yahoo.in", "outlook.com", "hotmail.com", "rediffmail.com"}


@lru_cache(maxsize=4096)
def has_mx(domain: str) -> bool:
    try:
        import dns.resolver
        r = dns.resolver.Resolver()
        r.lifetime = 5
        try:
            return bool(r.resolve(domain, "MX"))
        except dns.resolver.NoAnswer:  # RFC 5321: fall back to A record
            return bool(r.resolve(domain, "A"))
    except Exception:
        return False


def verify_email(email: str, check_dns: bool = True) -> str:
    """-> 'invalid' | 'disposable' | 'no_mx' | 'role' | 'free' | 'valid' | '' (no email)."""
    e = (email or "").strip().lower()
    if not e:
        return ""
    if not SYNTAX_RE.match(e):
        return "invalid"
    local, domain = e.rsplit("@", 1)
    if domain in DISPOSABLE:
        return "disposable"
    if check_dns and not has_mx(domain):
        return "no_mx"
    if any(local.startswith(p) for p in config.EMAIL_ROLE_PREFIXES):
        return "role"
    return "free" if domain in FREE_PROVIDERS else "valid"


_session = build_session()


def site_alive(url: str):
    """True/False, or None if unsafe/unknown."""
    if not url:
        return None
    if not url.startswith(("http://", "https://")):
        url = "https://" + url
    if not is_safe_url(url):
        return None
    r = polite_get(_session, url, timeout=8, allow_redirects=True, stream=True)
    if r is None:
        return False
    r.close()
    return r.status_code < 400
