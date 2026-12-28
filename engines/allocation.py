"""Pure multi-location constrained allocation & transfer economics engine (Phase 2D-5 / 2D-6).

Rules:
- Integer case-pack transfer variables `x[i, j, k] >= 0`.
- Total outgoing stock from any donor NEVER exceeds its `transferable_qty` simultaneously across recipients.
- Prevents self-transfers, circular transfers, negative stock, and donor oversubscription.
- Uses exact exhaustive enumeration for small bounded networks (`is_optimal=True`), falling back
  to an explicitly labeled deterministic greedy heuristic (`is_optimal=False`) for larger instances.
- Exact `Decimal` money; never double-counts acquisition cost already inside contribution margin;
  returns `INSUFFICIENT_FINANCIAL_EVIDENCE` when cost or margin evidence is missing.
"""
from decimal import Decimal, ROUND_HALF_UP
import hashlib
import itertools
import json

from contracts.forecasting import FinancialStatus
from contracts.inventory_recommendations import (
    AllocationPlan,
    AllocationPlanLine,
    DonorLocationState,
    InventoryImpactEstimate,
    RecipientDemandState,
)

ALLOCATION_ENGINE_VERSION = "allocation-engine@1.0.0"


def _q2(v: Decimal) -> Decimal:
    return v.quantize(Decimal("0.01"), rounding=ROUND_HALF_UP)


def compute_evidence_fp(payload: dict[str, object]) -> str:
    raw = json.dumps(payload, sort_keys=True, separators=(",", ":"), default=str)
    return hashlib.sha256(raw.encode("utf-8")).hexdigest()


def _line_costs(donor: DonorLocationState, qty: int) -> tuple[Decimal | None, Decimal | None]:
    if donor.transfer_cost_per_unit_low is None or donor.transfer_cost_per_unit_high is None:
        return None, None
    return _q2(donor.transfer_cost_per_unit_low * qty), _q2(donor.transfer_cost_per_unit_high * qty)


def optimize_allocation(
    *,
    sku: str,
    donors: list[DonorLocationState],
    recipients: list[RecipientDemandState],
    case_pack_qty: int = 10,
    max_states: int = 50000,
    allowed_edges: set[tuple[str, str]] | None = None,
) -> AllocationPlan:
    """Allocate integer case-pack transfers across donors and recipients simultaneously."""
    if case_pack_qty < 1:
        raise ValueError("case_pack_qty must be >= 1")
    donor_ids = [d.location_id for d in donors]
    if len(donor_ids) != len(set(donor_ids)):
        raise ValueError("duplicate donor location_id detected")
    rec_ids = [r.location_id for r in recipients]
    if len(rec_ids) != len(set(rec_ids)):
        raise ValueError("duplicate recipient location_id detected")

    rec_needs: dict[str, int] = {r.location_id: r.required_qty for r in recipients if r.required_qty > 0}
    total_need = sum(rec_needs.values())
    if total_need == 0:
        return AllocationPlan(
            sku=sku, solver_method="EXACT_ENUMERATION", is_optimal=True,
            lines=(), total_allocated_qty=0, remaining_shortage_qty=0,
            stock_feasible=True, reason_codes=("NO_SHORTAGE_REQUIREMENT",),
        )

    # Valid edges: no self-transfer, eligible donor with at least 1 complete case pack
    edges: list[tuple[DonorLocationState, RecipientDemandState, int]] = []
    for d in sorted(donors, key=lambda x: x.location_id):
        max_donor = (d.transferable_qty // case_pack_qty) * case_pack_qty
        if max_donor <= 0:
            continue
        for r in sorted(recipients, key=lambda x: x.location_id):
            if d.location_id == r.location_id or r.required_qty <= 0:
                continue
            # Phase 3-R3 (R3-02): enforce explicit directed transfer-lane eligibility when provided
            if allowed_edges is not None and (d.location_id, r.location_id) not in allowed_edges:
                continue
            cap = max_donor
            if d.lane_capacity is not None:
                cap = min(cap, (d.lane_capacity // case_pack_qty) * case_pack_qty)
            if r.destination_capacity is not None:
                cap = min(cap, (r.destination_capacity // case_pack_qty) * case_pack_qty)
            # Round recipient need up to case pack ceiling so INV-S5 req=35, pack=10 allows 40
            rec_ceil = ((r.required_qty + case_pack_qty - 1) // case_pack_qty) * case_pack_qty
            cap = min(cap, rec_ceil)
            if cap > 0:
                edges.append((d, r, cap))

    if not edges:
        return AllocationPlan(
            sku=sku, solver_method="EXACT_ENUMERATION", is_optimal=True,
            lines=(), total_allocated_qty=0, remaining_shortage_qty=total_need,
            stock_feasible=False, binding_constraints=("NO_ELIGIBLE_DONOR_CAPACITY",),
            reason_codes=("INSUFFICIENT_DONOR_STOCK",),
        )

    # Estimate exhaustive state space
    choices_per_edge = [list(range(0, cap + 1, case_pack_qty)) for _, _, cap in edges]
    state_count = 1
    for ch in choices_per_edge:
        state_count *= len(ch)
        if state_count > max_states:
            break

    donor_caps = {d.location_id: (d.transferable_qty // case_pack_qty) * case_pack_qty for d in donors}
    # Shared destination capacity across ALL incoming edges (Phase 2E-0A fix)
    rec_in_caps: dict[str, int] = {}
    for r in recipients:
        rc = ((r.required_qty + case_pack_qty - 1) // case_pack_qty) * case_pack_qty
        if r.destination_capacity is not None:
            dest_cap = (r.destination_capacity // case_pack_qty) * case_pack_qty
            rc = min(rc, dest_cap)
        rec_in_caps[r.location_id] = rc

    def _score_assignment(qtys: tuple[int, ...]) -> tuple[int, int, int, Decimal, Decimal] | None:
        used_donor: dict[str, int] = {}
        got_rec: dict[str, int] = {}
        unknown_cost_edges = 0
        cost_hi = Decimal("0")
        transit_pen = 0
        for (d, r, _), q in zip(edges, qtys):
            if q == 0:
                continue
            used_donor[d.location_id] = used_donor.get(d.location_id, 0) + q
            if used_donor[d.location_id] > donor_caps[d.location_id]:
                return None
            got_rec[r.location_id] = got_rec.get(r.location_id, 0) + q
            if got_rec[r.location_id] > rec_in_caps[r.location_id]:
                return None
            if d.transfer_cost_per_unit_high is None or d.transfer_cost_per_unit_low is None:
                # Unknown cost MUST NEVER be treated as £0 free transfer (Phase 2E-0B fix)
                unknown_cost_edges += 1
            else:
                cost_hi += d.transfer_cost_per_unit_high * q
            transit_pen += d.transit_days * q
        # Primary: maximize fulfilled shortage units (capped at each recipient's true need!)
        fulfilled = sum(min(got_rec.get(rid, 0), need) for rid, need in rec_needs.items())
        # Secondary: minimize shipped qty, prefer known costs over unknown costs, then lower cost, then transit days
        total_shipped = sum(qtys)
        return (fulfilled, -total_shipped, -unknown_cost_edges, -cost_hi, Decimal(-transit_pen))

    if state_count <= max_states:
        best_qtys: tuple[int, ...] = tuple(0 for _ in edges)
        best_score = (0, 0, 0, Decimal("0"), Decimal("0"))
        for qtys in itertools.product(*choices_per_edge):
            sc = _score_assignment(qtys)
            if sc is not None and sc > best_score:
                best_score = sc
                best_qtys = qtys
        solver_method = "EXACT_ENUMERATION"
        is_optimal = True
    else:
        # Explicitly labeled deterministic greedy feasible heuristic
        # Enforces shared donor AND shared destination capacity, prefers known costs over unknown costs
        rem_donor = dict(donor_caps)
        rem_rec = dict(rec_in_caps)
        order = sorted(
            range(len(edges)),
            key=lambda i: (
                1 if (edges[i][0].transfer_cost_per_unit_high is None or edges[i][0].transfer_cost_per_unit_low is None) else 0,
                edges[i][0].transfer_cost_per_unit_high if edges[i][0].transfer_cost_per_unit_high is not None else Decimal("0"),
                edges[i][0].transit_days,
                edges[i][0].location_id,
                edges[i][1].location_id,
            ),
        )
        assigned = [0] * len(edges)
        for i in order:
            d, r, cap = edges[i]
            avail = min(cap, rem_donor[d.location_id], rem_rec[r.location_id])
            avail = (avail // case_pack_qty) * case_pack_qty
            if avail > 0:
                assigned[i] = avail
                rem_donor[d.location_id] -= avail
                rem_rec[r.location_id] -= avail
        best_qtys = tuple(assigned)
        solver_method = "GREEDY_FEASIBLE_HEURISTIC"
        is_optimal = False

    lines: list[AllocationPlanLine] = []
    got_by_rec: dict[str, int] = {}
    all_costs_known = True
    total_lo = Decimal("0")
    total_hi = Decimal("0")
    for (d, r, _), q in zip(edges, best_qtys):
        if q <= 0:
            continue
        c_lo, c_hi = _line_costs(d, q)
        if c_lo is None or c_hi is None:
            all_costs_known = False
        else:
            total_lo += c_lo
            total_hi += c_hi
        got_by_rec[r.location_id] = got_by_rec.get(r.location_id, 0) + q
        lines.append(AllocationPlanLine(
            sku=sku,
            source_location_id=d.location_id,
            destination_location_id=r.location_id,
            quantity=q,
            case_pack_qty=case_pack_qty,
            transit_days=d.transit_days,
            transfer_cost_low=c_lo,
            transfer_cost_high=c_hi,
        ))

    total_alloc = sum(ln.quantity for ln in lines)
    rem_shortage = sum(max(0, need - got_by_rec.get(rid, 0)) for rid, need in rec_needs.items())
    feasible = rem_shortage == 0
    bindings = []
    if not feasible:
        bindings.append("DONOR_TRANSFERABLE_CAPACITY_EXHAUSTED")
    if case_pack_qty > 1 and total_alloc > total_need:
        bindings.append("CASE_PACK_ROUNDING_SURPLUS")

    return AllocationPlan(
        sku=sku,
        solver_method=solver_method,  # type: ignore[arg-type]
        is_optimal=is_optimal,
        lines=tuple(lines),
        total_allocated_qty=total_alloc,
        remaining_shortage_qty=rem_shortage,
        stock_feasible=feasible,
        total_transfer_cost_low=_q2(total_lo) if (all_costs_known and lines) else None,
        total_transfer_cost_high=_q2(total_hi) if (all_costs_known and lines) else None,
        binding_constraints=tuple(bindings),
        reason_codes=() if feasible else ("PARTIAL_ALLOCATION_SHORTAGE_REMAINS",),
    )


def evaluate_transfer_impact(
    *,
    plan: AllocationPlan,
    unit_contribution_margin: Decimal | None,
    avoided_lost_units: int,
) -> InventoryImpactEstimate:
    """Compute incremental contribution impact without double-counting acquisition cost.

    When margin or transfer cost is missing, returns `INSUFFICIENT_FINANCIAL_EVIDENCE`
    (never fabricates positive ROI from stock feasibility alone!).
    """
    c_lo = plan.total_transfer_cost_low
    c_hi = plan.total_transfer_cost_high
    if unit_contribution_margin is None or c_lo is None or c_hi is None:
        return InventoryImpactEstimate(
            avoided_lost_units=avoided_lost_units,
            estimated_contribution_recovered=_q2(unit_contribution_margin * avoided_lost_units) if unit_contribution_margin is not None else None,
            estimated_transfer_cost_low=c_lo,
            estimated_transfer_cost_high=c_hi,
            financial_status=FinancialStatus.INSUFFICIENT_FINANCIAL_EVIDENCE,
        )
    recovered = _q2(unit_contribution_margin * avoided_lost_units)
    # Note: low transfer cost gives high net margin, high transfer cost gives low net margin
    net_low = _q2(recovered - c_hi)
    net_high = _q2(recovered - c_lo)
    fin_stat = (
        FinancialStatus.FINANCIALLY_BENEFICIAL
        if net_low >= Decimal("0")
        else FinancialStatus.FINANCIALLY_UNFAVORABLE
    )
    return InventoryImpactEstimate(
        avoided_lost_units=avoided_lost_units,
        estimated_contribution_recovered=recovered,
        estimated_transfer_cost_low=c_lo,
        estimated_transfer_cost_high=c_hi,
        estimated_net_margin_low=net_low,
        estimated_net_margin_high=net_high,
        financial_status=fin_stat,
    )
