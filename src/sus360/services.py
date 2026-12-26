"""Domain policy for release selection, pagination and public observations."""
from __future__ import annotations

import base64
from datetime import date
from decimal import Decimal
import hashlib
import hmac
import json
import os
import re
import secrets
from typing import Any
from uuid import UUID, uuid5, NAMESPACE_URL
from pydantic import ValidationError

from .exceptions import ApiProblem
from .repositories import ServingRepository
from .schemas import Evidence


class ServingService:
    def __init__(self, repo: ServingRepository):
        self.repo = repo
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
        if not self.repo.has_territory(release_id, territory_id):
            raise ApiProblem(404, "TERRITORY_NOT_FOUND", "Not found", "Territory was not found in this release.")
        if not self.repo.has_indicator(release_id, indicator_id):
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

    @staticmethod
    def _observation(row):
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
        return {"id": str(uuid5(NAMESPACE_URL, ":".join(map(str, [release_id,territory_id,year,indicator_id,territorial_role,category_code,method_version])))),
                "territory_id": territory_id, "indicator_id": indicator_id,
                "method_version": method_version,
                "period": {"kind": "year", "start": date(year, 1, 1),
                           "end_exclusive": date(year + 1, 1, 1), "temporal_basis": temporal_basis},
                "territorial_role": territorial_role, "category_code": category_code,
                "unit": unit, "value": value,
                "numerator": None if numerator is None else format(Decimal(numerator), "f"),
                "denominator": None if denominator is None else format(Decimal(denominator), "f"),
                "status": status, "reason_code": reason_code, "reference_date": reference_date,
                "coverage": None, "evidence": evidence or [], "limitations": []}
