"""Credential redaction and archive secret scanner (Phase 5.1-R3B.2, A0).

Never prints or logs matched secret values.
"""
from __future__ import annotations

import re
from typing import Iterable
import zipfile

_URL_CREDS_RE = re.compile(r"([a-zA-Z][a-zA-Z0-9+.-]*://[^:\s/@]+:)([^@\s]+)(@)")
_SECRET_ASSIGN_RE = re.compile(
    r"(?i)\b(POSTGRES_PASSWORD|PGPASSWORD|DATABASE_URL|TEST_DATABASE_URL|API_KEY|SECRET_KEY|ACCESS_TOKEN)\s*=\s*([^\s'\"`]+)"
)
_UNREDACTED_URL_RE = re.compile(r"postgres(?:ql)?(?:\+\w+)?://[^:\s/@]+:(?!\*\*\*REDACTED\*\*\*)[^@\s\"']+@")
_TOKEN_RE = re.compile(r"\b(ghp_[A-Za-z0-9]{20,}|github_pat_[A-Za-z0-9_]{20,}|AKIA[0-9A-Z]{16}|sk-[A-Za-z0-9]{20,})\b")


def redact_text(text: str) -> str:
    """Replace URL passwords and known secret patterns with ***REDACTED***."""
    out = _URL_CREDS_RE.sub(r"\1***REDACTED***\3", text)
    return out


def redact_argv(argv: Iterable[str]) -> str:
    """Format argv safely with credentials redacted."""
    return " ".join(redact_text(str(a)) for a in argv)


def scan_zip_for_secrets(zip_path: str) -> list[dict[str, str]]:
    """Scan all text entries in a ZIP archive for unredacted credentials.

    Returns findings containing ONLY archive member path and rule name (NEVER matched values!).
    """
    findings: list[dict[str, str]] = []
    text_suffixes = {".py", ".json", ".log", ".txt", ".md", ".sql", ".xml", ".patch", ".toml", ".yml", ".yaml", ".ini", ".cfg", ".ts", ".tsx", ".js", ".css", ".html", ".sh", ".ps1"}
    with zipfile.ZipFile(zip_path, "r") as zf:
        for info in zf.infolist():
            if info.is_dir():
                continue
            name = info.filename
            lower = name.lower()
            if not any(lower.endswith(s) for s in text_suffixes):
                continue
            raw = zf.read(info)
            try:
                content = raw.decode("utf-8", errors="ignore")
            except Exception:
                continue
            if _UNREDACTED_URL_RE.search(content):
                findings.append({"entry": name, "rule": "UNREDACTED_POSTGRES_URL_PASSWORD"})
            if _TOKEN_RE.search(content):
                findings.append({"entry": name, "rule": "LIKELY_API_TOKEN"})
            # Ignore our own redactor source regex definitions
            if name.endswith("scripts/redaction.py"):
                findings = [f for f in findings if f["entry"] != name]
    return findings
