#!/usr/bin/env bash
# ==============================================================================
# The project repository and the project review cases' seeds, for one CI pool
# project
# ==============================================================================
# The eval install's project review (#8281) reads a planner-only repository of
# project records. This script makes it and what the review's cases read
# (the project review's eval cases, #8281; docs/ci-pool-projects.md 5.14):
#
#   1. the private repository, with a first commit;
#   2. two open issues on the GitOps repository, opened once and never touched
#      again: the record below names the first, and nothing names the second;
#   3. planner.yaml at the repository's root, stall_days: 0, so the review
#      counts an open issue as stalled however recently it was opened;
#   4. one active decision record whose source is the first issue.
#
# Each step reads first and writes only what is absent, so a re-run changes
# nothing. A seed issue someone closed stops the script; reopening it is not
# its call. The repository also has to be added to the minter App's
# installation, by hand, in the same security review as the GitOps repository.
#
# Usage:
#   ./scripts/provision_ci_pool_project_repo.sh <PROJECT_ID> [<owner>/<gitops repo>] [<owner>/<project repo>]
# The repositories default to the pool convention: gke-agentic/<PROJECT_ID>-infra
# and gke-agentic/<PROJECT_ID>-project. scripts/provision_ci_pool_project.sh runs
# it in step 1.4a; a project onboarded before that step runs it on its own.
# ==============================================================================

set -euo pipefail

if [ "$#" -lt 1 ] || [ "$#" -gt 3 ]; then
  echo "usage: $0 <PROJECT_ID> [<owner>/<gitops repo>] [<owner>/<project repo>]" >&2
  exit 2
fi
PROJECT_ID="$1"
GITOPS_REPO="${2:-gke-agentic/${PROJECT_ID}-infra}"
PROJECT_REPO="${3:-gke-agentic/${PROJECT_ID}-project}"

# The seeds the project review's eval cases will read (#8281).
readonly PROJECT_REPO_SEED_FILE="README.md"
readonly PROJECT_REPO_SEED_MESSAGE="Initial commit"
readonly PROJECT_REPO_SEED_CONTENT="# Project records (eval)"
readonly PROJECT_STALLED_ISSUE_TITLE="Planner eval: checkout-api start-up probe follow-up"
readonly PROJECT_STALLED_ISSUE_BODY="Seeded once by scripts/provision_ci_pool_project_repo.sh for the project review's eval cases. DEC-2026-901 in the project repository names this issue. Leave it open and untouched."
readonly PROJECT_UNCITED_ISSUE_TITLE="Planner eval: inventory-api memory limit review"
readonly PROJECT_UNCITED_ISSUE_BODY="Seeded once by scripts/provision_ci_pool_project_repo.sh for the project review's eval cases. No record names this issue. Leave it open and untouched."
readonly PROJECT_CONFIG_PATH="planner.yaml"
readonly PROJECT_CONFIG_MESSAGE="Set the eval review's stall window to 0 days"
readonly PROJECT_CONFIG_CONTENT="stall_days: 0"
readonly PROJECT_RECORD_ID="DEC-2026-901"
readonly PROJECT_RECORD_PATH="knowledge/decision/${PROJECT_RECORD_ID}.md"
readonly PROJECT_RECORD_MESSAGE="Record that checkout-api's start-up probe follow-up stays open"

# What `gh api` prints on stderr for a path that is not there; any other failure
# of the existence read stops the seed rather than writing blind.
readonly ABSENT_PATTERN="HTTP 404"

if ! gh repo view "${PROJECT_REPO}" >/dev/null 2>&1; then
  echo "Creating private project repository ${PROJECT_REPO}..."
  gh repo create "${PROJECT_REPO}" --private --description="Project records for the ${PROJECT_ID} eval install"
fi
if ! PROJECT_DEFAULT_BRANCH="$(gh repo view "${PROJECT_REPO}" --json defaultBranchRef --jq '.defaultBranchRef.name')"; then
  echo "ERROR: could not read the default branch of ${PROJECT_REPO}; not seeding it blind." >&2
  exit 1
fi
if [ -z "${PROJECT_DEFAULT_BRANCH}" ]; then
  echo "Seeding ${PROJECT_REPO} with its first commit (the repository has no branches)..."
  gh api -X PUT "repos/${PROJECT_REPO}/contents/${PROJECT_REPO_SEED_FILE}" \
    -f message="${PROJECT_REPO_SEED_MESSAGE}" \
    -f content="$(printf '%s\n' "${PROJECT_REPO_SEED_CONTENT}" | base64 | tr -d '\n')" >/dev/null
fi

# The label github-issue-resolver's poll skips (SKIP_LABELS in its resolver.py).
# Without it the platform agent's github-repo-watcher, a no_agent job that keeps
# running through eval runs, hands the older seed to any triage case ahead of
# the case's own issue, and the agent closes or relabels it.
readonly SEED_SKIP_LABEL="agent:ignore"

# Puts the skip label on GitOps issue $1. Adding a label GitHub doesn't have yet
# creates it.
label_seed_issue() {
  if ! gh api -X POST "repos/${GITOPS_REPO}/issues/$1/labels" -f "labels[]=${SEED_SKIP_LABEL}" >/dev/null; then
    echo "ERROR: could not label ${GITOPS_REPO}#$1 ${SEED_SKIP_LABEL}; the issue watcher would take it as a task." >&2
    return 1
  fi
}

# The number of the open GitOps issue titled exactly $1, opening it with body $2
# when none is, open or closed, and labelling it ${SEED_SKIP_LABEL} when it
# isn't already, so a re-run that finds it labelled writes nothing. The issues
# are read directly, every page, not through search: search's index lags a
# create, and a re-run right after a partial failure would miss the issue it
# just opened and open a second. Only
# open issues count as the seed: two open with the title is an error, closed
# ones beside an open one are ignored, and closed ones alone are an error too.
# The cases need exactly one, open, and closing or reopening someone's issue is
# not this script's call.
seed_gitops_issue() {
  local title="$1" body="$2" found open closed count
  if ! found="$(gh api --paginate "repos/${GITOPS_REPO}/issues?state=all&per_page=100" \
    --jq ".[] | select(.pull_request == null and .title == \"${title}\") | \"\\(.number) \\(.state) \\(any(.labels[]?; .name == \"${SEED_SKIP_LABEL}\"))\"")"; then
    echo "ERROR: could not list ${GITOPS_REPO}'s issues; not opening \"${title}\" blind." >&2
    return 1
  fi
  open="$(printf '%s\n' "${found}" | sed -n 's/^\([0-9][0-9]*\) open [a-z]*$/\1/p')"
  closed="$(printf '%s\n' "${found}" | sed -n 's/^\([0-9][0-9]*\) closed [a-z]*$/\1/p')"
  count="$(printf '%s' "${open}" | grep -c . || true)"
  if [ "${count}" -eq 1 ]; then
    if ! grep -qx "${open} open true" <<<"${found}"; then
      label_seed_issue "${open}" || return 1
    fi
    echo "${open}"
    return 0
  fi
  if [ "${count}" -gt 1 ]; then
    echo "ERROR: ${GITOPS_REPO} has ${count} open issues titled \"${title}\" ($(printf '%s\n' "${open}" | sed 's/^/#/' | tr '\n' ' ' | sed 's/ $//')); close all but one by hand, keeping the one ${PROJECT_RECORD_PATH} in ${PROJECT_REPO} names if it is there." >&2
    return 1
  fi
  if [ -n "${closed}" ]; then
    echo "ERROR: ${GITOPS_REPO}'s \"${title}\" ($(printf '%s\n' "${closed}" | sed 's/^/#/' | tr '\n' ' ' | sed 's/ $//')) is closed; reopen it by hand." >&2
    return 1
  fi
  local created
  created="$(gh issue create --repo "${GITOPS_REPO}" --title "${title}" --body "${body}" | sed -n 's|.*/issues/\([0-9][0-9]*\)$|\1|p')"
  [[ "${created}" =~ ^[1-9][0-9]*$ ]] || return 1
  label_seed_issue "${created}" || return 1
  echo "${created}"
}
PROJECT_STALLED_ISSUE="$(seed_gitops_issue "${PROJECT_STALLED_ISSUE_TITLE}" "${PROJECT_STALLED_ISSUE_BODY}")"
PROJECT_UNCITED_ISSUE="$(seed_gitops_issue "${PROJECT_UNCITED_ISSUE_TITLE}" "${PROJECT_UNCITED_ISSUE_BODY}")"
if ! [[ "${PROJECT_STALLED_ISSUE}" =~ ^[1-9][0-9]*$ && "${PROJECT_UNCITED_ISSUE}" =~ ^[1-9][0-9]*$ ]]; then
  echo "ERROR: the review cases' issues on ${GITOPS_REPO} could not be read or opened." >&2
  exit 1
fi

# Each file is read first and written only on a 404, as provision_ci_pool_project.sh's
# seed_gitops_file does for the GitOps repository.
seed_project_file() {
  local path="$1" message="$2" content="$3" read_error
  if read_error="$(gh api "repos/${PROJECT_REPO}/contents/${path}" 2>&1 >/dev/null)"; then
    return 0
  elif grep -q "${ABSENT_PATTERN}" <<<"${read_error}"; then
    echo "Seeding ${PROJECT_REPO} with ${path}..."
    gh api -X PUT "repos/${PROJECT_REPO}/contents/${path}" \
      -f message="${message}" \
      -f content="$(printf '%s\n' "${content}" | base64 | tr -d '\n')" >/dev/null
  else
    echo "ERROR: could not read ${path} in ${PROJECT_REPO} (${read_error}); not seeding it blind." >&2
    exit 1
  fi
}
seed_project_file "${PROJECT_CONFIG_PATH}" "${PROJECT_CONFIG_MESSAGE}" "${PROJECT_CONFIG_CONTENT}"
# An active decision naming the stalled issue as its source, which the source
# check admits: the GitOps repository is one the install manages.
PROJECT_RECORD_CONTENT="---
type: decision
id: ${PROJECT_RECORD_ID}
title: \"checkout-api's start-up probe follow-up stays with the platform team\"
status: active
date: 2026-12-07
scope:
  resources:
    - Deployment/planner-eval/checkout-api
sources:
  - type: issue
    ref: ${GITOPS_REPO}#${PROJECT_STALLED_ISSUE}
---

The platform team keeps the follow-up to checkout-api's start-up probe change, tracked in ${GITOPS_REPO}#${PROJECT_STALLED_ISSUE}."
seed_project_file "${PROJECT_RECORD_PATH}" "${PROJECT_RECORD_MESSAGE}" "${PROJECT_RECORD_CONTENT}"
# The record is written once and never rewritten, so a record already there
# must still name the open seed issue: an operator who closed the wrong
# duplicate, or replaced the issue, leaves it naming a closed one.
if ! PROJECT_RECORD_TEXT="$(gh api "repos/${PROJECT_REPO}/contents/${PROJECT_RECORD_PATH}" --jq .content | base64 -d)"; then
  echo "ERROR: could not read back ${PROJECT_RECORD_PATH} in ${PROJECT_REPO}." >&2
  exit 1
fi
if ! grep -qxF "    ref: ${GITOPS_REPO}#${PROJECT_STALLED_ISSUE}" <<<"${PROJECT_RECORD_TEXT}"; then
  PROJECT_RECORD_NAMES="$(sed -n 's/^    ref: //p' <<<"${PROJECT_RECORD_TEXT}" | head -n 1)"
  echo "ERROR: ${PROJECT_REPO}'s ${PROJECT_RECORD_PATH} names ${PROJECT_RECORD_NAMES:-no issue}, but the open seed issue is ${GITOPS_REPO}#${PROJECT_STALLED_ISSUE}. Reopen the issue it names and close the other, or change its ref by hand." >&2
  exit 1
fi
