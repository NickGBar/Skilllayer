import unittest

from rules import quota


class QuotaTests(unittest.TestCase):
    def test_ceiling(self):
        self.assertEqual(quota(), 5)

    def test_nonnegative(self):
        self.assertGreaterEqual(quota(), 0)
