from datetime import UTC, date, datetime, timedelta
from pathlib import Path
from uuid import UUID, uuid4

import pytest
from labelos_database.bootstrap import seed_system_roles_and_capabilities
from labelos_database.capabilities import is_valid_capability_identifier
from labelos_database.config import DatabaseSettings
from labelos_database.departments import (
    DEFAULT_DEPARTMENTS,
    DEFAULT_ROLE_DEPARTMENT_ACCESS,
    DEFAULT_ROLE_DEPARTMENT_ASSOCIATIONS,
    ELEVATED_DEPARTMENT_SLUGS,
    SENSITIVE_DEPARTMENT_SLUGS,
    STANDARD_DEPARTMENT_SLUGS,
    DepartmentAccessSensitivity,
    department_access_sensitivity_for_slug,
)
from labelos_database.models import (
    AIAgent,
    AnalyticsEvent,
    AnalyticsMetricDefinition,
    AnalyticsMetricValueType,
    AnalyticsObservation,
    AnalyticsProvider,
    ApprovalDecision,
    ApprovalDecisionValue,
    ApprovalRequest,
    ApprovalRequestStage,
    ApprovalRequestStatus,
    ApprovalStageStatus,
    Artist,
    ArtistProfile,
    AuthIdentity,
    Campaign,
    CampaignArtist,
    CampaignMember,
    CampaignRelease,
    CampaignStatus,
    CampaignType,
    Contract,
    Department,
    MarketingContentItem,
    MarketingContentItemChannel,
    MarketingContentItemStatus,
    MembershipDepartmentAccess,
    MembershipProfessionalRole,
    MembershipRole,
    OAuthAuthorizationState,
    Organization,
    OrganizationMembership,
    ProfessionalRole,
    ProfileAttribute,
    ProfileLink,
    ProfilePreference,
    Release,
    Role,
    RoleCapability,
    RoleDepartment,
    Royalty,
    SchedulingJob,
    SchedulingJobTransition,
    SocialAccountConnection,
    SocialAccountConnectionMethod,
    SocialAccountConnectionStatus,
    TeamSetting,
    UniversalProfile,
    User,
    WebhookEvent,
    WorkspaceMembership,
    WorkspaceMembershipRole,
    WorkspacePermission,
)
from labelos_database.models import (
    Capability as CapabilityModel,
)
from labelos_database.roles import (
    DEFAULT_CAPABILITIES,
    DEFAULT_ROLE_CAPABILITY_ASSOCIATIONS,
    DEFAULT_ROLES,
)
from sqlalchemy import create_engine, event
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session

REPO_ROOT = Path(__file__).resolve().parents[3]


def test_database_url_accepts_standard_postgres_scheme() -> None:
    settings = DatabaseSettings(
        database_url="postgresql://labelos:password@localhost:5432/labelos"
    )

    assert settings.database_url.startswith("postgresql+asyncpg://")


def test_foundational_models_are_registered() -> None:
    tables = {
        User.__tablename__,
        AuthIdentity.__tablename__,
        Organization.__tablename__,
        OrganizationMembership.__tablename__,
        MembershipProfessionalRole.__tablename__,
        MembershipDepartmentAccess.__tablename__,
        ProfessionalRole.__tablename__,
        Department.__tablename__,
        Artist.__tablename__,
        ArtistProfile.__tablename__,
        Release.__tablename__,
        Campaign.__tablename__,
        CampaignArtist.__tablename__,
        CampaignMember.__tablename__,
        CampaignRelease.__tablename__,
        MarketingContentItem.__tablename__,
        MarketingContentItemChannel.__tablename__,
        SocialAccountConnection.__tablename__,
        OAuthAuthorizationState.__tablename__,
        ApprovalRequest.__tablename__,
        ApprovalRequestStage.__tablename__,
        ApprovalDecision.__tablename__,
        Contract.__tablename__,
        Royalty.__tablename__,
        SchedulingJob.__tablename__,
        SchedulingJobTransition.__tablename__,
        AnalyticsEvent.__tablename__,
        AnalyticsProvider.__tablename__,
        AnalyticsMetricDefinition.__tablename__,
        AnalyticsObservation.__tablename__,
        AIAgent.__tablename__,
        TeamSetting.__tablename__,
        WebhookEvent.__tablename__,
        UniversalProfile.__tablename__,
        ProfileAttribute.__tablename__,
        ProfileLink.__tablename__,
        ProfilePreference.__tablename__,
        WorkspaceMembership.__tablename__,
        Role.__tablename__,
        CapabilityModel.__tablename__,
        RoleCapability.__tablename__,
        RoleDepartment.__tablename__,
        WorkspaceMembershipRole.__tablename__,
    }

    assert tables == {
        "users",
        "auth_identities",
        "organizations",
        "organization_memberships",
        "membership_professional_roles",
        "membership_department_access",
        "professional_roles",
        "departments",
        "artists",
        "artist_profiles",
        "releases",
        "campaigns",
        "campaign_artists",
        "campaign_members",
        "campaign_releases",
        "marketing_content_items",
        "marketing_content_item_channels",
        "social_account_connections",
        "oauth_authorization_states",
        "approval_requests",
        "approval_request_stages",
        "approval_decisions",
        "contracts",
        "royalties",
        "scheduling_jobs",
        "scheduling_job_transitions",
        "analytics_events",
        "analytics_providers",
        "analytics_metric_definitions",
        "analytics_observations",
        "ai_agents",
        "team_settings",
        "webhook_events",
        "universal_profiles",
        "profile_attributes",
        "profile_links",
        "profile_preferences",
        "workspace_memberships",
        "roles",
        "capabilities",
        "role_capabilities",
        "role_departments",
        "workspace_membership_roles",
    }


def test_campaign_domain_contract_is_extensible_beyond_single_release() -> None:
    campaign_columns = Campaign.__table__.columns
    campaign_index_names = {index.name for index in Campaign.__table__.indexes}
    campaign_foreign_key_deletions = {
        foreign_key.parent.name: foreign_key.ondelete
        for foreign_key in Campaign.__table__.foreign_keys
    }
    campaign_release_index_names = {
        index.name for index in CampaignRelease.__table__.indexes
    }
    campaign_release_foreign_key_deletions = {
        foreign_key.parent.name: foreign_key.ondelete
        for foreign_key in CampaignRelease.__table__.foreign_keys
    }
    campaign_artist_index_names = {
        index.name for index in CampaignArtist.__table__.indexes
    }
    campaign_artist_foreign_key_deletions = {
        foreign_key.parent.name: foreign_key.ondelete
        for foreign_key in CampaignArtist.__table__.foreign_keys
    }
    campaign_member_index_names = {
        index.name for index in CampaignMember.__table__.indexes
    }
    campaign_member_foreign_key_deletions = {
        foreign_key.parent.name: foreign_key.ondelete
        for foreign_key in CampaignMember.__table__.foreign_keys
    }

    assert campaign_columns["organization_id"].nullable is False
    assert campaign_columns["name"].nullable is False
    assert campaign_columns["description"].nullable is True
    assert campaign_columns["campaign_type"].nullable is False
    assert campaign_columns["status"].nullable is False
    assert campaign_columns["start_date"].nullable is True
    assert campaign_columns["target_end_date"].nullable is True
    assert campaign_columns["created_by_user_id"].nullable is True
    assert campaign_columns["created_by_profile_id"].nullable is True
    assert campaign_columns["owner_profile_id"].nullable is True
    assert campaign_columns["primary_artist_id"].nullable is True
    assert campaign_columns["release_id"].nullable is True
    assert (
        Campaign(campaign_type=CampaignType.marketing).campaign_type
        == CampaignType.marketing
    )
    assert Campaign(status=CampaignStatus.planning).status == CampaignStatus.planning

    assert CampaignRelease.__table__.primary_key.columns.keys() == [
        "campaign_id",
        "release_id",
    ]
    assert {
        "ix_campaigns_organization_id",
        "ix_campaigns_organization_id_campaign_type",
        "ix_campaigns_organization_id_status",
        "ix_campaigns_organization_id_owner_profile_id",
        "ix_campaigns_organization_id_created_by_user_id",
        "ix_campaigns_organization_id_created_by_profile_id",
        "ix_campaigns_organization_id_primary_artist_id",
        "ix_campaigns_organization_id_release_id",
        "ix_campaigns_organization_id_start_date",
        "ix_campaigns_organization_id_target_end_date",
    } <= campaign_index_names
    assert campaign_foreign_key_deletions == {
        "organization_id": "CASCADE",
        "release_id": "SET NULL",
        "created_by_user_id": "SET NULL",
        "created_by_profile_id": "SET NULL",
        "owner_profile_id": "SET NULL",
        "primary_artist_id": "SET NULL",
    }
    assert {
        "ix_campaign_releases_campaign_id",
        "ix_campaign_releases_release_id",
        "ix_campaign_releases_relationship_kind",
    } <= campaign_release_index_names
    assert campaign_release_foreign_key_deletions == {
        "campaign_id": "CASCADE",
        "release_id": "CASCADE",
    }
    assert CampaignArtist.__table__.primary_key.columns.keys() == [
        "campaign_id",
        "artist_id",
    ]
    assert {
        "ix_campaign_artists_campaign_id",
        "ix_campaign_artists_artist_id",
        "ix_campaign_artists_relationship_kind",
    } <= campaign_artist_index_names
    assert campaign_artist_foreign_key_deletions == {
        "campaign_id": "CASCADE",
        "artist_id": "CASCADE",
    }
    assert CampaignMember.__table__.primary_key.columns.keys() == [
        "campaign_id",
        "workspace_membership_id",
    ]
    assert {
        "ix_campaign_members_campaign_id",
        "ix_campaign_members_workspace_membership_id",
        "ix_campaign_members_participation_status",
    } <= campaign_member_index_names
    assert campaign_member_foreign_key_deletions == {
        "campaign_id": "CASCADE",
        "workspace_membership_id": "CASCADE",
    }
    assert "role" not in CampaignMember.__table__.columns
    assert "permission" not in CampaignMember.__table__.columns


def test_campaign_domain_relationships_preserve_legacy_release_pointer() -> None:
    engine = create_engine("sqlite:///:memory:")
    Campaign.metadata.create_all(engine)

    with Session(engine) as session:
        organization = Organization(
            name="Example Label",
            slug="example-label-campaigns",
            owner=User(email="owner@example.com"),
        )
        creator = User(email="creator@example.com")
        creator_profile = UniversalProfile(
            user=creator,
            slug="campaign-creator",
        )
        accountable_profile = UniversalProfile(
            user=User(email="accountable@example.com"),
            slug="campaign-accountable",
        )
        artist = Artist(name="Primary Artist", organization=organization)
        release = Release(
            title="Debut EP",
            artist=artist,
            organization=organization,
        )
        campaign = Campaign(
            organization=organization,
            name="Debut EP Launch",
            description="  Audience growth and release launch.  ",
            campaign_type=CampaignType.release,
            status=CampaignStatus.planning,
            start_date=date(2026, 9, 1),
            target_end_date=date(2026, 11, 15),
            created_by_user=creator,
            created_by_profile=creator_profile,
            owner_profile=accountable_profile,
            primary_artist=artist,
            release=release,
        )
        campaign.release_links.append(
            CampaignRelease(release=release, relationship_kind="primary")
        )
        campaign.artist_links.append(
            CampaignArtist(artist=artist, relationship_kind="primary")
        )
        workspace_member = WorkspaceMembership(
            workspace=organization,
            profile=accountable_profile,
        )
        campaign.member_links.append(
            CampaignMember(workspace_membership=workspace_member)
        )

        session.add(campaign)
        session.commit()
        session.refresh(campaign)

        assert campaign.description == "Audience growth and release launch."
        assert campaign.release == release
        assert campaign.release_id == release.id
        assert campaign.release_links[0].release == release
        assert campaign.release_links[0].relationship_kind == "primary"
        assert campaign.created_by_user == creator
        assert campaign.created_by_profile == creator_profile
        assert campaign.owner_profile == accountable_profile
        assert campaign.primary_artist == artist
        assert campaign.artist_links[0].artist == artist
        assert campaign.artist_links[0].relationship_kind == "primary"
        assert campaign.member_links[0].workspace_membership.profile == (
            accountable_profile
        )
        assert campaign.member_links[0].participation_status == "active"
        assert campaign.organization == organization
        assert campaign.created_at is not None
        assert campaign.updated_at is not None
    engine.dispose()


def test_campaign_domain_defaults_are_safe_for_existing_rows() -> None:
    campaign = Campaign(name="Imported Campaign")

    assert campaign.campaign_type is None
    assert campaign.status is None
    assert Campaign.__table__.c.campaign_type.server_default is not None
    assert Campaign.__table__.c.status.server_default is not None


def test_marketing_content_models_define_persistence_contract() -> None:
    item_table = MarketingContentItem.__table__
    channel_table = MarketingContentItemChannel.__table__
    item_index_names = {index.name for index in item_table.indexes}
    channel_index_names = {index.name for index in channel_table.indexes}
    item_constraint_names = {constraint.name for constraint in item_table.constraints}
    channel_constraint_names = {
        constraint.name for constraint in channel_table.constraints
    }
    item_foreign_key_deletions = {
        foreign_key.parent.name: foreign_key.ondelete
        for foreign_key in item_table.foreign_keys
    }
    channel_foreign_key_deletions = {
        foreign_key.parent.name: foreign_key.ondelete
        for foreign_key in channel_table.foreign_keys
    }

    assert "organization_id" in item_table.columns
    assert "campaign_id" in item_table.columns
    assert "artist_id" in item_table.columns
    assert "release_id" in item_table.columns
    assert item_table.c.organization_id.nullable is False
    assert item_table.c.campaign_id.nullable is False
    assert item_table.c.artist_id.nullable is True
    assert item_table.c.release_id.nullable is True
    assert item_table.c.title.nullable is False
    assert item_table.c.content_type.nullable is False
    assert item_table.c.copy_text.nullable is True
    assert "metadata" in item_table.columns
    assert item_table.c.asset_refs.server_default is not None
    assert item_table.c.metadata.server_default is not None
    assert item_table.c.status.server_default is not None
    assert item_table.c.status.type.name == "marketing_content_item_status"
    assert item_table.c.content_revision.nullable is False
    assert item_table.c.content_revision.server_default is not None
    assert item_table.c.approved_revision.nullable is True
    assert item_table.c.approval_request_id.nullable is True
    assert item_table.c.created_at.nullable is False
    assert item_table.c.updated_at.nullable is False
    assert item_constraint_names
    assert {
        "ix_marketing_content_items_organization_id",
        "ix_marketing_content_items_organization_id_campaign_id",
        "ix_marketing_content_items_organization_id_status",
        "ix_marketing_content_items_organization_id_scheduled_at",
        "ix_marketing_content_items_organization_id_published_at",
        "ix_marketing_content_items_organization_id_artist_id",
        "ix_marketing_content_items_organization_id_release_id",
        "ix_marketing_content_items_org_owner_profile",
        "ix_marketing_content_items_org_created_user",
        "ix_marketing_content_items_org_created_profile",
        "ix_marketing_content_items_org_approval_request",
    } <= item_index_names
    assert item_foreign_key_deletions == {
        "organization_id": "CASCADE",
        "campaign_id": "CASCADE",
        "artist_id": "SET NULL",
        "release_id": "SET NULL",
        "approval_request_id": "SET NULL",
        "approved_by_profile_id": "SET NULL",
        "created_by_user_id": "SET NULL",
        "created_by_profile_id": "SET NULL",
        "owner_profile_id": "SET NULL",
    }

    assert channel_table.c.marketing_content_item_id.nullable is False
    assert channel_table.c.channel.nullable is False
    assert channel_table.c.placement.nullable is False
    assert channel_table.c.placement.server_default is not None
    assert "metadata" in channel_table.columns
    assert channel_table.c.asset_refs.server_default is not None
    assert channel_table.c.metadata.server_default is not None
    assert "uq_marketing_content_item_channels_item_channel_placement" in (
        channel_constraint_names
    )
    assert {
        "ix_marketing_content_item_channels_marketing_content_item_id",
        "ix_marketing_content_item_channels_channel",
        "ix_marketing_content_item_channels_channel_scheduled_at",
    } <= channel_index_names
    assert channel_foreign_key_deletions == {
        "marketing_content_item_id": "CASCADE",
        "social_account_connection_id": "SET NULL",
    }

    assert [status.value for status in MarketingContentItemStatus] == [
        "draft",
        "in_review",
        "approved",
        "scheduled",
        "published",
        "cancelled",
        "archived",
    ]
    assert (
        MarketingContentItem(status=MarketingContentItemStatus.approved).status
        == MarketingContentItemStatus.approved
    )


def test_approval_models_define_generic_queue_contract() -> None:
    request_table = ApprovalRequest.__table__
    stage_table = ApprovalRequestStage.__table__
    decision_table = ApprovalDecision.__table__
    request_index_names = {index.name for index in request_table.indexes}
    stage_index_names = {index.name for index in stage_table.indexes}
    decision_index_names = {index.name for index in decision_table.indexes}
    request_constraint_names = {
        constraint.name for constraint in request_table.constraints
    }
    stage_constraint_names = {constraint.name for constraint in stage_table.constraints}
    request_foreign_key_deletions = {
        foreign_key.parent.name: foreign_key.ondelete
        for foreign_key in request_table.foreign_keys
    }
    stage_foreign_key_deletions = {
        foreign_key.parent.name: foreign_key.ondelete
        for foreign_key in stage_table.foreign_keys
    }
    decision_foreign_key_deletions = {
        foreign_key.parent.name: foreign_key.ondelete
        for foreign_key in decision_table.foreign_keys
    }

    assert request_table.c.organization_id.nullable is False
    assert request_table.c.resource_type.nullable is False
    assert request_table.c.resource_id.nullable is False
    assert request_table.c.resource_revision.nullable is False
    assert request_table.c.resource_revision.server_default is not None
    assert request_table.c.status.type.name == "approval_request_status"
    assert request_table.c.status.server_default is not None
    assert request_table.c.requested_by_user_id.nullable is True
    assert request_table.c.requested_by_profile_id.nullable is True
    assert request_table.c.submitted_by_actor_kind.nullable is False
    assert request_table.c.current_stage_order.nullable is False
    assert request_table.c.title.nullable is False
    assert request_table.c.summary.nullable is True
    assert request_table.c.metadata.server_default is not None
    assert request_table.c.submitted_at.nullable is False
    assert request_table.c.resolved_at.nullable is True
    assert request_table.c.created_at.nullable is False
    assert request_table.c.updated_at.nullable is False
    assert {
        "ck_approval_requests_resource_revision_positive",
        "ck_approval_requests_current_stage_order_positive",
    } <= request_constraint_names
    assert {
        "ix_approval_requests_organization_id",
        "ix_approval_requests_organization_id_status",
        "ix_approval_requests_resource_lookup",
        "ix_approval_requests_queue_order",
        "ix_approval_requests_requested_by_user",
        "ix_approval_requests_requested_by_profile",
        "uq_approval_requests_active_resource_revision",
    } <= request_index_names
    active_index = next(
        index
        for index in request_table.indexes
        if index.name == "uq_approval_requests_active_resource_revision"
    )
    assert active_index.unique is True
    assert active_index.dialect_options["postgresql"]["where"] is not None
    assert active_index.dialect_options["sqlite"]["where"] is not None
    assert request_foreign_key_deletions == {
        "organization_id": "RESTRICT",
        "requested_by_user_id": "SET NULL",
        "requested_by_profile_id": "SET NULL",
    }

    assert stage_table.c.approval_request_id.nullable is False
    assert stage_table.c.stage_order.nullable is False
    assert stage_table.c.stage_order.server_default is not None
    assert stage_table.c.required_capability.nullable is False
    assert stage_table.c.status.type.name == "approval_stage_status"
    assert stage_table.c.status.server_default is not None
    assert stage_table.c.assigned_profile_id.nullable is True
    assert stage_table.c.started_at.nullable is True
    assert stage_table.c.completed_at.nullable is True
    assert stage_table.c.created_at.nullable is False
    assert stage_table.c.updated_at.nullable is False
    assert {
        "ck_approval_request_stages_stage_order_positive",
        "uq_approval_request_stages_request_stage_order",
    } <= stage_constraint_names
    assert {
        "ix_approval_request_stages_approval_request_id",
        "ix_approval_request_stages_request_status",
        "ix_approval_request_stages_reviewer_queue",
        "ix_approval_request_stages_required_capability",
    } <= stage_index_names
    assert stage_foreign_key_deletions == {
        "approval_request_id": "RESTRICT",
        "assigned_profile_id": "SET NULL",
    }

    assert decision_table.c.approval_request_id.nullable is False
    assert decision_table.c.stage_id.nullable is True
    assert decision_table.c.organization_id.nullable is False
    assert decision_table.c.decision.type.name == "approval_decision_value"
    assert decision_table.c.decided_by_user_id.nullable is True
    assert decision_table.c.decided_by_profile_id.nullable is True
    assert decision_table.c.actor_kind.nullable is False
    assert decision_table.c.actor_key.nullable is True
    assert decision_table.c.reason.nullable is True
    assert decision_table.c.payload.server_default is not None
    assert decision_table.c.created_at.nullable is False
    assert {
        "ix_approval_decisions_organization_id",
        "ix_approval_decisions_request_created",
        "ix_approval_decisions_stage_id",
        "ix_approval_decisions_organization_decision",
        "ix_approval_decisions_decided_by_user",
        "ix_approval_decisions_decided_by_profile",
    } <= decision_index_names
    assert decision_foreign_key_deletions == {
        "approval_request_id": "RESTRICT",
        "stage_id": "SET NULL",
        "organization_id": "RESTRICT",
        "decided_by_user_id": "SET NULL",
        "decided_by_profile_id": "SET NULL",
    }

    assert [status.value for status in ApprovalRequestStatus] == [
        "requested",
        "in_review",
        "changes_requested",
        "approved",
        "rejected",
        "cancelled",
    ]
    assert [status.value for status in ApprovalStageStatus] == [
        "pending",
        "in_review",
        "changes_requested",
        "approved",
        "rejected",
        "cancelled",
        "invalidated",
    ]
    assert [decision.value for decision in ApprovalDecisionValue] == [
        "submitted",
        "approved",
        "rejected",
        "changes_requested",
        "resubmitted",
        "invalidated",
        "cancelled",
    ]


def test_approval_relationships_defaults_and_constraints() -> None:
    engine = create_engine("sqlite:///:memory:")

    @event.listens_for(engine, "connect")
    def _enable_sqlite_foreign_keys(dbapi_connection, _connection_record) -> None:
        cursor = dbapi_connection.cursor()
        cursor.execute("PRAGMA foreign_keys=ON")
        cursor.close()

    ApprovalRequest.metadata.create_all(engine)

    with Session(engine) as session:
        organization = Organization(
            name="Example Label",
            slug="example-label-approvals",
            owner=User(email="owner-approvals@example.com"),
        )
        requester = User(email="requester-approvals@example.com")
        requester_profile = UniversalProfile(
            user=requester,
            slug="requester-approvals",
        )
        reviewer_profile = UniversalProfile(
            user=User(email="reviewer-approvals@example.com"),
            slug="reviewer-approvals",
        )
        request = ApprovalRequest(
            organization=organization,
            resource_type="marketing_content_item",
            resource_id=uuid4(),
            title="Launch Caption",
            summary="  Review launch caption.  ",
            requested_by_user=requester,
            requested_by_profile=requester_profile,
            metadata_json={"priority": "high"},
        )
        stage = ApprovalRequestStage(
            approval_request=request,
            required_capability="marketing.content.approve",
            assigned_profile=reviewer_profile,
        )
        decision = ApprovalDecision(
            approval_request=request,
            stage=stage,
            organization=organization,
            decision=ApprovalDecisionValue.submitted,
            decided_by_user=requester,
            decided_by_profile=requester_profile,
            actor_kind="user",
            actor_key="  requester-approvals@example.com  ",
            reason="  Ready for review.  ",
            payload={"source": "test"},
        )
        content_item = MarketingContentItem(
            organization=organization,
            campaign=Campaign(name="Approval Campaign", organization=organization),
            title="Approval Linked",
            content_type="caption",
            status=MarketingContentItemStatus.in_review,
            approval_request=request,
        )

        session.add_all([request, stage, decision, content_item])
        session.commit()
        session.refresh(request)

        assert request.resource_revision == 1
        assert request.status == ApprovalRequestStatus.requested
        assert request.current_stage_order == 1
        assert request.summary == "Review launch caption."
        assert request.metadata_json == {"priority": "high"}
        assert request.organization == organization
        assert request.requested_by_user == requester
        assert request.requested_by_profile == requester_profile
        assert request.stages == [stage]
        assert request.decisions == [decision]
        assert organization.approval_requests == [request]
        assert organization.approval_decisions == [decision]
        assert stage.stage_order == 1
        assert stage.status == ApprovalStageStatus.pending
        assert stage.assigned_profile == reviewer_profile
        assert stage.decisions == [decision]
        assert decision.actor_key == "requester-approvals@example.com"
        assert decision.reason == "Ready for review."
        assert decision.payload == {"source": "test"}
        assert decision.created_at is not None
        assert content_item.content_revision == 1
        assert content_item.approved_revision is None
        assert content_item.approval_request == request

        session.add(
            ApprovalRequestStage(
                approval_request=request,
                required_capability="marketing.content.approve",
            )
        )
        with pytest.raises(IntegrityError):
            session.commit()
        session.rollback()

        session.add(
            ApprovalRequest(
                organization=organization,
                resource_type=request.resource_type,
                resource_id=request.resource_id,
                resource_revision=request.resource_revision,
                title="Duplicate Active Request",
            )
        )
        with pytest.raises(IntegrityError):
            session.commit()
        session.rollback()

        request.status = ApprovalRequestStatus.approved
        session.flush()
        session.add(
            ApprovalRequest(
                organization=organization,
                resource_type=request.resource_type,
                resource_id=request.resource_id,
                resource_revision=request.resource_revision,
                title="New Request After Resolution",
            )
        )
        session.commit()

    engine.dispose()


def test_marketing_content_relationships_defaults_and_delete_behavior() -> None:
    engine = create_engine("sqlite:///:memory:")

    @event.listens_for(engine, "connect")
    def _enable_sqlite_foreign_keys(dbapi_connection, _connection_record) -> None:
        cursor = dbapi_connection.cursor()
        cursor.execute("PRAGMA foreign_keys=ON")
        cursor.close()

    MarketingContentItem.metadata.create_all(engine)

    with Session(engine) as session:
        organization = Organization(
            name="Example Label",
            slug="example-label-marketing-content",
            owner=User(email="owner@example.com"),
        )
        creator = User(email="creator@example.com")
        creator_profile = UniversalProfile(
            user=creator,
            slug="marketing-content-creator",
        )
        owner_profile = UniversalProfile(
            user=User(email="content-owner@example.com"),
            slug="marketing-content-owner",
        )
        approver_profile = UniversalProfile(
            user=User(email="content-approver@example.com"),
            slug="marketing-content-approver",
        )
        artist = Artist(name="Launch Artist", organization=organization)
        release = Release(
            title="Launch Single",
            artist=artist,
            organization=organization,
        )
        campaign = Campaign(
            organization=organization,
            name="Launch Campaign",
            campaign_type=CampaignType.marketing,
            status=CampaignStatus.active,
        )
        content_item = MarketingContentItem(
            organization=organization,
            campaign=campaign,
            artist=artist,
            release=release,
            title="Launch Announcement",
            content_type="social_post",
            copy_text="  Out now.  ",
            status=MarketingContentItemStatus.in_review,
            created_by_user=creator,
            created_by_profile=creator_profile,
            owner_profile=owner_profile,
            approved_by_profile=approver_profile,
        )
        content_item.channels.extend(
            [
                MarketingContentItemChannel(
                    channel="instagram",
                    placement="feed",
                    copy_text_override="IG copy",
                    asset_refs=[{"kind": "image", "id": "asset-1"}],
                    metadata_json={"locale": "en-US"},
                ),
                MarketingContentItemChannel(channel="instagram", placement="story"),
                MarketingContentItemChannel(channel="threads"),
            ]
        )
        nullable_content_item = MarketingContentItem(
            organization=organization,
            campaign=campaign,
            title="Unassigned Draft",
            content_type="caption",
        )

        session.add_all([content_item, nullable_content_item])
        session.commit()
        session.refresh(content_item)
        session.refresh(nullable_content_item)

        assert content_item.copy_text == "Out now."
        assert content_item.asset_refs == []
        assert content_item.metadata_json == {}
        assert content_item.channels[0].asset_refs == [
            {"kind": "image", "id": "asset-1"}
        ]
        assert content_item.channels[0].metadata_json == {"locale": "en-US"}
        assert content_item.organization == organization
        assert content_item.campaign == campaign
        assert content_item.artist == artist
        assert content_item.release == release
        assert content_item.created_by_user == creator
        assert content_item.created_by_profile == creator_profile
        assert content_item.owner_profile == owner_profile
        assert content_item.approved_by_profile == approver_profile
        assert set(organization.marketing_content_items) == {
            content_item,
            nullable_content_item,
        }
        assert set(campaign.marketing_content_items) == {
            content_item,
            nullable_content_item,
        }
        assert artist.marketing_content_items == [content_item]
        assert release.marketing_content_items == [content_item]
        assert creator.created_marketing_content_items == [content_item]
        assert creator_profile.created_marketing_content_items == [content_item]
        assert owner_profile.owned_marketing_content_items == [content_item]
        assert approver_profile.approved_marketing_content_items == [content_item]
        assert nullable_content_item.artist is None
        assert nullable_content_item.release is None
        assert nullable_content_item.status == MarketingContentItemStatus.draft
        assert nullable_content_item.asset_refs == []
        assert nullable_content_item.metadata_json == {}
        assert nullable_content_item.created_at is not None
        assert nullable_content_item.updated_at is not None
        assert len(content_item.channels) == 3
        assert content_item.channels[2].placement == "default"

        session.add(
            MarketingContentItemChannel(
                marketing_content_item=content_item,
                channel="instagram",
                placement="feed",
            )
        )
        with pytest.raises(IntegrityError):
            session.commit()
        session.rollback()

        content_item_id = content_item.id
        session.delete(content_item)
        session.commit()

        assert (
            session.query(MarketingContentItemChannel)
            .filter_by(marketing_content_item_id=content_item_id)
            .count()
            == 0
        )

        nullable_content_item_id = nullable_content_item.id
        session.delete(campaign)
        session.commit()

        assert session.get(MarketingContentItem, nullable_content_item_id) is None
    engine.dispose()


def test_marketing_content_optional_relationships_set_null_on_delete() -> None:
    engine = create_engine("sqlite:///:memory:")

    @event.listens_for(engine, "connect")
    def _enable_sqlite_foreign_keys(dbapi_connection, _connection_record) -> None:
        cursor = dbapi_connection.cursor()
        cursor.execute("PRAGMA foreign_keys=ON")
        cursor.close()

    MarketingContentItem.metadata.create_all(engine)

    with Session(engine) as session:
        organization = Organization(
            name="Example Label",
            slug="example-label-marketing-content-null",
            owner=User(email="owner-null@example.com"),
        )
        creator = User(email="creator-null@example.com")
        creator_profile = UniversalProfile(
            user=creator,
            slug="marketing-content-creator-null",
        )
        owner_profile = UniversalProfile(
            user=User(email="content-owner-null@example.com"),
            slug="marketing-content-owner-null",
        )
        approver_profile = UniversalProfile(
            user=User(email="content-approver-null@example.com"),
            slug="marketing-content-approver-null",
        )
        artist = Artist(name="Nullable Artist", organization=organization)
        release = Release(
            title="Nullable Single",
            artist=artist,
            organization=organization,
        )
        campaign = Campaign(organization=organization, name="Nullable Campaign")
        content_item = MarketingContentItem(
            organization=organization,
            campaign=campaign,
            artist=artist,
            release=release,
            title="Nullable Associations",
            content_type="caption",
            created_by_user=creator,
            created_by_profile=creator_profile,
            owner_profile=owner_profile,
            approved_by_profile=approver_profile,
        )
        session.add(content_item)
        session.commit()

        content_item_id = content_item.id
        session.delete(artist)
        session.delete(release)
        session.delete(creator)
        session.delete(creator_profile)
        session.delete(owner_profile)
        session.delete(approver_profile)
        session.commit()
        session.expire_all()

        updated = session.get(MarketingContentItem, content_item_id)
        assert updated is not None
        assert updated.artist_id is None
        assert updated.release_id is None
        assert updated.created_by_user_id is None
        assert updated.created_by_profile_id is None
        assert updated.owner_profile_id is None
        assert updated.approved_by_profile_id is None

        session.delete(organization)
        session.commit()

        assert session.get(MarketingContentItem, content_item_id) is None
    engine.dispose()


def test_memberships_define_organization_boundary_constraints() -> None:
    organization_constraint_names = {
        constraint.name for constraint in Organization.__table__.constraints
    }
    table = OrganizationMembership.__table__
    constraint_names = {constraint.name for constraint in table.constraints}
    index_names = {index.name for index in table.indexes}

    assert "uq_organizations_workos_organization_id" in organization_constraint_names
    assert "uq_organization_memberships_organization_id_user_id" in constraint_names
    assert "ix_organization_memberships_organization_id" in index_names
    assert "ix_organization_memberships_user_id" in index_names
    assert MembershipRole.owner.value == "owner"
    assert MembershipRole.guest.value == "guest"
    assert WorkspacePermission.guest.value == "guest"


def test_users_define_workos_identity_without_email_identity_constraint() -> None:
    table = User.__table__
    constraint_names = {constraint.name for constraint in table.constraints}
    index_names = {index.name for index in table.indexes}

    assert "workos_user_id" in table.columns
    assert "first_name" in table.columns
    assert "last_name" in table.columns
    assert "profile_image_url" in table.columns
    assert "uq_users_workos_user_id" in constraint_names
    assert "ix_users_workos_user_id" in index_names
    assert "uq_users_email" not in constraint_names
    assert not table.c.email.primary_key
    assert User.universal_profile.property.uselist is False


def test_universal_profiles_define_user_profile_contract() -> None:
    table = UniversalProfile.__table__
    constraint_names = {constraint.name for constraint in table.constraints}
    index_names = {index.name for index in table.indexes}
    foreign_key_deletions = {
        foreign_key.parent.name: foreign_key.ondelete
        for foreign_key in table.foreign_keys
    }

    assert "id" in table.columns
    assert "user_id" in table.columns
    assert "display_name" in table.columns
    assert "first_name" in table.columns
    assert "last_name" in table.columns
    assert "slug" in table.columns
    assert "headline" in table.columns
    assert "biography" in table.columns
    assert "avatar_url" in table.columns
    assert "location" in table.columns
    assert "timezone" in table.columns
    assert "primary_email" in table.columns
    assert "profile_status" in table.columns
    assert "onboarding_status" in table.columns
    assert "created_at" in table.columns
    assert "updated_at" in table.columns
    assert table.c.id.primary_key
    assert table.c.user_id.nullable is False
    assert table.c.profile_status.server_default is not None
    assert table.c.onboarding_status.server_default is not None
    assert "uq_universal_profiles_user_id" in constraint_names
    assert "uq_universal_profiles_slug" in constraint_names
    assert "ix_universal_profiles_user_id" in index_names
    assert "ix_universal_profiles_slug" in index_names
    assert "ix_universal_profiles_display_name" in index_names
    assert "ix_universal_profiles_primary_email" in index_names
    assert "ix_universal_profiles_profile_status" in index_names
    assert "ix_universal_profiles_onboarding_status" in index_names
    assert foreign_key_deletions == {"user_id": "CASCADE"}
    assert UniversalProfile.user.property.uselist is False
    assert UniversalProfile.attributes.property.uselist is True
    assert UniversalProfile.links.property.uselist is True
    assert UniversalProfile.preference.property.uselist is False
    assert UniversalProfile.artist_profiles.property.uselist is True


def test_artist_profiles_define_domain_extension_contract() -> None:
    table = ArtistProfile.__table__
    constraint_names = {constraint.name for constraint in table.constraints}
    index_names = {index.name for index in table.indexes}
    foreign_key_deletions = {
        foreign_key.parent.name: foreign_key.ondelete
        for foreign_key in table.foreign_keys
    }

    assert "artist_id" in table.columns
    assert "universal_profile_id" in table.columns
    assert "stage_name" in table.columns
    assert "genres" in table.columns
    assert "influences" in table.columns
    assert "biography" not in table.columns
    assert "imagery" in table.columns
    assert "dsp_links" in table.columns
    assert "catalog_references" in table.columns
    assert "creative_metadata" in table.columns
    assert "career_stage" in table.columns
    assert "audience" in table.columns
    assert "preferences" in table.columns
    assert "uq_artist_profiles_artist_id" in constraint_names
    assert "ix_artist_profiles_artist_id" in index_names
    assert "ix_artist_profiles_universal_profile_id" in index_names
    assert "ix_artist_profiles_stage_name" in index_names
    assert "ix_artist_profiles_career_stage" in index_names
    assert table.c.universal_profile_id.nullable is False
    assert foreign_key_deletions == {
        "artist_id": "CASCADE",
        "universal_profile_id": "CASCADE",
    }
    assert table.c.genres.server_default is not None
    assert table.c.imagery.server_default is not None
    assert Artist.profile.property.uselist is False
    assert ArtistProfile.artist.property.uselist is False
    assert ArtistProfile.universal_profile.property.uselist is False


def test_artist_profile_migrations_do_not_delete_unlinked_catalog_data() -> None:
    artist_profile_migration = (
        REPO_ROOT / "packages/database/alembic/versions/202608250200_artist_profiles.py"
    ).read_text()
    module_architecture_migration = (
        REPO_ROOT
        / "packages/database/alembic/versions"
        / "202608250300_profile_module_architecture.py"
    ).read_text()

    assert "SELECT id, name FROM artists" not in artist_profile_migration
    assert "DELETE FROM artist_profiles" not in module_architecture_migration
    assert "universal_profile_id IS NULL" in module_architecture_migration
    assert "Cannot make artist_profiles.universal_profile_id non-null" in (
        module_architecture_migration
    )
    assert "SET biography = (" in (module_architecture_migration)


def test_campaign_domain_migration_preserves_release_id_and_backfills_links() -> None:
    campaign_migration = (
        REPO_ROOT
        / "packages/database/alembic/versions/202608271000_campaign_domain_contract.py"
    ).read_text()

    assert 'op.drop_column("campaigns", "release_id")' not in campaign_migration
    assert "INSERT INTO campaign_releases" in campaign_migration
    assert "SELECT id, release_id, 'primary'" in campaign_migration
    assert "WHERE release_id IS NOT NULL" in campaign_migration
    assert 'server_default="other"' in campaign_migration
    assert 'server_default="draft"' in campaign_migration
    assert "ix_campaigns_organization_id_created_by_user_id" in campaign_migration
    assert "ix_campaigns_organization_id_created_by_profile_id" in campaign_migration
    assert "ix_campaigns_organization_id_start_date" in campaign_migration
    assert "ix_campaigns_organization_id_target_end_date" in campaign_migration


def test_campaign_relationship_migration_backfills_primary_artist_links() -> None:
    relationship_migration = (
        REPO_ROOT
        / "packages/database/alembic/versions/202608271100_campaign_relationships.py"
    ).read_text()

    assert "campaign_artists" in relationship_migration
    assert "campaign_members" in relationship_migration
    assert "workspace_membership_id" in relationship_migration
    assert "INSERT INTO campaign_artists" in relationship_migration
    assert "SELECT id, primary_artist_id, 'primary', 0" in relationship_migration
    assert "WHERE primary_artist_id IS NOT NULL" in relationship_migration
    assert 'op.drop_column("campaigns", "primary_artist_id")' not in (
        relationship_migration
    )
    assert "role ==" not in relationship_migration


def test_profile_attributes_define_extensible_profile_metadata() -> None:
    table = ProfileAttribute.__table__
    constraint_names = {constraint.name for constraint in table.constraints}
    index_names = {index.name for index in table.indexes}
    foreign_key_deletions = {
        foreign_key.parent.name: foreign_key.ondelete
        for foreign_key in table.foreign_keys
    }

    assert "profile_id" in table.columns
    assert "attribute_type" in table.columns
    assert "label" in table.columns
    assert "value" in table.columns
    assert "source" in table.columns
    assert "is_primary" in table.columns
    assert "sort_order" in table.columns
    assert "metadata" in table.columns
    assert "uq_profile_attributes_profile_id_type_value" in constraint_names
    assert "ix_profile_attributes_profile_id" in index_names
    assert "ix_profile_attributes_attribute_type" in index_names
    assert "ix_profile_attributes_profile_id_type" in index_names
    assert foreign_key_deletions == {"profile_id": "CASCADE"}
    assert table.c.source.server_default is not None
    assert table.c.is_primary.server_default is not None
    assert table.c.metadata.server_default is not None
    assert ProfileAttribute.profile.property.uselist is False


def test_profile_links_define_structured_external_links() -> None:
    table = ProfileLink.__table__
    constraint_names = {constraint.name for constraint in table.constraints}
    index_names = {index.name for index in table.indexes}
    foreign_key_deletions = {
        foreign_key.parent.name: foreign_key.ondelete
        for foreign_key in table.foreign_keys
    }

    assert "profile_id" in table.columns
    assert "link_type" in table.columns
    assert "label" in table.columns
    assert "url" in table.columns
    assert "username" in table.columns
    assert "external_id" in table.columns
    assert "status" in table.columns
    assert "is_primary" in table.columns
    assert "sort_order" in table.columns
    assert "metadata" in table.columns
    assert "uq_profile_links_profile_id_type_url" in constraint_names
    assert "ix_profile_links_profile_id" in index_names
    assert "ix_profile_links_link_type" in index_names
    assert "ix_profile_links_profile_id_type" in index_names
    assert "ix_profile_links_status" in index_names
    assert foreign_key_deletions == {"profile_id": "CASCADE"}
    assert table.c.status.server_default is not None
    assert table.c.metadata.server_default is not None
    assert ProfileLink.profile.property.uselist is False


def test_profile_preferences_define_structured_preference_contract() -> None:
    table = ProfilePreference.__table__
    constraint_names = {constraint.name for constraint in table.constraints}
    index_names = {index.name for index in table.indexes}
    foreign_key_deletions = {
        foreign_key.parent.name: foreign_key.ondelete
        for foreign_key in table.foreign_keys
    }

    assert "profile_id" in table.columns
    assert "locale" in table.columns
    assert "timezone" in table.columns
    assert "default_workspace_id" in table.columns
    assert "email_notifications_enabled" in table.columns
    assert "push_notifications_enabled" in table.columns
    assert "sms_notifications_enabled" in table.columns
    assert "marketing_notifications_enabled" in table.columns
    assert "interface_theme" in table.columns
    assert "interface_density" in table.columns
    assert "notification_preferences" in table.columns
    assert "interface_preferences" in table.columns
    assert "integration_preferences" in table.columns
    assert "uq_profile_preferences_profile_id" in constraint_names
    assert "ix_profile_preferences_profile_id" in index_names
    assert "ix_profile_preferences_locale" in index_names
    assert "ix_profile_preferences_timezone" in index_names
    assert "ix_profile_preferences_default_workspace_id" in index_names
    assert foreign_key_deletions == {
        "profile_id": "CASCADE",
        "default_workspace_id": "SET NULL",
    }
    assert table.c.email_notifications_enabled.server_default is not None
    assert table.c.notification_preferences.server_default is not None
    assert ProfilePreference.profile.property.uselist is False


def test_workspace_memberships_define_profile_workspace_contract() -> None:
    table = WorkspaceMembership.__table__
    constraint_names = {constraint.name for constraint in table.constraints}
    index_names = {index.name for index in table.indexes}
    foreign_key_deletions = {
        foreign_key.parent.name: foreign_key.ondelete
        for foreign_key in table.foreign_keys
    }

    assert "id" in table.columns
    assert "workspace_id" in table.columns
    assert "profile_id" in table.columns
    assert "organization_membership_id" in table.columns
    assert "status" in table.columns
    assert "invited_by" in table.columns
    assert "joined_at" in table.columns
    assert "created_at" in table.columns
    assert "updated_at" in table.columns
    assert "user_id" not in table.columns
    assert "uq_workspace_memberships_workspace_id_profile_id" in constraint_names
    assert "uq_workspace_memberships_organization_membership_id" in constraint_names
    assert "ix_workspace_memberships_workspace_id" in index_names
    assert "ix_workspace_memberships_profile_id" in index_names
    assert "ix_workspace_memberships_status" in index_names
    assert foreign_key_deletions == {
        "workspace_id": "CASCADE",
        "profile_id": "CASCADE",
        "organization_membership_id": "SET NULL",
        "invited_by": "SET NULL",
    }
    assert table.c.status.server_default is not None
    assert WorkspaceMembership.profile.property.uselist is False
    assert WorkspaceMembership.workspace.property.uselist is False
    assert WorkspaceMembership.organization_membership.property.uselist is False
    assert WorkspaceMembership.role_assignments.property.uselist is True


def test_roles_define_extensible_workspace_role_registry() -> None:
    table = Role.__table__
    constraint_names = {constraint.name for constraint in table.constraints}
    index_names = {index.name for index in table.indexes}
    foreign_key_deletions = {
        foreign_key.parent.name: foreign_key.ondelete
        for foreign_key in table.foreign_keys
    }

    assert "id" in table.columns
    assert "workspace_id" in table.columns
    assert "key" in table.columns
    assert "name" in table.columns
    assert "display_name" in table.columns
    assert "description" in table.columns
    assert "is_system_role" in table.columns
    assert "system_role" in table.columns
    assert "created_at" in table.columns
    assert "updated_at" in table.columns
    assert table.c.id.primary_key
    assert table.c.workspace_id.nullable is True
    assert table.c.name.nullable is False
    assert table.c.is_system_role.server_default is not None
    assert table.c.system_role.server_default is not None
    assert "uq_roles_key" not in constraint_names
    assert "uq_roles_system_key" in index_names
    assert "uq_roles_workspace_id_key" in index_names
    assert "ix_roles_workspace_id" in index_names
    assert "ix_roles_workspace_id_key" in index_names
    assert "ix_roles_key" in index_names
    assert "ix_roles_is_system_role" in index_names
    assert "ix_roles_system_role" in index_names
    assert foreign_key_deletions == {"workspace_id": "CASCADE"}
    assert Role.workspace.property.uselist is False
    assert Role.workspace_membership_assignments.property.uselist is True
    assert Role.capability_links.property.uselist is True


def test_role_prompt_fields_preserve_legacy_display_fields() -> None:
    role_from_legacy_fields = Role(
        key="custom_legacy",
        display_name="Custom Legacy",
        description="Legacy construction remains supported.",
        system_role=True,
    )
    role_from_prompt_fields = Role(
        key="custom_prompt",
        name="Custom Prompt",
        description="Prompt construction is supported.",
        is_system_role=True,
    )

    assert role_from_legacy_fields.name == "Custom Legacy"
    assert role_from_legacy_fields.is_system_role is True
    assert role_from_prompt_fields.display_name == "Custom Prompt"
    assert role_from_prompt_fields.system_role is True


def test_workspace_custom_roles_are_workspace_scoped() -> None:
    engine = create_engine("sqlite:///:memory:")
    Role.metadata.create_all(engine)

    with Session(engine) as session:
        first_workspace = Organization(
            name="First Label",
            slug="first-role-scope-label",
            owner=User(email="first-role-scope-owner@example.com"),
        )
        second_workspace = Organization(
            name="Second Label",
            slug="second-role-scope-label",
            owner=User(email="second-role-scope-owner@example.com"),
        )
        session.add_all(
            [
                Role(
                    workspace=first_workspace,
                    key="catalog_admin",
                    name="Catalog Admin",
                    description="First workspace role.",
                ),
                Role(
                    workspace=second_workspace,
                    key="catalog_admin",
                    name="Catalog Admin",
                    description="Second workspace role.",
                ),
            ]
        )

        session.commit()

        assert session.query(Role).filter_by(key="catalog_admin").count() == 2
    engine.dispose()


def test_default_roles_match_initial_system_catalog() -> None:
    roles_by_key = {role.key: role for role in DEFAULT_ROLES}

    assert tuple(roles_by_key) == (
        "owner",
        "admin",
        "member",
        "artist",
        "a_and_r",
        "manager",
        "legal",
        "marketing",
        "finance",
        "producer",
    )
    assert all(role.system_role for role in DEFAULT_ROLES)
    assert all(role.key for role in DEFAULT_ROLES)
    assert roles_by_key["a_and_r"].display_name == "A&R"


def test_capabilities_define_action_catalog() -> None:
    table = CapabilityModel.__table__
    constraint_names = {constraint.name for constraint in table.constraints}
    index_names = {index.name for index in table.indexes}

    assert "id" in table.columns
    assert "key" in table.columns
    assert "display_name" in table.columns
    assert "description" in table.columns
    assert "system_capability" in table.columns
    assert "created_at" in table.columns
    assert "updated_at" in table.columns
    assert table.c.id.primary_key
    assert table.c.system_capability.server_default is not None
    assert "uq_capabilities_key" in constraint_names
    assert "ix_capabilities_key" in index_names
    assert "ix_capabilities_system_capability" in index_names
    assert CapabilityModel.role_links.property.uselist is True


def test_default_capabilities_are_specific_actions() -> None:
    capability_keys = {capability.key for capability in DEFAULT_CAPABILITIES}

    assert {
        "workspace.view",
        "workspace.update",
        "workspace.member.view",
        "workspace.member.invite",
        "workspace.member.roles.manage",
        "workspace.member.remove",
        "role.view",
        "role.create",
        "role.update",
        "role.delete",
        "role.assign",
        "profile.view",
        "profile.edit",
        "artist.profile.view",
        "artist.profile.create",
        "artist.profile.edit",
        "artist.profile.delete",
        "ar.scouting.view",
        "ar.scouting.create",
        "ar.evaluation.view",
        "ar.evaluation.create",
        "ar.signing.approve",
        "release.view",
        "release.create",
        "release.edit",
        "release.approve",
        "marketing.campaign.view",
        "marketing.campaign.create",
        "marketing.campaign.edit",
        "marketing.campaign.approve",
        "marketing.account.view",
        "marketing.account.manage",
        "contract.view",
        "contract.create",
        "contract.edit",
        "contract.review",
        "contract.approve",
        "contract.execute",
        "royalty.view",
        "royalty.calculate",
        "royalty.statement.view",
        "royalty.statement.create",
        "finance.view",
        "finance.report.view",
        "finance.payment.view",
        "finance.payment.approve",
        "analytics.view",
        "analytics.create",
        "marketing.content.view",
        "marketing.content.create",
        "marketing.content.edit",
        "marketing.content.archive",
        "marketing.content.submit_for_review",
        "marketing.content.approve",
    } <= capability_keys
    assert all(capability.system_capability for capability in DEFAULT_CAPABILITIES)
    assert len(capability_keys) == len(DEFAULT_CAPABILITIES)
    assert all(
        is_valid_capability_identifier(capability.key)
        for capability in DEFAULT_CAPABILITIES
    )


def test_default_role_capability_mapping_references_configured_registries() -> None:
    role_keys = {role.key for role in DEFAULT_ROLES}
    capability_keys = {capability.key for capability in DEFAULT_CAPABILITIES}

    assert set(DEFAULT_ROLE_CAPABILITY_ASSOCIATIONS["owner"]) == capability_keys
    assert "workspace.update" in DEFAULT_ROLE_CAPABILITY_ASSOCIATIONS["admin"]
    assert "role.assign" in DEFAULT_ROLE_CAPABILITY_ASSOCIATIONS["admin"]
    assert {
        "marketing.account.view",
        "marketing.account.manage",
    } <= set(DEFAULT_ROLE_CAPABILITY_ASSOCIATIONS["admin"])
    assert {
        "marketing.account.view",
        "marketing.account.manage",
    } <= set(DEFAULT_ROLE_CAPABILITY_ASSOCIATIONS["marketing"])
    assert {
        "marketing.account.view",
        "marketing.account.manage",
    } <= set(DEFAULT_ROLE_CAPABILITY_ASSOCIATIONS["manager"])
    assert "marketing.account.view" in DEFAULT_ROLE_CAPABILITY_ASSOCIATIONS["member"]
    assert "marketing.account.view" in DEFAULT_ROLE_CAPABILITY_ASSOCIATIONS["artist"]
    assert "marketing.account.view" in DEFAULT_ROLE_CAPABILITY_ASSOCIATIONS["a_and_r"]
    assert (
        "marketing.account.manage" not in DEFAULT_ROLE_CAPABILITY_ASSOCIATIONS["member"]
    )
    assert (
        "marketing.account.manage" not in DEFAULT_ROLE_CAPABILITY_ASSOCIATIONS["artist"]
    )
    assert (
        "marketing.account.manage"
        not in DEFAULT_ROLE_CAPABILITY_ASSOCIATIONS["a_and_r"]
    )
    assert {
        "marketing.content.view",
        "marketing.content.create",
        "marketing.content.edit",
        "marketing.content.archive",
        "marketing.content.submit_for_review",
        "marketing.content.approve",
    } <= set(DEFAULT_ROLE_CAPABILITY_ASSOCIATIONS["admin"])
    assert {
        "marketing.content.view",
        "marketing.content.create",
        "marketing.content.edit",
        "marketing.content.archive",
        "marketing.content.submit_for_review",
        "marketing.content.approve",
    } <= set(DEFAULT_ROLE_CAPABILITY_ASSOCIATIONS["marketing"])
    assert {
        "marketing.content.view",
        "marketing.content.create",
        "marketing.content.edit",
        "marketing.content.archive",
        "marketing.content.submit_for_review",
    } <= set(DEFAULT_ROLE_CAPABILITY_ASSOCIATIONS["manager"])
    assert (
        "marketing.content.approve"
        not in DEFAULT_ROLE_CAPABILITY_ASSOCIATIONS["manager"]
    )
    assert "marketing.content.view" in DEFAULT_ROLE_CAPABILITY_ASSOCIATIONS["member"]
    assert "marketing.content.view" in DEFAULT_ROLE_CAPABILITY_ASSOCIATIONS["artist"]
    assert "marketing.content.view" in DEFAULT_ROLE_CAPABILITY_ASSOCIATIONS["a_and_r"]
    assert (
        "finance.payment.approve" not in DEFAULT_ROLE_CAPABILITY_ASSOCIATIONS["admin"]
    )
    assert "contract.execute" not in DEFAULT_ROLE_CAPABILITY_ASSOCIATIONS["admin"]
    assert "role.assign" not in DEFAULT_ROLE_CAPABILITY_ASSOCIATIONS["artist"]
    assert DEFAULT_ROLE_CAPABILITY_ASSOCIATIONS["legal"] == (
        "governance.view",
        "profile.view",
        "profile.edit",
        "contract.view",
        "contract.create",
        "contract.edit",
        "contract.review",
        "contract.approve",
    )
    assert "contract.execute" not in DEFAULT_ROLE_CAPABILITY_ASSOCIATIONS["legal"]
    assert set(DEFAULT_ROLE_CAPABILITY_ASSOCIATIONS) <= role_keys
    assert {
        capability_key
        for capability_keys_for_role in DEFAULT_ROLE_CAPABILITY_ASSOCIATIONS.values()
        for capability_key in capability_keys_for_role
    } <= capability_keys


def test_system_role_bootstrap_is_idempotent() -> None:
    engine = create_engine("sqlite:///:memory:")
    RoleCapability.metadata.create_all(engine)

    with engine.begin() as connection:
        seed_system_roles_and_capabilities(connection)
        seed_system_roles_and_capabilities(connection)

    with Session(engine) as session:
        assert session.query(Role).filter_by(workspace_id=None).count() == len(
            DEFAULT_ROLES
        )
        assert session.query(CapabilityModel).count() == len(DEFAULT_CAPABILITIES)

        roles_by_key = {
            role.key: role
            for role in session.query(Role).filter_by(workspace_id=None).all()
        }
        assert roles_by_key["owner"].is_system_role is True
        assert roles_by_key["owner"].system_role is True
        assert roles_by_key["owner"].workspace_id is None

        expected_link_count = sum(
            len(capability_keys)
            for capability_keys in DEFAULT_ROLE_CAPABILITY_ASSOCIATIONS.values()
        )
        assert session.query(RoleCapability).count() == expected_link_count
        assert len({role.key for role in roles_by_key.values()}) == len(DEFAULT_ROLES)
    engine.dispose()


def test_system_role_bootstrap_updates_existing_stable_role_id() -> None:
    engine = create_engine("sqlite:///:memory:")
    RoleCapability.metadata.create_all(engine)
    ar_role = next(role for role in DEFAULT_ROLES if role.key == "a_and_r")

    with Session(engine) as session:
        session.add(
            Role(
                id=UUID(ar_role.id),
                workspace_id=None,
                key="a&r",
                name="A and R",
                display_name="A and R",
                description="Legacy key.",
                system_role=True,
                is_system_role=True,
            )
        )
        session.commit()

    with engine.begin() as connection:
        seed_system_roles_and_capabilities(connection)

    with Session(engine) as session:
        assert session.query(Role).filter_by(key="a&r").count() == 0
        normalized_role = session.query(Role).filter_by(key="a_and_r").one()
        assert normalized_role.id == UUID(ar_role.id)
        assert normalized_role.display_name == "A&R"
        assert normalized_role.is_system_role is True
        assert (
            session.query(RoleCapability).filter_by(role_id=normalized_role.id).count()
        )
    engine.dispose()


def test_workspace_membership_roles_define_many_to_many_assignment() -> None:
    table = WorkspaceMembershipRole.__table__
    constraint_names = {constraint.name for constraint in table.constraints}
    index_names = {index.name for index in table.indexes}
    foreign_key_deletions = {
        foreign_key.parent.name: foreign_key.ondelete
        for foreign_key in table.foreign_keys
    }

    assert "id" in table.columns
    assert "membership_id" in table.columns
    assert "role_id" in table.columns
    assert "assigned_by" in table.columns
    assert "assigned_at" in table.columns
    assert "metadata" in table.columns
    assert "created_at" in table.columns
    assert "pk_workspace_membership_roles" in constraint_names
    assert "uq_workspace_membership_roles_membership_id_role_id" in constraint_names
    assert "ix_workspace_membership_roles_membership_id" in index_names
    assert "ix_workspace_membership_roles_role_id" in index_names
    assert "ix_workspace_membership_roles_assigned_by" in index_names
    assert "ix_workspace_membership_roles_assigned_at" in index_names
    assert foreign_key_deletions == {
        "membership_id": "CASCADE",
        "role_id": "CASCADE",
        "assigned_by": "SET NULL",
    }
    assert WorkspaceMembershipRole.workspace_membership.property.uselist is False
    assert WorkspaceMembershipRole.role.property.uselist is False


def test_deleting_role_assignment_does_not_delete_workspace_membership() -> None:
    engine = create_engine("sqlite:///:memory:")
    WorkspaceMembershipRole.metadata.create_all(engine)

    with Session(engine) as session:
        workspace = Organization(
            name="Example Label",
            slug="example-role-assignment-label",
            owner=User(email="owner-role-assignment@example.com"),
        )
        profile = UniversalProfile(
            user=User(email="member-role-assignment@example.com"),
            slug="role-assignment-member",
        )
        role = Role(
            key="assignment_test",
            name="Assignment Test",
            description="Assignment deletion test.",
        )
        membership = WorkspaceMembership(workspace=workspace, profile=profile)
        assignment = WorkspaceMembershipRole(
            workspace_membership=membership,
            role=role,
        )
        session.add(assignment)
        session.commit()
        membership_id = membership.id
        assignment_id = assignment.id

        session.delete(assignment)
        session.commit()

        assert session.get(WorkspaceMembershipRole, assignment_id) is None
        assert session.get(WorkspaceMembership, membership_id) is not None
    engine.dispose()


def test_role_capabilities_define_many_to_many_assignment() -> None:
    table = RoleCapability.__table__
    constraint_names = {constraint.name for constraint in table.constraints}
    index_names = {index.name for index in table.indexes}
    foreign_key_deletions = {
        foreign_key.parent.name: foreign_key.ondelete
        for foreign_key in table.foreign_keys
    }

    assert "id" in table.columns
    assert "role_id" in table.columns
    assert "capability_id" in table.columns
    assert "source" in table.columns
    assert "created_at" in table.columns
    assert "pk_role_capabilities" in constraint_names
    assert "uq_role_capabilities_role_id_capability_id" in constraint_names
    assert "ix_role_capabilities_role_id" in index_names
    assert "ix_role_capabilities_capability_id" in index_names
    assert "ix_role_capabilities_source" in index_names
    assert foreign_key_deletions == {
        "role_id": "CASCADE",
        "capability_id": "CASCADE",
    }
    assert table.c.source.server_default is not None
    assert RoleCapability.role.property.uselist is False
    assert RoleCapability.capability.property.uselist is False


def test_workspace_membership_derives_capabilities_from_assigned_roles() -> None:
    engine = create_engine("sqlite:///:memory:")
    RoleCapability.metadata.create_all(engine)

    with Session(engine) as session:
        workspace = Organization(
            name="Example Label",
            slug="example-label",
            owner=User(email="owner@example.com"),
        )
        profile = UniversalProfile(
            user=User(email="member@example.com"),
            slug="member-profile",
        )
        role = Role(
            key="legal",
            display_name="Legal",
            description="Legal role.",
        )
        capability = CapabilityModel(
            key="contract.approve",
            display_name="Approve contracts",
            description="Approve contracts.",
        )
        membership = WorkspaceMembership(workspace=workspace, profile=profile)
        membership.role_assignments.append(WorkspaceMembershipRole(role=role))
        role.capability_links.append(RoleCapability(capability=capability))
        session.add(membership)
        session.commit()
        session.refresh(membership)

        assert membership.role_keys == ("legal",)
        assert membership.capability_keys == ("contract.approve",)
    engine.dispose()


def test_universal_profile_creation_and_relationship() -> None:
    engine = create_engine("sqlite:///:memory:")
    UniversalProfile.metadata.create_all(engine)

    with Session(engine) as session:
        user = User(email="profile@example.com", workos_user_id="user_profile")
        profile = UniversalProfile(
            user=user,
            display_name="Profile Owner",
            slug="profile-owner",
            headline="Label operator",
            primary_email="contact@example.com",
        )
        session.add(profile)
        session.commit()
        session.refresh(user)

        assert profile.id is not None
        assert user.universal_profile == profile
        assert profile.user == user
        assert profile.profile_status == "active"
        assert profile.onboarding_status == "not_started"
    engine.dispose()


def test_artist_profile_extends_universal_profile_without_replacing_artist() -> None:
    engine = create_engine("sqlite:///:memory:")
    ArtistProfile.metadata.create_all(engine)

    with Session(engine) as session:
        owner = User(email="owner@example.com")
        universal_profile = UniversalProfile(
            user=User(email="artist@example.com"),
            display_name="Legal Name",
            slug="artist-legal-profile",
            primary_email="artist@example.com",
        )
        organization = Organization(
            name="Example Label",
            slug="example-label",
            owner=owner,
        )
        artist = Artist(name="Legacy Artist Name", organization=organization)
        artist_profile = ArtistProfile(
            artist=artist,
            universal_profile=universal_profile,
            stage_name="Stage Name",
            genres=["pop", "dance"],
            influences=["classic disco"],
            imagery={"avatar": "https://cdn.example.com/artist.jpg"},
            dsp_links={"spotify": "https://open.spotify.com/artist/example"},
            catalog_references=["cat-001"],
            creative_metadata={"mood": "bright"},
            career_stage="emerging",
            audience={"markets": ["US"]},
            preferences={"release_cadence": "monthly"},
        )
        session.add(artist_profile)
        session.commit()
        session.refresh(artist)
        session.refresh(universal_profile)

        assert artist.name == "Legacy Artist Name"
        assert artist.profile == artist_profile
        assert artist.profile.stage_name == "Stage Name"
        assert artist.profile.genres == ["pop", "dance"]
        assert universal_profile.display_name == "Legal Name"
        assert universal_profile.artist_profiles == [artist_profile]
        assert universal_profile.profile_modules == {"artist": [artist_profile]}
    engine.dispose()


def test_social_account_connections_support_core_connection_shapes() -> None:
    engine = create_engine("sqlite:///:memory:")
    SocialAccountConnection.metadata.create_all(engine)

    token_expiry = (datetime.now(UTC) + timedelta(days=30)).replace(tzinfo=None)
    with Session(engine) as session:
        owner = User(email="social-owner@example.com")
        creator_profile = UniversalProfile(
            user=owner,
            display_name="Social Owner",
            slug="social-owner",
        )
        organization = Organization(
            name="Social Label",
            slug="social-label",
            owner=owner,
        )
        artist_profile = ArtistProfile(
            artist=Artist(name="Social Artist", organization=organization),
            universal_profile=UniversalProfile(
                user=User(email="artist-social@example.com"),
                slug="artist-social",
            ),
            stage_name="Social Artist",
        )
        assisted = SocialAccountConnection(
            organization=organization,
            provider="instagram",
            username="label_handle",
            display_name="Label Handle",
            profile_url="https://instagram.com/label_handle",
            connection_method=SocialAccountConnectionMethod.assisted,
            status=SocialAccountConnectionStatus.pending,
            capabilities=["manual_publish", "manual_metrics"],
            provider_metadata={"notes": "waiting on invite"},
            created_by_user=owner,
            created_by_profile=creator_profile,
        )
        direct_api = SocialAccountConnection(
            organization=organization,
            artist_profile=artist_profile,
            provider="tiktok",
            external_account_id="tt_123",
            username="artist_handle",
            connection_method=SocialAccountConnectionMethod.direct_api,
            status=SocialAccountConnectionStatus.connected,
            capabilities=[
                "profile_read",
                "account_analytics_read",
                "content_publish",
            ],
            credential_ref="vault://social/tiktok/tt_123",
            token_expires_at=token_expiry,
            provider_metadata={"scopes": ["user.info.basic"]},
        )
        third_party = SocialAccountConnection(
            organization=organization,
            provider="youtube",
            external_account_id="yt_123",
            connection_method=SocialAccountConnectionMethod.third_party,
            status=SocialAccountConnectionStatus.limited,
            capabilities=["profile_read", "post_analytics_read"],
            provider_metadata={"broker": "partner-platform"},
        )
        session.add_all([assisted, direct_api, third_party])
        session.commit()

        session.refresh(organization)
        session.refresh(artist_profile)
        assert assisted.artist_profile_id is None
        assert direct_api.artist_profile == artist_profile
        assert artist_profile.social_account_connections == [direct_api]
        assert len(organization.social_account_connections) == 3
        assert direct_api.connection_method is SocialAccountConnectionMethod.direct_api
        assert (
            third_party.connection_method is SocialAccountConnectionMethod.third_party
        )
        assert third_party.status is SocialAccountConnectionStatus.limited
        assert direct_api.capabilities == [
            "profile_read",
            "account_analytics_read",
            "content_publish",
        ]
        assert third_party.provider_metadata == {"broker": "partner-platform"}
        assert direct_api.credential_ref == "vault://social/tiktok/tt_123"
        assert direct_api.token_expires_at == token_expiry
        assert assisted.created_by_user == owner
        assert assisted.created_by_profile == creator_profile
        assert assisted.created_at is not None
        assert assisted.updated_at is not None
    engine.dispose()


def test_social_account_connections_do_not_define_secret_columns() -> None:
    column_names = set(SocialAccountConnection.__table__.columns.keys())

    assert "credential_ref" in column_names
    assert "access_token" not in column_names
    assert "refresh_token" not in column_names
    assert "provider_password" not in column_names
    assert "oauth_authorization_code" not in column_names
    assert "client_secret" not in column_names


def test_social_account_connection_model_sanitizes_secret_bearing_fields() -> None:
    connection = SocialAccountConnection(
        organization_id=uuid4(),
        provider="instagram",
        provider_metadata={
            "avatar_url": "https://cdn.example/avatar.png",
            "access_token": "SECRET",
            "nested": {
                "refresh-token": "SECRET",
                "safe": "kept",
            },
        },
        last_error_message="Authorization: Bearer secret-token access_token=secret",
    )

    assert connection.provider_metadata == {
        "avatar_url": "https://cdn.example/avatar.png",
        "nested": {"safe": "kept"},
    }
    assert connection.last_error_message == (
        "Authorization: Bearer [redacted] access_token=[redacted]"
    )


def test_social_account_connections_enforce_external_account_uniqueness() -> None:
    engine = create_engine("sqlite:///:memory:")
    SocialAccountConnection.metadata.create_all(engine)

    with Session(engine) as session:
        first_owner = User(email="first-social-owner@example.com")
        first_org = Organization(
            name="First Social Label",
            slug="first-social-label",
            owner=first_owner,
        )
        second_org = Organization(
            name="Second Social Label",
            slug="second-social-label",
            owner=User(email="second-social-owner@example.com"),
        )
        session.add_all(
            [
                SocialAccountConnection(
                    organization=first_org,
                    provider="instagram",
                    external_account_id="ig_123",
                ),
                SocialAccountConnection(
                    organization=second_org,
                    provider="instagram",
                    external_account_id="ig_123",
                ),
                SocialAccountConnection(
                    organization=first_org,
                    provider="tiktok",
                    external_account_id="ig_123",
                ),
                SocialAccountConnection(
                    organization=first_org,
                    provider="instagram",
                    external_account_id="ig_123",
                    connection_method=SocialAccountConnectionMethod.direct_api,
                ),
            ]
        )
        session.commit()

        session.add(
            SocialAccountConnection(
                organization=first_org,
                provider="instagram",
                external_account_id="ig_123",
            )
        )
        with pytest.raises(IntegrityError):
            session.commit()
    engine.dispose()


def test_social_account_connections_allow_nullable_external_account_ids() -> None:
    engine = create_engine("sqlite:///:memory:")
    SocialAccountConnection.metadata.create_all(engine)

    with Session(engine) as session:
        organization = Organization(
            name="Nullable External Label",
            slug="nullable-external-label",
            owner=User(email="nullable-external-owner@example.com"),
        )
        session.add_all(
            [
                SocialAccountConnection(
                    organization=organization,
                    provider="instagram",
                    connection_method=SocialAccountConnectionMethod.assisted,
                    username="first_assisted",
                ),
                SocialAccountConnection(
                    organization=organization,
                    provider="instagram",
                    connection_method=SocialAccountConnectionMethod.assisted,
                    username="second_assisted",
                ),
            ]
        )
        session.commit()

        assert (
            session.query(SocialAccountConnection)
            .filter_by(organization_id=organization.id, provider="instagram")
            .count()
            == 2
        )
    engine.dispose()


def test_social_accounts_allow_external_replacement_after_disconnect() -> None:
    engine = create_engine("sqlite:///:memory:")
    SocialAccountConnection.metadata.create_all(engine)

    with Session(engine) as session:
        organization = Organization(
            name="Disconnected External Label",
            slug="disconnected-external-label",
            owner=User(email="disconnected-external-owner@example.com"),
        )
        session.add(
            SocialAccountConnection(
                organization=organization,
                provider="instagram",
                external_account_id="ig_123",
                status=SocialAccountConnectionStatus.disconnected,
            )
        )
        session.commit()

        replacement = SocialAccountConnection(
            organization=organization,
            provider="instagram",
            external_account_id="ig_123",
            status=SocialAccountConnectionStatus.connected,
        )
        session.add(replacement)
        session.commit()

        assert (
            session.query(SocialAccountConnection)
            .filter_by(organization_id=organization.id, provider="instagram")
            .count()
            == 2
        )
    engine.dispose()


def test_social_account_connections_foreign_key_behavior() -> None:
    engine = create_engine("sqlite:///:memory:")

    @event.listens_for(engine, "connect")
    def _enable_sqlite_foreign_keys(dbapi_connection, _connection_record) -> None:
        dbapi_connection.execute("PRAGMA foreign_keys=ON")

    SocialAccountConnection.metadata.create_all(engine)

    with Session(engine) as session:
        owner = User(email="fk-owner@example.com")
        creator_user = User(email="fk-creator@example.com")
        creator_profile = UniversalProfile(user=creator_user, slug="fk-creator")
        organization = Organization(name="FK Label", slug="fk-label", owner=owner)
        artist_profile = ArtistProfile(
            artist=Artist(name="FK Artist", organization=organization),
            universal_profile=UniversalProfile(
                user=User(email="fk-artist@example.com"),
                slug="fk-artist",
            ),
        )
        connection = SocialAccountConnection(
            organization=organization,
            artist_profile=artist_profile,
            provider="instagram",
            external_account_id="ig_fk",
            created_by_user=creator_user,
            created_by_profile=creator_profile,
        )
        session.add(connection)
        session.commit()

        session.delete(artist_profile)
        session.delete(creator_profile)
        session.commit()
        session.refresh(connection)
        assert connection.artist_profile_id is None
        assert connection.created_by_profile_id is None

        session.delete(creator_user)
        session.commit()
        session.refresh(connection)
        assert connection.created_by_user_id is None

        connection_id = connection.id
        session.delete(organization)
        session.commit()
        assert session.get(SocialAccountConnection, connection_id) is None
    engine.dispose()


def test_social_account_connection_schema_indexes_and_migration_contract() -> None:
    table = SocialAccountConnection.__table__
    column_names = set(table.columns.keys())
    index_names = {index.name for index in table.indexes}
    foreign_key_deletions = {
        foreign_key.parent.name: foreign_key.ondelete
        for foreign_key in table.foreign_keys
    }
    unique_index = next(
        index
        for index in table.indexes
        if index.name == "uq_social_account_connections_org_provider_external"
    )
    migration = (
        REPO_ROOT
        / "packages/database/alembic/versions"
        / "202609051900_social_account_connections.py"
    ).read_text()
    identity_migration = (
        REPO_ROOT
        / "packages/database/alembic/versions"
        / "202609061500_social_account_connection_method_identity.py"
    ).read_text()

    assert column_names == {
        "id",
        "organization_id",
        "artist_profile_id",
        "provider",
        "external_account_id",
        "username",
        "display_name",
        "profile_url",
        "connection_method",
        "status",
        "capabilities",
        "credential_ref",
        "token_expires_at",
        "last_synced_at",
        "last_health_checked_at",
        "last_error_code",
        "last_error_message",
        "provider_metadata",
        "created_by_user_id",
        "created_by_profile_id",
        "created_at",
        "updated_at",
    }
    assert index_names >= {
        "ix_social_account_connections_organization_id",
        "ix_social_account_connections_organization_provider",
        "ix_social_account_connections_organization_status",
        "ix_social_account_connections_organization_artist_profile",
        "ix_social_account_connections_provider_external_account",
        "uq_social_account_connections_org_provider_external",
    }
    assert unique_index.unique is True
    assert [column.name for column in unique_index.columns] == [
        "organization_id",
        "provider",
        "connection_method",
        "external_account_id",
    ]
    assert unique_index.dialect_options["sqlite"]["where"] is not None
    assert unique_index.dialect_options["postgresql"]["where"] is not None
    assert foreign_key_deletions == {
        "organization_id": "CASCADE",
        "artist_profile_id": "SET NULL",
        "created_by_user_id": "SET NULL",
        "created_by_profile_id": "SET NULL",
    }
    assert 'down_revision: str | None = "202609031500"' in migration
    assert 'down_revision: str | None = "202609061300"' in identity_migration
    assert "external_account_id IS NOT NULL" in migration
    assert '"connection_method"' in identity_migration
    assert "status != 'disconnected'" in migration
    assert "status != 'disconnected'" in identity_migration
    assert '"access_token"' not in migration
    assert '"refresh_token"' not in migration
    assert '"provider_password"' not in migration
    assert '"client_secret"' not in migration


def test_universal_profiles_enforce_one_profile_per_user() -> None:
    engine = create_engine("sqlite:///:memory:")
    UniversalProfile.metadata.create_all(engine)

    with Session(engine) as session:
        user = User(email="single-profile@example.com", workos_user_id="user_single")
        session.add_all(
            [
                UniversalProfile(user=user, slug="single-profile"),
                UniversalProfile(user=user, slug="single-profile-two"),
            ]
        )

        with pytest.raises(IntegrityError):
            session.commit()
    engine.dispose()


def test_universal_profiles_enforce_unique_slug() -> None:
    engine = create_engine("sqlite:///:memory:")
    UniversalProfile.metadata.create_all(engine)

    with Session(engine) as session:
        session.add_all(
            [
                UniversalProfile(
                    user=User(email="slug-one@example.com", workos_user_id="user_one"),
                    slug="shared-profile",
                ),
                UniversalProfile(
                    user=User(email="slug-two@example.com", workos_user_id="user_two"),
                    slug="shared-profile",
                ),
            ]
        )

        with pytest.raises(IntegrityError):
            session.commit()
    engine.dispose()


def test_organizations_define_workos_external_identifier_index() -> None:
    table = Organization.__table__
    constraint_names = {constraint.name for constraint in table.constraints}
    index_names = {index.name for index in table.indexes}

    assert "workos_organization_id" in table.columns
    assert "uq_organizations_workos_organization_id" in constraint_names
    assert "ix_organizations_workos_organization_id" in index_names
    assert not table.c.workos_organization_id.primary_key


def test_memberships_define_workos_identity_status_and_foreign_keys() -> None:
    table = OrganizationMembership.__table__
    constraint_names = {constraint.name for constraint in table.constraints}
    index_names = {index.name for index in table.indexes}
    foreign_key_deletions = {
        foreign_key.parent.name: foreign_key.ondelete
        for foreign_key in table.foreign_keys
    }

    assert "workos_membership_id" in table.columns
    assert "workspace_permission" in table.columns
    assert "department_access" in table.columns
    assert "status" in table.columns
    assert "uq_organization_memberships_workos_membership_id" in constraint_names
    assert "ix_organization_memberships_workos_membership_id" in index_names
    assert foreign_key_deletions == {
        "organization_id": "CASCADE",
        "user_id": "CASCADE",
    }
    assert table.c.status.server_default is not None
    assert table.c.workspace_permission.server_default is not None
    assert table.c.department_access.server_default is not None


def test_professional_roles_define_controlled_registry() -> None:
    table = ProfessionalRole.__table__
    constraint_names = {constraint.name for constraint in table.constraints}
    index_names = {index.name for index in table.indexes}

    assert "id" in table.columns
    assert "slug" in table.columns
    assert "display_name" in table.columns
    assert "description" in table.columns
    assert "default_department_access" in table.columns
    assert "is_active" in table.columns
    assert table.c.id.primary_key
    assert "uq_professional_roles_slug" in constraint_names
    assert "ix_professional_roles_slug" in index_names
    assert "ix_professional_roles_is_active" in index_names
    assert table.c.is_active.server_default is not None
    assert table.c.default_department_access.server_default is not None


def test_departments_define_controlled_registry() -> None:
    table = Department.__table__
    constraint_names = {constraint.name for constraint in table.constraints}
    index_names = {index.name for index in table.indexes}

    assert "id" in table.columns
    assert "slug" in table.columns
    assert "display_name" in table.columns
    assert "description" in table.columns
    assert "access_sensitivity" in table.columns
    assert "is_active" in table.columns
    assert table.c.id.primary_key
    assert "uq_departments_slug" in constraint_names
    assert "ix_departments_slug" in index_names
    assert "ix_departments_is_active" in index_names
    assert table.c.access_sensitivity.server_default is not None
    assert table.c.is_active.server_default is not None
    department = Department(
        slug="creative",
        display_name="Creative",
        description="x",
    )
    assert department.key == "creative"


def test_default_departments_define_access_sensitivity_policies() -> None:
    departments_by_slug = {
        department.slug: department.access_sensitivity
        for department in DEFAULT_DEPARTMENTS
    }

    assert {
        "artist",
        "production",
        "creative",
        "marketing",
    } == STANDARD_DEPARTMENT_SLUGS
    assert {
        "management",
        "a&r",
        "analytics",
        "release_operations",
    } == ELEVATED_DEPARTMENT_SLUGS
    assert {
        "legal",
        "finance",
        "royalties",
        "administration",
    } == SENSITIVE_DEPARTMENT_SLUGS
    assert {
        slug
        for slug, sensitivity in departments_by_slug.items()
        if sensitivity == DepartmentAccessSensitivity.elevated
    } == ELEVATED_DEPARTMENT_SLUGS
    assert {
        slug
        for slug, sensitivity in departments_by_slug.items()
        if sensitivity == DepartmentAccessSensitivity.sensitive
    } == SENSITIVE_DEPARTMENT_SLUGS
    assert department_access_sensitivity_for_slug("unknown") == (
        DepartmentAccessSensitivity.standard
    )


def test_default_departments_include_major_operating_areas() -> None:
    departments_by_key = {
        department.key: department for department in DEFAULT_DEPARTMENTS
    }

    assert {
        "a&r",
        "management",
        "marketing",
        "release_operations",
        "legal",
        "finance",
        "royalties",
        "analytics",
        "creative",
        "administration",
    } <= set(departments_by_key)
    assert departments_by_key["management"].display_name == "Artist Management"
    assert departments_by_key["release_operations"].display_name == "Release Operations"


def test_default_role_department_mapping_references_configured_departments() -> None:
    department_slugs = {department.slug for department in DEFAULT_DEPARTMENTS}

    assert DEFAULT_ROLE_DEPARTMENT_ACCESS["artist"] == [
        "artist",
        "creative",
        "releases",
        "analytics",
    ]
    assert DEFAULT_ROLE_DEPARTMENT_ACCESS["producer"] == [
        "production",
        "songs",
        "sessions",
        "credits",
    ]
    assert DEFAULT_ROLE_DEPARTMENT_ACCESS["management"] == [
        "management",
        "artist",
        "releases",
        "marketing",
        "analytics",
    ]
    assert DEFAULT_ROLE_DEPARTMENT_ACCESS["a&r"] == [
        "a&r",
        "discovery",
        "artist",
        "evaluations",
    ]
    assert DEFAULT_ROLE_DEPARTMENT_ACCESS["legal"] == [
        "legal",
        "contracts",
        "agreements",
    ]
    assert DEFAULT_ROLE_DEPARTMENT_ACCESS["finance"] == [
        "finance",
        "royalties",
        "reporting",
    ]
    assert {
        department_slug
        for department_slugs in DEFAULT_ROLE_DEPARTMENT_ACCESS.values()
        for department_slug in department_slugs
    } <= department_slugs


def test_default_role_department_associations_reference_configured_registries() -> None:
    role_keys = {role.key for role in DEFAULT_ROLES}
    department_keys = {department.key for department in DEFAULT_DEPARTMENTS}

    assert DEFAULT_ROLE_DEPARTMENT_ASSOCIATIONS["a_and_r"] == ["a&r"]
    assert DEFAULT_ROLE_DEPARTMENT_ASSOCIATIONS["marketing"] == ["marketing"]
    assert DEFAULT_ROLE_DEPARTMENT_ASSOCIATIONS["artist"] == [
        "creative",
        "management",
    ]
    assert set(DEFAULT_ROLE_DEPARTMENT_ASSOCIATIONS) <= role_keys
    assert {
        department_key
        for department_keys in DEFAULT_ROLE_DEPARTMENT_ASSOCIATIONS.values()
        for department_key in department_keys
    } <= department_keys


def test_role_departments_define_many_to_many_responsibility_mapping() -> None:
    table = RoleDepartment.__table__
    constraint_names = {constraint.name for constraint in table.constraints}
    index_names = {index.name for index in table.indexes}
    foreign_key_deletions = {
        foreign_key.parent.name: foreign_key.ondelete
        for foreign_key in table.foreign_keys
    }

    assert "id" in table.columns
    assert "role_id" in table.columns
    assert "department_id" in table.columns
    assert "access_level" in table.columns
    assert "source" in table.columns
    assert "created_at" in table.columns
    assert "pk_role_departments" in constraint_names
    assert "uq_role_departments_role_id_department_id" in constraint_names
    assert "ix_role_departments_role_id" in index_names
    assert "ix_role_departments_department_id" in index_names
    assert "ix_role_departments_access_level" in index_names
    assert "ix_role_departments_source" in index_names
    assert foreign_key_deletions == {
        "role_id": "CASCADE",
        "department_id": "CASCADE",
    }
    assert table.c.access_level.server_default is not None
    assert table.c.source.server_default is not None
    assert RoleDepartment.role.property.uselist is False
    assert RoleDepartment.department.property.uselist is False
    assert Role.department_links.property.uselist is True
    assert Department.role_links.property.uselist is True


def test_role_department_relationship_is_not_authorization() -> None:
    engine = create_engine("sqlite:///:memory:")
    RoleDepartment.metadata.create_all(engine)

    with Session(engine) as session:
        role = Role(
            key="marketing",
            display_name="Marketing Manager",
            description="Campaign owner.",
            system_role=True,
        )
        department = Department(
            slug="marketing",
            display_name="Marketing",
            description="Audience strategy and campaigns.",
        )
        link = RoleDepartment(role=role, department=department)
        session.add(link)
        session.commit()
        session.refresh(role)

        assert role.department_links[0].department.key == "marketing"
        assert role.department_links[0].access_level == "responsibility"
        assert "permission" not in RoleDepartment.__table__.columns
    engine.dispose()


def test_membership_professional_roles_define_many_to_many_assignment() -> None:
    table = MembershipProfessionalRole.__table__
    constraint_names = {constraint.name for constraint in table.constraints}
    index_names = {index.name for index in table.indexes}
    foreign_key_deletions = {
        foreign_key.parent.name: foreign_key.ondelete
        for foreign_key in table.foreign_keys
    }

    assert "membership_id" in table.columns
    assert "professional_role_id" in table.columns
    assert "is_primary" in table.columns
    assert "status" in table.columns
    assert "created_at" in table.columns
    assert "pk_membership_professional_roles" in constraint_names
    assert "ix_membership_professional_roles_membership_id" in index_names
    assert "ix_membership_professional_roles_professional_role_id" in index_names
    assert "ix_membership_professional_roles_status" in index_names
    assert foreign_key_deletions == {
        "membership_id": "CASCADE",
        "professional_role_id": "CASCADE",
    }
    assert table.c.is_primary.server_default is not None
    assert table.c.status.server_default is not None


def test_membership_department_access_defines_grant_state() -> None:
    table = MembershipDepartmentAccess.__table__
    constraint_names = {constraint.name for constraint in table.constraints}
    index_names = {index.name for index in table.indexes}
    foreign_key_deletions = {
        foreign_key.parent.name: foreign_key.ondelete
        for foreign_key in table.foreign_keys
    }

    assert "membership_id" in table.columns
    assert "department_id" in table.columns
    assert "access_level" in table.columns
    assert "source" in table.columns
    assert "approved_by" in table.columns
    assert "approved_at" in table.columns
    assert "created_at" in table.columns
    assert "updated_at" in table.columns
    assert "pk_membership_department_access" in constraint_names
    assert "uq_membership_department_access_membership_id_department_id" in (
        constraint_names
    )
    assert "ix_membership_department_access_membership_id" in index_names
    assert "ix_membership_department_access_department_id" in index_names
    assert "ix_membership_department_access_access_level" in index_names
    assert "ix_membership_department_access_source" in index_names
    assert foreign_key_deletions == {
        "membership_id": "CASCADE",
        "department_id": "CASCADE",
        "approved_by": "SET NULL",
    }
    assert table.c.access_level.server_default is not None
    assert table.c.source.server_default is not None


def test_webhook_events_define_idempotency_and_ordering_indexes() -> None:
    table = WebhookEvent.__table__
    constraint_names = {constraint.name for constraint in table.constraints}
    index_names = {index.name for index in table.indexes}

    assert "event_id" in table.columns
    assert "event_type" in table.columns
    assert "resource_type" in table.columns
    assert "resource_id" in table.columns
    assert "workos_event_created_at" in table.columns
    assert "processing_status" in table.columns
    assert "uq_webhook_events_provider_id" in constraint_names
    assert "ix_webhook_events_provider_event_id" in index_names
    assert "ix_webhook_events_resource_created_at" in index_names


def test_label_owned_resources_define_organization_boundary() -> None:
    models = (
        Artist,
        Release,
        Campaign,
        MarketingContentItem,
        Contract,
        Royalty,
        AnalyticsEvent,
        AnalyticsProvider,
        AnalyticsMetricDefinition,
        AnalyticsObservation,
        AIAgent,
        TeamSetting,
        OAuthAuthorizationState,
    )

    for model in models:
        table = model.__table__
        index_names = {index.name for index in table.indexes}
        foreign_key_deletions = {
            foreign_key.parent.name: foreign_key.ondelete
            for foreign_key in table.foreign_keys
            if len(foreign_key.constraint.columns) == 1
        }

        assert "organization_id" in table.columns
        assert foreign_key_deletions["organization_id"] == "CASCADE"
        assert f"ix_{table.name}_organization_id" in index_names


def test_label_owned_unique_constraints_are_organization_scoped() -> None:
    artist_constraints = {
        constraint.name for constraint in Artist.__table__.constraints
    }
    agent_constraints = {
        constraint.name for constraint in AIAgent.__table__.constraints
    }
    setting_constraints = {
        constraint.name for constraint in TeamSetting.__table__.constraints
    }

    assert "uq_artists_organization_id_name" in artist_constraints
    assert "uq_ai_agents_organization_id_name" in agent_constraints
    assert "uq_team_settings_organization_id_key" in setting_constraints


def test_analytics_objects_define_canonical_time_series_contract() -> None:
    provider_table = AnalyticsProvider.__table__
    metric_table = AnalyticsMetricDefinition.__table__
    observation_table = AnalyticsObservation.__table__
    provider_constraints = {
        constraint.name for constraint in provider_table.constraints
    }
    metric_constraints = {constraint.name for constraint in metric_table.constraints}
    observation_constraints = {
        constraint.name for constraint in observation_table.constraints
    }
    observation_index_names = {index.name for index in observation_table.indexes}
    observation_foreign_key_deletions = {
        foreign_key.parent.name: foreign_key.ondelete
        for foreign_key in observation_table.foreign_keys
        if len(foreign_key.constraint.columns) == 1
    }

    assert "organization_id" in provider_table.columns
    assert "key" in provider_table.columns
    assert "provider_type" in provider_table.columns
    assert "metadata" in provider_table.columns
    assert "uq_analytics_providers_organization_id_key" in provider_constraints

    assert "organization_id" in metric_table.columns
    assert "provider_id" in metric_table.columns
    assert "key" in metric_table.columns
    assert "value_type" in metric_table.columns
    assert "default_unit" in metric_table.columns
    assert "metadata" in metric_table.columns
    assert (
        "uq_analytics_metric_definitions_workspace_provider_key" in metric_constraints
    )
    assert (
        AnalyticsMetricDefinition(
            value_type=AnalyticsMetricValueType.integer
        ).value_type
        == AnalyticsMetricValueType.integer
    )

    assert "metric_definition_id" in observation_table.columns
    assert "provider_id" in observation_table.columns
    assert "target_type" in observation_table.columns
    assert "target_id" in observation_table.columns
    assert "artist_profile_id" in observation_table.columns
    assert "campaign_id" in observation_table.columns
    assert "campaign_object_type" in observation_table.columns
    assert "campaign_object_id" in observation_table.columns
    assert "value_numeric" in observation_table.columns
    assert "value_text" in observation_table.columns
    assert "value_boolean" in observation_table.columns
    assert "value_json" in observation_table.columns
    assert "unit" in observation_table.columns
    assert "observed_at" in observation_table.columns
    assert "idempotency_fingerprint" in observation_table.columns
    assert "dimensions" in observation_table.columns
    assert "metadata" in observation_table.columns
    assert (
        "uq_analytics_observations_workspace_provider_idempotency"
        in observation_constraints
    )
    assert {
        "ix_analytics_observations_workspace_metric_observed",
        "ix_analytics_observations_workspace_target_observed",
        "ix_analytics_observations_workspace_artist_observed",
        "ix_analytics_observations_workspace_campaign_observed",
        "ix_analytics_observations_workspace_campaign_object_observed",
        "ix_analytics_observations_workspace_source_record",
    } <= observation_index_names
    assert observation_foreign_key_deletions == {
        "organization_id": "CASCADE",
        "metric_definition_id": "CASCADE",
        "provider_id": "CASCADE",
        "artist_profile_id": "CASCADE",
        "campaign_id": "CASCADE",
        "supersedes_id": None,
        "corrected_by_id": None,
    }
    assert {
        "fk_analytics_observation_metric_owner",
        "fk_analytics_observation_provider_owner",
        "uq_analytics_sample_revision",
    } <= observation_constraints
