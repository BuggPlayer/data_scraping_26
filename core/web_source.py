"""Universal web source: turn any public page into leads.

Two modes, no code needed per site:
  * auto      - read schema.org JSON-LD (LocalBusiness/Organization/ItemList...) and
                fall back to the page's own contact details (tel:, mailto:, title).
  * selectors - for directory/listing pages, give CSS selectors once:
        {"item": ".card", "name": ".title", "phone": ".tel", "website": "a.site@href",
         "address": ".addr", "email": "a.mail@href", "next": "a.next@href"}
    "sel@attr" reads an attribute instead of text. "next" follows pagination.

Respects robots.txt, is SSRF-guarded, and rate-limited per host. Pages that need
JavaScript can set render=True (uses the shared Playwright browser).
"""

import hashlib
import json
import logging
import re
import urllib.robotparser
from urllib.parse import urljoin, urlparse

from bs4 import BeautifulSoup

from core import config
from core.http import build_session, polite_get
from core.security import is_safe_url

log = logging.getLogger(__name__)
_session = build_session(config.HTTP_USER_AGENT)
MAX_BYTES = 2_000_000
PHONE_RE = re.compile(r"(?:\+?\d[\d\s().-]{7,}\d)")
BUSINESS_TYPES = {"localbusiness", "organization", "store", "restaurant", "cafeorcoffeeshop", "dentist",
                  "medicalbusiness", "professionalservice", "homeandconstructionbusiness", "autorepair",
                  "realestateagent", "legalservice", "healthandbeautybusiness", "sportsactivitylocation",
                  "foodestablishment", "lodgingbusiness", "shop", "corporation", "onlinestore"}


def _robots_ok(url: str) -> bool:
    p = urlparse(url)
    try:
        r = polite_get(_session, f"{p.scheme}://{p.netloc}/robots.txt", timeout=config.HTTP_TIMEOUT_SECONDS)
        if r is None or r.status_code != 200:
            return True
        rp = urllib.robotparser.RobotFileParser()
        rp.parse(r.text.splitlines())
        return rp.can_fetch(config.HTTP_USER_AGENT, url)
    except Exception:
        return True


def fetch_html(url: str, render: bool = False, bsession=None) -> str:
    if not is_safe_url(url):
        raise ValueError(f"URL not allowed (must be a public http(s) address): {url}")
    if not _robots_ok(url):
        raise ValueError(f"robots.txt disallows fetching {url}")
    if render and bsession is not None:
        page = bsession.new_page(config.HTTP_USER_AGENT)
        try:
            page.goto(url, timeout=30000, wait_until="domcontentloaded")
            page.wait_for_timeout(2000)
            return page.content()[:MAX_BYTES]
        finally:
            page.close()
    r = polite_get(_session, url, timeout=config.HTTP_TIMEOUT_SECONDS + 10)
    if r is None or r.status_code >= 400:
        raise ValueError(f"Could not fetch {url} (status {getattr(r, 'status_code', 'no response')})")
    return r.text[:MAX_BYTES]


def _pid(url: str, name: str) -> str:
    return "web:" + hashlib.sha1(f"{url}|{name}".lower().encode()).hexdigest()[:16]


def _result(name, url, phone="", website="", address="", email="", description="", rating=None, reviews=None):
    return {"name": (name or "").strip(), "formatted_phone_number": (phone or "").strip(),
            "website": (website or "").strip(), "formatted_address": (address or "").strip(),
            "email": (email or "").strip(), "rating": rating, "user_ratings_total": reviews,
            "business_status": "", "url": url, "description": (description or "").strip()[:300],
            "place_id": _pid(url, name)}


def _first(v):
    return v[0] if isinstance(v, list) and v else v


def _jsonld_entities(soup):
    for tag in soup.find_all("script", type="application/ld+json"):
        try:
            data = json.loads(tag.string or "")
        except ValueError:
            continue
        stack = data if isinstance(data, list) else [data]
        while stack:
            node = stack.pop()
            if isinstance(node, list):
                stack.extend(node); continue
            if not isinstance(node, dict):
                continue
            if "@graph" in node:
                stack.extend(node["@graph"])
            for el in node.get("itemListElement", []) or []:
                stack.append(el.get("item", el) if isinstance(el, dict) else el)
            types = node.get("@type", [])
            types = [types] if isinstance(types, str) else types
            if any(str(t).lower() in BUSINESS_TYPES for t in types) and node.get("name"):
                yield node


def _addr(a):
    if isinstance(a, str):
        return a
    if isinstance(a, dict):
        return ", ".join(str(a.get(k, "")) for k in
                         ("streetAddress", "addressLocality", "addressRegion", "postalCode", "addressCountry")
                         if a.get(k) and not isinstance(a.get(k), dict))
    return ""


def _from_jsonld(soup, url):
    out = []
    for n in _jsonld_entities(soup):
        agg = n.get("aggregateRating") or {}
        site = _first(n.get("url") or "") or ""
        out.append(_result(
            n.get("name"), url, phone=_first(n.get("telephone") or ""), website=site if isinstance(site, str) else "",
            address=_addr(n.get("address")), email=_first(n.get("email") or "") or "",
            description=n.get("description") or "",
            rating=float(agg["ratingValue"]) if str(agg.get("ratingValue", "")).replace(".", "", 1).isdigit() else None,
            reviews=int(agg["reviewCount"]) if str(agg.get("reviewCount", "")).isdigit() else None))
    return out


def _from_page_contacts(soup, url):
    title = (soup.find("meta", property="og:site_name") or {}).get("content") or \
            (soup.title.string if soup.title and soup.title.string else "")
    title = re.split(r"\s[|\-–—]\s", title or "")[0].strip()
    if not title:
        return []
    tel = next((a["href"][4:] for a in soup.select('a[href^="tel:"]') if a.get("href")), "")
    mail = next((a["href"][7:].split("?")[0] for a in soup.select('a[href^="mailto:"]') if a.get("href")), "")
    if not tel:
        m = PHONE_RE.search(soup.get_text(" ", strip=True)[:20000])
        tel = m.group(0) if m else ""
    desc = (soup.find("meta", attrs={"name": "description"}) or {}).get("content", "")
    p = urlparse(url)
    return [_result(title, url, phone=tel, website=f"{p.scheme}://{p.netloc}", email=mail, description=desc)]


def _pick(el, spec, base_url):
    """'css' -> text, 'css@attr' -> attribute; '' -> whole element text."""
    if not spec:
        return ""
    css, _, attr = spec.partition("@")
    node = el.select_one(css) if css else el
    if node is None:
        return ""
    val = node.get(attr, "") if attr else node.get_text(" ", strip=True)
    if attr in ("href", "src") and val and not val.startswith(("mailto:", "tel:")):
        val = urljoin(base_url, val)
    if val.startswith("mailto:"):
        val = val[7:].split("?")[0]
    if val.startswith("tel:"):
        val = val[4:]
    return val.strip()


def _from_selectors(soup, url, sel):
    out = []
    for el in soup.select(sel["item"]):
        name = _pick(el, sel.get("name", ""), url)
        if not name:
            continue
        website = _pick(el, sel.get("website", ""), url)
        out.append(_result(name, url, phone=_pick(el, sel.get("phone", ""), url), website=website,
                           address=_pick(el, sel.get("address", ""), url), email=_pick(el, sel.get("email", ""), url),
                           description=_pick(el, sel.get("description", ""), url)))
    return out


def _page_text(soup, limit: int = 7000) -> str:
    for t in soup(["script", "style", "noscript", "svg", "nav", "footer", "header", "form"]):
        t.decompose()
    text = soup.get_text("\n", strip=True)
    return text[:limit]


def _digits(s: str) -> str:
    return re.sub(r"\D", "", s or "")


def _verify_ai(items: list, text: str, links: set, url: str) -> list:
    """Guard against hallucination: a field survives only if it literally appears on the page."""
    low, digits = text.lower(), _digits(text)
    out = []
    for it in items:
        name = str(it.get("name") or "").strip()
        if not name or name.lower() not in low:
            continue
        phone = str(it.get("phone") or "").strip()
        if phone and (len(_digits(phone)) < 7 or _digits(phone) not in digits):
            phone = ""
        email = str(it.get("email") or "").strip()
        if email and email.lower() not in low:
            email = ""
        site = str(it.get("website") or "").strip()
        if site:
            norm = site.lower().rstrip("/")
            if not any(norm in ln.lower() or ln.lower().rstrip("/") == norm for ln in links) and norm not in low:
                site = ""
            elif not site.startswith(("http://", "https://")):
                site = "https://" + site
        addr = str(it.get("address") or "").strip()
        if addr and addr.lower()[:25] not in low:
            addr = ""
        out.append(_result(name, url, phone=phone, website=site, address=addr, email=email,
                           description=str(it.get("description") or "")))
    return out


def _from_ai(soup, url):
    from core import ai_enricher
    links = {urljoin(url, a["href"]) for a in soup.select("a[href]") if a["href"].startswith(("http", "/"))}
    link_lines = "\n".join(f"{a.get_text(' ', strip=True)[:60]} -> {urljoin(url, a['href'])}"
                           for a in soup.select("a[href^='http']")[:60])
    text = _page_text(BeautifulSoup(str(soup), "lxml"))
    if len(text) < 80:
        return []
    items = ai_enricher.extract_businesses(f"{text}\n\nLINKS:\n{link_lines}"[:9000], url)
    return _verify_ai(items, text + "\n" + link_lines, links, url)


def trimmed_html(html: str, limit: int = 9000) -> str:
    soup = BeautifulSoup(html, "lxml")
    for t in soup(["script", "style", "noscript", "svg", "head", "footer", "nav", "iframe"]):
        t.decompose()
    for tag in soup.find_all(True):
        keep = {k: v for k, v in tag.attrs.items() if k in ("class", "href", "id")}
        tag.attrs = keep
    return re.sub(r"\s+", " ", str(soup.body or soup))[:limit]


def scrape_url(url: str, selectors: dict = None, max_pages: int = 3, render: bool = False,
               bsession=None, max_results: int = 100, ai: bool = False) -> list:
    """Returns Google-Details-shaped dicts (+place_id, email, description).
    Order: selectors -> JSON-LD -> local-AI extraction (if ai) -> page contact details."""
    results, seen, pages = [], set(), 0
    current = url
    while current and pages < max(1, min(max_pages, 20)) and len(results) < max_results:
        html = fetch_html(current, render=render, bsession=bsession)
        soup = BeautifulSoup(html, "lxml")
        pages += 1
        if selectors and selectors.get("item"):
            found, method = _from_selectors(soup, current, selectors), "your selectors"
        else:
            found, method = _from_jsonld(soup, current), "structured data on the page"
            if ai and len(found) <= 1:
                # a lone JSON-LD entity is usually the site itself, not the listings on the page
                ai_found = _from_ai(soup, current)
                if len(ai_found) > len(found):
                    found, method = ai_found, "local AI reading the page"
            if not found:
                found, method = _from_page_contacts(soup, current), "the page's own contact details (no listings found)"
        for r in found:
            r["method"] = method
        for r in found:
            if r["place_id"] not in seen:
                seen.add(r["place_id"])
                results.append(r)
        nxt = _pick(soup, selectors.get("next", ""), current) if selectors else ""
        current = nxt if nxt and nxt != current else None
    return results[:max_results]
