"""Permanent UC4 Phase 5.1-FINAL-R1/R2 Portable Regression Tests.

Covers:
- FINAL-D02: Genuine TRAILING_7D_FALLBACK documentation vs genuine MISSING_DEMAND_EVIDENCE abstention
  and restored <= BDATE eligible forecast on SKU G07, plus authoritative SQL readback on G02/G07/G03.
- FINAL-D03: Fail-closed orchestrator subprocess tests (all 4 mandatory cases) using
  repository-contained deterministic fixtures (ZERO dependence on external Windows paths!):
  1. Unexpected child failure causes final acceptance failure (nonzero rc).
  2. Pre-existing successful bundle CANNOT mask child failure.
  3. Missing newly generated evidence causes failure.
  4. Valid fresh execution with matching execution_id succeeds.
"""
from __future__ import annotations

import json
from pathlib import Path
import sys

import pytest

from scripts.run_phase51_final_connected import orchestrate_final_acceptance, run_matched_abstention_restorations_r1

FIXTURES_DIR = Path(__file__).resolve().parent.parent / "fixtures"
PORTABLE_CONTRACT = FIXTURES_DIR / "phase51_final_r2_contract_v3.json"
PORTABLE_BUNDLE = FIXTURES_DIR / "phase51_final_r2_bundle_tpl.json"

pytestmark = pytest.mark.integration


def test_final_r1_g07_trailing_fallback_and_abstention(test_db_url: str) -> None:
    mr = run_matched_abstention_restorations_r1(test_db_url)
    assert mr["G07_FALLBACK_POLICY_DOC"]["demand_basis"] == "TRAILING_7D_FALLBACK"
    assert mr["G07_RESTORED"]["before_demand_basis"] == "MISSING_DEMAND_EVIDENCE"
    assert mr["G07_RESTORED"]["after_demand_basis"] == "PERSISTED_FORECAST_BY_STORE"
    assert mr["G07_RESTORED"]["abstained_before_restore"] is True
    assert mr["G07_RESTORED"]["state_delta"]["actionable_comm_recs"] == 1
    assert mr["G07_RESTORED"]["sql_readback"]["recommendation_id"] == mr["G07_RESTORED"]["restored_resource_id"]
    assert mr["G07_RESTORED"]["sql_readback"]["demand_basis"] == "PERSISTED_FORECAST_BY_STORE"
    assert mr["G02_RESTORED"]["sql_readback"]["recommendation_id"] == mr["G02_RESTORED"]["restored_resource_id"]
    assert mr["G02_RESTORED"]["restored_resource_id"] != mr["G07_RESTORED"]["restored_resource_id"]
    assert mr["G03_G04_RESTORED"]["inventory_rows_by_store"] == {"S-MR1": 150, "S-MR2": 150}
    assert mr["G03_G04_RESTORED"]["evidence_loader_stock_units"] == 300
    assert mr["G03_G04_RESTORED"]["after_available_stock_units"] == 300
    assert mr["G03_G04_RESTORED"]["sql_readback"]["available_stock_units"] == 300
    assert mr["G03_G04_RESTORED"]["promo_action"] == "ESCALATE_REVIEW"
    assert mr["G03_G04_RESTORED"]["state_delta"]["promo_recs"] == 1
    assert mr["G03_G04_RESTORED"]["state_delta"]["reservations"] == 1


def test_final_r1_orchestrator_fail_closed_cases(tmp_path: Path) -> None:
    assert PORTABLE_CONTRACT.is_file(), f"Missing portable fixture: {PORTABLE_CONTRACT}"
    assert PORTABLE_BUNDLE.is_file(), f"Missing portable fixture: {PORTABLE_BUNDLE}"

    # Case 1: Unexpected child failure propagates nonzero rc
    out1 = tmp_path / "c1"
    rc1, rep1 = orchestrate_final_acceptance(
        base_db_url="postgresql://unused", output_dir=out1, contract_file=PORTABLE_CONTRACT,
        child_cmd=[sys.executable, "-c", "import sys; sys.exit(7)"], skip_restoration=True,
    )
    assert rc1 == 7 and rep1["all_passed"] is False and rep1["error_code"] == "CHILD_RUNNER_FAILED"

    # Case 2: Pre-existing successful bundle in output_dir CANNOT mask child failure!
    out2 = tmp_path / "c2"
    out2.mkdir(parents=True)
    (out2 / "r3cr4-acceptance-bundle.json").write_text(PORTABLE_BUNDLE.read_text(encoding="utf-8"), encoding="utf-8")
    rc2, rep2 = orchestrate_final_acceptance(
        base_db_url="postgresql://unused", output_dir=out2, contract_file=PORTABLE_CONTRACT,
        child_cmd=[sys.executable, "-c", "import sys; sys.exit(3)"], skip_restoration=True,
    )
    assert rc2 == 3 and rep2["all_passed"] is False and rep2["error_code"] == "CHILD_RUNNER_FAILED"

    # Case 3: Child exits 0 WITHOUT writing fresh bundle -> CHILD_BUNDLE_MISSING
    out3 = tmp_path / "c3"
    rc3, rep3 = orchestrate_final_acceptance(
        base_db_url="postgresql://unused", output_dir=out3, contract_file=PORTABLE_CONTRACT,
        child_cmd=[sys.executable, "-c", "pass"], skip_restoration=True,
    )
    assert rc3 != 0 and rep3["all_passed"] is False and rep3["error_code"] == "CHILD_BUNDLE_MISSING"

    # Case 4: Valid fresh execution matching exec_id succeeds (using portable fixture bundle)
    out4 = tmp_path / "c4"
    out4.mkdir(parents=True)
    clean_b = json.loads(PORTABLE_BUNDLE.read_text(encoding="utf-8"))
    tpl_p = tmp_path / "tpl_bundle.json"
    tpl_p.write_text(json.dumps(clean_b), encoding="utf-8")
    writer_code = (
        "import json, pathlib; "
        f"out = pathlib.Path({str(out4)!r}); "
        "rd = sorted(out.glob('run_*'))[-1]; "
        "eid = rd.name[len('run_'):]; "
        f"b = json.loads(pathlib.Path({str(tpl_p)!r}).read_text(encoding='utf-8')); "
        "b['execution_id'] = eid; "
        "(rd / 'r3cr4-acceptance-bundle.json').write_text(json.dumps(b), encoding='utf-8')"
    )
    rc4, rep4 = orchestrate_final_acceptance(
        base_db_url="postgresql://unused", output_dir=out4, contract_file=PORTABLE_CONTRACT,
        child_cmd=[sys.executable, "-c", writer_code], skip_restoration=True,
    )
    assert rc4 == 0 and rep4["all_passed"] is True, f"Case 4 failed: rc={rc4} failed={rep4.get('failed_checks')}"
