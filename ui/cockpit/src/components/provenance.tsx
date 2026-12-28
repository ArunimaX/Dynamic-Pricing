import type {
  AgentContribution,
  CommercialRecommendation,
  CommoditySecondarySourceRecord,
  DataClassification,
} from "../api";
import { formatDecimal } from "../format";
import { DataClassificationBadge } from "./DataClassificationBadge";

export const AGENT_DISPLAY_ORDER = ["competitive", "inventory", "commodity"] as const;
export const OPTIONAL_AGENT_KEYS = ["promotion"] as const;
const KNOWN_AGENT_KEYS: readonly string[] = [...AGENT_DISPLAY_ORDER, ...OPTIONAL_AGENT_KEYS];

export const AGENT_DISPLAY_NAMES: Record<string, string> = {
  competitive: "Competitive Agent",
  inventory: "Inventory Agent",
  commodity: "Commodity Agent",
  promotion: "Promotion Agent",
};

const DECIMAL_FINDING_KEYS = new Set([
  "current_price",
  "competitor_price",
  "proposed_price",
  "commercial_current_price",
  "commercial_match_price",
  "baseline_unit_cost",
  "previous_unit_cost",
  "projected_unit_cost",
  "effective_saving_per_unit",
  "transfer_cost_low",
  "transfer_cost_high",
]);

export function statusPillClasses(status: string): string {
  switch (status) {
    case "PENDING":
      return "bg-[#fff2da] text-[#805118]";
    case "APPROVED":
      return "bg-[#e7f5ef] text-[#18766f]";
    case "REJECTED":
    case "BLOCKED":
      return "bg-[#fdf2f4] text-[#a13447]";
    default:
      return "bg-[#edf1f6] text-[#536075]";
  }
}

export function formatStatusLabel(status: string): string {
  if (status === "PENDING") return "Pending decision";
  return status.charAt(0) + status.slice(1).toLowerCase().replace(/_/g, " ");
}

export function formatActionLabel(action: string): string {
  return action
    .split("_")
    .map((w) => (w.length > 0 ? w[0] + w.slice(1).toLowerCase() : w))
    .join(" ");
}

export function formatEnumLabel(value: string | null | undefined): string {
  if (!value) return "–";
  const lower = value.toLowerCase().replace(/_/g, " ");
  return lower.charAt(0).toUpperCase() + lower.slice(1);
}

export function formatFindingLabel(key: string): string {
  return key
    .replace(/_/g, " ")
    .replace(/\bpct\b/gi, "%")
    .replace(/^\w/, (c) => c.toUpperCase());
}

export function formatFindingValue(key: string, raw: unknown): string {
  if (raw === null || raw === undefined || raw === "") return "–";
  if (typeof raw === "boolean") return raw ? "Yes" : "No";
  if (typeof raw === "number") return Number.isFinite(raw) ? String(raw) : "–";
  if (typeof raw === "string") {
    if (DECIMAL_FINDING_KEYS.has(key)) return formatDecimal(raw);
    if (key.endsWith("_at") && raw.includes("T")) {
      return raw.slice(0, 19).replace("T", " ") + " UTC";
    }
    if (key.endsWith("_id") && raw.length > 20 && raw.includes("-")) {
      return `${raw.slice(0, 8)}…`;
    }
    return raw;
  }
  if (Array.isArray(raw)) {
    return raw.length === 0 ? "none" : raw.map((x) => String(x)).join(", ");
  }
  return String(raw);
}

export function dimensionBadgeClass(
  kind: "link" | "availability" | "consumption" | "influence",
  value: string,
): string {
  const v = value.toUpperCase();
  if (kind === "link") {
    return v === "LINKED" ? "bg-[#e7f5ef] text-[#18766f]" : "bg-[#edf1f6] text-[#536075]";
  }
  if (kind === "availability") {
    if (v === "AVAILABLE") return "bg-[#e7f5ef] text-[#18766f]";
    if (v === "STALE" || v === "UNKNOWN") return "bg-[#fff2da] text-[#805118]";
    if (v === "MALFORMED" || v === "MISSING") return "bg-[#fdf2f4] text-[#a13447]";
    return "bg-[#edf1f6] text-[#536075]";
  }
  if (kind === "consumption") {
    return v === "CONSUMED" ? "bg-[#e9edff] text-[#293d9e]" : "bg-[#edf1f6] text-[#536075]";
  }
  if (v === "INFLUENTIAL") return "bg-[#e9edff] text-[#293d9e]";
  if (v === "INDETERMINATE") return "bg-[#fff2da] text-[#805118]";
  return "bg-[#edf1f6] text-[#536075]";
}

export function shortInfluenceLabel(contrib: AgentContribution | null | undefined): string {
  if (!contrib) return "Unavailable";
  if (contrib.link_status === "NOT_LINKED") return "Not linked";
  if (contrib.influence_status === "INFLUENTIAL") return "Influential";
  if (contrib.influence_status === "NO_MEASURABLE_DELTA") {
    return contrib.consumption_status === "CONSUMED"
      ? "Consumed — no measurable delta"
      : "No measurable delta";
  }
  if (contrib.influence_status === "INDETERMINATE") return "Indeterminate";
  return "Not assessed";
}

export function shortInfluenceBadgeClass(contrib: AgentContribution | null | undefined): string {
  if (!contrib || contrib.link_status === "NOT_LINKED") {
    return "bg-[#edf1f6] text-[#536075]";
  }
  if (contrib.influence_status === "INFLUENTIAL") return "bg-[#e9edff] text-[#293d9e]";
  if (contrib.influence_status === "INDETERMINATE") return "bg-[#fff2da] text-[#805118]";
  return "bg-[#edf1f6] text-[#536075]";
}

export function snapString(snap: Record<string, unknown>, key: string): string | null {
  const v = snap[key];
  if (v === null || v === undefined || v === "") return null;
  return typeof v === "string" ? v : String(v);
}

export function snapNumber(snap: Record<string, unknown>, key: string): number | null {
  const v = snap[key];
  return typeof v === "number" && Number.isFinite(v) ? v : null;
}

export function snapStringArray(snap: Record<string, unknown>, key: string): string[] {
  const v = snap[key];
  if (!Array.isArray(v)) return [];
  return v.map((x) => String(x));
}

export function snapRecord(snap: Record<string, unknown>, key: string): Record<string, unknown> | null {
  const v = snap[key];
  if (!v || typeof v !== "object" || Array.isArray(v)) return null;
  return v as Record<string, unknown>;
}

export function getAgentContribution(
  contribs: AgentContribution[] | null | undefined,
  agent: string,
): AgentContribution | null {
  if (!Array.isArray(contribs)) return null;
  const found = contribs.find((c) => c && typeof c === "object" && c.agent === agent);
  return found ?? null;
}

export interface CommoditySummaryInfo {
  hasEstimate: boolean;
  hasSecondaryRec: boolean;
  commodityId: string | null;
  estimateId: string | null;
  secondaryRecId: string | null;
  secondaryAction: string | null;
  costStatus: string | null;
  previousUnitCost: string | null;
  projectedUnitCost: string | null;
  costChangePct: string | null;
  supplierPassThrough: string | null;
  effectiveDate: string | null;
  effectiveSavingPerUnit: string | null;
}

/**
 * Extract commodity info strictly from persisted Commercial snapshot / agent_contributions.
 * Never infers commodity links from SKU names or dates.
 */
export function getCommoditySummary(rec: {
  commodity_ref_id?: string | null;
  evidence_snapshot?: Record<string, unknown> | null;
  agent_contributions?: AgentContribution[] | null;
}): CommoditySummaryInfo {
  const snap = rec.evidence_snapshot && typeof rec.evidence_snapshot === "object"
    ? rec.evidence_snapshot
    : {};
  const contribs = Array.isArray(rec.agent_contributions)
    ? rec.agent_contributions
    : Array.isArray(snap.agent_contributions)
      ? (snap.agent_contributions as AgentContribution[])
      : null;
  const comm = getAgentContribution(contribs, "commodity");
  const findings = comm?.findings ?? {};
  const sec = comm?.secondary_source_record ?? null;

  const estimateId = comm?.source_record_id ?? rec.commodity_ref_id ?? null;
  const commodityId =
    snapString(findings, "commodity_id") ??
    (sec?.commodity_id ? String(sec.commodity_id) : null);

  return {
    hasEstimate: Boolean(estimateId),
    hasSecondaryRec: Boolean(sec?.source_record_id),
    commodityId,
    estimateId,
    secondaryRecId: sec?.source_record_id ?? null,
    secondaryAction: sec?.recommended_action ?? null,
    costStatus: comm?.source_status ?? null,
    previousUnitCost: snapString(findings, "previous_unit_cost") ?? snapString(snap, "unit_cost"),
    projectedUnitCost:
      snapString(findings, "projected_unit_cost") ?? snapString(snap, "projected_unit_cost"),
    costChangePct: snapString(findings, "cost_change_pct"),
    supplierPassThrough: snapString(findings, "supplier_pass_through"),
    effectiveDate: snapString(findings, "earliest_applicable_date"),
    effectiveSavingPerUnit: snapString(findings, "effective_saving_per_unit"),
  };
}

export interface TransferLineEvidence {
  recommendation_id: string | null;
  plan_run_id: string | null;
  lane_id: string | null;
  source: string | null;
  destination: string | null;
  qty: number | null;
  case_pack_units: number | null;
  max_capacity_units: number | null;
  lead_time_days: number | null;
  unit_transfer_cost: string | null;
  cost_low: string | null;
  cost_high: string | null;
  eta_date: string | null;
  eta_source: string | null;
  demand_deadline: string | null;
  arrives_in_time: boolean | null;
  shipment_id: string | null;
  eta_revision_id: string | null;
}

export interface DonorStockCheck {
  location_id: string | null;
  physical_stock: number | null;
  active_reserved: number | null;
  active_committed_out: number | null;
  usable_donor_stock: number | null;
  source: string | null;
}

export interface InventorySnapshotDetails {
  availableInventory: number | null;
  holdDemand: number | null;
  matchDemand: number | null;
  transferQty: number | null;
  transferCostLow: string | null;
  transferCostHigh: string | null;
  forecastRunId: string | null;
  forecastSource: string | null;
  demandBasis: string | null;
  demandDeadline: string | null;
  fallbackStores: string[];
  locationStock: Record<string, number>;
  locationDemand: Record<string, number>;
  forecastCoverage: Record<string, { source: string; covered_days: number; missing_days: number; duplicate_target_dates: boolean }>;
  donorChecks: DonorStockCheck[];
  transferLines: TransferLineEvidence[];
  reconciliation: Record<string, Record<string, unknown>> | null;
}

function toNumMap(obj: unknown): Record<string, number> {
  if (!obj || typeof obj !== "object" || Array.isArray(obj)) return {};
  const out: Record<string, number> = {};
  for (const [k, v] of Object.entries(obj)) {
    if (typeof v === "number" && Number.isFinite(v)) out[k] = v;
  }
  return out;
}

export function getInventorySnapshotDetails(snap: Record<string, unknown>): InventorySnapshotDetails {
  const rawTxEv = Array.isArray(snap.transfer_evidence) ? snap.transfer_evidence : [];
  const donorChecks: DonorStockCheck[] = [];
  const transferLines: TransferLineEvidence[] = [];

  for (const item of rawTxEv) {
    if (!item || typeof item !== "object") continue;
    const rec = item as Record<string, unknown>;
    if (rec.kind === "DONOR_STOCK_CHECK") {
      donorChecks.push({
        location_id: snapString(rec, "location_id"),
        physical_stock: snapNumber(rec, "physical_stock"),
        active_reserved: snapNumber(rec, "active_reserved"),
        active_committed_out: snapNumber(rec, "active_committed_out"),
        usable_donor_stock: snapNumber(rec, "usable_donor_stock"),
        source: snapString(rec, "source"),
      });
    } else if (rec.kind === "VALIDATED_TRANSFER_LINE") {
      transferLines.push({
        recommendation_id: snapString(rec, "recommendation_id"),
        plan_run_id: snapString(rec, "plan_run_id"),
        lane_id: snapString(rec, "lane_id"),
        source: snapString(rec, "source"),
        destination: snapString(rec, "destination"),
        qty: snapNumber(rec, "qty"),
        case_pack_units: snapNumber(rec, "case_pack_units"),
        max_capacity_units: snapNumber(rec, "max_capacity_units"),
        lead_time_days: snapNumber(rec, "lead_time_days"),
        unit_transfer_cost: snapString(rec, "unit_transfer_cost"),
        cost_low: snapString(rec, "cost_low"),
        cost_high: snapString(rec, "cost_high"),
        eta_date: snapString(rec, "eta_date"),
        eta_source: snapString(rec, "eta_source"),
        demand_deadline: snapString(rec, "demand_deadline"),
        arrives_in_time: typeof rec.arrives_in_time === "boolean" ? rec.arrives_in_time : null,
        shipment_id: snapString(rec, "shipment_id"),
        eta_revision_id: snapString(rec, "eta_revision_id"),
      });
    }
  }

  const rawCov = snapRecord(snap, "forecast_coverage_by_store");
  const forecastCoverage: InventorySnapshotDetails["forecastCoverage"] = {};
  if (rawCov) {
    for (const [store, val] of Object.entries(rawCov)) {
      if (val && typeof val === "object" && !Array.isArray(val)) {
        const cv = val as Record<string, unknown>;
        forecastCoverage[store] = {
          source: snapString(cv, "source") ?? "UNKNOWN",
          covered_days: snapNumber(cv, "covered_days") ?? 0,
          missing_days: snapNumber(cv, "missing_days") ?? 0,
          duplicate_target_dates: Boolean(cv.duplicate_target_dates),
        };
      }
    }
  }

  const rawRecon = snapRecord(snap, "reconciliation");
  let reconciliation: Record<string, Record<string, unknown>> | null = null;
  if (rawRecon) {
    reconciliation = {};
    for (const [k, v] of Object.entries(rawRecon)) {
      if (v && typeof v === "object" && !Array.isArray(v)) {
        reconciliation[k] = v as Record<string, unknown>;
      }
    }
  }

  return {
    availableInventory: snapNumber(snap, "available_inventory"),
    holdDemand: snapNumber(snap, "hold_demand"),
    matchDemand: snapNumber(snap, "match_demand"),
    transferQty: snapNumber(snap, "transfer_qty"),
    transferCostLow: snapString(snap, "transfer_cost_low"),
    transferCostHigh: snapString(snap, "transfer_cost_high"),
    forecastRunId: snapString(snap, "forecast_run_id"),
    forecastSource: snapString(snap, "forecast_source"),
    demandBasis: snapString(snap, "demand_basis"),
    demandDeadline: snapString(snap, "demand_deadline"),
    fallbackStores: snapStringArray(snap, "forecast_fallback_stores"),
    locationStock: toNumMap(snap.location_stock),
    locationDemand: toNumMap(snap.location_demand),
    forecastCoverage,
    donorChecks,
    transferLines,
    reconciliation,
  };
}

export function getSuggestedPrice(rec: Pick<CommercialRecommendation, "selected_action" | "alternatives" | "evidence_snapshot">): string | null {
  const alts = Array.isArray(rec.alternatives) ? rec.alternatives : [];
  const chosen = alts.find((a) => a.action_type === rec.selected_action);
  if (chosen?.price !== undefined && chosen?.price !== null) return chosen.price;
  const snap = rec.evidence_snapshot ?? {};
  return snapString(snap, "current_price");
}

export function formatEvidenceRefSummary(item: Record<string, unknown>): string {
  const parts: string[] = [];
  for (const key of ["kind", "source", "ref", "quote_id", "location_id", "qty", "eta_date"]) {
    const val = item[key];
    if (val !== null && val !== undefined && val !== "") {
      parts.push(`${key}: ${String(val)}`);
    }
  }
  if (parts.length > 0) return parts.join(" · ");
  try {
    return JSON.stringify(item);
  } catch {
    return "Unreadable evidence item";
  }
}

export function ClassificationBadge({
  value,
  isStale,
  estimationFlag,
  sourceRef,
  timestamp,
  isHistoricalSnapshot,
}: {
  value: DataClassification | null | undefined;
  isStale?: boolean;
  estimationFlag?: string | null;
  sourceRef?: string | null;
  timestamp?: string | null;
  isHistoricalSnapshot?: boolean;
}) {
  return (
    <DataClassificationBadge
      classification={value}
      isStale={isStale}
      estimationFlag={estimationFlag}
      sourceRef={sourceRef}
      timestamp={timestamp}
      isHistoricalSnapshot={isHistoricalSnapshot}
    />
  );
}

export function ExecutionBadge({ value }: { value: string | null | undefined }) {
  if (!value) return null;
  return (
    <span
      className="inline-flex items-center rounded-[6px] border border-solid border-[#e2e7f0] bg-[#f1f4f9] px-[8px] py-[3px] font-mono text-[10px] font-medium leading-[15px] text-[#4c5568]"
      title="Execution status returned by the backend"
    >
      {value}
    </span>
  );
}

export function MetricTile({ label, value, sub }: { label: string; value: string; sub?: string }) {
  return (
    <div className="rounded-[8px] border border-solid border-[#e2e7f0] bg-[#f7f9fc] px-[12px] py-[10px]">
      <p className="text-[11px] font-medium leading-[16px] text-[#68748a]">{label}</p>
      <p className="mt-[2px] text-[16px] font-semibold leading-[22px] tabular-nums text-[#171e31]">
        {value}
      </p>
      {sub && <p className="mt-[1px] text-[10px] leading-[14px] text-[#68748a]">{sub}</p>}
    </div>
  );
}

export function DimensionCell({
  label,
  value,
  kind,
}: {
  label: string;
  value: string;
  kind: "link" | "availability" | "consumption" | "influence";
}) {
  return (
    <div className="flex flex-col items-start gap-[2px] rounded-[6px] border border-solid border-[#f1f4f9] bg-[#f9fafc] px-[8px] py-[6px]">
      <span className="text-[9px] font-semibold uppercase tracking-[0.4px] text-[#68748a]">
        {label}
      </span>
      <span
        className={`inline-flex rounded-full px-[6px] py-[1px] text-[10px] font-semibold ${dimensionBadgeClass(
          kind,
          value,
        )}`}
      >
        {formatEnumLabel(value)}
      </span>
    </div>
  );
}

export function SecondaryCommodityRecordBox({
  record,
}: {
  record: CommoditySecondarySourceRecord | null;
}) {
  return (
    <div className="flex flex-col gap-[6px] rounded-[8px] border border-solid border-[#e2e7f0] bg-[#f7f9fc] px-[10px] py-[9px]">
      <div className="flex flex-wrap items-center justify-between gap-[6px]">
        <span className="text-[11px] font-semibold text-[#171e31]">
          Secondary record · commodity.recommendation
        </span>
        {record ? (
          <div className="flex flex-wrap items-center gap-[4px]">
            {record.source_availability && (
              <span
                className={`inline-flex rounded-full px-[6px] py-[1px] text-[10px] font-semibold ${dimensionBadgeClass(
                  "availability",
                  record.source_availability,
                )}`}
              >
                {formatEnumLabel(record.source_availability)}
              </span>
            )}
            <span
              className={`inline-flex rounded-full px-[6px] py-[1px] text-[10px] font-semibold ${dimensionBadgeClass(
                "consumption",
                record.consumption_status ?? "NOT_CONSUMED",
              )}`}
            >
              {formatEnumLabel(record.consumption_status ?? "NOT_CONSUMED")}
            </span>
          </div>
        ) : (
          <span className="inline-flex rounded-full bg-[#edf1f6] px-[6px] py-[1px] text-[10px] font-semibold text-[#536075]">
            Not linked
          </span>
        )}
      </div>

      {!record ? (
        <p className="text-[11px] leading-[16px] text-[#68748a]">
          No separate <code>commodity.recommendation</code> record is linked. Cost estimates are never displayed as Commodity recommendations.
        </p>
      ) : (
        <div className="flex flex-col gap-[4px] text-[11px] leading-[16px] text-[#536075]">
          <div className="break-all font-mono text-[10px] text-[#4c5568]">
            ID: {record.source_record_id ?? "–"}
          </div>
          <div className="flex flex-wrap gap-x-[10px] gap-y-[2px]">
            {record.source_status && (
              <span>
                <strong className="text-[#171e31]">Status:</strong> {record.source_status}
              </span>
            )}
            {record.recommended_action && (
              <span>
                <strong className="text-[#171e31]">Action:</strong>{" "}
                {formatEnumLabel(record.recommended_action)}
              </span>
            )}
            {record.evidence_quality && (
              <span>
                <strong className="text-[#171e31]">Quality:</strong> {record.evidence_quality}
              </span>
            )}
            {record.risk_classification && (
              <span>
                <strong className="text-[#171e31]">Risk:</strong> {record.risk_classification}
              </span>
            )}
            {record.source_observed_at && (
              <span>
                <strong className="text-[#171e31]">Observed:</strong> {record.source_observed_at}
              </span>
            )}
          </div>
          {record.source_quote_ids && record.source_quote_ids.length > 0 && (
            <div className="break-all font-mono text-[10px] text-[#536075]">
              Quote IDs: {record.source_quote_ids.join(", ")}
            </div>
          )}
          {record.rationale && (
            <p className="rounded-[6px] bg-white px-[8px] py-[5px] text-[#4c5568]">
              {record.rationale}
            </p>
          )}
          {record.note && <p className="text-[10px] text-[#68748a]">{record.note}</p>}
        </div>
      )}
    </div>
  );
}

export function AgentContributionCard({ contrib }: { contrib: AgentContribution }) {
  const name = AGENT_DISPLAY_NAMES[contrib.agent] ?? contrib.agent;
  const isCommodity = contrib.agent === "commodity";
  const scopes = Array.isArray(contrib.influence_scope) ? contrib.influence_scope : [];
  const findingsEntries = Object.entries(contrib.findings ?? {}).filter(
    ([, val]) => val !== null && val !== undefined && val !== "",
  );
  const usage = contrib.decision_usage ?? {};
  const consumedFields = Array.isArray(contrib.consumed_fields) ? contrib.consumed_fields : [];
  const evidenceRefs = Array.isArray(contrib.evidence_refs) ? contrib.evidence_refs : [];
  const missingFields = Array.isArray(contrib.missing_fields) ? contrib.missing_fields : [];
  const malformedFields = Array.isArray(usage.malformed_fields) ? usage.malformed_fields : [];
  const evalAlts = Array.isArray(usage.evaluated_alternatives) ? usage.evaluated_alternatives : [];
  const triggeredCodes = Array.isArray(usage.triggered_reason_codes) ? usage.triggered_reason_codes : [];
  const baselineMarginCodes = Array.isArray(usage.baseline_margin_floor_codes)
    ? usage.baseline_margin_floor_codes
    : [];
  const fp = contrib.source_checksum_or_fingerprint;

  return (
    <div className="flex min-w-0 flex-col gap-[10px] rounded-[12px] border border-solid border-[#e2e7f0] bg-white px-[16px] py-[14px]">
      <div className="flex flex-wrap items-center justify-between gap-[6px]">
        <h4 className="text-[14px] font-semibold text-[#171e31]">{name}</h4>
        <span className="font-mono text-[10px] text-[#68748a]">{contrib.source_table}</span>
      </div>

      <div className="grid grid-cols-2 gap-[6px]">
        <DimensionCell label="Link status" value={contrib.link_status} kind="link" />
        <DimensionCell label="Availability" value={contrib.source_availability} kind="availability" />
        <DimensionCell label="Consumption" value={contrib.consumption_status} kind="consumption" />
        <DimensionCell label="Influence" value={contrib.influence_status} kind="influence" />
      </div>

      <div className="flex flex-col gap-[4px]">
        <span className="text-[10px] font-semibold uppercase tracking-[0.5px] text-[#68748a]">
          Influence scope
        </span>
        <div className="flex flex-wrap gap-[4px]">
          {scopes.length > 0 ? (
            scopes.map((sc) => (
              <span
                key={sc}
                className={`inline-flex rounded-full px-[7px] py-[2px] text-[10px] font-semibold ${
                  sc === "SELECTED_ACTION"
                    ? "bg-[#e9edff] text-[#293d9e]"
                    : sc === "CONSTRAINTS" || sc === "ESCALATION"
                      ? "bg-[#fff2da] text-[#805118]"
                      : "bg-[#edf1f6] text-[#536075]"
                }`}
              >
                {formatEnumLabel(sc)}
              </span>
            ))
          ) : (
            <span className="text-[11px] text-[#68748a]">Not scoped</span>
          )}
        </div>
      </div>

      <dl className="flex flex-col gap-[3px] rounded-[8px] border border-solid border-[#f1f4f9] bg-[#f9fafc] px-[10px] py-[8px] text-[11px]">
        <div className="flex items-baseline justify-between gap-[8px]">
          <dt className="shrink-0 text-[#68748a]">
            {isCommodity ? "Cost estimate ID" : "Source ID"}
          </dt>
          <dd className="m-0 min-w-0 break-all text-right font-mono text-[10px] text-[#171e31]">
            {contrib.source_record_id ? contrib.source_record_id : "none"}
          </dd>
        </div>
        {contrib.source_status && (
          <div className="flex items-baseline justify-between gap-[8px]">
            <dt className="text-[#68748a]">Status at creation</dt>
            <dd className="m-0 font-medium text-[#171e31]">{contrib.source_status}</dd>
          </div>
        )}
        {contrib.source_observed_at && (
          <div className="flex items-baseline justify-between gap-[8px]">
            <dt className="text-[#68748a]">Observed</dt>
            <dd className="m-0 tabular-nums text-[#171e31]">{contrib.source_observed_at}</dd>
          </div>
        )}
        {fp && (
          <div className="flex items-baseline justify-between gap-[8px]">
            <dt className="text-[#68748a]">Checksum / FP</dt>
            <dd className="m-0 font-mono text-[10px] text-[#4c5568]" title={fp}>
              {fp.slice(0, 12)}…
            </dd>
          </div>
        )}
      </dl>

      {findingsEntries.length > 0 && (
        <div className="flex flex-col gap-[4px]">
          <span className="text-[10px] font-semibold uppercase tracking-[0.5px] text-[#68748a]">
            Recorded findings
          </span>
          <dl className="flex flex-col gap-[3px] text-[12px]">
            {findingsEntries.map(([k, v]) => (
              <div key={k} className="flex items-baseline justify-between gap-[8px]">
                <dt className="text-[#536075]">{formatFindingLabel(k)}</dt>
                <dd
                  className="m-0 max-w-[60%] truncate text-right font-medium tabular-nums text-[#171e31]"
                  title={typeof v === "string" || typeof v === "number" ? String(v) : undefined}
                >
                  {formatFindingValue(k, v)}
                </dd>
              </div>
            ))}
          </dl>
        </div>
      )}

      {consumedFields.length > 0 && (
        <div className="flex flex-wrap items-center gap-[4px]">
          <span className="text-[10px] font-semibold uppercase tracking-[0.5px] text-[#68748a]">
            Consumed:
          </span>
          {consumedFields.map((f) => (
            <span
              key={f}
              className="rounded-[5px] bg-[#e9edff] px-[6px] py-[1px] font-mono text-[10px] text-[#293d9e]"
            >
              {f}
            </span>
          ))}
        </div>
      )}

      <div className="flex flex-col gap-[4px] border-0 border-t border-solid border-[#f1f4f9] pt-[8px] text-[11px] leading-[16px] text-[#536075]">
        {usage.summary && <p className="text-[#4c5568]">{usage.summary}</p>}
        <div className="flex flex-wrap gap-x-[10px] gap-y-[2px]">
          <span>
            <strong className="text-[#171e31]">Agent-triggered escalation:</strong>{" "}
            {usage.agent_triggered_escalation ? "Yes" : "No"}
          </span>
          {typeof usage.fulfillment_delta_units === "number" && (
            <span>
              <strong className="text-[#171e31]">Fulfillment Δ:</strong>{" "}
              {usage.fulfillment_delta_units > 0
                ? `+${usage.fulfillment_delta_units}`
                : String(usage.fulfillment_delta_units)}{" "}
              units
            </span>
          )}
          {typeof usage.unit_cost_delta === "string" && (
            <span>
              <strong className="text-[#171e31]">Unit cost Δ:</strong>{" "}
              {formatDecimal(usage.unit_cost_delta)}
            </span>
          )}
        </div>
        {evalAlts.length > 0 && (
          <p>
            <strong className="text-[#171e31]">Alternatives:</strong>{" "}
            {evalAlts.map((a) => formatActionLabel(a)).join(", ")}
          </p>
        )}
        {triggeredCodes.length > 0 && (
          <p>
            <strong className="text-[#171e31]">Reason codes:</strong>{" "}
            <span className="font-mono text-[10px]">{triggeredCodes.join(", ")}</span>
          </p>
        )}
        {baselineMarginCodes.length > 0 && (
          <p className="text-[#68748a]">
            <strong className="text-[#171e31]">Pre-existing baseline floor:</strong>{" "}
            <span className="font-mono text-[10px]">{baselineMarginCodes.join(", ")}</span>
          </p>
        )}
        {malformedFields.length > 0 && (
          <p className="rounded-[6px] border border-solid border-[#ebcdd3] bg-[#fdf2f4] px-[8px] py-[4px] text-[#a13447]">
            <strong>Malformed field(s):</strong> {malformedFields.join(", ")}
          </p>
        )}
      </div>

      {contrib.rationale && (
        <div className="rounded-[8px] bg-[#f7f9fc] px-[10px] py-[7px] text-[11px] leading-[16px] text-[#4c5568]">
          <span className="mb-[2px] block text-[10px] font-semibold uppercase tracking-[0.5px] text-[#68748a]">
            Original rationale
          </span>
          {contrib.rationale}
        </div>
      )}

      {evidenceRefs.length > 0 && (
        <div className="flex flex-col gap-[3px]">
          <span className="text-[10px] font-semibold uppercase tracking-[0.5px] text-[#68748a]">
            Evidence references ({evidenceRefs.length})
          </span>
          <ul className="m-0 list-disc pl-[16px] text-[10px] leading-[15px] text-[#536075]">
            {evidenceRefs.slice(0, 5).map((item, idx) => (
              <li key={idx} className="break-all font-mono">
                {formatEvidenceRefSummary(item)}
              </li>
            ))}
          </ul>
          {evidenceRefs.length > 5 && (
            <span className="text-[10px] text-[#68748a]">
              +{evidenceRefs.length - 5} more in evidence snapshot
            </span>
          )}
        </div>
      )}

      {isCommodity && <SecondaryCommodityRecordBox record={contrib.secondary_source_record} />}

      {missingFields.length > 0 && (
        <p className="mt-auto border-0 border-t border-solid border-[#f1f4f9] pt-[8px] text-[11px] leading-[16px] text-[#68748a]">
          <strong className="text-[#536075]">Missing fields:</strong> {missingFields.join(", ")}
        </p>
      )}
    </div>
  );
}

export function MultiAgentProvenanceSection({
  schemaVersion,
  contributions,
  recommendationId,
}: {
  schemaVersion: string | null;
  contributions: AgentContribution[] | null;
  recommendationId: string;
}) {
  const list = Array.isArray(contributions) ? contributions : [];
  const byAgent = new Map<string, AgentContribution>();
  const unexpectedAgents: string[] = [];
  const diagnosticsSet = new Set<string>();

  for (const item of list) {
    if (!item || typeof item !== "object" || typeof item.agent !== "string") {
      diagnosticsSet.add("Received a malformed contribution entry from the API.");
      continue;
    }
    if (KNOWN_AGENT_KEYS.includes(item.agent)) {
      if (!byAgent.has(item.agent)) {
        byAgent.set(item.agent, item);
      } else {
        diagnosticsSet.add(`Duplicate contribution entry received for ${item.agent}.`);
      }
    } else {
      unexpectedAgents.push(item.agent);
      diagnosticsSet.add(`Unknown agent contribution received: ${item.agent}.`);
    }
    const entryDiags = item.decision_usage?.provenance_diagnostics;
    if (Array.isArray(entryDiags)) {
      for (const d of entryDiags) {
        if (typeof d === "string" && d.trim()) diagnosticsSet.add(d);
      }
    }
  }

  const diagnostics = Array.from(diagnosticsSet);
  const isV1 = schemaVersion !== null && schemaVersion.startsWith("1.");
  const versionLabel =
    schemaVersion === "2.0"
      ? "Provenance v2.0"
      : isV1
        ? `Provenance v${schemaVersion} (historical)`
        : schemaVersion
          ? `Provenance v${schemaVersion}`
          : "Provenance unavailable";

  return (
    <div className="flex flex-col gap-[12px]" data-recommendation-id={recommendationId}>
      <div className="flex flex-wrap items-center justify-between gap-[8px]">
        <div className="flex flex-wrap items-center gap-[8px]">
          <h3 className="text-[15px] font-semibold leading-[22px] text-[#171e31]">
            E. Multi-Agent Contributions & Provenance
          </h3>
          <span
            className={`inline-flex items-center rounded-full px-[9px] py-[2px] text-[11px] font-semibold leading-[16px] ${
              schemaVersion === "2.0"
                ? "bg-[#e9edff] text-[#293d9e]"
                : isV1
                  ? "bg-[#fff2da] text-[#805118]"
                  : "bg-[#edf1f6] text-[#536075]"
            }`}
          >
            {versionLabel}
          </span>
        </div>
        <span className="text-[11px] text-[#68748a]">
          Read strictly from persisted Commercial snapshot (no live upstream lookups)
        </span>
      </div>

      {isV1 && (
        <div className="rounded-[8px] border border-solid border-[#f2d39c] bg-[#fff2da] px-[12px] py-[8px] text-[12px] leading-[17px] text-[#805118]">
          Historical v{schemaVersion} snapshot: upstream source metadata was not captured at decision creation time. Linked sources without preserved metadata are marked <strong>Not snapshotted</strong>.
        </div>
      )}

      {diagnostics.length > 0 && (
        <div
          className="rounded-[8px] border border-solid border-[#ebcdd3] bg-[#fdf2f4] px-[12px] py-[9px] text-[12px] leading-[18px] text-[#a13447]"
          role="alert"
        >
          <strong>Provenance integrity diagnostic{diagnostics.length > 1 ? "s" : ""}:</strong>
          <ul className="mt-[4px] list-disc pl-[18px]">
            {diagnostics.map((d, i) => (
              <li key={i}>{d}</li>
            ))}
          </ul>
          {unexpectedAgents.length > 0 && (
            <p className="mt-[4px] text-[11px]">
              Unexpected agent key(s): {unexpectedAgents.join(", ")}.
            </p>
          )}
        </div>
      )}

      {list.length === 0 ? (
        <div className="rounded-[12px] border border-dashed border-[#d5dceb] bg-[#f7f9fc] px-[16px] py-[14px] text-[12px] leading-[18px] text-[#536075]">
          No structured <code>agent_contributions</code> payload was returned by the API for this recommendation.
        </div>
      ) : (
        <div className="grid grid-cols-1 gap-[14px] xl:grid-cols-3">
          {AGENT_DISPLAY_ORDER.map((agentKey) => {
            const contrib = byAgent.get(agentKey);
            if (!contrib) {
              return (
                <div
                  key={agentKey}
                  className="flex flex-col gap-[8px] rounded-[12px] border border-solid border-[#ebcdd3] bg-[#fdf2f4]/60 px-[16px] py-[14px]"
                >
                  <div className="flex items-center justify-between gap-[8px]">
                    <h4 className="text-[14px] font-semibold text-[#171e31]">
                      {AGENT_DISPLAY_NAMES[agentKey]}
                    </h4>
                    <span className="inline-flex rounded-full bg-[#fdf2f4] px-[8px] py-[2px] text-[10px] font-semibold text-[#a13447]">
                      Missing entry
                    </span>
                  </div>
                  <p className="text-[12px] leading-[17px] text-[#a13447]">
                    No contribution entry was returned for this agent.
                  </p>
                </div>
              );
            }
            return <AgentContributionCard key={agentKey} contrib={contrib} />;
          })}
          {OPTIONAL_AGENT_KEYS.filter((k) => byAgent.has(k)).map((agentKey) => (
            <AgentContributionCard key={agentKey} contrib={byAgent.get(agentKey)!} />
          ))}
        </div>
      )}
    </div>
  );
}
