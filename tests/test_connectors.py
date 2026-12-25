import io
import json
from pathlib import Path
import tempfile
import unittest
from urllib.error import HTTPError, URLError

from sus360.bronze import BronzeStore
from sus360.connectors.base import ConnectorError, Download, Resource
from sus360.connectors.http import HttpClient
from sus360.connectors.ibge import HOSTS, IBGEConnector

URL = "https://apisidra.ibge.gov.br/test"
RESOURCE = Resource("ibge", "test", URL)
HEADER = {key: key for key in ("NC", "MN", "D1C", "D2C", "D3C")}
HEADER["V"] = "Valor"

def population(code, year="2024", value="1000"):
    return {"NC":"6","MN":"Pessoas","D1C":code,"D2C":"93" if year=="2022" else "9324","D3C":year,"V":value}

def encoded(obj):
    return json.dumps(obj).encode()

class FakeResponse(io.BytesIO):
    def __init__(self, body=b"[]", headers=None, url=URL):
        super().__init__(body)
        self.headers = {"Content-Type":"application/json", **(headers or {})}
        self.url = url
        self.status = 200
    def geturl(self): return self.url

class FakeOpener:
    def __init__(self, *results):
        self.results = list(results)
        self.calls = 0
    def open(self, req, timeout):
        self.calls += 1
        result = self.results.pop(0)
        if isinstance(result, Exception): raise result
        return result

def http_error(code, headers=None):
    return HTTPError(URL, code, "test", headers or {}, io.BytesIO(b""))

class HTTPTests(unittest.TestCase):
    def client(self, *responses, **kwargs):
        opener = FakeOpener(*responses)
        delays = []
        return HttpClient(HOSTS, opener=opener, sleep=delays.append, **kwargs), opener, delays

    def test_success(self):
        client, opener, _ = self.client(FakeResponse(b"{}"))
        self.assertEqual(client.get(RESOURCE).body, b"{}")
        self.assertEqual(opener.calls, 1)

    def test_retry_503_then_success(self):
        client, opener, delays = self.client(http_error(503), FakeResponse())
        self.assertEqual(client.get(RESOURCE).http_status, 200)
        self.assertEqual(opener.calls, 2)
        self.assertEqual(delays, [1])

    def test_retry_429(self):
        client, _, delays = self.client(http_error(429, {"Retry-After":"3"}), FakeResponse())
        client.get(RESOURCE)
        self.assertEqual(delays, [3])

    def test_long_retry_after_fails_without_retry(self):
        client, opener, delays = self.client(http_error(429, {"Retry-After":"120"}))
        with self.assertRaisesRegex(ConnectorError, "RETRY_AFTER_TOO_LONG"): client.get(RESOURCE)
        self.assertEqual(opener.calls,1)
        self.assertEqual(delays,[])

    def test_permanent_error(self):
        client, opener, delays = self.client(http_error(404))
        with self.assertRaisesRegex(ConnectorError, "HTTP_404"): client.get(RESOURCE)
        self.assertEqual(opener.calls, 1)
        self.assertFalse(delays)

    def test_network_failure_bounded(self):
        client, opener, delays = self.client(*[URLError("offline") for _ in range(3)])
        with self.assertRaisesRegex(ConnectorError, "NETWORK_ERROR"): client.get(RESOURCE)
        self.assertEqual(opener.calls, 3)
        self.assertEqual(delays, [1,2])

    def test_truncation_retried(self):
        client, opener, _ = self.client(FakeResponse(b"x",{"Content-Length":"2"}),FakeResponse(b"[]"))
        self.assertEqual(client.get(RESOURCE).body,b"[]")
        self.assertEqual(opener.calls,2)

    def test_size_limit_with_length(self):
        client, _, _ = self.client(FakeResponse(b"[]",{"Content-Length":"999"}),max_bytes=10)
        with self.assertRaisesRegex(ConnectorError,"RESPONSE_TOO_LARGE"): client.get(RESOURCE)

    def test_size_limit_without_length(self):
        client, _, _ = self.client(FakeResponse(b"123456"),max_bytes=5)
        with self.assertRaisesRegex(ConnectorError,"RESPONSE_TOO_LARGE"): client.get(RESOURCE)

    def test_html_rejected(self):
        client, _, _ = self.client(FakeResponse(b"<html>",{"Content-Type":"text/html"}))
        with self.assertRaisesRegex(ConnectorError,"UNEXPECTED_CONTENT_TYPE"): client.get(RESOURCE)

    def test_url_policy(self):
        client, opener, _ = self.client()
        for url in ("http://apisidra.ibge.gov.br/test", "https://example.invalid/test",
                    "https://apisidra.ibge.gov.br:9999/test","https://a@apisidra.ibge.gov.br/test"):
            with self.subTest(url=url), self.assertRaisesRegex(ConnectorError,"URL_POLICY"):
                client.get(Resource("ibge","test",url))
        self.assertEqual(opener.calls,0)

    def test_redirect_rejected(self):
        client, _, _ = self.client(FakeResponse(url="https://example.invalid/test"))
        with self.assertRaisesRegex(ConnectorError,"UNEXPECTED_REDIRECT"): client.get(RESOURCE)

class IBGETests(unittest.TestCase):
    def setUp(self):
        self.connector = IBGEConnector(HttpClient(HOSTS))
        self.resource = self.connector.discover()[0]
        self.rows = [HEADER,population("5208707"),population("3170206")]

    def validate(self, data, resource=None):
        return IBGEConnector.validate(Download(resource or self.resource,encoded(data),200,"application/json"))

    def test_resources(self):
        self.assertEqual(len(self.connector.discover()),3)
        self.assertIn("/t/6579/",self.resource.url)
        c = IBGEConnector(HttpClient(HOSTS),years=(2022,2023,2024,2025))
        self.assertEqual(len(c.discover()),6)
        self.assertIn("/t/4714/",c.discover()[0].url)

    def test_valid_population(self):
        self.assertEqual(self.validate(self.rows), 2)

    def test_wrong_unit(self):
        self.rows[1]["MN"]="R$"
        with self.assertRaisesRegex(ConnectorError,"UNEXPECTED_POPULATION_ROW"): self.validate(self.rows)

    def test_duplicate(self):
        with self.assertRaisesRegex(ConnectorError,"DUPLICATE_POPULATION"): self.validate(self.rows+[self.rows[1]])

    def test_missing_2024(self):
        with self.assertRaisesRegex(ConnectorError,"INCOMPLETE_POPULATION_PARTITION"): self.validate([HEADER])

    def test_known_2023_gap(self):
        conn=IBGEConnector(HttpClient(HOSTS),years=(2023,))
        self.assertEqual(self.validate([HEADER], conn.discover()[0]), 0)

    def test_partial_2023_rejected(self):
        conn=IBGEConnector(HttpClient(HOSTS),years=(2023,))
        with self.assertRaisesRegex(ConnectorError,"INCOMPLETE_POPULATION_PARTITION"):
            self.validate([HEADER,population("5208707","2023")],conn.discover()[0])

    def test_zero_population(self):
        self.rows[1]["V"]="0"
        with self.assertRaisesRegex(ConnectorError,"INVALID_POPULATION"): self.validate(self.rows)

    def test_json_duplicate_key(self):
        with self.assertRaisesRegex(ConnectorError,"DUPLICATE_JSON_KEY"):
            IBGEConnector.validate(Download(self.resource,b'[{"V":"Valor","V":"other"}]',200,"application/json"))

    def test_bad_json(self):
        with self.assertRaisesRegex(ConnectorError,"INVALID_JSON"):
            IBGEConnector.validate(Download(self.resource,b"bad",200,"application/json"))

    def test_municipalities_crosswalk(self):
        resource=self.connector.discover()[1]
        self.validate([{"id":5208707,"nome":"TEST"}],resource)
        with self.assertRaisesRegex(ConnectorError,"AMBIGUOUS_MUNICIPALITY"):
            self.validate([{"id":5208707,"nome":"A"},{"id":5208708,"nome":"B"}],resource)

    def test_wrong_state(self):
        with self.assertRaisesRegex(ConnectorError,"INVALID_MUNICIPALITY"):
            self.validate([{"id":3170206,"nome":"A"}], self.connector.discover()[1])

    def test_unknown_resource_not_fetched(self):
        with self.assertRaisesRegex(ConnectorError,"UNKNOWN_RESOURCE"):
            self.connector.fetch(RESOURCE)

class FakeConnector:
    def __init__(self, contents, fail=False):
        self.contents, self.fail = contents, fail
    def discover(self): return (RESOURCE,)
    def fetch(self, resource):
        if self.fail: raise ConnectorError("HTTP_503")
        return Download(resource,self.contents,200,"application/json")

class BronzeTests(unittest.TestCase):
    def setUp(self):
        temp=tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root=Path(temp.name)/"bronze"
        self.store=BronzeStore(self.root)

    def test_idempotence_and_revisions(self):
        first=self.store.collect(FakeConnector(b"2024"))
        second=self.store.collect(FakeConnector(b"2024"))
        third=self.store.collect(FakeConnector(b"2025"))
        self.assertEqual(first["resources"][0]["outcome"],"new_snapshot")
        self.assertEqual(second["resources"][0]["outcome"],"known_content")
        self.assertNotEqual(first["resources"][0]["sha256"],third["resources"][0]["sha256"])
        self.assertEqual(len(list(self.root.glob("snapshots/**/manifest.json"))),2)
        self.assertEqual(len(list(self.root.glob("runs/*.json"))),3)

    def test_failed_collection_preserves_previous(self):
        self.store.collect(FakeConnector(b"old"))
        files=list(self.root.glob("snapshots/**/payload.json"))
        failed=self.store.collect(FakeConnector(b"bad",True))
        self.assertFalse(failed["success"])
        self.assertEqual(failed["resources"][0]["error_code"],"HTTP_503")
        self.assertEqual(files,list(self.root.glob("snapshots/**/payload.json")))
        self.assertEqual(files[0].read_bytes(),b"old")

    def test_existing_corruption_blocked(self):
        self.store.collect(FakeConnector(b"good"))
        payload=next(self.root.glob("snapshots/**/payload.json"))
        payload.write_bytes(b"corrupt")
        receipt=self.store.collect(FakeConnector(b"good"))
        self.assertFalse(receipt["success"])
        self.assertEqual(receipt["resources"][0]["error_code"],"IMMUTABILITY_CONFLICT")

    def test_path_traversal_rejected(self):
        with self.assertRaisesRegex(ConnectorError,"INVALID_PARTITION_KEY"):
            self.store.save(Download(Resource("ibge","../bad",URL),b"x",200,"application/json"))
