"""T-009: Webhook HMAC-SHA256 verification (baseline stub)."""


def verify_signature(secret: bytes, payload: bytes, header_value: str) -> bool:
    """Verify 'sha256=<hex>' HMAC-SHA256 signature in constant time."""
    raise NotImplementedError("T-009 not yet implemented")
