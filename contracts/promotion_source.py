"""Shared, typed, versioned financial source-input contract with exact reconciliation (R3B.1V2, A1-A3).

Enforces:
- A3: Bounded DB-compatible numeric domain (NUMERIC(14,4)) BEFORE Decimal.quantize so extreme
      inputs like 1e50 never raise uncaught decimal.InvalidOperation; field-specific precision
      (promo_price <= 2dp; regular_price/unit_cost/funding_per_unit/funding_cap <= 4dp).
- A2: Exact supplier funding reconciliation via engines.promotion.compute_funding_applied.
- A1: Exact candidate economic reconciliation via engines.promotion.evaluate_promotion_economics.
"""
from __future__ import annotations

from dataclasses import dataclass
from decimal import Decimal, InvalidOperation, ROUND_HALF_UP
import re
from typing import Any

from contracts.promotion import FundingTerms, PromotionEconomics

SOURCE_INPUTS_VERSION = "source_inputs_v1"
_SUPPORTED_CURRENCIES = frozenset({"GBP"})
_ISO_CURRENCY_RE = re.compile(r"^[A-Z]{3}$")
_Q2 = Decimal("0.01")
_Q4 = Decimal("0.0001")
_ZERO = Decimal("0")
_MAX_MONEY_NUMERIC_12_4 = Decimal("99999999.9999")
_MAX_MONEY_NUMERIC_14_4 = Decimal("9999999999.9999")
_EXTREME_EXP_RE = re.compile(r"[eE]([+-]?\d+)")


def round_money_half_up(value: Decimal) -> Decimal:
    """Shared final monetary rounding rule matching engines/promotion.py (ROUND_HALF_UP to 2dp)."""
    return value.quantize(_Q2, rounding=ROUND_HALF_UP)


class SourceInputsValidationError(ValueError):
    """Structured validation error carrying a stable machine-readable code."""

    def __init__(self, code: str, message: str, *, reason_codes: list[str] | None = None) -> None:
        super().__init__(f"{code}: {message}")
        self.code = code
        self.message = message
        self.reason_codes = reason_codes or [code, "REGENERATION_OR_REFRESH_REQUIRED"]


@dataclass(frozen=True)
class ValidatedSourceInputs:
    version: str
    regular_price: Decimal
    promo_price: Decimal
    unit_cost: Decimal
    currency: str
    funding_verified: bool
    funding_id: str | None
    funding_per_unit: Decimal
    funding_cap: Decimal | None

    def to_funding_terms(self) -> FundingTerms:
        return FundingTerms(
            funding_id=self.funding_id,
            per_unit_funding=self.funding_per_unit,
            cap_amount=self.funding_cap,
            verified=self.funding_verified,
            currency=self.currency,
        )

    def to_canonical_dict(self) -> dict[str, Any]:
        return {
            "source_inputs_version": self.version,
            "regular_price": str(self.regular_price.quantize(_Q4)),
            "promo_price": str(self.promo_price.quantize(_Q4)),
            "unit_cost": str(self.unit_cost.quantize(_Q4)),
            "currency": self.currency,
            "funding_verified": self.funding_verified,
            "funding_id": self.funding_id,
            "funding_per_unit": str(self.funding_per_unit.quantize(_Q4)),
            "funding_cap": str(self.funding_cap.quantize(_Q4)) if self.funding_cap is not None else None,
        }


def _parse_money(
    value: Any,
    field: str,
    *,
    max_dp: int = 4,
    max_value: Decimal = _MAX_MONEY_NUMERIC_14_4,
    allow_none: bool = False,
    allow_zero: bool = True,
) -> Decimal | None:
    if value is None:
        if allow_none:
            return None
        raise SourceInputsValidationError("INVALID_SOURCE_INPUTS", f"{field} is required")
    if isinstance(value, bool):
        raise SourceInputsValidationError("INVALID_SOURCE_INPUTS", f"{field} cannot be boolean")
    if isinstance(value, (Decimal, int, str, float)):
        raw = str(value).strip()
    else:
        raise SourceInputsValidationError("INVALID_SOURCE_INPUTS", f"{field} has unsupported type {type(value).__name__}")
    if not raw:
        raise SourceInputsValidationError("INVALID_SOURCE_INPUTS", f"{field} cannot be empty")
    # Guard against extreme scientific-notation exponents before Decimal operations
    exp_m = _EXTREME_EXP_RE.search(raw)
    if exp_m:
        try:
            exp_val = int(exp_m.group(1))
        except ValueError as exc:
            raise SourceInputsValidationError("INVALID_SOURCE_INPUTS", f"{field}={value!r} has invalid exponent") from exc
        if abs(exp_val) > 12:
            raise SourceInputsValidationError(
                "MONETARY_VALUE_OUT_OF_RANGE",
                f"{field}={value!r} exceeds supported NUMERIC(14,4) domain",
            )
    try:
        dec = Decimal(raw)
    except (InvalidOperation, ValueError) as exc:
        raise SourceInputsValidationError("INVALID_SOURCE_INPUTS", f"{field}={value!r} is not a valid decimal") from exc
    if not dec.is_finite():
        raise SourceInputsValidationError("INVALID_SOURCE_INPUTS", f"{field}={value!r} must be finite")
    if dec < _ZERO:
        raise SourceInputsValidationError("INVALID_SOURCE_INPUTS", f"{field}={value!r} cannot be negative")
    if not allow_zero and dec == _ZERO:
        raise SourceInputsValidationError("INVALID_SOURCE_INPUTS", f"{field}={value!r} must be strictly positive")
    if dec > max_value:
        raise SourceInputsValidationError(
            "MONETARY_VALUE_OUT_OF_RANGE",
            f"{field}={value!r} exceeds supported maximum {max_value}",
        )
    # Check significant fractional digits safely after bounds guard
    norm = dec.normalize()
    try:
        if norm.as_tuple().exponent < -max_dp:
            raise SourceInputsValidationError(
                "UNSUPPORTED_MONETARY_PRECISION",
                f"{field}={value!r} exceeds {max_dp} decimal places",
            )
        return dec.quantize(_Q4)
    except InvalidOperation as exc:
        raise SourceInputsValidationError(
            "MONETARY_VALUE_OUT_OF_RANGE",
            f"{field}={value!r} cannot be quantized to NUMERIC(14,4)",
        ) from exc


def validate_financial_source_inputs(
    src_in: Any,
    *,
    expected_currency: str | None = None,
    expected_regular_price: Decimal | None = None,
    expected_promo_price: Decimal | None = None,
    expected_funding_applied: Decimal | None = None,
    expected_fulfilled_units: int | None = None,
    is_historical: bool = False,
) -> ValidatedSourceInputs:
    """Validate exact financial source inputs against precision, domain, consistency, and funding rules."""
    if not isinstance(src_in, dict) or not src_in:
        code = "LEGACY_SOURCE_INPUTS_UNVERIFIABLE" if is_historical else "INVALID_SOURCE_INPUTS"
        raise SourceInputsValidationError(
            code,
            "source_inputs_json is missing or empty; regeneration required",
            reason_codes=[code, "REGENERATION_OR_REFRESH_REQUIRED"],
        )

    raw_ver = src_in.get("source_inputs_version")
    if raw_ver is None:
        version = SOURCE_INPUTS_VERSION
    else:
        if not isinstance(raw_ver, str) or raw_ver.strip() != SOURCE_INPUTS_VERSION:
            raise SourceInputsValidationError(
                "UNSUPPORTED_SOURCE_INPUTS_VERSION",
                f"unsupported source_inputs_version={raw_ver!r}; expected {SOURCE_INPUTS_VERSION!r}",
            )
        version = SOURCE_INPUTS_VERSION

    raw_cur = src_in.get("currency")
    if not isinstance(raw_cur, str) or not _ISO_CURRENCY_RE.match(raw_cur.strip()):
        raise SourceInputsValidationError("INVALID_SOURCE_INPUTS", f"invalid currency={raw_cur!r}")
    currency = raw_cur.strip()
    if currency not in _SUPPORTED_CURRENCIES:
        raise SourceInputsValidationError("UNSUPPORTED_CURRENCY", f"unsupported currency={currency!r}")
    if expected_currency is not None and currency != str(expected_currency).strip():
        raise SourceInputsValidationError(
            "STALE_CURRENCY_MISMATCH",
            f"source_inputs currency {currency} != expected currency {expected_currency}",
        )

    # A3 / D04: Field-specific precision & SQL NUMERIC limits:
    # - facts.our_price.price is NUMERIC(12,2) -> max 9999999999.99, max 2dp (rejects 10.004 / 10.005!)
    # - core.product.cost is NUMERIC(12,4) -> max 99999999.9999
    # - promo_price is max 2dp within NUMERIC(14,4)
    # - funding_per_unit is NUMERIC(12,4) -> max 99999999.9999
    # - funding_cap is NUMERIC(14,4) -> max 9999999999.9999
    reg_price = _parse_money(
        src_in.get("regular_price"),
        "regular_price",
        max_dp=2,
        max_value=Decimal("9999999999.99"),
        allow_zero=False,
    )
    promo_price = _parse_money(
        src_in.get("promo_price"),
        "promo_price",
        max_dp=2,
        max_value=_MAX_MONEY_NUMERIC_14_4,
        allow_zero=False,
    )
    unit_cost = _parse_money(src_in.get("unit_cost"), "unit_cost", max_dp=4, max_value=_MAX_MONEY_NUMERIC_12_4)
    assert reg_price is not None and promo_price is not None and unit_cost is not None

    if expected_regular_price is not None:
        exp_reg = _parse_money(expected_regular_price, "expected_regular_price", max_dp=4)
        assert exp_reg is not None
        if reg_price.quantize(_Q2) != exp_reg.quantize(_Q2):
            raise SourceInputsValidationError(
                "SOURCE_INPUTS_ECONOMICS_MISMATCH",
                f"source_inputs regular_price {reg_price} != recommendation regular_price {exp_reg}",
            )
    if expected_promo_price is not None:
        exp_promo = _parse_money(expected_promo_price, "expected_promo_price", max_dp=2)
        assert exp_promo is not None
        if promo_price != exp_promo:
            raise SourceInputsValidationError(
                "SOURCE_INPUTS_ECONOMICS_MISMATCH",
                f"source_inputs promo_price {promo_price} != recommendation promo_price {exp_promo}",
            )

    raw_fid = src_in.get("funding_id")
    if raw_fid is not None:
        if not isinstance(raw_fid, str) or not raw_fid.strip():
            raise SourceInputsValidationError("INCONSISTENT_FUNDING_EVIDENCE", f"invalid funding_id={raw_fid!r}")
        funding_id: str | None = raw_fid.strip()
    else:
        funding_id = None

    raw_fver = src_in.get("funding_verified")
    if raw_fver is None:
        funding_verified = funding_id is not None
    elif isinstance(raw_fver, bool):
        funding_verified = raw_fver
    else:
        raise SourceInputsValidationError("INCONSISTENT_FUNDING_EVIDENCE", "funding_verified must be boolean")

    raw_fpu = src_in.get("funding_per_unit") if "funding_per_unit" in src_in else src_in.get("per_unit_funding")
    # promotion.funding_term.per_unit_funding is NUMERIC(12,4) -> max 99999999.9999
    funding_per_unit = _parse_money(raw_fpu, "funding_per_unit", max_dp=4, max_value=_MAX_MONEY_NUMERIC_12_4, allow_none=True)
    if funding_per_unit is None:
        funding_per_unit = _ZERO.quantize(_Q4)

    raw_fcap = src_in.get("funding_cap") if "funding_cap" in src_in else src_in.get("funding_cap_amount")
    funding_cap = _parse_money(raw_fcap, "funding_cap", max_dp=4, allow_none=True)

    if funding_verified and funding_id is None:
        raise SourceInputsValidationError(
            "INCONSISTENT_FUNDING_EVIDENCE",
            "funding_verified=True requires a non-empty funding_id",
        )
    if funding_id is not None and not funding_verified:
        raise SourceInputsValidationError(
            "INCONSISTENT_FUNDING_EVIDENCE",
            "funding_id supplied while funding_verified=False",
        )
    if funding_per_unit > _ZERO and not funding_verified:
        raise SourceInputsValidationError(
            "INCONSISTENT_FUNDING_EVIDENCE",
            "positive funding_per_unit requires verified funding",
        )
    if funding_cap is not None and funding_id is None:
        raise SourceInputsValidationError(
            "INCONSISTENT_FUNDING_EVIDENCE",
            "funding_cap supplied without a funding_id",
        )

    validated = ValidatedSourceInputs(
        version=version,
        regular_price=reg_price,
        promo_price=promo_price,
        unit_cost=unit_cost,
        currency=currency,
        funding_verified=funding_verified,
        funding_id=funding_id,
        funding_per_unit=funding_per_unit,
        funding_cap=funding_cap,
    )

    # A2: Reconcile supplier funding using the authoritative engine helper!
    if expected_funding_applied is not None:
        exp_f = _parse_money(expected_funding_applied, "expected_funding_applied", max_dp=4)
        assert exp_f is not None
        if expected_fulfilled_units is not None:
            from engines.promotion import compute_funding_applied

            recomputed_f = round_money_half_up(
                compute_funding_applied(
                    validated.to_funding_terms(),
                    int(expected_fulfilled_units),
                    currency,
                )
            )
            exp_f_rounded = round_money_half_up(exp_f)
            if exp_f_rounded != recomputed_f:
                raise SourceInputsValidationError(
                    "INCONSISTENT_FUNDING_EVIDENCE",
                    f"claimed funding applied ({exp_f_rounded}) != authoritative entitled funding ({recomputed_f})",
                )
        elif exp_f > _ZERO and (not funding_verified or funding_id is None or funding_per_unit <= _ZERO):
            raise SourceInputsValidationError(
                "INCONSISTENT_FUNDING_EVIDENCE",
                f"material funding applied ({exp_f}) lacks complete verified funding evidence",
            )

    return validated


def reconcile_candidate_economics(
    src: ValidatedSourceInputs,
    econ: PromotionEconomics,
    *,
    conservative_demand_units: int | None = None,
    upside_demand_units: int | None = None,
) -> None:
    """A1/A2: Recompute expected, conservative, and upside economics from exact source inputs and assert match."""
    from engines.promotion import evaluate_promotion_economics

    recomputed = evaluate_promotion_economics(
        regular_price=src.regular_price,
        promo_price=src.promo_price,
        unit_cost=src.unit_cost,
        baseline_fulfilled_units=econ.baseline_fulfilled_units,
        expected_demand_units=econ.expected_demand_units,
        available_stock_units=econ.available_stock_units,
        incremental_fixed_cost=econ.incremental_fixed_cost,
        incremental_logistics_cost=econ.incremental_logistics_cost,
        cannibalization_cost=econ.cannibalization_cost,
        post_event_displacement_cost=econ.post_event_displacement_cost,
        evidenced_halo_benefit=econ.evidenced_halo_benefit,
        funding=src.to_funding_terms(),
        currency=src.currency,
        conservative_demand_units=conservative_demand_units,
        upside_demand_units=upside_demand_units,
    )
    checks = (
        ("fulfilled_units", recomputed.fulfilled_units, econ.fulfilled_units),
        ("unmet_demand_units", recomputed.unmet_demand_units, econ.unmet_demand_units),
        ("baseline_contribution", recomputed.baseline_contribution, econ.baseline_contribution),
        ("promo_revenue", recomputed.promo_revenue, econ.promo_revenue),
        ("variable_cogs", recomputed.variable_cogs, econ.variable_cogs),
        ("verified_funding_applied", recomputed.verified_funding_applied, econ.verified_funding_applied),
        ("net_contribution", recomputed.net_contribution, econ.net_contribution),
        ("delta_vs_baseline", recomputed.delta_vs_baseline, econ.delta_vs_baseline),
        ("conservative_delta", recomputed.conservative_delta, econ.conservative_delta),
        ("upside_delta", recomputed.upside_delta, econ.upside_delta),
        ("budget_exposure", recomputed.budget_exposure, econ.budget_exposure),
    )
    for field, exp_val, got_val in checks:
        if exp_val != got_val:
            raise SourceInputsValidationError(
                "SOURCE_INPUTS_ECONOMICS_MISMATCH",
                f"recomputed {field}={exp_val} != candidate {field}={got_val}",
            )
