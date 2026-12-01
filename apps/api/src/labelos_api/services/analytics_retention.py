"""Bounded provider erasure; no credentials and no provider requests."""

from labelos_database.models import (
    AnalyticsConnection,
    AnalyticsIngestionRecord,
    AnalyticsObservation,
    AnalyticsObservationRetention,
    AnalyticsYouTubeBinding,
)
from sqlalchemy import delete, or_, select, update

from labelos_api.realtime import RealtimeEventType, RealtimePublisher
from labelos_api.repositories.publication_leases import database_now


async def purge_workspace(session, workspace_id, *, limit=100):
    """Caller commits. Lock the connection before deleting a whole revision chain."""
    if not 1 <= limit <= 1000:
        raise ValueError("invalid_retention_limit")
    now = await database_now(session)
    eligible = or_(
        AnalyticsConnection.state == "revoked",
        AnalyticsYouTubeBinding.expires_at <= now,
        AnalyticsYouTubeBinding.channel_id.is_(None),
    )
    expired_observation = select(AnalyticsObservationRetention.connection_id).where(
        AnalyticsObservationRetention.expires_at <= now
    )
    any_observation = select(AnalyticsObservationRetention.connection_id)
    sources = (
        await session.scalars(
            select(AnalyticsConnection)
            .join(
                AnalyticsYouTubeBinding,
                AnalyticsYouTubeBinding.connection_id == AnalyticsConnection.id,
            )
            .where(
                AnalyticsConnection.organization_id == workspace_id,
                or_(
                    eligible
                    & or_(
                        AnalyticsYouTubeBinding.channel_id.is_not(None),
                        AnalyticsConnection.id.in_(any_observation),
                    ),
                    AnalyticsConnection.id.in_(expired_observation),
                ),
            )
            .order_by(AnalyticsConnection.id)
            .with_for_update(of=AnalyticsConnection, skip_locked=True)
            .limit(limit)
        )
    ).all()
    removed = 0
    remaining = limit
    for source in sources:
        binding = await session.get(AnalyticsYouTubeBinding, source.id)
        revoke = (
            source.state == "revoked"
            or binding.expires_at <= now
            or binding.channel_id is None
        )
        # Erasure of the expiring identity is independent of observation volume.
        if revoke:
            source.state = "revoked"
            binding.channel_id = None
            await session.flush()
        sample_keys = (
            await session.scalars(
                select(AnalyticsObservation.sample_key)
                .join(
                    AnalyticsObservationRetention,
                    AnalyticsObservationRetention.observation_id
                    == AnalyticsObservation.id,
                )
                .where(
                    AnalyticsObservationRetention.connection_id == source.id,
                    AnalyticsObservation.organization_id == workspace_id,
                    True if revoke else AnalyticsObservationRetention.expires_at <= now,
                )
                .distinct()
                .limit(remaining)
            )
        ).all()
        if not sample_keys:
            continue
        ids = (
            await session.scalars(
                select(AnalyticsObservation.id)
                .where(
                    AnalyticsObservation.organization_id == workspace_id,
                    AnalyticsObservation.sample_key.in_(sample_keys),
                )
                .with_for_update()
            )
        ).all()
        await session.execute(
            update(AnalyticsIngestionRecord)
            .where(
                AnalyticsIngestionRecord.organization_id == workspace_id,
                AnalyticsIngestionRecord.observation_id.in_(ids),
            )
            .values(observation_id=None)
        )
        await session.execute(
            delete(AnalyticsObservation).where(
                AnalyticsObservation.organization_id == workspace_id,
                AnalyticsObservation.id.in_(ids),
            )
        )
        removed += len(ids)
        remaining -= len(sample_keys)
        if remaining <= 0:
            break
    if removed:
        await RealtimePublisher(session).publish(
            organization_id=workspace_id,
            event_type=RealtimeEventType.analytics_observations_expired,
            actor=None,
            entity_type="analytics_observations",
            payload={"removedCount": removed},
        )
    return removed
