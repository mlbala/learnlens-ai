# Session 10 — One cost ledger with real model prices

**New Claude Code session.** Paste only this session. Prerequisite: `dev` is synced from `main`. Do not start session 11.

## Purpose
LLM cost tracking exists but only partly works:

- `apps/api/app/core/observability/cost.py` prices calls with placeholder rates (`v0-placeholder-not-live-rates`), one rate per provider, so every Gemini model costs the same.
- Four services write a `provider_runs` row: `grounded_qa.py`, `summarization.py`, `playlist_synthesis.py`, `tutor.py`. Only `grounded_qa.py` also calls `UsageService.record_provider_usage`, so the other three never count toward the workspace's monthly tokens or spend.
- `UsageService.record_provider_usage` reads the `usage_limits` row, adds in Python, and writes it back. Two requests at the same time can both pass the cap and one increment can be lost.

After this session there is one ledger call that every backend LLM call can use. It writes one `provider_runs` row, prices it from a versioned price file, and atomically adds the tokens and cost to the workspace's monthly totals. The four services above use it.

## Locked contract
- `provider_runs` stays the ledger table. Rows already in it stay valid. Existing foreign keys to it (`chat`, `summaries`, `tutor`) keep working.
- No prompt text, transcript text, answer text, or search snippets in the ledger. Counts, ids, model names, and status only.
- Prices come only from a checked-in price file. Never from a guess, and never from a live vendor API at runtime.
- The fake provider always costs 0 and is labelled `free`.
- Cost is still shown as an estimate. The disclaimer says it is based on list prices and is not the provider's invoice.
- Tests stay offline with fake providers. No paid calls.

## Current state you must preserve
- `GET /api/v1/usage` keeps its response shape. The web usage page (`apps/web/features/usage/usage-dashboard.tsx`) keeps working.
- Quota error codes stay the same: `WORKSPACE_TOKEN_QUOTA_EXCEEDED`, `WORKSPACE_SPEND_QUOTA_EXCEEDED`, `USAGE_QUOTA_EXCEEDED`.
- `grounded_qa.py` keeps its exactly-once effect: replaying the same `request_hash` does not count twice.
- `chat`, `summaries`, and `tutor` rows still link to their `provider_run_id`.

## Read first
`AGENTS.md`, `docs/08_DEVOPS_OBSERVABILITY_COST.md`, `docs/03_AI_PROVIDER_ROUTING.md`, `apps/api/app/core/observability/cost.py`, `apps/api/app/services/usage.py`, `apps/api/app/db/repositories/usage.py`, `apps/api/app/db/repositories/summaries.py` (`ProviderRunRepository`), `apps/api/app/db/models/summaries.py` (`ProviderRun`), `apps/api/app/db/models/usage.py`, the four services above, `apps/api/app/core/settings.py` (chat and embed model allowlists), `apps/api/tests/test_observability_cost.py`, and the latest migration `apps/api/alembic/versions/20261123_0013_video_pinned.py`.

## Implement only this
1. **Migration `20261130_0014_llm_call_ledger`.** Add these nullable or defaulted columns to `provider_runs`:
   - `user_id` (FK `users.id`, `ON DELETE SET NULL`)
   - `request_id` (String 64, indexed)
   - `trace_id` (String 64)
   - `attempt` (int, default 1)
   - `token_cached` (int)
   - `token_thinking` (int)
   - `tokens_estimated` (bool, default false)
   - `unit_count` (int, for per-request priced calls such as a web search)
   - `price_version` (String 64)
   - `price_status` (String 16): one of `priced`, `fallback`, `free`, `unpriced`
   - `source` (String 16, default `api`): `api` or `web`
   - `idempotency_key` (String 128, unique, nullable)

   Add an index on `(workspace_id, created_at)`. Update the `ProviderRun` model to match. The downgrade drops exactly these columns and indexes.
2. **Price file.** Add `apps/api/app/core/observability/model_prices.json`:
   ```json
   {
     "version": "2026-11-30",
     "currency": "USD",
     "token_models": [
       {"provider": "gemini", "model": "...", "input_per_mtok": 0.0, "output_per_mtok": 0.0,
        "cached_input_per_mtok": null, "thinking_per_mtok": null,
        "source_url": "https://...", "verified_on": "YYYY-MM-DD"}
     ],
     "per_request": [
       {"provider": "tavily", "operation": "search_basic", "usd_per_request": 0.0,
        "source_url": "https://...", "verified_on": "YYYY-MM-DD"}
     ]
   }
   ```
   Fill in the real list prices for every model the app can use:
   - the chat and embed models in the `.env.example` allowlists and defaults
   - the web lesson model chain in `apps/web/lib/lesson/gemini-models.ts`
   - the `AI_CHAT_MODEL` used by the web Gemini calls
   - Tavily basic search

   Take each price only from the vendor's official pricing page, fetched in this session, and record its `source_url` and `verified_on`. If you cannot fetch a page, leave that model out and say so in your reply. Do not invent a number. When `thinking_per_mtok` is null, thinking tokens are priced at the output rate. Also add a fake entry priced at 0.
3. **Pricing module.** Replace the placeholder table in `cost.py`, keeping `estimate_provider_cost` importable. It accepts `token_cached`, `token_thinking`, and `unit_count` as optional keyword arguments and returns `price_version` and `price_status`:
   - exact model match → `priced`
   - unknown model of a known provider → `fallback`, priced at that provider's **most expensive** listed model, so budgets err high
   - unknown provider → `unpriced`, cost `None`, tokens still counted, one warning log line with provider and model only
   - fake → `free`

   Cached input tokens are priced at `cached_input_per_mtok` when it is set, otherwise at the input rate. Set `COST_ESTIMATE_VERSION` to the price file's `version`. Rewrite the disclaimer as: "Estimated from list prices (version X). Not your provider invoice." Load and validate the file once with Pydantic v2. A missing or malformed file fails at startup, not mid-request.
4. **Ledger service.** Add `apps/api/app/services/usage_ledger.py` with `UsageLedger.record(...) -> ProviderRun`. It takes:
   - `workspace_id`, `user_id`
   - `provider`, `model`, `operation`
   - `request_hash`, `prompt_version`
   - the token counts, `tokens_estimated`, `unit_count`
   - `latency_ms`, `status`, `attempt`, `source`
   - `request_id`, `trace_id`
   - `idempotency_key`, `metadata_json`

   It prices the call, inserts the row, and adds to the monthly `usage_limits` totals in **one atomic SQL `UPDATE ... SET x = x + :n`**. Create the month's row with a dialect-appropriate insert-or-ignore (Postgres `ON CONFLICT DO NOTHING`; SQLite in tests). A repeated `idempotency_key` returns the existing row and adds nothing. Only `status="succeeded"` rows and rows with token counts add tokens; every row adds to `requests_used`. An `unpriced` row adds tokens but no spend.
5. **Cap check on record.** The call has already happened and been billed, so recording never drops usage. Always add the real tokens and cost. Use `UPDATE ... RETURNING` to read the new totals in the same statement. If either total is now over its cap, set `metadata_json.over_cap = true` on the row and raise `WorkspaceQuotaExceeded` (keeping today's behaviour), so the caller does not use the result and the next call is blocked. Blocking a call *before* it is made is session 12. Make `UsageService.record_provider_usage` a thin wrapper over the ledger, or remove it if nothing else calls it.
6. **Use the ledger in the four services.** In `grounded_qa.py`, `summarization.py`, `playlist_synthesis.py`, and `tutor.py`, replace `ProviderRunRepository.create` plus any `record_provider_usage` call with one `UsageLedger.record`. Pass `user_id` where the service has it. Use `request_hash` as `idempotency_key` where the service already dedupes on it. Fix `tutor.py`'s hardcoded `latency_ms=0` to measure real latency.

## Out of scope
Metering lesson chat, judge, reviewer, subject gate, rerank, or embeddings (session 11); pre-call budget checks (session 12); web routes (session 13); dashboard changes (session 14); billing reconciliation (session 15); OpenTelemetry export; changes to model selection.

## Acceptance
- Summaries, playlist synthesis, and tutor calls now raise the workspace's `tokens_used` and `estimated_spend_usd`.
- Pricing: a priced model's cost matches a hand calculation from the price file. An unknown model of a known provider is priced at that provider's highest rate with `fallback`. An unknown provider gives `unpriced` and a null cost. The fake provider gives 0 and `free`.
- 20 concurrent `record` calls against one workspace end with exact totals: no lost increments. Use Postgres when `DATABASE_URL` points at one (mark it `integration`); otherwise use SQLite with one shared connection.
- A record that takes the total over the cap still adds its tokens, is flagged `over_cap`, and raises `WorkspaceQuotaExceeded`.
- The same `idempotency_key` recorded twice adds once.
- Migration upgrade, then downgrade, then upgrade runs clean in `test_migrations.py`.
- `GET /api/v1/usage` still returns the same shape, and `estimate_version` equals the price file version.

## Tests
Extend `apps/api/tests/test_observability_cost.py`, and add `apps/api/tests/test_usage_ledger.py` covering pricing cases, atomic increments, the cap, idempotency, `over_cap` rows, and the three services that were not counted before. Run `make lint`, `make typecheck`, and `make test`.

## Done means
Reply with:
- what you implemented
- the files changed
- the test results with counts
- which models were priced, each with its source URL, and which were left out
- one manual check: `make migrate` on a Neon dev branch, then `GET /api/v1/usage`
- risks
- a suggested commit message

Then follow the `AGENTS.md` git flow: commit on `dev` with the repo's git user and no assistant attribution, push, merge to `main` as "Merge branch 'dev'", and push `main`. Stop.
