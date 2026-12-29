"""Permanent reproducible archive builder & clean-extraction verifier for UC4 Phase 5.1-R3C.

Builds source inventory from `git ls-files` + `git ls-files --others --exclude-standard`
with NO restrictive extension whitelist, compares against R3B.4V2's 403 source files,
scans for credentials, builds manifests + baseline-to-final.patch + CRC/SHA-256 ZIP,
and performs isolated clean-extraction verification.
"""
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
    ".env.example",
    ".gitattributes",
    ".github/workflows/ci.yml",
    ".gitignore",
    "README.md",
    "docker-compose.yml",
    "prompts/competitive_explain_v1.md",
    "pytest.ini",
    "requirements.txt",
    "ui/cockpit/index.html",
    "ui/cockpit/package-lock.json",
    "ui/cockpit/vite.config.ts",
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
    seen: set[str] = set()
    for raw in tracked + untracked:
        rel = raw.strip().replace("\\", "/")
        if not rel or not _should_include(rel):
            continue
        if (wt / rel).is_file():
            seen.add(rel)
    return sorted(seen)


def _clean_extract_verify(zip_path: Path, py_exe: str) -> dict:
    tmp_dir = Path(tempfile.mkdtemp(prefix="uc4_r3c_clean_"))
    try:
        with zipfile.ZipFile(zip_path, "r") as zf:
            for name in zf.namelist():
                if name.startswith("source/"):
                    rel = name[len("source/"):]
                    dest = tmp_dir / rel
                    dest.parent.mkdir(parents=True, exist_ok=True)
                    dest.write_bytes(zf.read(name))

        missing_12 = [f for f in REQUIRED_12_FILES if not (tmp_dir / f).is_file()]
        imp_res = subprocess.run(
            [py_exe, "-c", "import agents, api.main, contracts.api_responses, db.migrate, engines.promotion, infra.promotion_store, policy, scripts.r3c_financial_oracle, scripts.run_r3c_connected_acceptance; print('IMPORTS_OK')"],
            cwd=str(tmp_dir),
            env={"PATH": "", "PYTHONPATH": str(tmp_dir), "SYSTEMROOT": subprocess.os.environ.get("SYSTEMROOT", r"C:\Windows")},
            capture_output=True, text=True, check=False,
        )
        col_res = subprocess.run(
            [py_exe, "-m", "pytest", "--collect-only", "-q"],
            cwd=str(tmp_dir),
            env={**subprocess.os.environ, "PYTHONPATH": str(tmp_dir)},
            capture_output=True, text=True, check=False,
        )
        last_line = [ln for ln in col_res.stdout.splitlines() if ln.strip()][-1] if col_res.stdout.strip() else ""

        ui_dir = tmp_dir / "ui" / "cockpit"
        npm_ci = subprocess.run(["npm.cmd", "ci", "--prefer-offline", "--no-audit", "--no-fund"], cwd=str(ui_dir), capture_output=True, text=True, check=False)
        tsc_res = subprocess.run(["npx.cmd", "tsc", "--noEmit"], cwd=str(ui_dir), capture_output=True, text=True, check=False) if npm_ci.returncode == 0 else None
        build_res = subprocess.run(["npm.cmd", "run", "build"], cwd=str(ui_dir), capture_output=True, text=True, check=False) if (tsc_res and tsc_res.returncode == 0) else None

        ok = (
            len(missing_12) == 0
            and imp_res.returncode == 0
            and col_res.returncode == 0
            and npm_ci.returncode == 0
            and bool(tsc_res and tsc_res.returncode == 0)
            and bool(build_res and build_res.returncode == 0)
        )
        return {
            "all_passed": ok,
            "missing_required_12_files": missing_12,
            "python_imports_rc": imp_res.returncode,
            "python_imports_stdout": imp_res.stdout.strip(),
            "pytest_collect_rc": col_res.returncode,
            "pytest_collect_summary": last_line,
            "npm_ci_rc": npm_ci.returncode,
            "tsc_rc": tsc_res.returncode if tsc_res else None,
            "vite_build_rc": build_res.returncode if build_res else None,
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

    wt = Path(args.worktree).resolve()
    work = Path(args.output_dir).resolve()
    prev_zip = Path(args.prev_zip).resolve()

    source_rels = _collect_source_files(wt)
    missing_12 = [f for f in REQUIRED_12_FILES if f not in source_rels]
    assert not missing_12, f"MISSING_REQUIRED_12={missing_12}"

    with zipfile.ZipFile(prev_zip, "r") as zp:
        prev_src = sorted(n[len("source/"):] for n in zp.namelist() if n.startswith("source/"))
    prev_set, cur_set = set(prev_src), set(source_rels)
    inv_diff = {
        "prev_archive": prev_zip.name,
        "prev_source_count": len(prev_src),
        "r3c_source_count": len(source_rels),
        "in_prev_missing_in_r3c": sorted(prev_set - cur_set),
        "new_in_r3c_vs_prev": sorted(cur_set - prev_set),
        "required_12_all_present": len(missing_12) == 0,
    }
    (work / "source-inventory-diff.json").write_text(json.dumps(inv_diff, indent=2), encoding="utf-8")

    patch_txt = subprocess.check_output(["git", "diff", "HEAD"], cwd=str(wt), text=True, encoding="utf-8", errors="replace")
    (work / "baseline-to-final.patch").write_text(patch_txt, encoding="utf-8")

    pw = (work / ".disposable-pg-pw").read_text(encoding="ascii").strip()
    cred_pats = [re.compile(re.escape(pw)), re.compile(r"sk-[A-Za-z0-9]{20,}"), re.compile(r"AKIA[0-9A-Z]{16}")]
    cred_hits: list[str] = []
    for p in sorted(work.iterdir()):
        if not p.is_file() or p.name in {".disposable-pg-pw", "python-pip-freeze.txt"} or p.suffix in {".zip", ".png"}:
            continue
        raw = p.read_bytes()
        txt = raw.decode("utf-16") if raw.startswith(b"\xff\xfe") else raw.decode("utf-8", errors="replace")
        for pat in cred_pats:
            if pat.search(txt):
                cred_hits.append(p.name)
    assert not cred_hits, f"CREDENTIAL_HITS={cred_hits}"

    def load_j(name: str):
        p = work / name
        return json.loads(p.read_text(encoding="utf-8-sig")) if p.is_file() else {}

    tree = ET.parse(work / "backend-junit.xml")
    suite = tree.getroot().find("testsuite") if tree.getroot().tag == "testsuites" else tree.getroot()
    junit_info = {k: int(suite.attrib.get(k, 0)) for k in ("tests", "failures", "errors", "skipped")}
    cov_tot = load_j("backend-coverage.json").get("totals", {})
    cs, ts = cov_tot.get("covered_lines", 0), cov_tot.get("num_statements", 1)
    cb, tb = cov_tot.get("covered_branches", 0), cov_tot.get("num_branches", 1)
    cov_info = {
        "covered_statements": cs, "total_statements": ts, "statement_pct": round(cs / ts * 100, 4),
        "covered_branches": cb, "total_branches": tb, "branch_pct": round(cb / tb * 100, 4),
        "combined_pct": round((cs + cb) / (ts + tb) * 100, 4),
    }

    source_manifest = {rel: {"size": (wt / rel).stat().st_size, "sha256": _sha256_bytes((wt / rel).read_bytes())} for rel in source_rels}
    changed_lines = subprocess.check_output(["git", "status", "--short"], cwd=str(wt), text=True).splitlines()
    (work / "source-manifest.json").write_text(json.dumps({"count": len(source_manifest), "files": source_manifest}, indent=2), encoding="utf-8")
    (work / "changed-manifest.json").write_text(json.dumps({"status_lines": changed_lines, "count": len(changed_lines)}, indent=2), encoding="utf-8")

    zip_path = work / "UC4_Phase51R3C_Independent_Review.zip"
    screenshots = sorted((work / "screenshots").glob("*.png"))
    ev_files = sorted(fp for fp in work.iterdir() if fp.is_file() and fp.name not in {".disposable-pg-pw", zip_path.name, "evidence-manifest.json"})
    ev_manifest = {f"evidence/{fp.name}": {"size": fp.stat().st_size, "sha256": _sha256_bytes(fp.read_bytes())} for fp in ev_files}
    for fp in screenshots:
        ev_manifest[f"evidence/screenshots/{fp.name}"] = {"size": fp.stat().st_size, "sha256": _sha256_bytes(fp.read_bytes())}
    (work / "evidence-manifest.json").write_text(json.dumps({"count": len(ev_manifest), "files": ev_manifest}, indent=2), encoding="utf-8")

    with zipfile.ZipFile(zip_path, "w", compression=zipfile.ZIP_DEFLATED, compresslevel=6) as zf:
        for rel in source_rels:
            zf.writestr(f"source/{rel}", (wt / rel).read_bytes())
        for fp in ev_files + [work / "evidence-manifest.json"]:
            zf.writestr(f"evidence/{fp.name}", fp.read_bytes())
        for fp in screenshots:
            zf.writestr(f"evidence/screenshots/{fp.name}", fp.read_bytes())
        r3c_sum = load_j("r3c-connected-acceptance-summary.json")
        r3c_cf = load_j("r3c-carry-forward-matrix.json")
        r3c_neg = load_j("r3c-negative-controls-matrix.json")
        summary = {
            "phase": "UC4 Phase 5.1-R3C",
            "generated_at_utc": datetime.now(UTC).isoformat(),
            "verdict_scope": "R3C connected five-agent acceptance only (NOT full Phase 5.1 acceptance; Phase 6 out of scope)",
            "credential_scan_hits": len(cred_hits),
            "source_file_count": len(source_rels),
            "prev_source_file_count": len(prev_src),
            "missing_in_r3c_vs_prev": inv_diff["in_prev_missing_in_r3c"],
            "new_in_r3c_vs_prev": inv_diff["new_in_r3c_vs_prev"],
            "required_12_all_present": True,
            "evidence_file_count": len(ev_files) + 1 + len(screenshots),
            "carry_forward_cf01_cf04": f"{r3c_cf.get('passed_count', 0)}/{r3c_cf.get('total_count', 0)}",
            "connected_cases_a_h": f"{r3c_sum.get('cases_passed', 0)}/{r3c_sum.get('cases_total', 0)}",
            "case_verdicts": r3c_sum.get("case_verdicts", {}),
            "negative_controls": f"{r3c_neg.get('caught_exact_count', 0)}/{r3c_neg.get('total_defect_classes', 0)}",
            "oracle_independent_ast": r3c_neg.get("oracle_independence_ast_check", {}).get("independent", False),
            "backend_junit": junit_info,
            "backend_coverage": cov_info,
            "assumptions_md_identities": {
                "integration_worktree": _sha256_bytes((wt / "docs/assumptions.md").read_bytes()),
                "original_protected_worktree": _sha256_bytes(Path(r"C:\Users\PromotheshChatterjee\Documents\GitHub\uc4-promothesh-mvp1\docs\assumptions.md").read_bytes()),
            },
        }
        zf.writestr("archive-summary.json", json.dumps(summary, indent=2).encode("utf-8"))

    # CRC test
    with zipfile.ZipFile(zip_path, "r") as zf:
        bad = zf.testzip()
        assert bad is None, f"ZIP_CRC_FAIL={bad}"

    clean_res = _clean_extract_verify(zip_path, args.python_exe)
    (work / "clean-extract-verification.json").write_text(json.dumps(clean_res, indent=2), encoding="utf-8")
    zip_sha = _sha256_bytes(zip_path.read_bytes())
    print(f"ARCHIVE_PATH={zip_path}")
    print(f"ARCHIVE_SIZE={zip_path.stat().st_size}")
    print(f"ARCHIVE_SHA256={zip_sha}")
    print(f"SOURCE_COUNT={len(source_rels)} PREV={len(prev_src)} MISSING_VS_PREV={len(inv_diff['in_prev_missing_in_r3c'])} NEW_VS_PREV={len(inv_diff['new_in_r3c_vs_prev'])}")
    print(f"CLEAN_EXTRACT_OK={clean_res['all_passed']} {clean_res}")
    return 0 if clean_res["all_passed"] else 1


if __name__ == "__main__":
    raise SystemExit(main())
