#!/usr/bin/env bash
# Push this repository to GitHub.
#
# The GitHub token available inside the assistant session cannot create repositories,
# so create an empty one first, then run this script.
#
# Usage:
#   ./push_to_github.sh                      # uses origin, or zzz828ai/tianwen-cryptanalysis
#   ./push_to_github.sh <owner>/<repo>       # explicit target
#
# Authentication, in order of preference:
#   1. An existing credential helper / SSH key already configured for GitHub.
#   2. GH_TOKEN or GITHUB_TOKEN in the environment (a PAT with `repo` scope).
#
# A token is never written to disk by this script.

set -euo pipefail

REPO="${1:-zzz828ai/tianwen-cryptanalysis}"
BRANCH="$(git rev-parse --abbrev-ref HEAD 2>/dev/null || echo main)"

if [ "$BRANCH" = "HEAD" ]; then
  BRANCH="main"
  git branch -M main
fi

if ! git rev-parse --git-dir >/dev/null 2>&1; then
  echo "error: run this from inside the repository" >&2
  exit 1
fi

if [ -n "$(git status --porcelain)" ]; then
  echo "note: working tree has uncommitted changes; they will NOT be pushed"
fi

if git remote get-url origin >/dev/null 2>&1; then
  CURRENT="$(git remote get-url origin)"
  echo "origin already set: $CURRENT"
  if [ "$CURRENT" != "https://github.com/${REPO}.git" ] && [ "$CURRENT" != "git@github.com:${REPO}.git" ]; then
    echo "pointing origin at ${REPO}"
    git remote set-url origin "https://github.com/${REPO}.git"
  fi
else
  git remote add origin "https://github.com/${REPO}.git"
fi

# Prefer an explicit token when one is exported; otherwise rely on the credential helper.
TOKEN="${GH_TOKEN:-${GITHUB_TOKEN:-}}"
if [ -n "$TOKEN" ]; then
  PUSH_URL="https://x-access-token:${TOKEN}@github.com/${REPO}.git"
  echo "pushing with token from environment (not persisted)"
else
  PUSH_URL="https://github.com/${REPO}.git"
  echo "pushing with your configured git credentials"
fi

echo "target: ${REPO} (branch ${BRANCH})"
GIT_SSL_NO_VERIFY="${GIT_SSL_NO_VERIFY:-0}" git push "$PUSH_URL" "HEAD:refs/heads/${BRANCH}"

echo
echo "pushed. open: https://github.com/${REPO}"
