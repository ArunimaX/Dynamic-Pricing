/**
 * Pure pagination, query-building, and request-sequencing helpers for UI-02.
 * Uses ONLY parameters verified in `api/main.py`:
 *   GET /api/commercial/recommendations?status=&sku=&category=&limit=&offset=
 * Never invents unsupported query parameters (`q`, `commodity_id`, `status=DECIDED`).
 */

export type QueueStatusFilter = "all" | "pending" | "decided";
export type QueueCommodityFilter = "all" | "linked" | "none";
export type QueueSearchMode = "page" | "sku_server";

export const DEFAULT_PAGE_SIZE = 25;
export const PAGE_SIZE_OPTIONS: readonly number[] = [5, 10, 25, 50, 100];

export interface CommercialListQuery {
  limit: number;
  offset: number;
  status?: string;
  sku?: string;
}

export function buildCommercialListQuery(input: {
  page: number;
  pageSize: number;
  statusFilter: QueueStatusFilter;
  searchMode: QueueSearchMode;
  searchQuery: string;
}): CommercialListQuery {
  const safePage = Math.max(1, Math.floor(input.page));
  const safeSize = Math.max(1, Math.min(500, Math.floor(input.pageSize)));
  const query: CommercialListQuery = {
    limit: safeSize,
    offset: (safePage - 1) * safeSize,
  };

  // Backend supports exact single-status matching only; omit for `all` and `decided`.
  if (input.statusFilter === "pending") {
    query.status = "PENDING";
  }

  const trimmed = input.searchQuery.trim();
  if (input.searchMode === "sku_server" && trimmed.length > 0) {
    query.sku = trimmed;
  }

  return query;
}

export interface PaginationMeta {
  page: number;
  pageSize: number;
  offset: number;
  itemCount: number;
  knownTotal: number | null;
  totalPages: number | null;
  hasPrev: boolean;
  hasNext: boolean;
  isEmptyFinalPage: boolean;
  label: string;
  rangeLabel: string | null;
}

/**
 * Derive honest pagination metadata without fabricating totals.
 * `knownTotal` must only be supplied when validly returned by `/api/commercial/summary`
 * for an exact matching server filter (`all` or `pending` with no `sku` filter).
 */
export function computePaginationMeta(input: {
  page: number;
  pageSize: number;
  itemCount: number;
  knownTotal: number | null;
}): PaginationMeta {
  const page = Math.max(1, Math.floor(input.page));
  const pageSize = Math.max(1, Math.floor(input.pageSize));
  const itemCount = Math.max(0, Math.floor(input.itemCount));
  const offset = (page - 1) * pageSize;
  const knownTotal =
    typeof input.knownTotal === "number" &&
    Number.isFinite(input.knownTotal) &&
    input.knownTotal >= 0
      ? Math.floor(input.knownTotal)
      : null;

  const totalPages =
    knownTotal !== null ? Math.max(1, Math.ceil(knownTotal / pageSize)) : null;

  const hasPrev = page > 1;
  const hasNext =
    knownTotal !== null ? offset + itemCount < knownTotal : itemCount >= pageSize;
  const isEmptyFinalPage = page > 1 && itemCount === 0;

  const label =
    totalPages !== null ? `Page ${page} of ${totalPages}` : `Page ${page}`;

  let rangeLabel: string | null = null;
  if (itemCount > 0) {
    const start = offset + 1;
    const end = offset + itemCount;
    rangeLabel =
      knownTotal !== null
        ? `Showing ${start}–${end} of ${knownTotal}`
        : `Showing ${start}–${end}`;
  } else if (knownTotal === 0) {
    rangeLabel = "Showing 0 of 0";
  }

  return {
    page,
    pageSize,
    offset,
    itemCount,
    knownTotal,
    totalPages,
    hasPrev,
    hasNext,
    isEmptyFinalPage,
    label,
    rangeLabel,
  };
}

/**
 * Determine whether client-side narrowing is currently active on top of the loaded server page.
 */
export function isClientPageFilteringActive(input: {
  statusFilter: QueueStatusFilter;
  commodityFilter: QueueCommodityFilter;
  searchMode: QueueSearchMode;
  searchQuery: string;
}): boolean {
  if (input.statusFilter === "decided") return true;
  if (input.commodityFilter !== "all") return true;
  if (input.searchMode === "page" && input.searchQuery.trim().length > 0) return true;
  return false;
}

export interface SearchableItem<T> {
  rec: T;
  searchText: string;
  status: string;
  hasCommodity: boolean;
}

export function filterLoadedPageItems<T>(
  items: SearchableItem<T>[],
  input: {
    statusFilter: QueueStatusFilter;
    commodityFilter: QueueCommodityFilter;
    searchMode: QueueSearchMode;
    searchQuery: string;
  },
): T[] {
  const q = input.searchQuery.trim().toLowerCase();
  const applyPageText = input.searchMode === "page" && q.length > 0;
  return items
    .filter((entry) => {
      if (input.statusFilter === "pending" && entry.status !== "PENDING") return false;
      if (input.statusFilter === "decided" && entry.status === "PENDING") return false;
      if (input.commodityFilter === "linked" && !entry.hasCommodity) return false;
      if (input.commodityFilter === "none" && entry.hasCommodity) return false;
      if (applyPageText && !entry.searchText.toLowerCase().includes(q)) return false;
      return true;
    })
    .map((entry) => entry.rec);
}

/**
 * Monotonic request sequencer ensuring stale async responses never overwrite newer results.
 */
export function createRequestSequencer() {
  let latestId = 0;
  return {
    next(): number {
      latestId += 1;
      return latestId;
    },
    isCurrent(id: number): boolean {
      return id === latestId;
    },
  };
}
