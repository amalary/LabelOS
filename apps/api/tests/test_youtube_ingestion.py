"""Real adapter code, synthetic HTTP/credentials, migrated disposable PostgreSQL."""

import asyncio
from datetime import UTC, datetime, timedelta
from uuid import uuid4

import httpx
import pytest
from labelos_database.models import (
    AnalyticsConnection,
    AnalyticsGovernedRun,
    AnalyticsObservation,
    AnalyticsObservationRetention,
    AnalyticsYouTubeBinding,
    CollectionRun,
    ProvenanceRecord,
    RealtimeEvent,
    User,
)
from sqlalchemy import func, select, text
from sqlalchemy.exc import DBAPIError

from labelos_api.analytics_worker import validate_worker_settings
from labelos_api.auth import (
    AuthenticatedPrincipal,
    CurrentUserContext,
    get_current_user_context,
    get_session,
)
from labelos_api.config import get_settings
from labelos_api.governance import (
    DatasetCreate,
    DocumentationCreate,
    DocumentationTransition,
    SourceRegistration,
    VersionCreate,
)
from labelos_api.ingestion.processor import IngestionProcessor
from labelos_api.main import create_app
from labelos_api.services import analytics_ingestion as runs
from labelos_api.services import analytics_service as observations
from labelos_api.services import youtube_ingestion as youtube
from labelos_api.services.analytics_retention import purge_workspace
from labelos_api.services.credential_store import CredentialPayload
from labelos_api.services.governance_service import GovernanceService
from test_analytics_ingestion import expire, load, settings
from test_analytics_postgres import analytics_postgres as analytics_postgres
from test_dataset_documentation import reviewable_datasheet

CHANNEL = "UC" + "A" * 22
POLICY = "synthetic-test-policy-v1"
SECRET = "synthetic-api-key-not-a-real-credential"
REFERENCE = "gcp-secret-manager://projects/test-project/secrets/test-youtube"


def config(workspace, **changes):
    return settings(
        **(
            dict(
                analytics_worker_provider="youtube",
                analytics_youtube_enabled=True,
                analytics_youtube_policy_ref=POLICY,
                analytics_retention_enabled=True,
                credential_store_backend="gcp-secret-manager",
                credential_store_gcp_project_id="test-project",
                youtube_research_credentials={workspace: REFERENCE},
            )
            | changes
        )
    )


async def prepare(db, *, metric="youtube.channel.views", retention_days=29):
    maker, workspace, actor = db
    async with maker() as session:
        gov = GovernanceService(session, workspace, actor=actor)
        source = await gov.register_source(
            SourceRegistration(key="youtube", display_name="YouTube")
        )
        dataset = await gov.create_dataset(
            DatasetCreate(
                key="public-counters",
                display_name="Counters",
                provider_id=source.id,
                owner_department="analytics",
            )
        )
        version = await gov.create_version(dataset.id, VersionCreate(version_key="v1"))
        sheet = reviewable_datasheet()
        sheet.retention.derived_data_days = retention_days
        document = await gov.document_version(
            version.id,
            DocumentationCreate(
                document=sheet,
                change_reason="Synthetic test approval",
                expected_revision=0,
                production_eligible=True,
            ),
        )
        for state in ("validated", "published"):
            document = await gov.transition_documentation(
                version.id,
                DocumentationTransition(
                    state=state,
                    expected_revision=document.revision,
                    change_reason="Synthetic test review",
                ),
            )
        await session.commit()
        source = await youtube.create_connection(
            session,
            workspace,
            youtube.YouTubeConnectionRequest(
                documentation_id=document.id,
                channel_id=CHANNEL,
                metric_key=metric,
                target_type="workspace",
                target_id=workspace,
                mapping_verified=True,
                accepted_policy_ref=POLICY,
            ),
            actor=actor,
            settings=config(workspace),
        )
    return source


async def trigger(db, source, *, key="sample", sampled_at=None, expected_revision=None):
    maker, workspace, actor = db
    async with maker() as session:
        return (
            await runs.trigger(
                session,
                workspace,
                runs.TriggerRequest(
                    connection_id=source.id,
                    request_key=key,
                    scenario="provider",
                    sampled_at=sampled_at or datetime.now(UTC),
                    expected_revision=expected_revision,
                ),
                actor=actor,
                settings=config(workspace),
            )
        )[0]


def mock_provider(monkeypatch, responses=None):
    calls = []
    stats = {
        "viewCount": "42",
        "subscriberCount": "1200",
        "videoCount": "5",
        "hiddenSubscriberCount": False,
    }
    responses = responses or [
        httpx.Response(
            200,
            json={
                "items": [
                    {
                        "id": CHANNEL,
                        "snippet": {"title": "Raw provider title must not be stored"},
                        "statistics": stats,
                    }
                ]
            },
        )
    ]

    def handler(request):
        calls.append(request)
        assert request.url.host == "www.googleapis.com"
        assert request.url.params["key"] == SECRET
        assert request.url.params["id"] == CHANNEL
        return responses[min(len(calls) - 1, len(responses) - 1)]

    real_adapter = youtube.YouTubeAdapter
    monkeypatch.setattr(
        youtube,
        "YouTubeAdapter",
        lambda **kwargs: real_adapter(transport=httpx.MockTransport(handler), **kwargs),
    )

    class Store:
        async def get(self, reference):
            assert reference == REFERENCE
            return CredentialPayload({"api_key": SECRET})

    monkeypatch.setattr(youtube, "build_credential_store", lambda _: Store())
    return calls


def worker(db):
    return IngestionProcessor(db[0], settings=config(db[1]), workspace_id=db[1])


def test_public_counter_atomic_provenance_and_duplicate_delivery(
    analytics_postgres, monkeypatch
):
    maker, workspace, actor = analytics_postgres
    calls = mock_provider(monkeypatch)

    async def run():
        source = await prepare(analytics_postgres)
        row = await trigger(analytics_postgres, source)
        processor = worker(analytics_postgres)
        claim = await processor.claim_next()
        intent, key, _ = await processor.read_intent(claim)
        adapter = await youtube.build_adapter(maker, config(workspace), claim, intent)
        page = await adapter.fetch_page(intent)
        await processor.commit_page(claim, intent, page)
        await processor.complete(claim)
        saved = await load(maker, row.id)
        assert saved.status == "succeeded" and saved.inserted == 1
        assert len(calls) == 1
        async with maker() as session:
            observation = await session.scalar(select(AnalyticsObservation))
            assert (
                observation.value_numeric == 42
                and observation.metadata_json["synthetic"] is False
            )
            assert observation.source_binding == f"youtube:{source.id}"
            assert CHANNEL not in str(observation.metadata_json)
            retention = await session.get(AnalyticsObservationRetention, observation.id)
            assert retention.expires_at <= retention.collected_at + timedelta(days=29)
            assert retention.expires_at <= row.sampled_at + timedelta(days=29)
            assert (
                await session.scalar(select(func.count()).select_from(ProvenanceRecord))
                == 2
            )
            link = await session.get(AnalyticsGovernedRun, row.id)
            collection = await session.get(CollectionRun, link.collection_run_id)
            assert collection.status == "succeeded" and collection.records_written == 1
            assert (
                await observations.list_observations(session, workspace, actor=actor)
            ).total == 1
        duplicate = await trigger(analytics_postgres, source, sampled_at=row.sampled_at)
        assert duplicate.id == row.id
        assert await processor.claim_next() is None
        assert len(calls) == 1

    asyncio.run(run())


@pytest.mark.parametrize(
    "stats,expected,status",
    [
        ({"subscriberCount": "1230", "hiddenSubscriberCount": False}, 1230, "known"),
        (
            {"subscriberCount": "1230", "hiddenSubscriberCount": True},
            None,
            "unavailable",
        ),
        ({}, None, "unavailable"),
        ({"subscriberCount": "0", "hiddenSubscriberCount": False}, 0, "known"),
    ],
)
def test_public_missing_hidden_and_zero(
    analytics_postgres, monkeypatch, stats, expected, status
):
    mock_provider(
        monkeypatch,
        [
            httpx.Response(
                200,
                json={
                    "items": [
                        {
                            "id": CHANNEL,
                            "snippet": {"title": "Not retained"},
                            "statistics": stats,
                        }
                    ]
                },
            )
        ],
    )

    async def run():
        source = await prepare(analytics_postgres, metric="youtube.channel.subscribers")
        row = await trigger(analytics_postgres, source)
        assert (await worker(analytics_postgres).run())[0]["outcome"] == "succeeded"
        async with analytics_postgres[0]() as session:
            observation = await session.scalar(select(AnalyticsObservation))
            assert (observation.value_numeric, observation.value_status) == (
                expected,
                status,
            )
        assert (await load(analytics_postgres[0], row.id)).inserted == 1

    asyncio.run(run())


@pytest.mark.parametrize(
    "status,reason,expected",
    [
        (503, None, "queued"),
        (403, "keyInvalid", "failed"),
        (403, "quotaExceeded", "failed"),
        (404, None, "failed"),
    ],
)
def test_provider_errors_one_attempt_and_safe_categories(
    analytics_postgres, monkeypatch, caplog, status, reason, expected
):
    calls = mock_provider(
        monkeypatch,
        [
            httpx.Response(
                status,
                headers={"Retry-After": "7"},
                json={"error": {"errors": [{"reason": reason}], "message": SECRET}},
            )
        ],
    )

    async def run():
        source = await prepare(analytics_postgres)
        row = await trigger(analytics_postgres, source)
        with caplog.at_level("INFO"):
            result = await worker(analytics_postgres).run()
        assert result[0]["outcome"] == expected
        assert len(calls) == 1  # No nested interactive-client retries.
        assert SECRET not in caplog.text and CHANNEL not in caplog.text
        async with analytics_postgres[0]() as session:
            assert (
                await session.scalar(
                    select(func.count()).select_from(AnalyticsObservation)
                )
                == 0
            )
        saved = await load(analytics_postgres[0], row.id)
        assert saved.error_code in {
            "provider_unavailable",
            "authentication_failed",
            "quota_exceeded",
            "data_unavailable",
        }

    asyncio.run(run())


def test_retention_hides_then_erases_and_preserves_lineage(
    analytics_postgres, monkeypatch
):
    maker, workspace, actor = analytics_postgres
    mock_provider(monkeypatch)
    monkeypatch.setattr(youtube, "RETENTION_WINDOW", timedelta(seconds=3))

    async def run():
        source = await prepare(analytics_postgres)
        await trigger(analytics_postgres, source)
        assert (await worker(analytics_postgres).run())[0]["outcome"] == "succeeded"
        async with maker() as session:
            observation = await session.scalar(select(AnalyticsObservation))
            binding = await session.get(AnalyticsYouTubeBinding, source.id)
            await asyncio.sleep(
                max(0, (binding.expires_at - datetime.now(UTC)).total_seconds()) + 0.1
            )
        async with maker() as session:
            assert (
                await observations.list_observations(session, workspace, actor=actor)
            ).total == 0
            with pytest.raises(observations.AnalyticsNotFoundError):
                await observations.observation_history(
                    session, workspace, observation.id, actor=actor
                )
        async with maker.begin() as session:
            assert await purge_workspace(session, workspace) == 1
        async with maker() as session:
            assert await session.get(AnalyticsObservation, observation.id) is None
            assert (
                await session.get(AnalyticsYouTubeBinding, source.id)
            ).channel_id is None
            assert (
                await session.scalar(select(func.count()).select_from(ProvenanceRecord))
                == 2
            )
            assert (
                await session.scalar(
                    select(func.count())
                    .select_from(RealtimeEvent)
                    .where(RealtimeEvent.event_type == "analytics.observations.expired")
                )
                == 1
            )
        async with maker.begin() as session:
            assert await purge_workspace(session, workspace) == 0

    asyncio.run(run())


def test_revocation_in_flight_no_write_and_immediate_erasure(
    analytics_postgres, monkeypatch
):
    maker, workspace, actor = analytics_postgres
    mock_provider(monkeypatch)

    async def run():
        source = await prepare(analytics_postgres)
        await trigger(analytics_postgres, source)
        await worker(analytics_postgres).run()
        row = await trigger(analytics_postgres, source, key="inflight")
        processor = worker(analytics_postgres)
        claim = await processor.claim_next()
        intent, _, _ = await processor.read_intent(claim)
        page = await (
            await youtube.build_adapter(maker, config(workspace), claim, intent)
        ).fetch_page(intent)
        async with maker() as session:
            await runs.set_connection_state(
                session, workspace, source.id, "revoked", actor=actor
            )
        with pytest.raises(runs.IngestionError):
            await processor.commit_page(claim, intent, page)
        assert await processor.process_claim(claim) == "failed"
        async with maker() as session:
            assert (
                await session.scalar(
                    select(func.count()).select_from(AnalyticsObservation)
                )
                == 0
            )
        assert (await load(maker, row.id)).inserted == 0

    asyncio.run(run())


def test_governance_revocation_and_scoped_credentials(analytics_postgres, monkeypatch):
    maker, workspace, actor = analytics_postgres
    calls = mock_provider(monkeypatch)

    async def run():
        source = await prepare(analytics_postgres)
        row = await trigger(analytics_postgres, source)
        processor = IngestionProcessor(
            maker,
            settings=config(
                workspace, youtube_research_credentials={uuid4(): REFERENCE}
            ),
            workspace_id=workspace,
        )
        assert (await processor.run())[0]["outcome"] == "failed"
        assert (
            await load(maker, row.id)
        ).error_code == "youtube_credentials_not_configured"
        assert calls == []
        row = await trigger(analytics_postgres, source, key="policy-revoked")
        processor = IngestionProcessor(
            maker,
            settings=config(
                workspace, analytics_youtube_policy_ref="new-unaccepted-policy"
            ),
            workspace_id=workspace,
        )
        assert (await processor.run())[0]["outcome"] == "failed"
        assert calls == []
        async with maker() as session:
            with pytest.raises(runs.IngestionError):
                await runs.trigger(
                    session,
                    workspace,
                    runs.TriggerRequest(
                        connection_id=source.id,
                        request_key="backdate",
                        scenario="provider",
                        sampled_at=datetime(2020, 1, 1, tzinfo=UTC),
                    ),
                    actor=actor,
                    settings=config(workspace),
                )

    asyncio.run(run())


def test_generic_youtube_writes_still_denied_and_retention_is_immutable(
    analytics_postgres, monkeypatch
):
    maker, workspace, actor = analytics_postgres
    mock_provider(monkeypatch)

    async def run():
        source = await prepare(analytics_postgres)
        async with maker() as session:
            with pytest.raises(
                observations.AnalyticsRelationshipError, match="retention"
            ):
                await observations.create_observation_result(
                    session,
                    workspace,
                    observations.AnalyticsObservationCreate(
                        metric_definition_id=source.metric_definition_id,
                        target_type="workspace",
                        observed_at=datetime.now(UTC),
                        source_binding=source.source_binding,
                        value_numeric=4,
                    ),
                    actor=actor,
                )
        await trigger(analytics_postgres, source)
        await worker(analytics_postgres).run()
        async with maker() as session:
            row = await session.scalar(select(AnalyticsObservation))
            for sql in (
                "DELETE FROM analytics_observations WHERE id=:id",
                "DELETE FROM analytics_observation_retention WHERE observation_id=:id",
                "UPDATE analytics_observation_retention "
                "SET expires_at=expires_at+interval '1 day' WHERE observation_id=:id",
            ):
                with pytest.raises(DBAPIError):
                    async with session.begin_nested():
                        await session.execute(text(sql), {"id": row.id})

    asyncio.run(run())


def test_restart_after_final_page_keeps_one_provenance_chain(
    analytics_postgres, monkeypatch
):
    maker, workspace, _ = analytics_postgres
    calls = mock_provider(monkeypatch)

    async def run():
        source = await prepare(analytics_postgres)
        row = await trigger(analytics_postgres, source)
        first = worker(analytics_postgres)
        claim = await first.claim_next()
        intent, _, _ = await first.read_intent(claim)
        page = await (
            await youtube.build_adapter(maker, config(workspace), claim, intent)
        ).fetch_page(intent)
        await first.commit_page(claim, intent, page)
        await expire(maker, row.id)
        assert (await worker(analytics_postgres).run())[0]["outcome"] == "succeeded"
        assert len(calls) == 1
        async with maker() as session:
            assert (
                await session.scalar(select(func.count()).select_from(ProvenanceRecord))
                == 2
            )

    asyncio.run(run())


def test_corrections_expire_together_and_no_derived_comparisons(
    analytics_postgres, monkeypatch
):
    maker, workspace, actor = analytics_postgres
    responses = [
        httpx.Response(
            200,
            json={
                "items": [
                    {
                        "id": CHANNEL,
                        "snippet": {"title": "Private request memory"},
                        "statistics": {"viewCount": str(value)},
                    }
                ]
            },
        )
        for value in (42, 43)
    ]
    mock_provider(monkeypatch, responses)

    async def run():
        source = await prepare(analytics_postgres)
        first = await trigger(analytics_postgres, source)
        await worker(analytics_postgres).run()
        revised = await trigger(
            analytics_postgres,
            source,
            key="correction",
            sampled_at=first.sampled_at,
            expected_revision=1,
        )
        assert (await worker(analytics_postgres).run())[0]["outcome"] == "succeeded"
        assert (await load(maker, revised.id)).updated == 1
        async with maker() as session:
            values = (
                await session.scalars(
                    select(AnalyticsObservation).order_by(AnalyticsObservation.revision)
                )
            ).all()
            assert [(o.value_numeric, o.is_current) for o in values] == [
                (42, False),
                (43, True),
            ]
            retention = (
                await session.scalars(select(AnalyticsObservationRetention))
            ).all()
            assert len({r.expires_at for r in retention}) == 1
            assert all("expires_at" in o.metadata_json for o in values)
            with pytest.raises(
                observations.AnalyticsRelationshipError, match="derived"
            ):
                await observations.compare_previous_period(
                    session,
                    workspace,
                    current_start=first.sampled_at - timedelta(minutes=1),
                    current_end=first.sampled_at + timedelta(minutes=1),
                    actor=actor,
                    query=observations.AnalyticsObservationQuery(
                        metric_definition_id=source.metric_definition_id,
                        target_type="workspace",
                        target_id=workspace,
                    ),
                    aggregation="latest",
                )
            await runs.set_connection_state(
                session, workspace, source.id, "revoked", actor=actor
            )
        async with maker() as session:
            assert (
                await session.scalar(
                    select(func.count()).select_from(AnalyticsObservation)
                )
                == 0
            )
            assert (
                await session.scalar(
                    select(func.count()).select_from(AnalyticsObservationRetention)
                )
                == 0
            )
            assert (
                await session.scalar(select(func.count()).select_from(ProvenanceRecord))
                == 4
            )

    asyncio.run(run())


def test_provenance_failure_rolls_back_page_and_retention(
    analytics_postgres, monkeypatch
):
    maker, _, _ = analytics_postgres
    mock_provider(monkeypatch)
    original = youtube.ProvenanceService.transform

    async def failed(self, payload):
        await original(self, payload)
        raise RuntimeError("synthetic persistence interruption")

    async def run():
        source = await prepare(analytics_postgres)
        row = await trigger(analytics_postgres, source)
        monkeypatch.setattr(youtube.ProvenanceService, "transform", failed)
        assert (await worker(analytics_postgres).run())[0]["outcome"] == "interrupted"
        async with maker() as session:
            for model in (
                AnalyticsObservation,
                AnalyticsObservationRetention,
                ProvenanceRecord,
            ):
                assert (
                    await session.scalar(select(func.count()).select_from(model)) == 0
                )
            assert (
                await session.scalar(
                    select(func.count())
                    .select_from(RealtimeEvent)
                    .where(RealtimeEvent.event_type.like("analytics.%"))
                )
                == 0
            )
        assert (await load(maker, row.id)).pages == 0
        monkeypatch.setattr(youtube.ProvenanceService, "transform", original)
        await expire(maker, row.id)
        assert (await worker(analytics_postgres).run())[0]["outcome"] == "succeeded"

    asyncio.run(run())


def test_database_requires_retention_even_if_caller_omits_it(analytics_postgres):
    maker, workspace, actor = analytics_postgres

    async def run():
        source = await prepare(analytics_postgres)
        async with maker() as session:
            session.info["youtube_ingestion_scope"] = (
                source.metric_definition_id,
                source.source_binding,
            )
            await observations.ingest_observations_uncommitted(
                session,
                workspace,
                [
                    observations.AnalyticsObservationCreate(
                        metric_definition_id=source.metric_definition_id,
                        target_type="workspace",
                        observed_at=datetime.now(UTC),
                        source_binding=source.source_binding,
                        value_numeric=99,
                    )
                ],
                actor=actor,
            )
            with pytest.raises(DBAPIError):
                await session.commit()
            await session.rollback()
        async with maker() as session:
            assert (
                await session.scalar(
                    select(func.count()).select_from(AnalyticsObservation)
                )
                == 0
            )
            assert (
                await session.scalar(
                    select(func.count())
                    .select_from(RealtimeEvent)
                    .where(RealtimeEvent.event_type.like("analytics.%"))
                )
                == 0
            )

    asyncio.run(run())


def test_superseded_documentation_stops_collection(analytics_postgres, monkeypatch):
    maker, workspace, actor = analytics_postgres
    calls = mock_provider(monkeypatch)

    async def run():
        source = await prepare(analytics_postgres)
        row = await trigger(analytics_postgres, source)
        async with maker() as session:
            binding = await session.get(AnalyticsYouTubeBinding, source.id)
            from labelos_database.models import DatasetDocumentation

            document = await session.get(DatasetDocumentation, binding.documentation_id)
            gov = GovernanceService(session, workspace, actor=actor)
            await gov.document_version(
                document.version_id,
                DocumentationCreate(
                    document=reviewable_datasheet(),
                    change_reason="New review needed",
                    expected_revision=document.revision,
                    production_eligible=False,
                ),
            )
            await session.commit()
        assert (await worker(analytics_postgres).run())[0]["outcome"] == "failed"
        assert (await load(maker, row.id)).error_code == "youtube_governance_invalid"
        assert calls == []

    asyncio.run(run())


def test_youtube_http_boundary_and_synthetic_label(analytics_postgres, monkeypatch):
    maker, workspace, actor = analytics_postgres
    mock_provider(monkeypatch)

    async def run():
        source = await prepare(analytics_postgres)
        async with maker() as session:
            user = await session.get(User, actor)
            binding = await session.get(AnalyticsYouTubeBinding, source.id)
        app = create_app()

        async def context():
            return CurrentUserContext(
                user=user,
                memberships=(),
                principal=AuthenticatedPrincipal(
                    provider="workos", subject="synthetic-test-owner", session_id="test"
                ),
            )

        async def sessions():
            async with maker() as session:
                yield session

        app.dependency_overrides[get_current_user_context] = context
        app.dependency_overrides[get_session] = sessions
        app.dependency_overrides[get_settings] = lambda: config(workspace)
        base = f"/api/v1/workspaces/{workspace}/analytics/ingestion"
        body = {
            "documentation_id": str(binding.documentation_id),
            "channel_id": CHANNEL,
            "metric_key": "youtube.channel.views",
            "target_type": "workspace",
            "target_id": str(workspace),
            "mapping_verified": True,
            "accepted_policy_ref": POLICY,
        }
        async with httpx.AsyncClient(
            transport=httpx.ASGITransport(app=app), base_url="http://test"
        ) as client:
            response = await client.post(base + "/youtube-connections", json=body)
            assert response.status_code == 200, response.text
            assert response.json()["synthetic"] is False
            assert response.json()["id"] == str(source.id)
            assert CHANNEL not in response.text and REFERENCE not in response.text
            assert (
                await client.post(
                    base + "/youtube-connections",
                    json=body | {"accepted_policy_ref": "unapproved"},
                )
            ).status_code == 403
            assert (
                await client.post(
                    base.replace(str(workspace), str(uuid4())) + "/youtube-connections",
                    json=body,
                )
            ).status_code == 403
            created = await client.post(
                base + "/runs",
                json={
                    "connection_id": str(source.id),
                    "request_key": "http-live-code",
                    "scenario": "provider",
                    "sampled_at": datetime.now(UTC).isoformat(),
                },
            )
            assert created.status_code == 202, created.text
            assert created.json()["synthetic"] is False
            await worker(analytics_postgres).run()
            status = await client.get(base + f"/runs/{created.json()['id']}")
            assert (
                status.json()["status"] == "succeeded"
                and status.json()["synthetic"] is False
            )
            observations_response = await client.get(
                f"/api/v1/workspaces/{workspace}/analytics/observations"
            )
            assert observations_response.status_code == 200
            assert observations_response.headers["Cache-Control"] == "no-store"
            assert (await client.post("/internal/analytics/run-due")).status_code == 404

    asyncio.run(run())


def test_private_job_authority_boundary(monkeypatch):
    workspace = uuid4()
    values = dict(
        environment="production",
        analytics_worker_workspace_id=workspace,
        database_url="postgresql+asyncpg://user@private-db/test",
        analytics_worker_runtime="cloud-run-job",
    )
    with pytest.raises(RuntimeError):
        validate_worker_settings(config(workspace, **values))
    monkeypatch.setenv("CLOUD_RUN_JOB", "synthetic-test-job")
    validate_worker_settings(config(workspace, **values))
    for invalid in (
        {"database_echo": True},
        {"analytics_worker_workspace_id": None},
        {"environment": "test"},
    ):
        with pytest.raises(RuntimeError):
            validate_worker_settings(config(workspace, **(values | invalid)))


def test_shorter_reviewed_retention_is_respected(analytics_postgres, monkeypatch):
    maker, _, _ = analytics_postgres
    mock_provider(monkeypatch)

    async def run():
        before = datetime.now(UTC)
        source = await prepare(analytics_postgres, retention_days=1)
        await trigger(analytics_postgres, source)
        assert (await worker(analytics_postgres).run())[0]["outcome"] == "succeeded"
        async with maker() as session:
            binding = await session.get(AnalyticsYouTubeBinding, source.id)
            retained = await session.scalar(select(AnalyticsObservationRetention))
            assert before < binding.expires_at <= datetime.now(UTC) + timedelta(days=1)
            assert retained.expires_at == binding.expires_at

    asyncio.run(run())


def test_disappeared_channel_erases_previous_samples(analytics_postgres, monkeypatch):
    maker, _, _ = analytics_postgres
    responses = [
        httpx.Response(
            200,
            json={
                "items": [
                    {
                        "id": CHANNEL,
                        "snippet": {"title": "Memory only"},
                        "statistics": {"viewCount": "42"},
                    }
                ]
            },
        ),
        httpx.Response(200, json={"items": []}),
    ]
    mock_provider(monkeypatch, responses)

    async def run():
        source = await prepare(analytics_postgres)
        await trigger(analytics_postgres, source)
        assert (await worker(analytics_postgres).run())[0]["outcome"] == "succeeded"
        second = await trigger(analytics_postgres, source, key="now-unavailable")
        assert (await worker(analytics_postgres).run())[0]["outcome"] == "failed"
        assert (await load(maker, second.id)).error_code == "data_unavailable"
        async with maker() as session:
            assert (
                await session.scalar(
                    select(func.count()).select_from(AnalyticsObservation)
                )
                == 0
            )
            assert (
                await session.get(AnalyticsYouTubeBinding, source.id)
            ).channel_id is None

    asyncio.run(run())


def test_provider_retry_survives_worker_restart(analytics_postgres, monkeypatch):
    maker, _, _ = analytics_postgres
    calls = mock_provider(
        monkeypatch,
        [
            httpx.Response(503, headers={"Retry-After": "2"}),
            httpx.Response(
                200,
                json={
                    "items": [
                        {
                            "id": CHANNEL,
                            "snippet": {"title": "Memory only"},
                            "statistics": {"viewCount": "42"},
                        }
                    ]
                },
            ),
        ],
    )

    async def run():
        source = await prepare(analytics_postgres)
        row = await trigger(analytics_postgres, source)
        assert (await worker(analytics_postgres).run())[0]["outcome"] == "queued"
        saved = await load(maker, row.id)
        assert saved.attempts == 1 and len(calls) == 1
        assert await worker(analytics_postgres).claim_next() is None
        await asyncio.sleep(
            max(0, (saved.next_attempt_at - datetime.now(UTC)).total_seconds()) + 0.05
        )
        assert (await worker(analytics_postgres).run())[0]["outcome"] == "succeeded"
        saved = await load(maker, row.id)
        assert saved.attempts == 2 and saved.inserted == 1 and len(calls) == 2
        async with maker() as session:
            link = await session.get(AnalyticsGovernedRun, row.id)
            collection = await session.get(CollectionRun, link.collection_run_id)
            assert collection.status == "succeeded" and collection.records_written == 1

    asyncio.run(run())


def test_adapter_construction_rechecks_lease_after_connection_wait(
    analytics_postgres, monkeypatch
):
    maker, workspace, _ = analytics_postgres
    calls = mock_provider(monkeypatch)

    async def run():
        source = await prepare(analytics_postgres)
        await trigger(analytics_postgres, source)
        processor = IngestionProcessor(
            maker,
            settings=config(workspace, analytics_worker_lease_seconds=5),
            workspace_id=workspace,
        )
        claim = await processor.claim_next()
        intent, _, _ = await processor.read_intent(claim)
        async with maker.begin() as blocker:
            await blocker.get(AnalyticsConnection, source.id, with_for_update=True)
            pending = asyncio.create_task(
                youtube.build_adapter(maker, config(workspace), claim, intent)
            )
            await asyncio.sleep(5.2)
            assert not pending.done()
        with pytest.raises(runs.IngestionError, match="lease_lost"):
            await pending
        assert calls == []
        assert (await worker(analytics_postgres).run())[0]["outcome"] == "succeeded"

    asyncio.run(run())
