"""Dagster integration with synthetic data, no live HTTP calls."""
from importlib.util import find_spec
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch

from sus360.connectors.base import Download, ConnectorError
from sus360.connectors.cnes import CNESConnector, CNES_HOSTS
from sus360.connectors.http import HttpClient
from sus360.connectors.ibge import IBGEConnector, HOSTS
from test_cnes import make_archive
from test_connectors import HEADER, encoded, population
from test_silver import FixtureConnector


class FailedConnector(FixtureConnector):
    def fetch(self, resource):
        raise ConnectorError("HTTP_503")


@unittest.skipUnless(find_spec("dagster") and find_spec("dbt"), "install .[gold,orchestration]")
class OrchestrationTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        from dagster import DagsterInstance
        from sus360.orchestration import BatchSettings, defs, run_config

        temp = tempfile.TemporaryDirectory()
        cls.addClassCleanup(temp.cleanup)
        cls.root = Path(temp.name)
        cls.project = Path(__file__).resolve().parents[1] / "dbt"
        cls.instance = DagsterInstance.ephemeral()
        cls.addClassCleanup(cls.instance.dispose)
        cls.job = defs.get_job_def("pilot_batch")
        cls.refresh_config = run_config(BatchSettings(local_root=str(cls.root), project_dir=str(cls.project), mode="refresh"))
        cls.config = staticmethod(run_config)
        downloads = []
        for resource in IBGEConnector(HttpClient(HOSTS), years=(2024,)).discover():
            if resource.partition.startswith("population"):
                body = [HEADER, population("5208707"), population("3170206", value="2000")]
            elif resource.partition.endswith("52"):
                body = [{"id": 5208707, "nome": "Goiânia"}]
            else:
                body = [{"id": 3170206, "nome": "Uberlândia"}]
            downloads.append(Download(resource, encoded(body), 200, "application/json"))
        cls.ibge = FixtureConnector(downloads)
        resource = CNESConnector(HttpClient(CNES_HOSTS)).discover()[0]
        cls.cnes = FixtureConnector([Download(resource, make_archive(), 200, "application/zip", payload_format="zip")])
        with patch("sus360.orchestration.connector_for", side_effect={"ibge": cls.ibge, "cnes": cls.cnes}.__getitem__):
            cls.first = cls.job.execute_in_process(run_config=cls.refresh_config, instance=cls.instance)

    def test_refresh_builds_all_assets(self):
        self.assertTrue(self.first.success)
        result = self.first.output_for_node("gold_bundle")
        self.assertEqual(result["outcome"], "new_bundle")
        self.assertEqual(result["rows"]["observations"], 6)
        self.assertEqual(result["publication_status"], "not_approved")
        self.assertEqual(len(self.first.get_asset_materialization_events()), 4)

    def test_replay_uses_explicit_receipts_without_network(self):
        from sus360.orchestration import BatchSettings
        settings = BatchSettings(mode="replay", local_root=str(self.root), project_dir=str(self.project),
                                 ibge_run=self.first.output_for_node("bronze_ibge")["receipt_id"],
                                 cnes_run=self.first.output_for_node("bronze_cnes")["receipt_id"])
        with patch("sus360.orchestration.connector_for", side_effect=AssertionError("network forbidden")):
            second = self.job.execute_in_process(run_config=self.config(settings), instance=self.instance)
        self.assertEqual(second.output_for_node("gold_bundle")["outcome"], "known_bundle")
        self.assertEqual(second.output_for_node("gold_bundle")["bundle_id"],
                         self.first.output_for_node("gold_bundle")["bundle_id"])

    def test_source_failure_blocks_silver_and_gold_and_preserves_previous(self):
        before = set((self.root / "gold").iterdir())
        with patch("sus360.orchestration.connector_for",
                   side_effect={"ibge": FailedConnector(list(self.ibge.downloads.values())),
                                "cnes": self.cnes}.__getitem__):
            result = self.job.execute_in_process(run_config=self.refresh_config, instance=self.instance,
                                                 raise_on_error=False)
        self.assertFalse(result.success)
        self.assertTrue(result.is_node_failed("bronze_ibge"))
        materialized = {event.step_key for event in result.get_asset_materialization_events()}
        self.assertNotIn("silver_bundle", materialized)
        self.assertNotIn("gold_bundle", materialized)
        self.assertEqual(before, set((self.root / "gold").iterdir()))

    def test_silver_failure_blocks_gold(self):
        from sus360.silver import SilverError
        with patch("sus360.orchestration.connector_for", side_effect={"ibge": self.ibge, "cnes": self.cnes}.__getitem__), \
             patch("sus360.orchestration.build_silver", side_effect=SilverError("PAYLOAD_INTEGRITY")):
            result = self.job.execute_in_process(run_config=self.refresh_config, instance=self.instance,
                                                 raise_on_error=False)
        self.assertFalse(result.success)
        self.assertTrue(result.is_node_failed("silver_bundle"))
        self.assertNotIn("gold_bundle", {event.step_key for event in result.get_asset_materialization_events()})

    def test_gold_failure_preserves_previous_candidate(self):
        from sus360.gold import GoldError
        before = set((self.root / "gold").iterdir())
        with patch("sus360.orchestration.connector_for", side_effect={"ibge": self.ibge, "cnes": self.cnes}.__getitem__), \
             patch("sus360.orchestration.build_gold", side_effect=GoldError("DBT_BUILD_FAILED")):
            result = self.job.execute_in_process(run_config=self.refresh_config, instance=self.instance,
                                                 raise_on_error=False)
        self.assertFalse(result.success)
        self.assertTrue(result.is_node_failed("gold_bundle"))
        self.assertNotIn("gold_bundle", {event.step_key for event in result.get_asset_materialization_events()})
        self.assertEqual(before, set((self.root / "gold").iterdir()))

    def test_stale_run_output_blocked(self):
        from types import SimpleNamespace
        from dagster import Failure
        from sus360.orchestration import same_run
        context = SimpleNamespace(run=SimpleNamespace(run_id="current"))
        with self.assertRaises(Failure):
            same_run(context, {"dagster_run_id": "previous"})
        same_run(context, {"dagster_run_id": "current"})

    def test_schedule_is_opt_in(self):
        from dagster import DefaultScheduleStatus
        from sus360.orchestration import weekly_refresh
        self.assertEqual(weekly_refresh.default_status, DefaultScheduleStatus.STOPPED)
        self.assertEqual(weekly_refresh.cron_schedule, "0 3 * * 1")
        self.assertEqual(weekly_refresh.execution_timezone, "America/Sao_Paulo")


if __name__ == "__main__":
    unittest.main()
