"""Database guards also installed for metadata-created test databases."""

from sqlalchemy import DDL, event


def guard_statements(dialect):
    immutable = (
        "datasets",
        "dataset_versions",
        "dataset_documentation",
        "dataset_transformations",
        "dataset_lineage",
        "governance_activity",
    )
    checks = {table: {"UPDATE": "1 = 1", "DELETE": "1 = 1"} for table in immutable}
    distinct = "IS DISTINCT FROM" if dialect == "postgresql" else "IS NOT"
    fixed = (
        "id",
        "organization_id",
        "documentation_id",
        "run_key",
        "production",
        "created_at",
    )
    changed = " OR ".join(f"OLD.{c} {distinct} NEW.{c}" for c in fixed)
    checks["collection_runs"] = {
        "INSERT": "NEW.status != 'queued'",
        "UPDATE": f"({changed}) OR NOT ((OLD.status = 'queued' AND NEW.status IN ('running', 'cancelled')) OR (OLD.status = 'running' AND NEW.status IN ('succeeded', 'failed', 'cancelled'))) OR (OLD.started_at IS NOT NULL AND OLD.started_at {distinct} NEW.started_at)",
        "DELETE": "1 = 1",
    }
    # Ordering versions makes the lineage graph acyclic, including direct SQL writes.
    checks["dataset_lineage"][
        "INSERT"
    ] = "NOT EXISTS (SELECT 1 FROM dataset_transformations t JOIN dataset_versions o ON o.id = t.output_version_id JOIN dataset_versions i ON i.id = NEW.input_version_id WHERE t.id = NEW.transformation_id AND i.created_at < o.created_at)"
    statements = []
    for table, operations in checks.items():
        for operation, condition in operations.items():
            name = f"{table}_{operation.lower()}_governance_guard"
            if dialect == "postgresql":
                statements.extend(
                    [
                        f"CREATE FUNCTION {name}() RETURNS trigger LANGUAGE plpgsql AS $$ BEGIN IF {condition} THEN RAISE EXCEPTION 'Invalid or immutable governance history'; END IF; RETURN NEW; END $$",
                        f"CREATE TRIGGER {name} BEFORE {operation} ON {table} FOR EACH ROW EXECUTE FUNCTION {name}()",
                    ]
                )
            else:
                statements.append(
                    f"CREATE TRIGGER {name} BEFORE {operation} ON {table} WHEN {condition} BEGIN SELECT RAISE(ABORT, 'Invalid or immutable governance history'); END"
                )
    return statements


def register_governance_guards(*tables):
    for dialect in ("postgresql", "sqlite"):
        for statement in guard_statements(dialect):
            table = next(
                table
                for table in tables
                if statement.startswith(
                    (f"CREATE FUNCTION {table.name}_", f"CREATE TRIGGER {table.name}_")
                )
            )
            event.listen(
                table, "after_create", DDL(statement).execute_if(dialect=dialect)
            )
    for table in tables:
        for operation in ("insert", "update", "delete"):
            event.listen(
                table,
                "after_drop",
                DDL(
                    f"DROP FUNCTION IF EXISTS {table.name}_{operation}_governance_guard()"
                ).execute_if(dialect="postgresql"),
            )
