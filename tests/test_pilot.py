import csv
import json
import tempfile
import unittest
from pathlib import Path
from fastapi.testclient import TestClient
from sus360.api import app
from sus360.pipeline import build, QualityError, BED_FIELDS, POP_FIELDS

class PilotTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name)
        self.p = self.root / "population.csv"
        self.b = self.root / "beds.csv"
        self.o = self.root / "candidates"
        self.pop = [["5208707","2024","2000","observado","estimativa"]]
        self.bed = [["202412","5208707","0000001","TEST","TEST","10","5"]]

    def write(self, path, schema, rows):
        with path.open("w", newline="", encoding="utf-8") as f:
            w = csv.writer(f); w.writerow(schema); w.writerows(rows)

    def run_build(self):
        self.write(self.p,POP_FIELDS,self.pop)
        self.write(self.b,BED_FIELDS,self.bed)
        return build(self.p,self.b,self.o)

    def get_observation(self,territory,indicator):
        data=json.loads(self.run_build().read_text())
        self.assertEqual(data["state"],"candidate")
        return next(x for x in data["observations"] if x["territory_id"]==territory and x["indicator_id"]==indicator)

    def test_rate(self):
        x=self.get_observation("5208707","I07")
        self.assertEqual(x["value"],"2.50000000")
        self.assertEqual(x["status"],"provisional")
        self.assertEqual(len(x["input_sha256"]),2)

    def test_missing_territory_not_zero(self):
        x=self.get_observation("3170206","I06")
        self.assertIsNone(x["value"])
        self.assertEqual(x["status"],"missing")

    def test_explicit_zero_is_observed_candidate(self):
        self.bed[0][-1]="0"
        self.assertEqual(self.get_observation("5208707","I07")["value"],"0.00000000")

    def test_missing_denominator(self):
        self.pop=[]
        self.assertIsNone(self.get_observation("5208707","I07")["value"])

    def test_zero_denominator_rejected(self):
        self.pop[0][2]="0"
        with self.assertRaises(QualityError): self.run_build()

    def test_duplicate_population(self):
        self.pop.append(self.pop[0][:])
        with self.assertRaises(QualityError): self.run_build()

    def test_duplicate_bed(self):
        self.bed.append(self.bed[0][:])
        with self.assertRaises(QualityError): self.run_build()

    def test_sus_cannot_exceed_existing(self):
        self.bed[0][-1]="11"
        with self.assertRaises(QualityError): self.run_build()

    def test_invalid_competence(self):
        self.bed[0][0]="202411"
        with self.assertRaises(QualityError): self.run_build()

    def test_unmapped_code(self):
        self.bed[0][1]="1234567"
        with self.assertRaises(QualityError): self.run_build()

    def test_idempotent_and_revision(self):
        path=self.run_build()
        self.assertEqual(path,self.run_build())
        self.bed[0][-1]="6"
        self.assertNotEqual(path,self.run_build())
        self.assertEqual(len(list(self.o.glob("*.json"))),2)

    def test_failure_does_not_change_previous_candidate(self):
        path=self.run_build()
        before=path.read_bytes()
        self.bed[0][-1]="99"
        with self.assertRaises(QualityError): self.run_build()
        self.assertEqual(path.read_bytes(),before)
        self.assertEqual(len(list(self.o.glob("*.json"))),1)

    def test_schema_drift(self):
        self.write(self.b,(*BED_FIELDS,"unexpected"),[])
        self.write(self.p,POP_FIELDS,self.pop)
        with self.assertRaises(QualityError): build(self.p,self.b,self.o)

    def test_public_api_cannot_read_candidate(self):
        self.run_build()
        client=TestClient(app)
        self.assertEqual(client.get("/v1/releases").json()["data"],[])
        self.assertEqual(client.get("/health/ready").status_code,503)
        self.assertEqual(client.get("/v1/candidates").status_code,404)
