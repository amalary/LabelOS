"""Analytics verification on migrated, isolated PostgreSQL schemas."""

import asyncio
from datetime import UTC, datetime
from uuid import uuid4

import pytest
from sqlalchemy import text
from sqlalchemy.ext.asyncio import async_sessionmaker

from analytics_migrations import upgrade
from test_governance import prepare_governance_db


@pytest.fixture
def analytics_postgres(postgres_test_engine):
    async def prepare():
        async with postgres_test_engine.begin() as connection:
            await connection.run_sync(upgrade)
        return await prepare_governance_db(postgres_test_engine)

    return asyncio.run(prepare())


@pytest.fixture
def analytics_legacy_postgres(postgres_test_engine):
    async def prepare():
        async with postgres_test_engine.begin() as connection:
            await connection.run_sync(lambda conn: upgrade(conn, "202610270200"))

    asyncio.run(prepare())
    return postgres_test_engine


def test_migrated_analytics_fixture(analytics_postgres):
    maker, workspace, actor = analytics_postgres

    async def run():
        async with maker() as session:
            assert (
                await session.scalar(
                    text("SELECT count(*) FROM analytics_observations")
                )
                == 0
            )
            assert workspace and actor

    asyncio.run(run())


@pytest.mark.parametrize("inconsistency", [None, "ownership", "target", "value"])
def test_populated_upgrade_and_legacy_null_replay(
    analytics_legacy_postgres, inconsistency
):
    from labelos_api.services import analytics_service as service

    engine = analytics_legacy_postgres
    owner, workspace, provider, metric, observation = [uuid4() for _ in range(5)]
    observed = datetime(2026, 11, 6, 1, tzinfo=UTC)

    async def run():
        async with engine.begin() as connection:
            await connection.execute(
                text("INSERT INTO users (id,email) VALUES (:id,'legacy@example.test')"),
                {"id": owner},
            )
            await connection.execute(
                text(
                    "INSERT INTO organizations (id,name,slug,owner_user_id) "
                    "VALUES (:id,'Legacy','legacy',:owner)"
                ),
                {"id": workspace, "owner": owner},
            )
            await connection.execute(
                text(
                    "INSERT INTO analytics_providers "
                    "(id,organization_id,key,display_name) VALUES "
                    "(:id,:workspace,'legacy','Legacy')"
                ),
                {"id": provider, "workspace": workspace},
            )
            await connection.execute(
                text(
                    "INSERT INTO analytics_metric_definitions "
                    "(id,organization_id,provider_id,key,display_name,value_type,"
                    "default_unit,aggregation) VALUES (:id,:workspace,:provider,"
                    "'counter','Counter','integer','count','sum')"
                ),
                {"id": metric, "workspace": workspace, "provider": provider},
            )
            await connection.execute(
                text(
                    "INSERT INTO analytics_observations "
                    "(id,organization_id,provider_id,metric_definition_id,"
                    "target_type,target_id,value_numeric,unit,observed_at,"
                    "idempotency_key) VALUES (:id,:workspace,:provider,:metric,"
                    "'workspace',:target,10,'count',:at,'legacy-delivery')"
                ),
                {
                    "id": observation,
                    "workspace": workspace,
                    "provider": provider,
                    "metric": metric,
                    "target": workspace,
                    "at": observed,
                },
            )
            if inconsistency == "ownership":
                other = uuid4()
                await connection.execute(
                    text(
                        "INSERT INTO organizations (id,name,slug,owner_user_id) "
                        "VALUES (:id,'Other','other',:owner)"
                    ),
                    {"id": other, "owner": owner},
                )
                await connection.execute(
                    text(
                        "UPDATE analytics_metric_definitions SET organization_id=:other"
                    ),
                    {"other": other},
                )
            elif inconsistency == "target":
                await connection.execute(
                    text("UPDATE analytics_observations SET target_id=:target"),
                    {"target": uuid4()},
                )
            elif inconsistency == "value":
                await connection.execute(
                    text("UPDATE analytics_observations SET value_boolean=true")
                )
        if inconsistency:
            with pytest.raises(RuntimeError, match="integrity review required"):
                async with engine.begin() as connection:
                    await connection.run_sync(upgrade)
            async with engine.connect() as connection:
                assert (
                    await connection.scalar(
                        text("SELECT count(*) FROM analytics_observations")
                    )
                    == 1
                )
                assert (
                    await connection.scalar(
                        text("SELECT version_num FROM alembic_version")
                    )
                    == "202610270200"
                )
            return
        async with engine.begin() as connection:
            await connection.run_sync(upgrade)
            # Establish an actual persisted owner membership for service authorization.
            await connection.execute(
                text(
                    "INSERT INTO organization_memberships "
                    "(id,organization_id,user_id,role,status,workspace_permission) "
                    "VALUES (:id,:workspace,:owner,'owner','active','owner')"
                ),
                {"id": uuid4(), "workspace": workspace, "owner": owner},
            )
            profile = uuid4()
            await connection.execute(
                text(
                    "INSERT INTO universal_profiles (id,user_id,slug) "
                    "VALUES (:id,:owner,'legacy-owner')"
                ),
                {"id": profile, "owner": owner},
            )
            await connection.execute(
                text(
                    "INSERT INTO workspace_memberships "
                    "(id,workspace_id,profile_id,organization_membership_id,status) "
                    "SELECT :id,:workspace,:profile,id,'active' "
                    "FROM organization_memberships WHERE user_id=:owner"
                ),
                {
                    "id": uuid4(),
                    "workspace": workspace,
                    "profile": profile,
                    "owner": owner,
                },
            )
        sessions = async_sessionmaker(engine, expire_on_commit=False)
        async with sessions() as session:
            existing = await service.analytics.get_metric_definition(
                session, workspace, metric
            )
            assert existing.contract_version == 0 and existing.contract is None
            request = service.AnalyticsObservationCreate(
                metric_definition_id=metric,
                target_type="workspace",
                observed_at=observed,
                value_numeric=10,
                idempotency_key="legacy-delivery",
            )
            replay = await service.create_observation_result(
                session, workspace, request, actor=owner
            )
            assert not replay.created and replay.observation.id == observation
            assert replay.observation.idempotency_fingerprint is None
            from dataclasses import replace

            with pytest.raises(
                service.AnalyticsIdempotencyConflictError, match="Legacy replay"
            ):
                await service.create_observation_result(
                    session, workspace, replace(request, value_numeric=11), actor=owner
                )

    asyncio.run(run())
