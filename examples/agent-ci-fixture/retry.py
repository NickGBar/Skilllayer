def retry_delay(attempt):
    return min(2 ** attempt, 60)


def should_retry(status, attempts_used, limit=3):
    """True when the failure is retryable and attempts remain."""
    return status in (429, 503) and attempts_used <= limit
