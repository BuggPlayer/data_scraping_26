"""
Best-effort email discovery from a business's own website. Google Places
never returns emails, so we crawl a handful of likely pages (home, contact,
about) on the SAME domain and pull out any email addresses.

Hardened: SSRF-guarded (public hosts only, redirects re-checked), robots.txt
fetched with a timeout and checked per candidate path, exact-domain matching,
image/asset false positives filtered, shared retrying session + per-domain
rate limit.
"""

import logging
import re
import urllib.robotparser
from urllib.parse import urljoin, urlparse

from bs4 import BeautifulSoup

from core import config
from core.http import build_session, polite_get
from core.security import is_safe_url

log = logging.getLogger(__name__)

EMAIL_RE = re.compile(r"[a-zA-Z0-9._%+-]+@[a-zA-Z0-9-]+(?:\.[a-zA-Z0-9-]+)*\.[a-zA-Z]{2,}")
MAX_REDIRECTS = 3
MAX_BYTES = 1_500_000

_session = build_session(config.EMAIL_FINDER_USER_AGENT)


def _get_following_safe(url: str):
    """GET with manual redirect handling so each hop passes the SSRF check."""
    for _ in range(MAX_REDIRECTS + 1):
        if not is_safe_url(url):
            return None
        r = polite_get(_session, url, allow_redirects=False,
                       timeout=config.EMAIL_FINDER_TIMEOUT_SECONDS)
        if r is None:
            return None
        if r.is_redirect and r.headers.get("Location"):
            url = urljoin(url, r.headers["Location"])
            continue
        return r
    return None


def _robots_parser(base_url: str):
    """Fetch robots.txt ourselves (with timeout). None => no usable robots => allowed."""
    r = _get_following_safe(urljoin(base_url, "/robots.txt"))
    if r is None or r.status_code != 200:
        return None
    rp = urllib.robotparser.RobotFileParser()
    rp.parse(r.text.splitlines())
    return rp


def _valid_email(e: str) -> bool:
    e = e.lower()
    if e.endswith(config.EMAIL_IMAGE_SUFFIXES) or "@2x" in e or "@3x" in e:
        return False
    domain = e.rsplit("@", 1)[-1]
    return not any(domain == j or domain.endswith("." + j) for j in config.EMAIL_JUNK_DOMAINS)


def _extract_emails(html: str) -> set:
    found = set(EMAIL_RE.findall(html))
    soup = BeautifulSoup(html, "html.parser")
    for a in soup.select("a[href^=mailto]"):
        addr = a["href"].split("mailto:")[-1].split("?")[0].strip()
        if addr:
            found.add(addr)
    return {e.strip().strip(".,") for e in found if _valid_email(e.strip().strip(".,"))}


def _same_domain(email: str, domain: str) -> bool:
    ed = email.rsplit("@", 1)[-1].lower()
    return ed == domain or ed.endswith("." + domain)


def _rank(emails: set, domain: str) -> list:
    def score(e):
        local = e.split("@")[0].lower()
        return (_same_domain(e, domain), any(local.startswith(p) for p in config.EMAIL_ROLE_PREFIXES))
    return sorted(emails, key=score, reverse=True)


def find_email(website_url: str) -> str:
    """Return the best-guess email for a business, or '' if none found."""
    if not website_url:
        return ""
    if not website_url.startswith(("http://", "https://")):
        website_url = "https://" + website_url

    parsed = urlparse(website_url)
    if not parsed.hostname:
        return ""
    base = f"{parsed.scheme}://{parsed.netloc}"
    domain = parsed.hostname.lower().removeprefix("www.")

    if not is_safe_url(base):
        log.warning("blocked unsafe URL %s", base)
        return ""

    robots = _robots_parser(base)
    all_emails = set()
    for path in config.EMAIL_FINDER_CANDIDATE_PATHS:
        url = urljoin(base, path or "/")
        if robots and not robots.can_fetch(config.EMAIL_FINDER_USER_AGENT, url):
            continue
        r = _get_following_safe(url)
        # fall back to http:// once if https failed on the home page
        if r is None and path == "" and base.startswith("https://"):
            r = _get_following_safe("http://" + parsed.netloc + "/")
        if r is not None and r.status_code == 200:
            all_emails |= _extract_emails(r.text[:MAX_BYTES])
        if all_emails:
            break

    return _rank(all_emails, domain)[0] if all_emails else ""
