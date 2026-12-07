#!/usr/bin/env bash
# Generates the release's OpenVEX v0.2.0 document from scripts/release/openvex_statements.json
# into DIST_DIR, naming each affected release image by the digest its release tag resolves to.
# A release no statement applies to gets no document (OpenVEX requires at least one statement).
set -euo pipefail

readonly VEX_STATEMENTS_FILENAME="openvex_statements.json"
readonly VEX_RENDERER_FILENAME="release_vex.py"
readonly VEX_TIMESTAMP_FORMAT="%Y-%m-%dT%H:%M:%SZ"

SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
REPO_ROOT="$(cd "${SCRIPT_DIR}/../.." && pwd)"

# shellcheck source=scripts/release/common.sh
source "${SCRIPT_DIR}/common.sh"

TAG_NAME="${1:-${TAG_NAME:-${GITHUB_REF_NAME:-}}}"
DIST_DIR="${DIST_DIR:-${REPO_ROOT}/build/dist}"
# The statements are read from the checkout the release runs from, not from the
# release commit: an assessment made after the candidate was cut still holds
# for the images that candidate built.
VEX_STATEMENTS_FILE="${VEX_STATEMENTS_FILE:-${SCRIPT_DIR}/${VEX_STATEMENTS_FILENAME}}"

if [ -z "${TAG_NAME}" ]; then
  echo "❌ ERROR: TAG_NAME must be specified as first argument or environment variable." >&2
  exit 1
fi

validate_pure_numeric_semver "${TAG_NAME}" "Release tag" || exit 1

if ! command -v python3 >/dev/null 2>&1; then
  if is_ci_pipeline; then
    echo "❌ ERROR: 'python3' is mandatory in CI for OpenVEX generation but not found in PATH." >&2
    exit 1
  else
    echo "⚠️ WARNING: 'python3' is not found in PATH. Skipping local OpenVEX generation." >&2
    exit 0
  fi
fi

release_vex() {
  python3 "${SCRIPT_DIR}/${VEX_RENDERER_FILENAME}" "$@"
}

echo "======================================================================"
echo "🛡️ GENERATING RELEASE OPENVEX DOCUMENT"
echo "Tag Name:     ${TAG_NAME}"
echo "Statements:   ${VEX_STATEMENTS_FILE}"
echo "Destination:  ${DIST_DIR}"
echo "======================================================================"

release_vex validate --statements "${VEX_STATEMENTS_FILE}"

release_image_args=()
while IFS= read -r img; do release_image_args+=("--release-image" "${img}"); done < <(required_release_images_for_release "${TAG_NAME}")
if [ "${#release_image_args[@]}" -eq 0 ]; then
  echo "❌ ERROR: no required release images resolved for release ${TAG_NAME}; no OpenVEX document generated." >&2
  exit 1
fi

# The images the statements name are the only ones whose digests are needed.
affected_lines="$(release_vex images --statements "${VEX_STATEMENTS_FILE}" "${release_image_args[@]}")"
affected_images=()
while IFS= read -r img; do
  [ -n "${img}" ] && affected_images+=("${img}")
done <<<"${affected_lines}"

# One product per registry the release is published to, so the document matches
# the image wherever an operator pulled it from.
image_ref_args=()
if [ "${#affected_images[@]}" -gt 0 ]; then
  release_registry_lines="$(release_registry_prefixes)"
  while IFS= read -r release_registry; do
    for img in "${affected_images[@]}"; do
      img_ref="${release_registry}/${img}:${TAG_NAME}"
      if ! digest="$(get_image_manifest_digest "${img_ref}")"; then
        if is_ci_pipeline; then
          echo "❌ ERROR: Cannot resolve the digest of ${img_ref}; no OpenVEX document generated." >&2
          exit 1
        else
          echo "⚠️ WARNING: Cannot resolve the digest of ${img_ref} locally. Skipping local OpenVEX generation." >&2
          exit 0
        fi
      fi
      echo "  • ${img_ref} is ${digest}"
      image_ref_args+=("--image-ref" "${img}=${release_registry}/${img}@${digest}")
    done
  done <<<"${release_registry_lines}"
fi

# The document's time: BUILD_DATE when the caller sets one, else the release
# commit's own date, so a re-run for the same release writes the same bytes.
vex_timestamp="${BUILD_DATE:-}"
if [ -z "${vex_timestamp}" ]; then
  release_commit="$(resolve_release_commit "${TAG_NAME}" 2>/dev/null || true)"
  if [ -n "${release_commit}" ]; then
    vex_timestamp="$(TZ=UTC git log -1 --format=%cd --date="format-local:${VEX_TIMESTAMP_FORMAT}" "${release_commit}" 2>/dev/null || true)"
  fi
fi
if [ -z "${vex_timestamp}" ]; then
  vex_timestamp="$(date -u +"${VEX_TIMESTAMP_FORMAT}")"
fi

mkdir -p "${DIST_DIR}"
release_vex document \
  --statements "${VEX_STATEMENTS_FILE}" \
  --version "${TAG_NAME}" \
  --repo "$(get_target_repo)" \
  --timestamp "${vex_timestamp}" \
  --dist-dir "${DIST_DIR}" \
  "${release_image_args[@]}" \
  ${image_ref_args[@]+"${image_ref_args[@]}"}
