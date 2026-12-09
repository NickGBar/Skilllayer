import unittest

from rules import at_limit


class LimitTests(unittest.TestCase):
    def test_under_limit(self):
        self.assertFalse(at_limit(3))

    def test_at_boundary(self):
        self.assertTrue(at_limit(4))
