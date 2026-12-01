"""Provider-neutral page contract, reusing research validation and safe failures.

Adapters fetch one page without retries. They cannot select local targets or
credentials. Missing values remain unknown, and malformed records become safe
position-only rejections. Measurement time belongs to persisted collection intent.
"""

from decimal import Decimal
from typing import Literal, Protocol
from uuid import UUID

from pydantic import AwareDatetime, Field

from labelos_api.research.contracts import Contract
from labelos_api.research.errors import AdapterFailure, ProviderErrorCode

FIXTURE_KEY = "fixture-analytics-v1"
Scenario = Literal[
    "provider",
    "success",
    "empty",
    "pagination",
    "replay",
    "mixed",
    "malformed",
    "missing",
    "transient",
    "always_transient",
    "permanent",
    "corrected",
    "partial_failure",
]


class CollectionIntent(Contract):
    workspace_id: UUID
    provider_id: UUID
    source_binding: str = Field(min_length=1, max_length=255)
    metric_definition_id: UUID
    sampled_at: AwareDatetime
    scenario: Scenario
    attempt: int = Field(ge=1, le=3)
    checkpoint: str | None = Field(default=None, max_length=512)


class Measurement(Contract):
    source_record_id: str = Field(min_length=1, max_length=255)
    observed_at: AwareDatetime
    value_numeric: int | Decimal | None = None
    value_text: str | None = Field(default=None, max_length=1000)
    value_boolean: bool | None = None
    value_status: Literal["known", "unknown", "unavailable"] = "known"
    unit: str = Field(min_length=1, max_length=80)
    period_end: AwareDatetime | None = None
    dimensions: dict = Field(default_factory=dict, max_length=8)


class RejectedMeasurement(Contract):
    code: Literal["malformed_record", "missing_identity"]


class IngestionPage(Contract):
    collected_at: AwareDatetime | None = None
    provider_id: UUID
    source_binding: str = Field(min_length=1, max_length=255)
    records: tuple[Measurement | RejectedMeasurement, ...] = Field(max_length=100)
    next_checkpoint: str | None = Field(default=None, max_length=512)


class IngestionAdapter(Protocol):
    key: str

    async def fetch_page(self, intent: CollectionIntent) -> IngestionPage: ...


class FixtureAdapter:
    key = FIXTURE_KEY

    async def fetch_page(self, intent: CollectionIntent) -> IngestionPage:
        # A closed, synthetic catalog: no URLs, SDK calls or credential resolution.
        intent = CollectionIntent.model_validate(intent)
        page = {None: 0, "fixture-page-1": 1}.get(intent.checkpoint)
        if page is None:
            raise AdapterFailure(ProviderErrorCode.invalid_request)
        scenario = intent.scenario
        if scenario == "always_transient" or (
            scenario == "transient" and intent.attempt == 1
        ):
            raise AdapterFailure(
                ProviderErrorCode.provider_unavailable, retry_after_seconds=7
            )
        if scenario == "permanent" or (scenario == "partial_failure" and page):
            raise AdapterFailure(ProviderErrorCode.authentication_failed)
        raw = [] if scenario == "empty" else [{"id": "sample", "value": 42}]
        if scenario == "corrected":
            raw = [{"id": "sample", "value": 43}]
        if scenario in {"pagination", "partial_failure"}:
            raw = [{"id": f"sample-{page}", "value": 42 + page}]
        if scenario == "mixed":
            raw += [{"id": "bad", "value": "invalid"}]
        if scenario == "malformed":
            raw = [{"value": "invalid"}]
        if scenario == "missing":
            raw = [{"id": "sample", "value": None}]
        records = []
        for item in raw:
            if "id" not in item:
                records.append(RejectedMeasurement(code="missing_identity"))
            elif item["value"] is not None and type(item["value"]) is not int:
                records.append(RejectedMeasurement(code="malformed_record"))
            else:
                records.append(
                    Measurement(
                        source_record_id=item["id"],
                        observed_at=intent.sampled_at,
                        value_numeric=item["value"],
                        unit="count",
                        value_status="unknown" if item["value"] is None else "known",
                        dimensions={"fixture_record": item["id"]},
                    )
                )
        return IngestionPage(
            provider_id=intent.provider_id,
            source_binding=intent.source_binding,
            records=tuple(records),
            next_checkpoint=(
                "fixture-page-1"
                if not page and scenario in {"pagination", "replay", "partial_failure"}
                else None
            ),
        )


def require_fixtures(settings):
    if not settings.analytics_fixtures_enabled or not (
        settings.is_development or settings.is_test
    ):
        raise FixtureDisabled("fixtures_disabled")


class FixtureDisabled(ValueError):
    pass


def adapter_for(settings, key):
    require_fixtures(settings)
    if key != FIXTURE_KEY:
        raise AdapterFailure(ProviderErrorCode.unsupported_operation)
    return FixtureAdapter()
