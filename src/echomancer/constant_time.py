"""Constant-time string comparison that accepts any characters.

``hmac.compare_digest`` (and ``secrets.compare_digest``) raise ``TypeError``
for a ``str`` holding non-ASCII characters. Bearer tokens, ``tenant_id``,
dry-run tokens and idempotency fingerprints all come from the caller and may
hold them, so every such comparison goes through this helper and a mismatch
is a rejection, never an unhandled error.
"""

from hmac import compare_digest


def constant_time_equal(candidate: str, expected: str) -> bool:
    """Compare two strings by their UTF-8 bytes, in constant time."""
    return compare_digest(
        candidate.encode("utf-8", "surrogatepass"),
        expected.encode("utf-8", "surrogatepass"),
    )
