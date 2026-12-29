"""Serving integration: synthetic Gold fixture and an isolated PostgreSQL DB.

CI sets SUS360_TEST_DSN to its disposable service. Never target a real database.
"""
from contextlib import contextmanager
from datetime import date
from decimal import Decimal
from importlib.util import find_spec
import json
import os
from pathlib import Path
import shutil
import tempfile
import unittest

import duckdb

from sus360.bronze import digest, json_bytes


@unittest.skipUnless(find_spec("psycopg"), "install project runtime dependencies")
class MigrationPlanTests(unittest.TestCase):
    def test_api_migration_is_always_last_and_postgis_is_optional(self):
        from sus360.serving import migration_plan
        self.assertEqual(migration_plan(postgis=False), [
            "001_serving.sql", "002a_api_observation_reference_date.sql",
            "003_api_public_views.sql", "004_approval_and_catalog.sql"])
        self.assertEqual(migration_plan(postgis=True), [
            "001_serving.sql", "002_postgis.sql", "002a_api_observation_reference_date.sql",
            "003_api_public_views.sql", "004_approval_and_catalog.sql", "005_geospatial.sql"])

    def test_database_exception_diagnostic_excludes_dsn_and_raw_error_text(self):
        import psycopg
        from sus360.serving import sanitized_database_error

        exc = psycopg.OperationalError(
            "postgresql://postgres:must-not-log@127.0.0.1:54321/sus360_disposable password=hidden")
        exc.__cause__ = ConnectionRefusedError("postgresql://postgres:another-secret@localhost/db")
        diagnostic = sanitized_database_error(exc)
        self.assertIn("OperationalError", diagnostic)
        self.assertIn("cause=ConnectionRefusedError", diagnostic)
        self.assertNotIn("postgresql://", diagnostic)
        self.assertNotIn("must-not-log", diagnostic)
        self.assertNotIn("another-secret", diagnostic)

    def test_migration_cli_prints_sanitized_operational_error(self):
        from contextlib import redirect_stderr
        from io import StringIO
        import sys
        from unittest.mock import patch
        import psycopg
        import sus360.serving as serving

        error = psycopg.OperationalError(
            "postgresql://postgres:must-not-log@127.0.0.1:54321/sus360_disposable")
        error.__cause__ = ConnectionRefusedError("connection failed")
        stderr = StringIO()
        with patch.object(sys, "argv", ["serving", "migrate", "--postgis"]), \
                patch.dict("os.environ", {"SUS360_DATABASE_URL":
                                           "postgresql://postgres:also-secret@127.0.0.1:54321/sus360_disposable"}), \
                patch.object(serving, "migrate", side_effect=error), redirect_stderr(stderr):
            with self.assertRaises(SystemExit) as raised:
                serving.main()
        self.assertEqual(raised.exception.code, 1)
        self.assertIn("OperationalError", stderr.getvalue())
        self.assertIn("cause=ConnectionRefusedError", stderr.getvalue())
        self.assertNotIn("must-not-log", stderr.getvalue())
        self.assertNotIn("also-secret", stderr.getvalue())


def fixture(root, revision="a", invalid=False):
    identity = {"transform_version": "gold-pilot-v1", "silver_bundle_id": "a"*64, "fixture_revision": revision}
    bundle = root / digest(json_bytes(identity))
    bundle.mkdir(parents=True, exist_ok=True)
    with duckdb.connect() as con:
        con.execute("""CREATE TABLE observations(ibge7 VARCHAR, year SMALLINT, indicator_id VARCHAR,
            territorial_role VARCHAR, category_code VARCHAR, method_version VARCHAR, value DECIMAL(28,8),
            numerator DECIMAL(28,8), denominator DECIMAL(28,8), reference_date DATE, value_status VARCHAR,
            reason_code VARCHAR, silver_bundle_id VARCHAR, lineage_key VARCHAR)""")
        con.execute("""CREATE TABLE observation_lineage(lineage_key VARCHAR,input_role VARCHAR,
                       source_partition VARCHAR,source_sha256 VARCHAR)""")
        con.execute("""CREATE TABLE coverage(indicator_id VARCHAR,year SMALLINT,scope VARCHAR,
                       expected_count INTEGER,eligible_count INTEGER,provisional_count INTEGER,
                       missing_count INTEGER,approved_count INTEGER)""")
        for code in ("5208707","3170206"):
            for ind in ("I01","I06","I07"):
                key = digest(f"{code}:{ind}".encode())
                value = {"I01": Decimal(1000), "I06": Decimal(0), "I07": Decimal(0)}[ind]
                if invalid and code=="3170206" and ind=="I06":
                    value = Decimal(-1)
                con.execute("INSERT INTO observations VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
                            (code,2024,ind,"resident" if ind=="I01" else "service_location","all","pilot-gold-v1",
                             value, Decimal(0) if ind=="I07" else None, Decimal(1000) if ind=="I07" else None,
                             date(2024,7,1) if ind=="I01" else None,"provisional","EXTERNAL_RECONCILIATION_PENDING","a"*64,key))
                con.execute("INSERT INTO observation_lineage VALUES (?,?,?,?)",(key,"geography","municipalities-uf-"+code[:2],"b"*64))
                if ind in ("I01","I07"):
                    con.execute("INSERT INTO observation_lineage VALUES (?,?,?,?)",(key,"population","population-2024-pilot","c"*64))
                if ind in ("I06","I07"):
                    con.execute("INSERT INTO observation_lineage VALUES (?,?,?,?)",(key,"beds","beds-2024","d"*64))
        for ind in ("I01","I06","I07"):
            con.execute("INSERT INTO coverage VALUES (?,?,?,2,2,2,0,0)",(ind,2024,"two_municipality_pilot"))
        tables = {}
        for table in ("observations","observation_lineage","coverage"):
            path = bundle / f"{table}.parquet"
            con.table(table).write_parquet(str(path))
            tables[table] = {"rows":con.table(table).count("*").fetchone()[0], "sha256":digest(path.read_bytes())}
    manifest = {"bundle_id":bundle.name,"identity":identity,"publication_status":"not_approved",
                "dbt_tests_passed":15,"tables":tables}
    (bundle/"manifest.json").write_bytes(json_bytes(manifest))
    return bundle


@unittest.skipUnless(find_spec("psycopg"), "install project runtime dependencies")
class CandidateFileTests(unittest.TestCase):
    def test_corrupt_gold_blocked_before_database(self):
        from sus360.gold import GoldError
        from sus360.serving import read_candidate
        with tempfile.TemporaryDirectory() as path:
            bundle = fixture(Path(path))
            (bundle/"observations.parquet").write_bytes(b"corrupted")
            with self.assertRaisesRegex(GoldError,"GOLD_PAYLOAD_INTEGRITY"):
                read_candidate(bundle)

    def test_valid_payload_and_decimal(self):
        from sus360.serving import read_candidate
        with tempfile.TemporaryDirectory() as path:
            bundle = fixture(Path(path))
            _,_,data = read_candidate(bundle)
            self.assertEqual(len(data["observations"]),6)
            self.assertTrue(all(isinstance(r[6], Decimal) for r in data["observations"]))


@unittest.skipUnless(find_spec("psycopg") and os.environ.get("SUS360_TEST_DSN"),
                     "set SUS360_TEST_DSN for a disposable PostgreSQL database")
class ServingIntegrationTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        import psycopg
        from sus360.serving import migrate, load
        cls.dsn = os.environ["SUS360_TEST_DSN"]
        with psycopg.connect(cls.dsn) as conn:
            # Refuse pre-existing application schemas rather than deleting any data.
            if conn.execute("SELECT count(*) FROM pg_namespace WHERE nspname IN ('internal_metadata','serving')").fetchone()[0]:
                raise RuntimeError("SUS360_TEST_DSN must point at a fresh disposable database")
        temp = tempfile.TemporaryDirectory()
        cls.addClassCleanup(temp.cleanup)
        cls.root = Path(temp.name)
        # Start from the base schema to prove API migration does not depend on PostGIS.
        cls.applied = migrate(cls.dsn, postgis=False)
        cls.bundle = fixture(cls.root)
        cls.first = load(cls.dsn, cls.bundle)

    @contextmanager
    def as_role(self, role):
        import psycopg
        from psycopg import sql
        with psycopg.connect(self.dsn) as conn:
            conn.execute(sql.SQL("SET LOCAL ROLE {}").format(sql.Identifier(role)))
            yield conn

    def test_migration_is_idempotent(self):
        from sus360.serving import migrate
        self.assertIn("001_serving.sql",self.applied)
        self.assertEqual(migrate(self.dsn,postgis=False),[])


    def test_api_migration_runs_on_fresh_database_without_postgis(self):
        import psycopg
        self.assertIn("001_serving.sql", self.applied)
        self.assertIn("002a_api_observation_reference_date.sql", self.applied)
        self.assertIn("003_api_public_views.sql", self.applied)
        self.assertNotIn("002_postgis.sql", self.applied)
        with psycopg.connect(self.dsn) as conn:
            recorded = {row[0] for row in conn.execute(
                "SELECT name FROM internal_metadata.schema_migrations").fetchall()}
            self.assertIn("002a_api_observation_reference_date.sql", recorded)
            self.assertIn("003_api_public_views.sql", recorded)
            columns = set(conn.execute("""SELECT table_name,column_name
                FROM information_schema.columns WHERE table_schema='serving'
                AND table_name IN ('releases','approved_observations')""").fetchall())
            expected = {("releases", name) for name in ("release_id", "approved_at", "candidate_id",
                "approval_evidence", "geo_version", "schema_version", "manifest_sha256",
                "period_start", "period_end_exclusive")}
            expected |= {("approved_observations", name) for name in (
                "release_id", "ibge7", "year", "indicator_id", "territorial_role", "category_code",
                "method_version", "value", "numerator", "denominator", "value_status", "reason_code",
                "reference_date", "unit", "temporal_basis", "evidence")}
            self.assertTrue(expected <= columns, f"API migration columns missing: {expected-columns}")
            column_info = {(row[0], row[1]): (row[2], row[3]) for row in conn.execute("""SELECT table_name,column_name,data_type,is_nullable
                FROM information_schema.columns WHERE table_schema='serving'
                AND table_name IN ('releases','approved_observations')""").fetchall()}
            expected_types = {
                ("releases", "release_id"): ("uuid", "NO"),
                ("releases", "candidate_id"): ("text", "NO"),
                ("releases", "approved_at"): ("timestamp with time zone", "NO"),
                ("releases", "approval_evidence"): ("text", "NO"),
                ("releases", "geo_version"): ("text", "YES"),
                ("releases", "schema_version"): ("text", "YES"),
                ("releases", "manifest_sha256"): ("text", "YES"),
                ("releases", "period_start"): ("date", "YES"),
                ("releases", "period_end_exclusive"): ("date", "YES"),
                ("approved_observations", "release_id"): ("uuid", "NO"),
                ("approved_observations", "ibge7"): ("text", "NO"),
                ("approved_observations", "year"): ("smallint", "NO"),
                ("approved_observations", "indicator_id"): ("text", "NO"),
                ("approved_observations", "territorial_role"): ("text", "NO"),
                ("approved_observations", "category_code"): ("text", "NO"),
                ("approved_observations", "method_version"): ("text", "NO"),
                ("approved_observations", "value"): ("numeric", "YES"),
                ("approved_observations", "numerator"): ("numeric", "YES"),
                ("approved_observations", "denominator"): ("numeric", "YES"),
                ("approved_observations", "value_status"): ("text", "NO"),
                ("approved_observations", "reason_code"): ("text", "YES"),
                ("approved_observations", "reference_date"): ("date", "YES"),
                ("approved_observations", "unit"): ("text", "YES"),
                ("approved_observations", "temporal_basis"): ("text", "YES"),
                ("approved_observations", "evidence"): ("jsonb", "NO"),
            }
            self.assertEqual({key: column_info.get(key) for key in expected_types}, expected_types)
            views = {row[0] for row in conn.execute("""SELECT viewname FROM pg_views
                WHERE schemaname='serving'""").fetchall()}
            self.assertTrue({"public_releases", "public_observations"} <= views)
            public_release_columns = {row[0] for row in conn.execute("""SELECT attname
                FROM pg_attribute WHERE attrelid='serving.public_releases'::regclass
                AND attnum>0 AND NOT attisdropped""").fetchall()}
            self.assertEqual(public_release_columns, {"release_id", "approved_at", "is_current", "geo_version",
                "schema_version", "manifest_sha256", "period_start", "period_end_exclusive"})
            public_observation_columns = {row[0] for row in conn.execute("""SELECT attname
                FROM pg_attribute WHERE attrelid='serving.public_observations'::regclass
                AND attnum>0 AND NOT attisdropped""").fetchall()}
            self.assertEqual(public_observation_columns, {name for table, name in expected
                                                           if table == "approved_observations"})
            self.assertTrue(conn.execute("""SELECT has_table_privilege('sus360_api_reader',
                'serving.public_observations','SELECT')""").fetchone()[0])
            self.assertTrue(conn.execute("""SELECT has_table_privilege('sus360_api_reader',
                'serving.public_releases','SELECT')""").fetchone()[0])
            self.assertFalse(conn.execute("""SELECT has_table_privilege('sus360_api_reader',
                'internal_metadata.candidate_observations','SELECT')""").fetchone()[0])

    @unittest.skipUnless(find_spec("httpx2"), "install the test extra for Starlette TestClient")
    def test_readiness_without_current_release_returns_503_over_http(self):
        from fastapi.testclient import TestClient
        from unittest.mock import patch
        from sus360.api import app
        with patch.dict(os.environ, {"SUS360_DATABASE_URL": self.dsn}):
            with TestClient(app, raise_server_exceptions=False) as client:
                response = client.get("/health/ready")
                self.assertEqual(response.status_code, 503)
                self.assertEqual(response.headers["content-type"], "application/problem+json")
                self.assertEqual(response.json()["code"], "NO_APPROVED_RELEASE")

    def test_load_repeats_without_duplicates(self):
        from sus360.serving import load
        self.assertEqual(self.first["outcome"],"new_candidate")
        self.assertEqual(load(self.dsn,self.bundle)["outcome"],"known_candidate")
        with self.as_role("sus360_loader_writer") as conn:
            self.assertEqual(conn.execute("SELECT count(*) FROM internal_metadata.candidate_observations").fetchone()[0],6)

    def test_public_reader_cannot_read_private_candidates(self):
        import psycopg
        with self.as_role("sus360_api_reader") as conn:
            self.assertEqual(conn.execute("SELECT count(*) FROM serving.current_observations").fetchone()[0],0)
            self.assertEqual(conn.execute("SELECT count(*) FROM serving.public_releases").fetchone()[0],0)
        with self.assertRaises(psycopg.errors.InsufficientPrivilege):
            with self.as_role("sus360_api_reader") as conn:
                conn.execute("SELECT * FROM internal_metadata.candidate_observations")

    @unittest.skipUnless(find_spec("httpx2"), "install the test extra for Starlette TestClient")
    def test_api_reads_only_synthetic_approved_release(self):
        import psycopg
        from fastapi.testclient import TestClient
        from unittest.mock import patch
        from sus360.api import app
        release_id = "00000000-0000-4000-8000-000000000123"
        evidence = [{"snapshot_id":"00000000-0000-4000-8000-000000000002","agency":"fixture","dataset":"fixture",
                     "url":"https://example.invalid/fixture","sha256":"e"*64,
                     "acquired_at":"2026-01-01T00:00:00Z","input_role":"fixture",
                     "source_partition":"fixture","transform_version":"fixture",
                     "query_sha256":"f"*64}]
        with psycopg.connect(self.dsn) as conn:
            conn.execute("INSERT INTO serving.releases(release_id,candidate_id,approved_at,approval_evidence,geo_version,schema_version,manifest_sha256,period_start,period_end_exclusive) VALUES (%s,%s,now(),'synthetic test fixture','geo-test','1',%s,'2023-01-01','2026-01-01')",
                         (release_id,self.first["candidate_id"],"a"*64))
            conn.execute("INSERT INTO serving.releases(release_id,candidate_id,approved_at,approval_evidence) VALUES (%s,%s,now(),'legacy incomplete synthetic fixture')",
                         ("00000000-0000-4000-8000-000000000124", self.first["candidate_id"]))
            conn.execute("INSERT INTO serving.releases(release_id,candidate_id,approved_at,approval_evidence,geo_version,schema_version,manifest_sha256,period_start,period_end_exclusive) VALUES (%s,%s,now()+interval '1 minute','synthetic second release','geo-test','1',%s,'2023-01-01','2026-01-01')",
                         ("00000000-0000-4000-8000-000000000125", self.first["candidate_id"], "b" * 64))
            conn.execute("INSERT INTO serving.approved_observations(release_id,ibge7,year,indicator_id,territorial_role,category_code,method_version,value,numerator,denominator,value_status,reference_date,unit,temporal_basis,evidence) VALUES (%s,'5208707',2024,'I07','service_location','all','fixture-v1',0.12345678,0,1000,'observed','2024-12-31','leitos/1000','december_stock',%s)",
                         (release_id,psycopg.types.json.Jsonb(evidence)))
            conn.execute("INSERT INTO serving.approved_observations(release_id,ibge7,year,indicator_id,territorial_role,category_code,method_version,value,numerator,denominator,value_status,reference_date,unit,temporal_basis,evidence) VALUES (%s,'5208707',2024,'I07','service_location','all','fixture-v2',0.22345678,0,1000,'observed','2024-12-31','leitos/1000','december_stock',%s)",
                         (release_id,psycopg.types.json.Jsonb(evidence)))
            conn.execute("INSERT INTO serving.approved_observations(release_id,ibge7,year,indicator_id,territorial_role,category_code,method_version,value,numerator,denominator,value_status,reference_date,unit,temporal_basis,evidence) VALUES (%s,'5208707',2024,'I07','service_location','all','fixture-v3',0.32345678,0,1000,'observed','2024-12-31','leitos/1000','december_stock',%s)",
                         (release_id,psycopg.types.json.Jsonb([{"snapshot_id": "not-a-uuid"}])))
            for method_version, value in (("fixture-v1", 0.42345678), ("fixture-v2", 0.52345678)):
                conn.execute("INSERT INTO serving.approved_observations(release_id,ibge7,year,indicator_id,territorial_role,category_code,method_version,value,numerator,denominator,value_status,reference_date,unit,temporal_basis,evidence) VALUES (%s,'3170206',2024,'I07','service_location','all',%s,%s,0,1000,'observed','2024-12-31','leitos/1000','december_stock',%s)",
                             (release_id, method_version, value, psycopg.types.json.Jsonb(evidence)))
            conn.execute("INSERT INTO serving.current_release(singleton,release_id) VALUES (true,%s)", (release_id,))
        try:
            with patch.dict(os.environ, {"SUS360_DATABASE_URL": self.dsn}):
                with TestClient(app, raise_server_exceptions=False) as client:
                    self.assertEqual(client.get("/health/ready").status_code, 200)
                    incomplete = client.get("/v1/releases/00000000-0000-4000-8000-000000000124")
                    self.assertEqual(incomplete.status_code, 503)
                    self.assertEqual(incomplete.json()["code"], "SERVING_SCHEMA_INCOMPLETE")
                    with psycopg.connect(self.dsn) as conn:
                        conn.execute("UPDATE serving.current_release SET release_id=%s WHERE singleton=true",
                                     ("00000000-0000-4000-8000-000000000124",))
                    not_ready = client.get("/health/ready")
                    self.assertEqual(not_ready.status_code, 503)
                    self.assertEqual(not_ready.json()["code"], "SERVING_SCHEMA_INCOMPLETE")
                    incomplete_observations = client.get("/v1/observations", params={
                        "release_id": "00000000-0000-4000-8000-000000000124",
                        "territory_id": "5208707", "indicator_id": "I07",
                        "year_from": 2024, "year_to": 2024})
                    self.assertEqual(incomplete_observations.status_code, 503)
                    with psycopg.connect(self.dsn) as conn:
                        conn.execute("UPDATE serving.current_release SET release_id=%s WHERE singleton=true",
                                     (release_id,))
                        conn.execute("DELETE FROM serving.releases WHERE release_id=%s",
                                     ("00000000-0000-4000-8000-000000000124",))
                    releases_first = client.get("/v1/releases", params={"limit": 1})
                    self.assertEqual(releases_first.status_code, 200, releases_first.text)
                    self.assertEqual(releases_first.json()["data"][0]["id"],
                                     "00000000-0000-4000-8000-000000000125")
                    releases_cursor = releases_first.json()["page"]["next_cursor"]
                    self.assertIsNotNone(releases_cursor)
                    releases_last = client.get("/v1/releases", params={"limit": 1, "cursor": releases_cursor})
                    self.assertEqual(releases_last.status_code, 200, releases_last.text)
                    self.assertEqual(releases_last.json()["data"][0]["id"], release_id)
                    self.assertIsNone(releases_last.json()["page"]["next_cursor"])
                    params = {"release_id": release_id, "territory_id": "5208707", "indicator_id": "I07",
                              "year_from": 2024, "year_to": 2024, "limit": 1}
                    first = client.get("/v1/observations", params=params)
                    self.assertEqual(first.status_code, 200, first.text)
                    self.assertEqual(first.headers["content-type"], "application/json")
                    self.assertEqual(first.json()["data"][0]["method_version"], "fixture-v1")
                    self.assertEqual(len(first.json()["data"][0]["evidence"]), 1)
                    cursor = first.json()["page"]["next_cursor"]
                    self.assertIsNotNone(cursor)
                    tampered = client.get("/v1/observations", params={**params, "cursor": "A" + cursor})
                    self.assertEqual(tampered.status_code, 422)
                    mismatch = client.get("/v1/observations", params={
                        **params, "territory_id": "3170206", "cursor": cursor})
                    self.assertEqual(mismatch.status_code, 422)
                    second = client.get("/v1/observations", params={**params, "cursor": cursor})
                    self.assertEqual(second.status_code, 200, second.text)
                    self.assertEqual(second.json()["data"][0]["method_version"], "fixture-v2")
                    third_cursor = second.json()["page"]["next_cursor"]
                    self.assertIsNotNone(third_cursor)
                    invalid = client.get("/v1/observations", params={**params, "cursor": third_cursor})
                    self.assertEqual(invalid.status_code, 503)
                    self.assertEqual(invalid.json()["code"], "APPROVED_EVIDENCE_INVALID")
                    self.assertNotIn("not-a-uuid", invalid.text)

                    with psycopg.connect(self.dsn) as conn:
                        conn.execute("INSERT INTO serving.approved_observations(release_id,ibge7,year,indicator_id,territorial_role,category_code,method_version,value,value_status,unit,temporal_basis,evidence) VALUES (%s,'5208707',2024,'I07','service_location','all','fixture-null-unit',0.12345678,'observed',NULL,'december_stock',%s)",
                                     (release_id, psycopg.types.json.Jsonb(evidence)))
                    null_unit = client.get("/v1/observations", params={**params, "method_version": "fixture-null-unit"})
                    self.assertEqual(null_unit.status_code, 503)
                    self.assertEqual(null_unit.json()["code"], "APPROVED_OBSERVATION_METADATA_INVALID")
                    self.assertNotIn("fixture-null-unit", null_unit.text)

                    valid_params = {**params, "territory_id": "3170206"}
                    valid_first = client.get("/v1/observations", params=valid_params)
                    self.assertEqual(valid_first.status_code, 200, valid_first.text)
                    self.assertEqual(valid_first.json()["data"][0]["method_version"], "fixture-v1")
                    valid_cursor = valid_first.json()["page"]["next_cursor"]
                    self.assertIsNotNone(valid_cursor)
                    valid_last = client.get("/v1/observations", params={**valid_params, "cursor": valid_cursor})
                    self.assertEqual(valid_last.status_code, 200, valid_last.text)
                    self.assertEqual(valid_last.json()["data"][0]["method_version"], "fixture-v2")
                    self.assertIsNone(valid_last.json()["page"]["next_cursor"])

                    unicode_method = "😀" * 100
                    unicode_category = "😀" * 64
                    with psycopg.connect(self.dsn) as conn:
                        for year, value in ((2023, 0.62345678), (2024, 0.72345678)):
                            conn.execute("INSERT INTO serving.approved_observations(release_id,ibge7,year,indicator_id,territorial_role,category_code,method_version,value,numerator,denominator,value_status,reference_date,unit,temporal_basis,evidence) VALUES (%s,'3170206',%s,'I07','service_location',%s,%s,%s,0,1000,'observed',%s,'leitos/1000','december_stock',%s)",
                                         (release_id, year, unicode_category, unicode_method, value,
                                          date(year, 12, 31), psycopg.types.json.Jsonb(evidence)))
                    unicode_params = {"release_id": release_id, "territory_id": "3170206",
                                      "indicator_id": "I07", "year_from": 2023, "year_to": 2024,
                                      "category_code": unicode_category, "limit": 1}
                    unicode_first = client.get("/v1/observations", params=unicode_params)
                    self.assertEqual(unicode_first.status_code, 200, unicode_first.text)
                    unicode_cursor = unicode_first.json()["page"]["next_cursor"]
                    self.assertIsNotNone(unicode_cursor)
                    self.assertLessEqual(len(unicode_cursor), 2048)
                    unicode_second = client.get("/v1/observations",
                                                params={**unicode_params, "cursor": unicode_cursor})
                    self.assertEqual(unicode_second.status_code, 200, unicode_second.text)
                    self.assertEqual(unicode_second.json()["data"][0]["period"]["start"], "2024-01-01")
                    self.assertIsNone(unicode_second.json()["page"]["next_cursor"])
                    filtered_unicode_params = {**unicode_params, "method_version": unicode_method}
                    filtered_first = client.get("/v1/observations", params=filtered_unicode_params)
                    self.assertEqual(filtered_first.status_code, 200, filtered_first.text)
                    filtered_cursor = filtered_first.json()["page"]["next_cursor"]
                    self.assertIsNotNone(filtered_cursor)
                    filtered_last = client.get("/v1/observations",
                                               params={**filtered_unicode_params, "cursor": filtered_cursor})
                    self.assertEqual(filtered_last.status_code, 200, filtered_last.text)
                    self.assertEqual(filtered_last.json()["data"][0]["period"]["start"], "2024-01-01")
                    self.assertIsNone(filtered_last.json()["page"]["next_cursor"])

                    private = client.get("/v1/releases/00000000-0000-4000-8000-000000000099")
                    self.assertEqual(private.status_code, 404)
                    pool = client.app.state.service.repo.pool
                    with pool.connection() as conn:
                        self.assertEqual(conn.execute("SELECT current_user").fetchone()[0], "sus360_api_reader")
                        self.assertEqual(conn.execute("SHOW transaction_read_only").fetchone()[0], "on")
                        with self.assertRaises(psycopg.errors.InsufficientPrivilege):
                            conn.execute("SELECT * FROM internal_metadata.candidate_observations")
        finally:
            with psycopg.connect(self.dsn) as conn:
                conn.execute("DELETE FROM serving.current_release WHERE release_id IN (%s,%s,%s)",
                             (release_id, "00000000-0000-4000-8000-000000000124",
                              "00000000-0000-4000-8000-000000000125"))
                conn.execute("DELETE FROM serving.approved_observations WHERE release_id IN (%s,%s,%s)",
                             (release_id, "00000000-0000-4000-8000-000000000124",
                              "00000000-0000-4000-8000-000000000125"))
                conn.execute("DELETE FROM serving.releases WHERE release_id IN (%s,%s,%s)",
                             (release_id, "00000000-0000-4000-8000-000000000124",
                              "00000000-0000-4000-8000-000000000125"))

    def test_loader_cannot_approve_or_mutate_candidates(self):
        import psycopg
        with self.assertRaises(psycopg.errors.InsufficientPrivilege):
            with self.as_role("sus360_loader_writer") as conn:
                conn.execute("INSERT INTO serving.current_release(release_id) VALUES (gen_random_uuid())")
        with self.assertRaises(psycopg.errors.InsufficientPrivilege):
            with self.as_role("sus360_loader_writer") as conn:
                conn.execute("DELETE FROM internal_metadata.candidates")

    def test_invalid_observation_rolls_back_whole_load(self):
        import psycopg
        from sus360.serving import load
        bad = fixture(self.root,revision="invalid",invalid=True)
        with self.assertRaises(psycopg.errors.CheckViolation):
            load(self.dsn,bad)
        with self.as_role("sus360_loader_writer") as conn:
            self.assertEqual(conn.execute("SELECT count(*) FROM internal_metadata.candidates WHERE candidate_id=%s",(bad.name,)).fetchone()[0],0)
            self.assertEqual(conn.execute("SELECT count(*) FROM internal_metadata.candidate_observations").fetchone()[0],6)

    def test_conflicting_manifest_not_overwritten(self):
        from sus360.serving import ServingError, load
        other = self.root/"copy"/self.bundle.name
        shutil.copytree(self.bundle,other)
        path = other/"manifest.json"
        metadata = json.loads(path.read_bytes())
        metadata["dbt_tests_passed"] += 1
        path.write_bytes(json_bytes(metadata))
        with self.assertRaisesRegex(ServingError,"CANDIDATE_MANIFEST_CONFLICT"):
            load(self.dsn,other)

    @unittest.skipUnless(os.environ.get("SUS360_TEST_POSTGIS")=="1","requires PostGIS service")
    def test_postgis_geometry_scaffold(self):
        import psycopg
        from sus360.serving import migrate
        self.assertEqual(migrate(self.dsn, postgis=True), ["002_postgis.sql", "005_geospatial.sql"])
        with psycopg.connect(self.dsn) as conn:
            self.assertTrue(conn.execute("SELECT postgis_version()").fetchone()[0])
            self.assertEqual(conn.execute("SELECT count(*) FROM internal_metadata.territory_geometry").fetchone()[0],0)
            self.assertIsNotNone(conn.execute("SELECT to_regclass('internal_metadata.territory_geometry_gist')").fetchone()[0])
            # Synthetic geometry checks only, rolled back at end.
            conn.execute("""INSERT INTO internal_metadata.territory_geometry VALUES
                ('fixture','5208707',repeat('a',64),
                ST_GeomFromText('MULTIPOLYGON(((-1 -1,0 -1,0 0,-1 -1)))',4674))""")
            self.assertEqual(conn.execute("SELECT ST_SRID(geom) FROM internal_metadata.territory_geometry WHERE geometry_version='fixture'").fetchone()[0],4674)
            conn.rollback()


@unittest.skipUnless(find_spec("psycopg") and os.environ.get("SUS360_GEO_TEST_DSN"),
                     "set SUS360_GEO_TEST_DSN to a fresh disposable PostGIS database")
class GeographyPostGISIntegrationTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        import psycopg
        from sus360.serving import migrate
        cls.dsn = os.environ["SUS360_GEO_TEST_DSN"]
        with psycopg.connect(cls.dsn) as conn:
            if conn.execute("SELECT count(*) FROM pg_namespace WHERE nspname IN ('internal_metadata','serving')").fetchone()[0]:
                raise RuntimeError("SUS360_GEO_TEST_DSN must point at a fresh disposable database")
        cls.applied = migrate(cls.dsn, postgis=True)

    def test_geospatial_migration_is_idempotent_and_public_reader_cannot_see_candidates(self):
        import psycopg
        from psycopg.errors import InsufficientPrivilege
        from sus360.serving import migrate
        self.assertIn("005_geospatial.sql", self.applied)
        self.assertEqual(migrate(self.dsn, postgis=True), [])
        with psycopg.connect(self.dsn) as conn:
            conn.execute("SET LOCAL ROLE sus360_api_reader")
            self.assertEqual(conn.execute("SELECT count(*) FROM serving.public_geography_versions").fetchone()[0], 0)
            with self.assertRaises(InsufficientPrivilege):
                conn.execute("SELECT count(*) FROM internal_metadata.geo_candidates").fetchone()
            conn.rollback()
            conn.execute("SET LOCAL ROLE sus360_geo_loader")
            self.assertEqual(conn.execute("SELECT count(*) FROM internal_metadata.geo_candidates").fetchone()[0], 0)
            with self.assertRaises(InsufficientPrivilege):
                conn.execute("SELECT count(*) FROM serving.territory_geometries").fetchone()

    def test_new_geospatial_relations_are_version_keyed_and_have_spatial_indexes(self):
        import psycopg
        with psycopg.connect(self.dsn) as conn:
            columns = {row[0] for row in conn.execute("""SELECT column_name
                FROM information_schema.columns WHERE table_schema='serving'
                AND table_name='territory_geometries'""").fetchall()}
            self.assertTrue({"geo_version", "territory_id", "geom", "geom_low", "geom_medium", "geom_high"} <= columns)
            indexes = {row[0] for row in conn.execute("""SELECT indexname FROM pg_indexes
                WHERE schemaname='serving' AND tablename='territory_geometries'""").fetchall()}
            self.assertIn("territory_geometries_geom_gist", indexes)

    def test_postgis_candidate_rejects_null_parent_in_hierarchy_constraint(self):
        import psycopg
        from psycopg.errors import CheckViolation
        from psycopg.types.json import Jsonb
        with psycopg.connect(self.dsn) as conn:
            conn.execute("SET LOCAL ROLE sus360_geo_loader")
            conn.execute("""INSERT INTO internal_metadata.geo_candidates
                (candidate_id,geo_version,source_version,manifest_sha256,manifest,feature_count)
                VALUES (%s,%s,'2024',%s,%s,1)""",
                ("b" * 64, "ibge-mmd-2024-bbbbbbbbbbbbbbbb", "a" * 64, Jsonb({"fixture": True})))
            with self.assertRaises(CheckViolation):
                conn.execute("""INSERT INTO internal_metadata.geo_candidate_geometries
                    (candidate_id,geo_version,territory_id,territory_level,parent_id,territory_name,
                     source_sha256,feature_sha256,geom,geom_low,geom_medium,geom_high)
                    VALUES (%s,%s,'52','state',NULL,'fixture',%s,%s,
                    ST_Multi(ST_SetSRID(ST_GeomFromText('POLYGON((0 0,1 0,0 1,0 0))'),4326)),
                    ST_Multi(ST_SetSRID(ST_GeomFromText('POLYGON((0 0,1 0,0 1,0 0))'),4326)),
                    ST_Multi(ST_SetSRID(ST_GeomFromText('POLYGON((0 0,1 0,0 1,0 0))'),4326)),
                    ST_Multi(ST_SetSRID(ST_GeomFromText('POLYGON((0 0,1 0,0 1,0 0))'),4326)))""",
                    ("b" * 64, "ibge-mmd-2024-bbbbbbbbbbbbbbbb", "c" * 64, "d" * 64))
            conn.rollback()

    @unittest.skipUnless(find_spec("geopandas") and find_spec("pyogrio")
                         and find_spec("pyproj") and find_spec("shapely")
                         and find_spec("httpx2"),
                         "install the test and geospatial extras for the Bronze-to-GeoJSON integration")
    def test_synthetic_shapefile_silver_private_postgis_approval_api_geojson(self):
        from concurrent.futures import ThreadPoolExecutor
        from io import BytesIO
        from unittest.mock import patch
        import geopandas as gpd
        from shapely.geometry import Polygon
        from fastapi.testclient import TestClient
        import psycopg
        from sus360 import geospatial
        from sus360.bronze import digest
        from sus360.geospatial import build_candidate, load_candidate, approve_candidate

        def archive_for(kind, frame, temp_root):
            from zipfile import ZipFile
            source = geospatial.SOURCES[kind]
            shp_path = temp_root / source["shapefile"]
            frame.to_file(shp_path, driver="ESRI Shapefile", engine="pyogrio", encoding="UTF-8")
            content = BytesIO()
            with ZipFile(content, "w") as archive:
                for path in sorted(temp_root.glob(shp_path.stem + ".*")):
                    archive.write(path, path.name)
            return content.getvalue()

        polygon = Polygon([(-50, -20), (-49.99, -20), (-50, -19.99), (-50, -20)])
        state_rows = gpd.GeoDataFrame(
            {"CD_UF": ["31", "52"], "NM_UF": ["Minas Fixture", "Goiás Fixture"]},
            geometry=[polygon, polygon], crs="EPSG:4674")
        municipality_rows = gpd.GeoDataFrame(
            {"CD_MUN": ["3170206", "5208707"], "NM_MUN": ["Uberlândia Fixture", "Goiânia Fixture"],
             "CD_UF": ["31", "52"]}, geometry=[polygon, polygon], crs="EPSG:4674")
        country_rows = gpd.GeoDataFrame({"fixture": ["Brasil"]}, geometry=[polygon], crs="EPSG:4674")

        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            with patch.object(geospatial, "EXPECTED_COUNTS",
                              {"country": 1, "state": 2, "municipality": 2}), \
                 patch.object(geospatial, "STATE_CODES", frozenset({"31", "52"})):
                for kind, frame in (("country", country_rows), ("state", state_rows),
                                    ("municipality", municipality_rows)):
                    archive_root = root / f"zip-{kind}"
                    archive_root.mkdir()
                    payload = archive_for(kind, frame, archive_root)
                    geospatial.persist_bronze_archive(
                        root / "bronze", kind, payload, "2026-12-27T00:00:00+00:00")
                manifest = build_candidate(root / "bronze", root / "silver")
                with psycopg.connect(self.dsn) as conn:
                    self.assertFalse(conn.execute("""SELECT has_table_privilege(
                        'sus360_geo_loader','internal_metadata.geo_candidates','UPDATE')""").fetchone()[0])
                    self.assertFalse(conn.execute("""SELECT has_table_privilege(
                        'sus360_geo_loader','internal_metadata.geo_candidate_geometries','UPDATE')""").fetchone()[0])
                candidate_folder = root / "silver" / manifest["candidate_id"]
                load_failures = []
                sequential_id = None
                try:
                    sequential_id = load_candidate(self.dsn, candidate_folder)
                except Exception as exc:
                    load_failures.append(f"sequential load: {type(exc).__name__}: {exc}")
                with ThreadPoolExecutor(max_workers=2) as workers:
                    try:
                        loaded_ids = list(workers.map(
                            lambda _: load_candidate(self.dsn, candidate_folder), range(2)))
                    except Exception as exc:
                        loaded_ids = []
                        load_failures.append(f"concurrent load: {type(exc).__name__}: {exc}")
                if load_failures:
                    self.fail("PostGIS candidate load diagnostics:\n" + "\n".join(load_failures))
                self.assertEqual(sequential_id, manifest["candidate_id"])
                self.assertEqual(loaded_ids, [manifest["candidate_id"]] * 2)
                approved = approve_candidate(
                    self.dsn, loaded_ids[0], "Synthetic integration approval evidence for fixture.",
                    "synthetic-test")
            self.assertEqual(approved["geo_version"], manifest["geo_version"])
            with patch.dict(os.environ, {"SUS360_DATABASE_URL": self.dsn}):
                from sus360.api import app
                with TestClient(app, raise_server_exceptions=False) as client:
                    response = client.get(
                        f"/v1/geographies/{manifest['geo_version']}/features",
                        params={"level": "municipality", "simplification": "low",
                                "territory_ids": ["3170206", "5208707"]})
            self.assertEqual(response.status_code, 200, response.text)
            self.assertEqual(response.headers["content-type"], "application/geo+json")
            body = response.content
            self.assertEqual(digest(body), response.headers["etag"].removeprefix('W/"').removesuffix('"'))
            payload = json.loads(body)
            self.assertEqual({feature["id"] for feature in payload["features"]},
                             {"3170206", "5208707"})


if __name__ == "__main__":
    unittest.main()
