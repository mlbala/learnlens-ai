# Session 12 — Stop a call before it can pass the budget

**New Claude Code session.** Paste only this session. Prerequisite: session 11 (`29_SESSION_METERED_MODELS.md`) is merged to `main`, and `dev` is synced from `main`. Do not start session 13.

## Purpose
After session 11, every backend call is recorded after it runs. A workspace near its cap can still start several expensive calls at once, and all of them run, because the cap is only checked when usage is recorded. A lesson-chat question makes up to six calls (answer, follow-up, judge, reviewer, subject gate, rerank), so the overshoot can be large.

After this session, each metered call **reserves** its worst-case cost before it runs. A call that could pass the workspace's token or spend cap is refused before any network request. The reservation is replaced by the real cost when the call finishes.

## Locked contract
- The reservation is worst case:
  - input tokens are estimated as `ceil(chars / 4)` over the instructions, user input, and evidence
  - output tokens are `max_output_tokens`
  - the price is the model's price, or the provider's highest price for an unknown model
  - an embedding call reserves its estimated input tokens
- Reserve and release are single atomic SQL statements on `usage_limits`. Add `tokens_reserved` and `spend_reserved_usd` columns. The cap check is `used + reserved + this_reservation <= cap`.
- On finish, success or failure, the reservation is released in the same statement that adds the real usage. A crash between reserve and release must not lock the workspace forever: reservations older than 10 minutes are ignored by the check and cleared by a sweep.
- Refusal uses the existing codes: `WORKSPACE_TOKEN_QUOTA_EXCEEDED` (HTTP 429) or `WORKSPACE_SPEND_QUOTA_EXCEEDED` (HTTP 402), with a plain message: "This workspace has used its AI budget for this month."
- An `unpriced` model reserves tokens only. Spend is not checked for it, and one warning is logged per process per model.
- Fake providers reserve too, so tests exercise the path, but at a cost of 0.

## Current state you must preserve
- Session 11's metering, ledger rows, and operation names.
- `UsageService.check_request_allowed` and `check_job_allowed` keep working for request and job caps.
- A refused call writes a ledger row with `status="refused_budget"`, no tokens, and no cost, so refusals are visible.
- The lesson-chat route turns a budget refusal into its normal error response. The web shows the message instead of a generic failure.

## Read first
`AGENTS.md`, `apps/api/app/ai/metering.py`, `apps/api/app/services/usage_ledger.py`, `apps/api/app/services/usage.py`, `apps/api/app/db/models/usage.py`, `apps/api/app/core/quota_middleware.py`, `apps/api/app/api/v1/lesson_chat.py`, `apps/api/app/core/errors.py`, and `apps/web/lib/lesson/client.ts`.

## Implement only this
1. **Migration `20261201_0015_usage_reservations`.** Add these columns to `usage_limits`, each `NOT NULL DEFAULT 0`:
   - `tokens_reserved` (int)
   - `spend_reserved_usd` (Numeric 12,6)
   - `reservations_open` (int)

   Add a `usage_reservations` table (`id`, `workspace_id`, `period`, `tokens`, `spend_usd`, `created_at`, `released_at`) so stale reservations can be swept.
2. **`UsageLedger.reserve(...) -> Reservation`.** In one conditional `UPDATE ... WHERE` with `RETURNING`, it adds the reservation to the month's totals only if `used + reserved + this <= cap` for both tokens and spend, counting only reservations younger than 10 minutes. If no row is updated, it raises `WorkspaceQuotaExceeded` with the right code. It also inserts the `usage_reservations` row.
3. **`UsageLedger.settle(reservation, real usage)`.** It subtracts the reservation and adds the real usage in one statement, marks the reservation released, and writes the ledger row. It is idempotent: settling the same reservation twice changes nothing.
4. **Wire it into `MeteredTextModel` and `MeteredEmbeddingModel`.** Reserve before the call, settle in `finally`. A refusal writes the `refused_budget` row and raises before the adapter is called.
5. **Sweep.** Add `UsageLedger.sweep_stale(older_than=10 min)`, which releases old open reservations and logs a count. Call it at most once a minute from `reserve`, cheaply.
6. **Error surface.** Make sure the API's error mapper returns 429 or 402 with the codes and message above. In `apps/web/lib/lesson/client.ts`, show that message through the existing error path.

## Out of scope
Web routes (session 13); per-user caps; changing cap values; dashboard changes (session 14); a rate limiter.

## Acceptance
- With $0.01 of budget left and a call whose worst case is $0.02, the call is refused, the mocked SDK is never called, and a `refused_budget` row is written.
- 10 concurrent calls (fake provider priced at a test rate) against a budget that fits exactly 3 worst cases: exactly 3 run and 7 are refused.
- After a call that used less than it reserved, the totals equal the real usage, and `tokens_reserved` and `spend_reserved_usd` are back to 0.
- A reservation left open (simulated crash) stops counting after 10 minutes, and the sweep clears it.
- Settling twice adds once.
- A lesson-chat question refused for budget returns 402 or 429 with the message, and the web shows it.

## Tests
Add `apps/api/tests/test_budget_reservations.py`, and extend `test_metering.py` and `test_migrations.py`. Add one web test for the budget message. Run `make lint`, `make typecheck`, `make test`, and `npm run test --workspace=@learnlens/web`.

## Done means
Reply with:
- what you implemented
- the files changed
- the test results with counts
- one manual check: set `USAGE_WORKSPACE_SPEND_CAP_USD` very low on a dev branch with a real provider, ask a question, and confirm the refusal and that no provider call was made
- risks
- a suggested commit message

Then follow the `AGENTS.md` git flow: commit on `dev` with the repo's git user and no assistant attribution, push, merge to `main` as "Merge branch 'dev'", and push `main`. Stop.
