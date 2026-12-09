package capability

import (
	"bytes"
	"context"
	"encoding/json"
	"os"
	"strings"
	"testing"
)

// The namespace bound (#3009), against the verifier of today. The design is
// docs/designs/profile-namespace-bound.md. Its section "Release order and
// rollback" has a table of states, and each test here but the last has the
// name of one state. Those tests need no code of release B: the grant of
// release B is a fixture. The last test holds the one rule that release B
// adds to this verifier ("Done when" 6 of the design).

// boundGrantFixture is the grant of a bound task, as the gateway of release B
// writes it to the `cap` bucket. The namespace is the last segment of its
// scope. The other fields are those that the gateway of today sets on each
// profile grant. A test of that gateway can read this file and hold the scope
// of its own grant equal to the scope here.
const boundGrantFixture = "testdata/namespace_bound_grant.json"

const (
	// boundClusterScope is the cluster of the fixture. A dispatcher of today
	// asks for this scope: it makes the scope from the task's project,
	// location and cluster (clusterTargetForm in a2a/dispatch/admission.go).
	boundClusterScope = Scope("project/p1/location/us-east1/cluster/prod")
	// boundNamespaceScope is the scope of the fixture: the cluster scope and
	// the namespace segment, eight segments in all.
	boundNamespaceScope = boundClusterScope + "/namespace/team-a"
	// otherNamespaceScope is a namespace of the same cluster that the fixture
	// does not grant.
	otherNamespaceScope = boundClusterScope + "/namespace/team-b"
	// outsideScopeRule is the part of the refusal that names the scope rule of
	// Permits.
	outsideScopeRule = "outside the capability's scope"
	// exactGrantRule is the part of the refusal that names the rule of
	// PermitsProfile for an ask with the namespace segment.
	exactGrantRule = "under a grant with exactly that scope alone"
	// dispatcherCaller is the caller of each ask here. It is the delegate that
	// the gateway of today names on a profile grant (profileGrantDelegate in
	// a2a/gateway/profiles.go). A fixture with another delegate fails the
	// control of each test.
	dispatcherCaller = "dispatcher"
)

// loadBoundGrant reads the grant fixture. The decode refuses a key that Entry
// does not have. The verifier of today drops such a key and gives no error,
// so a test with that key does not test the grant of the file. The scope is
// held equal to boundNamespaceScope, so a change of the scope in the file
// fails each test here.
func loadBoundGrant(t *testing.T) Entry {
	t.Helper()
	b, err := os.ReadFile(boundGrantFixture)
	if err != nil {
		t.Fatalf("read the grant fixture: %v", err)
	}
	dec := json.NewDecoder(bytes.NewReader(b))
	dec.DisallowUnknownFields()
	var grant Entry
	if err := dec.Decode(&grant); err != nil {
		t.Fatalf("%s is not an Entry of today: %v", boundGrantFixture, err)
	}
	if grant.Scope != boundNamespaceScope {
		t.Fatalf("%s has the scope %q, want %q", boundGrantFixture, grant.Scope, boundNamespaceScope)
	}
	return grant
}

// askProfileRunUnder writes grant as a root and asks the verifier for
// profile.run on target, in the form of the dispatcher's ask. The dispatcher
// asks, with the grant's own profile and tier. Only the target can differ
// from the grant. The ask goes through Service.Answer, so the verifier
// decodes the request, walks the chain and applies PermitsProfile.
func askProfileRunUnder(t *testing.T, grant Entry, target Scope) Response {
	t.Helper()
	s := newStore()
	root := s.write(t, rootKey(t, gwTask), grant)
	subject, err := VerifySubject(dispatcherCaller)
	if err != nil {
		t.Fatalf("subject: %v", err)
	}
	body, err := json.Marshal(Request{Ref: root, Verb: VerbProfileRun, Resource: target, Profile: grant.Profile, Tier: grant.Tier})
	if err != nil {
		t.Fatal(err)
	}
	return (&Service{Resolver: resolver(s)}).Answer(context.Background(), subject, body)
}

// The state "The dispatcher is below B; the gateway is at B". The gateway
// gives a bound task the grant with the namespace segment. The dispatcher of
// today asks for the cluster scope. A grant must be a prefix of the scope that
// is asked, and the grant is longer, so the verifier refuses. The task is not
// admitted, and the state is closed.
//
// The assertion on the refusal catches a verifier that admits the cluster
// scope under the longer grant. The task of an older dispatcher then gets a
// credential for the whole cluster. The assertion on the reason catches a
// refusal that comes from another rule, such as the walk or the profile. The
// control catches a fixture that the verifier refuses for each target.
func TestTheDispatcherIsBelowBAndTheGatewayIsAtB(t *testing.T) {
	grant := loadBoundGrant(t)

	got := askProfileRunUnder(t, grant, boundClusterScope)
	if got.Allowed || !strings.Contains(got.Reason, outsideScopeRule) {
		t.Fatalf("the ask for the cluster scope under the namespace grant = %+v, want a refusal that names %q", got, outsideScopeRule)
	}

	// Control: the same ask with the grant's own scope is admitted.
	if got := askProfileRunUnder(t, grant, boundNamespaceScope); !got.Allowed {
		t.Fatalf("control: the ask for the grant's own scope = %+v, want it admitted", got)
	}
}

// The verifier half of the state "The capability verifier or the auth callout
// is below B". The verifier of today works as today with the grant of release
// B. The scope with eight segments is well-formed, and the grant admits its
// own scope and refuses another namespace of the same cluster. The bound
// holds for that namespace.
//
// The two Validate assertions catch a scope grammar or an entry rule that
// refuses the namespace segment. Each bound task is then refused at the walk.
// The row of the grant's own scope catches the same fault on the path of a
// request. The row of the other namespace catches a verifier that reads the
// namespace segment as no bound.
func TestTheCapabilityVerifierIsBelowB(t *testing.T) {
	grant := loadBoundGrant(t)

	if err := boundNamespaceScope.Validate(); err != nil {
		t.Fatalf("Scope(%q).Validate() = %v, want nil", boundNamespaceScope, err)
	}
	if err := grant.Validate(); err != nil {
		t.Fatalf("the grant fixture does not validate: %v", err)
	}

	for _, tc := range []struct {
		name   string
		target Scope
		refuse string // "" = admitted
	}{
		{"the grant's own namespace scope", boundNamespaceScope, ""},
		{"another namespace of the same cluster", otherNamespaceScope, outsideScopeRule},
	} {
		t.Run(tc.name, func(t *testing.T) {
			got := askProfileRunUnder(t, grant, tc.target)
			if tc.refuse == "" {
				if !got.Allowed {
					t.Fatalf("refused: %+v", got)
				}
				return
			}
			if got.Allowed || !strings.Contains(got.Reason, tc.refuse) {
				t.Fatalf("got %+v, want a refusal that names %q", got, tc.refuse)
			}
		})
	}
}

// "A capability verifier of B refuses an ask with the namespace segment under
// a cluster grant" (the design, "Done when" 6). A cluster grant is a prefix
// of each namespace scope of that cluster, so the scope rule of Permits admits
// the ask. A dispatcher of release B that asks with the namespace segment
// would then mint a namespace that no grant names. PermitsProfile admits such
// an ask only under a grant with exactly that scope.
//
// The assertion on the reason catches a refusal that comes from another rule.
// The first control catches a cluster grant that the verifier refuses for
// each target. The second control catches a rule that refuses the ask also
// under its own grant, which stops each bound task.
func TestACapabilityVerifierOfBRefusesTheNamespaceAskUnderAClusterGrant(t *testing.T) {
	boundGrant := loadBoundGrant(t)
	clusterGrant := boundGrant
	clusterGrant.Scope = boundClusterScope

	got := askProfileRunUnder(t, clusterGrant, boundNamespaceScope)
	if got.Allowed || !strings.Contains(got.Reason, exactGrantRule) {
		t.Fatalf("the ask for the namespace scope under the cluster grant = %+v, want a refusal that names %q", got, exactGrantRule)
	}

	// Control: the cluster grant admits its own cluster scope, as today.
	if got := askProfileRunUnder(t, clusterGrant, boundClusterScope); !got.Allowed {
		t.Fatalf("control: the ask for the cluster scope under the cluster grant = %+v, want it admitted", got)
	}
	// Control: the grant with exactly the namespace scope admits the ask.
	if got := askProfileRunUnder(t, boundGrant, boundNamespaceScope); !got.Allowed {
		t.Fatalf("control: the ask for the namespace scope under its own grant = %+v, want it admitted", got)
	}
}
