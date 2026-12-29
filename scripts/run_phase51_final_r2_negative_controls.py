"""Permanent UC4 Phase 5.1-FINAL-R2 Integrated CLI Negative Controls (80 controls).

Retains ALL 75 prior controls (NC-01..NC-33, M01..M09, NC-34..NC-48, X01..X08, NC-49, Y01..Y04, Z01..Z05)
and adds FINAL-R2 restoration reconciliation controls R01..R05!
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
from typing import Any, Callable

from scripts.r3cr2_contract import compute_contract_digest
from scripts.run_r3c_negative_controls import check_oracle_independence


def _run_cli(repo_root: Path, bundle_p: Path, contract_p: Path, extra_args: list[str] | None = None) -> tuple[int, dict[str, Any], list[str]]:
    argv = [sys.executable, "-m", "scripts.r3cr2_evaluator", "--bundle", str(bundle_p), "--contract", str(contract_p)] + (extra_args or [])
    proc = subprocess.run(argv, cwd=str(repo_root), env={**os.environ, "PYTHONPATH": str(repo_root)}, capture_output=True, text=True, check=False)
    last = [ln for ln in proc.stdout.splitlines() if ln.strip().startswith("{")]
    payload = json.loads(last[-1]) if last else {"raw": proc.stdout + proc.stderr}
    disp = ["python", "-m", "scripts.r3cr2_evaluator", "--bundle", bundle_p.name, "--contract", contract_p.name] + (extra_args or [])
    return proc.returncode, payload, disp


def _redigest(c: dict[str, Any]) -> dict[str, Any]:
    nc = copy.deepcopy(c)
    nc.pop("contract_sha256", None)
    nc["contract_sha256"] = compute_contract_digest(nc)
    return nc


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--bundle", required=True)
    ap.add_argument("--contract", required=True)
    ap.add_argument("--output-dir", required=True)
    args = ap.parse_args()

    out_dir = Path(args.output_dir)
    out_dir.mkdir(parents=True, exist_ok=True)
    repo_root = Path(__file__).resolve().parent.parent
    bundle = json.loads(Path(args.bundle).read_text(encoding="utf-8-sig"))
    contract = json.loads(Path(args.contract).read_text(encoding="utf-8-sig"))
    ast_check = check_oracle_independence(repo_root / "scripts" / "r3cr1_oracle.py")

    results: list[dict[str, Any]] = []

    with tempfile.TemporaryDirectory(prefix="uc4_finalr2_neg_") as td:
        tdir = Path(td)
        clean_b = tdir / "clean_bundle.json"
        clean_c = tdir / "clean_contract.json"
        clean_b.write_text(json.dumps(bundle), encoding="utf-8")
        clean_c.write_text(json.dumps(contract), encoding="utf-8")

        clean_rc, clean_pay, _ = _run_cli(repo_root, clean_b, clean_c)
        assert clean_rc == 0 and clean_pay.get("all_passed") is True, f"Clean CLI failed: rc={clean_rc} {clean_pay}"

        def check_case(
            cid: str, name: str, exp_fail: str,
            mut_b: Callable[[dict], None] | None = None,
            mut_c: Callable[[dict], Any] | None = None,
            raw_contract_text: str | None = None,
            missing_contract: bool = False,
            extra_args: list[str] | None = None,
            corrupted_desc: str = "",
        ) -> None:
            bp, cp = clean_b, clean_c
            if mut_b is not None:
                bcopy = copy.deepcopy(bundle)
                mut_b(bcopy)
                bp = tdir / f"{cid}_bundle.json"
                bp.write_text(json.dumps(bcopy), encoding="utf-8")
            if missing_contract:
                cp = tdir / f"{cid}_MISSING.json"
            elif raw_contract_text is not None:
                cp = tdir / f"{cid}_contract.json"
                cp.write_text(raw_contract_text, encoding="utf-8")
            elif mut_c is not None:
                ccopy = copy.deepcopy(contract)
                out_c = mut_c(ccopy)
                cp = tdir / f"{cid}_contract.json"
                cp.write_text(json.dumps(out_c if out_c is not None else ccopy, indent=2), encoding="utf-8")

            rc, pay, cmd = _run_cli(repo_root, bp, cp, extra_args=extra_args)
            obs_fails = list(pay.get("failed_checks") or [])
            if pay.get("error_code"):
                obs_fails.append(pay["error_code"])
            caught = (rc != 0) and (pay.get("all_passed") is False) and (
                pay.get("evaluation_mode") == "BACKEND_ONLY_DIAGNOSTIC" if exp_fail == "__DIAG_NON_PASS__" else (exp_fail in obs_fails)
            )
            results.append({
                "id": cid, "name": name, "invocation": " ".join(cmd),
                "cli_returncode": rc, "expected_fail": exp_fail,
                "observed_fails": obs_fails, "corrupted_value": corrupted_desc,
                "caught": caught, "verdict": "PASS_CAUGHT" if caught else "FAIL_MISSED",
            })
            print(f"{cid} {name}: rc={rc} caught={caught} exp={exp_fail} obs={obs_fails[:4]}")

        # --- Original 33 R3C-R2 controls ---
        check_case("NC-01", "missing_contract", "CONTRACT_MISSING", missing_contract=True, corrupted_desc="missing file")
        check_case("NC-02", "tampered_contract_digest", "CONTRACT_DIGEST_MISMATCH", mut_c=lambda c: c["cases"]["F"].__setitem__("expected_final_action", "MATCH_COMPETITOR"), corrupted_desc="F.action mutated")
        check_case("NC-03", "duplicate_case_key", "CONTRACT_DUPLICATE_KEY", raw_contract_text='{"contract_id":"x","version":"1","cases":{"A":{},"A":{}},"contract_sha256":"x"}', corrupted_desc="duplicate A")
        check_case("NC-04", "missing_mandatory_financial_field", "CONTRACT_MISSING_FINANCIAL_FIELD", mut_c=lambda c: _redigest({**c, "cases": {**c["cases"], "A": {**c["cases"]["A"], "expected_financials": {k: v for k, v in c["cases"]["A"]["expected_financials"].items() if k != "hold_contrib"}}}}), corrupted_desc="A.hold_contrib removed")
        check_case("NC-05", "unknown_mandatory_financial_field", "CONTRACT_UNKNOWN_FINANCIAL_FIELD", mut_c=lambda c: _redigest({**c, "cases": {**c["cases"], "A": {**c["cases"]["A"], "expected_financials": {**c["cases"]["A"]["expected_financials"], "rogue_extra": "1.00"}}}}), corrupted_desc="A.rogue_extra added")
        check_case("NC-06", "wrong_financial_precision", "CONTRACT_WRONG_PRECISION", mut_c=lambda c: _redigest({**c, "cases": {**c["cases"], "A": {**c["cases"]["A"], "expected_financials": {**c["cases"]["A"]["expected_financials"], "match_contrib": "538.2"}}}}), corrupted_desc="538.2")
        check_case("NC-07", "redigested_wrong_a_match_contrib_001", "CONTRACT_A_match_contrib", mut_c=lambda c: _redigest({**c, "cases": {**c["cases"], "A": {**c["cases"]["A"], "expected_financials": {**c["cases"]["A"]["expected_financials"], "match_contrib": "0.01"}}}}), corrupted_desc="0.01")
        check_case("NC-08", "prior_disc_a_match_contrib_540", "CONTRACT_A_match_contrib", mut_c=lambda c: _redigest({**c, "cases": {**c["cases"], "A": {**c["cases"]["A"], "expected_financials": {**c["cases"]["A"]["expected_financials"], "match_contrib": "540.00"}}}}), corrupted_desc="540.00")
        check_case("NC-09", "prior_disc_a_match_net_17260", "CONTRACT_A_match_net_low", mut_c=lambda c: _redigest({**c, "cases": {**c["cases"], "A": {**c["cases"]["A"], "expected_financials": {**c["cases"]["A"]["expected_financials"], "match_net_low": "172.60"}}}}), corrupted_desc="172.60")
        check_case("NC-10", "prior_disc_b1_match_contrib_285", "CONTRACT_B_b1_match_contrib", mut_c=lambda c: _redigest({**c, "cases": {**c["cases"], "B": {**c["cases"]["B"], "expected_financials": {**c["cases"]["B"]["expected_financials"], "b1_match_contrib": "285.00"}}}}), corrupted_desc="285.00")
        check_case("NC-11", "prior_disc_b1_match_net_m95", "CONTRACT_B_b1_match_net_low", mut_c=lambda c: _redigest({**c, "cases": {**c["cases"], "B": {**c["cases"]["B"], "expected_financials": {**c["cases"]["B"]["expected_financials"], "b1_match_net_low": "-95.00"}}}}), corrupted_desc="-95.00")
        check_case("NC-12", "prior_disc_f_match_tx_low_7660", "CONTRACT_F_match_tx_net_low", mut_c=lambda c: _redigest({**c, "cases": {**c["cases"], "F": {**c["cases"]["F"], "expected_financials": {**c["cases"]["F"]["expected_financials"], "match_tx_net_low": "76.60"}}}}), corrupted_desc="76.60")
        check_case("NC-13", "prior_disc_f_match_tx_high_8060", "CONTRACT_F_match_tx_net_high", mut_c=lambda c: _redigest({**c, "cases": {**c["cases"], "F": {**c["cases"]["F"], "expected_financials": {**c["cases"]["F"]["expected_financials"], "match_tx_net_high": "80.60"}}}}), corrupted_desc="80.60")
        check_case("NC-14", "direct_sql_competitive_fabrication", "NO_DIRECT_SQL_COMP_INSERT", mut_b=lambda b: b["agent_provenance"].update({"direct_sql_competitive_inserts": 1}), corrupted_desc="1")
        check_case("NC-15", "missing_agent_case_f", "AGENTS_ACTIVE_F", mut_b=lambda b: b["agent_provenance"].update({"records": [r for r in b["agent_provenance"]["records"] if not (r["case_id"] == "F" and r["agent"] == "commodity")]}), corrupted_desc="removed commodity in F")
        check_case("NC-16", "missing_agent_case_c_non_f", "AGENTS_ACTIVE_C", mut_b=lambda b: b["agent_provenance"].update({"records": [r for r in b["agent_provenance"]["records"] if not (r["case_id"] == "C" and r["agent"] == "commodity")]}), corrupted_desc="removed commodity in C")
        check_case("NC-17", "changed_case_f_action", "ACTION_F", mut_b=lambda b: b["cases"]["F"]["layer_c_observed"].update({"selected_action": "HOLD_CURRENT_PRICE"}), corrupted_desc="HOLD_CURRENT_PRICE")
        check_case("NC-18", "wrong_persisted_fulfilled_qty", "CONTRACT_D_fulfilled_units", mut_b=lambda b: b["cases"]["D"]["layer_c_observed"]["promotion"].update({"fulfilled_units": 140}), corrupted_desc="140")
        check_case("NC-19", "wrong_observed_atp", "CONTRACT_B_b2_resv_usable_atp", mut_b=lambda b: b["cases"]["B2_RESV"]["layer_a_raw"].update({"active_reservation": 70}), corrupted_desc="ATP=110 vs 95")
        check_case("NC-20", "wrong_projected_cost", "CONTRACT_C_projected_unit_cost", mut_b=lambda b: b["cases"]["C"]["commodity_observed"].update({"projected_unit_cost": "8.0000"}), corrupted_desc="8.0000")
        check_case("NC-21", "altered_funding", "CONTRACT_D_funding_applied", mut_b=lambda b: b["cases"]["D"]["layer_c_observed"]["promotion"].update({"funding_applied": "35.00"}), corrupted_desc="35.00")
        check_case("NC-22", "wrong_upstream_resource_id", "COMMODITY_REF_F", mut_b=lambda b: b["cases"]["F"]["layer_c_observed"].update({"commodity_ref_id": "00000000-0000-0000-0000-000000000000"}), corrupted_desc="bad UUID")
        check_case("NC-23", "incorrect_receipt_effect_ref", "H_RECEIPT_EFFECT_REF", mut_b=lambda b: b["cases"]["H"].update({"receipt_effect_ref": "COMM_REC:wrong"}), corrupted_desc="COMM_REC:wrong")
        check_case("NC-24", "delivery_without_business_effect", "H_EXACTLY_ONE_COMM", mut_b=lambda b: b["cases"]["H"].update({"final_comm_count": 0}), corrupted_desc="0")
        check_case("NC-25", "duplicate_receipt", "H_EXACTLY_ONE_RCPT", mut_b=lambda b: b["cases"]["H"].update({"final_receipt_count": 2}), corrupted_desc="2")
        check_case("NC-26", "missing_audit_evidence", "H_AUDIT_VALID", mut_b=lambda b: b["cases"]["H"]["audit"].update({"valid": False}), corrupted_desc="False")
        check_case("NC-27", "incorrectly_accepted_stale_rec", "H_STALE_COST_CODE", mut_b=lambda b: b["cases"]["H"].update({"stale_code": None}), corrupted_desc="None")
        check_case("NC-28", "changed_counterfactual_invariant", "CF_B1_SINGLE_VAR", mut_b=lambda b: b["counterfactuals"]["B1_STOCK_ONLY"].update({"single_variable_isolated": False}), corrupted_desc="False")
        check_case("NC-29", "missing_forecast_lineage", "FORECAST_LINKED_A", mut_b=lambda b: b["cases"]["A"]["layer_c_observed"].update({"forecast_run_id": None}), corrupted_desc="None")
        check_case("NC-30", "wrong_demand_response_provenance", "DEMAND_PROVENANCE_TAGGED_A", mut_b=lambda b: b["cases"]["A"]["demand_response_provenance"].update({"source_kind": "MODEL_FORECAST"}), corrupted_desc="MODEL_FORECAST")
        check_case("NC-31", "incorrect_browser_resource_id", "BROWSER_ID_A", mut_b=lambda b: next(r for r in b["browser_verification"]["cases"] if r["case_id"] == "A").update({"rec_id": "00000000-0000-0000-0000-00000000dead"}), corrupted_desc="dead UUID")
        check_case("NC-32", "missing_browser_api_fetch", "BROWSER_FETCHED_F", mut_b=lambda b: next(r for r in b["browser_verification"]["cases"] if r["case_id"] == "F").update({"api_fetched_exact_id": False}), corrupted_desc="False")
        check_case("NC-33", "stale_quote_not_passed_in_g05", "G05_STALE_QUOTE_FILTERED_BY_PROD", mut_b=lambda b: b["cases"]["G"]["subcases"]["G05"].update({"raw_stale_quote_passed_to_prod": False}), corrupted_desc="False")
        # --- M01..M09 ---
        check_case("M01", "browser_verification_null", "BROWSER_VERIFICATION_PRESENT", mut_b=lambda b: b.__setitem__("browser_verification", None), corrupted_desc="null")
        check_case("M02", "raw_unit_cost_incompatible_with_contrib", "RECOMP_A_HOLD_CURRENT_PRICE_CONTRIB", mut_b=lambda b: b["cases"]["A"]["layer_a_raw"].__setitem__("unit_cost", "9.9999"), corrupted_desc="9.9999")
        check_case("M03", "case_f_forecast_run_id_null", "FORECAST_LINKED_F", mut_b=lambda b: b["cases"]["F"]["layer_c_observed"].__setitem__("forecast_run_id", None), corrupted_desc="null")
        check_case("M04", "remove_all_b1_agent_provenance", "AGENTS_ACTIVE_B1", mut_b=lambda b: b["agent_provenance"].__setitem__("records", [r for r in b["agent_provenance"]["records"] if r.get("case_id") != "B1"]), corrupted_desc="removed B1")
        check_case("M05", "case_d_fixed_cost_incompatible", "RECOMP_D_FIXED_COST", mut_b=lambda b: b["cases"]["D"]["layer_c_observed"]["promotion"].__setitem__("fixed_cost", "999.00"), corrupted_desc="999.00")
        check_case("M06", "case_d_promo_status_rejected", "STATE_D_PROMO_APPROVED", mut_b=lambda b: b["cases"]["D"]["layer_c_observed"]["promotion"].__setitem__("status", "REJECTED"), corrupted_desc="REJECTED")
        check_case("M07", "case_f_inventory_ref_id_null", "INVENTORY_REF_F_PRESENT", mut_b=lambda b: b["cases"]["F"]["layer_c_observed"].__setitem__("inventory_ref_id", None), corrupted_desc="null")
        check_case("M08", "world_version_live_unrelated", "WORLD_LIVE_MATCH_A", mut_b=lambda b: b.__setitem__("world_version_live", "w99-unrelated-world"), corrupted_desc="w99-unrelated-world")
        check_case("M09", "case_h_v1_status_rejected", "STATE_H_V1_APPROVED", mut_b=lambda b: b["cases"]["H"]["historical_v1"].__setitem__("status", "REJECTED"), corrupted_desc="REJECTED")
        # --- NC-34..NC-48 ---
        check_case("NC-34", "wrong_historical_revision_identity", "STATE_H_DISTINCT_IDS", mut_b=lambda b: b["cases"]["H"]["revised_v2"].__setitem__("recommendation_id", b["cases"]["H"]["historical_v1"]["recommendation_id"]), corrupted_desc="v2==v1")
        check_case("NC-35", "wrong_approval_actor_d", "STATE_D_DECISION_ACTOR", mut_b=lambda b: b["cases"]["D"]["approval_state"].__setitem__("decided_by", "simulated:demo.viewer"), corrupted_desc="demo.viewer")
        check_case("NC-36", "incorrect_reservation_amount_d", "RECOMP_D_BUDGET_EXPOSURE", mut_b=lambda b: b["cases"]["D"]["layer_c_observed"]["promotion"].__setitem__("reservation_amount", "10.00"), corrupted_desc="10.00")
        check_case("NC-37", "incorrect_reservation_status_d", "STATE_D_RESV_STATUS", mut_b=lambda b: b["cases"]["D"]["layer_c_observed"]["promotion"].__setitem__("reservation_status", "RELEASED"), corrupted_desc="RELEASED")
        check_case("NC-38", "incorrect_browser_financial_value", "BROWSER_FIN_D_PROMO_net_contribution", mut_b=lambda b: next(r for r in b["browser_verification"]["cases"] if r["case_id"] == "D_PROMO")["observed_financials"].__setitem__("net_contribution", "£123.4500"), corrupted_desc="£123.4500")
        check_case("NC-39", "wrong_browser_selected_action", "BROWSER_ACTION_A", mut_b=lambda b: next(r for r in b["browser_verification"]["cases"] if r["case_id"] == "A").__setitem__("observed_action", "HOLD_CURRENT_PRICE"), corrupted_desc="HOLD_CURRENT_PRICE")
        check_case("NC-40", "missing_browser_financial_evidence", "BROWSER_FIN_PRESENT_C", mut_b=lambda b: next(r for r in b["browser_verification"]["cases"] if r["case_id"] == "C").__setitem__("observed_financials", {}), corrupted_desc="{}")
        check_case("NC-41", "wrong_browser_sku", "BROWSER_SKU_A", mut_b=lambda b: next(r for r in b["browser_verification"]["cases"] if r["case_id"] == "A").__setitem__("sku", "WRONG-SKU"), corrupted_desc="WRONG-SKU")
        check_case("NC-42", "wrong_browser_world", "BROWSER_WORLD_A", mut_b=lambda b: next(r for r in b["browser_verification"]["cases"] if r["case_id"] == "A").__setitem__("world_version", "w0-bad-world"), corrupted_desc="w0-bad-world")
        check_case("NC-43", "duplicate_browser_case_entry", "BROWSER_CASE_SET_EXACT", mut_b=lambda b: b["browser_verification"]["cases"].append(copy.deepcopy(b["browser_verification"]["cases"][0])), corrupted_desc="dup A")
        check_case("NC-44", "missing_demand_response_attribution_f", "DEMAND_PROVENANCE_TAGGED_F", mut_b=lambda b: b["cases"]["F"].__setitem__("demand_response_provenance", None), corrupted_desc="None")
        check_case("NC-45", "confused_demand_model_generated_a", "DEMAND_MODEL_NOT_CONFUSED_A", mut_b=lambda b: b["cases"]["A"]["demand_response_provenance"]["price_response_evidence"].__setitem__("model_generated", True), corrupted_desc="True")
        check_case("NC-46", "wrong_inventory_ref_sku_f", "INVENTORY_REF_F_SKU", mut_b=lambda b: b["cases"]["F"]["inventory_observed"].__setitem__("sku", "WRONG-SKU"), corrupted_desc="WRONG-SKU")
        check_case("NC-47", "missing_e_funded_provenance", "AGENTS_ACTIVE_E_FUNDED", mut_b=lambda b: b["agent_provenance"].__setitem__("records", [r for r in b["agent_provenance"]["records"] if r.get("case_id") != "E_FUNDED"]), corrupted_desc="removed E_FUNDED")
        check_case("NC-48", "backend_only_diagnostic_cannot_pass", "__DIAG_NON_PASS__", extra_args=["--backend-only-diagnostic"], corrupted_desc="--backend-only-diagnostic")
        # --- X01..X08, NC-49, Y01..Y04 ---
        check_case("X01", "inventory_proposed_qty_zero_f", "INVENTORY_QTY_F_MATCH", mut_b=lambda b: b["cases"]["F"]["inventory_observed"].__setitem__("proposed_qty", 0), corrupted_desc="20 -> 0")
        check_case("X02", "forecast_total_units_999_a", "DEMAND_FC_TOTAL_A", mut_b=lambda b: b["cases"]["A"]["demand_response_provenance"]["model_baseline_forecast"].__setitem__("total_units", 999), corrupted_desc="98 -> 999")
        check_case("X03", "historical_total_units_zero_a", "DEMAND_HIST_TOTAL_A", mut_b=lambda b: b["cases"]["A"]["demand_response_provenance"]["historical_raw"].__setitem__("total_units", 0), corrupted_desc="392 -> 0")
        check_case("X04", "case_d_approval_role_viewer", "STATE_D_DECISION_ROLE", mut_b=lambda b: b["cases"]["D"]["approval_state"].__setitem__("decided_role", "viewer"), corrupted_desc="viewer")
        check_case("X05", "case_d_approval_reservation_amount_999", "STATE_D_RESV_AMOUNT_MATCH", mut_b=lambda b: b["cases"]["D"]["approval_state"].__setitem__("reservation_amount", "999.00"), corrupted_desc="999.00")
        check_case("X06", "case_g03_promo_action_approve_recommended", "G03_PROMO_VETO_ACTION", mut_b=lambda b: b["cases"]["G"]["subcases"]["G03"].__setitem__("promo_action", "APPROVE_RECOMMENDED"), corrupted_desc="APPROVE_RECOMMENDED")
        check_case("X07", "case_g02_state_delta_decisions_1", "G02_DELTA_ZERO_DECISIONS", mut_b=lambda b: b["cases"]["G"]["subcases"]["G02"]["state_delta"].__setitem__("decisions", 1), corrupted_desc="1")
        check_case("X08", "case_f_competitive_ref_id_null", "COMPETITIVE_REF_F_PRESENT", mut_b=lambda b: b["cases"]["F"]["layer_c_observed"].__setitem__("competitive_ref_id", None), corrupted_desc="null")
        check_case("NC-49", "incorrect_browser_promo_status_d", "BROWSER_STATUS_D_PROMO", mut_b=lambda b: next(r for r in b["browser_verification"]["cases"] if r["case_id"] == "D_PROMO").__setitem__("observed_status", "REJECTED"), corrupted_desc="REJECTED")
        check_case("Y01", "delete_daily_rows_by_store_a", "DEMAND_HIST_DAILY_ROWS_A", mut_b=lambda b: b["cases"]["A"]["demand_response_provenance"]["historical_raw"].pop("daily_rows_by_store", None), corrupted_desc="deleted daily_rows_by_store")
        check_case("Y02", "delete_inventory_observed_f", "INVENTORY_OBSERVED_F_PRESENT", mut_b=lambda b: b["cases"]["F"].pop("inventory_observed", None), corrupted_desc="deleted inventory_observed")
        check_case("Y03", "delete_g02_state_delta_decisions", "G02_DELTA_ZERO_DECISIONS", mut_b=lambda b: b["cases"]["G"]["subcases"]["G02"]["state_delta"].pop("decisions", None), corrupted_desc="deleted decisions")
        check_case("Y04", "delete_g07_state_delta", "G07_STATE_DELTA_PRESENT", mut_b=lambda b: b["cases"]["G"]["subcases"]["G07"].pop("state_delta", None), corrupted_desc="deleted state_delta")
        # --- FINAL-D01 Restoration Controls Z01..Z05 ---
        check_case("Z01", "g07_abstained_before_restore_false", "G07_RESTORED_ABSTAINED_BEFORE", mut_b=lambda b: b["cases"]["G"]["matched_restoration"]["G07_RESTORED"].__setitem__("abstained_before_restore", False), corrupted_desc="False")
        check_case("Z02", "g07_delete_forecast_run_id", "G07_RESTORED_FC_RUN_ID", mut_b=lambda b: b["cases"]["G"]["matched_restoration"]["G07_RESTORED"].pop("forecast_run_id", None), corrupted_desc="deleted forecast_run_id")
        check_case("Z03", "g07_actionable_comm_recs_zero", "G07_RESTORED_DELTA_COMM_REC", mut_b=lambda b: b["cases"]["G"]["matched_restoration"]["G07_RESTORED"]["state_delta"].__setitem__("actionable_comm_recs", 0), corrupted_desc="0")
        def _z04(b):
            b["cases"]["G"]["matched_restoration"]["G07_RESTORED"].pop("before_sku", None)
            b["cases"]["G"]["matched_restoration"]["G07_RESTORED"].pop("after_sku", None)
        check_case("Z04", "g07_delete_both_skus", "G07_RESTORED_BEFORE_SKU", mut_b=_z04, corrupted_desc="deleted before_sku & after_sku")
        check_case("Z05", "g03_g04_stock_complete_after_false", "G03_G04_COMPLETE_AFTER", mut_b=lambda b: b["cases"]["G"]["matched_restoration"]["G03_G04_RESTORED"].__setitem__("stock_complete_after", False), corrupted_desc="False")
        # --- FINAL-R2 Restoration Reconciliation Controls R01..R05 ---
        check_case("R01", "g07_cross_sku_resource_substitution", "G02_G07_DISTINCT_RESOURCE_IDS", mut_b=lambda b: b["cases"]["G"]["matched_restoration"]["G07_RESTORED"].__setitem__("restored_resource_id", b["cases"]["G"]["matched_restoration"]["G02_RESTORED"]["restored_resource_id"]), corrupted_desc="G07 id replaced with G02 id")
        check_case("R02", "g07_after_demand_basis_trailing_fallback", "G07_RESTORED_AFTER_DEMAND_BASIS", mut_b=lambda b: b["cases"]["G"]["matched_restoration"]["G07_RESTORED"].__setitem__("after_demand_basis", "TRAILING_7D_FALLBACK"), corrupted_desc="TRAILING_7D_FALLBACK")
        check_case("R03", "g03_g04_state_delta_promo_recs_zero", "G03_G04_DELTA_PROMO_RECS", mut_b=lambda b: b["cases"]["G"]["matched_restoration"]["G03_G04_RESTORED"]["state_delta"].__setitem__("promo_recs", 0), corrupted_desc="0")
        check_case("R04", "g03_g04_stock_units_mismatch_1", "G03_G04_STOCK_EXACT_300", mut_b=lambda b: b["cases"]["G"]["matched_restoration"]["G03_G04_RESTORED"].__setitem__("after_available_stock_units", 1), corrupted_desc="300 -> 1")
        check_case("R05", "g03_g04_promo_action_invalid", "G03_G04_PROMO_ACTION_EXACT", mut_b=lambda b: b["cases"]["G"]["matched_restoration"]["G03_G04_RESTORED"].__setitem__("promo_action", "INVALID_ACTION"), corrupted_desc="INVALID_ACTION")

    all_ok = ast_check["independent"] and all(r["caught"] for r in results)
    report = {
        "phase": "UC4 Phase 5.1-FINAL-R2",
        "shared_evaluator_cli": "python -m scripts.r3cr2_evaluator",
        "oracle_independence_ast_check": ast_check,
        "clean_cli_returncode": clean_rc,
        "total_controls": len(results),
        "caught_count": sum(1 for r in results if r["caught"]),
        "all_have_nonzero_cli_rc": all(r["cli_returncode"] != 0 for r in results),
        "all_passed": all_ok,
        "controls": results,
    }
    (out_dir / "phase51-final-r2-integrated-negative-controls.json").write_text(json.dumps(report, indent=2), encoding="utf-8")
    print(f"PHASE51_FINAL_R2_NEG_OK={all_ok} CAUGHT={report['caught_count']}/{len(results)} ALL_NONZERO_RC={report['all_have_nonzero_cli_rc']}")
    return 0 if all_ok else 1


if __name__ == "__main__":
    raise SystemExit(main())
