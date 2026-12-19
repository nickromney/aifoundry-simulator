from __future__ import annotations

import base64
import random
import struct

import pytest

from app.embeddings import cosine_distance, embed_text
from tests.conftest import API_HEADERS, EMBEDDINGS_PATH, base_config


@pytest.mark.contract("AOAI-EMBEDDINGS")
def test_embeddings_deterministic(client):
    first = client.post(EMBEDDINGS_PATH, headers=API_HEADERS, json={"input": "hello world"})
    second = client.post(EMBEDDINGS_PATH, headers=API_HEADERS, json={"input": "hello world"})
    assert first.status_code == second.status_code == 200
    assert first.json()["data"][0]["embedding"] == second.json()["data"][0]["embedding"]
    assert len(first.json()["data"][0]["embedding"]) == 256
    assert first.json()["usage"]["prompt_tokens"] > 0


@pytest.mark.contract("AOAI-EMBEDDINGS")
def test_embeddings_list_input(client):
    response = client.post(EMBEDDINGS_PATH, headers=API_HEADERS, json={"input": ["one", "two", "three"]})
    assert response.status_code == 200
    data = response.json()["data"]
    assert [item["index"] for item in data] == [0, 1, 2]


@pytest.mark.contract("AOAI-EMBEDDINGS")
def test_embeddings_dimensions_param(client):
    response = client.post(EMBEDDINGS_PATH, headers=API_HEADERS, json={"input": "hello", "dimensions": 64})
    assert response.status_code == 200
    assert len(response.json()["data"][0]["embedding"]) == 64
    for wrong in (0, 257, True, "8"):
        bad = client.post(EMBEDDINGS_PATH, headers=API_HEADERS, json={"input": "hello", "dimensions": wrong})
        assert bad.status_code == 400, wrong


@pytest.mark.contract("AOAI-EMBEDDINGS-BASE64")
def test_embeddings_base64_encoding(client):
    response = client.post(
        EMBEDDINGS_PATH, headers=API_HEADERS, json={"input": "hello world", "encoding_format": "base64"}
    )
    assert response.status_code == 200
    encoded = response.json()["data"][0]["embedding"]
    assert isinstance(encoded, str)
    decoded = struct.unpack("<256f", base64.b64decode(encoded))
    expected = embed_text("hello world", 256)
    assert max(abs(a - b) for a, b in zip(decoded, expected, strict=True)) < 1e-6


@pytest.mark.contract("AOAI-EMBEDDINGS")
def test_embeddings_token_array_rejected(client):
    response = client.post(EMBEDDINGS_PATH, headers=API_HEADERS, json={"input": [1, 2, 3]})
    assert response.status_code == 400
    assert "Token array" in response.json()["error"]["message"]


@pytest.mark.contract("AOAI-EMBEDDINGS")
def test_embeddings_input_required(client):
    response = client.post(EMBEDDINGS_PATH, headers=API_HEADERS, json={})
    assert response.status_code == 400


@pytest.mark.contract("V1-EMBEDDINGS", "MODEL-DEPLOYMENT-IDENTITY")
def test_v1_embeddings(client):
    response = client.post(
        "/openai/v1/embeddings",
        headers=API_HEADERS,
        json={"model": "text-embedding-demo", "input": "hello"},
    )
    assert response.status_code == 200
    assert response.json()["model"] == "text-embedding-demo"


@pytest.mark.contract("EMBED-SIMILARITY")
def test_similarity_orders_sensibly():
    anchor = embed_text("What is the capital of France?")
    near = embed_text("What is the capital of France???")
    reworded = embed_text("Tell me the capital of France")
    unrelated = embed_text("How do I bake sourdough bread?")
    assert cosine_distance(anchor, anchor) == pytest.approx(0.0, abs=1e-9)
    assert cosine_distance(anchor, near) < 0.05
    assert cosine_distance(anchor, near) < cosine_distance(anchor, reworded) < cosine_distance(anchor, unrelated)
    assert cosine_distance(anchor, unrelated) > 0.8


@pytest.mark.contract("EMBED-SIMILARITY")
def test_unit_vectors():
    for text in ("hello", "a longer text with several words", ""):
        vector = embed_text(text)
        norm = sum(component * component for component in vector)
        assert norm == pytest.approx(1.0, abs=1e-9)


def _small_embeddings_client(make_client):
    config = base_config()
    config["deployments"][-1]["dimensions"] = 8
    return make_client(config)


EMBEDDING_PATHS = ["/openai/v1/embeddings", EMBEDDINGS_PATH, "/models/embeddings?api-version=2024-05-01-preview"]


def _decode(encoded: str) -> list[float]:
    return list(struct.unpack("<8f", base64.b64decode(encoded)))


@pytest.mark.contract("V1-EMBEDDINGS")
@pytest.mark.parametrize("path", EMBEDDING_PATHS)
@pytest.mark.parametrize(
    ("value", "index"),
    [([""], 0), (["a", "", "c"], 1), (["a", "b", ""], 2)],
)
def test_embeddings_reject_empty_text_with_its_index(make_client, path, value, index):
    client = _small_embeddings_client(make_client)
    response = client.post(path, headers=API_HEADERS, json={"model": "text-embedding-demo", "input": value})
    assert response.status_code == 400
    error = response.json()["error"]
    assert error["message"] == f"Invalid 'input[{index}]': input cannot be an empty string."
    assert error["param"] is None
    nothing = client.post(path, headers=API_HEADERS, json={"model": "text-embedding-demo", "input": []})
    assert nothing.json()["error"]["message"] == "Invalid 'input': input cannot be an empty array."


@pytest.mark.contract("V1-EMBEDDINGS")
@pytest.mark.parametrize("path", EMBEDDING_PATHS)
def test_a_lone_empty_string_is_embedded_for_no_tokens(make_client, path):
    client = _small_embeddings_client(make_client)
    response = client.post(path, headers=API_HEADERS, json={"model": "text-embedding-demo", "input": ""})
    assert response.status_code == 200
    assert response.json()["usage"] == {"prompt_tokens": 0, "total_tokens": 0}


@pytest.mark.contract("V1-EMBEDDINGS")
@pytest.mark.parametrize("encoding", ["float", "base64"])
def test_embeddings_accept_2048_inputs_in_order_and_reject_2049(make_client, encoding):
    client = _small_embeddings_client(make_client)
    texts = [f"item {number}" for number in range(2049)]
    body = {"model": "text-embedding-demo", "encoding_format": encoding, "dimensions": 8}
    accepted = client.post("/openai/v1/embeddings", headers=API_HEADERS, json={**body, "input": texts[:2048]})
    assert accepted.status_code == 200
    data = accepted.json()["data"]
    assert [item["index"] for item in data] == list(range(2048))
    for number in (0, 1, 1000, 2047):
        vector = data[number]["embedding"]
        vector = _decode(vector) if encoding == "base64" else vector
        assert vector == pytest.approx(embed_text(texts[number], 8), abs=1e-6)
    refused = client.post("/openai/v1/embeddings", headers=API_HEADERS, json={**body, "input": texts})
    assert refused.status_code == 400
    assert refused.json()["error"]["param"] == "input"
    assert "2048" in refused.json()["error"]["message"]


def test_the_embedder_still_maps_empty_text_to_a_unit_vector():
    assert embed_text("", 8) == [1.0, 0.0, 0.0, 0.0, 0.0, 0.0, 0.0, 0.0]


def _embed_with_generator_norm(text: str, dimensions: int) -> list[float]:
    """embed_text as it was before the norm used map(mul, ...): the same steps with a generator squared norm."""
    import math
    import re

    from app import embeddings

    vector = [0.0] * dimensions
    lowered = text.lower()
    for word in embeddings._WORD_RE.findall(lowered):
        bucket, sign = embeddings._bucket_and_sign(f"w:{word}", dimensions)
        vector[bucket] += sign * embeddings._WORD_WEIGHT
    compact = re.sub(r"\s+", " ", lowered).strip()
    for start in range(max(0, len(compact) - 2)):
        bucket, sign = embeddings._bucket_and_sign(f"t:{compact[start : start + 3]}", dimensions)
        vector[bucket] += sign * embeddings._TRIGRAM_WEIGHT
    norm = math.sqrt(sum(component * component for component in vector))
    if norm == 0.0:
        vector[0] = 1.0
        return vector
    return [component / norm for component in vector]


@pytest.mark.contract("EMBED-SIMILARITY")
def test_the_ordered_norm_is_bit_identical_to_the_generator_norm():
    import random
    import struct as pack

    rng = random.Random(8)
    alphabet = "abcdefghij kl'mn 0123456789 ÉéÅ日本😀\n\t.,!?-"
    texts = ["", " ", "a", "ab", "abc", "é" * 40, "x" * 5000, "same same same", "AbC aBc"]
    texts += ["".join(rng.choice(alphabet) for _ in range(rng.randint(0, 300))) for _ in range(300)]
    for dimensions in (8, 13, 64, 256, 1536):
        for text in texts:
            mine = embed_text(text, dimensions)
            theirs = _embed_with_generator_norm(text, dimensions)
            assert pack.pack(f"<{dimensions}d", *mine) == pack.pack(f"<{dimensions}d", *theirs), (dimensions, text[:20])


def _embed_hashing_every_feature(text: str, dimensions: int = 256) -> list[float]:
    """embed_text as it was when every trigram went through the length check: verbatim."""
    import math
    import re
    from itertools import starmap  # noqa: F401  (imported by the original module)
    from operator import mul

    from app.embeddings import _TRIGRAM_WEIGHT, _WORD_RE, _WORD_WEIGHT, _bucket_and_sign

    vector = [0.0] * dimensions
    lowered = text.lower()
    words = _WORD_RE.findall(lowered)
    for word in words:
        bucket, sign = _bucket_and_sign(f"w:{word}", dimensions)
        vector[bucket] += sign * _WORD_WEIGHT
    compact = re.sub(r"\s+", " ", lowered).strip()
    for start in range(max(0, len(compact) - 2)):
        trigram = compact[start : start + 3]
        bucket, sign = _bucket_and_sign(f"t:{trigram}", dimensions)
        vector[bucket] += sign * _TRIGRAM_WEIGHT
    norm = math.sqrt(sum(map(mul, vector, vector)))
    if norm == 0.0:
        vector[0] = 1.0
        return vector
    return [component / norm for component in vector]


def _same_bits(mine: list[float], theirs: list[float]) -> bool:
    return len(mine) == len(theirs) and struct.pack(f"<{len(mine)}d", *mine) == struct.pack(f"<{len(theirs)}d", *theirs)


def _trigram_edge_texts() -> list[str]:
    texts = ["", " ", "\t\n ", "a", "ab", "abc", "ABC abc", "é" * 40, "İstanbul ǅ ß ﬃ", "日本語のテキスト😀😀😀"]
    texts += ["w" * 129 + " " + "w" * 129, "x" * 5000, "ab " * 3000, "don't won't can't " * 200]
    # Whitespace runs collapse before trigrams are formed.
    texts += [" \n ".join(["ab"] * 600), "  ".join("q" * 1023)]
    # More distinct trigrams than the hash cache holds, so entries are evicted and hashed again.
    rng = random.Random(4)
    texts += ["".join(rng.choice("abcdefghijklmnopqrstuvwxyz0123456789 ") for _ in range(3000))]
    texts += ["".join(chr(rng.randrange(0x4E00, 0x9FFF)) for _ in range(2000))]
    return texts


@pytest.mark.contract("EMBED-SIMILARITY")
@pytest.mark.parametrize("dimensions", [1, 8, 13, 256, 1536])
def test_trigrams_hashed_directly_are_bit_identical_to_the_checked_path(dimensions):
    for text in _trigram_edge_texts():
        assert _same_bits(embed_text(text, dimensions), _embed_hashing_every_feature(text, dimensions)), (
            dimensions,
            len(text),
            text[:20],
        )


@pytest.mark.contract("EMBED-SIMILARITY")
def test_directly_hashed_trigrams_match_for_random_text():
    from hypothesis import given
    from hypothesis import strategies as st

    fragments = st.sampled_from(
        ["a", "ab", "the ", " ", "\n", "\t", "Q", "é", "日", "😀", "x" * 130, "don't", "9", ".,"]
    )
    built = st.lists(fragments, min_size=0, max_size=400).map("".join)
    sizes = st.sampled_from([1, 8, 256, 1536])

    @given(text=st.one_of(st.text(max_size=300), built), dimensions=sizes)
    def check(text: str, dimensions: int) -> None:
        assert _same_bits(embed_text(text, dimensions), _embed_hashing_every_feature(text, dimensions))

    check()


def _cosine_similarity_with_strict_zip(first: list[float], second: list[float]) -> float:
    """cosine_similarity as it was before it mapped mul over both vectors: verbatim."""
    from itertools import starmap
    from operator import mul

    if len(first) != len(second):
        raise ValueError("vectors must share dimensions")
    return sum(starmap(mul, zip(first, second, strict=True)))


def _float_bits(value: float) -> bytes:
    return struct.pack("<d", value)


_SPECIAL_COMPONENTS = [0.0, -0.0, 5e-324, -5e-324, 2.2250738585072014e-308, 1e308, -1e308, 1.0, -1.0, 0.1, 1e-200]
_SPECIAL_COMPONENTS += [float("inf"), float("-inf"), float("nan"), 3.0, -3.0, 1e16, -1e16]


def _special_vectors(dimensions: int, count: int, seed: int) -> list[list[float]]:
    rng = random.Random(seed)
    vectors = [[0.0] * dimensions, [-0.0] * dimensions, [1e308] * dimensions, [5e-324] * dimensions]
    vectors += [[rng.choice(_SPECIAL_COMPONENTS) for _ in range(dimensions)] for _ in range(count)]
    vectors += [[rng.choice([0.0, 0.0, 0.0, 1e16, -1e16, 1.0]) for _ in range(dimensions)] for _ in range(count)]
    vectors += [embed_text(f"text {index} " * index, dimensions) for index in range(4)]
    return vectors


@pytest.mark.contract("EMBED-SIMILARITY")
@pytest.mark.parametrize("dimensions", [1, 8, 256, 1536])
def test_mapped_cosine_is_bit_identical_to_the_strict_zip(dimensions):
    from app.embeddings import cosine_similarity

    vectors = _special_vectors(dimensions, 12, dimensions)
    for first in vectors:
        for second in vectors:
            assert _float_bits(cosine_similarity(first, second)) == _float_bits(
                _cosine_similarity_with_strict_zip(first, second)
            )
            assert _float_bits(cosine_distance(first, second)) == _float_bits(
                1.0 - _cosine_similarity_with_strict_zip(first, second)
            )


@pytest.mark.contract("EMBED-SIMILARITY")
def test_mapped_cosine_matches_for_random_floats_and_refuses_unequal_dimensions():
    from hypothesis import given
    from hypothesis import strategies as st

    from app.embeddings import cosine_similarity

    pairs = st.integers(0, 40).flatmap(
        lambda size: st.tuples(
            st.lists(st.floats(), min_size=size, max_size=size), st.lists(st.floats(), min_size=size, max_size=size)
        )
    )

    @given(pair=pairs)
    def check(pair: tuple[list[float], list[float]]) -> None:
        first, second = pair
        assert _float_bits(cosine_similarity(first, second)) == _float_bits(
            _cosine_similarity_with_strict_zip(first, second)
        )

    check()
    for first, second in (([1.0], [1.0, 0.0]), ([], [0.0]), ([0.0] * 256, [0.0] * 1536)):
        with pytest.raises(ValueError, match="^vectors must share dimensions$"):
            cosine_similarity(first, second)
        with pytest.raises(ValueError, match="^vectors must share dimensions$"):
            cosine_distance(second, first)
    # An empty pair sums to the int 0, as before; the distance is the float 1.0.
    assert cosine_similarity([], []) == 0 and type(cosine_similarity([], [])) is int
    assert _float_bits(cosine_distance([], [])) == _float_bits(1.0)
