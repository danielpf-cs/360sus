from datetime import date, datetime, timezone
import base64
from decimal import Decimal
import json
from pathlib import Path
from importlib.util import find_spec
import unittest
from threading import Event, Thread
from concurrent.futures import ThreadPoolExecutor
from uuid import UUID
from unittest.mock import patch

from sus360.api import app
from sus360.database import DatabaseUnavailable, ReadPool
from sus360.exceptions import ApiProblem
from sus360.repositories import ServingRepository
from sus360.services import ServingService

HTTP_TESTCLIENT_AVAILABLE = find_spec("httpx2") is not None


RID = UUID("00000000-0000-4000-8000-000000000001")
GEO_VERSION = "ibge-mmd-2024-0123456789abcdef"


class FakeRepository:
    def __init__(self):
        self.releases = [(RID, datetime(2026, 1, 2, tzinfo=timezone.utc), GEO_VERSION, "1",
                          "a" * 64, date(2024, 1, 1), date(2025, 1, 1), True)]
        self.calls = []
        self.territories = {
            "5208707": ("5208707", "Synthetic Goiânia", "municipality", "52", "5208707",
                        "synthetic-geo-v1", date(2024, 1, 1), None),
            "3170206": ("3170206", "Synthetic Uberlândia", "municipality", "31", "3170206",
                        "synthetic-geo-v1", date(2024, 1, 1), None),
        }
        self.profile_calls = []
        self.definitions = [
            ("I06", "m1", "Synthetic I06", "Synthetic method", "beds", "sum",
             "year", "december_stock", "service_location", "sum", [], "approved", []),
            ("I07", "m1", "Synthetic I07", "Synthetic method", "beds/1000", "ratio",
             "year", "december_stock", "service_location", "ratio_of_sums", [], "approved", []),
            ("I02", "m1", "Synthetic I02", "Pending", None, None, "year", "annual",
             "declaring_entity", "none", [], "not_approved", ["Pending"]),
        ]
        self.comparison_rows = []
        self.comparison_calls = []
        self.coverage_rows = [(2, 2, 2, 0, 0, "two_municipality_pilot", ">=95% synthetic test gate")]
        self.ranking_rows = []

    def current_release_id(self):
        return RID

    def current_release(self):
        return self.releases[0][:7]

    def list_releases(self, limit, before):
        self.calls.append(("releases", limit, before))
        return self.releases

    def get_release(self, release_id):
        return self.releases[0][:7] if release_id == RID else None

    def get_territory(self, release_id, territory_id):
        return self.territories.get(territory_id) if release_id == RID else None

    def list_profile_observations(self, release_id, territory_id, year):
        self.profile_calls.append((release_id, territory_id, year))
        return []

    def list_territories_by_ids(self, release_id, territory_ids):
        return [self.territories[item] for item in territory_ids if item in self.territories]

    def indicator_definitions(self, release_id, indicator_id=None):
        rows = self.definitions if indicator_id is None else [
            row for row in self.definitions if row[0] == indicator_id]
        return rows if release_id == RID else []

    def list_comparison_observations(self, *args):
        self.comparison_calls.append(args)
        return self.comparison_rows

    def release_coverage(self, release_id, indicator_id, year, scope=None):
        return [row for row in self.coverage_rows if scope is None or row[5] == scope]

    def list_ranking_observations(self, *args):
        return self.ranking_rows

    def get_geography_version(self, geo_version):
        return None

    def geography_capability_available(self):
        return True

    def has_release(self, release_id):
        return release_id == RID

    def has_territory(self, release_id, territory_id):
        return territory_id == "5208707"

    def has_indicator(self, release_id, indicator_id):
        return indicator_id == "I07"

    def indicator_approval_status(self, release_id, indicator_id, method_version=None):
        return None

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

    def test_incomplete_release_metadata_fails_closed_on_all_paths(self):
        row = list(self.repo.releases[0])
        bad_rows = []
        for index, replacement in ((2, ""), (3, " "), (4, None), (4, "not-a-sha"),
                                   (4, "F" * 64), (6, row[5]), (5, date(2025, 1, 1))):
            bad = row.copy()
            bad[index] = replacement
            bad_rows.append((index, replacement, bad))
        for index, replacement, bad in bad_rows:
            self.repo.releases[0] = tuple(bad)
            for action in (self.service.readiness, lambda: self.service.get_release(RID),
                           lambda: self.service.list_releases(50, None),
                           lambda: self.service.list_observations(
                               release_id=RID, territory_id="5208707", indicator_id="I07",
                               year_from=2024, year_to=2024, method_version=None,
                               category_code="all", territorial_role=None, period_kind="year",
                               limit=50, cursor=None)):
                with self.subTest(field=index, replacement=replacement, action=action), self.assertRaises(ApiProblem) as caught:
                    action()
                self.assertEqual(caught.exception.code, "SERVING_SCHEMA_INCOMPLETE")
        self.repo.releases[0] = tuple(row)
        self.assertEqual(self.service.readiness()["status"], "ok")

    def test_readiness_without_release_fails_closed(self):
        self.repo.current_release = lambda: None
        with self.assertRaises(ApiProblem) as caught:
            self.service.readiness()
        self.assertEqual(caught.exception.code, "NO_APPROVED_RELEASE")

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
        self.assertEqual(result["data"][0]["reason_code"], "SOURCE_MISSING")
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

    def test_m24_repository_binds_scope_and_territory_filters(self):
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
        repo = ServingRepository(pool)
        attack = "two_municipality_pilot' OR 1=1 --"
        repo.list_territories_by_ids(RID, [attack])
        self.assertNotIn(attack, pool.conn.query)
        self.assertIn([attack], pool.conn.params)
        repo.release_coverage(RID, "I07", 2024, attack)
        self.assertNotIn(attack, pool.conn.query)
        self.assertIn(attack, pool.conn.params)
        repo.list_ranking_observations(RID, "I07", "m1", 2024, "all",
                                       "service_location", attack, "municipality")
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

    def test_pool_discard_notifies_waiter_and_recreates_connection(self):
        import psycopg

        class Connection:
            def __init__(self, fail_rollback=False):
                self.closed = False
                self.fail_rollback = fail_rollback
            def rollback(self):
                if self.fail_rollback:
                    raise psycopg.OperationalError("broken connection")
            def close(self):
                self.closed = True

        first = Connection(fail_rollback=True)
        second = Connection()
        connections = iter((first, second))
        pool = ReadPool("postgresql://fixture", maximum=1, acquire_timeout=1.0)
        waiting = Event()
        waiting_for_slot = Event()
        original_wait = pool._condition.wait
        def observed_wait(timeout=None):
            waiting_for_slot.set()
            return original_wait(timeout)
        pool._condition.wait = observed_wait
        acquired = Event()
        errors = []

        def connect(*args, **kwargs):
            return next(connections)

        def waiter():
            waiting.set()
            try:
                with pool.connection():
                    acquired.set()
            except Exception as exc:
                errors.append(exc)

        with patch("sus360.database.psycopg.connect", side_effect=connect):
            with pool.connection():
                thread = Thread(target=waiter)
                thread.start()
                self.assertTrue(waiting.wait(0.5))
                self.assertTrue(waiting_for_slot.wait(0.5), "second caller did not enter pool wait")
            thread.join(0.5)
            self.assertFalse(thread.is_alive())
            self.assertTrue(acquired.is_set())
            self.assertEqual(errors, [])
            self.assertTrue(first.closed)
            self.assertEqual(pool._created, 1)
        pool.close()

    def test_pool_connect_failure_releases_reserved_capacity(self):
        import psycopg

        class Connection:
            closed = False
            def rollback(self): pass
            def close(self): self.closed = True

        pool = ReadPool("postgresql://fixture", maximum=1)
        recovered = Connection()
        with patch("sus360.database.psycopg.connect",
                   side_effect=[psycopg.OperationalError("offline"), recovered]):
            with self.assertRaises(DatabaseUnavailable):
                with pool.connection():
                    pass
            with pool.connection() as conn:
                self.assertIs(conn, recovered)
            self.assertEqual(pool._created, 1)
        pool.close()

    def test_pool_shutdown_wakes_waiter_and_closes_returned_lease(self):
        class Connection:
            closed = False
            def rollback(self): pass
            def close(self): self.closed = True

        pool = ReadPool("postgresql://fixture", maximum=1, acquire_timeout=1.0)
        conn = Connection()
        waiting = Event()
        waiting_for_slot = Event()
        original_wait = pool._condition.wait
        def observed_wait(timeout=None):
            waiting_for_slot.set()
            return original_wait(timeout)
        pool._condition.wait = observed_wait
        errors = []
        with patch("sus360.database.psycopg.connect", return_value=conn):
            with pool.connection():
                def waiter():
                    waiting.set()
                    try:
                        with pool.connection():
                            self.fail("closed pool yielded a connection")
                    except DatabaseUnavailable as exc:
                        errors.append(exc)
                thread = Thread(target=waiter)
                thread.start()
                self.assertTrue(waiting.wait(0.5))
                self.assertTrue(waiting_for_slot.wait(0.5))
                pool.close()
                thread.join(0.5)
                self.assertFalse(thread.is_alive())
                self.assertEqual(len(errors), 1)
            self.assertTrue(conn.closed)
            self.assertEqual(pool._created, 0)

    def test_openapi_contract_contains_implemented_routes_and_problem_errors(self):
        spec = app.openapi()
        self.assertIn("/v1/releases", spec["paths"])
        self.assertIn("/v1/releases/{release_id}", spec["paths"])
        self.assertIn("/v1/observations", spec["paths"])
        self.assertEqual(spec["paths"]["/v1/observations"]["get"]["responses"]["422"]["content"]
                         ["application/problem+json"]["schema"]["$ref"], "#/components/schemas/Problem")
        for path in ("/v1/territories/{territory_id}/profile", "/v1/comparisons",
                     "/v1/rankings", "/v1/maps"):
            self.assertIn(path, spec["paths"])
            self.assertIn("200", spec["paths"][path]["get"]["responses"])
        self.assertIn("409", spec["paths"]["/v1/maps"]["get"]["responses"])
        self.assertIn("ComparisonDifference", spec["components"]["schemas"])
        static = json.loads(Path("docs/openapi-v0.1.json").read_text(encoding="utf-8"))
        runtime_map = spec["paths"]["/v1/maps"]["get"]
        static_map = static["paths"]["/v1/maps"]["get"]
        runtime_parameters = {item["name"]: item for item in runtime_map["parameters"]}
        static_parameters = {item["name"]: item for item in static_map["parameters"]}
        self.assertEqual(set(runtime_parameters), set(static_parameters))
        self.assertTrue(runtime_parameters["level"]["required"])
        self.assertEqual(runtime_parameters["level"]["schema"]["enum"],
                         static_parameters["level"]["schema"]["enum"])
        runtime_schemas = spec["components"]["schemas"]
        static_schemas = static["components"]["schemas"]
        runtime_geometry = runtime_schemas["GeometryManifest"]
        static_geometry = static_schemas["GeometryManifest"]
        self.assertEqual(set(runtime_geometry["properties"]), set(static_geometry["properties"]))
        self.assertEqual(set(runtime_geometry["required"]), set(static_geometry["required"]))
        self.assertEqual(runtime_geometry["properties"]["format"]["enum"],
                         static_geometry["properties"]["format"]["enum"])
        for field in ("geo_version", "format", "url", "sha256", "join_key", "level"):
            self.assertEqual(runtime_geometry["properties"][field]["type"],
                             static_geometry["properties"][field]["type"])
        self.assertEqual(runtime_geometry["properties"]["url"].get("format"),
                         static_geometry["properties"]["url"].get("format"))
        self.assertEqual(runtime_geometry["properties"]["level"]["enum"],
                         static_geometry["properties"]["level"]["enum"])
        static_map_data = static_schemas["Map"]["properties"]["data"]
        runtime_map_data = runtime_schemas[runtime_schemas["Map"]["properties"]["data"]["$ref"].split("/")[-1]]
        self.assertEqual(set(runtime_map_data["properties"]), set(static_map_data["properties"]))
        self.assertEqual(set(runtime_map_data["required"]), set(static_map_data["required"]))

    def test_cursor_tampering_and_filter_mismatch(self):
        token = self.service._encode_cursor("releases", {"limit": 2}, ["2026-01-01", str(RID)])
        with self.assertRaises(ApiProblem):
            self.service._decode_cursor(token + "x", "releases", {"limit": 2})
        with self.assertRaises(ApiProblem):
            self.service._decode_cursor(token, "releases", {"limit": 3})

    @unittest.skipUnless(HTTP_TESTCLIENT_AVAILABLE, "install the test extra for Starlette TestClient")
    def test_http_response_model_accepts_valid_evidence_and_sanitizes_invalid_evidence(self):
        from fastapi.testclient import TestClient

        class PoolStub:
            def close(self):
                pass

        with patch("sus360.api.ReadPool.from_environment", return_value=PoolStub()):
            with TestClient(app, raise_server_exceptions=False) as client:
                app.state.service = self.service
                params = {"release_id": str(RID), "territory_id": "5208707", "indicator_id": "I07",
                          "year_from": 2024, "year_to": 2024}
                response = client.get("/v1/observations", params=params)
                self.assertEqual(response.status_code, 200)
                self.assertEqual(response.headers["content-type"], "application/json")
                self.assertEqual(response.json()["data"][0]["evidence"][0]["snapshot_id"],
                                 "00000000-0000-4000-8000-000000000002")
                self.repo.list_observations = lambda *args: [(
                    RID, "5208707", 2024, "I07", "service_location", "all", "m1",
                    Decimal("1"), Decimal("1"), Decimal("1"), "observed", None,
                    date(2024, 12, 31), "leitos/1000", "december_stock",
                    [{"snapshot_id": "fixture", "agency": "fixture"}])]
                response = client.get("/v1/observations", params=params)
                self.assertEqual(response.status_code, 503)
                self.assertEqual(response.headers["content-type"], "application/problem+json")
                body = response.json()
                self.assertEqual(body["code"], "APPROVED_EVIDENCE_INVALID")
                self.assertNotIn("fixture", response.text)
                self.assertNotIn("snapshot_id", response.text)

    def test_long_unicode_filter_cursor_fits_input_limit_and_round_trips(self):
        category = "😀" * 64
        bmp_method = "é" * 100
        supplementary_method = "😀" * 100
        evidence = [{"snapshot_id": str(UUID(int=2)), "agency": "fixture", "dataset": "fixture",
                     "url": "https://example.invalid/fixture", "sha256": "e" * 64,
                     "acquired_at": "2026-01-01T00:00:00Z", "input_role": "fixture",
                     "source_partition": "fixture", "transform_version": "fixture",
                     "query_sha256": "f" * 64}]

        def row(year, method):
            return (RID, "5208707", year, "I07", "service_location", category, method,
                    Decimal(year), None, None, "observed", None, date(year, 12, 31),
                    "unit", "basis", evidence)

        rows = [row(2023, bmp_method), row(2024, supplementary_method),
                row(2025, supplementary_method)]

        def paged_rows(*args):
            method_filter, category_filter, role_filter, after, limit = args[5:10]
            selected = [item for item in rows
                        if item[5] == category_filter
                        and (method_filter is None or item[6] == method_filter)
                        and (role_filter is None or item[4] == role_filter)]
            selected.sort(key=lambda item: (item[2], item[4], item[5], item[6]))
            if after is not None:
                selected = [item for item in selected
                            if (item[2], item[4], item[5], item[6]) > tuple(after)]
            return selected[:limit + 1]

        self.repo.list_observations = paged_rows
        kwargs = dict(release_id=RID, territory_id="5208707", indicator_id="I07",
                      year_from=2023, year_to=2025, method_version=None,
                      category_code=category, territorial_role="service_location",
                      period_kind="year", limit=1)
        collected = []
        cursor = None
        while True:
            page = self.service.list_observations(**kwargs, cursor=cursor)
            collected.extend(item["period"]["start"].year for item in page["data"])
            cursor = page["page"]["next_cursor"]
            if cursor is None:
                break
            self.assertLessEqual(len(cursor), 2048)
        self.assertEqual(collected, [2023, 2024, 2025])

        filtered = dict(kwargs, method_version=supplementary_method)
        first = self.service.list_observations(**filtered, cursor=None)
        token = first["page"]["next_cursor"]
        self.assertIsNotNone(token)
        self.assertLessEqual(len(token), 2048)
        payload = base64.urlsafe_b64decode(token + "=" * (-len(token) % 4))[:-32]
        self.assertNotIn(supplementary_method.encode(), payload)
        second = self.service.list_observations(**filtered, cursor=token)
        self.assertEqual(second["data"][0]["period"]["start"], date(2025, 1, 1))
        self.assertIsNone(second["page"]["next_cursor"])

        oversized = row(2026, "m" * 101)
        for broken in (oversized,
                       row(2027, "m")[:13] + (None,) + row(2027, "m")[14:],
                       row(2028, "m")[:14] + (None,) + row(2028, "m")[15:]):
            with self.subTest(method=broken[6], unit=broken[13], basis=broken[14]), \
                    self.assertRaises(ApiProblem) as caught:
                self.service._observation(broken)
            self.assertEqual(caught.exception.code, "APPROVED_OBSERVATION_METADATA_INVALID")

    def test_observation_pagination_preserves_omitted_territorial_role_filter(self):
        evidence = [{"snapshot_id": str(UUID(int=3)), "agency": "fixture", "dataset": "fixture",
                     "url": "https://example.invalid/fixture", "sha256": "e" * 64,
                     "acquired_at": "2026-01-01T00:00:00Z", "input_role": "fixture",
                     "source_partition": "fixture", "transform_version": "fixture",
                     "query_sha256": "f" * 64}]
        rows = []
        for role in ("neutral", "resident", "service_location"):
            rows.append((RID, "5208707", 2024, "I07", role, "all", "m1", Decimal("1"),
                         None, None, "observed", None, date(2024, 12, 31), "unit", "basis", evidence))
        role_filters = []

        def paged_rows(*args):
            role_filter, after, limit = args[7:10]
            role_filters.append(role_filter)
            selected = [item for item in rows if role_filter is None or item[4] == role_filter]
            selected.sort(key=lambda item: (item[2], item[4], item[5], item[6]))
            if after is not None:
                selected = [item for item in selected
                            if (item[2], item[4], item[5], item[6]) > tuple(after)]
            return selected[:limit + 1]

        self.repo.list_observations = paged_rows
        kwargs = dict(release_id=RID, territory_id="5208707", indicator_id="I07",
                      year_from=2024, year_to=2024, method_version=None,
                      category_code="all", territorial_role=None, period_kind="year", limit=1)
        roles = []
        cursor = None
        while True:
            page = self.service.list_observations(**kwargs, cursor=cursor)
            roles.extend(item["territorial_role"] for item in page["data"])
            cursor = page["page"]["next_cursor"]
            if cursor is None:
                break
        self.assertEqual(roles, ["neutral", "resident", "service_location"])
        self.assertEqual(role_filters, [None, None, None])

    def _approved_row(self, territory_id, value, *, indicator="I07", method="m1",
                      role="service_location", category="all", status="observed"):
        evidence = [{"snapshot_id": str(UUID(int=2)), "agency": "synthetic", "dataset": "fixture",
                     "url": "https://example.invalid/fixture", "sha256": "e" * 64,
                     "acquired_at": "2026-01-01T00:00:00Z", "input_role": "beds",
                     "source_partition": "synthetic-2024", "transform_version": "fixture-v1",
                     "query_sha256": "f" * 64}]
        return (RID, territory_id, 2024, indicator, role, category, method,
                None if value is None else Decimal(value), None, None, status,
                "SOURCE_MISSING" if value is None else None, None,
                "beds" if indicator == "I06" else "beds/1000",
                "december_stock", evidence if value is not None else [])

    def test_profile_preserves_zero_missing_and_unapproved_indicators(self):
        observed_zero = self._approved_row("5208707", "0")
        missing = list(self._approved_row("5208707", None, indicator="I06", status="missing"))
        missing[13] = "beds"
        self.repo.list_profile_observations = lambda *args: [tuple(observed_zero) + (
            2, 2, 2, 0, 0, "two_municipality_pilot", ">=95%"), tuple(missing) + (
            2, 2, 1, 1, 0, "two_municipality_pilot", ">=95%")]
        result = self.service.territory_profile(RID, "5208707", 2024)
        self.assertEqual(result["data"]["territory"]["name"], "Synthetic Goiânia")
        self.assertEqual(result["data"]["unapproved_indicator_ids"], ["I02"])
        self.assertEqual(result["data"]["observations"][0]["value"], "0")
        self.assertEqual(result["data"]["observations"][1]["status"], "missing")
        self.assertIsNone(result["data"]["observations"][1]["value"])
        self.assertEqual(result["data"]["observations"][1]["coverage"]["fraction_of_expected"], "0.5")

    def test_profile_unknown_territory_and_release_are_not_found(self):
        for release_id, territory_id in ((RID, "9999999"), (UUID(int=99), "5208707")):
            with self.subTest(release_id=release_id, territory=territory_id), self.assertRaises(ApiProblem) as caught:
                self.service.territory_profile(release_id, territory_id, 2024)
            self.assertEqual(caught.exception.status, 404)

    def test_profile_rejects_year_outside_release_and_nonmunicipal_territory(self):
        with self.assertRaises(ApiProblem) as caught:
            self.service.territory_profile(RID, "5208707", 2023)
        self.assertEqual((caught.exception.status, caught.exception.code),
                         (422, "PERIOD_NOT_SUPPORTED"))
        self.repo.territories["52"] = ("52", "Synthetic state", "state", None, None,
                                         "synthetic-geo-v1", date(2024, 1, 1), None)
        with self.assertRaises(ApiProblem) as caught:
            self.service.territory_profile(RID, "52", 2024)
        self.assertEqual((caught.exception.status, caught.exception.code),
                         (409, "SCOPE_NOT_APPROVED"))

    def test_known_nonpilot_municipality_is_rejected_before_analytic_queries(self):
        self.repo.territories["5201108"] = (
            "5201108", "Synthetic Anápolis", "municipality", "52", "5201108",
            "synthetic-geo-v1", date(2024, 1, 1), None)
        with self.assertRaises(ApiProblem) as caught:
            self.service.territory_profile(RID, "5201108", 2024)
        self.assertEqual((caught.exception.status, caught.exception.code),
                         (409, "SCOPE_NOT_APPROVED"))
        self.assertEqual(self.repo.profile_calls, [])

        kwargs = dict(release_id=RID, territory_ids=["5208707", "5201108"], indicator_id="I06",
                      method_version=None, year=2024, period_kind="year", month=None,
                      bimester=None, category_code="all", territorial_role=None)
        with self.assertRaises(ApiProblem) as caught:
            self.service.compare_territories(**kwargs)
        self.assertEqual((caught.exception.status, caught.exception.code),
                         (409, "SCOPE_NOT_APPROVED"))
        self.assertEqual(self.repo.comparison_calls, [])

    def test_comparison_preserves_input_order_and_decimal_zero_division(self):
        self.repo.comparison_rows = [self._approved_row("5208707", "0.00000003"),
                                     self._approved_row("3170206", "0")]
        result = self.service.compare_territories(
            release_id=RID, territory_ids=["3170206", "5208707"], indicator_id="I07",
            method_version=None, year=2024, period_kind="year", month=None, bimester=None,
            category_code="all", territorial_role=None)
        self.assertEqual([item["territory_id"] for item in result["data"]["items"]],
                         ["3170206", "5208707"])
        self.assertEqual(result["data"]["comparability"], "comparable")
        difference = result["data"]["differences"][0]
        self.assertEqual(difference["absolute_difference"], "0.00000003")
        self.assertIsNone(difference["percent_difference"])
        self.assertEqual(difference["status"], "division_by_zero")

    def test_comparison_percentage_is_exact_decimal_when_reference_is_nonzero(self):
        self.repo.comparison_rows = [self._approved_row("5208707", "3.00000000"),
                                     self._approved_row("3170206", "4.00000000")]
        result = self.service.compare_territories(
            release_id=RID, territory_ids=["5208707", "3170206"], indicator_id="I07",
            method_version=None, year=2024, period_kind="year", month=None, bimester=None,
            category_code="all", territorial_role=None)
        difference = result["data"]["differences"][0]
        self.assertEqual(difference["absolute_difference"], "1.00000000")
        self.assertEqual(difference["percent_difference"], "33.33333333333333333333333333")
        self.assertEqual(difference["status"], "calculated")

    def test_comparison_duplicate_missing_and_nonannual_period(self):
        kwargs = dict(release_id=RID, territory_ids=["5208707", "3170206"], indicator_id="I07",
                      method_version=None, year=2024, period_kind="year", month=None, bimester=None,
                      category_code="all", territorial_role=None)
        with self.assertRaises(ApiProblem) as caught:
            self.service.compare_territories(**dict(kwargs, territory_ids=["5208707", "5208707"]))
        self.assertEqual(caught.exception.code, "DUPLICATE_TERRITORY")
        self.repo.comparison_rows = [self._approved_row("5208707", "0.1")]
        self.repo.coverage_rows = [(2, 2, 1, 1, 0, "two_municipality_pilot", ">=95% synthetic test gate")]
        result = self.service.compare_territories(**kwargs)
        self.assertEqual(result["data"]["comparability"], "insufficient_data")
        self.assertEqual(result["data"]["items"][1]["reason_code"], "NO_APPROVED_OBSERVATION")
        self.assertEqual(result["data"]["differences"], [])
        self.repo.coverage_rows = [(2, 2, 2, 0, 0, "two_municipality_pilot", ">=95% synthetic test gate")]
        with self.assertRaises(ApiProblem) as caught:
            self.service.compare_territories(**kwargs)
        self.assertEqual((caught.exception.status, caught.exception.code),
                         (503, "APPROVED_COVERAGE_INVALID"))
        with self.assertRaises(ApiProblem) as caught:
            self.service.compare_territories(**dict(kwargs, period_kind="month", month=12))
        self.assertEqual(caught.exception.code, "PERIOD_NOT_SUPPORTED")

    def test_comparison_unapproved_method_and_incompatible_role_fail_closed(self):
        kwargs = dict(release_id=RID, territory_ids=["5208707", "3170206"], indicator_id="I02",
                      method_version=None, year=2024, period_kind="year", month=None, bimester=None,
                      category_code="all", territorial_role=None)
        with self.assertRaises(ApiProblem) as caught:
            self.service.compare_territories(**kwargs)
        self.assertEqual(caught.exception.code, "INDICATOR_NOT_APPROVED")
        self.repo.comparison_rows = [self._approved_row("5208707", "101"),
                                     self._approved_row("3170206", "202")]
        with self.assertRaises(ApiProblem) as caught:
            self.service.compare_territories(**dict(kwargs, indicator_id="I07",
                                                       territorial_role="resident"))
        self.assertEqual((caught.exception.status, caught.exception.code), (409, "INCOMPATIBLE_SCOPE"))
        self.assertEqual(self.repo.comparison_calls, [],
                         "incompatible requested role must not fetch service_location values")

    def test_analytics_rejects_unsupported_year_category_and_level_before_missing_fallback(self):
        comparison = dict(release_id=RID, territory_ids=["5208707", "3170206"], indicator_id="I07",
                          method_version=None, year=2023, period_kind="year", month=None, bimester=None,
                          category_code="all", territorial_role=None)
        with self.assertRaises(ApiProblem) as caught:
            self.service.compare_territories(**comparison)
        self.assertEqual((caught.exception.status, caught.exception.code), (422, "PERIOD_NOT_SUPPORTED"))
        comparison.update(year=2024, category_code="nonexistent")
        with self.assertRaises(ApiProblem) as caught:
            self.service.compare_territories(**comparison)
        self.assertEqual((caught.exception.status, caught.exception.code), (422, "CATEGORY_NOT_SUPPORTED"))
        self.assertEqual(self.repo.comparison_calls, [])

        ranking = dict(release_id=RID, indicator_id="I07", method_version=None, year=2024,
                       period_kind="year", month=None, bimester=None, category_code="all",
                       territorial_role=None, scope_id="two_municipality_pilot", level="state",
                       direction="desc", limit=20)
        with self.assertRaises(ApiProblem) as caught:
            self.service.rank_territories(**ranking)
        self.assertEqual((caught.exception.status, caught.exception.code), (409, "SCOPE_NOT_APPROVED"))
        map_args = dict(release_id=RID, indicator_id="I07", method_version=None, year=2024,
                        period_kind="year", month=None, bimester=None, category_code="all",
                        territorial_role=None, scope_id="two_municipality_pilot", level="state")
        with self.assertRaises(ApiProblem) as caught:
            self.service.get_map(**map_args)
        self.assertEqual((caught.exception.status, caught.exception.code), (409, "SCOPE_NOT_APPROVED"))

    def test_ranking_competition_ties_stable_order_and_limit(self):
        self.repo.ranking_rows = [self._approved_row("5208707", "10"),
                                  self._approved_row("3170206", "10")]
        kwargs = dict(release_id=RID, indicator_id="I07", method_version=None, year=2024,
                      period_kind="year", month=None, bimester=None, category_code="all",
                      territorial_role=None, scope_id="two_municipality_pilot", level="municipality",
                      direction="desc", limit=1)
        full = self.service.rank_territories(**dict(kwargs, limit=100))
        self.assertEqual([item["rank"] for item in full["data"]["items"]], [1, 1])
        self.assertEqual([item["observation"]["territory_id"] for item in full["data"]["items"]],
                         ["3170206", "5208707"])
        result = self.service.rank_territories(**kwargs)
        self.assertEqual(result["data"]["items"][0]["rank"], 1)
        self.assertEqual(result["data"]["items"][0]["observation"]["territory_id"], "3170206")
        self.assertEqual(result["data"]["coverage"]["fraction_of_expected"], "1")
        self.assertEqual(result["data"]["excluded_count"], 0)

    def test_ranking_ascending_descending_zero_and_coverage_gate(self):
        self.repo.ranking_rows = [self._approved_row("5208707", "0"),
                                  self._approved_row("3170206", "10")]
        kwargs = dict(release_id=RID, indicator_id="I07", method_version=None, year=2024,
                      period_kind="year", month=None, bimester=None, category_code="all",
                      territorial_role=None, scope_id="two_municipality_pilot", level="municipality",
                      direction="asc", limit=100)
        ascending = self.service.rank_territories(**kwargs)
        descending = self.service.rank_territories(**dict(kwargs, direction="desc"))
        self.assertEqual([x["observation"]["territory_id"] for x in ascending["data"]["items"]],
                         ["5208707", "3170206"])
        self.assertEqual(ascending["data"]["items"][0]["observation"]["value"], "0")
        self.assertEqual([x["observation"]["territory_id"] for x in descending["data"]["items"]],
                         ["3170206", "5208707"])
        self.repo.coverage_rows = [(3, 3, 2, 1, 0, "two_municipality_pilot", ">=95%")]
        with self.assertRaises(ApiProblem) as caught:
            self.service.rank_territories(**kwargs)
        self.assertEqual(caught.exception.code, "INSUFFICIENT_COVERAGE")

    def test_ranking_requires_known_approved_coverage_scope(self):
        self.repo.coverage_rows = []
        kwargs = dict(release_id=RID, indicator_id="I07", method_version=None, year=2024,
                      period_kind="year", month=None, bimester=None, category_code="all",
                      territorial_role=None, scope_id="BR", level="municipality", direction="desc", limit=20)
        with self.assertRaises(ApiProblem) as caught:
            self.service.rank_territories(**kwargs)
        self.assertEqual(caught.exception.code, "RANKING_COVERAGE_UNAVAILABLE")

    def test_map_fails_closed_without_approved_geometry(self):
        with self.assertRaises(ApiProblem) as caught:
            self.service.get_map(release_id=RID, indicator_id="I07", method_version=None,
                year=2024, period_kind="year", month=None, bimester=None,
                category_code="all", territorial_role=None, scope_id="two_municipality_pilot",
                level="municipality")
        self.assertEqual(caught.exception.status, 409)
        self.assertEqual(caught.exception.code, "GEOMETRY_UNAVAILABLE")
        self.repo.coverage_rows = []
        with self.assertRaises(ApiProblem) as caught:
            self.service.get_map(release_id=RID, indicator_id="I07", method_version=None,
                year=2024, period_kind="year", month=None, bimester=None,
                category_code="all", territorial_role=None, scope_id="two_municipality_pilot",
                level="municipality")
        self.assertEqual(caught.exception.code, "SCOPE_NOT_FOUND")

    def test_no_postgis_keeps_m24_map_409_but_marks_geography_routes_unavailable(self):
        self.repo.geography_capability_available = lambda: False
        self.repo.get_geography_version = lambda _: self.fail("must not query a missing PostGIS view")
        kwargs = dict(release_id=RID, indicator_id="I07", method_version=None, year=2024,
                      period_kind="year", month=None, bimester=None, category_code="all",
                      territorial_role=None, scope_id="two_municipality_pilot", level="municipality")
        with self.assertRaises(ApiProblem) as caught:
            self.service.get_map(**kwargs)
        self.assertEqual((caught.exception.status, caught.exception.code), (409, "GEOMETRY_UNAVAILABLE"))
        geography_routes = [self.service.list_geography_versions,
                            lambda: self.service.list_geography_territories(GEO_VERSION, "state", "BR"),
                            lambda: self.service.geography_feature_collection(
                                GEO_VERSION, "state", "BR", "low")]
        for route in geography_routes:
            with self.subTest(route=route), self.assertRaises(ApiProblem) as caught:
                route()
            self.assertEqual((caught.exception.status, caught.exception.code),
                             (503, "GEOGRAPHY_CAPABILITY_UNAVAILABLE"))

    def test_postgis_capability_probe_does_not_convert_database_errors_to_absence(self):
        from sus360.database import DatabaseUnavailable
        self.repo.geography_capability_available = lambda: (_ for _ in ()).throw(DatabaseUnavailable())
        with self.assertRaises(DatabaseUnavailable):
            self.service.list_geography_versions()

    def test_approved_geography_features_are_version_scoped_and_hash_stable(self):
        self.repo.get_geography_version = lambda version: (
            (version, "2024", "a" * 64, "IBGE", "https://ibge.gov.br/license",
             datetime(2026, 1, 1, tzinfo=timezone.utc), 1) if version == "ibge-mmd-2024-0123456789abcdef" else None)
        self.repo.list_geography_features = lambda version, level, parent, lod, territory_ids=None: [
            ("52", "state", "BR", "Goiás", '{"type":"MultiPolygon","coordinates":[]}')]
        body1, sha1, ids1 = self.service.geography_feature_collection(GEO_VERSION, "state", "BR", "low")
        body2, sha2, ids2 = self.service.geography_feature_collection(GEO_VERSION, "state", "BR", "low")
        self.assertEqual(body1, body2)
        self.assertEqual(sha1, sha2)
        self.assertEqual(ids1, ids2)
        self.assertIn(b'"territory_id":"52"', body1)
        with self.assertRaises(ApiProblem) as caught:
            self.service.geography_feature_collection("ibge-mmd-2024-deadbeefdeadbeef", "state", "BR", "low")
        self.assertEqual((caught.exception.status, caught.exception.code), (404, "GEOGRAPHY_VERSION_NOT_FOUND"))

    def test_empty_geography_feature_query_is_404_instead_of_empty_feature_collection(self):
        self.repo.get_geography_version = lambda version: (
            (version, "2024", "a" * 64, "IBGE", "https://ibge.gov.br/license",
             datetime(2026, 1, 1, tzinfo=timezone.utc), 5573) if version == GEO_VERSION else None)
        self.repo.list_geography_features = lambda *args: []
        with self.assertRaises(ApiProblem) as caught:
            self.service.geography_feature_collection(GEO_VERSION, "municipality", "52", "low")
        self.assertEqual((caught.exception.status, caught.exception.code),
                         (404, "GEOGRAPHY_FEATURES_NOT_FOUND"))

    def test_map_links_exact_approved_geography_and_keeps_only_pilot_observations(self):
        from uuid import UUID
        self.repo.get_geography_version = lambda version: (
            (version, "2024", "a" * 64, "IBGE", "https://ibge.gov.br/license",
             datetime(2026, 1, 1, tzinfo=timezone.utc), 5573) if version == GEO_VERSION else None)
        feature_queries = []
        self.repo.list_geography_features = lambda *args: feature_queries.append(args) or [
            ("5208707", "municipality", "52", "Synthetic Goiânia",
             '{"type":"MultiPolygon","coordinates":[[[[0,0],[1,0],[0,1],[0,0]]]]}'),
            ("3170206", "municipality", "31", "Synthetic Uberlândia",
             '{"type":"MultiPolygon","coordinates":[[[[0,0],[1,0],[0,1],[0,0]]]]}')]
        rows = [self._approved_row("5208707", "0"), self._approved_row("3170206", "12.5")]
        def map_rows(release_id, indicator_id, *args):
            observations = [self._approved_row("5208707", "0", indicator=indicator_id),
                            self._approved_row("3170206", "12.5", indicator=indicator_id)]
            return [(UUID(int=i + 1), *row) for i, row in enumerate(observations)]
        self.repo.list_map_observations = map_rows
        result = self.service.get_map(
            release_id=RID, indicator_id="I07", method_version=None, year=2024,
            period_kind="year", month=None, bimester=None, category_code="all",
            territorial_role=None, scope_id="two_municipality_pilot", level="municipality")
        self.assertEqual(result["data"]["geometry"]["geo_version"], GEO_VERSION)
        self.assertEqual(result["data"]["geometry"]["level"], "municipality")
        self.assertEqual([cell["territory_id"] for cell in result["data"]["cells"]],
                         ["5208707", "3170206"])
        self.assertEqual(result["data"]["cells"][0]["value"], "0")
        self.assertEqual(feature_queries[0][-1], ["3170206", "5208707"])
        self.service.get_map(release_id=RID, indicator_id="I06", method_version=None, year=2024,
            period_kind="year", month=None, bimester=None, category_code="all",
            territorial_role=None, scope_id="two_municipality_pilot", level="municipality")
        self.assertEqual(len(feature_queries), 1, "switching indicator reuses the immutable pilot geometry response")
        from sus360.api import get_geography_features
        from types import SimpleNamespace
        request = SimpleNamespace(app=SimpleNamespace(state=SimpleNamespace(service=self.service)))
        response = get_geography_features(request, GEO_VERSION, "municipality", None, "low",
                                          ["3170206", "5208707"], None)
        self.assertEqual(__import__("hashlib").sha256(response.body).hexdigest(),
                         result["data"]["geometry"]["sha256"])

        self.service._pilot_geography_cache.clear()
        self.repo.list_geography_features = lambda *args: [
            ("5208707", "municipality", "52", "Synthetic Goiânia",
             '{"type":"MultiPolygon","coordinates":[[[[0,0],[1,0],[0,1],[0,0]]]]}')]
        with self.assertRaises(ApiProblem) as caught:
            self.service.get_map(release_id=RID, indicator_id="I07", method_version=None, year=2024,
                period_kind="year", month=None, bimester=None, category_code="all",
                territorial_role=None, scope_id="two_municipality_pilot", level="municipality")
        self.assertEqual((caught.exception.status, caught.exception.code), (409, "GEOMETRY_UNAVAILABLE"))

        with self.assertRaises(ApiProblem) as caught:
            self.service.get_map(
                release_id=RID, indicator_id="I07", method_version=None, year=2024,
                period_kind="year", month=None, bimester=None, category_code="all",
                territorial_role=None, scope_id="BR", level="municipality")
        self.assertEqual((caught.exception.status, caught.exception.code), (409, "SCOPE_NOT_APPROVED"))

        self.repo.get_geography_version = lambda version: None
        with self.assertRaises(ApiProblem) as caught:
            self.service.get_map(
                release_id=RID, indicator_id="I07", method_version=None, year=2024,
                period_kind="year", month=None, bimester=None, category_code="all",
                territorial_role=None, scope_id="two_municipality_pilot", level="municipality")
        self.assertEqual((caught.exception.status, caught.exception.code), (409, "GEOMETRY_UNAVAILABLE"))

    def test_geography_http_etag_cache_and_hierarchy_validation(self):
        from types import SimpleNamespace
        from sus360.api import get_geography_features, list_geography_territories

        version = "ibge-mmd-2024-0123456789abcdef"
        self.repo.get_geography_version = lambda value: (
            (value, "2024", "a" * 64, "IBGE", "https://ibge.gov.br/license",
             datetime(2026, 1, 1, tzinfo=timezone.utc), 1) if value == version else None)
        self.repo.list_geography_features = lambda *args: [
            ("52", "state", "BR", "Goiás", '{"type":"MultiPolygon","coordinates":[]}')]
        app.state.service = self.service

        request = SimpleNamespace(app=SimpleNamespace(state=SimpleNamespace(service=self.service)))
        response = get_geography_features(request, version, "state", "BR", "low", None, None)
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.media_type, "application/geo+json")
        self.assertEqual(response.headers["cache-control"], "public, max-age=31536000, immutable")
        self.assertTrue(response.headers["etag"].startswith('W/"'))
        cached = get_geography_features(request, version, "state", "BR", "low", None,
                                        response.headers["etag"])
        self.assertEqual(cached.status_code, 304)
        with self.assertRaises(ApiProblem) as caught:
            list_geography_territories(request, version, "state", "31")
        self.assertEqual(caught.exception.status, 422)

    def test_national_geography_search_is_literal_bounded_and_keeps_version_scope(self):
        from types import SimpleNamespace
        from sus360.api import list_geography_territories

        version = "ibge-mmd-2024-0123456789abcdef"
        self.repo.get_geography_version = lambda value: (
            (value, "2024", "a" * 64, "IBGE", "https://ibge.gov.br/license",
             datetime(2026, 1, 1, tzinfo=timezone.utc), 5573) if value == version else None)
        calls = []
        self.repo.list_geography_territories = lambda *args: calls.append(args) or [
            (version, "5208707", "municipality", "52", "Goiânia", "b" * 64, "c" * 64)]
        self.service.list_geography_territories(version, "municipality", None, "Goi_%", 10)
        self.assertEqual(calls[-1], (version, "municipality", None, r"%Goi\_\%%", 10))

        request = SimpleNamespace(app=SimpleNamespace(state=SimpleNamespace(service=self.service)))
        result = list_geography_territories(request, version, "municipality", None, "Goiânia", None)
        self.assertEqual(result["data"][0]["id"], "5208707")
        self.assertEqual(calls[-1], (version, "municipality", None, "%Goiânia%", 20))
        with self.assertRaises(ApiProblem) as caught:
            list_geography_territories(request, version, "municipality", None, "  ", 10)
        self.assertEqual((caught.exception.status, caught.exception.code), (422, "GEOGRAPHY_SEARCH_INVALID"))
        with self.assertRaises(ApiProblem) as caught:
            list_geography_territories(request, version, "municipality", "BR")
        self.assertEqual(caught.exception.status, 422)

    def test_pilot_geography_lru_is_safe_under_concurrent_access(self):
        versions = [f"ibge-mmd-2024-{index:016x}" for index in range(1, 13)]
        self.repo.get_geography_version = lambda version: (
            (version, "2024", "a" * 64, "fixture", "https://example.invalid/license",
             datetime(2026, 1, 1, tzinfo=timezone.utc), 2) if version in versions else None)
        self.repo.list_geography_features = lambda *args: [
            ("5208707", "municipality", "52", "Goiânia",
             '{"type":"MultiPolygon","coordinates":[[[[0,0],[1,0],[0,1],[0,0]]]]}'),
            ("3170206", "municipality", "31", "Uberlândia",
             '{"type":"MultiPolygon","coordinates":[[[[0,0],[1,0],[0,1],[0,0]]]]}')]

        def read(version):
            return self.service.geography_feature_collection(
                version, "municipality", None, "low", ["5208707", "3170206"])

        work = [versions[index % len(versions)] for index in range(240)]
        with ThreadPoolExecutor(max_workers=16) as pool:
            results = list(pool.map(read, work))
        self.assertTrue(all(result == results[0] for result in results))
        with self.service._pilot_geography_cache_lock:
            self.assertLessEqual(len(self.service._pilot_geography_cache), 8)
            self.assertEqual(len(set(self.service._pilot_geography_cache)), 8)


if __name__ == "__main__":
    unittest.main()
