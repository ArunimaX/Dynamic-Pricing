"""Shared deterministic reference fixture contract for UC4 Phase 5.1-R3B.2V3-A1.

This module contains ONLY pure input constants and reference identities — NEVER
production calculation logic or database calls. Both recovery population and
independent reconciliation read the same fixture contract so source, restore 1,
and restore 2 are validated identically against the same expected inputs.
"""
from __future__ import annotations

from datetime import UTC, date, datetime
from decimal import Decimal

WORLD_VERSION = "r3b2v-recov"
SCENARIO_ID = "baseline"
CATEGORY = "snacks"
STORE_ID = "S-R3B2V-01"
DONOR_LOCATION_ID = "WH-R3B2V-01"
CYCLE_ID = "CYC-R3B2V-DEC"
AS_OF_DATE = date(2026, 11, 29)
BUSINESS_NOW = datetime(2026, 11, 29, 12, 0, tzinfo=UTC)

SKU_APP = "R3B2V-SKU-APP"
SKU_PEND = "R3B2V-SKU-PEND"
SKU_REJ = "R3B2V-SKU-REJ"
SKU_EVT = "R3B2V-SKU-EVT"

# --- Section 3: Inventory reference inputs ---
INV_OPENING_BALANCE = 160
INV_SUPPLIER_RECEIPT = 40
INV_ACTIVE_RESERVATION = 20
INV_RELEASED_RESERVATION = 10
INV_SAFETY_STOCK = 20
INV_SHIPMENT_ORDERED_QTY = 100
INV_SHIPMENT_EXPECTED_QTY = 100
INV_SHIPMENT_RECEIVED_QTY = 40
INV_SHIPMENT_OUTSTANDING_QTY = 60
INV_EXPECTED_PHYSICAL = 200
INV_EXPECTED_RESERVED = 20
INV_EXPECTED_USABLE_ATP = 180
INV_EXPECTED_COMM_AVAIL = 160

# --- Section 4: Forecasting deterministic history & horizons ---
# 28-day repeating 7-day demand cycle (sum per week = 105, daily mean = 15.0)
FC_WEEKLY_PATTERN: tuple[int, ...] = (12, 14, 15, 16, 15, 18, 15)
FC_HISTORY_28D: tuple[float, ...] = tuple(float(x) for x in (FC_WEEKLY_PATTERN * 4))
FC_HORIZONS: tuple[int, ...] = (1, 7, 14, 28)
FC_EXPECTED_TOTAL_ROWS = sum(FC_HORIZONS)  # 50
FC_MODEL_ID = "seasonal_naive"
FC_LEAD_TIME_DAYS = 2
FC_REVIEW_PERIOD_DAYS = 7
FC_OPENING_STOCK = 500
FC_OPENING_RES = 0
FC_TARGET_CSL = Decimal("0.95")
FC_CASE_PACK_QTY = 10
FC_MOQ_QTY = 10

# --- Section 5: Commodity FX & exposure reference fixture ---
CMDT_USD_ID = "WHEAT-USD"
CMDT_USD_PRICE = Decimal("240.00")
CMDT_USD_TO_GBP_FX = Decimal("0.785000")
CMDT_USD_NORMALIZED_GBP = Decimal("188.4000")
CMDT_USD_EXPOSURE_TONNES = Decimal("0.0050")
CMDT_USD_MATERIAL_CONTRIB_GBP = Decimal("0.9420")
CMDT_USD_PASS_THROUGH = Decimal("0.5000")
CMDT_PREV_UNIT_COST = Decimal("6.0050")
CMDT_EXPOSURE_ID = "EXP-R3B2V-USD-1"
CMDT_CONTRACT_REF = "SUP-WHEAT-USD-2026"

CMDT_GBP_ID = "SUGAR-UK"
CMDT_GBP_PRICE = Decimal("310.00")

# --- Section 6: Commercial reference fixture ---
COMM_CURRENT_PRICE = Decimal("10.00")
COMM_MATCH_PRICE = Decimal("9.50")
COMM_UNIT_COST = Decimal("6.0050")
COMM_HOLD_DEMAND = 100
COMM_MATCH_DEMAND = 130
COMM_AVAILABLE_STOCK = 500
COMM_EXPECTED_HOLD_GROSS = Decimal("399.50")
COMM_EXPECTED_MATCH_GROSS = Decimal("454.35")
COMM_EXPECTED_GROSS_DIFF = Decimal("54.85")

# --- Section 7: Promotion reference fixture (R3B2V-SKU-APP) ---
PROMO_REGULAR_PRICE = Decimal("10.00")
PROMO_PRICE = Decimal("9.00")
PROMO_UNIT_COST = Decimal("6.0050")
PROMO_BASELINE_UNITS = 80
PROMO_DEMAND_UNITS = 150
PROMO_AVAILABLE_STOCK = 500
PROMO_FUNDING_PER_UNIT = Decimal("0.20")
PROMO_FUNDING_CAP = Decimal("50.00")
PROMO_FIXED_COST = Decimal("20.00")
PROMO_CYCLE_BUDGET_LIMIT = Decimal("2000.00")
PROMO_WINDOW_START = date(2026, 12, 1)
PROMO_WINDOW_END = date(2026, 12, 8)
PROMO_EXPECTED_FUNDING = Decimal("30.00")
PROMO_EXPECTED_BASELINE_CONTRIB = Decimal("319.60")
PROMO_EXPECTED_NET_CONTRIB = Decimal("459.25")
PROMO_EXPECTED_DELTA = Decimal("139.65")

# --- Section 8: Event lifecycle ---
OPS_OPERATOR_ID = "r3b2v.a1.ops"
OPS_OPERATOR_ROLE = "EVENT_OPERATOR"
PRICING_ACTOR = "r3b2v.a1.pricing.mgr"
