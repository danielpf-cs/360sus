#!/usr/bin/env python3
"""Local developer commands with isolated, owned test databases."""
from __future__ import annotations

import argparse
from dataclasses import dataclass
from datetime import datetime, timezone
import importlib.util
import json
import os
from pathlib import Path
import secrets
import shutil
import socket
import subprocess
import sys
import time
from typing import Callable
from urllib.parse import quote, urlsplit, urlunsplit
from urllib.request import urlopen
import uuid

ROOT = Path(__file__).resolve().parents[1]
LOG_DIR = ROOT / ".local" / "logs"
DATABASE_ENV_KEYS = {
    "SUS360_DATABASE_URL", "SUS360_TEST_DSN", "SUS360_TEST_APPROVAL_DSN",
    "SUS360_TEST_POSTGIS", "SUS360_GEO_TEST_DSN", "SUS360_GEO_LOADER_DSN",
    "SUS360_GEO_APPROVER_DSN",
}
ROLE_LABEL = "org.360sus.devx-run"
DB_IMAGE = "postgres:16"
POSTGIS_IMAGE = "postgis/postgis:16-3.7"
TEST_TIMEOUT_SECONDS = 90
DB_READINESS_MAX_ATTEMPTS = 30
DB_READINESS_RETRY_SECONDS = 1.0
DB_CONNECT_TIMEOUT_SECONDS = 3


def sanitized_environment(overrides: dict[str, str] | None = None) -> dict[str, str]:
    """Remove all inherited SUS360 settings, then add this run's explicit values."""
    env = {key: value for key, value in os.environ.items() if not key.startswith("SUS360_")}
    if overrides:
        env.update(overrides)
    return env


def free_port(host: str = "127.0.0.1") -> int:
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as listener:
        listener.bind((host, 0))
        return int(listener.getsockname()[1])


def make_dsn(user: str, password: str, port: int, database: str) -> str:
    return f"postgresql://{quote(user, safe='')}:{quote(password, safe='')}@127.0.0.1:{port}/{quote(database, safe='')}"


def sanitized_connection_error(exc: BaseException) -> str:
    """Summarize a connection failure without exposing its DSN or message."""
    parts = [type(exc).__name__]
    sqlstate = getattr(exc, "sqlstate", None)
    if isinstance(sqlstate, str) and len(sqlstate) == 5 and all(char in "0123456789ABCDEFGHIJKLMNOPQRSTUVWXYZ" for char in sqlstate):
        category = "connection" if sqlstate.startswith("08") else (
            "authentication" if sqlstate.startswith("28") else "database")
        parts.extend((f"category={category}", f"sqlstate={sqlstate}"))
    cause = exc.__cause__
    if cause is not None:
        parts.append(f"cause={type(cause).__name__}")
    return " ".join(parts)


def require_modules(modules: tuple[str, ...]) -> list[str]:
    missing = []
    for module in modules:
        try:
            present = importlib.util.find_spec(module) is not None
        except (ImportError, ValueError):
            present = False
        if not present:
            missing.append(module)
    if missing:
        print("Missing Python dependencies: " + ", ".join(missing), file=sys.stderr)
        print("Run `make setup` and retry.", file=sys.stderr)
    return missing


def discover_engine(preferred: str | None = None,
                    which: Callable[[str], str | None] = shutil.which,
                    runner: Callable = subprocess.run) -> str | None:
    requested = preferred or os.environ.get("SUS360_CONTAINER_ENGINE")
    candidates = [requested] if requested else ["docker", "podman"]
    for candidate in candidates:
        if candidate not in {"docker", "podman"} or which(candidate) is None:
            continue
        try:
            result = runner([candidate, "info"], capture_output=True, text=True, timeout=10)
        except (OSError, subprocess.TimeoutExpired):
            continue
        if result.returncode == 0:
            return candidate
        if requested:
            print(f"{candidate} is installed but unavailable: {result.stderr.strip()}", file=sys.stderr)
            return None
    return None


def log_path(action: str) -> Path:
    LOG_DIR.mkdir(parents=True, exist_ok=True)
    stamp = datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%SZ")
    path = LOG_DIR / f"m2.6-{action}-{stamp}-{uuid.uuid4().hex[:6]}.log"
    print(f"Log: {path.relative_to(ROOT)}")
    return path


def display_command(command: list[str]) -> str:
    secret_flags = {"--postgis-dsn", "--dsn", "--database-url"}
    rendered = []
    redact_next = False
    for item in command:
        if redact_next:
            rendered.append("<redacted-dsn>")
            redact_next = False
            continue
        if item in secret_flags:
            rendered.append(item)
            redact_next = True
        elif item.startswith("POSTGRES_PASSWORD="):
            rendered.append("POSTGRES_PASSWORD=<redacted>")
        elif "postgresql://" in item:
            rendered.append("<redacted-dsn>")
        else:
            rendered.append(item)
    return " ".join(rendered)


def run_logged(command: list[str], *, log: Path, env: dict[str, str] | None = None,
               cwd: Path = ROOT) -> int:
    """Stream output to terminal and log, returning the child's exact exit code."""
    log.parent.mkdir(parents=True, exist_ok=True)
    with log.open("a", encoding="utf-8") as stream:
        stream.write("$ " + display_command(command) + "\n")
        stream.flush()
        try:
            process = subprocess.Popen(command, cwd=cwd, env=env, stdout=subprocess.PIPE,
                                       stderr=subprocess.STDOUT, text=True, errors="replace")
            assert process.stdout is not None
            for line in process.stdout:
                sys.stdout.write(line)
                sys.stdout.flush()
                stream.write(line)
                stream.flush()
            process.stdout.close()
            return process.wait()
        except KeyboardInterrupt:
            process.terminate()
            try:
                process.wait(timeout=5)
            except subprocess.TimeoutExpired:
                process.kill()
                process.wait()
            stream.write("Interrupted by user; child stopped.\n")
            return 130
        except OSError as exc:
            message = f"Could not start command: {type(exc).__name__}\n"
            sys.stderr.write(message)
            stream.write(message)
            return 127


def wait_for_database(dsn: str, timeout: float = TEST_TIMEOUT_SECONDS, *,
                      max_attempts: int = DB_READINESS_MAX_ATTEMPTS,
                      retry_interval: float = DB_READINESS_RETRY_SECONDS,
                      connect_timeout: int = DB_CONNECT_TIMEOUT_SECONDS,
                      connector: Callable | None = None,
                      clock: Callable[[], float] = time.monotonic,
                      sleeper: Callable[[float], None] = time.sleep) -> bool:
    """Prove host TCP routing, authentication and SQL readiness on the run DSN."""
    import psycopg

    if connector is None:
        connector = psycopg.connect
    if (not isinstance(dsn, str) or not dsn.startswith("postgresql://")
            or not isinstance(max_attempts, int) or isinstance(max_attempts, bool) or max_attempts < 1
            or timeout <= 0 or retry_interval < 0 or connect_timeout < 1):
        return False
    deadline = clock() + timeout
    last_error: BaseException | None = None
    attempts_used = 0
    for attempt in range(max_attempts):
        remaining = deadline - clock()
        if remaining <= 0:
            if last_error is not None:
                print(f"PostgreSQL host readiness failed after {attempts_used} attempt(s): "
                      f"{sanitized_connection_error(last_error)}", file=sys.stderr)
            return False
        attempt_timeout = max(1, min(connect_timeout, int(remaining) or 1))
        attempts_used += 1
        try:
            with connector(dsn, connect_timeout=attempt_timeout) as connection:
                if connection.execute("SELECT 1").fetchone() == (1,):
                    return True
                last_error = RuntimeError("SELECT 1 returned an unexpected value")
        except (psycopg.Error, OSError, TimeoutError) as exc:
            last_error = exc
        if attempt + 1 < max_attempts:
            remaining = deadline - clock()
            if remaining <= 0:
                if last_error is not None:
                    print(f"PostgreSQL host readiness failed after {attempts_used} attempt(s): "
                          f"{sanitized_connection_error(last_error)}", file=sys.stderr)
                return False
            sleeper(min(retry_interval, remaining))
    if last_error is not None:
        print(f"PostgreSQL host readiness failed after {attempts_used} attempt(s): "
              f"{sanitized_connection_error(last_error)}", file=sys.stderr)
    return False


def cleanup_container(engine: str, name: str, run_token: str,
                      runner: Callable = subprocess.run) -> bool:
    """Stop/remove a resource only when its ownership label matches this run."""
    try:
        inspected = runner([engine, "container", "inspect", "--format",
                            "{{json .Config.Labels}}", name], capture_output=True,
                           text=True, timeout=10)
        if inspected.returncode != 0:
            return False
        labels = json.loads(inspected.stdout or "{}")
    except (OSError, subprocess.TimeoutExpired, json.JSONDecodeError, TypeError):
        return False
    if not isinstance(labels, dict) or labels.get(ROLE_LABEL) != run_token:
        return False
    try:
        stopped = runner([engine, "stop", "--time", "3", name], capture_output=True,
                         text=True, timeout=15)
    except (OSError, subprocess.TimeoutExpired):
        stopped = None
    if stopped is not None and stopped.returncode == 0:
        return True
    # A stop failure may leave only this labelled container behind.
    try:
        current = runner([engine, "container", "inspect", "--format",
                          "{{json .Config.Labels}}", name], capture_output=True,
                         text=True, timeout=10)
        labels = json.loads(current.stdout or "{}") if current.returncode == 0 else {}
        if isinstance(labels, dict) and labels.get(ROLE_LABEL) == run_token:
            runner([engine, "rm", "-f", name], capture_output=True, text=True, timeout=15)
    except (OSError, subprocess.TimeoutExpired, json.JSONDecodeError, TypeError):
        pass
    return stopped is not None and stopped.returncode == 0


@dataclass(frozen=True)
class TestDatabase:
    engine: str
    name: str
    run_token: str
    port: int
    database: str
    dsn: str


class EphemeralDatabases:
    def __init__(self, engine: str, run_token: str, log: Path,
                 runner: Callable = subprocess.run,
                 port_picker: Callable[[], int] = free_port,
                 readiness: Callable = wait_for_database):
        self.engine = engine
        self.run_token = run_token
        self.log = log
        self.runner = runner
        self.port_picker = port_picker
        self.readiness = readiness
        self.owned: list[str] = []

    def start(self, kind: str, image: str) -> tuple[TestDatabase | None, int]:
        database = "sus360_" + kind.replace("-", "_")
        password = secrets.token_urlsafe(32)
        for attempt in range(8):
            port = self.port_picker()
            name = f"sus360-m26-{kind}-{self.run_token[:10]}-{attempt}"
            dsn = make_dsn("postgres", password, port, database)
            command = [self.engine, "run", "-d", "--rm", "--name", name,
                       "--label", f"{ROLE_LABEL}={self.run_token}",
                       "-e", "POSTGRES_DB=" + database,
                       "-e", "POSTGRES_USER=postgres",
                       "-e", "POSTGRES_PASSWORD=" + password,
                       "-p", f"127.0.0.1:{port}:5432", image]
            try:
                result = self.runner(command, capture_output=True, text=True, timeout=120)
            except subprocess.TimeoutExpired:
                with self.log.open("a", encoding="utf-8") as stream:
                    stream.write("$ " + display_command(command) + "\n")
                    stream.write("Container startup timed out.\n")
                print(f"Container startup timed out for owned name {name}.", file=sys.stderr)
                cleanup_container(self.engine, name, self.run_token, self.runner)
                return None, 124
            except OSError as exc:
                print(f"Container engine could not start: {type(exc).__name__}", file=sys.stderr)
                return None, 127
            if result.returncode != 0:
                detail = (result.stderr or result.stdout).strip()
                self.log.parent.mkdir(parents=True, exist_ok=True)
                with self.log.open("a", encoding="utf-8") as stream:
                    stream.write("$ " + display_command(command) + "\n")
                    stream.write(f"container engine exit={result.returncode}\n")
                    stream.write(detail + "\n")
                print(detail, file=sys.stderr)
                cleanup_container(self.engine, name, self.run_token, self.runner)
                if "port is already allocated" in detail.lower() or "address already in use" in detail.lower():
                    continue
                return None, result.returncode
            self.owned.append(name)
            if self.readiness(dsn):
                with self.log.open("a", encoding="utf-8") as stream:
                    stream.write("$ " + display_command(command) + "\n")
                    stream.write("Host TCP, PostgreSQL authentication and SELECT 1 readiness passed.\n")
                return TestDatabase(self.engine, name, self.run_token, port, database, dsn), 0
            print(f"PostgreSQL readiness timed out for {name}.", file=sys.stderr)
            try:
                logs = self.runner([self.engine, "logs", name], capture_output=True,
                                   text=True, timeout=10)
                self.log.parent.mkdir(parents=True, exist_ok=True)
                with self.log.open("a", encoding="utf-8") as stream:
                    stream.write("\n--- disposable database startup log ---\n")
                    stream.write(logs.stdout or "")
                    stream.write(logs.stderr or "")
            except (OSError, subprocess.TimeoutExpired):
                pass
            cleanup_container(self.engine, name, self.run_token, self.runner)
            self.owned.remove(name)
            return None, 124
        print("Could not reserve a host port after eight port-conflict retries.", file=sys.stderr)
        return None, 125

    def close(self) -> None:
        for name in reversed(self.owned):
            cleanup_container(self.engine, name, self.run_token, self.runner)
        self.owned.clear()


def run_suite(action: str) -> int:
    if action == "test-unit":
        if require_modules(("fastapi", "psycopg", "duckdb", "polars", "httpx2")):
            return 2
        env = sanitized_environment({"PYTHONPATH": "src"})
        return run_logged([sys.executable, "-m", "unittest", "discover", "-s", "tests", "-v"],
                          log=log_path(action), env=env)
    required = (("fastapi", "psycopg", "duckdb", "polars", "httpx2") if action == "test-integration"
                else ("fastapi", "psycopg", "duckdb", "polars", "httpx2", "geopandas", "pyogrio", "pyproj", "shapely"))
    if require_modules(required):
        return 2
    engine = discover_engine()
    if engine is None:
        print("No usable Docker or Podman service found. No database was contacted.", file=sys.stderr)
        return 2
    log = log_path(action)
    token = uuid.uuid4().hex
    manager = EphemeralDatabases(engine, token, log)
    try:
        kind = "integration-pg" if action == "test-integration" else "geospatial-postgis"
        image = DB_IMAGE if action == "test-integration" else POSTGIS_IMAGE
        database, code = manager.start(kind, image)
        if database is None:
            return code
        if action == "test-integration":
            overrides = {"SUS360_TEST_DSN": database.dsn,
                         "SUS360_TEST_APPROVAL_DSN": database.dsn,
                         "PYTHONPATH": "src:tests"}
            command = [sys.executable, "-m", "unittest",
                       "tests.test_approval.ApprovalIntegrationTests",
                       "tests.test_serving.ServingIntegrationTests", "-v"]
        else:
            overrides = {"SUS360_GEO_TEST_DSN": database.dsn,
                         "PYTHONPATH": "src:tests"}
            command = [sys.executable, "-m", "unittest",
                       "tests.test_geospatial",
                       "tests.test_serving.GeographyPostGISIntegrationTests", "-v"]
        return run_logged(command, log=log, env=sanitized_environment(overrides))
    finally:
        manager.close()


def validate_m252_postgis(candidate: Path) -> int:
    """Approve and query a verified national candidate only in owned ephemeral PostGIS."""
    if require_modules(("fastapi", "psycopg", "duckdb", "polars", "httpx2", "geopandas", "pyogrio", "pyproj", "shapely")):
        return 2
    candidate = candidate.resolve(strict=True)
    engine = discover_engine()
    if engine is None:
        print("No usable Docker or Podman service found. No database was contacted.", file=sys.stderr)
        return 2
    log = log_path("validate-m252-postgis")
    token = uuid.uuid4().hex
    manager = EphemeralDatabases(engine, token, log)
    try:
        database, code = manager.start("m252-national-postgis", POSTGIS_IMAGE)
        if database is None:
            return code
        env = sanitized_environment({"SUS360_DATABASE_URL": database.dsn, "PYTHONPATH": "src"})
        code = run_logged([sys.executable, "-m", "sus360.serving", "migrate", "--postgis"], log=log, env=env)
        if code:
            return code
        validation = '''
import json, os, sys, psycopg
from pathlib import Path
from fastapi.testclient import TestClient
from sus360.geospatial import approve_candidate, load_candidate, verify_candidate
from sus360 import api

p, d = Path(sys.argv[1]), sys.argv[2]
m = verify_candidate(p)
expected_counts = {"country": 1, "state": 27, "municipality": 5573}
assert m["feature_counts"] == expected_counts, m["feature_counts"]
assert m["quarantined_count"] == 0
cid = load_candidate(d, p)
with psycopg.connect(d) as c:
    staged = c.execute("""SELECT count(*), count(*) FILTER (WHERE
        NOT ST_IsValid(geom) OR NOT ST_IsValid(geom_low) OR
        NOT ST_IsValid(geom_medium) OR NOT ST_IsValid(geom_high))
        FROM internal_metadata.geo_candidate_geometries WHERE candidate_id=%s""", (cid,)).fetchone()
    stage_status = c.execute("SELECT status FROM internal_metadata.geo_candidates WHERE candidate_id=%s", (cid,)).fetchone()[0]
assert staged == (5601, 0) and stage_status == "candidate", (staged, stage_status)
approved = approve_candidate(d, cid,
    "Disposable national M2.5.2 integration validation; no persistent publication.",
    "m252-disposable-integration")
assert approved["approved_feature_count"] == 5601, approved
with psycopg.connect(d) as c:
    public = c.execute("""SELECT count(*), count(*) FILTER (WHERE
        NOT ST_IsValid(geom) OR NOT ST_IsValid(geom_low) OR
        NOT ST_IsValid(geom_medium) OR NOT ST_IsValid(geom_high))
        FROM serving.territory_geometries WHERE geo_version=%s""", (m["geo_version"],)).fetchone()
    public_versions = c.execute("SELECT count(*) FROM serving.geography_versions WHERE geo_version=%s", (m["geo_version"],)).fetchone()[0]
    final_status = c.execute("SELECT status FROM internal_metadata.geo_candidates WHERE candidate_id=%s", (cid,)).fetchone()[0]
assert public == (5601, 0) and public_versions == 1 and final_status == "approved", (public, public_versions, final_status)

os.environ["SUS360_DATABASE_URL"] = d
with TestClient(api.app, raise_server_exceptions=False) as client:
    versions = client.get("/v1/geographies")
    assert versions.status_code == 200, (versions.status_code, versions.text[:500])
    assert any(x["geo_version"] == m["geo_version"] and x["feature_count"] == 5601 for x in versions.json()["data"])
    base = f"/v1/geographies/{m['geo_version']}"
    country = client.get(base + "/territories", params={"level": "country"})
    states = client.get(base + "/territories", params={"level": "state", "parent_id": "BR"})
    assert country.status_code == states.status_code == 200, (country.status_code, states.status_code)
    assert len(country.json()["data"]) == 1 and len(states.json()["data"]) == 27
    country_geo = client.get(base + "/features", params={"level": "country", "simplification": "high"})
    state_geo = client.get(base + "/features", params={"level": "state", "parent_id": "BR", "simplification": "medium"})
    assert country_geo.status_code == state_geo.status_code == 200, (country_geo.status_code, state_geo.status_code)
    assert country_geo.headers["content-type"].startswith("application/geo+json")
    assert len(country_geo.json()["features"]) == 1 and len(state_geo.json()["features"]) == 27
    municipality_count = 0
    for state in states.json()["data"]:
        parent = state["id"]
        territories = client.get(base + "/territories", params={"level": "municipality", "parent_id": parent})
        features = client.get(base + "/features", params={"level": "municipality", "parent_id": parent, "simplification": "low"})
        assert territories.status_code == features.status_code == 200, (parent, territories.status_code, features.status_code)
        territory_ids = {item["id"] for item in territories.json()["data"]}
        feature_ids = {item["id"] for item in features.json()["features"]}
        assert len(territory_ids) == len(feature_ids) and territory_ids == feature_ids, parent
        municipality_count += len(feature_ids)
assert municipality_count == 5573, municipality_count
print(json.dumps({"candidate_id": cid, "geo_version": m["geo_version"],
    "loaded_rows": staged[0], "invalid_rows": staged[1], "status": final_status,
    "published_rows": public[0], "published_invalid_rows": public[1],
    "endpoint_versions": 1, "endpoint_states": 27,
    "endpoint_municipalities": municipality_count, "published": True,
    "database": "owned disposable PostGIS only"}))
'''
        return run_logged([sys.executable, "-c", validation, str(candidate), database.dsn], log=log, env=env)
    finally:
        manager.close()


def ensure_dev_env() -> dict[str, str]:
    path = ROOT / ".env"
    values: dict[str, str] = {}
    if path.exists():
        for line in path.read_text(encoding="utf-8").splitlines():
            line = line.strip()
            if not line or line.startswith("#") or "=" not in line:
                continue
            key, value = line.split("=", 1)
            values[key.strip()] = value.strip().strip("\"'")
    defaults = {
        "SUS360_POSTGRES_PASSWORD": secrets.token_urlsafe(32),
        "SUS360_API_PASSWORD": secrets.token_urlsafe(32),
        "SUS360_API_CURSOR_SECRET": secrets.token_urlsafe(48),
        "SUS360_POSTGRES_PORT": "5433",
        "SUS360_API_PORT": "8000",
    }
    missing = []
    for key, value in defaults.items():
        if not values.get(key) or values[key].startswith("replace-with-"):
            values[key] = value
            missing.append(key)
    if missing:
        with path.open("a", encoding="utf-8") as stream:
            if path.stat().st_size and not path.read_text(encoding="utf-8").endswith("\n"):
                stream.write("\n")
            for key in missing:
                stream.write(f"{key}={values[key]}\n")
        os.chmod(path, 0o600)
    elif path.exists():
        os.chmod(path, 0o600)
    return values


def compose_command(engine: str) -> list[str] | None:
    try:
        result = subprocess.run([engine, "compose", "version"], capture_output=True,
                                text=True, timeout=10)
    except (OSError, subprocess.TimeoutExpired):
        return None
    return [engine, "compose"] if result.returncode == 0 else None


def provision_dev_api_login(dsn: str, password: str) -> None:
    import psycopg
    from psycopg import sql
    with psycopg.connect(dsn, connect_timeout=5) as conn:
        exists = conn.execute("SELECT 1 FROM pg_roles WHERE rolname='sus360_api'").fetchone()
        statement = (sql.SQL("ALTER ROLE {} WITH LOGIN PASSWORD {}") if exists else
                     sql.SQL("CREATE ROLE {} LOGIN PASSWORD {}"))
        conn.execute(statement.format(sql.Identifier("sus360_api"), sql.Literal(password)))
        conn.execute(sql.SQL("GRANT sus360_api_reader TO {}").format(sql.Identifier("sus360_api")))
        conn.execute(sql.SQL("GRANT CONNECT ON DATABASE sus360 TO {}").format(sql.Identifier("sus360_api")))


def dev_up() -> int:
    if require_modules(("psycopg",)):
        return 2
    engine = discover_engine()
    if engine is None:
        print("No usable Docker or Podman service found.", file=sys.stderr)
        return 2
    compose = compose_command(engine)
    if compose is None:
        print(f"{engine} Compose is unavailable.", file=sys.stderr)
        return 2
    values = ensure_dev_env()
    log = log_path("dev-up")
    code = run_logged(compose + ["up", "-d", "--wait", "postgres"], log=log)
    if code:
        return code
    owner_dsn = make_dsn("postgres", values["SUS360_POSTGRES_PASSWORD"],
                         int(values["SUS360_POSTGRES_PORT"]), "sus360")
    env = sanitized_environment({"SUS360_DATABASE_URL": owner_dsn, "PYTHONPATH": "src"})
    code = run_logged([sys.executable, "-m", "sus360.serving", "migrate", "--postgis"],
                      log=log, env=env)
    if code:
        return code
    try:
        provision_dev_api_login(owner_dsn, values["SUS360_API_PASSWORD"])
    except Exception as exc:
        print(f"Could not provision local API reader role: {type(exc).__name__}", file=sys.stderr)
        return 1
    code = run_logged(compose + ["up", "-d", "--build", "--wait", "api"], log=log)
    if code == 0:
        print(f"API: http://127.0.0.1:{values['SUS360_API_PORT']}/docs")
        print("Development PostgreSQL data is persistent; make dev-down preserves its volume.")
    return code


def dev_down() -> int:
    engine = discover_engine()
    if engine is None:
        print("No usable Docker or Podman service found.", file=sys.stderr)
        return 2
    compose = compose_command(engine)
    if compose is None:
        print(f"{engine} Compose is unavailable.", file=sys.stderr)
        return 2
    ensure_dev_env()
    return run_logged(compose + ["down"], log=log_path("dev-down"))


def seed_benchmark_geography(dsn: str, geo_version: str) -> None:
    """Create a small synthetic approved geography in this run's new DB only."""
    import psycopg
    from psycopg.types.json import Jsonb
    candidate = "a" * 64
    source_sha = "b" * 64
    wkt_by_id = {
        "BR": "POLYGON((-60 -35,-30 -35,-30 5,-60 5,-60 -35))",
        "31": "POLYGON((-52 -23,-44 -23,-44 -14,-52 -14,-52 -23))",
        "52": "POLYGON((-54 -20,-45 -20,-45 -12,-54 -12,-54 -20))",
        "3170206": "POLYGON((-48.45 -19.05,-48.15 -19.05,-48.15 -18.75,-48.45 -18.75,-48.45 -19.05))",
        "5208707": "POLYGON((-49.45 -17.05,-48.95 -17.05,-48.95 -16.45,-49.45 -16.45,-49.45 -17.05))",
    }
    rows = [("BR", "country", None, "Brasil — synthetic fixture"),
            ("31", "state", "BR", "Minas Gerais — synthetic fixture"),
            ("52", "state", "BR", "Goiás — synthetic fixture"),
            ("3170206", "municipality", "31", "Uberlândia — synthetic fixture"),
            ("5208707", "municipality", "52", "Goiânia — synthetic fixture")]
    with psycopg.connect(dsn, connect_timeout=5) as conn:
        with conn.transaction():
            conn.execute("SET LOCAL ROLE sus360_geo_loader")
            conn.execute("""INSERT INTO internal_metadata.geo_candidates
                (candidate_id,geo_version,source_version,manifest_sha256,manifest,feature_count)
                VALUES (%s,%s,'2024',%s,%s,5)""",
                (candidate, geo_version, source_sha,
                 Jsonb({"synthetic_fixture": "M2.6 local benchmark"})))
            geometry = "ST_Multi(ST_SetSRID(ST_GeomFromText(%s),4326))"
            for territory_id, level, parent_id, name in rows:
                expression = ",".join([geometry] * 4)
                conn.execute(f"""INSERT INTO internal_metadata.geo_candidate_geometries
                    (candidate_id,geo_version,territory_id,territory_level,parent_id,territory_name,
                     source_sha256,feature_sha256,geom,geom_low,geom_medium,geom_high)
                    VALUES (%s,%s,%s,%s,%s,%s,%s,%s,{expression})""",
                    (candidate, geo_version, territory_id, level, parent_id, name, source_sha,
                     ("c" if territory_id == "3170206" else "d") * 64,
                     *([wkt_by_id[territory_id]] * 4)))
            conn.execute("SET LOCAL ROLE sus360_geo_approver")
            conn.execute("""INSERT INTO serving.geography_versions
                (geo_version,candidate_id,source_version,manifest_sha256,attribution,license_uri,
                 approval_evidence,approver,approved_at,feature_count)
                VALUES (%s,%s,'2024',%s,'Synthetic benchmark fixture',
                 'https://example.invalid/synthetic-license',
                 'Synthetic-only disposable M2.6 benchmark fixture approval.',
                 'm26-benchmark-fixture',now(),5)""", (geo_version, candidate, source_sha))
            conn.execute("""INSERT INTO serving.territory_geometries
                (geo_version,territory_id,territory_level,parent_id,territory_name,
                 source_sha256,feature_sha256,geom,geom_low,geom_medium,geom_high)
                SELECT geo_version,territory_id,territory_level,parent_id,territory_name,
                       source_sha256,feature_sha256,geom,geom_low,geom_medium,geom_high
                FROM internal_metadata.geo_candidate_geometries WHERE candidate_id=%s""", (candidate,))
            conn.execute("""UPDATE internal_metadata.geo_candidates
                SET status='approved',approved_at=now(),
                    approval_evidence='Synthetic-only disposable M2.6 benchmark fixture approval.',
                    approver='m26-benchmark-fixture' WHERE candidate_id=%s""", (candidate,))


def approve_benchmark_release(dsn: str, geo_version: str, tag: str) -> str:
    """Use the existing synthetic catalog and release approval fixture."""
    import psycopg
    sys.path.insert(0, str(ROOT / "tests"))
    from test_approval import synthetic_candidate, synthetic_catalog
    from sus360.approval import approve
    with psycopg.connect(dsn, connect_timeout=5) as conn:
        candidate_id = synthetic_candidate(conn, tag)
    approved = approve(dsn, candidate_id=candidate_id,
        approval_evidence="Synthetic-only approval for disposable M2.6 geo benchmark.",
        catalog_metadata=synthetic_catalog(tag, geo_version=geo_version),
        approver="m26-benchmark-synthetic")
    return approved["release_id"]


def start_api(dsn: str, password: str, port: int, log: Path) -> subprocess.Popen:
    import psycopg
    from psycopg import sql
    with psycopg.connect(dsn, connect_timeout=5) as conn:
        conn.execute(sql.SQL("CREATE ROLE {} LOGIN PASSWORD {}").format(
            sql.Identifier("sus360_m26_api"), sql.Literal(password)))
        conn.execute("GRANT sus360_api_reader TO sus360_m26_api")
        conn.execute(sql.SQL("GRANT CONNECT ON DATABASE {} TO {}").format(
            sql.Identifier(urlsplit(dsn).path.lstrip("/")), sql.Identifier("sus360_m26_api")))
    api_dsn = make_dsn("sus360_m26_api", password, int(urlsplit(dsn).port or 5432),
                       urlsplit(dsn).path.lstrip("/"))
    env = sanitized_environment({"SUS360_DATABASE_URL": api_dsn, "PYTHONPATH": "src"})
    log.parent.mkdir(parents=True, exist_ok=True)
    stream = log.open("a", encoding="utf-8")
    stream.write("$ uvicorn sus360.api:app (temporary API reader DSN)\n")
    stream.flush()
    try:
        process = subprocess.Popen([sys.executable, "-m", "uvicorn", "sus360.api:app",
                                    "--host", "127.0.0.1", "--port", str(port)],
                                   cwd=ROOT, env=env, stdout=stream, stderr=subprocess.STDOUT,
                                   text=True)
    except OSError:
        stream.close()
        raise
    # Keep the file object alive until the API process exits.
    process._devx_log_stream = stream  # type: ignore[attr-defined]
    return process


def wait_for_api(process: subprocess.Popen, port: int, timeout: float = 30) -> bool:
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if process.poll() is not None:
            return False
        try:
            with urlopen(f"http://127.0.0.1:{port}/health/ready", timeout=1) as response:
                if response.status == 200:
                    return True
        except Exception:
            time.sleep(0.25)
    return False


def stop_api(process: subprocess.Popen) -> None:
    if process.poll() is None:
        process.terminate()
        try:
            process.wait(timeout=5)
        except subprocess.TimeoutExpired:
            process.kill()
            process.wait()
    stream = getattr(process, "_devx_log_stream", None)
    if stream is not None:
        stream.close()


def benchmark_geo() -> int:
    if require_modules(("fastapi", "psycopg", "duckdb", "polars", "httpx2")):
        return 2
    engine = discover_engine()
    if engine is None:
        print("No usable Docker or Podman service found. No database was contacted.", file=sys.stderr)
        return 2
    log = log_path("benchmark-geo")
    token = uuid.uuid4().hex
    manager = EphemeralDatabases(engine, token, log)
    api: subprocess.Popen | None = None
    try:
        database, code = manager.start("geo-benchmark", POSTGIS_IMAGE)
        if database is None:
            return code
        version = "ibge-mmd-2024-aaaaaaaaaaaaaaaa"
        owner_env = sanitized_environment({"SUS360_DATABASE_URL": database.dsn, "PYTHONPATH": "src:tests"})
        code = run_logged([sys.executable, "-m", "sus360.serving", "migrate", "--postgis"],
                          log=log, env=owner_env)
        if code:
            return code
        try:
            seed_benchmark_geography(database.dsn, version)
            release = approve_benchmark_release(database.dsn, version, "m26-benchmark-" + token[:12])
        except Exception as exc:
            print(f"Could not seed synthetic benchmark fixture: {type(exc).__name__}", file=sys.stderr)
            return 1
        api_log = LOG_DIR / f"m2.6-benchmark-api-{token[:10]}.log"
        try:
            api_port = 0
            for _ in range(8):
                api_port = free_port()
                api = start_api(database.dsn, secrets.token_urlsafe(32), api_port, api_log)
                if wait_for_api(api, api_port, timeout=5):
                    break
                stop_api(api)
                api = None
            if api is None:
                print(f"API could not bind a free port; see {api_log.relative_to(ROOT)}", file=sys.stderr)
                return 124
        except Exception as exc:
            print(f"Could not start isolated benchmark API: {type(exc).__name__}", file=sys.stderr)
            return 1
        output_dir = ROOT / ".local" / "benchmarks"
        output_dir.mkdir(parents=True, exist_ok=True)
        output = output_dir / f"m2.6-geo-{token[:12]}.json"
        command = [sys.executable, "scripts/benchmark_m25_geospatial.py",
                   "--api-url", f"http://127.0.0.1:{api_port}",
                   "--geo-version", version, "--release-id", release,
                   "--requests", "800", "--concurrency", "4",
                   "--postgis-dsn", database.dsn, "--confirm-disposable",
                   "--output", str(output)]
        code = run_logged(command, log=log, env=sanitized_environment({"PYTHONPATH": "src"}))
        print(f"Benchmark JSON: {output.relative_to(ROOT)}")
        if output.exists():
            try:
                result = json.loads(output.read_text(encoding="utf-8"))
                measurements = result["api"]["measurements"]
                for name, values in measurements["per_endpoint"].items():
                    summary = (f"{name}: p50={values['p50_ms']}ms p95={values['p95_ms']}ms "
                          f"p99={values['p99_ms']}ms throughput={values['throughput_requests_per_second']}r/s "
                          f"errors={values['error_count']} wire_bytes={values['wire_bytes_total']} "
                          f"decoded_bytes={values['decoded_bytes_total']}")
                    print(summary)
                    with log.open("a", encoding="utf-8") as stream:
                        stream.write(summary + "\n")
            except (KeyError, TypeError, ValueError, json.JSONDecodeError):
                print("Benchmark JSON did not contain a complete measurement summary.", file=sys.stderr)
        return code
    finally:
        if api is not None:
            stop_api(api)
        manager.close()


def setup() -> int:
    python = shutil.which(PYTHON_NAME := os.environ.get("PYTHON", "python3"))
    if python is None:
        print(f"Python interpreter not found: {PYTHON_NAME}", file=sys.stderr)
        return 127
    venv_python = ROOT / ".venv" / "bin" / "python"
    if not venv_python.exists():
        code = run_logged([python, "-m", "venv", ".venv"], log=log_path("setup-venv"))
        if code:
            return code
    env = sanitized_environment()
    code = run_logged([str(venv_python), "-m", "pip", "install", "-e",
                       ".[test,gold,orchestration,geospatial]"],
                      log=log_path("setup-install"), env=env)
    if code:
        return code
    ensure_dev_env()
    print("Local .env created or preserved. It is gitignored and contains local-only secrets.")
    return 0


def check() -> int:
    log = log_path("check")
    checks = ([sys.executable, "-m", "compileall", "-q", "src", "tests", "scripts"],
              [sys.executable, "-m", "pip", "check"],
              [sys.executable, "-m", "unittest", "tests.test_devx", "-v"])
    for command in checks:
        code = run_logged(list(command), log=log,
                          env=sanitized_environment({"PYTHONPATH": "src:scripts:tests"}))
        if code:
            return code
    if shutil.which("git"):
        return run_logged(["git", "diff", "--check"], log=log)
    return 0


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("action", choices=("setup", "test-unit", "test-integration",
        "test-geospatial", "validate-m252-postgis", "benchmark-geo", "check", "dev-up", "dev-down"))
    parser.add_argument("--candidate", type=Path)
    args = parser.parse_args(argv)
    if args.action == "setup":
        return setup()
    if args.action.startswith("test-"):
        return run_suite(args.action)
    if args.action == "validate-m252-postgis":
        if args.candidate is None:
            parser.error("validate-m252-postgis requires --candidate")
        return validate_m252_postgis(args.candidate)
    if args.action == "benchmark-geo":
        return benchmark_geo()
    if args.action == "check":
        return check()
    if args.action == "dev-up":
        return dev_up()
    return dev_down()


if __name__ == "__main__":
    raise SystemExit(main())
