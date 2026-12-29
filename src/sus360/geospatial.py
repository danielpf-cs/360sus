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
import logging
import math
import os
from pathlib import Path, PurePosixPath
import re
import shutil
import sqlite3
import tempfile
from time import perf_counter
from typing import Any
from urllib.error import HTTPError, URLError
from urllib.parse import urlparse
from urllib.request import Request, urlopen
from uuid import uuid4
import zipfile
import fcntl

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
PROCESSING_VERSION = "m25-geo-v2"
SUPPORTED_PROCESSING_VERSIONS = frozenset({"m25-geo-v1", PROCESSING_VERSION})
READ_BATCH_SIZE = 128
MAX_INCREMENTAL_JSON_VALUE_CHARS = 64 * 1024 * 1024
logger = logging.getLogger("sus360.geospatial")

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


def sha256_file(path: Path, chunk_size: int = 1024 * 1024) -> str:
    """Hash large artifacts without loading them into memory."""
    hasher = hashlib.sha256()
    with path.open("rb") as stream:
        for chunk in iter(lambda: stream.read(chunk_size), b""):
            hasher.update(chunk)
    return hasher.hexdigest()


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
        if sha256_file(path) == digest(content):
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
            if sha256_file(path) != digest(content):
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


def _repair_authorization_contract_v1() -> dict[str, Any]:
    """Pinned, Shapely-free contract used to authorize and verify repair v1."""
    return {
        "action": "repair-invalid-geometry",
        "authorization_version": "m25.2-selviria-repair-v1",
        "authorized_by": "explicit user instruction for M2.5.2; candidate generation only",
        "method": {"geos_version": "3.14.1", "keep_collapsed": True,
                   "method": "linework", "name": "shapely.make_valid", "shapely_version": "2.2.0"},
        "original_feature_sha256": "a861b257cb1ed1d9783a829e370d919960583050205a72f7ab8c2a024bda2398",
        "proposal_sha256": "fa37ab8a9dcb294ab5fe3d6ebfd32e41a4f76203ea1e7a648bbefed98fe6f46c",
        "repaired_geometry_fingerprint_1e9": "a85c5619990414064b1cefff411ad43a6525fba06328e2e0d99d1d0af60f2954",
        "source_archive_sha256": "bb78a8dc60a8320231f6eda79a8c89f68f0e22f0d81608dc051ee505fc72a1e5",
        "state_archive_sha256": "be61a1e11bf86b265098b5a0b02eb836237421ad73354b1f0892fb6be4598866",
        "territorial_evidence": {
            "audit_sha256": "1a2676d9a0947ea81390a8c1157c8e012b1ed722aa234f10561db965103510ca",
            "candidate_id": "364f2f23c882288ba63157687d92ad77930386cfafd0b4639c1b9778b523eaca",
            "contained_by_ms_state": True,
            "cross_uf_neighbor_codes_checked": ["3520442", "3523008"],
            "positive_area_overlaps": 0,
            "same_uf_neighbors_checked": 78,
        },
        "target": {"ibge_code": "5007802", "name": "Selvíria", "uf_code": "50"},
    }


def _validate_repair_manifest_record(repair: Any, identity: dict[str, Any],
                                     territory_records: Any, error_code: str) -> None:
    """Bind the signed-by-contract authorization to the stored target geometry.

    This validation deliberately uses only canonical JSON, so verification and
    approval do not depend on the Shapely/GEOS versions used for the build.
    """
    expected = _repair_authorization_contract_v1()
    if not isinstance(repair, dict):
        raise GeospatialError(error_code)
    derived_keys = {"authorization_sha256", "applied_geometry_fingerprint_1e9"}
    if set(repair) != set(expected) | derived_keys:
        raise GeospatialError(error_code)
    authorization = {key: value for key, value in repair.items() if key not in derived_keys}
    if (authorization != expected
            or repair.get("authorization_sha256") != digest(canonical_json(expected))
            or repair.get("applied_geometry_fingerprint_1e9") != expected["repaired_geometry_fingerprint_1e9"]
            or identity.get("source_hashes", {}).get("municipality") != expected["source_archive_sha256"]
            or identity.get("source_hashes", {}).get("state") != expected["state_archive_sha256"]
            or identity.get("feature_hashes", {}).get("municipality:5007802") != expected["original_feature_sha256"]
            or not isinstance(territory_records, list)):
        raise GeospatialError(error_code)
    targets = [record for record in territory_records
               if isinstance(record, dict) and record.get("territory_id") == "5007802"]
    if len(targets) != 1:
        raise GeospatialError(error_code)
    target = targets[0]
    if (target.get("territory_level") != "municipality"
            or target.get("parent_id") != "50"
            or target.get("territory_name") != "Selvíria"
            or target.get("source_sha256") != expected["source_archive_sha256"]
            or target.get("feature_sha256") != expected["original_feature_sha256"]
            or not isinstance(target.get("geometry_sha256"), dict)
            or target["geometry_sha256"].get("original") != expected["repaired_geometry_fingerprint_1e9"]):
        raise GeospatialError(error_code)


def _load_repair_authorization(path: Path | None, source_hashes: dict[str, str]) -> dict[str, Any] | None:
    if path is None:
        return None
    try:
        authorization = json.loads(path.read_bytes())
        if (authorization != _repair_authorization_contract_v1()
                or source_hashes.get("municipality") != authorization["source_archive_sha256"]
                or source_hashes.get("state") != authorization["state_archive_sha256"]):
            raise ValueError
        return authorization
    except (OSError, ValueError, TypeError, KeyError):
        raise GeospatialError("GEOMETRY_REPAIR_AUTHORIZATION_INVALID") from None


def _iter_shapefile(archive_path: Path, kind: str, *, skip_scopes=frozenset(),
                    repair_authorization: dict[str, Any] | None = None):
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
        # pyogrio's bounded reads release each frame before the next batch. For
        # municipalities the attribute filter keeps work strictly sequential by UF.
        sample = gpd.read_file(shp_path, engine="pyogrio", encoding="UTF-8", max_features=1)
        if sample.crs is None or sample.crs.to_epsg() != 4674:
            raise GeospatialError("GEOGRAPHY_CRS_UNEXPECTED")
        transformer = Transformer.from_crs("EPSG:4674", "EPSG:4326", always_xy=True)
        scopes = sorted(STATE_CODES) if kind == "municipality" else (None,)
        for scope in scopes:
            scope_key = scope or "all"
            if scope_key in skip_scopes:
                continue
            where = f"CD_UF = '{scope}'" if scope is not None else None
            offset = 0
            while True:
                options = {"engine": "pyogrio", "encoding": "UTF-8",
                           "skip_features": offset, "max_features": READ_BATCH_SIZE}
                if where:
                    options["where"] = where
                frame = gpd.read_file(shp_path, **options)
                if len(frame) == 0:
                    break
                geometry_name = frame.geometry.name
                items = []
                quarantined = []
                for _, row in frame.iterrows():
                    props = {key: (None if isinstance(value, float) and math.isnan(value) else value)
                             for key, value in row.items() if key != geometry_name}
                    geom = row.geometry
                    raw = {"properties": props, "geometry": mapping(geom) if geom is not None else None}
                    problem = geometry_quality_status(geom)
                    if problem is not None:
                        if (kind != "municipality" or props.get("CD_MUN") != "5007802"
                                or repair_authorization is None):
                            quarantined.append({"reason": problem, "feature": raw,
                                                "source_code": str(props.get("CD_MUN", props.get("CD_UF", "BR")))})
                            continue
                        if (_hash_feature(raw) != repair_authorization["original_feature_sha256"]
                                or props.get("CD_UF") != "50" or props.get("NM_MUN") != "Selvíria"
                                or problem != "GEOMETRY_INVALID"):
                            raise GeospatialError("GEOMETRY_REPAIR_SOURCE_MISMATCH")
                        import shapely
                        if (shapely.__version__ != repair_authorization["method"]["shapely_version"]
                                or shapely.geos_version_string != repair_authorization["method"]["geos_version"]):
                            raise GeospatialError("GEOMETRY_REPAIR_ENGINE_VERSION_MISMATCH")
                        repaired = shapely.make_valid(geom, method="linework", keep_collapsed=True)
                        if geometry_quality_status(repaired) is not None:
                            raise GeospatialError("GEOMETRY_REPAIR_RESULT_INVALID")
                        repaired_wgs84 = transform(transformer.transform, repaired)
                        if (_geometry_fingerprint(mapping(repaired_wgs84))
                                != repair_authorization["repaired_geometry_fingerprint_1e9"]):
                            raise GeospatialError("GEOMETRY_REPAIR_RESULT_MISMATCH")
                        geom = repaired
                        source_feature_sha256 = _hash_feature(raw)
                    else:
                        source_feature_sha256 = None
                    geom = transform(transformer.transform, geom)
                    if geom.is_empty or not geom.is_valid:
                        quarantined.append({"reason": "GEOMETRY_INVALID_AFTER_CRS_TRANSFORM",
                                            "feature": raw,
                                            "source_code": str(props.get("CD_MUN", props.get("CD_UF", "BR")))})
                        continue
                    if geom.geom_type == "Polygon":
                        from shapely.geometry import MultiPolygon
                        geom = MultiPolygon([geom])
                    item = {"properties": props, "geometry": mapping(geom)}
                    if source_feature_sha256:
                        item["source_feature_sha256"] = source_feature_sha256
                    items.append(item)
                offset += len(frame)
                yield scope_key, items, quarantined
                del frame
            logger.info("read kind=%s uf=%s source_rows=%d", kind, scope or "all", offset)
    finally:
        temporary.cleanup()


def _read_shapefile(root: Path, kind: str, archive_path: Path):
    """Compatibility collector for focused tests; national builds use the iterator."""
    items, quarantined = [], []
    for _, batch, rejected in _iter_shapefile(archive_path, kind):
        items.extend(batch)
        quarantined.extend(rejected)
    return items, quarantined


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
    path = folder / relative
    path.parent.mkdir(parents=True, exist_ok=True)
    temporary = path.with_name(f".{path.name}.{uuid4().hex}.tmp")
    hasher = hashlib.sha256()
    byte_count = 0
    with temporary.open("xb") as stream:
        def emit(data: bytes):
            nonlocal byte_count
            stream.write(data)
            hasher.update(data)
            byte_count += len(data)
        emit(b'{"features":[')
        for index, item in enumerate(features):
            if index:
                emit(b",")
            emit(canonical_json({"type": "Feature", "id": item["id"],
                "properties": {"territory_id": item["properties"]["territory_id"],
                               "level": item["properties"]["level"],
                               "parent_id": item["properties"]["parent_id"],
                               "name": item["properties"]["name"]},
                "geometry": item["geometry"]}))
        emit(b'],"type":"FeatureCollection"}\n')
        stream.flush()
        os.fsync(stream.fileno())
    os.replace(temporary, path)
    _fsync_parent(path)
    geod = Geod(ellps="GRS80")
    source_area = sum(_area_m2(shape(item["geometry"]), geod) for item in original_features)
    output_area = sum(_area_m2(shape(item["geometry"]), geod) for item in features)
    area_distortion = abs(output_area - source_area) / source_area if source_area else 0.0
    border = _shared_border_metrics(original_features, features)
    return {"path": relative, "sha256": hasher.hexdigest(), "bytes": byte_count,
            "gzip_bytes": _gzip_size(path),
            "feature_count": len(features), "source_vertex_count": source_vertices,
            "output_vertex_count": simplified_vertices,
            "vertex_reduction_fraction": (1 - simplified_vertices / source_vertices) if source_vertices else 0,
            "processing_seconds": round(processing_seconds, 6),
            "output_geometries_valid": True, "source_area_m2": round(source_area, 3),
            "output_area_m2": round(output_area, 3),
            "relative_area_distortion": round(area_distortion, 10), **border}


def _gzip_size(path: Path) -> int:
    import zlib
    compressor = zlib.compressobj(9, zlib.DEFLATED, 31)
    size = 0
    with path.open("rb") as stream:
        for chunk in iter(lambda: stream.read(1024 * 1024), b""):
            size += len(compressor.compress(chunk))
    return size + len(compressor.flush())


def _write_feature_collection(path: Path, features) -> str:
    path.parent.mkdir(parents=True, exist_ok=True)
    temporary = path.with_name(f".{path.name}.{uuid4().hex}.tmp")
    hasher = hashlib.sha256()
    with temporary.open("xb") as stream:
        def emit(data: bytes):
            stream.write(data)
            hasher.update(data)
        emit(b'{"features":[')
        for index, feature in enumerate(features):
            if index:
                emit(b",")
            emit(canonical_json(feature))
        emit(b'],"type":"FeatureCollection"}\n')
        stream.flush()
        os.fsync(stream.fileno())
    os.replace(temporary, path)
    _fsync_parent(path)
    return hasher.hexdigest()


class _DuplicateJSONKey(ValueError):
    pass


def _unique_json_object(pairs):
    result = {}
    for key, value in pairs:
        if key in result:
            raise _DuplicateJSONKey("duplicate object key")
        result[key] = value
    return result


def _reject_json_constant(value):
    raise ValueError(f"non-standard JSON constant: {value}")


class _IncrementalJSONReader:
    """Small buffered JSON tokenizer; the largest retained token is one feature."""
    def __init__(self, stream, error_code="GEOGRAPHY_CANDIDATE_FEATURES_INVALID", chunk_size=1024 * 1024):
        if not isinstance(chunk_size, int) or isinstance(chunk_size, bool) or chunk_size < 1:
            raise ValueError("chunk size must be a positive integer")
        self.stream = stream
        self.error_code = error_code
        self.chunk_size = chunk_size
        self.buffer = ""
        self.position = 0
        self.eof = False
        self.decoder = json.JSONDecoder(object_pairs_hook=_unique_json_object,
                                        parse_constant=_reject_json_constant)

    def _fill(self):
        if self.position:
            self.buffer = self.buffer[self.position:]
            self.position = 0
        more = self.stream.read(self.chunk_size)
        if more:
            self.buffer += more
        else:
            self.eof = True

    def _skip_ws(self):
        while True:
            while self.position < len(self.buffer) and self.buffer[self.position] in " \t\r\n":
                self.position += 1
            if self.position < len(self.buffer) or self.eof:
                return
            self._fill()

    def peek(self):
        self._skip_ws()
        if self.position >= len(self.buffer):
            return ""
        return self.buffer[self.position]

    def expect(self, char):
        if self.peek() != char:
            raise GeospatialError(self.error_code)
        self.position += 1

    def value(self):
        self._skip_ws()
        start = self.position
        while True:
            try:
                value, end = self.decoder.raw_decode(self.buffer, start)
                # A scalar number or literal may be a valid prefix of a longer
                # token when a chunk ends (for example `1` followed by `e-5`).
                if end == len(self.buffer) and not self.eof:
                    self.position = start
                    self._fill()
                    start = 0
                    continue
                if end - start > MAX_INCREMENTAL_JSON_VALUE_CHARS:
                    raise GeospatialError(self.error_code)
                self.position = end
                if self.position >= 1024 * 1024:
                    self.buffer = self.buffer[self.position:]
                    self.position = 0
                return value
            except json.JSONDecodeError as exc:
                if self.eof:
                    raise GeospatialError(self.error_code) from None
                prefix = self.buffer[start:]
                if prefix and prefix[0] not in '{["tfn-0123456789':
                    raise GeospatialError(self.error_code) from None
                if (prefix.startswith(("t", "f", "n"))
                        and not any(literal.startswith(prefix)
                                    for literal in ("true", "false", "null"))):
                    raise GeospatialError(self.error_code) from None
                if len(prefix) > MAX_INCREMENTAL_JSON_VALUE_CHARS:
                    raise GeospatialError(self.error_code) from None
                self._fill()
                start = 0
            except (ValueError, TypeError):
                raise GeospatialError(self.error_code) from None

    def finish(self):
        while True:
            self._skip_ws()
            if self.position < len(self.buffer):
                raise GeospatialError(self.error_code)
            if self.eof:
                return
            self._fill()


def _iter_feature_collection(path: Path, *, chunk_size=1024 * 1024):
    """Strictly parse one FeatureCollection member at a time with bounded buffering."""
    try:
        with path.open("r", encoding="utf-8") as stream:
            reader = _IncrementalJSONReader(stream, chunk_size=chunk_size)
            reader.expect("{")
            seen = set()
            while True:
                key = reader.value()
                if not isinstance(key, str) or key not in {"type", "features"} or key in seen:
                    raise GeospatialError("GEOGRAPHY_CANDIDATE_FEATURES_INVALID")
                seen.add(key)
                reader.expect(":")
                if key == "type":
                    if reader.value() != "FeatureCollection":
                        raise GeospatialError("GEOGRAPHY_CANDIDATE_FEATURES_INVALID")
                else:
                    reader.expect("[")
                    if reader.peek() == "]":
                        reader.expect("]")
                    else:
                        while True:
                            feature = reader.value()
                            if not isinstance(feature, dict) or feature.get("type") != "Feature":
                                raise GeospatialError("GEOGRAPHY_CANDIDATE_FEATURES_INVALID")
                            yield feature
                            separator = reader.peek()
                            if separator == "]":
                                reader.expect("]")
                                break
                            if separator != ",":
                                raise GeospatialError("GEOGRAPHY_CANDIDATE_FEATURES_INVALID")
                            reader.expect(",")
                            if reader.peek() == "]":
                                raise GeospatialError("GEOGRAPHY_CANDIDATE_FEATURES_INVALID")
                separator = reader.peek()
                if separator == "}":
                    reader.expect("}")
                    if seen != {"type", "features"}:
                        raise GeospatialError("GEOGRAPHY_CANDIDATE_FEATURES_INVALID")
                    reader.finish()
                    return
                if separator != ",":
                    raise GeospatialError("GEOGRAPHY_CANDIDATE_FEATURES_INVALID")
                reader.expect(",")
                if reader.peek() == "}":
                    raise GeospatialError("GEOGRAPHY_CANDIDATE_FEATURES_INVALID")
    except GeospatialError:
        raise
    except (OSError, UnicodeError, ValueError, TypeError):
        raise GeospatialError("GEOGRAPHY_CANDIDATE_FEATURES_INVALID") from None


def _iter_quarantine_collection(path: Path, processing_version=PROCESSING_VERSION, *, chunk_size=1024 * 1024):
    """Read the historical quarantine envelope without treating records as GeoJSON features."""
    try:
        with path.open("r", encoding="utf-8") as stream:
            reader = _IncrementalJSONReader(
                stream, "GEOGRAPHY_CANDIDATE_QUARANTINE_INVALID", chunk_size=chunk_size)
            reader.expect("{")
            seen = set()
            while True:
                key = reader.value()
                if not isinstance(key, str) or key not in {"type", "features"} or key in seen:
                    raise GeospatialError("GEOGRAPHY_CANDIDATE_QUARANTINE_INVALID")
                seen.add(key)
                reader.expect(":")
                if key == "type":
                    if reader.value() != "FeatureCollection":
                        raise GeospatialError("GEOGRAPHY_CANDIDATE_QUARANTINE_INVALID")
                else:
                    reader.expect("[")
                    if reader.peek() == "]":
                        reader.expect("]")
                    else:
                        while True:
                            record = reader.value()
                            expected_fields = ({"feature", "reason", "source_kind"}
                                               if processing_version == "m25-geo-v1" else
                                               {"feature", "reason", "source_code", "source_kind"})
                            if (processing_version not in SUPPORTED_PROCESSING_VERSIONS
                                    or not isinstance(record, dict)
                                    or set(record) != expected_fields
                                    or not isinstance(record["feature"], dict)
                                    or not isinstance(record["reason"], str)
                                    or ("source_code" in record
                                        and not isinstance(record["source_code"], str))
                                    or record["source_kind"] not in SOURCES):
                                raise GeospatialError("GEOGRAPHY_CANDIDATE_QUARANTINE_INVALID")
                            yield record
                            separator = reader.peek()
                            if separator == "]":
                                reader.expect("]")
                                break
                            if separator != ",":
                                raise GeospatialError("GEOGRAPHY_CANDIDATE_QUARANTINE_INVALID")
                            reader.expect(",")
                            if reader.peek() == "]":
                                raise GeospatialError("GEOGRAPHY_CANDIDATE_QUARANTINE_INVALID")
                separator = reader.peek()
                if separator == "}":
                    reader.expect("}")
                    if seen != {"type", "features"}:
                        raise GeospatialError("GEOGRAPHY_CANDIDATE_QUARANTINE_INVALID")
                    reader.finish()
                    return
                if separator != ",":
                    raise GeospatialError("GEOGRAPHY_CANDIDATE_QUARANTINE_INVALID")
                reader.expect(",")
                if reader.peek() == "}":
                    raise GeospatialError("GEOGRAPHY_CANDIDATE_QUARANTINE_INVALID")
    except GeospatialError:
        raise
    except (OSError, UnicodeError, ValueError, TypeError):
        raise GeospatialError("GEOGRAPHY_CANDIDATE_QUARANTINE_INVALID") from None


def quarantine_source_code(record: dict[str, Any]) -> str | None:
    """Return an audit code without rewriting legacy quarantine bytes."""
    if isinstance(record.get("source_code"), str):
        return record["source_code"]
    kind = record.get("source_kind")
    feature = record.get("feature")
    props = feature.get("properties") if isinstance(feature, dict) else None
    if not isinstance(props, dict):
        return None
    if kind == "country":
        return "BR"
    field = {"state": "CD_UF", "municipality": "CD_MUN"}.get(kind)
    if field is None:
        return None
    value = props.get(field)
    return str(value) if value is not None else None


def _fsync_parent(path: Path) -> None:
    fd = os.open(path.parent, os.O_RDONLY | getattr(os, "O_DIRECTORY", 0))
    try:
        os.fsync(fd)
    finally:
        os.close(fd)


def _artifact_geometries(path: Path) -> dict[str, dict[str, Any]]:
    """Read one UF/LOD artifact; bounded to a single state rather than Brazil."""
    with path.open("r", encoding="utf-8") as stream:
        collection = json.load(stream)
    if collection.get("type") != "FeatureCollection":
        raise GeospatialError("GEOGRAPHY_CANDIDATE_ARTIFACT_INVALID")
    return {feature["id"]: feature["geometry"] for feature in collection["features"]}


def _cached_artifact_geometry(cache, artifacts, kind, scope, lod, territory_id):
    key = (kind, f"{scope}/{lod}")
    if key not in cache:
        cache[key] = _artifact_geometries(artifacts[key])
    return cache[key][territory_id]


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
    hasher = hashlib.sha256()
    hasher.update(b'{"coordinates":')

    def emit_coordinates(value):
        if isinstance(value, (list, tuple)):
            hasher.update(b"[")
            for index, child in enumerate(value):
                if index:
                    hasher.update(b",")
                emit_coordinates(child)
            hasher.update(b"]")
        else:
            rounded = Decimal(str(value)).quantize(Decimal("0.000000001"), rounding=ROUND_HALF_EVEN)
            hasher.update(canonical_json(format(rounded, ".9f")))

    emit_coordinates(geometry["coordinates"])
    hasher.update(b',"type":')
    hasher.update(canonical_json(geometry["type"]))
    hasher.update(b"}")
    return hasher.hexdigest()


def _candidate_territory_records(folder: Path) -> list[dict[str, Any]]:
    original: dict[str, dict[str, Any]] = {}
    simplified_fingerprints: dict[str, dict[str, str]] = {}
    for kind in SOURCES:
        for feature in _iter_feature_collection(folder / f"features/{kind}.geojson"):
            if not isinstance(feature.get("geometry"), dict) or feature["geometry"].get("type") != "MultiPolygon":
                raise GeospatialError("GEOGRAPHY_CANDIDATE_GEOMETRY_TYPE_MISMATCH")
            props = feature["properties"]
            original[feature["id"]] = {"properties": props,
                "geometry_sha256": _geometry_fingerprint(feature["geometry"])}
    for kind in ("state", "municipality"):
        scopes = ("BR",) if kind == "state" else tuple(sorted(STATE_CODES))
        for scope in scopes:
            for lod in SIMPLIFICATION_METRES:
                expected_ids = {territory_id for territory_id, item in original.items()
                                if item["properties"]["level"] == kind
                                and (kind == "state" or item["properties"]["parent_id"] == scope)}
                artifact_ids = set()
                artifact_path = folder / f"artifacts/{kind}/{scope}/{lod}.geojson"
                for feature in _iter_feature_collection(artifact_path):
                    territory_id = feature.get("id")
                    if territory_id in artifact_ids:
                        raise GeospatialError("GEOGRAPHY_CANDIDATE_ARTIFACT_INVENTORY_INVALID")
                    artifact_ids.add(territory_id)
                    if territory_id not in original:
                        raise GeospatialError("GEOGRAPHY_CANDIDATE_ARTIFACT_INVENTORY_INVALID")
                    source_props = original[territory_id]["properties"]
                    expected_props = {"territory_id": territory_id, "level": kind,
                                      "parent_id": source_props["parent_id"], "name": source_props["name"]}
                    if (feature.get("properties") != expected_props
                            or not isinstance(feature.get("geometry"), dict)):
                        raise GeospatialError("GEOGRAPHY_CANDIDATE_ARTIFACT_IDENTITY_INVALID")
                    if feature["geometry"].get("type") != "MultiPolygon":
                        raise GeospatialError("GEOGRAPHY_CANDIDATE_GEOMETRY_TYPE_MISMATCH")
                    simplified_fingerprints.setdefault(territory_id, {})[lod] = _geometry_fingerprint(feature["geometry"])
                if artifact_ids != expected_ids:
                    raise GeospatialError("GEOGRAPHY_CANDIDATE_ARTIFACT_INVENTORY_INVALID")
    records = []
    for territory_id, item in sorted(original.items()):
        props = item["properties"]
        geometries = {"original": item["geometry_sha256"]}
        for lod in SIMPLIFICATION_METRES:
            geometries[lod] = (item["geometry_sha256"] if props["level"] == "country"
                               else simplified_fingerprints.get(territory_id, {}).get(lod))
        records.append({"territory_id": territory_id, "territory_level": props["level"],
                        "parent_id": props["parent_id"], "territory_name": props["name"],
                        "source_sha256": props["source_sha256"],
                        "feature_sha256": props["source_feature_sha256"],
                        "geometry_sha256": geometries})
    return records


def _assert_db_rows_match(rows, expected_records: list[dict[str, Any]], geo_version: str,
                          error_code: str) -> int:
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
    return len(found)


def _assert_saved_candidate_matches(saved, manifest: dict[str, Any], manifest_sha: str) -> None:
    if (saved is None or saved[0] != manifest["geo_version"]
            or saved[1] != manifest["source_version"] or saved[2] != manifest_sha
            or canonical_json(saved[3]) != canonical_json(manifest)
            or saved[4] != len(manifest["territory_records"])):
        raise GeospatialError("GEOGRAPHY_CANDIDATE_CONFLICT")


def _validate_candidate_manifest(manifest: dict[str, Any], error_code: str) -> dict[str, Any]:
    try:
        identity = manifest["identity"]
        repairs = identity.get("geometry_repairs", [])
        if not isinstance(repairs, list) or len(repairs) > 1 or manifest.get("geometry_repairs", []) != repairs:
            raise GeospatialError(error_code)
        repair_contract = _repair_authorization_contract_v1()
        source_hashes = identity.get("source_hashes")
        feature_hashes = identity.get("feature_hashes")
        selviria_is_accepted_from_affected_snapshot = (
            isinstance(source_hashes, dict)
            and source_hashes.get("municipality") == repair_contract["source_archive_sha256"]
            and isinstance(feature_hashes, dict)
            and "municipality:5007802" in feature_hashes
        )
        if selviria_is_accepted_from_affected_snapshot and not repairs:
            raise GeospatialError(error_code)
        if repairs:
            _validate_repair_manifest_record(repairs[0], identity,
                                             manifest.get("territory_records"), error_code)
        processing_version = identity.get("processing_version")
        candidate_id = digest(canonical_json(identity))
        geo_version = f"{GEO_VERSION_PREFIX}-{candidate_id[:16]}"
        if (manifest.get("candidate_id") != candidate_id
                or manifest.get("geo_version") != geo_version
                or manifest.get("source_version") != SOURCE_VERSION
                or identity.get("source_version") != SOURCE_VERSION
                or processing_version not in SUPPORTED_PROCESSING_VERSIONS
                or manifest.get("processing_version") != processing_version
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


def _normalize_item(kind: str, item: dict[str, Any], source_sha: str):
    source_props, geom = item["properties"], item["geometry"]
    if kind == "country":
        territory_id, name, parent = "BR", "Brasil", None
    elif kind == "state":
        territory_id = normalize_ibge_code(_field(source_props, "CD_UF"), 2)
        name, parent = str(_field(source_props, "NM_UF")).strip(), "BR"
    else:
        territory_id = normalize_ibge_code(_field(source_props, "CD_MUN"), 7)
        name = str(_field(source_props, "NM_MUN")).strip()
        parent = normalize_ibge_code(_field(source_props, "CD_UF"), 2)
    if not name:
        raise GeospatialError("TERRITORY_NAME_INVALID")
    feature_sha = item.get("source_feature_sha256") or _hash_feature({"properties": source_props, "geometry": geom})
    return ({"type": "Feature", "id": territory_id,
             "properties": {"territory_id": territory_id, "name": name, "level": kind,
                            "parent_id": parent, "source_sha256": source_sha,
                            "source_feature_sha256": feature_sha}, "geometry": geom}, feature_sha)


def _safe_workdir(output_root: Path, work_key: str) -> tuple[Path, int]:
    output_root.mkdir(parents=True, exist_ok=True)
    root = output_root.resolve(strict=True)
    lock_path = root / f".geography.{work_key}.lock"
    flags = os.O_RDWR | os.O_CREAT | getattr(os, "O_NOFOLLOW", 0)
    lock_fd = os.open(lock_path, flags, 0o600)
    try:
        lock_stat = os.fstat(lock_fd)
        if not __import__("stat").S_ISREG(lock_stat.st_mode) or lock_stat.st_uid != os.getuid():
            raise GeospatialError("GEOGRAPHY_CHECKPOINT_PATH_INVALID")
        os.fchmod(lock_fd, 0o600)
        fcntl.flock(lock_fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
    except BlockingIOError:
        os.close(lock_fd)
        raise GeospatialError("GEOGRAPHY_BUILD_ALREADY_RUNNING") from None
    except Exception:
        os.close(lock_fd)
        raise
    work = root / f".geography.{work_key}.work"
    if work.is_symlink():
        os.close(lock_fd)
        raise GeospatialError("GEOGRAPHY_CHECKPOINT_PATH_INVALID")
    try:
        work.mkdir(mode=0o700, exist_ok=True)
        work_stat = work.stat(follow_symlinks=False)
        if (not __import__("stat").S_ISDIR(work_stat.st_mode) or work_stat.st_uid != os.getuid()
                or work.resolve(strict=True).parent != root):
            raise GeospatialError("GEOGRAPHY_CHECKPOINT_PATH_INVALID")
        os.chmod(work, 0o700)
    except Exception:
        os.close(lock_fd)
        raise
    return work, lock_fd


def _checkpoint_group_valid(conn, kind: str, scope: str) -> bool:
    row = conn.execute("SELECT row_count,sha256 FROM groups WHERE kind=? AND scope=?",
                       (kind, scope)).fetchone()
    if row is None:
        return False
    try:
        count, actual_sha = _group_content_digest(conn, kind, scope)
    except (KeyError, TypeError, ValueError, json.JSONDecodeError):
        return False
    return count == row[0] and actual_sha == row[1]


def _group_content_digest(conn, kind: str, scope: str) -> tuple[int, str]:
    hasher = hashlib.sha256()
    count = 0
    for territory_id, payload, stored_feature_sha in conn.execute(
            "SELECT territory_id,payload,source_feature_sha256 FROM features WHERE kind=? AND scope=? ORDER BY territory_id",
            (kind, scope)):
        parsed = json.loads(payload)
        if not isinstance(parsed, dict):
            raise ValueError("checkpoint feature payload must be an object")
        properties = parsed.get("properties")
        if not isinstance(properties, dict):
            raise ValueError("checkpoint feature properties must be an object")
        payload_feature_sha = properties.get("source_feature_sha256")
        if payload_feature_sha != stored_feature_sha:
            raise ValueError("checkpoint feature fingerprint column mismatch")
        encoded = (b"F\0" + territory_id.encode() + b"\0" + payload.encode()
                   + b"\0" + stored_feature_sha.encode())
        hasher.update(encoded)
        count += 1
    for source_code, reason, payload in conn.execute(
            "SELECT source_code,reason,payload FROM quarantine WHERE kind=? AND scope=? ORDER BY source_code,reason",
            (kind, scope)):
        hasher.update(b"Q\0" + source_code.encode() + b"\0" + reason.encode() + b"\0" + payload.encode())
    return count, hasher.hexdigest()


def _artifact_checkpoint_valid(path: Path, metric_json: str, stored_sha: str,
                               stored_group_sha: str | None, stored_version: str | None,
                               relative: str, group_sha: str, kind: str,
                               scope: str, lod: str, tolerance: float) -> bool:
    if not path.is_file() or path.is_symlink() or stored_group_sha != group_sha:
        return False
    if stored_version != PROCESSING_VERSION:
        return False
    try:
        metric = json.loads(metric_json)
        if (metric.get("path") != relative or metric.get("sha256") != stored_sha
                or metric.get("level") != kind or metric.get("scope") != scope
                or metric.get("simplification") != lod
                or metric.get("tolerance_metres_web_mercator") != tolerance
                or metric.get("output_geometries_valid") is not True
                or not isinstance(metric.get("feature_count"), int)
                or not isinstance(metric.get("source_vertex_count"), int)
                or not isinstance(metric.get("output_vertex_count"), int)
                or not re.fullmatch(r"[0-9a-f]{64}", str(stored_sha))):
            return False
    except (ValueError, TypeError, AttributeError):
        return False
    return sha256_file(path) == stored_sha


def build_candidate(bronze_root: Path, output_root: Path, *, invalid_policy: str = "reject",
                    repair_authorization_path: Path | None = None) -> dict[str, Any]:
    """Build a candidate with SQLite-backed geometry state and UF-sized working sets."""
    if invalid_policy not in {"reject", "quarantine"}:
        raise GeospatialError("INVALID_GEOMETRY_POLICY")
    source_hashes, source_manifests, source_payloads = {}, {}, {}
    for kind, source in SOURCES.items():
        folder = bronze_root / "snapshots" / "ibge-mmd-2024" / kind
        matches = []
        for manifest_path in folder.glob("*/manifest.json") if folder.exists() else ():
            manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
            payload = manifest_path.parent / "payload.zip"
            if (manifest.get("source_url") == source["url"]
                    and sha256_file(payload) == manifest.get("payload_sha256")):
                matches.append((manifest, payload))
        if len(matches) != 1:
            raise GeospatialError("GEOGRAPHY_BRONZE_SNAPSHOT_AMBIGUOUS")
        source_manifests[kind], source_payloads[kind] = matches[0]
        source_hashes[kind] = matches[0][0]["payload_sha256"]
    repair_authorization = _load_repair_authorization(repair_authorization_path, source_hashes)
    repair_sha = digest(canonical_json(repair_authorization)) if repair_authorization else None
    work_key = digest(canonical_json({"source_hashes": source_hashes,
                                     "processing_version": PROCESSING_VERSION,
                                     "invalid_policy": invalid_policy,
                                     "repair_authorization_sha256": repair_sha}))[:32]
    temp, lock_fd = _safe_workdir(output_root, work_key)
    db_path = temp / "intermediate.sqlite3"
    if db_path.is_symlink():
        os.close(lock_fd)
        raise GeospatialError("GEOGRAPHY_CHECKPOINT_PATH_INVALID")
    try:
        conn = sqlite3.connect(db_path, timeout=60)
        os.chmod(db_path, 0o600)
        conn.execute("PRAGMA journal_mode=WAL")
        conn.execute("PRAGMA synchronous=FULL")
        conn.execute("PRAGMA foreign_keys=ON")
        conn.execute("CREATE TABLE IF NOT EXISTS meta (key TEXT PRIMARY KEY,value TEXT NOT NULL)")
        conn.execute("""CREATE TABLE IF NOT EXISTS features (
            kind TEXT NOT NULL, scope TEXT NOT NULL, territory_id TEXT NOT NULL,
            payload TEXT NOT NULL, source_feature_sha256 TEXT NOT NULL,
            PRIMARY KEY(kind,territory_id))""")
        conn.execute("CREATE TABLE IF NOT EXISTS groups (kind TEXT NOT NULL,scope TEXT NOT NULL,row_count INTEGER NOT NULL,sha256 TEXT NOT NULL,PRIMARY KEY(kind,scope))")
        conn.execute("CREATE TABLE IF NOT EXISTS quarantine (kind TEXT NOT NULL,scope TEXT NOT NULL,source_code TEXT NOT NULL,reason TEXT NOT NULL,payload TEXT NOT NULL)")
        conn.execute("""CREATE TABLE IF NOT EXISTS artifacts (
            path TEXT PRIMARY KEY,metric TEXT NOT NULL,sha256 TEXT NOT NULL,
            group_sha256 TEXT,processing_version TEXT)""")
        artifact_columns = {row[1] for row in conn.execute("PRAGMA table_info(artifacts)")}
        if "group_sha256" not in artifact_columns:
            conn.execute("ALTER TABLE artifacts ADD COLUMN group_sha256 TEXT")
        if "processing_version" not in artifact_columns:
            conn.execute("ALTER TABLE artifacts ADD COLUMN processing_version TEXT")
        binding = canonical_json({"source_hashes": source_hashes, "processing_version": PROCESSING_VERSION,
                                  "invalid_policy": invalid_policy,
                                  "repair_authorization_sha256": repair_sha}).decode()
        saved_binding = conn.execute("SELECT value FROM meta WHERE key='binding'").fetchone()
        if saved_binding and saved_binding[0] != binding:
            raise GeospatialError("GEOGRAPHY_CHECKPOINT_IDENTITY_INVALID")
        conn.execute("INSERT OR IGNORE INTO meta VALUES ('binding',?)", (binding,))
        conn.commit()

        for kind in SOURCES:
            scopes = sorted(STATE_CODES) if kind == "municipality" else ["all"]
            completed = {scope for scope in scopes if _checkpoint_group_valid(conn, kind, scope)}
            for scope in set(scopes) - completed:
                conn.execute("DELETE FROM features WHERE kind=? AND scope=?", (kind, scope))
                conn.execute("DELETE FROM quarantine WHERE kind=? AND scope=?", (kind, scope))
                conn.execute("DELETE FROM groups WHERE kind=? AND scope=?", (kind, scope))
                artifact_scope = "BR" if kind == "state" else scope
                rel_prefix = f"artifacts/{kind}/{artifact_scope}/"
                stale_artifacts = [row[0] for row in conn.execute(
                    "SELECT path FROM artifacts WHERE path LIKE ?", (rel_prefix + "%",))]
                conn.execute("DELETE FROM artifacts WHERE path LIKE ?", (rel_prefix + "%",))
                for stale in stale_artifacts:
                    if stale not in _expected_candidate_paths(1):
                        raise GeospatialError("GEOGRAPHY_CHECKPOINT_PATH_INVALID")
                    stale_path = temp / stale
                    if stale_path.is_symlink() or temp.resolve() not in stale_path.resolve().parents:
                        raise GeospatialError("GEOGRAPHY_CHECKPOINT_PATH_INVALID")
                    stale_path.unlink(missing_ok=True)
            conn.commit()
            current_scope, group_count = None, 0
            if current_scope is None:
                conn.execute("BEGIN IMMEDIATE")
            reader_options = {"skip_scopes": completed}
            if repair_authorization and kind == "municipality":
                reader_options["repair_authorization"] = repair_authorization
            for scope, batch, rejected in _iter_shapefile(source_payloads[kind], kind, **reader_options):
                if scope != current_scope:
                    if current_scope is not None:
                        group_count, group_sha = _group_content_digest(conn, kind, current_scope)
                        conn.execute("INSERT OR REPLACE INTO groups VALUES (?,?,?,?)",
                                     (kind, current_scope, group_count, group_sha))
                        conn.commit()
                        logger.info("checkpoint kind=%s uf=%s rows=%d", kind, current_scope, group_count)
                        conn.execute("BEGIN IMMEDIATE")
                    current_scope, group_count = scope, 0
                for item in batch:
                    feature, feature_sha = _normalize_item(kind, item, source_hashes[kind])
                    payload = canonical_json(feature).decode("utf-8")
                    territory_id = feature["id"]
                    conn.execute("INSERT INTO features VALUES (?,?,?,?,?)",
                                 (kind, scope, territory_id, payload, feature_sha))
                    group_count += 1
                for item in rejected:
                    rejected_payload = canonical_json(item).decode()
                    conn.execute("INSERT INTO quarantine VALUES (?,?,?,?,?)",
                        (kind, scope, item["source_code"], item["reason"], rejected_payload))
            if current_scope is not None:
                group_count, group_sha = _group_content_digest(conn, kind, current_scope)
                conn.execute("INSERT OR REPLACE INTO groups VALUES (?,?,?,?)",
                             (kind, current_scope, group_count, group_sha))
                conn.commit()
            else:
                conn.commit()

        counts = {kind: conn.execute("SELECT COUNT(*) FROM features WHERE kind=?", (kind,)).fetchone()[0]
                  for kind in SOURCES}
        quarantine_counts = {kind: conn.execute("SELECT COUNT(*) FROM quarantine WHERE kind=?", (kind,)).fetchone()[0]
                             for kind in SOURCES}
        if any(counts[kind] + quarantine_counts[kind] != EXPECTED_COUNTS[kind] for kind in SOURCES):
            raise GeospatialError("GEOGRAPHY_FEATURE_COUNT_INVALID")
        if repair_authorization:
            repaired = conn.execute("SELECT source_feature_sha256 FROM features WHERE kind='municipality' AND territory_id='5007802'").fetchone()
            if (repaired is None or repaired[0] != repair_authorization["original_feature_sha256"]
                    or conn.execute("SELECT 1 FROM quarantine WHERE kind='municipality' AND source_code='5007802'").fetchone()):
                raise GeospatialError("GEOMETRY_REPAIR_TARGET_NOT_APPLIED")
        hierarchy = [{"id": territory_id, "properties": {"territory_id": territory_id,
                      "level": kind, "parent_id": parent}}
                     for territory_id, kind, parent in conn.execute(
                         "SELECT territory_id,kind,json_extract(payload,'$.properties.parent_id') FROM features")]
        validate_hierarchy(hierarchy)
        quarantine_total = sum(quarantine_counts.values())
        if quarantine_total and invalid_policy == "reject":
            details = list(conn.execute("SELECT source_code,reason FROM quarantine ORDER BY kind,scope,source_code"))
            logger.error("rejected_geometries=%s", json.dumps(details, ensure_ascii=False))
            raise GeospatialError("GEOMETRY_INVALID_REVIEW_REQUIRED")

        feature_hashes = {f"{kind}:{territory_id}": feature_sha for kind, territory_id, feature_sha in
                          conn.execute("SELECT kind,territory_id,source_feature_sha256 FROM features ORDER BY kind,territory_id")}
        feature_counts = counts
        for kind in SOURCES:
            path = temp / f"features/{kind}.geojson"
            rows = (json.loads(row[0]) for row in conn.execute(
                "SELECT payload FROM features WHERE kind=? ORDER BY territory_id", (kind,)))
            _write_feature_collection(path, rows)
            logger.info("streamed original kind=%s count=%d", kind, counts[kind])
        if quarantine_total:
            rows = ({"source_kind": kind, **json.loads(payload)} for kind, payload in conn.execute(
                "SELECT kind,payload FROM quarantine ORDER BY kind,scope,source_code"))
            _write_feature_collection(temp / "quarantine/invalid.geojson", rows)

        artifact_metrics = []
        artifact_scopes = [("state", "all", "BR")] + [("municipality", state, state) for state in sorted(STATE_CODES)]
        for kind, db_scope, file_scope in artifact_scopes:
            logger.info("processing kind=%s uf=%s stage=simplification", kind, file_scope)
            group = [json.loads(row[0]) for row in conn.execute(
                "SELECT payload FROM features WHERE kind=? AND scope=? ORDER BY territory_id", (kind, db_scope))]
            group_sha = conn.execute("SELECT sha256 FROM groups WHERE kind=? AND scope=?",
                                     (kind, db_scope)).fetchone()[0]
            if kind == "state":
                db_scope = "all"
            for lod, tolerance in SIMPLIFICATION_METRES.items():
                relative = f"artifacts/{kind}/{file_scope}/{lod}.geojson"
                saved = conn.execute("SELECT metric,sha256,group_sha256,processing_version FROM artifacts WHERE path=?",
                                     (relative,)).fetchone()
                output_path = temp / relative
                if saved and _artifact_checkpoint_valid(
                        output_path, saved[0], saved[1], saved[2], saved[3],
                        relative, group_sha, kind, file_scope, lod, tolerance):
                    metric = json.loads(saved[0])
                    logger.info("resume kind=%s uf=%s lod=%s", kind, file_scope, lod)
                else:
                    started = perf_counter()
                    simplified, src_vertices, out_vertices = _simplify_features(group, tolerance)
                    metric = _write_artifact(temp, relative, group, simplified, src_vertices,
                                             out_vertices, perf_counter() - started)
                    metric.update({"level": kind, "scope": file_scope, "simplification": lod,
                                   "tolerance_metres_web_mercator": tolerance})
                    conn.execute("""INSERT OR REPLACE INTO artifacts
                        (path,metric,sha256,group_sha256,processing_version) VALUES (?,?,?,?,?)""",
                                 (relative, canonical_json(metric).decode(), metric["sha256"],
                                  group_sha, PROCESSING_VERSION))
                    conn.commit()
                artifact_metrics.append(metric)
                logger.info("completed kind=%s uf=%s lod=%s seconds=%s",
                            kind, file_scope, lod, metric.get("processing_seconds"))
                if "simplified" in locals():
                    del simplified
            del group

        files = {str(path.relative_to(temp)): sha256_file(path) for path in sorted(temp.rglob("*.geojson"))}
        territory_records = _candidate_territory_records(temp)
        base_identity = {"source_version": SOURCE_VERSION, "source_hashes": source_hashes,
                         "feature_hashes": feature_hashes, "processing_version": PROCESSING_VERSION,
                         "invalid_policy": invalid_policy, "quarantined_count": quarantine_total,
                         "quarantined_by_kind": quarantine_counts, "feature_counts": feature_counts,
                         "expected_feature_counts": EXPECTED_COUNTS}
        if repair_authorization:
            base_identity["geometry_repairs"] = [{**repair_authorization,
                "authorization_sha256": repair_sha,
                "applied_geometry_fingerprint_1e9": repair_authorization["repaired_geometry_fingerprint_1e9"]}]
        identity = {**base_identity, "output_files": files,
                    "territory_records_sha256": digest(canonical_json(territory_records))}
        candidate_id = digest(canonical_json(identity))
        manifest = {"candidate_id": candidate_id, "geo_version": f"{GEO_VERSION_PREFIX}-{candidate_id[:16]}",
                    "source_version": SOURCE_VERSION, "identity": identity, "source_page": SOURCE_PAGE,
                    "license_reference": LICENSE_URL,
                    "attribution": "Fonte: Instituto Brasileiro de Geografia e Estatística (IBGE), Malha Municipal Digital 2024.",
                    "source_manifests": source_manifests, "feature_counts": feature_counts,
                    "expected_feature_counts": EXPECTED_COUNTS, "quarantined_by_kind": quarantine_counts,
                    "quarantined_count": quarantine_total, "invalid_policy": invalid_policy,
                    "source_crs": "EPSG:4674", "output_crs": "EPSG:4326",
                    "processing_version": PROCESSING_VERSION, "files": files,
                    "territory_records": territory_records, "artifact_metrics": artifact_metrics,
                    "created_at": datetime.now(timezone.utc).isoformat()}
        if repair_authorization:
            manifest["geometry_repairs"] = identity["geometry_repairs"]
        manifest_path = temp / "manifest.json"
        manifest_path.write_bytes(canonical_json(manifest) + b"\n")
        with manifest_path.open("rb") as stream:
            os.fsync(stream.fileno())
        _fsync_parent(manifest_path)
        validated = verify_candidate(temp, _staging_candidate_id=candidate_id)
        if validated["identity"] != identity or validated["candidate_id"] != candidate_id:
            raise GeospatialError("GEOGRAPHY_CANDIDATE_IDENTITY_INVALID")
        target = output_root.resolve(strict=True) / candidate_id
        if target.is_symlink():
            raise GeospatialError("GEOGRAPHY_CHECKPOINT_PATH_INVALID")
        if target.exists():
            existing = verify_candidate(target)
            if existing["identity"] != identity:
                raise GeospatialError("GEOGRAPHY_CANDIDATE_CONFLICT")
            conn.execute("PRAGMA wal_checkpoint(TRUNCATE)")
            conn.close()
            shutil.rmtree(temp)
            return existing
        conn.execute("PRAGMA wal_checkpoint(TRUNCATE)")
        conn.close()
        db_path.unlink(missing_ok=True)
        Path(str(db_path) + "-wal").unlink(missing_ok=True)
        Path(str(db_path) + "-shm").unlink(missing_ok=True)
        try:
            os.rename(temp, target)
        except OSError:
            if not target.exists() or target.is_symlink():
                raise
            existing = verify_candidate(target)
            if existing["identity"] != identity:
                raise GeospatialError("GEOGRAPHY_CANDIDATE_CONFLICT") from None
            shutil.rmtree(temp)
            return existing
        _fsync_parent(target)
        return validated
    finally:
        try:
            conn.close()
        except (UnboundLocalError, sqlite3.Error):
            pass
        fcntl.flock(lock_fd, fcntl.LOCK_UN)
        os.close(lock_fd)


def verify_candidate(folder: Path, *, _staging_candidate_id: str | None = None) -> dict[str, Any]:
    try:
        raw_manifest = (folder / "manifest.json").read_bytes()
        manifest = json.loads(raw_manifest)
        if raw_manifest != canonical_json(manifest) + b"\n":
            raise GeospatialError("GEOGRAPHY_MANIFEST_NONCANONICAL")
        identity = _validate_candidate_manifest(manifest, "GEOGRAPHY_CANDIDATE_IDENTITY_INVALID")
        candidate_id = digest(canonical_json(identity))
        if (candidate_id != manifest["candidate_id"]
                or (folder.name != candidate_id and _staging_candidate_id != candidate_id)):
            raise GeospatialError("GEOGRAPHY_CANDIDATE_IDENTITY_INVALID")
        geo_version = f"{GEO_VERSION_PREFIX}-{candidate_id[:16]}"
        if manifest.get("geo_version") != geo_version:
            raise GeospatialError("GEOGRAPHY_VERSION_IDENTITY_INVALID")
        if (identity.get("source_version") != SOURCE_VERSION
                or identity.get("processing_version") not in SUPPORTED_PROCESSING_VERSIONS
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
                    or sha256_file(path) != expected):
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
        identities = []
        for kind in SOURCES:
            count = 0
            for feature in _iter_feature_collection(folder / f"features/{kind}.geojson"):
                count += 1
                props = feature.get("properties", {})
                territory_id = feature.get("id")
                if (territory_id != props.get("territory_id") or props.get("level") != kind
                        or "geo_version" in props
                        or props.get("source_sha256") != identity["source_hashes"].get(kind)
                        or props.get("source_feature_sha256") != identity["feature_hashes"].get(f"{kind}:{territory_id}")):
                    raise GeospatialError("GEOGRAPHY_CANDIDATE_FEATURE_IDENTITY_INVALID")
                identities.append({"id": territory_id, "properties": {
                    "territory_id": territory_id, "level": kind, "parent_id": props.get("parent_id")}})
            if count != feature_counts[kind]:
                raise GeospatialError("GEOGRAPHY_FEATURE_COUNT_INVALID")
        validate_hierarchy(identities)
        expected_hashes = identity.get("feature_hashes", {})
        if set(expected_hashes) != {f"{item['properties']['level']}:{item['id']}" for item in identities}:
            raise GeospatialError("GEOGRAPHY_CANDIDATE_FEATURE_IDENTITY_INVALID")
        if identity["quarantined_count"]:
            quarantine_count = sum(1 for _ in _iter_quarantine_collection(
                folder / "quarantine/invalid.geojson", identity["processing_version"]))
            if quarantine_count != identity["quarantined_count"]:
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
    artifacts: dict[tuple[str, str], Path] = {}
    artifact_cache: dict[tuple[str, str], dict[str, dict[str, Any]]] = {}
    active_artifact_scope = None
    for kind in ("state", "municipality"):
        scopes = ["BR"] if kind == "state" else sorted(STATE_CODES)
        for scope in scopes:
            for lod in SIMPLIFICATION_METRES:
                artifacts[(kind, f"{scope}/{lod}")] = folder / f"artifacts/{kind}/{scope}/{lod}.geojson"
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
                for feature in _iter_feature_collection(folder / f"features/{kind}.geojson"):
                    props = feature["properties"]
                    geom_json = canonical_json(feature["geometry"]).decode("utf-8")
                    if kind == "country":
                        simplified = (geom_json, geom_json, geom_json)
                    else:
                        scope = "BR" if kind == "state" else props["parent_id"]
                        if kind == "municipality" and scope != active_artifact_scope:
                            artifact_cache.clear()
                            active_artifact_scope = scope
                        simplified = tuple(canonical_json(_cached_artifact_geometry(
                            artifact_cache, artifacts, kind, scope, lod,
                            props["territory_id"])).decode("utf-8")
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
            rows = conn.cursor(name="sus360_geo_verify")
            rows.execute("""SELECT geo_version,territory_id,territory_level,parent_id,territory_name,
                source_sha256,feature_sha256,ST_AsGeoJSON(geom,9,0),ST_AsGeoJSON(geom_low,9,0),
                ST_AsGeoJSON(geom_medium,9,0),ST_AsGeoJSON(geom_high,9,0)
                FROM internal_metadata.geo_candidate_geometries WHERE candidate_id=%s
                ORDER BY territory_id""", (manifest["candidate_id"],))
            try:
                _assert_db_rows_match(rows, manifest["territory_records"], manifest["geo_version"],
                                      "GEOGRAPHY_CANDIDATE_CONFLICT")
            finally:
                rows.close()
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
            candidate_rows = conn.cursor(name="sus360_geo_approve_candidate_verify")
            candidate_rows.execute("""SELECT geo_version,territory_id,territory_level,parent_id,
                territory_name,source_sha256,feature_sha256,ST_AsGeoJSON(geom,9,0),
                ST_AsGeoJSON(geom_low,9,0),ST_AsGeoJSON(geom_medium,9,0),ST_AsGeoJSON(geom_high,9,0)
                FROM internal_metadata.geo_candidate_geometries WHERE candidate_id=%s
                ORDER BY territory_id""", (candidate_id,))
            try:
                candidate_count = _assert_db_rows_match(
                    candidate_rows, manifest["territory_records"], geo_version,
                    "GEOGRAPHY_CANDIDATE_INTEGRITY_FAILED")
            finally:
                candidate_rows.close()
            if candidate_count != expected:
                raise GeospatialError("GEOGRAPHY_CANDIDATE_INTEGRITY_FAILED")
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
            public_rows = conn.cursor(name="sus360_geo_approve_public_verify")
            public_rows.execute("""SELECT geo_version,territory_id,territory_level,parent_id,
                territory_name,source_sha256,feature_sha256,ST_AsGeoJSON(geom,9,0),
                ST_AsGeoJSON(geom_low,9,0),ST_AsGeoJSON(geom_medium,9,0),ST_AsGeoJSON(geom_high,9,0)
                FROM serving.territory_geometries WHERE geo_version=%s ORDER BY territory_id""",
                                (geo_version,))
            try:
                count = _assert_db_rows_match(public_rows, manifest["territory_records"], geo_version,
                                              "GEOGRAPHY_PUBLICATION_CONFLICT")
            finally:
                public_rows.close()
            if count != expected:
                raise GeospatialError("GEOGRAPHY_PUBLICATION_COUNT_MISMATCH")
            conn.execute("""UPDATE internal_metadata.geo_candidates
                SET status='approved',approved_at=now(),approval_evidence=%s,approver=%s
                WHERE candidate_id=%s AND status='candidate'""",
                (evidence.strip(),approver.strip(),candidate_id))
            return {"candidate_id": candidate_id, "geo_version": geo_version,
                    "approved_feature_count": count}


def main(argv: list[str] | None = None) -> int:
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s")
    parser = argparse.ArgumentParser(description=__doc__)
    sub = parser.add_subparsers(dest="command", required=True)
    ingest = sub.add_parser("ingest", help="fetch and preserve the three official 2024 IBGE archives")
    ingest.add_argument("--bronze-root", type=Path, default=Path(".local/bronze/geography"))
    process = sub.add_parser("process", help="validate and transform Bronze archives into Silver candidate")
    process.add_argument("--bronze-root", type=Path, default=Path(".local/bronze/geography"))
    process.add_argument("--output-root", type=Path, default=Path(".local/geography/candidates"))
    process.add_argument("--invalid-policy", choices=("reject", "quarantine"), default="reject")
    process.add_argument("--repair-authorization", type=Path,
                         help="explicit versioned authorization for the single Selvíria repair")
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
                                     invalid_policy=args.invalid_policy,
                                     repair_authorization_path=args.repair_authorization)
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
