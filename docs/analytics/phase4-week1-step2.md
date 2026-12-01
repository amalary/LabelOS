# Phase 4, Week 1, Step 2: Metric contracts and storage integrity

Implementation date: 2026-11-06 (America/Los_Angeles).
Starting audit: [Phase 4 Week 1 audit](phase4-week1-audit.md), source `7773075`.
HEAD was still that revision, with no tracked source differences. The existing
untracked audit was preserved and extended with an implementation addendum.

## Metric contracts

The existing `AnalyticsProvider`, `AnalyticsMetricDefinition`, and
`AnalyticsObservation` remain the canonical stores. There is no parallel metric
catalog, observation store, provider alias, worker, or derived-metric engine.

Catalog identity is `(organization_id, provider_id, key, contract_version)`.
Version **0** means **legacy/unknown semantics**; its `contract` is SQL NULL.
The migrations do not infer snapshot/interval/event semantics for old metrics.
Existing legacy aggregation behavior remains available when selecting a legacy
metric explicitly. Re-registering incompatible value type, unit, aggregation,
or contract under an existing identity conflicts. Equivalent concurrent
registration reuses the database-unique row. Display text and metadata are not
semantic version identifiers. Key-only selectors reject multiple versions;
consumers should select `metric_definition_id`.

Positive versions opt into a strict `MetricContract` with `schema_version=1`:

| Field                  | Meaning                                                                       |
| ---------------------- | ----------------------------------------------------------------------------- |
| `measurement_kind`     | `snapshot`, `interval`, or `event`                                            |
| `canonical_unit`       | Exact declared unit; no inferred conversions                                  |
| `precision`            | Decimal scale from 0 through 6; integer/nonnumeric metrics use 0              |
| `allowed_target_types` | Explicit subset of existing target types                                      |
| `aggregations`         | Allowed operations; numeric only for numeric values                           |
| `dimensions`           | Up to 8 typed scalar dimensions, each with 1–100 allowed values               |
| `dimensional_grain`    | Every declared dimension exactly once; observations supply exactly these keys |

Definitions are immutable at the semantic database boundary; a new semantic
version gets a new definition ID. Versioned identities cannot be deleted and
reused. Source-provider recreation also checks provider type and external
account identity. No automatic conversion of a legacy definition is provided.

Observations use the existing typed columns (`value_numeric`, `value_text`,
`value_boolean`, `value_json`). Exactly the appropriate column is present for a
known value. `value_status=unknown` or `unavailable` requires a positive metric
version and **all typed columns NULL**. Known numeric zero remains zero. Numeric
aggregates containing an unknown contracted value return NULL instead of a
partial subtotal. `count` means sample count, including unknown samples.
Decimal HTTP serialization retains six fractional digits.

Contract measurement timestamps must be timezone-aware and are normalized to
UTC. `observed_at` is the measurement instant, or interval start;
`period_end` is required only for intervals and is strictly later, representing
`[observed_at, period_end)`. Events require a stable `source_record_id` to
distinguish separate events at the same instant. `created_at` remains ingestion
time for each revision. Existing inclusive `observed_end` read filtering is
preserved; previous-period comparisons use exclusive upper boundaries.

Snapshot sums are forbidden at registration and query time. A new-contract
aggregation requires a single metric, an explicit target, one source/context
grain, and a declared legal operation. Dimensional aggregation is deliberately
unsupported and fails clearly; raw observation reads remain available.
Interval sums reject overlap, arithmetic queries reject boundaries cutting a
period, and daily sums reject intervals that would require allocating values
across days. No interpolation, derived rates, unit conversion, or rollup across
grains is implemented. Reporting refuses to silently truncate beyond 10,000
rows. PostgreSQL SQL date buckets use `timezone('UTC', observed_at)` explicitly.

## Logical identity, delivery, and corrections

Canonicalization version **1** uses SHA-256 of sorted compact JSON with an
explicit version envelope. Equivalent timestamp offsets normalize to UTC;
Decimal trailing zeros and dimension key ordering do not affect identity.

- `sample_key`: workspace, canonical provider ID, `source_binding`, metric
  definition/version, normalized target and contextual artist/campaign IDs,
  measurement instant/period, dimensions, and event ID when applicable.
- `content_hash`: logical identity plus typed measurement values, canonical
  unit, and value status.
- `idempotency_key`: delivery key, still unique within workspace/provider.
  Retries, credentials, cursors, ingestion time, and transport metadata are not
  inputs to contracted sample identity or measurement content.

`source_binding` is a required, stable, provider-local subject/account identifier
within the workspace/provider namespace. It is not a credential or a caller
authorization grant. This step does not invent a cross-provider artist mapping.
Step 3 must resolve this identifier from approved, workspace-owned source
configuration before invoking ingestion.

For a current-counter collection, the caller must choose one logical sampling
instant **before the first attempt**, persist it in durable collection intent,
and reuse it as `observed_at` for all retries. The ingestion operation never
substitutes the worker's current clock. A later actual collection uses a new
intent/instant. If a retry returns a different measurement for the same intent,
it conflicts and requires an attributable correction. The durable intent and
worker implementation belong to Step 3.

The original legacy delivery fingerprint algorithm remains available. A legacy
NULL fingerprint is never filled from the incoming request: the service
reconstructs stored target, values, unit, timestamp, source record ID, dimensions,
and metadata, then compares canonical content. Unprovable equivalence conflicts.
Legacy timezone ambiguity is not silently reinterpreted.

Equivalent keyed replay returns HTTP 200; a new row returns 201; changed keyed
content returns 409. Bulk errors retain the existing 400 item-error envelope.
Contract observations also deduplicate on logical sample identity without a
delivery key. To avoid accepting an unrecorded delivery alias, a request supplying
a different delivery key for an existing logical sample explicitly conflicts:
reuse the original key or omit it. There is no delivery-alias ledger.

Corrections append another row in `analytics_observations`; they never overwrite
the old measurement. The correction API requires the prior observation ID,
positive `expected_revision`, a reason, an authenticated actor, a delivery key,
and a full replacement preserving logical identity. The database locks the
predecessor; a stale competitor receives 409. Identical correction replay is
safe, including concurrent replay. The old revision becomes noncurrent and the
new revision records `supersedes_id`, `corrected_by_id`, and `correction_reason`.
A unique current-sample index and deferred constraint enforce exactly one
current revision at commit. Previous revisions and contracted metric identities
cannot be deleted through ordinary database writes.

All list/latest/series/comparison and higher-level aggregate readers use the
shared current-only observation filter. The authorized
`GET .../observations/{id}/history` endpoint explicitly returns all revisions.
`POST .../observations/{id}/corrections` retains 201/200/409 behavior. An old
delivery replay may return the historical row it originally created; it does
not make that row current again. Legacy observations cannot be corrected until
a separately reviewed migration establishes their semantics.

## Integrity and rollout

New migrations are `202611060100` and `202611060200`; historical migrations and
quota safeguards are unchanged. The governance full-chain test now uses a real
Alembic `EnvironmentContext`, version-table traversal, and the existing explicit
`youtube_quota_approved=true` opt-in on a verified disposable connection.

The first migration adds nullable contract/identity fields and deterministic
defaults: legacy version 0, revision 1, current=true, and known value status.
No metric meaning, timestamp, dimension, or measurement value is inferred.
The integrity migration inventories these categories before installing guards:

- Metric/provider workspace mismatch.
- Observation/metric/provider workspace mismatch.
- Contradictory target, child-parent, artist, or campaign ownership/shape.
- Missing, multiple, nonfinite, or incompatible typed values.

The failure report contains category counts only. Ambiguous rows stop the
transaction with `Analytics integrity review required`; there is no automatic
deletion, merge, relabeling, or value repair. Synthetic populated fixtures prove
both clean upgrades and refusal of ownership/target/value corruption, preserving
the old revision and rows on failure. No existing application/shared database
was inspected or migrated. Its inventory remains a rollout prerequisite.

Composite foreign keys bind metric/provider/workspace and
observation/metric/provider/workspace. PostgreSQL guards additionally validate
target ownership, child references, typed values, contract unit/precision,
periods, dimensions, correction predecessors, and measurement immutability.
Context references are locked while validating; referenced parent ownership
cannot move, and referenced campaign children cannot be deleted. Contextual
artist/campaign relationships remain legitimate when they belong to the same
workspace. Production deployment must use Alembic; `metadata.create_all` is not
a substitute for the PostgreSQL trigger migrations.

Rollout order: inventory and review ambiguous data on an approved target; apply
the additive schema; deploy the current-only readers and authorized writers
together; then register positive-version contracts deliberately. Do not run old
writers/readers alongside correction writes. Automatic downgrade is refused
because it would discard contracts/history or remove integrity guarantees.
No deployment or shared-database migration was performed for this implementation.

## Transactions and authorization

`ingest_observations_uncommitted(session, workspace_id, payloads, actor=...)`
checks persisted analytics capability/workspace authority, writes observations
and existing realtime outbox events, and returns created/reused outcomes. It
never commits. An operation savepoint rolls back its entire batch, including a
partially queued outbox event, while preserving the caller's preceding work.
Database uniqueness plus nested insertion recovery handles provider, metric,
and observation contention without leaving an aborted transaction.

HTTP observation/bulk/correction wrappers commit the full request. Existing
standalone service convenience wrappers retain their committing behavior;
transaction composition must use the explicitly uncommitted operation.
`actor=None` is denied throughout this analytics service path. Updated tests and
callers use actual persisted user authority. There is no system-actor flag,
future-worker route, invented human account, or worker authorization shortcut.
YouTube retention remains denied under the canonical provider key.

Analytics SSE events require persisted `analytics.view` and analytics department
access. Each poll containing analytics events rechecks authorization, including
replay. Restricted events advance the server cursor without exposing their
metadata. Membership revocation, reconnect, committed replay, and releasing the
connection before yielding remain intact.

## Verification record

All PostgreSQL executions used:

```powershell
& .\apps\api\.venv\Scripts\python.exe -B apps/api/scripts/invitation_postgres_tests.py 'C:/Program Files/PostgreSQL/17/bin' <test selection>
```

The runner creates a fresh local cluster, verifies database/user/data-directory
identity, blocks other SQLAlchemy database targets, and removes its cluster.
Sandbox `initdb` initially failed with Windows errors 87/3; the guarded runner
was then approved outside the sandbox. No saved database profile was loaded.

Executed milestones:

| Selection                                                                           | Result                                                                                                                                     |
| ----------------------------------------------------------------------------------- | ------------------------------------------------------------------------------------------------------------------------------------------ |
| Repaired governance audit + original analytics service/API baseline                 | 83 passed                                                                                                                                  |
| Initial contracted PostgreSQL suite + fresh migration fixture/full-chain governance | 20 passed                                                                                                                                  |
| Analytics API/service compatibility after initial changes                           | 71 passed                                                                                                                                  |
| Expanded acceptance iteration                                                       | 156 passed, 4 failed: two missing test actor arguments and two historical fixture dependency failures; fixed                               |
| Next acceptance iteration                                                           | 159 passed, 2 failed: historical fixture had a second roundtrip and a SQLAlchemy DDL object side effect; fixed without changing migrations |
| Corrected historical roundtrip + PostgreSQL rollback/corrections                    | 7 passed                                                                                                                                   |
| Database foundation/scheduling/publishing local compatibility                       | 148 passed, 6 PostgreSQL-only skips; rerun under disposable PostgreSQL in final selection                                                  |
| Realtime SQLite behavior + correction API statuses/Decimal                          | 12 passed                                                                                                                                  |
| Web analytics/realtime components                                                   | 70 passed in 4 files                                                                                                                       |
| Web analytics library (`src/lib/analytics.test.ts`)                                 | 9 passed                                                                                                                                   |
| Web TypeScript (`tsc --noEmit --incremental false`)                                 | Passed                                                                                                                                     |

The baseline audit's governance harness failure was pre-existing and is resolved.
Failures during implementation above were new test/harness integration issues,
not mislabeled as pre-existing.

Final broad acceptance command (repository root):

```powershell
& .\apps\api\.venv\Scripts\python.exe -B apps/api/scripts/invitation_postgres_tests.py 'C:/Program Files/PostgreSQL/17/bin' tests/test_metric_contracts.py tests/test_analytics_postgres.py tests/test_realtime.py tests/test_governance.py tests/test_governance_audit.py tests/test_analytics_api.py tests/test_analytics_service.py tests/test_youtube_reliability.py tests/test_database_foundation.py tests/test_scheduling_processor_migration.py tests/test_scheduling_persistence.py tests/test_publishing_persistence.py
```

Result: **379 passed, 1 failed, no skips, 218.29 seconds**. The remaining failure
was another pre-existing full-chain harness in
`test_publishing_persistence.py::test_migration_round_trip`: it called migration
modules directly, without an Alembic environment, and failed at the existing
quota opt-in. `git show 7773075:apps/api/tests/test_publishing_persistence.py`
confirmed that direct-upgrade loop was present at the audited revision. It now
uses the same proper environment helper as the governance test.

Final follow-up commands:

```powershell
& .\apps\api\.venv\Scripts\python.exe -B apps/api/scripts/invitation_postgres_tests.py 'C:/Program Files/PostgreSQL/17/bin' tests/test_publishing_persistence.py::test_migration_round_trip tests/test_metric_contracts.py tests/test_governance_audit.py::test_postgres_governance_behavior_on_full_migration_chain tests/test_analytics_api.py::test_contract_api_corrections_preserve_statuses_and_decimal_fields
& .\apps\api\.venv\Scripts\python.exe -B -m pytest apps/api/tests/test_analytics_api.py apps/api/tests/test_metric_contracts.py::test_canonicalization_and_contract_validation -q --tb=short --show-capture=no
```

Results: **25 passed, no skips, 63.95 seconds** on the disposable PostgreSQL
runner; **46 passed, no skips, 17.35 seconds** for the API/schema follow-up,
including strict rejection of booleans as numeric measurements and string
coercion to boolean measurements. The 380-case selection was not repeated in
full after its isolated harness repair; the failed test, full contract suite,
full-chain governance test, and affected API suite were rerun successfully.
There are no remaining observed failures in the final affected selections.

From `apps/web`, executed:

```powershell
node ../../node_modules/vitest/vitest.mjs run src/lib/analytics.test.tsx src/components/analytics/analytics-read-surface.test.tsx src/app/analytics/analytics-workspace.test.tsx src/app/workspace/analytics/analytics-configuration-panel.test.tsx src/lib/realtime/use-organization-realtime.test.tsx
node ../../node_modules/vitest/vitest.mjs run src/lib/analytics.test.ts
node ../../node_modules/typescript/bin/tsc --noEmit --incremental false
```

The first command matched four component files (**70 passed**); the library
filename is `.test.ts`, so it was run separately (**9 passed**). TypeScript
exited 0. API-wide `python -m ruff check . --output-format concise` passed from
`apps/api`. All **23 changed Python files** passed Black API formatting checks
and AST parsing. The Black CLI had a Windows process/shutdown timeout during
formatting; final formatting used `black.format_file_contents(..., fast=True)`
and explicit `ast.parse`, without claiming a full repository Black CLI run.
`git diff --check` passed. No full application build, full monorepo test suite,
live browser/provider integration, or production database verification was run.

Checkpoint outcomes:

| Checkpoint                       | Result | Evidence                                                                                                                             |
| -------------------------------- | ------ | ------------------------------------------------------------------------------------------------------------------------------------ |
| A: PostgreSQL verification       | PASS   | Verified disposable clusters; real Alembic environment; both full-chain harnesses pass                                               |
| B: Metric contracts              | PASS   | Type/unit/dimension/period tests, UTC buckets, unknown/zero distinction, explicit unsupported-query errors                           |
| C: Identity/replay/corrections   | PASS   | Concurrent deduplication, legacy-null comparison, stale/identical correction races, immutable history and current-only reads         |
| D: Integrity/transactions/access | PASS   | Composite references, direct-SQL rejection, populated upgrade refusal, caller/outbox rollback, realtime capability revocation/replay |
| E: Compatibility/documentation   | PASS   | API statuses/Decimal serialization, 79 frontend tests, TypeScript/lint checks, migration and rollout documentation                   |

**Ready for Step 3**, subject to the explicitly separate implementation and
rollout prerequisites below. This verdict does not authorize production migration
or enabling unattended collection.

## Step 3 prerequisites and remaining limits

Step 3 still must implement an authenticated worker principal, durable sampling
intent, leases/fencing, bounded retries, approved source/subject bindings,
retention lifecycle, and atomic ingestion/provenance/checkpoint composition.
It must use the caller-owned transaction operation and reuse sampling instants
and delivery keys across retries. Do not authorize a worker by fabricating a
human identity. Do not enable YouTube persistence or bypass provider policy with
an alias. No live provider calls, schedules, credentials, financial imports,
dashboards, derived insights, ML, or production deployment are included.

Dimensional rollups, interval value allocation, legacy semantic conversion,
delivery-key aliases, and corrections to legacy observations remain explicitly
unsupported. SQLite provides API compatibility checks; PostgreSQL migrations,
constraints, locks, deferred checks, and rollback tests are the integrity evidence.
This is readiness to implement Step 3, not approval to enable unattended ingestion.
