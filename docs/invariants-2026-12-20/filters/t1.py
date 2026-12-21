from h import *
import time

c = client()
# 1 JSON validity after characterMask
for doc in [
    '{"content":"hello\\njane@contoso.com"}',
    '{"content":"tab\\tuser@example.com"}',
    '{"c":"a\\nb [simulate:pii=Person:nb]"}',
]:
    json.loads(doc)
    r = pii(c, doc).json()["results"]["documents"][0]
    red = r["redactedText"]
    try:
        json.loads(red)
        ok = True
    except Exception as e:
        ok = repr(e)
    print("IN ", doc)
    print(
        "OUT", red, "| valid JSON:", ok, "| entities:", [(e["text"], e["offset"], e["length"]) for e in r["entities"]]
    )
# 2 zero-length wire entities in TextElements
for sit in ["TextElements_v8", "UnicodeCodePoint", "Utf16CodeUnit"]:
    r = pii(c, "e\u0301 x [simulate:pii=Person:\u0301]", stringIndexType=sit)
    print(
        sit,
        r.status_code,
        [(e["text"], e["offset"], e["length"]) for e in r.json()["results"]["documents"][0]["entities"]],
    )
r = pii(c, "a@b.co\u0301 z", stringIndexType="TextElements_v8")
print(r.json()["results"]["documents"][0])
# doc claim: other category -> 400
r = pii(c, "a@b.co", piiCategories=["Address"])
print(
    "unknown category:",
    r.status_code,
    r.json()["results"]["documents"][0]["entities"] if r.status_code == 200 else r.text,
)
