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

# Installs the pinned Terraform release for CI: downloads the release archive from
# releases.hashicorp.com, checks it against the sha256 pinned here, and puts
# `terraform` in TERRAFORM_INSTALL_DIR (default /usr/local/bin, which is on PATH
# in the Prow image). Nothing else is fetched and no installer script runs.
# The pool install reconcile (hack/pool_install_reconcile.py) runs with it: the
# same binary the provisioner applied the install with, and the one that wrote
# the install states.
#
# TERRAFORM_VERSION equals the `terraform_version` the workflows under
# .github/workflows pin; tests/test_install_terraform.py holds them in step, so
# a bump changes both.
#
#   hack/install-terraform.sh
#   TERRAFORM_INSTALL_DIR="$HOME/.local/bin" hack/install-terraform.sh   # without root
#
# Exit: 0 installed; 1 an unsupported platform, a download curl gave up on
# (retries spent or the retry window passed), or a checksum mismatch, with
# nothing installed.
set -euo pipefail

readonly TERRAFORM_VERSION="1.15.8"
# From the release's terraform_<version>_SHA256SUMS, for the .zip archives.
readonly TERRAFORM_SHA256_LINUX_AMD64="d25ce7b6902013ad905db3d2eab0be4cd905887fe88b81a6171b8d5503c31f3d"
readonly TERRAFORM_SHA256_LINUX_ARM64="8891e9dcedc9e3b8950bc6af9d4d8af1f4cfade3062f53b9dc403a89f6ce8c9c"
readonly INSTALL_DIR="${TERRAFORM_INSTALL_DIR:-/usr/local/bin}"
# The platform to install for, from `uname` unless set; the overrides exist for
# tests on another host.
TARGET_OS="${TERRAFORM_OS:-}"
TARGET_ARCH="${TERRAFORM_ARCH:-}"
# curl's retries of the download, on any error. Its backoff doubles from one
# second, so 8 waits 255 s, the same window hack/install-opentofu.sh gives its
# release download (tests/test_third_party_download_retry.py, the 240 s floor).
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
readonly BINARY_NAME="terraform"
readonly BINARY_MODE="0755"

log() { printf 'install-terraform: %s\n' "$*" >&2; }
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
  *) die "no Terraform checksum pinned for OS ${TARGET_OS}" ;;
  esac
  case "$TARGET_ARCH" in
  x86_64 | amd64) arch="amd64" ;;
  aarch64 | arm64) arch="arm64" ;;
  *) die "no Terraform checksum pinned for architecture ${TARGET_ARCH}" ;;
  esac
  printf '%s_%s\n' "$os" "$arch"
}

pinned_sha256() {
  case "$1" in
  linux_amd64) printf '%s\n' "$TERRAFORM_SHA256_LINUX_AMD64" ;;
  linux_arm64) printf '%s\n' "$TERRAFORM_SHA256_LINUX_ARM64" ;;
  *) die "no Terraform checksum pinned for $1" ;;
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
  archive="terraform_${TERRAFORM_VERSION}_${platform}.zip"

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
    "https://releases.hashicorp.com/terraform/${TERRAFORM_VERSION}/${archive}"; then
    die "could not download ${archive}: curl gave up retrying; nothing installed"
  fi
  got="$(file_sha256 "${work}/${archive}")"
  if [[ "$got" != "$want" ]]; then
    die "checksum mismatch for ${archive}: want ${want}, got ${got}; nothing installed"
  fi

  # python3, which the reconcile needs anyway, so the image needs no unzip.
  python3 -m zipfile -e "${work}/${archive}" "$work"
  mkdir -p "$INSTALL_DIR"
  install -m "$BINARY_MODE" "${work}/${BINARY_NAME}" "${INSTALL_DIR}/${BINARY_NAME}"
  log "installed ${INSTALL_DIR}/${BINARY_NAME}"
  "${INSTALL_DIR}/${BINARY_NAME}" version
}

main "$@"
