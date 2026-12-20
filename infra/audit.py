"""Append-only, hash-chained audit log (MVP-2, DP-4).

Every row's hash = sha256(previous hash + this row's content). Change any old row and
every hash after it stops matching, which `verify_chain` detects.
"""
import hashlib
import json
from datetime import UTC, datetime
from typing import Any

from sqlalchemy import Connection, text

GENESIS_HASH = "0" * 64
# Arbitrary constant key so all writers queue on the same lock (one chain, one writer at a time)
_AUDIT_LOCK_KEY = 42_004_001


def canonical(payload: Any) -> str:
    """Stable JSON: sorted keys, no spaces, non-JSON types (UUID, Decimal, date) as str."""
    return json.dumps(payload, sort_keys=True, separators=(",", ":"), default=str)


def compute_hash(prev_hash: str, actor: str, action: str, subject: str,
                 payload: dict[str, Any], ts: datetime) -> str:
    body = canonical({"prev_hash": prev_hash, "actor": actor, "action": action,
                      "subject": subject, "payload": payload, "ts": ts.isoformat()})
    return hashlib.sha256(body.encode("utf-8")).hexdigest()


def append(conn: Connection, actor: str, action: str, subject: str,
           payload: dict[str, Any]) -> str:
    """Append one audit row inside the caller's transaction. Returns the new hash."""
    # Transaction-scoped lock: concurrent writers wait, so the chain never forks.
    conn.execute(text("SELECT pg_advisory_xact_lock(:k)"), {"k": _AUDIT_LOCK_KEY})
    prev = conn.execute(text("SELECT hash FROM audit.log ORDER BY seq DESC LIMIT 1")).scalar()
    prev_hash = prev or GENESIS_HASH
    # Round-trip through JSON so the hashed payload equals what jsonb stores/returns
    payload = json.loads(canonical(payload))
    ts = datetime.now(UTC).replace(microsecond=0)
    new_hash = compute_hash(prev_hash, actor, action, subject, payload, ts)
    conn.execute(
        text("INSERT INTO audit.log (prev_hash, hash, actor, action, subject, payload, ts) "
             "VALUES (:prev, :hash, :actor, :action, :subject, CAST(:payload AS jsonb), :ts)"),
        {"prev": prev_hash, "hash": new_hash, "actor": actor, "action": action,
         "subject": subject, "payload": canonical(payload), "ts": ts},
    )
    return new_hash


def verify_chain(conn: Connection) -> dict[str, Any]:
    """Recompute every hash in order. Returns {valid, rows, broken_at_seq}."""
    rows = conn.execute(text(
        "SELECT seq, prev_hash, hash, actor, action, subject, payload, ts FROM audit.log ORDER BY seq"
    )).mappings().all()
    expected_prev = GENESIS_HASH
    for r in rows:
        recomputed = compute_hash(r["prev_hash"], r["actor"], r["action"], r["subject"],
                                  r["payload"], r["ts"].astimezone(UTC))
        if r["prev_hash"] != expected_prev or recomputed != r["hash"]:
            return {"valid": False, "rows": len(rows), "broken_at_seq": r["seq"]}
        expected_prev = r["hash"]
    return {"valid": True, "rows": len(rows), "broken_at_seq": None}
