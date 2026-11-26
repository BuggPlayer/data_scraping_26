"""Lead scoring (weights live in core/config.py). Pure functions, unit-tested."""

from core import config
from core.normalize import canonical_domain


def is_social_only(website: str) -> bool:
    """True if the 'website' is just a social profile (exact registrable-domain match,
    so 'notfacebook.com.au' no longer counts)."""
    dom = canonical_domain(website)
    return any(dom == d for d in config.SOCIAL_MEDIA_DOMAINS)


def qualify(score: int) -> str:
    if score >= config.HOT_THRESHOLD:
        return "Hot"
    return "Warm" if score >= config.WARM_THRESHOLD else "Cold"


def calculate_lead_score(result: dict, biz_name: str, biz_types: list, amc_mode: bool) -> int:
    score = 0
    phone = result.get("formatted_phone_number")
    website = result.get("website")
    address = (result.get("formatted_address") or "").lower()
    rating = result.get("rating") or 0
    reviews = result.get("user_ratings_total") or 0
    status = result.get("business_status", "")
    name_lower = (biz_name or "").lower()

    if status == "OPERATIONAL":
        score += config.SCORE_OPERATIONAL
    if phone:
        score += config.SCORE_HAS_PHONE
    if not website:
        score += config.SCORE_NO_WEBSITE
    elif is_social_only(website):
        score += config.SCORE_SOCIAL_MEDIA_ONLY
    if config.REVIEWS_MODERATE_MIN <= reviews <= config.REVIEWS_MODERATE_MAX:
        score += config.SCORE_REVIEWS_MODERATE
    elif reviews > config.REVIEWS_MODERATE_MAX:
        score += config.SCORE_REVIEWS_MANY
    if rating >= config.RATING_GOOD_THRESHOLD:
        score += config.SCORE_RATING_GOOD
    if any(kw in address for kw in config.COMMERCIAL_ADDRESS_KEYWORDS):
        score += config.SCORE_COMMERCIAL_ADDRESS
    if phone and not website:
        score += config.SCORE_PHONE_NO_WEBSITE_BONUS

    if amc_mode:
        if "amc" in name_lower or "annual maintenance" in name_lower:
            score += config.SCORE_AMC_NAME_MATCH
        if any(t in config.AMC_TYPE_KEYWORDS for t in (biz_types or [])):
            score += config.SCORE_AMC_TYPE_MATCH
    return score
