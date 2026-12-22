#!/usr/bin/env bash
# Opens the pull request that moves the upgrade-table fragments a release just shipped into the table.
#
#   RELEASE_VERSION=0.30.0 GH_TOKEN=<release bot token> scripts/release/open_upgrade_relabel_pr.sh
#
# Run by release-publish.yml after it tags RELEASE_VERSION, from a full clone of main with the tags
# fetched. scripts/relabel_upgrade_table_pending.py moves each fragment under docs/upgrade-pending/
# that a release contains into the upgrade page's breaking-changes table as a row labelled with that
# release, by the rule `make docs-check-upgrade-releases` checks, deletes the fragment, adds the row's
# entry to docs/upgrade-table-traces.txt and puts the table back in newest-first order (#8356), so the
# check on main is not left failing until someone moves them by hand. It stages every file it
# changes, and this commits what is staged. It also dates, in scripts/release/release-dates.txt, every GA
# tag that file lacks. With no fragment to move and every release dated it changes nothing. Otherwise it
# pushes the change to one fixed branch and opens a pull request
# against main, or updates the branch, title and description of the one already open (a re-run, or a
# later release while the first is unmerged). The pull request still needs a reviewer: this writes no
# commit to main itself.
set -euo pipefail

SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
# shellcheck source=scripts/release/common.sh
source "${SCRIPT_DIR}/common.sh"

RELEASE_VERSION="${1:-${RELEASE_VERSION:-}}"
if [ -z "${RELEASE_VERSION}" ]; then
  echo "❌ ERROR: RELEASE_VERSION is required as an argument or environment variable." >&2
  exit 1
fi
validate_pure_numeric_semver "${RELEASE_VERSION}" "Release version" || exit 1

REPO_ROOT="$(git rev-parse --show-toplevel)"
readonly REPO_ROOT
readonly UPGRADE_PAGE="docs/site/src/content/docs/install/upgrade.md"
# The publish date of each GA release, which upgrade.sh reads to hold a move to the upgrade window.
readonly RELEASE_DATES_FILE="scripts/release/release-dates.txt"
readonly BASE_BRANCH="main"
# One branch for every release, not one per release: a release cut while an earlier relabel pull request
# is still open finds it and updates it, rather than opening a second for the same rows. Not under
# release/: the kube-agents-release-lines ruleset guards refs/heads/release/** for the lines.
readonly RELABEL_BRANCH="relabel-upgrade-table/pending"
# The version CI's prettier check pins (.github/workflows/prettier.yml).
readonly PRETTIER_VERSION="3.9.6"
# Bot user ID 324943056 for kube-agents-release-bot[bot] so GitHub links commits to the App.
readonly GIT_USER_NAME="${GIT_USER_NAME:-kube-agents-release-bot[bot]}"
readonly GIT_USER_EMAIL="${GIT_USER_EMAIL:-324943056+kube-agents-release-bot[bot]@users.noreply.github.com}"

cd "${REPO_ROOT}"

# Neither the relabel nor prettier (fetched from npm) needs the token, so neither gets it.
relabelled="$(env -u GH_TOKEN python3 scripts/relabel_upgrade_table_pending.py)"

# Every GA tag the dates file lacks, dated by its tag (UTC), which is when the release job made it: this
# release, and any earlier one whose relabel pull request was replaced before it merged.
dated=""
if [ -f "${RELEASE_DATES_FILE}" ]; then
  dated="$(TZ=UTC git for-each-ref --format='%(refname:short) %(creatordate:format-local:%Y-%m-%d)' refs/tags |
    grep -E '^[0-9]+\.[0-9]+\.[0-9]+ ' |
    awk 'FILENAME != "-" { if ($0 !~ /^#/) listed[$1] = 1; next } !($1 in listed)' "${RELEASE_DATES_FILE}" - |
    sort -t. -k1,1n -k2,2n -k3,3n || true)"
  if [ -n "${dated}" ]; then
    {
      grep '^#' "${RELEASE_DATES_FILE}" || true
      { grep -v -e '^#' -e '^$' "${RELEASE_DATES_FILE}" || true; printf '%s\n' "${dated}"; } | sort -t. -k1,1n -k2,2n -k3,3n
    } >"${RELEASE_DATES_FILE}.new"
    mv -- "${RELEASE_DATES_FILE}.new" "${RELEASE_DATES_FILE}"
    git add -- "${RELEASE_DATES_FILE}"
  fi
fi

if [ -z "${relabelled}" ] && [ -z "${dated}" ]; then
  echo "✅ No upgrade-table fragment is in a release, and every release has its date; nothing to relabel."
  exit 0
fi

# The upgrade table itself is out of Prettier (prettier-ignore, #6286), so this formats the rest of the page
# only; the moved rows stay as the relabel wrote them.
if [ -n "${relabelled}" ]; then
  env -u GH_TOKEN npx --yes "prettier@${PRETTIER_VERSION}" --write "${UPGRADE_PAGE}" >/dev/null
  git add -- "${UPGRADE_PAGE}"
fi

if git diff --cached --quiet; then
  echo "✅ The relabel left the page unchanged; nothing to open."
  exit 0
fi

# The commit below takes the whole index, so only the relabel's own files may be in it: the page, the
# fragments it moved, the traces file and the dates file. Anything else staged, by a later step or a dirty checkout,
# stops the run rather than riding into the bot's pull request.
unexpected="$(git diff --cached --name-only | grep -v -x -e "${UPGRADE_PAGE}" -e 'docs/upgrade-table-traces.txt' -e "${RELEASE_DATES_FILE}" | grep -v '^docs/upgrade-pending/' || true)"
if [[ -n "${unexpected}" ]]; then
  echo "❌ Staged files outside the relabel's own, refusing to commit them:" >&2
  printf '   %s\n' ${unexpected} >&2
  exit 1
fi

# A change cell can hold its own code span, so a cell with a backtick is fenced with two.
rows=""
releases=""
[ -z "${relabelled}" ] || rows="$(printf '%s\n' "${relabelled}" | awk -F '\t' '{f = index($2, "`") ? "``" : "`"; s = index($2, "`") ? " " : ""; printf "- %s%s%s%s%s → %s\n", f, s, $2, s, f, $1}')"
# The releases the rows are labelled with, which are not always RELEASE_VERSION: a fragment an earlier
# release shipped, still in place because its relabel has not merged, takes that release.
[ -z "${relabelled}" ] || releases="$(printf '%s\n' "${relabelled}" | cut -f1 | sort -u -t. -k1,1n -k2,2n -k3,3n | paste -sd, - | sed 's/,/, /g')"
dated_releases="$(printf '%s\n' "${dated}" | cut -d' ' -f1 | paste -sd, - | sed 's/,/, /g')"
dated_rows="$(printf '%s\n' "${dated}" | awk 'NF { printf "- %s: %s\n", $1, $2 }')"
if [ -n "${relabelled}" ]; then
  pr_title="docs(upgrade): move the pending rows ${releases} shipped into the table"
else
  pr_title="docs(release): record the publish date of ${dated_releases}"
fi
commit_message="${pr_title}"

git switch -C "${RELABEL_BRANCH}"
# Set GIT_AUTHOR_*/GIT_COMMITTER_* inline so caller env and author.*/committer.* git config cannot override.
GIT_AUTHOR_NAME="${GIT_USER_NAME}" \
  GIT_AUTHOR_EMAIL="${GIT_USER_EMAIL}" \
  GIT_COMMITTER_NAME="${GIT_USER_NAME}" \
  GIT_COMMITTER_EMAIL="${GIT_USER_EMAIL}" \
  git commit --quiet -m "${commit_message}"
# The branch is this script's own, one for every release, so a re-run replaces it. The checkout keeps no
# credentials (persist-credentials: false); the token is handed to this one push as a header.
push_auth=()
if [ -n "${GH_TOKEN:-}" ]; then
  push_auth=(-c "http.https://github.com/.extraheader=AUTHORIZATION: basic $(printf 'x-access-token:%s' "${GH_TOKEN}" | base64 | tr -d '\n')")
fi
git ${push_auth[@]+"${push_auth[@]}"} push --force origin "HEAD:refs/heads/${RELABEL_BRANCH}"

summary=""
why=""
changed=""
if [ -n "${relabelled}" ]; then
  summary="These upgrade-table fragments under \`docs/upgrade-pending/\` still showed as \`pending\` rows, though a release now contains each. This change moves each into the upgrade page's breaking-changes table, labelled with the first release that contains it. Merging it moves them before main's Documentation Checks starts failing, 48 hours after the release."
  why="Until the fragments are moved, \`make docs-check-upgrade-releases\` (Documentation Checks) fails on every push to main once the release is 48 hours old."
  changed="\`${UPGRADE_PAGE}\`: each fragment below is added to the breaking-changes table as a row labelled with its release, by the rule that check uses (\`scripts/relabel_upgrade_table_pending.py\`), and the table's rows go back in newest-first order, which the check also holds it to. The change stays inside the breaking-changes table, which is out of \`prettier\` (\`prettier-ignore\`), so no other row of it changes. Each fragment file is deleted, and \`docs/upgrade-table-traces.txt\` gains an entry naming the commit that shipped it.

${rows}"
fi
if [ -n "${dated}" ]; then
  records="This change records"
  [ -z "${summary}" ] || records="${summary} This change also records"
  summary="${records} the publish date of ${dated_releases} in \`${RELEASE_DATES_FILE}\`, which \`upgrade.sh\` reads to hold an upgrade to the 30-day upgrade window."
  why="${why:+${why} }Until a release's date is recorded, \`upgrade.sh\` does not check an upgrade from it against the window."
  changed="${changed:+${changed}

}\`${RELEASE_DATES_FILE}\`: each release below, dated by its tag (UTC), is added in version order.

${dated_rows}"
fi

testing=""
live="Not live-tested: a documentation table, with no runtime effect."
ux=""
risk="Documentation only. Revert by reverting the commit."
if [ -n "${relabelled}" ]; then
  testing="The release job ran \`scripts/relabel_upgrade_table_pending.py\` and then \`prettier@${PRETTIER_VERSION}\` on the page. Documentation Checks on this pull request run \`make docs-check-upgrade-releases\` on the result."
  ux="The page keeps its structure. In the breaking-changes table, the rows above change from \`pending\` to a release number, and rows can move to keep the table newest first."
fi
if [ -n "${dated}" ]; then
  testing="${testing:+${testing} }The release job read each release's date from its tag (UTC). \`tests/test_upgrade_script.py\` checks the dates file's format and order."
  ux="${ux:+${ux} }\`upgrade.sh\` from a release that ships this dates file checks an upgrade from each release above against the 30-day upgrade window."
  if [ -n "${relabelled}" ]; then
    live="Not live-tested: a documentation table and a dates file, neither read by a running installation."
  else
    live="Not live-tested: a dates file, which no running installation reads."
  fi
  risk="A dates file that \`upgrade.sh\` reads: a wrong date can refuse an upgrade from that release, or let one through. Each date is the release tag's own. ${risk/Documentation only. /}"
fi

self_review_rule=""
[ -z "${relabelled}" ] || self_review_rule="The script that wrote the cells applies the same rule as the check that reads them. "
[ -z "${dated}" ] || self_review_rule="${self_review_rule}Each date is its release tag's own (UTC). "

# The body answers every section of .github/PULL_REQUEST_TEMPLATE.md: the review bot holds a
# description to each heading, and a section left out opens a thread that keeps the pull request out
# of the merge queue. tests/test_open_upgrade_relabel_pr.py reads this body against the template.
# read, not $(cat <<EOF): bash 3.2 misparses an apostrophe in a here-document inside $(...).
IFS= read -r -d '' body <<EOF || true
## Summary

${summary}

## Why This Change

${why}

## What Changed

${changed}

## Context

Written by the release workflow after it tagged ${RELEASE_VERSION} (#5673). A later release updates this pull request, rather than opening another, while it is open. \`scripts/release/open_upgrade_relabel_pr.sh\` wrote the change and this description; no person and no AI agent did. The script rewrites this description on each run, so an edit made here by hand does not survive the next release.

## Bug Fix: Preventing Recurrence

Not a bug fix. The relabel is the routine step after a release.

## Testing

${testing}

### Live validation

${live}

### UX change

- [x] No user-visible change

${ux}

## Self-Review

No review pass ran: a script wrote this change, so no author exists to review it. ${self_review_rule}The reviewer is the first reader: confirm that the diff touches only the breaking-changes table on \`${UPGRADE_PAGE}\`, the deleted fragment files under \`docs/upgrade-pending/\`, \`docs/upgrade-table-traces.txt\` and \`${RELEASE_DATES_FILE}\` (the only paths the script lets into its commit), and that Documentation Checks pass.

## Roster Admission

Not a roster admission.

## Risk & Rollout

${risk}
EOF

existing="$(gh pr list --base "${BASE_BRANCH}" --head "${RELABEL_BRANCH}" --state open --json number --jq '.[0].number // empty')"
if [ -n "${existing}" ]; then
  # The rows and the releases can differ from the run that opened it, so its title and description follow.
  gh pr edit "${existing}" --title "${pr_title}" --body "${body}"
  echo "✅ Updated the branch, title and description of the open relabel pull request #${existing}."
  exit 0
fi
gh pr create --base "${BASE_BRANCH}" --head "${RELABEL_BRANCH}" --title "${pr_title}" --body "${body}"
