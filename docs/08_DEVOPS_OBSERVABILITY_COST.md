# 08 — DevOps, Observability and Cost Controls

## Environments

- **Local development:** Next.js + FastAPI on the developer machine. Redis via Docker Compose (lightweight).  
  **Neon** (cloud Postgres) and **Qdrant Cloud** (free tier) are the only data stores.
- **CI:** Uses fake providers and in-memory or test doubles where possible. Neon and Qdrant Cloud free tiers can be used for integration tests if credentials are provided as secrets.
- **Production:** Same topology — Neon + Qdrant Cloud (or upgraded tiers) + containerized API/worker + optional Vercel for the web frontend.

## Free-tier limits (development)

| Service | Free tier (approx.) | Idle behavior | Notes |
|---------|---------------------|---------------|-------|
| Neon | ~1 GB storage per project | Scales to zero after idle | Generous for development |
| Qdrant Cloud | 0.5 vCPU / 1 GB RAM / 4 GB disk | Suspended after ~1 week; deleted after ~4 weeks if not reactivated | Monitor usage; re-activate periodically |
| Redis | Local Docker or free cloud option | — | Keep small |

## Required environment variables

```bash
DATABASE_URL=postgresql://...@ep-xxx.neon.tech/neondb?sslmode=require
QDRANT_URL=https://xxx.cloud.qdrant.io
QDRANT_API_KEY=...
REDIS_URL=redis://localhost:6379
```

## Observability

- Structured logging with request IDs.
- Health endpoints that check Neon and Qdrant Cloud connectivity.
- OpenTelemetry instrumentation hooks (phase 15).
- Cost tracking table for LLM provider usage (`provider_runs`).
- Simple dashboard or admin view showing current free-tier headroom when possible.

## Usage breakdown and LLM traces (session 14)

The usage page (`/settings/usage`) reads two more endpoints, both scoped to the signed-in
user's workspace and computed with SQL aggregates on the `(workspace_id, created_at)` index:

- `GET /api/v1/usage/breakdown?period=YYYY-MM` — cost and tokens by day, operation, model,
  and source (`api` or `web`); unpriced and fallback-priced models; refused and failed calls.
- `GET /api/v1/usage/recent?limit=20` — the latest requests (last 30 days), one per trace:
  top-level operation, `video_id` / `thread_id`, calls, tokens, cost, and the slowest call.

All costs are estimates from the checked-in list prices (`model_prices.json`).

Every metered LLM or embedding call runs in a `gen_ai.call` span with the OpenTelemetry
GenAI attributes `gen_ai.system`, `gen_ai.request.model`, `gen_ai.operation.name`,
`gen_ai.usage.input_tokens`, `gen_ai.usage.output_tokens`, plus `learnlens.cost_usd`,
`learnlens.price_status`, `learnlens.attempt`, and `learnlens.ledger_id`. A failed call
records its error code as the span's error status. The ledger row stores the span's
`trace_id`, and the web server sends a `traceparent` header on its API calls, so the
calls of one lesson or question share one trace. Spans never carry prompt, answer,
transcript, or search text; the attribute sanitizer runs on every attribute.

### Optional OTLP export

Off by default: spans are written as `span_finished` log lines only, and the exporter is
not imported. Set `OTEL_EXPORTER_OTLP_ENDPOINT` to an OTLP HTTP base URL to also send
finished spans (batched) with the OpenTelemetry SDK; `/v1/traces` is appended. Optional
`OTEL_EXPORTER_OTLP_HEADERS` (`key=value,key2=value2`) carries auth. Tests never export.
No paid tracing service is required. Targets that accept OTLP HTTP:

| Target | Endpoint | Notes |
|--------|----------|-------|
| Langfuse (cloud or self-hosted) | `https://cloud.langfuse.com/api/public/otel` | Header `Authorization=Basic%20<base64(pk:sk)>`. Free hobby tier; open source self-host. |
| Arize Phoenix (local) | `http://localhost:6006` | `docker run -p 6006:6006 arizephoenix/phoenix`; open source, no account. |
| Grafana Tempo (via an OTel collector or Alloy) | `http://localhost:4318` | Open source; view traces in Grafana. |

## Cost controls

- Default to fake providers until explicitly switched.
- Per-workspace usage limits enforced in Neon.
- No automatic paid API calls on startup or in background jobs unless configured.
- Document expected embedding and chat costs before enabling live providers.

## Cost tracking (session 15)

### Where the ledger lives

Every backend and web model or paid-API call writes one row to `provider_runs` in Neon
(counts, ids, model, status, `cost_estimate_usd`, `price_status`, `request_id`,
`trace_id`, `source` = `api` or `web`). Monthly per-workspace totals live in
`usage_limits`. Rows never hold prompt, answer, transcript, or search text. The cost is an
estimate from list prices, not the invoice. Reading it needs the ledger migration
(`20261130_0014`) or later. A database behind that makes both tools below stop with
"provider_runs is missing ledger columns": run `make migrate` against it first.

### Updating prices

1. Open the vendor's official pricing page and copy the per-million-token (or per-request)
   list price into `apps/api/app/core/observability/model_prices.json`. Set `source_url`
   to that page and `verified_on` to today. Never guess a number: leave a model out if you
   cannot read its page.
2. Bump the file's `version` (the date of the change). New ledger rows record it as
   `price_version`; old rows keep the version they were priced with.
3. Run `make check-prices`. It fails when any entry's `verified_on` is more than 90 days old,
   or when a model in the chat or embed allowlists (environment and `.env.example`) or the
   web lesson chain (`apps/web/lib/lesson/gemini-models.ts`) has no entry. CI runs it as a
   warning, so re-verify prices at least once a quarter.

### Reconciling with the bills

Download last month's usage export from each provider into `artifacts/billing/<YYYY-MM>/`
(gitignored, never commit a bill):

| Provider | Where | What to export |
|----------|-------|----------------|
| OpenAI | platform.openai.com → Usage | Cost tab, group by line item, all projects, CSV |
| Google (Gemini) | Cloud console → Billing → Reports | Filter service "Generative Language API", group by SKU, daily, CSV download |
| DeepSeek | platform.deepseek.com → Usage | Export the month's usage (USD) |
| Tavily | app.tavily.com → Usage | Usage / credits CSV for the month |

Only view and download; billing settings, limits, and keys are out of scope. Then run:

```bash
make reconcile-costs PERIOD=2026-11 FILES="artifacts/billing/2026-11/*.csv"
```

The tool recognises each file by its header row: Google `Service description`,
`SKU description`, a usage date, and `Cost`; OpenAI `line_item` and `amount_value` (or
`cost`); DeepSeek `Model`, `Cost`, and cache-hit token columns; Tavily `Credits`. Headers
are matched case-insensitively with punctuation ignored. A file it does not recognise fails
with the columns each layout expects. If a vendor renames a column, add the new name to the
layout's aliases in `apps/api/app/ops/reconcile_costs.py`. Exports in a currency other than
USD are refused. The Tavily usage export counts credits only, so its billed cost is the
credits times the price file's per-credit rate.

The tool sums the ledger over all workspaces by UTC day, provider, and model (dated snapshot
suffixes such as `-2024-07-18` are dropped on both sides), prints a table, and writes the
same data to `artifacts/reconcile/<YYYY-MM>.json`. Providers with no export in `FILES` are
listed as "not reconciled".

### Reading drift

- `diff_usd` is ledger minus billed: positive means the ledger estimated high, negative
  means the bill is higher than the ledger.
- `drift` flags a row more than 10% **and** more than USD 0.50 off. Small rows can be far off
  in percent without being flagged. Look at the provider `TOTAL` lines first.
- Day-level noise near midnight is normal: OpenAI exports in UTC, but Google billing reports
  use Pacific time. Compare the totals before chasing a single day.
- A persistently negative diff means calls the ledger missed (an unmetered path, a failed
  settle), or a price in the file that is too low. A persistently positive diff usually
  means free-tier usage, discounts, batch or off-peak rates, or cached-input pricing the
  file does not model (DeepSeek's file entries use peak-hour rates).
- A row with a billed cost and `ledger_usd` 0 is a model the app called without writing
  ledger rows, or one whose rows are all `unpriced`.

### When a model shows as `unpriced`

`unpriced` means the provider has no entry in the price file, so the ledger has token counts
but a null cost, and budgets check that call's tokens only (no spend cap). In the
reconcile table, `unpriced` marks a billed model with no price entry. To fix it, add the
model's list price to `model_prices.json` (see "Updating prices"), bump `version`, and run
`make check-prices`. Rows already written stay unpriced. Their tokens are in the ledger, and
their billed cost is in the export. As of session 15, every Gemini model is unpriced: the
Gemini pricing page could not be fetched when the file was created.

### Live check

`ALLOW_PAID_SMOKE=1 make cost-smoke` spends real money: one summary, one embedding index of
a two-chunk fixture transcript, one lesson-chat question with web search, one `gemini-ask`
with web search, and one web lesson build (`VIDEO_URL`, else the shortest video in the
workspace). Before running it:

- point `DATABASE_URL` and `NEON_BRANCH` at a Neon **dev** branch migrated to head, for this
  command and for both servers (it refuses `production`/`main`);
- start the API (`make dev`) and the web dev server with real keys and `INTERNAL_USAGE_TOKEN`.

It prints the new ledger rows by `request_id` with operation, tokens, and cost, and fails if
an expected operation wrote no row. `COST_SMOKE_CAP_USD` (default 0.50) stops it once an
upper bound of the running cost passes the cap. The bound prices unpriced tokens at the
file's most expensive rates.

## Deployment notes

- No local database volumes in any environment.
- Secrets only via environment variables or a secrets manager.
- Document Neon and Qdrant Cloud project/cluster creation steps in the main README.
