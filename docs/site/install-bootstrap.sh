#!/usr/bin/env bash
# ==============================================================================
# kube-agents installer bootstrapper (https://kubeagents.dev/install.sh)
# ==============================================================================
# Usage (latest published GA release):
#   curl -fsSL https://kubeagents.dev/install.sh | bash
#
# Usage (pin a specific release tag or 40-character commit SHA):
#   curl -fsSL https://kubeagents.dev/install.sh | KUBE_AGENTS_VERSION=0.61.0 bash
#
# Usage (pass flags to install.sh):
#   curl -fsSL https://kubeagents.dev/install.sh | bash -s -- --non-interactive
#
# docs-deploy.yml stamps BAKED_RELEASE_VERSION, BAKED_INSTALLER_SHA256, and
# BAKED_RELEASE_REPO from the latest published GA GitHub Release. Compatible
# with macOS /bin/bash 3.2 and bash 4/5.
# ==============================================================================

set -euo pipefail

# Stamped by .github/workflows/docs-deploy.yml when publishing GitHub Pages.
BAKED_RELEASE_VERSION=""
BAKED_INSTALLER_SHA256=""
BAKED_RELEASE_REPO=""

readonly DEFAULT_RAW_HOST="https://raw.githubusercontent.com"
readonly DEFAULT_GITHUB_HOST="https://github.com"
readonly DEFAULT_REPO="gke-labs/kube-agents"
readonly PUBLISHED_INSTALL_URL="https://kubeagents.dev/install.sh"
readonly INSTALLER_FILENAME="install.sh"
readonly TAG_REF_PREFIX="refs/tags/"
readonly TMP_TEMPLATE_PREFIX="kube-agents-install.XXXXXX"
readonly GA_TAG_RE='^[0-9]+\.[0-9]+\.[0-9]+$'
readonly SEMVER_TAG_RE='^[0-9]+\.[0-9]+\.[0-9]+([.-][0-9A-Za-z.-]+)?$'
readonly COMMIT_SHA_RE='^[0-9a-fA-F]{40}$'
readonly SHA256_RE='^[0-9a-f]{64}$'
readonly REPO_SLUG_RE='^[A-Za-z0-9._-]+/[A-Za-z0-9._-]+$'
readonly CURL_PROTOCOLS="=https"
readonly DEFAULT_TMPDIR="/tmp"
readonly RELEASES_PATH="releases"
readonly SHA256_BITS="256"

TMP_DIR=""

cleanup() {
  if [ -n "${TMP_DIR:-}" ]; then
    rm -rf -- "$TMP_DIR"
  fi
}

die() {
  printf 'kube-agents installer: %s\n' "$1" >&2
  exit 1
}

require_cmd() {
  command -v "$1" >/dev/null 2>&1 || die "required command '$1' was not found on PATH."
}

validate_ref() {
  local ref="$1"
  local releases_url="$2"
  case "$ref" in
    latest|main|master|HEAD)
      die "mutable ref '${ref}' is not supported; omit KUBE_AGENTS_VERSION for the latest GA release (${BAKED_RELEASE_VERSION}), or set a release tag (see ${releases_url}) or 40-character commit SHA."
      ;;
    *..*)
      die "invalid KUBE_AGENTS_VERSION '${ref}': must be a SemVer tag (e.g. ${BAKED_RELEASE_VERSION}) or 40-character commit SHA."
      ;;
  esac
  if [[ "$ref" == v* ]] && [[ "${ref#v}" =~ $SEMVER_TAG_RE ]]; then
    die "invalid KUBE_AGENTS_VERSION '${ref}': release tags have no leading 'v' (use '${ref#v}')."
  fi
  if [[ "$ref" =~ $SEMVER_TAG_RE ]] || [[ "$ref" =~ $COMMIT_SHA_RE ]]; then
    return 0
  fi
  die "invalid KUBE_AGENTS_VERSION '${ref}': must be a SemVer tag (e.g. ${BAKED_RELEASE_VERSION}) or 40-character commit SHA."
}

require_sha256_cmd() {
  if ! command -v sha256sum >/dev/null 2>&1 && ! command -v shasum >/dev/null 2>&1; then
    die "either 'sha256sum' or 'shasum' is required to verify the downloaded ${INSTALLER_FILENAME}."
  fi
}

compute_sha256() {
  local file="$1"
  local line=""
  if command -v sha256sum >/dev/null 2>&1; then
    line="$(sha256sum < "$file")"
  elif command -v shasum >/dev/null 2>&1; then
    line="$(shasum -a "$SHA256_BITS" < "$file")"
  else
    require_sha256_cmd
  fi
  printf '%s\n' "${line%%[[:space:]]*}"
}

main() {
  require_cmd curl
  require_cmd mktemp
  require_cmd bash

  if [[ ! "${BAKED_RELEASE_VERSION}" =~ $GA_TAG_RE ]]; then
    die "this script is an unstamped copy of ${INSTALLER_FILENAME}; fetch ${PUBLISHED_INSTALL_URL} or run a release tag directly."
  fi

  local repo="${BAKED_RELEASE_REPO:-$DEFAULT_REPO}"
  case "$repo" in
    ../*|*/..|./*|*/.)
      die "invalid stamped repository '${repo}'."
      ;;
  esac
  if [[ ! "$repo" =~ $REPO_SLUG_RE ]]; then
    die "invalid stamped repository '${repo}'."
  fi

  local releases_url="${DEFAULT_GITHUB_HOST}/${repo}/${RELEASES_PATH}"
  local requested="${KUBE_AGENTS_VERSION:-}"
  local version="${BAKED_RELEASE_VERSION}"
  local source_label="latest GA release"
  local use_baked_sha="true"

  if [ -n "$requested" ]; then
    validate_ref "$requested" "$releases_url"
    if [ -n "${IMAGE_TAG:-}" ] && [ "${IMAGE_TAG}" != "$requested" ]; then
      die "KUBE_AGENTS_VERSION (${requested}) and IMAGE_TAG (${IMAGE_TAG}) disagree; unset one or set them to the same ref."
    fi
    version="$requested"
    source_label="KUBE_AGENTS_VERSION"
    if [ "$version" != "$BAKED_RELEASE_VERSION" ]; then
      use_baked_sha="false"
    fi
  fi

  local ref_path="${TAG_REF_PREFIX}${version}"
  local is_commit_sha="false"
  if [[ "$version" =~ $COMMIT_SHA_RE ]]; then
    ref_path="$version"
    is_commit_sha="true"
  fi

  if [ "$use_baked_sha" = "true" ]; then
    if [[ ! "${BAKED_INSTALLER_SHA256}" =~ $SHA256_RE ]]; then
      die "missing or invalid stamped SHA-256 digest for ${INSTALLER_FILENAME}."
    fi
    require_sha256_cmd
  fi

  local url="${DEFAULT_RAW_HOST}/${repo}/${ref_path}/${INSTALLER_FILENAME}"
  local tmp_base="${TMPDIR:-$DEFAULT_TMPDIR}"
  tmp_base="${tmp_base%/}"

  # Download into a private 0700 directory (never directly into a shared /tmp)
  # and feed via stdin so BASH_SOURCE[0] stays empty like `curl ... | bash` and
  # install.sh cannot pick up sibling files planted beside it.
  trap cleanup EXIT
  TMP_DIR="$(mktemp -d -- "${tmp_base}/${TMP_TEMPLATE_PREFIX}")"
  local tmp_script="${TMP_DIR}/${INSTALLER_FILENAME}"

  printf 'Fetching kube-agents %s (%s) installer...\n' "$version" "$source_label" >&2
  if ! curl --proto "$CURL_PROTOCOLS" --tlsv1.2 -fsSL -o "$tmp_script" "$url"; then
    die "failed to download ${url}. Check that '${version}' exists at ${releases_url}."
  fi

  if [ ! -s "$tmp_script" ]; then
    die "downloaded ${INSTALLER_FILENAME} from ${url} was empty."
  fi

  if [ "$use_baked_sha" = "true" ]; then
    local actual_sha=""
    actual_sha="$(compute_sha256 "$tmp_script")"
    if [ "$actual_sha" != "$BAKED_INSTALLER_SHA256" ]; then
      die "SHA-256 mismatch for ${url}: expected ${BAKED_INSTALLER_SHA256}, got ${actual_sha}."
    fi
  fi

  # Commit SHAs on main carry an empty BAKED_RELEASE_VERSION, so forward the
  # chosen SHA via IMAGE_TAG when the caller did not already set one.
  if [ "$is_commit_sha" = "true" ] && [ -z "${IMAGE_TAG:-}" ]; then
    export IMAGE_TAG="$version"
  fi

  if [ "$#" -gt 0 ]; then
    bash -s -- "$@" < "$tmp_script"
  else
    bash -s < "$tmp_script"
  fi
}

if [ "$#" -gt 0 ]; then
  main "$@"
else
  main
fi
