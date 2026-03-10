#!/bin/bash
# Register the GitHub webhook for the Release Closure Agent.
# Usage: ./scripts/setup_github_webhook.sh
#
# Required env vars:
#   GITHUB_TOKEN     - PAT with repo + admin:repo_hook scope
#   GITHUB_OWNER     - org or user
#   GITHUB_REPO      - repo name
#   WEBHOOK_URL      - public URL of the agent, e.g. https://rca.example.com/webhook/github
#   WEBHOOK_SECRET   - must match webhook.secret in settings.yaml

set -euo pipefail

: "${GITHUB_TOKEN:?GITHUB_TOKEN not set}"
: "${GITHUB_OWNER:?GITHUB_OWNER not set}"
: "${GITHUB_REPO:?GITHUB_REPO not set}"
: "${WEBHOOK_URL:?WEBHOOK_URL not set}"
: "${WEBHOOK_SECRET:?WEBHOOK_SECRET not set}"

echo "Registering webhook for ${GITHUB_OWNER}/${GITHUB_REPO}..."
echo "Target URL: ${WEBHOOK_URL}"

curl -s -X POST \
  -H "Authorization: Bearer ${GITHUB_TOKEN}" \
  -H "Accept: application/vnd.github+json" \
  -H "X-GitHub-Api-Version: 2022-11-28" \
  "https://api.github.com/repos/${GITHUB_OWNER}/${GITHUB_REPO}/hooks" \
  -d @- <<EOF
{
  "name": "web",
  "active": true,
  "events": [
    "push",
    "pull_request",
    "workflow_run",
    "check_suite",
    "check_run"
  ],
  "config": {
    "url": "${WEBHOOK_URL}",
    "content_type": "json",
    "secret": "${WEBHOOK_SECRET}",
    "insecure_ssl": "0"
  }
}
EOF

echo ""
echo "Webhook registered successfully."
