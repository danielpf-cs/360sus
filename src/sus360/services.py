"""Domain policy for release selection, pagination and public observations."""
from __future__ import annotations

import base64
from datetime import date
from decimal import Decimal
from collections import OrderedDict
import hashlib
import hmac
import json
import os
import re
import secrets
from threading import RLock
from typing import Any
from uuid import UUID, uuid5, NAMESPACE_URL
from pydantic import ValidationError

from .exceptions import ApiProblem
from .repositories import ServingRepository
from .schemas import Definition, Evidence, Source, Territory
from .serving import PILOT
from .geospatial import GEO_VERSION_PREFIX, canonical_json


class ServingService:
    def __init__(self, repo: ServingRepository):
        self.repo = repo
        self._pilot_geography_cache: OrderedDict[str, tuple[bytes, str, tuple[str, ...]]] = OrderedDict()
        self._pilot_geography_cache_lock = RLock()
        configured_secret = os.getenv("SUS360_API_CURSOR_SECRET")
        self._cursor_secret = configured_secret.encode() if configured_secret else secrets.token_bytes(32)

    def _encode_cursor(self, operation: str, filters: dict, position: list[Any]) -> str:
        filter_bytes = json.dumps(filters, sort_keys=True, separators=(",", ":"), ensure_ascii=False).encode()
        filter_digest = hashlib.sha256(filter_bytes).hexdigest()
        payload = json.dumps({"op": operation, "filter_digest": filter_digest, "position": position},
                             sort_keys=True, separators=(",", ":"), ensure_ascii=False,
                             default=str).encode("utf-8")
        signature = hmac.new(self._cursor_secret, payload, hashlib.sha256).digest()
        token = base64.urlsafe_b64encode(payload + signature).decode().rstrip("=")
        if len(token) > 2048:
            raise ApiProblem(503, "CURSOR_POSITION_TOO_LARGE", "Service unavailable",
                             "This result cannot be paginated with the current metadata.", True)
        return token

    def _decode_cursor(self, token: str | None, operation: str, filters: dict):
        if token is None:
            return None
        try:
            raw = base64.urlsafe_b64decode(token + "=" * (-len(token) % 4))
            payload, signature = raw[:-32], raw[-32:]
            if not hmac.compare_digest(signature, hmac.new(self._cursor_secret, payload, hashlib.sha256).digest()):
                raise ValueError
            decoded = json.loads(payload)
            filter_bytes = json.dumps(filters, sort_keys=True, separators=(",", ":"), ensure_ascii=False).encode()
            expected_digest = hashlib.sha256(filter_bytes).hexdigest()
            if decoded.get("op") != operation or not hmac.compare_digest(
                    decoded.get("filter_digest", ""), expected_digest):
                raise ApiProblem(422, "CURSOR_MISMATCH", "Invalid cursor", "Cursor does not match these filters.")
            return decoded["position"]
        except ApiProblem:
            raise
        except Exception as exc:
            raise ApiProblem(422, "INVALID_CURSOR", "Invalid cursor", "Cursor is invalid or expired.") from exc

    @staticmethod
    def _release(row):
        if (any(value is None for value in row[:7])
                or not str(row[2]).strip() or not str(row[3]).strip()
                or re.fullmatch(r"[0-9a-f]{64}", str(row[4])) is None
                or row[5] >= row[6]):
            raise ApiProblem(503, "SERVING_SCHEMA_INCOMPLETE", "Service unavailable",
                             "Approved release metadata is incomplete.", True)
        return {"id": row[0], "approved_at": row[1], "geo_version": row[2],
                "schema_version": row[3], "manifest_sha256": row[4],
                "period_start": row[5], "period_end_exclusive": row[6]}

    def readiness(self):
        current = self.repo.current_release()
        if current is None:
            raise ApiProblem(503, "NO_APPROVED_RELEASE", "Service unavailable",
                             "No approved release is available.", False)
        self._release(current)
        return {"status": "ok", "serving_db": "ok", "has_approved_release": True}

    def list_geography_versions(self):
        self._require_geography_capability()
        return {"data": [self._geography_version(row) for row in self.repo.list_geography_versions()]}

    def _require_geography_capability(self):
        if not self.repo.geography_capability_available():
            raise ApiProblem(503, "GEOGRAPHY_CAPABILITY_UNAVAILABLE", "Geography unavailable",
                             "This database has no installed PostGIS geography serving schema.", False)

    @staticmethod
    def _geography_version(row):
        return {"geo_version": row[0], "source_version": row[1],
                "manifest_sha256": row[2], "attribution": row[3], "license_uri": row[4],
                "approved_at": row[5], "feature_count": row[6]}

    def _approved_geography(self, geo_version: str):
        self._require_geography_capability()
        row = self.repo.get_geography_version(geo_version)
        if row is None:
            raise ApiProblem(404, "GEOGRAPHY_VERSION_NOT_FOUND", "Not found",
                             "Approved geography version was not found.")
        return self._geography_version(row)

    def list_geography_territories(self, geo_version: str, level: str, parent_id: str | None,
                                   search: str | None = None, limit: int | None = None):
        self._approved_geography(geo_version)
        if search is not None:
            escaped = search.strip().replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_")
            search = f"%{escaped}%"
        rows = self.repo.list_geography_territories(geo_version, level, parent_id, search, limit)
        return {"geo_version": geo_version, "data": [
            {"id": row[1], "level": row[2], "parent_id": row[3], "name": row[4],
             "source_sha256": row[5], "feature_sha256": row[6]} for row in rows]}

    @staticmethod
    def _normalize_geometry_coordinates(value):
        if isinstance(value, list):
            return [ServingService._normalize_geometry_coordinates(item) for item in value]
        return float(f"{Decimal(str(value)).quantize(Decimal('0.000000001')):.9f}")

    def geography_feature_collection(self, geo_version: str, level: str, parent_id: str | None,
                                     simplification: str, territory_ids: list[str] | None = None):
        self._approved_geography(geo_version)
        ordered_ids = tuple(sorted(set(territory_ids))) if territory_ids is not None else None
        pilot_cacheable = (level == "municipality" and parent_id is None and simplification == "low"
                           and ordered_ids == tuple(sorted(PILOT)))
        if pilot_cacheable:
            with self._pilot_geography_cache_lock:
                cached = self._pilot_geography_cache.get(geo_version)
                if cached is not None:
                    self._pilot_geography_cache.move_to_end(geo_version)
                    return cached
        rows = self.repo.list_geography_features(
            geo_version, level, parent_id, simplification,
            None if ordered_ids is None else list(ordered_ids))
        features = []
        for row in rows:
            try:
                geometry = json.loads(row[4]) if isinstance(row[4], str) else row[4]
            except (TypeError, ValueError):
                raise ApiProblem(503, "APPROVED_GEOMETRY_INVALID", "Service unavailable",
                                 "Approved geography data is invalid.", True) from None
            geometry["coordinates"] = self._normalize_geometry_coordinates(geometry["coordinates"])
            features.append({"type": "Feature", "id": row[0],
                             "properties": {"territory_id": row[0], "level": row[1],
                                            "parent_id": row[2], "name": row[3]},
                             "geometry": geometry})
        found_ids = tuple(feature["id"] for feature in features)
        if ordered_ids is not None and set(found_ids) != set(ordered_ids):
            raise ApiProblem(404, "GEOGRAPHY_TERRITORY_NOT_FOUND", "Not found",
                             "One or more territories were not found in this geography version.")
        if not features:
            raise ApiProblem(404, "GEOGRAPHY_FEATURES_NOT_FOUND", "Not found",
                             "No approved geometry matched the requested geography filters.")
        body = canonical_json({"type": "FeatureCollection", "features": features})
        result = (body, hashlib.sha256(body).hexdigest(), found_ids)
        if pilot_cacheable:
            with self._pilot_geography_cache_lock:
                existing = self._pilot_geography_cache.get(geo_version)
                if existing is not None:
                    self._pilot_geography_cache.move_to_end(geo_version)
                    return existing
                self._pilot_geography_cache[geo_version] = result
                self._pilot_geography_cache.move_to_end(geo_version)
                while len(self._pilot_geography_cache) > 8:
                    self._pilot_geography_cache.popitem(last=False)
        return result

    def list_releases(self, limit: int, cursor: str | None):
        filters = {"limit": limit}
        position = self._decode_cursor(cursor, "releases", filters)
        before = None if position is None else (position[0], UUID(position[1]))
        rows = self.repo.list_releases(limit, before)
        more = len(rows) > limit
        rows = rows[:limit]
        data = [self._release(row) for row in rows]
        next_cursor = self._encode_cursor("releases", filters, [rows[-1][1], str(rows[-1][0])]) if more and rows else None
        current = self.repo.current_release_id()
        return {"current_release_id": current, "data": data, "page": {"next_cursor": next_cursor, "limit": limit}}

    def get_release(self, release_id: UUID):
        row = self.repo.get_release(release_id)
        if row is None:
            raise ApiProblem(404, "RELEASE_NOT_FOUND", "Not found", "Approved release was not found.")
        return {"release_id": release_id, "data": self._release(row)}

    def list_observations(self, *, release_id, territory_id, indicator_id, year_from, year_to,
                          method_version, category_code, territorial_role, period_kind, limit, cursor):
        if year_from > year_to or year_to - year_from > 9:
            raise ApiProblem(422, "INVALID_PERIOD", "Invalid period", "Use an ordered interval of at most ten years.")
        release = self.repo.get_release(release_id)
        if release is None:
            raise ApiProblem(404, "RELEASE_NOT_FOUND", "Not found", "Approved release was not found.")
        self._release(release)
        method_status = self.repo.indicator_approval_status(
            release_id, indicator_id, method_version)
        if method_status == "not_approved":
            raise ApiProblem(409, "INDICATOR_NOT_APPROVED", "Indicator not approved",
                             "The indicator has no approved values in this release.")
        if method_status == "unknown":
            raise ApiProblem(404, "INDICATOR_METHOD_VERSION_NOT_FOUND", "Not found",
                             "Indicator method version was not found in this release.")
        if not self.repo.has_territory(release_id, territory_id):
            raise ApiProblem(404, "TERRITORY_NOT_FOUND", "Not found", "Territory was not found in this release.")
        if method_status is None and not self.repo.has_indicator(release_id, indicator_id):
            raise ApiProblem(404, "INDICATOR_NOT_FOUND", "Not found", "Indicator was not found in this release.")
        filters = {"release_id": str(release_id), "territory_id": territory_id,
                   "indicator_id": indicator_id, "year_from": year_from, "year_to": year_to,
                   "method_version": method_version, "category_code": category_code,
                   "territorial_role": territorial_role, "period_kind": period_kind, "limit": limit}
        position = self._decode_cursor(cursor, "observations", filters)
        if position is not None:
            if not isinstance(position, list) or len(position) != 3:
                raise ApiProblem(422, "INVALID_CURSOR", "Invalid cursor", "Cursor is invalid or expired.")
            year, position_role, method_position = position
            position = (year, position_role, category_code,
                        method_version if method_version is not None else method_position)
        rows = self.repo.list_observations(release_id, territory_id, indicator_id, year_from, year_to,
                                           method_version, category_code, territorial_role, position, limit)
        more = len(rows) > limit
        rows = rows[:limit]
        data = [self._observation(row) for row in rows]
        next_cursor = None
        if more and rows:
            last = rows[-1]
            next_cursor = self._encode_cursor("observations", filters,
                                                [last[2], last[4],
                                                 None if method_version is not None else last[6]])
        return {"release_id": release_id, "data": data, "page": {"next_cursor": next_cursor, "limit": limit}}

    def _approved_release(self, release_id: UUID):
        row = self.repo.get_release(release_id)
        if row is None:
            raise ApiProblem(404, "RELEASE_NOT_FOUND", "Not found", "Approved release was not found.")
        self._release(row)
        return row

    @staticmethod
    def _validate_pilot_slice(release_row, year: int, category_code: str):
        requested_start, requested_end = date(year, 1, 1), date(year + 1, 1, 1)
        if requested_start < release_row[5] or requested_end > release_row[6]:
            raise ApiProblem(422, "PERIOD_NOT_SUPPORTED", "Period not supported",
                             "The requested year is outside the approved release period.")
        if category_code != "all":
            raise ApiProblem(422, "CATEGORY_NOT_SUPPORTED", "Category not supported",
                             "This pilot serves only the approved total category.")

    @staticmethod
    def _validate_pilot_level(level: str):
        if level != "municipality":
            raise ApiProblem(409, "SCOPE_NOT_APPROVED", "Scope not approved",
                             "This pilot has approved analytical coverage only for municipalities.")

    @staticmethod
    def _validate_pilot_territory(row):
        if row[2] != "municipality" or row[0] not in PILOT:
            raise ApiProblem(409, "SCOPE_NOT_APPROVED", "Scope not approved",
                             "This territory is not part of the approved municipal pilot scope.")

    @staticmethod
    def _territory(row):
        (territory_id, name, level, parent_id, ibge_code, geo_version,
         valid_from, valid_to) = row
        try:
            return Territory.model_validate({
                "id": territory_id, "name": name, "level": level, "parent_id": parent_id,
                "ibge_code": ibge_code, "geo_version": geo_version,
                "valid_from": valid_from, "valid_to": valid_to}).model_dump(mode="json")
        except ValidationError:
            raise ApiProblem(503, "APPROVED_CATALOG_METADATA_INVALID", "Service unavailable",
                             "Approved catalog metadata is invalid.", True) from None

    @staticmethod
    def _definition(row):
        (indicator_id, method_version, title, description, unit, formula, period_kind,
         temporal_basis, territorial_role, aggregation_rule, categories,
         approval_status, limitations) = row
        try:
            return Definition.model_validate({
                "id": indicator_id, "method_version": method_version, "title": title,
                "description": description, "unit": unit, "formula": formula,
                "period_kind": period_kind, "temporal_basis": temporal_basis,
                "territorial_role": territorial_role, "aggregation_rule": aggregation_rule,
                "categories": categories or [], "approval_status": approval_status,
                "limitations": limitations or []}).model_dump(mode="json")
        except ValidationError:
            raise ApiProblem(503, "APPROVED_CATALOG_METADATA_INVALID", "Service unavailable",
                             "Approved catalog metadata is invalid.", True) from None

    def list_territories(self, *, release_id, level, parent_id, search, limit, cursor):
        self._approved_release(release_id)
        filters = {"release_id": str(release_id), "level": level, "parent_id": parent_id,
                   "search": search, "limit": limit}
        position = self._decode_cursor(cursor, "territories", filters)
        after = None if position is None else (position[0],)
        rows = self.repo.list_territories(release_id, level=level, parent_id=parent_id,
                                          search=search, after=after, limit=limit)
        more = len(rows) > limit
        rows = rows[:limit]
        data = [self._territory(row) for row in rows]
        next_cursor = (self._encode_cursor("territories", filters, [rows[-1][0]])
                       if more and rows else None)
        return {"release_id": release_id, "data": data, "page": {"next_cursor": next_cursor, "limit": limit}}

    def get_territory(self, release_id: UUID, territory_id: str):
        self._approved_release(release_id)
        row = self.repo.get_territory(release_id, territory_id)
        if row is None:
            raise ApiProblem(404, "TERRITORY_NOT_FOUND", "Not found", "Territory was not found in this release.")
        return {"release_id": release_id, "data": self._territory(row)}

    def list_indicators(self, *, release_id, limit, cursor):
        self._approved_release(release_id)
        filters = {"release_id": str(release_id), "limit": limit}
        position = self._decode_cursor(cursor, "indicators", filters)
        after = None if position is None else (position[0], position[1])
        rows = self.repo.list_indicators(release_id, after=after, limit=limit)
        more = len(rows) > limit
        rows = rows[:limit]
        data = [self._definition(row) for row in rows]
        next_cursor = (self._encode_cursor("indicators", filters, [rows[-1][0], rows[-1][1]])
                       if more and rows else None)
        return {"release_id": release_id, "data": data, "page": {"next_cursor": next_cursor, "limit": limit}}

    def get_indicator(self, release_id: UUID, indicator_id: str, method_version: str | None):
        self._approved_release(release_id)
        row = self.repo.get_indicator(release_id, indicator_id, method_version)
        if row is None:
            raise ApiProblem(404, "INDICATOR_NOT_FOUND", "Not found", "Indicator was not found in this release.")
        if row[11] != "approved":
            raise ApiProblem(409, "INDICATOR_NOT_APPROVED", "Indicator not approved",
                             "The indicator has no approved definition in this release.")
        return {"release_id": release_id, "data": self._definition(row)}

    def list_sources(self, *, release_id, limit, cursor):
        self._approved_release(release_id)
        filters = {"release_id": str(release_id), "limit": limit}
        position = self._decode_cursor(cursor, "sources", filters)
        after = None if position is None else (position[0],)
        rows = self.repo.list_sources(release_id, after=after, limit=limit)
        more = len(rows) > limit
        rows = rows[:limit]
        data = [{"id": row[0], "agency": row[1], "dataset": row[2], "url": row[3],
                 "attribution": row[4], "terms_status": row[5], "license": row[6],
                 "latest_approved_snapshot": None if row[7] is None else str(row[7])}
                for row in rows]
        try:
            data = [Source.model_validate(item).model_dump(mode="json") for item in data]
        except ValidationError:
            raise ApiProblem(503, "APPROVED_CATALOG_METADATA_INVALID", "Service unavailable",
                             "Approved catalog metadata is invalid.", True) from None
        next_cursor = (self._encode_cursor("sources", filters, [rows[-1][0]])
                       if more and rows else None)
        return {"release_id": release_id, "data": data, "page": {"next_cursor": next_cursor, "limit": limit}}

    def get_observation_detail(self, release_id: UUID, observation_id: UUID):
        self._approved_release(release_id)
        row = self.repo.get_observation_detail(release_id, observation_id)
        if row is None:
            raise ApiProblem(404, "OBSERVATION_NOT_FOUND", "Not found",
                             "Approved observation was not found in this release.")
        return {"release_id": release_id, "data": self._observation(row[1:], observation_id=row[0])}

    @staticmethod
    def _coverage(row):
        expected, eligible, valid, missing, suppressed, scope, policy = row
        fraction = None if expected == 0 else format(Decimal(valid) / Decimal(expected), "f")
        return {"expected": expected, "eligible": eligible, "valid": valid,
                "missing": missing, "suppressed": suppressed, "scope": scope,
                "policy": policy, "fraction_of_expected": fraction}

    @staticmethod
    def _annual_period(year: int, temporal_basis: str):
        return {"kind": "year", "start": date(year, 1, 1),
                "end_exclusive": date(year + 1, 1, 1), "temporal_basis": temporal_basis}

    def territory_profile(self, release_id: UUID, territory_id: str, year: int):
        release_row = self._approved_release(release_id)
        self._validate_pilot_slice(release_row, year, "all")
        territory_row = self.repo.get_territory(release_id, territory_id)
        if territory_row is None:
            raise ApiProblem(404, "TERRITORY_NOT_FOUND", "Not found",
                             "Territory was not found in this release.")
        self._validate_pilot_territory(territory_row)
        definitions = self.repo.indicator_definitions(release_id)
        approved = {row[0] for row in definitions if row[11] == "approved"}
        unapproved = sorted({row[0] for row in definitions if row[11] != "approved" and row[0] not in approved})
        observations = []
        for row in self.repo.list_profile_observations(release_id, territory_id, year):
            coverage = self._coverage(row[16:23]) if row[16] is not None else None
            observations.append(self._observation(row[:16], coverage=coverage))
        return {"release_id": release_id, "data": {
            "territory": self._territory(territory_row), "observations": observations,
            "unapproved_indicator_ids": unapproved}}

    def _comparison_definition(self, release_id: UUID, indicator_id: str,
                               method_version: str | None):
        definitions = self.repo.indicator_definitions(release_id, indicator_id)
        if not definitions:
            raise ApiProblem(409, "INDICATOR_NOT_APPROVED", "Indicator not approved",
                             "The indicator has no approved definition in this release.")
        if method_version is not None:
            matches = [row for row in definitions if row[1] == method_version]
            if not matches:
                raise ApiProblem(404, "INDICATOR_METHOD_VERSION_NOT_FOUND", "Not found",
                                 "Indicator method version was not found in this release.")
            if matches[0][11] != "approved":
                raise ApiProblem(409, "INDICATOR_NOT_APPROVED", "Indicator not approved",
                                 "The requested indicator method is not approved in this release.")
            return matches[0]
        approved = [row for row in definitions if row[11] == "approved"]
        if not approved:
            raise ApiProblem(409, "INDICATOR_NOT_APPROVED", "Indicator not approved",
                             "The indicator has no approved definition in this release.")
        if len(approved) != 1:
            raise ApiProblem(409, "METHOD_VERSION_REQUIRED", "Method version required",
                             "Select one approved method version for this release.")
        return approved[0]

    @staticmethod
    def _validate_annual_period(period_kind: str, month: int | None, bimester: int | None):
        if period_kind != "year" or month is not None or bimester is not None:
            raise ApiProblem(422, "PERIOD_NOT_SUPPORTED", "Period not supported",
                             "This release contains annual observations only.")

    @staticmethod
    def _missing_comparison_item(territory_id: str, indicator_id: str, method_version: str,
                                 year: int, territorial_role: str, category_code: str,
                                 unit: str, temporal_basis: str):
        return {"id": None, "territory_id": territory_id, "indicator_id": indicator_id,
                "method_version": method_version,
                "period": ServingService._annual_period(year, temporal_basis),
                "territorial_role": territorial_role, "category_code": category_code,
                "unit": unit, "value": None, "numerator": None, "denominator": None,
                "status": "missing", "reason_code": "NO_APPROVED_OBSERVATION",
                "reference_date": None, "coverage": None, "evidence": [],
                "limitations": ["No approved observation exists for this territory and period in this release."]}

    def compare_territories(self, *, release_id: UUID, territory_ids: list[str],
                            indicator_id: str, method_version: str | None, year: int,
                            period_kind: str, month: int | None, bimester: int | None,
                            category_code: str, territorial_role: str | None):
        release_row = self._approved_release(release_id)
        if not 2 <= len(territory_ids) <= 4:
            raise ApiProblem(422, "TERRITORY_COUNT_INVALID", "Invalid territory count",
                             "Compare between two and four territories.")
        if len(set(territory_ids)) != len(territory_ids):
            raise ApiProblem(422, "DUPLICATE_TERRITORY", "Duplicate territory",
                             "Each territory may appear only once in a comparison.")
        self._validate_annual_period(period_kind, month, bimester)
        definition = self._comparison_definition(release_id, indicator_id, method_version)
        self._validate_pilot_slice(release_row, year, category_code)
        if territorial_role is not None and territorial_role != definition[8]:
            raise ApiProblem(409, "INCOMPATIBLE_SCOPE", "Incompatible scope",
                             "Territorial role does not match the approved indicator definition.")
        territories = self.repo.list_territories_by_ids(release_id, territory_ids)
        territory_by_id = {row[0]: row for row in territories}
        unknown = [item for item in territory_ids if item not in territory_by_id]
        if unknown:
            raise ApiProblem(404, "TERRITORY_NOT_FOUND", "Not found",
                             "One or more territories were not found in this release.")
        for territory_row in territory_by_id.values():
            self._validate_pilot_territory(territory_row)
        coverage_rows = self.repo.release_coverage(release_id, indicator_id, year)
        if not coverage_rows or coverage_rows[0][5] != "two_municipality_pilot":
            raise ApiProblem(409, "ANALYTICAL_SCOPE_UNAVAILABLE", "Scope unavailable",
                             "No approved coverage exists for the pilot analytical scope.")
        if len(coverage_rows) != 1:
            raise ApiProblem(503, "APPROVED_COVERAGE_AMBIGUOUS", "Service unavailable",
                             "Approved coverage is ambiguous.", True)
        rows = self.repo.list_comparison_observations(
            release_id, territory_ids, indicator_id, year, definition[1], category_code, definition[8])
        observation_by_territory = {}
        for row in rows:
            if row[1] in observation_by_territory:
                raise ApiProblem(503, "APPROVED_OBSERVATION_DUPLICATE", "Service unavailable",
                                 "Approved observation identity is inconsistent.", True)
            observation_by_territory[row[1]] = row
        items = []
        for territory_id in territory_ids:
            row = observation_by_territory.get(territory_id)
            if row is None:
                items.append(self._missing_comparison_item(
                    territory_id, indicator_id, definition[1], year, definition[8], category_code,
                    definition[4] or "", definition[7] or ""))
            else:
                coverage = (self._coverage(row[16:23])
                            if len(row) >= 23 and row[16] is not None else None)
                items.append(self._observation(row[:16], coverage=coverage))
        method_keys = {(item["method_version"], item["territorial_role"], item["category_code"],
                        item["period"]["kind"], item["period"]["temporal_basis"], item["unit"])
                       for item in items if item["id"] is not None}
        not_comparable = len(method_keys) > 1
        insufficient = any(item["id"] is None or item["status"] != "observed"
                           or item["value"] is None for item in items)
        comparability = ("not_comparable" if not_comparable else
                         "insufficient_data" if insufficient else "comparable")
        differences = []
        if comparability == "comparable":
            reference = Decimal(items[0]["value"])
            for item in items[1:]:
                value = Decimal(item["value"])
                absolute = value - reference
                if reference == 0:
                    differences.append({"territory_id": item["territory_id"],
                        "reference_territory_id": items[0]["territory_id"],
                        "absolute_difference": format(absolute, "f"), "percent_difference": None,
                        "status": "division_by_zero", "reason_code": "REFERENCE_VALUE_ZERO"})
                else:
                    differences.append({"territory_id": item["territory_id"],
                        "reference_territory_id": items[0]["territory_id"],
                        "absolute_difference": format(absolute, "f"),
                        "percent_difference": format((absolute / reference) * Decimal(100), "f"),
                        "status": "calculated", "reason_code": None})
        limitations = ["A comparação descreve somente este indicador, método, período e release; não avalia a qualidade geral da saúde."]
        if comparability == "insufficient_data":
            limitations.append("Há território sem observação aprovada publicável para o recorte solicitado.")
        if comparability == "not_comparable":
            limitations.append("O recorte solicitado não é metodologicamente compatível entre todos os territórios.")
        if comparability == "insufficient_data":
            missing_count = sum(item["id"] is None for item in items)
            if missing_count > coverage_rows[0][3]:
                raise ApiProblem(503, "APPROVED_COVERAGE_INVALID", "Service unavailable",
                                 "Missing observations exceed the approved coverage count.", True)
        return {"release_id": release_id, "data": {"items": items,
                "comparability": comparability, "limitations": limitations,
                "differences": differences}}

    def rank_territories(self, *, release_id: UUID, indicator_id: str,
                         method_version: str | None, year: int, period_kind: str,
                         month: int | None, bimester: int | None, category_code: str,
                         territorial_role: str | None, scope_id: str, level: str,
                         direction: str, limit: int):
        release_row = self._approved_release(release_id)
        self._validate_pilot_slice(release_row, year, category_code)
        self._validate_pilot_level(level)
        self._validate_annual_period(period_kind, month, bimester)
        definition = self._comparison_definition(release_id, indicator_id, method_version)
        if territorial_role is not None and territorial_role != definition[8]:
            raise ApiProblem(409, "INCOMPATIBLE_SCOPE", "Incompatible scope",
                             "Territorial role does not match the approved indicator definition.")
        coverage_rows = self.repo.release_coverage(release_id, indicator_id, year, scope_id)
        if not coverage_rows:
            raise ApiProblem(409, "RANKING_COVERAGE_UNAVAILABLE", "Coverage unavailable",
                             "No approved coverage record matches this release and scope.")
        coverage_row = coverage_rows[0]
        if len(coverage_rows) != 1:
            raise ApiProblem(503, "APPROVED_COVERAGE_AMBIGUOUS", "Service unavailable",
                             "Approved coverage is ambiguous.", True)
        expected, eligible, valid, missing, suppressed, scope, policy = coverage_row
        rows = self.repo.list_ranking_observations(
            release_id, indicator_id, definition[1], year, category_code, definition[8], scope, level)
        rankable = [row for row in rows if row[10] == "observed" and row[7] is not None]
        if len(rankable) > expected:
            raise ApiProblem(503, "APPROVED_COVERAGE_INVALID", "Service unavailable",
                             "Published observations exceed the approved coverage denominator.", True)
        if expected <= 0 or Decimal(len(rankable)) / Decimal(expected) < Decimal("0.95"):
            raise ApiProblem(409, "INSUFFICIENT_COVERAGE", "Insufficient coverage",
                             "The requested ranking scope does not meet the approved coverage gate.")
        if len(rankable) != valid:
            raise ApiProblem(503, "APPROVED_COVERAGE_INVALID", "Service unavailable",
                             "Published observations do not match approved coverage.", True)
        rankable.sort(key=lambda row: (Decimal(row[7]) if direction == "asc" else -Decimal(row[7]), row[1]))
        items = []
        previous_value = None
        current_rank = 0
        for index, row in enumerate(rankable, start=1):
            value = Decimal(row[7])
            if previous_value is None or value != previous_value:
                current_rank = index
            previous_value = value
            coverage = self._coverage(coverage_row)
            items.append({"rank": current_rank,
                          "observation": self._observation(row[:16], coverage=coverage)})
        fraction = format(Decimal(len(rankable)) / Decimal(expected), "f")
        coverage_data = {"expected": expected, "eligible": eligible, "valid": valid,
                         "missing": missing, "suppressed": suppressed, "scope": scope,
                         "policy": policy, "fraction_of_expected": fraction}
        return {"release_id": release_id, "data": {"items": items[:limit],
                "coverage": coverage_data, "tie_policy": "competition",
                "excluded_count": expected - len(rankable)}}

    def get_map(self, *, release_id: UUID, indicator_id: str,
                method_version: str | None, year: int, period_kind: str,
                month: int | None, bimester: int | None, category_code: str,
                territorial_role: str | None, scope_id: str, level: str):
        release_row = self._approved_release(release_id)
        self._validate_pilot_slice(release_row, year, category_code)
        self._validate_pilot_level(level)
        self._validate_annual_period(period_kind, month, bimester)
        definition = self._comparison_definition(release_id, indicator_id, method_version)
        if territorial_role is not None and territorial_role != definition[8]:
            raise ApiProblem(409, "INCOMPATIBLE_SCOPE", "Incompatible scope",
                             "Territorial role does not match the approved indicator definition.")
        if scope_id != "two_municipality_pilot":
            raise ApiProblem(409, "SCOPE_NOT_APPROVED", "Scope not approved",
                             "This pilot map serves only the approved two-municipality scope.")
        coverage_rows = self.repo.release_coverage(release_id, indicator_id, year, scope_id)
        if not coverage_rows:
            raise ApiProblem(404, "SCOPE_NOT_FOUND", "Not found",
                             "Coverage scope was not found in this release.")
        geo_version = release_row[2]
        if re.fullmatch(re.escape(GEO_VERSION_PREFIX) + r"-[0-9a-f]{16}", geo_version) is None:
            raise ApiProblem(409, "GEOMETRY_UNAVAILABLE", "Geometry unavailable",
                             "This release uses a geography version without a public artifact route.")
        if not self.repo.geography_capability_available():
            raise ApiProblem(409, "GEOMETRY_UNAVAILABLE", "Geometry unavailable",
                             "This database has no approved geography capability for this release.")
        geography = self.repo.get_geography_version(geo_version)
        if geography is None:
            raise ApiProblem(409, "GEOMETRY_UNAVAILABLE", "Geometry unavailable",
                             "This release has no approved matching geography version.")
        if len(coverage_rows) != 1:
            raise ApiProblem(503, "APPROVED_COVERAGE_AMBIGUOUS", "Service unavailable",
                             "Approved coverage is ambiguous.", True)
        pilot_ids = tuple(sorted(PILOT))
        try:
            _, geometry_sha, geometry_ids = self.geography_feature_collection(
                geo_version, "municipality", None, "low", list(pilot_ids))
        except ApiProblem as exc:
            if exc.code == "GEOGRAPHY_TERRITORY_NOT_FOUND":
                raise ApiProblem(409, "GEOMETRY_UNAVAILABLE", "Geometry unavailable",
                                 "The approved geography does not contain all pilot territories.") from None
            raise
        if set(geometry_ids) != PILOT:
            raise ApiProblem(409, "GEOMETRY_UNAVAILABLE", "Geometry unavailable",
                             "The approved geography does not contain all pilot territories.")
        rows = self.repo.list_map_observations(
            release_id, indicator_id, definition[1], year, category_code,
            definition[8], scope_id, "municipality")
        cells = []
        seen = set()
        for row in rows:
            observation_id = row[0]
            observation = self._observation(row[1:], observation_id=observation_id)
            if observation["territory_id"] not in PILOT:
                raise ApiProblem(503, "APPROVED_MAP_SCOPE_INVALID", "Service unavailable",
                                 "Published map observations exceed the approved pilot scope.", True)
            if observation["territory_id"] in seen:
                raise ApiProblem(503, "APPROVED_OBSERVATION_DUPLICATE", "Service unavailable",
                                 "Approved observation identity is inconsistent.", True)
            seen.add(observation["territory_id"])
            cells.append({"territory_id": observation["territory_id"],
                          "value": observation["value"] if observation["status"] == "observed" else None,
                          "status": observation["status"], "reason_code": observation["reason_code"],
                          "observation_id": observation_id})
        if len(cells) > 6000:
            raise ApiProblem(503, "MAP_CELL_LIMIT_EXCEEDED", "Service unavailable",
                             "The approved map exceeds the supported cell limit.", False)
        if (len(cells) > coverage_rows[0][0]
                or sum(cell["status"] == "observed" for cell in cells) != coverage_rows[0][2]):
            raise ApiProblem(503, "APPROVED_COVERAGE_INVALID", "Service unavailable",
                             "Published map cells do not match approved coverage.", True)
        return {"release_id": release_id, "data": {
            "definition": self._definition(definition),
            "period": self._annual_period(year, definition[7]),
            "coverage": self._coverage(coverage_rows[0]),
            "geometry": {"geo_version": geo_version, "format": "geojson",
                         "url": (f"/v1/geographies/{geo_version}/features?level=municipality"
                                 f"&simplification=low&territory_ids={pilot_ids[0]}"
                                 f"&territory_ids={pilot_ids[1]}"),
                         "sha256": geometry_sha, "join_key": "territory_id", "level": "municipality"},
            "cells": cells}}

    @staticmethod
    def _observation(row, observation_id=None, coverage=None):
        (release_id, territory_id, year, indicator_id, territorial_role, category_code,
         method_version, value, numerator, denominator, status, reason_code,
         reference_date, unit, temporal_basis, evidence) = row
        if (len(method_version) > 100 or len(category_code) > 64
                or unit is None or temporal_basis is None
                or territorial_role not in {"resident", "service_location", "declaring_entity", "neutral"}):
            raise ApiProblem(503, "APPROVED_OBSERVATION_METADATA_INVALID", "Service unavailable",
                             "Approved observation metadata is invalid.", True)
        value = None if value is None else format(Decimal(value), "f")
        if status == "observed" and not evidence:
            raise ApiProblem(503, "APPROVED_EVIDENCE_MISSING", "Service unavailable",
                             "Approved observation metadata is incomplete.", True)
        try:
            evidence = [Evidence.model_validate(item) for item in (evidence or [])]
        except (ValidationError, TypeError):
            raise ApiProblem(503, "APPROVED_EVIDENCE_INVALID", "Service unavailable",
                             "Approved observation metadata is invalid.", True) from None
        stable_id = (str(observation_id) if observation_id is not None else
                     str(uuid5(NAMESPACE_URL, ":".join(map(str, [release_id,territory_id,year,indicator_id,territorial_role,category_code,method_version])))))
        return {"id": stable_id,
                "territory_id": territory_id, "indicator_id": indicator_id,
                "method_version": method_version,
                "period": {"kind": "year", "start": date(year, 1, 1),
                           "end_exclusive": date(year + 1, 1, 1), "temporal_basis": temporal_basis},
                "territorial_role": territorial_role, "category_code": category_code,
                "unit": unit, "value": value,
                "numerator": None if numerator is None else format(Decimal(numerator), "f"),
                "denominator": None if denominator is None else format(Decimal(denominator), "f"),
                "status": status, "reason_code": reason_code, "reference_date": reference_date,
                "coverage": coverage, "evidence": evidence or [], "limitations": []}
