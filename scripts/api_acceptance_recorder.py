"""Strict non-defaulting acceptance check recorder, real reusable validators & OpenAPI schema validator (R3B.3V / R3B.4).

Every check is computed by a real reusable validator function from RAW observed inputs/states.
Both `scripts/run_api_acceptance.py` and `scripts/run_api_negative_acceptance.py` invoke these exact
same validators — negative controls never inject pre-built `ck_fail()` objects.
"""
from __future__ import annotations

from dataclasses import dataclass
from decimal import Decimal
from typing import Any, Literal

CheckStatus = Literal["PASS", "FAIL", "NOT_APPLICABLE", "NOT_EXECUTED"]
VALID_STATUSES = frozenset({"PASS", "FAIL", "NOT_APPLICABLE", "NOT_EXECUTED"})

MANDATORY_CHECK_NAMES = (
    "http_status_check",
    "media_type_check",
    "response_schema_check",
    "business_payload_check",
    "resource_identity_check",
    "database_effects_check",
    "financial_effects_check",
    "audit_effects_check",
    "event_effects_check",
    "authorization_check",
    "sensitive_disclosure_check",
)


@dataclass(frozen=True)
class CheckResult:
    status: CheckStatus
    reason: str = ""

    def __post_init__(self) -> None:
        if self.status not in VALID_STATUSES:
            raise ValueError(f"invalid check status: {self.status!r}")
        if self.status == "NOT_APPLICABLE" and not self.reason.strip():
            raise ValueError("NOT_APPLICABLE requires a meaningful non-empty reason")

    def to_dict(self) -> dict[str, str]:
        return {"status": self.status, "reason": self.reason}


def ck_pass(reason: str = "") -> CheckResult:
    return CheckResult("PASS", reason)


def ck_fail(reason: str) -> CheckResult:
    return CheckResult("FAIL", reason or "assertion failed")


def ck_na(reason: str) -> CheckResult:
    return CheckResult("NOT_APPLICABLE", reason)


def ck_unexec(reason: str = "not executed") -> CheckResult:
    return CheckResult("NOT_EXECUTED", reason)


# ---------------------------------------------------------------------------
# Reusable RAW-input validators (shared by live acceptance & negative suite)
# ---------------------------------------------------------------------------

def validate_decision_response_consistency(
    body: Any,
    *,
    expected_outcome: str,
    expected_resource_id: str | None = None,
) -> tuple[CheckResult, CheckResult]:
    """Validate status/decision/outcome agreement AND resource identity (closes A01, A08, A13)."""
    if not isinstance(body, dict):
        return ck_fail(f"decision response must be object, got {type(body).__name__}"), ck_fail("no resource object")

    # Collect EVERY present outcome-like field and forbid ANY internal contradiction!
    present: dict[str, str] = {}
    for key in ("status", "decision", "outcome"):
        if key in body and body[key] is not None:
            present[key] = str(body[key]).upper()

    if not present:
        biz_ck = ck_fail("decision response missing status/decision/outcome fields")
    else:
        distinct = set(present.values())
        if len(distinct) > 1:
            biz_ck = ck_fail(f"contradictory decision fields: {present}")
        else:
            only_val = next(iter(distinct))
            if only_val != expected_outcome.upper():
                biz_ck = ck_fail(f"expected outcome {expected_outcome}, got {only_val} ({present})")
            else:
                biz_ck = ck_pass(f"consistent outcome={only_val} across {sorted(present.keys())}")

    if expected_resource_id is None:
        id_ck = ck_na("no single resource ID expected")
    else:
        obs_id = body.get("recommendation_id") or body.get("id")
        if obs_id is None:
            id_ck = ck_fail(f"response missing resource ID; expected {expected_resource_id}")
        elif str(obs_id) != str(expected_resource_id):
            id_ck = ck_fail(f"resource ID mismatch: expected {expected_resource_id}, got {obs_id}")
        else:
            id_ck = ck_pass(f"matched resource_id={obs_id}")
    return biz_ck, id_ck


def validate_persisted_decision_effects(
    *,
    before_counts: dict[str, int] | None,
    after_counts: dict[str, int] | None,
    expected_outcome: str,
    observed_db_status: str | None,
    observed_db_decision_outcome: str | None,
    observed_actor: str | None,
    expected_actor: str | None,
    expected_reservation_status: str | None = None,
    observed_reservation_status: str | None = None,
    financial_commitment_ok: bool | None = None,
    financial_note: str = "",
    decision_count_key: str = "decision_rows",
    expected_decision_delta: int = 1,
    expected_audit_delta_min: int = 1,
    audit_chain_valid: bool | None = None,
    expected_outbox_delta_allowed: tuple[int, ...] = (1,),
    observed_outbox_entity_ids: list[str] | None = None,
    expected_resource_id: str | None = None,
) -> dict[str, CheckResult]:
    """Validate raw before/after DB, financial commitment, audit, and outbox effects (closes A02-A05, A10, A14-A16)."""
    if before_counts is None or after_counts is None:
        unex = ck_unexec("before/after database snapshot missing")
        return {
            "database_effects_check": unex,
            "financial_effects_check": unex,
            "audit_effects_check": unex,
            "event_effects_check": unex,
        }

    # DB state check (A02, A10, A14)
    dec_delta = after_counts.get(decision_count_key, 0) - before_counts.get(decision_count_key, 0)
    db_errs: list[str] = []
    if observed_db_status != expected_outcome:
        db_errs.append(f"db_status={observed_db_status!r} != {expected_outcome!r}")
    if observed_db_decision_outcome is not None and observed_db_decision_outcome != expected_outcome:
        db_errs.append(f"persisted_decision={observed_db_decision_outcome!r} != {expected_outcome!r}")
    if dec_delta != expected_decision_delta:
        db_errs.append(f"decision_delta={dec_delta} != {expected_decision_delta}")
    if expected_actor is not None and observed_actor != expected_actor:
        db_errs.append(f"actor={observed_actor!r} != {expected_actor!r}")
    if expected_reservation_status is not None and observed_reservation_status != expected_reservation_status:
        db_errs.append(f"reservation_status={observed_reservation_status!r} != {expected_reservation_status!r}")
    db_ck = ck_fail("; ".join(db_errs)) if db_errs else ck_pass(f"db={observed_db_status}, dec+{dec_delta}, res={observed_reservation_status}")

    # Financial commitment / effect check (A16)
    if financial_commitment_ok is None:
        fin_ck = ck_na(financial_note or "no financial commitment applicable to this action")
    elif financial_commitment_ok:
        fin_ck = ck_pass(financial_note or "financial commitment consistent with outcome")
    else:
        fin_ck = ck_fail(financial_note or "financial commitment inconsistent with outcome")

    # Audit check (A03)
    aud_delta = after_counts.get("audit_rows", 0) - before_counts.get("audit_rows", 0)
    if audit_chain_valid is None:
        aud_ck = ck_unexec("audit chain verification missing")
    elif aud_delta < expected_audit_delta_min:
        aud_ck = ck_fail(f"audit_delta={aud_delta} < expected minimum {expected_audit_delta_min}")
    elif not audit_chain_valid:
        aud_ck = ck_fail("audit hash chain invalid")
    else:
        aud_ck = ck_pass(f"audit+{aud_delta}, chain_valid=True")

    # Outbox event & entity identity check (A04, A05, A15)
    evt_delta = after_counts.get("outbox_rows", 0) - before_counts.get("outbox_rows", 0)
    if evt_delta not in expected_outbox_delta_allowed:
        evt_ck = ck_fail(f"outbox_delta={evt_delta} not in allowed {expected_outbox_delta_allowed}")
    elif evt_delta > 0 and expected_resource_id is not None:
        eids = [str(x) for x in (observed_outbox_entity_ids or [])]
        if not eids:
            evt_ck = ck_fail(f"outbox_delta={evt_delta} missing emitted aggregate_id verification")
        elif any(x != str(expected_resource_id) for x in eids):
            evt_ck = ck_fail(f"outbox aggregate_id mismatch: expected {expected_resource_id}, got {eids}")
        else:
            evt_ck = ck_pass(f"outbox+{evt_delta}, aggregate_id matched {expected_resource_id}")
    else:
        evt_ck = ck_pass(f"outbox+{evt_delta} in allowed {expected_outbox_delta_allowed}")

    return {
        "database_effects_check": db_ck,
        "financial_effects_check": fin_ck,
        "audit_effects_check": aud_ck,
        "event_effects_check": evt_ck,
    }


def validate_no_mutation_effects(
    *,
    before_counts: dict[str, int] | None,
    after_counts: dict[str, int] | None,
    label: str = "negative/denied request",
) -> dict[str, CheckResult]:
    """Verify zero DB, decision, audit, or outbox side effects on denied/invalid calls (closes A10)."""
    if before_counts is None or after_counts is None:
        unex = ck_unexec("before/after snapshot missing for negative check")
        return {"database_effects_check": unex, "audit_effects_check": unex, "event_effects_check": unex}
    diff = {k: (before_counts.get(k), after_counts.get(k)) for k in set(before_counts) | set(after_counts) if before_counts.get(k) != after_counts.get(k)}
    aud_diff = after_counts.get("audit_rows", 0) - before_counts.get("audit_rows", 0)
    evt_diff = after_counts.get("outbox_rows", 0) - before_counts.get("outbox_rows", 0)
    return {
        "database_effects_check": ck_fail(f"{label} mutated DB state: {diff}") if diff else ck_pass(f"0 DB mutation on {label}"),
        "audit_effects_check": ck_fail(f"{label} appended audit rows: +{aud_diff}") if aud_diff else ck_pass(f"0 audit delta on {label}"),
        "event_effects_check": ck_fail(f"{label} emitted outbox events: +{evt_diff}") if evt_diff else ck_pass(f"0 outbox delta on {label}"),
    }


def validate_financial_value(expected: Decimal | str | int, observed: Any, *, tolerance: Decimal = Decimal("0"), label: str = "") -> CheckResult:
    """Independent Decimal comparison (closes A09)."""
    try:
        e = Decimal(str(expected))
        o = Decimal(str(observed))
    except Exception as exc:
        return ck_fail(f"{label}: non-numeric value ({exc}) expected={expected!r} observed={observed!r}")
    if abs(e - o) <= tolerance:
        return ck_pass(f"{label}={o} matches {e} (tol={tolerance})")
    return ck_fail(f"{label}: expected {e}, observed {o} (diff={o - e})")


def validate_authorization_result(
    expected_status: int,
    observed_status: int,
    *,
    db_unchanged: bool = True,
    ghost_status: int | None = None,
    expected_ghost_status: int | None = None,
) -> CheckResult:
    """Strict authorization validator gated into final verdict (closes A11)."""
    errs: list[str] = []
    if observed_status != expected_status:
        errs.append(f"auth status expected {expected_status}, got {observed_status}")
    if not db_unchanged:
        errs.append("unauthorized request mutated database state")
    if expected_ghost_status is not None and ghost_status != expected_ghost_status:
        errs.append(f"ghost resource disclosure mismatch: expected {expected_ghost_status}, got {ghost_status}")
    return ck_fail("; ".join(errs)) if errs else ck_pass(f"auth status={observed_status}, db_unchanged={db_unchanged}")


def evaluate_case_status(checks: dict[str, CheckResult]) -> tuple[str, list[str]]:
    """Return ('PASS'|'FAIL', list_of_failing_check_names). Zero default-success tolerance."""
    failing: list[str] = []
    for name in MANDATORY_CHECK_NAMES:
        res = checks.get(name)
        if res is None:
            failing.append(f"{name}:MISSING")
        elif res.status in {"FAIL", "NOT_EXECUTED"}:
            failing.append(name)
    return ("PASS" if not failing else "FAIL"), failing


def resolve_ref(openapi: dict[str, Any], schema: dict[str, Any]) -> dict[str, Any]:
    seen: set[str] = set()
    cur = schema
    while "$ref" in cur:
        ref = str(cur["$ref"])
        if ref in seen or not ref.startswith("#/"):
            break
        seen.add(ref)
        node: Any = openapi
        for part in ref[2:].split("/"):
            node = node[part]
        cur = node
    return cur


def _type_matches(value: Any, expected_type: str) -> bool:
    if expected_type == "null":
        return value is None
    if expected_type == "boolean":
        return isinstance(value, bool)
    if expected_type == "integer":
        return isinstance(value, int) and not isinstance(value, bool)
    if expected_type == "number":
        return isinstance(value, (int, float)) and not isinstance(value, bool)
    if expected_type == "string":
        return isinstance(value, str)
    if expected_type == "array":
        return isinstance(value, list)
    if expected_type == "object":
        return isinstance(value, dict)
    return True


def validate_openapi_json_schema(
    openapi: dict[str, Any],
    schema: dict[str, Any] | None,
    payload: Any,
    *,
    path: str = "$",
) -> list[str]:
    """Validate live JSON `payload` against an OpenAPI 3.1 schema. Returns list of error strings."""
    if not schema:
        return [f"{path}: missing schema definition"]
    s = resolve_ref(openapi, schema)
    errors: list[str] = []
    if "const" in s and payload != s["const"]:
        return [f"{path}: expected const {s['const']!r}, got {payload!r}"]
    if "enum" in s and payload not in s["enum"]:
        return [f"{path}: value {payload!r} not in enum {s['enum']!r}"]
    if "anyOf" in s:
        branch_errs = []
        for sub in s["anyOf"]:
            errs = validate_openapi_json_schema(openapi, sub, payload, path=path)
            if not errs:
                return []
            branch_errs.append(errs[0])
        return [f"{path}: matched no anyOf branch ({'; '.join(branch_errs[:3])})"]
    if "allOf" in s:
        for sub in s["allOf"]:
            errors.extend(validate_openapi_json_schema(openapi, sub, payload, path=path))
        return errors
    exp_type = s.get("type")
    if isinstance(exp_type, list):
        if not any(_type_matches(payload, t) for t in exp_type):
            return [f"{path}: expected type in {exp_type}, got {type(payload).__name__}"]
    elif isinstance(exp_type, str):
        if not _type_matches(payload, exp_type):
            if s.get("nullable") and payload is None:
                return []
            return [f"{path}: expected type {exp_type}, got {type(payload).__name__}"]
    if isinstance(payload, dict):
        for key in s.get("required") or []:
            if key not in payload:
                errors.append(f"{path}.{key}: missing required property")
        for key, sub_schema in (s.get("properties") or {}).items():
            if key in payload:
                errors.extend(validate_openapi_json_schema(openapi, sub_schema, payload[key], path=f"{path}.{key}"))
    elif isinstance(payload, list) and "items" in s:
        for i, item in enumerate(payload[:50]):
            errors.extend(validate_openapi_json_schema(openapi, s["items"], item, path=f"{path}[{i}]"))
    return errors


def validate_error_response(status_code: int, payload: Any) -> list[str]:
    """Validate structured FastAPI error payload contract (status >= 400)."""
    if not isinstance(payload, dict):
        return [f"HTTP {status_code}: error body must be JSON object, got {type(payload).__name__}"]
    if "detail" not in payload:
        return [f"HTTP {status_code}: error body missing mandatory 'detail' field"]
    det = payload["detail"]
    if status_code == 422:
        if isinstance(det, list):
            if not det or not all(isinstance(x, dict) and "msg" in x and "loc" in x for x in det):
                return ["HTTP 422: validation detail entries missing 'loc'/'msg'"]
            return []
        return [] if isinstance(det, (str, dict)) else [f"HTTP 422: unexpected detail type {type(det).__name__}"]
    if isinstance(det, str):
        return [] if det.strip() else [f"HTTP {status_code}: blank error detail string"]
    if isinstance(det, dict):
        return [] if ("message" in det and isinstance(det["message"], str) and det["message"].strip()) else [f"HTTP {status_code}: dict error detail missing non-empty 'message'"]
    return [f"HTTP {status_code}: unexpected detail type {type(det).__name__}"]


def build_case_record(
    *,
    case_id: str,
    openapi_operation_id: str,
    test_label: str,
    method: str,
    path_template: str,
    resolved_fixture_identifier: str,
    business_domain: str,
    identity_role: str,
    preconditions: str,
    expected_http_status: int,
    observed_http_status: int,
    expected_business_result: str,
    observed_business_result: str,
    expected_resource_id: str | None,
    observed_resource_id: str | None,
    expected_state_transition: str,
    observed_state_transition: str,
    expected_financial_effects: str,
    observed_financial_effects: str,
    expected_audit_effects: str,
    observed_audit_effects: str,
    expected_event_effects: str,
    observed_event_effects: str,
    checks: dict[str, CheckResult],
    evidence_reference: str,
    openapi_operation_matched: bool,
) -> dict[str, Any]:
    status, failing = evaluate_case_status(checks)
    if not openapi_operation_matched:
        status = "FAIL"
        failing.append("openapi_operation_match")
    return {
        "case_id": case_id,
        "operation_id": openapi_operation_id,
        "test_label": test_label,
        "method": method,
        "path_template": path_template,
        "openapi_operation_matched": openapi_operation_matched,
        "resolved_fixture_identifier": resolved_fixture_identifier,
        "business_domain": business_domain,
        "identity_role": identity_role,
        "preconditions": preconditions,
        "expected_http_status": expected_http_status,
        "observed_http_status": observed_http_status,
        "expected_business_result": expected_business_result,
        "observed_business_result": observed_business_result,
        "expected_resource_id": expected_resource_id,
        "observed_resource_id": observed_resource_id,
        "expected_state_transition": expected_state_transition,
        "observed_state_transition": observed_state_transition,
        "expected_financial_effects": expected_financial_effects,
        "observed_financial_effects": observed_financial_effects,
        "expected_audit_effects": expected_audit_effects,
        "observed_audit_effects": observed_audit_effects,
        "expected_event_effects": expected_event_effects,
        "observed_event_effects": observed_event_effects,
        "checks": {k: checks[k].to_dict() for k in MANDATORY_CHECK_NAMES if k in checks},
        "failing_checks": failing,
        "status": status,
        "evidence_reference": evidence_reference,
    }
