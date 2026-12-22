"""Deterministic CPU workloads; excludes HTTP, startup and simulated latency."""

from __future__ import annotations

import argparse
import cProfile
import hashlib
import json
import math
import resource
import sys
import time
from collections.abc import Callable
from pathlib import Path
from unittest.mock import patch

# Select source explicitly: editable installs can otherwise benchmark the wrong app.
parser = argparse.ArgumentParser(description=__doc__)
parser.add_argument("--app-root", type=Path, default=Path(__file__).resolve().parents[1])
parser.add_argument("--scenario", choices=["embeddings", "cache-hit", "cache-miss"], default="embeddings")
parser.add_argument("--requests", type=int, default=1000)
parser.add_argument("--entries", type=int, default=128)
parser.add_argument("--profile", type=Path)
parser.add_argument("--output", type=Path)
parser.add_argument("--golden", action="store_true", help="Print deterministic behavior oracle instead of timings")


def _select_source(root: Path) -> None:
    """Import ``app`` from ``root``; the functions below import from it only after this."""
    sys.path.insert(0, str(root))
    import app

    if Path(app.__file__).resolve().parent != root / "app":
        raise RuntimeError(f"Wrong source selected: {app.__file__}")


def _print_golden() -> None:
    from app.embeddings import cosine_distance, embed_text
    from app.semantic_cache import SemanticCache

    texts = ["", "hello", "HELLO", "capital of France?", "capital of France???", "España 日本", "a  b\na"]
    vectors = [embed_text(text, dim) for dim in (8, 256) for text in texts]
    cache = SemanticCache()
    with (
        patch("app.semantic_cache.time.time", return_value=1000),
        patch("app.semantic_cache.uuid.uuid4") as identifier,
    ):
        identifier.return_value.hex = "0" * 32
        for name in ("first", "tie", "last"):
            cache.store("p", vectors[0], name, {"text": name}, ttl_seconds=10, max_entries=2)
        hit = cache.lookup("p", vectors[0], score_threshold=0, ttl_seconds=10, prompt_text="query")
        assert hit is not None
        before = cache.snapshot()
        with patch("app.semantic_cache.time.time", return_value=1010):
            assert cache.lookup("p", vectors[0], score_threshold=0, ttl_seconds=10, prompt_text="expired") is None
        oracle = {
            "vectors": vectors,
            "distances": [cosine_distance(vector, vectors[0 if len(vector) == 8 else 7]) for vector in vectors],
            "winner": hit.entry.prompt_text,
            "before": before,
            "after": cache.snapshot(),
            "events": cache.events(),
            "flush": cache.flush(),
        }
    print(json.dumps(oracle, sort_keys=True, separators=(",", ":")))


def _operation(scenario: str, entries: int) -> Callable[[int], None]:
    """The work one request of ``scenario`` does, against a cache of ``entries``."""
    from app.embeddings import embed_text
    from app.semantic_cache import SemanticCache

    cache = SemanticCache()
    for index in range(entries):
        text = f"catalog item {index} details"
        cache.store("bench", embed_text(text), text, {"index": index}, ttl_seconds=86400, max_entries=entries)
    hit_vector = embed_text("catalog item 0 details")
    # The zero vector has distance exactly 1 from every stored vector: guaranteed miss.
    query = hit_vector if scenario == "cache-hit" else [0.0] * 256

    def operation(index: int) -> None:
        if scenario == "embeddings":
            vector = embed_text(f"catalog item {index} details with varying identifiers and punctuation!")
            assert len(vector) == 256
        else:
            result = cache.lookup("bench", query, score_threshold=0.1, ttl_seconds=86400, prompt_text="benchmark")
            assert (result is not None) == (scenario == "cache-hit")

    return operation


def _time(operation: Callable[[int], None], requests: int, profile: Path | None) -> tuple[float, list[float]]:
    """Warm up, then time each request: the elapsed seconds and the sorted samples."""
    for index in range(20):
        operation(index)
    profiler = cProfile.Profile() if profile else None
    if profiler:
        profiler.enable()
    samples = []
    started = time.perf_counter()
    for index in range(requests):
        start = time.perf_counter()
        operation(index + 20)
        samples.append(time.perf_counter() - start)
    elapsed = time.perf_counter() - started
    if profiler:
        profiler.disable()
        profiler.dump_stats(str(profile))
    return elapsed, sorted(samples)


def _report(args: argparse.Namespace, root: Path, elapsed: float, samples: list[float]) -> dict[str, object]:
    return {
        "scenario": args.scenario,
        "requests": args.requests,
        "entries": args.entries if args.scenario != "embeddings" else 0,
        "source_root": str(root),
        "source_sha256": hashlib.sha256(
            (root / "app/embeddings.py").read_bytes() + (root / "app/semantic_cache.py").read_bytes()
        ).hexdigest(),
        "elapsed_seconds": elapsed,
        "operations_per_second": args.requests / elapsed,
        **{f"p{percent}_ms": samples[math.ceil(args.requests * percent / 100) - 1] * 1000 for percent in (50, 95, 99)},
        "peak_rss_mib": resource.getrusage(resource.RUSAGE_SELF).ru_maxrss
        / (1048576 if sys.platform == "darwin" else 1024),
    }


def main() -> None:
    args = parser.parse_args()
    if args.requests < 1 or args.entries < 1:
        parser.error("requests and entries must be positive")
    root = args.app_root.resolve()
    _select_source(root)
    if args.golden:
        _print_golden()
        return
    elapsed, samples = _time(_operation(args.scenario, args.entries), args.requests, args.profile)
    output = json.dumps(_report(args, root, elapsed, samples), indent=2) + "\n"
    if args.output:
        args.output.write_text(output)
    print(output, end="")


if __name__ == "__main__":
    main()
