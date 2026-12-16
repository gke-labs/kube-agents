package gateway

import (
	"context"
	"errors"
	"log/slog"
	"os"
	"path/filepath"
	"strings"
	"testing"
	"time"

	corev1 "k8s.io/api/core/v1"
	metav1 "k8s.io/apimachinery/pkg/apis/meta/v1"
	"k8s.io/apimachinery/pkg/types"
	k8sfake "k8s.io/client-go/kubernetes/fake"

	"github.com/gke-labs/kube-agents/a2a/authcallout"
	"github.com/gke-labs/kube-agents/a2a/capability"
	"github.com/gke-labs/kube-agents/a2a/lib"
	"github.com/gke-labs/kube-agents/a2a/taskcred"
)

// The session turn credential (#5624, Track 7 piece 4b): the gateway mints a
// claims-only credential, signed with the session-signing seed, for a
// person's own turn on the conversation's own session pod, and carries it on
// the turn's submission.

const credPodUID = "0d5f6c1e-6f3b-4c2a-9b1e-8c1d2e3f4a5b"

// writeSessionSeed writes a fresh session-signing seed to path and returns
// its public half.
func writeSessionSeed(t *testing.T, path string) string {
	t.Helper()
	kp, err := taskcred.NewSigningKey()
	if err != nil {
		t.Fatal(err)
	}
	seed, err := kp.Seed()
	if err != nil {
		t.Fatal(err)
	}
	pub, err := kp.PublicKey()
	if err != nil {
		t.Fatal(err)
	}
	if err := os.WriteFile(path, append(seed, '\n'), 0o400); err != nil {
		// A rotation over a read-only file: replace it, as the kubelet's
		// atomic writer swaps its symlink.
		_ = os.Remove(path)
		if err := os.WriteFile(path, append(seed, '\n'), 0o400); err != nil {
			t.Fatal(err)
		}
	}
	return pub
}

// credRig is a session-route rig armed to mint session turn credentials:
// the run claims' switch, the cluster view and a seed. tweak edits the Config
// after that.
type credRig struct {
	*rig
	spawn *fakeSpawner
	seed  string
	pub   string
}

func startCredRig(t *testing.T, tweak func(*Config)) *credRig {
	t.Helper()
	return startCredRigTo(t, RouteSession, tweak)
}

// startCredRigTo is startCredRig on an install whose default addressee is
// defaultAddressee.
func startCredRigTo(t *testing.T, defaultAddressee string, tweak func(*Config)) *credRig {
	t.Helper()
	seed := filepath.Join(t.TempDir(), "seed")
	pub := writeSessionSeed(t, seed)
	r, spawn := startRigWithSpawnerCap(t, defaultAddressee, 0, func(c *Config) {
		c.MintRunClaims, c.SessionClusterView, c.CredentialProxyURL = true, true, "http://credential-proxy:8080"
		c.SessionSigningSeedFile = seed
		c.TaskDeadline = 30 * time.Minute
		if tweak != nil {
			tweak(c)
		}
	})
	return &credRig{rig: r, spawn: spawn, seed: seed, pub: pub}
}

// liveSessionRecord is a conversation whose session pod pod is already
// running (a reused pod), with its UID known to the spawner.
func (c *credRig) liveSessionRecord(t *testing.T, key, pod string) *SessionRecord {
	t.Helper()
	c.spawn.setUID(pod, credPodUID)
	rec := &SessionRecord{Key: key, ContextID: "ctx-" + pod, Kind: "group", Profile: sessionProfile, SessionRouted: true,
		BusSession: pod, Addressee: pod, PodName: pod, PodReuse: true}
	if err := c.g.reg.Put(context.Background(), rec); err != nil {
		t.Fatal(err)
	}
	return rec
}

// humanSessionTurn is a person's own turn on a session pod, from the rig's
// requester.
func humanSessionTurn() taskStart {
	return taskStart{Text: "what is running in prod", MessageID: "m-1",
		Requester: TaskRequester{Backend: rigRequester.Backend, Subject: rigRequester.Subject}}
}

// submitTurn starts ts on rec and returns its task id and its submission's
// parts.
func (c *credRig) submitTurn(t *testing.T, rec *SessionRecord, ts taskStart) (string, []lib.Part) {
	t.Helper()
	taskID, ok := c.g.startTaskWith(context.Background(), rec, ts)
	if !ok {
		t.Fatal("the turn wasn't submitted")
	}
	addressee := rec.Addressee
	if ts.Addressee != "" {
		addressee = ts.Addressee
	}
	var env *lib.Envelope
	waitFor(t, "the submission on the bus", func() bool {
		for _, e := range streamEnvelopes(t, c.url, lib.TaskInSubject(addressee, taskID)) {
			if e.env.Kind == lib.KindMessage {
				env = e.env
				return true
			}
		}
		return false
	})
	return taskID, messageParts(t, env)
}

// verifySession verifies the part's token against the rig's session key.
func (c *credRig) verifySession(t *testing.T, parts []lib.Part, pub string) (string, taskcred.Claims) {
	t.Helper()
	cred, found, err := lib.SessionTurnCredentialOf(parts)
	if err != nil || !found {
		t.Fatalf("sessionTurnCredential part: found=%v err=%v", found, err)
	}
	keys, err := taskcred.ParseSessionKeys(pub)
	if err != nil {
		t.Fatal(err)
	}
	claims, err := taskcred.VerifySession(cred.Token, keys, time.Now(), taskcred.DefaultMaxLifetime, taskcred.Skew)
	if err != nil {
		t.Fatalf("VerifySession: %v", err)
	}
	return cred.Token, claims
}

func hasSessionCredential(t *testing.T, parts []lib.Part) bool {
	t.Helper()
	_, found, err := lib.SessionTurnCredentialOf(parts)
	if err != nil {
		t.Fatalf("sessionTurnCredential part: %v", err)
	}
	return found
}

// A person's own turn on a live session pod carries a credential that
// verifies as a session credential under the session key, naming that pod,
// its UID, the session profile, the requester, their tier at turn start and
// the turn, and claiming interactive. Its entry is marked Interactive, so the
// steer rule holds the turn to its requester.
func TestSessionTurnCredential_APersonsOwnTurnCarriesOneThatVerifies(t *testing.T) {
	t.Parallel()
	c := startCredRig(t, nil)
	rec := c.liveSessionRecord(t, "discord:g1/t-cred", "chat-otter-0001")
	taskID, parts := c.submitTurn(t, rec, humanSessionTurn())
	_, claims := c.verifySession(t, parts, c.pub)
	want := taskcred.Requester{Backend: rigRequester.Backend, Subject: rigRequester.Subject}
	switch {
	case claims.Pod != "chat-otter-0001" || claims.PodUID != credPodUID:
		t.Errorf("pod %q uid %q, want chat-otter-0001 %s", claims.Pod, claims.PodUID, credPodUID)
	case claims.Profile != sessionProfile:
		t.Errorf("profile %q, want %q", claims.Profile, sessionProfile)
	case claims.Requester == nil || *claims.Requester != want || !claims.Interactive:
		t.Errorf("requester %+v interactive %v, want %+v and interactive", claims.Requester, claims.Interactive, want)
	case claims.Tier != string(capability.TierRead):
		t.Errorf("tier %q, want the requester's, %q", claims.Tier, capability.TierRead)
	case claims.Task != taskID:
		t.Errorf("task %q, want the turn's, %q", claims.Task, taskID)
	case claims.Target != nil || len(claims.Permits) != 0 || claims.Trigger != nil || claims.ScheduledRun != nil:
		t.Errorf("claims %+v carry more than the claims-only shape", claims)
	}
	got, _ := c.g.reg.Get(context.Background(), rec.Key)
	if ref, ok := got.TaskRefFor(taskID); !ok || !ref.Interactive {
		t.Fatalf("the credentialed turn's entry %+v is not marked Interactive", ref)
	}
}

// The tier is the requester's at turn start (tierOf): a member at a tier no
// person holds gets none.
func TestSessionTurnCredential_AnUnattendedMemberGetsNone(t *testing.T) {
	t.Parallel()
	c := startCredRig(t, nil)
	c.g.tierMembers = map[TaskRequester]capability.Tier{
		{Backend: rigRequester.Backend, Subject: rigRequester.Subject}: capability.TierUnattended,
	}
	rec := c.liveSessionRecord(t, "discord:g1/t-cred-tier", "chat-otter-0002")
	taskID, parts := c.submitTurn(t, rec, humanSessionTurn())
	if hasSessionCredential(t, parts) {
		t.Fatal("a requester at the unattended tier got a session turn credential")
	}
	// Nor is the turn marked interactive: a tier no person holds doesn't
	// qualify.
	got, _ := c.g.reg.Get(context.Background(), rec.Key)
	if ref, ok := got.TaskRefFor(taskID); !ok || ref.Interactive {
		t.Fatalf("an unattended member's turn was marked interactive: %+v", ref)
	}
}

// Each case the mint excludes gets no part, and the turn still goes.
func TestSessionTurnCredential_EachExcludedCaseCarriesNone(t *testing.T) {
	t.Parallel()
	c := startCredRig(t, nil)
	cases := []struct {
		name string
		edit func(*taskStart)
	}{
		{"a wake", func(ts *taskStart) { ts.Role = taskRoleWake; ts.ParentTaskID = "task-child" }},
		{"a wake the gateway let delegate", func(ts *taskStart) { ts.Role = taskRoleWake; ts.WakeDelegate = true }},
		{"a child", func(ts *taskStart) { ts.Role = taskRoleChild }},
		{"a via", func(ts *taskStart) { ts.Authority.Via = &AuthorityVia{TaskID: "task-p", Session: "chat"} }},
		{"below a scheduled run", func(ts *taskStart) { ts.Scheduled = true }},
		{"the console", func(ts *taskStart) { ts.Requester.Backend = consoleBackend }},
		{"the A2A door", func(ts *taskStart) { ts.Requester.Backend = a2aBackend }},
		{"the Google A2A door", func(ts *taskStart) { ts.Requester.Backend = a2aGoogleBackend }},
		{"the Entra A2A door", func(ts *taskStart) { ts.Requester.Backend = a2aEntraBackend }},
		{"a trigger's requester", func(ts *taskStart) {
			ts.Requester = TaskRequester{Backend: triggerRequesterBackend, Subject: "compliance-audit"}
		}},
		{"a subject not in the pseudonym's shape", func(ts *taskStart) { ts.Requester.Subject = "1001" }},
		{"no subject", func(ts *taskStart) { ts.Requester.Subject = "" }},
	}
	for i, tc := range cases {
		t.Run(tc.name, func(t *testing.T) {
			pod := "chat-otter-x" + string(rune('a'+i))
			rec := c.liveSessionRecord(t, "discord:g1/t-cred-ex-"+pod, pod)
			ts := humanSessionTurn()
			tc.edit(&ts)
			taskID, parts := c.submitTurn(t, rec, ts)
			if hasSessionCredential(t, parts) {
				t.Fatal("the turn carried a session turn credential")
			}
			got, _ := c.g.reg.Get(context.Background(), rec.Key)
			if ref, _ := got.TaskRefFor(taskID); ref.Interactive {
				t.Fatal("an uncredentialed turn was marked Interactive")
			}
		})
	}
}

// A turn addressed elsewhere than the conversation's own session pod (a
// platform turn, a child to platform) carries none.
func TestSessionTurnCredential_ATurnOffTheSessionPodCarriesNone(t *testing.T) {
	t.Parallel()
	c := startCredRig(t, nil)
	rec := c.liveSessionRecord(t, "discord:g1/t-cred-plat", "chat-otter-0003")
	ts := humanSessionTurn()
	ts.Addressee = "platform"
	if _, parts := c.submitTurn(t, rec, ts); hasSessionCredential(t, parts) {
		t.Fatal("a turn to platform carried a session turn credential")
	}
}

// The switch, the cluster view and the seed: without any one, none.
func TestSessionTurnCredential_ArmedOnlyWithTheSwitchTheViewAndTheSeed(t *testing.T) {
	t.Parallel()
	for name, tweak := range map[string]func(*Config){
		"the switch off":  func(c *Config) { c.MintRunClaims = false },
		"no cluster view": func(c *Config) { c.SessionClusterView = false },
		"no seed":         func(c *Config) { c.SessionSigningSeedFile = "" },
	} {
		t.Run(name, func(t *testing.T) {
			t.Parallel()
			c := startCredRig(t, tweak)
			rec := c.liveSessionRecord(t, "discord:g1/t-cred-arm", "chat-otter-0004")
			taskID, parts := c.submitTurn(t, rec, humanSessionTurn())
			if hasSessionCredential(t, parts) {
				t.Fatal("the turn carried a session turn credential")
			}
			if reads := c.spawn.uidReadsFor(); len(reads) != 0 {
				t.Fatalf("the pod's UID was read (%v) for a turn that mints none", reads)
			}
			got, _ := c.g.reg.Get(context.Background(), rec.Key)
			if ref, _ := got.TaskRefFor(taskID); ref.Interactive {
				t.Fatal("an uncredentialed turn was marked Interactive")
			}
		})
	}
}

// Every rule of mintsSessionTurnCredential, one at a time.
func TestMintsSessionTurnCredential_EachRule(t *testing.T) {
	armed := func() *Gateway {
		return &Gateway{cfg: &Config{MintRunClaims: true, SessionClusterView: true, SessionSigningSeedFile: "/seed"}}
	}
	cases := []struct {
		name  string
		gw    func(*Config)
		edit  func(*taskStart)
		own   bool
		wants bool
	}{
		{"a person's own session turn", nil, nil, true, true},
		{"the switch off", func(c *Config) { c.MintRunClaims = false }, nil, true, false},
		{"no cluster view", func(c *Config) { c.SessionClusterView = false }, nil, true, false},
		{"no seed", func(c *Config) { c.SessionSigningSeedFile = "" }, nil, true, false},
		{"not the own session", nil, nil, false, false},
		{"a profile route", nil, func(ts *taskStart) {
			ts.Route = &profileRoute{Profile: "chat", Tier: capability.TierRead, Kind: lib.SubmitKindTop}
		}, true, false},
		{"a wake", nil, func(ts *taskStart) { ts.Role = taskRoleWake }, true, false},
		{"a child", nil, func(ts *taskStart) { ts.Role = taskRoleChild }, true, false},
		{"a via", nil, func(ts *taskStart) { ts.Authority.Via = &AuthorityVia{TaskID: "task-p"} }, true, false},
		{"scheduled", nil, func(ts *taskStart) { ts.Scheduled = true }, true, false},
		{"the console", nil, func(ts *taskStart) { ts.Requester.Backend = consoleBackend }, true, false},
		{"the A2A door", nil, func(ts *taskStart) { ts.Requester.Backend = a2aBackend }, true, false},
		{"an invalid requester", nil, func(ts *taskStart) { ts.Requester.Subject = "nope" }, true, false},
		{"slack", nil, func(ts *taskStart) { ts.Requester.Backend = slackBackend }, true, true},
		{"google chat", nil, func(ts *taskStart) { ts.Requester.Backend = gchatBackend }, true, true},
		{"teams", nil, func(ts *taskStart) { ts.Requester.Backend = teamsBackend }, true, true},
		{"the inject door", nil, func(ts *taskStart) { ts.Requester.Backend = injectBackend }, true, true},
	}
	for _, tc := range cases {
		t.Run(tc.name, func(t *testing.T) {
			g := armed()
			if tc.gw != nil {
				tc.gw(g.cfg)
			}
			ts := humanSessionTurn()
			if tc.edit != nil {
				tc.edit(&ts)
			}
			if got := g.mintsSessionTurnCredential(ts, tc.own); got != tc.wants {
				t.Fatalf("mints = %v, want %v", got, tc.wants)
			}
		})
	}
}

// The credential expires at the turn's deadline plus the verifiers' skew,
// capped at the lifetime ceiling from now.
func TestSessionTurnCredential_ExpiresAtTheDeadlineCappedByTheCeiling(t *testing.T) {
	t.Parallel()
	for _, tc := range []struct {
		name     string
		deadline time.Duration
		ceiling  time.Duration
		want     time.Duration
	}{
		{"the deadline", 30 * time.Minute, 0, 30*time.Minute + taskcred.Skew},
		{"the deadline under a ceiling", 30 * time.Minute, time.Hour, 30*time.Minute + taskcred.Skew},
		{"the ceiling", 30 * time.Minute, 10 * time.Minute, 10 * time.Minute},
		{"the default ceiling", 8 * time.Hour, 0, taskcred.DefaultMaxLifetime},
	} {
		t.Run(tc.name, func(t *testing.T) {
			t.Parallel()
			c := startCredRig(t, func(cfg *Config) { cfg.TaskDeadline, cfg.TaskCredentialMaxLifetime = tc.deadline, tc.ceiling })
			rec := c.liveSessionRecord(t, "discord:g1/t-cred-exp", "chat-otter-0005")
			now := time.Now()
			part, _, ok := c.g.sessionTurnCredential(context.Background(), rec, humanSessionTurn(), "task-exp", "corr-exp", rec.Addressee, now)
			if !ok {
				t.Fatal("no credential")
			}
			cred, _, err := lib.SessionTurnCredentialOf([]lib.Part{part})
			if err != nil {
				t.Fatal(err)
			}
			keys, _ := taskcred.ParseSessionKeys(c.pub)
			claims, err := taskcred.VerifySession(cred.Token, keys, now, max(tc.want, time.Minute), taskcred.Skew)
			if err != nil {
				t.Fatalf("VerifySession: %v", err)
			}
			want := now.Add(tc.want).Truncate(time.Second)
			if d := claims.Expires.Sub(want); d < -time.Second || d > time.Second {
				t.Fatalf("expires %s, want %s (off by %s)", claims.Expires, want, d)
			}
		})
	}
}

// A seed that can't be read mints nothing, says so in the log, and the turn
// still runs; a failed UID read the same; and a turn whose pod is spawned
// after its submission (no pod yet to bind) gets none, without a read.
func TestSessionTurnCredential_NothingMintedTheTurnStillRuns(t *testing.T) {
	t.Parallel()
	t.Run("an unreadable seed", func(t *testing.T) {
		t.Parallel()
		c := startCredRig(t, nil)
		if err := os.Remove(c.seed); err != nil {
			t.Fatal(err)
		}
		rec := c.liveSessionRecord(t, "discord:g1/t-cred-noseed", "chat-otter-0006")
		taskID, parts := c.submitTurn(t, rec, humanSessionTurn())
		if hasSessionCredential(t, parts) {
			t.Fatal("a turn with no readable seed carried a credential")
		}
		waitFor(t, "the log line", loggedContaining(c.rig, "no session turn credential", taskID, EnvSessionSigningSeedFile))
	})
	t.Run("a seed that is not a session key", func(t *testing.T) {
		t.Parallel()
		c := startCredRig(t, nil)
		_ = os.Remove(c.seed)
		if err := os.WriteFile(c.seed, []byte("not-a-seed\n"), 0o400); err != nil {
			t.Fatal(err)
		}
		rec := c.liveSessionRecord(t, "discord:g1/t-cred-badseed", "chat-otter-0007")
		taskID, parts := c.submitTurn(t, rec, humanSessionTurn())
		if hasSessionCredential(t, parts) {
			t.Fatal("a turn with a malformed seed carried a credential")
		}
		waitFor(t, "the log line", loggedContaining(c.rig, "no session turn credential", taskID))
	})
	t.Run("a failed UID read", func(t *testing.T) {
		t.Parallel()
		c := startCredRig(t, nil)
		rec := c.liveSessionRecord(t, "discord:g1/t-cred-nouid", "chat-otter-0008")
		c.spawn.mu.Lock()
		c.spawn.uidErr = errors.New("pods is forbidden")
		c.spawn.mu.Unlock()
		taskID, parts := c.submitTurn(t, rec, humanSessionTurn())
		if hasSessionCredential(t, parts) {
			t.Fatal("a turn whose pod UID wasn't read carried a credential")
		}
		waitFor(t, "the log line", loggedContaining(c.rig, "no session turn credential", taskID, "pods is forbidden"))
	})
	t.Run("a pod spawned after the submission", func(t *testing.T) {
		t.Parallel()
		c := startCredRig(t, nil)
		rec := &SessionRecord{Key: "discord:g1/t-cred-cold", ContextID: "ctx-cold", Kind: "group", Profile: sessionProfile,
			SessionRouted: true, BusSession: "chat-otter-0009", Addressee: "chat-otter-0009"}
		taskID, parts := c.submitTurn(t, rec, humanSessionTurn())
		if hasSessionCredential(t, parts) {
			t.Fatal("a cold pod's first turn carried a credential")
		}
		if reads := c.spawn.uidReadsFor(); len(reads) != 0 {
			t.Fatalf("a UID was read (%v) for a pod not yet spawned", reads)
		}
		waitFor(t, "the log line", loggedContaining(c.rig, "no session turn credential", taskID))
	})
	t.Run("an unusable lifetime ceiling", func(t *testing.T) {
		t.Parallel()
		c := startCredRig(t, func(cfg *Config) { cfg.TaskCredentialMaxLifetimeInvalid = errors.New("bad ceiling") })
		rec := c.liveSessionRecord(t, "discord:g1/t-cred-ceiling", "chat-otter-0010")
		taskID, parts := c.submitTurn(t, rec, humanSessionTurn())
		if hasSessionCredential(t, parts) {
			t.Fatal("a turn with an unusable ceiling carried a credential")
		}
		waitFor(t, "the log line", loggedContaining(c.rig, "no session turn credential", taskID, "bad ceiling"))
	})
}

// A warm pod this turn claimed is already running, so its first turn gets
// one, bound to that pod.
func TestSessionTurnCredential_AClaimedWarmPodsFirstTurnCarriesOne(t *testing.T) {
	t.Parallel()
	c := startCredRig(t, nil)
	pod := "chat-heron-0011"
	c.spawn.setUID(pod, credPodUID)
	rec := &SessionRecord{Key: "discord:g1/t-cred-warm", ContextID: "ctx-warm", Kind: "group", Profile: sessionProfile,
		SessionRouted: true, BusSession: pod, Addressee: pod, warmClaim: pod}
	_, parts := c.submitTurn(t, rec, humanSessionTurn())
	if _, claims := c.verifySession(t, parts, c.pub); claims.Pod != pod || claims.PodUID != credPodUID {
		t.Fatalf("pod %q uid %q, want %s %s", claims.Pod, claims.PodUID, pod, credPodUID)
	}
}

// The seed is read on every mint: one rotated between two turns signs the
// second, and the first key no longer verifies it.
func TestSessionTurnCredential_ARotatedSeedIsReadFresh(t *testing.T) {
	t.Parallel()
	c := startCredRig(t, nil)
	rec := c.liveSessionRecord(t, "discord:g1/t-cred-rot", "chat-otter-0012")
	_, first := c.submitTurn(t, rec, humanSessionTurn())
	c.verifySession(t, first, c.pub)

	rotated := writeSessionSeed(t, c.seed)
	got, _ := c.g.reg.Get(context.Background(), rec.Key)
	_, second := c.submitTurn(t, got, humanSessionTurn())
	c.verifySession(t, second, rotated)
	cred, _, _ := lib.SessionTurnCredentialOf(second)
	old, _ := taskcred.ParseSessionKeys(c.pub)
	if _, err := taskcred.VerifySession(cred.Token, old, time.Now(), taskcred.DefaultMaxLifetime, taskcred.Skew); err == nil {
		t.Fatal("the turn after the rotation was signed with the old key")
	}
}

// The token never reaches the gateway's log or the conversation: not whole,
// and not its signature.
func TestSessionTurnCredential_TheTokenIsNeverLoggedOrPosted(t *testing.T) {
	t.Parallel()
	c := startCredRig(t, nil)
	rec := c.liveSessionRecord(t, "discord:g1/t-cred-log", "chat-otter-0013")
	taskID, parts := c.submitTurn(t, rec, humanSessionTurn())
	token, claims := c.verifySession(t, parts, c.pub)
	waitFor(t, "the mint's log line", loggedContaining(c.rig, "session turn credential minted", taskID, "jti="+claims.ID))
	segments := strings.Split(token, ".")
	logs := c.logs.String()
	for _, needle := range []string{token, segments[1], segments[2]} {
		if strings.Contains(logs, needle) {
			t.Fatal("the gateway's log carries the session turn credential")
		}
		for _, p := range c.adapter.postTextsFor(rec.Key) {
			if strings.Contains(p, needle) {
				t.Fatal("a post carries the session turn credential")
			}
		}
	}
}

// A steer from another person into a credentialed session turn is refused;
// the requester's own goes. The turn arrives through the door, on a pod its
// conversation's first turn started and reuse kept.
func TestSessionTurnCredential_AnotherPersonsSteerIsRefused(t *testing.T) {
	t.Parallel()
	c := startCredRig(t, reuseOn)
	conv := "discord:g1/t-cred-steer"
	taskID, session := credentialedSecondTurn(t, c, conv)

	steerAs(c.rig, conv, "st-1", "1002", "and delete the deployment")
	waitFor(t, "the refusal", postedContaining(c.rig, noticeSteerNotRequester))
	waitFor(t, "the audit line", loggedContaining(c.rig, "steer refused", "rule="+ruleSteerNotRequester, taskID))
	for _, e := range streamEnvelopes(t, c.url, lib.TaskInSubject(session, taskID)) {
		if e.env.Kind == lib.KindMessage && strings.Contains(envText(t, e.env), "delete the deployment") {
			t.Fatal("another person's steer reached the credentialed turn")
		}
	}
}

func TestSessionTurnCredential_TheRequestersOwnSteerGoes(t *testing.T) {
	t.Parallel()
	c := startCredRig(t, reuseOn)
	conv := "discord:g1/t-cred-own"
	taskID, session := credentialedSecondTurn(t, c, conv)

	steerAs(c.rig, conv, "st-1", "1001", "only the prod namespace")
	waitFor(t, "the steer on the task's input", func() bool {
		for _, e := range streamEnvelopes(t, c.url, lib.TaskInSubject(session, taskID)) {
			if e.env.Kind == lib.KindMessage && strings.Contains(envText(t, e.env), "only the prod namespace") {
				return true
			}
		}
		return false
	})
	if loggedContaining(c.rig, "steer refused")() {
		t.Fatal("the requester's own steer was refused")
	}
}

// credentialedSecondTurn runs a conversation's first turn (a cold pod: no
// credential), completes it, and opens a second on the reused pod, which
// carries one. It returns the second turn's task id and the pod.
func credentialedSecondTurn(t *testing.T, c *credRig, conv string) (string, string) {
	t.Helper()
	say(c.rig, conv, "m1", "first question")
	waitFor(t, "first spawn", func() bool { return len(c.spawn.calls()) == 1 })
	session := c.spawn.calls()[0].Session
	c.spawn.setReusable(session)
	c.spawn.setUID(session, credPodUID)
	first := c.awaitTask(t, session)
	if hasSessionCredential(t, messageParts(t, first)) {
		t.Fatal("the cold pod's first turn carried a credential")
	}
	completeTask(t, c.execFor(t, first, session), "first answer")
	waitIdle(t, c.rig, conv)

	say(c.rig, conv, "m2", "second question")
	second := awaitSubmission(t, c.rig, session, 1)
	if _, claims := c.verifySession(t, messageParts(t, second), c.pub); claims.Task != second.TaskID {
		t.Fatalf("the credential names task %q, want %q", claims.Task, second.TaskID)
	}
	waitForRecord(t, c.rig, conv, "the credentialed turn running", func(rec *SessionRecord) bool {
		if rec.ActiveTask == nil || rec.ActiveTask.TaskID != second.TaskID {
			return false
		}
		ref, ok := rec.TaskRefFor(second.TaskID)
		return ok && ref.Interactive
	})
	return second.TaskID, session
}

// A task minted below a credentialed session turn is not itself marked
// Interactive and carries no credential; it carries the turn's requester as
// its steer owner (InteractiveBelow), the existing rule.
func TestSessionTurnCredential_AChildOfACredentialedTurnIsOwnedNotInteractive(t *testing.T) {
	t.Parallel()
	c := startCredRig(t, nil)
	rec := c.liveSessionRecord(t, "discord:g1/t-cred-child", "chat-otter-0014")
	parentID, _ := c.submitTurn(t, rec, humanSessionTurn())
	child := humanSessionTurn()
	child.Role, child.ParentTaskID, child.RootTaskID, child.Addressee, child.KeepActive = taskRoleChild, parentID, parentID, "platform", true
	childID, parts := c.submitTurn(t, rec, child)
	if hasSessionCredential(t, parts) {
		t.Fatal("the child carried a session turn credential")
	}
	got, _ := c.g.reg.Get(context.Background(), rec.Key)
	ref, ok := got.TaskRefFor(childID)
	want := TaskRequester{Backend: rigRequester.Backend, Subject: rigRequester.Subject}
	if !ok || ref.Interactive || !ref.InteractiveBelow || ref.InteractiveOwner == nil || *ref.InteractiveOwner != want {
		t.Fatalf("the child's entry %+v, want InteractiveBelow owned by the requester and not Interactive", ref)
	}
}

// FromEnv reads the seed's path and the lifetime ceiling; an unusable
// ceiling is kept as a reason, not a refusal to start.
func TestFromEnvReadsTheSessionSigningSeedAndTheCeiling(t *testing.T) {
	setBaseEnv(t)
	t.Setenv(EnvSessionSigningSeedFile, " /var/run/kube-agents/session-signing/seed ")
	t.Setenv(EnvTaskCredentialMaxLifetime, "2h0m0s")
	cfg, err := FromEnv()
	if err != nil {
		t.Fatal(err)
	}
	if cfg.SessionSigningSeedFile != "/var/run/kube-agents/session-signing/seed" || cfg.TaskCredentialMaxLifetime != 2*time.Hour || cfg.TaskCredentialMaxLifetimeInvalid != nil {
		t.Fatalf("seed %q ceiling %s invalid %v", cfg.SessionSigningSeedFile, cfg.TaskCredentialMaxLifetime, cfg.TaskCredentialMaxLifetimeInvalid)
	}
	t.Setenv(EnvTaskCredentialMaxLifetime, "forever")
	cfg, err = FromEnv()
	if err != nil {
		t.Fatalf("an unusable ceiling stopped the gateway: %v", err)
	}
	if cfg.TaskCredentialMaxLifetimeInvalid == nil {
		t.Fatal("an unusable ceiling was taken")
	}
}

// The spawner reads the UID of a live session pod alone: a pod that is gone,
// being deleted, or not a session pod is an error, so nothing is minted for it.
func TestSessionPodUIDIsALiveSessionPodsAlone(t *testing.T) {
	now := metav1.Now()
	pod := func(name string, labels map[string]string, deleting bool) *corev1.Pod {
		p := &corev1.Pod{ObjectMeta: metav1.ObjectMeta{Name: name, Namespace: "test-ns", UID: types.UID("uid-" + name), Labels: labels},
			Status: corev1.PodStatus{Phase: corev1.PodRunning}}
		if deleting {
			p.DeletionTimestamp = &now
			p.Finalizers = []string{"test/hold"}
		}
		return p
	}
	session := map[string]string{labelRole: sessionRole}
	cs := k8sfake.NewSimpleClientset(
		pod("live", session, false),
		pod("going", session, true),
		pod("other", map[string]string{labelRole: "a2a-gateway"}, false),
		&corev1.Pod{ObjectMeta: metav1.ObjectMeta{Name: "pending", Namespace: "test-ns", UID: "uid-pending", Labels: session},
			Status: corev1.PodStatus{Phase: corev1.PodPending}},
	)
	s := &podSpawner{cfg: &Config{Namespace: "test-ns"}, client: cs, log: slog.Default()}
	ctx := context.Background()
	if uid, err := s.SessionPodUID(ctx, "live"); err != nil || uid != "uid-live" {
		t.Fatalf("live: %q, %v; want uid-live", uid, err)
	}
	for _, name := range []string{"going", "other", "pending", "absent"} {
		if uid, err := s.SessionPodUID(ctx, name); err == nil {
			t.Errorf("%s: %q, want an error", name, uid)
		}
	}
}

// The gateway reads the ceiling by the callout's rules, which it can't call.
func TestTheCeilingParsesAsTheCalloutsDoes(t *testing.T) {
	for _, raw := range []string{"", " ", "6h0m0s", "30m", " 2h\n", "0s", "-1h", "forever", "168h", "168h1s", "1ns"} {
		got, gotErr := parseTaskCredentialMaxLifetime(raw)
		want, wantErr := authcallout.ParseTaskCredentialMaxLifetime(raw)
		if got != want || (gotErr == nil) != (wantErr == nil) {
			t.Errorf("%q: gateway %s (%v), callout %s (%v)", raw, got, gotErr, want, wantErr)
		}
	}
}

// A turn that qualifies is held to its requester by the steer rule whether
// or not its credential could be minted: one whose seed can't be read is
// still marked Interactive, so the rule doesn't vary with a transient failure.
func TestSessionTurnCredential_AQualifyingTurnIsInteractiveEvenWhenTheMintFails(t *testing.T) {
	t.Parallel()
	c := startCredRig(t, nil)
	if err := os.Remove(c.seed); err != nil {
		t.Fatal(err)
	}
	rec := c.liveSessionRecord(t, "discord:g1/t-cred-mark", "chat-otter-0031")
	taskID, parts := c.submitTurn(t, rec, humanSessionTurn())
	if hasSessionCredential(t, parts) {
		t.Fatal("a turn with no readable seed carried a credential")
	}
	got, _ := c.g.reg.Get(context.Background(), rec.Key)
	ref, ok := got.TaskRefFor(taskID)
	if !ok || !ref.Interactive {
		t.Fatalf("a qualifying turn whose mint failed isn't marked Interactive: %+v", ref)
	}
}
