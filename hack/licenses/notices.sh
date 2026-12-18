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
# check and save read hack/licenses/allowed-licenses.txt, or, with
#   NOTICES_FOR=tool, hack/licenses/allowed-licenses-tools.txt.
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
# system packages to point at. tool is for a third-party program that an image
# compiles from source (hack/licenses/binary_notices.sh runs it): the list of
# licenses is the one for such programs, the save writes third_party/ only (no
# LICENSE of this repository and no README: the caller writes the program's),
# and of a module whose license makes go-licenses copy the module's source, the
# save keeps the license and notice files and removes the rest. A module of
# such a program whose license go-licenses cannot identify has a line in
# hack/licenses/go-notice-exceptions.txt, which says how the line is checked.
set -eu
# cd prints the directory it reached when CDPATH finds it, which would land in
# the output of $(cd ... && ...) below; a relative path is then read wrong.
unset CDPATH

DEFAULT_GOOS=linux
NOTICES_FOR_IMAGE=image
NOTICES_FOR_ARCHIVE=archive
NOTICES_FOR_TOOL=tool
# The list of licenses for the Go modules of this repository, and the one for
# the modules of a third-party program, both beside this script.
ALLOWED_FILE='allowed-licenses.txt'
ALLOWED_FILE_TOOL='allowed-licenses-tools.txt'
# For a tool: the modules whose license go-licenses cannot identify.
EXCEPTIONS_FILE='go-notice-exceptions.txt'
# One line for a module: its version and the directory of its source.
GO_LIST_VERSION_FORMAT='{{.Version}}{{"\t"}}{{.Dir}}'
# What go-licenses report prints for each library with this template: its
# name, which is its directory under --save_path, and its license file.
REPORT_TEMPLATE='{{range .}}{{.Name}}{{"\t"}}{{.LicensePath}}{{"\n"}}{{end}}'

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
# the names in the one it came from, and those of them that are saved. For a
# tool: the template of the report, the report, and the files that stay.
PACKAGES_FILE=packages
TEMPLATE_FILE=report.tpl
REPORT_FILE=report
KEPT_FILE=kept
EXCEPTED_FILE=excepted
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
  "$NOTICES_FOR_IMAGE" | "$NOTICES_FOR_ARCHIVE") allowed_file=$ALLOWED_FILE ;;
  "$NOTICES_FOR_TOOL") allowed_file=$ALLOWED_FILE_TOOL ;;
  *)
    echo "notices.sh: NOTICES_FOR is '$notices_for'; give $NOTICES_FOR_IMAGE, $NOTICES_FOR_ARCHIVE or $NOTICES_FOR_TOOL" >&2
    exit 2
    ;;
esac

allowed=$(grep -v '^[[:space:]]*\(#\|$\)' "$here/$allowed_file" | paste -sd, -)
# Without pipefail the line above can't fail on its own: an unreadable or
# empty list would check against nothing.
if [ -z "$allowed" ]; then
  echo "notices.sh: no license read from $here/$allowed_file" >&2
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
tab=$(printf '\t')
# The modules go-licenses does not look at: one --ignore for each. For a tool,
# also each module of the build with a line in the list of exceptions, once
# the line is found to hold: `<module>@<version> <SPDX ID> <sha256> <file>`.
set -- "$@" --ignore "$REPO_MODULE_PREFIX"
: > "$tmp/$EXCEPTED_FILE"
if [ "$notices_for" = "$NOTICES_FOR_TOOL" ]; then
  grep -v '^[[:space:]]*\(#\|$\)' "$here/$EXCEPTIONS_FILE" > "$tmp/$EXCEPTED_FILE.lines" || [ $? -eq "$GREP_NO_MATCH" ]
  while read -r excepted spdx digest file rest; do
    module=${excepted%@*} version=${excepted##*@}
    if [ -z "$file" ] || [ -n "$rest" ] || [ "$module" = "$excepted" ]; then
      echo "notices.sh: $EXCEPTIONS_FILE: '$excepted $spdx $digest $file $rest' is not '<module>@<version> <SPDX ID> <sha256> <file>'" >&2
      exit 1
    fi
    # The file is in the top directory of the module: its copy has that name beside the module's other notices.
    case $file in
      */*)
        echo "notices.sh: $EXCEPTIONS_FILE: the file '$file' of $excepted is not in the top directory of the module" >&2
        exit 1
        ;;
    esac
    # A module that is not in this build has no version here: the line is for another program.
    found=$(go list -m -f "$GO_LIST_VERSION_FORMAT" "$module" 2>/dev/null) || continue
    module_dir=${found#*"$tab"}
    [ -n "$module_dir" ] || continue
    if [ "${found%%"$tab"*}" != "$version" ]; then
      echo "notices.sh: $EXCEPTIONS_FILE has $module at $version, and the build has ${found%%"$tab"*}: read the license of that version, then change the line" >&2
      exit 1
    fi
    case ",$allowed," in
      *",$spdx,"*) ;;
      *)
        echo "notices.sh: $EXCEPTIONS_FILE gives $module the license $spdx, which is not on $allowed_file" >&2
        exit 1
        ;;
    esac
    if [ "$(sha256sum "$module_dir/$file" | cut -d ' ' -f 1)" != "$digest" ]; then
      echo "notices.sh: $module_dir/$file is not the file with the SHA-256 that $EXCEPTIONS_FILE has for $excepted" >&2
      exit 1
    fi
    printf '%s\t%s\t%s\n' "$module" "$module_dir" "$file" >> "$tmp/$EXCEPTED_FILE"
    set -- "$@" --ignore "$module"
  done < "$tmp/$EXCEPTED_FILE.lines"
fi
"$bin" check "$@" --allowed_licenses="$allowed"
[ "$mode" = save ] || exit 0

license=${LICENSE_FILE:-$here/../../LICENSE}
"$bin" save "$@" --save_path "$out/$THIRD_PARTY_DIR"
# The packages are the arguments before the first --ignore.
packages=""
for argument in "$@"; do
  [ "$argument" != --ignore ] || break
  packages="$packages $argument"
done
if [ "$notices_for" = "$NOTICES_FOR_TOOL" ]; then
  # For a license with a source condition (MPL-2.0), go-licenses copies the
  # directory of the license file with everything under it: the module's
  # source. What stays is, in the directory of each library, its license file
  # and each file with a license or notice name. The loop below then saves
  # the same names from the module's source, as for every other library.
  printf '%s' "$REPORT_TEMPLATE" > "$tmp/$TEMPLATE_FILE"
  "$bin" report "$@" --template "$tmp/$TEMPLATE_FILE" > "$tmp/$REPORT_FILE"
  : > "$tmp/$KEPT_FILE"
  while IFS="$tab" read -r library license_path; do
    [ -n "$library" ] || continue
    saved_dir=$out/$THIRD_PARTY_DIR/$library
    if [ ! -d "$saved_dir" ]; then
      echo "notices.sh: go-licenses reports the library $library and saved no directory for it" >&2
      exit 1
    fi
    printf '%s\n' "$saved_dir/$(basename "$license_path")" >> "$tmp/$KEPT_FILE"
    for file in "$saved_dir"/*; do
      [ -f "$file" ] || continue
      name=$(basename "$file")
      # The name, when it is a license name and not one of the other suffixes.
      # No quiet grep at the end of the pipe: tests/test_no_pipe_into_quiet_grep.py.
      license_name=$(printf '%s\n' "$name" | LC_ALL=C grep -i -E "$LICENSE_FILE_NAME" | LC_ALL=C grep -v -i -E "$NOT_TEXT_SUFFIX") || license_name=""
      if [ -n "$license_name" ]; then
        printf '%s\n' "$file" >> "$tmp/$KEPT_FILE"
      fi
    done
  done < "$tmp/$REPORT_FILE"
  if [ ! -s "$tmp/$KEPT_FILE" ]; then
    echo "notices.sh: go-licenses reports no library of$packages" >&2
    exit 1
  fi
  LC_ALL=C sort -u "$tmp/$KEPT_FILE" > "$tmp/$KEPT_FILE.sorted"
  # The source that go-licenses copied has the modes of the module cache,
  # where no directory can be written.
  chmod -R u+w "$out/$THIRD_PARTY_DIR"
  find "$out/$THIRD_PARTY_DIR" -type f > "$tmp/$SAVED_FILE.all"
  LC_ALL=C sort "$tmp/$SAVED_FILE.all" > "$tmp/$SAVED_FILE.all.sorted"
  LC_ALL=C comm -23 "$tmp/$SAVED_FILE.all.sorted" "$tmp/$KEPT_FILE.sorted" > "$tmp/$SAVED_FILE.removed"
  while IFS= read -r file; do
    rm -f "$file"
  done < "$tmp/$SAVED_FILE.removed"
  # Each directory that is now empty, the deepest first; rmdir leaves the others.
  find "$out/$THIRD_PARTY_DIR" -depth -type d -exec rmdir {} \; 2>/dev/null || true
  # The file that the line names, and the other license and notice files, of
  # each module with a line in the list of exceptions, which go-licenses did
  # not save.
  while IFS="$tab" read -r module module_dir excepted_file; do
    mkdir -p "$out/$THIRD_PARTY_DIR/$module"
    # The file the line names, whatever its name: it is the license that a person read.
    cp "$module_dir/$excepted_file" "$out/$THIRD_PARTY_DIR/$module/$excepted_file"
    LC_ALL=C ls "$module_dir" > "$tmp/$NAMES_FILE"
    LC_ALL=C grep -i -E "$LICENSE_FILE_NAME" "$tmp/$NAMES_FILE" > "$tmp/$LICENSE_NAMES_FILE.named" || [ $? -eq "$GREP_NO_MATCH" ]
    LC_ALL=C grep -v -i -E "$NOT_TEXT_SUFFIX" "$tmp/$LICENSE_NAMES_FILE.named" > "$tmp/$LICENSE_NAMES_FILE" || [ $? -eq "$GREP_NO_MATCH" ]
    while IFS= read -r file; do
      [ ! -f "$module_dir/$file" ] || cp "$module_dir/$file" "$out/$THIRD_PARTY_DIR/$module/$file"
    done < "$tmp/$LICENSE_NAMES_FILE"
  done < "$tmp/$EXCEPTED_FILE"
fi
# go-licenses saves one license file of a directory and the NOTICE beside it.
# Save the other license and notice files of that directory too. The saved
# directory is named for the import path the packages under the license file
# share. So the license file is in the directory that a package at or under
# that path gives for it, or in one above it up to the root of the package's
# module: the first that holds the same file is where it came from.
# shellcheck disable=SC2086 # the packages are words
go list -deps -f "$GO_LIST_PACKAGE_FORMAT" $packages > "$tmp/$PACKAGES_FILE"
# A binary without a dependency has no file here, and maybe no directory.
mkdir -p "$out/$THIRD_PARTY_DIR"
find "$out/$THIRD_PARTY_DIR" -type f > "$tmp/$SAVED_FILE.unsorted"
LC_ALL=C sort "$tmp/$SAVED_FILE.unsorted" > "$tmp/$SAVED_FILE"
done_dir=""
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
# The Go standard library and runtime, linked into every Go binary, which
# go-licenses does not list.
mkdir -p "$out/$THIRD_PARTY_DIR/go"
cp "$(go env GOROOT)/LICENSE" "$(go env GOROOT)/PATENTS" "$out/$THIRD_PARTY_DIR/go/"
# A tool's own license and its README are the caller's to write.
[ "$notices_for" != "$NOTICES_FOR_TOOL" ] || exit 0
cp "$license" "$out/LICENSE"
{
  echo "Licenses for the software in this $notices_for built from $REPO_URL."
  echo
  echo "LICENSE: kube-agents, Apache License 2.0."
  printf 'third_party/: the license of each Go module compiled into%s\n' "$(for pkg in $packages; do printf ' %s' "$(basename "$pkg")"; done)"
  echo "(by module path), with the other license and notice files beside it (NOTICE, a"
  echo "second license file, PATENTS, AUTHORS); third_party/go/ is the Go standard"
  echo "library and runtime, linked into each of them."
  if [ "$notices_for" = "$NOTICES_FOR_IMAGE" ]; then
    echo ""
    echo "Operating system packages, their licenses and their source: $SOURCE_PAGE"
  fi
} > "$out/README"
