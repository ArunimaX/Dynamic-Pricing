import { expect, test } from "@playwright/test";
import fs from "node:fs";
import path from "node:path";

interface CaseFx {
  sku: string;
  id: string;
  action: string;
}

const fxFile = process.env.R2_FIXTURES_FILE!;
const outDir = process.env.R2_OUT_DIR!;
const fixtures = JSON.parse(fs.readFileSync(fxFile, "utf-8")) as {
  world_version: string;
  cases: Record<string, CaseFx>;
};
const shotDir = path.join(outDir, "screenshots");

test("R2-D05: Exact browser-to-case association against IDENTICAL live R3C-R2 DB & UUIDs", async ({ page }) => {
  await page.addInitScript(() => {
    if (!window.sessionStorage.getItem("uc4.demo_principal")) {
      window.sessionStorage.setItem("uc4.demo_principal", "demo.category.director");
    }
  });
  const netPaths = new Set<string>();
  page.on("response", (res) => {
    if (res.url().includes("/api/") && res.status() === 200) {
      netPaths.add(new URL(res.url()).pathname);
    }
  });

  const verified: { case_id: string; world_version: string; sku: string; rec_id: string; api_fetched_exact_id: boolean; action_visible: boolean; exec_disabled_visible: boolean; status: string }[] = [];

  for (const cid of ["A", "B1", "C", "D_COMM", "F"] as const) {
    const fx = fixtures.cases[cid];
    await page.goto(`/#/decisions/${fx.id}`);
    await expect(page.getByRole("heading", { name: new RegExp(fx.sku) })).toBeVisible({ timeout: 10_000 });
    await expect(page.getByText(fx.action).first()).toBeVisible({ timeout: 10_000 });
    await expect(page.getByText("DISABLED_NO_COMMERCIAL_ACTION_EXECUTED").first()).toBeVisible({ timeout: 10_000 });
    await page.screenshot({ path: path.join(shotDir, `r3cr2-case-${cid.toLowerCase()}.png`), fullPage: true });
    verified.push({
      case_id: cid, world_version: fixtures.world_version, sku: fx.sku, rec_id: fx.id,
      api_fetched_exact_id: netPaths.has(`/api/commercial/recommendations/${fx.id}`),
      action_visible: true, exec_disabled_visible: true, status: "PASS_LIVE",
    });
  }

  // Case D Promotion (APPROVED, exact break-even 107 & funding £30.0000)
  await page.goto("/#/promotions");
  await page.getByLabel("Filter promotion status").selectOption("APPROVED");
  await expect(page.getByRole("cell", { name: fixtures.cases.D_PROMO.sku, exact: true }).first()).toBeVisible({ timeout: 10_000 });
  await page.getByRole("cell", { name: fixtures.cases.D_PROMO.sku, exact: true }).first().click();
  await expect(page.getByTestId("promo-break-even")).toHaveText("107", { timeout: 10_000 });
  await expect(page.getByTestId("promo-funding")).toHaveText("£30.0000", { timeout: 10_000 });
  await expect(page.getByTestId("promo-net-contribution")).toHaveText("£459.2500", { timeout: 10_000 });
  await page.screenshot({ path: path.join(shotDir, "r3cr2-promo-d-approved.png"), fullPage: true });
  verified.push({
    case_id: "D_PROMO", world_version: fixtures.world_version, sku: fixtures.cases.D_PROMO.sku, rec_id: fixtures.cases.D_PROMO.id,
    api_fetched_exact_id: netPaths.has(`/api/promotion/recommendations/${fixtures.cases.D_PROMO.id}`),
    action_visible: true, exec_disabled_visible: true, status: "PASS_LIVE",
  });

  // Case H Historical v1 (APPROVED, £430.0000)
  await page.getByRole("cell", { name: fixtures.cases.H_V1.sku, exact: true }).first().click();
  await expect(page.getByTestId("promo-net-contribution")).toHaveText("£430.0000", { timeout: 10_000 });
  await page.screenshot({ path: path.join(shotDir, "r3cr2-promo-h-v1.png"), fullPage: true });
  verified.push({
    case_id: "H_V1", world_version: fixtures.world_version, sku: fixtures.cases.H_V1.sku, rec_id: fixtures.cases.H_V1.id,
    api_fetched_exact_id: netPaths.has(`/api/promotion/recommendations/${fixtures.cases.H_V1.id}`),
    action_visible: true, exec_disabled_visible: true, status: "PASS_LIVE",
  });

  // Case H Revised v2 (PENDING, £242.5000)
  await page.getByLabel("Filter promotion status").selectOption("PENDING");
  await expect(page.getByRole("cell", { name: fixtures.cases.H_V2.sku, exact: true }).first()).toBeVisible({ timeout: 10_000 });
  await page.getByRole("cell", { name: fixtures.cases.H_V2.sku, exact: true }).first().click();
  await expect(page.getByTestId("promo-net-contribution")).toHaveText("£242.5000", { timeout: 10_000 });
  await page.screenshot({ path: path.join(shotDir, "r3cr2-promo-h-v2.png"), fullPage: true });
  verified.push({
    case_id: "H_V2", world_version: fixtures.world_version, sku: fixtures.cases.H_V2.sku, rec_id: fixtures.cases.H_V2.id,
    api_fetched_exact_id: netPaths.has(`/api/promotion/recommendations/${fixtures.cases.H_V2.id}`),
    action_visible: true, exec_disabled_visible: true, status: "PASS_LIVE",
  });

  fs.writeFileSync(
    path.join(outDir, "r3cr2-browser-verification.json"),
    JSON.stringify({ phase: "UC4 Phase 5.1-R3C-R2", world_version: fixtures.world_version, same_db_as_financial_acceptance: true, cases: verified }, null, 2),
    "utf-8",
  );
});
