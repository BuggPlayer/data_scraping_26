"""Normalisation helpers: phone (E.164), canonical domain, business name."""

import re
from typing import Optional

COUNTRY_REGION = {"India": "IN", "United States": "US", "USA": "US", "Australia": "AU",
                  "United Kingdom": "GB", "UK": "GB", "Canada": "CA"}

_NAME_JUNK = re.compile(r"\b(pvt|ltd|llc|inc|limited|private|co|company|the)\b\.?", re.I)


def normalize_phone(raw: str, country: str = "") -> str:
    """E.164 string, or '' when unparseable/invalid."""
    if not raw:
        return ""
    try:
        import phonenumbers
        region = COUNTRY_REGION.get(country, country if len(country or "") == 2 else None)
        num = phonenumbers.parse(raw, region)
        if phonenumbers.is_valid_number(num):
            return phonenumbers.format_number(num, phonenumbers.PhoneNumberFormat.E164)
    except Exception:
        pass
    return ""


def canonical_domain(url: str) -> str:
    """Registrable domain of a URL/host ('https://www.shop.example.co.in/x' -> 'example.co.in')."""
    if not url:
        return ""
    host = re.sub(r"^[a-z]+://", "", url.strip().lower()).split("/")[0].split("?")[0].split(":")[0]
    if not host:
        return ""
    try:
        import tldextract
        ext = tldextract.TLDExtract(suffix_list_urls=())(host)  # offline: bundled snapshot
        if ext.domain and ext.suffix:
            return f"{ext.domain}.{ext.suffix}"
    except Exception:
        pass
    return host.removeprefix("www.")


def normalize_name(name: str) -> str:
    if not name:
        return ""
    n = _NAME_JUNK.sub(" ", name.lower())
    return " ".join(re.sub(r"[^\w\s]", " ", n).split())


def clean_email(e: Optional[str]) -> str:
    return (e or "").strip().lower()
