"""All persistence, locking and crash checks run against migrated PostgreSQL."""

import asyncio
from datetime import UTC, datetime
from uuid import uuid4

import httpx
import pytest
from labelos_database.models import (
    AnalyticsConnection,
    AnalyticsIngestionAttempt,
    AnalyticsIngestionRecord,
    AnalyticsIngestionRun,
    AnalyticsObservation,
    Organization,
    OrganizationMembership,
    RealtimeEvent,
    UniversalProfile,
    User,
    WorkspaceMembership,
)
from sqlalchemy import func, select, text
from sqlalchemy.exc import DBAPIError, IntegrityError

from labelos_api.analytics_worker import run_sweep, validate_worker_settings
from labelos_api.auth import (
    AuthenticatedPrincipal,
    CurrentUserContext,
    get_current_user_context,
    get_session,
)
from labelos_api.config import Settings, get_settings
from labelos_api.ingestion.adapters import (
    FIXTURE_KEY,
    FixtureAdapter,
    FixtureDisabled,
    adapter_for,
)
from labelos_api.ingestion.processor import ClaimLost, IngestionProcessor
from labelos_api.main import create_app
from labelos_api.services import analytics_ingestion as service
from test_analytics_postgres import analytics_postgres as analytics_postgres

NOW = datetime(2026, 11, 6, 1, tzinfo=UTC)


def settings(**changes):
    return Settings(
        **(
            {
                "environment": "test",
                "analytics_fixtures_enabled": True,
                "analytics_execution_enabled": True,
            }
            | changes
        )
    )


async def setup(db, scenario="success", *, key="first", expected_revision=None):
    maker, workspace, actor = db
    async with maker() as session:
        source = await service.create_fixture_connection(
            session,
            workspace,
            service.FixtureConnectionRequest(target_id=workspace),
            actor=actor,
            settings=settings(),
        )
        request = service.TriggerRequest(
            connection_id=source.id,
            request_key=key,
            sampled_at=NOW,
            scenario=scenario,
            expected_revision=expected_revision,
        )
        row, created = await service.trigger(
            session, workspace, request, actor=actor, settings=settings()
        )
        assert created
    processor = IngestionProcessor(maker, settings=settings(), workspace_id=workspace)
    return processor, source, row, request


async def counts(maker):
    async with maker() as session:
        return tuple(
            [
                await session.scalar(select(func.count()).select_from(model))
                for model in (
                    AnalyticsObservation,
                    RealtimeEvent,
                    AnalyticsIngestionRecord,
                )
            ]
        )


async def load(maker, run_id):
    async with maker() as session:
        return await session.get(AnalyticsIngestionRun, run_id)


async def expire(maker, run_id):
    async with maker.begin() as session:
        await session.execute(
            text(
                "UPDATE analytics_ingestion_runs SET lease_expires_at="
                "clock_timestamp() - interval '1 second' WHERE id=:id"
            ),
            {"id": run_id},
        )


async def make_due(maker, run_id):
    async with maker.begin() as session:
        await session.execute(
            text(
                "UPDATE analytics_ingestion_runs SET next_attempt_at="
                "clock_timestamp() - interval '1 second' WHERE id=:id"
            ),
            {"id": run_id},
        )


@pytest.mark.parametrize(
    "scenario,status,inserted,skipped,rejected,pages",
    [
        ("success", "succeeded", 1, 0, 0, 1),
        ("empty", "succeeded", 0, 0, 0, 1),
        ("pagination", "succeeded", 2, 0, 0, 2),
        ("replay", "succeeded", 1, 1, 0, 2),
        ("mixed", "partially_completed", 1, 0, 1, 1),
        ("malformed", "failed", 0, 0, 1, 1),
        ("missing", "succeeded", 1, 0, 0, 1),
        ("permanent", "failed", 0, 0, 0, 0),
        ("partial_failure", "failed", 1, 0, 0, 1),
    ],
)
def test_fixture_scenarios(
    analytics_postgres, scenario, status, inserted, skipped, rejected, pages
):
    maker, workspace, actor = analytics_postgres

    async def run():
        worker, source, row, _ = await setup(analytics_postgres, scenario)
        result = await worker.run()
        assert result[0]["outcome"] == status
        saved = await load(maker, row.id)
        assert (
            saved.status,
            saved.inserted,
            saved.skipped,
            saved.rejected,
            saved.pages,
        ) == (status, inserted, skipped, rejected, pages)
        assert saved.attempts == 1 and saved.completed_at and saved.owner_id is None
        assert await counts(maker) == (
            inserted,
            inserted,
            inserted + skipped + rejected,
        )
        async with maker() as session:
            observations = (await session.scalars(select(AnalyticsObservation))).all()
            assert all(o.source_binding == source.source_binding for o in observations)
            assert all(o.metadata_json["synthetic"] is True for o in observations)
            if scenario == "missing":
                assert observations[0].value_numeric is None
                assert observations[0].value_status == "unknown"
            if rejected:
                assert saved.error_code == "records_rejected"
            for table in ("scheduled_jobs", "publications"):
                # The ingestion path never depends on publishing execution.
                if await session.scalar(
                    text("SELECT to_regclass(:name)"), {"name": table}
                ):
                    assert (
                        await session.scalar(text(f"SELECT count(*) FROM {table}")) == 0
                    )

    asyncio.run(run())


def test_page_commit_uses_existing_outbox_and_replays(analytics_postgres):
    maker, workspace, actor = analytics_postgres

    async def run():
        worker, _, row, request = await setup(analytics_postgres)
        claim = await worker.claim_next()
        intent, key, _ = await worker.read_intent(claim)
        page = await adapter_for(settings(), key).fetch_page(intent)
        await worker.commit_page(claim, intent, page)
        assert await counts(maker) == (1, 1, 1)
        assert (await load(maker, row.id)).status == "running"
        with pytest.raises(ClaimLost, match="already_committed"):
            await worker.commit_page(claim, intent, page)
        await worker.complete(claim)
        async with maker() as session:
            repeated, created = await service.trigger(
                session, workspace, request, actor=actor, settings=settings()
            )
            assert not created and repeated.id == row.id
        second, _, new_run, _ = await setup(analytics_postgres, key="second")
        assert (await second.run())[0]["outcome"] == "succeeded"
        assert (await load(maker, new_run.id)).skipped == 1
        assert await counts(maker) == (1, 1, 2)

    asyncio.run(run())


def test_concurrent_triggers_claims_and_logical_identity(analytics_postgres):
    maker, workspace, actor = analytics_postgres

    async def run():
        _, source, row, request = await setup(analytics_postgres)

        async def trigger(index):
            async with maker() as session:
                return await service.trigger(
                    session,
                    workspace,
                    request.model_copy(update={"request_key": "concurrent"}),
                    actor=actor,
                    settings=settings(),
                )

        results = await asyncio.gather(*(trigger(i) for i in range(8)))
        assert sum(created for _, created in results) == 1
        assert len({result.id for result, _ in results}) == 1
        workers = [
            IngestionProcessor(maker, settings=settings(), workspace_id=workspace)
            for _ in range(8)
        ]
        claims = await asyncio.gather(*(w.claim_next() for w in workers))
        assert sum(c is not None for c in claims) == 2
        assert len({c.run_id for c in claims if c}) == 2
        outcomes = await asyncio.gather(
            *(w.process_claim(c) for w, c in zip(workers, claims, strict=True) if c)
        )
        assert outcomes == ["succeeded", "succeeded"]
        assert await counts(maker) == (1, 1, 2)

    asyncio.run(run())


@pytest.mark.parametrize(
    "boundary", ["before_fetch", "after_fetch", "after_page", "after_final_page"]
)
def test_restart_and_stale_fences(analytics_postgres, boundary):
    maker, workspace, _ = analytics_postgres

    async def run():
        scenario = "success" if boundary == "after_final_page" else "pagination"
        first, _, row, _ = await setup(analytics_postgres, scenario)
        claim = await first.claim_next()
        assert await first.claim_next() is None
        if boundary != "before_fetch":
            intent, key, _ = await first.read_intent(claim)
            page = await adapter_for(settings(), key).fetch_page(intent)
        if boundary in {"after_page", "after_final_page"}:
            await first.commit_page(claim, intent, page)
        await expire(maker, row.id)
        second = IngestionProcessor(maker, settings=settings(), workspace_id=workspace)
        new_claim = await second.claim_next()
        assert new_claim.fence > claim.fence
        with pytest.raises(ClaimLost):
            if boundary == "before_fetch":
                await first.read_intent(claim)
            else:
                await first.commit_page(claim, intent, page)
        assert await second.process_claim(new_claim) == "succeeded"
        total = 1 if scenario == "success" else 2
        assert await counts(maker) == (total, total, total)
        saved = await load(maker, row.id)
        assert saved.inserted == total and saved.attempts == 2
        async with maker() as session:
            attempt = await session.get(AnalyticsIngestionAttempt, (row.id, 1))
            assert (
                attempt.outcome == "interrupted"
                and attempt.error_code == "lease_expired"
            )

    asyncio.run(run())


@pytest.mark.parametrize("scenario", ["transient", "always_transient"])
def test_persisted_retry_budget_and_backoff(analytics_postgres, scenario):
    maker, workspace, _ = analytics_postgres

    async def run():
        worker, _, row, _ = await setup(analytics_postgres, scenario)
        assert (await worker.run())[0]["outcome"] == "queued"
        saved = await load(maker, row.id)
        assert saved.attempts == 1 and saved.error_code == "provider_unavailable"
        async with maker() as session:
            attempt = await session.get(AnalyticsIngestionAttempt, (row.id, 1))
            assert (saved.next_attempt_at - attempt.completed_at).total_seconds() >= 6.9
        assert await worker.claim_next() is None
        await make_due(maker, row.id)
        restarted = IngestionProcessor(
            maker, settings=settings(), workspace_id=workspace
        )
        assert (await restarted.run())[0]["outcome"] == (
            "succeeded" if scenario == "transient" else "queued"
        )
        if scenario == "always_transient":
            await make_due(maker, row.id)
            assert (await restarted.run())[0]["outcome"] == "failed"
            assert (await load(maker, row.id)).attempts == 3
            assert await restarted.claim_next() is None
        else:
            assert await counts(maker) == (1, 1, 1)

    asyncio.run(run())


def test_correction_requires_approval_and_compare_and_swap(analytics_postgres):
    maker, _, _ = analytics_postgres

    async def run():
        worker, _, _, _ = await setup(analytics_postgres)
        await worker.run()
        worker, _, conflict, _ = await setup(
            analytics_postgres, "corrected", key="changed"
        )
        assert (await worker.run())[0]["outcome"] == "failed"
        assert (await load(maker, conflict.id)).rejected == 1
        assert await counts(maker) == (1, 1, 2)
        worker, _, corrected, _ = await setup(
            analytics_postgres, "corrected", key="correct", expected_revision=1
        )
        assert (await worker.run())[0]["outcome"] == "succeeded"
        assert (await load(maker, corrected.id)).updated == 1
        worker, _, replay, _ = await setup(
            analytics_postgres, "corrected", key="replay", expected_revision=1
        )
        await worker.run()
        assert (await load(maker, replay.id)).skipped == 1
        worker, _, stale, _ = await setup(
            analytics_postgres, "success", key="stale", expected_revision=1
        )
        await worker.run()
        assert (await load(maker, stale.id)).rejected == 1
        async with maker() as session:
            rows = (
                await session.scalars(
                    select(AnalyticsObservation).order_by(AnalyticsObservation.revision)
                )
            ).all()
            assert [(r.value_numeric, r.is_current) for r in rows] == [
                (42, False),
                (43, True),
            ]
            assert rows[1].corrected_by_id == analytics_postgres[2]
        assert await counts(maker) == (2, 2, 5)

    asyncio.run(run())


@pytest.mark.parametrize(
    "change", ["disabled", "revoked", "membership", "cancelled", "fixtures_disabled"]
)
def test_execution_rechecks_and_cancellation(analytics_postgres, change):
    maker, workspace, actor = analytics_postgres

    async def run():
        worker, source, row, _ = await setup(analytics_postgres, "pagination")
        claim = await worker.claim_next()
        intent, _, _ = await worker.read_intent(claim)
        page = await FixtureAdapter().fetch_page(intent)
        await worker.commit_page(claim, intent, page)
        # Revocation while the next provider page is in flight.
        intent, _, _ = await worker.read_intent(claim)
        next_page = await FixtureAdapter().fetch_page(intent)
        async with maker() as session:
            if change in {"disabled", "revoked"}:
                await service.set_connection_state(
                    session, workspace, source.id, change, actor=actor
                )
            elif change == "membership":
                member = await session.scalar(
                    select(OrganizationMembership).where(
                        OrganizationMembership.organization_id == workspace
                    )
                )
                member.status = "inactive"
                await session.commit()
            elif change == "cancelled":
                await service.cancel(session, workspace, row.id, actor=actor)
            else:
                worker.settings = settings(analytics_fixtures_enabled=False)
        with pytest.raises((service.IngestionError, ClaimLost, FixtureDisabled)):
            await worker.commit_page(claim, intent, next_page)
        outcome = await worker.process_claim(claim)
        assert outcome == ("claim_lost" if change == "cancelled" else "failed")
        assert await counts(maker) == (1, 1, 1)
        saved = await load(maker, row.id)
        assert saved.pages == 1 and saved.status in {"failed", "cancelled"}

    asyncio.run(run())


def test_page_and_outbox_rollback(analytics_postgres, monkeypatch):
    from labelos_api.services import analytics_service as observations

    maker, _, _ = analytics_postgres

    async def run():
        worker, _, row, _ = await setup(analytics_postgres)
        claim = await worker.claim_next()
        publish = observations._publish_observations_ingested_event

        async def fail_after_outbox(*args, **kwargs):
            await publish(*args, **kwargs)
            raise RuntimeError("sensitive raw provider trace must not escape")

        monkeypatch.setattr(
            observations, "_publish_observations_ingested_event", fail_after_outbox
        )
        assert await worker.process_claim(claim) == "interrupted"
        assert await counts(maker) == (0, 0, 0)
        assert (await load(maker, row.id)).pages == 0
        monkeypatch.setattr(
            observations, "_publish_observations_ingested_event", publish
        )
        await expire(maker, row.id)
        assert await worker.process_claim(await worker.claim_next()) == "succeeded"
        assert await counts(maker) == (1, 1, 1)

    asyncio.run(run())


def test_worker_disabled_and_local_only():
    assert asyncio.run(run_sweep(settings(analytics_execution_enabled=False))) == {
        "status": "execution_disabled"
    }
    for changes in (
        {"environment": "production"},
        {"analytics_fixtures_enabled": False},
    ):
        with pytest.raises(FixtureDisabled):
            adapter_for(settings(**changes), FIXTURE_KEY)
    for changes in (
        {},
        {"database_url": "sqlite+aiosqlite://"},
        {"database_url": "postgresql+asyncpg://u@remote/db"},
    ):
        with pytest.raises(RuntimeError):
            validate_worker_settings(settings(**changes))


def test_scoped_http_api_and_database_constraints(analytics_postgres):
    maker, workspace, actor = analytics_postgres

    async def run():
        worker, source, row, request = await setup(analytics_postgres)
        async with maker() as session:
            user = await session.get(User, actor)
            outsider = User(email="outsider-ingestion@example.test")
            other = Organization(name="Other", slug="other-ingestion", owner=outsider)
            session.add(other)
            await session.commit()
            outside_id = other.id
        app = create_app()

        async def context():
            return CurrentUserContext(
                user=user,
                memberships=(),
                principal=AuthenticatedPrincipal(
                    provider="workos",
                    subject="ingestion-owner",
                    session_id="test",
                ),
            )

        async def sessions():
            async with maker() as session:
                yield session

        app.dependency_overrides[get_current_user_context] = context
        app.dependency_overrides[get_session] = sessions
        app.dependency_overrides[get_settings] = lambda: settings()
        base = f"/api/v1/workspaces/{workspace}/analytics/ingestion"
        async with httpx.AsyncClient(
            transport=httpx.ASGITransport(app=app), base_url="http://test"
        ) as client:
            response = await client.post(
                f"{base}/runs", json=request.model_dump(mode="json")
            )
            assert response.status_code == 200, response.text
            for field in ("checkpoint", "owner_id", "source_binding", "request_hash"):
                assert field not in response.json()
            assert response.json()["synthetic"] is True
            connection_response = await client.post(
                f"{base}/fixture-connections", json={"target_id": str(workspace)}
            )
            assert connection_response.status_code == 200
            assert connection_response.json()["id"] == str(source.id)
            fresh = request.model_dump(mode="json") | {"request_key": "http-created"}
            created = await client.post(f"{base}/runs", json=fresh)
            assert created.status_code == 202, created.text
            conflict = request.model_dump(mode="json") | {"scenario": "empty"}
            assert (await client.post(f"{base}/runs", json=conflict)).status_code == 409
            foreign = request.model_dump(mode="json") | {"connection_id": str(uuid4())}
            assert (await client.post(f"{base}/runs", json=foreign)).status_code == 404
            for suffix in (f"/runs/{row.id}", f"/runs/{row.id}/diagnostics"):
                assert (
                    await client.get(
                        base.replace(str(workspace), str(outside_id)) + suffix
                    )
                ).status_code == 403
            assert (
                await client.post(
                    base.replace(str(workspace), str(outside_id)) + "/runs",
                    json=request.model_dump(mode="json"),
                )
            ).status_code == 403
            assert (await client.get(f"{base}/runs/{uuid4()}")).status_code == 404
            assert (
                await client.post(
                    f"{base}/fixture-connections", json={"target_id": str(outside_id)}
                )
            ).status_code == 400
            await worker.run()
            response = await client.get(f"{base}/runs/{row.id}")
            assert response.json()["status"] == "succeeded"
            assert response.headers["cache-control"] == "no-store"
            diagnostic = await client.get(f"{base}/runs/{row.id}/diagnostics")
            assert diagnostic.json()["attempts"][0]["outcome"] == "succeeded"
            assert (await client.post(f"{base}/runs/{row.id}/cancel")).json()[
                "status"
            ] == "succeeded"
            assert (
                await client.patch(
                    f"{base}/connections/{source.id}", json={"state": "disabled"}
                )
            ).status_code == 200
            assert (await client.post(f"{base}/runs", json=fresh)).status_code == 409
            await client.patch(
                f"{base}/connections/{source.id}", json={"state": "revoked"}
            )
            assert (
                await client.patch(
                    f"{base}/connections/{source.id}", json={"state": "active"}
                )
            ).status_code == 409
            app.dependency_overrides[get_settings] = lambda: settings(
                analytics_fixtures_enabled=False
            )
            assert (
                await client.post(f"{base}/runs", json=request.model_dump(mode="json"))
            ).status_code == 403
            app.dependency_overrides.pop(get_current_user_context)
            assert (await client.get(f"{base}/runs/{row.id}")).status_code == 401
        async with maker() as session:
            with pytest.raises(IntegrityError):
                async with session.begin_nested():
                    session.add(
                        AnalyticsIngestionRun(
                            organization_id=outside_id,
                            connection_id=source.id,
                            requested_by_id=actor,
                            request_key="bad",
                            request_hash="0" * 64,
                            sampled_at=NOW,
                            scenario="success",
                            next_attempt_at=NOW,
                        )
                    )
                    await session.flush()

    asyncio.run(run())


@pytest.mark.parametrize("operation", ["commit", "renew"])
def test_lease_expiry_during_connection_lock_wait(analytics_postgres, operation):
    maker, _, _ = analytics_postgres

    async def run():
        worker, source, row, _ = await setup(analytics_postgres)
        claim = await worker.claim_next()
        intent, _, _ = await worker.read_intent(claim)
        page = await FixtureAdapter().fetch_page(intent)
        async with maker.begin() as session:
            await session.execute(
                text(
                    "UPDATE analytics_ingestion_runs SET lease_expires_at="
                    "clock_timestamp() + interval '1 second' WHERE id=:id"
                ),
                {"id": row.id},
            )
        async with maker.begin() as blocker:
            await blocker.scalar(
                select(AnalyticsConnection)
                .where(AnalyticsConnection.id == source.id)
                .with_for_update()
            )
            task = asyncio.create_task(
                worker.commit_page(claim, intent, page)
                if operation == "commit"
                else worker.read_intent(claim)
            )
            await asyncio.sleep(1.2)
            assert not task.done()
        with pytest.raises(ClaimLost):
            await task
        assert await counts(maker) == (0, 0, 0)
        assert (await load(maker, row.id)).pages == 0

    asyncio.run(run())


@pytest.mark.parametrize("exhausted", [True, False])
def test_crash_budget_does_not_block_finalization(analytics_postgres, exhausted):
    maker, _, _ = analytics_postgres

    async def run():
        worker, _, row, _ = await setup(analytics_postgres)
        for attempt in range(3):
            claim = await worker.claim_next()
            if attempt == 2 and exhausted:
                intent, _, _ = await worker.read_intent(claim)
                await worker.commit_page(
                    claim, intent, await FixtureAdapter().fetch_page(intent)
                )
            await expire(maker, row.id)
        result = await worker.run()
        assert result[0]["outcome"] == ("succeeded" if exhausted else "failed")
        saved = await load(maker, row.id)
        assert saved.attempts == 3
        assert saved.error_code == (None if exhausted else "retry_budget_exhausted")
        assert await counts(maker) == ((1, 1, 1) if exhausted else (0, 0, 0))

    asyncio.run(run())


@pytest.mark.parametrize("invalid", ["identity", "cursor", "malformed", "oversized"])
def test_adapter_boundary_failures_are_permanent(
    analytics_postgres, monkeypatch, invalid
):
    from labelos_api.ingestion import processor

    maker, _, _ = analytics_postgres

    async def run():
        worker, _, row, _ = await setup(analytics_postgres, "pagination")
        claim = await worker.claim_next()
        intent, _, _ = await worker.read_intent(claim)
        await worker.commit_page(
            claim, intent, await FixtureAdapter().fetch_page(intent)
        )

        class InvalidAdapter:
            async def fetch_page(self, intent):
                page = await FixtureAdapter().fetch_page(intent)
                if invalid == "identity":
                    return page.model_copy(update={"provider_id": uuid4()})
                if invalid == "cursor":
                    return page.model_copy(
                        update={"next_checkpoint": intent.checkpoint}
                    )
                if invalid == "oversized":
                    return page.model_copy(update={"records": page.records * 101})
                return {"raw_sensitive_payload": "not retained"}

        monkeypatch.setattr(processor, "adapter_for", lambda *_: InvalidAdapter())
        assert await worker.process_claim(claim) == "failed"
        saved = await load(maker, row.id)
        assert saved.attempts == 1 and saved.pages == 1
        assert saved.error_code in {
            "adapter_identity_mismatch",
            "checkpoint_not_advancing",
            "malformed_data",
        }
        assert await counts(maker) == (1, 1, 1)

    asyncio.run(run())


def test_authorized_in_two_workspaces_cannot_cross_bind(analytics_postgres):
    maker, workspace, actor = analytics_postgres

    async def run():
        worker, source, row, request = await setup(analytics_postgres)
        async with maker() as session:
            other = Organization(
                name="Also authorized", slug="also-authorized", owner_user_id=actor
            )
            member = OrganizationMembership(
                organization=other,
                user_id=actor,
                role="owner",
                workspace_permission="owner",
            )
            profile = await session.scalar(
                select(UniversalProfile).where(UniversalProfile.user_id == actor)
            )
            WorkspaceMembership(
                workspace=other,
                profile=profile,
                organization_membership=member,
                status="active",
            )
            session.add(other)
            await session.commit()
            other_id = other.id
        async with maker() as session:
            with pytest.raises(service.IngestionError, match="connection_not_found"):
                await service.trigger(
                    session, other_id, request, actor=actor, settings=settings()
                )
            with pytest.raises(service.IngestionError, match="run_not_found"):
                await service.get_run(session, other_id, row.id, actor=actor)
            with pytest.raises(service.IngestionError, match="run_not_found"):
                await service.cancel(session, other_id, row.id, actor=actor)
            with pytest.raises(DBAPIError):
                async with session.begin_nested():
                    await session.execute(
                        text(
                            "UPDATE analytics_connections SET source_binding='changed' "
                            "WHERE id=:id"
                        ),
                        {"id": source.id},
                    )
            with pytest.raises(DBAPIError):
                async with session.begin_nested():
                    await session.execute(
                        text(
                            "UPDATE analytics_ingestion_runs "
                            "SET sampled_at=clock_timestamp() "
                            "WHERE id=:id"
                        ),
                        {"id": row.id},
                    )
        foreign_worker = IngestionProcessor(
            maker, settings=settings(), workspace_id=other_id
        )
        assert await foreign_worker.claim_next() is None
        claim = await worker.claim_next()
        assert await foreign_worker.process_claim(claim) == "claim_lost"

    asyncio.run(run())


def test_sanitized_worker_logs(analytics_postgres, monkeypatch, caplog):
    from labelos_api.ingestion import processor

    secret = "raw-provider-token-never-log"

    class BrokenAdapter:
        async def fetch_page(self, intent):
            raise RuntimeError(secret)

    async def run():
        worker, _, row, _ = await setup(analytics_postgres)
        monkeypatch.setattr(processor, "adapter_for", lambda *_: BrokenAdapter())
        with caplog.at_level("INFO", logger=processor.__name__):
            result = await worker.run()
        assert result == [
            {
                "run_id": str(row.id),
                "outcome": "failed",
                "failure_category": "internal_error",
            }
        ]
        record = next(
            r for r in caplog.records if r.message == "analytics_ingestion_outcome"
        )
        assert (
            record.run_id == str(row.id) and record.failure_category == "internal_error"
        )
        assert secret not in caplog.text and not record.exc_info

    asyncio.run(run())
