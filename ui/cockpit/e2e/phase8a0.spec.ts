import { expect, test, type Route } from "@playwright/test";
import { ME_EMPLOYEE, ME_OILS_MANAGER, ME_VIEWER, installMockApi } from "./fixtures";

const SUB_ID = "11111111-2222-4333-8444-555555555555";

async function fulfillJson(route: Route, body: unknown, status = 200) {
  await route.fulfill({
    status,
    contentType: "application/json",
    body: JSON.stringify(body),
  });
}

test.describe("Phase 8A-0 draft lifecycle, routing, and review queue", () => {
  test("creates, edits, saves existing draft, handles 409 conflict, and shows server routing", async ({ page }) => {
    let draft: Record<string, unknown> | null = null;
    let forceConflictOnce = false;
    let patchCalls = 0;

    const empMe = {
      ...ME_EMPLOYEE,
      auth_mode: "demo",
      available_demo_principals: [
        "demo.category.director",
        "demo.employee",
        "demo.oils.manager",
        "demo.pricing.manager",
        "demo.viewer",
      ],
      org_hierarchy: {
        approval_authority_level: "NONE",
        managed_categories: [],
        responsible_manager_by_category: {
          cooking_oils: "simulated:demo.oils.manager",
          snacks: "simulated:demo.pricing.manager",
        },
        authorizing_director_by_category: {
          cooking_oils: "simulated:demo.category.director",
          snacks: "simulated:demo.category.director",
        },
      },
    };

    await installMockApi(page, { me: empMe });
    await page.route("**/api/submissions/**", async (route) => {
      const req = route.request();
      const url = new URL(req.url());
      const p = url.pathname;
      const method = req.method().toUpperCase();

      if (p === "/api/submissions/mine" && method === "GET") {
        await fulfillJson(route, { items: draft ? [draft] : [], limit: 50, offset: 0, total: draft ? 1 : 0 });
        return;
      }
      if (p === "/api/submissions/drafts" && method === "POST") {
        const body = req.postDataJSON() as Record<string, unknown>;
        draft = {
          submission_id: SUB_ID,
          author_id: "simulated:demo.employee",
          author_role: "employee_contributor",
          status: "DRAFT",
          assigned_manager_id: null,
          expected_manager_id: body.category === "cooking_oils" ? "simulated:demo.oils.manager" : "simulated:demo.pricing.manager",
          authorizing_director_id: "simulated:demo.category.director",
          linked_recommendation_id: null,
          decision_reason: null,
          version: 1,
          created_at: "2026-12-28T10:00:00Z",
          submitted_at: null,
          updated_at: "2026-12-28T10:00:00Z",
          evidence_refs: body.evidence_refs ?? [],
          reason_for_attention: body.reason_for_attention ?? "",
          comments: [],
          transitions: [],
          ...body,
        };
        await fulfillJson(route, draft, 201);
        return;
      }
      if (p === `/api/submissions/${SUB_ID}` && method === "GET") {
        await fulfillJson(route, draft);
        return;
      }
      if (p === `/api/submissions/${SUB_ID}` && method === "PATCH") {
        patchCalls += 1;
        if (forceConflictOnce) {
          forceConflictOnce = false;
          draft = { ...draft, version: 3, title: "Updated elsewhere v3", updated_at: "2026-12-28T10:05:00Z" };
          await fulfillJson(
            route,
            { detail: { message: "stale submission version: expected 2, current is 3", reason_codes: ["STALE_VERSION"] } },
            409,
          );
          return;
        }
        const body = req.postDataJSON() as Record<string, unknown>;
        expect(body.expected_version).toBe((draft as Record<string, unknown>).version);
        draft = {
          ...draft,
          ...body,
          expected_version: undefined,
          version: Number((draft as Record<string, unknown>).version) + 1,
          updated_at: "2026-12-28T10:02:00Z",
        };
        await fulfillJson(route, draft);
        return;
      }
      await route.fallback();
    });

    await page.goto("/#/submissions");

    // Verify server-controlled routing updates when category changes
    await expect(page.getByText("Server-controlled review routing (cooking_oils)")).toBeVisible();
    await expect(page.getByText("simulated:demo.oils.manager")).toBeVisible();
    await page.getByLabel("Category").selectOption("snacks");
    await expect(page.getByText("Server-controlled review routing (snacks)")).toBeVisible();
    await expect(page.getByText("simulated:demo.pricing.manager")).toBeVisible();
    await page.getByLabel("Category").selectOption("cooking_oils");

    // Create draft v1
    await page.getByLabel("Title").fill("Oil shelf price change");
    await page.getByLabel("Observation / Description").fill("Rival lowered sunflower oil price across nearby stores.");
    await page.getByRole("button", { name: "Save Draft" }).click();
    await expect(page.getByRole("status").filter({ hasText: /Saved draft \(v1\)/ })).toBeVisible();
    await expect(page.getByText(/Editing Draft \(11111111 · v1\)/)).toBeVisible();

    // Edit existing draft -> Save Changes (PATCH v1 -> v2)
    await page.getByLabel("Title").fill("Oil shelf price change revised");
    await expect(page.getByText("Unsaved changes")).toBeVisible();
    await page.getByRole("button", { name: "Save Changes" }).click();
    await expect(page.getByRole("status").filter({ hasText: /Saved draft \(v2\)/ })).toBeVisible();
    expect(patchCalls).toBe(1);

    // Reload page and verify persisted draft reappears and loads into editor on click
    await page.reload();
    await expect(page.getByText("Oil shelf price change revised")).toBeVisible();
    await page.getByRole("button", { name: /Oil shelf price change revised/ }).click();
    await expect(page.getByText(/Editing Draft \(11111111 · v2\)/)).toBeVisible();

    // Simulate HTTP 409 stale-version conflict and recover with Reload latest version
    forceConflictOnce = true;
    await page.getByLabel("Title").fill("Conflicting local edit");
    await page.getByRole("button", { name: "Save Changes" }).click();
    await expect(page.getByRole("alert").filter({ hasText: /Conflict detected/ })).toBeVisible();
    await page.getByRole("button", { name: "Reload latest version" }).click();
    await expect(page.getByText(/Editing Draft \(11111111 · v3\)/)).toBeVisible();
    await expect(page.getByLabel("Title")).toHaveValue("Updated elsewhere v3");
  });

  test("Review Queue shows rich metadata and assigned manager; Viewer cannot see employee drafts", async ({ page }) => {
    const sub = {
      submission_id: SUB_ID,
      author_id: "simulated:demo.employee",
      author_role: "employee_contributor",
      title: "Cooking oil rival promo",
      description: "Observed promo end-cap with deep discount on cooking oil.",
      submission_type: "COMPETITOR_PRICE_OBSERVATION",
      sku: "OIL-001",
      category: "cooking_oils",
      store_id: "ST-M01",
      priority: "HIGH",
      reason_for_attention: "Key value item",
      evidence_refs: ["flyer-w48"],
      status: "SUBMITTED",
      assigned_manager_id: "simulated:demo.oils.manager",
      expected_manager_id: "simulated:demo.oils.manager",
      authorizing_director_id: "simulated:demo.category.director",
      linked_recommendation_id: null,
      decision_reason: null,
      version: 2,
      created_at: "2026-12-28T09:00:00Z",
      submitted_at: "2026-12-28T09:30:00Z",
      updated_at: "2026-12-28T09:30:00Z",
      comments: [],
      transitions: [],
    };

    await installMockApi(page, { me: ME_OILS_MANAGER });
    await page.route("**/api/submissions", async (route) => {
      await fulfillJson(route, { items: [sub], limit: 50, offset: 0, total: 1 });
    });
    await page.route(`**/api/submissions/${SUB_ID}`, async (route) => {
      await fulfillJson(route, sub);
    });

    await page.goto("/#/review-queue");
    await expect(page.getByText("Scope: cooking_oils")).toBeVisible();
    await expect(page.getByText("11111111")).toBeVisible();
    await expect(page.getByText(/Assigned: simulated:demo\.oils\.manager/)).toBeVisible();
    await expect(page.getByText(/OIL-001/)).toBeVisible();

    // Viewer must see permission gate, not private submissions
    await page.unrouteAll({ behavior: "ignoreErrors" });
    await installMockApi(page, { me: ME_VIEWER });
    await page.goto("/#/submissions");
    await page.reload();
    await expect(page.getByText(/does not have permission to create or submit employee observations/)).toBeVisible();
    await expect(page.getByText("Cooking oil rival promo")).toHaveCount(0);
  });
});
