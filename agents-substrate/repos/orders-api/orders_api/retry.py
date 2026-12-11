"""T-001: Retry policy limits (baseline stub)."""


def compute_retry_delay_ms(
    attempt: int,
    max_attempts: int,
    base_delay_ms: int = 100,
    max_delay_ms: int = 5000,
) -> int | None:
    """Return backoff delay in ms for a 1-based retry attempt, or None when exhausted."""
    raise NotImplementedError("T-001 not yet implemented")
