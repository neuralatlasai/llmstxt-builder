"""Deterministic hashing, fingerprinting and near-duplicate indexing.

Module role
-----------
Implements plan sections 14 (duplicate detection), 19 (incremental identity) and
part of 13 (template-token normalisation).

Algorithm selection
-------------------
* **Exact duplicates** — BLAKE2b over canonical content bytes: ``O(L)`` per page,
  no pairwise comparison.
* **Structural identity** — BLAKE2b over a normalised ``(kind, tag, role, depth)``
  token stream; detects "same skeleton, different prose".
* **Near duplicates** — 64-bit SimHash plus banded LSH.  All-pairs comparison is
  rejected outright: at ``P = 90_000`` pages it costs ``P(P-1)/2 ≈ 4.05e9``
  comparisons (plan section 14.3).  Banding yields expected ``O(P)`` candidate
  generation with a small constant.

Determinism
-----------
Every function here is a pure function of its inputs.  No salts, no clocks, no
iteration-order dependence: mappings are canonicalised before hashing so that
invariant INV-11 holds across processes and platforms.
"""

from __future__ import annotations

import hashlib
import json
import unicodedata
from collections.abc import Iterable, Iterator, Mapping, Sequence
from dataclasses import dataclass, field
from typing import Any

__all__ = [
    "DIGEST_LENGTH",
    "canonical_json",
    "stable_digest",
    "short_digest",
    "token_digest",
    "shingles",
    "simhash64",
    "hamming_distance",
    "LshIndex",
]

#: Hex characters retained from BLAKE2b digests.  128 bits is collision-safe for
#: the target regime (10^5 pages) while keeping paths and manifests readable.
DIGEST_LENGTH = 32

#: Number of LSH bands over a 64-bit SimHash.  ``bands * band_width == 64``.
_LSH_BANDS = 8
_LSH_BAND_WIDTH = 64 // _LSH_BANDS
_LSH_BAND_MASK = (1 << _LSH_BAND_WIDTH) - 1


def canonical_json(payload: Any) -> str:
    """Serialise ``payload`` to a canonical JSON string.

    Keys are sorted, separators are tight and non-ASCII characters are emitted
    literally, so the result is a stable byte image of the value.
    """
    return json.dumps(payload, sort_keys=True, ensure_ascii=False, separators=(",", ":"))


def stable_digest(data: str | bytes | Iterable[str], *, length: int = DIGEST_LENGTH) -> str:
    """Return a BLAKE2b hex digest truncated to ``length`` characters.

    ``data`` may be bytes, a string, or an iterable of strings which is hashed
    incrementally with an unambiguous ``\\x1f`` separator so that
    ``["ab", "c"]`` and ``["a", "bc"]`` cannot collide.
    """
    digest = hashlib.blake2b(digest_size=max(1, length // 2))
    if isinstance(data, bytes):
        digest.update(data)
    elif isinstance(data, str):
        digest.update(data.encode("utf-8"))
    else:
        for chunk in data:
            digest.update(chunk.encode("utf-8"))
            digest.update(b"\x1f")
    return digest.hexdigest()[:length]


def short_digest(data: str | bytes | Iterable[str], *, length: int = 8) -> str:
    """Return a short digest suitable for filename disambiguation."""
    return stable_digest(data, length=length)


def token_digest(tokens: Iterable[str], *, length: int = DIGEST_LENGTH) -> str:
    """Return a digest over a token stream (structure and template hashing)."""
    return stable_digest(tokens, length=length)


def normalize_text_for_hashing(text: str) -> str:
    """Return NFC-normalised, whitespace-collapsed, case-folded text.

    Applied before shingling so that trivial formatting differences do not
    change a near-duplicate signature.
    """
    folded = unicodedata.normalize("NFC", text).casefold()
    return " ".join(folded.split())


def shingles(text: str, *, width: int = 5) -> Iterator[str]:
    """Yield overlapping word shingles of ``width`` words.

    Shingling (rather than bag-of-words) preserves local word order, which is
    what distinguishes a reordered page from a genuinely duplicated one.
    """
    words = normalize_text_for_hashing(text).split()
    if not words:
        return
    if len(words) <= width:
        yield " ".join(words)
        return
    for index in range(len(words) - width + 1):
        yield " ".join(words[index : index + width])


def simhash64(features: Iterable[str]) -> int:
    """Return the 64-bit SimHash of a feature stream.

    Each feature contributes ``+1``/``-1`` to 64 accumulators according to the
    bits of its BLAKE2b digest; the sign vector becomes the signature.  Cost is
    ``O(F)`` for ``F`` features with a 64-wide constant.
    """
    accumulator = [0] * 64
    empty = True
    for feature in features:
        empty = False
        value = int.from_bytes(
            hashlib.blake2b(feature.encode("utf-8"), digest_size=8).digest(), "big"
        )
        for bit in range(64):
            accumulator[bit] += 1 if (value >> bit) & 1 else -1
    if empty:
        return 0
    signature = 0
    for bit in range(64):
        if accumulator[bit] > 0:
            signature |= 1 << bit
    return signature


def hamming_distance(left: int, right: int) -> int:
    """Return the number of differing bits between two signatures."""
    return int(left ^ right).bit_count()


@dataclass(slots=True)
class LshIndex:
    """Banded locality-sensitive index over 64-bit SimHash signatures.

    A signature is split into :data:`_LSH_BANDS` bands; two documents become
    candidates when any band matches exactly.  This replaces the ``O(P^2)``
    all-pairs scan with expected ``O(P)`` insertion and candidate lookup.

    Parameters
    ----------
    max_distance:
        Hamming radius at which two pages are reported as near duplicates.
        Three bits over 64 is the conventional operating point for web text.
    """

    max_distance: int = 3
    _buckets: dict[tuple[int, int], list[str]] = field(default_factory=dict, repr=False)
    _signatures: dict[str, int] = field(default_factory=dict, repr=False)

    def add(self, key: str, signature: int) -> None:
        """Insert ``key`` under its band buckets."""
        self._signatures[key] = signature
        for band in range(_LSH_BANDS):
            bucket = (band, (signature >> (band * _LSH_BAND_WIDTH)) & _LSH_BAND_MASK)
            self._buckets.setdefault(bucket, []).append(key)

    def candidates(self, signature: int, *, exclude: str = "") -> list[str]:
        """Return keys whose signature is within :attr:`max_distance`.

        Only band-colliding keys are compared, so the returned list is short in
        practice.  Results are sorted for deterministic downstream reporting.
        """
        seen: set[str] = set()
        for band in range(_LSH_BANDS):
            bucket = (band, (signature >> (band * _LSH_BAND_WIDTH)) & _LSH_BAND_MASK)
            seen.update(self._buckets.get(bucket, ()))
        seen.discard(exclude)
        return sorted(
            key
            for key in seen
            if hamming_distance(self._signatures[key], signature) <= self.max_distance
        )

    def __len__(self) -> int:
        return len(self._signatures)


def fingerprint_mapping(mapping: Mapping[str, Any]) -> str:
    """Return a digest of an arbitrary configuration mapping."""
    return stable_digest(canonical_json(_jsonable(mapping)))


def _jsonable(value: Any) -> Any:
    """Coerce dataclasses, sets and tuples into JSON-representable values."""
    if isinstance(value, Mapping):
        return {str(key): _jsonable(item) for key, item in sorted(value.items())}
    if isinstance(value, set | frozenset):
        return sorted(str(item) for item in value)
    if isinstance(value, Sequence) and not isinstance(value, str | bytes):
        return [_jsonable(item) for item in value]
    if hasattr(value, "to_dict"):
        return _jsonable(value.to_dict())
    if hasattr(value, "value") and hasattr(value, "name"):  # enum
        return value.value
    return value
