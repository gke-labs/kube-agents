#!/bin/sh
# Third-party license notices for the Go binaries an image ships, and the
# license gate on their dependencies.
#
#   hack/licenses/notices.sh check <module-dir> <package>...
#   hack/licenses/notices.sh save  <module-dir> <out-dir> <package>...
#
# check: fails if any dependency of the packages carries a license outside
#   hack/licenses/allowed-licenses.txt (the module's own packages excepted:
#   they are this repository's, under its LICENSE).
# save: runs check, then writes <out-dir>/third_party/<module>/ (each
#   dependency's LICENSE, and its NOTICE where it has one), <out-dir>/LICENSE
#   (this repository's) and <out-dir>/README.
#
# go-licenses is built from hack/licenses/go.mod, where its version is pinned,
# unless GO_LICENSES_BIN names a binary already built from it. LICENSE_FILE
# overrides where this repository's LICENSE is read from (an image build copies
# it next to this script).
set -euo pipefail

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
bin=${GO_LICENSES_BIN:-}
if [ -z "$bin" ]; then
  bin=$(mktemp -d)/go-licenses
  go -C "$here" build -o "$bin" github.com/google/go-licenses/v2
fi

cd "$mod"
own=$(go list -m)
"$bin" check "$@" --allowed_licenses="$allowed" --ignore "$own"
[ "$mode" = save ] || exit 0

license=${LICENSE_FILE:-$here/../../LICENSE}
mkdir -p "$out"
"$bin" save "$@" --ignore "$own" --save_path "$out/third_party"
cp "$license" "$out/LICENSE"
{
  echo "Licenses for the software in this image built from https://github.com/gke-labs/kube-agents."
  echo
  echo "LICENSE: kube-agents, Apache License 2.0."
  printf 'third_party/: the license of each Go module compiled into%s\n' "$(for pkg in "$@"; do printf ' %s' "$(basename "$pkg")"; done)"
  echo "(by module path), with its NOTICE file where it has one."
} > "$out/README"
