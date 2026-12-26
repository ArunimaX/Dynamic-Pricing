import {
  normalizeClassification,
  type ClassificationInput,
} from "../lib/dataClassification";

export interface DataClassificationBadgeProps extends ClassificationInput {
  compact?: boolean;
}

/**
 * Reusable, restrained classification badge communicating independent dimensions
 * (Data origin, Value nature, Evidence freshness) via textual label + accessible description.
 * Never uses colour alone and reserves amber warning styling for stale/conflicting/malformed metadata.
 */
export function DataClassificationBadge({
  compact = false,
  ...input
}: DataClassificationBadgeProps) {
  const info = normalizeClassification(input);

  const toneClasses =
    info.tone === "warning"
      ? "border-solid border-[#f2d39c] bg-[#fff2da] text-[#805118]"
      : "border-dashed border-[#c7d0e0] bg-[#f7f9fc] text-[#536075]";

  const sizeClasses = compact
    ? "px-[7px] py-[1px] text-[10px] leading-[15px]"
    : "px-[9px] py-[3px] text-[11px] leading-[16px]";

  return (
    <span
      title={info.description}
      aria-label={`${info.label}. ${info.description}`}
      className={`inline-flex max-w-full items-center rounded-full border font-semibold whitespace-normal break-words sm:whitespace-nowrap ${toneClasses} ${sizeClasses}`}
    >
      {info.label}
    </span>
  );
}
