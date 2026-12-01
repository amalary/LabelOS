"""Version-one metric semantics and canonical measurement encoding."""

import hashlib
import json
from datetime import UTC, datetime
from decimal import Decimal
from typing import Literal
from uuid import UUID

from pydantic import BaseModel, ConfigDict, Field, model_validator

TARGETS = {"workspace", "artist_profile", "campaign", "campaign_object"}
AGGREGATIONS = {"latest", "count", "sum", "average", "min", "max"}


class DimensionContract(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)
    value_type: Literal["string", "integer", "boolean"]
    # A finite vocabulary bounds cardinality as well as serialized size.
    allowed_values: list[str | int | bool] = Field(min_length=1, max_length=100)

    @model_validator(mode="after")
    def validate_values(self):
        kind = {"string": str, "integer": int, "boolean": bool}[self.value_type]
        if any(type(v) is not kind or len(str(v)) > 120 for v in self.allowed_values):
            raise ValueError("Dimension vocabulary must have the declared scalar type")
        if len(set(self.allowed_values)) != len(self.allowed_values):
            raise ValueError("Duplicate dimension values")
        return self


class MetricContract(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)
    schema_version: Literal[1] = 1
    measurement_kind: Literal["snapshot", "interval", "event"]
    canonical_unit: str = Field(min_length=1, max_length=80)
    precision: int = Field(ge=0, le=6)
    allowed_target_types: list[str] = Field(min_length=1, max_length=4)
    aggregations: list[str] = Field(min_length=1, max_length=6)
    dimensions: dict[str, DimensionContract] = Field(default_factory=dict, max_length=8)
    dimensional_grain: list[str] = Field(default_factory=list, max_length=8)

    @model_validator(mode="after")
    def validate_semantics(self):
        if not set(self.allowed_target_types) <= TARGETS:
            raise ValueError("Unsupported target type")
        if not set(self.aggregations) <= AGGREGATIONS:
            raise ValueError("Unsupported aggregation")
        if self.measurement_kind == "snapshot" and "sum" in self.aggregations:
            raise ValueError("Snapshots cannot be summed across time")
        if set(self.dimensional_grain) != set(self.dimensions):
            raise ValueError(
                "Dimensional grain must specify every dimension exactly once"
            )
        for values in (
            self.dimensional_grain,
            self.aggregations,
            self.allowed_target_types,
        ):
            if len(values) != len(set(values)):
                raise ValueError("Duplicate contract entries")
        if any(not key or len(key) > 80 for key in self.dimensions):
            raise ValueError("Invalid dimension name")
        if self.canonical_unit.strip() != self.canonical_unit:
            raise ValueError("Canonical unit must not contain surrounding whitespace")
        return self

    def canonical(self):
        result = self.model_dump()
        for key in ("allowed_target_types", "aggregations", "dimensional_grain"):
            result[key] = sorted(result[key])
        for definition in result["dimensions"].values():
            definition["allowed_values"] = sorted(definition["allowed_values"])
        return result

    def validate_dimensions(self, dimensions):
        if set(dimensions) != set(self.dimensional_grain):
            raise ValueError("Dimensions must match the declared grain exactly")
        for key, value in dimensions.items():
            definition = self.dimensions[key]
            kind = {"string": str, "integer": int, "boolean": bool}[
                definition.value_type
            ]
            if type(value) is not kind or value not in definition.allowed_values:
                raise ValueError(f"Invalid dimension: {key}")


def utc(value: datetime) -> datetime:
    if value.tzinfo is None or value.utcoffset() is None:
        raise ValueError("Measurement timestamps must include a timezone")
    return value.astimezone(UTC)


def canonical_hash(value) -> str:
    def encode(item):
        if isinstance(item, datetime):
            return utc(item).isoformat(timespec="microseconds")
        if isinstance(item, Decimal):
            if not item.is_finite():
                raise ValueError("Nonfinite decimal")
            return format(item.normalize() if item else Decimal(0), "f")
        if isinstance(item, UUID):
            return str(item)
        raise TypeError(f"Unsupported canonical type: {type(item).__name__}")

    encoded = json.dumps(
        {"canonicalization_version": 1, "value": value},
        sort_keys=True,
        separators=(",", ":"),
        default=encode,
        allow_nan=False,
    )
    return hashlib.sha256(encoded.encode("utf-8")).hexdigest()
