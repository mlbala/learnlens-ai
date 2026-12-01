import { asTutorAnswer, type TutorAnswer } from "@/lib/lesson/answer";
import { buildLessonModelPrompt, type PromptEvidence } from "@/lib/lesson/model-prompt";
import type { ExplanationMode } from "@/lib/lesson/types";
import {
  estimateTokens,
  readGeminiUsage,
  safeRequestId,
  thrownStatus,
  usageEvent,
  type GeminiUsage,
  type UsageMeter,
  type UsageStatus,
} from "@/lib/server/usage";
import { searchTopicSources, type TopicSource } from "@/lib/search/topic-sources";

/**
 * `usage` is the Gemini call's token counts (null when it got no usage back, or did not run).
 * `code` is set only when metering refused the call (a budget or API refusal).
 */
export type GeminiAskResult =
  | { ok: true; answer: TutorAnswer; usage?: GeminiUsage | null }
  | { ok: false; status: number; error: string; code?: string; usage?: GeminiUsage | null };

export type GeminiAskOptions = {
  /** Reserve before the Gemini (and Tavily) call and settle after. Every route passes one. */
  meter?: UsageMeter;
};

function runtimeEnv(name: string): string {
  return (process.env[name] ?? "").trim();
}

function storedSources(sources: TopicSource[], externalSearch: boolean) {
  if (!externalSearch) return [];
  return sources
    .filter((source) => source.provider && source.url.startsWith("http"))
    .map((source) => ({
      title: source.title,
      url: source.url,
      kind: source.kind,
      provider: source.provider,
    }));
}

export async function askGeminiLesson(input: {
  question: string;
  transcript: string;
  title?: string;
  explanationMode?: ExplanationMode | string;
  externalSearch: boolean;
  packedHistory?: string;
  evidence?: PromptEvidence[];
  knownSources?: TopicSource[];
}, options: GeminiAskOptions = {}): Promise<GeminiAskResult> {
  const { meter } = options;
  const apiKey = runtimeEnv("GEMINI_API_KEY");
  const configured = runtimeEnv("AI_CHAT_MODEL");
  const model = /gemini-2\.5|gemini-2\.0|gemini-1\./i.test(configured)
    ? "gemini-3.5-flash-lite"
    : configured || "gemini-3.5-flash-lite";
  if (!apiKey) {
    return { ok: false, status: 503, error: "GEMINI_API_KEY is not set on the web server." };
  }
  const question = input.question.trim();
  const transcript = input.transcript.slice(0, 80_000);
  if (!question || !transcript) {
    return { ok: false, status: 400, error: "Question and lesson text are required." };
  }

  const found = input.evidence
    ? (input.knownSources ?? [])
    : input.externalSearch
      ? await searchTopicSources(question, { meter })
      : [];
  const prompt = buildLessonModelPrompt({
    title: input.title,
    transcript,
    question,
    explanationMode: input.explanationMode,
    externalSearch: input.externalSearch,
    packedHistory: input.packedHistory,
    sources: storedSources(found, input.externalSearch),
    evidence: input.evidence,
  });
  // Detailed answers with web search carry up to four web paragraphs on top of the lesson.
  const maxOutputTokens =
    input.explanationMode === "simple" ? 700 : input.externalSearch ? 3072 : 2048;
  if (meter?.refused) return refusedResult(meter.refused);
  const reservationId = meter
    ? await meter.reserve({
        operation: "web.lesson_ask",
        provider: "gemini",
        model,
        est_input_tokens: estimateTokens(prompt),
        max_output_tokens: maxOutputTokens,
      })
    : null;
  if (meter && !reservationId) return refusedResult(meter.refused);
  const started = Date.now();
  const settle = async (status: UsageStatus, usage: GeminiUsage | null, requestId?: string) => {
    if (!meter || !reservationId) return;
    await meter.settle(reservationId, [
      usageEvent({
        provider: "gemini",
        model,
        operation: "web.lesson_ask",
        attempt: 1,
        status,
        latencyMs: Date.now() - started,
        usage,
        requestId,
      }),
    ]);
  };
  // Key in a header, not the URL, so it stays out of request logs.
  const endpoint = `https://generativelanguage.googleapis.com/v1beta/models/${encodeURIComponent(model)}:generateContent`;
  let res: Response;
  try {
    res = await fetch(endpoint, {
      method: "POST",
      headers: { "content-type": "application/json", "x-goog-api-key": apiKey },
      body: JSON.stringify({
        contents: [{ role: "user", parts: [{ text: prompt }] }],
        generationConfig: {
          temperature: 0.2,
          maxOutputTokens,
          responseMimeType: "application/json",
        },
      }),
    });
  } catch (error) {
    await settle(thrownStatus(error), null);
    return { ok: false, status: 503, error: "Gemini is busy.", usage: null };
  }
  const body = (await res.json().catch(() => null)) as {
    candidates?: { content?: { parts?: { text?: string }[] } }[];
    responseId?: string;
  } | null;
  const usage = readGeminiUsage(body);
  await settle(res.ok ? "succeeded" : "failed", usage, safeRequestId(body?.responseId));
  if (!res.ok) {
    if (res.status === 429 || res.status === 503) {
      return { ok: false, status: 503, error: "Gemini is busy.", usage };
    }
    return { ok: false, status: 502, error: "Gemini could not answer.", usage };
  }
  const raw = body?.candidates?.[0]?.content?.parts?.map((part) => part.text || "").join("") || "";
  let parsed: unknown;
  try {
    parsed = JSON.parse(raw);
  } catch {
    parsed = { v: 1, lesson: [{ heading: "Answer", body: raw }], external: [], sources: [] };
  }
  const draft = parsed as { lesson?: unknown; external?: unknown };
  const answer = asTutorAnswer({
    v: 1,
    lesson: draft.lesson,
    external: input.externalSearch ? draft.external : [],
    sources: storedSources(found, input.externalSearch),
  });
  if (!answer) {
    return { ok: false, status: 502, error: "Gemini did not return a lesson panel.", usage };
  }
  return { ok: true, answer, usage };
}

function refusedResult(
  refusal: { status: number; code: string; message: string } | null,
): GeminiAskResult {
  const { status, code, message } = refusal ?? {
    status: 503,
    code: "API_UNAVAILABLE",
    message: "The lesson history service is unavailable.",
  };
  return { ok: false, status, error: message, code, usage: null };
}
