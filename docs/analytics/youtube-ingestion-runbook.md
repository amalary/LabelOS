# Public YouTube ingestion runbook

Prepared 2026-11-06. Public counter implementation is available behind disabled
flags. Live collection and deployment have **not** been performed. Use the
[policy proposal](youtube-ingestion-policy.md) and
[readiness evidence](youtube-ingestion-readiness.md) before activation.

## Adapter and execution contract

`youtube-public-v1` wraps the existing fixed-origin `YouTubeAdapter`, `ProviderClient`,
Secret Manager credential store and shared PostgreSQL quota ledger. The canonical
provider is `youtube`; responses/observations have `synthetic=false`. Fixtures remain
separately identified and development/test-only. A worker claims only its configured
provider and workspace.

Each connection binds one reviewed channel, metric and workspace-owned target.
Allowed metrics: `youtube.channel.views`, `youtube.channel.subscribers`,
`youtube.channel.videos`. A run performs one named-channel request and one atomic
page. No search, crawler, OAuth consent flow, provider cursor or historical backfill
is needed for this path. Unexpected pagination fails closed. Adding a paginated
provider later requires a separate cursor security review.

`scenario=provider` is mandatory. On a new request the sampling instant must be
within five minutes of database time. It is a stable application sampling identity;
`collected_at` records when the provider response was obtained, including after a
retry. It does not assert that YouTube measured the counter at the trigger instant.
Replaying the same request retains its original intent. A new current sample uses
a new request key and instant. Backdated provider queries are unsupported.

The [shared ingestion lifecycle](ingestion-runbook.md#lifecycle-ownership-and-transactions)
owns retries, leases, fencing, receipts and cancellation. The interactive adapter's
internal retry loop is limited to one attempt here; transient failures use the
durable three-attempt/backoff budget. Quota exhaustion and invalid credentials fail
without looping; use the sanitized category to resolve the cause before a new run.
Shared quota reservations/cooldowns commit before network access and survive a
rolled-back observation transaction.

The trigger creates an existing governed CollectionRun. The page transaction
persists observation, retention evidence, raw-source/transform/output provenance,
receipt, counts, checkpoint and realtime outbox together. Failure in any of those
writes rolls back the page. The separate finalization transaction updates the
ingestion and governance outcomes; a restart after page commit finalizes without
refetching. An identical sample is skipped without extending retention or creating
another lineage chain. Changed values require explicit `expected_revision` and
reuse the canonical correction path. Corrections expire with their original sample.

Generic analytics insertion/correction APIs still reject YouTube data. Only the
checked ingestion transaction obtains the narrow internal write scope. PostgreSQL
also requires matching retention evidence at commit. Immutable ordinary metric
history remains protected; only eligible retained YouTube revisions can be erased.

## Local verification without credentials or network calls

From repository root:

```powershell
& .\apps\api\.venv\Scripts\python.exe -B apps/api/scripts/invitation_postgres_tests.py 'C:/Program Files/PostgreSQL/17/bin' tests/test_youtube_ingestion.py tests/test_analytics_ingestion.py
```

This creates a disposable PostgreSQL cluster, applies the real migrations through
`202611060400`, exercises the real adapter with mocked HTTP and synthetic secrets,
and removes only its own cluster. It does not open a saved database. Windows
`initdb` can require sandbox escalation. SQLite does not verify the locking guards.

## Explicitly approved live exercise

These are preparation instructions, **not commands executed by this change**.
Choose an approved local PostgreSQL database/workspace and apply reviewed migrations
through `202611060400` using the repository's migration procedure. Never substitute
`metadata.create_all`. Register and publish real reviewed dataset documentation
through existing governance routes; test datasheets are not valid approval records.

Configure the API and worker with the same reviewed settings:

```powershell
$env:APP_ENV = 'local'
$env:DATABASE_ECHO = 'false'
# DATABASE_URL: approved loopback postgresql+asyncpg database.
$env:ANALYTICS_FIXTURES_ENABLED = 'false'
$env:ANALYTICS_YOUTUBE_ENABLED = 'true'
$env:ANALYTICS_RETENTION_ENABLED = 'true'
$env:ANALYTICS_YOUTUBE_POLICY_REF = $approvedPolicyRef
$env:ANALYTICS_WORKER_PROVIDER = 'youtube'
$env:ANALYTICS_WORKER_RUNTIME = 'local-cli'
$env:ANALYTICS_WORKER_WORKSPACE_ID = $workspaceId
$env:CREDENTIAL_STORE_BACKEND = 'gcp-secret-manager'
$env:CREDENTIAL_STORE_GCP_PROJECT_ID = $approvedProjectId
# Reference only, never the API key. No shared local credential fallback is used.
$env:YOUTUBE_RESEARCH_CREDENTIALS = (@{ $workspaceId=$approvedSecretReference } | ConvertTo-Json -Compress)
```

The reference uses `gcp-secret-manager://projects/<project>/secrets/<name>` in the
configured project. Existing credential payload requirements apply (`api_key`).
The process needs existing restricted Secret Manager access; this code creates no
credential, consent grant or IAM binding.

Use the existing authenticated workspace API session (`$headers`):

```powershell
$base = "http://localhost:4000/api/v1/workspaces/$workspaceId/analytics/ingestion"
$body = @{ documentation_id=$documentationId; channel_id=$verifiedChannelId; metric_key='youtube.channel.views'; target_type='workspace'; target_id=$workspaceId; mapping_verified=$true; accepted_policy_ref=$approvedPolicyRef }
$connection = Invoke-RestMethod -Method Post -Uri "$base/youtube-connections" -Headers $headers -ContentType 'application/json' -Body ($body | ConvertTo-Json)
$request = @{ connection_id=$connection.id; request_key=[guid]::NewGuid().ToString(); sampled_at=[DateTimeOffset]::UtcNow.ToString('o'); scenario='provider' }
$run = Invoke-RestMethod -Method Post -Uri "$base/runs" -Headers $headers -ContentType 'application/json' -Body ($request | ConvertTo-Json)
$env:ANALYTICS_EXECUTION_ENABLED = 'true'
& .\apps\api\.venv\Scripts\python.exe -m labelos_api.analytics_worker --execute
Invoke-RestMethod -Uri "$base/runs/$($run.id)" -Headers $headers
Invoke-RestMethod -Uri "$base/runs/$($run.id)/diagnostics" -Headers $headers
```

Creating a mapping requires existing analytics and governance write authority.
Status requires analytics view authority. Connection responses omit the external
channel ID and credential reference. Duplicate active mappings reuse the connection;
revoked or expired bindings cannot be renewed. Register a new reviewed binding after
expiry. A mapping approval is an explicit human assertion, not automatic artist identity
verification.

## Retention, inspection and recovery

Run cleanup independently of ingestion traffic and the execution feature flag:

```powershell
$env:ANALYTICS_EXECUTION_ENABLED = 'false'
& .\apps\api\.venv\Scripts\python.exe -m labelos_api.analytics_worker --purge
```

Each sweep handles up to 100 source connections and 100 logical sample groups,
deleting complete correction chains. Repeat bounded sweeps until the expired
backlog is drained. Zero removed observations can still mean source IDs were erased;
monitor both tables. Revocation also requests cleanup, but a large backlog needs
the independent sweeper. Reads hide expired/revoked data while it drains.

Inspect expired backlog and oldest expiry using read-only SQL scoped to the
explicit workspace. Include both `analytics_observation_retention.expires_at` and
`analytics_youtube_bindings.expires_at`, and revoked connections with remaining
retention rows. Operational logs expose run ID, workspace, outcome and safe failure
category; never enable SQL echo or log full provider URLs/responses. Successful
deletion emits `analytics.observations.expired` through the transactional outbox;
existing workspace analytics cache invalidation consumes it. Analytics HTTP
responses use `Cache-Control: no-store`; this does not replace a consumer's
in-memory expiry handling.

For interruption, rerun after lease expiry. For transient queued failures, wait
until `next_attempt_at`. For failed/terminal runs, retain diagnostics and create a
new request after fixing the cause. Unlike fixture replay, a new YouTube request
cannot backdate an old sampling instant outside the five-minute window. Use a fresh
sample instead. The original idempotent request can always report its terminal
outcome. Never edit checkpoints, leases, retention dates or immutable run intent.

To stop collection, disable the connection or ingestion flags. Keep retention
running. To erase data, revoke each applicable connection via authenticated
`PATCH /connections/{id}` with `{"state":"revoked"}`, then drain cleanup.
`POST /runs/{id}/cancel` stops the run but does not erase previously committed data.
Superseding governance documentation prevents new writes; revoke as well when
existing data must be erased immediately. Unavailable channels fail permanently and
revoke the affected connection. Retention metadata cannot be extended by replay.

## Private workload deployment preparation

The prepared runtime is a **private Cloud Run Job**, following the existing private
Publishing worker pattern. It has no worker HTTP endpoint or WorkOS worker token.
Execution authority comes from restricted Cloud Run Jobs IAM, workload service
account, DB credentials and fixed workspace configuration. The `CLOUD_RUN_JOB`
environment check detects configuration mistakes; it is not an authentication token.

For an approved deployment, set `APP_ENV=production`,
`ANALYTICS_WORKER_RUNTIME=cloud-run-job`, `ANALYTICS_WORKER_PROVIDER=youtube`, a fixed
workspace, PostgreSQL URL and SQL echo off. Use the packaged API Python environment
with command `python -m labelos_api.analytics_worker --execute`. Prepare a separate
job using `--purge`, with DB access but no provider-secret permission. Use restricted
execute IAM and separate migration authority; do not expose a public worker route.
Start with one task and one concurrent task, and set platform `maxRetries=0` so
the persisted ingestion schedule owns provider retries. Operator re-execution
after interruption remains safe. Cloud Run otherwise defaults to task retries;
see [retry configuration](https://cloud.google.com/run/docs/configuring/max-retries)
and the [job runtime contract](https://cloud.google.com/run/docs/container-contract).

Before activating any collection, deploy and verify the independent retention job
with a schedule comfortably inside the one-day safety margin (proposed hourly),
bounded backlog draining and an alert on missed sweeps/oldest expiry. Verify backups,
PITR, replicas, exports, restore-before-read deletion and browser/cache expiry. Set
monitoring for failed/interrupted runs, retry exhaustion, claim loss, quota exhaustion
and outbox backlog. A production flag is not evidence those controls exist.

No job, IAM grant, migration, scheduler or alert was deployed. Actual target project,
image/runtime, secret access, policy review, retention operations and an authorized
live smoke test remain release gates. The existing
[pilot deployment plan](../development/youtube-shared-pilot-deployment-plan.md)
contains broader API/WorkOS/container considerations; this entrypoint does not
certify that full application deployment.
