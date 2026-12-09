# 0087 — The nightly reads go through the Message Batches API

- **Status:** accepted
- **Date:** 2026-12-09
- **Roadmap item:** none; owner decision of 2026-12-09 to make running costs about 10 times cheaper
- **Amends:** nothing in the models, prompts, checks or publish gate. `ModelClient` gains a batch path beside the direct one

## Context

The nightly job reads each new release twice (the extractor, then the verifier's second reading) and nobody waits for the answer. The Message Batches API bills every token kind, cache reads and writes included, at half the normal price and answers most batches in minutes (at most 24 hours). Prompt caching (`cache_control` on the system block) is already in place.

## Decision

1. **A batch per stage, inside one run.** The release readings and the second readings each send one batch for the documents they are about to read, poll it (every 20 seconds) for at most the stage's remaining time less 3 minutes, and no more than 15 minutes, then store the answers and carry on. Filings and the indication reader still call the model directly (a later change can move them).
2. **Timeout cancels.** A batch that has not ended in time is cancelled. Requests already finished stay billed, so they are collected and stored; the rest are not billed and are left alone. The next run finds those documents still unread and sends them again. If a cancelled batch cannot be collected at all, an alert is logged and the documents wait. Any error while waiting cancels the batch too.
3. **All calls still go through `ModelClient`.** `ModelClient.prefetch` sends the batch and keeps each validated answer under (role, prompt, document hash). The existing per-document code is unchanged: `run` hands out the kept answer, or raises the reason it has none. It never makes a full-price call for a document that was in a batch, and never switches model. The model input is built by one function, so the two cannot drift.
4. **The cap is checked before sending.** Each request's worst case (the same estimate as a direct call, times 0.5) is added up against the role's remaining cap for the New York day; only requests that fit are sent. The rest stop the stage with the usual spend-cap message and alert. The cost of each answer is recorded when results arrive, at the batch price. A refusal or a cut-off answer is billed and recorded as before; an errored, expired or cancelled request is not billed and records nothing, so the next run's retry creates no duplicate and no double charge.
5. **Booked until settled.** Before sending, the batch's worst case (each request's, times 0.5) is recorded in the spend ledger as one call. When the results arrive it is replaced by the real costs (errored and expired requests count nothing). If they never arrive (a cancel that does not settle, a failed status check or download, a killed job) the booking stays, so the next run that day sees it against the cap. Submitting is sent once and never retried (the SDK sends no idempotency key, so a retry after a lost reply could create a second billed batch). Only a clear rejection (a 4xx other than 408) releases the booking; a connection error, timeout, 408 or 5xx keeps it, logs `batch_submit_uncertain`, and leaves the documents for the next run.
6. **A batch failure ends the stage, not the job.** A failed status check, download or unreadable result is a `ModelCallError`; the stage leaves its documents for the next run. Documents waiting on a batch are counted as `documents_waiting_for_batch`, not as failed reads. The filings pass keeps its own time limit.
7. **Choosing stops at the first request that does not fit** the cap, in document order, as the stage's loop stops there; nothing later is paid for and thrown away.
8. **Prices.** Every token kind is multiplied by 0.5 (`BATCH_PRICE_FACTOR`). The 5-minute cache write price in `config/models.toml` stays, so the 1-hour cache is not used. Batches are processed in any order, so a cache hit is best effort: the fixed instructions come first and are identical in every request, and they are about 700 tokens, over the 512-token minimum of the Sonnet 5.5 model. The documents are the larger part of each request and are not cached.
9. **A setting that defaults on.** `catalyst extract-catalysts --batch/--no-batch`, default on: the workflow needs no change. Evaluations, the other commands and the tests' direct path stay synchronous. Tests show the same stored claims and checks from the same scripted answers on both paths, and exactly half the cost.

## Alternatives

- Remember batch IDs in the database and collect an abandoned batch in the next run. More saved work after a killed job, but a new table and a second way to be paid twice. Rejected for now: the 45-minute step limit is far above the wait, and any error while waiting cancels the batch.
- Wait up to 24 hours across runs. Rejected: the owner wants no moving parts; the next night's run does the same job.
- 1-hour cache lifetime. Rejected: dearer writes (2 times) and not in the price config.

## Consequences

- The two reading stages cost half. If batches usually take longer than the wait, little is read each night and the cost is zero for the unread; the log lines `batch_collected` (answered, pending, timed out) show it.
- A job killed while waiting can leave a batch that is paid for and never collected, and the next run reads those documents again. The wait ends well inside the step's time limit to make this rare.
- Documents that get no answer this run show as failed reads in the job's summary, as a model error does today.
