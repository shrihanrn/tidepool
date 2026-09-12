"""Hashing/normalization helpers for target identity. SPEC.md §4.1
requires `url_hash` and `file_path_hash` to be sha256 of the *normalized*
value, not the raw string, so the identity is stable but the raw
path/URL isn't sitting in the database at rest.

Port of the original Rust engine/src/hash.rs.
"""

from __future__ import annotations

import hashlib
from typing import Optional
from urllib.parse import urlparse


def sha256_hex(value: str) -> str:
    return hashlib.sha256(value.encode("utf-8")).hexdigest()


def normalize_url(raw: str) -> str:
    """Intentionally minimal for now (whitespace trim only). SPEC.md
    doesn't pin down real normalization rules (query param ordering,
    fragment stripping, trailing slashes) -- that's a real design
    decision that deserves its own pass once there's a concrete need,
    not something to guess at here. Unchanged from the Rust version.
    """
    return raw.strip()


def url_domain(raw: str) -> Optional[str]:
    try:
        host = urlparse(raw).hostname
    except ValueError:
        return None
    return host
