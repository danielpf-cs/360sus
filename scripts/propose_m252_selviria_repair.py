#!/usr/bin/env python3
"""Build an audit-only geometry repair proposal for IBGE municipality 5007802.

This command never changes the candidate, Bronze archives, or a database. It
verifies source lineage and writes a separate proposal JSON containing both the
original quarantined feature and the proposed make_valid geometry.
"""
from __future__ import annotations

import argparse
import importlib.metadata
import json
import platform
from pathlib import Path
import tempfile
import zipfile

from sus360.bronze import digest
from sus360.geospatial import (SOURCES, _geometry_fingerprint,
                               _iter_quarantine_collection, canonical_json,
                               sha256_file, verify_candidate)


TARGET_CODE = "5007802"
TARGET_UF = "50"


def source_payload(bronze_root: Path, kind: str, expected_sha: str) -> Path:
    base = bronze_root / "snapshots" / "ibge-mmd-2024" / kind
    matches = []
    for manifest_path in base.glob("*/manifest.json"):
        manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
        payload = manifest_path.parent / "payload.zip"
        if (manifest.get("source_url") == SOURCES[kind]["url"]
                and manifest.get("payload_sha256") == expected_sha
                and payload.is_file() and sha256_file(payload) == expected_sha):
            matches.append(payload)
    if len(matches) != 1:
        raise ValueError(f"expected one verified Bronze payload for {kind}")
    return matches[0]


def extract_verified_zip(payload: Path, target: Path) -> None:
    target.mkdir(parents=True, exist_ok=True)
    with zipfile.ZipFile(payload) as archive:
        for member in archive.infolist():
            resolved = (target / member.filename).resolve()
            if target.resolve() not in resolved.parents and resolved != target.resolve():
                raise ValueError("Bronze archive contains a path outside its extraction root")
        archive.extractall(target)


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--candidate", type=Path, required=True)
    parser.add_argument("--bronze-root", type=Path, required=True)
    parser.add_argument("--output", type=Path, required=True)
    args = parser.parse_args(argv)

    import geopandas as gpd
    from pyproj import Geod, Transformer
    import shapely
    from shapely import make_valid
    from shapely.geometry import mapping, shape
    from shapely.ops import transform as transform_geometry
    from shapely.validation import explain_validity

    candidate = args.candidate.resolve(strict=True)
    bronze_root = args.bronze_root.resolve(strict=True)
    manifest_path = candidate / "manifest.json"
    quarantine_path = candidate / "quarantine/invalid.geojson"
    manifest_sha_before = sha256_file(manifest_path)
    quarantine_sha_before = sha256_file(quarantine_path)
    manifest = verify_candidate(candidate)
    if manifest["candidate_id"] != candidate.name:
        raise ValueError("candidate path and manifest identity differ")
    if manifest["processing_version"] != "m25-geo-v2":
        raise ValueError("the proposal requires the reviewed national v3 candidate")
    matches = [row for row in _iter_quarantine_collection(
        quarantine_path, manifest["processing_version"])
        if row.get("source_kind") == "municipality" and row.get("source_code") == TARGET_CODE]
    if len(matches) != 1:
        raise ValueError("candidate must contain exactly one quarantine record for Selvíria")
    record = matches[0]
    original_feature = record["feature"]
    properties = original_feature.get("properties")
    if (not isinstance(properties, dict) or str(properties.get("CD_MUN")) != TARGET_CODE
            or str(properties.get("CD_UF")) != TARGET_UF or properties.get("NM_MUN") != "Selvíria"
            or record.get("reason") != "GEOMETRY_INVALID"):
        raise ValueError("quarantine payload identity or reason does not match Selvíria/MS")
    original = shape(original_feature["geometry"])
    if original.is_valid or explain_validity(original) != "Hole lies outside shell[-52.1138987 -20.1245774]":
        raise ValueError("the reviewed invalid geometry signature changed")

    source_hashes = manifest["identity"]["source_hashes"]
    municipality_zip = source_payload(bronze_root, "municipality", source_hashes["municipality"])
    state_zip = source_payload(bronze_root, "state", source_hashes["state"])
    with tempfile.TemporaryDirectory(prefix="sus360-m252-selviria-audit-") as temporary:
        temp_root = Path(temporary)
        municipality_root, state_root = temp_root / "municipality", temp_root / "state"
        extract_verified_zip(municipality_zip, municipality_root)
        extract_verified_zip(state_zip, state_root)
        municipality_shp = next(municipality_root.rglob(SOURCES["municipality"]["shapefile"]))
        state_shp = next(state_root.rglob(SOURCES["state"]["shapefile"]))
        municipalities = gpd.read_file(municipality_shp, engine="pyogrio", where="CD_UF = '50'")
        states = gpd.read_file(state_shp, engine="pyogrio", where="CD_UF = '50'")
        if len(municipalities) != 79 or len(states) != 1:
            raise ValueError("2024 source UF inventory does not match the expected 79 municipalities and one state")
        source_row = municipalities.loc[municipalities["CD_MUN"].astype(str) == TARGET_CODE]
        if len(source_row) != 1 or source_row.iloc[0].geometry.wkb != original.wkb:
            raise ValueError("quarantined geometry bytes do not match the selected 2024 Bronze feature")
        state_geometry = states.iloc[0].geometry
        # A source-side spatial filter reads only features whose envelopes can
        # meet Selvíria, including municipalities in other UFs.
        cross_uf = gpd.read_file(municipality_shp, engine="pyogrio", bbox=original.bounds)
        neighbor_rows = []
        for _, row in municipalities.iterrows():
            code = str(row["CD_MUN"])
            if code == TARGET_CODE:
                continue
            geometry = row.geometry
            if geometry is None or geometry.is_empty or not geometry.is_valid:
                raise ValueError(f"same-UF neighbor {code} is invalid; topology comparison is inconclusive")
            neighbor_rows.append((code, str(row["NM_MUN"]), geometry))
        cross_uf_neighbors = []
        for _, row in cross_uf.iterrows():
            code = str(row["CD_MUN"])
            if str(row["CD_UF"]) == "50" or code == TARGET_CODE:
                continue
            geometry = row.geometry
            if geometry is None or geometry.is_empty or not geometry.is_valid:
                raise ValueError(f"cross-UF neighbor {code} is invalid; topology comparison is inconclusive")
            cross_uf_neighbors.append((code, str(row["NM_MUN"]), geometry))

    proposed = make_valid(original, method="linework", keep_collapsed=True)
    if proposed.is_empty or not proposed.is_valid or proposed.geom_type not in {"Polygon", "MultiPolygon"}:
        raise ValueError("linework make_valid did not yield valid polygonal geometry")
    transformer = Transformer.from_crs("EPSG:4674", "EPSG:4326", always_xy=True)
    proposed_wgs84 = transform_geometry(transformer.transform, proposed)
    geod = Geod(ellps="GRS80")

    def geodesic_area(geometry) -> float:
        return abs(geod.geometry_area_perimeter(geometry)[0])

    original_area = geodesic_area(original)
    proposed_area = geodesic_area(proposed)
    components = list(proposed.geoms) if hasattr(proposed, "geoms") else [proposed]
    shared_boundaries = []
    overlaps = []
    all_neighbor_rows = neighbor_rows + cross_uf_neighbors
    for code, name, neighbor in all_neighbor_rows:
        intersection = proposed.intersection(neighbor)
        if intersection.area > 1e-12:
            overlaps.append({"ibge_code": code, "name": name,
                             "area_degrees_squared": intersection.area,
                             "geodesic_area_m2_grs80": geodesic_area(intersection)})
        if proposed.touches(neighbor):
            shared = proposed.boundary.intersection(neighbor.boundary)
            shared_length = abs(geod.geometry_length(shared)) if not shared.is_empty else 0.0
            if shared_length > 0.01:
                shared_boundaries.append({"ibge_code": code, "name": name,
                                          "shared_boundary_m": shared_length})

    boundary_delta = original.boundary.symmetric_difference(proposed.boundary)
    boundary_delta_length = (abs(geod.geometry_length(boundary_delta))
                             if not boundary_delta.is_empty else 0.0)
    contained = state_geometry.is_valid and state_geometry.covers(proposed)
    topology_pass = not overlaps and proposed.is_valid
    territory_pass = contained and len(neighbor_rows) == 78
    comparison = {
        "original": {"valid": original.is_valid, "reason": explain_validity(original),
                     "geometry_type": original.geom_type, "bounds_epsg4674": list(original.bounds),
                     "geodesic_area_m2_grs80": original_area},
        "proposed": {"valid": proposed.is_valid, "geometry_type": proposed.geom_type,
                     "polygon_parts": len(components),
                     "hole_count": sum(len(component.interiors) for component in components),
                     "bounds_epsg4674": list(proposed.bounds),
                     "geodesic_area_m2_grs80": proposed_area},
        "area_delta_m2_grs80": proposed_area - original_area,
        "relative_area_delta": abs(proposed_area - original_area) / original_area,
        "boundary_linework_symmetric_difference_length_m_grs80": boundary_delta_length,
        "same_uf_neighbors_checked": len(neighbor_rows),
        "cross_uf_neighbor_envelopes_checked": len(cross_uf_neighbors),
        "cross_uf_neighbor_codes_checked": sorted(code for code, _, _ in cross_uf_neighbors),
        "positive_overlap_area_threshold_degrees_squared": 1e-12,
        "shared_boundary_reporting_threshold_m": 0.01,
        "contained_by_ms_state": contained,
        "positive_area_overlaps_with_neighbors": overlaps,
        "shared_boundaries": shared_boundaries,
        "topology_checks_passed": topology_pass,
        "territorial_checks_passed": territory_pass,
    }
    original_fingerprint = digest(canonical_json(original_feature))
    proposal = {
        "proposal": "M2.5.2 Selvíria/MS geometry repair review",
        "status": "proposal_only_not_applied",
        "automatic_application": False,
        "human_approval_required": True,
        "candidate_id": manifest["candidate_id"],
        "geo_version": manifest["geo_version"],
        "source_version": manifest["source_version"],
        "source_archive_sha256": source_hashes["municipality"],
        "state_archive_sha256": source_hashes["state"],
        "original_quarantine_file_sha256": quarantine_sha_before,
        "original_manifest_sha256": manifest_sha_before,
        "original_feature_canonical_sha256": original_fingerprint,
        "target": {"ibge_code": TARGET_CODE, "name": "Selvíria", "uf_code": TARGET_UF,
                   "source_crs": "EPSG:4674", "candidate_crs": "EPSG:4326"},
        "method": {"name": "shapely.make_valid", "method": "linework", "keep_collapsed": True,
                   "shapely_version": shapely.__version__,
                   "geos_version": shapely.geos_version_string,
                   "geopandas_version": importlib.metadata.version("geopandas"),
                   "pyproj_version": importlib.metadata.version("pyproj"),
                   "python_version": platform.python_version()},
        "comparison": comparison,
        "preserved_original_feature": original_feature,
        "proposed_feature_epsg4674": {"type": "Feature", "id": TARGET_CODE,
                                       "properties": properties, "geometry": mapping(proposed)},
        "proposed_geometry_epsg4326": mapping(proposed_wgs84),
        "proposed_candidate_geometry_fingerprint_1e9": _geometry_fingerprint(
            json.loads(canonical_json(mapping(proposed_wgs84)))),
        "acceptance_gates": [
            "Prefer an authoritative IBGE correction if available and verify its source lineage.",
            "Confirm GEOS/Shapely method and version and retain the original Bronze bytes and hashes.",
            "Review the three polygon components and zero-hole result against source cartography.",
            "Confirm state containment and absence of positive-area overlap with all 78 MS neighbors and every cross-UF feature whose source envelope intersects Selvíria.",
            "Regenerate original/low/medium/high candidate artifacts with unchanged tolerances and rerun all fingerprints, hierarchy, topology, and PostGIS checks.",
            "Obtain explicit human approval before creating or loading any repaired candidate.",
        ],
        "candidate_mutation": "none",
    }
    if sha256_file(manifest_path) != manifest_sha_before or sha256_file(quarantine_path) != quarantine_sha_before:
        raise RuntimeError("input candidate changed while preparing the proposal")
    args.output.parent.mkdir(parents=True, exist_ok=True)
    args.output.write_bytes(canonical_json(proposal) + b"\n")
    print(json.dumps({"output": str(args.output), "candidate_id": manifest["candidate_id"],
                      "topology_checks_passed": topology_pass,
                      "territorial_checks_passed": territory_pass,
                      "proposal_only_not_applied": True}, ensure_ascii=False))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
