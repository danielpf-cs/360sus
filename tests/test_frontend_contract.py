"""Keep the territorial frontend adapters aligned with FastAPI's generated OpenAPI schema."""
import sys
from pathlib import Path
import unittest

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "src"))
from sus360.api import app


class FrontendApiContractTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.spec = app.openapi()

    def test_frontend_routes_are_present_with_required_query_parameters(self):
        expected = {
            "/v1/releases": {"limit"},
            "/v1/geographies": set(),
            "/v1/geographies/{geo_version}/territories": {"level", "parent_id"},
            "/v1/geographies/{geo_version}/features": {"level", "simplification", "parent_id"},
            "/v1/indicators": {"release_id", "limit"},
            "/v1/observations": {"release_id", "territory_id", "indicator_id", "year_from", "year_to", "method_version", "category_code", "period_kind", "limit"},
            "/v1/sources": {"release_id", "limit"},
            "/v1/territories/{territory_id}": {"release_id"},
            "/v1/territories/{territory_id}/profile": {"release_id", "year"},
            "/v1/maps": {"release_id", "indicator_id", "year", "scope_id", "level"},
        }
        for path, parameters in expected.items():
            with self.subTest(path=path):
                operation = self.spec["paths"][path]["get"]
                actual = {item["name"] for item in operation.get("parameters", [])}
                self.assertTrue(parameters <= actual)

    def test_geography_feature_response_is_geojson(self):
        response = self.spec["paths"]["/v1/geographies/{geo_version}/features"]["get"]["responses"]["200"]
        self.assertIn("application/geo+json", response["content"])

    def test_map_profile_and_release_contract_schemas_exist(self):
        schemas = self.spec["components"]["schemas"]
        for name in ("ReleaseList", "DefinitionList", "Profile", "Map", "GeographyVersionList", "GeographyTerritoryList"):
            with self.subTest(schema=name):
                self.assertIn(name, schemas)
        map_schema = schemas["Map"]["properties"]["data"]["$ref"].rsplit("/", 1)[-1]
        map_data = schemas[map_schema]["properties"]
        self.assertTrue({"definition", "geometry", "cells", "coverage"} <= set(map_data))
        geometry_schema = map_data["geometry"]["$ref"].rsplit("/", 1)[-1]
        self.assertTrue({"geo_version", "url", "sha256", "join_key"} <= set(schemas[geometry_schema]["properties"]))

    def test_profile_catalog_and_historical_series_fields_match_runtime_openapi(self):
        schemas = self.spec["components"]["schemas"]
        definition = schemas["Definition"]["properties"]
        self.assertTrue({"period_kind", "categories", "formula", "aggregation_rule", "limitations", "unit", "approval_status"} <= set(definition))
        observation = schemas["Observation"]["properties"]
        self.assertTrue({"period", "category_code", "value", "status", "reason_code", "unit", "evidence", "limitations"} <= set(observation))
        source = schemas["Source"]["properties"]
        self.assertTrue({"agency", "dataset", "url", "attribution", "license", "terms_status"} <= set(source))
        self.assertIn("observations", schemas["ProfileData"]["properties"])


if __name__ == "__main__":
    unittest.main()
