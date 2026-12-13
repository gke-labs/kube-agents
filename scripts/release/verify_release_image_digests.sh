#!/usr/bin/env bash
# Checks that each shipped profile image digest the stamped release commit
# records (charts/kube-agents/release-digests.yaml) is what the promoted
# <registry prefix>/<image>:<version> names (verify_release_image_digests in
# common.sh). Run after promotion: a mismatch, or a release commit with no
# digest file, fails the release before its chart is published.
# Releases strictly use pure numeric SemVer without 'v' prefix (e.g. 0.1.0, 0.2.0).
set -euo pipefail

SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
# shellcheck source=scripts/release/common.sh
source "${SCRIPT_DIR}/common.sh"

RELEASE_VERSION="${1:-${RELEASE_VERSION:-}}"

if [ -z "${RELEASE_VERSION}" ]; then
  echo "❌ ERROR: RELEASE_VERSION is required as first argument or environment variable." >&2
  echo "Usage: $0 <RELEASE_VERSION>" >&2
  exit 1
fi

validate_pure_numeric_semver "${RELEASE_VERSION}" "Release version" || exit 1

# The tag's own commit: the stamped release commit, which carries the file.
RELEASE_TAG_COMMIT="$(resolve_release_commit "${RELEASE_VERSION}")"

echo "======================================================================"
echo "📌 VERIFYING RELEASE PROFILE IMAGE DIGESTS"
echo "Release Commit:  ${RELEASE_TAG_COMMIT}"
echo "Release Version:  ${RELEASE_VERSION}"
echo "======================================================================"

verify_release_image_digests "${RELEASE_VERSION}" "${RELEASE_TAG_COMMIT}"
