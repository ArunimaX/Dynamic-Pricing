"""Strict Business Case Contract Loader & Enforcer (UC4 Phase 5.1-R3C-R1 / R3C-D03).

Rejects:
- missing contract file
- invalid JSON / duplicate JSON keys (e.g., duplicate business case ID)
- missing or incorrect SHA-256 digest
- missing mandatory case IDs (A..H)
- missing mandatory financial expectations or required participating agents
- unsupported expectation types
"""
from __future__ import annotations

import hashlib
import json
from pathlib import Path
from typing import Any

REQUIRED_CASE_IDS: tuple[str, ...] = ("A", "B", "C", "D", "E", "F", "G", "H")
KNOWN_AGENTS: frozenset[str] = frozenset({"competitive", "inventory", "commodity", "promotion", "commercial"})
ALLOWED_EXPECTATION_TYPES: tuple[type, ...] = (str, int, bool, list, dict, type(None))


class ContractValidationError(ValueError):
    """Raised on any missing, malformed, tampered, or incomplete business contract."""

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
    body = json.dumps(contract_without_digest, indent=2).encode("utf-8")
    return hashlib.sha256(body).hexdigest().upper()


def load_and_validate_contract(path: Path) -> dict[str, Any]:
    if not path.is_file():
        raise ContractValidationError("CONTRACT_MISSING", f"business contract not found at {path}")
    try:
        raw_text = path.read_text(encoding="utf-8-sig")
        data = json.loads(raw_text, object_pairs_hook=_no_dup_pairs_hook)
    except ContractValidationError:
        raise
    except Exception as exc:
        raise ContractValidationError("CONTRACT_INVALID_SCHEMA", f"invalid JSON: {exc}") from exc

    if not isinstance(data, dict):
        raise ContractValidationError("CONTRACT_INVALID_SCHEMA", "contract root must be a JSON object")

    for req_field in ("contract_id", "version", "cases", "contract_sha256"):
        if req_field not in data or not data[req_field]:
            code = "CONTRACT_DIGEST_MISSING" if req_field == "contract_sha256" else "CONTRACT_INVALID_SCHEMA"
            raise ContractValidationError(code, f"missing mandatory field {req_field!r}")

    saved_digest = str(data["contract_sha256"]).strip().upper()
    copy_no_digest = {k: v for k, v in data.items() if k != "contract_sha256"}
    calc_digest = compute_contract_digest(copy_no_digest)
    if saved_digest != calc_digest:
        raise ContractValidationError(
            "CONTRACT_DIGEST_MISMATCH",
            f"expected {saved_digest}, computed {calc_digest}",
        )

    cases = data["cases"]
    if not isinstance(cases, dict):
        raise ContractValidationError("CONTRACT_INVALID_SCHEMA", "'cases' must be an object")

    for cid in REQUIRED_CASE_IDS:
        if cid not in cases:
            raise ContractValidationError("CONTRACT_CASE_MISSING", f"missing required case {cid!r}")
        cobj = cases[cid]
        if not isinstance(cobj, dict):
            raise ContractValidationError("CONTRACT_INVALID_SCHEMA", f"case {cid!r} must be an object")
        agents = cobj.get("expected_agents")
        if not isinstance(agents, list) or not agents:
            raise ContractValidationError("CONTRACT_AGENTS_MISSING", f"case {cid!r} missing expected_agents")
        bad_agents = [a for a in agents if a not in KNOWN_AGENTS]
        if bad_agents:
            raise ContractValidationError("CONTRACT_INVALID_SCHEMA", f"case {cid!r} unknown agents {bad_agents}")
        if cid in ("A", "B", "C", "D", "E", "F"):
            fin = cobj.get("expected_financials")
            if not isinstance(fin, dict) or not fin:
                raise ContractValidationError("CONTRACT_FINANCIALS_MISSING", f"case {cid!r} missing expected_financials")
            for k, v in fin.items():
                if not isinstance(v, ALLOWED_EXPECTATION_TYPES) or isinstance(v, float):
                    raise ContractValidationError(
                        "CONTRACT_UNSUPPORTED_EXPECTATION_TYPE",
                        f"case {cid!r} financial {k!r} has unsupported type {type(v).__name__} (floats disallowed; use exact Decimal string)",
                    )
    return data
