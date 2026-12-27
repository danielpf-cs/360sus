from datetime import datetime, timezone
from importlib.util import find_spec
import json
from pathlib import Path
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
                               validate_source_zip, verify_candidate)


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

        frame = SimpleNamespace(
            crs=SimpleNamespace(to_epsg=lambda: 4674),
            geometry=SimpleNamespace(name="geometry"),
            iterrows=lambda: iter([(0, Row(CD_MUN="5208707", geometry=Geometry()))]),
        )
        gpd = SimpleNamespace(read_file=lambda *args, **kwargs: frame)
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
