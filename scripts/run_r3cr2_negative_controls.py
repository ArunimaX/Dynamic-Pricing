"""Permanent R3C-R2 Integrated CLI Negative & Mutation Controls (33 REAL CLI invocations!).

ZERO separate negative-control validators. ZERO handcrafted clean dicts.
Every single control mutates an isolated copy of the REAL captured `r3cr2-acceptance-bundle.json`
or `r3cr2-business-case-contract-v3.json` and executes the genuine CLI:
  python -m scripts.r3cr2_evaluator --bundle <mut.json> --contract <mut_c.json>
requiring actual nonzero process return code and exact expected failing check/error code!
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


def _run_cli(repo_root: Path, bundle_p: Path, contract_p: Path) -> tuple[int, dict[str, Any], list[str]]:
    argv = [sys.executable, "-m", "scripts.r3cr2_evaluator", "--bundle", str(bundle_p), "--contract", str(contract_p)]
    proc = subprocess.run(argv, cwd=str(repo_root), env={**os.environ, "PYTHONPATH": str(repo_root)}, capture_output=True, text=True, check=False)
    last = [ln for ln in proc.stdout.splitlines() if ln.strip().startswith("{")]
    payload = json.loads(last[-1]) if last else {"raw": proc.stdout + proc.stderr}
    return proc.returncode, payload, ["python", "-m", "scripts.r3cr2_evaluator", "--bundle", bundle_p.name, "--contract", contract_p.name]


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

    with tempfile.TemporaryDirectory(prefix="uc4_r2_neg_") as td:
        tdir = Path(td)
        clean_b = tdir / "clean_bundle.json"
        clean_c = tdir / "clean_contract.json"
        clean_b.write_text(json.dumps(bundle), encoding="utf-8")
        clean_c.write_text(json.dumps(contract), encoding="utf-8")

        # Sanity: clean CLI run MUST return 0!
        clean_rc, clean_pay, _ = _run_cli(repo_root, clean_b, clean_c)
        assert clean_rc == 0 and clean_pay.get("all_passed") is True, f"Clean CLI failed: rc={clean_rc} {clean_pay}"

        def check_case(cid: str, name: str, exp_fail: str, mut_b: Callable[[dict], None] | None = None, mut_c: Callable[[dict], Any] | None = None, raw_contract_text: str | None = None, missing_contract: bool = False, corrupted_desc: str = "") -> None:
            bp = clean_b
            cp = clean_c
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

            rc, pay, cmd = _run_cli(repo_root, bp, cp)
            obs_fails = list(pay.get("failed_checks") or [])
            if pay.get("error_code"):
                obs_fails.append(pay["error_code"])
            caught = (rc != 0) and (exp_fail in obs_fails) and (pay.get("all_passed") is False)
            results.append({
                "id": cid, "name": name, "invocation": " ".join(cmd),
                "cli_returncode": rc, "expected_fail": exp_fail,
                "observed_fails": obs_fails, "corrupted_value": corrupted_desc,
                "caught": caught, "verdict": "PASS_CAUGHT" if caught else "FAIL_MISSED",
            })
            print(f"{cid} {name}: rc={rc} caught={caught} exp={exp_fail} obs={obs_fails}")

        # Contract & digest controls (incl. validly re-digested financially wrong contract & all 6 prior discrepancies!)
        check_case("NC-01", "missing_contract", "CONTRACT_MISSING", missing_contract=True, corrupted_desc="missing file")
        def _tamper_no_redigest(c): c["cases"]["F"]["expected_final_action"] = "MATCH_COMPETITOR"
        check_case("NC-02", "tampered_contract_digest", "CONTRACT_DIGEST_MISMATCH", mut_c=_tamper_no_redigest, corrupted_desc="F.action mutated without re-digest")
        check_case("NC-03", "duplicate_case_key", "CONTRACT_DUPLICATE_KEY", raw_contract_text='{"contract_id":"x","version":"1","cases":{"A":{},"A":{}},"contract_sha256":"x"}', corrupted_desc="duplicate A")
        def _miss_fin(c):
            del c["cases"]["A"]["expected_financials"]["hold_contrib"]
            return _redigest(c)
        check_case("NC-04", "missing_mandatory_financial_field", "CONTRACT_MISSING_FINANCIAL_FIELD", mut_c=_miss_fin, corrupted_desc="A.hold_contrib removed")
        def _unk_fin(c):
            c["cases"]["A"]["expected_financials"]["rogue_extra"] = "1.00"
            return _redigest(c)
        check_case("NC-05", "unknown_mandatory_financial_field", "CONTRACT_UNKNOWN_FINANCIAL_FIELD", mut_c=_unk_fin, corrupted_desc="A.rogue_extra added")
        def _bad_prec(c):
            c["cases"]["A"]["expected_financials"]["match_contrib"] = "538.2"
            return _redigest(c)
        check_case("NC-06", "wrong_financial_precision", "CONTRACT_WRONG_PRECISION", mut_c=_bad_prec, corrupted_desc="538.2 (1dp) vs 2dp")

        # Validly re-digested financially incorrect contract + all 6 previously ignored discrepancies!
        check_case("NC-07", "redigested_wrong_a_match_contrib_001", "CONTRACT_A_match_contrib", mut_c=lambda c: _redigest({**c, "cases": {**c["cases"], "A": {**c["cases"]["A"], "expected_financials": {**c["cases"]["A"]["expected_financials"], "match_contrib": "0.01"}}}}), corrupted_desc="0.01")
        check_case("NC-08", "prior_disc_a_match_contrib_540", "CONTRACT_A_match_contrib", mut_c=lambda c: _redigest({**c, "cases": {**c["cases"], "A": {**c["cases"]["A"], "expected_financials": {**c["cases"]["A"]["expected_financials"], "match_contrib": "540.00"}}}}), corrupted_desc="540.00")
        check_case("NC-09", "prior_disc_a_match_net_17260", "CONTRACT_A_match_net_low", mut_c=lambda c: _redigest({**c, "cases": {**c["cases"], "A": {**c["cases"]["A"], "expected_financials": {**c["cases"]["A"]["expected_financials"], "match_net_low": "172.60"}}}}), corrupted_desc="172.60")
        check_case("NC-10", "prior_disc_b1_match_contrib_285", "CONTRACT_B_b1_match_contrib", mut_c=lambda c: _redigest({**c, "cases": {**c["cases"], "B": {**c["cases"]["B"], "expected_financials": {**c["cases"]["B"]["expected_financials"], "b1_match_contrib": "285.00"}}}}), corrupted_desc="285.00")
        check_case("NC-11", "prior_disc_b1_match_net_m95", "CONTRACT_B_b1_match_net_low", mut_c=lambda c: _redigest({**c, "cases": {**c["cases"], "B": {**c["cases"]["B"], "expected_financials": {**c["cases"]["B"]["expected_financials"], "b1_match_net_low": "-95.00"}}}}), corrupted_desc="-95.00")
        check_case("NC-12", "prior_disc_f_match_tx_low_7660", "CONTRACT_F_match_tx_net_low", mut_c=lambda c: _redigest({**c, "cases": {**c["cases"], "F": {**c["cases"]["F"], "expected_financials": {**c["cases"]["F"]["expected_financials"], "match_tx_net_low": "76.60"}}}}), corrupted_desc="76.60")
        check_case("NC-13", "prior_disc_f_match_tx_high_8060", "CONTRACT_F_match_tx_net_high", mut_c=lambda c: _redigest({**c, "cases": {**c["cases"], "F": {**c["cases"]["F"], "expected_financials": {**c["cases"]["F"]["expected_financials"], "match_tx_net_high": "80.60"}}}}), corrupted_desc="80.60")

        # Bundle mutations evaluated by the EXACT SAME CLI!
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

    all_ok = ast_check["independent"] and all(r["caught"] for r in results)
    report = {
        "phase": "UC4 Phase 5.1-R3C-R2",
        "shared_evaluator_cli": "python -m scripts.r3cr2_evaluator",
        "oracle_independence_ast_check": ast_check,
        "clean_cli_returncode": clean_rc,
        "total_controls": len(results),
        "caught_count": sum(1 for r in results if r["caught"]),
        "all_have_nonzero_cli_rc": all(r["cli_returncode"] != 0 for r in results),
        "all_passed": all_ok,
        "controls": results,
    }
    (out_dir / "integrated-negative-controls.json").write_text(json.dumps(report, indent=2), encoding="utf-8")
    print(f"R3CR2_NEG_OK={all_ok} CAUGHT={report['caught_count']}/{len(results)} ALL_NONZERO_RC={report['all_have_nonzero_cli_rc']}")
    return 0 if all_ok else 1


if __name__ == "__main__":
    raise SystemExit(main())
