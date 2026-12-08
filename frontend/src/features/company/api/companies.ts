import { ApiError } from "@/shared/api/client";
import { API_URL } from "@/shared/api/config";
import type {
  Company,
  CompanyQueryParams,
  Paginated,
  PriceBar,
  PriceRange,
} from "@/shared/api/types";

// 8 seconds: generous enough for backend cold starts and large screener
// queries, tight enough to fail fast if the backend is truly down.
const FETCH_TIMEOUT_MS = 8_000;

/**
 * GET /companies (Module 4 — Screener)
 */
export async function fetchCompanies(params: CompanyQueryParams = {}): Promise<Paginated<Company>> {
  const qs = new URLSearchParams();
  if (params.symbols) qs.set("symbols", params.symbols);
  if (params.search) qs.set("search", params.search);
  if (params.sector && params.sector !== "All") qs.set("sector", params.sector);
  if (params.riskLevel && params.riskLevel !== "Any") qs.set("riskLevel", params.riskLevel);
  if (params.horizon && params.horizon !== "Any") qs.set("horizon", params.horizon);
  if (params.minRoe) qs.set("minRoe", String(params.minRoe));
  if (params.maxRoe !== undefined) qs.set("maxRoe", String(params.maxRoe));
  if (params.minRoce) qs.set("minRoce", String(params.minRoce));
  if (params.maxRoce !== undefined) qs.set("maxRoce", String(params.maxRoce));
  if (params.minEpsGrowth) qs.set("minEpsGrowth", String(params.minEpsGrowth));
  if (params.maxEpsGrowth !== undefined) qs.set("maxEpsGrowth", String(params.maxEpsGrowth));
  if (params.minSalesGrowth) qs.set("minSalesGrowth", String(params.minSalesGrowth));
  if (params.maxSalesGrowth !== undefined) qs.set("maxSalesGrowth", String(params.maxSalesGrowth));
  if (params.minPe !== undefined) qs.set("minPe", String(params.minPe));
  if (params.maxPe !== undefined) qs.set("maxPe", String(params.maxPe));
  if (params.maxDebtToEquity !== undefined)
    qs.set("maxDebtToEquity", String(params.maxDebtToEquity));
  if (params.excludeFinancialsFromDe) qs.set("excludeFinancialsFromDe", "true");
  if (params.minPromoterHolding) qs.set("minPromoterHolding", String(params.minPromoterHolding));
  if (params.maxPledgePct !== undefined) qs.set("maxPledgePct", String(params.maxPledgePct));
  if (params.aboveEma200) qs.set("aboveEma200", "true");
  if (params.aboveEma50) qs.set("aboveEma50", "true");
  if (params.volumeBreakout) qs.set("volumeBreakout", "true");
  if (params.minMarketCap !== undefined) qs.set("minMarketCap", String(params.minMarketCap));
  if (params.maxMarketCap !== undefined) qs.set("maxMarketCap", String(params.maxMarketCap));
  if (params.sort) qs.set("sort", params.sort);
  if (params.sortDirection) qs.set("sortDirection", params.sortDirection);
  qs.set("page", String(params.page ?? 1));
  qs.set("pageSize", String(params.pageSize ?? 20));

  const controller = new AbortController();
  const timeoutId = setTimeout(() => controller.abort(), FETCH_TIMEOUT_MS);

  let response: Response;
  try {
    response = await fetch(`${API_URL}/companies?${qs.toString()}`, {
      signal: controller.signal,
    });
  } catch (err) {
    clearTimeout(timeoutId);
    const isAbort = err instanceof DOMException && err.name === "AbortError";
    throw new ApiError(
      isAbort
        ? `Request timed out after ${FETCH_TIMEOUT_MS / 1000}s. The backend may be starting up — please retry.`
        : "Could not reach the backend. Check that the server is running.",
      503,
    );
  }
  clearTimeout(timeoutId);

  if (response.ok) {
    return response.json();
  }

  // Non-OK HTTP status from the backend (e.g. 503 from the DB error handler)
  throw new ApiError(
    `Backend returned ${response.status}. Please try again.`,
    response.status,
  );
}

/**
 * GET /company/{symbol}
 */
export async function fetchCompany(symbol: string): Promise<Company> {
  const sym = symbol.toUpperCase();
  const controller = new AbortController();
  const timeoutId = setTimeout(() => controller.abort(), FETCH_TIMEOUT_MS);

  let response: Response;
  try {
    response = await fetch(`${API_URL}/company/${sym}`, { signal: controller.signal });
  } catch (err) {
    clearTimeout(timeoutId);
    const isAbort = err instanceof DOMException && err.name === "AbortError";
    throw new ApiError(
      isAbort
        ? `Request timed out after ${FETCH_TIMEOUT_MS / 1000}s. The backend may be starting up — please retry.`
        : "Could not reach the backend. Check that the server is running.",
      503,
    );
  }
  clearTimeout(timeoutId);

  if (response.ok) {
    return response.json();
  }

  if (response.status === 404) {
    throw new ApiError(`No company found for symbol "${sym}".`, 404);
  }

  throw new ApiError(
    `Backend returned ${response.status}. Please try again.`,
    response.status,
  );
}

/**
 * GET /company/{symbol}/prices — Module 3 Price History section.
 */
export async function fetchCompanyPrices(
  symbol: string,
  range: PriceRange = "6M",
): Promise<PriceBar[]> {
  const sym = symbol.toUpperCase();
  const qs = new URLSearchParams({ range });
  const controller = new AbortController();
  const timeoutId = setTimeout(() => controller.abort(), FETCH_TIMEOUT_MS);

  let response: Response;
  try {
    response = await fetch(`${API_URL}/company/${sym}/prices?${qs.toString()}`, {
      signal: controller.signal,
    });
  } catch (err) {
    clearTimeout(timeoutId);
    const isAbort = err instanceof DOMException && err.name === "AbortError";
    throw new ApiError(
      isAbort
        ? `Price data request timed out. Please retry.`
        : "Could not reach the backend for price data.",
      503,
    );
  }
  clearTimeout(timeoutId);

  if (response.ok) {
    const data = await response.json();
    return Array.isArray(data) ? data : [];
  }

  throw new ApiError(
    `Could not fetch prices (HTTP ${response.status}).`,
    response.status,
  );
}

/**
 * GET /sectors — lightweight sorted distinct sector names for dropdowns.
 */
export async function fetchSectors(): Promise<string[]> {
  const response = await fetch(`${API_URL}/sectors`);
  if (!response.ok) {
    throw new ApiError("Failed to fetch sectors", response.status);
  }
  return response.json();
}

/**
 * Used by search bar.
 */
export async function searchCompanies(query: string, limit = 8): Promise<Company[]> {
  const { items } = await fetchCompanies({ search: query, pageSize: limit });
  return items;
}

/**
 * Used for dropdowns.
 */
let allCompaniesCache: { promise: Promise<Company[]>; timestamp: number } | null = null;
const ALL_COMPANIES_TTL = 60 * 1000; // 1 minute

export async function fetchAllCompanies(): Promise<Company[]> {
  const now = Date.now();
  if (allCompaniesCache && now - allCompaniesCache.timestamp < ALL_COMPANIES_TTL) {
    return allCompaniesCache.promise;
  }
  const promise = fetchCompanies({ sort: "name", pageSize: 1000 })
    .then((res) => res.items)
    .catch((err) => {
      allCompaniesCache = null;
      throw err;
    });
  allCompaniesCache = { promise, timestamp: now };
  return promise;
}

/**
 * Used by watchlist/portfolio/discover groups.
 */
export async function fetchCompaniesBySymbols(symbols: string[]): Promise<Company[]> {
  if (!symbols || symbols.length === 0) return [];
  const { items } = await fetchCompanies({
    symbols: symbols.join(","),
    pageSize: Math.max(symbols.length, 20),
  });
  return items;
}
