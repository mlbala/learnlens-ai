/**
 * Meter the web server's own paid calls (Gemini and Tavily) through the API's ledger.
 *
 * Before a paid call, `reserveUsage` holds its worst case against the workspace budget
 * (`POST /api/v1/usage/reserve`). After it, `settleUsage` reports one event per attempt
 * (`POST /api/v1/usage/settle`). The API prices every event from its price file: the web
 * never sends a cost, and no prompt, lesson, transcript, question, or search-result text
 * is sent or logged here. Only counts, model ids, and status.
 *
 * Fail closed before, fail open after:
 * - a refused or failed reserve means the paid call does not run;
 * - a failed settle never takes the answer from the user. It is retried once, then logged
 *   as `usage_settle_failed`, and the API's sweep expires the unsettled reservation.
 *
 * Both calls use the session `requireLearningSession` verified, and send
 * `INTERNAL_USAGE_TOKEN` in a header only the web server knows. Server-only module.
 *
 * Tracing (session 14): each web request gets one W3C `traceparent`, kept on its session
 * and sent with reserve, settle, and the request's other API calls. The API binds it, so
 * the web's ledger rows and the API's `gen_ai.call` spans for one lesson or question share
 * one trace id. The header holds random ids only.
 */

import { NextResponse } from "next/server";

import { postAsSession, type LearningSession } from "@/lib/server/learning-api";

export type UsageProvider = "gemini" | "tavily";
export type UsageOperation =
  | "web.lesson_build"
  | "web.lesson_ask"
  | "web.search_plan"
  | "web.search_tavily";
export type UsageStatus = "succeeded" | "failed" | "timeout";

export type ReserveInput = {
  operation: UsageOperation;
  provider: UsageProvider;
  model: string;
  /** Gemini: estimated prompt tokens. */
  est_input_tokens?: number;
  /** Gemini: the `maxOutputTokens` the call sends. */
  max_output_tokens?: number;
  /** Tavily: requests. */
  unit_count?: number;
};

/** Token counts from a Gemini response's `usageMetadata`. */
export type GeminiUsage = {
  input_tokens: number;
  output_tokens: number;
  cached_tokens: number;
  thinking_tokens: number;
};

export type UsageEvent = {
  idempotency_key: string;
  provider: UsageProvider;
  model: string;
  operation: UsageOperation;
  attempt: number;
  status: UsageStatus;
  input_tokens?: number;
  output_tokens?: number;
  cached_tokens?: number;
  thinking_tokens?: number;
  unit_count?: number;
  latency_ms: number;
  request_id?: string;
};

/** Why a paid call did not run: the budget (402/429), the session (401), or the API (503). */
export type UsageRefusal = { status: number; code: string; message: string };

export type Reserved = { ok: true; reservationId: string } | ({ ok: false } & UsageRefusal);

export const INTERNAL_USAGE_HEADER = "x-learnlens-internal";
const BUDGET_MESSAGE = "This workspace has used its AI budget for this month.";
const SIGN_IN_AGAIN = "Sign in again to build or ask about lessons.";
const REQUEST_ID_RE = /^[A-Za-z0-9._:-]{1,64}$/;

const API_UNAVAILABLE: UsageRefusal = {
  status: 503,
  code: "API_UNAVAILABLE",
  message: "The lesson history service is unavailable.",
};

function randomHex(bytes: number): string {
  const values = crypto.getRandomValues(new Uint8Array(bytes));
  return Array.from(values, (value) => value.toString(16).padStart(2, "0")).join("");
}

/** A new W3C `traceparent`: version 00, random trace and parent ids, sampled. */
export function newTraceparent(): string {
  let traceId = randomHex(16);
  while (/^0+$/.test(traceId)) traceId = randomHex(16);
  let spanId = randomHex(8);
  while (/^0+$/.test(spanId)) spanId = randomHex(8);
  return `00-${traceId}-${spanId}-01`;
}

/** This request's `traceparent`, created on first use and kept on the session. */
export function traceparentFor(session: LearningSession): string {
  if (!session.traceparent) session.traceparent = newTraceparent();
  return session.traceparent;
}

/** Worst-case prompt tokens for `text`: one token per four characters, rounded up. */
export function estimateTokens(text: string): number {
  return Math.ceil(text.length / 4);
}

function internalToken(): string {
  return (process.env.INTERNAL_USAGE_TOKEN ?? "").trim();
}

function count(value: unknown): number {
  return typeof value === "number" && Number.isFinite(value) && value > 0 ? Math.floor(value) : 0;
}

/** Counts from a Gemini response body, or null when it carries no `usageMetadata`. */
export function readGeminiUsage(body: unknown): GeminiUsage | null {
  const meta = (body as { usageMetadata?: Record<string, unknown> } | null)?.usageMetadata;
  if (!meta || typeof meta !== "object") return null;
  return {
    input_tokens: count(meta.promptTokenCount),
    output_tokens: count(meta.candidatesTokenCount),
    cached_tokens: count(meta.cachedContentTokenCount),
    thinking_tokens: count(meta.thoughtsTokenCount),
  };
}

/** A provider's response id, kept only when it is a short plain id. */
export function safeRequestId(value: unknown): string | undefined {
  return typeof value === "string" && REQUEST_ID_RE.test(value) ? value : undefined;
}

/** One settle event. Token fields are left out when the attempt got no usage back. */
export function usageEvent(input: {
  provider: UsageProvider;
  model: string;
  operation: UsageOperation;
  attempt: number;
  status: UsageStatus;
  latencyMs: number;
  usage?: GeminiUsage | null;
  unitCount?: number;
  requestId?: string;
}): UsageEvent {
  return {
    idempotency_key: crypto.randomUUID(),
    provider: input.provider,
    model: input.model,
    operation: input.operation,
    attempt: Math.max(1, Math.min(20, input.attempt)),
    status: input.status,
    ...(input.usage ? input.usage : {}),
    ...(input.unitCount !== undefined ? { unit_count: input.unitCount } : {}),
    latency_ms: Math.max(0, Math.round(input.latencyMs)),
    ...(input.requestId ? { request_id: input.requestId } : {}),
  };
}

/** Status of an attempt that threw before any response: a timeout, or another network failure. */
export function thrownStatus(error: unknown): UsageStatus {
  const name = (error as { name?: string } | null)?.name;
  return name === "TimeoutError" || name === "AbortError" ? "timeout" : "failed";
}

/**
 * Hold a paid call's worst case. Anything but a reservation id means the call must not run:
 * 402/429 with the budget message, 401 when the session is gone, else 503.
 */
export async function reserveUsage(session: LearningSession, input: ReserveInput): Promise<Reserved> {
  const token = internalToken();
  if (!token) return { ok: false, ...API_UNAVAILABLE };
  let response: Response;
  try {
    response = await postAsSession(session, "/api/v1/usage/reserve", input, {
      [INTERNAL_USAGE_HEADER]: token,
      traceparent: traceparentFor(session),
    });
  } catch {
    return { ok: false, ...API_UNAVAILABLE };
  }
  const body = (await response.json().catch(() => null)) as {
    reservation_id?: unknown;
    error?: { code?: unknown; message?: unknown };
  } | null;
  if (response.ok && typeof body?.reservation_id === "string" && body.reservation_id) {
    return { ok: true, reservationId: body.reservation_id };
  }
  if (response.status === 402 || response.status === 429) {
    const code = typeof body?.error?.code === "string" ? body.error.code : "WORKSPACE_QUOTA_EXCEEDED";
    const message = typeof body?.error?.message === "string" ? body.error.message : BUDGET_MESSAGE;
    return { ok: false, status: response.status, code, message };
  }
  if (response.status === 401) {
    return { ok: false, status: 401, code: "AUTH_REQUIRED", message: SIGN_IN_AGAIN };
  }
  return { ok: false, ...API_UNAVAILABLE };
}

function settleSummary(reservationId: string, events: UsageEvent[]) {
  // Counts and ids only. No prompt, lesson, question, or search text exists in an event.
  return {
    event: "usage_settle_failed",
    reservation_id: reservationId,
    attempts: events.map((item) => ({
      operation: item.operation,
      model: item.model,
      attempt: item.attempt,
      status: item.status,
      input_tokens: item.input_tokens ?? null,
      output_tokens: item.output_tokens ?? null,
      cached_tokens: item.cached_tokens ?? null,
      thinking_tokens: item.thinking_tokens ?? null,
      unit_count: item.unit_count ?? null,
    })),
  };
}

/**
 * Report a reserved call's attempts. Never throws and never blocks the answer: on failure it
 * retries once, then logs `usage_settle_failed`. Returns whether the API accepted it.
 */
export async function settleUsage(
  session: LearningSession,
  reservationId: string,
  events: UsageEvent[],
): Promise<boolean> {
  const token = internalToken();
  if (token) {
    for (let attempt = 0; attempt < 2; attempt += 1) {
      try {
        const response = await postAsSession(
          session,
          "/api/v1/usage/settle",
          { reservation_id: reservationId, events: events.slice(0, 20) },
          { [INTERNAL_USAGE_HEADER]: token, traceparent: traceparentFor(session) },
        );
        if (response.ok) return true;
      } catch {
        // Network failure: retry once, then log below.
      }
    }
  }
  console.warn(JSON.stringify(settleSummary(reservationId, events)));
  return false;
}

/**
 * One request's metering. Paid-call helpers reserve and settle through it; the route checks
 * `refused` after each step and answers with `refusalResponse` instead of calling on.
 */
export type UsageMeter = {
  /** The first refusal in this request, or null. */
  readonly refused: UsageRefusal | null;
  /** A reservation id, or null when the call must not run (the refusal is kept). */
  reserve(input: ReserveInput): Promise<string | null>;
  settle(reservationId: string, events: UsageEvent[]): Promise<boolean>;
};

export function createUsageMeter(session: LearningSession): UsageMeter {
  // Before the route's first API call, so every call of this request joins one trace.
  traceparentFor(session);
  let refused: UsageRefusal | null = null;
  return {
    get refused() {
      return refused;
    },
    async reserve(input) {
      if (refused) return null;
      const reserved = await reserveUsage(session, input);
      if (reserved.ok) return reserved.reservationId;
      refused = { status: reserved.status, code: reserved.code, message: reserved.message };
      return null;
    },
    settle(reservationId, events) {
      return settleUsage(session, reservationId, events);
    },
  };
}

/** The route's answer when a paid call was refused: `{ error: { code, message } }`. */
export function refusalResponse(refusal: UsageRefusal): NextResponse {
  return NextResponse.json(
    { error: { code: refusal.code, message: refusal.message } },
    { status: refusal.status },
  );
}
