// @vitest-environment node
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";

import { POST as geminiAsk } from "@/app/api/gemini-ask/route";
import { POST as geminiLesson } from "@/app/api/gemini-lesson/route";
import { POST as lessonChat } from "@/app/api/lesson-chat/route";
import { requireLearningSession } from "@/lib/server/learning-api";

const API = "http://api.test";
const PAID_HOSTS = [
  "generativelanguage.googleapis.com",
  "api.tavily.com",
  "api.semanticscholar.org",
  "api.openalex.org",
];
const LESSON_VIDEO = "11111111-1111-4111-8111-111111111111";
const TRANSCRIPT =
  "Gradient descent lowers the loss by stepping against the gradient. The learning rate sets the step size.";

type Call = { url: string; init: RequestInit };
type Handler = (url: string, init: RequestInit) => Response | Promise<Response>;

function cookieHeader(init: RequestInit): string {
  return (init.headers as Record<string, string> | undefined)?.cookie ?? "";
}

function cookieOf(init: RequestInit, name: string): string | undefined {
  for (const part of cookieHeader(init).split(";")) {
    const [key, ...rest] = part.trim().split("=");
    if (key === name) return rest.join("=");
  }
  return undefined;
}

function geminiText(text: string): Response {
  return Response.json({
    candidates: [{ finishReason: "STOP", content: { parts: [{ text }] } }],
  });
}

/** A fake network. Every request is recorded; FastAPI paths and paid hosts are answered by URL. */
function network(api: Handler) {
  const calls: Call[] = [];
  const fetchMock = vi.fn(async (input: string | URL | Request, init: RequestInit = {}) => {
    const url = String(input instanceof Request ? input.url : input);
    calls.push({ url, init });
    if (url.startsWith(API)) return api(url.slice(API.length), init);
    if (url.includes("generativelanguage.googleapis.com")) {
      if (url.includes("/models?")) {
        return Response.json({
          models: [{ name: "models/gemini-3.5-flash-lite", supportedGenerationMethods: ["generateContent"] }],
        });
      }
      const body = String(init.body ?? "");
      if (body.includes("fileData")) {
        return geminiText(
          JSON.stringify({
            title: "Gradient descent",
            summary: "How gradient descent works.",
            key_points: ["Step against the gradient"],
            transcript: TRANSCRIPT,
          }),
        );
      }
      if (body.includes("Write web search terms")) {
        return geminiText(
          JSON.stringify({
            queries: ["gradient descent learning rate"],
            keywords: ["gradient descent", "learning rate", "loss"],
          }),
        );
      }
      return geminiText(
        JSON.stringify({ lesson: [{ heading: "Answer", body: "It steps against the gradient." }] }),
      );
    }
    if (url.includes("api.tavily.com")) return Response.json({ results: [] });
    if (url.includes("api.semanticscholar.org")) return Response.json({ data: [] });
    if (url.includes("api.openalex.org")) return Response.json({ results: [] });
    throw new Error(`unexpected fetch ${url}`);
  });
  vi.stubGlobal("fetch", fetchMock);
  return {
    calls,
    paid: () => calls.filter((call) => PAID_HOSTS.some((host) => call.url.includes(host))),
    api: (path: string) => calls.filter((call) => call.url === `${API}${path}`),
  };
}

/** FastAPI answers for a signed-in learner whose access token is `access`. */
function signedInApi(access = "a"): Handler {
  return (path, init) => {
    if (path === "/api/v1/me") {
      return cookieOf(init, "ll_access") === access
        ? Response.json({ id: "u1", email: "learner@example.com" })
        : Response.json({ error: { code: "UNAUTHENTICATED" } }, { status: 401 });
    }
    // Metering (session 13): this learner's workspace has budget left.
    if (path === "/api/v1/usage/reserve") return Response.json({ reservation_id: "res-1" });
    if (path === "/api/v1/usage/settle") return Response.json({ reservation_id: "res-1", recorded: 1 });
    if (path.endsWith("/prepare")) return Response.json({ packed_history: "" });
    if (path.endsWith("/retrieve")) {
      return Response.json({
        decision: "lesson_only",
        video_covered: true,
        passages: [{ id: "p1", evidence_origin: "video_transcript", text: TRANSCRIPT }],
      });
    }
    if (path.endsWith("/messages")) {
      return Response.json({
        user_message: { id: "m1", role: "user" },
        assistant_message: { id: "m2", role: "assistant" },
      });
    }
    return Response.json({ error: { code: "NOT_FOUND" } }, { status: 404 });
  };
}

function lessonRequest(cookie?: string) {
  return new Request("http://localhost/api/gemini-lesson", {
    method: "POST",
    headers: { "content-type": "application/json", ...(cookie ? { cookie } : {}) },
    body: JSON.stringify({ videoId: "dQw4w9WgXcQ" }),
  });
}

function askRequest(cookie?: string) {
  return new Request("http://localhost/api/gemini-ask", {
    method: "POST",
    headers: { "content-type": "application/json", ...(cookie ? { cookie } : {}) },
    body: JSON.stringify({
      question: "What does the learning rate do?",
      transcript: TRANSCRIPT,
      title: "Gradient descent",
      externalSearch: true,
    }),
  });
}

function chatRequest(cookie?: string) {
  return new Request("http://localhost/api/lesson-chat", {
    method: "POST",
    headers: { "content-type": "application/json", ...(cookie ? { cookie } : {}) },
    body: JSON.stringify({
      videoId: LESSON_VIDEO,
      question: "What does the learning rate do in gradient descent?",
      transcript: TRANSCRIPT,
      title: "Gradient descent",
      externalSearch: true,
    }),
  });
}

const ROUTES = [
  { name: "gemini-lesson", call: (cookie?: string) => geminiLesson(lessonRequest(cookie)) },
  { name: "gemini-ask", call: (cookie?: string) => geminiAsk(askRequest(cookie)) },
  { name: "lesson-chat", call: (cookie?: string) => lessonChat(chatRequest(cookie)) },
] as const;

async function expectRefused(response: Response, status: number, code: string) {
  expect(response.status).toBe(status);
  const body = (await response.json()) as { error: { code: string; message: string } };
  expect(body.error.code).toBe(code);
  if (status === 401) {
    expect(body.error.message).toBe("Sign in again to build or ask about lessons.");
  }
}

beforeEach(() => {
  vi.stubEnv("API_INTERNAL_URL", API);
  vi.stubEnv("GEMINI_API_KEY", "test-gemini-key");
  vi.stubEnv("TAVILY_API_KEY", "test-tavily-key");
  vi.stubEnv("AI_CHAT_MODEL", "gemini-3.5-flash-lite");
  vi.stubEnv("INTERNAL_USAGE_TOKEN", "test-internal-token");
  vi.spyOn(console, "info").mockImplementation(() => {});
});

afterEach(() => {
  vi.unstubAllGlobals();
  vi.unstubAllEnvs();
  vi.restoreAllMocks();
});

describe.each(ROUTES)("$name refuses callers without a confirmed session", ({ call }) => {
  it("returns 401 when signed out and calls nothing", async () => {
    const net = network(signedInApi());
    const response = await call("ll_signed_out=1; ll_access=stale; ll_refresh=stale; ll_csrf=stale");
    await expectRefused(response, 401, "AUTH_REQUIRED");
    expect(net.paid()).toEqual([]);
    expect(net.calls).toEqual([]);
  });

  it("returns 401 for a forged token when refresh fails", async () => {
    const net = network((path) =>
      path === "/api/v1/me" || path === "/api/v1/auth/refresh"
        ? Response.json({ error: { code: "UNAUTHENTICATED" } }, { status: 401 })
        : Response.json({}, { status: 500 }),
    );
    const response = await call("ll_access=forged; ll_refresh=forged; ll_csrf=tok");
    await expectRefused(response, 401, "AUTH_REQUIRED");
    expect(net.paid()).toEqual([]);
    expect(net.api("/api/v1/me")).toHaveLength(1);
    expect(net.api("/api/v1/auth/refresh")).toHaveLength(1);
  });

  it("returns 503 when the API cannot be reached", async () => {
    const net = network(() => {
      throw new TypeError("fetch failed");
    });
    const response = await call("ll_access=a; ll_refresh=r; ll_csrf=tok");
    await expectRefused(response, 503, "API_UNAVAILABLE");
    expect(net.paid()).toEqual([]);
  });

  it("returns 503 when the API is down and no cookies are sent", async () => {
    const net = network(() => {
      throw new TypeError("fetch failed");
    });
    const response = await call();
    await expectRefused(response, 503, "API_UNAVAILABLE");
    expect(net.paid()).toEqual([]);
  });

  it("returns 401 in production without a workspace password and no cookies", async () => {
    vi.stubEnv("NODE_ENV", "production");
    vi.stubEnv("WEB_WORKSPACE_PASSWORD", "");
    const net = network(signedInApi());
    const response = await call();
    await expectRefused(response, 401, "AUTH_REQUIRED");
    expect(net.paid()).toEqual([]);
    expect(net.calls).toEqual([]);
  });
});

describe("routes with a confirmed session", () => {
  it("gemini-lesson calls Gemini only after /me succeeds", async () => {
    const net = network(signedInApi());
    const response = await geminiLesson(lessonRequest("ll_access=a; ll_refresh=r; ll_csrf=tok"));
    expect(response.status).toBe(200);
    expect((await response.json()).title).toBe("Gradient Descent");
    const firstPaid = net.calls.findIndex((call) => PAID_HOSTS.some((host) => call.url.includes(host)));
    expect(net.calls[0]?.url).toBe(`${API}/api/v1/me`);
    expect(firstPaid).toBeGreaterThan(0);
  });

  it("gemini-lesson still reports a missing key, after the session check", async () => {
    vi.stubEnv("GEMINI_API_KEY", "");
    const signedOut = network(signedInApi());
    const refused = await geminiLesson(lessonRequest("ll_signed_out=1"));
    expect(refused.status).toBe(401);
    expect(signedOut.calls).toEqual([]);

    network(signedInApi());
    const response = await geminiLesson(lessonRequest("ll_access=a; ll_refresh=r; ll_csrf=tok"));
    expect(response.status).toBe(503);
    expect((await response.json()).error).toBe("GEMINI_API_KEY is not set on the web server.");
  });

  it("gemini-ask calls Gemini and search only after /me succeeds", async () => {
    const net = network(signedInApi());
    const response = await geminiAsk(askRequest("ll_access=a; ll_refresh=r; ll_csrf=tok"));
    expect(response.status).toBe(200);
    expect(JSON.parse((await response.json()).answer).lesson[0].body).toContain("gradient");
    expect(net.calls[0]?.url).toBe(`${API}/api/v1/me`);
    expect(net.paid().some((call) => call.url.includes("generativelanguage.googleapis.com"))).toBe(true);
  });

  it("lesson-chat plans and answers after /me, and its proxy calls reuse the jar", async () => {
    const net = network(signedInApi());
    const response = await lessonChat(chatRequest("ll_access=a; ll_refresh=r; ll_csrf=tok"));
    expect(response.status).toBe(200);
    expect(net.calls[0]?.url).toBe(`${API}/api/v1/me`);
    expect(net.paid().length).toBeGreaterThan(0);
    const proxied = net.calls.filter((call) => call.url.includes("/api/v1/lesson-chat/"));
    expect(proxied).toHaveLength(3);
    for (const call of proxied) {
      expect(cookieOf(call.init, "ll_access")).toBe("a");
      expect((call.init.headers as Record<string, string>)["x-csrf-token"]).toBe("tok");
    }
  });

  it("lesson-chat forwards refreshed cookies and sends the refreshed token on later calls", async () => {
    const api = signedInApi("fresh");
    const net = network((path, init) => {
      if (path === "/api/v1/auth/refresh") {
        expect(cookieOf(init, "ll_refresh")).toBe("r1");
        return new Response("{}", {
          status: 200,
          headers: [
            ["content-type", "application/json"],
            ["set-cookie", "ll_access=fresh; Path=/; HttpOnly"],
            ["set-cookie", "ll_refresh=r2; Path=/; HttpOnly"],
          ],
        });
      }
      // The stale token would be refused by every lesson-chat endpoint.
      if (path.startsWith("/api/v1/lesson-chat/") && cookieOf(init, "ll_access") !== "fresh") {
        return Response.json({ error: { code: "UNAUTHENTICATED" } }, { status: 401 });
      }
      return api(path, init);
    });
    const response = await lessonChat(chatRequest("ll_access=stale; ll_refresh=r1; ll_csrf=tok"));
    expect(response.status).toBe(200);

    const cookies = response.headers.getSetCookie();
    expect(cookies).toContain("ll_access=fresh; Path=/; HttpOnly");
    expect(cookies).toContain("ll_refresh=r2; Path=/; HttpOnly");
    expect(net.api("/api/v1/auth/refresh")).toHaveLength(1);
    expect(net.api("/api/v1/me")).toHaveLength(2);

    const refreshAt = net.calls.findIndex((call) => call.url === `${API}/api/v1/auth/refresh`);
    const firstPaid = net.calls.findIndex((call) => PAID_HOSTS.some((host) => call.url.includes(host)));
    expect(firstPaid).toBeGreaterThan(refreshAt);

    const proxied = net.calls.filter((call) => call.url.includes("/api/v1/lesson-chat/"));
    expect(proxied).toHaveLength(3);
    for (const call of proxied) {
      expect(cookieOf(call.init, "ll_access")).toBe("fresh");
      expect(cookieOf(call.init, "ll_refresh")).toBe("r2");
    }
  });
});

describe("requireLearningSession", () => {
  it("accepts only a 200 from /me, refreshes once, and fails closed on a 5xx", async () => {
    const ok = network(signedInApi());
    const accepted = await requireLearningSession(
      new Request("http://localhost/x", { headers: { cookie: "ll_access=a; ll_csrf=tok" } }),
    );
    expect(accepted.ok).toBe(true);
    if (accepted.ok) {
      expect(accepted.jar.get("ll_access")).toBe("a");
      expect(accepted.setCookies).toEqual([]);
    }
    expect(ok.calls.map((call) => call.url)).toEqual([`${API}/api/v1/me`]);

    network(() => Response.json({}, { status: 502 }));
    const down = await requireLearningSession(
      new Request("http://localhost/x", { headers: { cookie: "ll_access=a; ll_csrf=tok" } }),
    );
    expect(down.ok).toBe(false);
    if (!down.ok) await expectRefused(down.response, 503, "API_UNAVAILABLE");

    const missing = network(signedInApi());
    vi.stubEnv("NODE_ENV", "production");
    vi.stubEnv("WEB_WORKSPACE_PASSWORD", "");
    const refused = await requireLearningSession(
      new Request("http://localhost/x", { headers: { cookie: "ll_csrf=tok" } }),
    );
    expect(refused.ok).toBe(false);
    if (!refused.ok) await expectRefused(refused.response, 401, "AUTH_REQUIRED");
    expect(missing.calls).toEqual([]);
  });

  it("logs in the local learner in development, then confirms with /me", async () => {
    const net = network((path, init) => {
      if (path === "/api/v1/auth/login") {
        return new Response("{}", {
          status: 200,
          headers: [
            ["set-cookie", "ll_access=a; Path=/"],
            ["set-cookie", "ll_csrf=tok; Path=/"],
          ],
        });
      }
      return signedInApi()(path, init);
    });
    const session = await requireLearningSession(new Request("http://localhost/x"));
    expect(session.ok).toBe(true);
    if (session.ok) expect(session.setCookies).toEqual(["ll_access=a; Path=/", "ll_csrf=tok; Path=/"]);
    expect(net.calls.map((call) => call.url)).toEqual([`${API}/api/v1/auth/login`, `${API}/api/v1/me`]);
  });
});
