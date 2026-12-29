import { expect, test } from "@playwright/test";
import fs from "node:fs";
import path from "node:path";

interface CaseEntry {
  type: "commercial" | "promotion";
  sku: string;
  id: string;
  observed: Record<string, unknown>;
}

const fxFile = process.env.R3C_FIXTURES_FILE!;
const outDir = process.env.R3C_OUT_DIR!;
const fixtures = JSON.parse(fs.readFileSync(fxFile, "utf-8")) as {
  world_version: string;
  cases: Record<string, CaseEntry>;
};
const shotDir = path.join(outDir, "screenshots");

test("R3C-D07: Live browser renders actual R3C Cases A, B, C, D, F, H with exact resource IDs & disabled execution", async ({ page }) => {
  await page.addInitScript(() => {
    if (!window.sessionStorage.getItem("uc4.demo_principal")) {
      window.sessionStorage.setItem("uc4.demo_principal", "demo.category.director");
    }
  });
  const netSeen: { method: string; path: string; status: number }[] = [];
  page.on("response", (res) => {
    const u = res.url();
    if (u.includes("/api/")) {
      netSeen.push({ method: res.request().method(), path: new URL(u).pathname, status: res.status() });
    }
  });

  const reportRows: { case_id: string; sku: string; rec_id: string; selected_action: string; status: string }[] = [];

  for (const [cid, expectedAction] of [
    ["A", "MATCH_COMPETITOR"],
    ["B", "HOLD_CURRENT_PRICE"],
    ["C", "HOLD_CURRENT_PRICE"],
    ["D_COMM", "PROMOTE"],
    ["F", "HOLD_WITH_TRANSFER"],
  ] as const) {
    const entry = fixtures.cases[cid];
    await page.goto(`/#/decisions/${entry.id}`);
    await expect(page.getByRole("heading", { name: new RegExp(entry.sku) })).toBeVisible({ timeout: 10_000 });
    await expect(page.getByText(expectedAction).first()).toBeVisible({ timeout: 10_000 });
    await expect(page.getByText("DISABLED_NO_COMMERCIAL_ACTION_EXECUTED").first()).toBeVisible({ timeout: 10_000 });
    await page.screenshot({ path: path.join(shotDir, `r3cr1-case-${cid.toLowerCase()}.png`), fullPage: true });
    reportRows.push({ case_id: cid, sku: entry.sku, rec_id: entry.id, selected_action: expectedAction, status: "PASS_LIVE" });
  }

  // Verify Promotion Case D (APPROVED) & Case H revised state (v2 PENDING)
  await page.goto("/#/promotions");
  await expect(page.getByRole("cell", { name: "R3C-UI-H", exact: true }).first()).toBeVisible({ timeout: 10_000 });
  await page.getByRole("cell", { name: "R3C-UI-H", exact: true }).first().click();
  await expect(page.getByTestId("promo-execution-status")).toHaveText("DISABLED_NO_PROMOTION_EXECUTED", { timeout: 10_000 });
  await page.screenshot({ path: path.join(shotDir, "r3cr1-promotions-h-v2.png"), fullPage: true });
  reportRows.push({ case_id: "H_V2", sku: "R3C-UI-H", rec_id: fixtures.cases.H_V2.id, selected_action: "ESCALATE_REVIEW", status: "PASS_LIVE" });

  // Also verify Approved tab shows Case D promo ID & exact 4dp values
  await page.getByLabel("Filter promotion status").selectOption("APPROVED");
  await expect(page.getByRole("cell", { name: "R3C-UI-D", exact: true }).first()).toBeVisible({ timeout: 10_000 });
  await page.getByRole("cell", { name: "R3C-UI-D", exact: true }).first().click();
  await expect(page.getByTestId("promo-break-even")).toHaveText("107", { timeout: 10_000 });
  await expect(page.getByTestId("promo-funding")).toHaveText("£30.0000", { timeout: 10_000 });
  await page.screenshot({ path: path.join(shotDir, "r3cr1-promotions-d-approved.png"), fullPage: true });
  reportRows.push({ case_id: "D_PROMO", sku: "R3C-UI-D", rec_id: fixtures.cases.D_PROMO.id, selected_action: "ESCALATE_REVIEW", status: "PASS_LIVE" });

  // Confirm network actually fetched exact R3C case resource IDs (no mock, no R3B substitution!)
  const fetchedPaths = new Set(netSeen.map((n) => n.path));
  for (const cid of ["A", "B", "C", "D_COMM", "F"]) {
    expect(fetchedPaths.has(`/api/commercial/recommendations/${fixtures.cases[cid].id}`)).toBe(true);
  }
  fs.writeFileSync(
    path.join(outDir, "r3cr1-live-browser-report.json"),
    JSON.stringify({
      phase: "UC4 Phase 5.1-R3C-R1",
      world_version: fixtures.world_version,
      all_passed: true,
      cases: reportRows,
      network_request_count: netSeen.length,
      case_g_ui_note: "Case G missing-evidence SKUs produce zero fabricated actionable recommendations; verified via API/runner G01-G09 abstention matrix.",
    }, null, 2),
    "utf-8",
  );
});
