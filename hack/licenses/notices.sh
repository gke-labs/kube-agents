#!/bin/sh
# Third-party license notices for the Go binaries an image or a release
# archive ships, and the license gate on their dependencies.
#
#   hack/licenses/notices.sh check <module-dir> <package>...
#   hack/licenses/notices.sh save  <module-dir> <out-dir> <package>...
#
# check: fails if any dependency of the packages carries a license outside
#   hack/licenses/allowed-licenses.txt. Packages of this repository's modules
#   (under github.com/gke-labs/kube-agents, including a sibling module a
#   replace directive pulls in) are excepted: they are under its LICENSE.
# save: runs check, then writes <out-dir>/third_party/<module>/ (each
#   dependency's license file as go-licenses saves it, and each other file
#   with a license or notice name in the same directory of the module's
#   source: NOTICE, a second license file such as LICENSE.libyaml, PATENTS,
#   AUTHORS; plus the Go standard library's under third_party/go/),
#   <out-dir>/LICENSE (this repository's) and <out-dir>/README.
#
# go-licenses is built from hack/licenses/go.mod, where its version is pinned,
# unless GO_LICENSES_BIN names a binary already built from it. LICENSE_FILE
# overrides where this repository's LICENSE is read from (an image build copies
# it next to this script).
#
# The dependency set is the one a build without cgo has for GOOS (default
# linux, which every image is) and GOARCH (default: the host's). NOTICES_FOR
# names what ships the notices, which the README describes: image (the
# default) or archive, a release archive of one binary, which has no operating
# system packages to point at.
set -eu

DEFAULT_GOOS=linux
NOTICES_FOR_IMAGE=image
NOTICES_FOR_ARCHIVE=archive

# Every Go module in this repository has a path under this prefix; the slash
# keeps a third-party module named github.com/gke-labs/kube-agents-* out of it.
REPO_MODULE_PREFIX=github.com/gke-labs/kube-agents/
REPO_URL=https://github.com/gke-labs/kube-agents
# The docs page that lists each image's operating system packages and their source.
SOURCE_PAGE=https://gke-labs.github.io/kube-agents/reference/third-party-software/
GO_LICENSES_PKG=github.com/google/go-licenses/v2
# One line for each package of the build that is in a module: the module's
# path and the directory of its source.
GO_LIST_MODULE_FORMAT='{{with .Module}}{{.Path}}{{"\t"}}{{.Dir}}{{end}}'
# The names, in any case, of the files saved from the directory of a saved
# license file. go-licenses saves one license file and NOTICE, NOTICE.txt or
# NOTICE.md; python_notices.py and npm_notices.py collect the same names for
# their packages, without PATENTS.
LICENSE_FILE_NAME='^((un)?licen[cs]e|copying|copyright|notice|authors|patents)'
# The extensions of a file that is code or data whatever its name:
# copyright_test.go, license.json.
NOT_TEXT_SUFFIX='\.(go|s|c|h|js|cjs|mjs|ts|json|html|htm|css|xml|yml|yaml)$'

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
notices_for=${NOTICES_FOR:-$NOTICES_FOR_IMAGE}
case "$notices_for" in
  "$NOTICES_FOR_IMAGE" | "$NOTICES_FOR_ARCHIVE") ;;
  *)
    echo "notices.sh: NOTICES_FOR is '$notices_for'; give $NOTICES_FOR_IMAGE or $NOTICES_FOR_ARCHIVE" >&2
    exit 2
    ;;
esac

allowed=$(grep -v '^[[:space:]]*\(#\|$\)' "$here/allowed-licenses.txt" | paste -sd, -)
# Without pipefail the line above can't fail on its own: an unreadable or
# empty list would check against nothing.
if [ -z "$allowed" ]; then
  echo "notices.sh: no license read from $here/allowed-licenses.txt" >&2
  exit 1
fi
tmp=$(mktemp -d)
trap 'rm -rf "$tmp"' EXIT
bin=${GO_LICENSES_BIN:-}
if [ -z "$bin" ]; then
  bin=$tmp/go-licenses
  # GOOS and GOARCH empty: the tool runs on this host; the caller's values
  # are for the binary whose notices it collects.
  GOOS="" GOARCH="" go -C "$here" build -o "$bin" "$GO_LICENSES_PKG"
fi
# An out-dir is relative to where the script was run, not to <module-dir>.
if [ "$mode" = save ]; then
  mkdir -p "$out"
  out=$(cd "$out" && pwd)
fi
# The dependency set the binaries are built with: no cgo, and linux unless the
# caller names another GOOS.
export CGO_ENABLED=0 GOOS="${GOOS:-$DEFAULT_GOOS}"

cd "$mod"
"$bin" check "$@" --allowed_licenses="$allowed" --ignore "$REPO_MODULE_PREFIX"
[ "$mode" = save ] || exit 0

license=${LICENSE_FILE:-$here/../../LICENSE}
"$bin" save "$@" --ignore "$REPO_MODULE_PREFIX" --save_path "$out/third_party"
# go-licenses saves one license file of a directory and the NOTICE beside it.
# Save the other license and notice files of that directory too. The saved
# directory is named for the import path the packages under the license file
# share, so the license file is in that directory of the module's source or in
# one above it: the first that holds the same file is where it came from.
go list -deps -f "$GO_LIST_MODULE_FORMAT" "$@" > "$tmp/packages"
# A binary without a dependency has no file here, and maybe no directory.
mkdir -p "$out/third_party"
find "$out/third_party" -type f > "$tmp/found"
LC_ALL=C sort "$tmp/found" > "$tmp/saved"
done_dir=""
tab=$(printf '\t')
while IFS= read -r saved; do
  saved_dir=$(dirname "$saved")
  # A directory whose files follow each other is done once.
  [ "$saved_dir" != "$done_dir" ] || continue
  done_dir=$saved_dir
  name=${saved_dir#"$out/third_party/"}
  # The module of the longest path that the name is, or is under.
  module=$(awk -F '\t' -v name="$name" '
    NF == 2 && (name == $1 || index(name, $1 "/") == 1) && length($1) > length(path) { path = $1; dir = $2 }
    END { if (path != "") print path "\t" dir }' "$tmp/packages")
  if [ -z "$module" ]; then
    echo "notices.sh: $saved: no module of the build has the path $name, so its other license files cannot be saved" >&2
    exit 1
  fi
  module_path=${module%%"$tab"*}
  module_dir=${module#*"$tab"}
  source_dir=$module_dir${name#"$module_path"}
  until cmp -s "$source_dir/$(basename "$saved")" "$saved"; do
    case "$source_dir" in
      "$module_dir"/*) source_dir=$(dirname "$source_dir") ;;
      *)
        echo "notices.sh: $saved: not found in $module_dir, so its other license files cannot be saved" >&2
        exit 1
        ;;
    esac
  done
  ls "$source_dir" > "$tmp/names"
  grep -i -E "$LICENSE_FILE_NAME" "$tmp/names" | grep -v -i -E "$NOT_TEXT_SUFFIX" > "$tmp/license-names" || true
  while IFS= read -r file; do
    [ -f "$source_dir/$file" ] || continue
    if [ -d "$saved_dir/$file" ]; then
      echo "notices.sh: $source_dir/$file is a license file, and $saved_dir/$file is the directory of other notices" >&2
      exit 1
    fi
    [ -e "$saved_dir/$file" ] || cp "$source_dir/$file" "$saved_dir/$file"
  done < "$tmp/license-names"
done < "$tmp/saved"
cp "$license" "$out/LICENSE"
# The Go standard library and runtime, linked into every Go binary, which
# go-licenses does not list.
mkdir -p "$out/third_party/go"
cp "$(go env GOROOT)/LICENSE" "$(go env GOROOT)/PATENTS" "$out/third_party/go/"
{
  echo "Licenses for the software in this $notices_for built from $REPO_URL."
  echo
  echo "LICENSE: kube-agents, Apache License 2.0."
  printf 'third_party/: the license of each Go module compiled into%s\n' "$(for pkg in "$@"; do printf ' %s' "$(basename "$pkg")"; done)"
  echo "(by module path), with the other license and notice files beside it (NOTICE, a"
  echo "second license file, PATENTS, AUTHORS); third_party/go/ is the Go standard"
  echo "library and runtime, linked into each of them."
  if [ "$notices_for" = "$NOTICES_FOR_IMAGE" ]; then
    echo ""
    echo "Operating system packages, their licenses and their source: $SOURCE_PAGE"
  fi
} > "$out/README"
