/*
Copyright 2026.

Licensed under the Apache License, Version 2.0 (the "License");
you may not use this file except in compliance with the License.
You may obtain a copy of the License at

    http://www.apache.org/licenses/LICENSE-2.0

Unless required by applicable law or agreed to in writing, software
distributed under the License is distributed on an "AS IS" BASIS,
WITHOUT WARRANTIES OR CONDITIONS OF ANY KIND, either express or implied.
See the License for the specific language governing permissions and
limitations under the License.
*/

package v1alpha1

import (
	"fmt"
	"path"
	"regexp"
	"strings"
	"unicode"
	"unicode/utf8"

	corev1 "k8s.io/api/core/v1"
	networkingv1 "k8s.io/api/networking/v1"
	metav1 "k8s.io/apimachinery/pkg/apis/meta/v1"
)

const (
	// A2ABusTokenAudience is the audience every A2A bus token is bound to. The
	// operator projects a ServiceAccount token for it into the platform-agent
	// container, and it is the auth callout's primary audience: the one an
	// identity map entry naming no audience matches. It lives here rather than in the controller because the
	// validating webhook needs the same value: a user-authored volume that
	// projects a token for this audience under any name is the bus credential
	// by another route, and BusCredentialRoutes below is what both halves of
	// that reservation key on.
	A2ABusTokenAudience = "a2a-bus"

	// A2AAgentAPIAuthBusTokenAudience is the bus audience reserved for the
	// gateway's agent-api-auth container. The callout keys its identity map
	// on (ServiceAccount, audience), so a token for this audience resolves to
	// an entry of its own rather than to the gateway pod's
	// A2ABusTokenAudience entry, which any container given a bus-audience
	// token would resolve to; mounted into agent-api-auth alone, it makes
	// that container a principal apart from its neighbours. Reserved like A2ABusTokenAudience
	// (BusCredentialRoutes below) so no CR volume projects it into another
	// container. The operator projects and maps it only with
	// spec.harness.tuning.triage.watcherSubmit on, for the triage-watchers
	// principal.
	A2AAgentAPIAuthBusTokenAudience = "a2a-bus-agent-api-auth" // #nosec G101 -- Token audience name, not a credential

	// A2AAlertWebhookBusTokenAudience is the bus audience reserved for the
	// alert-webhook principal, the trigger source of the alert path
	// (docs/designs/inbound-alert-webhook.md). The callout maps a token for
	// it, on the gateway pod's ServiceAccount, to an entry of its own, apart
	// from the agent's and from triage-watchers'. The operator maps it and
	// has the callout accept it only with
	// spec.harness.tuning.triage.watcherSubmit on, and projects it into no
	// container. Reserved like A2ABusTokenAudience (BusCredentialRoutes
	// below) so no CR volume projects it either.
	A2AAlertWebhookBusTokenAudience = "a2a-bus-alert-webhook" // #nosec G101 -- Token audience name, not a credential

	// WatcherTokenAudience is the audience the gateway's watchers present to
	// the credential proxy for the watcher role.
	WatcherTokenAudience = "kubeagents-credential-proxy-watcher" // #nosec G101 -- Token audience name, not a credential
	// WatcherTokenVolumeName is the reserved volume name the operator projects
	// the watcher token under for the agent-api-auth container alone.
	WatcherTokenVolumeName = "watcher-credential-proxy-token" // #nosec G101 -- Volume name, not a credential

	// The suffixes that build the names of the bus objects the operator
	// renders off the PlatformAgent's own name. Here for the same reason as
	// the audience: the webhook has to recognise the Secrets that carry bus
	// credentials by name, and a second spelling of a suffix in the webhook
	// package would drift from the one the render uses.
	a2aNATSNameSuffix    = "-a2a-nats"
	a2aCredsSecretSuffix = "-creds"
	a2aNATSConfigSuffix  = "-config"
	a2aCalloutNameSuffix = "-a2a-callout"
	a2aCalloutKeysSuffix = "-keys"
	a2aNATSTLSSuffix     = "-tls"
	a2aNATSCASuffix      = "-ca"

	a2aTaskSigningKeySuffix    = "-a2a-task-signing-key"
	a2aSessionSigningKeySuffix = "-a2a-session-signing-key"
	a2aCapSigningKeySuffix     = "-a2a-cap-signing-key"

	// DefaultUniverseDomain is Google Cloud's commercial API universe domain.
	DefaultUniverseDomain = "googleapis.com"
	// MaxUniverseDomainLength is the DNS hostname length cap enforced on
	// Google Cloud universe domain values across spec, metadata, and env inputs.
	MaxUniverseDomainLength = 253
	// GoogleCloudUniverseDomainEnv is the Google Cloud client-library
	// environment variable naming the active API universe domain.
	GoogleCloudUniverseDomainEnv = "GOOGLE_CLOUD_UNIVERSE_DOMAIN"
	// CloudSDKUniverseDomainEnv is the Google Cloud SDK environment variable
	// naming the active core/universe_domain property.
	CloudSDKUniverseDomainEnv = "CLOUDSDK_CORE_UNIVERSE_DOMAIN"
	// KubeProxyUniverseDomainEnv is the k8s-api-proxy environment variable
	// naming the active Google Cloud universe domain.
	KubeProxyUniverseDomainEnv = "KUBE_PROXY_UNIVERSE_DOMAIN"
	// CloudSDKEndpointOverridesEnvPrefix is the prefix for gcloud per-service
	// API endpoint overrides (CLOUDSDK_API_ENDPOINT_OVERRIDES_<SERVICE>).
	CloudSDKEndpointOverridesEnvPrefix = "CLOUDSDK_API_ENDPOINT_OVERRIDES_"
)

// commercialUniverseSuffix ends every name under the commercial universe
// domain. <service>.mtls.googleapis.com and the like are hosts of that
// universe, so such a name is no other universe's domain.
const commercialUniverseSuffix = "." + DefaultUniverseDomain

var universeDomainRegex = regexp.MustCompile(`^[a-z0-9]([a-z0-9-]{0,61}[a-z0-9])?(\.[a-z0-9]([a-z0-9-]{0,61}[a-z0-9])?)+$`)

// NormalizeUniverseDomain trims whitespace and a single trailing DNS dot,
// lowercases the candidate, and validates it as a multi-label DNS hostname of
// at most MaxUniverseDomainLength bytes that is not under
// DefaultUniverseDomain.
func NormalizeUniverseDomain(raw string) (string, bool) {
	candidate := strings.ToLower(strings.TrimSuffix(strings.TrimSpace(raw), "."))
	if !IsValidUniverseDomain(candidate) {
		return "", false
	}
	return candidate, true
}

// IsValidUniverseDomain reports whether raw is already a canonical lower-case
// multi-label DNS hostname within MaxUniverseDomainLength, and not a name
// under DefaultUniverseDomain.
func IsValidUniverseDomain(raw string) bool {
	return len(raw) <= MaxUniverseDomainLength && universeDomainRegex.MatchString(raw) &&
		!IsUnderCommercialUniverseDomain(raw)
}

// IsUnderCommercialUniverseDomain reports whether domain is a name under
// DefaultUniverseDomain, such as mtls.googleapis.com.
func IsUnderCommercialUniverseDomain(domain string) bool {
	return strings.HasSuffix(domain, commercialUniverseSuffix)
}

// A2ANATSName is the name of the NATS objects the operator renders for a
// PlatformAgent, and the stem of A2ACredsSecretName.
func A2ANATSName(agentName string) string { return agentName + a2aNATSNameSuffix }

// A2ACredsSecretName is the Secret holding the bus's static passwords
// (`bridge-password` among them) for a PlatformAgent of that name.
func A2ACredsSecretName(agentName string) string {
	return A2ANATSName(agentName) + a2aCredsSecretSuffix
}

// A2ANATSConfigSecretName is the Secret holding the rendered nats.conf, which
// carries every static password inline.
func A2ANATSConfigSecretName(agentName string) string {
	return A2ANATSName(agentName) + a2aNATSConfigSuffix
}

// A2ACalloutName is the name of the auth callout's objects, and the stem of
// A2ACalloutKeysSecretName.
func A2ACalloutName(agentName string) string { return agentName + a2aCalloutNameSuffix }

// A2ACalloutKeysSecretName is the Secret holding the callout's keypairs,
// among them the issuer seed that signs every identity the bus accepts.
func A2ACalloutKeysSecretName(agentName string) string {
	return A2ACalloutName(agentName) + a2aCalloutKeysSuffix
}

// A2ATaskSigningKeySecretName is the Secret holding the task-signing key the
// dispatcher signs per-task credentials with (#3889). Generated beside the
// callout's keys; only the dispatcher will mount it, and nothing mounts it yet.
func A2ATaskSigningKeySecretName(agentName string) string {
	return agentName + a2aTaskSigningKeySuffix
}

// A2ASessionSigningKeySecretName is the Secret holding the session-signing
// key (#5624): a keypair separate from the task-signing key, whose seed signs
// the claims-only credential for a person's own turn on a session pod, and
// whose public half the credential broker trusts for the session role alone.
// The A2A gateway mounts it.
func A2ASessionSigningKeySecretName(agentName string) string {
	return agentName + a2aSessionSigningKeySuffix
}

// A2ACapSigningKeySecretName is the Secret holding the capability-signing
// key (#9150): the A2A gateway signs the capability entries it mints with
// its seed, and the verifier checks those signatures against its public
// half. The gateway alone mounts it.
func A2ACapSigningKeySecretName(agentName string) string {
	return agentName + a2aCapSigningKeySuffix
}

// A2ANATSTLSSecretName is the Secret holding the bus's serving certificate
// and key, which the NATS pod mounts for its client listener.
func A2ANATSTLSSecretName(agentName string) string {
	return A2ANATSName(agentName) + a2aNATSTLSSuffix
}

// A2ANATSCASecretName is the Secret holding the CA the operator signs the
// bus's serving certificate with, private key included.
func A2ANATSCASecretName(agentName string) string {
	return A2ANATSName(agentName) + a2aNATSCASuffix
}

// A2ACredentialSecretNames is every Secret the operator renders with a bus
// credential in it, for a PlatformAgent of that name. The endings of these
// names are the bus forms of OperatorSecretNameForms, which
// IsOperatorCredentialSecretName reads, the rule that
// BusCredentialRoutes refuses a user volume by; a Secret added to the bus
// render that carries a credential belongs here, or the rule does not cover
// it.
func A2ACredentialSecretNames(agentName string) []string {
	return []string{
		A2ACredsSecretName(agentName),
		A2ANATSConfigSecretName(agentName),
		A2ACalloutKeysSecretName(agentName),
		// Not passwords, but a key either way: the serving key lets a pod
		// impersonate the bus to every client, and the CA key lets it mint
		// a certificate that does the same.
		A2ANATSTLSSecretName(agentName),
		A2ANATSCASecretName(agentName),
		// The task-signing seed: with a worker pod's own token, it scopes
		// that pod to any task of its profile.
		A2ATaskSigningKeySecretName(agentName),
		// The session-signing seed: with a session pod's own token, it signs
		// a claims-only credential for that pod's turn.
		A2ASessionSigningKeySecretName(agentName),
		// The capability-signing seed: it signs a capability entry the
		// verifier accepts.
		A2ACapSigningKeySecretName(agentName),
	}
}

// IsA2ACredentialSecretName reports whether name has the form of a Secret the
// operator renders with a bus credential in it, for a PlatformAgent of any
// name: a name and one of the endings of A2ACredentialSecretNames. It reads
// the bus forms of OperatorSecretNameForms, as IsOperatorCredentialSecretName
// does.
func IsA2ACredentialSecretName(name string) bool {
	return operatorSecretNameHasFamily(name, operatorSecretNameBus)
}

// inferenceKeySecretInfix sits between the agent's name and the class in an
// inference gateway caller-key Secret's name.
const inferenceKeySecretInfix = "-inference-key-"

// InferenceCallerKeysSecretName is the Secret holding the inference gateway's
// caller-key map, which the gateway mounts. The operator writes it.
const InferenceCallerKeysSecretName = "litellm-caller-keys" // #nosec G101 -- Secret name, not a credential

// IsInferenceKeySecretName reports whether name has the form of a Secret the
// operator writes the inference gateway's caller keys into, for a
// PlatformAgent of any name: <name>-inference-key-<class>, each class's key (a
// probe key among them), or the caller-key map. A caller is given its own
// class's key by the operator's render alone. It reads the inference forms
// of OperatorSecretNameForms, as IsOperatorCredentialSecretName does.
func IsInferenceKeySecretName(name string) bool {
	return operatorSecretNameHasFamily(name, operatorSecretNameInference)
}

// CredentialProxyCloudAPIRelayCABundleEnv names the combined CA bundle file
// rendered to the credential broker and its exec tier only when
// spec.proxy.trustCABundleForCloudAPIRelay is true.
const CredentialProxyCloudAPIRelayCABundleEnv = "CREDENTIAL_PROXY_CLOUD_API_RELAY_CA_BUNDLE" // #nosec G101 -- Environment variable name, not hardcoded credentials

// SensitiveEnvVars defines environment variables that are sensitive and cannot be
// overridden by user Deployment specs or injected into the credential proxy.
//
// Membership does two things, and both are needed: the validating webhook
// rejects a spec.deployment.env entry with one of these names, and
// mergeCredentialProxyEnv drops it. The webhook alone is not enough because
// the chart's default failurePolicy is Ignore, so an unreachable webhook
// admits the object with validation skipped; the drop is what actually holds,
// and the rejection is what tells the operator why.
var SensitiveEnvVars = map[string]struct{}{
	"API_SERVER_KEY": {},
	// Not a secret, unlike its neighbours: this is the read-only gate, and
	// setting it to "false" disables every refusal the credential proxy makes
	// for every command, agent and cluster in the Pod. It was already dropped
	// silently on the way to the sidecar, which left an operator patching the
	// CR, seeing it accepted, and getting no behaviour change and no
	// explanation. Naming it here turns that into a field.Forbidden on
	// spec.deployment.env[i].name.
	"CREDENTIAL_PROXY_ENFORCE_READ_ONLY": {},
	"HERMES_HOME":                        {},
	// The A2A bus wiring the operator renders. The agent
	// container's credential is a projected ServiceAccount token since A5, not
	// a password, but the address is still the thing that decides who receives
	// it: a CR-set NATS_URL would send the bearer token to a server of the
	// setter's choosing, in the CONNECT frame, in the clear. The token is
	// audience-bound so it does not authenticate anywhere else, but it still
	// names this ServiceAccount to whoever catches it, and egress rule 7
	// permits 443 to the internet whenever FQDN policy is off.
	//
	// A2A_BUS_USER picks the inbox prefix the client pins. It is not a
	// credential — the grants come from the callout's answer about the
	// ServiceAccount — so the failure it buys is denial rather than
	// escalation: a wrong value connects and then times out on every reply.
	// Reserved anyway, because a control whose subject can silently break it
	// is the same argument as the one below.
	//
	// NATS_USER and NATS_PASSWORD are no longer rendered into the agent
	// container and stay reserved regardless. The Hermes bridge sidecar still
	// authenticates with both, and a spec.deployment.env entry is the wrong
	// place to decide which identity anything in this pod connects as.
	// A2A_BUS_TOKEN_FILE is the same argument one step stronger: it names the
	// file the client reads and presents as its bearer token, and the client
	// prefers an explicitly set value over the projected path with no
	// fallback. Denial rather than escalation, and the reason is the audience
	// alone: automountServiceAccountToken is false, but the container is not
	// tokenless — it holds the broker-audience projection at
	// /var/run/secrets/kubeagents/credential-proxy, and a sidecar or an
	// extraVolumes entry can put more files in reach. Redirecting to any of
	// them presents a token minted for somebody else's audience, which the bus
	// refuses at connect. What the reservation buys is that the operator never
	// sets this variable, so a spec.deployment.env entry naming it is never
	// anything but an override of the projection.
	"A2A_BUS_TOKEN_FILE": {},
	"A2A_BUS_USER":       {},
	// A2A_NOTIFY_PLATFORM turns the agent's proactive posts from Hermes to
	// the gateway's chat.notify route. It holds every platform whose route is
	// armed under the next stack with a home channel set on the CR,
	// comma-separated, Chat first; the agent adds a learned Slack channel or
	// Chat space after those and sends home posts to every armed route when
	// no platform has a home. An
	// override either way leaves posts going to a platform that is not there.
	"A2A_NOTIFY_PLATFORM": {},
	// A2A_NOTIFY_CONVERSATIONS holds every route the gateway arms,
	// comma-separated. The kanban notifier reports back on it to the gateway
	// conversation a card was filed in, and the agent sends home posts to
	// every armed route when no platform has a home channel.
	// The operator renders it exactly when the gateway arms the route.
	"A2A_NOTIFY_CONVERSATIONS":     {},
	"KUBE_AGENTS_ENABLED_PROFILES": {},
	// NATS_CA_FILE names the CA the client trusts the bus by. An override is
	// the TLS half of a redirected NATS_URL: pointed at a CA of the setter's
	// choosing, the client accepts a server that CA signed as the bus, and
	// hands it the bearer token at CONNECT.
	"NATS_CA_FILE":      {},
	"NATS_URL":          {},
	"NATS_USER":         {},
	"NATS_PASSWORD":     {},
	"VCS_FORGES_CONFIG": {},
	// EXTERNAL_MCP_SERVERS_CONFIG names the file with the external MCP
	// servers that are on (spec.integration.mcpServers). An override would
	// point the broker at a list the operator did not render.
	"EXTERNAL_MCP_SERVERS_CONFIG": {},
	// Universe-domain variables decide which Google API host receives the
	// credential proxy's cloud-platform access token and which universe the
	// watchers and relays address. Only spec.harness.universeDomain (or the
	// operator's metadata-server detection) may set them; a spec.deployment.env
	// entry would redirect Google tokens outside the install's universe.
	GoogleCloudUniverseDomainEnv: {},
	CloudSDKUniverseDomainEnv:    {},
	KubeProxyUniverseDomainEnv:   {},
	// CredentialProxyCloudAPIRelayCABundleEnv opts the credential broker's
	// Google API relays into verifying upstream Google API certificates against
	// the outbound proxy's CA bundle instead of the public roots only. Only
	// spec.proxy.trustCABundleForCloudAPIRelay may set it; a spec.deployment.env
	// entry would widen the relay's TLS trust and expose its Google access
	// token to a re-signing proxy without an explicit spec.proxy opt-in.
	CredentialProxyCloudAPIRelayCABundleEnv: {},
}

// IsSensitiveEnvVar reports whether name is reserved in SensitiveEnvVars or
// carries a reserved Cloud SDK endpoint-override prefix.
func IsSensitiveEnvVar(name string) bool {
	if _, ok := SensitiveEnvVars[name]; ok {
		return true
	}
	return strings.HasPrefix(name, CloudSDKEndpointOverridesEnvPrefix)
}

// ReservedVolumeNames defines pod volume names the operator renders itself and
// a user-authored container must not mount or shadow.
//
// The same two-layer shape as SensitiveEnvVars above, and for the same reason:
// the validating webhook rejects a spec.deployment field that names one of
// these, and the render strips it. The webhook alone is not enough because the
// chart's default failurePolicy is Ignore; the strip is what holds, and the
// rejection is what says why.
//
// FIVE fields, because spec.deployment has five user-authored volume and mount
// surfaces and a reservation that covers four of them is not a reservation:
// sidecars[].volumeMounts, initContainers[].volumeMounts, sidecarVolumes,
// extraVolumes and extraVolumeMounts. The last one was the miss. It names no
// container, so it does not read like a mount surface at all — but
// buildBaseContainers appends it verbatim to the platform-agent container AND
// to platform-agent-dashboard, which put the projected bus token into a second
// container with the CR never mentioning one. spec.deployment.storages is NOT
// in the list and does not need to be: it renders a PersistentVolumeClaim
// volume under the name plus a "-vol" suffix, so it cannot collide with a name
// in this map or carry a token projection. It can collide with the agent Pod's
// other operator volumes, several of which end in "-vol"; the controller's
// StorageDropped covers that (#9045).
//
// This map is the NAME half. It shipped alone first, and a check on names
// alone left the volume SOURCE unexamined: a differently-named projected
// volume whose serviceAccountToken.audience is `a2a-bus`, mounted into a
// sidecar, minted the same credential and was admitted (established by
// execution: a sidecarVolumes entry named innocuous-cache projecting that
// audience rendered intact and the sidecar authenticated as `agent`), and a
// volume mounting the credentials Secret needed no token at all. The SOURCE
// half is BusCredentialRoutes below, keyed on the audience and on the name
// rule for the operator's own Secrets (IsOperatorCredentialSecretName).
//
// A hostPath entry on those same two lists is refused by a source check too,
// and the render drops it and every mount naming it whether or not the
// webhook ran (gke-labs#1675). That one is not part of this pair: it guards
// the node filesystem, not the bus credential.
//
// Which fixes the terms this should be read on. KSA tokens are pod-scoped and
// the callout cannot see which container presented one, so neither a name nor
// an audience reservation is a boundary against a hostile sidecar; it is a
// guard against a misconfiguration. Worth having on those terms for the reason
// agentForbiddenVolumeNames gives for the same class in
// credential_proxy_manifests.go: the CR is authored by the platform operator
// and not by the agent — buildPlatformLocalRole grants the agent
// get/list/watch on its own CR and nothing more, and no tenant-facing or
// aggregated role on platformagents ships — so this is a configuration hazard
// rather than an escape, guarded because nothing else would notice. That rests
// on who may write the CR, which makes it re-decidable rather than settled: a
// delegable role, or the CR moving into a repo the agent can open pull
// requests against, changes the answer. BusCredentialRoutes below is the
// source half of this reservation: the audience route, and the Secret route
// that is cheaper than it.
//
// Two members. The first, `a2a-bus-token`, is the projected ServiceAccount token the
// platform-agent container presents to the bus, and it is
// that container's alone — the auth callout resolves the POD's ServiceAccount,
// so any other container mounting this token is a second workload wearing the
// agent's bus identity. One that also holds bridge-password would hold the
// union of the two grant sets, which is the retired `worker` credential rebuilt
// out of a volumeMount. See a2aStripBusTokenMounts and, for the fifth field,
// a2aStripBusTokenVolumeMounts.
//
// The watchers' broker token is the second member, in either mode: it is
// projected into the gateway's agent-api-auth container alone, and any other
// container holding it holds the broker's watcher role (every fleet cluster's
// events and named objects). BusCredentialRoutes below is the source half of
// both reservations, and the controller's watcherTokenSourceNames strips both
// halves at render and reports them on VolumesDropped.
var ReservedVolumeNames = map[string]struct{}{
	"a2a-bus-token":        {},
	WatcherTokenVolumeName: {},
}

// A2ANATSCAVolumeName and A2ANATSCAMountPath are the agent pod's bus CA
// bundle: the volume the operator renders from the bundle ConfigMap, and where
// it mounts it in the platform-agent container. Reserved differently from
// ReservedVolumeNames above (#3698). The bundle is public, so a container
// mounting it by name is legitimate and is left alone. The reservation is on
// shadowing: a CR volume under this name gives a pod with two volumes of one
// name, and a mount at this path gives a container with two mounts at one
// path, both of which the API server refuses, wedging every reconcile of the
// CR. A mount under the path (a subPath file over the bundle's ca.crt) or
// above it (/etc) is admitted by the API server but replaces or hides the
// bundle the agent verifies the bus with, so those are refused too
// (A2ANATSCAMountPathOverlaps). The webhook refuses all of them and the render
// drops them.
const (
	A2ANATSCAVolumeName = "a2a-nats-ca"
	A2ANATSCAMountPath  = "/etc/a2a-nats-ca"
)

// IsA2ANATSCAMountPath reports whether p names the bus CA bundle's mount path,
// ignoring a trailing slash or other spelling path.Clean folds.
func IsA2ANATSCAMountPath(p string) bool {
	return p != "" && path.Clean(p) == A2ANATSCAMountPath
}

// A2ANATSCAMountPathOverlaps reports whether a mount at p, in the container
// that holds the bus CA bundle, would collide with it, replace part of it, or
// hide it: p is the bundle's mount path, a path under it, or one of its
// parents ("/", "/etc").
func A2ANATSCAMountPathOverlaps(p string) bool {
	if p == "" {
		return false
	}
	c := path.Clean(p)
	return c == A2ANATSCAMountPath ||
		strings.HasPrefix(c, A2ANATSCAMountPath+"/") ||
		strings.HasPrefix(A2ANATSCAMountPath, strings.TrimSuffix(c, "/")+"/")
}

// ReservedVolumePrefixes lists volume name prefixes reserved for operator-managed
// forge credential and CA projections (`vcs-forge-credentials-*`, `vcs-forge-ca-*`)
// and external MCP server credential projections (`external-mcp-credentials-*`).
var ReservedVolumePrefixes = []string{
	ForgeCredentialVolumePrefix,
	ForgeCAVolumePrefix,
	ExternalMCPCredentialVolumePrefix,
}

// BusCredentialRouteKind says which of the two sources a user-authored volume
// used to reach the bus or watcher credential without naming the reserved volume.
type BusCredentialRouteKind string

const (
	// BusCredentialRouteAudience is a projected serviceAccountToken source whose
	// audience is A2ABusTokenAudience: a valid bus token for the pod's
	// ServiceAccount, under whatever volume name the CR chose.
	BusCredentialRouteAudience BusCredentialRouteKind = "audience"
	// BusCredentialRouteWatcherAudience is a projected serviceAccountToken source
	// whose audience is WatcherTokenAudience: a valid watcher-role token for the
	// credential proxy, under whatever volume name the CR chose.
	BusCredentialRouteWatcherAudience BusCredentialRouteKind = "watcher-audience"
	// BusCredentialRouteAgentAPIAuthAudience is a projected
	// serviceAccountToken source whose audience is
	// A2AAgentAPIAuthBusTokenAudience: a bus token for the principal the
	// callout maps to the agent-api-auth container alone.
	BusCredentialRouteAgentAPIAuthAudience BusCredentialRouteKind = "agent-api-auth-audience" // #nosec G101 -- route kind name, not a credential
	// BusCredentialRouteAlertWebhookAudience is a projected
	// serviceAccountToken source whose audience is
	// A2AAlertWebhookBusTokenAudience: a bus token for the alert-webhook
	// principal, which the operator projects into no container.
	BusCredentialRouteAlertWebhookAudience BusCredentialRouteKind = "alert-webhook-audience" // #nosec G101 -- route kind name, not a credential
	// BusCredentialRouteSecret is a volume that mounts a Secret with the name of
	// one that the operator writes for its own workloads
	// (IsOperatorCredentialSecretName: the bus credentials and the inference
	// gateway's caller keys), either as a `secret` volume or as a projected
	// `secret` source.
	BusCredentialRouteSecret BusCredentialRouteKind = "secret"
)

// BusCredentialRoute is one way a user-authored volume would hand the A2A bus
// credential to whichever container mounts it. Source is the index into
// projected.sources the route was found at, or BusCredentialRouteVolumeSource
// when it is the volume's own `secret` field. Secret is the Secret's name for
// a Secret route, empty otherwise. Not an API type, so no deepcopy.
// +kubebuilder:object:generate=false
type BusCredentialRoute struct {
	Kind   BusCredentialRouteKind
	Source int
	Secret string
}

// BusCredentialRouteVolumeSource is the Source of a route found on the volume
// itself rather than on one of a projected volume's sources.
const BusCredentialRouteVolumeSource = -1

// BusCredentialRoutes lists the ways a user-authored volume would deliver the
// A2A bus credential, regardless of the volume's name. Empty for a volume that
// would not. ReservedVolumeNames above is the name half of the same
// reservation; this is the source half, and the webhook refuses what it finds
// while the render strips it (see a2aStripBusCredentialSources in the
// controller).
//
// Two routes. A projected serviceAccountToken for A2ABusTokenAudience (or
// A2AAgentAPIAuthBusTokenAudience, the agent-api-auth container's own, or
// A2AAlertWebhookBusTokenAudience, the alert-webhook principal's) is the
// token the platform-agent container presents, minted for the pod's
// ServiceAccount, so the name on the volume changes nothing about what the
// callout sees. The Secrets in A2ACredentialSecretNames need no token minting
// at all and are the cheaper route; a check on the audience alone would narrow
// the expensive route and advertise the cheap one. There are eight of them:
// the creds Secret holds the static passwords (`bridge-password` among them),
// the nats-config Secret holds nats.conf with every one of those passwords
// inline, the callout-keys Secret holds the issuer seed that signs every
// identity the bus accepts, which is worth more than any password in the
// others, and the two TLS Secrets hold the keys that let a pod pass as the
// bus: the serving key, and the CA key that can mint another. The sixth holds
// the dispatcher's task-signing seed, the seventh the gateway's
// session-signing seed, and the eighth the gateway's capability-signing seed.
//
// The Secret route reads the form of the name, by the name rule of the volume
// refusals, IsOperatorCredentialSecretName, and no agent's name. So it also
// finds a Secret with the name of an inference gateway caller key, which the
// operator gives to each caller itself, and a Secret of an administrator's
// own that has such a name.
//
// Volume shapes only. A `secret` volume and a projected `secret` source are
// the two volume shapes that put a Secret's data in the container; the other
// volume sources that name a Secret (csi.nodePublishSecretRef, the storage
// drivers' secretRef fields) hand it to a node plugin rather than to the
// container. What this does NOT cover is env: `env[].valueFrom.secretKeyRef`
// and `envFrom[].secretRef` on a sidecar deliver the same bytes and are not
// checked here. That is deliberate rather than an oversight. The bridge
// sidecar's documented configuration (a2a/docs/hermes-bridge.md) is a
// secretKeyRef to `bridge-password` on the creds Secret, so a refusal on env
// would refuse the supported bridge; which keys a sidecar may read by env is
// a policy this reservation does not set. The issue this closes scoped the
// Secret half to volumes (its precedent, agentForbiddenVolumeNames, is
// volume-keyed too); the env half is a decision still owed.
//
// What this is, so the guard is not read as more than it is: KSA tokens are
// pod-scoped and the callout cannot tell which container presented one, so
// neither this nor the name reservation is a boundary against a hostile
// sidecar. It is a guard against a misconfiguration by the CR's author, who is
// the platform operator (ReservedVolumeNames says why that is the actor), and
// it is worth having on those terms because nothing else would notice.
func BusCredentialRoutes(v corev1.Volume) []BusCredentialRoute {
	var routes []BusCredentialRoute
	if v.Secret != nil && IsOperatorCredentialSecretName(v.Secret.SecretName) {
		routes = append(routes, BusCredentialRoute{Kind: BusCredentialRouteSecret, Source: BusCredentialRouteVolumeSource, Secret: v.Secret.SecretName})
	}
	if v.Projected != nil {
		for i, src := range v.Projected.Sources {
			if src.ServiceAccountToken != nil {
				switch src.ServiceAccountToken.Audience {
				case A2ABusTokenAudience:
					routes = append(routes, BusCredentialRoute{Kind: BusCredentialRouteAudience, Source: i})
				case WatcherTokenAudience:
					routes = append(routes, BusCredentialRoute{Kind: BusCredentialRouteWatcherAudience, Source: i})
				case A2AAgentAPIAuthBusTokenAudience:
					routes = append(routes, BusCredentialRoute{Kind: BusCredentialRouteAgentAPIAuthAudience, Source: i})
				case A2AAlertWebhookBusTokenAudience:
					routes = append(routes, BusCredentialRoute{Kind: BusCredentialRouteAlertWebhookAudience, Source: i})
				}
			}
			if src.Secret != nil && IsOperatorCredentialSecretName(src.Secret.Name) {
				routes = append(routes, BusCredentialRoute{Kind: BusCredentialRouteSecret, Source: i, Secret: src.Secret.Name})
			}
		}
	}
	return routes
}

type HermesSpec struct {
	// DashboardEnabled toggles the AGENT_DASHBOARD environment variable.
	// +kubebuilder:default=true
	// +optional
	DashboardEnabled *bool `json:"dashboardEnabled,omitempty"`

	// PluginsDebug toggles the AGENT_PLUGINS_DEBUG environment variable.
	// +kubebuilder:default=false
	// +optional
	PluginsDebug *bool `json:"pluginsDebug,omitempty"`

	// AgentHome is the path to the AGENT_HOME directory.
	// +kubebuilder:default="/opt/data"
	// +optional
	AgentHome string `json:"agentHome,omitempty"`

	// ApiServerSecretRef references the Secret key holding API_SERVER_EXTERNAL_KEY,
	// the credential outside callers present to the credential-proxy sidecar. It
	// does not set API_SERVER_KEY: the value the Hermes API server itself validates
	// is the non-secret loopback sentinel `cluster-internal-trusted`, a compile-time
	// constant the sidecar swaps in once it has authenticated the caller.
	// +optional
	ApiServerSecretRef *corev1.SecretKeySelector `json:"apiServerSecretRef,omitempty"`

	// SessionKVApiKeySecretRef references the Secret key holding the bearer
	// token for the pod-local Session KV server on port 8699. Distinct from
	// API_SERVER_KEY, which is that loopback sentinel and would authenticate
	// nothing here.
	// +optional
	SessionKVApiKeySecretRef *corev1.SecretKeySelector `json:"sessionKVApiKeySecretRef,omitempty"`

	// SessionKVSaltSecretRef references the Secret key holding the HMAC salt
	// used to pseudonymise chat identities before they reach session metadata,
	// audit logs, or OTel spans. When absent the agent generates a per-pod salt
	// and logs a warning: hashes then stop correlating across restarts.
	// +optional
	SessionKVSaltSecretRef *corev1.SecretKeySelector `json:"sessionKVSaltSecretRef,omitempty"`
}

// HarnessSpec configures the core execution environment and framework-level settings for the agent.
// This extracts environmental context that doesn't belong in infrastructure blocks.
type HarnessSpec struct {
	// ClusterName is the logical name of the cluster (either where the agent is running or the target cluster).
	// +kubebuilder:validation:Pattern=`^[a-z0-9][a-z0-9-]*$`
	// +kubebuilder:validation:MaxLength=63
	// +required
	ClusterName string `json:"clusterName,omitempty"`

	// Location is the geographical location or cloud region.
	// +kubebuilder:validation:Pattern=`^[a-z0-9][a-z0-9-]*$`
	// +kubebuilder:validation:MaxLength=63
	// +required
	Location string `json:"location,omitempty"`

	// ProjectID is the GCP Project ID of the cluster.
	// Required alongside ClusterName and Location: the credential proxy only
	// renders its bootstrap (the `gcloud container clusters get-credentials`
	// that gives the agent a usable kubectl context) when all three are set.
	// Omitting it leaves every kubectl call in the sidecar pointed at
	// localhost:8080. See buildCredentialProxyEnv.
	// A plain, domain-scoped (example.com:my-project) or partitioned ID.
	// +kubebuilder:validation:Pattern=`^([a-z0-9][a-z0-9.-]*:)?[a-z0-9][a-z0-9-]*$`
	// +kubebuilder:validation:MaxLength=128
	// +required
	ProjectID string `json:"projectId,omitempty"`

	// UniverseDomain is the Google Cloud API universe domain for this install
	// (for example, "googleapis.com" on standard Google Cloud, or a custom API
	// domain on Google Cloud Dedicated / Sovereign Cloud). When omitted, the
	// operator probes the GKE metadata server
	// (/computeMetadata/v1/universe/universe-domain) and falls back to
	// "googleapis.com" outside GCE/GKE. One PlatformAgent spans a single
	// universe domain: when set and the host metadata server reports a
	// different universe domain, the operator refuses the mismatch and marks
	// the CR Degraded with reason UniverseDomainMismatch rather than sending
	// tokens across universe boundaries.
	// +kubebuilder:validation:MaxLength=253
	// +kubebuilder:validation:Pattern=`^[a-z0-9]([a-z0-9-]{0,61}[a-z0-9])?(\.[a-z0-9]([a-z0-9-]{0,61}[a-z0-9])?)+$`
	// +optional
	UniverseDomain string `json:"universeDomain,omitempty"`

	// SessionWorker configures the session pods the gateway spawns for
	// conversations.
	// +optional
	SessionWorker *SessionWorkerSpec `json:"sessionWorker,omitempty"`

	// Hermes configures the internal event-routing or agent framework.
	// +optional
	Hermes *HermesSpec `json:"hermes,omitempty"`

	// Memory configures agent memory settings.
	// +optional
	Memory *MemorySpec `json:"memory,omitempty"`

	// EventWatcher configures cluster event ingestion — the k8s-event-watcher that
	// turns cluster warnings into autonomous triage sessions. Its `enabled: false`
	// is the emergency stop for an event storm.
	// +optional
	EventWatcher *EventWatcherSpec `json:"eventWatcher,omitempty"`

	// DriftDetector configures out-of-band change detection — the drift-detector
	// that reads GKE admin-activity audit records from a Pub/Sub subscription and
	// turns the ones a person made outside git into triage cards. Off unless asked
	// for, unlike EventWatcher above.
	// +optional
	DriftDetector *DriftDetectorSpec `json:"driftDetector,omitempty"`

	// StallWatch tunes the controller stall watch — the stall-watch cron job on the
	// Platform Agent's roster that sweeps the fleet for controllers that stopped
	// making progress and raises an alert for each new stall. Absent keeps the
	// watch's built-in behaviour.
	// +optional
	StallWatch *StallWatchSpec `json:"stallWatch,omitempty"`

	// Tuning sets per-persona execution limits. Unset values keep the defaults
	// baked into the agent image.
	// +optional
	Tuning *TuningSpec `json:"tuning,omitempty"`

	// Retention bounds how long the agent keeps its own working data: the session
	// history in every profile's state.db and its rotated log files. Absent keeps
	// the operator's default.
	// +optional
	Retention *RetentionSpec `json:"retention,omitempty"`

	// Experimental holds opt-in behaviour that is not supported and may change
	// or disappear in any release.
	// +optional
	Experimental *ExperimentalSpec `json:"experimental,omitempty"`
}

// RetentionSpec sets how long the agent keeps its working data.
type RetentionSpec struct {
	// SessionDays is how many days of inactivity an ended session is kept before
	// Hermes' own pruning deletes it, with its messages and transcript files, in
	// every profile: the front door's conversations, the Platform Agent's, and each
	// Cluster Agent's. Rotated log backups older than this are removed too. Open,
	// pinned and mid-turn sessions are never pruned, and the daily job pins a
	// session another still points to as its parent before it prunes. Unset uses the operator's default
	// (defaultSessionRetentionDays in the controller, 90). The minimum is 90 for
	// now: some readers follow a session's lineage further than the parent guard
	// has been shown to hold below that. Lowering it deletes the older history at
	// the next daily prune.
	// +kubebuilder:validation:Minimum=90
	// +kubebuilder:validation:Maximum=365
	// +optional
	SessionDays *int `json:"sessionDays,omitempty"`
}

// ExperimentalSpec gathers the unsupported switches. Nothing here carries a
// compatibility promise: a field may change meaning, change default, or be
// removed outright between releases, and an install that depends on one is
// expected to be re-checked at every upgrade. Fields belong here while the
// question they answer is still open — once the answer is settled the switch
// either graduates into a supported spec block or goes away.
type ExperimentalSpec struct {
	// PlatformFrontDoor makes the Platform Agent the profile the Hermes gateway
	// runs as, so chat messages are handled by it directly instead of arriving
	// at the Chat Agent, which delegates through the router and the kanban board.
	//
	// The trade is the Chat Agent's whole reason for existing: its lockdown (a
	// router with three toolsets) is what keeps an inbound message from reaching
	// the full Platform Agent tool surface before a card and a worker turn have
	// framed it. With this on, an inbound message reaches that surface directly.
	//
	// One gateway means one profile, so this is not additive: while it is on, the
	// Chat Agent persona sees no chat at all.
	// +kubebuilder:default=false
	// +optional
	PlatformFrontDoor *bool `json:"platformFrontDoor,omitempty"`

	// ShellSandbox tunes the agent's shell sandbox — the separate pod it reaches
	// over SSH, where every command it runs executes. The sandbox itself is not
	// optional; this block sets its image and its container runtime. See
	// docs/designs/agent-shell-sandboxing.md.
	// +optional
	ShellSandbox *ShellSandboxSpec `json:"shellSandbox,omitempty"`
}

// ShellSandboxSpec configures the per-agent shell sandbox: a StatefulSet running
// sshd, which Hermes' `ssh` terminal backend points at. Every tool that reaches a
// shell — terminal, the four file tools, and execute_code — follows the backend,
// so the agent's whole execution surface is in that pod.
//
// Experimental because the shape of the spec is still open — whether the sandbox
// belongs to this operator at all is listed as unresolved in the design.
type ShellSandboxSpec struct {
	// Enabled is retained so that an install carrying `enabled: true` still
	// applies, and so that `enabled: false` is refused rather than silently
	// ignored. The sandbox is not optional: the agent image ships no kubectl,
	// gcloud, gh or git, so an agent without a sandbox has no shell tools at
	// all, and running them back in the gateway pod is the arrangement this
	// design exists to end. Setting it false parks the agent Degraded with
	// reason ShellSandboxCannotBeDisabled and changes nothing about the running
	// workload.
	//
	// The sandbox needs a keypair in the agent's credential Secret
	// (SANDBOX_SSH_PRIVATE_KEY) and its public half in
	// <agent>-shell-authorized-keys. Every install surface mints both; an
	// install that predates them gets them from upgrade.sh. With no key, the
	// sandbox runs and the agent cannot log into it.
	// +optional
	Enabled *bool `json:"enabled,omitempty"`

	// Image overrides the sandbox image. Empty takes the operator's own default,
	// which the install surfaces set from the same tag inventory as every other
	// image (AGENT_SANDBOX_IMAGE).
	// +optional
	Image string `json:"image,omitempty"`

	// RuntimeClassName runs the sandbox pod under a sandboxed container runtime,
	// `gvisor` being the one GKE offers. This is a second boundary and not the
	// one the sandbox is built on: unbinding the ServiceAccount is what takes the
	// cloud credential away, and a shell running as a different pod is what takes
	// the agent's filesystem away. What this adds is protection of the node from
	// the code the model runs, by putting a user-space kernel between that code
	// and the host's syscall surface.
	//
	// Separate from deployment.availability.runtimeClassName, which governs the
	// agent pod, because the two pods do not want the same answer. The agent pod
	// holds SQLite databases whose WAL mode gVisor corrupts on the gofer-backed
	// mount (#610). Setting the agent pod's field pins Hermes' own databases
	// (state.db, kanban.db and the stores Hermes opens the same way) and the
	// session KV store this repository runs beside Hermes to the DELETE
	// journal mode. The sandbox pod holds none.
	// Splitting the field is what lets an install sandbox the untrusted pod
	// without sandboxing, or slowing, the trusted one.
	//
	// On GKE Standard this needs a node pool created with `--sandbox
	// type=gvisor`; the operator reports Degraded rather than leaving the pod
	// Pending if the named RuntimeClass does not exist. GKE adds the node pool's
	// taint toleration itself, so nothing else has to be set here.
	// +optional
	RuntimeClassName *string `json:"runtimeClassName,omitempty"`

	// Resources overrides the shell container's requests and limits. Each key
	// set here replaces the operator's default for that key and the rest keep
	// their defaults, as spec.deployment.credentialProxy.resources and
	// spec.deployment.agentAPIAuth.resources do and unlike
	// spec.deployment.resources, which replaces the agent container's block
	// wholesale: a CR that sets only requests.memory keeps the default 200m CPU
	// request, 2 CPU limit and 2Gi memory limit. The shell is where every
	// model-authored command runs, so a fleet sweep that fans out many kubectl
	// calls at once is bounded by this container's memory. The sandbox's
	// memory guard stops the largest command before the container reaches its
	// limit and logs a shell-memory-guard "killed" line, or a "no-candidate"
	// line when many small commands fill it; either is the sign to raise it; on GKE Autopilot without bursting the limits are set equal to
	// the requests, so there requests.memory is the figure to raise, with
	// limits.memory to match. Only cpu, memory and ephemeral-storage are
	// accepted: the container declares cpu and memory, and an
	// ephemeral-storage limit set alone becomes its request by the API
	// server's defaulting. The operator refuses a
	// request above its limit, a negative quantity, a zero limit, an
	// unrepresentable byte or CPU count and claims, because the sandbox pod
	// declares no resourceClaims. A refused override, including an edit of one
	// that was valid, renders the shell at the sizing profile's row (the
	// operator's defaults under small) until it is corrected, and the
	// operator reports Degraded with reason InvalidShellSandboxResources when no higher-ranked Degraded cause is
	// present, the agent staying Ready, whether or not the validating webhook
	// is enabled. Where the webhook is on, it refuses the edit at apply. The
	// webhook warns when memory per CPU on the requests pair leaves the band
	// GKE Autopilot admits unchanged, and when a cpu or memory limit is set
	// without the same key under requests, for the reasons the credential-proxy
	// field documents. A change rolls the shell pod, as an image change does.
	// The image-trees init container, and the gateway pod's sandbox-ssh-key
	// init container and sandbox-credential-cleanup sidecar, keep their own
	// fixed figures.
	// +optional
	Resources *corev1.ResourceRequirements `json:"resources,omitempty"`
}

// EventWatcherSpec configures the k8s-event-watcher, which runs as a peer service
// inside the credential-proxy sidecar alongside Envoy and the credential runtime.
// It streams warning events from every watched cluster, deduplicates them, and posts
// each surviving incident to the pod-local Session KV server, which starts an
// autonomous triage session for it.
type EventWatcherSpec struct {
	// Enabled controls whether the watcher is started at all. Absent means started:
	// the watcher is how a fleet notices its own incidents, so only an explicit
	// false turns it off.
	//
	// This is an emergency stop, not a tuning knob. It exists for the case where
	// events arrive faster than the agent can triage them — a fleet-wide rollout
	// gone wrong, a node pool flapping — and the cheapest way to get the agent back
	// is to cut the inflow rather than to chase the cards it has already been given.
	// It is all-or-nothing across every watched cluster. To silence one noisy
	// namespace, cluster, reason or workload, use alertExclude below.
	//
	// Three consequences to know before pressing it:
	//
	//   - It rolls the pod. The value reaches the sidecar as an environment variable,
	//     so changing it rewrites the pod template. During a storm that restart is
	//     usually wanted anyway — it is also what ends the sessions already running.
	//   - It stops the inflow only. Kanban cards and sessions created from events
	//     already delivered keep running and still have to be dealt with on the board.
	//   - Nothing turns it back on. An install left with the watcher off has no
	//     incident detection at all while the container stays Ready, which is why the
	//     operator reports the off state as an `EventWatcher` condition on the CR
	//     instead of letting it sit unremarked in the spec.
	// +kubebuilder:default=true
	// +optional
	Enabled *bool `json:"enabled,omitempty"`

	// AlertExclude lists events that open no incident: no alert, no triage card,
	// no share of the daily alert ceiling. Their clusters stay in scope, so the
	// agent still reads them when asked; spec.scope.exclude is what hides a
	// cluster. An event is excluded when any rule matches it.
	//
	// The watcher counts what the rules hold back in
	// k8s_event_watcher_events_filtered_total{gate="alert_excluded"}, and the
	// end-of-day recap states how many events and workloads they held back and
	// names the noisiest workloads. A change is in force within about two
	// minutes, without a pod restart: the operator writes the list to a
	// ConfigMap that the watcher reads again every minute. If the agent image
	// is older than the operator, a change applies at the next pod restart.
	// When this list is set, it replaces a WATCHER_ALERT_EXCLUDE entry in
	// spec.deployment.env; a move between the two rolls the pod once.
	// +listType=atomic
	// +kubebuilder:validation:MaxItems=64
	// +optional
	AlertExclude []EventWatcherAlertExcludeRule `json:"alertExclude,omitempty"`

	// CapacityMetricsEnabled opts into polling Cloud Monitoring for sustained
	// GKE ComputeClass unable_to_provision pending-pod metrics through the
	// credential proxy's Monitoring route. Defaults to false when omitted.
	//
	// Enabling this requires a credential proxy image whose policy admits the
	// Monitoring timeSeries read route and roles/monitoring.viewer on the
	// broker's Google service account. Installs running the legacy
	// stockout-investigator plugin should keep this false so the two paths do
	// not compete.
	//
	// Like alertExclude, a change takes effect without rolling the gateway pod:
	// the operator writes ccc-watch.json into the event-watcher ConfigMap and
	// the watcher re-reads it on each poll tick.
	// +optional
	CapacityMetricsEnabled *bool `json:"capacityMetricsEnabled,omitempty"`
}

// EventWatcherAlertExcludeRule is one alertExclude entry. Every part is
// optional, and the rule matches an event when every part it sets matches.
// Each string part has a length bound and a pattern of characters that JSON
// writes as themselves, so the whole list, which reaches the watcher as one
// environment value, stays well under the kernel's 128 KiB limit on one.
// There is no label selector: an event carries its own labels, not the
// labels of the object it is about.
// +kubebuilder:validation:XValidation:rule="has(self.cluster) || has(self.namespace) || has(self.reason) || has(self.kind) || (has(self.name) && self.name != '*')",message="an alertExclude rule sets at least one of cluster, namespace, reason, kind or name (a bare * is not enough): a rule with none would silence every alert, and enabled: false is the emergency stop"
type EventWatcherAlertExcludeRule struct {
	// Cluster limits the rule to one cluster.
	// +optional
	Cluster *EventWatcherAlertExcludeCluster `json:"cluster,omitempty"`

	// Namespace limits the rule to events from one namespace. Matched exactly.
	// +kubebuilder:validation:MaxLength=63
	// +kubebuilder:validation:Pattern=`^[a-z0-9]([-a-z0-9]*[a-z0-9])?$`
	// +optional
	Namespace string `json:"namespace,omitempty"`

	// Reason limits the rule to one event reason, matched without regard to
	// case. It matches the event's reason or the family the watcher groups it
	// in, so CrashLoopBackOff also matches kubelet's BackOff events for a
	// restarting container, and ImagePullBackOff matches ErrImagePull.
	// +kubebuilder:validation:MaxLength=128
	// +kubebuilder:validation:Pattern=`^[A-Za-z][-_.A-Za-z0-9]*$`
	// +optional
	Reason string `json:"reason,omitempty"`

	// Kind limits the rule to events about one kind of object, such as Pod or
	// Node. Matched without regard to case.
	// +kubebuilder:validation:MaxLength=63
	// +kubebuilder:validation:Pattern=`^[A-Za-z][A-Za-z0-9]*$`
	// +optional
	Kind string `json:"kind,omitempty"`

	// Name limits the rule to events about one object, by its name. A trailing
	// * makes the rest a prefix, since a pod's name carries generated suffixes:
	// payments-api-* matches every pod of that Deployment. A bare * is written
	// by leaving name out.
	// +kubebuilder:validation:MaxLength=253
	// +kubebuilder:validation:Pattern=`^([a-z0-9]([-a-z0-9]*[a-z0-9])?(\.[a-z0-9]([-a-z0-9]*[a-z0-9])?)*|[a-z0-9][-.a-z0-9]*\*)$`
	// +optional
	Name string `json:"name,omitempty"`
}

// EventWatcherAlertExcludeCluster names a cluster by the keys spec.scope uses.
// A projectId or location the event does not carry is not compared: the
// watcher's own cluster has neither until its Cluster Agent profile exists.
type EventWatcherAlertExcludeCluster struct {
	// ProjectID is the cluster's Google Cloud project, plain (my-project) or
	// domain-scoped (example.com:my-project).
	// +kubebuilder:validation:MaxLength=128
	// +kubebuilder:validation:Pattern=`^([a-z0-9.-]+:)?[a-z]([-a-z0-9]*[a-z0-9])?$`
	// +optional
	ProjectID string `json:"projectId,omitempty"`

	// Location is the cluster's region or zone.
	// +kubebuilder:validation:MaxLength=63
	// +kubebuilder:validation:Pattern=`^[a-z0-9]([-a-z0-9]*[a-z0-9])?$`
	// +optional
	Location string `json:"location,omitempty"`

	// ClusterName is the cluster's name.
	// +kubebuilder:validation:MaxLength=63
	// +kubebuilder:validation:Pattern=`^[a-z0-9]([-a-z0-9]*[a-z0-9])?$`
	ClusterName string `json:"clusterName"`
}

// DriftDetectorSpec configures the drift-detector, which runs as a peer service
// inside the gateway pod's agent-api-auth sidecar alongside the API authenticator
// and the k8s-event-watcher. Not alongside Envoy or the credential runtime: those
// moved to the credential pod, and CREDENTIAL_PROXY_ROLE=api-proxy is what tells
// the shared entrypoint not to start them here.
//
// It pulls GKE admin-activity audit records from a Pub/Sub subscription, drops
// the ones no human made, joins each survivor against the live object to see
// whether the change still stands, and posts what is left to the pod-local
// Session KV server as a gitops-drift inject.
//
// It answers a different question from the watcher beside it. An event says
// Kubernetes is unhappy; a drift record says a person changed a live object outside
// git, and asks the reader which of the two states should win.
type DriftDetectorSpec struct {
	// Enabled controls whether the detector is started. Absent means not started,
	// the opposite of EventWatcher, and the reason is a dependency rather than
	// caution: the detector reads a Pub/Sub subscription that exists only where the
	// drift-pubsub Terraform module was applied. An install without one that started
	// the detector anyway would get a process that never reports a change — the
	// subscription is not checked at startup, and a pull that fails because it does
	// not exist is retried until --first-pull-deadline (ten minutes) passes; the
	// detector then exits and is restarted, and the third such exit logs the
	// entrypoint's ALERT. The pod stays Ready, so an install left on by accident is
	// otherwise indistinguishable from a fleet nobody has touched.
	//
	// Setting it is necessary and not sufficient. The detector also needs
	// spec.harness.projectId, .location and .clusterName, because it verifies the
	// cluster name it is given against the cluster its credentials actually reach and
	// stops on a disagreement — so a half-named harness would give a restart loop.
	// The operator treats that combination as the detector staying off.
	// +kubebuilder:default=false
	// +optional
	Enabled *bool `json:"enabled,omitempty"`

	// Subscription is the Pub/Sub subscription carrying the audit records. Empty
	// takes the detector's own default, which is the name the drift-pubsub module
	// creates; set it only for a subscription made by hand or renamed.
	// +optional
	Subscription string `json:"subscription,omitempty"`

	// GitopsManagers names the managedFields managers that are the GitOps controller
	// — `argocd-controller`, `flux`. Comma-separated and matched exactly.
	//
	// Empty is supported and degrades rather than fails. Ownership is still read and
	// reported, but no record is ever marked as possibly reconciled, so every card
	// asks its reader to check the live object without the hint that a controller may
	// already have reverted the change. Naming a manager that does not write to these
	// objects has the same effect as leaving it empty.
	// +optional
	GitopsManagers string `json:"gitopsManagers,omitempty"`
}

// StallWatchSpec configures the stall-watch cron job (stall_watch.py), which
// runs stall_report.py over every non-system namespace of every cluster with a
// Cluster Agent profile and raises an alert for each namespace with a new stall.
//
// Every field reaches the script through the managed .env, so a change rolls the
// pod, and the agent cannot override a value through its own .env. Apart from
// these fields, a namespace or an object with the annotation
// `kubeagents.x-k8s.io/stall-watch: exempt` is left out of the watch's alerts.
type StallWatchSpec struct {
	// ExcludeNamespaces names namespaces the watch never reads, on every cluster,
	// in addition to the system namespaces it always skips. Matched exactly. An
	// open alert in a namespace added here is closed with a note that the
	// namespace was excluded.
	// +listType=set
	// +kubebuilder:validation:MaxItems=100
	// +kubebuilder:validation:items:MaxLength=63
	// +kubebuilder:validation:items:Pattern=`^[a-z0-9]([-a-z0-9]*[a-z0-9])?$`
	// +optional
	ExcludeNamespaces []string `json:"excludeNamespaces,omitempty"`

	// MinStallAgeMinutes holds a new alert until one of the namespace's stalls has
	// lasted at least this long. The age is the longer of what stall_report.py
	// measures on the object and how long the watch has seen it. A stall that is
	// younger stays in the watch's ledger and is checked again on each run; an
	// object that joins a namespace with an open alert is not held. Absent or 0
	// alerts on the first run that sees the stall.
	// +kubebuilder:validation:Minimum=0
	// +kubebuilder:validation:Maximum=1440
	// +optional
	MinStallAgeMinutes *int32 `json:"minStallAgeMinutes,omitempty"`

	// Kinds replaces the watch's default list of resources to scan (Deployments,
	// StatefulSets, DaemonSets, Jobs, Gateway API Gateways and HTTPRoutes,
	// cert-manager Certificates, and `*.cnrm.cloud.google.com`, every Config
	// Connector kind the cluster serves). Each item is a kubectl resource name
	// such as `deployments` or `gateways.gateway.networking.k8s.io`, or a group
	// wildcard `*.<suffix>` for every namespaced kind whose API group ends in
	// the suffix; the watch reads a wildcard's kinds only in the namespaces
	// where it found their objects. The single item `all` scans every
	// namespaced kind the cluster serves, one read per kind per namespace,
	// which is slow on a large fleet. Absent or empty keeps the default list.
	// Secrets, ConfigMaps, Events, Endpoints, EndpointSlices,
	// ControllerRevisions and Leases are refused: the scan reports nothing from
	// them, and a Secret listing would carry every body.
	// +listType=set
	// +kubebuilder:validation:MaxItems=20
	// +kubebuilder:validation:items:MaxLength=253
	// +kubebuilder:validation:items:Pattern=`^([a-z0-9]([-a-z0-9]*[a-z0-9])?(\.[a-z0-9]([-a-z0-9]*[a-z0-9])?)*|\*(\.[a-z0-9]([-a-z0-9]*[a-z0-9])?)+)$`
	// +kubebuilder:validation:XValidation:rule="!self.exists(k, k == 'all') || self.size() == 1",message="kinds: all must be the only item"
	// +kubebuilder:validation:XValidation:rule="!self.exists(k, k.split('.')[0] in ['secrets', 'secret', 'configmaps', 'configmap', 'cm', 'events', 'event', 'ev', 'endpoints', 'endpoint', 'ep', 'endpointslices', 'endpointslice', 'controllerrevisions', 'controllerrevision', 'leases', 'lease'])",message="kinds: secrets, configmaps, events, endpoints, endpointslices, controllerrevisions and leases are never scanned"
	// +optional
	Kinds []string `json:"kinds,omitempty"`
}

// TuningSpec carries execution limits per agent persona.
//
// Keys are personas, not profile names, because the profiles they map to are not all
// known when the CR is written: cluster profiles are scaffolded at runtime, one per
// managed cluster, with generated names like `cluster-<project>-<cluster>-<region>`.
// `Cluster` therefore applies to every `cluster-*` profile rather than to one of them.
// +kubebuilder:validation:XValidation:rule="!has(self.profiles) || !has(self.profiles.childReserve) || self.profiles.childReserve < (has(self.profiles.ceiling) ? self.profiles.ceiling : (has(self.maxInProgress) ? self.maxInProgress : 6))",message="profiles.childReserve must be below the profile ceiling (profiles.ceiling, or maxInProgress when that is unset, default 6): the reserve is a share of the ceiling that top-level tasks can't take"
type TuningSpec struct {
	// Default applies to the `default` profile — the Chat Agent front door. Delivered
	// as a config overlay merged into that profile at pod startup, like the others.
	// +optional
	Default *AgentLimits `json:"default,omitempty"`

	// Platform applies to the `platform` profile (the Platform Agent). Delivered as a
	// config overlay merged into that profile at pod startup.
	// +optional
	Platform *AgentLimits `json:"platform,omitempty"`

	// Cluster applies to every `cluster-*` profile (the Cluster Agents). Delivered as a
	// single class overlay, merged into each existing cluster profile at pod startup and
	// into a new one when it is scaffolded — onboarding a cluster does not roll the pod,
	// so a profile created between two starts has to pick the overlay up itself.
	// +optional
	Cluster *AgentLimits `json:"cluster,omitempty"`

	// MaxInProgress caps how many kanban workers run concurrently across the whole
	// board. It is board-wide rather than per-persona: there is one dispatcher, and
	// every worker it spawns — platform and cluster alike — draws on the same model
	// quota. Setting it to 1 serialises all delegated work.
	//
	// One slot is guaranteed to each class of card. At 2 or more, background work (event
	// triage and cron report relays) may hold every slot but one, so a question asked in
	// chat starts at once even while triage runs, and user cards may hold every slot but
	// one, so a door's fan-out cannot silence alerts. The slots between go to whoever is
	// first, user cards sorting first; at 2 each class gets one. At 1 nothing is held: a
	// user card still goes ahead of waiting triage but waits for the running card. When
	// every slot is busy the gateway logs "kanban dispatcher saturated", and a user card
	// left waiting is told in its thread that it is queued.
	//
	// Unset means 6, the operator's default — not Hermes' own behaviour, which does not
	// cap concurrency at all. The default exists because a worker is a full agent process
	// holding a few hundred MiB for the length of the task: unbounded dispatch lets a
	// burst of queued cards spawn workers until the cgroup OOM killer takes them, and
	// that kills a child process rather than the container, so it produces no Kubernetes
	// event and no restart while the dispatcher strands the card instead of retrying it.
	//
	// The cap is bought at a real price, so raise it deliberately rather than leaving it
	// alone by default. A slot is held for a worker's entire run, so capping serialises
	// minutes of model work: measured against real fan-outs on a live cluster, capping at
	// 2 roughly doubled the time for a batch to finish. One exception: a worker that is
	// only waiting on cards it fanned out does not hold a slot, or it would block the very
	// children it is waiting for. Do NOT reach for a lower value as a latency fix — an
	// uncapped fan-out does spawn every sandboxed worker at once and they contend during
	// startup, but a cap trades minutes of model work for seconds of boot. What the
	// workers contend for is not established either — CPU limit, memory
	// ceiling and gVisor I/O all fit the evidence, and gVisor hides the cgroup throttle
	// counters that would settle it — so raising resources is not a guaranteed fix;
	// measure it.
	//
	// The arithmetic behind 6: a worker measured about 430 MiB, so six are about 2.6 GiB
	// over the gateway's 1.8 GiB idle set, about 4.4 GiB under its 8Gi memory limit; a
	// coordinator waiting on its own children gives its slot back but stays resident, so
	// processes can sit above six. The credential proxy at its default 2Gi memory limit
	// admits 10 brokered commands at once, held to 8 by its small/default slot cap, which
	// the stall watch's and cluster-agent reconcile's four-wide listings share. Per-install
	// model rate limits are not measured: a small quota may see 429s at 6, so lower this if
	// worker logs show them.
	//
	// Set it higher once a deployment has measured its own worker footprint and model
	// quota. The credential proxy sets the ceiling on brokered commands: its small/default
	// 2Gi already admits more than its slot cap of 8, so up to about eight workers' worth
	// of commands fit at the defaults, fewer while the listings above run. Past that the
	// slot cap binds (8 on fixed profiles and default, stepping 8/12/16 across
	// small/medium/fleet under spec.deployment.sizingProfile: auto); raising only the
	// proxy memory limit in spec.deployment.credentialProxy.resources without enabling
	// auto does not raise the slot cap, and a command beyond the cap waits up to 60 s for
	// a slot and is then refused busy. Keep that limit at 2Gi or more, since below it the memory budget
	// (176 MiB per command after the 192 MiB resident reserve) binds first. Set it to 1 to
	// serialise all delegated work. When quota rather than memory binds, note the related
	// failure mode: workers that exhaust their retry budget exit without calling a terminal
	// kanban tool, and the dispatcher reports that as a "protocol violation" rather than
	// as the quota exhaustion it actually is.
	// +kubebuilder:validation:Minimum=1
	// +optional
	MaxInProgress *int `json:"maxInProgress,omitempty"`

	// Admission is the memory admission the kanban dispatcher applies to its own
	// workers, board-wide like MaxInProgress: the pod memory budget it classifies
	// pressure against, the resident-memory cap one running worker may reach, how
	// long a ready card may wait on memory or a full board before it is refused, and
	// what a tick does when it cannot read memory at all. Past the budget the
	// dispatcher refuses rather than spawns: the card is blocked with kind
	// "capacity" and a reason that names the figures, so the thread that filed it is
	// told it is throttled instead of losing the worker to an eviction. Unset, every
	// field takes the operator's default, and the budget is the agent container's
	// memory request (spec.deployment.resources, 4Gi unless set).
	//
	// The block is rendered into the managed scope whatever this field says, so the
	// dispatcher never runs without one: an install that sets nothing runs the
	// defaults, and removing a field here puts its default back.
	// +optional
	Admission *AdmissionSpec `json:"admission,omitempty"`

	// MaxSessions caps how many A2A session pods run concurrently, install-wide.
	// "Delegate:" makes pod
	// creation user-triggerable from chat and threads are free, so the principal
	// map bounds WHO can spawn and this bounds HOW MANY.
	//
	// Unset means 10, the operator's default - a "busy day" sizing: at the
	// session-pod shape's default requests (150m CPU / 320Mi, SessionResources)
	// ten concurrent sessions hold 1.5 CPU / about 3.1Gi, which a small dev cluster
	// absorbs without preemption.
	//
	// The number lands in three places that deliberately differ. The gateway's
	// A2A_MAX_SESSIONS env carries it as a usability control: at the cap the
	// gateway first evicts the longest-idle session pod (its conversation is
	// told); only with none idle is a new turn refused with a chat reply naming
	// the numbers, never queued, never dropped. The namespace ResourceQuota is rendered a headroom
	// ABOVE it as the enforcement control: a compromised or buggy gateway
	// ignores its own cap and cannot ignore the quota, and keeping the quota
	// above the cap is what makes users hit the honest refusal rather than an
	// opaque admission failure. The quota is namespace-wide - the only shape a
	// hostile pod-creator cannot dodge - so its headroom above the cap also
	// bounds everything else in the namespace: an install whose namespace
	// carries many non-session pods can see unrelated pod creation refused at
	// admission before sessions reach this cap. The headroom is derived,
	// not a CR field: the pods the operator renders for the agent, the chart's
	// pods and their rollout surges (stamped on the CR by the chart), and a
	// fixed margin for the operator's surges, its Jobs and the gateway's
	// overshoot. The third is the bus: the TASKS
	// stream's max_consumers is provisioned from this number, because each
	// session pod creates three named consumers there and a stream that
	// cannot hold the configured concurrency refuses a legitimate session's
	// consumer create at load. That one is capacity, not a control - it is
	// sized to fit this cap rather than to enforce it - and because
	// provisioning never changes an existing stream's max_consumers, an install whose TASKS
	// stream is too small for the configured cap makes the provision Job
	// fail rather than letting the shortfall surface later as a legitimate
	// session's consumer create being refused and reported as a task
	// failure. What that refusal names is the ways out - two, or three when
	// the bridge runs more workers than its default of 2, where fewer is
	// offered too (the operator's A2A_BRIDGE_CONCURRENCY for the bridge it
	// renders, BRIDGE_CONCURRENCY for a bridge sidecar the CR declares) -
	// and none is a stream edit: a nats-server before 2.12 will not change
	// max_consumers on a stream that already exists, and on a bus whose
	// servers all run 2.12 or later, where it would, provisioning does not
	// make that change yet: lower
	// this number (or that worker count) until it fits the stream, or
	// delete TASKS and let provisioning recreate it at the width this
	// number asks for, paying the task history the stream was holding.
	// They do not finish the same way. Lowering this number, or the worker
	// count, re-renders the provision Job, so it re-runs by itself.
	// Recreating the stream also needs the provision Job re-run,
	// and then the A2A gateway restarted - deleting a stream deletes the
	// durable consumers on it, the gateway's event relay and any Hermes
	// bridge sidecar do not re-create theirs, and a gateway in that state
	// still accepts delegations and spawns session pods while relaying no
	// events. The refusal names the order. An operator upgrade reaches that
	// refusal as readily as an edit here does: a stream created before the
	// derivation existed holds whatever it was created with, whatever this
	// field says.
	//
	// Raising it buys concurrent delegations at the per-pod price plus model
	// concurrency against the shared LiteLLM endpoint; the quota lifts with it.
	// Lowering it turns busy-hour delegations into evictions and refusals
	// sooner - a lower cap never stops a running task: a new spawn at the cap
	// evicts the session pod idle longest, and is refused only when none is
	// idle. Setting it to 1 serialises delegated SESSION work; kanban worker
	// concurrency is MaxInProgress above, a different lane.
	//
	// The Maximum exists because the quota render adds its headroom to this
	// number: an absurd but API-legal value would wrap the arithmetic into a
	// negative quota and wedge the A2A reconcile.
	// +kubebuilder:validation:Minimum=1
	// +kubebuilder:validation:Maximum=10000
	// +optional
	MaxSessions *int `json:"maxSessions,omitempty"`

	// SessionIdleMinutes is how long a session pod is kept after the last
	// message in its conversation before the gateway reaps it (A2A_IDLE_TTL).
	// A running task always keeps its pod, and the next message after a reap
	// gets a new pod with the conversation's history. Unset, the gateway's
	// default of 30 applies. It also bounds how long a Slack thread stays live
	// without a fresh mention after its last task. A session pod also ends at
	// its 4-hour maximum lifetime, so above 240 the value only lengthens that
	// Slack thread liveness.
	// +kubebuilder:validation:Minimum=1
	// +kubebuilder:validation:Maximum=10080
	// +optional
	SessionIdleMinutes *int32 `json:"sessionIdleMinutes,omitempty"`

	// DMSessionIdleMinutes replaces SessionIdleMinutes for a DM conversation
	// with one message so far (A2A_DM_IDLE_TTL): most DMs are a single
	// question, and a session pod held for the full idle time after its answer
	// takes a slot of maxSessions. A delegation the pod makes to answer doesn't
	// count as a message. A second message puts the conversation back
	// on SessionIdleMinutes. Unset, the gateway's default of 5 applies. A
	// value above SessionIdleMinutes has no effect beyond it.
	// +kubebuilder:validation:Minimum=1
	// +kubebuilder:validation:Maximum=10080
	// +optional
	DMSessionIdleMinutes *int32 `json:"dmSessionIdleMinutes,omitempty"`

	// SessionResources are the A2A session pods' CPU and memory requests and
	// limits (#2371). Each of requests.cpu, requests.memory, limits.cpu and
	// limits.memory is this field's if set to a positive quantity, else its
	// default (150m, 320Mi, 2 and 2Gi; the memory limit is 6Gi where
	// spec.deployment.env sets KUBEAGENTS_KUBECTL_COST_TIER=fleet, so the
	// session pods admit the cluster-wide kubectl lists that tier charges),
	// independently; a zero or negative key keeps its default. A request set
	// alone above its default limit raises the limit to match; otherwise a
	// request above its limit is lowered to it
	// (ResolveSessionResourcesForTier). Only cpu and memory are read.
	// Ephemeral storage isn't set here. What it costs: the session cap
	// multiplies the requests, and on Autopilot the requests are billed (on
	// Autopilot without Pod bursting, its per-pod minimums of 250m and 512Mi
	// apply instead, and each limit follows its request, so the fleet tier's
	// 6Gi takes effect there only with requests.memory set). A change rolls
	// the gateway; session pods already running keep their shape until they
	// respawn.
	// +kubebuilder:validation:XValidation:rule="!has(self.requests) || self.requests.all(k, k == 'cpu' || k == 'memory')",message="sessionResources.requests may set only cpu and memory"
	// +kubebuilder:validation:XValidation:rule="!has(self.limits) || self.limits.all(k, k == 'cpu' || k == 'memory')",message="sessionResources.limits may set only cpu and memory"
	// +kubebuilder:validation:XValidation:rule="!has(self.claims) || size(self.claims) == 0",message="sessionResources may not set claims"
	// +optional
	SessionResources *corev1.ResourceRequirements `json:"sessionResources,omitempty"`

	// DefaultRoute is the addressee the A2A gateway sends a plain
	// conversation's first message to: `session` opens a session pod of the
	// conversation's own, `platform` hands it to the platform agent. Unset
	// means `platform`, today's behaviour; a later change, gated on evidence,
	// makes `session` the default. `platform` stays reachable by handle either
	// way, and a `delegate:` still opens a session pod on either route. The
	// operator renders the resolved value as A2A_DEFAULT_ADDRESSEE on the
	// gateway and on the platform agent container (which the hermes-bridge
	// sidecar copies), so a change rolls the gateway and the platform agent
	// pod.
	//
	// `session` widens the TASKS consumer budget: each session also counts
	// the replays of its conversation's task, 7 consumers rather than 3, so
	// 40 more at the default 10 sessions. TASKS cannot be widened once it
	// exists, so on `session` the operator reads the stream's live
	// max_consumers off the bus and fits the session cap to it
	// (status.effectiveSessionCap, with the SessionCapFitted condition while
	// the fit is below maxSessions). A stream with no room for one session
	// sends plain conversations to `platform` instead. The cap stays fitted
	// until TASKS is widened: on a one-server bus, busReplicas 3 widens it
	// and keeps its history, and on any bus a new value on the
	// kubeagents.x-k8s.io/bus-reshape annotation recreates it at the
	// rendered width. On an existing install, until the operator has read the bus's
	// width once, the provision Job waits. On the session route the session
	// pods also get the read-only cluster view by default; the operator's
	// A2A_SESSION_CLUSTER_VIEW overrides it ("false" keeps it off). On
	// `platform` none of this applies.
	// +kubebuilder:validation:Enum=session;platform
	// +optional
	DefaultRoute *string `json:"defaultRoute,omitempty"`

	// WarmSessions is how many warm A2A session pods the gateway keeps ready
	// on the session route, so a new conversation's first turn is handed a
	// running pod instead of waiting for one to be scheduled and its image
	// pulled. Unset means 1. Each warm pod holds one session pod's requests
	// while it waits (sessionResources: 150m CPU and 320Mi by default, billed
	// on Autopilot, where without Pod bursting the per-Pod minimum of 250m and
	// 512Mi applies), so the default costs one session pod's requests per
	// install; 0 turns the pool off.
	//
	// A warm pod becomes the conversation's session pod as it is, with exactly
	// the identity and reach a freshly started one would have; one unclaimed
	// for 25 minutes is replaced. The pool never takes the session cap's last
	// slot: it keeps at most the effective cap less one (none below a cap of
	// 2), and fewer while live conversations fill the cap. Each warm pod
	// takes one TASKS consumer and one pod in the session ResourceQuota, and
	// only consumers the session cap leaves spare: a TASKS stream with none
	// spare runs without a warm pod (status.effectiveWarmSessions) rather
	// than losing a session, and a new stream is created with room for
	// them. On the platform route, which an unset defaultRoute means, no
	// warm pod runs and nothing is rendered for one. Once the gateway keeps
	// no pool (the platform route, 0, or a cap or TASKS with room for none),
	// its sweep deletes the unclaimed warm pods nothing was sent to, about a
	// minute after it takes over. A change rolls the gateway on the session
	// route.
	// +kubebuilder:validation:Minimum=0
	// +kubebuilder:validation:Maximum=100
	// +optional
	WarmSessions *int `json:"warmSessions,omitempty"`

	// BusReplicas is how many NATS servers run the A2A bus,
	// and so how many copies JetStream keeps of every stream and bucket: 3
	// runs a cluster with R3 streams, which keeps the bus up through a node
	// drain, upgrade or eviction that moves one server; 1 runs a single
	// server with R1 streams, which is down for as long as its pod restarts.
	// 1 is for a throwaway, single-node or cost-bound install that accepts
	// that outage; it saves two NATS pods and two 40Gi volumes.
	//
	// Unset, an install keeps the count its bus already runs, so an install
	// whose bus predates the three-server default stays on one
	// server, and a new bus gets three (status.busReplicas shows which applies).
	//
	// Set, it decides the count of a bus that does not exist yet. On an
	// existing bus, a change between 1 and 3 starts a migration that keeps
	// the bus's data (status.busMigration, the A2ABusMigrating condition):
	// the bus keeps the count it runs until the migration converts it, and
	// the admission webhook refuses another change while one runs. One server
	// to three freezes writes for the window, since it copies the streams
	// (docs/designs/spec-nats-deployment.md).
	// +kubebuilder:validation:Enum=1;3
	// +optional
	BusReplicas *int `json:"busReplicas,omitempty"`

	// Profiles sizes AgentProfile work (#3655): the install-wide ceiling on
	// concurrent profile tasks and the warm workers kept per interactive
	// (profile, tier). Until the sizing budget exists these are fixed,
	// conservative defaults.
	// +optional
	Profiles *ProfileTuning `json:"profiles,omitempty"`

	// RunClaims has the A2A gateway mint run claims and session turn
	// credentials (#4685, Track 7): on a person's profile task, who started
	// the chain and whether the task is that person's own turn; on a
	// person's own turn on a session pod, a claims-only credential for the
	// broker. Off when unset or false, which renders the gateway as before.
	// On, it is refused, with the RunClaims condition saying why, unless the
	// gateway and broker images are the ones the operator derives or the
	// install vouches for them.
	//
	// The gateway and the credential-proxy broker must both be at the release
	// that ends a session turn credential with its turn, or later. Image tags
	// can't be compared as versions, so the operator turns it on only while
	// both images are the ones it derives from the operator's own image
	// (OPERATOR_IMAGE, which must match the image the operator runs; mirrors
	// included). An image override (A2A_GATEWAY_IMAGE,
	// CREDENTIAL_PROXY_IMAGE, PLATFORM_AGENT_IMAGE or spec.deployment.image)
	// counts only when it renders something other than the derived image.
	// One that does, an OPERATOR_IMAGE that differs from the running image or
	// is pinned by digest alone, or a running image the operator can't read,
	// is refused unless the annotation
	// kubeagents.x-k8s.io/run-claims-images-verified lists both rendered
	// refs, comma-separated. The RunClaims condition says which applies.
	//
	// Set it once an upgrade has finished rolling out, so no older broker is
	// still serving, and run pinned image tags: a mutable tag such as :latest
	// can resolve to an older image on a node. The gateway restarts whenever
	// the field or the verdict changes, including when an image change flips
	// the verdict.
	// +optional
	RunClaims *bool `json:"runClaims,omitempty"`

	// Triage holds the switches for how event triage is started.
	// +optional
	Triage *TriageTuning `json:"triage,omitempty"`
}

// TriageTuning carries the event-triage switches on the PlatformAgent.
type TriageTuning struct {
	// WatcherSubmit provisions what the k8s-event-watcher and the
	// drift-detector, in the gateway pod's agent-api-auth container, need to
	// submit their triage runs to the A2A gateway's trigger ingress under a bus
	// principal of their own, triage-watchers. The watchers in this release do
	// not submit yet, so turning it on changes no triage behaviour. Set
	// through the chart, the same value also renders the triage AgentProfile
	// those runs go to. The same switch provisions a second bus principal,
	// alert-webhook, for the trigger source alert-webhook: its token is
	// mounted in no container, nothing submits on the source, and the gateway
	// admits no event kind of it. Off when unset or false, which renders the
	// install as before. On or off, a volume of the custom resource that
	// projects one of the switch's two bus audiences is refused and stripped.
	//
	// On, the operator projects a ServiceAccount token for the bus audience
	// a2a-bus-agent-api-auth into agent-api-auth and no other container, and
	// maps it in the auth callout to triage-watchers (publish on the two
	// watchers' trigger submit subjects, subscribe on their reply subjects,
	// nothing else). It maps the bus audience a2a-bus-alert-webhook, on the
	// same ServiceAccount, to alert-webhook (publish on
	// a2a.trigger.alert-webhook.submit, subscribe on
	// a2a.trigger.reply.alert-webhook.>, nothing else), and projects a token
	// for it into no container. It has the callout accept both audiences,
	// admits the event kinds event-watcher/k8s-event,
	// event-watcher/ccc-stockout and drift-detector/gitops-drift and thread
	// delivery from the two watchers' sources on the gateway, and sets
	// TRIAGE_SUBMIT on agent-api-auth. A change rolls the gateway pod, the A2A
	// gateway, the auth callout and the A2A bus (its nats.conf gains or loses
	// the two principals' stream crossings).
	//
	// The chart's triage profile (platformAgent.harness.tuning.triage.watcherSubmit)
	// runs the cluster profile's persona at the unattended tier alone, and
	// the gateway takes a run on it only from the event-watcher/k8s-event,
	// event-watcher/ccc-stockout and drift-detector/gitops-drift triggers.
	// The operator renders no AgentProfile, so the field set on the
	// PlatformAgent outside the chart provisions the two principals and no
	// profile.
	//
	// The auth callout must be at the release that keys its identity map on
	// audience before this is turned on: an older one refuses the map. Turn
	// it off before rolling the operator back past that release.
	// +optional
	WatcherSubmit *bool `json:"watcherSubmit,omitempty"`
}

// ProfileTuning carries the AgentProfile knobs on the PlatformAgent.
//
// The interval rules apply each field's default when it is absent, so a
// field set alone is still checked against the other's default.
// +kubebuilder:validation:XValidation:rule="(has(self.leaseSeconds) ? self.leaseSeconds : 90) >= 3 * (has(self.renewSeconds) ? self.renewSeconds : 20)",message="leaseSeconds must be at least three renewSeconds (defaults 90 and 20), so one late renewal doesn't expire a live task's lease"
// +kubebuilder:validation:XValidation:rule="(has(self.restartGraceSeconds) ? self.restartGraceSeconds : 60) >= 2 * (has(self.renewSeconds) ? self.renewSeconds : 20)",message="restartGraceSeconds must be at least two renewSeconds (defaults 60 and 20), so a live worker renews at least twice inside a restarted dispatcher's grace"
type ProfileTuning struct {
	// Ceiling is the most profile tasks running at once across every profile
	// on the install, of every kind but the script share's runs
	// (ScriptReserve), which sit outside it. The dispatcher keeps two disjoint
	// reserves in it, ChildReserve for child tasks (so waiting parents can't
	// hold every slot) and max(1, Ceiling/3 rounded to the nearest) for
	// interactive tiers (so unattended work can't starve people), trimmed
	// child first to leave at least one slot for top-level unattended work.
	// With the default reserves, raising the ceiling never lowers the slots
	// left for that work, and ceilings of 1 and 2 can't honour both reserves
	// in full, so the PlatformAgent warns. The profile namespace's pod quota is derived
	// from it. Absent means maxInProgress's resolved value, so an install's
	// footprint doesn't jump while both exist (spec-profiles-dispatch.md).
	// +kubebuilder:validation:Minimum=1
	// +kubebuilder:validation:Maximum=1000
	// +optional
	Ceiling *int `json:"ceiling,omitempty"`

	// ChildReserve is the share of Ceiling kept for child tasks, which
	// top-level tasks can't take. A parent holds its slot while its children
	// run, so without it a ceiling full of waiting parents could never start
	// their children. Absent means max(1, ceil(Ceiling/3)), trimmed to
	// Ceiling-1 so one slot stays unreserved (none at a ceiling of 1).
	// +kubebuilder:validation:Minimum=1
	// +kubebuilder:validation:Maximum=999
	// +optional
	ChildReserve *int `json:"childReserve,omitempty"`

	// ScriptReserve is the script share: slots outside Ceiling that only
	// helper script runs take (a schedule's or trigger's run of a profile
	// script, which runs no model). While it is above 0 a script run waits
	// for the share and never takes a ceiling slot, so helper scripts can't
	// crowd out scheduled model runs; a script child still counts as a child
	// on Ceiling. The profile namespace's Job pod quota grows by twice it
	// under Job mode, where script runs run. Absent means 2 when any bound profile
	// declares spec.scripts, 0 otherwise. 0 puts script runs back on the
	// ceiling's shared slots.
	// +kubebuilder:validation:Minimum=0
	// +kubebuilder:validation:Maximum=100
	// +optional
	ScriptReserve *int `json:"scriptReserve,omitempty"`

	// LeaseSeconds is how long a task's liveness lease lasts without a
	// renewal before the dispatcher fails the task (it is never re-run).
	// Absent means DefaultProfileLeaseSeconds.
	// +kubebuilder:validation:Minimum=15
	// +kubebuilder:validation:Maximum=3600
	// +optional
	LeaseSeconds *int `json:"leaseSeconds,omitempty"`

	// RenewSeconds is how often a worker renews each task's lease; the
	// dispatcher sends it with every offer. Absent means
	// DefaultProfileRenewSeconds.
	// +kubebuilder:validation:Minimum=5
	// +kubebuilder:validation:Maximum=300
	// +optional
	RenewSeconds *int `json:"renewSeconds,omitempty"`

	// RestartGraceSeconds is how long a restarted dispatcher waits, from its
	// own start, for a renewal on each task it re-adopts before failing it.
	// While the dispatcher is down nobody reads renewals, so this is what
	// keeps a redeploy from failing every task in flight. Absent means
	// DefaultProfileRestartGraceSeconds.
	// +kubebuilder:validation:Minimum=10
	// +kubebuilder:validation:Maximum=3600
	// +optional
	RestartGraceSeconds *int `json:"restartGraceSeconds,omitempty"`

	// AcceptTimeoutSeconds is how long the dispatcher waits for a worker to
	// accept an offer before treating it as declined. Absent means
	// DefaultProfileAcceptTimeoutSeconds.
	// +kubebuilder:validation:Minimum=1
	// +kubebuilder:validation:Maximum=120
	// +optional
	AcceptTimeoutSeconds *int `json:"acceptTimeoutSeconds,omitempty"`

	// MaxTaskDeadlineSeconds caps the deadline any profile task gets: a
	// profile whose lifecycle.activeDeadlineSeconds is longer has its tasks
	// clamped to this, with a warning. Once profile tasks get their own bus
	// credentials it is also the longest a task's credential may live, which the
	// auth callout enforces, bounding a leaked one; the operator renders it
	// to the callout already. It may only be lowered from the default.
	// Absent means DefaultProfileMaxTaskDeadlineSeconds (6h).
	// +kubebuilder:validation:Minimum=60
	// +kubebuilder:validation:Maximum=21600
	// +optional
	MaxTaskDeadlineSeconds *int `json:"maxTaskDeadlineSeconds,omitempty"`

	// WarmReplicas is how many warm worker pods each interactive (profile,
	// tier) keeps running, on any route. Absent means the profile's
	// concurrency on the session route (held to the ceiling and to 100),
	// and DefaultProfileWarmReplicas otherwise.
	// +kubebuilder:validation:Minimum=0
	// +kubebuilder:validation:Maximum=100
	// +optional
	WarmReplicas *int `json:"warmReplicas,omitempty"`
}

// DefaultWarmSessions is spec.harness.tuning.warmSessions when it is absent:
// one warm session pod.
const DefaultWarmSessions = 1

// DefaultBusReplicas is the NATS server count of a new bus when
// spec.harness.tuning.busReplicas is absent: a three-server cluster with R3
// streams. An existing bus keeps its own count.
const DefaultBusReplicas = 3

// The values spec.harness.tuning.defaultRoute takes. DefaultRouteSession is
// the A2A gateway's session-route sentinel (RouteSession in a2a/gateway),
// DefaultRoutePlatform the Hermes bridge's addressee. The Enum marker on
// DefaultRoute spells the same two by hand, since a marker cannot name a
// constant.
const (
	DefaultRouteSession  = "session"
	DefaultRoutePlatform = "platform"
)

// MaxProfileWarmReplicas is ProfileTuning.WarmReplicas' maximum, which the
// session route's default also holds to.
const MaxProfileWarmReplicas = 100

// MaxProfileCeiling is ProfileTuning.Ceiling's maximum, which the ceiling
// also holds to when it defaults to maxInProgress.
const MaxProfileCeiling = 1000

// MaxProfileScriptReserve is ProfileTuning.ScriptReserve's maximum, the
// dispatcher's own bound on its script share.
const MaxProfileScriptReserve = 100

// DefaultProfileScriptReserve is ProfileTuning.ScriptReserve's value when
// it is absent and some bound profile declares spec.scripts.
const DefaultProfileScriptReserve = 2

// The ProfileTuning defaults. The ceiling's is maxInProgress's resolved
// value, which the controller owns, and ChildReserve's is derived from the
// ceiling.
const (
	DefaultProfileWarmReplicas           = 1
	DefaultProfileLeaseSeconds           = 90
	DefaultProfileRenewSeconds           = 20
	DefaultProfileRestartGraceSeconds    = 60
	DefaultProfileAcceptTimeoutSeconds   = 10
	DefaultProfileMaxTaskDeadlineSeconds = 21600
)

// AdmissionSpec is the memory admission the kanban dispatcher applies to its own
// workers. The operator renders the four values as kanban.admission.* in the
// managed scope, defaults applied, on every install.
//
// It exists because the pod's own limits do not protect it. The agent container
// runs under GKE Sandbox, where the kernel the container sees reports the
// sandbox's virtual memory rather than the cgroup's, so Hermes' upstream
// memory guard, which reads /proc/meminfo, never fires there. And the kubelet
// evicts a pod under node pressure once its usage passes its memory REQUEST,
// long before the limit would stop it: the gateway pod was evicted three times
// at 3.1 to 3.5 GiB against the 2Gi request it had then. The dispatcher therefore reads the
// container's working set and counts it against a budget sized from the
// request, which is what makes its guard fire before the eviction does.
type AdmissionSpec struct {
	// MemoryBudgetMiB is the pod memory budget, in MiB, the dispatcher
	// classifies memory pressure against before it spawns a worker: on every
	// tick it reads the container's working set (its cgroup memory usage less
	// the inactive file cache, the figure the kubelet evicts on) and counts it
	// against this figure. Absent means the agent container's resolved memory request
	// in MiB (4096 at the operator's default resources), so a CR that raises
	// the request raises the budget with it. Effective memoryBudgetMiB must
	// be at least workerRssCapMiB regardless of failClosed (refused where the
	// validating webhook is enabled, or reported as Degraded with reason
	// InvalidKanbanAdmission).
	//
	// Two bounds act on the budget. Each tick admits one new worker per
	// 512 MiB of headroom under it, so with the container's working set at W
	// the tick spawns at most (budget - W) / 512 workers and none once the
	// headroom is under 512 MiB; and Hermes' own classification
	// (gateway/memory_status.py) permits at most one worker with less than
	// 15% of the budget, or 128 MiB, left and none with less than 5%, or
	// 64 MiB. At the default budget the headroom bound acts first. A budget
	// under the container's idle working set plus 512 MiB therefore admits
	// no worker and refuses every card after QueueBoundSeconds; the schema's
	// minimum of 512 is left there for a test install that sets memoryBudgetMiB
	// to 512 and workerRssCapMiB to 512 or below, and a derived budget
	// under it is clamped to it. A card the tick
	// cannot spawn waits, and is refused after QueueBoundSeconds. Set the
	// budget below the request to keep headroom for the gateway's own growth,
	// or above it, up to the limit, on a node pool where eviction is not the
	// risk; past the limit the OOM killer, not this budget, is what stops a
	// worker.
	// +kubebuilder:validation:Minimum=512
	// +kubebuilder:validation:Maximum=65536
	// +optional
	MemoryBudgetMiB *int32 `json:"memoryBudgetMiB,omitempty"`

	// WorkerRssCapMiB is the most resident memory, in MiB, one running
	// worker's process tree may hold: the worker and every descendant, its MCP
	// proxies included. A worker past it is stopped (SIGTERM, a grace period,
	// then SIGKILL) and its card is blocked with kind "capacity" and a reason
	// that names the figure and the cap, so the thread that filed it is told.
	// Absent means 1536.
	//
	// The default is three and a half times the 430 MiB a worker measured on
	// a live install: a fleet-wide audit that holds a large listing fits, and
	// one worker cannot take the whole of the default budget by itself. A
	// worker stopped here has done nothing a retry would fix; the reason it
	// leaves on the card offers a smaller scope instead.
	// +kubebuilder:validation:Minimum=256
	// +kubebuilder:validation:Maximum=65536
	// +optional
	WorkerRssCapMiB *int32 `json:"workerRssCapMiB,omitempty"`

	// QueueBoundSeconds is how long a ready card may wait, in seconds, on ticks
	// that could not spawn it because of memory pressure or an exhausted slot
	// budget, before it is blocked with kind "capacity" instead of left in the
	// queue. A card that waits for another reason is not touched: one that is
	// unassigned, not spawnable, held by the respawn guard, by a per-profile
	// cap or by the per-class slot reservation stays ready, and so does a child
	// of a request already running (a fan-out's per-cluster cards), whose wait
	// belongs to the coordinator the thread is subscribed to. Absent means 600.
	//
	// Ten minutes is 120 ticks at the 5s dispatch interval. On a board busy
	// with other work a card waits minutes for a slot in ordinary operation:
	// the presubmit install showed two to four while memory was healthy, and a
	// two-minute bound refused eighteen ordinary cards in one run. The thread
	// has read the queued line since the first wait; ten minutes is past any
	// answer it was still waiting for, and a strategy change serves it better.
	// +kubebuilder:validation:Minimum=10
	// +kubebuilder:validation:Maximum=3600
	// +optional
	QueueBoundSeconds *int32 `json:"queueBoundSeconds,omitempty"`

	// FailClosed is what a tick does when it cannot read the memory counters
	// at all: true spawns nothing on that tick and logs why; false keeps
	// Hermes' upstream behaviour, where an unreadable sample imposes no
	// restriction. Absent means true.
	//
	// Closed is the default because the counters go unreadable on exactly the
	// installs the budget exists for: a sandbox runtime that hides the cgroup
	// files is also the one that hides the pressure, and an open tick there
	// spawns into the eviction the budget was meant to prevent. Set it false
	// only to diagnose a dispatcher that spawns nothing and logs the read
	// failure.
	// +optional
	FailClosed *bool `json:"failClosed,omitempty"`
}

// AgentLimits bounds a single agent run. Both limits exist because they fail the same
// way — the run stops mid-task without calling a terminal kanban tool, which the
// dispatcher then records as a "protocol violation" regardless of the real cause.
type AgentLimits struct {
	// APIMaxRetries is how many times a failed model call is retried before the run
	// gives up. Hermes defaults to 3, which suits an interactive session where a human
	// can retry; a background worker has nobody to retry it, so a transient burst of
	// upstream 429s or 503s ends the run.
	// +kubebuilder:validation:Minimum=1
	// +kubebuilder:validation:Maximum=100
	// +optional
	APIMaxRetries *int `json:"apiMaxRetries,omitempty"`

	// MaxTurns is how many iterations (model calls) a single turn may take. Hermes
	// defaults to 90. A long multi-step task can exhaust it while still mid-flight; a
	// kanban worker that does ends with its closing summary saved on its card for the
	// retry, not with the result it was asked for. Repository exploration is the main
	// consumer, so size this against how much the agent has to read, not against how
	// complex the request is.
	// +kubebuilder:validation:Minimum=1
	// +kubebuilder:validation:Maximum=1000
	// +optional
	MaxTurns *int `json:"maxTurns,omitempty"`
}

// MemorySpec configures memory and user profile settings for the agent framework.
type MemorySpec struct {
	// MemoryEnabled toggles framework memory persistence.
	// +kubebuilder:default=false
	// +optional
	MemoryEnabled *bool `json:"memoryEnabled,omitempty"`

	// Provider selects the memory provider plugin. Two ship in the agent image:
	// "multiuser_memory" — the default, for small or personal deployments — keeps a
	// per-user Markdown file inside the pod and needs nothing else running, at the
	// price of loading the whole store into the model's context on every turn, and
	// "kube_agents_memory" — for enterprise deployments — gives ranked recall backed
	// by the in-cluster Hindsight service and its Postgres database. Any other
	// plugin Hermes ships may be named here too.
	//
	// The file store is the default because it is what this API shipped before
	// "kube_agents_memory" existed. A CR written against the older schema omits this
	// field, and taking the default must leave that agent with the store it already
	// has rather than pointing it at a Hindsight service nobody deployed.
	//
	// Use "none" for no external provider at all. That is not the same as leaving
	// this field empty: an absent field takes the default below, so "none" is the
	// only way to express the choice. The operator translates it to the empty
	// string Hermes itself uses.
	//
	// Only a Hindsight-backed provider reaches the specialist profiles, and only
	// read-only; see memoryOverlay in the controller for why.
	// +kubebuilder:default="multiuser_memory"
	// +optional
	Provider string `json:"provider,omitempty"`

	// UserProfileEnabled toggles per-user memory profiling.
	// +kubebuilder:default=false
	// +optional
	UserProfileEnabled *bool `json:"userProfileEnabled,omitempty"`
}

// DeploymentSpec abstracts the Kubernetes Pod/Deployment configuration,
// completely decoupling the compute payload from the agent's application logic.
type DeploymentSpec struct {
	// Image specifies the container image repository.
	// +optional
	Image string `json:"image,omitempty"`

	// Tag specifies the container image tag. It applies only when Image is set
	// without a tag or digest, and falls back to "latest" there. When Image is
	// omitted entirely, the operator's default platform-agent version applies
	// instead, so no "latest" default is persisted on the CR.
	// +optional
	Tag *string `json:"tag,omitempty"`

	// ImagePullPolicy specifies if the image should be pulled.
	// +kubebuilder:default=IfNotPresent
	// +kubebuilder:validation:Enum=Always;Never;IfNotPresent
	// +optional
	ImagePullPolicy *corev1.PullPolicy `json:"imagePullPolicy,omitempty"`

	// Note, deliberately not a doc comment — the blank line below keeps it out of
	// the CRD description that `kubectl explain` prints. listType is atomic rather
	// than the map Env and Sidecars use below: a list-map key has to be a required
	// field, and corev1.LocalObjectReference's Name is optional, so a map marker
	// here yields a CRD the API server rejects. That same optionality is why the
	// webhook checks each name is non-empty and distinct, and why the controller
	// normalizes the list before building the pod: nothing below either layer
	// does. An empty name reaches the kubelet, which pulls anonymously; a repeat
	// makes every apply of the generated Deployment fail, PodSpec's own
	// imagePullSecrets being a server-side-apply list-map keyed on name.

	// ImagePullSecrets references Secrets in the agent's namespace holding
	// registry credentials, for installs whose mirror needs authenticating to
	// (Harbor, Artifactory) rather than being readable with the nodes' own
	// credentials. The Secrets are referenced, not created: each must already
	// exist in the agent's namespace when the pod is scheduled.
	//
	// One pod means one pull identity — Kubernetes has no per-container split —
	// so this covers every image in the pod: the agent, the credential-proxy and
	// fluent-bit sidecars, any initContainers or sidecars set alongside, and the
	// OCI image volumes AgentPlugins mount.
	//
	// Setting this REPLACES the operator's IMAGE_PULL_SECRETS default rather than
	// adding to it, on the same terms as Image against PLATFORM_AGENT_IMAGE. A CR
	// that names its own registry identity is stating it completely, and a
	// silently merged fleet default would hand the kubelet credentials this agent
	// never asked for.
	// +listType=atomic
	// +optional
	ImagePullSecrets []corev1.LocalObjectReference `json:"imagePullSecrets,omitempty"`

	// BrowserArgs specifies custom command-line arguments to pass to the agent's browser (e.g. --no-sandbox).
	// The shipped agent image has no browser, so the field has an effect only on an image built with one.
	// +optional
	BrowserArgs []string `json:"browserArgs,omitempty"`

	// Env is a list of environment variables to set in the container
	// +listType=map
	// +listMapKey=name
	// +optional
	Env []corev1.EnvVar `json:"env,omitempty"`

	// InitContainers specifies standard Kubernetes initContainers to run before the agent starts.
	// A volumeMounts entry naming a reserved volume is refused at admission, and
	// dropped from the render on an install running the A2A surface.
	// +listType=map
	// +listMapKey=name
	// +optional
	InitContainers []corev1.Container `json:"initContainers,omitempty"`

	// Sidecars specifies standard Kubernetes sidecar/application containers to run alongside the agent.
	// A volumeMounts entry naming a reserved volume is refused at admission, and
	// dropped from the render on an install running the A2A surface.
	// +listType=map
	// +listMapKey=name
	// +optional
	Sidecars []corev1.Container `json:"sidecars,omitempty"`

	// SidecarVolumes specifies custom volumes to mount for the sidecar containers.
	// An entry is refused at admission if it takes a reserved volume name, or if
	// its source is a ServiceAccount token projection for the "a2a-bus",
	// "a2a-bus-agent-api-auth" or "a2a-bus-alert-webhook" audience, or a reference to a Secret with the name of one that the
	// operator writes for its own workloads (the A2A bus credentials, the
	// inference gateway's caller keys), as either a secret volume or a
	// projected secret source. The
	// rule reads the form of the name: a name that ends with -a2a-nats-creds,
	// -a2a-nats-config, -a2a-callout-keys, -a2a-nats-tls, -a2a-nats-ca,
	// -a2a-task-signing-key, -a2a-session-signing-key or -a2a-cap-signing-key,
	// a name of the form <name>-inference-key-<class>, and
	// litellm-caller-keys. The refusal is on
	// the name and the shape of the source, not on what a given Secret happens to
	// hold at the time. Reading those Secrets through env is not refused here. On
	// an install running the A2A surface the same entries are dropped from the
	// render as well, which is the half that holds when admission does not run:
	// a default chart install does not register the webhooks at all
	// (operator.webhooks.enabled=false), and one that does registers them at
	// failurePolicy Ignore by default.
	// +listType=map
	// +listMapKey=name
	// +optional
	SidecarVolumes []corev1.Volume `json:"sidecarVolumes,omitempty"`

	// ExtraVolumes specifies custom volumes to mount for the main container.
	// The same reserved names and reserved sources as SidecarVolumes are refused
	// at admission -- a ServiceAccount token projection for the "a2a-bus",
	// "a2a-bus-agent-api-auth" or "a2a-bus-alert-webhook" audience, or a reference to a Secret with the name of one that the
	// operator writes for its own workloads (the A2A bus credentials, the
	// inference gateway's caller keys) -- and dropped from the render on an
	// install running the A2A surface.
	// +listType=map
	// +listMapKey=name
	// +optional
	ExtraVolumes []corev1.Volume `json:"extraVolumes,omitempty"`

	// ExtraVolumeMounts specifies custom volume mounts for the main container.
	// Appended to platform-agent and platform-agent-dashboard both, so an entry
	// naming a reserved volume is refused at admission, and dropped from the
	// render on an install running the A2A surface. The render drops one more
	// shape admission does not: an entry naming a user volume that was itself
	// dropped for the credential its source carries.
	// +listType=map
	// +listMapKey=name
	// +optional
	ExtraVolumeMounts []corev1.VolumeMount `json:"extraVolumeMounts,omitempty"`

	// PodAnnotations specifies custom annotations to apply to the generated Pod template.
	// +optional
	PodAnnotations map[string]string `json:"podAnnotations,omitempty"`

	// ScaleToZero scales the deployment replicas to 0 when true (useful for saving costs during idle periods).
	// While it holds and the gateway has no ready replica, status.phase reads Paused and the Ready
	// condition False with reason ScaledToZero; clearing it restores the normal phases.
	// +optional
	ScaleToZero *bool `json:"scaleToZero,omitempty"`

	// Availability configures high availability and scheduling settings for the agent pod.
	// +optional
	Availability *AvailabilitySpec `json:"availability,omitempty"`

	// Resources specifies resource requests and limits for the main container.
	// The memory request is also the dispatcher's default admission budget
	// (spec.harness.tuning.admission.memoryBudgetMiB), so setting it below
	// workerRssCapMiB without raising memoryBudgetMiB or lowering
	// workerRssCapMiB is refused where the validating webhook is enabled, or
	// reported as Degraded (InvalidKanbanAdmission).
	// +optional
	Resources *corev1.ResourceRequirements `json:"resources,omitempty"`

	// CredentialProxy configures the credential-proxy container, the broker that
	// runs every credentialed command on the agent's behalf in a pod of its own.
	// +optional
	CredentialProxy *CredentialProxySpec `json:"credentialProxy,omitempty"`

	// AgentAPIAuth configures the agent-api-auth sidecar in the gateway pod, the
	// native container that authenticates the agent's API-server calls and also
	// runs the event watcher and the drift detector, and the audit-report store
	// listener on 8700, which renders with the A2A stack on every install.
	// +optional
	AgentAPIAuth *AgentAPIAuthSpec `json:"agentAPIAuth,omitempty"`

	// SizingProfile picks the preset requests and limits the credential-proxy
	// container, the agent-api-auth sidecar and the shell container start
	// from, before the per-key overrides under credentialProxy.resources,
	// agentAPIAuth.resources and spec.harness.experimental.shellSandbox.resources
	// are applied over them; an explicit key always wins over the preset.
	// "small", the default and the value an absent field means, is the
	// operator's defaults as they were before the field existed. "medium"
	// raises the broker to 1 CPU and 4Gi requests (2 CPU and 4Gi on GKE
	// Autopilot) with 2 CPU and 4Gi limits, and the sidecar's memory limit to
	// 4Gi. "fleet" raises the broker to 4 CPU and 8Gi requests with 8 CPU and
	// 8Gi limits and the 8Gi ephemeral-storage limit, the sidecar's memory
	// limit to 8Gi and the shell's to 4Gi. On GKE Autopilot, "medium" and
	// "fleet" also raise the sidecar's and the shell's requests, to 500m CPU
	// and 2Gi on medium and 1 CPU and 4Gi on fleet. "auto" promotes the tier
	// from the fleet's shape as the operator polls it into status.usage, the
	// highest tier any of these readings earns: the cluster count (the larger
	// of clustersRegistered and clustersMonitored: medium at 10, fleet at 25),
	// fleetNodes (1000, 15000), fleetNodePools (100, 500), fleetControllers
	// (500, 3000), fleetPods (5000, 30000), fleetMaxClusterPods (2500, 7500)
	// and remediationsOpen (25, 100). A reading other than the cluster count
	// keeps a tier the install already runs at until it falls below 80% of
	// that tier's threshold, so a reading that hovers at a threshold does not
	// move the tier each way. It also promotes
	// proactively from sustained utilization (>= 75% of the current
	// tier's capacity for 5m across PodMetrics CPU/memory or credential-proxy
	// slot/budget/cgroup metrics). Under "auto" the tier can also step down one
	// tier at a time (never below the fleet-shape floor) when all scaled
	// dimensions stay <= 55% of the lower tier's capacity for 25m after a 30m
	// transition cooldown. It continues from the tier
	// status.effectiveSizingTier holds, which is small on a CR that never named
	// a tier and the explicit tier on one that did; set small first to restart
	// it from small. Before each tier transition the operator checks every ResourceQuota
	// in the namespace that counts these pods (including surge room for the
	// credential-proxy RollingUpdate replacement alongside the running pod) and
	// every LimitRange max, min and maxLimitRequestRatio in the namespace
	// against the three containers' figures at the candidate row, per container
	// and summed per pod, takes the highest tier both admit on step-up (or stays
	// on the running one when they admit none) and sets the SizingCappedByQuota condition for the
	// step refused, naming the quota, LimitRange, or pending surge capacity. If
	// a surge pod stays unschedulable past the warm timeout or is refused by
	// admission, the operator rolls back to the active running tier without
	// terminating the healthy active broker. An explicit tier ("small", "medium",
	// "fleet") or unset default renders credential-proxy with Recreate and is
	// applied as written, without either check. The agent container's own
	// resources are not part of a profile. Under "auto", a change of tier rolls
	// credential-proxy in-cluster with active-standby maxSurge 1 / maxUnavailable 0
	// handoff (after one Recreate hop on upgrade from a pre-standby pod) and
	// restarts the gateway (every tier change) and the shell pod (on fleet
	// transitions only; on GKE Autopilot on every tier change), while fixed-2Gi credential-proxy-exec pods keep their
	// 8-slot cap unchanged.
	// +kubebuilder:validation:Enum=small;medium;fleet;auto
	// +optional
	SizingProfile string `json:"sizingProfile,omitempty"`

	// DefaultStorageClassName specifies the default storage class to use for the system and data PVCs.
	// +optional
	DefaultStorageClassName *string `json:"defaultStorageClassName,omitempty"`

	// Storages specifies extra custom PersistentVolumeClaims to provision and mount for the agent pod.
	// +listType=map
	// +listMapKey=name
	// +optional
	Storages []StorageSpec `json:"storages,omitempty"`
}

// CredentialProxySpec configures the credential-proxy container.
type CredentialProxySpec struct {
	// Resources overrides the credential-proxy container's requests and limits.
	// Each key set here replaces the operator's default for that key and the
	// rest keep their defaults, unlike spec.deployment.resources, which replaces
	// the agent container's block wholesale: a CR that sets only limits.memory,
	// at or above the default memory request, keeps the default requests (500m
	// CPU and 1Gi, or 2 CPU and 2Gi on GKE Autopilot, where Autopilot without
	// bursting clamps the limits to the requests), the 2 CPU limit and the 8Gi
	// ephemeral-storage limit. A cpu or memory limit set without its request,
	// below the default request, lowers that request to the limit. On
	// Autopilot a CPU request the CR does not set is held to at most one CPU
	// per GiB of the memory request. The broker sizes how many commands it
	// admits at once from the memory limit, so raising the limit, or picking
	// a spec.deployment.sizingProfile row that raises it, is the knob for an
	// install whose fleet outgrows the default; the ephemeral-storage limit bounds the vcs
	// scratch trees the broker clones into; the proxy's state emptyDir (sizeLimit
	// 5Gi) grows by whatever the limit is raised above the 8Gi default, and
	// its /tmp emptyDir keeps its 2Gi, so the kubelet does not evict the pod
	// at the smaller figure.
	// The limit a fleet needs grows with the size of its clusters as well as
	// their number: the broker charges each command about 128Mi, the size of
	// a listing of a small cluster, and a kubectl listing thousands of objects
	// holds several hundred Mi on its own, so size the limit to the largest
	// listing the fleet produces for every command that runs at once (8 on
	// fixed/default profiles, or 8/12/16 across small/medium/fleet under
	// sizingProfile: auto) plus the 192Mi resident reserve
	// for the broker and Envoy; the broker's child peak and memory high-water
	// series give the figure.
	// Only cpu, memory and ephemeral-storage
	// are accepted, the quantities the container declares. The operator
	// refuses a memory limit below what admits two commands at once, a request
	// above its limit, a negative quantity and a zero limit; `claims` is refused, because the proxy
	// pod declares no resourceClaims. A refused override, including an edit of
	// one that was valid, renders the proxy Deployment at the sizing
	// profile's row (the operator's defaults under small), not at the last
	// accepted override, until it is corrected,
	// which rolls the proxy Deployment once (active-standby RollingUpdate under
	// sizingProfile: auto in-cluster, or Recreate otherwise); the
	// operator reports Degraded with reason InvalidCredentialProxyResources
	// when no higher-ranked Degraded cause is present, the agent staying
	// Ready, whether or not the validating webhook is enabled. Where the
	// webhook is on, it refuses the edit at apply and the running proxy is
	// untouched. The webhook warns when memory per
	// CPU on the requests pair leaves the band GKE Autopilot admits unchanged,
	// because Autopilot then raises the smaller request into the band; it
	// applies the band to requests only. It also warns for each of cpu and
	// memory set under limits without the same key under requests, unless the
	// limit equals the request it would be replaced by: Autopilot
	// without bursting sets the limits equal to the requests, so there the
	// proxy runs at the request and the limit has no effect. With bursting the
	// declared limits stand.
	// +optional
	Resources *corev1.ResourceRequirements `json:"resources,omitempty"`

	// Exec configures the exec tier: stateless broker replicas beside the
	// stateful broker that answer /v1/exec and /v1/gcp/ only.
	// +optional
	Exec *CredentialProxyExecSpec `json:"exec,omitempty"`
}

// CredentialProxyExecSpec sizes the credential broker's exec tier.
type CredentialProxyExecSpec struct {
	// Replicas is the number of exec-tier pods. Unset or 0 renders no exec
	// tier, and callers send every request to the stateful broker. At a
	// positive count the shell sandbox, the profile workers and the session
	// pods under the cluster view are given the tier's address for /v1/exec
	// and /v1/gcp/. Each replica requests and is limited to 2 CPU and 2Gi of
	// memory, with no override, so each one needs a node with that much free,
	// and the pods that turning the tier on restarts (below) need room to start
	// again. A replica that cannot be scheduled shows in the
	// CredentialProxyExecReady condition (reason Unschedulable, with the
	// scheduler's message), and callers that cannot reach the tier fall back to
	// the stateful broker.
	// A change between 0 and a positive value
	// restarts the shell sandbox, the profile warm pools, and under the
	// cluster view the A2A gateway, which read the tier's address when they
	// start; a change between two positive values rewrites the count the pods
	// read and restarts nothing. The operator does not derive the count from
	// the fleet size.
	// Above 0 the agent's name must be at most 36 characters, so the tier's
	// objects fit a 63-character name; a longer one is refused, the tier is not
	// rendered, and Degraded says so.
	// +optional
	// +kubebuilder:validation:Minimum=0
	// +kubebuilder:validation:Maximum=32
	Replicas *int32 `json:"replicas,omitempty"`
}

// AgentAPIAuthSpec configures the agent-api-auth sidecar in the gateway pod.
type AgentAPIAuthSpec struct {
	// Resources overrides the agent-api-auth container's requests and limits.
	// Each key set here replaces the operator's default for that key and the
	// rest keep their defaults, unlike spec.deployment.resources, which replaces
	// the agent container's block wholesale: a CR that sets only limits.memory
	// keeps the default 150m CPU request, 384Mi memory request, 1 CPU limit and
	// 2Gi ephemeral-storage limit. The container runs the event watcher, the
	// drift detector and the API authenticator together; the event watcher
	// reads the memory limit through the Downward API and sets its Go soft
	// memory limit to half of it, so raising the memory limit is the knob for an
	// install whose fleet of watched clusters outgrows the 2Gi default (#2648).
	// The startup peak depends on the control plane: with the WatchList
	// feature gate (on at 1.32 and from 1.34) the reflector holds a cluster's
	// whole initial stream until its bookmark, so up to four of the largest
	// backlogs (the initial-list concurrency) are resident at once; without
	// the gate the watcher reads the backlog in pages of 500 Events and holds
	// one page per cluster. Steady state scales with the number of watched
	// clusters and their open incidents.
	// Only cpu, memory and ephemeral-storage are accepted, the quantities the
	// container declares. The operator refuses a request above its limit, a
	// negative quantity, a zero limit, an unrepresentable byte or CPU count and
	// claims, because the gateway pod declares no resourceClaims. A refused
	// override, including an edit of one that was valid, renders the sidecar at
	// the sizing profile's row (the operator's defaults under small) until it
	// is corrected, and the operator reports
	// Degraded with reason InvalidAgentAPIAuthResources when no higher-ranked
	// Degraded cause is present, the agent staying Ready, whether or not the
	// validating webhook is enabled. Where the webhook is on, it refuses the
	// edit at apply. The webhook warns when memory per CPU on the requests pair
	// leaves the band GKE Autopilot admits unchanged, and when a cpu or memory
	// limit is set without the same key under requests, for the reasons the
	// credential-proxy field documents.
	// +optional
	Resources *corev1.ResourceRequirements `json:"resources,omitempty"`
}

// StorageSpec defines custom PersistentVolumeClaim and volume mount configuration.
type StorageSpec struct {
	// Name specifies the PersistentVolumeClaim name.
	// +required
	Name string `json:"name"`

	// StorageClassName specifies the storage class name for this volume claim.
	// +optional
	StorageClassName *string `json:"storageClassName,omitempty"`

	// AccessModes specifies the requested access modes (e.g. ReadWriteOnce, ReadWriteMany).
	// +optional
	AccessModes []corev1.PersistentVolumeAccessMode `json:"accessModes,omitempty"`

	// StorageSize specifies the requested storage capacity (e.g. 5Gi, 20Gi).
	// +kubebuilder:default="5Gi"
	// +optional
	StorageSize string `json:"storageSize,omitempty"`

	// MountPath specifies the container mount directory path for this volume claim.
	// +optional
	MountPath string `json:"mountPath,omitempty"`

	// SubPath specifies a sub-path within the volume to mount.
	// +optional
	SubPath string `json:"subPath,omitempty"`

	// ReadOnly specifies if the volume should be mounted as read-only.
	// +optional
	ReadOnly bool `json:"readOnly,omitempty"`
}

// AvailabilitySpec defines high availability and scheduling settings.
type AvailabilitySpec struct {
	// Replicas specifies the desired number of gateway pod replicas. If omitted, defaults to 1.
	// The operator runs the gateway as a single replica: a value above 1 is rendered as 1, and
	// the ReplicasLimited status condition says so. A multi-replica gateway does not start yet,
	// because its leader election has no in-cluster ServiceAccount token to use and the data
	// volumes an install creates at one replica are ReadWriteOnce.
	// +optional
	// +kubebuilder:validation:Minimum=0
	Replicas *int32 `json:"replicas,omitempty"`

	// NodeSelector is a selector which must match a node's labels for the pod to be scheduled
	// +optional
	NodeSelector map[string]string `json:"nodeSelector,omitempty"`

	// Tolerations are tolerations for pod scheduling
	// +optional
	Tolerations []corev1.Toleration `json:"tolerations,omitempty"`

	// Affinity specifies affinity scheduling rules
	// +optional
	Affinity *corev1.Affinity `json:"affinity,omitempty"`

	// RuntimeClassName refers to a RuntimeClass object in the cluster. When set,
	// the operator also pins `database.journal_mode: delete` in the agent pod's
	// managed config and the entrypoint converts Hermes' existing databases
	// (state.db, kanban.db and the stores Hermes opens the same way) and the
	// session KV store this repository runs beside Hermes out of WAL once,
	// because a sandboxed runtime such as gVisor serves the pod's volumes over a
	// gofer mount that corrupts SQLite's WAL mode (#610). The session KV server
	// reads the same pin. The OpenTelemetry plugin's live span store sets WAL
	// itself and is not covered.
	// +optional
	RuntimeClassName *string `json:"runtimeClassName,omitempty"`

	// A2AGateway is the A2A gateway's availability.
	// +optional
	A2AGateway *A2AGatewayAvailabilitySpec `json:"a2aGateway,omitempty"`
}

// A2AGatewayAvailabilitySpec is the A2A gateway's availability, under mode
// next.
type A2AGatewayAvailabilitySpec struct {
	// Replicas is how many A2A gateway pods run. One holds the gateway's Lease
	// and does the work, and the others stand by to take over. Defaults to 2.
	// Set 1 where the namespace's quota has no room for the extra pod a
	// rolling update starts. The operator renders more than one replica only
	// once a gateway on the image it renders has taken the Lease (the
	// GatewayElected condition), and one replica until then. At most 5: only
	// one replica works at a time, and the count feeds the namespace pod quota.
	// +optional
	// +kubebuilder:validation:Minimum=1
	// +kubebuilder:validation:Maximum=5
	Replicas *int32 `json:"replicas,omitempty"`
}

// SecuritySpec manages Kubernetes RBAC, Pod Security, and Cloud Workload Identity,
// decoupling the operator from being strictly tied to GCP.
type SecuritySpec struct {
	// ServiceAccountName is the Kubernetes Service Account bound to the Deployment.
	// +optional
	ServiceAccountName string `json:"serviceAccountName,omitempty"`

	// ServiceAccountAnnotations specifies custom annotations to apply to the generated ServiceAccount.
	// +optional
	ServiceAccountAnnotations map[string]string `json:"serviceAccountAnnotations,omitempty"`

	// ScopedServiceAccountPool maps each GCP project the agent may read to the
	// Google service account that reads it. The credential broker mints a
	// short-lived token for the account a request's project maps to, instead
	// of using the agent's own identity — which, holding a project-level
	// roles/container.viewer, can read objects in every cluster in the project.
	//
	// Keyed on the project, not the cluster. One cluster per project is the
	// shape of the estate this runs over, the project is the IAM unit a
	// declaration in spec.scope is written in, and two clusters in one project
	// share an account by design: the account holds no grant of its own, and
	// what tells two clusters apart is the per-cluster RBAC that arrives with
	// the token, not the identity presenting it.
	//
	// Each account is provisioned by Terraform, never by this operator. A
	// controller must not grant authority beyond its requester's, and minting
	// cloud principals inside the loop that is supposed to bound the agent
	// would put the grant on the wrong side of that boundary.
	//
	// Arming is explicit and independent of the scope: declaring a project in
	// spec.scope arms nothing, and listing accounts here arms nothing either.
	// Only `enabled: true` arms the broker. The composition writes the list
	// from Terraform's output whether or not the pool is on, so a list that
	// armed the broker by being non-empty would arm every install that
	// provisioned an account.
	//
	// A project absent from this list is REFUSED, never served on the ambient
	// credential. That is the point of the field, and it is also the first
	// thing an operator will hit: adding a project to spec.scope without an
	// account here produces a refusal naming the missing project.
	//
	// Absent, or present with enabled false, keeps the previous behaviour —
	// one identity for every cluster — and renders
	// CREDENTIAL_PROXY_SCOPED_SA_POOL=0 so that the mode a deployment is in
	// can be read off the Deployment rather than inferred from what is absent.
	// +optional
	ScopedServiceAccountPool *ScopedServiceAccountPoolSpec `json:"scopedServiceAccountPool,omitempty"`

	// WorkloadIdentityFederation gives the credential proxy a GCP identity that
	// does not come from the metadata server.
	//
	// Optional hardening rather than a requirement. GKE resolves Workload
	// Identity by pod IP, so the broker's pod holds one cloud identity for
	// whatever runs in it, and what it can mint is whatever that identity may
	// mint. Federation replaces the metadata server with a projected
	// service-account token exchanged for a GCP access token over STS, which
	// narrows the pod to what the provider's attribute conditions allow.
	//
	// Absent means the broker keeps using the metadata server. That is a
	// supported arrangement: the broker has a pod of its own, so the identity is
	// already out of reach of the shell that runs model-authored code.
	// +optional
	WorkloadIdentityFederation *WorkloadIdentityFederationSpec `json:"workloadIdentityFederation,omitempty"`

	// EgressPolicy selects the NetworkPolicy the operator renders for the agent
	// Pod. "None" (the default) renders nothing.
	//
	// "Allowlist" renders a default-deny egress policy that permits only the
	// destinations the agent legitimately needs. Because NetworkPolicy has no
	// deny rule, a destination is denied by not appearing on the list, and the
	// credential API of the link-local metadata server — 169.254.169.254 on TCP
	// 80, where anything that can make an HTTP request can mint the node or
	// Workload Identity service account's tokens — is one of the destinations
	// left off. That address does appear on the list once, on port 53 only:
	// under Cloud DNS for GKE it is the Pod's DNS resolver, and withholding it
	// leaves the agent unable to resolve any of the names the rest of the
	// allowlist is written in. Port 53 reaches no token.
	//
	// READ THIS BEFORE YOU BELIEVE THE NAME. THIS FIELD BLOCKS NOTHING TODAY.
	// Not the metadata server, not anything else. Setting it to Allowlist can
	// only widen what the agent Pod may send, never narrow it.
	//
	// That is not a bug in the rules below; it is what NetworkPolicy does.
	// Policies selecting one Pod are unioned — the Pod may send whatever any of
	// them permits — and the API has no deny rule, so an added policy is a
	// monotone operation. It cannot subtract. The agent Pod is already selected
	// for egress by <name>-gateway-netpol, which the operator renders on every
	// reconcile whether this field is set or not — unless
	// spec.networkPolicy.enabled is false, which withholds the gateway policy.
	// That makes this the Pod's only policy: the one shape where this field
	// enforces for real on an enforcing CNI, denying everything off its list.
	// Everywhere else, turning this on leaves the
	// Pod's permitted egress a strict superset of what it was. In the default
	// shape the only destination it adds is the credential broker on TCP 8765
	// — plus, when the agent is not exporting telemetry, the managed collector
	// namespace on 4317/4318, because the gateway policy omits its own OTel
	// rule in that case and this one keeps gke-managed-otel, which the Hermes
	// tracing plugin still addresses there. With an endpoint, both policies
	// name the namespace read off it. Anything egressAllowlist names is added
	// on top of that.
	//
	// What the gateway policy already permits, and therefore what this cannot
	// take away:
	//
	//   - 169.254.169.254/32 on port 53 only, where it is the Cloud DNS for
	//     GKE resolver rather than a credential path. The gateway policy opens
	//     no metadata credential port: the gateway Pod holds no Google identity
	//     (it runs as its own unannotated ServiceAccount), so there is no
	//     metadata path left for this field to close.
	//   - TCP 443 to 0.0.0.0/0 minus the private ranges, unless the
	//     FQDNNetworkPolicy annotation is set. So every HTTPS destination on
	//     the public internet stays open, and with it the exfiltration half of
	//     what this control is meant to be.
	//
	// The overlap is deliberate rather than an oversight. Narrowing
	// <name>-gateway-netpol's internet rule is the work that turns this field
	// into a control.
	//
	// So what is this for today? Two things, and they are worth having, but
	// neither is enforcement. It renders an auditable statement of the
	// destinations the agent is supposed to need, in an object an operator can
	// diff and a reviewer can read. And it establishes the field, the refusal
	// rules and the reconcile behaviour, so that narrowing the gateway policy
	// later is a change to one policy rather than a new feature.
	//
	// Three conditions the operator cannot check for you.
	//
	//   - The policy does nothing at all on a cluster whose CNI does not
	//     enforce NetworkPolicy (GKE Standard without network policy enabled);
	//     Autopilot and GKE Dataplane V2 always enforce. An unenforced policy
	//     is stored and returned by kubectl exactly like an enforced one, so
	//     there is nothing for the operator to read.
	//   - Any other policy in the namespace that selects this Pod and permits
	//     wider egress re-opens what this one closes, as the two above do.
	//   - NodeLocal DNSCache, if the cluster runs it, may lose DNS entirely.
	//     It runs hostNetwork, so on Cilium and Dataplane V2 its traffic
	//     carries a host or remote-node identity, which neither the
	//     k8s-app: node-local-dns Pod selector nor the 169.254.20.10/32 CIDR
	//     peer in the rendered DNS rule is guaranteed to match. Both work on
	//     an iptables dataplane, which is why both are rendered. This is the
	//     only one of the three that can take the agent down rather than
	//     quietly weaken it — every allowlisted destination is reached by
	//     name, so no DNS means no egress at all. Check
	//     `kubectl -n kube-system get ds node-local-dns` and confirm
	//     resolution from the agent container after enabling.
	//
	// WHAT IT WILL COST, once the gateway policy is narrowed and this field
	// starts blocking things. None of the following happens today, for the
	// reason above: every destination on this list is one <name>-gateway-netpol
	// still permits to the same Pod. Read it as the bill that falls due, not as
	// the current behaviour — and do not schedule a capability review for a
	// change that will not alter anything yet.
	//
	// The allowlist covers DNS, the credential broker, LiteLLM, the namespace
	// of the OpenTelemetry collector the agent resolved, the Hindsight memory
	// API, and whatever egressAllowlist adds. The gke and developer_knowledge
	// MCP servers go through the broker and are unaffected. Everything else the
	// agent container reaches on its own would go away:
	//
	//   - DuckDuckGo web search, which the shared default config turns on for
	//     every profile, and the "browser" toolset on an image built with a
	//     browser (the agent image ships none, and every profile disables the
	//     toolset);
	//   - github.com reached directly from the sandbox, though not the gh and
	//     git wrappers, which go through the broker;
	//   - nothing in cluster_agent_reconcile.py, which reads its management
	//     project from GKE_PROJECT_ID (pinned in the managed .env, beside
	//     RECONCILE_PROJECT pinned empty) and asks no metadata server.
	//
	// Those would not be accidental casualties. Unrestricted egress from a
	// container that searches the web, or drives a browser on an image built
	// with one, is the exfiltration path, so the capabilities this would
	// remove are the same ones that make the control worth having. Restore
	// individual destinations with egressAllowlist.extraRules — noting that
	// NetworkPolicy matches addresses, never DNS names, so restoring a hosted
	// service means naming its address ranges.
	//
	// Credentialed gcloud and kubectl, and the version-control verbs, are
	// unaffected: all of them call the broker, and the broker is on the
	// allowlist.
	//
	// TURNING THIS OFF DOES NOT DELETE THE POLICY. An egress policy is a
	// guardrail, and the operator will not remove a guardrail it may not have
	// created, so setting this back to "None" leaves
	// <name>-sandbox-metadata-deny in place, still denying what it denied. To
	// undo it, set egressPolicy: None first and then
	// `kubectl -n NS delete networkpolicy NAME-sandbox-metadata-deny`. Deleting
	// it while the field still reads "Allowlist" only earns it back on the next
	// reconcile.
	// +kubebuilder:validation:Enum=None;Allowlist
	// +optional
	EgressPolicy string `json:"egressPolicy,omitempty"`

	// EgressAllowlist tunes the destinations egressPolicy: Allowlist permits.
	// Ignored for any other egressPolicy value.
	// +optional
	EgressAllowlist *EgressAllowlistSpec `json:"egressAllowlist,omitempty"`

	// DisallowSecretsRead omits core `secrets` (`get`, `list`, `watch`) from the
	// reader ClusterRole (`kubeagents:minimal:<ns>:<name>`).
	//
	// True omits `secrets` from the ClusterRole.
	// False grants `get`, `list`, and `watch` on `secrets` (`<name>-kube-proxy`
	// strips secret payloads from every response with `KUBE_PROXY_REDACT_SECRETS=true`).
	// Absent (nil) omits `secrets` on a new install where the ClusterRole does
	// not exist yet. On an existing install, absent preserves the existing
	// ClusterRole's `secrets` rule; an install whose ClusterRole was deleted or
	// renamed reads as new.
	// +optional
	DisallowSecretsRead *bool `json:"disallowSecretsRead,omitempty"`

	// TierIdentity is the per-tier identity switch (#9489): with it Enabled,
	// cluster commands run as each tier's own Kubernetes ServiceAccount on the
	// target cluster, minted per command, instead of the broker's shared
	// identity. Absent reads as Disabled.
	//
	// Enabled takes effect only once this release carries every piece it needs
	// and the TierIdentityReady condition has been True once with it Enabled
	// (the activation then holds across later generations);
	// until then the condition says what is missing and nothing changes. Once
	// active it stays on: a cluster or tier that stops passing has its commands
	// refused, never sent on the shared identity.
	// +kubebuilder:validation:Enum=Disabled;Enabled
	// +optional
	TierIdentity string `json:"tierIdentity,omitempty"`
}

// WorkloadIdentityFederationSpec names the pool the proxy federates through and
// the service account it impersonates once it gets there.
//
// The Helm chart sets both fields from
// platformAgent.security.workloadIdentityFederation, and refuses a half-filled
// block rather than relying on the fail-safe below. What no install surface
// does is create the pool itself: the runnable pool, provider and
// roles/iam.workloadIdentityUser commands are in
// docs/designs/agent-shell-sandboxing.md.
type WorkloadIdentityFederationSpec struct {
	// Audience is the provider's full resource name, in the form STS expects as
	// the `aud` claim:
	//
	//	//iam.googleapis.com/projects/<number>/locations/global/workloadIdentityPools/<pool>/providers/<provider>
	//
	// The projected token's audience is set from this verbatim. A mismatch is
	// rejected by STS at exchange time with `invalid_target`, not at admission,
	// so it surfaces as a proxy that starts and then fails every command.
	// +kubebuilder:validation:MaxLength=512
	// +kubebuilder:validation:Pattern=`^//iam\.googleapis\.com/projects/[0-9]+/locations/global/workloadIdentityPools/[^/]+/providers/[^/]+$`
	// +optional
	Audience string `json:"audience,omitempty"`

	// ServiceAccountEmail is the GSA the federated principal impersonates.
	//
	// Impersonation rather than direct grants: the agent's roles are already
	// attached to this service account by every install surface, and rebuilding
	// that grant set against a federated principal would mean maintaining it
	// twice. The federated principal therefore needs exactly one permission —
	// roles/iam.workloadIdentityUser on this account — and nothing else moves.
	// +kubebuilder:validation:MaxLength=256
	// +optional
	ServiceAccountEmail string `json:"serviceAccountEmail,omitempty"`
}

// EgressAllowlistSpec supplies the parts of the agent Pod's egress allowlist
// that the operator cannot derive from the PlatformAgent itself.
type EgressAllowlistSpec struct {
	// ControlPlaneCIDRs are the address ranges of the Kubernetes API server,
	// permitted on port 443.
	//
	// Refused, with the same Degraded report extraRules gets, if a range
	// contains a metadata server address or is broader than /16 (/32 for
	// IPv6). A GKE control plane is a /28 or a single address, so a wider
	// range is an internet rule in a field named for the control plane — and
	// this policy is an exfiltration control as well as a metadata one.
	//
	// The operator cannot derive this and NetworkPolicy has no selector for it:
	// on GKE the control plane is outside the cluster, at a private /28 you
	// chose at creation time or at a public address, and the in-cluster
	// "kubernetes" Service is translated to that address before policy is
	// evaluated. Leaving this empty is allowed and is the stricter choice. It
	// costs the agent container its API-server connection, which matters to
	// any sidecar or plugin you added that talks to the API. Find the range with
	// `gcloud container clusters describe CLUSTER --format='value(privateClusterConfig.masterIpv4CidrBlock,endpoint)'`.
	// On a cluster with a public endpoint that command emits a bare address;
	// paste it as-is and it is widened to a single-host prefix.
	// +optional
	ControlPlaneCIDRs []string `json:"controlPlaneCIDRs,omitempty"`

	// ExtraRules are appended verbatim to the rendered policy, for
	// destinations a plugin or a custom sidecar needs.
	//
	// A rule that would re-permit the metadata server is not rendered — an
	// escape hatch that can reopen the escape is not one. It is also not
	// silently skipped: the agent goes Degraded with reason
	// EgressAllowlistRefused, naming the rule and why, while the policy
	// without that rule is still rendered and still maintained. A dropped rule
	// that left the agent Ready would mean an unreachable destination with
	// nothing in kubectl describe to explain it.
	// +optional
	ExtraRules []networkingv1.NetworkPolicyEgressRule `json:"extraRules,omitempty"`
}

// ScopedServiceAccountPoolSpec is the scoped service account pool: the switch
// that arms it and the project-to-account mapping it serves.
//
// The two are separate fields so that the mapping can be written before the
// pool is on. The accounts hold no IAM grant until per-cluster RBAC lands, and
// an install that provisioned them should be able to carry the list without
// putting the broker onto identities that read nothing.
//
// Enabled with an empty list is refused at admission. The broker refuses to
// start on an empty pool, which is right — an armed pool with no members would
// refuse every request — but the failure would be a crashloop several layers
// from the field, so it is caught in `kubectl apply` instead.
//
// The rule guards `has(self.enabled)` first. On the API server the guard is
// never false: `enabled` carries a default, structural defaulting runs before
// CEL, so the key is present by the time the rule reads it. It stays because
// the rule is also evaluated offline, by
// TestThePoolAdmissionRuleEvaluatesAsDocumented and any validator that does
// not apply defaults, where a block written without the key would otherwise
// fail `!self.enabled` with `no such key`; and a guard that is true whenever
// the key is present costs nothing.
// +kubebuilder:validation:XValidation:rule="!has(self.enabled) || !self.enabled || (has(self.serviceAccounts) && size(self.serviceAccounts) > 0)",message="scopedServiceAccountPool.enabled requires at least one serviceAccounts entry; the broker refuses to start on an empty pool"
type ScopedServiceAccountPoolSpec struct {
	// Enabled arms the credential broker: with it true, every cluster read is
	// made as the account its project maps to, and a project with no entry is
	// refused. Default false, and it should stay false until the pool's
	// accounts hold authority.
	// +kubebuilder:default=false
	// +optional
	Enabled bool `json:"enabled,omitempty"`

	// ServiceAccounts is the mapping, one entry per project.
	//
	// Keyed on projectId by the API server, so a repeated project is rejected
	// at admission. Without that a copy-pasted entry whose projectId was never
	// changed is admitted, reconciles, changes the ConfigMap hash and rolls
	// the broker — which then refuses to start, because the broker will not
	// resolve one project to two accounts by taking whichever came last. The
	// failure is a crashloop with the cause several layers away, so it is
	// worth catching in `kubectl apply`.
	//
	// No upper bound here: the pool grows with the projects in scope, and the
	// Terraform module's scoped_pool_max_accounts is the bound an operator
	// declares on it from the host project's free service-account quota,
	// which the plan holds the derived set to before any entry reaches this
	// list. That bound is declared, not read: the quota is shared with the
	// agent's own accounts and the plan cannot see it.
	// +listType=map
	// +listMapKey=projectId
	// +optional
	ServiceAccounts []ScopedServiceAccount `json:"serviceAccounts,omitempty"`
}

// ScopedServiceAccount binds one GCP project to the Google service account
// permitted to read its clusters.
//
// The patterns are the broker's own component regexes, which is the property
// that matters: they are narrower than GCP's naming rules in places, and being
// identical to what the broker will accept is what stops the API server
// admitting an entry the broker then refuses. They are enforced here as well as
// there because a separator or a quote in one of them would produce a key that
// silently matches nothing.
type ScopedServiceAccount struct {
	// ProjectID is the project whose clusters this account reads, which need
	// not be the project the agent runs in.
	// +kubebuilder:validation:Pattern=`^[a-z0-9][a-z0-9-]*$`
	// +kubebuilder:validation:MaxLength=63
	ProjectID string `json:"projectId"`

	// ServiceAccountEmail is the account scoped to this project. It lives in
	// the host project, whatever project it reads; Terraform's
	// `scoped_service_accounts` output is the source of these values.
	// +kubebuilder:validation:Pattern=`^[a-z][a-z0-9-]{4,28}[a-z0-9]@[a-z0-9-]{6,30}\.iam\.gserviceaccount\.com$`
	ServiceAccountEmail string `json:"serviceAccountEmail"`
}

// IntegrationSpec isolates common platform-specific external connections.
type IntegrationSpec struct {
	// Forges declares the forges this agent works with: which provider each
	// one is, where it is, and which organisation it acts for. Repositories
	// name a forge from this list.
	//
	// Set Forges and Repositories, or the deprecated GitHub alias, not both;
	// there is no rule for which one wins that would not surprise somebody.
	// +listType=map
	// +listMapKey=name
	// +kubebuilder:validation:MaxItems=16
	// +optional
	Forges []ForgeSpec `json:"forges,omitempty"`

	// Repositories declares the repositories this agent works with, each on
	// one of Forges, and what the agent does with it. The operator seeds them
	// into the gitops-state ConfigMap: the GitOps repository and the managed
	// ones into managed_repos, in that order, the context ones into
	// context_repos, and the project ones into project_repos. Seeding only adds; an entry removed here stays in the
	// ConfigMap until an administrator removes it there too.
	// +listType=atomic
	// +kubebuilder:validation:MaxItems=2000
	// +kubebuilder:validation:XValidation:rule="self.filter(r, r.role == 'gitops').size() <= 1",message="at most one repository may have role gitops"
	// +optional
	Repositories []RepositorySpec `json:"repositories,omitempty"`

	// GitHub configures the GitHub integration.
	//
	// Deprecated: use Forges and Repositories, which name their forge. This
	// field is kept as an alias: it means one forge named "github" with
	// provider "github" and namespace Org, and, when GitRepo is set, one
	// repository on it with role "gitops". It will be removed in a future API
	// version.
	// +optional
	GitHub *GitHubSpec `json:"github,omitempty"`
}

// Repository roles: what the agent does with a declared repository.
const (
	// RepositoryRoleGitOps is the repository the agent's GitOps work lands in.
	// It is seeded first into managed_repos, and at most one repository has it.
	RepositoryRoleGitOps = "gitops"
	// RepositoryRoleManaged is a further repository the agent writes to. It is
	// seeded into managed_repos after the GitOps one.
	RepositoryRoleManaged = "managed"
	// RepositoryRoleContext is a repository the agent only reads. It is seeded
	// into context_repos, for which the token minter renders read-only scopes.
	RepositoryRoleContext = "context"
	// RepositoryRoleProject is a repository holding one project's planner
	// records. It is seeded into project_repos, for which the token minter
	// renders read-only scopes as for context. The credential broker serves it
	// only to clones by the profile ProjectPlanner names and to the curator's
	// snapshot, and never writes it; the curator doesn't index it yet.
	RepositoryRoleProject = "project"
)

// writeRoles are the roles of the repositories the agent writes to, in the
// order they are seeded into managed_repos.
var writeRoles = []string{RepositoryRoleGitOps, RepositoryRoleManaged}

// ForgeSpec declares one forge: which provider it is, where, and which
// organisation the agent acts for there.
//
// Each provider asserts its own hosts, namespace grammar, and path depth, so a
// repository on another host is refused rather than rewritten into a
// same-named repository on this one. See
// docs/designs/version-control-support.md §6.
//
// A gitlab, gitea or bitbucket forge's credentialsRef is required by the API
// server too, so it holds with the webhook off -- the chart ships it off. So
// are a gitea or bitbucket-datacenter forge's host, the hostname-only rule for
// host, and the providers that read identity.
// +kubebuilder:validation:XValidation:rule="has(self.provider) || !has(self.host) || size(self.host) == 0 || self.host.lowerAscii() in ['github.com', 'www.github.com', 'ssh.github.com']",message="a forge at a host other than github.com names its provider: github for a GitHub Enterprise Server, gitlab for a GitLab instance, gitea for a Gitea instance, bitbucket-datacenter for a Bitbucket Data Center instance, azure-devops for an Azure DevOps Server instance"
// +kubebuilder:validation:XValidation:rule="!has(self.provider) || self.provider != 'gitlab' || has(self.credentialsRef)",message="a gitlab forge needs credentialsRef.name: the Secret holding its access token under the key token"
// +kubebuilder:validation:XValidation:rule="!has(self.provider) || self.provider != 'gitea' || has(self.credentialsRef)",message="a gitea forge needs credentialsRef.name: the Secret holding its access token under the key token"
// +kubebuilder:validation:XValidation:rule="!has(self.provider) || self.provider != 'gitea' || (has(self.host) && size(self.host) > 0)",message="a gitea forge has no default host; host is required"
// +kubebuilder:validation:XValidation:rule="!has(self.provider) || !(self.provider in ['bitbucket', 'bitbucket-datacenter']) || has(self.credentialsRef)",message="a bitbucket or bitbucket-datacenter forge needs credentialsRef.name: the Secret holding its access token under the key token"
// +kubebuilder:validation:XValidation:rule="!has(self.provider) || self.provider != 'bitbucket-datacenter' || (has(self.host) && size(self.host) > 0)",message="a bitbucket-datacenter forge needs host: the hostname of the Bitbucket Data Center instance"
// +kubebuilder:validation:XValidation:rule="!has(self.provider) || self.provider != 'azure-devops' || has(self.credentialsRef)",message="an azure-devops forge needs credentialsRef.name: the Secret holding its access token under the key token"
// +kubebuilder:validation:XValidation:rule="!has(self.host) || !(self.host.contains(':') || self.host.contains('/'))",message="host is the hostname alone, with no port and no path: a provider that supports another port takes it in port, and an instance at a context path is not supported"
// +kubebuilder:validation:XValidation:rule="!has(self.identity) || size(self.identity) == 0 || (has(self.provider) && self.provider in ['bitbucket', 'bitbucket-datacenter', 'azure-devops'])",message="identity is for a bitbucket, bitbucket-datacenter, or azure-devops forge: GitHub, GitLab and Gitea name the account their credential acts as"
// +kubebuilder:validation:XValidation:rule="!has(self.caBundleRef) || (has(self.host) && size(self.host) > 0 && !(self.host.lowerAscii() in ['gitlab.com', 'www.gitlab.com', 'github.com', 'www.github.com', 'ssh.github.com', 'bitbucket.org', 'www.bitbucket.org', 'dev.azure.com']))",message="caBundleRef is for a self-managed host: gitlab.com, github.com, bitbucket.org and dev.azure.com present a certificate the public CAs sign, and a private CA must never vouch for it"
// +kubebuilder:validation:XValidation:rule="!has(self.caBundleRef) || !has(self.scheme) || self.scheme != 'http'",message="caBundleRef cannot be set when scheme is http"
// +kubebuilder:validation:XValidation:rule="!has(self.scheme) || self.scheme != 'http' || (has(self.provider) && self.provider == 'gitea')",message="scheme http is only supported for provider gitea"
// +kubebuilder:validation:XValidation:rule="!has(self.scheme) || self.scheme != 'http' || (has(self.host) && (self.host.lowerAscii().endsWith('.svc') || self.host.lowerAscii().endsWith('.svc.cluster.local')))",message="scheme http sends the forge token unencrypted and is only allowed for an in-cluster service host (*.svc or *.svc.cluster.local)"
// +kubebuilder:validation:XValidation:rule="!has(self.port) || self.port == 0 || (has(self.provider) && self.provider == 'gitea')",message="port is only supported for provider gitea"
type ForgeSpec struct {
	// Name identifies the forge within this PlatformAgent. Repositories refer
	// to it by this name. The deprecated GitHub alias is the forge "github".
	// +kubebuilder:validation:MinLength=1
	// +kubebuilder:validation:MaxLength=63
	// +kubebuilder:validation:Pattern=`^[a-z0-9]([a-z0-9-]*[a-z0-9])?$`
	Name string `json:"name"`

	// Provider names the forge's kind. It is the discriminator the operator
	// writes into the gitops-state ConfigMap as each repository's `type`, so
	// the agent reads which forge was declared rather than guessing from the
	// URL's text.
	//
	// "github", "gitlab", "gitea", "bitbucket" (Bitbucket Cloud, at
	// bitbucket.org), "bitbucket-datacenter" (a Bitbucket Data Center
	// instance at the declared host), and "azure-devops" (Azure DevOps
	// Services at dev.azure.com; the schema also accepts a custom Azure
	// DevOps Server host, though on-premises Server does not accept
	// Microsoft Entra bearer tokens and is not usable until Personal Access
	// Token Basic authentication is added) are registered; the enum grows
	// with each agent-side provider. Omitted, it is "github".
	//
	// A forge at a host other than a spelling of github.com must name it, so
	// a forge written for another instance is never read as a GitHub
	// Enterprise Server by default.
	// +kubebuilder:validation:Enum=github;gitlab;gitea;bitbucket;bitbucket-datacenter;azure-devops
	// +optional
	Provider string `json:"provider,omitempty"`

	// Host is the forge hostname. Omit it for the provider's default
	// ("github.com" for GitHub, "gitlab.com" for GitLab, "bitbucket.org" for
	// Bitbucket Cloud, "dev.azure.com" for Azure DevOps Services); a gitea or
	// bitbucket-datacenter forge has no default and must set it. It is the
	// hostname alone: a port or a path is refused here; a
	// provider that supports another port takes it in `port`, and an instance
	// at a context path is not supported. A host the declared
	// provider does not serve is rejected, and an alternative spelling of one
	// it does serve resolves to the provider's canonical host. It may also be a
	// self-managed instance's hostname: a GitLab instance, a Gitea instance, a
	// GitHub Enterprise Server instance, a Bitbucket Data Center instance, or
	// a custom Azure DevOps Server host (accepted by the schema, though
	// on-premises Server does not accept Microsoft Entra bearer tokens and is
	// not usable until PAT Basic authentication is added).
	// Every repository on the forge must then name that host or leave it
	// implied. A self-managed provider such as "gitea" or
	// "bitbucket-datacenter" has no default, so the host is required there. A
	// host another provider serves is rejected, and so is a host under a
	// domain where the provider runs its own services (for GitHub:
	// github.com, githubusercontent.com, ghe.com and others).
	//
	// An install serves one GitHub host: github.com, or one GitHub Enterprise
	// Server instance. A second GitHub forge at another host is rejected, and
	// so is one host declared for two providers.
	//
	// The pattern is a DNS name, which every forge's host is; it is here rather
	// than only in the webhook so the API server still refuses whitespace and
	// control characters when the operator runs with ENABLE_WEBHOOKS=false.
	// +kubebuilder:validation:MaxLength=253
	// +kubebuilder:validation:Pattern=`^$|^[A-Za-z0-9]([A-Za-z0-9-]*[A-Za-z0-9])?(\.[A-Za-z0-9]([A-Za-z0-9-]*[A-Za-z0-9])?)*$`
	// +optional
	Host string `json:"host,omitempty"`

	// Namespace is the organisation, user, or group path the agent acts for on
	// this forge — the GitHub org that GitHubSpec called Org. A repository
	// given as a bare name is qualified by it, so without it every repository
	// on this forge must name its namespace. If omitted, the organisation the
	// token minter and GITHUB_ORG use is read from the first accepted
	// repository the agent writes to on this forge, the GitOps one first; bare
	// repository names are not qualified by it.
	//
	// On GitHub it is also the organisation the token minter scopes the
	// agent's credentials to; a repository in another organisation is not
	// given a token. On GitLab it, with the group of every repository declared
	// on the forge, is the set of groups the credential broker serves, so a
	// token that reaches further is still refused there. On Bitbucket it is
	// the same set: workspaces on Bitbucket Cloud, project keys on Bitbucket
	// Data Center. On Azure DevOps it is the organization (`<org>`) or
	// organization and project (`<org>/<project>`).
	//
	// The schema pattern is every forge's grammar at once, not GitHub's: the
	// tight rule depends on Provider and a CRD pattern cannot dispatch on a
	// sibling field, so the provider applies that one. What the schema is for is
	// the part that does not vary — a namespace holds no whitespace and no
	// control characters, which the API server must keep enforcing when the
	// operator runs with ENABLE_WEBHOOKS=false.
	// +kubebuilder:validation:MaxLength=255
	// +kubebuilder:validation:Pattern=`^$|^[A-Za-z0-9][A-Za-z0-9._/-]*$`
	// +optional
	Namespace string `json:"namespace,omitempty"`

	// Scheme is how the forge is reached: "https", the default, or "http".
	// Only a provider that allows plain http accepts it, and only when it is
	// written out; GitHub is https only. Over http the token and repository
	// contents cross the network unencrypted, so admission warns, and it is
	// meant for a forge inside the cluster.
	// +kubebuilder:validation:Enum=https;http
	// +optional
	Scheme string `json:"scheme,omitempty"`

	// Port is the forge's port, for a forge not on the scheme's default port.
	// Only provider "gitea" accepts it; it is refused for every other provider,
	// a self-managed GitLab included, whose broker client does not compose one.
	// +kubebuilder:validation:Minimum=1
	// +kubebuilder:validation:Maximum=65535
	// +optional
	Port int32 `json:"port,omitempty"`

	// CredentialsRef names a Secret in the PlatformAgent's namespace holding
	// the credentials for this forge. It is for providers whose credentials an
	// administrator supplies, and it is required for them. GitHub's come from
	// the install's GitHub App through the token minter, so it is ignored for
	// provider "github", and admission warns when it is set there.
	//
	// For GitLab and Gitea the Secret holds an access token under the key
	// `token`: on GitLab a group or project access token, or a dedicated
	// account's personal access token where the tier offers neither; on Gitea
	// a dedicated account's access token. It is mounted into the credential
	// broker's pod only, never the agent's or the sandbox's, and read on every
	// call, so rotating the token is updating the Secret. A GitLab or
	// Bitbucket Secret may also hold a read-only token under the key
	// `read-token`; the broker presents it only to clone the forge's context
	// repositories, never on a write.
	//
	// For Bitbucket the Secret has the same keys. On Bitbucket Cloud the token
	// is a workspace access token, or the API token of an account that exists
	// only for this install; a repository access token reaches one repository,
	// so it serves an install with one repository only, because the broker
	// holds one credential per host. On Bitbucket Data Center it is a project
	// HTTP access token. The broker sends it as `Authorization: Bearer`. Git
	// gets it with the username `x-token-auth` on Cloud, and as a bearer on
	// Data Center.
	// For Azure DevOps the Secret holds a pre-minted Microsoft Entra bearer
	// token under the key `token`, with an optional read-only bearer token
	// under `read-token` for context repositories. The broker sends it as
	// `Authorization: Bearer` to the API and via `authtype=Bearer` to git.
	// +optional
	CredentialsRef *ForgeCredentialsRef `json:"credentialsRef,omitempty"`

	// CABundleRef names a Secret in the PlatformAgent's namespace that holds
	// the PEM CA certificates that signed this forge's TLS certificate:
	// a self-managed instance behind a private CA. The broker trusts these
	// certificates for this forge's host only, beside the system bundle, in
	// its API client and in git. On a GitHub Enterprise Server forge, the
	// chart also gives them to the token minter, which trusts them for all of
	// its outbound calls. It is
	// for a forge at a self-managed host, GitLab, GitHub Enterprise Server,
	// Bitbucket Data Center, or a custom Azure DevOps Server host (accepted
	// by the schema, though on-premises Server cannot authenticate until PAT
	// Basic authentication is added): it is refused when host
	// is empty, gitlab.com, github.com, bitbucket.org, or dev.azure.com, whose
	// certificates the public CAs sign.
	//
	// The operator mounts the one key into the credential broker's pod only.
	// The mount is optional: a missing Secret does not stop the broker, and
	// calls to this forge answer FORGE_TLS_UNTRUSTED until it exists. The
	// broker reads the file on each call, so an update reaches it with no
	// restart.
	// +optional
	CABundleRef *ForgeCABundleRef `json:"caBundleRef,omitempty"`

	// Identity is the login this forge's credential acts as, for a token
	// that cannot name its own account through the forge's API. The broker
	// compares it with the authors of proposals and comments, to tell this
	// install's own from another person's. Without it, and with a token that
	// the forge's current-user call refuses, every such check is refused with
	// FORGE_IDENTITY_UNKNOWN.
	//
	// It is for bitbucket, bitbucket-datacenter, and azure-devops forges only.
	// On Bitbucket Cloud it is the account UUID, such as `{0f3b2c1d-...}`, with
	// or without its braces, and any other value is refused: an access token has
	// a bot account, which the current-user call refuses. On Bitbucket Data
	// Center it is the username of the account the token acts as; a project or
	// repository token needs none, because the instance names its user in every
	// answer. On Azure DevOps it is the account ID or unique name (email) the
	// token acts as, when the token cannot read connectionData. GitHub, GitLab
	// and Gitea name the account through their own API, so they refuse the
	// field.
	// +kubebuilder:validation:MaxLength=255
	// +kubebuilder:validation:Pattern=`^$|^[A-Za-z0-9._@+{}-]+$`
	// +optional
	Identity string `json:"identity,omitempty"`
}

// ForgeCABundleRef names the Secret key that holds a forge's CA certificates.
// A CA certificate is public, but it is kept in a Secret for its integrity:
// whoever can change it chooses which servers the broker presents the forge's
// token to. In a Secret, changing it needs the same rights as changing the
// token Secret beside it, which a ConfigMap does not.
//
// The key rule is the operator's IsConfigMapKey, which Kubernetes applies to
// Secret keys too and which the pattern alone does not hold: it also refuses
// "." and a key that starts with "..".
// +kubebuilder:validation:XValidation:rule="!has(self.key) || !(self.key == '.' || self.key.startsWith('..'))",message="caBundleRef.key may not be . or start with .."
type ForgeCABundleRef struct {
	// Name is the Secret's name: a lowercase DNS subdomain.
	// +kubebuilder:validation:MinLength=1
	// +kubebuilder:validation:MaxLength=253
	// +kubebuilder:validation:Pattern=`^[a-z0-9]([-a-z0-9]*[a-z0-9])?(\.[a-z0-9]([-a-z0-9]*[a-z0-9])?)*$`
	Name string `json:"name"`

	// Key is the Secret key that holds the PEM certificates. Defaults to
	// "ca.crt".
	// +kubebuilder:validation:MaxLength=253
	// +kubebuilder:validation:Pattern=`^[-._a-zA-Z0-9]+$`
	// +kubebuilder:default="ca.crt"
	// +optional
	Key string `json:"key,omitempty"`
}

// ForgeCredentialsRef names the Secret holding a forge's credential. The JSON
// shape is corev1.LocalObjectReference's, so existing resources apply
// unchanged; it is a type of its own so the name can carry the Secret-name
// rule in the schema. The operator mounts the Secret into the broker's pod,
// and a name the API server refuses there would otherwise pass admission and
// then fail the broker Deployment's apply on every reconcile.
type ForgeCredentialsRef struct {
	// Name is the Secret's name: a lowercase DNS subdomain.
	// +kubebuilder:validation:MinLength=1
	// +kubebuilder:validation:MaxLength=253
	// +kubebuilder:validation:Pattern=`^[a-z0-9]([-a-z0-9]*[a-z0-9])?(\.[a-z0-9]([-a-z0-9]*[a-z0-9])?)*$`
	Name string `json:"name"`
}

// RepositorySpec declares one repository on a declared forge, and what the
// agent does with it.
// +kubebuilder:validation:XValidation:rule="!has(self.baseBranch) || size(self.baseBranch) == 0 || (self.role != 'context' && self.role != 'project')",message="baseBranch may not be set on a context or project repository: it is never written, and its branch pin is the ref in the gitops-state ConfigMap"
type RepositorySpec struct {
	// Forge is the name of the entry in Forges this repository lives on.
	// +kubebuilder:validation:MinLength=1
	// +kubebuilder:validation:MaxLength=63
	Forge string `json:"forge"`

	// Repository is a clone URL, an scp-style remote, a namespace-qualified
	// path, or a bare name to be qualified by Namespace. A URL or remote must
	// name one of the forge's own hosts.
	// +kubebuilder:validation:MinLength=1
	// +kubebuilder:validation:MaxLength=2048
	Repository string `json:"repository"`

	// Namespace qualifies a bare repository name, overriding the forge's
	// namespace for this repository only.
	// +kubebuilder:validation:MaxLength=255
	// +kubebuilder:validation:Pattern=`^$|^[A-Za-z0-9][A-Za-z0-9._/-]*$`
	// +optional
	Namespace string `json:"namespace,omitempty"`

	// Role is what the agent does with the repository: "gitops" for the
	// repository its GitOps work lands in, "managed" for a further repository
	// it writes to, "context" for one it only reads, "project" for one holding
	// a project's planner records, which only the planner profile reads.
	// +kubebuilder:validation:Enum=gitops;managed;context;project
	Role string `json:"role"`

	// BaseBranch is the branch every pull request onto this repository must
	// target. The credential broker enforces it: it refuses a proposal onto
	// any other branch, and a clone that names no branch checks it out. Empty
	// means the repository's own default branch. It may be set on a "gitops"
	// or a "managed" repository, not on a "context" or "project" one, which is never
	// written and whose branch pin is the ref in the gitops-state ConfigMap.
	// The deprecated GitHub alias has no place for it: pinning the GitOps
	// repository's base takes Forges and Repositories.
	//
	// The schema holds it to the branch names the broker accepts
	// (providers/validate.validate_branch), because the chart installs the
	// operator with its webhook off. Like the broker, it also holds it to one
	// spelling per branch, the name or refs/heads/ and the name: a value
	// starting with heads/, or with refs/heads/ followed by refs/heads/ or
	// heads/, is refused, because the broker would read it as another branch.
	// +kubebuilder:validation:MaxLength=200
	// +kubebuilder:validation:Pattern=`^$|^[A-Za-z0-9][A-Za-z0-9._/-]*$`
	// +kubebuilder:validation:XValidation:rule="self != 'HEAD'",message="baseBranch may not be HEAD"
	// +kubebuilder:validation:XValidation:rule="!self.startsWith('refs/heads/') || (self.matches('^refs/heads/[A-Za-z0-9]') && self != 'refs/heads/HEAD')",message="baseBranch after refs/heads/ must start with a letter or digit and may not be HEAD"
	// +kubebuilder:validation:XValidation:rule="!self.startsWith('heads/')",message="baseBranch may not start with heads/: write the branch name, or refs/heads/ and the name"
	// +kubebuilder:validation:XValidation:rule="!self.startsWith('refs/heads/refs/heads/') && !self.startsWith('refs/heads/heads/')",message="baseBranch may carry one refs/heads/ prefix, not refs/heads/ followed by refs/heads/ or heads/"
	// +kubebuilder:validation:XValidation:rule="!self.contains('..') && !self.contains('/.') && !self.contains('//') && !self.contains('@{') && !self.contains('.lock/')",message="baseBranch must be a git branch name: no '..', '/.', '//', '@{' or '.lock/'"
	// +kubebuilder:validation:XValidation:rule="!self.endsWith('/') && !self.endsWith('.') && !self.endsWith('.lock')",message="baseBranch must be a git branch name: it may not end in '/', '.' or '.lock'"
	// +optional
	BaseBranch string `json:"baseBranch,omitempty"`
}

// GitHubSpec contains the configuration for the GitHub integration.
//
// Deprecated: use ForgeSpec and RepositorySpec. Kept so existing
// PlatformAgent resources keep applying unchanged; ResolveGit folds it into
// the same ResolvedIntegration and every consumer reads that instead.
type GitHubSpec struct {
	// Org is the target GitHub organization or user account for the agent environment.
	// If omitted and GitRepo is provided, the organization is inferred from the repository owner.
	// +kubebuilder:validation:MaxLength=39
	// +kubebuilder:validation:Pattern=`^$|^[a-zA-Z0-9]([a-zA-Z0-9-]{0,37}[a-zA-Z0-9])?$`
	// +optional
	Org string `json:"org,omitempty"`

	// GitRepo is the optional target GitOps repository URL or owner/repo shorthand for the agent environment.
	// When omitted or empty, no repository is initially configured, and repositories can be registered
	// in the gitops-state ConfigMap by a cluster administrator.
	// +kubebuilder:validation:MaxLength=2048
	// +optional
	GitRepo string `json:"gitRepo,omitempty"`
}

// TelemetrySpec configures where the agent's OpenTelemetry signals are sent.
type TelemetrySpec struct {
	// OTLPEndpoint is the base URL of an OTLP/HTTP collector, for example
	// "http://otel-collector.otel-collector.svc.cluster.local:4318". Give the base URL
	// only — the per-signal path ("/v1/traces") is appended by the exporter.
	//
	// Setting it pins the endpoint and disables in-cluster collector discovery. Leave it
	// empty to let the operator discover a collector and fall back to the GKE Managed
	// OpenTelemetry collector. The empty alternative in the pattern is required because
	// the API server validates an explicitly-set "", which omitempty does not suppress.
	// +kubebuilder:validation:MaxLength=2048
	// +kubebuilder:validation:Pattern=`^$|^https?://[^\s]+$`
	// +optional
	OTLPEndpoint string `json:"otlpEndpoint,omitempty"`

	// PeopleSeen keeps one hashed key and a last-active time per verified
	// chat person in the gateway's people bucket, for 30 days after their
	// last turn, and serves the people seen in the last 7 and 30 days as
	// kubeagents_a2a_gateway_people_seen. False writes no
	// key, deletes every key the bucket holds at the gateway's next start,
	// and serves no sample.
	// +kubebuilder:default=true
	// +optional
	PeopleSeen *bool `json:"peopleSeen,omitempty"`
}

// NetworkPolicySpec configures the operator-generated egress NetworkPolicy.
// Tier-2 typed equivalent of the kubeagents.x-k8s.io/{dns-cluster-ip,metadata-daemon-ip}
// annotations; the annotations remain as the escape hatch and win over this field.
type NetworkPolicySpec struct {
	// Enabled turns operator-managed NetworkPolicy generation off entirely, for
	// installs that manage network policy through their own tooling. Unset means on.
	// +optional
	Enabled *bool `json:"enabled,omitempty"`

	// DNSClusterIPs pins the cluster DNS Service ClusterIPs. Setting it disables
	// discovery, like spec.telemetry.otlpEndpoint. Each entry is a bare IP with no
	// prefix; the operator writes it into rule 1 as a /32 or /128.
	//
	// The per-item pattern is here rather than left to the resolver because an entry
	// the resolver cannot parse is dropped and the pin silently reverts to discovery.
	// It bounds the IPv4 octets and rejects the leading-zero form net.ParseIP refuses
	// (010.96.0.10), so the usual typos are apply-time errors -- but it is a shape
	// check, not net.ParseIP: a malformed IPv6 literal the hextet alternation admits
	// still reaches the resolver, which logs it and falls back to discovery.
	// EgressPeer.CIDR and MetadataDaemonSpec.Endpoint below carry the same bound for
	// the same reason.
	// +kubebuilder:validation:MaxItems=8
	// +kubebuilder:validation:items:MaxLength=45
	// +kubebuilder:validation:items:Pattern=`^((((25[0-5]|2[0-4][0-9]|1[0-9][0-9]|[1-9]?[0-9])\.){3}(25[0-5]|2[0-4][0-9]|1[0-9][0-9]|[1-9]?[0-9]))|(([0-9a-fA-F]{0,4}:){1,7}[0-9a-fA-F]{0,4}))$`
	// +optional
	DNSClusterIPs []string `json:"dnsClusterIPs,omitempty"`

	// MetadataDaemon describes the node-local cloud metadata daemon. Leave nil to let
	// the operator discover the container port from the kube-system/gke-metadata-server
	// DaemonSet (falling back to port 988 and 169.254.169.252). Overriding the endpoint
	// via annotation, spec, or operator flag opts out of discovery and uses port 988.
	// Present with Endpoint "" emits no post-NAT rule at all, for datapaths that evaluate
	// pre-NAT or clouds without one.
	// +optional
	MetadataDaemon *MetadataDaemonSpec `json:"metadataDaemon,omitempty"`

	// AdditionalEgress appends CIDR-and-port egress rules to the generated policy.
	// Entries are not passed through untouched: every peer CIDR is canonicalised,
	// and three things the schema below cannot express are dropped by the operator
	// instead -- an IPv4-mapped IPv6 peer, which clears the IPv6 prefix floor and
	// then fails the IPv4 one once collapsed to the block it means; an except that
	// is not a strict subset of its peer, which the API server would reject the
	// whole policy for; and a rule left with no usable peer, which would otherwise
	// permit egress to every destination. Each drop is logged and costs only the
	// entry it names. Everything else is rejected at admission -- except an entry
	// with no ports, which is admitted and opens every port to its peers. See
	// EgressRule.ports.
	// +kubebuilder:validation:MaxItems=32
	// +optional
	AdditionalEgress []EgressRule `json:"additionalEgress,omitempty"`

	// AgentAPIClients names the pods in the agent's namespace, beside the
	// web console, that may reach the agent API on the pod network (the
	// agent-api-auth listener behind the agent's Service, port 8643). The
	// operator admits the web console's pods (app.kubernetes.io/name:
	// web-console) and the pods each entry's podLabels match, and no other
	// pod. A client still has to present the agent API key; an entry only
	// lets its connections through. Loopback, kubectl port-forward and
	// kubectl exec never cross the policy. Where the cluster does not enforce
	// NetworkPolicy, this admits and refuses nothing.
	// +kubebuilder:validation:MaxItems=8
	// +optional
	AgentAPIClients []AgentAPIClient `json:"agentAPIClients,omitempty"`
}

// AgentAPIClient is one in-namespace client of the agent API, by the labels
// its pods carry. Every label must match.
type AgentAPIClient struct {
	// PodLabels are the labels the client's pods carry.
	// +kubebuilder:validation:MinProperties=1
	// +kubebuilder:validation:MaxProperties=8
	PodLabels map[string]string `json:"podLabels"`
}

// MetadataDaemonSpec pins the post-NAT metadata-daemon egress target in the LiteLLM policy (litellm-policy), the one generated policy that still opens the metadata path; the gateway policy opens none.
type MetadataDaemonSpec struct {
	// Endpoint is the daemon IP. "" (explicitly set) suppresses that rule entirely;
	// the empty alternative in the pattern is required because the API server
	// validates an explicitly-set "", which omitempty does not suppress.
	// +kubebuilder:validation:Pattern=`^($|(((25[0-5]|2[0-4][0-9]|1[0-9][0-9]|[1-9]?[0-9])\.){3}(25[0-5]|2[0-4][0-9]|1[0-9][0-9]|[1-9]?[0-9]))|(([0-9a-fA-F]{0,4}:){1,7}[0-9a-fA-F]{0,4}))$`
	// +kubebuilder:validation:MaxLength=45
	Endpoint string `json:"endpoint"`
}

// EgressRule is a deliberately narrow projection of networkingv1.NetworkPolicyEgressRule:
// CIDR + port list only. It keeps the CRD OpenAPI small and forbids the selector-based
// peers that would let a CR reference pods/namespaces the operator does not vet.
type EgressRule struct {
	// +kubebuilder:validation:MinItems=1
	// +kubebuilder:validation:MaxItems=16
	To []EgressPeer `json:"to"`

	// Ports restricts the rule to these destination ports. Omitting it emits a rule
	// with peers and no ports, which in NetworkPolicy semantics permits EVERY port
	// to those peers -- the mirror of the case the operator refuses to emit, a rule
	// with ports and no surviving peer. That is standard NetworkPolicy behaviour and
	// a legitimate thing to ask for, so it is admitted rather than blocked and
	// nothing is logged; list the ports if you did not mean it.
	// +kubebuilder:validation:MaxItems=16
	// +optional
	Ports []EgressPort `json:"ports,omitempty"`
}

// EgressPeer defines a CIDR block and optional exclusions.
type EgressPeer struct {
	// CIDR is an IPv4/IPv6 block or host IP, e.g. 10.0.0.0/24 or 10.0.0.1.
	//
	// The prefix length is bounded by the pattern rather than left to the resolver:
	// 12-32 for IPv4 and 48-128 for IPv6, the same floors toEgressRules enforces.
	// Stating them at admission turns "the rule silently never took effect" into an
	// apply-time error.
	//
	// One case the pattern cannot express and the resolver handles instead: an
	// IPv4-mapped IPv6 block such as ::ffff:0:0/96 is a 128-bit prefix by every
	// textual measure, so it clears the IPv6 floor here, and is then collapsed to its
	// IPv4 equivalent and re-measured against the IPv4 floor by normalizeCIDRTarget --
	// which is what stops it emitting as 0.0.0.0/0. Excluding the mapped form by
	// regex would mean enumerating every zero-compression spelling of the first five
	// hextets; the resolver decides it in one comparison.
	// +kubebuilder:validation:MinLength=1
	// +kubebuilder:validation:MaxLength=49
	// +kubebuilder:validation:Pattern=`^((((25[0-5]|2[0-4][0-9]|1[0-9][0-9]|[1-9]?[0-9])\.){3}(25[0-5]|2[0-4][0-9]|1[0-9][0-9]|[1-9]?[0-9])(/(1[2-9]|2[0-9]|3[0-2]))?)|(([0-9a-fA-F]{0,4}:){1,7}[0-9a-fA-F]{0,4}(/(4[89]|[5-9][0-9]|1[01][0-9]|12[0-8]))?))$`
	CIDR string `json:"cidr"`

	// Except carves ranges out of CIDR. Each entry must be a strict subset of CIDR --
	// contained by it and narrower than it -- because ValidateIPBlock rejects the
	// whole NetworkPolicy otherwise, which would freeze every other egress rule at
	// its previous revision. The resolver applies the same test and drops an except
	// that fails it rather than forwarding it.
	//
	// An entry may be a bare host address as well as a block, the same as CIDR above
	// -- a bare address means a /32 or /128. The prefix is optional here for that
	// symmetry alone: writing 10.0.1.5 next to a cidr that accepts 10.0.1.5 should
	// not be an apply-time rejection quoting a 200-character regex. Unlike CIDR
	// there is no prefix floor, because an except is bounded by having to be a
	// strict subset of its peer.
	// +kubebuilder:validation:MaxItems=16
	// +kubebuilder:validation:items:MaxLength=49
	// +kubebuilder:validation:items:Pattern=`^((((25[0-5]|2[0-4][0-9]|1[0-9][0-9]|[1-9]?[0-9])\.){3}(25[0-5]|2[0-4][0-9]|1[0-9][0-9]|[1-9]?[0-9])(/([0-9]|[12][0-9]|3[0-2]))?)|(([0-9a-fA-F]{0,4}:){1,7}[0-9a-fA-F]{0,4}(/([0-9]|[1-9][0-9]|1[01][0-9]|12[0-8]))?))$`
	// +optional
	Except []string `json:"except,omitempty"`
}

// EgressPort defines a port and transport protocol.
type EgressPort struct {
	// +kubebuilder:validation:Enum=TCP;UDP;SCTP
	Protocol string `json:"protocol"`
	// +kubebuilder:validation:Minimum=1
	// +kubebuilder:validation:Maximum=65535
	Port int32 `json:"port"`
}

// AgentSpec defines the common infrastructure configuration shared across all agent types.
type AgentSpec struct {
	// Deployment abstracts the Kubernetes Pod/Deployment configuration.
	// +optional
	Deployment *DeploymentSpec `json:"deployment,omitempty"`

	// Security configures RBAC, Pod Security, and Workload Identity.
	// +optional
	Security *SecuritySpec `json:"security,omitempty"`

	// Telemetry configures OpenTelemetry export for this agent.
	// +optional
	Telemetry *TelemetrySpec `json:"telemetry,omitempty"`

	// NetworkPolicy configures the operator-generated egress NetworkPolicy.
	// +optional
	NetworkPolicy *NetworkPolicySpec `json:"networkPolicy,omitempty"`

	// Proxy is the outbound HTTP proxy for the requests that leave the cluster.
	// +optional
	Proxy *ProxySpec `json:"proxy,omitempty"`
}

// ProxySpec is the install's outbound HTTP proxy. The operator sets the proxy
// variables (HTTP_PROXY, HTTPS_PROXY, NO_PROXY and their lowercase forms) on
// the credential broker, the A2A gateway, the Teams inbound receiver and
// kube-proxy, and the chart sets them on LiteLLM and the GitHub token minter.
// The agent container gets none. Egress is added to the egress policies of
// the A2A gateway, the Teams inbound receiver, LiteLLM and the token minter,
// so a pod that is told to use the proxy can also reach it; the policies of
// the broker and kube-proxy limit no egress.
// With a proxy set here, literal proxy entries in spec.deployment.env reach
// neither the broker nor the gateway.
// +kubebuilder:validation:XValidation:rule="has(self.httpProxy) || has(self.httpsProxy)",message="spec.proxy names no proxy: set httpsProxy, httpProxy or both"
// +kubebuilder:validation:XValidation:rule="!has(self.caBundleRef) || has(self.httpsProxy)",message="spec.proxy.caBundleRef needs spec.proxy.httpsProxy: the bundle is for a proxy that re-signs HTTPS"
// +kubebuilder:validation:XValidation:rule="!has(self.trustCABundleForCloudAPIRelay) || !self.trustCABundleForCloudAPIRelay || has(self.caBundleRef)",message="spec.proxy.trustCABundleForCloudAPIRelay needs spec.proxy.caBundleRef: there is no proxy CA bundle to trust"
type ProxySpec struct {
	// HTTPProxy is the proxy for plain HTTP requests, as HTTP_PROXY takes it:
	// a URL with a host and no path, such as http://proxy.corp.example:3128.
	// The host is a name, an IPv4 address or a bracketed IPv6 address. It
	// carries no credentials: the value is written into pod specs, which
	// are readable far more widely than a Secret.
	// +kubebuilder:validation:MaxLength=255
	// +kubebuilder:validation:Pattern=`^https?://([A-Za-z0-9]([A-Za-z0-9.-]*[A-Za-z0-9])?\.?|\[[0-9A-Fa-f:.]+\])(:[0-9]{1,5})?/?$`
	// +optional
	HTTPProxy string `json:"httpProxy,omitempty"`

	// HTTPSProxy is the proxy for HTTPS requests, as HTTPS_PROXY takes it, in
	// the same form as HTTPProxy.
	// +kubebuilder:validation:MaxLength=255
	// +kubebuilder:validation:Pattern=`^https?://([A-Za-z0-9]([A-Za-z0-9.-]*[A-Za-z0-9])?\.?|\[[0-9A-Fa-f:.]+\])(:[0-9]{1,5})?/?$`
	// +optional
	HTTPSProxy string `json:"httpsProxy,omitempty"`

	// NoProxy lists further hosts that bypass the proxy: a host name, a domain
	// suffix with a leading dot, an IP address or a CIDR block. The operator
	// always bypasses localhost, names ending in .svc or .cluster.local, the
	// metadata server and the Kubernetes API's Service address; this adds to
	// that list. An in-cluster host written as <svc> or <svc>.<ns> matches
	// none of those and belongs here.
	// +kubebuilder:validation:MaxItems=64
	// +kubebuilder:validation:items:MaxLength=253
	// +kubebuilder:validation:items:Pattern=`^[A-Za-z0-9.*:/_\[\]-]+$`
	// +optional
	NoProxy []string `json:"noProxy,omitempty"`

	// Egress says where the proxy listens, as CIDR-and-port rules in the form
	// spec.networkPolicy.additionalEgress takes and with the same checks. A
	// NetworkPolicy cannot name a host, so a proxy on a private address is
	// unreachable from the pods' egress policies until its address is listed
	// here. A proxy on a public address and port 443 needs none.
	// +kubebuilder:validation:MaxItems=8
	// +optional
	Egress []EgressRule `json:"egress,omitempty"`

	// CABundleRef names the CA certificates of a proxy that re-signs HTTPS.
	// The credential broker, the A2A gateway, the Teams inbound receiver and
	// kube-proxy trust them beside the public CAs for every request they make
	// out of the cluster except the credential broker's Google API relays
	// (Cloud API, remote MCP, watcher GCP, Pub/Sub platform, and fleet cluster
	// endpoint discovery) and its fleet Kubernetes relay to a cluster reached
	// by its DNS endpoint, which verify against the public roots only unless
	// trustCABundleForCloudAPIRelay is true. The chart does the same for
	// LiteLLM and the GitHub token minter. The agent container gets nothing.
	// It needs httpsProxy.
	// +optional
	CABundleRef *ProxyCABundleRef `json:"caBundleRef,omitempty"`

	// TrustCABundleForCloudAPIRelay lets the credential broker's Google API
	// relays (Cloud API /v1/gcp/, remote MCP /v1/mcp/, watcher GCP
	// /v1/watcher/gcp/, Pub/Sub platform /v1/pubsub/gcp/, and /v1/k8s/ endpoint
	// discovery) verify upstream Google API certificates against CABundleRef
	// beside the public CAs. Off by default: those relays verify against the
	// public roots only, so a re-signing proxy must exempt *.googleapis.com
	// (or the install's custom universe domain) from TLS inspection unless this
	// field is true. Turning this on means the proxy terminates TLS for those
	// relays and the relay's Google access token passes through the proxy.
	// The fleet Kubernetes relay (/v1/k8s/) to a cluster reached by its DNS
	// endpoint carries the same token and has no cluster CA to pin, so it
	// follows this field too: public roots only when false, and exempt
	// *.gke.goog at the proxy. A cluster reached by IP address keeps its own
	// CA whatever this field says.
	// This field governs the relays' own connections only. The broker's token
	// refresh uses the Google auth library, which trusts CABundleRef and
	// follows the proxy variables: with spec.security.workloadIdentityFederation
	// set, the refresh goes through the proxy whatever this field says. With
	// Workload Identity alone, the token comes from the metadata server, which
	// never goes to the proxy. gcloud and kubectl that the broker runs for the
	// agent trust CABundleRef by design.
	// Needs caBundleRef.
	// +optional
	TrustCABundleForCloudAPIRelay bool `json:"trustCABundleForCloudAPIRelay,omitempty"`
}

// ProxyCABundleRef names the Secret key that holds the CA certificates of a
// proxy that re-signs HTTPS. Whoever holds the private key of a CA in it can
// answer for any host to the pods that trust it. A CA certificate is public,
// but it is kept in a Secret for its integrity, as ForgeCABundleRef's is:
// changing it then needs the same rights as changing the token Secrets.
//
// The key rule is ForgeCABundleRef's.
// +kubebuilder:validation:XValidation:rule="!has(self.key) || !(self.key == '.' || self.key.startsWith('..'))",message="caBundleRef.key may not be . or start with .."
type ProxyCABundleRef struct {
	// Name is the Secret's name, in the PlatformAgent's namespace: a
	// lowercase DNS subdomain.
	// +kubebuilder:validation:MinLength=1
	// +kubebuilder:validation:MaxLength=253
	// +kubebuilder:validation:Pattern=`^[a-z0-9]([-a-z0-9]*[a-z0-9])?(\.[a-z0-9]([-a-z0-9]*[a-z0-9])?)*$`
	Name string `json:"name"`

	// Key is the Secret key that holds the PEM certificates. Defaults to
	// "ca.crt".
	// +kubebuilder:validation:MaxLength=253
	// +kubebuilder:validation:Pattern=`^[-._a-zA-Z0-9]+$`
	// +kubebuilder:default="ca.crt"
	// +optional
	Key string `json:"key,omitempty"`
}

type DeploymentStatus struct {
	// Name is the exact name of the underlying Kubernetes Deployment.
	// +optional
	Name string `json:"name,omitempty"`

	// ReadyReplicas indicates how many replicas are fully ready.
	// +optional
	ReadyReplicas int32 `json:"readyReplicas,omitempty"`
}

type ServiceStatus struct {
	// Endpoint is the primary URL or IP (including protocol and port) to reach the agent.
	// +optional
	Endpoint string `json:"endpoint,omitempty"`
}

type StorageStatus struct {
	// Bound indicates if the primary PVC has been successfully provisioned.
	// +optional
	Bound bool `json:"bound,omitempty"`

	// CapacityBytes is the size of the filesystem on the agent's data volume,
	// as the gateway pod's event watcher last read it. Absent before the first
	// poll, while the watcher is disabled, after two polls in a row with no
	// fleet reading (including k8s_event_watcher_watch_set_ready below 1), or
	// when a ready watcher answers without the volume metric.
	// +optional
	CapacityBytes *int64 `json:"capacityBytes,omitempty"`

	// FreeBytes is the space left on the agent's data volume for the agent's
	// own non-root user, read with CapacityBytes. The DataVolumeNearlyFull
	// condition is computed from the two.
	// +optional
	FreeBytes *int64 `json:"freeBytes,omitempty"`
}

// TelemetryStatus reports the telemetry wiring the operator resolved for this agent.
//
// The endpoint alone cannot distinguish "we discovered the managed collector" from "we
// found nothing and fell back to it", so the source is reported alongside it — that
// distinction is the whole diagnostic question when spans do not arrive.
type TelemetryStatus struct {
	// OTLPEndpoint is the collector endpoint written into the agent pod. Empty when the
	// source is None, which is the one case where the pod is given no endpoint at all.
	// +optional
	OTLPEndpoint string `json:"otlpEndpoint,omitempty"`

	// OTLPEndpointSource is how the endpoint was chosen: DeploymentEnv, Spec,
	// OperatorEnv, Discovered, Default, or None. None means discovery completed and
	// this cluster has no collector, so the agent runs with OTEL_SDK_DISABLED=true and
	// exports nothing; Default still means the GKE managed collector, and is what an
	// install gets when discovery is switched off or could not complete.
	// +optional
	OTLPEndpointSource string `json:"otlpEndpointSource,omitempty"`
}

// InferenceStatus reports the Platform Agent's default model, and the reasoning effort
// configured on it, as the install's LiteLLM config states them.
//
// A resource reference, a Vertex AI endpoint path or a Bedrock ARN, keeps its resource id
// only, so a project id, a region or an account id never appears here. The provider and
// model are absent when the config states no default model; the reasoning effort is
// absent whenever the entry states none.
type InferenceStatus struct {
	// Provider is the LiteLLM provider slug, the text before the first "/" of the
	// default model (gemini, vertex_ai, anthropic, openai, hosted_vllm).
	// +optional
	Provider string `json:"provider,omitempty"`

	// Model is the model name after the provider, as typed, or the resource id alone
	// for a resource reference.
	// +optional
	Model string `json:"model,omitempty"`

	// ReasoningEffort is the reasoning_effort the install's LiteLLM config states on
	// the default model's entry, as typed: low, medium or high from the chart, or
	// whatever a hand-edited config says. Absent when the entry states none, so the
	// model thinks at its own default, and absent while the served CRD predates it.
	// +optional
	ReasoningEffort string `json:"reasoningEffort,omitempty"`
}

// NetworkPolicyStatus reports the network wiring the operator resolved, and its source —
// the same diagnostic split as TelemetryStatus: the value alone cannot say whether a DNS
// IP was discovered or pinned.
type NetworkPolicyStatus struct {
	// Note, deliberately not a doc comment — the blank line below keeps it out of the
	// CRD description that `kubectl explain` prints. No omitempty, deliberately:
	// encoding/json omits a false bool under omitempty, so a disabled agent would
	// serialise as `networkPolicy: {}` and the one state this field exists to report
	// would be the one it could not express. The key is therefore always present,
	// including before anything has resolved it — which is what the doc comment below
	// has to scope, and why this field is not a *bool: a pointer would put the key
	// back to absent for exactly the CR an operator is most likely to be inspecting.

	// Generated reports whether the operator is managing a NetworkPolicy for this
	// agent: true once a reconcile has generated one, false when
	// spec.networkPolicy.enabled is false. It is written only by the Ready status
	// update, so read it alongside the Ready condition — a CR that went Degraded
	// before its first successful reconcile reports false because nothing has
	// resolved the field yet, not because generation is off.
	// +optional
	Generated bool `json:"generated"`

	// DNSClusterIPs are the ClusterIPs written into rule 1.
	// +optional
	DNSClusterIPs []string `json:"dnsClusterIPs,omitempty"`

	// DNSClusterIPsSource reports which rung answered the DNS ClusterIP (Annotation, Spec, OperatorEnv, Discovered, or Default).
	// +optional
	DNSClusterIPsSource string `json:"dnsClusterIPsSource,omitempty"`

	// MetadataDaemonIP is the post-NAT daemon IP in the LiteLLM policy's metadata rule, empty when suppressed.
	// +optional
	MetadataDaemonIP string `json:"metadataDaemonIP,omitempty"`

	// MetadataDaemonPort is the post-NAT daemon port in the LiteLLM policy's metadata rule, resolved from the live
	// DaemonSet when metadataDaemonIPSource is Discovered, else the documented default (988).
	// +optional
	MetadataDaemonPort int32 `json:"metadataDaemonPort,omitempty"`

	// MetadataDaemonIPSource reports which rung answered the metadata daemon IP (Annotation, Spec, OperatorEnv, Discovered, Default, or Suppressed).
	// +optional
	MetadataDaemonIPSource string `json:"metadataDaemonIPSource,omitempty"`
}

// AgentStatus defines the observed state of an agent.
type AgentStatus struct {
	// Phase is the overall state (Pending, Provisioning, Ready, Paused, Degraded, Failed).
	// Paused is a gateway held at zero replicas by spec.deployment.scaleToZero; the
	// Ready condition then reads False with reason ScaledToZero.
	// +optional
	Phase string `json:"phase,omitempty"`

	// ObservedGeneration is the .metadata.generation the status was last computed from.
	// +optional
	ObservedGeneration int64 `json:"observedGeneration,omitempty"`

	// ObservedVersion is the image tag or digest from the reconciled gateway
	// workload's platform-agent container (for example, "v0.12.3", "sha-abc1234",
	// or "sha256:..."), stripped of any registry host and repository path.
	// +optional
	ObservedVersion string `json:"observedVersion,omitempty"`

	// Address is the fully qualified domain name (FQDN) of the agent service.
	// +optional
	Address string `json:"address,omitempty"`

	// LastReconcileTime is the timestamp when the operator last updated this status.
	// +optional
	LastReconcileTime *metav1.Time `json:"lastReconcileTime,omitempty"`

	// Conditions represent the latest available observations of the instance's state.
	// +listType=map
	// +listMapKey=type
	// +optional
	Conditions []metav1.Condition `json:"conditions,omitempty"`

	// HermesCron is what the operator last observed of the agent image's
	// Hermes cron (spec.schedules.hermesCron, #5625).
	// +optional
	HermesCron *HermesCronStatus `json:"hermesCron,omitempty"`

	// TierIdentity is what the operator last observed of the per-tier
	// identity switch (spec.security.tierIdentity). Absent while the switch is
	// unset.
	// +optional
	TierIdentity *TierIdentityStatus `json:"tierIdentity,omitempty"`

	// EffectiveSizingTier is the sizing tier the operator last rendered the
	// credential proxy, the agent-api-auth sidecar and the shell container at:
	// "small", "medium" or "fleet". Under spec.deployment.sizingProfile "auto"
	// it holds the current live tier: promoted proactively by sustained
	// utilization (>= 75% for 5m) or by the fleet-shape floor (the cluster
	// count and the other status.usage readings spec.deployment.sizingProfile
	// lists), stepped down one tier when all dimensions stay <= 55% of the
	// lower tier for 25m (never below that floor, subject to a 30m cooldown),
	// and rolled
	// back when admission or node capacity cannot schedule the replacement pod
	// (the SizingCappedByQuota condition beside it says why). Under an explicit
	// profile it repeats that profile. Absent before the first pass that
	// resolved it.
	// +optional
	EffectiveSizingTier string `json:"effectiveSizingTier,omitempty"`

	// Sizing reports proactive utilization-driven auto-sizing telemetry,
	// soak timestamps, and the current trigger beside EffectiveSizingTier.
	// Absent until the first reconcile under a CRD carrying the field, and
	// while the served CRD predates it.
	// +optional
	Sizing *SizingStatus `json:"sizing,omitempty"`

	// DeploymentStatus tracks the state of the underlying compute.
	// +optional
	DeploymentStatus DeploymentStatus `json:"deploymentStatus,omitempty"`

	// ServiceStatus holds internal/external endpoints.
	// +optional
	ServiceStatus ServiceStatus `json:"serviceStatus,omitempty"`

	// StorageStatus tracks PVC binding state and the data volume's usage.
	// +optional
	StorageStatus StorageStatus `json:"storageStatus,omitempty"`

	// BusReplicas is the A2A bus's NATS server count:
	// the count the bus runs, which only a migration changes (BusMigration);
	// for a new bus, spec.harness.tuning.busReplicas, or 3. Re-derived on
	// every reconcile, so it is a reading of the bus rather than a setting;
	// it is not a claim that a bus is running, and with the claims deleted it
	// no longer decides anything.
	// +optional
	BusReplicas int32 `json:"busReplicas,omitempty"`

	// BusMigration is the A2A bus's server-count migration under spec.mode:
	// next, while one runs or since the last one ended: setting
	// spec.harness.tuning.busReplicas to another count on an existing bus
	// starts one, and it converts the bus without emptying it. Unset when no
	// migration has run.
	// +optional
	BusMigration *BusMigrationStatus `json:"busMigration,omitempty"`

	// Onboarding is the onboarding built-in's first-boot run (#5623): set once
	// the operator sets the onboarding-canary schedule's first-boot run-now,
	// and kept after it ends, so a schedule deleted and created again on this
	// PlatformAgent doesn't onboard it a second time. It follows that run
	// only; a run-now someone sets by hand isn't onboarding. Unset on an
	// install that hasn't onboarded through the operator.
	// +optional
	Onboarding *PlatformAgentOnboardingStatus `json:"onboarding,omitempty"`

	// Note, deliberately not a doc comment — the blank line below keeps it out of the
	// CRD description that `kubectl explain` prints. As on the three status structs
	// above, omitempty does nothing here: encoding/json has no notion of an empty
	// struct, so this key is always serialised, as `{}` before the first reconcile. It
	// is kept for consistency with its neighbours — read the field, not the key's
	// absence, to tell whether telemetry has been resolved.

	// Telemetry reports the resolved OpenTelemetry export configuration.
	// +optional
	Telemetry TelemetryStatus `json:"telemetry,omitempty"`

	// Note, deliberately not a doc comment — the blank line below keeps it out of the
	// CRD description that `kubectl explain` prints. As on the three status structs
	// above, omitempty does nothing here: encoding/json has no notion of an empty
	// struct, so this key is always serialised, as `{}` before the first reconcile. It
	// is kept for consistency with its neighbours — read the field, not the key's
	// absence, to tell whether network policy has been resolved.

	// NetworkPolicy reports the resolved egress NetworkPolicy configuration.
	// +optional
	NetworkPolicy NetworkPolicyStatus `json:"networkPolicy,omitempty"`

	// Note, deliberately not a doc comment — the blank line below keeps it out of the
	// CRD description that `kubectl explain` prints. As on the structs above, omitempty
	// does nothing on a struct field, so this key is always serialised, as `{}` before
	// the first reconcile; its own fields do carry omitempty, so a counter nothing has
	// written is absent rather than 0.

	// Usage summarises the agent's activity: the interfaces its spec enables and
	// aggregate counters of what it has done.
	// +optional
	Usage AgentUsageStatus `json:"usage,omitempty"`

	// Inference reports the Platform Agent's default model, as the install's LiteLLM
	// config states it. The key is absent until the operator reads the config; an
	// empty object means the config states no default model; a read that fails keeps
	// what is there; the key is absent while the served CRD predates it.
	// +optional
	Inference *InferenceStatus `json:"inference,omitempty"`

	// ResolvedUniverseDomain is the Google Cloud API universe domain the
	// operator resolved for this install from spec.harness.universeDomain or
	// from the GKE metadata server (/computeMetadata/v1/universe/universe-domain).
	// Written by the Ready status update; absent before a pass reaches it, when
	// spec.harness.universeDomain is unset and the metadata server did not
	// answer (for example on kind), and while the served CRD predates the field.
	// +optional
	ResolvedUniverseDomain string `json:"resolvedUniverseDomain,omitempty"`

	// UniverseDomainSource reports how ResolvedUniverseDomain was determined
	// ("Spec" when spec.harness.universeDomain is set, "Discovered" when read
	// from the GKE metadata server). Absent alongside ResolvedUniverseDomain.
	// +optional
	UniverseDomainSource string `json:"universeDomainSource,omitempty"`

	// ProfileSubmitMaxAgeSeconds is the live PROFILE_SUBMITS stream's max age,
	// in seconds, when the A2A provision Job last found it longer than this
	// operator creates the stream with (0 when the stream has no age limit).
	// It is absent when the stream is no longer than that, or before a report.
	// Provisioning never changes an existing stream's max age, so one an older operator
	// created longer, or one edited by hand, can keep submissions longer than
	// this operator would, and the dispatcher is told the longer of the two
	// (up to a year): a finished task's tombstone has to outlive its
	// submission. It is read once per provision Job run, so a hand edit is
	// picked up within a day.
	// +optional
	ProfileSubmitMaxAgeSeconds *int64 `json:"profileSubmitMaxAgeSeconds,omitempty"`

	// EffectiveSessionCap is the session cap the operator renders on the
	// session route: spec.harness.tuning.maxSessions, or fewer when the live
	// TASKS stream has no room for that many sessions' consumers, which
	// TASKS cannot be widened to make once it exists. The A2A gateway's
	// session cap, the session ResourceQuota and the provision Job's
	// consumer check follow it; the width a new TASKS stream is created at
	// follows maxSessions. 0 means not one session fits, and plain
	// conversations go to `platform`. Read off the bus's monitoring
	// endpoint, at most every five minutes once set; a pass that cannot read
	// it keeps the value here. Written only where
	// spec.harness.tuning.defaultRoute is `session`, and not before the
	// operator has read an existing install's bus once. On `platform`, which an unset
	// field means, a value an earlier opt-in left is cleared.
	// +optional
	EffectiveSessionCap *int `json:"effectiveSessionCap,omitempty"`

	// EffectiveWarmSessions is how many warm session pods the operator
	// renders on the session route: spec.harness.tuning.warmSessions,
	// bounded by the effective session cap less one and by the TASKS
	// consumers the cap leaves spare. Warm pods use only spare consumers,
	// so a stream with none spare runs without one rather than losing a
	// session. Written with effectiveSessionCap, from the same reading.
	// Under a served CRD that drops this field no warm pod runs until the
	// CRD is updated.
	// +optional
	EffectiveWarmSessions *int `json:"effectiveWarmSessions,omitempty"`
	// InferenceKeys records the inference gateway key Secrets the operator
	// created. Absent until it creates one, and while the served CRD predates
	// the field, in which case the operator creates none.
	// +optional
	InferenceKeys *InferenceKeysStatus `json:"inferenceKeys,omitempty"`
	// UnattendedWrites is the operator's record of
	// spec.schedules.unattendedWrites: the version of the admission policy
	// kube-agents-unattended-writes and of its binding that the operator
	// read, and a mark for each entry of the list. The operator uses an entry
	// only when its mark is checked. Only the operator writes this field.
	// +optional
	UnattendedWrites *UnattendedWritesStatus `json:"unattendedWrites,omitempty"`
}

// InferenceKeysStatus records the inference gateway caller-key Secrets, the
// probe key Secret and the litellm-caller-keys map Secret the operator
// created, by name and UID. Those names are reserved for the operator: it
// uses a Secret at one of them only when its UID is the one recorded here,
// and replaces any other Secret it finds there. It holds no key and no
// digest.
type InferenceKeysStatus struct {
	// SecretUIDs maps each such Secret's name to the UID it was created with.
	// A tier key's Secret is in the profile namespace; every other one is in
	// the PlatformAgent's namespace.
	// +optional
	SecretUIDs map[string]string `json:"secretUIDs,omitempty"`
	// TierUnboundAt maps a tier whose key Secret is recorded to when the
	// operator first found no bound profile listing it. While the applied
	// dispatch config still lists such a tier as live, its key is kept for at
	// most the drain window from then. An entry goes when a bound profile
	// lists the tier again, and on the pass after its key is deleted.
	// +optional
	TierUnboundAt map[string]metav1.Time `json:"tierUnboundAt,omitempty"`
}

// SizingStatus reports proactive utilization-driven sizing telemetry and
// hysteresis soak state alongside status.effectiveSizingTier.
type SizingStatus struct {
	// ActiveTier is the tier currently rendered onto the sized workloads
	// ("small", "medium", or "fleet").
	// +optional
	ActiveTier string `json:"activeTier,omitempty"`

	// DesiredTier is the tier currently justified by the fleet-shape floor
	// and sustained utilization before any ResourceQuota, LimitRange, or surge
	// capacity cap.
	// +optional
	DesiredTier string `json:"desiredTier,omitempty"`

	// Trigger identifies what drove the current ActiveTier or DesiredTier
	// decision: "manual", "cluster-count", "utilization", or "both".
	// "cluster-count" is the fleet-shape floor: the cluster count or any other
	// reading the floor takes, including one that holds the running tier from
	// inside the 80% retain band. The value predates the other readings and is
	// kept so that existing readers of the field do not break.
	// +optional
	Trigger string `json:"trigger,omitempty"`

	// ScaleUpSustainedSince records when a bottleneck dimension first stayed
	// at or above the step-up utilization threshold (>= 75% of current tier
	// capacity). Cleared when utilization falls below threshold or after
	// promotion.
	// +optional
	ScaleUpSustainedSince *metav1.Time `json:"scaleUpSustainedSince,omitempty"`

	// ScaleDownSustainedSince records when all dimensions that shrink in the
	// lower tier first remained at or below the step-down threshold (<= 55%
	// of the lower tier's capacity). Cleared when utilization rises above the
	// threshold, at the fleet-shape floor, or after demotion.
	// +optional
	ScaleDownSustainedSince *metav1.Time `json:"scaleDownSustainedSince,omitempty"`

	// LastTransitionTime records when EffectiveSizingTier last changed, used to
	// enforce the step-down cooldown window.
	// +optional
	LastTransitionTime *metav1.Time `json:"lastTransitionTime,omitempty"`

	// LastObservedPeakPct is the highest utilization percentage (0-100+) seen
	// across the sized workloads on the latest sample.
	// +optional
	LastObservedPeakPct *int32 `json:"lastObservedPeakPct,omitempty"`

	// LastObservedDimension names the bottleneck dimension for
	// LastObservedPeakPct (for example "memory", "cpu", "slots",
	// "child_memory", "cgroup_memory", or "watermark").
	// +optional
	LastObservedDimension string `json:"lastObservedDimension,omitempty"`

	// LastObservedWorkload names the workload owning LastObservedDimension
	// (for example "credential-proxy", "agent-api-auth", or "shell").
	// +optional
	LastObservedWorkload string `json:"lastObservedWorkload,omitempty"`
}

// BusMigrationRetry is one retry of a Failed bus migration run: when it was
// asked for, and the failure it retried.
type BusMigrationRetry struct {
	// At is when the retry was asked for.
	At metav1.Time `json:"at"`
	// FailedIn is the phase the retried attempt failed in.
	FailedIn string `json:"failedIn"`
	// Cause is why the retried attempt failed.
	// +optional
	Cause string `json:"cause,omitempty"`
}

// PlatformAgentOnboardingStatus is the onboarding built-in's first-boot run.
type PlatformAgentOnboardingStatus struct {
	// Phase is where the run is: Requested (the run-now is set and the
	// schedule hasn't started it), Running, Succeeded or Failed. A run that
	// was cancelled or lost reads Failed, with Reason saying which, and so
	// does a run-now the schedule dropped without starting a task (Reason
	// NotStarted), which nothing tries again, and one a person's run-now
	// replaced before this record saw its task (Reason Superseded).
	// +kubebuilder:validation:Enum=Requested;Running;Succeeded;Failed
	Phase string `json:"phase"`

	// RequestedAt is when the operator first recorded the first-boot run-now:
	// the pass that set it, or a later pass when the field couldn't be
	// written then (an older CRD that pruned it).
	RequestedAt metav1.Time `json:"requestedAt"`

	// TaskID is the run's task, once the schedule has started it.
	// +optional
	TaskID string `json:"taskID,omitempty"`

	// CompletedAt is when the run ended.
	// +optional
	CompletedAt *metav1.Time `json:"completedAt,omitempty"`

	// Reason is how the run ended when it didn't succeed: the schedule's
	// lastOutcome (Cancelled, Lost) or lastReason, NotStarted or Superseded.
	// +kubebuilder:validation:Pattern=`^[A-Za-z0-9._-]{0,64}$`
	// +optional
	Reason string `json:"reason,omitempty"`
}

// BusMigrationStatus is one migration of the A2A bus between one NATS server
// and three.
type BusMigrationStatus struct {
	// Leg is the direction: OneToThree (snapshot and restore, behind a write
	// freeze), ThreeToOne (in place), or Reshape (TASKS alone recreated at
	// the width the CR renders, at the count the bus runs, behind a write
	// freeze; started only by the kubeagents.x-k8s.io/bus-reshape
	// annotation). A run of a leg this operator does not run is held
	// (A2ABusMigrationLegUnknown) until the operator that started it carries
	// it on or a person abandons it.
	// +kubebuilder:validation:Enum=OneToThree;ThreeToOne;Reshape
	Leg string `json:"leg"`

	// RunID names this migration's own Jobs, pods, ServiceAccounts and bus
	// principals.
	RunID string `json:"runID"`

	// Phase is where the migration is. Done converted the bus with its data;
	// Abandoned left it at its old count with its data; Failed stopped where
	// a person has to act, and Message says what.
	Phase string `json:"phase"`

	// Abandoning is set once the migration is on its way back to the old
	// count.
	// +optional
	Abandoning bool `json:"abandoning,omitempty"`

	// StartedAt is when the migration began.
	StartedAt metav1.Time `json:"startedAt"`

	// Deadline is the deadline of the stretch the run is on: when an
	// unfinished phase counts as failed, and when the migration's bus
	// credentials stop working. Its Jobs stop a few minutes before it. A
	// run that turns back gets one fresh deadline for its way back
	// (ForwardDeadline keeps the first), and a retry another.
	Deadline metav1.Time `json:"deadline"`

	// Message is the manual step a Failed migration names.
	// +optional
	Message string `json:"message,omitempty"`

	// SettleTime is the total post-raise wait across the one to three restore
	// for each stream's replicas to be current at or above its snapshot's last
	// sequence and its restored durable consumers to answer from their leaders,
	// as a Go duration ("1.2s"). Set when a restore that succeeded reports it.
	// +optional
	SettleTime string `json:"settleTime,omitempty"`

	// Cause is why the run turned back: the phase that failed, and whether
	// it was still running at Deadline. Set at the first failure and kept
	// until a retry, which moves it into Retries.
	// +optional
	Cause string `json:"cause,omitempty"`

	// ForwardDeadline is the deadline the run went forward under, kept once
	// it turned back and Deadline became its way back's.
	// +optional
	ForwardDeadline *metav1.Time `json:"forwardDeadline,omitempty"`

	// PhaseDeadline is a deadline the current phase has of its own, shorter
	// than Deadline, which applies as well: the one to three leg's
	// Converting phase has 15 minutes to get three servers Ready and into
	// one JetStream meta group, since the bus is write-frozen and its only
	// copy is on the staging claim while it waits. Unset in every other
	// phase.
	// +optional
	PhaseDeadline *metav1.Time `json:"phaseDeadline,omitempty"`

	// FailedIn is the phase a Failed run failed in. A run that failed inside
	// the one to three leg's write freeze keeps the freeze, with its
	// snapshot, until a person retries it or gives it up, each with an
	// annotation on the PlatformAgent naming this run (the A2ABusMigrating
	// condition says which). A Failed run blocks any new migration until
	// then.
	// +optional
	FailedIn string `json:"failedIn,omitempty"`

	// Retries records each retry of a Failed run, oldest first, at most
	// three.
	// +optional
	// +kubebuilder:validation:MaxItems=3
	Retries []BusMigrationRetry `json:"retries,omitempty"`

	// GivenUp is set when a person gave a Failed run up: its freeze is
	// lifted, and streams it did not put back are recreated empty.
	// +optional
	GivenUp bool `json:"givenUp,omitempty"`

	// Cleared lists the provisioned streams the latest Clearing phase has
	// deleted, ahead of the conversion or of the rollback after a failed
	// restore (a failed conversion rolls back on the forward clear's
	// record). A restore starts only once it names every one.
	// +optional
	Cleared []string `json:"cleared,omitempty"`

	// FreezeConfirmed is set once every callout replica serves the write
	// freeze's identity map, and only then does the bus render without its
	// static application users and restart into the freeze.
	// +optional
	FreezeConfirmed bool `json:"freezeConfirmed,omitempty"`

	// Warnings are what the restore found and restored anyway: a stream
	// lacking a subject a fresh install has, or a field outside the
	// restore's policy that differs from a fresh install. Together they are
	// reported once, in one Warning Event. At most 4 KiB of them; the last says
	// how many more there were.
	// +optional
	Warnings []string `json:"warnings,omitempty"`

	// ObservedGeneration is the PlatformAgent generation that started this
	// migration. A migration that ended without converting is not started
	// again until busReplicas asks for another count, or the
	// bus-migration-start annotation names the run.
	ObservedGeneration int64 `json:"observedGeneration"`
}

// AgentUsageStatus is the non-sensitive activity summary of an agent. Static
// enums and integer counts only: no prompt, message, resource name or secret is
// ever written here, so the whole struct is safe to read with the same access
// as the rest of the status.
//
// The operator writes ActiveInterfaces, from the spec, on every Ready status
// update, and ToolExecutionsTotal, ToolExecutionsBlockedTotal, EventsIngestedTotal,
// SessionsTotal, ChatSessionsTotal, RemediationsProposedTotal,
// ChatMessagesInboundTotal, LastActiveTime, LastHumanActiveTime,
// ClustersRegistered and ClustersMonitored from the broker's, the event watcher's, the chat
// plugin's and the A2A gateway's metrics
// listeners, InputTokensTotal, OutputTokensTotal and SpendMicrosUSDTotal from
// the inference gateway's (LiteLLM's), and the six proposal readings (RemediationsMergedTotal,
// RemediationsOpen, ProposalsAuthored, RemediationsClosedUnmergedTotal,
// ProposalHumanTouches and ProposalsMergedUntouched) from the broker's, and
// the two people readings (PeopleSeen7d and PeopleSeen30d) from the A2A
// gateway's, TopTools, the broker's top five tool and subcommand pairs,
// the nine origin readings (ProposalsFromChat to ProposalsFromOther)
// from the chat plugin's, and the four stockout proposal readings
// (StockoutProposalsAuthored, StockoutProposalsOpen, StockoutProposalsMerged
// and StockoutProposalsClosed) from the broker's, all of which it reads every
// five minutes on the leader; the
// agent's own ServiceAccount holds no write verb on this status.
type AgentUsageStatus struct {
	// SessionsTotal is the cumulative count of sessions the agent opened: the
	// triage sessions the event watcher opened for events the daemon
	// delivered (its k8s_event_watcher_triage_sessions_total; a session
	// whose inject was filtered, suppressed or failed is not counted) plus
	// the chat conversations the gateway opened a session for (the session_store
	// plugin's kubeagents_chat_sessions_total plus the A2A gateway's
	// kubeagents_a2a_gateway_sessions_total). A
	// chat conversation that resumes after the session store's retention
	// window (seven days by default) counts again. Read every five minutes
	// and kept monotonic across restarts, like toolExecutionsTotal.
	// +optional
	SessionsTotal int64 `json:"sessionsTotal,omitempty"`

	// ChatSessionsTotal is the chat half of SessionsTotal: the chat
	// conversations the gateway opened a session for (the session_store
	// plugin's kubeagents_chat_sessions_total plus the A2A gateway's
	// kubeagents_a2a_gateway_sessions_total), without the event watcher's
	// triage sessions. A re-seed from
	// a status that carries no chatSessionsTotal (an install with triage
	// sessions and no chat yet, or a served CRD that holds the field back)
	// seeds those triage sessions into the chat half, and the counter keeps
	// them. Read every five minutes and kept monotonic the same way as
	// ToolExecutionsTotal. Moves LastActiveTime, as SessionsTotal does; does
	// not move LastHumanActiveTime. Absent while the served CRD predates it.
	// +optional
	ChatSessionsTotal int64 `json:"chatSessionsTotal,omitempty"`

	// EventsIngestedTotal is the cumulative count of cluster events the event
	// watcher accepted for triage: past its reason filter and its dedup
	// window, and not turned away by the agent. Read from the watcher's
	// k8s_event_watcher_events_injected_total every five minutes, kept
	// monotonic across pod, process and operator restarts, and across gateway
	// replicas counted once rather than once per replica; it under-counts
	// rather than over-counts when a listener cannot be read. Events the
	// watcher merely observed are not counted.
	// +optional
	EventsIngestedTotal int64 `json:"eventsIngestedTotal,omitempty"`

	// ToolExecutionsTotal is the cumulative count of CLI and diagnostic tool
	// invocations the credential broker ran, successful or not, plus requests
	// it rejected or failed on before running: its success and error outcomes.
	// Read from the broker's kubeagents_tool_invocations_total every five
	// minutes and kept monotonic the same way; commands refused by policy,
	// busy and abandoned are not counted here but in
	// ToolExecutionsBlockedTotal.
	// +optional
	ToolExecutionsTotal int64 `json:"toolExecutionsTotal,omitempty"`

	// RemediationsProposedTotal is the cumulative count of proposals the
	// credential broker's version-control route opened: proposal-create
	// requests the forge accepted. Read from the broker's
	// kubeagents_vcs_requests_total under verb proposal-create and status
	// success, summed over its provider label, every five minutes and kept
	// monotonic the same way as
	// ToolExecutionsTotal; a proposal the forge refused or that failed is not
	// counted. Moves LastActiveTime.
	// +optional
	RemediationsProposedTotal int64 `json:"remediationsProposedTotal,omitempty"`

	// RemediationsMergedTotal is the forge's count now of the proposals this
	// install authored in its managed repositories that are merged: the
	// broker's readings sweep asks the forge, and this is its
	// kubeagents_vcs_proposals under state merged, projected as the latest
	// poll's reading. A reading, not an accumulation: it falls when a
	// repository leaves the managed list, and the name keeps its Total for
	// the readers that already use it. Part of the outcomes reading with
	// RemediationsOpen and ProposalsAuthored: one poll that cannot read the
	// broker, or reads it without that reading, leaves the three where they
	// were, and a second in a row clears them to absent; the broker itself
	// stops serving a reading more than an hour old. A 0 is a reading. A merge
	// no longer moves LastActiveTime: a reading cannot say when a merge
	// happened, and a merge is a person's or a forge rule's act.
	// +optional
	RemediationsMergedTotal *int64 `json:"remediationsMergedTotal,omitempty"`

	// RemediationsOpen is the forge's count now of this install's proposals
	// that are open: kubeagents_vcs_proposals under state open. Part of the
	// outcomes reading, absent on the same terms as RemediationsMergedTotal.
	// Does not move LastActiveTime.
	// +optional
	RemediationsOpen *int64 `json:"remediationsOpen,omitempty"`

	// ProposalsAuthored is the forge's count now of every proposal this
	// install authored in its managed repositories, open, merged or closed,
	// its own closes included: kubeagents_vcs_proposals summed over state.
	// The denominator of the merge rate, from the same reading as
	// RemediationsMergedTotal; RemediationsProposedTotal, the install's own
	// record of the proposals it opened, can differ from it. Part of the
	// outcomes reading, absent on the same terms as RemediationsMergedTotal.
	// Does not move LastActiveTime.
	// +optional
	ProposalsAuthored *int64 `json:"proposalsAuthored,omitempty"`

	// ChatMessagesInboundTotal is the cumulative count of chat messages that
	// reached the gateway, from every platform it serves: Google Chat, Slack,
	// Teams and its own API port alike. A platform's message is counted at
	// the gateway's dispatch hook, which Hermes runs after dropping its own
	// internal events and before it checks the sender against the
	// allowlist, so an unlisted user's message counts. A turn posted to the
	// agent API's /v1/chat/completions, /v1/responses or /v1/runs counts
	// once the server answers it below status 400, unless it carries a
	// non-empty relay, wake or eval-run marker header, which turns a
	// kube-agents component starts on its own, or relays after the A2A
	// gateway counted them, carry. Other agent API routes do not count.
	// Read every five minutes from the chat_metrics plugin's
	// kubeagents_chat_messages_inbound_total on the platform-agent container
	// of the gateway pod that runs Hermes (above one replica, the leader
	// alone), summed across the pods that have led, and from the A2A
	// gateway's
	// kubeagents_a2a_gateway_messages_inbound_total as well, since Chat
	// ingress is that gateway's there; kept monotonic the same way as
	// ToolExecutionsTotal. Moves LastActiveTime, so a chat turn that runs no
	// brokered command is activity, and LastHumanActiveTime, which nothing
	// else moves.
	// +optional
	ChatMessagesInboundTotal int64 `json:"chatMessagesInboundTotal,omitempty"`

	// ToolExecutionsBlockedTotal is the cumulative count of requests the
	// credential broker did not run to an exit: its blocked outcome
	// (a policy refusal), its busy outcome (the broker's command slots or its
	// child memory budget held the request for the whole wait) and its
	// abandoned outcome (the caller hung up while the request was queued or
	// running). Read from the same kubeagents_tool_invocations_total as
	// ToolExecutionsTotal, over the other three statuses, every five minutes
	// and kept monotonic the same way; the two together are every request the
	// broker's exec route took as far as its policy; a request it
	// rejected as malformed before that reaches neither. A rising share of this against
	// ToolExecutionsTotal says the agent keeps asking for what its mode or
	// policy refuses, or that the broker is saturated. Moves LastActiveTime:
	// a refused command is still the agent at work.
	// +optional
	ToolExecutionsBlockedTotal int64 `json:"toolExecutionsBlockedTotal,omitempty"`
	// BrokerFailuresTotal is the cumulative count of brokered work the
	// credential broker took on and could not carry out for a reason that is
	// its own or its upstream's: a command that ran past its deadline (exit
	// 124), a broker fault on the exec route (a 500), a git failure on the
	// version-control route (a 500 or 502), a failed forge token mint (a
	// 502), or any 5xx on the Cloud API, MCP and watcher relays, whose
	// upstream status passes through. A command's own non-zero exit is not
	// one (that is ToolExecutionsTotal's error outcome), nor is a policy
	// refusal or the broker's own busy (a 403 or 503; the version-control
	// route's 503 for an unreadable managed-repository list is a fault and
	// does count), nor a chat or Slack post the forge refused for the
	// caller's channel or scope; the broker's own chat event pull failing,
	// its Pub/Sub subscription or its credential to it, does count. Read from the
	// broker's kubeagents_broker_execution_failures_total, summed over its
	// kind and tool labels, every five minutes and kept monotonic the same way as
	// ToolExecutionsTotal; a timed-out command counts here and as an error
	// there. A rising share of this against ToolExecutionsTotal says the
	// broker, its credentials or its upstreams are failing, where a policy
	// refusal is the tool counter's blocked outcome in Prometheus. Does not
	// move LastActiveTime: a watcher retrying an unreachable fleet cluster
	// through the relay is not the agent at work.
	// +optional
	BrokerFailuresTotal int64 `json:"brokerFailuresTotal,omitempty"`
	// ChatTurnsErroredTotal is the cumulative count of synchronous chat turns
	// the gateway failed to complete: on the Hermes gateway, an exception out
	// of the turn, a result the agent marked failed (a provider 429 or 5xx, a
	// connection error, the gateway timeout) or a provider authentication
	// failure, counted by the chat_metrics plugin's
	// kubeagents_chat_turns_errored_total on the gateway pod that runs
	// Hermes; and an A2A task that ended failed or
	// rejected, read from the A2A gateway's
	// kubeagents_a2a_gateway_task_terminals_total under those two states.
	// That family carries no platform, so it counts every A2A task's
	// terminal, a door's program-to-program task included, not chat alone;
	// rejected is a task the executor refused, counted as the design asks.
	// Read every five minutes and kept monotonic the same way as
	// ToolExecutionsTotal. Does not move LastActiveTime: the message that
	// started the turn already did.
	// +optional
	ChatTurnsErroredTotal int64 `json:"chatTurnsErroredTotal,omitempty"`
	// BackgroundTasksGaveUpTotal is the cumulative count of background cards on
	// the agent's board whose breaker tripped: cards that exhausted their
	// attempts and gave up, whether a cluster event or a chat ask started
	// them. Hermes parks such a card as blocked and records a gave_up event
	// against it, and that event is what is counted, once per card. Read
	// every five minutes from the chat_metrics plugin's
	// kubeagents_kanban_tasks_gave_up_total on the gateway pod that runs
	// Hermes, which reads the board at scrape time and counts the cards that
	// gave up since its listener started (the ones that had already given up
	// are its baseline, so a restart adds nothing twice; a card that gives
	// up while the gateway restarts is missed, an under-count); kept
	// monotonic the same way as ToolExecutionsTotal. Does not move
	// LastActiveTime: a card giving up is not the agent at work.
	// +optional
	BackgroundTasksGaveUpTotal int64 `json:"backgroundTasksGaveUpTotal,omitempty"`
	// NegativeFeedbackTotal is the cumulative count of thumbs-downs people
	// gave the bot's answers. On the Hermes gateway the
	// chat_feedback_reactions hook counts a -1 or thumbsdown reaction on one
	// of the bot's Slack messages, skin tone or not, whose reactor is not the
	// bot, once per reactor and message within one gateway process (a
	// thumbs-down taken off and put back is one; after a restart the same one
	// counts again, and a reaction before the first inbound message after a
	// start is not counted), into the chat_metrics plugin's
	// kubeagents_chat_feedback_negative_total; Google Chat delivers no
	// reaction events. The A2A gateway's
	// kubeagents_a2a_gateway_answer_feedback_total under rating down joins
	// it: one count each time a verified sender's rating of one of its
	// answers becomes Bad answer, so a repeated tap adds nothing. Read every
	// five minutes and kept monotonic the same way as ToolExecutionsTotal.
	// Does not move
	// LastActiveTime: the message the person rated already did.
	// +optional
	NegativeFeedbackTotal int64 `json:"negativeFeedbackTotal,omitempty"`
	// PositiveFeedbackTotal is the cumulative count of times a verified
	// sender's rating of one of the A2A gateway's answers became Good answer,
	// so a repeated tap adds nothing:
	// kubeagents_a2a_gateway_answer_feedback_total under rating up, summed
	// over its other labels; read every five minutes and kept monotonic the
	// same way as ToolExecutionsTotal. The Hermes gateway counts no thumbs-up,
	// so only ratings through the A2A gateway move it. Does not move LastActiveTime: the message the
	// person rated already did.
	// +optional
	PositiveFeedbackTotal int64 `json:"positiveFeedbackTotal,omitempty"`
	// AutonomousNegativeFeedbackTotal is the cumulative count of
	// thumbs-downs verified chat users gave the posts the agent made on its
	// own (alerts and scheduled or audit reports), counted apart from the
	// answers NegativeFeedbackTotal counts so a thumbs-down on a noisy alert
	// reads as noise rather than a bad answer:
	// kubeagents_a2a_gateway_post_feedback_total under rating down, summed
	// over its other labels, one count each time a user's rating of a post
	// becomes down, so a repeated tap adds nothing. Read every five minutes
	// and kept monotonic the same way as ToolExecutionsTotal. Next mode
	// only: on a today-mode install this stays at 0. Does not move
	// LastActiveTime: a rating is a person's verdict on a post, not the
	// agent at work.
	// +optional
	AutonomousNegativeFeedbackTotal int64 `json:"autonomousNegativeFeedbackTotal,omitempty"`
	// AutonomousPositiveFeedbackTotal is the cumulative count of thumbs-ups
	// verified chat users gave the posts the agent made on its own (alerts
	// and scheduled or audit reports), counted apart from the answers
	// PositiveFeedbackTotal counts so a post's rating never reads as an
	// answer's: kubeagents_a2a_gateway_post_feedback_total under rating up,
	// summed over its other labels, one count each time a user's rating of a
	// post becomes up, so a repeated tap adds nothing. Read every five
	// minutes and kept monotonic the same way as ToolExecutionsTotal. Next
	// mode only: on a today-mode install this stays at 0. Does not move
	// LastActiveTime: a rating is a person's verdict on a post, not the
	// agent at work.
	// +optional
	AutonomousPositiveFeedbackTotal int64 `json:"autonomousPositiveFeedbackTotal,omitempty"`
	// InputTokensTotal is the cumulative count of prompt tokens the inference
	// gateway (LiteLLM) billed for the install's model calls, every model and
	// every caller together. Read every five minutes from each LiteLLM pod's
	// litellm_input_tokens_metric_total (or litellm_input_tokens_metric on a
	// release that names it so), summed over its labels and across pods, and
	// kept monotonic the same way as ToolExecutionsTotal, so a LiteLLM restart,
	// which starts the pod's own counter at zero again, does not reset it. A
	// per-poll delta ceiling sized for tokens applies, far above the one the
	// other counters take. Does not move LastActiveTime: memory consolidation
	// and the scheduled jobs bill through LiteLLM with nobody asking. Absent
	// while the served CRD predates it.
	// +optional
	InputTokensTotal int64 `json:"inputTokensTotal,omitempty"`
	// OutputTokensTotal is the cumulative count of completion tokens the
	// inference gateway billed for the install's model calls: LiteLLM's
	// litellm_output_tokens_metric_total (or litellm_output_tokens_metric),
	// read, summed and kept monotonic as InputTokensTotal is. Does not move
	// LastActiveTime. Absent while the served CRD predates it.
	// +optional
	OutputTokensTotal int64 `json:"outputTokensTotal,omitempty"`
	// SpendMicrosUSDTotal is the cumulative spend the inference gateway
	// attributes to the install's model calls, in micro-dollars (one USD is
	// 1,000,000 micros), so the field stays an integer: LiteLLM's
	// litellm_spend_metric_total (or litellm_spend_metric), a dollar figure
	// LiteLLM computes from its own price map, summed over its labels, scaled
	// and rounded to micros before it is folded, and kept monotonic as
	// InputTokensTotal is. A model LiteLLM has no price for adds nothing here
	// while its tokens still count above. Does not move LastActiveTime. Absent
	// while the served CRD predates it.
	// +optional
	SpendMicrosUSDTotal int64 `json:"spendMicrosUSDTotal,omitempty"`
	// StockoutReportsPostedTotal is the cumulative count of ComputeClass
	// stockout investigation reports the A2A gateway posted to a chat thread:
	// kubeagents_a2a_gateway_event_reports_total under trigger
	// event-watcher/ccc-stockout and status posted. Read every five minutes
	// and kept monotonic across pod, process and operator restarts the same
	// way as ToolExecutionsTotal; failed or unknown-outcome posts are not
	// counted. Moves LastActiveTime; does not move LastHumanActiveTime. Absent
	// while the served CRD predates it.
	// +optional
	StockoutReportsPostedTotal int64 `json:"stockoutReportsPostedTotal,omitempty"`
	// StockoutReportsStoredNoHomeTotal is the cumulative count of ComputeClass
	// stockout investigation reports the A2A gateway stored locally without
	// posting to chat (headless installs, threadless alerts submitted in local
	// mode, or thread deliveries whose platform had no home channel):
	// kubeagents_a2a_gateway_event_reports_total under trigger
	// event-watcher/ccc-stockout summed over status local and stored_no_home.
	// Read every five minutes and kept monotonic across restarts the same way
	// as ToolExecutionsTotal; failed or unknown-outcome posts are not counted.
	// Moves LastActiveTime; does not move LastHumanActiveTime. Absent while
	// the served CRD predates it.
	// +optional
	StockoutReportsStoredNoHomeTotal int64 `json:"stockoutReportsStoredNoHomeTotal,omitempty"`
	// RemediationsClosedUnmergedTotal is the forge's count now of this
	// install's proposals closed without a merge by a person or a bot:
	// kubeagents_vcs_proposals_closed_by under actor human plus actor bot. A
	// close the install made itself, the fleet audit tidying a stale
	// proposal, is not counted. A reading, not an accumulation, projected as
	// the latest poll's; the name keeps its Total for the readers that already
	// use it. A high share of this against RemediationsMergedTotal says the
	// agent's proposals are being rejected. Part of the details reading with
	// ProposalHumanTouches and ProposalsMergedUntouched: one poll that cannot
	// read the broker, or reads it without that reading, leaves the three
	// where they were, and a second in a row clears them to absent; a broker
	// still warming serves the outcomes reading without this one, and one
	// whose last sweep could not read the details keeps serving the details
	// it last read, for an hour. A 0 is a reading. Does not
	// move LastActiveTime: a close is not the agent at work.
	// +optional
	RemediationsClosedUnmergedTotal *int64 `json:"remediationsClosedUnmergedTotal,omitempty"`

	// ProposalHumanTouches is the forge's count now of the events people
	// made on this install's proposals: reviews, inline and conversation
	// comments, commits on the source branch and /agent addresses by any
	// account the forge does not mark as automation, summed over every
	// proposal (kubeagents_vcs_proposal_touches under actor human, summed over
	// kind). Part of the details reading, absent on the same terms as
	// RemediationsClosedUnmergedTotal. Moves neither LastActiveTime nor
	// LastHumanActiveTime.
	// +optional
	ProposalHumanTouches *int64 `json:"proposalHumanTouches,omitempty"`

	// ProposalsMergedUntouched is the forge's count now of this install's
	// merged proposals that carried no human touch of any kind:
	// kubeagents_vcs_proposal_touches_per_proposal under outcome merged and le
	// 0. Part of the details reading, absent on the same terms as
	// RemediationsClosedUnmergedTotal. Does not move LastActiveTime.
	// +optional
	ProposalsMergedUntouched *int64 `json:"proposalsMergedUntouched,omitempty"`

	// PeopleSeen7d is the A2A gateway's count now of the distinct people who
	// wrote on the chat platforms it serves within the last 7 days:
	// kubeagents_a2a_gateway_people_seen under window 7d, the largest reading
	// across gateway pods. A reading, not an accumulation: it falls as a
	// person's last message ages out of the window. A 0 is a reading. Absent
	// until the first reading, after two polls in a row without one, while a
	// chat platform the install enables is served through Hermes (Microsoft
	// Teams on the Hermes path: spec.integration.teams.backend: hermes, or the
	// operator's A2A_TEAMS_BACKEND=false with no backend named), and
	// while the served CRD
	// predates the field. Moves neither LastActiveTime nor
	// LastHumanActiveTime.
	// +optional
	PeopleSeen7d *int64 `json:"peopleSeen7d,omitempty"`

	// PeopleSeen30d is PeopleSeen7d over 30 days:
	// kubeagents_a2a_gateway_people_seen under window 30d, the largest reading
	// across gateway pods. A 0 is a reading. Absent on the same terms as
	// PeopleSeen7d. Moves neither LastActiveTime nor LastHumanActiveTime.
	// +optional
	PeopleSeen30d *int64 `json:"peopleSeen30d,omitempty"`

	// ProposalsFromChat is the agent pod's count now of the pull requests it
	// opened for work a person asked for on a chat platform, from its durable
	// proposals ledger: kubeagents_proposals_opened under origin chat, summed
	// over the platform label, on the chat plugin's listener. A count is taken
	// only for a proposal the agent verified with the forge and claimed, so
	// the nine origin fields usually sum to at most RemediationsProposedTotal.
	// A reading, not an accumulation: the ledger survives a restart and the
	// plugin reads it whole; a read that fails after the plugin's first success
	// keeps serving the last counts, and the poller reads a read age past two
	// poll intervals as no reading, so a stale count clears two polls after
	// that, about twenty minutes after the ledger stops answering. A 0 is a
	// reading. Absent until the first
	// reading, after two polls in a row without one, and while the served CRD
	// predates the field. Moves neither LastActiveTime nor
	// LastHumanActiveTime.
	// +optional
	ProposalsFromChat *int64 `json:"proposalsFromChat,omitempty"`

	// ProposalsFromConsole is ProposalsFromChat for work started from the web
	// console, the admin console's chat page, the A2A gateway's console
	// backend or the dashboard: kubeagents_proposals_opened under origin
	// console. A 0 is a reading. Absent on the same terms as
	// ProposalsFromChat. Moves neither LastActiveTime nor LastHumanActiveTime.
	// +optional
	ProposalsFromConsole *int64 `json:"proposalsFromConsole,omitempty"`

	// ProposalsFromApi is ProposalsFromChat for work a caller on an A2A door
	// started: kubeagents_proposals_opened under origin api. Conversation
	// turns on the gateway's own agent API port count under ProposalsFromOther
	// until that door writes a record. A 0 is a reading. Absent on the same
	// terms as ProposalsFromChat. Moves neither LastActiveTime nor
	// LastHumanActiveTime.
	// +optional
	ProposalsFromApi *int64 `json:"proposalsFromApi,omitempty"`

	// ProposalsFromEvent is ProposalsFromChat for the event watcher's triage
	// of a cluster event: kubeagents_proposals_opened under origin event. A 0
	// is a reading. Absent on the same terms as ProposalsFromChat. Moves
	// neither LastActiveTime nor LastHumanActiveTime.
	// +optional
	ProposalsFromEvent *int64 `json:"proposalsFromEvent,omitempty"`

	// ProposalsFromDrift is ProposalsFromChat for the drift detector's work:
	// kubeagents_proposals_opened under origin drift. A 0 is a reading. Absent
	// on the same terms as ProposalsFromChat. Moves neither LastActiveTime nor
	// LastHumanActiveTime.
	// +optional
	ProposalsFromDrift *int64 `json:"proposalsFromDrift,omitempty"`

	// ProposalsFromAudit is ProposalsFromChat for a scheduled fleet audit:
	// kubeagents_proposals_opened under origin audit. A 0 is a reading. Absent
	// on the same terms as ProposalsFromChat. Moves neither LastActiveTime nor
	// LastHumanActiveTime.
	// +optional
	ProposalsFromAudit *int64 `json:"proposalsFromAudit,omitempty"`

	// ProposalsFromScheduled is ProposalsFromChat for any other scheduled job
	// the image ships: kubeagents_proposals_opened under origin scheduled. A 0
	// is a reading. Absent on the same terms as ProposalsFromChat. Moves
	// neither LastActiveTime nor LastHumanActiveTime.
	// +optional
	ProposalsFromScheduled *int64 `json:"proposalsFromScheduled,omitempty"`

	// ProposalsFromIssue is ProposalsFromChat for a claimed GitHub issue:
	// kubeagents_proposals_opened under origin issue. A 0 is a reading. Absent
	// on the same terms as ProposalsFromChat. Moves neither LastActiveTime nor
	// LastHumanActiveTime.
	// +optional
	ProposalsFromIssue *int64 `json:"proposalsFromIssue,omitempty"`

	// ProposalsFromOther is ProposalsFromChat for work whose origin none of
	// the other eight resolves: kubeagents_proposals_opened under origin
	// other. A 0 is a reading. Absent on the same terms as ProposalsFromChat.
	// Moves neither LastActiveTime nor LastHumanActiveTime.
	// +optional
	ProposalsFromOther *int64 `json:"proposalsFromOther,omitempty"`

	// StockoutProposalsAuthored is the forge's count now of Stockout
	// Investigator proposals (platform-agent/remediate-stockout-* source
	// branches; scheduled stockout-prevention fleet-audit branches are not
	// included) this install authored in its managed repositories across open,
	// merged and closed: kubeagents_vcs_stockout_proposals summed over state.
	// Part of the stockout proposals reading, served by the broker alongside
	// the details reading: absent while the details reading is warming or
	// stale (older than an hour), against a broker that does not export the
	// series, after two polls in a row without a reading, and while the served
	// CRD predates the field. A 0 is a reading. Moves neither LastActiveTime
	// nor LastHumanActiveTime.
	// +optional
	StockoutProposalsAuthored *int64 `json:"stockoutProposalsAuthored,omitempty"`

	// StockoutProposalsOpen is the forge's count now of this install's
	// Stockout Investigator proposals that are open:
	// kubeagents_vcs_stockout_proposals under state open. Part of the stockout
	// proposals reading, absent on the same terms as
	// StockoutProposalsAuthored. Moves neither LastActiveTime nor
	// LastHumanActiveTime.
	// +optional
	StockoutProposalsOpen *int64 `json:"stockoutProposalsOpen,omitempty"`

	// StockoutProposalsMerged is the forge's count now of this install's
	// Stockout Investigator proposals that are merged:
	// kubeagents_vcs_stockout_proposals under state merged. Part of the
	// stockout proposals reading, absent on the same terms as
	// StockoutProposalsAuthored. Moves neither LastActiveTime nor
	// LastHumanActiveTime.
	// +optional
	StockoutProposalsMerged *int64 `json:"stockoutProposalsMerged,omitempty"`

	// StockoutProposalsClosed is the forge's count now of this install's
	// Stockout Investigator proposals closed without a merge as the forge
	// reports (every closer included, so StockoutProposalsAuthored equals
	// open plus merged plus closed, unlike RemediationsClosedUnmergedTotal
	// which excludes install-closed proposals):
	// kubeagents_vcs_stockout_proposals under state closed. Part of the
	// stockout proposals reading, absent on the same terms as
	// StockoutProposalsAuthored. Moves neither LastActiveTime nor
	// LastHumanActiveTime.
	// +optional
	StockoutProposalsClosed *int64 `json:"stockoutProposalsClosed,omitempty"`

	// ClustersRegistered is the number of clusters the event watcher has
	// built a client for: the management cluster and the Cluster Agent
	// profiles the GKE API would describe, the management cluster counted
	// once even where a profile also covers it. Read every five minutes as
	// the number of k8s_event_watcher_cluster_up series the watcher exports,
	// the largest reading across gateway replicas. The watcher re-reads its
	// profiles directory every minute, so a cluster that joins is counted
	// within about two minutes and one whose profile is removed drops out on
	// the next read; a restart rebuilds the count from the directory as it
	// stands. A gauge, not a counter: it falls on a removal or after such a
	// restart. Absent when the operator has no
	// current reading: before the first poll, while the event watcher is
	// disabled, or after two polls in a row without a current fleet
	// reading. That includes a listener failure, a pod not running, an
	// unreachable gateway, or a restarting watcher still building its
	// initial watch set (k8s_event_watcher_watch_set_ready below 1). Check
	// the CR's events, the gateway pod's state, and the watcher's logs or
	// k8s_event_watcher_watch_set_ready metric to see which applies; a
	// startup hold writes no CR event. A 0 is a reading once k8s_event_watcher_watch_set_ready reaches 1, or from
	// an older watcher without that gauge: the watcher answered with no
	// cluster series.
	// +optional
	ClustersRegistered *int64 `json:"clustersRegistered,omitempty"`

	// ClustersMonitored is how many of ClustersRegistered are delivering
	// events: the k8s_event_watcher_cluster_up series at 1, whose informer
	// has completed its initial list. The difference from ClustersRegistered
	// is the number of clusters silently unwatched, a stuck informer, a 403
	// on the events list, or a stopped one. Once the watch set is ready
	// (k8s_event_watcher_watch_set_ready at 1), a 0 is a reading and normal
	// until informers finish their initial list, so read a drop alongside
	// the pod's age. Absent on the same terms as ClustersRegistered: one poll
	// without a current fleet reading leaves both where they were, and two
	// in a row clear both because the operator has no current reading.
	// +optional
	ClustersMonitored *int64 `json:"clustersMonitored,omitempty"`

	// FleetNodes is the total node count across watched clusters from the event
	// watcher's latest fleet-shape probe (k8s_event_watcher_fleet_nodes).
	// Absent until the first probe counts at least one cluster and while the
	// watcher is off. One poll without a counted probe leaves the field where
	// it was; two in a row clear it, as does a watcher that reports no
	// registered cluster.
	// +optional
	FleetNodes *int64 `json:"fleetNodes,omitempty"`

	// FleetNodePools is the total node pool count across watched clusters from the
	// event watcher's latest fleet-shape probe (k8s_event_watcher_fleet_node_pools).
	// Absent and cleared on FleetNodes' terms, and absent while the watcher
	// that runs does not export that series.
	// +optional
	FleetNodePools *int64 `json:"fleetNodePools,omitempty"`

	// FleetControllers is the total count of Deployments, StatefulSets, DaemonSets
	// and CronJobs across watched clusters from the event watcher's latest
	// fleet-shape probe (k8s_event_watcher_fleet_controllers). Absent and
	// cleared on FleetNodes' terms.
	// +optional
	FleetControllers *int64 `json:"fleetControllers,omitempty"`

	// FleetPods is the total pod count across watched clusters from the event
	// watcher's latest fleet-shape probe (k8s_event_watcher_fleet_pods). Absent
	// and cleared on FleetNodes' terms.
	// +optional
	FleetPods *int64 `json:"fleetPods,omitempty"`

	// FleetMaxClusterPods is the pod count of the largest single watched cluster
	// from the event watcher's latest fleet-shape probe
	// (k8s_event_watcher_fleet_max_cluster_pods). Absent and cleared on
	// FleetNodes' terms.
	// +optional
	FleetMaxClusterPods *int64 `json:"fleetMaxClusterPods,omitempty"`

	// PRsScannedForMemoryTotal is the cumulative count of pull requests fetched
	// from a forge for decision-memory scanning (such as historical bootstrap
	// harvests). Read every five minutes from the credential broker's
	// kubeagents_decision_memory_prs_scanned_total counter and kept monotonic
	// across pod, process and operator restarts, like ToolExecutionsTotal.
	// Does not move LastActiveTime or LastHumanActiveTime. Absent while the
	// served CRD predates it.
	// +optional
	PRsScannedForMemoryTotal int64 `json:"prsScannedForMemoryTotal,omitempty"`

	// RepositoriesCount is the number of distinct configured repositories in
	// spec.integration.repositories (or 1 when the deprecated
	// spec.integration.github.gitRepo field names a repository, 0 when none are
	// configured). Resolved on every reconcile with zero network calls and
	// written by the Ready status update when it changes. A 0 is a reading.
	// Absent while the served CRD predates it.
	// +optional
	RepositoriesCount *int64 `json:"repositoriesCount,omitempty"`

	// SizingTier mirrors status.effectiveSizingTier ("small", "medium", or
	// "fleet") inside status.usage so telemetry readers that inspect
	// status.usage see the active resolved sizing tier alongside fleet and
	// repository scale. Empty before the first reconcile pass that resolves
	// sizing, and absent while the served CRD predates it.
	// +optional
	SizingTier string `json:"sizingTier,omitempty"`

	// SizingCappedByQuota reports whether the SizingCappedByQuota condition is
	// currently True on this PlatformAgent, mirrored beside SizingTier for
	// status.usage readers. Absent before sizing is resolved and while the
	// served CRD predates it.
	// +optional
	SizingCappedByQuota *bool `json:"sizingCappedByQuota,omitempty"`

	// ActiveInterfaces lists the communication channels the spec enables, sorted:
	// "dashboard" unless spec.harness.hermes.dashboardEnabled is false, and
	// "googlechat", "slack" and "teams" for each spec.integration entry whose
	// enabled is true. Resolved on every reconcile and written by the Ready
	// status update when it changes; a pass that parks the CR Degraded leaves
	// the previous value, so read it alongside the Ready condition, as
	// networkPolicy.generated is read. Absent while the served CRD predates it.
	// +listType=set
	// +optional
	ActiveInterfaces []string `json:"activeInterfaces,omitempty"`

	// LastActiveTime is the time of the last poll in which a counter above
	// moved: a brokered command ran or was refused, a proposal was opened, a
	// chat message reached the gateway, or an event was accepted for triage;
	// BrokerFailuresTotal, PRsScannedForMemoryTotal, ChatTurnsErroredTotal, BackgroundTasksGaveUpTotal,
	// NegativeFeedbackTotal, PositiveFeedbackTotal, the two autonomous
	// feedback totals and the three inference totals (InputTokensTotal,
	// OutputTokensTotal, SpendMicrosUSDTotal) alone leave it where it was,
	// and none of the readings or TopTools move it.
	// Scheduled maintenance jobs that run brokered commands move it too --
	// the Controller Stall Watch cron runs some every 30 minutes by default
	// -- so it marks agent activity of any origin, not human or operator use
	// alone; LastHumanActiveTime is the one that does. Advances at most once
	// per five minutes.
	// +optional
	LastActiveTime *metav1.Time `json:"lastActiveTime,omitempty"`

	// LastHumanActiveTime is the time of the last poll in which the one
	// counter only a person moves advanced: ChatMessagesInboundTotal, a chat
	// message that reached the gateway, counted before the sender allowlist,
	// so an unlisted sender is still a person. Nothing else moves it. Brokered
	// commands and accepted events come from the stall-watch cron and the
	// event watcher on their own, and proposals from the fleet audits, which
	// open them with nobody asking; those move LastActiveTime and leave this
	// alone, as the proposal readings leave both alone, so an install nobody has
	// talked to in a month shows it. Absent until a person has sent a message
	// since the operator that writes it started. Advances at most once per
	// five minutes.
	// +optional
	LastHumanActiveTime *metav1.Time `json:"lastHumanActiveTime,omitempty"`

	// TopTools is the credential broker's five most-invoked tool and
	// subcommand pairs since its pod last started, as its
	// kubeagents_tool_invocations_total stands now: a reading, not an
	// accumulation, summed across the running broker pods and projected as
	// the latest poll's, so a broker restart starts it over. Sorted by total
	// descending, then tool and subcommand ascending; at most five rows.
	// Every word is from a closed vocabulary mirrored from the broker's own
	// (an unlisted subcommand reads other; an unlisted tool or status is not
	// counted), so the field stays static enums and integers. Read every five
	// minutes; one poll that cannot read the broker leaves the rows where they
	// were, and a second in a row clears them to absent, as the proposal
	// readings are cleared. Absent while the served CRD predates it. Moves
	// neither LastActiveTime nor LastHumanActiveTime. scripts/feedback-summary.sh
	// and the chat gateway's "/feedback summary" print it as the
	// "tools (top 5, since broker start)" block.
	// +kubebuilder:validation:MaxItems=5
	// +listType=atomic
	// +optional
	TopTools []ToolUsageSummary `json:"topTools,omitempty"`
}

// ToolUsageSummary is one row of AgentUsageStatus.TopTools: a tool and
// subcommand pair the credential broker ran, with its invocations by outcome.
// Static enums and integers only.
type ToolUsageSummary struct {
	// Tool is the executable the broker ran, from its closed vocabulary; other
	// is an executable it refused to run.
	// +kubebuilder:validation:Enum=kubectl;gcloud;git;gh;feedback;other
	Tool string `json:"tool"`
	// Subcommand is the tool's first bare word, from the broker's closed
	// vocabulary for the tool; none for a bare tool, other for a word outside
	// the vocabulary.
	Subcommand string `json:"subcommand"`
	// Total is every invocation of the pair: the five outcomes summed.
	// +kubebuilder:validation:Minimum=0
	Total int64 `json:"total"`
	// Success is the commands that ran and exited 0.
	// +kubebuilder:validation:Minimum=0
	// +optional
	Success int64 `json:"success,omitempty"`
	// Error is the commands that ran and failed, or that the broker rejected
	// or failed on before running.
	// +kubebuilder:validation:Minimum=0
	// +optional
	Error int64 `json:"error,omitempty"`
	// Blocked is the commands the broker's policy refused.
	// +kubebuilder:validation:Minimum=0
	// +optional
	Blocked int64 `json:"blocked,omitempty"`
	// Busy is the commands the broker had no slot or memory budget for.
	// +kubebuilder:validation:Minimum=0
	// +optional
	Busy int64 `json:"busy,omitempty"`
	// Abandoned is the commands whose caller hung up while they were queued
	// or running.
	// +kubebuilder:validation:Minimum=0
	// +optional
	Abandoned int64 `json:"abandoned,omitempty"`
}

const (
	// MaxGitHubOrgLength defines the maximum character length for GitHub org/user names.
	MaxGitHubOrgLength = 39
	// MaxGitRepoURLLength defines the maximum character length for Git repository URLs.
	MaxGitRepoURLLength = 2048
	// NoRepositorySentinel is a value meaning "no GitOps repository", as
	// distinct from an unset field. Nothing in this repository writes it —
	// hack/ci-deploy.sh opts out with an empty string — but the validators have
	// accepted it since before the git spec existed, so hand-written CRs and
	// values files in the wild may carry it. It has to keep round-tripping as a
	// valid, empty declaration rather than becoming an error.
	NoRepositorySentinel = "None"
)

// githubOrgRegex validates GitHub organization or username format
// (alphanumeric and hyphens, not starting or ending with hyphen, max 39 chars).
var githubOrgRegex = regexp.MustCompile(`^[a-zA-Z0-9]([a-zA-Z0-9-]{0,37}[a-zA-Z0-9])?$`)

// CleanRepoSlug cleans up git URLs, HTTPS/SSH endpoints, or bare shorthands into "owner/repo" format.
//
// Deprecated: GitHub-bound. Resolve through the declared provider —
// ResolvedRepository.Resolve — for anything that has one.
func CleanRepoSlug(rawURL string) (string, error) {
	return CleanRepoSlugWithOrg(rawURL, "")
}

// CleanRepoSlugWithOrg cleans up git URLs, HTTPS/SSH endpoints, or bare shorthands into "owner/repo" format,
// using the provided org if a bare repository name (without a slash) is given.
//
// It parses the host first and holds the owner to GitHub's grammar, so a
// single-slash value whose first segment is another forge's host —
// `gitlab.com/project` — is refused rather than read as owner `gitlab.com`. See
// repo_ref.go's header.
//
// Deprecated: GitHub-bound, and kept for the minter policy sync, which reads
// the state ConfigMap's GitHub entries with no declaration to dispatch on. Use
// ResolvedRepository.Resolve.
func CleanRepoSlugWithOrg(rawURL, org string) (string, error) {
	ref, err := resolveGitHub(rawURL, org)
	if err != nil {
		return "", err
	}
	return ref.Path, nil
}

// GitHubRepoSlugOnHost reads a GitHub repository entry into "owner/repo" on
// the install's GitHub host: github.com, or a GitHub Enterprise Server host. A
// bare name is qualified by org. An entry that names another host is refused,
// never moved onto host. It is what the minter policy sync reads the state
// ConfigMap's GitHub entries with: the minter mints for the one GitHub host.
func GitHubRepoSlugOnHost(rawURL, org, host string) (string, error) {
	if trimmed := strings.TrimSpace(rawURL); trimmed == "" || trimmed == NoRepositorySentinel {
		return "", fmt.Errorf("empty repository")
	}
	provider, err := LookupGitProvider(GitProviderGitHub)
	if err != nil {
		return "", err
	}
	if provider.Hosts[lowerASCII(strings.TrimSpace(host))] {
		host = ""
	}
	ref, err := provider.Resolve(host, rawURL, org)
	if err != nil {
		return "", err
	}
	return ref.Path, nil
}

// CleanRepoURLWithOrg cleans up git URLs, SSH endpoints, or shorthands into a full HTTPS URL format (e.g. "https://github.com/owner/repo").
//
// Deprecated: GitHub-bound. Use ResolvedRepository.Resolve, whose RepoRef.URL is the
// same rendering against the declared provider's host.
func CleanRepoURLWithOrg(rawURL, org string) (string, error) {
	ref, err := resolveGitHub(rawURL, org)
	if err != nil {
		return "", err
	}
	return ref.URL(), nil
}

// resolveGitHub is the GitHub-bound path the three deprecated helpers share.
func resolveGitHub(rawURL, org string) (RepoRef, error) {
	if trimmed := strings.TrimSpace(rawURL); trimmed == "" || trimmed == NoRepositorySentinel {
		return RepoRef{}, fmt.Errorf("empty repository")
	}
	provider, err := LookupGitProvider(GitProviderGitHub)
	if err != nil {
		return RepoRef{}, err
	}
	return provider.Resolve("", rawURL, org)
}

// validateDeclaredValue applies the checks every declared forge string owes
// before any provider sees it: a length bound, and no whitespace or non-graphic
// runes. The second is the injection guard (PI-004) — these values reach a
// SETTINGS file, a shell, and a ConfigMap, so a newline in one is not a format
// error but a way to write a second line.
func validateDeclaredValue(field, value string, maxLength int) error {
	trimmed := strings.TrimSpace(value)
	if trimmed == "" {
		return nil
	}
	if utf8.RuneCountInString(trimmed) > maxLength {
		return fmt.Errorf("git %s exceeds maximum length of %d characters", field, maxLength)
	}
	for _, r := range trimmed {
		if unicode.IsSpace(r) || !unicode.IsGraphic(r) {
			return fmt.Errorf("git %s contains whitespace or non-graphic characters", field)
		}
	}
	return nil
}

// ValidateGitRepoURL verifies that a Git repository URL or shorthand is structurally valid,
// contains no whitespace or non-graphic character injections, and targets github.com.
//
// Deprecated: GitHub-bound. Use IntegrationSpec.ValidateGit, which dispatches on
// the declared provider.
func ValidateGitRepoURL(gitRepo string) error {
	return ValidateGitRepoURLWithOrg(gitRepo, "")
}

// ValidateGitRepoURLWithOrg verifies that a Git repository URL or shorthand (with optional org context)
// is structurally valid, contains no whitespace or non-graphic character injections, and targets github.com.
//
// Deprecated: GitHub-bound. Use IntegrationSpec.ValidateGit.
func ValidateGitRepoURLWithOrg(gitRepo, org string) error {
	trimmed := strings.TrimSpace(gitRepo)
	if trimmed == "" || trimmed == NoRepositorySentinel {
		return nil
	}
	if err := validateDeclaredValue("repo URL", trimmed, MaxGitRepoURLLength); err != nil {
		return err
	}
	if _, err := CleanRepoSlugWithOrg(trimmed, org); err != nil {
		return fmt.Errorf("invalid git repository format %q: expected owner/repo or valid git URL: %w", trimmed, err)
	}
	return nil
}

// ValidateGitHubOrg verifies that a GitHub Org string is a valid organization or user name
// and contains no control characters, slashes, or newline injections (PI-004).
//
// Deprecated: GitHub-bound. Use IntegrationSpec.ValidateGit, which applies the
// declared provider's namespace grammar instead of GitHub's to every forge.
func ValidateGitHubOrg(org string) error {
	trimmed := strings.TrimSpace(org)
	if trimmed == "" {
		return nil
	}
	if err := validateDeclaredValue("org", trimmed, MaxGitHubOrgLength); err != nil {
		return err
	}
	provider, err := LookupGitProvider(GitProviderGitHub)
	if err != nil {
		return err
	}
	if err := provider.ValidateNamespace(trimmed); err != nil {
		return fmt.Errorf("%w: must contain only alphanumeric characters and hyphens, and cannot begin or end with a hyphen", err)
	}
	return nil
}

// ManagedRepoEntry represents a single managed repository in the gitops-state ConfigMap.
type ManagedRepoEntry struct {
	// Type is the forge the repository lives on — the declared provider, not a
	// constant. It is the discriminator the agent dispatches on; see
	// docs/designs/version-control-support.md §6.
	Type string `json:"type"`
	URL  string `json:"url"`
}

// SessionWorkerSpec configures the session pods the A2A gateway spawns.
type SessionWorkerSpec struct {
	// Type is the harness the session worker image runs. Absent is
	// core-agent, the harness the worker image carries. The operator passes
	// it to the gateway as A2A_SESSION_HARNESS, only when it is set, and the
	// gateway passes it to each session pod as A2A_HARNESS, which the worker
	// adapter's harness selector reads. It is pod configuration only: no
	// route, bus subject or permission depends on it. claude-code is still
	// accepted so an existing install validates, but the worker image no
	// longer carries it.
	// +kubebuilder:validation:Enum=core-agent;claude-code
	// +optional
	Type string `json:"type,omitempty"`
}

// HermesCronStatus is the agent image's Hermes cron, as the operator last saw it.
type HermesCronStatus struct {
	// LastImage is the platform agent image the operator last rendered for
	// this agent while that image carried Hermes cron. The release that removes Hermes cron holds the agent on it
	// while jobs still run there.
	// +optional
	LastImage string `json:"lastImage,omitempty"`

	// OffSinceGeneration is the generation at which spec.schedules.hermesCron
	// Disabled took effect, cleared when it is Enabled or removed.
	// +optional
	OffSinceGeneration int64 `json:"offSinceGeneration,omitempty"`

	// Yielded is how many Hermes cron jobs yield: to a built-in AgentSchedule,
	// or a person's migrated job to the AgentSchedule the import made for it.
	// +optional
	Yielded int32 `json:"yielded,omitempty"`

	// Remaining is how many Hermes cron jobs still run on Hermes cron for this
	// agent: the larger of the agent's own count (its running and paused jobs,
	// a person's included) and the operator's (roster jobs not yielded, and
	// migrated jobs that keep running on Hermes cron). While
	// the agent's count isn't read (the switch isn't in effect, or no Ready
	// pod answers) it is the operator's count, a lower bound; unset when that is
	// zero too, which the release that removes Hermes cron reads as not safe to
	// remove.
	// +optional
	Remaining *int32 `json:"remaining,omitempty"`

	// SuspendedMigrated is how many migrated AgentSchedules, among those the
	// provenance policy lets the operator trust, wait for adoption because
	// their Hermes time zone isn't UTC: they don't fire, so their jobs keep
	// running on Hermes cron.
	// Written while spec.schedules.hermesCron is Disabled; the HermesCron
	// condition names them.
	// +optional
	SuspendedMigrated int32 `json:"suspendedMigrated,omitempty"`
}

// TierIdentityStatus is the per-tier identity switch's observed state.
type TierIdentityStatus struct {
	// ActivatedGeneration is the generation at which the switch took effect:
	// set the first time TierIdentityReady is True with tierIdentity Enabled,
	// and cleared when it is Disabled or removed. While set, in a release that
	// carries every piece tier identity needs, the components run with it on.
	// +optional
	ActivatedGeneration int64 `json:"activatedGeneration,omitempty"`

	// BrokerServiceAccountUniqueID is the numeric unique ID of the broker's
	// Google service account, as the broker reports it. Target-cluster
	// bindings name the account by this ID.
	// +optional
	BrokerServiceAccountUniqueID string `json:"brokerServiceAccountUniqueID,omitempty"`

	// LastProbeTime is when the broker last ran its tier-identity probe, as
	// it reports it.
	// +optional
	LastProbeTime *metav1.Time `json:"lastProbeTime,omitempty"`
}
