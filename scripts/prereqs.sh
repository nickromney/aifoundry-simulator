#!/usr/bin/env bash
# Check for the tools this repository needs. Changes nothing.
# Uses only Bash built-ins and the tools it checks, so it runs on a machine with none of them.
set -euo pipefail

REQUIRED='docker uv'
EXAMPLES='curl jq'
CONTRIBUTE='bats gitleaks go gofmt lefthook python3 shellcheck terraform'
missing=()

# Stop mise shims installing a missing tool, and Terraform checking for updates.
export MISE_AUTO_INSTALL=0 MISE_EXEC_AUTO_INSTALL=0 MISE_NOT_FOUND_AUTO_INSTALL=0 CHECKPOINT_DISABLE=1

usage() {
  printf '%s\n' \
    "Usage: ${0##*/} [-h|--help]" \
    '' \
    'Check that the tools this repository needs are installed and that Docker is' \
    'running. Changes nothing. Exits 1 if anything required is missing.' \
    '' \
    "Required:                $REQUIRED" \
    "Optional, for examples:  $EXAMPLES" \
    "Optional, to contribute: $CONTRIBUTE"
}

# Run the tool rather than look for it: a mise or asdf shim can be on PATH with
# no version behind it.
works() {
  case "$1" in
    gitleaks | go | lefthook | terraform) "$1" version ;;
    gofmt) gofmt </dev/null ;;
    *) "$1" --version ;;
  esac >/dev/null 2>&1
}

have() { command -v "$1" >/dev/null 2>&1; }

hint() {
  local package=$1
  case "$1" in
    docker) echo 'https://docs.docker.com/get-started/get-docker/'; return ;;
    gofmt) package=go ;;
    python3) package=python ;;
  esac
  if [[ "$1" == curl ]]; then
    echo "install curl with your system's package manager"
  elif have mise; then
    echo "mise use --global $package"
  elif have brew; then
    case "$package" in
      bats) package=bats-core ;;
      terraform) package=hashicorp/tap/terraform ;;
    esac
    echo "brew install $package"
  elif [[ "$1" == uv ]]; then
    echo 'https://docs.astral.sh/uv/getting-started/installation/'
  else
    echo "install $package with your system's package manager"
  fi
}

fail() { # NAME REASON HINT
  echo "FAIL $1 ($2)"
  missing+=("$1: $3")
}

check_required() {
  local tool
  echo 'Required, to run and smoke test the simulator:'
  for tool in $REQUIRED; do
    if works "$tool"; then echo "OK   $tool"; else fail "$tool" 'missing or not working' "$(hint "$tool")"; fi
  done
}

check_docker() {
  local version
  if ! works docker; then return; fi
  if docker compose version >/dev/null 2>&1; then
    echo 'OK   docker compose'
    check_base_images
  else
    fail 'docker compose' missing 'https://docs.docker.com/compose/install/'
  fi
  if docker buildx version >/dev/null 2>&1; then
    echo 'OK   docker buildx'
  else
    fail 'docker buildx' missing 'https://github.com/docker/buildx#installing'
  fi
  # Ask for the server's version: plain docker info can succeed with no daemon.
  if version=$(docker info --format '{{.ServerVersion}}' 2>/dev/null) && [[ -n "$version" ]]; then
    echo 'OK   docker daemon'
  else
    fail 'docker daemon' 'not running' 'start Docker'
  fi
}

# The default base images come from dhi.io, which needs a login. Docker's config
# file names each registry logged in to; whether the login still works is unknown.
check_base_images() {
  local config="${DOCKER_CONFIG:-${HOME:-}/.docker}/config.json" logins='' compose
  compose=$(docker compose config 2>/dev/null) || return 0
  if [[ "$compose" != *dhi.io/* ]]; then return; fi
  if [[ -r "$config" ]]; then logins=$(<"$config"); fi
  if [[ "$logins" != *'dhi.io"'* ]]; then
    echo 'WARN dhi.io login (none found): run docker login dhi.io, or use public images (see .env.example)'
  fi
}

check_optional() { # PURPOSE TOOLS
  local tool
  echo
  echo "Optional, $1:"
  for tool in $2; do
    if works "$tool"; then echo "OK   $tool"; else echo "WARN $tool (missing or not working): $(hint "$tool")"; fi
  done
}

case "${1:-}" in
  '') ;;
  -h | --help) usage; exit 0 ;;
  *) usage >&2; exit 2 ;;
esac

# From the repository root, so that Compose and version managers read its files.
if [[ "${BASH_SOURCE[0]}" == */* ]]; then cd "${BASH_SOURCE[0]%/*}/.."; else cd ..; fi

check_required
check_docker
check_optional 'for the documentation examples' "$EXAMPLES"
check_optional 'to contribute' "$CONTRIBUTE"
echo
if ((${#missing[@]} > 0)); then
  echo 'To fix:'
  printf '  %s\n' "${missing[@]}"
  exit 1
fi
echo 'Ready for make up'
