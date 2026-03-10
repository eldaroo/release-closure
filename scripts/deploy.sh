#!/bin/bash
# Build, push, and deploy the Release Closure Agent to Nomad.
# Usage: ./scripts/deploy.sh [image_tag]
#
# Required env vars:
#   NOMAD_ADDR     - Nomad API address, e.g. http://vps-ip:4646
#   NOMAD_TOKEN    - (optional) Nomad ACL token
#   REGISTRY       - Docker registry, e.g. registry.example.com
#   IMAGE_TAG      - Docker image tag (default: git short SHA)

set -euo pipefail

REGISTRY="${REGISTRY:?REGISTRY not set}"
IMAGE_NAME="release-closure-agent"
TAG="${1:-$(git rev-parse --short HEAD)}"
FULL_IMAGE="${REGISTRY}/${IMAGE_NAME}:${TAG}"

echo "=== Building image: ${FULL_IMAGE} ==="
docker build -t "${FULL_IMAGE}" .

echo "=== Pushing image ==="
docker push "${FULL_IMAGE}"

echo "=== Deploying to Nomad ==="
# Update the image tag in the job spec and submit
NOMAD_JOB_FILE="nomad/release-closure-agent.nomad"

# Use sed to inject the correct image tag
TMP_JOB=$(mktemp)
sed "s|your-registry/release-closure-agent:latest|${FULL_IMAGE}|g" \
    "${NOMAD_JOB_FILE}" > "${TMP_JOB}"

nomad job run "${TMP_JOB}"
rm "${TMP_JOB}"

echo "=== Waiting for deployment to complete ==="
nomad job status release-closure-agent

echo ""
echo "Deployment complete. Image: ${FULL_IMAGE}"
