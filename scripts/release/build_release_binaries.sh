#!/usr/bin/env bash
# Builds the standalone binaries a GA release attaches, from the release
# commit, one archive per binary and platform: <name>_<X.Y.Z>_<os>_<arch>.tar.gz
# (.zip on Windows) holding a top-level <name>_<X.Y.Z>_<os>_<arch>/ directory
# with the binary, LICENSE, a README.md and licenses/: the license of each Go
# module compiled into the binary for that platform, with the other license
# and notice files beside it, Go's own and LICENSE again, as
# hack/licenses/notices.sh writes them for the images.
# package_release_bundle.sh runs it into its staging directory, so
# checksums.txt (and its signature) and the GitHub Release cover the archives
# like every other asset.
#
# A dependency whose license is not on hack/licenses/allowed-licenses.txt is a
# build error like any other. A required binary (k8s-api-proxy) fails the
# script on any build, license or archive error. An optional one
# (kube-agents-mcp) emits a GitHub Actions warning instead, removes every
# archive of its own from DIST_DIR, so checksums.txt never lists a missing or
# partial file, and the release publishes without it.
#
# Usage: ./scripts/release/build_release_binaries.sh <TAG_NAME>
#   DIST_DIR           where the archives go (default: build/dist)
#   RELEASE_COMMIT     the commit to build (default: the commit the tag points to)
#   RELEASE_REPO_ROOT  the repository to build from (default: this checkout)
#   GO_LICENSES_BIN    a go-licenses already built from hack/licenses/go.mod
#                      (default: built from it here)
set -euo pipefail

SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
# shellcheck source=scripts/release/common.sh
source "${SCRIPT_DIR}/common.sh"

# common.sh points REPO_ROOT at this script's checkout. A variable of its own
# rather than an inherited REPO_ROOT, which every other release script ignores.
# The license tooling stays this checkout's: the release commit is what gets
# built, and it may predate hack/licenses.
readonly LICENSE_TOOL_DIR="${REPO_ROOT}/hack/licenses"
REPO_ROOT="${RELEASE_REPO_ROOT:-${REPO_ROOT}}"

readonly FAILURE_MODE_REQUIRED="required"
readonly FAILURE_MODE_OPTIONAL="optional"
readonly SPEC_FIELD_SEPARATOR="|"
# One spec per binary, its fields separated by SPEC_FIELD_SEPARATOR:
#   name | Go module dir | main package within it | README copied beside the
#   binary (relative to the repository root) | failure mode | GOOS/GOARCH pairs
readonly RELEASE_BINARY_SPECS=(
  # The Linux pair a host agent or a container runs on, and the macOS pair a
  # workstation runs on.
  "k8s-api-proxy|k8s-api-proxy|./cmd/k8s-api-proxy|k8s-api-proxy/README.md|${FAILURE_MODE_REQUIRED}|linux/amd64 linux/arm64 darwin/amd64 darwin/arm64"
  # The workstation MCP bridge, for wherever an MCP host runs. Neither its
  # command nor the a2a module has a README, so it carries the repository's.
  # No windows/amd64 until the bridge compiles there (#6565); the .exe and
  # .zip handling below turns on when it is added back.
  "kube-agents-mcp|a2a|./cmd/kube-agents-mcp|README.md|${FAILURE_MODE_OPTIONAL}|darwin/amd64 darwin/arm64 linux/amd64 linux/arm64"
)
# The same flags deploy/kube-proxy/Dockerfile builds the image's binary with
# (-trimpath is passed on the go build line below so the binary carries no runner path).
readonly BINARY_LDFLAGS="-s -w"
# The variable the release version is stamped into, which --version prints.
readonly BINARY_VERSION_SYMBOL="main.version"
# The toolchain already installed, as the Dockerfile sets: a release commit
# needing a newer one fails rather than downloads one mid-release.
readonly BINARY_GOTOOLCHAIN="local"
# go.mod and go.sum as the release commit has them: a build never rewrites them.
readonly BINARY_GOFLAGS="-mod=readonly"
# Copied beside the binary in every archive, relative to the repository root.
readonly REPO_LICENSE_FILE="LICENSE"
# The license notices of each archive, written by NOTICES_SCRIPT into this
# directory beside the binary: the directory an image carries as
# /usr/share/licenses/kube-agents.
readonly NOTICES_DIR_NAME="licenses"
readonly NOTICES_SCRIPT="${LICENSE_TOOL_DIR}/notices.sh"
# What NOTICES_SCRIPT's README calls the thing that ships the notices.
readonly NOTICES_FOR_ARCHIVE="archive"
# go-licenses at the version hack/licenses/go.mod pins.
readonly GO_LICENSES_PACKAGE="github.com/google/go-licenses/v2"
readonly GO_LICENSES_BINARY_NAME="go-licenses"
# Windows gets a .exe binary in a .zip; every other platform a .tar.gz.
readonly WINDOWS_GOOS="windows"
readonly WINDOWS_BINARY_SUFFIX=".exe"
readonly TAR_ARCHIVE_SUFFIX=".tar.gz"
readonly ZIP_ARCHIVE_SUFFIX=".zip"

TAG_NAME="${1:-${TAG_NAME:-${RELEASE_VERSION:-}}}"
if [ -z "${TAG_NAME}" ]; then
  echo "❌ ERROR: TAG_NAME must be specified as first argument or environment variable." >&2
  echo "Usage: $0 <TAG_NAME>" >&2
  exit 1
fi

validate_pure_numeric_semver "${TAG_NAME}" "Release tag" || exit 1

DIST_DIR="${DIST_DIR:-${REPO_ROOT}/build/dist}"

if [ -n "${RELEASE_COMMIT:-}" ]; then
  if ! commit_sha="$(git -C "${REPO_ROOT}" rev-parse --verify "${RELEASE_COMMIT}^{commit}" 2>/dev/null)"; then
    echo "❌ ERROR: RELEASE_COMMIT '${RELEASE_COMMIT}' is not a valid commit in repository!" >&2
    exit 1
  fi
else
  commit_sha="$(cd "${REPO_ROOT}" && resolve_release_commit "${TAG_NAME}")"
fi

# Splits a spec into the spec_* variables.
parse_spec() {
  IFS="${SPEC_FIELD_SEPARATOR}" read -r spec_name spec_module_dir spec_main_package spec_readme spec_failure_mode spec_platforms <<<"$1"
}

# A patch on a release line cut before a binary's main package existed (the
# k8s-api-proxy module landed in 0.21, cmd/k8s-api-proxy in 0.24) ships no
# such binary. Skipped rather than failed: the GA tag is already public when
# the bundle is built.
present_specs=()
for spec in "${RELEASE_BINARY_SPECS[@]}"; do
  parse_spec "${spec}"
  main_package_path="${spec_module_dir}/${spec_main_package#./}"
  if ! git -C "${REPO_ROOT}" cat-file -e "${commit_sha}:${main_package_path}" 2>/dev/null; then
    echo "ℹ️ ${main_package_path} does not exist at ${commit_sha:0:7}; no ${spec_name} binaries for ${TAG_NAME}."
    continue
  fi
  present_specs+=("${spec}")
done
if [ "${#present_specs[@]}" -eq 0 ]; then
  exit 0
fi

if ! command -v go >/dev/null 2>&1; then
  if is_ci_pipeline; then
    echo "❌ ERROR: 'go' is mandatory in CI for building release binaries but was not found in PATH." >&2
    exit 1
  fi
  echo "⚠️ WARNING: 'go' not found. Skipping release binaries." >&2
  exit 0
fi

WORK_DIR="$(mktemp -d)"
trap 'rm -rf "${WORK_DIR}"' EXIT

mkdir -p "${DIST_DIR}"
# Absolute, since the zip step writes from inside WORK_DIR.
DIST_DIR="$(cd "${DIST_DIR}" && pwd)"

# One go-licenses for every archive, built with the flags the binaries are.
# Without it no archive can carry its notices, so a failure here fails the
# script whichever binary is optional.
GO_LICENSES_BIN="${GO_LICENSES_BIN:-}"
if [ -z "${GO_LICENSES_BIN}" ]; then
  GO_LICENSES_BIN="${WORK_DIR}/${GO_LICENSES_BINARY_NAME}"
  # GOOS and GOARCH empty: the tool runs on this host, whatever the caller exports.
  if ! GOOS="" GOARCH="" GOFLAGS="${BINARY_GOFLAGS}" GOTOOLCHAIN="${BINARY_GOTOOLCHAIN}" \
    go -C "${LICENSE_TOOL_DIR}" build -o "${GO_LICENSES_BIN}" "${GO_LICENSES_PACKAGE}"; then
    echo "❌ ERROR: go build failed for ${GO_LICENSES_BINARY_NAME} from ${LICENSE_TOOL_DIR}." >&2
    exit 1
  fi
fi
# Absolute, since notices.sh runs it from inside the module directory.
case "${GO_LICENSES_BIN}" in
  /*) ;;
  *)
    # An assignment of its own, so that set -e sees a failed cd.
    go_licenses_dir="$(cd "$(dirname "${GO_LICENSES_BIN}")" && pwd)"
    GO_LICENSES_BIN="${go_licenses_dir}/$(basename "${GO_LICENSES_BIN}")"
    ;;
esac
if [ ! -f "${GO_LICENSES_BIN}" ] || [ ! -x "${GO_LICENSES_BIN}" ]; then
  echo "❌ ERROR: GO_LICENSES_BIN '${GO_LICENSES_BIN}' is not an executable file." >&2
  exit 1
fi
export GO_LICENSES_BIN

# What build_binary_archives was doing when it failed, for the warning.
failed_step=""

# Prints the archive file name (without directory) for a binary on a platform.
archive_file_name() {
  local name="$1" goos="$2" goarch="$3"
  local suffix="${TAR_ARCHIVE_SUFFIX}"
  if [ "${goos}" = "${WINDOWS_GOOS}" ]; then
    suffix="${ZIP_ARCHIVE_SUFFIX}"
  fi
  echo "${name}_${TAG_NAME}_${goos}_${goarch}${suffix}"
}

# Builds and archives one binary for each of its platforms. Every step checks
# its own status, since a caller testing the return value turns off set -e.
build_binary_archives() {
  local name="$1" module_dir="$2" main_package="$3" readme="$4"
  local platforms=()
  read -r -a platforms <<<"$5"
  local source_dir="${WORK_DIR}/src/${name}"

  failed_step="extracting ${module_dir} at ${commit_sha:0:7}"
  extract_commit_tree "${commit_sha}" "${source_dir}" "${module_dir}" "${REPO_LICENSE_FILE}" "${readme}" || return 1

  echo "======================================================================"
  echo "🔨 BUILDING ${name} RELEASE BINARIES FOR ${TAG_NAME}"
  echo "Commit SHA:   ${commit_sha}"
  echo "Destination:  ${DIST_DIR}"
  echo "======================================================================"

  local platform goos goarch archive_root stage binary_file archive_file
  for platform in "${platforms[@]}"; do
    goos="${platform%/*}"
    goarch="${platform#*/}"
    failed_step="${goos}/${goarch}"
    archive_root="${name}_${TAG_NAME}_${goos}_${goarch}"
    stage="${WORK_DIR}/${archive_root}"
    binary_file="${name}"
    if [ "${goos}" = "${WINDOWS_GOOS}" ]; then
      binary_file="${name}${WINDOWS_BINARY_SUFFIX}"
    fi
    archive_file="$(archive_file_name "${name}" "${goos}" "${goarch}")"
    mkdir -p "${stage}" || return 1

    echo "==> ${goos}/${goarch}"
    if ! (
      cd "${source_dir}/${module_dir}" &&
        CGO_ENABLED=0 GOOS="${goos}" GOARCH="${goarch}" GOFLAGS="${BINARY_GOFLAGS}" GOTOOLCHAIN="${BINARY_GOTOOLCHAIN}" \
          go build -trimpath -ldflags="${BINARY_LDFLAGS} -X ${BINARY_VERSION_SYMBOL}=${TAG_NAME}" -o "${stage}/${binary_file}" "${main_package}"
    ); then
      echo "❌ ERROR: go build failed for ${name} on ${goos}/${goarch}." >&2
      return 1
    fi
    if [ ! -f "${stage}/${binary_file}" ]; then
      echo "❌ ERROR: go build produced no ${name} for ${goos}/${goarch}." >&2
      return 1
    fi
    cp "${source_dir}/${REPO_LICENSE_FILE}" "${source_dir}/${readme}" "${stage}/" || return 1
    # The notices of what this platform's binary links, which can differ by
    # GOOS and GOARCH. Fails on a license outside the allowed list.
    failed_step="${goos}/${goarch} license notices"
    if ! GOOS="${goos}" GOARCH="${goarch}" GOFLAGS="${BINARY_GOFLAGS}" GOTOOLCHAIN="${BINARY_GOTOOLCHAIN}" \
      NOTICES_FOR="${NOTICES_FOR_ARCHIVE}" LICENSE_FILE="${source_dir}/${REPO_LICENSE_FILE}" \
      "${NOTICES_SCRIPT}" save "${source_dir}/${module_dir}" "${stage}/${NOTICES_DIR_NAME}" "${main_package}"; then
      echo "❌ ERROR: collecting the license notices failed for ${name} on ${goos}/${goarch}: a dependency's license is not on ${LICENSE_TOOL_DIR}/allowed-licenses.txt, or the error above stopped the collection." >&2
      return 1
    fi
    failed_step="${goos}/${goarch}"
    if [ "${goos}" = "${WINDOWS_GOOS}" ]; then
      # -X leaves out the owner and extra attributes of the build host.
      (cd "${WORK_DIR}" && zip -q -r -X "${DIST_DIR}/${archive_file}" "${archive_root}") || return 1
    else
      # COPYFILE_DISABLE keeps macOS tar from adding AppleDouble (._*) entries.
      COPYFILE_DISABLE=1 tar -czf "${DIST_DIR}/${archive_file}" -C "${WORK_DIR}" "${archive_root}" || return 1
    fi
  done

  echo "✅ Built ${#platforms[@]} ${name} archives into ${DIST_DIR}."
}

# Removes every archive an optional binary could have written for this tag, so
# none of a half-built set reaches checksums.txt or the release.
remove_binary_archives() {
  local name="$1"
  local platforms=()
  read -r -a platforms <<<"$2"
  local platform
  for platform in "${platforms[@]}"; do
    rm -f "${DIST_DIR}/$(archive_file_name "${name}" "${platform%/*}" "${platform#*/}")"
  done
}

for spec in "${present_specs[@]}"; do
  parse_spec "${spec}"
  if build_binary_archives "${spec_name}" "${spec_module_dir}" "${spec_main_package}" "${spec_readme}" "${spec_platforms}"; then
    continue
  fi
  if [ "${spec_failure_mode}" != "${FAILURE_MODE_OPTIONAL}" ]; then
    exit 1
  fi
  remove_binary_archives "${spec_name}" "${spec_platforms}"
  dropped_message="${spec_name} failed to build or package (${failed_step}); the release publishes without ${spec_name} archives."
  echo "::warning::${dropped_message}"
  # The job summary too, where a dropped binary shows without opening the log.
  if [ -n "${GITHUB_STEP_SUMMARY:-}" ]; then
    echo "⚠️ ${dropped_message}" >>"${GITHUB_STEP_SUMMARY}"
  fi
done
