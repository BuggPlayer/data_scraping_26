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


# ---------------------------------------------------------------------------
# Campaign scoring profiles: the same signals, but each campaign decides what
# is *good*. A SaaS campaign likes "no website"; a gifting-wholesale campaign
# likes "has an online store". Defaults mirror core/config.py so legacy
# behaviour is unchanged.
# ---------------------------------------------------------------------------
DEFAULT_PROFILE = {
    "operational": config.SCORE_OPERATIONAL,
    "has_phone": config.SCORE_HAS_PHONE,
    "has_email": 0,
    "no_website": config.SCORE_NO_WEBSITE,
    "social_only": config.SCORE_SOCIAL_MEDIA_ONLY,
    "has_website": 0,
    "phone_no_website_bonus": config.SCORE_PHONE_NO_WEBSITE_BONUS,
    "reviews_moderate": config.SCORE_REVIEWS_MODERATE,
    "reviews_many": config.SCORE_REVIEWS_MANY,
    "rating_good": config.SCORE_RATING_GOOD,
    "commercial_address": config.SCORE_COMMERCIAL_ADDRESS,
    "keywords": [],            # [{"words": ["handmade", "artisan"], "points": 15}]
    "hot": config.HOT_THRESHOLD,
    "warm": config.WARM_THRESHOLD,
}


def merge_profile(profile: dict = None) -> dict:
    p = dict(DEFAULT_PROFILE)
    for k, v in (profile or {}).items():
        if k in p:
            p[k] = v
    return p


def qualify_with(score: int, profile: dict) -> str:
    if score >= profile["hot"]:
        return "Hot"
    return "Warm" if score >= profile["warm"] else "Cold"


def score_with_profile(result: dict, biz_name: str, category: str, email: str, profile: dict = None) -> int:
    """Score a normalised result (Google-Details-shaped dict) with a campaign profile."""
    p = merge_profile(profile)
    score = 0
    phone = result.get("formatted_phone_number")
    website = result.get("website")
    address = (result.get("formatted_address") or "").lower()
    rating = result.get("rating") or 0
    reviews = result.get("user_ratings_total") or 0
    status = result.get("business_status", "")
    text = f"{biz_name or ''} {category or ''} {result.get('description', '')}".lower()

    if status == "OPERATIONAL":
        score += p["operational"]
    if phone:
        score += p["has_phone"]
    if email:
        score += p["has_email"]
    if not website:
        score += p["no_website"]
    elif is_social_only(website):
        score += p["social_only"]
    else:
        score += p["has_website"]
    if config.REVIEWS_MODERATE_MIN <= reviews <= config.REVIEWS_MODERATE_MAX:
        score += p["reviews_moderate"]
    elif reviews > config.REVIEWS_MODERATE_MAX:
        score += p["reviews_many"]
    if rating >= config.RATING_GOOD_THRESHOLD:
        score += p["rating_good"]
    if any(kw in address for kw in config.COMMERCIAL_ADDRESS_KEYWORDS):
        score += p["commercial_address"]
    if phone and not website:
        score += p["phone_no_website_bonus"]
    for rule in p["keywords"] or []:
        if any(w.lower() in text for w in rule.get("words", [])):
            score += int(rule.get("points", 0))
    return score
