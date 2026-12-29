import type { PrincipalInfo } from "../api";
import { ago } from "../format";
import { IDENTITY_MESSAGES, type IdentityState } from "../lib/identityState";

export interface WorkspaceHeaderProps {
  sectionLabel: string;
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
  onOpenMobileMenu: () => void;
}

export function WorkspaceHeader({
  sectionLabel,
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
  onOpenMobileMenu,
}: WorkspaceHeaderProps) {
  const statusLabel = liveError
    ? "Offline · retrying"
    : updatedAt
      ? `Updated ${ago(updatedAt, now)}`
      : "Connecting…";

  const activePrincipal = identityState?.principal ?? principal ?? null;
  const idStatus = identityState?.status ?? (activePrincipal ? "ready" : "loading");
  const isOidc = authMode === "oidc";
  // NEVER show demo identity controls outside explicit demo mode!
  const canShowDemoSelector = Boolean(
    !isOidc &&
      identityState?.demoSwitchingAllowed &&
      identityState.availableDemoPrincipals.length > 0 &&
      onSwitchDemoPrincipal,
  );
  const currentDemoKey = activePrincipal?.actor_id.startsWith("simulated:")
    ? activePrincipal.actor_id.slice("simulated:".length)
    : (activePrincipal?.actor_id ?? "");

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
        {idStatus === "loading" && (
          <span
            role="status"
            className="inline-flex items-center rounded-[8px] border border-solid border-[#e2e7f0] bg-[#f7f9fc] px-[10px] py-[4px] text-[12px] font-medium leading-[18px] text-[#68748a]"
          >
            {IDENTITY_MESSAGES.loading}
          </span>
        )}

        {idStatus === "error" && (
          <span
            role="alert"
            className="inline-flex items-center gap-[6px] rounded-[8px] border border-solid border-[#ebcdd3] bg-[#fdf2f4] px-[10px] py-[4px] text-[12px] font-medium leading-[18px] text-[#a13447]"
            title={IDENTITY_MESSAGES.error}
          >
            Unable to verify identity
            {onRetryIdentity && (
              <button
                type="button"
                onClick={onRetryIdentity}
                className="cursor-pointer rounded-[4px] border border-solid border-[#ebcdd3] bg-white px-[6px] py-[1px] text-[11px] font-semibold text-[#a13447] hover:bg-[#fdf2f4]"
              >
                Retry
              </button>
            )}
          </span>
        )}

        {(idStatus === "ready" || idStatus === "insufficient_scope") && activePrincipal && (
          <span
            className="inline-flex items-center rounded-[8px] border border-solid border-[#e2e7f0] bg-[#f7f9fc] px-[10px] py-[4px] text-[12px] font-medium leading-[18px] text-[#4c5568]"
            title={
              activePrincipal.simulated
                ? `Local demo identity only — not real authentication (role: ${activePrincipal.role})`
                : `Authenticated role: ${activePrincipal.role}`
            }
          >
            {activePrincipal.simulated ? "Simulated demo · " : ""}
            {isOidc && accountLabel ? accountLabel : activePrincipal.actor_id}
            <span className="ml-[6px] text-[#68748a]">({activePrincipal.role})</span>
          </span>
        )}

        {isOidc && onSignOut && (
          <button
            type="button"
            onClick={onSignOut}
            className="cursor-pointer rounded-[8px] border border-solid border-[#e2e7f0] bg-white px-[10px] py-[4px] text-[12px] font-semibold leading-[18px] text-[#4c5568] hover:bg-[#f7f9fc]"
          >
            Sign out
          </button>
        )}

        {canShowDemoSelector && identityState && onSwitchDemoPrincipal && (
          <label className="inline-flex items-center gap-[6px] text-[12px] font-medium text-[#536075]">
            <span className="sr-only">Switch demo identity</span>
            <select
              aria-label="Switch demo identity"
              value={
                identityState.availableDemoPrincipals.includes(currentDemoKey)
                  ? currentDemoKey
                  : ""
              }
              onChange={(e) => {
                if (e.target.value) onSwitchDemoPrincipal(e.target.value);
              }}
              className="rounded-[8px] border border-solid border-[#e2e7f0] bg-white px-[8px] py-[4px] font-sans text-[12px] font-medium text-[#171e31] focus:border-[#3b4db6] focus:outline-none"
            >
              <option value="" disabled>
                Select demo identity…
              </option>
              {identityState.availableDemoPrincipals.map((id) => (
                <option key={id} value={id}>
                  {id}
                </option>
              ))}
            </select>
          </label>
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
