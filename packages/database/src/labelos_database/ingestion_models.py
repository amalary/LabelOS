"""Durable analytics collection intent; no credentials or raw provider payloads."""

from datetime import datetime
from uuid import UUID

from sqlalchemy import (
    Boolean,
    CheckConstraint,
    DateTime,
    ForeignKey,
    ForeignKeyConstraint,
    Index,
    Integer,
    String,
    UniqueConstraint,
)
from sqlalchemy.orm import Mapped, mapped_column

from labelos_database.base import Base, Timestamp, UUIDPrimaryKey


class AnalyticsConnection(Base):
    __tablename__ = "analytics_connections"
    id: Mapped[UUIDPrimaryKey]
    organization_id: Mapped[UUID] = mapped_column(ForeignKey("organizations.id"))
    provider_id: Mapped[UUID]
    metric_definition_id: Mapped[UUID]
    source_binding: Mapped[str] = mapped_column(String(255))
    adapter_key: Mapped[str] = mapped_column(String(80))
    target_type: Mapped[str] = mapped_column(String(40))
    target_id: Mapped[UUID]
    state: Mapped[str] = mapped_column(String(20), default="active")
    created_at: Mapped[Timestamp]

    @property
    def synthetic(self):
        return self.adapter_key == "fixture-analytics-v1"

    __table_args__ = (
        UniqueConstraint("id", "organization_id"),
        UniqueConstraint("organization_id", "provider_id", "source_binding"),
        ForeignKeyConstraint(
            ["metric_definition_id", "organization_id", "provider_id"],
            [
                "analytics_metric_definitions.id",
                "analytics_metric_definitions.organization_id",
                "analytics_metric_definitions.provider_id",
            ],
        ),
        CheckConstraint("state IN ('active','disabled','revoked')", name="state"),
    )


class AnalyticsIngestionRun(Base):
    __tablename__ = "analytics_ingestion_runs"
    id: Mapped[UUIDPrimaryKey]
    organization_id: Mapped[UUID]
    connection_id: Mapped[UUID]
    requested_by_id: Mapped[UUID] = mapped_column(ForeignKey("users.id"))
    request_key: Mapped[str] = mapped_column(String(160))
    request_hash: Mapped[str] = mapped_column(String(64))
    sampled_at: Mapped[datetime] = mapped_column(DateTime(timezone=True))
    scenario: Mapped[str] = mapped_column(String(40))
    expected_revision: Mapped[int | None] = mapped_column(Integer)
    status: Mapped[str] = mapped_column(String(30), default="queued")
    created_at: Mapped[Timestamp]
    started_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    completed_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    next_attempt_at: Mapped[datetime] = mapped_column(DateTime(timezone=True))
    attempts: Mapped[int] = mapped_column(Integer, default=0)
    owner_id: Mapped[UUID | None]
    fencing_token: Mapped[int] = mapped_column(Integer, default=0)
    lease_expires_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    checkpoint: Mapped[str | None] = mapped_column(String(512))
    exhausted: Mapped[bool] = mapped_column(Boolean, default=False)
    pages: Mapped[int] = mapped_column(Integer, default=0)
    inserted: Mapped[int] = mapped_column(Integer, default=0)
    updated: Mapped[int] = mapped_column(Integer, default=0)
    skipped: Mapped[int] = mapped_column(Integer, default=0)
    rejected: Mapped[int] = mapped_column(Integer, default=0)
    error_code: Mapped[str | None] = mapped_column(String(60))
    __table_args__ = (
        UniqueConstraint("id", "organization_id"),
        UniqueConstraint("organization_id", "request_key"),
        ForeignKeyConstraint(
            ["connection_id", "organization_id"],
            ["analytics_connections.id", "analytics_connections.organization_id"],
        ),
        CheckConstraint(
            "status IN ('queued','running','succeeded','partially_completed',"
            "'failed','cancelled')",
            name="status",
        ),
        CheckConstraint(
            "attempts BETWEEN 0 AND 3 AND fencing_token >= 0 AND pages BETWEEN 0 AND 10 "
            "AND inserted >= 0 AND updated >= 0 AND skipped >= 0 AND rejected >= 0",
            name="bounds",
        ),
        CheckConstraint(
            "(status = 'running' AND owner_id IS NOT NULL AND lease_expires_at IS NOT NULL) "
            "OR (status <> 'running' AND owner_id IS NULL AND lease_expires_at IS NULL)",
            name="lease_shape",
        ),
        Index(
            "ix_analytics_ingestion_due", "organization_id", "status", "next_attempt_at"
        ),
    )


class AnalyticsIngestionAttempt(Base):
    __tablename__ = "analytics_ingestion_attempts"
    run_id: Mapped[UUID] = mapped_column(
        ForeignKey("analytics_ingestion_runs.id"), primary_key=True
    )
    number: Mapped[int] = mapped_column(Integer, primary_key=True)
    started_at: Mapped[Timestamp]
    completed_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    outcome: Mapped[str] = mapped_column(String(30), default="running")
    error_code: Mapped[str | None] = mapped_column(String(60))


class AnalyticsIngestionRecord(Base):
    """Bounded receipts/quarantine: position, safe category and committed output ID."""

    __tablename__ = "analytics_ingestion_records"
    run_id: Mapped[UUID] = mapped_column(primary_key=True)
    page: Mapped[int] = mapped_column(Integer, primary_key=True)
    position: Mapped[int] = mapped_column(Integer, primary_key=True)
    organization_id: Mapped[UUID]
    observation_id: Mapped[UUID | None]
    outcome: Mapped[str] = mapped_column(String(20))
    error_code: Mapped[str | None] = mapped_column(String(60))
    __table_args__ = (
        ForeignKeyConstraint(
            ["run_id", "organization_id"],
            ["analytics_ingestion_runs.id", "analytics_ingestion_runs.organization_id"],
        ),
        ForeignKeyConstraint(
            ["observation_id", "organization_id"],
            ["analytics_observations.id", "analytics_observations.organization_id"],
        ),
    )


class AnalyticsYouTubeBinding(Base):
    """Expiring external identity, separate from immutable operational intent."""

    __tablename__ = "analytics_youtube_bindings"
    connection_id: Mapped[UUID] = mapped_column(primary_key=True)
    organization_id: Mapped[UUID]
    documentation_id: Mapped[UUID]
    channel_id: Mapped[str | None] = mapped_column(String(24))
    approved_by_id: Mapped[UUID] = mapped_column(ForeignKey("users.id"))
    policy_ref: Mapped[str] = mapped_column(String(160))
    expires_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), index=True)
    __table_args__ = (
        ForeignKeyConstraint(
            ["connection_id", "organization_id"],
            ["analytics_connections.id", "analytics_connections.organization_id"],
        ),
        ForeignKeyConstraint(
            ["documentation_id", "organization_id"],
            ["dataset_documentation.id", "dataset_documentation.organization_id"],
        ),
    )


class AnalyticsGovernedRun(Base):
    __tablename__ = "analytics_governed_runs"
    run_id: Mapped[UUID] = mapped_column(primary_key=True)
    organization_id: Mapped[UUID]
    collection_run_id: Mapped[UUID]
    __table_args__ = (
        ForeignKeyConstraint(
            ["run_id", "organization_id"],
            ["analytics_ingestion_runs.id", "analytics_ingestion_runs.organization_id"],
        ),
        ForeignKeyConstraint(
            ["collection_run_id", "organization_id"],
            ["collection_runs.id", "collection_runs.organization_id"],
        ),
        UniqueConstraint("collection_run_id"),
    )


class AnalyticsObservationRetention(Base):
    __tablename__ = "analytics_observation_retention"
    observation_id: Mapped[UUID] = mapped_column(primary_key=True)
    organization_id: Mapped[UUID]
    connection_id: Mapped[UUID]
    collected_at: Mapped[datetime] = mapped_column(DateTime(timezone=True))
    expires_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), index=True)
    __table_args__ = (
        ForeignKeyConstraint(
            ["observation_id", "organization_id"],
            ["analytics_observations.id", "analytics_observations.organization_id"],
            ondelete="CASCADE",
        ),
        ForeignKeyConstraint(
            ["connection_id", "organization_id"],
            ["analytics_connections.id", "analytics_connections.organization_id"],
        ),
        CheckConstraint(
            "expires_at > collected_at AND expires_at <= collected_at + interval '29 days'",
            name="window",
        ).ddl_if(dialect="postgresql"),
    )
