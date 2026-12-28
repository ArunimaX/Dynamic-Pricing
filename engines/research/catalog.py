"""Deterministic, cross-process atomic research dataset catalog (format v2.0).

Uses stdlib `sqlite3` (WAL + BEGIN IMMEDIATE transaction + UNIQUE constraints) inside the
external catalog root so concurrent writers never race and readers never see partial state.
Zero external dependencies. Zero writes to operational PostgreSQL schemas.

Legacy v1 JSON catalogs are detected explicitly (never silently overwritten).
"""
from contextlib import closing
from datetime import UTC, datetime
from decimal import Decimal
import hashlib
import json
import math
import os
from pathlib import Path
import sqlite3
from typing import Any
from uuid import uuid4

import numpy as np
import pandas as pd

from contracts.research import (
    DataQualityReport,
    DatasetManifest,
    IngestionAuditRecord,
    IngestionStatus,
    LicenseReviewStatus,
    ModelRunRecord,
    OperatingMode,
    QuarantineReason,
)

CATALOG_FORMAT_VERSION = "2.0"


def assert_research_mode(mode: OperatingMode | str) -> OperatingMode:
    """Fail closed unless mode is explicitly REAL_DATA_RESEARCH."""
    try:
        parsed = mode if isinstance(mode, OperatingMode) else OperatingMode(str(mode))
    except ValueError as exc:
        raise ValueError(f"UNKNOWN_OPERATING_MODE: {mode!r}") from exc
    if parsed == OperatingMode.RETAILER_INTEGRATION:
        raise PermissionError("RETAILER_INTEGRATION is unavailable in Phase 4")
    if parsed != OperatingMode.REAL_DATA_RESEARCH:
        raise PermissionError(f"Research pipeline requires explicit REAL_DATA_RESEARCH, got {parsed.value}")
    return parsed


def canonical_json_bytes(obj: Any) -> bytes:
    return json.dumps(obj, sort_keys=True, separators=(",", ":"), ensure_ascii=True, default=str).encode("utf-8")


def manifest_sha256(manifest: DatasetManifest) -> str:
    """Deterministic identity digest over immutable dataset metadata (excludes volatile acquired_at)."""
    payload = manifest.model_dump(mode="json", exclude={"acquired_at"})
    return hashlib.sha256(canonical_json_bytes(payload)).hexdigest()


def file_sha256(path: Path) -> tuple[str, int]:
    size = path.stat().st_size
    with path.open("rb") as f:
        digest = hashlib.file_digest(f, "sha256").hexdigest()
    return digest, size


def _encode_typed_cell(v: Any) -> list[Any]:
    """Unambiguous typed JSON encoding preserving full float precision and distinguishing nulls/types."""
    if v is None:
        return ["null", None]
    if isinstance(v, bool) or isinstance(v, np.bool_):
        return ["bool", bool(v)]
    if isinstance(v, (int, np.integer)):
        return ["int", int(v)]
    if isinstance(v, (float, np.floating)):
        fv = float(v)
        if math.isnan(fv):
            return ["nan", None]
        if math.isinf(fv):
            return ["inf", "+" if fv > 0 else "-"]
        return ["float", fv.hex()]
    if isinstance(v, Decimal):
        return ["decimal", str(v)]
    if isinstance(v, pd.Timestamp):
        if pd.isna(v):
            return ["nat", None]
        return ["timestamp", v.isoformat()]
    if isinstance(v, (datetime,)):
        return ["datetime", v.isoformat()]
    if isinstance(v, (bytes, bytearray)):
        return ["bytes", v.hex()]
    if pd.isna(v):
        return ["null", None]
    return ["str", str(v)]


def compute_table_digest(df: pd.DataFrame, *, key_cols: tuple[str, ...]) -> str:
    """Order-independent, unambiguous, typed, full-precision SHA-256 digest of a DataFrame."""
    cols = sorted(str(c) for c in df.columns)
    schema = [[c, str(df[c].dtype)] for c in cols]
    h = hashlib.sha256()
    h.update(canonical_json_bytes({"schema": schema, "rows": len(df)}) + b"\n")
    if df.empty:
        return h.hexdigest()

    work = df.loc[:, cols].copy()
    encoded_rows: list[bytes] = []
    for row in work.itertuples(index=False, name=None):
        encoded_rows.append(canonical_json_bytes([_encode_typed_cell(v) for v in row]))
    # Sort encoded rows lexicographically -> strictly order-independent even with null/duplicate keys!
    encoded_rows.sort()
    for er in encoded_rows:
        h.update(er + b"\n")
    return h.hexdigest()


def safe_storage_key(dataset_id: str, dataset_version: str) -> str:
    """Portable, collision-free filename stem derived from SHA-256 of canonical identity."""
    raw = canonical_json_bytes([dataset_id, dataset_version])
    return hashlib.sha256(raw).hexdigest()[:24]


def validate_dataframe(
    df: pd.DataFrame,
    *,
    manifest: DatasetManifest,
    required_columns: tuple[str, ...],
    timestamp_columns: tuple[str, ...] = (),
    numeric_columns: tuple[str, ...] = (),
    expected_unit: str | None = None,
    unit_column: str | None = None,
) -> DataQualityReport:
    """Validate a research DataFrame strictly; records every quarantine reason."""
    msha = manifest_sha256(manifest)
    reasons: list[QuarantineReason] = []

    if manifest.license_review_status == LicenseReviewStatus.BLOCKED:
        reasons.append(QuarantineReason.UNKNOWN_OR_BLOCKED_LICENSE)

    if df.empty:
        reasons.append(QuarantineReason.MISSING_REQUIRED_COLUMNS)

    missing_cols = tuple(sorted(c for c in required_columns if c not in df.columns))
    if missing_cols:
        reasons.append(QuarantineReason.MISSING_REQUIRED_COLUMNS)

    null_counts = {str(c): int(df[c].isna().sum()) for c in sorted(df.columns)}

    dup_count = 0
    unique_keys = 0
    if not missing_cols and all(c in df.columns for c in manifest.entity_id_columns):
        keys = df.loc[:, list(manifest.entity_id_columns)]
        if keys.isna().any().any():
            reasons.append(QuarantineReason.MISSING_REQUIRED_COLUMNS)
        dup_count = int(keys.duplicated(keep=False).sum())
        unique_keys = int(len(keys.drop_duplicates()))
        if dup_count > 0:
            reasons.append(QuarantineReason.DUPLICATE_COMPOSITE_KEYS)
    elif not missing_cols:
        reasons.append(QuarantineReason.MISSING_REQUIRED_COLUMNS)

    bad_ts = 0
    for tc in timestamp_columns:
        if tc in df.columns:
            parsed = pd.to_datetime(df[tc], errors="coerce", utc=True, format="mixed")
            bad_ts += int(parsed.isna().sum())
    if bad_ts > 0:
        reasons.append(QuarantineReason.INVALID_TIMESTAMP)

    bad_num = 0
    for nc in numeric_columns:
        if nc in df.columns:
            vals = pd.to_numeric(df[nc], errors="coerce").to_numpy(dtype=np.float64)
            bad_num += int(np.sum(~np.isfinite(vals)))
    if bad_num > 0:
        reasons.append(QuarantineReason.NON_FINITE_VALUE)

    unit_ok = True
    if expected_unit is not None and unit_column is not None and unit_column in df.columns:
        units = set(str(u).strip() for u in df[unit_column].dropna().unique())
        if not units.issubset({expected_unit}):
            unit_ok = False
            reasons.append(QuarantineReason.INCOMPATIBLE_UNIT)
    elif expected_unit is not None and manifest.unit != expected_unit:
        unit_ok = False
        reasons.append(QuarantineReason.INCOMPATIBLE_UNIT)

    digest = compute_table_digest(df, key_cols=manifest.entity_id_columns)
    all_reasons = tuple(sorted(set(reasons) | set(manifest.quarantine_reasons)))
    blocking = {
        QuarantineReason.CONTENT_HASH_MISMATCH,
        QuarantineReason.MISSING_REQUIRED_COLUMNS,
        QuarantineReason.DUPLICATE_COMPOSITE_KEYS,
        QuarantineReason.INVALID_TIMESTAMP,
        QuarantineReason.NON_FINITE_VALUE,
        QuarantineReason.INCOMPATIBLE_UNIT,
        QuarantineReason.UNKNOWN_OR_BLOCKED_LICENSE,
    }
    passed = len(set(all_reasons) & blocking) == 0

    return DataQualityReport(
        dataset_id=manifest.dataset_id,
        dataset_version=manifest.dataset_version,
        manifest_sha256=msha,
        content_digest=digest,
        row_count=int(len(df)),
        unique_key_count=unique_keys,
        duplicate_key_count=dup_count,
        missing_required_columns=missing_cols,
        null_counts=null_counts,
        invalid_timestamp_count=bad_ts,
        non_finite_value_count=bad_num,
        unit_check_passed=unit_ok,
        quarantine_reasons=all_reasons,
        passed=passed,
    )


def _atomic_write_json(path: Path, payload: Any) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_suffix(path.suffix + f".tmp.{os.getpid()}.{uuid4().hex[:8]}")
    tmp.write_text(json.dumps(payload, indent=2, sort_keys=True, default=str), encoding="utf-8")
    os.replace(tmp, path)


class ResearchCatalog:
    """Cross-process atomic research catalog backed by stdlib SQLite (WAL + BEGIN IMMEDIATE)."""

    def __init__(self, root: Path, *, allow_legacy_readonly: bool = False):
        self.root = Path(root)
        self.root.mkdir(parents=True, exist_ok=True)
        self.db_path = self.root / "catalog.sqlite3"
        self.manifests_dir = self.root / "manifests"
        self.quality_dir = self.root / "quality"
        self.audit_dir = self.root / "audit"
        self.models_dir = self.root / "model_runs"
        self.checkpoints_dir = self.root / "checkpoints"

        # Detect legacy v1 JSON-only catalog before creating v2 SQLite DB
        if (
            not self.db_path.exists()
            and self.manifests_dir.exists()
            and any(self.manifests_dir.glob("*.json"))
            and not allow_legacy_readonly
        ):
            raise RuntimeError(
                f"LEGACY_CATALOG_V1_DETECTED at {self.root}: refusing to silently overwrite v1 JSON catalog. "
                "Use a new v2 catalog directory or pass allow_legacy_readonly=True."
            )
        self._init_db()

    def _connect(self) -> sqlite3.Connection:
        conn = sqlite3.connect(str(self.db_path), timeout=30.0, isolation_level=None)
        conn.row_factory = sqlite3.Row
        conn.execute("PRAGMA journal_mode=WAL")
        conn.execute("PRAGMA foreign_keys=ON")
        conn.execute("PRAGMA busy_timeout=30000")
        return conn

    def _init_db(self) -> None:
        with closing(self._connect()) as conn:
            conn.execute("BEGIN IMMEDIATE")
            conn.execute("""
                CREATE TABLE IF NOT EXISTS catalog_meta (
                    key TEXT PRIMARY KEY,
                    value TEXT NOT NULL
                )
            """)
            conn.execute("""
                CREATE TABLE IF NOT EXISTS dataset_registration (
                    dataset_id TEXT NOT NULL,
                    dataset_version TEXT NOT NULL,
                    storage_key TEXT NOT NULL UNIQUE,
                    manifest_sha256 TEXT NOT NULL,
                    file_sha256 TEXT NOT NULL,
                    content_digest TEXT NOT NULL,
                    output_sha256 TEXT NOT NULL,
                    transformation_version TEXT NOT NULL,
                    rows_in INTEGER NOT NULL,
                    rows_out INTEGER NOT NULL,
                    manifest_json TEXT NOT NULL,
                    quality_json TEXT NOT NULL,
                    quality_sha256 TEXT NOT NULL,
                    first_run_id TEXT NOT NULL,
                    created_at TEXT NOT NULL,
                    PRIMARY KEY (dataset_id, dataset_version)
                )
            """)
            conn.execute("""
                CREATE TABLE IF NOT EXISTS ingestion_audit (
                    run_id TEXT PRIMARY KEY,
                    dataset_id TEXT NOT NULL,
                    dataset_version TEXT NOT NULL,
                    manifest_sha256 TEXT NOT NULL,
                    status TEXT NOT NULL,
                    rows_in INTEGER NOT NULL,
                    rows_out INTEGER NOT NULL,
                    audit_json TEXT NOT NULL,
                    recorded_at TEXT NOT NULL
                )
            """)
            existing_ver = conn.execute(
                "SELECT value FROM catalog_meta WHERE key = 'format_version'"
            ).fetchone()
            if existing_ver is None:
                conn.execute(
                    "INSERT INTO catalog_meta (key, value) VALUES ('format_version', ?)",
                    (CATALOG_FORMAT_VERSION,),
                )
            elif existing_ver["value"] != CATALOG_FORMAT_VERSION:
                conn.execute("ROLLBACK")
                raise RuntimeError(f"UNSUPPORTED_CATALOG_VERSION: {existing_ver['value']!r}")
            conn.execute("COMMIT")

    def register_dataset(
        self,
        manifest: DatasetManifest,
        *,
        quality_report: DataQualityReport,
        rows_in: int,
        rows_out: int,
        output_sha256: str | None = None,
        checkpoint_batches_completed: int = 0,
        note: str = "",
    ) -> IngestionAuditRecord:
        """Atomically register dataset manifest + quality report across processes.

        Verifies identity binding between manifest and quality_report on BOTH initial write
        and replay. Rejects tampered/corrupted stored rows or missing quality JSON.
        """
        assert_research_mode(manifest.operating_mode)
        if manifest.license_review_status == LicenseReviewStatus.BLOCKED:
            raise ValueError("DATASET_QUARANTINED: UNKNOWN_OR_BLOCKED_LICENSE")

        now = datetime.now(UTC)
        msha = manifest_sha256(manifest)
        eff_output_sha = output_sha256 or quality_report.content_digest
        idem_key = f"{manifest.dataset_id}:{manifest.dataset_version}:{msha[:16]}"

        # Reject mismatched report identity even on first write
        if (
            quality_report.dataset_id != manifest.dataset_id
            or quality_report.dataset_version != manifest.dataset_version
            or quality_report.manifest_sha256 != msha
        ):
            raise ValueError(
                f"REPORT_IDENTITY_MISMATCH: report=({quality_report.dataset_id}@{quality_report.dataset_version}, "
                f"{quality_report.manifest_sha256[:12]}) != manifest=({manifest.dataset_id}@{manifest.dataset_version}, {msha[:12]})"
            )

        if not quality_report.passed:
            run_id = str(uuid4())
            rec = IngestionAuditRecord(
                run_id=run_id,
                dataset_id=manifest.dataset_id,
                dataset_version=manifest.dataset_version,
                manifest_sha256=msha,
                status=IngestionStatus.QUARANTINED,
                rows_in=rows_in,
                rows_out=0,
                quarantine_reasons=quality_report.quarantine_reasons,
                started_at=now,
                completed_at=now,
                idempotency_key=idem_key,
                note=note or "Validation failed; output withheld from catalog.",
            )
            with closing(self._connect()) as conn:
                conn.execute("BEGIN IMMEDIATE")
                conn.execute(
                    "INSERT INTO ingestion_audit VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)",
                    (run_id, rec.dataset_id, rec.dataset_version, msha, rec.status.value, rows_in, 0,
                     json.dumps(rec.model_dump(mode="json"), sort_keys=True), now.isoformat()),
                )
                conn.execute("COMMIT")
            raise ValueError(f"DATASET_QUARANTINED: {quality_report.quarantine_reasons}")

        q_bytes = canonical_json_bytes(quality_report.model_dump(mode="json"))
        q_sha = hashlib.sha256(q_bytes).hexdigest()
        m_bytes = canonical_json_bytes(manifest.model_dump(mode="json"))
        storage_key = safe_storage_key(manifest.dataset_id, manifest.dataset_version)

        with closing(self._connect()) as conn:
            conn.execute("BEGIN IMMEDIATE")
            try:
                existing = conn.execute(
                    "SELECT * FROM dataset_registration WHERE dataset_id = ? AND dataset_version = ?",
                    (manifest.dataset_id, manifest.dataset_version),
                ).fetchone()
                if existing is not None:
                    # Verify stored quality integrity first (detect tampering!)
                    stored_q_sha = hashlib.sha256(existing["quality_json"].encode("utf-8")).hexdigest()
                    if stored_q_sha != existing["quality_sha256"]:
                        raise ValueError(
                            f"TAMPERED_CATALOG_RECORD: quality digest mismatch for {manifest.dataset_id}@{manifest.dataset_version}"
                        )
                    # Verify exact binding across ALL immutable fields
                    mismatches = []
                    if existing["manifest_sha256"] != msha:
                        mismatches.append("manifest_sha256")
                    if existing["file_sha256"] != manifest.file_sha256:
                        mismatches.append("file_sha256")
                    if existing["content_digest"] != quality_report.content_digest:
                        mismatches.append("content_digest")
                    if existing["output_sha256"] != eff_output_sha:
                        mismatches.append("output_sha256")
                    if existing["transformation_version"] != manifest.transformation_version:
                        mismatches.append("transformation_version")
                    if int(existing["rows_in"]) != int(rows_in) or int(existing["rows_out"]) != int(rows_out):
                        mismatches.append("row_counts")
                    if mismatches:
                        raise ValueError(
                            f"CONTENT_HASH_MISMATCH: {manifest.dataset_id}@{manifest.dataset_version} "
                            f"differs on {mismatches}"
                        )
                    # Also verify linked quality sidecar file if present
                    q_path = self.quality_dir / f"{storage_key}.json"
                    if not q_path.exists():
                        raise ValueError(
                            f"MISSING_QUALITY_FILE: expected sidecar {q_path.name} for replay verification"
                        )
                    # SQLite is authoritative. A present but stale export is also invalid.
                    try:
                        sidecar = canonical_json_bytes(json.loads(q_path.read_text(encoding="utf-8")))
                        saved = json.loads(existing["manifest_json"])
                        saved.pop("acquired_at", None)
                    except (OSError, ValueError, AttributeError, TypeError) as exc:
                        raise ValueError("TAMPERED_CATALOG_RECORD: invalid JSON record") from exc
                    if (sidecar != q_bytes or stored_q_sha != q_sha
                            or hashlib.sha256(canonical_json_bytes(saved)).hexdigest() != msha):
                        raise ValueError("TAMPERED_CATALOG_RECORD: quality or manifest content differs")
                    rec = IngestionAuditRecord(
                        run_id=existing["first_run_id"],
                        dataset_id=manifest.dataset_id,
                        dataset_version=manifest.dataset_version,
                        manifest_sha256=msha,
                        status=IngestionStatus.IDEMPOTENT_REPLAY,
                        rows_in=rows_in,
                        rows_out=rows_out,
                        quarantine_reasons=quality_report.quarantine_reasons,
                        started_at=now,
                        completed_at=now,
                        output_sha256=existing["output_sha256"],
                        checkpoint_batches_completed=checkpoint_batches_completed,
                        idempotency_key=idem_key,
                        note="Exact idempotent replay; existing committed record verified.",
                    )
                    conn.execute("COMMIT")
                    return rec

                run_id = str(uuid4())
                rec = IngestionAuditRecord(
                    run_id=run_id,
                    dataset_id=manifest.dataset_id,
                    dataset_version=manifest.dataset_version,
                    manifest_sha256=msha,
                    status=IngestionStatus.REGISTERED,
                    rows_in=rows_in,
                    rows_out=rows_out,
                    quarantine_reasons=quality_report.quarantine_reasons,
                    started_at=now,
                    completed_at=now,
                    output_sha256=eff_output_sha,
                    checkpoint_batches_completed=checkpoint_batches_completed,
                    idempotency_key=idem_key,
                    note=note,
                )
                # Write quality & manifest sidecar files atomically BEFORE committing SQLite transaction
                _atomic_write_json(self.quality_dir / f"{storage_key}.json", quality_report.model_dump(mode="json"))
                conn.execute(
                    """
                    INSERT INTO dataset_registration VALUES (
                        ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?
                    )
                    """,
                    (
                        manifest.dataset_id, manifest.dataset_version, storage_key,
                        msha, manifest.file_sha256, quality_report.content_digest,
                        eff_output_sha, manifest.transformation_version,
                        int(rows_in), int(rows_out),
                        m_bytes.decode("utf-8"), q_bytes.decode("utf-8"), q_sha,
                        run_id, now.isoformat(),
                    ),
                )
                conn.execute(
                    "INSERT INTO ingestion_audit VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)",
                    (run_id, rec.dataset_id, rec.dataset_version, msha, rec.status.value,
                     rows_in, rows_out, json.dumps(rec.model_dump(mode="json"), sort_keys=True), now.isoformat()),
                )
                conn.execute("COMMIT")
                return rec
            except Exception:
                conn.execute("ROLLBACK")
                raise

    def count_registrations(self) -> int:
        with closing(self._connect()) as conn:
            return int(conn.execute("SELECT count(*) FROM dataset_registration").fetchone()[0])

    def count_audit_records(self) -> int:
        with closing(self._connect()) as conn:
            return int(conn.execute("SELECT count(*) FROM ingestion_audit").fetchone()[0])

    def save_model_run(self, run: ModelRunRecord) -> Path:
        assert_research_mode(run.operating_mode)
        key = safe_storage_key(f"{run.dataset_id}:{run.model_id}", run.run_id)
        out = self.models_dir / f"{key}.json"
        _atomic_write_json(out, run.model_dump(mode="json"))
        return out

    def save_checkpoint(self, job_id: str, state: dict[str, Any]) -> Path:
        out = self.checkpoints_dir / f"{safe_storage_key('ckpt', job_id)}.json"
        _atomic_write_json(out, state)
        return out

    def load_checkpoint(self, job_id: str) -> dict[str, Any] | None:
        p = self.checkpoints_dir / f"{safe_storage_key('ckpt', job_id)}.json"
        return json.loads(p.read_text(encoding="utf-8")) if p.exists() else None
