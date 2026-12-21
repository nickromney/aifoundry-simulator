from h import *
from t9 import nest
import traceback

c2 = TestClient(client().app, raise_server_exceptions=True)
raw = (
    '{"model":"gpt-demo","input":"x","text":{"format":{"type":"json_schema","name":"s","strict":true,"schema":%s}}}'
    % nest(1500, "properties")
)
print("bytes", len(raw))
for path in ("/openai/v1/responses", "/api/projects/demo/openai/v1/responses"):
    try:
        r = c2.post(path, headers=H, content=raw)
        print(path, r.status_code, r.text[:150])
    except BaseException as e:
        tb = traceback.extract_tb(e.__traceback__)
        print(
            path,
            "RAISED",
            type(e).__name__,
            str(e)[:60],
            "| last app frames:",
            [(f.filename.split("/")[-1], f.lineno, f.name) for f in tb if "/app/" in f.filename][-3:],
        )
