# Dependency exposure assessment: 2026-12-14

**Status: the Python lock has no known advisories and 11 fewer runtime
packages. The Go provider had four reachable advisories; moving to Go 1.27.5
cleared three, and one in `golang.org/x/net` waits for a release that is not
yet seven days old.** It follows the
[2026-12-07 assessment](dependency-exposure-assessment-2026-12-07.md) and, for
the first time, covers the container image.

## Revision and tools

- Revision: `4915ec5a2c1130b4991c0cf14dba9a4ddf6be9da`.
- Python: CPython 3.13.18, uv 0.13.7, pip-audit 2.10.1 against OSV on
  2026-12-14.
- Go: govulncheck 1.11.0 against the Go vulnerability database as updated on
  2026-12-11, for darwin/arm64, with Go 1.27.4 before the update below and
  1.27.5 after it.
- Image: Trivy 0.76.2 on `aifoundry-simulator:latest`, built on 2026-12-14
  from `dhi.io/python:3.13-debian13` (Debian 13.8), through `make scan`.
- No Python package version changed since the last assessment. Packages were
  only removed, and two were moved between groups.

## Findings

| Target | Result |
| --- | --- |
| `uv.lock` | No known vulnerabilities |
| `terraform-provider-foundrysim/go.mod`, before | 4 reachable, 2 imported and not called |
| `terraform-provider-foundrysim/go.mod`, after | 1 reachable, 1 imported and not called |
| Image, Python packages | No findings |
| Image, Debian packages | 85 findings, none with a fix available: 16 high, 42 medium, 21 low, 6 unrated |

The four reachable Go findings:

| Advisory | Package | Fixed in | Now |
| --- | --- | --- | --- |
| GO-2026-7052 | `net/http` (HTTP/2) and `golang.org/x/net` 0.63.0 | Go 1.27.5 and `x/net` 0.64.0 | Not called; still in `x/net` |
| GO-2026-7051 | `net/http` and `golang.org/x/net` 0.63.0 | Go 1.27.5 and `x/net` 0.64.0 | Reachable in `x/net` (`idna`) |
| GO-2026-7049 | `net/http` | Go 1.27.5 | Fixed |
| GO-2026-7038 | `encoding/json` | Go 1.27.5 | Fixed |

GO-2026-7039 (`mime/multipart`) and GO-2026-7037 (`net/http`) were in packages
the provider imports, in code it does not call. Go 1.27.5 fixed both.

"Reachable" is govulncheck's call-graph result, not a demonstrated exploit.
The paths run through the provider's HTTP client, which talks to the
simulator's management API, and through the plugin server that Terraform
starts locally.

Go 1.27.5 was published on 2026-12-04, more than seven days ago, so the `go`
line in `go.mod` now names it. `go vet` and the provider's tests pass on it.
Two advisories have a second copy in `golang.org/x/net` 0.63.0, an indirect
dependency. Its fix, 0.64.0, was published on 2026-12-08 at 21:49 UTC and
passes the seven-day rule a day after this assessment, so it is left for the
next update.

`make scan` fails on a high or critical finding only when a fix exists, so the
Debian findings pass it. They are in the base image, and a rebuild picks up
Docker's fixes as they are published.

## Resolved Python packages

The lock holds 51 third-party packages, all from PyPI. pip-audit read them
from the export below; `colorama` is Windows-only and its marker excludes it
on this host.

| Scope | Locked packages |
| --- | --- |
| Runtime (13) | `anyio==4.16.0`, `cffi==2.1.1`, `click==8.5.1`, `cryptography==50.0.2`, `h11==0.16.0`, `httptools==0.9.0`, `idna==3.20`, `pycparser==3.12`, `pyjwt==2.15.1`, `starlette==1.10.0`, `typing-extensions==4.16.0`, `uvicorn==0.55.0`, `uvloop==0.23.0` (not Windows) |
| Development only, `dev` extra (27) | `annotated-types==0.8.0`, `certifi==2026.11.20`, `colorama==0.4.6` (Windows only), `coverage==7.18.0`, `httpcore==1.0.9`, `httpcore2==2.17.0`, `httpx==0.29.0`, `httpx2==2.17.0`, `httpx2-jsfetch==1.0`, `iniconfig==2.3.1`, `jiter==0.19.0`, `openai==3.61.0`, `packaging==26.4`, `pathspec==1.1.1`, `pluggy==1.7.0`, `pydantic==2.14.4`, `pydantic-core==2.50.5`, `pygments==2.21.0`, `pytest==9.2.0`, `pytest-cov==7.1.0`, `pyyaml==6.0.4`, `ruff==0.17.6`, `sniffio==1.3.1`, `truststore==0.10.5`, `ty==1.0.0`, `typing-inspection==0.4.5`, `yamllint==1.38.0` |
| Mutation testing only, `mutation` extra (11) | `libcst==1.9.0`, `linkify-it-py==2.2.0`, `markdown-it-py==4.3.0`, `mdit-py-plugins==0.7.0`, `mdurl==0.1.2`, `mutmut==3.10.0`, `platformdirs==4.14.9`, `pyyaml-ft==8.0.0`, `rich==15.0.0`, `setproctitle==1.3.8`, `textual==8.2.8` |

The image holds the 13 runtime packages and no others; Trivy's inventory of
the built image lists the same 13.

## Changes since 2026-12-07

The runtime set went from 24 packages to 13
([#37](https://github.com/nickromney/aifoundry-simulator/pull/37)).

| Change | Packages no longer in the image |
| --- | --- |
| The JWKS fetch and the `foundrysim` CLI use `app/http_client.py`, on `urllib` | `httpx`, `httpcore`, `certifi` |
| The app is served on Starlette directly | `fastapi`, `pydantic`, `pydantic-core`, `annotated-types`, `annotated-doc`, `typing-inspection`, `opentelemetry-api` |
| No runtime package depends on it now | `colorama` (Windows only) |

`httpx`, `httpcore`, `certifi`, `pydantic`, `pydantic-core`,
`annotated-types` and `typing-inspection` remain in the lock as development
dependencies: the tests and smoke scripts use `httpx`, and the `openai` SDK
brings `pydantic`. `fastapi`, `annotated-doc` and `opentelemetry-api` left the
lock.

`mutmut`, added as a development dependency after the last assessment, now
has a `mutation` extra of its own with the ten packages it brings. The
everyday `uv sync --extra dev` does not install them.

Two consequences of the runtime change:

- Outbound https from the app (the JWKS fetch) trusts the system CA store,
  where `httpx` used the `certifi` bundle. The image has one, at
  `/etc/ssl/certs/ca-certificates.crt`.
- `app/http_client.py` sends to http and https URLs only and does not follow
  redirects.

The build also changed. The Dockerfile takes uv 0.13.7 by digest, where it
took `uv:0.11.28` by tag, and runs `uv sync --locked`, which fails when
`uv.lock` does not match `pyproject.toml`. `make lint-check` runs
`uv lock --check`.

## Not covered

- The `dhi.io/python` images are referenced by tag, so a build's contents
  depend on when it ran. `make scan` reports one build.
- The `hatchling` build backend, which `uv.lock` does not resolve.
- Windows and Linux call graphs for the Go provider.
- The JWKS fetch against a live Entra endpoint.
- Request latency was not compared before and after the move to Starlette
  with the method the last assessment used.

## Commands

```text
uv export --frozen --all-extras --no-emit-project --no-annotate --no-header > requirements.txt
uvx pip-audit -r requirements.txt --no-deps --disable-pip -s osv
cd terraform-provider-foundrysim && govulncheck ./...
make scan
```
