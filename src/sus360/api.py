"""Read-only HTTP API for explicitly approved serving data."""
from __future__ import annotations

from contextlib import asynccontextmanager
import re
from typing import Annotated, Literal
from uuid import UUID

from fastapi import FastAPI, Path, Query, Request, Response, Header
from fastapi.exceptions import RequestValidationError
from fastapi.openapi.utils import get_openapi
from fastapi.responses import JSONResponse
from starlette.middleware.gzip import GZipMiddleware
from pydantic import StringConstraints

from .database import DatabaseUnavailable, ReadPool
from .exceptions import ApiProblem, problem_response
from .repositories import ServingRepository
from .schemas import (DefinitionDetail, DefinitionList, Health, ObservationDetail,
                      ObservationList, Problem, ReleaseDetail, ReleaseList,
                      SourceList, TerritoryDetail, TerritoryList, Profile,
                      Comparison, Ranking, Map, GeographyVersionList,
                      GeographyTerritoryList)
from .services import ServingService


@asynccontextmanager
async def lifespan(app: FastAPI):
    pool = ReadPool.from_environment()
    app.state.service = ServingService(ServingRepository(pool))
    try:
        yield
    finally:
        pool.close()


app = FastAPI(title="360SUS API", version="0.2.0", lifespan=lifespan)
app.add_middleware(GZipMiddleware, minimum_size=1000)


class GeoJSONResponse(Response):
    media_type = "application/geo+json"
PROBLEM = lambda *codes: {code: {"model": Problem, "content": {"application/problem+json": {}}}
                          for code in codes}


def custom_openapi():
    if app.openapi_schema:
        return app.openapi_schema
    spec = get_openapi(title=app.title, version=app.version, routes=app.routes)
    for path in spec.get("paths", {}).values():
        for operation in path.values():
            if not isinstance(operation, dict):
                continue
            for code, response in operation.get("responses", {}).items():
                content = response.get("content", {})
                if code.isdigit() and int(code) >= 400:
                    response["content"] = {"application/problem+json": {
                        "schema": {"$ref": "#/components/schemas/Problem"}}}
    app.openapi_schema = spec
    return spec


app.openapi = custom_openapi


@app.exception_handler(ApiProblem)
async def handle_problem(_: Request, exc: ApiProblem):
    return problem_response(exc)


@app.exception_handler(DatabaseUnavailable)
async def handle_database(_: Request, exc: DatabaseUnavailable):
    return problem_response(ApiProblem(503, "DATABASE_UNAVAILABLE", "Service unavailable",
                                       "Serving data is temporarily unavailable.", True))


@app.exception_handler(RequestValidationError)
async def handle_validation(_: Request, exc: RequestValidationError):
    errors = [{"field": ".".join(str(part) for part in item["loc"] if part != "query"),
               "message": "Invalid value."} for item in exc.errors()]
    from uuid import uuid4
    return JSONResponse(status_code=422, media_type="application/problem+json", content={
        "type": "urn:360sus:problem:validation_error", "title": "Invalid request", "status": 422,
        "code": "VALIDATION_ERROR", "detail": "One or more request parameters are invalid.",
        "request_id": str(uuid4()), "retryable": False, "errors": errors,
    })


@app.exception_handler(Exception)
async def handle_unexpected(_: Request, exc: Exception):
    return problem_response(ApiProblem(500, "INTERNAL_ERROR", "Internal server error",
                                       "The request could not be completed.", False))


def service(request: Request) -> ServingService:
    return request.app.state.service


@app.get("/health/live")
def liveness():
    return {"status": "ok"}


@app.get("/health/ready", response_model=Health, responses=PROBLEM(503, 500))
def readiness(request: Request):
    return service(request).readiness()


@app.get("/v1/releases", response_model=ReleaseList, responses=PROBLEM(503, 422, 500))
def list_releases(request: Request, limit: int = Query(50, ge=1, le=200),
                  cursor: str | None = Query(None, max_length=2048)):
    return service(request).list_releases(limit, cursor)


@app.get("/v1/releases/{release_id}", response_model=ReleaseDetail,
         responses=PROBLEM(404, 503, 500))
def get_release(request: Request, release_id: UUID):
    return service(request).get_release(release_id)


@app.get("/v1/observations", response_model=ObservationList,
         responses=PROBLEM(404, 409, 422, 503, 500))
def list_observations(
    request: Request,
    release_id: UUID,
    territory_id: str = Query(..., pattern=r"^[A-Z0-9_-]{1,32}$"),
    indicator_id: str = Query(..., pattern=r"^I(?:0[1-9]|10)$"),
    year_from: int = Query(..., ge=1900, le=2100),
    year_to: int = Query(..., ge=1900, le=2100),
    method_version: str | None = Query(None, max_length=100),
    category_code: str = Query("all", max_length=64),
    territorial_role: str | None = Query(None, pattern=r"^(resident|service_location|declaring_entity|neutral)$"),
    period_kind: str = Query("year", pattern=r"^year$"),
    limit: int = Query(50, ge=1, le=200),
    cursor: str | None = Query(None, max_length=2048),
):
    return service(request).list_observations(
        release_id=release_id, territory_id=territory_id, indicator_id=indicator_id,
        year_from=year_from, year_to=year_to, method_version=method_version,
        category_code=category_code, territorial_role=territorial_role,
        period_kind=period_kind, limit=limit, cursor=cursor,
    )


@app.get("/v1/territories", response_model=TerritoryList, responses=PROBLEM(404, 422, 503, 500))
def list_territories(
    request: Request,
    release_id: UUID,
    search: str | None = Query(None, max_length=100),
    level: str | None = Query(None,
        pattern=r"^(municipality|state|country|federal_district|district)$"),
    parent_id: str | None = Query(None, pattern=r"^[A-Z0-9_-]{1,32}$"),
    limit: int = Query(50, ge=1, le=200),
    cursor: str | None = Query(None, max_length=2048),
):
    return service(request).list_territories(
        release_id=release_id, search=search, level=level, parent_id=parent_id,
        limit=limit, cursor=cursor)


@app.get("/v1/territories/{territory_id}", response_model=TerritoryDetail,
         responses=PROBLEM(404, 422, 503, 500))
def get_territory(request: Request, release_id: UUID,
                  territory_id: str = Path(..., pattern=r"^[A-Z0-9_-]{1,32}$")):
    return service(request).get_territory(release_id, territory_id)


@app.get("/v1/indicators", response_model=DefinitionList, responses=PROBLEM(404, 422, 503, 500))
def list_indicators(request: Request, release_id: UUID,
                    limit: int = Query(50, ge=1, le=200),
                    cursor: str | None = Query(None, max_length=2048)):
    return service(request).list_indicators(release_id=release_id, limit=limit, cursor=cursor)


@app.get("/v1/indicators/{indicator_id}", response_model=DefinitionDetail,
         responses=PROBLEM(404, 409, 422, 503, 500))
def get_indicator(request: Request, release_id: UUID,
                  indicator_id: str = Path(..., pattern=r"^I(?:0[1-9]|10)$"),
                  method_version: str | None = Query(None, max_length=100)):
    return service(request).get_indicator(release_id, indicator_id, method_version)


@app.get("/v1/sources", response_model=SourceList, responses=PROBLEM(404, 422, 503, 500))
def list_sources(request: Request, release_id: UUID,
                 limit: int = Query(50, ge=1, le=200),
                 cursor: str | None = Query(None, max_length=2048)):
    return service(request).list_sources(release_id=release_id, limit=limit, cursor=cursor)


@app.get("/v1/observations/{observation_id}", response_model=ObservationDetail,
         responses=PROBLEM(404, 422, 503, 500))
def get_observation(request: Request, release_id: UUID, observation_id: UUID):
    return service(request).get_observation_detail(release_id, observation_id)


@app.get("/v1/territories/{territory_id}/profile", response_model=Profile,
         responses=PROBLEM(404, 409, 422, 503, 500))
def get_territory_profile(request: Request, territory_id: str = Path(..., pattern=r"^[A-Z0-9_-]{1,32}$"),
                          release_id: UUID = Query(...),
                          year: int = Query(..., ge=1900, le=2100)):
    return service(request).territory_profile(release_id, territory_id, year)


@app.get("/v1/comparisons", response_model=Comparison,
         responses=PROBLEM(404, 409, 422, 503, 500))
def compare_territories(
    request: Request,
    release_id: UUID,
    territory_ids: list[Annotated[str, StringConstraints(pattern=r"^[A-Z0-9_-]{1,32}$")]] = Query(
        ..., min_length=2, max_length=4),
    indicator_id: str = Query(..., pattern=r"^I(?:0[1-9]|10)$"),
    year: int = Query(..., ge=1900, le=2100),
    method_version: str | None = Query(None, max_length=100),
    period_kind: str = Query("year", pattern=r"^(year|month|bimester)$"),
    month: int | None = Query(None, ge=1, le=12),
    bimester: int | None = Query(None, ge=1, le=6),
    category_code: str = Query("all", max_length=64),
    territorial_role: str | None = Query(None,
        pattern=r"^(resident|service_location|declaring_entity|neutral)$"),
):
    return service(request).compare_territories(
        release_id=release_id, territory_ids=territory_ids, indicator_id=indicator_id,
        method_version=method_version, year=year, period_kind=period_kind,
        month=month, bimester=bimester, category_code=category_code,
        territorial_role=territorial_role)


@app.get("/v1/rankings", response_model=Ranking,
         responses=PROBLEM(404, 409, 422, 503, 500))
def rank_territories(
    request: Request,
    release_id: UUID,
    indicator_id: str = Query(..., pattern=r"^I(?:0[1-9]|10)$"),
    year: int = Query(..., ge=1900, le=2100),
    scope_id: str = Query(..., pattern=r"^[A-Za-z0-9_-]{1,32}$"),
    level: str = Query(..., pattern=r"^(municipality|state|country|federal_district|district)$"),
    method_version: str | None = Query(None, max_length=100),
    period_kind: str = Query("year", pattern=r"^(year|month|bimester)$"),
    month: int | None = Query(None, ge=1, le=12),
    bimester: int | None = Query(None, ge=1, le=6),
    category_code: str = Query("all", max_length=64),
    territorial_role: str | None = Query(None,
        pattern=r"^(resident|service_location|declaring_entity|neutral)$"),
    direction: str = Query("desc", pattern=r"^(asc|desc)$"),
    limit: int = Query(20, ge=1, le=100),
):
    return service(request).rank_territories(
        release_id=release_id, indicator_id=indicator_id, method_version=method_version,
        year=year, period_kind=period_kind, month=month, bimester=bimester,
        category_code=category_code, territorial_role=territorial_role,
        scope_id=scope_id, level=level, direction=direction, limit=limit)


@app.get("/v1/maps", response_model=Map,
         responses=PROBLEM(404, 409, 422, 503, 500))
def get_map_values(
    request: Request,
    release_id: UUID,
    indicator_id: str = Query(..., pattern=r"^I(?:0[1-9]|10)$"),
    year: int = Query(..., ge=1900, le=2100),
    scope_id: str = Query(..., pattern=r"^[A-Za-z0-9_-]{1,32}$"),
    method_version: str | None = Query(None, max_length=100),
    period_kind: str = Query("year", pattern=r"^(year|month|bimester)$"),
    month: int | None = Query(None, ge=1, le=12),
    bimester: int | None = Query(None, ge=1, le=6),
    category_code: str = Query("all", max_length=64),
    territorial_role: str | None = Query(None,
        pattern=r"^(resident|service_location|declaring_entity|neutral)$"),
    level: Literal["municipality", "state", "country", "federal_district", "district"] = Query(...),
):
    return service(request).get_map(
        release_id=release_id, indicator_id=indicator_id, method_version=method_version,
        year=year, period_kind=period_kind, month=month, bimester=bimester,
        category_code=category_code, territorial_role=territorial_role, scope_id=scope_id,
        level=level)


@app.get("/v1/geographies", response_model=GeographyVersionList,
         responses=PROBLEM(503, 500))
def list_geographies(request: Request):
    return service(request).list_geography_versions()


@app.get("/v1/geographies/{geo_version}/territories", response_model=GeographyTerritoryList,
         responses=PROBLEM(404, 422, 503, 500))
def list_geography_territories(
    request: Request,
    geo_version: str = Path(..., pattern=r"^ibge-mmd-2024-[0-9a-f]{16}$"),
    level: str = Query(..., pattern=r"^(country|state|municipality)$"),
    parent_id: str | None = Query(None, pattern=r"^(BR|[0-9]{2})$"),
    search: str | None = Query(None, min_length=2, max_length=100),
    limit: int | None = Query(None, ge=1, le=50),
):
    if ((level == "country" and parent_id is not None)
            or (level == "state" and parent_id not in (None, "BR"))
            or (level == "municipality" and parent_id == "BR")):
        raise ApiProblem(422, "GEOGRAPHY_HIERARCHY_FILTER_INVALID", "Invalid hierarchy filter",
                         "The parent filter does not match the requested geography level.")
    if search is not None:
        search = search.strip()
        if len(search) < 2:
            raise ApiProblem(422, "GEOGRAPHY_SEARCH_INVALID", "Invalid geography search",
                             "Search text must contain at least two non-space characters.")
    if search is not None and limit is None:
        limit = 20
    return service(request).list_geography_territories(geo_version, level, parent_id, search, limit)


@app.get("/v1/geographies/{geo_version}/features", response_class=GeoJSONResponse, responses={
    200: {"description": "Versioned GeoJSON FeatureCollection",
          "content": {"application/geo+json": {"schema": {"type": "object"}}},
          "headers": {"ETag": {"schema": {"type": "string"}},
                      "Cache-Control": {"schema": {"type": "string"}}}},
    304: {"description": "The immutable representation matches If-None-Match",
          "headers": {"ETag": {"schema": {"type": "string"}},
                      "Cache-Control": {"schema": {"type": "string"}}}},
    **PROBLEM(404, 422, 503, 500)})
def get_geography_features(
    request: Request,
    geo_version: str = Path(..., pattern=r"^ibge-mmd-2024-[0-9a-f]{16}$"),
    level: str = Query(..., pattern=r"^(country|state|municipality)$"),
    parent_id: str | None = Query(None, pattern=r"^(BR|[0-9]{2})$"),
    simplification: str = Query("low", pattern=r"^(original|low|medium|high)$"),
    territory_ids: list[str] | None = Query(None, min_length=1, max_length=100),
    if_none_match: str | None = Header(None, alias="If-None-Match"),
):
    if ((level == "country" and parent_id is not None)
            or (level == "state" and parent_id not in (None, "BR"))
            or (level == "municipality" and parent_id == "BR")):
        raise ApiProblem(422, "GEOGRAPHY_HIERARCHY_FILTER_INVALID", "Invalid hierarchy filter",
                         "The parent filter does not match the requested geography level.")
    if (territory_ids is not None
            and (len(set(territory_ids)) != len(territory_ids)
                 or any(not re.fullmatch(r"(?:BR|[0-9]{2}|[0-9]{7})", item) for item in territory_ids))):
        raise ApiProblem(422, "GEOGRAPHY_TERRITORY_FILTER_INVALID", "Invalid territory filter",
                         "Territory IDs must be distinct valid geography codes.")
    body, sha, _ = service(request).geography_feature_collection(
        geo_version, level, parent_id, simplification, territory_ids)
    etag = f'W/"{sha}"'
    headers = {"ETag": etag, "Cache-Control": "public, max-age=31536000, immutable"}
    if if_none_match:
        candidates = {item.strip() for item in if_none_match.split(",")}
        if "*" in candidates or etag in candidates or f'"{sha}"' in candidates:
            return Response(status_code=304, headers=headers)
    return GeoJSONResponse(content=body, headers=headers)
