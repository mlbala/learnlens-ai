"use client";

import { QueryClientContext } from "@tanstack/react-query";
import { useContext, useEffect, useMemo, useState } from "react";

import {
  UsageDetails,
  emptyBreakdown,
  type RecentRequest,
  type UsageBreakdown,
  type UsageDetailsState,
} from "@/features/usage/usage-details";
import { libraryKeys } from "@/lib/library/query";

type UsagePayload = {
  period: string;
  counts: {
    jobs_used: number;
    tokens_used: number;
    requests_used: number;
    provider_runs: number;
  };
  quotas: {
    jobs_cap: number;
    tokens_cap: number;
    requests_cap: number;
    spend_cap_usd: number;
  };
  estimated_cost: {
    estimate_usd: number;
    estimate_version: string;
    is_estimate: boolean;
    disclaimer: string;
  };
};

const FIXTURE: UsagePayload = {
  period: "fixture",
  counts: {
    jobs_used: 2,
    tokens_used: 1200,
    requests_used: 8,
    provider_runs: 3,
  },
  quotas: {
    jobs_cap: 500,
    tokens_cap: 2_000_000,
    requests_cap: 10_000,
    spend_cap_usd: 25,
  },
  estimated_cost: {
    estimate_usd: 0,
    estimate_version: "v0-placeholder-not-live-rates",
    is_estimate: true,
    disclaimer:
      "Estimated cost only — not live vendor pricing. Calculation version v0-placeholder-not-live-rates. Do not use for billing or invoicing.",
  },
};

function isApiMode(): boolean {
  return process.env.NEXT_PUBLIC_LIBRARY_MODE === "api";
}

async function readJson<T>(url: string): Promise<T | null> {
  try {
    const res = await fetch(url, { credentials: "include" });
    if (!res.ok) return null;
    return (await res.json()) as T;
  } catch {
    return null;
  }
}

/**
 * Video titles the browser already holds in the library query cache, by video id.
 * Nothing is fetched for the usage page: a request whose video is not cached shows no title.
 */
function useCachedVideoTitles(): ReadonlyMap<string, string> {
  const client = useContext(QueryClientContext);
  return useMemo(() => {
    const titles = new Map<string, string>();
    if (!client) return titles;
    const visit = (value: unknown, depth: number) => {
      if (!value || typeof value !== "object" || depth > 4) return;
      if (Array.isArray(value)) {
        for (const item of value) visit(item, depth + 1);
        return;
      }
      const record = value as Record<string, unknown>;
      if (typeof record.id === "string" && typeof record.title === "string" && record.title) {
        titles.set(record.id, record.title);
      }
      for (const nested of Object.values(record)) {
        if (nested && typeof nested === "object") visit(nested, depth + 1);
      }
    };
    for (const [, data] of client.getQueriesData({ queryKey: libraryKeys.all })) visit(data, 0);
    return titles;
  }, [client]);
}

/**
 * Usage dashboard — always labels costs as estimates.
 * Fixture mode by default (no paid API); in API mode it reads GET /api/v1/usage,
 * /usage/breakdown, and /usage/recent through same-origin proxies.
 */
export function UsageDashboard() {
  const [data, setData] = useState<UsagePayload>(FIXTURE);
  const [source, setSource] = useState<"fixture" | "api">("fixture");
  const [detailsState, setDetailsState] = useState<UsageDetailsState>(() =>
    isApiMode() ? "loading" : "ready",
  );
  const [breakdown, setBreakdown] = useState<UsageBreakdown | null>(() =>
    isApiMode() ? null : emptyBreakdown(FIXTURE.period),
  );
  const [recent, setRecent] = useState<RecentRequest[] | null>(() => (isApiMode() ? null : []));
  const titles = useCachedVideoTitles();

  useEffect(() => {
    let cancelled = false;
    if (!isApiMode()) {
      return;
    }
    void (async () => {
      try {
        const res = await fetch("/api/v1/usage", { credentials: "include" });
        if (!res.ok) return;
        const body = (await res.json()) as UsagePayload;
        if (!cancelled) {
          setData(body);
          setSource("api");
        }
      } catch {
        // Keep fixture on failure — offline-safe.
      }
    })();
    void (async () => {
      const [details, latest] = await Promise.all([
        readJson<UsageBreakdown>("/api/v1/usage/breakdown"),
        readJson<{ requests: RecentRequest[] }>("/api/v1/usage/recent?limit=20"),
      ]);
      if (cancelled) return;
      setBreakdown(details);
      setRecent(latest?.requests ?? []);
      setDetailsState(details ? "ready" : "error");
    })();
    return () => {
      cancelled = true;
    };
  }, []);

  const est = data.estimated_cost;

  return (
    <div className="max-w-4xl space-y-6">
      <aside
        className="rounded-[var(--radius-panel)] border border-warning/40 bg-surface-muted px-4 py-3 text-sm text-foreground"
        role="note"
        data-testid="cost-estimate-banner"
      >
        <p className="font-medium">Costs shown are estimates</p>
        <p className="mt-1 text-muted-foreground">{est.disclaimer}</p>
        <p className="mt-2 text-xs text-muted-foreground">
          Estimate version: <code>{est.estimate_version}</code>
          {est.is_estimate ? " · is_estimate=true" : null}
        </p>
      </aside>

      <dl className="grid gap-4 sm:grid-cols-2">
        <div className="rounded-[var(--radius-card)] border border-border bg-surface p-4">
          <dt className="text-xs uppercase tracking-wide text-muted-foreground">Period</dt>
          <dd className="mt-1 text-lg font-semibold">{data.period}</dd>
          <dd className="text-xs text-muted-foreground">Source: {source}</dd>
        </div>
        <div className="rounded-[var(--radius-card)] border border-border bg-surface p-4">
          <dt className="text-xs uppercase tracking-wide text-muted-foreground">
            Estimated spend
          </dt>
          <dd className="mt-1 text-lg font-semibold">
            ${est.estimate_usd.toFixed(4)}{" "}
            <span className="text-sm font-normal text-muted-foreground">estimate</span>
          </dd>
          <dd className="text-xs text-muted-foreground">
            Cap ${data.quotas.spend_cap_usd.toFixed(2)}
          </dd>
        </div>
        <div className="rounded-[var(--radius-card)] border border-border bg-surface p-4">
          <dt className="text-xs uppercase tracking-wide text-muted-foreground">Jobs</dt>
          <dd className="mt-1 text-lg font-semibold">
            {data.counts.jobs_used} / {data.quotas.jobs_cap}
          </dd>
        </div>
        <div className="rounded-[var(--radius-card)] border border-border bg-surface p-4">
          <dt className="text-xs uppercase tracking-wide text-muted-foreground">Tokens</dt>
          <dd className="mt-1 text-lg font-semibold">
            {data.counts.tokens_used.toLocaleString()} /{" "}
            {data.quotas.tokens_cap.toLocaleString()}
          </dd>
        </div>
        <div className="rounded-[var(--radius-card)] border border-border bg-surface p-4">
          <dt className="text-xs uppercase tracking-wide text-muted-foreground">Requests</dt>
          <dd className="mt-1 text-lg font-semibold">
            {data.counts.requests_used} / {data.quotas.requests_cap}
          </dd>
        </div>
        <div className="rounded-[var(--radius-card)] border border-border bg-surface p-4">
          <dt className="text-xs uppercase tracking-wide text-muted-foreground">
            Provider runs
          </dt>
          <dd className="mt-1 text-lg font-semibold">{data.counts.provider_runs}</dd>
        </div>
      </dl>

      <UsageDetails state={detailsState} breakdown={breakdown} recent={recent} titles={titles} />
    </div>
  );
}
