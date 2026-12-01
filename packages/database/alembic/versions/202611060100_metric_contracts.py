"""Add opt-in versioned metric contracts and observation revisions.

Revision ID: 202611060100
Revises: 202610270200
"""

import sqlalchemy as sa
from alembic import op

revision = "202611060100"
down_revision = "202610270200"
branch_labels = None
depends_on = None


def upgrade():
    op.add_column(
        "analytics_metric_definitions",
        sa.Column("contract_version", sa.Integer(), nullable=False, server_default="0"),
    )
    op.add_column(
        "analytics_metric_definitions",
        sa.Column("contract", sa.JSON(none_as_null=True)),
    )
    op.drop_constraint(
        "uq_analytics_metric_definitions_workspace_provider_key",
        "analytics_metric_definitions",
        type_="unique",
    )
    op.create_unique_constraint(
        "uq_analytics_metric_definitions_workspace_provider_key",
        "analytics_metric_definitions",
        ["organization_id", "provider_id", "key", "contract_version"],
    )
    columns = [
        sa.Column("source_binding", sa.String(255)),
        sa.Column("period_end", sa.DateTime(timezone=True)),
        sa.Column(
            "value_status", sa.String(20), nullable=False, server_default="known"
        ),
        sa.Column("canonicalization_version", sa.Integer()),
        sa.Column("sample_key", sa.String(64)),
        sa.Column("content_hash", sa.String(64)),
        sa.Column("revision", sa.Integer(), nullable=False, server_default="1"),
        sa.Column("is_current", sa.Boolean(), nullable=False, server_default=sa.true()),
        sa.Column("supersedes_id", sa.Uuid()),
        sa.Column("correction_reason", sa.String(1000)),
        sa.Column("corrected_by_id", sa.Uuid()),
    ]
    for column in columns:
        op.add_column("analytics_observations", column)
    op.create_foreign_key(
        "fk_analytics_supersedes",
        "analytics_observations",
        "analytics_observations",
        ["supersedes_id"],
        ["id"],
    )
    op.create_foreign_key(
        "fk_analytics_corrector",
        "analytics_observations",
        "users",
        ["corrected_by_id"],
        ["id"],
    )
    op.create_unique_constraint(
        "uq_analytics_sample_revision",
        "analytics_observations",
        ["organization_id", "sample_key", "revision"],
    )
    op.create_index(
        "uq_analytics_current_sample",
        "analytics_observations",
        ["organization_id", "sample_key"],
        unique=True,
        postgresql_where=sa.text("is_current IS TRUE"),
    )


def downgrade():
    raise RuntimeError(
        "Metric contracts and correction history require an explicit archival migration"
    )
