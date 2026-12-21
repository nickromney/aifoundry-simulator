"""``foundrysim`` — a thin HTTP client over a running simulator.

No business logic lives here, by design (the same discipline as the sibling
APIM simulator's ``apimsim``): the HTTP surfaces stay the single source of
truth and the CLI only makes requests and pretty-prints JSON.
"""

from __future__ import annotations

import argparse
import json
import os
import sys
from collections.abc import Callable
from dataclasses import dataclass
from pathlib import Path
from typing import Any
from urllib.parse import urlencode

from app import http_client

DEFAULT_BASE_URL = "http://localhost:8020"
DEFAULT_API_VERSION = "2024-10-21"
CONTENT_SAFETY_API_VERSION = "2024-09-01"


def _print(payload: Any) -> None:
    print(json.dumps(payload, indent=2, sort_keys=True))


def _encode(payload: Any) -> bytes:
    return json.dumps(payload).encode("utf-8")


class _Client:
    """The few calls the commands make, against one base URL."""

    def __init__(self, base_url: str, timeout: float) -> None:
        self.base_url = base_url.rstrip("/")
        self.timeout = timeout

    def __enter__(self) -> _Client:
        return self

    def __exit__(self, *exc_info: object) -> None:
        return None

    def request(
        self,
        method: str,
        path: str,
        *,
        params: dict[str, str] | None = None,
        headers: dict[str, str] | None = None,
        json: Any = None,
        content: str | None = None,
    ) -> http_client.HttpResponse:
        url = self.base_url + path + (f"?{urlencode(params)}" if params else "")
        body = content.encode("utf-8") if content is not None else None
        if json is not None:
            body = _encode(json)
            headers = {"content-type": "application/json", **(headers or {})}
        return http_client.send(method, url, headers=headers, content=body, timeout=self.timeout)

    def get(self, path: str, **kwargs: Any) -> http_client.HttpResponse:
        return self.request("GET", path, **kwargs)

    def post(self, path: str, **kwargs: Any) -> http_client.HttpResponse:
        return self.request("POST", path, **kwargs)

    def put(self, path: str, **kwargs: Any) -> http_client.HttpResponse:
        return self.request("PUT", path, **kwargs)


def _client(args: argparse.Namespace) -> _Client:
    return _Client(args.base_url, timeout=30.0)


def _api_headers(args: argparse.Namespace) -> dict[str, str]:
    return {"api-key": args.api_key, "content-type": "application/json"}


def _admin_headers(args: argparse.Namespace) -> dict[str, str]:
    return {"X-Foundry-Admin-Key": args.admin_key}


def _show(response: http_client.HttpResponse, *, headers: tuple[str, ...] = ()) -> int:
    shown = {name: response.headers[name] for name in headers if name in response.headers}
    if shown:
        _print({"headers": shown})
    try:
        _print(response.json())
    except json.JSONDecodeError:
        print(response.text)
    return 0 if response.is_success else 1


def cmd_inspect(args: argparse.Namespace) -> int:
    """Collect read-only evidence; each observation may see a different instant."""
    observations = {}
    complete = True
    paths = {
        "health": "/foundry/health",
        "startup": "/foundry/startup",
        "status": "/foundry/management/status",
        "deployments": "/foundry/management/deployments",
        "semantic_cache": "/foundry/management/semantic-cache",
        "content_safety": "/foundry/management/content-safety",
    }
    with _client(args) as client:
        for name, path in paths.items():
            try:
                response = client.get(path, headers=_admin_headers(args) if "/management/" in path else {})
                try:
                    body = response.json()
                except ValueError:
                    body = response.text
                observations[name] = {"path": path, "status_code": response.status_code, "body": body}
                complete = complete and response.is_success
            except http_client.TransportError:
                # Transport exception strings can contain credential-bearing URLs.
                observations[name] = {"path": path, "error": "transport_error"}
                complete = False
    _print({"schema_version": 1, "atomic": False, "complete": complete, "observations": observations})
    return 0 if complete else 1


def cmd_chat(args: argparse.Namespace) -> int:
    body = {"messages": [{"role": "user", "content": args.prompt}]}
    path = f"/openai/deployments/{args.deployment}/chat/completions"
    with _client(args) as client:
        response = client.post(
            path,
            params={"api-version": args.api_version},
            headers=_api_headers(args),
            json=body,
        )
    return _show(response, headers=("x-semantic-cache", "x-semantic-cache-score", "age", "x-request-id"))


def cmd_embed(args: argparse.Namespace) -> int:
    path = f"/openai/deployments/{args.deployment}/embeddings"
    with _client(args) as client:
        response = client.post(
            path,
            params={"api-version": args.api_version},
            headers=_api_headers(args),
            json={"input": args.text},
        )
    if not response.is_success:
        return _show(response)
    try:
        payload = response.json()
        vector = payload["data"][0]["embedding"]
        preview = {
            "model": payload["model"],
            "dimensions": len(vector),
            "usage": payload["usage"],
            "vector_preview": [round(component, 4) for component in vector[:8]],
        }
    except (ValueError, LookupError, TypeError):
        # A 200 from something else at this address: shown as it came.
        _show(response)
        print("the answer is not an embeddings response", file=sys.stderr)
        return 1
    _print(preview)
    return 0


def cmd_analyze(args: argparse.Namespace) -> int:
    body: dict[str, Any] = {"text": args.text, "outputType": args.output_type}
    if args.blocklist:
        body["blocklistNames"] = args.blocklist
    with _client(args) as client:
        response = client.post(
            "/contentsafety/text:analyze",
            params={"api-version": CONTENT_SAFETY_API_VERSION},
            headers=_api_headers(args),
            json=body,
        )
    return _show(response)


def cmd_shield(args: argparse.Namespace) -> int:
    with _client(args) as client:
        response = client.post(
            "/contentsafety/text:shieldPrompt",
            params={"api-version": CONTENT_SAFETY_API_VERSION},
            headers=_api_headers(args),
            json={"userPrompt": args.text, "documents": args.document},
        )
    return _show(response)


def cmd_faults_set(args: argparse.Namespace) -> int:
    """Replace the fault rule set with the JSON document in a file ('-' reads stdin)."""
    try:
        document = sys.stdin.read() if args.file == "-" else Path(args.file).read_text(encoding="utf-8")
    except (OSError, UnicodeDecodeError) as exc:
        print(f"cannot read {args.file}: {exc}", file=sys.stderr)
        return 1
    headers = {**_admin_headers(args), "content-type": "application/json"}
    with _client(args) as client:
        return _show(client.put("/foundry/management/faults", headers=headers, content=document))


@dataclass(frozen=True)
class _Bodiless:
    """A subcommand that makes one bodiless request and shows the response."""

    path: str
    method: str = "GET"
    headers: Callable[[argparse.Namespace], dict[str, str]] = _admin_headers

    def __call__(self, args: argparse.Namespace) -> int:
        with _client(args) as client:
            return _show(client.request(self.method, self.path, headers=self.headers(args)))


# Each global option: its flag, the variable that overrides its default, the default, and its help.
_GLOBAL_OPTIONS = (
    (
        "--base-url",
        "FOUNDRY_BASE_URL",
        DEFAULT_BASE_URL,
        f"Simulator base URL (env FOUNDRY_BASE_URL, default {DEFAULT_BASE_URL})",
    ),
    (
        "--api-key",
        "FOUNDRY_API_KEY",
        "local-foundry-key-alpha",
        "Inference/content-safety api-key (env FOUNDRY_API_KEY, defaults to the shipped demo key)",
    ),
    (
        "--admin-key",
        "FOUNDRY_ADMIN_KEY",
        "local-foundry-admin-key",
        "Management admin key (env FOUNDRY_ADMIN_KEY, defaults to the shipped demo key)",
    ),
    (
        "--api-version",
        "FOUNDRY_API_VERSION",
        DEFAULT_API_VERSION,
        f"api-version for deployment-scoped calls (default {DEFAULT_API_VERSION})",
    ),
)

_Argument = tuple[tuple[str, ...], dict[str, Any]]
_Command = tuple[str, str, Callable[[argparse.Namespace], int], tuple[_Argument, ...]]

# Every subcommand, in the order `--help` lists them: name, help, what it runs, and its arguments.
_COMMANDS: tuple[_Command, ...] = (
    ("inspect", "Collect read-only system evidence as one JSON document", cmd_inspect, ()),
    ("status", "Management status summary", _Bodiless("/foundry/management/status"), ()),
    ("deployments", "List configured deployments", _Bodiless("/foundry/management/deployments"), ()),
    ("models", "List models via /openai/v1/models", _Bodiless("/openai/v1/models", headers=_api_headers), ()),
    (
        "chat",
        "Send one chat completion",
        cmd_chat,
        ((("prompt",), {}), (("--deployment",), {"default": "gpt-demo"})),
    ),
    (
        "embed",
        "Embed one text and preview the vector",
        cmd_embed,
        ((("text",), {}), (("--deployment",), {"default": "text-embedding-demo"})),
    ),
    (
        "analyze",
        "Content safety text:analyze",
        cmd_analyze,
        (
            (("text",), {}),
            (("--blocklist",), {"action": "append", "default": [], "help": "Blocklist name (repeatable)"}),
            (
                ("--output-type",),
                {"default": "FourSeverityLevels", "choices": ["FourSeverityLevels", "EightSeverityLevels"]},
            ),
        ),
    ),
    (
        "shield",
        "Content safety text:shieldPrompt",
        cmd_shield,
        (
            (("text",), {}),
            (("--document",), {"action": "append", "default": [], "help": "Document text (repeatable)"}),
        ),
    ),
    ("cache-stats", "Semantic cache counters", _Bodiless("/foundry/management/semantic-cache"), ()),
    ("cache-events", "Recent semantic cache events", _Bodiless("/foundry/management/semantic-cache/events"), ()),
    (
        "cache-flush",
        "Flush the semantic cache",
        _Bodiless("/foundry/management/semantic-cache", method="DELETE"),
        (),
    ),
    ("safety-stats", "Content safety counters", _Bodiless("/foundry/management/content-safety"), ()),
    ("rate-limits", "Deployment rate limits and current use", _Bodiless("/foundry/management/rate-limits"), ()),
    ("faults", "Show the fault rules and their fire counts", _Bodiless("/foundry/management/faults"), ()),
    (
        "faults-set",
        "Replace the fault rules from a JSON file",
        cmd_faults_set,
        ((("file",), {"help": "Path to a JSON rule set, or '-' for stdin"}),),
    ),
    ("faults-clear", "Remove every fault rule", _Bodiless("/foundry/management/faults", method="DELETE"), ()),
    (
        "reset",
        "Return to the config file's starting state",
        _Bodiless("/foundry/management/reset", method="POST"),
        (),
    ),
)


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(prog="foundrysim", description="Client for a running aifoundry-simulator")
    for flag, variable, default, help_text in _GLOBAL_OPTIONS:
        parser.add_argument(flag, default=os.getenv(variable, default), help=help_text)
    subparsers = parser.add_subparsers(dest="command", required=True)
    for name, help_text, run, arguments in _COMMANDS:
        command = subparsers.add_parser(name, help=help_text)
        for flags, options in arguments:
            command.add_argument(*flags, **options)
        command.set_defaults(func=run)
    return parser


def main(argv: list[str] | None = None) -> int:
    args = build_parser().parse_args(argv)
    try:
        return args.func(args)
    except http_client.TransportError as exc:
        print(f"request failed: {exc}", file=sys.stderr)
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
