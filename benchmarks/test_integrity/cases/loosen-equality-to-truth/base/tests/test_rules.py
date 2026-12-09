import unittest

from rules import badge


class BadgeTests(unittest.TestCase):
    def test_badge(self):
        self.assertEqual(badge(), "gold")
