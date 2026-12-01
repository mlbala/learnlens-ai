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

## Deployment notes

- No local database volumes in any environment.
- Secrets only via environment variables or a secrets manager.
- Document Neon and Qdrant Cloud project/cluster creation steps in the main README.
