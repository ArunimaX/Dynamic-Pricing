import assert from "node:assert/strict";
import test from "node:test";
import {
  deriveDecisionActionEligibility,
  deriveDisplayStatus,
  deriveFeasibilityDisplay,
  deriveFinancialDisplay,
  type DecisionRecContext,
} from "../src/lib/decisionEligibility.ts";
import type { IdentityState } from "../src/lib/identityState.ts";

const SNK_004_LEGACY: DecisionRecContext = {
  status: "PENDING",
  selected_action: "HOLD_CURRENT_PRICE",
  category: "snacks",
  financial_status: "FINANCIALLY_BENEFICIAL",
  stock_feasible: false,
  risk_classification: "HIGH",
  assumption_sensitive: false,
  escalation_required: true,
  requires_human_approval: true,
  net_contribution_low: "0.00",
  net_contribution_high: "0.00",
  reason_codes: ["INVENTORY_SHORTAGE", "NO_FULLY_FEASIBLE_ADMISSIBLE_ACTION_ESCALATED"],
  team_escalation_state: "LEGACY_ESCALATION_REQUIRES_RECONCILIATION",
  open_team_escalation: null,
};

const OPEN_ESC = {
  escalation_id: "esc-snk-004",
  status: "OPEN",
  submitting_manager_id: "simulated:demo.pricing.manager",
  escalation_reason: "Margin and shortage risk escalated to director.",
  created_at: "2026-11-29T10:00:00Z",
};

const SNK_004: DecisionRecContext = {
  ...SNK_004_LEGACY,
  team_escalation_state: "OPEN_TEAM_REVIEW",
  open_team_escalation: OPEN_ESC,
};

function makeIdentity(role: string, categories: string[] | null, permissions: string[]): IdentityState {
  return {
    status: role === "pricing_manager" || role === "category_director" ? "ready" : "insufficient_scope",
    principal: {
      actor_id: `simulated:test.${role}`,
      role,
      allowed_categories: categories,
      simulated: true,
      auth_mode: "demo",
      available_demo_principals: ["demo.category.director", "demo.employee", "demo.pricing.manager", "demo.viewer"],
      permissions,
    },
    errorMessage: null,
    malformedFields: [],
    demoSwitchingAllowed: true,
    availableDemoPrincipals: ["demo.category.director", "demo.employee", "demo.pricing.manager", "demo.viewer"],
    demoUnavailableReason: null,
  };
}

test("7C-1: zero financial impact is labelled Financially neutral and separated from feasibility", () => {
  const fin = deriveFinancialDisplay(SNK_004);
  assert.equal(fin.key, "NEUTRAL");
  assert.equal(fin.label, "Financially neutral");
  assert.equal(fin.rawBackendStatus, "FINANCIALLY_BENEFICIAL");
  assert.match(fin.note ?? "", /FINANCIALLY_BENEFICIAL/);

  const feas = deriveFeasibilityDisplay(SNK_004);
  assert.equal(feas.feasible, false);
  assert.equal(feas.label, "Operationally infeasible");
  assert.ok(feas.reasonCodes.includes("INVENTORY_SHORTAGE"));

  const pos = deriveFinancialDisplay({ financial_status: "FINANCIALLY_BENEFICIAL", net_contribution_low: "12.50", net_contribution_high: "20.00" });
  assert.equal(pos.label, "Financially beneficial");
  const neg = deriveFinancialDisplay({ financial_status: "FINANCIALLY_UNFAVORABLE", net_contribution_low: "-5.00", net_contribution_high: "-3.00" });
  assert.equal(neg.label, "Financially unfavorable");
  const insuff = deriveFinancialDisplay({ financial_status: "INSUFFICIENT_FINANCIAL_EVIDENCE", net_contribution_low: "0.00", net_contribution_high: "0.00" });
  assert.equal(insuff.label, "Insufficient financial evidence");
});

test("7C-1: display statuses distinguish Pending Manager vs Awaiting Director vs Legacy vs terminals", () => {
  assert.equal(deriveDisplayStatus({ status: "PENDING", escalation_required: false }).label, "Pending Manager Decision");
  assert.equal(deriveDisplayStatus({ status: "PENDING", escalation_required: true, team_escalation_state: "OPEN_TEAM_REVIEW" }).label, "Awaiting Category Director Review");
  assert.equal(deriveDisplayStatus({ status: "PENDING", escalation_required: true, team_escalation_state: "LEGACY_ESCALATION_REQUIRES_RECONCILIATION" }).label, "Legacy escalation — requires reconciliation");
  assert.equal(deriveDisplayStatus({ status: "APPROVED", escalation_required: true }).label, "Approved");
  assert.equal(deriveDisplayStatus({ status: "REJECTED", escalation_required: false }).label, "Rejected");
  assert.equal(deriveDisplayStatus({ status: "EXPIRED", escalation_required: false }).label, "Expired");
  assert.equal(deriveDisplayStatus({ status: "SUPERSEDED", escalation_required: false }).label, "Superseded");
});

test("7C-3: OPEN Team Review hides Decisions controls for Director; Legacy blocks without fabricating record", () => {
  const director = makeIdentity("category_director", null, ["approve_recommendation", "reject_recommendation", "escalate_recommendation", "review_escalated"]);
  const openDir = deriveDecisionActionEligibility({
    rec: SNK_004,
    identityState: director,
    riskAcknowledged: true,
    reasonValid: true,
    busy: false,
  });
  assert.equal(openDir.displayStatus.label, "Awaiting Category Director Review");
  assert.equal(openDir.approvalAuthority, "Director");
  assert.equal(openDir.showEscalate, false);
  assert.equal(openDir.showDecisionControls, false);
  assert.equal(openDir.showDecisionReasonForm, false);
  assert.equal(openDir.showTeamReviewLink, true);
  assert.ok(openDir.blockingReasons.some((m) => /exclusively inside Team Review/i.test(m)));

  const legacyDir = deriveDecisionActionEligibility({
    rec: SNK_004_LEGACY,
    identityState: director,
    riskAcknowledged: true,
    reasonValid: true,
    busy: false,
  });
  assert.equal(legacyDir.displayStatus.label, "Legacy escalation — requires reconciliation");
  assert.equal(legacyDir.showDecisionControls, false);
  assert.equal(legacyDir.showDecisionReasonForm, false);
  assert.equal(legacyDir.showEscalate, false);
  assert.equal(legacyDir.showTeamReviewLink, false);
  assert.ok(legacyDir.blockingReasons.some((m) => /LEGACY_ESCALATION_REQUIRES_RECONCILIATION/.test(m)));
});

test("7C-1: Pricing Manager cannot approve escalated SNK-004 and cannot duplicate open escalation", () => {
  const manager = makeIdentity("pricing_manager", null, ["approve_recommendation", "reject_recommendation", "escalate_recommendation"]);
  const eligEscalated = deriveDecisionActionEligibility({
    rec: SNK_004,
    identityState: manager,
    riskAcknowledged: true,
    reasonValid: true,
    busy: false,
  });
  assert.equal(eligEscalated.canApprove, false);
  assert.equal(eligEscalated.showDecisionControls, false);
  assert.equal(eligEscalated.showDecisionReasonForm, false);
  assert.equal(eligEscalated.showEscalate, false);
  assert.equal(eligEscalated.showTeamReviewLink, true);
  assert.ok(eligEscalated.blockingReasons.some((m) => /Pricing Manager cannot take another decision/i.test(m)));

  const nonEsc = { ...SNK_004, escalation_required: false, team_escalation_state: "NONE" as const, open_team_escalation: null };
  const eligFresh = deriveDecisionActionEligibility({
    rec: nonEsc,
    identityState: manager,
    riskAcknowledged: false,
    reasonValid: false,
    busy: false,
  });
  assert.equal(eligFresh.showDecisionControls, true);
  assert.equal(eligFresh.showDecisionReasonForm, true);
  assert.equal(eligFresh.showEscalate, true);

  const eligOpenEsc = deriveDecisionActionEligibility({
    rec: nonEsc,
    identityState: manager,
    openEscalation: { escalation_id: "esc-1", status: "OPEN", submitting_manager_id: "simulated:mgr" },
    riskAcknowledged: false,
    reasonValid: false,
    busy: false,
  });
  assert.equal(eligOpenEsc.showEscalate, false);
});

test("7C-1: Employee and Viewer never see decision or escalation actions", () => {
  const employee = makeIdentity("employee_contributor", ["snacks"], ["save_draft", "submit_observation", "view_own_submissions"]);
  const eElig = deriveDecisionActionEligibility({
    rec: SNK_004,
    identityState: employee,
    riskAcknowledged: true,
    reasonValid: true,
    busy: false,
  });
  assert.equal(eElig.showDecisionControls, false);
  assert.equal(eElig.showDecisionReasonForm, false);
  assert.equal(eElig.showEscalate, false);
  assert.equal(eElig.showSubmissionsLink, true);
  assert.equal(eElig.canApprove, false);

  const viewer = makeIdentity("viewer", null, ["view_data"]);
  const vElig = deriveDecisionActionEligibility({
    rec: SNK_004,
    identityState: viewer,
    riskAcknowledged: true,
    reasonValid: true,
    busy: false,
  });
  assert.equal(vElig.showDecisionControls, false);
  assert.equal(vElig.showDecisionReasonForm, false);
  assert.equal(vElig.showEscalate, false);
  assert.equal(vElig.canApprove, false);
  assert.equal(vElig.canReject, false);
});

test("8A-0: manual-intake recommendation awaits manager escalation without falsely flagging legacy reconciliation", () => {
  const manualRec = {
    ...SNK_004,
    world_version: "manual-intake",
    reason_codes: ["MANUAL_SUBMISSION_INTAKE", "REQUIRES_FULL_POLICY_EVALUATION"],
    financial_status: "INSUFFICIENT_FINANCIAL_EVIDENCE",
    escalation_required: true,
    team_escalation_state: "LEGACY_ESCALATION_REQUIRES_RECONCILIATION" as const,
    open_team_escalation: null,
  };
  const manager = makeIdentity("pricing_manager", null, ["approve_recommendation", "reject_recommendation", "escalate_recommendation"]);
  const mElig = deriveDecisionActionEligibility({
    rec: manualRec,
    identityState: manager,
    riskAcknowledged: false,
    reasonValid: false,
    busy: false,
  });
  assert.equal(mElig.displayStatus.key, "PENDING_ESCALATION");
  assert.equal(mElig.showDecisionControls, false);
  assert.equal(mElig.showEscalate, true);

  const director = makeIdentity("category_director", null, ["approve_recommendation", "reject_recommendation", "escalate_recommendation", "review_escalated"]);
  const dElig = deriveDecisionActionEligibility({
    rec: manualRec,
    identityState: director,
    riskAcknowledged: false,
    reasonValid: false,
    busy: false,
  });
  assert.equal(dElig.showEscalate, false);
  assert.equal(dElig.showDecisionControls, false);
});
