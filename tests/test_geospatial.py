from datetime import datetime, timezone
from importlib.util import find_spec
import json
from pathlib import Path
import sqlite3
import hashlib
import importlib.util
import os
import sys
import subprocess
import time
import tempfile
import unittest
import zipfile

from sus360.bronze import digest
from sus360.geospatial import (EXPECTED_COUNTS, PROCESSING_VERSION, SIMPLIFICATION_METRES,
                               SOURCE_VERSION, STATE_CODES, GEO_VERSION_PREFIX,
                               GeospatialError, _assert_db_rows_match,
                               _assert_saved_candidate_matches, _candidate_territory_records,
                               canonical_json, geometry_quality_status, normalize_ibge_code,
                               persist_bronze_archive, validate_hierarchy,
                               validate_source_zip, verify_candidate, sha256_file,
                               _write_feature_collection, _iter_feature_collection,
                               _iter_quarantine_collection,
                               quarantine_source_code,
                               _checkpoint_group_valid, _safe_workdir,
                               _artifact_checkpoint_valid)


def source_zip(kind: str, *, safe: bool = True) -> bytes:
    from io import BytesIO
    from sus360.geospatial import SOURCES
    payload = BytesIO()
    stem = SOURCES[kind]["shapefile"].removesuffix(".shp")
    with zipfile.ZipFile(payload, "w") as archive:
        for suffix in (".shp", ".shx", ".dbf", ".prj"):
            archive.writestr(stem + suffix, b"synthetic-fixture" if safe else b"")
    return payload.getvalue()


SYNTHETIC_GEOMETRY = {"type": "MultiPolygon", "coordinates": [[[[0.0, 0.0], [1.0, 0.0],
                                                                      [0.0, 1.0], [0.0, 0.0]]]]}


def verified_candidate_fixture(root: Path) -> tuple[Path, dict]:
    source_hashes = {kind: digest(kind.encode()) for kind in ("country", "state", "municipality")}
    originals = {kind: [] for kind in source_hashes}

    def add(kind, territory_id, name, parent_id):
        feature_sha = digest(f"{kind}:{territory_id}".encode())
        originals[kind].append({"type": "Feature", "id": territory_id,
            "properties": {"territory_id": territory_id, "name": name, "level": kind,
                           "parent_id": parent_id, "source_sha256": source_hashes[kind],
                           "source_feature_sha256": feature_sha},
            "geometry": SYNTHETIC_GEOMETRY})
        return feature_sha

    add("country", "BR", "Brasil", None)
    state_ids = sorted(STATE_CODES)
    for state in state_ids:
        add("state", state, f"UF {state}", "BR")
    municipality_codes = []
    for index, state in enumerate(state_ids):
        count = EXPECTED_COUNTS["municipality"] // len(state_ids) + (index < EXPECTED_COUNTS["municipality"] % len(state_ids))
        for number in range(count):
            municipality_codes.append(add("municipality", f"{state}{number:05d}",
                                          f"Município {state}-{number}", state))
    feature_hashes = {f"{kind}:{feature['id']}": feature["properties"]["source_feature_sha256"]
                      for kind, features in originals.items() for feature in features}

    temp = root / "candidate-payload"
    for kind, features in originals.items():
        path = temp / f"features/{kind}.geojson"
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(canonical_json({"type": "FeatureCollection", "features": features}) + b"\n")
    groups = {"state": {"BR": originals["state"]},
              "municipality": {state: [f for f in originals["municipality"]
                                       if f["properties"]["parent_id"] == state] for state in state_ids}}
    for kind, scopes in groups.items():
        for scope, rows in scopes.items():
            public = [{"type": "Feature", "id": row["id"],
                       "properties": {key: row["properties"][key]
                                      for key in ("territory_id", "level", "parent_id", "name")},
                       "geometry": row["geometry"]} for row in rows]
            for lod in SIMPLIFICATION_METRES:
                path = temp / f"artifacts/{kind}/{scope}/{lod}.geojson"
                path.parent.mkdir(parents=True, exist_ok=True)
                path.write_bytes(canonical_json({"type": "FeatureCollection", "features": public}) + b"\n")
    files = {str(path.relative_to(temp)): digest(path.read_bytes())
             for path in sorted(temp.rglob("*.geojson"))}
    counts = {kind: len(rows) for kind, rows in originals.items()}
    quarantine_counts = {kind: 0 for kind in originals}
    records = _candidate_territory_records(temp)
    identity = {"source_version": SOURCE_VERSION, "source_hashes": source_hashes,
                "feature_hashes": feature_hashes, "processing_version": PROCESSING_VERSION,
                "invalid_policy": "reject", "quarantined_count": 0,
                "quarantined_by_kind": quarantine_counts, "feature_counts": counts,
                "expected_feature_counts": EXPECTED_COUNTS, "output_files": files,
                "territory_records_sha256": digest(canonical_json(records))}
    candidate_id = digest(canonical_json(identity))
    geo_version = f"{GEO_VERSION_PREFIX}-{candidate_id[:16]}"
    target = root / candidate_id
    temp.rename(target)
    manifest = {"candidate_id": candidate_id, "geo_version": geo_version,
                "source_version": SOURCE_VERSION, "identity": identity,
                "source_page": "https://example.invalid/source", "license_reference": "https://example.invalid/license",
                "attribution": "synthetic fixture", "source_manifests": {},
                "feature_counts": counts, "expected_feature_counts": EXPECTED_COUNTS,
                "quarantined_by_kind": quarantine_counts, "quarantined_count": 0,
                "invalid_policy": "reject", "source_crs": "EPSG:4674", "output_crs": "EPSG:4326",
                "processing_version": PROCESSING_VERSION, "files": files,
                "territory_records": records, "artifact_metrics": [], "created_at": "fixture"}
    (target / "manifest.json").write_bytes(canonical_json(manifest) + b"\n")
    return target, manifest


class GeographyBronzeTests(unittest.TestCase):
    def test_quarantine_audit_envelope_streams_and_rejects_ambiguous_records(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "invalid.geojson"
            record = {"feature": {"type": "Feature", "id": "5007802",
                                  "properties": {}, "geometry": SYNTHETIC_GEOMETRY},
                      "reason": "GEOMETRY_INVALID", "source_code": "5007802",
                      "source_kind": "municipality"}
            path.write_bytes(canonical_json({"type": "FeatureCollection", "features": [record]}))
            self.assertEqual(list(_iter_quarantine_collection(path)), [record])
            path.write_bytes(b'{"type":"FeatureCollection","features":[{"reason":"x",'
                             b'"reason":"y","source_code":"5007802","source_kind":"municipality",'
                             b'"feature":{"type":"Feature"}}]}')
            with self.assertRaisesRegex(GeospatialError, "GEOGRAPHY_CANDIDATE_QUARANTINE_INVALID"):
                list(_iter_quarantine_collection(path))

    def test_historical_v1_quarantine_schema_is_read_only_and_load_remains_blocked(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "invalid.geojson"
            legacy_record = {"feature": {"properties": {"CD_MUN": "5007802"},
                                          "geometry": SYNTHETIC_GEOMETRY},
                             "reason": "GEOMETRY_INVALID", "source_kind": "municipality"}
            path.write_bytes(canonical_json({"type": "FeatureCollection", "features": [legacy_record]}))
            self.assertEqual(list(_iter_quarantine_collection(path, "m25-geo-v1")), [legacy_record])
            self.assertEqual(quarantine_source_code(legacy_record), "5007802")
            with self.assertRaisesRegex(GeospatialError, "GEOGRAPHY_CANDIDATE_QUARANTINE_INVALID"):
                list(_iter_quarantine_collection(path, "m25-geo-v2"))
            current_record = {**legacy_record, "source_code": "5007802"}
            path.write_bytes(canonical_json({"type": "FeatureCollection", "features": [current_record]}))
            self.assertEqual(list(_iter_quarantine_collection(path, "m25-geo-v2")), [current_record])
            with self.assertRaisesRegex(GeospatialError, "GEOGRAPHY_CANDIDATE_QUARANTINE_INVALID"):
                list(_iter_quarantine_collection(path, "m25-geo-v1"))

    def test_incremental_json_reader_enforces_collection_and_array_grammar(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "collection.json"
            feature = {"type": "Feature", "id": "município-α", "properties": {},
                       "geometry": SYNTHETIC_GEOMETRY}
            valid = canonical_json({"type": "FeatureCollection", "features": [feature]})
            path.write_bytes(valid)
            self.assertEqual(list(_iter_feature_collection(path)), [feature])
            empty = canonical_json({"type": "FeatureCollection", "features": []})
            path.write_bytes(empty)
            self.assertEqual(list(_iter_feature_collection(path)), [])
            path.write_bytes(canonical_json({"type": "FeatureCollection", "features": [feature, feature]}))
            self.assertEqual(len(list(_iter_feature_collection(path))), 2)

            invalid = (
                b'{"features":[,{"type":"Feature"}],"type":"FeatureCollection"}',
                b'{"features":[{"type":"Feature"},],"type":"FeatureCollection"}',
                b'{"features":[{"type":"Feature"},,{"type":"Feature"}],"type":"FeatureCollection"}',
                b'{"features":[{"type":"Feature"}{"type":"Feature"}],"type":"FeatureCollection"}',
                b'garbage{"features":[],"type":"FeatureCollection"}',
                b'{"features":[],"type":"FeatureCollection","type":"FeatureCollection"}',
                b'{"features":[],"type":"Wrong"}',
                b'{"features":[{"type":"Feature"}],"type":"FeatureCollection"',
                b'{"features":[],"type":"FeatureCollection"} trailing',
                b'{"features":[{"type":"Feature","id":"a","id":"b"}],"type":"FeatureCollection"}',
            )
            for content in invalid:
                with self.subTest(content=content[:40]):
                    path.write_bytes(content)
                    with self.assertRaisesRegex(GeospatialError, "GEOGRAPHY_CANDIDATE_FEATURES_INVALID"):
                        list(_iter_feature_collection(path))

    def test_incremental_json_reader_accepts_feature_token_across_buffer_boundary(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "large-feature.json"
            feature = {"type": "Feature", "id": "x" * (1024 * 1024 + 17),
                       "properties": {}, "geometry": SYNTHETIC_GEOMETRY}
            _write_feature_collection(path, [feature])
            parsed = list(_iter_feature_collection(path))
            self.assertEqual(parsed[0]["id"], feature["id"])

    def test_incremental_json_reader_caps_a_successfully_decoded_oversized_value(self):
        from io import StringIO
        from unittest.mock import patch
        import sus360.geospatial as geo
        reader = geo._IncrementalJSONReader(StringIO('{"token":"abcdef"}'), chunk_size=64)
        with patch.object(geo, "MAX_INCREMENTAL_JSON_VALUE_CHARS", 8):
            with self.assertRaisesRegex(GeospatialError, "GEOGRAPHY_CANDIDATE_FEATURES_INVALID"):
                reader.value()

    def test_selviria_repair_authorization_is_versioned_and_source_bound(self):
        import sus360.geospatial as geo
        authorization_path = Path(__file__).resolve().parents[1] / "scripts/m252-selviria-repair-authorization-v1.json"
        authorization = json.loads(authorization_path.read_text(encoding="utf-8"))
        source_hashes = {"municipality": authorization["source_archive_sha256"],
                         "state": authorization["state_archive_sha256"]}
        self.assertEqual(geo._load_repair_authorization(authorization_path, source_hashes), authorization)
        source_hashes["municipality"] = "0" * 64
        with self.assertRaisesRegex(GeospatialError, "GEOMETRY_REPAIR_AUTHORIZATION_INVALID"):
            geo._load_repair_authorization(authorization_path, source_hashes)
        with tempfile.TemporaryDirectory() as tmp:
            tampered_path = Path(tmp) / "tampered-authorization.json"
            authorization["target"]["ibge_code"] = "5007803"
            tampered_path.write_bytes(canonical_json(authorization))
            with self.assertRaisesRegex(GeospatialError, "GEOMETRY_REPAIR_AUTHORIZATION_INVALID"):
                geo._load_repair_authorization(tampered_path, {
                    "municipality": "bb78a8dc60a8320231f6eda79a8c89f68f0e22f0d81608dc051ee505fc72a1e5",
                    "state": "be61a1e11bf86b265098b5a0b02eb836237421ad73354b1f0892fb6be4598866"})

    def test_repair_verification_binds_authorization_to_stored_geometry_and_target(self):
        import copy
        import sus360.geospatial as geo

        authorization = geo._repair_authorization_contract_v1()
        repair = {**authorization,
                  "authorization_sha256": digest(canonical_json(authorization)),
                  "applied_geometry_fingerprint_1e9": authorization["repaired_geometry_fingerprint_1e9"]}
        identity = {
            "source_hashes": {"municipality": authorization["source_archive_sha256"],
                              "state": authorization["state_archive_sha256"]},
            "feature_hashes": {"municipality:5007802": authorization["original_feature_sha256"]},
        }
        target_record = {
            "territory_id": "5007802", "territory_level": "municipality", "parent_id": "50",
            "territory_name": "Selvíria", "source_sha256": authorization["source_archive_sha256"],
            "feature_sha256": authorization["original_feature_sha256"],
            "geometry_sha256": {"original": authorization["repaired_geometry_fingerprint_1e9"]},
        }
        geo._validate_repair_manifest_record(repair, identity, [target_record], "TEST_REPAIR_INVALID")

        # Recomputing every self-declared wrapper/hash must not authorize a fake result.
        forged = copy.deepcopy(repair)
        forged["repaired_geometry_fingerprint_1e9"] = "f" * 64
        forged["applied_geometry_fingerprint_1e9"] = "f" * 64
        forged["authorization_sha256"] = digest(canonical_json({
            key: value for key, value in forged.items()
            if key not in {"authorization_sha256", "applied_geometry_fingerprint_1e9"}}))
        with self.assertRaisesRegex(GeospatialError, "TEST_REPAIR_INVALID"):
            geo._validate_repair_manifest_record(forged, identity, [target_record], "TEST_REPAIR_INVALID")

        for field, value in (("method", {"name": "shapely.make_valid", "method": "structure",
                                          "keep_collapsed": True, "shapely_version": "2.2.0",
                                          "geos_version": "3.14.1"}),
                             ("territorial_evidence", {"audit_sha256": "0" * 64})):
            mutated = copy.deepcopy(repair)
            mutated[field] = value
            mutated["authorization_sha256"] = digest(canonical_json({
                key: item for key, item in mutated.items()
                if key not in {"authorization_sha256", "applied_geometry_fingerprint_1e9"}}))
            with self.subTest(field=field), self.assertRaisesRegex(GeospatialError, "TEST_REPAIR_INVALID"):
                geo._validate_repair_manifest_record(mutated, identity, [target_record], "TEST_REPAIR_INVALID")

        with self.assertRaisesRegex(GeospatialError, "TEST_REPAIR_INVALID"):
            geo._validate_repair_manifest_record([], identity, [target_record], "TEST_REPAIR_INVALID")
        mismatched_geometry = {**target_record, "geometry_sha256": {"original": "0" * 64}}
        with self.assertRaisesRegex(GeospatialError, "TEST_REPAIR_INVALID"):
            geo._validate_repair_manifest_record(repair, identity, [mismatched_geometry], "TEST_REPAIR_INVALID")
        mismatched_target = {**target_record, "territory_name": "Outra cidade"}
        with self.assertRaisesRegex(GeospatialError, "TEST_REPAIR_INVALID"):
            geo._validate_repair_manifest_record(repair, identity, [mismatched_target], "TEST_REPAIR_INVALID")

    def test_candidate_manifest_rejects_forged_repair_fingerprints_after_rehash(self):
        import copy
        from unittest.mock import patch
        import sus360.geospatial as geo

        authorization = geo._repair_authorization_contract_v1()
        counts = {"country": 1, "state": 1, "municipality": 1}
        quarantine_counts = {kind: 0 for kind in geo.SOURCES}
        source_hashes = {"country": "c" * 64,
                         "state": authorization["state_archive_sha256"],
                         "municipality": authorization["source_archive_sha256"]}
        feature_hashes = {"country:BR": "1" * 64, "state:50": "2" * 64,
                          "municipality:5007802": authorization["original_feature_sha256"]}
        target_geometry_sha = authorization["repaired_geometry_fingerprint_1e9"]
        records = [
            {"territory_id": "BR", "territory_level": "country", "parent_id": None,
             "territory_name": "Brasil", "source_sha256": source_hashes["country"],
             "feature_sha256": feature_hashes["country:BR"],
             "geometry_sha256": {"original": "3" * 64, **{lod: "3" * 64 for lod in geo.SIMPLIFICATION_METRES}}},
            {"territory_id": "50", "territory_level": "state", "parent_id": "BR",
             "territory_name": "Mato Grosso do Sul", "source_sha256": source_hashes["state"],
             "feature_sha256": feature_hashes["state:50"],
             "geometry_sha256": {"original": "4" * 64, **{lod: "4" * 64 for lod in geo.SIMPLIFICATION_METRES}}},
            {"territory_id": "5007802", "territory_level": "municipality", "parent_id": "50",
             "territory_name": "Selvíria", "source_sha256": source_hashes["municipality"],
             "feature_sha256": feature_hashes["municipality:5007802"],
             "geometry_sha256": {"original": target_geometry_sha,
                                 **{lod: target_geometry_sha for lod in geo.SIMPLIFICATION_METRES}}},
        ]
        def manifest_with(repair_value):
            paths = geo._expected_candidate_paths(0)
            identity = {
                "source_version": geo.SOURCE_VERSION, "source_hashes": source_hashes,
                "feature_hashes": feature_hashes, "processing_version": geo.PROCESSING_VERSION,
                "invalid_policy": "reject", "quarantined_count": 0,
                "quarantined_by_kind": quarantine_counts, "feature_counts": counts,
                "expected_feature_counts": counts, "output_files": {path: "a" * 64 for path in paths},
                "territory_records_sha256": digest(canonical_json(records)),
                "geometry_repairs": [repair_value],
            }
            identity["territory_records_sha256"] = digest(canonical_json(records))
            candidate_id = digest(canonical_json(identity))
            return {"candidate_id": candidate_id,
                    "geo_version": f"{geo.GEO_VERSION_PREFIX}-{candidate_id[:16]}",
                    "source_version": geo.SOURCE_VERSION, "identity": identity,
                    "processing_version": geo.PROCESSING_VERSION,
                    "files": identity["output_files"], "territory_records": records,
                    "geometry_repairs": [repair_value],
                    "feature_counts": counts, "expected_feature_counts": counts,
                    "quarantined_by_kind": quarantine_counts, "quarantined_count": 0,
                    "invalid_policy": "reject"}

        def historical_quarantine_without_selviria():
            historical_records = records[:2]
            historical_counts = {"country": 1, "state": 1, "municipality": 0}
            historical_quarantine = {"country": 0, "state": 0, "municipality": 1}
            historical_features = {"country:BR": feature_hashes["country:BR"],
                                   "state:50": feature_hashes["state:50"]}
            paths = geo._expected_candidate_paths(1)
            identity = {
                "source_version": geo.SOURCE_VERSION, "source_hashes": source_hashes,
                "feature_hashes": historical_features, "processing_version": geo.PROCESSING_VERSION,
                "invalid_policy": "quarantine", "quarantined_count": 1,
                "quarantined_by_kind": historical_quarantine, "feature_counts": historical_counts,
                "expected_feature_counts": counts, "output_files": {path: "b" * 64 for path in paths},
                "territory_records_sha256": digest(canonical_json(historical_records)),
            }
            candidate_id = digest(canonical_json(identity))
            return {"candidate_id": candidate_id,
                    "geo_version": f"{geo.GEO_VERSION_PREFIX}-{candidate_id[:16]}",
                    "source_version": geo.SOURCE_VERSION, "identity": identity,
                    "processing_version": geo.PROCESSING_VERSION, "files": identity["output_files"],
                    "territory_records": historical_records, "feature_counts": historical_counts,
                    "expected_feature_counts": counts, "quarantined_by_kind": historical_quarantine,
                    "quarantined_count": 1, "invalid_policy": "quarantine"}

        valid_repair = {**authorization,
                        "authorization_sha256": digest(canonical_json(authorization)),
                        "applied_geometry_fingerprint_1e9": target_geometry_sha}
        with patch.object(geo, "EXPECTED_COUNTS", counts), patch.object(geo, "STATE_CODES", frozenset({"50"})):
            geo._validate_candidate_manifest(manifest_with(valid_repair), "TEST_REPAIR_INVALID")
            geo._validate_candidate_manifest(historical_quarantine_without_selviria(), "TEST_REPAIR_INVALID")

            omitted = manifest_with(valid_repair)
            omitted["identity"].pop("geometry_repairs")
            omitted.pop("geometry_repairs")
            omitted_id = digest(canonical_json(omitted["identity"]))
            omitted["candidate_id"] = omitted_id
            omitted["geo_version"] = f"{geo.GEO_VERSION_PREFIX}-{omitted_id[:16]}"
            with self.assertRaisesRegex(GeospatialError, "TEST_REPAIR_INVALID"):
                geo._validate_candidate_manifest(omitted, "TEST_REPAIR_INVALID")

            forged_authorization = copy.deepcopy(authorization)
            forged_authorization["repaired_geometry_fingerprint_1e9"] = "f" * 64
            forged = {**forged_authorization,
                      "authorization_sha256": digest(canonical_json(forged_authorization)),
                      "applied_geometry_fingerprint_1e9": "f" * 64}
            with self.assertRaisesRegex(GeospatialError, "TEST_REPAIR_INVALID"):
                geo._validate_candidate_manifest(manifest_with(forged), "TEST_REPAIR_INVALID")

            wrong_contract = copy.deepcopy(valid_repair)
            wrong_contract["method"] = {"name": "shapely.make_valid", "method": "structure",
                                        "keep_collapsed": True, "shapely_version": "2.2.0",
                                        "geos_version": "3.14.1"}
            altered_auth = {key: value for key, value in wrong_contract.items()
                            if key not in {"authorization_sha256", "applied_geometry_fingerprint_1e9"}}
            wrong_contract["authorization_sha256"] = digest(canonical_json(altered_auth))
            with self.assertRaisesRegex(GeospatialError, "TEST_REPAIR_INVALID"):
                geo._validate_candidate_manifest(manifest_with(wrong_contract), "TEST_REPAIR_INVALID")

    def test_geometry_fingerprint_accepts_shapely_tuple_coordinates(self):
        from sus360.geospatial import _geometry_fingerprint
        sequence = {"type": "MultiPolygon", "coordinates": ((((1.0, 2.0), (3.0, 4.0),
                                                                     (1.0, 2.0)),),)}
        arrays = {"type": "MultiPolygon", "coordinates": [[[[1.0, 2.0], [3.0, 4.0],
                                                                  [1.0, 2.0]]]]}
        self.assertEqual(_geometry_fingerprint(sequence), _geometry_fingerprint(arrays))

    def test_incremental_json_reader_matches_json_oracle_at_small_chunk_boundaries(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "tokens.geojson"
            feature = {"type": "Feature", "id": "token-boundaries",
                       "properties": {"null": None, "true": True, "false": False,
                                      "exponent": -1.25e-7, "negative": -42,
                                      "escaped": 'quote=" slash=\\ unicode=á'},
                       "geometry": SYNTHETIC_GEOMETRY}
            content = canonical_json({"type": "FeatureCollection", "features": [feature]})
            expected = json.loads(content)
            path.write_bytes(content)
            for chunk_size in range(1, 65):
                with self.subTest(chunk_size=chunk_size):
                    self.assertEqual(list(_iter_feature_collection(path, chunk_size=chunk_size)),
                                     expected["features"])

    def test_incremental_json_reader_handles_valid_tokens_split_after_one_megabyte(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "large-boundary.geojson"
            prefix = b'{"features":[{"type":"Feature","properties":{"pad":"'
            boundary_token = b'","n":nu'
            padding = b"x" * (1024 * 1024 - len(prefix) - len(boundary_token))
            suffix = (b'll,"yes":true,"no":false,"exp":-1.25e-7,"negative":-42,'
                      b'"escaped":"\\u0041"},"geometry":null}],"type":"FeatureCollection"}')
            path.write_bytes(prefix + padding + boundary_token + suffix)
            parsed = list(_iter_feature_collection(path, chunk_size=1024 * 1024))
            self.assertEqual(parsed[0]["properties"]["n"], None)
            self.assertTrue(parsed[0]["properties"]["yes"])
            self.assertFalse(parsed[0]["properties"]["no"])
            self.assertEqual(parsed[0]["properties"]["exp"], -1.25e-7)
            self.assertEqual(parsed[0]["properties"]["escaped"], "A")

    def test_rehashed_manifest_does_not_hide_invalid_feature_collection_syntax(self):
        with tempfile.TemporaryDirectory() as tmp:
            folder, manifest = verified_candidate_fixture(Path(tmp))
            relative = "features/country.geojson"
            path = folder / relative
            content = path.read_bytes()
            path.write_bytes(content.replace(b'],"type":"FeatureCollection"}',
                                             b',],"type":"FeatureCollection"}', 1))
            manifest["files"][relative] = digest(path.read_bytes())
            manifest["identity"]["output_files"] = manifest["files"]
            manifest["candidate_id"] = digest(canonical_json(manifest["identity"]))
            manifest["geo_version"] = f"{GEO_VERSION_PREFIX}-{manifest['candidate_id'][:16]}"
            renamed = folder.parent / manifest["candidate_id"]
            folder.rename(renamed)
            (renamed / "manifest.json").write_bytes(canonical_json(manifest) + b"\n")
            with self.assertRaisesRegex(GeospatialError, "GEOGRAPHY_CANDIDATE_FEATURES_INVALID"):
                verify_candidate(renamed)

    def test_streaming_file_hash_and_collection_writer_preserve_canonical_bytes(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "features.geojson"
            features = [{"type": "Feature", "id": "a", "properties": {},
                         "geometry": SYNTHETIC_GEOMETRY},
                        {"type": "Feature", "id": "b", "properties": {},
                         "geometry": SYNTHETIC_GEOMETRY}]
            _write_feature_collection(path, iter(features))
            expected = canonical_json({"type": "FeatureCollection", "features": features}) + b"\n"
            self.assertEqual(path.read_bytes(), expected)
            self.assertEqual(sha256_file(path, chunk_size=7), digest(expected))
            self.assertEqual(list(_iter_feature_collection(path)), features)

    def test_artifact_checkpoint_binds_file_metric_group_and_processing_version(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "low.geojson"
            _write_feature_collection(path, [])
            sha = sha256_file(path)
            metric = {"path": "artifacts/municipality/52/low.geojson", "sha256": sha,
                      "level": "municipality", "scope": "52", "simplification": "low",
                      "tolerance_metres_web_mercator": SIMPLIFICATION_METRES["low"],
                      "output_geometries_valid": True, "feature_count": 0,
                      "source_vertex_count": 0, "output_vertex_count": 0}
            args = (path, canonical_json(metric).decode(), sha, "g" * 64,
                    PROCESSING_VERSION, metric["path"], "g" * 64,
                    "municipality", "52", "low", SIMPLIFICATION_METRES["low"])
            self.assertTrue(_artifact_checkpoint_valid(*args))
            self.assertFalse(_artifact_checkpoint_valid(*args[:3], "x" * 64, *args[4:]))
            self.assertFalse(_artifact_checkpoint_valid(*args[:4], "m25-geo-v1", *args[5:]))
            bad_metric = {**metric, "path": "artifacts/state/BR/low.geojson"}
            self.assertFalse(_artifact_checkpoint_valid(
                path, canonical_json(bad_metric).decode(), sha, "g" * 64,
                PROCESSING_VERSION, metric["path"], "g" * 64, "municipality", "52", "low",
                SIMPLIFICATION_METRES["low"]))
            path.write_text("altered", encoding="utf-8")
            self.assertFalse(_artifact_checkpoint_valid(*args))

    def test_benchmark_harness_reports_child_stage_metrics_independently(self):
        script = Path(__file__).resolve().parents[1] / "scripts/benchmark_m251_geospatial.py"
        spec = importlib.util.spec_from_file_location("benchmark_m251_geospatial", script)
        benchmark = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(benchmark)
        env = dict(os.environ)
        small = benchmark.run_measured([sys.executable, "-c", "print('build')"], env)
        large = benchmark.run_measured([sys.executable, "-c",
            "x=bytearray(64*1024*1024); x[::4096]=b'\\1'*(len(x[::4096])); print('verify')"], env)
        self.assertEqual(small["return_code"], 0)
        self.assertEqual(large["return_code"], 0)
        self.assertGreater(large["peak_rss_bytes"], small["peak_rss_bytes"])
        failed = benchmark.run_measured([sys.executable, "-c",
            "import sys; print('safe failure', file=sys.stderr); raise SystemExit(7)"], env)
        self.assertEqual(failed["return_code"], 7)
        self.assertIn("safe failure", failed["stderr_tail"])

    def test_benchmark_selects_exact_candidate_when_output_has_multiple_candidates(self):
        script = Path(__file__).resolve().parents[1] / "scripts/benchmark_m251_geospatial.py"
        spec = importlib.util.spec_from_file_location("benchmark_m251_geospatial_candidates", script)
        benchmark = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(benchmark)
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            first_id, second_id = "a" * 64, "b" * 64
            (root / first_id).mkdir()
            (root / second_id).mkdir()
            self.assertEqual(benchmark.candidate_path(root, second_id), root / second_id)
            with self.assertRaisesRegex(ValueError, "invalid candidate id"):
                benchmark.candidate_path(root, "../escape")

    def test_benchmark_protocol_failures_and_candidate_mismatch_return_nonzero(self):
        script = Path(__file__).resolve().parents[1] / "scripts/benchmark_m251_geospatial.py"
        spec = importlib.util.spec_from_file_location("benchmark_m251_geospatial_protocol", script)
        benchmark = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(benchmark)
        candidate_id = "a" * 64
        valid = {"candidate_id": candidate_id,
                 "feature_counts": {"country": 1, "state": 27, "municipality": 5572},
                 "quarantined_count": 1,
                 "rejections": [{"source_kind": "municipality", "ibge_code": "5007802",
                                 "reason": "GEOMETRY_INVALID"}]}
        self.assertIsNone(benchmark.validate_verification_payload(valid, candidate_id))
        self.assertIn("candidate_id", benchmark.validate_verification_payload(
            {**valid, "candidate_id": "b" * 64}, candidate_id))
        self.assertIn("schema", benchmark.validate_verification_payload(
            {**valid, "feature_counts": []}, candidate_id))
        self.assertIn("schema", benchmark.validate_verification_payload(
            {**valid, "rejections": []}, candidate_id))
        invalid_protocol, parsed = benchmark.verification_stage_result(
            {"return_code": 0, "stdout": "[]"}, candidate_id)
        self.assertIsNone(parsed)
        self.assertEqual(invalid_protocol["return_code"], 1)
        self.assertIn("protocol_error", invalid_protocol)
        malformed_json, parsed = benchmark.verification_stage_result(
            {"return_code": 0, "stdout": "{"}, candidate_id)
        self.assertIsNone(parsed)
        self.assertEqual(malformed_json["return_code"], 1)
        self.assertIn("protocol_error", malformed_json)
        mismatched, parsed = benchmark.verification_stage_result(
            {"return_code": 0, "stdout": json.dumps({**valid, "candidate_id": "b" * 64})},
            candidate_id)
        self.assertIsNone(parsed)
        self.assertEqual(mismatched["return_code"], 1)
        self.assertEqual(benchmark.benchmark_exit_code(0, 0, False), 1)
        self.assertEqual(benchmark.benchmark_exit_code(0, 1, False), 1)
        self.assertEqual(benchmark.benchmark_exit_code(7, 0, False), 7)
        self.assertEqual(benchmark.benchmark_exit_code(0, 0, True), 0)

    def test_checkpoint_group_is_content_bound_and_lock_is_exclusive(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            work, lock_fd = _safe_workdir(root, "a" * 32)
            try:
                with self.assertRaisesRegex(GeospatialError, "GEOGRAPHY_BUILD_ALREADY_RUNNING"):
                    _safe_workdir(root, "a" * 32)
                db = sqlite3.connect(work / "checkpoint.sqlite3")
                db.executescript("""CREATE TABLE features(kind,scope,territory_id,payload,source_feature_sha256);
                    CREATE TABLE quarantine(kind,scope,source_code,reason,payload);
                    CREATE TABLE groups(kind,scope,row_count,sha256);""")
                source_feature_sha = "a" * 64
                payload = json.dumps({"id": "5208707", "properties": {
                    "source_feature_sha256": source_feature_sha}}, separators=(",", ":"))
                from hashlib import sha256
                reject = '{"source_code":"5208708"}'
                hasher = sha256(b"F\0" + b"5208707" + b"\0" + payload.encode()
                                + b"\0" + source_feature_sha.encode())
                hasher.update(b"Q\0" + b"5208708" + b"\0GEOMETRY_INVALID\0" + reject.encode())
                db.execute("INSERT INTO features VALUES (?,?,?,?,?)",
                           ("municipality", "52", "5208707", payload, source_feature_sha))
                db.execute("INSERT INTO quarantine VALUES (?,?,?,?,?)",
                           ("municipality", "52", "5208708", "GEOMETRY_INVALID", reject))
                db.execute("INSERT INTO groups VALUES (?,?,?,?)",
                           ("municipality", "52", 1, hasher.hexdigest()))
                db.commit()
                self.assertTrue(_checkpoint_group_valid(db, "municipality", "52"))
                db.execute("UPDATE features SET source_feature_sha256=?", ("b" * 64,))
                db.commit()
                self.assertFalse(_checkpoint_group_valid(db, "municipality", "52"))
                db.execute("UPDATE features SET source_feature_sha256=?", (source_feature_sha,))
                db.commit()
                self.assertTrue(_checkpoint_group_valid(db, "municipality", "52"))
                for malformed in ("[]", "null", '{"properties":null}'):
                    db.execute("UPDATE features SET payload=?", (malformed,))
                    db.commit()
                    self.assertFalse(_checkpoint_group_valid(db, "municipality", "52"))
                db.execute("UPDATE features SET payload=?", (payload,))
                db.commit()
                self.assertTrue(_checkpoint_group_valid(db, "municipality", "52"))
                db.close()
            finally:
                import fcntl, os
                fcntl.flock(lock_fd, fcntl.LOCK_UN)
                os.close(lock_fd)

    def test_candidate_build_resumes_after_artifact_interruption_and_is_idempotent(self):
        from unittest.mock import patch
        import sus360.geospatial as geo
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            bronze, output = root / "bronze", root / "out"
            source_hashes = {}
            for kind, source in geo.SOURCES.items():
                payload = b"synthetic-bronze-" + kind.encode()
                sha = digest(payload)
                folder = bronze / "snapshots/ibge-mmd-2024" / kind / sha
                folder.mkdir(parents=True)
                (folder / "payload.zip").write_bytes(payload)
                (folder / "manifest.json").write_text(json.dumps({
                    "source_url": source["url"], "payload_sha256": sha}), encoding="utf-8")
                source_hashes[kind] = sha
            geometry = {"type": "MultiPolygon", "coordinates": [[[[0, 0], [1, 0],
                         [0, 1], [0, 0]]]]}
            def fake_reader(archive_path, kind, *, skip_scopes=frozenset()):
                scope = "52" if kind == "municipality" else "all"
                if scope not in skip_scopes:
                    props = ({"CD_UF": "52", "NM_UF": "Goiás"} if kind == "state" else
                             {"CD_MUN": "5200001", "CD_UF": "52", "NM_MUN": "Fixture"}
                             if kind == "municipality" else {})
                    yield scope, [{"properties": props, "geometry": geometry}], []
            original_write = geo._write_artifact
            calls = {"n": 0}
            def interrupt_once(*args, **kwargs):
                calls["n"] += 1
                if calls["n"] == 2:
                    raise RuntimeError("simulated interruption")
                return original_write(*args, **kwargs)
            with patch.object(geo, "EXPECTED_COUNTS", {"country": 1, "state": 1, "municipality": 1}), \
                 patch.object(geo, "STATE_CODES", frozenset({"52"})), \
                 patch.object(geo, "_iter_shapefile", fake_reader), \
                 patch.object(geo, "_write_artifact", interrupt_once):
                with self.assertRaisesRegex(RuntimeError, "simulated interruption"):
                    geo.build_candidate(bronze, output, invalid_policy="reject")
            work_db = next(output.glob(".geography.*.work/intermediate.sqlite3"))
            stale_artifact = work_db.parent / "artifacts/state/BR/low.geojson"
            self.assertTrue(stale_artifact.exists())
            db = sqlite3.connect(work_db)
            db.execute("UPDATE features SET payload='[]' WHERE kind='state'")
            db.commit()
            db.close()
            with patch.object(geo, "EXPECTED_COUNTS", {"country": 1, "state": 1, "municipality": 1}), \
                 patch.object(geo, "STATE_CODES", frozenset({"52"})), \
                 patch.object(geo, "_iter_shapefile", fake_reader):
                first = geo.build_candidate(bronze, output, invalid_policy="reject")
                candidate_path = output / first["candidate_id"]
                verified = geo.verify_candidate(candidate_path)
                second = geo.build_candidate(bronze, output, invalid_policy="reject")
            self.assertEqual(first["candidate_id"], second["candidate_id"])
            self.assertEqual(first["identity"], verified["identity"])
            self.assertFalse((candidate_path / "intermediate.sqlite3").exists())
            failed_output = root / "verify-failure-output"
            with patch.object(geo, "EXPECTED_COUNTS", {"country": 1, "state": 1, "municipality": 1}), \
                 patch.object(geo, "STATE_CODES", frozenset({"52"})), \
                 patch.object(geo, "_iter_shapefile", fake_reader), \
                 patch.object(geo, "verify_candidate", side_effect=GeospatialError("SIMULATED_VERIFY_FAILURE")):
                with self.assertRaisesRegex(GeospatialError, "SIMULATED_VERIFY_FAILURE"):
                    geo.build_candidate(bronze, failed_output, invalid_policy="reject")
            self.assertEqual(list(failed_output.glob("[0-9a-f]*")), [])
            self.assertTrue(list(failed_output.glob(".geography.*.work/intermediate.sqlite3")))
            with patch.object(geo, "EXPECTED_COUNTS", {"country": 1, "state": 1, "municipality": 1}), \
                 patch.object(geo, "STATE_CODES", frozenset({"52"})), \
                 patch.object(geo, "_iter_shapefile", fake_reader):
                recovered = geo.build_candidate(bronze, failed_output, invalid_policy="reject")
                self.assertEqual(geo.verify_candidate(failed_output / recovered["candidate_id"])["candidate_id"],
                                 recovered["candidate_id"])

            killed_output = root / "sigkill-output"
            marker = root / "published.marker"
            child = r'''import os,sys,time,re
from pathlib import Path
import sus360.geospatial as g
g.EXPECTED_COUNTS={"country":1,"state":1,"municipality":1}
g.STATE_CODES=frozenset({"52"})
geometry={"type":"MultiPolygon","coordinates":[[[[0,0],[1,0],[0,1],[0,0]]]]}
def reader(archive_path,kind,*,skip_scopes=frozenset()):
 scope="52" if kind=="municipality" else "all"
 if scope not in skip_scopes:
  props={"CD_UF":"52","NM_UF":"Goiás"} if kind=="state" else ({"CD_MUN":"5200001","CD_UF":"52","NM_MUN":"Fixture"} if kind=="municipality" else {})
  yield scope,[{"properties":props,"geometry":geometry}],[]
g._iter_shapefile=reader
original=g._fsync_parent
def pause_after_rename(path):
 if path.is_dir() and re.fullmatch(r"[0-9a-f]{64}",path.name):
  Path(sys.argv[3]).write_text(str(path),encoding="utf-8")
  while True: time.sleep(.05)
 return original(path)
g._fsync_parent=pause_after_rename
g.build_candidate(Path(sys.argv[1]),Path(sys.argv[2]),invalid_policy="reject")
'''
            env = {**os.environ, "PYTHONPATH": str(Path(__file__).resolve().parents[1] / "src")}
            process = subprocess.Popen([sys.executable, "-c", child, str(bronze),
                str(killed_output), str(marker)], env=env,
                stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
            deadline = time.monotonic() + 30
            while time.monotonic() < deadline and not marker.exists() and process.poll() is None:
                time.sleep(0.05)
            self.assertTrue(marker.exists(), "child did not reach post-rename boundary")
            process.kill()
            self.assertLess(process.wait(timeout=10), 0)
            published_path = Path(marker.read_text(encoding="utf-8"))
            with patch.object(geo, "EXPECTED_COUNTS", {"country": 1, "state": 1, "municipality": 1}), \
                 patch.object(geo, "STATE_CODES", frozenset({"52"})):
                self.assertEqual(geo.verify_candidate(published_path)["candidate_id"], published_path.name)

    def test_real_shapefile_reader_constructs_and_uses_transformer(self):
        from types import SimpleNamespace
        from unittest.mock import patch
        from sus360.geospatial import SOURCES, _read_shapefile

        class Geometry:
            is_empty = False
            geom_type = "MultiPolygon"
            is_valid = True

        class Transformer:
            called = False

            @classmethod
            def from_crs(cls, source, target, always_xy):
                cls.called = (source, target, always_xy)
                return cls()

            def transform(self, x, y):
                return x + 1, y + 1

        class Row(dict):
            @property
            def geometry(self):
                return self["geometry"]

        class Frame:
            crs = SimpleNamespace(to_epsg=lambda: 4674)
            geometry = SimpleNamespace(name="geometry")
            def __init__(self, rows): self.rows = rows
            def __len__(self): return len(self.rows)
            def iterrows(self): return iter(self.rows)
        calls_to_reader = []
        def read_file(*args, **kwargs):
            calls_to_reader.append(kwargs)
            if "where" not in kwargs:
                return Frame([])  # CRS probe
            if kwargs["where"] == "CD_UF = '11'" and kwargs["skip_features"] == 0:
                return Frame([(0, Row(CD_MUN="1100001", CD_CONCU=float("nan"),
                                      geometry=Geometry()))])
            return Frame([])
        gpd = SimpleNamespace(read_file=read_file)
        calls = []

        def apply_transform(fn, geom):
            calls.append(fn(1, 2))
            return geom

        with tempfile.TemporaryDirectory() as tmp:
            archive_path = Path(tmp) / "fixture.zip"
            with zipfile.ZipFile(archive_path, "w") as archive:
                archive.writestr(SOURCES["municipality"]["shapefile"], b"synthetic")
            with patch("sus360.geospatial._geometry_modules",
                       return_value=(gpd, None, Transformer,
                                     lambda geom: {"type": "MultiPolygon", "coordinates": []},
                                     None, apply_transform)):
                rows, quarantined = _read_shapefile(Path(tmp), "municipality", archive_path)
        self.assertEqual(Transformer.called, ("EPSG:4674", "EPSG:4326", True))
        self.assertEqual(calls, [(2, 3)])
        self.assertEqual(len(rows), 1)
        self.assertIsNone(rows[0]["properties"]["CD_CONCU"])
        self.assertTrue(all(call.get("max_features") == 128 for call in calls_to_reader
                            if "where" in call))
        self.assertTrue(any(call.get("where") == "CD_UF = '12'" for call in calls_to_reader))
        self.assertEqual(quarantined, [])

    def test_ibge_codes_are_string_normalized_and_reject_overflow_or_non_digits(self):
        self.assertEqual(normalize_ibge_code(5208707, 7), "5208707")
        self.assertEqual(normalize_ibge_code("1", 2), "01")
        for invalid in (None, True, "52A", "12345678", -1):
            with self.subTest(invalid=invalid), self.assertRaises(GeospatialError):
                normalize_ibge_code(invalid, 7)

    def test_hierarchy_requires_known_state_parent_and_unique_ids(self):
        good = [
            {"properties": {"territory_id": "BR", "level": "country", "parent_id": None}},
            {"properties": {"territory_id": "52", "level": "state", "parent_id": "BR"}},
            {"properties": {"territory_id": "5208707", "level": "municipality", "parent_id": "52"}},
        ]
        validate_hierarchy(good)
        bad = good + [{"properties": {"territory_id": "5208707", "level": "municipality", "parent_id": "52"}}]
        with self.assertRaisesRegex(GeospatialError, "TERRITORY_DUPLICATE"):
            validate_hierarchy(bad)
        bad_parent = [*good[:2], {"properties": {"territory_id": "5208707", "level": "municipality", "parent_id": "31"}}]
        with self.assertRaisesRegex(GeospatialError, "MUNICIPALITY_PARENT_MISMATCH"):
            validate_hierarchy(bad_parent)

    def test_source_archive_requires_expected_shapefile_and_complete_sidecars(self):
        content = source_zip("state")
        metadata = validate_source_zip("state", content)
        self.assertEqual(metadata["sha256"], __import__("hashlib").sha256(content).hexdigest())
        from io import BytesIO
        incomplete = BytesIO()
        with zipfile.ZipFile(incomplete, "w") as archive:
            archive.writestr("BR_UF_2024.shp", b"x")
        with self.assertRaisesRegex(GeospatialError, "GEOGRAPHY_SHAPEFILE_INCOMPLETE"):
            validate_source_zip("state", incomplete.getvalue())

    def test_bronze_persistence_is_content_addressed_and_repeatable(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            content = source_zip("country")
            first = persist_bronze_archive(root, "country", content, "2026-01-01T00:00:00Z")
            second = persist_bronze_archive(root, "country", content, "2026-01-02T00:00:00Z")
            self.assertEqual(first["payload_sha256"], second["payload_sha256"])
            self.assertEqual(Path(first["path"]).read_bytes(), content)
            self.assertEqual(first["manifest_path"], second["manifest_path"])
            saved = json.loads(Path(first["manifest_path"]).read_text())
            self.assertEqual(saved["acquired_at"], "2026-01-01T00:00:00Z")

    def test_candidate_verification_detects_post_manifest_tampering(self):
        with tempfile.TemporaryDirectory() as tmp:
            root, manifest = verified_candidate_fixture(Path(tmp))
            verify_candidate(root)
            feature_path = root / "features/country.geojson"
            changed = json.loads(feature_path.read_text())
            changed["features"][0]["properties"]["name"] = "Different but valid content"
            feature_path.write_bytes(canonical_json(changed) + b"\n")
            manifest["files"]["features/country.geojson"] = digest(feature_path.read_bytes())
            (root / "manifest.json").write_bytes(canonical_json(manifest) + b"\n")
            with self.assertRaisesRegex(GeospatialError, "GEOGRAPHY_CANDIDATE_IDENTITY_INVALID"):
                verify_candidate(root)

    def test_historical_v1_candidate_remains_verifiable_with_fixed_version_literal(self):
        with tempfile.TemporaryDirectory() as tmp:
            folder, manifest = verified_candidate_fixture(Path(tmp))
            manifest["identity"]["processing_version"] = "m25-geo-v1"
            manifest["processing_version"] = "m25-geo-v1"
            manifest["candidate_id"] = digest(canonical_json(manifest["identity"]))
            manifest["geo_version"] = f"{GEO_VERSION_PREFIX}-{manifest['candidate_id'][:16]}"
            target = folder.parent / manifest["candidate_id"]
            folder.rename(target)
            (target / "manifest.json").write_bytes(canonical_json(manifest) + b"\n")
            self.assertEqual(verify_candidate(target)["processing_version"], "m25-geo-v1")

    def test_historical_v1_quarantine_candidate_verifies_but_cannot_load(self):
        if find_spec("psycopg") is None:
            self.skipTest("psycopg is required to exercise load quarantine guard")
        from sus360.geospatial import load_candidate
        with tempfile.TemporaryDirectory() as tmp:
            folder, manifest = verified_candidate_fixture(Path(tmp))
            manifest["identity"]["processing_version"] = "m25-geo-v1"
            manifest["processing_version"] = "m25-geo-v1"
            municipalities_path = folder / "features/municipality.geojson"
            municipalities = json.loads(municipalities_path.read_text(encoding="utf-8"))["features"]
            rejected = municipalities.pop()
            rejected_id = rejected["id"]
            rejected_scope = rejected["properties"]["parent_id"]
            municipalities_path.write_bytes(canonical_json({
                "type": "FeatureCollection", "features": municipalities}) + b"\n")
            manifest["identity"]["feature_hashes"].pop(f"municipality:{rejected_id}")
            manifest["identity"]["feature_counts"]["municipality"] -= 1
            manifest["identity"]["quarantined_count"] = 1
            manifest["identity"]["quarantined_by_kind"]["municipality"] = 1
            manifest["identity"]["invalid_policy"] = "quarantine"
            manifest["feature_counts"] = manifest["identity"]["feature_counts"]
            manifest["quarantined_count"] = 1
            manifest["quarantined_by_kind"] = manifest["identity"]["quarantined_by_kind"]
            manifest["invalid_policy"] = "quarantine"
            for lod in SIMPLIFICATION_METRES:
                artifact_path = folder / f"artifacts/municipality/{rejected_scope}/{lod}.geojson"
                artifact = json.loads(artifact_path.read_text(encoding="utf-8"))
                artifact["features"] = [f for f in artifact["features"] if f["id"] != rejected_id]
                artifact_path.write_bytes(canonical_json(artifact) + b"\n")
            legacy_record = {"feature": {"properties": {"CD_MUN": rejected_id},
                                          "geometry": rejected["geometry"]},
                             "reason": "GEOMETRY_INVALID", "source_kind": "municipality"}
            quarantine_path = folder / "quarantine/invalid.geojson"
            quarantine_path.parent.mkdir(parents=True)
            quarantine_path.write_bytes(canonical_json({
                "type": "FeatureCollection", "features": [legacy_record]}) + b"\n")
            files = {str(path.relative_to(folder)): digest(path.read_bytes())
                     for path in sorted(folder.rglob("*.geojson"))}
            records = _candidate_territory_records(folder)
            manifest["identity"]["output_files"] = files
            manifest["identity"]["territory_records_sha256"] = digest(canonical_json(records))
            manifest["files"] = files
            manifest["territory_records"] = records
            manifest["candidate_id"] = digest(canonical_json(manifest["identity"]))
            manifest["geo_version"] = f"{GEO_VERSION_PREFIX}-{manifest['candidate_id'][:16]}"
            target = folder.parent / manifest["candidate_id"]
            folder.rename(target)
            (target / "manifest.json").write_bytes(canonical_json(manifest) + b"\n")
            checked = verify_candidate(target)
            self.assertEqual(checked["processing_version"], "m25-geo-v1")
            record = next(_iter_quarantine_collection(
                target / "quarantine/invalid.geojson", checked["processing_version"]))
            self.assertNotIn("source_code", record)
            self.assertEqual(quarantine_source_code(record), rejected_id)
            with self.assertRaisesRegex(GeospatialError, "GEOMETRY_QUARANTINE_BLOCKS_APPROVAL"):
                load_candidate("postgresql://invalid.invalid/unused", target)

    def test_empty_or_omitted_lod_inventory_cannot_pass_even_with_manifest_rewrite(self):
        for attack in ("empty", "omit_lod"):
            with self.subTest(attack=attack), tempfile.TemporaryDirectory() as tmp:
                root, manifest = verified_candidate_fixture(Path(tmp))
                if attack == "empty":
                    manifest["files"] = {}
                else:
                    key = "artifacts/municipality/52/low.geojson"
                    (root / key).unlink()
                    manifest["files"].pop(key)
                (root / "manifest.json").write_bytes(canonical_json(manifest) + b"\n")
                with self.assertRaises(GeospatialError):
                    verify_candidate(root)

    def test_external_version_count_and_quarantine_metadata_are_identity_bound(self):
        for field, value in (("geo_version", "ibge-mmd-2024-deadbeefdeadbeef"),
                             ("feature_counts", {"country": 0, "state": 27, "municipality": 5573}),
                             ("quarantined_count", 1)):
            with self.subTest(field=field), tempfile.TemporaryDirectory() as tmp:
                root, manifest = verified_candidate_fixture(Path(tmp))
                manifest[field] = value
                (root / "manifest.json").write_bytes(canonical_json(manifest) + b"\n")
                with self.assertRaises(GeospatialError):
                    verify_candidate(root)

    def test_saved_candidate_conflict_and_valid_but_divergent_geometry_are_rejected(self):
        with tempfile.TemporaryDirectory() as tmp:
            root, manifest = verified_candidate_fixture(Path(tmp))
            sha = digest((root / "manifest.json").read_bytes())
            saved = (manifest["geo_version"], manifest["source_version"], sha,
                     manifest, len(manifest["territory_records"]))
            _assert_saved_candidate_matches(saved, manifest, sha)
            divergent = (*saved[:2], "f" * 64, *saved[3:])
            with self.assertRaisesRegex(GeospatialError, "GEOGRAPHY_CANDIDATE_CONFLICT"):
                _assert_saved_candidate_matches(divergent, manifest, sha)

            record = next(item for item in manifest["territory_records"] if item["territory_id"] == "11")
            geom_json = json.dumps(SYNTHETIC_GEOMETRY)
            valid_row = (manifest["geo_version"], record["territory_id"], record["territory_level"],
                         record["parent_id"], record["territory_name"], record["source_sha256"],
                         record["feature_sha256"], geom_json, geom_json, geom_json, geom_json)
            _assert_db_rows_match([valid_row], [record], manifest["geo_version"], "DB_DIVERGED")
            changed_geometry = {**SYNTHETIC_GEOMETRY, "coordinates": [[[[0.0, 0.0], [1.1, 0.0],
                                                                          [0.0, 1.0], [0.0, 0.0]]]]}
            changed_row = (*valid_row[:8], json.dumps(changed_geometry), *valid_row[9:])
            with self.assertRaisesRegex(
                    GeospatialError,
                    r"DB_DIVERGED: territory=11 field=geometry lod=low "
                    r"expected_fingerprint=[0-9a-f]{64} actual_fingerprint=[0-9a-f]{64}"):
                _assert_db_rows_match([changed_row], [record], manifest["geo_version"], "DB_DIVERGED")

    def test_candidate_rejects_lod_type_divergence_with_identical_coordinates(self):
        with tempfile.TemporaryDirectory() as tmp:
            folder, _ = verified_candidate_fixture(Path(tmp))
            path = folder / "artifacts/municipality/31/low.geojson"
            payload = json.loads(path.read_text(encoding="utf-8"))
            payload["features"][0]["geometry"]["type"] = "Polygon"
            path.write_text(json.dumps(payload), encoding="utf-8")
            with self.assertRaisesRegex(GeospatialError, "GEOGRAPHY_CANDIDATE_GEOMETRY_TYPE_MISMATCH"):
                _candidate_territory_records(folder)


@unittest.skipUnless(find_spec("shapely") and find_spec("pyproj"),
                     "install the optional geospatial extra for geometry processing tests")
class GeometryProcessingTests(unittest.TestCase):
    def test_invalid_empty_and_valid_geometries_are_distinguished_explicitly(self):
        from shapely.geometry import Polygon
        self.assertEqual(geometry_quality_status(Polygon()), "GEOMETRY_EMPTY_OR_TYPE_INVALID")
        invalid = Polygon([(0, 0), (1, 1), (1, 0), (0, 1), (0, 0)])
        self.assertEqual(geometry_quality_status(invalid), "GEOMETRY_INVALID")
        self.assertIsNone(geometry_quality_status(Polygon([(0, 0), (1, 0), (0, 1), (0, 0)])))

    def test_epsg4674_to_4326_and_simplification_keep_valid_polygon(self):
        from pyproj import Transformer
        from shapely.geometry import Polygon
        from shapely.ops import transform
        from sus360.geospatial import _simplify_features
        to_wgs84 = Transformer.from_crs("EPSG:4674", "EPSG:4326", always_xy=True)
        point = transform(to_wgs84.transform, Polygon([(-49, -16), (-48, -16), (-49, -15), (-49, -16)]))
        self.assertTrue(point.is_valid)
        coords = [(0.0, 0.0)]
        import math
        coords.extend((math.cos(i * 2 * math.pi / 96), math.sin(i * 2 * math.pi / 96)) for i in range(96))
        coords.append(coords[0])
        feature = {"type": "Feature", "id": "synthetic", "properties": {},
                   "geometry": __import__("shapely.geometry", fromlist=["mapping"]).mapping(Polygon(coords))}
        simplified, source_vertices, output_vertices = _simplify_features([feature], 20_000)
        self.assertGreater(source_vertices, output_vertices)
        self.assertTrue(__import__("shapely.geometry", fromlist=["shape"]).shape(
            simplified[0]["geometry"]).is_valid)

    def test_simplifier_normalizes_polygon_result_without_changing_coordinates(self):
        from unittest.mock import patch
        from pyproj import Transformer
        from shapely.geometry import MultiPolygon, Polygon, mapping
        from shapely.ops import transform
        from sus360.geospatial import _simplify_features

        polygon = Polygon([(10, 20), (10.25, 20), (10, 20.25), (10, 20)])
        source = MultiPolygon([polygon])
        to_web = Transformer.from_crs("EPSG:4326", "EPSG:3857", always_xy=True)
        to_geo = Transformer.from_crs("EPSG:3857", "EPSG:4326", always_xy=True)
        simplified_polygon = transform(to_web.transform, polygon)
        expected_polygon = transform(to_geo.transform, simplified_polygon)
        expected = mapping(MultiPolygon([expected_polygon]))
        feature = {"type": "Feature", "id": "31", "properties": {}, "geometry": mapping(source)}

        with patch.object(MultiPolygon, "simplify", return_value=simplified_polygon):
            result, _, _ = _simplify_features([feature], 100)
        self.assertEqual(result[0]["geometry"], expected)
        self.assertEqual(result[0]["geometry"]["type"], "MultiPolygon")

    def test_simplifier_preserves_all_parts_of_multipolygon(self):
        from pyproj import Transformer
        from shapely.geometry import MultiPolygon, Polygon, mapping, shape
        from shapely.ops import transform
        from sus360.geospatial import _simplify_features

        polygons = [
            Polygon([(10, 20), (10.25, 20), (10, 20.25), (10, 20)]),
            Polygon([(11, 21), (11.25, 21), (11, 21.25), (11, 21)]),
        ]
        source = MultiPolygon(polygons)
        to_web = Transformer.from_crs("EPSG:4326", "EPSG:3857", always_xy=True)
        to_geo = Transformer.from_crs("EPSG:3857", "EPSG:4326", always_xy=True)
        expected = transform(to_geo.transform, transform(to_web.transform, source))
        feature = {"type": "Feature", "id": "31", "properties": {}, "geometry": mapping(source)}

        result, _, _ = _simplify_features([feature], 0)
        actual = shape(result[0]["geometry"])
        self.assertEqual(result[0]["geometry"]["type"], "MultiPolygon")
        self.assertEqual(len(actual.geoms), 2)
        self.assertTrue(actual.equals_exact(expected, 0))

    def test_polygon_and_postgis_multipolygon_fingerprint_match_after_type_normalization(self):
        from shapely.geometry import MultiPolygon, Polygon, mapping
        from sus360.geospatial import _as_multipolygon, _geometry_fingerprint

        polygon = Polygon([(10, 20), (10.25, 20), (10, 20.25), (10, 20)])
        silver_polygon = mapping(polygon)
        postgis_multipolygon = mapping(MultiPolygon([polygon]))
        normalized = mapping(_as_multipolygon(polygon))
        self.assertEqual(normalized["coordinates"][0][0], silver_polygon["coordinates"][0])
        self.assertEqual(_geometry_fingerprint(json.loads(canonical_json(normalized))),
                         _geometry_fingerprint(json.loads(canonical_json(postgis_multipolygon))))


if __name__ == "__main__":
    unittest.main()
