"""Pure commodity market quote validation, normalization, FX & signal engine (Phase 3A/3C).

Rules:
- All money, FX, and unit conversions use exact Decimal arithmetic.
- Mass-to-volume or volume-to-mass conversion REQUIRES an explicit positive density_kg_per_l.
- Missing FX evidence for a non-GBP currency returns an error (never assumes rate=1).
- Never treats missing observations as zero-price rows.
"""
from datetime import date, datetime
from decimal import Decimal, ROUND_HALF_UP
import hashlib
import json
from statistics import median

from contracts.commodity import (
    CommodityQuoteStatus,
    CommoditySignal,
    FxQuote,
    MarketQuote,
    MarketSignalType,
    NormalizedQuote,
)

MARKET_ENGINE_VERSION = "comm-mkt@1.0.0"
NORM_VERSION = "norm@1.0.0"

_MASS_TO_KG: dict[str, Decimal] = {
    "tonne": Decimal("1000"),
    "mt": Decimal("1000"),
    "kg": Decimal("1"),
    "g": Decimal("0.001"),
}
_VOL_TO_L: dict[str, Decimal] = {
    "kl": Decimal("1000"),
    "l": Decimal("1"),
    "litre": Decimal("1"),
    "liter": Decimal("1"),
    "ml": Decimal("0.001"),
}


class CommodityNormalizationError(ValueError):
    """Raised when unit or currency normalization cannot be completed safely."""

    def __init__(self, message: str, reason_code: str):
        super().__init__(message)
        self.reason_code = reason_code


def compute_quote_fingerprint(quote: MarketQuote) -> str:
    payload = {
        "source_obs_id": quote.source_obs_id,
        "commodity_id": quote.commodity_id,
        "market": quote.market,
        "grade": quote.grade,
        "quote_type": quote.quote_type,
        "price": format(quote.price.normalize(), "f") if quote.price.is_finite() else str(quote.price),
        "currency": quote.currency,
        "unit": quote.unit.lower(),
        "effective_at": quote.effective_at.isoformat(),
        "published_at": quote.published_at.isoformat(),
        "source_revision": quote.source_revision,
        "source_id": quote.source_id,
    }
    return hashlib.sha256(json.dumps(payload, sort_keys=True, separators=(",", ":")).encode("utf-8")).hexdigest()


def validate_quote(
    quote: MarketQuote,
    *,
    as_of_date: date | None = None,
    stale_max_age_days: int = 7,
    prior_valid_price: Decimal | None = None,
    extreme_jump_pct: Decimal = Decimal("40.0"),
    supported_currencies: frozenset[str] = frozenset({"GBP", "USD", "EUR"}),
) -> MarketQuote:
    """Validate a raw MarketQuote and quarantine invalid rows with explicit reason codes."""
    reasons: list[str] = []
    if not quote.price.is_finite() or quote.price <= Decimal("0"):
        reasons.append("NON_POSITIVE_OR_NON_FINITE_PRICE")
    if quote.currency not in supported_currencies:
        reasons.append(f"UNSUPPORTED_CURRENCY:{quote.currency}")
    u = quote.unit.strip().lower()
    if u not in _MASS_TO_KG and u not in _VOL_TO_L and u not in ("kwh", "unit"):
        reasons.append(f"UNSUPPORTED_UNIT:{quote.unit}")
    if quote.published_at < quote.effective_at:
        reasons.append("PUBLISHED_BEFORE_EFFECTIVE")
    if quote.ingested_at < quote.published_at:
        reasons.append("INGESTED_BEFORE_PUBLISHED")
    if prior_valid_price is not None and prior_valid_price > Decimal("0") and quote.price > Decimal("0"):
        jump_pct = abs(quote.price - prior_valid_price) / prior_valid_price * Decimal("100")
        if jump_pct > extreme_jump_pct:
            reasons.append("EXTREME_PRICE_JUMP_REVIEW")

    status = CommodityQuoteStatus.QUARANTINED if reasons else CommodityQuoteStatus.VALID
    if not reasons and as_of_date is not None:
        age = (as_of_date - quote.effective_at.date()).days
        if age > stale_max_age_days:
            status = CommodityQuoteStatus.STALE
            reasons.append(f"STALE_QUOTE_AGE_{age}D")

    fp = compute_quote_fingerprint(quote)
    return quote.model_copy(update={
        "status": status,
        "quarantine_reasons": tuple(reasons),
        "content_fingerprint": fp,
    })


def select_as_of_fx(
    fx_quotes: list[FxQuote],
    *,
    base_currency: str,
    quote_currency: str = "GBP",
    effective_date: date,
    knowledge_cutoff: datetime | None = None,
) -> FxQuote | None:
    """Return latest eligible FX quote on or before `effective_date` (zero future leakage)."""
    eligible = [
        fx for fx in fx_quotes
        if fx.base_currency == base_currency
        and fx.quote_currency == quote_currency
        and fx.effective_date <= effective_date
        and (knowledge_cutoff is None or fx.available_at <= knowledge_cutoff)
    ]
    if not eligible:
        return None
    return sorted(eligible, key=lambda x: (x.effective_date, x.available_at, str(x.fx_quote_id)), reverse=True)[0]


def normalize_quote(
    quote: MarketQuote,
    *,
    canonical_unit: str,
    fx_quotes: list[FxQuote] | None = None,
    density_kg_per_l: Decimal | None = None,
    knowledge_cutoff: datetime | None = None,
) -> NormalizedQuote:
    """Convert quote to GBP per `canonical_unit` using exact Decimal arithmetic."""
    if quote.status == CommodityQuoteStatus.QUARANTINED:
        raise CommodityNormalizationError(
            f"cannot normalize quarantined quote {quote.quote_id}", "QUARANTINED_QUOTE"
        )
    if quote.price <= Decimal("0"):
        raise CommodityNormalizationError("quote price must be > 0", "NON_POSITIVE_PRICE")

    src_u = quote.unit.strip().lower()
    dst_u = canonical_unit.strip().lower()

    # 1. Currency conversion -> GBP
    fx_id = None
    if quote.currency == "GBP":
        fx_rate = Decimal("1")
        price_gbp = quote.price
    else:
        fx = select_as_of_fx(
            fx_quotes or [],
            base_currency=quote.currency,
            quote_currency="GBP",
            effective_date=quote.effective_at.date(),
            knowledge_cutoff=knowledge_cutoff,
        )
        if fx is None:
            raise CommodityNormalizationError(
                f"missing as-of FX quote for {quote.currency}->GBP on {quote.effective_at.date()}",
                "MISSING_FX_EVIDENCE",
            )
        fx_id = fx.fx_quote_id
        fx_rate = fx.rate
        price_gbp = quote.price * fx_rate

    # 2. Unit conversion -> canonical_unit (price per src_u -> price per dst_u)
    density_used: Decimal | None = None
    if src_u == dst_u:
        unit_factor = Decimal("1")
        method = "DIRECT"
    elif src_u in _MASS_TO_KG and dst_u in _MASS_TO_KG:
        # price per dst_u = price per src_u * (kg_per_dst / kg_per_src)
        unit_factor = _MASS_TO_KG[dst_u] / _MASS_TO_KG[src_u]
        method = "MASS_TO_MASS"
    elif src_u in _VOL_TO_L and dst_u in _VOL_TO_L:
        unit_factor = _VOL_TO_L[dst_u] / _VOL_TO_L[src_u]
        method = "VOL_TO_VOL"
    elif src_u in _MASS_TO_KG and dst_u in _VOL_TO_L:
        if density_kg_per_l is None or density_kg_per_l <= Decimal("0"):
            raise CommodityNormalizationError(
                f"mass-to-volume conversion ({src_u}->{dst_u}) requires positive density_kg_per_l",
                "MISSING_DENSITY_ASSUMPTION",
            )
        density_used = density_kg_per_l
        # price/L = (price/kg) * (kg/L)
        kg_per_src = _MASS_TO_KG[src_u]
        price_per_kg = price_gbp / kg_per_src
        price_gbp = price_per_kg * density_kg_per_l * _VOL_TO_L[dst_u]
        unit_factor = Decimal("1")
        method = "MASS_TO_VOL_DENSITY"
    elif src_u in _VOL_TO_L and dst_u in _MASS_TO_KG:
        if density_kg_per_l is None or density_kg_per_l <= Decimal("0"):
            raise CommodityNormalizationError(
                f"volume-to-mass conversion ({src_u}->{dst_u}) requires positive density_kg_per_l",
                "MISSING_DENSITY_ASSUMPTION",
            )
        density_used = density_kg_per_l
        # price/kg = (price/L) / (kg/L)
        l_per_src = _VOL_TO_L[src_u]
        price_per_l = price_gbp / l_per_src
        price_gbp = (price_per_l / density_kg_per_l) * _MASS_TO_KG[dst_u]
        unit_factor = Decimal("1")
        method = "VOL_TO_MASS_DENSITY"
    else:
        raise CommodityNormalizationError(
            f"unsupported unit conversion {src_u}->{dst_u}",
            "UNSUPPORTED_UNIT_CONVERSION",
        )

    norm_price = (price_gbp * unit_factor).quantize(Decimal("0.0001"), rounding=ROUND_HALF_UP)
    return NormalizedQuote(
        quote_id=quote.quote_id,
        commodity_id=quote.commodity_id,
        effective_date=quote.effective_at.date(),
        original_price=quote.price,
        original_currency=quote.currency,
        original_unit=src_u,
        normalized_price_gbp=norm_price,
        canonical_unit=dst_u,
        fx_quote_id=fx_id,
        fx_rate_applied=fx_rate,
        density_applied=density_used,
        conversion_method=method,
        conversion_version=NORM_VERSION,
    )


def _q4(v: Decimal) -> Decimal:
    return v.quantize(Decimal("0.0001"), rounding=ROUND_HALF_UP)


def compute_market_signal(
    *,
    commodity_id: str,
    quotes: list[NormalizedQuote],
    as_of_date: date,
    sustained_move_pct: Decimal = Decimal("5.0"),
    shock_zscore: Decimal = Decimal("3.0"),
    stale_max_age_days: int = 7,
    ewma_alpha: Decimal = Decimal("0.25"),
) -> CommoditySignal:
    """Compute deterministic market signal metrics on valid observations <= as_of_date."""
    eligible = sorted(
        [q for q in quotes if q.commodity_id == commodity_id and q.effective_date <= as_of_date],
        key=lambda x: (x.effective_date, str(x.quote_id)),
    )
    if not eligible:
        return CommoditySignal(
            commodity_id=commodity_id,
            as_of_date=as_of_date,
            signal_type=MarketSignalType.INSUFFICIENT_DATA,
            obs_count=0,
            is_stale=True,
            warnings=("NO_ELIGIBLE_QUOTES",),
        )

    prices = [q.normalized_price_gbp for q in eligible]
    latest = eligible[-1]
    latest_p = prices[-1]
    days_since = (as_of_date - latest.effective_date).days
    is_stale = days_since > stale_max_age_days
    warnings: list[str] = []
    if is_stale:
        warnings.append(f"STALE_MARKET_DATA_{days_since}D")

    daily_chg: Decimal | None = None
    if len(prices) >= 2 and prices[-2] > Decimal("0"):
        daily_chg = _q4((latest_p - prices[-2]) / prices[-2] * Decimal("100"))

    weekly_chg: Decimal | None = None
    if len(prices) >= 6 and prices[-6] > Decimal("0"):
        weekly_chg = _q4((latest_p - prices[-6]) / prices[-6] * Decimal("100"))
    elif len(prices) >= 2 and prices[0] > Decimal("0"):
        weekly_chg = _q4((latest_p - prices[0]) / prices[0] * Decimal("100"))

    def _ma(n: int) -> Decimal | None:
        if len(prices) < n:
            return None
        return _q4(sum(prices[-n:], Decimal("0")) / Decimal(n))

    ma7 = _ma(7)
    ma14 = _ma(14)
    ma28 = _ma(28)

    ewma = prices[0]
    one_m_a = Decimal("1") - ewma_alpha
    for p in prices[1:]:
        ewma = ewma_alpha * p + one_m_a * ewma
    ewma = _q4(ewma)

    med_val = Decimal(str(median([float(p) for p in prices])))
    abs_devs = [abs(p - med_val) for p in prices]
    mad_val = _q4(Decimal(str(median([float(d) for d in abs_devs]))))

    # Simple sample std dev as volatility (using Decimal sqrt)
    vol: Decimal | None = None
    if len(prices) >= 2:
        mean_p = sum(prices, Decimal("0")) / Decimal(len(prices))
        var = sum(((p - mean_p) ** 2 for p in prices), Decimal("0")) / Decimal(len(prices) - 1)
        vol = _q4(var.sqrt())

    # Simple linear slope across index 0..n-1
    slope: Decimal | None = None
    if len(prices) >= 2:
        n = Decimal(len(prices))
        sx = n * (n - 1) / Decimal("2")
        sy = sum(prices, Decimal("0"))
        sxy = sum((Decimal(i) * prices[i] for i in range(len(prices))), Decimal("0"))
        sxx = sum((Decimal(i) * Decimal(i) for i in range(len(prices))), Decimal("0"))
        denom = n * sxx - sx * sx
        if denom != Decimal("0"):
            slope = _q4((n * sxy - sx * sy) / denom)

    # Classify signal
    sig = MarketSignalType.STABLE
    if len(prices) >= 5 and mad_val > Decimal("0"):
        robust_sigma = mad_val * Decimal("1.4826")
        if robust_sigma > Decimal("0") and abs(latest_p - med_val) / robust_sigma >= shock_zscore:
            sig = MarketSignalType.SUDDEN_PRICE_SHOCK
    if sig == MarketSignalType.STABLE and weekly_chg is not None:
        if weekly_chg <= -sustained_move_pct:
            sig = MarketSignalType.SUSTAINED_DECLINE
        elif weekly_chg >= sustained_move_pct:
            sig = MarketSignalType.SUSTAINED_INCREASE

    return CommoditySignal(
        commodity_id=commodity_id,
        as_of_date=as_of_date,
        latest_price_gbp=latest_p,
        daily_change_pct=daily_chg,
        weekly_change_pct=weekly_chg,
        ma_7d=ma7,
        ma_14d=ma14,
        ma_28d=ma28,
        ewma=ewma,
        volatility=vol,
        median=_q4(med_val),
        mad=mad_val,
        trend_slope=slope,
        signal_type=sig,
        obs_count=len(eligible),
        days_since_last_obs=days_since,
        is_stale=is_stale,
        warnings=tuple(warnings),
    )
