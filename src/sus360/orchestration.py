"""Dagster definitions for the private, fixed-scope 360SUS pilot.

The scheduler is opt-in. No asset publishes data to the public API.
"""
import argparse
import json
import os
from pathlib import Path

from dagster import (
    AssetExecutionContext, AssetSelection, ConfigurableResource, DagsterInstance,
    DefaultScheduleStatus, Definitions, Failure, Output, ScheduleDefinition,
    asset, define_asset_job, in_process_executor, mem_io_manager,
)

from .bronze import BronzeStore
from .connectors.cnes import CNESConnector, CNES_HOSTS, MAX_ARCHIVE_BYTES, ZIP_MEDIA_TYPES
from .connectors.http import HttpClient
from .connectors.ibge import HOSTS, IBGEConnector, YEARS
from .silver import IBGE_REQUIRED, CNES_REQUIRED, select_run, build as build_silver
from .gold import build as build_gold


class BatchSettings(ConfigurableResource):
    mode: str = "refresh"
    local_root: str = ".local"
    project_dir: str = "dbt"
    ibge_run: str = ""
    cnes_run: str = ""

    def validate_selection(self):
        if self.mode == "refresh" and not self.ibge_run and not self.cnes_run:
            return
        if self.mode == "replay" and self.ibge_run and self.cnes_run:
            return
        raise Failure("Select refresh or replay with both explicit Bronze receipt IDs.")

    @property
    def root(self):
        return Path(self.local_root).resolve()


def connector_for(source):
    if source == "ibge":
        return IBGEConnector(HttpClient(HOSTS), years=YEARS)
    if source == "cnes":
        return CNESConnector(HttpClient(CNES_HOSTS, timeout=20,
                                       max_bytes=MAX_ARCHIVE_BYTES, accepted_media_types=ZIP_MEDIA_TYPES))
    raise ValueError("UNSUPPORTED_SOURCE")


def bronze_output(context, batch, source):
    batch.validate_selection()
    root = batch.root / "bronze"
    if batch.mode == "refresh":
        receipt = BronzeStore(root).collect(connector_for(source))
        run_id = receipt["run_id"]
        entries = receipt["resources"]
        if not receipt["success"]:
            failed = [e["partition"] for e in entries if e["outcome"] == "failed"]
            raise Failure(f"{source.upper()} collection failed; receipt={run_id}; partitions={','.join(failed)}",
                          metadata={"receipt_id": run_id, "failed_partitions": len(failed)})
    else:
        run_id = batch.ibge_run if source == "ibge" else batch.cnes_run
        required = IBGE_REQUIRED if source == "ibge" else CNES_REQUIRED
        run_id, entries_by_partition = select_run(root, source, required, run_id)
        entries = list(entries_by_partition.values())
    counts = {s: sum(e["outcome"] == s for e in entries) for s in ("new_snapshot", "known_content")}
    # Refresh also checks completeness before calling this stage successful.
    select_run(root, source, IBGE_REQUIRED if source == "ibge" else CNES_REQUIRED, run_id)
    return Output({"receipt_id": run_id, "dagster_run_id": context.run.run_id, "mode": batch.mode},
                  metadata={"receipt_id": run_id, "mode": batch.mode, "partitions": len(entries),
                            "new_snapshots": counts["new_snapshot"] if batch.mode == "refresh" else 0,
                            "known_snapshots": counts["known_content"] if batch.mode == "refresh" else 0,
                            "publication_status": "not_approved"})


def same_run(context, *inputs):
    # Full batch reruns only: never consume an asset's old IO-manager result
    # after selectively materializing downstream assets in a different run.
    if not all(isinstance(item, dict) and item.get("dagster_run_id") == context.run.run_id for item in inputs):
        raise Failure("Upstream output is from another Dagster run; execute the full pilot_batch.")


@asset(group_name="bronze", description="Collect IBGE 2022–2025 or select one explicit receipt.")
def bronze_ibge(context: AssetExecutionContext, batch: BatchSettings):
    return bronze_output(context, batch, "ibge")


@asset(group_name="bronze", description="Collect CNES 2024 beds or select one explicit receipt.")
def bronze_cnes(context: AssetExecutionContext, batch: BatchSettings):
    return bronze_output(context, batch, "cnes")


@asset(group_name="silver", description="Verify the two receipts from this run; build typed Parquet.")
def silver_bundle(context: AssetExecutionContext, batch: BatchSettings, bronze_ibge: dict, bronze_cnes: dict):
    same_run(context, bronze_ibge, bronze_cnes)
    result = build_silver(batch.root / "bronze", batch.root / "silver",
                          ibge_run=bronze_ibge["receipt_id"], cnes_run=bronze_cnes["receipt_id"])
    return Output({"dagster_run_id": context.run.run_id, "bundle_id": result["bundle_id"]},
                  metadata={"bundle_id": result["bundle_id"], "outcome": result["outcome"],
                            "ibge_receipt": bronze_ibge["receipt_id"], "cnes_receipt": bronze_cnes["receipt_id"],
                            "rows": result["quality"]["rows"], "publication_status": "not_approved"})


@asset(group_name="gold", description="Run dbt models and tests against this run's Silver bundle.")
def gold_bundle(context: AssetExecutionContext, batch: BatchSettings, silver_bundle: dict):
    same_run(context, silver_bundle)
    result = build_gold(batch.root / "silver" / silver_bundle["bundle_id"],
                        batch.root / "gold", Path(batch.project_dir))
    return Output(result, metadata={"bundle_id": result["bundle_id"], "outcome": result["outcome"],
                                    "rows": result["rows"], "dbt_tests_passed": result["dbt_tests_passed"],
                                    "publication_status": "not_approved"})


def run_config(settings):
    return {"resources": {"batch": {"config": settings.model_dump()}}}


pilot_batch = define_asset_job("pilot_batch", selection=AssetSelection.all(),
                               executor_def=in_process_executor,
                               description="Run the entire fixed-scope batch; never promote public data.")
weekly_refresh = ScheduleDefinition(
    name="weekly_pilot_refresh", job=pilot_batch, cron_schedule="0 3 * * 1",
    execution_timezone="America/Sao_Paulo",
    run_config=run_config(BatchSettings(mode="refresh")),
    default_status=DefaultScheduleStatus.STOPPED,
)
defs = Definitions(assets=[bronze_ibge, bronze_cnes, silver_bundle, gold_bundle],
                   jobs=[pilot_batch], schedules=[weekly_refresh],
                   resources={"batch": BatchSettings.configure_at_launch(), "io_manager": mem_io_manager})


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    mode = parser.add_mutually_exclusive_group(required=True)
    mode.add_argument("--refresh", action="store_true", help="Fetch the fixed 2022–2025 / 2024 pilot from sources")
    mode.add_argument("--replay", nargs=2, metavar=("IBGE_RECEIPT", "CNES_RECEIPT"),
                      help="Use two explicit successful Bronze receipts, without network fetches")
    parser.add_argument("--local-root", default=".local")
    parser.add_argument("--project-dir", default="dbt")
    args = parser.parse_args()
    settings = BatchSettings(mode="refresh" if args.refresh else "replay", local_root=args.local_root,
                             project_dir=args.project_dir, ibge_run=args.replay[0] if args.replay else "",
                             cnes_run=args.replay[1] if args.replay else "")
    # Use persistent local instance by default; explicit DAGSTER_HOME may override.
    home = Path(os.environ.setdefault("DAGSTER_HOME", str(settings.root / "dagster"))).resolve()
    os.environ["DAGSTER_HOME"] = str(home)
    home.mkdir(mode=0o700, parents=True, exist_ok=True)
    with DagsterInstance.get() as instance:
        result = defs.get_job_def("pilot_batch").execute_in_process(
            run_config=run_config(settings), instance=instance, raise_on_error=False)
        if not result.success:
            parser.exit(1, f"Batch failed; Dagster run ID: {result.run_id}\n")
        print(json.dumps({"dagster_run_id": result.run_id, **result.output_for_node("gold_bundle")}, indent=2))


if __name__ == "__main__":
    main()
