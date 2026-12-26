import assert from "node:assert/strict";
import { test } from "node:test";

import {
  buildCommercialListQuery,
  computePaginationMeta,
  createRequestSequencer,
  filterLoadedPageItems,
  isClientPageFilteringActive,
} from "../src/lib/queuePagination.ts";
import {
  deriveSummaryViewState,
  parseCommercialSummary,
} from "../src/lib/summaryState.ts";
import {
  isValidUuid,
  parseDecisionRouteId,
  resolveTodoDestination,
} from "../src/lib/todoNavigation.ts";

// ---------------------------------------------------------------------------
// UI-02 — Decision queue pagination & search contract tests
// ---------------------------------------------------------------------------

test("UI-02: initial page query uses limit and offset 0", () => {
  const q = buildCommercialListQuery({
    page: 1,
    pageSize: 5,
    statusFilter: "all",
    searchMode: "page",
    searchQuery: "",
  });
  assert.deepEqual(q, { limit: 5, offset: 0 });
});

test("UI-02: moving to next page and back preserves offset math", () => {
  const p2 = buildCommercialListQuery({
    page: 2,
    pageSize: 5,
    statusFilter: "all",
    searchMode: "page",
    searchQuery: "",
  });
  assert.deepEqual(p2, { limit: 5, offset: 5 });

  const meta1 = computePaginationMeta({ page: 1, pageSize: 5, itemCount: 5, knownTotal: 9 });
  assert.equal(meta1.hasPrev, false);
  assert.equal(meta1.hasNext, true);
  assert.equal(meta1.totalPages, 2);
  assert.equal(meta1.label, "Page 1 of 2");
  assert.equal(meta1.rangeLabel, "Showing 1–5 of 9");

  const meta2 = computePaginationMeta({ page: 2, pageSize: 5, itemCount: 4, knownTotal: 9 });
  assert.equal(meta2.hasPrev, true);
  assert.equal(meta2.hasNext, false);
  assert.equal(meta2.label, "Page 2 of 2");
  assert.equal(meta2.rangeLabel, "Showing 6–9 of 9");
});

test("UI-02: status=PENDING and exact server sku are preserved across pages", () => {
  const q = buildCommercialListQuery({
    page: 2,
    pageSize: 10,
    statusFilter: "pending",
    searchMode: "sku_server",
    searchQuery: "  BEV-001  ",
  });
  assert.deepEqual(q, { limit: 10, offset: 10, status: "PENDING", sku: "BEV-001" });
});

test("UI-02: server SKU search reset to page 1 finds records outside initial page", () => {
  const reset = buildCommercialListQuery({
    page: 1,
    pageSize: 5,
    statusFilter: "all",
    searchMode: "sku_server",
    searchQuery: "BEV-001",
  });
  assert.equal(reset.offset, 0);
  assert.equal(reset.sku, "BEV-001");
  // Never emits unsupported backend params like `q` or `commodity_id`
  assert.deepEqual(Object.keys(reset).sort(), ["limit", "offset", "sku"]);
});

test("UI-02: rapid search changes protect against stale out-of-order responses", () => {
  const seq = createRequestSequencer();
  const r1 = seq.next();
  const r2 = seq.next();
  const r3 = seq.next();
  assert.equal(seq.isCurrent(r1), false);
  assert.equal(seq.isCurrent(r2), false);
  assert.equal(seq.isCurrent(r3), true);
});

test("UI-02: empty final page and missing pagination metadata handled honestly", () => {
  const emptyFinal = computePaginationMeta({
    page: 3,
    pageSize: 5,
    itemCount: 0,
    knownTotal: null,
  });
  assert.equal(emptyFinal.isEmptyFinalPage, true);
  assert.equal(emptyFinal.totalPages, null);
  assert.equal(emptyFinal.label, "Page 3");
  assert.equal(emptyFinal.hasPrev, true);
  assert.equal(emptyFinal.hasNext, false);
});

test("UI-02: page-level filtering handles whitespace, case differences, and flags client scope", () => {
  const items = [
    { rec: { id: "1" }, searchText: "SNK-004 POTATOES snacks", status: "PENDING", hasCommodity: true },
    { rec: { id: "2" }, searchText: "BEV-001 beverages", status: "PENDING", hasCommodity: false },
  ];
  const res = filterLoadedPageItems(items, {
    statusFilter: "pending",
    commodityFilter: "linked",
    searchMode: "page",
    searchQuery: "  potato  ",
  });
  assert.deepEqual(res, [{ id: "1" }]);
  assert.equal(
    isClientPageFilteringActive({
      statusFilter: "all",
      commodityFilter: "all",
      searchMode: "page",
      searchQuery: "  potato  ",
    }),
    true,
  );
  assert.equal(
    isClientPageFilteringActive({
      statusFilter: "pending",
      commodityFilter: "all",
      searchMode: "sku_server",
      searchQuery: "BEV-001",
    }),
    false,
  );
});

// ---------------------------------------------------------------------------
// UI-03 — Summary error, partial, stale, and legitimate zero states
// ---------------------------------------------------------------------------

test("UI-03: valid summary with nonzero counts returns available state", () => {
  const state = deriveSummaryViewState({
    loading: false,
    rawData: {
      by_status: { PENDING: 3, APPROVED: 1, SUPERSEDED: 5 },
      pending_escalations: 3,
      execution_status: "DISABLED_NO_COMMERCIAL_ACTION_EXECUTED",
      data_classification: "ESTIMATE",
    },
    error: null,
  });
  assert.equal(state.status, "available");
  assert.equal(state.isStale, false);
  assert.deepEqual(state.metrics, { pending: 3, total: 9, approved: 1, escalated: 3 });
});

test("UI-03: valid summary with zero pending returns empty_zero with explicit message", () => {
  const state = deriveSummaryViewState({
    loading: false,
    rawData: {
      by_status: { APPROVED: 2, SUPERSEDED: 1 },
      pending_escalations: 0,
    },
    error: null,
  });
  assert.equal(state.status, "empty_zero");
  assert.equal(state.message, "No pending decisions.");
  assert.deepEqual(state.metrics, { pending: 0, total: 3, approved: 2, escalated: 0 });
});

test("UI-03 REGRESSION: failed HTTP summary request NEVER renders 0 pending decisions", () => {
  const state = deriveSummaryViewState({
    loading: false,
    rawData: null,
    error: "HTTP 500 Internal Server Error",
    errorKind: "http",
  });
  assert.equal(state.status, "unavailable");
  assert.equal(state.message, "Decision summary unavailable.");
  assert.equal(state.metrics.pending, null);
  assert.equal(state.metrics.total, null);
  assert.equal(state.metrics.approved, null);
  assert.equal(state.metrics.escalated, null);
});

test("UI-03: network and timeout failures stay unavailable with friendly messages", () => {
  const net = deriveSummaryViewState({
    loading: false,
    rawData: null,
    error: "Cannot reach the API.",
    errorKind: "network",
  });
  assert.equal(net.status, "unavailable");
  assert.equal(net.errorMessage, "Unable to reach the decision summary service.");
  assert.equal(net.metrics.pending, null);

  const timeout = deriveSummaryViewState({
    loading: false,
    rawData: null,
    error: "Timed out",
    errorKind: "timeout",
  });
  assert.equal(timeout.status, "unavailable");
  assert.equal(timeout.errorMessage, "Request timed out while loading decision summary.");
  assert.equal(timeout.metrics.pending, null);
});

test("UI-03: malformed summary payloads never coerce invalid values to 0", () => {
  const badRoot = parseCommercialSummary("not-an-object");
  assert.equal(badRoot.valid, false);
  assert.equal(badRoot.pending, null);

  const badCounts = deriveSummaryViewState({
    loading: false,
    rawData: { by_status: { PENDING: "three" }, pending_escalations: -1 },
    error: null,
  });
  assert.equal(badCounts.status, "unavailable");
  assert.equal(badCounts.metrics.pending, null);
  assert.equal(badCounts.metrics.escalated, null);
});

test("UI-03: partial summary preserves valid fields and marks missing fields null", () => {
  const state = deriveSummaryViewState({
    loading: false,
    rawData: { by_status: { PENDING: 4, APPROVED: 1 }, pending_escalations: null },
    error: null,
  });
  assert.equal(state.status, "partial");
  assert.equal(state.message, "Some summary information could not be loaded.");
  assert.equal(state.metrics.pending, 4);
  assert.equal(state.metrics.total, 5);
  assert.equal(state.metrics.escalated, null);

  const listFailed = deriveSummaryViewState({
    loading: false,
    rawData: { by_status: { PENDING: 2 }, pending_escalations: 1 },
    error: null,
    listError: "Queue request failed",
  });
  assert.equal(listFailed.status, "partial");
  assert.equal(listFailed.metrics.pending, 2);
});

test("UI-03: refresh failure retains previously loaded data with explicit stale indicator", () => {
  const stale = deriveSummaryViewState({
    loading: false,
    rawData: { by_status: { PENDING: 3, APPROVED: 1 }, pending_escalations: 3 },
    error: "Cannot reach API",
    errorKind: "network",
  });
  assert.equal(stale.isStale, true);
  assert.equal(stale.message, "Showing previously loaded data. Refresh failed.");
  assert.equal(stale.metrics.pending, 3);

  // Retry succeeds -> stale cleared
  const recovered = deriveSummaryViewState({
    loading: false,
    rawData: { by_status: { PENDING: 2, APPROVED: 2 }, pending_escalations: 2 },
    error: null,
  });
  assert.equal(recovered.isStale, false);
  assert.equal(recovered.metrics.pending, 2);
});

// ---------------------------------------------------------------------------
// UI-04 — Record-specific To-do navigation tests
// ---------------------------------------------------------------------------

test("UI-04: three distinct Commercial To-do items route to their own record URLs", () => {
  const id1 = "edf4912f-ab07-4b8a-a7a3-94623b4dfb0f";
  const id2 = "7b8468ab-c52f-45bd-894d-045f41535338";
  const id3 = "235a21b4-75dd-4a82-b919-945e99896853";
  assert.equal(resolveTodoDestination("commercial", id1).href, `#/decisions/${id1}`);
  assert.equal(resolveTodoDestination("commercial", id2).href, `#/decisions/${id2}`);
  assert.equal(resolveTodoDestination("commercial", id3).href, `#/decisions/${id3}`);
});

test("UI-04: missing or invalid Commercial ID never links to an unrelated record", () => {
  for (const bad of ["", "   ", "not-a-uuid", null, undefined, 123]) {
    const dest = resolveTodoDestination("commercial", bad);
    assert.equal(dest.href, null);
    assert.equal(dest.supported, false);
    assert.ok(dest.unavailableReason);
  }
});

test("UI-04: unsupported modules never link to generic #/decisions", () => {
  const id = "f462b065-626d-44d1-be60-398b564bc630";
  for (const mod of ["commodity", "inventory", "competitive", "unknown"]) {
    const dest = resolveTodoDestination(mod, id);
    assert.equal(dest.href, null);
    assert.equal(dest.supported, false);
    assert.ok(dest.unavailableReason);
  }
});

test("UI-04: direct decision route parsing handles valid and malformed URLs", () => {
  const id = "edf4912f-ab07-4b8a-a7a3-94623b4dfb0f";
  assert.equal(isValidUuid(id), true);
  assert.equal(parseDecisionRouteId(`#/decisions/${id}`), id);
  assert.equal(parseDecisionRouteId("#/decisions/not-a-uuid"), null);
  assert.equal(parseDecisionRouteId("#/decisions"), null);
  assert.equal(parseDecisionRouteId("#/todo"), null);
});
