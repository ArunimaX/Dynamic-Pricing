import { useState, type ReactNode } from "react";
import type { PrincipalInfo } from "../api";
import { WorkspaceHeader } from "./WorkspaceHeader";
import { WorkspaceSidebar, type WorkspaceSection } from "./WorkspaceSidebar";

export const SECTION_LABELS: Record<WorkspaceSection, string> = {
  decisions: "Decisions",
  history: "History",
  notifications: "Notifications",
  todo: "To do list",
  messages: "Messages",
};

export interface WorkspaceShellProps {
  active: WorkspaceSection;
  pendingCount?: number | null;
  pendingTitle?: string;
  principal?: PrincipalInfo | null;
  liveError: boolean;
  updatedAt: number | null;
  latestDataDate?: string | null;
  now: number;
  showHowButton?: boolean;
  onShowHow?: () => void;
  children: ReactNode;
}

export function WorkspaceShell({
  active,
  pendingCount,
  pendingTitle,
  principal,
  liveError,
  updatedAt,
  latestDataDate,
  now,
  showHowButton,
  onShowHow,
  children,
}: WorkspaceShellProps) {
  const [mobileOpen, setMobileOpen] = useState(false);

  return (
    <div className="tw-scope flex min-h-screen w-full overflow-x-hidden bg-[#f9fafc] text-[#171e31]">
      <WorkspaceSidebar
        active={active}
        pendingCount={pendingCount}
        pendingTitle={pendingTitle}
        mobileOpen={mobileOpen}
        onCloseMobile={() => setMobileOpen(false)}
      />

      <div className="flex min-w-0 flex-1 flex-col">
        <WorkspaceHeader
          sectionLabel={SECTION_LABELS[active]}
          principal={principal}
          liveError={liveError}
          updatedAt={updatedAt}
          latestDataDate={latestDataDate}
          now={now}
          showHowButton={showHowButton}
          onShowHow={onShowHow}
          onOpenMobileMenu={() => setMobileOpen(true)}
        />

        <div className="min-w-0 flex-1 px-[16px] pt-[24px] pb-[40px] sm:px-[28px] lg:px-[44px] lg:pt-[28px] lg:pb-[32px]">
          {children}
        </div>
      </div>
    </div>
  );
}
