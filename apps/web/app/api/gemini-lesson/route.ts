import { NextResponse } from "next/server";

import { lessonModelChain, listGeminiModels, shouldTryNextModel } from "@/lib/lesson/gemini-models";
import { LESSON_PROMPT, readLesson } from "@/lib/lesson/lesson-reply";
import {
  requireLearningSession,
  withSessionCookies,
  type LearningSession,
} from "@/lib/server/learning-api";
import {
  estimateTokens,
  readGeminiUsage,
  refusalResponse,
  reserveUsage,
  safeRequestId,
  settleUsage,
  thrownStatus,
  usageEvent,
  type GeminiUsage,
  type UsageEvent,
  type UsageStatus,
} from "@/lib/server/usage";

export const maxDuration = 180;

const VIDEO_ID_RE = /^[A-Za-z0-9_-]{11}$/;
/** All model attempts for one lesson finish inside this, under maxDuration. */
const BUILD_BUDGET_MS = 170_000;
/** One model reading one video and writing its full transcript. */
const ATTEMPT_TIMEOUT_MS = 80_000;
/** Room for the full transcript of a video up to about an hour long. */
const LESSON_OUTPUT_TOKENS = 16_384;
/** Not worth starting another video read with less time than this left. */
const MIN_ATTEMPT_MS = 8_000;
/** Passes over the Flash-Lite chain. "High demand" errors usually clear within seconds. */
const LESSON_PASSES = 2;
const PASS_BACKOFF_MS = 3_000;

const UNREADABLE = "Gemini could not read this video. It may be private, age-gated, or too long.";

/** Model id and what happened: ok, timeout, an HTTP status, or empty:<finish reason>. No lesson text. */
type Attempt = { model: string; outcome: string };

function runtimeEnv(name: string): string {
  return (process.env[name] ?? "").trim();
}

function youtubeUrl(videoId: string): string {
  return `https://www.youtube.com/watch?v=${videoId}`;
}

/** What one attempt cost, for the usage ledger. No lesson text. */
type AttemptUsage = { status: UsageStatus; usage: GeminiUsage | null; requestId?: string };

async function gemini(parts: unknown[], model: string, apiKey: string, timeoutMs: number) {
  const endpoint = `https://generativelanguage.googleapis.com/v1beta/models/${encodeURIComponent(model)}:generateContent`;
  let res: Response;
  try {
    res = await fetch(endpoint, {
      method: "POST",
      // Key in a header, not the URL, so it stays out of request logs.
      headers: { "content-type": "application/json", "x-goog-api-key": apiKey },
      body: JSON.stringify({
        contents: [{ role: "user", parts }],
        generationConfig: {
          temperature: 0.2,
          responseMimeType: "application/json",
          maxOutputTokens: LESSON_OUTPUT_TOKENS,
        },
      }),
      signal: AbortSignal.timeout(timeoutMs),
    });
  } catch (error) {
    // No response, so no usage to report: the ledger gets a timeout or failed event.
    const metered: AttemptUsage = { status: thrownStatus(error), usage: null };
    return {
      ok: false as const,
      status: 503,
      timedOut: true,
      message: "Gemini timed out while reading the video.",
      metered,
    };
  }
  const body = (await res.json().catch(() => null)) as {
    error?: { message?: string };
    candidates?: { finishReason?: string; content?: { parts?: { text?: string }[] } }[];
    promptFeedback?: { blockReason?: string };
    responseId?: string;
  } | null;
  const usage = readGeminiUsage(body);
  const requestId = safeRequestId(body?.responseId);
  if (!res.ok) {
    const message = body?.error?.message || `Gemini request failed (${res.status})`;
    const metered: AttemptUsage = { status: "failed", usage, requestId };
    return { ok: false as const, status: res.status, timedOut: false, message, metered };
  }
  const candidate = body?.candidates?.[0];
  const text = candidate?.content?.parts?.map((p) => p.text || "").join("") || "";
  const finish = candidate?.finishReason || body?.promptFeedback?.blockReason || "NO_CANDIDATE";
  const metered: AttemptUsage = { status: "succeeded", usage, requestId };
  return { ok: true as const, text, finish, metered };
}

function logBuild(videoId: string, attempts: Attempt[], model: string | null): void {
  // Model ids and status codes only. No lesson text.
  console.info(
    JSON.stringify({
      event: "gemini_lesson_build",
      youtube_video_id: videoId,
      model,
      attempts: attempts.map((item) => `${item.model}:${item.outcome}`),
    }),
  );
}

export async function POST(request: Request) {
  // No Gemini call until the API confirms a signed-in session for this request.
  const session = await requireLearningSession(request);
  if (!session.ok) return session.response;
  const verified: LearningSession = { jar: session.jar, setCookies: session.setCookies };
  return withSessionCookies(await buildLesson(request, verified), verified);
}

async function buildLesson(request: Request, session: LearningSession): Promise<NextResponse> {
  const started = Date.now();
  const apiKey = runtimeEnv("GEMINI_API_KEY");
  const configured = runtimeEnv("AI_CHAT_MODEL");
  if (!apiKey) {
    return NextResponse.json(
      { error: "GEMINI_API_KEY is not set on the web server." },
      { status: 503 },
    );
  }

  const payload = (await request.json().catch(() => null)) as { videoId?: string } | null;
  const videoId = payload?.videoId ?? "";
  if (!VIDEO_ID_RE.test(videoId) || videoId.startsWith("vid")) {
    return NextResponse.json({ error: "A public 11-character YouTube video id is required." }, { status: 400 });
  }

  const prompt = LESSON_PROMPT;

  const parts = [
    {
      fileData: {
        mimeType: "video/mp4",
        fileUri: youtubeUrl(videoId),
      },
    },
    { text: prompt },
  ];

  // Reserve the first model's worst case before any Gemini request, the model list included.
  // The chain is Flash-Lite only, so the first model's price bounds every attempt.
  const reserved = await reserveUsage(session, {
    operation: "web.lesson_build",
    provider: "gemini",
    model: lessonModelChain(configured, null)[0] ?? configured,
    est_input_tokens: estimateTokens(prompt),
    max_output_tokens: LESSON_OUTPUT_TOKENS,
  });
  if (!reserved.ok) return refusalResponse(reserved);

  const events: UsageEvent[] = [];
  try {
    return await runChain({ apiKey, configured, parts, videoId, started, events });
  } finally {
    // Fail open: the lesson (or error) goes back to the user whether or not this lands.
    await settleUsage(session, reserved.reservationId, events);
  }
}

async function runChain(input: {
  apiKey: string;
  configured: string;
  parts: unknown[];
  videoId: string;
  started: number;
  events: UsageEvent[];
}): Promise<NextResponse> {
  const { apiKey, configured, parts, videoId, started, events } = input;
  const record = (model: string, attemptStarted: number, metered: AttemptUsage) => {
    events.push(
      usageEvent({
        provider: "gemini",
        model,
        operation: "web.lesson_build",
        attempt: events.length + 1,
        status: metered.status,
        latencyMs: Date.now() - attemptStarted,
        usage: metered.usage,
        requestId: metered.requestId,
      }),
    );
  };
  const models = lessonModelChain(configured, await listGeminiModels(apiKey));
  const attempts: Attempt[] = [];
  let lastError = "";
  let stopped = false;
  passes: for (let pass = 0; pass < LESSON_PASSES && !stopped; pass += 1) {
    if (pass > 0) {
      if (BUILD_BUDGET_MS - (Date.now() - started) < PASS_BACKOFF_MS + MIN_ATTEMPT_MS) break;
      await new Promise((resolve) => setTimeout(resolve, PASS_BACKOFF_MS));
    }
    for (const model of models) {
      const left = BUILD_BUDGET_MS - (Date.now() - started);
      if (left < MIN_ATTEMPT_MS) break passes;
      const attemptStarted = Date.now();
      const result = await gemini(parts, model, apiKey, Math.min(ATTEMPT_TIMEOUT_MS, left));
      record(model, attemptStarted, result.metered);
      if (!result.ok) {
        attempts.push({ model, outcome: result.timedOut ? "timeout" : String(result.status) });
        lastError = result.message;
        if (!shouldTryNextModel(result.status, result.message)) {
          stopped = true;
          break;
        }
        continue;
      }
      const lesson = readLesson(result.text, result.finish);
      if (!lesson) {
        // Nothing usable from this model this time; the next model or the next pass may still read the video.
        attempts.push({ model, outcome: `empty:${result.finish}` });
        continue;
      }
      attempts.push({ model, outcome: "ok" });
      logBuild(videoId, attempts, model);
      return NextResponse.json({ videoId, ...lesson, model });
    }
  }

  logBuild(videoId, attempts, null);
  if (attempts.some((item) => item.outcome.startsWith("empty"))) {
    return NextResponse.json({ error: UNREADABLE }, { status: 422 });
  }
  return NextResponse.json(
    { error: lastError || "Gemini could not read this video." },
    { status: 502 },
  );
}
