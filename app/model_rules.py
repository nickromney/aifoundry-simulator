"""Request parameters a model refuses, by model.

Azure checks some parameters against the model behind a deployment rather than
the API: a reasoning model takes no ``temperature``, has its own list of
efforts, and so on. A deployment is a reasoning model when its ``model`` is
listed here; any other deployment has no rules and takes every parameter its
wire format does, an effort included.

The entries were read from live deployments' refusals of 11 and 15 December
2026 (docs/LIVE-COMPARISON-2026-12-11.md, tests/fixtures/live_surfaces.json),
and the messages are the ones they sent.
They hold on the Model Inference routes too.

The sampling settings depend on the effort, not the model: both recorded
models refused ``temperature`` and ``top_p`` while reasoning and took them at
effort ``none``. Responses was not asked for a ``temperature`` at ``none``; it
is taken there because ``top_p`` was.

A reasoning model also has a default effort, used when a request names none.
The live model did not always spend it: ``thinks_unasked`` is the simulator's
own rule for when it does.
"""

from __future__ import annotations

import json
import re
from dataclasses import dataclass
from typing import Any

from app import engine, refusals
from app.config import Deployment
from app.refusals import Publisher
from app.tools import ToolCall


@dataclass(frozen=True)
class ReasoningModel:
    # Azure names the model with its version in a message; used when the deployment sets no model_version.
    version: str
    responses_efforts: tuple[str, ...]
    chat_efforts: tuple[str, ...]
    # What a reply reports for ``reasoning.summary: "auto"``.
    auto_summary: str
    # The effort of a request that names none.
    default_effort: str
    # What a Responses reply reports for a sampling setting the request left out.
    temperature: float = 1.0
    top_p: float = 0.98
    # Whether chat completions takes function tools while reasoning.
    chat_tools_reason: bool = False


REASONING_MODELS: dict[str, ReasoningModel] = {
    "gpt-6.1-terra": ReasoningModel(
        version="2026-10-26",
        responses_efforts=("none", "low", "medium", "high", "xhigh", "max"),
        chat_efforts=("none", "low", "medium", "high", "xhigh"),
        auto_summary="detailed",
        default_effort="medium",
    ),
    "gpt-5.6-luna": ReasoningModel(
        version="2026-07-09",
        responses_efforts=("none", "low", "medium", "high", "xhigh", "max"),
        chat_efforts=("none", "low", "medium", "high", "xhigh"),
        # Not recorded for this model: gpt-6.1-terra's.
        auto_summary="detailed",
        default_effort="medium",
        chat_tools_reason=True,
    ),
}


# The version live served of a model that does not reason, for a deployment that sets no model_version.
VERSIONS = {"gpt-4o-mini": "2024-07-18"}


def reasoning_model(deployment: Deployment) -> ReasoningModel | None:
    return REASONING_MODELS.get(deployment.model)


def served_model(deployment: Deployment) -> str | None:
    """The model and version Azure names in ``x-ms-served-model``; None when the version is not known."""
    rules = reasoning_model(deployment)
    version = deployment.model_version or (rules.version if rules else VERSIONS.get(deployment.model))
    return f"{deployment.model}-{version}" if version else None


def thinks_unasked(messages: list[Any], tool_call: ToolCall | None) -> bool:
    """Whether a default effort spends its tokens on this request.

    A real model decides. The recorded one spent nothing on "Return pong." or
    on a request it answered with a function call, and reasoned about each
    question, so the rule is: the last user message asks one and no tool is called.
    """
    return tool_call is None and "?" in engine.last_user_message(messages)


def effort_for(
    deployment: Deployment, named: str | None, messages: list[Any], tool_call: ToolCall | None
) -> tuple[str | None, bool]:
    """(the effort this request runs at, whether it spends that effort's tokens).

    An effort the request names is always spent. A reasoning model's default
    is spent when ``thinks_unasked``; any other model has no default.
    """
    rules = reasoning_model(deployment)
    if named is not None or rules is None:
        return named, True
    return rules.default_effort, thinks_unasked(messages, tool_call)


def _listed(values: tuple[str, ...]) -> str:
    """'a', 'b', and 'c', as Azure lists the values a model supports."""
    quoted = [f"'{value}'" for value in values]
    return f"{', '.join(quoted[:-1])}, and {quoted[-1]}"


def _refused_effort(effort: Any, supported: tuple[str, ...]) -> bool:
    """True for an effort Azure knows that this model does not take; an unknown one is the wire format's to refuse."""
    return isinstance(effort, str) and effort in engine.REASONING_TOKENS and effort not in supported


UNFINISHED = (
    "Could not finish the message because max_tokens or model output limit was reached. "
    "Please try again with higher max_tokens."
)
# The largest chat budgets live refused instead of cutting the answer short: 8 and 12 were
# answered for a format and a call. Plain text was tried only at 1 and 16.
UNFINISHED_PLAIN, UNFINISHED_FORMAT, UNFINISHED_CALL = 1, 4, 8


def budget_too_small(deployment: Deployment, budget: int | None, *, tool_call: bool, formatted: str | None) -> bool:
    """Whether a reasoning model's chat budget cannot start the answer; ``formatted`` is the response format's type."""
    if budget is None or reasoning_model(deployment) is None:
        return False
    if tool_call:
        return budget <= UNFINISHED_CALL
    return budget <= (UNFINISHED_FORMAT if formatted == "json_schema" else UNFINISHED_PLAIN)


def publisher(deployment: Deployment) -> Publisher:
    """Whose model the deployment serves, going by its name, which decides how chat refuses.

    One model of each was recorded: Mistral-Large-3 on 17 December 2026, gpt-4o-mini and Phi-4-mini-instruct on
    18 December. A model of any other publisher is taken for Mistral's, which refuses the most.
    """
    if re.match(r"(chat)?gpt-|o\d|codex|text-embedding-", deployment.model):
        return Publisher.AZURE_OPENAI
    return Publisher.PHI if re.match(r"phi-?\d", deployment.model, re.IGNORECASE) else Publisher.MISTRAL


def check_responses(deployment: Deployment, body: dict[str, Any]) -> None:
    """Refuse what a reasoning model refuses of a Responses body, before the body is otherwise checked."""
    rules = reasoning_model(deployment)
    if rules is None:
        return
    reasoning = body.get("reasoning")
    effort = reasoning.get("effort") if isinstance(reasoning, dict) else None
    for field in ("temperature", "top_p"):
        # Any value, the default one included.
        if effort != "none" and body.get(field) is not None:
            raise refusals.azure_words(
                f"Unsupported parameter: '{field}' is not supported with this model.",
                param=field,
            )
    if _refused_effort(effort, rules.responses_efforts):
        raise refusals.azure_words(
            f"Unsupported value: '{effort}' is not supported with the '{served_model(deployment)}' model. "
            f"Supported values are: {_listed(rules.responses_efforts)}.",
            param="reasoning.effort",
            code="unsupported_value",
        )


def check_chat(deployment: Deployment, body: dict[str, Any], *, tools: bool) -> None:
    """Refuse what a reasoning model refuses of a chat body whose fields have been checked; ``tools`` says it declares any."""
    rules = reasoning_model(deployment)
    if rules is None:
        return
    if body.get("max_tokens") is not None:
        raise refusals.azure_words(
            "Unsupported parameter: 'max_tokens' is not supported with this model. "
            "Use 'max_completion_tokens' instead.",
            param="max_tokens",
            code="unsupported_parameter",
        )
    effort = body.get("reasoning_effort")
    if effort is None:
        effort = rules.default_effort
    temperature, top_p = body.get("temperature"), body.get("top_p")
    if effort != "none" and temperature is not None and temperature != 1:
        raise refusals.azure_words(
            f"Unsupported value: 'temperature' does not support {json.dumps(temperature)} with this model. "
            "Only the default (1) value is supported.",
            param="temperature",
            code="unsupported_value",
        )
    if effort != "none" and top_p is not None and top_p != 1:
        raise refusals.azure_words(
            "Unsupported parameter: 'top_p' is not supported with this model.",
            param="top_p",
            code="unsupported_parameter",
        )
    if _refused_effort(effort, rules.chat_efforts):
        raise refusals.azure_words(
            f"Unsupported value: 'reasoning_effort' does not support '{effort}' with this model. "
            f"Supported values are: {_listed(rules.chat_efforts)}.",
            param="reasoning_effort",
            code="unsupported_value",
        )
    if tools and not rules.chat_tools_reason and effort in rules.chat_efforts and effort != "none":
        raise refusals.azure_words(
            f"Function tools with reasoning_effort are not supported for {deployment.model} in "
            "/v1/chat/completions. To use function tools, use /v1/responses or set reasoning_effort to 'none'.",
            param="reasoning_effort",
        )
