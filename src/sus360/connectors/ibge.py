"""IBGE pilot connector. Only the approved-for-testing 2022–2025 recuts."""
from dataclasses import replace
import json
import re

from .base import BaseConnector, ConnectorError, Download, Resource
from .http import HttpClient

SIDRA = "https://apisidra.ibge.gov.br"
LOCALIDADES = "https://servicodados.ibge.gov.br"
HOSTS = {"apisidra.ibge.gov.br", "servicodados.ibge.gov.br"}
PILOT_CODES = ("5208707", "3170206")
PILOT_STATES = ("52", "31")
YEARS = (2022, 2023, 2024, 2025)

def unique_object(pairs):
    result = {}
    for key, value in pairs:
        if key in result:
            raise ConnectorError("DUPLICATE_JSON_KEY")
        result[key] = value
    return result


def invalid_constant(_):
    raise ConnectorError("INVALID_JSON_CONSTANT")


class IBGEConnector(BaseConnector):
    def __init__(self, client: HttpClient, *, years: tuple[int, ...] = (2024,)):
        if not years or len(set(years)) != len(years) or any(y not in YEARS for y in years):
            raise ValueError("years must be unique and in 2022–2025")
        self.client, self.years = client, tuple(sorted(years))

    def discover(self) -> tuple[Resource, ...]:
        resources = []
        for year in self.years:
            table, variable = ("4714", "93") if year == 2022 else ("6579", "9324")
            url = f"{SIDRA}/values/t/{table}/n6/{','.join(PILOT_CODES)}/v/{variable}/p/{year}"
            resources.append(Resource("ibge", f"population-{year}-pilot", url))
        for state in PILOT_STATES:
            resources.append(Resource("ibge", f"municipalities-uf-{state}",
                                      f"{LOCALIDADES}/api/v1/localidades/estados/{state}/municipios"))
        return tuple(resources)

    def fetch(self, resource: Resource) -> Download:
        if resource not in self.discover():
            raise ConnectorError("UNKNOWN_RESOURCE")
        result = self.client.get(resource)
        count = self.validate(result)
        return replace(result, record_count=count, data_status="present" if count else "empty")

    @staticmethod
    def validate(download: Download) -> int:
        """Contract checks on Bronze input, not external reconciliation."""
        try:
            rows = json.loads(download.body, object_pairs_hook=unique_object, parse_constant=invalid_constant)
        except (UnicodeDecodeError, json.JSONDecodeError):
            raise ConnectorError("INVALID_JSON") from None
        if not isinstance(rows, list) or not rows or any(not isinstance(r, dict) for r in rows):
            raise ConnectorError("INVALID_SCHEMA")
        partition = download.resource.partition
        if partition.startswith("population-"):
            year = int(partition.split("-")[1])
            variable = "93" if year == 2022 else "9324"
            expected_header = {"NC", "MN", "V", "D1C", "D2C", "D3C"}
            if not expected_header <= rows[0].keys() or rows[0]["V"] != "Valor":
                raise ConnectorError("INVALID_SIDRA_HEADER")
            seen = set()
            for row in rows[1:]:
                if (not expected_header <= row.keys() or row["NC"] != "6"
                        or row["MN"] != "Pessoas" or row["D2C"] != variable
                        or row["D3C"] != str(year) or row["D1C"] not in PILOT_CODES):
                    raise ConnectorError("UNEXPECTED_POPULATION_ROW")
                code = row["D1C"]
                if code in seen:
                    raise ConnectorError("DUPLICATE_POPULATION")
                seen.add(code)
                value = row["V"]
                if not isinstance(value, str) or not re.fullmatch(r"[0-9]{1,12}", value) or int(value) <= 0:
                    raise ConnectorError("INVALID_POPULATION")
            # Known 2023 lacuna: preserve an explicit header-only response.
            if seen != set(PILOT_CODES) and not (year == 2023 and not seen):
                raise ConnectorError("INCOMPLETE_POPULATION_PARTITION")
            return len(seen)
        elif partition.startswith("municipalities-uf-"):
            state = partition.rsplit("-", 1)[-1]
            seen = set()
            prefixes = set()
            for row in rows:
                code = row.get("id")
                name = row.get("nome")
                if (type(code) is not int or not re.fullmatch(r"[0-9]{7}", str(code))
                        or not str(code).startswith(state) or not isinstance(name, str) or not name.strip()):
                    raise ConnectorError("INVALID_MUNICIPALITY")
                if code in seen or str(code)[:6] in prefixes:
                    raise ConnectorError("AMBIGUOUS_MUNICIPALITY")
                seen.add(code)
                prefixes.add(str(code)[:6])
            if not {int(c) for c in PILOT_CODES if c.startswith(state)} <= seen:
                raise ConnectorError("PILOT_MUNICIPALITY_MISSING")
            return len(seen)
        else:
            raise ConnectorError("UNKNOWN_RESOURCE")
