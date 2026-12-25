"""Private Silver pilot: pinned Bronze snapshots -> typed Parquet.

Polars builds tables and joins territories; DuckDB verifies the persisted
tables. Current GO/MG geography is experimental, not historical homologation.
"""
from __future__ import annotations

import argparse
import csv
from datetime import date, datetime
import io
import json
import os
from pathlib import Path
import re
import shutil
import tempfile
from uuid import UUID
import zipfile

import duckdb
import polars as pl

from .bronze import digest, json_bytes
from .connectors.base import ConnectorError, Download, Resource
from .connectors.cnes import CNESConnector, DECEMBER, MAX_ARCHIVE_BYTES, PILOT_UF, unsigned
from .connectors.http import HttpClient
from .connectors.ibge import IBGEConnector, HOSTS, PILOT_CODES, YEARS

VERSION = "silver-pilot-v1"
IBGE_REQUIRED = {"population-2024-pilot", "municipalities-uf-31", "municipalities-uf-52"}
CNES_REQUIRED = {"beds-2024"}
DIM_SCHEMA = {"ibge7":pl.String,"ibge6":pl.String,"uf":pl.String,"name":pl.String,"geo_basis":pl.String,"geo_sha256":pl.String}
POP_SCHEMA = {"ibge7":pl.String,"year":pl.Int16,"population":pl.Int64,"method":pl.String,"reference_date":pl.Date,
              "status":pl.String,"reason_code":pl.String,"source_sha256":pl.String}
BED_SCHEMA = {"ibge6":pl.String,"cnes":pl.String,"competence":pl.Date,"bed_type":pl.String,
              "bed_specialty":pl.String,"existing_count":pl.Int64,"sus_count":pl.Int64,"source_sha256":pl.String}
TABLES = ("dim_territory", "fact_population", "fact_bed_month")

class SilverError(ValueError):
    pass

def require(condition: bool, code: str) -> None:
    if not condition:
        raise SilverError(code)

def read_json(path: Path):
    try:
        return json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError, UnicodeError):
        raise SilverError("INVALID_METADATA") from None

def canonical_uuid(value: str) -> str:
    try:
        uid = str(UUID(value))
    except (ValueError, TypeError, AttributeError):
        raise SilverError("INVALID_RUN_ID") from None
    require(uid == value, "INVALID_RUN_ID")
    return uid

def entries_for(receipt: dict, source: str, required: set[str]) -> dict:
    require(isinstance(receipt, dict) and receipt.get("success") is True
            and receipt.get("publication_status") == "not_approved", "RUN_NOT_SUCCESSFUL")
    entries = receipt.get("resources")
    require(isinstance(entries, list) and bool(entries), "INVALID_RUN_RESOURCES")
    by_partition = {}
    for item in entries:
        require(isinstance(item, dict) and item.get("source_id") == source
                and item.get("outcome") in ("new_snapshot","known_content"), "WRONG_RUN_SOURCE")
        partition = item.get("partition")
        require(isinstance(partition,str) and partition not in by_partition, "DUPLICATE_RUN_PARTITION")
        by_partition[partition] = item
    require(required <= by_partition.keys(), "REQUIRED_PARTITION_MISSING")
    return by_partition

def select_run(root: Path, source: str, required: set[str], run_id: str | None) -> tuple[str, dict]:
    if run_id is not None:
        run_id = canonical_uuid(run_id)
        receipt = read_json(root / "runs" / f"{run_id}.json")
        require(receipt.get("run_id") == run_id if isinstance(receipt,dict) else False,"RUN_ID_MISMATCH")
        return run_id, entries_for(receipt,source,required)
    candidates = []
    for path in (root / "runs").glob("*.json"):
        try:
            uid = canonical_uuid(path.stem)
            receipt = read_json(path)
            require(isinstance(receipt,dict) and receipt.get("run_id") == uid,"RUN_ID_MISMATCH")
            entries = entries_for(receipt,source,required)
            stamp = datetime.fromisoformat(receipt["completed_at"])
            require(stamp.tzinfo is not None, "INVALID_RUN_TIME")
        except (SilverError, KeyError, ValueError, TypeError):
            continue
        candidates.append((stamp,uid,entries))
    require(bool(candidates), "NO_ELIGIBLE_RUN")
    _, uid, entries = max(candidates, key=lambda x:(x[0],x[1]))
    return uid,entries

def verified_input(root: Path, resource: Resource, entry: dict, payload_name: str) -> tuple[bytes,dict]:
    sha = entry.get("sha256")
    require(isinstance(sha,str) and bool(re.fullmatch(r"[0-9a-f]{64}",sha)), "INVALID_SNAPSHOT_HASH")
    relative = Path(resource.source_id,resource.partition,sha)
    require(entry.get("snapshot") == str(relative) and entry.get("url") == resource.url,"SNAPSHOT_REFERENCE_MISMATCH")
    folder = root / "snapshots" / relative
    manifest = read_json(folder / "manifest.json")
    expected = {"schema_version":"bronze-v1","source_id":resource.source_id,"partition":resource.partition,
                "url":resource.url,"sha256":sha,"payload":payload_name,"publication_status":"not_approved"}
    require(isinstance(manifest,dict) and all(manifest.get(k)==v for k,v in expected.items()),"MANIFEST_MISMATCH")
    try:
        with (folder/payload_name).open("rb") as stream:
            data=stream.read(MAX_ARCHIVE_BYTES+1)
    except OSError:
        raise SilverError("PAYLOAD_UNAVAILABLE") from None
    require(len(data)<=MAX_ARCHIVE_BYTES and len(data)==manifest.get("bytes")==entry.get("bytes")
            and digest(data)==sha,"PAYLOAD_INTEGRITY")
    return data,{"source_id":resource.source_id,"partition":resource.partition,"url":resource.url,"sha256":sha}

def load_sources(root: Path, ibge_entries: dict, cnes_entries: dict) -> tuple[dict, list]:
    resources={r.partition:r for r in IBGEConnector(HttpClient(HOSTS),years=YEARS).discover()}
    require(set(ibge_entries)<=resources.keys(),"UNSUPPORTED_IBGE_PARTITION")
    result, provenance={},[]
    for name,entry in sorted(ibge_entries.items()):
        resource=resources[name]
        data,meta=verified_input(root,resource,entry,"payload.json")
        IBGEConnector.validate(Download(resource,data,200,"application/json"))
        result[name]=(json.loads(data),meta["sha256"])
        provenance.append(meta)
    from .connectors.cnes import CNES_HOSTS, ZIP_MEDIA_TYPES
    cnes=CNESConnector(HttpClient(CNES_HOSTS,accepted_media_types=ZIP_MEDIA_TYPES)).discover()[0]
    require(set(cnes_entries)==CNES_REQUIRED,"UNSUPPORTED_CNES_PARTITION")
    data,meta=verified_input(root,cnes,cnes_entries[cnes.partition],"payload.zip")
    CNESConnector.validate(data)
    result[cnes.partition]=(data,meta["sha256"])
    provenance.append(meta)
    return result,provenance

def transform(sources: dict) -> dict[str,pl.DataFrame]:
    municipalities=[]
    for uf,state in PILOT_UF.items():
        values,sha=sources[f"municipalities-uf-{state}"]
        municipalities += [{"ibge7":str(r["id"]),"ibge6":str(r["id"])[:6],"uf":uf,"name":r["nome"],
                            "geo_basis":"current_snapshot_not_historical","geo_sha256":sha} for r in values]
    dim=pl.DataFrame(municipalities,schema=DIM_SCHEMA,strict=True).sort("ibge7")
    require(dim["ibge6"].n_unique()==dim.height and dim["ibge7"].n_unique()==dim.height,"AMBIGUOUS_CROSSWALK")
    require(set(PILOT_CODES)<=set(dim["ibge7"].to_list()),"PILOT_MUNICIPALITY_MISSING")
    population=[]
    for name,(rows,sha) in sorted(sources.items()):
        if not name.startswith("population-"):
            continue
        year=int(name.split("-")[1])
        found={r["D1C"]:int(r["V"]) for r in rows[1:]}
        for code in PILOT_CODES:
            value=found.get(code)
            population.append({"ibge7":code,"year":year,"population":value,
                "method":"census" if year==2022 else "estimate",
                "reference_date":None if value is None else date(year,8,1) if year==2022 else date(year,7,1),
                "status":"observed" if value is not None else "missing",
                "reason_code":None if value is not None else "SOURCE_EMPTY_2023",
                "source_sha256":sha})
    pop=pl.DataFrame(population,schema=POP_SCHEMA,strict=True).sort(["ibge7","year"])
    archive_data,sha=sources["beds-2024"]
    beds=[]
    with zipfile.ZipFile(io.BytesIO(archive_data)) as archive:
        with archive.open(DECEMBER) as stream:
            with io.TextIOWrapper(stream,encoding="latin1",newline="") as reader:
                for row in csv.DictReader(reader,delimiter=";",strict=True):
                    if row["UF"] not in PILOT_UF:
                        continue
                    beds.append({"ibge6":row["IBGE"],"cnes":row["CNES"],"competence":date(2024,12,1),
                                 "bed_type":row["TIPO_LEITO"].strip(),"bed_specialty":row["LEITO"].strip(),
                                 "existing_count":unsigned(row["QTDE_EXISTENTE"]),"sus_count":unsigned(row["QTDE_SUS"]),
                                 "source_sha256":sha})
    bed=pl.DataFrame(beds,schema=BED_SCHEMA,strict=True)
    # Preserve code strings and detect mapping fan-out, never infer the check digit.
    joined=bed.join(dim.select("ibge6","ibge7","uf","geo_sha256"),on="ibge6",how="left",validate="m:1")
    require(joined.height==bed.height and joined["ibge7"].null_count()==0,"UNRESOLVED_CROSSWALK")
    joined=joined.select("ibge7","ibge6","uf","cnes","competence","bed_type","bed_specialty",
                         "existing_count","sus_count","source_sha256","geo_sha256").sort(
                         ["ibge7","cnes","competence","bed_type","bed_specialty"])
    return dict(zip(TABLES,(dim,pop,joined),strict=True))

def verify_parquet(folder: Path) -> dict:
    con=duckdb.connect(":memory:")
    try:
        for table in TABLES:
            # Constant, internal table names, parameterized filename.
            con.read_parquet(str(folder/f"{table}.parquet")).create_view(table)
        queries={
            "territory_duplicate":"""SELECT count(*) FROM (SELECT ibge7 FROM dim_territory GROUP BY ibge7 HAVING count(*)>1)""",
            "crosswalk_duplicate":"""SELECT count(*) FROM (SELECT ibge6 FROM dim_territory GROUP BY ibge6 HAVING count(*)>1)""",
            "population_duplicate":"""SELECT count(*) FROM (SELECT ibge7,year FROM fact_population GROUP BY ALL HAVING count(*)>1)""",
            "population_domain":"""SELECT count(*) FROM fact_population WHERE status IS NULL OR status NOT IN ('observed','missing')
                OR (status='observed' AND (population IS NULL OR population<=0 OR reference_date IS NULL OR reason_code IS NOT NULL))
                OR (status='missing' AND (population IS NOT NULL OR reason_code IS NULL OR reference_date IS NOT NULL))""",
            "population_fk":"""SELECT count(*) FROM fact_population p LEFT JOIN dim_territory t USING(ibge7) WHERE t.ibge7 IS NULL""",
            "bed_duplicate":"""SELECT count(*) FROM (SELECT ibge7,cnes,competence,bed_type,bed_specialty FROM fact_bed_month GROUP BY ALL HAVING count(*)>1)""",
            "bed_domain":"""SELECT count(*) FROM fact_bed_month WHERE existing_count IS NULL OR sus_count IS NULL
                OR existing_count<0 OR sus_count<0 OR sus_count>existing_count OR competence IS NULL OR competence!=DATE '2024-12-01'""",
            "bed_fk":"""SELECT count(*) FROM fact_bed_month b LEFT JOIN dim_territory t USING(ibge7) WHERE t.ibge7 IS NULL
                OR b.ibge6!=t.ibge6 OR b.geo_sha256!=t.geo_sha256""",
        }
        checks={k:con.execute(q).fetchone()[0] for k,q in queries.items()}
        require(all(v==0 for v in checks.values()), "PARQUET_QUALITY_GATE")
        counts={t:con.execute(f"SELECT count(*) FROM {t}").fetchone()[0] for t in TABLES}
        require(all(v>0 for v in counts.values()),"EMPTY_TABLE")
        return {"rows":counts,"zero_violation_checks":checks}
    finally:
        con.close()

def verify_existing(folder: Path, identity: dict) -> dict:
    manifest=read_json(folder/"manifest.json")
    require(isinstance(manifest,dict) and manifest.get("identity")==identity,"SILVER_MANIFEST_CONFLICT")
    require(manifest.get("bundle_id")==folder.name and manifest.get("publication_status")=="not_approved",
            "SILVER_MANIFEST_CONFLICT")
    require(isinstance(manifest.get("tables"),dict) and set(manifest["tables"])==set(TABLES),
            "SILVER_TABLES_MISSING")
    for name,meta in manifest["tables"].items():
        path=folder/f"{name}.parquet"
        require(isinstance(meta,dict) and path.is_file() and digest(path.read_bytes())==meta.get("sha256"),
                "SILVER_PAYLOAD_INTEGRITY")
    quality=verify_parquet(folder)
    require(manifest.get("quality")==quality and all(manifest["tables"][t].get("rows")==quality["rows"][t]
            for t in TABLES),"SILVER_QUALITY_CONFLICT")
    return manifest

def build(root: Path, output: Path, *, ibge_run: str | None=None, cnes_run: str | None=None, latest: bool=False) -> dict:
    require((latest and ibge_run is None and cnes_run is None) or
            (not latest and ibge_run is not None and cnes_run is not None),"SELECT_BOTH_RUNS_OR_LATEST")
    uid_i,ie=select_run(root,"ibge",IBGE_REQUIRED,ibge_run)
    uid_c,ce=select_run(root,"cnes",CNES_REQUIRED,cnes_run)
    sources,provenance=load_sources(root,ie,ce)
    identity={"transform_version":VERSION,"inputs":provenance,"polars_version":pl.__version__,
              "duckdb_version":duckdb.__version__,"scope":"GO/MG current geography; December 2024 beds; selected pilot population years"}
    bundle_id=digest(json_bytes(identity))
    output.mkdir(parents=True,exist_ok=True,mode=0o700)
    folder=output/bundle_id
    outcome="new_bundle"
    if folder.exists():
        manifest=verify_existing(folder,identity)
        outcome="known_bundle"
    else:
        tables=transform(sources)
        stage=Path(tempfile.mkdtemp(prefix=".stage-",dir=output))
        try:
            for name,frame in tables.items():
                frame.write_parquet(stage/f"{name}.parquet",compression="zstd")
            quality=verify_parquet(stage)
            require(quality["rows"]=={name:df.height for name,df in tables.items()},"PARQUET_ROW_COUNT_MISMATCH")
            manifest={"identity":identity,"bundle_id":bundle_id,"publication_status":"not_approved","quality":quality,
                      "tables":{name:{"sha256":digest((stage/f"{name}.parquet").read_bytes()),"rows":df.height}
                                for name,df in tables.items()}}
            (stage/"manifest.json").write_bytes(json_bytes(manifest))
            # Atomic directory rename. A concurrent completed writer wins;
            # verify its bundle instead of overwriting any nonempty directory.
            try:
                os.rename(stage,folder)
            except OSError:
                if not folder.exists():
                    raise
                manifest=verify_existing(folder,identity)
                outcome="known_bundle"
        finally:
            if stage.exists():
                shutil.rmtree(stage)
    return {"outcome":outcome,"bundle_id":bundle_id,"path":str(folder),"ibge_run":uid_i,"cnes_run":uid_c,
            "publication_status":"not_approved","quality":manifest["quality"]}

def main() -> None:
    parser=argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--bronze",type=Path,default=Path(".local/bronze"))
    parser.add_argument("--output",type=Path,default=Path(".local/silver"))
    parser.add_argument("--ibge-run")
    parser.add_argument("--cnes-run")
    parser.add_argument("--latest",action="store_true",help="Explicitly select latest successful complete run per source")
    args=parser.parse_args()
    try:
        print(json.dumps(build(args.bronze,args.output,ibge_run=args.ibge_run,cnes_run=args.cnes_run,latest=args.latest),indent=2))
    except (SilverError,ConnectorError,OSError,duckdb.Error,pl.exceptions.PolarsError) as exc:
        parser.exit(1,f"Silver build failed: {exc if isinstance(exc,(SilverError,ConnectorError)) else type(exc).__name__}\n")

if __name__=="__main__":
    main()
