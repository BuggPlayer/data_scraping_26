"""
Shared resilient HTTP layer: pooled session, retries with exponential
backoff + jitter (honours Retry-After), per-domain rate limiting and a
simple circuit breaker so one dead host can't stall a whole run.
"""

import logging
import threading
import time
from urllib.parse import urlparse

import requests
from requests.adapters import HTTPAdapter
from urllib3.util.retry import Retry

from core import config

log = logging.getLogger(__name__)

_RETRY = Retry(
    total=3, connect=3, read=2, backoff_factor=1.0,
    status_forcelist=(429, 500, 502, 503, 504),
    allowed_methods=frozenset(["GET", "HEAD"]),
    respect_retry_after_header=True,
)


def build_session(user_agent: str = None) -> requests.Session:
    s = requests.Session()
    adapter = HTTPAdapter(max_retries=_RETRY, pool_connections=20, pool_maxsize=20)
    s.mount("http://", adapter)
    s.mount("https://", adapter)
    s.headers["User-Agent"] = user_agent or config.HTTP_USER_AGENT
    return s


class DomainLimiter:
    """Minimum interval between requests to the same host (thread-safe)."""

    def __init__(self, min_interval: float):
        self.min_interval = min_interval
        self._last = {}
        self._lock = threading.Lock()

    def wait(self, host: str):
        with self._lock:
            now = time.monotonic()
            ready = self._last.get(host, 0) + self.min_interval
            self._last[host] = max(now, ready)
            delay = ready - now
        if delay > 0:
            time.sleep(delay)


class CircuitBreaker:
    """Open a host's circuit after N consecutive failures for a cooldown."""

    def __init__(self, threshold: int = 4, cooldown: float = 300):
        self.threshold, self.cooldown = threshold, cooldown
        self._fails, self._opened = {}, {}
        self._lock = threading.Lock()

    def allow(self, host: str) -> bool:
        with self._lock:
            opened = self._opened.get(host)
            if opened and time.monotonic() - opened < self.cooldown:
                return False
            if opened:
                self._opened.pop(host, None)
                self._fails[host] = 0
            return True

    def record(self, host: str, ok: bool):
        with self._lock:
            if ok:
                self._fails[host] = 0
                return
            self._fails[host] = self._fails.get(host, 0) + 1
            if self._fails[host] >= self.threshold:
                self._opened[host] = time.monotonic()
                log.warning("circuit opened for %s", host)


limiter = DomainLimiter(config.PER_DOMAIN_MIN_INTERVAL_SECONDS)
breaker = CircuitBreaker()


def polite_get(session: requests.Session, url: str, **kwargs):
    """GET through the limiter + breaker. Returns Response or None on failure/open circuit."""
    host = urlparse(url).hostname or ""
    if not breaker.allow(host):
        return None
    limiter.wait(host)
    kwargs.setdefault("timeout", config.HTTP_TIMEOUT_SECONDS)
    try:
        r = session.get(url, **kwargs)
        breaker.record(host, r.status_code < 500)
        return r
    except requests.RequestException as e:
        breaker.record(host, False)
        log.debug("GET %s failed: %s", url, e)
        return None
