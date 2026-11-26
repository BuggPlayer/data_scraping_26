"""Optional proxy pool (off unless PROXY_URLS is set). For spreading load across
egress IPs - not for evading blocks or ignoring robots.txt/rate limits."""

import itertools
import os
import threading

_PROXIES = [p.strip() for p in os.environ.get("PROXY_URLS", "").split(",") if p.strip()]
_cycle = itertools.cycle(_PROXIES) if _PROXIES else None
_lock = threading.Lock()
_fails = {}
MAX_FAILS = 3


def enabled() -> bool:
    return bool(_PROXIES)


def next_proxy():
    """Round-robin over healthy proxies; None when disabled or all unhealthy (direct)."""
    if not _cycle:
        return None
    with _lock:
        for _ in range(len(_PROXIES)):
            p = next(_cycle)
            if _fails.get(p, 0) < MAX_FAILS:
                return p
    return None


def report(proxy: str, ok: bool):
    if not proxy:
        return
    with _lock:
        _fails[proxy] = 0 if ok else _fails.get(proxy, 0) + 1


def requests_proxies():
    p = next_proxy()
    return {"http": p, "https": p} if p else None
