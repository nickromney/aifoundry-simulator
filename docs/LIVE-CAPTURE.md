# Recording replies from a live Foundry resource

`tests/test_live_replies.py` holds the Responses surface to replies recorded from
a real deployment, in `tests/fixtures/live_responses.json`, and
`tests/test_live_v1_replies.py` holds chat completions, embeddings and the v1
errors to `tests/fixtures/live_v1.json`. This page says how to record them again,
and what is still unrecorded. What the first recording showed
is in [LIVE-COMPARISON-2026-12-11.md](LIVE-COMPARISON-2026-12-11.md).

A recording costs about 35 small model calls, a few US cents. It also:

- spends the deployment's whole request and token limit for about two minutes, so
  other callers get 429s;
- sends two requests with a jailbreak prompt, which show in the account's abuse
  metrics;
- leaves the responses stored by the service for its retention period.

Get the resource owner's agreement first.

## What you need

A `POST` URL that forwards the body unchanged to `/openai/v1/responses`, and a
bearer token for it. That is either the resource itself, or a gateway route that
swaps the caller's token for its own identity. Where the URL is reachable only
from a private network, run the script from a pod inside it.

## Record

`scripts/live_capture.sh` needs only `sh` and `curl`. It reads the token from
stdin, so the token is never in an argument, a pod spec or the output.

Directly:

```bash
az account get-access-token --resource "$TOKEN_RESOURCE" --query accessToken -o tsv | CAPTURE_URL="$URL" CAPTURE_MODEL="$DEPLOYMENT" CAPTURE_OUT=.run/live sh scripts/live_capture.sh
```

From a pod, with a kubeconfig of its own so the default one is not changed:

```yaml
apiVersion: v1
kind: Pod
metadata: {name: wire-capture, namespace: default}
spec:
  restartPolicy: Never
  automountServiceAccountToken: false
  securityContext: {runAsNonRoot: true, runAsUser: 100, runAsGroup: 101, fsGroup: 101, seccompProfile: {type: RuntimeDefault}}
  containers:
    - name: curl
      image: curlimages/curl:8.19.0
      command: [sleep, infinity]
      resources: {requests: {cpu: 10m, memory: 16Mi}, limits: {cpu: 200m, memory: 64Mi}}
      securityContext: {allowPrivilegeEscalation: false, readOnlyRootFilesystem: true, capabilities: {drop: [ALL]}}
      volumeMounts: [{name: tmp, mountPath: /tmp}]
  volumes: [{name: tmp, emptyDir: {medium: Memory, sizeLimit: 32Mi}}]
```

```bash
az account get-access-token --resource "$TOKEN_RESOURCE" --query accessToken -o tsv | kubectl exec -i wire-capture -- env CAPTURE_URL="$URL" CAPTURE_MODEL="$DEPLOYMENT" sh -c "$(cat scripts/live_capture.sh)"
```

```bash
mkdir -p .run && kubectl exec wire-capture -- tar cf - -C /tmp out | tar xf - -C .run
```

`CAPTURE_ONLY="low stream"` records just those. The filler for the token limit is
sized for 10,000 tokens a minute; set `CAPTURE_FILLER` higher for a larger limit.

## Turn it into a fixture

```bash
uv run python scripts/live_fixture.py .run/out tests/fixtures/live_responses.json
```

This replaces ids, request ids and encrypted reasoning, and keeps only named
headers. The raw files identify the tenant and the gateway: keep them in `.run/`,
which Git ignores, and read the fixture before committing it. This repository is
public.

Then run `tests/test_live_replies.py`. A failure is a difference between the live
service and the simulator: fix it, or add the field to the lists at the top of
the test.

## Chat completions, embeddings and auth failures

`scripts/live_capture_v1.sh` records these from the account's `/openai/v1`
routes: about 35 calls, ending with a burst that spends the chat deployment's
request limit. It takes the same token on stdin, and a second line with a token
for an identity that has no data-plane role. Set `CAPTURE_BASE`,
`CAPTURE_MODEL` and `CAPTURE_EMBEDDINGS`.

Where only a gateway identity holds a data-plane role, the route needs a
temporary gateway API. The one used on 11 December 2026:

- accepted only the owner's Entra token, by audience, scope and object id, and
  allowed 40 calls a minute;
- forwarded `/chat/completions`, `/embeddings` and `/responses` to the account's
  `/openai/v1`, signing with the gateway's managed identity;
- on a header the script names, sent no credential, passed on the caller's own
  token, or used the project's endpoint instead;
- was created policy first, then operations, and deleted in the same session.

Its three switch headers are passed to the script as `CAPTURE_NOAUTH_HEADER`,
`CAPTURE_CALLER_HEADER` with `CAPTURE_CALLER_TOKEN_HEADER`, and
`CAPTURE_PROJECT_HEADER`. Without them the script skips those captures.

```bash
uv run python scripts/live_fixture.py .run/out-v1 tests/fixtures/live_v1.json
```

## Structured output and strict schemas

`scripts/live_schema_probes.py` writes about 100 requests as files, and
`scripts/live_send.sh` sends a folder of them, with the token on stdin and 7
seconds between calls. A stopped run continues where it left off. It ran on 15
December 2026 through the temporary gateway API above, from a pod, and needs
only its `/chat/completions` and `/responses` operations.

```bash
uv run python scripts/live_schema_probes.py .run/schema "$DEPLOYMENT"
```

Copy `.run/schema` into the pod, run `scripts/live_send.sh` there with
`CAPTURE_BASE`, `CAPTURE_DIR` and `CAPTURE_PROJECT_HEADER` set, copy it back, then:

```bash
uv run python scripts/live_fixture.py --stable-ids --framing .run/schema tests/fixtures/live_schema.json
```

`tests/test_live_schema_replies.py` holds the simulator to the result.

## The other surfaces

`scripts/live_surface_probes.py` writes the rest of the
[live verification backlog](LIVE-VERIFICATION-BACKLOG-2026-12-12.md): state and
paging, embeddings, Language PII, versions and tokens. `live_send.sh` sends them
the same way. Run it a second time with `--follow` to add the requests that need
an id from the first replies. The temporary gateway API needs every path the
probes name, on both the account and a project.

```bash
uv run python scripts/live_fixture.py --stable-ids --framing .run/surfaces tests/fixtures/live_surfaces.json
```

`--rest`, and then `--rest --follow`, write what that run left open: versions,
wrong methods, unknown paths, `/models` chat, redaction policies and follow-up
charges.

```bash
uv run python scripts/live_fixture.py --stable-ids --framing .run/rest tests/fixtures/live_routes.json
```

`--last` writes what that left: creating a conversation on the account, repeated
values in a mask, and the redaction options on the early Language versions.

```bash
uv run python scripts/live_fixture.py --stable-ids --framing .run/last tests/fixtures/live_last.json
```

`scripts/live_refusal_probes.py` writes the refusals, one condition at a time on
every endpoint. Its docstring lists the groups, and which of them spend a limit or
show in abuse metrics.

```bash
uv run python scripts/live_fixture.py --stable-ids --framing .run/refusals tests/fixtures/live_refusals.json
```

`make replay` sends these too. The requests that one side still refuses and the
other does not are named in `STILL_DIFFERENT` in `scripts/live_replay.py`.

Do not add a GET of `/responses` through a project: it lists every stored
response, other people's included.

`tests/test_live_surface_replies.py` sends every recorded request from these files
and `live_schema.json` to the simulator and compares the answers.
`make replay` does the same over HTTP to the built image.
`scripts/live_replay.py` says what is compared and what is left out.

## A guardrail and a blocklist

Resource Manager's GETs of a guardrail (`raiPolicies`), a blocklist and its items
are in `tests/fixtures/live_guardrails.json`. They were created attached to no
deployment and deleted in the same session. The subscription's Azure Policy
allowlist leaves out `raiBlocklists`, `raiBlocklists/raiBlocklistItems` and
`raiPolicies`, so its owner turned on a toggle that adds them, and turned it off
afterwards.

Save each GET as JSON in one folder (`guardrail.get.json`, `blocklist.get.json`,
`blocklists.list.json`, `blocklist-items.list.json`), with `observations.json`
recording the missing-resource 404 and the single-item GET, then:

```bash
uv run python scripts/live_fixture.py .run/guardrails tests/fixtures/live_guardrails.json
```

## Still unrecorded

Each of these needs a change to the Azure estate, so each needs its owner's
agreement on its own.

| Capture | Change needed | Settles |
| --- | --- | --- |
| A prompt blocked for a harm category | None, but the owner must choose the text | The severity reported for a block |
| One `RequestResponse` and one `AzureOpenAIRequestUsage` log record | A temporary diagnostic setting | What a per-request log looks like in Azure |

A temporary route should accept only the owner's token, be reachable only from
the private network, and be deleted in the same session. Set its policy before
adding operations, so that it is never reachable without one.
