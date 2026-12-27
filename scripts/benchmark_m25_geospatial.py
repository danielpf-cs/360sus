#!/usr/bin/env python3
"""Reproducible M2.5 GeoJSON/API benchmark against an explicitly supplied test API."""
from __future__ import annotations

import argparse
from concurrent.futures import ThreadPoolExecutor, as_completed
import gzip
import hashlib
import json
import os
from pathlib import Path
import re
import statistics
import time
from urllib.error import HTTPError, URLError
from urllib.parse import parse_qs, urlsplit
from urllib.request import Request, urlopen

from sus360.geospatial import verify_candidate

PILOT_MUNICIPALITIES = frozenset({"5208707", "3170206"})


def percentile(values: list[float], percent: float) -> float | None:
    if not values:
        return None
    ordered = sorted(values)
    position = (len(ordered) - 1) * percent / 100
    lower = int(position)
    upper = min(lower + 1, len(ordered) - 1)
    fraction = position - lower
    return ordered[lower] * (1 - fraction) + ordered[upper] * fraction


def validate_response(endpoint: str, status: int, content_type: str, body: bytes,
                      geo_version: str, release_id: str | None = None):
    if status != 200:
        return False, f"http_status_{status}", None, 0
    expected_type = "application/geo+json" if endpoint == "features" else "application/json"
    if content_type.split(";", 1)[0].strip().lower() != expected_type:
        return False, "content_type_mismatch", None, 0
    try:
        payload = json.loads(body)
    except (UnicodeDecodeError, json.JSONDecodeError):
        return False, "invalid_json", None, 0
    if endpoint == "versions":
        versions = payload.get("data") if isinstance(payload, dict) else None
        if (not isinstance(versions, list) or not versions
                or any(not isinstance(item, dict)
                       or not isinstance(item.get("geo_version"), str)
                       or not re.fullmatch(r"[0-9a-f]{64}", str(item.get("manifest_sha256", "")))
                       or not isinstance(item.get("feature_count"), int)
                       or item["feature_count"] <= 0 for item in versions)
                or len({item["geo_version"] for item in versions}) != len(versions)
                or not any(item["geo_version"] == geo_version for item in versions)):
            return False, "version_missing_from_catalog", payload, 0
        return True, None, payload, len(versions)
    if endpoint == "territories":
        territories = payload.get("data") if isinstance(payload, dict) else None
        if (not isinstance(payload, dict) or payload.get("geo_version") != geo_version
                or not isinstance(territories, list) or not territories):
            return False, "territory_fixture_empty_or_version_mismatch", payload, 0
        ids = [item.get("id") for item in territories if isinstance(item, dict)]
        if (len(ids) != len(territories) or any(not isinstance(item, str) for item in ids)
                or len(set(ids)) != len(ids) or not PILOT_MUNICIPALITIES <= set(ids)
                or any(item.get("level") != "municipality" for item in territories)):
            return False, "territory_identity_invalid", payload, 0
        return True, None, payload, len(territories)
    if endpoint == "features":
        features = payload.get("features") if isinstance(payload, dict) else None
        if (not isinstance(payload, dict) or payload.get("type") != "FeatureCollection"
                or payload.get("geo_version") not in (None, geo_version)
                or not isinstance(features, list) or not features):
            return False, "feature_collection_empty_or_invalid", payload, 0
        ids = [item.get("id") for item in features if isinstance(item, dict)]
        if (len(ids) != len(features) or any(not isinstance(item, str) for item in ids)
                or len(set(ids)) != len(ids) or set(ids) != PILOT_MUNICIPALITIES
                or any(item.get("type") != "Feature"
                       or not isinstance(item.get("properties"), dict)
                       or item.get("properties", {}).get("territory_id") != item.get("id")
                       or not isinstance(item.get("geometry"), dict)
                       or item.get("geometry", {}).get("type") not in {"Polygon", "MultiPolygon"}
                       or not item.get("geometry", {}).get("coordinates") for item in features)):
            return False, "feature_identity_or_geometry_invalid", payload, 0
        return True, None, payload, len(features)
    if endpoint == "maps":
        data = payload.get("data") if isinstance(payload, dict) else None
        geometry = data.get("geometry") if isinstance(data, dict) else None
        cells = data.get("cells") if isinstance(data, dict) else None
        if (not isinstance(payload, dict) or str(payload.get("release_id")) != release_id
                or not isinstance(geometry, dict) or geometry.get("geo_version") != geo_version
                or geometry.get("level") != "municipality"
                or not isinstance(geometry.get("url"), str)
                or not re.fullmatch(r"[0-9a-f]{64}", str(geometry.get("sha256", "")))
                or not isinstance(cells, list) or not cells):
            return False, "map_fixture_or_manifest_invalid", payload, 0
        cell_ids = [item.get("territory_id") for item in cells if isinstance(item, dict)]
        if (len(cell_ids) != len(cells) or len(set(cell_ids)) != len(cell_ids)
                or set(cell_ids) != PILOT_MUNICIPALITIES
                or any(item.get("status") not in {"observed", "missing", "suppressed"}
                       for item in cells)):
            return False, "map_outside_pilot", payload, len(cells)
        parsed = urlsplit(geometry["url"])
        query = parse_qs(parsed.query)
        if (parsed.path != f"/v1/geographies/{geo_version}/features"
                or query.get("level") != ["municipality"]
                or query.get("simplification") != ["low"]
                or set(query.get("territory_ids", [])) != {"5208707", "3170206"}):
            return False, "map_geometry_url_not_pilot_scoped", payload, len(cells)
        return True, None, payload, len(cells)
    return False, "unknown_endpoint", None, 0


def request_one(url: str, timeout: float, endpoint: str, geo_version: str,
                release_id: str | None = None):
    started = time.perf_counter()
    try:
        request = Request(url, headers={"Accept-Encoding": "gzip"})
        with urlopen(request, timeout=timeout) as response:
            wire = response.read()
            decoded = gzip.decompress(wire) if response.headers.get("Content-Encoding") == "gzip" else wire
            elapsed = (time.perf_counter() - started) * 1000
            ok, error, payload, item_count = validate_response(
                endpoint, response.status, response.headers.get("Content-Type", ""),
                decoded, geo_version, release_id)
            return {"ok": ok, "status": response.status,
                    "latency_ms": elapsed, "wire_bytes": len(wire),
                    "decoded_bytes": len(decoded), "error": error, "payload": payload,
                    "body": decoded,
                    "item_count": item_count, "started_at": started,
                    "completed_at": time.perf_counter()}
    except HTTPError as exc:
        return {"ok": False, "status": exc.code,
                "latency_ms": (time.perf_counter() - started) * 1000,
                "wire_bytes": 0, "decoded_bytes": 0, "error": f"http_status_{exc.code}",
                "payload": None, "body": b"", "item_count": 0,
                "started_at": started, "completed_at": time.perf_counter()}
    except (URLError, TimeoutError, OSError, EOFError):
        return {"ok": False, "status": None,
                "latency_ms": (time.perf_counter() - started) * 1000,
                "wire_bytes": 0, "decoded_bytes": 0, "error": "transport_error",
                "payload": None, "body": b"", "item_count": 0,
                "started_at": started, "completed_at": time.perf_counter()}


def validate_map_geometry_pair(map_payload: dict, features_body: bytes) -> str | None:
    try:
        data = map_payload["data"]
        geometry = data["geometry"]
        if hashlib.sha256(features_body).hexdigest() != geometry["sha256"]:
            return "map_geometry_hash_mismatch"
        feature_collection = json.loads(features_body)
        feature_ids = {feature["id"] for feature in feature_collection["features"]}
        cell_ids = {cell["territory_id"] for cell in data["cells"]}
        if cell_ids != PILOT_MUNICIPALITIES or feature_ids != PILOT_MUNICIPALITIES:
            return "map_cell_geometry_join_mismatch"
    except (KeyError, TypeError, ValueError):
        return "map_geometry_pair_invalid"
    return None


def api_benchmark(base_url: str, geo_version: str, release_id: str, request_count: int,
                  concurrency: int, timeout: float):
    endpoints = {
        "versions": f"{base_url}/v1/geographies",
        "territories": (f"{base_url}/v1/geographies/{geo_version}/territories"
                        "?level=municipality"),
        "features": (f"{base_url}/v1/geographies/{geo_version}/features"
                     "?level=municipality&simplification=low"
                     "&territory_ids=3170206&territory_ids=5208707"),
        "maps": (f"{base_url}/v1/maps?release_id={release_id}&indicator_id=I07&year=2024"
                 "&scope_id=two_municipality_pilot&level=municipality"),
    }
    if request_count < len(endpoints):
        raise ValueError("requests must include at least one request for each of four endpoints")
    if concurrency < 1 or concurrency > 4:
        raise ValueError("concurrency must be between 1 and 4")
    names = list(endpoints)
    work = [(names[index % len(names)], endpoints[names[index % len(names)]])
            for index in range(request_count)]
    started = time.perf_counter()
    results = []
    with ThreadPoolExecutor(max_workers=concurrency) as executor:
        futures = {executor.submit(request_one, url, timeout, name, geo_version, release_id): name
                   for name, url in work}
        for future in as_completed(futures):
            endpoint = futures[future]
            result = future.result()
            result["endpoint"] = endpoint
            results.append(result)
    feature_responses = [item for item in results if item["endpoint"] == "features" and item["ok"]]
    for map_response in (item for item in results if item["endpoint"] == "maps" and item["ok"]):
        if not feature_responses:
            map_response["ok"] = False
            map_response["error"] = "map_geometry_response_missing"
            continue
        for feature_response in feature_responses:
            pair_error = validate_map_geometry_pair(map_response["payload"], feature_response["body"])
            if pair_error:
                map_response["ok"] = False
                map_response["error"] = pair_error
                break
    elapsed = time.perf_counter() - started
    def summarize(items):
        good = sum(item["ok"] for item in items)
        times = [item["latency_ms"] for item in items]
        duration = (max(item["completed_at"] for item in items)
                    - min(item["started_at"] for item in items)) if items else 0
        return {"p50_ms": percentile(times, 50), "p95_ms": percentile(times, 95),
                "p99_ms": percentile(times, 99),
                "mean_ms": statistics.fmean(times) if times else None,
                "request_count": len(items), "error_count": len(items) - good,
                "error_rate": (len(items) - good) / len(items) if items else None,
                "throughput_requests_per_second": len(items) / duration if duration else None,
                "wire_bytes_total": sum(item["wire_bytes"] for item in items),
                "decoded_bytes_total": sum(item["decoded_bytes"] for item in items)}
    per_endpoint = {name: summarize([item for item in results if item["endpoint"] == name])
                    for name in endpoints}
    overall = summarize(results)
    return {"conditions": {"requests": request_count, "concurrency": concurrency,
                           "timeout_seconds": timeout, "elapsed_seconds": elapsed,
                           "endpoints": endpoints},
            "measurements": {"overall": overall, "per_endpoint": per_endpoint},
            "status_counts": {str(status): sum(item["status"] == status for item in results)
                              for status in sorted({item["status"] for item in results}, key=str)}}


def postgis_query_benchmark(dsn: str, geo_version: str, concurrency: int):
    import psycopg
    results = []
    def one():
        started = time.perf_counter()
        with psycopg.connect(dsn, connect_timeout=3) as conn:
            conn.execute("SET TRANSACTION READ ONLY")
            rows = conn.execute("""SELECT territory_id,feature_sha256,
                       ST_IsValid(geom),NOT ST_IsEmpty(geom),ST_SRID(geom)
                FROM serving.public_territory_geometries
                WHERE geo_version=%s AND territory_id = ANY(%s)
                ORDER BY territory_id""", (geo_version, sorted(PILOT_MUNICIPALITIES))).fetchall()
        ids = {row[0] for row in rows}
        hashes_valid = all(re.fullmatch(r"[0-9a-f]{64}", str(row[1])) for row in rows)
        geometry_valid = all(row[2] is True and row[3] is True and row[4] == 4326 for row in rows)
        ok = ids == PILOT_MUNICIPALITIES and len(rows) == 2 and hashes_valid and geometry_valid
        return {"ok": ok, "latency_ms": (time.perf_counter() - started) * 1000,
                "feature_count": len(rows), "territory_ids": sorted(ids),
                "hashes_valid": hashes_valid, "geometries_valid": geometry_valid,
                "error": None if ok else "postgis_pilot_fixture_incomplete_or_invalid"}
    started = time.perf_counter()
    with ThreadPoolExecutor(max_workers=concurrency) as executor:
        for future in as_completed([executor.submit(one) for _ in range(concurrency)]):
            try:
                results.append(future.result())
            except Exception as exc:
                results.append({"ok": False, "latency_ms": None, "feature_count": 0,
                                "error": type(exc).__name__})
    elapsed = time.perf_counter() - started
    latencies = [item["latency_ms"] for item in results if item["latency_ms"] is not None]
    if not results or any((item.get("territory_ids"), item["feature_count"])
                          != (results[0].get("territory_ids"), results[0]["feature_count"])
                          for item in results):
        consistent_count = False
    else:
        consistent_count = (results[0]["feature_count"] == 2
                            and results[0].get("territory_ids") == sorted(PILOT_MUNICIPALITIES))
    return {"conditions": {"queries": concurrency, "concurrency": concurrency,
                           "elapsed_seconds": elapsed,
                           "query": "version filter + exact pilot municipality identities + valid EPSG:4326 geometries"},
            "measurements": {"p50_ms": percentile(latencies, 50), "p95_ms": percentile(latencies, 95),
                             "p99_ms": percentile(latencies, 99),
                             "mean_ms": statistics.fmean(latencies) if latencies else None,
                             "feature_count_per_query": results[0]["feature_count"] if results else 0,
                             "error_count": sum(not item["ok"] for item in results),
                             "fixture_consistent_nonempty": consistent_count}}


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--api-url", required=True, help="Base URL of an API backed by a disposable PostGIS DB")
    parser.add_argument("--geo-version", required=True)
    parser.add_argument("--release-id", required=True, help="Approved synthetic release in the disposable DB")
    parser.add_argument("--requests", type=int, default=120)
    parser.add_argument("--concurrency", type=int, default=4)
    parser.add_argument("--timeout", type=float, default=10)
    parser.add_argument("--candidate", type=Path, help="Optional verified local Silver candidate")
    parser.add_argument("--postgis-dsn", help="Optional disposable PostGIS DSN; requires explicit confirmation")
    parser.add_argument("--confirm-disposable", action="store_true")
    parser.add_argument("--output", type=Path, default=Path("360sus-M2.5-benchmark.json"))
    args = parser.parse_args()
    if args.requests < 4 or not 1 <= args.concurrency <= 4 or args.timeout <= 0:
        parser.error("requests must be at least 4, concurrency 1..4, timeout positive")
    if args.postgis_dsn and not args.confirm_disposable:
        parser.error("--postgis-dsn requires --confirm-disposable")
    api_result = api_benchmark(args.api_url.rstrip("/"), args.geo_version, args.release_id,
                               args.requests, args.concurrency, args.timeout)
    result = {"benchmark": "360SUS M2.5 geospatial", "api": api_result,
        "candidate": None, "postgis": None}
    if args.candidate:
        manifest = verify_candidate(args.candidate)
        result["candidate"] = {"candidate_id": manifest["candidate_id"],
                               "source_feature_counts": manifest["feature_counts"],
                               "artifact_metrics": manifest["artifact_metrics"]}
    if args.postgis_dsn:
        result["postgis"] = postgis_query_benchmark(args.postgis_dsn, args.geo_version, args.concurrency)
    result["ok"] = (api_result["measurements"]["overall"]["error_count"] == 0
                    and all(item["request_count"] > 0
                            for item in api_result["measurements"]["per_endpoint"].values())
                    and (result["postgis"] is None
                         or (result["postgis"]["measurements"]["error_count"] == 0
                             and result["postgis"]["measurements"]["fixture_consistent_nonempty"])))
    result["environment"] = {"python": os.sys.version, "api_url": args.api_url,
                             "geography_version": args.geo_version}
    args.output.write_text(json.dumps(result, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    print(args.output)
    return 0 if result["ok"] else 1


if __name__ == "__main__":
    raise SystemExit(main())
