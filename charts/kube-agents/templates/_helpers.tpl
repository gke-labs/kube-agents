{{/* Developer notes for the defines in this file are in ../docs/helpers.md, keyed by define name: the comments were moved there so the chart Helm stores per release stays small (#8800). */}}
{{/* doc: docs/helpers.md#kube-agentschart */}}
{{- define "kube-agents.chart" -}}
{{ printf "%s-%s" .Chart.Name .Chart.Version | replace "+" "_" | trunc 63 | trimSuffix "-" }}
{{- end }}

{{/* doc: docs/helpers.md#kube-agentslabels */}}
{{- define "kube-agents.labels" -}}
helm.sh/chart: {{ include "kube-agents.chart" . }}
app.kubernetes.io/managed-by: {{ .Release.Service }}
app.kubernetes.io/instance: {{ .Release.Name }}
app.kubernetes.io/part-of: kube-agents
app.kubernetes.io/version: {{ .Chart.AppVersion | quote }}
{{- end }}

{{/* doc: docs/helpers.md#kube-agentsimageregistry */}}
{{- define "kube-agents.imageRegistry" -}}
{{- (.Values.global | default dict).imageRegistry | default "" | trimSuffix "/" -}}
{{- end }}

{{/* doc: docs/helpers.md#kube-agentsthirdpartyimageregistry */}}
{{- define "kube-agents.thirdPartyImageRegistry" -}}
{{- $g := .Values.global | default dict -}}
{{- ($g.thirdPartyImageRegistry | default "") | trimSuffix "/" -}}
{{- end }}

{{/* doc: docs/helpers.md#kube-agentsimagepullsecretname */}}
{{- define "kube-agents.imagePullSecretName" -}}
{{- if kindIs "string" . -}}
{{ required "global.imagePullSecrets: an entry cannot be an empty Secret name" . }}
{{- else if kindIs "map" . -}}
{{ required (printf "global.imagePullSecrets: a map entry needs a non-empty `name`; this one has keys [%s]" (join " " (keys .))) .name }}
{{- else -}}
{{ fail (printf "global.imagePullSecrets entries must be a Secret name or {name: <secret>}, got a %s" (kindOf .)) }}
{{- end -}}
{{- end }}

{{/* doc: docs/helpers.md#kube-agentsimagepullsecrets */}}
{{- define "kube-agents.imagePullSecrets" -}}
{{- with (.Values.global | default dict).imagePullSecrets -}}
imagePullSecrets:
{{- range . }}
  - name: {{ include "kube-agents.imagePullSecretName" . | quote }}
{{- end }}
{{- end }}
{{- end }}

{{/* doc: docs/helpers.md#kube-agentsimagepullsecretnames */}}
{{- define "kube-agents.imagePullSecretNames" -}}
{{- $names := list -}}
{{- range (.Values.global | default dict).imagePullSecrets -}}
{{- $names = append $names (include "kube-agents.imagePullSecretName" .) -}}
{{- end -}}
{{- join "," $names -}}
{{- end }}

{{/* doc: docs/helpers.md#kube-agentsimagerepository */}}
{{- define "kube-agents.imageRepository" -}}
{{- $registry := .registry | default "" | trimSuffix "/" -}}
{{- if $registry -}}
{{- printf "%s/%s" $registry (.repository | splitList "/" | last) -}}
{{- else -}}
{{- .repository -}}
{{- end -}}
{{- end }}

{{/* doc: docs/helpers.md#kube-agentshelpersscriptpinships */}}
{{- define "kube-agents.helpersScriptPinShips" -}}
{{- if and .Values.admissionPolicy.enabled (semverCompare ">=1.30.0-0" .Capabilities.KubeVersion.Version) -}}true{{- end -}}
{{- end }}

{{/* doc: docs/helpers.md#kube-agentsfleetauditpinships */}}
{{- define "kube-agents.fleetAuditPinShips" -}}
{{- if and .Values.admissionPolicy.enabled (semverCompare ">=1.30.0-0" .Capabilities.KubeVersion.Version) -}}true{{- end -}}
{{- end }}

{{/* doc: docs/helpers.md#kube-agentshelpersscriptpaths */}}
{{- define "kube-agents.helpersScriptPaths" -}}
{"eod-event-watcher-daily-report":"/opt/kube-agents/scripts/helpers/eod_report_generator.py","listing-none-watch":"/opt/kube-agents/scripts/helpers/listing_none_watch.py","sa-role-watch":"/opt/kube-agents/scripts/helpers/sa_role_watch.py","upgrade-readiness-watch":"/opt/kube-agents/scripts/helpers/upgrade_readiness_watch.py"}
{{- end }}

{{/* doc: docs/helpers.md#kube-agentshelpersscriptbus */}}
{{- define "kube-agents.helpersScriptBus" -}}
[]
{{- end }}

{{/* doc: docs/helpers.md#kube-agentshelpersscriptbusallowed */}}
{{- define "kube-agents.helpersScriptBusAllowed" -}}
[]
{{- end }}

{{/* doc: docs/helpers.md#kube-agentshelpersscriptbusrequiredallowed */}}
{{- define "kube-agents.helpersScriptBusRequiredAllowed" -}}
{{- $allowed := include "kube-agents.helpersScriptBusAllowed" . | fromJsonArray -}}
{{- range $name := include "kube-agents.helpersScriptBus" . | fromJsonArray -}}
{{- if not (has $name $allowed) -}}
{{- fail (printf "kube-agents.helpersScriptBus requires %s, which kube-agents.helpersScriptBusAllowed doesn't allow: a name may be required in release R only if release R-1's policy already admits bus on it, so allow it one release before requiring it" $name) -}}
{{- end -}}
{{- end -}}
{{- end }}

{{/* doc: docs/helpers.md#kube-agentshelpersprofileships */}}
{{- define "kube-agents.helpersProfileShips" -}}
{{- if and .Values.platformAgent.enabled .Values.profiles .Values.profiles.helpers .Values.profiles.helpers.enabled -}}true{{- end -}}
{{- end }}

{{/* doc: docs/helpers.md#kube-agentsprofilepins */}}
{{- define "kube-agents.profilePins" -}}
{{- include "kube-agents.helpersScriptBusRequiredAllowed" . -}}
{{- $pins := dict -}}
{{- $_ := set $pins "helpers" (dict
  "admissionPolicy" (eq (include "kube-agents.helpersScriptPinShips" .) "true")
  "profileShips" (eq (include "kube-agents.helpersProfileShips" .) "true")
  "images" (include "kube-agents.helpersProfileImageRepositories" . | fromJson)
  "scriptsOnly" true
  "tools" "none"
  "scriptPaths" (include "kube-agents.helpersScriptPaths" . | fromJson)
  "scriptBus" (include "kube-agents.helpersScriptBus" . | fromJsonArray)
  "scriptBusAllowed" (include "kube-agents.helpersScriptBusAllowed" . | fromJsonArray)) -}}
{{- $_ := set $pins "fleet-audit" (dict
  "admissionPolicy" (eq (include "kube-agents.fleetAuditPinShips" .) "true")
  "images" (include "kube-agents.fleetAuditProfileImageRepositories" . | fromJson)) -}}
{{- $pins | toJson -}}
{{- end }}

{{/* doc: docs/helpers.md#kube-agentsthirdpartyimage */}}
{{- define "kube-agents.thirdPartyImage" -}}
{{- $registry := include "kube-agents.thirdPartyImageRegistry" .root -}}
{{- $tag := ternary (.tag | int64 | toString) (toString .tag) (kindIs "float64" .tag) -}}
{{- if $registry -}}
{{- printf "%s/%s:%s" $registry (.name | default (.repository | splitList "/" | last)) ($tag | splitList "@" | first) -}}
{{- else -}}
{{- printf "%s:%s" .repository $tag -}}
{{- end -}}
{{- end }}

{{/* doc: docs/helpers.md#kube-agentsprofileimage */}}
{{- define "kube-agents.profileImage" -}}
{{- $r := .root -}}
{{- $name := .name -}}
{{- $registry := include "kube-agents.imageRegistry" $r -}}
{{- $repo := include "kube-agents.imageRepository" (dict "repository" .repository "registry" $registry) -}}
{{- $defaultTag := ($r.Values.platformAgent.deployment.image.tag | default $r.Chart.AppVersion) | toString -}}
{{- $tag := (.tag | default $defaultTag) | toString -}}
{{- $out := dict "ref" (printf "%s:%s" $repo $tag) "pinned" false "reason" "" -}}
{{- $digests := ($r.Files.Get "release-digests.yaml" | fromYaml) | default dict -}}
{{- $images := $digests.images | default dict -}}
{{- if not (kindIs "map" $images) -}}{{- $images = dict -}}{{- end -}}
{{- $digest := (index $images $name | default "") | toString -}}
{{- $g := $r.Values.global | default dict -}}
{{- $keep := true -}}
{{- if hasKey $g "imageRegistryKeepsDigest" -}}{{- $keep = $g.imageRegistryKeepsDigest -}}{{- end -}}
{{- if not $images -}}
{{- $_ := set $out "reason" "this chart records no release digests" -}}
{{- else if ne (toString $digests.appVersion) (toString $r.Chart.AppVersion) -}}
{{- $_ := set $out "reason" "the recorded digests are for another chart version" -}}
{{- else if not (regexMatch "^sha256:[a-f0-9]{64}$" $digest) -}}
{{- $_ := set $out "reason" (printf "no digest is recorded for %s" $name) -}}
{{- else if .tag -}}
{{- $_ := set $out "reason" "the profile sets its own image tag" -}}
{{- else if ne $tag (toString $r.Chart.AppVersion) -}}
{{- $_ := set $out "reason" (printf "the image tag %s is not the chart's appVersion" $tag) -}}
{{- else if ne (toString .repository) (printf "ghcr.io/gke-labs/kube-agents/%s" $name) -}}
{{- $_ := set $out "reason" "the image repository is not the chart's default" -}}
{{- else if and $registry (not $keep) -}}
{{- $_ := set $out "reason" "global.imageRegistry is set and global.imageRegistryKeepsDigest is false" -}}
{{- else -}}
{{- $_ := set $out "ref" (printf "%s:%s@%s" $repo $tag $digest) -}}
{{- $_ := set $out "pinned" true -}}
{{- end -}}
{{- toJson $out -}}
{{- end }}

{{/* doc: docs/helpers.md#kube-agentsprofileimagepin */}}
{{- define "kube-agents.profileImagePin" -}}
{{- $parts := list -}}
{{- range $role, $img := .images -}}
{{- if $img.pinned -}}
{{- $parts = append $parts (printf "%s: pinned by digest" $role) -}}
{{- else -}}
{{- $parts = append $parts (printf "%s: by tag (%s)" $role $img.reason) -}}
{{- end -}}
{{- end -}}
{{- join "; " $parts -}}
{{- end }}

{{/* doc: docs/helpers.md#kube-agentsreleaseimagesibling */}}
{{- define "kube-agents.releaseImageSibling" -}}
{{- $parts := .image | splitList "/" -}}
{{- $ref := last $parts | splitList "@" | first -}}
{{- $tag := "latest" -}}
{{- if contains ":" $ref -}}
{{- $tag = (splitn ":" 2 $ref)._1 -}}
{{- end -}}
{{- join "/" (append (initial $parts) (printf "%s:%s" .name $tag)) -}}
{{- end }}

{{/* doc: docs/helpers.md#kube-agentscleanuphookimage */}}
{{- define "kube-agents.cleanupHookImage" -}}
{{- $image := .Values.platformAgent.cleanupHook.image | default dict -}}
{{- if and $image.repository $image.tag -}}
{{- printf "%s:%v" (include "kube-agents.imageRepository" (dict "repository" $image.repository "registry" (include "kube-agents.thirdPartyImageRegistry" .))) $image.tag -}}
{{- else if or $image.repository $image.tag -}}
{{- fail "platformAgent.cleanupHook.image: set repository and tag together to run the hook on another image, or leave both empty for this release's a2a-worker image" -}}
{{- else -}}
{{- $env := dict -}}
{{- range $e := (.Values.operator.extraEnv | default list) -}}
{{- $e = $e | default dict -}}
{{- $_ := set $env (toString (index $e "name")) (toString (index $e "value" | default "")) -}}
{{- end -}}
{{- $worker := get $env "A2A_WORKER_IMAGE" -}}
{{- if $worker -}}
{{- $worker -}}
{{- else -}}
{{- $operator := printf "%s:%v" (include "kube-agents.imageRepository" (dict "repository" .Values.operator.image.repository "registry" (include "kube-agents.imageRegistry" .))) (.Values.operator.image.tag | default .Chart.AppVersion) -}}
{{- $agent := printf "%s:%v" (include "kube-agents.imageRepository" (dict "repository" .Values.platformAgent.deployment.image.repository "registry" (include "kube-agents.imageRegistry" .))) (.Values.platformAgent.deployment.image.tag | default .Chart.AppVersion) -}}
{{- $discovered := $operator -}}
{{- if hasKey $env "OPERATOR_IMAGE" -}}{{- $operator = get $env "OPERATOR_IMAGE" -}}{{- end -}}
{{- if hasKey $env "PLATFORM_AGENT_IMAGE" -}}{{- $agent = get $env "PLATFORM_AGENT_IMAGE" -}}{{- end -}}
{{- if not (or $operator $agent) -}}{{- $operator = $discovered -}}{{- end -}}
{{- $source := $operator -}}
{{- if and $agent (not (contains ":" ($operator | splitList "/" | last | splitList "@" | first))) -}}
{{- $source = $agent -}}
{{- end -}}
{{- include "kube-agents.releaseImageSibling" (dict "image" $source "name" "a2a-worker") -}}
{{- end -}}
{{- end -}}
{{- end }}

{{/* doc: docs/helpers.md#kube-agentsa2abusimagedefaults */}}
{{- define "kube-agents.a2aBusImageDefaults" -}}
nats:
  repository: docker.io/library/nats
  tag: "2.14.11-alpine@sha256:072b45f71237871f0e79137aadfcf3bec7b43dec8419f8aa3318f54f9b78c055"
natsBox:
  repository: docker.io/natsio/nats-box
  tag: "0.20.2@sha256:5162fca0f56ebe6f78e612e1ded143ce978e088393476033020e6251358dba6f"
configReloader:
  repository: docker.io/natsio/nats-server-config-reloader
  tag: "0.25.0@sha256:24bacde6b844f8875f93424ed153d33b3d9e9367fcccc14b683eb71fab3a4d8c"
prometheusExporter:
  repository: docker.io/natsio/prometheus-nats-exporter
  tag: "0.20.3@sha256:4b8ddc1c86fec360b5cd3d5e1fbc6fb52bdafd5805bba3901cc52926538af255"
{{- end }}

{{/* doc: docs/helpers.md#kube-agentsa2abusimage */}}
{{- define "kube-agents.a2aBusImage" -}}
{{- $defaults := index (include "kube-agents.a2aBusImageDefaults" . | fromYaml) .key -}}
{{- $images := (.root.Values.a2aBus | default dict).images | default dict -}}
{{- $image := index $images .key | default dict -}}
{{- include "kube-agents.thirdPartyImage" (dict "repository" ($image.repository | default $defaults.repository) "tag" ($image.tag | default $defaults.tag) "root" .root) -}}
{{- end }}

{{/* doc: docs/helpers.md#kube-agentsa2abushopimagedefaults */}}
{{- define "kube-agents.a2aBusHopImageDefaults" -}}
- version: "2.11.17"
  name: nats-hop-2-11-17
  repository: docker.io/library/nats
  tag: "2.11.17-alpine@sha256:e4bf19f15fd3218814a4e3c9e0064e1334bd8aa20d5984b9f1a0afd084f8cc00"
- version: "2.12.15"
  name: nats-hop-2-12-15
  repository: docker.io/library/nats
  tag: "2.12.15-alpine@sha256:b270f5e2428354c0335612694d7dd2fb588148e567a5757fdff325ef9c9332e6"
- version: "2.14.11"
  name: nats-hop-2-14-11
  repository: docker.io/library/nats
  tag: "2.14.11-alpine@sha256:072b45f71237871f0e79137aadfcf3bec7b43dec8419f8aa3318f54f9b78c055"
{{- end }}

{{/* doc: docs/helpers.md#kube-agentsa2abushopimages */}}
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

{{/* doc: docs/helpers.md#kube-agentsa2agatewaypodpolicyenabled */}}
{{- define "kube-agents.a2aGatewayPodPolicyEnabled" -}}
{{- if and .Values.admissionPolicy.enabled (semverCompare ">=1.30.0-0" .Capabilities.KubeVersion.Version) -}}
true
{{- end -}}
{{- end }}

{{/* doc: docs/helpers.md#kube-agentsagentschedulecreatorpolicyenabled */}}
{{- define "kube-agents.agentScheduleCreatorPolicyEnabled" -}}
{{- if and .Values.admissionPolicy.enabled (semverCompare ">=1.30.0-0" .Capabilities.KubeVersion.Version) -}}
true
{{- end -}}
{{- end }}

{{/* doc: docs/helpers.md#kube-agentsa2adispatcherjobpolicyenabled */}}
{{- define "kube-agents.a2aDispatcherJobPolicyEnabled" -}}
{{- if and .Values.admissionPolicy.enabled (semverCompare ">=1.30.0-0" .Capabilities.KubeVersion.Version) -}}
{{- if or (not .Release.IsUpgrade) (lookup "apiextensions.k8s.io/v1" "CustomResourceDefinition" "" "dispatchjobtemplates.kubeagents.x-k8s.io") -}}
true
{{- end -}}
{{- end -}}
{{- end }}

{{/* doc: docs/helpers.md#kube-agentsoperatorflagenv */}}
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

{{/* doc: docs/helpers.md#kube-agentsa2anatsexporterrendered */}}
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

{{/* doc: docs/helpers.md#kube-agentsa2abusexporterfromchart */}}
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

{{/* doc: docs/helpers.md#kube-agentswebconsolecrpolicyenabled */}}
{{- define "kube-agents.webConsoleCRPolicyEnabled" -}}
{{- if and .Values.admissionPolicy.enabled (semverCompare ">=1.30.0-0" .Capabilities.KubeVersion.Version) .Values.webConsole.enabled .Values.webConsole.environment.enabled -}}
true
{{- end -}}
{{- end }}

{{/* doc: docs/helpers.md#kube-agentshindsightenabled */}}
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

{{/* doc: docs/helpers.md#kube-agentshindsightadditionalegress */}}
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

{{/* doc: docs/helpers.md#kube-agentsproxyegressrules */}}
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

{{/* doc: docs/helpers.md#kube-agentscidrwithhostprefix */}}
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

{{/* doc: docs/helpers.md#kube-agentsplatformagentpodmonitoring */}}
{{- define "kube-agents.platformAgentPodMonitoring" -}}
{{- include "kube-agents.podMonitoringTriState" (dict "explicit" .Values.platformAgent.podMonitoring "Capabilities" .Capabilities) -}}
{{- end }}

{{- define "kube-agents.litellmPodMonitoring" -}}
{{- include "kube-agents.podMonitoringTriState" (dict "explicit" .Values.litellm.podMonitoring "Capabilities" .Capabilities) -}}
{{- end }}

{{- define "kube-agents.hindsightPodMonitoring" -}}
{{- include "kube-agents.podMonitoringTriState" (dict "explicit" .Values.hindsight.podMonitoring "Capabilities" .Capabilities) -}}
{{- end }}

{{/* doc: docs/helpers.md#kube-agentsnonemptystringmap */}}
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

{{/* doc: docs/helpers.md#kube-agentspodmonitoringtristate */}}
{{- define "kube-agents.podMonitoringTriState" -}}
{{- if kindIs "invalid" .explicit -}}
{{- if .Capabilities.APIVersions.Has "monitoring.googleapis.com/v1/PodMonitoring" -}}
true
{{- end -}}
{{- else if .explicit -}}
true
{{- end -}}
{{- end }}

{{/* doc: docs/helpers.md#kube-agentsplatformagentservicemonitor */}}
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

{{/* doc: docs/helpers.md#kube-agentsplatformagentvmpodscrape */}}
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

{{/* doc: docs/helpers.md#kube-agentsotlpendpoint */}}
{{- define "kube-agents.otlpEndpoint" -}}
{{- (.Values.telemetry | default dict).otlpEndpoint | default "http://opentelemetry-collector.gke-managed-otel.svc.cluster.local:4318" -}}
{{- end }}

{{/* doc: docs/helpers.md#kube-agentsotlpcollectornamespace */}}
{{- define "kube-agents.otlpCollectorNamespace" -}}
{{- if (.Values.telemetry | default dict).collectorNamespace -}}
{{- (.Values.telemetry | default dict).collectorNamespace -}}
{{- else if not (.Values.telemetry | default dict).otlpEndpoint -}}
gke-managed-otel
{{- else if include "kube-agents.otlpEndpointIsClusterLocal" . -}}
{{- index (splitList "." (include "kube-agents.otlpEndpointHost" .)) 1 -}}
{{- else if not .Values.litellm.otel -}}
gke-managed-otel
{{- end -}}
{{- end }}

{{/* doc: docs/helpers.md#kube-agentsotlpendpointhostport */}}
{{- define "kube-agents.otlpEndpointHostPort" -}}
{{- $hostport := (.Values.telemetry | default dict).otlpEndpoint | trimPrefix "https://" | trimPrefix "http://" -}}
{{- splitList "/" $hostport | first -}}
{{- end }}

{{/* doc: docs/helpers.md#kube-agentsotlpendpointhost */}}
{{- define "kube-agents.otlpEndpointHost" -}}
{{- include "kube-agents.otlpEndpointHostPort" . | splitList ":" | first -}}
{{- end }}

{{/* doc: docs/helpers.md#kube-agentsotlpendpointisclusterlocal */}}
{{- define "kube-agents.otlpEndpointIsClusterLocal" -}}
{{- $parts := splitList "." (include "kube-agents.otlpEndpointHost" .) -}}
{{- if or (eq (len $parts) 2) (and (ge (len $parts) 3) (eq (index $parts 2) "svc")) -}}
true
{{- end -}}
{{- end }}

{{/* doc: docs/helpers.md#kube-agentslitellmotlpportcheck */}}
{{- define "kube-agents.litellmOTLPPortCheck" -}}
{{- /* */ -}}
{{- $crAnnotations := .Values.platformAgent.annotations | default dict -}}
{{- $crNetworkPolicy := .Values.platformAgent.networkPolicy | default dict -}}
{{- $operatorOwned := and .Values.platformAgent.enabled .Values.operator.enabled -}}
{{- /* */ -}}
{{- $optOutAnnotation := get $crAnnotations "kubeagents.x-k8s.io/enable-litellm-network-policy" | toString | trim | lower -}}
{{- $crOptOut := and $operatorOwned (or (and (kindIs "bool" $crNetworkPolicy.enabled) (not $crNetworkPolicy.enabled)) (eq $optOutAnnotation "false")) -}}
{{- /* */ -}}
{{- $checkApplies := and .Values.litellm.otel .Values.litellm.networkPolicy (not $crOptOut) -}}
{{- /* */ -}}
{{- $namespaceNamePattern := "^[a-z0-9]([-a-z0-9]{0,61}[a-z0-9])?$" -}}
{{- $namespaceAnnotation := get $crAnnotations "kubeagents.x-k8s.io/otlp-collector-namespace" | toString | trim -}}
{{- if and $checkApplies $operatorOwned $namespaceAnnotation (not (regexMatch $namespaceNamePattern $namespaceAnnotation)) -}}
{{- fail (printf "platformAgent.annotations[\"kubeagents.x-k8s.io/otlp-collector-namespace\"]=%q is not a valid namespace name (a lowercase RFC 1123 label), so the operator would either ignore it or open OTLP egress to a namespace that cannot exist, and the LiteLLM OTLP exporter (litellm.otel=true) would be blocked. Give the collector's namespace name." $namespaceAnnotation) -}}
{{- end -}}
{{- /* */ -}}
{{- $collectorNamespaceValue := (.Values.telemetry | default dict).collectorNamespace | default "" | toString | trim -}}
{{- if and $checkApplies $collectorNamespaceValue (not (regexMatch $namespaceNamePattern $collectorNamespaceValue)) -}}
{{- fail (printf "telemetry.collectorNamespace=%q is not a valid namespace name (a lowercase RFC 1123 label), so the NetworkPolicy would select nothing and the LiteLLM OTLP exporter (litellm.otel=true) would be blocked. Give the collector's namespace name." $collectorNamespaceValue) -}}
{{- end -}}
{{- $collectorNamespace := or $collectorNamespaceValue (and $operatorOwned $namespaceAnnotation) -}}
{{- if and $checkApplies (.Values.telemetry | default dict).otlpEndpoint (not $collectorNamespace) (not (include "kube-agents.otlpEndpointIsClusterLocal" .)) -}}
{{- $endpoint := (.Values.telemetry | default dict).otlpEndpoint -}}
{{- /* */ -}}
{{- if and (contains "://" $endpoint) (not (or (hasPrefix "http://" $endpoint) (hasPrefix "https://" $endpoint))) -}}
{{- fail (printf "telemetry.otlpEndpoint %q must start with http:// or https:// (lowercase): the LiteLLM OTLP exporter (litellm.otel=true) speaks OTLP/HTTP, and the NetworkPolicy render cannot read the port off any other scheme." $endpoint) -}}
{{- end -}}
{{- $hostport := include "kube-agents.otlpEndpointHostPort" . -}}
{{- /* */ -}}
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
{{- /* */ -}}
{{- $rfc1918Prefixes := "10\\.|192\\.168\\.|172\\.(1[6-9]|2[0-9]|3[01])\\." -}}
{{- $operatorOnlyPrefixes := "|169\\.254\\.|100\\.(6[4-9]|[7-9][0-9]|1[01][0-9]|12[0-7])\\." -}}
{{- $exceptedPrefixes := ternary (printf "%s%s" $rfc1918Prefixes $operatorOnlyPrefixes) $rfc1918Prefixes $operatorOwned -}}
{{- $privateIPv4 := regexMatch (printf "^(%s)[0-9]+\\.[0-9]+(\\.[0-9]+)?$" $exceptedPrefixes) $host -}}
{{- /* */ -}}
{{- $privateIPv6 := and $operatorOwned (regexMatch "^\\[(?i:f[cd]|fe[89ab]|ff)" $hostport) -}}
{{- /* */ -}}
{{- $singleLabel := and (not (contains "." $host)) (not (hasPrefix "[" $hostport)) -}}
{{- if or $privateIPv4 $privateIPv6 $singleLabel -}}
{{- $shape := "a single-label host" -}}
{{- if $privateIPv4 -}}{{- $shape = "a private IPv4 address" -}}{{- else if $privateIPv6 -}}{{- $shape = "a private IPv6 address" -}}{{- end -}}
{{- fail (printf "telemetry.otlpEndpoint %q names %s, which litellm-policy's port-443 rule does not reach (it excepts private ranges), so the LiteLLM OTLP exporter (litellm.otel=true) would be blocked. If this is an in-cluster collector, set telemetry.collectorNamespace to its namespace; otherwise give the collector's public host." $endpoint $shape) -}}
{{- end -}}
{{- /* */ -}}
{{- if and (hasPrefix "[" $hostport) (not $operatorOwned) -}}
{{- fail (printf "telemetry.otlpEndpoint %q is an IPv6 literal, and the static litellm-policy's port-443 rule reaches IPv4 destinations only, so the LiteLLM OTLP exporter (litellm.otel=true) would be blocked. Give the collector's hostname, or set litellm.networkPolicy=false if the policy is managed elsewhere." $endpoint) -}}
{{- end -}}
{{- if ne $port "443" -}}
{{- fail (printf "telemetry.otlpEndpoint %q names an external host on port %s, but litellm-policy permits egress to external hosts on port 443 only, so the LiteLLM OTLP exporter (litellm.otel=true) would be blocked. Use a port-443 endpoint, set telemetry.collectorNamespace if the collector is in fact in-cluster, or set litellm.networkPolicy=false if the policy is managed elsewhere." $endpoint $port) -}}
{{- end -}}
{{- end -}}
{{- end }}

{{/* doc: docs/helpers.md#kube-agentsopenaicompatibleegress */}}
{{- define "kube-agents.openaiCompatibleEgress" -}}
{{- $values := .Values.litellm.openaiCompatible | default dict -}}
{{- $apiBase := $values.apiBase | default "" | toString -}}
{{- /* */ -}}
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
{{- /* */ -}}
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
{{- /* */ -}}
{{- $namespace = index $labels 1 -}}
{{- end -}}
{{- end -}}
{{- /* */ -}}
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
{{- /* */ -}}
{{- $privateIPv4 := and $ipv4 (regexMatch "^(10\\.|192\\.168\\.|172\\.(1[6-9]|2[0-9]|3[01])\\.|169\\.254\\.|100\\.(6[4-9]|[7-9][0-9]|1[01][0-9]|12[0-7])\\.)" $host) -}}
{{- /* */ -}}
{{- $serviceHint := "" -}}
{{- if and (not $ipv4) (eq (len $labels) 2) (ne (index $labels 1) "svc") -}}
{{- $serviceHint = printf " If this is an in-cluster Service, write it as <svc>.<ns>.svc (%s.svc)." $host -}}
{{- end -}}
{{- /* */ -}}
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

{{/* doc: docs/helpers.md#kube-agentsopenaicompatiblecidrrefusal */}}
{{- define "kube-agents.openaiCompatibleCIDRRefusal" -}}
{{- /* */ -}}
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
{{- /* */ -}}
{{- if regexMatch "^(0|[1-9][0-9]{0,2})(\\.(0|[1-9][0-9]{0,2})){3}$" $address -}}
{{- $octets := list -}}
{{- range splitList "." $address -}}
{{- $octets = append $octets (atoi .) -}}
{{- end -}}
{{- /* */ -}}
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
{{- /* */ -}}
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

{{/* doc: docs/helpers.md#kube-agentscompactfields */}}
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

{{/* doc: docs/helpers.md#kube-agentslitellmmodel */}}
{{- define "kube-agents.litellmModel" -}}
{{- $provider := .Values.litellm.modelProvider }}
{{- /* */}}
{{- $defaultModels := dict "gemini" "gemini-3.8-flash" "anthropic" "claude-opus-5" "openai" "gpt-5.4" "vertex_ai" "gemini-3.8-flash" "sap" "anthropic--claude-4.5-sonnet" }}
{{- /* */}}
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

{{/* doc: docs/helpers.md#kube-agentslitellmconfig */}}
{{- define "kube-agents.litellmConfig" -}}
{{- /* */}}
{{- $maxTokens := int (.maxTokens | default 0) -}}
{{- /* */}}
{{- /* */}}
{{- $geminiThinkingModelPattern := "^gemini-(2[.]5|[3-9]|(pro|flash|flash-lite)-latest$)" -}}
{{- $geminiThinkingModel := regexMatch $geminiThinkingModelPattern (base .model) -}}
{{- $geminiThoughts := and (or (eq .provider "gemini") (eq .provider "vertex_ai")) $geminiThinkingModel (not .reasoningEffort) -}}
{{- /* */}}
{{- $claude := or (eq .provider "anthropic") (and (eq .provider "vertex_ai") (hasPrefix "claude-" .model)) -}}
{{- $claudeDrop := or $claude (and (eq .provider "sap") (hasPrefix "anthropic--" .model)) -}}
{{- $claudeCache := or $claude (and (eq .provider "openrouter") (hasPrefix "anthropic/claude-" (trimPrefix "~" .model))) -}}
{{- /* */}}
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
{{- /* */}}
{{- $workerStaleSeconds := 120 -}}
{{- $firstChunkAllowanceSeconds := 60 -}}
{{- $gatewayHoldSeconds := mul (add $numRetries 1) $retryAfter -}}
{{- if and (gt $retryAfter 0) (gt (add $gatewayHoldSeconds $firstChunkAllowanceSeconds) $workerStaleSeconds) -}}
{{- fail (printf "litellm.fallback.numRetries %d with retryAfterSeconds %d holds a rate-limited call %ds at the gateway; with %ds for the model's first chunk that crosses the agents' %ds stale-stream bound (stale_timeout_seconds), and the agent would drop the stream before it sees the 429" $numRetries $retryAfter $gatewayHoldSeconds $firstChunkAllowanceSeconds $workerStaleSeconds) -}}
{{- end -}}
{{- /* */}}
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
{{- /* */}}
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
litellm_settings:
  {{- if or .dropParams $fallbackEffort }}
  drop_params: true
  {{- end }}
  callbacks: {{ .callbacks }}
  {{- /* */}}
  require_auth_for_metrics_endpoint: false
{{- /* */}}
general_settings:
  master_key: os.environ/LITELLM_MASTER_KEY
  custom_auth: litellm_caller_auth.caller_auth
{{- /* */}}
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
  {{- /* */}}
  {{- if gt $retryAfter 0 }}
  retry_after: {{ $retryAfter }}
  {{- end }}
  {{- /* */}}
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

{{/* doc: docs/helpers.md#kube-agentsoperatorselectorlabels */}}
{{- define "kube-agents.operatorSelectorLabels" -}}
app.kubernetes.io/name: {{ .Chart.Name }}-operator
app.kubernetes.io/instance: {{ .Release.Name }}
{{- end }}

{{/* doc: docs/helpers.md#kube-agentsoperatorpodmonitoring */}}
{{- define "kube-agents.operatorPodMonitoring" -}}
{{- $metrics := .Values.operator.metrics | default dict -}}
{{- if $metrics.enabled -}}
{{- include "kube-agents.podMonitoringTriState" (dict "explicit" $metrics.podMonitoring "Capabilities" .Capabilities) -}}
{{- end -}}
{{- end }}

{{/* doc: docs/helpers.md#kube-agentsoperatormetricsport */}}
{{- define "kube-agents.operatorMetricsPort" -}}
8080
{{- end }}

{{/* doc: docs/helpers.md#kube-agentsoperatormemoryfloorbytes */}}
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
{{- /* doc: docs/helpers.md#kube-agentsoperatorresourcescheck */ -}}
{{- if hasPrefix "-" $raw -}}
{{- fail (printf "%s is %s; a quantity must not be negative" $key $raw) -}}
{{- end -}}
{{- if not (regexMatch (include "kube-agents.quantityPattern" .) (trimPrefix "+" $raw)) -}}
{{- fail (printf "%s is %q, which is not a Kubernetes quantity (a number with an optional suffix: Ki, Mi, Gi, Ti, Pi, Ei, n, u, m, k, M, G, T, P, E, or an integer exponent such as e3)" $key $raw) -}}
{{- end -}}
{{- /* */ -}}
{{- if include "kube-agents.quantityOverflowsFloat64" $raw -}}
{{- fail (printf "%s is %s, which is not a representable byte count: it is past the range of a float64, which the chart would read as zero, and it exceeds the 9223372036854775807 bytes an int64 holds, which is what the Downward API hands the manager" $key $raw) -}}
{{- end -}}
{{- /* */ -}}
{{- if include "kube-agents.bytesExceedInt64" $raw -}}
{{- fail (printf "%s is %s, which exceeds the 9223372036854775807 bytes an int64 holds, the most the Downward API hands the manager" $key $raw) -}}
{{- end -}}
{{- if lt (include "kube-agents.quantityExact" (dict "raw" $raw "cpu" false "key" $key) | float64) (float64 $floor) -}}
{{- fail (printf "%s is %s, under the %dMi floor the manager's cache is sized for; below it the manager is OOM-killed as the cache fills. Releases up to 0.16.0 shipped 128Mi, and `helm upgrade --reuse-values` keeps that release's defaults: upgrade with upgrade.sh or `--reset-then-reuse-values`, set at least %dMi, or omit the key for the default" $key $raw $floorMi $floorMi) -}}
{{- end -}}
{{- end -}}
{{- end }}

{{/* doc: docs/helpers.md#kube-agentstopologyspreadconstraints */}}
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

{{/* doc: docs/helpers.md#kube-agentspodscheduling */}}
{{- define "kube-agents.podScheduling" -}}
{{- $v := . | default dict -}}
{{- $out := dict -}}
{{- with $v.nodeSelector -}}
{{- $_ := set $out "nodeSelector" . -}}
{{- end -}}
{{- with $v.tolerations -}}
{{- $_ := set $out "tolerations" . -}}
{{- end -}}
{{- with $v.affinity -}}
{{- $_ := set $out "affinity" . -}}
{{- end -}}
{{- if $out -}}
{{- toYaml $out -}}
{{- end -}}
{{- end }}

{{/* doc: docs/helpers.md#kube-agentsreplayshadowselectorlabels */}}
{{- define "kube-agents.replayShadowSelectorLabels" -}}
app: litellm
kubeagents.x-k8s.io/inference-role: replay-shadow
{{- end }}

{{- /* doc: docs/helpers.md#kube-agentsforgeproviders */}}
{{- define "kube-agents.forgeProviders" -}}
{{- $registered := list "github" "gitlab" "gitea" "bitbucket" "bitbucket-datacenter" "azure-devops" -}}
{{- $selfManaged := list "gitea" -}}
{{- $defaultScheme := "https" -}}
{{- $githubHosts := list "github.com" "www.github.com" "ssh.github.com" -}}
{{- $reservedHosted := list "github.com" "www.github.com" "ssh.github.com" "gitlab.com" "www.gitlab.com" "bitbucket.org" "www.bitbucket.org" "dev.azure.com" -}}
{{- $bitbucketHosts := list "bitbucket.org" "www.bitbucket.org" -}}
{{- /* */ -}}
{{- $bitbucketReserved := "(^|\\.)(bitbucket\\.org|bitbucket\\.io|atlassian\\.com|atlassian\\.net)$" -}}
{{- $azureDevOpsReserved := "(^|\\.)(dev\\.azure\\.com|visualstudio\\.com)$" -}}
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
{{- /* */ -}}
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
{{- /* */ -}}
{{- /* */ -}}
{{- if and (not $f.provider) $host (regexMatch "^[A-Za-z0-9.-]+$" $host) (not (has (lower $host) $githubHosts)) -}}
{{- fail (printf "platformAgent.integration.forges[%d].provider is required: the forge is at %q, not github.com; name it github for a GitHub Enterprise Server, gitlab for a GitLab instance, bitbucket-datacenter for a Bitbucket Data Center instance, or azure-devops for an Azure DevOps Server instance" $i $f.host) -}}
{{- end -}}
{{- /* */ -}}
{{- if and (eq $provider "github") $host (not (and (regexMatch "^[A-Za-z0-9.-]+$" $host) (has (lower $host) $githubHosts))) (or (not (regexMatch "^[A-Za-z0-9]([A-Za-z0-9-]*[A-Za-z0-9])?(\\.[A-Za-z0-9]([A-Za-z0-9-]*[A-Za-z0-9])?)+$" $host)) (gt (len $host) 253) (regexMatch $githubReserved (lower $host)) (regexMatch "(^|\\.)gitlab\\.com$" (lower $host)) (regexMatch $bitbucketReserved (lower $host)) (regexMatch $azureDevOpsReserved (lower $host))) -}}
{{- fail (printf "platformAgent.integration.forges[%d].host is %q, which provider github does not serve: name github.com or a GitHub Enterprise Server host" $i $f.host) -}}
{{- end -}}
{{- /* */ -}}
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
{{- /* */ -}}
{{- if and $canon (not (has $canon $bitbucketHosts)) -}}
{{- fail (printf "platformAgent.integration.forges[%d].host is %q, but provider bitbucket is Bitbucket Cloud at bitbucket.org only; for a Bitbucket Data Center instance, use provider bitbucket-datacenter" $i $f.host) -}}
{{- end -}}
{{- $canon = "bitbucket.org" -}}
{{- else if eq $provider "azure-devops" -}}
{{- if not $canon }}{{ $canon = "dev.azure.com" }}{{ end -}}
{{- end -}}
{{- if and $canon (hasKey $hostProviders $canon) (ne (get $hostProviders $canon) $provider) -}}
{{- fail (printf "platformAgent.integration.forges[%d].host: %s is already the host of a %s forge; one host is one forge's" $i $canon (get $hostProviders $canon)) -}}
{{- end -}}
{{- if $canon -}}
{{- $_ := set $hostProviders $canon $provider -}}
{{- end -}}
{{- /* */ -}}
{{- $secret := ($f.credentialsRef | default dict).name | default "" -}}
{{- if and $secret (or (gt (len $secret) 253) (not (regexMatch "^[a-z0-9]([-a-z0-9]*[a-z0-9])?(\\.[a-z0-9]([-a-z0-9]*[a-z0-9])?)*$" $secret))) -}}
{{- fail (printf "platformAgent.integration.forges[%d].credentialsRef.name is %q, which is not a Secret name (a lowercase DNS subdomain of at most 253 characters)" $i $secret) -}}
{{- end -}}
{{- $caMap := ($f.caBundleRef | default dict).name | default "" -}}
{{- /* */ -}}
{{- if and $f.caBundleRef (not $caMap) -}}
{{- fail (printf "platformAgent.integration.forges[%d].caBundleRef needs a name: the Secret that holds the CA" $i) -}}
{{- end -}}
{{- if $caMap -}}
{{- /* */ -}}
{{- if eq $provider "bitbucket" -}}
{{- fail (printf "platformAgent.integration.forges[%d].caBundleRef cannot be set on provider bitbucket: bitbucket.org uses the public CAs" $i) -}}
{{- end -}}
{{- if and (has $provider (list "github" "gitlab" "azure-devops")) (or (not $host) (has (lower $host) (concat (list "gitlab.com" "www.gitlab.com" "dev.azure.com") $githubHosts))) -}}
{{- fail (printf "platformAgent.integration.forges[%d].caBundleRef is for a self-managed host; gitlab.com, github.com and dev.azure.com use the public CAs, so set host to the instance's hostname or drop caBundleRef" $i) -}}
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
{{- /* */ -}}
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
{{- /* */ -}}
{{- /* */ -}}
{{- if and $host (or (not (regexMatch "^[A-Za-z0-9]([A-Za-z0-9-]*[A-Za-z0-9])?(\\.[A-Za-z0-9]([A-Za-z0-9-]*[A-Za-z0-9])?)+$" $host)) (gt (len $host) 253) (regexMatch $githubReserved (lower $host)) (regexMatch $bitbucketReserved (lower $host)) (regexMatch $azureDevOpsReserved (lower $host))) -}}
{{- fail (printf "platformAgent.integration.forges[%d].host is %q, which is not a hostname a gitlab forge can be at" $i $f.host) -}}
{{- end -}}
{{- if not $secret -}}
{{- fail (printf "platformAgent.integration.forges[%d] is a gitlab forge with no credentialsRef.name; name the Secret that holds its access token under the key token" $i) -}}
{{- end -}}
{{- /* */ -}}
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
{{- if or (has (lower $host) $reservedHosted) (regexMatch $githubReserved (lower $host)) (regexMatch "(^|\\.)gitlab\\.com$" (lower $host)) (regexMatch $bitbucketReserved (lower $host)) (regexMatch $azureDevOpsReserved (lower $host)) -}}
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
{{- else if eq $provider "azure-devops" -}}
{{- if and $host (ne (lower $host) "dev.azure.com") (or (not (regexMatch "^[A-Za-z0-9]([A-Za-z0-9-]*[A-Za-z0-9])?(\\.[A-Za-z0-9]([A-Za-z0-9-]*[A-Za-z0-9])?)+$" $host)) (gt (len $host) 253) (regexMatch $githubReserved (lower $host)) (regexMatch "(^|\\.)gitlab\\.com$" (lower $host)) (regexMatch $bitbucketReserved (lower $host)) (regexMatch $azureDevOpsReserved (lower $host))) -}}
{{- fail (printf "platformAgent.integration.forges[%d].host is %q, which is not a hostname an azure-devops forge can be at" $i $f.host) -}}
{{- end -}}
{{- if not $secret -}}
{{- fail (printf "platformAgent.integration.forges[%d] is an azure-devops forge with no credentialsRef.name; name the Secret that holds its access token under the key token" $i) -}}
{{- end -}}
{{- $adoHost := lower ($host | default "dev.azure.com") -}}
{{- if hasKey $credentialHosts $adoHost -}}
{{- fail (printf "platformAgent.integration.forges[%d].host: %s is already served by forges[%s]; the broker holds one credential per host, so declare one %s forge there" $i $adoHost (get $credentialHosts $adoHost) $provider) -}}
{{- end -}}
{{- $_ := set $credentialHosts $adoHost (toString $i) -}}
{{- $_ := set $forgeHosts $f.name (list $adoHost) -}}
{{- else if $isSelfManaged -}}
{{- if not $host -}}
{{- fail (printf "platformAgent.integration.forges[%d].host is required: provider %s is self-managed and has no default host" $i $provider) -}}
{{- end -}}
{{- if or (has (lower $host) $reservedHosted) (regexMatch $githubReserved (lower $host)) (regexMatch "(^|\\.)gitlab\\.com$" (lower $host)) (regexMatch $bitbucketReserved (lower $host)) (regexMatch $azureDevOpsReserved (lower $host)) -}}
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
{{- /* */ -}}
{{- if regexMatch "(?i)\\.(git|atom)(/|$)" $namespace -}}
{{- fail (printf "platformAgent.integration.forges[%d].namespace is %q; a GitLab group segment may not end in .git or .atom" $i $namespace) -}}
{{- end -}}
{{- /* */ -}}
{{- $first := lower (first (splitList "/" $namespace)) -}}
{{- if or (has $first $reservedHosted) (eq $first (lower ($host | default "gitlab.com"))) -}}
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
{{- if eq $provider "azure-devops" -}}
{{- if gt (len $namespace) 255 -}}
{{- fail (printf "platformAgent.integration.forges[%d].namespace is longer than 255 characters" $i) -}}
{{- end -}}
{{- if and $namespace (not (regexMatch "^[A-Za-z0-9_]([A-Za-z0-9_.-]*[A-Za-z0-9_-])?(/[A-Za-z0-9_]([A-Za-z0-9_.-]*[A-Za-z0-9_-])?)?$" $namespace)) -}}
{{- fail (printf "platformAgent.integration.forges[%d].namespace is %q, which is not an Azure DevOps organization or organization/project path" $i $namespace) -}}
{{- end -}}
{{- if $namespace -}}
{{- if regexMatch "(?i)\\.git(/|$)" $namespace -}}
{{- fail (printf "platformAgent.integration.forges[%d].namespace is %q; an Azure DevOps organization or project segment may not end in .git" $i $namespace) -}}
{{- end -}}
{{- if regexMatch "(?i)(^|/)_git(/|$)" $namespace -}}
{{- fail (printf "platformAgent.integration.forges[%d].namespace is %q; _git is reserved for Azure DevOps URL syntax" $i $namespace) -}}
{{- end -}}
{{- $first := lower (first (splitList "/" $namespace)) -}}
{{- if or (has $first $reservedHosted) (eq $first (lower ($host | default "dev.azure.com"))) -}}
{{- fail (printf "platformAgent.integration.forges[%d].namespace is %q, which starts with the forge host %q; name the organization alone" $i $namespace $first) -}}
{{- end -}}
{{- end -}}
{{- end -}}
{{- /* */ -}}
{{- with $f.identity -}}
{{- if not (has $provider (list "bitbucket" "bitbucket-datacenter" "azure-devops")) -}}
{{- fail (printf "platformAgent.integration.forges[%d].identity is set, but provider %s does not read it; only bitbucket, bitbucket-datacenter and azure-devops do" $i $provider) -}}
{{- end -}}
{{- /* */ -}}
{{- if not (regexMatch "^[A-Za-z0-9._@+{}-]{1,255}$" (toString .)) -}}
{{- fail (printf "platformAgent.integration.forges[%d].identity is %q; it is 1 to 255 letters, digits and . _ @ + { } -" $i (toString .)) -}}
{{- end -}}
{{- if and (eq $provider "bitbucket") (not (regexMatch "^(\\{[0-9A-Fa-f]{8}-[0-9A-Fa-f]{4}-[0-9A-Fa-f]{4}-[0-9A-Fa-f]{4}-[0-9A-Fa-f]{12}\\}|[0-9A-Fa-f]{8}-[0-9A-Fa-f]{4}-[0-9A-Fa-f]{4}-[0-9A-Fa-f]{4}-[0-9A-Fa-f]{12})$" (toString .))) -}}
{{- fail (printf "platformAgent.integration.forges[%d].identity is %q; on provider bitbucket it is the account UUID the token acts as, with or without its braces" $i (toString .)) -}}
{{- end -}}
{{- if and (eq $provider "azure-devops") (not (regexMatch "^[A-Za-z0-9._@+-]{1,255}$" (toString .))) -}}
{{- fail (printf "platformAgent.integration.forges[%d].identity is %q; on provider azure-devops it is the bare account GUID (without braces) or unique name (email)" $i (toString .)) -}}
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
{{- /* */ -}}
{{- $trimmed := trimAll "/" $repository -}}
{{- $name := trimSuffix ".git" $trimmed -}}
{{- if and $name (not (hasSuffix "/" $name)) -}}
{{- $trimmed = trimAll "/" $name -}}
{{- end -}}
{{- /* */ -}}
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

{{/* doc: docs/helpers.md#kube-agentswebhookservicename */}}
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

{{/* doc: docs/helpers.md#kube-agentsrollingupdatefenceposts */}}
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

{{/* */}}
{{- /* doc: docs/helpers.md#kube-agentsclampint64 */ -}}
{{- define "kube-agents.clampInt64" -}}
{{- $v := float64 . -}}
{{- if ge $v 9223372036854775808.0 -}}
9223372036854775807
{{- else -}}
{{- $v | int64 -}}
{{- end -}}
{{- end }}

{{- /* doc: docs/helpers.md#kube-agentssatadd */ -}}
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

{{- /* doc: docs/helpers.md#kube-agentsnormalizequantity */ -}}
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

{{- /* doc: docs/helpers.md#kube-agentsbytesexceedint64 */ -}}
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

{{- /* doc: docs/helpers.md#kube-agentsquantityoverflowsfloat64 */ -}}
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
{{- /* */ -}}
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

{{- /* doc: docs/helpers.md#kube-agentsquantityexact */ -}}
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
{{- /* */ -}}
{{- if gt (float64 $v) 1.7976931348623157e308 -}}
{{- fail (printf "%s is %s, which is not a representable quantity: its value with the suffix applied is past the range of a float64, which the chart would read as zero and so could not check against the operator's rules" .key $raw) -}}
{{- end -}}
{{- $v | toJson -}}
{{- end }}

{{/* doc: docs/helpers.md#kube-agentsparsecount */}}
{{- define "kube-agents.parseCount" -}}
{{- include "kube-agents.parseBytes" . -}}
{{- end }}

{{/* doc: docs/helpers.md#kube-agentsformatcpu */}}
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

{{/* doc: docs/helpers.md#kube-agentsformatbytesceil */}}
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

{{/* doc: docs/helpers.md#kube-agentsdeclaredquantity */}}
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

{{/* doc: docs/helpers.md#kube-agentsreplicacount */}}
{{- define "kube-agents.replicaCount" -}}
{{- if kindIs "invalid" . -}}
1
{{- else -}}
{{- int64 . -}}
{{- end -}}
{{- end }}

{{/* */}}
{{/* doc: docs/helpers.md#kube-agentssurgepods */}}
{{- define "kube-agents.surgePods" -}}
{{- $replicas := .replicas | int64 -}}
{{- $v := .maxSurge -}}
{{- $raw := "" -}}
{{- /* */ -}}
{{- if or (kindIs "float64" $v) (kindIs "int64" $v) (kindIs "int" $v) -}}
  {{- /* */ -}}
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
{{- /* doc: docs/helpers.md#kube-agentschartworkloads */ -}}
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
  {{- /* */ -}}
  {{- $w = append $w (dict "name" "web-console" "standing" true "values" .Values.webConsole "pods" 1 "surges" (not .Values.webConsole.gateway) "maxSurge" "25%") -}}
{{- end -}}
{{- if and .Values.platformAgent.enabled .Values.platformAgent.cleanupHook.enabled -}}
  {{- /* */ -}}
  {{- $cleanupRes := dict "resources" (dict "requests" (dict "cpu" "50m" "memory" "64Mi" "ephemeral-storage" "1088Mi") "limits" (dict "cpu" "200m" "memory" "128Mi" "ephemeral-storage" "1088Mi")) -}}
  {{- $w = append $w (dict "name" "cleanup-hook" "standing" false "values" $cleanupRes "pods" 1 "surges" false "maxSurge" 0) -}}
{{- end -}}
{{- toJson $w -}}
{{- end }}

{{/* doc: docs/helpers.md#kube-agentschartquotapods */}}
{{- define "kube-agents.chartQuotaPods" -}}
{{- $pods := 0 -}}
{{- $surges := 0 -}}
{{- range $w := include "kube-agents.chartWorkloads" . | fromJsonArray -}}
  {{- if $w.standing -}}
    {{- $n := $w.pods | int64 -}}
    {{- $pods = include "kube-agents.satAdd" (dict "a" $pods "b" $n) | int64 -}}
    {{- /* */ -}}
    {{- if $w.surges -}}
      {{- $surges = include "kube-agents.satAdd" (dict "a" $surges "b" (include "kube-agents.surgePods" (dict "maxSurge" $w.maxSurge "replicas" $n) | int64)) | int64 -}}
    {{- end -}}
  {{- end -}}
{{- end -}}
{{- include "kube-agents.satAdd" (dict "a" $pods "b" $surges) -}}
{{- end }}

{{/* */}}
{{/* */}}
{{- /* */ -}}
{{- /* doc: docs/helpers.md#kube-agentsquantitypattern */ -}}
{{- define "kube-agents.quantityPattern" -}}
^(([0-9]+(\.[0-9]*)?)|(\.[0-9]+))(([KMGTPE]i)|[numkMGTPE]|([eE][-+]?[0-9]+))?$
{{- end }}

{{- /* doc: docs/helpers.md#kube-agentsquantityexponentcheck */ -}}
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

{{- /* doc: docs/helpers.md#kube-agentssessionresourcescheck */ -}}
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
{{- /* */ -}}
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
{{- /* doc: docs/helpers.md#kube-agentscontainerresourcescheck */ -}}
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
{{- /* */ -}}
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
{{- /* */ -}}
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

{{/* doc: docs/helpers.md#kube-agentscredentialproxyfootprint */}}
{{- define "kube-agents.credentialProxyFootprint" -}}
{{- include "kube-agents.credentialProxyResourcesCheck" .override -}}
{{- if include "kube-agents.credentialProxyOverrideRefused" . -}}
{{- include "kube-agents.overriddenPodFootprint" (dict "workload" .workload "override" dict "autopilot" .autopilot "tier" .tier) -}}
{{- else -}}
{{- include "kube-agents.overriddenPodFootprint" . -}}
{{- end -}}
{{- end }}

{{- /* doc: docs/helpers.md#kube-agentscredentialproxyoverriderefused */ -}}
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

{{/* doc: docs/helpers.md#kube-agentsshellsandboxfootprint */}}
{{- define "kube-agents.shellSandboxFootprint" -}}
{{- include "kube-agents.shellSandboxResourcesCheck" .override -}}
{{- if include "kube-agents.shellSandboxOverrideRefused" . -}}
{{- include "kube-agents.overriddenPodFootprint" (dict "workload" .workload "override" dict "autopilot" .autopilot "tier" .tier "container" "shellSandbox") -}}
{{- else -}}
{{- include "kube-agents.overriddenPodFootprint" (dict "workload" .workload "override" .override "autopilot" .autopilot "tier" .tier "container" "shellSandbox") -}}
{{- end -}}
{{- end }}

{{- /* doc: docs/helpers.md#kube-agentsshellsandboxoverriderefused */ -}}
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

{{- /* doc: docs/helpers.md#kube-agentsoverriddenpodfootprint */ -}}
{{- define "kube-agents.overriddenPodFootprint" -}}
{{- $workload := .workload | default dict -}}
{{- $override := .override | default dict -}}
{{- $req := (index $override "requests") | default dict -}}
{{- $lim := (index $override "limits") | default dict -}}
{{- $cpuReq := $workload.cpuMillisRequest | default 0 | int64 -}}
{{- $cpuLim := $workload.cpuMillisLimit | default 0 | int64 -}}
{{- $memReq := $workload.memoryBytesRequest | default 0 | int64 -}}
{{- /* */ -}}
{{- if .autopilot -}}
{{- $container := .container | default "credentialProxy" -}}
{{- if eq $container "credentialProxy" -}}
{{- $autopilotRow := include "kube-agents.sizingTierOverlay" (dict "defaults" (include "kube-agents.credentialProxyDefaults" . | fromJson) "tier" (.tier | default "small") "container" "credentialProxy") | fromJson -}}
{{- $autopilotRequests := $autopilotRow.autopilotRequests -}}
{{- $cpuReq = include "kube-agents.parseCpuMillis" $autopilotRequests.cpu | int64 -}}
{{- $memReq = include "kube-agents.parseBytes" $autopilotRequests.memory | int64 -}}
{{- else -}}
{{- $rows := include "kube-agents.sizingTierRows" . | fromJson -}}
{{- $tierRow := (index $rows (.tier | default "small")) | default dict -}}
{{- $apReq := (index ((index $tierRow $container) | default dict) "autopilotRequests") | default dict -}}
{{- with index $apReq "cpu" -}}{{- $cpuReq = include "kube-agents.parseCpuMillis" . | int64 -}}{{- end -}}
{{- with index $apReq "memory" -}}{{- $memReq = include "kube-agents.parseBytes" . | int64 -}}{{- end -}}
{{- end -}}
{{- end -}}
{{- $memLim := $workload.memoryBytesLimit | default 0 | int64 -}}
{{- $ephReq := $workload.ephemeralStorageBytesRequest | default 0 | int64 -}}
{{- $ephLim := $workload.ephemeralStorageBytesLimit | default 0 | int64 -}}
{{- /* */ -}}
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
{{- /* */ -}}
{{- $ephReq = $ephLim -}}
{{- end -}}
{{- with include "kube-agents.declaredQuantity" (dict "value" (index $req "ephemeral-storage") "fallback" "") -}}
{{- $ephReq = include "kube-agents.parseBytes" . | int64 -}}
{{- end -}}
{{- /* */ -}}
{{- if and (include "kube-agents.declaredQuantity" (dict "value" (index $lim "cpu") "fallback" "")) (not (include "kube-agents.declaredQuantity" (dict "value" (index $req "cpu") "fallback" ""))) (gt $cpuLim 0) (lt $cpuLim $cpuReq) -}}
{{- $cpuReq = $cpuLim -}}
{{- end -}}
{{- if and (include "kube-agents.declaredQuantity" (dict "value" (index $lim "memory") "fallback" "")) (not (include "kube-agents.declaredQuantity" (dict "value" (index $req "memory") "fallback" ""))) (gt $memLim 0) (lt $memLim $memReq) -}}
{{- $memReq = $memLim -}}
{{- end -}}
{{- /* */ -}}
{{- if and .autopilot (not (include "kube-agents.declaredQuantity" (dict "value" (index $req "cpu") "fallback" ""))) -}}
{{- /* */ -}}
{{- $bandMilli := add (mul (div $memReq 1073741824) 1000) (div (mul (mod $memReq 1073741824) 1000) 1073741824) | int64 -}}
{{- /* */ -}}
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

{{/* */}}
{{- /* doc: docs/helpers.md#kube-agentscredentialproxyexecreplicas */}}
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

{{- /* doc: docs/helpers.md#kube-agentssizingtier */ -}}
{{- define "kube-agents.sizingTier" -}}
{{- $profile := ((.Values.platformAgent.deployment | default dict).sizingProfile) | default "" -}}
{{- if or (eq $profile "medium") (eq $profile "fleet") -}}{{ $profile }}{{- else -}}small{{- end -}}
{{- end }}

{{- /* doc: docs/helpers.md#kube-agentssizingtierrows */ -}}
{{- define "kube-agents.sizingTierRows" -}}
{{- dict
      "medium" (dict
        "credentialProxy" (dict
          "requests" (dict "cpu" "1" "memory" "4Gi")
          "autopilotRequests" (dict "cpu" "2" "memory" "4Gi")
          "limits" (dict "cpu" "2" "memory" "4Gi"))
        "agentAPIAuth" (dict
          "autopilotRequests" (dict "cpu" "500m" "memory" "2Gi")
          "limits" (dict "memory" "4Gi"))
        "shellSandbox" (dict
          "autopilotRequests" (dict "cpu" "500m" "memory" "2Gi")))
      "fleet" (dict
        "credentialProxy" (dict
          "requests" (dict "cpu" "4" "memory" "8Gi")
          "autopilotRequests" (dict "cpu" "4" "memory" "8Gi")
          "limits" (dict "cpu" "8" "memory" "8Gi" "ephemeral-storage" "8Gi"))
        "agentAPIAuth" (dict
          "autopilotRequests" (dict "cpu" "1" "memory" "4Gi")
          "limits" (dict "memory" "8Gi"))
        "shellSandbox" (dict
          "autopilotRequests" (dict "cpu" "1" "memory" "4Gi")
          "limits" (dict "memory" "4Gi")))
   | toJson -}}
{{- end }}

{{- /* doc: docs/helpers.md#kube-agentssizingtieroverlay */ -}}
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

{{- /* doc: docs/helpers.md#kube-agentscredentialproxyrow */ -}}
{{- define "kube-agents.credentialProxyRow" -}}
{{- include "kube-agents.sizingTierOverlay" (dict "defaults" (include "kube-agents.credentialProxyDefaults" . | fromJson) "tier" (include "kube-agents.sizingTier" .) "container" "credentialProxy") -}}
{{- end }}

{{- define "kube-agents.agentAPIAuthRow" -}}
{{- include "kube-agents.sizingTierOverlay" (dict "defaults" (include "kube-agents.agentAPIAuthDefaults" . | fromJson) "tier" (include "kube-agents.sizingTier" .) "container" "agentAPIAuth") -}}
{{- end }}

{{- /* doc: docs/helpers.md#kube-agentscredentialproxyceilingrow */ -}}
{{- define "kube-agents.credentialProxyCeilingRow" -}}
{{- $profile := ((.Values.platformAgent.deployment | default dict).sizingProfile) | default "" -}}
{{- $tier := include "kube-agents.sizingTier" . -}}
{{- if eq $profile "auto" -}}{{- $tier = "fleet" -}}{{- end -}}
{{- include "kube-agents.sizingTierOverlay" (dict "defaults" (include "kube-agents.credentialProxyDefaults" . | fromJson) "tier" $tier "container" "credentialProxy") -}}
{{- end }}

{{- /* doc: docs/helpers.md#kube-agentssizingtierfootprintentry */ -}}
{{- define "kube-agents.sizingTierFootprintEntry" -}}
{{- $workload := deepCopy (.workload | default dict) -}}
{{- $rows := include "kube-agents.sizingTierRows" . | fromJson -}}
{{- $row := (index $rows (.tier | default "small")) | default dict -}}
{{- $figures := (index $row .container) | default dict -}}
{{- $requests := (index $figures "requests") | default dict -}}
{{- if .autopilot -}}
{{- $apReq := (index $figures "autopilotRequests") | default dict -}}
{{- if $apReq -}}{{- $requests = $apReq -}}{{- end -}}
{{- end -}}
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

{{/* doc: docs/helpers.md#kube-agentsgkeautopilot */}}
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

{{- /* doc: docs/helpers.md#kube-agentsagentapiauthdefaults */ -}}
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

{{/* doc: docs/helpers.md#kube-agentsresourcesoverridequantities */}}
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

{{/* doc: docs/helpers.md#kube-agentsresourcesoverrideblock */}}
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

{{/* doc: docs/helpers.md#kube-agentsproxyvariables */}}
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

{{/* doc: docs/helpers.md#kube-agentslitellmproxyenv */}}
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

{{/* doc: docs/helpers.md#kube-agentsoutboundcabundle */}}
{{- define "kube-agents.outboundCABundle" -}}
{{- $proxy := .Values.platformAgent.proxy | default dict -}}
{{- $ref := $proxy.caBundleRef | default dict -}}
{{- if and $proxy.httpsProxy $ref.name -}}
{{- dict "name" $ref.name "key" ($ref.key | default "ca.crt") | toJson -}}
{{- end -}}
{{- end }}

{{/* doc: docs/helpers.md#kube-agentscrdfieldguard */}}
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

{{- /* doc: docs/helpers.md#kube-agentsagentprofilefieldguard */ -}}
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

{{- /* doc: docs/helpers.md#kube-agentsagentprofilescriptfieldguard */ -}}
{{- define "kube-agents.agentProfileScriptFieldGuard" -}}
{{- $crd := lookup "apiextensions.k8s.io/v1" "CustomResourceDefinition" "" "agentprofiles.kubeagents.x-k8s.io" -}}
{{- if $crd -}}
{{- $props := dict -}}
{{- range $crd.spec.versions -}}
{{- if .storage -}}
{{- $props = dig "schema" "openAPIV3Schema" "properties" "spec" "properties" "scripts" "items" "properties" (dict) . -}}
{{- end -}}
{{- end -}}
{{- if not (hasKey $props .field) -}}
{{- fail (printf "%s renders spec.scripts[].%s, but the installed AgentProfile CRD predates it and helm upgrade does not update CRDs; apply charts/kube-agents/crds/ first (kubectl apply --server-side -f charts/kube-agents/crds/, or run upgrade.sh, which does). Otherwise the API server prunes the field silently" .value .field) -}}
{{- end -}}
{{- end -}}
{{- end }}

{{- define "kube-agents.credentialProxyMemoryFloorBytes" -}}
570425344
{{- end }}

{{- define "kube-agents.quotaRequirements" -}}
{{- /* doc: docs/helpers.md#kube-agentsquotarequirements */ -}}
{{- if .Values.operator.enabled -}}
{{- include "kube-agents.operatorResourcesCheck" . -}}
{{- end -}}
{{- $footprint := .Files.Get "files/footprint.yaml" | fromYaml -}}
{{- /* */ -}}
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

{{- /* */ -}}
{{- /* */ -}}
{{- $chartSurgePods := 0 -}}
{{- /* */ -}}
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

{{- /* */ -}}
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
  {{- /* */ -}}
  {{- $surgePods := 0 -}}
  {{- if $workload.surges -}}
    {{- $surgePods = include "kube-agents.surgePods" (dict "maxSurge" $workload.maxSurge "replicas" $replicas) | int64 -}}
  {{- end -}}
  {{- if gt $surgePods (int64 0) -}}
    {{- /* */ -}}
    {{- $chartSurgePods = include "kube-agents.satAdd" (dict "a" $chartSurgePods "b" $surgePods) | int64 -}}
    {{- $surgeCpuReq = max $surgeCpuReq $res.cpuRequest -}}
    {{- $surgeCpuLim = max $surgeCpuLim $res.cpuLimit -}}
    {{- $surgeMemReq = max $surgeMemReq $res.memoryRequest -}}
    {{- $surgeMemLim = max $surgeMemLim $res.memoryLimit -}}
    {{- $surgeEphReq = max $surgeEphReq $res.ephemeralRequest -}}
    {{- $surgeEphLim = max $surgeEphLim $res.ephemeralLimit -}}
  {{- end -}}
{{- end -}}

{{- /* */ -}}
{{- if include "kube-agents.hindsightEnabled" . -}}
  {{- $pgStorage := .Values.hindsight.postgresql.storage -}}
  {{- /* */ -}}
  {{- if or (kindIs "invalid" $pgStorage) (eq (toString $pgStorage) "") -}}
    {{- fail "quota preflight: hindsight.postgresql.storage is empty, so the PostgreSQL claim cannot be sized. Set it to the size the StatefulSet should request, or set quotaPreflight.enabled=false to skip the check." -}}
  {{- end -}}
  {{- $reqPvc = add $reqPvc 1 -}}
  {{- $reqStorage = add $reqStorage (include "kube-agents.parseBytes" $pgStorage | int64) -}}
{{- end -}}

{{- /* */ -}}
{{- if .Values.platformAgent.enabled -}}
  {{- /* */ -}}
  {{- $agentReplicas := include "kube-agents.replicaCount" (((.Values.platformAgent.deployment | default dict).availability | default dict).replicas) | int64 -}}
  {{- /* */ -}}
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

  {{- /* */ -}}
  {{- $aaResources := (((.Values.platformAgent.deployment | default dict).agentAPIAuth | default dict).resources) | default dict -}}
  {{- include "kube-agents.agentAPIAuthResourcesCheck" $aaResources -}}
  {{- $aaReq := (index $aaResources "requests") | default dict -}}
  {{- $aaLim := (index $aaResources "limits") | default dict -}}
  {{- $aaDefaults := include "kube-agents.agentAPIAuthDefaults" . | fromJson -}}
  {{- $aaReqDef := index $aaDefaults "requests" -}}
  {{- $aaLimDef := index $aaDefaults "limits" -}}
  {{- /* */ -}}
  {{- $defCpuReq := include "kube-agents.parseCpuMillis" (index $aaReqDef "cpu") | int64 -}}
  {{- $defCpuLim := include "kube-agents.parseCpuMillis" (index $aaLimDef "cpu") | int64 -}}
  {{- $defMemReq := include "kube-agents.parseBytes" (index $aaReqDef "memory") | int64 -}}
  {{- $defMemLim := include "kube-agents.parseBytes" (index $aaLimDef "memory") | int64 -}}
  {{- $defEph := include "kube-agents.parseBytes" (index $aaLimDef "ephemeral-storage") | int64 -}}
  {{- /* */ -}}
  {{- $aaRow := include "kube-agents.agentAPIAuthRow" . | fromJson -}}
  {{- $aaStdReqRow := index $aaRow "requests" -}}
  {{- $aaAutopilot := include "kube-agents.gkeAutopilot" . -}}
  {{- $aaReqRow := $aaStdReqRow -}}
  {{- if and $aaAutopilot (index $aaRow "autopilotRequests") -}}
  {{- $aaReqRow = index $aaRow "autopilotRequests" -}}
  {{- end -}}
  {{- $aaLimRow := index $aaRow "limits" -}}
  {{- $rowCpuReq := include "kube-agents.parseCpuMillis" (index $aaReqRow "cpu") | int64 -}}
  {{- $rowCpuLim := include "kube-agents.parseCpuMillis" (index $aaLimRow "cpu") | int64 -}}
  {{- $rowMemReq := include "kube-agents.parseBytes" (index $aaReqRow "memory") | int64 -}}
  {{- $rowMemLim := include "kube-agents.parseBytes" (index $aaLimRow "memory") | int64 -}}
  {{- $rowEph := include "kube-agents.parseBytes" (index $aaLimRow "ephemeral-storage") | int64 -}}
  {{- /* */ -}}
  {{- $mCpuReq := $rowCpuReq -}}{{- with include "kube-agents.declaredQuantity" (dict "value" (index $aaReq "cpu") "fallback" "") -}}{{- $mCpuReq = include "kube-agents.parseCpuMillis" . | int64 -}}{{- end -}}
  {{- $mCpuLim := $rowCpuLim -}}{{- with include "kube-agents.declaredQuantity" (dict "value" (index $aaLim "cpu") "fallback" "") -}}{{- $mCpuLim = include "kube-agents.parseCpuMillis" . | int64 -}}{{- end -}}
  {{- $mMemReq := $rowMemReq -}}{{- with include "kube-agents.declaredQuantity" (dict "value" (index $aaReq "memory") "fallback" "") -}}{{- $mMemReq = include "kube-agents.parseBytes" . | int64 -}}{{- end -}}
  {{- $mMemLim := $rowMemLim -}}{{- with include "kube-agents.declaredQuantity" (dict "value" (index $aaLim "memory") "fallback" "") -}}{{- $mMemLim = include "kube-agents.parseBytes" . | int64 -}}{{- end -}}
  {{- $mEphLim := $rowEph -}}{{- $mEphReq := $rowEph -}}
  {{- with include "kube-agents.declaredQuantity" (dict "value" (index $aaLim "ephemeral-storage") "fallback" "") -}}{{- $mEphLim = include "kube-agents.parseBytes" . | int64 -}}{{- $mEphReq = $mEphLim -}}{{- end -}}
  {{- with include "kube-agents.declaredQuantity" (dict "value" (index $aaReq "ephemeral-storage") "fallback" "") -}}{{- $mEphReq = include "kube-agents.parseBytes" . | int64 -}}{{- end -}}
  {{- /* */ -}}
  {{- /* */ -}}
  {{- $mCpuLimRaw := include "kube-agents.declaredQuantity" (dict "value" (index $aaLim "cpu") "fallback" (index $aaLimRow "cpu")) -}}
  {{- $mCpuReqRaw := include "kube-agents.declaredQuantity" (dict "value" (index $aaReq "cpu") "fallback" (index $aaStdReqRow "cpu")) -}}
  {{- $mMemLimRaw := include "kube-agents.declaredQuantity" (dict "value" (index $aaLim "memory") "fallback" (index $aaLimRow "memory")) -}}
  {{- $mMemReqRaw := include "kube-agents.declaredQuantity" (dict "value" (index $aaReq "memory") "fallback" (index $aaStdReqRow "memory")) -}}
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
  {{- /* */ -}}
  {{- if $aaRefused -}}
  {{- $mCpuReq = $rowCpuReq -}}{{- $mCpuLim = $rowCpuLim -}}
  {{- $mMemReq = $rowMemReq -}}{{- $mMemLim = $rowMemLim -}}
  {{- $mEphReq = $rowEph -}}{{- $mEphLim = $rowEph -}}
  {{- else if $aaAutopilot -}}
  {{- if and (include "kube-agents.declaredQuantity" (dict "value" (index $aaLim "cpu") "fallback" "")) (not (include "kube-agents.declaredQuantity" (dict "value" (index $aaReq "cpu") "fallback" ""))) (gt $mCpuLim 0) (lt $mCpuLim $mCpuReq) -}}
  {{- $mCpuReq = $mCpuLim -}}
  {{- end -}}
  {{- if and (include "kube-agents.declaredQuantity" (dict "value" (index $aaLim "memory") "fallback" "")) (not (include "kube-agents.declaredQuantity" (dict "value" (index $aaReq "memory") "fallback" ""))) (gt $mMemLim 0) (lt $mMemLim $mMemReq) -}}
  {{- $mMemReq = $mMemLim -}}
  {{- end -}}
  {{- if not (include "kube-agents.declaredQuantity" (dict "value" (index $aaReq "cpu") "fallback" "")) -}}
  {{- $aaBandMilli := add (mul (div $mMemReq 1073741824) 1000) (div (mul (mod $mMemReq 1073741824) 1000) 1073741824) | int64 -}}
  {{- $aaBandMilli = max (mul (div $aaBandMilli 250) 250) 250 | int64 -}}
  {{- if gt $mCpuReq $aaBandMilli -}}
  {{- $mCpuReq = $aaBandMilli -}}
  {{- end -}}
  {{- end -}}
  {{- end -}}
  {{- /* */ -}}
  {{- $podReqCpu = include "kube-agents.satAdd" (dict "a" $podReqCpu "b" (sub $mCpuReq $defCpuReq)) | int64 -}}
  {{- $podLimCpu = include "kube-agents.satAdd" (dict "a" $podLimCpu "b" (sub $mCpuLim $defCpuLim)) | int64 -}}
  {{- $podReqMem = include "kube-agents.satAdd" (dict "a" $podReqMem "b" (sub $mMemReq $defMemReq)) | int64 -}}
  {{- $podLimMem = include "kube-agents.satAdd" (dict "a" $podLimMem "b" (sub $mMemLim $defMemLim)) | int64 -}}
  {{- $podLimEph = include "kube-agents.satAdd" (dict "a" $podLimEph "b" (sub $mEphLim $defEph)) | int64 -}}
  {{- $podReqEph = include "kube-agents.satAdd" (dict "a" $podReqEph "b" (sub $mEphReq $defEph)) | int64 -}}

  {{- /* */ -}}
  {{- $hermes := (index (.Values.platformAgent.harness | default dict) "hermes") | default dict -}}
  {{- $dashEnabled := true -}}
  {{- if kindIs "bool" (index $hermes "dashboardEnabled") -}}
    {{- $dashEnabled = index $hermes "dashboardEnabled" -}}
  {{- end -}}
  {{- if $dashEnabled -}}
    {{- $dash := (index $op "agentPod" "dashboard") | default dict -}}
    {{- /* */ -}}
    {{- $podReqCpu = include "kube-agents.satAdd" (dict "a" $podReqCpu "b" ($dash.cpuMillisRequest | default 0 | int64)) | int64 -}}
    {{- $podLimCpu = include "kube-agents.satAdd" (dict "a" $podLimCpu "b" ($dash.cpuMillisLimit | default 0 | int64)) | int64 -}}
    {{- $podReqMem = include "kube-agents.satAdd" (dict "a" $podReqMem "b" ($dash.memoryBytesRequest | default 0 | int64)) | int64 -}}
    {{- $podLimMem = include "kube-agents.satAdd" (dict "a" $podLimMem "b" ($dash.memoryBytesLimit | default 0 | int64)) | int64 -}}
    {{- $podReqEph = include "kube-agents.satAdd" (dict "a" $podReqEph "b" ($dash.ephemeralStorageBytesRequest | default 0 | int64)) | int64 -}}
    {{- $podLimEph = include "kube-agents.satAdd" (dict "a" $podLimEph "b" ($dash.ephemeralStorageBytesLimit | default 0 | int64)) | int64 -}}
  {{- end -}}

  {{- /* */ -}}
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
        {{- /* */ -}}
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
                {{- /* */ -}}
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

  {{- /* */ -}}
  {{- $reqPods = include "kube-agents.satAdd" (dict "a" $reqPods "b" (include "kube-agents.satMul" (dict "a" ($base.pods | default 1 | int64) "b" $agentReplicas))) | int64 -}}
  {{- $reqCpu = include "kube-agents.satAdd" (dict "a" $reqCpu "b" (include "kube-agents.satMul" (dict "a" $podReqCpu "b" $agentReplicas))) | int64 -}}
  {{- $limCpu = include "kube-agents.satAdd" (dict "a" $limCpu "b" (include "kube-agents.satMul" (dict "a" $podLimCpu "b" $agentReplicas))) | int64 -}}
  {{- $reqMem = include "kube-agents.satAdd" (dict "a" $reqMem "b" (include "kube-agents.satMul" (dict "a" $podReqMem "b" $agentReplicas))) | int64 -}}
  {{- $limMem = include "kube-agents.satAdd" (dict "a" $limMem "b" (include "kube-agents.satMul" (dict "a" $podLimMem "b" $agentReplicas))) | int64 -}}
  {{- $reqEph = include "kube-agents.satAdd" (dict "a" $reqEph "b" (include "kube-agents.satMul" (dict "a" $podReqEph "b" $agentReplicas))) | int64 -}}
  {{- $limEph = include "kube-agents.satAdd" (dict "a" $limEph "b" (include "kube-agents.satMul" (dict "a" $podLimEph "b" $agentReplicas))) | int64 -}}
  {{- /* */ -}}
  {{- if gt $agentReplicas (int64 1) -}}
    {{- $surgeCpuReq = max $surgeCpuReq $podReqCpu -}}
    {{- $surgeCpuLim = max $surgeCpuLim $podLimCpu -}}
    {{- $surgeMemReq = max $surgeMemReq $podReqMem -}}
    {{- $surgeMemLim = max $surgeMemLim $podLimMem -}}
    {{- $surgeEphReq = max $surgeEphReq $podReqEph -}}
    {{- $surgeEphLim = max $surgeEphLim $podLimEph -}}
  {{- end -}}

  {{- /* */ -}}
  {{- /* */ -}}
  {{- $proxyOverride := (((.Values.platformAgent.deployment | default dict).credentialProxy | default dict).resources) | default dict -}}
  {{- $sandboxOverride := ((((.Values.platformAgent.harness | default dict).experimental | default dict).shellSandbox | default dict).resources) | default dict -}}
  {{- $proxyAutopilot := include "kube-agents.gkeAutopilot" . -}}
  {{- /* */ -}}
  {{- $sizingTier := include "kube-agents.sizingTier" . -}}
  {{- /* */ -}}
  {{- /* */ -}}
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
        {{- $workload = include "kube-agents.sizingTierFootprintEntry" (dict "workload" $workload "tier" $sizingTier "container" $key "autopilot" false) | fromJson -}}
      {{- end -}}
      {{- if and (eq $key "credentialProxy") (or $proxyOverride $proxyAutopilot) -}}
        {{- $workload = include "kube-agents.credentialProxyFootprint" (dict "workload" $workload "override" $proxyOverride "autopilot" $proxyAutopilot "tier" $sizingTier) | fromJson -}}
      {{- end -}}
      {{- if and (eq $key "shellSandbox") (or $sandboxOverride $proxyAutopilot) -}}
        {{- $workload = include "kube-agents.shellSandboxFootprint" (dict "workload" $workload "override" $sandboxOverride "autopilot" $proxyAutopilot "tier" $sizingTier) | fromJson -}}
      {{- end -}}
      {{- /* */ -}}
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

  {{- /* */ -}}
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
  {{- /* */ -}}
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
  {{- /* */ -}}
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
  {{- /* */ -}}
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
  {{- /* */ -}}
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
  {{- /* */ -}}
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
    {{- /* */ -}}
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
  {{- /* */ -}}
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
  {{- /* */ -}}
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
  {{- /* */ -}}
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
    {{- /* */ -}}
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
{{- /* */ -}}
{{- $warmCount := include "kube-agents.clampInt64" ($session.warmSessions | default 0) | int64 -}}
{{- if gt $warmCount 0 -}}
  {{- $_ := set $out "warmSessions" $warmCount -}}
{{- end -}}
{{- $out | toJson -}}
{{- end }}

{{- /* doc: docs/helpers.md#kube-agentsquotacountssessions */ -}}
{{- define "kube-agents.quotaCountsSessions" -}}
true
{{- end }}

{{- /* doc: docs/helpers.md#kube-agentsquotasessionshare */ -}}
{{- define "kube-agents.quotaSessionShare" -}}
{{- $footprint := .Files.Get "files/footprint.yaml" | fromYaml -}}
{{- $pod := index ((index $footprint "operatorRenderedPerReplica") | default dict) "sessionPod" | default dict -}}
{{- if not $pod -}}
  {{- fail "quota preflight: footprint.yaml has no operatorRenderedPerReplica.sessionPod entry, so the session pods cannot be sized. Reinstall from an intact chart, or set quotaPreflight.enabled=false to skip the check." -}}
{{- end -}}
{{- $tuning := ((.Values.platformAgent | default dict).harness | default dict).tuning | default dict -}}
{{- /* */ -}}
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
{{- /* */ -}}
{{- $routeDefault := "platform" -}}
{{- if ne (toString ($tuning.defaultRoute | default $routeDefault)) "session" -}}
  {{- $warm = 0 -}}
{{- end -}}
{{- $warm = max 0 (min $warm (sub $count 1)) | int64 -}}
{{- $total := include "kube-agents.satAdd" (dict "a" $count "b" $warm) | int64 -}}
{{- $override := include "kube-agents.resourcesOverrideQuantities" ($tuning.sessionResources | default dict) | fromJson -}}
{{- $oReq := (index $override "requests") | default dict -}}
{{- $oLim := (index $override "limits") | default dict -}}
{{- /* */ -}}
{{- $set := dict -}}
{{- /* */ -}}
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
{{- /* */ -}}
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
{{- /* */ -}}
{{- if include "kube-agents.gkeAutopilot" . -}}
  {{- /* */ -}}
  {{- $cpuReq = max (include "kube-agents.clampInt64" (mulf (ceil (divf (float64 $cpuReq) 250.0)) 250.0) | int64) 250 | int64 -}}
  {{- $memReq = max $memReq 536870912 | int64 -}}
  {{- /* */ -}}
  {{- $memFloor := include "kube-agents.clampInt64" (ceil (divf (mulf (float64 $cpuReq) 1073741824.0) 1000.0)) | int64 -}}
  {{- $memReq = max $memReq $memFloor | int64 -}}
  {{- /* */ -}}
  {{- $cpuFloor := include "kube-agents.clampInt64" (mulf (ceil (divf (float64 $memReq) 1744830464.0)) 250.0) | int64 -}}
  {{- $cpuReq = max $cpuReq $cpuFloor | int64 -}}
  {{- $cpuLim = max $cpuLim $cpuReq | int64 -}}
  {{- $memLim = max $memLim $memReq | int64 -}}
{{- end -}}
{{- $perPod := dict "pods" ($pod.pods | default 1 | int64) "requestsCpu" $cpuReq "limitsCpu" $cpuLim "requestsMemory" $memReq "limitsMemory" $memLim "requestsEphemeral" $ephReq "limitsEphemeral" $ephLim -}}
{{- $out := dict "maxSessions" $count -}}
{{- /* */ -}}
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
{{- /* doc: docs/helpers.md#kube-agentsquotacheckitems */ -}}
{{- $quotaReports := list -}}
{{- range $quota := .items -}}
  {{- $spec := index $quota "spec" | default dict -}}
  {{- $scopes := index $spec "scopes" -}}
  {{- $scopeSelector := index $spec "scopeSelector" -}}
  {{- /* */ -}}
  {{- $operatorOwned := false -}}
  {{- range $ref := (index ($quota.metadata | default dict) "ownerReferences" | default list) -}}
    {{- if and (eq (toString $ref.kind) "PlatformAgent") (hasPrefix "kubeagents.x-k8s.io/" (toString $ref.apiVersion)) -}}
      {{- $operatorOwned = true -}}
    {{- end -}}
  {{- end -}}
  {{- if or $scopes $scopeSelector $operatorOwned -}}
    {{- /* */ -}}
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
      {{- /* */ -}}
      {{- $surgeRoom := 0 -}}
      {{- $isCpu := false -}}
      {{- $isBytes := false -}}
      {{- $isCount := false -}}
      {{- /* */ -}}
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
        {{- /* */ -}}
        {{- $surgeRoom = int64 $r.surgeLimitsEphemeral -}}
        {{- $isBytes = true -}}
      {{- else if or (eq $key "requests.ephemeral-storage") (eq $key "ephemeral-storage") -}}
        {{- $req = int64 $r.requestsEphemeral -}}
        {{- $surgeRoom = int64 $r.surgeRequestsEphemeral -}}
        {{- $isBytes = true -}}
      {{- else if or (eq $key "requests.storage") (eq $key "storage") -}}
        {{- $req = int64 $r.requestsStorage -}}
        {{- /* */ -}}
        {{- $isBytes = true -}}
        {{- $isClaimShaped = true -}}
      {{- else if or (eq $key "pods") (eq $key "count/pods") -}}
        {{- $req = int64 $r.pods -}}
        {{- /* */ -}}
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
            {{- /* */ -}}
            {{- $patchTarget = add $usedVal $req $surgeRoom -}}
          {{- else -}}
            {{- /* */ -}}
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
            {{- /* */ -}}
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
      {{- /* */ -}}
      {{- if and (eq (include "kube-agents.quotaCountsSessions" $ctx) "true") (gt (include "kube-agents.clampInt64" ($r.sessionPods | default 0) | int64) 0) -}}
        {{- $sessionWhat := "the session pods at the cap" -}}
        {{- $sessionScale := "platformAgent.harness.tuning.maxSessions and sessionResources scale them" -}}
        {{- if gt (include "kube-agents.clampInt64" ($r.warmSessions | default 0) | int64) 0 -}}
          {{- $sessionWhat = "the session pods at the cap and the warm session pods" -}}
          {{- $sessionScale = "platformAgent.harness.tuning.maxSessions, warmSessions and sessionResources scale them" -}}
        {{- end -}}
        {{- $ephNote = printf "%s\n(required includes %s: %d pods, %dm CPU and %dMi memory requested%s; %s)" $ephNote $sessionWhat (include "kube-agents.clampInt64" $r.sessionPods | int64) (include "kube-agents.clampInt64" $r.sessionRequestsCpu | int64) (div (include "kube-agents.clampInt64" $r.sessionRequestsMemory | int64) 1048576) (ternary ", at GKE Autopilot's per-Pod minimums (250m and 512Mi without Pod bursting) where those exceed the configured request" "" (eq (include "kube-agents.gkeAutopilot" $ctx) "true")) $sessionScale -}}
      {{- end -}}
      {{- /* */ -}}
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

{{/* doc: docs/helpers.md#kube-agentsfootprintpriceregion */}}
{{- define "kube-agents.footprintPriceRegion" -}}
us-central1
{{- end }}

{{- /* doc: docs/helpers.md#kube-agentsfootprintpricecpupervcpuhour */ -}}
{{- define "kube-agents.footprintPriceCpuPerVcpuHour" -}}
0.0445
{{- end }}

{{- define "kube-agents.footprintPriceMemoryPerGiBHour" -}}
0.0049225
{{- end }}

{{- define "kube-agents.footprintPriceBalancedDiskPerGiBMonth" -}}
0.10
{{- end }}

{{- /* doc: docs/helpers.md#kube-agentsfootprinthourspermonth */ -}}
{{- define "kube-agents.footprintHoursPerMonth" -}}
730
{{- end }}

{{- /* doc: docs/helpers.md#kube-agentsfootprintclusterfeepermonth */ -}}
{{- define "kube-agents.footprintClusterFeePerMonth" -}}
73
{{- end }}

{{- define "kube-agents.footprintSummary" -}}
{{- $r := include "kube-agents.quotaRequirements" . | fromJson -}}
{{- /* doc: docs/helpers.md#kube-agentsfootprintsummary */ -}}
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
