import { safeRequestId, thrownStatus, usageEvent, type UsageMeter, type UsageStatus } from "@/lib/server/usage";

export type TopicSource = {
  title: string;
  url: string;
  snippet: string;
  kind: "paper" | "official" | "other";
  provider?: "tavily" | "semantic_scholar" | "openalex";
};

/**
 * How much of each abstract or page excerpt the answer model sees. A full
 * abstract is usually 1,000 to 1,500 characters; 480 cut most papers to their
 * first sentence, which left the web panel with little to explain. The API
 * accepts up to 4,000 characters per snippet.
 */
export const SNIPPET_CHARS = 1_500;

const ACADEMIC =
  /(arxiv\.org|semanticscholar\.org|doi\.org|acm\.org|ieeexplore|ieee\.org|nature\.com|science\.org|springer\.com|nih\.gov|pubmed|openalex\.org|ssrn\.com|acm\.dl)/i;
const OFFICIAL =
  /(^https?:\/\/docs\.|\/docs\/|developer\.|readthedocs\.io|github\.io|rfc-editor\.org|w3\.org|learn\.microsoft\.com|cloud\.google\.com|ai\.google\.dev|platform\.openai\.com|docs\.python\.org|kubernetes\.io|pytorch\.org|tensorflow\.org|huggingface\.co\/docs|nodejs\.org|developer\.mozilla|mdn\.|spec\.|documentation)/i;

function runtimeEnv(name: string): string {
  return (process.env[name] ?? "").trim();
}

export function sourceKind(url: string): TopicSource["kind"] {
  if (ACADEMIC.test(url)) return "paper";
  if (OFFICIAL.test(url)) return "official";
  return "other";
}

export function rankTopicSources(sources: TopicSource[]): TopicSource[] {
  const seen = new Set<string>();
  const unique = sources.filter((source) => {
    const key = source.url.replace(/\/$/, "").toLowerCase();
    if (!source.title || !source.url || seen.has(key)) return false;
    seen.add(key);
    return true;
  });
  const weight = { paper: 0, official: 1, other: 2 };
  const sorted = unique.sort((a, b) => weight[a.kind] - weight[b.kind]);
  const preferred = sorted.filter((source) => source.kind !== "other");
  const extras =
    preferred.length >= 3 ? [] : sorted.filter((source) => source.kind === "other").slice(0, 3 - preferred.length);
  return [...preferred, ...extras].slice(0, 6);
}

function openAlexAbstract(index: Record<string, number[]> | null | undefined): string {
  if (!index) return "";
  const words: string[] = [];
  for (const [word, positions] of Object.entries(index)) {
    for (const position of positions) words[position] = word;
  }
  return words.filter(Boolean).join(" ").slice(0, SNIPPET_CHARS);
}

async function semanticScholar(query: string): Promise<TopicSource[]> {
  const url =
    "https://api.semanticscholar.org/graph/v1/paper/search?limit=4&fields=title,abstract,url,externalIds&query=" +
    encodeURIComponent(query);
  const res = await fetch(url, {
    headers: { accept: "application/json", "user-agent": "LearnLens/0.1 (lesson search)" },
    signal: AbortSignal.timeout(12_000),
  });
  if (!res.ok) return [];
  const body = (await res.json().catch(() => null)) as {
    data?: { title?: string; abstract?: string; url?: string; externalIds?: { DOI?: string } }[];
  } | null;
  return (body?.data ?? []).map((paper) => {
    const doi = paper.externalIds?.DOI;
    const link = paper.url || (doi ? `https://doi.org/${doi}` : "");
    return {
      title: paper.title || "Untitled paper",
      url: link,
      snippet: (paper.abstract || "").slice(0, SNIPPET_CHARS),
      kind: "paper" as const,
      provider: "semantic_scholar" as const,
    };
  }).filter((paper) => paper.url);
}

async function openAlex(query: string): Promise<TopicSource[]> {
  const url =
    "https://api.openalex.org/works?per-page=4&select=display_name,abstract_inverted_index,doi,id&search=" +
    encodeURIComponent(query);
  const res = await fetch(url, {
    headers: { accept: "application/json", "user-agent": "LearnLens/0.1 (lesson search)" },
    signal: AbortSignal.timeout(12_000),
  });
  if (!res.ok) return [];
  const body = (await res.json().catch(() => null)) as {
    results?: { display_name?: string; abstract_inverted_index?: Record<string, number[]>; doi?: string; id?: string }[];
  } | null;
  return (body?.results ?? []).map((work) => ({
    title: work.display_name || "Untitled paper",
    url: work.doi || work.id || "",
    snippet: openAlexAbstract(work.abstract_inverted_index),
    kind: "paper" as const,
    provider: "openalex" as const,
  })).filter((work) => work.url);
}

/** Tavily's per-request price entry in the API's price file. */
const TAVILY_SEARCH_MODEL = "search_basic";

async function tavily(query: string, apiKey: string): Promise<TopicSource[]> {
  return (await tavilyCall(query, apiKey)).sources;
}

async function tavilyCall(
  query: string,
  apiKey: string,
): Promise<{ sources: TopicSource[]; requestId?: string }> {
  const res = await fetch("https://api.tavily.com/search", {
    method: "POST",
    headers: { "content-type": "application/json" },
    body: JSON.stringify({
      api_key: apiKey,
      query: `${query} academic paper OR official documentation OR specification`,
      search_depth: "basic",
      max_results: 6,
      include_answer: false,
    }),
    signal: AbortSignal.timeout(12_000),
  });
  if (!res.ok) throw new TavilyStatusError(res.status);
  const body = (await res.json().catch(() => null)) as {
    results?: { title?: string; url?: string; content?: string }[];
    request_id?: string;
  } | null;
  const sources = (body?.results ?? []).map((result) => ({
    title: result.title || result.url || "Source",
    url: result.url || "",
    snippet: (result.content || "").slice(0, SNIPPET_CHARS),
    kind: sourceKind(result.url || ""),
    provider: "tavily" as const,
  })).filter((result) => result.url);
  return { sources, requestId: safeRequestId(body?.request_id) };
}

class TavilyStatusError extends Error {
  constructor(readonly status: number) {
    super(`Tavily request failed (${status})`);
    this.name = "TavilyStatusError";
  }
}

/**
 * One Tavily search, reserved before and settled after with `unit_count: 1`. A refused
 * reservation skips Tavily: the free sources still run, and the route sees the refusal.
 */
async function meteredTavily(query: string, apiKey: string, meter: UsageMeter): Promise<TopicSource[]> {
  const reservationId = await meter.reserve({
    operation: "web.search_tavily",
    provider: "tavily",
    model: TAVILY_SEARCH_MODEL,
    unit_count: 1,
  });
  if (!reservationId) return [];
  const started = Date.now();
  let status: UsageStatus = "succeeded";
  let requestId: string | undefined;
  try {
    const result = await tavilyCall(query, apiKey);
    requestId = result.requestId;
    return result.sources;
  } catch (error) {
    status = error instanceof TavilyStatusError ? "failed" : thrownStatus(error);
    return [];
  } finally {
    await meter.settle(reservationId, [
      usageEvent({
        provider: "tavily",
        model: TAVILY_SEARCH_MODEL,
        operation: "web.search_tavily",
        attempt: 1,
        status,
        latencyMs: Date.now() - started,
        unitCount: 1,
        requestId,
      }),
    ]);
  }
}

/**
 * Papers and official docs for a query. Semantic Scholar and OpenAlex are free and not metered.
 * Tavily is paid: with a `meter` (every route passes one) it is reserved and settled.
 */
export async function searchTopicSources(
  query: string,
  options: { meter?: UsageMeter } = {},
): Promise<TopicSource[]> {
  const tavilyKey = runtimeEnv("TAVILY_API_KEY");
  const tasks = [semanticScholar(query), openAlex(query)];
  if (tavilyKey) {
    tasks.unshift(options.meter ? meteredTavily(query, tavilyKey, options.meter) : tavily(query, tavilyKey));
  }
  const batches = await Promise.all(tasks.map((task) => task.catch(() => [] as TopicSource[])));
  return rankTopicSources(batches.flat());
}

export function formatTopicSources(sources: TopicSource[]): string {
  if (sources.length === 0) return "";
  return sources
    .map((source, index) => {
      const label = source.kind === "paper" ? "academic paper" : source.kind === "official" ? "official documentation" : "web page";
      return `SOURCE ${index + 1} (${label})\nTitle: ${source.title}\nURL: ${source.url}\nExcerpt: ${source.snippet || "(no excerpt)"}`;
    })
    .join("\n\n");
}
