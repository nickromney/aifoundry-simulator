from h import *
import time
from app.pii import detect, _DETECTORS, text_elements

c = client()
# trigger amplification: value = combining mark; text elements stay < 5120
for marks in (20000, 40000, 80000):
    text = "[simulate:pii=Person:\u0301]" * 200 + "a" + "\u0301" * marks
    t = time.perf_counter()
    r = pii(c, text, stringIndexType="UnicodeCodePoint")
    dt = time.perf_counter() - t
    print(
        "marks",
        marks,
        "len",
        len(text),
        "elements",
        text_elements(text)[-1],
        "status",
        r.status_code,
        "resp bytes",
        len(r.content),
        f"{dt:.2f}s",
        "entities",
        len(r.json()["results"]["documents"][0]["entities"]),
    )
# per-detector scaling on adversarial inputs (direct), sizes doubling
cases = {
    "email a@a.a.a...": lambda n: "a@" + "a." * n,
    "email aaaa@": lambda n: "a" * n + "@",
    "email @@@@": lambda n: "a@" * n,
    "cc digits": lambda n: "1" * n,
    "cc '1 '": lambda n: "1 " * n,
    "ip 1.1.1.": lambda n: "1." * n,
    "phone +44 ": lambda n: "+44 1234 " * n,
    "ssn": lambda n: "123-45-" * n,
    "ni": lambda n: "AB 12 34 " * n,
}
for name, mk in cases.items():
    ts = []
    for n in (20000, 40000, 80000):
        s = mk(n)
        t = time.perf_counter()
        detect(s, simulation_triggers=False)
        ts.append(time.perf_counter() - t)
    print(f"{name:20s}", " ".join(f"{x:.3f}" for x in ts), "ratio", f"{ts[2] / max(ts[1], 1e-9):.1f}")
