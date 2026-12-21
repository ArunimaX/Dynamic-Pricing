"""The Competitive agent as a LangGraph graph.

    START → gather → compute ─(nothing found)→ END
                        └→ explain → validate → emit → END

LangGraph in one paragraph: a graph has a shared STATE (a dict described by a TypedDict).
Each NODE is a plain function that receives the current state and returns a dict of the
keys it wants to update. EDGES say which node runs next; a CONDITIONAL edge picks the next
node by calling a small routing function. `compile()` turns the description into a
runnable app; `invoke(initial_state)` runs it and returns the final state.
"""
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
from policy import load_policy

AGENT = "competitive"


class AgentState(TypedDict, total=False):
    # inputs
    as_of: date
    cycle_id: UUID
    db_url: str | None
    policy: dict[str, Any]
    # filled by nodes
    gathered: dict[str, Any]
    candidates: list[dict[str, Any]]
    llm_logs: list[dict[str, Any]]
    recommendations: list[Recommendation]
    errors: list[str]
    emitted: list[str]
    skipped_duplicates: int
    expired_count: int
    llm_status: str


def _engine(state: AgentState) -> Engine:
    return get_engine(state.get("db_url"))


# ---------------------------------------------------------------- nodes
def gather_node(state: AgentState) -> dict[str, Any]:
    p = load_policy("competitive")
    with _engine(state).begin() as conn:
        now = clock.business_now(conn)
        expired = clock.expire_stale(conn, now, actor=f"agent:{AGENT}") if now is not None else []
        g = data.gather(conn, state["as_of"], p["lookback_days"], p["sales_window_days"])
    if not g["products"]:
        return {"gathered": g, "expired_count": len(expired),
                "errors": [f"no price data for {state['as_of']}"]}
    return {"gathered": g, "expired_count": len(expired)}


def compute_node(state: AgentState) -> dict[str, Any]:
    """Pure maths via engines/: gaps → persistence → options → guardrails → choice."""
    p = state.get("policy") or load_policy("competitive")
    g = state["gathered"]
    threshold = Decimal(str(p["gap_threshold_pct"]))
    policy_halo = Decimal(str(p["kvi_halo_margin_per_extra_unit_gbp"]))
    erosion = Decimal(str(p["hold_weekly_erosion_pct"]))
    candidates = []
    for prod in g["products"]:
        best = None
        for (sku, comp_id), rows in g["competitor_series"].items():
            if sku != prod["sku"]:
                continue
            gaps = [eng.price_gap_pct(prod["our_price"], prod["pack_size"], r["price"], r["pack_size"])
                    for r in rows]
            days = eng.persistent_days(gaps, threshold)
            if days < p["persistence_min_days"]:
                continue
            if best is None or gaps[-1] > best["gap_pct"]:          # keep the biggest current gap
                best = {"competitor_id": comp_id, "gap_pct": gaps[-1], "gaps": gaps, "latest": rows[-1],
                        "persist_days": days}
        if best is None:
            continue
        prior = p["elasticity_prior"][prod["category"]]
        mult = p["kvi_elasticity_multiplier"] if prod["is_kvi"] else 1.0   # KVIs: shoppers compare harder
        common = dict(
            our_price=prod["our_price"], our_pack=prod["pack_size"], cost=prod["cost"],
            competitor_price=best["latest"]["price"], competitor_pack=best["latest"]["pack_size"],
            baseline_units_per_day=g["units_per_day"].get(prod["sku"], 0.0),
            elasticity_mean=prior["mean"] * mult, elasticity_sd=prior["sd"] * mult,
            horizon_days=p["horizon_days"], beat_pct=Decimal(str(p["beat_pct"])),
            draws=p["monte_carlo"]["draws"], seed=p["monte_carlo"]["seed"],
            hold_weekly_erosion_pct=erosion,
        )
        options = eng.response_options(
            **common,
            halo_margin_per_extra_unit=policy_halo if prod["is_kvi"] else Decimal("0"))
        chosen, checks = eng.choose_option(
            options, prod["our_price"], margin_floor_pct=Decimal(str(p["margin_floor_pct"])),
            max_price_step_pct=Decimal(str(p["max_price_step_pct"])))
        if prod["is_kvi"] and policy_halo != 0:
            no_halo_opts = eng.response_options(**common, halo_margin_per_extra_unit=Decimal("0"))
            no_halo_chosen, _ = eng.choose_option(
                no_halo_opts, prod["our_price"],
                margin_floor_pct=Decimal(str(p["margin_floor_pct"])),
                max_price_step_pct=Decimal(str(p["max_price_step_pct"])))
            depends_on_halo = no_halo_chosen.name != chosen.name
        else:
            depends_on_halo = False
        unvalidated = ["kvi_halo_margin_per_extra_unit_gbp"] if depends_on_halo else []
        candidates.append({
            "sku": prod["sku"], "name": prod["name"], "category": prod["category"], "is_kvi": prod["is_kvi"],
            "unit": prod["unit"],
            "our_price": prod["our_price"], "our_pack": prod["pack_size"], "cost": prod["cost"],
            "competitor_id": best["competitor_id"], "their_price": best["latest"]["price"],
            "their_pack": best["latest"]["pack_size"], "gap_pct": best["gap_pct"], "gaps": best["gaps"],
            "persist_days": best["persist_days"], "options": options, "chosen": chosen, "checks": checks,
            "confidence": eng.confidence(best["persist_days"], best["gap_pct"]),
            "hold_weekly_erosion_pct": erosion,
            "depends_on_unvalidated_assumption": depends_on_halo,
            "unvalidated_assumptions": unvalidated,
        })
    return {"candidates": candidates}


def route_after_compute(state: AgentState) -> str:
    return "explain" if state.get("candidates") else END


def explain_node(state: AgentState, config: RunnableConfig) -> dict[str, Any]:
    """LLM at the edge (DP-3). The chat model arrives via LangGraph's `config`
    (configurable["llm"]), so tests can inject a fake model. "auto" = use Ollama if up."""
    horizon = load_policy("competitive")["horizon_days"]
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
        text, source, log = llm_edge.explain(facts, model, model_name, calls_left)
        if log is not None and log["status"] != "SKIPPED_BUDGET":
            calls_left -= 1
        if log is not None:
            logs.append(log)
        c["narrative"] = text
        c["narrative_source"] = NarrativeSource(source)
    return {"candidates": state["candidates"], "llm_logs": logs, "llm_status": reason}


def validate_node(state: AgentState) -> dict[str, Any]:
    """Build typed Recommendation objects (DP-2). Anything invalid is dropped + logged."""
    p = load_policy("competitive")
    g = state["gathered"]
    as_of_ts = datetime.combine(state["as_of"], time(23, 59), tzinfo=UTC)
    recs, errors = [], list(state.get("errors", []))
    for c in state["candidates"]:
        try:
            impacts = [
                ImpactValue(option_name=o.name, metric=metric, kind=ImpactKind.ESTIMATE,
                            p10=vals[0], p50=vals[1], p90=vals[2], unit=unit,
                            method=f"monte_carlo_elasticity(draws={p['monte_carlo']['draws']})",
                            model_version=eng.MODEL_VERSION, as_of=as_of_ts)
                for o in c["options"]
                for metric, vals, unit in (("units", o.units, "units"), ("revenue", o.revenue, "GBP"),
                                           ("gross_margin", o.gross_margin, "GBP"))
            ]
            checks = [ConstraintCheck(rule_id=f"{name}:{r.rule_id}", passed=r.passed, detail=r.detail)
                      for name, rs in c["checks"].items() for r in rs]
            recs.append(Recommendation(
                id=uuid4(), cycle_id=state["cycle_id"], agent=AGENT,
                action_type=ActionType.COMPETITIVE_RESPONSE,
                scope_key=f"sku={c['sku']}|competitor={c['competitor_id']}",
                scope={"sku": c["sku"], "name": c["name"], "category": c["category"],
                       "competitor_id": c["competitor_id"], "is_kvi": c["is_kvi"]},
                proposal={
                    "recommended_option": c["chosen"].name,
                    "current_price": str(c["our_price"]), "new_price": str(c["chosen"].new_price),
                    "competitor_price": str(c["their_price"]), "competitor_pack": str(c["their_pack"]),
                    "our_pack": str(c["our_pack"]), "unit_cost": str(c["cost"]),
                    "gap_pct": str(c["gap_pct"]), "persistent_days": c["persist_days"],
                    "horizon_days": p["horizon_days"],
                    "gap_history_pct": [str(x) for x in c["gaps"]],
                    "depends_on_unvalidated_assumption": c["depends_on_unvalidated_assumption"],
                    "unvalidated_assumptions": c["unvalidated_assumptions"],
                    "options": [{"name": o.name, "new_price": str(o.new_price), "margin_pct": str(o.margin_pct),
                                 "passes_guardrails": all(r.passed for r in c["checks"][o.name])}
                                for o in c["options"]],
                },
                expected_impact=impacts,
                evidence=[
                    Evidence(kind="table_snapshot",
                             ref=f"facts.competitor_price?competitor={c['competitor_id']}&sku={c['sku']}"
                                 f"&from={g['window']['from']}&to={g['window']['to']}",
                             note=f"{len(c['gaps'])} daily prices; gap >= {p['gap_threshold_pct']}% "
                                  f"for {c['persist_days']} days"),
                    Evidence(kind="table_snapshot", ref=f"facts.our_price?sku={c['sku']}&date={state['as_of']}"),
                    Evidence(kind="table_snapshot",
                             ref=f"facts.sales_daily?sku={c['sku']}&from={g['sales_window']['from']}"
                                 f"&to={g['sales_window']['to']}", note="baseline units/day"),
                    Evidence(kind="tool_output", ref=f"{eng.MODEL_VERSION}.response_options",
                             note=f"seed={p['monte_carlo']['seed']}"),
                ],
                constraints_checked=checks,
                confidence=c["confidence"],
                narrative=c["narrative"], narrative_source=c["narrative_source"],
                model_versions=[eng.MODEL_VERSION, p["version"]],
                data_snapshot_id=f"{g['world_version']}@{state['as_of']}",
                as_of_date=state["as_of"],
                expires_at=as_of_ts + timedelta(days=p["recommendation_ttl_days"]),
            ))
        except Exception as exc:  # a bad item must not sink the whole cycle
            errors.append(f"{c.get('sku')}: {exc}")
    return {"recommendations": recs, "errors": errors}


def emit_node(state: AgentState) -> dict[str, Any]:
    """Write recommendations + impacts + audit rows + LLM logs in ONE transaction."""
    emitted, skipped = store.save(_engine(state), state.get("recommendations", []),
                                  state.get("llm_logs", []), actor=f"agent:{AGENT}")
    return {"emitted": emitted, "skipped_duplicates": skipped}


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
    g.add_conditional_edges("compute", route_after_compute, {"explain": "explain", END: END})
    g.add_edge("explain", "validate")
    g.add_edge("validate", "emit")
    g.add_edge("emit", END)
    return g.compile()


def run(as_of: date, db_url: str | None = None, llm: Any = "auto") -> AgentState:
    """Run one cycle. llm="auto" uses Ollama when reachable; None forces the template;
    or pass any LangChain chat model."""
    app = build_graph()
    return app.invoke({"as_of": as_of, "cycle_id": uuid4(), "db_url": db_url, "errors": []},
                      config={"configurable": {"llm": llm}})
