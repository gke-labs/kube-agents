#!/usr/bin/env bash
# Publishes an official GitHub Release for a validated GA tag and commit SHA.
# Releases strictly use pure numeric SemVer without 'v' prefix (e.g. 0.1.0, 0.2.0).
set -euo pipefail

readonly VEX_STATEMENTS_FILENAME="openvex_statements.json"
readonly VEX_RENDERER_FILENAME="release_vex.py"
readonly COSIGN_BUNDLE_SUFFIX=".bundle"

SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
REPO_ROOT="${REPO_ROOT:-$(cd "${SCRIPT_DIR}/../.." && pwd)}"
DIST_DIR="${DIST_DIR:-${REPO_ROOT}/build/dist}"

# shellcheck source=scripts/release/common.sh
source "${SCRIPT_DIR}/common.sh"

RELEASE_VERSION="${1:-${RELEASE_VERSION:-${TARGET_VERSION:-${TARGET_TAG:-}}}}"
TARGET_REPO="$(get_target_repo)"

if [ -z "${RELEASE_VERSION}" ]; then
  echo "❌ ERROR: RELEASE_VERSION is required as first argument or environment variable." >&2
  echo "Usage: $0 <RELEASE_VERSION>" >&2
  exit 1
fi

validate_pure_numeric_semver "${RELEASE_VERSION}" "Release version" || exit 1

# Single Source of Truth: Resolve commit directly from the Git tag created by tag_ga_release.sh
RELEASE_COMMIT="$(resolve_release_commit "${RELEASE_VERSION}")"

# The tag the generated notes start from. Left to pick it itself, GitHub has
# picked wrong on this repository's tag graph, where GA tags sit on stamped
# commits that never return to main: 0.4.0's notes started from 0.2.0 and
# 0.5.0's from the first commit (#1485). --notes-start-tag maps to
# previous_tag_name on the generate-notes API, which takes any existing tag.
# PREVIOUS_VERSION from the environment overrides the lookup (nothing in the
# release workflow sets it; it is for a hand run); unset, the highest GA tag
# strictly below RELEASE_VERSION in the release commit's own history is used
# (get_base_ga_tag_for_commit), so a patch cut on a release line is not where
# the next minor's notes start. With no lower tag the call goes out
# without the flag: that is right for the first release and wrong for a
# checkout that did not fetch its tags, and the script cannot tell the two
# apart locally, so it warns rather than fails.
PREVIOUS_VERSION="${PREVIOUS_VERSION:-}"
if [ -n "${PREVIOUS_VERSION}" ]; then
  validate_pure_numeric_semver "${PREVIOUS_VERSION}" "Previous version" || exit 1
  if [ "$(compare_semver "${PREVIOUS_VERSION}" "${RELEASE_VERSION}")" != "-1" ]; then
    echo "❌ ERROR: Previous version '${PREVIOUS_VERSION}' must be strictly below release version '${RELEASE_VERSION}'." >&2
    exit 1
  fi
else
  PREVIOUS_VERSION="$(get_base_ga_tag_for_commit "${RELEASE_COMMIT}" "${RELEASE_VERSION}")"
  if [ -z "${PREVIOUS_VERSION}" ]; then
    echo "⚠️ WARNING: No GA tag below '${RELEASE_VERSION}' in this checkout; GitHub will pick where the release notes start. Expected only for the first release. Otherwise the checkout is missing tags (fetch-depth: 0) or set PREVIOUS_VERSION." >&2
  fi
fi

notes_args=()
if [ -n "${PREVIOUS_VERSION}" ]; then
  notes_args+=("--notes-start-tag" "${PREVIOUS_VERSION}")
fi

# Collect distribution bundle artifacts if DIST_DIR exists
dist_files=()
if [ -d "${DIST_DIR}" ]; then
  while IFS= read -r file; do
    [ -f "${file}" ] && dist_files+=("${file}")
  done < <(find "${DIST_DIR}" -maxdepth 1 -type f | sort)
fi

echo "======================================================================"
echo "🚀 PUBLISHING GITHUB RELEASE"
echo "Release Version:   ${RELEASE_VERSION}"
echo "Release Commit:     ${RELEASE_COMMIT}"
echo "Target Repository: ${TARGET_REPO}"
echo "Notes Start Tag:   ${PREVIOUS_VERSION:-none}"
echo "Distribution Dir:  ${DIST_DIR}"
if [ "${#dist_files[@]}" -gt 0 ]; then
  echo "Release Artifacts: ${#dist_files[@]} files found to attach"
else
  echo "Release Artifacts: None found in ${DIST_DIR}"
fi
echo "======================================================================"

if ! command -v gh >/dev/null 2>&1; then
  if is_ci_pipeline; then
    echo "❌ ERROR: 'gh' CLI is mandatory in CI for creating releases but was not found in PATH." >&2
    exit 1
  else
    echo "⚠️ WARNING: 'gh' CLI not found in PATH. Dry-run: skipped GitHub release creation." >&2
    exit 0
  fi
fi

# Check if release already exists on GitHub
if gh release view "${RELEASE_VERSION}" --repo "${TARGET_REPO}" >/dev/null 2>&1; then
  if ! is_ci_pipeline; then
    echo "ℹ️ GitHub Release '${RELEASE_VERSION}' already exists for repository ${TARGET_REPO}. Idempotent skip."
    exit 0
  fi
  echo "ℹ️ GitHub Release '${RELEASE_VERSION}' already exists for repository ${TARGET_REPO}."
  # The notes call below, which refuses an OpenVEX document with no Cosign
  # bundle, runs for a new release only. The same refusal here, before any
  # upload: --clobber would otherwise publish an unsigned document.
  if [ "${#dist_files[@]}" -gt 0 ]; then
    if ! command -v python3 >/dev/null 2>&1; then
      echo "❌ ERROR: 'python3' is mandatory in CI for naming the OpenVEX document but was not found in PATH." >&2
      exit 1
    fi
    vex_name="$(python3 "${SCRIPT_DIR}/${VEX_RENDERER_FILENAME}" asset-name --version "${RELEASE_VERSION}")"
    if [ -f "${DIST_DIR}/${vex_name}" ] && [ ! -f "${DIST_DIR}/${vex_name}${COSIGN_BUNDLE_SUFFIX}" ]; then
      echo "❌ ERROR: ${DIST_DIR}/${vex_name} exists but its Cosign signature ${vex_name}${COSIGN_BUNDLE_SUFFIX} does not; nothing uploaded." >&2
      exit 1
    fi
    echo "🚀 Uploading/updating release assets to existing release '${RELEASE_VERSION}'..."
    gh release upload "${RELEASE_VERSION}" ${dist_files[@]+"${dist_files[@]}"} \
      --repo "${TARGET_REPO}" \
      --clobber
    echo "✅ Successfully uploaded ${#dist_files[@]} artifacts to existing release '${RELEASE_VERSION}'."
  else
    echo "ℹ️ No release artifacts to upload. Idempotent skip."
  fi
  exit 0
fi

# Safety Guard: Remote release creation executes exclusively inside CI
if ! is_ci_pipeline; then
  echo "⚠️ [Local Execution] Dry-run: GitHub release '${RELEASE_VERSION}' creation skipped (runs only in CI)."
  exit 0
fi

# GitHub's "latest release" pointer, said explicitly rather than left to the
# default, which is the release created most recently: a patch cut on a release
# line after a newer minor exists would otherwise become "latest" and what
# `releases/latest` and the install docs point at. Latest is the numerically
# highest GA tag, which by now includes this release.
NEWEST_GA_TAG="$(get_latest_ga_tag)"
LATEST_FLAG="--latest=true"
if [ -n "${NEWEST_GA_TAG}" ] && [ "$(compare_semver "${RELEASE_VERSION}" "${NEWEST_GA_TAG}")" = "-1" ]; then
  LATEST_FLAG="--latest=false"
  echo "ℹ️ ${RELEASE_VERSION} is below ${NEWEST_GA_TAG}; publishing without the 'latest' mark."
fi

# The "Known Issues & Security" section, rendered from the OpenVEX document in
# DIST_DIR and the statements it was generated from (release_vex.py), so the
# notes and the attached document cannot disagree. --require-signature fails
# the step when the document is there and its Cosign bundle is not. gh puts --notes-file above
# the notes GitHub generates. Only a new release gets it: the re-run path above
# leaves the body alone, since maintainers add known issues to it after the
# release.
if ! command -v python3 >/dev/null 2>&1; then
  echo "❌ ERROR: 'python3' is mandatory in CI for rendering the release notes but was not found in PATH." >&2
  exit 1
fi
release_image_args=()
while IFS= read -r img; do release_image_args+=("--release-image" "${img}"); done < <(required_release_images_for_release "${RELEASE_VERSION}")
if [ "${#release_image_args[@]}" -eq 0 ]; then
  echo "❌ ERROR: no required release images resolved for release ${RELEASE_VERSION}; release notes not rendered." >&2
  exit 1
fi
SECURITY_NOTES_FILE="$(mktemp)"
trap 'rm -f "${SECURITY_NOTES_FILE}"' EXIT
python3 "${SCRIPT_DIR}/${VEX_RENDERER_FILENAME}" notes \
  --statements "${VEX_STATEMENTS_FILE:-${SCRIPT_DIR}/${VEX_STATEMENTS_FILENAME}}" \
  --version "${RELEASE_VERSION}" \
  --release-commit "${RELEASE_COMMIT}" \
  --repo "${TARGET_REPO}" \
  --dist-dir "${DIST_DIR}" \
  --require-signature \
  "${release_image_args[@]}" > "${SECURITY_NOTES_FILE}"

gh release create "${RELEASE_VERSION}" ${dist_files[@]+"${dist_files[@]}"} \
  --repo "${TARGET_REPO}" \
  --target "${RELEASE_COMMIT}" \
  --title "Release ${RELEASE_VERSION}" \
  --notes-file "${SECURITY_NOTES_FILE}" \
  --generate-notes \
  "${LATEST_FLAG}" \
  ${notes_args[@]+"${notes_args[@]}"}

echo "✅ Successfully published GitHub Release '${RELEASE_VERSION}' for commit ${RELEASE_COMMIT:0:7}."
