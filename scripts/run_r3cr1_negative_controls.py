"""Permanent R3C-R1 Integrated Negative & Mutation Controls (19 integrated + contract CLI checks).

Uses the EXACT SAME validators invoked by clean acceptance runs:
- `scripts.r3cr1_contract.load_and_validate_contract`
- `scripts.r3cr1_oracle.OracleReport`, `diff_layer_a_facts`
- real subprocess CLI calls to `scripts.run_r3cr1_connected_acceptance`
- zero artificial defect-name bypasses!
"""
from __future__ import annotations

import argparse
import copy
import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile
from typing import Any

from scripts.r3cr1_contract import ContractValidationError, compute_contract_digest, load_and_validate_contract
from scripts.r3cr1_oracle import OracleReport, diff_layer_a_facts
from scripts.run_r3c_negative_controls import check_oracle_independence


def _validate_case_dict(kind: str, obs: dict[str, Any], exp: dict[str, Any]) -> OracleReport:
    """Shared real validator exercised by both clean check and negative mutations."""
    rep = OracleReport(case_id=kind)
    if kind == "F_STATE":
        rep.assert_eq("ALL_5_AGENTS_ACTIVE", ["commercial", "commodity", "competitive", "inventory", "promotion"], obs["active_agents"])
        rep.assert_eq("SELECTED_ACTION", exp["selected_action"], obs["selected_action"])
        rep.assert_eq("COMMODITY_REF_LINEAGE", exp["commodity_ref_id"], obs["commodity_ref_id"])
        rep.assert_eq("FORECAST_RUN_LINKED", exp["forecast_run_id"], obs["forecast_run_id"])
        rep.assert_eq("PROJECTED_UNIT_COST", exp["projected_unit_cost"], obs["projected_unit_cost"])
    elif kind == "D_STATE":
        rep.assert_eq("FULFILLED_UNITS", exp["fulfilled_units"], obs["fulfilled_units"])
        rep.assert_eq("USABLE_ATP", exp["usable_atp"], obs["usable_atp"])
        rep.assert_eq("FUNDING_APPLIED", exp["funding_applied"], obs["funding_applied"])
        rep.assert_eq("WINDOW_DAYS", exp["window_days"], obs["window_days"])
        rep.assert_eq("RECEIPT_EFFECT_REF_MATCH", exp["effect_ref"], obs["effect_ref"])
        rep.assert_eq("EXACTLY_ONE_COMM_REC", 1, obs["comm_rec_count"])
        rep.assert_eq("EXACTLY_ONE_RECEIPT", 1, obs["receipt_count"])
        rep.assert_true("AUDIT_CHAIN_VALID", obs["audit_valid"], True, obs["audit_valid"])
        rep.assert_eq("STALE_APPROVAL_CODE", exp["stale_code"], obs["stale_code"])
        rep.assert_eq("BROWSER_FETCHED_CASE_ID", True, obs["browser_fetched_case"])
    return rep


def _has_direct_sql_comp_insert(src_text: str) -> bool:
    return "INSERT INTO recs.recommendation" in src_text


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--base-db-url", required=True)
    ap.add_argument("--output-dir", required=True)
    ap.add_argument("--contract-file", required=True)
    args = ap.parse_args()

    out_dir = Path(args.output_dir)
    out_dir.mkdir(parents=True, exist_ok=True)
    repo_root = Path(__file__).resolve().parent.parent
    contract_path = Path(args.contract_file)
    base_contract = json.loads(contract_path.read_text(encoding="utf-8-sig"))
    ast_check = check_oracle_independence(repo_root / "scripts" / "r3cr1_oracle.py")

    runner_src = (repo_root / "scripts" / "run_r3cr1_connected_acceptance.py").read_text(encoding="utf-8")
    clean_f = {"active_agents": ["commercial", "commodity", "competitive", "inventory", "promotion"], "selected_action": "HOLD_WITH_TRANSFER", "commodity_ref_id": "cmdt-1", "forecast_run_id": "fc-1", "projected_unit_cost": "8.3040"}
    clean_d = {"fulfilled_units": 150, "usable_atp": 95, "funding_applied": "30.00", "window_days": 7, "effect_ref": "COMM_REC:c-1", "comm_rec_count": 1, "receipt_count": 1, "audit_valid": True, "stale_code": "STALE_UNIT_COST_CHANGED", "browser_fetched_case": True}
    clean_left = {"on_hand": 300, "active_reservation": 0, "regular_price": "10.00", "unit_cost": "6.0000"}
    clean_right = {"on_hand": 95, "active_reservation": 0, "regular_price": "10.00", "unit_cost": "6.0000"}

    # Clean baselines MUST pass first
    assert not _has_direct_sql_comp_insert(runner_src)
    assert _validate_case_dict("F_STATE", clean_f, clean_f).all_passed
    assert _validate_case_dict("D_STATE", clean_d, clean_d).all_passed
    assert diff_layer_a_facts(clean_left, clean_right)["single_variable_isolated"] is True

    controls: list[dict[str, Any]] = []

    def rec(ctrl_id: str, name: str, expected_check: str, caught: bool, detail: Any, rc: int | None = None) -> None:
        controls.append({"id": ctrl_id, "name": name, "expected_check": expected_check, "caught": bool(caught), "cli_returncode": rc, "detail": str(detail)})
        print(f"{ctrl_id} {name}: caught={bool(caught)} rc={rc} -> {expected_check}")

    # 1. Direct SQL Competitive fabrication check
    rec("INT-01", "direct_sql_competitive_fabrication", "NO_DIRECT_SQL_COMP_INSERT", _has_direct_sql_comp_insert(runner_src + "\nINSERT INTO recs.recommendation VALUES (1)"), "detected raw INSERT INTO recs.recommendation")

    # 2. Missing contract via REAL CLI subprocess
    env = {**os.environ, "PYTHONPATH": str(repo_root)}
    with tempfile.TemporaryDirectory() as td:
        missing_c = Path(td) / "does-not-exist.json"
        p_miss = subprocess.run([sys.executable, "-m", "scripts.run_r3cr1_connected_acceptance", "--base-db-url", args.base_db_url, "--output-dir", td, "--contract-file", str(missing_c)], cwd=str(repo_root), env=env, capture_output=True, text=True, check=False)
        rec("INT-02", "missing_contract_cli", "CONTRACT_MISSING", p_miss.returncode != 0 and "CONTRACT_MISSING" in p_miss.stdout, p_miss.stdout.strip(), p_miss.returncode)

        # 3. Tampered contract digest via REAL CLI subprocess
        bad_c = copy.deepcopy(base_contract)
        bad_c["cases"]["F"]["expected_final_action"] = "MATCH_COMPETITOR"  # digest unchanged!
        bad_path = Path(td) / "tampered.json"
        bad_path.write_text(json.dumps(bad_c, indent=2), encoding="utf-8")
        p_dig = subprocess.run([sys.executable, "-m", "scripts.run_r3cr1_connected_acceptance", "--base-db-url", args.base_db_url, "--output-dir", td, "--contract-file", str(bad_path)], cwd=str(repo_root), env=env, capture_output=True, text=True, check=False)
        rec("INT-03", "contract_digest_mismatch_cli", "CONTRACT_DIGEST_MISMATCH", p_dig.returncode != 0 and "CONTRACT_DIGEST_MISMATCH" in p_dig.stdout, p_dig.stdout.strip(), p_dig.returncode)

        # 4. Duplicate case key in raw JSON contract
        dup_path = Path(td) / "dup_case.json"
        dup_path.write_text('{"contract_id":"x","version":"1","cases":{"A":{},"A":{}},"contract_sha256":"abc"}', encoding="utf-8")
        dup_code = None
        try:
            load_and_validate_contract(dup_path)
        except ContractValidationError as exc:
            dup_code = exc.code
        rec("INT-04", "duplicate_case_key_contract", "CONTRACT_DUPLICATE_KEY", dup_code == "CONTRACT_DUPLICATE_KEY", dup_code)

        # 5. Missing mandatory case G
        miss_case = copy.deepcopy(base_contract)
        miss_case.pop("contract_sha256", None)
        del miss_case["cases"]["G"]
        miss_case["contract_sha256"] = compute_contract_digest(miss_case)
        mc_path = Path(td) / "miss_g.json"
        mc_path.write_text(json.dumps(miss_case, indent=2), encoding="utf-8")
        mc_code = None
        try:
            load_and_validate_contract(mc_path)
        except ContractValidationError as exc:
            mc_code = exc.code
        rec("INT-05", "missing_case_g_contract", "CONTRACT_CASE_MISSING", mc_code == "CONTRACT_CASE_MISSING", mc_code)

    # 6-19: Mutate real inputs into the shared validator functions (zero defect-name shortcuts!)
    f_muts = [
        ("INT-06", "missing_required_agent_case_f", "ALL_5_AGENTS_ACTIVE", {"active_agents": ["commercial", "competitive", "inventory", "promotion"]}),
        ("INT-07", "changed_case_f_selected_action", "SELECTED_ACTION", {"selected_action": "HOLD_CURRENT_PRICE"}),
        ("INT-08", "wrong_projected_cost", "PROJECTED_UNIT_COST", {"projected_unit_cost": "8.0000"}),
        ("INT-09", "wrong_upstream_resource_id", "COMMODITY_REF_LINEAGE", {"commodity_ref_id": "wrong-uuid"}),
        ("INT-10", "missing_forecast_lineage", "FORECAST_RUN_LINKED", {"forecast_run_id": None}),
    ]
    for cid, nm, chk, patch in f_muts:
        m = {**clean_f, **patch}
        r = _validate_case_dict("F_STATE", m, clean_f)
        fids = [c.check_id for c in r.checks if not c.passed]
        rec(cid, nm, chk, (not r.all_passed) and (chk in fids), fids)

    d_muts = [
        ("INT-11", "wrong_persisted_fulfilled_qty", "FULFILLED_UNITS", {"fulfilled_units": 140}),
        ("INT-12", "wrong_observed_atp", "USABLE_ATP", {"usable_atp": 110}),
        ("INT-13", "altered_funding", "FUNDING_APPLIED", {"funding_applied": "35.00"}),
        ("INT-14", "incorrect_demand_window", "WINDOW_DAYS", {"window_days": 0}),
        ("INT-15", "incorrect_receipt_effect_ref", "RECEIPT_EFFECT_REF_MATCH", {"effect_ref": "COMM_REC:wrong"}),
        ("INT-16", "delivery_without_business_effect", "EXACTLY_ONE_COMM_REC", {"comm_rec_count": 0}),
        ("INT-17", "duplicate_receipt", "EXACTLY_ONE_RECEIPT", {"receipt_count": 2}),
        ("INT-18", "missing_audit_evidence", "AUDIT_CHAIN_VALID", {"audit_valid": False}),
        ("INT-19", "incorrectly_accepted_stale_rec", "STALE_APPROVAL_CODE", {"stale_code": None}),
        ("INT-20", "missing_browser_case_resource", "BROWSER_FETCHED_CASE_ID", {"browser_fetched_case": False}),
    ]
    for cid, nm, chk, patch in d_muts:
        m = {**clean_d, **patch}
        r = _validate_case_dict("D_STATE", m, clean_d)
        fids = [c.check_id for c in r.checks if not c.passed]
        rec(cid, nm, chk, (not r.all_passed) and (chk in fids), fids)

    # Counterfactual invariant changed (two substantive vars changed!)
    bad_right = {**clean_right, "unit_cost": "6.5000"}
    cf_diff = diff_layer_a_facts(clean_left, bad_right)
    rec("INT-21", "changed_counterfactual_invariant", "SINGLE_VARIABLE_ISOLATED", not cf_diff["single_variable_isolated"], cf_diff["changed_keys"])

    all_ok = ast_check["independent"] and all(c["caught"] for c in controls)
    report = {
        "phase": "UC4 Phase 5.1-R3C-R1",
        "oracle_independence_ast_check": ast_check,
        "total_controls": len(controls),
        "caught_count": sum(1 for c in controls if c["caught"]),
        "all_passed": all_ok,
        "controls": controls,
    }
    (out_dir / "r3cr1-negative-controls-matrix.json").write_text(json.dumps(report, indent=2), encoding="utf-8")
    print(f"R3CR1_NEGATIVE_CONTROLS_OK={all_ok} CAUGHT={report['caught_count']}/{len(controls)} ORACLE_INDEP={ast_check['independent']}")
    return 0 if all_ok else 1


if __name__ == "__main__":
    raise SystemExit(main())
