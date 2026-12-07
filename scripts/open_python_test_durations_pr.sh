#!/usr/bin/env bash
# Opens the pull request that checks in a re-recorded Python test durations file.
#
#   GH_TOKEN=<release bot token> scripts/open_python_test_durations_pr.sh <artifact directory>
#
# Run by python-test-durations-refresh.yml, from a clone of main. `<artifact directory>` holds the
# re-recorded durations file and nothing else: `make python-test-durations-refresh` wrote the file
# in the workflow's first job, which has no write token, and the workflow downloads it outside the
# checkout, so nothing the first job hands on can replace a file this job runs. This script reads
# the file as data. It takes one regular file of the expected name, and refuses a directory with
# anything else in it. It refuses a file that does not start with the header main's file has, or
# that holds a line `scripts/python_test_shards.py record` would not write. Then it copies the file
# into the checkout and asks `make python-test-durations-compare` whether it moves the slowest
# shard past the margin. Within the margin it changes nothing more. Otherwise it pushes the file to
# one fixed branch and opens a pull request against main, or updates the branch, title and
# description of the one this repository already has open from that branch. The pull request still
# needs a reviewer: this writes no commit to main itself.
set -euo pipefail

REPO_ROOT="$(git rev-parse --show-toplevel)"
readonly REPO_ROOT
readonly DURATIONS_FILE="scripts/python_test_durations.tsv"
readonly ARTIFACT_FILE_NAME="python_test_durations.tsv"
readonly BASE_BRANCH="main"
# One branch for every refresh: a refresh while an earlier one is still open finds that pull
# request and updates it, and does not open a second for the same file.
readonly REFRESH_BRANCH="python-test-durations/refresh"
readonly COMPARE_TARGET="python-test-durations-compare"
# A line of the durations file below its header: `<seconds><TAB><path of a Python file>`.
readonly DURATIONS_LINE_RE=$'^[0-9]+\t[A-Za-z0-9_./-]+\\.py$'
# The header's lines start with this; main's file says how many there are and what they hold.
readonly HEADER_LINE_RE='^#'
# grep's exit status when no line is selected: here, no line of another form.
readonly GREP_NO_LINE_SELECTED=1
# The open pull requests from the branch, one to a line, as `<number> <cross-repository> <head owner>`.
# A fork can open a pull request from a branch of the same name; only this repository's own is ours.
readonly PR_LIST_FIELDS="number,isCrossRepository,headRepositoryOwner"
readonly PR_LIST_JQ='.[] | "\(.number) \(.isCrossRepository) \(.headRepositoryOwner.login)"'
readonly SAME_REPOSITORY="false"
# The owner of this repository, as Actions gives it. Unset outside Actions: then only the
# cross-repository field decides.
readonly REPOSITORY_OWNER="${GITHUB_REPOSITORY_OWNER:-}"
readonly USAGE="usage: open_python_test_durations_pr.sh <artifact directory>"
# The lines the compare target prints: one for each shard, one for the slowest, then the answer.
readonly SHARD_LINE_RE='^(shard [0-9]+/[0-9]+|slowest shard): ([0-9]+) s with the checked-in durations, ([0-9]+) s re-recorded( \(margin [0-9]+%\))?$'
readonly REFRESH_WARRANTED="refresh=true"
readonly REFRESH_WITHIN_MARGIN="refresh=false"
readonly PR_TITLE="ci(python-tests): re-record the shard durations file"
# Bot user ID 324943056 for kube-agents-release-bot[bot] so GitHub links commits to the App.
readonly GIT_USER_NAME="${GIT_USER_NAME:-kube-agents-release-bot[bot]}"
readonly GIT_USER_EMAIL="${GIT_USER_EMAIL:-324943056+kube-agents-release-bot[bot]@users.noreply.github.com}"
# The workflow run that recorded the file, for the description. Optional.
readonly WORKFLOW_RUN_URL="${WORKFLOW_RUN_URL:-}"

if [ "$#" -ne 1 ] || [ -z "${1}" ]; then
  echo "${USAGE}" >&2
  exit 2
fi
if [ -L "${1}" ] || [ ! -d "${1}" ]; then
  echo "❌ ERROR: the artifact directory is not a directory." >&2
  exit 1
fi
artifact_dir="$(cd "${1}" && pwd)"
readonly artifact_dir
readonly artifact_file="${artifact_dir}/${ARTIFACT_FILE_NAME}"

cd "${REPO_ROOT}"

# One regular file of the expected name, and nothing beside it.
entries="$(find "${artifact_dir}" -mindepth 1)"
if [ "${entries}" != "${artifact_file}" ] || [ -L "${artifact_file}" ] || [ ! -f "${artifact_file}" ]; then
  echo "❌ ERROR: the artifact must hold one regular file, ${ARTIFACT_FILE_NAME}, and nothing else." >&2
  exit 1
fi
if [ ! -s "${artifact_file}" ]; then
  echo "❌ ERROR: the re-recorded durations file is empty." >&2
  exit 1
fi

# The header main's file has, line for line, then entries only.
header="$(git show "HEAD:${DURATIONS_FILE}" | grep -E "${HEADER_LINE_RE}" || true)"
if [ -z "${header}" ]; then
  echo "❌ ERROR: ${DURATIONS_FILE} at HEAD has no header to hold the re-recorded file to." >&2
  exit 1
fi
header_lines="$(printf '%s\n' "${header}" | wc -l | tr -d ' ')"
if [ "$(head -n "${header_lines}" "${artifact_file}")" != "${header}" ]; then
  echo "❌ ERROR: the re-recorded durations file does not start with the recorder's header." >&2
  exit 1
fi
entries_from=$((header_lines + 1))
if [ -z "$(tail -n "+${entries_from}" "${artifact_file}")" ]; then
  echo "❌ ERROR: the re-recorded durations file holds no entry." >&2
  exit 1
fi
# Fail closed: only grep's "no line selected" passes. A selected line is a bad line, and any
# other status is a file grep could not read.
grep_status=0
bad_line="$(tail -n "+${entries_from}" "${artifact_file}" | grep -Evn "${DURATIONS_LINE_RE}")" || grep_status=$?
if [ "${grep_status}" -ne "${GREP_NO_LINE_SELECTED}" ]; then
  echo "❌ ERROR: the re-recorded durations file holds a line the recorder does not write:" >&2
  printf '%s\n' "${bad_line}" | head -n 1 >&2
  exit 1
fi

cp "${artifact_file}" "${DURATIONS_FILE}"
if git diff --quiet -- "${DURATIONS_FILE}"; then
  echo "✅ The durations file is the one main holds; nothing to open."
  exit 0
fi

# The comparison needs no token, so it gets none.
report="$(env -u GH_TOKEN make --no-print-directory "${COMPARE_TARGET}")"
answer="$(printf '%s\n' "${report}" | tail -n 1)"
if [ "${answer}" = "${REFRESH_WITHIN_MARGIN}" ]; then
  echo "✅ The re-recorded durations move the slowest shard by less than the margin; nothing to open."
  exit 0
fi
if [ "${answer}" != "${REFRESH_WARRANTED}" ]; then
  echo "❌ ERROR: make ${COMPARE_TARGET} ended with neither ${REFRESH_WARRANTED} nor ${REFRESH_WITHIN_MARGIN}." >&2
  exit 1
fi

# The description's table, from the lines above the answer. A line of another form stops the run:
# the description is public text, and only the two numbers of a line this script knows go into it.
table="| Shard | Checked-in durations | Re-recorded durations |"$'\n'"| --- | --- | --- |"
while IFS= read -r line; do
  if [[ ! "${line}" =~ ${SHARD_LINE_RE} ]]; then
    echo "❌ ERROR: make ${COMPARE_TARGET} printed a line of a form this script does not know." >&2
    exit 1
  fi
  table+=$'\n'"| ${BASH_REMATCH[1]} | ${BASH_REMATCH[2]} s | ${BASH_REMATCH[3]} s |"
done < <(printf '%s\n' "${report}" | sed '$d')

written_by="the workflow \`python-test-durations-refresh.yml\`, which runs each week and when a person starts it"
if [ -n "${WORKFLOW_RUN_URL}" ]; then
  written_by+=" (${WORKFLOW_RUN_URL})"
fi

git switch -C "${REFRESH_BRANCH}"
# Set GIT_AUTHOR_*/GIT_COMMITTER_* inline so caller env and author.*/committer.* git config cannot override.
GIT_AUTHOR_NAME="${GIT_USER_NAME}" \
  GIT_AUTHOR_EMAIL="${GIT_USER_EMAIL}" \
  GIT_COMMITTER_NAME="${GIT_USER_NAME}" \
  GIT_COMMITTER_EMAIL="${GIT_USER_EMAIL}" \
  git commit --quiet -m "${PR_TITLE}" -- "${DURATIONS_FILE}"
# The branch is this script's own, so a re-run replaces it. The checkout keeps no credentials
# (persist-credentials: false); the token is handed to this one push as a header.
push_auth=()
if [ -n "${GH_TOKEN:-}" ]; then
  push_auth=(-c "http.https://github.com/.extraheader=AUTHORIZATION: basic $(printf 'x-access-token:%s' "${GH_TOKEN}" | base64 | tr -d '\n')")
fi
git ${push_auth[@]+"${push_auth[@]}"} push --force origin "HEAD:refs/heads/${REFRESH_BRANCH}"

# The body answers every section of .github/PULL_REQUEST_TEMPLATE.md: the review bot holds a
# description to each heading, and a section left out opens a thread that keeps the pull request out
# of the merge queue. tests/test_open_python_test_durations_pr.py reads this body against the template.
# read, not $(cat <<EOF): bash 3.2 misparses an apostrophe in a here-document inside $(...).
IFS= read -r -d '' body <<EOF || true
## Summary

This change checks in a re-recorded \`${DURATIONS_FILE}\`. The Python test sweep in \`python-tests.yml\` splits its files into shards by the seconds this file records for each test file.

## Why This Change

The file on main no longer matches the time the test files take. With the re-recorded durations, the split that main's file gives has a slowest shard that is past the margin (\`REFRESH_MARGIN_PERCENT\` in \`scripts/python_test_shards.py\`). The slowest shard sets the time of the required \`Run Python Unit Tests\` check.

## What Changed

\`${DURATIONS_FILE}\` only. \`make python-test-durations-refresh\` wrote it from the logs of the shard jobs of the last green \`push\` runs of \`python-tests.yml\` on main. Each entry is the median of those runs.

The table gives the predicted seconds of each shard, as \`make ${COMPARE_TARGET}\` printed them. The two columns are the split from main's file and the split from the re-recorded file. Both columns use the re-recorded durations.

${table}

## Context

Written by ${written_by}. A script wrote the change and this description (\`scripts/open_python_test_durations_pr.sh\`); no person and no AI agent did. The script rewrites this description on each run, so an edit made here by hand does not survive the next refresh.

## Bug Fix: Preventing Recurrence

Not a bug fix. The refresh is a routine step.

## Testing

The workflow ran \`make python-test-durations-refresh\` and \`make ${COMPARE_TARGET}\`. The Python Unit Tests check on this pull request runs the sweep with the new split; \`scripts/test_python_test_shards.py\` holds the file to the form the recorder writes.

### Live validation

Not live-tested: the file changes only which shard job runs each Python test file, and no install reads it. A change to CI, which the eval loop exempts.

### UX change

- [x] No user-visible change

## Self-Review

No review pass ran: a script wrote this change, so no author exists to review it. The reviewer is the first reader: confirm that the diff holds only \`${DURATIONS_FILE}\`, and that each line is a number of seconds and the path of a test file.

## Roster Admission

Not a roster admission.

## Risk & Rollout

Low. A wrong duration changes the balance of the shards, not which files run: each test file is in one shard whatever the file says. Revert by reverting the commit.
EOF

# Captured first, so that a failed listing stops the run and is not read as "none open".
open_pull_requests="$(gh pr list --base "${BASE_BRANCH}" --head "${REFRESH_BRANCH}" --state open --json "${PR_LIST_FIELDS}" --jq "${PR_LIST_JQ}")"
existing=""
while read -r number cross_repository head_owner; do
  if [ "${cross_repository}" != "${SAME_REPOSITORY}" ]; then
    continue
  fi
  if [ -n "${REPOSITORY_OWNER}" ] && [ "${head_owner}" != "${REPOSITORY_OWNER}" ]; then
    continue
  fi
  existing="${number}"
  break
done <<<"${open_pull_requests}"
if [ -n "${existing}" ]; then
  # The durations can differ from the run that opened it, so its title and description follow.
  gh pr edit "${existing}" --title "${PR_TITLE}" --body "${body}"
  echo "✅ Updated the branch, title and description of the open durations pull request #${existing}."
  exit 0
fi
gh pr create --base "${BASE_BRANCH}" --head "${REFRESH_BRANCH}" --title "${PR_TITLE}" --body "${body}"
