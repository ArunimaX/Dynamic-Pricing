"""CLI:  python -m agents.competitive [--as-of YYYY-MM-DD] [--show-graph]"""
import argparse
from datetime import date

from agents.competitive.data import latest_date
from agents.competitive.graph import build_graph, run
from infra.db import get_engine
from infra.settings import get_settings


def main() -> None:
    ap = argparse.ArgumentParser(description="Run the Competitive Intelligence Agent once.")
    ap.add_argument("--as-of", type=date.fromisoformat, help="simulated date (default: latest data)")
    ap.add_argument("--show-graph", action="store_true", help="print the graph as a Mermaid diagram")
    args = ap.parse_args()

    if args.show_graph:
        print(build_graph().get_graph().draw_mermaid())
        return

    url = get_settings().database_url
    as_of = args.as_of
    if as_of is None:
        with get_engine(url).connect() as conn:
            as_of = latest_date(conn)
        if as_of is None:
            raise SystemExit("No data loaded. Run: python -m mockworld.load")

    final = run(as_of, db_url=url)
    recs = final.get("recommendations", [])
    print(f"as_of={as_of}  candidates={len(final.get('candidates', []))}  "
          f"emitted={len(final.get('emitted', []))}  duplicates_skipped={final.get('skipped_duplicates', 0)}  "
          f"conflicts={len(final.get('revision_conflicts', []))}  "
          f"invalidated={len(final.get('invalidated', []))}  "
          f"blocked={len(final.get('blocked', []))}  "
          f"quarantined={len(final.get('quarantined', []))}  "
          f"expired={final.get('expired_count', 0)}")
    print(f"llm: {final.get('llm_status', 'not called (no candidates)')}")
    for r in recs:
        print(f"  [{r.narrative_source.value:8s}] {r.scope_key:32s} -> {r.proposal['recommended_option']:5s} "
              f"GBP {r.proposal['current_price']} -> {r.proposal['new_price']}  gap {r.proposal['gap_pct']}%  "
              f"conf {r.confidence}")
    for e in final.get("errors", []):
        print(f"  ERROR {e}")


if __name__ == "__main__":
    main()
