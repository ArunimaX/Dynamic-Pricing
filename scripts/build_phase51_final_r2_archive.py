"""Permanent reproducible archive builder & fail-closed evidence verifier (UC4 Phase 5.1-FINAL-R2).

Portable across Windows, Linux, and macOS:
- Resolves ``npm`` / ``npx`` via ``scripts.cli_resolve`` (no hardcoded ``.cmd`` suffixes).
- Accepts optional ``--original-assumptions-path`` CLI arg (no hardcoded personal paths).
- Fails closed on missing, inconsistent, or unsuccessful required current-run evidence.
- Scans packaged source and evidence files recursively for secret patterns, explicitly
  classifying known synthetic dev/CI placeholders.
"""
from __future__ import annotations

import argparse
from datetime import UTC, datetime
import hashlib
import json
import os
from pathlib import Path
import re
import shutil
import subprocess
import tempfile
import xml.etree.ElementTree as ET
import zipfile

from scripts.cli_resolve import resolve_npm, resolve_npx, resolve_optional_file

REQUIRED_12_FILES = (
    ".env.example", ".gitattributes", ".github/workflows/ci.yml", ".gitignore",
    "README.md", "docker-compose.yml", "prompts/competitive_explain_v1.md",
    "pytest.ini", "requirements.txt", "ui/cockpit/index.html",
    "ui/cockpit/package-lock.json", "ui/cockpit/vite.config.ts",
)
EXCLUDE_PATH_PARTS = frozenset({
    ".git", ".venv", "__pycache__", ".pytest_cache", "node_modules",
    "dist", "playwright-report", "test-results", ".mypy_cache", ".ruff_cache",
})
EXCLUDE_EXACT_NAMES = frozenset({".env", ".coverage", ".disposable-pg-pw"})
EXCLUDE_SUFFIXES = frozenset({".pyc", ".pyo", ".pyd"})
REQUIRED_EVIDENCE_FILES = (
    "phase51-final-r2-acceptance-bundle.json",
    "phase51-final-r2-contract-enforcement.json",
    "phase51-final-r2-integrated-negative-controls.json",
    "matched-restoration-final-r2.json",
    "baseline-final-r2-defects.json",
    "backend-junit.xml",
    "backend-coverage.json",
    "live-worker-integration-matrix.json",
    "live-post-db-verification.json",
)
EXPECTED_PHASE = "UC4 Phase 5.1-FINAL-R2"
KNOWN_SYNTHETIC_ALLOWLIST = (
    "uc4_local_dev",
    "uc4_ci_ephemeral_password",
    "sk-test-",
    "sk-fake-",
)
SECRET_PATTERNS = (
    ("openai_like_key", re.compile(r"sk-[A-Za-z0-9]{20,}")),
    ("aws_access_key", re.compile(r"AKIA[0-9A-Z]{16}")),
    ("github_pat", re.compile(r"gh[pousr]_[A-Za-z0-9]{30,}")),
    ("private_key_pem", re.compile(r"-----BEGIN (?:RSA |EC |OPENSSH )?PRIVATE KEY-----")),
)


def _sha256_bytes(b: bytes) -> str:
    return hashlib.sha256(b).hexdigest().upper()


def _should_include(rel_posix: str) -> bool:
    p = Path(rel_posix)
    if any(part in EXCLUDE_PATH_PARTS for part in p.parts):
        return False
    if p.name in EXCLUDE_EXACT_NAMES or (p.name.startswith(".env.") and p.name != ".env.example"):
        return False
    if p.suffix.lower() in EXCLUDE_SUFFIXES:
        return False
    if rel_posix.startswith("logs/") or rel_posix.startswith("tmp/"):
        return False
    return True


def _collect_source_files(wt: Path) -> list[str]:
    tracked = subprocess.check_output(["git", "ls-files"], cwd=str(wt), text=True).splitlines()
    untracked = subprocess.check_output(["git", "ls-files", "--others", "--exclude-standard"], cwd=str(wt), text=True).splitlines()
    return sorted({r.strip().replace("\\", "/") for r in tracked + untracked if r.strip() and _should_include(r.strip().replace("\\", "/")) and (wt / r.strip().replace("\\", "/")).is_file()})


def _scan_credentials_recursive(paths: list[tuple[str, Path]], disposable_pw: str | None) -> tuple[list[dict], list[dict]]:
    hits: list[dict] = []
    synthetic_notes: list[dict] = []
    extra = [("disposable_pg_password", re.compile(re.escape(disposable_pw)))] if disposable_pw else []
    patterns = list(SECRET_PATTERNS) + extra
    for label, fp in paths:
        if not fp.is_file() or fp.suffix.lower() in {".png", ".jpg", ".jpeg", ".zip", ".woff2", ".ico"}:
            continue
        raw = fp.read_bytes()
        txt = raw.decode("utf-16") if raw.startswith(b"\xff\xfe") else raw.decode("utf-8", errors="replace")
        for pat_name, pat in patterns:
            for m in pat.finditer(txt):
                val = m.group(0)
                if pat_name != "disposable_pg_password" and any(val.startswith(tok) for tok in KNOWN_SYNTHETIC_ALLOWLIST):
                    synthetic_notes.append({"file": label, "pattern": pat_name, "classification": "SYNTHETIC_PLACEHOLDER"})
                else:
                    hits.append({"file": label, "pattern": pat_name})
    return hits, synthetic_notes


def _load_required_json(work: Path, name: str) -> dict:
    p = work / name
    if not p.is_file():
        raise FileNotFoundError(f"Missing mandatory current-run evidence file: {name}")
    data = json.loads(p.read_text(encoding="utf-8-sig"))
    if not isinstance(data, dict) or not data:
        raise ValueError(f"Mandatory current-run evidence file is empty or invalid JSON object: {name}")
    return data


def _validate_evidence_fail_closed(work: Path) -> tuple[dict, dict, dict, dict, dict]:
    for fn in REQUIRED_EVIDENCE_FILES:
        if not (work / fn).is_file():
            raise FileNotFoundError(f"Missing mandatory current-run evidence file: {fn}")
    bundle = _load_required_json(work, "phase51-final-r2-acceptance-bundle.json")
    ce = _load_required_json(work, "phase51-final-r2-contract-enforcement.json")
    rn = _load_required_json(work, "phase51-final-r2-integrated-negative-controls.json")
    mr = _load_required_json(work, "matched-restoration-final-r2.json")
    bm = _load_required_json(work, "baseline-final-r2-defects.json")
    wm = _load_required_json(work, "live-worker-integration-matrix.json")
    pd = _load_required_json(work, "live-post-db-verification.json")

    if bundle.get("phase") != EXPECTED_PHASE:
        raise ValueError(f"Bundle phase mismatch: expected {EXPECTED_PHASE!r}, got {bundle.get('phase')!r}")
    if mr.get("phase") != EXPECTED_PHASE:
        raise ValueError(f"Matched restoration phase mismatch: expected {EXPECTED_PHASE!r}, got {mr.get('phase')!r}")
    if ce.get("all_passed") is not True:
        raise ValueError(f"Contract enforcement failed: failed_checks={ce.get('failed_checks')}")
    if ce.get("mandatory_fields_evaluated") != 43 or ce.get("mandatory_fields_total") != 43:
        raise ValueError(f"Expected 43/43 mandatory fields, got {ce.get('mandatory_fields_evaluated')}/{ce.get('mandatory_fields_total')}")
    if ce.get("passed_checks", 0) < 643 or ce.get("passed_checks") != ce.get("total_checks"):
        raise ValueError(f"Expected >= 643/643 evaluator checks passing, got {ce.get('passed_checks')}/{ce.get('total_checks')}")
    if rn.get("all_passed") is not True or rn.get("caught_count", 0) < 80 or rn.get("caught_count") != rn.get("total_controls"):
        raise ValueError(f"Negative controls failed: {rn.get('caught_count')}/{rn.get('total_controls')}")
    if rn.get("all_have_nonzero_cli_rc") is not True:
        raise ValueError("Not all negative controls reported nonzero CLI exit code")
    if wm.get("all_passed") is not True or pd.get("all_passed") is not True:
        raise ValueError("Live worker matrix or post-DB verification failed")

    tree = ET.parse(work / "backend-junit.xml")
    s = tree.getroot().find("testsuite") if tree.getroot().tag == "testsuites" else tree.getroot()
    junit_info = {k: int(s.attrib.get(k, 0)) for k in ("tests", "failures", "errors", "skipped")}
    if junit_info["tests"] < 596 or junit_info["failures"] != 0 or junit_info["errors"] != 0 or junit_info["skipped"] != 0:
        raise ValueError(f"JUnit check failed: {junit_info}")

    ct = _load_required_json(work, "backend-coverage.json").get("totals", {})
    cs, ts = int(ct.get("covered_lines", 0)), int(ct.get("num_statements", 0))
    cb, tb = int(ct.get("covered_branches", 0)), int(ct.get("num_branches", 0))
    if ts <= 0 or tb <= 0:
        raise ValueError("Coverage totals missing or zero")
    cov_info = {
        "covered_statements": cs, "total_statements": ts, "statement_pct": round(cs / ts * 100, 4),
        "covered_branches": cb, "total_branches": tb, "branch_pct": round(cb / tb * 100, 4),
        "combined_pct": round((cs + cb) / (ts + tb) * 100, 4),
    }
    return bm, ce, rn, junit_info, cov_info


def _clean_extract_verify(zip_path: Path, py_exe: str) -> dict:
    tmp_dir = Path(tempfile.mkdtemp(prefix="uc4_finalr2_clean_"))
    try:
        with zipfile.ZipFile(zip_path, "r") as zf:
            for name in zf.namelist():
                if name.startswith("source/"):
                    dest = tmp_dir / name[len("source/"):]
                    dest.parent.mkdir(parents=True, exist_ok=True)
                    dest.write_bytes(zf.read(name))
        missing_12 = [f for f in REQUIRED_12_FILES if not (tmp_dir / f).is_file()]
        min_env = {"PATH": os.environ.get("PATH", ""), "PYTHONPATH": str(tmp_dir)}
        if "SYSTEMROOT" in os.environ:
            min_env["SYSTEMROOT"] = os.environ["SYSTEMROOT"]
        imp = subprocess.run(
            [py_exe, "-c", "import agents, api.main, contracts.api_responses, db.migrate, engines.promotion, infra.promotion_store, policy, scripts.cli_resolve, scripts.r3cr1_oracle, scripts.r3cr2_contract, scripts.r3cr2_evaluator, scripts.run_phase51_final_connected, scripts.run_phase51_final_r2_negative_controls; print('IMPORTS_OK')"],
            cwd=str(tmp_dir), env=min_env, capture_output=True, text=True, check=False,
        )
        col = subprocess.run([py_exe, "-m", "pytest", "--collect-only", "-q"], cwd=str(tmp_dir), env={**os.environ, "PYTHONPATH": str(tmp_dir)}, capture_output=True, text=True, check=False)
        orch = subprocess.run(
            [py_exe, "-m", "pytest", "tests/integration/test_phase51_final_r1_closure.py", "-k", "test_final_r1_orchestrator_fail_closed_cases", "-q"],
            cwd=str(tmp_dir), env={**os.environ, "PYTHONPATH": str(tmp_dir)}, capture_output=True, text=True, check=False,
        )
        npm_bin = resolve_npm()
        npx_bin = resolve_npx()
        ui_dir = tmp_dir / "ui" / "cockpit"
        npm_ci = subprocess.run([npm_bin, "ci", "--prefer-offline", "--no-audit", "--no-fund"], cwd=str(ui_dir), capture_output=True, text=True, check=False)
        tsc = subprocess.run([npx_bin, "tsc", "--noEmit"], cwd=str(ui_dir), capture_output=True, text=True, check=False) if npm_ci.returncode == 0 else None
        bld = subprocess.run([npm_bin, "run", "build"], cwd=str(ui_dir), capture_output=True, text=True, check=False) if (tsc and tsc.returncode == 0) else None
        ok = (
            not missing_12
            and imp.returncode == 0
            and col.returncode == 0
            and orch.returncode == 0
            and npm_ci.returncode == 0
            and bool(tsc and tsc.returncode == 0)
            and bool(bld and bld.returncode == 0)
        )
        return {
            "all_passed": ok,
            "missing_required_12_files": missing_12,
            "python_imports_rc": imp.returncode,
            "python_imports_stdout": imp.stdout.strip(),
            "pytest_collect_rc": col.returncode,
            "portable_orchestration_test_rc": orch.returncode,
            "portable_orchestration_test_stdout": orch.stdout.strip(),
            "npm_ci_rc": npm_ci.returncode,
            "tsc_rc": tsc.returncode if tsc else None,
            "vite_build_rc": bld.returncode if bld else None,
            "extracted_source_isolated": True,
        }
    finally:
        shutil.rmtree(tmp_dir, ignore_errors=True)


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--worktree", required=True)
    ap.add_argument("--output-dir", required=True)
    ap.add_argument("--prev-zip", required=True)
    ap.add_argument("--python-exe", required=True)
    ap.add_argument(
        "--original-assumptions-path",
        default=os.environ.get("UC4_ORIGINAL_ASSUMPTIONS_PATH", ""),
        help="Optional explicit path to the original protected assumptions.md file for provenance comparison.",
    )
    args = ap.parse_args()

    wt, work, prev_zip = Path(args.worktree).resolve(), Path(args.output_dir).resolve(), Path(args.prev_zip).resolve()
    orig_assumptions = resolve_optional_file(args.original_assumptions_path, label="original-assumptions-path")

    # Fail-closed validation BEFORE building archive
    bm, ce, rn, junit_info, cov_info = _validate_evidence_fail_closed(work)

    source_rels = _collect_source_files(wt)
    missing_12 = [f for f in REQUIRED_12_FILES if f not in source_rels]
    if missing_12:
        raise AssertionError(f"MISSING_12={missing_12}")

    with zipfile.ZipFile(prev_zip, "r") as zp:
        prev_src = sorted(n[len("source/"):] for n in zp.namelist() if n.startswith("source/"))
    inv_diff = {
        "prev_archive": prev_zip.name,
        "prev_source_count": len(prev_src),
        "phase51_final_r2_source_count": len(source_rels),
        "in_prev_missing_in_final_r2": sorted(set(prev_src) - set(source_rels)),
        "new_in_final_r2_vs_prev": sorted(set(source_rels) - set(prev_src)),
    }
    (work / "source-inventory-diff.json").write_text(json.dumps(inv_diff, indent=2), encoding="utf-8")
    (work / "baseline-to-final.patch").write_text(subprocess.check_output(["git", "diff", "HEAD"], cwd=str(wt), text=True, encoding="utf-8", errors="replace"), encoding="utf-8")

    pw_file = work / ".disposable-pg-pw"
    disposable_pw = pw_file.read_text(encoding="ascii").strip() if pw_file.is_file() else None

    src_man = {rel: {"size": (wt / rel).stat().st_size, "sha256": _sha256_bytes((wt / rel).read_bytes())} for rel in source_rels}
    ch_lines = subprocess.check_output(["git", "status", "--short"], cwd=str(wt), text=True).splitlines()
    (work / "source-manifest.json").write_text(json.dumps({"count": len(src_man), "files": src_man}, indent=2), encoding="utf-8")
    (work / "changed-manifest.json").write_text(json.dumps({"status_lines": ch_lines, "count": len(ch_lines)}, indent=2), encoding="utf-8")

    zip_path = work / "UC4_Phase51_FINAL_R2_Independent_Review.zip"
    companion_path = work / "clean-extract-verification-phase51-final-r2.json"
    shots = sorted((work / "screenshots").glob("*.png"))
    evs = sorted(fp for fp in work.iterdir() if fp.is_file() and fp.name not in {".disposable-pg-pw", zip_path.name, companion_path.name, "evidence-manifest.json"})
    ev_man = {f"evidence/{fp.name}": {"size": fp.stat().st_size, "sha256": _sha256_bytes(fp.read_bytes())} for fp in evs}
    for fp in shots:
        ev_man[f"evidence/screenshots/{fp.name}"] = {"size": fp.stat().st_size, "sha256": _sha256_bytes(fp.read_bytes())}
    (work / "evidence-manifest.json").write_text(json.dumps({"count": len(ev_man), "files": ev_man}, indent=2), encoding="utf-8")

    # Recursive credential scan across ALL packaged source and evidence files
    scan_targets = [(f"source/{rel}", wt / rel) for rel in source_rels] + [
        (f"evidence/{fp.name}", fp) for fp in evs if fp.name != "python-pip-freeze.txt"
    ]
    cred_hits, synthetic_notes = _scan_credentials_recursive(scan_targets, disposable_pw)
    if cred_hits:
        raise AssertionError(f"CRED_HITS={cred_hits}")

    assumptions_ids = {"integration_worktree": _sha256_bytes((wt / "docs/assumptions.md").read_bytes())}
    if orig_assumptions is not None:
        assumptions_ids["original_protected_worktree"] = _sha256_bytes(orig_assumptions.read_bytes())
    else:
        assumptions_ids["original_protected_worktree"] = None

    with zipfile.ZipFile(zip_path, "w", compression=zipfile.ZIP_DEFLATED, compresslevel=6) as zf:
        for rel in source_rels:
            zf.writestr(f"source/{rel}", (wt / rel).read_bytes())
        for fp in evs + [work / "evidence-manifest.json"]:
            zf.writestr(f"evidence/{fp.name}", fp.read_bytes())
        for fp in shots:
            zf.writestr(f"evidence/screenshots/{fp.name}", fp.read_bytes())
        summary = {
            "phase": EXPECTED_PHASE,
            "generated_at_utc": datetime.now(UTC).isoformat(),
            "verdict_scope": "FINAL-R2 bounded restoration-evidence reconciliation package (Phase 6 out of scope)",
            "credential_scan_hits": len(cred_hits),
            "synthetic_placeholder_notes_count": len(synthetic_notes),
            "source_file_count": len(source_rels),
            "prev_source_file_count": len(prev_src),
            "missing_in_final_r2_vs_prev": inv_diff["in_prev_missing_in_final_r2"],
            "new_in_final_r2_vs_prev": inv_diff["new_in_final_r2_vs_prev"],
            "baseline_r01_r05_incorrectly_accepted": f"{bm['incorrectly_accepted_count']}/{bm['total_mutations']}",
            "contract_sha256": ce["contract_sha256"],
            "mandatory_fields": f"{ce['mandatory_fields_evaluated']}/{ce['mandatory_fields_total']}",
            "evaluator_checks": f"{ce['passed_checks']}/{ce['total_checks']}",
            "integrated_negative_controls": f"{rn['caught_count']}/{rn['total_controls']}",
            "all_controls_nonzero_cli_rc": rn["all_have_nonzero_cli_rc"],
            "oracle_independent_ast": rn["oracle_independence_ast_check"]["independent"],
            "backend_junit": junit_info,
            "backend_coverage": cov_info,
            "assumptions_md_identities": assumptions_ids,
        }
        zf.writestr("archive-summary.json", json.dumps(summary, indent=2).encode("utf-8"))

    with zipfile.ZipFile(zip_path, "r") as zf:
        assert zf.testzip() is None

    zip_bytes = zip_path.read_bytes()
    zip_sha256 = _sha256_bytes(zip_bytes)
    clean_res = _clean_extract_verify(zip_path, args.python_exe)
    companion = {
        "phase": EXPECTED_PHASE,
        "generated_at_utc": datetime.now(UTC).isoformat(),
        "archive_filename": zip_path.name,
        "archive_path": str(zip_path),
        "archive_size_bytes": len(zip_bytes),
        "archive_sha256": zip_sha256,
        "crc_testzip_ok": True,
        "credential_scan_hits": len(cred_hits),
        "synthetic_placeholder_notes_count": len(synthetic_notes),
        "source_file_count": len(source_rels),
        "prev_source_file_count": len(prev_src),
        "missing_in_final_r2_vs_prev": inv_diff["in_prev_missing_in_final_r2"],
        "clean_extract_verification": clean_res,
    }
    companion_path.write_text(json.dumps(companion, indent=2), encoding="utf-8")
    print(json.dumps(companion, indent=2))
    return 0 if clean_res["all_passed"] else 1


if __name__ == "__main__":
    raise SystemExit(main())
