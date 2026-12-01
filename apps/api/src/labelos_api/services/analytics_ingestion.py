"""Authorized ingestion intent and narrow, credential-free source bindings."""

from datetime import datetime
from typing import Literal
from uuid import UUID, uuid5

from labelos_database.models import (
    AnalyticsConnection,
    AnalyticsIngestionAttempt,
    AnalyticsIngestionRun,
)
from pydantic import AwareDatetime, BaseModel, ConfigDict, Field
from sqlalchemy import select
from sqlalchemy.exc import IntegrityError

from labelos_api.authorization import Capability
from labelos_api.ingestion.adapters import FIXTURE_KEY, Scenario, require_fixtures
from labelos_api.repositories import analytics
from labelos_api.repositories.publication_leases import database_now
from labelos_api.services import analytics_service as observations
from labelos_api.services.metric_contracts import canonical_hash, utc

TERMINAL = {"succeeded", "partially_completed", "failed", "cancelled"}


class IngestionError(ValueError):
    def __init__(self, code, status=400):
        self.code, self.status = code, status
        super().__init__(code)


class TriggerRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")
    connection_id: UUID
    request_key: str = Field(
        min_length=1, max_length=160, pattern=r"^[A-Za-z0-9_.:-]+$"
    )
    sampled_at: AwareDatetime
    scenario: Scenario = "success"
    expected_revision: int | None = Field(default=None, ge=1, strict=True)


class FixtureConnectionRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")
    target_type: Literal["workspace", "artist_profile", "campaign"] = "workspace"
    target_id: UUID


async def authorize(session, workspace_id, actor, *, write=True):
    try:
        await observations._require_capability(
            session,
            actor=actor,
            workspace_id=workspace_id,
            capability=(
                Capability.analytics_create if write else Capability.analytics_view
            ),
        )
    except observations.AnalyticsAuthorizationError:
        raise IngestionError("authorization_denied", 403) from None


async def connection(session, workspace_id, connection_id, *, lock=False):
    statement = select(AnalyticsConnection).where(
        AnalyticsConnection.id == connection_id,
        AnalyticsConnection.organization_id == workspace_id,
    )
    if lock:
        statement = statement.with_for_update()
    row = await session.scalar(statement.execution_options(populate_existing=True))
    if row is None:
        raise IngestionError("connection_not_found", 404)
    return row


async def validate_connection(session, workspace_id, row, settings):
    if row.adapter_key == "youtube-public-v1":
        from labelos_api.services.youtube_ingestion import require_youtube

        require_youtube(settings)
    else:
        require_fixtures(settings)
    if row.state != "active":
        raise IngestionError("connection_inactive", 409)
    metric = await analytics.get_metric_definition(
        session, workspace_id, row.metric_definition_id
    )
    if (
        metric is None
        or metric.provider_id != row.provider_id
        or metric.contract_version != 1
        or (
            row.adapter_key == FIXTURE_KEY
            and (
                metric.provider.key != FIXTURE_KEY
                or metric.provider.provider_type != "fixture"
                or row.source_binding != f"fixture:{row.id}"
            )
        )
        or (
            row.adapter_key == "youtube-public-v1"
            and (
                metric.provider.key != "youtube"
                or row.source_binding != f"youtube:{row.id}"
                or metric.key
                not in {
                    "youtube.channel.views",
                    "youtube.channel.subscribers",
                    "youtube.channel.videos",
                }
            )
        )
        or row.adapter_key not in {FIXTURE_KEY, "youtube-public-v1"}
    ):
        raise IngestionError("source_binding_invalid")
    try:
        values = observations._target_values(
            observations.AnalyticsObservationCreate(
                metric_definition_id=metric.id,
                observed_at=datetime.min,
                target_type=row.target_type,
                target_id=row.target_id,
            )
        )
        if row.target_type == "workspace" and row.target_id != workspace_id:
            raise IngestionError("target_invalid")
        await observations._validate_target_scope(session, workspace_id, values)
    except observations.AnalyticsServiceError:
        raise IngestionError("target_invalid") from None
    return metric


async def create_fixture_connection(session, workspace_id, payload, *, actor, settings):
    await authorize(session, workspace_id, actor)
    require_fixtures(settings)
    # Validate mapping before the existing catalog convenience operation commits.
    target = observations.AnalyticsObservationCreate(
        metric_definition_id=UUID(int=0),
        observed_at=datetime.min,
        target_type=payload.target_type,
        target_id=payload.target_id,
    )
    if payload.target_type == "workspace" and payload.target_id != workspace_id:
        raise IngestionError("target_invalid")
    try:
        await observations._validate_target_scope(
            session, workspace_id, observations._target_values(target)
        )
    except observations.AnalyticsServiceError:
        raise IngestionError("target_invalid") from None
    definition = await observations.create_metric_definition(
        session,
        workspace_id,
        observations.AnalyticsMetricDefinitionCreate(
            key="synthetic_count",
            display_name="Fixture synthetic count (not provider data)",
            provider=observations.AnalyticsProviderRef(
                key=FIXTURE_KEY,
                display_name="Synthetic analytics fixture",
                provider_type="fixture",
            ),
            value_type="integer",
            default_unit="count",
            aggregation="latest",
            contract_version=1,
            contract={
                "measurement_kind": "snapshot",
                "canonical_unit": "count",
                "precision": 0,
                "allowed_target_types": ["workspace", "artist_profile", "campaign"],
                "aggregations": ["latest", "max"],
                "dimensions": {
                    "fixture_record": {
                        "value_type": "string",
                        "allowed_values": ["sample", "sample-0", "sample-1"],
                    }
                },
                "dimensional_grain": ["fixture_record"],
            },
        ),
        actor=actor,
    )
    identifier = uuid5(
        workspace_id, f"{FIXTURE_KEY}:{payload.target_type}:{payload.target_id}"
    )
    row = await session.get(AnalyticsConnection, identifier)
    if row is None:
        try:
            async with session.begin_nested():
                row = AnalyticsConnection(
                    id=identifier,
                    organization_id=workspace_id,
                    provider_id=definition.provider_id,
                    metric_definition_id=definition.id,
                    source_binding=f"fixture:{identifier}",
                    adapter_key=FIXTURE_KEY,
                    target_type=payload.target_type,
                    target_id=payload.target_id,
                    state="active",
                )
                session.add(row)
                await session.flush()
        except IntegrityError:
            row = await session.get(AnalyticsConnection, identifier)
            if row is None:
                raise
    await session.commit()
    return row


async def set_connection_state(session, workspace_id, connection_id, state, *, actor):
    await authorize(session, workspace_id, actor)
    row = await connection(session, workspace_id, connection_id, lock=True)
    if state not in {"active", "disabled", "revoked"}:
        raise IngestionError("invalid_state")
    if row.state == "revoked" and state != "revoked":
        raise IngestionError("connection_revoked", 409)
    row.state = state
    if state == "revoked" and row.adapter_key == "youtube-public-v1":
        from labelos_api.services.analytics_retention import purge_workspace

        await session.flush()
        await purge_workspace(session, workspace_id)
    await session.commit()
    return row


async def trigger(session, workspace_id, payload, *, actor, settings):
    await authorize(session, workspace_id, actor)
    # This lock also serializes state changes with trigger validation.
    source = await connection(session, workspace_id, payload.connection_id, lock=True)
    await validate_connection(session, workspace_id, source, settings)
    if (source.adapter_key == "youtube-public-v1") != (payload.scenario == "provider"):
        raise IngestionError("scenario_provider_mismatch")
    if source.adapter_key == "youtube-public-v1":
        from labelos_api.services.youtube_ingestion import binding_context

        await binding_context(session, workspace_id, source, actor, settings)
    fingerprint = canonical_hash(
        payload.model_dump() | {"sampled_at": utc(payload.sampled_at)}
    )
    statement = select(AnalyticsIngestionRun).where(
        AnalyticsIngestionRun.organization_id == workspace_id,
        AnalyticsIngestionRun.request_key == payload.request_key,
    )
    row = await session.scalar(statement)
    created = row is None
    if row is None:
        user = observations._realtime_actor(actor)
        user_id = actor if isinstance(actor, UUID) else getattr(user, "id", None)
        if user_id is None:
            raise IngestionError("authorization_denied", 403)
        try:
            async with session.begin_nested():
                row = AnalyticsIngestionRun(
                    organization_id=workspace_id,
                    connection_id=source.id,
                    requested_by_id=user_id,
                    request_key=payload.request_key,
                    request_hash=fingerprint,
                    sampled_at=utc(payload.sampled_at),
                    scenario=payload.scenario,
                    expected_revision=payload.expected_revision,
                    next_attempt_at=await database_now(session),
                )
                session.add(row)
                await session.flush()
                if source.adapter_key == "youtube-public-v1":
                    from labelos_api.services.youtube_ingestion import attach_run

                    # Public counters have no historical sampling API. Reject a
                    # backdated/new future intent; exact delivery retries reuse it.
                    now = await database_now(session)
                    if abs((utc(payload.sampled_at) - now).total_seconds()) > 300:
                        raise IngestionError(
                            "sampling_instant_outside_collection_window"
                        )
                    await attach_run(session, source, row, settings)
        except IntegrityError:
            row = await session.scalar(statement)
            if row is None:
                raise
            created = False
    if row.request_hash != fingerprint:
        raise IngestionError("request_key_conflict", 409)
    await session.commit()
    return row, created


async def get_run(session, workspace_id, run_id, *, actor, write=False, lock=False):
    await authorize(session, workspace_id, actor, write=write)
    statement = select(AnalyticsIngestionRun).where(
        AnalyticsIngestionRun.organization_id == workspace_id,
        AnalyticsIngestionRun.id == run_id,
    )
    if lock:
        statement = statement.with_for_update()
    row = await session.scalar(statement.execution_options(populate_existing=True))
    if row is None:
        raise IngestionError("run_not_found", 404)
    return row


async def close_attempt(session, row, outcome, error_code=None):
    if row.attempts:
        attempt = await session.get(AnalyticsIngestionAttempt, (row.id, row.attempts))
        if attempt and attempt.completed_at is None:
            attempt.outcome, attempt.error_code = outcome, error_code
            attempt.completed_at = await database_now(session)


async def finish(session, row, status, error_code=None):
    await close_attempt(session, row, status, error_code)
    row.status, row.error_code = status, error_code
    row.completed_at = await database_now(session)
    row.owner_id = row.lease_expires_at = None
    from labelos_api.services.youtube_ingestion import finish_collection

    await finish_collection(session, row, status)


async def cancel(session, workspace_id, run_id, *, actor):
    row = await get_run(
        session, workspace_id, run_id, actor=actor, write=True, lock=True
    )
    if row.status not in TERMINAL:
        await finish(session, row, "cancelled", "cancelled")
    await session.commit()
    return row
