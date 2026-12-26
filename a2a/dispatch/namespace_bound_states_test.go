package dispatch

import (
	"encoding/json"
	"io"
	"log/slog"
	"os"
	"path/filepath"
	"slices"
	"testing"
	"time"

	"github.com/gke-labs/kube-agents/a2a/capability"
	"github.com/gke-labs/kube-agents/a2a/lib"
	"github.com/gke-labs/kube-agents/a2a/taskcred"
)

// The dispatcher's half of the state "The gateway is below B" of
// docs/designs/profile-namespace-bound.md: a dispatcher that does not act on
// the mark of a bound profile takes the profile's line. For a task that names
// no cluster, it asks the verifier for the install's namespace, and it mints
// no credential with a target. The profile's line in the fixture is as
// release B makes it: it has the mark and declares the parameter namespace as
// required. The other values of the fixture are test values.
func TestGatewayBelowB_ATaskWithNoTargetGetsNoCredentialWithATarget(t *testing.T) {
	t.Parallel()
	const (
		profile        = "devteam"
		pod            = "devteam-0"
		podUID         = "uid-0"
		taskID         = "task-1"
		capKey         = "cap-ok"
		teamNamespace  = "team-a"
		paramNamespace = "namespace"
		markKey        = "targetShape"
		markValue      = `"namespace"`
	)
	raw, err := os.ReadFile(filepath.Join("testdata", "namespace-bound", "dispatch-config-with-the-mark.json"))
	if err != nil {
		t.Fatal(err)
	}
	var doc struct {
		Profiles []map[string]json.RawMessage `json:"profiles"`
	}
	if err := json.Unmarshal(raw, &doc); err != nil {
		t.Fatal(err)
	}
	if len(doc.Profiles) != 1 || string(doc.Profiles[0][markKey]) != markValue {
		t.Fatalf("the fixture's profile lines = %v, want one line with %s = %s: the line must have the mark", doc.Profiles, markKey, markValue)
	}

	// The config comes in as the dispatcher loads one at run time.
	store := NewConfigStore(slog.New(slog.NewTextHandler(io.Discard, nil)))
	if err := store.Update(raw); err != nil {
		t.Fatalf("the config with the mark was refused: %v", err)
	}
	cfg := store.Config()
	if len(cfg.Profiles) != 1 || cfg.Profiles[0].Name != profile || len(cfg.Profiles[0].Parameters) != 1 ||
		cfg.Profiles[0].Parameters[0].Name != paramNamespace || !cfg.Profiles[0].Parameters[0].Required {
		t.Fatalf("the config as the dispatcher holds it = %+v, want the one profile %s with the one required parameter %s", cfg.Profiles, profile, paramNamespace)
	}

	for _, c := range []struct {
		name   string
		claims string
		// minted is the audience of each credential, in the order of the mints.
		minted []taskcred.Audience
	}{
		{"a task with no run claims gets the bus credential alone", "", []taskcred.Audience{taskcred.AudienceNATS}},
		{"a person's interactive turn also gets a claims-only credential", interactiveClaims, []taskcred.Audience{taskcred.AudienceNATS, taskcred.AudienceCredentialProxy}},
	} {
		t.Run(c.name, func(t *testing.T) {
			b := newBus(t, pod)
			b.ensure(profile, 2, 0, "read")
			w := b.worker(profile, "read", pod, answerAccept, time.Second)
			ti := &testInstall{src: NewStaticSource(cfg), pool: NewStaticPool()}
			ti.pool.Set(profile, "read", pod)
			ti.pool.SetUID(profile, "read", pod, podUID)
			kp, pub := signingKey(t)
			v := &fakeVerifier{}
			_, ml, _ := b.runKeyedWith(ti, kp, 0, v, nil)

			env := claimedEnv(t, profile, taskID, capKey, c.claims, map[string]string{paramNamespace: teamNamespace})
			if err := b.gateway.Publish(b.ctx, lib.TaskSubmitSubject(profile, "read", lib.SubmitKindTop, taskID), env); err != nil {
				t.Fatal(err)
			}
			if ts := b.waitTerminal(taskID, 10*time.Second); ts.state != lib.StateCompleted {
				t.Fatalf("terminal %+v", ts)
			}

			// The verifier is asked for the install's namespace: not for a
			// cluster, and not for the namespace that the task names.
			want := capKey + "|" + profile + "|read|" + string(capability.NamespaceScope(cfg.Namespace))
			calls := v.callList()
			if len(calls) == 0 {
				t.Fatal("the verifier was not asked")
			}
			for _, call := range calls {
				if call != want {
					t.Errorf("the verifier was asked %q, want %q", call, want)
				}
			}

			// The dispatcher minted these credentials and no other, and none
			// has a target.
			ml.mu.Lock()
			minted := append([]taskcred.Claims(nil), ml.claims...)
			ml.mu.Unlock()
			var audiences []taskcred.Audience
			for _, m := range minted {
				audiences = append(audiences, m.Audience)
				if m.Target != nil {
					t.Errorf("a %s credential has the target %+v, want none", m.Audience, *m.Target)
				}
			}
			if !slices.Equal(audiences, c.minted) {
				t.Fatalf("the dispatcher minted credentials for %v, want %v", audiences, c.minted)
			}

			confirms := confirmsOf(w)
			if len(confirms) != 1 {
				t.Fatalf("%d confirms, want one", len(confirms))
			}
			if nc := verifyAs(t, confirms[0].TaskCredential, pub, taskcred.AudienceNATS); nc.Task != taskID || nc.Pod != pod || nc.PodUID != podUID || nc.Target != nil {
				t.Errorf("the bus credential = %+v, want task %s, pod %s, UID %s and no target", nc, taskID, pod, podUID)
			}
			if len(c.minted) == 1 {
				if confirms[0].ProxyToken != "" {
					t.Error("the confirm has a proxy token, want none for a task with no cluster and no run claims")
				}
				return
			}
			if proxy := verifyAs(t, confirms[0].ProxyToken, pub, taskcred.AudienceCredentialProxy); !proxy.ClaimsOnly(nil) || proxy.Target != nil {
				t.Errorf("the proxy token = %+v, want a claims-only credential with no target", proxy)
			}
		})
	}
}
