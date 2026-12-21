# Probes for the invariant audit of 20 December 2026

The scripts behind [the audit](../INVARIANT-AUDIT-2026-12-20.md), kept as
they were run: one-off code, not tests. A finding that has been fixed has an
ordinary test in `tests/`, and its probe then prints `holds` or the fixed
status instead of the counterexample.

Run each from the repository root:

```bash
uv run python docs/invariants-2026-12-20/core/surface.py
```

`core/z3proof.py` needs Z3, which the project does not depend on:

```bash
uv run --with z3-solver python docs/invariants-2026-12-20/core/z3proof.py
```

`filters/t4.py` and `filters/t5.py` judge answers with `jsonschema`, which
the dev dependencies carry.

| Folder | Covers | Audit rows |
| --- | --- | --- |
| `core/pure.py` | JSON body, `parse_limit`, embeddings, sparse scan, `PromptSize`, stop sequences | 2, 12, 15, 30 |
| `core/stateful.py` | rate limiter model check, config values, request log, fault rules, paging, stores, cache | 13, 23 to 26, 29 |
| `core/surface.py` | the same over HTTP, and the management round trip | 2, 12 to 15, 22 to 28 |
| `core/more.py` | output filter on Responses; reruns of rows 1, 3, 4, 6, 7 | 1, 3 to 7 |
| `core/routing_spot.py` | reruns of three routing rows | 31 to 33 |
| `core/z3proof.py` | the rate limiter's arithmetic | proofs |
| `filters/` | PII (`t1` to `t3`, `t14`), schemas (`t4`, `t5`, `t9` to `t11`), tools (`t6`), content safety and blocklists (`t7`, `t8`, `t12`, `t13`) | 1, 3, 4, 6 to 11, 16 to 21 |
| `auth/` | routes without a credential (`a1`), tokens and JWKS (`a2`, `a3`, `a3b`), headers (`a4`), HTTP client (`a5`), CLI (`a6`), refusals and model rules (`a7`, `a11`), bodies (`a8`), reset and route order (`a9`), routing (`a10`), API versions (`a12`) | 31 to 40 |

`filters/h.py` and `auth/common.py` are the helpers the others import.
`auth/a8_bodies.py` sends about 280,000 requests and takes several minutes.
`filters/t3.py` and `filters/t5.py` are the slow and large cases of rows 11
and 6; they take tens of seconds and build replies of many megabytes.
