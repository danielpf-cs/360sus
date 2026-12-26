from datetime import date, datetime, timezone
from decimal import Decimal
import unittest
from uuid import UUID

from sus360.api import app
from sus360.database import DatabaseUnavailable, ReadPool
from sus360.exceptions import ApiProblem
from sus360.repositories import ServingRepository
from sus360.services import ServingService


RID = UUID("00000000-0000-4000-8000-000000000001")


class FakeRepository:
    def __init__(self):
        self.releases = [(RID, datetime(2026, 1, 2, tzinfo=timezone.utc), "g1", "1",
                          "a" * 64, date(2024, 1, 1), date(2025, 1, 1), True)]
        self.calls = []

    def current_release_id(self):
        return RID

    def list_releases(self, limit, before):
        self.calls.append(("releases", limit, before))
        return self.releases

    def get_release(self, release_id):
        return self.releases[0][:7] if release_id == RID else None

    def has_release(self, release_id):
        return release_id == RID

    def has_territory(self, release_id, territory_id):
        return territory_id == "5208707"

    def has_indicator(self, release_id, indicator_id):
        return indicator_id == "I07"

    def list_observations(self, *args):
        self.calls.append(("observations", args))
        return [(RID, "5208707", 2024, "I07", "service_location", "all", "m1",
                 Decimal("0.12345678"), Decimal("0"), Decimal("1000"), "observed", None,
                 date(2024, 12, 31), "leitos/1000", "december_stock",
                 [{"snapshot_id": "00000000-0000-4000-8000-000000000002", "agency": "fixture",
                   "dataset": "fixture", "url": "https://example.invalid/fixture", "sha256": "e"*64,
                   "acquired_at": "2026-01-01T00:00:00Z", "input_role": "fixture",
                   "source_partition": "fixture", "transform_version": "fixture", "query_sha256": "f"*64}])]


class ApiServiceTests(unittest.TestCase):
    def setUp(self):
        self.repo = FakeRepository()
        self.service = ServingService(self.repo)

    def test_empty_and_approved_release_contract(self):
        response = self.service.list_releases(50, None)
        self.assertEqual(response["current_release_id"], RID)
        self.assertEqual(response["data"][0]["manifest_sha256"], "a" * 64)

    def test_unapproved_or_unknown_release_is_not_found(self):
        with self.assertRaises(ApiProblem) as caught:
            self.service.get_release(UUID(int=9))
        self.assertEqual(caught.exception.status, 404)

    def test_unknown_territory_and_indicator_return_404(self):
        base = dict(release_id=RID, year_from=2024, year_to=2024, method_version=None,
                    category_code="all", territorial_role=None, period_kind="year", limit=50, cursor=None)
        for territory, indicator, code in [("9999999", "I07", "TERRITORY_NOT_FOUND"),
                                           ("5208707", "I06", "INDICATOR_NOT_FOUND")]:
            with self.subTest(code=code), self.assertRaises(ApiProblem) as caught:
                self.service.list_observations(**base, territory_id=territory, indicator_id=indicator)
            self.assertEqual(caught.exception.code, code)

    def test_observation_zero_and_decimal_precision(self):
        result = self.service.list_observations(
            release_id=RID, territory_id="5208707", indicator_id="I07", year_from=2024,
            year_to=2024, method_version=None, category_code="all", territorial_role=None,
            period_kind="year", limit=50, cursor=None)
        row = result["data"][0]
        self.assertEqual(row["value"], "0.12345678")
        self.assertEqual(row["numerator"], "0")
        self.assertEqual(row["denominator"], "1000")
        self.assertEqual(row["status"], "observed")
        from sus360.schemas import Observation
        self.assertEqual(Observation.model_validate(row).value, "0.12345678")

    def test_missing_value_stays_null_and_zero_is_not_inferred(self):
        self.repo.list_observations = lambda *args: [(RID, "5208707", 2023, "I07",
            "service_location", "all", "m1", None, None, None, "missing", "SOURCE_MISSING",
            None, "leitos/1000", "december_stock", [])]
        result = self.service.list_observations(
            release_id=RID, territory_id="5208707", indicator_id="I07", year_from=2023,
            year_to=2023, method_version=None, category_code="all", territorial_role=None,
            period_kind="year", limit=50, cursor=None)
        self.assertIsNone(result["data"][0]["value"])
        self.assertEqual(result["data"][0]["status"], "missing")
        from sus360.schemas import Observation
        Observation.model_validate(result["data"][0])

    def test_invalid_period_rejected(self):
        with self.assertRaises(ApiProblem):
            self.service.list_observations(
                release_id=RID, territory_id="5208707", indicator_id="I07", year_from=2025,
                year_to=2024, method_version=None, category_code="all", territorial_role=None,
                period_kind="year", limit=50, cursor=None)

    def test_sql_injection_remains_a_bound_parameter(self):
        malicious = "5208707' OR 1=1 --"
        self.repo.has_territory = lambda release_id, territory_id: True
        self.service.list_observations(
            release_id=RID, territory_id=malicious, indicator_id="I07", year_from=2024,
            year_to=2024, method_version=None, category_code="all", territorial_role=None,
            period_kind="year", limit=50, cursor=None)
        self.assertEqual(self.repo.calls[-1][1][1], malicious)

    def test_repository_binds_user_values_instead_of_interpolating_sql(self):
        class Connection:
            def execute(self, query, params):
                self.query, self.params = query, params
                return self
            def fetchall(self):
                return []
        class Pool:
            def __init__(self): self.conn = Connection()
            def connection(self):
                from contextlib import contextmanager
                @contextmanager
                def lease(): yield self.conn
                return lease()
        pool = Pool()
        attack = "5208707' OR 1=1 --"
        ServingRepository(pool).list_observations(RID, attack, "I07", 2024, 2024,
                                                  None, "all", None, None, 50)
        self.assertNotIn(attack, pool.conn.query)
        self.assertIn(attack, pool.conn.params)

    def test_connection_failure_is_sanitized(self):
        from unittest.mock import patch
        import psycopg
        pool = ReadPool("postgresql://invalid", connect_timeout=1)
        with patch("sus360.database.psycopg.connect", side_effect=psycopg.OperationalError("secret detail")):
            with self.assertRaises(DatabaseUnavailable) as caught:
                with pool.connection():
                    pass
        self.assertNotIn("secret detail", str(caught.exception))

    def test_pool_acquisition_timeout_is_bounded(self):
        from unittest.mock import patch
        class Connection:
            closed = False
            def rollback(self): pass
            def close(self): self.closed = True
        pool = ReadPool("postgresql://fixture", maximum=1, acquire_timeout=0.1)
        with patch("sus360.database.psycopg.connect", return_value=Connection()):
            with pool.connection():
                with self.assertRaises(DatabaseUnavailable):
                    with pool.connection():
                        pass
        pool.close()

    def test_openapi_contract_contains_implemented_routes_and_problem_errors(self):
        spec = app.openapi()
        self.assertIn("/v1/releases", spec["paths"])
        self.assertIn("/v1/releases/{release_id}", spec["paths"])
        self.assertIn("/v1/observations", spec["paths"])
        self.assertEqual(spec["paths"]["/v1/observations"]["get"]["responses"]["422"]["content"]
                         ["application/problem+json"]["schema"]["$ref"], "#/components/schemas/Problem")

    def test_cursor_tampering_and_filter_mismatch(self):
        token = self.service._encode_cursor("releases", {"limit": 2}, ["2026-01-01", str(RID)])
        with self.assertRaises(ApiProblem):
            self.service._decode_cursor(token + "x", "releases", {"limit": 2})
        with self.assertRaises(ApiProblem):
            self.service._decode_cursor(token, "releases", {"limit": 3})


if __name__ == "__main__":
    unittest.main()
