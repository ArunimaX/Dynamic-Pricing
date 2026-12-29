"""Permanent R3C Negative & Mutation Controls Runner (all 15 defect classes + oracle AST check).

Verifies:
1. `scripts/r3c_financial_oracle.py` imports ZERO modules from engines/agents/contracts/mockworld.
2. Each of the 15 defect classes injected via real CLI `scripts.run_r3c_connected_acceptance --inject-defect <D>`
   exits nonzero with a structured JSON failure naming the expected oracle check ID.
"""
from __future__ import annotations

import argparse
import ast
import json
import os
from pathlib import Path
import subprocess
import sys
from typing import Any

from scripts.r3c_financial_oracle import ALL_DEFECT_CLASSES

EXPECTED_CHECK_BY_DEFECT: dict[str, str] = {
    "WRONG_COST_FX": "COST_FX_PROJECTION",
    "WRONG_FULFILLED_QTY": "FULFILLED_QTY",
    "MISSING_HOLD": "USABLE_ATP_WITH_HOLDS",
    "INFLATED_DEMAND": "DEMAND_UNITS",
    "INVALID_DURATION": "WINDOW_DURATION_VALID",
    "FUNDING_EXCEEDS_CAP": "FUNDING_WITHIN_CAP",
    "MISSING_FIXED_COST": "FIXED_COST",
    "WRONG_SIGN_DELTA": "DELTA_SIGN_AND_VALUE",
    "WRONG_SELECTED_ACTION": "SELECTED_ACTION",
    "BROKEN_PROMO_LINEAGE": "PROMO_LINEAGE_REF",
    "UNRELATED_UPSTREAM_REC": "UPSTREAM_SKU_MATCH",
    "DUPLICATE_DECISION_EVENT_RECEIPT": "RECEIPT_COUNT_EXACT",
    "STALE_APPROVAL_ACCEPTED": "STALE_APPROVAL_REJECTED",
    "MISSING_AUDIT_RECORD": "AUDIT_CHAIN_VALID",
    "DELIVERY_WITHOUT_BUSINESS_EFFECT": "DELIVERY_HAS_BUSINESS_EFFECT",
}

FORBIDDEN_IMPORT_ROOTS = frozenset({"engines", "agents", "contracts", "mockworld"})


def check_oracle_independence(oracle_path: Path) -> dict[str, Any]:
    tree = ast.parse(oracle_path.read_text(encoding="utf-8"))
    found_forbidden: list[str] = []
    imported: list[str] = []
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            for alias in node.names:
                imported.append(alias.name)
                if alias.name.split(".")[0] in FORBIDDEN_IMPORT_ROOTS:
                    found_forbidden.append(alias.name)
        elif isinstance(node, ast.ImportFrom) and node.module:
            imported.append(node.module)
            if node.module.split(".")[0] in FORBIDDEN_IMPORT_ROOTS:
                found_forbidden.append(node.module)
    return {
        "oracle_file": str(oracle_path),
        "imported_modules": sorted(set(imported)),
        "forbidden_imports_found": sorted(set(found_forbidden)),
        "independent": len(found_forbidden) == 0,
    }


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--base-db-url", required=True)
    ap.add_argument("--output-dir", required=True)
    args = ap.parse_args()

    out_dir = Path(args.output_dir)
    out_dir.mkdir(parents=True, exist_ok=True)
    repo_root = Path(__file__).resolve().parent.parent
    ast_check = check_oracle_independence(repo_root / "scripts" / "r3c_financial_oracle.py")

    results: list[dict[str, Any]] = []
    env = {**os.environ, "PYTHONPATH": str(repo_root)}
    for defect in ALL_DEFECT_CLASSES:
        expected_check = EXPECTED_CHECK_BY_DEFECT[defect]
        proc = subprocess.run(
            [
                sys.executable, "-m", "scripts.run_r3c_connected_acceptance",
                "--base-db-url", args.base_db_url,
                "--output-dir", str(out_dir),
                "--inject-defect", defect,
            ],
            cwd=str(repo_root),
            env=env,
            capture_output=True, text=True, check=False,
        )
        json_line = next((ln for ln in proc.stdout.splitlines() if ln.strip().startswith("{")), "{}")
        payload = json.loads(json_line)
        failed_ids = [fc["check_id"] for fc in payload.get("failed_checks", [])]
        caught_exact = (
            proc.returncode != 0
            and bool(payload.get("caught"))
            and expected_check in failed_ids
        )
        results.append({
            "defect_class": defect,
            "expected_check_id": expected_check,
            "observed_failed_checks": failed_ids,
            "cli_returncode": proc.returncode,
            "caught_exact": caught_exact,
        })
        print(f"DEFECT={defect} RC={proc.returncode} CAUGHT_EXACT={caught_exact} FAILED={failed_ids}")

    all_ok = ast_check["independent"] and len(results) == 15 and all(r["caught_exact"] for r in results)
    report = {
        "phase": "UC4 Phase 5.1-R3C",
        "oracle_independence_ast_check": ast_check,
        "total_defect_classes": len(results),
        "caught_exact_count": sum(1 for r in results if r["caught_exact"]),
        "all_passed": all_ok,
        "controls": results,
    }
    (out_dir / "r3c-negative-controls-matrix.json").write_text(json.dumps(report, indent=2), encoding="utf-8")
    print(f"R3C_NEGATIVE_CONTROLS_OK={all_ok} CAUGHT={report['caught_exact_count']}/15 ORACLE_INDEP={ast_check['independent']}")
    return 0 if all_ok else 1


if __name__ == "__main__":
    raise SystemExit(main())
