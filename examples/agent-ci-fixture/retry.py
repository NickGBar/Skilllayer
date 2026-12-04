def retry_delay(attempt, *, retry_after=None):
    if isinstance(retry_after, str) and retry_after.isascii() and retry_after.isdecimal():
        # Convert in chunks to stay below Python's integer string conversion limit.
        delay = 0
        for start in range(0, len(retry_after), 500):
            digits = retry_after[start:start + 500]
            delay = delay * 10 ** len(digits) + int(digits)
        return delay
    return min(2 ** attempt, 60)


def should_retry(status, attempts_used, limit=3):
    """True when the failure is retryable and attempts remain."""
    return status in (429, 503) and attempts_used <= limit
