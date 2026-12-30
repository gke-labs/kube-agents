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

package controller

import (
	"slices"

	corev1 "k8s.io/api/core/v1"
	"k8s.io/utils/ptr"

	agentv1alpha1 "github.com/gke-labs/kube-agents/k8s-operator/api/v1alpha1"
)

// A session turn credential stops working when its turn ends (#5624, Track
// 7): the gateway publishes the turn's end on a2aSessionTurnEndSubject, and
// the broker's revocation process (`a2a session-revocations`, which
// start-services.sh runs inside the credential-proxy container) subscribes
// and answers the broker's session gate on a unix socket in that container.
// The same process tracks the end of a task credential that carries a
// permit, which the dispatcher publishes on a2aTaskCredentialEndSubject,
// wherever the broker verifies task credentials, and answers its task check.
const (
	// a2aSessionTurnEndSubject is lib.SessionTurnEndSubject: a top-level
	// prefix of its own, outside a2a.*, so no a2a.> grant reaches it. The
	// gateway alone publishes it, and brokerBusIdentity alone
	// subscribes.
	a2aSessionTurnEndSubject = "credential.session.turnend"

	// a2aTaskCredentialEndSubject is lib.TaskCredentialEndSubject: the end
	// of a task whose credential-proxy credential carries a write permit,
	// and the dispatcher's heartbeat. Outside a2a.* as the session subject
	// is. The dispatcher alone publishes it (dispatcherIdentity). The broker
	// subscribes as brokerBusIdentity with the session view on, and as
	// brokerTaskEndsIdentity, which grants nothing else, without it.
	a2aTaskCredentialEndSubject = "credential.task.end" // #nosec G101 -- a subject name, not a credential

	// lib.SessionTurnCredentialAskWildcard and
	// lib.SessionTurnCredentialReplyWildcard (#7878): a session pod asks
	// the gateway for the credential its turn's submission could not carry
	// (credential.session.turn.<pod>, derived per pod by the callout), and
	// the gateway answers on credential.session.turnreply.<pod>.<id>. The
	// gateway is the asks' one reader and the answers' one writer. Outside
	// a2a.*, beyond every a2a.> grant.
	a2aSessionTurnCredentialAskWildcard   = "credential.session.turn.*"      // #nosec G101 -- a subject, not a credential
	a2aSessionTurnCredentialReplyWildcard = "credential.session.turnreply.>" // #nosec G101 -- a subject, not a credential

	// a2aBrokerBusUser is the broker's main bus identity's user, and its
	// inbox prefix. The broker container carries it in A2A_BUS_USER
	// (credentialProxySessionRevocationsEnv), which the revocation process
	// reads as its inbox owner (sessionrevoke.InboxOwner). It was
	// "session-revocations" until the identity also relayed schedule asks
	// (gke-labs/kube-agents#9149).
	a2aBrokerBusUser = "broker"

	// a2aBrokerTaskEndsBusUser is the user of the broker's task credential
	// end reader (brokerTaskEndsIdentity), and its inbox prefix: the
	// revocation process's identity on an install without the session view.
	a2aBrokerTaskEndsBusUser = "broker-taskends"

	// a2aBrokerTaskEndsTokenAudience is that identity's token audience,
	// which keys its entry beside the broker's ServiceAccount, and
	// a2aBrokerTaskEndsTokenVolume and a2aBrokerTaskEndsTokenPath where the
	// broker container mounts the token.
	a2aBrokerTaskEndsTokenAudience = agentv1alpha1.A2ABrokerTaskEndsBusTokenAudience
	a2aBrokerTaskEndsTokenVolume   = "a2a-bus-token-broker-taskends"            // #nosec G101 -- Volume name, not a credential
	a2aBrokerTaskEndsTokenPath     = "/var/run/secrets/a2a-bus-broker-taskends" // #nosec G101 -- Mount path, not a credential

	// a2aScheduleAskWildcard and a2aScheduleReplyWildcard are
	// lib.ScheduleAskWildcard and lib.ScheduleReplyWildcard (cron epic #4685,
	// piece 4): the broker asks the gateway to serve a schedule tool call on
	// credential.schedule.ask.<calling pod>, and the gateway answers under
	// credential.schedule.reply.>, a namespace the broker alone reads. A reply
	// namespace rather than the broker's inbox, as the turn credential's
	// answer has one: no principal names another's inbox. Outside a2a.*,
	// beyond every a2a.> grant.
	a2aScheduleAskWildcard   = "credential.schedule.ask.*"
	a2aScheduleReplyWildcard = "credential.schedule.reply.>"

	// credentialProxySessionRevocationsEnvVar tells start-services.sh to run
	// the revocation process's session half: "1" on a broker that verifies
	// session credentials, absent everywhere else. Its task half has a
	// switch of its own (A2A_TASK_REVOCATIONS).
	credentialProxySessionRevocationsEnvVar = "A2A_SESSION_REVOCATIONS" // #nosec G101 -- Environment variable name, not hardcoded credentials

	// credentialProxyTaskRevocationsEnvVar tells start-services.sh to run the
	// revocation process's task half: "1" on a broker that verifies task
	// credentials, absent everywhere else.
	credentialProxyTaskRevocationsEnvVar = "A2A_TASK_REVOCATIONS" // #nosec G101 -- Environment variable name, not hardcoded credentials

	// credentialProxyNATSURLEnvVar is the bus address the revocation process
	// dials (NATS_URL, as every bus client reads it).
	credentialProxyNATSURLEnvVar = "NATS_URL" // #nosec G101 -- Environment variable name, not hardcoded credentials
)

// brokerBusIdentity is the broker's main bus identity, keyed on the
// broker's own ServiceAccount (agentServiceAccountName, the credential-proxy
// Deployment's) and the bus audience. The callout keys an identity on its
// ServiceAccount and token audience, so two processes in the broker's
// container share this one, each on a connection of its own (the other
// identity on the same account, brokerTaskEndsIdentity, has its own
// audience and is rendered only without the session view):
//   - the revocation process (a2a session-revocations), which subscribes to
//     the session turn-end subject, and, where the broker verifies task
//     credentials, the task credential end subject (withBrokerTaskEnds);
//   - the schedule relay (cron epic #4685, piece 4), which publishes a
//     schedule tool call on credential.schedule.ask.<pod> and reads the
//     gateway's answer under credential.schedule.reply.>.
//
// So it publishes exactly the schedule asks and its own inbox, which nothing
// reads, and subscribes to exactly the turn-end subject and the schedule
// answers, and the task credential end subject where it is rendered. No other identity reads the answers, and it subscribes to no inbox,
// so it waits on no reply in one. Core NATS
// only: no JetStream subject on either side.
//
// The ServiceAccount is also the exec tier's and the kube proxy's, which mount
// no bus token (the exec tier drops the broker's), so only the broker pod
// presents one.
func brokerBusIdentity(agent *agentv1alpha1.PlatformAgent, ns string) a2aIdentity {
	return a2aIdentity{
		user:    a2aBrokerBusUser,
		account: a2aAccountControl,
		comment: "the broker's one bus identity: its session-credential revocation process, which " +
			"subscribes to the session turn-end subject, and its schedule relay, which asks the " +
			"gateway on credential.schedule.ask.* and reads the answers under " +
			"credential.schedule.reply.>.",
		auth:           a2aAuthCallout,
		serviceAccount: a2aServiceAccountName(ns, agentServiceAccountName(agent)),
		publish: []string{
			a2aScheduleAskWildcard,
			// Its own inbox, the one every principal's publish list names
			// (TestEveryNATSUserGrantIsEnumeratedAndStreamScoped, rule 4).
			// Nothing reads it: the identity subscribes to no inbox.
			"_INBOX.broker.>",
		},
		subscribe: []string{
			a2aSessionTurnEndSubject,
			a2aScheduleReplyWildcard,
		},
	}
}

// brokerTaskEndsIdentity is the broker's task credential end reader: the
// revocation process's identity on an install where the broker verifies task
// credentials without the session view (credentialProxyTaskReaderOnly). Keyed
// on the broker's ServiceAccount and its own token audience, so the callout
// resolves the token the broker container mounts there to this entry and not
// to brokerBusIdentity. It subscribes to the task credential end subject and
// its own inbox, and publishes on its own inbox alone.
func brokerTaskEndsIdentity(agent *agentv1alpha1.PlatformAgent, ns string) a2aIdentity {
	return a2aIdentity{
		user:    a2aBrokerTaskEndsBusUser,
		account: a2aAccountControl,
		comment: "the broker's task credential end reader, on an install without the session view: " +
			"its revocation process subscribes to the task credential end subject and nothing else.",
		auth:           a2aAuthCallout,
		serviceAccount: a2aServiceAccountName(ns, agentServiceAccountName(agent)),
		audience:       a2aBrokerTaskEndsTokenAudience,
		publish: []string{
			// Its own inbox, the one every principal's publish list names.
			"_INBOX.broker-taskends.>",
		},
		subscribe: []string{
			a2aTaskCredentialEndSubject,
			"_INBOX.broker-taskends.>",
		},
	}
}

// brokerTaskEndsIdentityFor is brokerTaskEndsIdentity, or false where
// brokerBusIdentityFor leaves the broker's entry out, for its reason.
func brokerTaskEndsIdentityFor(agent *agentv1alpha1.PlatformAgent, ns string) (a2aIdentity, bool) {
	if _, ok := brokerBusIdentityFor(agent, ns); !ok {
		return a2aIdentity{}, false
	}
	return brokerTaskEndsIdentity(agent, ns), true
}

// brokerBusIdentityFor is brokerBusIdentity, or false when
// the broker's ServiceAccount is one another principal is keyed on, or one
// every pod naming none runs as. spec.security.serviceAccountName names the
// broker's account, and the webhook refuses an override naming an account
// the operator mints, but its failurePolicy is Ignore; a duplicate key would
// make the callout refuse the whole map, so the entry is left out instead.
// The revocation process then cannot connect, and the broker refuses every
// session credential: the closed side.
func brokerBusIdentityFor(agent *agentv1alpha1.PlatformAgent, ns string) (a2aIdentity, bool) {
	broker := agentServiceAccountName(agent)
	for _, other := range []string{
		"default",
		gatewayServiceAccountName(agent),
		a2aSessionServiceAccountName(agent),
		a2aProvisionServiceAccountName(agent),
		a2aGatewayName(agent),
		a2aVerifierName(agent),
		a2aCalloutName(agent),
		shellSandboxServiceAccountName(agent),
		a2aMCPServiceAccountName(agent),
		a2aCuratorName(agent),
		scopePublisherName(agent),
		a2aDispatcherName(agent),
		teamsInboundName(agent),
		webConsoleServiceAccountName(agent),
	} {
		if broker == other {
			return a2aIdentity{}, false
		}
	}
	if _, sa, ok := operatorBusPrincipal(); ok && sa == broker {
		return a2aIdentity{}, false
	}
	return brokerBusIdentity(agent, ns), true
}

// credentialProxySessionRevocationsEnabled says the broker runs the
// revocation process: exactly when it verifies session credentials, which is
// the session pods' cluster view with a session-signing public key rendered
// (credentialProxySessionSigningEnv).
func credentialProxySessionRevocationsEnabled(agent *agentv1alpha1.PlatformAgent, profiles credentialProxyProfileConfig) bool {
	return a2aSessionClusterViewEnabled(agent) && profiles.SessionSigningPublic != ""
}

// credentialProxyTaskRevocationsEnabled says the broker runs the revocation
// process's task half: exactly when it verifies task credentials, its profile
// role with the task-signing public key (profileRoleEnv). The profile role's
// callers are the callout map's profile entries (brokerProfileIdentities), so
// the map grants the broker the task credential end subject on the same
// condition (withBrokerTaskEnds).
func credentialProxyTaskRevocationsEnabled(profiles credentialProxyProfileConfig) bool {
	return profiles.enabled() && profiles.TaskSigningPublic != ""
}

// credentialProxyTaskReaderOnly says the revocation process runs its task
// half alone under brokerTaskEndsIdentity: the broker verifies task
// credentials and the install has no session view, so the broker carries no
// session role and mounts no token for its full identity. The map renders
// the task reader's entry on the same condition (renderA2AAuthMapHeld).
func credentialProxyTaskReaderOnly(agent *agentv1alpha1.PlatformAgent, profiles credentialProxyProfileConfig) bool {
	return credentialProxyTaskRevocationsEnabled(profiles) && !a2aSessionClusterViewEnabled(agent)
}

// credentialProxyRevocationsProcessEnabled says the broker runs the
// revocation process at all: for session credentials, task credentials, or
// both.
func credentialProxyRevocationsProcessEnabled(agent *agentv1alpha1.PlatformAgent, profiles credentialProxyProfileConfig) bool {
	return credentialProxySessionRevocationsEnabled(agent, profiles) || credentialProxyTaskRevocationsEnabled(profiles)
}

// credentialProxyTaskRevocationsEnv is the task half's switch, and, on a
// broker without the session half, the bus environment the session half
// renders (credentialProxySessionRevocationsEnv) less its switch.
func credentialProxyTaskRevocationsEnv(agent *agentv1alpha1.PlatformAgent, profiles credentialProxyProfileConfig) []corev1.EnvVar {
	if !credentialProxyTaskRevocationsEnabled(profiles) {
		return nil
	}
	env := []corev1.EnvVar{{Name: credentialProxyTaskRevocationsEnvVar, Value: "1"}}
	switch {
	case credentialProxyTaskReaderOnly(agent, profiles):
		// The task reader's identity: its user, and its token.
		env = append(env,
			corev1.EnvVar{Name: credentialProxyNATSURLEnvVar, Value: a2aNATSClientURL(agent)},
			a2aNATSCAFileEnvVar(),
			corev1.EnvVar{Name: a2aBusUserEnv, Value: a2aBrokerTaskEndsBusUser},
			corev1.EnvVar{Name: a2aBusTokenFileEnv, Value: a2aBrokerTaskEndsTokenPath + "/" + a2aBusTokenFile},
		)
	case !credentialProxySessionRevocationsEnabled(agent, profiles):
		env = append(env, credentialProxySessionRevocationsEnv(agent)[1:]...)
	}
	return env
}

// withBrokerTaskEnds grants the broker identity the task credential end
// subject when the map carries a profile entry, the broker's profile callers
// (credentialProxyTaskRevocationsEnabled).
func withBrokerTaskEnds(id a2aIdentity, profileEntries bool) a2aIdentity {
	if id.user != a2aBrokerBusUser || !profileEntries {
		return id
	}
	id.subscribe = append(slices.Clone(id.subscribe), a2aTaskCredentialEndSubject)
	return id
}

// credentialProxySessionRevocationsEnv is what the revocation process reads
// beyond the broker's own environment: the switch, the bus, its CA, and the
// identity's user, which the process takes as its inbox owner. The
// lifetime ceiling (A2A_TASK_CREDENTIAL_MAX_LIFETIME) is already the broker's,
// and the token is at lib.BusTokenPath, the default.
func credentialProxySessionRevocationsEnv(agent *agentv1alpha1.PlatformAgent) []corev1.EnvVar {
	env := []corev1.EnvVar{
		{Name: credentialProxySessionRevocationsEnvVar, Value: "1"},
		{Name: credentialProxyNATSURLEnvVar, Value: a2aNATSClientURL(agent)},
		a2aNATSCAFileEnvVar(),
		{Name: a2aBusUserEnv, Value: a2aBrokerBusUser},
	}
	// The schedule tool (cron epic #4685, piece 4): the broker offers it, and
	// the revocation process relays its calls to the gateway, under the same
	// switch the gateway mints run claims under (runClaimsDecide), so the
	// route is live exactly where the claims it reads are minted, and only
	// with AgentSchedules on, since otherwise the gateway answers every call
	// not_available (scheduleToolServed). The gateway verifies every call
	// again; this only stops the broker offering a tool that can only refuse.
	if scheduleToolServed(agent) {
		env = append(env, corev1.EnvVar{Name: a2aMintRunClaimsEnvVar, Value: "true"})
	}
	return env
}

// withCredentialProxySessionRevocations mounts the projected bus token (the
// task reader's alone when taskReaderOnly) and the bus CA into the broker
// container. The check socket needs no volume: it
// is in the container's own credential-proxy-runtime emptyDir.
func withCredentialProxySessionRevocations(agent *agentv1alpha1.PlatformAgent, spec *corev1.PodSpec, taskReaderOnly bool) {
	// The CA bundle is created later in the pass than this Deployment
	// (ensureA2ANATSTLS, in reconcileA2A), so its volume is optional, as the
	// platform-agent pod's is: on a pass that stops before the bus exists
	// the broker still starts, and the revocation process can't verify the
	// bus, so it stays unsubscribed and every credential its gates check is
	// refused.
	ca := a2aNATSCABundleVolume(agent)
	ca.ConfigMap.Optional = ptr.To(true)
	// The task reader alone mounts its own token, and not the broker
	// identity's (credentialProxyTaskReaderOnly).
	token, mount := a2aBusTokenVolumeSource(), a2aBusTokenVolumeMount()
	if taskReaderOnly {
		token.Name = a2aBrokerTaskEndsTokenVolume
		token.Projected.Sources[0].ServiceAccountToken.Audience = a2aBrokerTaskEndsTokenAudience
		mount = corev1.VolumeMount{Name: a2aBrokerTaskEndsTokenVolume, MountPath: a2aBrokerTaskEndsTokenPath, ReadOnly: true}
	}
	spec.Volumes = append(spec.Volumes, token, ca)
	for i := range spec.Containers {
		c := &spec.Containers[i]
		if c.Name != credentialProxyContainerName {
			continue
		}
		c.VolumeMounts = append(c.VolumeMounts, mount, a2aNATSCABundleMount())
	}
}
