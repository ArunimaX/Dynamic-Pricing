"""Read-only diagnostic classifying legacy inbound shipment history and receipt-link integrity.

Usage:
    python -m scripts.diagnose_legacy_shipments
    python -m scripts.diagnose_legacy_shipments --world-version inv-pack-v1.0.0

Strictly read-only (never mutates database rows or invents historical evidence).
"""
import argparse
import json
from typing import Any

from sqlalchemy import Engine, text

from infra.db import get_engine
from infra.settings import get_settings


def diagnose_shipments(engine: Engine, *, world_version: str | None = None) -> dict[str, Any]:
    """Classify every shipment row across all legacy and integrity categories."""
    wv_sql = "WHERE s.world_version = :wv" if world_version else ""
    params = {"wv": world_version} if world_version else {}

    with engine.connect() as conn:
        shipments = conn.execute(
            text(f"""
                SELECT s.shipment_id, s.idempotency_key, s.sku, s.destination_location_id,
                       s.status, s.ordered_qty, s.expected_qty, s.received_qty,
                       s.world_version, s.scenario_id, s.source_ref
                FROM inventory.inbound_shipment s
                {wv_sql}
                ORDER BY s.world_version, s.scenario_id, s.idempotency_key
            """),
            params,
        ).mappings().all()

        rev_rows = conn.execute(
            text("""
                SELECT revision_id, shipment_id, is_initial, status, received_qty
                FROM inventory.inbound_eta_revision
            """)
        ).mappings().all()
        link_rows = conn.execute(
            text("""
                SELECT shipment_id, movement_id, received_qty, eta_revision_id
                FROM inventory.inbound_receipt_link
            """)
        ).mappings().all()

    revs_by_sh: dict[Any, list[dict[str, Any]]] = {}
    for r in rev_rows:
        revs_by_sh.setdefault(r["shipment_id"], []).append(dict(r))

    links_by_sh: dict[Any, list[dict[str, Any]]] = {}
    for lk in link_rows:
        links_by_sh.setdefault(lk["shipment_id"], []).append(dict(lk))

    counts = {
        "total_shipments": len(shipments),
        "with_authoritative_initial": 0,
        "missing_initial_no_revisions": 0,
        "missing_initial_non_initial_only": 0,
        "partial_missing_initial": 0,
        "received_missing_initial": 0,
        "cancelled_missing_initial": 0,
        "missing_or_inconsistent_receipt_links": 0,
        "recoverable": 0,
        "quarantine_required": 0,
    }
    findings: list[dict[str, Any]] = []

    for s in shipments:
        sid = s["shipment_id"]
        revs = revs_by_sh.get(sid, [])
        links = links_by_sh.get(sid, [])
        has_initial = any(r["is_initial"] for r in revs)
        linked_sum = sum(int(lk["received_qty"]) for lk in links)
        missing_rev_id = any(lk["eta_revision_id"] is None for lk in links)
        qty_mismatch = linked_sum != int(s["received_qty"])

        cats: list[str] = []
        if has_initial:
            counts["with_authoritative_initial"] += 1
        else:
            if not revs:
                counts["missing_initial_no_revisions"] += 1
                cats.append("MISSING_INITIAL_NO_REVISIONS")
            else:
                counts["missing_initial_non_initial_only"] += 1
                cats.append("MISSING_INITIAL_NON_INITIAL_ONLY")
            if s["status"] == "PARTIALLY_RECEIVED":
                counts["partial_missing_initial"] += 1
                cats.append("PARTIAL_MISSING_INITIAL")
            elif s["status"] == "RECEIVED":
                counts["received_missing_initial"] += 1
                cats.append("RECEIVED_MISSING_INITIAL")
            elif s["status"] == "CANCELLED":
                counts["cancelled_missing_initial"] += 1
                cats.append("CANCELLED_MISSING_INITIAL")

        if qty_mismatch or (links and missing_rev_id):
            counts["missing_or_inconsistent_receipt_links"] += 1
            if qty_mismatch:
                cats.append(f"RECEIPT_LINK_SUM_MISMATCH({linked_sum}!={s['received_qty']})")
            if links and missing_rev_id:
                cats.append("RECEIPT_LINK_MISSING_ETA_REVISION_ID")

        if not has_initial:
            # Recoverable only if zero receipts and unreceived non-terminal state
            if int(s["received_qty"]) == 0 and not links and not revs and s["status"] in ("ORDERED", "CONFIRMED", "IN_TRANSIT"):
                counts["recoverable"] += 1
                disposition = "RECOVERABLE_INITIAL_STATE"
            else:
                counts["quarantine_required"] += 1
                disposition = "QUARANTINE_UNRECONSTRUCTABLE"
            findings.append({
                "shipment_id": str(sid),
                "idempotency_key": s["idempotency_key"],
                "world_version": s["world_version"],
                "scenario_id": s["scenario_id"],
                "sku": s["sku"],
                "status": s["status"],
                "categories": cats,
                "disposition": disposition,
            })
        elif cats:
            findings.append({
                "shipment_id": str(sid),
                "idempotency_key": s["idempotency_key"],
                "world_version": s["world_version"],
                "scenario_id": s["scenario_id"],
                "sku": s["sku"],
                "status": s["status"],
                "categories": cats,
                "disposition": "CHECK_RECEIPT_LINKS",
            })

    return {"world_version_filter": world_version, "summary": counts, "findings": findings}


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("--world-version", default=None, help="Optional single world_version filter")
    args = parser.parse_args()
    report = diagnose_shipments(get_engine(get_settings().database_url), world_version=args.world_version)
    print(json.dumps(report, indent=2))


if __name__ == "__main__":
    main()
