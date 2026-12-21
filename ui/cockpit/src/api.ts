// The ONLY place the UI talks to the backend. Types mirror api/repo.py responses.
// Money and ratios arrive as strings (exact decimals from PostgreSQL); we only format them.

export type Status = "PENDING" | "APPROVED" | "REJECTED" | "EXPIRED";
export type ImpactKind = "ESTIMATE" | "SIMULATED_ACTUAL" | "HISTORICAL_ACTUAL";

export interface PrincipalInfo {
  actor_id: string;
  role: string;
  allowed_categories: string[] | null;
  simulated: boolean;
}

export interface GapHistoryPoint {
  date: string;
  our_price: string | null;
  our_pack: string | null;
  our_unit_price: string | null;
  competitor_price: string | null;
  competitor_pack: string | null;
  competitor_unit_price: string | null;
  gap_pct: string | null;
  competitor_discount_pct: string | null;
  at_or_above_threshold: boolean | null;
  status: string;
}

export interface HaloSensitivity {
  zero_halo_option: string;
  selected_option: string;
  depends_on_halo: boolean;
  halo_margin_per_extra_unit_gbp: string;
  selected_sku_gross_profit_p50: string;
  selected_basket_halo_contribution_p50: string;
  selected_total_gross_margin_p50: string;
  zero_halo_selected_gross_margin_p50: string;
  selected_without_halo_gross_margin_p50: string;
}

export interface RevisionConflict {
  id: string;
  existing_recommendation_id: string;
  existing_status: string;
  conflict_reason: string;
  existing_fingerprint: string | null;
  incoming_fingerprint: string;
  detected_at: string;
  status: string;
}

export interface RecSummary {
  id: string;
  agent: string;
  action_type: string;
  scope_key: string;
  scope: { sku: string; name: string; category: string; competitor_id: string; is_kvi: boolean };
  status: Status;
  confidence: string;
  narrative_source: "template" | "llm";
  as_of_date: string;
  created_at: string;
  expires_at: string;
  recommended_option: string;
  current_price: string;
  new_price: string;
  competitor_price: string;
  gap_pct: string;
  gap_direction?: string | null;
  persistent_days: number;
  margin_p10: string | null;
  margin_p50: string | null;
  margin_p90: string | null;
  margin_kind: ImpactKind | null;
  depends_on_unvalidated_assumption?: boolean;
  has_feasible_option?: boolean;
  has_revision_conflict?: boolean;
  is_expired?: boolean;
}

export interface Impact {
  option_name: string;
  metric: "units" | "revenue" | "gross_margin";
  kind: ImpactKind;
  p10: string | null;
  p50: string;
  p90: string | null;
  unit: string;
  method: string;
  model_version: string;
  as_of: string;
}

export interface OptionSummary {
  name: string;
  new_price: string;
  margin_pct: string;
  passes_guardrails: boolean;
  sku_gross_profit_p50?: string | null;
  halo_contribution_p50?: string | null;
}

export interface RecDetail extends Omit<RecSummary, "recommended_option" | "current_price" | "new_price" |
  "competitor_price" | "gap_pct" | "persistent_days" | "margin_p10" | "margin_p50" | "margin_p90" | "margin_kind"> {
  cycle_id: string;
  proposal: {
    proposal_schema_version?: string;
    recommended_option: string;
    current_price: string;
    new_price: string;
    competitor_price: string;
    competitor_pack: string;
    our_pack: string;
    unit_cost: string;
    gap_pct: string;
    gap_direction?: string;
    gap_threshold_pct?: string;
    competitor_discount_pct?: string;
    persistent_days: number;
    days_at_or_above_threshold?: number;
    horizon_days: number;
    gap_history_pct: (string | null)[];
    gap_history?: GapHistoryPoint[];
    has_feasible_option?: boolean;
    feasible_options?: string[];
    blocked?: boolean;
    blocked_reason?: string;
    depends_on_unvalidated_assumption?: boolean;
    unvalidated_assumptions?: string[];
    halo_sensitivity?: HaloSensitivity;
    template_narrative?: string | null;
    score_label?: string;
    policy_version?: string;
    policy_sha256?: string;
    engine_version?: string;
    seed?: number;
    data_fingerprint?: string;
    options: OptionSummary[];
  };
  evidence: { kind: string; ref: string; note: string | null }[];
  constraints_checked: { rule_id: string; passed: boolean; detail: string }[];
  narrative: string | null;
  model_versions: string[];
  data_snapshot_id: string;
  schema_version: string;
  policy_sha256?: string | null;
  data_fingerprint?: string | null;
  impacts: Impact[];
  decision: { actor: string; outcome: "APPROVED" | "REJECTED"; reason: string; decided_at: string } | null;
  business_now?: string | null;
  shown_checksum: string;
  approvable?: boolean;
  blocked_reason?: string | null;
  reason_codes?: string[];
  revision_conflict?: RevisionConflict | null;
  stale_reasons?: string[];
  invalidated_at?: string | null;
  invalidation_reason?: string | null;
  cycle_data_fingerprint?: string | null;
  recommendation_evidence_fingerprint?: string | null;
  legacy_unchecked?: boolean;
  requires_risk_ack?: boolean;
  execution_status?: string;
}

export interface AuditItem {
  seq: number;
  ts: string;
  actor: string;
  action: string;
  subject: string;
  payload: Record<string, unknown>;
  prev_hash: string;
  hash: string;
}

export interface Product {
  sku: string;
  name: string;
  category: string;
  pack_size: string;
  unit: "l" | "kg";
  current_price: string;
  is_kvi: boolean;
}

export interface Health {
  status: string;
  database: string;
  latest_data_date: string | null;
  pending_recommendations: number;
}

export class ApiError extends Error {
  constructor(public status: number, message: string) {
    super(message);
  }
}

async function call<T>(path: string, init?: RequestInit): Promise<T> {
  let res: Response;
  try {
    res = await fetch(path, { headers: { "Content-Type": "application/json" }, ...init });
  } catch {
    throw new ApiError(0, "Cannot reach the API. Is it running on port 8000?");
  }
  if (!res.ok) {
    let detail = res.statusText;
    try {
      const body = await res.json();
      detail = typeof body.detail === "string" ? body.detail : JSON.stringify(body.detail);
    } catch { /* not JSON */ }
    throw new ApiError(res.status, detail);
  }
  return res.json() as Promise<T>;
}

export const api = {
  health: () => call<Health>("/api/health"),
  me: () => call<PrincipalInfo>("/api/me"),
  products: () => call<Product[]>("/api/products"),
  recommendations: (status?: Status) =>
    call<RecSummary[]>(`/api/recommendations${status ? `?status=${status}` : ""}`),
  recommendation: (id: string) => call<RecDetail>(`/api/recommendations/${id}`),
  conflicts: (status?: "OPEN" | "RESOLVED") =>
    call<RevisionConflict[]>(`/api/conflicts${status ? `?status=${status}` : ""}`),
  decide: (
    id: string,
    outcome: "approve" | "reject",
    reason: string,
    shownChecksum: string,
    acknowledgeUnvalidatedAssumptions = false,
  ) =>
    call<{
      id: string;
      status: Status;
      actor: string;
      audit_hash: string;
      execution_status: string;
      message: string;
    }>(`/api/recommendations/${id}/${outcome}`, {
      method: "POST",
      body: JSON.stringify({
        reason,
        shown_checksum: shownChecksum,
        acknowledge_unvalidated_assumptions: acknowledgeUnvalidatedAssumptions,
      }),
    }),
  audit: (limit = 200) =>
    call<{ chain: { valid: boolean; rows: number; broken_at_seq: number | null }; items: AuditItem[] }>(
      `/api/audit?limit=${limit}`,
    ),
};
