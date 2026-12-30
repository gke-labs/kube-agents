#!/usr/bin/env bash
# Advisory presubmit check: does every image a pull request adds to
# REQUIRED_RELEASE_IMAGES already have a public GHCR package?
#
# The GA promote (promote_release_images.sh, in release-publish.yml) pushes each
# required image to GHCR with the workflow's GITHUB_TOKEN. That token can push
# to a package that exists and grants this repository write access, but it
# cannot create a package in the org: only an org admin can. So an image added
# to the list before its package exists fails the daily release at the promote
# (0.68.0, #11146 / #11280). This check names such an image on the pull request
# that adds it, while there is still time for an admin to create the package.
#
# It probes GHCR anonymously, the way an install pulls: the token endpoint
# issues a pull token for a package that exists and is public, tags or not, and
# answers 403 for one that is missing or private. A private release package is
# broken for installs too, so both are reported. What no anonymous probe can
# see is whether the package grants gke-labs/kube-agents write access ("Manage
# Actions access"), which the promote also needs; the warning names that step.
#
# Advisory: it always exits 0. A missing package is a GitHub Actions warning
# annotation; a probe that could not get an answer (an outage, a rate limit) is
# a notice that says the package was not checked. Making it a required check is
# a separate decision.
#
# Usage: check_new_release_image_packages.sh <base-commit>
#   Compares REQUIRED_RELEASE_IMAGES at <base-commit> with this checkout's
#   scripts/release/common.sh and probes only the names the checkout adds.
#   With no base commit, or one whose list cannot be read, it checks nothing
#   and says why.

set -euo pipefail

SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
# shellcheck source=scripts/release/common.sh
source "${SCRIPT_DIR}/common.sh"

# The GHCR namespace release images are promoted under.
readonly GHCR_PACKAGE_NAMESPACE="${DEFAULT_REGISTRY_PREFIX#"${GHCR_REGISTRY_HOST}"/}"
readonly HTTP_STATUS_FORBIDDEN="403"
readonly GHCR_ADMIN_STEPS="an org admin should create the GHCR package, make it public, and grant gke-labs/kube-agents write access under 'Manage Actions access'"

# What GHCR says about a package, anonymously: `exists` (a pull token was
# issued), `missing` (the token endpoint answered 403: no such package, or a
# private one) or `unknown` (no answer, or any other status). Always exits 0.
# Arguments: $1 = image name under GHCR_PACKAGE_NAMESPACE
ghcr_package_status() {
  local name="${1}" http_code
  if ! http_code="$(curl -sS --retry 2 \
    --connect-timeout "${REGISTRY_PROBE_CONNECT_TIMEOUT_SECONDS}" \
    --max-time "${REGISTRY_PROBE_MAX_TIME_SECONDS}" \
    -o /dev/null -w '%{http_code}' \
    "https://${GHCR_REGISTRY_HOST}/token?scope=repository:${GHCR_PACKAGE_NAMESPACE}/${name}:pull&service=${GHCR_REGISTRY_HOST}" 2>/dev/null)"; then
    echo "unknown"
    return 0
  fi
  case "${http_code}" in
    "${HTTP_STATUS_OK}") echo "exists" ;;
    "${HTTP_STATUS_FORBIDDEN}") echo "missing" ;;
    *) echo "unknown" ;;
  esac
}

main() {
  local base="${1:-}" base_text base_names head_names added name status message
  if [ -z "${base}" ]; then
    echo "ℹ️ No base commit: not a pull request, so no new release images to check."
    return 0
  fi
  if ! base_text="$(git show "${base}:${REQUIRED_RELEASE_IMAGES_PATH}" 2>/dev/null)" ||
    ! base_names="$(required_release_images_in_text <<<"${base_text}")"; then
    echo "::notice title=GHCR package check::could not read ${REQUIRED_RELEASE_IMAGES_NAME} at ${base:0:7}; nothing checked."
    return 0
  fi
  if ! head_names="$(required_release_images_in_text <"${REPO_ROOT}/${REQUIRED_RELEASE_IMAGES_PATH}")"; then
    echo "::notice title=GHCR package check::could not read this checkout's ${REQUIRED_RELEASE_IMAGES_NAME}; nothing checked."
    return 0
  fi
  added="$(comm -13 <(sort <<<"${base_names}") <(sort <<<"${head_names}"))"
  if [ -z "${added}" ]; then
    echo "ℹ️ This change adds no release image."
    return 0
  fi
  while IFS= read -r name; do
    status="$(ghcr_package_status "${name}")"
    case "${status}" in
      exists)
        echo "✅ ${GHCR_REGISTRY_HOST}/${GHCR_PACKAGE_NAMESPACE}/${name}: the package exists and is public. The release also needs it to grant gke-labs/kube-agents write access, which this check cannot see."
        ;;
      missing)
        message="${GHCR_REGISTRY_HOST}/${GHCR_PACKAGE_NAMESPACE}/${name} is a new release image with no public GHCR package. The release promote cannot create one, so the daily release will fail at it: ${GHCR_ADMIN_STEPS}."
        echo "::warning title=GHCR package missing::${message}"
        # An annotation on a green job is easy to miss; the run summary is not.
        if [ -n "${GITHUB_STEP_SUMMARY:-}" ]; then
          printf -- '- :warning: %s\n' "${message}" >>"${GITHUB_STEP_SUMMARY}"
        fi
        ;;
      *)
        echo "::notice title=GHCR package check::${GHCR_REGISTRY_HOST}/${GHCR_PACKAGE_NAMESPACE}/${name} could not be checked (GHCR did not answer, or answered something other than 200 or 403)."
        ;;
    esac
  done <<<"${added}"
  return 0
}

main "$@"
