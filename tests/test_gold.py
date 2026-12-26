"""dbt integration against synthetic Bronze data. No network access."""
from decimal import Decimal
from importlib.util import find_spec
from pathlib import Path
import shutil
import tempfile
import unittest

import duckdb

from sus360.bronze import BronzeStore
from sus360.connectors.base import Download
from sus360.connectors.cnes import CNESConnector, CNES_HOSTS
from sus360.connectors.http import HttpClient
from sus360.connectors.ibge import IBGEConnector, HOSTS
from sus360.gold import GoldError, build
from sus360.silver import SilverError, build as build_silver
from test_cnes import make_archive, row
from test_connectors import HEADER, encoded, population
from test_silver import FixtureConnector


@unittest.skipUnless(find_spec("dbt") is not None, "install .[gold] to run dbt integration")
class GoldTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        temp = tempfile.TemporaryDirectory()
        cls.addClassCleanup(temp.cleanup)
        cls.root = Path(temp.name)
        cls.project = Path(__file__).resolve().parents[1] / "dbt"
        bronze = cls.root / "bronze"
        store = BronzeStore(bronze)
        downloads = []
        for resource in IBGEConnector(HttpClient(HOSTS), years=(2024,)).discover():
            if resource.partition.startswith("population"):
                body = [HEADER, population("5208707"), population("3170206", value="2000")]
            elif resource.partition.endswith("52"):
                body = [{"id": 5208707, "nome": "Goiânia"}]
            else:
                body = [{"id": 3170206, "nome": "Uberlândia"}, {"id": 3106200, "nome": "Belo Horizonte"}]
            downloads.append(Download(resource, encoded(body), 200, "application/json"))
        ibge = store.collect(FixtureConnector(downloads))["run_id"]
        resource = CNESConnector(HttpClient(CNES_HOSTS)).discover()[0]
        data = make_archive([row(QTDE_EXISTENTE="0", QTDE_SUS="0"), row("MG", "310620")])
        cnes = store.collect(FixtureConnector([Download(resource, data, 200, "application/zip", payload_format="zip")]))["run_id"]
        cls.silver = Path(build_silver(bronze, cls.root / "silver", ibge_run=ibge, cnes_run=cnes)["path"])
        cls.output = cls.root / "gold"
        cls.result = build(cls.silver, cls.output, cls.project)
        cls.bundle = Path(cls.result["path"])

    def test_zero_missing_and_lineage(self):
        self.assertEqual(self.result["rows"], {"observations": 6, "observation_lineage": 14, "coverage": 3})
        self.assertGreaterEqual(self.result["dbt_tests_passed"], 15)
        self.assertEqual(self.result["publication_status"], "not_approved")
        with duckdb.connect() as con:
            obs = con.read_parquet(str(self.bundle / "observations.parquet"))
            zero = obs.filter("ibge7='5208707' and indicator_id='I07'").project("value,numerator,denominator,value_status").fetchone()
            self.assertEqual(zero, (Decimal(0), Decimal(0), Decimal(1000), "provisional"))
            missing = obs.filter("ibge7='3170206' and indicator_id='I07'").project("value,numerator,denominator,value_status").fetchone()
            self.assertEqual(missing, (None, None, None, "missing"))
            cov = con.read_parquet(str(self.bundle / "coverage.parquet"))
            self.assertEqual(cov.filter("indicator_id='I07'").project("expected_count,provisional_count,missing_count,approved_count").fetchone(),
                             (2, 1, 1, 0))

    def test_repeat_is_idempotent(self):
        second = build(self.silver, self.output, self.project)
        self.assertEqual(second["outcome"], "known_bundle")
        self.assertEqual(second["bundle_id"], self.result["bundle_id"])
        self.assertEqual(len(list(self.output.iterdir())), 1)

    def test_corrupt_silver_rejected_before_dbt(self):
        copied = self.root / "corrupted" / self.silver.name
        shutil.copytree(self.silver, copied)
        (copied / "fact_population.parquet").write_bytes(b"corrupt")
        with self.assertRaisesRegex(SilverError, "SILVER_PAYLOAD_INTEGRITY"):
            build(copied, self.output, self.project)

    def test_failed_dbt_test_does_not_publish(self):
        project = self.root / "invalid_project"
        shutil.copytree(self.project, project)
        (project / "tests" / "intentional_failure.sql").write_text("select 1 as failed")
        output = self.root / "failed_gold"
        with self.assertRaisesRegex(GoldError, "DBT_BUILD_FAILED"):
            build(self.silver, output, project)
        self.assertEqual(list(output.iterdir()), [])


if __name__ == "__main__":
    unittest.main()
