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
# zip copied into <out-src-dir>, Unknown-classified modules must carry verified
# permissive (or MPL-2.0) license text in their own collected files, and any
# other license fails the build.
set -eu

readonly SAVE_MODE=save
readonly MIN_ARGS=7
readonly SHIFT_ARGS=6
readonly DEPS_FIELD_COUNT=5
readonly DEFAULT_GOOS=linux
readonly GO_LICENSES_PKG=github.com/google/go-licenses/v2
readonly THIRD_PARTY_DIR=third_party
readonly GO_STDLIB_DIR=go
readonly README_NAME=README
readonly GO_LIST_DEPS_FORMAT='{{with .Module}}{{$.ImportPath}}{{"\t"}}{{.Path}}{{"\t"}}{{.Version}}{{"\t"}}{{.Dir}}{{"\t"}}{{$.Dir}}{{end}}'
readonly LICENSE_FILE_NAME='^((un)?licen[cs]e|copying|copyright|notice|authors|patents)'
readonly NOT_TEXT_SUFFIX='\.(go|s|c|h|js|cjs|mjs|ts|json|html|htm|css|xml|yml|yaml|toml)$'
readonly MPL_2_0_SPDX='MPL-2.0'
readonly UNKNOWN_LICENSE=Unknown
readonly CLASS_DISALLOWED=disallowed
readonly CLASS_MPL2=mpl2
readonly CLASS_PERMISSIVE=permissive
readonly CLASS_UNVERIFIED=unverified
readonly DISALLOWED_TEXT_RE='gnu (afferro |affero |lesser |library )?general public license|common development and distribution license|eclipse public license|server side public license|european union public licence|business source license|elastic license|commons clause|creative commons attribution-noncommercial'
readonly PROPRIETARY_OR_NEGATED_RE='not in the public domain|commercial use prohibited|all other code is proprietary|proprietary|confidential'
readonly VERIFIED_PERMISSIVE_CLAUSE_RE='licensed under the apache license, version 2\\.0|permission is hereby granted, free of charge|redistribution and use in source and binary forms|permission to use, copy, modify, and(/or)? distribute|this is free and unencumbered software released into the public domain|boost software license - version 1\\.0|cc0 1\\.0 universal'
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

classify_unknown_file() {
  awk \
    -v disallowed_re="$DISALLOWED_TEXT_RE" \
    -v neg_re="$PROPRIETARY_OR_NEGATED_RE" \
    -v perm_re="$VERIFIED_PERMISSIVE_CLAUSE_RE" \
    -v cls_disallowed="$CLASS_DISALLOWED" \
    -v cls_mpl2="$CLASS_MPL2" \
    -v cls_perm="$CLASS_PERMISSIVE" \
    -v cls_unverified="$CLASS_UNVERIFIED" '
    {
      line = tolower($0)
      gsub(/\r/, "", line)
      trimmed = line
      gsub(/^[[:space:]]+|[[:space:]]+$/, "", trimmed)
      if (trimmed == "") {
        in_sec_112 = 0
        next
      }
      if (pending_mpl_ver) {
        if (trimmed ~ /^(version|v\.?)[[:space:]]*2\.0([^0-9]|$)/) {
          mpl2_found = 1
        } else {
          mpl_non2_found = 1
        }
        pending_mpl_ver = 0
      }
      if (pending_apache_ver) {
        if (trimmed ~ /^version[[:space:]]+2\.0([^0-9]|$)/) {
          perm_found = 1
        }
        pending_apache_ver = 0
      }
      if (trimmed ~ /^1\.12\.[[:space:]]*"?secondary license"?[[:space:]]+means/) {
        in_sec_112 = 1
      }
      if (line ~ /mozilla public license/) {
        if (line ~ /mozilla public license[[:space:]]*,?[[:space:]]*(v\.?[[:space:]]*|version[[:space:]]*)?2\.0([^0-9]|$)/) {
          mpl2_found = 1
        } else if (line ~ /mozilla public license[[:space:]]*,?[[:space:]]*(v\.?[[:space:]]*|version[[:space:]]*)[0-9]/ && line !~ /2\.0/) {
          mpl_non2_found = 1
        } else {
          pending_mpl_ver = 1
        }
      }
      if (line ~ /apache license/) {
        if (line ~ /apache license[[:space:]]*,?[[:space:]]*version[[:space:]]+2\.0([^0-9]|$)/) {
          perm_found = 1
        } else if (trimmed ~ /^apache license$/) {
          pending_apache_ver = 1
        }
      }
      if (line ~ neg_re) {
        neg_found = 1
      }
      if (line ~ disallowed_re) {
        if (in_sec_112) {
          disallowed_in_112 = 1
        } else {
          disallowed_outside_112 = 1
        }
      }
      if (line ~ perm_re) {
        perm_found = 1
      }
    }
    END {
      if (pending_mpl_ver) {
        mpl_non2_found = 1
      }
      if (disallowed_outside_112 || mpl_non2_found || neg_found) {
        print cls_disallowed
      } else if (disallowed_in_112 && !mpl2_found) {
        print cls_disallowed
      } else if (mpl2_found) {
        print cls_mpl2
      } else if (perm_found) {
        print cls_perm
      } else {
        print cls_unverified
      }
    }
  ' "$1"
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
  case "$rep_lic" in
    0BSD | Apache-2.0 | BSD-2-Clause | BSD-3-Clause | BSL-1.0 | CC0-1.0 | ISC | MIT | MIT-0 | OFL-1.1 | Unlicense | Zlib)
      continue
      ;;
    "$MPL_2_0_SPDX")
      resolved=$(resolve_module_for_pkg "$rep_pkg")
      if [ -z "$resolved" ]; then
        echo "go_tool_notices.sh: could not resolve module for reciprocal package $rep_pkg ($rep_lic)" >&2
        exit 1
      fi
      printf '%s\t%s\n' "$resolved" "$rep_lic" >> "$reciprocal_mods"
      continue
      ;;
  esac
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
      verdict=$(classify_unknown_file "$uf")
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
fi

find "$out_licenses" "$out_src" -type d -exec chmod "$DIR_MODE" {} +
find "$out_licenses" "$out_src" -type f -exec chmod "$FILE_MODE" {} +
