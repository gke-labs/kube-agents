#!/usr/bin/env bash
#
# Confirm the tag a deploy just set actually reached the gateway's pod template.
#
# The agent redeploy's only change is `helm upgrade --set
# platformAgent.deployment.image.tag=<sha>` on the PlatformAgent CR, and the
# operator is free to ignore it. resolveAgentImage
# (k8s-operator/internal/controller/manifest_helpers.go) consults
# spec.deployment.tag only when spec.deployment.image is set *and* carries no
# tag or digest of its own, so there are two ways for the deploy's tag to stop
# meaning anything: a `kubectl patch` pinning a full reference, which then
# decides the image outright; or an unset spec.deployment.image, which sends
# the operator to its own default image and past the tag entirely.
#
# The check is tag-only. It does not compare the repository, because a mirrored
# install legitimately serves the release images from its own registry -- so a
# CR pointed at a foreign repository on this deploy's tag passes here. That is
# a cluster-write-access problem rather than one a CI read-back can police.
#
# Such a pin survives, which is the part worth spelling out because the chart
# does render spec.deployment.image on every upgrade
# (charts/kube-agents/templates/platform-agent-cr.yaml). It renders the bare
# repository, byte-identical release to release, and Helm computes a plain JSON
# merge patch between the previous and new rendered manifests for a custom
# resource rather than the three-way merge it does for built-in types -- a
# field the same in both is simply absent from the patch, so the live value is
# never touched. `kubectl get platformagent -o yaml --show-managed-fields` is
# how to confirm that on a live CR: had Helm's patch carried the field, Helm
# would own it, and a pin shows `kubectl-patch` owning it instead.
#
# Nothing downstream catches that. With the resolved image unchanged the
# operator writes no new pod template, so `kubectl rollout status` returns
# success against a ReplicaSet that was already complete, and the deploy is
# green while the cluster is untouched. Hence a read-back, and hence its
# position before the rollout gate.
#
# Every release image in the template is checked, not just the agent
# container's. The operator renders the agent container, the
# sandbox-credential-cleanup init container, the platform-agent-dashboard
# container (on by default), the agent-api-auth sidecar and, for each enabled
# AgentPlugin, either a stage-<plugin> init container or a plugin-<name> image
# volume, depending on whether the cluster supports ImageVolumeSource. Ahead of
# the stage-<plugin> containers it renders kube-agents-stager, on its own image
# by digest, which is left out of the verdict (STAGER_CONTAINER). The credential
# proxy is a Deployment of its own, which this script is not pointed at and so
# does not cover, and neither is the shell sandbox StatefulSet. The proxy's
# image reference is derived from resolveAgentImage's output, so it normally
# moves with the agent's. It does not when the agent image is digest-pinned:
# that path falls back to spec.deployment.tag, so the agent freezes at its
# digest while the proxy rolls forward on every deploy. The operator logs that
# and carries on. Two of the rendered containers the operator can also pin
# from its own environment, before anything on the CR: CREDENTIAL_PROXY_IMAGE
# for agent-api-auth and A2A_BRIDGE_IMAGE for the hermes-bridge it renders
# under mode: next. A container on such a pin is reported and left out of the
# verdict; the constants below say how the pins are read.
#
# The check is that no release image found is off the tag, not that a
# particular set of them is present. Which containers the operator renders
# depends on the CR -- the dashboard is switchable -- so an expected count
# would be wrong for some valid installs. A
# template that lost a container entirely therefore passes here; the rollout
# gate and the agent's own probes are what cover that.
#
# Which images count comes from images.json -- the first-party entries on the
# release tag policy -- matched on the trailing path segment of the
# repository. Matching on a registry prefix instead would be wrong for a
# mirrored install: `mirror_images.sh` writes <prefix>/<name> and
# a single-prefix mirror sets both imageRegistry and thirdPartyImageRegistry,
# so a single-prefix mirror puts fluent-bit under the same prefix as the release images and a
# prefix rule would demand the deploy's tag of a third-party pin.
#
# Usage: confirm_agent_image.sh <namespace> <deployment> <tag>
#
# The budget is the operator's reconcile latency, not a rollout: it is
# event-driven off the CR write and normally lands in seconds. It deliberately
# sits outside the startupProbe < rollout gate < progressDeadlineSeconds
# ordering that tests/test_gateway_rollout_budgets.py pins, because it waits
# for the Deployment to be written at all -- before the clock those three share
# starts. 300s is the figure scripts/release/wait_for_gke_readiness.sh has used
# for this same read-back; one number for one wait, rather than a second one
# derived nowhere. It has to absorb an operator that is itself mid-rollout: the
# agent and controller redeploys sit in separate concurrency groups and can
# overlap.

set -euo pipefail

namespace="${1:?usage: confirm_agent_image.sh <namespace> <deployment> <tag>}"
deployment="${2:?usage: confirm_agent_image.sh <namespace> <deployment> <tag>}"
tag="${3:?usage: confirm_agent_image.sh <namespace> <deployment> <tag>}"

REPO_ROOT="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
IMAGES_JSON="${IMAGES_JSON:-${REPO_ROOT}/images.json}"

timeout="${AGENT_IMAGE_CONFIRM_TIMEOUT:-300}"
interval="${AGENT_IMAGE_CONFIRM_INTERVAL:-5}"

# Reject a non-integer rather than letting it reach the arithmetic below. Under
# `set -u` bash treats `$((SECONDS + abc))` as an unbound variable and dies --
# and because the EXIT trap runs a successful `rm`, the trap's status is what
# the shell exits with, so the step goes green having read nothing. A guard
# whose own misconfiguration is a silent pass is the failure it exists to stop.
require_seconds() {
  case "$2" in
    '' | *[!0-9]*)
      echo "::error::${1} must be a whole number of seconds, got '${2}'."
      exit 1
      ;;
  esac
}
require_seconds AGENT_IMAGE_CONFIRM_TIMEOUT "$timeout"
require_seconds AGENT_IMAGE_CONFIRM_INTERVAL "$interval"

command -v jq >/dev/null 2>&1 || {
  echo "::error::jq is required to read ${IMAGES_JSON}."
  exit 1
}

# Ahead of the jq below, which under `set -e` would otherwise abort on jq's own
# exit status and never reach the guard beneath it -- leaving raw jq stderr and
# an exit code GitHub does not render as a step annotation.
[ -f "$IMAGES_JSON" ] || {
  echo "::error::${IMAGES_JSON} does not exist; cannot tell a release image from a third-party one."
  exit 1
}

# The images a release tags with its own version. Anything else in the pod
# template -- fluent-bit, and whatever a future template adds -- is pinned by
# its own upstream version and must never be expected to carry this tag.
release_names="$(jq -r '.images[] | select(.origin == "first-party" and .tagPolicy == "release") | .name' "$IMAGES_JSON" || true)"
[ -n "$release_names" ] || {
  echo "::error::No first-party release images found in ${IMAGES_JSON}."
  exit 1
}

# name=image, one per line, init containers first.
# Image volumes too: on a cluster with ImageVolumeSource the operator mounts a
# plugin image as a volume instead of staging it with an init container, and
# the reference lives under .volumes[].image. A volume of any other kind has
# no reference and reads as "name=", which the loop below skips.
readonly JSONPATH='{range .spec.template.spec.initContainers[*]}{.name}={.image}{"\n"}{end}{range .spec.template.spec.containers[*]}{.name}={.image}{"\n"}{end}{range .spec.template.spec.volumes[*]}{.name}={.image.reference}{"\n"}{end}'

# A plugin image is the release's business only when its AgentPlugin is: the
# operator stages every AgentPlugin in the namespace that names the agent,
# including one installed on its own (agentplugins/*/install.sh, its own Helm
# release and its own image tag), which no re-tag of this release moves. The
# release that owns the PlatformAgent, and the one that owns each AgentPlugin,
# are read from Helm's release annotation; a plugin under another release is
# skipped, and an agent with no annotation (a kustomize install) counts them
# all, as before.
readonly PLUGIN_INIT_PREFIX="stage-"
readonly PLUGIN_VOLUME_PREFIX="plugin-"
# The operator's own naming, mirrored from buildPluginStagingContainerName
# and buildPluginVolumeName in the controller: a name past the limit is cut
# and given "-" plus the first eight hex characters of sha256(plugin name).
# The staging limit is the Autopilot container-name limit (35).
readonly PLUGIN_INIT_MAX_LEN=35
readonly PLUGIN_VOLUME_MAX_LEN=63
readonly PLUGIN_NAME_HASH_LEN=8
readonly AGENT_RELEASE_JSONPATH='{range .items[*]}{.metadata.annotations.meta\.helm\.sh/release-name}{"\n"}{end}'
readonly PLUGIN_RELEASE_JSONPATH='{range .items[*]}{.metadata.name}={.metadata.annotations.meta\.helm\.sh/release-name}{"\n"}{end}'
# The containers the PlatformAgent that owns this Deployment declares under
# spec.deployment.sidecars. The operator copies them into the template as
# written, and no deploy of this release sets their tag: a release image
# declared there (a hand-declared Hermes bridge, built from the agent image of
# its own commit) carries whatever reference the CR names, so it is reported
# and left out of the verdict, like a plugin installed outside the release.
# The bridge the operator renders under mode: next is not declared and is
# judged like the agent's other containers. Unless A2A_BRIDGE_IMAGE pins it,
# the operator takes its registry and tag from the agent image when that is
# the release platform-agent image by tag, and otherwise from the operator's
# own image, like the other release A2A images (a2aBridgeImage). On that
# second rung it carries the operator's tag, not the agent's, so a redeploy
# that moves the agent tag and not the operator's reds here naming
# hermes-bridge: roll the operator too, or pin A2A_BRIDGE_IMAGE, which takes
# the bridge out of the verdict (below). Read from the
# owning CR alone, by the Deployment's owner
# reference: another agent's sidecar named like one of this agent's rendered
# containers must not take that container out of the verdict.
readonly OWNER_JSONPATH='{range .metadata.ownerReferences[?(@.kind=="PlatformAgent")]}{.name}{"\n"}{end}'
readonly DECLARED_SIDECAR_JSONPATH='{range .spec.deployment.sidecars[*]}{.name}{"\n"}{end}'
# The two companion images the operator pins from its own environment, before
# anything on the CR: CREDENTIAL_PROXY_IMAGE (resolveCredentialProxyImage) for
# the agent-api-auth init container, and A2A_BRIDGE_IMAGE (a2aBridgeImage) for
# the hermes-bridge it renders. The chart renders them from
# credentialProxy.image and hermesBridge.image. A pin names its own tag, which
# no re-tag of the agent moves, so a container whose image equals a pin is
# reported and left out of the verdict, like a declared sidecar; a container
# off the pin (a pin set after the operator last rendered, or one it never
# read) is judged as before. The pins are read from the manager container of
# the operator Deployment in the same namespace, found by the label the chart
# (<release>-controller-manager) and the kustomize base
# (kubeagents-controller-manager) both put on it. Of a name set twice the last
# entry is the pin, as it is for the container: the chart appends
# operator.extraEnv after its own entry so that it wins. No operator
# Deployment, or neither variable set, leaves the verdict as it was.
readonly OPERATOR_DEPLOYMENT_SELECTOR="app.kubernetes.io/name=kube-agents-operator"
readonly OPERATOR_MANAGER_CONTAINER="manager"
readonly CREDENTIAL_PROXY_IMAGE_ENV="CREDENTIAL_PROXY_IMAGE"
readonly A2A_BRIDGE_IMAGE_ENV="A2A_BRIDGE_IMAGE"
# The init container that installs the staging copier, which the operator
# renders ahead of the stage-<plugin> containers once it knows its own image
# (profilepod.StagerName). It runs the operator's own image by digest, which
# has no tag and which no re-tag of the agent moves, so it is reported and left
# out of the verdict. Only under that name and on that image: a container of
# the name on any other release image is judged as before.
readonly STAGER_CONTAINER="kube-agents-stager"
readonly OPERATOR_IMAGE_NAME="k8s-operator"
readonly OPERATOR_ENV_JSONPATH='{range .items[*]}{range .spec.template.spec.containers[?(@.name=="'"${OPERATOR_MANAGER_CONTAINER}"'")].env[*]}{.name}={.value}{"\n"}{end}{end}'

stderr_file="$(mktemp)"
# Carry the real status through the cleanup. A bare `rm` in an EXIT trap
# succeeds and becomes the shell's exit status, turning a fatal error into a
# green step.
cleanup() {
  local status=$?
  rm -f "$stderr_file"
  exit "$status"
}
trap cleanup EXIT

# Is this image one the release tags itself? Compares the repository's trailing
# path segment against the inventory's `name`. Those are two different things --
# mirror_images.sh writes <prefix>/<name> and says so in as many words, so it
# replaces the segment rather than preserving it. They coincide because
# hack/check-image-inventory.sh check 3c enforces it, failing any chart-rendered
# image under a mirror prefix whose segment names no inventory entry. That check
# is the guarantee this comparison rests on; the same `grep -qxF segment` shape
# is deliberate.
#
# Take the segment before stripping the tag, not after. A registry with a port
# -- registry.local:5000/kube-agents/platform-agent -- puts a colon in the
# first path segment, so stripping the last `:...` off the whole reference
# eats the repository path and leaves the registry host. A digest-pinned image
# on such a registry then stops looking like a release image at all, and the
# failure below reports finding none rather than the pin it exists to name.
is_release_image() {
  local segment="${1%@*}"
  segment="${segment##*/}"
  segment="${segment%%:*}"
  grep -qxF "$segment" <<<"$release_names"
}

# The operator's own image installing the staging copier, by container name
# and the repository's trailing path segment (as is_release_image reads it).
is_stager() {
  local segment="${2%@*}"
  segment="${segment##*/}"
  segment="${segment%%:*}"
  [ "$1" = "$STAGER_CONTAINER" ] && [ "$segment" = "$OPERATOR_IMAGE_NAME" ]
}

# A container the CR declares as a sidecar, by name.
is_declared_sidecar() {
  [ -n "$declared_sidecars" ] && grep -qxF "$1" <<<"$declared_sidecars"
}

# Sets credential_proxy_pin and a2a_bridge_pin from the operator's manager
# env, read as name=value lines. A later entry of the same name replaces an
# earlier one; an entry with no literal value (valueFrom) reads as empty and
# pins nothing.
read_operator_pins() {
  credential_proxy_pin=""
  a2a_bridge_pin=""
  local name value
  while IFS='=' read -r name value; do
    case "$name" in
      "$CREDENTIAL_PROXY_IMAGE_ENV") credential_proxy_pin="$value" ;;
      "$A2A_BRIDGE_IMAGE_ENV") a2a_bridge_pin="$value" ;;
    esac
  done <<<"$1"
}

# The operator variable whose pin this image is, byte for byte; empty when it
# is neither.
operator_pin_of() {
  if [ -n "$credential_proxy_pin" ] && [ "$1" = "$credential_proxy_pin" ]; then
    echo "$CREDENTIAL_PROXY_IMAGE_ENV"
  elif [ -n "$a2a_bridge_pin" ] && [ "$1" = "$a2a_bridge_pin" ]; then
    echo "$A2A_BRIDGE_IMAGE_ENV"
  fi
}

# The first eight hex characters of sha256 of a plugin name, as the operator
# computes them. sha256sum on Linux, shasum on macOS.
plugin_name_hash() {
  local digest
  if command -v sha256sum >/dev/null 2>&1; then
    digest="$(printf '%s' "$1" | sha256sum)"
  else
    digest="$(printf '%s' "$1" | shasum -a 256)"
  fi
  printf '%s' "${digest:0:${PLUGIN_NAME_HASH_LEN}}"
}

# The entry name the operator gives a plugin, for one prefix and its limit:
# "<prefix><plugin>" whole when it fits, else its first (limit - 9)
# characters, "-", and the hash.
plugin_entry_name() {
  local prefix="$1" plugin="$2" max_len="$3" name cut_len
  name="${prefix}${plugin}"
  if [ "${#name}" -gt "$max_len" ]; then
    cut_len=$((max_len - PLUGIN_NAME_HASH_LEN - 1))
    name="${name:0:${cut_len}}-$(plugin_name_hash "$plugin")"
  fi
  printf '%s' "$name"
}

# The Helm release of the AgentPlugin a plugin entry comes from, found by
# building each AgentPlugin's staging container and volume names the way the
# operator does and comparing. Empty when no AgentPlugin produces the entry.
plugin_release_of() {
  local entry="$1" pname prelease
  case "$entry" in
    "$PLUGIN_INIT_PREFIX"* | "$PLUGIN_VOLUME_PREFIX"*) ;;
    *) return 0 ;;
  esac
  while IFS='=' read -r pname prelease; do
    [ -n "$pname" ] || continue
    if [ "$entry" = "$(plugin_entry_name "$PLUGIN_INIT_PREFIX" "$pname" "$PLUGIN_INIT_MAX_LEN")" ] ||
      [ "$entry" = "$(plugin_entry_name "$PLUGIN_VOLUME_PREFIX" "$pname" "$PLUGIN_VOLUME_MAX_LEN")" ]; then
      echo "$prelease"
      return 0
    fi
  done <<<"$plugin_releases"
}

# True for a plugin entry whose AgentPlugin belongs to another Helm release
# than the agent, which this release's re-tag cannot move and must not judge.
is_foreign_plugin() {
  local entry="$1" prelease
  case "$entry" in
    "$PLUGIN_INIT_PREFIX"* | "$PLUGIN_VOLUME_PREFIX"*) ;;
    *) return 1 ;;
  esac
  [ -n "$agent_releases" ] || return 1
  prelease="$(plugin_release_of "$entry")"
  [ -n "$prelease" ] || return 1
  ! grep -qxF "$prelease" <<<"$agent_releases"
}

# Sets matched, mismatched and skipped from a name=image listing.
inspect_template() {
  matched=0
  mismatched=""
  skipped=""

  local name image pin
  while IFS='=' read -r name image; do
    [ -n "$image" ] || continue
    is_release_image "$image" || continue
    if is_foreign_plugin "$name"; then
      skipped="${skipped}  ${name}: ${image} (AgentPlugin of another Helm release)"$'\n'
      continue
    fi
    if is_stager "$name" "$image"; then
      skipped="${skipped}  ${name}: ${image} (the operator's own image, installing the staging copier; its reference is the operator's)"$'\n'
      continue
    fi
    if is_declared_sidecar "$name"; then
      skipped="${skipped}  ${name}: ${image} (sidecar declared on the PlatformAgent; its tag is the CR's)"$'\n'
      continue
    fi
    pin="$(operator_pin_of "$image")"
    if [ -n "$pin" ]; then
      skipped="${skipped}  ${name}: ${image} (pinned by ${pin} on the operator; its tag is the pin's)"$'\n'
      continue
    fi
    matched=$((matched + 1))
    case "$image" in
      *:"$tag") ;;
      *) mismatched="${mismatched}  ${name}: ${image}"$'\n' ;;
    esac
  done <<<"$1"
}

deadline=$((SECONDS + timeout))
while true; do
  # A stale or missing read is the expected first answer, not a failure: the
  # operator reconciles asynchronously and the deploy returns before it does.
  # kubectl's own error is kept rather than discarded, because an expired
  # credential and a slow operator look identical from here until the deadline.
  listing="$(kubectl get "deployment/${deployment}" -n "$namespace" -o jsonpath="$JSONPATH" 2>"$stderr_file" || true)"
  # Errors here are not kept: a cluster without the AgentPlugin CRD, or an
  # agent no Helm release owns, reads as empty and every plugin entry counts.
  agent_releases="$(kubectl get platformagent -n "$namespace" -o jsonpath="$AGENT_RELEASE_JSONPATH" 2>/dev/null | grep -v '^$' | sort -u || true)"
  plugin_releases="$(kubectl get agentplugin -n "$namespace" -o jsonpath="$PLUGIN_RELEASE_JSONPATH" 2>/dev/null || true)"
  declared_sidecars=""
  owner="$(kubectl get "deployment/${deployment}" -n "$namespace" -o jsonpath="$OWNER_JSONPATH" 2>/dev/null | grep -v '^$' | head -n1 || true)"
  if [ -n "$owner" ]; then
    declared_sidecars="$(kubectl get "platformagent/${owner}" -n "$namespace" -o jsonpath="$DECLARED_SIDECAR_JSONPATH" 2>/dev/null | grep -v '^$' || true)"
  fi
  # Errors here are not kept either: no operator Deployment under the label
  # reads as no pins, and every companion container is judged.
  read_operator_pins "$(kubectl get deployment -n "$namespace" -l "$OPERATOR_DEPLOYMENT_SELECTOR" -o jsonpath="$OPERATOR_ENV_JSONPATH" 2>/dev/null || true)"
  inspect_template "$listing"

  if [ "$matched" -gt 0 ] && [ -z "$mismatched" ]; then
    echo "Operator applied tag ${tag} to all ${matched} release image(s) in ${deployment}."
    [ -z "$skipped" ] || printf 'Not judged, not tagged by this release:\n%s' "$skipped"
    exit 0
  fi

  if [ "$SECONDS" -ge "$deadline" ]; then
    if [ "$matched" -eq 0 ] && grep -qi 'not found' "$stderr_file"; then
      # Distinct from a template that is present but carries no release image:
      # the object may never arrive under this name. buildStatefulSet renders
      # the gateway as a StatefulSet when custom RWO storage meets multiple
      # replicas, and the CR diagnostics below would then indict a CR that is
      # fine.
      echo "::error::No Deployment ${deployment} in ${namespace} after ${timeout}s."
    elif [ "$matched" -eq 0 ]; then
      echo "::error::Found no first-party release image in ${deployment} after ${timeout}s. Read back:"
      echo "${listing:-  <nothing>}"
    else
      echo "::error::${deployment} is not running the tag ${tag} this deploy set. Still on:"
      printf '%s' "$mismatched"
    fi
    if [ -s "$stderr_file" ]; then
      echo "kubectl also reported:"
      sed 's/^/  /' "$stderr_file"
    fi
    # Three causes worth separating, and the CR tells them apart, because
    # resolveAgentImage reaches spec.deployment.tag only when
    # spec.deployment.image is set and unpinned:
    #
    #   pinned  -- a tag or digest on spec.deployment.image outranks the tag
    #   unset   -- no spec.deployment.image at all, so the operator uses its
    #              own default image and never reads the tag either
    #   neither -- the CR is fine and the operator is not: absent,
    #              crash-looping, or returning early, so the pod template was
    #              never re-rendered
    #
    # Which one it is decides the remedy printed below. Naming a pin
    # unconditionally sends the reader after a CR that is fine; blaming the
    # operator unconditionally does the reverse.
    #
    # Only the image and tag are read: DeploymentSpec also carries env with
    # literal values, and these logs are public.
    cr_listing="$(kubectl get platformagent -n "$namespace" \
      -o jsonpath='{range .items[*]}{.metadata.name}={.spec.deployment.image}={.spec.deployment.tag}{"\n"}{end}' 2>/dev/null || true)"
    pinned=""
    unset_image=""
    if [ -n "$cr_listing" ]; then
      echo "spec.deployment on the CR:"
      while IFS='=' read -r cr_name cr_image cr_tag; do
        [ -n "$cr_name" ] || continue
        echo "  ${cr_name}: image=${cr_image:-<unset>} tag=${cr_tag}"
        if [ -z "$cr_image" ]; then
          unset_image="yes"
          continue
        fi
        case "${cr_image##*/}" in
          *:* | *@*) pinned="yes" ;;
        esac
      done <<<"$cr_listing"
    fi
    echo "operator status:"
    kubectl get platformagent -n "$namespace" \
      -o jsonpath='{range .items[*]}  {.metadata.name}: {.status.phase}{"\n"}{range .status.conditions[*]}    {.type}={.status} {.reason}{"\n"}{end}{end}' || true
    if [ -n "$pinned" ]; then
      echo "An image above carries a tag or digest. That pin outranks spec.deployment.tag, the only field this deploy sets. Clear it with:"
      echo "  kubectl patch platformagent <name> -n ${namespace} --type=merge \\"
      echo "    -p '{\"spec\":{\"deployment\":{\"image\":\"<repository, no tag>\"}}}'"
    elif [ -n "$unset_image" ]; then
      echo "An image above is unset. The operator then serves its own default image and never reads spec.deployment.tag, so this deploy's tag was ignored before any pin could matter. Set the repository with:"
      echo "  kubectl patch platformagent <name> -n ${namespace} --type=merge \\"
      echo "    -p '{\"spec\":{\"deployment\":{\"image\":\"<repository, no tag>\"}}}'"
    elif ! grep -qvE '^  (plugin-|stage-)' <<<"${mismatched%$'\n'}"; then
      echo "Only plugin images are off the tag. The operator renders them from the AgentPlugin objects the chart renders from plugins.<name>.image.tag, which a re-tag that set the agent tag alone leaves behind. Move them with:"
      echo "  helm upgrade kube-agents <chart> -n ${namespace} --reset-then-reuse-values \\"
      echo "    --set plugins.<name>.image.tag=${tag}"
    else
      echo "No CR above pins or omits spec.deployment.image, so the CR is not the cause here. Read the status: an operator that is absent, crash-looping, or returning early leaves the pod template as it was."
    fi
    exit 1
  fi

  sleep "$interval"
done
