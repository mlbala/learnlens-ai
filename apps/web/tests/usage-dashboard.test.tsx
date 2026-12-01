import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { act, fireEvent, render, screen, waitFor, within } from "@testing-library/react";
import { afterEach, describe, expect, it, vi } from "vitest";

import { UsageDashboard } from "@/features/usage/usage-dashboard";
import {
  PRICE_GAP_MESSAGE,
  UsageDetails,
  emptyBreakdown,
  periodDays,
  type RecentRequest,
  type UsageBreakdown,
} from "@/features/usage/usage-details";
import { libraryKeys } from "@/lib/library/query";
import { usagePath } from "@/lib/usage/proxy";

const VIDEO_ID = "11111111-1111-4111-8111-111111111111";

const BREAKDOWN: UsageBreakdown = {
  period: "2026-11",
  totals: { calls: 5, tokens_in: 17740, tokens_out: 3850, cost_usd: 0.0018658 },
  by_day: [
    { date: "2026-11-03", cost_usd: 0.0004658, tokens: 2100 },
    { date: "2026-11-06", cost_usd: 0.0014, tokens: 19500 },
  ],
  by_operation: [
    { operation: "lesson_chat.answer", calls: 1, tokens_in: 1200, tokens_out: 300, cost_usd: 0.00036 },
    { operation: "web.lesson_build", calls: 2, tokens_in: 16000, tokens_out: 3500, cost_usd: 0.0014 },
    { operation: "lesson_chat.judge", calls: 1, tokens_in: 500, tokens_out: 50, cost_usd: 0.000105 },
  ],
  by_model: [
    { provider: "gemini", model: "gemini-2.5-flash-lite-preview", calls: 1, tokens_in: 8000, tokens_out: 1500, cost_usd: 0.0014 },
    { provider: "openai", model: "gpt-4o-mini", calls: 2, tokens_in: 1700, tokens_out: 350, cost_usd: 0.000465 },
  ],
  by_source: [
    { source: "web", calls: 2, tokens_in: 16000, tokens_out: 3500, cost_usd: 0.0014 },
    { source: "api", calls: 3, tokens_in: 1740, tokens_out: 350, cost_usd: 0.0004658 },
  ],
  unpriced_models: [{ provider: "gemini", model: "gemini-9-unknown", calls: 1 }],
  fallback_models: [{ provider: "gemini", model: "gemini-2.5-flash-lite-preview", calls: 1 }],
  refused_calls: 1,
  failed_calls: 1,
  is_estimate: true,
};

const RECENT: RecentRequest[] = [
  {
    request_id: "b".repeat(32),
    operation: "web.lesson_build",
    video_id: null,
    thread_id: null,
    started_at: "2026-11-06T14:00:00Z",
    calls: 2,
    failed_calls: 0,
    refused_calls: 0,
    total_tokens: 19500,
    total_cost_usd: 0.0014,
    slowest_operation: "web.lesson_build",
    slowest_latency_ms: 12000,
  },
  {
    request_id: "a".repeat(32),
    operation: "lesson_chat",
    video_id: VIDEO_ID,
    thread_id: "t-1",
    started_at: "2026-11-03T09:00:00Z",
    calls: 3,
    failed_calls: 1,
    refused_calls: 0,
    total_tokens: 2100,
    total_cost_usd: 0.0004658,
    slowest_operation: "lesson_chat.answer",
    slowest_latency_ms: 2400,
  },
];

function setWidth(width: number) {
  Object.defineProperty(window, "innerWidth", { configurable: true, value: width });
  window.dispatchEvent(new Event("resize"));
}

afterEach(() => {
  vi.unstubAllEnvs();
  vi.unstubAllGlobals();
  vi.restoreAllMocks();
});

describe("UsageDashboard", () => {
  it("labels costs as estimates", () => {
    render(<UsageDashboard />);
    expect(screen.getByTestId("cost-estimate-banner")).toHaveTextContent(
      /estimates/i,
    );
    expect(screen.getByText(/not live vendor pricing/i)).toBeInTheDocument();
    expect(
      screen.getAllByText(/v0-placeholder-not-live-rates/).length,
    ).toBeGreaterThan(0);
  });

  it("keeps the summary sections and shows the empty breakdown in fixture mode", () => {
    render(<UsageDashboard />);
    expect(screen.getByText("Estimated spend")).toBeInTheDocument();
    expect(screen.getByText("Provider runs")).toBeInTheDocument();
    expect(screen.getByText("No metered calls yet")).toBeInTheDocument();
    expect(screen.queryByTestId("price-gap-banner")).not.toBeInTheDocument();
  });

  it("loads the breakdown and recent requests in API mode, with titles it already has", async () => {
    vi.stubEnv("NEXT_PUBLIC_LIBRARY_MODE", "api");
    const urls: string[] = [];
    let release: () => void = () => {};
    const gate = new Promise<void>((resolve) => {
      release = resolve;
    });
    vi.stubGlobal(
      "fetch",
      vi.fn(async (input: string) => {
        urls.push(input);
        await gate;
        if (input.startsWith("/api/v1/usage/breakdown")) return Response.json(BREAKDOWN);
        if (input.startsWith("/api/v1/usage/recent")) return Response.json({ requests: RECENT });
        return Response.json({}, { status: 404 });
      }),
    );
    const client = new QueryClient();
    // The library list is already cached from an earlier page: its title is reused.
    client.setQueryData(libraryKeys.videos({}), {
      pages: [{ items: [{ id: VIDEO_ID, title: "Gradient descent basics" }] }],
    });
    render(
      <QueryClientProvider client={client}>
        <UsageDashboard />
      </QueryClientProvider>,
    );
    expect(screen.getByTestId("usage-details-loading")).toBeInTheDocument();
    await act(async () => release());
    await waitFor(() => expect(screen.getByTestId("usage-details")).toBeInTheDocument());
    expect(urls).toEqual(
      expect.arrayContaining(["/api/v1/usage", "/api/v1/usage/breakdown", "/api/v1/usage/recent?limit=20"]),
    );
    expect(screen.getByText("Gradient descent basics")).toBeInTheDocument();
    expect(screen.getByTestId("price-gap-banner")).toHaveTextContent(PRICE_GAP_MESSAGE);
  });

  it("shows an error state when the breakdown cannot load", async () => {
    vi.stubEnv("NEXT_PUBLIC_LIBRARY_MODE", "api");
    vi.stubGlobal("fetch", vi.fn(async () => Response.json({}, { status: 503 })));
    render(<UsageDashboard />);
    expect(await screen.findByText("Usage breakdown unavailable")).toBeInTheDocument();
    // The existing sections still render.
    expect(screen.getByTestId("cost-estimate-banner")).toBeInTheDocument();
  });
});

describe("UsageDetails", () => {
  it("warns about unpriced and fallback-priced models with the exact message", () => {
    render(<UsageDetails state="ready" breakdown={BREAKDOWN} recent={RECENT} />);
    const banner = screen.getByTestId("price-gap-banner");
    expect(banner).toHaveTextContent(
      "Some calls used models missing from the price list. Their cost is shown as a high estimate or not counted.",
    );
    expect(within(banner).getByText("gemini/gemini-9-unknown")).toBeInTheDocument();
    expect(within(banner).getByText("Not counted")).toBeInTheDocument();
    expect(within(banner).getByText("gemini/gemini-2.5-flash-lite-preview")).toBeInTheDocument();
    expect(within(banner).getByText("High estimate")).toBeInTheDocument();
  });

  it("shows no warning when every model is priced", () => {
    render(
      <UsageDetails
        state="ready"
        breakdown={{ ...BREAKDOWN, unpriced_models: [], fallback_models: [] }}
        recent={RECENT}
      />,
    );
    expect(screen.queryByTestId("price-gap-banner")).not.toBeInTheDocument();
  });

  it("sorts the operation table by cost and toggles the order", () => {
    render(<UsageDetails state="ready" breakdown={BREAKDOWN} recent={RECENT} />);
    const table = screen.getByTestId("usage-by-operation");
    const order = () =>
      within(table)
        .getAllByRole("rowheader")
        .map((cell) => cell.textContent);
    expect(order()).toEqual(["web.lesson_build", "lesson_chat.answer", "lesson_chat.judge"]);
    const header = within(table).getByRole("columnheader", { name: /cost/i });
    expect(header).toHaveAttribute("aria-sort", "descending");
    fireEvent.click(within(header).getByRole("button"));
    expect(order()).toEqual(["lesson_chat.judge", "lesson_chat.answer", "web.lesson_build"]);
    expect(header).toHaveAttribute("aria-sort", "ascending");
  });

  it("lists models and recent requests with cost, calls, and the slowest call", () => {
    render(<UsageDetails state="ready" breakdown={BREAKDOWN} recent={RECENT} />);
    const models = screen.getByTestId("usage-by-model");
    expect(within(models).getByText("gpt-4o-mini")).toBeInTheDocument();
    expect(screen.getByText(/Web server: \$0\.0014/)).toBeInTheDocument();
    const recent = screen.getByTestId("recent-requests");
    const items = within(recent).getAllByRole("listitem");
    expect(items).toHaveLength(2);
    expect(items[0]).toHaveTextContent("Lesson build");
    expect(items[0]).toHaveTextContent("$0.0014");
    expect(items[0]).toHaveTextContent("12.0 s");
    expect(items[1]).toHaveTextContent("Lesson question");
    expect(items[1]).toHaveTextContent("1 failed");
    expect(items[1]).toHaveTextContent("lesson_chat.answer");
    expect(items[1]).toHaveTextContent("2.4 s");
    // No titles are known here, so none are shown.
    expect(items[1]).not.toHaveTextContent("Gradient descent");
  });

  it("draws one bar per day of the month and a screen-reader table", () => {
    render(<UsageDetails state="ready" breakdown={BREAKDOWN} recent={RECENT} />);
    const chart = screen.getByTestId("cost-by-day-chart");
    expect(chart.children).toHaveLength(30);
    expect(chart).toHaveAccessibleName(/Estimated cost by day for 2026-11/);
    expect(screen.getByRole("table", { name: "Estimated cost by day" })).toBeInTheDocument();
  });

  it("fills missing days and stops at today in the current month", () => {
    const days = periodDays("2026-12", [{ date: "2026-12-02", cost_usd: 1, tokens: 5 }], new Date("2026-12-04T10:00:00Z"));
    expect(days.map((day) => day.date)).toEqual(["2026-12-01", "2026-12-02", "2026-12-03", "2026-12-04"]);
    expect(days[1]).toEqual({ date: "2026-12-02", cost_usd: 1, tokens: 5 });
  });

  it("has loading, empty, and error states", () => {
    const { rerender } = render(<UsageDetails state="loading" breakdown={null} recent={null} />);
    expect(screen.getByRole("status", { name: "Loading usage breakdown" })).toBeInTheDocument();
    rerender(<UsageDetails state="ready" breakdown={emptyBreakdown("2026-12")} recent={[]} />);
    expect(screen.getByText("No metered calls yet")).toBeInTheDocument();
    rerender(<UsageDetails state="error" breakdown={null} recent={null} />);
    expect(screen.getByText("Usage breakdown unavailable")).toBeInTheDocument();
  });

  it.each([375, 768, 1280])("renders every section at %ipx wide", (width) => {
    setWidth(width);
    render(<UsageDetails state="ready" breakdown={BREAKDOWN} recent={RECENT} />);
    expect(screen.getByTestId("cost-by-day-chart")).toBeInTheDocument();
    for (const id of ["usage-by-operation", "usage-by-model"]) {
      // Wide tables scroll inside their card instead of widening the page.
      expect(screen.getByTestId(id).parentElement).toHaveClass("overflow-x-auto");
    }
    expect(screen.getByTestId("recent-requests")).toBeInTheDocument();
  });
});

describe("usage proxy paths", () => {
  it("forwards only a valid period and limit", () => {
    const req = (query: string) => new Request(`http://localhost/api/v1/usage/breakdown${query}`);
    expect(usagePath("/api/v1/usage/breakdown", req("?period=2026-11"))).toBe(
      "/api/v1/usage/breakdown?period=2026-11",
    );
    expect(usagePath("/api/v1/usage/recent", req("?limit=20&x=1"))).toBe("/api/v1/usage/recent?limit=20");
    expect(usagePath("/api/v1/usage/recent", req("?limit=500&period=11-2026"))).toBe("/api/v1/usage/recent");
  });
});
