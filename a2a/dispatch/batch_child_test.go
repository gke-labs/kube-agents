package dispatch

import (
	"context"
	"encoding/json"
	"fmt"
	"slices"
	"strings"
	"testing"
	"time"

	"github.com/gke-labs/kube-agents/a2a/capability"
	"github.com/gke-labs/kube-agents/a2a/lib"
	"github.com/gke-labs/kube-agents/a2a/taskcred"
)

// batchMember is member i (1-based) of a batch on clusterParams' project and
// location: member 1 is clusterParams' own cluster.
func batchMember(i int) lib.TaskTarget {
	return lib.TaskTarget{Project: clusterParams["project"], Location: clusterParams["location"], Cluster: fmt.Sprintf("prod-%d", i)}
}

func batchMembers(n int) []lib.TaskTarget {
	out := make([]lib.TaskTarget, n)
	for i := range out {
		out[i] = batchMember(i + 1)
	}
	return out
}

func memberScope(t lib.TaskTarget) capability.Scope {
	return capability.Scope(fmt.Sprintf("project/%s/location/%s/cluster/%s", t.Project, t.Location, t.Cluster))
}

// batchEnv is a child submission naming the batch members targets beside
// params, written straight to the wire (so a batch lib.TaskParametersPart
// would refuse can be sent), with the child-script claim raw ("" for none)
// and extra authority fields (each starting with a comma).
func batchEnv(t *testing.T, capKey, raw, extra string, params map[string]string, targets []lib.TaskTarget, changeRequested bool) *lib.Envelope {
	t.Helper()
	data, err := json.Marshal(map[string]any{"taskParameters": map[string]any{"parameters": params, "targets": targets, "changeRequested": changeRequested}})
	if err != nil {
		t.Fatal(err)
	}
	msg := lib.Message{Role: "user", MessageID: "m-task-1", Parts: []lib.Part{{Kind: "text", Text: "do the thing"}, {Kind: "data", Data: data}}}
	payload, err := json.Marshal(msg)
	if err != nil {
		t.Fatal(err)
	}
	block := fmt.Sprintf(`{"grants":{"capability":{"key":%q,"revision":1}}`, capKey)
	if raw != "" {
		block += `,"childScript":` + raw
	}
	env, err := lib.NewMessageEnvelope(lib.Party{Session: "gateway", AgentType: "a2a-gateway"}, "task-1", "ctx-task-1", "corr-task-1", payload,
		lib.WithTo(lib.Party{Session: "tse"}), lib.WithAuthority(json.RawMessage(block+extra+"}")))
	if err != nil {
		t.Fatal(err)
	}
	return env
}

func scriptBatchEnv(t *testing.T, targets []lib.TaskTarget) *lib.Envelope {
	t.Helper()
	return batchEnv(t, "cap-a", `"stall-watch"`, "", clusterParams, targets, false)
}

// A batch script child (#9950) is asked about once per member, in member
// order, each on that member's own cluster scope with the child script and
// no trigger; admission hands on the members, in order, for the holding.
func TestABatchScriptChildIsCheckedOncePerMember(t *testing.T) {
	t.Parallel()
	d, v, snap, prof, hk := childScriptAdmission(t)
	members := batchMembers(3)
	adm, ref, err := d.admit(context.Background(), quietLog(), &envDelivery{env: scriptBatchEnv(t, members)}, snap, prof, hk, time.Now())
	if err != nil || ref != nil {
		t.Fatalf("admit: refusal %+v, err %v", ref, err)
	}
	var want []string
	for _, m := range members {
		want = append(want, fmt.Sprintf("cap-a|tse|read|%s", memberScope(m)))
	}
	if got := v.callList(); !slices.Equal(got, want) {
		t.Errorf("verifier calls %q; want one per member in order %q", got, want)
	}
	if got := v.childScriptList(); !slices.Equal(got, []string{"stall-watch", "stall-watch", "stall-watch"}) {
		t.Errorf("verifier asked with child scripts %q", got)
	}
	for i, trig := range v.triggers {
		if trig != nil {
			t.Errorf("call %d carried trigger %+v; want none", i+1, trig)
		}
	}
	var gotMembers []lib.TaskTarget
	for _, m := range adm.members {
		gotMembers = append(gotMembers, lib.TaskTarget{Project: m.Project, Location: m.Location, Cluster: m.Cluster})
	}
	if !slices.Equal(gotMembers, members) || adm.childScript != "stall-watch" || adm.cluster == nil || adm.cluster.Cluster != "prod-1" {
		t.Errorf("admitted members %+v, child script %q, cluster %+v", adm.members, adm.childScript, adm.cluster)
	}
}

// One member the grant doesn't reach refuses the whole task, naming it:
// a batch is never admitted in part.
func TestOneRefusedMemberRefusesTheWholeBatch(t *testing.T) {
	t.Parallel()
	d, v, snap, prof, hk := childScriptAdmission(t)
	v.refuseTarget = map[capability.Scope]bool{memberScope(batchMember(2)): true}
	adm, ref, err := d.admit(context.Background(), quietLog(), &envDelivery{env: scriptBatchEnv(t, batchMembers(3))}, snap, prof, hk, time.Now())
	if err != nil || ref == nil || ref.reason != ReasonVerifierRefused || !strings.Contains(ref.detail, "batch member 2 ("+string(memberScope(batchMember(2)))+")") {
		t.Fatalf("refusal %+v, err %v; want the verifier's refusal naming member 2", ref, err)
	}
	if adm.members != nil || adm.childScript != "" {
		t.Errorf("a refused batch handed on members %+v, child script %q", adm.members, adm.childScript)
	}
	if _, cached := d.verified[hk]; cached {
		t.Error("a refused batch left a permit cached")
	}
}

// A verifier that permits a member without comparing the child script (one
// from before the claim) refuses the batch, as it refuses a single script
// child.
func TestABatchMemberPermittedUncheckedRefusesTheBatch(t *testing.T) {
	t.Parallel()
	d, v, snap, prof, hk := childScriptAdmission(t)
	v.uncheckedScript = true
	_, ref, err := d.admit(context.Background(), quietLog(), &envDelivery{env: scriptBatchEnv(t, batchMembers(2))}, snap, prof, hk, time.Now())
	if err != nil || ref == nil || ref.reason != ReasonVerifierRefused || !strings.Contains(ref.detail, "batch member 1") || !strings.Contains(ref.detail, "did not compare the child script") {
		t.Errorf("refusal %+v, err %v; want the unchecked child script refused", ref, err)
	}
}

// Every batch outside its shape is refused before the verifier is asked:
// a member twice, more than lib.BatchTargetsMax, a member that is no full
// cluster, a first member other than the parameters' cluster, members on a
// task that is not a script child or not a child at all, and a batch that
// asks for a change.
func TestAdmissionRefusesABatchOutsideItsShape(t *testing.T) {
	t.Parallel()
	edit := func(f func(ts []lib.TaskTarget)) []lib.TaskTarget { ts := batchMembers(3); f(ts); return ts }
	for name, tc := range map[string]struct {
		env    func(t *testing.T) *lib.Envelope
		kind   string
		reason string
		detail string
	}{
		"a member twice": {env: func(t *testing.T) *lib.Envelope {
			return scriptBatchEnv(t, edit(func(ts []lib.TaskTarget) { ts[2] = ts[1] }))
		}, reason: ReasonParametersInvalid, detail: "named twice"},
		"too many members": {env: func(t *testing.T) *lib.Envelope { return scriptBatchEnv(t, batchMembers(lib.BatchTargetsMax+1)) },
			reason: ReasonParametersInvalid, detail: "at most 12"},
		"a member with no cluster": {env: func(t *testing.T) *lib.Envelope {
			return scriptBatchEnv(t, edit(func(ts []lib.TaskTarget) { ts[1].Cluster = "" }))
		}, reason: ReasonParametersInvalid, detail: "task target 2"},
		"a first member that isn't the parameters' cluster": {env: func(t *testing.T) *lib.Envelope {
			return scriptBatchEnv(t, edit(func(ts []lib.TaskTarget) { ts[0], ts[1] = ts[1], ts[0] }))
		}, reason: ReasonParametersInvalid, detail: "batch member 1"},
		"members with no cluster parameters": {env: func(t *testing.T) *lib.Envelope {
			return batchEnv(t, "cap-a", `"stall-watch"`, "", map[string]string{}, batchMembers(2), false)
		}, reason: ReasonParametersInvalid, detail: "name no cluster for its first member"},
		"members on a child with no child script": {env: func(t *testing.T) *lib.Envelope {
			return batchEnv(t, "cap-a", "", "", clusterParams, batchMembers(2), false)
		}, reason: ReasonParametersInvalid, detail: "for a script child alone"},
		"members on a top-level task": {env: func(t *testing.T) *lib.Envelope {
			return batchEnv(t, "cap-a", "", "", clusterParams, batchMembers(2), false)
		}, kind: lib.SubmitKindTop, reason: ReasonParametersInvalid, detail: "for a script child alone"},
		"members on a top-level task claiming a child script": {env: func(t *testing.T) *lib.Envelope { return scriptBatchEnv(t, batchMembers(2)) },
			kind: lib.SubmitKindTop, reason: ReasonVerifierRefused, detail: "not a child"},
		"a batch asking for a change": {env: func(t *testing.T) *lib.Envelope {
			return batchEnv(t, "cap-a", `"stall-watch"`, "", clusterParams, batchMembers(2), true)
		}, reason: ReasonParametersInvalid, detail: "asks for no change"},
	} {
		d, v, snap, prof, hk := childScriptAdmission(t)
		if tc.kind != "" {
			hk.kind = tc.kind
		}
		adm, ref, err := d.admit(context.Background(), quietLog(), &envDelivery{env: tc.env(t)}, snap, prof, hk, time.Now())
		if err != nil || ref == nil || ref.reason != tc.reason || !strings.Contains(ref.detail, tc.detail) {
			t.Errorf("%s: refusal %+v, err %v; want %s (%q)", name, ref, err, tc.reason, tc.detail)
		}
		if adm.members != nil || adm.childScript != "" {
			t.Errorf("%s: admitted members %+v, child script %q", name, adm.members, adm.childScript)
		}
		if n := len(v.callList()); n != 0 {
			t.Errorf("%s: %d verifier calls; want none", name, n)
		}
	}
}

// taskBatch holds what the wire can't: the first member is the
// parameters' cluster, a project target takes no batch, and each member it
// is handed is a full cluster, since each is minted a cluster credential.
func TestTaskBatchHoldsTheMembersToTheTasksCluster(t *testing.T) {
	t.Parallel()
	prof := testProfile("tse", 1, "read")
	cluster := &taskcred.Target{Project: "proj-1", Location: "us-central1", Cluster: "prod-1"}
	if members, bad := taskBatch(prof, nil, cluster); members != nil || bad != "" {
		t.Errorf("no members: %+v, %q; want no batch", members, bad)
	}
	members, bad := taskBatch(prof, batchMembers(2), cluster)
	if len(members) != 2 || bad != "" || members[0] != *cluster || members[1].Cluster != "prod-2" {
		t.Errorf("two members: %+v, %q", members, bad)
	}
	if _, bad := taskBatch(prof, batchMembers(2), &taskcred.Target{Project: "proj-1"}); !strings.Contains(bad, "no cluster for its first member") {
		t.Errorf("a batch under a project target: %q; want it refused", bad)
	}
	noLocation := batchMembers(2)
	noLocation[1].Location = ""
	if _, bad := taskBatch(prof, noLocation, cluster); !strings.Contains(bad, "batch member 2 is not a full cluster") {
		t.Errorf("a member with no location: %q; want it refused", bad)
	}
}

// A pinned profile (spec.clusterRef) takes no batch: the gateway sets its
// one cluster from the pin, and nothing would hold members 2 to n to it.
func TestAPinnedProfileTakesNoBatch(t *testing.T) {
	t.Parallel()
	d, v, snap, prof, hk := childScriptAdmission(t)
	prof.Pinned = true
	snap.Profiles = []lib.DispatchProfile{prof}
	_, ref, err := d.admit(context.Background(), quietLog(), &envDelivery{env: scriptBatchEnv(t, batchMembers(2))}, snap, prof, hk, time.Now())
	if err != nil || ref == nil || ref.reason != ReasonParametersInvalid || !strings.Contains(ref.detail, "profile tse is pinned to one cluster, so it takes no batch") {
		t.Errorf("refusal %+v, err %v; want the pinned profile refused", ref, err)
	}
	if n := len(v.callList()); n != 0 {
		t.Errorf("%d verifier calls; want none", n)
	}
	// The same profile still takes a single script child on its pin.
	d, _, snap, prof, hk = childScriptAdmission(t)
	prof.Pinned = true
	snap.Profiles = []lib.DispatchProfile{prof}
	if _, ref, err := d.admit(context.Background(), quietLog(), &envDelivery{env: childScriptEnv(t, "cap-a", `"stall-watch"`, clusterParams)}, snap, prof, hk, time.Now()); err != nil || ref != nil {
		t.Errorf("a pinned profile's single script child: refusal %+v, err %v", ref, err)
	}
}

// A permit is reused only for exactly the members it was given for, in the
// same order: a cached permit for {X} doesn't cover {X, Y}, and a single
// target's doesn't cover a batch of that one target, so the verifier is
// asked again each time.
func TestACachedPermitCoversOnlyTheSameMembersInOrder(t *testing.T) {
	t.Parallel()
	d, v, snap, prof, hk := childScriptAdmission(t)
	now := time.Now()
	admit := func(env *lib.Envelope) {
		t.Helper()
		if _, ref, err := d.admit(context.Background(), quietLog(), &envDelivery{env: env}, snap, prof, hk, now); err != nil || ref != nil {
			t.Fatalf("admit: refusal %+v, err %v", ref, err)
		}
	}
	admit(childScriptEnv(t, "cap-a", `"stall-watch"`, clusterParams))
	admit(scriptBatchEnv(t, batchMembers(1)))
	if n := len(v.callList()); n != 2 {
		t.Fatalf("%d verifier calls after a single target then a batch of it; want 2", n)
	}
	admit(scriptBatchEnv(t, batchMembers(2)))
	if n := len(v.callList()); n != 4 {
		t.Fatalf("%d verifier calls after {X} then {X,Y}; want {X,Y} asked afresh (4)", n)
	}
	admit(scriptBatchEnv(t, batchMembers(2)))
	if n := len(v.callList()); n != 4 {
		t.Errorf("%d verifier calls after {X,Y} twice; want the second covered (4)", n)
	}
	admit(childScriptEnv(t, "cap-a", `"stall-watch"`, clusterParams))
	if n := len(v.callList()); n != 5 {
		t.Errorf("%d verifier calls after {X,Y} then the single X; want it asked afresh (5)", n)
	}

	x, y := taskcred.Target{Project: "p", Location: "l", Cluster: "x"}, taskcred.Target{Project: "p", Location: "l", Cluster: "y"}
	xy := permit{members: []taskcred.Target{x, y}}
	if xy.covers(permit{members: []taskcred.Target{y, x}}) {
		t.Error("a permit for {X,Y} covers {Y,X}")
	}
	if (permit{}).covers(permit{members: []taskcred.Target{x}}) || (permit{members: []taskcred.Target{x}}).covers(permit{}) {
		t.Error("a single target's permit and a batch's cover each other")
	}
}

// Each member is held to the parent's scope as the task's own target is: a
// profile parent scoped to one cluster can't send a batch that reads another.
func TestABatchMemberOutsideItsParentsScopeIsRefused(t *testing.T) {
	t.Parallel()
	d, v, snap, prof, hk := childScriptAdmission(t)
	via, err := json.Marshal(capability.Via{TaskID: "task-p", Session: "tse", Scope: memberScope(batchMember(1))})
	if err != nil {
		t.Fatal(err)
	}
	env := batchEnv(t, "cap-a", `"stall-watch"`, `,"via":`+string(via), clusterParams, batchMembers(2), false)
	_, ref, err := d.admit(context.Background(), quietLog(), &envDelivery{env: env}, snap, prof, hk, time.Now())
	if err != nil || ref == nil || ref.reason != ReasonOutsideParentScope || !strings.Contains(ref.detail, string(memberScope(batchMember(2)))) {
		t.Errorf("refusal %+v, err %v; want member 2 outside its parent's scope", ref, err)
	}
	if n := len(v.callList()); n != 0 {
		t.Errorf("%d verifier calls; want none", n)
	}
}

// runBatch submits env as a script child of tse at read on a keyed bus
// with Job mode, answered by v, and returns its one confirm on the Job pod
// and the key to read its tokens with.
func runBatch(t *testing.T, v Verifier, env *lib.Envelope) (lib.DispatchMessage, string) {
	t.Helper()
	b := newBus(t, "tse-0", "job-task-1")
	b.ensure("tse", 2, 0, "read")
	pool := b.worker("tse", "read", "tse-0", answerAccept, time.Second)
	job := b.worker("tse", "read", "job-task-1", answerAccept, time.Second)
	ti := readPermitInstall(2, "tse-0")
	ti.update(func(c *lib.DispatchConfig) { c.Profiles[0].Scripts = []lib.DispatchScript{stallWatch} })
	ti.pool.SetUID("tse", "read", "tse-0", "uid-0")
	ti.pool.Set("tse", "read", "tse-0", "job-task-1")
	ti.pool.SetUID("tse", "read", "job-task-1", "uid-1")
	kp, pub := signingKey(t)
	b.runKeyedWith(ti, kp, 0, v, func(d *Dispatcher) { d.UseJobs(newFakeJobs(0)) })
	if err := b.gateway.Publish(b.ctx, lib.TaskSubmitSubject("tse", "read", lib.SubmitKindChild, "task-1"), env); err != nil {
		t.Fatal(err)
	}
	if ts := b.waitTerminal("task-1", 10*time.Second); ts.state != lib.StateCompleted {
		t.Fatalf("terminal %+v", ts)
	}
	if pool.offerCount() != 0 {
		t.Errorf("the pool pod was offered the batch %d times", pool.offerCount())
	}
	confirms := confirmsOf(job)
	if len(confirms) != 1 {
		t.Fatalf("%d confirms on the Job pod, want one", len(confirms))
	}
	return confirms[0], pub
}

// End to end: a batch script child runs on its own Job, and its confirm
// carries one credential-proxy token per member in member order and no
// ProxyToken, each token a single-cluster child-script token naming its own
// member and nothing wider.
func TestABatchConfirmCarriesOneSingleClusterTokenPerMember(t *testing.T) {
	t.Parallel()
	members := batchMembers(3)
	c, pub := runBatch(t, &fakeVerifier{grantScript: map[string]string{"cap-ok": "stall-watch"}},
		batchEnv(t, "cap-ok", `"stall-watch"`, "", clusterParams, members, false))
	if c.ProxyToken != "" {
		t.Error("a batch confirm carries a ProxyToken; an older worker would run the script on it")
	}
	if err := c.Validate(); err != nil {
		t.Errorf("the batch confirm does not validate: %v", err)
	}
	if len(c.ProxyTokens) != len(members) {
		t.Fatalf("%d proxy tokens, want %d", len(c.ProxyTokens), len(members))
	}
	jtis := map[string]bool{}
	for i, pt := range c.ProxyTokens {
		m := members[i]
		if pt.Project != m.Project || pt.Location != m.Location || pt.Cluster != m.Cluster {
			t.Errorf("proxy token %d names %s/%s/%s; want member %+v", i+1, pt.Project, pt.Location, pt.Cluster, m)
		}
		claims := verifyAs(t, pt.Token, pub, taskcred.AudienceCredentialProxy)
		want := taskcred.Target{Project: m.Project, Location: m.Location, Cluster: m.Cluster}
		if claims.Target == nil || *claims.Target != want {
			t.Errorf("proxy token %d target %+v; want %+v", i+1, claims.Target, want)
		}
		if claims.ChildScript != "stall-watch" || len(claims.Permits) != 0 || claims.Task != "task-1" || claims.Pod != "job-task-1" {
			t.Errorf("proxy token %d: child script %q, permits %v, task %q, pod %q", i+1, claims.ChildScript, claims.Permits, claims.Task, claims.Pod)
		}
		jtis[claims.ID] = true
	}
	if len(jtis) != len(members) {
		t.Errorf("the members' tokens share ids: %v", jtis)
	}
	if got := c.Script; got == nil || *got != stallWatch {
		t.Errorf("confirm script %+v; want the profile's entry", got)
	}
}

// memberClaimsVerifier is fakeVerifier, except that its answer for the
// unchecked member's scope says it didn't compare the run claims, as a
// verifier from before them answers.
type memberClaimsVerifier struct {
	*fakeVerifier
	unchecked capability.Scope
}

func (v memberClaimsVerifier) CheckProfileRun(ctx context.Context, ref capability.Ref, profile string, tier capability.Tier, target capability.Scope, trigger *capability.Trigger, childScript string, claims capability.RunClaims) (capability.Response, error) {
	answer, err := v.fakeVerifier.CheckProfileRun(ctx, ref, profile, tier, target, trigger, childScript, claims)
	if err == nil && target == v.unchecked {
		answer.RunClaimsChecked = false
	}
	return answer, err
}

// The run claims reach a batch's tokens only when every member's answer
// compared them: one member's verifier answer that didn't (here the middle
// one, so neither the first nor the last answer decides) leaves the
// requester off every member's token, as an unchecked single task runs
// without it. With every member checked, each token carries it.
func TestABatchCarriesRunClaimsOnlyWhenEveryMemberCheckedThem(t *testing.T) {
	t.Parallel()
	members := batchMembers(3)
	env := func() *lib.Envelope {
		return batchEnv(t, "cap-ok", `"stall-watch"`, `,"runClaims":{"requester":`+requesterJSON+`}`, clusterParams, members, false)
	}
	for name, tc := range map[string]struct {
		unchecked capability.Scope
		want      bool
	}{
		"every member checked":     {unchecked: "", want: true},
		"member 2 checked nothing": {unchecked: memberScope(members[1]), want: false},
	} {
		v := memberClaimsVerifier{fakeVerifier: &fakeVerifier{grantScript: map[string]string{"cap-ok": "stall-watch"}}, unchecked: tc.unchecked}
		c, pub := runBatch(t, v, env())
		if len(c.ProxyTokens) != len(members) {
			t.Fatalf("%s: %d proxy tokens, want %d", name, len(c.ProxyTokens), len(members))
		}
		for i, pt := range c.ProxyTokens {
			got := verifyAs(t, pt.Token, pub, taskcred.AudienceCredentialProxy).Requester
			if (got != nil) != tc.want {
				t.Errorf("%s: token %d requester %+v; want carried=%v", name, i+1, got, tc.want)
			}
		}
	}
}

// A batch holding's mint: one token per member in order, the first
// member's jti on the holding for its span, and a pool pod (which
// admission never picks for a script child) gets no child script on any.
func TestABatchHoldingIsMintedOneTokenPerMember(t *testing.T) {
	t.Parallel()
	b := newBus(t, "tse-0")
	ti := oneProfile("tse", 2, "tse-0")
	ti.pool.SetUID("tse", "read", "tse-0", "uid-0")
	kp, pub := signingKey(t)
	d, _, _ := b.runKeyed(ti, kp, 0)
	members := []taskcred.Target{{Project: "proj-1", Location: "us-central1", Cluster: "prod-1"}, {Project: "proj-2", Location: "europe-west1", Cluster: "prod-9"}}
	h := &holding{profile: "tse", tier: "read", kind: lib.SubmitKindChild, taskID: "task-1", childScript: "stall-watch",
		cluster: &members[0], members: members}
	for _, onJob := range []bool{false, true} {
		h.onJob, h.proxyJTI = onJob, ""
		_, proxy, tokens, err := d.taskCredentials(quietLog(), h, "tse-0", "uid-0", time.Now().Add(time.Hour))
		if err != nil {
			t.Fatal(err)
		}
		if proxy != "" || len(tokens) != len(members) {
			t.Fatalf("onJob=%v: proxy token %q, %d member tokens; want none and %d", onJob, proxy, len(tokens), len(members))
		}
		for i, pt := range tokens {
			claims := verifyAs(t, pt.Token, pub, taskcred.AudienceCredentialProxy)
			if claims.Target == nil || *claims.Target != members[i] || pt.Cluster != members[i].Cluster {
				t.Errorf("onJob=%v: token %d target %+v (labelled %s); want %+v", onJob, i+1, claims.Target, pt.Cluster, members[i])
			}
			if want := map[bool]string{false: "", true: "stall-watch"}[onJob]; claims.ChildScript != want {
				t.Errorf("onJob=%v: token %d child script %q, want %q", onJob, i+1, claims.ChildScript, want)
			}
			if i == 0 && h.proxyJTI != claims.ID {
				t.Errorf("onJob=%v: holding jti %q; want the first member's %q", onJob, h.proxyJTI, claims.ID)
			}
		}
	}
}
