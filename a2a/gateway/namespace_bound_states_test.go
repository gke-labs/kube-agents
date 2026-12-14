package gateway

import (
	"encoding/json"
	"io"
	"log/slog"
	"maps"
	"os"
	"path/filepath"
	"strings"
	"testing"

	"github.com/gke-labs/kube-agents/a2a/capability"
	"github.com/gke-labs/kube-agents/a2a/lib"
)

// The state "The gateway is below B" of docs/designs/profile-namespace-bound.md:
// a gateway that does not act on the mark of a bound profile takes the profile's
// card, gives its task no target, and gives the task's route the scope of the
// install's namespace. The grant takes its scope from the route; the test
// mints no grant. The card is a fixture, as release B makes it: it has the
// mark, names no cluster, and declares the parameter namespace as required.
func TestGatewayBelowB_ATaskForACardWithTheMarkGetsNoTarget(t *testing.T) {
	const (
		profile          = "devteam"
		installNamespace = "kubeagents-system"
		teamNamespace    = "team-a"
		paramNamespace   = "namespace"
		markKey          = "targetShape"
		markValue        = `"namespace"`
	)
	payload, err := os.ReadFile(filepath.Join("testdata", "namespace-bound", "agent-card-with-the-mark.json"))
	if err != nil {
		t.Fatal(err)
	}
	var keys map[string]json.RawMessage
	if err := json.Unmarshal(payload, &keys); err != nil {
		t.Fatal(err)
	}
	if got := string(keys[markKey]); got != markValue {
		t.Fatalf("the fixture's %s = %s, want %s: the card must have the mark", markKey, got, markValue)
	}
	if _, ok := keys["clusterRef"]; ok {
		t.Fatal("the fixture names a cluster: a bound profile's card has none")
	}

	// The card comes in as the operator publishes it: a raw payload in an
	// envelope on the profile's subject.
	env, err := lib.NewAgentCardEnvelope(lib.Party{Session: "operator", Profile: profile}, "corr-card", payload)
	if err != nil {
		t.Fatal(err)
	}
	raw, err := json.Marshal(env)
	if err != nil {
		t.Fatal(err)
	}
	f := &directoryFeed{dir: newProfileDirectory(), log: slog.New(slog.NewTextHandler(io.Discard, nil)), live: map[string]bool{}}
	if !f.apply(lib.AgentSubject(profile), raw, true) {
		t.Fatal("the card with the mark was not applied")
	}
	card, ok := f.dir.lookup(profile)
	if !ok {
		t.Fatal("the card with the mark is not in the directory")
	}
	if card.ClusterRef != nil || len(card.Parameters) != 1 || card.Parameters[0].Name != paramNamespace || !card.Parameters[0].Required {
		t.Fatalf("the card as the gateway holds it = %+v, want no cluster and the one required parameter %s", card, paramNamespace)
	}

	g := &Gateway{profiles: f.dir, cfg: &Config{Namespace: installNamespace}, log: slog.New(slog.NewTextHandler(io.Discard, nil))}
	params := map[string]string{paramNamespace: teamNamespace}

	resolved, target, err := resolveProfile(f.dir, profile, params, routeAuthors{})
	if err != nil {
		t.Fatalf("resolveProfile: %v", err)
	}
	if resolved != profile || target != nil {
		t.Fatalf("resolveProfile = %q with target %v, want %q with no target", resolved, target, profile)
	}

	route, err := g.profileRouteFor(profile, params, capability.TierRead, lib.SubmitKindTop, routeAuthors{})
	if err != nil {
		t.Fatalf("profileRouteFor: %v", err)
	}
	if want := capability.NamespaceScope(installNamespace); route.Scope != want {
		t.Errorf("the route's scope = %q, want the install's namespace scope %q", route.Scope, want)
	}
	if want := map[string]string{paramNamespace: teamNamespace}; !maps.Equal(route.Params, want) {
		t.Errorf("the task's parameters = %v, want %v and no target parameter", route.Params, want)
	}

	// The same card with other parameters: each is a refusal, and none gets a target.
	for _, c := range []struct {
		name   string
		params map[string]string
		want   string
	}{
		{"no parameter", nil, "needs parameter " + paramNamespace},
		{"a cluster target", targetParams("p1", "us-east1", "prod"), "doesn't take a target cluster"},
		{"the namespace and half a cluster target", map[string]string{paramNamespace: teamNamespace, "project": "p1"}, "doesn't take a target cluster"},
		{"the namespace and a cluster target", map[string]string{paramNamespace: teamNamespace, "project": "p1", "location": "us-east1", "cluster": "prod"}, "doesn't take a target cluster"},
	} {
		t.Run(c.name, func(t *testing.T) {
			route, err := g.profileRouteFor(profile, c.params, capability.TierRead, lib.SubmitKindTop, routeAuthors{})
			if route != nil {
				t.Fatalf("route = %+v, want a refusal", route)
			}
			if got := refusalOf(t, err); !strings.Contains(got, c.want) {
				t.Fatalf("refusal = %q, want it to say %q", got, c.want)
			}
		})
	}
}
