/**
 * Same-origin proxy from the web app to FastAPI lesson history.
 * The browser never receives provider keys. A local development workspace
 * is created on first use so a refresh can read Neon without a separate login screen.
 */

import { NextResponse } from "next/server";

import { getApiBaseUrl } from "@/lib/api";

const DEV_EMAIL = process.env.WEB_WORKSPACE_EMAIL?.trim() || "learner@example.com";
const DEV_PASSWORD = process.env.WEB_WORKSPACE_PASSWORD?.trim() || "learnlens-local-1";

type CookieJar = Map<string, string>;

function parseCookieHeader(header: string | null): CookieJar {
  const jar: CookieJar = new Map();
  if (!header) return jar;
  for (const part of header.split(";")) {
    const trimmed = part.trim();
    const eq = trimmed.indexOf("=");
    if (eq <= 0) continue;
    jar.set(trimmed.slice(0, eq), trimmed.slice(eq + 1));
  }
  return jar;
}

export function cookieJarFromHeader(header: string | null): CookieJar {
  return parseCookieHeader(header);
}

function serializeJar(jar: CookieJar): string {
  return [...jar.entries()].map(([name, value]) => `${name}=${value}`).join("; ");
}

function absorbSetCookies(jar: CookieJar, response: Response): string[] {
  const lines =
    typeof response.headers.getSetCookie === "function" ? response.headers.getSetCookie() : [];
  for (const line of lines) {
    const pair = line.split(";")[0] ?? "";
    const eq = pair.indexOf("=");
    if (eq <= 0) continue;
    jar.set(pair.slice(0, eq).trim(), pair.slice(eq + 1).trim());
  }
  return lines;
}

function csrfToken(jar: CookieJar): string | undefined {
  const token = jar.get("ll_csrf");
  return token || undefined;
}

async function authCall(
  path: string,
  body: Record<string, string>,
): Promise<{ ok: boolean; jar: CookieJar; setCookies: string[] }> {
  const response = await fetch(`${getApiBaseUrl()}${path}`, {
    method: "POST",
    headers: { accept: "application/json", "content-type": "application/json" },
    body: JSON.stringify(body),
    cache: "no-store",
  });
  const jar: CookieJar = new Map();
  const setCookies = absorbSetCookies(jar, response);
  return { ok: response.ok, jar, setCookies };
}

export async function ensureWorkspace(jar: CookieJar): Promise<string[]> {
  if (jar.get("ll_signed_out") === "1") {
    jar.delete("ll_access");
    jar.delete("ll_refresh");
    jar.delete("ll_csrf");
    return [];
  }
  if (jar.has("ll_access") && jar.has("ll_csrf")) return [];
  if (process.env.NODE_ENV === "production" && !process.env.WEB_WORKSPACE_PASSWORD) return [];

  let attempt = await authCall("/api/v1/auth/login", {
    email: DEV_EMAIL,
    password: DEV_PASSWORD,
  });
  if (!attempt.ok) {
    attempt = await authCall("/api/v1/auth/register", {
      email: DEV_EMAIL,
      password: DEV_PASSWORD,
      name: "Learner",
    });
    if (!attempt.ok) {
      attempt = await authCall("/api/v1/auth/login", {
        email: DEV_EMAIL,
        password: DEV_PASSWORD,
      });
    }
  }
  if (!attempt.ok || !attempt.jar.has("ll_access")) return [];
  for (const [name, value] of attempt.jar) jar.set(name, value);
  return attempt.setCookies;
}

async function refreshSession(jar: CookieJar): Promise<string[]> {
  const token = csrfToken(jar);
  if (!jar.has("ll_refresh") || !token) return [];
  const response = await fetch(`${getApiBaseUrl()}/api/v1/auth/refresh`, {
    method: "POST",
    headers: {
      accept: "application/json",
      cookie: serializeJar(jar),
      "x-csrf-token": token,
    },
    cache: "no-store",
  });
  const lines = absorbSetCookies(jar, response);
  return response.ok ? lines : [];
}

const SESSION_REQUIRED_MESSAGE = "Sign in again to build or ask about lessons.";

function sessionRequired(setCookies: string[] = []): NextResponse {
  const response = NextResponse.json(
    { error: { code: "AUTH_REQUIRED", message: SESSION_REQUIRED_MESSAGE } },
    { status: 401 },
  );
  for (const cookie of setCookies) response.headers.append("set-cookie", cookie);
  return response;
}

function apiUnavailable(): NextResponse {
  return NextResponse.json(
    { error: { code: "API_UNAVAILABLE", message: "The lesson history service is unavailable." } },
    { status: 503 },
  );
}

/** A session the FastAPI API has confirmed with `GET /api/v1/me` for this request. */
/**
 * One verified web request's API session. `traceparent` (W3C) is set by the usage helper
 * when the request makes paid calls; every API call on this session then sends it, so the
 * API's spans and ledger rows for one lesson or question share one trace.
 */
export type LearningSession = { jar: CookieJar; setCookies: string[]; traceparent?: string };

async function fetchMe(jar: CookieJar): Promise<number> {
  const response = await fetch(`${getApiBaseUrl()}/api/v1/me`, {
    method: "GET",
    headers: { accept: "application/json", cookie: serializeJar(jar) },
    cache: "no-store",
  });
  return response.status;
}

/**
 * Confirm a signed-in session before any paid provider call.
 * Cookie presence alone is never trusted: only a 200 from `/api/v1/me`, after at most one refresh.
 * Fails closed with 503 when the API cannot be reached.
 */
export async function requireLearningSession(
  request: Request,
): Promise<
  | { ok: true; jar: CookieJar; setCookies: string[] }
  | { ok: false; response: NextResponse }
> {
  const jar = parseCookieHeader(request.headers.get("cookie"));
  let setCookies: string[] = [];
  try {
    setCookies = await ensureWorkspace(jar);
    if (!jar.has("ll_access") && !jar.has("ll_refresh")) {
      return { ok: false, response: sessionRequired(setCookies) };
    }
    let status = await fetchMe(jar);
    if (status === 401) {
      const refreshed = await refreshSession(jar);
      if (refreshed.length === 0) return { ok: false, response: sessionRequired(setCookies) };
      setCookies = [...setCookies, ...refreshed];
      status = await fetchMe(jar);
    }
    if (status >= 500) return { ok: false, response: apiUnavailable() };
    if (status !== 200) return { ok: false, response: sessionRequired(setCookies) };
  } catch {
    return { ok: false, response: apiUnavailable() };
  }
  return { ok: true, jar, setCookies };
}

/** Append a verified session's login or refresh cookies to the response sent to the browser. */
export function withSessionCookies<T extends Response>(response: T, session: LearningSession): T {
  for (const cookie of session.setCookies) response.headers.append("set-cookie", cookie);
  return response;
}

/**
 * POST JSON to the API as a verified session: its cookies and CSRF token, plus `headers`.
 * On a 401 it refreshes once and retries; refreshed cookies join the session's cookies,
 * which the route forwards once on its final response. Throws when the API is unreachable.
 */
export async function postAsSession(
  session: LearningSession,
  path: string,
  body: unknown,
  headers: Record<string, string> = {},
): Promise<Response> {
  const send = () => {
    const sent: Record<string, string> = {
      ...headers,
      accept: "application/json",
      "content-type": "application/json",
      cookie: serializeJar(session.jar),
    };
    if (session.traceparent) sent.traceparent = session.traceparent;
    const token = csrfToken(session.jar);
    if (token) sent["x-csrf-token"] = token;
    return fetch(`${getApiBaseUrl()}${path}`, {
      method: "POST",
      headers: sent,
      body: JSON.stringify(body),
      cache: "no-store",
    });
  };
  let response = await send();
  if (response.status === 401) {
    const refreshed = await refreshSession(session.jar);
    if (refreshed.length > 0) {
      session.setCookies.push(...refreshed);
      response = await send();
    }
  }
  return response;
}

export async function proxyLearningApi(
  request: Request,
  path: string,
  init: { method: string; body?: string; session?: LearningSession },
): Promise<NextResponse> {
  // A verified session's jar holds any rotated refresh token; the request header may be stale.
  // Its login or refresh cookies are the caller's to forward (see withSessionCookies).
  const jar = init.session ? init.session.jar : parseCookieHeader(request.headers.get("cookie"));
  let setCookies: string[] = [];
  if (!init.session) {
    try {
      setCookies = await ensureWorkspace(jar);
    } catch {
      return apiUnavailable();
    }
  }
  if (!jar.has("ll_access")) {
    return NextResponse.json(
      { error: { code: "AUTH_REQUIRED", message: "Sign in is required to save lessons." } },
      { status: 401 },
    );
  }

  const send = async () => {
    const headers: Record<string, string> = {
      accept: "application/json",
      cookie: serializeJar(jar),
    };
    if (init.body) headers["content-type"] = "application/json";
    if (init.session?.traceparent) headers.traceparent = init.session.traceparent;
    const token = csrfToken(jar);
    if (token && init.method !== "GET" && init.method !== "HEAD") {
      headers["x-csrf-token"] = token;
    }
    return fetch(`${getApiBaseUrl()}${path}`, {
      method: init.method,
      headers,
      body: init.body,
      cache: "no-store",
    });
  };

  let upstream: Response;
  try {
    upstream = await send();
    if (upstream.status === 401) {
      const refreshed = await refreshSession(jar);
      if (init.session) {
        // The route forwards the shared session's cookies once, on its final response.
        init.session.setCookies.push(...refreshed);
      } else {
        setCookies = [...setCookies, ...refreshed];
        if (refreshed.length === 0) {
          setCookies = [...setCookies, ...(await ensureWorkspace(jar))];
        }
      }
      if (jar.has("ll_access")) upstream = await send();
    }
  } catch {
    return apiUnavailable();
  }

  let response: NextResponse;
  if (upstream.status === 204) {
    // A null-body status cannot carry JSON. Remove returns 204.
    response = new NextResponse(null, { status: 204 });
  } else {
    const payload = await upstream.json().catch(() => null);
    response = NextResponse.json(
      payload ?? { error: { code: "UPSTREAM", message: "Lesson history is unavailable." } },
      { status: upstream.status },
    );
  }
  const upstreamCookies =
    typeof upstream.headers.getSetCookie === "function" ? upstream.headers.getSetCookie() : [];
  for (const cookie of [...setCookies, ...upstreamCookies]) {
    response.headers.append("set-cookie", cookie);
  }
  return response;
}
