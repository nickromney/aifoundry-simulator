#!/usr/bin/env bash
# Scan a built image and the Dockerfile. Full reports go to .run/scan/; the
# script fails only on a HIGH or CRITICAL vulnerability that already has a fix,
# a secret in the image, or a Dockerfile misconfiguration.
set -euo pipefail

image=${1:-aifoundry-simulator:latest}
fail_on=${SCAN_FAIL_ON:-HIGH,CRITICAL}
report_dir=${SCAN_OUTPUT_DIR:-.run/scan}

command -v trivy >/dev/null 2>&1 || {
  echo "trivy is required for make scan (https://trivy.dev)" >&2
  exit 1
}
mkdir -p -- "$report_dir"

# Everything found, fixable or not, for the record.
trivy image --image-src docker --scanners vuln,secret --image-config-scanners misconfig \
  --format json --output "$report_dir/trivy-image.json" "$image"
trivy image --image-src docker --scanners vuln --format cyclonedx \
  --output "$report_dir/sbom.cdx.json" "$image"
printf 'Reports written to %s\n' "$report_dir"

# The gate.
trivy image --image-src docker --scanners vuln,secret --ignore-unfixed \
  --severity "$fail_on" --exit-code 1 "$image"
trivy config --exit-code 1 Dockerfile

if command -v hadolint >/dev/null 2>&1; then
  hadolint Dockerfile
fi
