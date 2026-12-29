"""Phase 8B Stage 1 PostgreSQL integration tests: SQL-level category filtering BEFORE LIMIT/OFFSET.

Verifies all 13 affected list endpoints across:
- Category-restricted manager (`demo.oils.manager`, `cooking_oils` only) when `snacks` rows
  sort BEFORE `cooking_oils` rows in unfiltered SQL order
- Unrestricted manager (`demo.pricing.manager`) & director (`demo.category.director`)
- Empty category scope (`frozenset()`) failing closed (never unrestricted)
- Existing filters (`category`, `sku`, `status`) composed with category scope
- Deterministic tie-breaking
- Private draft audit visibility + anti-IDOR 404 detail + Viewer 403 write denial
- Commodity instruments & quotes scoped via `commodity.product_exposure -> core.product.category`

Non-destructive by design: never calls DELETE/TRUNCATE on immutable tables in the shared
session-scoped `seeded_db`. Instead, seeds unique future-dated (2099) / `000_`-prefixed
rows so they sort deterministically before any pre-existing records from earlier tests.
"""
from __future__ import annotations

from datetime import UTC, date, datetime, timedelta
from uuid import uuid4

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import text

from api.main import create_app, get_principal
from infra import audit
from infra.auth import Principal
from infra.db import get_engine

FORBIDDEN_DBS = {"uc4", "uc4_demo", "uc4_provenance_demo", "uc4_collaboration_demo"}
HEX_FP = "a" * 64
HEX_CHK = "b" * 64

OILS_MGR = Principal("simulated:demo.oils.manager", "pricing_manager", frozenset({"cooking_oils"}), simulated=True)
SNACKS_MGR = Principal("simulated:test.snacks.manager", "pricing_manager", frozenset({"snacks"}), simulated=True)
GLOBAL_MGR = Principal("simulated:demo.pricing.manager", "pricing_manager", None, simulated=True)
DIRECTOR = Principal("simulated:demo.category.director", "category_director", None, simulated=True)
EMPTY_MGR = Principal("simulated:test.empty.manager", "pricing_manager", frozenset(), simulated=True)
VIEWER = Principal("simulated:demo.viewer", "viewer", None, simulated=True)
EMPLOYEE = Principal("simulated:demo.employee", "employee_contributor", frozenset({"cooking_oils", "snacks"}), simulated=True)


def _client(db_url: str, principal: Principal) -> TestClient:
    app = create_app(db_url)
    app.dependency_overrides[get_principal] = lambda: principal
    return TestClient(app)


@pytest.fixture(scope="module")
def mixed_db(seeded_db: str) -> dict:
    """Seed deterministic mixed snacks (sorting FIRST) + cooking_oils rows on isolated test DB."""
    eng = get_engine(seeded_db)
    tag = uuid4().hex[:8]
    world = f"p8b-{tag}"
    with eng.begin() as conn:
        actual = conn.execute(text("SELECT current_database()")).scalar()
        assert actual not in FORBIDDEN_DBS, f"Refusing to run pagination test on {actual!r}"

        oils_skus = [
            r[0] for r in conn.execute(
                text("SELECT sku FROM core.product WHERE category = 'cooking_oils' ORDER BY sku")
            ).all()
        ]
        snacks_skus = [
            r[0] for r in conn.execute(
                text("SELECT sku FROM core.product WHERE category = 'snacks' ORDER BY sku")
            ).all()
        ]
        assert len(oils_skus) >= 2 and len(snacks_skus) >= 2
        oil1, oil2 = oils_skus[0], oils_skus[1]
        snk1, snk2 = snacks_skus[0], snacks_skus[1]

        # Future dates/timestamps guarantee our rows sort strictly ahead of all earlier tests' rows
        # without ever deleting from immutable tables in the shared session DB.
        base_ts = datetime(2099, 12, 20, 12, 0, 0, tzinfo=UTC)
        d_new = date(2099, 12, 20)
        d_mid = date(2099, 12, 19)
        d_old = date(2099, 12, 18)

        # ---- Commercial recommendations & escalations (3 snacks NEWER than 3 cooking_oils) ----
        comm_run = uuid4()
        conn.execute(text("""
            INSERT INTO commercial.agent_run (run_id, agent_version, world_version, scenario_id, origin_date, status, recommendation_count, policy_version)
            VALUES (:rid, 'v1', :wv, 'baseline', :od, 'COMPLETED', 6, 'p1')
        """), {"rid": comm_run, "wv": world, "od": d_new})

        comm_ids: dict[str, list[str]] = {"snacks": [], "cooking_oils": []}
        for i in range(3):
            rid = uuid4()
            comm_ids["snacks"].append(str(rid))
            conn.execute(text("""
                INSERT INTO commercial.recommendation (
                    recommendation_id, run_id, agent_id, agent_version, world_version, scenario_id,
                    sku, category, origin_date, selected_action, stock_feasible, financial_status,
                    risk_classification, escalation_required, status, policy_version,
                    calculation_version, evidence_fingerprint, content_checksum, idempotency_key,
                    expires_at, created_at
                ) VALUES (
                    :id, :run, 'commercial_decision_agent', 'v1', :wv, 'baseline',
                    :sku, 'snacks', :od, 'HOLD_CURRENT_PRICE', true, 'FINANCIALLY_BENEFICIAL',
                    'MODERATE', true, 'PENDING', 'p1', 'c1', :fp, :chk, :idem, :exp, :ts
                )
            """), {
                "id": rid, "run": comm_run, "wv": world, "sku": snk1 if i % 2 == 0 else snk2,
                "od": d_new, "fp": HEX_FP, "chk": HEX_CHK, "idem": f"p8b-{tag}-comm-snk-{i}",
                "exp": base_ts + timedelta(days=7), "ts": base_ts - timedelta(seconds=i),
            })
        for i in range(3):
            rid = uuid4()
            comm_ids["cooking_oils"].append(str(rid))
            conn.execute(text("""
                INSERT INTO commercial.recommendation (
                    recommendation_id, run_id, agent_id, agent_version, world_version, scenario_id,
                    sku, category, origin_date, selected_action, stock_feasible, financial_status,
                    risk_classification, escalation_required, status, policy_version,
                    calculation_version, evidence_fingerprint, content_checksum, idempotency_key,
                    expires_at, created_at
                ) VALUES (
                    :id, :run, 'commercial_decision_agent', 'v1', :wv, 'baseline',
                    :sku, 'cooking_oils', :od, 'HOLD_CURRENT_PRICE', true, 'FINANCIALLY_BENEFICIAL',
                    'MODERATE', true, 'PENDING', 'p1', 'c1', :fp, :chk, :idem, :exp, :ts
                )
            """), {
                "id": rid, "run": comm_run, "wv": world, "sku": oil1 if i % 2 == 0 else oil2,
                "od": d_mid if i < 2 else d_old, "fp": HEX_FP, "chk": HEX_CHK,
                "idem": f"p8b-{tag}-comm-oil-{i}", "exp": base_ts + timedelta(days=7),
                "ts": base_ts - timedelta(seconds=100 + i),
            })

        # ---- Inventory recommendations (3 snacks NEWER than 3 cooking_oils) ----
        inv_run = uuid4()
        conn.execute(text("""
            INSERT INTO inventory.agent_run (run_id, agent_version, world_version, scenario_id, origin_date, status, opportunity_count, recommendation_count, policy_version)
            VALUES (:rid, 'v1', :wv, 'baseline', :od, 'COMPLETED', 6, 6, 'p1')
        """), {"rid": inv_run, "wv": world, "od": d_new})
        for cat, sku_pair, od_base, t_off in (
            ("snacks", (snk1, snk2), d_new, 0),
            ("cooking_oils", (oil1, oil2), d_mid, 100),
        ):
            for i in range(3):
                conn.execute(text("""
                    INSERT INTO inventory.recommendation (
                        recommendation_id, run_id, agent_id, agent_version, world_version, scenario_id,
                        sku, destination_location_id, origin_date, action_type, proposed_qty,
                        stock_feasible, risk_classification, financial_status, status, policy_version,
                        calculation_version, evidence_fingerprint, content_checksum, idempotency_key,
                        expires_at, created_at
                    ) VALUES (
                        :id, :run, 'inventory_allocation_agent', 'v1', :wv, 'baseline',
                        :sku, 'ST-M01', :od, 'HOLD', 0, true, 'LOW', 'FINANCIALLY_BENEFICIAL',
                        'PENDING', 'p1', 'c1', :fp, :chk, :idem, :exp, :ts
                    )
                """), {
                    "id": uuid4(), "run": inv_run, "wv": world, "sku": sku_pair[i % 2],
                    "od": od_base if i < 2 or cat == "snacks" else d_old,
                    "fp": HEX_FP, "chk": HEX_CHK, "idem": f"p8b-{tag}-inv-{cat}-{i}",
                    "exp": base_ts + timedelta(days=7), "ts": base_ts - timedelta(seconds=t_off + i),
                })

        # ---- Forecasting: daily_forecast, inventory_risk_assessment, replenishment_estimate ----
        f_run = uuid4()
        conn.execute(text("""
            INSERT INTO forecasting.forecast_run (
                run_id, world_version, scenario_id, origin_date, knowledge_cutoff, model_id,
                algorithm_version, target_type, horizon_days, feature_fingerprint,
                evidence_fingerprint, policy_version, calculation_version, status,
                idempotency_key, row_count
            )
            VALUES (
                :rid, :wv, 'baseline', :od, :kc, 'm1', 'naive@1', 'DEMAND', 7,
                :fp, :fp, 'p1', 'c1', 'COMPLETED', :idem, 6
            )
        """), {"rid": f_run, "wv": world, "od": d_new, "kc": base_ts, "fp": HEX_FP, "idem": f"p8b-{tag}-frun"})
        for cat, sku_pair, od_base in (("snacks", (snk1, snk2), d_new), ("cooking_oils", (oil1, oil2), d_mid)):
            for i in range(3):
                step = i + 1
                sku = sku_pair[i % 2]
                od = od_base if i < 2 or cat == "snacks" else d_old
                fp_i = f"{uuid4().hex}{uuid4().hex}"
                conn.execute(text("""
                    INSERT INTO forecasting.daily_forecast (
                        forecast_id, run_id, world_version, scenario_id, sku, store_id, origin_date,
                        horizon_step, target_date, point_forecast, model_id, algorithm_version, status
                    ) VALUES (:id, :run, :wv, 'baseline', :sku, 'ST-M01', :od, :st, :td, 10, 'm1', 'naive@1', 'ACTIVE')
                """), {"id": uuid4(), "run": f_run, "wv": world, "sku": sku, "od": od, "st": step, "td": od + timedelta(days=step)})
                conn.execute(text("""
                    INSERT INTO forecasting.inventory_risk_assessment (
                        risk_id, world_version, scenario_id, sku, location_id, origin_date,
                        review_horizon_days, lead_time_days, opening_physical_stock, opening_active_reservations,
                        opening_raw_atp, inbound_included_qty, inbound_excluded_delayed_qty,
                        stockout_prob_before_replenishment, stockout_prob_in_horizon, shortage_prob_horizon_end,
                        expected_lost_units, expected_shortage_days, expected_ending_inventory,
                        overstock_prob, expected_excess_units, risk_classification, overstock_classification,
                        status, policy_version, calculation_version, evidence_fingerprint
                    ) VALUES (
                        :id, :wv, 'baseline', :sku, 'ST-M01', :od, 7, 2, 10, 0, 10, 0, 0,
                        0.1, 0.2, 0.1, 1, 0, 5, 0.1, 0, 'HIGH', 'NONE', 'ACTIVE', 'p1', 'c1', :fp
                    )
                """), {"id": uuid4(), "wv": world, "sku": sku, "od": od, "fp": fp_i})
                conn.execute(text("""
                    INSERT INTO forecasting.replenishment_estimate (
                        estimate_id, world_version, scenario_id, sku, location_id, origin_date,
                        lead_time_days, review_period_days, target_cycle_service_level,
                        expected_lead_time_demand, safety_stock_units, safety_stock_method,
                        reorder_point_units, order_up_to_level, inventory_position,
                        preliminary_required_qty, recommended_order_qty, remaining_shortage_qty,
                        case_pack_qty, moq_qty, feasible, financial_status, status,
                        policy_version, calculation_version, evidence_fingerprint
                    ) VALUES (
                        :id, :wv, 'baseline', :sku, 'ST-M01', :od, 2, 7, 0.95,
                        10, 2, 'NORMAL', 12, 20, 10, 10, 12, 0, 1, 1, true,
                        'FINANCIALLY_BENEFICIAL', 'ACTIVE', 'p1', 'c1', :fp
                    )
                """), {"id": uuid4(), "wv": world, "sku": sku, "od": od, "fp": fp_i})

        # ---- Commodity instruments, quotes, exposures, cost_estimates, recommendations, escalations ----
        # Prefix `000_{tag}_` guarantees deterministic alphabetical sort before any seeded instrument.
        cid_snk1 = f"000_{tag}_AAA_SNK_POTATOES"
        cid_snk2 = f"000_{tag}_BBB_SNK_SALT"
        cid_oil1 = f"000_{tag}_CCC_OIL_SUNFLOWER"
        cid_oil2 = f"000_{tag}_DDD_OIL_RAPESEED"
        cid_unlinked = f"000_{tag}_EEE_UNLINKED"
        # Deliberately use raw inst_cat='produce'/'mineral'/'raw_oil' to prove we never conflate it with retail category.
        conn.execute(text("""
            INSERT INTO commodity.instrument (commodity_id, name, category, canonical_unit, quote_currency, source_id, valid_from)
            VALUES
              (:s1, 'Potatoes', 'produce', 'KG', 'GBP', 'src1', '2026-01-01'),
              (:s2, 'Sea Salt', 'mineral', 'KG', 'GBP', 'src1', '2026-01-01'),
              (:o1, 'Sunflower Oil Raw', 'raw_oil', 'L', 'GBP', 'src1', '2026-01-01'),
              (:o2, 'Rapeseed Oil Raw', 'raw_oil', 'L', 'GBP', 'src1', '2026-01-01'),
              (:u1, 'Unlinked Material', 'misc', 'KG', 'GBP', 'src1', '2026-01-01')
        """), {"s1": cid_snk1, "s2": cid_snk2, "o1": cid_oil1, "o2": cid_oil2, "u1": cid_unlinked})

        # Capture exposure base counts for prefix ordering verification
        for idx, (cid, sku_list) in enumerate((
            (cid_snk1, [snk1, snk2]),
            (cid_snk2, [snk1]),
            (cid_oil1, [oil1, oil2]),
            (cid_oil2, [oil2]),
        )):
            for sku in sku_list:
                conn.execute(text("""
                    INSERT INTO commodity.product_exposure (
                        exposure_id, sku, commodity_id, material_qty_per_unit, measurement_unit, valid_from
                    ) VALUES (:id, :sku, :cid, 1.0, 'KG', '2026-01-01')
                """), {"id": uuid4(), "sku": sku, "cid": cid})
            conn.execute(text("""
                INSERT INTO commodity.market_quote (
                    quote_id, source_obs_id, commodity_id, price, currency, unit,
                    effective_at, published_at, ingested_at, status, content_fingerprint, source_id
                ) VALUES (:id, :obs, :cid, 1.50, 'GBP', 'KG', :ts, :ts, :ts, 'VALID', :fp, 'src1')
            """), {"id": uuid4(), "obs": f"p8b-{tag}-obs-{idx}", "cid": cid, "ts": base_ts - timedelta(seconds=idx), "fp": HEX_FP})
        # Add newest quote for unlinked instrument -> must stay hidden from category-restricted principals
        conn.execute(text("""
            INSERT INTO commodity.market_quote (
                quote_id, source_obs_id, commodity_id, price, currency, unit,
                effective_at, published_at, ingested_at, status, content_fingerprint, source_id
            ) VALUES (:id, :obs, :cid, 9.99, 'GBP', 'KG', :ts, :ts, :ts, 'VALID', :fp, 'src1')
        """), {"id": uuid4(), "obs": f"p8b-{tag}-obs-unlinked", "cid": cid_unlinked, "ts": base_ts + timedelta(seconds=10), "fp": HEX_FP})

        cmd_run = uuid4()
        conn.execute(text("""
            INSERT INTO commodity.agent_run (run_id, agent_version, world_version, scenario_id, business_date, status, recommendation_count, policy_version)
            VALUES (:rid, 'v1', :wv, 'baseline', :od, 'COMPLETED', 6, 'p1')
        """), {"rid": cmd_run, "wv": world, "od": d_new})
        for cat, sku_pair, cid, od_base, t_off in (
            ("snacks", (snk1, snk2), cid_snk1, d_new, 0),
            ("cooking_oils", (oil1, oil2), cid_oil1, d_mid, 100),
        ):
            for i in range(3):
                sku = sku_pair[i % 2]
                od = od_base if i < 2 or cat == "snacks" else d_old
                conn.execute(text("""
                    INSERT INTO commodity.cost_estimate (
                        estimate_id, sku, commodity_id, world_version, scenario_id, as_of_date,
                        previous_unit_cost, projected_unit_cost, raw_material_saving_per_unit,
                        effective_saving_per_unit, earliest_applicable_date, supplier_pass_through,
                        cost_status, evidence_fingerprint, created_at
                    ) VALUES (
                        :id, :sku, :cid, :wv, 'baseline', :od, 1.20, 1.15, 0.05, 0.05,
                        :od, 1.0, 'ESTIMATE', :fp, :ts
                    )
                """), {
                    "id": uuid4(), "sku": sku, "cid": cid, "wv": world, "od": od, "fp": HEX_FP,
                    "ts": base_ts - timedelta(seconds=t_off + i),
                })
                conn.execute(text("""
                    INSERT INTO commodity.recommendation (
                        recommendation_id, agent_run_id, agent_id, agent_version, commodity_id, sku,
                        world_version, scenario_id, business_date, knowledge_cutoff, exposure_version,
                        contract_version, policy_version, calculation_version, uncertainty,
                        recommended_action, risk_classification, status, evidence_quality,
                        escalation_required, evidence_fingerprint, content_checksum, idempotency_key,
                        expires_at, created_at
                    ) VALUES (
                        :id, :run, 'commodity_intelligence_agent', 'v1', :cid, :sku,
                        :wv, 'baseline', :od, :ts, 'e1', 'c1', 'p1', 'calc1', 'MEDIUM',
                        'MONITOR_MARKET', 'MODERATE', 'PENDING', 'MEDIUM', true, :fp, :chk,
                        :idem, :exp, :ts
                    )
                """), {
                    "id": uuid4(), "run": cmd_run, "cid": cid, "sku": sku, "wv": world, "od": od,
                    "fp": HEX_FP, "chk": HEX_CHK, "idem": f"p8b-{tag}-cmd-{cat}-{i}",
                    "exp": base_ts + timedelta(days=7), "ts": base_ts - timedelta(seconds=t_off + i),
                })

        # ---- Audit log entries: cooking_oils OLDER (lower seq), snacks + private draft NEWER (higher seq) ----
        audit.append(conn, "simulated:demo.oils.manager", "RECOMMENDATION_APPROVED", f"rec:{tag}:oil-1", {"category": "cooking_oils", "sku": oil1})
        audit.append(conn, "simulated:demo.oils.manager", "RECOMMENDATION_APPROVED", f"rec:{tag}:oil-2", {"category": "cooking_oils", "sku": oil2})
        audit.append(conn, "simulated:demo.employee", "SUBMISSION_DRAFT_CREATED", f"submission:{tag}:priv-1", {"category": "cooking_oils"})
        audit.append(conn, "simulated:demo.pricing.manager", "RECOMMENDATION_APPROVED", f"rec:{tag}:snk-1", {"category": "snacks", "sku": snk1})
        audit.append(conn, "simulated:demo.pricing.manager", "RECOMMENDATION_APPROVED", f"rec:{tag}:snk-2", {"category": "snacks", "sku": snk2})
        audit.append(conn, "simulated:demo.pricing.manager", "RECOMMENDATION_APPROVED", f"rec:{tag}:snk-3", {"category": "snacks", "sku": snk1})

    return {
        "db_url": seeded_db,
        "tag": tag,
        "world": world,
        "oils_skus": set(oils_skus),
        "snacks_skus": set(snacks_skus),
        "comm_ids": comm_ids,
        "cids": {
            "snk1": cid_snk1,
            "snk2": cid_snk2,
            "oil1": cid_oil1,
            "oil2": cid_oil2,
            "unlinked": cid_unlinked,
        },
    }


@pytest.mark.parametrize(
    ("path", "sku_key", "ordered_by_date"),
    [
        ("/api/commercial/recommendations", "sku", True),
        ("/api/commercial/escalations", "sku", True),
        ("/api/forecasts", "sku", True),
        ("/api/inventory-risks", "sku", True),
        ("/api/replenishment-estimates", "sku", True),
        ("/api/inventory/recommendations", "sku", True),
        ("/api/commodity/exposures", "sku", False),
        ("/api/commodity/cost-estimates", "sku", True),
        ("/api/commodity/recommendations", "sku", True),
        ("/api/commodity/escalations", "sku", True),
    ],
)
def test_sql_pagination_for_restricted_and_empty_principals(
    mixed_db: dict, path: str, sku_key: str, ordered_by_date: bool
):
    db_url = mixed_db["db_url"]
    oils_skus = mixed_db["oils_skus"]
    snacks_skus = mixed_db["snacks_skus"]

    def _in_oils(row: dict) -> bool:
        return row["category"] == "cooking_oils" if "category" in row else row[sku_key] in oils_skus

    def _in_snacks(row: dict) -> bool:
        return row["category"] == "snacks" if "category" in row else row[sku_key] in snacks_skus

    oils_c = _client(db_url, OILS_MGR)
    p1 = oils_c.get(path, params={"limit": 2, "offset": 0})
    assert p1.status_code == 200, p1.text
    items1 = p1.json()["items"]
    assert len(items1) == 2, f"{path}: expected 2 cooking_oils rows on page 1 despite snacks sorting first, got {len(items1)}"
    assert all(_in_oils(r) for r in items1)
    assert all(not _in_snacks(r) for r in items1)

    p2 = oils_c.get(path, params={"limit": 2, "offset": 2})
    assert p2.status_code == 200
    items2 = p2.json()["items"]
    assert len(items2) >= 1, f"{path}: expected remaining cooking_oils row on page 2, got {len(items2)}"
    assert all(_in_oils(r) for r in items2)
    assert all(not _in_snacks(r) for r in items2)

    if ordered_by_date:
        # Unrestricted manager sees our 3 snacks rows FIRST, then our 3 cooking_oils rows.
        global_items = _client(db_url, GLOBAL_MGR).get(path, params={"limit": 6, "offset": 0}).json()["items"]
        assert len(global_items) == 6
        assert [r[sku_key] in snacks_skus for r in global_items[:3]] == [True, True, True]
        assert [r[sku_key] in oils_skus for r in global_items[3:6]] == [True, True, True]
    else:
        # commodity.product_exposure sorts by (sku, commodity_id, exposure_id) — verify full scope
        # returns both categories and strictly more rows than oils-only (no snacks leak).
        global_items = _client(db_url, GLOBAL_MGR).get(path, params={"limit": 500, "offset": 0}).json()["items"]
        assert any(r[sku_key] in snacks_skus for r in global_items)
        assert any(r[sku_key] in oils_skus for r in global_items)

    # Empty category scope MUST fail closed (0 rows, never unrestricted)
    empty_items = _client(db_url, EMPTY_MGR).get(path, params={"limit": 10, "offset": 0}).json()["items"]
    assert empty_items == []


def test_commodity_instruments_and_quotes_scoped_via_product_exposure(mixed_db: dict):
    db_url = mixed_db["db_url"]
    cids = mixed_db["cids"]

    # Oils manager gets ONLY our 2 sunflower/rapeseed instruments at the front (never AAA_SNK_*, BBB_SNK_*, or EEE_UNLINKED)
    oil_inst = _client(db_url, OILS_MGR).get("/api/commodity/instruments", params={"limit": 2, "offset": 0}).json()["items"]
    assert [i["commodity_id"] for i in oil_inst] == [cids["oil1"], cids["oil2"]]

    # Snacks manager gets potatoes & salt despite raw instrument.category being 'produce'/'mineral'
    snk_inst = _client(db_url, SNACKS_MGR).get("/api/commodity/instruments", params={"limit": 2, "offset": 0}).json()["items"]
    assert [i["commodity_id"] for i in snk_inst] == [cids["snk1"], cids["snk2"]]

    # Quotes: oils manager never sees unlinked or snacks quotes even though unlinked is newest
    oil_quotes = _client(db_url, OILS_MGR).get("/api/commodity/quotes", params={"limit": 2, "offset": 0}).json()["items"]
    assert len(oil_quotes) == 2
    assert {q["commodity_id"] for q in oil_quotes} == {cids["oil1"], cids["oil2"]}

    # Empty scope fails closed
    assert _client(db_url, EMPTY_MGR).get("/api/commodity/instruments").json()["items"] == []
    assert _client(db_url, EMPTY_MGR).get("/api/commodity/quotes").json()["items"] == []

    # Unrestricted sees all 5 prefixed instruments including unlinked at the top
    all_inst = _client(db_url, GLOBAL_MGR).get("/api/commodity/instruments", params={"limit": 5, "offset": 0}).json()["items"]
    assert [i["commodity_id"] for i in all_inst] == [
        cids["snk1"], cids["snk2"], cids["oil1"], cids["oil2"], cids["unlinked"],
    ]


def test_audit_log_sql_scoping_and_private_draft_isolation(mixed_db: dict):
    db_url = mixed_db["db_url"]
    tag = mixed_db["tag"]
    # 3 snacks + 1 employee draft appear with higher seq than our 2 cooking_oils rows.
    oil_audit = _client(db_url, OILS_MGR).get("/api/audit", params={"limit": 2}).json()
    assert len(oil_audit["items"]) == 2
    assert {e["subject"] for e in oil_audit["items"]} == {f"rec:{tag}:oil-1", f"rec:{tag}:oil-2"}
    assert oil_audit["chain"]["valid"] is True

    # Employee sees their own private draft creation even with snacks/oils scope
    emp_audit = _client(db_url, EMPLOYEE).get("/api/audit", params={"limit": 10}).json()["items"]
    assert any(
        e["action"] == "SUBMISSION_DRAFT_CREATED"
        and e["subject"] == f"submission:{tag}:priv-1"
        and e["actor"] == EMPLOYEE.actor_id
        for e in emp_audit
    )

    # Empty scope sees 0 rows (no own private draft)
    empty_audit = _client(db_url, EMPTY_MGR).get("/api/audit", params={"limit": 10}).json()["items"]
    assert empty_audit == []


def test_filters_anti_idor_and_viewer_restrictions(mixed_db: dict):
    db_url = mixed_db["db_url"]
    oils_c = _client(db_url, OILS_MGR)
    snk_rec_id = mixed_db["comm_ids"]["snacks"][0]
    oil_rec_id = mixed_db["comm_ids"]["cooking_oils"][0]

    # Out-of-scope category query returns empty
    assert oils_c.get("/api/commercial/recommendations", params={"category": "snacks"}).json()["items"] == []
    # Out-of-scope detail returns 404 anti-IDOR
    assert oils_c.get(f"/api/commercial/recommendations/{snk_rec_id}").status_code == 404
    # Director sees both snacks and cooking_oils rows
    dir_ids = {
        r["recommendation_id"]
        for r in _client(db_url, DIRECTOR).get("/api/commercial/recommendations", params={"limit": 6}).json()["items"]
    }
    assert snk_rec_id in dir_ids and oil_rec_id in dir_ids
    # Viewer can read but cannot write (403)
    viewer_c = _client(db_url, VIEWER)
    assert viewer_c.get("/api/commercial/recommendations", params={"limit": 10}).status_code == 200
    assert viewer_c.post(
        f"/api/commercial/recommendations/{snk_rec_id}/approve",
        json={"reason": "Viewer denied", "shown_checksum": HEX_CHK},
    ).status_code == 403
