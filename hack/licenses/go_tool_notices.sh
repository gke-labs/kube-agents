#!/bin/sh
# Third-party license notices and reciprocal source archives for an external Go
# CLI shipped in an image (such as gh in credential-proxy).
#
#   hack/licenses/go_tool_notices.sh save <module-dir> <out-licenses-dir> <out-src-dir> <tool-name> <self-module> <package>...
#
# Uses `go list -deps` over the target build platform (CGO_ENABLED=0, GOOS
# defaulting to linux) so every third-party Go module compiled into the tool is
# covered, including modules whose LICENSE file sits above a nested package
# directory that go-licenses alone classifies as Unknown.
#
# Also runs `go-licenses report` (from GO_LICENSES_BIN, or built from
# hack/licenses/go.mod) with a fail-closed license allowlist: permissive
# licenses pass, reciprocal (MPL-2.0) modules have their verified module cache
# zip copied into <out-src-dir>, Unknown-classified modules are classified via
# Google's pinned `licenseclassifier/v2` (`identify_license -headers`, from
# IDENTIFY_LICENSE_BIN or built from hack/licenses/go.mod) against the same
# SPDX allowlist with zero uncovered substantive lines, and any other license
# fails the build.
#
# identify_license v2.0.0 can panic after it has classified its files: a worker
# in backend.ClassifyLicenses calls wg.Done() and then sends on a channel that
# another goroutine closes once wg.Wait() returns. The classification does not
# depend on that race, so a run that ends in that panic, and only that one, is
# run again, up to IDENTIFY_MAX_ATTEMPTS attempts in total. Any other failure
# is handled as before, with no further attempt, and the panic on every attempt
# fails closed.
set -eu
# cd prints the directory it reached when CDPATH finds it, which would land in
# the output of $(cd ... && ...) below; a relative path is then read wrong.
unset CDPATH

readonly SAVE_MODE=save
readonly MIN_ARGS=7
readonly SHIFT_ARGS=6
readonly DEPS_FIELD_COUNT=5
readonly DEFAULT_GOOS=linux
readonly GO_LICENSES_PKG=github.com/google/go-licenses/v2
readonly IDENTIFY_LICENSE_PKG=github.com/google/licenseclassifier/v2/tools/identify_license
readonly THIRD_PARTY_DIR=third_party
readonly GO_STDLIB_DIR=go
readonly README_NAME=README
readonly GO_LIST_DEPS_FORMAT='{{with .Module}}{{$.ImportPath}}{{"\t"}}{{.Path}}{{"\t"}}{{.Version}}{{"\t"}}{{.Dir}}{{"\t"}}{{$.Dir}}{{end}}'
readonly LICENSE_FILE_NAME='^((un)?licen[cs]e|copying|copyright|notice|authors|patents)'
readonly NOT_TEXT_SUFFIX='\.(go|s|c|h|js|cjs|mjs|ts|json|html|htm|css|xml|yml|yaml|toml)$'
readonly ALLOWED_PERMISSIVE_SPDX_LIST='0BSD Apache-2.0 BSD-2-Clause BSD-3-Clause BSL-1.0 CC0-1.0 ISC MIT MIT-0 OFL-1.1 Unlicense Zlib'
readonly MPL_2_0_SPDX='MPL-2.0'
readonly UNKNOWN_LICENSE=Unknown
readonly CLASS_DISALLOWED=disallowed
readonly CLASS_MPL2=mpl2
readonly CLASS_PERMISSIVE=permissive
readonly CLASS_UNVERIFIED=unverified
readonly COPYRIGHT_MATCH_PREFIX='Copyright:'
readonly START_LINE_MARKER='start: '
readonly END_LINE_MARKER=', end: '
readonly NO_MATCH_ERR="Couldn't classify license(s)"
readonly IDENTIFY_RACE_PANIC='panic: send on closed channel'
readonly IDENTIFY_MAX_ATTEMPTS=5
readonly GREP_NO_MATCH=1
readonly SOURCE_PAGE='https://gke-labs.github.io/kube-agents/reference/third-party-software/'
readonly DIR_MODE=0755
readonly FILE_MODE=0644

here=$(cd "$(dirname "$0")" && pwd)

usage() {
  echo "usage: $0 $SAVE_MODE <module-dir> <out-licenses-dir> <out-src-dir> <tool-name> <self-module> <package>..." >&2
  exit 2
}

[ $# -ge "$MIN_ARGS" ] || usage
mode=$1
mod_dir=$2
out_licenses=$3
out_src=$4
tool_name=$5
self_module=$6
shift "$SHIFT_ARGS"

[ "$mode" = "$SAVE_MODE" ] || usage

mkdir -p "$out_licenses" "$out_src"
out_licenses=$(cd "$out_licenses" && pwd)
out_src=$(cd "$out_src" && pwd)

tmp=$(mktemp -d)
trap 'rm -rf "$tmp"' EXIT

bin=${GO_LICENSES_BIN:-}
if [ -z "$bin" ]; then
  bin=$tmp/go-licenses
  GOOS="" GOARCH="" go -C "$here" build -o "$bin" "$GO_LICENSES_PKG"
fi

identify_bin=${IDENTIFY_LICENSE_BIN:-}
if [ -z "$identify_bin" ]; then
  identify_bin=$tmp/identify_license
  GOOS="" GOARCH="" go -C "$here" build -o "$identify_bin" "$IDENTIFY_LICENSE_PKG"
fi

export CGO_ENABLED=0 GOOS="${GOOS:-$DEFAULT_GOOS}"

cd "$mod_dir"

deps_file=$tmp/deps.tsv
go list -deps -f "$GO_LIST_DEPS_FORMAT" "$@" > "$deps_file"

# Collect every license/notice file for each third-party module directory and
# every directory between a linked package and its module root.
pairs_file=$tmp/pairs.tsv
awk -F '\t' -v self="$self_module" -v nf="$DEPS_FIELD_COUNT" '
  NF == nf && $2 != "" && $2 != self && $4 != "" {
    print $2 "\t" $3 "\t" $4 "\t" $5
  }
' "$deps_file" | LC_ALL=C sort -u > "$pairs_file"

if [ ! -s "$pairs_file" ]; then
  echo "go_tool_notices.sh: no third-party Go modules found for $tool_name" >&2
  exit 1
fi

mkdir -p "$out_licenses/$THIRD_PARTY_DIR"

# Enumerate every unique directory from pkg_dir up to mod_dir for each module.
scan_dirs_file=$tmp/scan_dirs.tsv
tab=$(printf '\t')
: > "$scan_dirs_file"
while IFS="$tab" read -r mod_path mod_ver mdir pdir; do
  cur=$pdir
  while [ -n "$cur" ]; do
    printf '%s\t%s\t%s\t%s\n' "$mod_path" "$mod_ver" "$mdir" "$cur" >> "$scan_dirs_file"
    if [ "$cur" = "$mdir" ]; then
      break
    fi
    parent=$(dirname "$cur")
    if [ "$parent" = "$cur" ]; then
      break
    fi
    cur=$parent
  done
done < "$pairs_file"
LC_ALL=C sort -u "$scan_dirs_file" > "$tmp/scan_dirs.sorted"
mv "$tmp/scan_dirs.sorted" "$scan_dirs_file"

modules_with_license=$tmp/modules_with_license.txt
mod_collected_files=$tmp/mod_collected_files.tsv
: > "$modules_with_license"
: > "$mod_collected_files"

is_non_license_filename() {
  lower=$(printf '%s' "$1" | tr '[:upper:]' '[:lower:]')
  case "$lower" in
    notice* | authors* | contributors* | patents*) return 0 ;;
    *) return 1 ;;
  esac
}

is_allowed_permissive_spdx() {
  case " $ALLOWED_PERMISSIVE_SPDX_LIST " in
    *" $1 "*) return 0 ;;
    *) return 1 ;;
  esac
}

# run_identify <file> <matches-out> <stderr-out>: 0 when an attempt succeeds and
# 1 otherwise, after running identify_license again for each attempt that ended
# in IDENTIFY_RACE_PANIC.
run_identify() {
  r_attempt=1
  while ! "$identify_bin" -headers "$1" > "$2" 2> "$3"; do
    if [ "$r_attempt" -ge "$IDENTIFY_MAX_ATTEMPTS" ] || ! grep -F -q "$IDENTIFY_RACE_PANIC" "$3"; then
      return 1
    fi
    echo "go_tool_notices.sh: identify_license ended in '$IDENTIFY_RACE_PANIC' on $1 (attempt $r_attempt of $IDENTIFY_MAX_ATTEMPTS); running it again" >&2
    r_attempt=$((r_attempt + 1))
  done
}

classify_unknown_file() {
  c_is_lic=$1
  c_file=$2
  c_matches=$tmp/identify_matches.txt
  c_err=$tmp/identify_err.txt
  if ! run_identify "$c_file" "$c_matches" "$c_err"; then
    if [ ! -s "$c_matches" ] && grep -F -q "$NO_MATCH_ERR" "$c_err"; then
      if [ "$c_is_lic" = "1" ]; then
        echo "$CLASS_UNVERIFIED"
      else
        echo "$CLASS_PERMISSIVE"
      fi
    else
      echo "go_tool_notices.sh: identify_license failed on $c_file:" >&2
      cat "$c_err" >&2
      echo "$CLASS_DISALLOWED"
    fi
    return 0
  fi
  awk \
    -v is_lic="$c_is_lic" \
    -v target_path="$c_file" \
    -v allowed_list="$ALLOWED_PERMISSIVE_SPDX_LIST" \
    -v mpl2_spdx="$MPL_2_0_SPDX" \
    -v copyright_pfx="$COPYRIGHT_MATCH_PREFIX" \
    -v start_marker="$START_LINE_MARKER" \
    -v end_marker="$END_LINE_MARKER" \
    -v cls_disallowed="$CLASS_DISALLOWED" \
    -v cls_mpl2="$CLASS_MPL2" \
    -v cls_perm="$CLASS_PERMISSIVE" \
    -v cls_unverified="$CLASS_UNVERIFIED" '
    BEGIN {
      n = split(allowed_list, arr, " ")
      for (i = 1; i <= n; i++) {
        allowed[arr[i]] = 1
      }
      pfx = target_path " "
      pfx_len = length(pfx)
      start_len = length(start_marker)
      end_len = length(end_marker)
    }
    NR == FNR {
      if ($0 == "") {
        next
      }
      if (substr($0, 1, pfx_len) != pfx) {
        disallowed = 1
        next
      }
      rest = substr($0, pfx_len + 1)
      sp = index(rest, " (")
      if (sp == 0) {
        disallowed = 1
        next
      }
      name = substr(rest, 1, sp - 1)
      meta = substr(rest, sp + 2)
      s_line = 0
      e_line = 0
      s_idx = index(meta, start_marker)
      e_idx = index(meta, end_marker)
      if (s_idx > 0 && e_idx > s_idx) {
        s_line = substr(meta, s_idx + start_len, e_idx - (s_idx + start_len)) + 0
        e_rest = substr(meta, e_idx + end_len)
        sub(/\).*/, "", e_rest)
        e_line = e_rest + 0
      }
      if (index(name, copyright_pfx) == 1) {
        for (l = s_line; l > 0 && l <= e_line; l++) {
          covered[l] = 1
        }
        next
      }
      if (name == mpl2_spdx) {
        has_mpl2 = 1
        lic_matches++
        for (l = s_line; l > 0 && l <= e_line; l++) {
          covered[l] = 1
          lic_covered[l] = 1
        }
      } else if (name in allowed) {
        lic_matches++
        for (l = s_line; l > 0 && l <= e_line; l++) {
          covered[l] = 1
          lic_covered[l] = 1
        }
      } else {
        disallowed = 1
      }
      next
    }
    is_lic == "1" {
      line = tolower($0)
      gsub(/\r/, "", line)
      gsub(/^[[:space:]]+|[[:space:]]+$/, "", line)
      if (line == "" || line ~ /^[-=*_]+$/ || line ~ /^(the[[:space:]]+)?(mit|isc|bsd([[:space:]]+[23]-clause)?|apache|mozilla public)[[:space:]]+license([[:space:]]*\(mit\)|([[:space:]]*,)?[[:space:]]+(v\.?[[:space:]]*|version[[:space:]]+)[0-9.]+)?$/) {
        next
      }
      if (FNR in lic_covered) {
        lic_subst++
      }
      if (!(FNR in covered)) {
        uncovered_subst++
      }
    }
    END {
      if (disallowed) {
        print cls_disallowed
      } else if (is_lic == "1") {
        if (lic_matches == 0 || lic_subst == 0 || uncovered_subst > 0) {
          print cls_unverified
        } else if (has_mpl2) {
          print cls_mpl2
        } else {
          print cls_perm
        }
      } else {
        if (has_mpl2) {
          print cls_mpl2
        } else {
          print cls_perm
        }
      }
    }
  ' "$c_matches" "$c_file"
}

while IFS="$tab" read -r mod_path _mod_ver mdir scan_dir; do
  [ -d "$scan_dir" ] || continue
  rel=${scan_dir#"$mdir"}
  rel=${rel#/}
  dest_dir=$out_licenses/$THIRD_PARTY_DIR/$mod_path
  if [ -n "$rel" ]; then
    dest_dir=$dest_dir/$rel
  fi
  LC_ALL=C ls "$scan_dir" > "$tmp/names"
  LC_ALL=C grep -i -E "$LICENSE_FILE_NAME" "$tmp/names" > "$tmp/named" || [ $? -eq "$GREP_NO_MATCH" ]
  LC_ALL=C grep -v -i -E "$NOT_TEXT_SUFFIX" "$tmp/named" > "$tmp/filtered" || [ $? -eq "$GREP_NO_MATCH" ]
  while IFS= read -r fname; do
    [ -n "$fname" ] || continue
    [ -f "$scan_dir/$fname" ] || continue
    [ -s "$scan_dir/$fname" ] || continue
    mkdir -p "$dest_dir"
    if [ ! -e "$dest_dir/$fname" ]; then
      cp "$scan_dir/$fname" "$dest_dir/$fname"
    fi
    is_license_file=1
    if is_non_license_filename "$fname"; then
      is_license_file=0
    else
      printf '%s\n' "$mod_path" >> "$modules_with_license"
    fi
    printf '%s\t%s\t%s\n' "$mod_path" "$is_license_file" "$dest_dir/$fname" >> "$mod_collected_files"
  done < "$tmp/filtered"
done < "$scan_dirs_file"

# Every linked third-party module must have at least one license text file.
LC_ALL=C sort -u "$modules_with_license" > "$tmp/modules_with_license.sorted"
awk -F '\t' '{ print $1 }' "$pairs_file" | LC_ALL=C sort -u > "$tmp/all_modules.sorted"
missing_file=$tmp/missing_modules.txt
comm -23 "$tmp/all_modules.sorted" "$tmp/modules_with_license.sorted" > "$missing_file"
if [ -s "$missing_file" ]; then
  echo "go_tool_notices.sh: modules missing a license text file for $tool_name:" >&2
  cat "$missing_file" >&2
  exit 1
fi

# Go standard library and runtime notices.
mkdir -p "$out_licenses/$THIRD_PARTY_DIR/$GO_STDLIB_DIR"
cp "$(go env GOROOT)/LICENSE" "$(go env GOROOT)/PATENTS" "$out_licenses/$THIRD_PARTY_DIR/$GO_STDLIB_DIR/"

# Audit license classifications with go-licenses report (fail-closed allowlist),
# bundling verified module zips for reciprocal (MPL-2.0) modules. Use a trailing
# slash on --ignore so sibling modules sharing $self_module's prefix are never
# skipped (exact $self_module matches are skipped below).
report_file=$tmp/report.csv
"$bin" report "$@" --ignore "${self_module}/" > "$report_file"
if [ ! -s "$report_file" ]; then
  echo "go_tool_notices.sh: go-licenses report produced no entries for $tool_name" >&2
  exit 1
fi

# Map import paths to (module_path, module_version).
pkg_mod_file=$tmp/pkg_mod.tsv
awk -F '\t' -v self="$self_module" -v nf="$DEPS_FIELD_COUNT" '
  NF == nf && $2 != "" && $2 != self {
    print $1 "\t" $2 "\t" $3
  }
' "$deps_file" | LC_ALL=C sort -u > "$pkg_mod_file"

resolve_module_for_pkg() {
  pkg=$1
  awk -F '\t' -v target="$pkg" '
    $1 == target { print $2 "\t" $3; found = 1; exit }
    $2 == target || index(target, $2 "/") == 1 {
      if (length($2) > best_len) {
        best_len = length($2)
        best = $2 "\t" $3
      }
    }
    END { if (!found && best != "") print best }
  ' "$pkg_mod_file"
}

escape_go_cache_component() {
  printf '%s' "$1" | sed 's/\([A-Z]\)/!\1/g' | tr '[:upper:]' '[:lower:]'
}

gomodcache=$(go env GOMODCACHE)
reciprocal_mods=$tmp/reciprocal_mods.tsv
: > "$reciprocal_mods"

while IFS=',' read -r rep_pkg _rep_url rep_lic; do
  [ -n "$rep_pkg" ] || continue
  if [ "$rep_pkg" = "$self_module" ]; then
    continue
  fi
  if is_allowed_permissive_spdx "$rep_lic"; then
    continue
  fi
  if [ "$rep_lic" = "$MPL_2_0_SPDX" ]; then
    resolved=$(resolve_module_for_pkg "$rep_pkg")
    if [ -z "$resolved" ]; then
      echo "go_tool_notices.sh: could not resolve module for reciprocal package $rep_pkg ($rep_lic)" >&2
      exit 1
    fi
    printf '%s\t%s\n' "$resolved" "$rep_lic" >> "$reciprocal_mods"
    continue
  fi
  if [ "$rep_lic" = "$UNKNOWN_LICENSE" ]; then
    resolved=$(resolve_module_for_pkg "$rep_pkg")
    if [ -z "$resolved" ]; then
      echo "go_tool_notices.sh: could not resolve module for Unknown-classified package $rep_pkg" >&2
      exit 1
    fi
    unk_mod=$(printf '%s' "$resolved" | cut -f1)
    unk_ver=$(printf '%s' "$resolved" | cut -f2)
    # Inspect only the files collected directly for $unk_mod (never nested child modules).
    # Scan every collected file for disallowed/MPL text, and require EVERY actual
    # license file (not NOTICE/AUTHORS/PATENTS) to verify as permissive or MPL-2.0.
    unk_files=$tmp/unk_files.tsv
    awk -F '\t' -v m="$unk_mod" '$1 == m { print $2 "\t" $3 }' "$mod_collected_files" | LC_ALL=C sort -u > "$unk_files"
    if [ ! -s "$unk_files" ]; then
      echo "go_tool_notices.sh: Unknown-classified module $unk_mod has no collected license files" >&2
      exit 1
    fi
    has_disallowed=0
    has_reciprocal=0
    lic_file_count=0
    unverified_lic_count=0
    while IFS="$tab" read -r is_lic uf; do
      verdict=$(classify_unknown_file "$is_lic" "$uf")
      case "$verdict" in
        "$CLASS_DISALLOWED")
          has_disallowed=1
          ;;
        "$CLASS_MPL2")
          has_reciprocal=1
          if [ "$is_lic" = "1" ]; then
            lic_file_count=$((lic_file_count + 1))
          fi
          ;;
        "$CLASS_PERMISSIVE")
          if [ "$is_lic" = "1" ]; then
            lic_file_count=$((lic_file_count + 1))
          fi
          ;;
        *)
          if [ "$is_lic" = "1" ]; then
            lic_file_count=$((lic_file_count + 1))
            unverified_lic_count=$((unverified_lic_count + 1))
          fi
          ;;
      esac
    done < "$unk_files"
    if [ "$has_disallowed" -ne 0 ]; then
      echo "go_tool_notices.sh: Unknown-classified module $unk_mod contains disallowed license text" >&2
      exit 1
    fi
    if [ "$lic_file_count" -eq 0 ] || [ "$unverified_lic_count" -ne 0 ]; then
      echo "go_tool_notices.sh: Unknown-classified module $unk_mod has unverified license file(s)" >&2
      exit 1
    fi
    if [ "$has_reciprocal" -ne 0 ]; then
      printf '%s\t%s\t%s\n' "$unk_mod" "$unk_ver" "$MPL_2_0_SPDX" >> "$reciprocal_mods"
    fi
    continue
  fi
  echo "go_tool_notices.sh: disallowed or unapproved license '$rep_lic' in $rep_pkg ($tool_name)" >&2
  exit 1
done < "$report_file"

LC_ALL=C sort -u "$reciprocal_mods" > "$tmp/reciprocal_mods.sorted"
mv "$tmp/reciprocal_mods.sorted" "$reciprocal_mods"

bundled_list=$tmp/bundled_list.txt
: > "$bundled_list"

while IFS="$tab" read -r r_mod r_ver r_lic; do
  [ -n "$r_mod" ] || continue
  escaped_mod=$(escape_go_cache_component "$r_mod")
  escaped_ver=$(escape_go_cache_component "$r_ver")
  src_zip=$gomodcache/cache/download/$escaped_mod/@v/$escaped_ver.zip
  if [ ! -s "$src_zip" ]; then
    echo "go_tool_notices.sh: verified module zip missing for reciprocal dependency $r_mod@$r_ver ($r_lic): $src_zip" >&2
    exit 1
  fi
  archive_name=$(printf '%s' "$r_mod" | tr '/' '-')-$r_ver.zip
  cp "$src_zip" "$out_src/$archive_name"
  printf '%s (%s): %s\n' "$r_mod@$r_ver" "$r_lic" "$archive_name" >> "$bundled_list"
done < "$reciprocal_mods"

{
  echo "Third-party license notices for $tool_name ($self_module)."
  echo
  echo "LICENSE: license of $tool_name itself."
  echo "third_party/: license and notice files of every Go module linked into $tool_name"
  echo "(by module path), plus third_party/go/ for the Go standard library and runtime."
  if [ -s "$bundled_list" ]; then
    echo
    echo "Reciprocal-licensed Go module source archives bundled beside this image's notices:"
    sed 's/^/  - /' "$bundled_list"
  fi
  echo
  echo "Operating system packages, their licenses and their source: $SOURCE_PAGE"
} > "$out_licenses/$README_NAME"

if [ -s "$bundled_list" ]; then
  {
    echo "Reciprocal-licensed Go module source archives for $tool_name ($self_module)."
    echo
    echo "Each zip is the verified Go module source archive from the module cache used to"
    echo "resolve the dependencies of $tool_name:"
    sed 's/^/  - /' "$bundled_list"
  } > "$out_src/$README_NAME"
else
  echo "No reciprocal-licensed Go module dependencies are linked into $tool_name ($self_module)." > "$out_src/$README_NAME"
fi

find "$out_licenses" "$out_src" -type d -exec chmod "$DIR_MODE" {} +
find "$out_licenses" "$out_src" -type f -exec chmod "$FILE_MODE" {} +
