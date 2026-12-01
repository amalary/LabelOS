# Public YouTube counter ingestion policy proposal

Prepared 2026-11-06. **Implementation proposal; not an approval record.** The chosen
path is public channel counters with bounded retention. Owner-authorized YouTube
Analytics, revenue, audience data, derived metrics, and extended storage are outside
this implementation. No live API calls or new credentials were used to prepare it.

## Basis and decisions

The developer policies limit non-authorized API data storage to 30 days before
refresh or deletion. This implementation chooses deletion within **29 days**, or
the shorter approved dataset period, and never extends an existing sample's expiry.
This is a conservative engineering choice, not a certification of the application's
overall compliance. [YouTube developer policies](https://developers.google.com/youtube/terms/developer-policies).

No accepted amendment for derived metrics or extended storage is assumed. Sums,
scores, growth rates, and comparisons of YouTube counters are excluded.
[Additional policies](https://developers.google.com/youtube/terms/derived-metrics-policy).

The only metrics are the public channel view, subscriber and video counts returned
by `channels.list`. Subscriber counts may be rounded to three significant figures;
hidden or absent counts are unavailable, never zero. These are channel counters,
not owner-only Analytics reports or song/artist stream counts.
[Channel resource reference](https://developers.google.com/youtube/data/reference/rest/v3/channels).

## Storage inventory

| Data                                                                                        | Location                                            | Lifecycle                                                                                                                                                     |
| ------------------------------------------------------------------------------------------- | --------------------------------------------------- | ------------------------------------------------------------------------------------------------------------------------------------------------------------- |
| Channel ID and human-verified target mapping                                                | `analytics_youtube_bindings`, associated connection | Binding expires after the shorter of 29 days and the reviewed retention period. Channel ID erased on expiry or revocation; no channel hash retained.          |
| Selected counter, status, sampling time, collection time, source/target, correction history | Canonical observations plus retention sidecar       | All revisions deleted at the same bounded expiry. Reads hide expired/revoked samples even before cleanup. Replays do not refresh expiry.                      |
| Raw response, channel title, URLs, API key                                                  | Adapter request memory                              | Not persisted in observations, audit records or logs. No raw payload archive.                                                                                 |
| Run/attempt/receipt counts and sanitized failure categories                                 | Ingestion sidecar                                   | Content-free operational history. Deleted observation links are cleared. Request keys must be opaque application IDs, never channel IDs or URLs.              |
| Governance run, random raw-source reference and transform/output UUIDs                      | Existing governance/provenance graph                | Tombstones remain after output deletion, with no retained provider value, external identity or payload hash. Existing workspace retention still applies.      |
| DB backups, replicas, exports and browser copies                                            | Deployment-managed                                  | Must receive an approved bounded lifecycle and restore-before-read purge procedure before activation. Local code does not configure or certify these systems. |

The connection policy reference is an internal versioned review reference, not a
claim that Google accepted an amendment. API and worker must agree on it. The
connection also pins published, production-eligible, validated dataset
documentation. The worker rechecks latest documentation, dataset/version state,
requester capability, connection state and workspace binding before collecting and
committing. A new documentation revision stops further collection pending review.
Previously valid samples retain their original expiry; revoke connections when the
review requires immediate erasure.

`disabled` stops future collection. `revoked` permanently invalidates the connection,
hides retained outputs immediately and runs bounded physical cleanup. A confirmed
unavailable channel revokes the failing connection. For a deletion request spanning
multiple metrics/targets, revoke every applicable connection and drain cleanup.
Revocation does not invent consent or change another workspace's access.

## Required approval record before activation

The accountable product/policy owner must record:

- The approved application/use case, workspace, channels and verified local targets;
  the dated internal policy reference and reviewer identity.
- Published dataset documentation with a retention period of 1–29 days, no raw
  payload retention, owners, provenance, permitted usage and a deletion procedure.
- Terms, privacy disclosures, deletion request handling and YouTube attribution
  for any consumer that displays these observations. Existing UI authorization is
  not evidence that these policy requirements have been accepted.
- The retention job owner, monitoring, backlog drain limits, backup/export/cache
  inventory, deletion deadlines and restore verification.
- Credential project/secret ownership, quota budget and restricted workload IAM.

Do not copy synthetic test approvals or test policy references into a real workspace.
The feature flags remain false by default until these deployment facts are supplied.
