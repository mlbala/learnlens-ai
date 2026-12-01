// @vitest-environment node
import { readdirSync, readFileSync, statSync } from "node:fs";
import path from "node:path";

import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";

import { POST as geminiAsk } from "@/app/api/gemini-ask/route";
import { POST as geminiLesson } from "@/app/api/gemini-lesson/route";
import { POST as lessonChat } from "@/app/api/lesson-chat/route";
import { resetGeminiModelCache } from "@/lib/lesson/gemini-models";
import { LESSON_PROMPT } from "@/lib/lesson/lesson-reply";
import { estimateTokens, newTraceparent, readGeminiUsage } from "@/lib/server/usage";

const API = "http://api.test";
const TOKEN = "test-internal-usage-token";
const GEMINI = "generativelanguage.googleapis.com";
const TAVILY = "api.tavily.com";
const COOKIE = "ll_access=a; ll_refresh=r; ll_csrf=tok";
const LESSON_VIDEO = "11111111-1111-4111-8111-111111111111";
const TRANSCRIPT =
  "Gradient descent lowers the loss by stepping against the gradient. The learning rate sets the step size.";
const QUESTION = "What does the learning rate do in gradient descent?";
const BUDGET_MESSAGE = "This workspace has used its AI budget for this month.";
const LESSON = {
  title: "Gradient descent",
  summary: "How gradient descent works.",
  key_points: ["Step against the gradient"],
  transcript: TRANSCRIPT,
};
const USAGE = {
  promptTokenCount: 12_000,
  candidatesTokenCount: 3_000,
  cachedContentTokenCount: 2_000,
  thoughtsTokenCount: 100,
};

type Call = { url: string; init: RequestInit };
type Json = Record<string, unknown>;
type UsageApi = {
  reserve?: (body: Json) => Response | Promise<Response>;
  settle?: (body: Json, attempt: number) => Response | Promise<Response>;
};
type GeminiReply = (model: string, body: string) => Response | Promise<Response>;

function cookieOf(init: RequestInit, name: string): string | undefined {
  const header = (init.headers as Record<string, string> | undefined)?.cookie ?? "";
  for (const part of header.split(";")) {
    const [key, ...rest] = part.trim().split("=");
    if (key === name) return rest.join("=");
  }
  return undefined;
}

function geminiText(text: string, usage: Json | null = USAGE): Response {
  return Response.json({
    candidates: [{ finishReason: "STOP", content: { parts: [{ text }] } }],
    ...(usage ? { usageMetadata: usage, responseId: "resp-1" } : {}),
  });
}

function busy(): Response {
  return Response.json(
    { error: { code: 503, message: "This model is currently experiencing high demand." } },
    { status: 503 },
  );
}

/** Gemini answers by prompt: a lesson build, a search plan, or a lesson answer. */
const defaultGemini: GeminiReply = (_model, body) => {
  if (body.includes("fileData")) return geminiText(JSON.stringify(LESSON));
  if (body.includes("Write web search terms")) {
    return geminiText(
      JSON.stringify({
        queries: ["gradient descent learning rate"],
        keywords: ["gradient descent", "learning rate", "loss"],
      }),
      { promptTokenCount: 300, candidatesTokenCount: 40 },
    );
  }
  return geminiText(JSON.stringify({ lesson: [{ heading: "Answer", body: "It steps against the gradient." }] }));
};

/** A fake network: FastAPI by path, Gemini and the search providers by host. Every request is recorded. */
function network(options: { usage?: UsageApi; gemini?: GeminiReply; apiDown?: (path: string) => boolean } = {}) {
  const calls: Call[] = [];
  const reserves: Json[] = [];
  const settles: Json[] = [];
  const geminiFn = options.gemini ?? defaultGemini;
  const fetchMock = vi.fn(async (input: string | URL | Request, init: RequestInit = {}) => {
    const url = String(input instanceof Request ? input.url : input);
    calls.push({ url, init });
    if (url.startsWith(API)) {
      const apiPath = url.slice(API.length);
      if (options.apiDown?.(apiPath)) throw new TypeError("fetch failed");
      const headers = init.headers as Record<string, string>;
      if (apiPath === "/api/v1/me") {
        return cookieOf(init, "ll_access") === "a"
          ? Response.json({ id: "u1" })
          : Response.json({ error: { code: "UNAUTHENTICATED" } }, { status: 401 });
      }
      if (apiPath === "/api/v1/usage/reserve" || apiPath === "/api/v1/usage/settle") {
        if (headers["x-learnlens-internal"] !== TOKEN) {
          return Response.json({ error: { code: "INTERNAL_CALLER_REQUIRED" } }, { status: 403 });
        }
        expect(headers["x-csrf-token"]).toBe("tok");
        expect(cookieOf(init, "ll_access")).toBe("a");
        const body = JSON.parse(String(init.body)) as Json;
        if (apiPath === "/api/v1/usage/reserve") {
          reserves.push(body);
          return options.usage?.reserve
            ? options.usage.reserve(body)
            : Response.json({ reservation_id: `res-${reserves.length}` });
        }
        settles.push(body);
        return options.usage?.settle
          ? options.usage.settle(body, settles.length)
          : Response.json({ reservation_id: body.reservation_id, recorded: 1 });
      }
      if (apiPath.endsWith("/prepare")) return Response.json({ packed_history: "" });
      if (apiPath.endsWith("/retrieve")) {
        return Response.json({
          decision: "lesson_only",
          video_covered: true,
          passages: [{ id: "p1", evidence_origin: "video_transcript", text: TRANSCRIPT }],
        });
      }
      if (apiPath.endsWith("/messages")) {
        return Response.json({
          user_message: { id: "m1", role: "user" },
          assistant_message: { id: "m2", role: "assistant" },
        });
      }
      return Response.json({ error: { code: "NOT_FOUND" } }, { status: 404 });
    }
    if (url.includes(GEMINI)) {
      if (url.includes("/models?")) {
        return Response.json({
          models: ["gemini-3.5-flash-lite", "gemini-3.1-flash-lite"].map((name) => ({
            name: `models/${name}`,
            supportedGenerationMethods: ["generateContent"],
          })),
        });
      }
      const model = decodeURIComponent(url.split("/models/")[1]!.split(":")[0]!);
      return geminiFn(model, String(init.body ?? ""));
    }
    if (url.includes(TAVILY)) {
      return Response.json({
        request_id: "tvly-1",
        results: [{ title: "Paper", url: "https://arxiv.org/abs/1", content: "Abstract" }],
      });
    }
    if (url.includes("api.semanticscholar.org")) return Response.json({ data: [] });
    if (url.includes("api.openalex.org")) return Response.json({ results: [] });
    throw new Error(`unexpected fetch ${url}`);
  });
  vi.stubGlobal("fetch", fetchMock);
  return {
    calls,
    reserves,
    settles,
    paid: () => calls.filter((call) => call.url.includes(GEMINI) || call.url.includes(TAVILY)),
    index: (match: (url: string) => boolean) => calls.findIndex((call) => match(call.url)),
  };
}

function post(url: string, body: Json): Request {
  return new Request(`http://localhost${url}`, {
    method: "POST",
    headers: { "content-type": "application/json", cookie: COOKIE },
    body: JSON.stringify(body),
  });
}

const lessonRequest = () => post("/api/gemini-lesson", { videoId: "dQw4w9WgXcQ" });
const askRequest = (externalSearch = true) =>
  post("/api/gemini-ask", { question: QUESTION, transcript: TRANSCRIPT, title: "Gradient descent", externalSearch });
const chatRequest = (externalSearch = true) =>
  post("/api/lesson-chat", {
    videoId: LESSON_VIDEO,
    question: QUESTION,
    transcript: TRANSCRIPT,
    title: "Gradient descent",
    externalSearch,
  });

const ROUTES = [
  { name: "gemini-lesson", call: () => geminiLesson(lessonRequest()) },
  { name: "gemini-ask", call: () => geminiAsk(askRequest()) },
  { name: "lesson-chat", call: () => lessonChat(chatRequest()) },
  { name: "lesson-chat without web search", call: () => lessonChat(chatRequest(false)) },
] as const;

function events(settle: Json): Json[] {
  return settle.events as Json[];
}

/** Text that must never reach the usage endpoints or their logs. */
const PRIVATE_TEXT = [TRANSCRIPT, QUESTION, "steps against the gradient", "Gradient descent", "Abstract", LESSON_PROMPT.slice(0, 40)];

function expectNoText(serialized: string) {
  for (const text of PRIVATE_TEXT) expect(serialized).not.toContain(text);
  expect(serialized).not.toMatch(/"cost/);
}

beforeEach(() => {
  resetGeminiModelCache();
  vi.stubEnv("API_INTERNAL_URL", API);
  vi.stubEnv("GEMINI_API_KEY", "test-gemini-key");
  vi.stubEnv("TAVILY_API_KEY", "test-tavily-key");
  vi.stubEnv("AI_CHAT_MODEL", "gemini-3.5-flash-lite");
  vi.stubEnv("INTERNAL_USAGE_TOKEN", TOKEN);
  vi.spyOn(console, "info").mockImplementation(() => {});
});

afterEach(() => {
  vi.unstubAllGlobals();
  vi.unstubAllEnvs();
  vi.restoreAllMocks();
});

describe("gemini-lesson meters every attempt", () => {
  it("reserves once before any Gemini request, then settles one event per attempt", async () => {
    const net = network({
      gemini: (model) => (model === "gemini-3.5-flash-lite" ? busy() : geminiText(JSON.stringify(LESSON))),
    });
    const response = await geminiLesson(lessonRequest());
    expect(response.status).toBe(200);
    expect((await response.json()).model).toBe("gemini-3.1-flash-lite");

    expect(net.reserves).toEqual([
      {
        operation: "web.lesson_build",
        provider: "gemini",
        model: "gemini-3.5-flash-lite",
        est_input_tokens: estimateTokens(LESSON_PROMPT),
        max_output_tokens: 16_384,
      },
    ]);
    const reserveAt = net.index((url) => url.endsWith("/api/v1/usage/reserve"));
    expect(reserveAt).toBeGreaterThan(0);
    expect(reserveAt).toBeLessThan(net.index((url) => url.includes(GEMINI)));

    expect(net.settles).toHaveLength(1);
    const [settle] = net.settles;
    expect(settle!.reservation_id).toBe("res-1");
    const [first, second] = events(settle!);
    expect(events(settle!)).toHaveLength(2);
    expect(first).toMatchObject({
      provider: "gemini",
      model: "gemini-3.5-flash-lite",
      operation: "web.lesson_build",
      attempt: 1,
      status: "failed",
    });
    expect(first).not.toHaveProperty("input_tokens");
    expect(first).not.toHaveProperty("output_tokens");
    expect(second).toMatchObject({
      model: "gemini-3.1-flash-lite",
      operation: "web.lesson_build",
      attempt: 2,
      status: "succeeded",
      input_tokens: 12_000,
      output_tokens: 3_000,
      cached_tokens: 2_000,
      thinking_tokens: 100,
      request_id: "resp-1",
    });
    expect(first!.idempotency_key).not.toBe(second!.idempotency_key);
    for (const item of [first, second]) {
      expect(String(item!.idempotency_key)).toMatch(/^[0-9a-f-]{36}$/);
      expect(typeof item!.latency_ms).toBe("number");
    }
    expectNoText(JSON.stringify([net.reserves, net.settles]));
  });

  it("reports an attempt with no response as a timeout with no tokens", async () => {
    const net = network({
      gemini: (model) => {
        if (model === "gemini-3.5-flash-lite") {
          throw new DOMException("The operation was aborted due to timeout", "TimeoutError");
        }
        return geminiText(JSON.stringify(LESSON));
      },
    });
    const response = await geminiLesson(lessonRequest());
    expect(response.status).toBe(200);
    const [timedOut, ok] = events(net.settles[0]!);
    expect(timedOut).toMatchObject({ attempt: 1, status: "timeout" });
    expect(timedOut).not.toHaveProperty("input_tokens");
    expect(ok).toMatchObject({ attempt: 2, status: "succeeded", input_tokens: 12_000 });
  });

  it("settles a build that failed on every model", async () => {
    const net = network({
      gemini: () => Response.json({ error: { message: "Permission denied" } }, { status: 403 }),
    });
    const response = await geminiLesson(lessonRequest());
    expect(response.status).toBe(502);
    expect(events(net.settles[0]!)).toEqual([
      expect.objectContaining({ attempt: 1, status: "failed", model: "gemini-3.5-flash-lite" }),
    ]);
  });
});

describe("gemini-ask and lesson-chat meter each paid call", () => {
  it("gemini-ask reserves and settles Tavily and Gemini with their counts", async () => {
    const net = network();
    const response = await geminiAsk(askRequest());
    expect(response.status).toBe(200);
    expect(JSON.parse((await response.json()).answer).lesson[0].body).toContain("gradient");

    expect(net.reserves.map((item) => item.operation)).toEqual(["web.search_tavily", "web.lesson_ask"]);
    expect(net.reserves[0]).toEqual({
      operation: "web.search_tavily",
      provider: "tavily",
      model: "search_basic",
      unit_count: 1,
    });
    expect(net.reserves[1]).toMatchObject({
      provider: "gemini",
      model: "gemini-3.5-flash-lite",
      max_output_tokens: 3072,
    });
    expect(Number(net.reserves[1]!.est_input_tokens)).toBeGreaterThan(0);
    const settled = net.settles.flatMap(events);
    expect(settled).toEqual(
      expect.arrayContaining([
        expect.objectContaining({ operation: "web.search_tavily", unit_count: 1, status: "succeeded", request_id: "tvly-1" }),
        expect.objectContaining({ operation: "web.lesson_ask", status: "succeeded", input_tokens: 12_000, output_tokens: 3_000 }),
      ]),
    );
    expectNoText(JSON.stringify([net.reserves, net.settles]));
  });

  it("lesson-chat reserves around the search plan, the Tavily request, and the answer", async () => {
    const net = network();
    const response = await lessonChat(chatRequest());
    expect(response.status).toBe(200);
    expect(net.reserves.map((item) => item.operation)).toEqual([
      "web.search_plan",
      "web.search_tavily",
      "web.lesson_ask",
    ]);
    expect(net.reserves[0]).toMatchObject({ provider: "gemini", max_output_tokens: 400 });
    const settled = net.settles.flatMap(events);
    expect(settled.map((item) => item.operation)).toEqual(
      expect.arrayContaining(["web.search_plan", "web.search_tavily", "web.lesson_ask"]),
    );
    expect(settled.find((item) => item.operation === "web.search_plan")).toMatchObject({
      input_tokens: 300,
      output_tokens: 40,
      cached_tokens: 0,
      thinking_tokens: 0,
    });
    expect(settled.find((item) => item.operation === "web.search_tavily")).toMatchObject({ unit_count: 1 });
    // Each paid call's reserve comes before its request.
    const reserveAts = net.calls.flatMap((call, i) => (call.url.endsWith("/usage/reserve") ? [i] : []));
    const paidAts = net.calls.flatMap((call, i) => (call.url.includes(GEMINI) || call.url.includes(TAVILY) ? [i] : []));
    expect(reserveAts[0]!).toBeLessThan(paidAts[0]!);
    expect(reserveAts).toHaveLength(paidAts.length);
    expectNoText(JSON.stringify([net.reserves, net.settles]));
  });

  it("the stored web_search plan carries no token counts", async () => {
    const net = network();
    await lessonChat(chatRequest());
    const saved = net.calls.find((call) => call.url.endsWith("/messages"));
    const body = JSON.parse(String(saved!.init.body)) as { answer: { web_search: Json } };
    expect(Object.keys(body.answer.web_search).sort()).toEqual(["accepted", "keywords", "note", "queries", "score"]);
  });
});

describe.each(ROUTES)("$name fails closed before a paid call", ({ call }) => {
  it("returns the budget message and calls neither Gemini nor Tavily when the budget is used up", async () => {
    const net = network({
      usage: {
        reserve: () =>
          Response.json(
            { error: { code: "WORKSPACE_SPEND_QUOTA_EXCEEDED", message: BUDGET_MESSAGE, request_id: "r" } },
            { status: 402 },
          ),
      },
    });
    const response = await call();
    expect(response.status).toBe(402);
    expect(await response.json()).toEqual({
      error: { code: "WORKSPACE_SPEND_QUOTA_EXCEEDED", message: BUDGET_MESSAGE },
    });
    expect(net.calls.filter((item) => item.url.includes(GEMINI))).toEqual([]);
    expect(net.calls.filter((item) => item.url.includes(TAVILY))).toEqual([]);
    expect(net.settles).toEqual([]);
  });

  it("passes on a token-cap refusal as 429", async () => {
    const net = network({
      usage: {
        reserve: () =>
          Response.json(
            { error: { code: "WORKSPACE_TOKEN_QUOTA_EXCEEDED", message: BUDGET_MESSAGE } },
            { status: 429 },
          ),
      },
    });
    const response = await call();
    expect(response.status).toBe(429);
    expect((await response.json()).error.message).toBe(BUDGET_MESSAGE);
    expect(net.paid()).toEqual([]);
  });

  it("returns 503 and makes no paid call when the API is down at reserve time", async () => {
    const net = network({ apiDown: (apiPath) => apiPath === "/api/v1/usage/reserve" });
    const response = await call();
    expect(response.status).toBe(503);
    expect((await response.json()).error.code).toBe("API_UNAVAILABLE");
    expect(net.paid()).toEqual([]);
  });

  it("returns 503 and makes no paid call when reserve fails on the API", async () => {
    const net = network({ usage: { reserve: () => Response.json({ error: {} }, { status: 500 }) } });
    const response = await call();
    expect(response.status).toBe(503);
    expect(net.paid()).toEqual([]);
  });

  it("returns 503 and makes no paid call when the web has no INTERNAL_USAGE_TOKEN", async () => {
    vi.stubEnv("INTERNAL_USAGE_TOKEN", "");
    const net = network();
    const response = await call();
    expect(response.status).toBe(503);
    expect(net.paid()).toEqual([]);
    expect(net.reserves).toEqual([]);
  });
});

describe("settle fails open after a paid call", () => {
  const failingSettle: UsageApi = { settle: () => Response.json({ error: {} }, { status: 500 }) };

  function settleLogs(warn: ReturnType<typeof vi.spyOn>): Json[] {
    return warn.mock.calls
      .map(([line]) => {
        try {
          return JSON.parse(String(line)) as Json;
        } catch {
          return {};
        }
      })
      .filter((line) => line.event === "usage_settle_failed");
  }

  it("still returns the lesson, retries settle once, and logs usage_settle_failed once", async () => {
    const warn = vi.spyOn(console, "warn").mockImplementation(() => {});
    const net = network({ usage: failingSettle });
    const response = await geminiLesson(lessonRequest());
    expect(response.status).toBe(200);
    expect((await response.json()).summary).toBe("How gradient descent works.");

    expect(net.settles).toHaveLength(2);
    // The retry resends the same per-attempt keys, so a late first delivery cannot double count.
    expect(events(net.settles[1]!).map((item) => item.idempotency_key)).toEqual(
      events(net.settles[0]!).map((item) => item.idempotency_key),
    );
    const logs = settleLogs(warn);
    expect(logs).toHaveLength(1);
    expect(logs[0]).toMatchObject({
      event: "usage_settle_failed",
      attempts: [
        expect.objectContaining({
          operation: "web.lesson_build",
          model: "gemini-3.5-flash-lite",
          input_tokens: 12_000,
          output_tokens: 3_000,
        }),
      ],
    });
    expectNoText(JSON.stringify(warn.mock.calls));
  });

  it("still returns the answer from gemini-ask when the API is unreachable at settle time", async () => {
    const warn = vi.spyOn(console, "warn").mockImplementation(() => {});
    const net = network({ apiDown: (apiPath) => apiPath === "/api/v1/usage/settle" });
    const response = await geminiAsk(askRequest(false));
    expect(response.status).toBe(200);
    expect(JSON.parse((await response.json()).answer).lesson[0].body).toContain("gradient");
    expect(net.calls.filter((call) => call.url.endsWith("/usage/settle"))).toHaveLength(2);
    expect(settleLogs(warn)).toHaveLength(1);
    expectNoText(JSON.stringify(warn.mock.calls));
  });

  it("still saves the lesson-chat answer when every settle fails", async () => {
    const warn = vi.spyOn(console, "warn").mockImplementation(() => {});
    const net = network({ usage: failingSettle });
    const response = await lessonChat(chatRequest());
    expect(response.status).toBe(200);
    expect(net.calls.some((call) => call.url.endsWith("/messages"))).toBe(true);
    // Three paid calls, each settled twice and logged once.
    expect(net.settles).toHaveLength(6);
    expect(settleLogs(warn)).toHaveLength(3);
  });
});

describe("Gemini keys stay out of URLs", () => {
  it("sends the key only as x-goog-api-key on every Gemini request", async () => {
    const net = network();
    await geminiLesson(lessonRequest());
    await geminiAsk(askRequest());
    await lessonChat(chatRequest());
    const gemini = net.calls.filter((call) => call.url.includes(GEMINI));
    expect(gemini.length).toBeGreaterThanOrEqual(4);
    for (const call of gemini) {
      expect(call.url).not.toContain("key=");
      expect(call.url).not.toContain("test-gemini-key");
      expect(new Headers(call.init.headers).get("x-goog-api-key")).toBe("test-gemini-key");
    }
  });

  it("no Gemini URL in the web source carries key=", () => {
    const root = path.resolve(__dirname, "..");
    const files: string[] = [];
    const walk = (dir: string) => {
      for (const name of readdirSync(dir)) {
        if (["node_modules", ".next", "tests"].includes(name)) continue;
        const full = path.join(dir, name);
        if (statSync(full).isDirectory()) walk(full);
        else if (/\.(ts|tsx)$/.test(name)) files.push(full);
      }
    };
    walk(path.join(root, "app"));
    walk(path.join(root, "lib"));
    const offenders = files.filter((file) => {
      const source = readFileSync(file, "utf8");
      return source.includes(GEMINI) && /[?&]key=/.test(source);
    });
    expect(offenders).toEqual([]);
  });
});

describe("one trace per web request (session 14)", () => {
  const TRACEPARENT_RE = /^00-[0-9a-f]{32}-[0-9a-f]{16}-01$/;
  const traceparentOf = (call: Call) =>
    (call.init.headers as Record<string, string> | undefined)?.traceparent;

  it("lesson-chat sends one traceparent on reserve, settle, and its other API calls", async () => {
    const net = network();
    const response = await lessonChat(chatRequest());
    expect(response.status).toBe(200);
    const apiCalls = net.calls.filter(
      (call) => call.url.startsWith(API) && !call.url.endsWith("/api/v1/me"),
    );
    const usageCalls = apiCalls.filter((call) => call.url.includes("/api/v1/usage/"));
    expect(usageCalls.length).toBeGreaterThanOrEqual(6);
    const sent = new Set(apiCalls.map(traceparentOf));
    expect(sent.size).toBe(1);
    const [traceparent] = [...sent];
    expect(traceparent).toMatch(TRACEPARENT_RE);
    expect(apiCalls.map((call) => call.url.slice(API.length))).toEqual(
      expect.arrayContaining([
        `/api/v1/lesson-chat/videos/${LESSON_VIDEO}/prepare`,
        `/api/v1/lesson-chat/videos/${LESSON_VIDEO}/retrieve`,
        `/api/v1/lesson-chat/videos/${LESSON_VIDEO}/messages`,
      ]),
    );
    // Never sent to Gemini or Tavily.
    expect(net.paid().every((call) => traceparentOf(call) === undefined)).toBe(true);
  });

  it("gemini-lesson's reserve and settle share a trace, and requests get new ones", async () => {
    const first = network();
    await geminiLesson(lessonRequest());
    const second = network();
    await geminiLesson(lessonRequest());
    const traceOf = (net: ReturnType<typeof network>) =>
      new Set(net.calls.filter((call) => call.url.includes("/api/v1/usage/")).map(traceparentOf));
    const [a, b] = [traceOf(first), traceOf(second)];
    expect(a.size).toBe(1);
    expect(b.size).toBe(1);
    expect([...a][0]).toMatch(TRACEPARENT_RE);
    expect([...a][0]).not.toBe([...b][0]);
  });

  it("builds valid, random traceparents", () => {
    const ids = new Set(Array.from({ length: 50 }, () => newTraceparent()));
    expect(ids.size).toBe(50);
    for (const id of ids) expect(id).toMatch(TRACEPARENT_RE);
  });
});

describe("readGeminiUsage", () => {
  it("reads usageMetadata counts and returns null without them", () => {
    expect(readGeminiUsage({ usageMetadata: USAGE })).toEqual({
      input_tokens: 12_000,
      output_tokens: 3_000,
      cached_tokens: 2_000,
      thinking_tokens: 100,
    });
    expect(readGeminiUsage({ usageMetadata: { promptTokenCount: 7 } })).toEqual({
      input_tokens: 7,
      output_tokens: 0,
      cached_tokens: 0,
      thinking_tokens: 0,
    });
    expect(readGeminiUsage({ candidates: [] })).toBeNull();
    expect(readGeminiUsage(null)).toBeNull();
  });

  it("estimates tokens as ceil(characters / 4)", () => {
    expect(estimateTokens("")).toBe(0);
    expect(estimateTokens("abcd")).toBe(1);
    expect(estimateTokens("abcde")).toBe(2);
  });
});
