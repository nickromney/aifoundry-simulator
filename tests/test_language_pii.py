"""Azure AI Language PII entity recognition surface (``/language/:analyze-text``)."""

from __future__ import annotations

import json
from collections.abc import Sequence
from itertools import accumulate
from typing import Any

import pytest
from hypothesis import given
from hypothesis import strategies as st

from app.pii import Redaction, RedactionPolicy, detect, redact, text_elements
from tests.conftest import API_KEY, base_config

PII_PATH = "/language/:analyze-text?api-version=2026-05-01"
LANGUAGE_HEADERS = {"Ocp-Apim-Subscription-Key": API_KEY, "content-type": "application/json"}


def pii_body(*texts: str, **parameters: Any) -> dict[str, Any]:
    return {
        "kind": "PiiEntityRecognition",
        "parameters": {"modelVersion": "latest", **parameters},
        "analysisInput": {
            "documents": [{"id": str(index + 1), "language": "en", "text": text} for index, text in enumerate(texts)]
        },
    }


def chat_json(content: str) -> str:
    return json.dumps({"messages": [{"role": "user", "content": content}], "max_tokens": 50})


@pytest.mark.contract("LANG-PII-ANALYZE")
def test_pii_response_shape_offsets_and_same_length_redaction(client):
    text = chat_json("Mail jane@contoso.com or call (555) 010-0199, SSN 123-45-6789.")
    response = client.post(PII_PATH, headers=LANGUAGE_HEADERS, json=pii_body(text))
    assert response.status_code == 200
    payload = response.json()
    assert payload["kind"] == "PiiEntityRecognitionResults"
    assert payload["results"]["errors"] == []
    assert payload["results"]["modelVersion"] == "2026-05-01"
    document = payload["results"]["documents"][0]
    assert document["id"] == "1"
    assert document["warnings"] == []
    categories = [entity["category"] for entity in document["entities"]]
    assert categories == ["Email", "PhoneNumber", "USSocialSecurityNumber"]
    for entity in document["entities"]:
        assert text[entity["offset"] : entity["offset"] + entity["length"]] == entity["text"]
        assert 0 < entity["confidenceScore"] <= 1
    redacted = document["redactedText"]
    assert len(redacted) == len(text)
    assert "jane@contoso.com" not in redacted and "*" * len("jane@contoso.com") in redacted
    # Only entity characters change, so a redacted JSON body is still JSON.
    assert json.loads(redacted)["max_tokens"] == 50
    differing = [index for index, (a, b) in enumerate(zip(text, redacted, strict=True)) if a != b]
    covered = {i for e in document["entities"] for i in range(e["offset"], e["offset"] + e["length"])}
    assert set(differing) == covered


@pytest.mark.contract("LANG-PII-ANALYZE")
def test_pii_accepts_preview_version_and_documents_without_entities(client):
    path = "/language/:analyze-text?api-version=2025-11-15-preview"
    response = client.post(path, headers=LANGUAGE_HEADERS, json=pii_body("Nothing personal here."))
    document = response.json()["results"]["documents"][0]
    assert document["entities"] == []
    assert document["redactedText"] == "Nothing personal here."


@pytest.mark.contract("LANG-PII-ANALYZE")
def test_what_a_version_does_with_the_redaction_options(client):
    """As live: before 2025-11-15-preview policies are checked and then ignored, and before 2025-11-01 exclusions are."""
    text = "mail a@example.com"

    def ask(version, **options):
        path = f"/language/:analyze-text?api-version={version}"
        return client.post(path, headers=LANGUAGE_HEADERS, json=pii_body(text, **options))

    unmasked = [{"policyKind": "noMask", "isDefault": True}]
    masked = "mail *************"
    for version, after_excluding in (("2022-05-01", masked), ("2023-04-01", masked), ("2025-11-01", text)):
        ignored = ask(version, redactionPolicies=unmasked).json()["results"]["documents"][0]
        assert ignored["redactedText"] == masked and "mask" not in ignored["entities"][0]
        assert ask(version, redactionPolicies=[{"policyKind": "noMask"}]).status_code == 400
        assert ask(version, redactionPolicies={"policyKind": "noMask"}).status_code == 400
        excluded = ask(version, excludePiiCategories=["Email"]).json()["results"]["documents"][0]
        assert excluded["redactedText"] == after_excluding


@pytest.mark.contract("LANG-PII-DETECTORS")
@pytest.mark.parametrize(
    ("text", "category", "value"),
    [
        ("reach me at a.b+tag@mail.example.co.uk today", "Email", "a.b+tag@mail.example.co.uk"),
        ("call 555-0199 now", "PhoneNumber", "555-0199"),
        ("call +1 555-010-0199 now", "PhoneNumber", "+1 555-010-0199"),
        ("ring +44 20 7946 0958 please", "PhoneNumber", "+44 20 7946 0958"),
        ("card 4111 1111 1111 1111 exp", "CreditCardNumber", "4111 1111 1111 1111"),
        ("card 4111-1111-1111-1111 exp", "CreditCardNumber", "4111-1111-1111-1111"),
        ("ssn 078-05-1120 on file", "USSocialSecurityNumber", "078-05-1120"),
        ("NI number JG 12 34 56 C here", "UKNationalInsuranceNumber", "JG 12 34 56 C"),
        ("NI AB123456D", "UKNationalInsuranceNumber", "AB123456D"),
        ("host 192.168.10.254 is up", "IPAddress", "192.168.10.254"),
    ],
)
def test_regex_detectors(text, category, value):
    entities = detect(text)
    assert [(entity.category, entity.text) for entity in entities] == [(category, value)]
    assert entities[0].offset == text.index(value)


@pytest.mark.contract("LANG-PII-DETECTORS")
@pytest.mark.parametrize(
    "text",
    [
        "card 4111 1111 1111 1112 fails Luhn",
        "ssn 000-12-3456 and 666-12-3456 are never issued",
        "version 999.1.1.1 is not an address",
        "build 12345 finished",
        "specimen QQ 12 34 56 C is not issued",
        "not an email: user@localhost",
    ],
)
def test_detectors_reject_invalid_values(text):
    assert detect(text) == []


@pytest.mark.contract("LANG-PII-TRIGGERS")
def test_person_trigger_marks_every_occurrence(client):
    text = chat_json("My name is Jane Doe. [simulate:pii=Person:Jane Doe]")
    response = client.post(PII_PATH, headers=LANGUAGE_HEADERS, json=pii_body(text))
    document = response.json()["results"]["documents"][0]
    people = [entity for entity in document["entities"] if entity["category"] == "Person"]
    assert [entity["text"] for entity in people] == ["Jane Doe", "Jane Doe"]
    assert people[0]["confidenceScore"] == 1.0
    assert "Jane Doe" not in document["redactedText"]
    assert "[simulate:pii=Person:********]" in document["redactedText"]
    json.loads(document["redactedText"])


@pytest.mark.contract("LANG-PII-ANALYZE")
@pytest.mark.parametrize("escape", ["\\n", "\\t", "\\\\", "\\u00e9", '\\"'])
def test_an_entity_never_takes_part_of_a_json_escape(client, escape):
    text = '{"content":"hello' + escape + 'jane@contoso.com"}'
    document = client.post(PII_PATH, headers=LANGUAGE_HEADERS, json=pii_body(text)).json()["results"]["documents"][0]
    assert [entity["text"] for entity in document["entities"]] == ["jane@contoso.com"]
    assert document["redactedText"] == '{"content":"hello' + escape + '****************"}'
    assert json.loads(document["redactedText"]) == {"content": json.loads(text)["content"][:-16] + "*" * 16}


@pytest.mark.contract("LANG-PII-TRIGGERS")
@pytest.mark.parametrize(
    ("text", "found"),
    [
        ('{"c":"a\\nb nb [simulate:pii=Person:nb]"}', 2),  # not the "nb" of the line break
        ('{"c":"\\u00e9 e9 [simulate:pii=Person:e9]"}', 2),  # nor the digits of an escaped character
        ('{"c":"a\\\\nb [simulate:pii=Person:nb]"}', 2),  # but an escaped backslash ends before it
    ],
)
def test_a_trigger_value_is_not_found_inside_a_json_escape(client, text, found):
    document = client.post(PII_PATH, headers=LANGUAGE_HEADERS, json=pii_body(text)).json()["results"]["documents"][0]
    assert len(document["entities"]) == found
    assert json.loads(document["redactedText"]).keys() == {"c"}


@pytest.mark.contract("LANG-PII-TRIGGERS")
def test_triggers_follow_simulation_trigger_switch(make_client):
    document = base_config()
    document["content_safety"]["simulation_triggers"] = False
    client = make_client(document)
    response = client.post(PII_PATH, headers=LANGUAGE_HEADERS, json=pii_body("Jane Doe [simulate:pii=Person:Jane Doe]"))
    assert response.json()["results"]["documents"][0]["entities"] == []
    # Unknown categories in a trigger are ignored rather than invented.
    assert detect("x [simulate:pii=Starship:Enterprise]") == []


@pytest.mark.contract("LANG-PII-CATEGORIES")
def test_pii_categories_filter(client):
    text = "jane@contoso.com 078-05-1120 10.0.0.1"
    response = client.post(
        PII_PATH, headers=LANGUAGE_HEADERS, json=pii_body(text, piiCategories=["Email", "ipaddress"])
    )
    document = response.json()["results"]["documents"][0]
    assert [entity["category"] for entity in document["entities"]] == ["Email", "IPAddress"]
    assert "078-05-1120" in document["redactedText"]
    unknown = client.post(PII_PATH, headers=LANGUAGE_HEADERS, json=pii_body(text, piiCategories=["Unicorn"]))
    assert unknown.status_code == 200 and unknown.json()["results"]["documents"][0]["entities"] == []
    bad_type = client.post(PII_PATH, headers=LANGUAGE_HEADERS, json=pii_body(text, piiCategories="Email"))
    assert bad_type.status_code == 400


@pytest.mark.contract("LANG-PII-REDACTION")
def test_redaction_policies(client):
    text = "jane@contoso.com and joe@contoso.com and jane@contoso.com, 078-05-1120"
    entity_mask = client.post(
        PII_PATH,
        headers=LANGUAGE_HEADERS,
        json=pii_body(text, redactionPolicies=[{"policyKind": "entityMask", "isDefault": True}]),
    ).json()["results"]["documents"][0]
    assert entity_mask["redactedText"] == "[EMAIL-1] and [EMAIL-2] and [EMAIL-1], [USSOCIALSECURITYNUMBER-3]"
    assert entity_mask["entities"][0]["offset"] == 0

    no_mask = client.post(
        PII_PATH,
        headers=LANGUAGE_HEADERS,
        json=pii_body(text, redactionPolicies=[{"policyKind": "noMask", "isDefault": True}]),
    ).json()["results"]["documents"][0]
    assert no_mask["redactedText"] == text
    assert [entity["mask"] for entity in no_mask["entities"]] == [entity["text"] for entity in no_mask["entities"]]
    assert len(no_mask["entities"]) == 4

    hashed = client.post(
        PII_PATH,
        headers=LANGUAGE_HEADERS,
        json=pii_body(
            text, redactionPolicies=[{"policyKind": "characterMask", "redactionCharacter": "#", "isDefault": True}]
        ),
    ).json()["results"]["documents"][0]
    assert hashed["redactedText"].startswith("#" * 16 + " and ")

    scoped = client.post(
        PII_PATH,
        headers=LANGUAGE_HEADERS,
        json=pii_body(
            text,
            redactionPolicies=[
                {"policyKind": "characterMask", "isDefault": True},
                {"policyKind": "noMask", "entityTypes": ["USSocialSecurityNumber"]},
            ],
        ),
    ).json()["results"]["documents"][0]
    assert scoped["redactedText"].endswith(", 078-05-1120")
    assert scoped["redactedText"].startswith("*" * 16)

    synthetic = client.post(
        PII_PATH,
        headers=LANGUAGE_HEADERS,
        json=pii_body(text, redactionPolicies=[{"policyKind": "syntheticReplacement", "isDefault": True}]),
    ).json()["results"]["documents"][0]
    # Each value is swapped for a stand-in of its own kind, and the same way every time.
    assert "jane@contoso.com" not in synthetic["redactedText"]
    assert "@example." in synthetic["redactedText"]
    assert "*" not in synthetic["redactedText"]
    again = client.post(
        PII_PATH,
        headers=LANGUAGE_HEADERS,
        json=pii_body(text, redactionPolicies=[{"policyKind": "syntheticReplacement", "isDefault": True}]),
    ).json()["results"]["documents"][0]
    assert again["redactedText"] == synthetic["redactedText"]

    default = {"policyKind": "characterMask", "isDefault": True}
    for bad in (
        [default | {"policyKind": "madeUpMask"}],
        [default | {"redactionCharacter": '"'}],
        [default | {"entityTypes": "Email"}],
        [default, default],
        [{"policyKind": "characterMask"}],
        [{"policyKind": "characterMask", "isDefault": "true"}],
        default,
        [],
        "characterMask",
    ):
        response = client.post(PII_PATH, headers=LANGUAGE_HEADERS, json=pii_body(text, redactionPolicies=bad))
        assert response.status_code == 400, bad


def test_redact_helper_defaults_to_character_mask():
    entities = detect("x jane@contoso.com")
    assert redact("x jane@contoso.com", entities, []) == Redaction("x " + "*" * 16, [(2, "*" * 16)])
    unmasked = redact("x jane@contoso.com", entities, [RedactionPolicy(kind="noMask", is_default=True)])
    assert unmasked == Redaction("x jane@contoso.com", [(2, "jane@contoso.com")])


@pytest.mark.contract("LANG-PII-REDACTION")
def test_a_mask_is_placed_in_the_redacted_text_in_utf16_units(client):
    """As live did for every stringIndexType; the recorded masks were no shorter than what they replaced."""
    text = "\U0001f600 jane@contoso.com \U0001f600 10.0.0.1"
    policies = [{"policyKind": "entityMask", "isDefault": True}]
    for index_type in ("TextElements_v8", "UnicodeCodePoint", "Utf16CodeUnit"):
        body = pii_body(text, stringIndexType=index_type, redactionPolicies=policies)
        answered = client.post(PII_PATH, headers=LANGUAGE_HEADERS, json=body).json()["results"]["documents"][0]
        units = answered["redactedText"].encode("utf-16-le")
        for entity in answered["entities"]:
            start, length = entity["maskOffset"], entity["maskLength"]
            assert units[2 * start : 2 * (start + length)].decode("utf-16-le") == entity["mask"], index_type
        assert [entity["mask"] for entity in answered["entities"]] == ["[EMAIL-1]", "[IPADDRESS-2]"]


@pytest.mark.contract("LANG-PII-AUTH")
@pytest.mark.parametrize(
    "headers",
    [
        {"Ocp-Apim-Subscription-Key": API_KEY},
        {"api-key": API_KEY},
        {"Authorization": f"Bearer {API_KEY}"},
    ],
)
def test_language_auth_headers(client, headers):
    response = client.post(PII_PATH, headers=headers, json=pii_body("hello"))
    assert response.status_code == 200


@pytest.mark.contract("LANG-PII-AUTH")
def test_language_auth_rejections(client):
    missing = client.post(PII_PATH, json=pii_body("hello"))
    assert missing.status_code == 401
    assert missing.json()["error"]["code"] == "401"
    wrong = client.post(PII_PATH, headers={"Ocp-Apim-Subscription-Key": "nope"}, json=pii_body("hello"))
    assert wrong.status_code == 401
    # The Language key header is not accepted on other data-plane surfaces.
    chat = client.post(
        "/openai/deployments/gpt-demo/chat/completions?api-version=2024-10-21",
        headers={"Ocp-Apim-Subscription-Key": API_KEY},
        json={"messages": [{"role": "user", "content": "hi"}]},
    )
    assert chat.status_code == 401


@pytest.mark.contract("LANG-PII-VALIDATION")
def test_api_version_required_and_known(client):
    for query in ("", "?api-version=", "?api-version=banana", "?api-version=1999-01-01", "?api-version=2026-05-02"):
        refused = client.post(f"/language/:analyze-text{query}", headers=LANGUAGE_HEADERS, json=pii_body("hi"))
        assert refused.status_code == 404, query
        assert refused.json() == {"error": {"code": "404", "message": "Resource not found"}}, query


@pytest.mark.contract("LANG-PII-VALIDATION")
def test_request_validation(client):
    def post(body: Any) -> Any:
        return client.post(PII_PATH, headers=LANGUAGE_HEADERS, json=body)

    good = pii_body("hi")
    cases = [
        ([1, 2], "InvalidRequestBodyFormat"),
        ({**good, "kind": "EntityRecognition"}, "InvalidParameterValue"),
        ({**good, "parameters": []}, "InvalidParameterValue"),
        ({**good, "parameters": {"modelVersion": "2020-01-01"}}, "InvalidParameterValue"),
        ({**good, "analysisInput": {"documents": []}}, "MissingInputDocuments"),
        ({**good, "analysisInput": {}}, "MissingInputDocuments"),
        ({**good, "analysisInput": {"documents": ["text"]}}, "InvalidDocument"),
        ({**good, "analysisInput": {"documents": [{"id": "", "text": "x"}]}}, "InvalidDocument"),
        ({**good, "analysisInput": {"documents": [{"id": "1", "text": 5}]}}, "InvalidDocument"),
        ({**good, "analysisInput": {"documents": [{"id": "1", "text": "x", "language": 1}]}}, "InvalidDocument"),
        (
            {**good, "analysisInput": {"documents": [{"id": "1", "text": "a"}, {"id": "1", "text": "b"}]}},
            "InvalidParameterValue",
        ),
        (pii_body(*["x"] * 6), "InvalidDocumentBatch"),
    ]
    for body, inner_code in cases:
        response = post(body)
        assert response.status_code == 400, body
        error = response.json()["error"]
        assert error["code"] == "InvalidRequest"
        assert error["innererror"]["code"] == inner_code, body
    not_json = client.post(PII_PATH, headers=LANGUAGE_HEADERS, content=b"{nope")
    assert not_json.status_code == 400


@pytest.mark.contract("LANG-PII-LIMITS")
def test_document_size_limit_returns_per_document_error(client):
    too_long = "a" * 5_121
    exactly = "b" * 5_120
    response = client.post(PII_PATH, headers=LANGUAGE_HEADERS, json=pii_body(too_long, exactly, "   "))
    assert response.status_code == 200
    results = response.json()["results"]
    assert [document["id"] for document in results["documents"]] == ["2"]
    errors_by_id = {error["id"]: error["error"] for error in results["errors"]}
    assert set(errors_by_id) == {"1", "3"}
    assert errors_by_id["1"]["code"] == "InvalidArgument"
    assert errors_by_id["1"]["innererror"]["code"] == "InvalidDocument"
    assert "5120 text elements" in errors_by_id["1"]["innererror"]["message"]
    assert errors_by_id["3"]["innererror"]["message"] == "Document text is empty."


def _entities(client: Any, text: str, **parameters: Any) -> list[dict[str, Any]]:
    response = client.post(PII_PATH, headers=LANGUAGE_HEADERS, json=pii_body(text, **parameters))
    assert response.status_code == 200, response.text
    return response.json()["results"]["documents"][0]["entities"]


def _span(entity: dict[str, Any]) -> tuple[int, int]:
    return entity["offset"], entity["length"]


@pytest.mark.contract("LANG-PII-ANALYZE")
@pytest.mark.parametrize(
    ("index_type", "expected"),
    [
        (None, (2, 13)),
        ("TextElements_v8", (2, 13)),
        ("UnicodeCodePoint", (2, 13)),
        ("Utf16CodeUnit", (3, 13)),
    ],
)
def test_string_index_type_changes_offsets_after_an_astral_character(client, index_type, expected):
    parameters = {} if index_type is None else {"stringIndexType": index_type}
    [entity] = _entities(client, "\U0001f600 a@example.com", **parameters)
    assert entity["text"] == "a@example.com"
    assert _span(entity) == expected


@pytest.mark.contract("LANG-PII-ANALYZE")
def test_utf16_length_counts_an_astral_character_inside_the_entity(client):
    text = "x [simulate:pii=Person:Zo\U0001f600e]"
    entities = _entities(client, text, stringIndexType="Utf16CodeUnit")
    person = [entity for entity in entities if entity["category"] == "Person"][0]
    assert person["text"] == "Zo\U0001f600e"
    assert person["length"] == 5  # four code points, five UTF-16 code units
    utf16 = text.encode("utf-16-le")
    start = person["offset"] * 2
    assert utf16[start : start + person["length"] * 2].decode("utf-16-le") == person["text"]


@pytest.mark.contract("LANG-PII-ANALYZE")
@pytest.mark.parametrize("index_type", ["UnicodeCodePoint", "Utf16CodeUnit"])
def test_offsets_slice_back_to_the_entity_in_the_requested_unit(client, index_type):
    text = "\U0001f600\U0001f600 jane@contoso.com é \U0001f468 10.0.0.1 \U0001f600 078-05-1120"
    parameters = {} if index_type is None else {"stringIndexType": index_type}
    entities = _entities(client, text, **parameters)
    assert [entity["category"] for entity in entities] == ["Email", "IPAddress", "USSocialSecurityNumber"]
    units = text.encode("utf-16-le") if index_type == "Utf16CodeUnit" else None
    for entity in entities:
        offset, length = _span(entity)
        if units is not None:
            assert units[offset * 2 : (offset + length) * 2].decode("utf-16-le") == entity["text"]
        else:
            assert text[offset : offset + length] == entity["text"]


@pytest.mark.contract("LANG-PII-ANALYZE")
def test_combining_text_is_one_text_element_and_two_code_points(client):
    [entity] = _entities(client, "é a@example.com")
    assert _span(entity) == (2, 13)
    [entity] = _entities(client, "é a@example.com", stringIndexType="Utf16CodeUnit")
    assert _span(entity) == (3, 13)


@pytest.mark.parametrize(
    ("text", "expected"),
    [
        ("", 0),
        ("abc", 3),
        ("\u0301a", 2),  # a mark with nothing before it stands alone
        ("e\u0301\u0327x", 2),
        ("\U0001f44d\U0001f3fd!", 2),  # a skin tone
        ("\u2764\ufe0f", 1),
        ("\U0001f468\u200d\U0001f469\u200d\U0001f467", 1),
        ("a\u200db", 2),  # a joiner joins only a symbol to what is before it
        ("\U0001f1ec\U0001f1e7\U0001f1eb\U0001f1f7\U0001f1e9", 3),  # two flags and a half
        ("\r\n\n\r", 3),
    ],
)
def test_text_elements_are_what_a_reader_sees_as_one_character(text, expected):
    counted = text_elements(text)
    assert counted[-1] == expected and len(counted) == len(text) + 1


@pytest.mark.contract("LANG-PII-ANALYZE")
def test_the_document_limit_is_counted_in_text_elements(client):
    for count, refused in ((5_100, 0), (5_121, 1)):
        results = client.post(PII_PATH, headers=LANGUAGE_HEADERS, json=pii_body("e\u0301" * count)).json()["results"]
        assert len(results["errors"]) == refused


@pytest.mark.contract("LANG-PII-ANALYZE")
def test_each_document_is_converted_against_its_own_text(client):
    body = pii_body("\U0001f600 a@example.com", "plain b@example.com", "\U0001f600\U0001f600 c@example.com")
    body["parameters"]["stringIndexType"] = "Utf16CodeUnit"
    response = client.post(PII_PATH, headers=LANGUAGE_HEADERS, json=body)
    offsets = [document["entities"][0]["offset"] for document in response.json()["results"]["documents"]]
    assert offsets == [3, 6, 5]


@pytest.mark.contract("LANG-PII-ANALYZE")
def test_overlapping_matches_keep_the_earliest_longest_span_in_utf16(client):
    text = "\U0001f600 [simulate:pii=Person:a@example.com] a@example.com"
    entities = _entities(client, text, stringIndexType="Utf16CodeUnit")
    assert [(entity["category"], entity["offset"], entity["length"]) for entity in entities] == [
        ("Person", 24, 13),
        ("Person", 39, 13),
    ]


@pytest.mark.contract("LANG-PII-REDACTION")
@pytest.mark.parametrize("index_type", ["UnicodeCodePoint", "Utf16CodeUnit"])
def test_redaction_is_unaffected_by_the_index_type(client, index_type):
    text = json.dumps({"content": "\U0001f600 a@example.com"}, ensure_ascii=False)
    document = client.post(PII_PATH, headers=LANGUAGE_HEADERS, json=pii_body(text, stringIndexType=index_type)).json()[
        "results"
    ]["documents"][0]
    assert document["redactedText"] == '{"content": "\U0001f600 *************"}'
    assert json.loads(document["redactedText"])["content"] == "\U0001f600 " + "*" * 13
    entity_mask = client.post(
        PII_PATH,
        headers=LANGUAGE_HEADERS,
        json=pii_body(
            text, stringIndexType=index_type, redactionPolicies=[{"policyKind": "entityMask", "isDefault": True}]
        ),
    ).json()["results"]["documents"][0]
    assert entity_mask["redactedText"] == '{"content": "\U0001f600 [EMAIL-1]"}'


@pytest.mark.contract("LANG-PII-VALIDATION")
@pytest.mark.parametrize("value", ["TextElement_v8", "Grapheme", "utf16codeunit", "", 8, None, ["UnicodeCodePoint"]])
def test_unsupported_string_index_types_are_refused(client, value):
    response = client.post(PII_PATH, headers=LANGUAGE_HEADERS, json=pii_body("hi", stringIndexType=value))
    assert response.status_code == 400
    assert response.json()["error"]["innererror"]["code"] == "InvalidParameterValue"
    assert "stringIndexType" in response.json()["error"]["innererror"]["message"]


@pytest.mark.contract("LANG-PII-CATEGORIES")
def test_exclude_pii_categories_removes_entities_and_their_redaction(client):
    text = "jane@contoso.com 078-05-1120 10.0.0.1"
    document = client.post(
        PII_PATH, headers=LANGUAGE_HEADERS, json=pii_body(text, excludePiiCategories=["email", "IPAddress"])
    ).json()["results"]["documents"][0]
    assert [entity["category"] for entity in document["entities"]] == ["USSocialSecurityNumber"]
    assert document["redactedText"] == "jane@contoso.com *********** 10.0.0.1"


@pytest.mark.contract("LANG-PII-CATEGORIES")
def test_exclusion_wins_over_inclusion(client):
    text = "jane@contoso.com 078-05-1120"
    entities = _entities(
        client, text, piiCategories=["Email", "USSocialSecurityNumber"], excludePiiCategories=["Email"]
    )
    assert [entity["category"] for entity in entities] == ["USSocialSecurityNumber"]
    assert _entities(client, text, piiCategories=["Email"], excludePiiCategories=["Email"]) == []
    everything = ["Person", "Email", "USSocialSecurityNumber"]
    assert _entities(client, text, piiCategories=everything, excludePiiCategories=everything) == []


@pytest.mark.contract("LANG-PII-CATEGORIES")
def test_an_excluded_category_does_not_hide_an_overlapping_included_one(client):
    # Person (a simulation trigger) and Email claim the same span; with Person excluded the Email is reported.
    text = "[simulate:pii=Person:a@example.com]"
    assert {entity["category"] for entity in _entities(client, text)} == {"Person"}
    entities = _entities(client, text, excludePiiCategories=["Person"])
    assert [(entity["category"], entity["offset"]) for entity in entities] == [("Email", 21)]


@pytest.mark.contract("LANG-PII-CATEGORIES")
def test_exclusion_applies_to_every_policy_and_to_the_no_mask_answer(client):
    text = "jane@contoso.com 10.0.0.1"
    document = client.post(
        PII_PATH,
        headers=LANGUAGE_HEADERS,
        json=pii_body(
            text, excludePiiCategories=["Email"], redactionPolicies=[{"policyKind": "entityMask", "isDefault": True}]
        ),
    ).json()["results"]["documents"][0]
    assert document["redactedText"] == "jane@contoso.com [IPADDRESS-1]"


@pytest.mark.contract("LANG-PII-VALIDATION")
@pytest.mark.parametrize("value", ["Email", [1], {"Email": 1}])
def test_bad_exclude_pii_categories_are_refused(client, value):
    response = client.post(PII_PATH, headers=LANGUAGE_HEADERS, json=pii_body("hi", excludePiiCategories=value))
    assert response.status_code == 400
    assert response.json()["error"]["innererror"]["code"] == "InvalidParameterValue"
    assert "excludePiiCategories" in response.json()["error"]["message"]


def _regional(char: str) -> bool:
    """One half of a flag."""
    return "\U0001f1e6" <= char <= "\U0001f1ff"


def _reference_text_elements(text: str) -> list[int]:
    """text_elements as it was when it applied the rules to every character in a loop."""
    import unicodedata

    found, flags, previous = [0], 0, ""
    for char in text:
        joined = previous != "" and (
            char == "\u200d"
            or unicodedata.category(char) in ("Mn", "Me", "Mc")
            or "\U0001f3fb" <= char <= "\U0001f3ff"
            or (previous == "\u200d" and unicodedata.category(char) == "So")
            or (_regional(char) and flags % 2 == 1)
            or previous + char == "\r\n"
        )
        flags = flags + 1 if _regional(char) else 0
        found.append(found[-1] + (not joined))
        previous = char
    return found


def _reference_positions(text: str, string_index_type: str) -> Sequence[int]:
    """_positions as it was before, with the UTF-16 lengths summed character by character."""
    if string_index_type == "UnicodeCodePoint":
        return range(len(text) + 1)
    if string_index_type == "Utf16CodeUnit":
        return list(accumulate((2 if ord(char) > 0xFFFF else 1 for char in text), initial=0))
    return _reference_text_elements(text)


_FLAG_HALVES = "\U0001f1ec\U0001f1e7"
_JOINING_EDGES = [
    "",
    "a",
    "plain ascii text, and some more",
    "\r\n",
    "\r",
    "\n",
    # Only a line feed joins a carriage return: not the next-line control, nor a line separator.
    "\r\x85",
    "\r\u2028\r\x0b",
    "\n\r",
    "\r\r\n",
    "a\r\nb\rc\nd\n\re\r\r\nf",
    "\r\n\r\n\r",
    "caf\u00e9 \u00a9 \u00ae \u00b0 \u00a6",  # Latin-1, with symbols
    "\u6f22\u5b57\u304b\u306a \u0915\u094d\u0937",  # BMP letters and an Indic conjunct
    "\U00010400\U0001d11e x \U0001f600",  # astral
    "\ud800",
    "a\udc00b",
    "\udfff\ud800\U0001f600\ud83d",  # lone surrogates, which json_body refuses but a caller in Python can pass
    "\U0001f1ec",
    "a\U0001f1ecb",
    "a\U0001f1ec\U0001f1e7b",
    "a" + _FLAG_HALVES * 3 + "\U0001f1eb" + "b" + "\U0001f1eb" * 2,
    "\U0001f1ec\U0001f1e7\U0001f1eb\U0001f1f7\U0001f1e9",
    "\u200d",
    "\u200da",
    "a\u200db",
    "a\u200d\u2764",
    "\U0001f468\u200d\U0001f469\u200d\U0001f467",
    "\u200d\u2764\u200d",
    "a\u200d\u00b4",  # a joiner before a modifier symbol (Sk), which it does not join as it does a symbol (So)
    "a\u200d\U0001f3fb",
    "\u0301",
    "\u0301a",
    "\u20dd\u0903x",  # an enclosing mark and a spacing mark at the start
    "e\u0301\u0327x",
    "a\U0001f3fd",
    "\U0001f3fd",
    "\U0001f44d\U0001f3fd!",
    "\u2764\ufe0f",
    "\r\u0301\n",
    "\r\n\u0301",
    "\u00e9\r\n\U0001f600\r\n",
    "\U0001f1ec\r\n\U0001f1e7",
    "\U0001f1ec\u00e9\U0001f1e7",  # a character outside ASCII breaks a flag too
    "\U0001f1ec\u200d\U0001f1e7\U0001f1eb",
    "\uffff\U00010000\U0010ffff",  # either side of the first character that takes two UTF-16 units
    # Each kind text_elements gives a character, first in the text, after ASCII and after each other kind.
    "\u200d\u2764x",  # a symbol after a joiner that is first, and so not joined itself
    "\u200d\U0001f1ec\U0001f1e7",  # a first joiner, then a regional it joins that still pairs with the next
    "\U0001f1ec\U0001f1e7\U0001f1eb\u200d\U0001f1f7\U0001f1e9\U0001f1ea",  # an odd row, a joiner, an odd row
    "a\U0001f1ec\U0001f1e7\u200d\U0001f1eb\U0001f1f7\U0001f1e9",  # an even row, a joiner, an odd row
    "\U0001f1ec\U0001f1e7\U0001f1eb\U0001f1f7\U0001f1e9\U0001f1ea\U0001f1ec",  # seven in a row
    "\U0001f1ec \U0001f1e7",  # a flag half made is not carried over ASCII
    "\U0001f1ec\r\n\U0001f1e7\U0001f1eb",
    "\U0001f1ec\ud800\U0001f1e7",  # nor over a lone surrogate
    "\U0001f1ec\u0301\U0001f1e7",  # nor over a mark, which joins it
    "\U0001f1ec\U0001f3fd\U0001f1e7",  # nor over a skin tone, which joins it
    "\u200d \u2764",  # a joiner does not join a symbol past ASCII
    "\u200d\r\n\u2764",
    "a\u200d\u200d\u2764\u200d\U0001f3fb\u200d\u0301",  # joiners before a joiner, a skin tone and a mark
    "a\u200d\ufe0f\u2764",  # a variation selector after a joiner, then a symbol after the selector
    "a\u2764\u2764\u00a9\u200d\u00a9\u200d\u00e9",  # a joiner does not join a letter outside ASCII
    "\u0301\u0301\r\u0301\n\u0301",  # marks first, after CR and after LF
    "\r\n\n\r\r\n\r",
    "\U0001f3fb\U0001f3fa\U0001f3ff\U0001f400",  # the skin tones and either side of them
    "a\U0001f1e5\U0001f1e6\U0001f1ff\U0001f200\U0001f1e6",  # the regional indicators and either side of them
    "a\u200c\u200d\u200e\u2764",  # either side of the joiner
    "a\u0378\u0301\U000e0080\u200d\U0010fffe\U0001f1ff",  # unassigned code points
]


@pytest.mark.parametrize("text", _JOINING_EDGES)
def test_text_elements_and_positions_are_as_they_were(text):
    from app.pii import _positions

    assert text_elements(text) == _reference_text_elements(text)
    assert type(text_elements(text)) is list
    for index_type in ("TextElements_v8", "UnicodeCodePoint", "Utf16CodeUnit"):
        assert list(_positions(text, index_type)) == list(_reference_positions(text, index_type))


def test_every_character_is_counted_as_it_was():
    from app.pii import _positions

    every = "".join(map(chr, range(0x110000)))
    assert _positions(every, "Utf16CodeUnit") == _reference_positions(every, "Utf16CodeUnit")
    # Planes 0, 1 and 14 hold every mark, symbol, joiner, skin tone and regional indicator.
    marked = every[:0x20000] + every[0xE0000:0xE1000]
    for text in (marked, "a".join(every[0x1F000:0x20000])):  # the second has each symbol after ASCII
        assert text_elements(text) == _reference_text_elements(text)


def test_the_kinds_remembered_are_bounded_and_forgetting_them_mid_text_changes_nothing(monkeypatch):
    from app import pii

    every = "".join(map(chr, range(0x20000)))
    assert text_elements(every) == _reference_text_elements(every)
    assert len(pii._KINDS) <= pii._KINDS_HELD
    # Held to three, the kinds are forgotten every few characters, in the middle of each pair the rules look at.
    monkeypatch.setattr(pii, "_KINDS_HELD", 3)
    for text in [*_JOINING_EDGES, "".join(_PIECES) * 3, every[0x1F000:0x20000]]:
        pii._KINDS.clear()
        assert text_elements(text) == _reference_text_elements(text)
        assert len(pii._KINDS) <= 3


_INTERESTING = (
    "ab \r\n\t~|^$"  # ASCII, with CR and LF
    "\u0301\u0327\u0903\u20dd\ufe0f"  # marks and a variation selector
    "\u200d"  # zero-width joiner
    "\U0001f3fb\U0001f3fd\U0001f3ff"  # skin tones
    "\U0001f1e6\U0001f1ec\U0001f1e7\U0001f1ff"  # regional indicators
    "\u2764\u00a9\U0001f600\U0001f469\U0001f467"  # So symbols
    "\u00e9\u6f22\uffff\U00010000\U00010400\U0001d11e\U0010ffff"  # Latin-1, BMP, astral
    "\ud800\udc00\udfff\ud83d"  # lone surrogates
)


# Pieces of more than one character make the pairs the rules look at come up often.
_PIECES = [*_INTERESTING, "\r\n", "\r\r\n", "\U0001f1ec\U0001f1e7", "\u200d\u2764"]


@given(st.lists(st.sampled_from(_PIECES), max_size=40).map("".join) | st.text(st.characters(codec=None), max_size=60))
def test_text_elements_and_positions_match_the_reference_for_any_text(text):
    from app.pii import _positions

    assert text_elements(text) == _reference_text_elements(text)
    for index_type in ("TextElements_v8", "UnicodeCodePoint", "Utf16CodeUnit"):
        assert list(_positions(text, index_type)) == list(_reference_positions(text, index_type))


_MIXED_DOCUMENTS = [
    "Hi \U0001f44b\U0001f3fd fam\u00edlia \U0001f468\u200d\U0001f469\u200d\U0001f467 jane@contoso.com\r\n"
    "\U0001f1ec\U0001f1e7\U0001f1eb call (555) 010-0199 e\u0301\u0327 SSN 123-45-6789 \u6f22\u5b57",
    "[simulate:pii=Person:J\u00f6rg \U0001f600] J\u00f6rg \U0001f600 a@example.com\r\r\n\U0001f1ec 10.0.0.1",
    "\u0301\u200d\u2764 a@example.com \U0001f3fd\r\n\n\r b@example.org \ufeff c@example.net",
]


@pytest.mark.contract("LANG-PII-ANALYZE")
@pytest.mark.parametrize("index_type", ["TextElements_v8", "UnicodeCodePoint", "Utf16CodeUnit"])
@pytest.mark.parametrize("kind", ["characterMask", "entityMask", "noMask", "syntheticReplacement"])
def test_the_route_answers_mixed_documents_as_it_did(client, monkeypatch, index_type, kind):
    from app import pii
    from app.routes import language_api

    body = pii_body(*_MIXED_DOCUMENTS, stringIndexType=index_type)
    body["parameters"]["redactionPolicies"] = [{"policyKind": kind, "isDefault": True}]
    with monkeypatch.context() as patched:
        patched.setattr(pii, "_positions", _reference_positions)
        patched.setattr(language_api, "text_elements", _reference_text_elements)
        expected = client.post(PII_PATH, headers=LANGUAGE_HEADERS, json=body)
    response = client.post(PII_PATH, headers=LANGUAGE_HEADERS, json=body)
    assert response.status_code == expected.status_code == 200
    assert response.content == expected.content
    assert all(document["entities"] for document in response.json()["results"]["documents"])


# Detectors are skipped for a text that cannot hold a match: these hold the reasons and the result.


def _detect_scanning_every_pattern(text, categories=None, *, simulation_triggers=True):
    """detect as it was when every pattern scanned every text: verbatim, but for the JSON escapes blanked since."""
    from app.pii import _DETECTORS, _PRIORITY, CONFIDENCE, PiiEntity, _trigger_candidates, _without_escapes

    scanned = _without_escapes(text)
    candidates = _trigger_candidates(text, scanned) if simulation_triggers else []
    for detector in _DETECTORS:
        for match in detector.pattern.finditer(scanned):
            value = match.group(0)
            if detector.validate is not None and not detector.validate(value):
                continue
            candidates.append(
                PiiEntity(value, detector.category, match.start(), len(value), CONFIDENCE[detector.category])
            )
    if categories is not None:
        candidates = [entity for entity in candidates if entity.category in categories]
    candidates.sort(key=lambda entity: (entity.offset, -entity.length, _PRIORITY[entity.category]))
    selected = []
    end = -1
    for entity in candidates:
        if entity.offset >= end:
            selected.append(entity)
            end = entity.offset + entity.length
    return selected


def _every_match_holds(parsed, wanted) -> bool:
    """Whether every string this parsed pattern matches has a character ``wanted`` accepts.

    Read off the pattern's structure, and only ever too cautious: an item counts if
    it must consume such a character, a sequence if one of its items does, a choice
    if every branch does, a repeat if it runs at least once. Lookarounds and
    anything else consume nothing that can be relied on.
    """
    import importlib

    # Private to the standard library, so no stub describes it; this is where a compiled pattern's structure is.
    ops: Any = importlib.import_module("re._constants")

    def item(op, value) -> bool:
        if op is ops.LITERAL:
            return wanted(chr(value))
        if op is ops.IN:
            return all(
                (kind is ops.LITERAL and wanted(chr(member)))
                or (kind is ops.RANGE and all(wanted(chr(code)) for code in range(member[0], member[1] + 1)))
                or (kind is ops.CATEGORY and member is ops.CATEGORY_DIGIT and wanted("7") and wanted("\u0663"))
                for kind, member in value
            )
        if op in (ops.MAX_REPEAT, ops.MIN_REPEAT, ops.POSSESSIVE_REPEAT):
            least, _most, repeated = value
            return least >= 1 and _every_match_holds(repeated, wanted)
        if op is ops.SUBPATTERN:
            return _every_match_holds(value[3], wanted)
        if op is ops.ATOMIC_GROUP:
            return _every_match_holds(value, wanted)
        if op is ops.BRANCH:
            return all(_every_match_holds(branch, wanted) for branch in value[1])
        return False

    return any(item(op, value) for op, value in parsed)


def test_every_pattern_needs_what_its_detector_says_it_needs():
    import importlib
    import re

    from app.pii import _ANY_DIGIT, _DETECTORS, _has_at, _has_digit

    parser: Any = importlib.import_module("re._parser")
    wanted: dict[Any, Any] = {
        _has_digit: lambda char: _ANY_DIGIT.fullmatch(char) is not None,
        _has_at: lambda char: char == "@",
    }
    assert {detector.needs for detector in _DETECTORS} == set(wanted)
    assert [detector.category for detector in _DETECTORS if detector.needs is _has_at] == ["Email"]
    for detector in _DETECTORS:
        parsed = parser.parse(detector.pattern.pattern, detector.pattern.flags)
        assert _every_match_holds(parsed, wanted[detector.needs]), detector.category
    # The reading is not one that passes anything: these have a way to match without the character.
    digit, at = wanted[_has_digit], wanted[_has_at]
    for pattern in (r"\d*x", r"(?:\d|x)y", r"[\dx]", r"[^\d]", r"(?=\d)x", r"x\d{0,3}", r"\w+", r"\D\b"):
        assert not _every_match_holds(parser.parse(pattern, re.UNICODE), digit), pattern
    for pattern in (r"\d+x", r"(?:\d|[0-9])y", r"x(?:a\d|b[3-5]){1,2}", r"\+44 ?\d{2,4}"):
        assert _every_match_holds(parser.parse(pattern, re.UNICODE), digit), pattern
    assert _every_match_holds(parser.parse(r"a+@b", re.UNICODE), at)
    assert not _every_match_holds(parser.parse(r"a+@?b", re.UNICODE), at)


def test_the_digit_test_is_the_patterns_own_digit():
    """``_has_digit`` answers as a search for ``\\d`` does, for every character alone and beside others."""
    import re
    import sys

    from app.pii import _has_digit

    digit = re.compile(r"\d")
    decimal = [chr(code) for code in range(sys.maxunicode + 1) if digit.match(chr(code))]
    assert len(decimal) > 600 and set("0123456789") < set(decimal)
    for char in decimal:
        assert _has_digit(char) and _has_digit("plain " + char) and _has_digit("\u00e9 " + char + " \u65e5")
    for code in range(sys.maxunicode + 1):
        char = chr(code)
        assert _has_digit(char) == (digit.search(char) is not None), hex(code)
    for text in ("", "plain", "\u00e9\u65e5", "\u00b2 \u2160 \u00bd", "@", "x" * 5000, "\ud800"):
        assert not _has_digit(text) and digit.search(text) is None


_DETECT_FRAGMENTS = [
    "jane@contoso.com",
    "a@b.dev",
    "@",
    "\uff20",  # a full-width at sign, which no pattern takes for one
    "x@y",
    "123-45-6789",
    "\u0661\u0662\u0663-\u0664\u0665-\u0666\u0667\u0668\u0669",  # an SSN in Arabic-Indic digits
    "\uff11\uff12\uff13-\uff14\uff15-\uff16\uff17\uff18\uff19",  # and in full-width ones
    "AB 12 34 56 C",
    "4111 1111 1111 1111",
    "4111-1111-1111-1112",
    "10.0.0.1",
    "999.0.0.1",
    "(555) 010-0199",
    "+44 20 7946 0958",
    "555-0100",
    "7",
    "\u0663",
    "\u00b2",
    "[simulate:pii=Person:Jane Doe]",
    "[simulate:pii=Email:a@b.dev]",
    "[simulate:pii=Person:Agent 7]",
    "Jane Doe",
    "Agent 7",
    "plain words",
    "\u00e9t\u00e9 \u65e5\u672c",
    " ",
    "\n",
    ", ",
    "x",
]


@pytest.mark.contract("LANG-PII-ANALYZE")
def test_detect_finds_what_scanning_every_pattern_found():
    from app.pii import CATEGORIES

    subsets = [None, set(), {"Email"}, {"Person"}, {"PhoneNumber", "IPAddress"}, set(CATEGORIES)]
    texts = ["", *_DETECT_FRAGMENTS, " ".join(_DETECT_FRAGMENTS), "".join(_DETECT_FRAGMENTS)]
    texts += [first + " " + second for first in _DETECT_FRAGMENTS for second in _DETECT_FRAGMENTS]
    for text in texts:
        for categories in subsets:
            for triggers in (True, False):
                assert detect(text, categories, simulation_triggers=triggers) == _detect_scanning_every_pattern(
                    text, categories, simulation_triggers=triggers
                ), (text, categories, triggers)
    # Each kind is found on its own, so a detector wrongly skipped would show.
    assert [entity.category for entity in detect("jane@contoso.com")] == ["Email"]
    assert [entity.category for entity in detect("call 555-0100")] == ["PhoneNumber"]
    assert [entity.category for entity in detect("\u0661\u0662\u0663-\u0664\u0665-\u0666\u0667\u0668\u0669")] == [
        "USSocialSecurityNumber"
    ]
    assert detect("no at sign, no digit: jane (at) contoso") == []


@pytest.mark.contract("LANG-PII-ANALYZE")
@given(
    st.lists(st.one_of(st.sampled_from(_DETECT_FRAGMENTS), st.text(max_size=6)), max_size=8).map("".join),
    st.sampled_from([None, {"Email"}, {"CreditCardNumber", "Person"}]),
    st.booleans(),
)
def test_detect_matches_the_full_scan_for_random_texts(text, categories, triggers):
    assert detect(text, categories, simulation_triggers=triggers) == _detect_scanning_every_pattern(
        text, categories, simulation_triggers=triggers
    )


@pytest.mark.parametrize("index_type", ["TextElements_v8", "UnicodeCodePoint", "Utf16CodeUnit"])
def test_a_trigger_value_is_found_only_as_whole_text_elements(client, index_type):
    # A lone combining mark was found inside "é": an entity of no text elements, at every mark in the document.
    text = (
        "e\u0301 x [simulate:pii=Person:\u0301] Zoe\u0301 [simulate:pii=Person:Zoe] Zoe [simulate:pii=Person:e\u0301]"
    )
    entities = _entities(client, text, stringIndexType=index_type)
    # The "é" of "Zoé" is one; the "Zoe" in it is not. The values inside the triggers are found too.
    assert [entity["text"] for entity in entities] == ["e\u0301", "e\u0301", "Zoe", "Zoe", "e\u0301"]
    assert all(entity["length"] >= 1 for entity in entities)
    assert [entity["offset"] for entity in entities][:1] == [0]


def test_trigger_occurrences_stay_on_element_boundaries_of_flags_and_line_ends():
    flag = "\U0001f1ec\U0001f1e7"
    found = detect(f"{flag} \U0001f1ec x [simulate:pii=Person:\U0001f1ec] a\r\n [simulate:pii=Person:\n]")
    # Half a flag and half a CR LF are not found; the lone regional indicator is, and so is the trigger's own.
    assert [(entity.text, entity.offset) for entity in found] == [("\U0001f1ec", 3), ("\U0001f1ec", 28)]


def test_repeated_triggers_and_a_long_run_of_marks_are_read_in_the_time_of_the_text():
    import time

    # 200 triggers each found 80,000 marks: 16 million candidates, 21 s and a 15 MB reply.
    text = "[simulate:pii=Person:\u0301]" * 200 + "a" + "\u0301" * 80_000
    started = time.perf_counter()
    assert detect(text) == []
    assert time.perf_counter() - started < 1

    same = "[simulate:pii=Person:ab]" * 200 + " ab" * 1000
    found = detect(same)
    assert len(found) == 1200 and len({entity.offset for entity in found}) == 1200
