package gateway

import (
	"bytes"
	"context"
	"encoding/json"
	"os"
	"path/filepath"
	"reflect"
	"strings"
	"testing"

	"github.com/gke-labs/kube-agents/a2a/capability"
	"github.com/gke-labs/kube-agents/a2a/lib"
)

// The run claims' mint (#5624, Track 7 piece 2b): the gateway sets the
// requester on every profile task a verified human's turn starts and
// interactive on that turn's own root alone, the same on the grant and on the
// submission's authority block, and only once A2A_MINT_RUN_CLAIMS arms it.

// rigRequester is the requester a rig's turn from author 1001 on its discord
// backend names, worked out here from the rig's salt rather than read from
// the gateway.
var rigRequester = capability.Requester{Backend: "discord", Subject: NewPseudonymizer([]byte("test-salt")).Hash("1001")}

func armRunClaims(c *Config) { c.MintRunClaims = true }

// startClaimsProfileRig is startProfileRig with the mint armed or not, and
// a chat profile that delegates.
func startClaimsProfileRig(t *testing.T, mint bool) *rig {
	t.Helper()
	scope := filepath.Join(t.TempDir(), "scope.json")
	if err := os.WriteFile(scope, []byte(`{"present":true,"projects":["p1"]}`), 0o600); err != nil {
		t.Fatal(err)
	}
	r := startRigWith(t, func(c *Config) {
		c.ScopeFile, c.Namespace, c.MintRunClaims = scope, "kubeagents-system", mint
	})
	r.g.profiles.put("cluster", &lib.AgentCard{Name: "cluster", Parameters: clusterParams, YieldToPinned: true})
	r.g.profiles.put("prod-east", &lib.AgentCard{Name: "prod-east", Parameters: clusterParams, Delegates: true,
		ClusterRef: &lib.ClusterRef{ProjectID: "p1", Location: "us-east1", Cluster: "prod"}})
	r.g.profiles.put("chat", &lib.AgentCard{Name: "chat", Delegates: true})
	return r
}

// startClaimsSessionRig is the fan-out rig (a spawner, the cluster profile,
// the scope listing p1) with the mint armed.
func startClaimsSessionRig(t *testing.T) (*rig, *fakeSpawner) {
	t.Helper()
	scope := filepath.Join(t.TempDir(), "scope.json")
	if err := os.WriteFile(scope, []byte(`{"present":true,"projects":["p1"]}`), 0o600); err != nil {
		t.Fatal(err)
	}
	r, spawn, _ := startObservedRig(t, func(c *Config) {
		c.DelegationWidthMax, c.ScopeFile, c.Namespace, c.MintRunClaims = 2, scope, "kubeagents-system", true
	})
	r.g.profiles.put("cluster", &lib.AgentCard{Name: "cluster", Parameters: clusterParams})
	return r, spawn
}

// authorityKeys is the top-level keys of an authority block.
func authorityKeys(t *testing.T, raw json.RawMessage) map[string]json.RawMessage {
	t.Helper()
	var m map[string]json.RawMessage
	if err := json.Unmarshal(raw, &m); err != nil {
		t.Fatalf("authority block %s: %v", raw, err)
	}
	return m
}

// grantOf is the grant a submission's authority block pins.
func grantOf(t *testing.T, r *rig, env *lib.Envelope) capability.Entry {
	t.Helper()
	ref, present, err := capability.RefFromAuthority(env.Authority)
	if err != nil || !present {
		t.Fatalf("authority grant: %+v, %v, %v", ref, present, err)
	}
	return mintedEntry(t, r.url, &ref)
}

// assertClaims checks a profile submission end to end: the claims the
// dispatcher's reader takes from its authority block are want, its grant
// binds exactly want, and the verifier's own check (PermitsProfile) permits
// the run with the claims the block carries, against the grant the gateway
// minted, checked, and with none when want names any permits it only
// unchecked (the verifier's downgrade), so nothing mints the claims.
func assertClaims(t *testing.T, r *rig, env *lib.Envelope, want capability.RunClaims) {
	t.Helper()
	claimed, err := capability.RunClaimsFromAuthority(env.Authority)
	if err != nil {
		t.Fatalf("the dispatcher's reader refused the block %s: %v", env.Authority, err)
	}
	if !runClaimsEqual(claimed, want) {
		t.Fatalf("block claims %s, want %+v", env.Authority, want)
	}
	entry := grantOf(t, r, env)
	if !runClaimsEqual(capability.RunClaims{Requester: entry.Requester, Interactive: entry.Interactive, ScheduledRun: entry.ScheduledRun}, want) {
		t.Fatalf("grant claims requester %+v interactive %v, want %+v", entry.Requester, entry.Interactive, want)
	}
	if checked, err := capability.PermitsProfile(entry, entry.Profile, entry.Tier, entry.Scope, nil, claimed); err != nil || !checked {
		t.Fatalf("the verifier refuses the block's claims against the gateway's grant, or leaves them unchecked: checked %v, err %v", checked, err)
	}
	if want.Requester != nil || want.Interactive {
		if checked, err := capability.PermitsProfile(entry, entry.Profile, entry.Tier, entry.Scope, nil, capability.RunClaims{}); err != nil || checked {
			t.Fatalf("a run claiming none of the claims the grant binds: checked %v, err %v; want permitted unchecked", checked, err)
		}
	}
}

// submitKindOf is the kind token of taskID's submission subject on profile.
func submitKindOf(t *testing.T, r *rig, profile, taskID string) string {
	t.Helper()
	for _, e := range streamEnvelopes(t, r.url, lib.SubmitSubjectPrefix+profile+".>") {
		if e.env.TaskID == taskID {
			_, _, kind, _, ok := lib.ParseSubmitSubject(e.subject)
			if !ok {
				t.Fatalf("subject %q doesn't parse", e.subject)
			}
			return kind
		}
	}
	t.Fatalf("no submission of %s on %s", taskID, profile)
	return ""
}

func runClaimsEqual(a, b capability.RunClaims) bool {
	if a.Interactive != b.Interactive {
		return false
	}
	if (a.Requester == nil) != (b.Requester == nil) || (a.Requester != nil && *a.Requester != *b.Requester) {
		return false
	}
	return (a.ScheduledRun == nil) == (b.ScheduledRun == nil) && (a.ScheduledRun == nil || *a.ScheduledRun == *b.ScheduledRun)
}

// Unarmed, a block renders exactly as it did before the claims: no runClaims
// key, byte for byte the block's old shape.
func TestRunClaims_UnarmedTheBlockRendersAsBefore(t *testing.T) {
	ps := NewPseudonymizer([]byte("salt"))
	pm := &PrincipalMap{m: map[string]string{"1001": "test:bnaylor"}}
	auth := BuildAuthority(ps, pm.Resolve, "test:bnaylor", "discord", "1001", "principal-map",
		"discord:g/x", "group", []string{"1001"}, true)
	ref := &capability.Ref{Key: "root.t", Revision: 1}
	got := auth.Render(ref)
	// The block's shape before #5624's piece 2b.
	before, err := json.Marshal(struct {
		Requester AuthorityRequester  `json:"requester"`
		Audience  AuthorityAudience   `json:"audience"`
		Via       *AuthorityVia       `json:"via,omitempty"`
		Trigger   *capability.Trigger `json:"trigger,omitempty"`
		Grants    json.RawMessage     `json:"grants"`
	}{auth.Requester, auth.Audience, nil, nil, json.RawMessage(`{"capability":{"key":"root.t","revision":1}}`)})
	if err != nil {
		t.Fatal(err)
	}
	if !bytes.Equal(got, before) {
		t.Fatalf("block = %s\nwant  %s", got, before)
	}
	if _, ok := authorityKeys(t, got)["runClaims"]; ok {
		t.Fatalf("an unarmed block carries runClaims: %s", got)
	}
	// Attribution never carries them, armed or not.
	auth.RunClaims = &AuthorityRunClaims{Requester: &rigRequester, Interactive: true}
	if strings.Contains(string(auth.Attribution()), "runClaims") {
		t.Fatalf("attribution carries the run claims: %s", auth.Attribution())
	}
}

// Unarmed, a human turn's profile task is submitted and granted as before:
// no runClaims key on its block, and a grant binding none.
func TestRunClaims_UnarmedAHumanTurnCarriesNone(t *testing.T) {
	t.Parallel()
	r := startClaimsProfileRig(t, false)
	r.adapter.inbox <- profileTurn("discord:rc/off", "cluster", targetParams("p1", "us-east1", "prod"))
	env := submissionOn(t, r, "prod-east")
	if _, ok := authorityKeys(t, env.Authority)["runClaims"]; ok {
		t.Fatalf("unarmed, the block carries runClaims: %s", env.Authority)
	}
	entry := grantOf(t, r, env)
	raw, err := json.Marshal(entry)
	if err != nil {
		t.Fatal(err)
	}
	if strings.Contains(string(raw), `"requester"`) || strings.Contains(string(raw), `"interactive"`) {
		t.Fatalf("unarmed, the grant binds run claims: %s", raw)
	}
	assertClaims(t, r, env, capability.RunClaims{})
}

// Armed, a human turn's own profile task carries its requester and
// interactive, on the block and on the grant alike.
func TestRunClaims_AHumanTurnsRootCarriesRequesterAndInteractive(t *testing.T) {
	t.Parallel()
	r := startClaimsProfileRig(t, true)
	r.adapter.inbox <- profileTurn("discord:rc/root", "cluster", targetParams("p1", "us-east1", "prod"))
	env := submissionOn(t, r, "prod-east")
	assertClaims(t, r, env, capability.RunClaims{Requester: &rigRequester, Interactive: true})
}

// Required by the plan (#5624, Track 7): a profile task's child is minted a
// fresh root grant, which no Narrows compares with its parent's, so the
// gateway must never mint it interactive. It carries the requester alone,
// on the block and on the grant.
func TestRunClaims_AProfileTasksChildRootNeverCarriesInteractive(t *testing.T) {
	t.Parallel()
	r := startClaimsProfileRig(t, true)
	ctx := context.Background()
	r.adapter.inbox <- profileTurn("discord:rc/child", "chat", nil)
	origin := submissionOn(t, r, "chat")
	if kind := submitKindOf(t, r, "chat", origin.TaskID); kind != lib.SubmitKindTop {
		t.Fatalf("the root was submitted as %q, want %q", kind, lib.SubmitKindTop)
	}
	assertClaims(t, r, origin, capability.RunClaims{Requester: &rigRequester, Interactive: true})
	parent := r.execFor(t, origin, "chat")
	if err := parent.PublishStatus(ctx, lib.StateWorking, false); err != nil {
		t.Fatal(err)
	}
	if err := parent.PublishArtifact(ctx, delegateArtifactWithParameters(t, "prod-east", "look at prod", nil)); err != nil {
		t.Fatal(err)
	}
	child := submissionOn(t, r, "prod-east")
	if kind := submitKindOf(t, r, "prod-east", child.TaskID); kind != lib.SubmitKindChild {
		t.Fatalf("the child was submitted as %q, want %q", kind, lib.SubmitKindChild)
	}
	if strings.Contains(string(child.Authority), `"interactive"`) {
		t.Fatalf("a profile task's child claims interactive: %s", child.Authority)
	}
	assertClaims(t, r, child, capability.RunClaims{Requester: &rigRequester})
}

// A session's delegation to a profile, from a human turn on the session
// route, carries the human's requester without interactive.
func TestRunClaims_ASessionsProfileChildCarriesTheRequesterAlone(t *testing.T) {
	t.Parallel()
	r, spawn := startClaimsSessionRig(t)
	conv := "discord:g1/rc-session"
	exec, _, _ := sessionTurn(t, r, spawn, conv, "check prod-west")
	if err := exec.PublishArtifact(context.Background(), delegateArtifactWithParameters(t, "cluster", "look at prod-west", targetParams("p1", "us-east1", "prod-west"))); err != nil {
		t.Fatal(err)
	}
	child := submissionOn(t, r, "cluster")
	assertClaims(t, r, child, capability.RunClaims{Requester: &rigRequester})
}

// A woken session's delegation to a profile carries the chain's requester
// without interactive.
func TestRunClaims_AWakesProfileChildCarriesTheRequesterAlone(t *testing.T) {
	t.Parallel()
	r, spawn := startClaimsSessionRig(t)
	conv := "discord:g1/rc-wake"
	wake, _, wexec, _ := wokenSession(t, r, spawn, conv, "prod-west needs a PodDisruptionBudget")
	if err := wexec.PublishArtifact(context.Background(), delegateArtifactWithParameters(t, "cluster", "apply it", targetParams("p1", "us-east1", "prod-west"))); err != nil {
		t.Fatal(err)
	}
	var child TaskRef
	waitForRecord(t, r, conv, "the wake's child", func(rec *SessionRecord) bool {
		for _, ref := range rec.Tasks {
			if ref.ParentTaskID == wake.TaskID && ref.Role == taskRoleChild {
				child = ref
				return true
			}
		}
		return false
	})
	assertClaims(t, r, childEnv(t, r, child), capability.RunClaims{Requester: &rigRequester})
}

// Armed, a trigger's run carries no run claims: no human started it.
func TestRunClaims_ATriggerRunCarriesNone(t *testing.T) {
	tr := startTriggerRig(t, armRunClaims)
	reply := tr.submit(t, "schedule", goodScheduleSubmit())
	if reply.Refused != nil || reply.TaskID == "" {
		t.Fatalf("reply = %+v", reply)
	}
	waitFor(t, "the submission", func() bool { return len(tr.submissions()) == 1 })
	var env lib.Envelope
	if err := json.Unmarshal(tr.submissions()[0].Data, &env); err != nil {
		t.Fatal(err)
	}
	if _, ok := authorityKeys(t, env.Authority)["runClaims"]; ok {
		t.Fatalf("a trigger run's block carries runClaims: %s", env.Authority)
	}
	ref, present, err := capability.RefFromAuthority(env.Authority)
	if err != nil || !present {
		t.Fatalf("authority grant: %v %v", present, err)
	}
	entry := readCapEntry(t, tr.url, ref)
	if entry.Requester != nil || entry.Interactive || entry.ScheduledRun != nil {
		t.Fatalf("a trigger run's grant binds run claims: %+v", entry)
	}
}

// claimsGateway is a gateway with only the mint's switch set.
func claimsGateway(mint bool) *Gateway {
	return &Gateway{cfg: &Config{MintRunClaims: mint}}
}

func humanRoot() taskStart {
	return taskStart{
		Requester: TaskRequester{Backend: rigRequester.Backend, Subject: rigRequester.Subject},
		Route:     &profileRoute{Profile: "prod-east", Tier: capability.TierRead, Kind: lib.SubmitKindTop},
	}
}

// Every rule of runClaimsFor, one at a time against a human turn's root.
func TestRunClaimsFor_EachRule(t *testing.T) {
	full := capability.RunClaims{Requester: &rigRequester, Interactive: true}
	requesterOnly := capability.RunClaims{Requester: &rigRequester}
	none := capability.RunClaims{}
	cases := []struct {
		name string
		mint bool
		edit func(*taskStart)
		want capability.RunClaims
	}{
		{"a human turn's root", true, func(*taskStart) {}, full},
		{"unarmed", false, func(*taskStart) {}, none},
		{"no route: platform or a session", true, func(ts *taskStart) { ts.Route = nil }, none},
		// Each child mark alone keeps interactive off.
		{"a child's role", true, func(ts *taskStart) { ts.Role = taskRoleChild }, requesterOnly},
		{"a wake's role", true, func(ts *taskStart) { ts.Role = taskRoleWake }, requesterOnly},
		{"a via", true, func(ts *taskStart) { ts.Authority.Via = &AuthorityVia{TaskID: "task-p", Session: "chat"} }, requesterOnly},
		{"a child submission", true, func(ts *taskStart) { ts.Route.Kind = lib.SubmitKindChild }, requesterOnly},
		// Below a schedule, or at a tier no person holds: none at all.
		{"below a scheduled run", true, func(ts *taskStart) { ts.Scheduled = true }, none},
		{"the unattended tier", true, func(ts *taskStart) { ts.Route.Tier = capability.TierUnattended }, none},
		// A requester that isn't a verified human's: none at all.
		{"a trigger's requester", true, func(ts *taskStart) {
			ts.Requester = TaskRequester{Backend: triggerRequesterBackend, Subject: "compliance-audit"}
		}, none},
		{"no subject", true, func(ts *taskStart) { ts.Requester.Subject = "" }, none},
		{"a subject not in the pseudonym's shape", true, func(ts *taskStart) { ts.Requester.Subject = strings.ToUpper(rigRequester.Subject) }, none},
		{"no backend", true, func(ts *taskStart) { ts.Requester.Backend = "" }, none},
		// The A2A doors' callers reach the door through a program and are
		// held to a rule of their own (doorUnlisted), and the console's
		// users share one author: neither mints, whatever the subject.
		{"the A2A door", true, func(ts *taskStart) { ts.Requester.Backend = a2aBackend }, none},
		{"the Google A2A door", true, func(ts *taskStart) { ts.Requester.Backend = a2aGoogleBackend }, none},
		{"the Entra A2A door", true, func(ts *taskStart) { ts.Requester.Backend = a2aEntraBackend }, none},
		{"the console", true, func(ts *taskStart) { ts.Requester.Backend = consoleBackend }, none},
		{"a backend not listed", true, func(ts *taskStart) { ts.Requester.Backend = "matrix" }, none},
		// Every door a person speaks through mints.
		{"discord", true, func(ts *taskStart) { ts.Requester.Backend = discordBackend }, withBackend(full, discordBackend)},
		{"slack", true, func(ts *taskStart) { ts.Requester.Backend = slackBackend }, withBackend(full, slackBackend)},
		{"google chat", true, func(ts *taskStart) { ts.Requester.Backend = gchatBackend }, withBackend(full, gchatBackend)},
		{"teams", true, func(ts *taskStart) { ts.Requester.Backend = teamsBackend }, withBackend(full, teamsBackend)},
		{"the inject door", true, func(ts *taskStart) { ts.Requester.Backend = injectBackend }, withBackend(full, injectBackend)},
	}
	for _, tc := range cases {
		t.Run(tc.name, func(t *testing.T) {
			ts := humanRoot()
			tc.edit(&ts)
			got := claimsGateway(tc.mint).runClaimsFor(ts)
			if !runClaimsEqual(got, tc.want) {
				t.Fatalf("claims %+v, want %+v", got, tc.want)
			}
			// A grant binding exactly these is well formed: the mint never
			// fails a turn for its claims.
			e := capability.Entry{Tier: capability.TierRead, Scope: "namespace/kubeagents-system", Profile: "prod-east",
				Delegate: profileGrantDelegate, Requester: got.Requester, Interactive: got.Interactive}
			if ts.Route != nil {
				e.Tier = ts.Route.Tier
			}
			if err := e.Validate(); err != nil {
				t.Fatalf("the grant these claims make is refused: %v", err)
			}
		})
	}
}

// The block's runClaims are startTaskWith's to set: one carried in on the
// block it is handed (as from an earlier task's) is replaced, never minted
// beside a grant that doesn't bind it.
func TestRunClaims_ACarriedBlockClaimIsReplaced(t *testing.T) {
	t.Parallel()
	r := startClaimsProfileRig(t, false)
	rec := &SessionRecord{Key: "discord:rc/carried", ContextID: "ctx-carried", Addressee: "prod-east"}
	if err := r.g.reg.Create(context.Background(), rec); err != nil {
		t.Fatal(err)
	}
	ts := humanRoot()
	ts.Text = "look"
	ts.Route.Scope = "project/p1/location/us-east1/cluster/prod"
	ts.Route.Params = targetParams("p1", "us-east1", "prod")
	ts.Authority = BuildAuthority(r.g.ps, func(string) string { return "" }, "test:bnaylor", "discord", "1001", "principal-map", rec.Key, "dm", nil, true)
	ts.Authority.RunClaims = &AuthorityRunClaims{Requester: &rigRequester, Interactive: true}
	if _, ok := r.g.startTaskWith(context.Background(), rec, ts); !ok {
		t.Fatal("not started")
	}
	env := submissionOn(t, r, "prod-east")
	assertClaims(t, r, env, capability.RunClaims{})
}

// The mint is off unless A2A_MINT_RUN_CLAIMS is exactly "true": no other
// spelling, case or padding turns it on.
func TestFromEnvMintRunClaimsIsOffByDefault(t *testing.T) {
	setBaseEnv(t)
	for value, want := range map[string]bool{
		"": false, "false": false, "yes": false, "1": false, "TRUE": false, "True": false, " true": false, "true ": false,
		"true": true,
	} {
		t.Setenv(EnvMintRunClaims, value)
		cfg, err := FromEnv()
		if err != nil || cfg.MintRunClaims != want {
			t.Fatalf("%s=%q: MintRunClaims %v (err %v), want %v", EnvMintRunClaims, value, cfg != nil && cfg.MintRunClaims, err, want)
		}
	}
}

// withBackend is c with its requester's backend set to backend.
func withBackend(c capability.RunClaims, backend string) capability.RunClaims {
	r := *c.Requester
	r.Backend = backend
	c.Requester = &r
	return c
}

// TestTheAuditAndMembershipPseudonymsStaySeparate: the block's requester
// subject is the audit pseudonym (the raw id's hash, which the audit join
// keys on), and the run claims' requester is the membership pseudonym
// (requesterSubject, which tier membership and the allow lists key on). For a
// mixed-case Google Chat id the two differ, and each is what its consumer
// expects.
func TestTheAuditAndMembershipPseudonymsStaySeparate(t *testing.T) {
	ps := NewPseudonymizer([]byte("test-salt"))
	const author = "Alice@Corp.example"
	block := BuildAuthority(ps, func(string) string { return "" }, author, gchatBackend, author, "v", "conv", "group", nil, true)
	if want := AuditSubject(ps.Hash(author)); block.Requester.Subject != want {
		t.Errorf("block subject %q, want the raw id's hash %q (the audit join keys on it)", block.Requester.Subject, want)
	}
	membership := requesterSubject(ps, gchatBackend, author)
	if membership != ps.Hash("alice@corp.example") {
		t.Fatalf("membership subject %q isn't the lowercased id's hash", membership)
	}
	ts := humanRoot()
	ts.Requester = TaskRequester{Backend: gchatBackend, Subject: membership}
	got := claimsGateway(true).runClaimsFor(ts)
	if got.Requester == nil || got.Requester.Subject != membership {
		t.Fatalf("run claims requester %+v, want the membership subject %q", got.Requester, membership)
	}
	if string(block.Requester.Subject) == got.Requester.Subject {
		t.Fatal("the audit and membership subjects agree for a mixed-case id, so this test no longer shows they are separate")
	}
}

// TestTheAuditSubjectIsItsOwnType: the block's requester subject is an
// AuditSubject, and every subject an authorization check reads (a task's
// requester, which tier membership, the allow lists and the delegation
// checks take, and the run claims' requester, which the schedule creator and
// #6791's write rule will take) is a plain string. So handing the audit
// pseudonym to one of those checks doesn't compile without a visible
// conversion: nothing compares the two by accident.
func TestTheAuditSubjectIsItsOwnType(t *testing.T) {
	audit := reflect.TypeOf(AuthorityRequester{}).Field(2)
	if audit.Name != "Subject" || audit.Type != reflect.TypeOf(AuditSubject("")) {
		t.Fatalf("AuthorityRequester.%s is %v, want Subject of type AuditSubject", audit.Name, audit.Type)
	}
	for name, typ := range map[string]reflect.Type{
		"TaskRequester":        reflect.TypeOf(TaskRequester{}),
		"capability.Requester": reflect.TypeOf(capability.Requester{}),
	} {
		f, ok := typ.FieldByName("Subject")
		if !ok || f.Type.Kind() != reflect.String || f.Type == reflect.TypeOf(AuditSubject("")) {
			t.Errorf("%s.Subject is %v, want a plain string (the membership pseudonym)", name, f.Type)
		}
	}
}

// TestAnInjectAuthorOutsideTheEvalNamespaceMintsNothing: on an armed gateway,
// an inject author whose map entry isn't an eval identity is refused at the
// door (resolveInjectPrincipal), so no task starts and no claims are minted.
// The inject door mints only for eval principals.
func TestAnInjectAuthorOutsideTheEvalNamespaceMintsNothing(t *testing.T) {
	t.Parallel()
	mapFile := filepath.Join(t.TempDir(), "inject-principal-map")
	fixture := injectPrincipalPrefix + "5005 serviceAccount:agent@project.iam.gserviceaccount.com\n" +
		injectPrincipalPrefix + injectTestAuthor + " " + injectTestPrincipal + "\n"
	if err := os.WriteFile(mapFile, []byte(fixture), 0o600); err != nil {
		t.Fatal(err)
	}
	r := startInjectRigWith(t, func(c *Config) {
		c.MintRunClaims = true
		c.InjectPrincipalMapPath = mapFile
	})
	reply := r.inject(t, "case-not-eval", "5005", "make me a schedule")
	if reply.Accepted || reply.TaskID != "" {
		t.Fatalf("a non-eval inject author started a task on an armed gateway: %+v", reply)
	}
	if envs := inSubjectEnvelopes(t, r.url, "platform"); len(envs) != 0 {
		t.Fatalf("a non-eval inject author reached the bus: %d envelopes", len(envs))
	}
}
