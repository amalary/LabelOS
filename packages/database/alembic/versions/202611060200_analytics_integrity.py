"""Reject ambiguous legacy integrity violations before installing write guards.

Revision ID: 202611060200
Revises: 202611060100
"""

import sqlalchemy as sa
from alembic import op

revision = "202611060200"
down_revision = "202611060100"
branch_labels = None
depends_on = None

# Deliberately shared by inventory and the database trigger. SQL NULL must not
# turn a failed shape test into an accepted CHECK's unknown result.
VALID_TARGET = """(
 (o.target_type = 'workspace' AND o.target_id = o.organization_id) OR
 (o.target_type = 'artist_profile' AND o.target_id = o.artist_profile_id) OR
 (o.target_type = 'campaign' AND o.target_id = o.campaign_id) OR
 (o.target_type = 'campaign_object' AND o.target_id = o.campaign_object_id
  AND o.campaign_id IS NOT NULL AND (
   (o.campaign_object_type = 'goal' AND EXISTS
    (SELECT 1 FROM campaign_goals c WHERE c.id=o.campaign_object_id AND c.campaign_id=o.campaign_id)) OR
   (o.campaign_object_type = 'milestone' AND EXISTS
    (SELECT 1 FROM campaign_milestones c WHERE c.id=o.campaign_object_id AND c.campaign_id=o.campaign_id)) OR
   (o.campaign_object_type = 'marketing_content_item' AND EXISTS
    (SELECT 1 FROM marketing_content_items c WHERE c.id=o.campaign_object_id
     AND c.campaign_id=o.campaign_id AND c.organization_id=o.organization_id))
  ))) AND
 (o.target_type = 'campaign_object' OR (o.campaign_object_id IS NULL AND o.campaign_object_type IS NULL)) AND
 (o.artist_profile_id IS NULL OR EXISTS
  (SELECT 1 FROM artist_profiles ap JOIN artists a ON a.id=ap.artist_id
   WHERE ap.id=o.artist_profile_id AND a.organization_id=o.organization_id)) AND
 (o.campaign_id IS NULL OR EXISTS
  (SELECT 1 FROM campaigns c WHERE c.id=o.campaign_id AND c.organization_id=o.organization_id))
"""
JSON_PRESENT = "(o.value_json IS NOT NULL AND o.value_json::jsonb <> 'null'::jsonb)"
VALUE_COUNT = f"""((o.value_numeric IS NOT NULL)::int + (o.value_text IS NOT NULL)::int +
 (o.value_boolean IS NOT NULL)::int + ({JSON_PRESENT})::int)"""
VALID_VALUE = f"""(
 (o.value_status IN ('unknown', 'unavailable') AND m.contract_version > 0 AND {VALUE_COUNT}=0) OR
 (o.value_status='known' AND {VALUE_COUNT}=1 AND (
  (m.value_type::text IN ('integer','decimal') AND o.value_numeric IS NOT NULL
   AND o.value_numeric::text NOT IN ('NaN','Infinity','-Infinity')
   AND (m.value_type::text <> 'integer' OR trunc(o.value_numeric)=o.value_numeric)) OR
  (m.value_type::text='string' AND o.value_text IS NOT NULL) OR
  (m.value_type::text='boolean' AND o.value_boolean IS NOT NULL) OR
  (m.value_type::text='json' AND {JSON_PRESENT})
 )))"""


def upgrade():
    connection = op.get_bind()
    # Counts only: no values, transport metadata, secrets or external subjects.
    checks = {
        "metric_provider_ownership": """SELECT count(*) FROM analytics_metric_definitions m
          LEFT JOIN analytics_providers p ON p.id=m.provider_id AND p.organization_id=m.organization_id
          WHERE p.id IS NULL""",
        "observation_metric_ownership": """SELECT count(*) FROM analytics_observations o
          LEFT JOIN analytics_metric_definitions m ON m.id=o.metric_definition_id
          AND m.organization_id=o.organization_id AND m.provider_id=o.provider_id WHERE m.id IS NULL""",
        "observation_target_shape": f"SELECT count(*) FROM analytics_observations o WHERE ({VALID_TARGET}) IS NOT TRUE",
        "observation_value_shape": f"""SELECT count(*) FROM analytics_observations o
          JOIN analytics_metric_definitions m ON m.id=o.metric_definition_id WHERE ({VALID_VALUE}) IS NOT TRUE""",
    }
    violations = {name: connection.scalar(sa.text(sql)) for name, sql in checks.items()}
    if any(violations.values()):
        raise RuntimeError(
            f"Analytics integrity review required (no rows changed): {violations}"
        )

    op.create_unique_constraint(
        "uq_analytics_metric_owner_provider",
        "analytics_metric_definitions",
        ["id", "organization_id", "provider_id"],
    )
    op.create_foreign_key(
        "fk_analytics_metric_provider_owner",
        "analytics_metric_definitions",
        "analytics_providers",
        ["provider_id", "organization_id"],
        ["id", "organization_id"],
    )
    op.create_foreign_key(
        "fk_analytics_observation_metric_owner",
        "analytics_observations",
        "analytics_metric_definitions",
        ["metric_definition_id", "organization_id", "provider_id"],
        ["id", "organization_id", "provider_id"],
    )
    op.create_foreign_key(
        "fk_analytics_observation_provider_owner",
        "analytics_observations",
        "analytics_providers",
        ["provider_id", "organization_id"],
        ["id", "organization_id"],
    )
    op.create_check_constraint(
        "analytics_contract_shape",
        "analytics_metric_definitions",
        "(contract_version=0 AND contract IS NULL) OR (contract_version>0 AND contract IS NOT NULL)",
    )
    op.create_check_constraint(
        "analytics_revision_shape",
        "analytics_observations",
        "revision >= 1 AND ((revision=1 AND supersedes_id IS NULL AND correction_reason IS NULL AND corrected_by_id IS NULL) OR (revision>1 AND supersedes_id IS NOT NULL AND correction_reason IS NOT NULL AND corrected_by_id IS NOT NULL))",
    )
    op.execute(
        """CREATE FUNCTION analytics_metric_immutable() RETURNS trigger LANGUAGE plpgsql AS $$
    BEGIN
      IF TG_OP='DELETE' THEN
        IF OLD.contract_version > 0 THEN
          RAISE EXCEPTION 'Versioned metric identities cannot be deleted and reused';
        END IF;
        RETURN OLD;
      END IF;
      IF (to_jsonb(NEW) - ARRAY['display_name','description','metadata','updated_at']) IS DISTINCT FROM
         (to_jsonb(OLD) - ARRAY['display_name','description','metadata','updated_at']) THEN
        RAISE EXCEPTION 'Analytics metric semantics are immutable; register another version';
      END IF;
      RETURN NEW;
    END $$"""
    )
    op.execute(
        "CREATE TRIGGER analytics_metric_immutable BEFORE UPDATE OR DELETE ON analytics_metric_definitions FOR EACH ROW EXECUTE FUNCTION analytics_metric_immutable()"
    )
    op.execute(
        f"""CREATE FUNCTION analytics_observation_guard() RETURNS trigger LANGUAGE plpgsql AS $$
    DECLARE o analytics_observations; m analytics_metric_definitions; prior analytics_observations; dimension record;
    BEGIN
      IF TG_OP='DELETE' THEN
        IF OLD.sample_key IS NOT NULL THEN RAISE EXCEPTION 'Contract measurement history is immutable'; END IF;
        RETURN OLD;
      END IF;
      o := NEW;
      SELECT * INTO m FROM analytics_metric_definitions WHERE id=o.metric_definition_id;
      -- Serialize reference validation against ownership changes and deletes.
      PERFORM 1 FROM campaigns WHERE id=o.campaign_id FOR SHARE;
      PERFORM 1 FROM artist_profiles WHERE id=o.artist_profile_id FOR SHARE;
      PERFORM 1 FROM artists WHERE id=(SELECT artist_id FROM artist_profiles WHERE id=o.artist_profile_id) FOR SHARE;
      IF o.campaign_object_type='goal' THEN
        PERFORM 1 FROM campaign_goals WHERE id=o.campaign_object_id FOR SHARE;
      ELSIF o.campaign_object_type='milestone' THEN
        PERFORM 1 FROM campaign_milestones WHERE id=o.campaign_object_id FOR SHARE;
      ELSIF o.campaign_object_type='marketing_content_item' THEN
        PERFORM 1 FROM marketing_content_items WHERE id=o.campaign_object_id FOR SHARE;
      END IF;
      IF ({VALID_TARGET}) IS NOT TRUE OR ({VALID_VALUE}) IS NOT TRUE THEN
        RAISE EXCEPTION 'Invalid analytics target or typed value';
      END IF;
      IF TG_OP='UPDATE' THEN
        IF (to_jsonb(NEW) - ARRAY['is_current','updated_at']) IS DISTINCT FROM
           (to_jsonb(OLD) - ARRAY['is_current','updated_at']) OR OLD.is_current=false OR NEW.is_current=true
        THEN RAISE EXCEPTION 'Measurement history is immutable; use a correction'; END IF;
      END IF;
      IF m.contract_version > 0 THEN
        IF o.sample_key IS NULL OR o.content_hash IS NULL OR o.canonicalization_version IS DISTINCT FROM 1
          OR o.source_binding IS NULL OR length(o.source_binding)=0
          OR o.unit IS DISTINCT FROM m.contract->>'canonical_unit'
          OR NOT ((m.contract->'allowed_target_types')::jsonb ? o.target_type)
          OR (o.value_numeric IS NOT NULL AND round(o.value_numeric,(m.contract->>'precision')::int) <> o.value_numeric)
        THEN RAISE EXCEPTION 'Invalid contracted measurement'; END IF;
        IF m.contract->>'measurement_kind'='interval' THEN
          IF o.period_end IS NULL OR o.period_end <= o.observed_at THEN RAISE EXCEPTION 'Invalid half-open period'; END IF;
        ELSIF o.period_end IS NOT NULL THEN RAISE EXCEPTION 'Unexpected measurement period'; END IF;
        IF m.contract->>'measurement_kind'='event' AND (o.source_record_id IS NULL OR length(trim(o.source_record_id))=0)
        THEN RAISE EXCEPTION 'Event requires stable source record'; END IF;
        IF jsonb_typeof(o.dimensions::jsonb) <> 'object' OR
          (SELECT count(*) FROM jsonb_object_keys(o.dimensions::jsonb)) <>
          jsonb_array_length((m.contract->'dimensional_grain')::jsonb)
        THEN RAISE EXCEPTION 'Invalid dimensional grain'; END IF;
        FOR dimension IN SELECT * FROM jsonb_each((m.contract->'dimensions')::jsonb) LOOP
          IF NOT (o.dimensions::jsonb ? dimension.key) OR NOT
             ((dimension.value->'allowed_values') @> jsonb_build_array(o.dimensions::jsonb->dimension.key))
          THEN RAISE EXCEPTION 'Invalid dimension value'; END IF;
        END LOOP;
      ELSIF o.sample_key IS NOT NULL OR o.content_hash IS NOT NULL OR o.period_end IS NOT NULL
        OR o.source_binding IS NOT NULL OR o.canonicalization_version IS NOT NULL OR o.revision<>1 OR NOT o.is_current
      THEN RAISE EXCEPTION 'Legacy measurement cannot declare inferred semantics'; END IF;
      IF o.revision > 1 THEN
        SELECT * INTO prior FROM analytics_observations WHERE id=o.supersedes_id;
        IF prior.id IS NULL OR prior.organization_id<>o.organization_id OR prior.sample_key IS DISTINCT FROM o.sample_key
           OR prior.revision<>o.revision-1 OR prior.is_current OR length(trim(o.correction_reason))=0
        THEN RAISE EXCEPTION 'Invalid correction predecessor'; END IF;
      END IF;
      RETURN NEW;
    END $$"""
    )
    op.execute(
        "CREATE TRIGGER analytics_observation_guard BEFORE INSERT OR UPDATE OR DELETE ON analytics_observations FOR EACH ROW EXECUTE FUNCTION analytics_observation_guard()"
    )
    # Deferred check allows the old/current transition and new row in one transaction.
    op.execute(
        """CREATE FUNCTION analytics_current_revision_guard() RETURNS trigger LANGUAGE plpgsql AS $$
    BEGIN
      IF NEW.sample_key IS NOT NULL AND
         (SELECT count(*) FROM analytics_observations WHERE organization_id=NEW.organization_id
          AND sample_key=NEW.sample_key AND is_current) <> 1 THEN
        RAISE EXCEPTION 'Logical sample requires exactly one current revision';
      END IF;
      RETURN NULL;
    END $$"""
    )
    op.execute(
        "CREATE CONSTRAINT TRIGGER analytics_current_revision_guard AFTER INSERT OR UPDATE ON analytics_observations DEFERRABLE INITIALLY DEFERRED FOR EACH ROW EXECUTE FUNCTION analytics_current_revision_guard()"
    )
    # Referenced context/child ownership must not be moved out from under observations.
    op.execute(
        """CREATE FUNCTION analytics_context_immutable() RETURNS trigger LANGUAGE plpgsql AS $$
    BEGIN
      IF TG_OP='DELETE' THEN
        IF EXISTS (SELECT 1 FROM analytics_observations WHERE campaign_object_id=OLD.id)
        THEN RAISE EXCEPTION 'Child is referenced by analytics'; END IF;
        RETURN OLD;
      END IF;
      IF TG_TABLE_NAME='artists' THEN
        IF NEW.organization_id IS DISTINCT FROM OLD.organization_id AND EXISTS (SELECT 1 FROM analytics_observations o JOIN artist_profiles a ON a.id=o.artist_profile_id WHERE a.artist_id=OLD.id)
        THEN RAISE EXCEPTION 'Artist ownership is referenced by analytics'; END IF;
      ELSIF TG_TABLE_NAME='artist_profiles' THEN
        IF NEW.artist_id IS DISTINCT FROM OLD.artist_id AND EXISTS (SELECT 1 FROM analytics_observations WHERE artist_profile_id=OLD.id)
        THEN RAISE EXCEPTION 'Profile ownership is referenced by analytics'; END IF;
      ELSIF TG_TABLE_NAME='campaigns' THEN
        IF NEW.organization_id IS DISTINCT FROM OLD.organization_id AND EXISTS (SELECT 1 FROM analytics_observations WHERE campaign_id=OLD.id)
        THEN RAISE EXCEPTION 'Campaign ownership is referenced by analytics'; END IF;
      ELSE
        IF (to_jsonb(NEW)->'campaign_id' IS DISTINCT FROM to_jsonb(OLD)->'campaign_id'
            OR to_jsonb(NEW)->'organization_id' IS DISTINCT FROM to_jsonb(OLD)->'organization_id')
           AND EXISTS (SELECT 1 FROM analytics_observations WHERE campaign_object_id=OLD.id)
        THEN RAISE EXCEPTION 'Child ownership is referenced by analytics'; END IF;
      END IF;
      RETURN NEW;
    END $$"""
    )
    for table in (
        "artists",
        "artist_profiles",
        "campaigns",
        "campaign_goals",
        "campaign_milestones",
        "marketing_content_items",
    ):
        op.execute(
            f"CREATE TRIGGER analytics_context_immutable BEFORE UPDATE ON {table} FOR EACH ROW EXECUTE FUNCTION analytics_context_immutable()"
        )
    for table in ("campaign_goals", "campaign_milestones", "marketing_content_items"):
        op.execute(
            f"CREATE TRIGGER analytics_child_delete BEFORE DELETE ON {table} FOR EACH ROW EXECUTE FUNCTION analytics_context_immutable()"
        )


def downgrade():
    raise RuntimeError("Analytics integrity guards must not be removed automatically")
