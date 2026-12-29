import json
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "scripts"))
import devx


class DeveloperAutomationTests(unittest.TestCase):
    def test_sanitized_environment_discards_database_dsns_and_applies_run_dsns(self):
        with patch.dict("os.environ", {
            "SUS360_DATABASE_URL": "postgresql://main.invalid/protected",
            "SUS360_TEST_DSN": "postgresql://main.invalid/protected",
            "SUS360_GEO_TEST_DSN": "postgresql://main.invalid/protected",
            "KEEP_THIS": "yes",
        }, clear=True):
            env = devx.sanitized_environment({"SUS360_TEST_DSN": "postgresql://127.0.0.1/fresh"})
        self.assertEqual(env["KEEP_THIS"], "yes")
        self.assertEqual(env["SUS360_TEST_DSN"], "postgresql://127.0.0.1/fresh")
        self.assertNotIn("SUS360_DATABASE_URL", env)
        self.assertNotIn("SUS360_GEO_TEST_DSN", env)

    def test_dsn_encodes_password_and_uses_only_loopback(self):
        dsn = devx.make_dsn("postgres", "a/b c", 54321, "sus360_test")
        self.assertEqual(dsn, "postgresql://postgres:a%2Fb%20c@127.0.0.1:54321/sus360_test")

    def test_port_picker_returns_an_available_loopback_port(self):
        class FakeSocket:
            def __enter__(self):
                return self
            def __exit__(self, *_args):
                return False
            def bind(self, address):
                self.address = address
            def getsockname(self):
                return (self.address[0], 54321)

        with patch.object(devx.socket, "socket", return_value=FakeSocket()):
            self.assertEqual(devx.free_port(), 54321)

    def test_missing_python_dependency_is_reported(self):
        with patch.object(devx.importlib.util, "find_spec", return_value=None):
            self.assertEqual(devx.require_modules(("missing_optional_dependency",)),
                             ["missing_optional_dependency"])

    def test_container_creation_retries_port_conflict_and_cleans_only_owned_container(self):
        token = "run-token"
        commands = []

        def runner(command, **kwargs):
            commands.append(command)
            if command[1] == "run":
                if len([item for item in commands if len(item) > 1 and item[1] == "run"]) == 1:
                    return subprocess.CompletedProcess(command, 125, "", "port is already allocated")
                return subprocess.CompletedProcess(command, 0, "container-id", "")
            if command[1:3] == ["container", "inspect"]:
                return subprocess.CompletedProcess(command, 0, json.dumps({devx.ROLE_LABEL: token}), "")
            return subprocess.CompletedProcess(command, 0, "", "")

        ports = iter((55101, 55102))
        ready_dsns = []
        with tempfile.TemporaryDirectory() as folder:
            manager = devx.EphemeralDatabases(
                "docker", token, Path(folder) / "runner.log", runner=runner,
                port_picker=lambda: next(ports),
                readiness=lambda dsn: ready_dsns.append(dsn) or True)
            database, code = manager.start("unit-pg", devx.DB_IMAGE)
            self.assertEqual(code, 0)
            self.assertEqual(database.port, 55102)
            self.assertEqual(ready_dsns, [database.dsn])
            self.assertIn("@127.0.0.1:55102/", ready_dsns[0])
            run_names = [item[item.index("--name") + 1] for item in commands if item[1] == "run"]
            self.assertEqual(len(set(run_names)), 2)
            manager.close()
        self.assertTrue(any(item[1] == "stop" for item in commands))

    def test_cleanup_refuses_container_with_foreign_ownership_label(self):
        commands = []

        def runner(command, **kwargs):
            commands.append(command)
            return subprocess.CompletedProcess(command, 0, json.dumps({devx.ROLE_LABEL: "someone-else"}), "")

        self.assertFalse(devx.cleanup_container("docker", "other-container", "my-run", runner))
        self.assertEqual(len(commands), 1)

    def test_readiness_times_out_without_waiting_past_budget(self):
        time_value = [0.0]
        attempts = []

        def clock():
            return time_value[0]

        def sleeper(delay):
            time_value[0] += delay

        def connector(_dsn, **_kwargs):
            attempts.append(1)
            raise OSError("connection refused")

        self.assertFalse(devx.wait_for_database(
            "postgresql://postgres:temporary@127.0.0.1:54321/disposable", timeout=1.5,
            max_attempts=10, retry_interval=1, connector=connector,
            clock=clock, sleeper=sleeper))
        self.assertEqual(len(attempts), 2)

    def test_host_readiness_retries_authentication_and_executes_select_one(self):
        import psycopg
        dsn = devx.make_dsn("postgres", "encoded/a b", 54321, "sus360_disposable")
        calls = []

        class Connection:
            def __enter__(self):
                return self
            def __exit__(self, *_args):
                return False
            def execute(self, query):
                self.query = query
                return self
            def fetchone(self):
                return (1,)

        def connector(actual_dsn, **kwargs):
            calls.append((actual_dsn, kwargs))
            if len(calls) < 3:
                raise psycopg.OperationalError("transient host port not ready")
            return Connection()

        self.assertTrue(devx.wait_for_database(
            dsn, timeout=10, max_attempts=5, retry_interval=0,
            connector=connector, sleeper=lambda _delay: None))
        self.assertEqual(len(calls), 3)
        self.assertTrue(all(item[0] == dsn for item in calls))
        self.assertTrue(all(item[1]["connect_timeout"] <= devx.DB_CONNECT_TIMEOUT_SECONDS for item in calls))

    def test_readiness_failure_reports_sanitized_bounded_diagnostic(self):
        from contextlib import redirect_stderr
        from io import StringIO
        import psycopg
        attempts = []
        diagnostics = StringIO()

        def connector(_dsn, **_kwargs):
            attempts.append(1)
            raise psycopg.OperationalError(
                "postgresql://postgres:must-not-log@127.0.0.1/sus360_disposable")

        with redirect_stderr(diagnostics):
            ready = devx.wait_for_database(
                "postgresql://postgres:also-secret@127.0.0.1:54321/sus360_disposable",
                timeout=30, max_attempts=3, retry_interval=0, connector=connector,
                sleeper=lambda _delay: None)
        self.assertFalse(ready)
        self.assertEqual(len(attempts), 3)
        self.assertIn("OperationalError", diagnostics.getvalue())
        self.assertNotIn("must-not-log", diagnostics.getvalue())
        self.assertNotIn("also-secret", diagnostics.getvalue())

    def test_child_failure_exit_code_is_preserved_and_logged(self):
        with tempfile.TemporaryDirectory() as folder:
            path = Path(folder) / "child.log"
            code = devx.run_logged([sys.executable, "-c", "raise SystemExit(7)"], log=path)
            self.assertEqual(code, 7)
            self.assertIn("raise SystemExit(7)", path.read_text())

    def test_logged_commands_redact_database_credentials(self):
        command = ["python", "benchmark.py", "--postgis-dsn",
                   "postgresql://postgres:temporary-secret@127.0.0.1:5432/test"]
        rendered = devx.display_command(command)
        self.assertIn("<redacted-dsn>", rendered)
        self.assertNotIn("temporary-secret", rendered)


if __name__ == "__main__":
    unittest.main()
