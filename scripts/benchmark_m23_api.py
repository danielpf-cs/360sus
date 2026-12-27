#!/usr/bin/env python3
"""Reproducible HTTP benchmark for the six M2.3 endpoints.

The script creates a uniquely named database inside an explicitly supplied,
disposable PostgreSQL server, loads only the project's synthetic approval
fixture, starts a local Uvicorn process, measures the endpoints, and drops its
database in a finally block. It never accepts an application DSN or uses the
current release from an existing database.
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
from urllib.parse import urlsplit, urlunsplit
from urllib.request import Request, urlopen
from uuid import uuid4


ROOT = Path(__file__).resolve().parents[1]


def percentile(values: list[float], fraction: float) -> float:
    if not values:
        return 0.0
    if not 0 <= fraction <= 1:
        raise ValueError("fraction must be between 0 and 1")
    ordered = sorted(values)
    return ordered[max(0, math.ceil(len(ordered) * fraction) - 1)]


def admin_database_name(dsn: str) -> str:
    name = urlsplit(dsn).path.lstrip("/")
    if name != "postgres":
        raise ValueError("SUS360_BENCH_ADMIN_DSN must connect to database 'postgres'")
    return name


def dsn_for_database(dsn: str, database: str) -> str:
    parts = urlsplit(dsn)
    return urlunsplit((parts.scheme, parts.netloc, "/" + database, parts.query, ""))


def ensure_login_roles(dsn: str, suffix: str) -> tuple[str, str]:
    import psycopg
    from psycopg import sql

    approver = f"sus360_bench_{suffix}_approver"
    reader = f"sus360_bench_{suffix}_reader"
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


def build_fixture(dsn: str, tag: str, approver_login: str) -> tuple[str, str]:
    """Create and approve exactly the explicitly synthetic M2.3 test fixture."""
    import psycopg
    from sus360.approval import approve
    from sus360.serving import migrate

    # Reuse the reviewed integration fixture so benchmark setup matches tests.
    sys.path.insert(0, str(ROOT / "tests"))
    from test_approval import EVIDENCE_TEXT, synthetic_candidate, synthetic_catalog

    migrate(dsn, postgis=False)
    with psycopg.connect(dsn) as conn:
        candidate_id = synthetic_candidate(conn, tag)
    approver_dsn = dsn_with_login(dsn, approver_login)
    approval = approve(approver_dsn, candidate_id=candidate_id,
                         approval_evidence=EVIDENCE_TEXT,
                         catalog_metadata=synthetic_catalog(tag),
                         approver="synthetic-m23-benchmark")
    release_id = approval["release_id"]
    with psycopg.connect(dsn) as conn:
        observation_id = conn.execute(
            "SELECT observation_id FROM serving.approved_observations "
            "WHERE release_id=%s ORDER BY observation_id LIMIT 1", (release_id,)
        ).fetchone()[0]
    return str(release_id), str(observation_id)


def dsn_with_login(dsn: str, login: str) -> str:
    parts = urlsplit(dsn)
    host = parts.netloc.rsplit("@", 1)[-1]
    return urlunsplit(("postgresql", f"{login}:fixture_only@{host}", parts.path, "", ""))


def request_once(url: str, timeout: float) -> tuple[float, int | None, str | None]:
    start = time.perf_counter()
    try:
        with urlopen(Request(url, headers={"Accept": "application/json"}), timeout=timeout) as response:
            response.read()
            return (time.perf_counter() - start) * 1000, response.status, None
    except HTTPError as exc:
        exc.read()
        return (time.perf_counter() - start) * 1000, exc.code, None
    except (URLError, TimeoutError, OSError) as exc:
        return (time.perf_counter() - start) * 1000, None, type(exc).__name__


def wait_ready(base_url: str, process: subprocess.Popen, timeout: float = 20) -> None:
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if process.poll() is not None:
            raise RuntimeError("Uvicorn exited before becoming ready")
        elapsed, status, _ = request_once(base_url + "/health/ready", 1)
        if status == 200:
            return
        time.sleep(.1)
    raise TimeoutError("API readiness timed out")


def run_endpoint(name: str, url: str, count: int, warmup: int,
                 concurrency: int, timeout: float) -> dict:
    with ThreadPoolExecutor(max_workers=concurrency) as pool:
        list(pool.map(lambda _: request_once(url, timeout), range(warmup)))
        start = time.perf_counter()
        responses = list(pool.map(lambda _: request_once(url, timeout), range(count)))
        elapsed = time.perf_counter() - start
    timings = [row[0] for row in responses]
    statuses: dict[str, int] = {}
    errors = 0
    for _, status, transport_error in responses:
        key = str(status) if status is not None else "transport_error:" + str(transport_error)
        statuses[key] = statuses.get(key, 0) + 1
        if status is None or status >= 400:
            errors += 1
    return {
        "endpoint": name, "measured_requests": count, "warmup_requests": warmup,
        "elapsed_seconds": round(elapsed, 6),
        "latency_ms_mean": round(statistics.fmean(timings), 3),
        "latency_ms_p50": round(percentile(timings, .50), 3),
        "latency_ms_p95": round(percentile(timings, .95), 3),
        "latency_ms_p99": round(percentile(timings, .99), 3),
        "throughput_requests_per_second": round(count / elapsed, 3) if elapsed else 0,
        "errors": errors, "error_rate": round(errors / count, 6), "statuses": statuses,
    }


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--requests", type=int, default=200,
                        help="measured requests per endpoint (default: 200)")
    parser.add_argument("--warmup", type=int, default=20,
                        help="unmeasured requests per endpoint (default: 20)")
    parser.add_argument("--concurrency", type=int, default=4)
    parser.add_argument("--timeout", type=float, default=5.0)
    parser.add_argument("--output", type=Path)
    args = parser.parse_args()
    if args.requests < 1 or args.warmup < 0 or args.concurrency < 1 or args.timeout <= 0:
        parser.error("requests/concurrency/timeout must be positive and warmup non-negative")
    admin_dsn = os.environ.get("SUS360_BENCH_ADMIN_DSN")
    if not admin_dsn:
        parser.error("set SUS360_BENCH_ADMIN_DSN to a disposable server's postgres database")
    try:
        admin_database_name(admin_dsn)
    except ValueError as exc:
        parser.error(str(exc))

    import psycopg
    suffix = uuid4().hex[:10]
    run_id = f"sus360_m23_bench_{suffix}"
    approver_login = f"sus360_bench_{suffix}_approver"
    reader_login = f"sus360_bench_{suffix}_reader"
    target_dsn = dsn_for_database(admin_dsn, run_id)
    admin_parts = urlsplit(admin_dsn)
    admin_role = admin_parts.username or ""
    if admin_role not in ("postgres", "" ):
        parser.error("admin DSN must use the disposable container's postgres role")

    payload: dict = {
        "benchmark": "360SUS M2.3 HTTP endpoints", "started_at_utc":
            datetime.now(timezone.utc).isoformat(),
        "synthetic_only": True, "database": run_id,
        "fixture": {"territories": 4, "approved_indicators": 3, "sources": 2,
                    "approved_observations": 6},
        "conditions": {"python": platform.python_version(), "platform": platform.platform(),
                       "requests_per_endpoint": args.requests, "warmup_per_endpoint": args.warmup,
                       "concurrency": args.concurrency, "timeout_seconds": args.timeout,
                       "transport": "HTTP localhost; FastAPI/Uvicorn + disposable PostgreSQL",
                       "postgres_version": None},
        "endpoints": [],
    }
    app_process = None
    try:
        with psycopg.connect(admin_dsn, autocommit=True, connect_timeout=3) as admin:
            admin.execute(f'DROP DATABASE IF EXISTS "{run_id}" WITH (FORCE)')
            admin.execute(f'CREATE DATABASE "{run_id}"')
        with psycopg.connect(target_dsn) as conn:
            payload["conditions"]["postgres_version"] = conn.execute(
                "SHOW server_version").fetchone()[0]
        tag = "synthetic-benchmark-" + str(os.getpid())
        approver_login, reader_login = ensure_login_roles(target_dsn, suffix)
        release_id, observation_id = build_fixture(target_dsn, tag, approver_login)
        payload["fixture"]["release_id"] = release_id
        payload["fixture"]["sample_observation_id"] = observation_id

        with socket.socket() as listener:
            listener.bind(("127.0.0.1", 0))
            port = listener.getsockname()[1]
        base_url = f"http://127.0.0.1:{port}"
        env = os.environ.copy()
        env["SUS360_DATABASE_URL"] = dsn_with_login(target_dsn, reader_login)
        app_process = subprocess.Popen([sys.executable, "-m", "uvicorn", "sus360.api:app",
                                        "--host", "127.0.0.1", "--port", str(port),
                                        "--log-level", "warning"], cwd=ROOT, env=env,
                                       stdout=subprocess.DEVNULL, stderr=subprocess.PIPE,
                                       text=True)
        wait_ready(base_url, app_process)
        routes = [
            ("GET /v1/territories", f"/v1/territories?release_id={release_id}"),
            ("GET /v1/territories/{{territory_id}}",
             f"/v1/territories/5208707?release_id={release_id}"),
            ("GET /v1/indicators", f"/v1/indicators?release_id={release_id}"),
            ("GET /v1/indicators/{{indicator_id}}",
             f"/v1/indicators/I01?release_id={release_id}"),
            ("GET /v1/sources", f"/v1/sources?release_id={release_id}"),
            ("GET /v1/observations/{{observation_id}}",
             f"/v1/observations/{observation_id}?release_id={release_id}"),
        ]
        for name, route in routes:
            payload["endpoints"].append(run_endpoint(name, base_url + route,
                args.requests, args.warmup, args.concurrency, args.timeout))
    finally:
        if app_process is not None:
            app_process.terminate()
            try:
                app_process.wait(timeout=5)
            except subprocess.TimeoutExpired:
                app_process.kill()
                app_process.wait(timeout=5)
        with psycopg.connect(admin_dsn, autocommit=True, connect_timeout=3) as admin:
            admin.execute(f'DROP DATABASE IF EXISTS "{run_id}" WITH (FORCE)')
            from psycopg import sql
            admin.execute(sql.SQL("DROP ROLE IF EXISTS {}, {}").format(
                sql.Identifier(approver_login), sql.Identifier(reader_login)))

    payload["finished_at_utc"] = datetime.now(timezone.utc).isoformat()
    encoded = json.dumps(payload, indent=2, sort_keys=True) + "\n"
    if args.output:
        args.output.write_text(encoded, encoding="utf-8")
    print(encoded, end="")
    return 1 if any(row["errors"] for row in payload["endpoints"]) else 0


if __name__ == "__main__":
    raise SystemExit(main())
