import assert from "node:assert/strict";
import test from "node:test";
import {
  computeUnreadWorkflowCount,
  formatWorkflowEventBadge,
  resolveWorkflowNotificationTarget,
} from "../src/lib/workflowNotifications.ts";

const VALID_REC_ID = "11111111-1111-4111-8111-111111111111";

test("resolveWorkflowNotificationTarget respects role permissions for submissions and escalations", () => {
  // Employee receives info request -> links to My Submissions, NOT Review Queue
  assert.deepEqual(
    resolveWorkflowNotificationTarget(
      { event_type: "SUBMISSION_INFO_REQUESTED", target_type: "submission", target_id: "sub-1" },
      ["view_data", "view_own_submissions"],
    ),
    { href: "#/submissions", label: "Open My Submissions" },
  );

  // Employee cannot open team review escalations
  assert.equal(
    resolveWorkflowNotificationTarget(
      { event_type: "RECOMMENDATION_ESCALATED", target_type: "team_escalation", target_id: "esc-1" },
      ["view_data", "view_own_submissions"],
    ),
    null,
  );

  // Manager receives employee response -> links to Review Queue
  assert.deepEqual(
    resolveWorkflowNotificationTarget(
      { event_type: "SUBMISSION_INFO_PROVIDED", target_type: "submission", target_id: "sub-1" },
      ["view_data", "view_team_submissions", "escalate_recommendation"],
    ),
    { href: "#/review-queue", label: "Open Review Queue" },
  );

  // Director receives escalation -> links to Team Review
  assert.deepEqual(
    resolveWorkflowNotificationTarget(
      { event_type: "RECOMMENDATION_ESCALATED", target_type: "team_escalation", target_id: "esc-1" },
      ["view_data", "review_escalated"],
    ),
    { href: "#/team-review", label: "Open Team Review" },
  );

  // Viewer gets no protected workflow links
  assert.equal(
    resolveWorkflowNotificationTarget(
      { event_type: "SUBMISSION_SUBMITTED", target_type: "submission", target_id: "sub-1" },
      ["view_data"],
    ),
    null,
  );
  assert.equal(
    resolveWorkflowNotificationTarget(
      { event_type: "TEAM_ESCALATION_APPROVED", target_type: "team_escalation", target_id: "esc-1" },
      ["view_data"],
    ),
    null,
  );

  // Recommendation target validates UUID format strictly
  assert.deepEqual(
    resolveWorkflowNotificationTarget(
      { event_type: "SUBMISSION_CONVERTED", target_type: "recommendation", target_id: VALID_REC_ID },
      ["view_data"],
    ),
    { href: `#/decisions/${VALID_REC_ID}`, label: "Open decision" },
  );
  assert.equal(
    resolveWorkflowNotificationTarget(
      { event_type: "SUBMISSION_CONVERTED", target_type: "recommendation", target_id: "not-a-uuid" },
      ["view_data"],
    ),
    null,
  );
});

test("computeUnreadWorkflowCount prefers server count and falls back safely", () => {
  const items = [{ read_at: null }, { read_at: "2026-12-29T00:00:00Z" }, { read_at: null }];
  assert.equal(computeUnreadWorkflowCount(items, 5), 5);
  assert.equal(computeUnreadWorkflowCount(items, 0), 0);
  assert.equal(computeUnreadWorkflowCount(items, undefined), 2);
  assert.equal(computeUnreadWorkflowCount(items, -1), 2);
});

test("formatWorkflowEventBadge covers all collaboration lifecycle events", () => {
  for (const event of [
    "SUBMISSION_SUBMITTED",
    "SUBMISSION_INFO_REQUESTED",
    "SUBMISSION_INFO_PROVIDED",
    "SUBMISSION_ACCEPTED",
    "SUBMISSION_DECLINED",
    "SUBMISSION_CONVERTED",
    "RECOMMENDATION_ESCALATED",
    "TEAM_ESCALATION_APPROVED",
    "TEAM_ESCALATION_REJECTED",
  ]) {
    const badge = formatWorkflowEventBadge(event);
    assert.ok(badge.label.length > 0);
    assert.ok(badge.badgeClass.length > 0);
    assert.ok(badge.dotClass.length > 0);
  }
  assert.equal(formatWorkflowEventBadge("CUSTOM_EVENT_NAME").label, "CUSTOM EVENT NAME");
});
