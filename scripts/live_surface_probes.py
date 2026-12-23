"""Write the remaining probes of the live verification backlog (sections 3 to 7) as request files.

    python scripts/live_surface_probes.py OUT_DIR MODEL EMBEDDINGS [OTHER_MODEL]
    python scripts/live_surface_probes.py --follow OUT_DIR MODEL EMBEDDINGS
    python scripts/live_surface_probes.py --rest OUT_DIR MODEL EMBEDDINGS
    python scripts/live_surface_probes.py --rest --follow OUT_DIR MODEL EMBEDDINGS
    python scripts/live_surface_probes.py --last OUT_DIR MODEL EMBEDDINGS
    python scripts/live_surface_probes.py --last --follow OUT_DIR MODEL EMBEDDINGS

--rest writes what the first session left open, and --last what --rest did,
each in a folder of its own. --last creates one conversation, and --last
--follow deletes it.
The second form reads the replies in OUT_DIR and adds the requests that need
an id from one: a response's input items, and stored responses read back.
Files are as scripts/live_schema_probes.py writes them, with two more:
NAME.method for a request that is not a POST, and NAME.root for a path on the
resource itself instead of its /openai/v1. Names start with the backlog
section, then "e" where the embeddings deployment's slower limit applies.
"""

from __future__ import annotations

import json
import sys
from pathlib import Path
from typing import Any

sys.path.insert(0, str(Path(__file__).parent))

from live_schema_probes import CHAT, RESPONSES, TEXT, closed, nested, probe

Json = dict[str, Any]
OPENAI_VERSION = "2024-10-21"
LANGUAGE = "/language/:analyze-text?api-version=2026-05-01"
SAFETY = "/contentsafety/text:analyze"


class Folder:
    def __init__(self, out: Path) -> None:
        self.out = out
        self.count = 0
        out.mkdir(parents=True, exist_ok=True)

    def add(
        self,
        name: str,
        path: str,
        body: Any = None,
        *,
        project: bool = False,
        root: bool = False,
        method: str | None = None,
    ) -> None:
        self.count += 1
        (self.out / f"{name}.request.json").write_text(json.dumps(body))
        (self.out / f"{name}.path").write_text(f"{path}\n")
        if body is None:
            (self.out / f"{name}.method").write_text(f"{method or 'GET'}\n")
        for marker, wanted in (("project", project), ("root", root)):
            if wanted:
                (self.out / f"{name}.{marker}").touch()


def structured(folder: Folder, model: str) -> None:
    answer = closed({"title": TEXT, "steps": {"type": "array", "items": TEXT}, "summary": TEXT})
    for surface in ("responses-format", "responses-tool", "chat-format", "chat-tool"):
        folder.add(f"3-cut-stream-{surface}", *probe(surface, model, answer, stream=True))
    for budget in (2, 4, 8, 12):
        folder.add(f"3-budget-{budget}-chat-format", *probe("chat-format", model, answer, budget=budget))
        folder.add(f"3-budget-{budget}-chat-tool", *probe("chat-tool", model, answer, budget=budget))
    plain = {"model": model, "messages": [{"role": "user", "content": "Return pong."}], "reasoning_effort": "none"}
    folder.add("3-budget-1-chat-plain", CHAT, plain | {"max_completion_tokens": 1})
    folder.add(
        "3-not-typed",
        *probe("responses-format", model, closed({"v": TEXT | {"not": {"type": "string", "const": "x"}}})),
    )
    folder.add("3-enum-untyped", *probe("responses-format", model, closed({"v": {"enum": ["a", "b"]}})))
    folder.add("3-const-untyped", *probe("responses-format", model, closed({"v": {"const": "a"}})))
    deep = closed({"v": {"$ref": "#/$defs/d"}}, **{"$defs": {"d": nested(10)}})
    folder.add("3-depth-10-in-defs", *probe("responses-format", model, deep))
    folder.add("3-depth-10", *probe("responses-format", model, nested(10)))
    open_map = {"type": "object", "properties": {"v": TEXT}, "additionalProperties": True}
    folder.add("3-tool-cannot-be-strict", *probe("responses-tool", model, open_map, strict=None))
    null = probe("responses-tool", model, {"type": "object", "properties": {"v": TEXT}})
    null[1]["tools"][0]["strict"] = None
    folder.add("3-tool-strict-null", *null)
    folder.add(
        "3-format-strict-absent", *probe("responses-format", model, {"type": "object", "properties": {"v": TEXT}}, None)
    )


def state(folder: Folder, model: str) -> None:
    items = [{"role": "user", "content": f"Item {number}."} for number in range(44)]
    ask: Json = {"model": model, "max_output_tokens": 16, "reasoning": {"effort": "none"}}
    folder.add("4-create", RESPONSES, ask | {"input": [*items, {"role": "user", "content": "Return pong."}]})
    broken: dict[str, Json] = {
        "missing-input": {},
        "empty-input": {"input": ""},
        "empty-list": {"input": []},
        "number-input": {"input": 7},
        "unsupported": {"input": "Return pong.", "no_such_field": 1},
        "unknown-previous": {"input": "Return pong.", "previous_response_id": "resp_" + "0" * 48},
        "malformed-previous": {"input": "Return pong.", "previous_response_id": "nonsense"},
        "unknown-conversation": {"input": "Return pong.", "conversation": "conv_" + "0" * 48},
        "both": {"input": "Return pong.", "previous_response_id": "resp_" + "0" * 48, "conversation": "conv_x"},
        "unknown-model": {"input": "Return pong.", "model": "no-such-deployment"},
    }
    for name, extra in broken.items():
        folder.add(f"4-{name}-account", RESPONSES, ask | extra)
        folder.add(f"4-{name}-project", RESPONSES, ask | extra, project=True)
    folder.add("4-unknown-get", f"{RESPONSES}/resp_{'0' * 48}")
    folder.add("4-unknown-items", f"{RESPONSES}/resp_{'0' * 48}/input_items")
    tool = {"type": "function", "name": "probe", "parameters": closed({"v": TEXT}), "strict": True}
    for place in (False, True):
        where = "project" if place else "account"
        folder.add(
            f"4-stream-tools-{where}",
            RESPONSES,
            ask | {"input": "Return pong.", "tools": [tool], "stream": True},
            project=place,
        )
        folder.add(
            f"4-effort-max-{where}",
            RESPONSES,
            {
                "model": model,
                "input": "How many primes are below 1000? Prove it.",
                "max_output_tokens": 64,
                "reasoning": {"effort": "max"},
            },
            project=place,
        )
    chat = {"model": model, "messages": [{"role": "user", "content": "Return pong."}], "max_completion_tokens": 16}
    folder.add("4-chat-project", CHAT, chat | {"reasoning_effort": "none"}, project=True)


def embeddings(folder: Folder, model: str) -> None:
    scoped = f"/openai/deployments/{model}/embeddings?api-version={OPENAI_VERSION}"
    inference = "/models/embeddings?api-version=2024-05-01-preview"
    for name, value in {"empty": "", "empty-second": ["a", ""], "empty-list": []}.items():
        folder.add(f"5e-{name}", "/embeddings", {"model": model, "input": value})
        folder.add(f"5e-{name}-deployment", scoped, {"input": value}, root=True)
        listed = value if isinstance(value, list) else [value]
        folder.add(f"5e-{name}-inference", inference, {"model": model, "input": listed}, root=True)
    folder.add("5e-model-number-inference", inference, {"model": 7, "input": ["a"]}, root=True)
    folder.add("5e-too-many", "/embeddings", {"model": model, "input": ["a"] * 2049})
    folder.add("5e-project", "/embeddings", {"model": model, "input": "a"}, project=True)
    for number in range(4):
        folder.add(f"5f-burst-{number}", "/embeddings", {"model": model, "input": "pong"})


def language(folder: Folder) -> None:
    texts = {
        "emoji": "\U0001f600 a@example.com",
        "combining": "é a@example.com",
        "zwj": "\U0001f468‍\U0001f469‍\U0001f467 a@example.com",
        "flag": "\U0001f1ec\U0001f1e7 a@example.com",
    }

    def ask(parameters: Json) -> Json:
        documents = [{"id": name, "language": "en", "text": text} for name, text in texts.items()]
        return {"kind": "PiiEntityRecognition", "analysisInput": {"documents": documents}, "parameters": parameters}

    for index in ("TextElement_v8", "TextElements_v8", "Utf16CodeUnit", "UnicodeCodePoint", "Utf8CodeUnit", "nonsense"):
        folder.add(f"6-{index}", LANGUAGE, ask({"stringIndexType": index}), root=True)
    folder.add("6-default", LANGUAGE, ask({}), root=True)
    folder.add("6-exclude-email", LANGUAGE, ask({"excludePiiCategories": ["Email"]}), root=True)
    folder.add("6-exclude-unknown", LANGUAGE, ask({"excludePiiCategories": ["NoSuchCategory"]}), root=True)
    folder.add("6-category-unknown", LANGUAGE, ask({"piiCategories": ["NoSuchCategory"]}), root=True)


def versions(folder: Folder, model: str, other: str | None) -> None:
    ask = [{"role": "user", "content": "Return pong."}]
    small: Json = {"messages": ask, "max_completion_tokens": 16, "reasoning_effort": "none"}
    for name, query in {"good": f"?api-version={OPENAI_VERSION}", "old": "?api-version=1999-01-01", "none": ""}.items():
        folder.add(f"7-chat-version-{name}", f"/openai/deployments/{model}/chat/completions{query}", small, root=True)
    for name, query in {"good": "?api-version=2024-09-01", "old": "?api-version=1999-01-01", "none": ""}.items():
        folder.add(f"7-safety-version-{name}", f"{SAFETY}{query}", {"text": "Hello."}, root=True)
    turns = [
        {"role": "system", "content": "You are terse."},
        {"role": "user", "content": "My name is Ada and I live in Leeds."},
        {"role": "assistant", "content": "Noted."},
        {"role": "user", "content": "Return pong."},
    ]
    for count in (2, 4):
        folder.add(f"7-usage-{count}-turns", CHAT, small | {"model": model, "messages": turns[-count:]})
    if other is None:
        return
    folder.add("7-other-chat", CHAT, small | {"model": other})
    folder.add("7-other-chat-default", CHAT, {"model": other, "messages": ask, "max_completion_tokens": 64})
    folder.add("7-other-temperature", CHAT, small | {"model": other, "temperature": 0.2})
    folder.add("7-other-max-tokens", CHAT, {"model": other, "messages": ask, "max_tokens": 16})
    folder.add("7-other-minimal", CHAT, small | {"model": other, "reasoning_effort": "minimal"})
    tool = {"type": "function", "function": {"name": "probe", "parameters": closed({"v": TEXT})}}
    folder.add("7-other-tool-reasoning", CHAT, {"model": other, "messages": ask, "tools": [tool]})
    respond = {"model": other, "input": "Return pong.", "max_output_tokens": 16}
    folder.add("7-other-responses", RESPONSES, respond)
    folder.add("7-other-responses-temperature", RESPONSES, respond | {"temperature": 0.2})
    folder.add("7-other-responses-minimal", RESPONSES, respond | {"reasoning": {"effort": "minimal"}})


def follow(folder: Folder) -> None:
    def seen(name: str) -> Json:
        return json.loads((folder.out / f"{name}.body").read_text())

    items = f"{RESPONSES}/{seen('4-create')['id']}/input_items"
    page = folder.out / "4p-all.body"
    if not page.exists():
        folder.add("4p-all", f"{items}?limit=100")
        folder.add("4p-default", items)
        for name, query in {
            "asc": "order=asc&limit=3",
            "desc": "order=desc&limit=3",
            "sideways": "order=sideways",
            "limit-0": "limit=0",
            "limit-101": "limit=101",
            "limit-text": "limit=ten",
            "unknown-after": f"after=msg_{'0' * 48}",
            "unknown-before": f"before=msg_{'0' * 48}",
        }.items():
            folder.add(f"4p-{name}", f"{items}?{query}")
        cut = (folder.out / "3-cut-stream-responses-format.body").read_text().split('"id":"resp_')[1].split('"')[0]
        folder.add("4p-stored-cut", f"{RESPONSES}/resp_{cut}")
        return
    ids = [item["id"] for item in seen("4p-all")["data"]]
    for name, query in {
        "after": f"after={ids[4]}&limit=3",
        "before": f"before={ids[10]}&limit=3",
        "between": f"after={ids[4]}&before={ids[10]}&limit=3",
        "between-all": f"after={ids[4]}&before={ids[10]}",
        "reversed": f"after={ids[10]}&before={ids[4]}",
    }.items():
        folder.add(f"4q-{name}", f"{items}?{query}")


ANALYZE = "/language/:analyze-text"
MODELS_CHAT = "/models/chat/completions?api-version=2024-05-01-preview"


def dated(*dates: str) -> dict[str, str]:
    """A query for no version, two that are not versions, and each of ``dates``."""
    asked = {"none": "", "old": "?api-version=1999-01-01", "word": "?api-version=banana"}
    return asked | {date: f"?api-version={date}" for date in dates}


def _scoped(model: str) -> str:
    return f"/openai/deployments/{model}/chat/completions"


def _models_routes(folder: Folder, model: str, embedding: str) -> None:
    ask = [{"role": "user", "content": "Return pong."}]
    small: Json = {"messages": ask, "max_completion_tokens": 16, "reasoning_effort": "none"}
    inference = {"model": model} | small
    for name, query in dated("2024-05-01-preview", "2025-04-01").items():
        folder.add(f"8-models-chat-{name}", f"/models/chat/completions{query}", inference, root=True)
        folder.add(f"8e-models-{name}", f"/models/embeddings{query}", {"model": embedding, "input": ["a"]}, root=True)
    folder.add("8-models-chat-temperature", MODELS_CHAT, inference | {"temperature": 0.2}, root=True)
    folder.add("8-models-chat-max-tokens", MODELS_CHAT, {"model": model, "messages": ask, "max_tokens": 16}, root=True)
    folder.add("8-models-chat-number", MODELS_CHAT, inference | {"model": 7}, root=True)
    folder.add("8-models-chat-unknown", MODELS_CHAT, inference | {"model": "no-such-deployment"}, root=True)


def _chat_and_safety_versions(folder: Folder, model: str) -> None:
    ask = [{"role": "user", "content": "Return pong."}]
    small: Json = {"messages": ask, "max_completion_tokens": 16, "reasoning_effort": "none"}
    for date in ("2022-11-30", "2022-12-01", "2023-05-15", "2024-02-01", "2099-01-01", "banana"):
        folder.add(f"8-chat-{date}", f"{_scoped(model)}?api-version={date}", small, root=True)
    for date in ("2023-04-30-preview", "2023-10-01", "2023-01-01", "2099-01-01", "banana"):
        folder.add(f"8-safety-{date}", f"{SAFETY}?api-version={date}", {"text": "Hello."}, root=True)


def _language_versions(folder: Folder) -> None:
    document = {"id": "1", "language": "en", "text": "Write to a@example.com or call 555-0100."}

    def pii(parameters: Json) -> Json:
        documents = {"documents": [document]}
        return {"kind": "PiiEntityRecognition", "analysisInput": documents, "parameters": parameters}

    for name, query in dated("2022-05-01", "2023-04-01", "2025-11-01", "2025-11-15-preview", "2026-05-01").items():
        folder.add(f"8-language-{name}", f"{ANALYZE}{query}", pii({}), root=True)
    masks = {"object": {"policyKind": "noMask"}, "list": [{"policyKind": "noMask"}]}
    for date in ("2025-11-01", "2026-05-01"):
        for name, policy in masks.items():
            body = pii({"redactionPolicies": policy})
            folder.add(f"8-language-{date}-redaction-{name}", f"{ANALYZE}?api-version={date}", body, root=True)
        for kind in ("noMask", "characterMask", "entityMask"):
            body = pii({"redactionPolicies": [{"policyKind": kind, "policyName": "main", "isDefault": True}]})
            folder.add(f"8-language-{date}-default-{kind}", f"{ANALYZE}?api-version={date}", body, root=True)
    body = pii({"excludePiiCategories": ["Email"]})
    folder.add("8-language-2025-11-01-exclude", f"{ANALYZE}?api-version=2025-11-01", body, root=True)


def _nowhere(folder: Folder, model: str) -> None:
    unknown = {
        "top": "/nope",
        "openai": f"/openai/nope?api-version={OPENAI_VERSION}",
        "v1": "/openai/v1/nope",
        "deployment": f"/openai/deployments/{model}/nope?api-version={OPENAI_VERSION}",
        "safety": "/contentsafety/nope?api-version=2024-09-01",
        "language": "/language/nope?api-version=2026-05-01",
        "models": "/models/nope?api-version=2024-05-01-preview",
    }
    for name, path in unknown.items():
        folder.add(f"8-nowhere-{name}", path, {}, root=True)
        folder.add(f"8-nowhere-{name}-get", path, root=True)
    folder.add("8-nowhere-project", "/nope", {}, project=True)
    folder.add("8-nowhere-project-get", "/nope", project=True)


def _wrong_methods(folder: Folder, model: str) -> None:
    posts = {
        "deployment": f"{_scoped(model)}?api-version={OPENAI_VERSION}",
        "v1": "/openai/v1/chat/completions",
        "responses": "/openai/v1/responses",
        "safety": f"{SAFETY}?api-version=2024-09-01",
        "language": f"{ANALYZE}?api-version=2026-05-01",
        "models": MODELS_CHAT,
    }
    for name, path in posts.items():
        folder.add(f"8-method-get-{name}", path, root=True)
    # Not through a project: there a GET lists every stored response, whoever made it.
    folder.add("8-method-post-items", f"{RESPONSES}/resp_{'0' * 48}/input_items", {})


def routes(folder: Folder, model: str, embedding: str) -> None:
    """Versions each route takes, and paths and methods no route has."""
    _models_routes(folder, model, embedding)
    _chat_and_safety_versions(folder, model)
    _language_versions(folder)
    _nowhere(folder, model)
    _wrong_methods(folder, model)


def remainder(folder: Folder, model: str) -> None:
    """``top_p``, conversation items that are not there, and a long first turn to follow."""
    ask = [{"role": "user", "content": "Return pong."}]
    for effort in ("none", "low"):
        for share in (0.5, 1):
            chat = {"model": model, "messages": ask, "max_completion_tokens": 64, "reasoning_effort": effort}
            folder.add(f"8-top-p-{share}-{effort}-chat", CHAT, chat | {"top_p": share})
            respond = {
                "model": model,
                "input": "Return pong.",
                "max_output_tokens": 64,
                "reasoning": {"effort": effort},
            }
            folder.add(f"8-top-p-{share}-{effort}-responses", RESPONSES, respond | {"top_p": share})
    for name, identifier in {"unknown": f"conv_{'0' * 48}", "malformed": "nonsense"}.items():
        for place in (False, True):
            where = "project" if place else "account"
            folder.add(f"8-conversation-{name}-{where}", f"/conversations/{identifier}", project=place)
            folder.add(f"8-conversation-{name}-items-{where}", f"/conversations/{identifier}/items", project=place)
    long = " ".join(f"Item {number}." for number in range(400))
    folder.add("8-turn-first", RESPONSES, _turn(model, f"{long} Return pong."))


def _turn(model: str, text: str) -> Json:
    return {"model": model, "input": text, "max_output_tokens": 16, "reasoning": {"effort": "none"}}


def follow_rest(folder: Folder, model: str) -> None:
    first = json.loads((folder.out / "8-turn-first.body").read_text())["id"]
    folder.add("8-turn-second", RESPONSES, _turn(model, "Return pong.") | {"previous_response_id": first})
    folder.add("8-turn-alone", RESPONSES, _turn(model, "Return pong."))
    folder.add("8-items-limit-negative", f"{RESPONSES}/{first}/input_items?limit=-1")


def last(folder: Folder, embedding: str) -> None:
    """Conversations on the account, repeated values in a mask, redaction on older versions, too many inputs."""
    folder.add("9-conversation-create", "/conversations", {})
    text = "Write to a@example.com, b@example.com, then a@example.com again."
    texts = {"1": text, "2": "Now b@example.com and c@example.com."}
    documents = [{"id": key, "language": "en", "text": value} for key, value in texts.items()]

    def pii(parameters: Json) -> Json:
        return {"kind": "PiiEntityRecognition", "analysisInput": {"documents": documents}, "parameters": parameters}

    mask = {"redactionPolicies": [{"policyKind": "entityMask", "policyName": "main", "isDefault": True}]}
    analyze = "/language/:analyze-text?api-version="
    folder.add("9-language-repeated", f"{analyze}2026-05-01", pii(mask), root=True)
    for date in ("2022-05-01", "2023-04-01"):
        folder.add(f"9-language-{date}-mask", f"{analyze}{date}", pii(mask), root=True)
        wrong = pii({"redactionPolicies": {"policyKind": "noMask"}})
        folder.add(f"9-language-{date}-object", f"{analyze}{date}", wrong, root=True)
        folder.add(
            f"9-language-{date}-exclude", f"{analyze}{date}", pii({"excludePiiCategories": ["Email"]}), root=True
        )
    folder.add("9e-too-many", "/embeddings", {"model": embedding, "input": ["a"] * 2049})


def follow_last(folder: Folder) -> None:
    created = json.loads((folder.out / "9-conversation-create.body").read_text())["id"]
    folder.add("9f-conversation-1-get", f"/conversations/{created}")
    folder.add("9f-conversation-2-items", f"/conversations/{created}/items")
    folder.add("9f-conversation-3-delete", f"/conversations/{created}", method="DELETE")
    folder.add("9f-conversation-4-gone", f"/conversations/{created}")


def main() -> int:
    flags = ("--follow", "--rest", "--last")
    following, rest, final = (flag in sys.argv for flag in flags)
    args = [arg for arg in sys.argv[1:] if arg not in flags]
    if len(args) not in (3, 4):
        raise SystemExit(__doc__)
    folder = Folder(Path(args[0]))
    if final and following:
        follow_last(folder)
    elif final:
        last(folder, args[2])
    elif rest and following:
        follow_rest(folder, args[1])
    elif rest:
        routes(folder, args[1], args[2])
        remainder(folder, args[1])
    elif following:
        follow(folder)
    else:
        structured(folder, args[1])
        state(folder, args[1])
        embeddings(folder, args[2])
        language(folder)
        versions(folder, args[1], args[3] if len(args) == 4 else None)
    print(f"{folder.count} probes in {folder.out}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
