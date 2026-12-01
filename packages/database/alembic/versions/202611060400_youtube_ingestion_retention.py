"""Bounded YouTube lifecycle, preserving immutable non-provider history.

Revision ID: 202611060400
Revises: 202611060300
"""

import sqlalchemy as sa
from alembic import op

revision = "202611060400"
down_revision = "202611060300"
branch_labels = depends_on = None


def upgrade():
    op.create_table(
        "analytics_youtube_bindings",
        sa.Column("connection_id", sa.Uuid(), primary_key=True),
        sa.Column("organization_id", sa.Uuid(), nullable=False),
        sa.Column("documentation_id", sa.Uuid(), nullable=False),
        sa.Column("channel_id", sa.String(24)),
        sa.Column(
            "approved_by_id", sa.Uuid(), sa.ForeignKey("users.id"), nullable=False
        ),
        sa.Column("policy_ref", sa.String(160), nullable=False),
        sa.Column("expires_at", sa.DateTime(timezone=True), nullable=False),
        sa.ForeignKeyConstraint(
            ["connection_id", "organization_id"],
            ["analytics_connections.id", "analytics_connections.organization_id"],
        ),
        sa.ForeignKeyConstraint(
            ["documentation_id", "organization_id"],
            ["dataset_documentation.id", "dataset_documentation.organization_id"],
        ),
    )
    op.create_index(
        "ix_analytics_youtube_bindings_expires_at",
        "analytics_youtube_bindings",
        ["expires_at"],
    )
    op.create_table(
        "analytics_governed_runs",
        sa.Column("run_id", sa.Uuid(), primary_key=True),
        sa.Column("organization_id", sa.Uuid(), nullable=False),
        sa.Column("collection_run_id", sa.Uuid(), nullable=False, unique=True),
        sa.ForeignKeyConstraint(
            ["run_id", "organization_id"],
            ["analytics_ingestion_runs.id", "analytics_ingestion_runs.organization_id"],
        ),
        sa.ForeignKeyConstraint(
            ["collection_run_id", "organization_id"],
            ["collection_runs.id", "collection_runs.organization_id"],
        ),
    )
    op.create_table(
        "analytics_observation_retention",
        sa.Column("observation_id", sa.Uuid(), primary_key=True),
        sa.Column("organization_id", sa.Uuid(), nullable=False),
        sa.Column("connection_id", sa.Uuid(), nullable=False),
        sa.Column("collected_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("expires_at", sa.DateTime(timezone=True), nullable=False),
        sa.ForeignKeyConstraint(
            ["observation_id", "organization_id"],
            ["analytics_observations.id", "analytics_observations.organization_id"],
            ondelete="CASCADE",
        ),
        sa.ForeignKeyConstraint(
            ["connection_id", "organization_id"],
            ["analytics_connections.id", "analytics_connections.organization_id"],
        ),
        sa.CheckConstraint(
            "expires_at > collected_at AND expires_at <= collected_at + interval '29 days'",
            name="window",
        ),
    )
    op.create_index(
        "ix_analytics_observation_retention_expires_at",
        "analytics_observation_retention",
        ["expires_at"],
    )
    # Only eligible retained observations may be physically deleted; no global
    # session flag, trigger disabling, or bypass of ordinary correction history.
    op.execute("""CREATE FUNCTION analytics_retention_deletable(identifier uuid)
    RETURNS boolean LANGUAGE sql STABLE AS $$
      SELECT EXISTS (SELECT 1 FROM analytics_observation_retention r
        JOIN analytics_connections c ON c.id=r.connection_id
        JOIN analytics_youtube_bindings b ON b.connection_id=c.id
        WHERE r.observation_id=identifier AND
          (r.expires_at<=clock_timestamp() OR c.state='revoked'
           OR b.expires_at<=clock_timestamp() OR b.channel_id IS NULL))
    $$""")
    definition = op.get_bind().scalar(
        sa.text(
            "SELECT pg_get_functiondef('analytics_observation_guard()'::regprocedure)"
        )
    )
    original = "IF OLD.sample_key IS NOT NULL THEN RAISE EXCEPTION 'Contract measurement history is immutable'; END IF;"
    if definition.count(original) != 1:
        raise RuntimeError("Unexpected analytics integrity guard; review migration")
    op.execute(
        definition.replace(
            original,
            "IF OLD.sample_key IS NOT NULL AND NOT analytics_retention_deletable(OLD.id) "
            "THEN RAISE EXCEPTION 'Contract measurement history is immutable'; END IF;",
        )
    )
    op.execute("""CREATE FUNCTION analytics_youtube_retention_guard() RETURNS trigger
    LANGUAGE plpgsql AS $$
    DECLARE o analytics_observations; r analytics_observation_retention;
    BEGIN
      SELECT * INTO o FROM analytics_observations WHERE id=NEW.id;
      IF o.id IS NULL THEN RETURN NEW; END IF;
      IF EXISTS (SELECT 1 FROM analytics_providers WHERE id=o.provider_id AND lower(key)='youtube') THEN
        SELECT * INTO r FROM analytics_observation_retention WHERE observation_id=o.id;
        IF r.observation_id IS NULL OR NOT EXISTS (
          SELECT 1 FROM analytics_connections c JOIN analytics_youtube_bindings b ON b.connection_id=c.id
          JOIN analytics_metric_definitions m ON m.id=c.metric_definition_id
          WHERE c.id=r.connection_id AND c.organization_id=o.organization_id
            AND c.provider_id=o.provider_id AND c.metric_definition_id=o.metric_definition_id
            AND c.source_binding=o.source_binding AND c.target_type=o.target_type AND c.target_id=o.target_id
            AND c.adapter_key='youtube-public-v1' AND c.state='active' AND b.channel_id IS NOT NULL
            AND b.expires_at>clock_timestamp() AND r.expires_at<=b.expires_at
            AND r.expires_at<=o.observed_at+interval '29 days'
            AND r.expires_at>clock_timestamp() AND m.contract_version=1
        ) THEN RAISE EXCEPTION 'YouTube requires an active scoped retention binding'; END IF;
      END IF;
      RETURN NEW;
    END $$""")
    op.execute("""CREATE CONSTRAINT TRIGGER analytics_youtube_retention_guard
        AFTER INSERT OR UPDATE ON analytics_observations DEFERRABLE INITIALLY DEFERRED
        FOR EACH ROW EXECUTE FUNCTION analytics_youtube_retention_guard()""")
    op.execute(
        """CREATE FUNCTION analytics_retention_immutable() RETURNS trigger LANGUAGE plpgsql AS $$
    BEGIN
      IF TG_TABLE_NAME='analytics_observation_retention' THEN
        IF TG_OP='UPDATE' OR EXISTS (SELECT 1 FROM analytics_observations WHERE id=OLD.observation_id)
          THEN RAISE EXCEPTION 'Retention evidence cannot be removed or extended'; END IF;
      ELSE
        IF TG_OP='DELETE' OR (to_jsonb(NEW)-'channel_id') IS DISTINCT FROM (to_jsonb(OLD)-'channel_id')
          OR NEW.channel_id IS NOT NULL OR NOT EXISTS (
            SELECT 1 FROM analytics_connections WHERE id=OLD.connection_id
              AND (state='revoked' OR OLD.expires_at<=clock_timestamp()))
          THEN RAISE EXCEPTION 'YouTube binding is immutable except eligible erasure'; END IF;
      END IF;
      IF TG_OP='DELETE' THEN RETURN OLD; END IF;
      RETURN NEW;
    END $$"""
    )
    for table in ("analytics_observation_retention", "analytics_youtube_bindings"):
        op.execute(
            f"CREATE TRIGGER retention_immutable BEFORE UPDATE OR DELETE ON {table} "
            "FOR EACH ROW EXECUTE FUNCTION analytics_retention_immutable()"
        )
    op.execute(
        """CREATE FUNCTION analytics_retention_insert_guard() RETURNS trigger LANGUAGE plpgsql AS $$
    BEGIN
      IF NOT EXISTS (SELECT 1 FROM analytics_observations o
        JOIN analytics_providers p ON p.id=o.provider_id
        JOIN analytics_connections c ON c.id=NEW.connection_id
        JOIN analytics_youtube_bindings b ON b.connection_id=c.id
        WHERE o.id=NEW.observation_id AND lower(p.key)='youtube'
          AND o.organization_id=NEW.organization_id AND c.organization_id=o.organization_id
          AND c.metric_definition_id=o.metric_definition_id AND c.provider_id=o.provider_id
          AND c.source_binding=o.source_binding AND c.target_type=o.target_type AND c.target_id=o.target_id
          AND NEW.expires_at<=b.expires_at AND NEW.expires_at<=o.observed_at+interval '29 days')
        THEN RAISE EXCEPTION 'Invalid observation retention binding'; END IF;
      RETURN NEW;
    END $$"""
    )
    op.execute(
        "CREATE TRIGGER analytics_retention_insert_guard BEFORE INSERT ON analytics_observation_retention "
        "FOR EACH ROW EXECUTE FUNCTION analytics_retention_insert_guard()"
    )


def downgrade():
    raise RuntimeError("Retain lifecycle safeguards; disable ingestion instead")
