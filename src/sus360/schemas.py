"""Public API response contracts."""
from datetime import date, datetime
from decimal import Decimal
from typing import Literal
from uuid import UUID

from pydantic import BaseModel, ConfigDict, Field, model_validator


class StrictModel(BaseModel):
    model_config = ConfigDict(extra="forbid")


class Page(StrictModel):
    next_cursor: str | None
    limit: int


class ValidationIssue(StrictModel):
    field: str
    message: str


class Problem(StrictModel):
    type: str
    title: str
    status: int
    code: str
    detail: str
    request_id: str
    retryable: bool
    errors: list[ValidationIssue] | None = None


class Release(StrictModel):
    id: UUID
    approved_at: datetime
    geo_version: str
    schema_version: str
    manifest_sha256: str = Field(pattern=r"^[0-9a-f]{64}$")
    period_start: date
    period_end_exclusive: date


class ReleaseList(StrictModel):
    current_release_id: UUID | None
    data: list[Release]
    page: Page


class ReleaseDetail(StrictModel):
    release_id: UUID
    data: Release


class Health(StrictModel):
    status: Literal["ok", "degraded"]
    serving_db: Literal["ok", "unavailable"]
    has_approved_release: bool


class Period(StrictModel):
    kind: Literal["year"]
    start: date
    end_exclusive: date
    temporal_basis: str


class Evidence(StrictModel):
    snapshot_id: UUID
    agency: str
    dataset: str
    url: str
    sha256: str = Field(pattern=r"^[0-9a-f]{64}$")
    acquired_at: datetime
    input_role: str
    source_partition: str
    transform_version: str
    query_sha256: str = Field(pattern=r"^[0-9a-f]{64}$")


class Coverage(StrictModel):
    expected: int
    eligible: int
    valid: int
    missing: int
    suppressed: int
    scope: str
    policy: str
    fraction_of_expected: str | None


class Observation(StrictModel):
    id: str | None
    territory_id: str = Field(pattern=r"^[A-Z0-9_-]{1,32}$")
    indicator_id: str = Field(pattern=r"^I(?:0[1-9]|10)$")
    method_version: str
    period: Period
    territorial_role: Literal["resident", "service_location", "declaring_entity", "neutral"]
    category_code: str
    unit: str
    value: str | None = Field(pattern=r"^-?(0|[1-9][0-9]*)(\.[0-9]+)?$")
    numerator: str | None = Field(pattern=r"^-?(0|[1-9][0-9]*)(\.[0-9]+)?$")
    denominator: str | None = Field(pattern=r"^-?(0|[1-9][0-9]*)(\.[0-9]+)?$")
    status: Literal["observed", "missing", "not_applicable", "provisional", "suppressed", "invalid"]
    reason_code: str | None
    reference_date: date | None
    coverage: Coverage | None
    evidence: list[Evidence]
    limitations: list[str]

    @model_validator(mode="after")
    def validate_status_payload(self):
        if self.status == "observed" and (self.id is None or self.value is None or not self.evidence):
            raise ValueError("observed values require an ID, value and evidence")
        if self.status in {"missing", "not_applicable", "suppressed", "invalid"}:
            if any(value is not None for value in (self.value, self.numerator, self.denominator)) or not self.reason_code:
                raise ValueError("unavailable values require null components and a reason")
        return self


class ObservationList(StrictModel):
    release_id: UUID
    data: list[Observation]
    page: Page


class ObservationDetail(StrictModel):
    release_id: UUID
    data: Observation


class Territory(StrictModel):
    id: str = Field(pattern=r"^[A-Z0-9_-]{1,32}$")
    name: str
    level: Literal["municipality", "state", "country", "federal_district", "district"]
    parent_id: str | None = Field(pattern=r"^[A-Z0-9_-]{1,32}$")
    ibge_code: str | None = Field(pattern=r"^[0-9]{7}$")
    geo_version: str
    valid_from: date
    valid_to: date | None


class TerritoryList(StrictModel):
    release_id: UUID
    data: list[Territory]
    page: Page


class TerritoryDetail(StrictModel):
    release_id: UUID
    data: Territory


class Category(StrictModel):
    code: str
    label: str


class Definition(StrictModel):
    id: str = Field(pattern=r"^I(?:0[1-9]|10)$")
    method_version: str
    title: str
    description: str
    unit: str
    formula: str
    period_kind: Literal["year", "month", "bimester"]
    temporal_basis: str
    territorial_role: Literal["resident", "service_location", "declaring_entity", "neutral"]
    aggregation_rule: str
    categories: list[Category]
    approval_status: Literal["approved", "not_approved"]
    limitations: list[str]


class DefinitionList(StrictModel):
    release_id: UUID
    data: list[Definition]
    page: Page


class DefinitionDetail(StrictModel):
    release_id: UUID
    data: Definition


class Source(StrictModel):
    id: str = Field(pattern=r"^[A-Z0-9_-]{1,32}$")
    agency: str
    dataset: str
    url: str = Field(pattern=r"^https?://")
    attribution: str
    terms_status: Literal["approved", "pending", "restricted"]
    license: str | None
    latest_approved_snapshot: UUID | None


class SourceList(StrictModel):
    release_id: UUID
    data: list[Source]
    page: Page


class ProfileData(StrictModel):
    territory: Territory
    observations: list[Observation]
    unapproved_indicator_ids: list[str]


class Profile(StrictModel):
    release_id: UUID
    data: ProfileData


class ComparisonDifference(StrictModel):
    territory_id: str = Field(pattern=r"^[A-Z0-9_-]{1,32}$")
    reference_territory_id: str = Field(pattern=r"^[A-Z0-9_-]{1,32}$")
    absolute_difference: str | None = Field(default=None, pattern=r"^-?(0|[1-9][0-9]*)(\.[0-9]+)?$")
    percent_difference: str | None = Field(default=None, pattern=r"^-?(0|[1-9][0-9]*)(\.[0-9]+)?$")
    status: Literal["calculated", "division_by_zero"]
    reason_code: str | None = None


class ComparisonData(StrictModel):
    items: list[Observation] = Field(min_length=2, max_length=4)
    comparability: Literal["comparable", "insufficient_data", "not_comparable"]
    limitations: list[str]
    differences: list[ComparisonDifference]


class Comparison(StrictModel):
    release_id: UUID
    data: ComparisonData


class RankingItem(StrictModel):
    rank: int = Field(ge=1)
    observation: Observation


class RankingData(StrictModel):
    items: list[RankingItem]
    coverage: Coverage
    tie_policy: Literal["competition"]
    excluded_count: int = Field(ge=0)


class Ranking(StrictModel):
    release_id: UUID
    data: RankingData


class MapCell(StrictModel):
    territory_id: str = Field(pattern=r"^[A-Z0-9_-]{1,32}$")
    value: str | None = Field(pattern=r"^-?(0|[1-9][0-9]*)(\.[0-9]+)?$")
    status: Literal["observed", "missing", "not_applicable", "provisional", "suppressed", "invalid"]
    reason_code: str | None
    observation_id: UUID | None


class GeometryManifest(StrictModel):
    geo_version: str
    format: Literal["geojson", "pmtiles"]
    url: str = Field(json_schema_extra={"format": "uri-reference"})
    sha256: str = Field(pattern=r"^[0-9a-f]{64}$")
    join_key: Literal["territory_id"]
    level: Literal["municipality", "state", "country", "federal_district", "district"]


class MapData(StrictModel):
    definition: Definition
    period: Period
    coverage: Coverage
    geometry: GeometryManifest
    cells: list[MapCell] = Field(max_length=6000)


class Map(StrictModel):
    release_id: UUID
    data: MapData


class GeographyVersion(StrictModel):
    geo_version: str
    source_version: str
    manifest_sha256: str = Field(pattern=r"^[0-9a-f]{64}$")
    attribution: str
    license_uri: str = Field(pattern=r"^https://")
    approved_at: datetime
    feature_count: int = Field(ge=1)


class GeographyVersionList(StrictModel):
    data: list[GeographyVersion]


class GeographyTerritory(StrictModel):
    id: str
    level: Literal["country", "state", "municipality"]
    parent_id: str | None
    name: str
    source_sha256: str = Field(pattern=r"^[0-9a-f]{64}$")
    feature_sha256: str = Field(pattern=r"^[0-9a-f]{64}$")


class GeographyTerritoryList(StrictModel):
    geo_version: str
    data: list[GeographyTerritory]


def decimal_string(value: Decimal | None) -> str | None:
    return None if value is None else format(value, "f")
