"""Reviewed, workspace-bound public counters and atomic governance composition."""

from datetime import timedelta
from typing import Literal
from uuid import UUID, uuid4

from labelos_database.models import (
    AnalyticsConnection,
    AnalyticsGovernedRun,
    AnalyticsObservationRetention,
    AnalyticsProvider,
    AnalyticsYouTubeBinding,
    CollectionRun,
    Dataset,
    DatasetDocumentation,
    DatasetVersion,
    GovernanceActivity,
)
from pydantic import BaseModel, ConfigDict, Field
from sqlalchemy import select

from labelos_api.governance import CollectionRunCreate, CollectionRunTransition
from labelos_api.ingestion.youtube import YOUTUBE_KEY, YouTubeIngestionAdapter
from labelos_api.provenance import (
    OutputRecord,
    RawRecordCreate,
    RecordTransformationCreate,
)
from labelos_api.repositories.publication_leases import database_now
from labelos_api.research.adapters.common import RequestGate
from labelos_api.research.adapters.youtube import CHANNEL_ID, YouTubeAdapter
from labelos_api.research.contracts import CollectionContext, ProviderConfiguration
from labelos_api.research.providers import ProviderClient
from labelos_api.research.youtube_quota import YouTubeQuota
from labelos_api.services import analytics_ingestion as runs
from labelos_api.services import analytics_service as observations
from labelos_api.services.credential_store import build_credential_store
from labelos_api.services.governance_service import GovernanceError, GovernanceService
from labelos_api.services.provenance_service import ProvenanceService

RETENTION_WINDOW = timedelta(days=29)


def require_reviewed_document(document):
    retention = document.document.get("retention", {})
    days = retention.get("derived_data_days")
    if document.state != "published" or type(days) is not int or not 1 <= days <= 29:
        raise runs.IngestionError("reviewed_bounded_retention_required", 403)


class YouTubeConnectionRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")
    documentation_id: UUID
    channel_id: str = Field(pattern=f"^{CHANNEL_ID}$")
    metric_key: Literal[
        "youtube.channel.views", "youtube.channel.subscribers", "youtube.channel.videos"
    ]
    target_type: Literal["workspace", "artist_profile", "campaign"]
    target_id: UUID
    mapping_verified: Literal[True]
    accepted_policy_ref: str = Field(min_length=1, max_length=160)


def require_youtube(settings):
    if (
        not settings.analytics_youtube_enabled
        or not settings.analytics_retention_enabled
        or not settings.analytics_youtube_policy_ref
    ):
        raise runs.IngestionError("youtube_ingestion_not_enabled", 403)


async def binding_context(session, workspace_id, source, actor, settings):
    require_youtube(settings)
    binding = await session.scalar(
        select(AnalyticsYouTubeBinding)
        .where(
            AnalyticsYouTubeBinding.connection_id == source.id,
            AnalyticsYouTubeBinding.organization_id == workspace_id,
        )
        .with_for_update()
    )
    now = await database_now(session)
    if (
        source.state != "active"
        or binding is None
        or binding.channel_id is None
        or binding.expires_at <= now
        or binding.policy_ref != settings.analytics_youtube_policy_ref
    ):
        raise runs.IngestionError("youtube_binding_inactive", 409)
    gov = GovernanceService(session, workspace_id, actor=actor)
    try:
        await gov.authorize(write=True)
        document = await gov._load(DatasetDocumentation, binding.documentation_id)
        require_reviewed_document(document)
        await gov._production_document(document)
        version = await gov._load(DatasetVersion, document.version_id, lock=True)
        dataset = await gov._load(Dataset, version.dataset_id)
        if version.state != "draft" or dataset.provider_id != source.provider_id:
            raise runs.IngestionError("youtube_governance_invalid")
    except GovernanceError:
        raise runs.IngestionError("youtube_governance_invalid", 403) from None
    return binding, gov, version


async def create_connection(session, workspace_id, payload, *, actor, settings):
    require_youtube(settings)
    await runs.authorize(session, workspace_id, actor)
    if payload.accepted_policy_ref != settings.analytics_youtube_policy_ref:
        raise runs.IngestionError("policy_acceptance_required", 403)
    gov = GovernanceService(session, workspace_id, actor=actor)
    try:
        await gov.authorize(write=True)
        document = await gov._load(DatasetDocumentation, payload.documentation_id)
        require_reviewed_document(document)
        await gov._production_document(document)
        version = await gov._load(DatasetVersion, document.version_id)
        dataset = await gov._load(Dataset, version.dataset_id)
        provider = await gov._load(AnalyticsProvider, dataset.provider_id)
        if provider.key != "youtube" or version.state != "draft":
            raise runs.IngestionError("youtube_governance_invalid")
    except GovernanceError:
        raise runs.IngestionError("youtube_governance_invalid", 403) from None
    target = observations.AnalyticsObservationCreate(
        metric_definition_id=UUID(int=0),
        observed_at=await database_now(session),
        target_type=payload.target_type,
        target_id=payload.target_id,
    )
    if payload.target_type == "workspace" and payload.target_id != workspace_id:
        raise runs.IngestionError("target_invalid")
    await observations._validate_target_scope(
        session, workspace_id, observations._target_values(target)
    )
    metric = await observations.create_metric_definition(
        session,
        workspace_id,
        observations.AnalyticsMetricDefinitionCreate(
            key=payload.metric_key,
            display_name=payload.metric_key,
            provider=observations.AnalyticsProviderRef(
                key="youtube",
                provider_type=provider.provider_type,
                external_account_id=provider.external_account_id,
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
                "aggregations": ["latest"],
                "dimensions": {},
                "dimensional_grain": [],
            },
        ),
        actor=actor,
    )
    # Serialize duplicate mappings without persisting a hash or URL of the channel.
    await session.scalar(
        select(AnalyticsProvider)
        .where(AnalyticsProvider.id == provider.id)
        .with_for_update()
    )
    now = await database_now(session)
    existing = await session.scalar(
        select(AnalyticsConnection)
        .join(
            AnalyticsYouTubeBinding,
            AnalyticsYouTubeBinding.connection_id == AnalyticsConnection.id,
        )
        .where(
            AnalyticsConnection.organization_id == workspace_id,
            AnalyticsConnection.metric_definition_id == metric.id,
            AnalyticsConnection.target_type == payload.target_type,
            AnalyticsConnection.target_id == payload.target_id,
            AnalyticsYouTubeBinding.channel_id == payload.channel_id,
            AnalyticsYouTubeBinding.expires_at > now,
            AnalyticsConnection.state != "revoked",
        )
    )
    if existing:
        await binding_context(session, workspace_id, existing, actor, settings)
        await session.commit()
        return existing
    identifier = uuid4()
    source = AnalyticsConnection(
        id=identifier,
        organization_id=workspace_id,
        provider_id=provider.id,
        metric_definition_id=metric.id,
        source_binding=f"youtube:{identifier}",
        adapter_key=YOUTUBE_KEY,
        target_type=payload.target_type,
        target_id=payload.target_id,
        state="active",
    )
    session.add(source)
    await session.flush()
    user = observations._realtime_actor(actor)
    actor_id = actor if isinstance(actor, UUID) else user.id
    session.add(
        AnalyticsYouTubeBinding(
            connection_id=source.id,
            organization_id=workspace_id,
            documentation_id=document.id,
            channel_id=payload.channel_id,
            approved_by_id=actor_id,
            policy_ref=payload.accepted_policy_ref,
            expires_at=min(
                now + RETENTION_WINDOW,
                now
                + timedelta(days=document.document["retention"]["derived_data_days"]),
            ),
        )
    )
    await session.flush()
    await binding_context(session, workspace_id, source, actor, settings)
    await session.commit()
    return source


async def attach_run(session, source, row, settings):
    binding, gov, _ = await binding_context(
        session, row.organization_id, source, row.requested_by_id, settings
    )
    collection = await gov.create_run(
        CollectionRunCreate(
            documentation_id=binding.documentation_id,
            run_key=f"analytics:{row.id}",
            production=True,
            job_id=row.id,
        )
    )
    session.add(
        AnalyticsGovernedRun(
            run_id=row.id,
            organization_id=row.organization_id,
            collection_run_id=collection.id,
        )
    )


async def start_collection(session, row, gov):
    link = await session.get(AnalyticsGovernedRun, row.id)
    if link is None:
        raise runs.IngestionError("youtube_governance_invalid")
    collection = await gov._load(CollectionRun, link.collection_run_id, lock=True)
    if collection.status == "queued":
        await gov.transition_run(
            collection.id, CollectionRunTransition(status="running")
        )
    elif collection.status != "running":
        raise runs.IngestionError("youtube_collection_inactive")
    return collection


async def build_adapter(sessions, settings, claim, intent):
    async with sessions.begin() as session:
        # No credential resolution until persisted authority and governance pass.
        from labelos_database.models import AnalyticsIngestionRun

        row = await session.get(
            AnalyticsIngestionRun, claim.run_id, with_for_update=True
        )
        if row is None or row.organization_id != claim.workspace_id:
            raise runs.IngestionError("run_not_found", 404)
        if (
            row.status != "running"
            or row.owner_id != claim.owner_id
            or row.fencing_token != claim.fence
            or row.lease_expires_at <= await database_now(session)
        ):
            raise runs.IngestionError("lease_lost", 409)
        await runs.authorize(session, claim.workspace_id, row.requested_by_id)
        source = await runs.connection(
            session, claim.workspace_id, row.connection_id, lock=True
        )
        binding, gov, version = await binding_context(
            session, claim.workspace_id, source, row.requested_by_id, settings
        )
        collection = await start_collection(session, row, gov)
        metric = await observations.analytics.get_metric_definition(
            session, claim.workspace_id, source.metric_definition_id
        )
        reference = settings.youtube_research_credentials.get(claim.workspace_id)
        if not reference:
            raise runs.IngestionError("youtube_credentials_not_configured", 409)
        settings.validate_youtube_research_configuration()
        channel_id, metric_key = binding.channel_id, metric.key
        context = CollectionContext(
            workspace_id=claim.workspace_id,
            provider_id=source.provider_id,
            provider_key="youtube",
            collection_run_id=collection.id,
            dataset_version_id=version.id,
        )
        # Connection/document locks may have outlasted this claim. Keep the same
        # run-before-connection order as page commits and check DB wall time after
        # all authorization work, before allowing credentials or provider I/O.
        if row.lease_expires_at <= await database_now(session):
            raise runs.IngestionError("lease_lost", 409)
    adapter = YouTubeAdapter(gate=RequestGate())
    adapter.channel_attempts = 1
    adapter.quota = YouTubeQuota(sessions, spacing=not settings.is_test)
    client = ProviderClient(
        adapter,
        ProviderConfiguration(
            workspace_id=claim.workspace_id,
            provider_id=source.provider_id,
            provider_key="youtube",
            credential_ref=reference,
        ),
        credential_store=build_credential_store(settings),
    )
    return YouTubeIngestionAdapter(
        client, context, channel_id=channel_id, metric_key=metric_key
    )


async def retain_and_link(session, row, source, observation_id, collected_at, settings):
    binding, _, version = await binding_context(
        session, row.organization_id, source, row.requested_by_id, settings
    )
    existing = await session.get(AnalyticsObservationRetention, observation_id)
    if existing:
        return  # Replays never extend the collection time or retention window.
    if collected_at is None:
        raise runs.IngestionError("collection_time_required")
    session.add(
        AnalyticsObservationRetention(
            observation_id=observation_id,
            organization_id=row.organization_id,
            connection_id=source.id,
            collected_at=collected_at,
            expires_at=min(row.sampled_at + timedelta(days=29), binding.expires_at),
        )
    )
    link = await session.get(AnalyticsGovernedRun, row.id)
    lineage = ProvenanceService(session, row.organization_id, actor=row.requested_by_id)
    raw = await lineage.register_raw(
        RawRecordCreate(
            version_id=version.id,
            collection_run_id=link.collection_run_id,
            source_reference=uuid4(),
        )
    )
    await lineage.transform(
        RecordTransformationCreate(
            version_id=version.id,
            collection_run_id=link.collection_run_id,
            transformation_type="transform",
            transformation_version=YOUTUBE_KEY,
            input_ids=[raw.id],
            outputs=[OutputRecord(kind="observation", observation_id=observation_id)],
        )
    )


async def finish_collection(session, row, status):
    """Operational completion of the pinned run, including revoked requesters.

    Only called inside the owned ingestion/cancellation transaction. This records no
    provider data and grants no observation-write authority to a revoked principal.
    """
    link = await session.get(AnalyticsGovernedRun, row.id)
    if link is None:
        return
    collection = await session.get(
        CollectionRun, link.collection_run_id, with_for_update=True
    )
    if collection.status not in {"queued", "running"}:
        return
    collection.status = "cancelled" if collection.status == "queued" else status
    collection.completed_at = await database_now(session)
    collection.records_seen = row.inserted + row.updated + row.skipped + row.rejected
    collection.records_written = row.inserted + row.updated + row.skipped
    collection.records_rejected = row.rejected
    collection.error_code = (
        "invalid_data"
        if collection.status in {"failed", "partially_completed"}
        else None
    )
    session.add(
        GovernanceActivity(
            organization_id=row.organization_id,
            entity_id=collection.id,
            action=f"collection.{collection.status}",
            actor_kind="service",
            actor_key="analytics-ingestion",
        )
    )
