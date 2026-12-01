# Phase 4, Week 1 readiness

Assessment date: 2026-11-06 (America/Los_Angeles).

**Step 3 fixture pipeline: PASS. Live provider activation: BLOCKED.** The later
[public YouTube readiness report](youtube-ingestion-readiness.md) supersedes the
implementation gaps listed below; this document preserves the original Step 3
test evidence and boundaries.

The fixture
worker and registry remain explicitly local/test-only and disabled by default.
This is implementation and test evidence, not deployment or production approval.

## Scope and preserved work

Read the Week 1 audit, Step 2 implementation report, executable metric contracts,
current observation persistence, authorization, provider contracts/errors,
Publishing/Scheduling worker conventions, realtime outbox, and migration tests.
No `AGENTS.md` was found in repository discovery or checked ancestors through
`C:\`. No `metric-contracts.md` exists in the supplied checkout; the Step 2 report
and `services/metric_contracts.py` supply that contract.

The checkout already contained Step 2 changes and its audit/test/migration work.
Those changes were preserved. Step 3 adds the adapter, connection/run/attempt/
receipt sidecar, migration `202611060300`, authorized routes, scoped private
worker, PostgreSQL acceptance suite, and [the runbook](ingestion-runbook.md).
Existing observation persistence and correction code remains the write path.
Only routing/configuration/model registration and three migration-head
expectations were extended in existing files for this step.

## Acceptance checklist

| Status  | Acceptance                                 | Evidence                                                                                                                                                                                          |
| ------- | ------------------------------------------ | ------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------- |
| PASS    | Successful end-to-end fixture collection   | PostgreSQL scenario matrix; authenticated create/trigger/status/diagnostics routes; existing canonical observation store                                                                          |
| PASS    | Explicit fixture isolation                 | Closed fixture registry, `provider_type=fixture`, synthetic metadata/API flags, opt-in development/test gate; production/remote/local worker configuration denial tests                           |
| PASS    | Repeated triggers and replayed pages       | Eight concurrent duplicate triggers create one run; repeated run keys reuse or conflict; page replay reuses one observation/event; receipt/count evidence                                         |
| PASS    | Concurrent workers and database uniqueness | PostgreSQL `SKIP LOCKED` claims across eight workers, unique current samples, workspace-composite foreign keys; different runs for the same sample produce one logical observation                |
| PASS    | Lease recovery and stale-worker fencing    | Restart tests before/after fetch and committed pages; old fences denied; expiry during connection lock waits cannot commit or renew                                                               |
| PASS    | Crash after final batch, before completion | Persisted exhausted checkpoint finalizes without refetching; finalization works after attempt three; no duplicated observations, receipts, or events                                              |
| PASS    | Transient retry and permanent failure      | Persisted due time, Retry-After/backoff, restart-safe three-attempt limit, permanent authentication failure, and one-page-then-permanent-failure scenario                                         |
| PASS    | Malformed, empty and missing values        | Mixed pages retain valid records and safe rejection positions; all-invalid fails; empty succeeds without events; missing is NULL/unknown, not zero                                                |
| PASS    | Metric correction policy                   | Changed content denied without approval; explicit expected revision appends attributable history; replay skips; stale correction rejects; old value remains immutable                             |
| PASS    | Workspace and connection security          | Unauthenticated, unauthorized-workspace, and authorized-in-two-workspaces cross-binding tests; source/target validation; disabled/revoked connection and membership rechecks                      |
| PASS    | Cancellation and partial outcomes          | Cancellation fences in-flight work; earlier committed pages remain; terminal states and all four counters distinguish rejection from transport failure                                            |
| PASS    | Atomic checkpoint and realtime behavior    | Forced failure after outbox insertion rolls back observations, receipts, counters, checkpoint and events; restart succeeds once; replay-only/empty pages emit no success events                   |
| PASS    | Safe adapter boundaries and logs           | Mismatched identity, nonadvancing cursor, malformed envelope and >100-record page fail permanently; structured logs expose run ID and allowlisted failure category, never injected exception text |
| PASS    | Durable operational guidance               | Runbook covers adapter contracts, state/retry/correction policy, local commands, diagnostics, recovery, cancellation and Week 2 prerequisites                                                     |
| BLOCKED | Real YouTube/provider ingestion            | No approved retention path, production connection/subject mapping, real ingestion adapter, reviewed provenance lifecycle or deployed workload authority; intentionally not enabled                |

No remaining FAIL is observed in the final ingestion acceptance suite. PostgreSQL
evidence is required here; SQLite-only behavior was not used to claim concurrency
or lease correctness.

## Executed checks

From the repository root:

```powershell
& .\apps\api\.venv\Scripts\python.exe -B apps/api/scripts/invitation_postgres_tests.py 'C:/Program Files/PostgreSQL/17/bin' tests/test_analytics_ingestion.py
```

**36 passed, 0 skipped, 100.02 seconds.** Every persistence case used a migrated,
isolated PostgreSQL schema on a newly created disposable cluster. The remaining
configuration-only case does not require a database. The runner blocks connection
to non-disposable SQLAlchemy targets and stops/removes its own cluster.

The initial sandbox launch failed at Windows `initdb` restricted-token setup
(errors 87/3), before tests ran. The same guarded runner was approved outside the
sandbox. The first implementation pass reached one failure in the new HTTP test:
its mock context lacked the existing authorization principal contract. It was
replaced with `CurrentUserContext`; the full expanded 36-case suite then passed.
The worker was also hardened during review to recheck expiry after connection
lock waits before lease renewal and to preserve finalization after the attempt
budget. Those behaviors are exercised in the final suite.

After refining the `before_fetch` test to stop before any adapter invocation,
reran `tests/test_analytics_ingestion.py::test_restart_and_stale_fences` through
the same disposable PostgreSQL runner: **4 passed, 0 skipped, 10.86 seconds**.
No application code changed after the 36-case acceptance run.

Broader regression selection:

```powershell
& .\apps\api\.venv\Scripts\python.exe -B apps/api/scripts/invitation_postgres_tests.py 'C:/Program Files/PostgreSQL/17/bin' tests/test_metric_contracts.py tests/test_analytics_postgres.py tests/test_analytics_api.py tests/test_analytics_service.py tests/test_realtime.py tests/test_database_foundation.py tests/test_governance_audit.py tests/test_scheduling_processor_migration.py tests/test_scheduling_persistence.py tests/test_publishing_persistence.py tests/test_publishing_worker_postgres.py tests/test_scheduling_worker.py
```

**438 passed, 0 skipped, 244.08 seconds.**
This runner includes existing intentionally SQLite-based API/unit cases as well
as the PostgreSQL-specific suites; it does not convert those API fixtures to
PostgreSQL. The new ingestion HTTP test itself uses PostgreSQL.

```powershell
pnpm.cmd --filter @label-os/web exec vitest run src/lib/analytics.test.ts src/lib/realtime/use-organization-realtime.test.tsx
```

**2 files, 66 tests passed, 3.97 seconds.** Exercises the existing analytics cache
and workspace realtime invalidation consumers. No frontend implementation was
added for Step 3 and no live browser/SSE session was claimed.

API-wide Ruff plus all new ingestion tests/database files: **PASS**.
Black `format_str` with the repository's 88-column/Python 3.12 settings checked all
9 new Python files unchanged: **PASS**. The Black CLI stalled in this environment
and was interrupted; the formatter library was used directly instead.
`git diff --check`: **PASS**.
Both new Markdown documents passed Prettier's formatting check.

## Remaining boundaries

There were no live provider calls, credential inspection, new credentials,
shared-database migrations, deployments, or production schedules. The full
repository build, live WorkOS authentication, production schema/IAM state, and
live provider behavior were not exercised. Existing auth is dependency-overridden
only at the HTTP test entry; persistence/capability decisions remain real.

The private worker's authority is trusted local process/DB access and fixed
workspace configuration. It has no HTTP claim endpoint and does not claim to
implement Scheduling OIDC checks. Production workload authentication, provider
permissions, reviewed source retention, real cursor storage, real YouTube adapter
integration, and formal governance lineage are Week 2 prerequisites detailed in
the runbook. Fixture receipts link committed outputs to runs without pretending
to be an approved production dataset.
