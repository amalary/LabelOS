"""Durable fixture ingestion and scoped connection intent.

Revision ID: 202611060300
Revises: 202611060200
"""

import sqlalchemy as sa
from alembic import op

revision = "202611060300"
down_revision = "202611060200"
branch_labels = depends_on = None


def upgrade():
    op.create_unique_constraint(
        "uq_analytics_observation_owner",
        "analytics_observations",
        ["id", "organization_id"],
    )
    op.create_table(
        "analytics_connections",
        sa.Column("id", sa.Uuid(), primary_key=True),
        sa.Column(
            "organization_id",
            sa.Uuid(),
            sa.ForeignKey("organizations.id"),
            nullable=False,
        ),
        sa.Column("provider_id", sa.Uuid(), nullable=False),
        sa.Column("metric_definition_id", sa.Uuid(), nullable=False),
        sa.Column("source_binding", sa.String(255), nullable=False),
        sa.Column("adapter_key", sa.String(80), nullable=False),
        sa.Column("target_type", sa.String(40), nullable=False),
        sa.Column("target_id", sa.Uuid(), nullable=False),
        sa.Column("state", sa.String(20), nullable=False),
        sa.Column(
            "created_at",
            sa.DateTime(timezone=True),
            nullable=False,
            server_default=sa.func.now(),
        ),
        sa.UniqueConstraint("id", "organization_id"),
        sa.UniqueConstraint("organization_id", "provider_id", "source_binding"),
        sa.ForeignKeyConstraint(
            ["metric_definition_id", "organization_id", "provider_id"],
            [
                "analytics_metric_definitions.id",
                "analytics_metric_definitions.organization_id",
                "analytics_metric_definitions.provider_id",
            ],
        ),
        sa.CheckConstraint("state IN ('active','disabled','revoked')", name="state"),
    )
    op.create_table(
        "analytics_ingestion_runs",
        sa.Column("id", sa.Uuid(), primary_key=True),
        sa.Column("organization_id", sa.Uuid(), nullable=False),
        sa.Column("connection_id", sa.Uuid(), nullable=False),
        sa.Column(
            "requested_by_id", sa.Uuid(), sa.ForeignKey("users.id"), nullable=False
        ),
        sa.Column("request_key", sa.String(160), nullable=False),
        sa.Column("request_hash", sa.String(64), nullable=False),
        sa.Column("sampled_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("scenario", sa.String(40), nullable=False),
        sa.Column("expected_revision", sa.Integer()),
        sa.Column("status", sa.String(30), nullable=False),
        sa.Column(
            "created_at",
            sa.DateTime(timezone=True),
            nullable=False,
            server_default=sa.func.now(),
        ),
        sa.Column("started_at", sa.DateTime(timezone=True)),
        sa.Column("completed_at", sa.DateTime(timezone=True)),
        sa.Column("next_attempt_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("owner_id", sa.Uuid()),
        sa.Column("lease_expires_at", sa.DateTime(timezone=True)),
        sa.Column("checkpoint", sa.String(512)),
        sa.Column("exhausted", sa.Boolean(), nullable=False),
        sa.Column("error_code", sa.String(60)),
        *(
            sa.Column(name, sa.Integer(), nullable=False)
            for name in (
                "attempts",
                "fencing_token",
                "pages",
                "inserted",
                "updated",
                "skipped",
                "rejected",
            )
        ),
        sa.UniqueConstraint("id", "organization_id"),
        sa.UniqueConstraint("organization_id", "request_key"),
        sa.ForeignKeyConstraint(
            ["connection_id", "organization_id"],
            ["analytics_connections.id", "analytics_connections.organization_id"],
        ),
        sa.CheckConstraint(
            "status IN ('queued','running','succeeded','partially_completed','failed','cancelled')",
            name="status",
        ),
        sa.CheckConstraint(
            "attempts BETWEEN 0 AND 3 AND fencing_token >= 0 AND pages BETWEEN 0 AND 10 "
            "AND inserted >= 0 AND updated >= 0 AND skipped >= 0 AND rejected >= 0",
            name="bounds",
        ),
        sa.CheckConstraint(
            "(status = 'running' AND owner_id IS NOT NULL AND lease_expires_at IS NOT NULL) "
            "OR (status <> 'running' AND owner_id IS NULL AND lease_expires_at IS NULL)",
            name="lease_shape",
        ),
    )
    op.create_index(
        "ix_analytics_ingestion_due",
        "analytics_ingestion_runs",
        ["organization_id", "status", "next_attempt_at"],
    )
    op.create_table(
        "analytics_ingestion_attempts",
        sa.Column(
            "run_id",
            sa.Uuid(),
            sa.ForeignKey("analytics_ingestion_runs.id"),
            primary_key=True,
        ),
        sa.Column("number", sa.Integer(), primary_key=True),
        sa.Column(
            "started_at",
            sa.DateTime(timezone=True),
            nullable=False,
            server_default=sa.func.now(),
        ),
        sa.Column("completed_at", sa.DateTime(timezone=True)),
        sa.Column("outcome", sa.String(30), nullable=False),
        sa.Column("error_code", sa.String(60)),
    )
    op.create_table(
        "analytics_ingestion_records",
        sa.Column("run_id", sa.Uuid(), primary_key=True),
        sa.Column("page", sa.Integer(), primary_key=True),
        sa.Column("position", sa.Integer(), primary_key=True),
        sa.Column("organization_id", sa.Uuid(), nullable=False),
        sa.Column("observation_id", sa.Uuid()),
        sa.Column("outcome", sa.String(20), nullable=False),
        sa.Column("error_code", sa.String(60)),
        sa.ForeignKeyConstraint(
            ["run_id", "organization_id"],
            ["analytics_ingestion_runs.id", "analytics_ingestion_runs.organization_id"],
        ),
        sa.ForeignKeyConstraint(
            ["observation_id", "organization_id"],
            ["analytics_observations.id", "analytics_observations.organization_id"],
        ),
    )
    # Bind execution to immutable authorized intent even for direct SQL updates.
    op.execute("""
    CREATE FUNCTION analytics_ingestion_intent_guard() RETURNS trigger LANGUAGE plpgsql AS $$
    BEGIN
      IF TG_TABLE_NAME = 'analytics_connections' THEN
        IF (to_jsonb(NEW) - 'state') IS DISTINCT FROM (to_jsonb(OLD) - 'state')
           OR (OLD.state = 'revoked' AND NEW.state <> 'revoked') THEN
          RAISE EXCEPTION 'analytics connection intent is immutable';
        END IF;
      ELSE
        IF ROW(NEW.id, NEW.organization_id, NEW.connection_id, NEW.requested_by_id,
               NEW.request_key, NEW.request_hash, NEW.sampled_at, NEW.scenario,
               NEW.expected_revision, NEW.created_at)
           IS DISTINCT FROM
           ROW(OLD.id, OLD.organization_id, OLD.connection_id, OLD.requested_by_id,
               OLD.request_key, OLD.request_hash, OLD.sampled_at, OLD.scenario,
               OLD.expected_revision, OLD.created_at) THEN
          RAISE EXCEPTION 'analytics run intent is immutable';
        END IF;
      END IF;
      RETURN NEW;
    END $$;
    """)
    for table in ("analytics_connections", "analytics_ingestion_runs"):
        op.execute(
            f"CREATE TRIGGER ingestion_intent BEFORE UPDATE ON {table} "
            "FOR EACH ROW EXECUTE FUNCTION analytics_ingestion_intent_guard()"
        )


def downgrade():
    raise RuntimeError(
        "Preserve ingestion receipts and history; disable execution instead"
    )
