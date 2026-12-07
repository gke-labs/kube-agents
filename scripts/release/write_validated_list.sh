#!/usr/bin/env bash
# Writes validated-capabilities.json and attaches it to the GA release that was just published:
# the suite cases the validated-capabilities lane validated on the newest GA release it had
# graded when this release was cut (so, for a release cut in the week, the last weekend's list).
# The file's `release`, `commit` and `builds` name that release and its lane builds: the lane
# grades a release only after it is published, so a file never describes the release it sits on.
#
# Report-only: nothing reads the file yet, so this never decides whether a release goes out. It
# runs in its own job after the release is published, and on any failure it writes no file and
# exits 1 with a warning annotation (a partial read is never turned into a list: a build that
# was not read could hold the safety violation that vetoes a case). It writes no file, and exits
# 0, for a release that is not the newest GA tag: a patch on an older line carries no list.
#
# Needs a gcloud login that can read the lane's logs bucket (github-actions@kube-agents-prow) and,
# in CI, GH_TOKEN with contents: write. The reader is scripts/eval_dashboard/validated_capabilities_list.py.
set -euo pipefail

SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
REPO_ROOT="${REPO_ROOT:-$(cd "${SCRIPT_DIR}/../.." && pwd)}"
DIST_DIR="${DIST_DIR:-${REPO_ROOT}/build/dist}"
PYTHON="${PYTHON:-python3}"

# shellcheck source=scripts/release/common.sh
source "${SCRIPT_DIR}/common.sh"

readonly READER="${REPO_ROOT}/scripts/eval_dashboard/validated_capabilities_list.py"
readonly LIST_FILE="validated-capabilities.json"
# The newest graded release may be at most this many GA releases behind the one being published.
# The lane grades weekly and a GA release is cut daily, so two weeks is about 14 releases; a
# longer gap means the lane has stopped, and an old verdict on a new release misleads.
readonly MAX_RELEASES_BEHIND=14

RELEASE_VERSION="${1:-${RELEASE_VERSION:-}}"
if [ -z "${RELEASE_VERSION}" ]; then
  echo "❌ ERROR: RELEASE_VERSION is required as first argument or environment variable." >&2
  exit 1
fi
validate_pure_numeric_semver "${RELEASE_VERSION}" "Release version" || exit 1

WORK_DIR="$(mktemp -d)"
trap 'rm -rf "${WORK_DIR}"' EXIT

not_written() {
  echo "::warning::The validated list was not written (${1}); release ${RELEASE_VERSION} has no ${LIST_FILE}." >&2
  exit 1
}

NEWEST_GA_TAG="$(get_latest_ga_tag)"
if [ -n "${NEWEST_GA_TAG}" ] && [ "$(compare_semver "${RELEASE_VERSION}" "${NEWEST_GA_TAG}")" = "-1" ]; then
  echo "ℹ️ ${RELEASE_VERSION} is below ${NEWEST_GA_TAG}; a patch on an older line carries no validated list."
  exit 0
fi

"${PYTHON}" "${READER}" fetch --out-dir "${WORK_DIR}/lane" --newest-release \
  || not_written "reading the lane's builds failed"
"${PYTHON}" "${READER}" write --lane-dir "${WORK_DIR}/lane" --out "${WORK_DIR}/${LIST_FILE}" \
  || not_written "the lane has no usable build"

GRADED_RELEASE="$("${PYTHON}" -c 'import json, sys; print(json.load(open(sys.argv[1]))["release"])' "${WORK_DIR}/${LIST_FILE}")" \
  || not_written "the written file is unreadable"
git rev-parse -q --verify "refs/tags/${GRADED_RELEASE}" >/dev/null \
  || not_written "the lane's newest graded release ${GRADED_RELEASE} is not a tag here"
RELEASES_BEHIND="$(git tag -l --sort=version:refname '[0-9]*' | grep -E "${GA_TAG_SHAPE_REGEX}" \
  | awk -v from="${GRADED_RELEASE}" 'seen { n++ } $0 == from { seen = 1 } END { print n + 0 }')"
if [ "${RELEASES_BEHIND}" -gt "${MAX_RELEASES_BEHIND}" ]; then
  not_written "the lane's newest graded release ${GRADED_RELEASE} is ${RELEASES_BEHIND} releases behind"
fi

# Placed only after the reader succeeded and the checks passed, so a failure or a kill never
# leaves a partial file.
mkdir -p "${DIST_DIR}"
mv "${WORK_DIR}/${LIST_FILE}" "${DIST_DIR}/${LIST_FILE}"
echo "✅ Wrote ${DIST_DIR}/${LIST_FILE} (verdict of release ${GRADED_RELEASE}, for release ${RELEASE_VERSION})"

if ! is_ci_pipeline; then
  echo "⚠️ [Local Execution] Dry-run: ${LIST_FILE} not attached to a release (runs only in CI)."
  exit 0
fi
# --clobber: a rerun of the release replaces the asset with the list of the day, the same as
# publish_github_release.sh does for the other assets.
gh release upload "${RELEASE_VERSION}" "${DIST_DIR}/${LIST_FILE}" --repo "$(get_target_repo)" --clobber \
  || not_written "attaching the file to release ${RELEASE_VERSION} failed"
echo "✅ Attached ${LIST_FILE} to release ${RELEASE_VERSION}"
