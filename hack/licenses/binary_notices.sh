#!/bin/sh
# Third-party license notices for a Go binary of a third-party program that an
# image compiles from source: the license of each Go module the binary links.
#
#   hack/licenses/binary_notices.sh [--source [--build-module <archive>]] <binary> <out-dir>
#
# The module list is the one in the binary. `go version -m` prints it from the
# binary's Go build information: the package, the module and version of the
# program, and each module it links with its version and its `h1:` sum. The
# script writes a Go module that requires each of them at that version, with a
# go.sum that has the binary's sums, so Go refuses the source of a module that
# is not the source the binary was compiled from. It stops unless the modules
# of the package in that module are the modules of the binary, name for name
# and version for version. Then hack/licenses/notices.sh, with
# NOTICES_FOR=tool, checks each license against
# hack/licenses/allowed-licenses-tools.txt and saves the files.
#
# It writes <out-dir>/third_party/<module>/ (the license of each module, with
# the other license and notice files beside it; third_party/go/ is the Go
# standard library and runtime) and <out-dir>/README, and stops unless each
# module of the binary has a file in its directory there that is not in the
# directory of another module of the binary. The license of the program
# itself is also under third_party/, at its module path.
#
# With --source it also writes <out-dir>/source/<name>-<version>.zip: the zip
# file of the program's Go module, which is the source the binary was compiled
# from, and stops unless the sum Go computes of it is the one the binary has
# for the module. <name> is the last part of the module path that is not a
# major version (yq for github.com/mikefarah/yq/v4). The script stops for a
# program whose own module the build replaced: the zip file would be of the
# module that was not compiled. The README names the file, and for a module on
# github.com at a version that is a tag the address of that tag. The zip file stays one file, so the
# source of the program is in the image and no go.mod of it is.
#
# With --build-module it also copies <archive> to
# <out-dir>/source/build-module.tar.gz: the go.mod and go.sum of the module
# that the build compiled the program in, as a tar file with gzip. That go.mod
# is where the build set the version of each module and its replacements; the
# zip file of the program has the go.mod of the program, whose versions are
# for some modules earlier. The script stops unless the archive has the two
# files, and unless that go.mod requires each module of the binary at the
# version the binary has. It may require more: modules of the build list of
# which the binary links no package.
#
# The binary is read and not run. GO_LICENSES_BIN is as for notices.sh. GOPROXY
# and GOSUMDB are the caller's: a build stage that has the module cache of the
# stage that compiled the binary gives that cache as the proxy, and then no
# source comes from the network.
set -eu
# cd prints the directory it reached when CDPATH finds it, which would land in
# the output of $(cd ... && ...) below; a relative path is then read wrong.
unset CDPATH

# The lines of `go version -m` by their first field: the package of the
# binary, its module, a module it links, the module that replaces the one on
# the line before, and a setting of the build.
INFO_PACKAGE=path
INFO_MODULE=mod
INFO_DEPENDENCY=dep
INFO_REPLACEMENT='=>'
INFO_SETTING=build
# The version a module has when the binary was built in its source tree, which
# names no source that can be downloaded.
NO_VERSION='(devel)'
# What stands in the list of modules for a field the build information does
# not have: `read` takes two tabs with nothing between them as one.
NO_FIELD=-
# The path of the module the script writes. No package is imported from it.
NOTICES_MODULE='binary-notices.invalid'
THIRD_PARTY_DIR=third_party
# In the module the script writes: the file of the sums.
GO_SUM_FILE=go.sum
# The setting with which Go may write that file: it adds the sums of the
# go.mod files, which the binary does not carry.
MOD_MAY_WRITE='-mod=mod'
# What notices.sh collects for: a third-party program that an image compiles.
NOTICES_FOR_TOOL=tool
# Under <out-dir>: the file that says what the directory holds.
README_FILE=README
# The option that saves the source of the program, and its directory under <out-dir>.
SOURCE_OPTION=--source
SOURCE_DIR=source
# The option that names the archive of the module the build compiled in, the
# name of its copy in that directory, and the two files it has.
BUILD_MODULE_OPTION=--build-module
BUILD_MODULE_FILE=build-module.tar.gz
BUILD_MODULE_GO_MOD=go.mod
BUILD_MODULE_GO_SUM=go.sum
# The host whose module paths of three parts name a repository, and what the
# address of a tag of that repository has between the path and the version.
TAG_HOST=github.com
TAG_PATH_PARTS=3
TAG_ADDRESS_PART=/tree/
# A version that names no tag: a pseudo-version, which ends with the time and
# the start of the hash of a commit, and a version with build metadata
# (+incompatible).
PSEUDO_VERSION='[.-][0-9]{14}-[0-9a-f]{12}$'
VERSION_METADATA='+'
# The last part of a module path of a major version of 2 or more, which is
# not part of the name of the program.
MAJOR_VERSION_PART='s|/v[0-9][0-9]*$||'
# What `go mod download -json` prints for a module: the file of its zip, and its sum.
DOWNLOAD_ZIP='s/^[[:space:]]*"Zip": "\([^"]*\)".*$/\1/p'
DOWNLOAD_SUM='s/^[[:space:]]*"Sum": "\([^"]*\)".*$/\1/p'
# In the temporary directory: the build information, its modules (path,
# version, sum, and for a replaced module the path, version and sum of its
# replacement), the modules Go lists for the package, the two lists as they are
# compared, and the directory of the module.
INFO_FILE=buildinfo
MODULES_FILE=modules
LISTED_FILE=listed
MODULE_DIR=module
DOWNLOAD_FILE=download
# There too: the directory of the files of the build's module, the modules its
# go.mod requires, and the modules of the binary that are not among them.
BUILD_MODULE_DIR=build-module
BUILD_REQUIRED_FILE=build-required
BUILD_MISSING_FILE=build-missing
# One line for each package of the build that is in a module: the path and the
# version of that module.
GO_LIST_MODULE_FORMAT='{{with .Module}}{{.Path}}{{"\t"}}{{.Version}}{{end}}'

here=$(cd "$(dirname "$0")" && pwd)
usage() { sed -n '5p' "$0" >&2; exit 2; }
with_source=""
build_module=""
if [ "${1:-}" = "$SOURCE_OPTION" ]; then
  with_source=yes
  shift
  if [ "${1:-}" = "$BUILD_MODULE_OPTION" ]; then
    [ $# -ge 2 ] || usage
    build_module=$2
    shift 2
  fi
fi
[ $# -eq 2 ] || usage
binary=$1 out=$2
fail() { echo "binary_notices.sh: $binary: $*" >&2; exit 1; }
[ -f "$binary" ] || fail "no such file"
if [ -n "$build_module" ] && [ ! -f "$build_module" ]; then fail "no such archive of the build's module: $build_module"; fi

tmp=$(mktemp -d)
trap 'rm -rf "$tmp"' EXIT
tab=$(printf '\t')

go version -m "$binary" > "$tmp/$INFO_FILE"
# The first line is `<file>: go<version>`.
built_go=$(sed -n '1s/^.*: \(go[0-9][^[:space:]]*\)$/\1/p' "$tmp/$INFO_FILE")
[ -n "$built_go" ] || fail "the build information names no Go version"
# The license in third_party/go is the one of this toolchain.
[ "$built_go" = "$(go env GOVERSION)" ] || fail "built with $built_go, and the Go here is $(go env GOVERSION)"
setting() {
  awk -F '\t' -v kind="$INFO_SETTING" -v name="$1" '$2 == kind && index($3, name "=") == 1 { print substr($3, length(name) + 2) }' "$tmp/$INFO_FILE"
}
package=$(awk -F '\t' -v kind="$INFO_PACKAGE" '$2 == kind { print $3 }' "$tmp/$INFO_FILE")
[ -n "$package" ] || fail "the build information names no package"
goos=$(setting GOOS)
goarch=$(setting GOARCH)
if [ -z "$goos" ] || [ -z "$goarch" ]; then fail "the build information names no GOOS and GOARCH"; fi
# notices.sh collects for a build without cgo and without build tags.
[ "$(setting CGO_ENABLED)" = 0 ] || fail "built with cgo, which the notices are not collected for"
[ -z "$(setting -tags)" ] || fail "built with the tags '$(setting -tags)', which the notices are not collected for"

# One line for the program's module and for each module it links. A replaced
# module has no sum of its own: the line after it has its replacement's.
awk -F '\t' -v module="$INFO_MODULE" -v dependency="$INFO_DEPENDENCY" -v replacement="$INFO_REPLACEMENT" -v none="$NO_FIELD" '
  function field(text) { return text == "" ? none : text }
  function flush() { if (path != "") print path "\t" field(version) "\t" field(sum) "\t" field(new_path) "\t" field(new_version) "\t" field(new_sum); path = "" }
  $2 == module || $2 == dependency { flush(); path = $3; version = $4; sum = $5; new_path = new_version = new_sum = "" }
  $2 == replacement { new_path = $3; new_version = $4; new_sum = $5 }
  END { flush() }' "$tmp/$INFO_FILE" > "$tmp/$MODULES_FILE"
[ -s "$tmp/$MODULES_FILE" ] || fail "the build information names no module"
IFS="$tab" read -r module module_version module_sum module_replacement _ < "$tmp/$MODULES_FILE"
if [ -n "$with_source" ] && [ "$module_replacement" != "$NO_FIELD" ]; then
  fail "the build replaced $module, the module of the program, by $module_replacement: $SOURCE_OPTION saves the source of a module that is not replaced"
fi

module_dir=$tmp/$MODULE_DIR
mkdir "$module_dir"
go -C "$module_dir" mod init "$NOTICES_MODULE" 2>/dev/null
while IFS="$tab" read -r path version sum new_path new_version new_sum; do
  if [ "$version" = "$NO_FIELD" ] || [ "$version" = "$NO_VERSION" ]; then fail "$path has no version: the binary was built in a source tree"; fi
  go -C "$module_dir" mod edit -require="$path@$version"
  if [ "$new_path" != "$NO_FIELD" ]; then
    if [ "$new_version" = "$NO_FIELD" ] || [ "$new_sum" = "$NO_FIELD" ]; then fail "$path is replaced by the directory $new_path, which no version names"; fi
    go -C "$module_dir" mod edit -replace="$path@$version=$new_path@$new_version"
    path=$new_path version=$new_version sum=$new_sum
  fi
  [ "$sum" != "$NO_FIELD" ] || fail "$path@$version has no sum in the build information"
  printf '%s %s %s\n' "$path" "$version" "$sum" >> "$module_dir/$GO_SUM_FILE"
done < "$tmp/$MODULES_FILE"

# The build the binary had. Go may add the sums of the go.mod files to go.sum;
# the comparison below is what stops a requirement that Go added or raised.
export CGO_ENABLED=0 GOOS="$goos" GOARCH="$goarch"
GOFLAGS="$MOD_MAY_WRITE" go -C "$module_dir" list -deps -f "$GO_LIST_MODULE_FORMAT" "$package" > "$tmp/$LISTED_FILE.all"
LC_ALL=C sort -u "$tmp/$LISTED_FILE.all" | sed '/^$/d' > "$tmp/$LISTED_FILE"
cut -f 1,2 "$tmp/$MODULES_FILE" | LC_ALL=C sort -u > "$tmp/$MODULES_FILE.sorted"
if ! cmp -s "$tmp/$LISTED_FILE" "$tmp/$MODULES_FILE.sorted"; then
  echo "binary_notices.sh: $binary: the modules of $package here (>) are not the modules of the binary (<):" >&2
  diff "$tmp/$MODULES_FILE.sorted" "$tmp/$LISTED_FILE" >&2 || true
  exit 1
fi

NOTICES_FOR="$NOTICES_FOR_TOOL" "$here/notices.sh" save "$module_dir" "$out" "$package"

while IFS="$tab" read -r path version _; do
  # A file at or below the directory: go-licenses names the directory of a
  # license for the packages that share it, which can be below the module
  # path. A directory with no file has no license. A file below the directory
  # of another module of the binary (example.org/parent/child for
  # example.org/parent) is that module's license, not this one's.
  saved=""
  if [ -d "$out/$THIRD_PARTY_DIR/$path" ]; then
    set --
    for nested in $(awk -F '\t' -v parent="$path/" 'index($1, parent) == 1 { print $1 }' "$tmp/$MODULES_FILE"); do
      set -- "$@" -path "./$nested" -prune -o
    done
    # From inside the directory, so only module paths, which hold no glob
    # characters, reach the -path patterns.
    saved=$(cd "$out/$THIRD_PARTY_DIR" && find "./$path" "$@" -type f -print)
  fi
  [ -n "$saved" ] || fail "no license was saved for $path@$version"
done < "$tmp/$MODULES_FILE"

source_file=""
if [ -n "$with_source" ]; then
  # The zip file as Go has it after the checks above: go.sum has the binary's
  # sum for it, and the comparison here does not depend on that.
  go -C "$module_dir" mod download -json "$module@$module_version" > "$tmp/$DOWNLOAD_FILE"
  zip=$(sed -n "$DOWNLOAD_ZIP" "$tmp/$DOWNLOAD_FILE")
  zip_sum=$(sed -n "$DOWNLOAD_SUM" "$tmp/$DOWNLOAD_FILE")
  if [ -z "$zip" ] || [ ! -s "$zip" ]; then fail "Go names no zip file for $module@$module_version"; fi
  [ "$zip_sum" = "$module_sum" ] || fail "the zip file of $module@$module_version has the sum '$zip_sum', and the binary has $module_sum"
  source_file=$SOURCE_DIR/$(basename "$(printf '%s\n' "$module" | sed "$MAJOR_VERSION_PART")")-$module_version.zip
  mkdir -p "$out/$SOURCE_DIR"
  cp "$zip" "$out/$source_file"
fi
build_module_file=""
if [ -n "$build_module" ]; then
  mkdir "$tmp/$BUILD_MODULE_DIR"
  tar -xzf "$build_module" -C "$tmp/$BUILD_MODULE_DIR" || fail "$build_module is not a tar file with gzip"
  for file in "$BUILD_MODULE_GO_MOD" "$BUILD_MODULE_GO_SUM"; do
    [ -s "$tmp/$BUILD_MODULE_DIR/$file" ] || fail "$build_module has no $file"
  done
  [ "$(find "$tmp/$BUILD_MODULE_DIR" -mindepth 1 | wc -l)" -eq 2 ] || fail "$build_module has more than $BUILD_MODULE_GO_MOD and $BUILD_MODULE_GO_SUM"
  # Two regular files: a link would put a path of this stage into the image's archive.
  [ "$(find "$tmp/$BUILD_MODULE_DIR" -mindepth 1 -type f | wc -l)" -eq 2 ] || fail "$build_module has a member that is not a regular file"
  # Each `require` of that go.mod, on one line or in a block: the path and the version.
  awk '
    $1 == "require" && $2 == "(" { block = 1; next }
    block && $1 == ")" { block = 0; next }
    block && NF >= 2 { print $1 "\t" $2; next }
    $1 == "require" && NF >= 3 { print $2 "\t" $3 }' "$tmp/$BUILD_MODULE_DIR/$BUILD_MODULE_GO_MOD" | LC_ALL=C sort -u > "$tmp/$BUILD_REQUIRED_FILE"
  LC_ALL=C comm -23 "$tmp/$MODULES_FILE.sorted" "$tmp/$BUILD_REQUIRED_FILE" > "$tmp/$BUILD_MISSING_FILE"
  if [ -s "$tmp/$BUILD_MISSING_FILE" ]; then
    echo "binary_notices.sh: $binary: the $BUILD_MODULE_GO_MOD in $build_module does not require these modules of the binary at these versions:" >&2
    cat "$tmp/$BUILD_MISSING_FILE" >&2
    exit 1
  fi
  build_module_file=$SOURCE_DIR/$BUILD_MODULE_FILE
  cp "$build_module" "$out/$build_module_file"
fi
tag_address=""
# No address for a version that is not a tag: it would name no page.
not_a_tag=$(printf '%s\n' "$module_version" | LC_ALL=C grep -E "$PSEUDO_VERSION") || not_a_tag=""
case $module_version in *"$VERSION_METADATA"*) not_a_tag=$module_version ;; esac
tagged_module=$module
[ -z "$not_a_tag" ] || tagged_module=""
case $tagged_module in
  "$TAG_HOST"/*) [ "$(printf '%s\n' "$module" | awk -F / '{ print NF }')" -ne "$TAG_PATH_PARTS" ] || tag_address=https://$module$TAG_ADDRESS_PART$module_version ;;
esac
{
  echo "Licenses for $(basename "$binary"), which this image compiles from the source of"
  echo "the Go module $module at $module_version ($package, $built_go,"
  echo "$goos/$goarch)."
  echo
  echo "LICENSE: the license of $module."
  echo "$THIRD_PARTY_DIR/: the license of each Go module compiled into the binary (by module"
  echo "path), with the other license and notice files beside it (NOTICE, a second"
  echo "license file, PATENTS, AUTHORS); $THIRD_PARTY_DIR/go/ is the Go standard library and"
  echo "runtime. The modules and their versions are the ones the binary names:"
  echo "    go version -m <path of the binary>"
  echo "The source of each module is the Go module of that name at that version."
  # A replaced module: the binary has the code of its replacement.
  awk -F '\t' -v none="$NO_FIELD" '
    $4 != none {
      if (!found) print "\nThe build replaces these modules. The source of each is its replacement:"
      found = 1
      print "    " $1 " " $2 " => " $4 " " $5
    }' "$tmp/$MODULES_FILE"
  if [ -n "$source_file" ]; then
    echo
    echo "$source_file: the source code of $module at"
    echo "$module_version that the binary was compiled from: the zip file of the Go module,"
    echo "with the sum $module_sum"
    echo "(\`go mod download -json\` prints the sum of a module). The modules it"
    echo "requires are at the versions that the binary names, which for some are later"
    echo "than the versions in its go.mod."
    if [ -n "$tag_address" ]; then
      echo "The tag of that version: $tag_address"
    fi
  fi
  if [ -n "$build_module_file" ]; then
    echo
    echo "$build_module_file: the $BUILD_MODULE_GO_MOD and $BUILD_MODULE_GO_SUM of the module"
    echo "that the build compiled $package in, as a tar file"
    echo "with gzip. That $BUILD_MODULE_GO_MOD requires $module at"
    echo "$module_version and sets the versions that the build had: it requires"
    echo "each module that the binary names, at the version the binary names."
  fi
} > "$out/$README_FILE"
