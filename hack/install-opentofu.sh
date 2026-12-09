#!/usr/bin/env bash
# Copyright 2026 The Kubernetes Authors.
#
# Licensed under the Apache License, Version 2.0 (the "License");
# you may not use this file except in compliance with the License.
# You may obtain a copy of the License at
#
#     http://www.apache.org/licenses/LICENSE-2.0
#
# Unless required by applicable law or agreed to in writing, software
# distributed under the License is distributed on an "AS IS" BASIS,
# WITHOUT WARRANTIES OR CONDITIONS OF ANY KIND, either express or implied.
# See the License for the specific language governing permissions and
# limitations under the License.

# Installs the pinned OpenTofu release for CI: downloads the release archive from
# GitHub, checks it against the sha256 pinned here, and puts `tofu` in
# OPENTOFU_INSTALL_DIR (default /usr/local/bin, which is on PATH in the Prow image).
# Nothing else is fetched and no installer script runs.
#
# The version and checksums equal deploy/sandbox/Dockerfile's OPENTOFU_* ARGs;
# tests/test_install_opentofu.py holds them in step, so a bump changes both.
#
#   hack/install-opentofu.sh
#   OPENTOFU_INSTALL_DIR="$HOME/.local/bin" hack/install-opentofu.sh   # without root
#
# Exit: 0 installed; 1 an unsupported platform, a download curl gave up on
# (retries spent or the retry window passed), or a checksum mismatch, with
# nothing installed.
set -euo pipefail

readonly OPENTOFU_VERSION="1.13.11"
# From the release's tofu_<version>_SHA256SUMS, for the .tar.gz archives.
readonly OPENTOFU_SHA256_LINUX_AMD64="a1a6709a90d0e83a8ad8108df9a1aeec7e9d33127670e5a4ccbe244125a79e44"
readonly OPENTOFU_SHA256_LINUX_ARM64="f161e2190a1b1c743748bc73acb2a0d9f139e01334d10fbf5213ced0cf7484aa"
readonly INSTALL_DIR="${OPENTOFU_INSTALL_DIR:-/usr/local/bin}"
# The platform to install for, from `uname` unless set; the overrides exist for
# tests on another host.
TARGET_OS="${OPENTOFU_OS:-}"
TARGET_ARCH="${OPENTOFU_ARCH:-}"
# curl's retries of the download, on any error. Its backoff doubles from one
# second, so 8 waits 255 s: the release-asset CDN has answered 504 to one runner
# for minutes (tests/test_third_party_download_retry.py, the 240 s floor).
readonly DOWNLOAD_RETRIES=8
readonly CONNECT_TIMEOUT_SECONDS=20
# Seconds one transfer attempt may take: the ~35 MB archive at ~120 KB/s.
readonly DOWNLOAD_TIMEOUT_SECONDS=300
# An attempt slower than this many bytes a second for STALL_SECONDS is a stall
# and is ended (then retried); a slow transfer that is still moving is not.
readonly STALL_BYTES_PER_SECOND=10240
readonly STALL_SECONDS=30
# Seconds, counted from the first attempt and including the attempts, after
# which curl starts no further retry. Fast failures fit all 8 retries and their
# 255 s of backoff inside it; slow ones stop it after about this plus one attempt.
readonly RETRY_MAX_TIME_SECONDS=600
readonly BINARY_NAME="tofu"
readonly BINARY_MODE="0755"

log() { printf 'install-opentofu: %s\n' "$*" >&2; }
die() {
  log "$*"
  exit 1
}

# The release's name for the platform, as "<os>_<arch>".
release_platform() {
  local os arch
  [[ -n "$TARGET_OS" ]] || TARGET_OS="$(uname -s)"
  [[ -n "$TARGET_ARCH" ]] || TARGET_ARCH="$(uname -m)"
  case "$TARGET_OS" in
  Linux | linux) os="linux" ;;
  *) die "no OpenTofu checksum pinned for OS ${TARGET_OS}" ;;
  esac
  case "$TARGET_ARCH" in
  x86_64 | amd64) arch="amd64" ;;
  aarch64 | arm64) arch="arm64" ;;
  *) die "no OpenTofu checksum pinned for architecture ${TARGET_ARCH}" ;;
  esac
  printf '%s_%s\n' "$os" "$arch"
}

pinned_sha256() {
  case "$1" in
  linux_amd64) printf '%s\n' "$OPENTOFU_SHA256_LINUX_AMD64" ;;
  linux_arm64) printf '%s\n' "$OPENTOFU_SHA256_LINUX_ARM64" ;;
  *) die "no OpenTofu checksum pinned for $1" ;;
  esac
}

file_sha256() {
  if command -v sha256sum >/dev/null; then
    sha256sum "$1" | cut -d' ' -f1
  else
    shasum -a 256 "$1" | cut -d' ' -f1
  fi
}

main() {
  local platform want archive got work
  platform="$(release_platform)"
  want="$(pinned_sha256 "$platform")"
  archive="tofu_${OPENTOFU_VERSION}_${platform}.tar.gz"

  work="$(mktemp -d)"
  # shellcheck disable=SC2064 # expand now: work is local to main
  trap "rm -rf '${work}'" EXIT

  log "downloading ${archive}"
  # The URL stays on the curl line, where tests/test_third_party_download_retry.py
  # reads it to hold the retry flags.
  if ! curl --proto '=https' --tlsv1.2 -fsSL \
    --retry "$DOWNLOAD_RETRIES" --retry-all-errors --retry-max-time "$RETRY_MAX_TIME_SECONDS" \
    --connect-timeout "$CONNECT_TIMEOUT_SECONDS" --max-time "$DOWNLOAD_TIMEOUT_SECONDS" \
    --speed-limit "$STALL_BYTES_PER_SECOND" --speed-time "$STALL_SECONDS" \
    -o "${work}/${archive}" \
    "https://github.com/opentofu/opentofu/releases/download/v${OPENTOFU_VERSION}/${archive}"; then
    die "could not download ${archive}: curl gave up retrying; nothing installed"
  fi
  got="$(file_sha256 "${work}/${archive}")"
  if [[ "$got" != "$want" ]]; then
    die "checksum mismatch for ${archive}: want ${want}, got ${got}; nothing installed"
  fi

  tar -xzf "${work}/${archive}" --no-same-owner -C "$work" "$BINARY_NAME"
  mkdir -p "$INSTALL_DIR"
  install -m "$BINARY_MODE" "${work}/${BINARY_NAME}" "${INSTALL_DIR}/${BINARY_NAME}"
  log "installed ${INSTALL_DIR}/${BINARY_NAME}"
  "${INSTALL_DIR}/${BINARY_NAME}" version
}

main "$@"
