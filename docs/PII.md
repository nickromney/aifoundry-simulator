# PII detection (Azure AI Language)

The simulator serves the Azure AI Language `analyze-text` call for
`PiiEntityRecognition`, so an APIM policy can find, redact or refuse
personal data in a request without a cloud Language resource. The
apim-simulator `core-pii` policy fragment calls this endpoint with
`send-request` and swaps the request body for `redactedText`.

Microsoft reference:
[Redact PII in text](https://learn.microsoft.com/en-us/azure/ai-services/language-service/personally-identifiable-information/how-to/redact-text-pii)
and [Language data limits](https://learn.microsoft.com/en-us/azure/ai-services/language-service/concepts/data-limits).

## Try it

Start the simulator with `make up`, then send a JSON chat body as the
document text:

```bash
curl -s "http://localhost:8020/language/:analyze-text?api-version=2026-05-01" \
  -H "Ocp-Apim-Subscription-Key: local-foundry-key-alpha" \
  -H "content-type: application/json" \
  -d '{
    "kind": "PiiEntityRecognition",
    "parameters": {"modelVersion": "latest"},
    "analysisInput": {"documents": [{"id": "1", "language": "en",
      "text": "{\"messages\":[{\"role\":\"user\",\"content\":\"Mail jane@contoso.com [simulate:pii=Person:Jane Doe]\"}]}"}]}
  }' | jq .
```

The response lists each entity with its `offset` and `length` in the original
text (code points here; see [Offsets](#offsets-and-stringindextype)), and `redactedText` is the same length as the input
with only entity characters replaced by `*`, so it is still valid JSON:

```json
{
  "kind": "PiiEntityRecognitionResults",
  "results": {
    "documents": [
      {
        "id": "1",
        "redactedText": "{\"messages\":[{\"role\":\"user\",\"content\":\"Mail **************** [simulate:pii=Person:********]\"}]}",
        "entities": [
          {
            "text": "jane@contoso.com",
            "category": "Email",
            "offset": 44,
            "length": 16,
            "confidenceScore": 0.8
          },
          {
            "text": "Jane Doe",
            "category": "Person",
            "offset": 82,
            "length": 8,
            "confidenceScore": 1.0
          }
        ],
        "warnings": []
      }
    ],
    "errors": [],
    "modelVersion": "2026-05-01"
  }
}
```

## Request

| Part | Accepted |
| --- | --- |
| Path | `POST /language/:analyze-text` |
| `api-version` | `2026-05-01`, `2025-11-15-preview` or `2025-11-01`; missing → 400 `MissingApiVersionParameter` (the simulator's own; not recorded), other values → 400 `InvalidApiVersionParameter` |
| Auth | `Ocp-Apim-Subscription-Key`, `api-key` or `Authorization: Bearer`, checked against `auth.api_keys`; failure → 401 |
| `kind` | `PiiEntityRecognition` only; other kinds → 400 |
| `parameters.modelVersion` | `latest` (default) or `2026-05-01` |
| `parameters.piiCategories` | optional list of the categories below (case-insensitive); absent means all |
| `parameters.excludePiiCategories` | optional list of the categories below (case-insensitive), removed from whatever `piiCategories` selects; an exclusion wins over an inclusion. As live does, an unknown name in either list is ignored |
| `parameters.stringIndexType` | `TextElements_v8` (default), `UnicodeCodePoint` or `Utf16CodeUnit`; any other value → 400, the singular `TextElement_v8` included, as live answered it. See [Offsets](#offsets-and-stringindextype) |
| `parameters.redactionPolicies` | optional object, or list of objects, with `policyKind` `characterMask` (default), `entityMask` or `noMask`, `redactionCharacter` (default `*`) and optional `entityTypes` to scope a policy |
| `analysisInput.documents` | 1–5 documents, each with a unique string `id`, string `text` and optional `language` |

Redaction policies:

- `characterMask` replaces each entity character with `redactionCharacter`
  (one of `! # $ % & * + - = ? @ ^ _ ~`). Length and offsets are unchanged.
- `entityMask` replaces each entity with `[CATEGORY_N]`, for example
  `[EMAIL_1]`; the same text gets the same number.
- `noMask` returns entities and omits `redactedText`.
- `syntheticReplacement` replaces each entity with a stand-in of its own kind,
  such as `sam.johnson@example.com` for an email address. The stand-ins are a
  small fixed set of reserved values (documentation domains and address ranges,
  test card numbers). The entity's text picks one, so the same value is always
  replaced the same way; Azure picks at random.

`redactionPolicies` and `excludePiiCategories` are not in Microsoft's
[2025-11-01 reference](https://learn.microsoft.com/en-us/rest/api/language/analyze-text/analyze-text/analyze-text?view=rest-language-analyze-text-2025-11-01).
With that version each is a 400 here, so that a caller is not given a different
redaction from the one it asked for. What Azure does with them was not recorded.

## Detection

Detection is deterministic and labelled `adapted` in the contract matrix:

| Category | How it is found |
| --- | --- |
| `Email` | address regex |
| `PhoneNumber` | US (`+1 555-010-0199`, `(555) 010-0199`, `555-010-0199`) and UK (`+44 20 7946 0958`, `020 7946 0958`) formats |
| `CreditCardNumber` | 13–19 digits, optional space or dash separators, Luhn-checked |
| `USSocialSecurityNumber` | `NNN-NN-NNNN`, excluding never-issued areas (000, 666, 9xx), group 00 and serial 0000 |
| `UKNationalInsuranceNumber` | two prefix letters (HMRC's excluded letters and prefixes rejected), six digits, suffix A–D; spaces optional |
| `IPAddress` | IPv4 with every octet 0–255 |
| `Person` | simulation trigger only (below) |

Where matches overlap, the earliest wins, then the longest.

### Simulation trigger

A name cannot be found by regex, so force it:

```text
[simulate:pii=Person:Jane Doe]
```

Every occurrence of `Jane Doe` in the document, including the one inside
the trigger, becomes a `Person` entity with confidence 1.0. The same form
works for any supported category, for example
`[simulate:pii=Email:not-an-address]`. The value cannot contain `]`, `"` or
`\`. Triggers follow the resource-wide `content_safety.simulation_triggers`
switch; when it is `false`, no trigger entities are produced.

### Offsets and `stringIndexType`

Entities are found and redacted over Python string indices (Unicode code
points). The `offset` and `length` on the wire are converted from those at the
edge, per `parameters.stringIndexType`:

| Value | Wire offsets and lengths |
| --- | --- |
| `UnicodeCodePoint` | code points, as found |
| `Utf16CodeUnit` | UTF-16 code units: an astral character such as an emoji counts 2, so `"😀 a@example.com"` gives the email offset 3, not 2 |
| `TextElements_v8` (the default) | text elements (grapheme clusters), closely but not exactly |

`TextElements_v8` counts what a reader sees as one character. The simulator ships
no segmentation library. It joins combining marks, skin tones, emoji joined by a
zero-width joiner, flags and CR LF, and matches the live offsets recorded on 15
December 2026 for an emoji, a combining mark, a joined emoji and a flag. Korean
jamo and Indic conjuncts are not joined, so offsets after them can be later than
Azure's. Send `UnicodeCodePoint` or `Utf16CodeUnit` when the unit matters; those
are exact. Redaction is unaffected by the choice: `redactedText` is built from
the code-point spans, and `characterMask` writes one mask character per code
point. The 5,120-element size limit is counted in text elements.

### Exclusions

`excludePiiCategories` is applied to the candidate entities before overlaps are
resolved and before redaction. An excluded category is neither reported nor
masked, and it does not hide an overlapping entity of another category (with
`Person` excluded, the email inside a `Person` trigger is reported as `Email`).
Excluding every category yields no entities and an unchanged `redactedText`.

## Limits and errors

- A document longer than 5,120 characters is not analysed. It appears in
  `results.errors` as
  `{"id": "1", "error": {"code": "InvalidArgument", "message": "Invalid document in request.", "innererror": {"code": "InvalidDocument", "message": "A document within the request was too large to be processed. Limit document size to: 5120 text elements."}}}`,
  and other documents in the request are still processed. An empty
  document gets the same shape with `Document text is empty.`
- More than 5 documents → 400 with `innererror.code`
  `InvalidDocumentBatch`.
- Request validation errors use
  `{"error": {"code": "InvalidRequest", "message": ..., "innererror": {"code": ..., "message": ...}}}`.

A gateway that reads `results.documents[0]` must handle the oversized case:
the document is in `results.errors` and `results.documents` is empty.

## Differences from Azure

- `TextElements_v8`, the default `stringIndexType`, does not join Korean jamo or
  Indic conjuncts. See [Offsets](#offsets-and-stringindextype).
- Azure's sample responses sometimes report IP addresses as category `IP`;
  the simulator always returns `IPAddress`, the `piiCategories` name.
- Unsupported `api-version` values return 400 here; Azure returns 404.
- The inner-error message text for oversized documents and batch limits is
  modelled on the Text Analytics service; the current Microsoft pages name
  the codes but do not quote the messages.
- Only the categories above are detected. Requesting any other Azure
  category returns 400 rather than an empty result, so a policy cannot
  silently believe it is checking something it is not.
- `domain` and `loggingOptOut` are ignored if sent.
