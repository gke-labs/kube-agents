package controller

import (
	"slices"
	"strings"

	corev1 "k8s.io/api/core/v1"
	"k8s.io/utils/ptr"

	agentv1alpha1 "github.com/gke-labs/kube-agents/k8s-operator/api/v1alpha1"
)

// The watchers' own trigger principal (spec.harness.tuning.triage.watcherSubmit).
//
// The k8s-event-watcher and the drift-detector run in the gateway pod's
// agent-api-auth container. With the switch on they submit their triage runs
// to the A2A gateway's trigger ingress themselves, as the bus principal
// triage-watchers, rather than asking the agent to start them. The principal
// is keyed in the auth callout on (the gateway pod's ServiceAccount, the
// agent-api-auth bus audience): the pod's primary bus-audience token is the
// agent container's and resolves to `agent`, and a token for this audience is
// projected into agent-api-auth alone, so it resolves to triage-watchers and
// nothing else in the pod holds it. Same pod, same UID, no shared process
// namespace: the separation is what is mounted where, which the tests beside
// this file hold.
//
// The same switch renders the alert path's principal, alert-webhook, which is
// apart from this one (platformagent_alert_webhook_principal.go). What the
// two share is here: the subjects nats.conf carries between APP and TRUSTED
// and denies to web (triageSwitchSubmitSubjects, triageSwitchReplySubjects),
// and the callout's list of extra audiences (triageWatchersCalloutEnv).
//
// Off, nothing here renders, and the install renders as before.
const (
	// a2aTriageWatchersUser is the principal's NATS user.
	a2aTriageWatchersUser = "triage-watchers"

	// The two trigger sources the principal holds, one per watcher, and the
	// event kinds each submits (docs/designs/scheduling-on-profiles.md).
	triageEventWatcherSource          = "event-watcher"
	triageDriftDetectorSource         = "drift-detector"
	triageEventWatcherKind            = "k8s-event"
	triageEventWatcherCCCStockoutKind = "ccc-stockout"
	triageDriftDetectorKind           = "gitops-drift"

	// triageWatchersBusTokenAudience is the audience the principal's token
	// is minted for: reserved in the API package, so a CR volume projecting
	// it is refused and stripped (BusCredentialRoutes).
	triageWatchersBusTokenAudience = agentv1alpha1.A2AAgentAPIAuthBusTokenAudience
	// triageWatchersBusTokenVolume and triageWatchersBusTokenMountPath carry
	// the token into agent-api-auth. The name is a gateway single-container
	// volume (gatewaySingleContainerVolumeNames): refused and stripped on
	// every CR mount surface.
	triageWatchersBusTokenVolume    = "a2a-bus-agent-api-auth-token"            // #nosec G101 -- Volume name, not a credential
	triageWatchersBusTokenMountPath = "/var/run/secrets/a2a-bus-agent-api-auth" // #nosec G101 -- Mount path, not a credential

	// triageSubmitEnvVar tells the watchers to submit their triage runs
	// themselves. The token they present is at a2aBusTokenFileEnv, the
	// variable every bus client in this repository reads its token path
	// from; agent-api-auth carries no other bus client.
	triageSubmitEnvVar = "TRIAGE_SUBMIT"

	// a2aCalloutExtraAudiencesEnvVar is the callout's list of token audiences
	// beside A2A_TOKEN_AUDIENCE that key identity map entries of their own
	// (a2a/cmd/authcallout, envExtraAudiences).
	a2aCalloutExtraAudiencesEnvVar = "A2A_TOKEN_EXTRA_AUDIENCES"
	// a2aCalloutExtraAudiencesSeparator joins that list. The callout splits
	// it on a bare comma and trims nothing (parseExtraAudiences), and it
	// refuses a padded item, so no space goes beside the comma.
	a2aCalloutExtraAudiencesSeparator = ","

	// a2aTriggerEventKindsEnvVar and a2aTriggerThreadSourcesEnvVar are the
	// gateway's trigger ingress lists (a2a/gateway/config.go), comma
	// separated: the event kinds it admits, and the sources a thread
	// delivery is taken from.
	a2aTriggerEventKindsEnvVar    = "A2A_TRIGGER_EVENT_KINDS"
	a2aTriggerThreadSourcesEnvVar = "A2A_TRIGGER_THREAD_SOURCES"
	a2aTriggerListSeparator       = ","
)

// triageWatcherSubmitEnabled is whether spec.harness.tuning.triage.watcherSubmit
// is true. Nothing else gates it: every install runs the A2A bus, the callout
// and the gateway (mode_migration.go), so the trigger ingress the watchers
// submit to is always there.
func triageWatcherSubmitEnabled(agent *agentv1alpha1.PlatformAgent) bool {
	h := agent.Spec.Harness
	return h != nil && h.Tuning != nil && h.Tuning.Triage != nil &&
		h.Tuning.Triage.WatcherSubmit != nil && *h.Tuning.Triage.WatcherSubmit
}

// triageWatcherSources are the principal's trigger sources, in render order.
var triageWatcherSources = []string{triageEventWatcherSource, triageDriftDetectorSource}

// triageWatchersSubmitSubjects are the principal's submit subjects, one per
// source, and triageWatchersReplySubjects the reply namespaces it reads, in
// the same order. The identity's grants are spelled from these two lists.
func triageWatchersSubmitSubjects() []string {
	out := make([]string, 0, len(triageWatcherSources))
	for _, src := range triageWatcherSources {
		out = append(out, "a2a.trigger."+src+".submit")
	}
	return out
}

func triageWatchersReplySubjects() []string {
	out := make([]string, 0, len(triageWatcherSources))
	for _, src := range triageWatcherSources {
		out = append(out, "a2a.trigger.reply."+src+".>")
	}
	return out
}

// triageSwitchSubmitSubjects are the submit subjects the switch's two
// principals publish in APP, triage-watchers' and then alert-webhook's, and
// triageSwitchReplySubjects the reply namespaces they read, in the same
// order. The nats.conf exports and imports that carry them between APP and
// TRUSTED and the web user's deny are spelled from these two lists; each
// principal's grants are spelled from its own subjects alone.
func triageSwitchSubmitSubjects() []string {
	return append(triageWatchersSubmitSubjects(), alertWebhookSubmitSubject)
}

func triageSwitchReplySubjects() []string {
	return append(triageWatchersReplySubjects(), alertWebhookReplySubject)
}

// triageWatchersIdentity is the principal: submit on each source, and read
// the gateway's answers in each source's reply namespace. Nothing else: no
// .status or .stop, no chat.notify, no KV, no JetStream. No _INBOX grant
// either: a submission names its reply subject in the trigger reply
// namespace (lib.TriggerReplySubject), so the watchers wait on no reply in
// an inbox, the operator's schedule submitter's pattern.
func triageWatchersIdentity(agent *agentv1alpha1.PlatformAgent, ns string) a2aIdentity {
	return a2aIdentity{
		user: a2aTriageWatchersUser,
		// APP, the runtime account: the gateway serves the trigger ingress
		// in TRUSTED, and nats.conf carries these submit subjects from APP
		// to TRUSTED and these reply namespaces back, each by name, with
		// the switch on (triageWatchersAppExportLines and the three beside it
		// in platformagent_a2a_manifests.go, which carry alert-webhook's
		// too). The grants below, not the account, are what bound it.
		account: a2aAccountApp,
		auth:    a2aAuthCallout,
		// The gateway pod's ServiceAccount, as agentIdentity's, under the
		// audience only agent-api-auth mounts.
		serviceAccount: a2aServiceAccountName(ns, gatewayServiceAccountName(agent)),
		audience:       triageWatchersBusTokenAudience,
		comment: "the gateway pod's agent-api-auth container (the event watcher and the\n" +
			"drift detector), by the token for its own audience. Submits triage runs on\n" +
			"its two trigger sources and reads the answers. Nothing else.",
		publish:   triageWatchersSubmitSubjects(),
		subscribe: triageWatchersReplySubjects(),
	}
}

// withTriageWatchersBrowserDeny keeps the web user, the one other APP
// principal whose grants reach a2a.trigger (its subscribe is a2a.>), off the
// submissions and answers of the switch's two principals once they are
// published in APP: with the switch off they are not, and web renders as
// before. Its password is handed to a browser (webIdentity).
func withTriageWatchersBrowserDeny(agent *agentv1alpha1.PlatformAgent, id a2aIdentity) a2aIdentity {
	if !triageWatcherSubmitEnabled(agent) {
		return id
	}
	id.denySubscribe = append(slices.Clone(id.denySubscribe), triageSwitchSubmitSubjects()...)
	id.denySubscribe = append(id.denySubscribe, triageSwitchReplySubjects()...)
	return id
}

// triageWatchersGatewayEnv is the A2A gateway's trigger ingress lists with the
// switch on, and nothing with it off. The operator renders neither list
// otherwise, so there is nothing to merge with. Both lists are the two
// watchers': neither names the alert-webhook source.
func triageWatchersGatewayEnv(agent *agentv1alpha1.PlatformAgent) []corev1.EnvVar {
	if !triageWatcherSubmitEnabled(agent) {
		return nil
	}
	kinds := []string{
		triageEventWatcherSource + "/" + triageEventWatcherKind,
		triageEventWatcherSource + "/" + triageEventWatcherCCCStockoutKind,
		triageDriftDetectorSource + "/" + triageDriftDetectorKind,
	}
	return []corev1.EnvVar{
		{Name: a2aTriggerEventKindsEnvVar, Value: strings.Join(kinds, a2aTriggerListSeparator)},
		{Name: a2aTriggerThreadSourcesEnvVar, Value: strings.Join(triageWatcherSources, a2aTriggerListSeparator)},
	}
}

// triageWatchersCalloutEnv has the callout accept the agent-api-auth audience
// and the alert-webhook audience with the switch on, and is nothing with it
// off. Both values are constants of the API package that name the bus: the
// callout cannot tell an audience of the API server's own from another
// (authcallout.NewTokenValidator), so no value of this list comes from the
// CR.
func triageWatchersCalloutEnv(agent *agentv1alpha1.PlatformAgent) []corev1.EnvVar {
	if !triageWatcherSubmitEnabled(agent) {
		return nil
	}
	audiences := []string{triageWatchersBusTokenAudience, alertWebhookBusTokenAudience}
	return []corev1.EnvVar{{Name: a2aCalloutExtraAudiencesEnvVar, Value: strings.Join(audiences, a2aCalloutExtraAudiencesSeparator)}}
}

// buildTriageWatchersBusTokenVolume projects the principal's token. Mounted
// into agent-api-auth only (triageWatchersAgentAPIAuthMounts).
func buildTriageWatchersBusTokenVolume() corev1.Volume {
	return corev1.Volume{
		Name: triageWatchersBusTokenVolume,
		VolumeSource: corev1.VolumeSource{Projected: &corev1.ProjectedVolumeSource{
			DefaultMode: ptr.To(int32(0400)),
			Sources: []corev1.VolumeProjection{{ServiceAccountToken: &corev1.ServiceAccountTokenProjection{
				Audience: triageWatchersBusTokenAudience, ExpirationSeconds: ptr.To(int64(a2aBusTokenExpirySec)), Path: a2aBusTokenFile,
			}}},
		}},
	}
}

// triageWatchersAgentAPIAuthMounts is the token and the bus CA, for
// agent-api-auth with the switch on.
func triageWatchersAgentAPIAuthMounts(agent *agentv1alpha1.PlatformAgent) []corev1.VolumeMount {
	if !triageWatcherSubmitEnabled(agent) {
		return nil
	}
	return []corev1.VolumeMount{
		{Name: triageWatchersBusTokenVolume, MountPath: triageWatchersBusTokenMountPath, ReadOnly: true},
		a2aNATSCABundleMount(),
	}
}

// triageWatchersAgentAPIAuthEnv is the switch, the bus, its CA and the token
// path, for agent-api-auth with the switch on. NATS_URL, NATS_CA_FILE and
// A2A_BUS_TOKEN_FILE are reserved from the CR (SensitiveEnvVars and
// mergeCredentialProxyEnv), and so is TRIAGE_SUBMIT, so nothing in
// spec.deployment.env sits beside these.
func triageWatchersAgentAPIAuthEnv(agent *agentv1alpha1.PlatformAgent) []corev1.EnvVar {
	if !triageWatcherSubmitEnabled(agent) {
		return nil
	}
	return []corev1.EnvVar{
		{Name: triageSubmitEnvVar, Value: "true"},
		{Name: "NATS_URL", Value: a2aNATSClientURL(agent)},
		a2aNATSCAFileEnvVar(),
		{Name: a2aBusTokenFileEnv, Value: triageWatchersBusTokenMountPath + "/" + a2aBusTokenFile},
	}
}
