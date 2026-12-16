package authcallout

import (
	"os"
	"slices"
	"testing"

	"github.com/gke-labs/kube-agents/a2a/lib"
)

// The other half of the cross-module contract.
//
// The operator renders the identity map and this package parses it, and the two
// live in Go modules that cannot import each other — so the shape of the JSON
// is the only thing holding them together, and nothing about a rename on one
// side would fail to compile on the other. The operator's test writes this
// fixture from its real render
// (k8s-operator/internal/controller/platformagent_a2a_authmap_test.go,
// regenerate with -update); this one parses it with the production parser,
// unknown fields refused.
//
// So the failure a renamed field produces is: the operator's own test rewrites
// the fixture, and this test fails on the next run with a decode error naming
// the field. That is the whole point — the alternative is a callout that starts,
// refuses the map at runtime, and takes the fabric dark to new connections.
const fixturePath = "testdata/rendered-identity-map.json"

func TestTheOperatorsRenderedMapParses(t *testing.T) {
	t.Parallel()
	raw, err := os.ReadFile(fixturePath)
	if err != nil {
		t.Fatalf("reading the operator's rendered map: %v", err)
	}

	m, err := ParseIdentityMap(raw)
	if err != nil {
		t.Fatalf("the operator's rendered map does not parse: %v\n"+
			"The two modules' view of the identity map has diverged. The operator's shape is in\n"+
			"k8s-operator/internal/controller/platformagent_a2a_authmap.go; this package's is in identitymap.go.", err)
	}

	if m.Version == "" {
		t.Error("the rendered map carries no version; BusCredentialsReady has nothing to compare")
	}
	if len(m.Identities) == 0 {
		t.Fatal("the rendered map serves no identities")
	}

	// The principals the operator renders for the callout. This is a
	// deliberate duplicate of the operator's list: if the two disagree, one
	// of them changed without the other being considered, and for this
	// particular list that means a workload either lost its grants or
	// silently gained some.
	//
	// Four names: the provisioning Job, the session pod, the platform agent
	// container (which arrived when the static `worker` credential was
	// retired), and the capability verifier Deployment. Each has a rendered
	// workload that mounts an a2a-bus token.
	//
	// The Hermes bridge sidecar is deliberately NOT here. The callout keys on
	// the ServiceAccount TokenReview returns and the token's audience; the
	// sidecar shares the agent pod's ServiceAccount, so a token for the bus
	// audience would resolve it to the `agent` entry below and hand each of
	// them the union of the two grant sets — `worker` reborn under a new
	// name. A principal of its own would need an audience projected into the
	// sidecar alone, which nothing renders for it. The bridge stays a static
	// principal for that reason, and the static-residue check below is what
	// holds it there.
	//
	// `verifier` is the one entry here whose grants include a read that no
	// other principal on the bus holds, so its arrival or departure from this
	// list is worth a deliberate edit rather than a fixture regeneration.
	// `dispatcher`, the AgentProfile dispatcher, which the operator renders by
	// default: its grants name each profile durable it reads on PROFILE_SUBMITS.
	//
	// `gateway` is its token entry (#5301), rendered beside its static user
	// for a bounded window: the gateway's A2A_GATEWAY_BUS_AUTH picks the
	// password or the token, so the two are keyed apart and neither path
	// can be taken by the other's credential. Its static user goes a
	// release after the flip; this entry stays.
	//
	// `kv-compact`, the hourly session-state compact Job: the one principal
	// holding a purge, on that one bucket.
	// `broker` is the credential broker's one bus identity,
	// keyed on the broker's ServiceAccount: its revocation process
	// subscribes to session turn ends, and the schedule relay publishes on
	// credential.schedule.ask.* and reads credential.schedule.reply.>
	// (TestOnlyTheGatewayReachesTheBrokerPrincipal,
	// TestTheBrokerAsksTheGatewayOnTheScheduleSubjectAlone).
	// `web-console` is the web console server's (#9208), keyed on the console
	// pod's ServiceAccount, in CONSOLE: a console turn, a read request to the
	// gateway and its own inbox, and no read of the bus.
	want := map[string]bool{"provision": true, "kv-compact": true, "session": true, "agent": true, "verifier": true, "dispatcher": true, "gateway": true, "broker": true, "web-console": true}
	for _, id := range m.Identities {
		if !want[id.User] {
			t.Errorf("the operator renders a principal this package did not expect: %q", id.User)
		}
		delete(want, id.User)
	}
	for user := range want {
		t.Errorf("the operator no longer renders the principal %q", user)
	}

	// The static residue must not be here. A principal served by both the
	// callout and nats.conf's auth_users exemption is authenticated by
	// whichever path the client happened to take.
	//
	// gateway is the one static principal that is also mapped, above.
	for _, id := range m.Identities {
		switch id.User {
		case "bridge", "seed", "web", "sys":
			t.Errorf("%q is a static principal and must not appear in the callout's map", id.User)
		}
	}
}

// Every principal the operator ships must be resolvable by the key the callout
// actually looks up — the TokenReview username — and must carry the inbox grant
// its client will set a prefix for.
func TestEveryRenderedPrincipalIsUsable(t *testing.T) {
	t.Parallel()
	raw, err := os.ReadFile(fixturePath)
	if err != nil {
		t.Fatalf("reading the operator's rendered map: %v", err)
	}
	m, err := ParseIdentityMap(raw)
	if err != nil {
		t.Fatalf("ParseIdentityMap: %v", err)
	}

	for _, id := range m.Identities {
		found, ok := m.Lookup(id.ServiceAccount, "")
		if !ok {
			t.Errorf("%q does not resolve by its own ServiceAccount %q", id.User, id.ServiceAccount)
			continue
		}
		if found.User != id.User {
			t.Errorf("%q resolves to %q", id.ServiceAccount, found.User)
		}

		if id.Narrowing == NarrowingDispatcher {
			// The dispatcher's entry keeps its control connection's
			// grants as written, inbox included; its per-profile grants
			// are derived per bucket connection (dispatcherBucketGrants),
			// each of which holds its own inbox.
			inbox := "_INBOX." + id.User + ".>"
			if !contains(id.Grants.Subscribe, inbox) {
				t.Errorf("%q cannot subscribe to %s on its control connection", id.User, inbox)
			}
			continue
		}
		if id.Narrowing != "" {
			// A narrowed entry is usable by construction rather than by
			// its rendered lists: it has none, and the callout builds
			// them at mint time from the claim it attested. Asserting
			// the inbox grant here would assert the opposite of what
			// this entry must be. The derivation is what has to hold the
			// property instead, so check it at its source.
			if len(id.Grants.Publish) > 0 || len(id.Grants.Subscribe) > 0 {
				t.Errorf("%q narrows on %q but the operator rendered grants for it", id.User, id.Narrowing)
			}
			derived, err := sessionGrants("chat-otter-1a2b")
			if err != nil {
				t.Fatalf("%q derives no grants for a well-formed pod name: %v", id.User, err)
			}
			inbox := "_INBOX.chat-otter-1a2b.>"
			if !contains(derived.Subscribe, inbox) || !contains(derived.Publish, inbox) {
				t.Errorf("%q derives grants that do not cover its own inbox %s; every reply it waits on would time out", id.User, inbox)
			}
			continue
		}

		if id.User == "broker" {
			// The broker's one identity holds no inbox: the revocation
			// process reads the turn-end subject, and the schedule relay
			// asks on lib.ScheduleAskWildcard and reads the gateway's answer
			// under lib.ScheduleReplyWildcard, a namespace of its own. The
			// live tests measure both.
			if !contains(id.Grants.Subscribe, lib.SessionTurnEndSubject) || !contains(id.Grants.Subscribe, lib.ScheduleReplyWildcard) ||
				!contains(id.Grants.Publish, lib.ScheduleAskWildcard) {
				t.Errorf("%q grants %+v: want the turn-end and schedule-answer subscriptions and the schedule-ask publish", id.User, id.Grants)
			}
			continue
		}
		inbox := "_INBOX." + id.User + ".>"
		if !contains(id.Grants.Subscribe, inbox) {
			t.Errorf("%q cannot subscribe to %s; every reply it waits on would time out", id.User, inbox)
		}
	}
}

// The narrowed entry the operator renders must be one this build knows how to
// narrow. A map from a newer operator naming a narrowing this callout does not
// implement is refused wholesale at parse — correct, and it takes the whole bus
// dark to new connections, so it is worth failing in CI instead.
func TestEveryRenderedNarrowingIsOneThisCalloutImplements(t *testing.T) {
	t.Parallel()
	raw, err := os.ReadFile(fixturePath)
	if err != nil {
		t.Fatalf("reading the operator's rendered map: %v", err)
	}
	m, err := ParseIdentityMap(raw)
	if err != nil {
		t.Fatalf("ParseIdentityMap: %v", err)
	}
	found := false
	for _, id := range m.Identities {
		if id.Narrowing == "" {
			continue
		}
		found = true
		if id.Narrowing != NarrowingPod && id.Narrowing != NarrowingDispatcher {
			t.Errorf("%q names narrowing %q, which this callout does not implement", id.User, id.Narrowing)
		}
	}
	if !found {
		t.Error("the operator renders no narrowed principal; session pods would be back on a shared credential")
	}
}

func contains(list []string, want string) bool {
	for _, s := range list {
		if s == want {
			return true
		}
	}
	return false
}

// The gateway's token entry (#5301) is a plain mapped entry: no narrowing, the
// control account, and the publish deny that keeps its consumer-create
// wildcard on TASKS off the pre-created durables. That deny is the reason
// callout grants carry deny lists at all; an entry that lost it would mint a
// gateway able to create over, or delete, the relay it binds.
func TestTheGatewaysTokenEntryKeepsItsDurableDeny(t *testing.T) {
	t.Parallel()
	raw, err := os.ReadFile(fixturePath)
	if err != nil {
		t.Fatal(err)
	}
	m, err := ParseIdentityMap(raw)
	if err != nil {
		t.Fatal(err)
	}
	for _, id := range m.Identities {
		if id.User != "gateway" {
			continue
		}
		if id.Narrowing != "" || id.Account != AccountControl {
			t.Errorf("gateway narrows on %q in account %q, want no narrowing in %q", id.Narrowing, id.Account, AccountControl)
		}
		for _, subject := range []string{"$JS.API.CONSUMER.CREATE.TASKS.gateway-relay", "$JS.API.CONSUMER.DELETE.TASKS.gateway-relay"} {
			if !slices.Contains(id.Grants.DenyPublish, subject) {
				t.Errorf("gateway's publish deny %v lacks %q", id.Grants.DenyPublish, subject)
			}
		}
		return
	}
	t.Fatal("the rendered map has no gateway entry")
}
