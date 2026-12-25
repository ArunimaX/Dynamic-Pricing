import type { PrincipalInfo } from "../api";
import { ago } from "../format";

export interface WorkspaceHeaderProps {
  sectionLabel: string;
  principal?: PrincipalInfo | null;
  liveError: boolean;
  updatedAt: number | null;
  latestDataDate?: string | null;
  now: number;
  showHowButton?: boolean;
  onShowHow?: () => void;
  onOpenMobileMenu: () => void;
}

export function WorkspaceHeader({
  sectionLabel,
  principal,
  liveError,
  updatedAt,
  latestDataDate,
  now,
  showHowButton,
  onShowHow,
  onOpenMobileMenu,
}: WorkspaceHeaderProps) {
  const statusLabel = liveError
    ? "Offline · retrying"
    : updatedAt
      ? `Updated ${ago(updatedAt, now)}`
      : "Connecting…";

  return (
    <header className="sticky top-0 z-20 flex w-full flex-wrap items-center gap-[12px] border-0 border-b border-solid border-[#e2e7f0] bg-white px-[16px] py-[14px] sm:px-[28px] lg:px-[44px] lg:py-[16px]">
      <button
        type="button"
        onClick={onOpenMobileMenu}
        aria-label="Open navigation menu"
        className="flex h-[32px] w-[32px] shrink-0 cursor-pointer items-center justify-center rounded-[8px] border border-solid border-[#e2e7f0] bg-[#f7f8fa] text-[16px] text-[#171e31] lg:hidden"
      >
        ☰
      </button>

      <div className="flex min-w-0 flex-1 items-center gap-[10px] text-[13px] leading-[20px]">
        <span className="font-medium text-[#68748a]">Workspace</span>
        <span className="font-medium text-[#68748a]">/</span>
        <span className="truncate font-semibold text-[#171e31]">{sectionLabel}</span>
      </div>

      <div className="flex flex-wrap items-center gap-[8px]">
        {principal && (
          <span
            className="inline-flex items-center rounded-[8px] border border-solid border-[#e2e7f0] bg-[#f7f9fc] px-[10px] py-[4px] text-[12px] font-medium leading-[18px] text-[#4c5568]"
            title={
              principal.simulated
                ? `Local demo identity only — not real authentication (role: ${principal.role})`
                : `Authenticated role: ${principal.role}`
            }
          >
            {principal.simulated ? "Simulated demo · " : ""}
            {principal.actor_id}
            <span className="ml-[6px] text-[#68748a]">({principal.role})</span>
          </span>
        )}

        {showHowButton && onShowHow && (
          <button
            type="button"
            onClick={onShowHow}
            className="cursor-pointer rounded-[8px] border border-solid border-[#e2e7f0] bg-white px-[10px] py-[4px] text-[12px] font-medium leading-[18px] text-[#293d9e] hover:bg-[#f2f4ff]"
          >
            How it works
          </button>
        )}

        <div
          className={`inline-flex items-center gap-[6px] rounded-[8px] border border-solid px-[10px] py-[4px] text-[12px] font-medium leading-[18px] whitespace-nowrap ${
            liveError
              ? "border-[#ebcdd3] bg-[#fdf2f4] text-[#a13447]"
              : "border-[#e2e7f0] bg-[#f1f4f9] text-[#4c5568]"
          }`}
          title={latestDataDate ? `Prices as of ${latestDataDate}` : undefined}
        >
          <span
            className={`inline-block h-[7px] w-[7px] shrink-0 rounded-full ${
              liveError ? "bg-[#a13447]" : "bg-[#18766f]"
            }`}
          />
          {statusLabel}
        </div>
      </div>
    </header>
  );
}
