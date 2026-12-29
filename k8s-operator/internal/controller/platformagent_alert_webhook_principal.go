package controller

import (
	agentv1alpha1 "github.com/gke-labs/kube-agents/k8s-operator/api/v1alpha1"
)

// The alert path's own trigger principal (docs/designs/inbound-alert-webhook.md),
// behind spec.harness.tuning.triage.watcherSubmit.
//
// The trigger source alert-webhook takes input from outside the cluster, and
// the two watchers' sources do not, so the source has a bus principal of its
// own, alert-webhook, apart from triage-watchers: neither principal's grants
// name a subject of the other. It is keyed in the auth callout on (the
// gateway pod's ServiceAccount, the alert-webhook bus audience), the third
// entry on that ServiceAccount beside the agent's and triage-watchers'.
//
// The operator projects a token for that audience into no container, and no
// program submits on the source. The A2A gateway's two trigger lists are the
// watchers' (triageWatchersGatewayEnv), so the gateway admits no event kind
// of the source and takes no thread delivery from it.
//
// Off, nothing here renders, and the install renders as before.
const (
	// a2aAlertWebhookUser is the principal's NATS user.
	a2aAlertWebhookUser = "alert-webhook"
	// alertWebhookIdentityComment is the principal's comment text.
	alertWebhookIdentityComment = "the alert path's trigger source, by the token for its own audience on the\n" +
		"gateway pod's ServiceAccount. The token is mounted in no container yet.\n" +
		"Submits on its one trigger source and reads the answers. Nothing else."

	// alertWebhookTriggerSource is the alert path's trigger source, and
	// alertWebhookSubmitSubject and alertWebhookReplySubject its submit
	// subject and the reply namespace its answers come back in. The
	// principal holds these two and nothing else of the source: no .status
	// and no .stop.
	alertWebhookTriggerSource = "alert-webhook"
	alertWebhookSubmitSubject = "a2a.trigger." + alertWebhookTriggerSource + ".submit"
	alertWebhookReplySubject  = "a2a.trigger.reply." + alertWebhookTriggerSource + ".>"

	// alertWebhookBusTokenAudience is the audience the principal's token is
	// minted for: reserved in the API package, so a CR volume projecting it
	// is refused and stripped (BusCredentialRoutes). No volume of the
	// operator's projects it.
	alertWebhookBusTokenAudience = agentv1alpha1.A2AAlertWebhookBusTokenAudience
)

// alertWebhookIdentity is the principal: submit on its source, and read the
// gateway's answers in the source's reply namespace. Nothing else: no .status
// or .stop, no chat.notify, no KV, no JetStream, and no subject of a watcher's
// source. No _INBOX grant either, as triageWatchersIdentity: a submission
// names its reply subject in the trigger reply namespace.
func alertWebhookIdentity(agent *agentv1alpha1.PlatformAgent, ns string) a2aIdentity {
	return a2aIdentity{
		user: a2aAlertWebhookUser,
		// APP, as triageWatchersIdentity: nats.conf carries the submit
		// subject from APP to TRUSTED and the reply namespace back
		// (triageWatchersAppExportLines and the three beside it in
		// platformagent_a2a_manifests.go).
		account: a2aAccountApp,
		auth:    a2aAuthCallout,
		// The gateway pod's ServiceAccount, under an audience no container
		// mounts.
		serviceAccount: a2aServiceAccountName(ns, gatewayServiceAccountName(agent)),
		audience:       alertWebhookBusTokenAudience,
		comment:        alertWebhookIdentityComment,
		publish:        []string{alertWebhookSubmitSubject},
		subscribe:      []string{alertWebhookReplySubject},
	}
}
