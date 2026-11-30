# Session 11 — Meter every backend LLM and embedding call

**New Claude Code session.** Paste only this session. Prerequisite: session 10 (`28_SESSION_COST_LEDGER.md`) is merged to `main`, and `dev` is synced from `main`. Do not start session 12.

## Purpose
After session 10 there is a ledger (`UsageLedger.record`), but only four services call it. Most backend LLM calls still go unrecorded:

- lesson chat: `apps/api/app/services/session_chat.py`, which only sums tokens into an audit log line through `answer_usage.py`
- `session_judge.py` and `session_review.py`
- `apps/api/app/retrieval/subject_gate.py` and `apps/api/app/retrieval/session_lanes.py` (rerank)
- every embedding call: `apps/api/app/retrieval/indexer.py` and `apps/api/app/services/session_evidence.py`. The embedding adapters do not return token counts at all.

Two more leaks:

- `GuardedTextModel` (`apps/api/app/core/policies/ai_guardrails.py`) regenerates a blocked answer and drops the first attempt's tokens.
- `with_bounded_retry` (`apps/api/app/ai/retry.py`) can re-ask a model after a malformed response. That first response was billed but is not counted.

After this session, every text and embedding call made through `build_text_model` or `build_embedding_model` writes exactly one ledger row per provider attempt that reached the provider, with no change to the call sites' logic.

## Locked contract
- Metering happens in one place: wrappers built by the factory in `apps/api/app/ai/factory.py`, not in each service.
- Order: `GuardedTextModel(MeteredTextModel(adapter))`. The metered layer sits under the guard, so each regeneration is its own row.
- Who is paying travels in a `contextvars` call context (workspace id, user id, operation, request id, trace id), set once per request or Celery task. Adapters stay provider-neutral and never see workspace ids.
- A real-provider call with no call context fails closed with `UNMETERED_LLM_CALL`, before any network request. Offline eval and the guardrails harness opt out explicitly with `metering_disabled("offline_eval")`, which only works when the provider is `fake`.
- Ledger rows are written on their **own short DB session and committed immediately**, so a later rollback of the request (for example a blocked answer) does not erase a billed call.
- No text in the ledger. Counts, ids, and status only.

## Current state you must preserve
- Every service's behaviour, prompts, and outputs. Lesson chat answers, the judge, the reviewer, the subject gate, rerank, summaries, and tutor all work exactly as before.
- `provider_run_id` links on chat, summary, and tutor rows still point at a real ledger row.
- The `answer_usage` audit log line keeps its fields.
- Tests that inject fake text or embedding models directly (not through the factory) keep passing. They are not metered, and that is fine for injected fakes.
- No double counting. Remove the session 10 `UsageLedger.record` calls in the four services once the wrapper records the same call.

## Read first
`AGENTS.md`, `apps/api/app/ai/factory.py`, `apps/api/app/ai/contracts.py`, `apps/api/app/ai/retry.py`, all adapters in `apps/api/app/ai/text/` and `apps/api/app/ai/embeddings/`, `apps/api/app/core/policies/ai_guardrails.py`, `apps/api/app/core/observability/tracing.py` (existing context vars), `apps/api/app/services/usage_ledger.py`, every caller of `build_text_model` and `build_embedding_model`, `apps/api/app/api/deps.py`, `apps/api/app/workers/tasks.py`, `apps/api/app/eval/`, and `apps/api/app/guardrails_harness/runner.py`.

## Implement only this
1. **Usage on every attempt.**
   - Add `attempts: int = 1`, `cached_tokens: int | None`, and `thinking_tokens: int | None` to `ModelUsage`.
   - Each text adapter fills cached and thinking counts where its SDK reports them: Gemini `cached_content_token_count` and `thoughts_token_count`; OpenAI `input_tokens_details.cached_tokens` and `output_tokens_details.reasoning_tokens`; DeepSeek `prompt_cache_hit_tokens`.
   - When `with_bounded_retry` re-asks after a malformed response, add the earlier attempt's tokens into the returned usage and count it in `attempts`. A request that failed with no response (timeout, 429, 5xx) counts as an attempt with no tokens.
2. **Embedding usage.**
   - Add `EmbeddingUsage` (provider, model, input_tokens, tokens_estimated) and `EmbeddingResult(vectors, usage)` to `contracts.py`.
   - Add `embed_documents_with_usage` to the protocol and every adapter. `embed_documents` and `embed_query` become thin wrappers, so existing callers do not change.
   - OpenAI reads `response.usage.prompt_tokens`. Gemini estimates with `ceil(chars / 4)` and sets `tokens_estimated=True`. Fake counts words.
3. **Call context.** Add `apps/api/app/core/observability/llm_context.py` with:
   - `llm_call_context(workspace_id, user_id, operation, request_id=None, trace_id=None)`, an async context manager
   - `current_llm_context()`
   - `metering_disabled(reason)`

   Nested contexts may override only `operation` (for example `lesson_chat.judge` inside `lesson_chat`). Set the outer context:
   - in each API route that runs an LLM or embedding call: `chat`, `lesson_chat`, `tutor`, `videos`, `playlists`, and any other you find
   - in each Celery task, from the job's workspace

   Read `request_id` and `trace_id` from the existing tracing context.
4. **Metered wrappers.** Add `apps/api/app/ai/metering.py` with `MeteredTextModel` and `MeteredEmbeddingModel`. Each call:
   - reads the context, failing closed as described above
   - times the call
   - records one ledger row per call, with `attempt` set to the usage's `attempts`, `status` `succeeded` or `failed`, and the tokens. A failed call records a row with no tokens and the error code in `metadata_json`.
   - for text, puts the new row's id on the result (add `ledger_id: uuid.UUID | None` to `ModelUsage`)
   - re-raises the original error after recording

   Use `operation` from the context, falling back to `request.purpose`. Embedding calls use `embed.index` or `embed.query`. Wire both wrappers in `factory.py`.
5. **Make `GuardedTextModel` metering-safe.** Every regeneration goes through the inner metered model, so each attempt is already recorded. Only add an `ai_output_regen_loop` attempt count to the log line it already writes.
6. **Switch the four services to the wrapper's row.** `grounded_qa.py`, `summarization.py`, `playlist_synthesis.py`, and `tutor.py` stop calling `UsageLedger.record` themselves and use `result.usage.ledger_id` as `provider_run_id`. Service-specific metadata they wrote before (hit counts, dropped citation ids, scope kind) moves to `UsageLedger.annotate(ledger_id, metadata)`, which merges keys and never adds text.
7. **Name the lesson-chat sub-operations.** Wrap these in nested contexts:
   - the lesson-chat answer: `lesson_chat.answer`
   - the follow-up call: `lesson_chat.followup`
   - the judge: `lesson_chat.judge`
   - the reviewer: `lesson_chat.review`
   - the subject gate: `lesson_chat.subject_gate`
   - rerank: `lesson_chat.rerank`
   - query embedding: `lesson_chat.embed_query`
   - evidence indexing: `lesson_chat.embed_index`

   Put the thread id and video id in the context so they land in `metadata_json`.

## Out of scope
Blocking calls before they run (session 12); web routes (session 13); dashboard changes (session 14); changing prompts, models, or retry counts; OpenTelemetry export.

## Acceptance
- One lesson-chat question with web search on (fake providers) writes a ledger row for every model and embedding call it makes, each with the right `lesson_chat.*` operation, the same `request_id`, and the asker's `user_id`. The workspace's `tokens_used` equals the sum of those rows.
- A guardrail regeneration writes two text rows for that answer.
- A malformed-then-valid response writes one row with `attempt=2` and both attempts' tokens.
- A provider timeout writes a `failed` row with no tokens, and the original error still reaches the caller.
- A real-provider model (mocked SDK) called without a context raises `UNMETERED_LLM_CALL`, and the mocked SDK is never called.
- When the request transaction rolls back after the call, the ledger row is still there.
- Summaries, playlist synthesis, tutor, and grounded QA each write exactly one row per model call. No double counting.
- `make eval` and `make guardrails-harness` still pass using `metering_disabled`.

## Tests
Add `apps/api/tests/test_metering.py`. Extend `test_text_adapters_mocked.py` and `test_embedding_adapters_mocked.py` for the new usage fields, and `test_session_chat.py` for the per-operation rows. Add one test that scans `app/` for calls to `generate_structured`, `embed_documents`, or `embed_query` on objects not built by the factory outside tests, eval, and the harness, and fails with the file name. Run `make lint`, `make typecheck`, `make test`, `make eval`, and `make guardrails-harness`.

## Done means
Reply with:
- what you implemented
- the files changed
- the test results with counts
- a table of every operation name and the file that sets it
- one manual check: run `make dev` with fake providers, ask a lesson question, then query `provider_runs` for that `request_id`
- risks
- a suggested commit message

Then follow the `AGENTS.md` git flow: commit on `dev` with the repo's git user and no assistant attribution, push, merge to `main` as "Merge branch 'dev'", and push `main`. Stop.
