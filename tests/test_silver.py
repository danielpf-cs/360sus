"""Silver integration tests using synthetic, unsourced fixtures only."""
import json
from pathlib import Path
import tempfile
import unittest

import duckdb

from sus360.bronze import BronzeStore
from sus360.connectors.base import Download
from sus360.connectors.cnes import CNESConnector, CNES_HOSTS
from sus360.connectors.http import HttpClient
from sus360.connectors.ibge import IBGEConnector, HOSTS
from sus360.silver import SilverError, build
from test_cnes import make_archive, row
from test_connectors import HEADER, encoded, population


class FixtureConnector:
    def __init__(self, downloads):
        self.downloads = {item.resource: item for item in downloads}

    def discover(self):
        return tuple(self.downloads)

    def fetch(self, resource):
        return self.downloads[resource]


class SilverTests(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name) / "bronze"
        self.output = Path(temp.name) / "silver"
        self.store = BronzeStore(self.root)
        self.ibge = self.collect_ibge()
        self.cnes = self.collect_cnes()

    def collect_ibge(self, years=(2022, 2023, 2024, 2025), value="1000"):
        resources = IBGEConnector(HttpClient(HOSTS), years=years).discover()
        downloads = []
        for resource in resources:
            name = resource.partition
            if name.startswith("population-"):
                year = name.split("-")[1]
                body = [HEADER] if year == "2023" else [
                    HEADER, population("5208707", year, value), population("3170206", year, "2000")]
            elif name.endswith("52"):
                body = [{"id": 5208707, "nome": "Goiânia"}]
            else:
                body = [{"id": 3170206, "nome": "Uberlândia"}]
            downloads.append(Download(resource, encoded(body), 200, "application/json"))
        return self.store.collect(FixtureConnector(downloads))["run_id"]

    def collect_cnes(self, rows=None):
        resource = CNESConnector(HttpClient(CNES_HOSTS)).discover()[0]
        item = Download(resource, make_archive(rows), 200, "application/zip", payload_format="zip")
        return self.store.collect(FixtureConnector([item]))["run_id"]

    def build(self, **kwargs):
        if not kwargs:
            kwargs = {"ibge_run": self.ibge, "cnes_run": self.cnes}
        return build(self.root, self.output, **kwargs)

    def test_typed_parquet_and_missing_population(self):
        result = self.build()
        self.assertEqual(result["quality"]["rows"],
                         {"dim_territory": 2, "fact_population": 8, "fact_bed_month": 2})
        self.assertTrue(all(v == 0 for v in result["quality"]["zero_violation_checks"].values()))
        self.assertEqual(result["publication_status"], "not_approved")
        path = Path(result["path"])
        with duckdb.connect(":memory:") as con:
            pop = con.read_parquet(str(path / "fact_population.parquet"))
            self.assertEqual(pop.filter("year=2023").project("population,status,reason_code").fetchall(),
                             [(None, "missing", "SOURCE_EMPTY_2023")] * 2)
            self.assertEqual(pop.filter("year=2024").project("typeof(population),typeof(ibge7)").fetchall(),
                             [("BIGINT", "VARCHAR")] * 2)
            beds = con.read_parquet(str(path / "fact_bed_month.parquet"))
            self.assertEqual(beds.filter("ibge7='5208707'").project("ibge6,cnes,existing_count,sus_count").fetchone(),
                             ("520870", "0000001", 10, 5))

    def test_same_content_new_receipt_same_bundle(self):
        first = self.build()
        second = self.build(ibge_run=self.collect_ibge(), cnes_run=self.cnes)
        self.assertEqual(first["bundle_id"], second["bundle_id"])
        self.assertEqual(second["outcome"], "known_bundle")
        self.assertEqual(len(list(self.output.iterdir())), 1)

    def test_revision_creates_new_bundle_and_preserves_prior(self):
        first = self.build()
        before = (Path(first["path"]) / "manifest.json").read_bytes()
        second = self.build(ibge_run=self.collect_ibge(value="1100"), cnes_run=self.cnes)
        self.assertNotEqual(first["bundle_id"], second["bundle_id"])
        self.assertEqual(before, (Path(first["path"]) / "manifest.json").read_bytes())

    def test_latest_skips_run_missing_2024(self):
        self.collect_ibge(years=(2023,))
        result = self.build(latest=True)
        self.assertEqual(result["ibge_run"], self.ibge)
        self.assertEqual(result["cnes_run"], self.cnes)

    def test_explicit_selection_required(self):
        with self.assertRaisesRegex(SilverError, "SELECT_BOTH_RUNS_OR_LATEST"):
            build(self.root, self.output)
        with self.assertRaisesRegex(SilverError, "SELECT_BOTH_RUNS_OR_LATEST"):
            self.build(latest=True, ibge_run=self.ibge)

    def test_wrong_source_run_rejected(self):
        with self.assertRaisesRegex(SilverError, "WRONG_RUN_SOURCE"):
            self.build(ibge_run=self.cnes, cnes_run=self.ibge)

    def test_bronze_corruption_rejected_even_for_known_bundle(self):
        first = self.build()
        payload = next(self.root.glob("snapshots/ibge/population-2024-pilot/*/payload.json"))
        payload.write_bytes(b"corrupt")
        with self.assertRaisesRegex(SilverError, "PAYLOAD_INTEGRITY"):
            self.build()
        self.assertEqual(list(self.output.iterdir()), [Path(first["path"])])

    def test_receipt_path_tampering_rejected(self):
        path = self.root / "runs" / f"{self.ibge}.json"
        receipt = json.loads(path.read_bytes())
        receipt["resources"][0]["snapshot"] = "../../unexpected"
        path.write_text(json.dumps(receipt))
        with self.assertRaisesRegex(SilverError, "SNAPSHOT_REFERENCE_MISMATCH"):
            self.build()

    def test_unresolved_ibge6_never_inferred(self):
        cnes = self.collect_cnes([row(ibge="520001"), row("MG", "317020")])
        with self.assertRaisesRegex(SilverError, "UNRESOLVED_CROSSWALK"):
            self.build(ibge_run=self.ibge, cnes_run=cnes)
        self.assertEqual(list(self.output.iterdir()), [])

    def test_corrupt_silver_payload_rejected(self):
        first = self.build()
        (Path(first["path"]) / "fact_population.parquet").write_bytes(b"corrupt")
        with self.assertRaisesRegex(SilverError, "SILVER_PAYLOAD_INTEGRITY"):
            self.build()

    def test_manifest_cannot_claim_publication(self):
        first = self.build()
        path = Path(first["path"]) / "manifest.json"
        manifest = json.loads(path.read_bytes())
        manifest["publication_status"] = "approved"
        path.write_text(json.dumps(manifest))
        with self.assertRaisesRegex(SilverError, "SILVER_MANIFEST_CONFLICT"):
            self.build()

    def test_explicit_zero_beds_is_not_missing(self):
        cnes = self.collect_cnes([row(QTDE_EXISTENTE="0", QTDE_SUS="0"), row("MG", "317020")])
        result = self.build(ibge_run=self.ibge, cnes_run=cnes)
        with duckdb.connect(":memory:") as con:
            beds = con.read_parquet(str(Path(result["path"]) / "fact_bed_month.parquet"))
            self.assertEqual(beds.filter("ibge7='5208707'").project("existing_count,sus_count").fetchone(), (0, 0))
