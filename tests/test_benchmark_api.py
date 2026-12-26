import unittest

from scripts.benchmark_api import percentile


class PercentileTests(unittest.TestCase):
    def test_nearest_rank_small_samples(self):
        values = [20, 10]
        self.assertEqual(percentile(values, 0.50), 10)
        self.assertEqual(percentile(values, 0.95), 20)

    def test_nearest_rank_with_one_hundred_values(self):
        values = list(range(1, 101))
        self.assertEqual(percentile(values, 0.50), 50)
        self.assertEqual(percentile(values, 0.95), 95)
        self.assertEqual(percentile(values, 0.99), 99)

    def test_empty_and_boundary_inputs(self):
        self.assertEqual(percentile([], 0.95), 0.0)
        self.assertEqual(percentile([7, 3], 0), 3)
        self.assertEqual(percentile([7, 3], 1), 7)
        with self.assertRaises(ValueError):
            percentile([1], 1.01)


if __name__ == "__main__":
    unittest.main()
