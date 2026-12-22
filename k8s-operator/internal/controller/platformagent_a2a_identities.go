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
	"sort"
	"strings"

	agentv1alpha1 "github.com/gke-labs/kube-agents/k8s-operator/api/v1alpha1"
	"time"
)

// The bus principals, in one place, as data.
//
// This list is the single source for three renders that MUST agree: the
// nats.conf user blocks for the principals that still authenticate statically,
// the auth callout's identity-to-permissions map for the ones that authenticate
// with a Kubernetes ServiceAccount token, and the NATS_USER a client is handed
// so it can set the inbox prefix its own grants require. Before the callout,
// those three lived in a config string, a Secret and a container env block, and
// nothing but review connected them. A grant list that disagrees with the user
// name in any of the three produces a client that authenticates, publishes, and
// then hangs forever on a reply its subscribe grant does not cover — the
// hardest failure in this deployment to read from the outside, and the one W6
// found twice.
//
// Deny-by-default is unchanged: arming the callout changed who vouches for an
// identity, not what that identity may say. What this change does move is the
// session: it is a principal of its own now, it authenticates through the
// callout, and it is off the shared worker credential. `worker` itself is gone
// — A5 split it into the two workloads that were sharing it, `agent` and
// `bridge`, and TestTheWorkerCredentialIsGone refuses its return.

// a2aAuthMode says how a principal proves who it is.
type a2aAuthMode int

const (
	// a2aAuthCallout: the principal presents a projected ServiceAccount
	// token and the callout resolves it against the cluster. No shared
	// secret exists for it anywhere.
	a2aAuthCallout a2aAuthMode = iota

	// a2aAuthStatic: the principal stays in nats.conf with a rendered
	// password and is listed in auth_users, which exempts it from the
	// callout. Every static principal carries a reason below, and the
	// reason is either "no Kubernetes identity exists to present" or "it
	// cannot have one".
	a2aAuthStatic
)

const (
	a2aJSStreamInfoPrefix      = "$JS.API.STREAM.INFO."
	a2aJSStreamUpdatePrefix    = "$JS.API.STREAM.UPDATE."
	a2aOperatorIdentityComment = "the operator. Publishes each AgentProfile's agent card and its tombstone\n" +
		"on the directory, reads one back to tell a missing card from a current\n" +
		"one, and appends missing rendered subjects to TOPICS-STATE on upgrade\n" +
		"(STREAM.INFO and STREAM.UPDATE on TOPICS-STATE). At the NATS layer,\n" +
		"STREAM.UPDATE.TOPICS-STATE permits changing any TOPICS-STATE config\n" +
		"field, including limits, retention, subject removal, and RePublish onto\n" +
		"a2a.tasks.>; only StreamPolicy.CheckSubjectAppend in our code holds the\n" +
		"update to added subjects. No direct task-plane or blackboard topic\n" +
		"publishes."
)

// a2aIdentity is one bus principal: what it is called on the bus, what it may
// say, and how it proves it is itself.
type a2aIdentity struct {
	// user is the NATS user name. It is also the principal's inbox prefix
	// (_INBOX.<user>.>) and therefore appears in its own subscribe list;
	// a2aIdentities() is what keeps those two in step.
	user string

	// account is the NATS account the principal lands in. The account is
	// the tenant boundary and the blast-radius container.
	account string

	auth a2aAuthMode

	// credsKey names this principal's entry in the creds Secret. Set only
	// for a2aAuthStatic.
	credsKey string

	// serviceAccount is the KSA whose token authenticates this principal,
	// as TokenReview spells it. Set only for a2aAuthCallout.
	serviceAccount string

	// audience, when set, is the extra token audience this principal's
	// entry matches, beside the bus audience every other entry matches; the
	// callout keys its map on (serviceAccount, audience). Only for
	// a2aAuthCallout, and never with narrowing (triageWatchersIdentity).
	audience string

	// comment is rendered above this principal's block in nats.conf, for the
	// static ones, or beside its entry in the map. The rationale belongs
	// where the operator reading the live config will find it, not only
	// here.
	comment string

	// narrowing, when set, means this principal's grants are NOT rendered
	// into the map: the callout derives them at mint time from a claim the
	// API server attested about the workload connecting. a2aNarrowingPod is
	// the only value. A narrowed principal MUST leave publish and subscribe
	// empty, and the callout refuses the whole map if it does not — see
	// sessionIdentity for why that is fail-closed rather than fussy.
	narrowing string

	// notAfter, when set, is the instant the callout stops authenticating
	// this principal and the latest any JWT minted for it expires. Set on
	// the bus migration's per-run principals at the run's deadline. Only
	// for a2aAuthCallout, and never with narrowing.
	notAfter *time.Time

	publish   []string
	subscribe []string

	// denyPublish and denySubscribe are subtracted from the allow lists
	// above, and they exist for one situation: a principal whose allow list
	// is a wildcard broad enough to cover something it must not reach.
	//
	// A deny is strictly worse than a narrow allow and is not a substitute
	// for one. It is here because `gateway` holds `$JS.API.>` — the whole
	// JetStream API, on every stream — and narrowing that is a change to how
	// the gateway talks to JetStream, which is gke-labs#1306's work and not
	// this card's. What this card cannot ship without is the one subtraction
	// the capability design rests on: nobody but the verifier reads the cap
	// bucket. So the deny is scoped to that bucket, and the wide allow it
	// carves out of stays a recorded debt rather than becoming invisible.
	//
	// `worker` carries the same pair as defence in depth. #1316 enumerated
	// that principal by stream name, so nothing in its allow list reaches the
	// cap bucket today and the deny subtracts nothing — which is precisely
	// why it is written down: #1306 will be asked to widen these lists, and a
	// widening must not be able to hand the capability store out on the way
	// past.
	//
	// `seed` deliberately has NO deny, and the reason is the one thing a
	// positional deny cannot express. Its entries match on stream name at a
	// fixed depth, so `$JS.API.STREAM.CREATE.KV_cap` is denied by the same
	// pattern as `$JS.API.STREAM.INFO.KV_cap` — and seed is a PROVISIONER.
	// a2aSeedJetStreamGrants grants it CREATE and INFO on every provisioned
	// stream so the `kv info cap || kv add cap` guard in the provision script
	// works on a fresh store; a deny there does not make that guard fail
	// loudly, it makes each refused request wait out natscli's 5s timeout,
	// which is the failure mode that function's own comment was written
	// about. Nothing is given up: post-#1316 seed's allow list holds no
	// DIRECT.GET, no STREAM.MSG.GET and no CONSUMER verb on any bucket, and
	// its subscribe list is two exact prefixes, so it cannot read an entry
	// with or without the deny.
	//
	// Rendered into nats.conf for a static principal, and into the callout's
	// identity map for a mapped one (its grants' denyPublish and
	// denySubscribe, #5301), where the callout subtracts them in the minted
	// JWT. No principal in a2aIdentities' callout set carries one today:
	// provision's JetStream grants are enumerated the same way seed's are,
	// the session's are derived at mint time, and the verifier is the reader.
	// The gateway's map entry (gatewayCalloutEntry) carries its static user's.
	denyPublish   []string
	denySubscribe []string
}

// a2aCapBucketReadDeny is every JetStream API subject that could read, copy or
// snapshot the cap bucket, and the subscribe on its live writes.
//
// Positional rather than enumerated by verb. The stream name lands at one of
// two depths in the JetStream API — `$JS.API.DIRECT.GET.KV_cap` and
// `$JS.API.CONSUMER.CREATE.KV_cap` put it fourth, `$JS.API.STREAM.MSG.GET.KV_cap`
// and `$JS.API.CONSUMER.MSG.NEXT.KV_cap.<consumer>` put it fifth — so covering
// both depths with and without a trailing token covers the API's shape instead
// of a list of verbs somebody has to keep current. A future NATS release that
// adds a read verb is covered the day it ships; an enumeration would not be.
//
// It denies the write verbs at those depths too (STREAM.DELETE, PURGE, UPDATE),
// which is not the property under test but is free and correct: only the
// provision Job creates this bucket, and only the gateway and the session pods
// write entries — and both of those write by publishing to `$KV.cap.…`
// directly, never through the stream API. That is why the Minter deliberately
// does not bind the bucket: binding is a `$JS.API.STREAM.INFO.KV_cap` read,
// and a writer that needed one could not be denied here.
//
// $KV.cap.> on the subscribe side closes the other door. Denying the API path
// alone would still leave a broker able to subscribe to the bucket's subject
// space and watch every capability as it is minted.
var capDenyPublish, capDenySubscribe = a2aCapBucketReadDeny()

// a2aTasksFixedDurables are the TASKS durables whose name and filter are
// fixed, which the provision Job pre-creates (#4173): the gateway's relay
// and the bridge's intake. Their readers bind to them and create nothing.
func a2aTasksFixedDurables() []string {
	return []string{a2aGatewayRelayDurable, a2aBridgeDurable()}
}

// a2aTasksFixedDurableDenyPublish keeps a principal that may create
// consumers on TASKS from creating, updating or deleting the pre-created
// durables. A consumer name is one subject token, so each subject names the
// durable exactly: the create-or-update form with and without its filter
// token, the older durable-create form, and delete.
func a2aTasksFixedDurableDenyPublish() []string {
	var out []string
	for _, name := range a2aTasksFixedDurables() {
		out = append(out,
			"$JS.API.CONSUMER.CREATE."+a2aTasksStream+"."+name,
			"$JS.API.CONSUMER.CREATE."+a2aTasksStream+"."+name+".>",
			"$JS.API.CONSUMER.DURABLE.CREATE."+a2aTasksStream+"."+name,
			"$JS.API.CONSUMER.DELETE."+a2aTasksStream+"."+name,
		)
	}
	return out
}

// withTasksFixedDurableDeny is base plus a2aTasksFixedDurableDenyPublish, in
// a new slice, so a shared base (capDenyPublish) is never written through.
func withTasksFixedDurableDeny(base []string) []string {
	out := append([]string(nil), base...)
	return append(out, a2aTasksFixedDurableDenyPublish()...)
}

func a2aCapBucketReadDeny() (publish, subscribe []string) {
	stream := "KV_" + a2aCapBucket
	return []string{
		"$JS.API.*.*." + stream,
		"$JS.API.*.*." + stream + ".>",
		"$JS.API.*.*.*." + stream,
		"$JS.API.*.*.*." + stream + ".>",
	}, []string{
		"$KV." + a2aCapBucket + ".>",
	}
}

// a2aCapBucket is the KV bucket the capability chain lives in, created by the
// provision Job and readable by exactly one principal. The a2a module spells
// the same name in capability.Bucket; the two modules cannot import each other,
// and the conformance tests in a2a/authcallout run this render against a real
// server, which is what keeps them honest.
const a2aCapBucket = "cap"

// a2aNarrowingPod marks a principal whose grants derive from the attested pod
// name. It must match the callout's NarrowingPod; the two modules cannot import
// each other, so the shared fixture is what keeps them honest.
const a2aNarrowingPod = "pod"

// Account names. Control-plane writers and the JetStream file store live in
// TRUSTED; the web console and MCP server live in CONSOLE; untrusted and
// narrowed runtime workloads live in APP; $SYS is for operators and
// monitoring, which no agent ever authenticates into.
const (
	a2aAccountControl = "TRUSTED"
	a2aAccountConsole = "CONSOLE"
	a2aAccountApp     = "APP"
	a2aAccountSys     = "SYS"
)

// a2aKVCompactUser is the session-state compact's bus principal
// (kvCompactIdentity), and so its inbox prefix (_INBOX.kv-compact).
const a2aKVCompactUser = "kv-compact"

// The two principal names A5 split `worker` into. They are spelled once here
// because each is used three times over — the identity's user field, the inbox
// prefix its own grants carry, and (for the agent) the value the operator
// renders into the container so the client can pin that same prefix.
const (
	// a2aAgentBusUser is the platform agent container's principal. The `a2a`
	// CLI reads it back from a2aBusUserEnv; a2a/lib's EnvBusUser is the other
	// half of that contract, duplicated rather than imported because the two
	// modules cannot see each other.
	a2aAgentBusUser = "agent"

	// The chat.notify route (a2a/gateway/notify.go, a2a/lib/notify.go, which
	// spell the same two subjects - the modules cannot import each other).
	// The agent publishes the first and reads the second; the gateway reads
	// the first and publishes the second; no other principal holds either.
	// Spelled whole rather than built from a2aAgentBusUser: tests/conformance
	// reads grants out of this file's source and resolves a literal, not an
	// expression.
	a2aNotifySubjectGchat   = "chat.notify.gchat"
	a2aNotifySubjectSlack   = "chat.notify.slack"
	a2aNotifySubjectConsole = "chat.notify.console"
	a2aNotifySubjectTeams   = "chat.notify.teams"
	a2aNotifyReplySubjects  = "chat.notify.reply.agent.>"
	// The inject door's route (lib.NotifySubjectInject): a card filed from
	// an eval turn reports back into its inject conversation. Granted, to
	// the same two principals as the console's, only under the operator's
	// eval flag (a2aInjectNotifyGrants); with the flag off no principal
	// holds it and the account config neither exports nor imports it.
	a2aNotifySubjectInject = "chat.notify.inject"

	// The board route (a2a/gateway/board.go, a2a/hermes-bridge/board.go,
	// a2a/lib/board.go): the Slack Home tab's read of the agent pod's board.
	// The gateway publishes the first and reads the second; the bridge reads
	// the first and publishes the second; no other principal holds either.
	// The reply has a namespace of its own for the notify reply's reason: a
	// bridge grant reaching the gateway's _INBOX could forge its JetStream
	// replies.
	a2aBoardSubject       = "chat.board"
	a2aBoardReplySubjects = "chat.board.reply.gateway.>"

	// The incident route (a2a/gateway/report_incident.go,
	// a2a/hermes-bridge/report_incident.go, a2a/lib/incident.go): a posted
	// scheduled report, kept by the bridge in the agent pod's incident
	// store against the thread it landed in. The board route's shape: the
	// gateway publishes the first and reads the second, the bridge reads
	// the first and publishes the second, and no other principal holds
	// either, so no credential reaches session-kv but the bridge's.
	a2aIncidentSubject       = "chat.incident"
	a2aIncidentReplySubjects = "chat.incident.reply.gateway.>"

	// a2aBridgeUser is the Hermes bridge sidecar's principal. Static, not
	// callout — see bridgeIdentity for why a token cannot separate it from
	// the container above.
	a2aBridgeUser = "bridge"

	// a2aConsoleConfUser is the retired static user the console server logged
	// in as (#8701); the name stays reserved.
	// The operator renders it into the server's env too, and
	// TestTheConsoleServerLogsInAsTheConsoleIdentity holds the two together.
	// It lives in this file because tests/conformance resolves each
	// identity's user name out of this file and no other.
	a2aConsoleConfUser = "console"

	// a2aWebConsoleBusUser is the web console server's bus principal
	// (a2a/cmd/web-console, #9208): a callout principal keyed on the console
	// pod's own ServiceAccount, not the retired static `console` login.
	a2aWebConsoleBusUser = "web-console"

	// a2aConsoleReadSubjects is the gateway's console read route (#9208):
	// asks the web console publishes and the gateway answers on
	// a2aConsoleReplySubjects, the reply namespace the ask names.
	a2aConsoleReadSubjects  = "a2a.console.read.>"
	a2aConsoleReplySubjects = "a2a.console.reply.>"
	// a2aConsoleSubjects covers both: an ask carries a person's login
	// token, and an answer that person's conversations, so no principal
	// that reads a2a.> may see either.
	a2aConsoleSubjects = "a2a.console.>"

	// a2aConsoleMCPUser is the static user the MCP server (a2a/cmd/mcp)
	// logs in as, separated from console so its inbox prefix and
	// confirmation surface are distinct from the browser's.
	a2aConsoleMCPUser = "console-mcp"

	// a2aCuratorUser is the NATS user name for the OKF memory curator pod
	// (a2a/cmd/curator), rendered under A2A_CURATOR=true.
	a2aCuratorUser = "curator"

	// The memory query and outcome subjects served by the curator pod under
	// A2A_CURATOR=true. Replies ride their own namespace (a2a.memory.reply.>)
	// for the same reason verifierIdentity answers on a2a.cap.reply.> and
	// bridgeIdentity answers on chat.board.reply.gateway.>: the curator never
	// holds a publish grant on _INBOX.agent.>.
	a2aMemoryQuerySubject       = "a2a.memory.query"
	a2aMemoryReplySubjects      = "a2a.memory.reply.>"
	a2aMemoryReplyAgentSubjects = "a2a.memory.reply.agent.>"
	a2aCuratorOutcomesSubject   = "a2a.topics.agent.platform.curator-outcomes"

	// a2aMemoryProjectSubject is the project memory query (slice 2 of the
	// project planner): the gateway, in TRUSTED, asks it; the curator, in
	// APP, answers from the project bank alone. APP exports it to TRUSTED as
	// a service (a2aMemoryProjectExportLines), so the server mints each
	// request's reply subject in APP under a2aServiceReplySubjects, and the
	// curator answers there.
	a2aMemoryProjectSubject = "a2a.memory.project"
	// a2aMemorySubjects is every memory subject: the shared query, its
	// replies and the project query.
	a2aMemorySubjects = "a2a.memory.>"
	// a2aServiceReplySubjects is where the server mints the reply subject of
	// a request imported into APP as a service. The curator may publish here
	// to answer the project query; APP exports one service (the project
	// query), so no other request's reply lands under it, and no APP
	// principal subscribes here. The server holds the curator's answers to
	// this and its reply namespace, so a request whose reply names a chat
	// subject goes unanswered, and a request whose client set an _R_. reply
	// is never delivered (memory/project_bus_test.go measures both).
	a2aServiceReplySubjects = "_R_.>"

	// a2aConsoleConfirmSubject is the console confirmation subject: console
	// alone may publish it and gateway alone may subscribe to it. Its
	// publisher and subscriber land with #4457.
	a2aConsoleConfirmSubject = "chat.console.*.confirm"

	// The session tool-call RPC route (a2a/lib/tool_rpc.go): core NATS,
	// outside a2a.* and _INBOX. Each session pod publishes asks on
	// tools.session.ask.<pod> (derived per pod by the callout) and reads
	// answers on tools.session.reply.<pod>.*; only the gateway subscribes to
	// asks and publishes answers.
	a2aSessionToolAskWildcard   = "tools.session.ask.*"
	a2aSessionToolReplyWildcard = "tools.session.reply.>"

	// a2aBusUserEnv carries a2aAgentBusUser into the agent container. Not a
	// credential: it selects the inbox prefix the client pins, and the grants
	// come from the callout's answer about the ServiceAccount, not from this.
	// Setting it wrong gets a client that connects and then hangs on every
	// reply, which is why it is reserved against spec.deployment.env and
	// against plugin env both.
	a2aBusUserEnv = "A2A_BUS_USER"

	// a2aBusTokenFileEnv is NOT rendered by the operator: the client falls
	// back to a2aBusTokenPath/a2aBusTokenFile, which is where the projection
	// lands. It is named here only so the reservation can name it. Setting it
	// points the client at a different file to present as its bearer token,
	// and a2a/cmd/a2a/main.go prefers it unconditionally with no fallback --
	// deliberately, because a caller who names a token file and is quietly
	// logged in as something else is the failure that ordering prevents. The
	// blast radius is denial rather than escalation, and the audience is the
	// whole of why: automountServiceAccountToken is false, but this container
	// is not tokenless -- it holds the broker-audience projection at
	// credentialProxyTokenMountPath, and a CR can put more files in reach --
	// and every one of them is minted for somebody else's audience, which the
	// bus refuses at connect. It is still the variable that decides WHICH
	// bearer token this container presents, so it is reserved on the same
	// argument as a2aBusUserEnv above.
	//
	// Mirrors lib.EnvBusTokenFile (a2a/lib/credentials.go), which is the
	// reader. Separate modules, so the spelling is held by the conformance
	// suite rather than by the compiler:
	// test_C1_the_reserved_bus_token_file_env_is_spelled_the_same_in_both_modules
	// compares the two constants, and checks that buildPodTemplateSpec's
	// plugin-env drop still refuses this name by way of this constant rather
	// than a literal of its own.
	a2aBusTokenFileEnv = "A2A_BUS_TOKEN_FILE" // #nosec G101 -- Environment variable name, not hardcoded credentials
)

// a2aBridgeAddressee is the addressee the bridge executes for, and the only one
// its grants name. It is the bridge's BRIDGE_PROFILE default
// (a2a/cmd/hermes-bridge/main.go, defaultProfile) — the two are one value, and a
// deployment that overrides the env without widening this grant gets a bridge
// that reads the other addressee's prompts and then silently drops them.
//
// The read half happens. The bridge consumes through a pull consumer, so the
// filter subject travels in the CONSUMER.CREATE request body and
// `$JS.API.CONSUMER.CREATE.TASKS.>` does not scope it — the inbound leg is
// delivered, on this user's own inbox prefix, whatever addressee it names.
// Same mechanism as the "reading is not narrowed" paragraph in bridgeIdentity.
//
// Hermes never runs it, though. accept (a2a/hermes-bridge/bridge.go) publishes
// `submitted` on the addressee's events subject before it queues the task for a
// worker, and that publish is where the grant bites: the submission is dropped
// there and no subprocess is ever spawned. The refusal arrives as a timeout on
// the JetStream API reply rather than as a permission error, so what the
// submitter sees is a task that never got a terminal event at all.
// TestBridgeJetStreamGrantOnARealServer's refused table carries the events
// publish for an addressee this grant does not name.
const a2aBridgeAddressee = "platform"

// The TASKS durables the provision Job pre-creates (#4173), as their readers'
// code spells them. The gateway's event relay (a2a/gateway/gateway.go,
// relayDurable) binds the two filter subjects together since the supervisor
// split, holding up to relayMaxAckPending (a2a/gateway/relay.go) unrendered;
// the bridge's intake (a2a/hermes-bridge/bridge.go, Run) reads its
// addressee's input. TestTheFixedDurablesMatchTheirReaders holds both
// against the a2a sources.
const (
	a2aGatewayRelayDurable     = "gateway-relay"
	a2aGatewayEventsFilter     = "a2a.tasks.*.*.events"
	a2aGatewaySupervisorFilter = "a2a.tasks.*.*.supervisor"
	// a2aGatewayProfileSupervisorFilter is the relay's third filter, a
	// profile task's six-token supervisor subject (#5301). The gateway
	// accepts the durable with or without it (#5644); the provision Job
	// adds it only once every reader that can run watches both forms.
	a2aGatewayProfileSupervisorFilter = "a2a.tasks.p.*.*.supervisor"
	a2aGatewayRelayMaxAckPending      = 8192
)

// a2aBridgeDurable is the bridge's intake durable, and a2aBridgeIntakeFilter
// its filter: its addressee's input, every task.
func a2aBridgeDurable() string      { return "bridge-" + a2aBridgeAddressee }
func a2aBridgeIntakeFilter() string { return "a2a.tasks." + a2aBridgeAddressee + ".*.in" }

// a2aProfileSubmitSubjects is every AgentProfile's submission subject,
// a2a.submit.<profile>.<tier>.<kind>.<task> (lib.TaskSubmitSubject), on the
// PROFILE_SUBMITS stream. Publish only: the gateway holds no consumer or
// stream right there, and its publish ack returns on _INBOX.gateway.>.
const a2aProfileSubmitSubjects = "a2a.submit.*.*.*.*"

// a2aDispatchStopSubjects is every profile task's stop record,
// a2a.stop.<profile>.<task> (lib.DispatchStopSubject), on the DISPATCH_STOPS
// stream. Publish only, like the submission: the gateway writes a record
// beside each cancel it sends a profile task, and the dispatcher reads it.
const a2aDispatchStopSubjects = "a2a.stop.*.*"

// a2aGatewayUser is the gateway's NATS user.
const a2aGatewayUser = "gateway"

// The attested trigger ingress subjects (lib.TriggerSubmitSubject and its
// kin, #5617), spelled here because this module can't import lib; the
// rendered fixtures and the operator's submitter test hold them equal.
const (
	a2aTriggerSubmitWildcard  = "a2a.trigger.*.submit"
	a2aTriggerStatusWildcard  = "a2a.trigger.*.status"
	a2aTriggerStopSubjects    = "a2a.trigger.*.stop"
	a2aTriggerReplySubjects   = "a2a.trigger.reply.>"
	a2aTriggerScheduleSubmit  = "a2a.trigger." + triggerScheduleSource + ".submit"
	a2aTriggerScheduleStatus  = "a2a.trigger." + triggerScheduleSource + ".status"
	a2aTriggerScheduleStop    = "a2a.trigger." + triggerScheduleSource + ".stop"
	a2aTriggerScheduleReplies = "a2a.trigger.reply." + triggerScheduleSource + ".>"
	// a2aTriggerTriageSubmit is the one trigger submit subject the gateway
	// publishes on (#10779): a scheduled script run's triage, under source
	// triageGatewaySource, which nothing else holds.
	a2aTriggerTriageSubmit = "a2a.trigger." + triageGatewaySource + ".submit"
)

// a2aAgentSchedulesEnabled reports whether the operator runs the
// AgentSchedule reconciler (AgentSchedulesEnabled, the check cmd/main.go
// registers it on), and so holds the schedule source's trigger grants.
func a2aAgentSchedulesEnabled() bool { return AgentSchedulesEnabled() }

// a2aProfileSupervisorPrefix and a2aProfileSupervisorSuffix spell a profile's
// supervisor subjects, a2a.tasks.<profile>.*.supervisor: where the dispatcher
// writes a profile task's terminal failures (lib.TaskSupervisorSubject). The
// gateway is denied each one (gatewayProfileSupervisorDeny).
const (
	a2aProfileSupervisorPrefix = "a2a.tasks."
	a2aProfileSupervisorSuffix = ".*.supervisor"
)

// gatewayProfileSupervisorDeny is the gateway's publish deny for each bound
// profile's supervisor subjects, in name order. The gateway's allow holds
// a2a.tasks.*.*.supervisor for the sessions it spawns, whose names it mints
// per incarnation and no grant can enumerate; NATS wildcards match whole
// tokens, so the profiles are subtracted by name instead, which leaves the
// dispatcher the one direct publisher there. The list rides nats.conf, so a
// profile bound or unbound re-renders it, whether or not the dispatcher runs,
// and the bus reloads it in place (planA2ABusReload). A name that isn't one subject token addresses no task and
// is skipped.
func gatewayProfileSupervisorDeny(profiles []string) []string {
	var out []string
	for _, p := range profiles {
		if p == "" || strings.ContainsAny(p, ".*> \t\r\n") {
			continue
		}
		out = append(out, a2aProfileSupervisorPrefix+p+a2aProfileSupervisorSuffix)
	}
	sort.Strings(out)
	return slices.Compact(out)
}

// withGatewayProfileDeny is id with gatewayProfileSupervisorDeny(profiles)
// added to its publish deny, in a new slice. Both of the gateway's renders take
// it from here, the static user in nats.conf and its callout map entry, so
// neither can be granted a profile's supervisor subject the other is denied.
func withGatewayProfileDeny(id a2aIdentity, profiles []string) a2aIdentity {
	id.denyPublish = append(slices.Clone(id.denyPublish), gatewayProfileSupervisorDeny(profiles)...)
	return id
}

// The operator's own bus principal: its NATS user and inbox owner, and the
// directory it writes AgentProfile cards to (agentprofile_card.go).
const (
	a2aOperatorBusUser        = "operator"
	a2aDirectoryStream        = "DIRECTORY"
	a2aDirectorySubjectPrefix = "a2a.agents."
)

// operatorIdentity is the operator as a bus principal: publish a card or a
// tombstone on a2a.agents.<profile>, read one back, append missing rendered
// subjects to TOPICS-STATE on upgrade, and its own inbox. The
// subject is a wildcard over the profile token because a callout grant is
// fixed for the life of a connection: a profile created after the operator
// connected must still be publishable without a reconnect. No direct
// task-plane or blackboard topic publishes, and no stream verb beyond the
// directory's direct read and STREAM.INFO/STREAM.UPDATE on TOPICS-STATE. At
// the NATS layer, STREAM.UPDATE.TOPICS-STATE permits changing any
// TOPICS-STATE config field (including limits, retention, subject removal, and
// RePublish onto a2a.tasks.>); only StreamPolicy.CheckSubjectAppend in our
// code holds the operator's update to added subjects while provision stays
// create-only.
//
// The directory read is DIRECT.GET by subject, which nats.go spells as the
// subject's trailing tokens, so it is scoped to the directory's own subjects;
// it is how reconcile tells a missing or stale card from a current one without
// holding STREAM.INFO on DIRECTORY.
//
// ok is false when the manager's own namespace and ServiceAccount are missing
// from the environment or malformed (agentprofile_identities.go); the caller
// renders no entry then rather than guessing a name.
func operatorIdentity() (a2aIdentity, bool) {
	ns, sa, ok := operatorBusPrincipal()
	id := a2aIdentity{
		user:           a2aOperatorBusUser,
		account:        a2aAccountControl,
		auth:           a2aAuthCallout,
		serviceAccount: a2aServiceAccountName(ns, sa),
		comment:        a2aOperatorIdentityComment,
		publish: []string{
			a2aDirectorySubjectPrefix + "*",
			"$JS.API.DIRECT.GET." + a2aDirectoryStream + "." + a2aDirectorySubjectPrefix + "*",
			a2aJSStreamInfoPrefix + a2aTopicsStateStream,
			a2aJSStreamUpdatePrefix + a2aTopicsStateStream,
		},
		subscribe: []string{"_INBOX." + a2aOperatorBusUser + ".>"},
	}
	// Unless schedules are off (A2A_AGENT_SCHEDULES=false, the switch that
	// skips registering the AgentSchedule reconciler), the operator is the schedule source on
	// attested trigger ingress (#5617): it submits a due run, asks after
	// the runs it started and stops one on request (#6052), and reads the
	// gateway's answers in its source's reply namespace. Nothing else holds
	// the schedule source.
	if a2aAgentSchedulesEnabled() {
		id.publish = append(id.publish, a2aTriggerScheduleSubmit, a2aTriggerScheduleStatus, a2aTriggerScheduleStop)
		id.subscribe = append(id.subscribe, a2aTriggerScheduleReplies)
	}
	// With a dispatcher, the operator also makes and removes the profiles'
	// shared durables on PROFILE_SUBMITS (agentprofile_durables.go), and it
	// is the only principal that can: nothing else holds a consumer verb on
	// that stream, so no one else can pull a profile's submissions or edit
	// its durable. Create carries the durable's filter in its subject, so it
	// is held to submission subjects. INFO and DELETE carry only the name;
	// the operator deletes only consumers carrying its held-delivery mark.
	if a2aDispatcherEnabled() {
		id.publish = append(id.publish,
			"$JS.API.CONSUMER.CREATE."+a2aProfileSubmitStream+".*."+a2aProfileSubmitPrefix+"*.*.*.*",
			"$JS.API.CONSUMER.INFO."+a2aProfileSubmitStream+".*",
			"$JS.API.CONSUMER.DELETE."+a2aProfileSubmitStream+".*",
		)
	}
	return id, ok
}

// a2aServiceAccountName spells a KSA the way the Kubernetes TokenReview API
// reports it, which is how the callout's map is keyed. Built here rather than
// in the map renderer so the operator and the callout cannot disagree about the
// format of the thing they are matching on.
func a2aServiceAccountName(namespace, name string) string {
	return "system:serviceaccount:" + namespace + ":" + name
}

// a2aIdentities returns every bus principal for this agent.
//
// Ordering is stable and meaningful: it is the order the map and the config are
// rendered in, so a diff of either is a diff of intent rather than of map
// iteration.
func a2aIdentities(agent *agentv1alpha1.PlatformAgent) []a2aIdentity {
	ns := agent.Namespace
	ids := []a2aIdentity{
		gatewayIdentity(agent, ns),
		provisionIdentity(agent, ns),
		kvCompactIdentity(agent, ns),
		sessionIdentity(agent, ns),
		agentIdentity(agent, ns),
		bridgeIdentity(),
		verifierIdentity(agent, ns),
	}
	// The watchers' trigger principal, only with
	// spec.harness.tuning.triage.watcherSubmit on (platformagent_triage_watchers.go).
	if triageWatcherSubmitEnabled(agent) {
		ids = append(ids, triageWatchersIdentity(agent, ns))
	}
	// The broker's session-credential revocation process
	// (credential_proxy_session_revocations.go), unless the broker's
	// ServiceAccount is another principal's.
	if id, ok := brokerBusIdentityFor(agent, ns); ok {
		ids = append(ids, id)
	}
	// The operator, when the manager was deployed knowing its own
	// ServiceAccount (agentprofile_identities.go). An install whose manager
	// lacks the downward-API variables renders no entry and publishes no
	// cards, rather than guessing a name.
	if op, ok := operatorIdentity(); ok {
		ids = append(ids, op)
	}
	// The bus migration's principal for the step it is in, while it runs.
	ids = append(ids, busMigrationIdentities(agent)...)
	return append(ids,
		seedIdentity(),
		withTriageWatchersBrowserDeny(agent, webIdentity()),
		consoleIdentity(),
		consoleMCPIdentity(),
		webConsoleBusIdentity(agent, ns),
		sysIdentity(),
	)
}

// gateway: task requester, chat-session supervisor, session-registry owner.
// Its supervisor publish is the task-supervisor wildcard, for the sessions it
// spawns: their names are minted per incarnation, one subject token each, so
// no static grant can list them. The profiles' supervisor subjects are the
// dispatcher's alone, and nats.conf denies the gateway each one by name
// (gatewayProfileSupervisorDeny, applied in renderA2AStaticUsers).
//
// The supervisor's terminal goes on `…supervisor`, the executor's events on
// `…events`, and the gateway holds publish on the first and not the second.
// Before the split it held `a2a.tasks.*.*.events`, which made every executor's
// subject two-writer: a session that terminated its own task wearing the
// gateway's `from` was indistinguishable on replay from the gateway declaring
// it dead. Now the subject says who wrote there and NATS enforces it at
// publish; `from` is checked for agreement by consumers, never trusted.
func gatewayIdentity(agent *agentv1alpha1.PlatformAgent, ns string) a2aIdentity {
	_ = ns
	// The JetStream API grant is a2aGatewayJetStreamGrants() rather than the
	// $JS.API.> this user shipped with: INFO, CONSUMER and DIRECT.GET on
	// TASKS and on its own session-registry bucket, by name and by verb
	// (#1666). Seed came off the wildcard in #1306 and worker in #1393; this
	// is the last holder, and the reason it was last is that it is static
	// rather than callout-issued, so it fell outside the sweep
	// a2aJetStreamSurfaceRationale below was written for -- not any argument
	// that the wildcard was right here. The argument for every verb it holds
	// and every verb it refuses is on a2aGatewayJetStreamGrants itself.
	publish := []string{
		"a2a.tasks.*.*.in",
		"a2a.tasks.*.*.supervisor",
		// A new task for an AgentProfile, on the profile's submission subject
		// with its tier and kind (spec-profiles-dispatch.md, "Addressing").
		// The gateway is the subject's one writer: the dispatcher reads it
		// through its durables, and no worker or session holds it.
		a2aProfileSubmitSubjects,
		// A stop for a profile task, the record the dispatcher reads in
		// place of the task's `…in` (addendum 9 on #3655). The gateway is its
		// one writer, and the dispatcher reads it by subject.
		a2aDispatchStopSubjects,
		// The session registry's data plane. The bucket is spelled here and
		// named by constant inside the grant function; the two are held
		// together by TestGatewayGrantNamesTheBucketItsDataPlaneWritesTo,
		// because a registry whose KV publishes and whose JetStream grants
		// name different buckets is an authorization failure at runtime with
		// a green suite.
		"$KV.session-state.>",
		// The kept 👍 and 👎 ratings (a2a/gateway/feedback.go), the bucket's
		// data plane; its JetStream grants are a2aGatewayJetStreamGrants'.
		"$KV.feedback.>",
		// One hashed key per chat person (a2a/gateway/people.go), the
		// bucket's data plane; its JetStream grants are a2aGatewayJetStreamGrants'.
		"$KV.people.>",
		// A schedule trigger's finished runs (a2a/gateway/scheduled_reports.go),
		// the bucket's data plane; its JetStream grants are a2aGatewayJetStreamGrants'.
		"$KV.SCHEDULED_REPORTS.>",
		// Each schedule's thread for a UTC day (a2a/gateway/schedule_threads.go),
		// the bucket's data plane; its JetStream grants are a2aGatewayJetStreamGrants'.
		"$KV.SCHEDULE_THREADS.>",
		// The home-channel threads its keyed notify posts opened
		// (a2a/gateway/notify_threads.go), the bucket's data plane; its
		// JetStream grants are a2aGatewayJetStreamGrants'.
		"$KV.NOTIFY_THREADS.>",
		// A schedule change awaiting its asker's confirm, the bucket's data
		// plane; its JetStream grants are a2aGatewayJetStreamGrants'.
		"$KV.SCHEDULE_PROPOSALS.>",
		// An event trigger's finished runs (a2a/gateway/event_reports.go),
		// the bucket's data plane; its JetStream grants are a2aGatewayJetStreamGrants'.
		"$KV.EVENT_REPORTS.>",
		// A schedule's and an event trigger's finished runs' steps, kept as
		// long as their reports, the buckets' data plane; their JetStream
		// grants are a2aGatewayJetStreamGrants'.
		"$KV.SCHEDULED_RUN_STEPS.>",
		"$KV.EVENT_RUN_STEPS.>",
		// Per-user and shared conversational memory notes (a2a/usermemory),
		// the bucket's data plane; its JetStream grants are a2aGatewayJetStreamGrants'.
		"$KV.user-memory.>",
		// The console adapter's notices (spec-chatops-gateway.md, "The
		// console adapter"): core NATS, one subject per conversation.
		"chat.console.*.out",
		// The answer to a chat.notify request (a2a/gateway/notify.go): the
		// first message posted and its thread, so the agent's next notify
		// can reply on it. A namespace of its own rather than the agent's
		// _INBOX, for the reason the verifier answers on a2a.cap.reply.>:
		// the agent reads its JetStream replies on that inbox, and a grant
		// reaching it would let the gateway forge them.
		a2aNotifyReplySubjects,
		// The capability the gateway mints for each task. One token after
		// `root`, which is the request id, so this is the whole minting
		// authority in one subject.
		//
		// Notably absent, and load-bearing: no read of any kind on `cap`, and
		// no publish under `cap.hop.>`. The gateway writes roots and cannot
		// read what it wrote, cannot read anyone else's, and cannot forge a
		// hop that claims to descend from one. The verifier is the only reader
		// (09 §4) and only a delegate writes a hop.
		//
		// A KV put is a plain publish to the key's own subject — the Minter
		// never binds the bucket, precisely so this grant does not have to
		// include a STREAM.INFO read.
		"$KV.cap.root.*",
		// The Home tab's board request (a2aBoardSubject): an empty body,
		// answered by the bridge on a2aBoardReplySubjects; or, with a body, a
		// board-health row's Retry or Drop, which the bridge relays to
		// session-kv. This grant being the gateway's alone is what keeps any
		// other principal from asking the bridge to act.
		a2aBoardSubject,
		// The answers to trigger submissions and status queries, in the
		// trigger reply namespace rather than a source's _INBOX, for the
		// reason a2aNotifyReplySubjects gives: a grant reaching the
		// source's inbox would let the gateway forge its JetStream replies.
		// The gateway answers only on the asking source's own prefix
		// (lib.ValidTriggerReplySubject).
		a2aTriggerReplySubjects,
		// A posted scheduled report to keep against its thread
		// (a2aIncidentSubject), answered by the bridge on
		// a2aIncidentReplySubjects. The bridge stores it only in a channel
		// this install's chat backend serves.
		a2aIncidentSubject,
		// A session turn's end (a2a/gateway/session_credential.go,
		// publishSessionTurnEnd): core NATS, outside a2a.*, read by the
		// broker's revocation process alone (brokerBusIdentity).
		// The gateway is its one writer, which is what makes an end on it
		// the gateway's.
		a2aSessionTurnEndSubject,
		// The answer to a session pod's ask for its turn's credential
		// (a2a/gateway/session_credential_fetch.go): the gateway is the one
		// writer, and the callout lets each pod read only its own
		// credential.session.turnreply.<pod>.>.
		a2aSessionTurnCredentialReplyWildcard,
		// The answer to the broker's schedule tool ask (cron epic #4685,
		// piece 4): the gateway is the one writer, and the broker identity
		// the one reader (brokerBusIdentity).
		a2aScheduleReplyWildcard,
		// The answer to a session pod's tool-call ask (a2a/lib/tool_rpc.go):
		// the gateway is the one writer, and the callout lets each pod read
		// only its own tools.session.reply.<pod>.*.
		a2aSessionToolReplyWildcard,
	}
	publish = append(publish, a2aGatewayJetStreamGrants()...)
	// The profile cards' start-up read (a2a/gateway/profiledir.go): the
	// directory's subject list, then a direct get per profile. The live half
	// is the a2a.agents.> subscription below. STREAM.INFO on DIRECTORY tells
	// the gateway the profile names its subscription already shows it.
	publish = append(publish,
		"$JS.API.STREAM.INFO."+a2aDirectoryStream,
		"$JS.API.DIRECT.GET."+a2aDirectoryStream+"."+a2aDirectorySubjectPrefix+"*",
	)
	publish = append(publish,
		"$JS.ACK.TASKS.>",
		"$JS.FC.>",
		"_INBOX.gateway.>",
		// The console read route's answers (#9208), in their own
		// namespace, which TRUSTED exports to CONSOLE: no principal names
		// another's inbox.
		a2aConsoleReplySubjects,
	)
	// The project memory query (a2a/gateway/project_recall.go): the
	// gateway asks it for a task it submits to the named project planner,
	// and its reply comes back on _INBOX.gateway.> (subscribed below) through
	// the service import. Only while the curator answers it
	// (a2aMemoryProjectImportLines) and a planner is named, so an install
	// that names none renders the grants it had. No other principal holds
	// it: the gateway is the subject's one asker.
	if gatewayAsksProjectMemory(agent) {
		publish = append(publish, a2aMemoryProjectSubject)
	}

	id := a2aIdentity{
		user:    a2aGatewayUser,
		account: a2aAccountControl,
		comment: "task requester, chat-session supervisor, session-registry owner.\n" +
			"STATIC, and this one is a sequencing fact rather than a property of\n" +
			"the gateway. It has a ServiceAccount and could authenticate with it\n" +
			"tomorrow; what it does not yet have is a client that presents a token\n" +
			"instead of a password, because the gateway program lands separately\n" +
			"from this render. Moving the identity before the program that uses it\n" +
			"would refuse the gateway at connect on every install.\n" +
			"Its $JS.API grant is scoped to what it emits, by name and by verb\n" +
			"(#1666): INFO, CONSUMER.CREATE, CONSUMER.MSG.NEXT and DIRECT.GET on\n" +
			"TASKS, and INFO, DIRECT.GET and consumer create/delete on\n" +
			"KV_session-state, its own registry, on KV_feedback, the kept\n" +
			"answer ratings, on KV_people, one hashed key per chat person, and on\n" +
			"KV_SCHEDULED_REPORTS and KV_EVENT_REPORTS, unattended runs' reports,\n" +
			"which the console's report channels list; INFO and DIRECT.GET on\n" +
			"KV_SCHEDULE_THREADS, a schedule's thread for the day, on\n" +
			"KV_NOTIFY_THREADS, the threads its keyed notify posts opened, and on\n" +
			"KV_SCHEDULE_PROPOSALS, a schedule proposal awaiting its confirm,\n" +
			"on KV_SCHEDULED_RUN_STEPS and KV_EVENT_RUN_STEPS, unattended\n" +
			"runs' steps, and on KV_user-memory, per-user and shared\n" +
			"conversational memory notes.\n" +
			"So no STREAM.DELETE, PURGE,\n" +
			"UPDATE or MSG.DELETE on any stream - one STREAM.DELETE.TASKS here\n" +
			"used to destroy every task's history and the five consumers on it -\n" +
			"no CONSUMER.DELETE on TASKS, nothing on DIRECTORY but its subject list\n" +
			"and a direct get on the card subjects, and nothing at all on the\n" +
			"topic streams or the runtime-state, cap and PROFILE_LEASES buckets.",
		auth:     a2aAuthStatic,
		credsKey: a2aGatewayPasswordKey,
		// $JS.ACK / $JS.FC.> are the delivery path's reply subjects: an
		// explicit ack is a publish to $JS.ACK.<stream>.<consumer>...,
		// and push flow control answers on $JS.FC.>. Without them a
		// consumer redelivers forever while TCP health stays green.
		//
		// The ack grant is scoped to the streams this user consumes with
		// explicit ack (the gateway-relay durable on TASKS; everything
		// else it reads is ordered/ack-none). An ack subject names a
		// stream and a CONSUMER, never the caller, so unscoped
		// $JS.ACK.> would let this user +TERM another principal's
		// in-flight delivery on ANY stream. Until #1666 that scoping
		// bought nothing: $JS.API.CONSUMER.DELETE.TASKS.* sat inside
		// the $JS.API.> beside it, so the consumer this ack grant
		// protects could be deleted outright.
		publish: publish,
		subscribe: []string{
			"a2a.tasks.*.*.events",
			"a2a.tasks.*.*.supervisor",
			// A profile task's supervisor subject in its profile form
			// (lib.ProfileSupervisorSubject, #5301): read only. The
			// gateway's publish grant stays five-token, so it can never
			// write one.
			"a2a.tasks.p.*.*.supervisor",
			"a2a.agents.>",
			"agents.hb.>",
			"$KV.session-state.>",
			"$KV.feedback.>",
			"$KV.people.>",
			"chat.console.*.in",
			a2aConsoleConfirmSubject,
			// The web console's read asks (#9208), from CONSOLE.
			a2aConsoleReadSubjects,
			// Proactive posts from the agent to the home channel, and a
			// card's report back to its conversation, one subject per backend.
			a2aNotifySubjectGchat,
			a2aNotifySubjectSlack,
			a2aNotifySubjectTeams,
			a2aNotifySubjectConsole,
			// The bridge's answer to a board request.
			a2aBoardReplySubjects,
			// Attested trigger ingress (#5617): every source's submissions,
			// status queries and stops (#6052). The callout binds a source's
			// subject to its ServiceAccount, so the subject token names the
			// caller, and the gateway answers a stop only for that source's
			// own recorded runs.
			a2aTriggerSubmitWildcard,
			a2aTriggerStatusWildcard,
			a2aTriggerStopSubjects,
			// The bridge's answer to an incident write.
			a2aIncidentReplySubjects,
			// Session pods' asks for their turn's credential (#7878). The
			// callout binds each pod to its own credential.session.turn.<pod>,
			// so the token names the caller.
			a2aSessionTurnCredentialAskWildcard,
			// The broker's schedule tool asks (cron epic #4685, piece 4),
			// one subject per calling pod. The broker identity is the one
			// writer (brokerBusIdentity).
			a2aScheduleAskWildcard,
			// Session pods' tool-call asks (a2a/lib/tool_rpc.go). The callout
			// binds each pod to its own tools.session.ask.<pod>, so the token
			// names the caller.
			a2aSessionToolAskWildcard,
			"_INBOX.gateway.>",
		},
		// Defence in depth rather than a live subtraction. This deny was
		// written when the gateway held `$JS.API.>`, which reached every
		// capability in flight; gke-labs#1666 replaced that wildcard with
		// a2aGatewayJetStreamGrants(), so nothing above reaches the cap
		// bucket and the pair denies nothing today. It stays because this
		// principal is the one that MINTS — it holds `$KV.cap.root.*`, so
		// a widening of its JetStream grants is the single most likely way
		// for read on the store to arrive by accident. Pinned by
		// TestGatewayHoldsNoWholesaleJetStreamAPI so that "it subtracts
		// nothing" cannot become the argument for deleting it. The second
		// half keeps it off the TASKS durables the provision Job pre-creates
		// (#4173), its own relay included: it binds that one.
		denyPublish:   withTasksFixedDurableDeny(capDenyPublish),
		denySubscribe: capDenySubscribe,
	}
	// The inject door's report route, read beside the console's, on an eval
	// install alone (nothing otherwise; a2aInjectNotifyGrants).
	id.subscribe = append(id.subscribe, a2aInjectNotifyGrants()...)
	// A scheduled script run's triage (#10779): publish on the triage
	// source's submit subject alone, and only where the install admits the
	// gateway's triage kind (the same switch renders it into
	// A2A_TRIGGER_EVENT_KINDS, triageWatchersGatewayEnv). The gateway is the
	// submission's own handler, so it holds no subscribe for an answer.
	if triageWatcherSubmitEnabled(agent) {
		id.publish = append(id.publish, a2aTriggerTriageSubmit)
	}
	return id
}

// The `agent` principal below is the correction of a claim this file used to
// make. It said there was none, that the platform agent's pod held the widest
// reach in the namespace on the shared `worker` credential, and that giving it
// a token-authenticated name of its own was "not this change". It is this
// change: agentIdentity keys on the agent pod's own ServiceAccount, and the
// grant list is the agent-side reader the render had always claimed
// (platformagent_manifests.go, the A2A bus block) and never had.

// a2aJetStreamSurfaceRationale, kept as prose rather than a symbol because it
// is the reason every principal in this file enumerates its JetStream API
// subjects one at a time instead of taking $JS.API.>. It was written for the
// callout principals, and the gateway above is what the omission cost: a
// static user, outside that sweep, holding the wildcard for as long as the
// rationale sat here saying why nothing should (#1666). Every principal
// enumerates now, callout-issued or not:
//
// A grant list is a capability surface for JetStream, not a read/write
// distinction. Subject permissions cannot see a request BODY, and a consumer's
// target stream and its delivery subject are both body fields. So $JS.API.>
// hands back everything the subject lists withhold — a push consumer on TASKS
// delivering into a subject the principal CAN subscribe to reads the whole task
// plane, and STREAM.DELETE destroys it. Both demonstrated live against the
// rendered config, and the same escape the web user's comment below records.

// provision: the operator-rendered Job that creates the streams, buckets and
// starter topics.
//
// Nothing on the task plane — a provisioner that can publish tasks is a
// provisioner that can impersonate the fabric. No ack grant at all: the only
// consumers it creates are the two fixed TASKS durables (#4173), which it never
// reads from, so provisioning is $JS.API requests and the starter topics are
// publishes, and nothing here ever acks.
func provisionIdentity(agent *agentv1alpha1.PlatformAgent, ns string) a2aIdentity {
	return a2aIdentity{
		user:           "provision",
		account:        a2aAccountControl,
		comment:        "creates the streams, buckets and starter topics; nothing on the task plane",
		auth:           a2aAuthCallout,
		serviceAccount: a2aServiceAccountName(ns, a2aProvisionServiceAccountName(agent)),
		// Enumerated per object, for the reason spelled out in
		// a2aJetStreamSurfaceRationale above: $JS.API.> would let this
		// principal create a
		// consumer that delivers TASKS into its own inbox, and delete any
		// stream on the bus. It provisions - it creates the six streams
		// and twelve buckets, idempotently, with an info-then-add - so it
		// needs CREATE and INFO on exactly those and nothing else. A KV
		// bucket is a stream named KV_<bucket>, which is why those appear
		// in stream form.
		//
		// Notably absent: STREAM.DELETE, STREAM.PURGE and the CONSUMER
		// surface beyond the two TASKS durables it pre-creates (#4173),
		// which it may read and create but not delete. A provisioner that
		// can delete what it created is a provisioner that can destroy the
		// audit substrate.
		publish: []string{
			"a2a.topics.agent.platform.upgrade-readiness",
			"a2a.topics.agent.platform.topology-skew",
			"a2a.topics.shared.blueprint",
			"a2a.topics.shared.annotations",
			"$JS.API.INFO",
			// The stream-name lookup, which is not optional for the way the
			// script is written. It provisions idempotently with
			// `stream info X || stream add X`, and on a fresh bus the CLI
			// answers a miss by trying to LIST the streams so it can offer a
			// choice. Without this grant that list is refused, so the info
			// call does not return not-found - it hangs to its deadline, once
			// per object, on the first run of every install, and logs a
			// timeout rather than the absence it actually found. Read-only,
			// and only over the account this principal already provisions.
			"$JS.API.STREAM.NAMES",
			"$JS.API.STREAM.LIST",
			"$JS.API.STREAM.CREATE.TASKS",
			"$JS.API.STREAM.CREATE.DIRECTORY",
			"$JS.API.STREAM.CREATE.TOPICS-STATE",
			"$JS.API.STREAM.CREATE.TOPICS-JOURNAL",
			"$JS.API.STREAM.CREATE.KV_runtime-state",
			"$JS.API.STREAM.CREATE.KV_session-state",
			"$JS.API.STREAM.CREATE.KV_cap",
			"$JS.API.STREAM.CREATE.KV_feedback",
			"$JS.API.STREAM.CREATE.KV_people",
			"$JS.API.STREAM.CREATE.KV_PROFILE_LEASES",
			"$JS.API.STREAM.CREATE.PROFILE_SUBMITS",
			"$JS.API.STREAM.CREATE.DISPATCH_STOPS",
			"$JS.API.STREAM.CREATE.KV_SCHEDULED_REPORTS",
			"$JS.API.STREAM.CREATE.KV_SCHEDULE_THREADS",
			"$JS.API.STREAM.CREATE.KV_NOTIFY_THREADS",
			"$JS.API.STREAM.CREATE.KV_SCHEDULE_PROPOSALS",
			"$JS.API.STREAM.CREATE.KV_EVENT_REPORTS",
			"$JS.API.STREAM.CREATE.KV_SCHEDULED_RUN_STEPS",
			"$JS.API.STREAM.CREATE.KV_EVENT_RUN_STEPS",
			"$JS.API.STREAM.CREATE.KV_user-memory",
			"$JS.API.STREAM.INFO.TASKS",
			"$JS.API.STREAM.INFO.DIRECTORY",
			"$JS.API.STREAM.INFO.TOPICS-STATE",
			"$JS.API.STREAM.INFO.TOPICS-JOURNAL",
			"$JS.API.STREAM.INFO.KV_runtime-state",
			"$JS.API.STREAM.INFO.KV_session-state",
			"$JS.API.STREAM.INFO.KV_cap",
			"$JS.API.STREAM.INFO.KV_feedback",
			"$JS.API.STREAM.INFO.KV_people",
			"$JS.API.STREAM.INFO.KV_PROFILE_LEASES",
			"$JS.API.STREAM.INFO.PROFILE_SUBMITS",
			"$JS.API.STREAM.INFO.DISPATCH_STOPS",
			"$JS.API.STREAM.INFO.KV_SCHEDULED_REPORTS",
			"$JS.API.STREAM.INFO.KV_SCHEDULE_THREADS",
			"$JS.API.STREAM.INFO.KV_NOTIFY_THREADS",
			"$JS.API.STREAM.INFO.KV_SCHEDULE_PROPOSALS",
			"$JS.API.STREAM.INFO.KV_EVENT_REPORTS",
			"$JS.API.STREAM.INFO.KV_SCHEDULED_RUN_STEPS",
			"$JS.API.STREAM.INFO.KV_EVENT_RUN_STEPS",
			"$JS.API.STREAM.INFO.KV_user-memory",
			// The two TASKS durables it makes (#4173), as natscli's consumer
			// add asks for them, 0.1.5 and 0.5.1 alike: INFO, then CREATE with
			// the filter token for one filter and without it for two. CREATE is
			// create-or-update, which is how the Job brings a durable an older
			// reader made to its settings. No delete, and no listing.
			"$JS.API.CONSUMER.INFO." + a2aTasksStream + "." + a2aGatewayRelayDurable,
			"$JS.API.CONSUMER.CREATE." + a2aTasksStream + "." + a2aGatewayRelayDurable,
			"$JS.API.CONSUMER.CREATE." + a2aTasksStream + "." + a2aGatewayRelayDurable + ".>",
			"$JS.API.CONSUMER.INFO." + a2aTasksStream + ".bridge-" + a2aBridgeAddressee,
			"$JS.API.CONSUMER.CREATE." + a2aTasksStream + ".bridge-" + a2aBridgeAddressee,
			"$JS.API.CONSUMER.CREATE." + a2aTasksStream + ".bridge-" + a2aBridgeAddressee + ".>",
			"_INBOX.provision.>",
		},
		subscribe: []string{
			"a2a.topics.>",
			"_INBOX.provision.>",
		},
	}
}

// kv-compact: the hourly Job that purges session-state's delete markers
// (platformagent_a2a_kv_compact.go), and nothing else.
//
// session-state keeps one message per key (history 1) and nothing ages out
// (no max age), and the gateway deletes keys as a matter of course - a
// task's, a door task's, a session's, a warm pod's - so every delete leaves a
// marker that stays until something purges it, and DiscardNew means the
// bucket refuses every write once markers fill it. The bus's nats 2.11 has a
// marker TTL, but turning it on can't be undone on a stream, so it waits
// until no release that might roll back runs 2.10 (#8031); until then the
// only bound is a filtered purge.
//
// Its own principal rather than a verb on provision or the gateway: provision
// creates every stream and holds no purge anywhere, which is what keeps it
// from destroying what it made, and the gateway writes the bucket and holds no
// purge either. What this principal can reach is exactly the compact.
//
// The grants are what the compact (internal/kvcompact, the operator binary's
// kv-compact) asks, measured against the rendered config on an embedded
// server (TestKVCompactCompactsSessionStateOnARealServer). It binds the bucket
// (STREAM.INFO), watches the whole bucket's last message per key, headers
// only, through an ordered push consumer (CONSUMER.CREATE with the bucket as
// the filter; the consumer's name is random, hence the wildcard), answers
// that consumer's flow control ($JS.FC), deletes it when the watch ends
// (CONSUMER.DELETE, any name for the same reason), and then purges each
// marker older than thirty minutes up to its own sequence (STREAM.PURGE).
//
// The residue, which subject permissions cannot take away:
//   - It could read every session-state value, the bounded copy of a task's
//     ask included: a consumer create can't be held to headers only (the
//     compact asks for headers only and reads no value).
//   - The purge's subject filter and keep count are request-body fields, so
//     it can purge the whole bucket, live keys included, not only markers.
//   - The consumer's deliver subject is a body field too, so its consumer
//     create carries the deliver-subject residue every consumer-create grant
//     on this bus does (spec-nats-deployment.md), and its delete reaches the
//     gateway's consumers on this bucket - ephemeral key listings and
//     watches, which end or re-create themselves.
//
// Nothing on any other stream, no topic, no account-level request.
//
// Spelled as literals, as provision's are, so the conformance reader
// (tests/conformance) reads the list exactly.
func kvCompactIdentity(agent *agentv1alpha1.PlatformAgent, ns string) a2aIdentity {
	return a2aIdentity{
		user:           a2aKVCompactUser,
		account:        a2aAccountControl,
		comment:        "the hourly session-state compact: purges the bucket's old delete markers; nothing on any other stream",
		auth:           a2aAuthCallout,
		serviceAccount: a2aServiceAccountName(ns, a2aKVCompactServiceAccountName(agent)),
		publish: []string{
			"$JS.API.STREAM.INFO.KV_session-state",
			"$JS.API.CONSUMER.CREATE.KV_session-state.*.$KV.session-state.>",
			"$JS.API.CONSUMER.DELETE.KV_session-state.*",
			"$JS.FC.KV_session-state.>",
			"$JS.API.STREAM.PURGE.KV_session-state",
			"_INBOX.kv-compact.>",
		},
		subscribe: []string{"_INBOX.kv-compact.>"},
	}
}

// session: one spawned session pod, per incarnation.
//
// This is the entry with no grants, and the empty lists are the point.
//
// Every session pod runs as this one ServiceAccount. That is deliberate: a KSA
// per conversation would be a credential-bearing API object created and reaped
// per chat, which is the orphan class the pod sweep just closed, in its most
// dangerous form. So the ServiceAccount cannot tell two sessions apart — and it
// does not have to. The spawner projects a token bound to the pod, TokenReview
// reports that pod's name and UID, and the callout builds the session's entire
// grant set from the attested name: its own events subject, its own three named
// consumers on TASKS, its own inbox, and nothing else.
//
// Why the grants are not written here and then narrowed. If this entry carried
// the real grants, then one code path that forgot to narrow — or one map edit by
// someone who did not know the code narrowed it — would hand every session pod
// the whole list at once. That is the shared `worker` credential reborn under a
// new name, and it would look correct in review. An entry that grants nothing
// on its own cannot be widened by editing the map: no claim, no grants, no
// connection. The callout refuses at parse if this entry ever gains a grant.
//
// What a reader of the live ConfigMap sees here is therefore an entry that
// appears to do nothing, and the comment beside it has to carry the whole
// explanation, because the grants cannot.
func sessionIdentity(agent *agentv1alpha1.PlatformAgent, ns string) a2aIdentity {
	return a2aIdentity{
		user:    "session",
		account: a2aAccountApp,
		comment: "one spawned session pod, per incarnation. Its grants are DERIVED, not listed: " +
			"every session runs as this one ServiceAccount, and the callout scopes each connection " +
			"to the pod the API server attested it was minted into - its own task's events, its own " +
			"three consumers, its own inbox. The empty lists here are load-bearing: an entry that " +
			"granted anything on its own could be widened by editing this map, which is how the " +
			"shared worker credential would come back.",
		auth:           a2aAuthCallout,
		serviceAccount: a2aServiceAccountName(ns, a2aSessionServiceAccountName(agent)),
		narrowing:      a2aNarrowingPod,
	}
}

// verifier: the only principal that reads the `cap` bucket.
//
// 09 §4 gives read to exactly one component and this is the entry that makes
// that true on the server rather than in a document. Three JetStream subjects
// and no fourth: bind the bucket, and get a message by sequence on either the
// direct-get path or the stream path. No CONSUMER surface — a consumer on
// KV_cap delivering into a subject this principal can subscribe to would be a
// live feed of every capability minted, which is the one thing the whole
// no-crypto scheme depends on nobody having.
//
// It answers on `a2a.cap.reply.>` rather than into callers' inboxes, and that
// is a deliberate narrowing of THIS entry: the caller set is every broker on
// the bus, so the grant could not be scoped to one inbox, and under _INBOX it
// would have covered `_INBOX.gateway.>` — where the gateway reads its
// JetStream replies. The verifier could have forged a stream acknowledgement
// to the component that creates streams. A namespace of its own costs one
// subscribe grant per caller and takes that away.
//
// CALLOUT, not static, and unlike the gateway there is no sequencing excuse
// to make: this program is new and presents a projected token from its first
// commit. The component that can read every capability in flight should not
// be reachable by whoever can read a Secret.
func verifierIdentity(agent *agentv1alpha1.PlatformAgent, ns string) a2aIdentity {
	return a2aIdentity{
		user:    a2aVerifierUser,
		account: a2aAccountControl,
		comment: "answers whether a capability permits a verb; the only principal with read on " +
			"the cap bucket (09 §4). No consumer surface: a consumer on KV_cap would be a " +
			"live feed of every capability in flight.",
		auth:           a2aAuthCallout,
		serviceAccount: a2aServiceAccountName(ns, a2aVerifierName(agent)),
		publish: []string{
			// The answer. Never into a caller's inbox; see above.
			"a2a.cap.reply.>",
			"$JS.API.STREAM.INFO.KV_cap",
			"$JS.API.DIRECT.GET.KV_cap",
			"$JS.API.STREAM.MSG.GET.KV_cap",
			"_INBOX." + a2aVerifierUser + ".>",
		},
		subscribe: []string{
			// One token: the caller, and the server is what makes
			// that token true. This is where the verifier's answer
			// to "who is asking" comes from.
			"a2a.cap.verify.*",
			"_INBOX." + a2aVerifierUser + ".>",
		},
	}
}

// a2aVerifierUser is the verifier's NATS user name, and therefore its inbox
// prefix. cmd/verifier spells the same constant; they must agree or every
// store read times out on a reply the grant does not cover.
const a2aVerifierUser = "verifier"

// agent: the platform agent container, on the blackboard and nowhere else.
//
// This is what the platform agent pod authenticates as since A5. It replaces
// half of `worker`: the operator used to render NATS_USER=worker and the
// worker-password SecretKeyRef straight into the agent container, so the
// widest-reach workload in the namespace held an executor credential for every
// addressee on the bus in order to run `a2a topics read`.
//
// Callout-authenticated, keyed on the agent pod's own ServiceAccount. That is
// the narrowing this file used to defer to "the change that moves the agent pod
// onto a projected token" — a2aBusTokenVolumeSource is mounted into the agent
// container now, and the CLI reads it through lib.WithKSAToken.
//
// The grant is the blackboard and the reply path, and deliberately nothing on
// the task plane: no publish on a2a.tasks.>, no subscribe on it, no consumer
// verb anywhere (see a2aAgentJetStreamGrants). An agent that wants work done by
// another agent asks the gateway, which is a task the gateway authors; it does
// not write another addressee's event stream itself.
//
// Keyed on gatewayServiceAccountName: the gateway Pod's own ServiceAccount, which
// the agent container holding the bus token runs as, and which the operator
// names. spec.security.serviceAccountName names the broker's identity, the one
// with the cloud binding, so an override there does not reach this map.
// validateA2AAuthMapIdentities still refuses two entries under one key
// ("duplicate serviceAccount"). TestPrincipalsAreDistinct holds the default
// render; TestAnOverriddenServiceAccountCannotMoveTheBusPrincipal holds the
// override.
func agentIdentity(agent *agentv1alpha1.PlatformAgent, ns string) a2aIdentity {
	publish := []string{
		"a2a.topics.agent.platform.upgrade-readiness",
		"a2a.topics.agent.platform.topology-skew",
		"a2a.topics.shared.blueprint",
		"a2a.topics.shared.annotations",
	}
	publish = append(publish, a2aAgentJetStreamGrants()...)
	// Proactive posts (alerts, cron findings, audit reports) to the chat home
	// channel, and a kanban card's report back to the conversation it was
	// filed in, through the gateway that holds the chat credential. Not the
	// task plane: a notify mints no capability and starts no executor, and
	// the gateway posts it to the home channel or to a conversation it holds a
	// live session record for, and nowhere else.
	publish = append(publish, a2aNotifySubjectGchat, a2aNotifySubjectSlack, a2aNotifySubjectTeams, a2aNotifySubjectConsole)
	// The inject door's report route, on an eval install alone (nothing
	// otherwise; a2aInjectNotifyGrants).
	publish = append(publish, a2aInjectNotifyGrants()...)
	publish = append(publish, "_INBOX."+a2aAgentBusUser+".>")

	return a2aIdentity{
		user:    a2aAgentBusUser,
		account: a2aAccountApp,
		auth:    a2aAuthCallout,
		// The gateway Pod's ServiceAccount: the agent container that holds the
		// bus token runs as it. Same grant as before the split, new principal.
		serviceAccount: a2aServiceAccountName(ns, gatewayServiceAccountName(agent)),
		comment: "the platform agent container. Reads the whole blackboard and writes four\n" +
			"topics on it. Beyond that, exactly two things: STREAM.INFO and DIRECT.GET on\n" +
			"the two TOPICS streams, which carry the blackboard and nothing else, and its\n" +
			"own reply inbox. No task plane either way, and no JetStream consumer verb\n" +
			"anywhere, so it cannot ask the server to deliver a stream. Replaced this\n" +
			"pod's share of the retired shared `worker` credential.",
		publish: publish,
		subscribe: []string{
			"a2a.topics.>",
			// The gateway's answers to its notifies.
			a2aNotifyReplySubjects,
			"_INBOX." + a2aAgentBusUser + ".>",
		},
	}
}

// curatorIdentity returns the NATS auth-callout entry for the curator pod,
// rendered when A2A_CURATOR=true. It holds no task-plane grants, no JetStream
// consumer-create verbs, and no publish grant on _INBOX.agent.>; replies to
// a2a.memory.query ride a2a.memory.reply.>, and replies to the project query
// ride the server-minted a2aServiceReplySubjects.
func curatorIdentity(agent *agentv1alpha1.PlatformAgent, ns string) a2aIdentity {
	publish := []string{
		"a2a.topics.shared.annotations",
		"a2a.topics.shared.blueprint",
	}
	publish = append(publish, a2aAgentJetStreamGrants()...)
	publish = append(publish, a2aMemoryReplySubjects, a2aServiceReplySubjects)
	publish = append(publish, "_INBOX."+a2aCuratorUser+".>")

	return a2aIdentity{
		user:           a2aCuratorUser,
		account:        a2aAccountApp,
		comment:        "the OKF memory curator: indexes learning outcomes into Hindsight, publishes blueprint digests, and answers memory queries on a2a.memory.reply.> and the project query on its server-minted reply, with no cluster or forge credentials",
		auth:           a2aAuthCallout,
		serviceAccount: a2aServiceAccountName(ns, a2aCuratorName(agent)),
		publish:        publish,
		subscribe: []string{
			"a2a.topics.shared.annotations",
			"a2a.topics.shared.blueprint",
			a2aCuratorOutcomesSubject,
			a2aMemoryQuerySubject,
			a2aMemoryProjectSubject,
			"_INBOX." + a2aCuratorUser + ".>",
		},
	}
}

// bridge: the Hermes bridge sidecar, executor for the `platform` addressee.
//
// The other half of `worker`. The bridge is a passthrough that makes the
// platform agent reachable on the bus: it consumes a2a.tasks.platform.*.in,
// runs Hermes as a subprocess, and publishes the result on
// a2a.tasks.platform.*.events (a2a/hermes-bridge/bridge.go).
//
// STATIC, and the reason is a property of the mechanism rather than a schedule.
// The bridge is a container in the AGENT pod — it execs the Hermes binary
// against the agent's profile state on the agent's PVC, so it cannot move to a
// pod of its own — and the callout resolves an identity from a ServiceAccount
// token, which the API server issues per pod. One pod is one ServiceAccount, so
// a token would give the bridge and the agent container the SAME entry: the
// union of a blackboard reader and a task-plane executor, which is `worker`
// again under a better name. A static password is what keeps them two
// principals.
//
// Not an absolute about tokens -- an absolute about the bus audience. The
// callout derives Narrowing from the pod, and a token for A2ABusTokenAudience
// is the pod's, so neither distinguishes two containers that share one. The
// callout's map is keyed on (ServiceAccount, audience), and an extra audience
// mounted into one container alone would, since the token then resolves to an
// entry of its own and no neighbour mounts its volume; that is the shape to reach for if the
// bridge ever needs a token before it leaves the pod. Nothing renders one for
// the bridge.
//
// Narrower than `worker` on the axis a subject grant can narrow, and NOT on the
// other one. Publishing task events is scoped to the one addressee the bridge
// serves rather than `a2a.tasks.*.*`, so it can no longer speak for a session
// pod's task. That narrowing is real and measured.
//
// Reading is not narrowed. The core subscribe is the `platform` inbound leg
// rather than `a2a.tasks.>`, but the JetStream half of the list reaches the
// whole stream by two routes a subject grant cannot scope:
// `$JS.API.DIRECT.GET.TASKS.>` takes the message subject as its trailing token,
// and CONSUMER.CREATE + MSG.NEXT carries filter_subject in the REQUEST BODY, so
// a consumer filtered on `a2a.tasks.>` is permitted by a grant that names only
// the stream. Both are in TestBridgeJetStreamGrantOnARealServer's allowed
// table, measured on the bridge's own addressee: what makes them unscoped is
// the shape of the two routes, not anything that test crosses -- its one
// cross-addressee row is the refused events WRITE. A holder of
// `bridge-password` can therefore drain every session's prompts off TASKS.
// Not a regression -- `worker` held the identical two grants -- and not
// closable by editing this list: what closes it is the bridge not holding
// CONSUMER.CREATE at all, which is a pre-created consumer per task (the stage-3
// dispatcher), the same answer the deliver_subject residue gets in
// a2aBridgeJetStreamGrants' comment.
//
// Dropped rather than carried across: `agents.hb.>`. Nothing in the tree
// publishes a heartbeat — a2a/docs/hermes-bridge.md says so — and the bridge is explicitly not the thing that would.
func bridgeIdentity() a2aIdentity {
	publish := []string{
		"a2a.tasks." + a2aBridgeAddressee + ".*.events",
		"$KV.runtime-state.>",
	}
	publish = append(publish, a2aBridgeJetStreamGrants()...)
	publish = append(publish,
		"$JS.ACK.TASKS.>",
		"$JS.FC.>",
		"_INBOX."+a2aBridgeUser+".>",
	)

	// The capability path, and the reason this static principal has one.
	//
	// The operator renders A2A_SPAWN_SESSIONS=true and renders
	// A2A_DEFAULT_ADDRESSEE from spec.harness.tuning.defaultRoute
	// (resolveA2ADefaultRoute): `platform` by default, `session` where the
	// field opts in and the TASKS stream has room for a session. On
	// `platform` every turn is addressed to a2aBridgeAddressee and executed by
	// the sidecar this principal belongs to; on `session` the bridge still
	// runs every turn addressed to `platform` by handle.
	// Without these two subjects the capability the gateway mints for those
	// tasks is read by nobody: minted, referenced, and never checked.
	//
	// The ask is ONE subject and the token on the end is the addressee, not
	// the user name. That is deliberate twice over. The verifier reads its
	// caller off that last token and compares it to the entry's delegate,
	// which the gateway set to the addressee; and a wildcard here would let
	// this credential ask in a session pod's name, converting the
	// verifier's identity check into a self-assertion — see the same
	// argument at length in a2a/authcallout/session.go.
	//
	// Deliberately NOT granted, for the same reason session pods are not
	// granted it: `$KV.cap.hop.<...>.*`. This executor never attenuates,
	// because it never delegates onward.
	publish = append(publish, "a2a.cap.verify."+a2aBridgeAddressee)
	// The answer to the gateway's board request (a2aBoardSubject), relayed
	// from session-kv's GET /v1/board, or its answer to a board-health
	// Retry or Drop (POST /v1/board/actions). The bridge
	// answers rather than the agent container because it already holds
	// session-kv's bearer. The trust boundary is the pod's, as for every
	// grant here: the agent's terminal can reach this password, so a board
	// it forged would show on the Home tab to the members the gateway admits,
	// and an outcome it forged on a tapped row; it cannot ask for a tap.
	publish = append(publish, a2aBoardReplySubjects)
	// The answer to the gateway's incident write (a2aIncidentSubject):
	// whether session-kv's POST /v1/incidents kept the report. The same
	// pod boundary as the board's answer: a forged answer misleads only
	// the gateway's log line.
	publish = append(publish, a2aIncidentReplySubjects)

	return a2aIdentity{
		user:     a2aBridgeUser,
		account:  a2aAccountApp,
		auth:     a2aAuthStatic,
		credsKey: a2aBridgePasswordKey,
		comment: "the Hermes bridge sidecar: executor for the `" + a2aBridgeAddressee + "` addressee only.\n" +
			"STATIC because it shares the agent pod, and a ServiceAccount token names a\n" +
			"pod rather than a container — a callout identity here would be the agent\n" +
			"container's grants and this one's added together, which is the credential\n" +
			"the retired `worker` user was. Its WRITE is narrowed to one addressee:\n" +
			"publishing another's events is refused. Its READ is not. The JetStream\n" +
			"grants below name the TASKS stream, and both DIRECT.GET and a consumer's\n" +
			"filter_subject reach every addressee on it, so a holder of this password\n" +
			"can read every session's prompts. `worker` held the identical two grants.",
		publish: publish,
		subscribe: []string{
			"a2a.tasks." + a2aBridgeAddressee + ".*.in",
			"$KV.runtime-state.>",
			"a2a.cap.reply." + a2aBridgeAddressee + ".>",
			// The gateway's board request.
			a2aBoardSubject,
			// The gateway's incident write.
			a2aIncidentSubject,
			"_INBOX." + a2aBridgeUser + ".>",
		},
		// Defence in depth rather than a live subtraction. This deny was
		// written against the old `worker` credential and its `$JS.API.>`;
		// A5 split that credential and scoped this half to
		// a2aBridgeJetStreamGrants(), so nothing above reaches the cap
		// bucket and the pair denies nothing today. It is here for the next
		// widening: see a2aCapBucketReadDeny, and the deny is pinned by
		// TestBridgeHoldsNoWholesaleJetStreamAPI so that "it subtracts
		// nothing" cannot become the argument for deleting it. The second
		// half keeps it off the TASKS durables the provision Job pre-creates
		// (#4173), its own intake included: it binds that one.
		denyPublish:   withTasksFixedDurableDeny(capDenyPublish),
		denySubscribe: capDenySubscribe,
	}
}

// seed: the hand-applied seed tooling, which writes the starter topic entries.
// There is deliberately no path to cite here — the manifest lives outside this
// repository, which is the whole of what follows.
//
// STATIC, and it is the legacy twin of the provision principal above: the same
// job, done by an object nothing in this repository renders. The darkness audit
// records it as the artifact nobody owns — referenced by no chart, no kustomize
// path, no Makefile target and no operator code, and it stays until someone
// deletes it by hand.
//
// It keeps its password because it is APPLIED rather than rendered. It exists on
// the demo install right now, so dropping its user from nats.conf would refuse
// it at connect the next time anyone re-ran it — a live break caused by a change
// that never touched the file, and one no test in this repository could have
// caught, because the file is not in this repository's render path at all. It
// goes away when the seed content becomes a render or ships with the gateway,
// which is an open question elsewhere and not this change's to answer.
func seedIdentity() a2aIdentity {
	// The JetStream API grant is a2aSeedJetStreamGrants() rather than the
	// $JS.API.> this user shipped with: CREATE and INFO on the streams the
	// provisioning names, plus account discovery, and nothing else. #1306
	// scoped it against the nats.conf template; A1 moved the subject lists
	// out of that template and into this list, so the scoping is carried
	// here by hand. The argument for every verb it holds and every verb it
	// refuses is on a2aSeedJetStreamGrants itself, and
	// TestSeedHoldsNoWholesaleJetStreamAPI pins the rendered result.
	publish := []string{
		"a2a.topics.agent.platform.upgrade-readiness",
		"a2a.topics.agent.platform.topology-skew",
		"a2a.topics.shared.blueprint",
		"a2a.topics.shared.annotations",
	}
	publish = append(publish, a2aSeedJetStreamGrants()...)
	publish = append(publish, "_INBOX.seed.>")

	return a2aIdentity{
		user:     "seed",
		account:  a2aAccountControl,
		auth:     a2aAuthStatic,
		credsKey: a2aSeedPasswordKey,
		comment: "hand-applied seed tooling. STATIC because it is applied rather than\n" +
			"rendered: it exists on installs today, and removing its user would refuse\n" +
			"it at connect the next time it ran. The rendered provisioner beside it\n" +
			"does the same job through the callout.\n" +
			"Its $JS.API grant is scoped to the streams that provisioning creates, by\n" +
			"name and by verb (#1306): CREATE and INFO on those and nothing else, so no\n" +
			"RESTORE, no MSG.DELETE or PURGE, no CONSUMER.CREATE and no STREAM.DELETE.\n" +
			"No ack grant either - seed creates no consumers, so one would be pure\n" +
			"unused capability to +TERM other principals' deliveries (the same deletion\n" +
			"the web user got).\n" +
			"Seed also reads no topics. \"a2a topics read\" is a stream API call\n" +
			"(GetLastMsgForSubject, so $JS.API.DIRECT.GET.<stream>.<subject> on these\n" +
			"streams, or STREAM.MSG.GET as the fallback) and the scoped grant below\n" +
			"refuses both. Nothing runs it as seed: the seed tooling does writes and\n" +
			"info checks only, and the a2a CLI runs in the agent pod as agent.",
		publish: publish,
		subscribe: []string{
			"a2a.topics.>",
			"_INBOX.seed.>",
		},
		// No deny, unlike gateway and worker. This principal PROVISIONS the
		// cap bucket, and a positional deny cannot tell
		// `STREAM.CREATE.KV_cap` from `STREAM.INFO.KV_cap` -- they sit at
		// the same depth. See the denyPublish field's comment for the full
		// argument, and for why nothing is given up by leaving it off.
	}
}

// web: the read surface, and one of the two users whose credential is
// published to a browser by design - console is the other, and unlike this
// one it can publish.
//
// STATIC, permanently. A browser holds no Kubernetes ServiceAccount token and
// there is no mechanism by which it could, so this principal can never move to
// the callout. It is not a residue awaiting a card; it is the shape of the
// thing. What the callout does change is that the credentials a browser is
// ever handed are now exactly these two, both static for the same reason.
//
// "Read-only" is not expressible as a subject list — subject permissions cannot
// see a request body, and JetStream puts the reach there — so the JS API grants
// are enumerated per stream rather than given as $JS.API.>, and there is no ack
// grant. The residues that enumeration cannot close (durability, ack policy and
// consumer names are body fields) are recorded in the deployment spec, and they
// are the ones the callout was expected to close for this user. It does not:
// they close with a separate account and an export/import, which stays open.
func webIdentity() a2aIdentity {
	return a2aIdentity{
		user:    "web",
		account: a2aAccountApp,
		comment: "the read surface, and one of the two credentials published to a\n" +
			"browser by design - console is the other. STATIC permanently: a browser holds no ServiceAccount token and\n" +
			"there is no mechanism by which it could. Read-only is not expressible as\n" +
			"a subject list - JetStream puts the reach in the request BODY - so the JS\n" +
			"API grants are enumerated per stream and there is no ack grant.",
		auth:     a2aAuthStatic,
		credsKey: a2aWebPasswordKey,
		publish: []string{
			"$JS.API.INFO",
			"$JS.API.STREAM.INFO.TASKS",
			"$JS.API.STREAM.INFO.DIRECTORY",
			"$JS.API.STREAM.INFO.TOPICS-STATE",
			"$JS.API.STREAM.INFO.TOPICS-JOURNAL",
			"$JS.API.CONSUMER.CREATE.TASKS.>",
			"$JS.API.CONSUMER.CREATE.DIRECTORY.>",
			"$JS.API.CONSUMER.CREATE.TOPICS-STATE.>",
			"$JS.API.CONSUMER.CREATE.TOPICS-JOURNAL.>",
			"$JS.API.CONSUMER.INFO.TASKS.*",
			"$JS.API.CONSUMER.INFO.DIRECTORY.*",
			"$JS.API.CONSUMER.INFO.TOPICS-STATE.*",
			"$JS.API.CONSUMER.INFO.TOPICS-JOURNAL.*",
			"$JS.API.CONSUMER.MSG.NEXT.TASKS.*",
			"$JS.API.CONSUMER.MSG.NEXT.DIRECTORY.*",
			"$JS.API.CONSUMER.MSG.NEXT.TOPICS-STATE.*",
			"$JS.API.CONSUMER.MSG.NEXT.TOPICS-JOURNAL.*",
			"_INBOX.web.>",
		},
		subscribe: []string{
			"a2a.>",
			"_INBOX.web.>",
		},
		// The one subtraction `a2a.>` needs, and it is not about
		// confidentiality.
		//
		// A NATS subscriber may join ANY queue group on a subject it is
		// permitted to subscribe to. `a2a.>` covers `a2a.cap.verify.*`,
		// which is the verifier's request subject, and the verifier scales
		// on queue group `cap-verifier` — so a holder of this password
		// could join that group and take a share of every verify request
		// in the install. It cannot answer them (it holds no publish under
		// `a2a.cap.reply.>`), which is worse rather than better: the
		// request is simply swallowed, the caller's Check times out, and a
		// timeout is a denial by design. A browser credential would have
		// been able to reject a proportion of every task on the bus.
		//
		// Denying the whole `a2a.cap.>` namespace rather than the verify
		// subject alone also takes away the reply traffic, which this
		// credential had no reason to see either. `a2a.dispatch.>` is
		// denied for the same reason: neither web nor console reads
		// dispatch offers, and an offer carries a pod-bound task
		// credential and per-offer nonce. The stop records
		// (`a2a.stop.>`) are no browser's either: each names a task being
		// cancelled.
		denySubscribe: a2aBrowserSubscribeDeny(),
		// Off the TASKS durables the provision Job pre-creates (#4173).
		denyPublish: withTasksFixedDurableDeny(nil),
	}
}

// a2aBrowserSubscribeDeny is what web, console and console-mcp may not read
// under their `a2a.>`: the verifier's subjects (see webIdentity), the
// dispatcher's hand-off, the stop records, and, with the curator on, every
// memory subject (a2aMemorySubjects): the shared query, its replies and the
// project query; and the curator's outcome topic (a2aCuratorOutcomesSubject).
// No browser asks, answers or reads on them. With the curator off nothing
// publishes there, and the list is unchanged, so those installs' bus config
// doesn't change.
func a2aBrowserSubscribeDeny() []string {
	// a2aConsoleSubjects: a console read ask carries the asking person's
	// login token and its answer that person's conversations (#9208), so no
	// principal that reads a2a.> may see either, the model-driven
	// console-mcp above all.
	deny := []string{"a2a.cap.>", "a2a.dispatch.>", a2aDispatchStopPrefix + ">", a2aConsoleSubjects}
	if a2aCuratorEnabled() {
		deny = append(deny, a2aMemorySubjects, a2aCuratorOutcomesSubject)
	}
	return deny
}

// console: the retired A2A console page's credential (#8701). nats.conf
// renders no login for it (consoleLoginWithheld); it stays in a2aIdentities
// so its name stays reserved. What follows describes the grants it carried,
// which an older release still renders after a rollback.
//
// It was the read surface plus narrow publishes: the inbound chat subject the
// gateway's console adapter subscribes, and the console confirmation subject.
//
// STATIC permanently, for web's reason: a browser holds no ServiceAccount
// token. What makes this credential a chat identity rather than a read
// credential is the grant on chat.console.*.in: only this user can reach
// that subject, so the gateway takes a frame there as coming from the
// principal nats:console with no mapping table in between (the same
// subject-derived identity every other writer on this bus has). One shared
// principal is the posture; the account split puts it in CONSOLE beside the
// MCP server, and does not make it one per person.
//
// The console holds no JetStream verb on any KV_* stream, STREAM.INFO
// included: STREAM.INFO accepts a subjects_filter in its request body and
// answers with one entry per matching subject, so {"subjects_filter":">"} on
// KV_session-state lists every key, which is every conversation and task id.
// There is no sizes-only route to grant, so the capacity tiles that wanted
// bucket sizes wait for one.
//
// On PROFILE_SUBMITS, the AgentProfile submissions, it holds DIRECT.GET and
// nothing else, so it can show a profile task's prompt by subject. No
// STREAM.INFO, for the subjects_filter reason above, and no consumer verb:
// the operator is the only principal that makes consumers there, so nothing
// a browser holds can pull a profile's queue.
func consoleIdentity() a2aIdentity {
	return a2aIdentity{
		user:    a2aConsoleConfUser,
		account: a2aAccountConsole,
		comment: "the web console: web's read surface plus chat.console.*.in and\n" +
			"chat.console.*.confirm, the gateway's console adapter's inbound subjects.\n" +
			"STATIC for web's reason. No JetStream verb on any KV_* stream: STREAM.INFO's\n" +
			"subjects_filter would list every key.",
		auth:     a2aAuthStatic,
		credsKey: a2aConsolePasswordKey,
		publish: []string{
			"$JS.API.INFO",
			"$JS.API.STREAM.INFO.TASKS",
			"$JS.API.STREAM.INFO.DIRECTORY",
			"$JS.API.STREAM.INFO.TOPICS-STATE",
			"$JS.API.STREAM.INFO.TOPICS-JOURNAL",
			"$JS.API.CONSUMER.CREATE.TASKS.>",
			"$JS.API.CONSUMER.CREATE.DIRECTORY.>",
			"$JS.API.CONSUMER.CREATE.TOPICS-STATE.>",
			"$JS.API.CONSUMER.CREATE.TOPICS-JOURNAL.>",
			"$JS.API.CONSUMER.INFO.TASKS.*",
			"$JS.API.CONSUMER.INFO.DIRECTORY.*",
			"$JS.API.CONSUMER.INFO.TOPICS-STATE.*",
			"$JS.API.CONSUMER.INFO.TOPICS-JOURNAL.*",
			"$JS.API.CONSUMER.MSG.NEXT.TASKS.*",
			"$JS.API.CONSUMER.MSG.NEXT.DIRECTORY.*",
			"$JS.API.CONSUMER.MSG.NEXT.TOPICS-STATE.*",
			"$JS.API.CONSUMER.MSG.NEXT.TOPICS-JOURNAL.*",
			"$JS.API.DIRECT.GET." + a2aProfileSubmitStream + ".>",
			"chat.console.*.in",
			a2aConsoleConfirmSubject,
			"_INBOX.console.>",
		},
		subscribe: []string{
			"a2a.>",
			"chat.console.*.out",
			"_INBOX.console.>",
		},
		// web's subtraction, for web's reason: `a2a.>` covers the
		// verifier's request subject, and any subscriber may join its
		// queue group and swallow a share of every verify request. This
		// password is handed to a browser too (console.go's /config.json).
		denySubscribe: a2aBrowserSubscribeDeny(),
		// Off the TASKS durables the provision Job pre-creates (#4173).
		denyPublish: withTasksFixedDurableDeny(nil),
	}
}

// console-mcp: the MCP server's bus principal (a2a/cmd/mcp).
//
// Separated from console so that its inbox prefix (_INBOX.console-mcp.>) and
// its publish surface are distinct from the browser's: it holds the console
// read surface and chat.console.*.in, and does not hold chat.console.*.confirm.
//
// STATIC, as the console credential it replaces for this server was: it
// authenticates with a password from the creds Secret. Moving it onto the
// callout with a projected token is not part of the account split.
func consoleMCPIdentity() a2aIdentity {
	return a2aIdentity{
		user:    a2aConsoleMCPUser,
		account: a2aAccountConsole,
		comment: "the MCP server (a2a/cmd/mcp): console's read surface and chat.console.*.in,\n" +
			"without chat.console.*.confirm, on its own password and inbox prefix.",
		auth:     a2aAuthStatic,
		credsKey: a2aConsoleMCPPasswordKey,
		publish: []string{
			"$JS.API.INFO",
			"$JS.API.STREAM.INFO.TASKS",
			"$JS.API.STREAM.INFO.DIRECTORY",
			"$JS.API.STREAM.INFO.TOPICS-STATE",
			"$JS.API.STREAM.INFO.TOPICS-JOURNAL",
			"$JS.API.CONSUMER.CREATE.TASKS.>",
			"$JS.API.CONSUMER.CREATE.DIRECTORY.>",
			"$JS.API.CONSUMER.CREATE.TOPICS-STATE.>",
			"$JS.API.CONSUMER.CREATE.TOPICS-JOURNAL.>",
			"$JS.API.CONSUMER.INFO.TASKS.*",
			"$JS.API.CONSUMER.INFO.DIRECTORY.*",
			"$JS.API.CONSUMER.INFO.TOPICS-STATE.*",
			"$JS.API.CONSUMER.INFO.TOPICS-JOURNAL.*",
			"$JS.API.CONSUMER.MSG.NEXT.TASKS.*",
			"$JS.API.CONSUMER.MSG.NEXT.DIRECTORY.*",
			"$JS.API.CONSUMER.MSG.NEXT.TOPICS-STATE.*",
			"$JS.API.CONSUMER.MSG.NEXT.TOPICS-JOURNAL.*",
			"$JS.API.DIRECT.GET." + a2aProfileSubmitStream + ".>",
			"chat.console.*.in",
			"_INBOX." + a2aConsoleMCPUser + ".>",
		},
		subscribe: []string{
			"a2a.>",
			"chat.console.*.out",
			"_INBOX." + a2aConsoleMCPUser + ".>",
		},
		denySubscribe: a2aBrowserSubscribeDeny(),
		// Off the TASKS durables the provision Job pre-creates (#4173).
		denyPublish: withTasksFixedDurableDeny(nil),
	}
}

// webConsoleServiceAccountName is the web console pod's ServiceAccount. The
// chart renders the console (charts/kube-agents/templates/web-console.yaml)
// and runs it as this name, derived from the agent's name so the operator can
// key the console's bus principal on it without a field of its own.
func webConsoleServiceAccountName(agent *agentv1alpha1.PlatformAgent) string {
	return agent.Name + "-web-console"
}

// web-console: the web console server's bus principal (#9208, step 1).
//
// CALLOUT, keyed on the console pod's own ServiceAccount: the server is a pod
// with a Kubernetes identity, so by this file's rule it holds no static
// password. It presents a token projected for the bus audience, which the API
// server will not accept, and the pod's default token, which the environment
// page uses against the API server, is not one the callout accepts. Anyone who
// can create a pod running as that ServiceAccount in the agent's namespace
// gets this principal: the same trust as creating a pod there.
//
// Publish-only on its two subjects, and subscribed to the gateway's answers
// (a2a.console.reply.>) and its own inbox. chat.console.*.in carries a console
// turn to the gateway's console adapter; a2a.console.read.> carries a read ask
// the gateway answers in a2a.console.reply.>. No a2a.> subscription and no
// JetStream or KV verb: the console reads conversations through the gateway,
// which bounds each read by the asker, never off the bus itself.
//
// The console reads the token when it dials the bus for console-door turns
// (webConsole.gatewayTurns, a2a/cmd/web-console/consoledoor.go); with that
// off the chart still mounts it, and nothing reads it.
func webConsoleBusIdentity(agent *agentv1alpha1.PlatformAgent, ns string) a2aIdentity {
	return a2aIdentity{
		user:    a2aWebConsoleBusUser,
		account: a2aAccountConsole,
		comment: "the web console server (a2a/cmd/web-console): console turns on chat.console.*.in and\n" +
			"read asks on a2a.console.read.>, answers on a2a.console.reply.>. No a2a.> subscription,\n" +
			"no JetStream or KV verb.",
		auth:           a2aAuthCallout,
		serviceAccount: a2aServiceAccountName(ns, webConsoleServiceAccountName(agent)),
		// Its own inbox in both lists, as every principal here holds it
		// (one inbox prefix per user): publishing there reaches only itself.
		publish: []string{
			"chat.console.*.in",
			a2aConsoleReadSubjects,
			"_INBOX." + a2aWebConsoleBusUser + ".>",
		},
		subscribe: []string{
			// The gateway's answers to its read asks (#9208 step 2).
			a2aConsoleReplySubjects,
			"_INBOX." + a2aWebConsoleBusUser + ".>",
		},
	}
}

// sys: human operators and monitoring in $SYS. No agent ever authenticates
// here.
//
// STATIC: the holder is a person with a port-forward or a scrape config, not a
// workload with a projected token. The callout service's own connection is a
// separate matter and is not this principal — see a2aCalloutServiceUser.
func sysIdentity() a2aIdentity {
	return a2aIdentity{
		user:    "sys",
		account: a2aAccountSys,
		comment: "human operators and monitoring. No agent ever authenticates here.\n" +
			"STATIC: the holder is a person with a port-forward or a scrape config.",
		auth:     a2aAuthStatic,
		credsKey: a2aSysPasswordKey,
	}
}

// calloutIdentities returns the principals the callout serves, in render order.
func calloutIdentities(agent *agentv1alpha1.PlatformAgent) []a2aIdentity {
	var out []a2aIdentity
	for _, id := range a2aIdentities(agent) {
		if id.auth == a2aAuthCallout {
			out = append(out, id)
		}
	}
	return out
}

// mappedIdentities are the principals with an entry in the callout's identity
// map, in render order: calloutIdentities, then the gateway's token entry.
func mappedIdentities(agent *agentv1alpha1.PlatformAgent) []a2aIdentity {
	return append(calloutIdentities(agent), gatewayCalloutEntry(agent))
}

// gatewayCalloutEntry is the gateway as the callout mints it, keyed on its
// own ServiceAccount (#5301). It is the one principal rendered twice, on
// purpose and for a bounded window: the static user stays in nats.conf (and in
// auth_users) so that a gateway on A2A_GATEWAY_BUS_AUTH=password, the default,
// connects exactly as before, and this entry is what a gateway on "token" is
// minted from. Rollback across the flip is therefore the flag, not a bus roll.
// The static user goes a release after the flip, and with it this exception.
//
// The grants are gatewayIdentity's, deny lists included: its consumer-create
// wildcard on TASKS is held off the pre-created durables only by a publish
// deny, and no narrower allow can say "any consumer name but these". The map
// render adds nats.conf's per-profile supervisor deny to it
// (withGatewayProfileDeny, from the same names), because the entry is live
// the moment it renders: a bus token for the gateway's ServiceAccount is
// minted from it whether or not the gateway presents one, and the dispatcher
// still writes profile terminals on the five-token subject. A JWT carries the
// deny of the map it was minted from, so a profile bound after a token-mode
// gateway connected is not in its deny until it reconnects; that is why the
// flip waits until no consumer folds the five-token profile form (the
// rollout order on #5301).
func gatewayCalloutEntry(agent *agentv1alpha1.PlatformAgent) a2aIdentity {
	id := gatewayIdentity(agent, agent.Namespace)
	id.auth = a2aAuthCallout
	id.credsKey = ""
	id.serviceAccount = a2aServiceAccountName(agent.Namespace, a2aGatewayName(agent))
	id.comment = "the gateway on A2A_GATEWAY_BUS_AUTH=token; its static user stays until a release after the flip"
	return id
}

// staticIdentities returns the principals that stay in nats.conf, in render
// order. Every one of them is listed in auth_users, which is what exempts it
// from the callout; a static user NOT in that list would be refused at connect
// by a callout that has never heard of it.
func staticIdentities(agent *agentv1alpha1.PlatformAgent) []a2aIdentity {
	var out []a2aIdentity
	for _, id := range a2aIdentities(agent) {
		if id.auth == a2aAuthStatic {
			out = append(out, id)
		}
	}
	return out
}
