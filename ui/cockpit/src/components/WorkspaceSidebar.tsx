import decisionsIcon from "../assets/decisions-icon.svg";
import historyIcon from "../assets/history-icon.svg";
import messagesIcon from "../assets/messages-icon.svg";
import notificationsIcon from "../assets/notifications-icon.svg";
import todoIcon from "../assets/todo-icon.svg";

export type WorkspaceSection =
  | "decisions"
  | "submissions"
  | "review_queue"
  | "team_review"
  | "history"
  | "notifications"
  | "todo"
  | "analytics"
  | "messages";

interface NavItem {
  id: WorkspaceSection;
  label: string;
  href: string;
  icon?: string;
  anyPermission?: string[];
}

const NAV_ITEMS: NavItem[] = [
  { id: "decisions", label: "Decisions", href: "#/decisions", icon: decisionsIcon },
  {
    id: "submissions",
    label: "My Submissions",
    href: "#/submissions",
    anyPermission: ["view_own_submissions"],
  },
  {
    id: "review_queue",
    label: "Review Queue",
    href: "#/review-queue",
    anyPermission: ["view_team_submissions"],
  },
  {
    id: "team_review",
    label: "Team Review",
    href: "#/team-review",
    anyPermission: ["review_escalated", "escalate_recommendation"],
  },
  { id: "history", label: "History", href: "#/history", icon: historyIcon },
  { id: "notifications", label: "Notifications", href: "#/notifications", icon: notificationsIcon },
  { id: "todo", label: "To do list", href: "#/todo", icon: todoIcon },
  { id: "analytics", label: "Analytics", href: "#/analytics" },
  { id: "messages", label: "Messages", href: "#/messages", icon: messagesIcon },
];

export interface WorkspaceSidebarProps {
  active: WorkspaceSection;
  pendingCount?: number | null;
  pendingTitle?: string;
  permissions?: string[];
  mobileOpen: boolean;
  onCloseMobile: () => void;
}

export function WorkspaceSidebar({
  active,
  pendingCount,
  pendingTitle,
  permissions,
  mobileOpen,
  onCloseMobile,
}: WorkspaceSidebarProps) {
  const permSet = new Set(permissions ?? []);
  const visibleItems = NAV_ITEMS.filter((item) => {
    if (!item.anyPermission) return true;
    if (!permissions || permissions.length === 0) return false;
    return item.anyPermission.some((perm) => permSet.has(perm));
  });
  const navContent = (
    <aside
      aria-label="Workspace navigation"
      className="flex h-full w-[248px] shrink-0 flex-col gap-[16px] border-0 border-r border-solid border-[#e3e6ed] bg-[#f7f8fa] px-[16px] pt-[32px] pb-[24px]"
    >
      <div className="flex items-center justify-between px-[12px]">
        <p className="text-[11px] font-semibold leading-[16px] tracking-[1.2px] text-[#596275]">
          WORKSPACE
        </p>
        <button
          type="button"
          onClick={onCloseMobile}
          aria-label="Close navigation menu"
          className="flex h-[28px] w-[28px] cursor-pointer items-center justify-center rounded-[6px] border border-solid border-[#e2e7f0] bg-white text-[16px] text-[#4c5568] lg:hidden"
        >
          ×
        </button>
      </div>

      <nav className="flex flex-col gap-[4px]">
        {visibleItems.map((item) => {
          const isActive = active === item.id;
          return (
            <a
              key={item.id}
              href={item.href}
              onClick={onCloseMobile}
              aria-current={isActive ? "page" : undefined}
              className={`flex w-full items-center gap-[10px] rounded-[8px] p-[12px] text-[14px] leading-[20px] no-underline transition-colors ${
                isActive
                  ? "bg-[#e9edff] font-semibold text-[#293d9e]"
                  : "bg-transparent font-medium text-[#4c5568] hover:bg-[#eef1f6] hover:text-[#171e31]"
              }`}
            >
              {item.icon ? (
                <img
                  src={item.icon}
                  alt=""
                  width={20}
                  height={20}
                  className={`h-[20px] w-[20px] shrink-0 ${isActive ? "opacity-100" : "opacity-85"}`}
                />
              ) : (
                <svg
                  width="20"
                  height="20"
                  viewBox="0 0 20 20"
                  fill="none"
                  aria-hidden="true"
                  className="h-[20px] w-[20px] shrink-0"
                >
                  <path
                    d="M3 15.5H17M5 12.5V9.5M10 12.5V5.5M15 12.5V7.5"
                    stroke="currentColor"
                    strokeWidth="1.6"
                    strokeLinecap="round"
                  />
                </svg>
              )}
              <span className="flex-1 whitespace-nowrap">{item.label}</span>
              {item.id === "todo" && pendingCount != null && (
                <span
                  title={pendingTitle}
                  aria-label={pendingTitle}
                  className={`inline-flex min-w-[20px] items-center justify-center rounded-full px-[6px] py-[1px] text-[11px] font-semibold leading-[16px] ${
                    isActive ? "bg-white text-[#293d9e]" : "bg-[#e9edff] text-[#293d9e]"
                  }`}
                >
                  {pendingCount}
                </span>
              )}
            </a>
          );
        })}
      </nav>
    </aside>
  );

  return (
    <>
      {/* Desktop sticky sidebar matching Figma 248px panel */}
      <div className="hidden lg:sticky lg:top-0 lg:block lg:h-screen lg:shrink-0">
        {navContent}
      </div>

      {/* Mobile slide-over drawer */}
      {mobileOpen && (
        <div className="fixed inset-0 z-40 flex lg:hidden">
          <div
            className="fixed inset-0 bg-[#171e31]/30"
            aria-hidden="true"
            onClick={onCloseMobile}
          />
          <div className="relative z-50 h-full shadow-xl">{navContent}</div>
        </div>
      )}
    </>
  );
}
