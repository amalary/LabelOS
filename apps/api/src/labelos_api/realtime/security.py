from __future__ import annotations

from uuid import UUID

from labelos_database.models import OrganizationMembership
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from labelos_api.auth import CurrentUserContext
from labelos_api.authorization import (
    AuthorizationResource,
    Capability,
    ResourceKind,
    authorization_service,
)


async def can_view_analytics(session, context, organization_id):
    decision = await authorization_service.decide_capability(
        session,
        actor=context,
        workspace=organization_id,
        capability=Capability.analytics_view,
        resource=AuthorizationResource(
            kind=ResourceKind.analytics,
            id=organization_id,
            workspace_id=organization_id,
            department="analytics",
        ),
    )
    return decision.allowed


async def has_active_membership(
    session: AsyncSession,
    context: CurrentUserContext,
    organization_id: UUID,
) -> bool:
    membership_id = await session.scalar(
        select(OrganizationMembership.id)
        .where(OrganizationMembership.organization_id == organization_id)
        .where(OrganizationMembership.user_id == context.user.id)
        .where(OrganizationMembership.status == "active")
    )
    return membership_id is not None
