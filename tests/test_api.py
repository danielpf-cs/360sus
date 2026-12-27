from datetime import date, datetime, timezone
import base64
from decimal import Decimal
from importlib.util import find_spec
import unittest
from threading import Event, Thread
from uuid import UUID
from unittest.mock import patch

from sus360.api import app
from sus360.database import DatabaseUnavailable, ReadPool
from sus360.exceptions import ApiProblem
from sus360.repositories import ServingRepository
from sus360.services import ServingService

HTTP_TESTCLIENT_AVAILABLE = find_spec("httpx2") is not None


RID = UUID("00000000-0000-4000-8000-000000000001")


class FakeRepository:
    def __init__(self):
        self.releases = [(RID, datetime(2026, 1, 2, tzinfo=timezone.utc), "g1", "1",
                          "a" * 64, date(2024, 1, 1), date(2025, 1, 1), True)]
        self.calls = []

    def current_release_id(self):
        return RID

    def current_release(self):
        return self.releases[0][:7]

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


if __name__ == "__main__":
    unittest.main()
