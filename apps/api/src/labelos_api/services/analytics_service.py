import hashlib
import json
from dataclasses import dataclass
from datetime import UTC, date, datetime
from decimal import Decimal, InvalidOperation
from enum import Enum, StrEnum
from typing import Any
from uuid import UUID

from labelos_database.models import (
    AnalyticsMetricDefinition,
    AnalyticsMetricValueType,
    AnalyticsObservation,
    AnalyticsProvider,
    User,
)
from sqlalchemy import select
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession

from labelos_api.authorization import (
    AuthorizationActorInput,
    AuthorizationResource,
    Capability,
    ResourceKind,
    authorization_service,
)
from labelos_api.realtime import RealtimeEventType, RealtimePublisher
from labelos_api.repositories import analytics
from labelos_api.services.metric_contracts import MetricContract, canonical_hash, utc


class AnalyticsServiceError(ValueError):
    """Base error for analytics business-rule failures."""


class AnalyticsNotFoundError(AnalyticsServiceError):
    pass


class AnalyticsRelationshipError(AnalyticsServiceError):
    pass


class AnalyticsIdempotencyConflictError(AnalyticsServiceError):
    pass


class AnalyticsAuthorizationError(AnalyticsServiceError):
    def __init__(self, reason: str) -> None:
        super().__init__(reason)
        self.reason = reason


MAX_ANALYTICS_LIST_LIMIT = 500
MAX_ANALYTICS_REPORTING_OBSERVATIONS = 10_000
ANALYTICS_TARGET_TYPES = frozenset(
    {"workspace", "artist_profile", "campaign", "campaign_object"}
)
SUPPORTED_CAMPAIGN_OBJECT_TYPES = frozenset(
    {"goal", "marketing_content_item", "milestone"}
)
NUMERIC_ANALYTICS_VALUE_TYPES = frozenset(
    {AnalyticsMetricValueType.decimal, AnalyticsMetricValueType.integer}
)


class AnalyticsAggregation(Enum):
    sum = "sum"
    average = "average"
    min = "min"
    max = "max"
    latest = "latest"
    count = "count"


class AnalyticsComparisonStatus(StrEnum):
    compared = "compared"
    no_current_data = "no_current_data"
    no_previous_period = "no_previous_period"
    zero_previous_value = "zero_previous_value"


@dataclass(frozen=True, kw_only=True)
class AnalyticsProviderRef:
    key: str
    display_name: str | None = None
    provider_type: str = "internal"
    external_account_id: str | None = None
    metadata: dict | None = None


@dataclass(frozen=True, kw_only=True)
class AnalyticsMetricDefinitionCreate:
    contract_version: int = 0
    contract: dict | None = None
    key: str
    display_name: str
    provider: AnalyticsProviderRef
    description: str | None = None
    value_type: AnalyticsMetricValueType | str = AnalyticsMetricValueType.decimal
    default_unit: str | None = None
    aggregation: str | None = None
    metadata: dict | None = None


@dataclass(frozen=True, kw_only=True)
class AnalyticsObservationCreate:
    source_binding: str | None = None
    period_end: datetime | None = None
    value_status: str = "known"
    metric_definition_id: UUID
    target_type: str
    observed_at: datetime
    target_id: UUID | None = None
    artist_profile_id: UUID | None = None
    campaign_id: UUID | None = None
    campaign_object_type: str | None = None
    campaign_object_id: UUID | None = None
    value_numeric: Decimal | int | float | str | None = None
    value_text: str | None = None
    value_boolean: bool | None = None
    value_json: dict | None = None
    unit: str | None = None
    source_record_id: str | None = None
    idempotency_key: str | None = None
    dimensions: dict | None = None
    metadata: dict | None = None


@dataclass(frozen=True, kw_only=True)
class AnalyticsObservationCreateResult:
    observation: AnalyticsObservation
    created: bool


@dataclass(frozen=True, kw_only=True)
class AnalyticsBulkObservationError:
    index: int
    code: str
    detail: str


class AnalyticsBulkIngestionError(AnalyticsServiceError):
    def __init__(self, errors: list[AnalyticsBulkObservationError]) -> None:
        super().__init__("Analytics bulk ingestion batch is invalid")
        self.errors = tuple(errors)


@dataclass(frozen=True, kw_only=True)
class AnalyticsBulkObservationResult:
    index: int
    observation: AnalyticsObservation
    created: bool


@dataclass(frozen=True, kw_only=True)
class AnalyticsBulkObservationIngestResult:
    results: tuple[AnalyticsBulkObservationResult, ...]
    created_count: int
    existing_count: int
    transaction: str = "all_or_nothing"


@dataclass(frozen=True, kw_only=True)
class AnalyticsObservationQuery:
    metric_definition_id: UUID | None = None
    provider_id: UUID | None = None
    target_type: str | None = None
    target_id: UUID | None = None
    artist_profile_id: UUID | None = None
    campaign_id: UUID | None = None
    campaign_object_type: str | None = None
    campaign_object_id: UUID | None = None
    observed_start: datetime | None = None
    observed_end: datetime | None = None
    observed_before: datetime | None = None


@dataclass(frozen=True, kw_only=True)
class AnalyticsSeriesPoint:
    bucket_date: date
    value: Decimal | str | bool | dict[str, Any] | None
    observation_count: int


@dataclass(frozen=True, kw_only=True)
class AnalyticsHistoricalSeries:
    aggregation: AnalyticsAggregation
    points: tuple[AnalyticsSeriesPoint, ...]
    value_type: AnalyticsMetricValueType | None
    unit: str | None
    provider_id: UUID | None
    metric_definition_id: UUID | None
    observation_count: int


@dataclass(frozen=True, kw_only=True)
class AnalyticsPreviousPeriodComparison:
    aggregation: AnalyticsAggregation
    current_start: datetime
    current_end: datetime
    previous_start: datetime
    previous_end: datetime
    current_value: Decimal | str | bool | dict[str, Any] | None
    previous_value: Decimal | str | bool | dict[str, Any] | None
    current_observation_count: int
    previous_observation_count: int
    absolute_change: Decimal | None
    percentage_change: Decimal | None
    status: AnalyticsComparisonStatus


def _coerce_metric_value_type(
    value: AnalyticsMetricValueType | str,
) -> AnalyticsMetricValueType:
    try:
        return (
            value
            if isinstance(value, AnalyticsMetricValueType)
            else AnalyticsMetricValueType(value)
        )
    except ValueError as exc:
        raise AnalyticsRelationshipError("Invalid analytics metric value type") from exc


def _normalize_text(value: str | None, field_name: str) -> str:
    if not isinstance(value, str) or not value.strip():
        raise AnalyticsRelationshipError(f"{field_name} is required")
    return value.strip()


def _normalize_optional_text(value: str | None) -> str | None:
    if value is None:
        return None
    normalized = value.strip()
    return normalized or None


def _json_object(value: dict | None, field_name: str) -> dict:
    if value is None:
        return {}
    if not isinstance(value, dict):
        raise AnalyticsRelationshipError(f"{field_name} must be a JSON object")
    try:
        json.dumps(value, allow_nan=False)
    except (TypeError, ValueError) as exc:
        raise AnalyticsRelationshipError(
            f"{field_name} must contain finite JSON values"
        ) from exc
    return value


def _validate_list_pagination(*, limit: int, offset: int) -> None:
    if limit < 1 or limit > MAX_ANALYTICS_LIST_LIMIT:
        raise AnalyticsRelationshipError(
            "Analytics list limit must be between 1 and 500"
        )
    if offset < 0:
        raise AnalyticsRelationshipError(
            "Analytics list offset must be greater than or equal to 0"
        )


def _normalize_aggregation(
    value: AnalyticsAggregation | str | None,
    *,
    fallback: str | None = None,
) -> AnalyticsAggregation:
    raw_value = value or fallback or AnalyticsAggregation.latest
    try:
        return (
            raw_value
            if isinstance(raw_value, AnalyticsAggregation)
            else AnalyticsAggregation(str(raw_value))
        )
    except ValueError as exc:
        raise AnalyticsRelationshipError("Invalid analytics aggregation") from exc


def _observation_typed_value(
    observation: AnalyticsObservation,
) -> Decimal | str | bool | dict[str, Any] | None:
    value_type = observation.metric_definition.value_type
    if value_type in NUMERIC_ANALYTICS_VALUE_TYPES:
        return observation.value_numeric
    if value_type == AnalyticsMetricValueType.string:
        return observation.value_text
    if value_type == AnalyticsMetricValueType.boolean:
        return observation.value_boolean
    return observation.value_json


def _bucket_date(observed_at: datetime) -> date:
    if observed_at.tzinfo is None:
        return observed_at.date()
    return observed_at.astimezone(UTC).date()


def _require_single_metric_context(
    observations: list[AnalyticsObservation],
) -> AnalyticsMetricDefinition | None:
    metric_definitions = {
        observation.metric_definition_id: observation.metric_definition
        for observation in observations
    }
    if len(metric_definitions) > 1:
        raise AnalyticsRelationshipError(
            "Numeric analytics aggregation requires a single metric definition"
        )
    return next(iter(metric_definitions.values()), None)


def _require_numeric_aggregation_context(
    observations: list[AnalyticsObservation],
    aggregation: AnalyticsAggregation,
) -> None:
    if aggregation not in {
        AnalyticsAggregation.sum,
        AnalyticsAggregation.average,
        AnalyticsAggregation.min,
        AnalyticsAggregation.max,
    }:
        return
    metric_definition = _require_single_metric_context(observations)
    if metric_definition is None:
        return
    if metric_definition.value_type not in NUMERIC_ANALYTICS_VALUE_TYPES:
        raise AnalyticsRelationshipError(
            "Numeric analytics aggregation is only valid for numeric metrics"
        )
    units = {observation.unit for observation in observations}
    if len(units) > 1:
        raise AnalyticsRelationshipError(
            "Numeric analytics aggregation requires a single unit"
        )
    providers = {observation.provider_id for observation in observations}
    if len(providers) > 1:
        raise AnalyticsRelationshipError(
            "Numeric analytics aggregation requires a single provider"
        )


async def _validate_contract_query(session, workspace_id, query, metric, aggregation):
    if metric is None:
        contracted = await session.scalar(
            select(AnalyticsMetricDefinition.id)
            .where(
                AnalyticsMetricDefinition.organization_id == workspace_id,
                AnalyticsMetricDefinition.contract_version > 0,
            )
            .limit(1)
        )
        if contracted:
            raise AnalyticsRelationshipError(
                "Contract aggregations require an explicit metric definition"
            )
        return
    if not metric.contract_version:
        return
    contract = MetricContract.model_validate(metric.contract)
    if aggregation.value not in contract.aggregations:
        raise AnalyticsRelationshipError(
            "Aggregation is not allowed by the metric contract"
        )
    if contract.dimensional_grain:
        raise AnalyticsRelationshipError(
            "Dimensional aggregation is not supported; inspect "
            "observations at their declared grain"
        )
    if query.target_type is None or query.target_id is None:
        raise AnalyticsRelationshipError(
            "Contract aggregation requires one explicit target"
        )
    for instant in (query.observed_start, query.observed_end, query.observed_before):
        if instant is not None:
            try:
                utc(instant)
            except ValueError as exc:
                raise AnalyticsRelationshipError(str(exc)) from exc
    # Distinct source bindings or contextual relationships must never collapse.
    statement = analytics._filtered_observations_statement(
        workspace_id,
        metric_definition_id=metric.id,
        target_type=query.target_type,
        target_id=query.target_id,
        observed_start=query.observed_start,
        observed_end=query.observed_end,
        observed_before=query.observed_before,
    ).subquery()
    grains = await session.execute(
        select(
            statement.c.source_binding,
            statement.c.artist_profile_id,
            statement.c.campaign_id,
            statement.c.campaign_object_type,
        )
        .distinct()
        .limit(2)
    )
    if len(grains.all()) > 1:
        raise AnalyticsRelationshipError(
            "Aggregation spans multiple source/context grains"
        )
    if contract.measurement_kind == "interval" and aggregation.value not in {
        "latest",
        "count",
    }:
        for boundary in (
            query.observed_start,
            query.observed_end,
            query.observed_before,
        ):
            if boundary is None:
                continue
            crossing = await session.scalar(
                select(AnalyticsObservation.id)
                .where(
                    AnalyticsObservation.organization_id == workspace_id,
                    AnalyticsObservation.metric_definition_id == metric.id,
                    AnalyticsObservation.target_type == query.target_type,
                    AnalyticsObservation.target_id == query.target_id,
                    AnalyticsObservation.is_current.is_(True),
                    AnalyticsObservation.observed_at < boundary,
                    AnalyticsObservation.period_end > boundary,
                )
                .limit(1)
            )
            if crossing:
                raise AnalyticsRelationshipError(
                    "Query boundary cuts a measurement period"
                )


def _is_sql_numeric_aggregation(
    metric_definition: AnalyticsMetricDefinition | None,
    aggregation: AnalyticsAggregation,
) -> bool:
    return (
        metric_definition is not None
        and metric_definition.value_type in NUMERIC_ANALYTICS_VALUE_TYPES
        and aggregation
        in {
            AnalyticsAggregation.sum,
            AnalyticsAggregation.average,
            AnalyticsAggregation.min,
            AnalyticsAggregation.max,
            AnalyticsAggregation.count,
        }
    )


def _validate_sql_numeric_context(
    *,
    provider_count: int,
    unit_count: int,
    aggregation: AnalyticsAggregation,
) -> None:
    if provider_count > 1:
        raise AnalyticsRelationshipError(
            "Numeric analytics aggregation requires a single provider"
        )
    if aggregation != AnalyticsAggregation.count and unit_count > 1:
        raise AnalyticsRelationshipError(
            "Numeric analytics aggregation requires a single unit"
        )


def _aggregate_observations(
    observations: list[AnalyticsObservation],
    aggregation: AnalyticsAggregation,
) -> Decimal | str | bool | dict[str, Any] | None:
    if not observations:
        return None
    if aggregation == AnalyticsAggregation.count:
        return Decimal(len(observations))
    if aggregation == AnalyticsAggregation.latest:
        return _observation_typed_value(observations[-1])
    if aggregation == AnalyticsAggregation.sum:
        intervals = sorted(
            (o for o in observations if o.period_end is not None),
            key=lambda o: o.observed_at,
        )
        if any(
            a.period_end > b.observed_at
            for a, b in zip(intervals, intervals[1:], strict=False)
        ):
            raise AnalyticsRelationshipError(
                "Cannot sum overlapping measurement periods"
            )
    _require_numeric_aggregation_context(observations, aggregation)
    if any(
        o.metric_definition.contract_version and o.value_status != "known"
        for o in observations
    ):
        return None
    numeric_values = [
        observation.value_numeric
        for observation in observations
        if observation.value_numeric is not None
    ]
    if not numeric_values:
        return None
    if aggregation == AnalyticsAggregation.sum:
        return sum(numeric_values, Decimal("0"))
    if aggregation == AnalyticsAggregation.average:
        return sum(numeric_values, Decimal("0")) / Decimal(len(numeric_values))
    if aggregation == AnalyticsAggregation.min:
        return min(numeric_values)
    if aggregation == AnalyticsAggregation.max:
        return max(numeric_values)
    raise AnalyticsRelationshipError("Invalid analytics aggregation")


def _series_metadata(
    observations: list[AnalyticsObservation],
) -> tuple[AnalyticsMetricValueType | None, str | None, UUID | None, UUID | None]:
    metric_ids = {observation.metric_definition_id for observation in observations}
    provider_ids = {observation.provider_id for observation in observations}
    value_types = {
        observation.metric_definition.value_type for observation in observations
    }
    units = {observation.unit for observation in observations}
    return (
        next(iter(value_types), None) if len(value_types) == 1 else None,
        next(iter(units), None) if len(units) == 1 else None,
        next(iter(provider_ids), None) if len(provider_ids) == 1 else None,
        next(iter(metric_ids), None) if len(metric_ids) == 1 else None,
    )


def _with_query_window(
    query: AnalyticsObservationQuery | None,
    *,
    observed_start: datetime,
    observed_before: datetime,
) -> AnalyticsObservationQuery:
    base = query or AnalyticsObservationQuery()
    return AnalyticsObservationQuery(
        metric_definition_id=base.metric_definition_id,
        provider_id=base.provider_id,
        target_type=base.target_type,
        target_id=base.target_id,
        artist_profile_id=base.artist_profile_id,
        campaign_id=base.campaign_id,
        campaign_object_type=base.campaign_object_type,
        campaign_object_id=base.campaign_object_id,
        observed_start=observed_start,
        observed_end=None,
        observed_before=observed_before,
    )


@dataclass(frozen=True, kw_only=True)
class _AnalyticsAggregateResult:
    value: Decimal | str | bool | dict[str, Any] | None
    observation_count: int
    aggregation: AnalyticsAggregation


async def _aggregate_query_observations(
    session: AsyncSession,
    workspace_id: UUID,
    query: AnalyticsObservationQuery,
    aggregation: AnalyticsAggregation,
) -> _AnalyticsAggregateResult:
    metric_definition = None
    if query.metric_definition_id is not None:
        metric_definition = await analytics.get_metric_definition(
            session,
            workspace_id,
            query.metric_definition_id,
        )
    await _validate_contract_query(
        session, workspace_id, query, metric_definition, aggregation
    )
    if (
        _is_sql_numeric_aggregation(metric_definition, aggregation)
        and not metric_definition.contract_version
    ):
        if query.metric_definition_id is None:
            raise AnalyticsRelationshipError(
                "Numeric analytics aggregation requires a single metric definition"
            )
        result = await analytics.aggregate_numeric_observations(
            session,
            workspace_id,
            aggregation=aggregation.value,
            metric_definition_id=query.metric_definition_id,
            provider_id=query.provider_id,
            target_type=query.target_type,
            target_id=query.target_id,
            campaign_id=query.campaign_id,
            artist_profile_id=query.artist_profile_id,
            campaign_object_type=query.campaign_object_type,
            campaign_object_id=query.campaign_object_id,
            observed_start=query.observed_start,
            observed_end=query.observed_end,
            observed_before=query.observed_before,
        )
        _validate_sql_numeric_context(
            provider_count=result.provider_count,
            unit_count=result.unit_count,
            aggregation=aggregation,
        )
        return _AnalyticsAggregateResult(
            value=result.value,
            observation_count=result.total,
            aggregation=aggregation,
        )
    page = await _list_observations_for_query(
        session,
        workspace_id,
        query,
        limit=MAX_ANALYTICS_REPORTING_OBSERVATIONS,
        sort_desc=False,
    )
    observations = page.observations
    if page.total > len(observations):
        raise AnalyticsRelationshipError(
            "Reporting range exceeds the supported observation limit"
        )
    _require_numeric_aggregation_context(observations, aggregation)
    return _AnalyticsAggregateResult(
        value=_aggregate_observations(observations, aggregation),
        observation_count=page.total,
        aggregation=aggregation,
    )


def _absolute_change(
    current_value: Decimal | str | bool | dict[str, Any] | None,
    previous_value: Decimal | str | bool | dict[str, Any] | None,
) -> Decimal | None:
    if isinstance(current_value, Decimal) and isinstance(previous_value, Decimal):
        return current_value - previous_value
    return None


def _percentage_change(
    current_value: Decimal | str | bool | dict[str, Any] | None,
    previous_value: Decimal | str | bool | dict[str, Any] | None,
) -> Decimal | None:
    if not isinstance(current_value, Decimal) or not isinstance(
        previous_value,
        Decimal,
    ):
        return None
    if previous_value == 0:
        return None
    return (current_value - previous_value) / previous_value


def _comparison_status(
    current_count: int,
    previous_count: int,
    previous_value: Decimal | str | bool | dict[str, Any] | None,
    percentage_change: Decimal | None,
) -> AnalyticsComparisonStatus:
    if current_count == 0:
        return AnalyticsComparisonStatus.no_current_data
    if previous_count == 0:
        return AnalyticsComparisonStatus.no_previous_period
    if isinstance(previous_value, Decimal) and previous_value == 0:
        return AnalyticsComparisonStatus.zero_previous_value
    if percentage_change is None:
        return AnalyticsComparisonStatus.compared
    return AnalyticsComparisonStatus.compared


def _realtime_actor(actor: AuthorizationActorInput | None) -> User | None:
    if isinstance(actor, User):
        return actor
    user = getattr(actor, "user", None)
    return user if isinstance(user, User) else None


def _analytics_observation_event_payload(
    observation: AnalyticsObservation,
) -> dict[str, str | None]:
    return {
        "workspace_id": str(observation.organization_id),
        "observation_id": str(observation.id),
        "metric_definition_id": str(observation.metric_definition_id),
        "artist_profile_id": (
            str(observation.artist_profile_id)
            if observation.artist_profile_id is not None
            else None
        ),
        "campaign_id": (
            str(observation.campaign_id)
            if observation.campaign_id is not None
            else None
        ),
        "campaign_object_type": observation.campaign_object_type,
        "campaign_object_id": (
            str(observation.campaign_object_id)
            if observation.campaign_object_id is not None
            else None
        ),
        "observed_at": observation.observed_at.isoformat(),
    }


async def _publish_observation_created_event(
    session: AsyncSession,
    *,
    workspace_id: UUID,
    observation: AnalyticsObservation,
    actor: AuthorizationActorInput | None,
) -> None:
    await RealtimePublisher(session).publish(
        organization_id=workspace_id,
        event_type=RealtimeEventType.analytics_observation_created,
        actor=_realtime_actor(actor),
        entity_type="analytics_observation",
        entity_id=observation.id,
        payload=_analytics_observation_event_payload(observation),
    )


async def _publish_observations_ingested_event(
    session: AsyncSession,
    *,
    workspace_id: UUID,
    results: list[AnalyticsBulkObservationResult],
    actor: AuthorizationActorInput | None,
) -> None:
    created_observations = [result.observation for result in results if result.created]
    if not created_observations:
        return
    await RealtimePublisher(session).publish(
        organization_id=workspace_id,
        event_type=RealtimeEventType.analytics_observations_ingested,
        actor=_realtime_actor(actor),
        entity_type="analytics_observation_batch",
        entity_id=workspace_id,
        payload={
            "workspace_id": str(workspace_id),
            "created_count": len(created_observations),
            "existing_count": len(results) - len(created_observations),
            "observation_count": len(results),
            "observations": [
                _analytics_observation_event_payload(observation)
                for observation in created_observations
            ],
        },
    )


async def _require_capability(
    session: AsyncSession,
    *,
    actor: AuthorizationActorInput | None,
    workspace_id: UUID,
    capability: Capability,
    resource: AuthorizationResource | None = None,
) -> None:
    if actor is None:
        raise AnalyticsAuthorizationError("Explicit analytics actor required")
    decision = await authorization_service.decide_capability(
        session,
        actor=actor,
        workspace=workspace_id,
        capability=capability,
        resource=resource
        or AuthorizationResource(
            kind=ResourceKind.analytics,
            id=workspace_id,
            workspace_id=workspace_id,
            department="analytics",
        ),
    )
    if not decision.allowed:
        raise AnalyticsAuthorizationError(decision.reason)


async def _ensure_provider(
    session: AsyncSession,
    workspace_id: UUID,
    provider_ref: AnalyticsProviderRef,
) -> AnalyticsProvider:
    provider_key = _normalize_text(provider_ref.key, "provider.key")
    values = {
        "key": provider_key,
        "display_name": _normalize_optional_text(provider_ref.display_name)
        or provider_key,
        "provider_type": _normalize_text(
            provider_ref.provider_type, "provider.provider_type"
        ),
        "external_account_id": _normalize_optional_text(
            provider_ref.external_account_id
        ),
        "metadata_json": _json_object(provider_ref.metadata, "provider.metadata"),
    }
    provider = await analytics.get_provider_by_key(session, workspace_id, provider_key)
    if provider is None:
        try:
            async with session.begin_nested():
                provider = await analytics.create_provider(
                    session, workspace_id, values
                )
        except IntegrityError:
            provider = await analytics.get_provider_by_key(
                session, workspace_id, provider_key
            )
            if provider is None:
                raise
    if (
        provider.provider_type != values["provider_type"]
        or provider.external_account_id != values["external_account_id"]
    ):
        raise AnalyticsIdempotencyConflictError(
            "Provider identity has incompatible source semantics"
        )
    return provider


def _metric_definition_values(
    payload: AnalyticsMetricDefinitionCreate,
    provider: AnalyticsProvider,
) -> dict[str, object]:
    contract = None
    if type(payload.contract_version) is not int or payload.contract_version < 0:
        raise AnalyticsRelationshipError("Invalid contract version")
    if payload.contract_version:
        try:
            parsed = MetricContract.model_validate(payload.contract)
        except ValueError as exc:
            raise AnalyticsRelationshipError(str(exc)) from exc
        value_type = _coerce_metric_value_type(payload.value_type)
        if payload.default_unit != parsed.canonical_unit:
            raise AnalyticsRelationshipError("default_unit must equal canonical_unit")
        if payload.aggregation not in parsed.aggregations:
            raise AnalyticsRelationshipError("Default aggregation must be declared")
        if value_type == AnalyticsMetricValueType.integer and parsed.precision != 0:
            raise AnalyticsRelationshipError("Integer precision must be zero")
        if value_type not in NUMERIC_ANALYTICS_VALUE_TYPES and (
            parsed.precision != 0 or set(parsed.aggregations) - {"latest", "count"}
        ):
            raise AnalyticsRelationshipError(
                "Nonnumeric metrics support latest/count and precision zero"
            )
        contract = parsed.canonical()
    elif payload.contract is not None:
        raise AnalyticsRelationshipError("Legacy definitions cannot declare a contract")
    return {
        "contract_version": payload.contract_version,
        "contract": contract,
        "provider_id": provider.id,
        "key": _normalize_text(payload.key, "key"),
        "display_name": _normalize_text(payload.display_name, "display_name"),
        "description": _normalize_optional_text(payload.description),
        "value_type": _coerce_metric_value_type(payload.value_type),
        "default_unit": _normalize_optional_text(payload.default_unit),
        "aggregation": _normalize_optional_text(payload.aggregation),
        "metadata_json": _json_object(payload.metadata, "metadata"),
    }


def _target_values(payload: AnalyticsObservationCreate) -> dict[str, object | None]:
    target_type = _normalize_text(payload.target_type, "target_type")
    if target_type not in ANALYTICS_TARGET_TYPES:
        raise AnalyticsRelationshipError("Invalid analytics target type")
    target_id = payload.target_id
    artist_profile_id = payload.artist_profile_id
    campaign_id = payload.campaign_id
    campaign_object_type = _normalize_optional_text(payload.campaign_object_type)
    campaign_object_id = payload.campaign_object_id

    if target_type != "campaign_object" and (
        campaign_object_type is not None or campaign_object_id is not None
    ):
        raise AnalyticsRelationshipError(
            "Child references require a campaign_object target"
        )
    redundant = {
        "artist_profile": artist_profile_id,
        "campaign": campaign_id,
        "campaign_object": campaign_object_id,
    }.get(target_type)
    if target_id is not None and redundant is not None and target_id != redundant:
        raise AnalyticsRelationshipError("Contradictory target IDs")
    if target_type == "workspace":
        target_id = target_id
    elif target_type == "artist_profile":
        if artist_profile_id is None:
            artist_profile_id = target_id
        if artist_profile_id is None:
            raise AnalyticsRelationshipError("artist_profile_id is required")
        target_id = artist_profile_id
    elif target_type == "campaign":
        if campaign_id is None:
            campaign_id = target_id
        if campaign_id is None:
            raise AnalyticsRelationshipError("campaign_id is required")
        target_id = campaign_id
    elif target_type == "campaign_object":
        if campaign_id is None:
            raise AnalyticsRelationshipError("campaign_id is required")
        if campaign_object_type is None or campaign_object_id is None:
            raise AnalyticsRelationshipError(
                "campaign_object_type and campaign_object_id are required"
            )
        if campaign_object_type not in SUPPORTED_CAMPAIGN_OBJECT_TYPES:
            raise AnalyticsRelationshipError("Unsupported campaign object type")
        target_id = campaign_object_id

    return {
        "target_type": target_type,
        "target_id": target_id,
        "artist_profile_id": artist_profile_id,
        "campaign_id": campaign_id,
        "campaign_object_type": campaign_object_type,
        "campaign_object_id": campaign_object_id,
    }


def _value_values(
    payload: AnalyticsObservationCreate,
    value_type: AnalyticsMetricValueType,
) -> dict[str, object | None]:
    values: dict[str, object | None] = {
        "value_numeric": None,
        "value_text": None,
        "value_boolean": None,
        "value_json": None,
    }
    if value_type in {
        AnalyticsMetricValueType.decimal,
        AnalyticsMetricValueType.integer,
    }:
        if payload.value_numeric is None:
            raise AnalyticsRelationshipError("value_numeric is required")
        try:
            numeric = Decimal(str(payload.value_numeric))
        except (InvalidOperation, ValueError) as exc:
            raise AnalyticsRelationshipError("value_numeric must be numeric") from exc
        if not numeric.is_finite():
            raise AnalyticsRelationshipError("value_numeric must be finite")
        # The persisted column is Numeric(24, 6). Validate before fingerprinting
        # or writing so invalid numbers produce a domain error, not a 500.
        if numeric.copy_abs() >= Decimal("1e18"):
            raise AnalyticsRelationshipError(
                "value_numeric must have fewer than 19 integer digits"
            )
        if (
            value_type == AnalyticsMetricValueType.integer
            and numeric != numeric.to_integral_value()
        ):
            raise AnalyticsRelationshipError("value_numeric must be an integer")
        if numeric != numeric.quantize(Decimal("0.000001")):
            raise AnalyticsRelationshipError(
                "value_numeric must have at most 6 decimal places"
            )
        values["value_numeric"] = numeric
        return values
    if value_type == AnalyticsMetricValueType.string:
        values["value_text"] = _normalize_text(payload.value_text, "value_text")
        return values
    if value_type == AnalyticsMetricValueType.boolean:
        if type(payload.value_boolean) is not bool:
            raise AnalyticsRelationshipError("value_boolean is required")
        values["value_boolean"] = payload.value_boolean
        return values
    if payload.value_json is None:
        raise AnalyticsRelationshipError("value_json is required")
    values["value_json"] = _json_object(payload.value_json, "value_json")
    return values


def _fingerprint_json_default(value: object) -> str:
    if isinstance(value, datetime):
        return value.isoformat()
    if isinstance(value, Decimal):
        return format(value.quantize(Decimal("0.000001")), "f")
    if isinstance(value, UUID):
        return str(value)
    raise TypeError(f"Unsupported analytics fingerprint value: {type(value)!r}")


def _idempotency_fingerprint(values: dict[str, object | None]) -> str:
    encoded = json.dumps(
        values,
        default=_fingerprint_json_default,
        separators=(",", ":"),
        sort_keys=True,
    )
    return hashlib.sha256(encoded.encode("utf-8")).hexdigest()


def _ensure_idempotency_match(existing, fingerprint, reconstructible=None):
    previous = existing.idempotency_fingerprint
    if previous is None and reconstructible is not None:
        stored = {
            "metric_definition_id": existing.metric_definition_id,
            "target": {
                key: getattr(existing, key) for key in reconstructible["target"]
            },
            "values": {
                key: getattr(existing, key) for key in reconstructible["values"]
            },
            "unit": existing.unit,
            "observed_at": existing.observed_at,
            "source_record_id": existing.source_record_id,
            "dimensions": existing.dimensions,
            "metadata": existing.metadata_json,
        }
        try:
            if canonical_hash(stored) == canonical_hash(reconstructible):
                return
        except (ValueError, TypeError):
            pass
    elif previous is not None and previous == fingerprint:
        return
    raise AnalyticsIdempotencyConflictError(
        "idempotency_key was already used with a different observation payload"
        if previous is not None
        else "Legacy replay equivalence cannot be established"
    )


async def _validate_target_scope(
    session: AsyncSession,
    workspace_id: UUID,
    target_values: dict[str, object | None],
) -> None:
    artist_profile_id = target_values["artist_profile_id"]
    campaign_id = target_values["campaign_id"]
    campaign_object_id = target_values["campaign_object_id"]
    if isinstance(
        artist_profile_id, UUID
    ) and not await analytics.artist_profile_in_workspace(
        session,
        workspace_id,
        artist_profile_id,
    ):
        raise AnalyticsNotFoundError("Artist profile not found")
    if isinstance(campaign_id, UUID) and not await analytics.campaign_in_workspace(
        session,
        workspace_id,
        campaign_id,
    ):
        raise AnalyticsNotFoundError("Campaign not found")
    if target_values["target_type"] != "campaign_object":
        return
    if not isinstance(campaign_id, UUID) or not isinstance(campaign_object_id, UUID):
        raise AnalyticsRelationshipError("campaign object target is incomplete")
    child_type = target_values["campaign_object_type"]
    child_checkers = {
        "goal": analytics.campaign_goal_in_workspace,
        "marketing_content_item": analytics.marketing_content_item_in_workspace,
        "milestone": analytics.campaign_milestone_in_workspace,
    }
    child_checker = child_checkers.get(str(child_type))
    if child_checker is None:
        raise AnalyticsRelationshipError("Unsupported campaign object type")
    if not await child_checker(session, workspace_id, campaign_id, campaign_object_id):
        raise AnalyticsNotFoundError("Campaign object not found")


async def create_metric_definition(
    session: AsyncSession,
    workspace_id: UUID,
    payload: AnalyticsMetricDefinitionCreate,
    *,
    actor: AuthorizationActorInput | None = None,
) -> AnalyticsMetricDefinition:
    await _require_capability(
        session,
        actor=actor,
        workspace_id=workspace_id,
        capability=Capability.analytics_create,
    )
    provider = await _ensure_provider(session, workspace_id, payload.provider)
    values = _metric_definition_values(payload, provider)

    async def lookup():
        return await analytics.get_metric_definition_by_key(
            session,
            workspace_id,
            provider.id,
            str(values["key"]),
            contract_version=payload.contract_version,
        )

    metric_definition = await lookup()
    if metric_definition is None:
        try:
            async with session.begin_nested():
                metric_definition = await analytics.create_metric_definition(
                    session, workspace_id, values
                )
        except IntegrityError:
            metric_definition = await lookup()
            if metric_definition is None:
                raise
    for field in (
        "value_type",
        "default_unit",
        "aggregation",
        "contract_version",
        "contract",
    ):
        if getattr(metric_definition, field) != values[field]:
            raise AnalyticsIdempotencyConflictError(
                "Metric catalog identity has incompatible semantics; "
                "register a new version"
            )
    metric_definition.provider = provider
    await session.commit()
    return metric_definition


async def list_metric_definitions(
    session: AsyncSession,
    workspace_id: UUID,
    *,
    actor: AuthorizationActorInput | None = None,
) -> list[AnalyticsMetricDefinition]:
    await _require_capability(
        session,
        actor=actor,
        workspace_id=workspace_id,
        capability=Capability.analytics_view,
    )
    return await analytics.list_metric_definitions(session, workspace_id)


async def list_providers(
    session: AsyncSession,
    workspace_id: UUID,
    *,
    actor: AuthorizationActorInput | None = None,
) -> list[AnalyticsProvider]:
    await _require_capability(
        session,
        actor=actor,
        workspace_id=workspace_id,
        capability=Capability.analytics_view,
    )
    return await analytics.list_providers(session, workspace_id)


def _bulk_error_code(exc: AnalyticsServiceError) -> str:
    if isinstance(exc, AnalyticsNotFoundError):
        return "not_found"
    if isinstance(exc, AnalyticsIdempotencyConflictError):
        return "idempotency_conflict"
    if isinstance(exc, AnalyticsRelationshipError):
        return "invalid_observation"
    return "analytics_error"


def _require_storable_provider(
    metric_definition, *, ingestion_scope=None, source_binding=None
):
    if metric_definition.provider.key.lower() == "youtube":
        if ingestion_scope == (metric_definition.id, source_binding):
            return
        raise AnalyticsRelationshipError(
            "YouTube research is display-only; analytics retention requires "
            "a separately approved policy and lifecycle"
        )


async def _prepare_observation(session, workspace_id, payload):
    metric = await analytics.get_metric_definition(
        session, workspace_id, payload.metric_definition_id
    )
    if metric is None:
        raise AnalyticsNotFoundError("Metric definition not found")
    _require_storable_provider(
        metric,
        ingestion_scope=session.info.get("youtube_ingestion_scope"),
        source_binding=payload.source_binding,
    )
    target = _target_values(payload)
    if target["target_type"] == "workspace":
        if target["target_id"] is not None and target["target_id"] != workspace_id:
            raise AnalyticsRelationshipError("Contradictory workspace target")
        target["target_id"] = workspace_id
    await _validate_target_scope(session, workspace_id, target)
    dimensions = _json_object(payload.dimensions, "dimensions")
    metadata = _json_object(payload.metadata, "metadata")
    unit = _normalize_optional_text(payload.unit) or metric.default_unit
    observed_at = payload.observed_at
    period_end = payload.period_end
    source_binding = _normalize_optional_text(payload.source_binding)
    value_fields = ("value_numeric", "value_text", "value_boolean", "value_json")
    if payload.value_status not in {"known", "unknown", "unavailable"}:
        raise AnalyticsRelationshipError("Invalid value status")
    if payload.value_status != "known":
        if not metric.contract_version or any(
            getattr(payload, key) is not None for key in value_fields
        ):
            raise AnalyticsRelationshipError(
                "Unknown values require a contract and all value columns null"
            )
        values = dict.fromkeys(value_fields)
    else:
        values = _value_values(payload, metric.value_type)
        if any(
            getattr(payload, key) is not None and values[key] is None
            for key in value_fields
        ):
            raise AnalyticsRelationshipError("Irrelevant typed value column")
    if metric.contract_version:
        contract = MetricContract.model_validate(metric.contract)
        try:
            observed_at = utc(observed_at)
            period_end = utc(period_end) if period_end is not None else None
            contract.validate_dimensions(dimensions)
        except ValueError as exc:
            raise AnalyticsRelationshipError(str(exc)) from exc
        if (
            unit != contract.canonical_unit
            or target["target_type"] not in contract.allowed_target_types
        ):
            raise AnalyticsRelationshipError(
                "Unit or target is outside the metric contract"
            )
        if not source_binding or len(source_binding) > 255:
            raise AnalyticsRelationshipError(
                "Contract observations require a stable source_binding"
            )
        if contract.measurement_kind == "interval":
            if period_end is None or period_end <= observed_at:
                raise AnalyticsRelationshipError(
                    "Intervals require a nonempty half-open measurement period"
                )
        elif period_end is not None:
            raise AnalyticsRelationshipError(
                "Only interval measurements accept period_end"
            )
        if contract.measurement_kind == "event" and not _normalize_optional_text(
            payload.source_record_id
        ):
            raise AnalyticsRelationshipError(
                "Event measurements require a stable source_record_id"
            )
        numeric = values["value_numeric"]
        if numeric is not None and numeric != numeric.quantize(
            Decimal(1).scaleb(-contract.precision)
        ):
            raise AnalyticsRelationshipError("Value exceeds contract precision")
    elif period_end is not None or source_binding is not None:
        raise AnalyticsRelationshipError(
            "Legacy metrics do not support period/source binding semantics"
        )
    reconstructible = {
        "metric_definition_id": metric.id,
        "target": target,
        "values": values,
        "unit": unit,
        "observed_at": observed_at,
        "source_record_id": _normalize_optional_text(payload.source_record_id),
        "dimensions": dimensions,
        "metadata": metadata,
    }
    sample_key = content_hash = None
    if metric.contract_version:
        identity = {
            "workspace": workspace_id,
            "provider": metric.provider_id,
            "source_binding": source_binding,
            "metric_contract": metric.id,
            "contract_version": metric.contract_version,
            "target": target,
            "observed_at": observed_at,
            "period_end": period_end,
            "dimensions": dimensions,
            "event_id": (
                reconstructible["source_record_id"]
                if contract.measurement_kind == "event"
                else None
            ),
        }
        sample_key = canonical_hash(identity)
        content_hash = canonical_hash(
            {
                "identity": identity,
                "values": values,
                "unit": unit,
                "value_status": payload.value_status,
            }
        )
    key = _normalize_optional_text(payload.idempotency_key)
    fingerprint = content_hash or _idempotency_fingerprint(reconstructible)
    return (
        metric,
        {
            "metric_definition_id": metric.id,
            "provider_id": metric.provider_id,
            **target,
            **values,
            "unit": unit,
            "observed_at": observed_at,
            "source_record_id": reconstructible["source_record_id"],
            "dimensions": dimensions,
            "metadata_json": metadata,
            "idempotency_key": key,
            "idempotency_fingerprint": fingerprint if key else None,
            "sample_key": sample_key,
            "content_hash": content_hash,
            "canonicalization_version": 1 if sample_key else None,
            "period_end": period_end,
            "source_binding": source_binding,
            "value_status": payload.value_status,
        },
        reconstructible,
    )


async def _find_sample(session, workspace_id, sample_key, *, lock=False):
    statement = (
        select(AnalyticsObservation)
        .where(
            AnalyticsObservation.organization_id == workspace_id,
            AnalyticsObservation.sample_key == sample_key,
            AnalyticsObservation.is_current.is_(True),
        )
        .options(*analytics._observation_load_options())
    )
    if lock:
        statement = statement.with_for_update()
    return await session.scalar(statement.execution_options(populate_existing=True))


async def _create_observation_result_uncommitted(session, workspace_id, payload):
    metric, values, reconstructible = await _prepare_observation(
        session, workspace_id, payload
    )

    async def existing_result():
        existing = None
        if values["idempotency_key"]:
            existing = await analytics.get_observation_by_idempotency_key(
                session, workspace_id, metric.provider_id, values["idempotency_key"]
            )
        if existing is not None:
            _ensure_idempotency_match(
                existing, values["idempotency_fingerprint"], reconstructible
            )
        elif values["sample_key"]:
            existing = await _find_sample(session, workspace_id, values["sample_key"])
            if existing is not None:
                if existing.content_hash != values["content_hash"]:
                    raise AnalyticsIdempotencyConflictError(
                        "Logical sample changed; use an explicit correction"
                    )
                if (
                    values["idempotency_key"]
                    and values["idempotency_key"] != existing.idempotency_key
                ):
                    raise AnalyticsIdempotencyConflictError(
                        "Sample already has a different delivery key; reuse it "
                        "or omit the key"
                    )
        return existing

    existing = await existing_result()
    if existing is not None:
        return AnalyticsObservationCreateResult(observation=existing, created=False)
    try:
        async with session.begin_nested():
            observation = await analytics.create_observation(
                session, workspace_id, values
            )
    except IntegrityError:
        existing = await existing_result()
        if existing is None:
            raise
        return AnalyticsObservationCreateResult(observation=existing, created=False)
    observation.metric_definition = metric
    observation.provider = metric.provider
    return AnalyticsObservationCreateResult(observation=observation, created=True)


async def ingest_observations_uncommitted(
    session,
    workspace_id,
    payloads,
    *,
    actor,
    single_event=False,
):
    """Authorize and flush observations/outbox atomically; caller owns commit.

    A savepoint rolls back this entire operation on validation, contention, or
    outbox failure while preserving earlier work in the caller transaction.
    No worker principal or implicit system authorization is supported.
    """
    await _require_capability(
        session,
        actor=actor,
        workspace_id=workspace_id,
        capability=Capability.analytics_create,
    )
    if not payloads or len(payloads) > 500:
        raise AnalyticsBulkIngestionError(
            [
                AnalyticsBulkObservationError(
                    index=0,
                    code="invalid_batch",
                    detail="Expected 1 to 500 observations",
                )
            ]
        )
    results = []
    errors = []
    keys = set()
    async with session.begin_nested():
        for index, payload in enumerate(payloads):
            try:
                metric = await analytics.get_metric_definition(
                    session, workspace_id, payload.metric_definition_id
                )
                if metric is None:
                    raise AnalyticsNotFoundError("Metric definition not found")
                key = _normalize_optional_text(payload.idempotency_key)
                if key:
                    scoped_key = (metric.provider_id, key)
                    if scoped_key in keys:
                        raise AnalyticsRelationshipError(
                            "Duplicate idempotency_key in request"
                        )
                    keys.add(scoped_key)
                result = await _create_observation_result_uncommitted(
                    session, workspace_id, payload
                )
                results.append(
                    AnalyticsBulkObservationResult(
                        index=index,
                        observation=result.observation,
                        created=result.created,
                    )
                )
            except AnalyticsServiceError as exc:
                if single_event:
                    raise
                errors.append(
                    AnalyticsBulkObservationError(
                        index=index, code=_bulk_error_code(exc), detail=str(exc)
                    )
                )
        if errors:
            raise AnalyticsBulkIngestionError(errors)
        if single_event:
            for result in results:
                if result.created:
                    await _publish_observation_created_event(
                        session,
                        workspace_id=workspace_id,
                        observation=result.observation,
                        actor=actor,
                    )
        else:
            await _publish_observations_ingested_event(
                session, workspace_id=workspace_id, results=results, actor=actor
            )
        await session.flush()
    created = sum(result.created for result in results)
    return AnalyticsBulkObservationIngestResult(
        results=tuple(results),
        created_count=created,
        existing_count=len(results) - created,
    )


async def create_observation_result(session, workspace_id, payload, *, actor=None):
    result = await ingest_observations_uncommitted(
        session, workspace_id, [payload], actor=actor, single_event=True
    )
    await session.commit()
    item = result.results[0]
    return AnalyticsObservationCreateResult(
        observation=item.observation, created=item.created
    )


async def ingest_observations_bulk(session, workspace_id, payloads, *, actor=None):
    result = await ingest_observations_uncommitted(
        session, workspace_id, payloads, actor=actor
    )
    await session.commit()
    return result


async def observation_history(session, workspace_id, observation_id, *, actor):
    await _require_capability(
        session,
        actor=actor,
        workspace_id=workspace_id,
        capability=Capability.analytics_view,
    )
    previous = await session.scalar(
        select(AnalyticsObservation).where(
            AnalyticsObservation.organization_id == workspace_id,
            AnalyticsObservation.id == observation_id,
            analytics.visible_observation(),
        )
    )
    if previous is None:
        raise AnalyticsNotFoundError("Observation not found")
    statement = (
        select(AnalyticsObservation)
        .where(
            AnalyticsObservation.organization_id == workspace_id,
            analytics.visible_observation(),
        )
        .options(*analytics._observation_load_options())
    )
    statement = statement.where(
        AnalyticsObservation.sample_key == previous.sample_key
        if previous.sample_key
        else AnalyticsObservation.id == previous.id
    ).order_by(AnalyticsObservation.revision)
    return list((await session.scalars(statement)).all())


async def correct_observation_uncommitted(
    session,
    workspace_id,
    observation_id,
    *,
    expected_revision,
    reason,
    idempotency_key,
    replacement,
    actor,
):
    """Append an attributable revision, with compare-and-swap and delivery replay."""
    await _require_capability(
        session,
        actor=actor,
        workspace_id=workspace_id,
        capability=Capability.analytics_create,
    )
    if type(expected_revision) is not int or expected_revision < 1:
        raise AnalyticsRelationshipError("Expected revision must be a positive integer")
    reason = _normalize_text(reason, "correction reason")
    key = _normalize_text(idempotency_key, "correction idempotency_key")
    if len(reason) > 1000 or len(key) > 255:
        raise AnalyticsRelationshipError("Correction reason or key is too long")
    # Authorization has resolved this existing principal; never invent an actor.
    actor_id = getattr(actor, "id", None)
    if isinstance(actor, UUID):
        actor_id = actor
    if _realtime_actor(actor) is not None:
        actor_id = _realtime_actor(actor).id
    if not isinstance(actor_id, UUID):
        raise AnalyticsAuthorizationError("Correction requires an attributable user")
    async with session.begin_nested():
        previous = await session.scalar(
            select(AnalyticsObservation)
            .where(
                AnalyticsObservation.organization_id == workspace_id,
                AnalyticsObservation.id == observation_id,
            )
            .with_for_update()
            .execution_options(populate_existing=True)
        )
        if previous is None:
            raise AnalyticsNotFoundError("Observation not found")
        if not previous.sample_key:
            raise AnalyticsRelationshipError(
                "Legacy observations cannot be revised without a reviewed contract"
            )
        metric, values, _ = await _prepare_observation(
            session, workspace_id, replacement
        )
        if values["sample_key"] != previous.sample_key:
            raise AnalyticsRelationshipError(
                "Correction must preserve logical sample identity"
            )
        existing = await analytics.get_observation_by_idempotency_key(
            session, workspace_id, previous.provider_id, key
        )
        if existing is not None:
            if (
                existing.supersedes_id == previous.id
                and existing.revision == expected_revision + 1
                and existing.content_hash == values["content_hash"]
                and existing.correction_reason == reason
                and existing.corrected_by_id == actor_id
            ):
                return AnalyticsObservationCreateResult(
                    observation=existing, created=False
                )
            raise AnalyticsIdempotencyConflictError("Correction delivery key conflicts")
        if not previous.is_current or previous.revision != expected_revision:
            raise AnalyticsIdempotencyConflictError("Stale correction revision")
        previous.is_current = False
        await session.flush()
        values.update(
            idempotency_key=key,
            idempotency_fingerprint=values["content_hash"],
            revision=expected_revision + 1,
            supersedes_id=previous.id,
            correction_reason=reason,
            corrected_by_id=actor_id,
        )
        try:
            # Savepoint contains the old-current update and the new revision.
            observation = await analytics.create_observation(
                session, workspace_id, values
            )
        except IntegrityError as exc:
            raise AnalyticsIdempotencyConflictError(
                "Competing correction delivery"
            ) from exc
        observation.metric_definition = metric
        observation.provider = metric.provider
        await _publish_observation_created_event(
            session, workspace_id=workspace_id, observation=observation, actor=actor
        )
        await session.flush()
        return AnalyticsObservationCreateResult(observation=observation, created=True)


async def create_observation(
    session: AsyncSession,
    workspace_id: UUID,
    payload: AnalyticsObservationCreate,
    *,
    actor: AuthorizationActorInput | None = None,
) -> AnalyticsObservation:
    result = await create_observation_result(
        session,
        workspace_id,
        payload,
        actor=actor,
    )
    return result.observation


async def _validate_observation_query_scope(
    session: AsyncSession,
    workspace_id: UUID,
    query: AnalyticsObservationQuery,
) -> AnalyticsMetricDefinition | None:
    metric_definition = None
    if (
        query.target_type is not None
        and query.target_type not in ANALYTICS_TARGET_TYPES
    ):
        raise AnalyticsRelationshipError("Invalid analytics target type")
    if query.metric_definition_id is not None:
        metric_definition = await analytics.get_metric_definition(
            session,
            workspace_id,
            query.metric_definition_id,
        )
        if metric_definition is None:
            raise AnalyticsNotFoundError("Metric definition not found")
    if query.provider_id is not None:
        provider = await analytics.get_provider(
            session, workspace_id, query.provider_id
        )
        if provider is None:
            raise AnalyticsNotFoundError("Provider not found")
    if (
        query.artist_profile_id is not None
        and not await analytics.artist_profile_in_workspace(
            session,
            workspace_id,
            query.artist_profile_id,
        )
    ):
        raise AnalyticsNotFoundError("Artist profile not found")
    if query.campaign_id is not None and not await analytics.campaign_in_workspace(
        session,
        workspace_id,
        query.campaign_id,
    ):
        raise AnalyticsNotFoundError("Campaign not found")
    if query.campaign_object_type is not None:
        if query.campaign_object_type not in SUPPORTED_CAMPAIGN_OBJECT_TYPES:
            raise AnalyticsRelationshipError("Unsupported campaign object type")
        if query.campaign_id is None or query.campaign_object_id is None:
            raise AnalyticsRelationshipError(
                "campaign_id and campaign_object_id are required "
                "for campaign object filters"
            )
        await _validate_target_scope(
            session,
            workspace_id,
            {
                "target_type": "campaign_object",
                "artist_profile_id": query.artist_profile_id,
                "campaign_id": query.campaign_id,
                "campaign_object_type": query.campaign_object_type,
                "campaign_object_id": query.campaign_object_id,
            },
        )
    elif query.campaign_object_id is not None:
        raise AnalyticsRelationshipError(
            "campaign_object_type is required for campaign object filters"
        )
    return metric_definition


def _query_from_filters(
    *,
    metric_definition_id: UUID | None = None,
    provider_id: UUID | None = None,
    target_type: str | None = None,
    target_id: UUID | None = None,
    campaign_id: UUID | None = None,
    artist_profile_id: UUID | None = None,
    campaign_object_type: str | None = None,
    campaign_object_id: UUID | None = None,
    observed_start: datetime | None = None,
    observed_end: datetime | None = None,
    observed_before: datetime | None = None,
) -> AnalyticsObservationQuery:
    return AnalyticsObservationQuery(
        metric_definition_id=metric_definition_id,
        provider_id=provider_id,
        target_type=_normalize_optional_text(target_type),
        target_id=target_id,
        campaign_id=campaign_id,
        artist_profile_id=artist_profile_id,
        campaign_object_type=_normalize_optional_text(campaign_object_type),
        campaign_object_id=campaign_object_id,
        observed_start=observed_start,
        observed_end=observed_end,
        observed_before=observed_before,
    )


async def _list_observations_for_query(
    session: AsyncSession,
    workspace_id: UUID,
    query: AnalyticsObservationQuery,
    *,
    limit: int,
    offset: int = 0,
    sort_desc: bool = True,
) -> analytics.AnalyticsObservationListPage:
    return await analytics.list_observations(
        session,
        workspace_id,
        metric_definition_id=query.metric_definition_id,
        provider_id=query.provider_id,
        target_type=query.target_type,
        target_id=query.target_id,
        campaign_id=query.campaign_id,
        artist_profile_id=query.artist_profile_id,
        campaign_object_type=query.campaign_object_type,
        campaign_object_id=query.campaign_object_id,
        observed_start=query.observed_start,
        observed_end=query.observed_end,
        observed_before=query.observed_before,
        limit=limit,
        offset=offset,
        sort_desc=sort_desc,
    )


async def list_observations(
    session: AsyncSession,
    workspace_id: UUID,
    *,
    actor: AuthorizationActorInput | None = None,
    metric_definition_id: UUID | None = None,
    provider_id: UUID | None = None,
    target_type: str | None = None,
    target_id: UUID | None = None,
    campaign_id: UUID | None = None,
    artist_profile_id: UUID | None = None,
    campaign_object_type: str | None = None,
    campaign_object_id: UUID | None = None,
    observed_start: datetime | None = None,
    observed_end: datetime | None = None,
    observed_before: datetime | None = None,
    limit: int = 100,
    offset: int = 0,
) -> analytics.AnalyticsObservationListPage:
    _validate_list_pagination(limit=limit, offset=offset)
    await _require_capability(
        session,
        actor=actor,
        workspace_id=workspace_id,
        capability=Capability.analytics_view,
    )
    query = _query_from_filters(
        metric_definition_id=metric_definition_id,
        provider_id=provider_id,
        target_type=target_type,
        target_id=target_id,
        campaign_id=campaign_id,
        artist_profile_id=artist_profile_id,
        campaign_object_type=campaign_object_type,
        campaign_object_id=campaign_object_id,
        observed_start=observed_start,
        observed_end=observed_end,
        observed_before=observed_before,
    )
    await _validate_observation_query_scope(session, workspace_id, query)
    return await _list_observations_for_query(
        session,
        workspace_id,
        query,
        limit=limit,
        offset=offset,
    )


async def list_observations_by_workspace(
    session: AsyncSession,
    workspace_id: UUID,
    *,
    actor: AuthorizationActorInput | None = None,
    limit: int = 100,
    offset: int = 0,
) -> analytics.AnalyticsObservationListPage:
    return await list_observations(
        session,
        workspace_id,
        actor=actor,
        target_type="workspace",
        target_id=workspace_id,
        limit=limit,
        offset=offset,
    )


async def list_observations_by_artist_profile(
    session: AsyncSession,
    workspace_id: UUID,
    artist_profile_id: UUID,
    *,
    actor: AuthorizationActorInput | None = None,
    limit: int = 100,
    offset: int = 0,
) -> analytics.AnalyticsObservationListPage:
    return await list_observations(
        session,
        workspace_id,
        actor=actor,
        artist_profile_id=artist_profile_id,
        limit=limit,
        offset=offset,
    )


async def list_observations_by_campaign(
    session: AsyncSession,
    workspace_id: UUID,
    campaign_id: UUID,
    *,
    actor: AuthorizationActorInput | None = None,
    include_child_objects: bool = True,
    limit: int = 100,
    offset: int = 0,
) -> analytics.AnalyticsObservationListPage:
    return await list_observations(
        session,
        workspace_id,
        actor=actor,
        target_type=None if include_child_objects else "campaign",
        target_id=None if include_child_objects else campaign_id,
        campaign_id=campaign_id,
        limit=limit,
        offset=offset,
    )


async def list_observations_by_campaign_child_object(
    session: AsyncSession,
    workspace_id: UUID,
    campaign_id: UUID,
    campaign_object_type: str,
    campaign_object_id: UUID,
    *,
    actor: AuthorizationActorInput | None = None,
    limit: int = 100,
    offset: int = 0,
) -> analytics.AnalyticsObservationListPage:
    return await list_observations(
        session,
        workspace_id,
        actor=actor,
        target_type="campaign_object",
        target_id=campaign_object_id,
        campaign_id=campaign_id,
        campaign_object_type=campaign_object_type,
        campaign_object_id=campaign_object_id,
        limit=limit,
        offset=offset,
    )


async def list_observations_by_metric_definition(
    session: AsyncSession,
    workspace_id: UUID,
    metric_definition_id: UUID,
    *,
    actor: AuthorizationActorInput | None = None,
    limit: int = 100,
    offset: int = 0,
) -> analytics.AnalyticsObservationListPage:
    return await list_observations(
        session,
        workspace_id,
        actor=actor,
        metric_definition_id=metric_definition_id,
        limit=limit,
        offset=offset,
    )


async def list_observations_by_provider(
    session: AsyncSession,
    workspace_id: UUID,
    provider_id: UUID,
    *,
    actor: AuthorizationActorInput | None = None,
    limit: int = 100,
    offset: int = 0,
) -> analytics.AnalyticsObservationListPage:
    return await list_observations(
        session,
        workspace_id,
        actor=actor,
        provider_id=provider_id,
        limit=limit,
        offset=offset,
    )


async def list_observations_by_date_range(
    session: AsyncSession,
    workspace_id: UUID,
    observed_start: datetime,
    observed_end: datetime,
    *,
    actor: AuthorizationActorInput | None = None,
    limit: int = 100,
    offset: int = 0,
) -> analytics.AnalyticsObservationListPage:
    if observed_end < observed_start:
        raise AnalyticsRelationshipError("observed_end must be after observed_start")
    return await list_observations(
        session,
        workspace_id,
        actor=actor,
        observed_start=observed_start,
        observed_end=observed_end,
        limit=limit,
        offset=offset,
    )


async def get_latest_observation(
    session: AsyncSession,
    workspace_id: UUID,
    *,
    actor: AuthorizationActorInput | None = None,
    query: AnalyticsObservationQuery | None = None,
) -> AnalyticsObservation | None:
    await _require_capability(
        session,
        actor=actor,
        workspace_id=workspace_id,
        capability=Capability.analytics_view,
    )
    normalized_query = query or AnalyticsObservationQuery()
    await _validate_observation_query_scope(session, workspace_id, normalized_query)
    return await analytics.get_latest_observation(
        session,
        workspace_id,
        metric_definition_id=normalized_query.metric_definition_id,
        provider_id=normalized_query.provider_id,
        target_type=normalized_query.target_type,
        target_id=normalized_query.target_id,
        campaign_id=normalized_query.campaign_id,
        artist_profile_id=normalized_query.artist_profile_id,
        campaign_object_type=normalized_query.campaign_object_type,
        campaign_object_id=normalized_query.campaign_object_id,
        observed_start=normalized_query.observed_start,
        observed_end=normalized_query.observed_end,
        observed_before=normalized_query.observed_before,
    )


async def get_historical_series(
    session: AsyncSession,
    workspace_id: UUID,
    *,
    actor: AuthorizationActorInput | None = None,
    query: AnalyticsObservationQuery | None = None,
    aggregation: AnalyticsAggregation | str | None = None,
) -> AnalyticsHistoricalSeries:
    await _require_capability(
        session,
        actor=actor,
        workspace_id=workspace_id,
        capability=Capability.analytics_view,
    )
    normalized_query = query or AnalyticsObservationQuery()
    metric_definition = await _validate_observation_query_scope(
        session,
        workspace_id,
        normalized_query,
    )
    normalized_aggregation = _normalize_aggregation(
        aggregation,
        fallback=metric_definition.aggregation if metric_definition else None,
    )
    await _validate_contract_query(
        session,
        workspace_id,
        normalized_query,
        metric_definition,
        normalized_aggregation,
    )
    if (
        _is_sql_numeric_aggregation(metric_definition, normalized_aggregation)
        and not metric_definition.contract_version
    ):
        if normalized_query.metric_definition_id is None:
            raise AnalyticsRelationshipError(
                "Numeric analytics aggregation requires a single metric definition"
            )
        assert metric_definition is not None
        page = await analytics.aggregate_numeric_series(
            session,
            workspace_id,
            aggregation=normalized_aggregation.value,
            metric_definition_id=normalized_query.metric_definition_id,
            provider_id=normalized_query.provider_id,
            target_type=normalized_query.target_type,
            target_id=normalized_query.target_id,
            campaign_id=normalized_query.campaign_id,
            artist_profile_id=normalized_query.artist_profile_id,
            campaign_object_type=normalized_query.campaign_object_type,
            campaign_object_id=normalized_query.campaign_object_id,
            observed_start=normalized_query.observed_start,
            observed_end=normalized_query.observed_end,
            observed_before=normalized_query.observed_before,
        )
        _validate_sql_numeric_context(
            provider_count=page.provider_count,
            unit_count=page.unit_count,
            aggregation=normalized_aggregation,
        )
        return AnalyticsHistoricalSeries(
            aggregation=normalized_aggregation,
            points=tuple(
                AnalyticsSeriesPoint(
                    bucket_date=point.bucket_date,
                    value=point.value,
                    observation_count=point.observation_count,
                )
                for point in page.points
            ),
            value_type=metric_definition.value_type if page.total else None,
            unit=page.unit,
            provider_id=page.provider_id,
            metric_definition_id=normalized_query.metric_definition_id,
            observation_count=page.total,
        )
    page = await _list_observations_for_query(
        session,
        workspace_id,
        normalized_query,
        limit=MAX_ANALYTICS_REPORTING_OBSERVATIONS,
        sort_desc=False,
    )
    observations = page.observations
    if page.total > len(observations):
        raise AnalyticsRelationshipError(
            "Reporting range exceeds the supported observation limit"
        )
    _require_numeric_aggregation_context(observations, normalized_aggregation)
    grouped: dict[date, list[AnalyticsObservation]] = {}
    for observation in observations:
        if (
            normalized_aggregation == AnalyticsAggregation.sum
            and observation.period_end
        ):
            # A daily total cannot allocate a multi-day interval without deriving data.
            start = observation.observed_at
            end = observation.period_end
            start = (
                start.replace(tzinfo=UTC)
                if start.tzinfo is None
                else start.astimezone(UTC)
            )
            end = end.replace(tzinfo=UTC) if end.tzinfo is None else end.astimezone(UTC)
            if (
                end - start.replace(hour=0, minute=0, second=0, microsecond=0)
            ).total_seconds() > 86400:
                raise AnalyticsRelationshipError(
                    "Daily sums cannot split measurement periods"
                )
        grouped.setdefault(_bucket_date(observation.observed_at), []).append(
            observation
        )
    points = tuple(
        AnalyticsSeriesPoint(
            bucket_date=bucket,
            value=_aggregate_observations(bucket_observations, normalized_aggregation),
            observation_count=len(bucket_observations),
        )
        for bucket, bucket_observations in sorted(grouped.items())
    )
    value_type, unit, provider_id, metric_definition_id = _series_metadata(observations)
    return AnalyticsHistoricalSeries(
        aggregation=normalized_aggregation,
        points=points,
        value_type=value_type,
        unit=unit,
        provider_id=provider_id,
        metric_definition_id=metric_definition_id,
        observation_count=page.total,
    )


async def compare_previous_period(
    session: AsyncSession,
    workspace_id: UUID,
    *,
    current_start: datetime,
    current_end: datetime,
    actor: AuthorizationActorInput | None = None,
    query: AnalyticsObservationQuery | None = None,
    aggregation: AnalyticsAggregation | str | None = None,
) -> AnalyticsPreviousPeriodComparison:
    if current_end <= current_start:
        raise AnalyticsRelationshipError("current_end must be after current_start")
    await _require_capability(
        session,
        actor=actor,
        workspace_id=workspace_id,
        capability=Capability.analytics_view,
    )
    normalized_query = query or AnalyticsObservationQuery()
    metric_definition = await _validate_observation_query_scope(
        session,
        workspace_id,
        normalized_query,
    )
    if metric_definition and metric_definition.provider.key.lower() == "youtube":
        raise AnalyticsRelationshipError("YouTube derived comparisons are not enabled")
    normalized_aggregation = _normalize_aggregation(
        aggregation,
        fallback=metric_definition.aggregation if metric_definition else None,
    )
    period = current_end - current_start
    previous_start = current_start - period
    previous_end = current_start
    current_query = _with_query_window(
        normalized_query,
        observed_start=current_start,
        observed_before=current_end,
    )
    previous_query = _with_query_window(
        normalized_query,
        observed_start=previous_start,
        observed_before=previous_end,
    )
    current_result = await _aggregate_query_observations(
        session,
        workspace_id,
        query=current_query,
        aggregation=normalized_aggregation,
    )
    previous_result = await _aggregate_query_observations(
        session,
        workspace_id,
        query=previous_query,
        aggregation=normalized_aggregation,
    )
    current_value = current_result.value
    previous_value = previous_result.value
    absolute_change = _absolute_change(current_value, previous_value)
    percentage_change = _percentage_change(current_value, previous_value)
    status = _comparison_status(
        current_result.observation_count,
        previous_result.observation_count,
        previous_value,
        percentage_change,
    )
    return AnalyticsPreviousPeriodComparison(
        aggregation=normalized_aggregation,
        current_start=current_start,
        current_end=current_end,
        previous_start=previous_start,
        previous_end=previous_end,
        current_value=current_value,
        previous_value=previous_value,
        current_observation_count=current_result.observation_count,
        previous_observation_count=previous_result.observation_count,
        absolute_change=absolute_change,
        percentage_change=percentage_change,
        status=status,
    )
