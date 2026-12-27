"""Versioned IBGE boundary acquisition and processing.

The module never approves geography implicitly. Bronze archives are immutable;
Silver candidate bundles carry hashes and quality evidence; loading and approval
are separate explicit operations.
"""
from __future__ import annotations

import argparse
from datetime import datetime, timezone
import gzip
import hashlib
import json
import os
from pathlib import Path, PurePosixPath
import re
import shutil
import tempfile
from time import perf_counter
from typing import Any
from urllib.error import HTTPError, URLError
from urllib.parse import urlparse
from urllib.request import Request, urlopen
from uuid import uuid4
import zipfile

from .bronze import digest, json_bytes

SOURCE_VERSION = "2024"
GEO_VERSION_PREFIX = "ibge-mmd-2024"
SOURCE_ROOT = (
    "https://geoftp.ibge.gov.br/organizacao_do_territorio/"
    "malhas_territoriais/malhas_municipais/municipio_2024/Brasil"
)
LICENSE_URL = "https://biblioteca.ibge.gov.br/index.php/biblioteca-catalogo?view=detalhes&id=2102169"
SOURCE_PAGE = "https://www.ibge.gov.br/geociencias/organizacao-do-territorio/malhas-territoriais/15774-malhas.html?edicao=43129"
EXPECTED_COUNTS = {"country": 1, "state": 27, "municipality": 5573}
STATE_CODES = frozenset({"11", "12", "13", "14", "15", "16", "17", "21", "22", "23",
                         "24", "25", "26", "27", "28", "29", "31", "32", "33", "35",
                         "41", "42", "43", "50", "51", "52", "53"})
SIMPLIFICATION_METRES = {"low": 750.0, "medium": 250.0, "high": 75.0}
MAX_ARCHIVE_BYTES = 512 * 1024 * 1024
MAX_UNCOMPRESSED_BYTES = 2 * 1024 * 1024 * 1024
MAX_ZIP_MEMBERS = 128
PROCESSING_VERSION = "m25-geo-v1"

SOURCES = {
    "country": {"filename": "BR_Pais_2024.zip", "shapefile": "BR_Pais_2024.shp",
                "url": f"{SOURCE_ROOT}/BR_Pais_2024.zip"},
    "state": {"filename": "BR_UF_2024.zip", "shapefile": "BR_UF_2024.shp",
              "url": f"{SOURCE_ROOT}/BR_UF_2024.zip"},
    "municipality": {"filename": "BR_Municipios_2024.zip", "shapefile": "BR_Municipios_2024.shp",
                     "url": f"{SOURCE_ROOT}/BR_Municipios_2024.zip"},
}


class GeospatialError(Exception):
    """Sanitized error for geography ingestion and serving operations."""

    def __init__(self, code: str):
        self.code = code
        super().__init__(code)


def canonical_json(value: Any) -> bytes:
    return json.dumps(value, sort_keys=True, ensure_ascii=False,
                      separators=(",", ":"), default=str, allow_nan=False).encode("utf-8")


def normalize_ibge_code(value: Any, width: int) -> str:
    """Preserve IBGE identifiers as zero-padded strings, rejecting other forms."""
    if isinstance(value, bool) or value is None:
        raise GeospatialError("IBGE_CODE_INVALID")
    text = str(value).strip()
    if not text.isdigit() or len(text) > width:
        raise GeospatialError("IBGE_CODE_INVALID")
    return text.zfill(width)


def validate_hierarchy(features: list[dict[str, Any]]) -> None:
    by_id: dict[str, dict[str, Any]] = {}
    for feature in features:
        props = feature.get("properties", {})
        code, level, parent = props.get("territory_id"), props.get("level"), props.get("parent_id")
        if not isinstance(code, str) or code in by_id:
            raise GeospatialError("TERRITORY_DUPLICATE")
        if level == "country":
            if code != "BR" or parent is not None:
                raise GeospatialError("COUNTRY_HIERARCHY_INVALID")
        elif level == "state":
            if code not in STATE_CODES or parent != "BR":
                raise GeospatialError("STATE_HIERARCHY_INVALID")
        elif level == "municipality":
            if not re.fullmatch(r"[0-9]{7}", code) or not isinstance(parent, str):
                raise GeospatialError("MUNICIPALITY_HIERARCHY_INVALID")
            if code[:2] != parent:
                raise GeospatialError("MUNICIPALITY_PARENT_MISMATCH")
        else:
            raise GeospatialError("TERRITORY_LEVEL_INVALID")
        by_id[code] = feature
    for feature in features:
        parent = feature["properties"].get("parent_id")
        if parent is not None and parent not in by_id:
            raise GeospatialError("TERRITORY_PARENT_NOT_FOUND")


def _source_for(kind: str) -> dict[str, str]:
    try:
        return SOURCES[kind]
    except KeyError:
        raise GeospatialError("GEOGRAPHY_SOURCE_UNKNOWN") from None


def validate_source_zip(kind: str, content: bytes) -> dict[str, Any]:
    source = _source_for(kind)
    if not content or len(content) > MAX_ARCHIVE_BYTES or not content.startswith(b"PK"):
        raise GeospatialError("GEOGRAPHY_ARCHIVE_INVALID")
    try:
        import io
        with zipfile.ZipFile(io.BytesIO(content)) as archive:
            members = archive.infolist()
            if len(members) > MAX_ZIP_MEMBERS:
                raise GeospatialError("GEOGRAPHY_ARCHIVE_LIMIT")
            total_size = sum(item.file_size for item in members)
            if total_size > MAX_UNCOMPRESSED_BYTES:
                raise GeospatialError("GEOGRAPHY_ARCHIVE_LIMIT")
            for item in members:
                path = PurePosixPath(item.filename)
                if path.is_absolute() or ".." in path.parts or "\\" in item.filename:
                    raise GeospatialError("GEOGRAPHY_ARCHIVE_PATH_INVALID")
            if archive.testzip() is not None:
                raise GeospatialError("GEOGRAPHY_ARCHIVE_CRC_INVALID")
            shp = [item.filename for item in members
                   if PurePosixPath(item.filename).name == source["shapefile"]]
            if len(shp) != 1:
                raise GeospatialError("GEOGRAPHY_SHAPEFILE_MISSING")
            stem = str(PurePosixPath(shp[0]).with_suffix(""))
            required = {stem + ext for ext in (".shp", ".shx", ".dbf", ".prj")}
            available = {item.filename for item in members}
            if not required <= available:
                raise GeospatialError("GEOGRAPHY_SHAPEFILE_INCOMPLETE")
            return {"shapefile_member": shp[0], "archive_bytes": len(content),
                    "uncompressed_bytes": total_size, "member_count": len(members),
                    "sha256": digest(content)}
    except GeospatialError:
        raise
    except (zipfile.BadZipFile, OSError, ValueError):
        raise GeospatialError("GEOGRAPHY_ARCHIVE_INVALID") from None


def _atomic_write(path: Path, content: bytes) -> bool:
    path.parent.mkdir(parents=True, exist_ok=True)
    if path.exists():
        if digest(path.read_bytes()) == digest(content):
            return False
        raise GeospatialError("GEOGRAPHY_CONTENT_ADDRESS_CONFLICT")
    temporary = path.with_name(f".{path.name}.{uuid4().hex}.tmp")
    try:
        with temporary.open("xb") as stream:
            stream.write(content)
            stream.flush()
            os.fsync(stream.fileno())
        try:
            os.link(temporary, path)
            created = True
        except FileExistsError:
            if digest(path.read_bytes()) != digest(content):
                raise GeospatialError("GEOGRAPHY_CONTENT_ADDRESS_CONFLICT")
            created = False
        return created
    finally:
        temporary.unlink(missing_ok=True)


def persist_bronze_archive(root: Path, kind: str, content: bytes,
                           acquired_at: str, headers: dict[str, str] | None = None) -> dict[str, Any]:
    source = _source_for(kind)
    archive_info = validate_source_zip(kind, content)
    sha = archive_info["sha256"]
    folder = root / "snapshots" / "ibge-mmd-2024" / kind / sha
    payload = folder / "payload.zip"
    created = _atomic_write(payload, content)
    manifest = {"source": "IBGE", "product": "Malha Municipal Digital",
                "source_version": SOURCE_VERSION, "resource": kind,
                "source_url": source["url"], "source_page": SOURCE_PAGE,
                "license_reference": LICENSE_URL, "acquired_at": acquired_at,
                "payload_sha256": sha, "payload_bytes": len(content),
                "archive": archive_info, "response_headers": headers or {}}
    manifest_path = folder / "manifest.json"
    encoded = canonical_json(manifest) + b"\n"
    if manifest_path.exists():
        if manifest_path.read_bytes() != encoded:
            # Acquisition time varies; existing same content remains the canonical snapshot.
            previous = json.loads(manifest_path.read_text(encoding="utf-8"))
            if previous.get("payload_sha256") != sha or previous.get("source_url") != source["url"]:
                raise GeospatialError("GEOGRAPHY_MANIFEST_CONFLICT")
            manifest = previous
            created = False
    else:
        _atomic_write(manifest_path, encoded)
    return {"path": str(payload), "manifest_path": str(manifest_path),
            "payload_sha256": sha, "known_content": not created, "manifest": manifest}


def _download(url: str, timeout: float = 60.0) -> tuple[bytes, dict[str, str]]:
    parsed = urlparse(url)
    if parsed.scheme != "https" or parsed.hostname != "geoftp.ibge.gov.br":
        raise GeospatialError("GEOGRAPHY_SOURCE_HOST_INVALID")
    request = Request(url, headers={"User-Agent": "360SUS-geospatial/1"})
    try:
        with urlopen(request, timeout=timeout) as response:
            final = urlparse(response.geturl())
            if final.scheme != "https" or final.hostname != parsed.hostname:
                raise GeospatialError("GEOGRAPHY_REDIRECT_REJECTED")
            body = response.read(MAX_ARCHIVE_BYTES + 1)
            if len(body) > MAX_ARCHIVE_BYTES:
                raise GeospatialError("GEOGRAPHY_ARCHIVE_LIMIT")
            headers = {key.lower(): value for key, value in response.headers.items()
                       if key.lower() in {"content-type", "content-length", "last-modified", "etag"}}
            return body, headers
    except GeospatialError:
        raise
    except (HTTPError, URLError, TimeoutError, OSError):
        raise GeospatialError("GEOGRAPHY_DOWNLOAD_FAILED") from None


def ingest_sources(root: Path, kinds: tuple[str, ...] = ("country", "state", "municipality")) -> list[dict[str, Any]]:
    results = []
    for kind in kinds:
        source = _source_for(kind)
        body, headers = _download(source["url"])
        results.append(persist_bronze_archive(root, kind, body,
            datetime.now(timezone.utc).isoformat(), headers))
    return results


def _geometry_modules():
    try:
        import geopandas as gpd
        from pyproj import Geod, Transformer
        from shapely.geometry import mapping, shape
        from shapely.ops import transform
    except ImportError:
        raise GeospatialError("GEOSPATIAL_EXTRA_REQUIRED") from None
    return gpd, Geod, Transformer, mapping, shape, transform


def _hash_feature(feature: dict[str, Any]) -> str:
    return digest(canonical_json(feature))


def _field(properties: dict[str, Any], field: str):
    if field not in properties:
        raise GeospatialError("GEOGRAPHY_ATTRIBUTE_MISSING")
    return properties[field]


def geometry_quality_status(geometry: Any) -> str | None:
    """Return the explicit quarantine reason for unsupported geometry, if any."""
    if geometry is None or geometry.is_empty or geometry.geom_type not in {"Polygon", "MultiPolygon"}:
        return "GEOMETRY_EMPTY_OR_TYPE_INVALID"
    if not geometry.is_valid:
        return "GEOMETRY_INVALID"
    return None


def _read_shapefile(root: Path, kind: str, archive_path: Path):
    gpd, _, Transformer, mapping, _, transform = _geometry_modules()
    source = _source_for(kind)
    temporary = tempfile.TemporaryDirectory(prefix="sus360-m25-shp-")
    try:
        extract_root = Path(temporary.name).resolve()
        with zipfile.ZipFile(archive_path) as archive:
            for member in archive.infolist():
                dest = (extract_root / member.filename).resolve()
                if extract_root not in dest.parents and dest != extract_root:
                    raise GeospatialError("GEOGRAPHY_ARCHIVE_PATH_INVALID")
            archive.extractall(extract_root)
        shp_path = next(extract_root.rglob(source["shapefile"]), None)
        if shp_path is None:
            raise GeospatialError("GEOGRAPHY_SHAPEFILE_MISSING")
        frame = gpd.read_file(shp_path, engine="pyogrio", encoding="UTF-8")
        if frame.crs is None or frame.crs.to_epsg() != 4674:
            raise GeospatialError("GEOGRAPHY_CRS_UNEXPECTED")
        transformer = Transformer.from_crs("EPSG:4674", "EPSG:4326", always_xy=True)
        items = []
        quarantined = []
        for _, row in frame.iterrows():
            props = {key: value for key, value in row.items() if key != frame.geometry.name}
            geom = row.geometry
            raw = {"properties": props, "geometry": mapping(geom) if geom is not None else None}
            problem = geometry_quality_status(geom)
            if problem is not None:
                quarantined.append({"reason": problem, "feature": raw})
                continue
            geom = transform(transformer.transform, geom)
            if geom.is_empty or not geom.is_valid:
                quarantined.append({"reason": "GEOMETRY_INVALID_AFTER_CRS_TRANSFORM", "feature": raw})
                continue
            if geom.geom_type == "Polygon":
                from shapely.geometry import MultiPolygon
                geom = MultiPolygon([geom])
            items.append({"properties": props, "geometry": mapping(geom)})
        return items, quarantined
    finally:
        temporary.cleanup()


def _normalize_sources(raw: dict[str, list[dict[str, Any]]], source_hashes: dict[str, str]):
    normalized: dict[str, list[dict[str, Any]]] = {kind: [] for kind in SOURCES}
    raw_hashes: dict[str, str] = {}
    for kind, rows in raw.items():
        for item in rows:
            source_props = item["properties"]
            geom = item["geometry"]
            if kind == "country":
                territory_id, name, parent = "BR", "Brasil", None
            elif kind == "state":
                territory_id = normalize_ibge_code(_field(source_props, "CD_UF"), 2)
                name = str(_field(source_props, "NM_UF")).strip()
                parent = "BR"
            else:
                territory_id = normalize_ibge_code(_field(source_props, "CD_MUN"), 7)
                name = str(_field(source_props, "NM_MUN")).strip()
                parent = normalize_ibge_code(_field(source_props, "CD_UF"), 2)
            if not name:
                raise GeospatialError("TERRITORY_NAME_INVALID")
            source_feature = {"properties": source_props, "geometry": geom}
            source_feature_sha = _hash_feature(source_feature)
            feature = {"type": "Feature", "id": territory_id,
                       "properties": {"territory_id": territory_id, "name": name,
                                      "level": kind, "parent_id": parent,
                                      "source_sha256": source_hashes[kind],
                                      "source_feature_sha256": source_feature_sha},
                       "geometry": geom}
            normalized[kind].append(feature)
            raw_hashes[f"{kind}:{territory_id}"] = source_feature_sha
    for kind, rows in normalized.items():
        validate_hierarchy(rows if kind == "country" else rows + normalized["country"] + normalized["state"]
                           if kind == "municipality" else rows + normalized["country"])
    states = {row["properties"]["territory_id"] for row in normalized["state"]}
    for feature in normalized["municipality"]:
        if feature["properties"]["parent_id"] not in states:
            raise GeospatialError("MUNICIPALITY_PARENT_NOT_FOUND")
    # Validate globally so IDs cannot collide across levels.
    validate_hierarchy(normalized["country"] + normalized["state"] + normalized["municipality"])
    return normalized, raw_hashes


def _vertex_count(geometry: Any) -> int:
    if geometry.geom_type == "Polygon":
        rings = [geometry.exterior, *geometry.interiors]
        return sum(len(ring.coords) for ring in rings)
    if geometry.geom_type == "MultiPolygon":
        return sum(_vertex_count(part) for part in geometry.geoms)
    return 0


def _as_multipolygon(geometry: Any):
    """Normalize polygon type only; preserve every coordinate and multipart part."""
    if geometry.geom_type == "MultiPolygon":
        return geometry
    if geometry.geom_type == "Polygon":
        from shapely.geometry import MultiPolygon
        return MultiPolygon([geometry])
    raise GeospatialError("SIMPLIFIED_GEOMETRY_INVALID")


def _simplify_features(features: list[dict[str, Any]], tolerance: float):
    _, _, Transformer, mapping, shape, transform = _geometry_modules()
    to_web = Transformer.from_crs("EPSG:4326", "EPSG:3857", always_xy=True)
    to_geo = Transformer.from_crs("EPSG:3857", "EPSG:4326", always_xy=True)
    output = []
    source_vertices = simplified_vertices = 0
    for feature in features:
        geom = _as_multipolygon(shape(feature["geometry"]))
        source_vertices += _vertex_count(geom)
        projected = transform(to_web.transform, geom)
        simplified = projected.simplify(tolerance, preserve_topology=True)
        simplified = transform(to_geo.transform, simplified)
        if simplified.is_empty or not simplified.is_valid:
            raise GeospatialError("SIMPLIFIED_GEOMETRY_INVALID")
        simplified = _as_multipolygon(simplified)
        simplified_vertices += _vertex_count(simplified)
        output.append({**feature, "geometry": mapping(simplified)})
    return output, source_vertices, simplified_vertices


def _area_m2(geom: Any, geod: Any) -> float:
    area, _ = geod.geometry_area_perimeter(geom)
    return abs(area)


def _shared_border_metrics(original: list[dict[str, Any]], simplified: list[dict[str, Any]]) -> dict[str, Any]:
    """Measure drift on original touching pairs without changing shared borders silently."""
    try:
        from shapely.geometry import shape
        from shapely.strtree import STRtree
    except ImportError:
        raise GeospatialError("GEOSPATIAL_EXTRA_REQUIRED") from None
    originals = [shape(item["geometry"]) for item in original]
    simplified_by_id = {item["id"]: shape(item["geometry"]) for item in simplified}
    tree = STRtree(originals)
    pairs = set()
    max_drift = 0.0
    for index, left in enumerate(originals):
        for candidate in tree.query(left):
            other = int(candidate)
            if other <= index:
                continue
            right = originals[other]
            if not left.intersects(right):
                continue
            shared = left.boundary.intersection(right.boundary)
            if shared.is_empty or shared.length == 0:
                continue
            left_id = original[index]["id"]
            right_id = original[other]["id"]
            simplified_shared = simplified_by_id[left_id].boundary.intersection(
                simplified_by_id[right_id].boundary)
            drift = shared.hausdorff_distance(simplified_shared) if not simplified_shared.is_empty else float("inf")
            max_drift = max(max_drift, drift)
            pairs.add((left_id, right_id))
    return {"shared_border_pair_count": len(pairs),
            "max_shared_border_drift_degrees": None if max_drift == float("inf") else round(max_drift, 10),
            "shared_border_missing_after_simplification": max_drift == float("inf")}


def _write_artifact(folder: Path, relative: str, original_features: list[dict[str, Any]],
                    features: list[dict[str, Any]],
                    source_vertices: int, simplified_vertices: int, processing_seconds: float):
    _, Geod, _, _, shape, _ = _geometry_modules()
    public_features = [{"type": "Feature", "id": item["id"],
                        "properties": {"territory_id": item["properties"]["territory_id"],
                                       "level": item["properties"]["level"],
                                       "parent_id": item["properties"]["parent_id"],
                                       "name": item["properties"]["name"]},
                        "geometry": item["geometry"]} for item in features]
    body = canonical_json({"type": "FeatureCollection", "features": public_features}) + b"\n"
    path = folder / relative
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(body)
    geod = Geod(ellps="GRS80")
    source_area = sum(_area_m2(shape(item["geometry"]), geod) for item in original_features)
    output_area = sum(_area_m2(shape(item["geometry"]), geod) for item in features)
    area_distortion = abs(output_area - source_area) / source_area if source_area else 0.0
    border = _shared_border_metrics(original_features, features)
    return {"path": relative, "sha256": digest(body), "bytes": len(body),
            "gzip_bytes": len(gzip.compress(body, compresslevel=9)),
            "feature_count": len(features), "source_vertex_count": source_vertices,
            "output_vertex_count": simplified_vertices,
            "vertex_reduction_fraction": (1 - simplified_vertices / source_vertices) if source_vertices else 0,
            "processing_seconds": round(processing_seconds, 6),
            "output_geometries_valid": True, "source_area_m2": round(source_area, 3),
            "output_area_m2": round(output_area, 3),
            "relative_area_distortion": round(area_distortion, 10), **border}


def _expected_candidate_paths(quarantine_count: int) -> set[str]:
    paths = {f"features/{kind}.geojson" for kind in SOURCES}
    paths.update(f"artifacts/state/BR/{lod}.geojson" for lod in SIMPLIFICATION_METRES)
    paths.update(f"artifacts/municipality/{state}/{lod}.geojson"
                 for state in STATE_CODES for lod in SIMPLIFICATION_METRES)
    if quarantine_count:
        paths.add("quarantine/invalid.geojson")
    return paths


def _geometry_fingerprint(geometry: dict[str, Any]) -> str:
    """Hash polygon coordinates at the same 1e-9 degree precision served by PostGIS."""
    from decimal import Decimal, ROUND_HALF_EVEN

    def coordinate_value(value):
        if isinstance(value, list):
            return [coordinate_value(item) for item in value]
        rounded = Decimal(str(value)).quantize(Decimal("0.000000001"), rounding=ROUND_HALF_EVEN)
        return format(rounded, ".9f")

    stable = {"type": geometry["type"], "coordinates": coordinate_value(geometry["coordinates"])}
    return digest(canonical_json(stable))


def _candidate_territory_records(folder: Path) -> list[dict[str, Any]]:
    original: dict[str, dict[str, Any]] = {}
    simplified: dict[tuple[str, str], dict[str, Any]] = {}
    for kind in SOURCES:
        payload = json.loads((folder / f"features/{kind}.geojson").read_text(encoding="utf-8"))
        for feature in payload["features"]:
            if not isinstance(feature.get("geometry"), dict) or feature["geometry"].get("type") != "MultiPolygon":
                raise GeospatialError("GEOGRAPHY_CANDIDATE_GEOMETRY_TYPE_MISMATCH")
            original[feature["id"]] = feature
    for kind in ("state", "municipality"):
        scopes = ("BR",) if kind == "state" else tuple(sorted(STATE_CODES))
        for scope in scopes:
            for lod in SIMPLIFICATION_METRES:
                payload = json.loads((folder / f"artifacts/{kind}/{scope}/{lod}.geojson").read_text(encoding="utf-8"))
                artifact_features = payload.get("features")
                if payload.get("type") != "FeatureCollection" or not isinstance(artifact_features, list):
                    raise GeospatialError("GEOGRAPHY_CANDIDATE_ARTIFACT_INVALID")
                expected_ids = {territory_id for territory_id, item in original.items()
                                if item["properties"]["level"] == kind
                                and (kind == "state" or item["properties"]["parent_id"] == scope)}
                artifact_ids = [feature.get("id") for feature in artifact_features]
                if len(artifact_ids) != len(set(artifact_ids)) or set(artifact_ids) != expected_ids:
                    raise GeospatialError("GEOGRAPHY_CANDIDATE_ARTIFACT_INVENTORY_INVALID")
                for feature in artifact_features:
                    source_props = original[feature["id"]]["properties"]
                    expected_props = {"territory_id": feature["id"], "level": kind,
                                      "parent_id": source_props["parent_id"], "name": source_props["name"]}
                    if feature.get("properties") != expected_props or not isinstance(feature.get("geometry"), dict):
                        raise GeospatialError("GEOGRAPHY_CANDIDATE_ARTIFACT_IDENTITY_INVALID")
                    if feature["geometry"].get("type") != original[feature["id"]]["geometry"].get("type"):
                        raise GeospatialError("GEOGRAPHY_CANDIDATE_GEOMETRY_TYPE_MISMATCH")
                    simplified[(lod, feature["id"])] = feature["geometry"]
    records = []
    for territory_id, feature in sorted(original.items()):
        props = feature["properties"]
        geometries = {"original": feature["geometry"]}
        for lod in SIMPLIFICATION_METRES:
            geometries[lod] = (feature["geometry"] if props["level"] == "country"
                               else simplified[(lod, territory_id)])
        records.append({"territory_id": territory_id, "territory_level": props["level"],
                        "parent_id": props["parent_id"], "territory_name": props["name"],
                        "source_sha256": props["source_sha256"],
                        "feature_sha256": props["source_feature_sha256"],
                        "geometry_sha256": {lod: _geometry_fingerprint(geometry)
                                            for lod, geometry in geometries.items()}})
    return records


def _assert_db_rows_match(rows, expected_records: list[dict[str, Any]], geo_version: str,
                          error_code: str) -> None:
    expected = {record["territory_id"]: record for record in expected_records}
    found: dict[str, dict[str, Any]] = {}
    for row in rows:
        (row_version, territory_id, level, parent_id, name, source_sha, feature_sha,
         *geojson_by_lod) = row
        if territory_id in found:
            raise GeospatialError(f"{error_code}: territory={territory_id} field=territory "
                                  "expected=unique actual=duplicate")
        if row_version != geo_version:
            raise GeospatialError(f"{error_code}: territory={territory_id} field=geo_version "
                                  f"expected={geo_version!r} actual={row_version!r}")
        try:
            hashes = {lod: _geometry_fingerprint(json.loads(raw) if isinstance(raw, str) else raw)
                      for lod, raw in zip(("original", "low", "medium", "high"), geojson_by_lod)}
        except (TypeError, ValueError, KeyError) as exc:
            raise GeospatialError(f"{error_code}: territory={territory_id} field=geometry "
                                  f"lod=unknown fingerprint=unavailable reason={type(exc).__name__}") from None
        found[territory_id] = {"territory_id": territory_id, "territory_level": level,
                               "parent_id": parent_id, "territory_name": name,
                               "source_sha256": source_sha, "feature_sha256": feature_sha,
                               "geometry_sha256": hashes}
    for territory_id in sorted(expected.keys() | found.keys()):
        if territory_id not in expected:
            raise GeospatialError(f"{error_code}: territory={territory_id} field=territory "
                                  "expected=missing actual=unexpected")
        if territory_id not in found:
            raise GeospatialError(f"{error_code}: territory={territory_id} field=territory "
                                  "expected=present actual=missing")
        expected_record, found_record = expected[territory_id], found[territory_id]
        for field in ("territory_level", "parent_id", "territory_name", "source_sha256", "feature_sha256"):
            if expected_record[field] != found_record[field]:
                raise GeospatialError(f"{error_code}: territory={territory_id} field={field} "
                                      f"expected={expected_record[field]!r} actual={found_record[field]!r}")
        for lod in ("original", "low", "medium", "high"):
            expected_fp = expected_record["geometry_sha256"].get(lod)
            actual_fp = found_record["geometry_sha256"].get(lod)
            if expected_fp != actual_fp:
                raise GeospatialError(f"{error_code}: territory={territory_id} field=geometry "
                                      f"lod={lod} expected_fingerprint={expected_fp} "
                                      f"actual_fingerprint={actual_fp}")


def _assert_saved_candidate_matches(saved, manifest: dict[str, Any], manifest_sha: str) -> None:
    if (saved is None or saved[0] != manifest["geo_version"]
            or saved[1] != manifest["source_version"] or saved[2] != manifest_sha
            or canonical_json(saved[3]) != canonical_json(manifest)
            or saved[4] != len(manifest["territory_records"])):
        raise GeospatialError("GEOGRAPHY_CANDIDATE_CONFLICT")


def _validate_candidate_manifest(manifest: dict[str, Any], error_code: str) -> dict[str, Any]:
    try:
        identity = manifest["identity"]
        candidate_id = digest(canonical_json(identity))
        geo_version = f"{GEO_VERSION_PREFIX}-{candidate_id[:16]}"
        if (manifest.get("candidate_id") != candidate_id
                or manifest.get("geo_version") != geo_version
                or manifest.get("source_version") != SOURCE_VERSION
                or identity.get("source_version") != SOURCE_VERSION
                or identity.get("processing_version") != PROCESSING_VERSION
                or identity.get("expected_feature_counts") != EXPECTED_COUNTS):
            raise GeospatialError(error_code)
        files = manifest["files"]
        if files != identity.get("output_files"):
            raise GeospatialError(error_code)
        quarantined_by_kind = identity["quarantined_by_kind"]
        feature_counts = identity["feature_counts"]
        quarantine_count = identity["quarantined_count"]
        if (manifest.get("quarantined_by_kind") != quarantined_by_kind
                or manifest.get("quarantined_count") != quarantine_count
                or manifest.get("feature_counts") != feature_counts
                or manifest.get("expected_feature_counts") != EXPECTED_COUNTS
                or manifest.get("invalid_policy") != identity.get("invalid_policy")
                or set(files) != _expected_candidate_paths(quarantine_count)
                or set(quarantined_by_kind) != set(SOURCES)
                or set(feature_counts) != set(SOURCES)
                or any(not isinstance(files[path], str) or not re.fullmatch(r"[0-9a-f]{64}", files[path])
                       for path in files)):
            raise GeospatialError(error_code)
        if (not isinstance(quarantine_count, int) or quarantine_count < 0
                or sum(quarantined_by_kind.values()) != quarantine_count
                or any(not isinstance(feature_counts[kind], int)
                       or feature_counts[kind] < 0 or not isinstance(quarantined_by_kind[kind], int)
                       or quarantined_by_kind[kind] < 0
                       or feature_counts[kind] + quarantined_by_kind[kind] != EXPECTED_COUNTS[kind]
                       for kind in SOURCES)):
            raise GeospatialError(error_code)
        records = manifest["territory_records"]
        if (not isinstance(records, list)
                or digest(canonical_json(records)) != identity.get("territory_records_sha256")
                or len(records) != sum(feature_counts.values())):
            raise GeospatialError(error_code)
        source_hashes = identity["source_hashes"]
        feature_hashes = identity["feature_hashes"]
        if (set(source_hashes) != set(SOURCES)
                or any(not re.fullmatch(r"[0-9a-f]{64}", value) for value in source_hashes.values())
                or len(feature_hashes) != len(records)
                or any(not re.fullmatch(r"[0-9a-f]{64}", value) for value in feature_hashes.values())):
            raise GeospatialError(error_code)
        if len({record["territory_id"] for record in records}) != len(records):
            raise GeospatialError(error_code)
        hierarchy = []
        for record in records:
            level = record["territory_level"]
            territory_id = record["territory_id"]
            if (record["source_sha256"] != identity["source_hashes"][level]
                    or record["feature_sha256"] != identity["feature_hashes"][f"{level}:{territory_id}"]
                    or set(record["geometry_sha256"]) != {"original", *SIMPLIFICATION_METRES}
                    or any(not re.fullmatch(r"[0-9a-f]{64}", value)
                           for value in record["geometry_sha256"].values())):
                raise GeospatialError(error_code)
            hierarchy.append({"id": territory_id,
                              "properties": {"territory_id": territory_id, "level": level,
                                             "parent_id": record["parent_id"]}})
        validate_hierarchy(hierarchy)
        level_counts = {level: sum(record["territory_level"] == level for record in records)
                        for level in SOURCES}
        if level_counts != feature_counts:
            raise GeospatialError(error_code)
        return identity
    except GeospatialError:
        raise
    except (KeyError, TypeError, ValueError):
        raise GeospatialError(error_code) from None


def build_candidate(bronze_root: Path, output_root: Path, *, invalid_policy: str = "reject") -> dict[str, Any]:
    if invalid_policy not in {"reject", "quarantine"}:
        raise GeospatialError("INVALID_GEOMETRY_POLICY")
    raw: dict[str, list[dict[str, Any]]] = {}
    quarantined: list[dict[str, Any]] = []
    source_hashes: dict[str, str] = {}
    source_manifests: dict[str, dict[str, Any]] = {}
    for kind, source in SOURCES.items():
        folder = bronze_root / "snapshots" / "ibge-mmd-2024" / kind
        manifests = list(folder.glob("*/manifest.json")) if folder.exists() else []
        valid = []
        for manifest_path in manifests:
            manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
            payload = manifest_path.parent / "payload.zip"
            if manifest.get("source_url") == source["url"] and digest(payload.read_bytes()) == manifest.get("payload_sha256"):
                valid.append((manifest, payload))
        if len(valid) != 1:
            raise GeospatialError("GEOGRAPHY_BRONZE_SNAPSHOT_AMBIGUOUS")
        manifest, payload = valid[0]
        raw[kind], rejected = _read_shapefile(bronze_root, kind, payload)
        source_hashes[kind] = manifest["payload_sha256"]
        source_manifests[kind] = manifest
        quarantined.extend({"source_kind": kind, **item} for item in rejected)
    if quarantined and invalid_policy == "reject":
        raise GeospatialError("GEOMETRY_INVALID_REVIEW_REQUIRED")
    quarantine_counts = {kind: sum(item["source_kind"] == kind for item in quarantined)
                         for kind in SOURCES}
    for kind in SOURCES:
        if len(raw[kind]) + quarantine_counts[kind] != EXPECTED_COUNTS[kind]:
            raise GeospatialError("GEOGRAPHY_FEATURE_COUNT_INVALID")
    normalized, feature_hashes = _normalize_sources(raw, source_hashes)
    feature_counts = {kind: len(rows) for kind, rows in normalized.items()}
    base_identity = {"source_version": SOURCE_VERSION, "source_hashes": source_hashes,
                     "feature_hashes": feature_hashes, "processing_version": PROCESSING_VERSION,
                     "invalid_policy": invalid_policy, "quarantined_count": len(quarantined),
                     "quarantined_by_kind": quarantine_counts, "feature_counts": feature_counts,
                     "expected_feature_counts": EXPECTED_COUNTS}
    output_root.mkdir(parents=True, exist_ok=True)
    temp = output_root / f".geography.{uuid4().hex}.tmp"
    temp.mkdir()
    try:
        artifact_metrics = []
        for kind, features in normalized.items():
            path = f"features/{kind}.geojson"
            encoded = canonical_json({"type": "FeatureCollection", "features": features}) + b"\n"
            (temp / path).parent.mkdir(parents=True, exist_ok=True)
            (temp / path).write_bytes(encoded)
        if quarantined:
            encoded = canonical_json({"type": "FeatureCollection", "features": quarantined}) + b"\n"
            (temp / "quarantine/invalid.geojson").parent.mkdir(parents=True, exist_ok=True)
            (temp / "quarantine/invalid.geojson").write_bytes(encoded)
        # Fixed delivery shapes: country, 27 UF outlines, and municipal features by UF.
        for kind in ("state", "municipality"):
            features = normalized[kind]
            groups = {"BR": features} if kind == "state" else {
                state: [feature for feature in features if feature["properties"]["parent_id"] == state]
                for state in sorted(STATE_CODES)}
            for scope, group in groups.items():
                original_vertices = sum(_vertex_count(_geometry_modules()[4](item["geometry"])) for item in group)
                for lod, tolerance in SIMPLIFICATION_METRES.items():
                    started = perf_counter()
                    simplified, source_vertices, output_vertices = _simplify_features(group, tolerance)
                    elapsed = perf_counter() - started
                    relative = f"artifacts/{kind}/{scope}/{lod}.geojson"
                    metric = _write_artifact(temp, relative, group, simplified, source_vertices,
                                             output_vertices, elapsed)
                    metric.update({"level": kind, "scope": scope, "simplification": lod,
                                   "tolerance_metres_web_mercator": tolerance})
                    artifact_metrics.append(metric)
        files = {str(path.relative_to(temp)): digest(path.read_bytes())
                 for path in sorted(temp.rglob("*.geojson"))}
        territory_records = _candidate_territory_records(temp)
        identity = {**base_identity, "output_files": files,
                    "territory_records_sha256": digest(canonical_json(territory_records))}
        candidate_id = digest(canonical_json(identity))
        geo_version = f"{GEO_VERSION_PREFIX}-{candidate_id[:16]}"
        manifest = {"candidate_id": candidate_id, "geo_version": geo_version,
                    "source_version": SOURCE_VERSION, "identity": identity,
                    "source_page": SOURCE_PAGE, "license_reference": LICENSE_URL,
                    "attribution": "Fonte: Instituto Brasileiro de Geografia e Estatística (IBGE), Malha Municipal Digital 2024.",
                    "source_manifests": source_manifests,
                    "feature_counts": feature_counts,
                    "expected_feature_counts": EXPECTED_COUNTS,
                    "quarantined_by_kind": quarantine_counts,
                    "quarantined_count": len(quarantined), "invalid_policy": invalid_policy,
                    "source_crs": "EPSG:4674", "output_crs": "EPSG:4326",
                    "processing_version": PROCESSING_VERSION,
                    "files": files, "territory_records": territory_records,
                    "artifact_metrics": artifact_metrics,
                    "created_at": datetime.now(timezone.utc).isoformat()}
        manifest_bytes = canonical_json(manifest) + b"\n"
        (temp / "manifest.json").write_bytes(manifest_bytes)
        target = output_root / candidate_id
        if target.exists():
            existing = verify_candidate(target)
            shutil.rmtree(temp, ignore_errors=True)
            if existing["identity"] != identity:
                raise GeospatialError("GEOGRAPHY_CANDIDATE_CONFLICT")
            return existing
        try:
            os.replace(temp, target)
        except OSError:
            if not target.exists():
                raise
            existing = verify_candidate(target)
            shutil.rmtree(temp, ignore_errors=True)
            if existing["identity"] != identity:
                raise GeospatialError("GEOGRAPHY_CANDIDATE_CONFLICT") from None
            return existing
        return manifest
    except Exception:
        shutil.rmtree(temp, ignore_errors=True)
        raise


def verify_candidate(folder: Path) -> dict[str, Any]:
    try:
        raw_manifest = (folder / "manifest.json").read_bytes()
        manifest = json.loads(raw_manifest)
        if raw_manifest != canonical_json(manifest) + b"\n":
            raise GeospatialError("GEOGRAPHY_MANIFEST_NONCANONICAL")
        identity = _validate_candidate_manifest(manifest, "GEOGRAPHY_CANDIDATE_IDENTITY_INVALID")
        candidate_id = digest(canonical_json(identity))
        if candidate_id != manifest["candidate_id"] or folder.name != candidate_id:
            raise GeospatialError("GEOGRAPHY_CANDIDATE_IDENTITY_INVALID")
        geo_version = f"{GEO_VERSION_PREFIX}-{candidate_id[:16]}"
        if manifest.get("geo_version") != geo_version:
            raise GeospatialError("GEOGRAPHY_VERSION_IDENTITY_INVALID")
        if (identity.get("source_version") != SOURCE_VERSION
                or identity.get("processing_version") != PROCESSING_VERSION
                or identity.get("expected_feature_counts") != EXPECTED_COUNTS):
            raise GeospatialError("GEOGRAPHY_CANDIDATE_IDENTITY_INVALID")
        if (manifest.get("source_version") != identity.get("source_version")
                or manifest.get("feature_counts") != identity.get("feature_counts")
                or manifest.get("expected_feature_counts") != identity.get("expected_feature_counts")
                or manifest.get("quarantined_count") != identity.get("quarantined_count")
                or manifest.get("quarantined_by_kind") != identity.get("quarantined_by_kind")
                or manifest.get("invalid_policy") != identity.get("invalid_policy")):
            raise GeospatialError("GEOGRAPHY_CANDIDATE_METADATA_MISMATCH")
        files = manifest.get("files")
        if not isinstance(files, dict) or files != identity.get("output_files"):
            raise GeospatialError("GEOGRAPHY_CANDIDATE_INVENTORY_INVALID")
        if set(files) != _expected_candidate_paths(identity.get("quarantined_count", -1)):
            raise GeospatialError("GEOGRAPHY_CANDIDATE_INVENTORY_INVALID")
        for relative, expected in files.items():
            path = (folder / relative).resolve()
            if (folder.resolve() not in path.parents or not re.fullmatch(r"[0-9a-f]{64}", expected)
                    or digest(path.read_bytes()) != expected):
                raise GeospatialError("GEOGRAPHY_CANDIDATE_CHECKSUM_INVALID")
        feature_counts = identity.get("feature_counts", {})
        quarantined_by_kind = identity.get("quarantined_by_kind", {})
        if (set(feature_counts) != set(SOURCES) or set(quarantined_by_kind) != set(SOURCES)
                or any(not isinstance(feature_counts.get(k), int) or not isinstance(quarantined_by_kind.get(k), int)
                       or feature_counts[k] < 0 or quarantined_by_kind[k] < 0
                       or feature_counts[k] + quarantined_by_kind[k] != v
                       for k, v in EXPECTED_COUNTS.items())):
            raise GeospatialError("GEOGRAPHY_FEATURE_COUNT_INVALID")
        if (sum(quarantined_by_kind.values()) != identity.get("quarantined_count")
                or identity.get("invalid_policy") not in {"reject", "quarantine"}
                or (identity.get("quarantined_count") and identity.get("invalid_policy") != "quarantine")):
            raise GeospatialError("GEOGRAPHY_CANDIDATE_METADATA_MISMATCH")
        for kind in SOURCES:
            collection = json.loads((folder / f"features/{kind}.geojson").read_text(encoding="utf-8"))
            rows = collection.get("features")
            if collection.get("type") != "FeatureCollection" or not isinstance(rows, list):
                raise GeospatialError("GEOGRAPHY_CANDIDATE_FEATURES_INVALID")
            if len(rows) != feature_counts[kind]:
                raise GeospatialError("GEOGRAPHY_FEATURE_COUNT_INVALID")
        original_collection = [json.loads((folder / f"features/{kind}.geojson").read_text(encoding="utf-8"))["features"]
                               for kind in SOURCES]
        originals = [feature for rows in original_collection for feature in rows]
        validate_hierarchy(originals)
        expected_hashes = identity.get("feature_hashes", {})
        for feature in originals:
            props = feature["properties"]
            kind = props["level"]
            territory_id = props["territory_id"]
            if (feature.get("id") != territory_id or "geo_version" in props
                    or props.get("source_sha256") != identity["source_hashes"].get(kind)
                    or props.get("source_feature_sha256") != expected_hashes.get(f"{kind}:{territory_id}")):
                raise GeospatialError("GEOGRAPHY_CANDIDATE_FEATURE_IDENTITY_INVALID")
        if set(expected_hashes) != {f"{item['properties']['level']}:{item['id']}" for item in originals}:
            raise GeospatialError("GEOGRAPHY_CANDIDATE_FEATURE_IDENTITY_INVALID")
        if identity["quarantined_count"]:
            quarantine = json.loads((folder / "quarantine/invalid.geojson").read_text(encoding="utf-8"))
            if (quarantine.get("type") != "FeatureCollection"
                    or len(quarantine.get("features", [])) != identity["quarantined_count"]):
                raise GeospatialError("GEOGRAPHY_CANDIDATE_QUARANTINE_INVALID")
        expected_records = _candidate_territory_records(folder)
        if manifest.get("territory_records") != expected_records:
            raise GeospatialError("GEOGRAPHY_CANDIDATE_RECORDS_MISMATCH")
        return manifest
    except GeospatialError:
        raise
    except (OSError, ValueError, KeyError, TypeError):
        raise GeospatialError("GEOGRAPHY_CANDIDATE_INVALID") from None


def load_candidate(dsn: str, folder: Path) -> str:
    """Load a verified Silver candidate into private PostGIS staging only."""
    try:
        import psycopg
        from psycopg.types.json import Jsonb
    except ImportError:
        raise GeospatialError("POSTGRES_DEPENDENCY_REQUIRED") from None
    manifest = verify_candidate(folder)
    if manifest["quarantined_count"]:
        raise GeospatialError("GEOMETRY_QUARANTINE_BLOCKS_APPROVAL")
    simplified_by_kind: dict[str, dict[str, dict[str, dict[str, Any]]]] = {
        "state": {lod: {} for lod in SIMPLIFICATION_METRES},
        "municipality": {lod: {} for lod in SIMPLIFICATION_METRES},
    }
    for kind in ("state", "municipality"):
        scopes = ["BR"] if kind == "state" else sorted(STATE_CODES)
        for scope in scopes:
            for lod in SIMPLIFICATION_METRES:
                path = folder / f"artifacts/{kind}/{scope}/{lod}.geojson"
                collection = json.loads(path.read_text(encoding="utf-8"))
                for feature in collection["features"]:
                    simplified_by_kind[kind][lod][feature["id"]] = feature["geometry"]
    with psycopg.connect(dsn) as conn:
        with conn.transaction():
            conn.execute("SET LOCAL ROLE sus360_geo_loader")
            manifest_sha = digest((folder / "manifest.json").read_bytes())
            conn.execute("""INSERT INTO internal_metadata.geo_candidates
                (candidate_id,geo_version,source_version,manifest_sha256,manifest,feature_count)
                VALUES (%s,%s,%s,%s,%s,%s) ON CONFLICT(candidate_id) DO NOTHING""",
                (manifest["candidate_id"], manifest["geo_version"], manifest["source_version"],
                 manifest_sha, Jsonb(manifest),
                 sum(manifest["feature_counts"].values())))
            saved = conn.execute("""SELECT geo_version,source_version,manifest_sha256,manifest,feature_count
                FROM internal_metadata.geo_candidates WHERE candidate_id=%s""",
                (manifest["candidate_id"],)).fetchone()
            _assert_saved_candidate_matches(saved, manifest, manifest_sha)
            for kind in ("country", "state", "municipality"):
                collection = json.loads((folder / f"features/{kind}.geojson").read_text(encoding="utf-8"))
                for feature in collection["features"]:
                    props = feature["properties"]
                    geom_json = canonical_json(feature["geometry"]).decode("utf-8")
                    if kind == "country":
                        simplified = (geom_json, geom_json, geom_json)
                    else:
                        simplified = tuple(canonical_json(
                            simplified_by_kind[kind][lod][props["territory_id"]]).decode("utf-8")
                            for lod in ("low", "medium", "high"))
                    conn.execute("""INSERT INTO internal_metadata.geo_candidate_geometries
                        (candidate_id,geo_version,territory_id,territory_level,parent_id,territory_name,
                         source_sha256,feature_sha256,geom,geom_low,geom_medium,geom_high)
                        VALUES (%s,%s,%s,%s,%s,%s,%s,%s,
                            ST_Multi(ST_SetSRID(ST_GeomFromGeoJSON(%s),4326)),
                            ST_Multi(ST_SetSRID(ST_GeomFromGeoJSON(%s),4326)),
                            ST_Multi(ST_SetSRID(ST_GeomFromGeoJSON(%s),4326)),
                            ST_Multi(ST_SetSRID(ST_GeomFromGeoJSON(%s),4326)))
                        ON CONFLICT(candidate_id,territory_id) DO NOTHING""",
                        (manifest["candidate_id"], manifest["geo_version"], props["territory_id"],
                         props["level"], props["parent_id"], props["name"], props["source_sha256"],
                         props["source_feature_sha256"], geom_json, *simplified))
            rows = conn.execute("""SELECT geo_version,territory_id,territory_level,parent_id,territory_name,
                source_sha256,feature_sha256,ST_AsGeoJSON(geom,9,0),ST_AsGeoJSON(geom_low,9,0),
                ST_AsGeoJSON(geom_medium,9,0),ST_AsGeoJSON(geom_high,9,0)
                FROM internal_metadata.geo_candidate_geometries WHERE candidate_id=%s
                ORDER BY territory_id""", (manifest["candidate_id"],)).fetchall()
            _assert_db_rows_match(rows, manifest["territory_records"], manifest["geo_version"],
                                  "GEOGRAPHY_CANDIDATE_CONFLICT")
    return manifest["candidate_id"]


def approve_candidate(dsn: str, candidate_id: str, evidence: str, approver: str) -> dict[str, Any]:
    """Explicitly publish a complete, checksum-verified candidate in one transaction."""
    if not re.fullmatch(r"[0-9a-f]{64}", candidate_id):
        raise GeospatialError("GEOGRAPHY_CANDIDATE_ID_INVALID")
    if not isinstance(evidence, str) or len(evidence.strip()) < 20:
        raise GeospatialError("GEOGRAPHY_APPROVAL_EVIDENCE_REQUIRED")
    if not isinstance(approver, str) or not approver.strip():
        raise GeospatialError("GEOGRAPHY_APPROVER_REQUIRED")
    try:
        import psycopg
        from psycopg.types.json import Jsonb
    except ImportError:
        raise GeospatialError("POSTGRES_DEPENDENCY_REQUIRED") from None
    with psycopg.connect(dsn) as conn:
        with conn.transaction():
            conn.execute("SET LOCAL ROLE sus360_geo_approver")
            row = conn.execute("""SELECT geo_version,source_version,manifest_sha256,manifest,feature_count,status
                FROM internal_metadata.geo_candidates WHERE candidate_id=%s FOR UPDATE""", (candidate_id,)).fetchone()
            if row is None:
                raise GeospatialError("GEOGRAPHY_CANDIDATE_NOT_FOUND")
            geo_version, source_version, manifest_sha, manifest, expected, status = row
            if status == "rejected":
                raise GeospatialError("GEOGRAPHY_CANDIDATE_REJECTED")
            if digest(canonical_json(manifest) + b"\n") != manifest_sha:
                raise GeospatialError("GEOGRAPHY_MANIFEST_CHECKSUM_INVALID")
            _validate_candidate_manifest(manifest, "GEOGRAPHY_CANDIDATE_INTEGRITY_FAILED")
            if (manifest["candidate_id"] != candidate_id or manifest["geo_version"] != geo_version
                    or manifest["source_version"] != source_version
                    or len(manifest["territory_records"]) != expected):
                raise GeospatialError("GEOGRAPHY_CANDIDATE_INTEGRITY_FAILED")
            if manifest.get("quarantined_count", 0) != 0:
                raise GeospatialError("GEOMETRY_QUARANTINE_BLOCKS_APPROVAL")
            candidate_rows = conn.execute("""SELECT geo_version,territory_id,territory_level,parent_id,
                territory_name,source_sha256,feature_sha256,ST_AsGeoJSON(geom,9,0),
                ST_AsGeoJSON(geom_low,9,0),ST_AsGeoJSON(geom_medium,9,0),ST_AsGeoJSON(geom_high,9,0)
                FROM internal_metadata.geo_candidate_geometries WHERE candidate_id=%s
                ORDER BY territory_id""", (candidate_id,)).fetchall()
            _assert_db_rows_match(candidate_rows, manifest["territory_records"], geo_version,
                                  "GEOGRAPHY_CANDIDATE_INTEGRITY_FAILED")
            conn.execute("""INSERT INTO serving.geography_versions
                (geo_version,candidate_id,source_version,manifest_sha256,attribution,license_uri,
                 approval_evidence,approver,approved_at,feature_count)
                VALUES (%s,%s,%s,%s,%s,%s,%s,%s,now(),%s)
                ON CONFLICT(geo_version) DO NOTHING""",
                (geo_version,candidate_id,source_version,manifest_sha,
                 manifest["attribution"],LICENSE_URL,evidence.strip(),approver.strip(),expected))
            public_version = conn.execute("""SELECT candidate_id,manifest_sha256,source_version,feature_count
                FROM serving.geography_versions WHERE geo_version=%s""", (geo_version,)).fetchone()
            if public_version != (candidate_id, manifest_sha, source_version, expected):
                raise GeospatialError("GEOGRAPHY_PUBLICATION_CONFLICT")
            conn.execute("""INSERT INTO serving.territory_geometries
                (geo_version,territory_id,territory_level,parent_id,territory_name,source_sha256,
                 feature_sha256,geom,geom_low,geom_medium,geom_high)
                SELECT geo_version,territory_id,territory_level,parent_id,territory_name,source_sha256,
                       feature_sha256,geom,geom_low,geom_medium,geom_high
                FROM internal_metadata.geo_candidate_geometries WHERE candidate_id=%s
                ON CONFLICT(geo_version,territory_id) DO NOTHING""", (candidate_id,))
            public_rows = conn.execute("""SELECT geo_version,territory_id,territory_level,parent_id,
                territory_name,source_sha256,feature_sha256,ST_AsGeoJSON(geom,9,0),
                ST_AsGeoJSON(geom_low,9,0),ST_AsGeoJSON(geom_medium,9,0),ST_AsGeoJSON(geom_high,9,0)
                FROM serving.territory_geometries WHERE geo_version=%s ORDER BY territory_id""",
                (geo_version,)).fetchall()
            _assert_db_rows_match(public_rows, manifest["territory_records"], geo_version,
                                  "GEOGRAPHY_PUBLICATION_CONFLICT")
            count = len(public_rows)
            if count != expected:
                raise GeospatialError("GEOGRAPHY_PUBLICATION_COUNT_MISMATCH")
            conn.execute("""UPDATE internal_metadata.geo_candidates
                SET status='approved',approved_at=now(),approval_evidence=%s,approver=%s
                WHERE candidate_id=%s AND status='candidate'""",
                (evidence.strip(),approver.strip(),candidate_id))
            return {"candidate_id": candidate_id, "geo_version": geo_version,
                    "approved_feature_count": count}


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    sub = parser.add_subparsers(dest="command", required=True)
    ingest = sub.add_parser("ingest", help="fetch and preserve the three official 2024 IBGE archives")
    ingest.add_argument("--bronze-root", type=Path, default=Path(".local/bronze/geography"))
    process = sub.add_parser("process", help="validate and transform Bronze archives into Silver candidate")
    process.add_argument("--bronze-root", type=Path, default=Path(".local/bronze/geography"))
    process.add_argument("--output-root", type=Path, default=Path(".local/geography/candidates"))
    process.add_argument("--invalid-policy", choices=("reject", "quarantine"), default="reject")
    load = sub.add_parser("load", help="load a verified Silver candidate into private PostGIS staging")
    load.add_argument("--candidate", type=Path, required=True)
    load.add_argument("--dsn", default=os.getenv("SUS360_GEO_LOADER_DSN"))
    approve = sub.add_parser("approve", help="explicitly approve one private geography candidate")
    approve.add_argument("--candidate-id", required=True)
    approve.add_argument("--evidence", required=True)
    approve.add_argument("--approver", required=True)
    approve.add_argument("--dsn", default=os.getenv("SUS360_GEO_APPROVER_DSN"))
    args = parser.parse_args(argv)
    try:
        if args.command == "ingest":
            result = ingest_sources(args.bronze_root)
        elif args.command == "process":
            result = build_candidate(args.bronze_root, args.output_root,
                                     invalid_policy=args.invalid_policy)
        elif args.command == "load":
            if not args.dsn:
                raise GeospatialError("GEO_LOADER_DSN_REQUIRED")
            result = {"candidate_id": load_candidate(args.dsn, args.candidate)}
        else:
            if not args.dsn:
                raise GeospatialError("GEO_APPROVER_DSN_REQUIRED")
            result = approve_candidate(args.dsn, args.candidate_id, args.evidence, args.approver)
        print(json.dumps(result, ensure_ascii=False, indent=2, default=str))
        return 0
    except GeospatialError as exc:
        print(json.dumps({"error": exc.code}))
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
