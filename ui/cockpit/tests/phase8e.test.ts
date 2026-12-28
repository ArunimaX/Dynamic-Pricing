import assert from "node:assert/strict";
import { test } from "node:test";

import { normalizeClassification } from "../src/lib/dataClassification.ts";

test("UI-10 (1): supports every authoritative backend classification value", () => {
  assert.equal(normalizeClassification({ classification: "ESTIMATE" }).label, "Estimate");
  assert.equal(normalizeClassification({ classification: "ESTIMATE" }).origin, "unknown");
  assert.equal(normalizeClassification({ classification: "ESTIMATE" }).valueNature, "estimate");

  const sm = normalizeClassification({ classification: "SYNTHETIC_MASTER" });
  assert.equal(sm.origin, "synthetic");
  assert.equal(sm.valueNature, "observed");
  assert.equal(sm.label, "Synthetic master");

  const sf = normalizeClassification({ classification: "SYNTHETIC_FEED" });
  assert.equal(sf.origin, "synthetic");
  assert.equal(sf.valueNature, "observed");

  const lf = normalizeClassification({ classification: "LOCAL_FILE" });
  assert.equal(lf.origin, "local_file");
  assert.equal(lf.valueNature, "observed");

  const obs = normalizeClassification({ classification: "OBSERVED" });
  assert.equal(obs.origin, "unknown"); // must NOT assume production from OBSERVED alone
  assert.equal(obs.valueNature, "observed");

  const asm = normalizeClassification({ classification: "ASSUMPTION" });
  assert.equal(asm.valueNature, "assumption");
  assert.equal(asm.origin, "unknown");

  const sim = normalizeClassification({ classification: "SIMULATED_ACTUAL" });
  assert.equal(sim.origin, "simulated");
  assert.equal(sim.valueNature, "observed_in_simulation");

  const hist = normalizeClassification({ classification: "HISTORICAL_ACTUAL" });
  assert.equal(hist.origin, "historical");
  assert.equal(hist.freshness, "historical");
});

test("UI-10 (2): missing classification returns honest Origin unknown", () => {
  for (const val of [null, undefined, "", "   "]) {
    const res = normalizeClassification({ classification: val });
    assert.equal(res.isUnknown, true);
    assert.equal(res.origin, "unknown");
    assert.equal(res.valueNature, "unknown");
    assert.equal(res.label, "Origin unknown");
    assert.equal(res.tone, "neutral");
  }
});

test("UI-10 (3): unrecognized classification value stays explicitly unknown", () => {
  const res = normalizeClassification({ classification: "CUSTOM_VENDOR_X" });
  assert.equal(res.isUnknown, true);
  assert.equal(res.origin, "unknown");
  assert.match(res.label, /Unrecognized \(CUSTOM_VENDOR_X\)/);
});

test("UI-10 (4): malformed non-string classification fails safely with warning tone", () => {
  const res = normalizeClassification({ classification: { nested: true } });
  assert.equal(res.isMalformed, true);
  assert.equal(res.isUnknown, true);
  assert.equal(res.tone, "warning");
  assert.equal(res.label, "Invalid classification");
});

test("UI-10 (5): contradictory metadata flags conflict instead of picking stronger claim", () => {
  const originConflict = normalizeClassification({
    classification: "SYNTHETIC_FEED",
    explicitOrigin: "real_world",
  });
  assert.equal(originConflict.isContradictory, true);
  assert.equal(originConflict.origin, "unknown");
  assert.equal(originConflict.tone, "warning");

  const flagConflict = normalizeClassification({
    classification: "OBSERVED",
    estimationFlag: "ESTIMATE",
  });
  assert.equal(flagConflict.isContradictory, true);
  assert.equal(flagConflict.valueNature, "estimate");
  assert.equal(flagConflict.tone, "warning");
});

test("UI-10 (6): real-world origin with forecast value nature keeps dimensions independent", () => {
  const res = normalizeClassification({
    classification: "ESTIMATE",
    explicitOrigin: "real_world",
    explicitValueNature: "forecast",
    estimationFlag: "ESTIMATE",
    timestamp: "2026-11-29",
  });
  assert.equal(res.origin, "real_world");
  assert.equal(res.valueNature, "forecast");
  assert.equal(res.freshness, "current");
  assert.equal(res.isContradictory, false);
  assert.equal(res.label, "Forecast (estimate)");
});

test("UI-10 (7): simulated origin with observed-in-simulation stays distinct from production", () => {
  const res = normalizeClassification({
    classification: "SIMULATED_ACTUAL",
    sourceRef: "mockworld-seed-42",
  });
  assert.equal(res.origin, "simulated");
  assert.equal(res.valueNature, "observed_in_simulation");
  assert.match(res.description, /Simulated environment/);
  assert.match(res.description, /Observed in simulation/);
  assert.doesNotMatch(res.description, /Real-world source/);
});

test("UI-10 (8): derived calculation retains derivation explanation and conservative nature", () => {
  const res = normalizeClassification({
    isDerived: true,
    derivationNote: "Client count of loaded rows grouped by risk_classification",
  });
  assert.equal(res.valueNature, "derived");
  assert.equal(res.label, "Derived");
  assert.match(res.description, /Client count of loaded rows/);
});

test("UI-10 (9): stale metadata sets warning tone and appends stale marker", () => {
  const res = normalizeClassification({
    classification: "ESTIMATE",
    isStale: true,
  });
  assert.equal(res.freshness, "stale");
  assert.equal(res.isStale, true);
  assert.equal(res.tone, "warning");
  assert.equal(res.label, "Estimate · stale");
});

test("UI-10 (10): estimation_flag=ESTIMATE alone labels value as Estimate without inferring origin", () => {
  const res = normalizeClassification({
    estimationFlag: "ESTIMATE",
    sourceRef: "model demand_v2",
  });
  assert.equal(res.origin, "unknown");
  assert.equal(res.valueNature, "estimate");
  assert.equal(res.label, "Estimate");
  assert.match(res.description, /Estimation flag: ESTIMATE/);
});

test("UI-10 (11): historical snapshot sets historical freshness independently of origin", () => {
  const res = normalizeClassification({
    classification: null,
    isHistoricalSnapshot: true,
    sourceRef: "GET /api/audit",
  });
  assert.equal(res.origin, "unknown");
  assert.equal(res.freshness, "historical");
  assert.equal(res.label, "Origin unknown");
  assert.match(res.description, /Freshness: Historical snapshot/);
});

test("UI-10 (12): v1/v2 estimate classification never invents missing origin", () => {
  const v1 = normalizeClassification({
    classification: "ESTIMATE",
    isHistoricalSnapshot: true,
    sourceRef: "provenance v1.0",
  });
  assert.equal(v1.origin, "unknown");
  assert.equal(v1.valueNature, "estimate");
  assert.equal(v1.freshness, "historical");
});
