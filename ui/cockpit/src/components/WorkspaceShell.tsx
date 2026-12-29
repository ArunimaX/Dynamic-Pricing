import { useState, type ReactNode } from "react";
import type { PrincipalInfo } from "../api";
import type { IdentityState } from "../lib/identityState";
import { WorkspaceHeader } from "./WorkspaceHeader";
import { WorkspaceSidebar, type WorkspaceSection } from "./WorkspaceSidebar";

export const SECTION_LABELS: Record<WorkspaceSection, string> = {
  decisions: "Decisions",
  submissions: "My Submissions",
  review_queue: "Review Queue",
  team_review: "Team Review",
  history: "History",
  notifications: "Notifications",
  todo: "To do list",
  analytics: "Analytics",
  messages: "Messages",
};

export interface WorkspaceShellProps {
  active: WorkspaceSection;
  pendingCount?: number | null;
  pendingTitle?: string;
  permissions?: string[];
  principal?: PrincipalInfo | null;
  identityState?: IdentityState;
  authMode?: "demo" | "deny" | "oidc" | null;
  accountLabel?: string | null;
  onSignOut?: () => void;
  onRetryIdentity?: () => void;
  onSwitchDemoPrincipal?: (nextPrincipal: string) => void;
  liveError: boolean;
  updatedAt: number | null;
  latestDataDate?: string | null;
  now: number;
  children: ReactNode;
}

export function WorkspaceShell({
  active,
  pendingCount,
  pendingTitle,
  permissions,
  principal,
  identityState,
  authMode,
  accountLabel,
  onSignOut,
  onRetryIdentity,
  onSwitchDemoPrincipal,
  liveError,
  updatedAt,
  latestDataDate,
  now,
  children,
}: WorkspaceShellProps) {
  const [mobileOpen, setMobileOpen] = useState(false);

  return (
    <div className="tw-scope flex min-h-screen w-full overflow-x-hidden bg-[#f9fafc] text-[#171e31]">
      <WorkspaceSidebar
        active={active}
        pendingCount={pendingCount}
        pendingTitle={pendingTitle}
        permissions={permissions ?? principal?.permissions}
        mobileOpen={mobileOpen}
        onCloseMobile={() => setMobileOpen(false)}
      />

      <div className="flex min-w-0 flex-1 flex-col">
        <WorkspaceHeader
          sectionLabel={SECTION_LABELS[active]}
          principal={principal}
          identityState={identityState}
          authMode={authMode}
          accountLabel={accountLabel}
          onSignOut={onSignOut}
          onRetryIdentity={onRetryIdentity}
          onSwitchDemoPrincipal={onSwitchDemoPrincipal}
          liveError={liveError}
          updatedAt={updatedAt}
          latestDataDate={latestDataDate}
          now={now}
          onOpenMobileMenu={() => setMobileOpen(true)}
        />

        <div className="min-w-0 flex-1 px-[16px] pt-[24px] pb-[40px] sm:px-[28px] lg:px-[44px] lg:pt-[28px] lg:pb-[32px]">
          {children}
        </div>
      </div>
    </div>
  );
}
