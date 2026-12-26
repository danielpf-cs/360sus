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


@unittest.skipUnless(find_spec("psycopg"), "install .[serving]")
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
        cls.applied = migrate(cls.dsn, postgis=os.environ.get("SUS360_TEST_POSTGIS")=="1")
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
        self.assertEqual(migrate(self.dsn,postgis=os.environ.get("SUS360_TEST_POSTGIS")=="1"),[])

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

    def test_api_reads_only_synthetic_approved_release(self):
        import psycopg
        from sus360.database import ReadPool
        from sus360.database import DatabaseUnavailable
        from sus360.repositories import ServingRepository
        from sus360.services import ServingService
        release_id = "00000000-0000-4000-8000-000000000123"
        evidence = [{"snapshot_id":"fixture","agency":"fixture","dataset":"fixture",
                     "url":"https://example.invalid/fixture","sha256":"e"*64,
                     "acquired_at":"2026-01-01T00:00:00Z","input_role":"fixture",
                     "source_partition":"fixture","transform_version":"fixture",
                     "query_sha256":"f"*64}]
        with psycopg.connect(self.dsn) as conn:
            conn.execute("INSERT INTO serving.releases(release_id,candidate_id,approved_at,approval_evidence,geo_version,schema_version,manifest_sha256,period_start,period_end_exclusive) VALUES (%s,%s,now(),'synthetic test fixture','geo-test','1',%s,'2024-01-01','2025-01-01')",
                         (release_id,self.first["candidate_id"],"a"*64))
            conn.execute("INSERT INTO serving.approved_observations(release_id,ibge7,year,indicator_id,territorial_role,category_code,method_version,value,numerator,denominator,value_status,reference_date,unit,temporal_basis,evidence) VALUES (%s,'5208707',2024,'I07','service_location','all','fixture-v1',0.12345678,0,1000,'observed','2024-12-31','leitos/1000','december_stock',%s)",
                         (release_id,psycopg.types.json.Jsonb(evidence)))
            conn.execute("INSERT INTO serving.current_release(singleton,release_id) VALUES (true,%s)", (release_id,))
        pool = ReadPool(self.dsn)
        try:
            service = ServingService(ServingRepository(pool))
            result = service.list_observations(
                release_id=__import__('uuid').UUID(release_id), territory_id="5208707", indicator_id="I07",
                year_from=2024, year_to=2024, method_version=None, category_code="all",
                territorial_role=None, period_kind="year", limit=50, cursor=None)
            self.assertEqual(result["data"][0]["value"], "0.12345678")
            self.assertEqual(len(result["data"][0]["evidence"]), 1)
            with self.assertRaises(DatabaseUnavailable):
                with pool.connection() as conn:
                    conn.execute("SELECT * FROM internal_metadata.candidate_observations")
        finally:
            pool.close()
            with psycopg.connect(self.dsn) as conn:
                conn.execute("DELETE FROM serving.current_release WHERE release_id=%s", (release_id,))
                conn.execute("DELETE FROM serving.approved_observations WHERE release_id=%s", (release_id,))
                conn.execute("DELETE FROM serving.releases WHERE release_id=%s", (release_id,))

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


if __name__ == "__main__":
    unittest.main()
