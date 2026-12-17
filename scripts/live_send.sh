#!/bin/sh
# Send a folder of prepared requests (NAME.request.json and NAME.path, as
# scripts/live_schema_probes.py writes them) and record each reply beside it as
# NAME.headers and NAME.body. Like live_capture.sh it needs only sh and curl and
# reads a bearer token from stdin. A request that already has a reply is skipped,
# so a stopped run can be continued. NAME.method names a method other than POST,
# and such a request is sent without a body. NAME.raw is sent in place of the
# JSON body, and NAME.header holds one request header, as
# scripts/live_refusal_probes.py writes them.
#
#   CAPTURE_BASE            URL that the paths are appended to
#   CAPTURE_DIR             the folder
#   CAPTURE_PROJECT_HEADER  header that sends a request to the project endpoint;
#                           without it, requests with a NAME.project file are skipped
#   CAPTURE_ROOT_HEADER     the same for NAME.root, a path on the resource itself
#   CAPTURE_GAP             seconds between requests, 7 by default for 10 a minute
#   CAPTURE_ONLY            a name prefix: send only those
set -eu
: "${CAPTURE_BASE:?set CAPTURE_BASE}" "${CAPTURE_DIR:?set CAPTURE_DIR}"
umask 077
IFS= read -r token || true
[ -n "${token:-}" ] || { echo "no token on stdin" >&2; exit 2; }
auth=$(mktemp)
trap 'rm -f "$auth"' EXIT
printf 'header = "Authorization: Bearer %s"\n' "$token" >"$auth"
unset token

for request in "$CAPTURE_DIR/${CAPTURE_ONLY:-}"*.request.json; do
  stem=${request%.request.json}
  name=${stem##*/}
  [ ! -s "$stem.headers" ] || continue
  set --
  if [ -e "$stem.project" ]; then
    [ -n "${CAPTURE_PROJECT_HEADER:-}" ] || { echo "$name skipped: no CAPTURE_PROJECT_HEADER"; continue; }
    set -- -H "$CAPTURE_PROJECT_HEADER"
  elif [ -e "$stem.root" ]; then
    [ -n "${CAPTURE_ROOT_HEADER:-}" ] || { echo "$name skipped: no CAPTURE_ROOT_HEADER"; continue; }
    set -- -H "$CAPTURE_ROOT_HEADER"
  fi
  [ ! -e "$stem.header" ] || set -- "$@" -H "$(cat "$stem.header")"
  sent=$request
  [ ! -e "$stem.raw" ] || sent=$stem.raw
  if [ -e "$stem.method" ]; then
    set -- "$@" -X "$(cat "$stem.method")"
  else
    set -- "$@" -H 'Content-Type: application/json' --data-binary "@$sent"
  fi
  curl -sS -N -m 120 -K "$auth" "$@" -D "$stem.headers" -o "$stem.body" \
    -w "$name %{http_code} %{time_total}\n" "$CAPTURE_BASE$(cat "$stem.path")" || echo "$name failed"
  sleep "${CAPTURE_GAP:-7}"
done
