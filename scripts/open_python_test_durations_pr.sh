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
# anything else in it. It copies the file once and checks the copy: it refuses a byte the recorder
# does not write (a NUL, for one), a start that is not byte for byte the header main's file has,
# a line that is not `<seconds><TAB><path>.py`, and a file that the recorder's `verify` mode says
# the recorder does not write: its order, one line for each path, its least number of seconds, its
# form of a number. Then it puts the copy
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
# The recorder: `verify <file>` exits 0 only when the file is, byte for byte, the one `record`
# writes for the entries the file holds.
readonly RECORDER_SCRIPT="scripts/python_test_shards.py"
readonly RECORDER_VERIFY_MODE="verify"
# A line of the durations file below its header: `<seconds><TAB><path of a Python file>`.
readonly DURATIONS_LINE_RE=$'^[0-9]+\t[A-Za-z0-9_./-]+\\.py$'
# The header is the lines of main's file down to its first line that is not a comment; awk reads
# to the end of its input, so the command before it in the pipeline never writes to a closed pipe.
readonly HEADER_AWK='/^#/ && !below { print; next } { below = 1 }'
# The bytes the recorder writes, as tr names them: tab, newline, and printable ASCII. A file with
# any other byte is refused first. A NUL is the one that matters: command substitution drops it and
# grep ends a line at it in a binary file, so the checks below would pass a file that git, and the
# reviewer, see as binary.
readonly RECORDER_BYTES='\11\12\40-\176'
# grep's exit status when no line is selected: here, no line of another form.
readonly GREP_NO_LINE_SELECTED=1
# The open pull requests from this repository's own branch: the REST listing filters on
# `<owner>:<branch>`, so a fork's pull request from a branch of the same name is not in it, however
# many there are. One to a line, as `<number> <head repository>`; the head repository is checked
# again here.
readonly PR_LIST_JQ='.[] | "\(.number) \(.head.repo.full_name)"'
# This repository as `<owner>/<name>`, and its owner, as Actions gives them.
readonly REPOSITORY="${GITHUB_REPOSITORY:-}"
readonly REPOSITORY_OWNER="${GITHUB_REPOSITORY_OWNER:-${REPOSITORY%%/*}}"
readonly USAGE="usage: GITHUB_REPOSITORY=<owner>/<name> open_python_test_durations_pr.sh <artifact directory>"
# The lines the compare target prints: one for each shard, one for the slowest, then the answer.
readonly SHARD_LINE_RE='^(shard [0-9]+/[0-9]+|slowest shard): ([0-9]+) s wall on ([0-9]+) workers? with the checked-in durations, ([0-9]+) s re-recorded( \(margin [0-9]+%\))?$'
# The one form PYTHON_TEST_CI_JOBS, which make reads the number of workers from, may have here.
# The workflow's first job hands the value on, and that job reads downloaded logs. make expands a
# variable it takes from the environment, a `$(shell ...)` in it too, so any other form stops the
# run before make starts. At most three digits: Python refuses to convert a number of thousands.
readonly WORKERS_RE='^[1-9][0-9]{0,2}$'
readonly REFRESH_WARRANTED="refresh=true"
readonly REFRESH_WITHIN_MARGIN="refresh=false"
readonly PR_TITLE="ci(python-tests): re-record the shard durations file"
# Bot user ID 324943056 for kube-agents-release-bot[bot] so GitHub links commits to the App.
readonly GIT_USER_NAME="${GIT_USER_NAME:-kube-agents-release-bot[bot]}"
readonly GIT_USER_EMAIL="${GIT_USER_EMAIL:-324943056+kube-agents-release-bot[bot]@users.noreply.github.com}"
# The workflow run that recorded the file, for the description. Optional.
readonly WORKFLOW_RUN_URL="${WORKFLOW_RUN_URL:-}"

if [ "$#" -ne 1 ] || [ -z "${1}" ] || [ -z "${REPOSITORY}" ] || [ -z "${REPOSITORY_OWNER}" ]; then
  echo "${USAGE}" >&2
  exit 2
fi
if [ -L "${1}" ] || [ ! -d "${1}" ]; then
  echo "❌ ERROR: the artifact directory is not a directory." >&2
  exit 1
fi
# Set and not a count, the empty string included: refused, and not replaced by the Makefile's number.
if [ -n "${PYTHON_TEST_CI_JOBS+set}" ] && [[ ! "${PYTHON_TEST_CI_JOBS}" =~ ${WORKERS_RE} ]]; then
  echo "❌ ERROR: PYTHON_TEST_CI_JOBS is set and is not a count of workers." >&2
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

# One copy, private to this run. Every check below reads the copy, and the copy is what goes into
# the checkout, so the bytes checked are the bytes committed.
candidate="$(mktemp)"
main_header="$(mktemp)"
readonly candidate main_header
trap 'rm -f "${candidate}" "${main_header}"' EXIT
cp "${artifact_file}" "${candidate}"

if [ ! -s "${candidate}" ]; then
  echo "❌ ERROR: the re-recorded durations file is empty." >&2
  exit 1
fi
# Before any check that reads lines: no byte the recorder does not write.
other_bytes="$(LC_ALL=C tr -d "${RECORDER_BYTES}" <"${candidate}" | wc -c | tr -d ' ')"
if [ "${other_bytes}" != 0 ]; then
  echo "❌ ERROR: the re-recorded durations file holds ${other_bytes} byte(s) the recorder does not write." >&2
  exit 1
fi
# The recorder ends every line, the last one too. $(...) drops a newline, so empty means there is one.
if [ -n "$(tail -c 1 "${candidate}")" ]; then
  echo "❌ ERROR: the re-recorded durations file does not end with a newline." >&2
  exit 1
fi

# The header main's file has, byte for byte, then entries only.
git show "HEAD:${DURATIONS_FILE}" | awk "${HEADER_AWK}" >"${main_header}"
header_lines="$(wc -l <"${main_header}" | tr -d ' ')"
if [ "${header_lines}" -eq 0 ]; then
  echo "❌ ERROR: ${DURATIONS_FILE} at HEAD has no header to hold the re-recorded file to." >&2
  exit 1
fi
if ! head -n "${header_lines}" "${candidate}" | cmp -s - "${main_header}"; then
  echo "❌ ERROR: the re-recorded durations file does not start with the recorder's header." >&2
  exit 1
fi
if [ "$(wc -l <"${candidate}" | tr -d ' ')" -le "${header_lines}" ]; then
  echo "❌ ERROR: the re-recorded durations file holds no entry." >&2
  exit 1
fi
# Fail closed: only grep's "no line selected" passes. A selected line is a bad line, and any
# other status is input grep could not read. -a: the input is text whatever grep makes of it.
entries_from=$((header_lines + 1))
grep_status=0
bad_line="$(tail -n "+${entries_from}" "${candidate}" | LC_ALL=C grep -Eavn "${DURATIONS_LINE_RE}")" || grep_status=$?
if [ "${grep_status}" -ne "${GREP_NO_LINE_SELECTED}" ]; then
  echo "❌ ERROR: the re-recorded durations file holds a line the recorder does not write:" >&2
  printf '%s\n' "${bad_line}" | head -n 1 >&2
  exit 1
fi
# The lines have the recorder's form; now the file is one the recorder writes. The recorder of this
# checkout says so. It reads the copy as data and writes nothing. It is the one program that parses
# the file from the other job, so it gets no token, as the comparison below gets none.
if ! env -u GH_TOKEN python3 "${REPO_ROOT}/${RECORDER_SCRIPT}" "${RECORDER_VERIFY_MODE}" "${candidate}" >/dev/null 2>&1; then
  echo "❌ ERROR: the re-recorded durations file is not one the recorder writes: its order, a path on two lines, or a number of seconds it does not record." >&2
  exit 1
fi

cp "${candidate}" "${DURATIONS_FILE}"
if git diff --quiet -- "${DURATIONS_FILE}"; then
  echo "✅ The durations file is the one main holds; nothing to open."
  exit 0
fi

# The comparison needs no token, so it gets none. It predicts for PYTHON_TEST_CI_JOBS workers when
# the environment has that (the workflow hands on the count its first comparison used, checked
# above), else for the Makefile's own number. One make, one count: every line of the report names
# the same workers, so the check for two counts below is about the report's form alone.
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
table="| Shard | Split from main's file | Split from the re-recorded file |"$'\n'"| --- | --- | --- |"
workers=""
while IFS= read -r line; do
  if [[ ! "${line}" =~ ${SHARD_LINE_RE} ]]; then
    echo "❌ ERROR: make ${COMPARE_TARGET} printed a line of a form this script does not know." >&2
    exit 1
  fi
  # Every line names the same number of workers; a report that does not is not one this script knows.
  if [ -n "${workers}" ] && [ "${workers}" != "${BASH_REMATCH[3]}" ]; then
    echo "❌ ERROR: make ${COMPARE_TARGET} printed lines for two numbers of workers." >&2
    exit 1
  fi
  workers="${BASH_REMATCH[3]}"
  table+=$'\n'"| ${BASH_REMATCH[1]} | ${BASH_REMATCH[2]} s | ${BASH_REMATCH[4]} s |"
done < <(printf '%s\n' "${report}" | sed '$d')
if [ -z "${workers}" ]; then
  echo "❌ ERROR: make ${COMPARE_TARGET} printed no shard." >&2
  exit 1
fi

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

The table gives the predicted wall seconds of each shard, with ${workers} worker(s) to a shard, as \`make ${COMPARE_TARGET}\` printed them. The two columns are the split from main's file and the split from the re-recorded file. Both columns use the re-recorded durations. A shard's wall time is not the sum of its files' seconds: the workers share the files, and the shard cannot end before its longest file does. These are predicted sweep seconds from the recorded medians; a job's step takes longer, because it also joins and reports the coverage, and one run can sit tens of seconds off the prediction.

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
open_pull_requests="$(gh api --method GET "repos/${REPOSITORY}/pulls" \
  -f "head=${REPOSITORY_OWNER}:${REFRESH_BRANCH}" -f "base=${BASE_BRANCH}" -f "state=open" \
  --jq "${PR_LIST_JQ}")"
existing=""
while read -r number head_repository; do
  if [ "${head_repository}" != "${REPOSITORY}" ]; then
    continue
  fi
  existing="${number}"
  break
done <<<"${open_pull_requests}"
if [ -n "${existing}" ]; then
  # The durations can differ from the run that opened it, so its title and description follow.
  gh pr edit "${existing}" --repo "${REPOSITORY}" --title "${PR_TITLE}" --body "${body}"
  echo "✅ Updated the branch, title and description of the open durations pull request #${existing}."
  exit 0
fi
gh pr create --repo "${REPOSITORY}" --base "${BASE_BRANCH}" --head "${REFRESH_BRANCH}" --title "${PR_TITLE}" --body "${body}"
