"""What counts as a JSON body (app/json_body.py), on every surface."""

from __future__ import annotations

import pytest

from app import json_body
from tests.conftest import ADMIN_HEADERS, API_HEADERS, CHAT_PATH


@pytest.mark.parametrize(
    "content",
    [
        b'{"a": NaN}',
        b'{"a": -Infinity}',
        b'{"a": 1e999}',
        b'{"a": "\\ud83d"}',  # half an emoji, as a client that cuts text by UTF-16 units sends it
        b"[" * 100_000,
        b'{"a": 1' + b"0" * 5_000 + b"}",
        b"\xff\xfe",
        b"",
    ],
    ids=["nan", "infinity", "overflow", "half-emoji", "deep", "digits", "not-utf8", "empty"],
)
def test_a_body_that_could_not_be_sent_back_is_refused_on_every_surface(client, content):
    for path, headers, status in (
        (CHAT_PATH, API_HEADERS, 400),
        ("/openai/v1/responses", API_HEADERS, 400),
        ("/models/chat/completions?api-version=2024-05-01-preview", API_HEADERS, 400),
        ("/contentsafety/text:analyze?api-version=2024-09-01", API_HEADERS, 400),
        ("/language/:analyze-text?api-version=2026-05-01", API_HEADERS, 400),
    ):
        assert client.post(path, headers=headers, content=content).status_code == status, path
    management = client.put("/foundry/management/blocklists/x", headers=ADMIN_HEADERS, content=content)
    assert management.status_code == 422


def test_a_whole_emoji_written_as_escapes_is_read(client):
    content = b'{"messages": [{"role": "user", "content": "\\ud83d\\ude00"}]}'
    answered = client.post(CHAT_PATH, headers=API_HEADERS, content=content)
    assert answered.status_code == 200 and "\U0001f600" in answered.json()["choices"][0]["message"]["content"]


_SAYS = '{"messages": [{"role": "user", "content": "%s"}]}'


@pytest.mark.parametrize(
    "content",
    [
        (_SAYS % "\\ud83d").encode(),
        (_SAYS % "\ud83d").encode("utf-8", "surrogatepass"),  # ED A0 BD, which a lenient encoder writes
        (_SAYS % "\\ud83d").encode("utf-16"),
        (_SAYS % "\ud83d").encode("utf-16", "surrogatepass"),
        (_SAYS % "\\ud83d").encode("utf-32"),
    ],
    ids=["escape", "bytes", "utf16-escape", "utf16-unit", "utf32-escape"],
)
def test_half_an_emoji_is_refused_however_the_body_carries_it(client, content):
    with pytest.raises(ValueError):
        json_body.parse(content)
    for path in (CHAT_PATH, "/openai/v1/responses"):
        assert client.post(path, headers=API_HEADERS, content=content).status_code == 400, path


@pytest.mark.parametrize("encoding", ["utf-8", "utf-16", "utf-32"])
def test_text_that_only_resembles_half_a_pair_is_read(client, encoding):
    # Korean begins with the byte a surrogate's UTF-8 form does, and UTF-16 writes an emoji as a whole pair.
    content = (_SAYS % "\ud55c\U0001f600").encode(encoding)
    answered = client.post(CHAT_PATH, headers=API_HEADERS, content=content)
    assert answered.status_code == 200 and "\ud55c\U0001f600" in answered.json()["choices"][0]["message"]["content"]
