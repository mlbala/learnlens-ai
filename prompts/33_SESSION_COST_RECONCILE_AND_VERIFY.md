# Session 15 — Check estimates against real bills, and verify live

**New Claude Code session.** Paste only this session. Prerequisite: session 14 (`32_SESSION_USAGE_DASHBOARD_TRACES.md`) is merged to `main`, and `dev` is synced from `main`. This is the last cost-tracking session.

## Purpose
The ledger estimates cost from list prices. Real bills can differ, for example from free tiers, discounts, price changes, or calls the ledger missed. Nothing compares the two, and the full chain has not been run against real providers.

After this session:
- an offline command compares the ledger against billing exports the operator downloads, and reports the drift
- a guarded live check confirms every paid path writes ledger rows

## Locked contract
- Reconciliation reads **billing export files**: the OpenAI usage/costs CSV export, the Google Cloud Billing CSV export filtered to the Gemini API, the DeepSeek usage export, and the Tavily usage CSV. The reconcile code never calls a billing API and needs no billing credentials. You fetch the files yourself in step 5. The operator will not download them.
- Reconciliation compares totals by day, provider, and model across all workspaces. It is an operator tool, not a user feature. It reads the ledger with the existing `DATABASE_URL`.
- The live check spends real money, so it refuses unless `ALLOW_PAID_SMOKE=1`, like `make provider-smoke`. It runs one small call per paid path and prints the cost.
- Neither tool prints prompt, answer, or transcript text, or API keys.

## Current state you must preserve
- All metering, budgets, web usage, dashboard, and traces from sessions 10–14.
- `make provider-smoke` keeps its current behaviour.

## Read first
`AGENTS.md`, `Makefile`, `apps/api/app/services/usage_ledger.py`, `apps/api/app/core/observability/model_prices.json`, `apps/api/app/core/observability/cost.py`, the `provider-smoke` target in `Makefile` (a guard and an echo only; there is no script yet), and `docs/08_DEVOPS_OBSERVABILITY_COST.md`.

## Implement only this
1. **Reconcile command.** Add the package `apps/api/app/ops/` (it does not exist yet) with `reconcile_costs.py`, and the target `make reconcile-costs FILES="..." PERIOD=YYYY-MM`. It:
   - detects each export by its header row; for any format it cannot recognise, it fails with the columns it expected
   - normalises every row to day, provider, model, and cost in USD, plus tokens where the export has them
   - sums the ledger for the same keys
   - prints a table with ledger cost, billed cost, the difference, and the difference in percent
   - flags rows over 10% and USD 0.50 off, and billed models missing from the price file
   - writes the same data to `artifacts/reconcile/<period>.json` (gitignored)

   Use small fixture export files under `apps/api/tests/fixtures/billing/`, marked as fixtures and not real bills.
2. **Price file check.** Add `make check-prices`. It fails if any price entry's `verified_on` is older than 90 days, or if any model in the chat or embed allowlists or the web lesson chain is missing from the price file. Add it to CI as a warning, not a failure.
3. **Live verification.** Add `make cost-smoke`, which refuses without `ALLOW_PAID_SMOKE=1`. Against a dev workspace on a Neon dev branch, it runs:
   - one summary
   - one lesson-chat question with web search on
   - one embedding index of a two-chunk fixture transcript
   - one web lesson build of `VIDEO_URL`. If it is not set, pick the shortest video already imported in the dev workspace. If there is none, ask the operator for one.
   - one `gemini-ask`

   It then prints the ledger rows by `request_id`, the operation names, the tokens, and the cost. It fails if any expected operation has no row.
5. **Fetch the real exports yourself.** After steps 1–4 pass their tests, get last month's usage export from each provider whose key is set in `.env`:
   - If a browser tool is available (Claude in Chrome, or the desktop app's built-in browser), load its skill first. Then open each provider's usage or billing page in the operator's signed-in browser and download the usage export for the period into `artifacts/billing/<period>/`, which is gitignored:
     - OpenAI: platform usage
     - Google: Cloud Billing reports, filtered to the Generative Language API
     - DeepSeek: platform usage
     - Tavily: dashboard usage
   - Ask once, before starting, for permission to open these billing pages.
   - Only view and download. Never change billing settings, payment methods, limits, or keys, and never buy anything.
   - If a page asks for sign-in, 2FA, or a CAPTCHA, stop and ask the operator to finish it, then continue.
   - If no browser tool is available, or a provider has no export the reconcile code can read, skip that provider and report it as "not reconciled" with the reason. Do not fail the session for it.

   Then run `make reconcile-costs` on the files you got.
6. **Runbook.** In `docs/08_DEVOPS_OBSERVABILITY_COST.md`, add a "Cost tracking" section covering:
   - where the ledger lives
   - how prices are updated (edit `model_prices.json`, bump `version`, run `make check-prices`)
   - how to download each billing export and run `make reconcile-costs`
   - how to read drift
   - what to do when a model shows as `unpriced`

## Out of scope
Calling vendor billing APIs; invoicing or charging users; changing caps; new UI.

## Acceptance
- With the fixture exports and matching fixture ledger rows, `make reconcile-costs` prints a zero-drift table. With one fixture row changed by 20%, that row is flagged.
- An unrecognised export file fails with a clear message listing the expected columns.
- `make check-prices` fails on a 91-day-old entry and on a missing allowlisted model.
- `make cost-smoke` without `ALLOW_PAID_SMOKE=1` exits non-zero and makes no network calls.
- Neither tool prints text content or keys (asserted on captured output in tests).

## Tests
Add `apps/api/tests/test_reconcile_costs.py` and `apps/api/tests/test_check_prices.py`. Run `make lint`, `make typecheck`, `make test`, and `npm run test --workspace=@learnlens/web`. Run `ALLOW_PAID_SMOKE=1 make cost-smoke` exactly once, only if the operator's command for this session authorizes it. Stop it if the printed running cost passes the cap the operator gave.

## Done means
Reply with:
- what you implemented
- the files changed
- the test results with counts
- the `make cost-smoke` output and its total cost
- the drift table from the real exports, plus any provider marked "not reconciled" and why
- risks
- a suggested commit message

Then follow the `AGENTS.md` git flow: commit on `dev` with the repo's git user and no assistant attribution, push, merge to `main` as "Merge branch 'dev'", and push `main`. Stop.
