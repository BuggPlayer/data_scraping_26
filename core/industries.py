"""Industry taxonomy. Every campaign targets an industry; every lead carries one, so you can
report and filter across campaigns ("how is Real estate doing vs Gifting?")."""

INDUSTRIES = [
    {"key": "gifting_handicrafts", "label": "Gifting & handicrafts", "words": ["gift", "handicraft", "handmade", "artisan", "craft", "souvenir", "decor", "candle", "stationery", "florist", "boutique"]},
    {"key": "software_it", "label": "Software & IT", "words": ["software", "saas", "it services", "web design", "web development", "app development", "digital agency", "marketing agency", "graphic design", "seo", "computer training"]},
    {"key": "real_estate", "label": "Real estate", "words": ["real estate", "property", "realtor", "estate agent", "builder", "developer", "broker"]},
    {"key": "healthcare", "label": "Healthcare", "words": ["clinic", "dental", "dentist", "doctor", "hospital", "pharmacy", "physiotherapy", "diagnostic", "chiropractor", "medical", "veterinar", "optician"]},
    {"key": "beauty_wellness", "label": "Beauty & wellness", "words": ["salon", "spa", "gym", "yoga", "fitness", "barber", "beauty", "massage", "wellness", "makeup"]},
    {"key": "education", "label": "Education & training", "words": ["school", "tutor", "coaching", "institute", "academy", "training", "college", "driving school", "language", "daycare"]},
    {"key": "automotive", "label": "Automotive", "words": ["auto repair", "car dealer", "tire", "tyre", "car wash", "auto parts", "garage", "mechanic", "motorcycle", "car rental"]},
    {"key": "food_hospitality", "label": "Food & hospitality", "words": ["restaurant", "cafe", "bakery", "caterer", "catering", "hotel", "resort", "bar ", "food", "sweet shop", "banquet"]},
    {"key": "retail", "label": "Retail & e-commerce", "words": ["store", "shop", "supermarket", "grocery", "clothing", "jewel", "furniture", "electronics", "boutique", "mall", "e-commerce", "ecommerce"]},
    {"key": "professional_services", "label": "Professional services", "words": ["law firm", "lawyer", "attorney", "accounting", "accountant", "tax", "insurance", "financial", "consultant", "advisor", "audit", "notary"]},
    {"key": "home_services", "label": "Home & trade services", "words": ["electrician", "plumber", "painter", "carpenter", "pest control", "cleaning", "ac repair", "appliance", "handyman", "roofing", "locksmith", "repair"]},
    {"key": "construction", "label": "Construction & materials", "words": ["construction", "contractor", "cement", "hardware", "tiles", "steel", "interior design", "architect", "renovation"]},
    {"key": "manufacturing_wholesale", "label": "Manufacturing & wholesale", "words": ["manufacturer", "wholesale", "wholesaler", "distributor", "supplier", "exporter", "factory", "trading company", "industrial"]},
    {"key": "logistics", "label": "Logistics & transport", "words": ["logistics", "freight", "courier", "transport", "shipping", "cargo", "trucking", "warehouse", "packers", "movers", "travel agency"]},
    {"key": "events_media", "label": "Events & media", "words": ["wedding", "event", "photograph", "video production", "decorator", "party", "banquet hall", "dj", "entertainment"]},
    {"key": "other", "label": "Other / mixed", "words": []},
]
KEYS = [i["key"] for i in INDUSTRIES]
LABELS = {i["key"]: i["label"] for i in INDUSTRIES}


def normalize(key: str) -> str:
    key = (key or "").strip().lower()
    return key if key in LABELS else ""


def classify(text: str) -> str:
    """Best-guess industry from a business's category/name; 'other' if nothing matches."""
    t = f" {(text or '').lower()} "
    best, best_hits = "other", 0
    for ind in INDUSTRIES:
        hits = sum(1 for w in ind["words"] if w in t)
        if hits > best_hits:
            best, best_hits = ind["key"], hits
    return best
