#!/usr/bin/env bash
# Verifies that images.json — the inventory `make mirror-images` copies from —
# still describes the images an install actually pulls. Two ways it can be
# wrong, and both have happened:
#
#   1. A pin drifts. The chart sat on LiteLLM v1.92.0 for a release while the
#      kustomize base it claimed to mirror was on v1.95.0. A mirror populated
#      from the inventory then lacks the tag the install asks for.
#   2. A new image appears with no inventory entry. Nothing copies it, and the
#      air-gapped install fails at pull time on a registry nobody approved.
#
# And one that has not happened yet: the Go builder pin matches the inventory
# but no longer satisfies k8s-operator/go.mod, so the image build fails, or a
# base without GOTOOLCHAIN=local builds with a toolchain nobody pinned.
#
# Run via `make images-check`; CI runs it in validate.yml.
set -euo pipefail
cd "$(dirname "$0")/.."

INVENTORY=images.json
readonly GO_MOD=k8s-operator/go.mod
readonly GOLANG_IMAGE_ARG=GOLANG_IMAGE
readonly GOTOOLCHAIN_PIN='ENV GOTOOLCHAIN=local'
# Where the agent plugins live; every <plugin>/Dockerfile under it must go
# through check_literal_from, which check_plugin_dockerfiles_are_fenced enforces.
readonly PLUGIN_DIR=agentplugins
# The one RUN a plugin or persona Dockerfile holds, between its FROM and its
# COPY (check_literal_from compares the line to this, byte for byte). The base
# is pinned by digest, so without it the image keeps the packages of the day
# that base was built until the pin moves; with it a build takes what Debian
# has published since. Each command fails the build on its own status:
# Error-Mode=any because a plain `apt-get update` exits 0 when it could not
# fetch an index, and the image would ship as pinned with no error; the hold
# list and the simulation are captured before they are tested, because `sh -c`
# has no pipefail and a pipeline would report grep's status in place of apt's.
# `upgrade` installs no new package and so leaves out an update that needs
# one: the two tests after it fail the build, saying why, if a package is on
# hold or was kept back.
# shellcheck disable=SC2016 # the text of a Dockerfile line, not expanded here
readonly DEBIAN_UPGRADE_RUN='RUN apt-get update -o APT::Update::Error-Mode=any && apt-get upgrade -y --no-install-recommends && held="$(apt-mark showhold)" && if [ -n "${held}" ]; then echo "held packages block the upgrade: ${held}" >&2; exit 1; fi && simulated="$(apt-get -s dist-upgrade)" && if printf "%s\n" "${simulated}" | grep "^Inst" >&2; then echo "the upgrade kept a package back" >&2; exit 1; fi && rm -rf /var/lib/apt/lists/*'
# The Dockerfile a failure points to for the upgrade line, when the one it
# read is the FROM and the COPY alone.
readonly UPGRADE_RUN_EXAMPLE=a2a/Dockerfile.persona-cluster
MIRROR=registry.example.invalid/mirror

# The Terraform variable that picks the cert-manager chart version the
# full-install composition installs, and the two files that set it (check 6).
readonly CERT_MANAGER_VARIABLE=cert_manager_version
readonly CERT_MANAGER_VARIABLES_TF=terraform/examples/full-install/variables.tf
readonly CERT_MANAGER_TFVARS_EXAMPLE=terraform/examples/full-install/terraform.tfvars.example
# The inventory names every cert-manager image with this prefix.
readonly CERT_MANAGER_NAME_PREFIX=cert-manager-

# The origins whose entries must pin a tag and a digest together (check 0b),
# separated by spaces, and the form of that pin: a tag, then the sha256 digest
# of the manifest the tag named when the pin was written. A tag alone is
# whatever the registry serves under it on the day of the pull: an upstream
# that rebuilds a tag in place, or one that loses control of it, changes what
# an install runs with no change in this repository. A build-time entry is a
# base or a builder of the images this repository builds, so its tag alone
# changes what a release ships in the same way. A digest also holds an entry
# to the packages of the day it was read: the weekly pin report
# (scripts/image_pin_report.py) marks a pin whose tag has another digest now,
# and the refresh moves it (docs/pull-request-workflow.md, "Refresh cadence").
# Such a build-time pin is due at once; a third-party one when it is older
# than the cadence.
readonly DIGEST_PINNED_ORIGINS="third-party build-time"
readonly DIGEST_PIN_RE='^[^@:]+@sha256:[0-9a-f]{64}$'
# What the jq program of check 0b prints for a field the entry does not have,
# an empty name included: `read` folds two tabs in a row into one and drops a
# leading one, so an empty field would shift the fields after it.
readonly NO_FIELD=-

# githubMinter.org and githubMinter.repo are required when the minter is
# enabled. Nothing the render produces depends on their values.
readonly MINTER_ORG=ci-org
readonly MINTER_REPO=ci-repo

# Which render a check-3 failure came from. Each is the subject of the
# sentence the failure opens with, because "the chart renders X" is not
# actionable once more than one configuration renders; check_toggle extends
# them with the toggle's name.
readonly LABEL_DEFAULT="a default install"
readonly LABEL_MIRRORED="a mirrored install"
# The render a `helm upgrade --reuse-values` from a release before a2aBus
# produces: that release's values, with no a2aBus key, against this chart.
# operator-deployment.yaml then renders the bus's four from the pins
# kube-agents.a2aBusImageDefaults holds, a second copy of a2aBus.images that
# check 3d holds to the inventory.
readonly LABEL_REUSED="an install upgraded with --reuse-values from before a2aBus"
readonly LABEL_REUSED_MIRRORED="a mirrored install upgraded with --reuse-values from before a2aBus"
readonly REUSED_VALUES=(--set a2aBus=null)
# What makes a render the mirrored one: both registries at MIRROR, the flags
# every mirrored render below passes.
readonly MIRRORED_VALUES=(--set "global.imageRegistry=$MIRROR,global.thirdPartyImageRegistry=$MIRROR")

# The env vars whose values are image references, matched on the variable's
# name. Matching on the shape of the value instead — a quoted string with a
# slash and a colon in it — cannot tell an image from any other reference-like
# value: githubMinter's ISSUER_ALLOWLIST is two https:// URLs joined by a comma
# and matches that shape exactly, so it was reported as an image rendered
# outside the mirror (#1139). The chart emits the names in
# CHART_IMAGE_ENV_NAMES, every one of which the pattern below catches.
readonly IMAGE_ENV_NAME_RE='^[[:space:]]*-[[:space:]]+name:[[:space:]]*[A-Z0-9_]*_IMAGE[[:space:]]*$'
readonly VALUE_FIELD_RE='^[[:space:]]*value:[[:space:]]*'
# The four of those names that are the A2A bus's, which check 3d reads out of
# the reused-values render: the rest of that render is the default render's,
# which checks 3a-3c already hold.
# The NATS hop images (check 3e): one env var of comma-separated version=image
# pairs, which IMAGE_ENV_NAME_RE's *_IMAGE does not match.
readonly HOP_OVERRIDE=A2A_NATS_HOP_IMAGES
readonly HOP_ENV_NAME_RE='^[[:space:]]*-[[:space:]]+name:[[:space:]]*A2A_NATS_HOP_IMAGES[[:space:]]*$'
readonly BUS_IMAGE_ENV_NAME_RE='^[[:space:]]*-[[:space:]]+name:[[:space:]]*A2A_[A-Z0-9_]*_IMAGE[[:space:]]*$'

# The *_IMAGE env vars the chart's default render must carry on the operator,
# one per image the operator renders at reconcile time that appears in no
# chart template. Check 3 reads whatever the render emits, so an env var the
# chart stopped emitting -- a values key renamed, a `with` guard around it that
# no longer matches -- would drop out of checks 3a-3c with everything green
# and the operator back on its compiled default, which on a mirrored install
# is a public registry; check_chart_image_env_rendered holds the list to the
# render. The four A2A_NATS_* names are the bus's third-party images, which the
# chart sets from a2aBus.images (#1557 found them unmirrored).
readonly CHART_IMAGE_ENV_NAMES=(
  OPERATOR_IMAGE
  PLATFORM_AGENT_IMAGE
  AGENT_SANDBOX_IMAGE
  FLUENT_BIT_IMAGE
  A2A_NATS_IMAGE
  A2A_PROVISION_IMAGE
  A2A_NATS_RELOADER_IMAGE
  A2A_NATS_EXPORTER_IMAGE
)

# The `image:` field of a rendered manifest, quoted or bare, reference in group
# 1; a reference has no whitespace, so the class stops there and trailing
# blanks stay out of it. Extended syntax like the two awk patterns above,
# applied with `sed -E`: the basic-syntax spelling of an optional quote is
# `"\?`, a GNU extension that BSD sed reads as a pattern matching nothing, so
# on macOS every `image:` field dropped out of image_refs and nothing reported
# it (#1449). POSIX basic syntax has `"\{0,1\}`, which works everywhere and
# reads as a repetition count rather than an optional quote; `-E` is what the
# sed programs in checks 4 and 5 use.
readonly IMAGE_FIELD_RE='^[[:space:]]*image:[[:space:]]*"?([^"[:space:]]*)"?[[:space:]]*$'

status=0

fail() {
  echo "ERROR: $1" >&2
  status=1
}

for tool in jq helm; do
  command -v "$tool" >/dev/null 2>&1 || {
    echo "ERROR: $tool is required to check the image inventory." >&2
    exit 1
  }
done

# Docker Hub official images are pullable by bare name; the inventory spells
# out the registry so mirroring has an unambiguous source. Compare on the
# normalised form so both spellings agree.
normalise() {
  local ref=$1
  ref=${ref#docker.io/library/}
  ref=${ref#docker.io/}
  echo "$ref"
}

pin_of() {
  jq -r --arg n "$1" '.images[] | select(.name == $n) | .tag' "$INVENTORY"
}

# The pin for a repository, or empty when the inventory carries no fixed tag
# for it — first-party images are tagPolicy "release" and take the tag of
# whatever release is being installed, so there is nothing to compare against.
# The NATS hop images share the bus image's repository at other tags; they are
# held by check 3e, not here, so the bus image keeps its one pin.
pin_of_repo() {
  jq -r --arg r "$1" --arg hop "$HOP_OVERRIDE" '.images[] | select(.repository == $r and .override != $hop) | .tag // empty' "$INVENTORY"
}

repo_of() {
  jq -r --arg n "$1" '.images[] | select(.name == $n) | .repository' "$INVENTORY"
}

# Every inventory name carried by a repository. Plural because nothing stops
# two entries sharing a repository, and a mirror populated from the inventory
# would then hold the image under both names.
names_of_repo() {
  jq -r --arg r "$1" '.images[] | select(.repository == $r) | .name' "$INVENTORY"
}

# A Dockerfile's `ARG FOO=bar` default, or empty if the arg has no default.
arg_default() {
  sed -n "s/^ARG $2=\(.*\)$/\1/p" "$1" | head -n1
}

# ---------------------------------------------------------------------------
# 0. Origins. Both consumers filter on this field and neither complains about a
#    value it does not recognise: mirror_images.sh folds an unknown origin into
#    its "skipped" line, and generate_docs.py's section loop drops it. A typo
#    like "third_party" therefore removes an image from the mirror AND from the
#    docs while everything still reports success — failure mode #2 above,
#    arriving quietly.
# ---------------------------------------------------------------------------
unknown_origins="$(jq -r '.images[].origin | select(. != "first-party" and . != "third-party" and . != "build-time")' "$INVENTORY" | sort -u)"
[ -z "$unknown_origins" ] ||
  fail "$INVENTORY has unrecognised origin(s): $(tr '\n' ' ' <<<"$unknown_origins")— must be first-party, third-party, or build-time, or the entry is silently neither mirrored nor documented."

# ---------------------------------------------------------------------------
# 0b. Digests. Every entry of an origin in DIGEST_PINNED_ORIGINS pins
#     `tag@sha256:<digest>`: its own `tag`, or the value its `tagFrom` points
#     at. The checks below hold each copy to the inventory byte for byte, so a
#     digest that is in the inventory is in the chart value, the compiled
#     constant, the example manifest and the Dockerfile ARG default too.
#     First-party images are not here: the release sets their tag.
# ---------------------------------------------------------------------------
check_digest_pins() {
  local name origin pin file key
  while IFS=$'\t' read -r name origin pin file key; do
    [ "$name" != "$NO_FIELD" ] || {
      fail "$INVENTORY: an entry of origin '$origin' has no name (its pin is '$pin'), so no check can name it and 'make mirror-images' has no destination for it."
      continue
    }
    case " $DIGEST_PINNED_ORIGINS " in
    *" $origin "*) ;;
    *) continue ;;
    esac
    if [ "$pin" = "$NO_FIELD" ] && [ "$file" != "$NO_FIELD" ] && [ -f "$file" ]; then
      pin="$(sed -n "s/^${key}=//p" "$file" | tail -n1)"
    fi
    [[ "$pin" =~ $DIGEST_PIN_RE ]] ||
      fail "$INVENTORY: '$name' ($origin) is pinned at '$pin', which is not tag@sha256:<digest>. Read the digest of the tag (crane digest <repository>:<tag>; for a multi-platform image that is the digest of the index) and pin both, so the tag cannot move under the install."
  done < <(jq -r --arg none "$NO_FIELD" '.images[] | [((.name // "") | if . == "" then $none else . end), .origin, (.tag // $none), (.tagFrom.file // $none), (.tagFrom.key // $none)] | @tsv' "$INVENTORY")
}
check_digest_pins

# ---------------------------------------------------------------------------
# 1. Build-time base images: the ARG defaults are what a plain `docker build`
#    pulls, so they are the pins the inventory must mirror.
# ---------------------------------------------------------------------------
check_base_image() {
  local name=$1 dockerfile=$2 image_arg=$3 version_arg=$4
  local want_repo want_tag got_repo got_tag
  want_repo="$(normalise "$(repo_of "$name")")"
  want_tag="$(pin_of "$name")"
  got_repo="$(normalise "$(arg_default "$dockerfile" "$image_arg")")"
  got_tag="$(arg_default "$dockerfile" "$version_arg")"

  [ "$got_repo" = "$want_repo" ] ||
    fail "$dockerfile: ARG $image_arg defaults to '${got_repo:-<unset>}', but $INVENTORY has '$want_repo' for '$name'."
  [ "$got_tag" = "$want_tag" ] ||
    fail "$dockerfile: ARG $version_arg defaults to '${got_tag:-<unset>}', but $INVENTORY pins '$name' at '$want_tag'."
}

check_base_image envoy deploy/docker/Dockerfile ENVOY_IMAGE ENVOY_VERSION
check_base_image golang deploy/docker/Dockerfile GOLANG_IMAGE GOLANG_VERSION
check_base_image golang deploy/kube-proxy/Dockerfile GOLANG_IMAGE GOLANG_VERSION
check_base_image distroless-static deploy/kube-proxy/Dockerfile DISTROLESS_IMAGE DISTROLESS_VERSION
# The stock proxy image is built and published but no install pulls it, so it has
# no first-party inventory entry (nothing should mirror it); its bases are held here.
check_base_image golang deploy/k8s-api-proxy/Dockerfile GOLANG_IMAGE GOLANG_VERSION
check_base_image distroless-static deploy/k8s-api-proxy/Dockerfile DISTROLESS_IMAGE DISTROLESS_VERSION
# The GitHub token minter: upstream's source, compiled with the modules of the
# go.mod beside its Dockerfile.
check_base_image golang deploy/github-token-minter/Dockerfile GOLANG_IMAGE GOLANG_VERSION
check_base_image distroless-static deploy/github-token-minter/Dockerfile DISTROLESS_IMAGE DISTROLESS_VERSION
check_base_image golang k8s-operator/Dockerfile GOLANG_IMAGE GOLANG_VERSION
check_base_image distroless-static k8s-operator/Dockerfile DISTROLESS_IMAGE DISTROLESS_VERSION
check_base_image ubuntu examples/inference-replay/replay-proxy/Dockerfile UBUNTU_IMAGE UBUNTU_VERSION
check_base_image ubuntu deploy/sandbox/Dockerfile UBUNTU_IMAGE UBUNTU_VERSION
# The sandbox's yq-builder, helm-builder, leeway-builder, and tofu-builder stages
# compile those CLIs from their upstream Go modules with the same builder. No
# check_go_directive call follows for them: the modules are not of this
# repository, and tests/test_sandbox_yq_from_source.py holds yq-builder's
# GOTOOLCHAIN line and its Go floor.
check_base_image golang deploy/sandbox/Dockerfile GOLANG_IMAGE GOLANG_VERSION
check_base_image ubuntu deploy/docker/Dockerfile UBUNTU_IMAGE UBUNTU_VERSION
# The a2a images. All parameterize their builder bases: the auth callout and
# the gateway already did, the worker arrived with #1334, and the capability
# verifier is added here, and the AgentProfile dispatcher and the tools image
# beside them.
check_base_image golang a2a/Dockerfile.authcallout GOLANG_IMAGE GOLANG_VERSION
check_base_image distroless-static a2a/Dockerfile.authcallout DISTROLESS_IMAGE DISTROLESS_VERSION
check_base_image golang a2a/Dockerfile.gateway GOLANG_IMAGE GOLANG_VERSION
check_base_image distroless-static a2a/Dockerfile.gateway DISTROLESS_IMAGE DISTROLESS_VERSION
check_base_image golang a2a/Dockerfile.verifier GOLANG_IMAGE GOLANG_VERSION
check_base_image distroless-static a2a/Dockerfile.verifier DISTROLESS_IMAGE DISTROLESS_VERSION
check_base_image golang a2a/Dockerfile.dispatcher GOLANG_IMAGE GOLANG_VERSION
check_base_image distroless-static a2a/Dockerfile.dispatcher DISTROLESS_IMAGE DISTROLESS_VERSION
check_base_image golang a2a/Dockerfile.web-console GOLANG_IMAGE GOLANG_VERSION
check_base_image distroless-static a2a/Dockerfile.web-console DISTROLESS_IMAGE DISTROLESS_VERSION
check_base_image golang a2a/Dockerfile.worker GOLANG_IMAGE GOLANG_VERSION
check_base_image ubuntu a2a/Dockerfile.worker UBUNTU_IMAGE UBUNTU_VERSION
check_base_image golang a2a/Dockerfile.tools GOLANG_IMAGE GOLANG_VERSION
check_base_image distroless-static a2a/Dockerfile.tools DISTROLESS_IMAGE DISTROLESS_VERSION
check_base_image golang a2a/Dockerfile.teams-inbound GOLANG_IMAGE GOLANG_VERSION
check_base_image distroless-static a2a/Dockerfile.teams-inbound DISTROLESS_IMAGE DISTROLESS_VERSION
# The Hermes bridge sidecar (a2a/Dockerfile.hermes-bridge): the bridge binary
# on the distroless base, like the a2a images above. The image itself is a
# first-party inventory entry (hermes-bridge), published by the release
# workflow beside the A2A images, and the operator renders it under next
# (check 2 holds its compiled name).
check_base_image golang a2a/Dockerfile.hermes-bridge GOLANG_IMAGE GOLANG_VERSION
check_base_image distroless-static a2a/Dockerfile.hermes-bridge DISTROLESS_IMAGE DISTROLESS_VERSION
# The GHES proxy, an eval fixture (hack/ghes-proxy/README.md): built and
# deployed by hand or by an eval lane, never by an install.
check_base_image golang hack/ghes-proxy/Dockerfile GOLANG_IMAGE GOLANG_VERSION
check_base_image distroless-static hack/ghes-proxy/Dockerfile DISTROLESS_IMAGE DISTROLESS_VERSION
# The mock fleet, a scale-test fixture (mocks/fleet/README.md): built and
# deployed by hand, never by an install.
check_base_image golang mocks/fleet/Dockerfile GOLANG_IMAGE GOLANG_VERSION
check_base_image distroless-static mocks/fleet/Dockerfile DISTROLESS_IMAGE DISTROLESS_VERSION
# The shadow-mode replay proxy, an eval fixture (hack/replay-proxy/README.md):
# built by hand or by an eval lane, never by an install.
check_base_image python hack/replay-proxy/Dockerfile PYTHON_IMAGE PYTHON_VERSION
# The scripted mock LLM, a scale-test fixture (mocks/llm/README.md): built and
# loaded by hand for a scale run, never by an install.
check_base_image python mocks/llm/Dockerfile PYTHON_IMAGE PYTHON_VERSION

# The agent plugin images pin their base with a literal `FROM repo:tag@digest`
# rather than an ARG pair, so the ARG check above never reaches them. This
# fence does not parse Dockerfiles and carries no grammar of its own: a plugin
# Dockerfile is exactly `FROM <ref>`, the upgrade line DEBIAN_UPGRADE_RUN and
# `COPY <src> /`, so once comment and blank lines are dropped the remainder
# must be exactly those three lines, byte for byte, with the FROM reference
# normalised and compared to the inventory.
#
# Two builders read the file, and they do not build the same image.
# `docker build` runs all three lines. The crane reader in
# agentplugins/lib/plugin_image.sh, which a plugin installer falls back to
# where no Docker daemon answers, cannot run a command: it takes the first
# word after `FROM` as the base, stages the tree at `/`, and skips the RUN, so
# its image has the payload of a docker build on the Debian packages of the
# pinned base, not upgraded (it says so when it builds). The FROM and the COPY
# are still the lines both read alike, which is why their shape is fixed. The
# RUN is fixed so that a line which does anything else to the image (removes a
# file, adds one, fetches something) cannot pass as the upgrade, and so that
# every image here has the same one: the layer it makes is then one layer,
# shared by all of them in a build that runs them together.
#
# Anything else
# -- an indented or lowercase keyword, an empty reference, a flag, a tab, a
# CR, a stage name, a continuation, a second stage, a missing, altered, moved
# or second RUN, a heredoc, another
# COPY destination than the call names (the fourth argument, `/` by default;
# a persona image's is `/files/`) --
# fails closed with the expected lines and the lines found, printed through
# `cat -vet` so an invisible byte shows. One rule runs before the strip: a
# comment line holding `=` anywhere in the leading run of comments is refused
# by name, because `# syntax=<image>` there is a parser directive naming a
# frontend image BuildKit pulls and runs that nothing pins or mirrors, and
# BuildKit's own notion of the blanks around the key is wider than any class
# worth transcribing here. That run is wider than Docker's directive window
# (which closes at the first non-directive line) on purpose: a shebang first
# line is discarded by BuildKit, so a directive behind one is live, and a
# comment with `=` in it belongs below the first instruction, where it is a
# comment to Docker and to this fence alike.
check_literal_from() {
  local name=$1 dockerfile=$2 src=$3 dest=${4:-/}
  local want body other first second third ref got hint=""
  fenced_plugin_dockerfiles="${fenced_plugin_dockerfiles:-}$dockerfile"$'\n'
  want="$(normalise "$(repo_of "$name")"):$(pin_of "$name")"
  other="$(sed -n -e '/^[[:blank:]]*#/!q' -e '/^[[:blank:]]*#.*=/p' "$dockerfile" | head -n1)"
  if [ -n "$other" ]; then
    fail "$dockerfile: line '$(printf '%s' "$other" | LC_ALL=C cat -vt)' holds '=' in the leading run of comments, where a parser directive such as syntax= names a second image that nothing pins or mirrors; the plugin pin fence refuses any '=' there. Put a comment like it below the FROM line (agentplugins/lib/plugin_image.sh)."
    return
  fi
  body="$(sed -e '/^[[:blank:]]*#/d' -e '/^[[:blank:]]*$/d' "$dockerfile")"
  first="$(printf '%s\n' "$body" | sed -n '1p')"
  second="$(printf '%s\n' "$body" | sed -n '2p')"
  third="$(printf '%s\n' "$body" | sed -n '3p')"
  ref="${first#FROM }"
  got="$(normalise "$ref")"
  if [ "$(printf '%s\n' "$body" | wc -l | tr -d ' ')" != 3 ] || [ "$ref" = "$first" ] || [ -z "$got" ] ||
    [ "$ref" != "${ref%% *}" ] || [ "$second" != "$DEBIAN_UPGRADE_RUN" ] || [ "$third" != "COPY $src $dest" ] ||
    LC_ALL=C grep -q '[^[:print:]]' <<<"$body"; then
    [ "$body" != "$first"$'\n'"COPY $src $dest" ] ||
      hint="(the upgrade RUN is missing: copy the RUN line from $UPGRADE_RUN_EXAMPLE to between the FROM and the COPY)"
    fail "$dockerfile: after comment and blank lines, a plugin or persona Dockerfile must be exactly three lines: 'FROM <ref>' (one space, nothing after the reference), the upgrade line '$DEBIAN_UPGRADE_RUN' (DEBIAN_UPGRADE_RUN in hack/check-image-inventory.sh, byte for byte) and 'COPY $src $dest'. docker build runs all three; the crane reader in agentplugins/lib/plugin_image.sh reads the FROM and the COPY and cannot run the upgrade; found: $(printf '%s\n' "$body" | LC_ALL=C cat -vet | tr '\n' ' ')$hint"
    return
  fi
  [ "$got" = "$want" ] ||
    fail "$dockerfile: FROM pins '$got', but $INVENTORY has '$want' for '$name'."
}

check_literal_from debian agentplugins/pubsub-platform/Dockerfile files/platforms/pubsub/
check_literal_from debian agentplugins/gke-stockout-investigator/Dockerfile files/
# A persona image has the same three-line shape, with the persona directory as
# its build context and the payload under /files, where profilepod mounts it.
check_literal_from debian a2a/Dockerfile.persona-cluster . /files/
check_literal_from debian a2a/Dockerfile.persona-tse . /files/
check_literal_from debian a2a/Dockerfile.persona-fleet-audit . /files/
check_literal_from debian a2a/Dockerfile.persona-fleet-audit-project . /files/
check_literal_from debian a2a/Dockerfile.persona-helpers . /files/
check_literal_from debian a2a/Dockerfile.persona-helpers-cluster . /files/
check_literal_from debian a2a/Dockerfile.persona-project-planner . /files/

# The calls above name their files, so a third plugin copied from the pair
# (agentplugins/README.md, "Adding a plugin"), or a second persona image copied
# from a2a/Dockerfile.persona-cluster, would carry a pin nothing compares to
# the inventory while this check stayed green. Every Dockerfile under
# PLUGIN_DIR, and every a2a/Dockerfile.persona-*, must have been through
# check_literal_from, which records
# each file it is given before judging it, so a file that failed the fence is
# reported once, as drift or shape, not again here.
check_plugin_dockerfiles_are_fenced() {
  local dockerfile
  for dockerfile in "$PLUGIN_DIR"/*/Dockerfile a2a/Dockerfile.persona-*; do
    [ -e "$dockerfile" ] || continue
    case $dockerfile in *.dockerignore) continue ;; esac
    grep -qxF "$dockerfile" <<<"${fenced_plugin_dockerfiles:-}" ||
      fail "$dockerfile has no check_literal_from call in hack/check-image-inventory.sh, so its FROM pin is not held in step with $INVENTORY. Add one beside the existing calls, naming the inventory entry and the COPY source (agentplugins/README.md, \"Adding a plugin\"), and for a persona image the COPY destination too."
  done
}
check_plugin_dockerfiles_are_fenced

# The Go builder and k8s-operator/go.mod's `go` directive must name the same
# major.minor: a builder behind the directive fails the image build (the
# official golang image sets GOTOOLCHAIN=local, and the Dockerfiles repeat it so
# a substituted base cannot quietly download a newer toolchain instead, #1138),
# and a builder ahead of it ships a compiler the directive does not name. A tag
# that names only a major.minor (`1.27-alpine`) pulls the newest patch from
# Docker Hub, so equality is the whole check; a mirror populated by
# `make mirror-images` freezes whichever patch it copied, and a patch-pinned tag
# (`1.27.3-alpine`) is the answer when the directive outruns that copy. A tag
# that names a patch or pre-release must also sit at or above the directive.
# The ENV line is checked too, between the FROM that opens the Go stage and its
# first RUN: it is the only guard left once a mirror has frozen the patch, and
# nothing else would notice a reshuffle moving it out of that stage or below the
# `go build` it has to precede.
# The third argument is the module whose `go` directive the builder is tied to.
# It defaults to the operator's because that was the only Go image here for a
# long time; a2a/ is a second module with its own go.mod, and pinning its
# builder against the operator's directive would pass while the two drift.
check_go_directive() {
  local dockerfile=$1 version_arg=$2 go_mod=${3:-$GO_MOD}
  local builder_tag directive builder_ver builder_mm directive_mm
  grep -qx "$GOTOOLCHAIN_PIN" <<<"$(awk -v img="\${$GOLANG_IMAGE_ARG}" '/^FROM / { in_stage = index($0, img) > 0; next } /^RUN / { in_stage = 0 } in_stage' "$dockerfile")" ||
    fail "$dockerfile: no line exactly '$GOTOOLCHAIN_PIN' between the FROM \${$GOLANG_IMAGE_ARG} line and that stage's first RUN, so a substituted $GOLANG_IMAGE_ARG without that default downloads a toolchain the pin does not name instead of failing."
  builder_tag="$(arg_default "$dockerfile" "$version_arg")"
  directive="$(sed -n 's/^go[[:space:]][[:space:]]*\([0-9][0-9A-Za-z.]*\).*$/\1/p' "$go_mod" | head -n1)"
  [ -n "$directive" ] || {
    fail "$go_mod has no 'go' directive, so nothing pins the toolchain that module builds with."
    return
  }
  builder_ver="$(sed -n 's/^\([0-9][0-9A-Za-z.]*\).*$/\1/p' <<<"$builder_tag")"
  builder_mm="$(sed -n 's/^\([0-9][0-9]*\.[0-9][0-9]*\).*$/\1/p' <<<"$builder_ver")"
  directive_mm="$(sed -n 's/^\([0-9][0-9]*\.[0-9][0-9]*\).*$/\1/p' <<<"$directive")"
  [ -n "$builder_mm" ] || {
    fail "$dockerfile: ARG $version_arg defaults to '${builder_tag:-<unset>}', which does not name a Go major.minor, so nothing ties the builder to the 'go $directive' directive in $go_mod."
    return
  }
  [ "$builder_mm" = "$directive_mm" ] || {
    fail "$dockerfile: ARG $version_arg defaults to '$builder_tag' (Go $builder_mm), but $go_mod says 'go $directive' (Go $directive_mm). Move both together: a go.mod ahead of the builder fails the image build, a builder ahead of go.mod ships a compiler the directive does not name."
    return
  }
  [ "$builder_ver" = "$builder_mm" ] ||
    [ "$(printf '%s\n%s\n' "$directive" "$builder_ver" | sort -V | head -n1)" = "$directive" ] ||
    fail "$dockerfile: ARG $version_arg defaults to '$builder_tag' (Go $builder_ver), below the 'go $directive' floor in $go_mod, so the image build fails under $GOTOOLCHAIN_PIN."
}

check_go_directive deploy/docker/Dockerfile GOLANG_VERSION
check_go_directive deploy/docker/Dockerfile GOLANG_VERSION hack/licenses/go.mod
check_go_directive deploy/kube-proxy/Dockerfile GOLANG_VERSION kube-proxy/go.mod
check_go_directive deploy/kube-proxy/Dockerfile GOLANG_VERSION hack/licenses/go.mod
check_go_directive deploy/k8s-api-proxy/Dockerfile GOLANG_VERSION k8s-api-proxy/go.mod
check_go_directive deploy/k8s-api-proxy/Dockerfile GOLANG_VERSION hack/licenses/go.mod
check_go_directive deploy/github-token-minter/Dockerfile GOLANG_VERSION deploy/github-token-minter/go.mod
check_go_directive deploy/github-token-minter/Dockerfile GOLANG_VERSION hack/licenses/go.mod
check_go_directive k8s-operator/Dockerfile GOLANG_VERSION
check_go_directive a2a/Dockerfile.authcallout GOLANG_VERSION a2a/go.mod
check_go_directive a2a/Dockerfile.gateway GOLANG_VERSION a2a/go.mod
check_go_directive a2a/Dockerfile.verifier GOLANG_VERSION a2a/go.mod
check_go_directive a2a/Dockerfile.dispatcher GOLANG_VERSION a2a/go.mod
check_go_directive a2a/Dockerfile.worker GOLANG_VERSION a2a/go.mod
# The worker's build stage also builds go-licenses from this module.
check_go_directive a2a/Dockerfile.worker GOLANG_VERSION hack/licenses/go.mod
check_go_directive a2a/Dockerfile.hermes-bridge GOLANG_VERSION a2a/go.mod
check_go_directive a2a/Dockerfile.tools GOLANG_VERSION a2a/go.mod
check_go_directive a2a/Dockerfile.teams-inbound GOLANG_VERSION a2a/go.mod
check_go_directive hack/ghes-proxy/Dockerfile GOLANG_VERSION hack/ghes-proxy/go.mod
check_go_directive mocks/fleet/Dockerfile GOLANG_VERSION mocks/fleet/go.mod
check_go_directive a2a/Dockerfile.web-console GOLANG_VERSION a2a/go.mod

# hermes-agent is the one base image whose tag lives outside the Dockerfile —
# the release workflows read tags.env — so the inventory points at that file
# rather than copying the value. Check the pointer still resolves.
hermes_repo="$(normalise "$(arg_default deploy/docker/Dockerfile HERMES_AGENT_IMAGE)")"
[ "$hermes_repo" = "$(normalise "$(repo_of hermes-agent)")" ] ||
  fail "deploy/docker/Dockerfile: ARG HERMES_AGENT_IMAGE defaults to '$hermes_repo', but $INVENTORY has '$(repo_of hermes-agent)'."

jq -r '.images[] | select(.tagFrom) | "\(.name)\t\(.tagFrom.file)\t\(.tagFrom.key)"' "$INVENTORY" |
  while IFS=$'\t' read -r name file key; do
    [ -f "$file" ] || {
      echo "ERROR: $INVENTORY: '$name' takes its tag from '$file', which does not exist." >&2
      exit 1
    }
    grep -q "^${key}=" "$file" || {
      echo "ERROR: $INVENTORY: '$name' takes its tag from ${file}:${key}, which is not set there." >&2
      exit 1
    }
  done || status=1

# ---------------------------------------------------------------------------
# 2. The pins compiled into the operator. Each is an image the operator falls
#    back to when its env var is unset, so a drift here mirrors the wrong tag
#    with nothing to catch it at render time. fluent-bit reaches every agent
#    pod; nats, nats-box, the config reloader and prometheus-nats-exporter reach
#    every install's bus. The chart sets all five env vars from its values, so
#    check 3 holds the chart's pins to the inventory through the render; this
#    check holds the operator's fallbacks, which an operator rendered outside
#    the chart (the kustomize base) still runs on (#1557).
#    The constants keep Docker Hub's short spelling because that
#    is the string the operator renders into the pod template; the comparison
#    is on the normalised form, the same way check 1 reads a Dockerfile ARG.
#    The first-party next defaults (gateway, worker, callout, capability
#    verifier, AgentProfile dispatcher, tools, Teams inbound receiver, and the Hermes bridge sidecar) are release images with no fixed tag in the inventory,
#    so the operator compiles in the bare image name and takes registry and tag
#    from its own or the agent image; the second check below holds each name to
#    the inventory's entry, and that entry's repository to the name under the
#    agent image's registry, which is what the operator renders when nothing
#    overrides it.
# ---------------------------------------------------------------------------
check_operator_pin() {
  local name=$1 gofile=$2 constant=$3
  local want got
  want="$(normalise "$(repo_of "$name")"):$(pin_of "$name")"
  got="$(sed -n "s|^[[:space:]]*${constant}[[:space:]]*=[[:space:]]*\"\([^\"]*\)\"[[:space:]]*\(//.*\)\{0,1\}\$|\1|p" "$gofile" | head -n1)"
  [ "$(normalise "$got")" = "$want" ] ||
    fail "$gofile: $constant is '${got:-<unset>}', but $INVENTORY has '$want' for '$name'."
}

check_operator_pin fluent-bit k8s-operator/internal/controller/manifest_helpers.go fallbackFluentBitImage
check_operator_pin nats k8s-operator/internal/controller/platformagent_a2a_manifests.go defaultA2ANATSImage
check_operator_pin nats-box k8s-operator/internal/controller/platformagent_a2a_manifests.go defaultA2AProvisionImage
check_operator_pin nats-server-config-reloader k8s-operator/internal/controller/platformagent_a2a_nats_reload.go defaultA2ANATSReloaderImage
check_operator_pin prometheus-nats-exporter k8s-operator/internal/controller/platformagent_a2a_manifests.go defaultA2ANATSExporterImage

# A compiled image name for a release image the operator renders: the
# constant must be the inventory entry's name, and the entry's repository
# must be that name beside platform-agent's, since the operator derives the
# registry from the agent image and never from the constant. Each capture
# below takes a lone string literal (a trailing comment allowed) and nothing
# else, so a constant built by concatenation reads as unset rather than as
# its first piece.
check_compiled_image_name() {
  local name=$1 gofile=$2 constant=$3
  local want_repo got
  want_repo="$(dirname "$(repo_of platform-agent)")/${name}"
  got="$(sed -n "s|^[[:space:]]*${constant}[[:space:]]*=[[:space:]]*\"\([^\"]*\)\"[[:space:]]*\(//.*\)\{0,1\}\$|\1|p" "$gofile" | head -n1)"
  [ "$got" = "$name" ] ||
    fail "$gofile: $constant is '${got:-<unset>}', but $INVENTORY names the image '$name'."
  [ "$(repo_of "$name")" = "$want_repo" ] ||
    fail "$INVENTORY: '$name' has repository '$(repo_of "$name")', but the operator renders it as '$want_repo' (the name beside platform-agent) when nothing overrides it."
}

# A compiled repository for a release image: the constant must be the
# inventory's repository, character for character, since the tag is not the
# constant's to know. The gateway binary keeps its own copy of the worker
# repository for a run outside the operator, which it concatenates whole.
check_compiled_repository() {
  local name=$1 gofile=$2 constant=$3
  local want got
  want="$(repo_of "$name")"
  got="$(sed -n "s|^[[:space:]]*${constant}[[:space:]]*=[[:space:]]*\"\([^\"]*\)\"[[:space:]]*\(//.*\)\{0,1\}\$|\1|p" "$gofile" | head -n1)"
  [ "$got" = "$want" ] ||
    fail "$gofile: $constant is '${got:-<unset>}', but $INVENTORY has repository '$want' for '$name'."
}

check_compiled_image_name a2a-gateway k8s-operator/internal/controller/platformagent_a2a_manifests.go a2aGatewayImageName
check_compiled_image_name a2a-worker k8s-operator/internal/controller/platformagent_a2a_manifests.go a2aWorkerImageName
check_compiled_image_name a2a-authcallout k8s-operator/internal/controller/platformagent_a2a_callout.go a2aCalloutImageName
check_compiled_image_name a2a-verifier k8s-operator/internal/controller/platformagent_a2a_verifier.go a2aVerifierImageName
check_compiled_image_name a2a-dispatcher k8s-operator/internal/controller/platformagent_a2a_dispatcher.go a2aDispatcherImageName
check_compiled_image_name a2a-tools k8s-operator/internal/controller/platformagent_a2a_mcp.go a2aToolsImageName
check_compiled_image_name a2a-teams-inbound k8s-operator/internal/controller/platformagent_teams_inbound.go a2aTeamsInboundImageName
check_compiled_image_name hermes-bridge k8s-operator/internal/controller/platformagent_a2a_bridge.go a2aBridgeImageName
check_compiled_image_name kube-proxy k8s-operator/internal/controller/kube_proxy_manifests.go kubeProxyRepositoryName
check_compiled_repository a2a-worker a2a/gateway/config.go defaultWorkerRepository

# ---------------------------------------------------------------------------
# 3. The chart. Rendering it is the only way to see what it actually pulls:
#    the operator's image env vars are assembled from several values, and a
#    grep over values.yaml would miss exactly the composition bugs that matter.
# ---------------------------------------------------------------------------
REQUIRED_VALUES=(
  --set platformAgent.harness.clusterName=ci-cluster
  --set platformAgent.harness.location=us-central1
  --set platformAgent.harness.projectId=ci-project
)

# What turns the GitHub token minter on, passed to check_toggle below.
MINTER_VALUES=(
  --set githubMinter.enabled=true
  --set "githubMinter.org=$MINTER_ORG"
  --set "githubMinter.repo=$MINTER_REPO"
)

# The rendered manifests for one configuration. A render failure is fatal
# rather than an empty list: the checks below iterate what comes out of it, and
# "no images" reads exactly like "no images to object to".
render_chart() {
  helm template test-release charts/kube-agents "${REQUIRED_VALUES[@]}" "$@" || {
    echo "ERROR: 'helm template' failed for the chart${*:+ with $*} — see the error above." >&2
    return 1
  }
}

# The `image:` fields of a rendered manifest stream on stdin. The job that
# runs this, validate.yml, runs it on GNU sed, which accepts the escapes BSD
# sed does not; tests/test_check_image_inventory_sed_portability.py lints
# every sed program in this file for them, so a Linux run notices.
image_field_refs() {
  sed -E -n "s/${IMAGE_FIELD_RE}/\1/p"
}

# The image references the *_IMAGE env vars carry, from the same stream. The
# pass pairs a name line with the value line under it rather than matching the
# value alone, because an env var's value is not an image by its shape, only by
# which variable holds it — IMAGE_ENV_NAME_RE is that test. Anything between
# the name and its value — a `valueFrom:`, the next list entry — drops the
# pairing. An optional first argument narrows the names matched
# (bus_image_env_refs passes BUS_IMAGE_ENV_NAME_RE).
image_env_refs() {
  awk -v name_re="${1:-$IMAGE_ENV_NAME_RE}" -v value_re="$VALUE_FIELD_RE" '
    $0 ~ name_re { pending = 1; next }
    pending && match($0, value_re) {
      ref = substr($0, RLENGTH + 1)
      sub(/[[:space:]]+$/, "", ref)
      sub(/^"/, "", ref)
      sub(/"$/, "", ref)
      if (ref != "") print ref
      pending = 0
      next
    }
    { pending = 0 }
  '
}

# Every image a rendered manifest stream on stdin pulls: the `image:` fields,
# and the operator's *_IMAGE env vars — the latter are what the operator later
# stamps onto agent pods, so leaving them public half-mirrors the install.
image_refs() {
  local rendered
  rendered="$(cat)"
  {
    image_field_refs <<<"$rendered"
    image_env_refs <<<"$rendered"
  } | sort -u
}

# The references the A2A bus's four env vars carry, from the same stream:
# check 3d's subject. The reused-values render differs from the default one
# in those four alone, so checking the whole of it would report a drift
# anywhere else twice, once under each label.
bus_image_env_refs() {
  image_env_refs "$BUS_IMAGE_ENV_NAME_RE" | sort -u
}

# Split a reference into repository and tag. The digest, if any, goes first; the
# tag is then the part after a colon in the final path segment, so a registry
# port (host:5000/name) is not mistaken for one. ref_pin keeps the digest
# (tag@sha256:...), because that is the form images.json pins a tag and a digest
# together with and what the chart's default render must match byte for byte.
# Every third-party reference reaches that branch (check 0b): the `image:`
# fields and the *_IMAGE env vars of the default render carry their digests,
# and the mirrored render drops them, since `make mirror-images` pushes by tag.
# The Hindsight pair reaches it through its toggle's default render (the
# GitHub token minter, behind its own toggle, is a first-party image with no
# pin), and the NATS hops through A2A_NATS_HOP_IMAGES,
# which check 3e holds to their pins. The cert-manager entries are in no
# render of this chart: check 6 holds them.
split_ref() {
  local ref=${1%%@*} digest=""
  case "$1" in
  *@*) digest="${1#*@}" ;;
  esac
  case "${ref##*/}" in
  *:*)
    ref_repo="${ref%:*}"
    ref_tag="${ref##*:}"
    ;;
  *)
    ref_repo="$ref"
    ref_tag=""
    ;;
  esac
  ref_pin="$ref_tag${digest:+@$digest}"
}

inventory_repos="$(jq -r '.images[].repository' "$INVENTORY" | sort -u)"
inventory_names="$(jq -r '.images[].name' "$INVENTORY" | sort -u)"

# 3a. Unmirrored render: every image in it must be in the inventory, at the
#     pin the inventory carries, so the mirror built from it is complete and
#     the tags it holds are the tags the install asks for. Matching on the
#     repository alone would pass through failure mode #1 — the chart on
#     LiteLLM v1.92.0 while the inventory says v1.95.0 is one entry, one
#     repository, and an ImagePullBackOff.
check_inventory_pins() {
  local label=$1 images=$2 image want_tag
  while read -r image; do
    [ -n "$image" ] || continue
    split_ref "$image"
    grep -qxF "$ref_repo" <<<"$inventory_repos" || {
      fail "$label: the chart renders '$image', which has no entry in $INVENTORY — 'make mirror-images' would not copy it."
      continue
    }
    want_tag="$(pin_of_repo "$ref_repo")"
    [ -z "$want_tag" ] || [ "$ref_pin" = "$want_tag" ] ||
      fail "$label: the chart renders '$image', but $INVENTORY pins '$ref_repo' at '$want_tag' — 'make mirror-images' would copy '$want_tag' and the install would ask for '$ref_pin'."
  done <<<"$images"
}

# 3b. Mirrored install: nothing may be left on a public registry. This is the
#     chart-side equivalent of TestNoPublicRegistryWhenMirrored in the
#     operator, and it covers the env vars a Go test cannot see.
check_mirror_prefix() {
  local label=$1 images=$2 image
  while read -r image; do
    [ -n "$image" ] || continue
    case "$image" in
    "$MIRROR"/*) ;;
    *) fail "$label: with global.imageRegistry and global.thirdPartyImageRegistry set, the chart still renders '$image' outside the mirror." ;;
    esac
  done <<<"$images"
}

# 3c. Mirrored install, continued: the reference has to be in the mirror, not
#     merely under its prefix. scripts/mirror_images.sh names each destination
#     after the inventory entry's `.name`, but the chart cannot read
#     images.json at render time — kube-agents.imageRepository reproduces the
#     rule by taking the repository's trailing path segment, and
#     kube-agents.thirdPartyImage takes the real name explicitly for the
#     entries where the two differ (hindsight-postgresql is
#     docker.io/pgvector/pgvector). So the check reads the mirrored render
#     directly: every image under the mirror prefix must sit at a name the
#     inventory carries, or it points at a path 'make mirror-images' never
#     pushed to and the install fails at pull time on the one path this
#     feature exists for.
check_mirror_names() {
  local label=$1 images=$2 image segment
  while read -r image; do
    [ -n "$image" ] || continue
    case "$image" in
    "$MIRROR"/*) ;;
    *) continue ;; # not under the prefix is check 3b's finding, not this one
    esac
    split_ref "$image"
    segment="${ref_repo##*/}"
    grep -qxF "$segment" <<<"$inventory_names" ||
      fail "$label: with global.imageRegistry and global.thirdPartyImageRegistry set, the chart renders '$image', but no $INVENTORY entry is named '${segment}' — 'make mirror-images' pushes each image to <prefix>/<name>, so nothing ever pushed there. Either rename the entry or pass the real name to kube-agents.thirdPartyImage."
  done <<<"$images"
}

# The images in the first list that the second does not carry.
# Precondition: requires both inputs to be sorted and deduplicated under matching
# collation (as produced by image_refs' sort -u) for comm -23 to perform a correct
# sorted merge.
added_images() {
  comm -23 <(printf '%s\n' "$1" | sed '/^$/d') <(printf '%s\n' "$2" | sed '/^$/d')
}

# An off-by-default chart toggle: rendered unmirrored and mirrored on top of
# REQUIRED_VALUES, and checked against the default pair below. Without this the
# toggle's images reach no render at all and their pins sit behind every check
# — the gap #1139 was filed about.
#
# Only what the toggle adds is checked. Its render is a superset of the default
# pair, so passing the whole list would report a drifted LiteLLM pin once per
# configuration that renders LiteLLM, and the same message printed twice under
# two labels reads as two problems.
#
# Adding nothing is fatal. A toggle that has stopped turning on — a renamed
# value, a chart that now requires another key — takes its images back out of
# every check with everything still green, which is the original failure
# wearing a new coat.
#
# Adding the next toggle is one call.
check_toggle() {
  local name=$1
  shift
  local rendered mirrored_rendered added mirrored_added
  rendered="$(render_chart "$@")" || exit 1
  mirrored_rendered="$(render_chart "$@" "${MIRRORED_VALUES[@]}")" || exit 1
  added="$(added_images "$(image_refs <<<"$rendered")" "$default_images")"
  mirrored_added="$(added_images "$(image_refs <<<"$mirrored_rendered")" "$mirrored_images")"
  [ -n "$added" ] || {
    echo "ERROR: enabling $name added no image the default render already carried, so its renders exercise nothing the default and mirrored pair does not and whatever it guards is unchecked. Check that the values check_toggle passes for $name still turn it on." >&2
    exit 1
  }
  check_inventory_pins "$LABEL_DEFAULT with $name enabled" "$added"
  check_mirror_prefix "$LABEL_MIRRORED with $name enabled" "$mirrored_added"
  check_mirror_names "$LABEL_MIRRORED with $name enabled" "$mirrored_added"
}

default_render="$(render_chart)" || exit 1
mirrored_render="$(render_chart "${MIRRORED_VALUES[@]}")" || exit 1
default_images="$(image_refs <<<"$default_render")"
mirrored_images="$(image_refs <<<"$mirrored_render")"

# One guard per extractor rather than one over their union. Either half of
# image_refs keeps the union non-empty while the other matches nothing, so a
# guard on the union passes with half the images unchecked — the state macOS
# sat in until #1449: BSD sed matched nothing for image_field_refs, the env
# vars kept the list non-empty, and checks 3a, 3b and 3c inspected the three
# env-var references and none of the `image:` fields.
[ -n "$(image_field_refs <<<"$default_render")" ] || {
  echo "ERROR: the chart rendered no 'image:' field that image_field_refs recognises, so checks 3a, 3b and 3c see only the *_IMAGE env vars. Either the chart stopped emitting them, IMAGE_FIELD_RE no longer matches the shape it emits, or this sed does not accept the pattern." >&2
  exit 1
}
[ -n "$(image_env_refs <<<"$default_render")" ] || {
  echo "ERROR: the chart rendered no *_IMAGE env var that image_env_refs recognises, so the images the operator stamps onto agent pods are unchecked. Either the chart stopped emitting them or IMAGE_ENV_NAME_RE no longer matches the shape it emits." >&2
  exit 1
}

# Every env var in CHART_IMAGE_ENV_NAMES is on the operator in the default
# render. Checks 3a-3c read the references the render emits, so one the chart
# has stopped emitting is not a wrong reference they can report, it is a
# missing one they never see; this is the check that notices.
check_chart_image_env_rendered() {
  local label=$1 rendered=$2 name
  for name in "${CHART_IMAGE_ENV_NAMES[@]}"; do
    grep -qE "^[[:space:]]*-[[:space:]]+name:[[:space:]]*${name}[[:space:]]*$" <<<"$rendered" ||
      fail "$label: the chart renders no $name env var on the operator, so the operator falls back to its compiled default for that image and the mirror is never pointed at it. Check the value it is rendered from in charts/kube-agents/values.yaml and the guard around it in templates/operator-deployment.yaml."
  done
}

check_chart_image_env_rendered "$LABEL_DEFAULT" "$default_render"
check_inventory_pins "$LABEL_DEFAULT" "$default_images"
check_mirror_prefix "$LABEL_MIRRORED" "$mirrored_images"
check_mirror_names "$LABEL_MIRRORED" "$mirrored_images"

check_toggle githubMinter "${MINTER_VALUES[@]}"
check_toggle webConsole --set webConsole.enabled=true
# The cluster agent's AgentProfile (#3658) adds its persona image; its
# harness, a2a-worker, is already in the default render.
check_toggle profiles.cluster --set profiles.cluster.enabled=true
# The GKE Support Agent's AgentProfile (#3842) adds its persona image the
# same way.
check_toggle profiles.tse --set profiles.tse.enabled=true
# The fleet-audit AgentProfile (#5623) adds its persona image the same way.
check_toggle profiles.fleetAudit --set profiles.fleetAudit.enabled=true
# The fleet-audit-project AgentProfile (#6667) adds its persona image the same way.
check_toggle profiles.fleetAuditProject --set profiles.fleetAuditProject.enabled=true
# The helpers AgentProfile (#5622) adds its persona image the same way.
check_toggle profiles.helpers --set profiles.helpers.enabled=true
# The helpers-cluster AgentProfile (#5622) adds its persona image the same way.
check_toggle profiles.helpersCluster --set profiles.helpersCluster.enabled=true
# The project planner's AgentProfile (#8279) adds its persona image the same way.
check_toggle profiles.projectPlanner --set profiles.projectPlanner.enabled=true
# The Hindsight memory store adds its API and Postgres images. hindsight.enabled
# is a tri-state that follows the memory provider when null; true turns the
# store on whatever the provider says.
check_toggle hindsight --set hindsight.enabled=true

# 3d. The reused-values render: no a2aBus key, as a `helm upgrade
#     --reuse-values` from a release before it renders. The four bus env vars
#     then come from the template's own copy of the pins
#     (kube-agents.a2aBusImageDefaults), which nothing above reads: the default
#     render takes values.yaml's. So the same checks run over the four in this
#     render, and only the four (bus_image_env_refs): the rest of it is the
#     default render's, already held above, and a drift there would otherwise
#     read as two. The four are still on the operator, at the inventory's
#     pins, and under the mirror by name, so a pin bumped in images.json and
#     values.yaml but not in the template fails here rather than at pull time
#     on the one upgrade path that meets it.
reused_render="$(render_chart "${REUSED_VALUES[@]}")" || exit 1
mirrored_reused_render="$(render_chart "${REUSED_VALUES[@]}" "${MIRRORED_VALUES[@]}")" || exit 1
reused_bus_images="$(bus_image_env_refs <<<"$reused_render")"
[ -n "$reused_bus_images" ] || {
  echo "ERROR: the reused-values render carried no A2A_*_IMAGE env var that bus_image_env_refs recognises, so check 3d holds nothing to the inventory. Either the chart stopped emitting them or BUS_IMAGE_ENV_NAME_RE no longer matches the shape it emits." >&2
  exit 1
}
check_chart_image_env_rendered "$LABEL_REUSED" "$reused_render"
check_inventory_pins "$LABEL_REUSED" "$reused_bus_images"
check_mirror_prefix "$LABEL_REUSED_MIRRORED" "$(bus_image_env_refs <<<"$mirrored_reused_render")"
check_mirror_names "$LABEL_REUSED_MIRRORED" "$(bus_image_env_refs <<<"$mirrored_reused_render")"

# 3e. The NATS hop images: A2A_NATS_HOP_IMAGES, comma-separated version=image
#     pairs from a2aBus.hopImages (kube-agents.a2aBusHopImageDefaults in the
#     reused-values render). The inventory's hop entries (override
#     A2A_NATS_HOP_IMAGES) and the render must name the same hops, each at its
#     pin, its version the pin's leading semver, and, mirrored, under the
#     prefix at the entry's name, the copy 'make mirror-images' writes.
hop_pairs() {
  image_env_refs "$HOP_ENV_NAME_RE" | tr ',' '\n' | sed '/^$/d'
}

check_hop_images() {
  local label=$1 render=$2 mirrored=$3 pairs name repo tag version want pair rendered_version expected='' dup
  pairs="$(hop_pairs <<<"$render")"
  [ -n "$pairs" ] || {
    fail "$label: the chart renders no $HOP_OVERRIDE, so a mirrored install has no reference to the hop images a bus upgrade steps through."
    return
  }
  while IFS=$'\t' read -r name repo tag; do
    [ -n "$name" ] || continue
    version="${tag%%-*}"
    version="${version%%@*}"
    if [ "$mirrored" = 1 ]; then
      want="$MIRROR/$name:${tag%%@*}"
    else
      want="$repo:$tag"
    fi
    expected+="$version=$want"$'\n'
    grep -qxF "$version=$want" <<<"$pairs" ||
      fail "$label: $INVENTORY lists hop image '$name' ($repo:$tag), but $HOP_OVERRIDE does not carry '$version=$want' — the operator would not know the copy 'make mirror-images' writes."
  done < <(jq -r --arg hop "$HOP_OVERRIDE" '.images[] | select(.override == $hop) | "\(.name)\t\(.repository)\t\(.tag)"' "$INVENTORY")
  while read -r pair; do
    rendered_version="${pair%%=*}"
    [ "$pair" != "$rendered_version" ] && [[ "$rendered_version" =~ ^[0-9]+\.[0-9]+\.[0-9]+$ ]] || {
      fail "$label: $HOP_OVERRIDE carries '$pair', which is not a version=image pair."
      continue
    }
    # The whole pair, not just its version: an extra pair reusing a pinned
    # version with another image would otherwise pass.
    grep -qxF "$pair" <<<"$expected" ||
      fail "$label: $HOP_OVERRIDE carries '$pair', which is not a hop $INVENTORY pins (override $HOP_OVERRIDE) at that version and image — 'make mirror-images' would not copy it."
  done <<<"$pairs"
  dup="$(cut -d= -f1 <<<"$pairs" | sort | uniq -d | paste -sd, -)"
  [ -z "$dup" ] ||
    fail "$label: $HOP_OVERRIDE lists hop $dup more than once; each version must appear once, at its pin."
}
check_hop_images "$LABEL_DEFAULT" "$default_render" 0
check_hop_images "$LABEL_MIRRORED" "$mirrored_render" 1
check_hop_images "$LABEL_REUSED" "$reused_render" 0
check_hop_images "$LABEL_REUSED_MIRRORED" "$mirrored_reused_render" 1

# ---------------------------------------------------------------------------
# 4. The example manifests. They are applied by hand rather than rendered by
#    the chart, so nothing above sees them — and two of them hard-code the
#    LiteLLM tag. A pin raised in images.json and the chart but not here is
#    failure mode #1 again, in the copy people paste from. Images an example
#    brings along itself (its demo workload, a vLLM server) are not in the
#    inventory and are left alone.
# ---------------------------------------------------------------------------
example_refs="$(grep -rnE '^[[:space:]]*-?[[:space:]]*image:[[:space:]]*[^$"'"'"' ]+[[:space:]]*$' examples --include='*.yaml' --include='*.yml' |
  sed -E 's/^([^:]+):([0-9]+):[[:space:]]*-?[[:space:]]*image:[[:space:]]*/\1\t\2\t/' || true)"
[ -n "$example_refs" ] ||
  fail "no image references found under examples/ — the extraction pattern in check 4 no longer matches, so the example pins are unchecked."
while IFS=$'\t' read -r file line image; do
  [ -n "${image:-}" ] || continue
  split_ref "$image"
  want_tag="$(pin_of_repo "$ref_repo")"
  [ -n "$want_tag" ] || continue
  [ "$ref_pin" = "$want_tag" ] ||
    fail "${file}:${line} pins '$image', but $INVENTORY has '$want_tag' for '$ref_repo' — the mirror is populated from the inventory, so this example asks for a tag that was never copied."
done <<<"$example_refs"

# ---------------------------------------------------------------------------
# 5. The kustomize integrations. `make deploy-litellm`, `deploy-github`,
#    `deploy-hindsight` and `deploy-inference-replay` apply these directly, so
#    the chart render in check 3 never sees them and neither does check 4.
#    Every image here has to come from a variable the inventory owns: a literal
#    reference is un-mirrorable — no deploy target can redirect it and
#    `make mirror-images` was never told to copy it — so an approved-registry
#    install pulls it from a public registry after the install reported success.
#
#    This is failure mode #2, and it arrived exactly this way: Hindsight landed
#    with both of its images hard-coded, and every check above stayed green.
# ---------------------------------------------------------------------------
overrides="$(jq -r '.images[] | select(.override) | .override' "$INVENTORY" | sort -u)"
integration_refs="$(grep -rnE '^[[:space:]]*image:[[:space:]]*\S+' k8s-operator/config/integrations \
  --include='*.yaml' --include='*.yml' --include='*.yaml.template' |
  sed -E 's/^([^:]+):([0-9]+):[[:space:]]*image:[[:space:]]*/\1\t\2\t/' || true)"
[ -n "$integration_refs" ] ||
  fail "no image references found under k8s-operator/config/integrations — the extraction pattern in check 5 no longer matches, so the integration manifests are unchecked."
while IFS=$'\t' read -r file line image; do
  [ -n "${image:-}" ] || continue
  # The '${'*'}' pattern is deliberately unexpanded: it matches the literal
  # characters "${…}" as they appear in the manifest, which is the point of the
  # check. SC2016 reads that as an accident.
  # shellcheck disable=SC2016
  case "$image" in
  '${'*'}')
    var="${image#\$\{}"
    var="${var%\}}"
    grep -qxF "$var" <<<"$overrides" ||
      fail "${file}:${line} substitutes \$$var, which is not the 'override' of any entry in $INVENTORY — nothing resolves it from the inventory, so a mirrored install cannot redirect it."
    ;;
  *)
    fail "${file}:${line} hard-codes '$image'. Integration images must come from a \${VAR} that an $INVENTORY entry names in its 'override', or no deploy target can point them at a mirror."
    ;;
  esac
done <<<"$integration_refs"

# ---------------------------------------------------------------------------
# 6. cert-manager. The full-install composition installs the cert-manager
#    chart at var.cert_manager_version, and the jetstack chart's version is the
#    tag of every image it pulls. The inventory pins those images by tag and
#    digest for `make mirror-images`, so the variable's default and the tag
#    half of every cert-manager entry must name one version, or a mirrored
#    install asks for tags the mirror never copied. The composition reads the
#    pins from the inventory and gives them to the chart while the variable
#    names that version (local.cert_manager_pin_values in its main.tf), so the
#    digest half has no second copy to hold in step. The tfvars example repeats
#    the default in a comment that people uncomment, so it is held to the same
#    version.
# ---------------------------------------------------------------------------
check_cert_manager_version() {
  local tf_default example name tag
  tf_default="$(awk -v var="$CERT_MANAGER_VARIABLE" '
    $0 ~ "^variable \"" var "\"" { in_block = 1; next }
    in_block && /^}/ { exit }
    in_block && match($0, /^[[:space:]]*default[[:space:]]*=[[:space:]]*"[^"]*"/) {
      value = substr($0, RSTART, RLENGTH)
      sub(/^[^"]*"/, "", value)
      sub(/"$/, "", value)
      print value
      exit
    }' "$CERT_MANAGER_VARIABLES_TF")"
  example="$(sed -E -n "s/^#[[:space:]]*${CERT_MANAGER_VARIABLE}[[:space:]]*=[[:space:]]*\"([^\"]*)\".*\$/\1/p" "$CERT_MANAGER_TFVARS_EXAMPLE" | head -n1)"
  [ -n "$tf_default" ] || {
    fail "$CERT_MANAGER_VARIABLES_TF: variable \"$CERT_MANAGER_VARIABLE\" has no quoted default that check 6 can read, so nothing ties the cert-manager chart version to $INVENTORY."
    return
  }
  [ "$example" = "$tf_default" ] ||
    fail "$CERT_MANAGER_TFVARS_EXAMPLE: the commented $CERT_MANAGER_VARIABLE example is '${example:-<unset>}', but $CERT_MANAGER_VARIABLES_TF defaults it to '$tf_default'."
  local found=0
  while IFS=$'\t' read -r name tag; do
    [ -n "$name" ] || continue
    found=1
    [ "${tag%%@*}" = "$tf_default" ] ||
      fail "$CERT_MANAGER_VARIABLES_TF: $CERT_MANAGER_VARIABLE defaults to '$tf_default', but $INVENTORY pins '$name' at '$tag'. The cert-manager chart pulls its images at its own version, so a mirror populated from $INVENTORY would lack the tags the install asks for. Move them together."
  done < <(jq -r --arg p "$CERT_MANAGER_NAME_PREFIX" '.images[] | select(.name | startswith($p)) | "\(.name)\t\(.tag)"' "$INVENTORY")
  [ "$found" -eq 1 ] ||
    fail "$INVENTORY has no entry named $CERT_MANAGER_NAME_PREFIX*, so check 6 compares $CERT_MANAGER_VARIABLE to nothing."
}
check_cert_manager_version

if [ "$status" -eq 0 ]; then
  echo "Image inventory check passed: $INVENTORY matches every pin, the Go builder pin matches $GO_MOD, the chart mirrors cleanly, and $CERT_MANAGER_VARIABLE matches the cert-manager pins."
fi
exit "$status"
