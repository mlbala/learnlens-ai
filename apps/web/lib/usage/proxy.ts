/**
 * API path for a usage read, keeping only the query parameters the API accepts, each
 * checked against its format: `period` (YYYY-MM) and `limit` (1-100). Anything else is dropped.
 */
export function usagePath(path: string, request: Request): string {
  const incoming = new URL(request.url).searchParams;
  const kept = new URLSearchParams();
  const period = incoming.get("period");
  if (period && /^\d{4}-(0[1-9]|1[0-2])$/.test(period)) kept.set("period", period);
  const limit = incoming.get("limit");
  if (limit && /^\d{1,3}$/.test(limit) && Number(limit) >= 1 && Number(limit) <= 100) {
    kept.set("limit", String(Number(limit)));
  }
  const query = kept.toString();
  return query ? `${path}?${query}` : path;
}
