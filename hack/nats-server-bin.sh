#!/usr/bin/env bash
# Print the path of a nats-server binary taken from a pinned image, fetching
# and caching it first if needed (#8350). No container runtime is involved:
# the image's blobs are read with `crane` and the binary is untarred from the
# layer that carries it.
#
#   hack/nats-server-bin.sh [<image>@sha256:<digest>]
#   hack/nats-server-bin.sh --matrix
#
# With no argument the image is the bus pin, defaultA2ANATSImage in the
# operator (the constant `make images-check` holds to images.json), so a
# caller follows the pin. A reference without a digest is refused: the binary
# a test runs must be the one the pin names.
#
# --matrix prints, as one JSON array for a CI matrix, the versions the bus
# tests run on: the pin (label "pin") and each images.json entry with
# override A2A_NATS_HOP_IMAGES (label "hop <version>"; none until the hop
# images are listed), each with its reference, digest and version (the tag's
# leading semver).
#
# Linux only: the binary is a Linux one, and the script uses bash 4
# (mapfile), sha256sum, jq and crane.
#
# Every blob is checked against its digest before it is used: the index (or
# single manifest) against the reference's digest, the platform manifest
# against the index's entry, and the layer against the manifest's entry.
#
# Environment:
#   NATS_SERVER_BIN_REGISTRY  read docker.io/library images through this
#                             registry instead (CI sets mirror.gcr.io, which
#                             serves them by the same digests, #7033).
#   NATS_SERVER_BIN_CACHE     cache directory (default
#                             ${XDG_CACHE_HOME:-$HOME/.cache}/kube-agents/nats-server).
#   NATS_SERVER_BIN_PLATFORM  os/arch to take (default linux/ the host's arch).
#   NATS_SERVER_BIN_RETRY_PAUSE  seconds before the one retry of a failed
#                             fetch (default 20).
#   CRANE                     the crane binary (default crane).
#
# Prints the binary's path on stdout; everything else goes to stderr.
set -euo pipefail

REPO_ROOT="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
PIN_FILE="k8s-operator/internal/controller/platformagent_a2a_manifests.go"
PIN_CONST="defaultA2ANATSImage"
INVENTORY="images.json"
HOP_OVERRIDE="A2A_NATS_HOP_IMAGES"
# Where the -alpine images keep the server (the scratch images use /nats-server;
# the pin and every hop are -alpine, for the shell the bus's init step needs).
BIN_PATH="usr/local/bin/nats-server"
DIGEST_RE='^sha256:[0-9a-f]{64}$'
CRANE="${CRANE:-crane}"

die() {
	echo "nats-server-bin: $*" >&2
	exit 1
}

# pin_ref prints defaultA2ANATSImage's value from the operator source.
pin_ref() {
	local ref
	ref="$(sed -nE "s/^[[:space:]]*${PIN_CONST}[[:space:]]*=[[:space:]]*\"([^\"]+)\".*/\1/p" "$REPO_ROOT/$PIN_FILE")"
	[[ -n "$ref" ]] || die "no ${PIN_CONST} in ${PIN_FILE}"
	printf '%s\n' "$ref"
}

# normalize prints a reference with its registry spelled out: a bare Docker
# Hub name (nats, library/nats) becomes docker.io/library/nats.
normalize() {
	local ref="$1" name="${1%%@*}" first
	first="${name%%/*}"
	if [[ "$name" != */* ]]; then
		ref="docker.io/library/$ref"
	elif [[ "$first" != *.* && "$first" != *:* && "$first" != localhost ]]; then
		ref="docker.io/$ref"
	fi
	printf '%s\n' "$ref"
}

# through_registry rewrites a docker.io reference to read through $1.
through_registry() {
	local ref="$1" registry="$2"
	if [[ -n "$registry" && "$ref" == docker.io/* ]]; then
		ref="$registry/${ref#docker.io/}"
	fi
	printf '%s\n' "$ref"
}

# repo_of prints a reference's repository: no tag, no digest.
repo_of() {
	local name="${1%%@*}" last
	last="${name##*/}"
	if [[ "$last" == *:* ]]; then
		name="${name%:*}"
	fi
	printf '%s\n' "$name"
}

host_platform() {
	[[ "$(uname -s)" == Linux ]] || die "the nats-server binary is a Linux one; run this on Linux (or set NATS_SERVER_BIN_PLATFORM to fetch one for another host)"
	case "$(uname -m)" in
	x86_64 | amd64) echo linux/amd64 ;;
	aarch64 | arm64) echo linux/arm64 ;;
	*) die "no nats-server platform for $(uname -m); set NATS_SERVER_BIN_PLATFORM" ;;
	esac
}

# fetch runs crane once more after a pause if the first try fails: the mirror
# has a per-minute quota (#3825), as docker-build.yml's retry notes.
fetch() {
	local out="$1"
	shift
	if "$CRANE" "$@" >"$out" 2>"$out.err"; then
		return 0
	fi
	echo "nats-server-bin: crane $* failed, retrying in 20s: $(tail -c 300 "$out.err")" >&2
	sleep "${NATS_SERVER_BIN_RETRY_PAUSE:-20}"
	"$CRANE" "$@" >"$out" 2>"$out.err" || die "crane $* failed: $(tail -c 300 "$out.err")"
}

# verified fails unless file $1's sha256 is digest $2.
verified() {
	local got
	got="sha256:$(sha256sum "$1" | cut -d' ' -f1)"
	[[ "$got" == "$2" ]] || die "$3 has digest $got, want $2"
}

# version_of prints the leading semver of a reference's tag.
version_of() {
	local name="${1%%@*}" tag version
	tag="${name##*:}"
	[[ "$tag" != "$name" && "$tag" != */* ]] || die "$1 has no tag to read a version from"
	version="$(grep -oE '^[0-9]+\.[0-9]+\.[0-9]+' <<<"$tag" || true)"
	[[ -n "$version" ]] || die "$1's tag $tag does not start with a version"
	printf '%s\n' "$version"
}

matrix() {
	local refs=() labels=() ref pin
	pin="$(pin_ref)"
	refs+=("$pin")
	labels+=(pin)
	while IFS= read -r ref; do
		# A hop at the pin's digest is the same binary as the pin's row; the
		# walk ignores a hop equal to the pin, and so does the matrix.
		[[ "${ref##*@}" == "${pin##*@}" ]] && continue
		refs+=("$ref")
		labels+=("hop $(version_of "$ref")")
	done < <(jq -r --arg hop "$HOP_OVERRIDE" '.images[] | select(.override == $hop) | "\(.repository):\(.tag)"' "$REPO_ROOT/$INVENTORY")
	local i out="[]" digest version
	for i in "${!refs[@]}"; do
		ref="${refs[$i]}"
		digest="${ref##*@}"
		[[ "$ref" == *@* && "$digest" =~ $DIGEST_RE ]] || die "$ref is not pinned by a sha256 digest"
		# Assigned on its own line: a failing substitution inside another
		# command's arguments would not stop the script.
		version="$(version_of "$ref")"
		out="$(jq -c --arg label "${labels[$i]}" --arg ref "$ref" --arg digest "$digest" --arg version "$version" \
			'. + [{label: $label, ref: $ref, digest: $digest, version: $version}]' <<<"$out")"
	done
	printf '%s\n' "$out"
}

main() {
	if [[ "${1:-}" == --matrix ]]; then
		[[ $# -eq 1 ]] || die "usage: $0 --matrix"
		matrix
		return 0
	fi
	[[ $# -le 1 ]] || die "usage: $0 [<image>@sha256:<digest>]"
	local ref="${1:-}"
	[[ -n "$ref" ]] || ref="$(pin_ref)"
	local digest="${ref##*@}"
	[[ "$ref" == *@* && "$digest" =~ $DIGEST_RE ]] || die "$ref is not pinned by a sha256 digest"

	local platform="${NATS_SERVER_BIN_PLATFORM:-$(host_platform)}"
	local cache="${NATS_SERVER_BIN_CACHE:-${XDG_CACHE_HOME:-$HOME/.cache}/kube-agents/nats-server}"
	local dir="$cache/${digest#sha256:}/${platform//\//-}"
	# A cached binary is used only if it still hashes to what was written.
	if [[ -x "$dir/nats-server" && -f "$dir/ok" ]]; then
		if [[ "$(sha256sum "$dir/nats-server" | cut -d' ' -f1)" == "$(cat "$dir/ok")" ]]; then
			printf '%s\n' "$dir/nats-server"
			return 0
		fi
		echo "nats-server-bin: the cached binary in $dir changed; fetching it again" >&2
		rm -f "$dir/ok"
	fi

	local repo
	repo="$(repo_of "$(through_registry "$(normalize "$ref")" "${NATS_SERVER_BIN_REGISTRY:-}")")"
	WORK="$(mktemp -d "${TMPDIR:-/tmp}/nats-server-bin.XXXXXX")"
	trap 'rm -rf "$WORK"' EXIT
	local work="$WORK"

	fetch "$work/top" manifest "$repo@$digest"
	verified "$work/top" "$digest" "$repo@$digest"
	local manifest_digest="$digest"
	# An index (or Docker manifest list) by its media type, or by its
	# manifests list when the optional mediaType is absent.
	local kind
	kind="$(jq -r 'if (.manifests | type) == "array" then "index" else (.mediaType // "") end' "$work/top")"
	case "$kind" in
	index | application/vnd.oci.image.index.v1+json | application/vnd.docker.distribution.manifest.list.v2+json)
		local os="${platform%%/*}" arch="${platform#*/}"
		manifest_digest="$(jq -r --arg os "$os" --arg arch "$arch" \
			'[.manifests[] | select(.platform.os == $os and .platform.architecture == $arch)] | first | .digest // empty' "$work/top")"
		[[ "$manifest_digest" =~ $DIGEST_RE ]] || die "$repo@$digest lists no $platform image"
		fetch "$work/manifest" manifest "$repo@$manifest_digest"
		verified "$work/manifest" "$manifest_digest" "the $platform manifest"
		;;
	*)
		cp "$work/top" "$work/manifest"
		;;
	esac

	# The last layer that names the binary decides: a later one that deletes
	# it (a whiteout) means the image has no binary there.
	local layers=() layer
	mapfile -t layers < <(jq -r '.layers[].digest' "$work/manifest")
	[[ ${#layers[@]} -gt 0 ]] || die "the $platform manifest lists no layers"
	local i found=""
	for ((i = ${#layers[@]} - 1; i >= 0; i--)); do
		layer="${layers[$i]}"
		[[ "$layer" =~ $DIGEST_RE ]] || die "layer digest $layer is not sha256"
		fetch "$work/layer" blob "$repo@$layer"
		verified "$work/layer" "$layer" "layer $layer"
		local listing
		listing="$(tar -tzf "$work/layer")" || die "layer $layer is not a gzipped tar"
		local member
		member="$(grep -m1 -xE "(\./)?${BIN_PATH}" <<<"$listing" || true)"
		if [[ -n "$member" ]]; then
			# A regular file only: a link would point outside the layer.
			[[ "$(tar -tvzf "$work/layer" "$member" | cut -c1)" == - ]] || die "/$BIN_PATH in layer $layer is not a regular file"
			mkdir -p "$work/x"
			tar -xzf "$work/layer" -C "$work/x" "$member"
			found="$work/x/$BIN_PATH"
			break
		fi
		# A layer without the binary that whites it out, opaquely whites out
		# its directory or any parent (the root included), or whites out a
		# parent directory hides what earlier layers carry. Checked after the
		# member: an opaque whiteout beside the recreated binary in the same
		# layer is legal, and that layer's copy is the one to take.
		if grep -qxE "(\./)?((usr/local/bin/|usr/local/|usr/)?\.wh\.\.wh\.\.opq|usr/local/bin/\.wh\.nats-server|usr/local/\.wh\.bin|usr/\.wh\.local|\.wh\.usr)" <<<"$listing"; then
			die "layer $layer deletes /$BIN_PATH"
		fi
	done
	[[ -n "$found" && -f "$found" ]] || die "no layer of $repo@$digest ($platform) carries /$BIN_PATH"

	mkdir -p "$dir"
	install -m 0755 "$found" "$dir/nats-server.tmp"
	mv -f "$dir/nats-server.tmp" "$dir/nats-server"
	sha256sum "$dir/nats-server" | cut -d' ' -f1 >"$dir/ok"
	printf '%s\n' "$dir/nats-server"
}

main "$@"
