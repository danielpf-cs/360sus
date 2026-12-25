"""Build a private, content-addressed candidate from minimized Discovery CSVs.

These files are derived input snapshots, not raw official downloads.
No candidate is ever promoted by this module.
"""
from __future__ import annotations

import argparse
import csv
import hashlib
import io
import json
import os
import re
import tempfile
from collections import defaultdict
from decimal import Decimal, localcontext
from pathlib import Path

CODES = {"5208707": "Goiânia", "3170206": "Uberlândia"}
YEAR = 2024
VERSION = "pilot-0.1"
POP_FIELDS = ("ibge7", "ano", "populacao", "status", "referencia")
BED_FIELDS = ("competencia", "ibge7", "cnes", "tipo_leito", "leito", "qtde_existente", "qtde_sus")
MAX_BYTES = 16 * 1024 * 1024


class QualityError(ValueError):
    """An input violates the pilot's data contract."""


def sha(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def canon(obj: object) -> bytes:
    return (json.dumps(obj, sort_keys=True, ensure_ascii=False, separators=(",", ":")) + "\n").encode()


def read_csv(path: Path, fields: tuple[str, ...]) -> tuple[list[dict[str, str]], str]:
    with path.open("rb") as stream:
        raw = stream.read(MAX_BYTES + 1)
    if len(raw) > MAX_BYTES:
        raise QualityError("input exceeds pilot size limit")
    try:
        reader = csv.DictReader(io.StringIO(raw.decode("utf-8-sig"), newline=""), strict=True)
        if reader.fieldnames is None or tuple(reader.fieldnames) != fields:
            raise QualityError(f"unexpected CSV schema: {path.name}")
        rows = list(reader)
        if any(None in row or any(v is None for v in row.values()) for row in rows):
            raise QualityError(f"malformed CSV row: {path.name}")
    except (UnicodeDecodeError, csv.Error) as exc:
        raise QualityError(f"invalid CSV: {path.name}") from exc
    return rows, sha(raw)


def unsigned(value: str) -> int:
    if not re.fullmatch(r"[0-9]{1,12}", value):
        raise QualityError("invalid nonnegative integer")
    return int(value)


def territory(code: str) -> str:
    if code not in CODES:
        raise QualityError("territory outside the verified pilot crosswalk")
    return code


def populations(rows: list[dict[str, str]]) -> dict[str, int | None]:
    out: dict[str, int | None] = {}
    seen = set()
    for row in rows:
        code = territory(row["ibge7"])
        year = unsigned(row["ano"])
        key = (code, year)
        if key in seen:
            raise QualityError("duplicate population key")
        seen.add(key)
        if year != YEAR:
            continue
        if row["status"] != "observado":
            if row["populacao"]:
                raise QualityError("unobserved population with value")
            out[code] = None
            continue
        if row["referencia"] != "estimativa":
            raise QualityError("unexpected 2024 population method")
        value = unsigned(row["populacao"])
        if not value:
            raise QualityError("nonpositive population")
        out[code] = value
    return out


def beds(rows: list[dict[str, str]]) -> dict[str, int]:
    totals: dict[str, int] = defaultdict(int)
    seen = set()
    for row in rows:
        code = territory(row["ibge7"])
        if row["competencia"] != "202412" or not re.fullmatch(r"[0-9]{7}", row["cnes"]):
            raise QualityError("invalid bed competence or CNES code")
        bed_type, specialty = row["tipo_leito"].strip(), row["leito"].strip()
        if not bed_type or not specialty:
            raise QualityError("missing bed class")
        key = (code, row["competencia"], row["cnes"], bed_type, specialty)
        if key in seen:
            raise QualityError("duplicate bed key")
        seen.add(key)
        existing, sus = unsigned(row["qtde_existente"]), unsigned(row["qtde_sus"])
        if sus > existing:
            raise QualityError("SUS beds exceed existing beds")
        totals[code] += sus  # explicit zero row is not absence
    return dict(totals)


def observation(code: str, ind: str, value: str | None, hashes: list[str],
                numerator: str | None = None, denominator: str | None = None) -> dict:
    return {
        "territory_id": code, "indicator_id": ind, "year": YEAR,
        "value": value, "numerator": numerator, "denominator": denominator,
        "status": "provisional" if value is not None else "missing",
        "reason_code": "EXTERNAL_RECONCILIATION_PENDING" if value is not None else "INPUT_MISSING",
        "input_sha256": hashes,
    }


def build(pop_path: Path, bed_path: Path, output: Path) -> Path:
    pop_rows, pop_hash = read_csv(pop_path, POP_FIELDS)
    bed_rows, bed_hash = read_csv(bed_path, BED_FIELDS)
    pop, leitos = populations(pop_rows), beds(bed_rows)
    observations = []
    for code in CODES:
        p, b = pop.get(code), leitos.get(code)
        rate = None
        if p is not None and b is not None:
            with localcontext() as ctx:
                ctx.prec = 40
                rate = format((Decimal(b) * 1000 / Decimal(p)).quantize(Decimal("0.00000001")), "f")
        observations.extend([
            observation(code, "I01", str(p) if p is not None else None, [pop_hash]),
            observation(code, "I06", str(b) if b is not None else None, [bed_hash]),
            observation(code, "I07", rate, [bed_hash, pop_hash],
                        str(b) if rate is not None else None,
                        str(p) if rate is not None else None),
        ])
    payload = {
        "schema_version": VERSION, "state": "candidate", "scope": "two-municipality-pilot",
        "warning": "Experimental; not approved or externally reconciled; no national coverage claim.",
        "inputs": {"ibge_minimized_csv_sha256": pop_hash, "cnes_minimized_csv_sha256": bed_hash},
        "observations": observations,
    }
    data = canon(payload)
    candidate_id = sha(data)
    output.mkdir(mode=0o700, parents=True, exist_ok=True)
    target = output / (candidate_id + ".json")
    # atomic publication of immutable candidate; no public pointer
    with tempfile.NamedTemporaryFile(dir=output, delete=False) as tmp:
        tmp.write(data)
        tmp.flush()
        os.fsync(tmp.fileno())
        temporary = Path(tmp.name)
    try:
        try:
            os.link(temporary, target)
        except FileExistsError:
            if target.read_bytes() != data:
                raise QualityError("existing candidate content disagrees with its hash")
    finally:
        temporary.unlink(missing_ok=True)
    return target


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--population", type=Path, required=True)
    parser.add_argument("--beds", type=Path, required=True)
    parser.add_argument("--output", type=Path, default=Path(".local/candidates"))
    args = parser.parse_args()
    try:
        print(build(args.population, args.beds, args.output))
    except (QualityError, OSError) as exc:
        parser.exit(1, f"Pilot failed: {exc}\n")


if __name__ == "__main__":
    main()
