"""Private bounded process entrypoint: python -m labelos_api.analytics_worker --execute.

Uses the Publishing private-process convention, never a human HTTP worker token.
Only a trusted local process or private Cloud Run Job with DB access and a
deployment-set workspace may run. No worker HTTP surface is exposed.
"""

import argparse
import asyncio
import json
import os
from urllib.parse import urlsplit

from labelos_database.session import get_sessionmaker, reset_engine

from labelos_api.config import get_settings
from labelos_api.ingestion.adapters import require_fixtures
from labelos_api.ingestion.processor import IngestionProcessor
from labelos_api.logging import configure_logging


def validate_worker_settings(settings, *, purge=False):
    youtube = settings.analytics_worker_provider == "youtube"
    if youtube and not purge:
        from labelos_api.services.youtube_ingestion import require_youtube

        require_youtube(settings)
    elif not purge:
        require_fixtures(settings)
    if youtube and settings.analytics_worker_runtime == "cloud-run-job":
        if (
            not settings.requires_strict_startup_validation
            or not os.getenv("CLOUD_RUN_JOB")
            or not settings.database_url.startswith("postgresql+asyncpg://")
            or settings.database_echo
            or settings.analytics_worker_workspace_id is None
        ):
            raise RuntimeError("analytics_private_job_configuration_required")
        return
    if (
        not settings.database_url.startswith("postgresql+asyncpg://")
        or settings.database_echo
        or settings.analytics_worker_workspace_id is None
        or not (settings.is_development or settings.is_test)
        or urlsplit(settings.database_url).hostname
        not in {"localhost", "127.0.0.1", "::1"}
        or urlsplit(settings.database_url).query
        or os.getenv("K_SERVICE")
        or os.getenv("CLOUD_RUN_JOB")
    ):
        raise RuntimeError("analytics_fixture_worker_requires_scoped_local_postgresql")


async def run_sweep(settings):
    if not settings.analytics_execution_enabled:
        return {"status": "execution_disabled"}
    validate_worker_settings(settings)
    if settings.analytics_worker_provider == "youtube":
        await run_purge(settings)
    processor = IngestionProcessor(
        get_sessionmaker(settings),
        settings=settings,
        workspace_id=settings.analytics_worker_workspace_id,
    )
    return {"status": "completed", "outcomes": await processor.run()}


async def run_purge(settings):
    from labelos_api.services.analytics_retention import purge_workspace

    validate_worker_settings(settings, purge=True)
    async with get_sessionmaker(settings).begin() as session:
        removed = await purge_workspace(session, settings.analytics_worker_workspace_id)
    return {"status": "completed", "removed": removed}


def main(argv=None):
    parser = argparse.ArgumentParser(
        description="One bounded analytics ingestion or retention sweep"
    )
    action = parser.add_mutually_exclusive_group(required=True)
    action.add_argument("--execute", action="store_true")
    action.add_argument("--purge", action="store_true")
    arguments = parser.parse_args(argv)

    async def run():
        try:
            settings = get_settings()
            configure_logging(
                settings.log_level,
                service_name="analytics-worker",
                environment=settings.environment,
                log_format="json",
            )
            return await (
                run_purge(settings) if arguments.purge else run_sweep(settings)
            )
        except Exception:
            return {"status": "failed", "error_code": "worker_unavailable"}
        finally:
            await reset_engine()

    result = asyncio.run(run())
    print(json.dumps(result))
    return int(
        result["status"] == "failed"
        or any(
            item["outcome"]
            in {"failed", "interrupted", "claim_lost", "partially_completed"}
            for item in result.get("outcomes", [])
        )
    )


if __name__ == "__main__":
    raise SystemExit(main())
