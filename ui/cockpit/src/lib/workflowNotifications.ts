import type { WorkflowNotification } from "../api.ts";

const UUID_RE = /^[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}$/i;

export interface WorkflowTargetLink {
  href: string;
  label: string;
}

export interface WorkflowEventStyle {
  label: string;
  badgeClass: string;
  dotClass: string;
}

const EMPLOYEE_SUBMISSION_EVENTS = new Set([
  "SUBMISSION_INFO_REQUESTED",
  "SUBMISSION_ACCEPTED",
  "SUBMISSION_DECLINED",
  "SUBMISSION_CONVERTED",
]);

const MANAGER_SUBMISSION_EVENTS = new Set([
  "SUBMISSION_SUBMITTED",
  "SUBMISSION_INFO_PROVIDED",
]);

export function resolveWorkflowNotificationTarget(
  notification: Pick<WorkflowNotification, "event_type" | "target_type" | "target_id">,
  permissions?: string[],
): WorkflowTargetLink | null {
  const permSet = new Set(permissions ?? []);
  const { target_type: targetType, target_id: targetId, event_type: eventType } = notification;

  if (targetType === "team_escalation") {
    if (permSet.has("review_escalated") || permSet.has("escalate_recommendation")) {
      return { href: "#/team-review", label: "Open Team Review" };
    }
    return null;
  }

  if (targetType === "recommendation") {
    if (typeof targetId === "string" && UUID_RE.test(targetId)) {
      return { href: `#/decisions/${targetId}`, label: "Open decision" };
    }
    return null;
  }

  if (targetType === "submission") {
    if (EMPLOYEE_SUBMISSION_EVENTS.has(eventType)) {
      return permSet.has("view_own_submissions")
        ? { href: "#/submissions", label: "Open My Submissions" }
        : null;
    }
    if (MANAGER_SUBMISSION_EVENTS.has(eventType)) {
      return permSet.has("view_team_submissions")
        ? { href: "#/review-queue", label: "Open Review Queue" }
        : null;
    }
    if (permSet.has("view_team_submissions")) {
      return { href: "#/review-queue", label: "Open Review Queue" };
    }
    if (permSet.has("view_own_submissions")) {
      return { href: "#/submissions", label: "Open My Submissions" };
    }
  }

  return null;
}

export function formatWorkflowEventBadge(eventType: string): WorkflowEventStyle {
  switch (eventType) {
    case "SUBMISSION_SUBMITTED":
      return { label: "New submission", badgeClass: "bg-[#e9edff] text-[#293d9e]", dotClass: "bg-[#3b4db6]" };
    case "SUBMISSION_INFO_REQUESTED":
      return { label: "Info requested", badgeClass: "bg-[#fff2da] text-[#805118]", dotClass: "bg-[#c77d1e]" };
    case "SUBMISSION_INFO_PROVIDED":
      return { label: "Employee replied", badgeClass: "bg-[#e9edff] text-[#293d9e]", dotClass: "bg-[#3b4db6]" };
    case "SUBMISSION_ACCEPTED":
      return { label: "Accepted", badgeClass: "bg-[#e6f6f4] text-[#0f6b61]", dotClass: "bg-[#0f8a7c]" };
    case "SUBMISSION_DECLINED":
      return { label: "Declined", badgeClass: "bg-[#fdf2f4] text-[#a13447]", dotClass: "bg-[#a13447]" };
    case "SUBMISSION_CONVERTED":
      return { label: "Converted", badgeClass: "bg-[#e6f6f4] text-[#0f6b61]", dotClass: "bg-[#0f8a7c]" };
    case "RECOMMENDATION_ESCALATED":
      return { label: "Escalated", badgeClass: "bg-[#fff2da] text-[#805118]", dotClass: "bg-[#c77d1e]" };
    case "TEAM_ESCALATION_APPROVED":
      return { label: "Approved", badgeClass: "bg-[#e6f6f4] text-[#0f6b61]", dotClass: "bg-[#0f8a7c]" };
    case "TEAM_ESCALATION_REJECTED":
      return { label: "Rejected", badgeClass: "bg-[#fdf2f4] text-[#a13447]", dotClass: "bg-[#a13447]" };
    default:
      return {
        label: eventType.replace(/_/g, " "),
        badgeClass: "bg-[#f1f3f8] text-[#4c5568]",
        dotClass: "bg-[#68748a]",
      };
  }
}

export function computeUnreadWorkflowCount(
  items: Pick<WorkflowNotification, "read_at">[],
  serverUnreadCount?: number,
): number {
  if (typeof serverUnreadCount === "number" && Number.isFinite(serverUnreadCount) && serverUnreadCount >= 0) {
    return Math.floor(serverUnreadCount);
  }
  return items.reduce((acc, item) => acc + (item.read_at ? 0 : 1), 0);
}
