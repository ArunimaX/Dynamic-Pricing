"""The LangGraph agent end to end against the test database."""
from datetime import date

import pytest
from sqlalchemy import text

from agents.competitive.graph import run
from infra import audit
from infra.db import get_engine

pytestmark = pytest.mark.integration
AS_OF = date(2026, 11, 29)


@pytest.fixture(scope="module")
def first_run(seeded_db):
    with get_engine(seeded_db).begin() as conn:
        conn.execute(text("TRUNCATE recs.recommendation CASCADE"))
    return run(AS_OF, db_url=seeded_db)


def test_agent_emits_typed_recommendations(first_run):
    assert first_run["emitted"], "expected at least one recommendation"
    assert not first_run["errors"]
    assert len(first_run["emitted"]) == len(first_run["recommendations"])


def test_injected_undercuts_are_detected(first_run):
    scopes = {r.scope["sku"] for r in first_run["recommendations"]}
    assert {"OIL-001", "SNK-004"} <= scopes            # planted -8% / -10% discounter shocks


def test_short_promo_not_flagged_as_persistent(first_run):
    flagged = {(r.scope["sku"], r.scope["competitor_id"]) for r in first_run["recommendations"]}
    assert ("OIL-004", "DISC") not in flagged          # 2-day promo, long over


def test_unit_price_normalisation_used(first_run):
    oil2 = next(r for r in first_run["recommendations"] if r.scope["sku"] == "OIL-002")
    assert oil2.proposal["competitor_pack"] == "1.800" and oil2.proposal["gap_pct"] == "10.08"


def test_everything_stored_is_an_estimate_with_evidence(seeded_db, first_run):
    with get_engine(seeded_db).connect() as conn:
        kinds = conn.execute(text("SELECT DISTINCT kind FROM recs.impact")).scalars().all()
        no_evidence = conn.execute(text(
            "SELECT count(*) FROM recs.recommendation WHERE jsonb_array_length(evidence) = 0")).scalar()
    assert kinds == ["ESTIMATE"]
    assert no_evidence == 0


def test_rerun_is_idempotent(seeded_db, first_run):
    again = run(AS_OF, db_url=seeded_db)
    assert again["emitted"] == []
    assert again["skipped_duplicates"] == len(first_run["emitted"])


def test_audit_chain_valid_after_agent(seeded_db, first_run):
    with get_engine(seeded_db).connect() as conn:
        result = audit.verify_chain(conn)
    assert result["valid"] and result["rows"] >= len(first_run["emitted"])


def test_no_data_date_returns_error_not_crash(seeded_db):
    final = run(date(2020, 1, 1), db_url=seeded_db)
    assert final["errors"] and not final.get("emitted")


def test_llm_narratives_logged_and_grounded(seeded_db):
    from langchain_core.language_models.fake_chat_models import FakeListChatModel

    with get_engine(seeded_db).begin() as conn:
        conn.execute(text("TRUNCATE recs.recommendation CASCADE; TRUNCATE llm.call_log"))
    fake = FakeListChatModel(responses=["The discounter is cheaper on this item; see the estimated options."])
    final = run(AS_OF, db_url=seeded_db, llm=fake)
    recs = final["recommendations"]
    n_llm = sum(r.narrative_source.value == "llm" for r in recs)
    assert n_llm == min(len(recs), 8)  # LLM_MAX_CALLS_PER_RUN budget; the rest use the template
    with get_engine(seeded_db).connect() as conn:
        by_status = dict(conn.execute(text("SELECT status, count(*) FROM llm.call_log GROUP BY status")).all())
    assert by_status.get("OK") == n_llm
    assert by_status.get("SKIPPED_BUDGET", 0) == len(recs) - n_llm


def test_agent_works_with_llm_forced_off(seeded_db):
    with get_engine(seeded_db).begin() as conn:
        conn.execute(text("TRUNCATE recs.recommendation CASCADE"))
    final = run(AS_OF, db_url=seeded_db, llm=None)
    assert final["emitted"] and {r.narrative_source.value for r in final["recommendations"]} == {"template"}


def test_baseline_split_versions_and_halo_dependence_flag(first_run):
    recs = first_run["recommendations"]
    assert len(recs) == 10
    by_opt = {}
    for r in recs:
        opt = r.proposal["recommended_option"]
        by_opt[opt] = by_opt.get(opt, 0) + 1
        assert "engines.competitive@1.1.0" in r.model_versions
        assert "policy.competitive@1.1.0" in r.model_versions
    assert by_opt == {"HOLD": 8, "MATCH": 2}
    flagged = {r.scope["sku"] for r in recs if r.proposal["depends_on_unvalidated_assumption"]}
    assert flagged == {"SNK-004", "SNK-006"}
