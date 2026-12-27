import unittest

from scripts.benchmark_m24_api import measure, response_matches


class BenchmarkM24ContractTests(unittest.TestCase):
    def test_expected_map_problem_code_is_required(self):
        self.assertTrue(response_matches(409, None, "GEOMETRY_UNAVAILABLE", 409,
                                         "GEOMETRY_UNAVAILABLE"))
        self.assertFalse(response_matches(409, None, "INCOMPATIBLE_SCOPE", 409,
                                          "GEOMETRY_UNAVAILABLE"))
        self.assertFalse(response_matches(409, None, None, 409, "GEOMETRY_UNAVAILABLE"))
        self.assertFalse(response_matches(200, None, None, 409, "GEOMETRY_UNAVAILABLE"))
        self.assertFalse(response_matches(None, "TimeoutError", None, 409,
                                          "GEOMETRY_UNAVAILABLE"))

    def test_measure_reports_wrong_problem_code_and_warmup_failure(self):
        responses = iter([
            (1.0, 409, None, "INCOMPATIBLE_SCOPE"),  # warmup must also honor the contract
            (1.0, 409, None, "GEOMETRY_UNAVAILABLE"),
            (1.0, 409, None, None),
            (1.0, None, "TimeoutError", None),
        ])

        def requester(_url, _timeout):
            return next(responses)

        result = measure("GET /v1/maps", "http://fixture.invalid/v1/maps", 409,
                         count=3, warmup=1, concurrency=1, timeout=1,
                         expected_problem_code="GEOMETRY_UNAVAILABLE", requester=requester)
        self.assertEqual(result["errors"], 2)
        self.assertEqual(result["error_rate"], 0.666667)
        self.assertEqual(result["warmup_errors"], 1)
        self.assertEqual(result["problem_codes"], {"GEOMETRY_UNAVAILABLE": 1})


if __name__ == "__main__":
    unittest.main()
