"""World configuration for MVP v1 (small world). Values are plausibility priors
(handbook 4.4 / 4.6), not facts about any real retailer. Jayati owns these numbers in v2.
"""
from datetime import date

SEED = 42
SOURCE = "mock-world"
HISTORY_DAYS = 56                     # 8 weeks of daily history
END_DATE = date(2026, 11, 29)         # last simulated day (fixed => reproducible)

# Products: (sku, name, category, brand_tier, pack_size, unit, cost GBP, is_kvi)
PRODUCTS = [
    ("OIL-001", "Sunflower Oil 1L",            "cooking_oils", "NATIONAL",      1.0,  "l", 1.32, True),
    ("OIL-002", "Sunflower Oil 2L",            "cooking_oils", "NATIONAL",      2.0,  "l", 2.48, False),
    ("OIL-003", "Own Brand Vegetable Oil 1L",  "cooking_oils", "PRIVATE_LABEL", 1.0,  "l", 0.98, True),
    ("OIL-004", "Rapeseed Oil 1L",             "cooking_oils", "NATIONAL",      1.0,  "l", 1.55, False),
    ("OIL-005", "Extra Virgin Olive Oil 500ml","cooking_oils", "PREMIUM",       0.5,  "l", 3.40, False),
    ("OIL-006", "Olive Oil 1L",                "cooking_oils", "NATIONAL",      1.0,  "l", 4.90, True),
    ("OIL-007", "Own Brand Sunflower Oil 1L",  "cooking_oils", "PRIVATE_LABEL", 1.0,  "l", 1.05, False),
    ("OIL-008", "Coconut Oil 500ml",           "cooking_oils", "PREMIUM",       0.5,  "l", 2.70, False),
    ("OIL-009", "Spray Cooking Oil 190ml",     "cooking_oils", "NATIONAL",      0.19, "l", 1.10, False),
    ("OIL-010", "Groundnut Oil 1L",            "cooking_oils", "NATIONAL",      1.0,  "l", 2.60, False),
    ("SNK-001", "Ready Salted Crisps 6-pack",  "snacks",       "NATIONAL",      0.15, "kg", 1.20, True),
    ("SNK-002", "Cheese & Onion Crisps 150g",  "snacks",       "NATIONAL",      0.15, "kg", 0.95, False),
    ("SNK-003", "Own Brand Tortilla Chips 200g","snacks",      "PRIVATE_LABEL", 0.2,  "kg", 0.55, False),
    ("SNK-004", "Milk Chocolate Bar 100g",     "snacks",       "NATIONAL",      0.1,  "kg", 0.70, True),
    ("SNK-005", "Dark Chocolate 70% 100g",     "snacks",       "PREMIUM",       0.1,  "kg", 1.25, False),
    ("SNK-006", "Digestive Biscuits 400g",     "snacks",       "NATIONAL",      0.4,  "kg", 0.72, True),
    ("SNK-007", "Own Brand Digestives 400g",   "snacks",       "PRIVATE_LABEL", 0.4,  "kg", 0.38, False),
    ("SNK-008", "Salted Peanuts 200g",         "snacks",       "NATIONAL",      0.2,  "kg", 0.85, False),
    ("SNK-009", "Popcorn Sweet & Salty 100g",  "snacks",       "NATIONAL",      0.1,  "kg", 0.60, False),
    ("SNK-010", "Premium Hand-cooked Crisps 150g","snacks",    "PREMIUM",       0.15, "kg", 1.05, False),
]

# Target gross margin on cost by category (sets our base shelf price)
CATEGORY_MARGIN = {"cooking_oils": 0.32, "snacks": 0.40}

# True own-price elasticity used to GENERATE sales (hidden truth; agents never read it)
TRUE_ELASTICITY = {"cooking_oils": -1.5, "snacks": -2.5}
# Key value items shape price perception, so shoppers react more strongly to gaps on them
KVI_ELASTICITY_MULTIPLIER = 2.0

STORES = [  # (store_id, name, region, format, base daily units multiplier)
    ("ST-N01", "Leeds Superstore",      "North",    "SUPERSTORE",  1.6),
    ("ST-M01", "Birmingham Supermarket", "Midlands", "SUPERMARKET", 1.0),
    ("ST-S01", "Brighton Express",       "South",    "CONVENIENCE", 0.5),
]

COMPETITORS = [  # (competitor_id, name, type, typical price ratio vs us)
    ("DISC", "ValueMart (discounter)",  "DISCOUNTER", 0.95),
    ("MAIN", "FreshCo (mainstream)",    "MAINSTREAM", 1.01),
]

# Competitor sometimes sells a different pack size of the matched product
# (forces unit-price normalisation): sku -> {competitor: pack_size}
COMPETITOR_PACK_OVERRIDES = {
    "OIL-002": {"DISC": 1.8},
    "SNK-006": {"MAIN": 0.3},
    "SNK-001": {"DISC": 0.12},
}

# Injected, persistent price moves (the "real undercuts" the agent should find).
# day_index counts from the first history day (0 .. HISTORY_DAYS-1).
SHOCKS = [
    {"competitor": "DISC", "sku": "OIL-001", "start_day": 44, "change_pct": -8.0},
    {"competitor": "DISC", "sku": "SNK-004", "start_day": 48, "change_pct": -10.0},
    {"competitor": "MAIN", "sku": "OIL-006", "start_day": 50, "change_pct": -7.0},
    {"competitor": "DISC", "sku": "SNK-006", "start_day": 41, "change_pct": -6.0},
]
# Short promos (2 days) — gaps that should NOT count as persistent
SHORT_PROMOS = [
    {"competitor": "MAIN", "sku": "SNK-002", "start_day": 53, "days": 2, "change_pct": -20.0},
    {"competitor": "DISC", "sku": "OIL-004", "start_day": 30, "days": 2, "change_pct": -15.0},
]

BASE_DAILY_UNITS = {"cooking_oils": 14.0, "snacks": 22.0}   # per standard store at price parity
REORDER_POINT_DAYS = 4       # replenish when cover falls below this
ORDER_UP_TO_DAYS = 12        # order up to this many days of cover
REPLENISH_LEAD_DAYS = 2
