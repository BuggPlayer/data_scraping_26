"""One shared headless Chromium for a whole run (instead of a launch per keyword),
with heavy resources blocked and optional proxy (core/proxies.py)."""

import logging

from core import proxies

log = logging.getLogger(__name__)
BLOCKED_TYPES = {"image", "media", "font"}


class BrowserSession:
    def __enter__(self):
        from playwright.sync_api import sync_playwright
        self._pw = sync_playwright().start()
        proxy = proxies.next_proxy()
        self.browser = self._pw.chromium.launch(
            headless=True, proxy={"server": proxy} if proxy else None)
        return self

    def new_page(self, user_agent: str):
        page = self.browser.new_page(user_agent=user_agent)
        page.route("**/*", lambda r: r.abort() if r.request.resource_type in BLOCKED_TYPES else r.continue_())
        return page

    def __exit__(self, *exc):
        try:
            self.browser.close()
        finally:
            self._pw.stop()
