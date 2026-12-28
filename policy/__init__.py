"""Business rules as versioned config (DP-1: policy decides). Edit the JSON, not code.

Provides `load_policy_snapshot()` to freeze and validate an immutable policy snapshot once
per agent cycle so mid-cycle file changes cannot affect outputs.
"""
import hashlib
import json
from copy import deepcopy
from dataclasses import dataclass
from decimal import Decimal, InvalidOperation
from functools import lru_cache
from pathlib import Path
from types import MappingProxyType
from typing import Any, Mapping

POLICY_DIR = Path(__file__).parent

_REQUIRED_COMPETITIVE_KEYS = (
    "version",
    "gap_threshold_pct",
    "persistence_min_days",
    "lookback_days",
    "sales_window_days",
    "horizon_days",
    "beat_pct",
    "margin_floor_pct",
    "max_price_step_pct",
    "recommendation_ttl_days",
    "hold_weekly_erosion_pct",
    "kvi_elasticity_multiplier",
    "kvi_halo_margin_per_extra_unit_gbp",
    "elasticity_prior",
    "monte_carlo",
)


def _freeze(value: Any) -> Any:
    if isinstance(value, Mapping):
        return MappingProxyType({k: _freeze(v) for k, v in value.items()})
    if isinstance(value, list):
        return tuple(_freeze(v) for v in value)
    return value


def _to_dec(val: Any, key: str) -> Decimal:
    try:
        d = Decimal(str(val))
    except (InvalidOperation, ValueError) as exc:
        raise ValueError(f"policy key {key!r} must be numeric, got {val!r}") from exc
    if not d.is_finite():
        raise ValueError(f"policy key {key!r} must be finite, got {val!r}")
    return d


def validate_competitive_policy(data: Mapping[str, Any]) -> None:
    missing = [k for k in _REQUIRED_COMPETITIVE_KEYS if k not in data]
    if missing:
        raise ValueError(f"competitive policy missing required keys: {missing}")
    if not isinstance(data["version"], str) or not data["version"].strip():
        raise ValueError("policy version must be a non-empty string")
    if _to_dec(data["gap_threshold_pct"], "gap_threshold_pct") < 0:
        raise ValueError("gap_threshold_pct must be >= 0")
    for int_key in ("persistence_min_days", "lookback_days", "sales_window_days",
                    "horizon_days", "recommendation_ttl_days"):
        v = data[int_key]
        if not isinstance(v, int) or isinstance(v, bool) or v < 1:
            raise ValueError(f"policy key {int_key!r} must be an integer >= 1")
    mf = _to_dec(data["margin_floor_pct"], "margin_floor_pct")
    if mf < 0 or mf >= 100:
        raise ValueError("margin_floor_pct must be in [0, 100)")
    ms = _to_dec(data["max_price_step_pct"], "max_price_step_pct")
    if ms < 0 or ms > 100:
        raise ValueError("max_price_step_pct must be in [0, 100]")
    er = _to_dec(data["hold_weekly_erosion_pct"], "hold_weekly_erosion_pct")
    if er < 0 or er >= 100:
        raise ValueError("hold_weekly_erosion_pct must be in [0, 100)")
    beat = _to_dec(data["beat_pct"], "beat_pct")
    if beat < 0 or beat >= 100:
        raise ValueError("beat_pct must be in [0, 100)")
    mult = _to_dec(data["kvi_elasticity_multiplier"], "kvi_elasticity_multiplier")
    if mult <= 0:
        raise ValueError("kvi_elasticity_multiplier must be > 0")
    halo = _to_dec(data["kvi_halo_margin_per_extra_unit_gbp"], "kvi_halo_margin_per_extra_unit_gbp")
    if halo < 0:
        raise ValueError("kvi_halo_margin_per_extra_unit_gbp must be >= 0")
    mc = data["monte_carlo"]
    if not isinstance(mc, Mapping) or int(mc.get("draws", 0)) < 1 or "seed" not in mc:
        raise ValueError("monte_carlo must specify draws >= 1 and seed")
    if not isinstance(data["elasticity_prior"], Mapping) or not data["elasticity_prior"]:
        raise ValueError("elasticity_prior must be a non-empty mapping")


@dataclass(frozen=True)
class PolicySnapshot:
    name: str
    version: str
    sha256: str
    raw_json: str
    data: Mapping[str, Any]

    def as_mutable_dict(self) -> dict[str, Any]:
        """Return a fresh mutable deep copy (never mutates the frozen snapshot)."""
        return json.loads(self.raw_json)


def snapshot_from_dict(name: str, data: Mapping[str, Any]) -> PolicySnapshot:
    """Build an immutable validated PolicySnapshot from an in-memory dict (useful for tests/sweeps)."""
    raw = json.dumps(deepcopy(dict(data)), sort_keys=True, separators=(",", ":"))
    parsed = json.loads(raw)
    if name == "competitive":
        validate_competitive_policy(parsed)
    sha = hashlib.sha256(raw.encode("utf-8")).hexdigest()
    return PolicySnapshot(
        name=name,
        version=str(parsed.get("version", "unknown")),
        sha256=sha,
        raw_json=raw,
        data=_freeze(parsed),
    )


def load_policy_snapshot(name: str, *, policy_dir: Path | None = None) -> PolicySnapshot:
    """Read, validate, and freeze policy/{name}.json directly from disk (never cached stale)."""
    path = (policy_dir or POLICY_DIR) / f"{name}.json"
    parsed = json.loads(path.read_text(encoding="utf-8"))
    return snapshot_from_dict(name, parsed)


@lru_cache
def load_policy(name: str) -> dict[str, Any]:
    """Legacy cached loader kept for backwards compatibility."""
    return json.loads((POLICY_DIR / f"{name}.json").read_text(encoding="utf-8"))
