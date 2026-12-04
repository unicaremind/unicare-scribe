# Initial extraction worker

## Delivered scope

The first recording's persisted final can now be claimed, extracted, mechanically validated and published as revision 2. Facts remain pending doctor review; worker completion never authorizes device input. Empty candidate acceptance preserves an editable empty snapshot with blocking QC.

`InitialWorker.run_once()` is a synchronous bounded-work entry point. The eventual Core server can run it on a bounded background thread, preserving the frozen ASR gateway + Core process layout. `scripts/run_worker.py` is the current standalone development/deployment runner; this increment does not introduce a required third service, Redis, Celery or a message bus. HTTP routes/authentication and Core server lifecycle integration remain separate work.

## Entry points

- `adapters/extraction/compatible.py`: configurable OpenAI-compatible `/chat/completions` transport. It returns only a schema-validated CandidateBatch; domain acceptance still validates exact source spans and allocates trusted fact identities.
- `adapters/persistence/jobs.py`: trusted internal claim/failure operations. Not a public API and never accepts a user-provided actor identity.
- `application/worker.py`: claim -> extract outside SQL transaction -> process_initial -> fenced publication.
- `PostgresRepository.job_status`: owner/workspace scoped metadata (job ID, state, attempts, fixed error code); no source content or lease token.
- `scripts/run_worker.py`: explicit database/model/template configuration, one-shot or polling loop. Logs only worker status; no idle log every second.

Paths above are relative to `services/core/unicare_scribe`, except `scripts/`.

## Task lifecycle

| State | Meaning | Next step |
|---|---|---|
| pending | Awaiting first attempt or retry availability | Claim with draft/job locking |
| running | Held by a random lease token | Publish while lease is valid, or await expiry |
| completed | Snapshot and QC atomically committed | Explicit doctor review |
| failed | Nonretryable error or attempt budget exhausted | Diagnose, explicitly cancel/re-record; no silent confirmation bypass |
| cancelled | Doctor cancelled unconsumed input | Late worker result cannot publish |

Defaults: 120-second lease, at most 3 claimed attempts, retries delayed by `2 ** attempts` seconds. Retry only transient provider timeout/network/408/429/5xx failures. Malformed or incomplete model output, unavailable template and unexpected processing errors do not automatically trigger another billed request. Expired running leases can be reclaimed with a new token; crashed claims count toward the attempt budget.

Claim locks drafts first with `SKIP LOCKED`, then jobs, following the cancellation/deletion lock order. Inference holds no SQL transaction. Publication rechecks membership, TTL, active input, revision, confirmation state, final source identity and the current lease. Job completion and snapshot/QC are committed together. Failure updates require the same still-valid lease. Deletion removes jobs and publication then fails closed.

Only initial jobs based on revision 1 are implemented. Supplement/incremental jobs are marked failed with `unsupported_job_revision`, not silently ignored. Their source remains persisted until cancellation/expiry cleanup. A failed job continues to block confirmation. No automatic candidate repair, provider failover or semantic rewrite is performed.

The model/endpoint/prompt/schema/output-limit configuration is fingerprinted on first claim and retained for retries. A worker using a different fingerprint fails the job instead of switching providers silently. Credential rotation does not change this fingerprint. `release_bundle_id` records `extractor@<fingerprint>` on the result. An external model alias can still change behavior behind a fixed model name: use pinned provider versions for reproducible evaluations.

This guarantees fenced publication, not exactly-once billing. If an external request succeeds but the process crashes before commit, a later attempt may call the provider again. Cancellation prevents publication but does not guarantee cancellation/refund of an already-running external request.

## Transport boundaries

- `SCRIBE_MODEL_BASE_URL` is an explicit base URL such as `http://127.0.0.1:8000/v1`; `/chat/completions` is appended.
- HTTPS required outside literal loopback hostnames; embedded URL credentials, query and fragment are rejected. Redirect following and implicit environment proxy use are disabled.
- No inference occurs until final is persisted. Normal success makes one nonstreaming model request, requesting at most 4096 output tokens.
- Source DTO is limited to 64 KiB serialized UTF-8; response to 1 MiB. JSON must exactly match CandidateBatch, have the expected revision, and come from a `finish_reason=stop` response with no refusal/tool call. Truncation is rejected.
- Connection timeout is at most 5 seconds, individual I/O waits at most 10 seconds, and a 45-second elapsed-time budget is checked during response consumption. A blocking I/O wait may extend past the elapsed budget before the next check; it is not a hard process-kill deadline. Publication is independently protected by lease expiration.
- Error bodies are not copied into exceptions/logs. No automatic JSON repair. The transport currently accepts string message content only; array content, non-chat protocols and native Anthropic transport are not implemented.
- The prompt treats transcript as untrusted data. This instruction is not a security proof: schema/evidence checks and doctor review remain necessary.

## Running

Use dependencies installed in `unicare_env` (optional package extra: `worker`). Inject credentials through the deployment environment, not committed files:

```bash
# SCRIBE_DATABASE_URL, SCRIBE_MODEL_BASE_URL, SCRIBE_MODEL_NAME required.
# SCRIBE_MODEL_API_KEY supplied for providers that require authentication.
conda run -n unicare_env python scripts/run_worker.py --schema scribe --once
conda run -n unicare_env python scripts/run_worker.py --schema scribe
```

The default policy is `templates/base/outpatient_note.western_medicine`. `--template` and `--overlay` select a different server-side policy; only matching template hashes can be processed by this runner. For now configure all instances consistently. Missing template/configuration errors must be resolved by the operator.

Stopping a process during inference leaves an unfinished claim recoverable after lease expiry. Run the polling process under the existing process supervisor if using the standalone runner. There is no automatic service installation in this change.

## Schema and migration

Schema is version **3**. Jobs add attempts, lease token/deadline, retry availability, extractor fingerprint and fixed failure code, with a scheduling index.

Fresh dedicated schemas use the existing explicit `initialize` function. Worker startup checks the version and does not create tables. For an existing version 2 database, stop writers/workers, back up according to deployment procedure and explicitly run:

```bash
conda run -n unicare_env python scripts/run_worker.py --schema scribe --migrate-from-v2
```

The v2 -> v3 migration is transactional, preserves pending jobs/finals and is idempotent on version 3. It rejects running v2 jobs until they are resolved. Version 1 still requires a separate explicit visit_type backfill plan; no guess is made. No business database has been migrated by this development work.

## Verification boundaries

Unit tests use injected responses and httpx MockTransport; they make no external network/model calls. PostgreSQL integration tests use per-test disposable schemas and synthetic candidate extraction, checking concurrency, bounded retry, lease reclaim, cancellation/deletion, membership revocation, revision fencing, metadata authorization and v2 migration preservation.

These tests validate mechanics. Actual model JSON/evidence-offset quality, clinical accuracy, ASR/browser capture, UI usability, device output and production supervision are not verified by this increment.

Final local verification: `unicare_env` completed **130 unit tests** plus the contract/generated-schema gates, and **34 real PostgreSQL integration tests** against the isolated Unix-socket test instance. Model transport success/error/timeout tests used MockTransport; the integration extractor was synthetic. `run_worker.py --help`, changed-document links and `git diff --check` also passed.
