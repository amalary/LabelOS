import asyncio
from dataclasses import replace
from datetime import UTC, datetime, timedelta, timezone
from decimal import Decimal

import pytest
from labelos_database.models import AnalyticsObservation, RealtimeEvent
from sqlalchemy import func, select, text
from sqlalchemy.exc import DBAPIError

from labelos_api.services import analytics_service as service
from labelos_api.services.metric_contracts import MetricContract, canonical_hash
from test_analytics_postgres import analytics_postgres as analytics_postgres

NOW = datetime(2026, 11, 6, 1, tzinfo=UTC)


def contract(**changes):
    return dict(
        measurement_kind="snapshot",
        canonical_unit="count",
        precision=0,
        allowed_target_types=["workspace"],
        aggregations=["latest", "max"],
        dimensions={},
        dimensional_grain=[],
        **changes,
    )


async def metric(session, workspace, actor, **changes):
    values = dict(
        key="followers",
        display_name="Followers",
        value_type="integer",
        default_unit="count",
        aggregation="latest",
        contract_version=1,
        contract=contract(),
        provider=service.AnalyticsProviderRef(key="test-source"),
    )
    values.update(changes)
    return await service.create_metric_definition(
        session,
        workspace,
        service.AnalyticsMetricDefinitionCreate(**values),
        actor=actor,
    )


def payload(definition, **changes):
    values = dict(
        metric_definition_id=definition.id,
        target_type="workspace",
        observed_at=NOW,
        value_numeric=10,
        source_binding="subject:123",
        idempotency_key="delivery-1",
    )
    values.update(changes)
    return service.AnalyticsObservationCreate(**values)


def test_canonicalization_and_contract_validation():
    from uuid import uuid4

    from labelos_api.api.v1.analytics import AnalyticsObservationCreateRequest

    for invalid in ({"value_numeric": True}, {"value_boolean": "true"}):
        with pytest.raises(ValueError):
            AnalyticsObservationCreateRequest(
                metric_definition_id=uuid4(),
                target_type="workspace",
                observed_at=NOW,
                **invalid,
            )
    assert canonical_hash(
        {"at": NOW, "v": Decimal("1.00"), "d": {"a": 1, "b": 2}}
    ) == canonical_hash(
        {
            "d": {"b": 2, "a": 1},
            "v": Decimal("1.0"),
            "at": NOW.astimezone(timezone(timedelta(hours=-8))),
        }
    )
    for changes in (
        {"aggregations": ["sum"]},
        {"precision": 7},
        {"allowed_target_types": ["unknown"]},
        {"dimensional_grain": ["country"]},
        {
            "dimensions": {
                "country": {"value_type": "integer", "allowed_values": [True]}
            }
        },
    ):
        with pytest.raises(ValueError):
            MetricContract.model_validate(contract() | changes)


@pytest.mark.parametrize(
    "changes",
    [
        {"unit": "USD"},
        {"value_numeric": "1.1"},
        {"observed_at": NOW.replace(tzinfo=None)},
        {"dimensions": {"country": "US"}},
        {"period_end": NOW + timedelta(hours=1)},
        {"value_text": "extra"},
        {"source_binding": None},
        {"value_status": "unknown"},
        {"value_numeric": "NaN"},
        {"target_type": "artist_profile"},
    ],
)
def test_invalid_contract_observations(analytics_postgres, changes):
    maker, workspace, actor = analytics_postgres

    async def run():
        async with maker() as session:
            definition = await metric(session, workspace, actor)
            with pytest.raises(service.AnalyticsServiceError):
                await service.create_observation_result(
                    session, workspace, payload(definition, **changes), actor=actor
                )
            assert (
                await session.scalar(
                    select(func.count()).select_from(AnalyticsObservation)
                )
                == 0
            )

    asyncio.run(run())


def test_equivalent_identity_unknown_and_query_rejection(analytics_postgres):
    maker, workspace, actor = analytics_postgres

    async def run():
        async with maker() as session:
            definition = await metric(session, workspace, actor)
            first = await service.create_observation_result(
                session, workspace, payload(definition), actor=actor
            )
            replay = await service.create_observation_result(
                session,
                workspace,
                payload(
                    definition,
                    value_numeric=Decimal("10.000"),
                    observed_at=NOW.astimezone(timezone(timedelta(hours=-8))),
                    metadata={"retry": "ignored"},
                ),
                actor=actor,
            )
            assert not replay.created and replay.observation.id == first.observation.id
            with pytest.raises(service.AnalyticsIdempotencyConflictError):
                await service.create_observation_result(
                    session,
                    workspace,
                    payload(definition, value_numeric=11),
                    actor=actor,
                )
            unknown = await service.create_observation_result(
                session,
                workspace,
                payload(
                    definition,
                    observed_at=NOW + timedelta(hours=1),
                    value_status="unavailable",
                    value_numeric=None,
                    idempotency_key="missing",
                ),
                actor=actor,
            )
            assert unknown.observation.value_numeric is None
            zero = await service.create_observation_result(
                session,
                workspace,
                payload(
                    definition,
                    observed_at=NOW + timedelta(hours=2),
                    value_numeric=0,
                    idempotency_key="zero",
                ),
                actor=actor,
            )
            assert zero.observation.value_numeric == 0
            query = service.AnalyticsObservationQuery(
                metric_definition_id=definition.id,
                target_type="workspace",
                target_id=workspace,
            )
            with pytest.raises(service.AnalyticsRelationshipError, match="not allowed"):
                await service.get_historical_series(
                    session, workspace, query=query, aggregation="sum", actor=actor
                )
            series = await service.get_historical_series(
                session, workspace, query=query, aggregation="max", actor=actor
            )
            assert series.points[0].value is None

    asyncio.run(run())


def test_concurrent_registration_and_observation_replay(analytics_postgres):
    maker, workspace, actor = analytics_postgres

    async def run():
        async def register():
            async with maker() as session:
                return (await metric(session, workspace, actor)).id

        ids = await asyncio.gather(*(register() for _ in range(6)))
        assert len(set(ids)) == 1
        async with maker() as session:
            definition = await service.analytics.get_metric_definition(
                session, workspace, ids[0]
            )

        async def insert():
            async with maker() as session:
                return await service.create_observation_result(
                    session, workspace, payload(definition), actor=actor
                )

        results = await asyncio.gather(*(insert() for _ in range(8)))
        assert sum(result.created for result in results) == 1
        assert len({result.observation.id for result in results}) == 1
        async with maker() as session:
            assert (
                await session.scalar(select(func.count()).select_from(RealtimeEvent))
                == 1
            )
            with pytest.raises(service.AnalyticsIdempotencyConflictError):
                await metric(session, workspace, actor, value_type="decimal")
            assert (
                await session.scalar(
                    select(func.count()).select_from(AnalyticsObservation)
                )
                == 1
            )

    asyncio.run(run())


@pytest.mark.parametrize("failure", ["observation", "outbox", "caller"])
def test_atomic_rollback(analytics_postgres, monkeypatch, failure):
    maker, workspace, actor = analytics_postgres

    async def run():
        async with maker() as session:
            definition = await metric(session, workspace, actor)
            if failure == "outbox":
                original = service._publish_observations_ingested_event

                async def fail(*args, **kwargs):
                    await original(*args, **kwargs)
                    raise RuntimeError("outbox failure")

                monkeypatch.setattr(
                    service, "_publish_observations_ingested_event", fail
                )
            batch = [
                payload(definition),
                payload(
                    definition,
                    observed_at=NOW + timedelta(hours=1),
                    idempotency_key="second",
                ),
            ]
            if failure == "observation":
                batch[1] = replace(batch[1], value_numeric="invalid")
            if failure == "caller":
                result = await service.ingest_observations_uncommitted(
                    session, workspace, batch, actor=actor
                )
                assert result.created_count == 2
                await session.rollback()
            else:
                with pytest.raises((RuntimeError, service.AnalyticsBulkIngestionError)):
                    await service.ingest_observations_uncommitted(
                        session, workspace, batch, actor=actor
                    )
                # Failure leaves no partial writes and a usable transaction.
                await session.commit()
        async with maker() as session:
            for model in (AnalyticsObservation, RealtimeEvent):
                assert (
                    await session.scalar(select(func.count()).select_from(model)) == 0
                )

    asyncio.run(run())


def test_correction_history_replay_and_competing_writers(analytics_postgres):
    maker, workspace, actor = analytics_postgres

    async def run():
        async with maker() as session:
            definition = await metric(session, workspace, actor)
            initial = await service.create_observation_result(
                session, workspace, payload(definition), actor=actor
            )
            previous_id = initial.observation.id

        async def correct(key, value):
            async with maker() as session:
                try:
                    result = await service.correct_observation_uncommitted(
                        session,
                        workspace,
                        previous_id,
                        expected_revision=1,
                        reason="Provider correction",
                        idempotency_key=key,
                        replacement=payload(definition, value_numeric=value),
                        actor=actor,
                    )
                    await session.commit()
                    return result
                except service.AnalyticsIdempotencyConflictError:
                    await session.rollback()
                    return None

        results = await asyncio.gather(
            correct("correction-a", 12), correct("correction-b", 14)
        )
        assert sum(result is not None for result in results) == 1
        winner = next(result for result in results if result is not None)
        replay = await correct(
            winner.observation.idempotency_key, winner.observation.value_numeric
        )
        assert replay is not None and not replay.created
        async with maker() as session:
            history = await service.observation_history(
                session, workspace, previous_id, actor=actor
            )
            assert [row.revision for row in history] == [1, 2]
            assert [row.is_current for row in history] == [False, True]
            assert history[0].value_numeric == 10
            page = await service.list_observations(session, workspace, actor=actor)
            assert page.total == 1 and page.observations[0].id == winner.observation.id
            series = await service.get_historical_series(
                session,
                workspace,
                actor=actor,
                query=service.AnalyticsObservationQuery(
                    metric_definition_id=definition.id,
                    target_type="workspace",
                    target_id=workspace,
                ),
                aggregation="max",
            )
            assert (
                series.observation_count == 1
                and series.points[0].value == winner.observation.value_numeric
            )
            with pytest.raises(DBAPIError):
                async with session.begin_nested():
                    await session.execute(
                        text(
                            "UPDATE analytics_observations SET value_numeric=999 "
                            "WHERE id=:id"
                        ),
                        {"id": previous_id},
                    )

    asyncio.run(run())


def test_explicit_authority(analytics_postgres):
    maker, workspace, actor = analytics_postgres

    async def run():
        async with maker() as session:
            definition = await metric(session, workspace, actor)
            with pytest.raises(service.AnalyticsAuthorizationError):
                await service.ingest_observations_uncommitted(
                    session, workspace, [payload(definition)], actor=None
                )

    asyncio.run(run())


def test_period_dimensions_types_and_utc_bucketing(analytics_postgres):
    maker, workspace, actor = analytics_postgres

    async def run():
        async with maker() as session:
            dimensions = {
                "country": {"value_type": "string", "allowed_values": ["US", "CA"]},
                "paid": {"value_type": "boolean", "allowed_values": [True, False]},
            }
            definition = await metric(
                session,
                workspace,
                actor,
                key="interval",
                value_type="decimal",
                contract=contract()
                | {
                    "measurement_kind": "interval",
                    "precision": 2,
                    "dimensions": dimensions,
                    "dimensional_grain": ["paid", "country"],
                    "aggregations": ["latest", "sum"],
                },
            )
            request = payload(
                definition,
                value_numeric="1.20",
                period_end=NOW + timedelta(hours=1),
                dimensions={"country": "US", "paid": False},
            )
            created = await service.create_observation_result(
                session, workspace, request, actor=actor
            )
            replay = await service.create_observation_result(
                session,
                workspace,
                replace(
                    request,
                    value_numeric="1.200",
                    dimensions={"paid": False, "country": "US"},
                ),
                actor=actor,
            )
            assert created.observation.id == replay.observation.id
            for changes in (
                {"period_end": NOW},
                {"period_end": None},
                {"value_numeric": "1.201"},
                {"dimensions": {"country": "US", "paid": 0}},
                {"dimensions": {"country": "XX", "paid": False}},
            ):
                with pytest.raises(service.AnalyticsRelationshipError):
                    await service.create_observation_result(
                        session, workspace, replace(request, **changes), actor=actor
                    )
            with pytest.raises(service.AnalyticsRelationshipError, match="Dimensional"):
                await service.get_historical_series(
                    session,
                    workspace,
                    actor=actor,
                    query=service.AnalyticsObservationQuery(
                        metric_definition_id=definition.id,
                        target_type="workspace",
                        target_id=workspace,
                    ),
                    aggregation="sum",
                )
            # Exercise SQL bucketing where local date is yesterday.
            legacy = await metric(
                session,
                workspace,
                actor,
                key="legacy",
                contract_version=0,
                contract=None,
                aggregation="sum",
            )
            await service.create_observation_result(
                session,
                workspace,
                payload(legacy, source_binding=None, idempotency_key="legacy"),
                actor=actor,
            )
            await session.execute(text("SET TIME ZONE 'America/Los_Angeles'"))
            series = await service.get_historical_series(
                session,
                workspace,
                actor=actor,
                query=service.AnalyticsObservationQuery(metric_definition_id=legacy.id),
                aggregation="sum",
            )
            assert series.points[0].bucket_date == NOW.date()
            for value_type, field, value in (
                ("boolean", "value_boolean", False),
                ("string", "value_text", "available"),
                ("json", "value_json", {"ready": True}),
            ):
                typed = await metric(
                    session,
                    workspace,
                    actor,
                    key=value_type,
                    value_type=value_type,
                    contract=contract() | {"aggregations": ["latest", "count"]},
                )
                typed_payload = payload(
                    typed,
                    value_numeric=None,
                    idempotency_key=value_type,
                    **{field: value},
                )
                result = await service.create_observation_result(
                    session, workspace, typed_payload, actor=actor
                )
                assert getattr(result.observation, field) == value
            event = await metric(
                session,
                workspace,
                actor,
                key="event",
                contract=contract() | {"measurement_kind": "event"},
            )
            with pytest.raises(
                service.AnalyticsRelationshipError, match="source_record_id"
            ):
                await service.create_observation_result(
                    session, workspace, payload(event), actor=actor
                )
            event_result = await service.create_observation_result(
                session,
                workspace,
                payload(event, source_record_id="event-1", idempotency_key="event"),
                actor=actor,
            )
            assert event_result.created

    asyncio.run(run())


def test_direct_sql_ownership_and_shape_rejection(analytics_postgres):
    from uuid import uuid4

    from labelos_database.models import Organization

    maker, workspace, actor = analytics_postgres

    async def run():
        async with maker() as session:
            definition = await metric(session, workspace, actor)
            original = await service.create_observation_result(
                session, workspace, payload(definition), actor=actor
            )
            other = Organization(
                name="Other", slug="direct-sql-other", owner_user_id=actor
            )
            session.add(other)
            await session.commit()
            with pytest.raises(service.AnalyticsAuthorizationError):
                await service.ingest_observations_uncommitted(
                    session, other.id, [payload(definition)], actor=actor
                )
            for override in (
                "organization_id=:outside, target_id=:outside",
                "provider_id=:outside",
                "target_id=:outside",
                "campaign_object_id=:outside",
                "value_text='contradictory'",
                "value_numeric=1.1",
                "unit='USD'",
                "period_end=observed_at",
            ):
                # Clone a valid row, then attempt each invalid insert.
                with pytest.raises(DBAPIError):
                    async with session.begin_nested():
                        await session.execute(
                            text(
                                "CREATE TEMP TABLE candidate (LIKE "
                                "analytics_observations INCLUDING DEFAULTS) ON COMMIT "
                                "DROP"
                            )
                        )
                        await session.execute(
                            text(
                                "INSERT INTO candidate SELECT * FROM "
                                "analytics_observations WHERE id=:id"
                            ),
                            {"id": original.observation.id},
                        )
                        await session.execute(
                            text(
                                "UPDATE candidate SET id=:id, idempotency_key=NULL, "
                                "sample_key=:sample, " + override
                            ),
                            {"id": uuid4(), "sample": uuid4().hex, "outside": other.id},
                        )
                        await session.execute(
                            text(
                                "INSERT INTO analytics_observations SELECT * FROM "
                                "candidate"
                            )
                        )
            with pytest.raises(DBAPIError):
                async with session.begin_nested():
                    await session.execute(
                        text(
                            "UPDATE analytics_metric_definitions SET "
                            "default_unit='USD' WHERE id=:id"
                        ),
                        {"id": definition.id},
                    )
            assert (
                await session.scalar(
                    select(func.count()).select_from(AnalyticsObservation)
                )
                == 1
            )

    asyncio.run(run())


def test_interval_aggregation_rejects_overlap_and_partial_periods(analytics_postgres):
    maker, workspace, actor = analytics_postgres

    async def run():
        async with maker() as session:
            definition = await metric(
                session,
                workspace,
                actor,
                aggregation="sum",
                contract=contract()
                | {"measurement_kind": "interval", "aggregations": ["sum"]},
            )
            first = payload(definition, period_end=NOW + timedelta(hours=2))
            await service.create_observation_result(
                session, workspace, first, actor=actor
            )
            await service.create_observation_result(
                session,
                workspace,
                replace(
                    first,
                    observed_at=NOW + timedelta(hours=1),
                    period_end=NOW + timedelta(hours=3),
                    idempotency_key="overlapping",
                ),
                actor=actor,
            )
            query = service.AnalyticsObservationQuery(
                metric_definition_id=definition.id,
                target_type="workspace",
                target_id=workspace,
            )
            with pytest.raises(service.AnalyticsRelationshipError, match="overlapping"):
                await service.get_historical_series(
                    session, workspace, query=query, actor=actor
                )
            with pytest.raises(service.AnalyticsRelationshipError, match="boundary"):
                await service.get_historical_series(
                    session,
                    workspace,
                    query=replace(query, observed_start=NOW + timedelta(minutes=30)),
                    actor=actor,
                )
            version2 = await metric(session, workspace, actor, contract_version=2)
            assert version2.id != definition.id

    asyncio.run(run())


def test_identical_concurrent_corrections_and_outbox_rollback(
    analytics_postgres, monkeypatch
):
    maker, workspace, actor = analytics_postgres

    async def run():
        async with maker() as session:
            definition = await metric(session, workspace, actor)
            initial = await service.create_observation_result(
                session, workspace, payload(definition), actor=actor
            )

        async def correct():
            async with maker() as session:
                result = await service.correct_observation_uncommitted(
                    session,
                    workspace,
                    initial.observation.id,
                    expected_revision=1,
                    reason="Corrected",
                    idempotency_key="same-correction",
                    replacement=payload(definition, value_numeric=20),
                    actor=actor,
                )
                await session.commit()
                return result

        results = await asyncio.gather(correct(), correct())
        assert sum(item.created for item in results) == 1
        assert results[0].observation.id == results[1].observation.id
        original = service._publish_observation_created_event

        async def fail(*args, **kwargs):
            await original(*args, **kwargs)
            raise RuntimeError("outbox failure")

        monkeypatch.setattr(service, "_publish_observation_created_event", fail)
        async with maker() as session:
            with pytest.raises(RuntimeError, match="outbox"):
                await service.correct_observation_uncommitted(
                    session,
                    workspace,
                    results[0].observation.id,
                    expected_revision=2,
                    reason="Rejected correction",
                    idempotency_key="failed-correction",
                    replacement=payload(definition, value_numeric=30),
                    actor=actor,
                )
            await session.commit()
            history = await service.observation_history(
                session, workspace, initial.observation.id, actor=actor
            )
            assert (
                len(history) == 2
                and history[1].is_current
                and history[1].value_numeric == 20
            )
            assert (
                await session.scalar(select(func.count()).select_from(RealtimeEvent))
                == 2
            )

    asyncio.run(run())
