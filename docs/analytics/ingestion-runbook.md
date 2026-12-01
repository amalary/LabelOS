# Analytics ingestion runbook

Phase 4, Week 1, Step 3 fixture baseline. For the subsequently implemented public
YouTube counter path, see the [YouTube runbook](youtube-ingestion-runbook.md) and
[current readiness report](youtube-ingestion-readiness.md). The fixture-specific
restrictions below continue to apply to fixtures. Generic YouTube writes remain
denied; the new checked worker path has a bounded retention exception.

This baseline is **local/test fixture ingestion**, not approval
to retain real provider data or enable production collection. Nothing in this
change deploys a worker, starts a recurring schedule, calls a provider, or resolves
credentials. The existing YouTube observation-retention denial remains intact.

## Architecture and contract

The metric contract and correction policy are documented in
[the Step 2 report](phase4-week1-step2.md). There was no `metric-contracts.md` in
the supplied checkout; `services/metric_contracts.py` is its executable contract.

- Existing `AnalyticsProvider`, `AnalyticsMetricDefinition`, and
  `AnalyticsObservation` are the only provider/metric/measurement stores.
- `analytics_connections` binds an immutable workspace, canonical provider,
  contracted metric, source identity, and local target. A connection has only
  `active`, `disabled`, or permanently `revoked` state; it holds no credential.
- `analytics_ingestion_runs` stores immutable authorized intent and mutable
  execution progress. `analytics_ingestion_attempts` records bounded claim history.
  `analytics_ingestion_records` records page/position, outcome, safe rejection
  category, and the actual committed observation ID where applicable.
- Composite foreign keys enforce connection/metric/provider/workspace and
  receipt/run/observation workspace consistency. PostgreSQL guards prevent
  rewriting connection identity or run intent and reactivating revoked sources.
- Existing observation ingestion/correction functions own validation and sample
  uniqueness. Their caller-owned transactions include the existing realtime outbox.
  Existing `analytics.*` event handling invalidates only that workspace's caches.

The worker follows the private Publishing process convention and reuses its
database wall-clock primitive, claim/lease/fence pattern, and the existing
research adapter error normalization. It uses CollectionRun's queued/running/
succeeded/partially_completed/failed/cancelled vocabulary. It does not create
Publishing jobs, social connections, or fictitious approved dataset documentation.
Existing governance CollectionRuns require an immutable reviewed dataset version
and have different retry/provenance semantics; they are not leaseable analytics
jobs. These new execution tables are a narrow sidecar to canonical observations.

`ingestion/adapters.py` defines the provider-neutral `IngestionAdapter` protocol:

| Contract                            | Required meaning                                                                                                                                                                   |
| ----------------------------------- | ---------------------------------------------------------------------------------------------------------------------------------------------------------------------------------- |
| `CollectionIntent`                  | Workspace/provider/metric identity, stable source binding, aware sampling instant, bounded attempt, and private checkpoint                                                         |
| `fetch_page(intent)`                | One async, cancellation-cooperative, bounded read; no internal retries or persistence                                                                                              |
| `IngestionPage`                     | Matching provider/source identity, at most 100 normalized records or explicit rejections, and a next checkpoint or `None` for exhaustion                                           |
| `Measurement`                       | Stable source-record ID, aware measurement time, typed numeric/text/boolean value, missing-value status, unit, period and dimensions; metric contract validates legal combinations |
| `RejectedMeasurement`               | Safe category only; the worker supplies its page and position                                                                                                                      |
| `AdapterFailure` / `FailureDetails` | Existing allowlisted research error code and optional retry delay; no raw exception, URL, token, headers or response body                                                          |

Strict frozen research `Contract` validation is reused, including validation of
returned instances. Adapters cannot supply a local target or override authority.
The fixture registry accepts **only** `fixture-analytics-v1`; unknown keys fail closed.
The separately gated YouTube worker constructs `youtube-public-v1` after its
workspace, governance and credential-reference checks.
The research `NormalizedObservation` requires a known scalar, so the ingestion
page contract extends the pattern to represent unknown/unavailable values and
individual malformed records without weakening the research interfaces.

The fixture source has provider type `fixture`, visible synthetic names, a
`fixture:<connection UUID>` source identity, and `synthetic: true` observation
metadata and API responses. The fixture metric is a snapshot count with explicit
`fixture_record` dimensional grain. Fixture counters cannot be mistaken for
YouTube, Spotify or another canonical provider key. A connection is deterministically
reused for a workspace/target; recreating it does not reactivate a revoked source.

Scenarios are deterministic from intent/checkpoint/attempt: `success`, `empty`,
`pagination`, `replay`, `mixed`, `malformed`, `missing`, `transient`,
`always_transient`, `permanent`, `corrected`, and `partial_failure`.
The last scenario commits one page before a permanent provider failure.
`missing` records an unknown value, never a manufactured zero.

## Lifecycle, ownership, and transactions

1. A human trigger requires persisted `analytics.create` and department/workspace
   authority. Status and diagnostics require `analytics.view`. State changes and
   cancellation require `analytics.create`. Existing WorkOS authentication applies.
2. The trigger validates a workspace-owned active connection and target. The caller
   supplies one timezone-aware `sampled_at`, chosen before the first attempt.
   It is normalized to UTC and persisted with the request. Retries never substitute
   collection time. A later real sample needs a new instant and request key.
3. `(workspace, request_key)` is unique. An identical request returns the existing
   run (HTTP 200); a new run returns 202; changed intent under that key returns 409.
   Retrying a request does not reset attempts or resurrect a terminal run.
4. A trusted local process claims a due run with `FOR UPDATE SKIP LOCKED`, increments
   its fence, and commits ownership **before** fetching. Scope comes from process
   configuration, not an HTTP request. No HTTP claim/execute route exists.
5. The worker checks persisted requester authority, fixture enablement, connection
   state, canonical provider binding, and target ownership before fetch and again
   inside each write transaction. A connection lock serializes disabling/revoking
   it with page commits. Membership locking also serializes ordinary membership
   revocation. The shared authorization service resolves current roles/departments.
6. One provider page is fetched outside database transactions, under a timeout of
   the smaller of 10 seconds and half the lease. The lease is renewed before each
   fetch, only if ownership is still valid after authorization/connection lock waits.
7. One page transaction locks the run, verifies owner/fence/expiry/checkpoint, locks
   its connection, writes observations and record receipts, increments counts, and
   advances the checkpoint. Outbox events share that transaction. It flushes and
   checks database wall time again after writes/lock waits, before committing.
   Expired or superseded workers cannot commit a page or renew their old claim.
8. The final page durably records `exhausted=true`. A separate fenced transaction
   records completion. A crash or lost acknowledgement between these transactions
   is recovered by reading the exhausted checkpoint, without refetching the page.
   This finalization remains possible after all three fetch attempts are consumed.

Bounds: 100 records/page, 10 pages/run, 3 execution attempts, a one-hour retry/fetch
budget, and a configured 1–100 runs/sweep (default 25). Leases default to 60 seconds
(configuration range 5–300). There is no perpetual worker loop. Hard process exit
leaves the claim for lease-expiry recovery. Each recovery consumes an execution
attempt unless only finalization remains after attempt three.

Known retryable errors are `provider_unavailable`, `rate_limited`, and `timeout`.
Delay is `max(5 * 2^(attempt-1) + stable run jitter of 0–2 seconds, Retry-After)`.
It is persisted as `next_attempt_at`; workers cannot claim early after restart.
A provider delay exceeding the remaining one-hour budget stops the run. Auth,
policy, invalid request, malformed page, identity mismatch and permanent provider
failures stop immediately. Unexpected adapter exceptions become safe
`internal_error` failures. An uncertain database commit leaves the lease intact;
the next owner reads durable progress instead of assuming rollback.

## Record policy, corrections, and partial outcomes

Malformed records are isolated with per-record savepoints. Their safe category and
page/position are persisted; their raw data is discarded. Valid records in that
same page commit together with the rejection receipts. A malformed page envelope,
source mismatch, cursor failure, outbox failure, infrastructure exception or lease
loss rolls back the **whole page**, including successes and its checkpoint.
Prior committed pages are preserved. A replay-only or empty page emits no success
event. A failed/rolled-back page emits none; previously committed pages retain
their legitimate events.

| Counter/outcome       | Policy                                                                                               |
| --------------------- | ---------------------------------------------------------------------------------------------------- |
| `inserted`            | A new canonical sample revision 1                                                                    |
| `updated`             | An explicitly authorized append-only correction, never an overwrite                                  |
| `skipped`             | Identical canonical measurement already exists, including page replay                                |
| `rejected`            | Safe per-record rejection, invalid metric data, or conflicting/stale correction                      |
| `succeeded`           | All pages exhausted, zero rejected records; includes empty collections                               |
| `partially_completed` | All pages exhausted, both accepted/reused and rejected records                                       |
| `failed`              | Permanent error, exhausted retry budget, or all records rejected; may retain committed earlier pages |
| `cancelled`           | Cancellation won the run lock before another commit; previously committed pages remain               |

Snapshot identity includes the persisted measurement instant, resolved source
binding, target, contracted metric and dimensions. Neither run ID nor attempt,
cursor, transport metadata or worker clock creates a new logical sample.

Changed provider values for the same identity are rejected as `correction_required`
by default. A trigger may explicitly supply positive `expected_revision` to approve
corrections under its authenticated user. The worker reuses the Step 2 correction
function, with that compare-and-swap revision, an attributable requester, a fixed
reason, and a deterministic run/sample delivery key. Old values remain immutable.
Identical corrected content is skipped even on replay. Competing or stale changed
content is rejected as `correction_conflict`. The existing observation history and
correction API remains available; no historical query surface was added here.

Cancellation immediately marks a nonterminal run cancelled under its row lock and
clears ownership. An in-flight fetch cannot subsequently commit. Terminal runs are
unchanged by cancellation. Cancelled/failed runs are not automatically resumed.

## Local commands

Run the disposable acceptance suite from the repository root. This creates and
verifies a fresh PostgreSQL cluster, runs real migrations, blocks non-disposable
SQLAlchemy connections, then stops and removes only its own cluster:

```powershell
& .\apps\api\.venv\Scripts\python.exe -B apps/api/scripts/invitation_postgres_tests.py 'C:/Program Files/PostgreSQL/17/bin' tests/test_analytics_ingestion.py
```

Windows sandbox `initdb` may need an approved sandbox escalation. SQLite test
results do not substitute for the claim, uniqueness, fence and concurrency checks.

For a manual local exercise, use an explicitly selected loopback PostgreSQL
database with current Alembic revision `202611060400` and an existing authenticated local
workspace. Follow the existing migration approval process; the fixture flag does
not bypass existing migration/quota safeguards. No existing/shared database was
migrated by this implementation. Do not use `metadata.create_all` as a substitute
for the migration guards.

Set these variables in **both** the API process and the private worker shell:

```powershell
$env:APP_ENV = 'local'
$env:ANALYTICS_FIXTURES_ENABLED = 'true'
# Set DATABASE_URL to the explicitly selected local postgresql+asyncpg URL.
$env:DATABASE_ECHO = 'false'
```

Use the existing authenticated API session/token; no new provider credential is
needed. Supply `$workspaceId` and `$headers` from that local session:

```powershell
$base = "http://localhost:4000/api/v1/workspaces/$workspaceId/analytics/ingestion"
$connection = Invoke-RestMethod -Method Post -Uri "$base/fixture-connections" -Headers $headers -ContentType 'application/json' -Body (@{ target_type='workspace'; target_id=$workspaceId } | ConvertTo-Json)
$request = @{ connection_id=$connection.id; request_key='fixture-demo-001'; sampled_at='2026-11-06T12:00:00Z'; scenario='pagination' }
$run = Invoke-RestMethod -Method Post -Uri "$base/runs" -Headers $headers -ContentType 'application/json' -Body ($request | ConvertTo-Json)

$env:ANALYTICS_EXECUTION_ENABLED = 'true'
$env:ANALYTICS_WORKER_WORKSPACE_ID = $workspaceId
& .\apps\api\.venv\Scripts\python.exe -m labelos_api.analytics_worker --execute

Invoke-RestMethod -Uri "$base/runs/$($run.id)" -Headers $headers
Invoke-RestMethod -Uri "$base/runs/$($run.id)/diagnostics" -Headers $headers
```

Unset execution/fixture flags when finished. Both default to false. The fixture
worker rejects production-like environments, non-loopback DB hosts, DB query
overrides, SQL echo, missing workspace scope and Cloud Run environments. It does
not use Scheduling's worker identity or accept WorkOS tokens as worker authority.
OS/process and database access are the local worker's trust boundary. Deploying an
HTTP/OIDC worker is future work, not an enabled alternative.

## Inspection and recovery

Status returns progress, counters, timestamps, attempts, and a safe error category.
Diagnostics returns at most 3 attempt entries and 1,000 page/position rejections.
Neither exposes checkpoints, worker ownership, request hashes, raw records,
credentials or stack traces. Structured worker logs contain `run_id`,
`workspace_id`, `outcome`, and `failure_category`; commit uncertainty is identified
without logging the exception. CLI exits nonzero for failed, interrupted, lost-claim
or partially completed outcomes; queued retries remain scheduled.

- For a queued transient failure, wait until `next_attempt_at`, then invoke the
  same one-shot worker. Do not edit the checkpoint or reset attempts.
- For an interrupted running process, invoke again after the lease expires.
  The new fence resumes from the last committed checkpoint, or only finalizes
  if exhaustion was already durable.
- For a failed or cancelled run, inspect diagnostics and resolve the cause.
  Create a **new request key** with the original connection and sampling instant
  to replay/recover the same samples. Reusing the original request key only reads
  its original terminal outcome. Changed measurements still require explicit
  correction approval. Keep the old run as audit evidence.
- Disable/reactivate a connection with authenticated `PATCH /connections/{id}`
  and `{"state":"disabled"}` / `{"state":"active"}`. `revoked` is irreversible.
  Re-registration does not reactivate it. Never use direct SQL to rewrite intent.
- Cancel with authenticated `POST /runs/{id}/cancel`. Previously committed pages
  remain visible; cancellation is not deletion or compensation.

Migration rollback strategy is to disable execution and leave history intact.
Destructive downgrade is deliberately refused.

## Week 2 prerequisites recorded at Step 3

The following is the original gap inventory. The subsequent public-counter
implementation addresses adapter composition, scoped references, mapping,
governance/provenance, bounded deletion and the private job entrypoint. Public
named-channel reads need no opaque cursors or owner OAuth. Actual policy approval,
deployment operations and live validation remain open; see the
[current acceptance checklist](youtube-ingestion-readiness.md).

Fixture readiness does not establish any of the following:

1. Approved YouTube retention/licensing/use policy and a reviewed change to the
   existing display-only observation persistence prohibition.
2. Real workspace-owned OAuth/research connection binding, scoped credential-store
   access, permission/expiry rechecks, and explicit channel-to-local-target mapping.
3. An adapter wrapping existing fixed-origin YouTube research clients, quota ledger,
   safe errors and normalization; provider timestamps/period semantics must be
   reconciled with persisted sampling intent and unknown/absent field behavior.
4. Reviewed dataset documentation/version, formal governance provenance links,
   retention/deletion lifecycle, and atomic lineage + observation + checkpoint
   composition. Fixture receipts are committed output references, not approval
   of a production dataset or a replacement for governance lineage.
5. Secure storage/indirection for real opaque cursors, provider pagination-cycle
   checks, production quotas and Retry-After/reset policy. Fixture cursors are fixed,
   nonsensitive constants and must not be generalized to credential-bearing cursors.
6. A separately authorized workload deployment/IAM/OIDC boundary, production DB
   permissions, operational metrics/alerts, live integration tests and rollout
   review. This change's registry and worker intentionally refuse that execution.

No dashboard, financial importer, historical-query API, derived insight, ML model,
deployment, or recurring production ingestion is part of Step 3.
