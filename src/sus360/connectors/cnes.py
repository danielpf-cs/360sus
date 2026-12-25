"""CNES annual beds archive pilot. Validate the container and December pilot.

All 12 members are read, CRC-checked and schema-checked. Only GO/MG December
rows receive the record-level quality checks; no national coverage claim.
No extraction to the filesystem, no establishment/patient data.
"""
from __future__ import annotations

import csv
from dataclasses import replace
import io
import re
import stat
import zipfile
import zlib

from .base import BaseConnector, ConnectorError, Download, Resource
from .http import HttpClient

CNES_HOSTS = {"s3.sa-east-1.amazonaws.com"}
ZIP_MEDIA_TYPES = frozenset({"application/zip", "application/x-zip-compressed", "application/octet-stream"})
URL = "https://s3.sa-east-1.amazonaws.com/ckan.saude.gov.br/saes/drac/CNES_Leito/csv/cnes_leitos_cadastrados_2024_csv.zip"
MAX_ARCHIVE_BYTES = 10 * 1024 * 1024
MAX_MEMBER_BYTES = 12 * 1024 * 1024
MAX_TOTAL_BYTES = 128 * 1024 * 1024
MAX_EXPANSION_RATIO = 100
MONTHS = ("jan", "fev", "mar", "abr", "mai", "jun", "jul", "ago", "set", "out", "nov", "dez")
EXPECTED_NAMES = {f"cnes_leitos_cadastrados_{m}_2024.csv" for m in MONTHS}
DECEMBER = "cnes_leitos_cadastrados_dez_2024.csv"
FIELDS = {"COMPETENCIA", "UF", "IBGE", "MUNICIPIO", "CNES", "TIPO_UNIDADE",
          "NOVA_CLASSIFICACAO_ESTABELECIMENTOS", "GRUPO_NAT_JUR", "TIPO_LEITO", "LEITO",
          "QTDE_EXISTENTE", "QTDE_SUS"}
PILOT_UF = {"GO": "52", "MG": "31"}

def unsigned(value: str) -> int:
    if not re.fullmatch(r"[0-9]{1,12}", value):
        raise ConnectorError("INVALID_BED_COUNT")
    return int(value)

class CNESConnector(BaseConnector):
    def __init__(self, client: HttpClient, *, years: tuple[int, ...] = (2024,)):
        if years != (2024,):
            raise ValueError("CNES beds pilot supports only 2024; other years require schema review")
        self.client = client

    def discover(self) -> tuple[Resource, ...]:
        return (Resource("cnes", "beds-2024", URL),)

    def fetch(self, resource: Resource) -> Download:
        if resource not in self.discover():
            raise ConnectorError("UNKNOWN_RESOURCE")
        result = self.client.get(resource)
        quality = self.validate(result.body)
        return replace(result, payload_format="zip", record_count=quality["december_rows"],
                       data_status="present", validation_details=quality)

    @staticmethod
    def validate(body: bytes) -> dict[str, str | int]:
        if len(body) > MAX_ARCHIVE_BYTES:
            raise ConnectorError("ZIP_TOO_LARGE")
        try:
            with zipfile.ZipFile(io.BytesIO(body)) as archive:
                entries = archive.infolist()
                if len(entries) != 12 or {e.filename for e in entries} != EXPECTED_NAMES:
                    raise ConnectorError("UNEXPECTED_ZIP_MEMBERS")
                total = 0
                for entry in entries:
                    mode = entry.external_attr >> 16
                    if (entry.is_dir() or stat.S_ISLNK(mode) or entry.flag_bits & 1
                            or entry.compress_type not in (zipfile.ZIP_STORED, zipfile.ZIP_DEFLATED)):
                        raise ConnectorError("UNSAFE_ZIP_MEMBER")
                    if entry.file_size <= 0 or entry.file_size > MAX_MEMBER_BYTES:
                        raise ConnectorError("ZIP_MEMBER_SIZE")
                    if entry.file_size > MAX_EXPANSION_RATIO * max(entry.compress_size, 1):
                        raise ConnectorError("ZIP_EXPANSION_RATIO")
                    total += entry.file_size
                    if total > MAX_TOTAL_BYTES:
                        raise ConnectorError("ZIP_TOTAL_SIZE")
                # Check every member, including CRC (read to EOF). Limit actual
                # expanded bytes as well as metadata; never extract archive paths.
                december_rows = 0
                pilot_rows = 0
                pilots_with_data = set()
                seen = set()
                actual_total = 0
                for entry in entries:
                    with archive.open(entry) as stream:
                        raw = stream.read(MAX_MEMBER_BYTES + 1)
                    if len(raw) > MAX_MEMBER_BYTES or len(raw) != entry.file_size:
                        raise ConnectorError("ZIP_MEMBER_SIZE")
                    actual_total += len(raw)
                    if actual_total > MAX_TOTAL_BYTES:
                        raise ConnectorError("ZIP_TOTAL_SIZE")
                    reader = csv.DictReader(io.StringIO(raw.decode("latin1"), newline=""),
                                            delimiter=";", strict=True)
                    header = reader.fieldnames
                    # Strict allow-list guards unexpected columns, including PII.
                    if header is None or len(header) != len(FIELDS) or set(header) != FIELDS:
                        raise ConnectorError("CNES_SCHEMA_DRIFT")
                    if entry.filename != DECEMBER:
                        continue
                    for row in reader:
                        december_rows += 1
                        if None in row or any(v is None for v in row.values()):
                            raise ConnectorError("MALFORMED_CNES_ROW")
                        if row["UF"] not in PILOT_UF:
                            if row["IBGE"][:2] in PILOT_UF.values():
                                raise ConnectorError("INVALID_CNES_KEY")
                            continue
                        if (row["COMPETENCIA"] != "202412"
                                or not re.fullmatch(r"[0-9]{6}", row["IBGE"])
                                or not row["IBGE"].startswith(PILOT_UF[row["UF"]])
                                or not re.fullmatch(r"[0-9]{7}", row["CNES"])):
                            raise ConnectorError("INVALID_CNES_KEY")
                        bed_type, bed = row["TIPO_LEITO"].strip(), row["LEITO"].strip()
                        if not bed_type or not bed:
                            raise ConnectorError("MISSING_BED_CLASS")
                        key = (row["COMPETENCIA"], row["IBGE"], row["CNES"], bed_type, bed)
                        if key in seen:
                            raise ConnectorError("DUPLICATE_CNES_BED")
                        seen.add(key)
                        existing, sus = unsigned(row["QTDE_EXISTENTE"]), unsigned(row["QTDE_SUS"])
                        if sus > existing:
                            raise ConnectorError("SUS_EXCEEDS_EXISTING")
                        pilot_rows += 1
                        pilots_with_data.add(row["UF"])
                if pilots_with_data != set(PILOT_UF):
                    raise ConnectorError("PILOT_SCOPE_MISSING")
                return {"archive_members": len(entries), "expanded_bytes": actual_total,
                        "december_rows": december_rows, "pilot_rows_validated": pilot_rows,
                        "validation_scope": "December 2024 GO/MG record checks; all member headers and CRC",
                        "coverage_status": "not_approved"}
        except (zipfile.BadZipFile, EOFError, RuntimeError, OSError, csv.Error,
                NotImplementedError, zlib.error) as exc:
            if isinstance(exc, ConnectorError):
                raise
            raise ConnectorError("INVALID_CNES_ARCHIVE") from None
