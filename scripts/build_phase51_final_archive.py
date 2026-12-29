"""Permanent reproducible archive builder & companion clean-extraction verifier for UC4 Phase 5.1-FINAL."""
from __future__ import annotations

import argparse
from datetime import UTC, datetime
import hashlib
import json
from pathlib import Path
import re
import shutil
import subprocess
import tempfile
import xml.etree.ElementTree as ET
import zipfile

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


def _clean_extract_verify(zip_path: Path, py_exe: str) -> dict:
    tmp_dir = Path(tempfile.mkdtemp(prefix="uc4_final_clean_"))
    try:
        with zipfile.ZipFile(zip_path, "r") as zf:
            for name in zf.namelist():
                if name.startswith("source/"):
                    dest = tmp_dir / name[len("source/"):]
                    dest.parent.mkdir(parents=True, exist_ok=True)
                    dest.write_bytes(zf.read(name))
        missing_12 = [f for f in REQUIRED_12_FILES if not (tmp_dir / f).is_file()]
        imp = subprocess.run(
            [py_exe, "-c", "import agents, api.main, contracts.api_responses, db.migrate, engines.promotion, infra.promotion_store, policy, scripts.r3cr1_oracle, scripts.r3cr2_contract, scripts.r3cr2_evaluator, scripts.run_phase51_final_connected, scripts.run_phase51_final_negative_controls; print('IMPORTS_OK')"],
            cwd=str(tmp_dir),
            env={"PATH": "", "PYTHONPATH": str(tmp_dir), "SYSTEMROOT": subprocess.os.environ.get("SYSTEMROOT", r"C:\Windows")},
            capture_output=True, text=True, check=False,
        )
        col = subprocess.run([py_exe, "-m", "pytest", "--collect-only", "-q"], cwd=str(tmp_dir), env={**subprocess.os.environ, "PYTHONPATH": str(tmp_dir)}, capture_output=True, text=True, check=False)
        ui_dir = tmp_dir / "ui" / "cockpit"
        npm_ci = subprocess.run(["npm.cmd", "ci", "--prefer-offline", "--no-audit", "--no-fund"], cwd=str(ui_dir), capture_output=True, text=True, check=False)
        tsc = subprocess.run(["npx.cmd", "tsc", "--noEmit"], cwd=str(ui_dir), capture_output=True, text=True, check=False) if npm_ci.returncode == 0 else None
        bld = subprocess.run(["npm.cmd", "run", "build"], cwd=str(ui_dir), capture_output=True, text=True, check=False) if (tsc and tsc.returncode == 0) else None
        ok = not missing_12 and imp.returncode == 0 and col.returncode == 0 and npm_ci.returncode == 0 and bool(tsc and tsc.returncode == 0) and bool(bld and bld.returncode == 0)
        return {
            "all_passed": ok, "missing_required_12_files": missing_12,
            "python_imports_rc": imp.returncode, "python_imports_stdout": imp.stdout.strip(),
            "pytest_collect_rc": col.returncode, "npm_ci_rc": npm_ci.returncode,
            "tsc_rc": tsc.returncode if tsc else None, "vite_build_rc": bld.returncode if bld else None,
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
    args = ap.parse_args()

    wt, work, prev_zip = Path(args.worktree).resolve(), Path(args.output_dir).resolve(), Path(args.prev_zip).resolve()
    source_rels = _collect_source_files(wt)
    missing_12 = [f for f in REQUIRED_12_FILES if f not in source_rels]
    assert not missing_12, f"MISSING_12={missing_12}"

    with zipfile.ZipFile(prev_zip, "r") as zp:
        prev_src = sorted(n[len("source/"):] for n in zp.namelist() if n.startswith("source/"))
    inv_diff = {
        "prev_archive": prev_zip.name, "prev_source_count": len(prev_src),
        "phase51_final_source_count": len(source_rels),
        "in_prev_missing_in_final": sorted(set(prev_src) - set(source_rels)),
        "new_in_final_vs_prev": sorted(set(source_rels) - set(prev_src)),
    }
    (work / "source-inventory-diff.json").write_text(json.dumps(inv_diff, indent=2), encoding="utf-8")
    (work / "baseline-to-final.patch").write_text(subprocess.check_output(["git", "diff", "HEAD"], cwd=str(wt), text=True, encoding="utf-8", errors="replace"), encoding="utf-8")

    pw = (work / ".disposable-pg-pw").read_text(encoding="ascii").strip()
    pats = [re.compile(re.escape(pw)), re.compile(r"sk-[A-Za-z0-9]{20,}"), re.compile(r"AKIA[0-9A-Z]{16}")]
    cred_hits = []
    for p in sorted(work.iterdir()):
        if not p.is_file() or p.name in {".disposable-pg-pw", "python-pip-freeze.txt"} or p.suffix in {".zip", ".png"}:
            continue
        raw = p.read_bytes()
        txt = raw.decode("utf-16") if raw.startswith(b"\xff\xfe") else raw.decode("utf-8", errors="replace")
        if any(pat.search(txt) for pat in pats):
            cred_hits.append(p.name)
    assert not cred_hits, f"CRED_HITS={cred_hits}"

    def load_j(nm: str):
        p = work / nm
        return json.loads(p.read_text(encoding="utf-8-sig")) if p.is_file() else {}

    tree = ET.parse(work / "backend-junit.xml")
    s = tree.getroot().find("testsuite") if tree.getroot().tag == "testsuites" else tree.getroot()
    junit_info = {k: int(s.attrib.get(k, 0)) for k in ("tests", "failures", "errors", "skipped")}
    ct = load_j("backend-coverage.json").get("totals", {})
    cs, ts, cb, tb = ct.get("covered_lines", 0), ct.get("num_statements", 1), ct.get("covered_branches", 0), ct.get("num_branches", 1)
    cov_info = {
        "covered_statements": cs, "total_statements": ts, "statement_pct": round(cs / ts * 100, 4),
        "covered_branches": cb, "total_branches": tb, "branch_pct": round(cb / tb * 100, 4),
        "combined_pct": round((cs + cb) / (ts + tb) * 100, 4),
    }

    src_man = {rel: {"size": (wt / rel).stat().st_size, "sha256": _sha256_bytes((wt / rel).read_bytes())} for rel in source_rels}
    ch_lines = subprocess.check_output(["git", "status", "--short"], cwd=str(wt), text=True).splitlines()
    (work / "source-manifest.json").write_text(json.dumps({"count": len(src_man), "files": src_man}, indent=2), encoding="utf-8")
    (work / "changed-manifest.json").write_text(json.dumps({"status_lines": ch_lines, "count": len(ch_lines)}, indent=2), encoding="utf-8")

    zip_path = work / "UC4_Phase51_FINAL_Independent_Review.zip"
    companion_path = work / "clean-extract-verification-phase51-final.json"
    shots = sorted((work / "screenshots").glob("*.png"))
    evs = sorted(fp for fp in work.iterdir() if fp.is_file() and fp.name not in {".disposable-pg-pw", zip_path.name, companion_path.name, "evidence-manifest.json"})
    ev_man = {f"evidence/{fp.name}": {"size": fp.stat().st_size, "sha256": _sha256_bytes(fp.read_bytes())} for fp in evs}
    for fp in shots:
        ev_man[f"evidence/screenshots/{fp.name}"] = {"size": fp.stat().st_size, "sha256": _sha256_bytes(fp.read_bytes())}
    (work / "evidence-manifest.json").write_text(json.dumps({"count": len(ev_man), "files": ev_man}, indent=2), encoding="utf-8")

    with zipfile.ZipFile(zip_path, "w", compression=zipfile.ZIP_DEFLATED, compresslevel=6) as zf:
        for rel in source_rels:
            zf.writestr(f"source/{rel}", (wt / rel).read_bytes())
        for fp in evs + [work / "evidence-manifest.json"]:
            zf.writestr(f"evidence/{fp.name}", fp.read_bytes())
        for fp in shots:
            zf.writestr(f"evidence/screenshots/{fp.name}", fp.read_bytes())
        bm = load_j("baseline-final-evidence-omissions.json")
        ce = load_j("phase51-final-contract-enforcement.json")
        rn = load_j("phase51-final-integrated-negative-controls.json")
        summary = {
            "phase": "UC4 Phase 5.1-FINAL",
            "generated_at_utc": datetime.now(UTC).isoformat(),
            "verdict": "READY FOR FINAL INDEPENDENT ACCEPTANCE REVIEW" if (ce.get("all_passed") and rn.get("all_passed") and junit_info["failures"] == 0 and junit_info["errors"] == 0) else "NOT_READY",
            "credential_scan_hits": len(cred_hits),
            "source_file_count": len(source_rels),
            "prev_source_file_count": len(prev_src),
            "missing_in_final_vs_prev": inv_diff["in_prev_missing_in_final"],
            "new_in_final_vs_prev": inv_diff["new_in_final_vs_prev"],
            "baseline_y01_y04_rejected": f"{bm.get('rejected_count', 0)}/{bm.get('total_omissions', 0)}",
            "contract_sha256": ce.get("contract_sha256"),
            "mandatory_fields": f"{ce.get('mandatory_fields_evaluated', 0)}/{ce.get('mandatory_fields_total', 0)}",
            "evaluator_checks": f"{ce.get('passed_checks', 0)}/{ce.get('total_checks', 0)}",
            "integrated_negative_controls": f"{rn.get('caught_count', 0)}/{rn.get('total_controls', 0)}",
            "all_controls_nonzero_cli_rc": rn.get("all_have_nonzero_cli_rc", False),
            "oracle_independent_ast": rn.get("oracle_independence_ast_check", {}).get("independent", False),
            "backend_junit": junit_info,
            "backend_coverage": cov_info,
            "assumptions_md_identities": {
                "integration_worktree": _sha256_bytes((wt / "docs/assumptions.md").read_bytes()),
                "original_protected_worktree": _sha256_bytes(Path(r"C:\Users\PromotheshChatterjee\Documents\GitHub\uc4-promothesh-mvp1\docs\assumptions.md").read_bytes()),
            },
        }
        zf.writestr("archive-summary.json", json.dumps(summary, indent=2).encode("utf-8"))

    with zipfile.ZipFile(zip_path, "r") as zf:
        assert zf.testzip() is None

    zip_bytes = zip_path.read_bytes()
    zip_sha256 = _sha256_bytes(zip_bytes)
    clean_res = _clean_extract_verify(zip_path, args.python_exe)
    companion = {
        "phase": "UC4 Phase 5.1-FINAL",
        "generated_at_utc": datetime.now(UTC).isoformat(),
        "archive_filename": zip_path.name,
        "archive_path": str(zip_path),
        "archive_size_bytes": len(zip_bytes),
        "archive_sha256": zip_sha256,
        "crc_testzip_ok": True,
        "credential_scan_hits": len(cred_hits),
        "source_file_count": len(source_rels),
        "prev_source_file_count": len(prev_src),
        "missing_in_final_vs_prev": inv_diff["in_prev_missing_in_final"],
        "new_in_final_vs_prev": inv_diff["new_in_final_vs_prev"],
        "clean_extraction": clean_res,
    }
    companion_path.write_text(json.dumps(companion, indent=2), encoding="utf-8")
    print(f"ARCHIVE_PATH={zip_path}")
    print(f"COMPANION_PATH={companion_path}")
    print(f"ARCHIVE_SIZE={len(zip_bytes)}")
    print(f"ARCHIVE_SHA256={zip_sha256}")
    print(f"SOURCE_COUNT={len(source_rels)} PREV={len(prev_src)} MISSING={len(inv_diff['in_prev_missing_in_final'])} NEW={len(inv_diff['new_in_final_vs_prev'])}")
    print(f"CLEAN_EXTRACT_OK={clean_res['all_passed']} {clean_res}")
    return 0 if clean_res["all_passed"] else 1


if __name__ == "__main__":
    raise SystemExit(main())
