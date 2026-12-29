#!/usr/bin/env python3
"""Measure M2.5.1 build and verification in separate child processes."""
from __future__ import annotations

import argparse
import importlib.metadata
import json
import os
from pathlib import Path
import re
import subprocess
import sys
import tempfile
from time import perf_counter
from time import sleep


def candidate_path(output_root: Path, candidate_id: str) -> Path:
    if not re.fullmatch(r"[0-9a-f]{64}", candidate_id):
        raise ValueError("invalid candidate id")
    return output_root.resolve() / candidate_id


def validate_verification_payload(payload: object, expected_candidate_id: str) -> str | None:
    """Validate the verifier JSON protocol before reporting stage success."""
    if not isinstance(payload, dict):
        return "verification stdout is not a JSON object"
    if payload.get("candidate_id") != expected_candidate_id:
        return "verification candidate_id does not match build candidate_id"
    counts = payload.get("feature_counts")
    if (not isinstance(counts, dict) or set(counts) != {"country", "state", "municipality"}
            or any(not isinstance(value, int) or isinstance(value, bool) or value < 0
                   for value in counts.values())):
        return "verification feature_counts schema is invalid"
    quarantined_count = payload.get("quarantined_count")
    rejections = payload.get("rejections")
    if (not isinstance(quarantined_count, int) or isinstance(quarantined_count, bool)
            or quarantined_count < 0 or not isinstance(rejections, list)
            or len(rejections) != quarantined_count):
        return "verification quarantine schema is invalid"
    for item in rejections:
        if (not isinstance(item, dict) or item.get("source_kind") not in counts
                or not isinstance(item.get("ibge_code"), str)
                or not isinstance(item.get("reason"), str)):
            return "verification rejection record schema is invalid"
    return None


def benchmark_exit_code(build_return_code: int, verification_return_code: int | None,
                        completed: bool) -> int:
    if completed:
        return 0
    if build_return_code:
        return build_return_code
    if verification_return_code:
        return verification_return_code
    return 1


def verification_stage_result(checked: dict, expected_candidate_id: str) -> tuple[dict, dict | None]:
    result = dict(checked)
    stdout = result.pop("stdout", "")
    if result.get("return_code") != 0:
        return result, None
    try:
        payload = json.loads(stdout)
    except (ValueError, TypeError):
        payload = None
    protocol_error = validate_verification_payload(payload, expected_candidate_id)
    if protocol_error:
        result["return_code"] = 1
        result["protocol_error"] = protocol_error
        return result, None
    return {**result, **payload}, payload


def sanitize(text: str, limit: int = 16_384) -> str:
    return text[-limit:].replace(str(Path.home()), "~")


def run_measured(command: list[str], env: dict[str, str]) -> dict:
    """Collect one child's peak RSS, elapsed time, and bounded diagnostics.

    Linux carries a process' historical ``ru_maxrss`` across ``exec``. A
    benchmark launched by a memory-heavy test runner can therefore report the
    runner's high-water mark instead of the measured command's. Read the
    child's post-exec VmHWM while it runs and retain wait4 as a fallback.
    """
    with tempfile.TemporaryFile() as stdout_file, tempfile.TemporaryFile() as stderr_file:
        started = perf_counter()
        process = subprocess.Popen(command, env=env, stdout=stdout_file, stderr=stderr_file)
        sampled_peak_rss_bytes = 0
        try:
            while True:
                try:
                    status_text = Path(f"/proc/{process.pid}/status").read_text(encoding="ascii")
                    for line in status_text.splitlines():
                        if line.startswith("VmHWM:"):
                            sampled_peak_rss_bytes = max(
                                sampled_peak_rss_bytes, int(line.split()[1]) * 1024)
                            break
                except (OSError, ValueError, IndexError):
                    pass
                try:
                    waited_pid, status, usage = os.wait4(process.pid, os.WNOHANG)
                    if waited_pid:
                        break
                    sleep(0.005)
                except InterruptedError:
                    continue
        except BaseException:
            process.kill()
            process.wait()
            raise
        elapsed = perf_counter() - started
        process.returncode = os.waitstatus_to_exitcode(status)
        stdout_file.seek(0)
        stdout = stdout_file.read()
        stderr_file.seek(0, os.SEEK_END)
        stderr_size = stderr_file.tell()
        stderr_file.seek(max(0, stderr_size - 16_384))
        stderr = stderr_file.read().decode("utf-8", errors="replace")
        peak_rss_bytes = sampled_peak_rss_bytes or usage.ru_maxrss * 1024
        return {"return_code": process.returncode, "elapsed_seconds": elapsed,
                "peak_rss_bytes": peak_rss_bytes,
                "peak_rss_mib": round(peak_rss_bytes / (1024 * 1024), 3),
                "stdout": stdout.decode("utf-8", errors="replace"),
                "stderr_tail": sanitize(stderr)}


def package_versions() -> dict[str, str | None]:
    versions = {"python": sys.version}
    for package in ("geopandas", "pyogrio", "pyproj", "shapely", "psycopg"):
        try:
            versions[package] = importlib.metadata.version(package)
        except importlib.metadata.PackageNotFoundError:
            versions[package] = None
    return versions


def matching_workspace(bronze_root: Path, output_root: Path,
                       invalid_policy: str,
                       repair_authorization: Path | None = None) -> tuple[Path | None, dict[str, str]]:
    # Mirror the build's key, including exact validated payload hashes.
    sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))
    from sus360.geospatial import (PROCESSING_VERSION, SOURCES, canonical_json,
                                   digest, sha256_file)
    source_hashes = {}
    for kind, source in SOURCES.items():
        folder = bronze_root / "snapshots/ibge-mmd-2024" / kind
        matches = []
        for manifest_path in folder.glob("*/manifest.json") if folder.exists() else ():
            manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
            payload = manifest_path.parent / "payload.zip"
            if (manifest.get("source_url") == source["url"]
                    and payload.is_file()
                    and sha256_file(payload) == manifest.get("payload_sha256")):
                matches.append(manifest["payload_sha256"])
        if len(matches) != 1:
            return None, {}
        source_hashes[kind] = matches[0]
    authorization = (json.loads(repair_authorization.read_text(encoding="utf-8"))
                     if repair_authorization else None)
    repair_sha = digest(canonical_json(authorization)) if authorization else None
    key = digest(canonical_json({"source_hashes": source_hashes,
                                 "processing_version": PROCESSING_VERSION,
                                 "invalid_policy": invalid_policy,
                                 "repair_authorization_sha256": repair_sha}))[:32]
    workspace = output_root / f".geography.{key}.work"
    return (workspace if workspace.is_dir() else None), source_hashes


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--bronze-root", type=Path, default=Path(".local/bronze/geography"))
    parser.add_argument("--output-root", type=Path, default=Path(".local/geography/candidates"))
    parser.add_argument("--output", type=Path, required=True)
    parser.add_argument("--invalid-policy", choices=("reject", "quarantine"), default="reject")
    parser.add_argument("--repair-authorization", type=Path)
    args = parser.parse_args()
    repo_root = Path(__file__).resolve().parents[1]
    bronze_root = args.bronze_root.resolve()
    output_root = args.output_root.resolve()
    output_root.mkdir(parents=True, exist_ok=True)
    env = {**os.environ, "PYTHONPATH": str(repo_root / "src")}
    matching, source_hashes = matching_workspace(bronze_root, output_root, args.invalid_policy,
                                                  args.repair_authorization)
    from sus360.geospatial import PROCESSING_VERSION, SOURCE_VERSION
    existing_workspaces = [matching.name] if matching else []
    existing_candidates = sorted(path.name for path in output_root.iterdir()
                                 if path.is_dir() and re.fullmatch(r"[0-9a-f]{64}", path.name))
    run_mode = "resume" if existing_workspaces else "cold"
    command = [sys.executable, "-m", "sus360.geospatial", "process",
               "--bronze-root", str(bronze_root), "--output-root", str(output_root),
               "--invalid-policy", args.invalid_policy]
    if args.repair_authorization:
        command.extend(["--repair-authorization", str(args.repair_authorization.resolve())])
    build = run_measured(command, env)
    build_manifest = None
    candidate_id = None
    try:
        build_manifest = json.loads(build.pop("stdout")) if build["return_code"] == 0 else None
        candidate_id = build_manifest.get("candidate_id") if isinstance(build_manifest, dict) else None
        if candidate_id is not None:
            candidate_path(output_root, candidate_id)
    except (ValueError, TypeError):
        build["stdout_parse_error"] = True
        build["return_code"] = build["return_code"] or 1
        build_manifest = None
        candidate_id = None
    candidate = candidate_path(output_root, candidate_id) if candidate_id else None

    verification = None
    rejections = []
    if candidate and candidate.is_dir():
        verify_code = (
            "import json,sys; from pathlib import Path; "
            "from sus360.geospatial import verify_candidate,_iter_quarantine_collection,quarantine_source_code; "
            "p=Path(sys.argv[1]); m=verify_candidate(p); "
            "r=[]; q=p/'quarantine/invalid.geojson'; "
            "r=[{'source_kind':x.get('source_kind'),'ibge_code':quarantine_source_code(x),"
            "'reason':x.get('reason')} for x in _iter_quarantine_collection(q,m['processing_version'])] if q.exists() else []; "
            "print(json.dumps({'candidate_id':m['candidate_id'],'feature_counts':m['feature_counts'],"
            "'quarantined_count':m['quarantined_count'],'rejections':r},ensure_ascii=False))"
        )
        checked = run_measured([sys.executable, "-c", verify_code, str(candidate)], env)
        verification, verification_payload = verification_stage_result(checked, candidate_id)
        if verification_payload:
            rejections = verification_payload["rejections"]
    total_elapsed = build["elapsed_seconds"] + (verification["elapsed_seconds"] if verification else 0)
    rss_values = [build["peak_rss_mib"]]
    if verification:
        rss_values.append(verification["peak_rss_mib"])
    result = {
        "benchmark": "360SUS M2.5.2 national build and verification",
        "run_mode": run_mode,
        "command": command,
        "existing_candidate_ids_before_run": existing_candidates,
        "existing_workspaces_before_run": existing_workspaces,
        "bronze_payload_sha256": source_hashes,
        "source_version": SOURCE_VERSION,
        "processing_version": PROCESSING_VERSION,
        "repair_authorization": str(args.repair_authorization.resolve()) if args.repair_authorization else None,
        "build": build,
        "verification": verification,
        "candidate_id": candidate_id,
        "candidate_path": str(candidate) if candidate else None,
        "rejections": rejections,
        "total_elapsed_seconds": total_elapsed,
        "combined_peak_rss_mib": max(rss_values),
        "environment": package_versions(),
        "completed": bool(build["return_code"] == 0 and verification
                          and verification["return_code"] == 0
                          and verification.get("candidate_id") == candidate_id),
    }
    args.output.parent.mkdir(parents=True, exist_ok=True)
    args.output.write_text(json.dumps(result, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    print(args.output)
    return benchmark_exit_code(build["return_code"],
                               verification.get("return_code") if verification else None,
                               result["completed"])


if __name__ == "__main__":
    raise SystemExit(main())
