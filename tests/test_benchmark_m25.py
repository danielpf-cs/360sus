import json
import hashlib
import sys
import tempfile
from types import SimpleNamespace
import unittest
from pathlib import Path
from unittest.mock import patch

from scripts.benchmark_m25_geospatial import (api_benchmark, postgis_query_benchmark,
                                               main, validate_map_geometry_pair,
                                               validate_response)


GEO_VERSION = "ibge-mmd-2024-0123456789abcdef"
RELEASE_ID = "00000000-0000-0000-0000-000000000001"


def response(endpoint, payload, content_type=None, status=200):
    if content_type is None:
        content_type = "application/geo+json" if endpoint == "features" else "application/json"
    return validate_response(endpoint, status, content_type,
                             json.dumps(payload).encode(), GEO_VERSION, RELEASE_ID)


class BenchmarkValidationTests(unittest.TestCase):
    def test_empty_geojson_is_failure_even_when_http_200(self):
        ok, error, _, count = response("features", {"type": "FeatureCollection", "features": []})
        self.assertFalse(ok)
        self.assertEqual(error, "feature_collection_empty_or_invalid")
        self.assertEqual(count, 0)

    def test_nonempty_geojson_requires_distinct_identity_and_geometry(self):
        good_feature = {"type": "Feature", "id": "5208707",
                        "properties": {"territory_id": "5208707"},
                        "geometry": {"type": "MultiPolygon", "coordinates": [[[[0, 0], [1, 0], [0, 1], [0, 0]]]]}}
        uberlandia = {**good_feature, "id": "3170206",
                      "properties": {"territory_id": "3170206"}}
        ok, *_ = response("features", {"type": "FeatureCollection", "features": [good_feature, uberlandia]})
        self.assertTrue(ok)
        duplicate = [good_feature, good_feature]
        ok, error, *_ = response("features", {"type": "FeatureCollection", "features": duplicate})
        self.assertFalse(ok)
        self.assertEqual(error, "feature_identity_or_geometry_invalid")

    def test_territories_and_features_require_both_pilot_municipalities(self):
        territories = {"geo_version": GEO_VERSION, "data": [
            {"id": "5208707", "level": "municipality"},
            {"id": "3170206", "level": "municipality"}]}
        self.assertTrue(response("territories", territories)[0])
        territories["data"].pop()
        ok, error, *_ = response("territories", territories)
        self.assertFalse(ok)
        self.assertEqual(error, "territory_identity_invalid")

    def test_http_status_content_type_and_version_are_validated(self):
        ok, error, *_ = response("versions", {"data": [{"geo_version": GEO_VERSION}]}, status=503)
        self.assertFalse(ok)
        self.assertEqual(error, "http_status_503")
        ok, error, *_ = response("versions", {"data": [{"geo_version": GEO_VERSION}]},
                                 content_type="text/plain")
        self.assertFalse(ok)
        self.assertEqual(error, "content_type_mismatch")
        ok, error, *_ = response("versions", {"data": [{"geo_version": "other"}]})
        self.assertFalse(ok)
        self.assertEqual(error, "version_missing_from_catalog")

    def test_map_requires_matching_release_version_and_synthetic_pilot_cells(self):
        manifest = {"geo_version": GEO_VERSION, "level": "municipality",
                    "url": (f"/v1/geographies/{GEO_VERSION}/features?level=municipality"
                            "&simplification=low&territory_ids=3170206&territory_ids=5208707"),
                    "sha256": "a" * 64}
        payload = {"release_id": RELEASE_ID, "data": {"geometry": manifest,
                   "cells": [{"territory_id": "5208707", "status": "observed"},
                             {"territory_id": "3170206", "status": "observed"}]}}
        ok, *_ = response("maps", payload)
        self.assertTrue(ok)
        payload["release_id"] = "00000000-0000-0000-0000-000000000002"
        ok, error, *_ = response("maps", payload)
        self.assertFalse(ok)
        self.assertEqual(error, "map_fixture_or_manifest_invalid")

    def test_benchmark_requires_each_endpoint_and_counts_validation_errors(self):
        with self.assertRaisesRegex(ValueError, "at least one request"):
            api_benchmark("http://synthetic.invalid", GEO_VERSION, RELEASE_ID, 3, 1, 1)

    def test_benchmark_cli_returns_failure_when_http_requests_fail_validation(self):
        with tempfile.TemporaryDirectory() as tmp:
            output = Path(tmp) / "benchmark.json"
            args = ["benchmark", "--api-url", "http://synthetic.invalid",
                    "--geo-version", GEO_VERSION, "--release-id", RELEASE_ID,
                    "--requests", "4", "--output", str(output)]
            failed_api = {"measurements": {"overall": {"error_count": 4},
                                           "per_endpoint": {name: {"request_count": 1}
                                                             for name in ("versions", "territories", "features", "maps")}}}
            with patch.object(sys, "argv", args), \
                    patch("scripts.benchmark_m25_geospatial.api_benchmark", return_value=failed_api):
                self.assertEqual(main(), 1)
            self.assertFalse(json.loads(output.read_text())["ok"])

    def test_api_benchmark_marks_all_http_200_empty_fixtures_as_errors(self):
        def empty_request(url, timeout, endpoint, geo_version, release_id):
            body = (b'{"type":"FeatureCollection","features":[]}' if endpoint == "features"
                    else b'{"data":[]}')
            content_type = "application/geo+json" if endpoint == "features" else "application/json"
            ok, error, _, count = validate_response(endpoint, 200, content_type, body,
                                                    geo_version, release_id)
            return {"ok": ok, "status": 200, "latency_ms": 1.0, "wire_bytes": len(body),
                    "decoded_bytes": len(body), "error": error, "item_count": count,
                    "started_at": 1.0, "completed_at": 2.0}
        with patch("scripts.benchmark_m25_geospatial.request_one", side_effect=empty_request):
            result = api_benchmark("http://synthetic.invalid", GEO_VERSION, RELEASE_ID, 4, 1, 1)
        self.assertEqual(result["measurements"]["overall"]["error_count"], 4)
        self.assertEqual(set(result["measurements"]["per_endpoint"]),
                         {"versions", "territories", "features", "maps"})

    def test_postgis_zero_fixture_is_not_reported_as_success(self):
        class Result:
            def fetchall(self):
                return []
        class Connection:
            def __enter__(self): return self
            def __exit__(self, *args): return False
            def execute(self, *args): return Result()
        psycopg = SimpleNamespace(connect=lambda *args, **kwargs: Connection())
        with patch.dict(sys.modules, {"psycopg": psycopg}):
            result = postgis_query_benchmark("postgresql://synthetic", GEO_VERSION, 1)
        self.assertEqual(result["measurements"]["error_count"], 1)
        self.assertFalse(result["measurements"]["fixture_consistent_nonempty"])

    def test_postgis_fixture_requires_both_pilot_ids_valid_hashes_and_geometries(self):
        class Result:
            def fetchall(self):
                return [("5208707", "a" * 64, True, True, 4326),
                        ("3170206", "b" * 64, True, True, 4326)]
        class Connection:
            def __enter__(self): return self
            def __exit__(self, *args): return False
            def execute(self, *args): return Result()
        psycopg = SimpleNamespace(connect=lambda *args, **kwargs: Connection())
        with patch.dict(sys.modules, {"psycopg": psycopg}):
            result = postgis_query_benchmark("postgresql://synthetic", GEO_VERSION, 1)
        self.assertEqual(result["measurements"]["error_count"], 0)
        self.assertEqual(result["measurements"]["feature_count_per_query"], 2)

    def test_map_hash_and_cell_join_must_match_the_geojson_response(self):
        body = json.dumps({"type": "FeatureCollection", "features": [
            {"id": "5208707"}, {"id": "3170206"}]}).encode()
        payload = {"data": {"geometry": {"sha256": hashlib.sha256(body).hexdigest()},
                            "cells": [{"territory_id": "5208707"},
                                      {"territory_id": "3170206"}]}}
        self.assertIsNone(validate_map_geometry_pair(payload, body))
        payload["data"]["geometry"]["sha256"] = "0" * 64
        self.assertEqual(validate_map_geometry_pair(payload, body), "map_geometry_hash_mismatch")
        payload["data"]["geometry"]["sha256"] = hashlib.sha256(body).hexdigest()
        payload["data"]["cells"] = [{"territory_id": "3170206"}]
        self.assertEqual(validate_map_geometry_pair(payload, body), "map_cell_geometry_join_mismatch")


if __name__ == "__main__":
    unittest.main()
