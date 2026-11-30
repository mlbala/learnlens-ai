# Session 13 — Meter and budget the web app's Gemini and Tavily calls

**New Claude Code session.** Paste only this session. Prerequisites, all merged to `main`, with `dev` synced from `main`:

- session 9 (`27_SESSION_GEMINI_ROUTE_AUTH.md`), so `requireLearningSession` exists
- session 12 (`30_SESSION_BUDGET_PRECHECK.md`)

Do not start session 14.

## Purpose
The Next.js server calls paid providers directly, and the backend never sees these calls:

- `POST /api/gemini-lesson` (`apps/web/app/api/gemini-lesson/route.ts`) builds a lesson with Gemini. It tries a chain of models with a retry pass (`apps/web/lib/lesson/gemini-models.ts`), so one lesson can be several billed attempts.
- `POST /api/gemini-ask` uses `askGeminiLesson` in `apps/web/lib/lesson/gemini-ask.ts`.
- `buildSearchPlan` in `apps/web/lib/search/search-plan.ts` makes a Gemini call during `POST /api/lesson-chat`.
- `searchTopicSources` in `apps/web/lib/search/topic-sources.ts` calls Tavily (paid per request), Semantic Scholar, and OpenAlex (free).

Lesson builds are likely the largest Gemini cost. After this session, each of these calls is checked against the workspace budget before it runs and recorded in the backend ledger after it runs.

## Locked contract
- The web server never sends a cost. It sends provider, model, operation, status, token counts, and latency. The API prices every event from `model_prices.json`.
- Two new API endpoints:
  - `POST /api/v1/usage/reserve`. Body: `{ operation, provider, model, est_input_tokens, max_output_tokens | unit_count }`. Returns `{ reservation_id }`, or 402/429 with the session 12 codes.
  - `POST /api/v1/usage/settle`. Body: `{ reservation_id, events: [...] }`, one event per attempt.

  Both require the signed-in user's session (`CsrfAuth`) **and** the header `X-LearnLens-Internal: <INTERNAL_USAGE_TOKEN>`. If the token is missing or wrong, return 403. If `INTERNAL_USAGE_TOKEN` is unset on the API, return 503 and refuse. Browsers never get the token. Its value is compared in constant time.
- Each settle event:
  - `idempotency_key` (the web makes a UUID per attempt; a replay adds nothing)
  - `provider`: `gemini` or `tavily`
  - `model`, `operation`
  - `attempt`, `status`: `succeeded`, `failed`, or `timeout`
  - `input_tokens`, `output_tokens`, `cached_tokens`, `thinking_tokens`, or `unit_count`
  - `latency_ms`, `request_id`

  Validate it with Pydantic, rejecting negative numbers, unknown providers, and more than 20 events. Rows are written with `source="web"`.
- Operation names: `web.lesson_build`, `web.lesson_ask`, `web.search_plan`, `web.search_tavily`. Semantic Scholar and OpenAlex are free and are not recorded.
- **Fail closed before, fail open after.**
  - If reserve fails or the API is down, the paid call does not run. The route returns the budget message, or 503 `API_UNAVAILABLE`.
  - If settle fails after the paid call, the user still gets their answer. The web retries settle once, then logs `usage_settle_failed` with operation, model, and token counts (no text). The unsettled reservation expires through the session 12 sweep.
- No prompt, lesson, transcript, question, or search-result text crosses into the usage endpoints or logs.

## Current state you must preserve
- Lesson building, the model chain, retries, and the 170s budget in `gemini-lesson` behave as before for a user with budget left.
- `gemini-ask` and `lesson-chat` answers are unchanged.
- Session 9's session checks run first, before reserve.
- Existing web tests stay green, including `gemini-lesson-models.test.ts`, `gemini-route-auth.test.ts`, and `signed-out.test.ts`.

## Read first
`AGENTS.md`, every file named above, `apps/web/lib/server/learning-api.ts`, `apps/api/app/api/v1/usage.py`, `apps/api/app/services/usage_ledger.py`, `apps/api/app/api/deps.py`, `apps/api/app/core/settings.py`, `.env.example`, and `.github/workflows/ci.yml`.

## Implement only this
1. **API.**
   - Add `INTERNAL_USAGE_TOKEN` to settings and `.env.example` with no default.
   - Add the two endpoints in `apps/api/app/api/v1/usage.py`. They use `UsageLedger.reserve` and `settle`, scoped to the session's workspace and user. A reservation id from another workspace returns 404.
   - Add per-request pricing for `unit_count` events (Tavily).
2. **Web helper.** Add `apps/web/lib/server/usage.ts`:
   - `reserveUsage(session, input)`
   - `settleUsage(session, reservationId, events)`
   - `estimateTokens(text) = Math.ceil(text.length / 4)`

   Both helpers use the verified session jar from `requireLearningSession` and send the internal header from `process.env.INTERNAL_USAGE_TOKEN`.
3. **Read Gemini usage.** Gemini responses carry `usageMetadata` (`promptTokenCount`, `candidatesTokenCount`, `cachedContentTokenCount`, `thoughtsTokenCount`). Return these counts from the lesson route's per-attempt code, from `askGeminiLesson`, and from `buildSearchPlan`, without changing their other return values for existing callers. An attempt with no response (timeout, network error) is an event with `status` `timeout` or `failed` and no tokens.
4. **Wire the routes.**
   - `gemini-lesson`: reserve once for the worst case of the first model, then settle with one event per attempt in the chain.
   - `gemini-ask`: reserve, then settle.
   - `lesson-chat`: reserve and settle around `buildSearchPlan`, and around the Tavily request in `searchTopicSources`, with `unit_count: 1` per Tavily request.

   The Gemini call's `max_output_tokens` (or the value the route already sends) is the reservation's output bound.
5. **Move the API key out of the URL.** `gemini-ask.ts` and `search-plan.ts` still put `?key=` in the Gemini URL. Send it as the `x-goog-api-key` header, as `gemini-lesson` already does.
6. **CI.** Pass a dummy `INTERNAL_USAGE_TOKEN` in the test jobs. Add the new web test file to the web safety-tests step.
7. **Set up the token yourself. The operator will not do it.**
   - Generate one value with `openssl rand -hex 32`. Never print it, echo it, log it, or commit it.
   - Find how each process loads its environment: the API (`make dev`), the web dev server, and both compose files. Write the same value as `INTERNAL_USAGE_TOKEN` into every gitignored env file those processes read (for example the root `.env`, and `apps/web/.env.local` if the web dev server reads that). If a file already has the key, keep its value.
   - Add `INTERNAL_USAGE_TOKEN: ${INTERNAL_USAGE_TOKEN:-}` to the `api` and `web` services in `compose.yaml` and `compose.prod.yaml`.
   - Confirm `git check-ignore` covers every file you wrote the value to.
   - Prove the API and web will see the same value by comparing the first 8 characters of each side's `sha256` (print only those 8). Do not print the value.
   - If you find a hosted deployment config (Vercel, Render, Fly, or similar), do not try to change it. List the exact variable the operator must add there.

## Out of scope
Moving the Gemini calls into FastAPI; dashboard changes (session 14); per-user caps; free providers; changing models, prompts, or the model chain.

## Acceptance
- A lesson build that tries two models (first returns 503, second succeeds) records two `web.lesson_build` rows: the first with no tokens and status `failed`, the second with the `usageMetadata` counts. Totals equal the second row's priced cost.
- With the budget used up, `gemini-lesson`, `gemini-ask`, and the paid parts of `lesson-chat` return the budget message, and the mocked `fetch` sees no request to `generativelanguage.googleapis.com` or `api.tavily.com`.
- With the API down at reserve time, no paid call runs, and the route returns 503.
- With settle failing after a successful call, the user still gets the lesson or answer, and `usage_settle_failed` is logged once after one retry.
- The usage endpoints return 403 without the internal header, 503 if the API has no token set, and 401 without a session. A settle replay with the same `idempotency_key` adds nothing. A client-sent `cost` field is ignored, or rejected as an extra field.
- No Gemini URL in the web code contains `key=`.

## Tests
Add:
- `apps/api/tests/test_usage_web_events.py` for auth, the internal token, validation, idempotency, workspace scoping, and Tavily pricing
- `apps/web/tests/web-usage-metering.test.ts` (`// @vitest-environment node`, mocked `fetch` by URL) for the cases above

Run `make lint`, `make typecheck`, `make test`, `npm run test --workspace=@learnlens/web`, and `npm run build --workspace=@learnlens/web`.

## Done means
Reply with:
- what you implemented
- the files changed
- the test results with counts
- one manual check: with `make dev` and the web dev server running with real keys on a dev branch, build one lesson, then query `provider_runs` where `source='web'`
- risks
- a suggested commit message

Also list which env files now hold `INTERNAL_USAGE_TOKEN` (names only), and give the matching hash prefix. Then follow the `AGENTS.md` git flow: commit on `dev` with the repo's git user and no assistant attribution, push, merge to `main` as "Merge branch 'dev'", and push `main`. Stop.
