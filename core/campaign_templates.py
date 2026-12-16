"""Starter presets for campaigns. A template only pre-fills a campaign
(keywords, sources, scoring, opener prompt); everything stays editable."""

TEMPLATES = {
    "handicraft_gifting": {
        "label": "Handicraft & gifting",
        "icon": "gift", "industry": "gifting_handicrafts",
        "description": "Find artisans, gift shops, decor and corporate-gifting businesses to sell to or source from.",
        "keywords": [
            "Gift shop", "Handicraft store", "Home decor store", "Souvenir shop", "Corporate gifting",
            "Art and craft supplies", "Florist", "Boutique", "Stationery store", "Candle shop",
        ],
        "sources": ["google", "osm", "indiamart"],
        "indiamart_keywords": ["handicraft items", "corporate gifts", "wooden handicrafts", "brass decor"],
        "scoring": {
            "no_website": 5, "phone_no_website_bonus": 5, "has_website": 10, "has_email": 10,
            "reviews_moderate": 10, "reviews_many": 10, "rating_good": 10,
            "keywords": [{"words": ["handmade", "handicraft", "artisan", "craft", "gift", "decor"], "points": 15}],
        },
        "opener_prompt": (
            "You write short, warm outreach openers for a handicraft and gifting business that wants to "
            "supply or partner with gift shops, decor stores and corporate-gifting buyers. 2-3 sentences, "
            "no greeting, no sign-off, no markdown. Mention something true about the business (name, category, "
            "location) and one concrete reason a partnership could help them."),
    },
    "saas_prospects": {
        "label": "SaaS / software prospects",
        "icon": "laptop", "industry": "",
        "description": "Local businesses likely to buy CRM, websites, AI or automation: no site, social-only, or phone-only.",
        "keywords": [
            "Real estate agency", "Dental clinic", "Law firm", "Accounting firm", "Gym",
            "Coaching institute", "Hair salon", "Wedding planner", "Auto repair shop", "Travel agency",
        ],
        "sources": ["google", "osm"],
        "indiamart_keywords": [],
        "scoring": {},       # the original SaaS/ICP weights are the defaults
        "opener_prompt": (
            "You write short, natural-sounding openers for cold calls and emails from a software agency that "
            "sells CRM setup, websites, AI services and automation to small businesses. 2-3 sentences, no "
            "greeting, no sign-off, no markdown. Reference something specific and true about the business "
            "(name, category, or an obvious gap like having no website). Conversational, not salesy."),
    },
    "wholesale_suppliers": {
        "label": "Wholesale / B2B suppliers",
        "icon": "truck", "industry": "manufacturing_wholesale",
        "description": "Manufacturers, distributors and wholesalers. Product-keyword search, strong on IndiaMART.",
        "keywords": ["Wholesaler", "Distributor", "Manufacturer", "Supplier", "Trading company"],
        "sources": ["indiamart", "google"],
        "indiamart_keywords": [],
        "scoring": {
            "no_website": 0, "social_only": 0, "phone_no_website_bonus": 0, "has_website": 15, "has_email": 10,
            "has_phone": 10, "reviews_moderate": 5, "reviews_many": 10, "rating_good": 10,
        },
        "opener_prompt": (
            "You write short, professional sourcing enquiries to wholesale suppliers. 2-3 sentences, no greeting, "
            "no sign-off, no markdown. Mention the supplier's name and product category and ask about catalogue, "
            "minimum order quantity and pricing."),
    },
    "local_services": {
        "label": "Local services",
        "icon": "wrench", "industry": "home_services",
        "description": "Trades and home services (electricians, plumbers, cleaning, repair).",
        "keywords": ["Electrician", "Plumber", "AC repair", "Painter", "Carpenter", "Pest control", "Home cleaning service"],
        "sources": ["google", "osm"],
        "indiamart_keywords": [],
        "scoring": {},
        "opener_prompt": (
            "You write short, friendly openers to local service businesses. 2-3 sentences, no greeting, no sign-off, "
            "no markdown. Mention the business name and trade, and one specific way you could help."),
    },
    "custom": {
        "label": "Custom (blank)",
        "icon": "sparkles", "industry": "",
        "description": "Start from scratch: your own keywords, sources and scoring.",
        "keywords": [],
        "sources": ["google", "osm"],
        "indiamart_keywords": [],
        "scoring": {},
        "opener_prompt": (
            "You write short, natural openers for cold outreach. 2-3 sentences, no greeting, no sign-off, no markdown. "
            "Mention something specific and true about the business."),
    },
}


def get(name: str) -> dict:
    return TEMPLATES.get(name) or TEMPLATES["custom"]
