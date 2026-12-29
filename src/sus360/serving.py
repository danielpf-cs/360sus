"""Load explicitly selected Gold candidates into private PostgreSQL staging.

No approval endpoint, release promotion, or public data access is implemented.
"""
from __future__ import annotations

import argparse
from importlib.resources import files
import json
import os
from pathlib import Path

import duckdb
import psycopg
from psycopg.types.json import Jsonb

from .bronze import digest, json_bytes
from .gold import GoldError, hash_id, prior_bundle
from .silver import SilverError, read_json
from .serving_errors import ServingError

# Fixed table and column identifiers, never sourced from a manifest or CLI.
SPECS = {
    "observations": ("candidate_observations",
        "ibge7 year indicator_id territorial_role category_code method_version value numerator denominator reference_date value_status reason_code silver_bundle_id lineage_key".split(),
        "ibge7,indicator_id", 6),
    "observation_lineage": ("candidate_lineage",
        "lineage_key input_role source_partition source_sha256".split(), "lineage_key,input_role", 14),
    "coverage": ("candidate_coverage",
        "indicator_id year scope expected_count eligible_count provisional_count missing_count approved_count".split(),
        "indicator_id", 3),
}
PILOT = {"5208707", "3170206"}
INDICATORS = {"I01", "I06", "I07"}


def require(condition, code):
    if not condition:
        raise ServingError(code)


def sanitized_database_error(exc: psycopg.Error) -> str:
    """Return useful database failure classes without echoing DSNs or messages."""
    parts = [type(exc).__name__]
    sqlstate = getattr(exc, "sqlstate", None)
    if isinstance(sqlstate, str) and len(sqlstate) == 5 and all(char in "0123456789ABCDEFGHIJKLMNOPQRSTUVWXYZ" for char in sqlstate):
        category = "connection" if sqlstate.startswith("08") else (
            "authentication" if sqlstate.startswith("28") else "database")
        parts.extend((f"category={category}", f"sqlstate={sqlstate}"))
    cause = exc.__cause__
    if cause is not None:
        parts.append(f"cause={type(cause).__name__}")
    return " ".join(parts)


def migration_plan(*, postgis: bool = False) -> list[str]:
    return (["001_serving.sql"] + (["002_postgis.sql"] if postgis else [])
            + ["002a_api_observation_reference_date.sql", "003_api_public_views.sql",
               "004_approval_and_catalog.sql"] + (["005_geospatial.sql"] if postgis else []))


def migrate(dsn: str, *, postgis: bool = False) -> list[str]:
    scripts = migration_plan(postgis=postgis)
    applied = []
    with psycopg.connect(dsn) as conn:
        conn.execute("SELECT pg_advisory_xact_lock(hashtext('sus360-schema-migrations'))")
        conn.execute("CREATE SCHEMA IF NOT EXISTS internal_metadata")
        conn.execute("""CREATE TABLE IF NOT EXISTS internal_metadata.schema_migrations (
            name text PRIMARY KEY, sha256 text NOT NULL, applied_at timestamptz NOT NULL DEFAULT now())""")
        for name in scripts:
            content = files("sus360").joinpath("sql", name).read_bytes()
            sha = digest(content)
            old = conn.execute("SELECT sha256 FROM internal_metadata.schema_migrations WHERE name=%s", (name,)).fetchone()
            if old is not None:
                require(old[0] == sha, "MIGRATION_CHECKSUM_CONFLICT")
                continue
            conn.execute(content.decode("utf-8"), prepare=False)
            conn.execute("INSERT INTO internal_metadata.schema_migrations(name,sha256) VALUES (%s,%s)", (name, sha))
            applied.append(name)
    return applied


def read_candidate(folder: Path):
    folder = folder.resolve()
    require(hash_id(folder.name), "INVALID_GOLD_BUNDLE_ID")
    raw = (folder / "manifest.json").read_bytes()
    manifest = read_json(folder / "manifest.json")
    require(isinstance(manifest, dict) and isinstance(manifest.get("identity"), dict), "INVALID_GOLD_MANIFEST")
    identity = manifest["identity"]
    require(digest(json_bytes(identity)) == folder.name and identity.get("transform_version") == "gold-pilot-v1",
            "GOLD_IDENTITY_MISMATCH")
    prior_bundle(folder, identity)
    require(hash_id(identity.get("silver_bundle_id")), "INVALID_SILVER_BUNDLE_ID")
    data = {}
    with duckdb.connect(":memory:") as con:
        for name, (_, columns, order, expected) in SPECS.items():
            rel = con.read_parquet(str(folder / f"{name}.parquet"))
            require(rel.columns == columns, "GOLD_SCHEMA_MISMATCH")
            rows = rel.order(order).fetchall()
            require(len(rows) == expected == manifest["tables"][name].get("rows"), "GOLD_ROW_COUNT")
            data[name] = rows
    # Check the bytes again after reading, before entering a write transaction.
    prior_bundle(folder, identity)
    require((folder / "manifest.json").read_bytes() == raw, "GOLD_CHANGED")
    check_semantics(data, identity)
    return manifest, digest(raw), data


def check_semantics(data, identity):
    obs = {r[-1]: r for r in data["observations"]}
    require(len(obs) == 6 and {(r[0], r[2]) for r in obs.values()} == {(c, i) for c in PILOT for i in INDICATORS},
            "GOLD_OBSERVATION_GRAIN")
    for key, row in obs.items():
        require(row[1] == 2024 and row[-2] == identity["silver_bundle_id"] and hash_id(key), "GOLD_OBSERVATION_IDENTITY")
    lineage = {}
    for key, role, partition, sha in data["observation_lineage"]:
        require(key in obs and hash_id(sha), "GOLD_LINEAGE_ORPHAN")
        roles = lineage.setdefault(key, set())
        require(role not in roles, "GOLD_LINEAGE_DUPLICATE")
        roles.add(role)
        expected = {"geography": "municipalities-uf-" + obs[key][0][:2],
                    "population": "population-2024-pilot", "beds": "beds-2024"}
        require(expected.get(role) == partition, "GOLD_LINEAGE_PARTITION")
    for key, row in obs.items():
        roles = {"geography"}
        if row[2] in ("I01", "I07"): roles.add("population")
        if row[2] in ("I06", "I07"): roles.add("beds")
        require(lineage.get(key) == roles, "GOLD_LINEAGE_INCOMPLETE")
    require({r[0] for r in data["coverage"]} == INDICATORS, "GOLD_COVERAGE_GRAIN")
    for ind, year, scope, expected, eligible, provisional, missing, approved in data["coverage"]:
        counts = [r[10] for r in obs.values() if r[2] == ind]
        require((provisional, missing, approved) == (counts.count("provisional"), counts.count("missing"), 0),
                "GOLD_COVERAGE_MISMATCH")


def load(dsn: str, folder: Path) -> dict:
    manifest, manifest_hash, data = read_candidate(folder)
    candidate_id = manifest["bundle_id"]
    # All writes use a non-login role with INSERT/SELECT on PRIVATE tables only.
    # A dedicated login with this membership can also be used.
    with psycopg.connect(dsn) as conn:
        conn.execute("SET LOCAL ROLE sus360_loader_writer")
        new = conn.execute("""INSERT INTO internal_metadata.candidates(candidate_id,manifest_sha256,manifest)
            VALUES (%s,%s,%s) ON CONFLICT (candidate_id) DO NOTHING RETURNING candidate_id""",
            (candidate_id, manifest_hash, Jsonb(manifest))).fetchone()
        if new:
            with conn.cursor() as cursor:
                for name, (table, columns, _, _) in SPECS.items():
                    placeholders = ",".join(["%s"] * (1+len(columns)))
                    cursor.executemany(
                        f"INSERT INTO internal_metadata.{table}(candidate_id,{','.join(columns)}) VALUES ({placeholders})",
                        [(candidate_id, *row) for row in data[name]])
        saved = conn.execute("SELECT manifest_sha256,manifest FROM internal_metadata.candidates WHERE candidate_id=%s",
                             (candidate_id,)).fetchone()
        require(saved == (manifest_hash, manifest), "CANDIDATE_MANIFEST_CONFLICT")
        for name, (table, columns, order, _) in SPECS.items():
            saved_rows = conn.execute(
                f"SELECT {','.join(columns)} FROM internal_metadata.{table} WHERE candidate_id=%s",
                (candidate_id,)).fetchall()
            # Compare typed rows, independent of database locale/collation.
            require(len(saved_rows) == len(data[name]) and set(saved_rows) == set(data[name]),
                    "CANDIDATE_ROW_CONFLICT")
    return {"candidate_id": candidate_id, "outcome": "new_candidate" if new else "known_candidate",
            "publication_status": "not_approved", "rows": {name: len(rows) for name, rows in data.items()}}


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    sub = parser.add_subparsers(dest="command", required=True)
    migration = sub.add_parser("migrate", help="Apply versioned SQL migrations as database owner")
    migration.add_argument("--postgis", action="store_true")
    loader = sub.add_parser("load", help="Load a private candidate, never approve it")
    loader.add_argument("--gold-bundle", type=Path, required=True)
    approver_cmd = sub.add_parser("approve", help="Explicitly approve an eligible candidate as a release")
    approver_cmd.add_argument("--candidate-id", required=True)
    approver_cmd.add_argument("--approval-evidence", required=True)
    approver_cmd.add_argument("--catalog-metadata", type=Path, required=True)
    approver_cmd.add_argument("--approver", default=None)
    args = parser.parse_args()
    dsn = os.environ.get("SUS360_DATABASE_URL")
    if not dsn:
        parser.exit(1, "Set SUS360_DATABASE_URL (do not commit credentials).\n")
    try:
        if args.command == "migrate":
            result = {"applied": migrate(dsn, postgis=args.postgis)}
        elif args.command == "load":
            result = load(dsn, args.gold_bundle)
        else:
            from .approval import ApprovalError, approve
            result = approve(dsn, candidate_id=args.candidate_id,
                             approval_evidence=args.approval_evidence,
                             catalog_metadata=args.catalog_metadata, approver=args.approver)
        print(json.dumps(result, indent=2))
    except (ServingError, GoldError, SilverError,
            OSError, psycopg.Error, duckdb.Error) as exc:
        # ApprovalError is a ServingError subclass. Do not reference the class
        # imported only by the approve branch from migrate/load error handling.
        safe = (getattr(exc, "code", str(exc)) if isinstance(exc, ServingError) else
                str(exc) if isinstance(exc, (GoldError, SilverError)) else
                sanitized_database_error(exc) if isinstance(exc, psycopg.Error) else
                type(exc).__name__)
        parser.exit(1, f"Serving failed: {safe}\n")


if __name__ == "__main__":
    main()
