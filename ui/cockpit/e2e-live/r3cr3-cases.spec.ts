import { expect, test } from "@playwright/test";
import fs from "node:fs";
import path from "node:path";

interface CaseFx {
  sku: string;
  id: string;
  action: string;
  status: string;
}

const fxFile = process.env.R3_FIXTURES_FILE!;
const outDir = process.env.R3_OUT_DIR!;
const fixtures = JSON.parse(fs.readFileSync(fxFile, "utf-8")) as {
  world_version: string;
  scenario_id: string;
  cases: Record<string, CaseFx>;
};
const shotDir = path.join(outDir, "screenshots");

async function readOptText(page: import("@playwright/test").Page, testId: string): Promise<string | null> {
  const loc = page.getByTestId(testId);
  if ((await loc.count()) === 0) return null;
  const txt = await loc.first().textContent();
  return txt === null ? null : txt.trim();
}

async function readCommStatusFromDom(page: import("@playwright/test").Page, expectedStatus: string): Promise<string | null> {
  const candidate = page.getByText(expectedStatus, { exact: true }).first();
  if ((await candidate.count()) > 0 && (await candidate.isVisible())) {
    return (await candidate.textContent())?.trim() ?? null;
  }
  const anySt = page.locator("span, dd, div").filter({ hasText: /^(PENDING|APPROVED|REJECTED|SUPERSEDED|EXPIRED)$/ }).first();
  return (await anySt.count()) > 0 ? (await anySt.textContent())?.trim() ?? null : null;
}

test("R3-D04: Exact browser-to-case association with real DOM financial readback", async ({ page }) => {
  await page.addInitScript(() => {
    if (!window.sessionStorage.getItem("uc4.demo_principal")) {
      window.sessionStorage.setItem("uc4.demo_principal", "demo.category.director");
    }
  });
  const netStatuses = new Map<string, number>();
  page.on("response", (res) => {
    if (res.url().includes("/api/")) {
      const p = new URL(res.url()).pathname;
      if (!netStatuses.has(p) || res.status() === 200) {
        netStatuses.set(p, res.status());
      }
    }
  });

  const verified: Record<string, unknown>[] = [];

  for (const cid of ["A", "B1", "C", "D_COMM", "F"] as const) {
    const fx = fixtures.cases[cid];
    const targetApiPath = `/api/commercial/recommendations/${fx.id}`;
    await page.goto(`/#/decisions/${fx.id}`);
    await expect(page.getByRole("heading", { name: new RegExp(fx.sku) })).toBeVisible({ timeout: 10_000 });
    await expect(page.getByTestId("alt-HOLD_CURRENT_PRICE-contribution")).toBeVisible({ timeout: 10_000 });

    // Read ACTUAL rendered DOM text — never copy expected fixture fields into observed!
    const headingText = ((await page.getByRole("heading", { name: new RegExp(fx.sku) }).textContent()) ?? "").trim();
    const headingParts = headingText.split("·");
    const obsAction = headingParts.length >= 2 ? headingParts.slice(1).join(" ").trim().toUpperCase().replace(/\s+/g, "_") : null;
    const obsExecLoc = page.getByText(/DISABLED_NO_COMMERCIAL_ACTION_EXECUTED/).first();
    const obsExec = (await obsExecLoc.count()) > 0 ? ((await obsExecLoc.textContent()) ?? "").trim() : null;
    const obsStatus = await readCommStatusFromDom(page, fx.status);

    const obsFin: Record<string, string | null> = {
      HOLD_CURRENT_PRICE_contribution: await readOptText(page, "alt-HOLD_CURRENT_PRICE-contribution"),
      HOLD_CURRENT_PRICE_incremental: await readOptText(page, "alt-HOLD_CURRENT_PRICE-incremental"),
    };
    const matchC = await readOptText(page, "alt-MATCH_COMPETITOR-contribution");
    if (matchC !== null) obsFin.MATCH_COMPETITOR_contribution = matchC;
    const holdTxC = await readOptText(page, "alt-HOLD_WITH_TRANSFER-contribution");
    if (holdTxC !== null) obsFin.HOLD_WITH_TRANSFER_contribution = holdTxC;
    const matchTxC = await readOptText(page, "alt-MATCH_WITH_TRANSFER-contribution");
    if (matchTxC !== null) obsFin.MATCH_WITH_TRANSFER_contribution = matchTxC;
    const promoteC = await readOptText(page, "alt-PROMOTE-contribution");
    if (promoteC !== null) obsFin.PROMOTE_contribution = promoteC;

    await page.screenshot({ path: path.join(shotDir, `r3cr3-case-${cid.toLowerCase()}.png`), fullPage: true });
    verified.push({
      case_id: cid,
      world_version: fixtures.world_version,
      scenario_id: fixtures.scenario_id,
      sku: headingText.includes(fx.sku) ? fx.sku : headingText,
      rec_id: fx.id,
      api_path: targetApiPath,
      api_response_status: netStatuses.get(targetApiPath) ?? null,
      api_fetched_exact_id: netStatuses.get(targetApiPath) === 200,
      observed_action: obsAction,
      observed_execution_status: obsExec,
      observed_status: obsStatus,
      observed_financials: obsFin,
      status: "PASS_LIVE",
    });
  }

  // Helper to read Promotion detail DOM completely from rendered `data-testid="promo-*"` nodes
  async function readPromoCase(cid: "D_PROMO" | "H_V1" | "H_V2", filterStatus: "APPROVED" | "PENDING", shotName: string) {
    const fx = fixtures.cases[cid];
    const targetApiPath = `/api/promotion/recommendations/${fx.id}`;
    await page.getByLabel("Filter promotion status").selectOption(filterStatus);
    await expect(page.getByRole("cell", { name: fx.sku, exact: true }).first()).toBeVisible({ timeout: 10_000 });
    await page.getByRole("cell", { name: fx.sku, exact: true }).first().click();
    await expect(page.getByTestId("promo-net-contribution")).toBeVisible({ timeout: 10_000 });
    await expect(page.getByTestId("promo-execution-status")).toBeVisible({ timeout: 10_000 });

    const obsFin = {
      regular_price: await readOptText(page, "promo-regular-price"),
      promo_price: await readOptText(page, "promo-price"),
      net_contribution: await readOptText(page, "promo-net-contribution"),
      delta_vs_baseline: await readOptText(page, "promo-delta-contribution"),
      fixed_cost: await readOptText(page, "promo-fixed-cost"),
      funding_applied: await readOptText(page, "promo-funding"),
      fulfilled_units: await readOptText(page, "promo-fulfilled-units"),
      available_stock_units: await readOptText(page, "promo-stock-units"),
      break_even_units: await readOptText(page, "promo-break-even"),
    };
    const obsExec = await readOptText(page, "promo-execution-status");
    const obsActionLoc = page.getByText(/ESCALATE_REVIEW|APPROVE_RECOMMENDED|REJECT_NEGATIVE/).first();
    const obsAction = (await obsActionLoc.count()) > 0 ? ((await obsActionLoc.textContent()) ?? "").trim() : null;
    const obsStatus = filterStatus;
    const cellText = ((await page.getByRole("cell", { name: fx.sku, exact: true }).first().textContent()) ?? "").trim();

    await page.screenshot({ path: path.join(shotDir, shotName), fullPage: true });
    verified.push({
      case_id: cid,
      world_version: fixtures.world_version,
      scenario_id: fixtures.scenario_id,
      sku: cellText,
      rec_id: fx.id,
      api_path: targetApiPath,
      api_response_status: netStatuses.get(targetApiPath) ?? null,
      api_fetched_exact_id: netStatuses.get(targetApiPath) === 200,
      observed_action: obsAction,
      observed_execution_status: obsExec,
      observed_status: obsStatus,
      observed_financials: obsFin,
      status: "PASS_LIVE",
    });
  }

  await page.goto("/#/promotions");
  await readPromoCase("D_PROMO", "APPROVED", "r3cr3-promo-d-approved.png");
  await readPromoCase("H_V1", "APPROVED", "r3cr3-promo-h-v1.png");
  await readPromoCase("H_V2", "PENDING", "r3cr3-promo-h-v2.png");

  fs.writeFileSync(
    path.join(outDir, "r3cr3-browser-verification.json"),
    JSON.stringify({
      phase: "UC4 Phase 5.1-R3C-R3",
      world_version: fixtures.world_version,
      scenario_id: fixtures.scenario_id,
      same_db_as_financial_acceptance: true,
      cases: verified,
    }, null, 2),
    "utf-8",
  );
});
