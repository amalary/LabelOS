# Public YouTube ingestion readiness

Assessment: 2026-11-06. Selected scope: **public channel counters with bounded
retention**. Owner-authorized YouTube Analytics is outside this scope, not a missing
dependency of this path.

The original [Week 1 fixture report](phase4-week1-readiness.md) remains valid as
historical evidence. The implementation gaps it identified are now addressed for
this narrow provider path. Production activation is still blocked on actual policy
approval, deployment/retention operations and an authorized live smoke test.

## Acceptance checklist

| Status  | Requirement                                   | Evidence or remaining condition                                                                                                                                                                                  |
| ------- | --------------------------------------------- | ---------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------- |
| PASS    | Fixture readiness                             | Existing 36-case PostgreSQL ingestion suite, explicit fixture gate and synthetic labeling. Fixtures remain separate from `youtube`.                                                                              |
| PASS    | Real public adapter composition               | Actual existing YouTube adapter/client, fixed origin, Secret Manager interface and durable quota ledger exercised with mocked HTTP and synthetic credentials. No nested worker retries.                          |
| PASS    | Workspace authorization and mapping           | Reviewed channel-to-target connection, current requester capability, published production-eligible latest documentation, scoped secret reference, cross-workspace rejection and execution-time rechecks.         |
| PASS    | Provider measurement semantics                | Public counts only; absent/hidden values remain unavailable; zero remains zero. Sampling identity and actual response collection time are separate. New backdated intents rejected.                              |
| PASS    | Atomic observation and provenance persistence | Canonical observations, retention rows, existing formal lineage, receipt, checkpoint and outbox share a transaction. Injected provenance failure rolls everything back.                                          |
| PASS    | Idempotency, concurrency and recovery         | Shared PostgreSQL lease/claim tests; duplicate public trigger; final-page restart produces one observation and one lineage chain without refetch.                                                                |
| PASS    | Bounded retention and corrections             | Immutable expiry evidence; normal generic YouTube writes denied; deferred PostgreSQL guard rejects missing retention; expiry hides then deletes; entire correction chain erased; shorter reviewed TTL respected. |
| PASS    | Revocation and unavailable source             | In-flight revocation cannot commit. Revocation erases retained output; confirmed unavailable channel revokes the affected source.                                                                                |
| PASS    | Durable observability                         | Existing outbox for observation and expiry events; safe run IDs/categories; rollback produces no analytics success event; shared web invalidation tests pass.                                                    |
| PASS    | Private process runtime prepared              | Local development/test guard plus scoped private Cloud Run Job configuration guard; no HTTP execution endpoint. No production IAM assertion is inferred from an environment variable.                            |
| PASS    | Operational documentation prepared            | [Policy proposal](youtube-ingestion-policy.md), [commands and recovery runbook](youtube-ingestion-runbook.md), storage inventory, cleanup/backup obligations and rollout gates.                                  |
| BLOCKED | Live provider behavior and credential access  | No live calls or real credential resolution were authorized/performed in this implementation. Requires selected workspace/channel and approved existing credential reference.                                    |
| BLOCKED | Policy and dataset approval                   | Real approver, versioned policy reference and reviewed production documentation have not been supplied. Synthetic test approvals do not count.                                                                   |
| BLOCKED | Production activation                         | Target project/database/image/IAM, migration approval, independent retention schedule, monitoring, backup/export/restore deletion and consumer expiry must be verified. Nothing deployed or scheduled.           |

No remaining known implementation failure is being hidden as a production gate.
The table distinguishes automated evidence from external operational requirements;
it does not certify legal compliance or deployed behavior.

## Verification results

Initial focused run: **14 passed in 58.16s**. Expanded fixture/public-counter run:
**56 passed in 162.56s**, zero skips. These ran on a fresh PostgreSQL 17 cluster
with the actual Alembic chain. An initial test-helper failure was fixed by using
the repository's fully reviewable datasheet fixture; no production approval rule
was weakened. Later cases cover shorter retention, channel disappearance and
provider retry across worker restart.

Final follow-up command (after adding retry recovery, HTTP cache headers and
historical governance migration compatibility):

```powershell
& .\apps\api\.venv\Scripts\python.exe -B apps/api/scripts/invitation_postgres_tests.py 'C:/Program Files/PostgreSQL/17/bin' tests/test_youtube_ingestion.py::test_provider_retry_survives_worker_restart tests/test_youtube_ingestion.py::test_youtube_http_boundary_and_synthetic_label tests/test_governance.py
```

**15 passed in 36.05s, zero skips.**

Final public-provider acceptance run, after adding the adapter-setup lease check:

```powershell
& .\apps\api\.venv\Scripts\python.exe -B apps/api/scripts/invitation_postgres_tests.py 'C:/Program Files/PostgreSQL/17/bin' tests/test_youtube_ingestion.py
```

**24 passed in 92.23s, zero skips.** A blocked connection lock outlasts the lease,
adapter construction fails before network access, and a new worker recovers.

Broad regression command:

```powershell
& .\apps\api\.venv\Scripts\python.exe -B apps/api/scripts/invitation_postgres_tests.py 'C:/Program Files/PostgreSQL/17/bin' tests/test_youtube_ingestion.py tests/test_analytics_ingestion.py tests/test_metric_contracts.py tests/test_analytics_postgres.py tests/test_analytics_api.py tests/test_analytics_service.py tests/test_realtime.py tests/test_database_foundation.py tests/test_governance_audit.py tests/test_scheduling_processor_migration.py tests/test_scheduling_persistence.py tests/test_publishing_persistence.py tests/test_publishing_worker_postgres.py tests/test_scheduling_worker.py tests/test_youtube_reliability.py tests/test_youtube_research_api.py tests/test_public_music_adapters.py tests/test_research_providers.py tests/test_collection_runs.py tests/test_dataset_documentation.py
```

**819 passed, 1 failed, 39 skipped in 985.99s.** All 39 skips are the shared provider
contract matrix's unsupported adapter operations; none is a skipped PostgreSQL
ingestion acceptance case. This run imported the earlier 22-case YouTube suite;
the final 24-case run above covers subsequent changes.

The failure was the historical SQLite scheduling migration fixture copying a
new PostgreSQL-only retention constraint via `Table.to_metadata`, which loses its
conditional DDL marker. The fixture now excludes later ingestion sidecars from its
historical baseline, consistent with its existing exclusion of later publishing
tables. The actual PostgreSQL retention constraint and current migration chain
remain unchanged. The affected scheduling suite was rerun after that correction;
the broad run is not reported as an all-green run.

```powershell
& .\apps\api\.venv\Scripts\python.exe -B apps/api/scripts/invitation_postgres_tests.py 'C:/Program Files/PostgreSQL/17/bin' tests/test_scheduling_persistence.py
```

**73 passed in 36.61s, zero skips**, including the formerly failing SQLite case
and the PostgreSQL migration/locking cases. No known failures remain in the
selected checks. The failure fix changed only this historical test fixture. The
final provider lease changes were verified by all 24 provider acceptance tests
above. The entire broad selection was not rerun unnecessarily.

Frontend cache/realtime regression command:

```powershell
pnpm.cmd --filter @label-os/web exec vitest run src/lib/analytics.test.ts src/lib/realtime/use-organization-realtime.test.tsx
```

**2 files, 66 tests passed in 4.08s.** No new dashboard or browser workflow was built.

API-wide Ruff plus ingestion/governance tests and sidecar migration/models: PASS.
Black formatter library checked 15 touched/new Python files with the repository's
88-column/Python 3.12 settings: unchanged. The library is used because the Black
CLI stalled in this environment earlier. `git diff --check`: PASS. All five
ingestion runbook/readiness/policy Markdown files passed Prettier's check.

## Implementation boundaries

Migration `202611060400` adds retained-source, governed-run and observation-retention
sidecars. It narrowly permits eligible YouTube erasure while preserving ordinary
contracted observation history. Destructive downgrade is refused; stop collection
and leave cleanup active instead. Tests use migrated disposable PostgreSQL; no
existing local, shared or production database was migrated.

The trigger/run API uses existing WorkOS context and capability decisions. HTTP
tests replace the authentication dependency with a synthetic principal; they do
not prove real WorkOS login, deployed Cloud Run IAM, Secret Manager grants or
Google quota availability. PostgreSQL tests do prove DB locks, unique constraints,
transactions and fencing; SQLite-based API/unit regressions are supplemental.

The complete repository build, Linux container build, live browser/SSE flow and
cloud runtime were not exercised. No credentials were inspected or created. No
provider pagination crawler, dashboard, historical query API, financial importer,
derived insight or ML model was added. No recurring production ingestion was
activated. Pre-existing Step 2/Step 3 and unrelated working-tree changes were
preserved.
