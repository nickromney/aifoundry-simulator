"""Time and memory for one long Responses conversation, with a digest of everything it returned.

Each turn's request sends one new turn and the id of the conversation (or,
with ``--chain``, of the previous response); the server rebuilds the history,
so this is the workload where stored state and per-request work grow with the
conversation. The digest covers every response body, plus stored responses,
their input items and the conversation's items at intervals, with ids and
timestamps replaced, so it is comparable across runs and app trees.

The digest cannot see a retrieval that is broken the same way every time, or
ids that link the wrong things, since every id of one kind scrubs to the same
value. So, apart from the digest and without changing it, every sampled read
must answer 200 and every id must link what it should: each response to the
conversation or previous response it was sent with, a stored response and its
input items to the turn that made them, and the conversation's items to the
turns sent so far.

    uv run python scripts/benchmark_conversation.py --turns 2000
    uv run python scripts/benchmark_conversation.py --turns 2000 --chain
    uv run python scripts/benchmark_conversation.py --turns 2000 --app-root .run/baseline

``--app-root`` runs an archived app tree (docs/FOUNDRY-PERFORMANCE.md says how
to make one) against the same harness.
"""

from __future__ import annotations

import argparse
import asyncio
import hashlib
import json
import os
import re
import resource
import sys
import time
from pathlib import Path
from typing import Any

REPO_ROOT = Path(__file__).resolve().parents[1]
HEADERS = {"api-key": "local-foundry-key-alpha"}
_IDS = re.compile(r'"(resp|msg|conv|fc|fco|call)_[0-9a-f]+"')
_TIMES = re.compile(r'"(created|completed)_at": ?\d+')

parser = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
parser.add_argument("--app-root", type=Path, default=REPO_ROOT)
parser.add_argument("--turns", type=int, default=2000)
parser.add_argument(
    "--chain", action="store_true", help="link turns with previous_response_id instead of a conversation"
)


def scrub(text: str) -> bytes:
    return _TIMES.sub('"at":0', _IDS.sub(r'"\1_X"', text)).encode()


def check_linkage(  # noqa: PLR0913 - one argument per id that must link
    turn: int,
    answered: dict[str, Any],
    previous_id: str | None,
    conversation: str | None,
    reads: dict[str, Any],
) -> None:
    """Fail unless the ids in one turn's answer and its sampled reads link what they should.

    Kept apart from the digest, which ``scrub`` makes blind to which id is which.
    """
    response_id = answered["id"]
    if conversation is not None:
        assert answered["conversation"] == {"id": conversation}, (turn, answered.get("conversation"))
    else:
        assert answered.get("previous_response_id") == previous_id, (turn, answered.get("previous_response_id"))
    if not reads:
        return
    stored = reads[f"/openai/v1/responses/{response_id}"]
    assert stored["id"] == response_id and stored["output"] == answered["output"], turn
    inputs = reads[f"/openai/v1/responses/{response_id}/input_items"]["data"]
    assert [part["text"] for item in inputs for part in item["content"]] == [f"turn {turn}"], (turn, inputs)
    if conversation is not None:
        items = reads[f"/api/projects/demo/openai/v1/conversations/{conversation}/items?limit=100&order=asc"]["data"]
        # The first page holds the oldest turns: a user input and the reply that answered it, in order.
        sent = [item["content"][0]["text"] for item in items if item.get("role") == "user"]
        assert sent == [f"turn {index}" for index in range(len(sent))], (turn, sent[:3])
        assert len(sent) == min(turn + 1, 50), (turn, len(sent))


async def run(args: argparse.Namespace) -> dict[str, object]:
    import httpx

    from app.main import create_app

    application = create_app(str(REPO_ROOT / "examples" / "foundry.json"))
    digest = hashlib.sha256()
    samples: list[float] = []
    checked_reads = 0
    previous_id: str | None = None
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=application), base_url="http://simulator") as client:
        body: dict[str, object] = {"model": "gpt-nofilter"}
        conversation = None
        if not args.chain:
            conversation = (
                await client.post("/api/projects/demo/openai/v1/conversations", headers=HEADERS, json={})
            ).json()["id"]
            body["conversation"] = conversation
        for turn in range(args.turns):
            started = time.perf_counter()
            response = await client.post(
                "/openai/v1/responses", headers=HEADERS, json={**body, "input": f"turn {turn}"}
            )
            samples.append(time.perf_counter() - started)
            assert response.status_code == 200, response.text
            digest.update(scrub(response.text))
            answered = response.json()
            response_id = answered["id"]
            if args.chain:
                body["previous_response_id"] = response_id
            reads: dict[str, Any] = {}
            if turn % 97 == 0:
                paths = [f"/openai/v1/responses/{response_id}", f"/openai/v1/responses/{response_id}/input_items"]
                if conversation is not None:
                    paths.append(f"/api/projects/demo/openai/v1/conversations/{conversation}/items?limit=100&order=asc")
                for path in paths:
                    read = await client.get(path, headers=HEADERS)
                    digest.update(scrub(read.text))
                    assert read.status_code == 200, (path, read.status_code, read.text[:200])
                    reads[path] = read.json()
                    checked_reads += 1
            check_linkage(turn, answered, previous_id, conversation, reads)
            previous_id = response_id if args.chain else None
        total_tokens = response.json()["usage"]["total_tokens"]
    samples.sort()

    def percentile(fraction: float) -> float:
        return round(samples[int(fraction * (len(samples) - 1))] * 1000, 3)

    peak = resource.getrusage(resource.RUSAGE_SELF).ru_maxrss
    return {
        "turns": args.turns,
        "linked_by": "previous_response_id" if args.chain else "conversation",
        "seconds": round(sum(samples), 3),
        "p50_ms": percentile(0.5),
        "p95_ms": percentile(0.95),
        "p99_ms": percentile(0.99),
        # ru_maxrss is bytes on macOS and kibibytes on Linux.
        "peak_rss_mib": round(peak / (2**20 if sys.platform == "darwin" else 2**10), 1),
        "last_total_tokens": total_tokens,
        "checked_reads": checked_reads,
        "digest": digest.hexdigest(),
    }


def main() -> None:
    args = parser.parse_args()
    sys.path.insert(0, str(args.app_root.resolve()))
    os.environ["FOUNDRY_LATENCY_MS"] = "0"
    import app

    assert Path(app.__file__).resolve().parent.parent == args.app_root.resolve(), app.__file__
    print(json.dumps(asyncio.run(run(args))))


if __name__ == "__main__":
    main()
