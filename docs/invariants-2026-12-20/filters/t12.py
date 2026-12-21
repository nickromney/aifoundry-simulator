from h import *
import copy, itertools, collections
from hypothesis import given, settings, strategies as st, HealthCheck

c = client()
V = conftest.CS_VERSION
c.patch(f"/contentsafety/text/blocklists/fz?{V}", headers=H, json={})
JSONV = st.recursive(
    st.none()
    | st.booleans()
    | st.integers(-(2**70), 2**70)
    | st.floats(allow_nan=False, allow_infinity=False)
    | st.text(max_size=8)
    | st.sampled_from(
        [
            "",
            "*",
            "**",
            "Email",
            "TextElements_v8",
            "characterMask",
            "entityMask",
            "latest",
            "Hate",
            "fz",
            "demo-blocklist",
            "\U0001f600",
            "a@b.co [simulate:pii=Person:\u0301]\u0301",
            "(",
            "[simulate:hate=7]",
        ]
    ),
    lambda ch: (
        st.lists(ch, max_size=3)
        | st.dictionaries(
            st.sampled_from(
                [
                    "text",
                    "id",
                    "kind",
                    "policyKind",
                    "isDefault",
                    "redactionCharacter",
                    "entityTypes",
                    "blocklistItemId",
                    "isRegex",
                    "description",
                    "language",
                    "documents",
                ]
            ),
            ch,
            max_size=4,
        )
    ),
    max_leaves=6,
)
bases = {
    ("POST", LANG): {
        "kind": "PiiEntityRecognition",
        "parameters": {
            "modelVersion": "latest",
            "piiCategories": ["Email"],
            "excludePiiCategories": ["Person"],
            "stringIndexType": "Utf16CodeUnit",
            "redactionPolicies": [
                {"policyKind": "entityMask", "isDefault": True, "redactionCharacter": "*", "entityTypes": ["Email"]}
            ],
        },
        "analysisInput": {"documents": [{"id": "1", "text": "a@b.co 😀", "language": "en"}]},
    },
    ("POST", conftest.ANALYZE_PATH): {
        "text": "x",
        "categories": ["Hate"],
        "outputType": "FourSeverityLevels",
        "blocklistNames": ["fz"],
        "haltOnBlocklistHit": False,
    },
    ("POST", conftest.SHIELD_PATH): {"userPrompt": "x", "documents": ["y"]},
    ("POST", f"/contentsafety/text:detectProtectedMaterial?{V}"): {"text": "x"},
    ("POST", f"/contentsafety/text/blocklists/fz:addOrUpdateBlocklistItems?{V}"): {
        "blocklistItems": [{"text": "t", "blocklistItemId": "i", "isRegex": True, "description": "d"}]
    },
    ("POST", f"/contentsafety/text/blocklists/fz:removeBlocklistItems?{V}"): {"blocklistItemIds": ["i"]},
    ("PATCH", f"/contentsafety/text/blocklists/fz?{V}"): {"description": "d"},
}


def paths(node, prefix=()):
    yield prefix
    if isinstance(node, dict):
        for k, v in node.items():
            yield from paths(v, prefix + (k,))
    elif isinstance(node, list):
        for i, v in enumerate(node):
            yield from paths(v, prefix + (i,))


def put(root, path, value):
    if not path:
        return value
    root = copy.deepcopy(root)
    node = root
    for p in path[:-1]:
        node = node[p]
    node[path[-1]] = value
    return root


count = collections.Counter()
bad = []


@settings(max_examples=6000, deadline=None, suppress_health_check=list(HealthCheck))
@given(st.data())
def fuzz(data):
    (method, url), base = data.draw(st.sampled_from(list(bases.items())))
    path = data.draw(st.sampled_from(list(paths(base))))
    body = put(base, path, data.draw(JSONV))
    r = c.request(method, url, headers=H, json=body)
    count[r.status_code] += 1
    if r.status_code >= 500:
        bad.append((method, url, body))
        raise AssertionError((method, url, body, r.text[:200]))
    if url == LANG and r.status_code == 200:
        r.json()


try:
    fuzz()
except AssertionError as e:
    print("500 FOUND", e)
print("statuses", dict(count))
# query-string fuzz for paging
c.post(
    f"/contentsafety/text/blocklists/fz:addOrUpdateBlocklistItems?{V}",
    headers=H,
    json={"blocklistItems": [{"text": f"t{i}", "blocklistItemId": f"i{i}"} for i in range(7)]},
)
allitems = [
    i["blocklistItemId"]
    for i in c.get(f"/contentsafety/text/blocklists/fz/blocklistItems?{V}", headers=H).json()["value"]
]
n = 0
for skip in [None, 0, 1, 3, 7, 8, 2**31 - 1]:
    for top in [None, 0, 1, 4, 7, 9, 2**31 - 1]:
        for mps in [None, 1, 2, 3, 7, 100]:
            q = "&".join(f"{k}={v}" for k, v in (("skip", skip), ("top", top), ("maxpagesize", mps)) if v is not None)
            url = f"/contentsafety/text/blocklists/fz/blocklistItems?{V}&{q}"
            got = []
            hops = 0
            while url:
                r = c.get(url, headers=H)
                assert r.status_code == 200, (url, r.text)
                j = r.json()
                got += [i["blocklistItemId"] for i in j["value"]]
                assert mps is None or len(j["value"]) <= mps
                nxt = j.get("nextLink")
                assert nxt is None or j["value"], "empty page with nextLink"
                url = nxt.split("://", 1)[1].split("/", 1)[1].join(["/", ""]) if nxt else None
                hops += 1
                assert hops < 50
            want = allitems[(skip or 0) :][:top]
            assert got == want, (skip, top, mps, got, want)
            n += 1
print("paging: pages concatenate to items[skip:][:top] for", n, "combinations")
for q in [
    "top=-1",
    "top=1.0",
    "top=%C2%B2",
    "skip=99999999999999999999",
    "maxpagesize=0",
    "top=",
    "top=1&top=2",
    "top=+1",
    "top=0x1",
    "skip=" + "9" * 5000,
    "top=" + "0" * 5000 + "1",
]:
    r = c.get(f"/contentsafety/text/blocklists/fz/blocklistItems?{V}&{q}", headers=H)
    print("  paging", q[:30], "->", r.status_code, len(r.json().get("value", [])) if r.status_code == 200 else "")
