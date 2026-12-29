import { expect, test } from "@playwright/test";
import { installMockApi, ME_DIRECTOR, ME_EMPLOYEE, ME_VIEWER } from "./fixtures";

const NOTIF_UNREAD_ID = "aaaaaaaa-aaaa-4aaa-8aaa-aaaaaaaaaaaa";
const NOTIF_READ_ID = "bbbbbbbb-bbbb-4bbb-8bbb-bbbbbbbbbbbb";
const NOTIF_ESC_ID = "cccccccc-cccc-4ccc-8ccc-cccccccccccc";
const SUB_ID = "dddddddd-dddd-4ddd-8ddd-dddddddddddd";
const ESC_ID = "eeeeeeee-eeee-4eee-8eee-eeeeeeeeeeee";

test.describe("Phase 8B Stage 2 — Workflow Notifications UI", () => {
  test("displays unread/read items, marks as read, persists across reload, and guards errors", async ({
    page,
  }) => {
    const readMap = new Map<string, string | null>([
      [NOTIF_UNREAD_ID, null],
      [NOTIF_READ_ID, "2026-12-28T10:00:00Z"],
    ]);
    let failNextRead = false;

    await installMockApi(page, { me: ME_EMPLOYEE });
    await page.route("**/api/workflow-notifications**", async (route) => {
      const req = route.request();
      const url = new URL(req.url());
      if (req.method() === "POST" && url.pathname.endsWith("/read")) {
        const nid = url.pathname.split("/").slice(-2, -1)[0];
        if (failNextRead) {
          failNextRead = false;
          await route.fulfill({
            status: 500,
            contentType: "application/json",
            body: JSON.stringify({ detail: "Temporary DB failure" }),
          });
          return;
        }
        const ts = readMap.get(nid) ?? "2026-12-29T09:00:00Z";
        readMap.set(nid, ts);
        await route.fulfill({
          status: 200,
          contentType: "application/json",
          body: JSON.stringify({
            notification_id: nid,
            recipient_role: null,
            recipient_actor_id: ME_EMPLOYEE.actor_id,
            category: "cooking_oils",
            event_type: "SUBMISSION_INFO_REQUESTED",
            target_type: "submission",
            target_id: SUB_ID,
            title: "Submission information requested: Sunflower Oil",
            detail: "Please confirm 1L pack size.",
            created_at: "2026-12-29T08:00:00Z",
            read_at: ts,
          }),
        });
        return;
      }

      const items = [
        {
          notification_id: NOTIF_UNREAD_ID,
          recipient_role: null,
          recipient_actor_id: ME_EMPLOYEE.actor_id,
          category: "cooking_oils",
          event_type: "SUBMISSION_INFO_REQUESTED",
          target_type: "submission",
          target_id: SUB_ID,
          title: "Submission information requested: Sunflower Oil",
          detail: "Please confirm 1L pack size.",
          created_at: "2026-12-29T08:00:00Z",
          read_at: readMap.get(NOTIF_UNREAD_ID) ?? null,
        },
        {
          notification_id: NOTIF_READ_ID,
          recipient_role: null,
          recipient_actor_id: ME_EMPLOYEE.actor_id,
          category: "cooking_oils",
          event_type: "SUBMISSION_ACCEPTED",
          target_type: "submission",
          target_id: SUB_ID,
          title: "Submission accepted: Previous note",
          detail: "Accepted by manager.",
          created_at: "2026-12-28T09:00:00Z",
          read_at: readMap.get(NOTIF_READ_ID) ?? null,
        },
      ];
      await route.fulfill({
        status: 200,
        contentType: "application/json",
        body: JSON.stringify({
          items,
          limit: 50,
          total: items.length,
          unread_count: items.filter((x) => !x.read_at).length,
        }),
      });
    });

    await page.goto("/#/notifications");
    const section = page.getByLabel("Workflow notifications");
    await expect(section).toBeVisible();
    await expect(page.getByTestId("workflow-unread-badge")).toHaveText("1 unread");

    const unreadRow = section.locator(`[data-notification-id="${NOTIF_UNREAD_ID}"]`);
    const readRow = section.locator(`[data-notification-id="${NOTIF_READ_ID}"]`);
    await expect(unreadRow).toHaveAttribute("data-read-state", "unread");
    await expect(readRow).toHaveAttribute("data-read-state", "read");
    await expect(unreadRow.getByRole("link", { name: /Open My Submissions/ })).toHaveAttribute(
      "href",
      "#/submissions",
    );

    // API failure keeps item unread and surfaces alert
    failNextRead = true;
    await unreadRow.getByRole("button", { name: "Mark as read" }).click();
    await expect(page.getByRole("alert").filter({ hasText: /Could not mark notification as read/ })).toBeVisible();
    await expect(unreadRow).toHaveAttribute("data-read-state", "unread");

    // Retry succeeds -> updates badge and read state
    await unreadRow.getByRole("button", { name: "Mark as read" }).click();
    await expect(unreadRow).toHaveAttribute("data-read-state", "read");
    await expect(page.getByTestId("workflow-unread-badge")).toHaveText("0 unread");

    // Unread tab shows empty caught-up state
    await section.getByRole("tab", { name: /Unread/ }).click();
    await expect(section.getByText("All caught up")).toBeVisible();

    // Reload confirms persistence from backend
    await page.reload();
    await expect(page.getByTestId("workflow-unread-badge")).toHaveText("0 unread");
    await expect(
      page.getByLabel("Workflow notifications").locator(`[data-notification-id="${NOTIF_UNREAD_ID}"]`),
    ).toHaveAttribute("data-read-state", "read");
  });

  test("enforces role-gated destination links for director", async ({ page }) => {
    await installMockApi(page, { me: ME_DIRECTOR });
    await page.route("**/api/workflow-notifications**", async (route) => {
      await route.fulfill({
        status: 200,
        contentType: "application/json",
        body: JSON.stringify({
          items: [
            {
              notification_id: NOTIF_ESC_ID,
              recipient_role: "category_director",
              recipient_actor_id: null,
              category: "cooking_oils",
              event_type: "RECOMMENDATION_ESCALATED",
              target_type: "team_escalation",
              target_id: ESC_ID,
              title: "Team review requested: OIL-001",
              detail: "Escalated for director sign-off.",
              created_at: "2026-12-29T08:30:00Z",
              read_at: null,
            },
          ],
          limit: 50,
          total: 1,
          unread_count: 1,
        }),
      });
    });

    await page.goto("/#/notifications");
    await expect(
      page.getByLabel("Workflow notifications").getByRole("link", { name: /Open Team Review/ }),
    ).toHaveAttribute("href", "#/team-review");
  });

  test("hides protected workflow links for viewer", async ({ page }) => {
    await installMockApi(page, { me: ME_VIEWER });
    await page.route("**/api/workflow-notifications**", async (route) => {
      await route.fulfill({
        status: 200,
        contentType: "application/json",
        body: JSON.stringify({
          items: [
            {
              notification_id: NOTIF_ESC_ID,
              recipient_role: "viewer",
              recipient_actor_id: null,
              category: null,
              event_type: "RECOMMENDATION_ESCALATED",
              target_type: "team_escalation",
              target_id: ESC_ID,
              title: "Team review requested: OIL-001",
              detail: "Read-only notice.",
              created_at: "2026-12-29T08:30:00Z",
              read_at: null,
            },
          ],
          limit: 50,
          total: 1,
          unread_count: 1,
        }),
      });
    });
    await page.goto("/#/notifications");
    await expect(page.getByLabel("Workflow notifications").getByText("Team review requested: OIL-001")).toBeVisible();
    await expect(
      page.getByLabel("Workflow notifications").getByRole("link", { name: /Open Team Review/ }),
    ).toHaveCount(0);
  });
});
