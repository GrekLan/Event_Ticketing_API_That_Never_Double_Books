"""Canonical request hashing for idempotency checks."""

import hashlib
import json
from typing import Any


def hash_request_body(body: dict[str, Any] | list[Any] | None) -> str:
    """Return a deterministic SHA-256 hex digest for a JSON request body.

    Keys are sorted and whitespace stripped so semantically identical payloads
    like ``{"a": 1, "b": 2}`` and ``{"b":2,"a":1}`` produce the same hash.
    """
    normalized = {} if body is None else body
    canonical = json.dumps(normalized, sort_keys=True, separators=(",", ":"), ensure_ascii=True)
    return hashlib.sha256(canonical.encode("utf-8")).hexdigest()
