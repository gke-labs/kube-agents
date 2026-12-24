#!/usr/bin/env bash
# Generates the release's OpenVEX v0.2.0 document from scripts/release/openvex_statements.json
# into DIST_DIR, naming each affected release image by the digest its release tag resolves to.
# A release no statement applies to gets no document (OpenVEX requires at least one statement).
set -euo pipefail

readonly VEX_STATEMENTS_FILENAME="openvex_statements.json"
readonly VEX_RENDERER_FILENAME="release_vex.py"
readonly VEX_TIMESTAMP_FORMAT="%Y-%m-%dT%H:%M:%SZ"
# The registry's own digest of the manifest a tag names, and its shape.
readonly MANIFEST_DIGEST_FORMAT='{{.Manifest.Digest}}'
readonly MANIFEST_DIGEST_REGEX='^sha256:[0-9a-f]{64}$'

SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
REPO_ROOT="$(cd "${SCRIPT_DIR}/../.." && pwd)"

# shellcheck source=scripts/release/common.sh
source "${SCRIPT_DIR}/common.sh"

TAG_NAME="${1:-${TAG_NAME:-${GITHUB_REF_NAME:-}}}"
DIST_DIR="${DIST_DIR:-${REPO_ROOT}/build/dist}"
# The statements are read from the checkout the release runs from, so an entry
# removed there is gone from the next release at once. The checkout can be
# ahead of the commit the images were built from, and a statement can depend on
# a change that commit does not have, so release_vex.py keeps only the entries
# the release commit's own copy of the file carries too (--release-commit).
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

# The digest the registry reports for an image reference, or a failure. Unlike
# get_image_manifest_digest in common.sh, this has no fallback that hashes the
# manifest text locally: such a hash can name no image, and the digest here is
# published in a signed statement.
# Arguments: $1 = image reference
published_manifest_digest() {
  local img="${1:-}" digest=""
  command -v docker >/dev/null 2>&1 || return 1
  digest="$(docker buildx imagetools inspect --format "${MANIFEST_DIGEST_FORMAT}" "${img}" 2>/dev/null)" || return 1
  [[ "${digest}" =~ ${MANIFEST_DIGEST_REGEX} ]] || return 1
  echo "${digest}"
}

echo "======================================================================"
echo "🛡️ GENERATING RELEASE OPENVEX DOCUMENT"
echo "Tag Name:     ${TAG_NAME}"
echo "Statements:   ${VEX_STATEMENTS_FILE}"
echo "Destination:  ${DIST_DIR}"
echo "======================================================================"

# The release commit: RELEASE_COMMIT when the caller names it (the bundle step
# passes the commit it packages), else the release tag's. Without one no
# statement is confirmed for the release, and the document's time is the run's.
release_commit="${RELEASE_COMMIT:-}"
if [ -z "${release_commit}" ]; then
  release_commit="$(resolve_release_commit "${TAG_NAME}" 2>/dev/null || true)"
fi

release_image_args=()
known_image_args=()
while IFS= read -r img; do
  release_image_args+=("--release-image" "${img}")
  known_image_args+=("--known-image" "${img}")
done < <(required_release_images_for_release "${TAG_NAME}")
if [ "${#release_image_args[@]}" -eq 0 ]; then
  echo "❌ ERROR: no required release images resolved for release ${TAG_NAME}; no OpenVEX document generated." >&2
  exit 1
fi

# A statement may name any image this checkout, the release itself, or
# RETIRED_RELEASE_IMAGES lists: an older line ships a different image set than
# main (or a retired image such as replay-proxy on pre-0.65.0 lines), and a
# statement for an image not in the release is left out of that line's document,
# not refused. Any other name is a mistake, and fails here instead of being
# skipped.
for img in "${REQUIRED_RELEASE_IMAGES[@]}" ${RETIRED_RELEASE_IMAGES[@]+"${RETIRED_RELEASE_IMAGES[@]}"}; do
  known_image_args+=("--known-image" "${img}")
done
release_vex validate --statements "${VEX_STATEMENTS_FILE}" "${known_image_args[@]}"

# The images the statements name are the only ones whose digests are needed.
affected_lines="$(release_vex images --statements "${VEX_STATEMENTS_FILE}" --version "${TAG_NAME}" --release-commit "${release_commit}" "${release_image_args[@]}")"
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
      if ! digest="$(published_manifest_digest "${img_ref}")"; then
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
if [ -z "${vex_timestamp}" ] && [ -n "${release_commit}" ]; then
  vex_timestamp="$(TZ=UTC git log -1 --format=%cd --date="format-local:${VEX_TIMESTAMP_FORMAT}" "${release_commit}" 2>/dev/null || true)"
fi
if [ -z "${vex_timestamp}" ]; then
  vex_timestamp="$(date -u +"${VEX_TIMESTAMP_FORMAT}")"
fi

mkdir -p "${DIST_DIR}"
release_vex document \
  --statements "${VEX_STATEMENTS_FILE}" \
  --version "${TAG_NAME}" \
  --release-commit "${release_commit}" \
  --repo "$(get_target_repo)" \
  --timestamp "${vex_timestamp}" \
  --dist-dir "${DIST_DIR}" \
  "${release_image_args[@]}" \
  ${image_ref_args[@]+"${image_ref_args[@]}"}
