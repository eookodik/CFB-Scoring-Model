#!/usr/bin/env bash
set -euo pipefail

if [[ -n "${GH_PAT:-}" ]]; then
  GH_TOKEN="$GH_PAT" gh api --method POST \
    repos/eookodik/Cross-Sport-Parlay-Builder/dispatches \
    -f event_type=model-updated > /dev/null
elif [[ -n "${GITHUB_TOKEN:-}" ]]; then
  if ! GH_TOKEN="$GITHUB_TOKEN" gh api --method POST \
    repos/eookodik/Cross-Sport-Parlay-Builder/dispatches \
    -f event_type=model-updated > /dev/null; then
    echo "::warning::Could not dispatch the parlay builder. Configure GH_PAT with cross-repository access or check GitHub availability."
  fi
else
  echo "::warning::No cross-repository token is available; configure GH_PAT to dispatch the parlay builder."
fi
