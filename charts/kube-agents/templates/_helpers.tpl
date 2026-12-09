{{/*
Chart name and version, as the helm.sh/chart label value.
*/}}
{{- define "kube-agents.chart" -}}
{{ printf "%s-%s" .Chart.Name .Chart.Version | replace "+" "_" | trunc 63 | trimSuffix "-" }}
{{- end }}

{{/*
Common labels applied to every rendered object.

part-of is a constant, not a template value: it is the key the project-wide
footprint query selects on (-l app.kubernetes.io/part-of=kube-agents), so an
object that renders without it is invisible to every doc'd cleanup and audit
command. See the Resource labels reference page for the contract this shares
with the operator, the kustomizations, and the provisioner.
*/}}
{{- define "kube-agents.labels" -}}
helm.sh/chart: {{ include "kube-agents.chart" . }}
app.kubernetes.io/managed-by: {{ .Release.Service }}
app.kubernetes.io/instance: {{ .Release.Name }}
app.kubernetes.io/part-of: kube-agents
app.kubernetes.io/version: {{ .Chart.AppVersion | quote }}
{{- end }}

{{/*
The registry prefix images built from this repo resolve under, or "" to leave
them on their public defaults. Takes the root context.
*/}}
{{- define "kube-agents.imageRegistry" -}}
{{- (.Values.global | default dict).imageRegistry | default "" | trimSuffix "/" -}}
{{- end }}

{{/*
The same for images this project does not build (LiteLLM, fluent-bit, the
GitHub token minter, Hindsight, the cleanup hook). Empty leaves them on their
upstream registries; it does NOT fall back to imageRegistry. That matches
third_party_registry_prefix in scripts/installer/common.sh and
local.third_party_registry in terraform/examples/full-install/main.tf, so an
empty third-party prefix means "upstream" at every layer, and an install that
mirrors everything sets both.

Takes the root context.
*/}}
{{- define "kube-agents.thirdPartyImageRegistry" -}}
{{- $g := .Values.global | default dict -}}
{{- ($g.thirdPartyImageRegistry | default "") | trimSuffix "/" -}}
{{- end }}

{{/*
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
*/}}
{{- define "kube-agents.imagePullSecretName" -}}
{{- if kindIs "string" . -}}
{{ required "global.imagePullSecrets: an entry cannot be an empty Secret name" . }}
{{- else if kindIs "map" . -}}
{{ required (printf "global.imagePullSecrets: a map entry needs a non-empty `name`; this one has keys [%s]" (join " " (keys .))) .name }}
{{- else -}}
{{ fail (printf "global.imagePullSecrets entries must be a Secret name or {name: <secret>}, got a %s" (kindOf .)) }}
{{- end -}}
{{- end }}

{{/*
The pod-level imagePullSecrets block, or nothing at all when
global.imagePullSecrets is empty.

Returns the whole block including its key, so callers write
`{{- with (include "kube-agents.imagePullSecrets" .) }}{{ . | nindent N }}{{- end }}`
and an unset value adds no stray blank line. Same contract as
kube-agents.compactFields, and the same reason: every pod spec the chart
renders and the PlatformAgent CR have to agree on this, and a hand-written `if`
at each of them is one place for the next reader to forget.

Takes the root context.
*/}}
{{- define "kube-agents.imagePullSecrets" -}}
{{- with (.Values.global | default dict).imagePullSecrets -}}
imagePullSecrets:
{{- range . }}
  - name: {{ include "kube-agents.imagePullSecretName" . | quote }}
{{- end }}
{{- end }}
{{- end }}

{{/*
The same names, comma-joined for the operator's IMAGE_PULL_SECRETS env var, or
the empty string when there are none -- falsy, so callers can `with` it.

Takes the root context.
*/}}
{{- define "kube-agents.imagePullSecretNames" -}}
{{- $names := list -}}
{{- range (.Values.global | default dict).imagePullSecrets -}}
{{- $names = append $names (include "kube-agents.imagePullSecretName" .) -}}
{{- end -}}
{{- join "," $names -}}
{{- end }}

{{/*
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
*/}}
{{- define "kube-agents.imageRepository" -}}
{{- $registry := .registry | default "" | trimSuffix "/" -}}
{{- if $registry -}}
{{- printf "%s/%s" $registry (.repository | splitList "/" | last) -}}
{{- else -}}
{{- .repository -}}
{{- end -}}
{{- end }}

{{/*
A complete third-party image reference: mirrored installs pull <prefix>/<name>:<tag>
with any @sha256 digest dropped — `make mirror-images` pushes by tag, and the
copy's digest differs from the upstream one, so keeping it would break every
mirrored pull — while unmirrored installs pull the inventory's full pin,
digest and all.

`name` is the images.json entry name, which is what mirror_images.sh names the
destination; it defaults to the repository's trailing segment, the common case
where the two agree. Passing it explicitly is what lets an image like
hindsight-postgresql (docker.io/pgvector/pgvector) render correctly under a
mirror.

Takes a dict: {repository, tag, name (optional), root (the root context)}.
*/}}
{{- define "kube-agents.thirdPartyImage" -}}
{{- $registry := include "kube-agents.thirdPartyImageRegistry" .root -}}
{{- if $registry -}}
{{- printf "%s/%s:%s" $registry (.name | default (.repository | splitList "/" | last)) (.tag | splitList "@" | first) -}}
{{- else -}}
{{- printf "%s:%s" .repository .tag -}}
{{- end -}}
{{- end }}

{{/*
The A2A NATS bus's four image pins, the same as values.yaml's a2aBus.images: what
kube-agents.a2aBusImage falls back to when the release's values carry no a2aBus key.
`helm upgrade --reuse-values` from a release before the key renders this chart against
that release's values, so the key is absent there, and skipping the four would leave the
operator on its compiled Docker Hub defaults, which on a mirrored install is the one pull
an admission policy refuses. A second copy of the pins, so hack/check-image-inventory.sh
renders the chart without a2aBus and holds this copy to images.json; keep it in step with
values.yaml.
*/}}
{{- define "kube-agents.a2aBusImageDefaults" -}}
nats:
  repository: docker.io/library/nats
  tag: "2.14.10-alpine@sha256:311da47e2f31c26e99c623cd78d486a1e8ab039c49b32652770bb91a4f70512e"
natsBox:
  repository: docker.io/natsio/nats-box
  tag: "0.14.5@sha256:0784ab710aefaf6ef037ed797ee7dcde613c6ad208c4dbff1945fc7c1b5b5375"
configReloader:
  repository: docker.io/natsio/nats-server-config-reloader
  tag: "0.25.0@sha256:24bacde6b844f8875f93424ed153d33b3d9e9367fcccc14b683eb71fab3a4d8c"
prometheusExporter:
  repository: docker.io/natsio/prometheus-nats-exporter
  tag: "0.20.3@sha256:4b8ddc1c86fec360b5cd3d5e1fbc6fb52bdafd5805bba3901cc52926538af255"
{{- end }}

{{/*
One A2A NATS bus image reference for the operator's environment: a2aBus.images.<key>'s
repository and tag, each falling back to kube-agents.a2aBusImageDefaults when the values
carry none, rendered through kube-agents.thirdPartyImage, so a mirrored install pulls
<prefix>/<name>:<tag> and an unmirrored one the full pin, digest included.

Takes a dict: {root (the root context), key (nats, natsBox, configReloader or
prometheusExporter)}.
*/}}
{{- define "kube-agents.a2aBusImage" -}}
{{- $defaults := index (include "kube-agents.a2aBusImageDefaults" . | fromYaml) .key -}}
{{- $images := (.root.Values.a2aBus | default dict).images | default dict -}}
{{- $image := index $images .key | default dict -}}
{{- include "kube-agents.thirdPartyImage" (dict "repository" ($image.repository | default $defaults.repository) "tag" ($image.tag | default $defaults.tag) "root" .root) -}}
{{- end }}

{{/*
The NATS server versions a bus upgrade steps through, the same as values.yaml's
a2aBus.hopImages: what kube-agents.a2aBusHopImages falls back to when the release's
values carry none (a `helm upgrade --reuse-values` from before the key). Keep it in step
with values.yaml and images.json; hack/check-image-inventory.sh holds this copy to
images.json through a render without a2aBus.
*/}}
{{- define "kube-agents.a2aBusHopImageDefaults" -}}
- version: "2.11.17"
  name: nats-hop-2-11-17
  repository: docker.io/library/nats
  tag: "2.11.17-alpine@sha256:e4bf19f15fd3218814a4e3c9e0064e1334bd8aa20d5984b9f1a0afd084f8cc00"
- version: "2.12.15"
  name: nats-hop-2-12-15
  repository: docker.io/library/nats
  tag: "2.12.15-alpine@sha256:b270f5e2428354c0335612694d7dd2fb588148e567a5757fdff325ef9c9332e6"
- version: "2.14.10"
  name: nats-hop-2-14-10
  repository: docker.io/library/nats
  tag: "2.14.10-alpine@sha256:311da47e2f31c26e99c623cd78d486a1e8ab039c49b32652770bb91a4f70512e"
{{- end }}

{{/*
A2A_NATS_HOP_IMAGES: comma-separated version=image pairs, one per a2aBus.hopImages entry
(kube-agents.a2aBusHopImageDefaults where the values carry none), each image rendered
through kube-agents.thirdPartyImage with the entry's images.json name, so a mirrored
install pulls <prefix>/<name>:<tag>, the copy `make mirror-images` writes, and an
unmirrored one the full pin.
*/}}
{{- define "kube-agents.a2aBusHopImages" -}}
{{- $hops := (.Values.a2aBus | default dict).hopImages -}}
{{- if not $hops -}}
{{- $hops = include "kube-agents.a2aBusHopImageDefaults" . | fromYamlArray -}}
{{- end -}}
{{- $pairs := list -}}
{{- range $hops -}}
{{- $pairs = append $pairs (printf "%s=%s" .version (include "kube-agents.thirdPartyImage" (dict "repository" .repository "tag" .tag "name" .name "root" $))) -}}
{{- end -}}
{{- join "," $pairs -}}
{{- end }}

{{/*
Whether the chart renders the A2A gateway's pod admission policy
(templates/a2a-gateway-pod-admission-policy.yaml): the admission-policy values gate,
on a cluster where ValidatingAdmissionPolicy is v1. The template renders on this, and
the operator's A2A_GATEWAY_POD_POLICY is set from it, so an operator feature gated on
that signal cannot be on where the policy is not rendered.
*/}}
{{- define "kube-agents.a2aGatewayPodPolicyEnabled" -}}
{{- if and .Values.admissionPolicy.enabled (semverCompare ">=1.30.0-0" .Capabilities.KubeVersion.Version) -}}
true
{{- end -}}
{{- end }}

{{/*
Whether the chart renders the AgentSchedule creator admission policy
(templates/agentschedule-creator-admission-policy.yaml): the admissionPolicy
values gate, on Kubernetes >= 1.30, where ValidatingAdmissionPolicy is v1. The
operator Deployment sets A2A_AGENTSCHEDULE_CREATOR_POLICY from the same helper,
and the operator admits no user schedule without it (CreatorPolicyMissing).
*/}}
{{- define "kube-agents.agentScheduleCreatorPolicyEnabled" -}}
{{- if and .Values.admissionPolicy.enabled (semverCompare ">=1.30.0-0" .Capabilities.KubeVersion.Version) -}}
true
{{- end -}}
{{- end }}

{{/*
Whether the chart renders the A2A dispatcher's Job admission policy
(templates/a2a-dispatcher-job-admission-policy.yaml): the same condition, and
on an upgrade, its param kind's CRD (DispatchJobTemplate) already installed.
`helm upgrade` never applies crds/, and a policy naming a kind the API server
doesn't serve refuses every Job in the profile namespace; left out, the
operator's A2A_DISPATCHER_JOB_POLICY (set from this helper) is too, and
unattended tasks have no worker (they are refused no-worker) until crds/ is applied (upgrade.sh does) and
the release upgraded again. `lookup` is empty under `helm template`, which is
no upgrade, so the template renders there as on a fresh install.
*/}}
{{- define "kube-agents.a2aDispatcherJobPolicyEnabled" -}}
{{- if and .Values.admissionPolicy.enabled (semverCompare ">=1.30.0-0" .Capabilities.KubeVersion.Version) -}}
{{- if or (not .Release.IsUpgrade) (lookup "apiextensions.k8s.io/v1" "CustomResourceDefinition" "" "dispatchjobtemplates.kubeagents.x-k8s.io") -}}
true
{{- end -}}
{{- end -}}
{{- end }}

{{/*
The operator flags the chart sets from first-class values, as a YAML env list (empty when
every default stands). operator-deployment.yaml renders it ahead of operator.extraEnv, and the
quota preflight reads it ahead of extraEnv, so the two agree on which flags are set. A flag
operator.extraEnv already names is left out: extraEnv wins either way, and leaving it out
keeps the container's env free of a duplicate name. `| default dict` because
`helm upgrade --reuse-values` renders against a release that predates operator.mcpServer or
operator.profileDispatcher.
*/}}
{{- define "kube-agents.operatorFlagEnv" -}}
{{- $named := dict -}}
{{- range $e := (.Values.operator.extraEnv | default list) -}}
{{- $_ := set $named (toString (index ($e | default dict) "name")) true -}}
{{- end -}}
{{- $mcp := (.Values.operator.mcpServer | default dict) -}}
{{- if and (hasKey $mcp "enabled") (eq (toString $mcp.enabled) "false") (not (hasKey $named "A2A_MCP_DOOR")) }}
- name: A2A_MCP_DOOR
  value: "false"
{{- end -}}
{{- $dispatcher := (.Values.operator.profileDispatcher | default dict) -}}
{{- if and (hasKey $dispatcher "enabled") (eq (toString $dispatcher.enabled) "false") (not (hasKey $named "A2A_PROFILE_DISPATCHER")) }}
- name: A2A_PROFILE_DISPATCHER
  value: "false"
{{- end -}}
{{- $schedules := (.Values.operator.agentSchedules | default dict) -}}
{{- if and (hasKey $schedules "enabled") (eq (toString $schedules.enabled) "false") (not (hasKey $named "A2A_AGENT_SCHEDULES")) }}
- name: A2A_AGENT_SCHEDULES
  value: "false"
{{- end -}}
{{- if and (.Values.operator.cardStop | default dict).enabled (not (hasKey $named "A2A_CARD_STOP")) }}
- name: A2A_CARD_STOP
  value: "true"
{{- end -}}
{{- $rounds := (.Values.operator.delegation | default dict).roundsMax -}}
{{- if and (not (kindIs "invalid" $rounds)) (ne (int $rounds) 1) -}}
{{- fail (printf "operator.delegation.roundsMax is %v: delegation rounds above 1 are not supported yet; set it to 1" $rounds) -}}
{{- end -}}
{{- with (.Values.operator.slackTestUsers | default list) }}
{{- if not (hasKey $named "A2A_SLACK_TEST_USERS") }}
- name: A2A_SLACK_TEST_USERS
  value: {{ join "," . | quote }}
{{- end -}}
{{- end -}}
{{- end }}

{{/*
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
*/}}
{{- define "kube-agents.a2aNATSExporterRendered" -}}
{{- $set := dict "A2A_NATS_IMAGE" true -}}
{{- if include "kube-agents.a2aBusExporterFromChart" . -}}{{- $_ := set $set "A2A_NATS_EXPORTER_IMAGE" true -}}{{- end -}}
{{- range $e := (.Values.operator.extraEnv | default list) -}}
{{- $e = $e | default dict -}}
{{- $name := toString (index $e "name") -}}
{{- if or (ne (toString (index $e "value" | default "")) "") (index $e "valueFrom") -}}
{{- $_ := set $set $name true -}}
{{- else -}}
{{- $_ := unset $set $name -}}
{{- end -}}
{{- end -}}
{{- if or (not (hasKey $set "A2A_NATS_IMAGE")) (hasKey $set "A2A_NATS_EXPORTER_IMAGE") -}}
true
{{- end -}}
{{- end }}

{{/*
Whether the chart's own A2A_NATS_EXPORTER_IMAGE pin renders (operator-deployment.yaml).
operator.extraEnv that sets A2A_NATS_IMAGE and not A2A_NATS_EXPORTER_IMAGE is the mirrored
install from before the exporter existed, which the operator serves without the exporter
sidecar (a2aNATSExporterOmitted); the chart's pin would re-add the sidecar from an image
that mirror may not hold, so it stays out there. An entry counts as set when it has a
non-empty value or a valueFrom, and the last entry for a name wins, as in the container's
env.
*/}}
{{- define "kube-agents.a2aBusExporterFromChart" -}}
{{- $set := dict -}}
{{- range $e := (.Values.operator.extraEnv | default list) -}}
{{- $e = $e | default dict -}}
{{- $name := toString (index $e "name") -}}
{{- if or (ne (toString (index $e "value" | default "")) "") (index $e "valueFrom") -}}
{{- $_ := set $set $name true -}}
{{- else -}}
{{- $_ := unset $set $name -}}
{{- end -}}
{{- end -}}
{{- if or (not (hasKey $set "A2A_NATS_IMAGE")) (hasKey $set "A2A_NATS_EXPORTER_IMAGE") -}}
true
{{- end -}}
{{- end }}

{{/*
Whether the web console's PlatformAgent policy renders: the admissionPolicy values
gate, on Kubernetes >= 1.30, where the console's ServiceAccount and its Role on the
CR render (webConsole.enabled and webConsole.environment.enabled).
*/}}
{{- define "kube-agents.webConsoleCRPolicyEnabled" -}}
{{- if and .Values.admissionPolicy.enabled (semverCompare ">=1.30.0-0" .Capabilities.KubeVersion.Version) .Values.webConsole.enabled .Values.webConsole.environment.enabled -}}
true
{{- end -}}
{{- end }}

{{/*
Whether the Hindsight memory store renders. hindsight.enabled is a tri-state:
true and false are answers, and null (the default) follows the agent's memory
provider — the providers that need the Hindsight API get it, everything else
does not, so an install cannot select hindsight memory and silently receive
no store.
*/}}
{{- define "kube-agents.hindsightEnabled" -}}
{{- $explicit := .Values.hindsight.enabled -}}
{{- if kindIs "invalid" $explicit -}}
{{- $provider := ((.Values.platformAgent.harness.memory | default dict).provider) | default "" -}}
{{- if or (eq $provider "kube_agents_memory") (eq $provider "hindsight") -}}
true
{{- end -}}
{{- else if $explicit -}}
true
{{- end -}}
{{- end }}

{{/*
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
*/}}
{{- define "kube-agents.hindsightAdditionalEgress" -}}
{{- $rules := list -}}
{{- range . -}}
{{- $peers := list -}}
{{- range .to -}}
{{- $cidr := include "kube-agents.cidrWithHostPrefix" .cidr -}}
{{- with include "kube-agents.openaiCompatibleCIDRRefusal" $cidr -}}
{{- fail (printf "hindsight.api.networkPolicy.additionalEgress peer %q %s." $cidr .) -}}
{{- end -}}
{{- $block := dict "cidr" $cidr -}}
{{- $excepts := list -}}
{{- range .except -}}
{{- $excepts = append $excepts (include "kube-agents.cidrWithHostPrefix" .) -}}
{{- end -}}
{{- with $excepts -}}
{{- $_ := set $block "except" . -}}
{{- end -}}
{{- $peers = append $peers (dict "ipBlock" $block) -}}
{{- end -}}
{{- $rule := dict "to" $peers -}}
{{- with .ports -}}
{{- $ports := list -}}
{{- range . -}}
{{- $ports = append $ports (dict "port" .port "protocol" .protocol) -}}
{{- end -}}
{{- $_ := set $rule "ports" $ports -}}
{{- end -}}
{{- $rules = append $rules $rule -}}
{{- end -}}
{{- toYaml $rules -}}
{{- end }}

{{/*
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
*/}}
{{- define "kube-agents.proxyEgressRules" -}}
{{- $rules := list -}}
{{- range . -}}
{{- $peers := list -}}
{{- range .to -}}
{{- $cidr := include "kube-agents.cidrWithHostPrefix" .cidr -}}
{{- if regexMatch "^(::|0{1,4}:)" $cidr -}}
{{- fail (printf "platformAgent.proxy.egress peer %q is in the IPv6 range 0000::/16, which holds the IPv4-mapped addresses: write an IPv4-mapped block as the IPv4 block it maps." $cidr) -}}
{{- end -}}
{{- $block := dict "cidr" $cidr -}}
{{- $excepts := list -}}
{{- range .except -}}
{{- $except := include "kube-agents.cidrWithHostPrefix" . -}}
{{- if regexMatch "^(::|0{1,4}:)" $except -}}
{{- fail (printf "platformAgent.proxy.egress except %q is in the IPv6 range 0000::/16, which holds the IPv4-mapped addresses: write an IPv4-mapped block as the IPv4 block it maps." $except) -}}
{{- end -}}
{{- $excepts = append $excepts $except -}}
{{- end -}}
{{- with $excepts -}}
{{- $_ := set $block "except" . -}}
{{- end -}}
{{- $peers = append $peers (dict "ipBlock" $block) -}}
{{- end -}}
{{- $rule := dict "to" $peers -}}
{{- with .ports -}}
{{- $ports := list -}}
{{- range . -}}
{{- $ports = append $ports (dict "port" .port "protocol" .protocol) -}}
{{- end -}}
{{- $_ := set $rule "ports" $ports -}}
{{- end -}}
{{- $rules = append $rules $rule -}}
{{- end -}}
{{- toYaml $rules -}}
{{- end }}

{{/*
A CIDR as written, or a bare address with its host prefix appended: /32 for
IPv4, /128 for IPv6. The NetworkPolicy API rejects an ipBlock without a
prefix, and the operator canonicalises a bare address on the CR the same way.
Takes the value; returns the string, trimmed.
*/}}
{{- define "kube-agents.cidrWithHostPrefix" -}}
{{- $ipv4HostPrefix := 32 -}}
{{- $ipv6HostPrefix := 128 -}}
{{- $cidr := toString . | trim -}}
{{- if contains "/" $cidr -}}
{{- $cidr -}}
{{- else -}}
{{- printf "%s/%d" $cidr (ternary $ipv6HostPrefix $ipv4HostPrefix (contains ":" $cidr)) -}}
{{- end -}}
{{- end }}

{{/*
Whether the agent's PodMonitorings render, the gateway's and the credential
broker's. platformAgent.podMonitoring is a
tri-state: true and false are answers, and null (the default) follows the
cluster — the PodMonitoring API is served where GKE Managed Prometheus is
installed and nowhere else, so an install on a cluster without it takes no
object it cannot apply. helm template alone has no cluster to ask: pass
--api-versions monitoring.googleapis.com/v1/PodMonitoring to see the default
render, or --validate to ask the cluster the kubeconfig points at.
*/}}
{{- define "kube-agents.platformAgentPodMonitoring" -}}
{{- include "kube-agents.podMonitoringTriState" (dict "explicit" .Values.platformAgent.podMonitoring "Capabilities" .Capabilities) -}}
{{- end }}

{{- define "kube-agents.litellmPodMonitoring" -}}
{{- include "kube-agents.podMonitoringTriState" (dict "explicit" .Values.litellm.podMonitoring "Capabilities" .Capabilities) -}}
{{- end }}

{{- define "kube-agents.hindsightPodMonitoring" -}}
{{- include "kube-agents.podMonitoringTriState" (dict "explicit" .Values.hindsight.podMonitoring "Capabilities" .Capabilities) -}}
{{- end }}

{{/*
Filters a string map to keys carrying a non-null, non-empty string value, fails
when an entry is a non-string (such as a nested map created by unescaped dots in
helm --set), and renders the result as YAML (or empty string when nothing
survives). Shared by platform-agent-ksa.yaml, platform-agent-cr.yaml, and
litellm.yaml so layered values files that clear an inherited annotation key with
null or "" keep ServiceAccount ownership and rendered annotations consistent.
*/}}
{{- define "kube-agents.nonEmptyStringMap" -}}
{{- if and . (kindIs "map" .) -}}
{{- $out := dict -}}
{{- range $k, $v := . -}}
{{- if not (kindIs "invalid" $v) -}}
{{- if not (kindIs "string" $v) -}}
{{- fail (printf "serviceAccountAnnotations[%q] must be a string or null (got %s); escape dots in helm --set keys (for example iam\\.gke\\.io/gcp-service-account)" $k (kindOf $v)) -}}
{{- end -}}
{{- if ne ($v | trim) "" -}}
{{- $_ := set $out $k $v -}}
{{- end -}}
{{- end -}}
{{- end -}}
{{- if gt (len $out) 0 -}}
{{- toYaml $out -}}
{{- end -}}
{{- end -}}
{{- end }}

{{/*
The tri-state behind every PodMonitoring knob: null follows the cluster, true
and false decide. Takes a dict with "explicit" (the value) and "Capabilities".
*/}}
{{- define "kube-agents.podMonitoringTriState" -}}
{{- if kindIs "invalid" .explicit -}}
{{- if .Capabilities.APIVersions.Has "monitoring.googleapis.com/v1/PodMonitoring" -}}
true
{{- end -}}
{{- else if .explicit -}}
true
{{- end -}}
{{- end }}

{{/*
Whether the agent's ServiceMonitors render. platformAgent.serviceMonitor is a
tri-state: true and false are answers, and null (the default) follows the
cluster — the ServiceMonitor API is served where Prometheus Operator is
installed. Pass --api-versions monitoring.coreos.com/v1/ServiceMonitor to helm
template to see the default render.
*/}}
{{- define "kube-agents.platformAgentServiceMonitor" -}}
{{- $explicit := .Values.platformAgent.serviceMonitor -}}
{{- if kindIs "invalid" $explicit -}}
{{- if .Capabilities.APIVersions.Has "monitoring.coreos.com/v1/ServiceMonitor" -}}
true
{{- end -}}
{{- else if $explicit -}}
true
{{- end -}}
{{- end }}

{{/*
Whether the agent's VMPodScrapes render. platformAgent.vmPodScrape is a
tri-state: true and false are answers, and null (the default) follows the
cluster — the VMPodScrape API is served where VictoriaMetrics Operator is
installed. Pass --api-versions operator.victoriametrics.com/v1beta1/VMPodScrape
to helm template to see the default render.
*/}}
{{- define "kube-agents.platformAgentVMPodScrape" -}}
{{- $explicit := .Values.platformAgent.vmPodScrape -}}
{{- if kindIs "invalid" $explicit -}}
{{- if .Capabilities.APIVersions.Has "operator.victoriametrics.com/v1beta1/VMPodScrape" -}}
true
{{- end -}}
{{- else if $explicit -}}
true
{{- end -}}
{{- end }}

{{/*
The OTLP/HTTP collector base URL for the chart's own consumers (the LiteLLM exporter).

Unset means the GKE Managed OpenTelemetry collector, which is what these consumers have
always used. The operator has a richer answer available — it can discover a collector at
reconcile time — but Helm renders once, before any of that, so it keeps the historical
default rather than guessing.
*/}}
{{- define "kube-agents.otlpEndpoint" -}}
{{- .Values.telemetry.otlpEndpoint | default "http://opentelemetry-collector.gke-managed-otel.svc.cluster.local:4318" -}}
{{- end }}

{{/*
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
*/}}
{{- define "kube-agents.otlpCollectorNamespace" -}}
{{- if .Values.telemetry.collectorNamespace -}}
{{- .Values.telemetry.collectorNamespace -}}
{{- else if not .Values.telemetry.otlpEndpoint -}}
gke-managed-otel
{{- else if include "kube-agents.otlpEndpointIsClusterLocal" . -}}
{{- index (splitList "." (include "kube-agents.otlpEndpointHost" .)) 1 -}}
{{- else if not .Values.litellm.otel -}}
gke-managed-otel
{{- end -}}
{{- end }}

{{/*
The host[:port] of telemetry.otlpEndpoint: scheme and path stripped, nothing else.
*/}}
{{- define "kube-agents.otlpEndpointHostPort" -}}
{{- $hostport := .Values.telemetry.otlpEndpoint | trimPrefix "https://" | trimPrefix "http://" -}}
{{- splitList "/" $hostport | first -}}
{{- end }}

{{/*
The host of telemetry.otlpEndpoint, parsed exactly the way the operator's
otlpCollectorNamespace (k8s-operator, platformagent_manifests.go) parses the same value
when it builds the dynamic policy: exact lowercase scheme prefixes, cut at the first "/",
then at the first ":". The two renders have to reach the same verdict about the same
endpoint, so this deliberately inherits the operator's blind spots rather than being
smarter than it — a bracketed IPv6 literal cuts at its first colon and reads as external
on both sides, a query string stays in the last label on both sides. Anything this leaves
unreadable is refused by kube-agents.litellmOTLPPortCheck instead of guessed at.
*/}}
{{- define "kube-agents.otlpEndpointHost" -}}
{{- include "kube-agents.otlpEndpointHostPort" . | splitList ":" | first -}}
{{- end }}

{{/*
"true" when telemetry.otlpEndpoint names an in-cluster Service, "" otherwise — the one
place that heuristic lives, so the namespace helper and the port check cannot drift.

Only two shapes are an in-cluster Service: exactly <svc>.<ns>, or <svc>.<ns>.svc[...].
Anything with a third label that is not "svc" is a public DNS name, and reading its
second label as a namespace would quietly open egress to a namespace named "vendor".
*/}}
{{- define "kube-agents.otlpEndpointIsClusterLocal" -}}
{{- $parts := splitList "." (include "kube-agents.otlpEndpointHost" .) -}}
{{- if or (eq (len $parts) 2) (and (ge (len $parts) 3) (eq (index $parts 2) "svc")) -}}
true
{{- end -}}
{{- end }}

{{/*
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
*/}}
{{- define "kube-agents.litellmOTLPPortCheck" -}}
{{- /*
  The switches that leave LiteLLM unselected, in every render, so that nothing blocks:
  litellm.networkPolicy=false stops both renders; on the operator-owned render the CR's
  spec.networkPolicy.enabled=false and the enable-litellm-network-policy: "false"
  annotation each delete the managed copy. On that render a collector namespace
  supplied through platformAgent.annotations counts the same as
  telemetry.collectorNamespace, because the operator opens 4317/4318 to it; the static
  render reads only the value, so there the annotation opens nothing and does not count.
*/ -}}
{{- $crAnnotations := .Values.platformAgent.annotations | default dict -}}
{{- $crNetworkPolicy := .Values.platformAgent.networkPolicy | default dict -}}
{{- $operatorOwned := and .Values.platformAgent.enabled .Values.operator.enabled -}}
{{- /* The operator reads both annotations trimmed, and the opt-out case-insensitively. */ -}}
{{- $optOutAnnotation := get $crAnnotations "kubeagents.x-k8s.io/enable-litellm-network-policy" | toString | trim | lower -}}
{{- $crOptOut := and $operatorOwned (or (and (kindIs "bool" $crNetworkPolicy.enabled) (not $crNetworkPolicy.enabled)) (eq $optOutAnnotation "false")) -}}
{{- /*
  Everything below, the namespace validations included, is about LiteLLM's exporter
  being blocked by litellm-policy, so all of it stands aside when there is no exporter
  or no policy that selects LiteLLM: a mistyped namespace with the exporter off blocks
  nothing, and failing the render for it would cite a rule that serves no traffic.
*/ -}}
{{- $checkApplies := and .Values.litellm.otel .Values.litellm.networkPolicy (not $crOptOut) -}}
{{- /*
  Both namespace routes are checked as a namespace name, a lowercase RFC 1123 label.
  That is tighter than the label-value rule the operator applies to the annotation,
  deliberately: a value the operator discards would stand this check aside and open
  nothing, and a value it keeps that no namespace can be called (Obs_NS is a valid label
  value) would open 4317/4318 to a namespace that cannot exist. Either way the exporter
  is blocked, and either way the render is the place to say so.
*/ -}}
{{- $namespaceNamePattern := "^[a-z0-9]([-a-z0-9]{0,61}[a-z0-9])?$" -}}
{{- $namespaceAnnotation := get $crAnnotations "kubeagents.x-k8s.io/otlp-collector-namespace" | toString | trim -}}
{{- if and $checkApplies $operatorOwned $namespaceAnnotation (not (regexMatch $namespaceNamePattern $namespaceAnnotation)) -}}
{{- fail (printf "platformAgent.annotations[\"kubeagents.x-k8s.io/otlp-collector-namespace\"]=%q is not a valid namespace name (a lowercase RFC 1123 label), so the operator would either ignore it or open OTLP egress to a namespace that cannot exist, and the LiteLLM OTLP exporter (litellm.otel=true) would be blocked. Give the collector's namespace name." $namespaceAnnotation) -}}
{{- end -}}
{{- /*
  The value route gets the same validation: an invalid namespace would stand this check
  aside, be stamped on the CR, and select nothing in either render.
*/ -}}
{{- $collectorNamespaceValue := .Values.telemetry.collectorNamespace | toString | trim -}}
{{- if and $checkApplies $collectorNamespaceValue (not (regexMatch $namespaceNamePattern $collectorNamespaceValue)) -}}
{{- fail (printf "telemetry.collectorNamespace=%q is not a valid namespace name (a lowercase RFC 1123 label), so the NetworkPolicy would select nothing and the LiteLLM OTLP exporter (litellm.otel=true) would be blocked. Give the collector's namespace name." $collectorNamespaceValue) -}}
{{- end -}}
{{- $collectorNamespace := or $collectorNamespaceValue (and $operatorOwned $namespaceAnnotation) -}}
{{- if and $checkApplies .Values.telemetry.otlpEndpoint (not $collectorNamespace) (not (include "kube-agents.otlpEndpointIsClusterLocal" .)) -}}
{{- $endpoint := .Values.telemetry.otlpEndpoint -}}
{{- /*
  A scheme this parser does not strip (grpc://, or HTTP:// in capitals) would leave a
  hostport with no port to read and pass as an implicit 443. LiteLLM's exporter speaks
  OTLP/HTTP over http:// or https://, so anything else is refused here rather than
  waved through.
*/ -}}
{{- if and (contains "://" $endpoint) (not (or (hasPrefix "http://" $endpoint) (hasPrefix "https://" $endpoint))) -}}
{{- fail (printf "telemetry.otlpEndpoint %q must start with http:// or https:// (lowercase): the LiteLLM OTLP exporter (litellm.otel=true) speaks OTLP/HTTP, and the NetworkPolicy render cannot read the port off any other scheme." $endpoint) -}}
{{- end -}}
{{- $hostport := include "kube-agents.otlpEndpointHostPort" . -}}
{{- /*
  The port is whatever follows the first ":" once a bracketed IPv6 literal is set aside,
  and it has to be all digits. Userinfo, a query string, or a fragment in the authority
  would leave the port unreadable (and the operator would read the host differently),
  so those are refused too rather than passed as an implicit 443.
*/ -}}
{{- $afterHost := regexReplaceAll "^\\[[^\\]]*\\]" $hostport "" -}}
{{- $port := "" -}}
{{- if contains ":" $afterHost -}}
{{- $port = splitList ":" $afterHost | rest | join ":" -}}
{{- end -}}
{{- if or (regexMatch "[?#@]" $hostport) (and (contains ":" $afterHost) (not (regexMatch "^[0-9]+$" $port))) -}}
{{- fail (printf "telemetry.otlpEndpoint %q: the NetworkPolicy render cannot read the port off it. Give it as http(s)://host[:port][/path], with no userinfo, query, or fragment." $endpoint) -}}
{{- end -}}
{{- if not $port -}}
{{- $port = ternary "80" "443" (hasPrefix "http://" $endpoint) -}}
{{- end -}}
{{- $host := include "kube-agents.otlpEndpointHost" . -}}
{{- /*
  The prefixes each render's 443 rule excepts, and only those: RFC 1918 in the static
  copy (litellm.yaml); RFC 1918, CGNAT and link-local in the operator's
  (platformagent_manifests.go). Change one alongside its rule.
*/ -}}
{{- $rfc1918Prefixes := "10\\.|192\\.168\\.|172\\.(1[6-9]|2[0-9]|3[01])\\." -}}
{{- $operatorOnlyPrefixes := "|169\\.254\\.|100\\.(6[4-9]|[7-9][0-9]|1[01][0-9]|12[0-7])\\." -}}
{{- $exceptedPrefixes := ternary (printf "%s%s" $rfc1918Prefixes $operatorOnlyPrefixes) $rfc1918Prefixes $operatorOwned -}}
{{- $privateIPv4 := regexMatch (printf "^(%s)[0-9]+\\.[0-9]+(\\.[0-9]+)?$" $exceptedPrefixes) $host -}}
{{- /*
  The operator's ::/0 peer excepts fc00::/7, fe80::/10 and ff00::/8, all decidable off
  a bracketed literal's first hextet. The static copy has no IPv6 peer at all, and
  refuses every IPv6 literal further down.
*/ -}}
{{- $privateIPv6 := and $operatorOwned (regexMatch "^\\[(?i:f[cd]|fe[89ab]|ff)" $hostport) -}}
{{- /* A bracketed IPv6 literal cuts to "[…" with no dot; it is not a single-label host. */ -}}
{{- $singleLabel := and (not (contains "." $host)) (not (hasPrefix "[" $hostport)) -}}
{{- if or $privateIPv4 $privateIPv6 $singleLabel -}}
{{- $shape := "a single-label host" -}}
{{- if $privateIPv4 -}}{{- $shape = "a private IPv4 address" -}}{{- else if $privateIPv6 -}}{{- $shape = "a private IPv6 address" -}}{{- end -}}
{{- fail (printf "telemetry.otlpEndpoint %q names %s, which litellm-policy's port-443 rule does not reach (it excepts private ranges), so the LiteLLM OTLP exporter (litellm.otel=true) would be blocked. If this is an in-cluster collector, set telemetry.collectorNamespace to its namespace; otherwise give the collector's public host." $endpoint $shape) -}}
{{- end -}}
{{- /* The static copy's 443 rule has an IPv4 peer only; the operator's adds ::/0. */ -}}
{{- if and (hasPrefix "[" $hostport) (not $operatorOwned) -}}
{{- fail (printf "telemetry.otlpEndpoint %q is an IPv6 literal, and the static litellm-policy's port-443 rule reaches IPv4 destinations only, so the LiteLLM OTLP exporter (litellm.otel=true) would be blocked. Give the collector's hostname, or set litellm.networkPolicy=false if the policy is managed elsewhere." $endpoint) -}}
{{- end -}}
{{- if ne $port "443" -}}
{{- fail (printf "telemetry.otlpEndpoint %q names an external host on port %s, but litellm-policy permits egress to external hosts on port 443 only, so the LiteLLM OTLP exporter (litellm.otel=true) would be blocked. Use a port-443 endpoint, set telemetry.collectorNamespace if the collector is in fact in-cluster, or set litellm.networkPolicy=false if the policy is managed elsewhere." $endpoint $port) -}}
{{- end -}}
{{- end -}}
{{- end }}

{{/*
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
*/}}
{{- define "kube-agents.openaiCompatibleEgress" -}}
{{- $values := .Values.litellm.openaiCompatible | default dict -}}
{{- $apiBase := $values.apiBase | default "" | toString -}}
{{- /* The operator's cap on the annotation's cidrs list (maxLiteLLMUpstreamCIDRs). */ -}}
{{- $maxCIDRs := 50 -}}
{{- $maxPort := 65535 -}}
{{- $httpsPort := 443 -}}
{{- $httpPort := 80 -}}
{{- if empty $apiBase -}}
{{- fail "litellm.modelProvider 'openai_compatible' needs litellm.openaiCompatible.apiBase: the server's OpenAI-compatible base URL, including /v1." -}}
{{- end -}}
{{- if not (regexMatch "^https?://" $apiBase) -}}
{{- fail (printf "litellm.openaiCompatible.apiBase %q must start with http:// or https:// (lowercase)." $apiBase) -}}
{{- end -}}
{{- $hostport := $apiBase | trimPrefix "https://" | trimPrefix "http://" | splitList "/" | first -}}
{{- $bracketed := hasPrefix "[" $hostport -}}
{{- $host := splitList ":" $hostport | first -}}
{{- if $bracketed -}}
{{- $host = regexFind "^\\[[^\\]]*\\]" $hostport | trimPrefix "[" | trimSuffix "]" -}}
{{- end -}}
{{- $afterHost := regexReplaceAll "^(\\[[^\\]]*\\]|[^:]*)" $hostport "" -}}
{{- /*
  Userinfo, a query or a fragment in the authority would leave the host and port
  unreadable, and anything after the host other than :<digits> is not a port.
*/ -}}
{{- if or (empty $host) (regexMatch "[?#@]" $hostport) (and $afterHost (not (regexMatch "^:[0-9]+$" $afterHost))) -}}
{{- fail (printf "litellm.openaiCompatible.apiBase %q: the render cannot read the host and port off it. Give it as http(s)://host[:port]/path, with no userinfo, query, or fragment (the API key belongs in the credentials Secret as OPENAI_COMPATIBLE_API_KEY)." $apiBase) -}}
{{- end -}}
{{- $host = lower $host -}}
{{- $port := ternary $httpsPort $httpPort (hasPrefix "https://" $apiBase) -}}
{{- if $afterHost -}}
{{- $port = trimPrefix ":" $afterHost | atoi -}}
{{- end -}}
{{- if or (lt $port 1) (gt $port $maxPort) -}}
{{- fail (printf "litellm.openaiCompatible.apiBase %q: port %d is outside 1-%d." $apiBase $port $maxPort) -}}
{{- end -}}
{{- $ipv4 := regexMatch "^[0-9]+\\.[0-9]+\\.[0-9]+\\.[0-9]+$" $host -}}
{{- $labels := splitList "." $host -}}
{{- $namespace := "" -}}
{{- if not (or $bracketed $ipv4) -}}
{{- if eq (len $labels) 1 -}}
{{- $namespace = .Release.Namespace -}}
{{- else if regexMatch "^[^.]+\\.[^.]+\\.svc(\\.cluster\\.local)?\\.?$" $host -}}
{{- /* A trailing dot is the absolute spelling of the same name. */ -}}
{{- $namespace = index $labels 1 -}}
{{- end -}}
{{- end -}}
{{- /*
  A host ending in .svc or .cluster.local that is not <svc>.<ns>.svc[.cluster.local]
  is an in-cluster name with a part missing or extra (vllm.svc has no namespace).
  It would otherwise pass as a public hostname and get no rule, so it is refused.
*/ -}}
{{- if and (not $namespace) (not $ipv4) (not $bracketed) (regexMatch "\\.(svc|cluster\\.local)\\.?$" $host) -}}
{{- fail (printf "litellm.openaiCompatible.apiBase %q ends like an in-cluster Service name but is not <svc>.<ns>.svc or <svc>.<ns>.svc.cluster.local, so the gateway could not be given an egress rule for it. Write the Service with both its name and its namespace." $apiBase) -}}
{{- end -}}
{{- $egress := dict -}}
{{- if $namespace -}}
{{- if not (regexMatch "^[a-z0-9]([-a-z0-9]{0,61}[a-z0-9])?$" $namespace) -}}
{{- fail (printf "litellm.openaiCompatible.apiBase %q reads as an in-cluster Service in namespace %q, which is not a valid namespace name (a lowercase RFC 1123 label), so the egress rule would select nothing." $apiBase $namespace) -}}
{{- end -}}
{{- $targetPort := $values.targetPort -}}
{{- if or (kindIs "invalid" $targetPort) (empty $targetPort) -}}
{{- fail (printf "litellm.openaiCompatible.apiBase %q names an in-cluster Service in namespace %q (a bare host is <svc> in the release namespace), so litellm.openaiCompatible.targetPort is required: the server pod's port, which the egress rule names. NetworkPolicy matches after Service translation, so the Service port in the URL opens nothing." $apiBase $namespace) -}}
{{- end -}}
{{- $targetPort = int $targetPort -}}
{{- if or (lt $targetPort 1) (gt $targetPort $maxPort) -}}
{{- fail (printf "litellm.openaiCompatible.targetPort %d is outside 1-%d." $targetPort $maxPort) -}}
{{- end -}}
{{- $egress = dict "namespace" $namespace "port" $targetPort -}}
{{- else if $values.egressCIDRs -}}
{{- if gt (len $values.egressCIDRs) $maxCIDRs -}}
{{- fail (printf "litellm.openaiCompatible.egressCIDRs holds %d entries; the operator accepts at most %d." (len $values.egressCIDRs) $maxCIDRs) -}}
{{- end -}}
{{- $cidrs := list -}}
{{- range $values.egressCIDRs -}}
{{- $entry := toString . | trim -}}
{{- with include "kube-agents.openaiCompatibleCIDRRefusal" $entry -}}
{{- fail (printf "litellm.openaiCompatible.egressCIDRs entry %q %s." $entry .) -}}
{{- end -}}
{{- $cidrs = append $cidrs $entry -}}
{{- end -}}
{{- $egress = dict "cidrs" $cidrs "port" $port -}}
{{- else -}}
{{- /* RFC 1918, CGNAT and link-local: the ranges the operator's 443 rule excepts. */ -}}
{{- $privateIPv4 := and $ipv4 (regexMatch "^(10\\.|192\\.168\\.|172\\.(1[6-9]|2[0-9]|3[01])\\.|169\\.254\\.|100\\.(6[4-9]|[7-9][0-9]|1[01][0-9]|12[0-7])\\.)" $host) -}}
{{- /*
  <a>.<b> is a hostname here, but it is also the short form of an in-cluster
  Service, so a mistaken Service gets the hint. Not when <b> is already "svc":
  that host is missing its namespace, and appending .svc would not fix it.
*/ -}}
{{- $serviceHint := "" -}}
{{- if and (not $ipv4) (eq (len $labels) 2) (ne (index $labels 1) "svc") -}}
{{- $serviceHint = printf " If this is an in-cluster Service, write it as <svc>.<ns>.svc (%s.svc)." $host -}}
{{- end -}}
{{- /* Any host that is not a Service ignores targetPort, so a set one means a Service was meant. */ -}}
{{- if not (or (kindIs "invalid" $values.targetPort) (empty $values.targetPort)) -}}
{{- fail (printf "litellm.openaiCompatible.apiBase %q is a hostname, not an in-cluster Service, so litellm.openaiCompatible.targetPort is not used and no egress rule would reach the server.%s" $apiBase $serviceHint) -}}
{{- end -}}
{{- if or $bracketed $privateIPv4 -}}
{{- fail (printf "litellm.openaiCompatible.apiBase %q names a private or IPv6 address, which the gateway's port-443 rule does not reach. Set litellm.openaiCompatible.egressCIDRs to the CIDR(s) the server is reached at." $apiBase) -}}
{{- else if ne $port $httpsPort -}}
{{- fail (printf "litellm.openaiCompatible.apiBase %q names a host outside the cluster on port %d, but a NetworkPolicy cannot name a DNS name and the gateway reaches external hosts on port %d only. Set litellm.openaiCompatible.egressCIDRs to the CIDR(s) the server is reached at, or use a port-%d endpoint.%s" $apiBase $port $httpsPort $httpsPort $serviceHint) -}}
{{- end -}}
{{- end -}}
{{- with $egress -}}
{{- toJson . -}}
{{- end -}}
{{- end }}

{{/*
Why one litellm.openaiCompatible.egressCIDRs entry may not be rendered, or "" when it
may. The operator refuses the same entries when it reads the annotation
(litellmUpstreamCIDRRefusal), so a list the render accepts is one the operator keeps
rather than drops with a log line: CIDR notation, no broader than /12 (IPv4) or /48
(IPv6), not overlapping the link-local ranges 169.254.0.0/16 and fe80::/10, not inside
fd20:ce::/48 (the metadata server's IPv6 address is fd20:ce::254), and not an
IPv4-mapped IPv6 block, which the operator reads as the IPv4 block it maps.

Takes the trimmed entry.
*/}}
{{- define "kube-agents.openaiCompatibleCIDRRefusal" -}}
{{- /* The operator's floors (minIPv4CIDRPrefix, minIPv6CIDRPrefix). */ -}}
{{- $minIPv4Prefix := 12 -}}
{{- $minIPv6Prefix := 48 -}}
{{- $ipv4Bits := 32 -}}
{{- $ipv6Bits := 128 -}}
{{- $ipv6Hextets := 8 -}}
{{- $parts := splitList "/" (lower .) -}}
{{- $address := first $parts -}}
{{- $prefix := -1 -}}
{{- if and (eq (len $parts) 2) (regexMatch "^[0-9]{1,3}$" (last $parts)) -}}
{{- $prefix = atoi (last $parts) -}}
{{- end -}}
{{- /* No leading zeros in an octet: Go's parser, and so the operator, refuses them. */ -}}
{{- if regexMatch "^(0|[1-9][0-9]{0,2})(\\.(0|[1-9][0-9]{0,2})){3}$" $address -}}
{{- $octets := list -}}
{{- range splitList "." $address -}}
{{- $octets = append $octets (atoi .) -}}
{{- end -}}
{{- /* How many second-octet values the prefix spans; 1 at /16 and narrower. */ -}}
{{- $secondOctetSpan := 1 -}}
{{- range until (int (sub 16 (min $prefix 16))) -}}
{{- $secondOctetSpan = mul $secondOctetSpan 2 -}}
{{- end -}}
{{- if or (lt $prefix 0) (gt $prefix $ipv4Bits) (gt (max (index $octets 0) (index $octets 1) (index $octets 2) (index $octets 3)) 255) -}}
is not in CIDR notation (<address>/<prefix>)
{{- else if lt $prefix $minIPv4Prefix -}}
is broader than /{{ $minIPv4Prefix }}
{{- else if and (eq (index $octets 0) 169) (eq (div (index $octets 1) $secondOctetSpan) (div 254 $secondOctetSpan)) -}}
overlaps the link-local range 169.254.0.0/16, which holds the metadata server
{{- end -}}
{{- else if and (contains ":" $address) (regexMatch "^[0-9a-f:]+$" $address) -}}
{{- $halves := splitList "::" $address -}}
{{- $head := list -}}
{{- $tail := list -}}
{{- with index $halves 0 -}}
{{- $head = splitList ":" . -}}
{{- end -}}
{{- if eq (len $halves) 2 -}}
{{- with index $halves 1 -}}
{{- $tail = splitList ":" . -}}
{{- end -}}
{{- end -}}
{{- /* The zero hextets "::" stands for; none without it, at least one with it. */ -}}
{{- $elided := int (sub $ipv6Hextets (add (len $head) (len $tail))) -}}
{{- $valid := or (and (eq (len $halves) 1) (eq $elided 0)) (and (eq (len $halves) 2) (gt $elided 0)) -}}
{{- $hextets := $head -}}
{{- if gt $elided 0 -}}
{{- range until $elided -}}
{{- $hextets = append $hextets "0" -}}
{{- end -}}
{{- end -}}
{{- $normalized := list -}}
{{- range concat $hextets $tail -}}
{{- if not (regexMatch "^[0-9a-f]{1,4}$" .) -}}
{{- $valid = false -}}
{{- end -}}
{{- $normalized = append $normalized (regexReplaceAll "^0+(.)" . "${1}") -}}
{{- end -}}
{{- if or (not $valid) (lt $prefix 0) (gt $prefix $ipv6Bits) -}}
is not in CIDR notation (<address>/<prefix>)
{{- else if lt $prefix $minIPv6Prefix -}}
is broader than /{{ $minIPv6Prefix }}
{{- else if eq (slice $normalized 0 6 | join ":") "0:0:0:0:0:ffff" -}}
is an IPv4-mapped IPv6 block, which the operator reads as the IPv4 block it maps; give that IPv4 CIDR instead
{{- else if regexMatch "^fe[89ab][0-9a-f]$" (first $normalized) -}}
overlaps the link-local range fe80::/10
{{- else if eq (slice $normalized 0 3 | join ":") "fd20:ce:0" -}}
is inside fd20:ce::/48, which holds the metadata server address fd20:ce::254
{{- end -}}
{{- else -}}
is not in CIDR notation (<address>/<prefix>)
{{- end -}}
{{- end }}

{{/*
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
*/}}
{{- define "kube-agents.compactFields" -}}
{{- $out := dict -}}
{{- range $key, $value := . -}}
{{- if not (or (kindIs "invalid" $value) (and (kindIs "string" $value) (eq $value ""))) -}}
{{- $_ := set $out $key $value -}}
{{- end -}}
{{- end -}}
{{- if $out -}}
{{- toYaml $out -}}
{{- end -}}
{{- end }}

{{/*
The model LiteLLM serves as model-default: litellm.modelDefaultName, or the
provider's default when that is empty. litellm.yaml renders it into the gateway
config and web-console.yaml shows it in the console banner, so the two cannot
name different models. Fails on a provider the table does not know.

Takes the root context.
*/}}
{{- define "kube-agents.litellmModel" -}}
{{- $provider := .Values.litellm.modelProvider }}
{{- /* Per-provider default model names mirror install.defaults.env (DEFAULT_MODEL_*);
       a chart cannot source that file, and tests/test_installer_common.py pins the two equal. */}}
{{- $defaultModels := dict "gemini" "gemini-3.8-flash" "anthropic" "claude-opus-5" "openai" "gpt-5.4" "vertex_ai" "gemini-3.8-flash" "sap" "anthropic--claude-4.5-sonnet" }}
{{- /*
  openai_compatible has no default model, so it is allowed beside the table
  rather than in it. Any other value is taken as a LiteLLM provider slug
  (azure, bedrock, databricks, ...) whose credentials arrive through
  envFromSecret: the chart knows no default model for it, so modelDefaultName
  is required, and the slug's shape is checked here so a typo fails the render
  rather than the first model call.
*/}}
{{- $litellmSlugPattern := "^[a-z][a-z0-9_]*$" }}
{{- $tableProvider := or (hasKey $defaultModels $provider) (eq $provider "openai_compatible") }}
{{- if and (not $tableProvider) (not (regexMatch $litellmSlugPattern $provider)) }}
{{- fail (printf "litellm.modelProvider %q is not one of gemini, anthropic, openai, vertex_ai, openai_compatible, sap, nor a LiteLLM provider slug (lowercase letters, digits and underscores) — a typo here would otherwise fail only at runtime" $provider) }}
{{- end }}
{{- if and (not $tableProvider) (empty .Values.litellm.modelDefaultName) }}
{{- fail (printf "litellm.modelProvider %q is a LiteLLM provider slug outside the chart's table, so litellm.modelDefaultName must name the model it serves (there is no default); its credentials go in the Secret litellm.envFromSecret names." $provider) }}
{{- end }}
{{- .Values.litellm.modelDefaultName | default (get $defaultModels $provider) }}
{{- end }}

{{/*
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
*/}}
{{- define "kube-agents.litellmConfig" -}}
{{- /*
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
*/}}
{{- $maxTokens := int (.maxTokens | default 0) -}}
{{- /*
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
*/}}
{{- /*
  thinking: {type: enabled} on every primary alias for a Gemini model that thinks, so
  its thoughts come back as thought parts (reasoning_content) rather than not
  at all. Gemini thinks by default but returns its thoughts only when the
  request sets thinkingConfig.includeThoughts. With that off, Gemini 3.x has
  been seen writing its reasoning into the answer instead, under a first line
  `thought`, where nothing downstream can tell it from the answer; asking for
  the thoughts gives them a channel of their own. Of the
  settings LiteLLM maps to includeThoughts, this is the one that changes
  nothing else: with no budget_tokens, LiteLLM v1.108.18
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
*/}}
{{- $geminiThinkingModelPattern := "^gemini-(2[.]5|[3-9]|(pro|flash|flash-lite)-latest$)" -}}
{{- $geminiThinkingModel := regexMatch $geminiThinkingModelPattern (base .model) -}}
{{- $geminiThoughts := and (or (eq .provider "gemini") (eq .provider "vertex_ai")) $geminiThinkingModel (not .reasoningEffort) -}}
{{- /*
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
*/}}
{{- $claude := or (eq .provider "anthropic") (and (eq .provider "vertex_ai") (hasPrefix "claude-" .model)) -}}
{{- $claudeDrop := or $claude (and (eq .provider "sap") (hasPrefix "anthropic--" .model)) -}}
{{- $claudeCache := or $claude (and (eq .provider "openrouter") (hasPrefix "anthropic/claude-" (trimPrefix "~" .model))) -}}
{{- /*
  openai_compatible goes through LiteLLM's hosted_vllm handler, which speaks the
  same OpenAI chat-completions API, rather than through openai/. Read from
  LiteLLM 1.104.0: openai/ with no api_key falls back to OPENAI_API_KEY, which
  would hand a real OpenAI key to this server or fail every call, and it
  ignores a per-model ssl_verify; hosted_vllm reads only HOSTED_VLLM_API_KEY
  (a placeholder when unset) and honours ssl_verify for this entry alone. So no
  api_key line: the key arrives as HOSTED_VLLM_API_KEY (litellm.yaml).
*/}}
{{- $litellmProvider := ternary "hosted_vllm" .provider (eq .provider "openai_compatible") -}}
{{- $fallback := .fallback | default dict -}}
{{- $fallbackEffort := $fallback.reasoningEffort | default "" -}}
{{- if and $fallback.modelName (not (regexMatch `^[A-Za-z0-9][A-Za-z0-9_.@\-]*$` $fallback.modelName)) -}}
{{- fail (printf "litellm.fallback.modelName %q must start with a letter or digit and use only letters, digits, _ . @ -" $fallback.modelName) -}}
{{- end -}}
{{- $fallbackName := "" -}}
{{- if and $fallback.modelName (not $fallbackEffort) -}}
{{- fail (printf "litellm.fallback.modelName %q is set without litellm.fallback.reasoningEffort, which is what renders the fallback alias" $fallback.modelName) -}}
{{- end -}}
{{- if $fallbackEffort -}}
{{- $fallbackName = $fallback.modelName | default (printf "%s-%s" .model $fallbackEffort) -}}
{{- end -}}
{{- $timeout := int (.timeoutSeconds | default 0) -}}
{{- $numRetries := int (.numRetries | default 0) -}}
{{- $retryAfter := int (.retryAfterSeconds | default 0) -}}
{{- if and (gt $retryAfter 0) (le $numRetries 0) -}}
{{- fail (printf "litellm.fallback.retryAfterSeconds %d is set without litellm.fallback.numRetries; the pause is between retries the router does not make" $retryAfter) -}}
{{- end -}}
{{- /*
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
*/}}
{{- $workerStaleSeconds := 120 -}}
{{- $firstChunkAllowanceSeconds := 60 -}}
{{- $gatewayHoldSeconds := mul (add $numRetries 1) $retryAfter -}}
{{- if and (gt $retryAfter 0) (gt (add $gatewayHoldSeconds $firstChunkAllowanceSeconds) $workerStaleSeconds) -}}
{{- fail (printf "litellm.fallback.numRetries %d with retryAfterSeconds %d holds a rate-limited call %ds at the gateway; with %ds for the model's first chunk that crosses the agents' %ds stale-stream bound (stale_timeout_seconds), and the agent would drop the stream before it sees the 429" $numRetries $retryAfter $gatewayHoldSeconds $firstChunkAllowanceSeconds $workerStaleSeconds) -}}
{{- end -}}
{{- /*
  The spend ceiling, as router_settings.provider_budget_config for the one
  provider every alias routes to. LiteLLM's router budget limiter
  (litellm/router_strategy/budget_limiter.py, v1.108.18) adds each response's
  cost to a per-provider counter in the router's cache, filters the provider's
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
*/}}
{{- $budget := .budget | default dict -}}
{{- $budgetUSD := float64 ($budget.usd | default 0) -}}
{{- $budgetPeriod := $budget.period | default "" -}}
{{- $budgetReplicas := max (int (.replicas | default 1)) 1 -}}
{{- $budgetPeriodPattern := `^[1-9][0-9]*(s|m|h|d|w|mo)$` -}}
{{- $budgetShareFormat := "%.4f" -}}
{{- $budgetShareZero := "0.0000" -}}
{{- $budgetShare := "" -}}
{{- if lt $budgetUSD 0.0 -}}
{{- fail (printf "litellm.budget.usd %v is negative; 0 turns the ceiling off" $budget.usd) -}}
{{- end -}}
{{- if gt $budgetUSD 0.0 -}}
{{- if not (regexMatch $budgetPeriodPattern $budgetPeriod) -}}
{{- fail (printf "litellm.budget.period %q is not a LiteLLM duration (a whole number and s, m, h, d, w or mo, such as 1d); litellm.budget.usd %v needs one" $budgetPeriod $budget.usd) -}}
{{- end -}}
{{- $budgetShare = printf $budgetShareFormat (divf $budgetUSD (float64 $budgetReplicas)) -}}
{{- if eq $budgetShare $budgetShareZero -}}
{{- fail (printf "litellm.budget.usd %v split across %d gateway replicas is under 0.0001 USD per replica, which LiteLLM reads as no ceiling; raise the budget or lower litellm.replicaCount" $budget.usd $budgetReplicas) -}}
{{- end -}}
{{- end -}}
{{- $primaries := list "model-default" "hermes-agent" .model -}}
{{- if and $fallbackName (has $fallbackName $primaries) -}}
{{- fail (printf "litellm.fallback.modelName %q is already a primary alias (%s); a model cannot fall back to itself" $fallbackName (join ", " $primaries)) -}}
{{- end -}}
model_list:
{{- range $primaries }}
  - model_name: {{ . }}
    litellm_params:
      model: {{ printf "%s/%s" $litellmProvider $.model }}
      {{- with $.apiBase }}
      api_base: {{ . | quote }}
      {{- end }}
      {{- with $.sslVerify }}
      ssl_verify: {{ . | quote }}
      {{- end }}
      {{- if gt $maxTokens 0 }}
      max_tokens: {{ $maxTokens }}
      {{- end }}
      {{- with $.reasoningEffort }}
      reasoning_effort: {{ . | quote }}
      {{- end }}
      {{- if $geminiThoughts }}
      thinking: {"type": "enabled"}
      {{- end }}
      {{- if $claudeDrop }}
      additional_drop_params: ["temperature", "top_p", "top_k"]
      {{- end }}
{{- end }}
{{- /*
  The fallback alias carries its own reasoning_effort, so it never takes the
  Gemini thinking key: the two on one deployment fail every Gemini 3.x request
  (see $geminiThoughts above).
*/}}
{{- if $fallbackName }}
  - model_name: {{ $fallbackName | quote }}
    litellm_params:
      model: {{ printf "%s/%s" $litellmProvider .model }}
      {{- with .apiBase }}
      api_base: {{ . | quote }}
      {{- end }}
      {{- with .sslVerify }}
      ssl_verify: {{ . | quote }}
      {{- end }}
      {{- if gt $maxTokens 0 }}
      max_tokens: {{ $maxTokens }}
      {{- end }}
      {{- if $claudeDrop }}
      additional_drop_params: ["temperature", "top_p", "top_k"]
      {{- end }}
      reasoning_effort: {{ $fallbackEffort | quote }}
{{- end }}
{{- /*
  Wildcard vertex_ai/* routing when the Web Console is enabled on a vertex_ai
  install, so the console can probe and test dynamically discovered Vertex AI
  models through the gateway without hand-patching litellm-config. Off when
  vertexWildcard is false, leaving all other renders byte-identical.
*/}}
{{- if and (eq .provider "vertex_ai") .vertexWildcard }}
  - model_name: "vertex_ai/*"
    litellm_params:
      model: "vertex_ai/*"
      {{- with .apiBase }}
      api_base: {{ . | quote }}
      {{- end }}
      {{- if gt $maxTokens 0 }}
      max_tokens: {{ $maxTokens }}
      {{- end }}
{{- end }}
litellm_settings:
  {{- if or .dropParams $fallbackEffort }}
  drop_params: true
  {{- end }}
  callbacks: {{ .callbacks }}
  {{- /*
    /metrics stays open to the scrape, as it was while the gateway had no
    master key: LiteLLM v1.108.18 runs its auth on /metrics unless this is
    false (litellm/__init__.py, prometheus_auth_middleware.py), and the
    managed-Prometheus scrape sends no key. Set as an attribute of the
    litellm module, like every other key here (proxy_server.py, load_config).
  */}}
  require_auth_for_metrics_endpoint: false
{{- /*
  Caller authentication, in the kustomize base's config.yaml too. custom_auth
  is the hook in files/litellm_caller_auth.py, mounted beside config.yaml,
  where LiteLLM resolves the module; its docstring says what it admits. The
  master key comes from the environment, which templates/litellm.yaml fills
  from the litellm-master-key Secret, so the ConfigMap carries no key.
*/}}
general_settings:
  master_key: os.environ/LITELLM_MASTER_KEY
  custom_auth: litellm_caller_auth.caller_auth
{{- /*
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
*/}}
{{- if or $claudeCache $fallbackName (gt $timeout 0) (gt $numRetries 0) (gt $retryAfter 0) $budgetShare }}
router_settings:
  {{- if $fallbackName }}
  fallbacks:
    {{- range $primaries }}
    - {{ . }}: [{{ $fallbackName | quote }}]
    {{- end }}
  {{- end }}
  {{- if gt $timeout 0 }}
  timeout: {{ $timeout }}
  {{- end }}
  {{- if gt $numRetries 0 }}
  num_retries: {{ $numRetries }}
  {{- end }}
  {{- /*
    The shortest pause before a retry. LiteLLM's own pause is an exponential
    backoff from 0.5s, so without this a 429 from a per-minute quota is
    retried inside the same closed minute. LiteLLM also clamps the pause to
    MAX_RETRY_DELAY (8s unless the environment says otherwise); the Deployment
    raises that to this value when it is above 8, in templates/litellm.yaml.
  */}}
  {{- if gt $retryAfter 0 }}
  retry_after: {{ $retryAfter }}
  {{- end }}
  {{- /*
    The spend ceiling's share for this replica; see the budget block above.
    Keyed on the provider prefix every alias carries, which is what LiteLLM
    resolves for the deployment and records on the logging payload.
  */}}
  {{- if $budgetShare }}
  provider_budget_config:
    {{ $litellmProvider }}:
      budget_limit: {{ $budgetShare }}
      time_period: {{ $budgetPeriod | quote }}
  {{- end }}
  {{- if $claudeCache }}
  default_litellm_params:
    cache_control_injection_points:
      - location: message
        role: system
        control:
          type: ephemeral
          ttl: 1h
      - location: message
        index: -3
      - location: message
        index: -1
  {{- end }}
{{- end }}
{{- end }}

{{/*
Selector labels for the operator Deployment. Kept minimal and stable:
selectors are immutable once the Deployment exists.
*/}}
{{- define "kube-agents.operatorSelectorLabels" -}}
app.kubernetes.io/name: {{ .Chart.Name }}-operator
app.kubernetes.io/instance: {{ .Release.Name }}
{{- end }}

{{/*
Whether the operator's PodMonitoring renders: the same tri-state as
platformAgent.podMonitoring (null follows the cluster, true and false decide),
and only while the manager serves metrics at all.
*/}}
{{- define "kube-agents.operatorPodMonitoring" -}}
{{- $metrics := .Values.operator.metrics | default dict -}}
{{- if $metrics.enabled -}}
{{- include "kube-agents.podMonitoringTriState" (dict "explicit" $metrics.podMonitoring "Capabilities" .Capabilities) -}}
{{- end -}}
{{- end }}

{{/*
The manager's metrics port: the bind flag, the containerPort, the
PodMonitoring endpoint and the NetworkPolicy rule read it here;
tests/test_chart_operator_monitoring.py holds them together.
*/}}
{{- define "kube-agents.operatorMetricsPort" -}}
8080
{{- end }}

{{/*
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
*/}}
{{- define "kube-agents.operatorMemoryFloorBytes" -}}
536870912
{{- end }}

{{- define "kube-agents.operatorResourcesCheck" -}}
{{- $prefix := "operator.resources" -}}
{{- $floor := include "kube-agents.operatorMemoryFloorBytes" . | int64 -}}
{{- $floorMi := div $floor 1048576 -}}
{{- $resources := .Values.operator.resources | default dict -}}
{{- if not (kindIs "map" $resources) -}}
{{- fail (printf "%s is %v, which is not a map of requests and limits, for example `limits: {memory: %dMi}`" $prefix $resources $floorMi) -}}
{{- end -}}
{{- $limits := (index $resources "limits") | default dict -}}
{{- if not (kindIs "map" $limits) -}}
{{- fail (printf "%s.limits is %v, which is not a map of resource name to quantity, for example `limits: {memory: %dMi}`" $prefix $limits $floorMi) -}}
{{- end -}}
{{- $quantity := index $limits "memory" -}}
{{- if not (or (kindIs "invalid" $quantity) (and (kindIs "string" $quantity) (eq $quantity ""))) -}}
{{- $raw := toString $quantity | trim -}}
{{- $key := printf "%s.limits.memory" $prefix -}}
{{- /* The grammar kube-agents.containerResourcesCheck admits, so quantityExact
       scales a value it can read rather than answering zero for one it cannot. */ -}}
{{- if hasPrefix "-" $raw -}}
{{- fail (printf "%s is %s; a quantity must not be negative" $key $raw) -}}
{{- end -}}
{{- if not (regexMatch (include "kube-agents.quantityPattern" .) (trimPrefix "+" $raw)) -}}
{{- fail (printf "%s is %q, which is not a Kubernetes quantity (a number with an optional suffix: Ki, Mi, Gi, Ti, Pi, Ei, n, u, m, k, M, G, T, P, E, or an integer exponent such as e3)" $key $raw) -}}
{{- end -}}
{{- /* Sprig's float64 answers 0 for a value past float64's range, which the
       compare below would read as under the floor and blame on the wrong thing. */ -}}
{{- if include "kube-agents.quantityOverflowsFloat64" $raw -}}
{{- fail (printf "%s is %s, which is not a representable byte count: it is past the range of a float64, which the chart would read as zero, and it exceeds the 9223372036854775807 bytes an int64 holds, which is what the Downward API hands the manager" $key $raw) -}}
{{- end -}}
{{- /* Between float64's range and int64's: a float64 holds it, the Downward API does not. */ -}}
{{- if include "kube-agents.bytesExceedInt64" $raw -}}
{{- fail (printf "%s is %s, which exceeds the 9223372036854775807 bytes an int64 holds, the most the Downward API hands the manager" $key $raw) -}}
{{- end -}}
{{- if lt (include "kube-agents.quantityExact" (dict "raw" $raw "cpu" false "key" $key) | float64) (float64 $floor) -}}
{{- fail (printf "%s is %s, under the %dMi floor the manager's cache is sized for; below it the manager is OOM-killed as the cache fills. Releases up to 0.16.0 shipped 128Mi, and `helm upgrade --reuse-values` keeps that release's defaults: upgrade with upgrade.sh or `--reset-then-reuse-values`, set at least %dMi, or omit the key for the default" $key $raw $floorMi $floorMi) -}}
{{- end -}}
{{- end -}}
{{- end }}

{{/*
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
*/}}
{{- define "kube-agents.topologySpreadConstraints" -}}
{{- if and .enabled (gt (int .replicas) 1) -}}
topologySpreadConstraints:
  - maxSkew: 1
    topologyKey: kubernetes.io/hostname
    whenUnsatisfiable: ScheduleAnyway
    matchLabelKeys:
      - pod-template-hash
    labelSelector:
      matchLabels:
        {{- .selectorLabels | nindent 8 }}
{{- end }}
{{- end }}

{{/*
The shadow-mode replay proxy's pod labels (litellm.replayShadow,
templates/litellm.yaml), and so its Deployment's selector, the
inference-gateway Service's selector while the proxy is on, and its egress
policy's podSelector. app: litellm because the worker pods' egress policies
admit only that label; the role tells the proxy from the LiteLLM pods, which
carry kubeagents.x-k8s.io/inference-role: litellm while the proxy is on.
*/}}
{{- define "kube-agents.replayShadowSelectorLabels" -}}
app: litellm
kubeagents.x-k8s.io/inference-role: replay-shadow
{{- end }}

{{- /*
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
project key as its namespace, only the Bitbucket providers accept an identity (an account UUID on
bitbucket), only a self-managed forge may declare a port or plain http, and a repository must name a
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
providers with AcceptsPort set (gitea), the host list mirrors githubHosts, the Bitbucket reserved
domains mirror the bitbucket provider's ReservedDomains, and the GitLab, Gitea and Bitbucket
namespace and identity patterns mirror gitlabNamespaceRegex, giteaNamespaceRegex,
bitbucketWorkspaceRegex, bitbucketProjectKeyRegex and bitbucketAccountUUIDRegex, all in
k8s-operator/api/v1alpha1.
*/}}
{{- define "kube-agents.forgeProviders" -}}
{{- $registered := list "github" "gitlab" "gitea" "bitbucket" "bitbucket-datacenter" -}}
{{- $selfManaged := list "gitea" -}}
{{- $defaultScheme := "https" -}}
{{- $githubHosts := list "github.com" "www.github.com" "ssh.github.com" -}}
{{- $reservedHosted := list "github.com" "www.github.com" "ssh.github.com" "gitlab.com" "www.gitlab.com" "bitbucket.org" "www.bitbucket.org" -}}
{{- $bitbucketHosts := list "bitbucket.org" "www.bitbucket.org" -}}
{{- /* Mirrors the bitbucket provider's ReservedDomains: no other provider may be declared at one. */ -}}
{{- $bitbucketReserved := "(^|\\.)(bitbucket\\.org|bitbucket\\.io|atlassian\\.com|atlassian\\.net)$" -}}
{{- $integ := .Values.platformAgent.integration -}}
{{- $forges := $integ.forges | default list -}}
{{- $repos := $integ.repositories | default list -}}
{{- $github := $integ.github | default dict -}}
{{- $gitRepo := $github.gitRepo | default "" -}}
{{- $githubSet := or $github.org (and $gitRepo (ne $gitRepo "None")) -}}
{{- if and (or $forges $repos) $githubSet -}}
{{- fail "set platformAgent.integration.forges and repositories, or platformAgent.integration.github, not both; github is a deprecated alias for one forge with provider: github" -}}
{{- end -}}
{{- $names := list -}}
{{- $providers := list -}}
{{- $namespaces := dict -}}
{{- $credentialHosts := dict -}}
{{- $forgeHosts := dict -}}
{{- $hostProviders := dict -}}
{{- $ghHost := "" -}}
{{- $ghCA := "" -}}
{{- /* Mirrors the github provider's ReservedDomains. */ -}}
{{- $githubReserved := "(^|\\.)(github\\.com|githubusercontent\\.com|githubassets\\.com|githubapp\\.com|github\\.io|github\\.dev|ghe\\.com)$" -}}
{{- range $i, $f := $forges -}}
{{- if not $f.name -}}
{{- fail (printf "platformAgent.integration.forges[%d].name is required" $i) -}}
{{- end -}}
{{- if has $f.name $names -}}
{{- fail (printf "platformAgent.integration.forges[%d].name %q is already declared; each forge needs its own name" $i $f.name) -}}
{{- end -}}
{{- $provider := $f.provider | default "github" -}}
{{- if not (has $provider $registered) -}}
{{- fail (printf "platformAgent.integration.forges[%d].provider is %q; must be one of %s" $i $provider (join ", " $registered)) -}}
{{- end -}}
{{- $host := $f.host | default "" -}}
{{- /* ASCII only before `lower`, which is Unicode: `gİthub.com` lowers to github.com, and the operator folds ASCII only, so it is another host. */ -}}
{{- /* A forge at a host other than github.com names its provider, as the CRD's rule, and before the host is judged as a GitHub host, so the remedy named is the provider: left to the default, a forge written for a GitLab instance would become a GitHub Enterprise Server. */ -}}
{{- if and (not $f.provider) $host (regexMatch "^[A-Za-z0-9.-]+$" $host) (not (has (lower $host) $githubHosts)) -}}
{{- fail (printf "platformAgent.integration.forges[%d].provider is required: the forge is at %q, not github.com; name it github for a GitHub Enterprise Server, gitlab for a GitLab instance, or bitbucket-datacenter for a Bitbucket Data Center instance" $i $f.host) -}}
{{- end -}}
{{- /* A github forge is at github.com in one of its spellings, or at a GitHub Enterprise Server host: a hostname, label by label, that is not under a domain where GitHub runs its own services and not GitLab's. */ -}}
{{- if and (eq $provider "github") $host (not (and (regexMatch "^[A-Za-z0-9.-]+$" $host) (has (lower $host) $githubHosts))) (or (not (regexMatch "^[A-Za-z0-9]([A-Za-z0-9-]*[A-Za-z0-9])?(\\.[A-Za-z0-9]([A-Za-z0-9-]*[A-Za-z0-9])?)+$" $host)) (gt (len $host) 253) (regexMatch $githubReserved (lower $host)) (regexMatch "(^|\\.)gitlab\\.com$" (lower $host)) (regexMatch $bitbucketReserved (lower $host))) -}}
{{- fail (printf "platformAgent.integration.forges[%d].host is %q, which provider github does not serve: name github.com or a GitHub Enterprise Server host" $i $f.host) -}}
{{- end -}}
{{- /* One host per forge, and one GitHub host per install, as the operator's hostConflicts. */ -}}
{{- $canon := lower ($host | default "") -}}
{{- if eq $provider "github" -}}
{{- if or (not $canon) (has $canon $githubHosts) }}{{ $canon = "github.com" }}{{ end -}}
{{- if and $ghHost (ne $ghHost $canon) -}}
{{- fail (printf "platformAgent.integration.forges[%d].host: this install's GitHub host is already %s; an install serves one GitHub host, github.com or one GitHub Enterprise Server" $i $ghHost) -}}
{{- end -}}
{{- $ghHost = $canon -}}
{{- else if eq $provider "gitlab" -}}
{{- if or (not $canon) (eq $canon "www.gitlab.com") }}{{ $canon = "gitlab.com" }}{{ end -}}
{{- else if eq $provider "bitbucket" -}}
{{- /* Bitbucket Cloud has one host. A Data Center instance is the other provider. */ -}}
{{- if and $canon (not (has $canon $bitbucketHosts)) -}}
{{- fail (printf "platformAgent.integration.forges[%d].host is %q, but provider bitbucket is Bitbucket Cloud at bitbucket.org only; for a Bitbucket Data Center instance, use provider bitbucket-datacenter" $i $f.host) -}}
{{- end -}}
{{- $canon = "bitbucket.org" -}}
{{- end -}}
{{- if and $canon (hasKey $hostProviders $canon) (ne (get $hostProviders $canon) $provider) -}}
{{- fail (printf "platformAgent.integration.forges[%d].host: %s is already the host of a %s forge; one host is one forge's" $i $canon (get $hostProviders $canon)) -}}
{{- end -}}
{{- if $canon -}}
{{- $_ := set $hostProviders $canon $provider -}}
{{- end -}}
{{- /* On every provider: the CRD's schema refuses the name wherever it is written, so the chart does too, naming the values key. */ -}}
{{- $secret := ($f.credentialsRef | default dict).name | default "" -}}
{{- if and $secret (or (gt (len $secret) 253) (not (regexMatch "^[a-z0-9]([-a-z0-9]*[a-z0-9])?(\\.[a-z0-9]([-a-z0-9]*[a-z0-9])?)*$" $secret))) -}}
{{- fail (printf "platformAgent.integration.forges[%d].credentialsRef.name is %q, which is not a Secret name (a lowercase DNS subdomain of at most 253 characters)" $i $secret) -}}
{{- end -}}
{{- $caMap := ($f.caBundleRef | default dict).name | default "" -}}
{{- /* A caBundleRef with no name renders nothing, so the CA would be silently missing: the CRD requires the name, and so does the chart. */ -}}
{{- if and $f.caBundleRef (not $caMap) -}}
{{- fail (printf "platformAgent.integration.forges[%d].caBundleRef needs a name: the Secret that holds the CA" $i) -}}
{{- end -}}
{{- if $caMap -}}
{{- /* gitlab.com and github.com present certificates the public CAs sign: a private CA must never vouch for them. */ -}}
{{- if eq $provider "bitbucket" -}}
{{- fail (printf "platformAgent.integration.forges[%d].caBundleRef cannot be set on provider bitbucket: bitbucket.org uses the public CAs" $i) -}}
{{- end -}}
{{- if and (has $provider (list "github" "gitlab")) (or (not $host) (has (lower $host) (concat (list "gitlab.com" "www.gitlab.com") $githubHosts))) -}}
{{- fail (printf "platformAgent.integration.forges[%d].caBundleRef is for a self-managed host; gitlab.com and github.com use the public CAs, so set host to the instance's hostname or drop caBundleRef" $i) -}}
{{- end -}}
{{- if eq ($f.scheme | default $defaultScheme) "http" -}}
{{- fail (printf "platformAgent.integration.forges[%d].caBundleRef cannot be set when scheme is http" $i) -}}
{{- end -}}
{{- if or (gt (len $caMap) 253) (not (regexMatch "^[a-z0-9]([-a-z0-9]*[a-z0-9])?(\\.[a-z0-9]([-a-z0-9]*[a-z0-9])?)*$" $caMap)) -}}
{{- fail (printf "platformAgent.integration.forges[%d].caBundleRef.name is %q, which is not a Secret name (a lowercase DNS subdomain of at most 253 characters)" $i $caMap) -}}
{{- end -}}
{{- $caKey := ($f.caBundleRef | default dict).key | default "" -}}
{{- if and $caKey (or (gt (len $caKey) 253) (not (regexMatch "^[-._a-zA-Z0-9]+$" $caKey)) (eq $caKey ".") (hasPrefix ".." $caKey)) -}}
{{- fail (printf "platformAgent.integration.forges[%d].caBundleRef.key is %q, which is not a Secret key" $i $caKey) -}}
{{- end -}}
{{- /* One CA bundle for the one GitHub host, as the operator's hostConflicts: the broker trusts one bundle per host. */ -}}
{{- if eq $provider "github" -}}
{{- $thisCA := printf "%s/%s" $caMap ($caKey | default "ca.crt") -}}
{{- if and $ghCA (ne $ghCA $thisCA) -}}
{{- fail (printf "platformAgent.integration.forges[%d].host: %s already has a CA bundle, %s; the broker trusts one CA bundle per host, so name the same Secret key on both forges or on one" $i $ghHost $ghCA) -}}
{{- end -}}
{{- $ghCA = $thisCA -}}
{{- end -}}
{{- end -}}
{{- $isSelfManaged := has $provider $selfManaged -}}
{{- if and $f.port (not $isSelfManaged) -}}
{{- fail (printf "platformAgent.integration.forges[%d].port is set, but provider %s does not accept a port; only %s does" $i $provider (join ", " $selfManaged)) -}}
{{- end -}}
{{- if and $f.scheme (ne $f.scheme $defaultScheme) (not $isSelfManaged) -}}
{{- fail (printf "platformAgent.integration.forges[%d].scheme is %q, but provider %s is %s only" $i $f.scheme $provider $defaultScheme) -}}
{{- end -}}
{{- if eq $provider "gitlab" -}}
{{- /* Any GitHub name, not only its three spellings: api.github.com or raw.githubusercontent.com would hand GitHub's traffic a GitLab token. */ -}}
{{- /* Label by label, as the operator's DNS-subdomain check: no empty or dash-edged label. */ -}}
{{- if and $host (or (not (regexMatch "^[A-Za-z0-9]([A-Za-z0-9-]*[A-Za-z0-9])?(\\.[A-Za-z0-9]([A-Za-z0-9-]*[A-Za-z0-9])?)+$" $host)) (gt (len $host) 253) (regexMatch $githubReserved (lower $host)) (regexMatch $bitbucketReserved (lower $host))) -}}
{{- fail (printf "platformAgent.integration.forges[%d].host is %q, which is not a hostname a gitlab forge can be at" $i $f.host) -}}
{{- end -}}
{{- if not $secret -}}
{{- fail (printf "platformAgent.integration.forges[%d] is a gitlab forge with no credentialsRef.name; name the Secret that holds its access token under the key token" $i) -}}
{{- end -}}
{{- /* One credential per host in the broker: www.gitlab.com is gitlab.com. */ -}}
{{- $glHost := lower ($host | default "gitlab.com") -}}
{{- if eq $glHost "www.gitlab.com" }}{{ $glHost = "gitlab.com" }}{{ end -}}
{{- if hasKey $credentialHosts $glHost -}}
{{- fail (printf "platformAgent.integration.forges[%d].host: %s is already served by forges[%s]; the broker holds one credential per host, so declare one %s forge there" $i $glHost (get $credentialHosts $glHost) $provider) -}}
{{- end -}}
{{- $_ := set $credentialHosts $glHost (toString $i) -}}
{{- $_ := set $forgeHosts $f.name (ternary (list "gitlab.com" "www.gitlab.com") (list $glHost) (eq $glHost "gitlab.com")) -}}
{{- else if eq $provider "bitbucket" -}}
{{- if not $secret -}}
{{- fail (printf "platformAgent.integration.forges[%d] is a bitbucket forge with no credentialsRef.name; name the Secret that holds its API or access token under the key token" $i) -}}
{{- end -}}
{{- if hasKey $credentialHosts "bitbucket.org" -}}
{{- fail (printf "platformAgent.integration.forges[%d].host: bitbucket.org is already served by forges[%s]; the broker holds one credential per host, so declare one bitbucket forge" $i (get $credentialHosts "bitbucket.org")) -}}
{{- end -}}
{{- $_ := set $credentialHosts "bitbucket.org" (toString $i) -}}
{{- $_ := set $forgeHosts $f.name $bitbucketHosts -}}
{{- else if eq $provider "bitbucket-datacenter" -}}
{{- if not $host -}}
{{- fail (printf "platformAgent.integration.forges[%d].host is required: provider bitbucket-datacenter is self-managed and has no default host" $i) -}}
{{- end -}}
{{- if or (has (lower $host) $reservedHosted) (regexMatch $githubReserved (lower $host)) (regexMatch "(^|\\.)gitlab\\.com$" (lower $host)) (regexMatch $bitbucketReserved (lower $host)) -}}
{{- fail (printf "platformAgent.integration.forges[%d].host is %q, which is a hosted SaaS domain and cannot be targeted by self-managed provider bitbucket-datacenter; Bitbucket Cloud is provider bitbucket" $i $f.host) -}}
{{- end -}}
{{- if or (not (regexMatch "^[A-Za-z0-9]([A-Za-z0-9-]*[A-Za-z0-9])?(\\.[A-Za-z0-9]([A-Za-z0-9-]*[A-Za-z0-9])?)+$" $host)) (gt (len $host) 253) -}}
{{- fail (printf "platformAgent.integration.forges[%d].host is %q, which is not a multi-label DNS hostname; a Bitbucket Data Center instance is served at the root path on port 443, so give the hostname alone" $i $f.host) -}}
{{- end -}}
{{- if not $secret -}}
{{- fail (printf "platformAgent.integration.forges[%d].credentialsRef.name is required: provider bitbucket-datacenter needs the Secret that holds its HTTP access token" $i) -}}
{{- end -}}
{{- $canonHost := lower $host -}}
{{- if hasKey $credentialHosts $canonHost -}}
{{- fail (printf "platformAgent.integration.forges[%d].host: %s is already served by forges[%s]; the broker holds one credential per host, so declare one %s forge there" $i $canonHost (get $credentialHosts $canonHost) $provider) -}}
{{- end -}}
{{- $_ := set $credentialHosts $canonHost (toString $i) -}}
{{- $_ := set $forgeHosts $f.name (list $canonHost) -}}
{{- else if $isSelfManaged -}}
{{- if not $host -}}
{{- fail (printf "platformAgent.integration.forges[%d].host is required: provider %s is self-managed and has no default host" $i $provider) -}}
{{- end -}}
{{- if or (has (lower $host) $reservedHosted) (regexMatch $githubReserved (lower $host)) (regexMatch "(^|\\.)gitlab\\.com$" (lower $host)) (regexMatch $bitbucketReserved (lower $host)) -}}
{{- fail (printf "platformAgent.integration.forges[%d].host is %q, which is a hosted SaaS domain and cannot be targeted by self-managed provider %s" $i $f.host $provider) -}}
{{- end -}}
{{- if or (not (regexMatch "^[A-Za-z0-9]([A-Za-z0-9-]*[A-Za-z0-9])?(\\.[A-Za-z0-9]([A-Za-z0-9-]*[A-Za-z0-9])?)+$" $host)) (gt (len $host) 253) -}}
{{- fail (printf "platformAgent.integration.forges[%d].host is %q, which is not a multi-label DNS hostname" $i $f.host) -}}
{{- end -}}
{{- if and (eq ($f.scheme | default $defaultScheme) "http") (not (or (hasSuffix ".svc" (lower $host)) (hasSuffix ".svc.cluster.local" (lower $host)))) -}}
{{- fail (printf "platformAgent.integration.forges[%d].scheme is \"http\", which is only supported for in-cluster Kubernetes Services (*.svc or *.svc.cluster.local); got host %q" $i $f.host) -}}
{{- end -}}
{{- if not $secret -}}
{{- fail (printf "platformAgent.integration.forges[%d].credentialsRef.name is required: provider %s is self-managed and requires an API token Secret" $i $provider) -}}
{{- end -}}
{{- $canonHost := lower $host -}}
{{- if hasKey $credentialHosts $canonHost -}}
{{- fail (printf "platformAgent.integration.forges[%d].host: %s is already served by forges[%s]; the broker holds one credential per host, so declare one %s forge there" $i $canonHost (get $credentialHosts $canonHost) $provider) -}}
{{- end -}}
{{- $_ := set $credentialHosts $canonHost (toString $i) -}}
{{- $_ := set $forgeHosts $f.name (list $canonHost) -}}
{{- else -}}
{{- $_ := set $forgeHosts $f.name (ternary $githubHosts (list $ghHost) (eq $ghHost "github.com")) -}}
{{- end -}}
{{- $namespace := $f.namespace | default "" -}}
{{- if and (eq $provider "github") $namespace (not (regexMatch "^[a-zA-Z0-9]([a-zA-Z0-9-]{0,37}[a-zA-Z0-9])?$" $namespace)) -}}
{{- fail (printf "platformAgent.integration.forges[%d].namespace is %q, which is not a GitHub organisation or user name" $i $namespace) -}}
{{- end -}}
{{- if and (eq $provider "gitlab") (gt (len $namespace) 255) -}}
{{- fail (printf "platformAgent.integration.forges[%d].namespace is longer than 255 characters" $i) -}}
{{- end -}}
{{- if and (eq $provider "gitlab") $namespace (not (regexMatch "^[A-Za-z0-9_]([A-Za-z0-9_.-]*[A-Za-z0-9_-])?(/[A-Za-z0-9_]([A-Za-z0-9_.-]*[A-Za-z0-9_-])?)*$" $namespace)) -}}
{{- fail (printf "platformAgent.integration.forges[%d].namespace is %q, which is not a GitLab group path" $i $namespace) -}}
{{- end -}}
{{- if and (eq $provider "gitlab") $namespace -}}
{{- /* As the operator: GitLab refuses a segment ending in .git or .atom, and the broker would read such a prefix with the suffix trimmed. */ -}}
{{- if regexMatch "(?i)\\.(git|atom)(/|$)" $namespace -}}
{{- fail (printf "platformAgent.integration.forges[%d].namespace is %q; a GitLab group segment may not end in .git or .atom" $i $namespace) -}}
{{- end -}}
{{- /* A first segment that is a forge host is a host, not a group: the operator refuses it, so the chart does, naming the values key. */ -}}
{{- $first := lower (first (splitList "/" $namespace)) -}}
{{- if or (has $first (list "github.com" "www.github.com" "ssh.github.com" "gitlab.com" "www.gitlab.com")) (eq $first (lower ($host | default "gitlab.com"))) -}}
{{- fail (printf "platformAgent.integration.forges[%d].namespace is %q, which starts with the forge host %q; name the group alone" $i $namespace $first) -}}
{{- end -}}
{{- end -}}
{{- if and (eq $provider "gitea") (gt (len $namespace) 40) -}}
{{- fail (printf "platformAgent.integration.forges[%d].namespace is longer than 40 characters" $i) -}}
{{- end -}}
{{- if and (eq $provider "gitea") $namespace (not (regexMatch "^[A-Za-z0-9_]([A-Za-z0-9_.-]*[A-Za-z0-9_])?$" $namespace)) -}}
{{- fail (printf "platformAgent.integration.forges[%d].namespace is %q, which is not a Gitea user or organisation name" $i $namespace) -}}
{{- end -}}
{{- if and (eq $provider "gitea") $namespace (or (has (lower $namespace) $reservedHosted) (eq (lower $namespace) (lower $host))) -}}
{{- fail (printf "platformAgent.integration.forges[%d].namespace is %q, which is the forge host; name the owner or organisation alone" $i $namespace) -}}
{{- end -}}
{{- if eq $provider "bitbucket" -}}
{{- if gt (len $namespace) 255 -}}
{{- fail (printf "platformAgent.integration.forges[%d].namespace is longer than 255 characters" $i) -}}
{{- end -}}
{{- if and $namespace (not (regexMatch "^[a-z0-9][a-z0-9_-]*$" $namespace)) -}}
{{- fail (printf "platformAgent.integration.forges[%d].namespace is %q, which is not a Bitbucket Cloud workspace ID (lowercase letters, digits, - and _)" $i $namespace) -}}
{{- end -}}
{{- end -}}
{{- if eq $provider "bitbucket-datacenter" -}}
{{- if gt (len $namespace) 255 -}}
{{- fail (printf "platformAgent.integration.forges[%d].namespace is longer than 255 characters" $i) -}}
{{- end -}}
{{- if and $namespace (not (regexMatch "^[A-Za-z][A-Za-z0-9_]*$" $namespace)) -}}
{{- fail (printf "platformAgent.integration.forges[%d].namespace is %q, which is not a Bitbucket Data Center project key (a letter, then letters, digits and _)" $i $namespace) -}}
{{- end -}}
{{- end -}}
{{- /* identity is the login the forge's credential acts as, for a token that cannot name its own account; only the Bitbucket brokers read it. */ -}}
{{- with $f.identity -}}
{{- if not (has $provider (list "bitbucket" "bitbucket-datacenter")) -}}
{{- fail (printf "platformAgent.integration.forges[%d].identity is set, but provider %s does not read it; only bitbucket and bitbucket-datacenter do" $i $provider) -}}
{{- end -}}
{{- /* The CRD's grammar for identity, on both providers. */ -}}
{{- if not (regexMatch "^[A-Za-z0-9._@+{}-]{1,255}$" (toString .)) -}}
{{- fail (printf "platformAgent.integration.forges[%d].identity is %q; it is 1 to 255 letters, digits and . _ @ + { } -" $i (toString .)) -}}
{{- end -}}
{{- if and (eq $provider "bitbucket") (not (regexMatch "^(\\{[0-9A-Fa-f]{8}-[0-9A-Fa-f]{4}-[0-9A-Fa-f]{4}-[0-9A-Fa-f]{4}-[0-9A-Fa-f]{12}\\}|[0-9A-Fa-f]{8}-[0-9A-Fa-f]{4}-[0-9A-Fa-f]{4}-[0-9A-Fa-f]{4}-[0-9A-Fa-f]{12})$" (toString .))) -}}
{{- fail (printf "platformAgent.integration.forges[%d].identity is %q; on provider bitbucket it is the account UUID the token acts as, with or without its braces" $i (toString .)) -}}
{{- end -}}
{{- end -}}
{{- $names = append $names $f.name -}}
{{- $providers = append $providers $provider -}}
{{- $_ := set $namespaces $f.name $namespace -}}
{{- end -}}
{{- $gitops := dict -}}
{{- range $i, $r := $repos -}}
{{- if eq ($r.role | default "") "gitops" -}}
{{- if hasKey $gitops "index" -}}
{{- fail (printf "platformAgent.integration.repositories[%d].role is gitops, but repositories[%d] already is; at most one repository may have role gitops" $i (get $gitops "index")) -}}
{{- end -}}
{{- $_ := set $gitops "index" $i -}}
{{- end -}}
{{- if not (has $r.forge $names) -}}
{{- fail (printf "platformAgent.integration.repositories[%d].forge is %q, which is not a name in platformAgent.integration.forges" $i ($r.forge | default "")) -}}
{{- end -}}
{{- $repository := $r.repository | default "" -}}
{{- if not $repository -}}
{{- fail (printf "platformAgent.integration.repositories[%d].repository is required" $i) -}}
{{- end -}}
{{- if eq $repository "None" -}}
{{- fail (printf "platformAgent.integration.repositories[%d].repository is \"None\", the deprecated github.gitRepo's \"no repository\" value; omit the entry instead" $i) -}}
{{- end -}}
{{- /* Bare as the operator reads it: surrounding slashes and one `.git` dropped first, so `infra/` is bare too. */ -}}
{{- $trimmed := trimAll "/" $repository -}}
{{- $name := trimSuffix ".git" $trimmed -}}
{{- if and $name (not (hasSuffix "/" $name)) -}}
{{- $trimmed = trimAll "/" $name -}}
{{- end -}}
{{- /* A forge's own host followed only by `/` names no repository, which a namespace would not fix; the operator refuses it against this entry. */ -}}
{{- $hostOnly := and (hasSuffix "/" $repository) (regexMatch "^[A-Za-z0-9./-]+$" $repository) (has (lower (trimAll "/" $repository)) (get $forgeHosts $r.forge)) -}}
{{- if and (not (contains "/" $trimmed)) (not (contains ":" $repository)) (not $hostOnly) (not $r.namespace) (not (get $namespaces $r.forge)) -}}
{{- fail (printf "platformAgent.integration.repositories[%d].repository is %q, a bare name, but neither the entry nor forge %q declares a namespace to qualify it" $i $repository $r.forge) -}}
{{- end -}}
{{- end -}}
{{- if $githubSet -}}
{{- $providers = list "github" -}}
{{- end -}}
{{- join "," (uniq $providers) -}}
{{- end }}

{{/*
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
*/}}
{{- define "kube-agents.webhookServiceName" -}}
{{ .Release.Name }}-webhook-service
{{- end }}

{{- define "kube-agents.webhookCertificateName" -}}
{{ .Release.Name }}-serving-cert
{{- end }}

{{- define "kube-agents.webhookCertSecretName" -}}
{{ .Release.Name }}-webhook-certs
{{- end }}

{{- define "kube-agents.webhookConfigurationPrefix" -}}
{{ .Release.Name }}-{{ .Release.Namespace }}
{{- end }}

{{/*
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
*/}}
{{- define "kube-agents.rollingUpdateFenceposts" -}}
{{- $ru := .rollingUpdate | default dict -}}
{{- $surge := $ru.maxSurge -}}
{{- $unavail := $ru.maxUnavailable -}}
{{- $defaultSurge := .defaultSurge -}}
{{- if kindIs "invalid" $defaultSurge }}{{- $defaultSurge = 1 }}{{- end -}}
{{- $defaultUnavail := .defaultUnavailable -}}
{{- if kindIs "invalid" $defaultUnavail }}{{- $defaultUnavail = 0 }}{{- end -}}
{{- if or (kindIs "invalid" $surge) (eq (toString $surge) "") }}{{- $surge = $defaultSurge }}{{- end -}}
{{- if or (kindIs "invalid" $unavail) (eq (toString $unavail) "") }}{{- $unavail = $defaultUnavail }}{{- end -}}
{{- $surgeNum := trimSuffix "%" (trim (toString $surge)) -}}
{{- $unavailNum := trimSuffix "%" (trim (toString $unavail)) -}}
{{- $numeric := "^[0-9]+(\\.[0-9]+)?$" -}}
{{- if and (regexMatch $numeric $surgeNum) (regexMatch $numeric $unavailNum) -}}
{{- if and (eq (float64 $surgeNum) 0.0) (eq (float64 $unavailNum) 0.0) -}}
{{- fail (printf "%s: maxSurge (%v) and maxUnavailable (%v) may not both be zero — the Deployment would have no way to make progress, and the API server rejects it." .scope $surge $unavail) -}}
{{- end -}}
{{- end -}}
maxSurge: {{ $surge }}
maxUnavailable: {{ $unavail }}
{{- end }}

{{/*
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
*/}}
{{- /* Float to int64, saturating rather than wrapping. 2^63 is the first float64 above
       math.MaxInt64, which is not itself representable as a float64 — comparing against
       a rounded MaxInt64 would let the wrapping value through. */ -}}
{{- define "kube-agents.clampInt64" -}}
{{- $v := float64 . -}}
{{- if ge $v 9223372036854775808.0 -}}
9223372036854775807
{{- else -}}
{{- $v | int64 -}}
{{- end -}}
{{- end }}

{{- /* Saturating int64 add and multiply for the quota sums. Sprig's add and mul are
       plain int64 and wrap. A sidecar or proxy resource limit the validator admits
       (any byte count under 2^63; bytesExceedInt64 refuses the rest) can still carry
       the agent-pod sum or the replica multiply past int64, wrapping a `required`
       figure negative so the quota check passes every quota -- the exact failure the
       preflight exists to prevent. These compute in float64 and clamp with clampInt64,
       so an over-large figure makes `required` read as the MaxInt64 ceiling, which no
       real quota satisfies, rather than negative. float64 loses integer precision above
       2^53, which only shifts a figure already far larger than any quota, where the
       ceiling is the intended answer. Take (dict "a" <int64> "b" <int64>). */ -}}
{{- define "kube-agents.satAdd" -}}
{{- include "kube-agents.clampInt64" (addf (float64 .a) (float64 .b)) -}}
{{- end }}
{{- define "kube-agents.satMul" -}}
{{- include "kube-agents.clampInt64" (mulf (float64 .a) (float64 .b)) -}}
{{- end }}

{{- define "kube-agents.parseCpuMillis" -}}
{{- $raw := include "kube-agents.normalizeQuantity" . -}}
{{- $numeric := "^[0-9]+(\\.[0-9]+)?([eE][-+]?[0-9]+)?$" -}}
{{- $binaryCores := dict "Ki" 1024.0 "Mi" 1048576.0 "Gi" 1073741824.0 "Ti" 1099511627776.0 "Pi" 1125899906842624.0 "Ei" 1152921504606846976.0 -}}
{{- $decimalCores := dict "k" 1000.0 "M" 1000000.0 "G" 1000000000.0 "T" 1000000000000.0 "P" 1000000000000000.0 "E" 1000000000000000000.0 -}}
{{- if or (eq $raw "") (eq $raw "<nil>") -}}
0
{{- else if hasSuffix "m" $raw -}}
{{- $n := trimSuffix "m" $raw -}}
{{- if not (regexMatch $numeric $n) -}}
{{- fail (printf "quota preflight: cannot parse CPU quantity %q — set quotaPreflight.enabled=false to bypass, and please report it." $raw) -}}
{{- end -}}
{{- include "kube-agents.clampInt64" (ceil (float64 $n)) -}}
{{- else if hasSuffix "u" $raw -}}
{{- $n := trimSuffix "u" $raw -}}
{{- if not (regexMatch $numeric $n) -}}
{{- fail (printf "quota preflight: cannot parse CPU quantity %q — set quotaPreflight.enabled=false to bypass, and please report it." $raw) -}}
{{- end -}}
{{- include "kube-agents.clampInt64" (ceil (divf (float64 $n) 1000.0)) -}}
{{- else if hasSuffix "n" $raw -}}
{{- $n := trimSuffix "n" $raw -}}
{{- if not (regexMatch $numeric $n) -}}
{{- fail (printf "quota preflight: cannot parse CPU quantity %q — set quotaPreflight.enabled=false to bypass, and please report it." $raw) -}}
{{- end -}}
{{- include "kube-agents.clampInt64" (ceil (divf (float64 $n) 1000000.0)) -}}
{{- else -}}
{{- $out := "" -}}
{{- range $unit, $mult := $binaryCores -}}
{{- if and (eq $out "") (hasSuffix $unit $raw) -}}
{{- $n := trimSuffix $unit $raw -}}
{{- if not (regexMatch $numeric $n) -}}
{{- fail (printf "quota preflight: cannot parse CPU quantity %q — set quotaPreflight.enabled=false to bypass, and please report it." $raw) -}}
{{- end -}}
{{- $out = include "kube-agents.clampInt64" (ceil (mulf (mulf (float64 $n) $mult) 1000.0)) -}}
{{- end -}}
{{- end -}}
{{- range $unit, $mult := $decimalCores -}}
{{- if and (eq $out "") (hasSuffix $unit $raw) -}}
{{- $n := trimSuffix $unit $raw -}}
{{- if not (regexMatch $numeric $n) -}}
{{- fail (printf "quota preflight: cannot parse CPU quantity %q — set quotaPreflight.enabled=false to bypass, and please report it." $raw) -}}
{{- end -}}
{{- $out = include "kube-agents.clampInt64" (ceil (mulf (mulf (float64 $n) $mult) 1000.0)) -}}
{{- end -}}
{{- end -}}
{{- if eq $out "" -}}
{{- if not (regexMatch $numeric $raw) -}}
{{- fail (printf "quota preflight: cannot parse CPU quantity %q — set quotaPreflight.enabled=false to bypass, and please report it." $raw) -}}
{{- end -}}
{{- $out = include "kube-agents.clampInt64" (ceil (mulf (float64 $raw) 1000.0)) -}}
{{- end -}}
{{- $out -}}
{{- end -}}
{{- end }}

{{- /* A quantity in the CRD's grammar rewritten into the one parseCpuMillis and
       parseBytes read, which both call it first: trimmed, the leading "+" dropped,
       `.5` written `0.5`, and `1.` written `1`. A "-" is left in place, so a negative
       still fails the parse. */ -}}
{{- define "kube-agents.normalizeQuantity" -}}
{{- $raw := trimPrefix "+" (trim (toString .)) -}}
{{- if hasPrefix "." $raw -}}
{{- $raw = printf "0%s" $raw -}}
{{- end -}}
{{- regexReplaceAll "^([0-9]+)\\.([^0-9]|$)" $raw "${1}${2}" -}}
{{- end }}

{{- define "kube-agents.parseBytes" -}}
{{- $raw := include "kube-agents.normalizeQuantity" . -}}
{{- $numeric := "^[0-9]+(\\.[0-9]+)?([eE][-+]?[0-9]+)?$" -}}
{{- $binary := dict "Ki" 1024.0 "Mi" 1048576.0 "Gi" 1073741824.0 "Ti" 1099511627776.0 "Pi" 1125899906842624.0 "Ei" 1152921504606846976.0 -}}
{{- $decimal := dict "k" 1000.0 "M" 1000000.0 "G" 1000000000.0 "T" 1000000000000.0 "P" 1000000000000000.0 "E" 1000000000000000000.0 -}}
{{- if or (eq $raw "") (eq $raw "<nil>") -}}
0
{{- else if hasSuffix "m" $raw -}}
{{- $n := trimSuffix "m" $raw -}}
{{- if not (regexMatch $numeric $n) -}}
{{- fail (printf "quota preflight: cannot parse quantity %q (memory, storage or count) — set quotaPreflight.enabled=false to bypass, and please report it." $raw) -}}
{{- end -}}
{{- include "kube-agents.clampInt64" (ceil (divf (float64 $n) 1000.0)) -}}
{{- else if hasSuffix "u" $raw -}}
{{- $n := trimSuffix "u" $raw -}}
{{- if not (regexMatch $numeric $n) -}}
{{- fail (printf "quota preflight: cannot parse quantity %q (memory, storage or count) — set quotaPreflight.enabled=false to bypass, and please report it." $raw) -}}
{{- end -}}
{{- include "kube-agents.clampInt64" (ceil (divf (float64 $n) 1000000.0)) -}}
{{- else if hasSuffix "n" $raw -}}
{{- $n := trimSuffix "n" $raw -}}
{{- if not (regexMatch $numeric $n) -}}
{{- fail (printf "quota preflight: cannot parse quantity %q (memory, storage or count) — set quotaPreflight.enabled=false to bypass, and please report it." $raw) -}}
{{- end -}}
{{- include "kube-agents.clampInt64" (ceil (divf (float64 $n) 1000000000.0)) -}}
{{- else -}}
{{- $out := "" -}}
{{- range $unit, $mult := $binary -}}
{{- if and (eq $out "") (hasSuffix $unit $raw) -}}
{{- $n := trimSuffix $unit $raw -}}
{{- if not (regexMatch $numeric $n) -}}
{{- fail (printf "quota preflight: cannot parse quantity %q (memory, storage or count) — set quotaPreflight.enabled=false to bypass, and please report it." $raw) -}}
{{- end -}}
{{- $out = include "kube-agents.clampInt64" (mulf (float64 $n) $mult) -}}
{{- end -}}
{{- end -}}
{{- if eq $out "" -}}
{{- range $unit, $mult := $decimal -}}
{{- if and (eq $out "") (hasSuffix $unit $raw) -}}
{{- $n := trimSuffix $unit $raw -}}
{{- if not (regexMatch $numeric $n) -}}
{{- fail (printf "quota preflight: cannot parse quantity %q (memory, storage or count) — set quotaPreflight.enabled=false to bypass, and please report it." $raw) -}}
{{- end -}}
{{- $out = include "kube-agents.clampInt64" (mulf (float64 $n) $mult) -}}
{{- end -}}
{{- end -}}
{{- end -}}
{{- if eq $out "" -}}
{{- if not (regexMatch $numeric $raw) -}}
{{- fail (printf "quota preflight: cannot parse quantity %q (memory, storage or count) — set quotaPreflight.enabled=false to bypass, and please report it." $raw) -}}
{{- end -}}
{{- $out = include "kube-agents.clampInt64" (float64 $raw) -}}
{{- end -}}
{{- $out -}}
{{- end -}}
{{- end }}

{{- /* "true" when a byte quantity's value is at or past 2^63, which parseBytes saturates
       to math.MaxInt64 and the operator refuses as unrepresentable. The quota sums want
       the saturation; the credential-proxy render check wants the refusal, so it asks
       this first. The arithmetic is parseBytes', so a value float64 rounds up to 2^63
       from just below it (within 1024 of it) is refused too. Reads only what
       parseBytes reads; call it after the quantity has passed the CRD's grammar. */ -}}
{{- define "kube-agents.bytesExceedInt64" -}}
{{- $raw := include "kube-agents.normalizeQuantity" . -}}
{{- $scaled := dict "Ki" 1024.0 "Mi" 1048576.0 "Gi" 1073741824.0 "Ti" 1099511627776.0 "Pi" 1125899906842624.0 "Ei" 1152921504606846976.0 "k" 1000.0 "M" 1000000.0 "G" 1000000000.0 "T" 1000000000000.0 "P" 1000000000000000.0 "E" 1000000000000000000.0 -}}
{{- $divided := dict "m" 1000.0 "u" 1000000.0 "n" 1000000000.0 -}}
{{- $v := "" -}}
{{- range $unit, $mult := $scaled -}}
{{- if and (kindIs "string" $v) (hasSuffix $unit $raw) -}}
{{- $v = mulf (float64 (trimSuffix $unit $raw)) $mult -}}
{{- end -}}
{{- end -}}
{{- range $unit, $div := $divided -}}
{{- if and (kindIs "string" $v) (hasSuffix $unit $raw) -}}
{{- $v = divf (float64 (trimSuffix $unit $raw)) $div -}}
{{- end -}}
{{- end -}}
{{- if kindIs "string" $v -}}
{{- $v = float64 $raw -}}
{{- end -}}
{{- if ge (float64 $v) 9223372036854775808.0 -}}true{{- end -}}
{{- end }}

{{- /* "true" when a quantity's number is past float64's range. Sprig's float64 answers 0
       for it rather than failing (strconv reports +Inf with ErrRange, and the cast drops
       both), so `1e400` would read as zero and pass every check after it. The number
       reads as 0 for one other reason, an underflow (1e-400), which is a real positive
       quantity the operator rounds up rather than refuses; the two are told apart by the
       number's order of magnitude: its integer digits, or minus the zeros leading its
       fraction, plus its exponent. Call it after the quantity has passed the CRD's
       grammar. */ -}}
{{- define "kube-agents.quantityOverflowsFloat64" -}}
{{- $num := regexReplaceAll "([KMGTPE]i|[numkMGTPE])$" (include "kube-agents.normalizeQuantity" .) "" -}}
{{- $mantissa := regexReplaceAll "[eE].*$" $num "" -}}
{{- if and (regexMatch "[1-9]" $mantissa) (eq (float64 $num) 0.0) -}}
{{- $intDigits := regexReplaceAll "^0+" (regexReplaceAll "\\..*$" $mantissa "") "" -}}
{{- $magnitude := len $intDigits -}}
{{- if eq $magnitude 0 -}}
{{- $fraction := regexReplaceAll "^[^.]*\\.?" $mantissa "" -}}
{{- $magnitude = sub (len (regexReplaceAll "^0+" $fraction "")) (len $fraction) -}}
{{- end -}}
{{- $exponent := regexReplaceAll "^[^eE]*[eE]?" $num "" -}}
{{- $negative := hasPrefix "-" $exponent -}}
{{- $digits := regexReplaceAll "^0+" (trimPrefix "+" (trimPrefix "-" $exponent)) "" -}}
{{- /* An exponent past 18 digits does not fit the int64 below, and decides alone. */ -}}
{{- if gt (len $digits) 18 -}}
{{- if not $negative -}}true{{- end -}}
{{- else -}}
{{- $e := $digits | default "0" | int64 -}}
{{- if $negative -}}
{{- $e = sub 0 $e -}}
{{- end -}}
{{- if gt (add $magnitude $e) 0 -}}true{{- end -}}
{{- end -}}
{{- end -}}
{{- end }}

{{- /* A quantity's value as a float64, in millicores when "cpu" is true and bytes otherwise,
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
       quantity has passed the CRD's grammar. */ -}}
{{- define "kube-agents.quantityExact" -}}
{{- $raw := include "kube-agents.normalizeQuantity" .raw -}}
{{- $scale := ternary 1000.0 1.0 (eq .cpu true) -}}
{{- $scaled := dict "Ki" 1024.0 "Mi" 1048576.0 "Gi" 1073741824.0 "Ti" 1099511627776.0 "Pi" 1125899906842624.0 "Ei" 1152921504606846976.0 "k" 1000.0 "M" 1000000.0 "G" 1000000000.0 "T" 1000000000000.0 "P" 1000000000000000.0 "E" 1000000000000000000.0 -}}
{{- $divided := dict "m" 1000.0 "u" 1000000.0 "n" 1000000000.0 -}}
{{- $v := "" -}}
{{- range $unit, $mult := $scaled -}}
{{- if and (kindIs "string" $v) (hasSuffix $unit $raw) -}}
{{- $v = mulf (float64 (trimSuffix $unit $raw)) $mult $scale -}}
{{- end -}}
{{- end -}}
{{- range $unit, $div := $divided -}}
{{- if and (kindIs "string" $v) (hasSuffix $unit $raw) -}}
{{- $v = divf (mulf (float64 (trimSuffix $unit $raw)) $scale) $div -}}
{{- end -}}
{{- end -}}
{{- if kindIs "string" $v -}}
{{- $v = mulf (float64 $raw) $scale -}}
{{- end -}}
{{- /* +Inf is the only float64 greater than the largest finite one. */ -}}
{{- if gt (float64 $v) 1.7976931348623157e308 -}}
{{- fail (printf "%s is %s, which is not a representable quantity: its value with the suffix applied is past the range of a float64, which the chart would read as zero and so could not check against the operator's rules" .key $raw) -}}
{{- end -}}
{{- $v | toJson -}}
{{- end }}

{{/*
Count quotas (`pods`, `persistentvolumeclaims`) go through the same parser.

They are not plain integers on the wire. The API server round-trips every quota value
through resource.Quantity and writes back the canonical form, so a namespace created
with `pods: 1000` is read back as `pods: "1k"`. Sprig's `int64` is `cast.ToInt64`, which
answers 0 for a string it cannot parse rather than failing — so an earlier version read
that quota as `hard 0`, refused the release for a shortfall that did not exist, and
printed a patch lowering the namespace to 7 pods for whoever followed the instructions.
parseBytes already reads the decimal-SI suffixes this needs, and fails loudly on the rest.
*/}}
{{- define "kube-agents.parseCount" -}}
{{- include "kube-agents.parseBytes" . -}}
{{- end }}

{{/*
Format helpers for friendly error display and patch generation:
- CPU: converts millicores to e.g. "10000m" (or "10" if exact integer cores)
- Memory / Storage: converts bytes to Mi / Gi
scripts/generate_chart_footprint.py has the same two functions, so the numbers the
preflight prints and the numbers in footprint.yaml are written the same way.
*/}}
{{- define "kube-agents.formatCpu" -}}
{{- $m := int64 . -}}
{{- if and (gt $m 0) (eq (mod $m 1000) 0) -}}
{{- printf "%d" (div $m 1000) -}}
{{- else -}}
{{- printf "%dm" $m -}}
{{- end -}}
{{- end }}

{{- define "kube-agents.formatBytes" -}}
{{- $b := int64 . -}}
{{- if and (gt $b 0) (eq (mod $b 1073741824) 0) -}}
{{- printf "%dGi" (div $b 1073741824) -}}
{{- else if and (gt $b 0) (eq (mod $b 1048576) 0) -}}
{{- printf "%dMi" (div $b 1048576) -}}
{{- else -}}
{{- printf "%d" $b -}}
{{- end -}}
{{- end }}

{{/*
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
*/}}
{{- define "kube-agents.formatBytesCeil" -}}
{{- $b := int64 . -}}
{{- if and (gt $b 0) (eq (mod $b 1048576) 0) -}}
{{- include "kube-agents.formatBytes" $b -}}
{{- else if le $b 0 -}}
{{- printf "%d" $b -}}
{{- else -}}
{{- printf "%dMi" (div (add $b 1048575) 1048576) -}}
{{- end -}}
{{- end }}

{{- define "kube-agents.formatBytesApprox" -}}
{{- $b := int64 . -}}
{{- if and (gt $b 0) (eq (mod $b 1048576) 0) -}}
{{- include "kube-agents.formatBytes" $b -}}
{{- else if eq $b 0 -}}
0
{{- else -}}
{{- printf "~%dMi" (div $b 1048576) -}}
{{- end -}}
{{- end }}

{{/*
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
*/}}
{{- define "kube-agents.declaredQuantity" -}}
{{- $v := .value -}}
{{- if or (kindIs "invalid" $v) (eq (toString $v) "") -}}
{{- toString .fallback -}}
{{- else -}}
{{- toString $v -}}
{{- end -}}
{{- end }}

{{- define "kube-agents.workloadResources" -}}
{{- $res := (. | default dict).resources | default dict -}}
{{- $req := (index $res "requests") | default dict -}}
{{- $lim := (index $res "limits") | default dict -}}
{{- $cpuLim := include "kube-agents.declaredQuantity" (dict "value" (index $lim "cpu") "fallback" "0") -}}
{{- $memLim := include "kube-agents.declaredQuantity" (dict "value" (index $lim "memory") "fallback" "0") -}}
{{- $ephLim := include "kube-agents.declaredQuantity" (dict "value" (index $lim "ephemeral-storage") "fallback" "0") -}}
{{- $cpuReq := include "kube-agents.declaredQuantity" (dict "value" (index $req "cpu") "fallback" $cpuLim) -}}
{{- $memReq := include "kube-agents.declaredQuantity" (dict "value" (index $req "memory") "fallback" $memLim) -}}
{{- $ephReq := include "kube-agents.declaredQuantity" (dict "value" (index $req "ephemeral-storage") "fallback" $ephLim) -}}
{{- dict
      "cpuRequest" (include "kube-agents.parseCpuMillis" $cpuReq | int64)
      "cpuLimit" (include "kube-agents.parseCpuMillis" $cpuLim | int64)
      "memoryRequest" (include "kube-agents.parseBytes" $memReq | int64)
      "memoryLimit" (include "kube-agents.parseBytes" $memLim | int64)
      "ephemeralRequest" (include "kube-agents.parseBytes" $ephReq | int64)
      "ephemeralLimit" (include "kube-agents.parseBytes" $ephLim | int64)
   | toJson -}}
{{- end }}

{{/*
Replica count, where an explicit 0 means 0.

`replicas | default 1` reads a falsy 0 as absent and charges a full replica for a workload
scaled to zero. AvailabilitySpec.Replicas is +kubebuilder:validation:Minimum=0
(k8s-operator/api/v1alpha1/common_types.go), so 0 is a value a user can legitimately set,
and the chart's own replicaCount keys take one too. Only an absent value defaults to 1.
*/}}
{{- define "kube-agents.replicaCount" -}}
{{- if kindIs "invalid" . -}}
1
{{- else -}}
{{- int64 . -}}
{{- end -}}
{{- end }}

{{/*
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
*/}}
{{/*
The surge pods a rollout of one workload can add, from its maxSurge and its replicas
(#4876): an integer as written, or a percentage of the replicas rounded up, as the
Deployment controller rounds it, and never more than the replicas, since the controller
never scales the new ReplicaSet past the desired count. None for a workload scaled to zero.
A maxSurge that is neither a whole number nor a whole percentage counts as the replicas, the
most a rollout can add: the schema admits it, and validate.yml requires such a value to
render rather than be refused, so the count bounds it from above. Takes a dict with
"maxSurge" and "replicas".
*/}}
{{- define "kube-agents.surgePods" -}}
{{- $replicas := .replicas | int64 -}}
{{- $v := .maxSurge -}}
{{- $raw := "" -}}
{{- /* A Deployment's replicas are an int32, so a maxSurge of 11 or more digits, or a
       percentage of 1000% or more, already reaches past any replica count: it counts as the
       replicas outright, with no conversion that could overflow. Only smaller values are
       converted, which keeps every number well inside int64 and float64 (#4876's review:
       a 20-digit value wrapped through int64, and a 309-digit one read 0 through float64). */ -}}
{{- if or (kindIs "float64" $v) (kindIs "int64" $v) (kindIs "int" $v) -}}
  {{- /* A number past int64 doesn't survive the round trip, so it keeps its float spelling
         ("1e+20"), which isn't digits and counts as the replicas below. */ -}}
  {{- $raw = toString ($v | int64) -}}
  {{- if ne (float64 ($v | int64)) (float64 $v) -}}{{- $raw = toString $v -}}{{- end -}}
{{- else -}}
  {{- $raw = trim (toString $v) -}}
{{- end -}}
{{- $n := $replicas -}}
{{- if regexMatch "^[0-9]+%?$" $raw -}}
  {{- $digits := regexReplaceAll "^0+([0-9])" (trimSuffix "%" $raw) "${1}" -}}
  {{- if hasSuffix "%" $raw -}}
    {{- if lt (len $digits) 4 -}}
      {{- $n = include "kube-agents.clampInt64" (ceil (divf (mulf ($digits | float64) (float64 $replicas)) 100.0)) | int64 -}}
    {{- end -}}
  {{- else if lt (len $digits) 11 -}}
    {{- $n = $digits | int64 -}}
  {{- end -}}
{{- end -}}
{{- if le $replicas (int64 0) -}}0{{- else -}}{{- min $n $replicas -}}{{- end -}}
{{- end }}

{{- define "kube-agents.chartWorkloads" -}}
{{- $w := list -}}
{{- if .Values.operator.enabled -}}
  {{- $w = append $w (dict "name" "operator" "standing" true "values" .Values.operator "pods" (include "kube-agents.replicaCount" .Values.operator.replicaCount | int64) "surges" true "maxSurge" (include "kube-agents.rollingUpdateFenceposts" (dict "rollingUpdate" .Values.operator.rollingUpdate "defaultSurge" 1 "defaultUnavailable" 0 "scope" "operator.rollingUpdate") | fromYaml).maxSurge) -}}
{{- end -}}
{{- if .Values.litellm.enabled -}}
  {{- $w = append $w (dict "name" "litellm" "standing" true "values" .Values.litellm "pods" (include "kube-agents.replicaCount" .Values.litellm.replicaCount | int64) "surges" true "maxSurge" (include "kube-agents.rollingUpdateFenceposts" (dict "rollingUpdate" .Values.litellm.rollingUpdate "defaultSurge" 1 "defaultUnavailable" 1 "scope" "litellm.rollingUpdate") | fromYaml).maxSurge) -}}
{{- end -}}
{{- /* The shadow-mode replay proxy (litellm.replayShadow), rendered in templates/litellm.yaml
       beside LiteLLM and only with it. */ -}}
{{- $replayShadow := .Values.litellm.replayShadow | default dict -}}
{{- if and .Values.litellm.enabled $replayShadow.enabled -}}
  {{- $w = append $w (dict "name" "litellm-replay-shadow" "standing" true "values" $replayShadow "pods" (include "kube-agents.replicaCount" $replayShadow.replicaCount | int64) "surges" true "maxSurge" (include "kube-agents.rollingUpdateFenceposts" (dict "rollingUpdate" $replayShadow.rollingUpdate "defaultSurge" 1 "defaultUnavailable" 0 "scope" "litellm.replayShadow.rollingUpdate") | fromYaml).maxSurge) -}}
{{- end -}}
{{- if include "kube-agents.hindsightEnabled" . -}}
  {{- $w = append $w (dict "name" "hindsight-api" "standing" true "values" .Values.hindsight.api "pods" 1 "surges" true "maxSurge" (include "kube-agents.rollingUpdateFenceposts" (dict "rollingUpdate" .Values.hindsight.api.rollingUpdate "defaultSurge" 1 "defaultUnavailable" 0 "scope" "hindsight.api.rollingUpdate") | fromYaml).maxSurge) -}}
  {{- $w = append $w (dict "name" "hindsight-postgresql" "standing" true "values" .Values.hindsight.postgresql "pods" 1 "surges" false "maxSurge" 0) -}}
{{- end -}}
{{- if .Values.githubMinter.enabled -}}
  {{- $w = append $w (dict "name" "github-minter" "standing" true "values" .Values.githubMinter "pods" (include "kube-agents.replicaCount" .Values.githubMinter.replicaCount | int64) "surges" true "maxSurge" 1) -}}
{{- end -}}
{{- if .Values.webConsole.enabled -}}
  {{- /* templates/web-console.yaml renders exactly one replica; see the note there. Without
         webConsole.gateway it sets no strategy and rolls with Kubernetes' default maxSurge of
         25%; with webConsole.gateway set it rolls with Recreate and adds no surge pod. */ -}}
  {{- $w = append $w (dict "name" "web-console" "standing" true "values" .Values.webConsole "pods" 1 "surges" (not .Values.webConsole.gateway) "maxSurge" "25%") -}}
{{- end -}}
{{- if and .Values.platformAgent.enabled .Values.platformAgent.cleanupHook.enabled -}}
  {{- /* Pre-delete hook Job in templates/platform-agent-cr-cleanup.yaml: runs at helm uninstall
         while every release pod still exists, so quota admission needs headroom for it. */ -}}
  {{- $cleanupRes := dict "resources" (dict "requests" (dict "cpu" "50m" "memory" "64Mi" "ephemeral-storage" "1088Mi") "limits" (dict "cpu" "200m" "memory" "128Mi" "ephemeral-storage" "1088Mi")) -}}
  {{- $w = append $w (dict "name" "cleanup-hook" "standing" false "values" $cleanupRes "pods" 1 "surges" false "maxSurge" 0) -}}
{{- end -}}
{{- toJson $w -}}
{{- end }}

{{/*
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
*/}}
{{- define "kube-agents.chartQuotaPods" -}}
{{- $pods := 0 -}}
{{- $surges := 0 -}}
{{- range $w := include "kube-agents.chartWorkloads" . | fromJsonArray -}}
  {{- if $w.standing -}}
    {{- $n := $w.pods | int64 -}}
    {{- $pods = include "kube-agents.satAdd" (dict "a" $pods "b" $n) | int64 -}}
    {{- /* As many surge pods as its maxSurge allows; none at zero replicas. */ -}}
    {{- if $w.surges -}}
      {{- $surges = include "kube-agents.satAdd" (dict "a" $surges "b" (include "kube-agents.surgePods" (dict "maxSurge" $w.maxSurge "replicas" $n) | int64)) | int64 -}}
    {{- end -}}
  {{- end -}}
{{- end -}}
{{- include "kube-agents.satAdd" (dict "a" $pods "b" $surges) -}}
{{- end }}

{{/*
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
*/}}
{{/*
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
*/}}
{{- /* Shape, grammar and representability check for a container's resources override,
       shared by the credential proxy and the agent-api-auth sidecar. Both the quota
       preflight and the CR template call it, so a mistyped side key, an unsupported
       claims, a non-map side, an unknown resource name or a quantity the preflight
       arithmetic cannot represent (a value float64 reads as zero, a byte count over an
       int64, a CPU past the millicore range) fails the render naming the key, rather
       than being pruned silently or reaching the footprint math as garbage. Caller
       passes resources, prefix, container, pod and consumerClause: the clause the
       byte-overflow refusal ends on, naming who reads the limit as an int64 (the Downward
       API hands it to the broker and the event watcher; the kubelet enforces the shell's). */ -}}
{{- /* The CRD's quantity grammar, the sign already stripped, with the exponent
       narrowed to the integer form resource.ParseQuantity reads. parseCpuMillis,
       parseBytes and quantityExact read every form this admits. One definition
       for the two checks that gate those readers, kube-agents.containerResourcesCheck
       and kube-agents.operatorResourcesCheck, so they cannot admit different
       grammars. */ -}}
{{- define "kube-agents.quantityPattern" -}}
^(([0-9]+(\.[0-9]*)?)|(\.[0-9]+))(([KMGTPE]i)|[numkMGTPE]|([eE][-+]?[0-9]+))?$
{{- end }}

{{- /* kube-agents.quantityExponentCheck refuses a quantity whose exponent is below -18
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
       optionally shown (the value as written, for the message; raw when unset). */ -}}
{{- define "kube-agents.quantityExponentCheck" -}}
{{- $shown := .shown | default .raw -}}
{{- $exp := regexFind "[eE][-+]?[0-9]+$" .raw -}}
{{- if $exp -}}
{{- $digits := regexReplaceAll "^0+" (regexReplaceAll "^[eE][-+]?" $exp "") "" -}}
{{- if and (contains "-" $exp) (or (gt (len $digits) 2) (and $digits (gt (int $digits) 18))) -}}
{{- fail (printf "%s is %s, whose exponent is below -18: the operator decodes a quantity like this slowly or not at all, and no pod resource needs one. Write it with a unit suffix (m, n) instead" .key $shown) -}}
{{- end -}}
{{- if and (not (contains "-" $exp)) (not (regexMatch "[1-9]" (trimSuffix $exp .raw))) (or (gt (len $digits) 2) (and $digits (gt (int $digits) 18))) -}}
{{- fail (printf "%s is %s, a zero whose exponent is past 18: the operator decodes a quantity like this slowly or not at all. Write it as 0 instead" .key $shown) -}}
{{- end -}}
{{- end -}}
{{- end }}

{{- /* kube-agents.sessionResourcesCheck refuses a session-pod resources value the operator
       cannot read (#2371). The CRD's quantity pattern also admits a decimal exponent (1e.5),
       which the API server stores and resource.ParseQuantity then refuses on every decode of
       the PlatformAgent. A sign is allowed, since the resolver treats zero and negative as
       unset, and requests aren't compared with limits, since the resolver reconciles them.
       values.schema.json holds the names to cpu and memory. Renders nothing; call it before
       reading the values. Args: resources, prefix (the values path, for the message). */ -}}
{{- define "kube-agents.sessionResourcesCheck" -}}
{{- $prefix := .prefix -}}
{{- $quantityPattern := include "kube-agents.quantityPattern" . -}}
{{- range $side, $quantities := pick (.resources | default dict) "requests" "limits" -}}
{{- range $name, $quantity := $quantities | default dict -}}
{{- if not (or (kindIs "invalid" $quantity) (and (kindIs "string" $quantity) (eq $quantity ""))) -}}
{{- $raw := toString $quantity | trim -}}
{{- $abs := regexReplaceAll "^[-+]" $raw "" -}}
{{- if not (regexMatch $quantityPattern $abs) -}}
{{- fail (printf "%s.%s.%s is %q, which is not a Kubernetes quantity the operator can read (a number with an optional suffix: Ki, Mi, Gi, Ti, Pi, Ei, n, u, m, k, M, G, T, P, E, or an integer exponent such as e3)" $prefix $side $name $raw) -}}
{{- end -}}
{{- /* The magnitude bounds containerResourcesCheck holds a quantity to, on the value
       without its sign (the resolver reads a negative as unset, but the operator must
       still decode it): 15 significant digits, and nothing past int64 in bytes or in
       millicores, which a large exponent reaches and the CRD's pattern admits. */ -}}
{{- include "kube-agents.quantityExponentCheck" (dict "raw" $abs "shown" $raw "key" (printf "%s.%s.%s" $prefix $side $name)) -}}
{{- $significand := regexReplaceAll "([KMGTPE]i|[numkMGTPE])$" (regexReplaceAll "[eE][-+]?[0-9]+$" $abs "") "" -}}
{{- $significand = regexReplaceAll "0+$" (regexReplaceAll "^0+" (replace "." "" $significand) "") "" -}}
{{- if gt (len $significand) 15 -}}
{{- fail (printf "%s.%s.%s is %s, which has more than 15 significant digits, more than the chart compares exactly (the bound the CR's other resource overrides hold to); write it with a larger unit or fewer digits" $prefix $side $name $raw) -}}
{{- end -}}
{{- if include "kube-agents.quantityOverflowsFloat64" $abs -}}
{{- fail (printf "%s.%s.%s is %s, which is past the range the chart and the operator's int64 readers hold" $prefix $side $name $raw) -}}
{{- end -}}
{{- if and (ne $name "cpu") (include "kube-agents.bytesExceedInt64" $abs) -}}
{{- fail (printf "%s.%s.%s is %s, which exceeds the 9223372036854775807 bytes an int64 holds, the most the operator's readers take" $prefix $side $name $raw) -}}
{{- end -}}
{{- if eq $name "cpu" -}}
{{- $cores := include "kube-agents.quantityExact" (dict "raw" $abs "cpu" false "key" (printf "%s.%s.%s" $prefix $side $name)) | float64 -}}
{{- if ge (mulf $cores 1000.0) 9223372036854775808.0 -}}
{{- fail (printf "%s.%s.%s is %s, whose millicore value exceeds the 9223372036854775807 an int64 holds, the most the scheduler represents" $prefix $side $name $raw) -}}
{{- end -}}
{{- end -}}
{{- end -}}
{{- end -}}
{{- end -}}
{{- end -}}

{{- define "kube-agents.containerResourcesCheck" -}}
{{- $resources := .resources | default dict -}}
{{- $prefix := .prefix -}}
{{- $container := .container -}}
{{- $pod := .pod -}}
{{- $consumerClause := .consumerClause -}}
{{- $unknown := keys (omit $resources "limits" "requests" "claims") | sortAlpha -}}
{{- if $unknown -}}
{{- fail (printf "%s carries %s, which the PlatformAgent CRD does not declare; the accepted keys are requests, limits and claims. The API server would prune it, and the override would be lost silently" $prefix (join ", " $unknown)) -}}
{{- end -}}
{{- if index $resources "claims" -}}
{{- fail (printf "%s.claims is not supported -- the %s declares no resourceClaims, so the operator refuses the key. Remove it." $prefix $pod) -}}
{{- end -}}
{{- $names := list "cpu" "memory" "ephemeral-storage" -}}
{{- $quantityPattern := include "kube-agents.quantityPattern" . -}}
{{- range $side := list "limits" "requests" -}}
{{- $quantities := index $resources $side -}}
{{- /* `--set ...limits=2Gi` hands range a string, which it cannot walk, and a list
       gives it integer names; either is a shape the CRD refuses. */ -}}
{{- if not (or (empty $quantities) (kindIs "map" $quantities)) -}}
{{- fail (printf "%s.%s is %v, which is not a map of resource name to quantity, for example `limits: {memory: 2Gi}`" $prefix $side $quantities) -}}
{{- end -}}
{{- range $name, $quantity := $quantities | default dict -}}
{{- if not (or (kindIs "invalid" $quantity) (and (kindIs "string" $quantity) (eq $quantity ""))) -}}
{{- $raw := toString $quantity | trim -}}
{{- if not (has $name $names) -}}
{{- fail (printf "%s.%s.%s: the %s container declares cpu, memory and ephemeral-storage only, and the operator refuses any other resource name" $prefix $side $name $container) -}}
{{- end -}}
{{- if hasPrefix "-" $raw -}}
{{- fail (printf "%s.%s.%s is %s; a quantity must not be negative, and the operator refuses it" $prefix $side $name $raw) -}}
{{- end -}}
{{- if not (regexMatch $quantityPattern (trimPrefix "+" $raw)) -}}
{{- fail (printf "%s.%s.%s is %q, which is not a Kubernetes quantity the operator can read (a number with an optional suffix: Ki, Mi, Gi, Ti, Pi, Ei, n, u, m, k, M, G, T, P, E, or an integer exponent such as e3)" $prefix $side $name $raw) -}}
{{- end -}}
{{- include "kube-agents.quantityExponentCheck" (dict "raw" (trimPrefix "+" $raw) "shown" $raw "key" (printf "%s.%s.%s" $prefix $side $name)) -}}
{{- /* float64 holds 15 significant decimal digits exactly; a 16th lets two quantities
       within one part in 10^16 of each other, or of a bound, read as equal, and the
       render would pass what the operator's exact comparison refuses. Counted on the
       mantissa: sign, exponent, suffix and dot stripped, then leading and trailing
       zeros. */ -}}
{{- $significand := regexReplaceAll "([KMGTPE]i|[numkMGTPE])$" (regexReplaceAll "[eE][-+]?[0-9]+$" (trimPrefix "+" $raw) "") "" -}}
{{- $significand = regexReplaceAll "0+$" (regexReplaceAll "^0+" (replace "." "" $significand) "") "" -}}
{{- if gt (len $significand) 15 -}}
{{- fail (printf "%s.%s.%s is %s, which has more than 15 significant digits: the chart compares quantities as float64, which holds 15 exactly, so it cannot check this one against the operator's rules. Write it with a larger unit or fewer digits" $prefix $side $name $raw) -}}
{{- end -}}
{{- if include "kube-agents.quantityOverflowsFloat64" $raw -}}
{{- if eq $name "cpu" -}}
{{- fail (printf "%s.%s.%s is %s, which is not a representable quantity: it is past the range of a float64, which the chart would read as zero, and its millicore value exceeds the 9223372036854775807 an int64 holds, so the operator refuses it" $prefix $side $name $raw) -}}
{{- else -}}
{{- fail (printf "%s.%s.%s is %s, which is not a representable byte count: it exceeds the 9223372036854775807 bytes an int64 holds, %s, and the operator refuses it" $prefix $side $name $raw $consumerClause) -}}
{{- end -}}
{{- end -}}
{{- if and (ne $name "cpu") (include "kube-agents.bytesExceedInt64" $raw) -}}
{{- fail (printf "%s.%s.%s is %s, which is not a representable byte count: it exceeds the 9223372036854775807 bytes an int64 holds, %s, and the operator refuses it" $prefix $side $name $raw $consumerClause) -}}
{{- end -}}
{{- /* The operator reads a CPU quantity in millicores (MilliValue), which wraps past
       2^63; it refuses one there, so the render does too. A suffix that carries a
       finite number past float64's range (a 1 and 306 zeros, then k) fails inside
       quantityExact, naming the key. */ -}}
{{- if eq $name "cpu" -}}
{{- $cores := include "kube-agents.quantityExact" (dict "raw" $raw "cpu" false "key" (printf "%s.%s.%s" $prefix $side $name)) | float64 -}}
{{- if ge (mulf $cores 1000.0) 9223372036854775808.0 -}}
{{- fail (printf "%s.%s.%s is %s, which is not a CPU count the scheduler can represent in millicores: its millicore value exceeds the 9223372036854775807 an int64 holds, and the operator refuses it" $prefix $side $name $raw) -}}
{{- end -}}
{{- end -}}
{{- end -}}
{{- end -}}
{{- end -}}
{{- end }}

{{- define "kube-agents.credentialProxyResourcesCheck" -}}
{{- include "kube-agents.containerResourcesCheck" (dict "resources" . "prefix" "platformAgent.deployment.credentialProxy.resources" "container" "credential-proxy" "pod" "credential-proxy pod" "consumerClause" "which is what the Downward API hands the broker") -}}
{{- end }}

{{/*
The credential proxy's footprint entry with platformAgent.deployment.credentialProxy.resources
merged over it, per key, as resolveCredentialProxyResources does in the operator
(k8s-operator/internal/controller/credential_proxy_manifests.go): a key the override
carries replaces that number, a key it omits keeps footprint.yaml's -- with the exceptions below. The first
follows the API server rather than the operator. The operator renders a CPU and a
memory request explicitly, so an override that raises only the limit leaves the request where
the operator put it. It renders no ephemeral-storage request at all: the 8Gi request in
footprint.yaml is the API server defaulting an absent request to the limit
(scripts/generate_chart_footprint.py models the same rule), and that defaulting follows the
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
*/}}
{{- define "kube-agents.credentialProxyFootprint" -}}
{{- include "kube-agents.credentialProxyResourcesCheck" .override -}}
{{- if include "kube-agents.credentialProxyOverrideRefused" . -}}
{{- include "kube-agents.overriddenPodFootprint" (dict "workload" .workload "override" dict "autopilot" .autopilot "tier" .tier) -}}
{{- else -}}
{{- include "kube-agents.overriddenPodFootprint" . -}}
{{- end -}}
{{- end }}

{{- /* Whether the operator would refuse the proxy override against the row the preflight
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
       answers "true" or "". */ -}}
{{- define "kube-agents.credentialProxyOverrideRefused" -}}
{{- $workload := .workload | default dict -}}
{{- $override := .override | default dict -}}
{{- $req := (index $override "requests") | default dict -}}
{{- $lim := (index $override "limits") | default dict -}}
{{- $prefix := "platformAgent.deployment.credentialProxy.resources" -}}
{{- $refused := false -}}
{{- range $name, $isCpu := (dict "cpu" true "memory" false) -}}
{{- $defReq := ternary (printf "%dm" ($workload.cpuMillisRequest | default 0 | int64)) (printf "%d" ($workload.memoryBytesRequest | default 0 | int64)) $isCpu -}}
{{- $defLim := ternary (printf "%dm" ($workload.cpuMillisLimit | default 0 | int64)) (printf "%d" ($workload.memoryBytesLimit | default 0 | int64)) $isCpu -}}
{{- $setReq := include "kube-agents.declaredQuantity" (dict "value" (index $req $name) "fallback" "") -}}
{{- $reqRaw := include "kube-agents.declaredQuantity" (dict "value" (index $req $name) "fallback" $defReq) -}}
{{- $limRaw := include "kube-agents.declaredQuantity" (dict "value" (index $lim $name) "fallback" $defLim) -}}
{{- $xReq := include "kube-agents.quantityExact" (dict "raw" $reqRaw "cpu" $isCpu "key" (printf "%s.requests.%s" $prefix $name)) | float64 -}}
{{- $xLim := include "kube-agents.quantityExact" (dict "raw" $limRaw "cpu" $isCpu "key" (printf "%s.limits.%s" $prefix $name)) | float64 -}}
{{- if and (not $setReq) (gt $xLim 0.0) (lt $xLim $xReq) -}}{{- $xReq = $xLim -}}{{- end -}}
{{- if or (eq $xLim 0.0) (gt $xReq $xLim) -}}{{- $refused = true -}}{{- end -}}
{{- end -}}
{{- $ephLimRaw := include "kube-agents.declaredQuantity" (dict "value" (index $lim "ephemeral-storage") "fallback" (printf "%d" ($workload.ephemeralStorageBytesLimit | default 0 | int64))) -}}
{{- $ephReqRaw := include "kube-agents.declaredQuantity" (dict "value" (index $req "ephemeral-storage") "fallback" "") -}}
{{- $xEphLim := include "kube-agents.quantityExact" (dict "raw" $ephLimRaw "cpu" false "key" (printf "%s.limits.ephemeral-storage" $prefix)) | float64 -}}
{{- if eq $xEphLim 0.0 -}}{{- $refused = true -}}{{- end -}}
{{- if $ephReqRaw -}}
{{- $xEphReq := include "kube-agents.quantityExact" (dict "raw" $ephReqRaw "cpu" false "key" (printf "%s.requests.ephemeral-storage" $prefix)) | float64 -}}
{{- if gt $xEphReq $xEphLim -}}{{- $refused = true -}}{{- end -}}
{{- end -}}
{{- if $refused -}}true{{- end -}}
{{- end }}

{{/*
The shell sandbox's footprint entry with platformAgent.harness.experimental.shellSandbox.resources
merged over it, per key, as resolveShellSandboxResources does in the operator
(k8s-operator/internal/controller/shell_sandbox_manifests.go). The same accounting as
the credential proxy's, including the ephemeral-storage rule: the shell declares no
ephemeral-storage at all (footprint.yaml carries 0 on both sides), so an override of
limits.ephemeral-storage alone is a request of that size too, by the API server's
defaulting. Takes (dict "workload" <footprint entry> "override" <resources block>) and
returns the entry's six numbers and pod count as JSON.
*/}}
{{- define "kube-agents.shellSandboxFootprint" -}}
{{- include "kube-agents.shellSandboxResourcesCheck" .override -}}
{{- if include "kube-agents.shellSandboxOverrideRefused" . -}}
{{- include "kube-agents.overriddenPodFootprint" (dict "workload" .workload "override" dict) -}}
{{- else -}}
{{- include "kube-agents.overriddenPodFootprint" . -}}
{{- end -}}
{{- end }}

{{- /* Whether the operator would refuse the shell override on a rule the shape check leaves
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
       <resources block>) and answers "true" or "". */ -}}
{{- define "kube-agents.shellSandboxOverrideRefused" -}}
{{- $workload := .workload | default dict -}}
{{- $override := .override | default dict -}}
{{- $req := (index $override "requests") | default dict -}}
{{- $lim := (index $override "limits") | default dict -}}
{{- $prefix := "platformAgent.harness.experimental.shellSandbox.resources" -}}
{{- $refused := false -}}
{{- range $name, $isCpu := (dict "cpu" true "memory" false) -}}
{{- $defReq := ternary (printf "%dm" ($workload.cpuMillisRequest | default 0 | int64)) (printf "%d" ($workload.memoryBytesRequest | default 0 | int64)) $isCpu -}}
{{- $defLim := ternary (printf "%dm" ($workload.cpuMillisLimit | default 0 | int64)) (printf "%d" ($workload.memoryBytesLimit | default 0 | int64)) $isCpu -}}
{{- $reqRaw := include "kube-agents.declaredQuantity" (dict "value" (index $req $name) "fallback" $defReq) -}}
{{- $limRaw := include "kube-agents.declaredQuantity" (dict "value" (index $lim $name) "fallback" $defLim) -}}
{{- $xReq := include "kube-agents.quantityExact" (dict "raw" $reqRaw "cpu" $isCpu "key" (printf "%s.requests.%s" $prefix $name)) | float64 -}}
{{- $xLim := include "kube-agents.quantityExact" (dict "raw" $limRaw "cpu" $isCpu "key" (printf "%s.limits.%s" $prefix $name)) | float64 -}}
{{- if or (eq $xLim 0.0) (gt $xReq $xLim) -}}{{- $refused = true -}}{{- end -}}
{{- end -}}
{{- $ephLimRaw := include "kube-agents.declaredQuantity" (dict "value" (index $lim "ephemeral-storage") "fallback" "") -}}
{{- $ephReqRaw := include "kube-agents.declaredQuantity" (dict "value" (index $req "ephemeral-storage") "fallback" "") -}}
{{- if $ephLimRaw -}}
{{- $xEphLim := include "kube-agents.quantityExact" (dict "raw" $ephLimRaw "cpu" false "key" (printf "%s.limits.ephemeral-storage" $prefix)) | float64 -}}
{{- if eq $xEphLim 0.0 -}}{{- $refused = true -}}{{- end -}}
{{- if $ephReqRaw -}}
{{- $xEphReq := include "kube-agents.quantityExact" (dict "raw" $ephReqRaw "cpu" false "key" (printf "%s.requests.ephemeral-storage" $prefix)) | float64 -}}
{{- if gt $xEphReq $xEphLim -}}{{- $refused = true -}}{{- end -}}
{{- end -}}
{{- end -}}
{{- if $refused -}}true{{- end -}}
{{- end }}

{{- /* The arithmetic behind the two footprint helpers above: a footprint entry with a
       per-key resources override merged over it, the ephemeral-storage request following
       an override of the limit unless set explicitly. The caller has run the container's
       shape check on the override first, so every quantity here parses. */ -}}
{{- define "kube-agents.overriddenPodFootprint" -}}
{{- $workload := .workload | default dict -}}
{{- $override := .override | default dict -}}
{{- $req := (index $override "requests") | default dict -}}
{{- $lim := (index $override "limits") | default dict -}}
{{- $cpuReq := $workload.cpuMillisRequest | default 0 | int64 -}}
{{- $cpuLim := $workload.cpuMillisLimit | default 0 | int64 -}}
{{- $memReq := $workload.memoryBytesRequest | default 0 | int64 -}}
{{- /* On Autopilot the operator's default requests are the Autopilot pair, not the
       Standard pair footprint.yaml was summed from. */ -}}
{{- if .autopilot -}}
{{- $autopilotRow := include "kube-agents.sizingTierOverlay" (dict "defaults" (include "kube-agents.credentialProxyDefaults" . | fromJson) "tier" (.tier | default "small") "container" "credentialProxy") | fromJson -}}
{{- $autopilotRequests := $autopilotRow.autopilotRequests -}}
{{- $cpuReq = include "kube-agents.parseCpuMillis" $autopilotRequests.cpu | int64 -}}
{{- $memReq = include "kube-agents.parseBytes" $autopilotRequests.memory | int64 -}}
{{- end -}}
{{- $memLim := $workload.memoryBytesLimit | default 0 | int64 -}}
{{- $ephReq := $workload.ephemeralStorageBytesRequest | default 0 | int64 -}}
{{- $ephLim := $workload.ephemeralStorageBytesLimit | default 0 | int64 -}}
{{- /* declaredQuantity with an empty fallback answers "" for an absent or null key, which
       `with` skips, so `memory: null` keeps the default as it does on the CR. */ -}}
{{- with include "kube-agents.declaredQuantity" (dict "value" (index $req "cpu") "fallback" "") -}}
{{- $cpuReq = include "kube-agents.parseCpuMillis" . | int64 -}}
{{- end -}}
{{- with include "kube-agents.declaredQuantity" (dict "value" (index $lim "cpu") "fallback" "") -}}
{{- $cpuLim = include "kube-agents.parseCpuMillis" . | int64 -}}
{{- end -}}
{{- with include "kube-agents.declaredQuantity" (dict "value" (index $req "memory") "fallback" "") -}}
{{- $memReq = include "kube-agents.parseBytes" . | int64 -}}
{{- end -}}
{{- with include "kube-agents.declaredQuantity" (dict "value" (index $lim "memory") "fallback" "") -}}
{{- $memLim = include "kube-agents.parseBytes" . | int64 -}}
{{- end -}}
{{- with include "kube-agents.declaredQuantity" (dict "value" (index $lim "ephemeral-storage") "fallback" "") -}}
{{- $ephLim = include "kube-agents.parseBytes" . | int64 -}}
{{- /* No operator-rendered request to keep: the API server sets it to this limit. */ -}}
{{- $ephReq = $ephLim -}}
{{- end -}}
{{- with include "kube-agents.declaredQuantity" (dict "value" (index $req "ephemeral-storage") "fallback" "") -}}
{{- $ephReq = include "kube-agents.parseBytes" . | int64 -}}
{{- end -}}
{{- /* A cpu or memory limit set without its request, below the default request, takes the
       request down with it, as resolveCredentialProxyResources does in the operator. */ -}}
{{- if and (include "kube-agents.declaredQuantity" (dict "value" (index $lim "cpu") "fallback" "")) (not (include "kube-agents.declaredQuantity" (dict "value" (index $req "cpu") "fallback" ""))) (gt $cpuLim 0) (lt $cpuLim $cpuReq) -}}
{{- $cpuReq = $cpuLim -}}
{{- end -}}
{{- if and (include "kube-agents.declaredQuantity" (dict "value" (index $lim "memory") "fallback" "")) (not (include "kube-agents.declaredQuantity" (dict "value" (index $req "memory") "fallback" ""))) (gt $memLim 0) (lt $memLim $memReq) -}}
{{- $memReq = $memLim -}}
{{- end -}}
{{- /* On Autopilot a CPU request the override does not set stays at or under one CPU per
       GiB of the memory request, the band's floor, as the operator holds it. */ -}}
{{- if and .autopilot (not (include "kube-agents.declaredQuantity" (dict "value" (index $req "cpu") "fallback" ""))) -}}
{{- /* floor(bytes x 1000 / 2^30), split so the product cannot overflow. */ -}}
{{- $bandMilli := add (mul (div $memReq 1073741824) 1000) (div (mul (mod $memReq 1073741824) 1000) 1073741824) | int64 -}}
{{- /* Rounded down to a multiple of 250m, 250m at least: Autopilot rounds a CPU request up
       to one, as the operator holds it. */ -}}
{{- $bandMilli = max (mul (div $bandMilli 250) 250) 250 | int64 -}}
{{- if gt $cpuReq $bandMilli -}}
{{- $cpuReq = $bandMilli -}}
{{- end -}}
{{- end -}}
{{- dict
      "cpuMillisRequest" $cpuReq "cpuMillisLimit" $cpuLim
      "memoryBytesRequest" $memReq "memoryBytesLimit" $memLim
      "ephemeralStorageBytesRequest" $ephReq "ephemeralStorageBytesLimit" $ephLim
      "pods" ($workload.pods | default 1 | int64)
   | toJson -}}
{{- end }}

{{/*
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
The defaults carry no ephemeral-storage request because the operator renders none.
autopilotRequests are the requests on GKE Autopilot (credentialProxyAutopilotCPURequest and
credentialProxyAutopilotMemoryRequest), where the limits are clamped to the requests and only
the request buys CPU; the quota preflight counts them where kube-agents.gkeAutopilot holds.
*/}}
{{- /*
kube-agents.credentialProxyExecReplicas is
platformAgent.deployment.credentialProxy.exec.replicas, 0 when unset: the exec
tier's replica count, which gates the tier's scrape objects and its quota term.
*/}}
{{- define "kube-agents.credentialProxyExecReplicas" -}}
{{- dig "exec" "replicas" 0 (.Values.platformAgent.deployment.credentialProxy | default dict) | int -}}
{{- end -}}

{{- define "kube-agents.credentialProxyDefaults" -}}
{{- dict
      "requests" (dict "cpu" "500m" "memory" "1Gi")
      "autopilotRequests" (dict "cpu" "2" "memory" "2Gi")
      "limits" (dict "cpu" "2" "memory" "2Gi" "ephemeral-storage" "8Gi")
   | toJson -}}
{{- end }}

{{- /* The sizing tier the chart counts the three sized containers at:
       platformAgent.deployment.sizingProfile when it names medium or fleet, and
       small for small, an unset value and auto. auto starts at the operator's
       defaults at install time and is promoted by the operator later, behind its
       own ResourceQuota check, so the small row is what the install admits. */ -}}
{{- define "kube-agents.sizingTier" -}}
{{- $profile := ((.Values.platformAgent.deployment | default dict).sizingProfile) | default "" -}}
{{- if or (eq $profile "medium") (eq $profile "fleet") -}}{{ $profile }}{{- else -}}small{{- end -}}
{{- end }}

{{- /* The medium and fleet rows for the three sized containers: for each, the keys
       the row changes from the small row (the defaults above and in footprint.yaml).
       Copies of the credentialProxyMedium*, credentialProxyFleet*,
       agentAPIAuthMediumMemoryLimit, agentAPIAuthFleetMemoryLimit and
       shellSandboxFleetMemoryLimit constants in
       k8s-operator/internal/controller/sizing_profile.go;
       tests/test_sizing_profile_parity.py holds them equal. autopilotRequests are
       the proxy's requests on GKE Autopilot, as in credentialProxyDefaults. */ -}}
{{- define "kube-agents.sizingTierRows" -}}
{{- dict
      "medium" (dict
        "credentialProxy" (dict
          "requests" (dict "cpu" "1" "memory" "4Gi")
          "autopilotRequests" (dict "cpu" "2" "memory" "4Gi")
          "limits" (dict "cpu" "2" "memory" "4Gi"))
        "agentAPIAuth" (dict "limits" (dict "memory" "4Gi"))
        "shellSandbox" (dict))
      "fleet" (dict
        "credentialProxy" (dict
          "requests" (dict "cpu" "4" "memory" "8Gi")
          "autopilotRequests" (dict "cpu" "4" "memory" "8Gi")
          "limits" (dict "cpu" "8" "memory" "8Gi" "ephemeral-storage" "8Gi"))
        "agentAPIAuth" (dict "limits" (dict "memory" "8Gi"))
        "shellSandbox" (dict "limits" (dict "memory" "4Gi")))
   | toJson -}}
{{- end }}

{{- /* A container's defaults with its tier row laid over them, per side and key, as
       resolve*Resources in the operator starts from the row before the override.
       Takes (dict "defaults" <defaults dict> "tier" <small|medium|fleet> "container"
       <credentialProxy|agentAPIAuth|shellSandbox>) and returns the merged dict as JSON. */ -}}
{{- define "kube-agents.sizingTierOverlay" -}}
{{- $merged := dict -}}
{{- range $side, $set := (.defaults | default dict) -}}
{{- $_ := set $merged $side (deepCopy $set) -}}
{{- end -}}
{{- $rows := include "kube-agents.sizingTierRows" . | fromJson -}}
{{- $row := (index $rows (.tier | default "small")) | default dict -}}
{{- range $side, $set := ((index $row .container) | default dict) -}}
{{- if not (hasKey $merged $side) -}}{{- $_ := set $merged $side (dict) -}}{{- end -}}
{{- range $name, $raw := $set -}}
{{- $_ := set (index $merged $side) $name $raw -}}
{{- end -}}
{{- end -}}
{{- $merged | toJson -}}
{{- end }}

{{- /* The credential-proxy and agent-api-auth rows for the release's sizing tier:
       credentialProxyDefaults and agentAPIAuthDefaults with the tier laid over them.
       The CR template merges the proxy override over the first, as the operator does,
       so an override valid on the chosen row is not refused against the small one;
       the quota preflight merges both overrides over their rows. */ -}}
{{- define "kube-agents.credentialProxyRow" -}}
{{- include "kube-agents.sizingTierOverlay" (dict "defaults" (include "kube-agents.credentialProxyDefaults" . | fromJson) "tier" (include "kube-agents.sizingTier" .) "container" "credentialProxy") -}}
{{- end }}

{{- define "kube-agents.agentAPIAuthRow" -}}
{{- include "kube-agents.sizingTierOverlay" (dict "defaults" (include "kube-agents.agentAPIAuthDefaults" . | fromJson) "tier" (include "kube-agents.sizingTier" .) "container" "agentAPIAuth") -}}
{{- end }}

{{- /* The row the CR template reads a request-only proxy override against when it
       checks the request against a limit the override does not set: the profile's
       row, and under auto the fleet row, the highest the active tier reaches.
       The chart cannot read the active tier (status.effectiveSizingTier), so under auto
       the template refuses only a request no row's limit admits, and leaves the row
       the install runs to the webhook and the reconciler, which read the active tier. */ -}}
{{- define "kube-agents.credentialProxyCeilingRow" -}}
{{- $profile := ((.Values.platformAgent.deployment | default dict).sizingProfile) | default "" -}}
{{- $tier := include "kube-agents.sizingTier" . -}}
{{- if eq $profile "auto" -}}{{- $tier = "fleet" -}}{{- end -}}
{{- include "kube-agents.sizingTierOverlay" (dict "defaults" (include "kube-agents.credentialProxyDefaults" . | fromJson) "tier" $tier "container" "credentialProxy") -}}
{{- end }}

{{- /* A footprint entry at a sizing tier: the entry's six numbers with the tier row's
       requests and limits written over them, parsed as the footprint records them, so the
       override helpers merge over the row the operator renders. An ephemeral-storage
       limit in a row sets the request too (the API server defaults it so). Takes
       (dict "workload" <footprint entry> "tier" <name> "container" <key>) and returns the
       entry as JSON. The small tier returns the entry unchanged. */ -}}
{{- define "kube-agents.sizingTierFootprintEntry" -}}
{{- $workload := deepCopy (.workload | default dict) -}}
{{- $rows := include "kube-agents.sizingTierRows" . | fromJson -}}
{{- $row := (index $rows (.tier | default "small")) | default dict -}}
{{- $figures := (index $row .container) | default dict -}}
{{- $requests := (index $figures "requests") | default dict -}}
{{- $limits := (index $figures "limits") | default dict -}}
{{- with index $requests "cpu" -}}{{- $_ := set $workload "cpuMillisRequest" (include "kube-agents.parseCpuMillis" . | int64) -}}{{- end -}}
{{- with index $requests "memory" -}}{{- $_ := set $workload "memoryBytesRequest" (include "kube-agents.parseBytes" . | int64) -}}{{- end -}}
{{- with index $limits "cpu" -}}{{- $_ := set $workload "cpuMillisLimit" (include "kube-agents.parseCpuMillis" . | int64) -}}{{- end -}}
{{- with index $limits "memory" -}}{{- $_ := set $workload "memoryBytesLimit" (include "kube-agents.parseBytes" . | int64) -}}{{- end -}}
{{- with index $limits "ephemeral-storage" -}}
{{- $eph := include "kube-agents.parseBytes" . | int64 -}}
{{- $_ := set $workload "ephemeralStorageBytesLimit" $eph -}}
{{- $_ := set $workload "ephemeralStorageBytesRequest" $eph -}}
{{- end -}}
{{- $workload | toJson -}}
{{- end }}

{{/*
Whether the cluster is GKE Autopilot: it serves auto.gke.io's AllowlistedWorkload, the
resource the operator's isGKEAutopilot probes, at any served version, as the operator
accepts it. helm template without --api-versions sees no cluster and answers no, which
only the quota preflight (a live cluster) reads anyway.
*/}}
{{- define "kube-agents.gkeAutopilot" -}}
{{- $autopilot := false -}}
{{- range .Capabilities.APIVersions -}}
{{- if and (hasPrefix "auto.gke.io/" .) (hasSuffix "/AllowlistedWorkload" .) -}}
{{- $autopilot = true -}}
{{- end -}}
{{- end -}}
{{- if $autopilot -}}
true
{{- end -}}
{{- end }}

{{- /* The agent-api-auth sidecar's defaults, the agentAPIAuth* constants in
       k8s-operator/internal/controller/platformagent_manifests.go. Declared once so
       the footprint delta reads them here rather than as scattered literals;
       tests/test_agent_api_auth_sizing_parity.py holds this equal to the operator. */ -}}
{{- define "kube-agents.agentAPIAuthDefaults" -}}
{{- dict
      "requests" (dict "cpu" "150m" "memory" "384Mi")
      "limits" (dict "cpu" "1" "memory" "2Gi" "ephemeral-storage" "2Gi")
   | toJson -}}
{{- end }}

{{- define "kube-agents.agentAPIAuthResourcesCheck" -}}
{{- include "kube-agents.containerResourcesCheck" (dict "resources" . "prefix" "platformAgent.deployment.agentAPIAuth.resources" "container" "agent-api-auth" "pod" "gateway pod" "consumerClause" "which is what the Downward API hands the event watcher") -}}
{{- end }}

{{- define "kube-agents.shellSandboxResourcesCheck" -}}
{{- include "kube-agents.containerResourcesCheck" (dict "resources" . "prefix" "platformAgent.harness.experimental.shellSandbox.resources" "container" "shell" "pod" "shell sandbox pod" "consumerClause" "which is what the kubelet enforces the shell's memory limit in") -}}
{{- end }}

{{/*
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
*/}}
{{- define "kube-agents.resourcesOverrideQuantities" -}}
{{- $resources := . | default dict -}}
{{- $out := dict -}}
{{- range $side := list "limits" "requests" -}}
{{- $set := dict -}}
{{- range $name, $quantity := (index $resources $side) | default dict -}}
{{- if not (or (kindIs "invalid" $quantity) (and (kindIs "string" $quantity) (eq $quantity ""))) -}}
{{- $_ := set $set $name (toString $quantity | trim) -}}
{{- end -}}
{{- end -}}
{{- if $set -}}
{{- $_ := set $out $side $set -}}
{{- end -}}
{{- end -}}
{{- $out | toJson -}}
{{- end }}

{{/*
The YAML body of a resources block from the dict kube-agents.resourcesOverrideQuantities
returns: sides and names sorted so the CR reads the same on every render, each quantity
quoted. The caller indents it under its `resources:` key with nindent. Takes the dict.
*/}}
{{- define "kube-agents.resourcesOverrideBlock" -}}
{{- $quantities := . -}}
{{- $lines := list -}}
{{- range $side := keys $quantities | sortAlpha -}}
{{- $lines = append $lines (printf "%s:" $side) -}}
{{- $set := index $quantities $side -}}
{{- range $name := keys $set | sortAlpha -}}
{{- $lines = append $lines (printf "  %s: %s" $name (index $set $name | quote)) -}}
{{- end -}}
{{- end -}}
{{- join "\n" $lines -}}
{{- end }}

{{/*
The proxy variables of platformAgent.proxy as env entries, for a container the
chart renders; nothing when no proxy is set. NO_PROXY holds the defaults the
operator sets on its own pods (proxyEnv in
k8s-operator/internal/controller/platformagent_proxy.go; tests/test_chart_proxy.py
holds the two lists equal), then extraNoProxy, then platformAgent.proxy.noProxy.
Takes (dict "root" $ "extraNoProxy" <list of hosts>).
*/}}
{{- define "kube-agents.proxyVariables" -}}
{{- $proxy := .root.Values.platformAgent.proxy | default dict -}}
{{- if or $proxy.httpProxy $proxy.httpsProxy -}}
{{- $noProxy := list "localhost" "127.0.0.1" "::1" ".svc" ".cluster.local" "metadata.google.internal" "169.254.169.254" "169.254.169.252" "$(KUBERNETES_SERVICE_HOST)" -}}
{{- range concat (.extraNoProxy | default list) ($proxy.noProxy | default list) -}}
{{- if not (has . $noProxy) -}}
{{- $noProxy = append $noProxy . -}}
{{- end -}}
{{- end -}}
{{- with $proxy.httpProxy }}
- name: HTTP_PROXY
  value: {{ . | quote }}
- name: http_proxy
  value: {{ . | quote }}
{{- end }}
{{- with $proxy.httpsProxy }}
- name: HTTPS_PROXY
  value: {{ . | quote }}
- name: https_proxy
  value: {{ . | quote }}
{{- end }}
- name: NO_PROXY
  value: {{ join "," $noProxy | quote }}
- name: no_proxy
  value: {{ join "," $noProxy | quote }}
{{- end -}}
{{- end }}

{{/*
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
*/}}
{{- define "kube-agents.litellmProxyEnv" -}}
{{- $proxy := .Values.platformAgent.proxy | default dict -}}
{{- if or $proxy.httpProxy $proxy.httpsProxy -}}
{{- if and .Values.litellm.networkPolicy (not (and .Values.platformAgent.enabled .Values.operator.enabled)) -}}
{{- fail "platformAgent.proxy is set, but the operator-managed litellm-policy is off (platformAgent.enabled or operator.enabled is false): the chart's static litellm-policy takes no rule for the proxy, so LiteLLM may not reach it. Enable both, set litellm.networkPolicy=false, or unset platformAgent.proxy." -}}
{{- end -}}
{{- $extra := list -}}
{{- $apiBase := "" -}}
{{- if eq (.Values.litellm.modelProvider | default "" | toString) "openai_compatible" -}}
{{- if include "kube-agents.openaiCompatibleEgress" . -}}
{{- $apiBase = (.Values.litellm.openaiCompatible | default dict).apiBase | default "" | toString -}}
{{- end -}}
{{- end -}}
{{- if $apiBase -}}
{{- $hostport := $apiBase | trimPrefix "https://" | trimPrefix "http://" | splitList "/" | first -}}
{{- $host := splitList ":" $hostport | first -}}
{{- if hasPrefix "[" $hostport -}}
{{- $host = regexFind "^\\[[^\\]]*\\]" $hostport | trimPrefix "[" | trimSuffix "]" -}}
{{- end -}}
{{- $host = lower $host -}}
{{- if $host -}}
{{- $extra = append $extra $host -}}
{{- end -}}
{{- end -}}
{{- include "kube-agents.proxyVariables" (dict "root" . "extraNoProxy" $extra) -}}
{{- end -}}
{{- end }}

{{/*
The CA bundle of a proxy that re-signs HTTPS (platformAgent.proxy.caBundleRef),
as {"name": ..., "key": ...}, or nothing when no bundle applies. It applies
only with httpsProxy set: platform-agent-cr.yaml refuses the bundle without
one, and this repeats the test for a render with the PlatformAgent off.
*/}}
{{- define "kube-agents.outboundCABundle" -}}
{{- $proxy := .Values.platformAgent.proxy | default dict -}}
{{- $ref := $proxy.caBundleRef | default dict -}}
{{- if and $proxy.httpsProxy $ref.name -}}
{{- dict "name" $ref.name "key" ($ref.key | default "ca.crt") | toJson -}}
{{- end -}}
{{- end }}

{{/*
Fails the render when the installed PlatformAgent CRD does not declare a field a set value
needs. `helm upgrade` never applies crds/, and an API server serving a CRD from before the
field admits the CR with the value pruned, so the operator reads nothing while the release
record carries the override, and nothing says so. Reads the storage version's schema, walks
the given property path under spec and checks the field is among its properties. `lookup` is
empty under `helm template`, so the guard fires only against a live install.
Takes (dict "value" <the values key, for the message> "path" <list of property names under
spec, e.g. (list "deployment" "credentialProxy")> "field" <the property that must exist>).
*/}}
{{- define "kube-agents.crdFieldGuard" -}}
{{- $crd := lookup "apiextensions.k8s.io/v1" "CustomResourceDefinition" "" "platformagents.kubeagents.x-k8s.io" -}}
{{- if $crd -}}
{{- $props := dict -}}
{{- range $crd.spec.versions -}}
{{- if .storage -}}
{{- $node := dig "schema" "openAPIV3Schema" "properties" "spec" "properties" (dict) . -}}
{{- range $segment := $.path -}}
{{- $node = dig $segment "properties" (dict) $node -}}
{{- end -}}
{{- $props = $node -}}
{{- end -}}
{{- end -}}
{{- if not (hasKey $props .field) -}}
{{- $crdPath := join "." (append (prepend .path "spec") .field) -}}
{{- fail (printf "%s is set, but the installed PlatformAgent CRD predates %s and helm upgrade does not update CRDs; apply charts/kube-agents/crds/ first (kubectl apply --server-side -f charts/kube-agents/crds/, or run upgrade.sh, which does). Otherwise the API server prunes the value silently while the release record keeps it" .value $crdPath) -}}
{{- end -}}
{{- end -}}
{{- end }}

{{- /* kube-agents.crdFieldGuard's twin for a top-level AgentProfile spec field the
       chart renders: helm upgrade doesn't apply crds/, and an AgentProfile CRD from
       before the field prunes it silently, which for a routing field like
       yieldToPinned changes where tasks go with no error. */ -}}
{{- define "kube-agents.agentProfileFieldGuard" -}}
{{- $crd := lookup "apiextensions.k8s.io/v1" "CustomResourceDefinition" "" "agentprofiles.kubeagents.x-k8s.io" -}}
{{- if $crd -}}
{{- $props := dict -}}
{{- range $crd.spec.versions -}}
{{- if .storage -}}
{{- $props = dig "schema" "openAPIV3Schema" "properties" "spec" "properties" (dict) . -}}
{{- end -}}
{{- end -}}
{{- if not (hasKey $props .field) -}}
{{- fail (printf "%s renders spec.%s, but the installed AgentProfile CRD predates it and helm upgrade does not update CRDs; apply charts/kube-agents/crds/ first (kubectl apply --server-side -f charts/kube-agents/crds/, or run upgrade.sh, which does). Otherwise the API server prunes the field silently" .value .field) -}}
{{- end -}}
{{- end -}}
{{- end }}

{{- define "kube-agents.credentialProxyMemoryFloorBytes" -}}
570425344
{{- end }}

{{- define "kube-agents.quotaRequirements" -}}
{{- /* Helm renders quota-preflight.yaml before operator-deployment.yaml, so on a
       namespace with a ResourceQuota the workload loop below would read a bad
       operator.resources.limits.memory first and parseBytes would refuse it with
       "please report it" before the operator template could name the key. Both
       readers call the check, as both readers of the credential-proxy override
       call kube-agents.containerResourcesCheck. Gated as the operator template
       and the workload loop below are: a chart that renders no manager has no
       limit to hold to the floor. */ -}}
{{- if .Values.operator.enabled -}}
{{- include "kube-agents.operatorResourcesCheck" . -}}
{{- end -}}
{{- $footprint := .Files.Get "files/footprint.yaml" | fromYaml -}}
{{- /* The footprint is the only source for the operator-rendered pods, which are most of
       the release. If it is missing or unparseable every one of them silently counts as
       zero and the preflight waves through a quota that cannot fit the release — the exact
       failure it exists to prevent, now with a green light in front of it. */ -}}
{{- if not (index $footprint "operatorRendered") -}}
  {{- fail "quota preflight: footprint.yaml is missing or unreadable in the chart, so the operator-rendered pods cannot be sized. Reinstall from an intact chart, or set quotaPreflight.enabled=false to skip the check." -}}
{{- end -}}
{{- $op := (index $footprint "operatorRendered") | default dict -}}

{{- $session := dict -}}
{{- $reqPods := 0 -}}
{{- $reqCpu := 0 -}}
{{- $limCpu := 0 -}}
{{- $reqMem := 0 -}}
{{- $limMem := 0 -}}
{{- $reqEph := 0 -}}
{{- $limEph := 0 -}}
{{- $reqPvc := 0 -}}
{{- $reqStorage := 0 -}}

{{- /* Largest single pod among the workloads that roll with a surge Pod. Used only to size
       the remediation patch, never the pass/fail threshold: a quota raised to exactly
       used+required fits the release at rest and then stalls its first rollout, which is the
       failure values.yaml warns about under hindsight.api.rollingUpdate. Rollouts are
       per-workload, so room for one surge Pod at a time is enough. */ -}}
{{- /* The surge pods every chart workload's rollout can add (kube-agents.surgePods), the figure
       kube-agents.chartQuotaPods stamps. */ -}}
{{- $chartSurgePods := 0 -}}
{{- /* The scope publisher's Job pods in the totals, for the refusal's note. */ -}}
{{- $spPods := 0 -}}
{{- $spCountedBefore := false -}}
{{- $spReqCpu := 0 -}}
{{- $spLimCpu := 0 -}}
{{- $spReqMem := 0 -}}
{{- $spLimMem := 0 -}}
{{- $surgeCpuReq := 0 -}}
{{- $surgeCpuLim := 0 -}}
{{- $surgeMemReq := 0 -}}
{{- $surgeMemLim := 0 -}}
{{- $surgeEphReq := 0 -}}
{{- $surgeEphLim := 0 -}}

{{- /* The chart's own workloads (kube-agents.chartWorkloads), the same list chartQuotaPods
       reads for the operator's session quota. */ -}}
{{- $chartWorkloads := include "kube-agents.chartWorkloads" . | fromJsonArray -}}
{{- range $workload := $chartWorkloads -}}
  {{- $res := include "kube-agents.workloadResources" $workload.values | fromJson -}}
  {{- $replicas := $workload.pods | int64 -}}
  {{- $reqPods = add $reqPods $replicas -}}
  {{- $reqCpu = add $reqCpu (mul $res.cpuRequest $replicas) -}}
  {{- $limCpu = add $limCpu (mul $res.cpuLimit $replicas) -}}
  {{- $reqMem = add $reqMem (mul $res.memoryRequest $replicas) -}}
  {{- $limMem = add $limMem (mul $res.memoryLimit $replicas) -}}
  {{- $reqEph = add $reqEph (mul $res.ephemeralRequest $replicas) -}}
  {{- $limEph = add $limEph (mul $res.ephemeralLimit $replicas) -}}
  {{- /* A workload scaled to zero has no pod to surge from, so it sizes no patch. */ -}}
  {{- $surgePods := 0 -}}
  {{- if $workload.surges -}}
    {{- $surgePods = include "kube-agents.surgePods" (dict "maxSurge" $workload.maxSurge "replicas" $replicas) | int64 -}}
  {{- end -}}
  {{- if gt $surgePods (int64 0) -}}
    {{- /* chartSurgePods totals every rollout's surge pods, the figure chartQuotaPods stamps
           for the operator's session quota. The patch's surge room stays one pod of the
           largest surging workload: enough for a rollout to make progress, since the
           ReplicaSet controller creates the next surge pod as quota frees up. */ -}}
    {{- $chartSurgePods = include "kube-agents.satAdd" (dict "a" $chartSurgePods "b" $surgePods) | int64 -}}
    {{- $surgeCpuReq = max $surgeCpuReq $res.cpuRequest -}}
    {{- $surgeCpuLim = max $surgeCpuLim $res.cpuLimit -}}
    {{- $surgeMemReq = max $surgeMemReq $res.memoryRequest -}}
    {{- $surgeMemLim = max $surgeMemLim $res.memoryLimit -}}
    {{- $surgeEphReq = max $surgeEphReq $res.ephemeralRequest -}}
    {{- $surgeEphLim = max $surgeEphLim $res.ephemeralLimit -}}
  {{- end -}}
{{- end -}}

{{- /* Hindsight's PostgreSQL claim, from the same key templates/hindsight.yaml renders the
       volumeClaimTemplate request from. */ -}}
{{- if include "kube-agents.hindsightEnabled" . -}}
  {{- $pgStorage := .Values.hindsight.postgresql.storage -}}
  {{- /* values.schema.json closes hindsight.postgresql to image, resources and storage, but
         `additionalProperties: false` rejects extra keys rather than requiring the ones
         listed, and the schema has no `required` anywhere. So `storage: null` is valid
         input that parses as 0 and under-counts requests.storage by the whole claim,
         passing a quota that cannot hold it. The StatefulSet would render an empty request
         from the same key, so failing here is the honest answer. */ -}}
  {{- if or (kindIs "invalid" $pgStorage) (eq (toString $pgStorage) "") -}}
    {{- fail "quota preflight: hindsight.postgresql.storage is empty, so the PostgreSQL claim cannot be sized. Set it to the size the StatefulSet should request, or set quotaPreflight.enabled=false to skip the check." -}}
  {{- end -}}
  {{- $reqPvc = add $reqPvc 1 -}}
  {{- $reqStorage = add $reqStorage (include "kube-agents.parseBytes" $pgStorage | int64) -}}
{{- end -}}

{{- /* Operator-rendered workloads (footprint.yaml) */ -}}
{{- if .Values.platformAgent.enabled -}}
  {{- /* The agent pod is the one operator-rendered workload that scales: the gateway
         Deployment takes spec.replicas from availability.replicas, while the shell
         StatefulSet and the credential proxy stay at 1. The operator now caps the gateway
         at one replica (supportedGatewayReplicas in manifest_helpers.go), so above one
         this multiply and the surge below over-count; that errs towards refusing a quota
         rather than passing one the pods will not fit. The footprint records one
         pod's worth, so it is multiplied here — without this an HA install passes the
         check and then leaves its extra replicas Pending, which is the failure this
         whole template exists to prevent. An absent value means the operator's own
         default of 1; an explicit 0 means 0, and the CRD allows it. */ -}}
  {{- $agentReplicas := include "kube-agents.replicaCount" (((.Values.platformAgent.deployment | default dict).availability | default dict).replicas) | int64 -}}
  {{- /* The A2A stack (NATS, the auth callouts, the verifiers, the A2A
         gateway, the provisioning Job, the session-state compact Job, the hermes-bridge container in the agent pod and
         the JetStream claims) sits in footprint.yaml beside the rest of the operator's
         workloads, and the generator refuses a golden without it. A footprint missing one
         of those entries would count the stack as zero, so each is required here. */ -}}
  {{- range $key := list "a2aNats" "a2aCallout" "a2aVerifier" "a2aGateway" "a2aProvision" "a2aKvCompact" -}}
    {{- if not (hasKey $op $key) -}}
      {{- fail (printf "quota preflight: footprint.yaml has no operatorRendered.%s entry, so the A2A stack cannot be counted. Reinstall from an intact chart, or set quotaPreflight.enabled=false to skip the check." $key) -}}
    {{- end -}}
  {{- end -}}
  {{- if not (hasKey ((index $op "agentPod") | default dict) "hermesBridge") -}}
    {{- fail "quota preflight: footprint.yaml has no operatorRendered.agentPod.hermesBridge entry, so the A2A stack cannot be counted. Reinstall from an intact chart, or set quotaPreflight.enabled=false to skip the check." -}}
  {{- end -}}
  {{- if not (hasKey ((index $op "storage") | default dict) "busClaims") -}}
    {{- fail "quota preflight: footprint.yaml has no operatorRendered.storage.busClaims entry, so the NATS bus's JetStream claims cannot be counted. Reinstall from an intact chart, or set quotaPreflight.enabled=false to skip the check." -}}
  {{- end -}}
  {{- $base := (index $op "agentPod" "base") | default dict -}}
  {{- $podReqCpu := $base.cpuMillisRequest | default 0 | int64 -}}
  {{- $podLimCpu := $base.cpuMillisLimit | default 0 | int64 -}}
  {{- $podReqMem := $base.memoryBytesRequest | default 0 | int64 -}}
  {{- $podLimMem := $base.memoryBytesLimit | default 0 | int64 -}}
  {{- $podReqEph := $base.ephemeralStorageBytesRequest | default 0 | int64 -}}
  {{- $podLimEph := $base.ephemeralStorageBytesLimit | default 0 | int64 -}}

  {{- /* The agent-api-auth sidecar is one container of this pod, so its default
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
         so the base counts 2Gi on both ephemeral sides. */ -}}
  {{- $aaResources := (((.Values.platformAgent.deployment | default dict).agentAPIAuth | default dict).resources) | default dict -}}
  {{- include "kube-agents.agentAPIAuthResourcesCheck" $aaResources -}}
  {{- $aaReq := (index $aaResources "requests") | default dict -}}
  {{- $aaLim := (index $aaResources "limits") | default dict -}}
  {{- $aaDefaults := include "kube-agents.agentAPIAuthDefaults" . | fromJson -}}
  {{- $aaReqDef := index $aaDefaults "requests" -}}
  {{- $aaLimDef := index $aaDefaults "limits" -}}
  {{- /* Default sidecar figures as the numbers the footprint uses: the small row, which
         the footprint entry was summed from and the delta below is taken against. */ -}}
  {{- $defCpuReq := include "kube-agents.parseCpuMillis" (index $aaReqDef "cpu") | int64 -}}
  {{- $defCpuLim := include "kube-agents.parseCpuMillis" (index $aaLimDef "cpu") | int64 -}}
  {{- $defMemReq := include "kube-agents.parseBytes" (index $aaReqDef "memory") | int64 -}}
  {{- $defMemLim := include "kube-agents.parseBytes" (index $aaLimDef "memory") | int64 -}}
  {{- $defEph := include "kube-agents.parseBytes" (index $aaLimDef "ephemeral-storage") | int64 -}}
  {{- /* The row the override merges over: the small defaults with the release's sizing
         tier laid over them (kube-agents.agentAPIAuthRow), as resolveAgentAPIAuthResources
         starts from the tier's row in the operator. Under small the row is the defaults
         and the delta is the override's alone; under medium or fleet the row's raised
         memory limit is part of the delta on every key the override leaves alone. */ -}}
  {{- $aaRow := include "kube-agents.agentAPIAuthRow" . | fromJson -}}
  {{- $aaReqRow := index $aaRow "requests" -}}
  {{- $aaLimRow := index $aaRow "limits" -}}
  {{- $rowCpuReq := include "kube-agents.parseCpuMillis" (index $aaReqRow "cpu") | int64 -}}
  {{- $rowCpuLim := include "kube-agents.parseCpuMillis" (index $aaLimRow "cpu") | int64 -}}
  {{- $rowMemReq := include "kube-agents.parseBytes" (index $aaReqRow "memory") | int64 -}}
  {{- $rowMemLim := include "kube-agents.parseBytes" (index $aaLimRow "memory") | int64 -}}
  {{- $rowEph := include "kube-agents.parseBytes" (index $aaLimRow "ephemeral-storage") | int64 -}}
  {{- /* Merged over the row, the pod the operator would render. The sidecar declares
         no ephemeral request, which the API server defaults to the limit, so both ephemeral
         sides start at the row's limit and the request follows an override of the limit
         unless set explicitly. */ -}}
  {{- $mCpuReq := $rowCpuReq -}}{{- with include "kube-agents.declaredQuantity" (dict "value" (index $aaReq "cpu") "fallback" "") -}}{{- $mCpuReq = include "kube-agents.parseCpuMillis" . | int64 -}}{{- end -}}
  {{- $mCpuLim := $rowCpuLim -}}{{- with include "kube-agents.declaredQuantity" (dict "value" (index $aaLim "cpu") "fallback" "") -}}{{- $mCpuLim = include "kube-agents.parseCpuMillis" . | int64 -}}{{- end -}}
  {{- $mMemReq := $rowMemReq -}}{{- with include "kube-agents.declaredQuantity" (dict "value" (index $aaReq "memory") "fallback" "") -}}{{- $mMemReq = include "kube-agents.parseBytes" . | int64 -}}{{- end -}}
  {{- $mMemLim := $rowMemLim -}}{{- with include "kube-agents.declaredQuantity" (dict "value" (index $aaLim "memory") "fallback" "") -}}{{- $mMemLim = include "kube-agents.parseBytes" . | int64 -}}{{- end -}}
  {{- $mEphLim := $rowEph -}}{{- $mEphReq := $rowEph -}}
  {{- with include "kube-agents.declaredQuantity" (dict "value" (index $aaLim "ephemeral-storage") "fallback" "") -}}{{- $mEphLim = include "kube-agents.parseBytes" . | int64 -}}{{- $mEphReq = $mEphLim -}}{{- end -}}
  {{- with include "kube-agents.declaredQuantity" (dict "value" (index $aaReq "ephemeral-storage") "fallback" "") -}}{{- $mEphReq = include "kube-agents.parseBytes" . | int64 -}}{{- end -}}
  {{- /* The operator refuses a zero limit or a request above its limit (validateContainerResources)
         and renders the sidecar at its defaults, Degraded. agentAPIAuthResourcesCheck above does not
         refuse those -- they stay the operator's and the webhook's -- so the preflight must count the
         override's delta only for an override the operator will actually render, or it under- or
         over-counts the pod against the quota the operator never asks for. */ -}}
  {{- /* The refusal is the operator's exact resource.Quantity comparison, so it reads the
         merged raw quantities through kube-agents.quantityExact rather than the rounded
         $mMemLim/$mMemReq integers above: parseBytes and parseCpuMillis ceil an m/u/n
         quantity, so a limit half a byte under a default request rounds up onto it and the
         integer gate would miss a crossed pair the operator refuses. The proxy's CR block
         decides the same thing on the same exact figures (platform-agent-cr.yaml). The
         rounded integers stay the quota-sum arithmetic, which wants the whole-byte figure. */ -}}
  {{- $mCpuLimRaw := include "kube-agents.declaredQuantity" (dict "value" (index $aaLim "cpu") "fallback" (index $aaLimRow "cpu")) -}}
  {{- $mCpuReqRaw := include "kube-agents.declaredQuantity" (dict "value" (index $aaReq "cpu") "fallback" (index $aaReqRow "cpu")) -}}
  {{- $mMemLimRaw := include "kube-agents.declaredQuantity" (dict "value" (index $aaLim "memory") "fallback" (index $aaLimRow "memory")) -}}
  {{- $mMemReqRaw := include "kube-agents.declaredQuantity" (dict "value" (index $aaReq "memory") "fallback" (index $aaReqRow "memory")) -}}
  {{- $mEphLimRaw := include "kube-agents.declaredQuantity" (dict "value" (index $aaLim "ephemeral-storage") "fallback" (index $aaLimRow "ephemeral-storage")) -}}
  {{- $mEphReqRaw := include "kube-agents.declaredQuantity" (dict "value" (index $aaReq "ephemeral-storage") "fallback" $mEphLimRaw) -}}
  {{- $xCpuLim := include "kube-agents.quantityExact" (dict "raw" $mCpuLimRaw "cpu" true "key" "platformAgent.deployment.agentAPIAuth.resources.limits.cpu") | float64 -}}
  {{- $xCpuReq := include "kube-agents.quantityExact" (dict "raw" $mCpuReqRaw "cpu" true "key" "platformAgent.deployment.agentAPIAuth.resources.requests.cpu") | float64 -}}
  {{- $xMemLim := include "kube-agents.quantityExact" (dict "raw" $mMemLimRaw "cpu" false "key" "platformAgent.deployment.agentAPIAuth.resources.limits.memory") | float64 -}}
  {{- $xMemReq := include "kube-agents.quantityExact" (dict "raw" $mMemReqRaw "cpu" false "key" "platformAgent.deployment.agentAPIAuth.resources.requests.memory") | float64 -}}
  {{- $xEphLim := include "kube-agents.quantityExact" (dict "raw" $mEphLimRaw "cpu" false "key" "platformAgent.deployment.agentAPIAuth.resources.limits.ephemeral-storage") | float64 -}}
  {{- $xEphReq := include "kube-agents.quantityExact" (dict "raw" $mEphReqRaw "cpu" false "key" "platformAgent.deployment.agentAPIAuth.resources.requests.ephemeral-storage") | float64 -}}
  {{- $aaRefused := false -}}
  {{- if or (eq $xCpuLim 0.0) (eq $xMemLim 0.0) (eq $xEphLim 0.0) -}}{{- $aaRefused = true -}}{{- end -}}
  {{- if or (gt $xCpuReq $xCpuLim) (gt $xMemReq $xMemLim) (gt $xEphReq $xEphLim) -}}{{- $aaRefused = true -}}{{- end -}}
  {{- /* A refused override is rendered at the row (the defaults under small), so the
         row's figures are what the quota has to fit. */ -}}
  {{- if $aaRefused -}}
  {{- $mCpuReq = $rowCpuReq -}}{{- $mCpuLim = $rowCpuLim -}}
  {{- $mMemReq = $rowMemReq -}}{{- $mMemLim = $rowMemLim -}}
  {{- $mEphReq = $rowEph -}}{{- $mEphLim = $rowEph -}}
  {{- end -}}
  {{- /* satAdd, not add: an admitted sidecar limit near 2^63 carries the pod sum past
         int64 and would wrap `required` negative. The sub stays plain -- a merged
         figure minus its default is always below the merged figure and cannot wrap. */ -}}
  {{- $podReqCpu = include "kube-agents.satAdd" (dict "a" $podReqCpu "b" (sub $mCpuReq $defCpuReq)) | int64 -}}
  {{- $podLimCpu = include "kube-agents.satAdd" (dict "a" $podLimCpu "b" (sub $mCpuLim $defCpuLim)) | int64 -}}
  {{- $podReqMem = include "kube-agents.satAdd" (dict "a" $podReqMem "b" (sub $mMemReq $defMemReq)) | int64 -}}
  {{- $podLimMem = include "kube-agents.satAdd" (dict "a" $podLimMem "b" (sub $mMemLim $defMemLim)) | int64 -}}
  {{- $podLimEph = include "kube-agents.satAdd" (dict "a" $podLimEph "b" (sub $mEphLim $defEph)) | int64 -}}
  {{- $podReqEph = include "kube-agents.satAdd" (dict "a" $podReqEph "b" (sub $mEphReq $defEph)) | int64 -}}

  {{- /* The dashboard is another container in the agent pod rather than a pod of its own,
         so it scales with the same replica count and adds no pod. Its flag is
         harness.hermes.dashboardEnabled; reading it one level up at harness.dashboardEnabled
         matches nothing, leaves this branch dead, and counts the dashboard even when it is
         switched off. `null` there means "no opinion", so the CRD default (true) applies. */ -}}
  {{- $hermes := (index (.Values.platformAgent.harness | default dict) "hermes") | default dict -}}
  {{- $dashEnabled := true -}}
  {{- if kindIs "bool" (index $hermes "dashboardEnabled") -}}
    {{- $dashEnabled = index $hermes "dashboardEnabled" -}}
  {{- end -}}
  {{- if $dashEnabled -}}
    {{- $dash := (index $op "agentPod" "dashboard") | default dict -}}
    {{- /* satAdd: the pod sum above may already be the saturated ceiling from a huge
           sidecar override, which a plain add would wrap. */ -}}
    {{- $podReqCpu = include "kube-agents.satAdd" (dict "a" $podReqCpu "b" ($dash.cpuMillisRequest | default 0 | int64)) | int64 -}}
    {{- $podLimCpu = include "kube-agents.satAdd" (dict "a" $podLimCpu "b" ($dash.cpuMillisLimit | default 0 | int64)) | int64 -}}
    {{- $podReqMem = include "kube-agents.satAdd" (dict "a" $podReqMem "b" ($dash.memoryBytesRequest | default 0 | int64)) | int64 -}}
    {{- $podLimMem = include "kube-agents.satAdd" (dict "a" $podLimMem "b" ($dash.memoryBytesLimit | default 0 | int64)) | int64 -}}
    {{- $podReqEph = include "kube-agents.satAdd" (dict "a" $podReqEph "b" ($dash.ephemeralStorageBytesRequest | default 0 | int64)) | int64 -}}
    {{- $podLimEph = include "kube-agents.satAdd" (dict "a" $podLimEph "b" ($dash.ephemeralStorageBytesLimit | default 0 | int64)) | int64 -}}
  {{- end -}}

  {{- /* Next mode's hermes-bridge is another container of the agent pod, so like the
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
         the same whatever that variable says. */ -}}
  {{- $bridge := index $op.agentPod "hermesBridge" -}}
  {{- $overridden := false -}}
  {{- $bridgeResources := "" -}}
  {{- range $e := (.Values.operator.extraEnv | default list) -}}
    {{- $name := toString (index ($e | default dict) "name") -}}
    {{- if eq $name "A2A_BRIDGE_RESOURCES" -}}
      {{- $overridden = true -}}
    {{- end -}}
    {{- if and (eq $name "A2A_BRIDGE_RESOURCES") (kindIs "string" (index $e "value")) -}}
      {{- $bridgeResources = index $e "value" -}}
    {{- end -}}
  {{- end -}}
  {{- if $overridden -}}
    {{- $bridge = deepCopy (index $op.agentPod "hermesBridgeOverrideFloor" | default dict) -}}
    {{- with $bridgeResources -}}
      {{- $parsed := fromJson . -}}
      {{- if not (hasKey $parsed "Error") -}}
        {{- /* The CRD's quantity grammar, as agentAPIAuthResourcesCheck holds an override
               to: parseCpuMillis and parseBytes read every form it admits, so a figure
               that matches never reaches their fail. A JSON number arrives as a float,
               which toString may print with an exponent; the grammar admits that too. */ -}}
        {{- $quantity := "^(([0-9]+(\\.[0-9]*)?)|(\\.[0-9]+))(([KMGTPE]i)|[numkMGTPE]|([eE][-+]?[0-9]+))?$" -}}
        {{- $requested := index $parsed "requests" -}}
        {{- if not (kindIs "map" $requested) -}}{{- $requested = dict -}}{{- end -}}
        {{- range $side := list "limits" "requests" -}}
          {{- $list := index $parsed $side -}}
          {{- if kindIs "map" $list -}}
            {{- range $key, $field := dict "cpu" "cpuMillis" "memory" "memoryBytes" "ephemeral-storage" "ephemeralStorageBytes" -}}
              {{- $raw := trimPrefix "+" (trim (toString (index $list $key))) -}}
              {{- if regexMatch $quantity $raw -}}
                {{- $n := 0 -}}
                {{- if eq $key "cpu" -}}{{- $n = include "kube-agents.parseCpuMillis" $raw | int64 -}}{{- else -}}{{- $n = include "kube-agents.parseBytes" $raw | int64 -}}{{- end -}}
                {{- /* A limit also floors the request: the API server defaults an omitted
                       request to its limit. */ -}}
                {{- $targets := list (printf "%sRequest" $field) -}}
                {{- if eq $side "limits" -}}{{- $targets = list (printf "%sLimit" $field) (printf "%sRequest" $field) -}}{{- end -}}
                {{- range $target := $targets -}}
                  {{- if or (ne $side "limits") (eq $target (printf "%sLimit" $field)) (not (hasKey $requested $key)) -}}
                    {{- $_ := set $bridge $target (max (index $bridge $target | default 0 | int64) $n) -}}
                  {{- end -}}
                {{- end -}}
              {{- end -}}
            {{- end -}}
          {{- end -}}
        {{- end -}}
      {{- end -}}
    {{- end -}}
  {{- end -}}
  {{- with $bridge -}}
    {{- $podReqCpu = include "kube-agents.satAdd" (dict "a" $podReqCpu "b" (.cpuMillisRequest | default 0 | int64)) | int64 -}}
    {{- $podLimCpu = include "kube-agents.satAdd" (dict "a" $podLimCpu "b" (.cpuMillisLimit | default 0 | int64)) | int64 -}}
    {{- $podReqMem = include "kube-agents.satAdd" (dict "a" $podReqMem "b" (.memoryBytesRequest | default 0 | int64)) | int64 -}}
    {{- $podLimMem = include "kube-agents.satAdd" (dict "a" $podLimMem "b" (.memoryBytesLimit | default 0 | int64)) | int64 -}}
    {{- $podReqEph = include "kube-agents.satAdd" (dict "a" $podReqEph "b" (.ephemeralStorageBytesRequest | default 0 | int64)) | int64 -}}
    {{- $podLimEph = include "kube-agents.satAdd" (dict "a" $podLimEph "b" (.ephemeralStorageBytesLimit | default 0 | int64)) | int64 -}}
  {{- end -}}

  {{- /* satMul/satAdd: the pod sum times the replica count is where an admitted
         override most easily passes int64 -- a figure under 2^63 doubles over it at
         two replicas -- so both the multiply and the accumulation saturate. */ -}}
  {{- $reqPods = include "kube-agents.satAdd" (dict "a" $reqPods "b" (include "kube-agents.satMul" (dict "a" ($base.pods | default 1 | int64) "b" $agentReplicas))) | int64 -}}
  {{- $reqCpu = include "kube-agents.satAdd" (dict "a" $reqCpu "b" (include "kube-agents.satMul" (dict "a" $podReqCpu "b" $agentReplicas))) | int64 -}}
  {{- $limCpu = include "kube-agents.satAdd" (dict "a" $limCpu "b" (include "kube-agents.satMul" (dict "a" $podLimCpu "b" $agentReplicas))) | int64 -}}
  {{- $reqMem = include "kube-agents.satAdd" (dict "a" $reqMem "b" (include "kube-agents.satMul" (dict "a" $podReqMem "b" $agentReplicas))) | int64 -}}
  {{- $limMem = include "kube-agents.satAdd" (dict "a" $limMem "b" (include "kube-agents.satMul" (dict "a" $podLimMem "b" $agentReplicas))) | int64 -}}
  {{- $reqEph = include "kube-agents.satAdd" (dict "a" $reqEph "b" (include "kube-agents.satMul" (dict "a" $podReqEph "b" $agentReplicas))) | int64 -}}
  {{- $limEph = include "kube-agents.satAdd" (dict "a" $limEph "b" (include "kube-agents.satMul" (dict "a" $podLimEph "b" $agentReplicas))) | int64 -}}
  {{- /* Only an HA gateway surges. The operator gives the gateway Deployment a
         RollingUpdate strategy only above one effective replica and renders
         `strategy: Recreate` otherwise (resolveDeploymentReplicasAndStrategy in
         k8s-operator/internal/controller/manifest_helpers.go), and it caps the count at
         one, so every gateway it renders today is Recreate. A
         Recreate rollout deletes the old Pod before creating the new one, so it needs no
         extra room. Counting the agent pod here at one replica made it win the max on
         every default install — it is the largest workload in the release — and the
         printed patch then asked for an agent pod's worth of CPU, memory and ephemeral
         storage that the release can never consume. */ -}}
  {{- if gt $agentReplicas (int64 1) -}}
    {{- $surgeCpuReq = max $surgeCpuReq $podReqCpu -}}
    {{- $surgeCpuLim = max $surgeCpuLim $podLimCpu -}}
    {{- $surgeMemReq = max $surgeMemReq $podReqMem -}}
    {{- $surgeMemLim = max $surgeMemLim $podLimMem -}}
    {{- $surgeEphReq = max $surgeEphReq $podReqEph -}}
    {{- $surgeEphLim = max $surgeEphLim $podLimEph -}}
  {{- end -}}

  {{- /* Workloads rendered by the operator outside the agent pod (e.g. shellSandbox,
         credentialProxy, and any future workload added to operatorRendered). Iterating
         generic keys here ensures that any workload summed into extract_footprint is
         automatically counted by the preflight without requiring manual template edits.
         agentPod and storage are handled separately above and below. */ -}}
  {{- /* The credential proxy and the shell sandbox are the operator-rendered workloads of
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
         operator renders no ephemeral-storage request and the API server defaults it to
         the limit. On GKE Autopilot the proxy's helper runs without an override too,
         because the operator requests more there than footprint.yaml records. The
         agent-api-auth sidecar has a sizing override too, but it is a
         container of the agent pod, so its delta is added to agentPod above rather than
         counted here. */ -}}
  {{- $proxyOverride := (((.Values.platformAgent.deployment | default dict).credentialProxy | default dict).resources) | default dict -}}
  {{- $sandboxOverride := ((((.Values.platformAgent.harness | default dict).experimental | default dict).shellSandbox | default dict).resources) | default dict -}}
  {{- $proxyAutopilot := include "kube-agents.gkeAutopilot" . -}}
  {{- /* platformAgent.deployment.sizingProfile: the proxy's and the shell's footprint
         entries are the small row, so under medium or fleet each entry is first taken
         to the tier's row (kube-agents.sizingTierFootprintEntry), and the override, the
         Autopilot requests and the refusal rule are then read against that row, as the
         operator reads them. auto counts as small: the operator promotes it later behind
         its own ResourceQuota check. */ -}}
  {{- $sizingTier := include "kube-agents.sizingTier" . -}}
  {{- /* The A2A stack's own workloads are entries here too: NATS, the auth callouts, the
         verifiers, the console, the A2A gateway and the provisioning Job, each a total
         over its replicas. None has a sizing override in the chart. An entry marked
         `surges` (the callouts and verifiers, which roll RollingUpdate with
         maxUnavailable 0) sizes the patch's surge room by one of its pods: with LiteLLM
         off, the chart's own workloads may leave less room than a callout needs to
         roll. */ -}}
  {{- /* footprint.yaml counts the bus at the default three NATS servers. With
         platformAgent.harness.tuning.busReplicas: 1 the operator renders one, so the
         a2aNats entry and the JetStream claims (storage, below) count a third: per pod
         and per claim, times one. An existing one-server bus with the value unset is
         still counted at three, since the chart cannot see what runs (the upgrade note
         says so). */ -}}
  {{- $busOne := eq (toString ((((.Values.platformAgent | default dict).harness | default dict).tuning | default dict).busReplicas)) "1" -}}
  {{- range $key, $workload := $op -}}
    {{- if and (ne $key "agentPod") (ne $key "storage") -}}
      {{- if and $busOne (eq $key "a2aNats") -}}
        {{- $n := $workload.pods | default 1 | int64 -}}
        {{- $workload = dict "pods" 1 "surges" $workload.surges
              "cpuMillisRequest" (div ($workload.cpuMillisRequest | default 0 | int64) $n)
              "cpuMillisLimit" (div ($workload.cpuMillisLimit | default 0 | int64) $n)
              "memoryBytesRequest" (div ($workload.memoryBytesRequest | default 0 | int64) $n)
              "memoryBytesLimit" (div ($workload.memoryBytesLimit | default 0 | int64) $n)
              "ephemeralStorageBytesRequest" (div ($workload.ephemeralStorageBytesRequest | default 0 | int64) $n)
              "ephemeralStorageBytesLimit" (div ($workload.ephemeralStorageBytesLimit | default 0 | int64) $n) -}}
      {{- end -}}
      {{- if and (or (eq $key "credentialProxy") (eq $key "shellSandbox")) (ne $sizingTier "small") -}}
        {{- $workload = include "kube-agents.sizingTierFootprintEntry" (dict "workload" $workload "tier" $sizingTier "container" $key) | fromJson -}}
      {{- end -}}
      {{- if and (eq $key "credentialProxy") (or $proxyOverride $proxyAutopilot) -}}
        {{- $workload = include "kube-agents.credentialProxyFootprint" (dict "workload" $workload "override" $proxyOverride "autopilot" $proxyAutopilot "tier" $sizingTier) | fromJson -}}
      {{- end -}}
      {{- if and (eq $key "shellSandbox") $sandboxOverride -}}
        {{- $workload = include "kube-agents.shellSandboxFootprint" (dict "workload" $workload "override" $sandboxOverride) | fromJson -}}
      {{- end -}}
      {{- /* satAdd: a total above may already be the saturated ceiling from a huge
             agent-pod override, which a plain add here would wrap back negative. */ -}}
      {{- $reqPods = include "kube-agents.satAdd" (dict "a" $reqPods "b" (include "kube-agents.replicaCount" $workload.pods | int64)) | int64 -}}
      {{- $reqCpu = include "kube-agents.satAdd" (dict "a" $reqCpu "b" ($workload.cpuMillisRequest | default 0 | int64)) | int64 -}}
      {{- $limCpu = include "kube-agents.satAdd" (dict "a" $limCpu "b" ($workload.cpuMillisLimit | default 0 | int64)) | int64 -}}
      {{- $reqMem = include "kube-agents.satAdd" (dict "a" $reqMem "b" ($workload.memoryBytesRequest | default 0 | int64)) | int64 -}}
      {{- $limMem = include "kube-agents.satAdd" (dict "a" $limMem "b" ($workload.memoryBytesLimit | default 0 | int64)) | int64 -}}
      {{- $reqEph = include "kube-agents.satAdd" (dict "a" $reqEph "b" ($workload.ephemeralStorageBytesRequest | default 0 | int64)) | int64 -}}
      {{- $limEph = include "kube-agents.satAdd" (dict "a" $limEph "b" ($workload.ephemeralStorageBytesLimit | default 0 | int64)) | int64 -}}
      {{- $pods := $workload.pods | default 0 | int64 -}}
      {{- if and $workload.surges (gt $pods (int64 0)) -}}
        {{- $surgeCpuReq = max $surgeCpuReq (div ($workload.cpuMillisRequest | default 0 | int64) $pods) -}}
        {{- $surgeCpuLim = max $surgeCpuLim (div ($workload.cpuMillisLimit | default 0 | int64) $pods) -}}
        {{- $surgeMemReq = max $surgeMemReq (div ($workload.memoryBytesRequest | default 0 | int64) $pods) -}}
        {{- $surgeMemLim = max $surgeMemLim (div ($workload.memoryBytesLimit | default 0 | int64) $pods) -}}
        {{- $surgeEphReq = max $surgeEphReq (div ($workload.ephemeralStorageBytesRequest | default 0 | int64) $pods) -}}
        {{- $surgeEphLim = max $surgeEphLim (div ($workload.ephemeralStorageBytesLimit | default 0 | int64) $pods) -}}
      {{- end -}}
    {{- end -}}
  {{- end -}}

  {{- /* The credential broker's exec tier: one replica's worth from the footprint
         (operatorRenderedPerReplica, read from the operator's one-replica golden),
         times platformAgent.deployment.credentialProxy.exec.replicas. Outside the loop
         above, which sums each operatorRendered entry once. A positive count with no
         entry fails rather than counting the tier as zero. Its cpu, memory and
         ephemeral storage are fixed (credential_proxy_exec_tier.go), so an override
         of the broker's resources does not reach it and the entry is counted as it
         is. No surge term: the tier rolls with maxSurge 0 and maxUnavailable 1, so
         a rollout replaces a pod in place and adds none. This
         counts the quota only; whether the nodes have room for a 2 CPU pod is the
         scheduler's, which this cannot see. */ -}}
  {{- $execReplicas := include "kube-agents.credentialProxyExecReplicas" . | int64 -}}
  {{- if gt $execReplicas 0 -}}
    {{- $exec := index ((index $footprint "operatorRenderedPerReplica") | default dict) "credentialProxyExecTier" | default dict -}}
    {{- if not $exec -}}
      {{- fail "quota preflight: platformAgent.deployment.credentialProxy.exec.replicas is set, but footprint.yaml has no operatorRenderedPerReplica.credentialProxyExecTier entry to size it. Reinstall from an intact chart, or set quotaPreflight.enabled=false to skip the check." -}}
    {{- end -}}
    {{- $reqPods = include "kube-agents.satAdd" (dict "a" $reqPods "b" (include "kube-agents.satMul" (dict "a" ($exec.pods | default 1 | int64) "b" $execReplicas))) | int64 -}}
    {{- $reqCpu = include "kube-agents.satAdd" (dict "a" $reqCpu "b" (include "kube-agents.satMul" (dict "a" ($exec.cpuMillisRequest | default 0 | int64) "b" $execReplicas))) | int64 -}}
    {{- $limCpu = include "kube-agents.satAdd" (dict "a" $limCpu "b" (include "kube-agents.satMul" (dict "a" ($exec.cpuMillisLimit | default 0 | int64) "b" $execReplicas))) | int64 -}}
    {{- $reqMem = include "kube-agents.satAdd" (dict "a" $reqMem "b" (include "kube-agents.satMul" (dict "a" ($exec.memoryBytesRequest | default 0 | int64) "b" $execReplicas))) | int64 -}}
    {{- $limMem = include "kube-agents.satAdd" (dict "a" $limMem "b" (include "kube-agents.satMul" (dict "a" ($exec.memoryBytesLimit | default 0 | int64) "b" $execReplicas))) | int64 -}}
    {{- $reqEph = include "kube-agents.satAdd" (dict "a" $reqEph "b" (include "kube-agents.satMul" (dict "a" ($exec.ephemeralStorageBytesRequest | default 0 | int64) "b" $execReplicas))) | int64 -}}
    {{- $limEph = include "kube-agents.satAdd" (dict "a" $limEph "b" (include "kube-agents.satMul" (dict "a" ($exec.ephemeralStorageBytesLimit | default 0 | int64) "b" $execReplicas))) | int64 -}}
  {{- end -}}
  {{- /* The Teams inbound receiver: one pod while platformAgent.integration.teams.inbound
         is enabled beside teams.enabled, at the footprint's per-pod entry
         (operatorRenderedPerReplica.teamsInboundReceiver, read from the operator's fixed
         constants, so no resources override reaches it). Outside the loop above: the
         default golden renders no receiver. A switch on with no entry fails rather than
         counting the pod as zero. No surge term: the receiver rolls Recreate. */ -}}
  {{- $teamsValues := .Values.platformAgent.integration.teams | default dict -}}
  {{- if and $teamsValues.enabled (dig "inbound" "enabled" false $teamsValues) -}}
    {{- $inbound := index ((index $footprint "operatorRenderedPerReplica") | default dict) "teamsInboundReceiver" | default dict -}}
    {{- if not $inbound -}}
      {{- fail "quota preflight: platformAgent.integration.teams.inbound.enabled is set, but footprint.yaml has no operatorRenderedPerReplica.teamsInboundReceiver entry to size it. Reinstall from an intact chart, or set quotaPreflight.enabled=false to skip the check." -}}
    {{- end -}}
    {{- $reqPods = include "kube-agents.satAdd" (dict "a" $reqPods "b" ($inbound.pods | default 1 | int64)) | int64 -}}
    {{- $reqCpu = include "kube-agents.satAdd" (dict "a" $reqCpu "b" ($inbound.cpuMillisRequest | default 0 | int64)) | int64 -}}
    {{- $limCpu = include "kube-agents.satAdd" (dict "a" $limCpu "b" ($inbound.cpuMillisLimit | default 0 | int64)) | int64 -}}
    {{- $reqMem = include "kube-agents.satAdd" (dict "a" $reqMem "b" ($inbound.memoryBytesRequest | default 0 | int64)) | int64 -}}
    {{- $limMem = include "kube-agents.satAdd" (dict "a" $limMem "b" ($inbound.memoryBytesLimit | default 0 | int64)) | int64 -}}
    {{- $reqEph = include "kube-agents.satAdd" (dict "a" $reqEph "b" ($inbound.ephemeralStorageBytesRequest | default 0 | int64)) | int64 -}}
    {{- $limEph = include "kube-agents.satAdd" (dict "a" $limEph "b" ($inbound.ephemeralStorageBytesLimit | default 0 | int64)) | int64 -}}
  {{- end -}}
  {{- /* The session pods (a2a-worker): the gateway creates one per delegation or /session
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
         has a margin for that, and this check does not. */ -}}
  {{- $session = include "kube-agents.quotaSessionShare" . | fromJson -}}
  {{- if eq (include "kube-agents.quotaCountsSessions" .) "true" -}}
    {{- $reqPods = include "kube-agents.satAdd" (dict "a" $reqPods "b" (include "kube-agents.clampInt64" $session.pods | int64)) | int64 -}}
    {{- $reqCpu = include "kube-agents.satAdd" (dict "a" $reqCpu "b" (include "kube-agents.clampInt64" $session.requestsCpu | int64)) | int64 -}}
    {{- $limCpu = include "kube-agents.satAdd" (dict "a" $limCpu "b" (include "kube-agents.clampInt64" $session.limitsCpu | int64)) | int64 -}}
    {{- $reqMem = include "kube-agents.satAdd" (dict "a" $reqMem "b" (include "kube-agents.clampInt64" $session.requestsMemory | int64)) | int64 -}}
    {{- $limMem = include "kube-agents.satAdd" (dict "a" $limMem "b" (include "kube-agents.clampInt64" $session.limitsMemory | int64)) | int64 -}}
    {{- $reqEph = include "kube-agents.satAdd" (dict "a" $reqEph "b" (include "kube-agents.clampInt64" $session.requestsEphemeral | int64)) | int64 -}}
    {{- $limEph = include "kube-agents.satAdd" (dict "a" $limEph "b" (include "kube-agents.clampInt64" $session.limitsEphemeral | int64)) | int64 -}}
  {{- end -}}
  {{- /* Standing pods behind an opt-in operator flag (files/flagged-pods.yaml: the OKF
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
         so it sizes no surge. */ -}}
  {{- $flaggedFile := .Files.Get "files/flagged-pods.yaml" | fromYaml -}}
  {{- $flaggedOK := kindIs "slice" (index $flaggedFile "pods") -}}
  {{- range $w := (ternary (index $flaggedFile "pods") list $flaggedOK) -}}
    {{- $flaggedOK = and $flaggedOK (kindIs "map" $w) (kindIs "string" (index ($w | default dict) "env")) (kindIs "string" (index ($w | default dict) "enabledWhen")) -}}
    {{- range $key := list "replicas" "cpuMillisRequest" "cpuMillisLimit" "memoryBytesRequest" "memoryBytesLimit" "ephemeralStorageBytesRequest" "ephemeralStorageBytesLimit" -}}
      {{- $flaggedOK = and $flaggedOK (or (kindIs "float64" (index ($w | default dict) $key)) (kindIs "int64" (index ($w | default dict) $key)) (kindIs "int" (index ($w | default dict) $key))) -}}
    {{- end -}}
  {{- end -}}
  {{- if not $flaggedOK -}}
    {{- fail "quota preflight: flagged-pods.yaml is missing or unreadable in the chart, so the pods the operator renders behind a flag cannot be sized. Reinstall from an intact chart, or set quotaPreflight.enabled=false to skip the check." -}}
  {{- end -}}
  {{- $flagged := index $flaggedFile "pods" -}}
  {{- /* The flags first-class values set, then extraEnv: the
         order operator-deployment.yaml renders them in, so the last setting wins here too. */ -}}
  {{- $flagEnv := list -}}
  {{- with (include "kube-agents.operatorFlagEnv" .) -}}
    {{- $flagEnv = fromYamlArray . -}}
  {{- end -}}
  {{- $operatorEnv := concat $flagEnv (.Values.operator.extraEnv | default list) -}}
  {{- range $w := $flagged -}}
    {{- $on := false -}}
    {{- range $e := $operatorEnv -}}
      {{- if eq (toString (index ($e | default dict) "name")) $w.env -}}
        {{- $v := index $e "value" -}}
        {{- $literal := ternary (eq (toString $v) "true") (ne (trim (toString $v)) "") (eq (toString $w.enabledWhen) "true") -}}
        {{- $on = or (hasKey $e "valueFrom") (and (hasKey $e "value") (not (kindIs "string" $v)) (not (kindIs "invalid" $v))) (and (kindIs "string" $v) (or $literal (contains "$(" $v))) -}}
      {{- end -}}
    {{- end -}}
    {{- if $on -}}
      {{- $n := $w.replicas | default 1 | int64 -}}
      {{- $reqPods = include "kube-agents.satAdd" (dict "a" $reqPods "b" $n) | int64 -}}
      {{- $reqCpu = include "kube-agents.satAdd" (dict "a" $reqCpu "b" (mul $n ($w.cpuMillisRequest | default 0 | int64))) | int64 -}}
      {{- $limCpu = include "kube-agents.satAdd" (dict "a" $limCpu "b" (mul $n ($w.cpuMillisLimit | default 0 | int64))) | int64 -}}
      {{- $reqMem = include "kube-agents.satAdd" (dict "a" $reqMem "b" (mul $n ($w.memoryBytesRequest | default 0 | int64))) | int64 -}}
      {{- $limMem = include "kube-agents.satAdd" (dict "a" $limMem "b" (mul $n ($w.memoryBytesLimit | default 0 | int64))) | int64 -}}
      {{- $reqEph = include "kube-agents.satAdd" (dict "a" $reqEph "b" (mul $n ($w.ephemeralStorageBytesRequest | default 0 | int64))) | int64 -}}
      {{- $limEph = include "kube-agents.satAdd" (dict "a" $limEph "b" (mul $n ($w.ephemeralStorageBytesLimit | default 0 | int64))) | int64 -}}
    {{- end -}}
  {{- end -}}
  {{- /* The scope publisher's Job pod (files/transient-pods.yaml, #4816): the operator
         starts one every 15 minutes, never two at once, where the gateway pod policy is on,
         whatever the scope declares (#7106). No golden renders the Job, so footprint.yaml
         has no entry for it. The policy is on where the chart renders it, or
         where operator.extraEnv sets A2A_GATEWAY_POD_POLICY to "true" or in a form the chart
         cannot read. extraEnv overrides the chart's entry, so one setting it off would turn the
         publisher off; this counts the pod anyway, an over-count by design. */ -}}
  {{- $transientFile := .Files.Get "files/transient-pods.yaml" | fromYaml -}}
  {{- $sp := index $transientFile "scopePublisher" -}}
  {{- $spOK := kindIs "map" $sp -}}
  {{- range $key := list "pods" "cpuMillisRequest" "cpuMillisLimit" "memoryBytesRequest" "memoryBytesLimit" "ephemeralStorageBytesRequest" "ephemeralStorageBytesLimit" -}}
    {{- $spOK = and $spOK (or (kindIs "float64" (index ($sp | default dict) $key)) (kindIs "int64" (index ($sp | default dict) $key)) (kindIs "int" (index ($sp | default dict) $key))) -}}
  {{- end -}}
  {{- if not $spOK -}}
    {{- fail "quota preflight: transient-pods.yaml is missing or unreadable in the chart, so the scope publisher's Job pod cannot be sized. Reinstall from an intact chart, or set quotaPreflight.enabled=false to skip the check." -}}
  {{- end -}}
  {{- $policy := not (empty (include "kube-agents.a2aGatewayPodPolicyEnabled" .)) -}}
  {{- range $e := (.Values.operator.extraEnv | default list) -}}
    {{- if eq (toString (index ($e | default dict) "name")) "A2A_GATEWAY_POD_POLICY" -}}
      {{- $v := index $e "value" -}}
      {{- $policy = or $policy (hasKey $e "valueFrom") (and (hasKey $e "value") (not (kindIs "string" $v)) (not (kindIs "invalid" $v))) (and (kindIs "string" $v) (or (eq $v "true") (contains "$(" $v))) -}}
    {{- end -}}
  {{- end -}}
  {{- if $policy -}}
    {{- $n := $sp.pods | default 1 | int64 -}}
    {{- $spPods = $n -}}
    {{- /* Before #7106 the pod counted only for a scope naming one of these; the
           refusal says what changed only where this release changed it. */ -}}
    {{- $scope := .Values.platformAgent.scope -}}
    {{- if kindIs "map" $scope -}}
      {{- range $field := list "folders" "organizations" "sharedVpcHosts" "metricsScopes" -}}
        {{- if gt (len (index $scope $field | default list)) 0 -}}
          {{- $spCountedBefore = true -}}
        {{- end -}}
      {{- end -}}
    {{- end -}}
    {{- $spCpuReq := $sp.cpuMillisRequest | default 0 | int64 -}}
    {{- $spCpuLim := $sp.cpuMillisLimit | default 0 | int64 -}}
    {{- $spMemReq := $sp.memoryBytesRequest | default 0 | int64 -}}
    {{- $spMemLim := $sp.memoryBytesLimit | default 0 | int64 -}}
    {{- $spEphReq := $sp.ephemeralStorageBytesRequest | default 0 | int64 -}}
    {{- $spEphLim := $sp.ephemeralStorageBytesLimit | default 0 | int64 -}}
    {{- if include "kube-agents.gkeAutopilot" . -}}
      {{- $spCpuReq = max (include "kube-agents.clampInt64" (mulf (ceil (divf (float64 $spCpuReq) 250.0)) 250.0) | int64) 250 | int64 -}}
      {{- $spMemReq = max $spMemReq 536870912 | int64 -}}
      {{- $memFloor := include "kube-agents.clampInt64" (ceil (divf (mulf (float64 $spCpuReq) 1073741824.0) 1000.0)) | int64 -}}
      {{- $spMemReq = max $spMemReq $memFloor | int64 -}}
      {{- $cpuFloor := include "kube-agents.clampInt64" (mulf (ceil (divf (float64 $spMemReq) 1744830464.0)) 250.0) | int64 -}}
      {{- $spCpuReq = max $spCpuReq $cpuFloor | int64 -}}
      {{- $spCpuLim = max $spCpuLim $spCpuReq | int64 -}}
      {{- $spMemLim = max $spMemLim $spMemReq | int64 -}}
    {{- end -}}
    {{- $spReqCpu = mul $n $spCpuReq -}}
    {{- $spLimCpu = mul $n $spCpuLim -}}
    {{- $spReqMem = mul $n $spMemReq -}}
    {{- $spLimMem = mul $n $spMemLim -}}
    {{- $reqPods = include "kube-agents.satAdd" (dict "a" $reqPods "b" $n) | int64 -}}
    {{- $reqCpu = include "kube-agents.satAdd" (dict "a" $reqCpu "b" (mul $n $spCpuReq)) | int64 -}}
    {{- $limCpu = include "kube-agents.satAdd" (dict "a" $limCpu "b" (mul $n $spCpuLim)) | int64 -}}
    {{- $reqMem = include "kube-agents.satAdd" (dict "a" $reqMem "b" (mul $n $spMemReq)) | int64 -}}
    {{- $limMem = include "kube-agents.satAdd" (dict "a" $limMem "b" (mul $n $spMemLim)) | int64 -}}
    {{- $reqEph = include "kube-agents.satAdd" (dict "a" $reqEph "b" (mul $n $spEphReq)) | int64 -}}
    {{- $limEph = include "kube-agents.satAdd" (dict "a" $limEph "b" (mul $n $spEphLim)) | int64 -}}
  {{- end -}}
  {{- /* The A2A gateway's standby: the operator runs it at two replicas under the
         election (on unless operator.extraEnv sets A2A_GATEWAY_ELECTION to "false"),
         rolling with a surge pod, once a gateway on its image holds the Lease. No golden
         renders that (no pod holds the Lease there), so footprint.yaml counts one gateway
         pod and no surge, and the second pod and the surge room are added here. The chart
         sets no availability.a2aGateway.replicas, so this counts the default of two. */ -}}
  {{- $election := true -}}
  {{- range $e := (.Values.operator.extraEnv | default list) -}}
    {{- if eq (toString (index ($e | default dict) "name")) "A2A_GATEWAY_ELECTION" -}}
      {{- $v := index $e "value" -}}
      {{- $election = not (and (hasKey $e "value") (kindIs "string" $v) (eq $v "false")) -}}
    {{- end -}}
  {{- end -}}
  {{- $gw := $op.a2aGateway | default dict -}}
  {{- $gwPods := $gw.pods | default 0 | int64 -}}
  {{- if and $election (gt $gwPods (int64 0)) -}}
    {{- $reqPods = include "kube-agents.satAdd" (dict "a" $reqPods "b" (int64 1)) | int64 -}}
    {{- $reqCpu = include "kube-agents.satAdd" (dict "a" $reqCpu "b" (div ($gw.cpuMillisRequest | default 0 | int64) $gwPods)) | int64 -}}
    {{- $limCpu = include "kube-agents.satAdd" (dict "a" $limCpu "b" (div ($gw.cpuMillisLimit | default 0 | int64) $gwPods)) | int64 -}}
    {{- $reqMem = include "kube-agents.satAdd" (dict "a" $reqMem "b" (div ($gw.memoryBytesRequest | default 0 | int64) $gwPods)) | int64 -}}
    {{- $limMem = include "kube-agents.satAdd" (dict "a" $limMem "b" (div ($gw.memoryBytesLimit | default 0 | int64) $gwPods)) | int64 -}}
    {{- $reqEph = include "kube-agents.satAdd" (dict "a" $reqEph "b" (div ($gw.ephemeralStorageBytesRequest | default 0 | int64) $gwPods)) | int64 -}}
    {{- $limEph = include "kube-agents.satAdd" (dict "a" $limEph "b" (div ($gw.ephemeralStorageBytesLimit | default 0 | int64) $gwPods)) | int64 -}}
    {{- $surgeCpuReq = max $surgeCpuReq (div ($gw.cpuMillisRequest | default 0 | int64) $gwPods) -}}
    {{- $surgeCpuLim = max $surgeCpuLim (div ($gw.cpuMillisLimit | default 0 | int64) $gwPods) -}}
    {{- $surgeMemReq = max $surgeMemReq (div ($gw.memoryBytesRequest | default 0 | int64) $gwPods) -}}
    {{- $surgeMemLim = max $surgeMemLim (div ($gw.memoryBytesLimit | default 0 | int64) $gwPods) -}}
    {{- $surgeEphReq = max $surgeEphReq (div ($gw.ephemeralStorageBytesRequest | default 0 | int64) $gwPods) -}}
    {{- $surgeEphLim = max $surgeEphLim (div ($gw.ephemeralStorageBytesLimit | default 0 | int64) $gwPods) -}}
  {{- end -}}
  {{- /* Claims are release-scoped rather than per-replica, so they are not multiplied.
         The totals include the NATS bus's JetStream claims, one per server; busClaims
         and busClaimBytesRequest say how many and how much, so that busReplicas: 1
         (above) can count one of them. */ -}}
  {{- $storage := (index $op "storage") | default dict -}}
  {{- $claims := $storage.persistentVolumeClaims | default 0 | int64 -}}
  {{- $bytes := $storage.storageBytesRequest | default 0 | int64 -}}
  {{- $busClaims := $storage.busClaims | default 0 | int64 -}}
  {{- if and $busOne (gt $busClaims (int64 1)) -}}
    {{- $claims = sub $claims (sub $busClaims (int64 1)) -}}
    {{- $bytes = sub $bytes (mul (div ($storage.busClaimBytesRequest | default 0 | int64) $busClaims) (sub $busClaims (int64 1))) -}}
  {{- end -}}
  {{- $reqPvc = add $reqPvc $claims -}}
  {{- $reqStorage = add $reqStorage $bytes -}}
  {{- /* platformAgent.storage.size resizes the agent's data claim and the sandbox's data
         claim together, and footprint.yaml counts each of them at the operator default.
         So each claim moves by (size - default): dataClaims x the difference, which is
         negative for a size below the default. Absent keys mean a footprint.yaml from
         before them, which would leave the claims at the default in silence.
         satMul/satAdd, as above: parseBytes clamps an oversized size to MaxInt64,
         and dataClaims times that would wrap the total negative. Both take a
         negative delta. */ -}}
  {{- $storageValues := .Values.platformAgent.storage | default dict -}}
  {{- if or $storageValues.size $storageValues.expectedClusterProfiles -}}
    {{- if not (and (hasKey $storage "dataClaims") (hasKey $storage "dataClaimBytesRequest")) -}}
      {{- fail "quota preflight: footprint.yaml has no dataClaims or dataClaimBytesRequest, so platformAgent.storage.size and platformAgent.storage.expectedClusterProfiles cannot be counted. Reinstall from an intact chart, or set quotaPreflight.enabled=false to skip the check." -}}
    {{- end -}}
    {{- $defaultBytes := $storage.dataClaimBytesRequest | int64 -}}
    {{- $sizedBytes := $defaultBytes -}}
    {{- with $storageValues.size -}}
      {{- $sizedBytes = include "kube-agents.parseBytes" . | int64 -}}
    {{- end -}}
    {{- $dataClaimDelta := sub $sizedBytes $defaultBytes -}}
    {{- $reqStorage = include "kube-agents.satAdd" (dict "a" $reqStorage "b" (include "kube-agents.satMul" (dict "a" ($storage.dataClaims | int64) "b" $dataClaimDelta))) | int64 -}}
    {{- /* expectedClusterProfiles raises the agent's claim alone, to at least base +
           N x per-profile rounded up to whole GiB: the operator's dataVolumeBaseSize and
           perClusterProfileStorage, which tests/test_chart_expected_cluster_profiles.py
           pins equal to these. */ -}}
    {{- with $storageValues.expectedClusterProfiles -}}
      {{- $gib := 1073741824 -}}
      {{- $need := add 8589934592 (mul (. | int64) 419430400) -}}
      {{- $formula := mul (div (add $need (sub $gib 1)) $gib) $gib -}}
      {{- if gt $formula $sizedBytes -}}
        {{- $reqStorage = include "kube-agents.satAdd" (dict "a" $reqStorage "b" (sub $formula $sizedBytes)) | int64 -}}
      {{- end -}}
    {{- end -}}
  {{- end -}}
{{- end -}}

{{- $out := dict
      "pods" $reqPods
      "requestsCpu" $reqCpu "limitsCpu" $limCpu
      "requestsMemory" $reqMem "limitsMemory" $limMem
      "requestsEphemeral" $reqEph "limitsEphemeral" $limEph
      "persistentVolumeClaims" $reqPvc "requestsStorage" $reqStorage
      "surgeRequestsCpu" $surgeCpuReq "surgeLimitsCpu" $surgeCpuLim
      "surgeRequestsMemory" $surgeMemReq "surgeLimitsMemory" $surgeMemLim
      "surgeRequestsEphemeral" $surgeEphReq "surgeLimitsEphemeral" $surgeEphLim
      "chartSurgePods" $chartSurgePods
      "scopePublisherPods" $spPods
      "scopePublisherCountedBefore" $spCountedBefore
      "scopePublisherRequestsCpu" $spReqCpu "scopePublisherLimitsCpu" $spLimCpu
      "scopePublisherRequestsMemory" $spReqMem "scopePublisherLimitsMemory" $spLimMem
      "maxSessions" (include "kube-agents.clampInt64" ($session.maxSessions | default 0) | int64)
      "sessionPods" (include "kube-agents.clampInt64" ($session.pods | default 0) | int64)
      "sessionRequestsCpu" (include "kube-agents.clampInt64" ($session.requestsCpu | default 0) | int64) "sessionLimitsCpu" (include "kube-agents.clampInt64" ($session.limitsCpu | default 0) | int64)
      "sessionRequestsMemory" (include "kube-agents.clampInt64" ($session.requestsMemory | default 0) | int64) "sessionLimitsMemory" (include "kube-agents.clampInt64" ($session.limitsMemory | default 0) | int64)
      "sessionRequestsEphemeral" (include "kube-agents.clampInt64" ($session.requestsEphemeral | default 0) | int64) "sessionLimitsEphemeral" (include "kube-agents.clampInt64" ($session.limitsEphemeral | default 0) | int64)
-}}
{{- /* warmSessions only where warm pods run (the session route), so an install without
       them reports what it did before the field. */ -}}
{{- $warmCount := include "kube-agents.clampInt64" ($session.warmSessions | default 0) | int64 -}}
{{- if gt $warmCount 0 -}}
  {{- $_ := set $out "warmSessions" $warmCount -}}
{{- end -}}
{{- $out | toJson -}}
{{- end }}

{{- /* Whether the hard quota check counts the session pods at the cap. The one switch for
       that decision: the share itself is always computed and reported (the session* keys
       of kube-agents.quotaRequirements), and the installer's summary prints it either way. */ -}}
{{- define "kube-agents.quotaCountsSessions" -}}
true
{{- end }}

{{- /* The session pods' quota share at the cap, as JSON: maxSessions and the totals, keyed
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
       the install can run. Takes the root context. */ -}}
{{- define "kube-agents.quotaSessionShare" -}}
{{- $footprint := .Files.Get "files/footprint.yaml" | fromYaml -}}
{{- $pod := index ((index $footprint "operatorRenderedPerReplica") | default dict) "sessionPod" | default dict -}}
{{- if not $pod -}}
  {{- fail "quota preflight: footprint.yaml has no operatorRenderedPerReplica.sessionPod entry, so the session pods cannot be sized. Reinstall from an intact chart, or set quotaPreflight.enabled=false to skip the check." -}}
{{- end -}}
{{- $tuning := ((.Values.platformAgent | default dict).harness | default dict).tuning | default dict -}}
{{- /* The installer summary in NOTES.txt and the preflight can render before the CR
       template, so a malformed override must fail here naming its key, not in the
       quantity parsers below with "please report it". */ -}}
{{- include "kube-agents.sessionResourcesCheck" (dict "resources" $tuning.sessionResources "prefix" "platformAgent.harness.tuning.sessionResources") -}}
{{- $count := $pod.maxSessionsDefault | int64 -}}
{{- if and (hasKey $tuning "maxSessions") (not (kindIs "invalid" $tuning.maxSessions)) -}}
  {{- $count = $tuning.maxSessions | int64 -}}
{{- end -}}
{{- $warmDefault := 1 -}}
{{- $warm := $warmDefault | int64 -}}
{{- if and (hasKey $tuning "warmSessions") (not (kindIs "invalid" $tuning.warmSessions)) -}}
  {{- $warm = $tuning.warmSessions | int64 -}}
{{- end -}}
{{- /* The route an unset defaultRoute means: the operator's default (an unset
       spec.harness.tuning.defaultRoute resolves to platform, a2aSpecDefaultRoute). Warm pods
       run only on the session route, so anywhere else they add nothing here. */ -}}
{{- $routeDefault := "platform" -}}
{{- if ne (toString ($tuning.defaultRoute | default $routeDefault)) "session" -}}
  {{- $warm = 0 -}}
{{- end -}}
{{- $warm = max 0 (min $warm (sub $count 1)) | int64 -}}
{{- $total := include "kube-agents.satAdd" (dict "a" $count "b" $warm) | int64 -}}
{{- $override := include "kube-agents.resourcesOverrideQuantities" ($tuning.sessionResources | default dict) | fromJson -}}
{{- $oReq := (index $override "requests") | default dict -}}
{{- $oLim := (index $override "limits") | default dict -}}
{{- /* ResolveSessionResources (k8s-operator/api/v1alpha1), key by key: a key counts as
       set only as a positive quantity, so zero or a negative one (a CR typo the gateway
       would refuse at start) keeps its default. Negative is read off the sign before
       parsing, since the quantity parsers take no sign. */ -}}
{{- $set := dict -}}
{{- /* The memory limit's default follows the install's kubectl cost tier (#6988): the
       operator's kubectlCostTier reads spec.deployment.env's first literal
       KUBEAGENTS_KUBECTL_COST_TIER entry, trimmed and lowercased, and on "fleet" the session
       pod's limit defaults to the footprint's memoryBytesLimitFleet
       (ResolveSessionResourcesForTier). An entry with a valueFrom is never read; an empty
       valueFrom counts as none, since the CR template drops it. */ -}}
{{- $memoryLimit := $pod.memoryBytesLimit | int64 -}}
{{- $tier := "" -}}
{{- $tierSeen := false -}}
{{- range $e := (((.Values.platformAgent | default dict).deployment | default dict).env | default list) -}}
  {{- if and (not $tierSeen) (kindIs "map" $e) (eq (toString (index $e "name")) "KUBEAGENTS_KUBECTL_COST_TIER") (not (index $e "valueFrom")) -}}
    {{- $tierSeen = true -}}
    {{- $tier = lower (trim (toString (index $e "value" | default ""))) -}}
  {{- end -}}
{{- end -}}
{{- if eq $tier "fleet" -}}
  {{- if not (hasKey $pod "memoryBytesLimitFleet") -}}
    {{- fail "quota preflight: footprint.yaml's sessionPod has no memoryBytesLimitFleet, so a fleet-tier install's session pods cannot be sized. Reinstall from an intact chart, or set quotaPreflight.enabled=false to skip the check." -}}
  {{- end -}}
  {{- $memoryLimit = $pod.memoryBytesLimitFleet | int64 -}}
{{- end -}}
{{- $figures := dict "requests.cpu" ($pod.cpuMillisRequest | int64) "limits.cpu" ($pod.cpuMillisLimit | int64) "requests.memory" ($pod.memoryBytesRequest | int64) "limits.memory" $memoryLimit -}}
{{- range $side, $sideOverride := dict "requests" $oReq "limits" $oLim -}}
  {{- range $resource := list "cpu" "memory" -}}
    {{- $raw := index $sideOverride $resource -}}
    {{- if and $raw (not (hasPrefix "-" (toString $raw))) -}}
      {{- $v := 0 -}}
      {{- if eq $resource "cpu" -}}
        {{- $v = include "kube-agents.parseCpuMillis" $raw | int64 -}}
      {{- else -}}
        {{- $v = include "kube-agents.parseBytes" $raw | int64 -}}
      {{- end -}}
      {{- if gt $v 0 -}}
        {{- $_ := set $figures (printf "%s.%s" $side $resource) $v -}}
        {{- $_ := set $set (printf "%s.%s" $side $resource) true -}}
      {{- end -}}
    {{- end -}}
  {{- end -}}
{{- end -}}
{{- /* Then, per resource, a request above its limit: with the request set and the limit
       not, the limit rises to the request (requests.memory: 4Gi alone runs 4Gi/4Gi);
       otherwise the request drops to the limit (limits.memory: 256Mi alone runs
       256Mi/256Mi). */ -}}
{{- range $resource := list "cpu" "memory" -}}
  {{- $req := index $figures (printf "requests.%s" $resource) | int64 -}}
  {{- $lim := index $figures (printf "limits.%s" $resource) | int64 -}}
  {{- if gt $req $lim -}}
    {{- if and (hasKey $set (printf "requests.%s" $resource)) (not (hasKey $set (printf "limits.%s" $resource))) -}}
      {{- $_ := set $figures (printf "limits.%s" $resource) $req -}}
    {{- else -}}
      {{- $_ := set $figures (printf "requests.%s" $resource) $lim -}}
    {{- end -}}
  {{- end -}}
{{- end -}}
{{- $cpuReq := index $figures "requests.cpu" | int64 -}}
{{- $cpuLim := index $figures "limits.cpu" | int64 -}}
{{- $memReq := index $figures "requests.memory" | int64 -}}
{{- $memLim := index $figures "limits.memory" | int64 -}}
{{- $ephReq := $pod.ephemeralStorageBytesRequest | int64 -}}
{{- $ephLim := $pod.ephemeralStorageBytesLimit | int64 -}}
{{- /* On GKE Autopilot the pod is admitted at Autopilot's figures, not the gateway's, and
       a namespace ResourceQuota counts what is admitted. The requests are modeled as the
       rest of this file models Autopilot, without Pod bursting: each CPU request rounds up
       to a multiple of 250m, 250m at least; a memory request is 512Mi at least; and the
       pair is held inside Autopilot's 1 to 6.5 GiB per vCPU, memory raised for a large CPU
       request and CPU raised for a large memory request, as Autopilot raises them. With
       bursting the minimums are lower, so the requests over-count there. The limits are
       the resolved limits, each raised to its request: without bursting Autopilot sets them
       equal to the requests, below this, and with bursting it keeps them, so counting the
       larger is the safe side either way, as the credential proxy's limits are counted. */ -}}
{{- if include "kube-agents.gkeAutopilot" . -}}
  {{- /* In float64, rounded up and clamped like satAdd and satMul, so an oversized
         override saturates rather than wrapping, and no step truncates before the
         round-up. 1.625 GiB (1744830464 bytes) is one 250m step at 6.5 GiB per vCPU. */ -}}
  {{- $cpuReq = max (include "kube-agents.clampInt64" (mulf (ceil (divf (float64 $cpuReq) 250.0)) 250.0) | int64) 250 | int64 -}}
  {{- $memReq = max $memReq 536870912 | int64 -}}
  {{- /* At least 1 GiB per vCPU. */ -}}
  {{- $memFloor := include "kube-agents.clampInt64" (ceil (divf (mulf (float64 $cpuReq) 1073741824.0) 1000.0)) | int64 -}}
  {{- $memReq = max $memReq $memFloor | int64 -}}
  {{- /* At most 6.5 GiB per vCPU: CPU of at least memory / 6.5 GiB, in 250m steps. */ -}}
  {{- $cpuFloor := include "kube-agents.clampInt64" (mulf (ceil (divf (float64 $memReq) 1744830464.0)) 250.0) | int64 -}}
  {{- $cpuReq = max $cpuReq $cpuFloor | int64 -}}
  {{- $cpuLim = max $cpuLim $cpuReq | int64 -}}
  {{- $memLim = max $memLim $memReq | int64 -}}
{{- end -}}
{{- $perPod := dict "pods" ($pod.pods | default 1 | int64) "requestsCpu" $cpuReq "limitsCpu" $cpuLim "requestsMemory" $memReq "limitsMemory" $memLim "requestsEphemeral" $ephReq "limitsEphemeral" $ephLim -}}
{{- $out := dict "maxSessions" $count -}}
{{- /* Named only where warm pods run, so an install off the session route reads as it did
       before the field. */ -}}
{{- if gt $warm 0 -}}
  {{- $_ := set $out "warmSessions" $warm -}}
{{- end -}}
{{- range $key, $v := $perPod -}}
  {{- $_ := set $out $key (include "kube-agents.satMul" (dict "a" $v "b" $total) | int64) -}}
{{- end -}}
{{- $out | toJson -}}
{{- end }}

{{- define "kube-agents.quotaCheckItems" -}}
{{- $ctx := .ctx -}}
{{- $r := .required -}}
{{- /* Every deficient quota, not the first one. `fail` inside the loop reported one quota
       per render, so a namespace with two of them was a patch-and-retry cycle — and the
       whole value of this check is telling the operator what to fix in one pass. */ -}}
{{- $quotaReports := list -}}
{{- range $quota := .items -}}
  {{- $spec := index $quota "spec" | default dict -}}
  {{- $scopes := index $spec "scopes" -}}
  {{- $scopeSelector := index $spec "scopeSelector" -}}
  {{- /* A quota a PlatformAgent owns is the operator's session-pod bound
         (pods: maxSessions plus a headroom, buildA2ASessionQuota), which it puts back on every
         reconcile (server-side apply), so a patch printed against it would be reverted and the
         upgrade refused again. Its size is spec.harness.tuning.maxSessions's to raise, and the
         headroom's to cover the release (gke-labs#3848), not this check's to diagnose. */ -}}
  {{- $operatorOwned := false -}}
  {{- range $ref := (index ($quota.metadata | default dict) "ownerReferences" | default list) -}}
    {{- if and (eq (toString $ref.kind) "PlatformAgent") (hasPrefix "kubeagents.x-k8s.io/" (toString $ref.apiVersion)) -}}
      {{- $operatorOwned = true -}}
    {{- end -}}
  {{- end -}}
  {{- if or $scopes $scopeSelector $operatorOwned -}}
    {{- /* Scoped quota: it applies to a subset of pods this template cannot identify, so
           comparing the whole release against it would be wrong in both directions. */ -}}
  {{- else -}}
    {{- $hard := index $spec "hard" | default dict -}}
    {{- $status := index $quota "status" | default dict -}}
    {{- $used := index $status "used" | default dict -}}
    {{- $shortfalls := list -}}
    {{- $patchEntries := list -}}
    {{- $constrainsEphemeral := false -}}

    {{- range $key, $hardRaw := $hard -}}
      {{- if or (eq $key "limits.ephemeral-storage") (eq $key "requests.ephemeral-storage") (eq $key "ephemeral-storage") -}}
        {{- $constrainsEphemeral = true -}}
      {{- end -}}
      {{- $req := 0 -}}
      {{- /* Named $surgeRoom rather than the fencepost name used by
             kube-agents.rollingUpdateFenceposts: tests/test_deployments_rollout_quota.py
             scans this whole file for an unguarded reassignment of that name, which would be
             a rollingUpdate fencepost pinned for every install. This is a different quantity
             — the headroom the remediation patch leaves — and sharing the name would make
             that check unreadable. */ -}}
      {{- $surgeRoom := 0 -}}
      {{- $isCpu := false -}}
      {{- $isBytes := false -}}
      {{- $isCount := false -}}
      {{- /* Claim-shaped keys. A PersistentVolumeClaim outlives the release that created it:
             the shell StatefulSet sets persistentVolumeClaimRetentionPolicy Retain/Retain, so
             `helm uninstall` leaves its claims behind and they appear in `used` on the next
             install — claims this release will reuse by name rather than create again.
             Charging them twice refused a reinstall into a namespace sized exactly for the
             release, and the patch it printed asked for 50% more claims than the release
             will ever hold. `hard` still has to fit the release, which is the comparison
             that catches a quota genuinely too small. */ -}}
      {{- $isClaimShaped := false -}}

      {{- if eq $key "limits.cpu" -}}
        {{- $req = int64 $r.limitsCpu -}}
        {{- $surgeRoom = int64 $r.surgeLimitsCpu -}}
        {{- $isCpu = true -}}
      {{- else if or (eq $key "requests.cpu") (eq $key "cpu") -}}
        {{- $req = int64 $r.requestsCpu -}}
        {{- $surgeRoom = int64 $r.surgeRequestsCpu -}}
        {{- $isCpu = true -}}
      {{- else if eq $key "limits.memory" -}}
        {{- $req = int64 $r.limitsMemory -}}
        {{- $surgeRoom = int64 $r.surgeLimitsMemory -}}
        {{- $isBytes = true -}}
      {{- else if or (eq $key "requests.memory") (eq $key "memory") -}}
        {{- $req = int64 $r.requestsMemory -}}
        {{- $surgeRoom = int64 $r.surgeRequestsMemory -}}
        {{- $isBytes = true -}}
      {{- else if eq $key "limits.ephemeral-storage" -}}
        {{- $req = int64 $r.limitsEphemeral -}}
        {{- /* A surge Pod brings its ephemeral storage with it, same as its CPU and memory. */ -}}
        {{- $surgeRoom = int64 $r.surgeLimitsEphemeral -}}
        {{- $isBytes = true -}}
      {{- else if or (eq $key "requests.ephemeral-storage") (eq $key "ephemeral-storage") -}}
        {{- $req = int64 $r.requestsEphemeral -}}
        {{- $surgeRoom = int64 $r.surgeRequestsEphemeral -}}
        {{- $isBytes = true -}}
      {{- else if or (eq $key "requests.storage") (eq $key "storage") -}}
        {{- $req = int64 $r.requestsStorage -}}
        {{- /* No surge room: a surge Pod mounts the existing claim rather than creating one. */ -}}
        {{- $isBytes = true -}}
        {{- $isClaimShaped = true -}}
      {{- else if or (eq $key "pods") (eq $key "count/pods") -}}
        {{- $req = int64 $r.pods -}}
        {{- /* One surge Pod, for the same reason as the CPU and memory surge. */ -}}
        {{- $surgeRoom = 1 -}}
        {{- $isCount = true -}}
      {{- else if or (eq $key "persistentvolumeclaims") (eq $key "count/persistentvolumeclaims") -}}
        {{- $req = int64 $r.persistentVolumeClaims -}}
        {{- $isCount = true -}}
        {{- $isClaimShaped = true -}}
      {{- end -}}

      {{- if or $isCpu $isBytes $isCount -}}
        {{- $hardVal := 0 -}}
        {{- $usedVal := 0 -}}
        {{- if $isCpu -}}
          {{- $hardVal = include "kube-agents.parseCpuMillis" $hardRaw | int64 -}}
          {{- $usedVal = include "kube-agents.parseCpuMillis" (index $used $key | default "0") | int64 -}}
        {{- else if $isBytes -}}
          {{- $hardVal = include "kube-agents.parseBytes" $hardRaw | int64 -}}
          {{- $usedVal = include "kube-agents.parseBytes" (index $used $key | default "0") | int64 -}}
        {{- else if $isCount -}}
          {{- $hardVal = include "kube-agents.parseCount" $hardRaw | int64 -}}
          {{- $usedVal = include "kube-agents.parseCount" (index $used $key | default "0") | int64 -}}
        {{- end -}}

        {{- $availVal := sub $hardVal $usedVal -}}
        {{- $failed := false -}}
        {{- $reason := "" -}}

        {{- if lt $hardVal $req -}}
          {{- $failed = true -}}
          {{- $reason = "quota hard capacity is less than required" -}}
        {{- else if and $ctx.Release.IsInstall (not $isClaimShaped) (lt $availVal $req) -}}
          {{- $failed = true -}}
          {{- $reason = "available headroom (hard - used) is less than required for fresh install" -}}
        {{- end -}}

        {{- if $failed -}}
          {{- $patchTarget := 0 -}}
          {{- if and $ctx.Release.IsInstall (not $isClaimShaped) -}}
            {{- /* used + required + one surge Pod. Exactly used+required fits the release at
                   rest and then stalls its first rolling update. */ -}}
            {{- $patchTarget = add $usedVal $req $surgeRoom -}}
          {{- else -}}
            {{- /* On upgrade — and for claim-shaped keys on install, where retained PVCs from a
                   previous install may already sit in `used` — adding `used` asks for the
                   release twice: a release needing 6 pods with 4 running was told to patch to
                   11 where 7 does, and a 22Gi claim requirement with 22Gi retained asked for
                   44Gi. What a neighbouring workload holds is in `used` too and cannot be told
                   apart from the release's own, so this is the release's need plus a surge Pod
                   — right in a namespace the release has to itself, and short by the neighbours'
                   share in one it does not. */ -}}
            {{- $patchTarget = add $req $surgeRoom -}}
          {{- end -}}
          {{- $reqFormatted := "" -}}
          {{- $hardFormatted := "" -}}
          {{- $availFormatted := "" -}}
          {{- $patchVal := "" -}}
          {{- if $isCpu -}}
            {{- $reqFormatted = include "kube-agents.formatCpu" $req -}}
            {{- $hardFormatted = include "kube-agents.formatCpu" $hardVal -}}
            {{- $availFormatted = include "kube-agents.formatCpu" $availVal -}}
            {{- $patchVal = include "kube-agents.formatCpu" $patchTarget -}}
          {{- else if $isBytes -}}
            {{- $reqFormatted = include "kube-agents.formatBytesApprox" $req -}}
            {{- /* The quota's own spelling, not a re-rendering of it: `hard 10G` is what
                   `kubectl describe resourcequota` shows, so echoing it verbatim is both
                   shorter and easier to match up than any unit this could pick. */ -}}
            {{- $hardFormatted = toString $hardRaw -}}
            {{- $availFormatted = include "kube-agents.formatBytesApprox" $availVal -}}
            {{- $patchVal = include "kube-agents.formatBytesCeil" $patchTarget -}}
          {{- else -}}
            {{- $reqFormatted = printf "%d" $req -}}
            {{- $hardFormatted = printf "%d" $hardVal -}}
            {{- $availFormatted = printf "%d" $availVal -}}
            {{- $patchVal = printf "%d" $patchTarget -}}
          {{- end -}}

          {{- $line := printf "  - %s: required %s, hard %s, available %s (%s)" $key $reqFormatted $hardFormatted $availFormatted $reason -}}
          {{- $shortfalls = append $shortfalls $line -}}
          {{- $patchEntries = append $patchEntries (printf "%q:%q" $key $patchVal) -}}
        {{- end -}}
      {{- end -}}
    {{- end -}}

    {{- if gt (len $shortfalls) 0 -}}
      {{- $qName := (index (index $quota "metadata" | default dict) "name") | default "resourcequota" -}}
      {{- $patchBody := printf "{\"spec\":{\"hard\":{%s}}}" (join "," $patchEntries) -}}
      {{- $patchCmd := printf "kubectl patch resourcequota %s -n %s --type=strategic --patch '%s'" $qName $ctx.Release.Namespace $patchBody -}}
      {{- $ephNote := "" -}}
      {{- if $constrainsEphemeral -}}
        {{- $ephNote = printf "\n(a quota constraining ephemeral storage additionally requires a LimitRange in namespace %q providing default requests and limits, because the operator, the minter, the Hindsight API and several operator-rendered containers omit them; without one, pod creation fails with 'must specify requests.ephemeral-storage')" $ctx.Release.Namespace -}}
      {{- end -}}
      {{- /* Name the session share when the totals carry it, so a quota sized for the
             standing release reads why it no longer fits, and what scales it. */ -}}
      {{- if and (eq (include "kube-agents.quotaCountsSessions" $ctx) "true") (gt (include "kube-agents.clampInt64" ($r.sessionPods | default 0) | int64) 0) -}}
        {{- $sessionWhat := "the session pods at the cap" -}}
        {{- $sessionScale := "platformAgent.harness.tuning.maxSessions and sessionResources scale them" -}}
        {{- if gt (include "kube-agents.clampInt64" ($r.warmSessions | default 0) | int64) 0 -}}
          {{- $sessionWhat = "the session pods at the cap and the warm session pods" -}}
          {{- $sessionScale = "platformAgent.harness.tuning.maxSessions, warmSessions and sessionResources scale them" -}}
        {{- end -}}
        {{- $ephNote = printf "%s\n(required includes %s: %d pods, %dm CPU and %dMi memory requested%s; %s)" $ephNote $sessionWhat (include "kube-agents.clampInt64" $r.sessionPods | int64) (include "kube-agents.clampInt64" $r.sessionRequestsCpu | int64) (div (include "kube-agents.clampInt64" $r.sessionRequestsMemory | int64) 1048576) (ternary ", at GKE Autopilot's per-Pod minimums (250m and 512Mi without Pod bursting) where those exceed the configured request" "" (eq (include "kube-agents.gkeAutopilot" $ctx) "true")) $sessionScale -}}
      {{- end -}}
      {{- /* The scope publisher's Job pod, counted on every scope since #7106 (only for a
             scope naming a folder, organization, Shared VPC host or Metrics Scope before), so
             a quota that fit the release before reads what changed. */ -}}
      {{- if gt (int64 ($r.scopePublisherPods | default 0)) 0 -}}
        {{- $spSince := ternary "" ", for every scope since this release; before, only for a scope naming a folder, organization, Shared VPC host or Metrics Scope" (eq (toString $r.scopePublisherCountedBefore) "true") -}}
        {{- $ephNote = printf "%s\n(required includes the scope publisher's Job pod, which the operator starts every 15 minutes wherever the gateway pod policy is on%s: %d pod, %dm CPU and %dMi memory requested, %dm CPU and %dMi memory limit)" $ephNote $spSince (int64 $r.scopePublisherPods) (int64 $r.scopePublisherRequestsCpu) (div (int64 $r.scopePublisherRequestsMemory) 1048576) (int64 $r.scopePublisherLimitsCpu) (div (int64 $r.scopePublisherLimitsMemory) 1048576) -}}
      {{- end -}}
      {{- $report := printf "ResourceQuota %q in namespace %q has insufficient capacity for release %q:\n%s\n\nRemediation: increase the quota with:\n  %s\n(those values leave room for one rollout surge Pod, except for claim counts and storage, which a surge Pod does not add to)%s" $qName $ctx.Release.Namespace $ctx.Release.Name (join "\n" $shortfalls) $patchCmd $ephNote -}}
      {{- $quotaReports = append $quotaReports $report -}}
    {{- end -}}
  {{- end -}}
{{- end -}}
{{- if gt (len $quotaReports) 0 -}}
  {{- fail (printf "%s\n\nor bypass this check with --set quotaPreflight.enabled=false" (join "\n\n" $quotaReports)) -}}
{{- end -}}
{{- end }}

{{/*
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
*/}}
{{- define "kube-agents.footprintPriceRegion" -}}
us-central1
{{- end }}

{{- /* GKE Autopilot general-purpose list prices in that region: per vCPU-hour, per GiB-hour of
       memory, and per GiB-month of balanced persistent disk (pd-balanced, GKE's default
       StorageClass; SSD-backed, but not the pd-ssd class, which costs more). */ -}}
{{- define "kube-agents.footprintPriceCpuPerVcpuHour" -}}
0.0445
{{- end }}

{{- define "kube-agents.footprintPriceMemoryPerGiBHour" -}}
0.0049225
{{- end }}

{{- define "kube-agents.footprintPriceBalancedDiskPerGiBMonth" -}}
0.10
{{- end }}

{{- /* The hours Google bills a month at, so the hourly rates become a monthly figure. */ -}}
{{- define "kube-agents.footprintHoursPerMonth" -}}
730
{{- end }}

{{- /* The GKE cluster management fee, per cluster and per month. */ -}}
{{- define "kube-agents.footprintClusterFeePerMonth" -}}
73
{{- end }}

{{- define "kube-agents.footprintSummary" -}}
{{- $r := include "kube-agents.quotaRequirements" . | fromJson -}}
{{- /* The standing release only: the session pods come and go with conversations, so
       they are reported on their own line and kept out of the figures and the cost,
       whether or not the quota check counts them. */ -}}
{{- $counted := eq (include "kube-agents.quotaCountsSessions" .) "true" -}}
{{- if $counted -}}
  {{- $r = merge (dict
        "requestsCpu" (sub ($r.requestsCpu | int64) (include "kube-agents.clampInt64" $r.sessionRequestsCpu | int64))
        "requestsMemory" (sub ($r.requestsMemory | int64) (include "kube-agents.clampInt64" $r.sessionRequestsMemory | int64))
        "pods" (sub ($r.pods | int64) (include "kube-agents.clampInt64" $r.sessionPods | int64))) $r -}}
{{- end -}}
{{- $bytesPerGiB := 1073741824.0 -}}
{{- $millisPerCore := 1000.0 -}}
{{- $cores := divf (float64 $r.requestsCpu) $millisPerCore -}}
{{- $memoryGiB := divf (float64 $r.requestsMemory) $bytesPerGiB -}}
{{- $diskGiB := divf (float64 $r.requestsStorage) $bytesPerGiB -}}
{{- $cpuRate := include "kube-agents.footprintPriceCpuPerVcpuHour" . | float64 -}}
{{- $memoryRate := include "kube-agents.footprintPriceMemoryPerGiBHour" . | float64 -}}
{{- $diskRate := include "kube-agents.footprintPriceBalancedDiskPerGiBMonth" . | float64 -}}
{{- $hours := include "kube-agents.footprintHoursPerMonth" . | float64 -}}
{{- $clusterFee := include "kube-agents.footprintClusterFeePerMonth" . | float64 -}}
{{- $cpuCost := mulf $cores $cpuRate $hours -}}
{{- $memoryCost := mulf $memoryGiB $memoryRate $hours -}}
{{- $diskCost := mulf $diskGiB $diskRate -}}
{{- $total := addf $cpuCost $memoryCost $diskCost -}}
Release footprint (standing pod requests, as the quota preflight sums them; the session pods are counted below):
  CPU requests:        {{ printf "%.3f" $cores }} cores
  Memory requests:     {{ printf "%.2f" $memoryGiB }} GiB
  Pods:                {{ int64 $r.pods }}
  Persistent storage:  {{ printf "%.0f" $diskGiB }} GiB over {{ int64 $r.persistentVolumeClaims }} claims (balanced persistent disk on GKE's default StorageClass)
Modeled monthly cost on GKE Autopilot (modeled from {{ include "kube-agents.footprintPriceRegion" . }} list prices, excluding LLM tokens):
  CPU:      {{ printf "%.3f" $cores }} cores x ${{ include "kube-agents.footprintPriceCpuPerVcpuHour" . }}/vCPU-hour x {{ include "kube-agents.footprintHoursPerMonth" . }} hours = ${{ printf "%.2f" $cpuCost }}
  Memory:   {{ printf "%.2f" $memoryGiB }} GiB x ${{ include "kube-agents.footprintPriceMemoryPerGiBHour" . }}/GiB-hour x {{ include "kube-agents.footprintHoursPerMonth" . }} hours = ${{ printf "%.2f" $memoryCost }}
  Disk:     {{ printf "%.0f" $diskGiB }} GiB x ${{ include "kube-agents.footprintPriceBalancedDiskPerGiBMonth" . }}/GiB-month = ${{ printf "%.2f" $diskCost }}
  Total:    ${{ printf "%.2f" $total }}/month, plus the ${{ printf "%.2f" $clusterFee }}/month GKE cluster fee (per cluster, noted separately)
{{- if gt (int64 $r.sessionPods) 0 }}
  Not in these figures or the cost: the session pods, one per delegation or /session conversation. At the cap of {{ int64 $r.maxSessions }}{{ if gt (int64 ($r.warmSessions | default 0)) 0 }}, with {{ int64 $r.warmSessions }} warm,{{ end }} they request {{ printf "%.3f" (divf (float64 $r.sessionRequestsCpu) $millisPerCore) }} cores and {{ printf "%.2f" (divf (float64 $r.sessionRequestsMemory) $bytesPerGiB) }} GiB over {{ int64 $r.sessionPods }} pods{{ if $counted }}, which the quota preflight adds to the figures above{{ else }}, which a namespace ResourceQuota needs room for too{{ end }}{{ if include "kube-agents.gkeAutopilot" . }}, at GKE Autopilot's per-Pod minimums (250m and 512Mi without Pod bursting) where those exceed the configured request{{ end }}. The A2A workloads, the NATS bus and its JetStream claims among them, are in the figures above.
{{- else }}
  The A2A workloads, the NATS bus and its JetStream claims among them, are in the figures above.
{{- end }}
{{- end }}

{{- define "kube-agents.quotaPreflight" -}}
{{- if .Values.quotaPreflight.enabled -}}
{{- $rawQuotas := lookup "v1" "ResourceQuota" .Release.Namespace "" -}}
{{- $quotas := $rawQuotas | default dict -}}
{{- $items := list -}}
{{- if kindIs "map" $quotas -}}
  {{- $items = index $quotas "items" | default list -}}
{{- end -}}
{{- if gt (len $items) 0 -}}
  {{- $required := include "kube-agents.quotaRequirements" . | fromJson -}}
  {{- include "kube-agents.quotaCheckItems" (dict "ctx" . "items" $items "required" $required) -}}
{{- end -}}
{{- end -}}
{{- end }}
