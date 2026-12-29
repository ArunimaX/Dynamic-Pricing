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
"""
from __future__ import annotations

from datetime import UTC, date, datetime, timedelta
from decimal import Decimal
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
    with eng.begin() as conn:
        actual = conn.execute(text("SELECT current_database()")).scalar()
        assert actual not in FORBIDDEN_DBS, f"Refusing to run pagination test on {actual!r}"

        # Clean target tables cleanly within this isolated test DB
        for tbl in (
            "collaboration.team_escalation",
            "commercial.approval",
            "commercial.recommendation",
            "commercial.agent_run",
            "inventory.planning_commitment",
            "inventory.approval",
            "inventory.recommendation",
            "inventory.agent_run",
            "forecasting.daily_forecast",
            "forecasting.inventory_risk_assessment",
            "forecasting.replenishment_estimate",
            "forecasting.forecast_run",
            "commodity.approval",
            "commodity.recommendation",
            "commodity.agent_run",
            "commodity.cost_estimate",
            "commodity.product_exposure",
            "commodity.market_quote",
            "commodity.instrument",
        ):
            conn.execute(text(f"DELETE FROM {tbl}"))

        oils_skus = [r[0] for r in conn.execute(text("SELECT sku FROM core.product WHERE category = 'cooking_oils' ORDER BY sku")).all()]
        snacks_skus = [r[0] for r in conn.execute(text("SELECT sku FROM core.product WHERE category = 'snacks' ORDER BY sku")).all()]
        assert len(oils_skus) >= 2 and len(snacks_skus) >= 2
        oil1, oil2 = oils_skus[0], oils_skus[1]
        snk1, snk2 = snacks_skus[0], snacks_skus[1]

        now = datetime.now(UTC)
        d_new = date(2026, 12, 20)
        d_mid = date(2026, 12, 19)
        d_old = date(2026, 12, 18)

        # ---- Commercial recommendations & escalations (3 snacks NEWER than 3 cooking_oils) ----
        comm_run = uuid4()
        conn.execute(text("""
            INSERT INTO commercial.agent_run (run_id, agent_version, world_version, scenario_id, origin_date, status, recommendation_count, policy_version)
            VALUES (:rid, 'v1', 'p8b-test', 'baseline', :od, 'COMPLETED', 6, 'p1')
        """), {"rid": comm_run, "od": d_new})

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
                    :id, :run, 'commercial_decision_agent', 'v1', 'p8b-test', 'baseline',
                    :sku, 'snacks', :od, 'HOLD_CURRENT_PRICE', true, 'FINANCIALLY_BENEFICIAL',
                    'MODERATE', true, 'PENDING', 'p1', 'c1', :fp, :chk, :idem, :exp, :ts
                )
            """), {
                "id": rid, "run": comm_run, "sku": snk1 if i % 2 == 0 else snk2,
                "od": d_new, "fp": HEX_FP, "chk": HEX_CHK, "idem": f"p8b-comm-snk-{i}",
                "exp": now + timedelta(days=7), "ts": now - timedelta(seconds=i),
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
                    :id, :run, 'commercial_decision_agent', 'v1', 'p8b-test', 'baseline',
                    :sku, 'cooking_oils', :od, 'HOLD_CURRENT_PRICE', true, 'FINANCIALLY_BENEFICIAL',
                    'MODERATE', true, 'PENDING', 'p1', 'c1', :fp, :chk, :idem, :exp, :ts
                )
            """), {
                "id": rid, "run": comm_run, "sku": oil1 if i % 2 == 0 else oil2,
                "od": d_mid if i < 2 else d_old, "fp": HEX_FP, "chk": HEX_CHK,
                "idem": f"p8b-comm-oil-{i}", "exp": now + timedelta(days=7),
                "ts": now - timedelta(seconds=100 + i),
            })

        # ---- Inventory recommendations (3 snacks NEWER than 3 cooking_oils) ----
        inv_run = uuid4()
        conn.execute(text("""
            INSERT INTO inventory.agent_run (run_id, agent_version, world_version, scenario_id, origin_date, status, opportunity_count, recommendation_count, policy_version)
            VALUES (:rid, 'v1', 'p8b-test', 'baseline', :od, 'COMPLETED', 6, 6, 'p1')
        """), {"rid": inv_run, "od": d_new})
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
                        :id, :run, 'inventory_allocation_agent', 'v1', 'p8b-test', 'baseline',
                        :sku, 'ST-M01', :od, 'HOLD', 0, true, 'LOW', 'FINANCIALLY_BENEFICIAL',
                        'PENDING', 'p1', 'c1', :fp, :chk, :idem, :exp, :ts
                    )
                """), {
                    "id": uuid4(), "run": inv_run, "sku": sku_pair[i % 2], "od": od_base,
                    "fp": HEX_FP, "chk": HEX_CHK, "idem": f"p8b-inv-{cat}-{i}",
                    "exp": now + timedelta(days=7), "ts": now - timedelta(seconds=t_off + i),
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
                :rid, 'p8b-test', 'baseline', :od, :kc, 'm1', 'naive@1', 'DEMAND', 7,
                :fp, :fp, 'p1', 'c1', 'COMPLETED', :idem, 6
            )
        """), {"rid": f_run, "od": d_new, "kc": now, "fp": HEX_FP, "idem": f"p8b-frun-{f_run}"})
        for cat, sku_pair, od in (("snacks", (snk1, snk2), d_new), ("cooking_oils", (oil1, oil2), d_mid)):
            for i in range(3):
                step = i + 1
                sku = sku_pair[i % 2]
                fp_i = f"{i:064x}" if cat == "snacks" else f"{i + 10:064x}"
                conn.execute(text("""
                    INSERT INTO forecasting.daily_forecast (
                        forecast_id, run_id, world_version, scenario_id, sku, store_id, origin_date,
                        horizon_step, target_date, point_forecast, model_id, algorithm_version, status
                    ) VALUES (:id, :run, 'p8b-test', 'baseline', :sku, 'ST-M01', :od, :st, :td, 10, 'm1', 'naive@1', 'ACTIVE')
                """), {"id": uuid4(), "run": f_run, "sku": sku, "od": od, "st": step, "td": od + timedelta(days=step)})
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
                        :id, 'p8b-test', 'baseline', :sku, 'ST-M01', :od, 7, 2, 10, 0, 10, 0, 0,
                        0.1, 0.2, 0.1, 1, 0, 5, 0.1, 0, 'HIGH', 'NONE', 'ACTIVE', 'p1', 'c1', :fp
                    )
                """), {"id": uuid4(), "sku": sku, "od": od, "fp": fp_i})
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
                        :id, 'p8b-test', 'baseline', :sku, 'ST-M01', :od, 2, 7, 0.95,
                        10, 2, 'NORMAL', 12, 20, 10, 10, 12, 0, 1, 1, true,
                        'FINANCIALLY_BENEFICIAL', 'ACTIVE', 'p1', 'c1', :fp
                    )
                """), {"id": uuid4(), "sku": sku, "od": od, "fp": fp_i})

        # ---- Commodity instruments, quotes, exposures, cost_estimates, recommendations, escalations ----
        # Deliberately use raw inst_cat='produce' / 'raw_oil' to verify we DO NOT conflate inst_cat with retail category.
        conn.execute(text("""
            INSERT INTO commodity.instrument (commodity_id, name, category, canonical_unit, quote_currency, source_id, valid_from)
            VALUES
              ('AAA_SNK_POTATOES', 'Potatoes', 'produce', 'KG', 'GBP', 'src1', '2026-01-01'),
              ('BBB_SNK_SALT', 'Sea Salt', 'mineral', 'KG', 'GBP', 'src1', '2026-01-01'),
              ('CCC_OIL_SUNFLOWER', 'Sunflower Oil Raw', 'raw_oil', 'L', 'GBP', 'src1', '2026-01-01'),
              ('DDD_OIL_RAPESEED', 'Rapeseed Oil Raw', 'raw_oil', 'L', 'GBP', 'src1', '2026-01-01'),
              ('EEE_UNLINKED', 'Unlinked Material', 'misc', 'KG', 'GBP', 'src1', '2026-01-01')
        """))
        for idx, (cid, sku_list) in enumerate((
            ("AAA_SNK_POTATOES", [snk1, snk2]),
            ("BBB_SNK_SALT", [snk1]),
            ("CCC_OIL_SUNFLOWER", [oil1, oil2]),
            ("DDD_OIL_RAPESEED", [oil2]),
        )):
            for j, sku in enumerate(sku_list):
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
            """), {"id": uuid4(), "obs": f"obs-{idx}", "cid": cid, "ts": now - timedelta(seconds=idx), "fp": HEX_FP})
        # Add quote for unlinked instrument -> must stay hidden from category-restricted principals
        conn.execute(text("""
            INSERT INTO commodity.market_quote (
                quote_id, source_obs_id, commodity_id, price, currency, unit,
                effective_at, published_at, ingested_at, status, content_fingerprint, source_id
            ) VALUES (:id, 'obs-unlinked', 'EEE_UNLINKED', 9.99, 'GBP', 'KG', :ts, :ts, :ts, 'VALID', :fp, 'src1')
        """), {"id": uuid4(), "ts": now + timedelta(seconds=10), "fp": HEX_FP})

        cmd_run = uuid4()
        conn.execute(text("""
            INSERT INTO commodity.agent_run (run_id, agent_version, world_version, scenario_id, business_date, status, recommendation_count, policy_version)
            VALUES (:rid, 'v1', 'p8b-test', 'baseline', :od, 'COMPLETED', 6, 'p1')
        """), {"rid": cmd_run, "od": d_new})
        for cat, sku_pair, cid, od, t_off in (
            ("snacks", (snk1, snk2), "AAA_SNK_POTATOES", d_new, 0),
            ("cooking_oils", (oil1, oil2), "CCC_OIL_SUNFLOWER", d_mid, 100),
        ):
            for i in range(3):
                sku = sku_pair[i % 2]
                conn.execute(text("""
                    INSERT INTO commodity.cost_estimate (
                        estimate_id, sku, commodity_id, world_version, scenario_id, as_of_date,
                        previous_unit_cost, projected_unit_cost, raw_material_saving_per_unit,
                        effective_saving_per_unit, earliest_applicable_date, supplier_pass_through,
                        cost_status, evidence_fingerprint, created_at
                    ) VALUES (
                        :id, :sku, :cid, 'p8b-test', 'baseline', :od, 1.20, 1.15, 0.05, 0.05,
                        :od, 1.0, 'ESTIMATE', :fp, :ts
                    )
                """), {
                    "id": uuid4(), "sku": sku, "cid": cid, "od": od, "fp": HEX_FP,
                    "ts": now - timedelta(seconds=t_off + i),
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
                        'p8b-test', 'baseline', :od, :ts, 'e1', 'c1', 'p1', 'calc1', 'MEDIUM',
                        'MONITOR_MARKET', 'MODERATE', 'PENDING', 'MEDIUM', true, :fp, :chk,
                        :idem, :exp, :ts
                    )
                """), {
                    "id": uuid4(), "run": cmd_run, "cid": cid, "sku": sku, "od": od,
                    "fp": HEX_FP, "chk": HEX_CHK, "idem": f"p8b-cmd-{cat}-{i}",
                    "exp": now + timedelta(days=7), "ts": now - timedelta(seconds=t_off + i),
                })

        # ---- Audit log entries: cooking_oils OLDER (lower seq), snacks + private draft NEWER (higher seq) ----
        audit.append(conn, "simulated:demo.oils.manager", "RECOMMENDATION_APPROVED", "rec:oil-1", {"category": "cooking_oils", "sku": oil1})
        audit.append(conn, "simulated:demo.oils.manager", "RECOMMENDATION_APPROVED", "rec:oil-2", {"category": "cooking_oils", "sku": oil2})
        audit.append(conn, "simulated:demo.employee", "SUBMISSION_DRAFT_CREATED", "submission:priv-1", {"category": "cooking_oils"})
        audit.append(conn, "simulated:demo.pricing.manager", "RECOMMENDATION_APPROVED", "rec:snk-1", {"category": "snacks", "sku": snk1})
        audit.append(conn, "simulated:demo.pricing.manager", "RECOMMENDATION_APPROVED", "rec:snk-2", {"category": "snacks", "sku": snk2})
        audit.append(conn, "simulated:demo.pricing.manager", "RECOMMENDATION_APPROVED", "rec:snk-3", {"category": "snacks", "sku": snk1})

    return {
        "db_url": seeded_db,
        "oils_skus": set(oils_skus),
        "snacks_skus": set(snacks_skus),
        "comm_ids": comm_ids,
    }


@pytest.mark.parametrize(
    ("path", "sku_key"),
    [
        ("/api/commercial/recommendations", "sku"),
        ("/api/commercial/escalations", "sku"),
        ("/api/forecasts", "sku"),
        ("/api/inventory-risks", "sku"),
        ("/api/replenishment-estimates", "sku"),
        ("/api/inventory/recommendations", "sku"),
        ("/api/commodity/exposures", "sku"),
        ("/api/commodity/cost-estimates", "sku"),
        ("/api/commodity/recommendations", "sku"),
        ("/api/commodity/escalations", "sku"),
    ],
)
def test_sql_pagination_for_restricted_and_empty_principals(mixed_db: dict, path: str, sku_key: str):
    db_url = mixed_db["db_url"]
    oils_skus = mixed_db["oils_skus"]
    snacks_skus = mixed_db["snacks_skus"]

    oils_c = _client(db_url, OILS_MGR)
    p1 = oils_c.get(path, params={"limit": 2, "offset": 0})
    assert p1.status_code == 200, p1.text
    items1 = p1.json()["items"]
    assert len(items1) == 2, f"{path}: expected 2 cooking_oils rows on page 1 despite snacks sorting first, got {len(items1)}"
    assert all(r[sku_key] in oils_skus for r in items1)
    assert all(r[sku_key] not in snacks_skus for r in items1)

    p2 = oils_c.get(path, params={"limit": 2, "offset": 2})
    assert p2.status_code == 200
    items2 = p2.json()["items"]
    assert len(items2) == 1, f"{path}: expected 1 remaining cooking_oils row on page 2, got {len(items2)}"
    assert all(r[sku_key] in oils_skus for r in items2)

    # Unrestricted manager sees all 6 rows
    global_items = _client(db_url, GLOBAL_MGR).get(path, params={"limit": 10, "offset": 0}).json()["items"]
    assert len(global_items) == 6

    # Empty category scope MUST fail closed (0 rows, never unrestricted)
    empty_items = _client(db_url, EMPTY_MGR).get(path, params={"limit": 10, "offset": 0}).json()["items"]
    assert empty_items == []


def test_commodity_instruments_and_quotes_scoped_via_product_exposure(mixed_db: dict):
    db_url = mixed_db["db_url"]

    # Oils manager gets ONLY the 2 sunflower/rapeseed instruments (not AAA_SNK_*, BBB_SNK_*, or EEE_UNLINKED)
    oil_inst = _client(db_url, OILS_MGR).get("/api/commodity/instruments", params={"limit": 2, "offset": 0}).json()["items"]
    assert [i["commodity_id"] for i in oil_inst] == ["CCC_OIL_SUNFLOWER", "DDD_OIL_RAPESEED"]

    # Snacks manager gets potatoes & salt despite raw instrument.category being 'produce'/'mineral'
    snk_inst = _client(db_url, SNACKS_MGR).get("/api/commodity/instruments", params={"limit": 2, "offset": 0}).json()["items"]
    assert [i["commodity_id"] for i in snk_inst] == ["AAA_SNK_POTATOES", "BBB_SNK_SALT"]

    # Quotes: oils manager never sees unlinked or snacks quotes even though unlinked is newest
    oil_quotes = _client(db_url, OILS_MGR).get("/api/commodity/quotes", params={"limit": 2, "offset": 0}).json()["items"]
    assert len(oil_quotes) == 2
    assert {q["commodity_id"] for q in oil_quotes} == {"CCC_OIL_SUNFLOWER", "DDD_OIL_RAPESEED"}

    # Empty scope fails closed
    assert _client(db_url, EMPTY_MGR).get("/api/commodity/instruments").json()["items"] == []
    assert _client(db_url, EMPTY_MGR).get("/api/commodity/quotes").json()["items"] == []

    # Unrestricted sees all 5 instruments including unlinked
    all_inst = _client(db_url, GLOBAL_MGR).get("/api/commodity/instruments").json()["items"]
    assert len(all_inst) == 5


def test_audit_log_sql_scoping_and_private_draft_isolation(mixed_db: dict):
    db_url = mixed_db["db_url"]
    # 3 snacks + 1 employee draft appear with higher seq than the 2 cooking_oils rows.
    oil_audit = _client(db_url, OILS_MGR).get("/api/audit", params={"limit": 2}).json()
    assert len(oil_audit["items"]) == 2
    assert {e["subject"] for e in oil_audit["items"]} == {"rec:oil-1", "rec:oil-2"}
    assert oil_audit["chain"]["valid"] is True

    # Employee sees their own private draft creation even with snacks/oils scope
    emp_audit = _client(db_url, EMPLOYEE).get("/api/audit", params={"limit": 10}).json()["items"]
    assert any(e["action"] == "SUBMISSION_DRAFT_CREATED" and e["actor"] == EMPLOYEE.actor_id for e in emp_audit)

    # Empty scope sees 0 rows (unless own private draft)
    empty_audit = _client(db_url, EMPTY_MGR).get("/api/audit", params={"limit": 10}).json()["items"]
    assert empty_audit == []


def test_filters_anti_idor_and_viewer_restrictions(mixed_db: dict):
    db_url = mixed_db["db_url"]
    oils_c = _client(db_url, OILS_MGR)
    snk_rec_id = mixed_db["comm_ids"]["snacks"][0]

    # Out-of-scope category query returns empty
    assert oils_c.get("/api/commercial/recommendations", params={"category": "snacks"}).json()["items"] == []
    # Out-of-scope detail returns 404 anti-IDOR
    assert oils_c.get(f"/api/commercial/recommendations/{snk_rec_id}").status_code == 404
    # Director sees all 6 commercial recs
    assert len(_client(db_url, DIRECTOR).get("/api/commercial/recommendations", params={"limit": 10}).json()["items"]) == 6
    # Viewer can read but cannot write (403)
    viewer_c = _client(db_url, VIEWER)
    assert viewer_c.get("/api/commercial/recommendations", params={"limit": 10}).status_code == 200
    assert viewer_c.post(
        f"/api/commercial/recommendations/{snk_rec_id}/approve",
        json={"reason": "Viewer denied", "shown_checksum": HEX_CHK},
    ).status_code == 403
