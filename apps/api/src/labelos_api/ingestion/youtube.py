"""One verified public channel/metric per request; no search or opaque cursors."""

from datetime import UTC, datetime, timedelta

from labelos_api.ingestion.adapters import IngestionPage, Measurement
from labelos_api.research.adapters.youtube import YouTubeAdapter
from labelos_api.research.contracts import ObservationsRequest, ResourceRef
from labelos_api.research.errors import AdapterFailure, ProviderError, ProviderErrorCode

YOUTUBE_KEY = "youtube-public-v1"
METRICS = tuple(YouTubeAdapter.metrics)


class YouTubeIngestionAdapter:
    key = YOUTUBE_KEY

    def __init__(self, client, context, *, channel_id, metric_key):
        self.client, self.context = client, context
        self.channel_id, self.metric_key = channel_id, metric_key

    async def fetch_page(self, intent):
        if intent.checkpoint is not None or intent.scenario != "provider":
            raise AdapterFailure(ProviderErrorCode.invalid_request)
        now = datetime.now(UTC)
        try:
            result = await self.client.observations(
                ObservationsRequest(
                    subject=ResourceRef(resource="artist", external_id=self.channel_id),
                    metric_keys=(self.metric_key,),
                    start_at=now - timedelta(seconds=30),
                    end_at=now + timedelta(minutes=1),
                    limit=1,
                ),
                context=self.context,
            )
        except ProviderError as error:
            details = error.failure.details
            raise AdapterFailure(
                details.code, retry_after_seconds=details.retry_after_seconds
            ) from None
        if result.next_cursor is not None:
            raise AdapterFailure(ProviderErrorCode.malformed_data)
        value = result.items[0].value if result.items else None
        collected = (
            result.items[0].provenance.collected_at
            if result.items
            else datetime.now(UTC)
        )
        return IngestionPage(
            provider_id=intent.provider_id,
            source_binding=intent.source_binding,
            collected_at=collected,
            records=(
                Measurement(
                    source_record_id=self.metric_key,
                    observed_at=intent.sampled_at,
                    value_numeric=value,
                    value_status="known" if value is not None else "unavailable",
                    unit="count",
                ),
            ),
        )
