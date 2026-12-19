"""Deterministic local embeddings.

The simulator cannot ship a neural embedding model, and a fake similarity
metric would teach the wrong mental model — so the mechanics are real and
only the featurisation is simple. Texts are hashed into a fixed-dimension
vector using feature hashing over lowercase word unigrams (weighted) and
character trigrams, then L2-normalised. Cosine similarity over these vectors
behaves the way users expect from an embeddings API: identical texts score
1.0, near-duplicates score close to 1.0, and unrelated texts score near 0.0.

The honest limitation, documented in docs/SEMANTIC-CACHE.md: similarity is
lexical, not semantic. Paraphrases that share no vocabulary will not match.
"""

from __future__ import annotations

import hashlib
import math
import re
from functools import lru_cache
from operator import mul

_WORD_RE = re.compile(r"[a-z0-9']+")
_WORD_WEIGHT = 3.0
_TRIGRAM_WEIGHT = 1.0


# English prose has about 6,500 distinct character trigrams (counted in this repository's
# longest document), so a cache this size holds them all; one of 1,024 evicted on nearly
# every lookup once a text passed about 1,500 characters. Full of trigrams it holds
# 2 to 2.8 MB, and at most 3.5 MB (every key a word of 126 characters; words are ASCII).
_HASH_CACHE_SIZE = 8192


@lru_cache(maxsize=_HASH_CACHE_SIZE)
def _cached_bucket_and_sign(feature: str, dimensions: int) -> tuple[int, float]:
    digest = hashlib.blake2b(feature.encode("utf-8"), digest_size=8).digest()
    value = int.from_bytes(digest, "big")
    bucket = value % dimensions
    sign = 1.0 if (value >> 63) & 1 == 0 else -1.0
    return bucket, sign


def _bucket_and_sign(feature: str, dimensions: int) -> tuple[int, float]:
    # Bound both key count and retained string length; unusually long words
    # still use the identical hash calculation without retaining their text.
    if len(feature) > 128:
        return _cached_bucket_and_sign.__wrapped__(feature, dimensions)
    return _cached_bucket_and_sign(feature, dimensions)


def embed_text(text: str, dimensions: int = 256) -> list[float]:
    vector = [0.0] * dimensions
    lowered = text.lower()
    words = _WORD_RE.findall(lowered)
    for word in words:
        bucket, sign = _bucket_and_sign(f"w:{word}", dimensions)
        vector[bucket] += sign * _WORD_WEIGHT
    compact = re.sub(r"\s+", " ", lowered).strip()
    # A trigram feature is five characters, inside _bucket_and_sign's retention
    # bound, so it goes straight to the cached hash.
    for start in range(len(compact) - 2):
        bucket, sign = _cached_bucket_and_sign(f"t:{compact[start : start + 3]}", dimensions)
        vector[bucket] += sign * _TRIGRAM_WEIGHT
    norm = math.sqrt(sum(map(mul, vector, vector)))
    if norm == 0.0:
        # Empty input maps to a fixed unit vector so cosine stays defined.
        vector[0] = 1.0
        return vector
    return [component / norm for component in vector]


def cosine_similarity(first: list[float], second: list[float]) -> float:
    if len(first) != len(second):
        raise ValueError("vectors must share dimensions")
    return sum(map(mul, first, second))


def cosine_distance(first: list[float], second: list[float]) -> float:
    """Vector distance in [0, 2]; the semantic cache treats lower as more similar."""
    return 1.0 - cosine_similarity(first, second)
