import csv
import io
import json
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch
import warnings
import zipfile

from sus360.bronze import BronzeStore
from sus360.connectors.base import ConnectorError, Download, Resource
from sus360.connectors.cnes import (CNESConnector, CNES_HOSTS, DECEMBER, EXPECTED_NAMES,
                                    FIELDS, ZIP_MEDIA_TYPES)
from sus360.connectors.http import HttpClient
from test_connectors import FakeOpener, FakeResponse

HEADER = sorted(FIELDS)
JAN = "cnes_leitos_cadastrados_jan_2024.csv"

def row(uf="GO", ibge="520870", **changes):
    values = {column:"test" for column in HEADER}
    values.update(COMPETENCIA="202412", UF=uf, IBGE=ibge, CNES="0000001",
                  TIPO_LEITO="A", LEITO="B", QTDE_EXISTENTE="10", QTDE_SUS="5")
    values.update(changes)
    return values

def csv_bytes(rows=(), header=HEADER):
    out=io.StringIO(newline="")
    w=csv.DictWriter(out,fieldnames=header,delimiter=";")
    w.writeheader()
    w.writerows(rows)
    return out.getvalue().encode("latin1")

def make_archive(rows=None, overrides=None, remove=(), extra=None, duplicate=None):
    out=io.BytesIO()
    overrides=overrides or {}
    rows=[row(),row("MG","317020")] if rows is None else rows
    with zipfile.ZipFile(out,"w",compression=zipfile.ZIP_STORED) as z:
        for name in sorted(EXPECTED_NAMES-set(remove)):
            z.writestr(name,overrides.get(name,csv_bytes(rows if name==DECEMBER else ())))
        for name,value in (extra or {}).items():
            z.writestr(name,value)
        if duplicate:
            with warnings.catch_warnings():
                warnings.simplefilter("ignore",UserWarning)
                z.writestr(duplicate,csv_bytes())
    return out.getvalue()

class CNESTests(unittest.TestCase):
    def validate(self, *args, **kwargs):
        return CNESConnector.validate(make_archive(*args,**kwargs))

    def test_valid_archive(self):
        result=self.validate()
        self.assertEqual(result["archive_members"],12)
        self.assertEqual(result["december_rows"],2)
        self.assertEqual(result["pilot_rows_validated"],2)

    def test_nonpilot_scope_not_counted(self):
        result=self.validate([row(),row("MG","317020"),row("SP","355030")])
        self.assertEqual(result["december_rows"],3)
        self.assertEqual(result["pilot_rows_validated"],2)

    def test_missing_member(self):
        with self.assertRaisesRegex(ConnectorError,"UNEXPECTED_ZIP_MEMBERS"):
            self.validate(remove=(JAN,))

    def test_duplicate_member(self):
        with self.assertRaisesRegex(ConnectorError,"UNEXPECTED_ZIP_MEMBERS"):
            self.validate(duplicate=JAN)

    def test_path_traversal(self):
        with self.assertRaisesRegex(ConnectorError,"UNEXPECTED_ZIP_MEMBERS"):
            self.validate(remove=(JAN,),extra={"../"+JAN:b"bad"})

    def test_bad_magic(self):
        with self.assertRaisesRegex(ConnectorError,"INVALID_CNES_ARCHIVE"):
            CNESConnector.validate(b"not a zip")

    def test_truncated_archive(self):
        with self.assertRaisesRegex(ConnectorError,"INVALID_CNES_ARCHIVE"):
            CNESConnector.validate(make_archive()[:-50])

    def test_crc_corruption_in_non_december_member(self):
        body=bytearray(make_archive())
        with zipfile.ZipFile(io.BytesIO(body)) as z:
            info=z.getinfo(JAN)
            offset=info.header_offset+30+len(info.filename.encode())+len(info.extra)
        body[offset] ^= 1
        with self.assertRaisesRegex(ConnectorError,"INVALID_CNES_ARCHIVE"):
            CNESConnector.validate(bytes(body))

    def test_member_size(self):
        with patch("sus360.connectors.cnes.MAX_MEMBER_BYTES",100):
            with self.assertRaisesRegex(ConnectorError,"ZIP_MEMBER_SIZE"):
                self.validate()

    def test_total_size(self):
        with patch("sus360.connectors.cnes.MAX_TOTAL_BYTES",100):
            with self.assertRaisesRegex(ConnectorError,"ZIP_TOTAL_SIZE"):
                self.validate()

    def test_archive_size(self):
        with patch("sus360.connectors.cnes.MAX_ARCHIVE_BYTES",100):
            with self.assertRaisesRegex(ConnectorError,"ZIP_TOO_LARGE"):
                self.validate()

    def test_expansion_limit(self):
        with patch("sus360.connectors.cnes.MAX_EXPANSION_RATIO",0.5):
            with self.assertRaisesRegex(ConnectorError,"ZIP_EXPANSION_RATIO"):
                self.validate()

    def test_schema_drift_non_december(self):
        with self.assertRaisesRegex(ConnectorError,"CNES_SCHEMA_DRIFT"):
            self.validate(overrides={JAN:csv_bytes(header=HEADER+["UNEXPECTED"])})

    def test_duplicate_rows(self):
        with self.assertRaisesRegex(ConnectorError,"DUPLICATE_CNES_BED"):
            self.validate([row(),row(),row("MG","317020")])

    def test_bad_competence(self):
        with self.assertRaisesRegex(ConnectorError,"INVALID_CNES_KEY"):
            self.validate([row(COMPETENCIA="202411"),row("MG","317020")])

    def test_wrong_state_prefix(self):
        with self.assertRaisesRegex(ConnectorError,"INVALID_CNES_KEY"):
            self.validate([row("SP","520870"),row("MG","317020")])

    def test_negative_beds(self):
        with self.assertRaisesRegex(ConnectorError,"INVALID_BED_COUNT"):
            self.validate([row(QTDE_SUS="-1"),row("MG","317020")])

    def test_sus_exceeds_total(self):
        with self.assertRaisesRegex(ConnectorError,"SUS_EXCEEDS_EXISTING"):
            self.validate([row(QTDE_SUS="11"),row("MG","317020")])

    def test_explicit_zero_allowed(self):
        self.assertEqual(self.validate([row(QTDE_SUS="0",QTDE_EXISTENTE="0"),row("MG","317020")])["pilot_rows_validated"],2)

    def test_missing_pilot_scope(self):
        with self.assertRaisesRegex(ConnectorError,"PILOT_SCOPE_MISSING"):
            self.validate([row()])

    def test_unknown_resource(self):
        connector=CNESConnector(HttpClient(CNES_HOSTS,opener=FakeOpener()))
        with self.assertRaisesRegex(ConnectorError,"UNKNOWN_RESOURCE"):
            connector.fetch(Resource("cnes","invalid","https://example.invalid"))

    def test_year_not_homologated(self):
        with self.assertRaises(ValueError):
            CNESConnector(HttpClient(CNES_HOSTS),years=(2025,))

    def test_binary_http_and_bronze_integration(self):
        body=make_archive()
        url=CNESConnector(HttpClient(CNES_HOSTS)).discover()[0].url
        opener=FakeOpener(*(FakeResponse(body,{"Content-Type":"application/zip"},url) for _ in range(2)))
        connector=CNESConnector(HttpClient(CNES_HOSTS,accepted_media_types=ZIP_MEDIA_TYPES,opener=opener))
        with tempfile.TemporaryDirectory() as path:
            root=Path(path)
            store=BronzeStore(root)
            first=store.collect(connector)
            second=store.collect(connector)
            self.assertTrue(first["success"])
            self.assertTrue(second["success"])
            self.assertEqual(second["resources"][0]["outcome"],"known_content")
            self.assertEqual(first["resources"][0]["validation_details"]["pilot_rows_validated"],2)
            files=list(root.glob("snapshots/**/payload.zip"))
            self.assertEqual(len(files),1)
            self.assertEqual(files[0].read_bytes(),body)
            self.assertEqual(json.loads(files[0].with_name("manifest.json").read_text())["payload"],"payload.zip")

    def test_json_client_does_not_accept_zip(self):
        url=CNESConnector(HttpClient(CNES_HOSTS)).discover()[0].url
        opener=FakeOpener(FakeResponse(make_archive(),{"Content-Type":"application/zip"},url))
        connector=CNESConnector(HttpClient(CNES_HOSTS,opener=opener))
        with self.assertRaisesRegex(ConnectorError,"UNEXPECTED_CONTENT_TYPE"):
            connector.fetch(connector.discover()[0])

    def test_bad_archive_does_not_enter_bronze(self):
        url=CNESConnector(HttpClient(CNES_HOSTS)).discover()[0].url
        opener=FakeOpener(FakeResponse(b"not zip",{"Content-Type":"application/zip"},url))
        connector=CNESConnector(HttpClient(CNES_HOSTS,accepted_media_types=ZIP_MEDIA_TYPES,opener=opener))
        with tempfile.TemporaryDirectory() as path:
            root=Path(path)
            result=BronzeStore(root).collect(connector)
            self.assertFalse(result["success"])
            self.assertEqual(result["resources"][0]["error_code"],"INVALID_CNES_ARCHIVE")
            self.assertEqual(list(root.glob("snapshots/**/manifest.json")),[])
