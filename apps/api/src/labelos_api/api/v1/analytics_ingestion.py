"""Human-authorized triggers/status. Worker claiming is never exposed over HTTP."""

from contextlib import contextmanager
from datetime import datetime
from typing import Annotated, Literal
from uuid import UUID

from fastapi import APIRouter, Depends, HTTPException, Response
from labelos_database.models import AnalyticsIngestionAttempt, AnalyticsIngestionRecord
from pydantic import BaseModel, ConfigDict
from sqlalchemy import select
from sqlalchemy.exc import SQLAlchemyError

from labelos_api.auth import CurrentUserContext, SessionDep, get_current_user_context
from labelos_api.config import Settings, get_settings
from labelos_api.ingestion.adapters import FixtureDisabled
from labelos_api.services import analytics_ingestion as service
from labelos_api.services.analytics_service import AnalyticsServiceError
from labelos_api.services.youtube_ingestion import YouTubeConnectionRequest

router = APIRouter(
    prefix="/workspaces/{workspace_id}/analytics/ingestion", tags=["analytics"]
)
Context = Annotated[CurrentUserContext, Depends(get_current_user_context)]
Configuration = Annotated[Settings, Depends(get_settings)]


@contextmanager
def safe_errors():
    try:
        yield
    except service.IngestionError as error:
        raise HTTPException(error.status, error.code) from None
    except FixtureDisabled:
        raise HTTPException(403, "fixtures_disabled") from None
    except AnalyticsServiceError:
        raise HTTPException(409, "analytics_contract_conflict") from None
    except SQLAlchemyError:
        raise HTTPException(503, "ingestion_unavailable") from None


class ConnectionResponse(BaseModel):
    model_config = ConfigDict(from_attributes=True)
    id: UUID
    state: str
    metric_definition_id: UUID
    provider_id: UUID
    target_type: str
    target_id: UUID
    synthetic: bool = True


class StateRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")
    state: Literal["active", "disabled", "revoked"]


class RunResponse(BaseModel):
    model_config = ConfigDict(from_attributes=True)
    id: UUID
    connection_id: UUID
    status: str
    sampled_at: datetime
    created_at: datetime
    started_at: datetime | None
    completed_at: datetime | None
    next_attempt_at: datetime
    attempts: int
    pages: int
    inserted: int
    updated: int
    skipped: int
    rejected: int
    error_code: str | None
    synthetic: bool = True


async def run_response(session, workspace_id, row):
    with safe_errors():
        source = await service.connection(session, workspace_id, row.connection_id)
        return RunResponse.model_validate(row).model_copy(
            update={"synthetic": source.synthetic}
        )


@router.post("/youtube-connections", response_model=ConnectionResponse)
async def create_youtube_connection(
    workspace_id: UUID,
    payload: YouTubeConnectionRequest,
    session: SessionDep,
    context: Context,
    settings: Configuration,
):
    from labelos_api.services.youtube_ingestion import create_connection

    with safe_errors():
        return await create_connection(
            session, workspace_id, payload, actor=context, settings=settings
        )


@router.post("/fixture-connections", response_model=ConnectionResponse)
async def create_connection(
    workspace_id: UUID,
    payload: service.FixtureConnectionRequest,
    session: SessionDep,
    context: Context,
    settings: Configuration,
):
    with safe_errors():
        return await service.create_fixture_connection(
            session, workspace_id, payload, actor=context, settings=settings
        )


@router.patch("/connections/{connection_id}", response_model=ConnectionResponse)
async def change_connection(
    workspace_id: UUID,
    connection_id: UUID,
    payload: StateRequest,
    session: SessionDep,
    context: Context,
):
    with safe_errors():
        return await service.set_connection_state(
            session, workspace_id, connection_id, payload.state, actor=context
        )


@router.post("/runs", response_model=RunResponse, status_code=202)
async def trigger(
    workspace_id: UUID,
    payload: service.TriggerRequest,
    session: SessionDep,
    context: Context,
    settings: Configuration,
    response: Response,
):
    with safe_errors():
        row, created = await service.trigger(
            session, workspace_id, payload, actor=context, settings=settings
        )
    response.status_code = 202 if created else 200
    response.headers["Cache-Control"] = "no-store"
    return await run_response(session, workspace_id, row)


@router.get("/runs/{run_id}", response_model=RunResponse)
async def get_run(
    workspace_id: UUID,
    run_id: UUID,
    session: SessionDep,
    context: Context,
    response: Response,
):
    with safe_errors():
        row = await service.get_run(session, workspace_id, run_id, actor=context)
    response.headers["Cache-Control"] = "no-store"
    return await run_response(session, workspace_id, row)


@router.get("/runs/{run_id}/diagnostics")
async def diagnostics(
    workspace_id: UUID,
    run_id: UUID,
    session: SessionDep,
    context: Context,
    response: Response,
):
    with safe_errors():
        await service.get_run(session, workspace_id, run_id, actor=context)
    attempts = (
        await session.scalars(
            select(AnalyticsIngestionAttempt)
            .where(AnalyticsIngestionAttempt.run_id == run_id)
            .order_by(AnalyticsIngestionAttempt.number)
        )
    ).all()
    records = (
        await session.scalars(
            select(AnalyticsIngestionRecord)
            .where(
                AnalyticsIngestionRecord.run_id == run_id,
                AnalyticsIngestionRecord.organization_id == workspace_id,
                AnalyticsIngestionRecord.outcome == "rejected",
            )
            .order_by(AnalyticsIngestionRecord.page, AnalyticsIngestionRecord.position)
            .limit(1000)
        )
    ).all()
    response.headers["Cache-Control"] = "no-store"
    return {
        "attempts": [
            {
                "number": a.number,
                "started_at": a.started_at,
                "completed_at": a.completed_at,
                "outcome": a.outcome,
                "error_code": a.error_code,
            }
            for a in attempts
        ],
        "rejections": [
            {"page": r.page, "position": r.position, "error_code": r.error_code}
            for r in records
        ],
    }


@router.post("/runs/{run_id}/cancel", response_model=RunResponse)
async def cancel(
    workspace_id: UUID, run_id: UUID, session: SessionDep, context: Context
):
    with safe_errors():
        row = await service.cancel(session, workspace_id, run_id, actor=context)
        return await run_response(session, workspace_id, row)
