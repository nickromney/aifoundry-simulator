from h import *
import time, json, re, asyncio

c = client()
V = conftest.CS_VERSION
# (a) TOCTOU: blocklist deleted while removeBlocklistItems body is still arriving
app = c.app
state = app.state.foundry
c.patch(f"/contentsafety/text/blocklists/racy?{V}", headers=H, json={})


async def drive(path, body, during):
    sent = []
    step = [0]

    async def receive():
        step[0] += 1
        if step[0] == 1:
            return {"type": "http.request", "body": body[:5], "more_body": True}
        if step[0] == 2:
            during()
            return {"type": "http.request", "body": body[5:], "more_body": False}
        await asyncio.sleep(3600)

    async def send(m):
        sent.append(m)

    scope = {
        "type": "http",
        "asgi": {"version": "3.0"},
        "http_version": "1.1",
        "method": "POST",
        "scheme": "http",
        "path": path,
        "raw_path": path.encode(),
        "query_string": V.encode(),
        "headers": [(b"api-key", conftest.API_KEY.encode()), (b"content-type", b"application/json"), (b"host", b"t")],
        "server": ("t", 80),
        "client": ("c", 1),
        "root_path": "",
        "state": {},
    }
    try:
        await app(scope, receive, send)
    except Exception as e:
        return "RAISED out of the ASGI app: " + repr(e), sent
    return "returned", sent


def delete():
    r = c.delete(f"/contentsafety/text/blocklists/racy?{V}", headers=H)
    print("  concurrent DELETE ->", r.status_code)


with c:  # run lifespan if any
    res, sent = asyncio.run(
        drive("/contentsafety/text/blocklists/racy:removeBlocklistItems", b'{"blocklistItemIds":["x"]}', delete)
    )
print("(a) remove race:", res, [(m.get("status"), m.get("body", b"")[:120]) for m in sent])
c.patch(f"/contentsafety/text/blocklists/racy?{V}", headers=H, json={})
res, sent = asyncio.run(
    drive("/contentsafety/text/blocklists/racy:addOrUpdateBlocklistItems", b'{"blocklistItems":[{"text":"x"}]}', delete)
)
print("(a) add race   :", res, [(m.get("status"), m.get("body", b"")[:120]) for m in sent])
# (f) long-s through HTTP
for dep in ("gpt-nofilter", "gpt-demo"):
    for p in ("[\u017fimulate:output-hate=6] hi", "[simulate:output-hate=6] hi"):
        r = c.post(
            f"/openai/deployments/{dep}/chat/completions?api-version=2024-10-21",
            headers=H,
            json={"messages": [{"role": "user", "content": p}]},
        )
        j = r.json()
        ch = j.get("choices", [{}])[0]
        content = (ch.get("message") or {}).get("content")
        a = c.post(conftest.ANALYZE_PATH, headers=H, json={"text": p}).json()["categoriesAnalysis"][0]
        b = (
            c.post(conftest.ANALYZE_PATH, headers=H, json={"text": content}).json()["categoriesAnalysis"][0]
            if content
            else None
        )
        print(
            "(f)",
            dep,
            ascii(p),
            "->",
            r.status_code,
            "finish",
            ch.get("finish_reason"),
            "content",
            ascii(content),
            "| analyze(prompt)",
            a,
            "| analyze(completion)",
            b,
        )
