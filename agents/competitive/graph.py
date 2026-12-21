"""The Competitive agent as a LangGraph graph.

    START → gather → compute ─(candidates)→ explain → validate → emit → END
                        ├────(blocked/quarantined/has_data)────→ emit → END
                        └────(nothing found)───────────────────→ END

Policy snapshot is validated and frozen ONCE per cycle and passed through gather, compute,
explain, validate, and emit so mid-cycle file changes cannot alter output.
"""
from collections import Counter
from datetime import UTC, date, datetime, time, timedelta
from decimal import Decimal
from typing import Any, TypedDict
from uuid import UUID, uuid4

from langchain_core.runnables import RunnableConfig
from langgraph.graph import END, START, StateGraph
from sqlalchemy import Engine

from agents.competitive import data, llm as llm_edge, narrator, store
from contracts import (
    ActionType, ConstraintCheck, Evidence, ImpactKind, ImpactValue, NarrativeSource, Recommendation,
)
from engines import competitive as eng
from infra import clock
from infra.db import get_engine
from infra.settings import get_settings
from policy import PolicySnapshot, load_policy_snapshot, snapshot_from_dict

AGENT = "competitive"


class AgentState(TypedDict, total=False):
    # inputs
    as_of: date
    cycle_id: UUID
    db_url: str | None
    policy: dict[str, Any]
    policy_snapshot: PolicySnapshot
    # filled by nodes
    gathered: dict[str, Any]
    candidates: list[dict[str, Any]]
    blocked: list[dict[str, Any]]
    quarantined: list[dict[str, Any]]
    quarantine_counts: dict[str, int]
    llm_logs: list[dict[str, Any]]
    recommendations: list[Recommendation]
    errors: list[str]
    emitted: list[str]
    skipped_duplicates: int
    revision_conflicts: list[dict[str, Any]]
    invalidated: list[dict[str, Any]]
    blocked_logged: int
    expired_count: int
    llm_status: str


def _engine(state: AgentState) -> Engine:
    return get_engine(state.get("db_url"))


def _resolve_snapshot(state: AgentState) -> PolicySnapshot:
    snap = state.get("policy_snapshot")
    if snap is not None:
        return snap
    if state.get("policy") is not None:
        return snapshot_from_dict("competitive", state["policy"])
    return load_policy_snapshot("competitive")


def _policy_assumptions(p: dict[str, Any]) -> dict[str, Any]:
    return {
        "kvi_halo_margin_per_extra_unit_gbp": str(p["kvi_halo_margin_per_extra_unit_gbp"]),
        "kvi_elasticity_multiplier": str(p["kvi_elasticity_multiplier"]),
        "hold_weekly_erosion_pct": str(p["hold_weekly_erosion_pct"]),
    }


# ---------------------------------------------------------------- nodes
def gather_node(state: AgentState) -> dict[str, Any]:
    snap = _resolve_snapshot(state)
    p = snap.as_mutable_dict()
    with _engine(state).begin() as conn:
        now = clock.business_now(conn)
        expired = clock.expire_stale(conn, now, actor=f"agent:{AGENT}") if now is not None else []
        g = data.gather(conn, state["as_of"], p["lookback_days"], p["sales_window_days"])
    has_any_our_price = any(prod.get("our_price") is not None for prod in g["products"])
    if not g["products"] or not has_any_our_price:
        return {
            "policy_snapshot": snap, "policy": p, "gathered": g, "expired_count": len(expired),
            "errors": [f"no price data for {state['as_of']}"],
        }
    return {"policy_snapshot": snap, "policy": p, "gathered": g, "expired_count": len(expired)}


def compute_node(state: AgentState) -> dict[str, Any]:
    """Pure maths via engines/: dated alignment → persistence → options → exact guardrails → choice."""
    snap = _resolve_snapshot(state)
    p = snap.as_mutable_dict()
    g = state["gathered"]
    as_of: date = state.get("as_of") or date.fromisoformat(g["window"]["to"])
    lookback_days = int(p["lookback_days"])
    threshold = Decimal(str(p["gap_threshold_pct"]))
    policy_halo = Decimal(str(p["kvi_halo_margin_per_extra_unit_gbp"]))
    erosion = Decimal(str(p["hold_weekly_erosion_pct"]))
    has_sales_cov = "sales_coverage" in g
    has_our_series = "our_price_series" in g
    assumptions = _policy_assumptions(p)

    candidates: list[dict[str, Any]] = []
    blocked: list[dict[str, Any]] = []
    quarantined: list[dict[str, Any]] = []

    for prod in sorted(g["products"], key=lambda x: x["sku"]):
        sku = prod["sku"]
        if prod.get("our_price") is None:
            quarantined.append({
                "sku": sku, "competitor_id": None, "reason": "MISSING_OWN_PRICE",
                "detail": f"missing our_price on {as_of.isoformat()}",
            })
            continue
        if has_sales_cov:
            cov = g["sales_coverage"].get(sku)
            expected_rows = g.get("expected_sales_rows", 0)
            if cov is None or not cov.get("complete", False):
                quarantined.append({
                    "sku": sku, "competitor_id": None, "reason": "INCOMPLETE_SALES_HISTORY",
                    "detail": (
                        f"sales coverage {cov['row_count'] if cov else 0}/{expected_rows} rows"
                        f" (days={cov['distinct_days'] if cov else 0}, stores={cov['distinct_stores'] if cov else 0})"
                    ),
                })
                continue

        own_rows = (
            g["our_price_series"].get(sku, [])
            if has_our_series
            else [{"price_date": date.fromisoformat(g["window"]["from"]) + timedelta(days=i),
                   "price": prod["our_price"], "pack_size": prod["pack_size"], "unit": prod["unit"]}
                  for i in range(lookback_days)]
        )
        comp_items = sorted(
            ((cid, rows) for (s, cid), rows in g["competitor_series"].items() if s == sku),
            key=lambda kv: kv[0],
        )

        best: dict[str, Any] | None = None
        for comp_id, rows in comp_items:
            try:
                alignment = eng.align_dated_observations(
                    own_rows=own_rows,
                    comp_rows=rows,
                    as_of=as_of,
                    lookback_days=lookback_days,
                    threshold_pct=threshold,
                    our_unit=prod["unit"],
                    our_pack=prod["pack_size"],
                )
            except ValueError as exc:
                quarantined.append({
                    "sku": sku, "competitor_id": comp_id, "reason": "CONFLICTING_DUPLICATE_KEY",
                    "detail": str(exc),
                })
                continue
            if alignment.quarantine_reason is not None:
                quarantined.append({
                    "sku": sku, "competitor_id": comp_id, "reason": alignment.quarantine_reason,
                    "detail": alignment.quarantine_detail or "",
                })
                continue
            if alignment.trailing_run < p["persistence_min_days"]:
                continue
            cand = {
                "competitor_id": comp_id,
                "gap_pct": alignment.current_gap_pct,
                "gap_exact_num": alignment.current_gap_exact_num,
                "gap_exact_den": alignment.current_gap_exact_den,
                "competitor_discount_pct": alignment.current_competitor_discount_pct,
                "observations": alignment.observations,
                "gaps": [o.gap_pct for o in alignment.observations],
                "latest": alignment.latest_comp,
                "persist_days": alignment.trailing_run,
                "days_at_or_above_threshold": alignment.days_at_or_above_threshold,
            }
            if best is None or eng.compare_competitor_candidates(cand, best):
                best = cand

        if best is None:
            continue

        prior = p["elasticity_prior"][prod["category"]]
        mult = p["kvi_elasticity_multiplier"] if prod["is_kvi"] else 1.0
        common = dict(
            our_price=prod["our_price"], our_pack=prod["pack_size"], cost=prod["cost"],
            competitor_price=best["latest"]["price"], competitor_pack=best["latest"]["pack_size"],
            baseline_units_per_day=g["units_per_day"].get(sku, 0.0),
            elasticity_mean=prior["mean"] * mult, elasticity_sd=prior["sd"] * mult,
            horizon_days=p["horizon_days"], beat_pct=Decimal(str(p["beat_pct"])),
            draws=p["monte_carlo"]["draws"], seed=p["monte_carlo"]["seed"],
            hold_weekly_erosion_pct=erosion,
        )
        applied_halo = policy_halo if prod["is_kvi"] else Decimal("0")
        options = eng.response_options(**common, halo_margin_per_extra_unit=applied_halo)
        selection = eng.choose_option_result(
            options, prod["our_price"],
            margin_floor_pct=Decimal(str(p["margin_floor_pct"])),
            max_price_step_pct=Decimal(str(p["max_price_step_pct"])),
            cost=prod["cost"],
        )

        # Compute deterministic SKU-scoped evidence fingerprint
        comp_for_sku = g.get("competitor_by_sku", {}).get(sku) or {
            cid: rows for (s, cid), rows in g["competitor_series"].items() if s == sku
        }
        rec_ev_fp = data.compute_recommendation_evidence_fingerprint(
            product=prod,
            our_price_series=own_rows,
            competitor_series=comp_for_sku,
            sales_rows=g.get("sales_rows_by_sku", {}).get(sku, []),
            sales_coverage=g.get("sales_coverage", {}).get(sku),
            store_count=int(g.get("store_count", 0)),
            window=g["window"],
            sales_window=g["sales_window"],
            policy_sha256=snap.sha256,
            engine_version=eng.MODEL_VERSION,
            seed=p["monte_carlo"]["seed"],
            assumptions=assumptions,
        )

        if not selection.has_feasible_option:
            blocked.append({
                "sku": sku,
                "name": prod["name"],
                "competitor_id": best["competitor_id"],
                "scope_key": f"sku={sku}|competitor={best['competitor_id']}",
                "as_of_date": as_of.isoformat(),
                "reason": selection.blocked_reason,
                "fallback_option": selection.chosen.name,
                "checks": [
                    {"rule_id": f"{name}:{r.rule_id}", "passed": r.passed, "detail": r.detail}
                    for name, rs in selection.checks.items() for r in rs
                ],
                "policy_version": snap.version,
                "policy_sha256": snap.sha256,
                "cycle_data_fingerprint": g.get("cycle_data_fingerprint", g.get("data_fingerprint", "")),
                "recommendation_evidence_fingerprint": rec_ev_fp,
                "data_fingerprint": rec_ev_fp,
            })
            continue

        if prod["is_kvi"] and policy_halo != 0:
            no_halo_opts = eng.response_options(**common, halo_margin_per_extra_unit=Decimal("0"))
            no_halo_sel = eng.choose_option_result(
                no_halo_opts, prod["our_price"],
                margin_floor_pct=Decimal(str(p["margin_floor_pct"])),
                max_price_step_pct=Decimal(str(p["max_price_step_pct"])),
                cost=prod["cost"],
            )
            no_halo_chosen = no_halo_sel.chosen
            depends_on_halo = no_halo_chosen.name != selection.chosen.name
        else:
            no_halo_chosen = selection.chosen
            depends_on_halo = False

        unvalidated = ["kvi_halo_margin_per_extra_unit_gbp"] if depends_on_halo else []
        chosen = selection.chosen
        halo_sensitivity = {
            "zero_halo_option": no_halo_chosen.name,
            "selected_option": chosen.name,
            "depends_on_halo": depends_on_halo,
            "halo_margin_per_extra_unit_gbp": str(applied_halo),
            "selected_sku_gross_profit_p50": str(chosen.sku_gross_margin[1] if chosen.sku_gross_margin else chosen.gross_margin[1]),
            "selected_basket_halo_contribution_p50": str(chosen.halo_contribution[1] if chosen.halo_contribution else Decimal("0.00")),
            "selected_total_gross_margin_p50": str(chosen.gross_margin[1]),
            "zero_halo_selected_gross_margin_p50": str(no_halo_chosen.gross_margin[1]),
            "selected_without_halo_gross_margin_p50": str(chosen.sku_gross_margin[1] if chosen.sku_gross_margin else chosen.gross_margin[1]),
        }

        candidates.append({
            "sku": sku, "name": prod["name"], "category": prod["category"], "is_kvi": prod["is_kvi"],
            "unit": prod["unit"],
            "our_price": prod["our_price"], "our_pack": prod["pack_size"], "cost": prod["cost"],
            "competitor_id": best["competitor_id"], "their_price": best["latest"]["price"],
            "their_pack": best["latest"]["pack_size"], "gap_pct": best["gap_pct"],
            "gap_direction": eng.GAP_DIRECTION,
            "gap_threshold_pct": threshold,
            "competitor_discount_pct": best["competitor_discount_pct"],
            "gaps": best["gaps"],
            "observations": best["observations"],
            "persist_days": best["persist_days"],
            "days_at_or_above_threshold": best["days_at_or_above_threshold"],
            "options": options, "chosen": chosen, "checks": selection.checks,
            "feasible_options": list(selection.feasible_options),
            "has_feasible_option": True,
            "confidence": eng.confidence(best["persist_days"], best["gap_pct"]),
            "hold_weekly_erosion_pct": erosion,
            "depends_on_unvalidated_assumption": depends_on_halo,
            "unvalidated_assumptions": unvalidated,
            "halo_sensitivity": halo_sensitivity,
            "recommendation_evidence_fingerprint": rec_ev_fp,
            "cycle_data_fingerprint": g.get("cycle_data_fingerprint", g.get("data_fingerprint", "")),
        })

    candidates.sort(key=lambda c: (c["sku"], c["competitor_id"]))
    q_counts = dict(sorted(Counter(q["reason"] for q in quarantined).items()))
    return {
        "policy_snapshot": snap,
        "policy": p,
        "candidates": candidates,
        "blocked": blocked,
        "quarantined": quarantined,
        "quarantine_counts": q_counts,
    }


def route_after_compute(state: AgentState) -> str:
    if state.get("candidates"):
        return "explain"
    # Still route to emit when data was gathered (even with 0 candidates) so stale pending recs
    # whose evidence no longer qualifies get invalidated durably.
    g = state.get("gathered") or {}
    if state.get("blocked") or state.get("quarantined") or any(p.get("our_price") is not None for p in g.get("products", [])):
        return "emit"
    return END


def explain_node(state: AgentState, config: RunnableConfig) -> dict[str, Any]:
    """LLM at the edge (DP-3). Uses the frozen cycle policy snapshot."""
    snap = _resolve_snapshot(state)
    horizon = snap.data["horizon_days"]
    chosen = (config.get("configurable") or {}).get("llm", "auto")
    if chosen == "auto":
        model, reason = llm_edge.make_llm()
        model_name = get_settings().ollama_model
    else:
        model, reason, model_name = chosen, "injected", getattr(chosen, "model", type(chosen).__name__)
    calls_left = get_settings().llm_max_calls_per_run
    logs = []
    for c in state["candidates"]:
        facts = narrator.facts_for(c, horizon)
        template_text = narrator.template_narrative(facts)
        text, source, log = llm_edge.explain(facts, model, model_name, calls_left)
        if log is not None and log["status"] != "SKIPPED_BUDGET":
            calls_left -= 1
        if log is not None:
            logs.append(log)
        c["template_narrative"] = template_text
        c["narrative"] = text
        c["narrative_source"] = NarrativeSource(source)
    return {"candidates": state["candidates"], "llm_logs": logs, "llm_status": reason}


def validate_node(state: AgentState) -> dict[str, Any]:
    """Build typed Recommendation objects (DP-2). Uses the frozen cycle policy snapshot."""
    snap = _resolve_snapshot(state)
    p = snap.as_mutable_dict()
    g = state["gathered"]
    as_of_ts = datetime.combine(state["as_of"], time(23, 59), tzinfo=UTC)
    cycle_fp = g.get("cycle_data_fingerprint", g.get("data_fingerprint", ""))
    recs, errors = [], list(state.get("errors", []))
    for c in state["candidates"]:
        try:
            rec_ev_fp = c["recommendation_evidence_fingerprint"]
            snapshot_id = (
                f"{g['world_version']}@{state['as_of']}#{rec_ev_fp[:12]}"
                if rec_ev_fp else f"{g['world_version']}@{state['as_of']}"
            )
            impacts = [
                ImpactValue(option_name=o.name, metric=metric, kind=ImpactKind.ESTIMATE,
                            p10=vals[0], p50=vals[1], p90=vals[2], unit=unit,
                            method=f"monte_carlo_elasticity(draws={p['monte_carlo']['draws']},seed={p['monte_carlo']['seed']})",
                            model_version=eng.MODEL_VERSION, as_of=as_of_ts)
                for o in c["options"]
                for metric, vals, unit in (("units", o.units, "units"), ("revenue", o.revenue, "GBP"),
                                           ("gross_margin", o.gross_margin, "GBP"))
            ]
            checks = [ConstraintCheck(rule_id=f"{name}:{r.rule_id}", passed=r.passed, detail=r.detail)
                      for name, rs in c["checks"].items() for r in rs]
            gap_history = [obs.to_dict() for obs in c["observations"]]
            gap_history_pct = [str(x) if x is not None else None for x in c["gaps"]]
            recs.append(Recommendation(
                id=uuid4(), cycle_id=state["cycle_id"], agent=AGENT,
                action_type=ActionType.COMPETITIVE_RESPONSE,
                scope_key=f"sku={c['sku']}|competitor={c['competitor_id']}",
                scope={"sku": c["sku"], "name": c["name"], "category": c["category"],
                       "competitor_id": c["competitor_id"], "is_kvi": c["is_kvi"]},
                proposal={
                    "proposal_schema_version": "1.2.0",
                    "recommended_option": c["chosen"].name,
                    "current_price": str(c["our_price"]), "new_price": str(c["chosen"].new_price),
                    "competitor_price": str(c["their_price"]), "competitor_pack": str(c["their_pack"]),
                    "our_pack": str(c["our_pack"]), "unit_cost": str(c["cost"]),
                    "gap_pct": str(c["gap_pct"]),
                    "gap_direction": c["gap_direction"],
                    "gap_threshold_pct": str(c["gap_threshold_pct"]),
                    "competitor_discount_pct": str(c["competitor_discount_pct"]),
                    "persistent_days": c["persist_days"],
                    "days_at_or_above_threshold": c["days_at_or_above_threshold"],
                    "lookback_days": p["lookback_days"],
                    "sales_window_days": p["sales_window_days"],
                    "horizon_days": p["horizon_days"],
                    "gap_history_pct": gap_history_pct,
                    "gap_history": gap_history,
                    "has_feasible_option": True,
                    "feasible_options": c["feasible_options"],
                    "blocked": False,
                    "depends_on_unvalidated_assumption": c["depends_on_unvalidated_assumption"],
                    "unvalidated_assumptions": c["unvalidated_assumptions"],
                    "halo_sensitivity": c["halo_sensitivity"],
                    "template_narrative": c.get("template_narrative"),
                    "score_label": "gap_strength",
                    "policy_version": snap.version,
                    "policy_sha256": snap.sha256,
                    "engine_version": eng.MODEL_VERSION,
                    "seed": p["monte_carlo"]["seed"],
                    "cycle_data_fingerprint": cycle_fp,
                    "recommendation_evidence_fingerprint": rec_ev_fp,
                    "data_fingerprint": rec_ev_fp,
                    "options": [{
                        "name": o.name,
                        "new_price": str(o.new_price),
                        "margin_pct": str(o.margin_pct),
                        "passes_guardrails": all(r.passed for r in c["checks"][o.name]),
                        "sku_gross_profit_p50": str(o.sku_gross_margin[1]) if o.sku_gross_margin else None,
                        "halo_contribution_p50": str(o.halo_contribution[1]) if o.halo_contribution else None,
                    } for o in c["options"]],
                },
                expected_impact=impacts,
                evidence=[
                    Evidence(kind="table_snapshot",
                             ref=f"facts.competitor_price?competitor={c['competitor_id']}&sku={c['sku']}"
                                 f"&from={g['window']['from']}&to={g['window']['to']}",
                             note=f"{len(c['gaps'])} calendar days; gap >= {p['gap_threshold_pct']}% "
                                  f"for {c['persist_days']} consecutive days"),
                    Evidence(kind="table_snapshot",
                             ref=f"facts.our_price?sku={c['sku']}&from={g['window']['from']}&to={state['as_of']}"),
                    Evidence(kind="table_snapshot",
                             ref=f"facts.sales_daily?sku={c['sku']}&from={g['sales_window']['from']}"
                                 f"&to={g['sales_window']['to']}", note="baseline units/day (full coverage verified)"),
                    Evidence(kind="tool_output", ref=f"{eng.MODEL_VERSION}.response_options",
                             note=f"seed={p['monte_carlo']['seed']}"),
                    Evidence(kind="table_snapshot",
                             ref=f"policy:competitive@{snap.version}#sha256:{snap.sha256[:16]}"),
                ],
                constraints_checked=checks,
                confidence=c["confidence"],
                narrative=c["narrative"], narrative_source=c["narrative_source"],
                model_versions=[eng.MODEL_VERSION, snap.version],
                data_snapshot_id=snapshot_id,
                as_of_date=state["as_of"],
                expires_at=as_of_ts + timedelta(days=p["recommendation_ttl_days"]),
            ))
        except Exception as exc:
            errors.append(f"{c.get('sku')}: {exc}")
    return {"recommendations": recs, "errors": errors}


def emit_node(state: AgentState) -> dict[str, Any]:
    """Write recommendations + impacts + audit rows + conflicts + stale invalidations in ONE transaction."""
    result = store.save(
        _engine(state),
        state.get("recommendations", []),
        state.get("llm_logs", []),
        actor=f"agent:{AGENT}",
        blocked=state.get("blocked", []),
        quarantined=state.get("quarantined", []),
        quarantine_counts=state.get("quarantine_counts", {}),
        cycle_id=state.get("cycle_id"),
        as_of=state.get("as_of"),
        reconcile_stale=True,
    )
    return {
        "emitted": result["emitted"],
        "skipped_duplicates": result["skipped_duplicates"],
        "revision_conflicts": result["revision_conflicts"],
        "invalidated": result["invalidated"],
        "blocked_logged": result["blocked_logged"],
    }


# ---------------------------------------------------------------- wiring
def build_graph():
    g = StateGraph(AgentState)
    g.add_node("gather", gather_node)
    g.add_node("compute", compute_node)
    g.add_node("explain", explain_node)
    g.add_node("validate", validate_node)
    g.add_node("emit", emit_node)
    g.add_edge(START, "gather")
    g.add_edge("gather", "compute")
    g.add_conditional_edges(
        "compute", route_after_compute, {"explain": "explain", "emit": "emit", END: END}
    )
    g.add_edge("explain", "validate")
    g.add_edge("validate", "emit")
    g.add_edge("emit", END)
    return g.compile()


def run(as_of: date, db_url: str | None = None, llm: Any = "auto",
        policy_snapshot: PolicySnapshot | None = None) -> AgentState:
    """Run one cycle with a single frozen policy snapshot."""
    snap = policy_snapshot or load_policy_snapshot("competitive")
    app = build_graph()
    return app.invoke(
        {
            "as_of": as_of,
            "cycle_id": uuid4(),
            "db_url": db_url,
            "policy_snapshot": snap,
            "policy": snap.as_mutable_dict(),
            "errors": [],
        },
        config={"configurable": {"llm": llm}},
    )
