"""Strict Exhaustive Business Case Contract Schema & Enforcer (UC4 Phase 5.1-R3C-R2 / R2-D01).

Rejects:
- missing contract file or invalid JSON
- duplicate JSON keys (including duplicate case IDs or duplicate fields)
- missing or incorrect SHA-256 digest
- missing OR unknown case IDs (must be exact set A..H)
- missing, unknown, null, or wrong-typed mandatory fields (disallows float; bool!=int)
"""
from __future__ import annotations

import hashlib
import json
import re
from pathlib import Path
from typing import Any

EXACT_CASE_IDS: tuple[str, ...] = ("A", "B", "C", "D", "E", "F", "G", "H")
KNOWN_AGENTS: frozenset[str] = frozenset({"competitive", "inventory", "commodity", "promotion", "commercial"})
DEC2_RE = re.compile(r"^-?\d+\.\d{2}$")
DEC4_RE = re.compile(r"^-?\d+\.\d{4}$")

MANDATORY_FINANCIAL_FIELDS: dict[str, dict[str, str]] = {
    "A": {
        "competitive_match_price": "dec2",
        "hold_fulfilled": "int",
        "hold_contrib": "dec2",
        "match_fulfilled": "int",
        "match_contrib": "dec2",
        "match_net_low": "dec2",
    },
    "B": {
        "b1_hold_fulfilled": "int",
        "b1_hold_contrib": "dec2",
        "b1_match_fulfilled": "int",
        "b1_match_contrib": "dec2",
        "b1_match_net_low": "dec2",
        "b2_base_winner": "str",
        "b2_resv_winner": "str",
        "b2_resv_usable_atp": "int",
    },
    "C": {
        "old_gbp_kg": "dec4",
        "new_gbp_kg": "dec4",
        "projected_unit_cost": "dec4",
        "hold_contrib": "dec2",
        "match_admissible": "bool",
    },
    "D": {
        "fulfilled_units": "int",
        "funding_applied": "dec2",
        "baseline_contribution": "dec2",
        "net_contribution": "dec2",
        "delta_vs_baseline": "dec2",
        "break_even_units": "int",
        "budget_exposure": "dec2",
    },
    "E": {
        "funded_net": "dec2",
        "funded_delta": "dec2",
        "funded_funding": "dec2",
        "unfunded_net": "dec2",
        "unfunded_delta": "dec2",
        "unfunded_funding": "dec2",
    },
    "F": {
        "competitive_match_price": "dec2",
        "projected_unit_cost": "dec4",
        "hold_contrib": "dec2",
        "hold_tx_fulfilled": "int",
        "hold_tx_net_low": "dec2",
        "hold_tx_net_high": "dec2",
        "match_tx_net_low": "dec2",
        "match_tx_net_high": "dec2",
    },
    "H": {
        "historical_v1_net": "dec2",
        "revised_v2_net": "dec2",
        "revised_v2_cost": "dec4",
    },
}


class ContractValidationError(ValueError):
    def __init__(self, code: str, message: str):
        super().__init__(f"{code}: {message}")
        self.code = code


def _no_dup_pairs_hook(pairs: list[tuple[str, Any]]) -> dict[str, Any]:
    obj: dict[str, Any] = {}
    for k, v in pairs:
        if k in obj:
            raise ContractValidationError("CONTRACT_DUPLICATE_KEY", f"duplicate JSON key {k!r}")
        obj[k] = v
    return obj


def compute_contract_digest(contract_without_digest: dict[str, Any]) -> str:
    return hashlib.sha256(json.dumps(contract_without_digest, indent=2).encode("utf-8")).hexdigest().upper()


def _check_typed_value(val: Any, expected_type: str, ctx: str) -> None:
    if val is None:
        raise ContractValidationError("CONTRACT_NULL_MANDATORY_FIELD", f"{ctx} cannot be null")
    if isinstance(val, float):
        raise ContractValidationError("CONTRACT_UNSUPPORTED_EXPECTATION_TYPE", f"{ctx} must not be float")
    if expected_type == "int":
        if isinstance(val, bool) or not isinstance(val, int):
            raise ContractValidationError("CONTRACT_WRONG_FIELD_TYPE", f"{ctx} expected int, got {type(val).__name__}")
    elif expected_type == "bool":
        if not isinstance(val, bool):
            raise ContractValidationError("CONTRACT_WRONG_FIELD_TYPE", f"{ctx} expected bool, got {type(val).__name__}")
    elif expected_type == "str":
        if not isinstance(val, str) or not val.strip():
            raise ContractValidationError("CONTRACT_WRONG_FIELD_TYPE", f"{ctx} expected non-empty str")
    elif expected_type == "dec2":
        if not isinstance(val, str) or not DEC2_RE.match(val):
            raise ContractValidationError("CONTRACT_WRONG_PRECISION", f"{ctx} expected 2dp Decimal string, got {val!r}")
    elif expected_type == "dec4":
        if not isinstance(val, str) or not DEC4_RE.match(val):
            raise ContractValidationError("CONTRACT_WRONG_PRECISION", f"{ctx} expected 4dp Decimal string, got {val!r}")


def load_and_validate_contract_v3(path: Path) -> dict[str, Any]:
    if not path.is_file():
        raise ContractValidationError("CONTRACT_MISSING", f"missing contract at {path}")
    try:
        data = json.loads(path.read_text(encoding="utf-8-sig"), object_pairs_hook=_no_dup_pairs_hook)
    except ContractValidationError:
        raise
    except Exception as exc:
        raise ContractValidationError("CONTRACT_INVALID_SCHEMA", f"invalid JSON: {exc}") from exc

    if not isinstance(data, dict):
        raise ContractValidationError("CONTRACT_INVALID_SCHEMA", "root must be an object")
    for req in ("contract_id", "version", "cases", "contract_sha256"):
        if req not in data or not data[req]:
            code = "CONTRACT_DIGEST_MISSING" if req == "contract_sha256" else "CONTRACT_INVALID_SCHEMA"
            raise ContractValidationError(code, f"missing {req!r}")

    saved = str(data["contract_sha256"]).strip().upper()
    calc = compute_contract_digest({k: v for k, v in data.items() if k != "contract_sha256"})
    if saved != calc:
        raise ContractValidationError("CONTRACT_DIGEST_MISMATCH", f"expected {saved}, computed {calc}")

    cases = data["cases"]
    if not isinstance(cases, dict):
        raise ContractValidationError("CONTRACT_INVALID_SCHEMA", "'cases' must be an object")
    unknown_cases = sorted(set(cases.keys()) - set(EXACT_CASE_IDS))
    if unknown_cases:
        raise ContractValidationError("CONTRACT_UNKNOWN_CASE", f"unknown case IDs: {unknown_cases}")
    missing_cases = [c for c in EXACT_CASE_IDS if c not in cases]
    if missing_cases:
        raise ContractValidationError("CONTRACT_CASE_MISSING", f"missing case IDs: {missing_cases}")

    for cid in EXACT_CASE_IDS:
        cobj = cases[cid]
        if not isinstance(cobj, dict):
            raise ContractValidationError("CONTRACT_INVALID_SCHEMA", f"case {cid} must be an object")
        agents = cobj.get("expected_agents")
        if not isinstance(agents, list) or not agents or any(a not in KNOWN_AGENTS for a in agents):
            raise ContractValidationError("CONTRACT_AGENTS_MISSING", f"case {cid} invalid expected_agents: {agents!r}")
        if cid in MANDATORY_FINANCIAL_FIELDS:
            fin = cobj.get("expected_financials")
            if not isinstance(fin, dict):
                raise ContractValidationError("CONTRACT_FINANCIALS_MISSING", f"case {cid} missing expected_financials")
            schema = MANDATORY_FINANCIAL_FIELDS[cid]
            unknown_f = sorted(set(fin.keys()) - set(schema.keys()))
            if unknown_f:
                raise ContractValidationError("CONTRACT_UNKNOWN_FINANCIAL_FIELD", f"case {cid} unknown financial fields: {unknown_f}")
            missing_f = [k for k in schema.keys() if k not in fin]
            if missing_f:
                raise ContractValidationError("CONTRACT_MISSING_FINANCIAL_FIELD", f"case {cid} missing financial fields: {missing_f}")
            for k, tname in schema.items():
                _check_typed_value(fin[k], tname, f"cases.{cid}.expected_financials.{k}")
    return data
