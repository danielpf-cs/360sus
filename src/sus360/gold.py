"""Build an immutable, private dbt Gold candidate from an explicit Silver bundle."""
from __future__ import annotations

import argparse
from importlib.metadata import version, PackageNotFoundError
import json
import os
from pathlib import Path
import re
import shutil
import subprocess
import sys
import tempfile

import duckdb

from .bronze import digest, json_bytes
from .silver import SilverError, read_json, verify_existing as verify_silver

VERSION = "gold-pilot-v1"
TABLES = {"observations": "ibge7, indicator_id",
          "observation_lineage": "lineage_key, input_role",
          "coverage": "indicator_id"}


class GoldError(ValueError):
    pass


def require(condition, code):
    if not condition:
        raise GoldError(code)


def hash_id(value):
    return isinstance(value, str) and re.fullmatch(r"[0-9a-f]{64}", value) is not None


def source_hash(identity, partition):
    inputs = identity.get("inputs")
    require(isinstance(inputs, list) and all(isinstance(i, dict) for i in inputs), "INVALID_SOURCE_HASH")
    matches = [i.get("sha256") for i in inputs if i.get("partition") == partition]
    require(len(matches) == 1 and hash_id(matches[0]), "INVALID_SOURCE_HASH")
    return matches[0]


def project_hashes(project):
    paths = [project / "dbt_project.yml", project / "profiles.yml"]
    for folder in ("models", "macros", "tests"):
        paths.extend(p for p in (project / folder).rglob("*") if p.is_file() and p.suffix in (".sql", ".yml", ".yaml"))
    return {str(p.relative_to(project)): digest(p.read_bytes()) for p in sorted(paths)}


def prior_bundle(folder, identity):
    manifest = read_json(folder / "manifest.json")
    require(isinstance(manifest, dict) and manifest.get("identity") == identity
            and manifest.get("bundle_id") == folder.name
            and manifest.get("publication_status") == "not_approved", "GOLD_MANIFEST_CONFLICT")
    require(isinstance(manifest.get("tables"), dict) and set(manifest["tables"]) == set(TABLES),
            "GOLD_TABLES_MISSING")
    require(type(manifest.get("dbt_tests_passed")) is int and manifest["dbt_tests_passed"] > 0,
            "GOLD_TEST_METADATA")
    for name, meta in manifest["tables"].items():
        require(isinstance(meta, dict) and digest((folder / f"{name}.parquet").read_bytes()) == meta.get("sha256"),
                "GOLD_PAYLOAD_INTEGRITY")
    return manifest


def export_tables(database, stage):
    tables = {}
    with duckdb.connect(str(database), read_only=True) as con:
        for name, order in TABLES.items():
            path = stage / f"{name}.parquet"
            literal = str(path).replace("'", "''")
            con.execute(f"COPY (SELECT * FROM main.{name} ORDER BY {order}) TO '{literal}' (FORMAT PARQUET, COMPRESSION ZSTD)")
            n = con.execute(f"SELECT count(*) FROM main.{name}").fetchone()[0]
            require(con.read_parquet(str(path)).count("*").fetchone()[0] == n, "GOLD_EXPORT_COUNT")
            tables[name] = {"sha256": digest(path.read_bytes()), "rows": n}
    require({k: v["rows"] for k, v in tables.items()} ==
            {"observations": 6, "observation_lineage": 14, "coverage": 3}, "GOLD_SCOPE_COUNT")
    return tables


def build(silver: Path, output: Path, project: Path) -> dict:
    silver, output, project = silver.resolve(), output.resolve(), project.resolve()
    require(hash_id(silver.name), "INVALID_SILVER_BUNDLE_ID")
    manifest = read_json(silver / "manifest.json")
    require(isinstance(manifest, dict) and isinstance(manifest.get("identity"), dict), "INVALID_SILVER_MANIFEST")
    silver_identity = manifest["identity"]
    require(digest(json_bytes(silver_identity)) == silver.name, "SILVER_IDENTITY_MISMATCH")
    verify_silver(silver, silver_identity)
    try:
        engines = {package: version(package) for package in ("dbt-core", "dbt-duckdb", "duckdb")}
    except PackageNotFoundError:
        raise GoldError("INSTALL_GOLD_EXTRA: pip install -e '.[gold]'") from None
    identity = {"transform_version": VERSION, "silver_bundle_id": silver.name,
                "silver_manifest_sha256": digest((silver / "manifest.json").read_bytes()),
                "project_hashes": project_hashes(project), "engine_versions": engines,
                "scope": "Goiânia and Uberlândia, 2024, I01/I06/I07, provisional"}
    variables = {"silver_bundle": silver.name, "population_sha": source_hash(silver_identity, "population-2024-pilot"),
                 "beds_sha": source_hash(silver_identity, "beds-2024")}
    bundle_id = digest(json_bytes(identity))
    output.mkdir(parents=True, exist_ok=True, mode=0o700)
    folder = output / bundle_id
    outcome = "new_bundle"
    if folder.exists():
        result = prior_bundle(folder, identity)
        outcome = "known_bundle"
    else:
        stage = Path(tempfile.mkdtemp(prefix=".stage-", dir=output))
        try:
            # Copy the exact project to staging, so generated files never enter the repo.
            staged_project = stage / "project"
            for relative, expected in identity["project_hashes"].items():
                dst = staged_project / relative
                dst.parent.mkdir(parents=True, exist_ok=True)
                data = (project / relative).read_bytes()
                require(digest(data) == expected, "DBT_PROJECT_CHANGED")
                dst.write_bytes(data)
            database = stage / "gold.duckdb"
            env = dict(os.environ, SUS360_SILVER_DIR=str(silver), SUS360_GOLD_DATABASE=str(database),
                       DBT_SEND_ANONYMOUS_USAGE_STATS="false", DBT_PARTIAL_PARSE="false")
            cmd = [sys.executable, "-c", "from dbt.cli.main import cli; cli()", "build",
                   "--project-dir", str(staged_project), "--profiles-dir", str(staged_project),
                   "--vars", json.dumps(variables)]
            run = subprocess.run(cmd, env=env, cwd=staged_project, capture_output=True, text=True, timeout=180)
            if run.returncode:
                print(run.stdout, file=sys.stderr)
                print(run.stderr, file=sys.stderr)
                raise GoldError("DBT_BUILD_FAILED")
            run_results = json.loads((staged_project / "target" / "run_results.json").read_text())
            tests = [r for r in run_results["results"] if r["unique_id"].startswith("test.")]
            require(bool(tests) and all(r["status"] == "pass" for r in tests), "DBT_TEST_GATE")
            # Recheck input integrity after dbt read it, before promoting any data.
            verify_silver(silver, silver_identity)
            require(digest((silver / "manifest.json").read_bytes()) == identity["silver_manifest_sha256"],
                    "SILVER_CHANGED")
            tables = export_tables(database, stage)
            result = {"bundle_id": bundle_id, "identity": identity, "publication_status": "not_approved",
                      "tables": tables, "dbt_tests_passed": len(tests)}
            # Persist only candidate Parquet and deterministic provenance. No serving DB.
            shutil.rmtree(staged_project)
            database.unlink()
            (stage / "manifest.json").write_bytes(json_bytes(result))
            try:
                os.rename(stage, folder)
            except OSError:
                if not folder.exists():
                    raise
                result = prior_bundle(folder, identity)
                outcome = "known_bundle"
        finally:
            if stage.exists():
                shutil.rmtree(stage)
    return {"outcome": outcome, "bundle_id": bundle_id, "path": str(folder),
            "publication_status": "not_approved", "dbt_tests_passed": result["dbt_tests_passed"],
            "rows": {k: v["rows"] for k, v in result["tables"].items()}}


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--silver-bundle", type=Path, required=True)
    parser.add_argument("--output", type=Path, default=Path(".local/gold"))
    parser.add_argument("--project-dir", type=Path, default=Path("dbt"))
    args = parser.parse_args()
    try:
        print(json.dumps(build(args.silver_bundle, args.output, args.project_dir), indent=2))
    except (GoldError, SilverError, OSError, duckdb.Error, subprocess.TimeoutExpired) as exc:
        parser.exit(1, f"Gold build failed: {exc if isinstance(exc, (GoldError, SilverError)) else type(exc).__name__}\n")


if __name__ == "__main__":
    main()
