"""One filtered generation: the order every chat-kind wire format shares.

    prompt filter -> semantic cache lookup -> simulated latency -> engine
    -> output filter -> annotate -> cache store

Chat completions and Responses differ in the JSON they build and in how a
filtered answer looks, not in this order. Each describes itself as a
``WireFormat``; ``generate`` runs the order once and returns a ``Generation``
that the caller turns into an HTTP response.

Cache lookups run before the latency simulation so hits return visibly faster
than misses, the behaviour semantic caching exists to demonstrate. The cache
holds a wire format's finished payload, so a hit replays it unchanged.
"""

from __future__ import annotations

import asyncio
import os
from dataclasses import dataclass
from typing import Any, Protocol

from app import engine
from app.config import MAX_LATENCY_MS, Deployment
from app.content_safety import FilterOutcome, apply_filter_policy
from app.embeddings import embed_text
from app.query import parse_limit
from app.semantic_cache import CacheLookupResult, CacheTicket
from app.state import AppState


class WireFormat(Protocol):
    """What one wire format contributes to a generation."""

    def build(self, deployment: Deployment, messages: list[Any], prompt_text: str | None) -> dict[str, Any]:
        """Run the engine and return this format's response payload.

        ``prompt_text`` is the flattened ``messages``, which ``generate`` has
        already built for the filter and the cache, so no format builds it again.
        It is None only when the caller gave ``generate`` the prompt's token
        count and neither the filter nor the cache needed the text.
        """

    def completion(self, payload: dict[str, Any]) -> str:
        """The generated text inside a payload, for the output filter."""

    def refuse(
        self, deployment: Deployment, messages: list[Any], prompt_text: str, prompt: FilterOutcome
    ) -> dict[str, Any] | None:
        """The payload that tells the caller the prompt was blocked, or None when an error response does."""

    def apply_filters(
        self,
        payload: dict[str, Any],
        prompt: FilterOutcome,
        output: FilterOutcome | None,
    ) -> None:
        """Annotate the payload, and blank the text when ``output`` blocked it.

        Called only for a deployment with a content filter. ``output`` is
        ``None`` when the policy does not filter completions.
        """


@dataclass
class Generation:
    """Outcome of ``generate``. ``payload`` is set unless the prompt was ``blocked`` and the format has no refusal payload."""

    payload: dict[str, Any] | None = None
    # The prompt-side outcome that refused the request.
    blocked: FilterOutcome | None = None
    # "hit" or "miss" when the deployment's semantic cache took part, else None.
    cache_status: str | None = None
    cache_hit: CacheLookupResult | None = None


# A vector's distance from itself comes out a rounding step either side of 0.0. Anything this
# close is the same prompt, so a threshold of 0 still hits it.
_SAME_VECTOR = 1e-9


def latency_ms(deployment: Deployment) -> int:
    """The deployment's delay, or ``FOUNDRY_LATENCY_MS`` when that is one a deployment could be given."""
    override = parse_limit(os.getenv("FOUNDRY_LATENCY_MS", ""), MAX_LATENCY_MS, minimum=0)
    return deployment.latency_ms if override is None else override


async def generate(
    state: AppState,
    deployment: Deployment,
    messages: list[Any],
    wire: WireFormat,
    *,
    cache_options: str | None = None,
    prompt_tokens: int | None = None,
) -> Generation:
    """Run one filtered generation for ``deployment``.

    ``cache_options`` opts the request into the deployment's semantic cache
    and separates entries by the request options that change the answer;
    ``None`` bypasses the cache whatever the deployment's settings.
    ``prompt_tokens``, when the caller counted the prompt exactly without
    flattening it, spares flattening ``messages`` unless the filter or the
    cache reads the text.
    """
    policy = state.config.filter_policy_for(deployment)
    cache = state.config.cache_settings_for(deployment)
    cached = cache_options is not None and cache.enabled and cache.embeddings_deployment is not None
    prompt_text = (
        None
        if prompt_tokens is not None and policy is None and not cached
        else engine.prompt_text_from_messages(messages)
    )

    prompt_outcome: FilterOutcome | None = None
    if policy is not None:
        assert prompt_text is not None
        prompt_outcome = apply_filter_policy(prompt_text, policy, state.config)
        state.safety_stats.record_prompt_check(deployment.name, prompt_outcome)
        if prompt_outcome.blocked:
            return Generation(
                payload=wire.refuse(deployment, messages, prompt_text, prompt_outcome), blocked=prompt_outcome
            )

    cache_status: str | None = None
    ticket: CacheTicket | None = None
    if cached:
        assert prompt_text is not None and cache.embeddings_deployment is not None
        embeddings_deployment = state.config.deployments[cache.embeddings_deployment]
        found = state.semantic_cache.begin(
            deployment.name,
            embed_text(prompt_text, embeddings_deployment.dimensions),
            score_threshold=max(cache.score_threshold, _SAME_VECTOR),
            ttl_seconds=cache.ttl_seconds,
            max_entries=cache.max_entries,
            prompt_text=prompt_text,
            options_key=cache_options,
        )
        if isinstance(found, CacheLookupResult):
            return Generation(payload=found.entry.payload, cache_status="hit", cache_hit=found)
        ticket = found
        cache_status = "miss"

    latency = latency_ms(deployment)
    if latency > 0:
        await asyncio.sleep(latency / 1000)

    payload = wire.build(deployment, messages, prompt_text)

    output_blocked = False
    if policy is not None and prompt_outcome is not None:
        output_outcome: FilterOutcome | None = None
        if policy.output_filter:
            output_outcome = apply_filter_policy(wire.completion(payload), policy, state.config, is_output=True)
            state.safety_stats.record_output_check(deployment.name, output_outcome)
            output_blocked = output_outcome.blocked
        wire.apply_filters(payload, prompt_outcome, output_outcome)

    if ticket is not None and not output_blocked:
        # Dropped if a deployment write or operator flush happened while this
        # request was waiting: the answer belongs to the earlier state.
        state.semantic_cache.complete(ticket, payload)

    return Generation(payload=payload, cache_status=cache_status)
