"""M2.3: explicit transactional approval and versioned catalog.

All data in these tests is synthetic. PostgreSQL integration tests require
SUS360_TEST_DSN to point at a fresh disposable database, never the principal DB.
"""
from __future__ import annotations

from concurrent.futures import ThreadPoolExecutor
from contextlib import contextmanager
from datetime import date
from decimal import Decimal
from importlib.util import find_spec
import json
import os
from pathlib import Path
from threading import Barrier, Event
import tempfile
import unittest
from urllib.parse import urlsplit, urlunsplit
from uuid import UUID, uuid4, uuid5, NAMESPACE_URL

from sus360.approval import (ApprovalError, LOCK_KEY, parse_catalog,
                             _evidence_by_lineage)
from sus360.bronze import digest, json_bytes
from sus360.gold import project_hashes

PYCOPG = find_spec("psycopg") is not None
HTTP_AVAILABLE = find_spec("httpx2") is not None
INTEGRATION = PYCOPG and bool(os.environ.get("SUS360_TEST_DSN"))
PILOT = ("5208707", "3170206")
INDICATORS = ("I01", "I06", "I07")
EVIDENCE_TEXT = "Synthetic M2.3 approval evidence: homologation fixture, not real data."
APPROVER = "synthetic-approver-m23"


def synthetic_catalog(tag: str, *, name_a: str = "Synthetic Municipality A",
                      extra_not_approved: bool = False,
                      geo_version: str = "synthetic-geo-m23-v1") -> dict:
    """Build an explicitly synthetic catalog matching the synthetic candidate lineage."""
    def h(value: str) -> str:
        return digest(f"{tag}:{value}".encode())

    snapshot = lambda label: str(uuid5(NAMESPACE_URL, f"urn:360sus:synthetic:{tag}:{label}"))
    indicators = [
        {"indicator_id": "I01", "method_version": "pilot-gold-v1",
         "title": "Synthetic resident population",
         "description": "Synthetic fixture definition; not a homologated indicator.",
         "unit": "persons", "formula": "population", "period_kind": "year",
         "temporal_basis": "annual_estimate", "territorial_role": "resident",
         "aggregation_rule": "sum", "categories": [], "approval_status": "approved",
         "limitations": ["Synthetic fixture; no official homologation."]},
        {"indicator_id": "I06", "method_version": "pilot-gold-v1",
         "title": "Synthetic SUS beds",
         "description": "Synthetic fixture definition; not a homologated indicator.",
         "unit": "beds", "formula": "sus_beds", "period_kind": "year",
         "temporal_basis": "december_stock", "territorial_role": "service_location",
         "aggregation_rule": "sum", "categories": [], "approval_status": "approved",
         "limitations": ["Synthetic fixture; no official homologation."]},
        {"indicator_id": "I07", "method_version": "pilot-gold-v1",
         "title": "Synthetic SUS beds per thousand residents",
         "description": "Synthetic fixture definition; not a homologated indicator.",
         "unit": "beds/1000", "formula": "1000 * sus_beds / population",
         "period_kind": "year", "temporal_basis": "december_stock",
         "territorial_role": "service_location", "aggregation_rule": "ratio_of_sums",
         "categories": [], "approval_status": "approved",
         "limitations": ["Synthetic fixture; no official homologation."]},
    ]
    if extra_not_approved:
        indicators.append({"indicator_id": "I02", "method_version": "pilot-gold-v1",
                           "title": "Synthetic unapproved indicator",
                           "description": "Declared but not approved in this fixture.",
                           "unit": "BRL", "formula": "not approved", "period_kind": "year",
                           "temporal_basis": "accumulated", "territorial_role": "declaring_entity",
                           "aggregation_rule": "none", "categories": [],
                           "approval_status": "not_approved",
                           "limitations": ["Not approved; no values published."]})
    return {
        "geo_version": geo_version, "schema_version": "m23-synthetic-v1",
        "territories": [
            {"territory_id": "5208707", "name": name_a, "level": "municipality",
             "parent_id": "52", "ibge_code": "5208707",
             "valid_from": "2024-01-01", "valid_to": None},
            {"territory_id": "3170206", "name": "Synthetic Municipality B",
             "level": "municipality", "parent_id": "31", "ibge_code": "3170206",
             "valid_from": "2024-01-01", "valid_to": None},
            {"territory_id": "52", "name": "Synthetic State GO", "level": "state",
             "parent_id": None, "ibge_code": None,
             "valid_from": "2024-01-01", "valid_to": None},
            {"territory_id": "31", "name": "Synthetic State MG", "level": "state",
             "parent_id": None, "ibge_code": None,
             "valid_from": "2024-01-01", "valid_to": None},
        ],
        "indicator_definitions": indicators,
        "sources": [
            {"source_id": "S_POP", "agency": "Synthetic population agency",
             "dataset": "synthetic population fixture",
             "url": "https://example.invalid/synthetic-population",
             "attribution": "Synthetic fixture attribution", "terms_status": "approved",
             "license": None},
            {"source_id": "S_BEDS", "agency": "Synthetic beds agency",
             "dataset": "synthetic beds fixture",
             "url": "https://example.invalid/synthetic-beds",
             "attribution": "Synthetic fixture attribution", "terms_status": "approved",
             "license": None},
        ],
        "source_snapshots": [
            {"snapshot_id": snapshot("geo-52"), "source_id": "S_BEDS",
             "sha256": h("geo-52"), "acquired_at": "2026-01-01T00:00:00+00:00",
             "source_partition": "municipalities-uf-52", "input_role": "geography"},
            {"snapshot_id": snapshot("geo-31"), "source_id": "S_BEDS",
             "sha256": h("geo-31"), "acquired_at": "2026-01-01T00:00:00+00:00",
             "source_partition": "municipalities-uf-31", "input_role": "geography"},
            {"snapshot_id": snapshot("pop"), "source_id": "S_POP",
             "sha256": h("pop"), "acquired_at": "2026-01-01T00:00:00+00:00",
             "source_partition": "population-2024-pilot", "input_role": "population"},
            {"snapshot_id": snapshot("beds"), "source_id": "S_BEDS",
             "sha256": h("beds"), "acquired_at": "2026-01-01T00:00:00+00:00",
             "source_partition": "beds-2024", "input_role": "beds"},
        ],
    }


def synthetic_candidate(conn, tag: str, *, missing_i01: bool = False):
    """Insert a synthetic private candidate with full lineage and coverage."""
    def h(value: str) -> str:
        return digest(f"{tag}:{value}".encode())

    silver = h("silver")
    identity = {"transform_version": "gold-pilot-v1", "silver_bundle_id": silver,
                "project_hashes": project_hashes(Path(__file__).resolve().parents[1] / "dbt"),
                "synthetic_fixture": tag}
    candidate_id = digest(json_bytes(identity))
    obs_rows = [(code, ind) for code in PILOT for ind in INDICATORS]
    lineage_rows = sum(2 if ind == "I01" else 3 if ind == "I07" else 2
                       for _, ind in obs_rows)
    manifest = {"bundle_id": candidate_id, "identity": identity,
                "publication_status": "not_approved", "dbt_tests_passed": 15,
                "tables": {"observations": {"rows": len(obs_rows)},
                           "observation_lineage": {"rows": lineage_rows},
                           "coverage": {"rows": len(INDICATORS)}}}
    conn.execute("""INSERT INTO internal_metadata.candidates(candidate_id,manifest_sha256,manifest)
        VALUES (%s,%s,%s)""", (candidate_id, digest(json_bytes(manifest)), json.dumps(manifest)))
    for code, ind in obs_rows:
        key = h(f"{code}:{ind}")
        is_missing = missing_i01 and ind == "I01" and code == "3170206"
        value = None if is_missing else {"I01": Decimal(1000), "I06": Decimal(0),
                                         "I07": Decimal("0.12345678")}[ind]
        numerator = None if is_missing else (Decimal("123.45678") if ind == "I07" else None)
        denominator = None if is_missing else (Decimal("1000") if ind == "I07" else None)
        status = "missing" if is_missing else "provisional"
        reason = "INPUT_MISSING" if is_missing else "EXTERNAL_RECONCILIATION_PENDING"
        reference = None if is_missing or ind != "I01" else date(2024, 7, 1)
        conn.execute("""INSERT INTO internal_metadata.candidate_observations(
            candidate_id,ibge7,year,indicator_id,territorial_role,category_code,method_version,
            value,numerator,denominator,reference_date,value_status,reason_code,
            silver_bundle_id,lineage_key) VALUES (%s,%s,2024,%s,%s,'all','pilot-gold-v1',
            %s,%s,%s,%s,%s,%s,%s,%s)""",
            (candidate_id, code, ind, "resident" if ind == "I01" else "service_location",
             value, numerator, denominator, reference, status, reason, silver, key))
        roles = [("geography", "municipalities-uf-" + code[:2], h("geo-" + code[:2]))]
        if ind in ("I01", "I07"):
            roles.append(("population", "population-2024-pilot", h("pop")))
        if ind in ("I06", "I07"):
            roles.append(("beds", "beds-2024", h("beds")))
        for role, partition, sha in roles:
            conn.execute("""INSERT INTO internal_metadata.candidate_lineage(
                candidate_id,lineage_key,input_role,source_partition,source_sha256)
                VALUES (%s,%s,%s,%s,%s)""", (candidate_id, key, role, partition, sha))
    for ind in INDICATORS:
        subset = [row for row in obs_rows if row[1] == ind]
        eligible = len(subset)
        provisional = eligible - (1 if (missing_i01 and ind == "I01") else 0)
        conn.execute("""INSERT INTO internal_metadata.candidate_coverage(
            candidate_id,indicator_id,year,scope,expected_count,eligible_count,
            provisional_count,missing_count,approved_count)
            VALUES (%s,%s,2024,%s,%s,%s,%s,%s,0)""",
            (candidate_id, ind, "two_municipality_pilot",
             eligible, eligible, provisional, eligible - provisional))
    return candidate_id


def login_dsn(base: str, user: str) -> str:
    parts = urlsplit(base)
    host = parts.hostname
    port = f":{parts.port}" if parts.port else ""
    return urlunsplit(("postgresql", f"{user}:fixture_only@{host}{port}", parts.path, "", ""))


@unittest.skipUnless(PYCOPG, "install project runtime dependencies")
class CatalogValidationUnitTests(unittest.TestCase):
    def test_valid_synthetic_catalog_parses(self):
        catalog = parse_catalog(synthetic_catalog("unit-valid", extra_not_approved=True))
        self.assertEqual(len(catalog["territories"]), 4)
        self.assertEqual(len(catalog["indicator_definitions"]), 4)

    def test_catalog_rejects_invented_or_malformed_metadata(self):
        base = synthetic_catalog("unit-bad")
        cases = [
            ("CATALOG_INVALID_JSON", "{broken"),
            ("CATALOG_SCHEMA_INVALID", json.dumps({**base, "unexpected": 1})),
            ("CATALOG_TERRITORY_INVALID", json.dumps({**base, "territories": [
                {**base["territories"][0], "ibge_code": None}]})),
            ("CATALOG_TERRITORY_OVERLAP", json.dumps({**base, "territories": [
                base["territories"][0], {**base["territories"][0],
                                         "territory_id": "5208708", "valid_from": "2024-06-01"}]})),
            ("CATALOG_INDICATOR_DUPLICATE", json.dumps({**base, "indicator_definitions": [
                base["indicator_definitions"][0], base["indicator_definitions"][0]]})),
            ("CATALOG_INDICATOR_APPROVAL_METADATA_MISSING", json.dumps({**base,
                "indicator_definitions": [{**base["indicator_definitions"][0], "unit": None}]
                + base["indicator_definitions"][1:]})),
            ("CATALOG_SNAPSHOT_SOURCE_MISSING", json.dumps({**base, "source_snapshots": [
                {**base["source_snapshots"][0], "source_id": "S_UNKNOWN"}]})),
        ]
        for code, payload in cases:
            with self.subTest(code=code), self.assertRaises(ApprovalError) as caught:
                parse_catalog(payload)
            self.assertEqual(caught.exception.code, code)
        self.assertEqual(parse_catalog(json_bytes(base)), base)

    def test_evidence_has_stable_hash_and_complete_schema(self):
        from sus360.schemas import Evidence
        catalog = parse_catalog(synthetic_catalog("unit-evidence"))
        snapshots = {(p["input_role"], p["source_partition"], p["sha256"]):
                     {**p, "source_ref": next(s for s in catalog["sources"]
                                              if s["source_id"] == p["source_id"])}
                     for p in catalog["source_snapshots"]}
        lineage = {"key1": {
            "geography": snapshots[("geography", "municipalities-uf-52",
                                    synthetic_catalog("unit-evidence")["source_snapshots"][0]["sha256"])],
            "population": snapshots[("population", "population-2024-pilot",
                                     digest("unit-evidence:pop".encode()))],
        }}
        result = _evidence_by_lineage(lineage, {}, "a" * 64, "gold-pilot-v1")
        self.assertEqual(len(result["key1"]), 2)
        for item in result["key1"]:
            Evidence.model_validate(item)
            self.assertEqual(len(item["query_sha256"]), 64)

    def test_source_contract_preserves_optional_license(self):
        from sus360.schemas import Source
        source = Source.model_validate({
            "id": "S_SYNTH", "agency": "Synthetic agency", "dataset": "Synthetic data",
            "url": "https://example.invalid/data", "attribution": "Synthetic fixture",
            "terms_status": "pending", "license": None, "latest_approved_snapshot": None,
        })
        self.assertIsNone(source.license)

    def test_invalid_approval_inputs_are_rejected_before_database(self):
        from sus360.approval import approve
        catalog = synthetic_catalog("unit-input")
        for kwargs, code in [
            ({"candidate_id": "bad", "approval_evidence": EVIDENCE_TEXT, "catalog_metadata": catalog},
             "CANDIDATE_ID_INVALID"),
            ({"candidate_id": "a" * 64, "approval_evidence": "short",
              "catalog_metadata": catalog}, "APPROVAL_EVIDENCE_MISSING"),
            ({"candidate_id": "a" * 64, "approval_evidence": EVIDENCE_TEXT,
              "catalog_metadata": "{bad"}, "CATALOG_INVALID_JSON"),
            ({"candidate_id": "a" * 64, "approval_evidence": EVIDENCE_TEXT,
              "catalog_metadata": catalog, "hooks": {"unknown": lambda: None}},
             "INTERNAL_HOOK_INVALID"),
        ]:
            with self.subTest(code=code), self.assertRaises(ApprovalError) as caught:
                approve("postgresql://invalid", **kwargs)
            self.assertEqual(caught.exception.code, code)


@unittest.skipUnless(INTEGRATION,
                     "set SUS360_TEST_DSN for a disposable PostgreSQL database")
class ApprovalIntegrationTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        import psycopg
        from sus360.serving import migrate
        base = os.environ.get("SUS360_TEST_APPROVAL_DSN") or os.environ["SUS360_TEST_DSN"]
        parts = urlsplit(base)
        db_name = f"sus360_m23_approval_{os.getpid()}"
        admin_dsn = urlunsplit((parts.scheme, parts.netloc, "/postgres", "", ""))
        with psycopg.connect(admin_dsn, connect_timeout=3, autocommit=True) as admin:
            admin.execute(f"DROP DATABASE IF EXISTS {db_name} WITH (FORCE)")
            admin.execute(f"CREATE DATABASE {db_name}")
        cls.dsn = urlunsplit((parts.scheme, parts.netloc, "/" + db_name, "", ""))
        cls.applied = migrate(cls.dsn, postgis=False)
        cls._ensure_logins()

    @classmethod
    def tearDownClass(cls):
        import psycopg
        parts = urlsplit(cls.dsn)
        db_name = parts.path.lstrip("/")
        admin_dsn = urlunsplit((parts.scheme, parts.netloc, "/postgres", "", ""))
        with psycopg.connect(admin_dsn, connect_timeout=3, autocommit=True) as admin:
            admin.execute(f"DROP DATABASE IF EXISTS {db_name} WITH (FORCE)")

    @classmethod
    def _ensure_logins(cls):
        import psycopg
        with psycopg.connect(cls.dsn) as conn:
            for login, role in (("sus360_approver_login", "sus360_release_approver"),
                                ("sus360_api_login", "sus360_api_reader"),
                                ("sus360_loader_login", "sus360_loader_writer")):
                conn.execute(f"DO $$ BEGIN IF NOT EXISTS (SELECT FROM pg_roles WHERE rolname='{login}') "
                             f"THEN CREATE ROLE {login} LOGIN PASSWORD 'fixture_only'; END IF; END $$;")
                conn.execute(f"GRANT {role} TO {login}")

    def setUp(self):
        import psycopg
        self.tag = self.id().replace(".", "-")[:60]
        self.catalog = synthetic_catalog(self.tag, extra_not_approved=True)
        with self._owner() as conn:
            self.candidate_id = synthetic_candidate(conn, self.tag)
        self.approver_dsn = login_dsn(self.dsn, "sus360_approver_login")
        self.api_dsn = login_dsn(self.dsn, "sus360_api_login")
        self.loader_dsn = login_dsn(self.dsn, "sus360_loader_login")
        with self._owner() as conn:
            row = conn.execute("SELECT release_id FROM serving.current_release WHERE singleton=true").fetchone()
            self._previous_pointer = row[0] if row else None
            conn.execute("DELETE FROM serving.current_release")

    def tearDown(self):
        cid = self.candidate_id
        with self._owner() as conn:
            conn.execute("DELETE FROM serving.current_release")
            if self._previous_pointer is not None:
                conn.execute("INSERT INTO serving.current_release(singleton,release_id) VALUES (true,%s)",
                             (self._previous_pointer,))
            conn.execute("DELETE FROM internal_metadata.approval_events WHERE candidate_id=%s", (cid,))
            conn.execute("DELETE FROM internal_metadata.approvals WHERE candidate_id=%s", (cid,))
            conn.execute("""DELETE FROM serving.approved_observations WHERE release_id IN
                (SELECT release_id FROM serving.releases WHERE candidate_id=%s)""", (cid,))
            for table in ("release_coverage", "release_source_snapshots", "release_sources",
                          "release_indicators", "release_territories"):
                conn.execute(f"DELETE FROM serving.{table} WHERE release_id IN "
                             "(SELECT release_id FROM serving.releases WHERE candidate_id=%s)", (cid,))
            conn.execute("DELETE FROM serving.releases WHERE candidate_id=%s", (cid,))
            for table in ("candidate_lineage", "candidate_observations", "candidate_coverage"):
                conn.execute(f"DELETE FROM internal_metadata.{table} WHERE candidate_id=%s", (cid,))
            conn.execute("DELETE FROM internal_metadata.candidates WHERE candidate_id=%s", (cid,))

    @contextmanager
    def _owner(self):
        import psycopg
        with psycopg.connect(self.dsn) as conn:
            yield conn

    def _approve(self, *, evidence=EVIDENCE_TEXT, catalog=None, dsn=None,
                 candidate_id=None, approver=APPROVER, hooks=None):
        from sus360.approval import approve
        return approve(dsn or self.approver_dsn,
                       candidate_id=candidate_id or self.candidate_id,
                       approval_evidence=evidence,
                       catalog_metadata=catalog or self.catalog,
                       approver=approver, hooks=hooks)

    def _client(self):
        from fastapi.testclient import TestClient
        from unittest.mock import patch
        from sus360.api import app
        patcher = patch.dict(os.environ, {"SUS360_DATABASE_URL": self.api_dsn})
        patcher.start()
        self.addCleanup(patcher.stop)
        return TestClient(app, raise_server_exceptions=False)

    def _counts(self):
        with self._owner() as conn:
            return {
                "releases": conn.execute("SELECT count(*) FROM serving.releases WHERE candidate_id=%s",
                                         (self.candidate_id,)).fetchone()[0],
                "observations": conn.execute("""SELECT count(*) FROM serving.approved_observations
                    WHERE release_id IN (SELECT release_id FROM serving.releases WHERE candidate_id=%s)""",
                    (self.candidate_id,)).fetchone()[0],
                "territories": conn.execute("""SELECT count(*) FROM serving.release_territories
                    WHERE release_id IN (SELECT release_id FROM serving.releases WHERE candidate_id=%s)""",
                    (self.candidate_id,)).fetchone()[0],
                "events": conn.execute("SELECT count(*) FROM internal_metadata.approval_events WHERE candidate_id=%s",
                                       (self.candidate_id,)).fetchone()[0],
                "pointer": conn.execute("SELECT release_id FROM serving.current_release WHERE singleton=true").fetchone(),
            }

    @unittest.skipUnless(HTTP_AVAILABLE, "install the test extra for Starlette TestClient")
    def test_valid_approval_materializes_release_catalog_and_api(self):
        result = self._approve()
        self.assertEqual(result["outcome"], "approved")
        self.assertEqual(result["observations"], 6)
        release_id = result["release_id"]
        counts = self._counts()
        self.assertEqual((counts["releases"], counts["observations"], counts["territories"], counts["events"]),
                         (1, 6, 4, 1))
        self.assertEqual(str(counts["pointer"][0]), release_id)
        client = self._client()
        with client:
            self.assertEqual(client.get("/health/ready").status_code, 200)
            params = {"release_id": release_id}
            territories = client.get("/v1/territories", params={**params, "limit": 1})
            self.assertEqual(territories.status_code, 200, territories.text)
            self.assertEqual(territories.json()["data"][0]["id"], "31")
            self.assertIsNotNone(territories.json()["page"]["next_cursor"])
            detail = client.get("/v1/territories/5208707", params=params)
            self.assertEqual(detail.status_code, 200, detail.text)
            self.assertEqual(detail.json()["data"]["ibge_code"], "5208707")
            indicators = client.get("/v1/indicators", params=params)
            self.assertEqual(indicators.status_code, 200, indicators.text)
            self.assertEqual({d["id"] for d in indicators.json()["data"]},
                             {"I01", "I02", "I06", "I07"})
            definition = client.get("/v1/indicators/I07", params=params)
            self.assertEqual(definition.status_code, 200, definition.text)
            self.assertEqual(definition.json()["data"]["unit"], "beds/1000")
            sources = client.get("/v1/sources", params=params)
            self.assertEqual(sources.status_code, 200, sources.text)
            self.assertEqual(len(sources.json()["data"]), 2)
            self.assertIsNone(sources.json()["data"][0]["license"])
            self.assertIsNotNone(sources.json()["data"][0]["latest_approved_snapshot"])
            observations = client.get("/v1/observations", params={**params, "territory_id": "5208707",
                                                                  "indicator_id": "I07",
                                                                  "year_from": 2024, "year_to": 2024})
            self.assertEqual(observations.status_code, 200, observations.text)
            row = observations.json()["data"][0]
            self.assertEqual(row["value"], "0.12345678")
            self.assertEqual(row["status"], "observed")
            self.assertIsNone(row["reason_code"])
            self.assertEqual(len(row["evidence"]), 3)
            observation_detail = client.get(f"/v1/observations/{row['id']}", params=params)
            self.assertEqual(observation_detail.status_code, 200, observation_detail.text)
            self.assertEqual(observation_detail.json()["data"]["id"], row["id"])
            self.assertEqual(observation_detail.json()["data"]["value"], "0.12345678")
            with self._owner() as conn:
                ids = conn.execute("""SELECT observation_id FROM serving.approved_observations
                    WHERE release_id=%s ORDER BY observation_id""", (release_id,)).fetchall()
                self.assertEqual(len({r[0] for r in ids}), 6)
                audit = conn.execute("SELECT approver,db_role,event_type,reason_code "
                                     "FROM internal_metadata.approval_events WHERE candidate_id=%s",
                                     (self.candidate_id,)).fetchone()
                self.assertEqual(audit[0], APPROVER)
                self.assertEqual(audit[1], "sus360_release_approver")
                self.assertEqual(audit[2], "approved")
                self.assertIsNone(audit[3])

    @unittest.skipUnless(HTTP_AVAILABLE, "install the test extra for Starlette TestClient")
    def test_m24_analytics_endpoints_use_only_synthetic_approved_release(self):
        catalog = {**self.catalog, "territories": [
            *self.catalog["territories"],
            {"territory_id": "5201108", "name": "Synthetic Anápolis",
             "level": "municipality", "parent_id": "52", "ibge_code": "5201108",
             "valid_from": "2024-01-01", "valid_to": None},
        ]}
        result = self._approve(catalog=catalog)
        release_id = result["release_id"]
        client = self._client()
        with client:
            params = {"release_id": release_id}
            profile = client.get("/v1/territories/5208707/profile",
                                 params={**params, "year": 2024})
            self.assertEqual(profile.status_code, 200, profile.text)
            self.assertEqual(profile.json()["data"]["territory"]["id"], "5208707")
            self.assertEqual(profile.json()["data"]["unapproved_indicator_ids"], ["I02"])
            self.assertEqual({row["indicator_id"] for row in profile.json()["data"]["observations"]},
                             {"I01", "I06", "I07"})
            self.assertEqual(Decimal(profile.json()["data"]["observations"][1]["value"]), Decimal(0))
            unknown = client.get("/v1/territories/9999999/profile",
                                 params={**params, "year": 2024})
            self.assertEqual((unknown.status_code, unknown.json()["code"]),
                             (404, "TERRITORY_NOT_FOUND"))
            # Catalog endpoints retain the extra valid geography from the approved catalog;
            # analytics endpoints must still enforce the narrower two-municipality pilot.
            catalogued_nonpilot = client.get("/v1/territories/5201108", params=params)
            self.assertEqual(catalogued_nonpilot.status_code, 200, catalogued_nonpilot.text)
            nonpilot_profile = client.get("/v1/territories/5201108/profile",
                params={**params, "year": 2024})
            self.assertEqual((nonpilot_profile.status_code, nonpilot_profile.json()["code"]),
                             (409, "SCOPE_NOT_APPROVED"))
            missing_release = client.get("/v1/territories/5208707/profile",
                params={"release_id": str(uuid5(NAMESPACE_URL, "m24-unknown")), "year": 2024})
            self.assertEqual((missing_release.status_code, missing_release.json()["code"]),
                             (404, "RELEASE_NOT_FOUND"))
            unsupported_year = client.get("/v1/territories/5208707/profile",
                params={**params, "year": 2023})
            self.assertEqual((unsupported_year.status_code, unsupported_year.json()["code"]),
                             (422, "PERIOD_NOT_SUPPORTED"))

            comparison = client.get("/v1/comparisons", params=[
                ("release_id", release_id), ("territory_ids", "3170206"),
                ("territory_ids", "5208707"), ("indicator_id", "I06"), ("year", 2024)])
            self.assertEqual(comparison.status_code, 200, comparison.text)
            self.assertEqual(comparison.json()["data"]["comparability"], "comparable")
            self.assertEqual([item["territory_id"] for item in comparison.json()["data"]["items"]],
                             ["3170206", "5208707"])
            self.assertEqual(comparison.json()["data"]["differences"][0]["status"], "division_by_zero")
            nonpilot_comparison = client.get("/v1/comparisons", params=[
                ("release_id", release_id), ("territory_ids", "5208707"),
                ("territory_ids", "5201108"), ("indicator_id", "I06"), ("year", 2024)])
            self.assertEqual((nonpilot_comparison.status_code, nonpilot_comparison.json()["code"]),
                             (409, "SCOPE_NOT_APPROVED"))
            duplicate = client.get("/v1/comparisons", params=[
                ("release_id", release_id), ("territory_ids", "3170206"),
                ("territory_ids", "3170206"), ("indicator_id", "I06"), ("year", 2024)])
            self.assertEqual((duplicate.status_code, duplicate.json()["code"]),
                             (422, "DUPLICATE_TERRITORY"))
            unapproved = client.get("/v1/comparisons", params=[
                ("release_id", release_id), ("territory_ids", "3170206"),
                ("territory_ids", "5208707"), ("indicator_id", "I02"), ("year", 2024)])
            self.assertEqual((unapproved.status_code, unapproved.json()["code"]),
                             (409, "INDICATOR_NOT_APPROVED"))
            unsupported_category = client.get("/v1/comparisons", params=[
                ("release_id", release_id), ("territory_ids", "3170206"),
                ("territory_ids", "5208707"), ("indicator_id", "I06"),
                ("year", 2024), ("category_code", "not-approved")])
            self.assertEqual((unsupported_category.status_code, unsupported_category.json()["code"]),
                             (422, "CATEGORY_NOT_SUPPORTED"))
            incompatible_role = client.get("/v1/comparisons", params=[
                ("release_id", release_id), ("territory_ids", "3170206"),
                ("territory_ids", "5208707"), ("indicator_id", "I06"),
                ("year", 2024), ("territorial_role", "resident")])
            self.assertEqual((incompatible_role.status_code, incompatible_role.json()["code"]),
                             (409, "INCOMPATIBLE_SCOPE"))

            ranking = client.get("/v1/rankings", params={**params, "indicator_id": "I06",
                "year": 2024, "scope_id": "two_municipality_pilot", "level": "municipality",
                "direction": "desc", "limit": 1})
            self.assertEqual(ranking.status_code, 200, ranking.text)
            self.assertEqual(Decimal(ranking.json()["data"]["items"][0]["observation"]["value"]),
                             Decimal(0))
            self.assertEqual(ranking.json()["data"]["items"][0]["rank"], 1)
            self.assertEqual(ranking.json()["data"]["coverage"]["expected"], 2)
            self.assertEqual(ranking.json()["data"]["excluded_count"], 0)
            outside_scope = client.get("/v1/rankings", params={**params, "indicator_id": "I06",
                "year": 2024, "scope_id": "BR", "level": "municipality"})
            self.assertEqual((outside_scope.status_code, outside_scope.json()["code"]),
                             (409, "RANKING_COVERAGE_UNAVAILABLE"))
            outside_level = client.get("/v1/rankings", params={**params, "indicator_id": "I06",
                "year": 2024, "scope_id": "two_municipality_pilot", "level": "state"})
            self.assertEqual((outside_level.status_code, outside_level.json()["code"]),
                             (409, "SCOPE_NOT_APPROVED"))

            map_response = client.get("/v1/maps", params={**params, "indicator_id": "I06",
                "year": 2024, "scope_id": "two_municipality_pilot", "level": "municipality"})
            self.assertEqual((map_response.status_code, map_response.json()["code"]),
                             (409, "GEOMETRY_UNAVAILABLE"))
            invalid_map_level = client.get("/v1/maps", params={**params, "indicator_id": "I06",
                "year": 2024, "scope_id": "two_municipality_pilot", "level": "state"})
            self.assertEqual((invalid_map_level.status_code, invalid_map_level.json()["code"]),
                             (409, "SCOPE_NOT_APPROVED"))
            openapi = client.get("/openapi.json").json()
            for path in ("/v1/territories/{territory_id}/profile", "/v1/comparisons",
                         "/v1/rankings", "/v1/maps"):
                self.assertIn(path, openapi["paths"])

    @unittest.skipUnless(HTTP_AVAILABLE, "install the test extra for Starlette TestClient")
    def test_approved_version_survives_unapproved_future_definition(self):
        catalog = json.loads(json.dumps(self.catalog))
        current = next(d for d in catalog["indicator_definitions"]
                       if d["indicator_id"] == "I07")
        future = {**current, "method_version": "zzz-future",
                  "approval_status": "not_approved", "limitations": ["Synthetic future method."]}
        catalog["indicator_definitions"].append(future)
        result = self._approve(catalog=catalog)
        client = self._client()
        with client:
            common = {"release_id": result["release_id"], "territory_id": "5208707",
                      "indicator_id": "I07", "year_from": 2024, "year_to": 2024}
            approved = client.get("/v1/observations", params={**common,
                                      "method_version": "pilot-gold-v1"})
            self.assertEqual(approved.status_code, 200, approved.text)
            self.assertEqual(approved.json()["data"][0]["method_version"], "pilot-gold-v1")
            unapproved = client.get("/v1/observations", params={**common,
                                        "method_version": "zzz-future"})
            self.assertEqual(unapproved.status_code, 409)
            unknown = client.get("/v1/observations", params={**common,
                                     "method_version": "unknown-version"})
            self.assertEqual(unknown.status_code, 404)
            self.assertEqual(unknown.json()["code"], "INDICATOR_METHOD_VERSION_NOT_FOUND")
            without_filter = client.get("/v1/observations", params=common)
            self.assertEqual(without_filter.status_code, 200, without_filter.text)

    def test_unapproved_source_terms_cannot_publish_derived_data(self):
        valid = self._approve()
        before = self._counts()
        source_by_role = {"geography": "S_BEDS", "population": "S_POP", "beds": "S_BEDS"}
        for role, source_id in source_by_role.items():
            for terms_status in ("pending", "restricted"):
                with self.subTest(role=role, terms_status=terms_status):
                    catalog = json.loads(json.dumps(self.catalog))
                    next(s for s in catalog["sources"] if s["source_id"] == source_id)[
                        "terms_status"] = terms_status
                    with self.assertRaises(ApprovalError) as caught:
                        self._approve(catalog=catalog)
                    self.assertEqual(caught.exception.code, "SOURCE_TERMS_NOT_APPROVED")
                    current = self._counts()
                    self.assertEqual(current["releases"], before["releases"])
                    self.assertEqual(current["observations"], before["observations"])
                    self.assertEqual(str(current["pointer"][0]), valid["release_id"])
        with self._owner() as conn:
            rejected = conn.execute("""SELECT count(*) FROM internal_metadata.approval_events
                WHERE candidate_id=%s AND event_type='rejected'
                  AND reason_code='SOURCE_TERMS_NOT_APPROVED'""", (self.candidate_id,)).fetchone()[0]
            self.assertEqual(rejected, 6)

    def test_legacy_partial_release_upgrade_preserves_fail_closed_behavior(self):
        """Apply 004 over M2.2 rows with full and partial public metadata."""
        import psycopg
        from importlib.resources import files
        from sus360.serving import migrate
        from sus360.bronze import digest
        from sus360.exceptions import ApiProblem

        parts = urlsplit(self.dsn)
        db_name = f"sus360_m23_upgrade_{os.getpid()}"
        admin_dsn = urlunsplit((parts.scheme, parts.netloc, "/postgres", "", ""))
        with psycopg.connect(admin_dsn, connect_timeout=3, autocommit=True) as admin:
            admin.execute(f"DROP DATABASE IF EXISTS {db_name} WITH (FORCE)")
            admin.execute(f"CREATE DATABASE {db_name}")
        upgrade_dsn = urlunsplit((parts.scheme, parts.netloc, "/" + db_name, "", ""))
        try:
            names = ["001_serving.sql", "002a_api_observation_reference_date.sql",
                     "003_api_public_views.sql"]
            candidate_id = "c" * 64
            legacy_partial, legacy_complete = uuid4(), uuid4()
            with psycopg.connect(upgrade_dsn) as conn:
                conn.execute("CREATE SCHEMA internal_metadata")
                conn.execute("""CREATE TABLE internal_metadata.schema_migrations(
                    name text PRIMARY KEY,sha256 text NOT NULL,applied_at timestamptz NOT NULL DEFAULT now())""")
                for name in names:
                    content = files("sus360").joinpath("sql", name).read_bytes()
                    conn.execute(content.decode("utf-8"), prepare=False)
                    conn.execute("INSERT INTO internal_metadata.schema_migrations(name,sha256) VALUES (%s,%s)",
                                 (name, digest(content)))
                conn.execute("""INSERT INTO internal_metadata.candidates(candidate_id,manifest_sha256,manifest)
                    VALUES (%s,%s,%s)""", (candidate_id, "a" * 64,
                    json.dumps({"publication_status": "not_approved"})))
                conn.execute("""INSERT INTO serving.releases(release_id,candidate_id,approved_at,approval_evidence,
                    geo_version,schema_version,manifest_sha256,period_start,period_end_exclusive)
                    VALUES (%s,%s,now(),'legacy fixture','legacy-geo','legacy-schema',%s,NULL,NULL),
                           (%s,%s,now(),'legacy complete fixture','legacy-geo','legacy-schema',%s,
                            '2024-01-01','2025-01-01')""",
                    (legacy_partial, candidate_id, "b" * 64,
                     legacy_complete, candidate_id, "d" * 64))

            self.assertEqual(migrate(upgrade_dsn, postgis=False), ["004_approval_and_catalog.sql"])
            self.assertEqual(migrate(upgrade_dsn, postgis=False), [])
            with psycopg.connect(upgrade_dsn) as conn:
                row = conn.execute("""SELECT release_id,approved_at,geo_version,schema_version,
                    manifest_sha256,period_start,period_end_exclusive FROM serving.public_releases
                    WHERE release_id=%s""", (legacy_partial,)).fetchone()
                with self.assertRaises(ApiProblem) as caught:
                    from sus360.services import ServingService
                    ServingService._release(row)
                self.assertEqual(caught.exception.code, "SERVING_SCHEMA_INCOMPLETE")
                with self.assertRaises(psycopg.errors.CheckViolation):
                    conn.execute("""INSERT INTO serving.releases(release_id,candidate_id,approved_at,
                        approval_evidence,approval_evidence_sha256,catalog_metadata_sha256,geo_version,
                        schema_version,manifest_sha256,period_start,period_end_exclusive)
                        VALUES (%s,%s,now(),'new fixture',%s,%s,'new-geo','new-schema',%s,NULL,NULL)""",
                        (uuid4(), candidate_id, "e" * 64, "f" * 64, "a" * 64))
                conn.rollback()
                conn.execute("""INSERT INTO serving.releases(release_id,candidate_id,approved_at,
                    approval_evidence,approval_evidence_sha256,catalog_metadata_sha256,geo_version,
                    schema_version,manifest_sha256,period_start,period_end_exclusive)
                    VALUES (%s,%s,now(),'new valid fixture',%s,%s,'new-geo','new-schema',%s,
                           '2024-01-01','2025-01-01')""",
                    (uuid4(), candidate_id, "e" * 64, "f" * 64, "a" * 64))
        finally:
            with psycopg.connect(admin_dsn, connect_timeout=3, autocommit=True) as admin:
                admin.execute(f"DROP DATABASE IF EXISTS {db_name} WITH (FORCE)")

    def test_approval_without_evidence_and_unknown_candidate(self):
        for evidence, candidate_id, code in [
            ("   ", self.candidate_id, "APPROVAL_EVIDENCE_MISSING"),
            (EVIDENCE_TEXT, "f" * 64, "CANDIDATE_NOT_FOUND"),
        ]:
            with self.subTest(code=code), self.assertRaises(ApprovalError) as caught:
                self._approve(evidence=evidence, candidate_id=candidate_id)
            self.assertEqual(caught.exception.code, code)
        self.assertEqual(self._counts()["releases"], 0)
        self.assertIsNone(self._counts()["pointer"])
        with self._owner() as conn:
            events = conn.execute("SELECT reason_code FROM internal_metadata.approval_events "
                                  "WHERE candidate_id=%s ORDER BY reason_code",
                                  (self.candidate_id,)).fetchall()
            self.assertEqual([e[0] for e in events], ["APPROVAL_EVIDENCE_MISSING"])
            self.assertEqual(conn.execute("SELECT count(*) FROM internal_metadata.approval_events "
                                          "WHERE reason_code='CANDIDATE_NOT_FOUND'").fetchone()[0], 1)

    def test_corrupted_manifest_blocks_approval(self):
        with self._owner() as conn:
            conn.execute("UPDATE internal_metadata.candidates SET manifest_sha256=repeat('a',64) "
                         "WHERE candidate_id=%s", (self.candidate_id,))
        with self.assertRaises(ApprovalError) as caught:
            self._approve()
        self.assertEqual(caught.exception.code, "CANDIDATE_MANIFEST_CORRUPT")
        self.assertEqual(self._counts()["releases"], 0)
        self.assertIsNone(self._counts()["pointer"])

    def test_insufficient_coverage_blocks_approval(self):
        tag = self.tag + "-coverage"
        with self._owner() as conn:
            cid = synthetic_candidate(conn, tag, missing_i01=True)
        catalog = synthetic_catalog(tag)
        from sus360.approval import approve
        with self.assertRaises(ApprovalError) as caught:
            approve(self.approver_dsn, candidate_id=cid, approval_evidence=EVIDENCE_TEXT,
                    catalog_metadata=catalog, approver=APPROVER)
        self.assertEqual(caught.exception.code, "COVERAGE_BELOW_GATE")
        with self._owner() as conn:
            self.assertEqual(conn.execute("SELECT count(*) FROM serving.releases WHERE candidate_id=%s",
                                          (cid,)).fetchone()[0], 0)
            conn.execute("DELETE FROM internal_metadata.approval_events WHERE candidate_id=%s", (cid,))
            conn.execute("DELETE FROM internal_metadata.candidate_lineage WHERE candidate_id=%s", (cid,))
            conn.execute("DELETE FROM internal_metadata.candidate_observations WHERE candidate_id=%s", (cid,))
            conn.execute("DELETE FROM internal_metadata.candidate_coverage WHERE candidate_id=%s", (cid,))
            conn.execute("DELETE FROM internal_metadata.candidates WHERE candidate_id=%s", (cid,))

    def test_duplicate_and_conflicting_approval(self):
        first = self._approve()
        second = self._approve()
        self.assertEqual(second["outcome"], "already_approved")
        self.assertEqual(first["release_id"], second["release_id"])
        self.assertEqual(self._counts()["events"], 1)
        with self.assertRaises(ApprovalError) as caught:
            self._approve(evidence=EVIDENCE_TEXT + " amended")
        self.assertEqual(caught.exception.code, "APPROVAL_CONFLICT")
        self.assertEqual(self._counts()["releases"], 1)
        self.assertEqual(str(self._counts()["pointer"][0]), first["release_id"])

    def test_concurrent_approvals_are_serialized(self):
        barrier = Barrier(2)
        def run(evidence):
            barrier.wait(timeout=5)
            try:
                return ("ok", self._approve(evidence=evidence))
            except ApprovalError as exc:
                return ("error", exc.code)
        with ThreadPoolExecutor(max_workers=2) as pool:
            results = list(pool.map(run, [EVIDENCE_TEXT, EVIDENCE_TEXT + " different evidence"]))
        outcomes = sorted((r[0], r[1]["outcome"] if r[0] == "ok" else r[1]) for r in results)
        self.assertEqual(outcomes, [("error", "APPROVAL_CONFLICT"), ("ok", "approved")])
        counts = self._counts()
        self.assertEqual((counts["releases"], counts["observations"], counts["events"]), (1, 6, 2))
        with self._owner() as conn:
            events = conn.execute("SELECT event_type,reason_code FROM internal_metadata.approval_events "
                                  "WHERE candidate_id=%s ORDER BY event_type",
                                  (self.candidate_id,)).fetchall()
            self.assertEqual(events, [("approved", None), ("rejected", "APPROVAL_CONFLICT")])
        self.assertEqual(str(counts["pointer"][0]), [r[1]["release_id"] for r in results if r[0] == "ok"][0])

    def test_rollback_on_every_failure_point(self):
        failures = ["before_writes", "before_insert_observations", "before_pointer", "before_commit"]
        for point in failures:
            with self.subTest(point=point):
                def explode():
                    raise RuntimeError("deterministic test failure at " + point)
                with self.assertRaises(ApprovalError) as caught:
                    self._approve(hooks={point: explode})
                self.assertEqual(caught.exception.code, "APPROVAL_TRANSACTION_FAILED")
                counts = self._counts()
                self.assertEqual((counts["releases"], counts["observations"],
                                  counts["territories"], counts["events"]), (0, 0, 0, 1))
                self.assertIsNone(counts["pointer"])
                with self._owner() as conn:
                    conn.execute("DELETE FROM internal_metadata.approval_events WHERE candidate_id=%s",
                                 (self.candidate_id,))

    @unittest.skipUnless(HTTP_AVAILABLE, "install the test extra for Starlette TestClient")
    def test_api_keeps_previous_release_until_commit(self):
        first = self._approve()
        tag = self.tag + "-second"
        with self._owner() as conn:
            cid = synthetic_candidate(conn, tag)
        catalog = synthetic_catalog(tag)
        paused = Event()
        resume = Event()
        def hold():
            paused.set()
            self.assertTrue(resume.wait(5))
        from sus360.approval import approve
        def second():
            try:
                return approve(self.approver_dsn, candidate_id=cid,
                               approval_evidence=EVIDENCE_TEXT, catalog_metadata=catalog,
                               approver=APPROVER, hooks={"before_commit": hold})
            except ApprovalError as exc:
                return exc.code
        with ThreadPoolExecutor(max_workers=1) as pool:
            future = pool.submit(second)
            self.assertTrue(paused.wait(5))
            client = self._client()
            with client:
                ready = client.get("/health/ready")
                self.assertEqual(ready.status_code, 200)
                territories = client.get("/v1/territories", params={"release_id": first["release_id"]})
                self.assertEqual(territories.status_code, 200)
                self.assertEqual(territories.json()["data"][0]["geo_version"], "synthetic-geo-m23-v1")
                sources = client.get("/v1/sources", params={"release_id": first["release_id"]})
                self.assertEqual(sources.status_code, 200)
                self.assertEqual(len(sources.json()["data"]), 2)
            resume.set()
            self.assertEqual(future.result()["outcome"], "approved")
        with self._owner() as conn:
            conn.execute("DELETE FROM serving.current_release")
            conn.execute("INSERT INTO serving.current_release(singleton,release_id) VALUES (true,%s)",
                         (first["release_id"],))
            conn.execute("DELETE FROM internal_metadata.approval_events WHERE candidate_id=%s", (cid,))
            conn.execute("DELETE FROM internal_metadata.approvals WHERE candidate_id=%s", (cid,))
            conn.execute("""DELETE FROM serving.approved_observations WHERE release_id IN
                (SELECT release_id FROM serving.releases WHERE candidate_id=%s)""", (cid,))
            for table in ("release_coverage", "release_source_snapshots", "release_sources",
                          "release_indicators", "release_territories"):
                conn.execute(f"DELETE FROM serving.{table} WHERE release_id IN "
                             "(SELECT release_id FROM serving.releases WHERE candidate_id=%s)", (cid,))
            conn.execute("DELETE FROM serving.releases WHERE candidate_id=%s", (cid,))
            for table in ("candidate_lineage", "candidate_observations", "candidate_coverage"):
                conn.execute(f"DELETE FROM internal_metadata.{table} WHERE candidate_id=%s", (cid,))
            conn.execute("DELETE FROM internal_metadata.candidates WHERE candidate_id=%s", (cid,))

    @unittest.skipUnless(HTTP_AVAILABLE, "install the test extra for Starlette TestClient")
    def test_isolation_between_releases_and_catalog_of_another_release(self):
        first = self._approve()
        tag = self.tag + "-other"
        with self._owner() as conn:
            cid = synthetic_candidate(conn, tag)
        from sus360.approval import approve
        second = approve(self.approver_dsn, candidate_id=cid, approval_evidence=EVIDENCE_TEXT,
                         catalog_metadata=synthetic_catalog(tag, geo_version="synthetic-geo-m23-v2",
                                                            name_a="Synthetic Münicipality 😀"),
                         approver=APPROVER)
        client = self._client()
        try:
            with client:
                old = client.get("/v1/territories", params={"release_id": first["release_id"]})
                new = client.get("/v1/territories", params={"release_id": second["release_id"]})
                self.assertEqual(old.status_code, 200)
                self.assertEqual(new.status_code, 200)
                self.assertEqual(old.json()["data"][3]["name"], "Synthetic Municipality A")
                self.assertEqual(new.json()["data"][3]["name"], "Synthetic Münicipality 😀")
                self.assertEqual(old.json()["data"][3]["geo_version"], "synthetic-geo-m23-v1")
                self.assertEqual(new.json()["data"][3]["geo_version"], "synthetic-geo-m23-v2")
                search = client.get("/v1/territories", params={"release_id": second["release_id"],
                                                                "search": "münicipality"})
                self.assertEqual([r["id"] for r in search.json()["data"]], ["5208707"])
                old_obs = client.get("/v1/observations", params={"release_id": first["release_id"],
                    "territory_id": "5208707", "indicator_id": "I07", "year_from": 2024, "year_to": 2024})
                self.assertEqual(old_obs.status_code, 200)
                self.assertEqual(len(old_obs.json()["data"]), 1)
                self.assertNotIn(second["release_id"], old_obs.text)
        finally:
            with self._owner() as conn:
                conn.execute("DELETE FROM serving.current_release")
                conn.execute("INSERT INTO serving.current_release(singleton,release_id) VALUES (true,%s)",
                             (first["release_id"],))
                conn.execute("DELETE FROM internal_metadata.approval_events WHERE candidate_id=%s", (cid,))
                conn.execute("DELETE FROM internal_metadata.approvals WHERE candidate_id=%s", (cid,))
                conn.execute("""DELETE FROM serving.approved_observations WHERE release_id IN
                    (SELECT release_id FROM serving.releases WHERE candidate_id=%s)""", (cid,))
                for table in ("release_coverage", "release_source_snapshots", "release_sources",
                              "release_indicators", "release_territories"):
                    conn.execute(f"DELETE FROM serving.{table} WHERE release_id IN "
                                 "(SELECT release_id FROM serving.releases WHERE candidate_id=%s)", (cid,))
                conn.execute("DELETE FROM serving.releases WHERE candidate_id=%s", (cid,))
                for table in ("candidate_lineage", "candidate_observations", "candidate_coverage"):
                    conn.execute(f"DELETE FROM internal_metadata.{table} WHERE candidate_id=%s", (cid,))
                conn.execute("DELETE FROM internal_metadata.candidates WHERE candidate_id=%s", (cid,))

    @unittest.skipUnless(HTTP_AVAILABLE, "install the test extra for Starlette TestClient")
    def test_http_contract_adversarial_cases(self):
        release_id = self._approve()["release_id"]
        client = self._client()
        with client:
            params = {"release_id": release_id}
            unapproved = client.get("/v1/indicators/I02", params=params)
            self.assertEqual(unapproved.status_code, 409)
            self.assertEqual(unapproved.json()["code"], "INDICATOR_NOT_APPROVED")
            unapproved_obs = client.get("/v1/observations", params={**params, "territory_id": "5208707",
                "indicator_id": "I02", "year_from": 2024, "year_to": 2024})
            self.assertEqual(unapproved_obs.status_code, 409)
            self.assertEqual(unapproved_obs.json()["code"], "INDICATOR_NOT_APPROVED")
            unknown = client.get("/v1/territories/9999999", params=params)
            self.assertEqual(unknown.status_code, 404)
            self.assertEqual(unknown.json()["code"], "TERRITORY_NOT_FOUND")
            missing_obs = client.get(f"/v1/observations/{uuid5(NAMESPACE_URL, 'missing')}", params=params)
            self.assertEqual(missing_obs.status_code, 404)
            self.assertEqual(missing_obs.json()["code"], "OBSERVATION_NOT_FOUND")
            bad_release = client.get("/v1/territories", params={"release_id": uuid5(NAMESPACE_URL, "unknown")})
            self.assertEqual(bad_release.status_code, 404)
            self.assertEqual(bad_release.json()["code"], "RELEASE_NOT_FOUND")
            for route, base in [("/v1/territories", {**params, "limit": 1}),
                                ("/v1/indicators", {**params, "limit": 1}),
                                ("/v1/sources", {**params, "limit": 1})]:
                first = client.get(route, params=base)
                self.assertEqual(first.status_code, 200, first.text)
                cursor = first.json()["page"]["next_cursor"]
                self.assertIsNotNone(cursor)
                tampered = client.get(route, params={**base, "cursor": "A" + cursor})
                self.assertEqual(tampered.status_code, 422)
                self.assertEqual(tampered.json()["code"], "INVALID_CURSOR")
                mismatch = client.get(route, params={**base, "limit": 2, "cursor": cursor})
                self.assertEqual(mismatch.status_code, 422)
                self.assertEqual(mismatch.json()["code"], "CURSOR_MISMATCH")
                second = client.get(route, params={**base, "cursor": cursor})
                self.assertEqual(second.status_code, 200, second.text)
                self.assertIsNotNone(second.json()["data"])
            # Pagination across both territorial roles and categories.
            seen = []
            obs_params = {**params, "territory_id": "5208707", "indicator_id": "I07",
                          "year_from": 2024, "year_to": 2024, "limit": 1}
            while True:
                page = client.get("/v1/observations", params=obs_params)
                self.assertEqual(page.status_code, 200, page.text)
                seen.extend(row["id"] for row in page.json()["data"])
                cursor = page.json()["page"]["next_cursor"]
                if cursor is None:
                    break
                obs_params["cursor"] = cursor
            self.assertEqual(len(seen), 1)
            roles = client.get("/v1/observations", params={**params, "territory_id": "5208707",
                               "indicator_id": "I01", "year_from": 2024, "year_to": 2024})
            self.assertEqual(roles.json()["data"][0]["territorial_role"], "resident")
            zero = client.get("/v1/observations", params={**params, "territory_id": "5208707",
                              "indicator_id": "I06", "year_from": 2024, "year_to": 2024})
            self.assertEqual(Decimal(zero.json()["data"][0]["value"]), 0)
            self.assertEqual(zero.json()["data"][0]["status"], "observed")
            injection = client.get("/v1/territories", params={**params, "search": "%' OR 1=1 --"})
            self.assertEqual(injection.status_code, 200)
            self.assertEqual(injection.json()["data"], [])
            self.assertIn("/v1/territories", client.get("/openapi.json").json()["paths"])

    @unittest.skipUnless(HTTP_AVAILABLE, "install the test extra for Starlette TestClient")
    def test_missing_candidate_blocked_and_zero_preserved_in_approved_release(self):
        # The pilot schema fixes two eligible municipalities per indicator, so a
        # missing observation (1/2 valid) cannot meet the >=95% coverage gate.
        tag = self.tag + "-missing"
        with self._owner() as conn:
            cid = synthetic_candidate(conn, tag, missing_i01=True)
        from sus360.approval import approve
        with self.assertRaises(ApprovalError) as caught:
            approve(self.approver_dsn, candidate_id=cid, approval_evidence=EVIDENCE_TEXT,
                    catalog_metadata=synthetic_catalog(tag), approver=APPROVER)
        self.assertEqual(caught.exception.code, "COVERAGE_BELOW_GATE")
        with self._owner() as conn:
            self.assertEqual(conn.execute("SELECT count(*) FROM serving.releases WHERE candidate_id=%s",
                                          (cid,)).fetchone()[0], 0)
            conn.execute("DELETE FROM internal_metadata.approval_events WHERE candidate_id=%s", (cid,))
            conn.execute("DELETE FROM internal_metadata.candidate_lineage WHERE candidate_id=%s", (cid,))
            conn.execute("DELETE FROM internal_metadata.candidate_observations WHERE candidate_id=%s", (cid,))
            conn.execute("DELETE FROM internal_metadata.candidate_coverage WHERE candidate_id=%s", (cid,))
            conn.execute("DELETE FROM internal_metadata.candidates WHERE candidate_id=%s", (cid,))
        # An approved zero is distinct from a missing NULL.
        result = self._approve()
        client = self._client()
        with client:
            params = {"release_id": result["release_id"]}
            zero = client.get("/v1/observations", params={**params,
                "territory_id": "5208707", "indicator_id": "I06",
                "year_from": 2024, "year_to": 2024})
            self.assertEqual(zero.status_code, 200, zero.text)
            self.assertEqual(Decimal(zero.json()["data"][0]["value"]), 0)
            self.assertEqual(zero.json()["data"][0]["status"], "observed")
        # Fail-closed serialization of a missing observation never infers zero.
        from sus360.services import ServingService
        from sus360.schemas import Evidence
        from uuid import uuid4
        release_id = UUID(result["release_id"])
        evidence = [Evidence.model_validate({
            "snapshot_id": str(uuid4()), "agency": "Synthetic agency",
            "dataset": "synthetic dataset", "url": "https://example.invalid",
            "sha256": "a" * 64, "acquired_at": "2026-01-01T00:00:00+00:00",
            "input_role": "geography", "source_partition": "municipalities-uf-52",
            "transform_version": "gold-pilot-v1", "query_sha256": "b" * 64,
        }).model_dump(mode="json")]
        row = (release_id, "3170206", 2024, "I01", "resident", "all", "pilot-gold-v1",
               None, None, None, "missing", "INPUT_MISSING", None, "persons",
               "annual_estimate", evidence)
        item = ServingService._observation(row)
        self.assertIsNone(item["value"])
        self.assertEqual(item["status"], "missing")
        self.assertEqual(item["reason_code"], "INPUT_MISSING")

    def test_role_isolation_privileges_and_no_candidate_leak(self):
        import psycopg
        with self.assertRaises(ApprovalError):
            self._approve(dsn=self.api_dsn)
        with self.assertRaises(ApprovalError):
            self._approve(dsn=self.loader_dsn)
        self.assertEqual(self._counts()["releases"], 0)
        from sus360.database import ReadPool
        pool = ReadPool(self.api_dsn)
        self.addCleanup(pool.close)
        with pool.connection() as conn:
            self.assertEqual(conn.execute("SELECT current_user").fetchone()[0], "sus360_api_reader")
            self.assertEqual(conn.execute("SHOW transaction_read_only").fetchone()[0], "on")
            for query in ("SELECT * FROM internal_metadata.candidates",
                          "SELECT * FROM internal_metadata.approval_events",
                          "SELECT * FROM internal_metadata.approvals",
                          "SELECT * FROM serving.release_territories",
                          "SELECT * FROM serving.release_coverage",
                          "INSERT INTO serving.releases DEFAULT VALUES"):
                with self.subTest(query=query), self.assertRaises(
                        (psycopg.errors.InsufficientPrivilege, psycopg.errors.ReadOnlySqlTransaction)):
                    conn.execute(query)
                conn.rollback()
            for view in ("serving.public_observation_detail", "serving.public_release_coverage",
                         "serving.public_territories", "serving.public_indicators"):
                conn.execute(f"SELECT * FROM {view} WHERE false")
        with psycopg.connect(self.loader_dsn) as conn:
            conn.execute("SET LOCAL ROLE sus360_loader_writer")
            self.assertEqual(conn.execute("SELECT current_user").fetchone()[0], "sus360_loader_writer")
            for query in ("INSERT INTO serving.releases DEFAULT VALUES",
                          "INSERT INTO serving.current_release DEFAULT VALUES",
                          "INSERT INTO serving.release_territories DEFAULT VALUES",
                          "UPDATE internal_metadata.candidates SET manifest_sha256=repeat('a',64)"):
                with self.subTest(query=query), self.assertRaises(psycopg.errors.InsufficientPrivilege):
                    conn.execute(query)
                conn.rollback()
        with psycopg.connect(self.approver_dsn) as conn:
            for query in ("DELETE FROM internal_metadata.candidates",
                          "UPDATE internal_metadata.candidate_observations SET value=0",
                          "DELETE FROM serving.approved_observations",
                          "DELETE FROM serving.releases",
                          "CREATE TABLE serving.evil (id int)"):
                conn.execute("SET LOCAL ROLE sus360_release_approver")
                with self.subTest(query=query), self.assertRaises(psycopg.errors.InsufficientPrivilege):
                    conn.execute(query)
                conn.rollback()
            conn.execute("SET LOCAL ROLE sus360_release_approver")
            conn.execute("GRANT ALL ON serving.releases TO PUBLIC")
        with self._owner() as conn:
            self.assertFalse(conn.execute("""SELECT has_table_privilege('public',
                'serving.releases','SELECT')""").fetchone()[0])
            self.assertTrue(conn.execute("""SELECT has_table_privilege('sus360_api_reader',
                'serving.public_observation_detail','SELECT')""").fetchone()[0])
            for view in ("public_territories", "public_indicators", "public_sources",
                         "public_release_coverage"):
                self.assertTrue(conn.execute("SELECT has_table_privilege('sus360_api_reader',%s,'SELECT')",
                                             ("serving." + view,)).fetchone()[0], view)

    def test_checksums_and_migration_idempotency(self):
        from sus360.serving import migrate
        self.assertEqual(migrate(self.dsn, postgis=False), [])
        with self._owner() as conn:
            recorded = dict(conn.execute("SELECT name,sha256 FROM internal_metadata.schema_migrations").fetchall())
            from importlib.resources import files
            for name, sha in recorded.items():
                self.assertEqual(sha, digest(files("sus360").joinpath("sql", name).read_bytes()))

    def test_cli_approve_sanitizes_errors(self):
        import subprocess
        import sys
        with tempfile.TemporaryDirectory() as path:
            catalog_path = Path(path) / "catalog.json"
            catalog_path.write_bytes(json_bytes(self.catalog))
            env = dict(os.environ, SUS360_DATABASE_URL=self.api_dsn)
            run = subprocess.run([sys.executable, "-m", "sus360.serving", "approve",
                                  "--candidate-id", self.candidate_id,
                                  "--approval-evidence", EVIDENCE_TEXT,
                                  "--catalog-metadata", str(catalog_path)],
                                 env=env, capture_output=True, text=True)
            self.assertEqual(run.returncode, 1)
            self.assertNotIn("fixture_only", run.stdout + run.stderr)
            self.assertNotIn("127.0.0.1", run.stdout + run.stderr)
            self.assertIn("Serving failed:", run.stderr)


if __name__ == "__main__":
    unittest.main()
