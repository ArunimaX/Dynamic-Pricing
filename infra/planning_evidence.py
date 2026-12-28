"""Shared point-in-time inventory and forecast queries. No agent dependencies."""
from datetime import UTC, date, datetime, timedelta
from decimal import Decimal, ROUND_HALF_UP
from uuid import UUID

from sqlalchemy import Connection, text


def business_cutoff(origin_date: date) -> datetime:
    """Inclusive UTC business-day cutoff shared by fact readers and approval."""
    return datetime.combine(origin_date, datetime.max.time(), tzinfo=UTC)


def _round_units(value: Decimal) -> int:
    return max(0, int(value.quantize(Decimal("1"), rounding=ROUND_HALF_UP)))


def _resolve_location_stock_and_holds(
    conn: Connection,
    *,
    sku: str,
    location_id: str,
    world_version: str,
    scenario_id: str,
    origin_date: date,
    exclude_plan_run_id: UUID | None = None,
) -> tuple[int | None, int, int, str]:
    """Shared authoritative stock hierarchy matching Inventory Allocation Agent.

    Precedence:
    1. Append-only `inventory.stock_movement` ledger balance (`business_date <= origin_date`).
    2. Latest `facts.stock_snapshot.on_hand` (`snapshot_date <= origin_date`).

    Returns `(physical_or_none, active_reserved, active_committed_out, source_label)`.
    """
    cutoff = business_cutoff(origin_date)
    mv_row = conn.execute(text("""
        SELECT COUNT(*)::int AS cnt, COALESCE(SUM(quantity), 0)::int AS bal
        FROM inventory.stock_movement
        WHERE world_version = :wv AND scenario_id = :sc
          AND sku = :sku AND location_id = :loc
          AND business_date <= :od AND available_at <= :cutoff
    """), {
        "wv": world_version, "sc": scenario_id,
        "sku": sku, "loc": location_id, "od": origin_date, "cutoff": cutoff,
    }).mappings().one()

    if int(mv_row["cnt"]) > 0:
        physical: int | None = int(mv_row["bal"])
        source_label = "STOCK_MOVEMENT_LEDGER"
    else:
        snap = conn.execute(text("""
            SELECT on_hand FROM facts.stock_snapshot
            WHERE sku = :sku AND store_id = :loc
              AND world_version = :wv AND snapshot_date <= :od
            ORDER BY snapshot_date DESC LIMIT 1
        """), {
            "sku": sku, "loc": location_id,
            "wv": world_version, "od": origin_date,
        }).scalar()
        physical = int(snap) if snap is not None else None
        source_label = "STOCK_SNAPSHOT" if physical is not None else "MISSING"

    reserved = int(conn.execute(text("""
        SELECT COALESCE(SUM(quantity), 0)
        FROM inventory.reservation
        WHERE world_version = :wv AND scenario_id = :sc
          AND sku = :sku AND location_id = :loc
          AND available_at <= :cutoff
          AND (expires_at IS NULL OR expires_at > :cutoff)
          AND (released_available_at IS NULL OR released_available_at > :cutoff)
          AND (consumed_available_at IS NULL OR consumed_available_at > :cutoff)
    """), {
        "wv": world_version, "sc": scenario_id,
        "sku": sku, "loc": location_id, "cutoff": cutoff,
    }).scalar_one())

    if exclude_plan_run_id is not None:
        committed_out = int(conn.execute(text("""
            SELECT COALESCE(SUM(c.committed_qty), 0)
            FROM inventory.planning_commitment c
            LEFT JOIN inventory.recommendation r ON r.recommendation_id = c.recommendation_id
            WHERE c.world_version = :wv AND c.scenario_id = :sc
              AND c.sku = :sku AND c.source_location_id = :loc
              AND c.status = 'ACTIVE'
              AND (r.run_id IS NULL OR r.run_id <> :excl_run)
        """), {
            "wv": world_version, "sc": scenario_id,
            "sku": sku, "loc": location_id, "excl_run": exclude_plan_run_id,
        }).scalar_one())
    else:
        committed_out = int(conn.execute(text("""
            SELECT COALESCE(SUM(committed_qty), 0)
            FROM inventory.planning_commitment
            WHERE world_version = :wv AND scenario_id = :sc
              AND sku = :sku AND source_location_id = :loc
              AND status = 'ACTIVE'
        """), {
            "wv": world_version, "sc": scenario_id,
            "sku": sku, "loc": location_id,
        }).scalar_one())

    return physical, reserved, committed_out, source_label


def resolve_eligible_forecast_window(
    conn: Connection,
    *,
    world_version: str,
    scenario_id: str,
    sku: str,
    origin_date: date,
    location_scope: str,
    knowledge_cutoff: datetime | None = None,
) -> tuple[UUID | None, dict[str, Decimal], dict[str, int], set[str]]:
    """Shared target-date forecast eligibility resolver used by generation AND approval (R7 §3).

    For `origin_date` (e.g. 2026-11-29), requires the 7 distinct calendar target dates
    `origin_date + 1 .. origin_date + 7` (2026-11-30 .. 2026-12-06) — NEVER step-only filtering!
    Enforces `knowledge_cutoff <= kc` to prevent future knowledge leakage.
    Returns `(run_id, total_by_store, distinct_target_dates_by_store, duplicate_date_stores)`.
    """
    t_start = origin_date + timedelta(days=1)
    t_end = origin_date + timedelta(days=7)
    kc = knowledge_cutoff or business_cutoff(origin_date)

    fc_run_row = conn.execute(text("""
        SELECT fr.run_id, fr.origin_date, fr.knowledge_cutoff
        FROM forecasting.forecast_run fr
        WHERE fr.world_version = :wv AND fr.scenario_id = :sc
          AND fr.origin_date <= :od
          AND fr.knowledge_cutoff <= :kc
          AND fr.status = 'ESTIMATE'
          AND EXISTS (
              SELECT 1 FROM forecasting.daily_forecast df
              WHERE df.run_id = fr.run_id
                AND df.sku = :sku
                AND df.status = 'ESTIMATE'
                AND df.target_date BETWEEN :t_start AND :t_end
                AND (:loc = 'NATIONAL' OR df.store_id = :loc)
          )
        ORDER BY fr.origin_date DESC, fr.knowledge_cutoff DESC, fr.created_at DESC, fr.run_id DESC
        LIMIT 1
    """), {
        "wv": world_version, "sc": scenario_id, "sku": sku,
        "od": origin_date, "kc": kc, "t_start": t_start, "t_end": t_end, "loc": location_scope,
    }).mappings().first()

    if fc_run_row is None:
        return None, {}, {}, set()

    fc_run_id = UUID(str(fc_run_row["run_id"]))
    fc_rows = conn.execute(text("""
        SELECT store_id,
               COUNT(*)::int AS row_cnt,
               COUNT(DISTINCT target_date)::int AS date_cnt,
               SUM(point_forecast) AS total_fc
        FROM forecasting.daily_forecast
        WHERE run_id = :run_id AND sku = :sku
          AND status = 'ESTIMATE'
          AND target_date BETWEEN :t_start AND :t_end
          AND (:loc = 'NATIONAL' OR store_id = :loc)
        GROUP BY store_id
    """), {
        "run_id": fc_run_id, "sku": sku, "t_start": t_start, "t_end": t_end, "loc": location_scope,
    }).mappings().all()

    by_store: dict[str, Decimal] = {}
    dates_by_store: dict[str, int] = {}
    dup_stores: set[str] = set()
    for fr in fc_rows:
        sid = str(fr["store_id"])
        row_cnt = int(fr["row_cnt"])
        date_cnt = int(fr["date_cnt"])
        dates_by_store[sid] = date_cnt
        if row_cnt != date_cnt:
            dup_stores.add(sid)
        elif fr["total_fc"] is not None:
            by_store[sid] = Decimal(str(fr["total_fc"]))
    return fc_run_id, by_store, dates_by_store, dup_stores
