from __future__ import annotations

import logging
from datetime import UTC, datetime, timedelta
from enum import StrEnum
from typing import Any
from uuid import UUID, uuid4

from labelos_database.models import RealtimeEvent, User
from pydantic import BaseModel, ConfigDict, Field
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

logger = logging.getLogger("labelos_api.realtime")
_last_event_created_at: datetime | None = None


class RealtimeEventType(StrEnum):
    governance_changed = "governance.changed"
    publication_changed = "marketing.publication.changed"
    organization_updated = "organization.updated"
    profile_created = "profile.created"
    profile_updated = "profile.updated"
    profile_roles_updated = "profile.roles_updated"
    profile_membership_updated = "profile.membership_updated"
    profile_artist_updated = "profile.artist_updated"
    profile_role_added = "profile.role_added"
    profile_role_removed = "profile.role_removed"
    profile_workspace_joined = "profile.workspace_joined"
    profile_workspace_left = "profile.workspace_left"
    profile_artist_profile_created = "profile.artist_profile_created"
    profile_artist_profile_updated = "profile.artist_profile_updated"
    invitation_sent = "invitation.sent"
    invitation_accepted = "invitation.accepted"
    member_updated = "member.updated"
    member_role_changed = "member.role_changed"
    role_assigned = "role.assigned"
    role_removed = "role.removed"
    membership_roles_updated = "membership.roles.updated"
    capability_granted = "capability.granted"
    capability_revoked = "capability.revoked"
    member_joined = "member.joined"
    member_removed = "member.removed"
    artist_created = "artist.created"
    artist_updated = "artist.updated"
    artist_status_changed = "artist.status_changed"
    release_updated = "release.updated"
    campaign_created = "campaign.created"
    campaign_updated = "campaign.updated"
    campaign_status_changed = "campaign.status_changed"
    campaign_member_added = "campaign.member_added"
    campaign_member_updated = "campaign.member_updated"
    campaign_member_removed = "campaign.member_removed"
    campaign_artist_associated = "campaign.artist_associated"
    campaign_artist_removed = "campaign.artist_removed"
    campaign_release_associated = "campaign.release_associated"
    campaign_release_removed = "campaign.release_removed"
    campaign_goal_created = "campaign.goal_created"
    campaign_goal_updated = "campaign.goal_updated"
    campaign_goal_completed = "campaign.goal_completed"
    campaign_milestone_created = "campaign.milestone_created"
    campaign_milestone_updated = "campaign.milestone_updated"
    campaign_milestone_completed = "campaign.milestone_completed"
    analytics_observation_created = "analytics.observation.created"
    analytics_observations_ingested = "analytics.observations.ingested"
    analytics_observations_expired = "analytics.observations.expired"
    marketing_scheduling_job_activated = "marketing.scheduling_job.activated"
    marketing_scheduling_job_claimed = "marketing.scheduling_job.claimed"
    marketing_scheduling_job_handed_off = "marketing.scheduling_job.handed_off"
    marketing_scheduling_job_blocked = "marketing.scheduling_job.blocked"
    marketing_scheduling_job_cancelled = "marketing.scheduling_job.cancelled"
    marketing_scheduling_job_superseded = "marketing.scheduling_job.superseded"
    marketing_scheduling_job_lease_expired = "marketing.scheduling_job.lease_expired"
    marketing_scheduling_job_handoff_unavailable = (
        "marketing.scheduling_job.handoff_unavailable"
    )
    marketing_scheduling_job_requeued = "marketing.scheduling_job.requeued"
    marketing_content_created = "marketing.content.created"
    marketing_content_updated = "marketing.content.updated"
    marketing_content_status_changed = "marketing.content.status_changed"
    marketing_content_approval_requested = "marketing.content.approval_requested"
    marketing_content_approved = "marketing.content.approved"
    marketing_content_published = "marketing.content.published"
    marketing_social_account_connected = "marketing.social_account.connected"
    marketing_social_account_updated = "marketing.social_account.updated"
    marketing_social_account_disconnected = "marketing.social_account.disconnected"
    marketing_social_account_health_changed = "marketing.social_account.health_changed"
    approval_updated = "approval.updated"
    agent_started = "agent.started"
    agent_completed = "agent.completed"
    agent_failed = "agent.failed"
    presence_joined = "presence.joined"
    presence_left = "presence.left"


class RealtimeActor(BaseModel):
    user_id: UUID
    display_name: str | None = None


class RealtimeEventEnvelope(BaseModel):
    model_config = ConfigDict(extra="forbid")

    id: UUID
    type: RealtimeEventType
    version: int = 1
    channel: str
    organization_id: UUID
    entity_type: str | None = None
    entity_id: str | None = None
    operation_id: str
    actor: RealtimeActor | None = None
    payload: dict[str, Any] = Field(default_factory=dict)
    created_at: datetime


def realtime_channel(organization_id: UUID) -> str:
    return f"organization:{organization_id}"


def _actor_display_name(actor: User | None) -> str | None:
    if actor is None:
        return None
    return actor.display_name or actor.email


def _envelope_from_record(record: RealtimeEvent) -> RealtimeEventEnvelope:
    actor = None
    if record.actor_user_id is not None:
        actor = RealtimeActor(
            user_id=record.actor_user_id,
            display_name=record.actor_display_name,
        )
    return RealtimeEventEnvelope(
        id=record.id,
        type=RealtimeEventType(record.event_type),
        version=record.schema_version,
        channel=record.channel,
        organization_id=record.organization_id,
        entity_type=record.entity_type,
        entity_id=record.entity_id,
        operation_id=record.operation_id,
        actor=actor,
        payload=record.payload,
        created_at=record.created_at,
    )


class RealtimePublisher:
    """Database-backed realtime event outbox.

    Events are inserted in the caller transaction and become visible to SSE readers
    only after the surrounding database commit succeeds.
    """

    def __init__(self, session: AsyncSession):
        self.session = session

    async def publish(
        self,
        *,
        organization_id: UUID,
        event_type: RealtimeEventType,
        actor: User | None,
        entity_type: str | None = None,
        entity_id: UUID | str | None = None,
        payload: dict[str, Any] | None = None,
        operation_id: str | None = None,
    ) -> RealtimeEvent:
        global _last_event_created_at
        created_at = datetime.now(UTC)
        if _last_event_created_at is not None and created_at <= _last_event_created_at:
            created_at = _last_event_created_at + timedelta(microseconds=1)
        _last_event_created_at = created_at
        event = RealtimeEvent(
            organization_id=organization_id,
            channel=realtime_channel(organization_id),
            event_type=event_type.value,
            schema_version=1,
            entity_type=entity_type,
            entity_id=str(entity_id) if entity_id is not None else None,
            operation_id=operation_id or str(uuid4()),
            actor_user_id=actor.id if actor is not None else None,
            actor_display_name=_actor_display_name(actor),
            payload=payload or {},
            created_at=created_at,
            updated_at=created_at,
        )
        self.session.add(event)
        await self.session.flush()
        logger.info(
            "Realtime event queued",
            extra={
                "event_id": str(event.id),
                "event_type": event.event_type,
                "organization_id": str(event.organization_id),
                "channel": event.channel,
                "entity_type": event.entity_type,
                "entity_id": event.entity_id,
                "actor_user_id": (
                    str(event.actor_user_id)
                    if event.actor_user_id is not None
                    else None
                ),
                "operation_id": event.operation_id,
            },
        )
        return event


async def list_events_after(
    session: AsyncSession,
    *,
    organization_id: UUID,
    after_event_id: UUID | None,
    limit: int = 100,
) -> list[RealtimeEventEnvelope]:
    statement = (
        select(RealtimeEvent)
        .where(RealtimeEvent.organization_id == organization_id)
        .order_by(RealtimeEvent.created_at.asc(), RealtimeEvent.id.asc())
        .limit(limit)
    )
    if after_event_id is not None:
        current = await session.get(RealtimeEvent, after_event_id)
        if current is not None and current.organization_id == organization_id:
            statement = statement.where(
                (RealtimeEvent.created_at > current.created_at)
                | (
                    (RealtimeEvent.created_at == current.created_at)
                    & (RealtimeEvent.id > current.id)
                )
            )

    records = await session.scalars(statement)
    return [_envelope_from_record(record) for record in records.all()]


def presence_payload(*, status: str = "active") -> dict[str, Any]:
    return {
        "status": status,
        "observed_at": datetime.now(UTC).isoformat(),
    }
