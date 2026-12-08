#!/bin/sh
# Third-party license notices for the Go binaries an image ships, and the
# license gate on their dependencies.
#
#   hack/licenses/notices.sh check <module-dir> <package>...
#   hack/licenses/notices.sh save  <module-dir> <out-dir> <package>...
#
# check: fails if any dependency of the packages carries a license outside
#   hack/licenses/allowed-licenses.txt. Packages of this repository's modules
#   (under github.com/gke-labs/kube-agents, including a sibling module a
#   replace directive pulls in) are excepted: they are under its LICENSE.
# save: runs check, then writes <out-dir>/third_party/<module>/ (each
#   dependency's LICENSE, and its NOTICE where it has one, plus the Go
#   standard library's under third_party/go/), <out-dir>/LICENSE
#   (this repository's) and <out-dir>/README.
#
# go-licenses is built from hack/licenses/go.mod, where its version is pinned,
# unless GO_LICENSES_BIN names a binary already built from it. LICENSE_FILE
# overrides where this repository's LICENSE is read from (an image build copies
# it next to this script).
set -eu

# Every Go module in this repository has a path under this prefix; the slash
# keeps a third-party module named github.com/gke-labs/kube-agents-* out of it.
REPO_MODULE_PREFIX=github.com/gke-labs/kube-agents/
REPO_URL=https://github.com/gke-labs/kube-agents
# The docs page that lists each image's operating system packages and their source.
SOURCE_PAGE=https://gke-labs.github.io/kube-agents/reference/third-party-software/
GO_LICENSES_PKG=github.com/google/go-licenses/v2

here=$(cd "$(dirname "$0")" && pwd)
usage() { sed -n '5,6p' "$0" >&2; exit 2; }
[ $# -ge 2 ] || usage
mode=$1 mod=$2
shift 2
case "$mode" in
  check) ;;
  save) [ $# -ge 1 ] || usage; out=$1; shift ;;
  *) usage ;;
esac
[ $# -ge 1 ] || usage

allowed=$(grep -v '^[[:space:]]*\(#\|$\)' "$here/allowed-licenses.txt" | paste -sd, -)
# Without pipefail the line above can't fail on its own: an unreadable or
# empty list would check against nothing.
if [ -z "$allowed" ]; then
  echo "notices.sh: no license read from $here/allowed-licenses.txt" >&2
  exit 1
fi
bin=${GO_LICENSES_BIN:-}
if [ -z "$bin" ]; then
  tmp=$(mktemp -d)
  trap 'rm -rf "$tmp"' EXIT
  bin=$tmp/go-licenses
  go -C "$here" build -o "$bin" "$GO_LICENSES_PKG"
fi
# An out-dir is relative to where the script was run, not to <module-dir>.
if [ "$mode" = save ]; then
  mkdir -p "$out"
  out=$(cd "$out" && pwd)
fi
# The dependency set the images build: no cgo, linux.
export CGO_ENABLED=0 GOOS=linux

cd "$mod"
"$bin" check "$@" --allowed_licenses="$allowed" --ignore "$REPO_MODULE_PREFIX"
[ "$mode" = save ] || exit 0

license=${LICENSE_FILE:-$here/../../LICENSE}
"$bin" save "$@" --ignore "$REPO_MODULE_PREFIX" --save_path "$out/third_party"
cp "$license" "$out/LICENSE"
# The Go standard library and runtime, linked into every Go binary, which
# go-licenses does not list.
mkdir -p "$out/third_party/go"
cp "$(go env GOROOT)/LICENSE" "$(go env GOROOT)/PATENTS" "$out/third_party/go/"
{
  echo "Licenses for the software in this image built from $REPO_URL."
  echo
  echo "LICENSE: kube-agents, Apache License 2.0."
  printf 'third_party/: the license of each Go module compiled into%s\n' "$(for pkg in "$@"; do printf ' %s' "$(basename "$pkg")"; done)"
  echo "(by module path), with its NOTICE file where it has one; third_party/go/ is the Go"
  echo "standard library and runtime, linked into each of them."
  echo ""
  echo "Operating system packages, their licenses and their source: $SOURCE_PAGE"
} > "$out/README"
