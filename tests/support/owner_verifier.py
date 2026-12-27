"""One Argon2 verifier per synthetic owner password for the whole process.

Hashing costs about 0.1 s, and the shared test doubles hashed the same
synthetic password for every application they built. A test of hashing itself
hashes its own password, never through this.
"""

from __future__ import annotations

from functools import cache

from argon2 import PasswordHasher


@cache
def owner_verifier(password: str) -> str:
    """Return an Argon2id verifier for `password`, hashed once per process."""
    return PasswordHasher().hash(password)
