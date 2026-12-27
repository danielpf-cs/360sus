"""Explicit, transactional approval of a private Gold candidate.

This module is the only writer of approved serving releases. It runs under the
NOLOGIN role `sus360_release_approver` inside one PostgreSQL transaction guarded
by a transaction-scoped advisory lock. No candidate is ever promoted without an
explicit human approval evidence string and a declared catalog metadata document.
"""
from __future__ import annotations

from datetime import date, datetime
from decimal import Decimal
import json
import os
from pathlib import Path
import re
from typing import Any, Callable
from uuid import UUID, uuid5, NAMESPACE_URL

import psycopg
from psycopg.types.json import Jsonb

from .bronze import digest, json_bytes
from .schemas import Evidence
from .serving_errors import ServingError

LOCK_KEY = "sus360-release-approval"
APPROVER_ROLE = "sus360_release_approver"
LEVELS = {"municipality", "state", "country", "federal_district", "district"}
ROLES = {"resident", "service_location", "declaring_entity", "neutral"}
INPUT_ROLES = {"geography", "population", "beds"}
TERMS_STATUS = {"approved", "pending", "restricted"}
COVERAGE_GATE = Decimal("0.95")
METHOD_CONTRACTS = {
    ("I01", "pilot-gold-v1"): {
        "unit": "persons", "formula": "population", "period_kind": "year",
        "temporal_basis": "annual_estimate", "territorial_role": "resident",
        "aggregation_rule": "sum",
    },
    ("I06", "pilot-gold-v1"): {
        "unit": "beds", "formula": "sus_beds", "period_kind": "year",
        "temporal_basis": "december_stock", "territorial_role": "service_location",
        "aggregation_rule": "sum",
    },
    ("I07", "pilot-gold-v1"): {
        "unit": "beds/1000", "formula": "1000 * sus_beds / population",
        "period_kind": "year", "temporal_basis": "december_stock",
        "territorial_role": "service_location", "aggregation_rule": "ratio_of_sums",
    },
}
GOLD_METHOD_PROJECT_HASHES = {
    "dbt_project.yml": "eb06470bd4e2ea79713de91be0855aa93fb26f7a22f8fb2041951ac961aaf25f",
    "models/marts/observations.sql": "eb04f7f4b50a7fd2f79addf302055e8289abc92e1fb7d262b33e78a7c7384872",
    "macros/rate.sql": "55a0a4ac122fb523e5ec11507fdc12f68a30192a2bf8d98fca9cfc2f00462ada",
    "macros/silver_table.sql": "bb8128f87bc0f252b63077c630bfe3605c695433c574c49a9942653e1dcd56e6",
    "models/intermediate/int_pilot_inputs.sql": "ec15108eb3ae611d1fcf2af311ff2fd2da6523ef500b0fc7a1297ddf17760dec",
    "models/marts/coverage.sql": "5be84f53f3373fa366931b55c7611d620e352f5024690ceaf96322766c8a63e2",
    "models/marts/observation_lineage.sql": "93d2f5df6f54760f84931aa57b58d8888638d948cb0689a1ae64458f97beb4fc",
    "models/marts/schema.yml": "794a0f9d4b023af38953f1a862c96bfaa7fc26ea6e6e4cfa2f302af8ed03f6a5",
    "models/staging/stg_beds.sql": "ad71dcc343e18ef58d1def87818d674b2bc1c9015c681ae1de867da170fc94d2",
    "models/staging/stg_population.sql": "969cdeddc464e0203ea8cb79681ac3a3034c61d9e1fb7453eff79f6d2020e936",
    "models/staging/stg_territory.sql": "b7c797c528622b676bf67ef44d92a86a33e200e9b8a32123455a70f011f51dbe",
    "profiles.yml": "77fc15464263c0375bd337ee1cef8fa69961ac1f29be0e3f11e1a041ae284ae0",
    "tests/coverage_contract.sql": "615bcdac363e3144a782453abb4930d7ab9d4c8b3f581cdaf6e95e2940c3cc18",
    "tests/lineage_contract.sql": "4cf5ce6a8c06890b070192eac05ea3cdaa8c344fba672eacd3b7384ddb8d4687",
    "tests/observation_contract.sql": "a8c1e1f944188293ec3ceb0338373c4b0a2d67862822778195682f716623512a",
    "tests/observation_grain.sql": "e1b30a85b477a62f66ebeb9e6cb6cb3089ebca5d29e182d6438edc7dc390bf76",
    "tests/rate_rounding.sql": "48fc1f380e7cfb105dbd0d261e9ad75feebac282354f3a62f4aa569a66ef593d",
    "tests/source_reconciliation.sql": "d284bf2183f033b084bfb2507120085810837b2d9b548ff870b87d27e7d34264",
}
HOOK_NAMES = frozenset({"before_writes", "before_insert_observations",
                        "before_pointer", "before_commit", "before_idempotent_return"})
HEX64 = re.compile(r"^[0-9a-f]{64}$")
ID = re.compile(r"^[A-Z0-9_-]{1,32}$")
INDICATOR = re.compile(r"^I(?:0[1-9]|10)$")
CODE7 = re.compile(r"^[0-9]{7}$")
REASON = re.compile(r"^[A-Z0-9_]{1,64}$")


class ApprovalError(ServingError):
    """Domain rejection with a stable, sanitized reason code."""

    def __init__(self, code: str):
        if not REASON.fullmatch(code):
            raise ValueError("invalid approval error code")
        self.code = code
        super().__init__(code)


def fail(code: str):
    raise ApprovalError(code)


def _require(condition: bool, code: str):
    if not condition:
        fail(code)


def _text(value: Any, *, minimum: int = 1, maximum: int = 200, code: str) -> str:
    _require(isinstance(value, str), code)
    trimmed = value.strip()
    _require(minimum <= len(trimmed) <= maximum and "\x00" not in value, code)
    return trimmed


def _exact_keys(value: Any, keys: set[str], code: str) -> dict:
    _require(isinstance(value, dict) and set(value) == keys, code)
    return value


def _parse_date(value: Any, code: str) -> date:
    _require(isinstance(value, str), code)
    try:
        return date.fromisoformat(value)
    except ValueError:
        fail(code)


def _parse_datetime(value: Any, code: str) -> datetime:
    _require(isinstance(value, str), code)
    try:
        parsed = datetime.fromisoformat(value.replace("Z", "+00:00"))
    except ValueError:
        fail(code)
    _require(parsed.tzinfo is not None, code)
    return parsed


def _string_list(value: Any, code: str, *, maximum: int = 50, item_length: int = 500) -> list[str]:
    _require(isinstance(value, list) and len(value) <= maximum, code)
    for item in value:
        _text(item, maximum=item_length, code=code)
    return value


def parse_catalog(value: Any) -> dict:
    """Parse and structurally validate the externally declared catalog document."""
    if isinstance(value, (str, bytes, os.PathLike)):
        try:
            raw = Path(value).read_bytes() if isinstance(value, os.PathLike) else (
                value if isinstance(value, bytes) else value.encode("utf-8"))
            value = json.loads(raw.decode("utf-8"))
        except (OSError, UnicodeError, json.JSONDecodeError):
            fail("CATALOG_INVALID_JSON")
    catalog = _exact_keys(value, {"geo_version", "schema_version", "territories",
                                  "indicator_definitions", "sources", "source_snapshots"},
                          "CATALOG_SCHEMA_INVALID")
    _text(catalog["geo_version"], maximum=100, code="CATALOG_SCHEMA_INVALID")
    _text(catalog["schema_version"], maximum=100, code="CATALOG_SCHEMA_INVALID")
    for name in ("territories", "indicator_definitions", "sources", "source_snapshots"):
        _require(isinstance(catalog[name], list), "CATALOG_SCHEMA_INVALID")
    _require(len(catalog["territories"]) <= 500 and len(catalog["indicator_definitions"]) <= 50
             and len(catalog["sources"]) <= 50 and len(catalog["source_snapshots"]) <= 200,
             "CATALOG_SCOPE_TOO_LARGE")

    seen: set[str] = set()
    for row in catalog["territories"]:
        t = _exact_keys(row, {"territory_id", "name", "level", "parent_id", "ibge_code",
                              "valid_from", "valid_to"}, "CATALOG_TERRITORY_INVALID")
        tid = _text(t["territory_id"], maximum=32, code="CATALOG_TERRITORY_INVALID")
        _require(ID.fullmatch(tid) is not None and tid not in seen, "CATALOG_TERRITORY_INVALID")
        seen.add(tid)
        _text(t["name"], maximum=200, code="CATALOG_TERRITORY_INVALID")
        _require(t["level"] in LEVELS, "CATALOG_TERRITORY_INVALID")
        if t["parent_id"] is not None:
            _require(isinstance(t["parent_id"], str) and ID.fullmatch(t["parent_id"]) is not None
                     and t["parent_id"] != tid, "CATALOG_TERRITORY_INVALID")
        if t["ibge_code"] is not None:
            _require(isinstance(t["ibge_code"], str) and CODE7.fullmatch(t["ibge_code"]) is not None,
                     "CATALOG_TERRITORY_INVALID")
        _require(t["level"] != "municipality" or t["ibge_code"] is not None,
                 "CATALOG_TERRITORY_INVALID")
        start = _parse_date(t["valid_from"], "CATALOG_TERRITORY_INVALID")
        end = None if t["valid_to"] is None else _parse_date(t["valid_to"], "CATALOG_TERRITORY_INVALID")
        _require(end is None or end > start, "CATALOG_TERRITORY_INVALID")
    for i, t in enumerate(catalog["territories"]):
        if t["ibge_code"] is None:
            continue
        start = date.fromisoformat(t["valid_from"])
        end = None if t["valid_to"] is None else date.fromisoformat(t["valid_to"])
        for j, other in enumerate(catalog["territories"]):
            if j == i or other["ibge_code"] != t["ibge_code"]:
                continue
            other_start = date.fromisoformat(other["valid_from"])
            other_end = None if other["valid_to"] is None else date.fromisoformat(other["valid_to"])
            _require(end is not None and end <= other_start
                     or other_end is not None and other_end <= start,
                     "CATALOG_TERRITORY_OVERLAP")
    for t in catalog["territories"]:
        if t["parent_id"] is not None:
            _require(t["parent_id"] in seen, "CATALOG_TERRITORY_PARENT_MISSING")

    territories_by_id = {t["territory_id"]: t for t in catalog["territories"]}
    for t in catalog["territories"]:
        parent_id = t["parent_id"]
        if parent_id is None:
            continue
        parent = territories_by_id[parent_id]
        child_start = date.fromisoformat(t["valid_from"])
        parent_start = date.fromisoformat(parent["valid_from"])
        child_end = None if t["valid_to"] is None else date.fromisoformat(t["valid_to"])
        parent_end = None if parent["valid_to"] is None else date.fromisoformat(parent["valid_to"])
        _require(child_start >= parent_start and (parent_end is None or
                 child_end is not None and child_end <= parent_end),
                 "CATALOG_PARENT_VALIDITY_MISMATCH")

    parents = {t["territory_id"]: t["parent_id"] for t in catalog["territories"]}
    state: dict[str, int] = {}

    def visit(territory_id: str) -> None:
        mark = state.get(territory_id, 0)
        _require(mark != 1, "CATALOG_TERRITORY_CYCLE")
        if mark == 2:
            return
        state[territory_id] = 1
        parent_id = parents[territory_id]
        if parent_id is not None:
            visit(parent_id)
        state[territory_id] = 2

    for territory_id in parents:
        visit(territory_id)
    for t in catalog["territories"]:
        if t["level"] == "municipality" and t["parent_id"] is not None:
            _require(territories_by_id[t["parent_id"]]["level"] == "state",
                     "CATALOG_TERRITORY_PARENT_LEVEL_INVALID")

    seen_def: set[tuple[str, str]] = set()
    for row in catalog["indicator_definitions"]:
        d = _exact_keys(row, {"indicator_id", "method_version", "title", "description", "unit",
                              "formula", "period_kind", "temporal_basis", "territorial_role",
                              "aggregation_rule", "categories", "approval_status", "limitations"},
                        "CATALOG_INDICATOR_INVALID")
        _require(isinstance(d["indicator_id"], str)
                 and INDICATOR.fullmatch(d["indicator_id"]) is not None,
                 "CATALOG_INDICATOR_INVALID")
        _text(d["method_version"], maximum=100, code="CATALOG_INDICATOR_INVALID")
        key = (d["indicator_id"], d["method_version"])
        _require(key not in seen_def, "CATALOG_INDICATOR_DUPLICATE")
        seen_def.add(key)
        _text(d["title"], maximum=300, code="CATALOG_INDICATOR_INVALID")
        _text(d["description"], maximum=4000, code="CATALOG_INDICATOR_INVALID")
        _require(d["period_kind"] in {"year", "month", "bimester"}
                 and d["territorial_role"] in ROLES
                 and d["approval_status"] in {"approved", "not_approved"},
                 "CATALOG_INDICATOR_INVALID")
        _text(d["aggregation_rule"], maximum=1000, code="CATALOG_INDICATOR_INVALID")
        _require(isinstance(d["categories"], list) and len(d["categories"]) <= 100,
                 "CATALOG_INDICATOR_INVALID")
        for category in d["categories"]:
            c = _exact_keys(category, {"code", "label"}, "CATALOG_INDICATOR_INVALID")
            _text(c["code"], maximum=64, code="CATALOG_INDICATOR_INVALID")
            _text(c["label"], maximum=200, code="CATALOG_INDICATOR_INVALID")
        _string_list(d["limitations"], "CATALOG_INDICATOR_INVALID")
        if d["approval_status"] == "approved":
            for field in ("unit", "formula", "temporal_basis"):
                _text(d[field], maximum=500, code="CATALOG_INDICATOR_APPROVAL_METADATA_MISSING")
        else:
            for field in ("unit", "formula", "temporal_basis"):
                if d[field] is not None:
                    _text(d[field], maximum=500, code="CATALOG_INDICATOR_INVALID")

    source_ids: set[str] = set()
    for row in catalog["sources"]:
        s = _exact_keys(row, {"source_id", "agency", "dataset", "url", "attribution",
                              "terms_status", "license"}, "CATALOG_SOURCE_INVALID")
        sid = _text(s["source_id"], maximum=32, code="CATALOG_SOURCE_INVALID")
        _require(ID.fullmatch(sid) is not None and sid not in source_ids, "CATALOG_SOURCE_INVALID")
        source_ids.add(sid)
        _text(s["agency"], maximum=200, code="CATALOG_SOURCE_INVALID")
        _text(s["dataset"], maximum=300, code="CATALOG_SOURCE_INVALID")
        _require(isinstance(s["url"], str) and re.fullmatch(r"https?://[^\s]{1,1000}", s["url"]),
                 "CATALOG_SOURCE_INVALID")
        _text(s["attribution"], maximum=500, code="CATALOG_SOURCE_INVALID")
        _require(s["terms_status"] in TERMS_STATUS, "CATALOG_SOURCE_INVALID")
        if s["license"] is not None:
            _text(s["license"], maximum=200, code="CATALOG_SOURCE_INVALID")

    seen_snapshots: set[str] = set()
    seen_bindings: set[tuple[str, str, str]] = set()
    for row in catalog["source_snapshots"]:
        p = _exact_keys(row, {"snapshot_id", "source_id", "sha256", "acquired_at",
                              "source_partition", "input_role"}, "CATALOG_SNAPSHOT_INVALID")
        try:
            snap_id = str(UUID(str(p["snapshot_id"])))
        except (TypeError, ValueError, AttributeError):
            fail("CATALOG_SNAPSHOT_INVALID")
        _require(snap_id not in seen_snapshots, "CATALOG_SNAPSHOT_DUPLICATE")
        seen_snapshots.add(snap_id)
        _require(isinstance(p["source_id"], str) and p["source_id"] in source_ids,
                 "CATALOG_SNAPSHOT_SOURCE_MISSING")
        _require(isinstance(p["sha256"], str) and HEX64.fullmatch(p["sha256"]) is not None,
                 "CATALOG_SNAPSHOT_INVALID")
        _parse_datetime(p["acquired_at"], "CATALOG_SNAPSHOT_INVALID")
        partition = _text(p["source_partition"], maximum=200, code="CATALOG_SNAPSHOT_INVALID")
        _require(p["input_role"] in INPUT_ROLES, "CATALOG_SNAPSHOT_INVALID")
        binding = (p["input_role"], partition, p["sha256"])
        _require(binding not in seen_bindings, "CATALOG_SNAPSHOT_DUPLICATE")
        seen_bindings.add(binding)
        source = next(s for s in catalog["sources"] if s["source_id"] == p["source_id"])
        _require(source["terms_status"] == "approved", "SOURCE_TERMS_NOT_APPROVED")

    for d in catalog["indicator_definitions"]:
        if d["approval_status"] != "approved":
            continue
        contract = METHOD_CONTRACTS.get((d["indicator_id"], d["method_version"]))
        _require(contract is not None, "INDICATOR_METHOD_CONTRACT_UNSUPPORTED")
        _require(all(d[field] == expected for field, expected in contract.items()),
                 "INDICATOR_METHOD_CONTRACT_MISMATCH")
    return catalog


def _validate_candidate_binding(conn, catalog: dict, observations, lineage, coverage):
    """Check that declared catalog metadata explains 100% of the private candidate."""
    territories = {t["territory_id"]: t for t in catalog["territories"]}
    definitions = {(d["indicator_id"], d["method_version"]): d
                   for d in catalog["indicator_definitions"]}
    sources = {s["source_id"]: s for s in catalog["sources"]}
    snapshots = {(p["input_role"], p["source_partition"], p["sha256"]):
                 {**p, "source_ref": sources[p["source_id"]]}
                 for p in catalog["source_snapshots"]}

    obs_keys = set()
    for row in observations:
        (candidate_id, ibge7, year, indicator_id, territorial_role, category_code,
         method_version, value, numerator, denominator, reference_date, value_status,
         reason_code, silver_bundle_id, lineage_key) = row
        obs_keys.add((candidate_id, lineage_key))
        territory = territories.get(ibge7)
        valid_from = None if territory is None else date.fromisoformat(territory["valid_from"])
        valid_to = None if territory is None or territory["valid_to"] is None else date.fromisoformat(territory["valid_to"])
        _require(territory is not None and territory["ibge_code"] == ibge7
                 and territory["level"] == "municipality" and valid_from <= date(year, 1, 1)
                 and (valid_to is None or date(year + 1, 1, 1) <= valid_to),
                 "CATALOG_TERRITORY_COVERAGE_MISSING")
        definition = definitions.get((indicator_id, method_version))
        _require(definition is not None and definition["approval_status"] == "approved"
                 and definition["territorial_role"] == territorial_role
                 and definition["period_kind"] == "year", "CATALOG_INDICATOR_NOT_APPROVED")
        _require(value_status in {"provisional", "missing"}, "CANDIDATE_STATUS_INVALID")

    lineage_by_key: dict[str, dict[str, tuple]] = {}
    for candidate_id, lineage_key, input_role, source_partition, source_sha256 in lineage:
        _require((candidate_id, lineage_key) in obs_keys, "CANDIDATE_LINEAGE_ORPHAN")
        _require(input_role in INPUT_ROLES, "CANDIDATE_LINEAGE_INVALID")
        snapshot = snapshots.get((input_role, source_partition, source_sha256))
        _require(snapshot is not None, "CATALOG_SNAPSHOT_TRACEABILITY_MISSING")
        _require(snapshot["source_id"] in sources, "CATALOG_SNAPSHOT_SOURCE_MISSING")
        roles = lineage_by_key.setdefault(lineage_key, {})
        _require(input_role not in roles, "CANDIDATE_LINEAGE_DUPLICATE")
        roles[input_role] = snapshot
    for row in observations:
        lineage_key = row[-1]
        indicator_id = row[3]
        expected = {"geography"}
        if indicator_id in ("I01", "I07"):
            expected.add("population")
        if indicator_id in ("I06", "I07"):
            expected.add("beds")
        _require(set(lineage_by_key.get(lineage_key, {})) == expected,
                 "CANDIDATE_LINEAGE_INCOMPLETE")

    coverage_by_indicator = {row[0]: row for row in coverage}
    required = {(row[3], row[6]) for row in observations}
    _require(len(required) == len({ind for ind, _ in required})
             and {ind for ind, _ in required} == set(coverage_by_indicator)
             and len(coverage) == len(coverage_by_indicator),
             "CANDIDATE_COVERAGE_GRAIN")
    for indicator_id, (cov_ind, year, scope, expected, eligible,
                       provisional, missing, approved) in coverage_by_indicator.items():
        subset = [o for o in observations if o[3] == indicator_id]
        count_provisional = sum(1 for o in subset if o[11] == "provisional")
        count_missing = sum(1 for o in subset if o[11] == "missing")
        _require(year == 2024 and isinstance(scope, str) and scope.strip()
                 and expected >= eligible == len(subset)
                 and provisional == count_provisional and missing == count_missing
                 and approved == 0 and count_provisional + count_missing == eligible,
                 "CANDIDATE_COVERAGE_MISMATCH")
        _require(Decimal(count_provisional) / Decimal(eligible) >= COVERAGE_GATE,
                 "COVERAGE_BELOW_GATE")
    return lineage_by_key, definitions


def _validate_gold_project_identity(identity: dict) -> None:
    """Pin every file hashed by gold.project_hashes for the approved Gold v1."""
    hashes = identity.get("project_hashes")
    _require(isinstance(hashes, dict), "CANDIDATE_GOLD_PROJECT_UNVERIFIED")
    _require(set(hashes) == set(GOLD_METHOD_PROJECT_HASHES),
             "CANDIDATE_GOLD_PROJECT_UNVERIFIED")
    _require(all(isinstance(value, str) and HEX64.fullmatch(value) is not None
                 for value in hashes.values()), "CANDIDATE_GOLD_PROJECT_UNVERIFIED")
    _require(hashes == GOLD_METHOD_PROJECT_HASHES, "GOLD_METHOD_VERSION_HASH_MISMATCH")


def _evidence_by_lineage(lineage_by_key, definitions, candidate_id, transform_version):
    result: dict[str, list[dict]] = {}
    for lineage_key, roles in lineage_by_key.items():
        items = []
        for input_role, snapshot in sorted(roles.items()):
            source = snapshot["source_ref"]
            descriptor = {"candidate_id": candidate_id, "lineage_key": lineage_key,
                          "input_role": input_role, "source_partition": snapshot["source_partition"],
                          "source_sha256": snapshot["sha256"], "transform_version": transform_version}
            items.append({
                "snapshot_id": snapshot["snapshot_id"], "agency": source["agency"],
                "dataset": source["dataset"], "url": source["url"],
                "sha256": snapshot["sha256"], "acquired_at": snapshot["acquired_at"],
                "input_role": input_role, "source_partition": snapshot["source_partition"],
                "transform_version": transform_version,
                "query_sha256": digest(json_bytes(descriptor)),
            })
        validated = [Evidence.model_validate(item).model_dump(mode="json") for item in items]
        result[lineage_key] = validated
    return result


def _audit_rejection(dsn: str, *, candidate_id: str, approver: str, db_role: str,
                     evidence_hash: str | None, catalog_hash: str | None, reason_code: str):
    """Best-effort audit of a rejected approval in its own short transaction."""
    try:
        with psycopg.connect(dsn, connect_timeout=3) as conn:
            conn.execute("SET LOCAL ROLE " + APPROVER_ROLE)
            conn.execute("""INSERT INTO internal_metadata.approval_events(
                candidate_id,event_type,approver,db_role,approval_evidence_sha256,
                catalog_metadata_sha256,reason_code)
                VALUES (%s,'rejected',%s,%s,%s,%s,%s)""",
                (candidate_id if HEX64.fullmatch(candidate_id or "") else None,
                 approver[:128], db_role[:128], evidence_hash, catalog_hash,
                 reason_code if REASON.fullmatch(reason_code) else "APPROVAL_FAILED"))
    except (psycopg.Error, ValueError, OSError):
        # Never mask the original rejection or expose database/audit errors.
        pass


def approve(dsn: str, *, candidate_id: str, approval_evidence: str,
            catalog_metadata: Any, approver: str | None = None,
            hooks: dict[str, Callable[[], None]] | None = None) -> dict:
    """Validate and promote one eligible candidate into an immutable approved release."""
    if not isinstance(dsn, str) or not dsn:
        fail("APPROVAL_DATABASE_NOT_CONFIGURED")
    evidence_hash = None
    catalog_hash = None
    db_role = ""
    try:
        hooks = hooks or {}
        _require(not set(hooks) - HOOK_NAMES, "INTERNAL_HOOK_INVALID")
        _require(isinstance(candidate_id, str) and HEX64.fullmatch(candidate_id) is not None,
                 "CANDIDATE_ID_INVALID")
        evidence = _text(approval_evidence, minimum=10, maximum=4000, code="APPROVAL_EVIDENCE_MISSING")
        evidence_hash = digest(evidence.encode("utf-8"))
        catalog = parse_catalog(catalog_metadata)
        catalog_hash = digest(json_bytes(catalog))
        if approver is not None:
            approver = _text(approver, maximum=128, code="APPROVER_INVALID")

        with psycopg.connect(dsn, connect_timeout=3) as conn:
            conn.execute("SET LOCAL ROLE " + APPROVER_ROLE)
            conn.execute("SELECT pg_advisory_xact_lock(hashtext(%s))", (LOCK_KEY,))
            db_role = conn.execute("SELECT current_user").fetchone()[0]
            _require(db_role == APPROVER_ROLE, "APPROVER_ROLE_INVALID")
            session_user = conn.execute("SELECT session_user").fetchone()[0]
            approver = approver or session_user[:128]

            candidate = conn.execute("""SELECT candidate_id,manifest_sha256,manifest
                FROM internal_metadata.candidates WHERE candidate_id=%s""", (candidate_id,)).fetchone()
            if candidate is None:
                fail("CANDIDATE_NOT_FOUND")
            _, manifest_sha, manifest = candidate
            _require(isinstance(manifest, dict) and isinstance(manifest.get("identity"), dict),
                     "CANDIDATE_MANIFEST_INVALID")
            _require(manifest.get("publication_status") == "not_approved",
                     "CANDIDATE_NOT_ELIGIBLE")
            _require(isinstance(manifest_sha, str) and HEX64.fullmatch(manifest_sha) is not None
                     and digest(json_bytes(manifest)) == manifest_sha,
                     "CANDIDATE_MANIFEST_CORRUPT")
            identity = manifest["identity"]
            _require(digest(json_bytes(identity)) == candidate_id,
                     "CANDIDATE_IDENTITY_MISMATCH")
            _require(isinstance(identity.get("transform_version"), str)
                     and identity["transform_version"].strip(), "CANDIDATE_MANIFEST_INVALID")
            _require(identity["transform_version"] == "gold-pilot-v1",
                     "INDICATOR_METHOD_CONTRACT_UNSUPPORTED")
            _validate_gold_project_identity(identity)

            existing = conn.execute("""SELECT release_id,approval_evidence_sha256,
                catalog_metadata_sha256 FROM internal_metadata.approvals WHERE candidate_id=%s""",
                (candidate_id,)).fetchone()
            if existing is not None:
                if (existing[1], existing[2]) == (evidence_hash, catalog_hash):
                    if "before_idempotent_return" in hooks:
                        hooks["before_idempotent_return"]()
                    return {"candidate_id": candidate_id, "release_id": str(existing[0]),
                            "outcome": "already_approved",
                            "approval_evidence_sha256": evidence_hash,
                            "catalog_metadata_sha256": catalog_hash}
                fail("APPROVAL_CONFLICT")

            for name, table in (("observations", "candidate_observations"),
                                ("observation_lineage", "candidate_lineage"),
                                ("coverage", "candidate_coverage")):
                declared = manifest.get("tables", {}).get(name, {}).get("rows")
                actual = conn.execute(
                    f"SELECT count(*) FROM internal_metadata.{table} WHERE candidate_id=%s",
                    (candidate_id,)).fetchone()[0]
                _require(type(declared) is int and declared == actual and actual > 0,
                         "CANDIDATE_MANIFEST_COUNT_MISMATCH")

            observations = conn.execute("""SELECT candidate_id,ibge7,year,indicator_id,
                territorial_role,category_code,method_version,value,numerator,denominator,
                reference_date,value_status,reason_code,silver_bundle_id,lineage_key
                FROM internal_metadata.candidate_observations WHERE candidate_id=%s
                ORDER BY lineage_key""", (candidate_id,)).fetchall()
            lineage = conn.execute("""SELECT candidate_id,lineage_key,input_role,
                source_partition,source_sha256 FROM internal_metadata.candidate_lineage
                WHERE candidate_id=%s ORDER BY lineage_key,input_role""", (candidate_id,)).fetchall()
            coverage = conn.execute("""SELECT indicator_id,year,scope,expected_count,
                eligible_count,provisional_count,missing_count,approved_count
                FROM internal_metadata.candidate_coverage WHERE candidate_id=%s
                ORDER BY indicator_id""", (candidate_id,)).fetchall()

            lineage_by_key, definitions = _validate_candidate_binding(
                conn, catalog, observations, lineage, coverage)
            evidence_by_lineage = _evidence_by_lineage(
                lineage_by_key, definitions, candidate_id, identity["transform_version"])

            if "before_writes" in hooks:
                hooks["before_writes"]()
            release_id = uuid5(NAMESPACE_URL,
                               f"urn:360sus:release:{candidate_id}:{catalog_hash}:{evidence_hash}")
            period_start = date(min(row[2] for row in observations), 1, 1)
            period_end = date(max(row[2] for row in observations) + 1, 1, 1)
            conn.execute("""INSERT INTO serving.releases(release_id,candidate_id,approved_at,
                approval_evidence,approval_evidence_sha256,catalog_metadata_sha256,approver,
                geo_version,schema_version,manifest_sha256,period_start,period_end_exclusive)
                VALUES (%s,%s,now(),%s,%s,%s,%s,%s,%s,%s,%s,%s)""",
                (release_id, candidate_id, evidence, evidence_hash, catalog_hash, approver,
                 catalog["geo_version"], catalog["schema_version"], manifest_sha,
                 period_start, period_end))

            for t in catalog["territories"]:
                conn.execute("""INSERT INTO serving.release_territories(release_id,territory_id,
                    name,level,parent_id,ibge_code,geo_version,valid_from,valid_to)
                    VALUES (%s,%s,%s,%s,%s,%s,%s,%s,%s)""",
                    (release_id, t["territory_id"], t["name"], t["level"], t["parent_id"],
                     t["ibge_code"], catalog["geo_version"], t["valid_from"], t["valid_to"]))
            for d in catalog["indicator_definitions"]:
                conn.execute("""INSERT INTO serving.release_indicators(release_id,indicator_id,
                    method_version,title,description,unit,formula,period_kind,temporal_basis,
                    territorial_role,aggregation_rule,categories,approval_status,limitations)
                    VALUES (%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s)""",
                    (release_id, d["indicator_id"], d["method_version"], d["title"],
                     d["description"], d["unit"], d["formula"], d["period_kind"],
                     d["temporal_basis"], d["territorial_role"], d["aggregation_rule"],
                     Jsonb(d["categories"]), d["approval_status"], Jsonb(d["limitations"])))
            for s in catalog["sources"]:
                conn.execute("""INSERT INTO serving.release_sources(release_id,source_id,agency,
                    dataset,url,attribution,terms_status,license) VALUES (%s,%s,%s,%s,%s,%s,%s,%s)""",
                    (release_id, s["source_id"], s["agency"], s["dataset"], s["url"],
                     s["attribution"], s["terms_status"], s["license"]))
            for p in catalog["source_snapshots"]:
                conn.execute("""INSERT INTO serving.release_source_snapshots(release_id,snapshot_id,
                    source_id,sha256,acquired_at,source_partition,input_role)
                    VALUES (%s,%s,%s,%s,%s,%s,%s)""",
                    (release_id, str(UUID(str(p["snapshot_id"]))), p["source_id"], p["sha256"],
                     p["acquired_at"], p["source_partition"], p["input_role"]))
            for row in coverage:
                indicator_id, year, scope, expected, eligible, provisional, missing, _ = row
                conn.execute("""INSERT INTO serving.release_coverage(release_id,indicator_id,year,
                    scope,policy,expected_count,eligible_count,valid_count,missing_count,suppressed_count)
                    VALUES (%s,%s,%s,%s,%s,%s,%s,%s,%s,0)""",
                    (release_id, indicator_id, year, scope,
                     "pilot coverage: >=95% of eligible observations with full lineage",
                     expected, eligible, provisional, missing))

            if "before_insert_observations" in hooks:
                hooks["before_insert_observations"]()
            inserted = conn.execute("""INSERT INTO serving.approved_observations(
                release_id,ibge7,year,indicator_id,territorial_role,category_code,method_version,
                value,numerator,denominator,value_status,reason_code,reference_date,unit,
                temporal_basis,evidence,observation_id)
                SELECT %s,o.ibge7,o.year,o.indicator_id,o.territorial_role,o.category_code,
                    o.method_version,o.value,o.numerator,o.denominator,
                    CASE WHEN o.value_status='provisional' THEN 'observed' ELSE 'missing' END,
                    CASE WHEN o.value_status='provisional' THEN NULL ELSE o.reason_code END,
                    o.reference_date,i.unit,i.temporal_basis,
                    jsonb_extract_path(%s::jsonb,o.lineage_key),
                    internal_metadata.observation_uuid(%s,o.ibge7,o.year,o.indicator_id,
                        o.territorial_role,o.category_code,o.method_version)
                FROM internal_metadata.candidate_observations o
                JOIN serving.release_indicators i ON i.release_id=%s
                    AND i.indicator_id=o.indicator_id
                    AND i.method_version=o.method_version
                    AND i.approval_status='approved'
                WHERE o.candidate_id=%s""",
                (release_id, Jsonb(evidence_by_lineage), release_id, release_id, candidate_id))
            _require(inserted.rowcount == len(observations), "APPROVED_OBSERVATION_COUNT_MISMATCH")
            invalid = conn.execute("""SELECT count(*) FROM serving.approved_observations
                WHERE release_id=%s AND (observation_id IS NULL OR unit IS NULL
                    OR temporal_basis IS NULL OR jsonb_array_length(evidence)=0)""",
                (release_id,)).fetchone()[0]
            _require(invalid == 0, "APPROVED_OBSERVATION_METADATA_INVALID")

            conn.execute("""INSERT INTO internal_metadata.approvals(candidate_id,release_id,
                approver,db_role,approval_evidence,approval_evidence_sha256,
                catalog_metadata_sha256,observation_count) VALUES (%s,%s,%s,%s,%s,%s,%s,%s)""",
                (candidate_id, release_id, approver, db_role, evidence, evidence_hash,
                 catalog_hash, len(observations)))
            conn.execute("""INSERT INTO internal_metadata.approval_events(candidate_id,release_id,
                event_type,approver,db_role,approval_evidence_sha256,catalog_metadata_sha256,
                observation_count) VALUES (%s,%s,'approved',%s,%s,%s,%s,%s)""",
                (candidate_id, release_id, approver, db_role, evidence_hash,
                 catalog_hash, len(observations)))

            if "before_pointer" in hooks:
                hooks["before_pointer"]()
            conn.execute("""INSERT INTO serving.current_release(singleton,release_id)
                VALUES (true,%s) ON CONFLICT (singleton) DO UPDATE
                SET release_id=EXCLUDED.release_id""", (release_id,))
            if "before_commit" in hooks:
                hooks["before_commit"]()
        return {"candidate_id": candidate_id, "release_id": str(release_id),
                "outcome": "approved", "approval_evidence_sha256": evidence_hash,
                "catalog_metadata_sha256": catalog_hash, "observations": len(observations)}
    except ApprovalError as exc:
        _audit_rejection(dsn, candidate_id=candidate_id, approver=approver or "unknown",
                         db_role=db_role or "unknown", evidence_hash=evidence_hash,
                         catalog_hash=catalog_hash, reason_code=exc.code)
        raise
    except (psycopg.Error, RuntimeError, ValueError, TypeError, KeyError, OSError) as exc:
        # Any failure inside the transaction must roll back completely and be
        # reported as a single sanitized code; never expose SQL or DSN details.
        _audit_rejection(dsn, candidate_id=candidate_id, approver=approver or "unknown",
                         db_role=db_role or "unknown", evidence_hash=evidence_hash,
                         catalog_hash=catalog_hash, reason_code="APPROVAL_TRANSACTION_FAILED")
        raise ApprovalError("APPROVAL_TRANSACTION_FAILED") from None
