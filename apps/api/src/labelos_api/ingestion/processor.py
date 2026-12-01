"""PostgreSQL claims/fences and page transactions; private worker process only."""

import asyncio
import logging
from dataclasses import dataclass
from datetime import timedelta
from uuid import UUID, uuid4

from labelos_database.models import (
    AnalyticsConnection,
    AnalyticsIngestionAttempt,
    AnalyticsIngestionRecord,
    AnalyticsIngestionRun,
    OrganizationMembership,
)
from pydantic import ValidationError
from sqlalchemy import and_, or_, select

from labelos_api.ingestion.adapters import (
    CollectionIntent,
    FixtureDisabled,
    IngestionPage,
    RejectedMeasurement,
    adapter_for,
)
from labelos_api.repositories.publication_leases import database_now
from labelos_api.research.errors import normalize_failure
from labelos_api.services import analytics_ingestion as runs
from labelos_api.services import analytics_service as observations

logger = logging.getLogger(__name__)


class ClaimLost(RuntimeError):
    pass


@dataclass(frozen=True)
class Claim:
    workspace_id: UUID
    run_id: UUID
    owner_id: UUID
    fence: int
    budget_exhausted: bool = False


class IngestionProcessor:
    def __init__(self, sessions, *, settings, workspace_id, owner_id=None):
        if not isinstance(workspace_id, UUID) or not workspace_id.int:
            raise ValueError("worker_workspace_required")
        self.sessions, self.settings, self.workspace_id = (
            sessions,
            settings,
            workspace_id,
        )
        self.owner_id = owner_id or uuid4()
        self.lease = timedelta(seconds=settings.analytics_worker_lease_seconds)

    def _enabled(self):
        if not self.settings.analytics_execution_enabled:
            raise runs.IngestionError("execution_disabled")
        if self.settings.analytics_worker_provider == "youtube":
            from labelos_api.services.youtube_ingestion import require_youtube

            require_youtube(self.settings)
            return
        from labelos_api.ingestion.adapters import require_fixtures

        require_fixtures(self.settings)

    async def claim_next(self):
        self._enabled()
        async with self.sessions.begin() as session:
            if session.bind.dialect.name != "postgresql":
                raise RuntimeError("ingestion_requires_postgresql")
            now = await database_now(session)
            row = await session.scalar(
                select(AnalyticsIngestionRun)
                .where(
                    AnalyticsIngestionRun.organization_id == self.workspace_id,
                    AnalyticsIngestionRun.connection_id.in_(
                        select(AnalyticsConnection.id).where(
                            AnalyticsConnection.adapter_key
                            == (
                                "youtube-public-v1"
                                if self.settings.analytics_worker_provider == "youtube"
                                else "fixture-analytics-v1"
                            )
                        )
                    ),
                    or_(
                        and_(
                            AnalyticsIngestionRun.status == "queued",
                            AnalyticsIngestionRun.next_attempt_at <= now,
                        ),
                        and_(
                            AnalyticsIngestionRun.status == "running",
                            AnalyticsIngestionRun.lease_expires_at <= now,
                        ),
                    ),
                )
                .order_by(
                    AnalyticsIngestionRun.next_attempt_at, AnalyticsIngestionRun.id
                )
                .with_for_update(skip_locked=True)
                .limit(1)
            )
            if row is None:
                return None
            now = await database_now(session)
            if row.status == "running":
                await runs.close_attempt(session, row, "interrupted", "lease_expired")
            budget_exhausted = not row.exhausted and (
                row.attempts >= 3 or now - row.created_at >= timedelta(hours=1)
            )
            row.status, row.owner_id = "running", self.owner_id
            row.fencing_token += 1
            row.lease_expires_at = now + self.lease
            row.started_at = row.started_at or now
            row.error_code = None
            if row.attempts < 3:
                row.attempts += 1
                session.add(
                    AnalyticsIngestionAttempt(
                        run_id=row.id,
                        number=row.attempts,
                        started_at=now,
                    )
                )
            await session.flush()
            return Claim(
                self.workspace_id,
                row.id,
                self.owner_id,
                row.fencing_token,
                budget_exhausted,
            )

    async def _owned(self, session, claim):
        if claim.workspace_id != self.workspace_id or claim.owner_id != self.owner_id:
            raise ClaimLost("claim_scope_mismatch")
        row = await session.scalar(
            select(AnalyticsIngestionRun)
            .where(
                AnalyticsIngestionRun.id == claim.run_id,
                AnalyticsIngestionRun.organization_id == self.workspace_id,
            )
            .with_for_update()
            .execution_options(populate_existing=True)
        )
        if (
            row is None
            or row.status != "running"
            or row.owner_id != claim.owner_id
            or row.fencing_token != claim.fence
            or row.lease_expires_at is None
            or row.lease_expires_at <= await database_now(session)
        ):
            raise ClaimLost("lease_lost")
        return row

    async def _authorized_source(self, session, row):
        self._enabled()
        # Serialize the common membership revocation path with a committing page.
        # The shared authorization service also resolves current roles/departments.
        await session.scalars(
            select(OrganizationMembership)
            .where(
                OrganizationMembership.organization_id == self.workspace_id,
                OrganizationMembership.user_id == row.requested_by_id,
            )
            .with_for_update(read=True)
        )
        await runs.authorize(session, self.workspace_id, row.requested_by_id)
        source = await runs.connection(
            session, self.workspace_id, row.connection_id, lock=True
        )
        await runs.validate_connection(
            session, self.workspace_id, source, self.settings
        )
        if source.adapter_key == "youtube-public-v1":
            from labelos_api.services.youtube_ingestion import (
                binding_context,
                start_collection,
            )

            _, gov, _ = await binding_context(
                session, self.workspace_id, source, row.requested_by_id, self.settings
            )
            await start_collection(session, row, gov)
        return source

    async def read_intent(self, claim):
        async with self.sessions.begin() as session:
            row = await self._owned(session, claim)
            source = await self._authorized_source(session, row)
            await self._owned(session, claim)
            if claim.budget_exhausted:
                raise runs.IngestionError("retry_budget_exhausted")
            row.lease_expires_at = await database_now(session) + self.lease
            intent = CollectionIntent(
                workspace_id=self.workspace_id,
                provider_id=source.provider_id,
                source_binding=source.source_binding,
                metric_definition_id=source.metric_definition_id,
                sampled_at=row.sampled_at,
                checkpoint=row.checkpoint,
                scenario=row.scenario,
                attempt=row.attempts,
            )
            return intent, source.adapter_key, row.exhausted

    async def _write_record(self, session, row, source, record):
        if isinstance(record, RejectedMeasurement):
            return "rejected", None, record.code
        # A snapshot adapter must use the persisted sampling instant on retries.
        if record.observed_at != row.sampled_at:
            return "rejected", None, "measurement_time_mismatch"
        payload = observations.AnalyticsObservationCreate(
            metric_definition_id=source.metric_definition_id,
            source_binding=source.source_binding,
            target_type=source.target_type,
            target_id=source.target_id,
            **record.model_dump(),
            metadata={
                "synthetic": source.adapter_key != "youtube-public-v1",
                "adapter": source.adapter_key,
            }
            | session.info.get("youtube_ingestion_metadata", {}),
        )
        try:
            async with session.begin_nested():
                # Reuse the metric contract's canonicalization and current-sample lock.
                _, values, _ = await observations._prepare_observation(
                    session, self.workspace_id, payload
                )
                current = await observations._find_sample(
                    session, self.workspace_id, values["sample_key"], lock=True
                )
                if current and current.content_hash != values["content_hash"]:
                    if row.expected_revision is None:
                        return "rejected", None, "correction_required"
                    result = await observations.correct_observation_uncommitted(
                        session,
                        self.workspace_id,
                        current.id,
                        expected_revision=row.expected_revision,
                        reason="Explicitly approved ingestion correction",
                        idempotency_key=f"ingestion:{row.id}:{values['sample_key']}",
                        replacement=payload,
                        actor=row.requested_by_id,
                    )
                    return (
                        "updated" if result.created else "skipped",
                        result.observation.id,
                        None,
                    )
                result = await observations.ingest_observations_uncommitted(
                    session, self.workspace_id, [payload], actor=row.requested_by_id
                )
                return (
                    "inserted" if result.created_count else "skipped",
                    result.results[0].observation.id,
                    None,
                )
        except observations.AnalyticsAuthorizationError:
            raise runs.IngestionError("authorization_denied", 403) from None
        except observations.AnalyticsIdempotencyConflictError:
            return "rejected", None, "correction_conflict"
        except observations.AnalyticsServiceError:
            return "rejected", None, "invalid_observation"

    async def commit_page(self, claim, intent, page):
        page = IngestionPage.model_validate(page)
        if (
            page.provider_id != intent.provider_id
            or page.source_binding != intent.source_binding
        ):
            raise runs.IngestionError("adapter_identity_mismatch")
        if (
            page.next_checkpoint is not None
            and page.next_checkpoint == intent.checkpoint
        ):
            raise runs.IngestionError("checkpoint_not_advancing")
        async with self.sessions.begin() as session:
            row = await self._owned(session, claim)
            source = await self._authorized_source(session, row)
            if (
                intent.workspace_id != self.workspace_id
                or intent.provider_id != source.provider_id
                or intent.source_binding != source.source_binding
                or intent.metric_definition_id != source.metric_definition_id
                or intent.sampled_at != row.sampled_at
            ):
                raise runs.IngestionError("adapter_identity_mismatch")
            if row.exhausted or row.checkpoint != intent.checkpoint:
                raise ClaimLost("page_already_committed")
            if row.pages >= 10 or (row.pages == 9 and page.next_checkpoint is not None):
                raise runs.IngestionError("page_budget_exhausted")
            if source.adapter_key == "youtube-public-v1":
                if page.next_checkpoint is not None or row.pages != 0:
                    raise runs.IngestionError("youtube_pagination_not_supported")
                session.info["youtube_ingestion_scope"] = (
                    source.metric_definition_id,
                    source.source_binding,
                )
                from labelos_api.services.youtube_ingestion import binding_context

                binding, _, _ = await binding_context(
                    session,
                    self.workspace_id,
                    source,
                    row.requested_by_id,
                    self.settings,
                )
                if page.collected_at is None or page.collected_at > await database_now(
                    session
                ) + timedelta(seconds=60):
                    raise runs.IngestionError("collection_time_invalid")
                session.info["youtube_ingestion_metadata"] = {
                    "attribution": "YouTube",
                    "collected_at": page.collected_at.isoformat(),
                    "expires_at": min(
                        row.sampled_at + timedelta(days=29), binding.expires_at
                    ).isoformat(),
                    "usage": "public_counters_no_derived_metrics",
                }
            for position, record in enumerate(page.records):
                outcome, observation_id, error = await self._write_record(
                    session, row, source, record
                )
                setattr(row, outcome, getattr(row, outcome) + 1)
                if (
                    source.adapter_key == "youtube-public-v1"
                    and observation_id is not None
                ):
                    from labelos_api.services.youtube_ingestion import retain_and_link

                    await retain_and_link(
                        session,
                        row,
                        source,
                        observation_id,
                        page.collected_at,
                        self.settings,
                    )
                session.add(
                    AnalyticsIngestionRecord(
                        run_id=row.id,
                        organization_id=self.workspace_id,
                        page=row.pages,
                        position=position,
                        observation_id=observation_id,
                        outcome=outcome,
                        error_code=error,
                    )
                )
            row.pages += 1
            row.checkpoint, row.exhausted = (
                page.next_checkpoint,
                page.next_checkpoint is None,
            )
            # Observations, receipts, counters, outbox and checkpoint share commit.
            await session.flush()
            await self._owned(
                session, claim
            )  # DB wall time AFTER all lock waits/writes.

    async def complete(self, claim):
        async with self.sessions.begin() as session:
            row = await self._owned(session, claim)
            await self._authorized_source(session, row)
            if not row.exhausted:
                raise runs.IngestionError("incomplete_checkpoint")
            status = "succeeded"
            if row.rejected:
                status = (
                    "partially_completed"
                    if row.inserted + row.updated + row.skipped
                    else "failed"
                )
            deadline = row.lease_expires_at
            await runs.finish(
                session, row, status, "records_rejected" if row.rejected else None
            )
            await session.flush()
            if deadline <= await database_now(session):
                raise ClaimLost("lease_lost")
            return status

    async def fail(self, claim, code, *, retryable=False, retry_after=0):
        async with self.sessions.begin() as session:
            row = await self._owned(session, claim)
            deadline = row.lease_expires_at
            now = await database_now(session)
            delay = max(5 * 2 ** (row.attempts - 1) + row.id.int % 3, retry_after or 0)
            if (
                retryable
                and row.attempts < 3
                and now + timedelta(seconds=delay) < row.created_at + timedelta(hours=1)
            ):
                await runs.close_attempt(session, row, "retryable_failure", code)
                row.status, row.error_code = "queued", code
                row.next_attempt_at = now + timedelta(seconds=delay)
                row.owner_id = row.lease_expires_at = None
            else:
                await runs.finish(session, row, "failed", code)
            await session.flush()
            if deadline <= await database_now(session):
                raise ClaimLost("lease_lost")
            return row.status

    async def unavailable_channel(self, claim):
        """A channel confirmed unavailable cannot leave usable stale provider data."""
        from labelos_api.services.analytics_retention import purge_workspace

        async with self.sessions.begin() as session:
            row = await self._owned(session, claim)
            deadline = row.lease_expires_at
            source = await runs.connection(
                session, self.workspace_id, row.connection_id, lock=True
            )
            source.state = "revoked"
            await session.flush()
            await purge_workspace(session, self.workspace_id)
            await runs.finish(session, row, "failed", "data_unavailable")
            await session.flush()
            if deadline <= await database_now(session):
                raise ClaimLost("lease_lost")
            return "failed"

    async def process_claim(self, claim, *, after_batch=None):
        try:
            for _ in range(11):
                intent, key, exhausted = await self.read_intent(claim)
                if exhausted:
                    return await self.complete(claim)
                try:
                    async with asyncio.timeout(min(10, self.lease.total_seconds() / 2)):
                        if key == "youtube-public-v1":
                            from labelos_api.services.youtube_ingestion import (
                                build_adapter,
                            )

                            adapter = await build_adapter(
                                self.sessions, self.settings, claim, intent
                            )
                        else:
                            adapter = adapter_for(self.settings, key)
                        page = await adapter.fetch_page(intent)
                except runs.IngestionError:
                    raise
                except Exception as error:
                    failure = normalize_failure(error)
                    if (
                        key == "youtube-public-v1"
                        and failure.code.value == "data_unavailable"
                    ):
                        return await self.unavailable_channel(claim)
                    return await self.fail(
                        claim,
                        failure.code.value,
                        retryable=failure.retryable,
                        retry_after=failure.retry_after_seconds,
                    )
                await self.commit_page(claim, intent, page)
                if after_batch:
                    await after_batch(
                        claim
                    )  # Fault-injection boundary, outside commit.
            raise runs.IngestionError("page_budget_exhausted")
        except (runs.IngestionError, FixtureDisabled, ValidationError) as error:
            code = (
                "malformed_data" if isinstance(error, ValidationError) else str(error)
            )
            try:
                return await self.fail(claim, code)
            except ClaimLost:
                return "claim_lost"
        except ClaimLost:
            return "claim_lost"
        except Exception:
            # Uncertain DB commit acknowledgements are read back after lease expiry.
            # Do not reset checkpoints or turn infrastructure errors into success.
            return "interrupted"

    async def run(self):
        outcomes = []
        for _ in range(self.settings.analytics_worker_batch_size):
            claim = await self.claim_next()
            if claim is None:
                break
            outcome = await self.process_claim(claim)
            async with self.sessions() as session:
                row = await session.get(AnalyticsIngestionRun, claim.run_id)
                error_code = row.error_code or {
                    "interrupted": "commit_uncertain",
                    "claim_lost": "lease_lost",
                }.get(outcome)
            logger.info(
                "analytics_ingestion_outcome",
                extra={
                    "run_id": str(claim.run_id),
                    "workspace_id": str(self.workspace_id),
                    "outcome": outcome,
                    "failure_category": error_code,
                },
            )
            outcomes.append(
                {
                    "run_id": str(claim.run_id),
                    "outcome": outcome,
                    "failure_category": error_code,
                }
            )
        return outcomes
