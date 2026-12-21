from common import *

c = client()
for v in ["2024-10-21", "2024-1٠-21", "2024-10-2١-preview", "2024-99-99", "２０２４-10-21"]:
    r = c.post(
        "/openai/deployments/gpt-demo/chat/completions",
        params={"api-version": v},
        headers=API_HEADERS,
        json=chat_body("hi"),
    )
    r2 = c.get("/contentsafety/text/blocklists", params={"api-version": v}, headers=API_HEADERS)
    print(repr(v), "chat ->", r.status_code, "| content safety ->", r2.status_code)
