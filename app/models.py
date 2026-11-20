"""Request models for JSON payloads."""

from __future__ import annotations

import math

from pydantic import (
    BaseModel,
    Field,
    StrictStr,
    field_validator,
    model_validator,
)

DIMENSIONS = ("district", "size_band")


class RespondentIn(BaseModel):
    household_id: StrictStr = Field(..., alias="household_id")
    district: StrictStr
    size_band: StrictStr
    init_weight: float = Field(..., alias="init_weight")

    model_config = {"extra": "ignore", "populate_by_name": True}

    @field_validator("household_id", "district", "size_band")
    @classmethod
    def _non_blank(cls, v: str) -> str:
        v = v.strip()
        if not v:
            raise ValueError("must not be blank")
        return v

    @field_validator("init_weight")
    @classmethod
    def _positive(cls, v: float) -> float:
        if v != v or v in (float("inf"), float("-inf")):
            raise ValueError("must be a finite number")
        if v <= 0:
            raise ValueError("init_weight must be positive")
        return float(v)


class RespondentBatch(BaseModel):
    records: list[RespondentIn] = Field(..., min_length=1)


class TargetIn(BaseModel):
    dimension: StrictStr
    group_name: StrictStr
    target_count: float

    model_config = {"extra": "ignore"}

    @field_validator("dimension")
    @classmethod
    def _known_dimension(cls, v: str) -> str:
        v = v.strip()
        if v not in DIMENSIONS:
            raise ValueError(f"dimension must be one of {DIMENSIONS}")
        return v

    @field_validator("group_name")
    @classmethod
    def _non_blank(cls, v: str) -> str:
        v = v.strip()
        if not v:
            raise ValueError("must not be blank")
        return v

    @field_validator("target_count")
    @classmethod
    def _non_negative(cls, v: float) -> float:
        if v != v or v in (float("inf"), float("-inf")):
            raise ValueError("must be a finite number")
        if v < 0:
            raise ValueError("target_count must be non-negative")
        return float(v)


class TargetBatch(BaseModel):
    records: list[TargetIn] = Field(..., min_length=1)


class TripRecordIn(BaseModel):
    """Per-household trip record for the leave-one-group-out analysis."""

    household_id: StrictStr
    sampling_group: StrictStr
    total_trips: int
    transit_trips: int

    model_config = {"extra": "ignore"}

    @field_validator("household_id", "sampling_group")
    @classmethod
    def _non_blank(cls, v: str) -> str:
        v = v.strip()
        if not v:
            raise ValueError("must not be blank")
        return v

    @field_validator("total_trips", "transit_trips", mode="before")
    @classmethod
    def _count(cls, v) -> int:
        if isinstance(v, bool):
            raise ValueError("must be a non-negative integer")
        if isinstance(v, int):
            value = v
        elif isinstance(v, float) and math.isfinite(v) and v.is_integer():
            value = int(v)
        else:
            raise ValueError("must be a non-negative integer")
        if value < 0:
            raise ValueError("must be a non-negative integer")
        return value

    @model_validator(mode="after")
    def _transit_within_total(self):
        if self.transit_trips > self.total_trips:
            raise ValueError("transit_trips 不得超过 total_trips")
        return self


class AnalysisBatch(BaseModel):
    # The job number may also be supplied as a query parameter.
    job_id: int | None = Field(default=None, ge=1)
    records: list[TripRecordIn] = Field(..., min_length=1)
