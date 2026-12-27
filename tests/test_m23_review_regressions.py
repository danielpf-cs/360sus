"""Discriminating regressions for the eight M2.3 code review findings."""
from __future__ import annotations

import os
from pathlib import Path
import re
import subprocess
import sys
import unittest
from uuid import UUID

from sus360.approval import (ApprovalError, _validate_gold_project_identity, parse_catalog)
from sus360.api import app
from sus360.gold import project_hashes
from sus360.services import ServingService
from test_approval import synthetic_catalog
from test_api import RID, FakeRepository


class CatalogReviewRegressionTests(unittest.TestCase):
    def test_unapproved_source_cannot_back_a_declared_snapshot(self):
        for role, source_id in (("geography", "S_BEDS"), ("population", "S_POP"), ("beds", "S_BEDS")):
            for status in ("pending", "restricted"):
                with self.subTest(role=role, status=status):
                    catalog = synthetic_catalog("cr23-01")
                    next(s for s in catalog["sources"] if s["source_id"] == source_id)["terms_status"] = status
                    with self.assertRaises(ApprovalError) as caught:
                        parse_catalog(catalog)
                    self.assertEqual(caught.exception.code, "SOURCE_TERMS_NOT_APPROVED")

    def test_pending_source_without_snapshot_remains_catalog_metadata_only(self):
        catalog = synthetic_catalog("cr23-01-metadata")
        catalog["sources"].append({
            "source_id": "S_PENDING", "agency": "Synthetic pending agency",
            "dataset": "Metadata only", "url": "https://example.invalid/pending",
            "attribution": "Synthetic metadata", "terms_status": "pending", "license": None,
        })
        parsed = parse_catalog(catalog)
        self.assertEqual(parsed["sources"][-1]["terms_status"], "pending")
        self.assertFalse(any(p["source_id"] == "S_PENDING" for p in parsed["source_snapshots"]))

    def test_approved_method_metadata_must_match_gold_contract(self):
        catalog = synthetic_catalog("cr23-03")
        definition = next(d for d in catalog["indicator_definitions"] if d["indicator_id"] == "I07")
        definition["formula"] = "100 * L / P"
        definition["unit"] = "beds/100"
        with self.assertRaises(ApprovalError) as caught:
            parse_catalog(catalog)
        self.assertEqual(caught.exception.code, "INDICATOR_METHOD_CONTRACT_MISMATCH")

    def test_method_description_can_change_without_changing_method_contract(self):
        catalog = synthetic_catalog("cr23-03-description")
        definition = next(d for d in catalog["indicator_definitions"] if d["indicator_id"] == "I07")
        definition["description"] = "Clarified synthetic description."
        parse_catalog(catalog)

    def test_candidate_identity_pins_complete_real_gold_project(self):
        project_dir = Path(__file__).resolve().parents[1] / "dbt"
        real_hashes = project_hashes(project_dir)
        _validate_gold_project_identity({"project_hashes": real_hashes})
        for dependency in ("models/intermediate/int_pilot_inputs.sql",
                           "models/staging/stg_beds.sql"):
            changed = dict(real_hashes)
            changed[dependency] = "c" * 64
            with self.subTest(dependency=dependency):
                try:
                    _validate_gold_project_identity({"project_hashes": changed})
                except ApprovalError as caught:
                    self.assertEqual(caught.code, "GOLD_METHOD_VERSION_HASH_MISMATCH")
                else:
                    self.fail(f"changed semantic dependency {dependency} was accepted")
        incomplete = dict(real_hashes)
        del incomplete["models/staging/stg_beds.sql"]
        try:
            _validate_gold_project_identity({"project_hashes": incomplete})
        except ApprovalError as caught:
            self.assertEqual(caught.code, "CANDIDATE_GOLD_PROJECT_UNVERIFIED")
        else:
            self.fail("manifest missing a required semantic dependency was accepted")

    def test_territory_parent_cycles_are_rejected(self):
        base = synthetic_catalog("cr23-08")
        cases = [
            {"52": "5208707", "5208707": "52"},
            {"52": "31", "31": "5208707", "5208707": "52"},
        ]
        for links in cases:
            with self.subTest(links=links):
                catalog = synthetic_catalog("cr23-08")
                by_id = {t["territory_id"]: t for t in catalog["territories"]}
                for territory_id, parent_id in links.items():
                    by_id[territory_id]["parent_id"] = parent_id
                with self.assertRaises(ApprovalError) as caught:
                    parse_catalog(catalog)
                self.assertEqual(caught.exception.code, "CATALOG_TERRITORY_CYCLE")

    def test_territory_parent_must_cover_child_validity(self):
        catalog = synthetic_catalog("cr23-08-validity")
        state = next(t for t in catalog["territories"] if t["territory_id"] == "52")
        state["valid_to"] = "2024-06-01"
        with self.assertRaises(ApprovalError) as caught:
            parse_catalog(catalog)
        self.assertEqual(caught.exception.code, "CATALOG_PARENT_VALIDITY_MISMATCH")

    def test_supported_municipality_parent_level_is_checked(self):
        catalog = synthetic_catalog("cr23-08-level")
        by_id = {t["territory_id"]: t for t in catalog["territories"]}
        by_id["5208707"]["parent_id"] = "3170206"
        with self.assertRaises(ApprovalError) as caught:
            parse_catalog(catalog)
        self.assertEqual(caught.exception.code, "CATALOG_TERRITORY_PARENT_LEVEL_INVALID")


class IndicatorMethodSelectionRegressionTests(unittest.TestCase):
    class Repository(FakeRepository):
        def indicator_approval_status(self, release_id, indicator_id, *method_version_arg):
            statuses = {"pilot-gold-v1": "approved", "zzz-future": "not_approved"}
            if not method_version_arg:
                # Mirrors the bad lexicographic-last lookup found in CR23-02.
                return "not_approved"
            method_version = method_version_arg[0]
            if method_version is None:
                return "approved"
            return statuses.get(method_version, "unknown")

        def has_indicator_definition_catalog(self, release_id):
            return True

    def setUp(self):
        self.repo = self.Repository()
        self.service = ServingService(self.repo)

    def call(self, method_version):
        return self.service.list_observations(
            release_id=RID, territory_id="5208707", indicator_id="I07",
            year_from=2024, year_to=2024, method_version=method_version,
            category_code="all", territorial_role=None, period_kind="year",
            limit=50, cursor=None)

    def test_explicit_approved_version_is_not_blocked_by_unapproved_later_version(self):
        self.assertEqual(self.call("pilot-gold-v1")["data"][0]["method_version"], "m1")

    def test_unapproved_version_is_blocked_and_unknown_version_is_distinguished(self):
        with self.assertRaises(Exception) as caught:
            self.call("zzz-future")
        self.assertEqual(getattr(caught.exception, "code", None), "INDICATOR_NOT_APPROVED")
        with self.assertRaises(Exception) as caught:
            self.call("unknown-version")
        self.assertEqual(getattr(caught.exception, "code", None), "INDICATOR_METHOD_VERSION_NOT_FOUND")

    def test_omitted_version_uses_available_approved_definition(self):
        self.assertEqual(self.call(None)["data"][0]["indicator_id"], "I07")


class CliAndDocumentationReviewRegressionTests(unittest.TestCase):
    def test_approve_cli_module_and_entrypoint_sanitize_candidate_error(self):
        commands = ([sys.executable, "-m", "sus360.serving"],
                    [str(Path(sys.executable).parent / "sus360-serving")])
        for command in commands:
            with self.subTest(command=command):
                env = dict(os.environ, SUS360_DATABASE_URL=
                           "postgresql://review_user:review_secret@127.0.0.1:1/review?connect_timeout=1")
                result = subprocess.run(
                    [*command, "approve", "--candidate-id", "bad",
                     "--approval-evidence", "Synthetic review evidence string",
                     "--catalog-metadata", "/does/not/exist"],
                    env=env, capture_output=True, text=True, timeout=10)
                output = result.stdout + result.stderr
                self.assertNotEqual(result.returncode, 0)
                self.assertNotIn("Traceback", output)
                self.assertNotIn("review_secret", output)
                self.assertIn("Serving failed: CANDIDATE_ID_INVALID", output)

    def test_migrate_and_load_failures_remain_sanitized(self):
        for command in ("migrate", "load"):
            with self.subTest(command=command):
                env = dict(os.environ, SUS360_DATABASE_URL=
                           "postgresql://review_user:review_secret@127.0.0.1:1/review?connect_timeout=1")
                args = [sys.executable, "-m", "sus360.serving", command]
                if command == "load":
                    args.extend(["--gold-bundle", "/does/not/exist"])
                result = subprocess.run(args, env=env, capture_output=True, text=True, timeout=10)
                output = result.stdout + result.stderr
                self.assertNotEqual(result.returncode, 0)
                self.assertNotIn("Traceback", output)
                self.assertNotIn("review_secret", output)
                self.assertIn("Serving failed:", output)

    def test_fedora_validation_uses_independent_disposable_instances(self):
        text = Path("docs/implementation-plan-m2.3.md").read_text()
        self.assertNotIn("podman compose up", text)
        self.assertIn("sus360-m23-postgis", text)
        self.assertIn("127.0.0.1:5435", text)
        self.assertIn("127.0.0.1:5436", text)
        self.assertIn("SUS360_TEST_DSN", text)
        self.assertIn("SUS360_DATABASE_URL", text)
        override = 'export SUS360_TEST_APPROVAL_DSN="$SUS360_TEST_DSN"'
        commands = text.split("### Comandos para Fedora", 1)[1]
        blocks = re.findall(r"```bash\n(.*?)\n```", commands, flags=re.S)
        # M2.3 now documents a third isolated benchmark command after the two
        # database integration profiles; only the first two blocks run unittest.
        self.assertGreaterEqual(len(blocks), 2)
        for block in blocks[:2]:
            self.assertIn("set -euo pipefail", block)
            self.assertIn("trap cleanup EXIT", block)
            self.assertIn(override, block)
            self.assertLess(block.index(override), block.index("python -m unittest discover"))
            env = dict(os.environ, SUS360_TEST_APPROVAL_DSN="postgresql://other.invalid/unsafe",
                       SUS360_TEST_DSN="postgresql://postgres@127.0.0.1:5435/postgres")
            result = subprocess.run(
                ["bash", "-c", override + '; printf "%s" "$SUS360_TEST_APPROVAL_DSN"'],
                env=env, capture_output=True, text=True, check=True, timeout=5)
            self.assertEqual(result.stdout, env["SUS360_TEST_DSN"])


if __name__ == "__main__":
    unittest.main()
