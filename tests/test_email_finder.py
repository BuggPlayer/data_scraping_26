import responses

from core import email_finder
from core.email_finder import _extract_emails, _rank


def test_extract_filters_assets_and_junk():
    html = '<a href="mailto:Sales@acme.in?subject=x">m</a> logo@2x.png a@sentry.io hello@acme.in'
    assert _extract_emails(html) == {"Sales@acme.in", "hello@acme.in"}


def test_rank_prefers_same_exact_domain_and_role():
    r = _rank({"bob@evil-acme.in.au", "info@acme.in", "john@acme.in"}, "acme.in")
    assert r[0] == "info@acme.in"
    assert r[-1] == "bob@evil-acme.in.au"


def test_find_email_blocks_private_hosts():
    assert email_finder.find_email("http://127.0.0.1:8000") == ""
    assert email_finder.find_email("http://169.254.169.254/latest") == ""


@responses.activate
def test_find_email_happy_path(monkeypatch):
    monkeypatch.setattr(email_finder, "is_safe_url", lambda u: True)
    monkeypatch.setattr("core.http.limiter.wait", lambda h: None)
    responses.add(responses.GET, "https://acme.in/robots.txt", status=404)
    responses.add(responses.GET, "https://acme.in/", body="<p>write info@acme.in</p>")
    assert email_finder.find_email("acme.in") == "info@acme.in"


@responses.activate
def test_find_email_respects_robots(monkeypatch):
    monkeypatch.setattr(email_finder, "is_safe_url", lambda u: True)
    monkeypatch.setattr("core.http.limiter.wait", lambda h: None)
    responses.add(responses.GET, "https://acme.in/robots.txt", body="User-agent: *\nDisallow: /")
    assert email_finder.find_email("acme.in") == ""
