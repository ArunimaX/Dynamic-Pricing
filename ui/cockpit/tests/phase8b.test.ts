import assert from "node:assert/strict";
import { test } from "node:test";

import {
  deriveIdentityState,
  deriveWritePermissions,
  FAIL_CLOSED_IDENTITY_STATE,
  IDENTITY_MESSAGES,
  isDemoSwitchingAuthorized,
  parsePrincipalResponse,
  validateDemoPrincipalSelection,
} from "../src/lib/identityState.ts";
import {
  computePaginationMeta,
  createRequestSequencer,
} from "../src/lib/queuePagination.ts";

// ---------------------------------------------------------------------------
// UI-05 — Controlled demo identity selection contract tests (9 tests)
// ---------------------------------------------------------------------------

test("UI-05 (1): selector stays hidden when backend omits auth_mode and available_demo_principals", () => {
  // Exact current shape of GET /api/me in api/main.py
  const currentApiMe = {
    actor_id: "simulated:demo.pricing.manager",
    role: "pricing_manager",
    allowed_categories: null,
    simulated: true,
  };
  const state = deriveIdentityState({ loading: false, rawData: currentApiMe, error: null });
  assert.equal(state.status, "ready");
  assert.equal(state.demoSwitchingAllowed, false);
  assert.deepEqual(state.availableDemoPrincipals, []);
  assert.equal(state.demoUnavailableReason, IDENTITY_MESSAGES.demoContractMissing);
});

test("UI-05 (2): selector stays hidden on production identity (simulated: false)", () => {
  const prod = {
    actor_id: "real:alice@company.example",
    role: "pricing_manager",
    allowed_categories: null,
    simulated: false,
    auth_mode: "oidc",
    available_demo_principals: ["demo.pricing.manager"],
  };
  const gate = isDemoSwitchingAuthorized(prod);
  assert.equal(gate.allowed, false);
  assert.deepEqual(gate.principals, []);

  const state = deriveIdentityState({ loading: false, rawData: prod, error: null });
  assert.equal(state.demoSwitchingAllowed, false);
});

test("UI-05 (3): selector stays hidden when /api/me fails", () => {
  const state = deriveIdentityState({
    loading: false,
    rawData: null,
    error: "HTTP 403: denied",
    errorKind: "http",
  });
  assert.equal(state.status, "error");
  assert.equal(state.demoSwitchingAllowed, false);
  assert.deepEqual(state.availableDemoPrincipals, []);
});

test("UI-05 (4): authoritative demo contract enables only backend-listed principals", () => {
  const authoritativeDemo = {
    actor_id: "simulated:demo.pricing.manager",
    role: "pricing_manager",
    allowed_categories: null,
    simulated: true,
    auth_mode: "demo",
    available_demo_principals: [
      "demo.pricing.manager",
      "demo.category.director",
      "demo.oils.manager",
      "demo.viewer",
    ],
  };
  const state = deriveIdentityState({ loading: false, rawData: authoritativeDemo, error: null });
  assert.equal(state.demoSwitchingAllowed, true);
  assert.deepEqual(state.availableDemoPrincipals, [
    "demo.pricing.manager",
    "demo.category.director",
    "demo.oils.manager",
    "demo.viewer",
  ]);
  const ok = validateDemoPrincipalSelection("demo.category.director", state);
  assert.equal(ok.valid, true);
  assert.equal(ok.value, "demo.category.director");
});

test("UI-05 (5): arbitrary user-supplied principal strings are rejected", () => {
  const state = deriveIdentityState({
    loading: false,
    rawData: {
      actor_id: "simulated:demo.pricing.manager",
      role: "pricing_manager",
      allowed_categories: null,
      simulated: true,
      auth_mode: "demo",
      available_demo_principals: ["demo.pricing.manager", "demo.viewer"],
    },
    error: null,
  });
  const bad1 = validateDemoPrincipalSelection("admin.superuser", state);
  assert.equal(bad1.valid, false);
  assert.equal(bad1.value, null);

  const bad2 = validateDemoPrincipalSelection("   ", state);
  assert.equal(bad2.valid, false);

  const bad3 = validateDemoPrincipalSelection("demo.category.director", state);
  assert.equal(bad3.valid, false);
});

test("UI-05 (6): switching is blocked when demo contract is missing even for known demo names", () => {
  const state = deriveIdentityState({
    loading: false,
    rawData: {
      actor_id: "simulated:demo.pricing.manager",
      role: "pricing_manager",
      allowed_categories: null,
      simulated: true,
    },
    error: null,
  });
  const res = validateDemoPrincipalSelection("demo.category.director", state);
  assert.equal(res.valid, false);
  assert.equal(res.value, null);
});

test("UI-05 (7): failed switch / lost /api/me clears previous principal and disables writes", () => {
  const failedAfterSuccess = deriveIdentityState({
    loading: false,
    rawData: {
      actor_id: "simulated:demo.category.director",
      role: "category_director",
      allowed_categories: null,
      simulated: true,
    },
    error: "HTTP 403: unknown demo principal",
    errorKind: "http",
  });
  assert.equal(failedAfterSuccess.status, "error");
  assert.equal(failedAfterSuccess.principal, null);
  assert.equal(failedAfterSuccess.demoSwitchingAllowed, false);

  const perms = deriveWritePermissions(failedAfterSuccess, {
    category: "snacks",
    status: "PENDING",
    reasonValid: true,
  });
  assert.equal(perms.canApprove, false);
  assert.equal(perms.canReject, false);
});

test("UI-05 (8): stale responses from previous identity are ignored via request sequencer", () => {
  const seq = createRequestSequencer();
  const priorIdentityReq = seq.next();
  const nextIdentityReq = seq.next();
  assert.equal(seq.isCurrent(priorIdentityReq), false);
  assert.equal(seq.isCurrent(nextIdentityReq), true);
});

test("UI-05 (9): empty or non-string available_demo_principals fails closed", () => {
  const emptyList = isDemoSwitchingAuthorized({
    actor_id: "simulated:demo.pricing.manager",
    role: "pricing_manager",
    allowed_categories: null,
    simulated: true,
    auth_mode: "demo",
    available_demo_principals: [],
  });
  assert.equal(emptyList.allowed, false);

  const badEntries = isDemoSwitchingAuthorized({
    actor_id: "simulated:demo.pricing.manager",
    role: "pricing_manager",
    allowed_categories: null,
    simulated: true,
    auth_mode: "demo",
    available_demo_principals: ["demo.pricing.manager", 42],
  });
  assert.equal(badEntries.allowed, false);
});

// ---------------------------------------------------------------------------
// UI-06 — Fail-closed write protection tests (9 tests)
// ---------------------------------------------------------------------------

test("UI-06 (1): write controls are disabled while identity is loading", () => {
  const state = deriveIdentityState({ loading: true, rawData: null, error: null });
  assert.equal(state.status, "loading");
  const perms = deriveWritePermissions(state, {
    category: "snacks",
    status: "PENDING",
    reasonValid: true,
  });
  assert.equal(perms.canApprove, false);
  assert.equal(perms.canReject, false);
  assert.equal(perms.canEditReason, false);
  assert.equal(perms.userMessage, IDENTITY_MESSAGES.loading);
});

test("UI-06 (2): write controls are disabled when identity fetch fails", () => {
  const state = deriveIdentityState({
    loading: false,
    rawData: null,
    error: "Cannot reach API",
    errorKind: "network",
  });
  assert.equal(state.status, "error");
  const perms = deriveWritePermissions(state, {
    category: "snacks",
    status: "PENDING",
    reasonValid: true,
  });
  assert.equal(perms.canApprove, false);
  assert.equal(perms.canReject, false);
  assert.equal(perms.userMessage, IDENTITY_MESSAGES.error);
});

test("UI-06 (3): malformed /api/me payload fails closed", () => {
  const missingRole = parsePrincipalResponse({
    actor_id: "simulated:demo.pricing.manager",
    allowed_categories: null,
    simulated: true,
  });
  assert.equal(missingRole.valid, false);
  assert.deepEqual(missingRole.malformedFields, ["role"]);

  const badCategories = deriveIdentityState({
    loading: false,
    rawData: {
      actor_id: "simulated:demo.oils.manager",
      role: "pricing_manager",
      allowed_categories: "cooking_oils",
      simulated: true,
    },
    error: null,
  });
  assert.equal(badCategories.status, "error");
  assert.equal(badCategories.principal, null);
});

test("UI-06 (4): viewer role and out-of-scope category are blocked with insufficient_scope", () => {
  const viewerState = deriveIdentityState({
    loading: false,
    rawData: {
      actor_id: "simulated:demo.viewer",
      role: "viewer",
      allowed_categories: null,
      simulated: true,
    },
    error: null,
  });
  assert.equal(viewerState.status, "insufficient_scope");
  const viewerPerms = deriveWritePermissions(viewerState, {
    category: "cooking_oils",
    status: "PENDING",
    reasonValid: true,
  });
  assert.equal(viewerPerms.canApprove, false);
  assert.equal(viewerPerms.canReject, false);
  assert.equal(viewerPerms.blockReason, "role_denied");

  const oilsState = deriveIdentityState({
    loading: false,
    rawData: {
      actor_id: "simulated:demo.oils.manager",
      role: "pricing_manager",
      allowed_categories: ["cooking_oils"],
      simulated: true,
    },
    error: null,
  });
  const wrongCat = deriveWritePermissions(oilsState, {
    category: "beverages",
    status: "PENDING",
    reasonValid: true,
  });
  assert.equal(wrongCat.identityStatus, "insufficient_scope");
  assert.equal(wrongCat.canApprove, false);
  assert.equal(wrongCat.canReject, false);
  assert.equal(wrongCat.blockReason, "category_denied");

  // Missing category also fails closed for category-restricted principals
  const missingCat = deriveWritePermissions(oilsState, {
    category: null,
    status: "PENDING",
    reasonValid: true,
  });
  assert.equal(missingCat.canApprove, false);
  assert.equal(missingCat.blockReason, "category_denied");
});

test("UI-06 (5): valid role and category scope enable eligible controls", () => {
  const oilsState = deriveIdentityState({
    loading: false,
    rawData: {
      actor_id: "simulated:demo.oils.manager",
      role: "pricing_manager",
      allowed_categories: ["cooking_oils"],
      simulated: true,
    },
    error: null,
  });
  const perms = deriveWritePermissions(oilsState, {
    category: "cooking_oils",
    status: "PENDING",
    reasonValid: true,
    escalationRequired: false,
  });
  assert.equal(perms.identityStatus, "ready");
  assert.equal(perms.canApprove, true);
  assert.equal(perms.canReject, true);
  assert.equal(perms.canEditReason, true);
});

test("UI-06 (6): omitted identity state defaults to fail-closed fallback", () => {
  const perms = deriveWritePermissions(FAIL_CLOSED_IDENTITY_STATE, {
    category: "cooking_oils",
    status: "PENDING",
    reasonValid: true,
  });
  assert.equal(perms.identityStatus, "error");
  assert.equal(perms.canApprove, false);
  assert.equal(perms.canReject, false);
});

test("UI-06 (7): escalation, reason length, and risk acknowledgement remain enforced", () => {
  const mgrState = deriveIdentityState({
    loading: false,
    rawData: {
      actor_id: "simulated:demo.pricing.manager",
      role: "pricing_manager",
      allowed_categories: null,
      simulated: true,
    },
    error: null,
  });
  const escalated = deriveWritePermissions(mgrState, {
    category: "snacks",
    status: "PENDING",
    escalationRequired: true,
    reasonValid: true,
  });
  assert.equal(escalated.canApprove, false);
  assert.equal(escalated.canReject, true);
  assert.equal(escalated.needsDirectorForApproval, true);
  assert.equal(escalated.blockReason, "director_required");

  const dirState = deriveIdentityState({
    loading: false,
    rawData: {
      actor_id: "simulated:demo.category.director",
      role: "category_director",
      allowed_categories: null,
      simulated: true,
    },
    error: null,
  });
  const unacked = deriveWritePermissions(dirState, {
    category: "snacks",
    status: "PENDING",
    escalationRequired: true,
    requiresRiskAck: true,
    riskAcknowledged: false,
    reasonValid: true,
  });
  assert.equal(unacked.canApprove, false);
  assert.equal(unacked.blockReason, "risk_ack_required");

  const ackedNoReason = deriveWritePermissions(dirState, {
    category: "snacks",
    status: "PENDING",
    escalationRequired: true,
    requiresRiskAck: true,
    riskAcknowledged: true,
    reasonValid: false,
  });
  assert.equal(ackedNoReason.canApprove, false);
  assert.equal(ackedNoReason.canReject, false);
  assert.equal(ackedNoReason.blockReason, "reason_invalid");

  const fullyValid = deriveWritePermissions(dirState, {
    category: "snacks",
    status: "PENDING",
    escalationRequired: true,
    requiresRiskAck: true,
    riskAcknowledged: true,
    reasonValid: true,
  });
  assert.equal(fullyValid.canApprove, true);
  assert.equal(fullyValid.canReject, true);
});

test("UI-06 (8): terminal/approved/expired/non-approvable records stay protected", () => {
  const dirState = deriveIdentityState({
    loading: false,
    rawData: {
      actor_id: "simulated:demo.category.director",
      role: "category_director",
      allowed_categories: null,
      simulated: true,
    },
    error: null,
  });
  const approved = deriveWritePermissions(dirState, {
    category: "snacks",
    status: "APPROVED",
    reasonValid: true,
  });
  assert.equal(approved.canApprove, false);
  assert.equal(approved.canReject, false);
  assert.equal(approved.canEditReason, false);

  const expired = deriveWritePermissions(dirState, {
    category: "snacks",
    status: "PENDING",
    expired: true,
    reasonValid: true,
  });
  assert.equal(expired.canApprove, false);
  assert.equal(expired.canReject, false);

  const blocked = deriveWritePermissions(dirState, {
    category: "snacks",
    status: "PENDING",
    approvable: false,
    reasonValid: true,
  });
  assert.equal(blocked.canApprove, false);
  assert.equal(blocked.canReject, true);
});

test("UI-06 (9): identity loss on re-verification immediately disables subsequent writes", () => {
  const initialReady = deriveIdentityState({
    loading: false,
    rawData: {
      actor_id: "simulated:demo.category.director",
      role: "category_director",
      allowed_categories: null,
      simulated: true,
    },
    error: null,
  });
  assert.equal(initialReady.status, "ready");

  // During 401/403 re-verification (loading with rawData cleared)
  const rechecking = deriveIdentityState({
    loading: true,
    rawData: null,
    error: null,
  });
  assert.equal(
    deriveWritePermissions(rechecking, { category: "snacks", status: "PENDING", reasonValid: true })
      .canApprove,
    false,
  );

  // After 401/403 failure
  const failed = deriveIdentityState({
    loading: false,
    rawData: null,
    error: "HTTP 401: Unauthorized",
    errorKind: "http",
  });
  assert.equal(failed.status, "error");
  assert.equal(
    deriveWritePermissions(failed, { category: "snacks", status: "PENDING", reasonValid: true })
      .canApprove,
    false,
  );
  assert.equal(
    deriveWritePermissions(failed, { category: "snacks", status: "PENDING", reasonValid: true })
      .canReject,
    false,
  );
});

// ---------------------------------------------------------------------------
// Pagination metadata prerequisite check
// ---------------------------------------------------------------------------

test("Pagination prerequisite: unknown or stale total never renders 'Page X of Y'", () => {
  const unknown = computePaginationMeta({
    page: 2,
    pageSize: 5,
    itemCount: 5,
    knownTotal: null,
  });
  assert.equal(unknown.totalPages, null);
  assert.equal(unknown.label, "Page 2");
  assert.equal(unknown.rangeLabel, "Showing 6–10");

  const valid = computePaginationMeta({
    page: 1,
    pageSize: 5,
    itemCount: 5,
    knownTotal: 9,
  });
  assert.equal(valid.totalPages, 2);
  assert.equal(valid.label, "Page 1 of 2");
});
