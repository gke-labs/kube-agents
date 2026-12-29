# Notes on `templates/_helpers.tpl`

These are the comments from `templates/_helpers.tpl`, moved here so they don't count against the 1 MiB limit on the Secret Helm stores each release in (#8800). Every define in the file has a section, in file order, and `tests/test_chart_helpers_docs.py` keeps it that way. Each note opens with where it sat (before the define or inside it) and the line of template code that followed it. The first emptied comment in each define points here (`doc: docs/helpers.md#<define>`). This directory is left out of the packaged chart (`.helmignore`).

## kube-agents.chart

_before the define, above:_ `{{- define "kube-agents.chart" -}}`

```text
Chart name and version, as the helm.sh/chart label value.
```

## kube-agents.labels

_before the define, above:_ `{{- define "kube-agents.labels" -}}`

```text
Common labels applied to every rendered object.

part-of is a constant, not a template value: it is the key the project-wide
footprint query selects on (-l app.kubernetes.io/part-of=kube-agents), so an
object that renders without it is invisible to every doc'd cleanup and audit
command. See the Resource labels reference page for the contract this shares
with the operator, the kustomizations, and the provisioner.
```

## kube-agents.imageRegistry

_before the define, above:_ `{{- define "kube-agents.imageRegistry" -}}`

```text
The registry prefix images built from this repo resolve under, or "" to leave
them on their public defaults. Takes the root context.
```

## kube-agents.thirdPartyImageRegistry

_before the define, above:_ `{{- define "kube-agents.thirdPartyImageRegistry" -}}`

```text
The same for images this project does not build (LiteLLM, fluent-bit,
Hindsight). Empty leaves them on their
upstream registries; it does NOT fall back to imageRegistry. That matches
third_party_registry_prefix in scripts/installer/common.sh and
local.third_party_registry in terraform/examples/full-install/main.tf, so an
empty third-party prefix means "upstream" at every layer, and an install that
mirrors everything sets both.

Takes the root context.
```

## kube-agents.imagePullSecretName

_before the define, above:_ `{{- define "kube-agents.imagePullSecretName" -}}`

```text
One global.imagePullSecrets entry, as a Secret name.

Both spellings are accepted: the bare name, so a single secret is reachable
with --set global.imagePullSecrets[0]=regcred, and the {name: x} map that
Kubernetes' own PodSpec and most charts' global.imagePullSecrets take. The map
is the shape people write first, and rendering one straight into a value gives
the Secret name "map[name:regcred]" -- which the API server accepts, the
kubelet cannot find, and nothing anywhere reports as wrong. Anything else stops
the render, because the alternative is the same silent failure by another
route.

Takes one entry, not the root context.
```

## kube-agents.imagePullSecrets

_before the define, above:_ `{{- define "kube-agents.imagePullSecrets" -}}`

```text
The pod-level imagePullSecrets block, or nothing at all when
global.imagePullSecrets is empty.

Returns the whole block including its key, so callers write
`{{- with (include "kube-agents.imagePullSecrets" .) }}{{ . | nindent N }}{{- end }}`
and an unset value adds no stray blank line. Same contract as
kube-agents.compactFields, and the same reason: every pod spec the chart
renders and the PlatformAgent CR have to agree on this, and a hand-written `if`
at each of them is one place for the next reader to forget.

Takes the root context.
```

## kube-agents.imagePullSecretNames

_before the define, above:_ `{{- define "kube-agents.imagePullSecretNames" -}}`

```text
The same names, comma-joined for the operator's IMAGE_PULL_SECRETS env var, or
the empty string when there are none -- falsy, so callers can `with` it.

Takes the root context.
```

## kube-agents.imageRepository

_before the define, above:_ `{{- define "kube-agents.imageRepository" -}}`

```text
Rewrite an image repository onto a registry prefix, keeping only the trailing
image name: quay.io/jetstack/cert-manager-webhook under "reg.example.com/m"
becomes reg.example.com/m/cert-manager-webhook. That flat layout is what
scripts/mirror_images.sh writes and what the operator assumes when it derives
the credential-proxy reference from the agent one. An empty registry returns
the repository untouched, so a default install renders byte-identically.

The trailing segment is a stand-in for the real rule. mirror_images.sh names
each destination after the images.json entry's .name, and a chart cannot read
images.json at render time, so this reproduces it by convention rather than by
lookup. An image whose inventory name differs from its trailing segment
(hindsight-postgresql is docker.io/pgvector/pgvector) cannot use this helper —
kube-agents.thirdPartyImage below takes the real name explicitly. Check 3c in
hack/check-image-inventory.sh fails the build when a rendered mirror name is
not an inventory name, which is what keeps the shortcut safe.

Takes a dict: {repository, registry}. Returns the repository only — the
PlatformAgent CR carries repository and tag in separate fields, so joining
them here would not suit every caller.
```

## kube-agents.helpersScriptPinShips

_before the define, above:_ `{{- define "kube-agents.helpersScriptPinShips" -}}`

```text
"true" when the release renders the kube-agents-helpers-script-paths admission
policy (admissionPolicy.enabled, on Kubernetes >= 1.30), else "". It is the one
guard for all three: the policy template renders under it,
platform-agent-cr.yaml sets CREDENTIAL_PROXY_SA_ROLE_WATCH_ROUTES=1,
CREDENTIAL_PROXY_UPGRADE_READINESS_WATCH_ROUTES=1,
CREDENTIAL_PROXY_LISTING_NONE_WATCH_ROUTES=1 and
CREDENTIAL_PROXY_EOD_REPORT_ROUTES=1 on the broker under it, and
kube-agents.profilePins sets the helpers entry's admissionPolicy from it. The
broker serves its sa-role-watch, upgrade-readiness watch, listing-none watch and
weekday recap routes only with those variables, and the operator renders
sa-role-watch-canary, listing-none-watch-canary and
eod-event-watcher-daily-report-canary only where that
admissionPolicy is true, so none of them is on where the profile they trust
isn't pinned. The operator also passes those variables to the broker only
while the policy is in force (kube-agents.profilePins).
```

## kube-agents.fleetAuditPinShips

_before the define, above:_ `{{- define "kube-agents.fleetAuditPinShips" -}}`

```text
"true" when the release renders the kube-agents-fleet-audit-shape admission
policy (admissionPolicy.enabled, on Kubernetes >= 1.30), else "". The policy
template renders under it, and the fleet-audit entry of kube-agents.profilePins
takes its admissionPolicy from it. While that is true and the policy is not in
force, the operator renders the built-in schedules on the fleet-audit profile
suspended and runs no AgentSchedule on the profile.
```

## kube-agents.helpersScriptPaths

_before the define, above:_ `{{- define "kube-agents.helpersScriptPaths" -}}`

```text
The helpers profile's pinned scripts, as a JSON object of script name to path in
the worker image (a2a/Dockerfile.worker puts them there). The chart's one source
of these paths: the kube-agents-helpers-script-paths admission policy renders its
CEL `pinned` map from it, the helpers profile's sa-role-watch, listing-none-watch
and eod-event-watcher-daily-report entries take their paths from it, and
kube-agents.profilePins hands it to the operator as the helpers entry's
scriptPaths. upgrade-readiness-watch is pinned ahead of the profile listing it,
so no entry by that name can point elsewhere. A path or name may not
hold a single quote: the policy's CEL quotes them with it, and the render fails.
```

## kube-agents.helpersScriptBus

_before the define, above:_ `{{- define "kube-agents.helpersScriptBus" -}}`

```text
The helpers scripts that REQUIRE the bus, as a JSON list of script names: each
one's spec.scripts entry must set bus true (AgentProfileScript.Bus, which hands
the script its worker's bus connection settings). It starts empty. profiles.yaml
renders each helpers script entry's bus from it (bus: true where listed, no key
otherwise), and kube-agents.profilePins hands it to the operator as the helpers
entry's scriptBus, which the operator requires of the live profile. Every name
here must also be in kube-agents.helpersScriptBusAllowed
(kube-agents.helpersScriptBusRequiredAllowed fails the render otherwise), and
the rule across releases is a condition: a name may be required in release R
only if release R-1's policy already admits bus on it, because it is allowed in
R-1 or R-1 has no bus check (a release before this one). The usual case: allow
a name one release before requiring it. Removal runs the other way: drop a name
from required in release K and from allowed in K+1; dropping both at once
breaks a rollback. The procedure for the release R that first requires a name:
its upgrade fragment says that an install skipping release R-1 meets the same
refusal, so upgrade through R-1 (as upgrade.md's 0.57.0 and 0.62.0 skip notes
do). A script opts in by its name here, never by a bus: true written by hand. A
convenience, not a boundary: a script can read the pod's bus token either way,
so the pin keeps the profile to the chart's declared intent and contains no
script.
```

## kube-agents.helpersScriptBusAllowed

_before the define, above:_ `{{- define "kube-agents.helpersScriptBusAllowed" -}}`

```text
The helpers scripts ALLOWED the bus, as a JSON list of script names: a
spec.scripts entry may set bus true only where this names it. It starts empty.
The kube-agents-helpers-script-paths admission policy renders its CEL busAllowed
from it, and kube-agents.profilePins hands it to the operator as the helpers
entry's scriptBusAllowed. The policy allows and the operator requires: a name
may be required in release R only if release R-1's policy already admits bus on
it (allowed in R-1, or R-1 has no bus check, a release before this one), so
neither an upgrade nor a rollback meets a profile the other release's policy
refuses. The usual case: a name moves into this list one release before
kube-agents.helpersScriptBus. To remove one, drop it from
kube-agents.helpersScriptBus in release K and from this list in K+1; dropping
both at once breaks a rollback. A name may
not hold a single quote: the policy's CEL quotes it with one, and the render
fails.
```

## kube-agents.helpersScriptBusRequiredAllowed

_before the define, above:_ `{{- define "kube-agents.helpersScriptBusRequiredAllowed" -}}`

```text
Renders nothing, and fails the render where kube-agents.helpersScriptBus names a
script kube-agents.helpersScriptBusAllowed doesn't: the policy would refuse the
chart's own profile. kube-agents.profilePins, the helpers profile and the
helpers admission policy each include it, so a release that requires a name
before allowing it can't render, whichever of them ships.
```

## kube-agents.helpersProfileShips

_before the define, above:_ `{{- define "kube-agents.helpersProfileShips" -}}`

```text
"true" when profiles.yaml renders the helpers AgentProfile (platformAgent.enabled
and profiles.helpers.enabled), else "". profiles.yaml and kube-agents.profilePins
both read it: the operator's pins carry its value as the helpers entry's
profileShips, true exactly where the chart ships the profile.
```

## kube-agents.profilePins

_before the define, above:_ `{{- define "kube-agents.profilePins" -}}`

```text
The pins of the profiles gated built-in rows run on, as one compact JSON object
keyed by profile name: operator-deployment.yaml sets it, always, as the
operator's KUBE_AGENTS_PROFILE_PINS (it replaced HELPERS_PROFILE_IMAGE_REPOSITORIES).
"helpers", present always: the admission policy can pin a hand-made helpers
profile even where the chart ships none. The helpers entry:
  admissionPolicy  true where kube-agents.helpersScriptPinShips holds, else false
  profileShips     true where kube-agents.helpersProfileShips holds, else false
  images           {harness, persona}: kube-agents.helpersProfileImageRepositories,
                   the repositories the admission policy pins
  scriptsOnly      true
  tools            "none"
  scriptPaths      kube-agents.helpersScriptPaths
  scriptBus        kube-agents.helpersScriptBus (required)
  scriptBusAllowed kube-agents.helpersScriptBusAllowed
The operator withholds a gated row whose profile has no entry, or whose entry's
admissionPolicy or profileShips is false, or whose live profile doesn't match the
entry. An entry with no scriptBus or scriptBusAllowed is an older chart's: once
admissionPolicy and profileShips pass, the operator withholds the row with no
condition until the chart catches up. A null list is malformed.
entry. While the helpers entry's admissionPolicy is true, the operator passes the
broker's helper route switches, and runs AgentSchedules on the helpers profile,
only while the kube-agents-helpers-script-paths policy is in force; with no
document at all, a malformed one, no helpers entry or an older chart's (no
scriptBus or scriptBusAllowed), it passes no switch and runs none, and the
condition names why. Where admissionPolicy is false it passes no switch, and runs those
schedules as it would without the policy unless spec.deployment.env sets a
switch.
"fleet-audit", present always, whether or not profiles.fleetAudit.enabled (its
admission policy renders either way, and pins a hand-made fleet-audit profile):
  admissionPolicy  true where kube-agents.fleetAuditPinShips holds, else false
  images           {harness, persona}: kube-agents.fleetAuditProfileImageRepositories,
                   the repositories the kube-agents-fleet-audit-shape policy pins
While its admissionPolicy is true, the operator runs AgentSchedules on the
fleet-audit profile only while that policy is in force; with a malformed
document, or no fleet-audit entry, it runs none. Where admissionPolicy is
false, or the operator has no document at all (an install made without the
chart, which renders no fleet-audit policy), they run as they would without
the policy.
```

## kube-agents.thirdPartyImage

_before the define, above:_ `{{- define "kube-agents.thirdPartyImage" -}}`

```text
A complete third-party image reference: mirrored installs pull <prefix>/<name>:<tag>
with any @sha256 digest dropped — `make mirror-images` pushes by tag, and a
copy made by its docker fallback has another digest, so keeping it would break
those mirrored pulls — while unmirrored installs pull the inventory's full pin,
digest and all.

`name` is the images.json entry name, which is what mirror_images.sh names the
destination; it defaults to the repository's trailing segment, the common case
where the two agree. Passing it explicitly is what lets an image like
hindsight-postgresql (docker.io/pgvector/pgvector) render correctly under a
mirror.

The tag may be an integer, which the values schema allows: `--set` gives an
int64 and a values file a float64, which toString would write as 2.0261201e+07,
so a float64 is written as the whole number it is (the schema refuses any other
number).

Takes a dict: {repository, tag, name (optional), root (the root context)}.
```

## kube-agents.profileImage

_before the define, above:_ `{{- define "kube-agents.profileImage" -}}`

```text
A shipped profile's persona or worker image, as JSON {ref, pinned, reason}.
ref is repository:tag@sha256:<digest> when every condition holds, else
repository:tag as before:
- the chart carries release-digests.yaml (the release stamp writes it; main
  has none), its appVersion is the chart's, and its `images` is a map (a file
  whose `images` is anything else pins nothing rather than failing the
  render);
- it records a sha256 digest for `name`;
- the profile sets no tag of its own, and the tag in effect
  (platformAgent.deployment.image.tag, else appVersion) is appVersion exactly;
- the repository is the chart's default, ghcr.io/gke-labs/kube-agents/<name>;
- under global.imageRegistry, global.imageRegistryKeepsDigest is not false
  (the repository is rewritten to the mirror and the digest kept).
The digests come from a chart file, never values, so a --set cannot hand the
chart a digest. reason says, when not pinned, the first condition that failed.

Takes a dict: {root, repository, tag, name}.
```

## kube-agents.profileImagePin

_before the define, above:_ `{{- define "kube-agents.profileImagePin" -}}`

```text
The kubeagents.x-k8s.io/image-pin annotation's text for one profile: for each
of its images (kube-agents.profileImage results), "pinned by digest" or
"by tag (<reason>)", joined by "; ".

Takes a dict: {images}, a map of role (persona, worker) to profileImage result.
```

## kube-agents.releaseImageSibling

_before the define, above:_ `{{- define "kube-agents.releaseImageSibling" -}}`

```text
An image built and released beside another: the reference with the trailing
name swapped for `name`, its digest dropped (a digest cannot name another
repository's manifest) and its tag kept, or :latest when it has none. The
chart's copy of deriveImageFromOperator in
k8s-operator/internal/controller/manifest_helpers.go; keep the two in step.
Only the last path segment is read for the tag, so a registry host with a
port keeps its colon.

Takes a dict: {image, name}.
```

## kube-agents.cleanupHookImage

_before the define, above:_ `{{- define "kube-agents.cleanupHookImage" -}}`

```text
The pre-delete cleanup hook's image (templates/platform-agent-cr-cleanup.yaml).

With platformAgent.cleanupHook.image empty, the default, it is the a2a-worker
image the operator resolves for session pods, so the hook pulls an image the
install already runs. The rule is a2aReleaseImage in
k8s-operator/internal/controller/platformagent_a2a_manifests.go, with
defaultPlatformAgentImage (manifest_helpers.go) and the pod-spec discovery in
cmd/main.go, read from the environment this chart gives the operator; keep
them in step.

The environment: the chart sets OPERATOR_IMAGE (operator.image under
global.imageRegistry, at operator.image.tag, else Chart.appVersion) and
PLATFORM_AGENT_IMAGE (the same from platformAgent.deployment.image).
An operator.extraEnv entry of either name comes after the chart's in the
container and replaces it, an empty value included; the last entry of a name
wins. With both empty the operator reads its own image from its pod spec,
which is the chart's operator image.

1. A2A_WORKER_IMAGE in operator.extraEnv, when it is not empty, as written.
2. OPERATOR_IMAGE with the trailing name swapped for a2a-worker
   (kube-agents.releaseImageSibling), when it is not empty and names a tag.
3. The same swap on PLATFORM_AGENT_IMAGE, when it is not empty.
4. The same swap on the OPERATOR_IMAGE that names no tag, which gives :latest.

An operator.extraEnv entry that takes its value from valueFrom, under any of
the three names, has no value a render can read. It reads as an empty value,
which can differ from what the operator gets: an install that sets one of the
three names that way sets cleanupHook.image as well.

repository and tag set together name an image this project does not build. It
renders as the hook's image did before the default was first-party: under
global.thirdPartyImageRegistry, at that tag, ahead of every rung above. A
`helm upgrade --reuse-values` from a release whose default was
docker.io/alpine/k8s carries that repository and its tag, and renders them
unchanged through this branch. One key set without the other fails the render:
a tag alone was a tag of the earlier default image and names no a2a-worker, a
repository alone has no tag to pull, and either would only show at uninstall,
as a hook that cannot pull.

Takes the root context.
```

## kube-agents.a2aBusImageDefaults

_before the define, above:_ `{{- define "kube-agents.a2aBusImageDefaults" -}}`

```text
The A2A NATS bus's four image pins, the same as values.yaml's a2aBus.images: what
kube-agents.a2aBusImage falls back to when the release's values carry no a2aBus key.
`helm upgrade --reuse-values` from a release before the key renders this chart against
that release's values, so the key is absent there, and skipping the four would leave the
operator on its compiled Docker Hub defaults, which on a mirrored install is the one pull
an admission policy refuses. A second copy of the pins, so hack/check-image-inventory.sh
renders the chart without a2aBus and holds this copy to images.json; keep it in step with
values.yaml.
```

## kube-agents.a2aBusImage

_before the define, above:_ `{{- define "kube-agents.a2aBusImage" -}}`

```text
One A2A NATS bus image reference for the operator's environment: a2aBus.images.<key>'s
repository and tag, each falling back to kube-agents.a2aBusImageDefaults when the values
carry none, rendered through kube-agents.thirdPartyImage, so a mirrored install pulls
<prefix>/<name>:<tag> and an unmirrored one the full pin, digest included.

Takes a dict: {root (the root context), key (nats, natsBox, configReloader or
prometheusExporter)}.
```

## kube-agents.a2aBusHopImageDefaults

_before the define, above:_ `{{- define "kube-agents.a2aBusHopImageDefaults" -}}`

```text
The NATS server versions a bus upgrade steps through, the same as values.yaml's
a2aBus.hopImages: what kube-agents.a2aBusHopImages falls back to when the release's
values carry none (a `helm upgrade --reuse-values` from before the key). Keep it in step
with values.yaml and images.json; hack/check-image-inventory.sh holds this copy to
images.json through a render without a2aBus.
```

## kube-agents.a2aBusHopImages

_before the define, above:_ `{{- define "kube-agents.a2aBusHopImages" -}}`

```text
A2A_NATS_HOP_IMAGES: comma-separated version=image pairs, one per a2aBus.hopImages entry
(kube-agents.a2aBusHopImageDefaults where the values carry none), each image rendered
through kube-agents.thirdPartyImage with the entry's images.json name, so a mirrored
install pulls <prefix>/<name>:<tag>, the copy `make mirror-images` writes, and an
unmirrored one the full pin.
```

## kube-agents.a2aGatewayPodPolicyEnabled

_before the define, above:_ `{{- define "kube-agents.a2aGatewayPodPolicyEnabled" -}}`

```text
Whether the chart renders the A2A gateway's pod admission policy
(templates/a2a-gateway-pod-admission-policy.yaml): the admission-policy values gate,
on a cluster where ValidatingAdmissionPolicy is v1. The template renders on this, and
the operator's A2A_GATEWAY_POD_POLICY is set from it, so an operator feature gated on
that signal cannot be on where the policy is not rendered.
```

## kube-agents.agentScheduleCreatorPolicyEnabled

_before the define, above:_ `{{- define "kube-agents.agentScheduleCreatorPolicyEnabled" -}}`

```text
Whether the chart renders the AgentSchedule creator admission policy
(templates/agentschedule-creator-admission-policy.yaml): the admissionPolicy
values gate, on Kubernetes >= 1.30, where ValidatingAdmissionPolicy is v1. The
operator Deployment sets A2A_AGENTSCHEDULE_CREATOR_POLICY from the same helper,
and the operator admits no user schedule without it (CreatorPolicyMissing).
```

## kube-agents.a2aDispatcherJobPolicyEnabled

_before the define, above:_ `{{- define "kube-agents.a2aDispatcherJobPolicyEnabled" -}}`

```text
Whether the chart renders the A2A dispatcher's Job admission policy
(templates/a2a-dispatcher-job-admission-policy.yaml): the same condition, and
on an upgrade, its param kind's CRD (DispatchJobTemplate) already installed.
`helm upgrade` never applies crds/, and a policy naming a kind the API server
doesn't serve refuses every Job in the profile namespace; left out, the
operator's A2A_DISPATCHER_JOB_POLICY (set from this helper) is too, and
unattended tasks have no worker (they are refused no-worker) until crds/ is applied (upgrade.sh does) and
the release upgraded again. `lookup` is empty under `helm template`, which is
no upgrade, so the template renders there as on a fresh install.
```

## kube-agents.operatorFlagEnv

_before the define, above:_ `{{- define "kube-agents.operatorFlagEnv" -}}`

```text
The operator flags the chart sets from first-class values, as a YAML env list (empty when
every default stands). operator-deployment.yaml renders it ahead of operator.extraEnv, and the
quota preflight reads it ahead of extraEnv, so the two agree on which flags are set. A flag
operator.extraEnv already names is left out: extraEnv wins either way, and leaving it out
keeps the container's env free of a duplicate name. `| default dict` because
`helm upgrade --reuse-values` renders against a release that predates operator.mcpServer or
operator.profileDispatcher.
```

## kube-agents.a2aNATSExporterRendered

_before the define, above:_ `{{- define "kube-agents.a2aNATSExporterRendered" -}}`

```text
Whether the A2A bus's pods carry the NATS exporter sidecar, so its PodMonitoring and
scrape-alert job render: "true" unless the operator omits the sidecar, which it does when
A2A_NATS_IMAGE is set and A2A_NATS_EXPORTER_IMAGE is not (a2aNATSExporterOmitted). The
chart sets both on every render (kube-agents.a2aBusImage, from a2aBus.images or its own
defaults, so a release whose values have no a2aBus key counts as set too), so the sidecar is
omitted only when operator.extraEnv clears the exporter's and leaves the bus image set, or
sets the bus image alone (then the chart's exporter pin stays out: a2aBusExporterFromChart). An entry
counts as set when it has a non-empty value or a valueFrom, and the last entry for a name
wins, as it does in the operator container's env (operator-deployment.yaml appends extraEnv
after the chart's own): a later empty entry clears an earlier one. Without the sidecar the
scrape would only ever read down.
```

## kube-agents.a2aBusExporterFromChart

_before the define, above:_ `{{- define "kube-agents.a2aBusExporterFromChart" -}}`

```text
Whether the chart's own A2A_NATS_EXPORTER_IMAGE pin renders (operator-deployment.yaml).
operator.extraEnv that sets A2A_NATS_IMAGE and not A2A_NATS_EXPORTER_IMAGE is the mirrored
install from before the exporter existed, which the operator serves without the exporter
sidecar (a2aNATSExporterOmitted); the chart's pin would re-add the sidecar from an image
that mirror may not hold, so it stays out there. An entry counts as set when it has a
non-empty value or a valueFrom, and the last entry for a name wins, as in the container's
env.
```

## kube-agents.webConsoleCRPolicyEnabled

_before the define, above:_ `{{- define "kube-agents.webConsoleCRPolicyEnabled" -}}`

```text
Whether the web console's PlatformAgent policy renders: the admissionPolicy values
gate, on Kubernetes >= 1.30, where the console's ServiceAccount and its Role on the
CR render (webConsole.enabled and webConsole.environment.enabled).
```

## kube-agents.hindsightEnabled

_before the define, above:_ `{{- define "kube-agents.hindsightEnabled" -}}`

```text
Whether the Hindsight memory store renders. hindsight.enabled is a tri-state:
true and false are answers, and null (the default) follows the agent's memory
provider — the providers that need the Hindsight API get it, everything else
does not, so an install cannot select hindsight memory and silently receive
no store.
```

## kube-agents.hindsightAdditionalEgress

_before the define, above:_ `{{- define "kube-agents.hindsightAdditionalEgress" -}}`

```text
hindsight.api.networkPolicy.additionalEgress as NetworkPolicyEgressRule items,
one YAML list. The values take the shape of spec.networkPolicy.additionalEgress
on the PlatformAgent CR -- to[].cidr with an optional to[].except, and
ports[].protocol / ports[].port -- so an install that already names a peer for
the agent's gateway policy writes the same thing here. Peers are CIDR blocks
only, as the CR's are, and values.schema.json bounds them the way the CRD
does. The schema admits what the CRD admits, so each peer also goes through
openaiCompatibleCIDRRefusal, the check the gateway's egressCIDRs take (the
operator's own check on those upstream CIDRs): a malformed address, an
IPv4-mapped IPv6 block, a peer in a link-local range or inside fd20:ce::/48
fails the render rather than rendering as the whole internet or a path to
the metadata server. A bare address, as a peer or an except, is written out
as a /32 or /128, as the operator canonicalises one on the CR; the
NetworkPolicy API rejects an ipBlock without a prefix. An except is widened
but not checked: one outside its peer is rejected by the API server, as the
values comment says. A rule without ports opens every port to its peers,
which is the NetworkPolicy API's own reading of it.
```

## kube-agents.proxyEgressRules

_before the define, above:_ `{{- define "kube-agents.proxyEgressRules" -}}`

```text
platformAgent.proxy.egress as NetworkPolicyEgressRule items, one YAML list,
for a policy the chart renders (the token minter's). The entries are written
as given: values.schema.json holds the list to the rules the PlatformAgent
CRD holds spec.proxy.egress to (a peer in every rule, the /12 and /48 floors,
a port from 1 to 65535, TCP, UDP or SCTP), so what reaches this helper is
what the operator reads for the policies it manages. A bare address, as a
peer or an except, is written out as a /32 or /128, as the operator
canonicalises one; the NetworkPolicy API rejects an ipBlock without a prefix.
The pattern is not an address parser: a malformed address it lets through,
and an except that is not inside its peer, are written as given and the API
server refuses the policy, where the operator drops such an entry. One kind
of peer the pattern admits fails here, because the API server would take it:
an IPv6 peer or except whose first group is zero (0000::/16). That range holds the
IPv4-mapped blocks, which the operator rewrites as the IPv4 block they map
and then holds to the IPv4 floor; they have many spellings, and no proxy
listens in the rest of the range.
Takes the list.
```

## kube-agents.cidrWithHostPrefix

_before the define, above:_ `{{- define "kube-agents.cidrWithHostPrefix" -}}`

```text
A CIDR as written, or a bare address with its host prefix appended: /32 for
IPv4, /128 for IPv6. The NetworkPolicy API rejects an ipBlock without a
prefix, and the operator canonicalises a bare address on the CR the same way.
Takes the value; returns the string, trimmed.
```

## kube-agents.platformAgentPodMonitoring

_before the define, above:_ `{{- define "kube-agents.platformAgentPodMonitoring" -}}`

```text
Whether the agent's PodMonitorings render, the gateway's and the credential
broker's. platformAgent.podMonitoring is a
tri-state: true and false are answers, and null (the default) follows the
cluster — the PodMonitoring API is served where GKE Managed Prometheus is
installed and nowhere else, so an install on a cluster without it takes no
object it cannot apply. helm template alone has no cluster to ask: pass
--api-versions monitoring.googleapis.com/v1/PodMonitoring to see the default
render, or --validate to ask the cluster the kubeconfig points at.
```

## kube-agents.litellmPodMonitoring

No notes.

## kube-agents.hindsightPodMonitoring

No notes.

## kube-agents.nonEmptyStringMap

_before the define, above:_ `{{- define "kube-agents.nonEmptyStringMap" -}}`

```text
Filters a string map to keys carrying a non-null, non-empty string value, fails
when an entry is a non-string (such as a nested map created by unescaped dots in
helm --set), and renders the result as YAML (or empty string when nothing
survives). Shared by the platform agent's service-account template, platform-agent-cr.yaml, and
litellm.yaml so layered values files that clear an inherited annotation key with
null or "" keep ServiceAccount ownership and rendered annotations consistent.
```

## kube-agents.podMonitoringTriState

_before the define, above:_ `{{- define "kube-agents.podMonitoringTriState" -}}`

```text
The tri-state behind every PodMonitoring knob: null follows the cluster, true
and false decide. Takes a dict with "explicit" (the value) and "Capabilities".
```

## kube-agents.platformAgentServiceMonitor

_before the define, above:_ `{{- define "kube-agents.platformAgentServiceMonitor" -}}`

```text
Whether the agent's ServiceMonitors render. platformAgent.serviceMonitor is a
tri-state: true and false are answers, and null (the default) follows the
cluster — the ServiceMonitor API is served where Prometheus Operator is
installed. Pass --api-versions monitoring.coreos.com/v1/ServiceMonitor to helm
template to see the default render.
```

## kube-agents.platformAgentVMPodScrape

_before the define, above:_ `{{- define "kube-agents.platformAgentVMPodScrape" -}}`

```text
Whether the agent's VMPodScrapes render. platformAgent.vmPodScrape is a
tri-state: true and false are answers, and null (the default) follows the
cluster — the VMPodScrape API is served where VictoriaMetrics Operator is
installed. Pass --api-versions operator.victoriametrics.com/v1beta1/VMPodScrape
to helm template to see the default render.
```

## kube-agents.otlpEndpoint

_before the define, above:_ `{{- define "kube-agents.otlpEndpoint" -}}`

```text
The OTLP/HTTP collector base URL for the chart's own consumers (the LiteLLM exporter).

Unset means the GKE Managed OpenTelemetry collector, which is what these consumers have
always used. The operator has a richer answer available — it can discover a collector at
reconcile time — but Helm renders once, before any of that, so it keeps the historical
default rather than guessing.
```

## kube-agents.otlpCollectorNamespace

_before the define, above:_ `{{- define "kube-agents.otlpCollectorNamespace" -}}`

```text
The namespace to open OTLP egress to, for the LiteLLM NetworkPolicy.

A namespaceSelector cannot be derived at reconcile time the way the agent's endpoint can:
it has to be right when the policy is applied. So it comes from telemetry.collectorNamespace
when given, and otherwise from the endpoint host, which is a cluster-local Service name in
the case this feature exists for (<svc>.<ns>.svc.cluster.local, or the shortened <svc>.<ns>).

Anything else — an external vendor endpoint, a bare hostname — has no namespace to open,
and what the static policy does then follows the operator's dynamic copy. With
litellm.otel on, this renders "" and the caller emits no OTLP rule: the exporter goes out
over the port-443 rule, which kube-agents.litellmOTLPPortCheck has already made sure is
where the endpoint listens, and a made-up namespaceSelector would open 4317/4318 to a
namespace nothing exports to. With litellm.otel off (the default) there is no LiteLLM
exporter, and the rule keeps the shipping gke-managed-otel default rather than changing
a policy over an egress rule nothing uses.

Only the static litellm-policy render calls this. On the default install the operator
owns the policy and resolves the namespace at reconcile time from the CR.
```

## kube-agents.otlpEndpointHostPort

_before the define, above:_ `{{- define "kube-agents.otlpEndpointHostPort" -}}`

```text
The host[:port] of telemetry.otlpEndpoint: scheme and path stripped, nothing else.
```

## kube-agents.otlpEndpointHost

_before the define, above:_ `{{- define "kube-agents.otlpEndpointHost" -}}`

```text
The host of telemetry.otlpEndpoint, parsed exactly the way the operator's
otlpCollectorNamespace (k8s-operator, platformagent_manifests.go) parses the same value
when it builds the dynamic policy: exact lowercase scheme prefixes, cut at the first "/",
then at the first ":". The two renders have to reach the same verdict about the same
endpoint, so this deliberately inherits the operator's blind spots rather than being
smarter than it — a bracketed IPv6 literal cuts at its first colon and reads as external
on both sides, a query string stays in the last label on both sides. Anything this leaves
unreadable is refused by kube-agents.litellmOTLPPortCheck instead of guessed at.
```

## kube-agents.otlpEndpointIsClusterLocal

_before the define, above:_ `{{- define "kube-agents.otlpEndpointIsClusterLocal" -}}`

```text
"true" when telemetry.otlpEndpoint names an in-cluster Service, "" otherwise — the one
place that heuristic lives, so the namespace helper and the port check cannot drift.

Only two shapes are an in-cluster Service: exactly <svc>.<ns>, or <svc>.<ns>.svc[...].
Anything with a third label that is not "svc" is a public DNS name, and reading its
second label as a namespace would quietly open egress to a namespace named "vendor".
```

## kube-agents.litellmOTLPPortCheck

_before the define, above:_ `{{- define "kube-agents.litellmOTLPPortCheck" -}}`

```text
Fails the render when the LiteLLM OTLP exporter points at an external host that
litellm-policy cannot reach, whoever renders that policy.

Neither copy of the policy has a rule for an external host except port 443, and with no
collector namespace configured the operator emits no OTLP rule at all for an endpoint
that is not an in-cluster Service. So an external endpoint on any other port (an OTLP
vendor's 4317/4318 ingress, say) renders green and exports nothing, and the only signal
is an operator log line. This catches it at render time. Renders nothing; it is
included unconditionally and acts only when litellm.otel is on — the check is about
LiteLLM's exporter, which does not exist otherwise — and litellm.networkPolicy is on,
since with it off nothing blocks. An explicit telemetry.collectorNamespace is the user
asserting the collector is in-cluster whatever its host looks like (an IP literal, a
bare Service name), and both renders then open 4317/4318 to that namespace, so the
check stands aside for it. It also stands aside for an in-cluster host on a port other
than 4317/4318, on purpose: the URL carries the Service port and the policy sees the
targetPort, so a Service mapping 9999 to 4318 works and a fail there would be wrong.

Two host shapes are refused even on 443, because the 443 rule excepts private ranges
and they are decidable at render time: an IP literal inside a range that render's 443
rule excepts, and a single-label hostname, which resolves through the Pod's search
domain to a Service in its own namespace. Both are in-cluster collectors in disguise,
and telemetry.collectorNamespace is the remedy, as it was before this check existed.
The two rules except different ranges — the static copy the three RFC 1918 blocks and
nothing over IPv6, the operator's those plus CGNAT and link-local space, and over IPv6
unique-local, link-local and multicast — so the check refuses exactly what the rule it
is standing in for does not reach, and nothing else: a loopback literal is excepted by
neither and renders. A DNS name that happens to resolve to private space is not
decidable here, and the docs say so.
```

_inside the define, above:_ `{{- $crAnnotations := .Values.platformAgent.annotations | default dict -}}`

```text
The switches that leave LiteLLM unselected, in every render, so that nothing blocks:
litellm.networkPolicy=false stops both renders; on the operator-owned render the CR's
spec.networkPolicy.enabled=false and the enable-litellm-network-policy: "false"
annotation each delete the managed copy. On that render a collector namespace
supplied through platformAgent.annotations counts the same as
telemetry.collectorNamespace, because the operator opens 4317/4318 to it; the static
render reads only the value, so there the annotation opens nothing and does not count.
```

_inside the define, above:_ `{{- $optOutAnnotation := get $crAnnotations "kubeagents.x-k8s.io/enable-litellm-network-policy" | toString | trim | lowe`

```text
The operator reads both annotations trimmed, and the opt-out case-insensitively.
```

_inside the define, above:_ `{{- $checkApplies := and .Values.litellm.otel .Values.litellm.networkPolicy (not $crOptOut) -}}`

```text
Everything below, the namespace validations included, is about LiteLLM's exporter
being blocked by litellm-policy, so all of it stands aside when there is no exporter
or no policy that selects LiteLLM: a mistyped namespace with the exporter off blocks
nothing, and failing the render for it would cite a rule that serves no traffic.
```

_inside the define, above:_ `{{- $namespaceNamePattern := "^[a-z0-9]([-a-z0-9]{0,61}[a-z0-9])?$" -}}`

```text
Both namespace routes are checked as a namespace name, a lowercase RFC 1123 label.
That is tighter than the label-value rule the operator applies to the annotation,
deliberately: a value the operator discards would stand this check aside and open
nothing, and a value it keeps that no namespace can be called (Obs_NS is a valid label
value) would open 4317/4318 to a namespace that cannot exist. Either way the exporter
is blocked, and either way the render is the place to say so.
```

_inside the define, above:_ `{{- $collectorNamespaceValue := (.Values.telemetry | default dict).collectorNamespace | default "" | toString | trim -}}`

```text
The value route gets the same validation: an invalid namespace would stand this check
aside, be stamped on the CR, and select nothing in either render.
```

_inside the define, above:_ `{{- if and (contains "://" $endpoint) (not (or (hasPrefix "http://" $endpoint) (hasPrefix "https://" $endpoint))) -}}`

```text
A scheme this parser does not strip (grpc://, or HTTP:// in capitals) would leave a
hostport with no port to read and pass as an implicit 443. LiteLLM's exporter speaks
OTLP/HTTP over http:// or https://, so anything else is refused here rather than
waved through.
```

_inside the define, above:_ `{{- $afterHost := regexReplaceAll "^\\[[^\\]]*\\]" $hostport "" -}}`

```text
The port is whatever follows the first ":" once a bracketed IPv6 literal is set aside,
and it has to be all digits. Userinfo, a query string, or a fragment in the authority
would leave the port unreadable (and the operator would read the host differently),
so those are refused too rather than passed as an implicit 443.
```

_inside the define, above:_ `{{- $rfc1918Prefixes := "10\\.|192\\.168\\.|172\\.(1[6-9]|2[0-9]|3[01])\\." -}}`

```text
The prefixes each render's 443 rule excepts, and only those: RFC 1918 in the static
copy (litellm.yaml); RFC 1918, CGNAT and link-local in the operator's
(platformagent_manifests.go). Change one alongside its rule.
```

_inside the define, above:_ `{{- $privateIPv6 := and $operatorOwned (regexMatch "^\\[(?i:f[cd]|fe[89ab]|ff)" $hostport) -}}`

```text
The operator's ::/0 peer excepts fc00::/7, fe80::/10 and ff00::/8, all decidable off
a bracketed literal's first hextet. The static copy has no IPv6 peer at all, and
refuses every IPv6 literal further down.
```

_inside the define, above:_ `{{- $singleLabel := and (not (contains "." $host)) (not (hasPrefix "[" $hostport)) -}}`

```text
A bracketed IPv6 literal cuts to "[…" with no dot; it is not a single-label host.
```

_inside the define, above:_ `{{- if and (hasPrefix "[" $hostport) (not $operatorOwned) -}}`

```text
The static copy's 443 rule has an IPv4 peer only; the operator's adds ::/0.
```

## kube-agents.openaiCompatibleEgress

_before the define, above:_ `{{- define "kube-agents.openaiCompatibleEgress" -}}`

```text
The egress litellm-policy needs for an openai_compatible server, as the compact JSON the
operator reads from the kubeagents.x-k8s.io/litellm-upstream-egress annotation, or ""
when the policy's port-443 rule already reaches the server. The static policy in
litellm.yaml renders its rule from the same string, so the two copies cannot disagree.

Read off litellm.openaiCompatible.apiBase, first match wins:
- An in-cluster Service (<svc>, <svc>.<ns>.svc, or <svc>.<ns>.svc.cluster.local; a bare
  <svc> is the release's own namespace, the way kubectl prints it) is
  {"namespace":"<ns>","port":<targetPort>}. A two-label <a>.<b> is a hostname here, not
  <svc>.<ns> as the OTLP lookup reads it: public endpoints such as openrouter.ai have no
  longer name, and reading "ai" as a namespace would open egress to it. The pod's port,
  not the URL's: NetworkPolicy matches after the Service has translated the address, so
  the Service port opens nothing.
- Otherwise a non-empty egressCIDRs is {"cidrs":[...],"port":<the URL's port>}.
- Otherwise a host on port 443 that is not a private or IPv6 literal needs no rule: it
  leaves over the port-443 rule, which reaches public addresses. A hostname that
  resolves to a private address is not decidable here; egressCIDRs is the remedy.
- Anything else fails: a NetworkPolicy cannot name a DNS name, and both copies of the
  443 rule except private space (the static one has no IPv6 peer at all).

Every refusal is a fail naming the value. One shape it cannot judge: a two-label host on
443 may be a public endpoint or a short in-cluster Service name, so it renders with no
rule and NOTES.txt warns. Callers include it only when litellm.modelProvider is
openai_compatible.
```

_inside the define, above:_ `{{- $maxCIDRs := 50 -}}`

```text
The operator's cap on the annotation's cidrs list (maxLiteLLMUpstreamCIDRs).
```

_inside the define, above:_ `{{- if or (empty $host) (regexMatch "[?#@]" $hostport) (and $afterHost (not (regexMatch "^:[0-9]+$" $afterHost))) -}}`

```text
Userinfo, a query or a fragment in the authority would leave the host and port
unreadable, and anything after the host other than :<digits> is not a port.
```

_inside the define, above:_ `{{- $namespace = index $labels 1 -}}`

```text
A trailing dot is the absolute spelling of the same name.
```

_inside the define, above:_ `{{- if and (not $namespace) (not $ipv4) (not $bracketed) (regexMatch "\\.(svc|cluster\\.local)\\.?$" $host) -}}`

```text
A host ending in .svc or .cluster.local that is not <svc>.<ns>.svc[.cluster.local]
is an in-cluster name with a part missing or extra (vllm.svc has no namespace).
It would otherwise pass as a public hostname and get no rule, so it is refused.
```

_inside the define, above:_ `{{- $privateIPv4 := and $ipv4 (regexMatch "^(10\\.|192\\.168\\.|172\\.(1[6-9]|2[0-9]|3[01])\\.|169\\.254\\.|100\\.(6[4-9`

```text
RFC 1918, CGNAT and link-local: the ranges the operator's 443 rule excepts.
```

_inside the define, above:_ `{{- $serviceHint := "" -}}`

```text
<a>.<b> is a hostname here, but it is also the short form of an in-cluster
Service, so a mistaken Service gets the hint. Not when <b> is already "svc":
that host is missing its namespace, and appending .svc would not fix it.
```

_inside the define, above:_ `{{- if not (or (kindIs "invalid" $values.targetPort) (empty $values.targetPort)) -}}`

```text
Any host that is not a Service ignores targetPort, so a set one means a Service was meant.
```

## kube-agents.openaiCompatibleCIDRRefusal

_before the define, above:_ `{{- define "kube-agents.openaiCompatibleCIDRRefusal" -}}`

```text
Why one litellm.openaiCompatible.egressCIDRs entry may not be rendered, or "" when it
may. The operator refuses the same entries when it reads the annotation
(litellmUpstreamCIDRRefusal), so a list the render accepts is one the operator keeps
rather than drops with a log line: CIDR notation, no broader than /12 (IPv4) or /48
(IPv6), not overlapping the link-local ranges 169.254.0.0/16 and fe80::/10, not inside
fd20:ce::/48 (the metadata server's IPv6 address is fd20:ce::254), and not an
IPv4-mapped IPv6 block, which the operator reads as the IPv4 block it maps.

Takes the trimmed entry.
```

_inside the define, above:_ `{{- $minIPv4Prefix := 12 -}}`

```text
The operator's floors (minIPv4CIDRPrefix, minIPv6CIDRPrefix).
```

_inside the define, above:_ `{{- if regexMatch "^(0|[1-9][0-9]{0,2})(\\.(0|[1-9][0-9]{0,2})){3}$" $address -}}`

```text
No leading zeros in an octet: Go's parser, and so the operator, refuses them.
```

_inside the define, above:_ `{{- $secondOctetSpan := 1 -}}`

```text
How many second-octet values the prefix spans; 1 at /16 and narrower.
```

_inside the define, above:_ `{{- $elided := int (sub $ipv6Hextets (add (len $head) (len $tail))) -}}`

```text
The zero hextets "::" stands for; none without it, at least one with it.
```

## kube-agents.compactFields

_before the define, above:_ `{{- define "kube-agents.compactFields" -}}`

```text
Renders a dict of optional CR fields as YAML, dropping the ones left unset.

"Unset" is null or the empty string; `false` and `0` are values and survive,
which is the whole reason this exists — `with` and plain truthiness drop both,
and a boolean knob nobody can set to false is not a knob.

Returns the empty string when every field is unset, so a caller can write
`{{- with (include ...) }}` and have the PARENT block disappear too. That
coupling is the point: guarding a parent by hand means enumerating its children
in an `or`, and the failure mode when a later field is added to one list and not
the other is silence — the template still emits valid YAML, just without the
field somebody set.

Takes a dict of field name to value.
```

## kube-agents.litellmModel

_before the define, above:_ `{{- define "kube-agents.litellmModel" -}}`

```text
The model LiteLLM serves as model-default: litellm.modelDefaultName, or the
provider's default when that is empty. litellm.yaml renders it into the gateway
config and web-console.yaml shows it in the console banner, so the two cannot
name different models. Fails on a provider the table does not know.

Takes the root context.
```

_inside the define, above:_ `{{- $defaultModels := dict "gemini" "gemini-3.8-flash" "anthropic" "claude-opus-5" "openai" "gpt-5.4" "vertex_ai" "gemin`

```text
Per-provider default model names mirror install.defaults.env (DEFAULT_MODEL_*);
      a chart cannot source that file, and tests/test_installer_common.py pins the two equal.
```

_inside the define, above:_ `{{- $litellmSlugPattern := "^[a-z][a-z0-9_]*$" }}`

```text
openai_compatible has no default model, so it is allowed beside the table
rather than in it. Any other value is taken as a LiteLLM provider slug
(azure, bedrock, databricks, ...) whose credentials arrive through
envFromSecret: the chart knows no default model for it, so modelDefaultName
is required, and the slug's shape is checked here so a typo fails the render
rather than the first model call.
```

## kube-agents.litellmConfig

_before the define, above:_ `{{- define "kube-agents.litellmConfig" -}}`

```text
The LiteLLM gateway config, mirroring
k8s-operator/config/integrations/litellm/base/config.yaml and its provider
overlays.

Defined once and consumed twice — as the ConfigMap body and as the input to the
Deployment's checksum annotation — because those two must not be able to
disagree. Hashing the inputs (provider, model, callbacks) instead of the output
was the earlier shape and it missed any edit to this template itself: the
ConfigMap changed, the checksum did not, the Deployment did not roll. The
gateway mounts this with subPath, and a subPath ConfigMap mount never receives
in-place updates, so the running pod would have kept the old file indefinitely.

Takes a dict of provider, model, callbacks, maxTokens (optional; 0 or absent
renders no max_tokens) and reasoningEffort (optional; empty or absent renders
no reasoning_effort), plus apiBase (optional; passed by openai_compatible and,
when platformAgent.harness.universeDomain is non-default, vertex_ai) and
sslVerify (optional; passed only by openai_compatible), and the optional
dropParams, fallback (a dict of modelName and reasoningEffort), timeoutSeconds,
numRetries and retryAfterSeconds. Every optional input renders nothing when
unset, so the default render is unchanged.
callbacks is the formatted list of LiteLLM callbacks, built by the caller.
```

_inside the define, above:_ `{{- $maxTokens := int (.maxTokens | default 0) -}}`

```text
max_tokens on every alias when .maxTokens is above zero, and no key at all
otherwise, so the default render adds no key the kustomize base
(k8s-operator/config/integrations/litellm/base/config.yaml) lacks beyond the
Gemini thinking key below; the base carries no max_tokens on purpose. One
value for every rendered alias (three by default, four with fallback): they are one
upstream model, and the budget is the backend's property, not the alias's.
LiteLLM's router spreads litellm_params underneath the request's own
arguments, so this is what a request that names no max_tokens gets, not a
ceiling on one that does; values.yaml says what that means for the agent.

The fallback alias, when asked for, is one more entry for the same upstream
model at its own reasoning_effort, and router_settings.fallbacks sends each
primary alias to it once the primary's retries are spent.
```

_inside the define, above:_ `{{- /*`

```text
reasoning_effort on every primary alias when .reasoningEffort is set (the
fallback alias carries its own), and no key at
all otherwise, for the same reason as max_tokens above: the default render
and its checksum stay what they were. LiteLLM translates the OpenAI-style
value per provider (thinkingLevel on Gemini 3.x through gemini or vertex_ai,
adaptive thinking on Claude, reasoning_effort as-is on OpenAI and
hosted_vllm), and, like max_tokens, it is what a request that names no
reasoning_effort gets: a request's own value wins. The schema limits it to
low, medium and high, which LiteLLM maps on all three; "minimal" is left out
because Vertex AI refuses it on Gemini 3.x Flash (see the auxiliary block in
deploy/shared/defaults/config.yaml).
```

_inside the define, above:_ `{{- $geminiThinkingModelPattern := "^gemini-(2[.]5|[3-9]|(pro|flash|flash-lite)-latest$)" -}}`

```text
thinking: {type: enabled} on every primary alias for a Gemini model that thinks, so
its thoughts come back as thought parts (reasoning_content) rather than not
at all. Gemini thinks by default but returns its thoughts only when the
request sets thinkingConfig.includeThoughts. With that off, Gemini 3.x has
been seen writing its reasoning into the answer instead, under a first line
`thought`, where nothing downstream can tell it from the answer; asking for
the thoughts gives them a channel of their own. Of the
settings LiteLLM maps to includeThoughts, this is the one that changes
nothing else: with no budget_tokens, LiteLLM v1.108.33
(VertexGeminiConfig._map_thinking_param) sends includeThoughts alone on
Gemini 3.x, no thinkingLevel, so the model keeps its own depth; on 2.5 it
sends no thinkingBudget either.

Only for a Gemini model that thinks: 2.5, 3.x on, and the -latest aliases
LiteLLM counts as 3.x, through gemini or vertex_ai, the name read from its
last path segment so a Model Garden path counts. LiteLLM refuses thinking on
a model it does not treat as a reasoning model (gemini-2.0-flash, gemma-*;
also the 2.5 TTS and computer-use previews, which nobody runs an agent on)
and on Claude it would turn thinking on, so every other render stays
byte-identical. Left out when .reasoningEffort is set: LiteLLM maps that to
includeThoughts as well, and the two on one deployment fail every Gemini 3.x
request (thinkingLevel beside a thinking param); on 2.5 the thinking key
would drop the effort's thinkingBudget. A request that names its own reasoning_effort gets this key dropped
by LiteLLM's router (_deployment_params_with_request_reasoning_override),
and its effort maps to includeThoughts too. The kustomize base carries no
such key: it picks an overlay by provider alone and also serves openai,
which refuses the parameter.
```

_inside the define, above:_ `{{- $claude := or (eq .provider "anthropic") (and (eq .provider "vertex_ai") (hasPrefix "claude-" .model)) -}}`

```text
Recent Claude models (Opus 5 among them) answer temperature, top_p and top_k
with a 400 ("`temperature` is deprecated for this model"), and LiteLLM
refuses a temperature other than 1 for them before the request leaves the
gateway. A caller does not have to be configured by this chart to send one:
Hindsight needed its own opt-out (hindsight.yaml), and Hermes's auxiliary
title generator sent temperature until the profiles disabled it. LiteLLM's
per-deployment additional_drop_params
strips the named keys from a request before the provider sees it, whatever
the caller sent, so the gateway covers every caller at once. Every Claude
model, not only the ones that refuse: a name test that tracked which do
would break on each new release, and an older Claude losing a caller's
sampling override is a quieter failure than a 400. Claude only: anthropic
serves nothing else, vertex_ai serves Claude under claude-* names, sap (SAP
AI Core) under anthropic--* names and forwards temperature and top_p into
its orchestration request, and a Gemini or OpenAI render stays
byte-identical. $claudeDrop is that set: $claude plus sap.

$claudeCache, which gates prompt caching below, is $claude plus a Claude
model behind openrouter, named anthropic/claude-* there (a literal,
case-sensitive prefix), or ~anthropic/claude-* for one of OpenRouter's
latest aliases such as ~anthropic/claude-opus-latest. It leaves sap out, because the cache_control markers
have not been shown to pass SAP's orchestration API. Through OpenRouter a
marked prefix is billed as a cache write and then as cache reads, and an
unmarked one in full on every call. The openrouter model is not in
$claudeDrop: OpenRouter answered temperature, top_p and top_k for Claude
Opus 5 without the 400 Anthropic gives, so there is nothing to drop.
```

_inside the define, above:_ `{{- $litellmProvider := ternary "hosted_vllm" .provider (eq .provider "openai_compatible") -}}`

```text
openai_compatible goes through LiteLLM's hosted_vllm handler, which speaks the
same OpenAI chat-completions API, rather than through openai/. Read from
LiteLLM 1.104.0: openai/ with no api_key falls back to OPENAI_API_KEY, which
would hand a real OpenAI key to this server or fail every call, and it
ignores a per-model ssl_verify; hosted_vllm reads only HOSTED_VLLM_API_KEY
(a placeholder when unset) and honours ssl_verify for this entry alone. So no
api_key line: the key arrives as HOSTED_VLLM_API_KEY (litellm.yaml).
```

_inside the define, above:_ `{{- $workerStaleSeconds := 120 -}}`

```text
The retries are a silent hold on the caller's stream, (numRetries + 1)
pauses long: LiteLLM sleeps before each retry and once more after the last
failure. The Platform and Cluster Agents drop a stream with no first chunk
for stale_timeout_seconds (120s in agents/platform/config.yaml and
agents/cluster/config.yaml) and retry blind, never seeing the 429, so the
hold plus the model's time to first chunk has to fit under that bound on
every install, not only the eval's. The allowance is what is left for the
first chunk at the eval's pair (2 x 20s); the Platform Agent overlay's own
measurement puts 1% of worker calls above 60s to first chunk.
tests/test_litellm_reasoning_fallback.py pins the refusal and
tests/test_ci_deploy_litellm_vertex.py holds the bound equal to the overlays.
```

_inside the define, above:_ `{{- $budget := .budget | default dict -}}`

```text
The spend ceiling, as router_settings.provider_budget_config for the one
provider every alias routes to. LiteLLM's router budget limiter
(litellm/router_strategy/budget_limiter.py, v1.108.33) adds each response's
cost, and the cost of a failed call whose logging payload carries one, to a
per-provider counter in the router's cache, filters the provider's
deployments out once the counter reaches budget_limit, and lets the counter
expire time_period after the window opened (at router start for the first
window, at the first spend after expiry for the next); its spend comes from
the standard logging payload, so streamed calls count, and lands when a call
completes, so the calls in flight when the share is crossed are charged past
it. Chosen over
litellm_settings.max_budget, which without a database counts only
non-streamed calls, from the completion text alone, and exports nothing.
The cache is in-process (the chart runs no Redis), so the ceiling is split
evenly across the gateway's replicas: each replica refuses on its share, so
the install's spend per window is bounded by .budget.usd plus the in-flight
calls above, and a restarted pod starts its count over. The share is
rendered with four decimals, always with a
dot, so PyYAML reads a float; a share that rounds to 0 is refused, because
LiteLLM treats a budget_limit of 0 as no limit. The schema's floor of 0.01
(shared by the installer and the Terraform example, which refuse less before
any apply) keeps that out of reach up to 100 replicas; this is the backstop.
```

_inside the define, above:_ `{{- if $fallbackName }}`

```text
The fallback alias carries its own reasoning_effort, so it never takes the
Gemini thinking key: the two on one deployment fail every Gemini 3.x request
(see $geminiThoughts above).
```

_inside the define, above:_ `require_auth_for_metrics_endpoint: false`

```text
/metrics stays open to the scrape, as it was while the gateway had no
master key: LiteLLM v1.108.33 runs its auth on /metrics unless this is
false (litellm/__init__.py, prometheus_auth_middleware.py), and the
managed-Prometheus scrape sends no key. Set as an attribute of the
litellm module, like every other key here (proxy_server.py, load_config).
```

_inside the define, above:_ `general_settings:`

```text
Caller authentication, in the kustomize base's config.yaml too. custom_auth
is the hook in files/litellm_caller_auth.py, mounted beside config.yaml,
where LiteLLM resolves the module; its docstring says what it admits. The
master key comes from the environment, which templates/litellm.yaml fills
from the litellm-master-key Secret, so the ConfigMap carries no key.
```

_inside the define, above:_ `{{- if or $claudeCache $fallbackName (gt $timeout 0) (gt $numRetries 0) (gt $retryAfter 0) $budgetShare }}`

```text
Prompt caching, for Anthropic-family models only: the $claudeCache gate, which
leaves sap out and takes in a Claude model behind openrouter, where
additional_drop_params above uses $claudeDrop. On Gemini, LiteLLM turns these markers into
Vertex explicit context caching: a cachedContents list before every call,
and a create whenever the cached prefix is new. A create that Vertex holds
past its request credential's life fails the whole turn (a 401 after a
ten-minute stall in the incident that found this), and Gemini's
implicit caching needs no markers. The kustomize base carries the same block
only in its anthropic overlay; see that file for why the breakpoints live
here rather than in the agent's own config.
```

_inside the define, above:_ `{{- if gt $retryAfter 0 }}`

```text
The shortest pause before a retry. LiteLLM's own pause is an exponential
backoff from 0.5s, so without this a 429 from a per-minute quota is
retried inside the same closed minute. LiteLLM also clamps the pause to
MAX_RETRY_DELAY (8s unless the environment says otherwise); the Deployment
raises that to this value when it is above 8, in templates/litellm.yaml.
```

_inside the define, above:_ `{{- if $budgetShare }}`

```text
The spend ceiling's share for this replica; see the budget block above.
Keyed on the provider prefix every alias carries, which is what LiteLLM
resolves for the deployment and records on the logging payload.
```

## kube-agents.operatorSelectorLabels

_before the define, above:_ `{{- define "kube-agents.operatorSelectorLabels" -}}`

```text
Selector labels for the operator Deployment. Kept minimal and stable:
selectors are immutable once the Deployment exists.
```

## kube-agents.operatorPodMonitoring

_before the define, above:_ `{{- define "kube-agents.operatorPodMonitoring" -}}`

```text
Whether the operator's PodMonitoring renders: the same tri-state as
platformAgent.podMonitoring (null follows the cluster, true and false decide),
and only while the manager serves metrics at all.
```

## kube-agents.operatorMetricsPort

_before the define, above:_ `{{- define "kube-agents.operatorMetricsPort" -}}`

```text
The manager's metrics port: the bind flag, the containerPort, the
PodMonitoring endpoint and the NetworkPolicy rule read it here;
tests/test_chart_operator_monitoring.py holds them together.
```

## kube-agents.operatorMemoryFloorBytes

_before the define, above:_ `{{- define "kube-agents.operatorMemoryFloorBytes" -}}`

```text
The smallest memory limit the chart renders for the manager, and the check that
holds operator.resources.limits.memory to it. The floor is the default, 512Mi,
which values.yaml sizes from a measurement of the manager's cache; the value
exists to be raised for a larger cluster, never lowered. Releases up to 0.16.0
shipped the Kubebuilder scaffold's 128Mi limit and 64Mi request, and
`helm upgrade --reuse-values` renders this chart against that release's values
rather than this chart's defaults, so an install upgraded that way kept the
128Mi the sizing replaced and nothing said so. The check fails the render
instead, naming the key and the way out. A missing limits.memory is left alone:
it is no limit at all, not a small one. tests/test_chart_operator_resources.py
holds the floor to the default and pins the message.
```

## kube-agents.operatorResourcesCheck

_inside the define, above:_ `{{- if hasPrefix "-" $raw -}}`

```text
The grammar kube-agents.containerResourcesCheck admits, so quantityExact
      scales a value it can read rather than answering zero for one it cannot.
```

_inside the define, above:_ `{{- if include "kube-agents.quantityOverflowsFloat64" $raw -}}`

```text
Sprig's float64 answers 0 for a value past float64's range, which the
      compare below would read as under the floor and blame on the wrong thing.
```

_inside the define, above:_ `{{- if include "kube-agents.bytesExceedInt64" $raw -}}`

```text
Between float64's range and int64's: a float64 holds it, the Downward API does not.
```

## kube-agents.topologySpreadConstraints

_before the define, above:_ `{{- define "kube-agents.topologySpreadConstraints" -}}`

```text
topologySpreadConstraints for a multi-replica workload this chart owns.

Renders nothing below two replicas, so the operator gets the field only if
someone raises operator.replicaCount. A constraint over a single pod is
satisfied by construction, and printing it would leave a reader working out that
it means nothing. Hindsight has no call site at all for the same reason taken
further: both its workloads carry a literal `replicas: 1` with no value behind
it, so a call there could never render and would read as coverage it does not
have.

The chart shipped PDBs and a default replicaCount of 2 for litellm and
github-token-minter without this, and the Workload Reliability Audit in this
repository found both on 2026-09-06: "replicas=2, no topologySpreadConstraints
or podAntiAffinity". The PDB does not cover the gap it names. maxUnavailable: 1
stalls a *drain* that would take both replicas, but a node that fails takes
whatever is on it, and nothing was keeping the two pods apart.

ScheduleAnyway, not DoNotSchedule — obtainability_audit_sop.md 3.8 calls that
mandatory, and the reason is the shape of the clusters this chart installs into.
A pool that cannot satisfy maxSkew: 1 leaves the second replica Pending
indefinitely, which is worse than the co-location this exists to avoid.

kubernetes.io/hostname and not the zone key, for the same section's reason: the
loss this guards against is a node going away under a drain or a repair, and a
zonal cluster has one zone to spread across.

The selector is the workload's own and is passed in rather than derived, as
already-rendered YAML rather than a dict so the operator can hand over
`kube-agents.operatorSelectorLabels` verbatim instead of a second copy of it. A
labelSelector that does not match the pods the constraint is attached to counts
some other population and skews against it; these selectors are also immutable
once the Deployment exists, so the caller is the only thing that knows the right
answer. Keep each call in step with its Deployment's spec.selector, the way
pdb.yaml's selectors already have to be.

matchLabelKeys scopes the skew to one ReplicaSet. Without it the constraint
counts old and new pods together during a rollout, and with maxSurge: 1,
maxUnavailable: 1 and two nodes holding one replica each, the surge pod lands
beside an old one, the controller prefers to delete the old pod that shares a
node, and the second new pod then sees a tie and can land on the same node —
both live replicas on one node until the next rollout, which the constraint
exists to prevent. Every image pin, config checksum or resource change is a
rollout, so this is ordinary use. pod-template-hash is the label the
Deployment controller stamps per revision; the field is on by default from
Kubernetes 1.27, inside the chart's 1.29 floor.
```

## kube-agents.podScheduling

_before the define, above:_ `{{- define "kube-agents.podScheduling" -}}`

```text
Pod-level nodeSelector, tolerations and affinity for a component values block,
or nothing at all when all three are empty or unset.

Returns the non-empty keys as a YAML map, so callers write
`{{- with (include "kube-agents.podScheduling" <block>) }}{{ . | nindent N }}{{- end }}`
on a PodSpec (or under spec.deployment.availability on the PlatformAgent CR)
and default empty values add no key and no blank line.

Takes a component values map (for example .Values.operator or
.Values.platformAgent.deployment.availability).
```

## kube-agents.replayShadowSelectorLabels

_before the define, above:_ `{{- define "kube-agents.replayShadowSelectorLabels" -}}`

```text
The shadow-mode replay proxy's pod labels (litellm.replayShadow,
templates/litellm.yaml), and so its Deployment's selector, the
inference-gateway Service's selector while the proxy is on, and its egress
policy's podSelector. app: litellm because the worker pods' egress policies
admit only that label; the role tells the proxy from the LiteLLM pods, which
carry kubeagents.x-k8s.io/inference-role: litellm while the proxy is on.
```

## kube-agents.forgeProviders

_before the define, above:_ `{{- define "kube-agents.forgeProviders" -}}`

```text
The providers of the forges the install declares, comma-separated and
deduplicated, folding the deprecated `integration.github` alias in as one
`github` forge. Two spellings of one setting is how a values file ends up
declaring one forge and provisioning another's credentials, so nothing reads
the forge values directly to decide which forge this is -- everything calls
this, and the minter guard is the reason it has to be one answer.

It also carries the checks the chart can make before the API server does, so
the failure names the values key: the two spellings are exclusive, forge names
are unique, a provider must be registered, a GitHub forge's host must be github.com or a GitHub
Enterprise Server hostname and its namespace a GitHub organisation or user name, an install has
one GitHub host and one host is one forge's, a GitLab forge needs a
credentialsRef, a host that is a hostname and not GitHub's, and a namespace that
is a GitLab group path, a self-managed forge (gitea) must
name its host and credentialsRef, a bitbucket forge is at bitbucket.org with a credentialsRef and a
workspace ID as its namespace, a bitbucket-datacenter forge names its host and credentialsRef and a
project key as its namespace, an azure-devops forge defaults to dev.azure.com (or names a self-hosted
Azure DevOps Server host with optional caBundleRef, refusing caBundleRef on dev.azure.com) with a
credentialsRef and an `<org>` or `<org>/<project>` namespace, only `bitbucket`, `bitbucket-datacenter`
and `azure-devops` accept an identity (an account UUID on bitbucket; a bare GUID without braces or unique name on azure-devops), only a self-managed forge may declare a port or plain http, and a repository must name a
declared forge, be neither empty nor the alias's `None`, and be qualified by a
namespace if it is a bare name; and at most one repository has role gitops. The namespace checks matter beyond the error
text: a single-forge declaration renders as the alias, so without them the
refusal would name `github.org` or `github.gitRepo`, keys the values file never
set.

A self-managed forge has no fixed host list: the host it serves is the one its
declaration names, so the "host and no repository" test below compares a
repository against that host rather than against GitHub's spellings.

Renders the empty string when no forge is declared at all, which is a valid
install: repositories can be registered in the gitops-state ConfigMap later.
`gitRepo: None` is the alias's sentinel for "no repository", so on its own it
declares nothing -- reading it as a declaration would make it collide with the
`forges` list that replaces it, which is the migration every install has to
make.

The provider list mirrors the CRD's enum on ForgeSpec.Provider. The self-managed list mirrors the
providers with AcceptsPort set (gitea), the host list mirrors githubHosts, the Bitbucket and Azure
DevOps reserved domains (`$bitbucketReserved`, `$azureDevOpsReserved`) mirror their providers'
ReservedDomains, and the GitLab, Gitea, Bitbucket and Azure DevOps namespace and identity patterns
mirror gitlabNamespaceRegex, giteaNamespaceRegex, bitbucketWorkspaceRegex, bitbucketProjectKeyRegex,
azureDevOpsNamespaceRegex, bitbucketAccountUUIDRegex and azureDevOpsIdentityRegex, all in k8s-operator/api/v1alpha1.
```

_inside the define, above:_ `{{- $bitbucketReserved := "(^|\\.)(bitbucket\\.org|bitbucket\\.io|atlassian\\.com|atlassian\\.net)$" -}}`

```text
Mirrors the bitbucket provider's ReservedDomains: no other provider may be declared at one.
```

_inside the define, above:_ `{{- $githubReserved := "(^|\\.)(github\\.com|githubusercontent\\.com|githubassets\\.com|githubapp\\.com|github\\.io|gith`

```text
Mirrors the github provider's ReservedDomains.
```

_inside the define, above:_ `{{- /* A forge at a host other than github.com names its provider, as the CRD's rule, and before the host is judged as a`

```text
ASCII only before `lower`, which is Unicode: `gİthub.com` lowers to github.com, and the operator folds ASCII only, so it is another host.
```

_inside the define, above:_ `{{- if and (not $f.provider) $host (regexMatch "^[A-Za-z0-9.-]+$" $host) (not (has (lower $host) $githubHosts)) -}}`

```text
A forge at a host other than github.com names its provider, as the CRD's rule, and before the host is judged as a GitHub host, so the remedy named is the provider: left to the default, a forge written for a GitLab instance would become a GitHub Enterprise Server.
```

_inside the define, above:_ `{{- if and (eq $provider "github") $host (not (and (regexMatch "^[A-Za-z0-9.-]+$" $host) (has (lower $host) $githubHosts`

```text
A github forge is at github.com in one of its spellings, or at a GitHub Enterprise Server host: a hostname, label by label, that is not under a domain where GitHub runs its own services and not GitLab's.
```

_inside the define, above:_ `{{- $canon := lower ($host | default "") -}}`

```text
One host per forge, and one GitHub host per install, as the operator's hostConflicts.
```

_inside the define, above:_ `{{- if and $canon (not (has $canon $bitbucketHosts)) -}}`

```text
Bitbucket Cloud has one host. A Data Center instance is the other provider.
```

_inside the define, above:_ `{{- $secret := ($f.credentialsRef | default dict).name | default "" -}}`

```text
On every provider: the CRD's schema refuses the name wherever it is written, so the chart does too, naming the values key.
```

_inside the define, above:_ `{{- if and $f.caBundleRef (not $caMap) -}}`

```text
A caBundleRef with no name renders nothing, so the CA would be silently missing: the CRD requires the name, and so does the chart.
```

_inside the define, above:_ `{{- if eq $provider "bitbucket" -}}`

```text
gitlab.com and github.com present certificates the public CAs sign: a private CA must never vouch for them.
```

_inside the define, above:_ `{{- if eq $provider "github" -}}`

```text
One CA bundle for the one GitHub host, as the operator's hostConflicts: the broker trusts one bundle per host.
```

_inside the define, above:_ `{{- /* Label by label, as the operator's DNS-subdomain check: no empty or dash-edged label. */ -}}`

```text
Any GitHub name, not only its three spellings: api.github.com or raw.githubusercontent.com would hand GitHub's traffic a GitLab token.
```

_inside the define, above:_ `{{- if and $host (or (not (regexMatch "^[A-Za-z0-9]([A-Za-z0-9-]*[A-Za-z0-9])?(\\.[A-Za-z0-9]([A-Za-z0-9-]*[A-Za-z0-9])?`

```text
Label by label, as the operator's DNS-subdomain check: no empty or dash-edged label.
```

_inside the define, above:_ `{{- $glHost := lower ($host | default "gitlab.com") -}}`

```text
One credential per host in the broker: www.gitlab.com is gitlab.com.
```

_inside the define, above:_ `{{- if regexMatch "(?i)\\.(git|atom)(/|$)" $namespace -}}`

```text
As the operator: GitLab refuses a segment ending in .git or .atom, and the broker would read such a prefix with the suffix trimmed.
```

_inside the define, above:_ `{{- $first := lower (first (splitList "/" $namespace)) -}}`

```text
A first segment that is a forge host is a host, not a group: the operator refuses it, so the chart does, naming the values key.
```

_inside the define, above:_ `{{- with $f.identity -}}`

```text
identity is the login the forge's credential acts as, for a token that cannot name its own account; only the Bitbucket brokers read it.
```

_inside the define, above:_ `{{- if not (regexMatch "^[A-Za-z0-9._@+{}-]{1,255}$" (toString .)) -}}`

```text
The CRD's grammar for identity, on both providers.
```

_inside the define, above:_ `{{- $trimmed := trimAll "/" $repository -}}`

```text
Bare as the operator reads it: surrounding slashes and one `.git` dropped first, so `infra/` is bare too.
```

_inside the define, above:_ `{{- $hostOnly := and (hasSuffix "/" $repository) (regexMatch "^[A-Za-z0-9./-]+$" $repository) (has (lower (trimAll "/" $`

```text
A forge's own host followed only by `/` names no repository, which a namespace would not fix; the operator refuses it against this entry.
```

## kube-agents.webhookServiceName

_before the define, above:_ `{{- define "kube-agents.webhookServiceName" -}}`

```text
Admission-webhook object names, mirroring k8s-operator/config/webhook and
config/certmanager.

Defined here rather than inlined because four templates have to agree on them:
the Service the webhook configurations' clientConfig points at, the Certificate
whose dnsNames must match that Service, the Secret the Deployment mounts, and
the inject-ca-from annotation. A name that disagrees across any two of those
renders valid YAML and fails at admission time, which is the wrong place to find
out.

The webhook configurations are cluster-scoped, so they carry the namespace
component the chart already uses for the operator ClusterRole — two releases in
different namespaces would otherwise fight over one object, and the loser's
clientConfig would point every PlatformAgent admission in the cluster at the
wrong Service.
```

## kube-agents.webhookCertificateName

No notes.

## kube-agents.webhookCertSecretName

No notes.

## kube-agents.webhookConfigurationPrefix

No notes.

## kube-agents.rollingUpdateFenceposts

_before the define, above:_ `{{- define "kube-agents.rollingUpdateFenceposts" -}}`

```text
Validates and resolves a Deployment's rollingUpdate fenceposts, returning a
YAML map with `maxSurge` and `maxUnavailable`. Callers parse the output with
`| fromYaml`.

Both fenceposts at zero leaves the Deployment no way to make progress and
the API server rejects it ("may not be 0 when maxSurge is 0"), so fail
the render rather than the apply. See values.yaml's rollingUpdate blocks.

A fencepost with no usable value takes the given default (defaultSurge,
defaultUnavailable) and renders explicitly. "No usable value" has to mean
the empty string as well as nil/invalid: `--set <scope>.maxUnavailable=` and
a values file's `maxUnavailable: ""` both reach here as an empty string,
which is a perfectly good `kind` and so survives a nil test. Rendering
either through would emit `maxUnavailable:` with nothing after it, and
Kubernetes then applies its own 25% default.

Both fields are IntOrString, which is what makes the zero test awkward:
`int` is cast.ToInt and reads "25%" as 0, so it would refuse a pair of
perfectly good percentages, while a list of literal spellings misses
"0.0". Compare numerically with the percent sign stripped — "0%"
resolves to 0 on the cluster, so it is the same misconfiguration spelled
differently. `float64` is cast.ToFloat64, which reports anything it
cannot parse as 0, so the numeric test is gated on both values actually
being numeric: without that, `maxSurge: abc` is refused as a zero and
the message names the wrong problem. Non-numeric input is left to the
API server, which is where it was rejected before this guard existed.

Takes a dict: {rollingUpdate, defaultSurge, defaultUnavailable, scope}.
```

_inside the define, above:_ `{{- /* Float to int64, saturating rather than wrapping. 2^63 is the first float64 above`

```text
Resource parsing helpers for quota preflight (#749).
Converts Kubernetes quantities to canonical integer units:
- CPU: millicores (e.g. "500m" -> 500, "1" -> 1000, "1.5" -> 1500, "1500u" -> 2)
- Memory / Storage: bytes (e.g. "128Mi" -> 134217728, "2Gi" -> 2147483648)

Both fail the render on a quantity they cannot parse rather than returning a number.
An earlier version fell through to `int64`, which yields 0 for anything it does not
understand: a `1Pi` quota then read as `hard 0` and the release was refused with a
message describing a cluster that does not exist. A quantity this cannot read is a bug
in this helper, and saying so is the only honest outcome.

Every conversion to an integer goes through kube-agents.clampInt64 rather than `int64`,
because the millicore and byte forms of a large quantity overflow where the quantity
itself does not. `1E` CPU is 10^21 millicores and `8Ei` is 2^63 bytes, both past
math.MaxInt64, and Go's float-to-int conversion wraps them to -9223372036854775808:
`hard` then read as negative, fell short of every requirement it dwarfs, and the render
was refused with a patch asking for a negative quota. Saturating keeps the comparison
honest — a quota that large cannot constrain this release either way.
```

## kube-agents.clampInt64

_before the define, above:_ `{{- define "kube-agents.clampInt64" -}}`

```text
Float to int64, saturating rather than wrapping. 2^63 is the first float64 above
      math.MaxInt64, which is not itself representable as a float64 — comparing against
      a rounded MaxInt64 would let the wrapping value through.
```

## kube-agents.satAdd

_before the define, above:_ `{{- define "kube-agents.satAdd" -}}`

```text
Saturating int64 add and multiply for the quota sums. Sprig's add and mul are
      plain int64 and wrap. A sidecar or proxy resource limit the validator admits
      (any byte count under 2^63; bytesExceedInt64 refuses the rest) can still carry
      the agent-pod sum or the replica multiply past int64, wrapping a `required`
      figure negative so the quota check passes every quota -- the exact failure the
      preflight exists to prevent. These compute in float64 and clamp with clampInt64,
      so an over-large figure makes `required` read as the MaxInt64 ceiling, which no
      real quota satisfies, rather than negative. float64 loses integer precision above
      2^53, which only shifts a figure already far larger than any quota, where the
      ceiling is the intended answer. Take (dict "a" <int64> "b" <int64>).
```

## kube-agents.satMul

No notes.

## kube-agents.parseCpuMillis

No notes.

## kube-agents.normalizeQuantity

_before the define, above:_ `{{- define "kube-agents.normalizeQuantity" -}}`

```text
A quantity in the CRD's grammar rewritten into the one parseCpuMillis and
      parseBytes read, which both call it first: trimmed, the leading "+" dropped,
      `.5` written `0.5`, and `1.` written `1`. A "-" is left in place, so a negative
      still fails the parse.
```

## kube-agents.parseBytes

No notes.

## kube-agents.bytesExceedInt64

_before the define, above:_ `{{- define "kube-agents.bytesExceedInt64" -}}`

```text
"true" when a byte quantity's value is at or past 2^63, which parseBytes saturates
      to math.MaxInt64 and the operator refuses as unrepresentable. The quota sums want
      the saturation; the credential-proxy render check wants the refusal, so it asks
      this first. The arithmetic is parseBytes', so a value float64 rounds up to 2^63
      from just below it (within 1024 of it) is refused too. Reads only what
      parseBytes reads; call it after the quantity has passed the CRD's grammar.
```

## kube-agents.quantityOverflowsFloat64

_before the define, above:_ `{{- define "kube-agents.quantityOverflowsFloat64" -}}`

```text
"true" when a quantity's number is past float64's range. Sprig's float64 answers 0
      for it rather than failing (strconv reports +Inf with ErrRange, and the cast drops
      both), so `1e400` would read as zero and pass every check after it. The number
      reads as 0 for one other reason, an underflow (1e-400), which is a real positive
      quantity the operator rounds up rather than refuses; the two are told apart by the
      number's order of magnitude: its integer digits, or minus the zeros leading its
      fraction, plus its exponent. Call it after the quantity has passed the CRD's
      grammar.
```

_inside the define, above:_ `{{- if gt (len $digits) 18 -}}`

```text
An exponent past 18 digits does not fit the int64 below, and decides alone.
```

## kube-agents.quantityExact

_before the define, above:_ `{{- define "kube-agents.quantityExact" -}}`

```text
A quantity's value as a float64, in millicores when "cpu" is true and bytes otherwise,
      with no rounding of its own: parseCpuMillis and parseBytes truncate a bare or
      suffixed value and ceil an m, u or n one, which suits the quota sums and would let
      the credential-proxy crossed-pair check disagree with the operator's exact
      resource.Quantity comparison (1.0004 against 1 would compare equal). Sprig's mulf
      and divf compute in decimal and round once to float64, so a decimal quantity of at
      most 15 significant digits (credentialProxyResourcesCheck refuses more) scales
      exactly: 1.005 cores and 1005m both read as 1005 millicores, and a strict lt or gt
      on two figures matches the operator's Quantity.Cmp for every decimal value the
      chart admits that is a whole number of nano-units. Two residues remain. A binary-suffixed quantity (Ki to Ei) multiplies
      the digits by a power of two and can land within float64 rounding, about one part
      in 10^16, of a decimal one: 976562500000459Ki is 16 bytes above 100000000000047e4,
      yet both read as the same float64, so the chart admits that crossed pair and the
      operator decides. And the operator rounds a quantity up to whole nano-units, which
      the chart does not, so two values that differ only below a nano-unit (1.5n against
      1.2n) can compare differently here than there. A value whose scaled figure is past
      float64's range (a CPU of 1e308, in millicores) fails the render naming "key"
      rather than answering "", which a caller would read as zero.
      Takes (dict "raw" <quantity> "cpu" <bool> "key" <values path>); call it after the
      quantity has passed the CRD's grammar.
```

_inside the define, above:_ `{{- if gt (float64 $v) 1.7976931348623157e308 -}}`

```text
+Inf is the only float64 greater than the largest finite one.
```

## kube-agents.parseCount

_before the define, above:_ `{{- define "kube-agents.parseCount" -}}`

```text
Count quotas (`pods`, `persistentvolumeclaims`) go through the same parser.

They are not plain integers on the wire. The API server round-trips every quota value
through resource.Quantity and writes back the canonical form, so a namespace created
with `pods: 1000` is read back as `pods: "1k"`. Sprig's `int64` is `cast.ToInt64`, which
answers 0 for a string it cannot parse rather than failing — so an earlier version read
that quota as `hard 0`, refused the release for a shortfall that did not exist, and
printed a patch lowering the namespace to 7 pods for whoever followed the instructions.
parseBytes already reads the decimal-SI suffixes this needs, and fails loudly on the rest.
```

## kube-agents.formatCpu

_before the define, above:_ `{{- define "kube-agents.formatCpu" -}}`

```text
Format helpers for friendly error display and patch generation:
- CPU: converts millicores to e.g. "10000m" (or "10" if exact integer cores)
- Memory / Storage: converts bytes to Mi / Gi
scripts/generate_chart_footprint.py has the same two functions, so the numbers the
preflight prints and the numbers in footprint.yaml are written the same way.
```

## kube-agents.formatBytes

No notes.

## kube-agents.formatBytesCeil

_before the define, above:_ `{{- define "kube-agents.formatBytesCeil" -}}`

```text
Two more byte formatters, for the quota diagnosis rather than for footprint.yaml.

formatBytes above only names a unit when the value divides exactly, and falls back to a
bare byte count otherwise. That is right for footprint.yaml, whose numbers are always
Mi-aligned, and wrong in the failure message: a namespace whose quota is written in
decimal SI (`requests.memory: 10G`) turns every figure into an eleven-digit byte count,
which is the opposite of the legible diagnosis this check exists to give.

Rounding in a patch value is not free, so the direction is chosen per use:

- formatBytesCeil rounds UP to whole Mi, and sizes the remediation patch. Rounding down
  would print a patch that is short of what the release needs, which is worse than an
  ugly number: the operator runs it and the install still fails.
- formatBytesApprox rounds toward zero and marks the result `~`, and is display-only.
  Nothing is computed from it, and the `~` keeps it from being read as exact.
```

## kube-agents.formatBytesApprox

No notes.

## kube-agents.declaredQuantity

_before the define, above:_ `{{- define "kube-agents.declaredQuantity" -}}`

```text
Reads one resources block — requests and limits, CPU, memory and ephemeral-storage — from a
values subtree, and returns the parsed quantities as JSON.

Every field is optional at every level. values.schema.json declares each `resources` as a
bare object with no `required` keyword, so `--set litellm.resources.limits=null` — the
documented Helm way to drop a key, and the obvious edit for someone who does not want
limits charged against a quota — is valid input. Reaching through it with
`.Values.litellm.resources.limits.cpu` aborted the whole render with `nil pointer
evaluating interface {}.cpu`, and only in a namespace that has a ResourceQuota, which is
the one population this check exists for.

When requests are omitted but limits are specified, Kubernetes defaults the request to
match the limit at admission time, which is reflected here. When a quantity is omitted
from both requests and limits, it contributes zero to the sum (though note that if a
ResourceQuota constrains that resource, Kubernetes quota admission requires containers
to declare it unless defaulted by a LimitRange).

"Omitted" is decided by kube-agents.declaredQuantity rather than by Sprig's `default`,
for the same reason kube-agents.replicaCount exists: `default` calls 0 empty, and each
`resources` block is an open object in values.schema.json, so `requests: {cpu: 0}` is
valid input that arrives as a numeric zero. Chained through `default` it read as absent
and was charged the limit instead — a workload asking for nothing was summed as the
largest thing it could ever use.
```

## kube-agents.workloadResources

No notes.

## kube-agents.replicaCount

_before the define, above:_ `{{- define "kube-agents.replicaCount" -}}`

```text
Replica count, where an explicit 0 means 0.

`replicas | default 1` reads a falsy 0 as absent and charges a full replica for a workload
scaled to zero. AvailabilitySpec.Replicas is +kubebuilder:validation:Minimum=0
(k8s-operator/api/v1alpha1/common_types.go), so 0 is a value a user can legitimately set,
and the chart's own replicaCount keys take one too. Only an absent value defaults to 1.
```

_inside the define, above:_ `{{/*`

```text
The chart's own workloads in the release namespace, as a JSON list of (name, resources
subtree, pod count, rolls-with-a-surge-pod, standing, maxSurge as its template renders it). Two readers, so a workload is added
once (#4893): kube-agents.quotaRequirements sums them for the quota preflight, and
kube-agents.chartQuotaPods counts the standing ones and their surge pods for the operator's
session quota. One list rather than a block per workload: the blocks it replaced were
identical but for the values path, which is how the dashboard came to be read from the
wrong key and how the replay proxy came to be left out of the operator's count.
`hindsight.postgresql` is a StatefulSet, so it rolls without a surge pod. The pre-delete
cleanup hook is a Job that runs at uninstall while the release still stands: the preflight
needs headroom for it, but it is not standing, so the session quota leaves it out.
```

## kube-agents.surgePods

_before the define, above:_ `{{- define "kube-agents.surgePods" -}}`

```text
The surge pods a rollout of one workload can add, from its maxSurge and its replicas
(#4876): an integer as written, or a percentage of the replicas rounded up, as the
Deployment controller rounds it, and never more than the replicas, since the controller
never scales the new ReplicaSet past the desired count. None for a workload scaled to zero.
A maxSurge that is neither a whole number nor a whole percentage counts as the replicas, the
most a rollout can add: the schema admits it, and validate.yml requires such a value to
render rather than be refused, so the count bounds it from above. Takes a dict with
"maxSurge" and "replicas".
```

_inside the define, above:_ `{{- if or (kindIs "float64" $v) (kindIs "int64" $v) (kindIs "int" $v) -}}`

```text
A Deployment's replicas are an int32, so a maxSurge of 11 or more digits, or a
      percentage of 1000% or more, already reaches past any replica count: it counts as the
      replicas outright, with no conversion that could overflow. Only smaller values are
      converted, which keeps every number well inside int64 and float64 (#4876's review:
      a 20-digit value wrapped through int64, and a 309-digit one read 0 through float64).
```

_inside the define, above:_ `{{- $raw = toString ($v | int64) -}}`

```text
A number past int64 doesn't survive the round trip, so it keeps its float spelling
        ("1e+20"), which isn't digits and counts as the replicas below.
```

## kube-agents.chartWorkloads

_inside the define, above:_ `{{- $replayShadow := .Values.litellm.replayShadow | default dict -}}`

```text
The shadow-mode replay proxy (litellm.replayShadow), rendered in templates/litellm.yaml
      beside LiteLLM and only with it.
```

_inside the define, above:_ `{{- $w = append $w (dict "name" "web-console" "standing" true "values" .Values.webConsole "pods" 1 "surges" (not .Values`

```text
templates/web-console.yaml renders exactly one replica; see the note there. Without
        webConsole.gateway it sets no strategy and rolls with Kubernetes' default maxSurge of
        25%; with webConsole.gateway set it rolls with Recreate and adds no surge pod.
```

_inside the define, above:_ `{{- $cleanupRes := dict "resources" (dict "requests" (dict "cpu" "50m" "memory" "64Mi" "ephemeral-storage" "1088Mi") "li`

```text
Pre-delete hook Job in templates/platform-agent-cr-cleanup.yaml: runs at helm uninstall
        while every release pod still exists, so quota admission needs headroom for it.
```

## kube-agents.chartQuotaPods

_before the define, above:_ `{{- define "kube-agents.chartQuotaPods" -}}`

```text
The pods the chart may run at once in the release namespace, for the session quota:
the standing workloads in kube-agents.chartWorkloads at their replica counts (every one but
the pre-delete cleanup hook, which runs only at uninstall), plus the surge pods each one's
rollout can add: its maxSurge, a percentage rounded up against its replicas, none at zero
replicas, and none for Hindsight's PostgreSQL StatefulSet (#4876). quotaRequirements reads the same list, so a workload added there is counted
here too. A chart bump rolls several of them in one upgrade, since the chart's version label
is in their pod templates, and each surge pod counts against the quota while it starts.
platform-agent-cr.yaml stamps it on the PlatformAgent as kubeagents.x-k8s.io/a2a-quota-chart-pods
(and a2a-quota-chart-pods.yaml renders it in a ConfigMap when the chart renders no PlatformAgent),
and the operator sizes the quota above the session cap from it (#3848): those pods share the
quota, and only the chart knows which of them it renders. tests/test_quota_preflight.py ties
it to the Deployments and StatefulSets a render actually puts in the release namespace.
```

_inside the define, above:_ `{{- if $w.surges -}}`

```text
As many surge pods as its maxSurge allows; none at zero replicas.
```

_inside the define, above:_ `{{/*`

```text
Preflight validation against namespace ResourceQuotas (#749).

Split into three templates so the parts that need no cluster can be tested without one:

- kube-agents.quotaRequirements — totals what the release needs, as JSON. Pure function of
  the values and footprint.yaml.
- kube-agents.quotaCheckItems — compares those totals against a list of ResourceQuota
  objects and fails the render on a shortfall. Takes the list as an argument.
- kube-agents.quotaPreflight — the entry point: looks the quotas up, then calls the two above.

Only the last one touches the cluster, so tests/test_quota_preflight.py can drive the other
two with synthetic quotas and assert the arithmetic and the pass/fail decision offline.

Fails the render if:
- hard < required (the quota cannot fit the release even if empty)
- OR (hard - used) < required AND .Release.IsInstall (on a fresh install, remaining headroom
  is insufficient). Install-only on purpose: on upgrade the release's own pods are already
  counted in `used`, so subtracting them again would refuse every upgrade of a release that
  exactly fits its quota. The cost of that exemption is that `used` on upgrade also holds
  any neighbouring workload's usage, which this cannot tell apart from the release's own —
  so in a namespace shared with other workloads an upgrade is checked against `hard` alone.

Quota keys understood: CPU, memory and ephemeral-storage (requests and limits), pods,
persistentvolumeclaims and requests.storage. Keys outside that set (services, secrets, other
count/<resource>) are not modelled, and are skipped rather than guessed at.

Inert when lookup returns empty — `helm template` without a cluster, or a namespace with no
ResourceQuota at all. The comparison is inert there; the sum is not: NOTES.txt prints
kube-agents.footprintSummary while quotaPreflight.enabled is on, and that calls
kube-agents.quotaRequirements on every render, so an input the sum refuses (an empty
hindsight.postgresql.storage, a quantity parseBytes or parseCpuMillis cannot read, a damaged
footprint.yaml) stops a quota-less render and `helm template` too, with the same
`quotaPreflight.enabled=false` as the way round it.

It is NOT inert when the installing identity cannot read ResourceQuotas. Helm's `lookup`
swallows a NotFound and returns nothing; every other API error, a 403 on
`list resourcequotas` among them, comes back as a template error and aborts the render. So
the check needs `get`/`list` on `resourcequotas` in the release namespace, and an identity
without it installs with `--set quotaPreflight.enabled=false`. Nothing here can soften that:
a Go template cannot catch the error `lookup` raises.
```

_inside the define, above:_ `{{- /* Shape, grammar and representability check for a container's resources override,`

```text
The checks on platformAgent.deployment.credentialProxy.resources that need no parsed value:
the keys under resources, the shape of limits and requests, each resource name, and each
quantity's sign, grammar, significant digits (at most 15, the most float64 holds exactly, so
the comparisons after these match the operator's for every decimal value admitted) and range: a byte count
within an int64, a CPU within an int64 of millicores. Takes the resources map and renders
nothing; a value that fails one fails the render naming its key. Both readers of the value call it first,
the CR template (templates/platform-agent-cr.yaml) and kube-agents.credentialProxyFootprint
for the quota preflight, because Helm renders quota-preflight.yaml before the CR template:
without it the preflight's parseBytes refused `-1Gi` or `2GB` with a "cannot parse ...
please report it" message before the CR template could name the key. The checks that
compare parsed values (zero limit, floor, crossed pair) stay in the CR template, after
these have passed.
```

_inside the define, above:_ `{{- /* The CRD's quantity grammar, the sign already stripped, with the exponent`

```text
Shape, grammar and representability check for a container's resources override,
      shared by the credential proxy and the agent-api-auth sidecar. Both the quota
      preflight and the CR template call it, so a mistyped side key, an unsupported
      claims, a non-map side, an unknown resource name or a quantity the preflight
      arithmetic cannot represent (a value float64 reads as zero, a byte count over an
      int64, a CPU past the millicore range) fails the render naming the key, rather
      than being pruned silently or reaching the footprint math as garbage. Caller
      passes resources, prefix, container, pod and consumerClause: the clause the
      byte-overflow refusal ends on, naming who reads the limit as an int64 (the Downward
      API hands it to the broker and the event watcher; the kubelet enforces the shell's).
```

## kube-agents.quantityPattern

_before the define, above:_ `{{- define "kube-agents.quantityPattern" -}}`

```text
The CRD's quantity grammar, the sign already stripped, with the exponent
      narrowed to the integer form resource.ParseQuantity reads. parseCpuMillis,
      parseBytes and quantityExact read every form this admits. One definition
      for the two checks that gate those readers, kube-agents.containerResourcesCheck
      and kube-agents.operatorResourcesCheck, so they cannot admit different
      grammars.
```

## kube-agents.quantityExponentCheck

_before the define, above:_ `{{- define "kube-agents.quantityExponentCheck" -}}`

```text
kube-agents.quantityExponentCheck refuses a quantity whose exponent is below -18
      (#6196). The CRD's quantity pattern admits any integer exponent, and
      resource.ParseQuantity reads it into an int32 and then rounds through a big.Int of
      that many digits: past int32 it refuses the PlatformAgent outright, and a large
      negative one (1e-30000000 took 3.9s, growing faster than the exponent) stalls every
      decode of it. Below -18 a quantity is smaller than the n suffix and rounds to 1n, so
      nothing a pod requests needs one. A positive exponent past 18 is past int64 in bytes
      or millicores, which the callers' overflow checks already refuse, by name, except
      for a zero, which no overflow check catches: a zero with an exponent past 18 is
      refused here.
      Args: raw (the value without a leading sign), key (the values path, for the message), and
      optionally shown (the value as written, for the message; raw when unset).
```

## kube-agents.sessionResourcesCheck

_before the define, above:_ `{{- define "kube-agents.sessionResourcesCheck" -}}`

```text
kube-agents.sessionResourcesCheck refuses a session-pod resources value the operator
      cannot read (#2371). The CRD's quantity pattern also admits a decimal exponent (1e.5),
      which the API server stores and resource.ParseQuantity then refuses on every decode of
      the PlatformAgent. A sign is allowed, since the resolver treats zero and negative as
      unset, and requests aren't compared with limits, since the resolver reconciles them.
      values.schema.json holds the names to cpu and memory. Renders nothing; call it before
      reading the values. Args: resources, prefix (the values path, for the message).
```

_inside the define, above:_ `{{- include "kube-agents.quantityExponentCheck" (dict "raw" $abs "shown" $raw "key" (printf "%s.%s.%s" $prefix $side $na`

```text
The magnitude bounds containerResourcesCheck holds a quantity to, on the value
      without its sign (the resolver reads a negative as unset, but the operator must
      still decode it): 15 significant digits, and nothing past int64 in bytes or in
      millicores, which a large exponent reaches and the CRD's pattern admits.
```

## kube-agents.containerResourcesCheck

_inside the define, above:_ `{{- if not (or (empty $quantities) (kindIs "map" $quantities)) -}}`

```text
`--set ...limits=2Gi` hands range a string, which it cannot walk, and a list
      gives it integer names; either is a shape the CRD refuses.
```

_inside the define, above:_ `{{- $significand := regexReplaceAll "([KMGTPE]i|[numkMGTPE])$" (regexReplaceAll "[eE][-+]?[0-9]+$" (trimPrefix "+" $raw)`

```text
float64 holds 15 significant decimal digits exactly; a 16th lets two quantities
      within one part in 10^16 of each other, or of a bound, read as equal, and the
      render would pass what the operator's exact comparison refuses. Counted on the
      mantissa: sign, exponent, suffix and dot stripped, then leading and trailing
      zeros.
```

_inside the define, above:_ `{{- if eq $name "cpu" -}}`

```text
The operator reads a CPU quantity in millicores (MilliValue), which wraps past
      2^63; it refuses one there, so the render does too. A suffix that carries a
      finite number past float64's range (a 1 and 306 zeros, then k) fails inside
      quantityExact, naming the key.
```

## kube-agents.credentialProxyResourcesCheck

No notes.

## kube-agents.credentialProxyFootprint

_before the define, above:_ `{{- define "kube-agents.credentialProxyFootprint" -}}`

```text
The credential proxy's footprint entry with platformAgent.deployment.credentialProxy.resources
merged over it, per key, as resolveCredentialProxyResources does in the operator
(k8s-operator/internal/controller/credential_proxy_manifests.go): a key the override
carries replaces that number, a key it omits keeps footprint.yaml's -- with the exceptions below. The first
is the ephemeral-storage request. The operator renders a CPU and a
memory request explicitly, so an override that raises only the limit leaves the request where
the operator put it. It renders the ephemeral-storage request equal to the limit: the 8Gi
request in footprint.yaml is that limit (scripts/generate_chart_footprint.py counts an absent
request at the limit, the same figure), and the request follows the
override's limit, so `limits: {ephemeral-storage: 10Gi}` alone is a 10Gi request too. Summing
it at 8Gi would pass a quota the pod is then refused on. kube-agents.workloadResources
applies the request-follows-limit rule to every key, which is right for a chart workload
whose requests the values own and wrong for the two the operator renders, so it is not
reused here. Like the operator, a cpu or memory limit set alone below the request lowers
the request to the limit. When "autopilot" is set, the requests start from the operator's
Autopilot requests instead of footprint.yaml's, and a CPU request the override does not set
is held to at most one CPU per GiB of the memory request. Takes (dict "workload" <footprint entry>
"override" <resources block> "autopilot" <"true" or "">) and returns the entry's six numbers
and pod count as JSON.
```

## kube-agents.credentialProxyOverrideRefused

_before the define, above:_ `{{- define "kube-agents.credentialProxyOverrideRefused" -}}`

```text
Whether the operator would refuse the proxy override against the row the preflight
      counts, on a rule the CR block does not decide for that row: a zero limit, or a
      request above its limit on any name (validateContainerResources in
      k8s-operator/internal/controller/credential_proxy_validation.go), the request first
      lowered to a limit set alone below it, as resolveCredentialProxyResources does. The
      CR block fails the render on a zero limit, on a crossed pair set together, and on a
      request set alone above the row's limit; under auto that row is the fleet one
      (kube-agents.credentialProxyCeilingRow), the highest the active tier reaches, while the
      preflight counts auto at the small row, so a request set alone between the two
      rows' limits renders and reaches here crossed. The operator refuses it at an active tier
      whose row it crosses and renders that row, Degraded, so the preflight counts such
      an override at the row, as the shell's rule and the agent-api-auth delta do, rather
      than charging the quota for a pod the operator never writes. Decided on the merged
      exact figures through kube-agents.quantityExact, as the shell's rule is. Takes
      (dict "workload" <footprint entry at the row> "override" <resources block>) and
      answers "true" or "".
```

## kube-agents.shellSandboxFootprint

_before the define, above:_ `{{- define "kube-agents.shellSandboxFootprint" -}}`

```text
The shell sandbox's footprint entry with platformAgent.harness.experimental.shellSandbox.resources
merged over it, per key, as resolveShellSandboxResources does in the operator
(k8s-operator/internal/controller/shell_sandbox_manifests.go). The same accounting as
the credential proxy's, including the ephemeral-storage rule: the shell declares no
ephemeral-storage at all (footprint.yaml carries 0 on both sides), so an override of
limits.ephemeral-storage alone is a request of that size too, by the API server's
defaulting. Takes (dict "workload" <footprint entry> "override" <resources block>
"autopilot" <bool> "tier" <small|medium|fleet>) and returns the entry's six numbers and
pod count as JSON. autopilot and tier go to kube-agents.overriddenPodFootprint with the
container shellSandbox, so on GKE Autopilot the entry starts from the tier's Autopilot
requests.
```

## kube-agents.shellSandboxOverrideRefused

_before the define, above:_ `{{- define "kube-agents.shellSandboxOverrideRefused" -}}`

```text
Whether the operator would refuse the shell override on a rule the shape check leaves
      to it: a zero limit, or a request above its limit on any name (validateContainerResources
      in k8s-operator/internal/controller/credential_proxy_validation.go). The sandbox CR
      block is lean, as the agent-api-auth one is: it does not fail the render on these, the
      operator refuses them and renders the shell at its defaults, Degraded. So the preflight
      counts such an override at the defaults, as the agent-api-auth delta does
      (kube-agents.quotaRequirements), or a zero memory limit would sum the shell at nothing
      and pass a quota that then refuses the pod, and a request raised alone past the default
      limit would charge the quota for a pod the operator never writes. Decided on the merged
      exact figures through kube-agents.quantityExact, not the rounded integers the sum uses,
      for the reason given at the agent-api-auth gate. The defaults are read from the footprint
      entry, which restates the operator's shellSandbox* constants
      (tests/test_chart_shell_sandbox_resources.py holds it to them). The shell declares no
      ephemeral-storage, so that pair is compared only where the override sets it: a request
      set alone has no limit to cross. Takes (dict "workload" <footprint entry> "override"
      <resources block>) and answers "true" or "".
```

## kube-agents.overriddenPodFootprint

_before the define, above:_ `{{- define "kube-agents.overriddenPodFootprint" -}}`

```text
The arithmetic behind the two footprint helpers above: a footprint entry with a
      per-key resources override merged over it, the ephemeral-storage request following
      an override of the limit unless set explicitly. The caller has run the container's
      shape check on the override first, so every quantity here parses. Takes "autopilot",
      "tier" and "container" (credentialProxy when absent, else shellSandbox) beside the
      entry and the override. A limit set alone below the request lowers the request to
      it, and on GKE Autopilot a CPU request the override does not set is lowered to
      1 vCPU per GiB of the memory request, in 250m steps, as the operator clamps it
      (clampAutopilotOverrideRequests).
```

_inside the define, above:_ `{{- if .autopilot -}}`

```text
On Autopilot the operator's default requests are the Autopilot pair, not the
      Standard pair footprint.yaml was summed from: the proxy's from its defaults with
      the tier laid over them, any other container's from the tier row's
      autopilotRequests, which the small tier does not carry.
```

_inside the define, above:_ `{{- with include "kube-agents.declaredQuantity" (dict "value" (index $req "cpu") "fallback" "") -}}`

```text
declaredQuantity with an empty fallback answers "" for an absent or null key, which
      `with` skips, so `memory: null` keeps the default as it does on the CR.
```

_inside the define, above:_ `{{- $ephReq = $ephLim -}}`

```text
No operator-rendered request to keep: the API server sets it to this limit.
```

_inside the define, above:_ `{{- if and (include "kube-agents.declaredQuantity" (dict "value" (index $lim "cpu") "fallback" "")) (not (include "kube-`

```text
A cpu or memory limit set without its request, below the default request, takes the
      request down with it, as resolveCredentialProxyResources does in the operator.
```

_inside the define, above:_ `{{- if and .autopilot (not (include "kube-agents.declaredQuantity" (dict "value" (index $req "cpu") "fallback" ""))) -}}`

```text
On Autopilot a CPU request the override does not set stays at or under one CPU per
      GiB of the memory request, the band's floor, as the operator holds it.
```

_inside the define, above:_ `{{- $bandMilli := add (mul (div $memReq 1073741824) 1000) (div (mul (mod $memReq 1073741824) 1000) 1073741824) | int64 -`

```text
floor(bytes x 1000 / 2^30), split so the product cannot overflow.
```

_inside the define, above:_ `{{- $bandMilli = max (mul (div $bandMilli 250) 250) 250 | int64 -}}`

```text
Rounded down to a multiple of 250m, 250m at least: Autopilot rounds a CPU request up
      to one, as the operator holds it.
```

_inside the define, above:_ `{{- /*`

```text
The credential-proxy container's default requests and limits, and the smallest memory limit the
operator accepts, for the CR template's static check of
platformAgent.deployment.credentialProxy.resources. Copies of the operator's:
credentialProxyCPURequest, credentialProxyMemoryRequest, credentialProxyCPULimit,
credentialProxyMemoryLimit and credentialProxyEphemeralStorageLimit, and
credentialProxyMemoryFloorBytesAtDefaultCap, credentialProxyMinimumMemoryLimitBytes at the
default output cap, 544Mi (k8s-operator/internal/controller/credential_proxy_manifests.go).
tests/test_credential_proxy_sizing_parity.py holds them equal, the floor to the operator's and
the broker's declared copies; each side's own test holds its copy to its formula. Change all
sides together.
The defaults carry no ephemeral-storage request because the operator renders it from the limit.
autopilotRequests are the requests on GKE Autopilot (credentialProxyAutopilotCPURequest and
credentialProxyAutopilotMemoryRequest), where the limits are clamped to the requests and only
the request buys CPU; the quota preflight counts them where kube-agents.gkeAutopilot holds.
```

## kube-agents.credentialProxyExecReplicas

_before the define, above:_ `{{- define "kube-agents.credentialProxyExecReplicas" -}}`

```text
kube-agents.credentialProxyExecReplicas is
platformAgent.deployment.credentialProxy.exec.replicas, 0 when unset: the exec
tier's replica count, which gates the tier's scrape objects and its quota term.
```

## kube-agents.credentialProxyDefaults

No notes.

## kube-agents.sizingTier

_before the define, above:_ `{{- define "kube-agents.sizingTier" -}}`

```text
The sizing tier the chart counts the three sized containers at:
      platformAgent.deployment.sizingProfile when it names medium or fleet, and
      small for small, an unset value and auto. auto starts at the operator's
      defaults at install time and is promoted by the operator later, behind its
      own ResourceQuota check, so the small row is what the install admits.
```

## kube-agents.sizingTierRows

_before the define, above:_ `{{- define "kube-agents.sizingTierRows" -}}`

```text
The medium and fleet rows for the three sized containers: for each, the keys
      the row changes from the small row (the defaults above and in footprint.yaml).
      Copies of the credentialProxyMedium*, credentialProxyFleet*,
      agentAPIAuthMediumMemoryLimit, agentAPIAuthFleetMemoryLimit,
      shellSandboxFleetMemoryLimit, agentAPIAuth{Medium,Fleet}Autopilot*Request and
      shellSandbox{Medium,Fleet}Autopilot*Request constants in
      k8s-operator/internal/controller/sizing_profile.go;
      tests/test_sizing_profile_parity.py holds them equal. autopilotRequests are
      a container's requests on GKE Autopilot: the proxy's as in
      credentialProxyDefaults, and the sidecar's and the shell's 500m and 2Gi on
      medium, 1 CPU and 4Gi on fleet. The sidecar and the shell have no Standard
      requests in a row: off Autopilot they keep the small row's.
```

## kube-agents.sizingTierOverlay

_before the define, above:_ `{{- define "kube-agents.sizingTierOverlay" -}}`

```text
A container's defaults with its tier row laid over them, per side and key, as
      resolve*Resources in the operator starts from the row before the override.
      Takes (dict "defaults" <defaults dict> "tier" <small|medium|fleet> "container"
      <credentialProxy|agentAPIAuth|shellSandbox>) and returns the merged dict as JSON.
```

## kube-agents.credentialProxyRow

_before the define, above:_ `{{- define "kube-agents.credentialProxyRow" -}}`

```text
The credential-proxy and agent-api-auth rows for the release's sizing tier:
      credentialProxyDefaults and agentAPIAuthDefaults with the tier laid over them.
      The CR template merges the proxy override over the first, as the operator does,
      so an override valid on the chosen row is not refused against the small one;
      the quota preflight merges both overrides over their rows.
```

## kube-agents.agentAPIAuthRow

No notes.

## kube-agents.credentialProxyCeilingRow

_before the define, above:_ `{{- define "kube-agents.credentialProxyCeilingRow" -}}`

```text
The row the CR template reads a request-only proxy override against when it
      checks the request against a limit the override does not set: the profile's
      row, and under auto the fleet row, the highest the active tier reaches.
      The chart cannot read the active tier (status.effectiveSizingTier), so under auto
      the template refuses only a request no row's limit admits, and leaves the row
      the install runs to the webhook and the reconciler, which read the active tier.
```

## kube-agents.sizingTierFootprintEntry

_before the define, above:_ `{{- define "kube-agents.sizingTierFootprintEntry" -}}`

```text
A footprint entry at a sizing tier: the entry's six numbers with the tier row's
      requests and limits written over them, parsed as the footprint records them, so the
      override helpers merge over the row the operator renders. An ephemeral-storage
      limit in a row sets the request too (the pod requests its limit). Takes
      (dict "workload" <footprint entry> "tier" <name> "container" <key> "autopilot"
      <bool>) and returns the entry as JSON. With autopilot set, a row's
      autopilotRequests are written in place of its requests; the quota preflight
      passes false and leaves the Autopilot requests to the two footprint helpers.
      The small tier returns the entry unchanged.
```

## kube-agents.gkeAutopilot

_before the define, above:_ `{{- define "kube-agents.gkeAutopilot" -}}`

```text
Whether the cluster is GKE Autopilot: it serves auto.gke.io's AllowlistedWorkload, the
resource the operator's isGKEAutopilot probes, at any served version, as the operator
accepts it. helm template without --api-versions sees no cluster and answers no, which
only the quota preflight (a live cluster) reads anyway.
```

## kube-agents.agentAPIAuthDefaults

_before the define, above:_ `{{- define "kube-agents.agentAPIAuthDefaults" -}}`

```text
The agent-api-auth sidecar's defaults, the agentAPIAuth* constants in
      k8s-operator/internal/controller/platformagent_manifests.go. Declared once so
      the footprint delta reads them here rather than as scattered literals;
      tests/test_agent_api_auth_sizing_parity.py holds this equal to the operator.
```

## kube-agents.agentAPIAuthResourcesCheck

No notes.

## kube-agents.shellSandboxResourcesCheck

No notes.

## kube-agents.resourcesOverrideQuantities

_before the define, above:_ `{{- define "kube-agents.resourcesOverrideQuantities" -}}`

```text
The set leaves of a container resources override, side-keyed, each quantity a trimmed
string, as JSON: `{"limits": {"memory": "3Gi"}}`. An unset leaf is skipped by
kube-agents.compactFields' rule, null (`memory: null`, Helm's way to drop a key) or the empty
string, which the CRD's quantity pattern refuses; a side holding nothing else is dropped, and
an override holding nothing renders `{}`, which `fromJson` reads as an empty dict. Trimmed
because the checks read the trimmed value and the CRD's anchored pattern refuses padding.
Quantities are strings rather than passed through toYaml: a values file's `cpu: 1.5` arrives
as a float, and the CRD types a quantity as int-or-string, so the API server refuses the bare
number. The three sizing overrides on the CR go through this, so the rule lives once.
Takes the resources map.
```

## kube-agents.resourcesOverrideBlock

_before the define, above:_ `{{- define "kube-agents.resourcesOverrideBlock" -}}`

```text
The YAML body of a resources block from the dict kube-agents.resourcesOverrideQuantities
returns: sides and names sorted so the CR reads the same on every render, each quantity
quoted. The caller indents it under its `resources:` key with nindent. Takes the dict.
```

## kube-agents.proxyVariables

_before the define, above:_ `{{- define "kube-agents.proxyVariables" -}}`

```text
The proxy variables of platformAgent.proxy as env entries, for a container the
chart renders; nothing when no proxy is set. NO_PROXY holds the defaults the
operator sets on its own pods (proxyEnv in
k8s-operator/internal/controller/platformagent_proxy.go; tests/test_chart_proxy.py
holds the two lists equal), then extraNoProxy, then platformAgent.proxy.noProxy.
Takes (dict "root" $ "extraNoProxy" <list of hosts>).
```

## kube-agents.litellmProxyEnv

_before the define, above:_ `{{- define "kube-agents.litellmProxyEnv" -}}`

```text
The proxy variables platformAgent.proxy sets on the LiteLLM container, as env
entries; nothing when no proxy is set. The operator renders the same variables
on the pods it owns (proxyEnv in
k8s-operator/internal/controller/platformagent_proxy.go), and
tests/test_chart_proxy.py holds the NO_PROXY defaults in
kube-agents.proxyVariables equal to its list:
the loopback names, the cluster's DNS suffixes, the metadata server under its
name and both addresses, and the Kubernetes API's Service address, which the
kubelet expands from the container's service environment.

LiteLLM's list also holds the host of litellm.openaiCompatible.apiBase when
the chart reaches that model server directly, that is, when
kube-agents.openaiCompatibleEgress renders an egress rule for it (an
in-cluster Service, or egressCIDRs): an in-cluster one may be written as a
bare Service name, which no default matches. A public endpoint gets no such
rule and stays behind the proxy.

The operator adds the proxy's egress rules to the litellm-policy it manages.
The chart's own static litellm-policy, rendered when the operator or the
PlatformAgent is off, takes none, and the render cannot tell a proxy that
policy already admits (a public address on port 443) from one it blocks: a
NetworkPolicy matches addresses, and the proxy is given as a name. So a proxy
is refused there, whatever its address, rather than leaving LiteLLM with
variables that may point at an address its policy blocks.
```

## kube-agents.outboundCABundle

_before the define, above:_ `{{- define "kube-agents.outboundCABundle" -}}`

```text
The CA bundle of a proxy that re-signs HTTPS (platformAgent.proxy.caBundleRef),
as {"name": ..., "key": ...}, or nothing when no bundle applies. It applies
only with httpsProxy set: platform-agent-cr.yaml refuses the bundle without
one, and this repeats the test for a render with the PlatformAgent off.
```

## kube-agents.crdFieldGuard

_before the define, above:_ `{{- define "kube-agents.crdFieldGuard" -}}`

```text
Fails the render when the installed PlatformAgent CRD does not declare a field a set value
needs. `helm upgrade` never applies crds/, and an API server serving a CRD from before the
field admits the CR with the value pruned, so the operator reads nothing while the release
record carries the override, and nothing says so. Reads the storage version's schema, walks
the given property path under spec and checks the field is among its properties. `lookup` is
empty under `helm template`, so the guard fires only against a live install.
Takes (dict "value" <the values key, for the message> "path" <list of property names under
spec, e.g. (list "deployment" "credentialProxy")> "field" <the property that must exist>).
```

## kube-agents.agentProfileFieldGuard

_before the define, above:_ `{{- define "kube-agents.agentProfileFieldGuard" -}}`

```text
kube-agents.crdFieldGuard's twin for a top-level AgentProfile spec field the
      chart renders: helm upgrade doesn't apply crds/, and an AgentProfile CRD from
      before the field prunes it silently, which for a routing field like
      yieldToPinned changes where tasks go with no error.
```

## kube-agents.agentProfileScriptFieldGuard

_before the define, above:_ `{{- define "kube-agents.agentProfileScriptFieldGuard" -}}`

```text
kube-agents.agentProfileFieldGuard's twin for a field of a spec.scripts entry
(spec.properties.scripts.items.properties in the CRD): where the installed
AgentProfile CRD has no such field, the render fails naming spec.scripts[].<field>
and the apply command, since helm upgrade doesn't apply crds/ and the API server
would prune the field silently. Takes (dict "value" <what renders it> "field"
<the field>). kube-agents.helpersScriptBusField calls it only where it renders
bus: true (a required name), so an empty kube-agents.helpersScriptBus looks
nothing up.
```

## kube-agents.credentialProxyMemoryFloorBytes

No notes.

## kube-agents.quotaRequirements

_inside the define, above:_ `{{- if .Values.operator.enabled -}}`

```text
Helm renders quota-preflight.yaml before operator-deployment.yaml, so on a
      namespace with a ResourceQuota the workload loop below would read a bad
      operator.resources.limits.memory first and parseBytes would refuse it with
      "please report it" before the operator template could name the key. Both
      readers call the check, as both readers of the credential-proxy override
      call kube-agents.containerResourcesCheck. Gated as the operator template
      and the workload loop below are: a chart that renders no manager has no
      limit to hold to the floor.
```

_inside the define, above:_ `{{- if not (index $footprint "operatorRendered") -}}`

```text
The footprint is the only source for the operator-rendered pods, which are most of
      the release. If it is missing or unparseable every one of them silently counts as
      zero and the preflight waves through a quota that cannot fit the release — the exact
      failure it exists to prevent, now with a green light in front of it.
```

_inside the define, above:_ `{{- /* The surge pods every chart workload's rollout can add (kube-agents.surgePods), the figure`

```text
Largest single pod among the workloads that roll with a surge Pod. Used only to size
      the remediation patch, never the pass/fail threshold: a quota raised to exactly
      used+required fits the release at rest and then stalls its first rollout, which is the
      failure values.yaml warns about under hindsight.api.rollingUpdate. Rollouts are
      per-workload, so room for one surge Pod at a time is enough.
```

_inside the define, above:_ `{{- $chartSurgePods := 0 -}}`

```text
The surge pods every chart workload's rollout can add (kube-agents.surgePods), the figure
      kube-agents.chartQuotaPods stamps.
```

_inside the define, above:_ `{{- $spPods := 0 -}}`

```text
The scope publisher's Job pods in the totals, for the refusal's note.
```

_inside the define, above:_ `{{- $chartWorkloads := include "kube-agents.chartWorkloads" . | fromJsonArray -}}`

```text
The chart's own workloads (kube-agents.chartWorkloads), the same list chartQuotaPods
      reads for the operator's session quota.
```

_inside the define, above:_ `{{- $surgePods := 0 -}}`

```text
A workload scaled to zero has no pod to surge from, so it sizes no patch.
```

_inside the define, above:_ `{{- $chartSurgePods = include "kube-agents.satAdd" (dict "a" $chartSurgePods "b" $surgePods) | int64 -}}`

```text
chartSurgePods totals every rollout's surge pods, the figure chartQuotaPods stamps
          for the operator's session quota. The patch's surge room stays one pod of the
          largest surging workload: enough for a rollout to make progress, since the
          ReplicaSet controller creates the next surge pod as quota frees up.
```

_inside the define, above:_ `{{- if include "kube-agents.hindsightEnabled" . -}}`

```text
Hindsight's PostgreSQL claim, from the same key templates/hindsight.yaml renders the
      volumeClaimTemplate request from.
```

_inside the define, above:_ `{{- if or (kindIs "invalid" $pgStorage) (eq (toString $pgStorage) "") -}}`

```text
values.schema.json closes hindsight.postgresql to image, resources and storage, but
        `additionalProperties: false` rejects extra keys rather than requiring the ones
        listed, and the schema has no `required` anywhere. So `storage: null` is valid
        input that parses as 0 and under-counts requests.storage by the whole claim,
        passing a quota that cannot hold it. The StatefulSet would render an empty request
        from the same key, so failing here is the honest answer.
```

_inside the define, above:_ `{{- if .Values.platformAgent.enabled -}}`

```text
Operator-rendered workloads (footprint.yaml)
```

_inside the define, above:_ `{{- $agentReplicas := include "kube-agents.replicaCount" (((.Values.platformAgent.deployment | default dict).availabilit`

```text
The agent pod is the one operator-rendered workload that scales: the gateway
        Deployment takes spec.replicas from availability.replicas, while the shell
        StatefulSet and the credential proxy stay at 1. The operator now caps the gateway
        at one replica (supportedGatewayReplicas in manifest_helpers.go), so above one
        this multiply and the surge below over-count; that errs towards refusing a quota
        rather than passing one the pods will not fit. The footprint records one
        pod's worth, so it is multiplied here — without this an HA install passes the
        check and then leaves its extra replicas Pending, which is the failure this
        whole template exists to prevent. An absent value means the operator's own
        default of 1; an explicit 0 means 0, and the CRD allows it.
```

_inside the define, above:_ `{{- range $key := list "a2aNats" "a2aCallout" "a2aVerifier" "a2aGateway" "a2aProvision" "a2aKvCompact" -}}`

```text
The A2A stack (NATS, the auth callouts, the verifiers, the A2A
        gateway, the provisioning Job, the session-state compact Job, the hermes-bridge container in the agent pod and
        the JetStream claims) sits in footprint.yaml beside the rest of the operator's
        workloads, and the generator refuses a golden without it. A footprint missing one
        of those entries would count the stack as zero, so each is required here.
```

_inside the define, above:_ `{{- $aaResources := (((.Values.platformAgent.deployment | default dict).agentAPIAuth | default dict).resources) | defaul`

```text
The agent-api-auth sidecar is one container of this pod, so its default
        requests and limits are already in agentPod.base above. A
        spec.deployment.agentAPIAuth.resources override (resolveAgentAPIAuthResources
        in the operator) changes them per key, so add the override-minus-default
        delta here before the pod is multiplied by replicas, the same accounting
        kube-agents.credentialProxyFootprint does for the proxy's own pod. Without
        it the preflight passes a quota the raised sidecar will not fit, and the
        gateway's Recreate rollout then deletes the running Pod before the quota
        refuses the larger one. The defaults are the agentAPIAuth* constants in
        k8s-operator/internal/controller/platformagent_manifests.go: 150m and 384Mi
        requests, 1 CPU, 2Gi memory and 2Gi ephemeral-storage limits; the sidecar
        declares no ephemeral request, which the API server defaults to the limit,
        so the base counts 2Gi on both ephemeral sides.
```

_inside the define, above:_ `{{- $defCpuReq := include "kube-agents.parseCpuMillis" (index $aaReqDef "cpu") | int64 -}}`

```text
Default sidecar figures as the numbers the footprint uses: the small row, which
        the footprint entry was summed from and the delta below is taken against.
```

_inside the define, above:_ `{{- $aaRow := include "kube-agents.agentAPIAuthRow" . | fromJson -}}`

```text
The row the override merges over: the small defaults with the release's sizing
        tier laid over them (kube-agents.agentAPIAuthRow), as resolveAgentAPIAuthResources
        starts from the tier's row in the operator. Under small the row is the defaults
        and the delta is the override's alone; under medium or fleet the row's raised
        memory limit is part of the delta on every key the override leaves alone, and
        on GKE Autopilot so are the row's autopilotRequests. The refusal rule is read
        against the Standard row, as the operator's validator reads it.
```

_inside the define, above:_ `{{- $mCpuReq := $rowCpuReq -}}{{- with include "kube-agents.declaredQuantity" (dict "value" (index $aaReq "cpu") "fallba`

```text
Merged over the row, the pod the operator would render. The sidecar declares
        no ephemeral request, which the API server defaults to the limit, so both ephemeral
        sides start at the row's limit and the request follows an override of the limit
        unless set explicitly.
```

_inside the define, above:_ `{{- /* The refusal is the operator's exact resource.Quantity comparison, so it reads the`

```text
The operator refuses a zero limit or a request above its limit (validateContainerResources)
        and renders the sidecar at its defaults, Degraded. agentAPIAuthResourcesCheck above does not
        refuse those -- they stay the operator's and the webhook's -- so the preflight must count the
        override's delta only for an override the operator will actually render, or it under- or
        over-counts the pod against the quota the operator never asks for.
```

_inside the define, above:_ `{{- $mCpuLimRaw := include "kube-agents.declaredQuantity" (dict "value" (index $aaLim "cpu") "fallback" (index $aaLimRow`

```text
The refusal is the operator's exact resource.Quantity comparison, so it reads the
        merged raw quantities through kube-agents.quantityExact rather than the rounded
        $mMemLim/$mMemReq integers above: parseBytes and parseCpuMillis ceil an m/u/n
        quantity, so a limit half a byte under a default request rounds up onto it and the
        integer gate would miss a crossed pair the operator refuses. The proxy's CR block
        decides the same thing on the same exact figures (platform-agent-cr.yaml). The
        rounded integers stay the quota-sum arithmetic, which wants the whole-byte figure.
```

_inside the define, above:_ `{{- if $aaRefused -}}`

```text
A refused override is rendered at the row (the defaults under small), so the
        row's figures are what the quota has to fit.
```

_inside the define, above:_ `{{- $podReqCpu = include "kube-agents.satAdd" (dict "a" $podReqCpu "b" (sub $mCpuReq $defCpuReq)) | int64 -}}`

```text
satAdd, not add: an admitted sidecar limit near 2^63 carries the pod sum past
        int64 and would wrap `required` negative. The sub stays plain -- a merged
        figure minus its default is always below the merged figure and cannot wrap.
```

_inside the define, above:_ `{{- $hermes := (index (.Values.platformAgent.harness | default dict) "hermes") | default dict -}}`

```text
The dashboard is another container in the agent pod rather than a pod of its own,
        so it scales with the same replica count and adds no pod. Its flag is
        harness.hermes.dashboardEnabled; reading it one level up at harness.dashboardEnabled
        matches nothing, leaves this branch dead, and counts the dashboard even when it is
        switched off. `null` there means "no opinion", so the CRD default (true) applies.
```

_inside the define, above:_ `{{- $podReqCpu = include "kube-agents.satAdd" (dict "a" $podReqCpu "b" ($dash.cpuMillisRequest | default 0 | int64)) | i`

```text
satAdd: the pod sum above may already be the saturated ceiling from a huge
          sidecar override, which a plain add would wrap.
```

_inside the define, above:_ `{{- $bridge := index $op.agentPod "hermesBridge" -}}`

```text
Next mode's hermes-bridge is another container of the agent pod, so like the
        dashboard it scales with the agent's replicas and adds no pod. The operator sizes it
        from its own env (a2aRenderedBridgeResources), which this chart sets through
        operator.extraEnv. The chart does not re-implement that reader -- its JSON decoding,
        refusal rules and valueFrom are the operator's -- it bounds it from above. With no
        A2A_BRIDGE_RESOURCES set, the bridge is the operator's default (hermesBridge). With
        it set, in any form, the bridge is counted at no less than the agent container's size
        (hermesBridgeOverrideFloor): a stand-in above the default for an override this
        cannot read, such as one given by valueFrom. An A2A_BRIDGE_RESOURCES whose figures
        read cleanly as quantities can only raise that, per key, never lower it. Nothing here
        fails the render: a figure it cannot read is left out, and the agent-size floor
        stands. Over-counting is this preflight's direction of error. A2A_BRIDGE_EXECUTOR
        does not change the count: the bridge runs one executor, and the operator sizes it
        the same whatever that variable says.
```

_inside the define, above:_ `{{- $quantity := "^(([0-9]+(\\.[0-9]*)?)|(\\.[0-9]+))(([KMGTPE]i)|[numkMGTPE]|([eE][-+]?[0-9]+))?$" -}}`

```text
The CRD's quantity grammar, as agentAPIAuthResourcesCheck holds an override
              to: parseCpuMillis and parseBytes read every form it admits, so a figure
              that matches never reaches their fail. A JSON number arrives as a float,
              which toString may print with an exponent; the grammar admits that too.
```

_inside the define, above:_ `{{- $targets := list (printf "%sRequest" $field) -}}`

```text
A limit also floors the request: the API server defaults an omitted
                      request to its limit.
```

_inside the define, above:_ `{{- $reqPods = include "kube-agents.satAdd" (dict "a" $reqPods "b" (include "kube-agents.satMul" (dict "a" ($base.pods |`

```text
satMul/satAdd: the pod sum times the replica count is where an admitted
        override most easily passes int64 -- a figure under 2^63 doubles over it at
        two replicas -- so both the multiply and the accumulation saturate.
```

_inside the define, above:_ `{{- if gt $agentReplicas (int64 1) -}}`

```text
Only an HA gateway surges. The operator gives the gateway Deployment a
        RollingUpdate strategy only above one effective replica and renders
        `strategy: Recreate` otherwise (resolveDeploymentReplicasAndStrategy in
        k8s-operator/internal/controller/manifest_helpers.go), and it caps the count at
        one, so every gateway it renders today is Recreate. A
        Recreate rollout deletes the old Pod before creating the new one, so it needs no
        extra room. Counting the agent pod here at one replica made it win the max on
        every default install — it is the largest workload in the release — and the
        printed patch then asked for an agent pod's worth of CPU, memory and ephemeral
        storage that the release can never consume.
```

_inside the define, above:_ `{{- /* The credential proxy and the shell sandbox are the operator-rendered workloads of`

```text
Workloads rendered by the operator outside the agent pod (e.g. shellSandbox,
        credentialProxy, and any future workload added to operatorRendered). Iterating
        generic keys here ensures that any workload summed into extract_footprint is
        automatically counted by the preflight without requiring manual template edits.
        agentPod and storage are handled separately above and below.
```

_inside the define, above:_ `{{- $proxyOverride := (((.Values.platformAgent.deployment | default dict).credentialProxy | default dict).resources) | d`

```text
The credential proxy and the shell sandbox are the operator-rendered workloads of
        their own pod with a sizing override: each footprint entry takes its override
        (platformAgent.deployment.credentialProxy.resources,
        platformAgent.harness.experimental.shellSandbox.resources) over it per key
        (kube-agents.credentialProxyFootprint, kube-agents.shellSandboxFootprint) before it
        is summed, so a raised memory limit is counted here as the pod the operator will
        write, rather than the preflight passing a quota the release will not fit. The
        proxy's CR block fails the render on a zero limit, a crossed pair set together, and
        a request set alone above its ceiling row's limit, the fleet row under auto; the
        sandbox's leaves all of it to the operator. Each footprint helper counts an
        override the operator refuses against the row counted here at that row
        (kube-agents.credentialProxyOverrideRefused, kube-agents.shellSandboxOverrideRefused),
        the defaults the operator then renders: under auto, a proxy request set alone
        between the small and the fleet limits renders and is refused at the small tier. An
        ephemeral-storage limit set alone is counted as a request of that size too: the
        operator renders the ephemeral-storage request equal to the limit where the
        override sets none. On GKE Autopilot the proxy's helper runs without an override too,
        because the operator requests more there than footprint.yaml records. The
        agent-api-auth sidecar has a sizing override too, but it is a
        container of the agent pod, so its delta is added to agentPod above rather than
        counted here.
```

_inside the define, above:_ `{{- $sizingTier := include "kube-agents.sizingTier" . -}}`

```text
platformAgent.deployment.sizingProfile: the proxy's and the shell's footprint
        entries are the small row, so under medium or fleet each entry is first taken
        to the tier's row (kube-agents.sizingTierFootprintEntry), and the override, the
        Autopilot requests (the proxy's, and under medium or fleet the shell's) and the
        refusal rule are then read against that row, as the operator reads them. auto
        counts as small: the operator promotes it later behind its own ResourceQuota
        check.
```

_inside the define, above:_ `{{- /* footprint.yaml counts the bus at the default three NATS servers. With`

```text
The A2A stack's own workloads are entries here too: NATS, the auth callouts, the
        verifiers, the console, the A2A gateway and the provisioning Job, each a total
        over its replicas. None has a sizing override in the chart. An entry marked
        `surges` (the callouts and verifiers, which roll RollingUpdate with
        maxUnavailable 0) sizes the patch's surge room by one of its pods: with LiteLLM
        off, the chart's own workloads may leave less room than a callout needs to
        roll.
```

_inside the define, above:_ `{{- $busOne := eq (toString ((((.Values.platformAgent | default dict).harness | default dict).tuning | default dict).bus`

```text
footprint.yaml counts the bus at the default three NATS servers. With
        platformAgent.harness.tuning.busReplicas: 1 the operator renders one, so the
        a2aNats entry and the JetStream claims (storage, below) count a third: per pod
        and per claim, times one. An existing one-server bus with the value unset is
        still counted at three, since the chart cannot see what runs (the upgrade note
        says so).
```

_inside the define, above:_ `{{- $reqPods = include "kube-agents.satAdd" (dict "a" $reqPods "b" (include "kube-agents.replicaCount" $workload.pods | `

```text
satAdd: a total above may already be the saturated ceiling from a huge
            agent-pod override, which a plain add here would wrap back negative.
```

_inside the define, above:_ `{{- $execReplicas := include "kube-agents.credentialProxyExecReplicas" . | int64 -}}`

```text
The credential broker's exec tier: one replica's worth from the footprint
        (operatorRenderedPerReplica, read from the operator's one-replica golden),
        times platformAgent.deployment.credentialProxy.exec.replicas. Outside the loop
        above, which sums each operatorRendered entry once. A positive count with no
        entry fails rather than counting the tier as zero. Its cpu, memory and
        ephemeral storage are fixed (credential_proxy_exec_tier.go), so an override
        of the broker's resources does not reach it and the entry is counted as it
        is. No surge term: the tier rolls with maxSurge 0 and maxUnavailable 1, so
        a rollout replaces a pod in place and adds none. This
        counts the quota only; whether the nodes have room for a 2 CPU pod is the
        scheduler's, which this cannot see.
```

_inside the define, above:_ `{{- $teamsValues := .Values.platformAgent.integration.teams | default dict -}}`

```text
The Teams inbound receiver: one pod while platformAgent.integration.teams.inbound
        is enabled beside teams.enabled, at the footprint's per-pod entry
        (operatorRenderedPerReplica.teamsInboundReceiver, read from the operator's fixed
        constants, so no resources override reaches it). Outside the loop above: the
        default golden renders no receiver. A switch on with no entry fails rather than
        counting the pod as zero. No surge term: the receiver rolls Recreate.
```

_inside the define, above:_ `{{- $session = include "kube-agents.quotaSessionShare" . | fromJson -}}`

```text
The session pods (a2a-worker): the gateway creates one per delegation or /session
        conversation, up to maxSessions at once, in this namespace. No golden renders one,
        so the footprint carries one pod's worth (operatorRenderedPerReplica.sessionPod,
        read from the session env the operator renders on the gateway) and the default
        cap. Each key a platformAgent.harness.tuning.sessionResources override sets
        replaces the default, as the operator's resolver does; ephemeral storage is fixed.
        The share is kube-agents.quotaSessionShare's, computed always and reported apart
        in the requirements (the session* keys); kube-agents.quotaCountsSessions decides whether it is in the
        totals the hard check compares. No surge term: a session pod is not rolled. Exactly
        maxSessions: the gateway can briefly run one more while it replaces a session at the
        cap, or overshoot in its count-then-create race; the operator's own session quota
        has a margin for that, and this check does not.
```

_inside the define, above:_ `{{- $flaggedFile := .Files.Get "files/flagged-pods.yaml" | fromYaml -}}`

```text
Standing pods behind an opt-in operator flag (files/flagged-pods.yaml: the OKF
        memory curator, #5566). The MCP server and the profile dispatcher, both on by
        default, are in footprint.yaml; switched off (operator.mcpServer.enabled or
        operator.profileDispatcher.enabled false) each is still counted, which over-counts
        by its one pod in the safe direction. The operator renders each flagged pod only while
        its flag is set in operator.extraEnv, so no golden
        renders it and footprint.yaml has no entry for it. An entry's flag is read as the operator reads it, the last setting
        winning: enabledWhen "true" takes only that value, nonBlank any value that isn't blank.
        A setting the chart cannot read -- a valueFrom, a non-string value, a string holding
        a $(VAR) reference the kubelet expands -- counts as on; none, null or another literal
        leaves it out. A missing or unreadable file fails the render, as footprint.yaml does. Each rolls Recreate at its replicas,
        so it sizes no surge.
```

_inside the define, above:_ `{{- $flagEnv := list -}}`

```text
The flags first-class values set, then extraEnv: the
        order operator-deployment.yaml renders them in, so the last setting wins here too.
```

_inside the define, above:_ `{{- $transientFile := .Files.Get "files/transient-pods.yaml" | fromYaml -}}`

```text
The scope publisher's Job pod (files/transient-pods.yaml, #4816): the operator
        starts one every 15 minutes, never two at once, where the gateway pod policy is on,
        whatever the scope declares (#7106). No golden renders the Job, so footprint.yaml
        has no entry for it. The policy is on where the chart renders it, or
        where operator.extraEnv sets A2A_GATEWAY_POD_POLICY to "true" or in a form the chart
        cannot read. extraEnv overrides the chart's entry, so one setting it off would turn the
        publisher off; this counts the pod anyway, an over-count by design.
```

_inside the define, above:_ `{{- $scope := .Values.platformAgent.scope -}}`

```text
Before #7106 the pod counted only for a scope naming one of these; the
          refusal says what changed only where this release changed it.
```

_inside the define, above:_ `{{- $election := true -}}`

```text
The A2A gateway's standby: the operator runs it at two replicas under the
        election (on unless operator.extraEnv sets A2A_GATEWAY_ELECTION to "false"),
        rolling with a surge pod, once a gateway on its image holds the Lease. No golden
        renders that (no pod holds the Lease there), so footprint.yaml counts one gateway
        pod and no surge, and the second pod and the surge room are added here. The chart
        sets no availability.a2aGateway.replicas, so this counts the default of two.
```

_inside the define, above:_ `{{- $storage := (index $op "storage") | default dict -}}`

```text
Claims are release-scoped rather than per-replica, so they are not multiplied.
        The totals include the NATS bus's JetStream claims, one per server; busClaims
        and busClaimBytesRequest say how many and how much, so that busReplicas: 1
        (above) can count one of them.
```

_inside the define, above:_ `{{- $storageValues := .Values.platformAgent.storage | default dict -}}`

```text
platformAgent.storage.size resizes the agent's data claim and the sandbox's data
        claim together, and footprint.yaml counts each of them at the operator default.
        So each claim moves by (size - default): dataClaims x the difference, which is
        negative for a size below the default. Absent keys mean a footprint.yaml from
        before them, which would leave the claims at the default in silence.
        satMul/satAdd, as above: parseBytes clamps an oversized size to MaxInt64,
        and dataClaims times that would wrap the total negative. Both take a
        negative delta.
```

_inside the define, above:_ `{{- with $storageValues.expectedClusterProfiles -}}`

```text
expectedClusterProfiles raises the agent's claim alone, to at least base +
          N x per-profile rounded up to whole GiB: the operator's dataVolumeBaseSize and
          perClusterProfileStorage, which tests/test_chart_expected_cluster_profiles.py
          pins equal to these.
```

_inside the define, above:_ `{{- $warmCount := include "kube-agents.clampInt64" ($session.warmSessions | default 0) | int64 -}}`

```text
warmSessions only where warm pods run (the session route), so an install without
      them reports what it did before the field.
```

## kube-agents.quotaCountsSessions

_before the define, above:_ `{{- define "kube-agents.quotaCountsSessions" -}}`

```text
Whether the hard quota check counts the session pods at the cap. The one switch for
      that decision: the share itself is always computed and reported (the session* keys
      of kube-agents.quotaRequirements), and the installer's summary prints it either way.
```

## kube-agents.quotaSessionShare

_before the define, above:_ `{{- define "kube-agents.quotaSessionShare" -}}`

```text
The session pods' quota share at the cap, as JSON: maxSessions and the totals, keyed
      as kube-agents.quotaRequirements keys its own.
      maxSessions is platformAgent.harness.tuning.maxSessions, else the footprint's default
      (the operator's resolveA2AMaxSessions); requests and limits are the footprint's
      session pod with each key a platformAgent.harness.tuning.sessionResources override
      sets laid over it, then each request held to its limit (ResolveSessionResources in
      k8s-operator/api/v1alpha1). A footprint with no session pod fails rather than counting
      sessions as zero. The warm session pods count as session pods: warmSessions is
      platformAgent.harness.tuning.warmSessions, else 1 (the operator's DefaultWarmSessions),
      held to maxSessions less one, as the operator's a2aWarmSessionsAt holds it, and 0
      unless defaultRoute is session (unset means platform). A narrow TASKS stream can fund fewer; this counts the most
      the install can run. Takes the root context.
```

_inside the define, above:_ `{{- include "kube-agents.sessionResourcesCheck" (dict "resources" $tuning.sessionResources "prefix" "platformAgent.harne`

```text
The installer summary in NOTES.txt and the preflight can render before the CR
      template, so a malformed override must fail here naming its key, not in the
      quantity parsers below with "please report it".
```

_inside the define, above:_ `{{- $routeDefault := "platform" -}}`

```text
The route an unset defaultRoute means: the operator's default (an unset
      spec.harness.tuning.defaultRoute resolves to platform, a2aSpecDefaultRoute). Warm pods
      run only on the session route, so anywhere else they add nothing here.
```

_inside the define, above:_ `{{- $set := dict -}}`

```text
ResolveSessionResources (k8s-operator/api/v1alpha1), key by key: a key counts as
      set only as a positive quantity, so zero or a negative one (a CR typo the gateway
      would refuse at start) keeps its default. Negative is read off the sign before
      parsing, since the quantity parsers take no sign.
```

_inside the define, above:_ `{{- $memoryLimit := $pod.memoryBytesLimit | int64 -}}`

```text
The memory limit's default follows the install's kubectl cost tier (#6988): the
      operator's kubectlCostTier reads spec.deployment.env's first literal
      KUBEAGENTS_KUBECTL_COST_TIER entry, trimmed and lowercased, and on "fleet" the session
      pod's limit defaults to the footprint's memoryBytesLimitFleet
      (ResolveSessionResourcesForTier). An entry with a valueFrom is never read; an empty
      valueFrom counts as none, since the CR template drops it.
```

_inside the define, above:_ `{{- range $resource := list "cpu" "memory" -}}`

```text
Then, per resource, a request above its limit: with the request set and the limit
      not, the limit rises to the request (requests.memory: 4Gi alone runs 4Gi/4Gi);
      otherwise the request drops to the limit (limits.memory: 256Mi alone runs
      256Mi/256Mi).
```

_inside the define, above:_ `{{- if include "kube-agents.gkeAutopilot" . -}}`

```text
On GKE Autopilot the pod is admitted at Autopilot's figures, not the gateway's, and
      a namespace ResourceQuota counts what is admitted. The requests are modeled as the
      rest of this file models Autopilot, without Pod bursting: each CPU request rounds up
      to a multiple of 250m, 250m at least; a memory request is 512Mi at least; and the
      pair is held inside Autopilot's 1 to 6.5 GiB per vCPU, memory raised for a large CPU
      request and CPU raised for a large memory request, as Autopilot raises them. With
      bursting the minimums are lower, so the requests over-count there. The limits are
      the resolved limits, each raised to its request: without bursting Autopilot sets them
      equal to the requests, below this, and with bursting it keeps them, so counting the
      larger is the safe side either way, as the credential proxy's limits are counted.
```

_inside the define, above:_ `{{- $cpuReq = max (include "kube-agents.clampInt64" (mulf (ceil (divf (float64 $cpuReq) 250.0)) 250.0) | int64) 250 | in`

```text
In float64, rounded up and clamped like satAdd and satMul, so an oversized
        override saturates rather than wrapping, and no step truncates before the
        round-up. 1.625 GiB (1744830464 bytes) is one 250m step at 6.5 GiB per vCPU.
```

_inside the define, above:_ `{{- $memFloor := include "kube-agents.clampInt64" (ceil (divf (mulf (float64 $cpuReq) 1073741824.0) 1000.0)) | int64 -}}`

```text
At least 1 GiB per vCPU.
```

_inside the define, above:_ `{{- $cpuFloor := include "kube-agents.clampInt64" (mulf (ceil (divf (float64 $memReq) 1744830464.0)) 250.0) | int64 -}}`

```text
At most 6.5 GiB per vCPU: CPU of at least memory / 6.5 GiB, in 250m steps.
```

_inside the define, above:_ `{{- if gt $warm 0 -}}`

```text
Named only where warm pods run, so an install off the session route reads as it did
      before the field.
```

## kube-agents.quotaCheckItems

_inside the define, above:_ `{{- $quotaReports := list -}}`

```text
Every deficient quota, not the first one. `fail` inside the loop reported one quota
      per render, so a namespace with two of them was a patch-and-retry cycle — and the
      whole value of this check is telling the operator what to fix in one pass.
```

_inside the define, above:_ `{{- $operatorOwned := false -}}`

```text
A quota a PlatformAgent owns is the operator's session-pod bound
        (pods: maxSessions plus a headroom, buildA2ASessionQuota), which it puts back on every
        reconcile (server-side apply), so a patch printed against it would be reverted and the
        upgrade refused again. Its size is spec.harness.tuning.maxSessions's to raise, and the
        headroom's to cover the release (gke-labs#3848), not this check's to diagnose.
```

_inside the define, above:_ `{{- else -}}`

```text
Scoped quota: it applies to a subset of pods this template cannot identify, so
          comparing the whole release against it would be wrong in both directions.
```

_inside the define, above:_ `{{- $surgeRoom := 0 -}}`

```text
Named $surgeRoom rather than the fencepost name used by
            kube-agents.rollingUpdateFenceposts: tests/test_deployments_rollout_quota.py
            scans this whole file for an unguarded reassignment of that name, which would be
            a rollingUpdate fencepost pinned for every install. This is a different quantity
            — the headroom the remediation patch leaves — and sharing the name would make
            that check unreadable.
```

_inside the define, above:_ `{{- $isClaimShaped := false -}}`

```text
Claim-shaped keys. A PersistentVolumeClaim outlives the release that created it:
            the shell StatefulSet sets persistentVolumeClaimRetentionPolicy Retain/Retain, so
            `helm uninstall` leaves its claims behind and they appear in `used` on the next
            install — claims this release will reuse by name rather than create again.
            Charging them twice refused a reinstall into a namespace sized exactly for the
            release, and the patch it printed asked for 50% more claims than the release
            will ever hold. `hard` still has to fit the release, which is the comparison
            that catches a quota genuinely too small.
```

_inside the define, above:_ `{{- $surgeRoom = int64 $r.surgeLimitsEphemeral -}}`

```text
A surge Pod brings its ephemeral storage with it, same as its CPU and memory.
```

_inside the define, above:_ `{{- $isBytes = true -}}`

```text
No surge room: a surge Pod mounts the existing claim rather than creating one.
```

_inside the define, above:_ `{{- $surgeRoom = 1 -}}`

```text
One surge Pod, for the same reason as the CPU and memory surge.
```

_inside the define, above:_ `{{- $patchTarget = add $usedVal $req $surgeRoom -}}`

```text
used + required + one surge Pod. Exactly used+required fits the release at
                  rest and then stalls its first rolling update.
```

_inside the define, above:_ `{{- $patchTarget = add $req $surgeRoom -}}`

```text
On upgrade — and for claim-shaped keys on install, where retained PVCs from a
                  previous install may already sit in `used` — adding `used` asks for the
                  release twice: a release needing 6 pods with 4 running was told to patch to
                  11 where 7 does, and a 22Gi claim requirement with 22Gi retained asked for
                  44Gi. What a neighbouring workload holds is in `used` too and cannot be told
                  apart from the release's own, so this is the release's need plus a surge Pod
                  — right in a namespace the release has to itself, and short by the neighbours'
                  share in one it does not.
```

_inside the define, above:_ `{{- $hardFormatted = toString $hardRaw -}}`

```text
The quota's own spelling, not a re-rendering of it: `hard 10G` is what
                  `kubectl describe resourcequota` shows, so echoing it verbatim is both
                  shorter and easier to match up than any unit this could pick.
```

_inside the define, above:_ `{{- if and (eq (include "kube-agents.quotaCountsSessions" $ctx) "true") (gt (include "kube-agents.clampInt64" ($r.sessio`

```text
Name the session share when the totals carry it, so a quota sized for the
            standing release reads why it no longer fits, and what scales it.
```

_inside the define, above:_ `{{- if gt (int64 ($r.scopePublisherPods | default 0)) 0 -}}`

```text
The scope publisher's Job pod, counted on every scope since #7106 (only for a
            scope naming a folder, organization, Shared VPC host or Metrics Scope before), so
            a quota that fit the release before reads what changed.
```

## kube-agents.footprintPriceRegion

_before the define, above:_ `{{- define "kube-agents.footprintPriceRegion" -}}`

```text
Footprint summary: what the release asks of the cluster, and a modeled monthly cost.

kube-agents.footprintSummary prints the totals kube-agents.quotaRequirements returns (the
requests, as the preflight sums them) with a monthly cost modeled from us-central1 GKE
Autopilot list prices. NOTES.txt prints it on every install and upgrade that leaves
quotaPreflight.enabled on (a dry run included; `helm template` renders no notes), with no
quota gate: the preflight sums only when lookup finds a ResourceQuota, this sums on every
render, so the refusals inside quotaRequirements reach a quota-less namespace and `helm
template` through it (the doc block above quotaRequirements says which), and
install.sh's pre-flight summary renders the same template through a throwaway chart holding
this file and a one-line probe (print_footprint_summary in
scripts/installer/installer_common.sh), passing --api-versions for the Autopilot resource
kube-agents.gkeAutopilot probes unless its tfvars say a Standard cluster, so the installer
prints the figures the notes carry (its Terraform apply shows no notes; `helm get notes`
does, after the apply). The
rates below are pinned list prices rather than a lookup, and they are applied to the declared
requests, so the figure is a model: it excludes model tokens, Autopilot's per-Pod minimums and
request rounding, ephemeral-storage requests, node-level overheads and anything outside the
release; on a Standard cluster the bill is the node pools, which pod requests do not price. The
per-cluster GKE fee is given on its own line because it is not per release. The text is
display-only; nothing decides on it. tests/test_footprint_summary.py pins the figures against
the formula.
```

## kube-agents.footprintPriceCpuPerVcpuHour

_before the define, above:_ `{{- define "kube-agents.footprintPriceCpuPerVcpuHour" -}}`

```text
GKE Autopilot general-purpose list prices in that region: per vCPU-hour, per GiB-hour of
      memory, and per GiB-month of balanced persistent disk (pd-balanced, GKE's default
      StorageClass; SSD-backed, but not the pd-ssd class, which costs more).
```

## kube-agents.footprintPriceMemoryPerGiBHour

No notes.

## kube-agents.footprintPriceBalancedDiskPerGiBMonth

No notes.

## kube-agents.footprintHoursPerMonth

_before the define, above:_ `{{- define "kube-agents.footprintHoursPerMonth" -}}`

```text
The hours Google bills a month at, so the hourly rates become a monthly figure.
```

## kube-agents.footprintClusterFeePerMonth

_before the define, above:_ `{{- define "kube-agents.footprintClusterFeePerMonth" -}}`

```text
The GKE cluster management fee, per cluster and per month.
```

## kube-agents.footprintSummary

_inside the define, above:_ `{{- $counted := eq (include "kube-agents.quotaCountsSessions" .) "true" -}}`

```text
The standing release only: the session pods come and go with conversations, so
      they are reported on their own line and kept out of the figures and the cost,
      whether or not the quota check counts them.
```

## kube-agents.quotaPreflight

No notes.
