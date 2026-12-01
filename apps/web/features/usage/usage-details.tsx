"use client";

import { ArrowDown, ArrowUp } from "lucide-react";
import { useMemo, useState } from "react";

import { EmptyState } from "@/components/patterns/empty-state";
import { ErrorState } from "@/components/patterns/error-state";
import { Alert, AlertDescription, AlertTitle } from "@/components/ui/alert";
import { Badge } from "@/components/ui/badge";
import { Card, CardContent, CardDescription, CardHeader, CardTitle } from "@/components/ui/card";
import { Skeleton } from "@/components/ui/skeleton";
import { cn } from "@/lib/utils";

/** Calls, tokens, and estimated cost for one group of ledger rows. */
export type UsageCallTotals = {
  calls: number;
  tokens_in: number;
  tokens_out: number;
  cost_usd: number;
};

export type UsagePriceGap = { provider: string; model: string; calls: number };

/** `GET /api/v1/usage/breakdown` — one month of the ledger, aggregated. */
export type UsageBreakdown = {
  period: string;
  totals: UsageCallTotals;
  by_day: { date: string; cost_usd: number; tokens: number }[];
  by_operation: (UsageCallTotals & { operation: string })[];
  by_model: (UsageCallTotals & { provider: string; model: string })[];
  by_source: (UsageCallTotals & { source: string })[];
  unpriced_models: UsagePriceGap[];
  fallback_models: UsagePriceGap[];
  refused_calls: number;
  failed_calls: number;
  is_estimate: boolean;
};

/** One request (a lesson, a question...) from `GET /api/v1/usage/recent`. Ids and counts only. */
export type RecentRequest = {
  request_id: string;
  operation: string;
  video_id: string | null;
  thread_id: string | null;
  started_at: string;
  calls: number;
  failed_calls: number;
  refused_calls: number;
  total_tokens: number;
  total_cost_usd: number;
  slowest_operation: string | null;
  slowest_latency_ms: number | null;
};

export type UsageDetailsState = "loading" | "ready" | "error";

export const PRICE_GAP_MESSAGE =
  "Some calls used models missing from the price list. Their cost is shown as a high estimate or not counted.";

export function emptyBreakdown(period: string): UsageBreakdown {
  return {
    period,
    totals: { calls: 0, tokens_in: 0, tokens_out: 0, cost_usd: 0 },
    by_day: [],
    by_operation: [],
    by_model: [],
    by_source: [],
    unpriced_models: [],
    fallback_models: [],
    refused_calls: 0,
    failed_calls: 0,
    is_estimate: true,
  };
}

const OPERATION_LABELS: Record<string, string> = {
  lesson_chat: "Lesson question",
  chat: "Question",
  tutor: "Tutor quiz",
  video_summary: "Video summary",
  transcript_ingest: "Transcript indexing",
  playlist_synthesis: "Course summary",
  "web.lesson_build": "Lesson build",
  "web.lesson_ask": "Lesson question (web)",
  "web.search_plan": "Search plan",
  "web.search_tavily": "Web search",
};

/** A readable name for a request's top-level operation; the raw name when unknown. */
export function operationLabel(operation: string): string {
  if (OPERATION_LABELS[operation]) return OPERATION_LABELS[operation];
  if (operation.startsWith("summary")) return "Summary";
  return operation || "Unknown";
}

export function formatUsd(value: number): string {
  if (value > 0 && value < 0.0001) return "<$0.0001";
  return `$${value.toFixed(4)}`;
}

function formatCount(value: number): string {
  return value.toLocaleString("en-US");
}

function calls(value: number): string {
  return `${formatCount(value)} ${value === 1 ? "call" : "calls"}`;
}

function formatLatency(ms: number | null): string {
  if (ms === null || ms < 0) return "—";
  return ms >= 1000 ? `${(ms / 1000).toFixed(1)} s` : `${ms} ms`;
}

function formatStarted(iso: string): string {
  const date = new Date(iso);
  if (Number.isNaN(date.getTime())) return iso;
  return date.toLocaleString("en-US", {
    month: "short",
    day: "numeric",
    hour: "numeric",
    minute: "2-digit",
    timeZone: "UTC",
  }) + " UTC";
}

/** Every day of `period` (through today for the current month), filled from `byDay`. */
export function periodDays(
  period: string,
  byDay: UsageBreakdown["by_day"],
  today: Date = new Date(),
): { date: string; cost_usd: number; tokens: number }[] {
  const match = /^(\d{4})-(\d{2})$/.exec(period);
  if (!match) return byDay;
  const year = Number(match[1]);
  const month = Number(match[2]);
  const daysInMonth = new Date(Date.UTC(year, month, 0)).getUTCDate();
  const isCurrent = today.getUTCFullYear() === year && today.getUTCMonth() + 1 === month;
  const last = isCurrent ? today.getUTCDate() : daysInMonth;
  const known = new Map(byDay.map((day) => [day.date, day]));
  const out = [];
  for (let day = 1; day <= last; day += 1) {
    const date = `${period}-${String(day).padStart(2, "0")}`;
    out.push(known.get(date) ?? { date, cost_usd: 0, tokens: 0 });
  }
  return out;
}

export function PriceGapBanner({ breakdown }: { breakdown: UsageBreakdown }) {
  const { unpriced_models: unpriced, fallback_models: fallback } = breakdown;
  if (unpriced.length === 0 && fallback.length === 0) return null;
  return (
    <Alert variant="warning" data-testid="price-gap-banner">
      <AlertTitle>Models missing from the price list</AlertTitle>
      <AlertDescription className="text-foreground">
        <p>{PRICE_GAP_MESSAGE}</p>
        <ul className="mt-2 space-y-1">
          {fallback.map((gap) => (
            <li key={`fallback-${gap.provider}-${gap.model}`} className="flex flex-wrap items-center gap-2">
              <code className="break-all text-xs">
                {gap.provider}/{gap.model}
              </code>
              <Badge variant="warning">High estimate</Badge>
              <span className="text-xs text-muted-foreground">{calls(gap.calls)}</span>
            </li>
          ))}
          {unpriced.map((gap) => (
            <li key={`unpriced-${gap.provider}-${gap.model}`} className="flex flex-wrap items-center gap-2">
              <code className="break-all text-xs">
                {gap.provider}/{gap.model}
              </code>
              <Badge variant="danger">Not counted</Badge>
              <span className="text-xs text-muted-foreground">{calls(gap.calls)}</span>
            </li>
          ))}
        </ul>
      </AlertDescription>
    </Alert>
  );
}

export function CostByDayChart({ breakdown }: { breakdown: UsageBreakdown }) {
  const days = useMemo(
    () => periodDays(breakdown.period, breakdown.by_day),
    [breakdown.period, breakdown.by_day],
  );
  const max = Math.max(0, ...days.map((day) => day.cost_usd));
  const total = breakdown.by_day.reduce((sum, day) => sum + day.cost_usd, 0);
  return (
    <Card>
      <CardHeader>
        <CardTitle className="text-base">Cost by day</CardTitle>
        <CardDescription>
          {formatUsd(total)} estimated in {breakdown.period} (UTC days).
        </CardDescription>
      </CardHeader>
      <CardContent>
        {breakdown.by_day.length === 0 ? (
          <p className="text-sm text-muted-foreground">No metered calls in this period.</p>
        ) : (
          <figure className="relative">
            <div
              className="flex h-32 items-end gap-px border-b border-border sm:gap-0.5"
              role="img"
              aria-label={`Estimated cost by day for ${breakdown.period}, highest ${formatUsd(max)}`}
              data-testid="cost-by-day-chart"
            >
              {days.map((day) => {
                const pct = max > 0 ? (day.cost_usd / max) * 100 : 0;
                return (
                  <div
                    key={day.date}
                    className="flex h-full min-w-0 flex-1 items-end"
                    title={`${day.date}: ${formatUsd(day.cost_usd)}, ${formatCount(day.tokens)} tokens`}
                  >
                    <div
                      className={cn(
                        "w-full rounded-t-[2px] bg-primary transition-[height] duration-150 motion-reduce:transition-none",
                        day.cost_usd === 0 && day.tokens > 0 && "bg-primary/30",
                      )}
                      style={{ height: `${day.cost_usd > 0 ? Math.max(pct, 2) : day.tokens > 0 ? 2 : 0}%` }}
                    />
                  </div>
                );
              })}
            </div>
            <figcaption className="mt-1 flex justify-between text-xs text-muted-foreground">
              <span>{days[0]?.date.slice(5)}</span>
              <span>Max {formatUsd(max)}</span>
              <span>{days[days.length - 1]?.date.slice(5)}</span>
            </figcaption>
            <table className="sr-only">
              <caption>Estimated cost by day</caption>
              <thead>
                <tr>
                  <th scope="col">Date</th>
                  <th scope="col">Cost</th>
                  <th scope="col">Tokens</th>
                </tr>
              </thead>
              <tbody>
                {breakdown.by_day.map((day) => (
                  <tr key={day.date}>
                    <td>{day.date}</td>
                    <td>{formatUsd(day.cost_usd)}</td>
                    <td>{formatCount(day.tokens)}</td>
                  </tr>
                ))}
              </tbody>
            </table>
          </figure>
        )}
      </CardContent>
    </Card>
  );
}

type Column<T> = { key: string; label: string; numeric?: boolean; render: (row: T) => React.ReactNode };

function TotalsTable<T extends UsageCallTotals>({
  caption,
  rows,
  first,
  rowKey,
  sortable = false,
  testId,
}: {
  caption: string;
  rows: T[];
  first: Column<T>;
  rowKey: (row: T) => string;
  sortable?: boolean;
  testId: string;
}) {
  const [direction, setDirection] = useState<"desc" | "asc">("desc");
  const sorted = useMemo(() => {
    if (!sortable) return rows;
    const copy = [...rows];
    copy.sort((a, b) => (direction === "desc" ? b.cost_usd - a.cost_usd : a.cost_usd - b.cost_usd));
    return copy;
  }, [rows, sortable, direction]);
  const columns: Column<T>[] = [
    first,
    { key: "calls", label: "Calls", numeric: true, render: (row) => formatCount(row.calls) },
    { key: "in", label: "Tokens in", numeric: true, render: (row) => formatCount(row.tokens_in) },
    { key: "out", label: "Tokens out", numeric: true, render: (row) => formatCount(row.tokens_out) },
  ];
  const SortIcon = direction === "desc" ? ArrowDown : ArrowUp;
  return (
    // `relative`: the screen-reader-only labels inside are absolutely positioned; without a
    // positioned ancestor here they escape the scroll box and widen the page on phones.
    <div className="relative overflow-x-auto">
      <table className="w-full min-w-[30rem] text-left text-sm" data-testid={testId}>
        <caption className="sr-only">{caption}</caption>
        <thead>
          <tr className="border-b border-border text-xs uppercase tracking-wide text-muted-foreground">
            {columns.map((column) => (
              <th
                key={column.key}
                scope="col"
                className={cn("px-2 py-2 font-medium", column.numeric && "text-right")}
              >
                {column.label}
              </th>
            ))}
            <th
              scope="col"
              className="px-2 py-2 text-right font-medium"
              aria-sort={sortable ? (direction === "desc" ? "descending" : "ascending") : undefined}
            >
              {sortable ? (
                <button
                  type="button"
                  className="inline-flex items-center gap-1 rounded-[var(--radius-control)] uppercase tracking-wide hover:text-foreground focus-visible:outline-none focus-visible:ring-2 focus-visible:ring-ring"
                  onClick={() => setDirection((current) => (current === "desc" ? "asc" : "desc"))}
                >
                  Cost
                  <SortIcon className="size-3" aria-hidden="true" />
                  <span className="sr-only">
                    {direction === "desc" ? "sorted high to low, select to sort low to high" : "sorted low to high, select to sort high to low"}
                  </span>
                </button>
              ) : (
                "Cost"
              )}
            </th>
          </tr>
        </thead>
        <tbody>
          {sorted.map((row) => (
            <tr key={rowKey(row)} className="border-b border-border last:border-0">
              {columns.map((column, index) =>
                index === 0 ? (
                  <th key={column.key} scope="row" className="max-w-[14rem] px-2 py-2 font-normal">
                    {column.render(row)}
                  </th>
                ) : (
                  <td key={column.key} className="px-2 py-2 text-right tabular-nums">
                    {column.render(row)}
                  </td>
                ),
              )}
              <td className="px-2 py-2 text-right font-medium tabular-nums">{formatUsd(row.cost_usd)}</td>
            </tr>
          ))}
        </tbody>
      </table>
    </div>
  );
}

export function OperationTable({ breakdown }: { breakdown: UsageBreakdown }) {
  return (
    <Card>
      <CardHeader>
        <CardTitle className="text-base">By operation</CardTitle>
        <CardDescription>Each model or search call, by what it was for.</CardDescription>
      </CardHeader>
      <CardContent>
        {breakdown.by_operation.length === 0 ? (
          <p className="text-sm text-muted-foreground">No metered calls in this period.</p>
        ) : (
          <TotalsTable
            caption="Usage by operation, sortable by estimated cost"
            rows={breakdown.by_operation}
            rowKey={(row) => row.operation}
            first={{
              key: "operation",
              label: "Operation",
              render: (row) => <code className="break-all text-xs">{row.operation}</code>,
            }}
            sortable
            testId="usage-by-operation"
          />
        )}
      </CardContent>
    </Card>
  );
}

export function ModelTable({ breakdown }: { breakdown: UsageBreakdown }) {
  return (
    <Card>
      <CardHeader>
        <CardTitle className="text-base">By model</CardTitle>
        <CardDescription>
          {breakdown.by_source.length > 0
            ? breakdown.by_source
                .map((source) => `${source.source === "web" ? "Web server" : "API"}: ${formatUsd(source.cost_usd)}`)
                .join(" · ")
            : "Provider and model of each call."}
        </CardDescription>
      </CardHeader>
      <CardContent>
        {breakdown.by_model.length === 0 ? (
          <p className="text-sm text-muted-foreground">No metered calls in this period.</p>
        ) : (
          <TotalsTable
            caption="Usage by provider and model"
            rows={breakdown.by_model}
            rowKey={(row) => `${row.provider}/${row.model}`}
            first={{
              key: "model",
              label: "Model",
              render: (row) => (
                <span className="flex flex-col">
                  <code className="break-all text-xs">{row.model}</code>
                  <span className="text-xs text-muted-foreground">{row.provider}</span>
                </span>
              ),
            }}
            testId="usage-by-model"
          />
        )}
      </CardContent>
    </Card>
  );
}

export function RecentRequests({
  requests,
  titles,
}: {
  requests: RecentRequest[];
  /** Video titles the page already holds, by video id. Never fetched for this list. */
  titles?: ReadonlyMap<string, string>;
}) {
  return (
    <Card>
      <CardHeader>
        <CardTitle className="text-base">Recent lessons and questions</CardTitle>
        <CardDescription>What each request cost, newest first (last 30 days).</CardDescription>
      </CardHeader>
      <CardContent>
        {requests.length === 0 ? (
          <p className="text-sm text-muted-foreground">No requests in the last 30 days.</p>
        ) : (
          <ul className="divide-y divide-border" data-testid="recent-requests">
            {requests.map((item) => {
              const title = item.video_id ? titles?.get(item.video_id) : undefined;
              return (
                <li
                  key={item.request_id}
                  className="grid gap-2 py-3 sm:grid-cols-[minmax(0,1fr)_auto] sm:items-start sm:gap-4"
                >
                  <div className="min-w-0">
                    <div className="flex flex-wrap items-center gap-2 font-medium text-foreground">
                      {operationLabel(item.operation)}
                      {item.refused_calls > 0 ? <Badge variant="warning">Refused by budget</Badge> : null}
                      {item.failed_calls > 0 ? (
                        <Badge variant="danger">{formatCount(item.failed_calls)} failed</Badge>
                      ) : null}
                    </div>
                    {title ? <p className="truncate text-sm text-foreground">{title}</p> : null}
                    <p className="text-xs text-muted-foreground">
                      {formatStarted(item.started_at)} · {calls(item.calls)} ·{" "}
                      {formatCount(item.total_tokens)} tokens
                    </p>
                    {item.slowest_operation ? (
                      <p className="text-xs text-muted-foreground">
                        Slowest: <code className="break-all">{item.slowest_operation}</code>{" "}
                        {formatLatency(item.slowest_latency_ms)}
                      </p>
                    ) : null}
                  </div>
                  <p className="text-left text-sm font-semibold tabular-nums sm:text-right">
                    {formatUsd(item.total_cost_usd)}
                    <span className="block text-xs font-normal text-muted-foreground">estimate</span>
                  </p>
                </li>
              );
            })}
          </ul>
        )}
      </CardContent>
    </Card>
  );
}

function DetailsSkeleton() {
  return (
    <div className="space-y-4" role="status" aria-label="Loading usage breakdown" data-testid="usage-details-loading">
      <Skeleton className="h-48 w-full" />
      <Skeleton className="h-40 w-full" />
      <Skeleton className="h-40 w-full" />
      <Skeleton className="h-56 w-full" />
    </div>
  );
}

/** The usage page's breakdown sections: price warning, chart, tables, recent requests. */
export function UsageDetails({
  state,
  breakdown,
  recent,
  titles,
}: {
  state: UsageDetailsState;
  breakdown: UsageBreakdown | null;
  recent: RecentRequest[] | null;
  titles?: ReadonlyMap<string, string>;
}) {
  if (state === "loading") return <DetailsSkeleton />;
  if (state === "error" || !breakdown) {
    return (
      <ErrorState
        title="Usage breakdown unavailable"
        message="The breakdown could not be loaded. The totals above are still current."
      />
    );
  }
  const requests = recent ?? [];
  if (breakdown.totals.calls === 0 && breakdown.refused_calls === 0 && requests.length === 0) {
    return (
      <EmptyState
        title="No metered calls yet"
        description="Lessons, questions, and summaries appear here with their estimated cost once they run."
      />
    );
  }
  return (
    <section className="space-y-4" aria-label="Usage breakdown" data-testid="usage-details">
      <PriceGapBanner breakdown={breakdown} />
      <p className="text-sm text-muted-foreground">
        {calls(breakdown.totals.calls)} · {formatCount(breakdown.refused_calls)} refused by budget ·{" "}
        {formatCount(breakdown.failed_calls)} failed · all costs are estimates from list prices
      </p>
      <CostByDayChart breakdown={breakdown} />
      <OperationTable breakdown={breakdown} />
      <ModelTable breakdown={breakdown} />
      <RecentRequests requests={requests} titles={titles} />
    </section>
  );
}
