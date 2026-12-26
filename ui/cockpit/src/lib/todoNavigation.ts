/**
 * Pure record-specific navigation resolver for UI-04 (To-do items).
 * Uses only verified backend UUIDs; never guesses IDs or links unsupported workflows
 * to an unrelated Commercial recommendation screen.
 */

const UUID_RE = /^[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}$/i;

export type TodoModule = "commercial" | "commodity" | "inventory" | "competitive";

export interface TodoDestination {
  href: string | null;
  supported: boolean;
  unavailableReason: string | null;
}

export function isValidUuid(value: unknown): value is string {
  return typeof value === "string" && UUID_RE.test(value.trim());
}

/**
 * Resolve the exact record-specific route for a To-do item.
 * Only Commercial recommendations currently have a dedicated detail route:
 *   `#/decisions/<recommendation-id>`
 * Commodity, Inventory, and removed legacy Competitive queues must never route
 * to a generic `#/decisions` page pretending to open the item.
 */
export function resolveTodoDestination(
  module: TodoModule | string,
  recordId: unknown,
): TodoDestination {
  if (module === "commercial") {
    if (isValidUuid(recordId)) {
      return {
        href: `#/decisions/${recordId.trim()}`,
        supported: true,
        unavailableReason: null,
      };
    }
    return {
      href: null,
      supported: false,
      unavailableReason: "Detail link unavailable — missing or invalid recommendation ID.",
    };
  }

  if (module === "commodity") {
    return {
      href: null,
      supported: false,
      unavailableReason: "No standalone Commodity detail screen available.",
    };
  }

  if (module === "inventory") {
    return {
      href: null,
      supported: false,
      unavailableReason: "No standalone Inventory detail screen available.",
    };
  }

  if (module === "competitive") {
    return {
      href: null,
      supported: false,
      unavailableReason: "Legacy Competitive detail view has been removed.",
    };
  }

  return {
    href: null,
    supported: false,
    unavailableReason: "Unsupported workflow destination.",
  };
}

/**
 * Parse a Commercial decision route hash (`#/decisions/<uuid>`).
 * Returns the exact UUID or `null` when missing or malformed.
 */
export function parseDecisionRouteId(hash: string): string | null {
  const m = hash.match(/^#\/decisions\/([^/?#]+)/);
  if (!m) return null;
  return isValidUuid(m[1]) ? m[1] : null;
}
