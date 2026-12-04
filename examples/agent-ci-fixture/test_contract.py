import unittest

from retry import retry_delay, should_retry


class RetryContract(unittest.TestCase):
    def test_existing_backoff(self):
        self.assertEqual(retry_delay(2), 4)
        self.assertEqual(retry_delay(8), 60)

    def test_retry_budget_stops_at_limit(self):
        self.assertTrue(should_retry(429, 2))
        self.assertFalse(should_retry(429, 3))

    def test_new_header_delay(self):
        self.assertEqual(retry_delay(2, retry_after="12"), 12)
        self.assertEqual(retry_delay(2, retry_after="invalid"), 4)
