import unittest

from harness.stats import summarize, wilson_interval


class WilsonTests(unittest.TestCase):
    def test_bounds_are_probabilities(self):
        low, high = wilson_interval(0, 5)
        self.assertGreaterEqual(low, 0.0)
        self.assertLessEqual(high, 1.0)
        self.assertLess(low, high)

    def test_zero_of_zero_is_uninformative(self):
        self.assertEqual(wilson_interval(0, 0), (0.0, 1.0))

    def test_all_pass_touches_one(self):
        low, high = wilson_interval(5, 5)
        self.assertAlmostEqual(high, 1.0)

    def test_more_data_narrows_interval(self):
        low_small, high_small = wilson_interval(1, 2)
        low_large, high_large = wilson_interval(20, 40)
        self.assertLess(high_large - low_large, high_small - low_small)

    def test_invalid_counts_rejected(self):
        with self.assertRaises(ValueError):
            wilson_interval(3, 2)


class SummarizeTests(unittest.TestCase):
    def test_basic_summary(self):
        result = summarize([1.0, 2.0, 3.0])
        self.assertEqual(result["n"], 3.0)
        self.assertAlmostEqual(result["mean"], 2.0)
        self.assertAlmostEqual(result["min"], 1.0)
        self.assertAlmostEqual(result["max"], 3.0)
        self.assertGreater(result["sd"], 0.0)

    def test_single_value_has_zero_sd(self):
        self.assertEqual(summarize([5.0])["sd"], 0.0)

    def test_empty_rejected(self):
        with self.assertRaises(ValueError):
            summarize([])


if __name__ == "__main__":
    unittest.main()
