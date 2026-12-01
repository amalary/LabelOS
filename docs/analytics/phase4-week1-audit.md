# Phase 4, Week 1: Analytics repository audit

Audit date: 2026-11-06 (America/Los_Angeles). Source revision: `7773075`.
This is an audit, not an implementation or production certification. The working
tree was clean at the start. Only this document is intentionally changed.
No live provider calls, deployment, migrations against existing databases, credential inspection,
or desktop token-file access were performed. PostgreSQL checks use a newly
created disposable cluster, never the development database.

## Scope and evidence

No `AGENTS.md` was found by repository file discovery, `git ls-files '*AGENTS.md'`,
or explicit checks of the repository and its ancestors through `C:\`.
Read `README.md`, `CONTRIBUTING.md`, and relevant documentation under
`docs/development/`: `analytics-objects.md`, `authorization.md`,
`research-provider-contracts.md`, `public-music-providers.md`,
`scheduling-worker.md`, and `youtube-mvp-validation.md`.
Implementation, migrations, and executed tests take precedence over those documents.

For the proposed work below, **Step 2 means metric contracts/identity**, and
**Step 3 means bounded ingestion jobs**. These are scope labels for this audit;
no separate Step 2/3 specification was supplied.

Important documentation drift:

- The original research-contract document says there are no vendor implementations
  or routes. There are now seven adapter classes and authenticated YouTube and
  MusicBrainz research routes. This does not mean every adapter is enabled or
  approved for persistence.
- Analytics documentation describes stable agent object refs including marketing
  content. The observation API supports that child type, but
  `AnalyticsObjectType` in `analytics_operations_service.py` currently contains
  workspace, artist profile, campaign, goal, and milestone only.
- `/dashboard/performance` calls `DevelopmentMockPerformanceProvider` in
  `services/performance_service.py`; it is not evidence of live observation-based
  dashboard metrics. The web analytics `summary` proxy delegates to `series`;
  there is no distinct backend `/analytics/summary` route in the analytics router.

Paths below are repository-relative. Function/class names identify the relevant
implementation; line numbers refer to the audited revision.

## Existing architecture

| Layer                               | Concrete implementation                                                                                                                                                                                                                                                                | What exists                                                                                                                                                                                                                                                                 |
| ----------------------------------- | -------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------- | --------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------- |
| Canonical persistence               | `packages/database/src/labelos_database/models.py:3513`, `:3578`, `:3650`                                                                                                                                                                                                              | `AnalyticsProvider`, `AnalyticsMetricDefinition`, `AnalyticsObservation`; `organization_id` is the workspace boundary. Separate legacy `AnalyticsEvent` exists at `:3501`; do not reuse it as the observation store.                                                        |
| Analytics migrations                | `packages/database/alembic/versions/202608291600_analytics_objects.py`, `202608291700_analytics_idempotency_fingerprint.py`                                                                                                                                                            | Three existing tables, typed columns, indexes, nullable idempotency key/fingerprint, `analytics.create` capability. No need to recreate them.                                                                                                                               |
| Shared source/governance migrations | `202610120100_data_governance.py` through `202610120500_transformation_lineage.py`, `202610130100_governance_audit_indexes.py` in the same migration directory                                                                                                                         | Existing providers reused as source registry; datasets, documentation, versions, runs, provenance, database guards and indexes. Provider `(id, organization_id)` unique index added for governance ownership references.                                                    |
| HTTP schemas and routes             | `apps/api/src/labelos_api/api/v1/analytics.py:36–215`, `:445–789`                                                                                                                                                                                                                      | Pydantic request/response models live inside the router. Providers/metric definitions, observation list/create/bulk/latest, daily series and previous-period comparison under `/api/v1/workspaces/{workspace_id}/analytics`. Bulk is limited to 500 items at HTTP boundary. |
| Domain operations                   | `apps/api/src/labelos_api/services/analytics_service.py`                                                                                                                                                                                                                               | Capability enforcement, provider creation, target and value validation, sequential idempotency, bulk validation, queries and transactional realtime events. Public write functions commit.                                                                                  |
| SQL access                          | `apps/api/src/labelos_api/repositories/analytics.py`                                                                                                                                                                                                                                   | Workspace-filtered reads, target membership helpers, flush-only inserts, deterministic latest ordering and SQL numeric aggregation.                                                                                                                                         |
| Higher-level operations             | `services/analytics_operations_service.py`; `apps/agents/src/labelos_agents/tools/analytics.py`                                                                                                                                                                                        | Typed campaign/artist/comparison helpers and an agent executor interface. Not a running ingestion worker.                                                                                                                                                                   |
| Authorization                       | `apps/api/src/labelos_api/auth.py`, `authorization.py`; analytics service `_require_capability`                                                                                                                                                                                        | WorkOS-authenticated API context; persisted workspace membership/capability/department decisions. `analytics.view` reads, `analytics.create` catalog/observation writes.                                                                                                    |
| Realtime                            | `apps/api/src/labelos_api/realtime/events.py:158`, `api/v1/realtime.py`, `realtime/security.py`                                                                                                                                                                                        | Database-backed event outbox written in the observation transaction; membership-gated organization SSE with cursor replay and membership rechecks.                                                                                                                          |
| Web boundary/cache                  | `apps/web/src/app/api/workspaces/[workspaceId]/analytics/**/route.ts`, `app/api/workspaces/proxy.ts`, `lib/api-client.ts`, `lib/analytics.ts`                                                                                                                                          | Authenticated server proxy, no-store responses, workspace-keyed client resource caches. No bulk proxy found.                                                                                                                                                                |
| Web consumers                       | `app/analytics/analytics-workspace.tsx`, `app/workspace/analytics/analytics-configuration-panel.tsx`, `components/analytics/analytics-read-surface.tsx`, `app/artists/[artistProfileId]/artist-profile-editor.tsx:210`, `app/campaigns/[campaignId]/campaign-detail-workspace.tsx:604` | Workspace configuration/read surface, artist analytics, campaign/goal/milestone inspection.                                                                                                                                                                                 |
| Cache invalidation                  | `apps/web/src/lib/realtime/use-organization-realtime.ts:346`, `:424`                                                                                                                                                                                                                   | `analytics.*` events invalidate analytics caches for the event workspace; analytics page avoids a full route refresh for those events.                                                                                                                                      |

### Observation trace: existing campaign integer observation

This follows the existing API tests, not a live customer record. See
`apps/api/tests/test_analytics_api.py:424`, `:466`, `:515`, `:832`, and `:863`.

1. A caller POSTs a metric definition with a provider key and integer value type,
   then POSTs an observation containing its `metric_definition_id`, a campaign
   target, `observed_at`, numeric value, and optional idempotency key.
   Browser writes pass through the observations Next.js proxy and `apiFetch`;
   FastAPI resolves `get_current_user_context`.
2. `AnalyticsObservationCreateRequest` rejects extra fields and bounds strings.
   It accepts plain `datetime`, not `AwareDatetime`. The service receives a
   dataclass constructed from `payload.model_dump()`.
3. `create_observation_result` checks `analytics.create` for the requested
   workspace. `_create_observation_result_uncommitted` loads the metric through a
   workspace-filtered query, derives the provider from that metric, and rejects
   provider key `youtube` as display-only.
4. `_target_values` normalizes the campaign target. `_validate_target_scope`
   verifies the campaign belongs to the workspace. Artist ownership is checked
   through `ArtistProfile -> Artist`; child ownership additionally checks the
   supplied parent campaign. Workspace target IDs are replaced with the current
   workspace ID. Conflicting redundant IDs are normalized, not consistently
   rejected.
5. `_value_values` requires the metric's value column, clears the other columns,
   checks finite numeric values, integer exactness, magnitude below `1e18`, and
   at most six decimal places. Unit defaults from the definition; dimensions and
   metadata must be objects.
6. `_idempotency_fingerprint` hashes sorted JSON containing metric ID, normalized
   targets/values, unit, timestamp, source record ID, dimensions and metadata.
   Lookup uses `(workspace, provider, idempotency_key)`. Matching fingerprint
   returns the old row; mismatch raises conflict. The legacy null-fingerprint
   case does not compare the payload.
7. Repository `create_observation` adds and flushes the row. The service queues
   `analytics.observation.created` using `RealtimePublisher` in the **same
   session/transaction**, then commits once. New writes return HTTP 201;
   sequential replay returns 200 and emits no second event; payload conflict
   returns 409. Session closure rolls back uncommitted failures.
8. SSE reads committed workspace events. The frontend invalidates matching
   workspace caches and refetches. Payloads contain IDs and observation time,
   not metric values. Bulk prevalidates all items, rejects duplicate request
   keys, inserts new rows, emits one `analytics.observations.ingested` event,
   and commits once; all-replay batches emit no event. Bulk validation failures
   return 400 with item errors, including idempotency conflicts.

The transaction/outbox design is present. Concurrent insert recovery and a
PostgreSQL analytics rollback/concurrency suite are not present.

## Implemented, partial, missing, unverified

| Status      | Capability                                                                                                                                                                                                                                                                                                                                                |
| ----------- | --------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------- |
| Implemented | Workspace-owned providers and metric definitions; five value types; workspace, artist profile, campaign, goal, milestone and marketing-content observation targets; workspace-filtered reads; capability-checked HTTP operations; sequential keyed replay/conflict detection; batch prevalidation; transactional events and workspace cache invalidation. |
| Implemented | Provider-neutral research contracts/client, fixed-origin adapters, typed safe failures, credential-store abstraction; governed datasets/runs/checkpoints/retries; immutable provenance graph; social scheduling/publishing leases and fencing. These are distinct existing components.                                                                    |
| Partial     | Metric semantics, time normalization, source identity and precision contract; idempotency under concurrency and legacy replay; database-level analytics tenant/reference consistency; actor enforcement for internal analytics callers; provenance binding to observations is available but optional.                                                     |
| Missing     | General external-subject-to-local-artist mapping; analytics connection/catalog binding; natural observation identity/correction model; analytics scheduling/claim/recovery execution; atomic public ingestion+lineage+checkpoint composition; general distributed research rate limiter/cursor store.                                                     |
| Unverified  | Deployed schema/version, production IAM, live WorkOS/browser flow, provider entitlements, live integrations, PostgreSQL analytics behavior under contention, non-UTC SQL bucketing and failover. No production readiness claim follows from passing mocked/SQLite tests.                                                                                  |

## A&R reuse, identity, provenance, integrity

`apps/api/src/labelos_api/research/contracts.py` defines strict, frozen,
revalidated models with aware dates, finite typed scalar observations, explicit
units and `[start_at, end_at)` requests. `CollectionContext` carries workspace,
provider ID/key, collection run and dataset version. `ProviderClient` in
`research/providers.py:158–310` validates configuration/context equality,
declared operations/resources/page limits, returned identity, provenance,
requested subject/metric/time window, and non-advancing cursors. Credentials are
resolved transiently through `services/credential_store.py`; failures are
normalized without retaining raw exception chains.

`research/registry.py` composes MusicBrainz, Spotify, YouTube, SoundCloud, Last.fm,
Songkick and Wikidata adapters explicitly. Code in `research/adapters/spotify.py`
blocks its analysis use. Other adapters have different capabilities and access
policies; they are not interchangeable metric providers. Common counter mapping
in `research/adapters/common.py:245–283` produces integer `count` observations
at collection time, omits missing fields, and does not manufacture history or
zeroes. Cumulative counters need snapshot semantics; summing successive samples
would overcount. `RequestGate` is process-local. YouTube additionally has a
deployment-wide database quota ledger (`research/youtube_quota.py` and
`research_models.py:21`) and volatile display cache (`research/youtube_cache.py`).
That ledger is deliberately shared across tenants/credential rotations; it stores
operational counters, not tenant provider content.

`YouTubeResearchService.client_for_run` and
`MusicBrainzResearchService.client_for_run` authorize scouting access, load the
run/source/version in the workspace, require a running run, reject archived
versions, and apply production-document checks. YouTube credential references
come from a server workspace mapping (local/test fallback only), not request
fields. The generic `ProviderClient` alone does **not** query ownership or grant
permission. Reuse it behind an authorized ingestion boundary.

Provider artist IDs are provider-local. A YouTube channel or SoundCloud uploader
is a candidate, not a verified LabelOS artist. Existing prospect-like persistence
is `ScoutingCandidate` plus `ScoutingSource` in
`packages/database/src/labelos_database/research_models.py:36–80` and
`services/scouting_service.py`: human notes/status are separate from an expiring
workspace/channel-ID reference. Atomic source claims deduplicate saves; source
expiry preserves human review. There is no `ArtistProfile` link or general
cross-provider identity resolution. `SocialAccountConnection.artist_profile_id`
is an explicit account-to-local-artist relationship that can be validated and
reused where applicable; never infer identity from names or matching strings.

`services/provenance_service.py` reuses the governance authorization boundary,
checks workspace-owned artists/observations, and creates raw source records,
transformation records, outputs and edges. `provenance_models.py` and
`provenance_guards.py` enforce workspace consistency, draft-version writes,
immutable history and increasing generations (acyclic edges), including direct
SQL writes. `RawRecordCreate` stores an opaque source reference and optional
digest, not arbitrary provider payload. An output can reference an existing
observation, but ordinary analytics ingestion creates no lineage automatically.
Provenance does not establish that an external subject is the correct local artist.

Reuse these contracts, safe errors, credential references, governance documents,
run tracking and provenance operations. Preserve YouTube's display-only policy:
`analytics_service._require_storable_provider` explicitly blocks retention.
Changing the provider key is not an acceptable workaround.

## Worker/job infrastructure and reuse boundary

| Existing component                                                                                   | Actual guarantees                                                                                                                                                                                                                                                                                                                | Reuse for analytics                                                                                                                                                                                                  |
| ---------------------------------------------------------------------------------------------------- | -------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------- | -------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------- |
| `governance_models.CollectionRun`, `services/governance_service.py:415–545`, `governance.py:235–282` | Workspace/run-key deduplication, pinned documentation/source/version, queued/running/terminal transitions, attempt budget, retry chain, `not_before`, monotonic counts and revision-checked checkpoints. Composite ownership FKs and immutable-history triggers. `job_id` is an optional UUID, not a validated scheduler-job FK. | Use as the collection execution/history record. Existing checkpoint has offset/page/opaque cursor reference; do not add competing run/retry/counter tables. It has no lease, heartbeat, fence or due-job dispatcher. |
| `scheduling_worker.py`, `scheduling/worker_auth.py`                                                  | Separate private app; signed Google OIDC caller validation, pinned audience/email/subject, deployment-selected workspace, feature switch, bounded sweep/timeouts. HTTP body cannot choose scope.                                                                                                                                 | Reuse the authentication, scope, bounds and cancellation pattern; extract neutral helpers only as needed. Current settings/principal names are scheduling-specific.                                                  |
| `repositories/scheduling.py:146`, `:629–812`; `services/scheduling_processor.py`                     | Workspace repository; PostgreSQL wall clock; ordered source/job locks; `SKIP LOCKED` claims; expiry recovery; fence/owner checks; persisted three-attempt internal availability budget; transactional transition history/outbox.                                                                                                 | Reuse patterns and tests, not this repository as an analytics queue. It requires content/channel, approval/revision, destination and publishing handoff state.                                                       |
| `repositories/publication_leases.py`, `services/publishing_processor.py`, `publishing_worker.py`     | Separate publication leases; workspace/owner/fence/expiry checks, bounded batches, graceful stop, short ownership transactions and provider execution/recovery.                                                                                                                                                                  | Use the lease fencing and cancellation design for a collection execution layer. Do not create fake publications or social content.                                                                                   |
| `publishing/retries.py`, `publishing/recovery.py`                                                    | Versioned retry calculation, five attempts/24-hour budget, exponential equal jitter, provider-delay floor, durable dispositions and ambiguous publication reconciliation.                                                                                                                                                        | Extract pure backoff calculation if useful, with an analytics-specific policy and research failure mapping. Publication reconciliation/manual publishing semantics do not apply to read-only collection.             |

No generic durable task queue or analytics worker was found. Run tracking already
provides most ingestion history. Minimal execution state can be a collection-run
lease sidecar with composite workspace/run FK, owner, fence and expiry; this
avoids changing immutable collection-history semantics. A recurring schedule
definition is only needed when recurring schedules are actually in scope. Reuse
`not_before` for queued due work now. Neither social worker should invoke ingestion.

A future worker must have explicit trusted workspace authority. Existing
analytics functions default `actor=None`, which bypasses `_require_capability`.
Governance requires an actor, and the current authorization membership resolver
expects a user identity (`authorization.py:798`). An enum naming service accounts
is not a working collection-worker grant. Add a narrow authenticated worker path
with attributable audit identity; do not forge a human or rely on `actor=None`.

## Tenant-isolation verification

| Resource          | Verified application boundary                                                                                                                                                                                                                            | Database / residual limitation                                                                                                                                                                                                                                                               |
| ----------------- | -------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------- | -------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------- |
| Provider          | List/get/key queries include workspace; catalog writes require `analytics.create`; governance registration requires its own capability.                                                                                                                  | Unique workspace/key and workspace FK. Caller-chosen key/type and metadata do not establish provider policy or credential ownership.                                                                                                                                                         |
| Connection        | `repositories/social_accounts.py` filters workspace; `social_account_service._validate_relationships` validates artist ownership; execution loads also scope workspace and inspect connection health. Research settings select credentials by workspace. | No analytics-provider/connection FK exists. Social connection artist FK is not a composite tenant FK. Generic credential references and provider configuration are trusted inputs, not self-authorizing bindings.                                                                            |
| Metric definition | Workspace-filtered lookup; creation resolves provider by key in that workspace; provider derives from loaded metric for ingestion.                                                                                                                       | Provider FK is ID-only. Direct SQL can create a metric pointing to another workspace's provider; eager-loaded related provider is not separately tenant-filtered. No database constraint binds observation provider to metric provider.                                                      |
| Target            | Artist via workspace-owned Artist; campaign by workspace; goal/milestone via parent Campaign; content by workspace and campaign.                                                                                                                         | Polymorphic target/child IDs have no FK. Artist/campaign FKs are ID-only, with no tenant equality or canonical target-shape constraint. Extraneous child fields on non-child targets are not validated as child relationships. Parent/child deletion can leave polymorphic references stale. |
| Observation       | All repository list/latest/aggregate/key reads begin with workspace predicate; API capability checks run first; foreign metric/typed target requests rejected.                                                                                           | Workspace FK does not prove every referenced row shares tenant. No RLS policy found, no analytics value/target shape CHECKs or immutability guards. Raw ORM/SQL bypasses service invariants.                                                                                                 |
| Job/run           | Governance loads use workspace and lock rows; collection documentation/retry references use composite FKs. Scheduling/publishing repositories and workers are workspace-scoped; claims carry fence/identity.                                             | Analytics execution does not exist. `CollectionRun.job_id` has no ownership check or FK. Do not interpret possession of that UUID as job authority.                                                                                                                                          |
| Provenance        | Workspace-filtered load/transform/traverse plus DB guards for observations/artists/edges.                                                                                                                                                                | It protects lineage writes, not arbitrary observation writes. No mandatory lineage for legacy/manual analytics.                                                                                                                                                                              |
| Realtime          | Event reads and subscription membership are organization-scoped.                                                                                                                                                                                         | SSE does not apply `analytics.view` per event. An active member without analytics access can receive observation IDs/target IDs/timestamps and actor details, though not values.                                                                                                             |

Existing tests exercise foreign-workspace API denial and targets, but do not
cover every raw-SQL mismatch or analytics race. No cross-tenant HTTP data leak was
demonstrated in this audit. ID-only constraints are a defense-in-depth/integrity
gap, not proof that normal authorized APIs leak foreign tenant rows.

## Metric semantics today

- **Types/precision:** integer and decimal share `Numeric(24,6)`; string is bounded
  text; boolean and object-valued JSON have their own columns. Service numeric
  validation is stronger than the database schema. Extra supplied value columns
  are discarded, not rejected. Missing required values fail; numeric zero remains
  valid. HTTP booleans use normal Pydantic coercion, not strict adapter semantics.
- **Units/aggregation:** unit and default unit are arbitrary strings. Overrides
  need not match the definition. Catalog aggregation is arbitrary text until a
  reporting query validates it. Numeric aggregations require one numeric metric,
  one provider and one unit, but there is no counter/gauge/interval/rate contract,
  legal aggregation set, or dimensional grain validation.
- **Times/periods:** only `observed_at` plus row creation/update times exist.
  No measurement period, source update time, timezone policy or contract version.
  API accepts naive timestamps; hashing preserves supplied offset. List end is
  inclusive (`<=`), comparisons use adjacent half-open windows. SQL series uses
  `date(observed_at)` (session-timezone dependent in PostgreSQL); Python bucketing
  converts aware timestamps to UTC. Database session creation does not pin UTC.
- **Dimensions:** unbounded JSON object without key/type/cardinality schema;
  included in fingerprint but absent from query filters/grouping. Different
  dimension slices can be aggregated together and double-count totals.
- **Uniqueness:** metric catalog is unique by workspace/provider/key. Recreating
  an existing key returns the old definition without comparing contracts. Source
  record ID is indexed, not unique. No natural sample uniqueness exists; missing
  idempotency key permits duplicates, including same target/time.
- **Replay/corrections:** keyed replay is optional and provider-scoped, not
  metric-scoped. Fingerprint includes mutable operational metadata. There is no
  correction/supersession API, revision relationship or current-revision query.
  Another key creates another counted sample; the same key with changed content
  conflicts. Latest ordering is `observed_at`, then `created_at`, then UUID.
- **Read limits:** ordinary lists cap at 500. Non-SQL reporting fetches at most
  10,000 observations without a public truncation indication; numeric SQL paths
  use the full selection. Large mixed/non-numeric reports can therefore be partial.

## Ranked security and data-integrity gaps

Severity reflects impact on reliable multi-tenant ingestion, not an assertion of
an exploitable external vulnerability. No critical issue was demonstrated.

| Rank | Severity                   | Finding and evidence                                                                                                                                                                                                                                                                                 | Minimal response                                                                                                                                                                        |
| ---- | -------------------------- | ---------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------- | --------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------- |
| 1    | High                       | Analytics foreign keys are not tenant-composite and metric/provider equality is unenforced (`models.py:3578–3780`, original migration). Raw/bypassing writers can persist inconsistent references that relationship loading trusts.                                                                  | Audit existing rows; add tenant/provider-consistency constraints and target validation. Require them for new worker writes.                                                             |
| 2    | High                       | Replay is a SELECT followed by INSERT/flush (`analytics_service.py:941–1013`, repository `:249–277`). Unique index prevents duplicate keyed rows but concurrent losers have no conflict recovery; bulk/provider/metric creation has the same race pattern. Legacy null fingerprints skip comparison. | Conflict-safe insert/savepoint and readback; canonical legacy replay comparison; test concurrent identical/different writes and whole-batch rollback in PostgreSQL.                     |
| 3    | High for ingestion         | No canonical sample identity or correction policy; mutable metadata/time offsets affect fingerprint; no period/dimensional semantics. Repeated counter snapshots can be summed or corrections double-counted.                                                                                        | Version metric contracts and canonical identity; keep operational lineage separate from measurement content; make revision-aware reads.                                                 |
| 4    | High for worker rollout    | `actor=None` bypass plus no analytics worker principal/lease boundary; public ingestion commits before a caller can atomically add lineage/checkpoints.                                                                                                                                              | Explicit worker authority and caller-owned transactional ingestion entry point, guarded by workspace/fence; keep existing HTTP behavior. This is not a demonstrated HTTP auth bypass.   |
| 5    | Medium                     | Source-policy enforcement is a provider-key check; generic metadata is accepted and returned to analytics readers. The analytics path does not require governed retention approval, and has no metadata secret/retention schema.                                                                     | Explicit approved source binding for automated ingestion; allowlisted metadata; preserve manual legacy behavior and YouTube denial. Never copy credentials/raw payloads into analytics. |
| 6    | Medium                     | Naive/offset time handling, session-dependent SQL dates and inconsistent interval conventions. Confirmed in-memory probes below.                                                                                                                                                                     | Aware UTC input/canonical hashing; explicit UTC buckets and half-open contract periods with a compatibility path for old list APIs.                                                     |
| 7    | Medium                     | SSE membership is broader than analytics capability; target/actor metadata is observable to other active members.                                                                                                                                                                                    | Define intended metadata visibility; filter capability-restricted events or emit minimal invalidation envelopes. Recheck access on reconnect/revocation.                                |
| 8    | Medium                     | Canonical target conflicts are silently overwritten; irrelevant child IDs can persist; raw SQL permits multiple typed values and orphan child references.                                                                                                                                            | Reject contradictory references; separate contextual artist/campaign links from the canonical target; add shape checks and deletion policy.                                             |
| 9    | Medium                     | Large nonnumeric/mixed reports silently use the first 10,000 observations.                                                                                                                                                                                                                           | Return an explicit truncation/error or implement bounded SQL-equivalent semantics before depending on such reports.                                                                     |
| 10   | Medium / verification debt | An existing PostgreSQL governance full-chain test has a stale Alembic harness and fails; the separate guarded full-chain/scouting test passes. Analytics tests themselves use SQLite fixtures.                                                                                                       | Repair the governance harness and establish PostgreSQL analytics acceptance coverage before accepting schema changes. This failure alone does not prove a broken migration.             |

## Proposed observation identity and correction policy

This is a proposal, not current behavior.

1. Give each opted-in metric an immutable contract version: provider metric key,
   value type/scale, canonical unit, measurement kind (`snapshot`, `interval`,
   `event`), legal aggregations, allowed target types, dimensions schema and
   period/timezone rules. A semantic change creates a new version/definition;
   the old definition must remain interpretable. Snapshots default to `latest`,
   interval counts may sum only over disjoint periods with matching dimensions;
   rates require an explicit policy. Do not add derived-metric computation here.
2. Canonical sample identity is a versioned hash of workspace, provider,
   approved account/connection binding when applicable, metric-contract identity,
   resolved target tuple (including campaign parent for children), measurement
   instant **or** half-open period, and canonical dimensions. For event metrics,
   include the provider's immutable event ID. A source record ID for a revised
   periodic measurement belongs in provenance unless its contract defines the
   logical sample. Do not include value, retry/run ID, collection timestamp,
   credential reference, or transport cursor in identity.
3. Normalize aware timestamps to UTC, decimal values to the declared scale,
   object key ordering and dimension types before hashing. Keep absent versus
   explicit dimension values distinct unless the contract equates them. Include
   a hash/contract version. Never use provider names alone to join identities.
4. Separate sample identity, immutable content hash and delivery idempotency key.
   Unchanged content for an existing sample returns the same revision without
   another event. The same delivery key with changed normalized content returns 409. A new delivery key is not permission to silently overwrite a sample.
5. Corrections require an explicit correction operation or a trusted provider
   revision identifier. Append an immutable revision pointing to the previous
   revision; store attributable reason/source update time and lineage. Enforce
   one current revision per sample under lock/CAS. Same correction replay reuses
   the revision; concurrent competing corrections conflict. Default reads,
   latest and aggregates select current revisions; history remains inspectable.
   A retraction is an explicit revision/tombstone, never a zero or hidden delete.
6. Preserve existing provider-scoped idempotency keys for legacy calls. Null
   legacy fingerprints need reconstructed comparison from stored normalized
   fields; do not bless an arbitrary replay by writing its hash to the old row.
   Use a versioned canonicalizer to avoid changing the meaning of old hashes.

## Minimal next changes and migration compatibility

### Step 2: metric contracts and storage integrity

- Extend the existing definition/observation models and Pydantic/service contracts;
  do not add replacement providers/metrics/observations tables. Initially opt new
  definitions into contract version 1; classify old definitions as legacy/unknown.
  Reject same-key incompatible catalog recreation and unsupported aggregations.
- Add canonical UTC/period/dimension/value validation, target consistency, explicit
  identity/content-hash versions, and correction linkage/current revision rules.
  Keep existing response fields and Decimal-as-string serialization; additions
  should be optional for legacy consumers. Preserve existing 201/200/409 behavior
  and structured bulk errors unless a versioned API explicitly changes them.
- Add an internal caller-owned transaction operation shared with the HTTP wrappers;
  it must validate authority, return created/reused results and queue the existing
  outbox event without committing. HTTP wrappers still commit their full request.
- Correct race handling without removing the existing unique idempotency index.
  A conflicting insert must not leave a failed transaction or partial bulk writes.

### Step 3: bounded ingestion execution

- Reuse governed `CollectionRun` attempts, checkpoints, budgets and immutable
  provenance. Add only missing lease state (prefer a small run-linked lease
  sidecar) and an explicit workspace-scoped worker identity. Keep `job_id` opaque
  unless a real schedule model is introduced; then validate its ownership.
- Claim due work using database time and `SKIP LOCKED`; commit the lease before
  network I/O. Fetch one bounded provider page outside long-held DB locks. Before
  persisting, verify current source policy, mapping, workspace, owner, fence and
  lease expiry. One transaction writes observations, provenance, counters,
  checkpoint and realtime event. Advance a cursor only after durable success.
- Retry safe read failures with bounded attempts, elapsed budget, jitter and
  `Retry-After`; map research errors to governance's narrower safe error codes.
  Authentication/policy/invalid-data failures require intervention. Quota exhaustion
  follows an explicit reset policy. Recover expired work without changing sample
  identity or resetting budgets. Read durable results after uncertain commit
  acknowledgements; never assume rollback.
- Start with synthetic adapters only. No social publication objects, dashboard
  work, live integrations, revenue imports, derived insights or ML are required.

Migration sequence:

1. Repair the stale governance full-chain test harness and retain the passing
   guarded full-chain check. Source tree's latest revision is `202610270200`;
   inspect the actual target revision separately at rollout.
   Do not edit old migration files or assume a deployed database is current.
2. Add nullable/versioned fields and supporting indexes in new Alembic revisions.
   Inventory tenant mismatches, provider/metric mismatches, invalid targets, null
   fingerprints, units, ambiguous timestamps and candidate duplicate samples.
   Do not print credentials or arbitrary metadata in that inventory. Quarantine
   ambiguous records for review rather than invent periods, identities or merges.
3. Backfill only deterministic facts in bounded batches. Existing data lacks enough
   information to infer measurement kind, source account, period or verified artist
   identity universally. Do not deduplicate or change historical aggregate results
   automatically. Retain the original key/hash representation alongside new versions.
4. Add composite provider/workspace and metric/provider/workspace references using
   supporting unique keys. Enforce canonical target/value shape; child ownership
   still needs explicit service checks or narrow DB guards, not a new object
   registry. Validate existing rows before making constraints fully mandatory.
5. Enable new-contract writes, then correction-aware reads together behind a
   rollout flag. Do not expose revision rows to old aggregation code. Deploy the
   worker disabled, test lease/crash/replay behavior, then enable only an explicitly
   authorized workspace with synthetic data first.
6. Roll back by disabling new writes/worker and deploying compatible readers.
   Preserve run/provenance/revision history. Existing governance/quota migrations
   deliberately constrain downgrade; a destructive downgrade is not a rollback
   strategy. Test forward upgrades from populated pre-contract schema as well as
   fresh schema creation, including coexistence with old clients.

## Focused acceptance tests

### Step 2 acceptance

| Test               | Required result                                                                                                                                                                                                                                 |
| ------------------ | ----------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------- |
| Contract matrix    | Each supported type, numeric boundary/scale, unit, legal aggregation, target and dimension shape accepted/rejected consistently at HTTP/service/DB boundaries; missing distinct from zero; no silent extra-value loss for new contracts.        |
| Catalog conflict   | Same definition returns existing; incompatible type/unit/period/dimension contract under same key returns conflict; concurrent provider/metric creation does not return 500.                                                                    |
| UTC and periods    | Naive dates rejected for new contracts; equivalent offsets produce identical identity; DST/UTC day boundary identical in SQL and Python under non-UTC DB timezone; adjacent half-open periods do not overlap.                                   |
| Tenant matrix      | Two authorized workspaces and an unauthorized actor; foreign provider, connection, metric, artist, campaign, goal, milestone, content, run and correction IDs rejected. Raw SQL cannot bind metric/provider/observation across tenants.         |
| Replay concurrency | PostgreSQL concurrent identical keys yield exactly one row/event and created/reused outcomes; changed content yields deterministic conflict; legacy-null fingerprint compares stored content; metadata-only retry does not invent a new sample. |
| Bulk atomicity     | Any validation, unique-conflict, lineage or event failure leaves no partial page/checkpoint; a replay-only batch emits no event; bounded payload/item limits enforced in worker path too.                                                       |
| Corrections        | Repeated correction reused; competing revision rejected; immutable old value preserved; latest/sum/count select current revision exactly once; unrelated workspaces' caches untouched.                                                          |
| Compatibility      | Upgrade populated legacy schema; old API payloads/keys/statuses/serialization retained; revision rows hidden from legacy readers; no guessed backfill of periods or identities.                                                                 |

### Step 3 acceptance

| Test                   | Required result                                                                                                                                                                                                                           |
| ---------------------- | ----------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------- |
| Workload authority     | Bad OIDC audience/issuer/subject, ordinary user token, missing principal and wrong workspace cannot claim or ingest; request body cannot override deployment scope; disabled worker performs no work.                                     |
| Claims/fencing         | Two PostgreSQL workers claim a due run once; fresh lease cannot be stolen; expired claim recoverable; old fence cannot commit data/checkpoint/event; database time controls expiry after lock waits.                                      |
| Crash boundaries       | Crash before fetch, after fetch, before commit, after commit/lost acknowledgement and between pages; recovery yields no lost or duplicated sample, provenance or checkpoint.                                                              |
| Retry policy           | Safe transient failures respect persisted budget and provider delay across restarts; auth/policy/invalid-data stop; delayed run cannot start early; cancellation/revocation prevents later commits.                                       |
| Identity/provenance    | Mismatched provider context/subject/version or unresolved candidate rejected before writes; explicit same-workspace artist mapping required; provenance output references actual committed observation; YouTube retention remains denied. |
| Transaction and bounds | Observation+lineage+checkpoint+outbox commit together; page/record/time/fan-out bounds hold; no token/raw cursor/raw payload in logs or returned errors; checkpoint cursor reference resolves only for its workspace.                     |
| Independence           | Ingestion succeeds with publishing execution disabled and creates no scheduling job/publication/content rows. Existing publishing/scheduling regression checks remain green.                                                              |

## Commands and observed outcomes

All commands below ran from the repository root. Test fixtures are synthetic.
No application behavior was changed to make checks pass. Results apply only to
the named selections; they are not full-repository coverage.

### Synthetic backend checks

```powershell
& .\apps\api\.venv\Scripts\python.exe -B apps/api/scripts/youtube_reliability_tests.py tests/test_analytics_service.py tests/test_analytics_api.py tests/test_research_providers.py tests/test_public_music_adapters.py tests/test_collection_runs.py tests/test_governance_authorization.py tests/test_governance_audit.py tests/test_scouting.py tests/test_scheduling_worker.py tests/test_publishing_worker.py tests/test_realtime.py -q -rs --tb=short --show-capture=no -p no:cacheprovider
```

Exit 0: **420 passed, 49 skipped, 47.39 seconds**. Of the skips, 39 are adapter
operations not declared by that provider; 10 require PostgreSQL. Analytics API
and service fixtures explicitly create SQLite engines; using a PostgreSQL-enabled
runner would not turn those analytics tests into PostgreSQL tests.

```powershell
& .\apps\api\.venv\Scripts\python.exe -B apps/api/scripts/youtube_reliability_tests.py tests/test_social_account_connections_api.py tests/test_authorization_service.py tests/test_authorization_guards.py tests/test_youtube_research_api.py tests/test_musicbrainz_research_api.py -q -rs --tb=short --show-capture=no -p no:cacheprovider
```

Exit 0: **77 passed, 27.63 seconds**. Provides additional connection ownership,
authorization and authorized research-route coverage; does not validate live
credentials, licensing or a real WorkOS session.

```powershell
& .\apps\api\.venv\Scripts\python.exe -B apps/api/scripts/youtube_reliability_tests.py tests/test_governance.py tests/test_youtube_reliability.py -q -rs --tb=short --show-capture=no -p no:cacheprovider
```

Exit 0: **23 passed, 2 skipped, 7.63 seconds**. Covers governance/provenance
behavior and YouTube cache/quota/retention safeguards. The two skips are the
PostgreSQL-specific governance variants; they were not rerun in this selection.

### Frontend analytics/realtime checks

```powershell
pnpm.cmd --filter @label-os/web exec vitest run src/lib/analytics.test.ts src/components/analytics/analytics-read-surface.test.tsx src/app/analytics/analytics-workspace.test.tsx src/app/workspace/analytics/analytics-configuration-panel.test.tsx src/lib/realtime/use-organization-realtime.test.tsx
```

Exit 0: **5 files, 79 tests passed, 54.28 seconds**. Mocked requests/component
tests cover cache invalidation; no browser or live SSE session was exercised.

### Disposable PostgreSQL checks

```powershell
& .\apps\api\.venv\Scripts\python.exe -B apps/api/scripts/invitation_postgres_tests.py 'C:/Program Files/PostgreSQL/17/bin' tests/test_governance_audit.py tests/test_collection_runs.py tests/test_scheduling_reliability_postgres.py tests/test_scheduling_processor_postgres.py tests/test_publishing_worker_postgres.py
```

The first attempt exited 1 before tests: sandbox `initdb` could not create its
restricted token/data directory (Windows errors 87/3). The identical command was
then allowed outside the sandbox. The runner verifies the new cluster's
database/user/data directory, blocks non-disposable SQLAlchemy targets, and stops
and removes its own cluster.

Exit 1: **102 passed, 1 failed, 155.41 seconds**. The existing
`test_governance_audit.py::test_postgres_governance_behavior_on_full_migration_chain`
calls `revision.module.upgrade()` inside `Operations.context` without an Alembic
`EnvironmentContext`. At `202610270100_youtube_quota.py:18`, `get_x_argument`
raises `NameError` because its environment proxy is not established. This is
pre-existing at the audited revision (no source/test edits), and prevents that
specific governance-on-full-chain exercise. It is not a new analytics regression
or proof that a normal approved migration fails. No repair was made in this audit.

To distinguish that harness failure from migration failure, ran the existing
test that explicitly supplies the quota migration opt-in on a disposable target:

```powershell
& .\apps\api\.venv\Scripts\python.exe -B apps/api/scripts/invitation_postgres_tests.py 'C:/Program Files/PostgreSQL/17/bin' tests/test_scouting.py::test_migrations_and_quota_postgres tests/test_scouting.py::test_concurrent_save_postgres
```

Exit 0: **2 passed, 3.19 seconds**. This test executes the complete migration
upgrade chain with explicit test opt-in, checks scouting schema and shared quota
contention; the second checks 12-way candidate-source deduplication. This does not
replace the failed governance behavior exercise or missing analytics PostgreSQL
tests. The other PostgreSQL selection passed collection checkpoint/retry and
scheduling/publishing recovery/concurrency checks.

### Small in-memory semantic probes

```powershell
@'
from datetime import datetime
from uuid import uuid4
from labelos_api.api.v1.analytics import AnalyticsObservationCreateRequest
from labelos_api.services.analytics_service import _idempotency_fingerprint, _ensure_idempotency_match
from labelos_database.models import AnalyticsObservation
p = AnalyticsObservationCreateRequest(metric_definition_id=uuid4(),target_type='workspace',observed_at='2026-11-06T12:00:00',value_numeric=1)
print('naive_timestamp_accepted=', p.observed_at.tzinfo is None)
a=datetime.fromisoformat('2026-11-06T12:00:00+00:00')
b=datetime.fromisoformat('2026-11-06T04:00:00-08:00')
print('equal_instants=', a == b, 'equal_fingerprints=', _idempotency_fingerprint({'observed_at':a}) == _idempotency_fingerprint({'observed_at':b}))
_ensure_idempotency_match(AnalyticsObservation(idempotency_fingerprint=None), 'different-payload')
print('null_legacy_fingerprint_accepts_unchecked_replay=', True)
'@ | & .\apps\api\.venv\Scripts\python.exe -B -
```

Exit 0: `naive_timestamp_accepted=True`; `equal_instants=True` but
`equal_fingerprints=False`; `null_legacy_fingerprint_accepts_unchecked_replay=True`.
No persistence or network was used. These confirm the local validation/hash gaps;
they do not establish PostgreSQL concurrency behavior.

Missing coverage is distinct from failures: no existing analytics PostgreSQL race,
correction, canonical-period/dimension, atomic provenance/checkpoint, or ingestion
lease suite was found. Full build/lint/typecheck, production schema drift and live
integrations were not run for this document-only audit.

## Verdict

**Ready for Step 2: metric contract and identity hardening.** Existing analytics
storage, authorized API paths, ingestion/outbox and frontend invalidation are
implemented and exercised; the guarded full migration chain also executes on a
fresh PostgreSQL cluster. Extend those components rather than recreating them.

This is readiness to implement the scoped next step, not readiness to enable
automated ingestion. Step 2 acceptance must repair the stale governance test
harness and add PostgreSQL analytics tenant/concurrency/compatibility tests.
Worker rollout remains blocked on explicit worker authority, lease fencing,
atomic ingestion/lineage/checkpoints, approved source identity/retention bindings,
and the new metric/correction contracts. None of those gaps is certified by the
passing SQLite or frontend tests.


## Step 2 implementation addendum ? 2026-11-06

The original audit above is preserved as evidence at `7773075`. Step 2 began
with HEAD still at that revision and no tracked changes since it. See
[the implementation report](phase4-week1-step2.md) for the final contracts,
migrations, exact checks, intermediate failures, rollout order, and limits.

Resolved in Step 2:

- Repaired the governance full-chain harness with a proper Alembic environment
  and explicit disposable-test quota opt-in. A second pre-existing publishing
  harness had the same defect and now shares the repaired helper. Historical
  migrations and production safeguards were not modified.
- Added opt-in versioned semantics on the existing metric/observation stores;
  retained legacy version 0 without guessing metric meaning.
- Added canonical sample identity, measurement content hashes, strict typed
  grain/time/value validation, concurrency-safe registration/replay, and validated
  legacy-null fingerprint replay.
- Added attributable append-only corrections with expected revisions, safe
  identical replay, current-only readers, and an authorized history endpoint.
- Added composite workspace/provider references, target/value/history guards,
  sanitized migration preflight counts, and populated-schema upgrade tests.
- Added caller-owned ingestion/outbox transactions with explicit persisted
  authority; removed the analytics `actor=None` permission shortcut.
- Restricted analytics SSE metadata using existing capability/department checks,
  including reconnect/replay and permission revocation. YouTube retention denial
  remains in place.

Verification: the 380-case expanded disposable PostgreSQL/compatibility selection
had **379 passes and one pre-existing publishing harness failure**. After repairing
that harness, the affected PostgreSQL/contract selection had **25 passes** and
API/schema follow-up had **46 passes**, with no skips or remaining failures.
Frontend checks had **79 passes** across five files; TypeScript, API-wide Ruff,
changed-file Python formatting/AST checks, and `git diff --check` passed.
The broad 380-case selection was not repeated after its isolated harness fix;
its failed test and the affected contract/API tests were rerun. The report records
all intermediate failures separately rather than hiding them in the final counts.

Checkpoint A: **PASS**. Checkpoint B: **PASS**. Checkpoint C: **PASS**.
Checkpoint D: **PASS**. Checkpoint E: **PASS**.

**Ready for Step 3.** Explicitly deferred: authenticated worker principals,
leases/fencing, durable collection intent and retry sampling instants, approved
source/subject mappings, retention lifecycle, and atomic ingestion/lineage/
checkpoint composition. Dimensional rollups, interval allocation, legacy
semantic conversion/corrections, and delivery-key aliases remain unsupported
and fail explicitly where applicable. No worker, schedule, live provider call,
credential inspection, shared-database migration, or production deployment was
performed. Production inventory and rollout approval remain separate work.
