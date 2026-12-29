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
	"strings"
	"testing"

	corev1 "k8s.io/api/core/v1"
	metav1 "k8s.io/apimachinery/pkg/apis/meta/v1"

	agentv1alpha1 "github.com/gke-labs/kube-agents/k8s-operator/api/v1alpha1"
)

func identityTestAgent() *agentv1alpha1.PlatformAgent {
	return &agentv1alpha1.PlatformAgent{
		ObjectMeta: metav1.ObjectMeta{Name: "agent", Namespace: "kubeagents-system"},
	}
}

// identityTestAgentWithTriageWatchers is identityTestAgent with
// spec.harness.tuning.triage.watcherSubmit on, so the set-wide properties
// below cover the principal only the switch renders.
func identityTestAgentWithTriageWatchers() *agentv1alpha1.PlatformAgent {
	agent := identityTestAgent()
	withTriageWatcherSubmit(agent, true)
	return agent
}

// The inbox trap, pinned. Push delivery and every JetStream API request come
// back on an inbox subject, each principal is granted only its own prefix, and
// the client sets that prefix from its user name. A principal whose subscribe
// list does not contain its own prefix authenticates, publishes, and then hangs
// on the first reply — found live twice in W6 (the provision Job could never
// succeed; no consumer could ever ack). This asserts the property rather than
// the spelling of any one grant.
func TestEveryPrincipalMaySubscribeToItsOwnInbox(t *testing.T) {
	for _, id := range a2aIdentities(identityTestAgentWithTriageWatchers()) {
		if id.account == a2aAccountSys {
			// $SYS holds no application inbox grants; its user is a
			// human with the system account's own privileges.
			continue
		}
		if id.narrowing != "" {
			// A narrowed principal's inbox grant is derived at mint
			// time from the claim the API server attested, not listed
			// here — and the callout refuses the whole map if it IS
			// listed, which would take every other principal down with
			// it. So the property this test exists for is asserted
			// where the derivation happens, against a real server:
			// a2a/authcallout, TestASessionReachesEverythingItsOwnWorkNeeds.
			// What is checkable here is the half that keeps the map
			// servable at all.
			if len(id.publish) > 0 || len(id.subscribe) > 0 {
				t.Errorf("%s narrows on %q but carries grants (%d publish, %d subscribe); the callout refuses a map like this outright",
					id.user, id.narrowing, len(id.publish), len(id.subscribe))
			}
			continue
		}
		want := "_INBOX." + id.user + ".>"
		if id.user == a2aBrokerBusUser {
			// Waits on no reply in its inbox: it publishes only the
			// schedule asks, answered in the schedule reply namespace, and
			// subscribes to the turn-end subject and that namespace,
			// pinned in TestTheBrokerIdentityHoldsTurnEndsAndScheduleAsksAlone.
			continue
		}
		if id.user == a2aTriageWatchersUser {
			// Waits on no reply in its inbox either: its submissions are
			// answered in the trigger reply namespace, pinned in
			// TestTheTriageWatchersEntryHoldsTheSubmitGrantsAlone.
			continue
		}
		if id.user == a2aAlertWebhookUser {
			// The same: its submissions are answered in the trigger reply
			// namespace, pinned in the same test.
			continue
		}
		if !slices.Contains(id.subscribe, want) {
			t.Errorf("%s: subscribe list lacks %q; every reply it waits on would time out", id.user, want)
		}
		if !slices.Contains(id.publish, want) {
			t.Errorf("%s: publish list lacks %q; it could not answer its own requests", id.user, want)
		}
	}
}

// No principal may hold another's inbox prefix. Without this the whole
// connect-time property leaks through the reply path: an agent that can
// subscribe to another's inbox reads what that principal's subject grants
// withheld.
func TestNoPrincipalHoldsAnotherPrincipalsInbox(t *testing.T) {
	ids := a2aIdentities(identityTestAgentWithTriageWatchers())
	for _, id := range ids {
		for _, other := range ids {
			if other.user == id.user {
				continue
			}
			foreign := "_INBOX." + other.user + ".>"
			if slices.Contains(id.subscribe, foreign) {
				t.Errorf("%s may subscribe to %s's inbox (%q)", id.user, other.user, foreign)
			}
		}
	}
}

func TestPrincipalsAreDistinct(t *testing.T) {
	seenUser := map[string]bool{}
	// Keyed as the callout keys its map: one ServiceAccount may hold an
	// entry for the bus audience and one per extra audience.
	type saAudience struct{ serviceAccount, audience string }
	seenSA := map[saAudience]bool{}
	for _, id := range a2aIdentities(identityTestAgentWithTriageWatchers()) {
		if seenUser[id.user] {
			t.Errorf("two principals share the NATS user %q", id.user)
		}
		seenUser[id.user] = true

		if id.auth != a2aAuthCallout {
			continue
		}
		// Two ServiceAccounts mapping to one user would re-create the
		// shared credential the callout exists to end, and the callout
		// refuses such a map outright — better to fail here than to
		// render a map the callout will reject at startup.
		key := saAudience{id.serviceAccount, id.audience}
		if seenSA[key] {
			t.Errorf("two principals share the ServiceAccount %q for audience %q", id.serviceAccount, id.audience)
		}
		seenSA[key] = true
	}
}

// Only the verifier may receive verify requests. A NATS subscriber may join
// any queue group on a subject it can subscribe to, so a principal whose grant
// covers `a2a.cap.verify.*` without a deny can join `cap-verifier` and swallow
// a share of every request, and the caller reads the timeout as a denial. The
// console copied web's `a2a.>` read surface before web gained its deny, and
// shipped without it.
//
// Both shapes of grant count: a wide one that covers the verify subject
// (`a2a.>`), and an exact one inside it (`a2a.cap.verify.platform`). NATS
// groups queue subscribers by name across patterns, so either joins.
func TestOnlyTheVerifierReceivesVerifyRequests(t *testing.T) {
	const verify = "a2a.cap.verify.*"
	// Overlap, not one-way matching: a grant with a wildcard in a middle token
	// (a2a.cap.*.platform) reaches verify subjects without matching either way.
	reaches := func(grant string) bool { return subjectPatternsOverlap(grant, verify) }
	// The operator's principal renders only with its namespace and
	// ServiceAccount set, which TestMain unsets; set them so it is checked too.
	t.Setenv(operatorNamespaceEnvVar, testOperatorNamespace)
	t.Setenv(operatorServiceAccountEnvVar, testOperatorSA)
	for _, id := range a2aIdentities(identityTestAgent()) {
		if id.user == a2aVerifierUser {
			continue
		}
		for _, grant := range id.subscribe {
			if !reaches(grant) {
				continue
			}
			// A deny counts only if it covers the verify pattern itself or the
			// whole grant. A literal deny such as a2a.cap.verify.probe filters
			// delivery of that one subject, and the principal could still
			// subscribe a2a.cap.verify.* and join the queue.
			denied := slices.ContainsFunc(id.denySubscribe, func(d string) bool {
				return subjectMatches(d, verify) || subjectMatches(d, grant)
			})
			if !denied {
				t.Errorf("%s can subscribe %s, which reaches %s, so it can join queue group %q; deny a2a.cap.> on its subscribe side",
					id.user, grant, verify, "cap-verifier")
			}
		}
	}
}

// Each auth mode owes different fields, and a principal carrying the wrong set
// renders into the wrong place: a callout principal with no ServiceAccount
// cannot be resolved, and a static one with no creds key renders a password of
// "" — a user anyone can log in as, which is W6 finding #9 in a new costume.
func TestEachPrincipalCarriesWhatItsAuthModeNeeds(t *testing.T) {
	for _, id := range a2aIdentities(identityTestAgent()) {
		switch id.auth {
		case a2aAuthCallout:
			if id.serviceAccount == "" {
				t.Errorf("%s authenticates by callout but names no ServiceAccount", id.user)
			}
			if !strings.HasPrefix(id.serviceAccount, "system:serviceaccount:") {
				t.Errorf("%s: ServiceAccount %q is not in the form TokenReview reports", id.user, id.serviceAccount)
			}
			if id.credsKey != "" {
				t.Errorf("%s authenticates by callout but also carries the creds key %q; it must have no shared secret at all", id.user, id.credsKey)
			}
		case a2aAuthStatic:
			if id.credsKey == "" {
				t.Errorf("%s authenticates statically but names no creds key; it would render an empty password", id.user)
			}
			if id.serviceAccount != "" {
				t.Errorf("%s authenticates statically but names a ServiceAccount", id.user)
			}
		}
		if id.account == "" {
			t.Errorf("%s names no account", id.user)
		}
	}
}

// Every static principal must be exempted from the callout, and the exemption
// list is built from exactly this set. A static user missing from auth_users is
// refused at connect by a callout that has never heard of it.
func TestStaticAndCalloutPrincipalsPartitionTheSet(t *testing.T) {
	agent := identityTestAgent()
	all := a2aIdentities(agent)
	static := staticIdentities(agent)
	callout := calloutIdentities(agent)

	if len(static)+len(callout) != len(all) {
		t.Fatalf("static (%d) + callout (%d) != all (%d); a principal is in neither render or both",
			len(static), len(callout), len(all))
	}
	for _, id := range static {
		if id.auth != a2aAuthStatic {
			t.Errorf("%s is in the static set with auth mode %v", id.user, id.auth)
		}
	}
	for _, id := range callout {
		if id.auth != a2aAuthCallout {
			t.Errorf("%s is in the callout set with auth mode %v", id.user, id.auth)
		}
	}
}

// The residue, asserted so it cannot grow quietly. Each of these has a reason
// recorded at its definition, and the reasons are not the same kind of thing:
// web can never present a ServiceAccount token because a browser has none;
// bridge has a ServiceAccount and still cannot use it, because it is a sidecar
// in the agent pod and a token names a pod rather than a container — a callout
// entry would hand it the agent container's grants as well, which is the union
// A5 broke up; sys is a human; gateway could move today but its client program lands
// separately from this render, so moving the identity first would refuse it at
// connect on every install; seed is applied rather than rendered, so
// dropping its user would break an object already running on installs today;
// and console is web's reason again -- a browser holds no ServiceAccount
// token -- with its writes narrowed to two subjects rather than widened
// into a second read credential; console-mcp is console's reason in a
// different shape: the MCP pod holds no ServiceAccount token (it never talks
// to the API server), and it is console less the confirm door. An eighth
// name here means someone added a principal without asking whether it could
// have an identity.
func TestTheStaticResidueIsExactlyTheOnesWithReasons(t *testing.T) {
	var got []string
	for _, id := range staticIdentities(identityTestAgent()) {
		got = append(got, id.user)
	}
	want := []string{"gateway", a2aBridgeUser, "seed", "web", "console", a2aConsoleMCPUser, "sys"}
	if !slices.Equal(got, want) {
		t.Errorf("static principals = %v, want %v.\nA new static principal needs a recorded reason it cannot present a ServiceAccount token, and a card that closes it if it can.", got, want)
	}
}

// The other half of the static-residue check, and the one that catches the
// opposite mistake: a principal declared on the callout that no workload can
// present a token for.
//
// An entry in the identity map is a grant on a ServiceAccount, live from the
// moment the map is served. If nothing renders an a2a-bus token for that
// account, the grant is not documentation of a future client — it is a standing
// authorization waiting for one, in the file that is supposed to record who
// actually authenticates. This file had exactly that before A5: an `agent`
// principal keyed on the platform agent's ServiceAccount whose only bus client
// was the Hermes bridge sidecar, authenticating as static `worker` — so the
// entry authorized nobody and was withdrawn. It is back, and the answer is real
// now: buildPodTemplateSpec mounts a2aBusTokenVolumeSource into the
// platform-agent container, and the `a2a` CLI reads it (a2a/cmd/a2a/main.go,
// connect).
//
// So the set is pinned by name rather than by shape. Adding a principal here
// means saying, at review, which rendered workload presents its token.
//
// Two of the three answer inside this module: a2aBusTokenVolumeSource and
// a2aBusTokenVolumeMount have two callers each -- buildPodTemplateSpec for
// `agent` and buildA2AProvisionJob for `provision` -- so a renderer that
// stopped projecting either token would fail a render assertion here.
//
// `session` is the one that does not. The workload that mounts its token is
// the session pod, and the gateway's spawner builds that pod
// (a2a/gateway/spawn.go), not the operator, so no assertion in this package can
// reach it. What holds it is tests/conformance's C1, which reads the spawner
// and this package's RBAC together for exactly that reason. If the spawner ever
// stops projecting the token, this test keeps passing and C1 is what fails.
func TestEveryCalloutPrincipalHasAClientThatCanPresentAToken(t *testing.T) {
	var got []string
	for _, id := range a2aIdentities(identityTestAgent()) {
		if id.auth == a2aAuthCallout {
			got = append(got, id.user)
		}
	}
	// The order is a2aIdentities' order. Each name has a workload that
	// mounts an a2a-bus token for the ServiceAccount the entry is keyed on:
	// the provisioning Job, through a2aBusTokenVolumeSource; a spawned
	// session pod, through the projection the gateway builds in
	// a2a/gateway/spawn.go; the platform agent container, which arrived when
	// the static `worker` credential was retired; and the capability verifier
	// Deployment, through a2aBusTokenVolumeSource again — asserted directly
	// rather than only promised, in
	// TestTheVerifierDeploymentPresentsTheTokenItsGrantsAreKeyedOn; the
	// session-state compact Job, through a2aBusTokenVolumeSource
	// (a2aKVCompactPodSpec); and the broker's revocation process, through
	// a2aBusTokenVolumeSource on the credential-proxy Deployment while it
	// verifies session credentials, asserted in
	// TestTheBrokerPresentsTheTokenTheRevocationPrincipalIsKeyedOn; and the
	// web console, which the chart renders (templates/web-console.yaml) with
	// the same projection, pinned to these constants by
	// tests/test_chart_web_console.py's WebConsoleBusTokenTest.
	want := []string{"provision", a2aKVCompactUser, "session", a2aAgentBusUser, "verifier", a2aBrokerBusUser, a2aWebConsoleBusUser}
	if !slices.Equal(got, want) {
		t.Errorf("callout principals = %v, want %v.\nA new callout principal needs a rendered workload that mounts an a2a-bus token for its ServiceAccount (a2aBusTokenVolumeSource / a2aBusTokenVolumeMount). Without one the entry authorizes nobody and misreports who authenticates.", got, want)
	}
}

// a2aTestCalloutKeys generates a real keypair set for render tests. Real rather
// than a fixture string: the server validates both key types and refuses to
// start on either being wrong, so a test rendering a placeholder would assert
// against a config the server would reject.
func a2aTestCalloutKeys(t *testing.T) *a2aCalloutKeys {
	t.Helper()
	keys, _, err := generateA2ACalloutKeys()
	if err != nil {
		t.Fatalf("generateA2ACalloutKeys: %v", err)
	}
	return keys
}

// TestOnlyTheseIdentitiesHoldTheBareJetStreamAPIGrant pins the sentence in
// renderA2ANATSConf's doc comment that names them.
//
// That sentence used to read "$JS.API.> on every app user is playground
// posture". It was a summary, nothing checked it, and it was wrong in both
// directions by the time anyone read it again: web has carried the enumerated
// per-stream subjects since before the callout existed, so "every" was never
// true, and provision moved to the callout, so the set changed underneath it.
// A comment that names a set is a comment that needs a test naming the same
// set, which is what this is. Seed came off the list the same way, in
// gke-labs#1306: its $JS.API grant is now a2aSeedJetStreamGrants(), CREATE and
// INFO on the streams provisioning names. Worker came off it in #1393, the same
// way, and A5 then split that list in two: a2aBridgeJetStreamGrants() on TASKS
// and the runtime-state bucket, a2aAgentJetStreamGrants() on the two topic
// streams and nothing else. Gateway was the last, and the narrowing #1666
// asked for took it: a2aGatewayJetStreamGrants(), the same verbs on TASKS and
// on the session registry it owns. The set is now EMPTY, which is the state
// this test exists to keep.
//
// An empty expectation is a weaker test than a named one, so read what still
// holds it up. The set being empty is asserted here and in
// renderA2ANATSConf's doc comment; what each principal may hold instead is
// TestEveryNATSUserGrantIsEnumeratedAndStreamScoped's table, which fails on a
// verb or a stream no row records, and the three per-user shape tests beside
// it. This one is the single sentence: nobody takes the whole API.
//
// Failing here means a principal has gained a bare $JS.API.> -- a principal
// that can create, delete or purge any stream and any consumer on the
// account, including another principal's. Three narrowings have now shown
// that the grant is never the only way to get the client working, so the bar
// for putting it back is an argument in that identity's own comment for why
// its call set cannot be enumerated, not a green suite.
func TestOnlyTheseIdentitiesHoldTheBareJetStreamAPIGrant(t *testing.T) {
	const bare = "$JS.API.>"
	var expected []string

	var got []string
	for _, id := range a2aIdentities(identityTestAgent()) {
		if slices.Contains(id.publish, bare) || slices.Contains(id.subscribe, bare) {
			got = append(got, id.user)
		}
	}
	slices.Sort(got)

	if !slices.Equal(got, expected) {
		t.Errorf("the set of identities holding a bare %s is %v, and renderA2ANATSConf's doc "+
			"comment says %v; correct whichever is wrong, and read this test's own comment "+
			"first because the two directions want opposite fixes", bare, got, expected)
	}
}

// The narrowed principal, pinned as data. Three things have to agree for a
// session to connect at all — the ServiceAccount the spawner names, the
// ServiceAccount the map is keyed on, and the narrowing the callout switches on
// — and they are rendered from three different places.
func TestTheSessionPrincipalIsNarrowedAndOtherwiseEmpty(t *testing.T) {
	agent := identityTestAgent()
	var session *a2aIdentity
	for _, id := range a2aIdentities(agent) {
		if id.user == "session" {
			cp := id
			session = &cp
		}
	}
	if session == nil {
		t.Fatal("no session principal is rendered; spawned pods would have no identity to present")
	}
	if session.auth != a2aAuthCallout {
		t.Error("the session principal does not authenticate by callout; a static session is the shared credential again")
	}
	if session.credsKey != "" {
		t.Errorf("the session principal carries creds key %q; no session may have a shared secret", session.credsKey)
	}
	if session.narrowing != a2aNarrowingPod {
		t.Errorf("session narrowing = %q, want %q", session.narrowing, a2aNarrowingPod)
	}
	if len(session.publish) != 0 || len(session.subscribe) != 0 {
		t.Errorf("the session principal carries grants: %v / %v", session.publish, session.subscribe)
	}
	// Keyed on the ServiceAccount the spawner will actually name.
	want := a2aServiceAccountName(agent.Namespace, a2aSessionServiceAccountName(agent))
	if session.serviceAccount != want {
		t.Errorf("session serviceAccount = %q, want %q", session.serviceAccount, want)
	}
}

// No session pod may be handed a shared static password again. This is the
// regression that gke-labs#1270 is about, asserted at the render.
//
// Written against any credsKey rather than against the one name it used to be:
// A5 retired `worker-password`, and a test that named it would have gone
// vacuous at that rename while still reporting a pass.
func TestNoSessionPrincipalSharesAStaticCredential(t *testing.T) {
	for _, id := range a2aIdentities(identityTestAgent()) {
		if id.user != "session" {
			continue
		}
		if id.credsKey != "" || id.auth != a2aAuthCallout {
			t.Fatalf("the session principal reads static credential %q (auth %v); it must be callout-issued", id.credsKey, id.auth)
		}
	}
}

// The task plane's writer sets, as the render grants them. Subject-derived
// identity is decision-grade on a subject exactly where the principals whose
// grants reach it are the ones the subject names, so this is asserted over
// every rendered principal's publish list with the same matcher the server
// applies, not over the one entry that changed.
//
//   - `…supervisor` has one writer, the gateway, which is the supervisor for
//     the chat sessions it spawns. The dispatcher's janitor inherits the token
//     at stage 3 and will appear here when it does.
//   - The gateway holds no publish on `…events`. The executor's subject has one
//     writer class, and a supervisor terminal there is exactly what a hostile
//     executor would forge.
//   - The gateway reads both, because its relay folds the pair.
//
// What is NOT asserted here, and why: that `…events` has no writer beyond the
// executor. That is a statement about the whole rendered principal set rather
// than about the supervisor split, and it is asserted in tests/conformance,
// where it was a known violation until this change retired `worker`. The
// bridge that inherits the static half publishes `…events` for its own
// addressee only, so it does not reach another addressee's.
func TestTheSupervisorSubjectHasExactlyOneWriterAndItIsNotAnEventsWriter(t *testing.T) {
	const (
		supervisorProbe = "a2a.tasks.chat-otter-1a2b.task-0001.supervisor"
		eventsProbe     = "a2a.tasks.chat-otter-1a2b.task-0001.events"
	)
	var supervisorWriters []string
	for _, id := range a2aIdentities(identityTestAgent()) {
		for _, grant := range id.publish {
			if subjectMatches(grant, supervisorProbe) {
				supervisorWriters = append(supervisorWriters, id.user)
				break
			}
		}
		if id.user != "gateway" {
			continue
		}
		for _, grant := range id.publish {
			if subjectMatches(grant, eventsProbe) {
				t.Errorf("the gateway's publish grant %q reaches an executor's events subject; the supervisor split moved its terminal off that subject", grant)
			}
		}
		for _, probe := range []string{supervisorProbe, eventsProbe} {
			if !slices.ContainsFunc(id.subscribe, func(grant string) bool { return subjectMatches(grant, probe) }) {
				t.Errorf("the gateway cannot subscribe to %s; its relay folds both task-event subjects", probe)
			}
		}
	}
	if !slices.Equal(supervisorWriters, []string{"gateway"}) {
		t.Errorf("principals whose publish grants reach %s: %v, want exactly [gateway]", supervisorProbe, supervisorWriters)
	}
}

// The `…events` writer-class check ships advisory and must be tightenable
// without a new gateway image, one retention window after an install takes
// the supervisor split. That makes the rendered env var the mechanism, so it
// is rendered explicitly at its default and honours the controller override.
func TestTheEventsWriterCheckIsTightenedByConfigNotByCode(t *testing.T) {
	agent := a2aTestAgent()
	strictEnv := func() *corev1.EnvVar {
		t.Helper()
		dep := buildA2AGatewayDeployment(agent)
		for i := range dep.Spec.Template.Spec.Containers[0].Env {
			if e := &dep.Spec.Template.Spec.Containers[0].Env[i]; e.Name == "A2A_STRICT_EVENTS_WRITER" {
				return e
			}
		}
		return nil
	}
	e := strictEnv()
	if e == nil {
		t.Fatal("the gateway Deployment does not render A2A_STRICT_EVENTS_WRITER; the advisory check has no flip")
	}
	if e.Value != "false" {
		t.Errorf("A2A_STRICT_EVENTS_WRITER defaults to %q, want \"false\" - a strict default refuses pre-split supervisor terminals", e.Value)
	}
	t.Setenv("A2A_STRICT_EVENTS_WRITER", "true")
	if got := strictEnv().Value; got != "true" {
		t.Errorf("the controller override did not reach the gateway: %q", got)
	}
	// Anything that is not exactly "true" relaxes rather than tightens.
	t.Setenv("A2A_STRICT_EVENTS_WRITER", "TRUE")
	if got := strictEnv().Value; got != "false" {
		t.Errorf("a near-miss value tightened the check: %q", got)
	}
}

// The card stop (gke-labs#3263) is opt-in per install: rendered explicitly
// off, turned on by the controller's own A2A_CARD_STOP=true and nothing
// else, with its wait beside it at the gateway's default.
func TestTheCardStopIsOptInThroughTheOperator(t *testing.T) {
	agent := a2aTestAgent()
	gatewayEnv := func() map[string]corev1.EnvVar {
		t.Helper()
		env := map[string]corev1.EnvVar{}
		for _, e := range buildA2AGatewayDeployment(agent).Spec.Template.Spec.Containers[0].Env {
			env[e.Name] = e
		}
		return env
	}
	env := gatewayEnv()
	e, ok := env["A2A_CARD_STOP"]
	if !ok {
		t.Fatal("the gateway Deployment does not render A2A_CARD_STOP; the card stop has no switch")
	}
	if e.Value != "false" {
		t.Errorf("A2A_CARD_STOP defaults to %q, want \"false\": the control needs images that answer it", e.Value)
	}
	if got := env["A2A_CARD_STOP_TIMEOUT"].Value; got != "75s" {
		t.Errorf("A2A_CARD_STOP_TIMEOUT = %q, want the gateway's default 75s", got)
	}
	t.Setenv("A2A_CARD_STOP", "true")
	if got := gatewayEnv()["A2A_CARD_STOP"].Value; got != "true" {
		t.Errorf("the controller override did not reach the gateway: %q", got)
	}
	for _, near := range []string{"TRUE", "1", "yes"} {
		t.Setenv("A2A_CARD_STOP", near)
		if got := gatewayEnv()["A2A_CARD_STOP"].Value; got != "false" {
			t.Errorf("A2A_CARD_STOP=%q armed the card stop: %q", near, got)
		}
	}
}

// The delegation rounds a profile task may use (#6789) render onto the
// gateway explicitly at 1, the only value supported, whatever the operator
// carries; any other value on the operator is refused by name, saying rounds
// above 1 are not supported yet when it is one.
func TestTheDelegationRoundsRenderAtOneAndAnythingElseIsRefused(t *testing.T) {
	agent := a2aTestAgent()
	rounds := func() (corev1.EnvVar, bool) {
		t.Helper()
		for _, e := range buildA2AGatewayDeployment(agent).Spec.Template.Spec.Containers[0].Env {
			if e.Name == "A2A_DELEGATION_ROUNDS_MAX" {
				return e, true
			}
		}
		return corev1.EnvVar{}, false
	}
	for _, set := range []string{"", "1", " 1 "} {
		t.Setenv("A2A_DELEGATION_ROUNDS_MAX", set)
		if e, ok := rounds(); !ok || e.Value != "1" {
			t.Errorf("operator %q: gateway renders %+v (%v), want A2A_DELEGATION_ROUNDS_MAX=1", set, e, ok)
		}
		if err := ValidateA2ADelegationRoundsMax(); err != nil {
			t.Errorf("operator %q refused: %v", set, err)
		}
	}
	for _, tc := range []struct{ set, want string }{
		{"2", "rounds above 1 are not supported yet"},
		{"16", "rounds above 1 are not supported yet"},
		{"0", "need an integer"},
		{"-1", "need an integer"},
		{"junk", "need an integer"},
	} {
		t.Setenv("A2A_DELEGATION_ROUNDS_MAX", tc.set)
		if e, ok := rounds(); !ok || e.Value != "1" {
			t.Errorf("operator %q: gateway renders %+v (%v), want 1", tc.set, e, ok)
		}
		err := ValidateA2ADelegationRoundsMax()
		if err == nil || !strings.Contains(err.Error(), "A2A_DELEGATION_ROUNDS_MAX") || !strings.Contains(err.Error(), tc.want) {
			t.Errorf("operator %q: err %v, want one naming the variable and %q", tc.set, err, tc.want)
		}
	}
}

// The credential A5 retired, refused by name at the render.
//
// Three routes could bring it back and two of them would be quiet. A
// `worker-password` key in a2aCredsKeys puts the password back in the Secret
// with nothing reading it; an identity named `worker` puts the user back in
// nats.conf or in the map; and either one alone becomes a working shared
// credential the moment the other appears. So all three are checked, and
// against the strings rather than against a deleted symbol — a deleted symbol
// is exactly what a re-add restores.
func TestTheWorkerCredentialIsGone(t *testing.T) {
	agent := identityTestAgent()
	for _, id := range a2aIdentities(agent) {
		if id.user == "worker" {
			t.Errorf("the `worker` principal is back in the identity list; A5 split it into %q and %q", a2aAgentBusUser, a2aBridgeUser)
		}
		if id.credsKey == "worker-password" {
			t.Errorf("%s reads worker-password; that key is retired", id.user)
		}
	}
	if slices.Contains(a2aCredsKeys, "worker-password") {
		t.Error("worker-password is back in a2aCredsKeys; the operator would mint a password nothing authenticates with")
	}

	conf := string(buildA2ANATSConfigSecret(agent, a2aTestCreds(), a2aTestCalloutKeys(t), nil).Data["nats.conf"])
	if strings.Contains(conf, "user: worker") {
		t.Error("the rendered nats.conf still declares a `worker` user")
	}
	if strings.Contains(renderA2AAuthUsers(agent), "worker") {
		t.Error("`worker` is still in the auth_users exemption; the callout would be bypassed for a name with no user block")
	}
}

// Two identities on one ServiceAccount is one identity, and the map decides
// which -- the callout indexes its entries by ServiceAccount, so the loser is
// silently unreachable and the winner's grants are what both workloads get.
// The collision is not even symmetric: the session entry is narrowed and the
// agent entry is not, so whichever wins, one workload runs on grants derived
// for the other.
//
// The default agent's accounts are distinct by construction, and a future
// identity copied in with someone else's serviceAccount needs no test of its
// own here: validateA2AAuthMapIdentities refuses a duplicate at render, and
// TestRenderedAuthMapCarriesEveryCalloutPrincipalAndNoStaticOne renders the
// default agent and fails on the error. This test is for the case neither of
// those reaches from a default CR -- the one a user can cause today.
//
// spec.security.serviceAccountName used to set the agent pod's account, and with
// it this map's `agent` key; pointing it at the session pod's account was caught
// only by validateA2AAuthMap. It now names the broker's account alone: the
// gateway runs as an operator-named account, the webhook refuses an override that
// names any account the operator mints, and the test below holds that the
// override cannot move the bus principal.
// TestAnOverriddenServiceAccountCannotMoveTheBusPrincipal: the `agent`
// identity is keyed on the gateway Pod's own ServiceAccount, which the operator
// names. spec.security.serviceAccountName names the broker's identity, and an
// override there, even one that collides with another principal's account,
// cannot re-key the bus map or collide in it.
func TestAnOverriddenServiceAccountCannotMoveTheBusPrincipal(t *testing.T) {
	agent := identityTestAgent()
	agent.Spec.Security = &agentv1alpha1.SecuritySpec{ServiceAccountName: a2aSessionServiceAccountName(agent)}

	var agentSA string
	for _, id := range a2aIdentities(agent) {
		if id.user == a2aAgentBusUser {
			agentSA = id.serviceAccount
		}
	}
	if want := a2aServiceAccountName(agent.Namespace, gatewayServiceAccountName(agent)); agentSA != want {
		t.Fatalf("the `agent` identity is keyed on %q, want the gateway's own %q", agentSA, want)
	}
	if _, _, err := buildA2AAuthMapConfigMaps(agent, nil, nil); err != nil {
		t.Errorf("an override of the broker's ServiceAccount broke the bus map: %v", err)
	}
}

// TestNoA2AIdentityDeniesWhatItDoesNotFirstAllow is the guard renderA2APermission
// names, and it exists because a deny list without an allow beside it doesn't
// narrow the principal the way its author meant. For a static principal that is
// silent: nothing fails, logs, or changes the rendered config in a way a reader
// would notice. For a callout principal it is loud, a refused map, but still
// not what was meant.
//
//  1. STATIC principals. renderA2APermission renders a direction with no allow
//     entries as `deny = [">"]` and drops the author's deny list on the floor.
//     That is the safe reading -- no allow means nothing is allowed -- and it
//     is deliberate: an absent key would be read as unrestricted, because
//     nats-server builds Permissions.Subscribe only when the key is there and
//     the check passes on nil. But it is still not what the author wrote. A
//     deny without an allow beside it does not narrow the principal to
//     "everything but these"; it denies the direction outright, and the names
//     in the deny list never reach the server. Silently stricter, and the
//     author's intent is gone either way.
//
//     renderA2AStaticUser has the same shape one level up: it writes no
//     permissions block at all unless publish or subscribe is non-empty, so an
//     identity carrying only denies authenticates unrestricted in BOTH
//     directions. That path is the $SYS exemption working as intended and is
//     why the check below is on the identity table rather than on the block.
//
//  2. CALLOUT principals. Since #5301 renderA2AAuthMap carries a callout
//     identity's denies into its map grants, and the callout writes them into
//     the minted JWT. But it refuses an entry whose allow side is empty
//     whatever it denies (the server reads an empty allow as unrestricted), so
//     a deny without an allow beside it fails the whole map, which is louder
//     but still not what the author meant.
//
// Neither is live today: the deny lists in the table (gateway, bridge, web,
// console) sit on principals with allows in the same direction, which is the
// case that renders correctly. The point is that nothing stops the next
// one. Every deny in this table is an operator-authored constant --
// capDenyPublish, capDenySubscribe, and web's and console's literals -- so this
// test sees all of them, which is what makes a test the right place for the
// check. If a deny list ever becomes CR-derived, a passing test here stops
// meaning anything and the refusal has to move into the render.
//
// Case 1 was a security hole on the branch this test arrived on, where the
// render returned "" and widened the direction. The deny-of-">" closed that.
// The test is kept because the authoring mistake outlived the hole: a deny
// nobody reads is still a deny nobody gets.
//
// Some of these denies subtract nothing from their current allow lists and
// say so in their own comments; they are kept as defence against a future
// widening. That is exactly the situation this test protects -- a deny whose
// value is entirely prospective is the one most likely to be moved, copied, or
// paired with a rewritten allow list without anyone re-reading how it renders.
func TestNoA2AIdentityDeniesWhatItDoesNotFirstAllow(t *testing.T) {
	agent := identityTestAgent()

	// Precondition. If the table stops carrying denies -- or this stops
	// finding them -- every assertion below passes over an empty set and the
	// guard is gone without a failure. The check is that it is not zero, so
	// adding another does not need an edit here.
	denies := 0
	for _, id := range a2aIdentities(agent) {
		denies += len(id.denyPublish) + len(id.denySubscribe)
	}
	if denies == 0 {
		t.Fatal("no identity in the table carries a deny list: either the denies were removed, in which " +
			"case delete this test with them, or a2aIdentities no longer reaches them and this test " +
			"measures nothing")
	}

	// The gateway's map entry too (gatewayCalloutEntry, #5301): the one
	// callout principal that carries denies, and only in the map.
	for _, id := range append(a2aIdentities(agent), gatewayCalloutEntry(agent)) {
		for _, d := range []struct {
			kind  string
			allow []string
			deny  []string
		}{
			{"publish", id.publish, id.denyPublish},
			{"subscribe", id.subscribe, id.denySubscribe},
		} {
			if len(d.deny) == 0 {
				continue
			}
			if id.auth == a2aAuthCallout && id.narrowing != "" {
				t.Errorf("callout principal %q narrows on %q and carries a %s deny %v: a narrowed entry's grants "+
					"are derived and may carry none, so the map is refused", id.user, id.narrowing, d.kind, d.deny)
				continue
			}
			if id.auth == a2aAuthCallout && len(d.allow) == 0 {
				t.Errorf("callout principal %q carries a %s deny %v with no %s allow: the callout refuses "+
					"an entry with an empty allow side, so this fails the whole map", id.user, d.kind, d.deny, d.kind)
				continue
			}
			if len(d.allow) == 0 {
				t.Errorf("static principal %q carries a %s deny %v with no %s allow: renderA2APermission "+
					"renders nothing for that direction, and nats-server reads the missing key as "+
					"unrestricted -- this widens the principal instead of narrowing it", id.user, d.kind, d.deny, d.kind)
			}
		}
	}
}
