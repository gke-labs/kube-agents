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
# One line for each package of the build that is in a module: its import path,
# its directory, and the directory of its module's source.
GO_LIST_PACKAGE_FORMAT='{{with .Module}}{{$.ImportPath}}{{"\t"}}{{$.Dir}}{{"\t"}}{{.Dir}}{{end}}'
# The names, in any case, of the files saved from the directory of a saved
# license file. go-licenses saves one license file and NOTICE, NOTICE.txt or
# NOTICE.md; python_notices.py and npm_notices.py collect the same names for
# their packages, without PATENTS. CONTRIBUTORS is not a collected name, here
# or there.
LICENSE_FILE_NAME='^((un)?licen[cs]e|copying|copyright|notice|authors|patents)'
# The extensions of a file that is code or data whatever its name:
# copyright_test.go, license.json.
NOT_TEXT_SUFFIX='\.(go|s|c|h|js|cjs|mjs|ts|json|html|htm|css|xml|yml|yaml)$'
# What grep exits with when no line matches, which is no error.
GREP_NO_MATCH=1
# Under <out-dir>: the directory of the dependencies' files.
THIRD_PARTY_DIR=third_party
# In the temporary directory: the packages go list names, the files that
# go-licenses saved, the directories a saved license file may have come from,
# the names in the one it came from, and those of them that are saved.
PACKAGES_FILE=packages
SAVED_FILE=saved
CANDIDATES_FILE=candidates
NAMES_FILE=names
LICENSE_NAMES_FILE=license_names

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
"$bin" save "$@" --ignore "$REPO_MODULE_PREFIX" --save_path "$out/$THIRD_PARTY_DIR"
# go-licenses saves one license file of a directory and the NOTICE beside it.
# Save the other license and notice files of that directory too. The saved
# directory is named for the import path the packages under the license file
# share. So the license file is in the directory that a package at or under
# that path gives for it, or in one above it up to the root of the package's
# module: the first that holds the same file is where it came from.
go list -deps -f "$GO_LIST_PACKAGE_FORMAT" "$@" > "$tmp/$PACKAGES_FILE"
# A binary without a dependency has no file here, and maybe no directory.
mkdir -p "$out/$THIRD_PARTY_DIR"
find "$out/$THIRD_PARTY_DIR" -type f > "$tmp/$SAVED_FILE.unsorted"
LC_ALL=C sort "$tmp/$SAVED_FILE.unsorted" > "$tmp/$SAVED_FILE"
done_dir=""
tab=$(printf '\t')
while IFS= read -r saved; do
  saved_dir=$(dirname "$saved")
  # A directory whose files follow each other is done once.
  [ "$saved_dir" != "$done_dir" ] || continue
  done_dir=$saved_dir
  name=${saved_dir#"$out/$THIRD_PARTY_DIR/"}
  # For each package at or under the name: its directory without the part of
  # its path below the name, where that is a directory of the package's
  # module. Packages of two modules can be under one name, when a module is
  # nested in another.
  awk -F '\t' -v name="$name" '
    NF != 3 { next }
    $1 == name { dir = $2 }
    $1 != name {
      if (index($1, name "/") != 1) next
      dir = substr($2, 1, length($2) - length($1) + length(name))
    }
    dir == $3 || index(dir, $3 "/") == 1 { print dir "\t" $3 }' "$tmp/$PACKAGES_FILE" > "$tmp/$CANDIDATES_FILE.unsorted"
  LC_ALL=C sort -u "$tmp/$CANDIDATES_FILE.unsorted" > "$tmp/$CANDIDATES_FILE"
  if [ ! -s "$tmp/$CANDIDATES_FILE" ]; then
    echo "notices.sh: $saved: no package of the build has the directory of $name in its module, so its other license files cannot be saved" >&2
    exit 1
  fi
  source_dir=""
  while IFS="$tab" read -r dir module_dir; do
    until cmp -s "$dir/$(basename "$saved")" "$saved"; do
      case "$dir" in
        "$module_dir"/*) dir=$(dirname "$dir") ;;
        *) dir="" && break ;;
      esac
    done
    if [ -n "$dir" ]; then
      source_dir=$dir
      break
    fi
  done < "$tmp/$CANDIDATES_FILE"
  if [ -z "$source_dir" ]; then
    echo "notices.sh: $saved: not found in the source of a package at or under $name, so its other license files cannot be saved" >&2
    exit 1
  fi
  LC_ALL=C ls "$source_dir" > "$tmp/$NAMES_FILE"
  # No pipeline: an error of either grep stops the save.
  LC_ALL=C grep -i -E "$LICENSE_FILE_NAME" "$tmp/$NAMES_FILE" > "$tmp/$LICENSE_NAMES_FILE.named" || [ $? -eq "$GREP_NO_MATCH" ]
  LC_ALL=C grep -v -i -E "$NOT_TEXT_SUFFIX" "$tmp/$LICENSE_NAMES_FILE.named" > "$tmp/$LICENSE_NAMES_FILE" || [ $? -eq "$GREP_NO_MATCH" ]
  while IFS= read -r file; do
    [ -f "$source_dir/$file" ] || continue
    if [ -d "$saved_dir/$file" ]; then
      echo "notices.sh: $source_dir/$file is a license file, and $saved_dir/$file is the directory of other notices" >&2
      exit 1
    fi
    [ -e "$saved_dir/$file" ] || cp "$source_dir/$file" "$saved_dir/$file"
  done < "$tmp/$LICENSE_NAMES_FILE"
done < "$tmp/$SAVED_FILE"
cp "$license" "$out/LICENSE"
# The Go standard library and runtime, linked into every Go binary, which
# go-licenses does not list.
mkdir -p "$out/$THIRD_PARTY_DIR/go"
cp "$(go env GOROOT)/LICENSE" "$(go env GOROOT)/PATENTS" "$out/$THIRD_PARTY_DIR/go/"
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
