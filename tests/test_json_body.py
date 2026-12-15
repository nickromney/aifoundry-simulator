"""What counts as a JSON body (app/json_body.py), on every surface."""

from __future__ import annotations

import pytest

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
