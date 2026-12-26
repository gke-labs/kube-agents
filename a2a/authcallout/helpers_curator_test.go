/*
Copyright 2026 The Kubernetes Authors.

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

package authcallout

import (
	"context"
	"io"
	"log/slog"
	"os"
	"path/filepath"
	"regexp"
	"slices"
	"strings"
	"testing"

	"github.com/nats-io/jwt/v2"
	"github.com/nats-io/nkeys"

	"github.com/gke-labs/kube-agents/a2a/taskcred"
)

const (
	helpersSA   = "system:serviceaccount:kubeagents-system:agentprofile-helpers-unattended"
	fleetSA     = "system:serviceaccount:kubeagents-system:agentprofile-fleet-audit-unattended"
	nearMissSA  = "system:serviceaccount:kubeagents-system:agentprofile-helpers-x-unattended"
	helpersPod  = "dispatch-helpers-abc12"
	helpersPod2 = "dispatch-helpers-def34"

	tokenHelpers  = "token-helpers"
	tokenHelpers2 = "token-helpers-2"
	tokenFleet    = "token-fleet"
	tokenNearMiss = "token-helpers-x"
	tokenAgentPod = "token-helpers-named-agent"
	tokenCurPod   = "token-helpers-named-curator"
)

// helpersCuratorMap is a map with the helpers profile, two other profiles
// (one whose name only starts like helpers) and, when withCurator, the
// curator's own identity as the operator writes it under A2A_CURATOR.
func helpersCuratorMap(withCurator bool) string {
	entries := []string{
		`{"serviceAccount": "` + helpersSA + `", "user": "profile-helpers-unattended", "account": "APP", "narrowing": "profile", "profile": "helpers", "tier": "unattended", "grants": {"publish": [], "subscribe": []}}`,
		`{"serviceAccount": "` + fleetSA + `", "user": "profile-fleet-audit-unattended", "account": "APP", "narrowing": "profile", "profile": "fleet-audit", "tier": "unattended", "grants": {"publish": [], "subscribe": []}}`,
		`{"serviceAccount": "` + nearMissSA + `", "user": "profile-helpers-x-unattended", "account": "APP", "narrowing": "profile", "profile": "helpers-x", "tier": "unattended", "grants": {"publish": [], "subscribe": []}}`,
	}
	// The agent's own identity, as the operator renders it: its replies are a2a.memory.reply.agent.>.
	entries = append(entries, `{"serviceAccount": "system:serviceaccount:kubeagents-system:agent", "user": "agent", "account": "APP", "grants": {"publish": ["_INBOX.agent.>"], "subscribe": ["a2a.memory.reply.agent.>"]}}`)
	if withCurator {
		entries = append(entries, `{"serviceAccount": "system:serviceaccount:kubeagents-system:agent-curator", "user": "curator", "account": "APP", "grants": {"publish": ["_INBOX.curator.>"], "subscribe": ["a2a.memory.query"]}}`)
	}
	return `{"version": "helpers-curator-1", "identities": [` + strings.Join(entries, ",") + `]}`
}

func helpersCuratorService(t *testing.T, withCurator bool, taskKeys ...string) *Service {
	t.Helper()
	issuer, err := nkeys.CreateAccount()
	if err != nil {
		t.Fatal(err)
	}
	seed, _ := issuer.Seed()
	log := slog.New(slog.NewTextHandler(io.Discard, nil))
	store := NewStore(log)
	if err := store.Update([]byte(helpersCuratorMap(withCurator))); err != nil {
		t.Fatalf("loading the map: %v", err)
	}
	validator, err := NewTokenValidator(tokenReviewer(map[string]Attested{
		tokenHelpers:  {ServiceAccount: helpersSA, PodName: helpersPod, PodUID: "uid-h1"},
		tokenHelpers2: {ServiceAccount: helpersSA, PodName: helpersPod2, PodUID: "uid-h2"},
		tokenFleet:    {ServiceAccount: fleetSA, PodName: "dispatch-fleet-xyz", PodUID: "uid-f"},
		tokenNearMiss: {ServiceAccount: nearMissSA, PodName: "dispatch-near-xyz", PodUID: "uid-n"},
		tokenAgentPod: {ServiceAccount: helpersSA, PodName: "agent", PodUID: "uid-ag"},
		tokenCurPod:   {ServiceAccount: helpersSA, PodName: "curator", PodUID: "uid-cu"},
	}, nil), testAudience)
	if err != nil {
		t.Fatal(err)
	}
	svc, err := NewService(store, validator, Config{IssuerSeed: string(seed), ReservedPrincipals: renderedFixtureAuthUsers(t), ReservedAddressees: renderedFixtureAddressees(t), TaskSigningKeys: taskKeys}, log)
	if err != nil {
		t.Fatal(err)
	}
	return svc
}

func podGrants(t *testing.T, svc *Service, token string) (pubs, subs []string) {
	t.Helper()
	d, err := svc.authorize(context.Background(), &jwt.AuthorizationRequestClaims{ConnectOptions: jwt.ConnectOptions{Token: token}})
	if err != nil {
		t.Fatalf("refused: %v", err)
	}
	return d.perms.Pub.Allow, d.perms.Sub.Allow
}

// TestAHelpersPodReachesTheCuratorWhileItIsRendered (#9951, Brian's I-879
// decision): a helpers-profile pod connection gets exactly the curator's
// query and outcome subjects, and replies on its own pod's prefix.
func TestAHelpersPodReachesTheCuratorWhileItIsRendered(t *testing.T) {
	t.Parallel()
	pubs, subs := podGrants(t, helpersCuratorService(t, true), tokenHelpers)
	for _, want := range []string{"a2a.memory.query", "a2a.topics.agent.platform.curator-outcomes"} {
		if !slices.Contains(pubs, want) {
			t.Errorf("publish %v lacks %s", pubs, want)
		}
	}
	if !slices.Contains(subs, "a2a.memory.reply."+helpersPod+".>") {
		t.Errorf("subscribe %v lacks the pod's own reply prefix", subs)
	}
	// Its own replies only: another pod's reply subjects are not covered.
	for _, other := range []string{"a2a.memory.reply." + helpersPod2 + ".n1", "a2a.memory.reply.agent.n1", "a2a.memory.reply." + helpersPod + "x.n1"} {
		if grantsCover(subs, other) {
			t.Errorf("subscribe %v covers %s", subs, other)
		}
	}
	// A second helpers pod of the same profile gets its own prefix, and not the first's.
	_, subs2 := podGrants(t, helpersCuratorService(t, true), tokenHelpers2)
	if !slices.Contains(subs2, "a2a.memory.reply."+helpersPod2+".>") || grantsCover(subs2, "a2a.memory.reply."+helpersPod+".n1") {
		t.Errorf("the second pod's subscribe %v is not its own reply prefix alone", subs2)
	}
}

// TestNoCuratorSubjectWithoutTheCuratorOrOutsideHelpers: no curator identity
// in the map, any other profile (one named only like helpers included), or a
// task connection: none of the three subjects.
func TestNoCuratorSubjectWithoutTheCuratorOrOutsideHelpers(t *testing.T) {
	t.Parallel()
	cases := map[string]struct {
		curator bool
		token   string
	}{
		"helpers, curator not rendered": {false, tokenHelpers},
		"fleet-audit, curator rendered": {true, tokenFleet},
		"helpers-x, curator rendered":   {true, tokenNearMiss},
	}
	for name, c := range cases {
		t.Run(name, func(t *testing.T) {
			t.Parallel()
			pubs, subs := podGrants(t, helpersCuratorService(t, c.curator), c.token)
			for _, g := range append(append([]string{}, pubs...), subs...) {
				if strings.HasPrefix(g, "a2a.memory.") || strings.Contains(g, "curator-outcomes") {
					t.Errorf("holds %s", g)
				}
			}
		})
	}
}

// TestAHelpersPodNamedForAMapUserIsStillRefused: the curator grant is added
// before the reserved-name check, which must still refuse a helpers pod named
// for a user the map serves (the agent's replies are a2a.memory.reply.agent.>,
// the curator's own inbox is its user's): no grant reaches such a pod.
func TestAHelpersPodNamedForAMapUserIsStillRefused(t *testing.T) {
	t.Parallel()
	svc := helpersCuratorService(t, true)
	// "agent" is a reserved principal in the rendered fixtures; "curator" is a user this map serves.
	for _, token := range []string{tokenAgentPod, tokenCurPod} {
		if _, err := svc.authorize(context.Background(), &jwt.AuthorizationRequestClaims{ConnectOptions: jwt.ConnectOptions{Token: token}}); err == nil {
			t.Errorf("%s: a helpers pod named for a map user connected", token)
		}
	}
}

// TestAHelpersTaskConnectionHoldsNoCuratorSubject: the grant is the pod
// connection's; a task connection on the same helpers pod gets its one
// task's scope and none of the curator subjects.
func TestAHelpersTaskConnectionHoldsNoCuratorSubject(t *testing.T) {
	t.Parallel()
	kp, pub := taskSigningKey(t)
	svc := helpersCuratorService(t, true, pub)
	cred := taskToken(t, kp, func(c *taskcred.Claims) {
		c.Profile, c.Tier, c.Pod, c.PodUID = "helpers", "unattended", helpersPod, "uid-h1"
	})
	d, err := authorizeWithTask(svc, tokenHelpers, cred)
	if err != nil {
		t.Fatalf("the task connection was refused: %v", err)
	}
	for _, g := range append(append([]string{}, d.perms.Pub.Allow...), d.perms.Sub.Allow...) {
		if strings.HasPrefix(g, "a2a.memory.") || strings.Contains(g, "curator-outcomes") {
			t.Errorf("the task connection holds %s", g)
		}
	}
}

// TestTheCuratorGrantNeedsASingleTokenPodAndThePlainCuratorEntry: the
// grant function itself refuses a pod name that isn't one subject token, so
// the reply prefix never covers another pod's ("a" would match "a.b"), even
// if the connect-time check that refuses such names moved; and it reads only
// a plain entry named curator as the curator's.
func TestTheCuratorGrantNeedsASingleTokenPodAndThePlainCuratorEntry(t *testing.T) {
	t.Parallel()
	m, err := ParseIdentityMap([]byte(helpersCuratorMap(true)))
	if err != nil {
		t.Fatal(err)
	}
	for _, pod := range []string{"", "a.b", "a*", "a>", "a b", ">", "*"} {
		if g, ok := helpersCuratorGrants(m, "helpers", "unattended", pod); ok || len(g.Publish)+len(g.Subscribe) != 0 {
			t.Errorf("pod %q got %+v", pod, g)
		}
	}
	if _, ok := helpersCuratorGrants(m, "helpers", "unattended", helpersPod); !ok {
		t.Fatal("a valid pod got no grant")
	}
	// The unattended tier only: any other tier of helpers gets nothing.
	for _, tier := range []string{"read", "write", "", "Unattended"} {
		if _, ok := helpersCuratorGrants(m, "helpers", tier, helpersPod); ok {
			t.Errorf("tier %q got the curator subjects", tier)
		}
	}
	narrowed := &IdentityMap{Identities: []Identity{{User: "curator", Narrowing: NarrowingProfile}}}
	if _, ok := helpersCuratorGrants(narrowed, "helpers", "unattended", helpersPod); ok {
		t.Error("a narrowed entry named curator granted the curator subjects")
	}
	if _, ok := helpersCuratorGrants(nil, "helpers", "unattended", helpersPod); ok {
		t.Error("no map granted the curator subjects")
	}
}

// TestTheCuratorSubjectsAreTheOperators: the three subjects and the curator's
// user are the operator's own constants, read from its source.
func TestTheCuratorSubjectsAreTheOperators(t *testing.T) {
	t.Parallel()
	src, err := os.ReadFile(filepath.Join("..", "..", "k8s-operator", "internal", "controller", "platformagent_a2a_identities.go"))
	if err != nil {
		t.Fatal(err)
	}
	for name, want := range map[string]string{
		"a2aCuratorUser":              curatorIdentityUser,
		"a2aMemoryQuerySubject":       curatorQuerySubject,
		"a2aCuratorOutcomesSubject":   curatorOutcomesSubject,
		"a2aMemoryReplyAgentSubjects": curatorReplyPrefix + "agent.>",
	} {
		re := regexp.MustCompile(`(?m)^\s*` + name + `\s*=\s*"([^"]+)"`)
		got := re.FindStringSubmatch(string(src))
		if got == nil || got[1] != want {
			t.Errorf("%s = %v in the operator, want %q", name, got, want)
		}
	}
}
