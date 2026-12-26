#!/usr/bin/env bash
# Writes the images.json of one ref of this repository to a file, for
# mirror-third-party-images.yml, and checks the entries that the workflow
# copies. The workflow then runs scripts/mirror_images.sh on that file with a
# Google credential, so the file must come from this repository and an entry
# must not be able to change where a copy goes or what the copy step reads.
#
# The ref is INVENTORY_REF (the input of a dispatch), else PUBLISHED_RELEASE
# (the tag of a `release` event), else the newest release that `gh` names. It
# must be the name of exactly one branch or tag of the remote: the script asks
# the remote for `refs/heads/<ref>` and `refs/tags/<ref>` and takes no other
# kind of ref. A pull request head (`refs/pull/<n>/head`) and a bare commit can
# hold the commit of a fork, and neither is a branch or a tag, so neither is
# accepted.
#
# An entry of a copied origin (INCLUDE) must have a `name` that is one path
# segment, a string `repository` and a string `tag`. A `tagFrom` entry is
# refused: mirror_images.sh reads that file from the checkout, not from the
# ref, and no third-party entry has one.
#
# Usage: read_scan_image_inventory.sh <output-file>
# Environment: INVENTORY_REF, PUBLISHED_RELEASE, INCLUDE (required),
#   GITHUB_REPOSITORY (for the newest release), GITHUB_ENV and
#   GITHUB_STEP_SUMMARY (optional), INVENTORY_REMOTE (default `origin`).
set -euo pipefail

readonly USAGE="Usage: read_scan_image_inventory.sh <output-file>"
readonly DEFAULT_REMOTE="origin"
readonly INVENTORY_FILE="images.json"
readonly BRANCH_REF_PREFIX="refs/heads/"
readonly TAG_REF_PREFIX="refs/tags/"
# The name of a branch or a tag: no leading `-`, no character that a shell, a
# refspec or a pattern of `git ls-remote` reads as something else.
readonly REF_NAME_PATTERN='^[A-Za-z0-9][A-Za-z0-9._/-]*$'
# The same rule as ENTRY_NAME_PATTERN of scripts/mirror_images.sh, as jq reads it.
readonly ENTRY_NAME_JQ_PATTERN='^[a-z0-9][a-z0-9._-]*$'
# True when no entry of a copied origin breaks a rule of the header.
readonly ENTRY_RULES_JQ='
  ($copied | split(",")) as $origins
  | [.images[] | select(.origin as $origin | $origins | index($origin))] as $entries
  | ($entries | length) > 0
    and ($entries | all(
      (has("tagFrom") | not)
      and (.name | type == "string" and test($pattern))
      and (.repository | type == "string")
      and (.tag | type == "string")
    ))'

fail() {
  echo "::error title=Image inventory not read::$1"
  exit 1
}

OUTPUT_FILE="${1:-}"
[ -n "${OUTPUT_FILE}" ] || {
  echo "${USAGE}" >&2
  exit 1
}
INCLUDE="${INCLUDE:-}"
[ -n "${INCLUDE}" ] || fail "INCLUDE names no origin of ${INVENTORY_FILE} to copy."
REMOTE="${INVENTORY_REMOTE:-${DEFAULT_REMOTE}}"

ref="${INVENTORY_REF:-${PUBLISHED_RELEASE:-}}"
if [ -z "${ref}" ]; then
  ref="$(gh release view --repo "${GITHUB_REPOSITORY:-}" --json tagName --jq .tagName)" ||
    fail "GitHub did not give the newest release."
fi
[[ "${ref}" =~ ${REF_NAME_PATTERN} ]] || fail "'${ref}' is not the name of a branch or a tag."

# `git ls-remote` matches a pattern against the end of a ref name, and lists a
# peeled tag as a second line, so only the two exact names count.
listed="$(git ls-remote "${REMOTE}" "${BRANCH_REF_PREFIX}${ref}" "${TAG_REF_PREFIX}${ref}")" ||
  fail "The remote could not be asked for '${ref}'."
matches=()
while IFS=$'\t' read -r _ listed_ref; do
  if [ "${listed_ref}" = "${BRANCH_REF_PREFIX}${ref}" ] || [ "${listed_ref}" = "${TAG_REF_PREFIX}${ref}" ]; then
    matches+=("${listed_ref}")
  fi
done <<<"${listed}"
case "${#matches[@]}" in
  1) ;;
  0) fail "'${ref}' is not a branch or a tag of this repository. A pull request head and a commit are not accepted." ;;
  *) fail "'${ref}' is a branch and a tag of this repository; the script does not choose." ;;
esac
full_ref="${matches[0]}"

git fetch --quiet --no-tags --depth 1 "${REMOTE}" "${full_ref}" ||
  fail "'${full_ref}' could not be fetched."
git show "FETCH_HEAD:${INVENTORY_FILE}" >"${OUTPUT_FILE}" ||
  fail "'${full_ref}' has no ${INVENTORY_FILE}."

jq -e --arg copied "${INCLUDE}" --arg pattern "${ENTRY_NAME_JQ_PATTERN}" "${ENTRY_RULES_JQ}" "${OUTPUT_FILE}" >/dev/null || {
  rm -f "${OUTPUT_FILE}"
  fail "${INVENTORY_FILE} at '${full_ref}' has no '${INCLUDE}' entry, or one with a tagFrom, with a name that is not one path segment, or with no repository or tag."
}

if [ -n "${GITHUB_ENV:-}" ]; then
  echo "IMAGES_JSON=${OUTPUT_FILE}" >>"${GITHUB_ENV}"
fi
if [ -n "${GITHUB_STEP_SUMMARY:-}" ]; then
  echo "Image inventory: \`${INVENTORY_FILE}\` at \`${full_ref}\`" >>"${GITHUB_STEP_SUMMARY}"
fi
echo "Image inventory: ${INVENTORY_FILE} at ${full_ref} -> ${OUTPUT_FILE}"
