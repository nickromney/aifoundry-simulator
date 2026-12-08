# Dependency exposure assessment: 2026-12-07

**Status: no known advisories in either lock after the updates below.** This
covers the Python lock and, for the first time, the Terraform provider's Go
modules. It follows the
[2026-10-29 assessment](dependency-exposure-assessment-2026-10-29.md), which
predates `httptools`, `uvloop` and the Go provider.

## Revision and tools

- Base revision: `6ca7998829938e69d5e77b96def80e47c8e24aae`, plus the updates
  listed here.
- Python: CPython 3.13.18, uv 0.13.7, pip-audit 2.10.1 against OSV on
  2026-12-07.
- Go: govulncheck against the Go vulnerability database on 2026-12-07, for
  darwin/arm64.
- Every version chosen had been public for at least seven days. uv enforces
  that for Python; for Go it was checked by hand from module timestamps.

## Findings

| Lock | Before | After |
| --- | --- | --- |
| `uv.lock` | No known vulnerabilities | No known vulnerabilities |
| `terraform-provider-foundrysim/go.mod` | 10 reachable, 13 not called | No vulnerabilities found |

The ten reachable Go findings:

| Advisory | Module | Was | Fixed in | Now |
| --- | --- | --- | --- | --- |
| GO-2026-6859 | Go standard library (`net/http`) | 1.27.3 | 1.27.4 | 1.27.4 |
| GO-2026-6603, 6611, 6612, 6617 | `golang.org/x/net` | 0.52.0 | 0.60.0 | 0.63.0 |
| GO-2026-5026 | `golang.org/x/net` | 0.52.0 | 0.57.0 | 0.63.0 |
| GO-2026-6061 | `google.golang.org/grpc` | 1.79.3 | 1.82.1 | 1.85.0 |
| GO-2026-6443 | `google.golang.org/grpc` | 1.79.3 | 1.82.2 | 1.85.0 |
| GO-2026-6348 | `google.golang.org/grpc` | 1.79.3 | 1.83.1 | 1.85.0 |
| GO-2026-5970 | `golang.org/x/text` | 0.36.0 | 0.39.0 | 0.44.0 |

"Reachable" is govulncheck's call-graph result, not a demonstrated exploit.
Most are HTTP/2 or gRPC server faults, and this provider is a local plugin
process that Terraform starts.

## Resolved Python packages

The lock holds 36 third-party packages, all from PyPI. pip-audit checked 35;
`colorama` is Windows-only and was excluded by its marker on this host.

| Scope | Locked packages |
| --- | --- |
| Runtime (24) | `annotated-doc==0.0.7`, `annotated-types==0.8.0`, `anyio==4.16.0`, `certifi==2026.11.20`, `cffi==2.1.1`, `click==8.5.1`, `colorama==0.4.6` (Windows only), `cryptography==50.0.2`, `fastapi==0.165.0`, `h11==0.16.0`, `httpcore==1.0.9`, `httptools==0.9.0`, `httpx==0.29.0`, `idna==3.20`, `opentelemetry-api==1.45.2`, `pycparser==3.12`, `pydantic==2.14.4`, `pydantic-core==2.50.5`, `pyjwt==2.15.1`, `starlette==1.10.0`, `typing-extensions==4.16.0`, `typing-inspection==0.4.5`, `uvicorn==0.55.0`, `uvloop==0.23.0` (not Windows) |
| Development only (12) | `coverage==7.18.0`, `iniconfig==2.3.1`, `packaging==26.4`, `pathspec==1.1.1`, `pluggy==1.7.0`, `pygments==2.21.0`, `pytest==9.2.0`, `pytest-cov==7.1.0`, `pyyaml==6.0.4`, `ruff==0.17.6`, `ty==1.0.0`, `yamllint==1.38.0` |

## Updates

Each package was updated alone, with lint and all 490 tests run after it. None
failed or was rolled back.

| Package | From | To | Note |
| --- | --- | --- | --- |
| `fastapi` | 0.139.0 | 0.165.0 | Adds `opentelemetry-api`. Breaking changes concern forms, parameter models and `root_path`; the app uses none |
| `starlette` | 1.3.1 | 1.10.0 | `TestClient` now streams bodies |
| `uvicorn` | 0.51.0 | 0.55.0 | |
| `pydantic` (and core) | 2.13.4 | 2.14.4 | Release notes list four security fixes; OSV did not flag the old version |
| `httpx` | 0.28.1 | 0.29.0 | |
| `anyio` | 4.15.1 | 4.16.0 | |
| `certifi` | 2026.10.19 | 2026.11.20 | |
| `click` | 8.4.2 | 8.5.1 | |
| `ruff` | 0.15.21 | 0.17.6 | No new lint findings |
| `pytest`, `coverage` | 9.1.1, 7.15.0 | 9.2.0, 7.18.0 | |

Also updated: `annotated-doc`, `annotated-types`, `idna`, `iniconfig`,
`packaging`, `pluggy`, `pygments`, `pyyaml` and `typing-inspection`.

FastAPI's OpenTelemetry exporters are opt-in since 0.143.0, and this app does
not enable them. Request latency before and after was within noise: p50 over
three alternating runs was 112–118 µs and 116–120 µs for health, and
246–269 µs and 245–250 µs for a streamed chat completion.

Other indirect Go modules have newer versions but no known advisory, so they
keep the versions HashiCorp's plugin libraries select.

## Addendum: 2026-12-08

The assessment above was made on `6ca7998`. Before it merged, `main` gained
the `openai` SDK as a development dependency
([#26](https://github.com/nickromney/aifoundry-simulator/pull/26)), so these
updates were rebased onto `282198a`. The lock then holds 43 third-party
packages: the 36 above, unchanged, plus seven that are development only:
`openai==3.61.0`, `httpx2==2.17.0`, `httpcore2==2.17.0`,
`httpx2-jsfetch==1.0`, `jiter==0.19.0`, `sniffio==1.3.1` and
`truststore==0.10.5`.

Both commands were run again on the rebased locks on 2026-12-08. pip-audit
reported no known vulnerabilities and govulncheck found none. Lint and all 579
tests pass. The per-package update runs and the latency comparison above were
not repeated.

## Not covered

- Container contents: OS packages in the `dhi.io/python` images, and the
  `uv:0.11.28` build image.
- The `hatchling` build backend, which `uv.lock` does not resolve.
- Windows and Linux call graphs for the Go provider.

## Commands

```text
uv export --frozen --all-extras --no-emit-project --no-annotate --no-header > requirements.txt
uvx pip-audit -r requirements.txt --no-deps --disable-pip -s osv
cd terraform-provider-foundrysim && govulncheck ./...
```
