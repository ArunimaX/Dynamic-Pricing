"""Real raw-input negative acceptance controls A01-A16 + validator mutation testing (UC4 Phase 5.1-R3B.4).

Closes R3B.3V carry-forward defects 1A and 1B:
- Every control A01-A16 injects BAD RAW INPUTS or BAD RAW OBSERVED DB STATES into the REAL
  reusable validators in `scripts/api_acceptance_recorder.py` — NEVER manually assigns `ck_fail(...)`.
- Mutation-test phase replaces each real validator with an unconditional-success no-op stub and
  PROVES that the corresponding controls STOP catching (proving genuine validator coupling!).
- Supports `--inject-defect <ID>` for genuine subprocess nonzero CLI exit-code evidence.
"""
from __future__ import annotations

import argparse
from decimal import Decimal
import json
from pathlib import Path
import sys
from typing import Any

from scripts import api_acceptance_recorder as rec_mod
from scripts.redaction import redact_argv

_SAMPLE_OPENAPI = {
    "components": {
        "schemas": {
            "PromoDecision": {
                "type": "object",
                "required": ["recommendation_id", "status", "fulfilled_units", "net_contribution"],
                "properties": {
                    "recommendation_id": {"type": "string"},
                    "status": {"type": "string", "enum": ["APPROVED", "REJECTED"]},
                    "fulfilled_units": {"type": "integer"},
                    "net_contribution": {"type": "string"},
                },
            }
        }
    }
}
_SCHEMA_REF = {"$ref": "#/components/schemas/PromoDecision"}
_REC_ID = "00000000-0000-0000-0000-000000000001"


def _clean_state() -> dict[str, Any]:
    return {
        "http_expected": 200,
        "http_observed": 200,
        "media_type": "application/json",
        "response_body": {
            "recommendation_id": _REC_ID,
            "status": "APPROVED",
            "decision": "APPROVED",
            "fulfilled_units": 150,
            "net_contribution": "459.25",
        },
        "expected_outcome": "APPROVED",
        "expected_resource_id": _REC_ID,
        "before_counts": {"decision_rows": 0, "audit_rows": 10, "outbox_rows": 5},
        "after_counts": {"decision_rows": 1, "audit_rows": 11, "outbox_rows": 6},
        "observed_db_status": "APPROVED",
        "observed_db_decision_outcome": "APPROVED",
        "observed_actor": "simulated:demo.category.director",
        "expected_actor": "simulated:demo.category.director",
        "expected_reservation_status": "RESERVED",
        "observed_reservation_status": "RESERVED",
        "financial_commitment_ok": True,
        "expected_net": Decimal("459.25"),
        "observed_net": "459.25",
        "audit_chain_valid": True,
        "outbox_entity_ids": [_REC_ID],
        "auth_expected": 200,
        "auth_observed": 200,
        "auth_db_unchanged": True,
        "error_status": None,
        "is_negative_no_mutation": False,
        "sensitive_body": "",
    }


def _evaluate_raw_state(st: dict[str, Any]) -> dict[str, Any]:
    """Run EVERY real validator in `api_acceptance_recorder` on raw state `st`."""
    body = st["response_body"]
    if st.get("error_status") is not None:
        s_errs = rec_mod.validate_error_response(st["error_status"], body)
        schema_ck = rec_mod.ck_fail("; ".join(s_errs)) if s_errs else rec_mod.ck_pass("valid error payload")
        biz_ck = rec_mod.ck_pass("error case")
        id_ck = rec_mod.ck_na("error response")
        eff = rec_mod.validate_no_mutation_effects(
            before_counts=st["before_counts"], after_counts=st["after_counts"], label="error"
        )
        eff["financial_effects_check"] = rec_mod.ck_na("error case")
    else:
        s_errs = rec_mod.validate_openapi_json_schema(_SAMPLE_OPENAPI, _SCHEMA_REF, body)
        schema_ck = rec_mod.ck_fail("; ".join(s_errs)) if s_errs else rec_mod.ck_pass("schema valid")
        biz_ck, id_ck = rec_mod.validate_decision_response_consistency(
            body, expected_outcome=st["expected_outcome"], expected_resource_id=st["expected_resource_id"]
        )
        eff = rec_mod.validate_persisted_decision_effects(
            before_counts=st["before_counts"],
            after_counts=st["after_counts"],
            expected_outcome=st["expected_outcome"],
            observed_db_status=st["observed_db_status"],
            observed_db_decision_outcome=st["observed_db_decision_outcome"],
            observed_actor=st["observed_actor"],
            expected_actor=st["expected_actor"],
            expected_reservation_status=st["expected_reservation_status"],
            observed_reservation_status=st["observed_reservation_status"],
            financial_commitment_ok=st["financial_commitment_ok"],
            audit_chain_valid=st["audit_chain_valid"],
            observed_outbox_entity_ids=st["outbox_entity_ids"],
            expected_resource_id=st["expected_resource_id"],
        )
        fin_val_ck = rec_mod.validate_financial_value(st["expected_net"], st["observed_net"], label="net_contribution")
        if fin_val_ck.status != "PASS":
            eff["financial_effects_check"] = fin_val_ck

    checks = {
        "http_status_check": rec_mod.ck_pass("ok") if st["http_observed"] == st["http_expected"] else rec_mod.ck_fail(f"{st['http_observed']}!={st['http_expected']}"),
        "media_type_check": rec_mod.ck_pass("json") if "application/json" in st["media_type"] else rec_mod.ck_fail("non-json"),
        "response_schema_check": schema_ck,
        "business_payload_check": biz_ck,
        "resource_identity_check": id_ck,
        "database_effects_check": eff["database_effects_check"],
        "financial_effects_check": eff["financial_effects_check"],
        "audit_effects_check": eff["audit_effects_check"],
        "event_effects_check": eff["event_effects_check"],
        "authorization_check": rec_mod.validate_authorization_result(
            st["auth_expected"], st["auth_observed"], db_unchanged=st["auth_db_unchanged"]
        ),
        "sensitive_disclosure_check": rec_mod.ck_pass("clean") if "postgresql://" not in st["sensitive_body"] else rec_mod.ck_fail("secret leak"),
    }
    return rec_mod.build_case_record(
        case_id="RAW-CTRL",
        openapi_operation_id="promo_approve_api_promotion_recommendations__rec_id__approve_post",
        test_label="raw-negative-control",
        method="POST",
        path_template="/api/promotion/recommendations/{rec_id}/approve",
        resolved_fixture_identifier=_REC_ID,
        business_domain="promotion",
        identity_role="category_director",
        preconditions="raw_input_injection",
        expected_http_status=st["http_expected"],
        observed_http_status=st["http_observed"],
        expected_business_result=st["expected_outcome"],
        observed_business_result=str(body.get("status") if isinstance(body, dict) else body),
        expected_resource_id=st["expected_resource_id"],
        observed_resource_id=str(body.get("recommendation_id")) if isinstance(body, dict) and body.get("recommendation_id") else None,
        expected_state_transition=f"PENDING->{st['expected_outcome']}",
        observed_state_transition=f"PENDING->{st['observed_db_status']}",
        expected_financial_effects=f"net={st['expected_net']}",
        observed_financial_effects=f"net={st['observed_net']}",
        expected_audit_effects="+1 & valid",
        observed_audit_effects=f"+{st['after_counts']['audit_rows'] - st['before_counts']['audit_rows'] if st['after_counts'] and st['before_counts'] else 'MISSING'}",
        expected_event_effects="+1 & entity match",
        observed_event_effects=f"+{st['after_counts']['outbox_rows'] - st['before_counts']['outbox_rows'] if st['after_counts'] and st['before_counts'] else 'MISSING'}",
        checks=checks,
        evidence_reference="raw-validator-control",
        openapi_operation_matched=True,
    )


def _control_specs() -> list[tuple[str, str, str, Any]]:
    return [
        ("A01", "Expected APPROVED, HTTP 200 status=REJECTED", "business_payload_check", lambda s: s["response_body"].update({"status": "REJECTED", "decision": "REJECTED"})),
        ("A02", "Expected APPROVED, missing DB effect (dec_delta=0, db=PENDING)", "database_effects_check", lambda s: s.update({"after_counts": {**s["after_counts"], "decision_rows": 0}, "observed_db_status": "PENDING", "observed_db_decision_outcome": "PENDING"})),
        ("A03", "Missing expected audit record (audit_delta=0)", "audit_effects_check", lambda s: s.update({"after_counts": {**s["after_counts"], "audit_rows": s["before_counts"]["audit_rows"]}})),
        ("A04", "Missing expected outbox event (outbox_delta=0)", "event_effects_check", lambda s: s.update({"after_counts": {**s["after_counts"], "outbox_rows": s["before_counts"]["outbox_rows"]}, "outbox_entity_ids": []})),
        ("A05", "Duplicated outbox business event (outbox_delta=2)", "event_effects_check", lambda s: s.update({"after_counts": {**s["after_counts"], "outbox_rows": s["before_counts"]["outbox_rows"] + 2}, "outbox_entity_ids": [_REC_ID, _REC_ID]})),
        ("A06", "JSON missing mandatory property (net_contribution omitted)", "response_schema_check", lambda s: s["response_body"].pop("net_contribution")),
        ("A07", "Wrong response property type (str for int fulfilled_units)", "response_schema_check", lambda s: s["response_body"].update({"fulfilled_units": "one-fifty"})),
        ("A08", "Wrong recommendation identity in response", "resource_identity_check", lambda s: s["response_body"].update({"recommendation_id": "99999999-9999-9999-9999-999999999999"})),
        ("A09", "Incorrect financial value (99999.99 vs 459.25)", "financial_effects_check", lambda s: s.update({"observed_net": "99999.99"})),
        ("A10", "Unauthorized HTTP 403 mutated database state", "database_effects_check", lambda s: s.update({"error_status": 403, "http_expected": 403, "http_observed": 403, "response_body": {"detail": "forbidden"}, "after_counts": {"decision_rows": 1, "audit_rows": 10, "outbox_rows": 5}, "auth_expected": 403, "auth_observed": 403, "auth_db_unchanged": True})),
        ("A11", "Authorization failure (200 vs expected 403) gated into verdict", "authorization_check", lambda s: s.update({"auth_expected": 403, "auth_observed": 200})),
        ("A12", "Structurally incorrect HTTP 409 error response", "response_schema_check", lambda s: s.update({"error_status": 409, "http_expected": 409, "http_observed": 409, "response_body": {"foo": "bar"}, "after_counts": dict(s["before_counts"])})),
        ("A13", "Contradictory decision payload (status=APPROVED, decision=REJECTED)", "business_payload_check", lambda s: s["response_body"].update({"status": "APPROVED", "decision": "REJECTED"})),
        ("A14", "Winning approval response but REJECTED persisted decision", "database_effects_check", lambda s: s.update({"observed_db_decision_outcome": "REJECTED"})),
        ("A15", "Correct decision with wrong outbox entity identity", "event_effects_check", lambda s: s.update({"outbox_entity_ids": ["aaaaaaaa-aaaa-aaaa-aaaa-aaaaaaaaaaaa"]})),
        ("A16", "Financial commitment inconsistent with approved outcome", "financial_effects_check", lambda s: s.update({"financial_commitment_ok": False})),
    ]


def run_negative_acceptance_v2(out_dir: Path, *, inject_defect: str | None = None) -> dict[str, Any]:
    out_dir.mkdir(parents=True, exist_ok=True)
    baseline = _evaluate_raw_state(_clean_state())
    baseline_ok = baseline["status"] == "PASS"

    results: list[dict[str, Any]] = []
    specs = _control_specs()
    for cid, desc, exp_ck, mutator in specs:
        st = _clean_state()
        mutator(st)
        rec = _evaluate_raw_state(st)
        unrelated_ok = all(v["status"] in {"PASS", "NOT_APPLICABLE"} for k, v in rec["checks"].items() if k != exp_ck)
        # Allow A01/A13 also triggering schema enum? No — both are valid strings in enum, so exact single check!
        caught = (
            baseline_ok
            and rec["status"] == "FAIL"
            and exp_ck in rec["failing_checks"]
            and unrelated_ok
        )
        results.append({
            "control_id": cid,
            "description": desc,
            "baseline_passed": baseline_ok,
            "expected_failing_check": exp_ck,
            "observed_failing_checks": rec["failing_checks"],
            "unrelated_checks_valid": unrelated_ok,
            "final_case_status": rec["status"],
            "diagnostic": rec["checks"][exp_ck]["reason"],
            "caught": caught,
        })

    # Mutation tests: prove replacing EACH real validator with a no-op stub breaks detection!
    mut_tests: list[dict[str, Any]] = []
    def _mutate(target_attr: str, stub: Any, affected_ids: list[str], label: str) -> None:
        orig = getattr(rec_mod, target_attr)
        setattr(rec_mod, target_attr, stub)
        try:
            missed = []
            for cid, _d, exp_ck, mutator in specs:
                if cid in affected_ids:
                    st = _clean_state()
                    mutator(st)
                    rec = _evaluate_raw_state(st)
                    if exp_ck not in rec["failing_checks"]:
                        missed.append(cid)
            mut_tests.append({
                "mutation": label,
                "target": f"scripts.api_acceptance_recorder.{target_attr}",
                "expected_missed_controls": affected_ids,
                "observed_missed_controls": missed,
                "mutation_killed_by_controls": set(affected_ids) == set(missed),
            })
        finally:
            setattr(rec_mod, target_attr, orig)

    _mutate("validate_openapi_json_schema", lambda *_a, **_kw: [], ["A06", "A07"], "noop_openapi_schema_validator")
    _mutate("validate_error_response", lambda *_a, **_kw: [], ["A12"], "noop_error_response_validator")
    _mutate("validate_decision_response_consistency", lambda *_a, **_kw: (rec_mod.ck_pass("stub"), rec_mod.ck_pass("stub")), ["A01", "A08", "A13"], "noop_decision_consistency_validator")
    _mutate("validate_persisted_decision_effects", lambda *_a, **_kw: {"database_effects_check": rec_mod.ck_pass("stub"), "financial_effects_check": rec_mod.ck_pass("stub"), "audit_effects_check": rec_mod.ck_pass("stub"), "event_effects_check": rec_mod.ck_pass("stub")}, ["A02", "A03", "A04", "A05", "A14", "A15", "A16"], "noop_persisted_effects_validator")
    _mutate("validate_financial_value", lambda *_a, **_kw: rec_mod.ck_pass("stub"), ["A09"], "noop_financial_value_validator")
    _mutate("validate_authorization_result", lambda *_a, **_kw: rec_mod.ck_pass("stub"), ["A11"], "noop_authorization_validator")
    _mutate("validate_no_mutation_effects", lambda *_a, **_kw: {"database_effects_check": rec_mod.ck_pass("stub"), "audit_effects_check": rec_mod.ck_pass("stub"), "event_effects_check": rec_mod.ck_pass("stub")}, ["A10"], "noop_no_mutation_validator")

    if inject_defect:
        spec_map = {c[0]: c for c in specs}
        if inject_defect not in spec_map:
            raise SystemExit(f"unknown defect ID: {inject_defect}")
        st = _clean_state()
        spec_map[inject_defect][3](st)
        inj = _evaluate_raw_state(st)
        print(f"INJECTED_DEFECT={inject_defect} STATUS={inj['status']} FAILING={inj['failing_checks']}")
        return {"all_passed": inj["status"] == "PASS", "injected_defect": inject_defect, "failing_checks": inj["failing_checks"]}

    all_ok = baseline_ok and all(r["caught"] for r in results) and all(m["mutation_killed_by_controls"] for m in mut_tests)
    doc = {
        "runner": "scripts/run_api_negative_acceptance.py",
        "phase": "UC4 Phase 5.1-R3B.4",
        "command": redact_argv(sys.argv),
        "baseline_valid_case_passed": baseline_ok,
        "caught_count": sum(1 for r in results if r["caught"]),
        "total_controls": len(results),
        "mutation_tests_passed": sum(1 for m in mut_tests if m["mutation_killed_by_controls"]),
        "mutation_tests_total": len(mut_tests),
        "all_passed": all_ok,
        "controls": results,
    }
    mut_doc = {
        "phase": "UC4 Phase 5.1-R3B.4",
        "all_passed": all(m["mutation_killed_by_controls"] for m in mut_tests),
        "mutations": mut_tests,
    }
    (out_dir / "api-negative-acceptance-matrix-v2.json").write_text(json.dumps(doc, indent=2), encoding="utf-8")
    (out_dir / "api-negative-validator-mutation-matrix.json").write_text(json.dumps(mut_doc, indent=2), encoding="utf-8")
    return doc


# Backward-compatible alias for earlier R3B.3V callers.
run_negative_acceptance = run_negative_acceptance_v2


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--output-dir", default=".")
    ap.add_argument("--inject-defect", default=None)
    args = ap.parse_args()
    doc = run_negative_acceptance_v2(Path(args.output_dir), inject_defect=args.inject_defect)
    if args.inject_defect:
        return 0 if doc["all_passed"] else 1
    print(f"NEGATIVE_V2={doc['caught_count']}/{doc['total_controls']} MUTATIONS={doc['mutation_tests_passed']}/{doc['mutation_tests_total']} ALL_PASSED={doc['all_passed']}")
    return 0 if doc["all_passed"] else 1


if __name__ == "__main__":
    raise SystemExit(main())
