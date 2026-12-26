#!/usr/bin/env python3
"""Small sequential API benchmark; reports timings and HTTP error rate."""
from __future__ import annotations

import argparse
import json
import math
import os
import platform
import statistics
import time
from urllib.error import HTTPError, URLError
from urllib.request import Request, urlopen
from urllib.parse import urlencode


def percentile(values: list[float], fraction: float) -> float:
    if not 0 <= fraction <= 1:
        raise ValueError("fraction must be between 0 and 1")
    ordered = sorted(values)
    if not ordered:
        return 0.0
    index = max(0, math.ceil(len(ordered) * fraction) - 1)
    return ordered[index]


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--base-url", default="http://127.0.0.1:8000")
    parser.add_argument("--requests", type=int, default=100)
    parser.add_argument("--release-id", help="also benchmark the observations endpoint")
    parser.add_argument("--territory-id")
    parser.add_argument("--indicator-id", default="I07")
    parser.add_argument("--year", type=int, default=2024)
    parser.add_argument("--data-volume", default="not measured")
    parser.add_argument("--postgres-version", default="not recorded")
    parser.add_argument("--fixture-rows", type=int, default=0)
    args = parser.parse_args()
    if args.requests < 1:
        parser.error("--requests must be positive")
    routes = [("releases", "/v1/releases?limit=20")]
    if args.release_id:
        if not args.territory_id:
            parser.error("--territory-id is required with --release-id")
        query = urlencode({"release_id": args.release_id, "territory_id": args.territory_id,
                           "indicator_id": args.indicator_id, "year_from": args.year,
                           "year_to": args.year, "limit": 50})
        routes.append(("observations", "/v1/observations?" + query))
    print(json.dumps({"python": platform.python_version(), "platform": platform.platform(),
                      "base_url": args.base_url, "requests_per_endpoint": args.requests,
                      "data_volume": args.data_volume, "fixture_rows": args.fixture_rows,
                      "postgres_version": args.postgres_version,
                      "api_pool_max": os.getenv("SUS360_API_POOL_MAX", "4"),
                      "statement_timeout_ms": os.getenv("SUS360_API_STATEMENT_TIMEOUT_MS", "2000"),
                      "mode": "sequential; no warm-up; HTTP timings include client/network"},
                     indent=2))
    failed = False
    for name, route in routes:
        timings: list[float] = []
        errors = 0
        statuses: dict[str, int] = {}
        for _ in range(args.requests):
            start = time.perf_counter()
            try:
                req = Request(args.base_url.rstrip("/") + route, headers={"Accept": "application/json"})
                with urlopen(req, timeout=10) as response:
                    response.read()
                    statuses[str(response.status)] = statuses.get(str(response.status), 0) + 1
                    if response.status >= 400:
                        errors += 1
            except HTTPError as exc:
                exc.read()
                statuses[str(exc.code)] = statuses.get(str(exc.code), 0) + 1
                errors += 1
            except (URLError, TimeoutError, OSError):
                statuses["transport_error"] = statuses.get("transport_error", 0) + 1
                errors += 1
            timings.append((time.perf_counter() - start) * 1000)
        result = {"endpoint": name, "requests": args.requests,
                  "latency_ms_mean": round(statistics.fmean(timings), 3),
                  "latency_ms_p50": round(percentile(timings, .50), 3),
                  "latency_ms_p95": round(percentile(timings, .95), 3),
                  "latency_ms_p99": round(percentile(timings, .99), 3),
                  "errors": errors, "error_rate": errors / args.requests, "statuses": statuses}
        print(json.dumps(result, indent=2))
        failed |= errors > 0
    return 1 if failed else 0


if __name__ == "__main__":
    raise SystemExit(main())
