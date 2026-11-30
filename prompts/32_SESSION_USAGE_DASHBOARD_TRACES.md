# Session 14 — Usage breakdown, cost per lesson, and LLM traces

**New Claude Code session.** Paste only this session. Prerequisite: session 13 (`31_SESSION_WEB_USAGE.md`) is merged to `main`, and `dev` is synced from `main`. Do not start session 15.

## Purpose
After session 13, every paid call is in the `provider_runs` ledger, but the usage page still shows only monthly totals. You cannot see:

- which feature costs the most
- what one lesson or one question cost
- whether a model is unpriced

Tracing (`apps/api/app/core/observability/tracing.py`) only writes log lines, so a slow or expensive request cannot be followed across its calls in a trace viewer.

After this session:
- the usage page breaks cost down by day, operation, provider, model, and source
- it shows the cost of recent lessons and questions
- it warns about unpriced or fallback-priced models
- every metered call emits a span with standard GenAI attributes, which can optionally be exported over OTLP

## Locked contract
- All numbers come from the ledger. The page keeps saying they are estimates from list prices.
- Every query is scoped to the signed-in user's workspace. A member sees only their workspace.
- Spans carry ids, counts, model names, and cost. No prompt, answer, transcript, or search text. The existing sanitizer still runs on every attribute.
- OTLP export is **off by default**. It turns on only when `OTEL_EXPORTER_OTLP_ENDPOINT` is set. Tests never export. No paid tracing service is required.

## Current state you must preserve
- The `GET /api/v1/usage` response keeps its existing fields. New data goes in new fields or a new endpoint.
- The current usage page sections stay. New sections are added below them.
- Log-line tracing keeps working when OTLP is off.

## Read first
`AGENTS.md`, `docs/07_UI_UX_DESIGN_SYSTEM.md`, `docs/08_DEVOPS_OBSERVABILITY_COST.md`, `apps/api/app/api/v1/usage.py`, `apps/api/app/services/usage.py`, `apps/api/app/services/usage_ledger.py`, `apps/api/app/ai/metering.py`, `apps/api/app/core/observability/tracing.py`, `apps/api/app/core/observability/sanitize.py`, `apps/web/features/usage/usage-dashboard.tsx`, `apps/web/app/settings/usage/page.tsx`, and the existing design-system components in `apps/web/components/`.

## Implement only this
1. **Breakdown endpoint.** Add `GET /api/v1/usage/breakdown?period=YYYY-MM`. It returns:
   - `by_day`: date, cost, tokens
   - `by_operation`, `by_model`, `by_source`: each with calls, tokens in, tokens out, and cost
   - `unpriced_models` and `fallback_models` seen this month
   - `refused_calls` and `failed_calls` counts

   Use SQL aggregates with the `(workspace_id, created_at)` index. Do not load rows into Python.
2. **Recent lessons and questions.** Add `GET /api/v1/usage/recent?limit=20`, which groups ledger rows by `request_id` into recent requests. Each request has:
   - a top-level operation (`lesson_chat`, `web.lesson_build`, `summary`, ...)
   - a `video_id` or `thread_id` from the metadata when present
   - started-at time, number of calls, total tokens, total cost
   - the slowest call's operation and latency

   No titles or text. The web resolves video titles from data it already has, if it can.
3. **Usage page.** In `usage-dashboard.tsx`, add sections using the existing design-system components and chart style:
   - a cost-by-day chart
   - a table by operation, sortable by cost
   - a table by model
   - a recent requests list
   - a warning banner listing unpriced or fallback-priced models, with the text: "Some calls used models missing from the price list. Their cost is shown as a high estimate or not counted."

   Empty and loading states follow the design system.
4. **GenAI spans.** In the metered wrappers, wrap each call in `start_span("gen_ai.call")` with these attributes:
   - `gen_ai.system`, `gen_ai.request.model`
   - `gen_ai.operation.name`, set to the ledger operation
   - `gen_ai.usage.input_tokens`, `gen_ai.usage.output_tokens`
   - `learnlens.cost_usd`, `learnlens.price_status`, `learnlens.attempt`, `learnlens.ledger_id`

   Record the error code on failure. Store `trace_id` on the ledger row. In the web usage helper from session 13, send the `traceparent` header so web events join the same trace.
5. **Optional OTLP export.** When `OTEL_EXPORTER_OTLP_ENDPOINT` is set, export finished spans with the OpenTelemetry SDK's OTLP HTTP exporter in a batch processor. Add the dependency, and document the variable in `.env.example` and `docs/08_DEVOPS_OBSERVABILITY_COST.md` (a short section on Langfuse, Phoenix, or Grafana Tempo as targets). When it is unset, do not import the exporter.

## Out of scope
Billing reconciliation (session 15); new caps; per-user budgets; alerting; changing what is metered.

## Acceptance
- With fixture ledger rows across two workspaces, the breakdown and recent endpoints return only the caller's workspace, and the totals match a hand sum.
- Unpriced and fallback models appear in the response, and the banner shows on the page.
- The usage page renders at 375, 768, and 1280 widths with data, empty, and loading states.
- One lesson-chat question produces one trace in which every `gen_ai.call` span shares the trace id, and the ledger rows carry the same `trace_id`.
- No span attribute contains question, answer, or transcript text (asserted by test).
- With `OTEL_EXPORTER_OTLP_ENDPOINT` unset, no exporter is created. With it set to a local test endpoint (mocked), spans are sent.

## Tests
Add `apps/api/tests/test_usage_breakdown.py` and `apps/api/tests/test_genai_spans.py`, and extend the web usage dashboard tests. Run `make lint`, `make typecheck`, `make test`, `npm run test --workspace=@learnlens/web`, and `npm run build --workspace=@learnlens/web`.

## Done means
Reply with:
- what you implemented
- the files changed
- the test results with counts
- one manual check: open `/settings/usage` after asking two questions and building one lesson
- risks
- a suggested commit message

Then follow the `AGENTS.md` git flow: commit on `dev` with the repo's git user and no assistant attribution, push, merge to `main` as "Merge branch 'dev'", and push `main`. Stop.
