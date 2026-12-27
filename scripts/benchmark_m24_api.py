#!/usr/bin/env python3
"""Synthetic-only HTTP benchmark for the M2.4 analytics API.

Creates a uniquely named database in an explicitly disposable PostgreSQL
server, loads the existing synthetic M2.3 approval fixture, starts local
Uvicorn, measures the four M2.4 routes, then drops the database and temporary
login roles. No application DSN or current release is accepted.
"""
from __future__ import annotations

import argparse
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timezone
import json
import math
import os
from pathlib import Path
import platform
import socket
import statistics
import subprocess
import sys
import time
from urllib.error import HTTPError, URLError
from urllib.parse import urlencode, urlsplit, urlunsplit
from urllib.request import Request, urlopen
from uuid import uuid4

ROOT = Path(__file__).resolve().parents[1]


def percentile(values: list[float], fraction: float) -> float:
    if not values:
        return 0.0
    if not 0 <= fraction <= 1:
        raise ValueError("fraction must be between zero and one")
    ordered = sorted(values)
    return ordered[max(0, math.ceil(len(ordered) * fraction) - 1)]


def dsn_for_database(dsn: str, name: str) -> str:
    parts = urlsplit(dsn)
    return urlunsplit((parts.scheme, parts.netloc, "/" + name, parts.query, ""))


def dsn_with_login(dsn: str, login: str) -> str:
    parts = urlsplit(dsn)
    host = parts.netloc.rsplit("@", 1)[-1]
    return urlunsplit(("postgresql", f"{login}:fixture_only@{host}", parts.path, "", ""))


def ensure_login_roles(dsn: str, suffix: str) -> tuple[str, str]:
    import psycopg
    from psycopg import sql

    approver = f"sus360_m24_{suffix}_approver"
    reader = f"sus360_m24_{suffix}_reader"
    with psycopg.connect(dsn) as conn:
        for login, role in ((approver, "sus360_release_approver"),
                            (reader, "sus360_api_reader")):
            if not conn.execute("SELECT 1 FROM pg_roles WHERE rolname=%s", (role,)).fetchone():
                conn.execute(sql.SQL("CREATE ROLE {} NOLOGIN").format(sql.Identifier(role)))
            conn.execute(sql.SQL("CREATE ROLE {} LOGIN PASSWORD 'fixture_only'").format(
                sql.Identifier(login)))
            conn.execute(sql.SQL("GRANT {} TO {}").format(
                sql.Identifier(role), sql.Identifier(login)))
    return approver, reader


def create_synthetic_release(dsn: str, approver_login: str, tag: str) -> tuple[str, str]:
    import psycopg
    from sus360.approval import approve
    from sus360.serving import migrate

    sys.path.insert(0, str(ROOT / "tests"))
    from test_approval import EVIDENCE_TEXT, synthetic_candidate, synthetic_catalog

    migrate(dsn, postgis=False)
    with psycopg.connect(dsn) as conn:
        candidate_id = synthetic_candidate(conn, tag)
    approval = approve(dsn_with_login(dsn, approver_login), candidate_id=candidate_id,
                       approval_evidence=EVIDENCE_TEXT,
                       catalog_metadata=synthetic_catalog(tag),
                       approver="synthetic-m24-benchmark")
    with psycopg.connect(dsn) as conn:
        observation_id = conn.execute(
            "SELECT observation_id FROM serving.approved_observations "
            "WHERE release_id=%s ORDER BY observation_id LIMIT 1",
            (approval["release_id"],)).fetchone()[0]
    return approval["release_id"], str(observation_id)


def request_once(url: str, timeout: float) -> tuple[float, int | None, str | None, str | None]:
    start = time.perf_counter()
    try:
        with urlopen(Request(url, headers={"Accept": "application/json"}), timeout=timeout) as response:
            response.read()
            return (time.perf_counter() - start) * 1000, response.status, None, None
    except HTTPError as exc:
        body = exc.read()
        try:
            code = json.loads(body).get("code")
        except (ValueError, AttributeError):
            code = None
        return (time.perf_counter() - start) * 1000, exc.code, None, code
    except (URLError, TimeoutError, OSError) as exc:
        return (time.perf_counter() - start) * 1000, None, type(exc).__name__, None


def wait_ready(base_url: str, process: subprocess.Popen, timeout: float = 20):
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if process.poll() is not None:
            raise RuntimeError("Uvicorn exited before readiness")
        _, status, _, _ = request_once(base_url + "/health/ready", 1)
        if status == 200:
            return
        time.sleep(.1)
    raise TimeoutError("API readiness timed out")


def response_matches(status: int | None, transport_error: str | None,
                     problem_code: str | None, expected_status: int,
                     expected_problem_code: str | None = None) -> bool:
    return (transport_error is None and status == expected_status
            and (expected_problem_code is None or problem_code == expected_problem_code))


def measure(name: str, url: str, expected_status: int,
            count: int, warmup: int, concurrency: int, timeout: float,
            expected_problem_code: str | None = None, requester=request_once) -> dict:
    with ThreadPoolExecutor(max_workers=concurrency) as pool:
        warmup_responses = list(pool.map(lambda _: requester(url, timeout), range(warmup)))
        start = time.perf_counter()
        responses = list(pool.map(lambda _: requester(url, timeout), range(count)))
        elapsed = time.perf_counter() - start
    timings = [row[0] for row in responses]
    statuses: dict[str, int] = {}
    problem_codes: dict[str, int] = {}
    errors = 0
    for _, status, transport_error, problem_code in responses:
        key = str(status) if status is not None else "transport_error:" + str(transport_error)
        statuses[key] = statuses.get(key, 0) + 1
        if problem_code:
            problem_codes[problem_code] = problem_codes.get(problem_code, 0) + 1
        if not response_matches(status, transport_error, problem_code,
                                expected_status, expected_problem_code):
            errors += 1
    warmup_errors = sum(not response_matches(status, transport_error, problem_code,
                                             expected_status, expected_problem_code)
                        for _, status, transport_error, problem_code in warmup_responses)
    return {
        "endpoint": name, "expected_status": expected_status,
        "expected_problem_code": expected_problem_code,
        "measured_requests": count, "warmup_requests": warmup,
        "elapsed_seconds": round(elapsed, 6),
        "latency_ms_mean": round(statistics.fmean(timings), 3),
        "latency_ms_p50": round(percentile(timings, .50), 3),
        "latency_ms_p95": round(percentile(timings, .95), 3),
        "latency_ms_p99": round(percentile(timings, .99), 3),
        "throughput_requests_per_second": round(count / elapsed, 3) if elapsed else 0,
        "errors": errors, "error_rate": round(errors / count, 6),
        "warmup_errors": warmup_errors, "statuses": statuses,
        "problem_codes": problem_codes,
    }


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--requests", type=int, default=200)
    parser.add_argument("--warmup", type=int, default=20)
    parser.add_argument("--concurrency", type=int, default=4)
    parser.add_argument("--timeout", type=float, default=5)
    parser.add_argument("--output", type=Path)
    args = parser.parse_args()
    if args.requests < 1 or args.warmup < 0 or args.concurrency < 1 or args.timeout <= 0:
        parser.error("requests/concurrency/timeout must be positive; warmup must be non-negative")
    admin_dsn = os.getenv("SUS360_BENCH_ADMIN_DSN")
    if not admin_dsn:
        parser.error("set SUS360_BENCH_ADMIN_DSN to the postgres database of a disposable server")
    parts = urlsplit(admin_dsn)
    if parts.path.lstrip("/") != "postgres" or parts.username not in ("", "postgres"):
        parser.error("admin DSN must use the disposable container postgres role and database")

    import psycopg
    suffix = uuid4().hex[:10]
    db_name = "sus360_m24_bench_" + suffix
    target_dsn = dsn_for_database(admin_dsn, db_name)
    approver_login = f"sus360_m24_{suffix}_approver"
    reader_login = f"sus360_m24_{suffix}_reader"
    payload = {
        "benchmark": "360SUS M2.4 analytics HTTP endpoints",
        "synthetic_only": True, "database": db_name,
        "started_at_utc": datetime.now(timezone.utc).isoformat(),
        "conditions": {"python": platform.python_version(), "platform": platform.platform(),
                       "postgres_version": None, "requests_per_endpoint": args.requests,
                       "warmup_per_endpoint": args.warmup, "concurrency": args.concurrency,
                       "timeout_seconds": args.timeout,
                       "transport": "HTTP loopback; FastAPI/Uvicorn + disposable PostgreSQL"},
        "fixture": {"territories": 4, "approved_indicators": 3, "sources": 2,
                    "approved_observations": 6},
        "endpoints": [],
    }
    process = None
    try:
        with psycopg.connect(admin_dsn, autocommit=True, connect_timeout=3) as admin:
            admin.execute(f'CREATE DATABASE "{db_name}"')
        with psycopg.connect(target_dsn) as conn:
            payload["conditions"]["postgres_version"] = conn.execute(
                "SHOW server_version").fetchone()[0]
        approver_login, reader_login = ensure_login_roles(target_dsn, suffix)
        release_id, observation_id = create_synthetic_release(
            target_dsn, approver_login, "synthetic-m24-benchmark-" + suffix)
        payload["fixture"]["release_id"] = release_id
        payload["fixture"]["sample_observation_id"] = observation_id

        with socket.socket() as listener:
            listener.bind(("127.0.0.1", 0))
            port = listener.getsockname()[1]
        base_url = f"http://127.0.0.1:{port}"
        env = os.environ.copy()
        env["SUS360_DATABASE_URL"] = dsn_with_login(target_dsn, reader_login)
        process = subprocess.Popen(
            [sys.executable, "-m", "uvicorn", "sus360.api:app", "--host", "127.0.0.1",
             "--port", str(port), "--log-level", "warning"],
            cwd=ROOT, env=env, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
        wait_ready(base_url, process)
        common = [("release_id", release_id), ("year", "2024")]
        comparison = common + [("territory_ids", "3170206"), ("territory_ids", "5208707"),
                               ("indicator_id", "I06")]
        ranking = common + [("indicator_id", "I06"), ("scope_id", "two_municipality_pilot"),
                            ("level", "municipality"), ("direction", "desc")]
        map_params = common + [("indicator_id", "I06"), ("scope_id", "two_municipality_pilot")]
        routes = [
            ("GET /v1/territories/{territory_id}/profile",
             "/v1/territories/5208707/profile?" + urlencode(common), 200, None),
            ("GET /v1/comparisons", "/v1/comparisons?" + urlencode(comparison), 200, None),
            ("GET /v1/rankings", "/v1/rankings?" + urlencode(ranking), 200, None),
            ("GET /v1/maps", "/v1/maps?" + urlencode(map_params + [("level", "municipality")]),
             409, "GEOMETRY_UNAVAILABLE"),
        ]
        for name, path, expected_status, expected_problem_code in routes:
            payload["endpoints"].append(measure(name, base_url + path, expected_status,
                args.requests, args.warmup, args.concurrency, args.timeout,
                expected_problem_code=expected_problem_code))
    finally:
        if process is not None:
            process.terminate()
            try:
                process.wait(timeout=5)
            except subprocess.TimeoutExpired:
                process.kill()
                process.wait(timeout=5)
        with psycopg.connect(admin_dsn, autocommit=True, connect_timeout=3) as admin:
            admin.execute(f'DROP DATABASE IF EXISTS "{db_name}" WITH (FORCE)')
            from psycopg import sql
            admin.execute(sql.SQL("DROP ROLE IF EXISTS {}, {}").format(
                sql.Identifier(approver_login), sql.Identifier(reader_login)))

    payload["finished_at_utc"] = datetime.now(timezone.utc).isoformat()
    encoded = json.dumps(payload, indent=2, sort_keys=True) + "\n"
    if args.output:
        args.output.parent.mkdir(parents=True, exist_ok=True)
        args.output.write_text(encoded, encoding="utf-8")
    print(encoded, end="")
    return 1 if any(row["errors"] or row["warmup_errors"] for row in payload["endpoints"]) else 0


if __name__ == "__main__":
    raise SystemExit(main())
