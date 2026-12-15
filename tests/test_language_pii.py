"""Azure AI Language PII entity recognition surface (``/language/:analyze-text``)."""

from __future__ import annotations

import json
from typing import Any

import pytest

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
    """2025-11-01 excludes categories, and checks policies but masks with ``*`` whatever they say, as live did."""
    text = "mail a@example.com"

    def ask(version, **options):
        path = f"/language/:analyze-text?api-version={version}"
        return client.post(path, headers=LANGUAGE_HEADERS, json=pii_body(text, **options))

    unmasked = [{"policyKind": "noMask", "isDefault": True}]
    ignored = ask("2025-11-01", redactionPolicies=unmasked).json()["results"]["documents"][0]
    assert ignored["redactedText"] == "mail *************" and "mask" not in ignored["entities"][0]
    assert ask("2025-11-01", redactionPolicies=[{"policyKind": "noMask"}]).status_code == 400
    excluded = ask("2025-11-01", excludePiiCategories=["Email"]).json()["results"]["documents"][0]
    assert excluded["redactedText"] == text
    # Not recorded on the early versions: refused by name instead of redacting something else.
    for version in ("2022-05-01", "2023-04-01"):
        assert ask(version).json()["results"]["documents"][0]["redactedText"] == "mail *************"
        for option, value in (("redactionPolicies", unmasked), ("excludePiiCategories", ["Email"])):
            refused = ask(version, **{option: value})
            assert refused.status_code == 400 and option in refused.text and version in refused.text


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
