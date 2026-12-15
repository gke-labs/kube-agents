package gateway

import (
	"context"
	"encoding/json"
	"io"
	"log/slog"
	"os"
	"path/filepath"
	"strings"
	"testing"
	"time"

	"github.com/nats-io/nats.go/jetstream"
	"github.com/nats-io/nuid"

	"github.com/gke-labs/kube-agents/a2a/capability"
	"github.com/gke-labs/kube-agents/a2a/lib"
)

type subjectEnvelope struct {
	subject string
	env     *lib.Envelope
}

// streamEnvelopes is every envelope under filter, oldest first: on
// PROFILE_SUBMITS for a submission filter, on TASKS otherwise.
func streamEnvelopes(t *testing.T, url, filter string) []subjectEnvelope {
	t.Helper()
	nc, err := connectTest(url)
	if err != nil {
		t.Fatal(err)
	}
	defer nc.Close()
	js, err := jetstream.New(nc)
	if err != nil {
		t.Fatal(err)
	}
	ctx, cancel := context.WithTimeout(context.Background(), 5*time.Second)
	defer cancel()
	stream := lib.TasksStream
	if strings.HasPrefix(filter, lib.SubmitSubjectPrefix) {
		stream = lib.ProfileSubmitStream
	}
	cons, err := js.OrderedConsumer(ctx, stream, jetstream.OrderedConsumerConfig{FilterSubjects: []string{filter}})
	if err != nil {
		t.Fatal(err)
	}
	it, err := cons.Messages()
	if err != nil {
		t.Fatal(err)
	}
	defer it.Stop()
	var out []subjectEnvelope
	for {
		fctx, fcancel := context.WithTimeout(ctx, 300*time.Millisecond)
		msg, err := fetchNext(fctx, it)
		fcancel()
		if err != nil {
			break
		}
		if env, err := lib.ParseEnvelope(msg.Data()); err == nil {
			out = append(out, subjectEnvelope{subject: msg.Subject(), env: env})
		}
	}
	return out
}

// mintedEntry reads the grant ref names from the cap bucket.
func mintedEntry(t *testing.T, url string, ref *capability.Ref) capability.Entry {
	t.Helper()
	if ref == nil {
		t.Fatal("no capability on the task")
	}
	nc, err := connectTest(url)
	if err != nil {
		t.Fatal(err)
	}
	defer nc.Close()
	js, err := jetstream.New(nc)
	if err != nil {
		t.Fatal(err)
	}
	ctx, cancel := context.WithTimeout(context.Background(), 5*time.Second)
	defer cancel()
	kv, err := js.KeyValue(ctx, capability.Bucket)
	if err != nil {
		t.Fatal(err)
	}
	e, err := kv.GetRevision(ctx, ref.Key, ref.Revision)
	if err != nil {
		t.Fatal(err)
	}
	var entry capability.Entry
	if err := json.Unmarshal(e.Value(), &entry); err != nil {
		t.Fatal(err)
	}
	return entry
}

// startProfileRig is a rig whose gateway knows a generic cluster profile and
// one pinned to p1/us-east1/prod, under a scope that lists project p1.
func startProfileRig(t *testing.T) *rig {
	t.Helper()
	scope := filepath.Join(t.TempDir(), "scope.json")
	if err := os.WriteFile(scope, []byte(`{"present":true,"projects":["p1"]}`), 0o600); err != nil {
		t.Fatal(err)
	}
	r := startRigWith(t, func(c *Config) { c.ScopeFile = scope; c.Namespace = "kubeagents-system" })
	r.g.profiles.put("cluster", &lib.AgentCard{Name: "cluster", Parameters: clusterParams, YieldToPinned: true})
	r.g.profiles.put("prod-east", &lib.AgentCard{Name: "prod-east", Parameters: clusterParams, Delegates: true,
		ClusterRef: &lib.ClusterRef{ProjectID: "p1", Location: "us-east1", Cluster: "prod"}})
	return r
}

func profileTurn(conversation, profile string, params map[string]string) InboundMessage {
	return InboundMessage{Conversation: conversation, Kind: "dm", AuthorID: "1001", MessageID: "m-" + conversation,
		Text: "what's wrong with it", Profile: profile, Parameters: params}
}

func TestProfileTurn_IsMintedForTheResolvedProfileAndSubmittedOnSubmit(t *testing.T) {
	t.Parallel()
	r := startProfileRig(t)
	r.adapter.inbox <- profileTurn("discord:1/1", "cluster", targetParams("p1", "us-east1", "prod"))

	var got []subjectEnvelope
	waitFor(t, "a submission on the pinned profile's .submit", func() bool {
		got = streamEnvelopes(t, r.url, lib.SubmitSubjectPrefix+"prod-east.>")
		return len(got) == 1
	})
	profile, tier, kind, taskID, ok := lib.ParseSubmitSubject(got[0].subject)
	if !ok || profile != "prod-east" || tier != "read" || kind != lib.SubmitKindTop {
		t.Fatalf("subject = %q, want prod-east's read top .submit", got[0].subject)
	}
	params, found, err := lib.TaskParametersOf(messageParts(t, got[0].env))
	if err != nil || !found {
		t.Fatalf("taskParameters part: found=%v err=%v", found, err)
	}
	if want := targetParams("p1", "us-east1", "prod"); !mapsEqual(params.Parameters, want) {
		t.Fatalf("parameters = %v, want %v", params.Parameters, want)
	}

	rec := waitForRecord(t, r, "discord:1/1", "the task on record", func(rec *SessionRecord) bool {
		ref, ok := rec.TaskRefFor(taskID)
		return ok && ref.Tier == "read"
	})
	if rec.Addressee != "prod-east" {
		t.Fatalf("addressee = %q, want the resolved profile", rec.Addressee)
	}
	ref, _ := rec.TaskRefFor(taskID)
	entry := mintedEntry(t, r.url, ref.Capability)
	if entry.Tier != capability.TierRead || entry.Profile != "prod-east" || entry.Delegate != profileGrantDelegate ||
		entry.Scope != "project/p1/location/us-east1/cluster/prod" {
		t.Fatalf("grant = %+v, want read for prod-east at its cluster, delegated to the dispatcher", entry)
	}
	// The grant answers the dispatcher's question for this task and no other.
	if _, err := capability.PermitsProfile(entry, "prod-east", capability.TierRead, "project/p1/location/us-east1/cluster/prod", nil, capability.RunClaims{}); err != nil {
		t.Fatalf("PermitsProfile for the minted target: %v", err)
	}
	if _, err := capability.PermitsProfile(entry, "prod-east", capability.TierRead, "project/p1/location/us-east1/cluster/dev", nil, capability.RunClaims{}); err == nil {
		t.Fatal("the grant permits a cluster it wasn't minted for")
	}
	if _, err := capability.PermitsProfile(entry, "cluster", capability.TierRead, "project/p1/location/us-east1/cluster/prod", nil, capability.RunClaims{}); err == nil {
		t.Fatal("the grant permits a profile it wasn't minted for")
	}
}

func TestProfileTurn_ARefusalPostsWhyAndSubmitsNothing(t *testing.T) {
	t.Parallel()
	cases := []struct {
		name, profile string
		params        map[string]string
		want          string
	}{
		{"out of scope", "cluster", targetParams("p9", "us-east1", "prod"), "outside this install's scope"},
		{"pinned for another cluster", "prod-east", targetParams("p1", "us-east1", "dev"), "works only on cluster"},
		{"unknown profile", "nope", nil, `no agent profile named "nope"`},
		{"a parameter the profile doesn't declare", "cluster",
			map[string]string{"project": "p1", "location": "us-east1", "cluster": "dev", "namespace": "web"},
			`cluster doesn't take parameter "namespace"; it takes project (required), location (required), cluster (required)`},
	}
	for i, tc := range cases {
		t.Run(tc.name, func(t *testing.T) {
			r := startProfileRig(t)
			conv := "discord:2/" + string(rune('a'+i))
			r.adapter.inbox <- profileTurn(conv, tc.profile, tc.params)
			waitFor(t, "the refusal", func() bool {
				for _, p := range r.adapter.postTexts() {
					if strings.Contains(p, tc.want) {
						return true
					}
				}
				return false
			})
			got := append(streamEnvelopes(t, r.url, "a2a.tasks.>"), streamEnvelopes(t, r.url, lib.SubmitSubjectPrefix+">")...)
			if len(got) != 0 {
				t.Fatalf("published %d message(s) for a refused turn: %s", len(got), got[0].subject)
			}
		})
	}
}

func TestDeliverChildResult_ReachesAProfileParentOnItsIn(t *testing.T) {
	t.Parallel()
	r := startProfileRig(t)
	rec := &SessionRecord{Key: "discord:3/3", ContextID: "ctx-3", Tasks: []TaskRef{
		{ID: "task-parent", Addressee: "cluster", Tier: "read", CorrelationID: "corr-p",
			Attribution: json.RawMessage(`{"requester":{"backend":"discord","subject":"hmac:00"}}`)},
		{ID: "task-child", Addressee: "prod-east", Role: taskRoleChild, ParentTaskID: "task-parent"},
	}}
	if err := r.g.reg.IndexTask(context.Background(), "task-parent", rec.Key); err != nil {
		t.Fatal(err)
	}
	child, _ := rec.TaskRefFor("task-child")
	if !r.g.deliverChildResult(context.Background(), rec, child, lib.StateCompleted, "the pod is OOMKilled", "") {
		t.Fatal("not delivered")
	}
	var got []subjectEnvelope
	waitFor(t, "the child result on the parent's .in", func() bool {
		got = streamEnvelopes(t, r.url, lib.TaskInSubject("cluster", "task-parent"))
		return len(got) == 1
	})
	c, ok := lib.ChildResultOf(messageParts(t, got[0].env))
	if !ok || c.ChildTaskID != "task-child" || c.State != lib.StateCompleted || c.Text != "the pod is OOMKilled" || c.Addressee != "prod-east" {
		t.Fatalf("child result = %+v, %v", c, ok)
	}
}

func TestDeliverChildResult_LeavesASessionParentToTheWake(t *testing.T) {
	r := startProfileRig(t)
	rec := &SessionRecord{Key: "discord:4/4", ContextID: "ctx-4", Tasks: []TaskRef{
		{ID: "task-parent", Addressee: "chat-otter-1a2b", CorrelationID: "corr-p",
			Attribution: json.RawMessage(`{"requester":{"backend":"discord","subject":"hmac:00"}}`)},
		{ID: "task-child", Addressee: "prod-east", Role: taskRoleChild, ParentTaskID: "task-parent"},
	}}
	child, _ := rec.TaskRefFor("task-child")
	if r.g.deliverChildResult(context.Background(), rec, child, lib.StateCompleted, "done", "") {
		t.Fatal("a session parent's child was delivered as a child result")
	}
}

func messageParts(t *testing.T, env *lib.Envelope) []lib.Part {
	t.Helper()
	var m lib.Message
	if err := json.Unmarshal(env.Payload, &m); err != nil {
		t.Fatal(err)
	}
	return m.Parts
}

func mapsEqual(a, b map[string]string) bool {
	if len(a) != len(b) {
		return false
	}
	for k, v := range a {
		if b[k] != v {
			return false
		}
	}
	return true
}

// submissionOn waits for the one submission on profile's queue and returns it.
func submissionOn(t *testing.T, r *rig, profile string) *lib.Envelope {
	t.Helper()
	var got []subjectEnvelope
	waitFor(t, "a submission on "+profile, func() bool {
		got = nil
		for _, e := range streamEnvelopes(t, r.url, lib.SubmitSubjectPrefix+profile+".>") {
			{
				got = append(got, e)
			}
		}
		return len(got) == 1
	})
	return got[0].env
}

// TestAProfileParentDelegatesWaitsAndEndsItsChain drives a top-level profile
// task through the relay: its delegation to platform is refused, its
// delegation to a profile is submitted at its own tier, the child's end
// reaches it as a childResult and gives it the conversation back, a stop
// while it waits cancels it, and its own end is the chain's end.
func TestAProfileParentDelegatesWaitsAndEndsItsChain(t *testing.T) {
	t.Parallel()
	r := startProfileRig(t)
	r.g.profiles.put("chat", &lib.AgentCard{Name: "chat", Delegates: true})
	ctx := context.Background()
	// A console conversation: the one door whose observer is told each
	// chain's end as a terminal frame.
	conv := "console:tab-5"
	turn := profileTurn(conv, "chat", nil)
	turn.Backend, turn.AuthorID = consoleBackend, consoleAuthor
	r.adapter.inbox <- turn
	origin := submissionOn(t, r, "chat")
	parent := r.execFor(t, origin, "chat")
	if err := parent.PublishStatus(ctx, lib.StateWorking, false); err != nil {
		t.Fatal(err)
	}

	// To platform: refused, nothing minted.
	if err := parent.PublishArtifact(ctx, delegateArtifact(t, "platform", "do it with your tier")); err != nil {
		t.Fatal(err)
	}
	waitFor(t, "the platform refusal", func() bool {
		rec, _ := r.g.reg.Get(ctx, conv)
		ref, ok := rec.TaskRefFor(origin.TaskID)
		return ok && strings.Contains(ref.DelegationEnd, noticeProfileParentToPlatform)
	})
	if n := platformSubmissions(t, r); n != 0 {
		t.Fatalf("a profile parent minted %d platform child(ren)", n)
	}

	// To a profile: a child on the pinned profile's child queue, at the
	// parent's tier. The refusal above recorded a DelegationEnd, so clear
	// it as a fresh request would find it.
	putRecord(t, r, conv, func(rec *SessionRecord) {
		for i := range rec.Tasks {
			if rec.Tasks[i].ID == origin.TaskID {
				rec.Tasks[i].DelegationEnd = ""
			}
		}
	})
	data, err := json.Marshal(lib.DelegateRequest{Addressee: "prod-east", Text: "look at prod"})
	if err != nil {
		t.Fatal(err)
	}
	if err := parent.PublishArtifact(ctx, lib.Artifact{ArtifactID: "artifact-y-" + lib.ArtifactDelegate, Name: lib.ArtifactDelegate,
		Parts: []lib.Part{{Kind: "data", Data: data}}}); err != nil {
		t.Fatal(err)
	}
	childEnv := submissionOn(t, r, "prod-east")
	// A delegated child's status line names its profile, so a console
	// client can key the line to the child (#9238), but no turn: only a
	// top-level profile task's line names the turn that started it, so the
	// child's is never taken for the turn's own task. It names the task
	// that delegated it instead (#9395), so a client can walk from the turn's
	// task down to the child.
	waitFor(t, "the child's status line", func() bool {
		for _, m := range r.adapter.stopPostsCopy() {
			if m.Stop == childEnv.TaskID {
				return true
			}
		}
		return false
	})
	for _, m := range r.adapter.stopPostsCopy() {
		if m.Stop == childEnv.TaskID && (m.Profile != "prod-east" || m.InReplyTo != "" || m.ParentTaskID != origin.TaskID) {
			t.Errorf("the child's status line names profile %q, answering %q, under parent %q; want prod-east, no turn, and parent %s",
				m.Profile, m.InReplyTo, m.ParentTaskID, origin.TaskID)
		}
		if m.Stop == origin.TaskID && m.ParentTaskID != "" {
			t.Errorf("the top-level task's status line names a parent, %q", m.ParentTaskID)
		}
	}
	childSubject := ""
	for _, e := range streamEnvelopes(t, r.url, lib.SubmitSubjectPrefix+"prod-east.>") {
		childSubject = e.subject
	}
	if _, tier, kind, _, ok := lib.ParseSubmitSubject(childSubject); !ok || tier != "read" || kind != lib.SubmitKindChild {
		t.Fatalf("child subject = %q, want a read child submission", childSubject)
	}

	// The child ends: its result reaches the parent's .in, and the parent
	// holds the conversation again.
	child := r.execFor(t, childEnv, "prod-east")
	if err := child.PublishArtifact(ctx, lib.Artifact{ArtifactID: "a-r", Name: lib.ArtifactResult, Parts: []lib.Part{{Kind: "text", Text: "prod is fine"}}}); err != nil {
		t.Fatal(err)
	}
	if err := child.PublishStatus(ctx, lib.StateCompleted, true); err != nil {
		t.Fatal(err)
	}
	waitFor(t, "the child result on the parent's .in", func() bool {
		for _, e := range streamEnvelopes(t, r.url, lib.TaskInSubject("chat", origin.TaskID)) {
			if c, ok := lib.ChildResultOf(messageParts(t, e.env)); ok && c.ChildTaskID == childEnv.TaskID && c.Text == "prod is fine" {
				return true
			}
		}
		return false
	})
	waitForRecord(t, r, conv, "the parent active again", func(rec *SessionRecord) bool {
		return rec.ActiveTask != nil && rec.ActiveTask.TaskID == origin.TaskID && rec.Addressee == "chat"
	})

	// The parent's own end is the chain's: an observer is told.
	r.adapter.setTakesTerminals()
	if err := parent.PublishStatus(ctx, lib.StateCompleted, true); err != nil {
		t.Fatal(err)
	}
	waitFor(t, "the chain's end told to the observer", func() bool {
		for _, tp := range r.adapter.terminalPosts() {
			if tp.TaskID == origin.TaskID && tp.State == lib.StateCompleted {
				return true
			}
		}
		return false
	})
}

// TestAStopWhileAProfileChildRunsCancelsTheWaitingParent: the child holds
// the conversation while it runs, and a stop cancels it and the profile task
// waiting on it.
func TestAStopWhileAProfileChildRunsCancelsTheWaitingParent(t *testing.T) {
	t.Parallel()
	r := startProfileRig(t)
	r.g.profiles.put("chat", &lib.AgentCard{Name: "chat", Delegates: true})
	ctx := context.Background()
	conv := "discord:6/6"
	r.adapter.inbox <- profileTurn(conv, "chat", nil)
	origin := submissionOn(t, r, "chat")
	parent := r.execFor(t, origin, "chat")
	_ = parent.PublishStatus(ctx, lib.StateWorking, false)
	data, _ := json.Marshal(lib.DelegateRequest{Addressee: "prod-east", Text: "look at prod"})
	if err := parent.PublishArtifact(ctx, lib.Artifact{ArtifactID: "artifact-z-" + lib.ArtifactDelegate, Name: lib.ArtifactDelegate,
		Parts: []lib.Part{{Kind: "data", Data: data}}}); err != nil {
		t.Fatal(err)
	}
	childEnv := submissionOn(t, r, "prod-east")
	waitForRecord(t, r, conv, "the child active", func(rec *SessionRecord) bool {
		return rec.ActiveTask != nil && rec.ActiveTask.TaskID == childEnv.TaskID
	})
	r.adapter.inbox <- InboundMessage{Conversation: conv, Kind: "dm", AuthorID: "1001", MessageID: "stop-6", Text: "stop"}
	cancelled := func(addressee, taskID string) bool {
		for _, e := range streamEnvelopes(t, r.url, lib.TaskInSubject(addressee, taskID)) {
			if e.env.Kind == lib.KindCancel {
				return true
			}
		}
		return false
	}
	waitFor(t, "the child's cancel", func() bool { return cancelled("prod-east", childEnv.TaskID) })
	waitFor(t, "the waiting parent's cancel", func() bool { return cancelled("chat", origin.TaskID) })
	// Each profile task in the tree gets its stop record too, for the
	// dispatcher, which has no read on `…in`.
	for _, task := range []struct{ profile, id string }{{"prod-east", childEnv.TaskID}, {"chat", origin.TaskID}} {
		waitFor(t, "the stop record for "+task.profile, func() bool {
			stop, ok := dispatchStopFor(t, r.url, task.profile, task.id)
			return ok && stop.V == 1 && stop.TaskID == task.id
		})
	}
}

// TestAStopOfAPlatformTaskWritesNoStopRecord: the record is the dispatcher's,
// and a task addressed to platform never went through it.
func TestAStopOfAPlatformTaskWritesNoStopRecord(t *testing.T) {
	t.Parallel()
	r := startProfileRig(t)
	conv := "discord:8/8"
	r.adapter.inbox <- InboundMessage{Conversation: conv, Kind: "dm", AuthorID: "1001", MessageID: "m-8a", Text: "how is the fleet?"}
	origin := r.awaitTask(t, "platform")
	r.adapter.inbox <- InboundMessage{Conversation: conv, Kind: "dm", AuthorID: "1001", MessageID: "stop-8", Text: "stop"}
	waitFor(t, "the cancel", func() bool {
		for _, e := range streamEnvelopes(t, r.url, lib.TaskInSubject("platform", origin.TaskID)) {
			if e.env.Kind == lib.KindCancel {
				return true
			}
		}
		return false
	})
	if n := dispatchStopCount(t, r.url); n != 0 {
		t.Fatalf("a platform task's stop wrote %d stop records", n)
	}
}

// dispatchStopFor reads a task's stop record the way the dispatcher does: a
// direct get of the last message on its subject.
func dispatchStopFor(t *testing.T, url, profile, taskID string) (*lib.DispatchStop, bool) {
	t.Helper()
	nc, err := connectTest(url)
	if err != nil {
		t.Fatal(err)
	}
	defer nc.Close()
	js, err := jetstream.New(nc)
	if err != nil {
		t.Fatal(err)
	}
	ctx, cancel := context.WithTimeout(context.Background(), 5*time.Second)
	defer cancel()
	stream, err := js.Stream(ctx, lib.DispatchStopStream)
	if err != nil {
		t.Fatal(err)
	}
	msg, err := stream.GetLastMsgForSubject(ctx, lib.DispatchStopSubject(profile, taskID))
	if err != nil {
		return nil, false
	}
	var stop lib.DispatchStop
	if err := json.Unmarshal(msg.Data, &stop); err != nil {
		t.Fatalf("stop record %s: %v", msg.Subject, err)
	}
	return &stop, true
}

// dispatchStopCount is how many stop records the stream holds.
func dispatchStopCount(t *testing.T, url string) uint64 {
	t.Helper()
	nc, err := connectTest(url)
	if err != nil {
		t.Fatal(err)
	}
	defer nc.Close()
	js, err := jetstream.New(nc)
	if err != nil {
		t.Fatal(err)
	}
	ctx, cancel := context.WithTimeout(context.Background(), 5*time.Second)
	defer cancel()
	stream, err := js.Stream(ctx, lib.DispatchStopStream)
	if err != nil {
		t.Fatal(err)
	}
	info, err := stream.Info(ctx)
	if err != nil {
		t.Fatal(err)
	}
	return info.State.Msgs
}

func TestAProfileTurnWhileATaskRunsIsRefusedNotSteered(t *testing.T) {
	t.Parallel()
	r := startProfileRig(t)
	conv := "discord:7/7"
	r.adapter.inbox <- InboundMessage{Conversation: conv, Kind: "dm", AuthorID: "1001", MessageID: "m-7a", Text: "how is the fleet?"}
	origin := r.awaitTask(t, "platform")
	r.adapter.inbox <- profileTurn(conv, "cluster", targetParams("p1", "us-east1", "prod"))
	waitFor(t, "the refusal", postedContaining(r, noticeProfileWhileRunning))
	for _, e := range inSubjectEnvelopes(t, r.url, "platform") {
		if e.TaskID == origin.TaskID && e.EnvelopeID != origin.EnvelopeID && e.Kind == lib.KindMessage {
			t.Fatal("the profile turn was steered into the running platform task")
		}
	}
	if got := streamEnvelopes(t, r.url, lib.SubmitSubjectPrefix+"prod-east.>"); len(got) != 0 {
		t.Fatalf("a profile task was submitted while another ran: %s", got[0].subject)
	}
}

func TestDirectoryFeed_AReReadForgetsAProfileWhoseTombstoneWasMissed(t *testing.T) {
	f := &directoryFeed{dir: newProfileDirectory(), log: slog.New(slog.NewTextHandler(io.Discard, nil)), live: map[string]bool{}}
	f.dir.put("gone", &lib.AgentCard{Name: "gone"})
	f.dir.put("kept", &lib.AgentCard{Name: "kept"})
	f.beginRead()
	// A card the live feed applies during the read stays, found or not.
	f.apply(lib.AgentSubject("fresh"), cardEnvelope(t, lib.AgentCard{Name: "fresh"}), true)
	f.endRead(map[string]bool{"kept": true})
	if _, ok := f.dir.lookup("gone"); ok {
		t.Fatal("a profile the re-read no longer found is still addressable")
	}
	for _, name := range []string{"kept", "fresh"} {
		if _, ok := f.dir.lookup(name); !ok {
			t.Fatalf("%s was forgotten", name)
		}
	}
}

// TestANeverStartedProfileTaskGetsItsStopRecord: the heal releases a profile
// task with no first event inside the grace, and writes its stop record, so
// a dispatcher still holding the submission queued drops it rather than run
// it later into a conversation that has moved on.
func TestANeverStartedProfileTaskGetsItsStopRecord(t *testing.T) {
	r := startProfileRig(t)
	conv := "discord:9/9"
	rec := &SessionRecord{
		Key: conv, ContextID: "ctx-queued", Kind: "dm", LastActivity: time.Now().UTC(), Addressee: "chat",
		ActiveTask: &ActiveTask{TaskID: "task-queued", CorrelationID: "corr-queued", Ask: "look at prod",
			SubmittedAt: time.Now().Add(-(defaultFirstEventGrace + time.Minute))},
		Tasks: []TaskRef{{ID: "task-queued", Addressee: "chat", Tier: "read", CorrelationID: "corr-queued"}},
	}
	if err := r.g.reg.Put(context.Background(), rec); err != nil {
		t.Fatal(err)
	}
	r.adapter.inbox <- InboundMessage{Conversation: conv, Kind: "dm", AuthorID: "1001", MessageID: "m-9", Text: "how is the fleet?"}
	waitFor(t, "the never-started notice", postedContaining(r, "has produced nothing on its event stream"))
	waitFor(t, "the stop record", func() bool {
		stop, ok := dispatchStopFor(t, r.url, "chat", "task-queued")
		return ok && stop.TaskID == "task-queued"
	})
}

// TestACancelByIDOfAReleasedProfileTaskWritesItsStopRecord: the cancel goes
// on .in, which the dispatcher doesn't read, so a task it still holds
// queued is dropped only by the record.
func TestACancelByIDOfAReleasedProfileTaskWritesItsStopRecord(t *testing.T) {
	r := startProfileRig(t)
	rec := &SessionRecord{Key: "discord:10/10", ContextID: "ctx-released",
		Tasks: []TaskRef{{ID: "task-released", Addressee: "prod-east", Tier: "read", CorrelationID: "corr-released"}}}
	r.g.cancelNamedTask(context.Background(), rec, "task-released", Authority{Requester: AuthorityRequester{Principal: "test:bnaylor", Backend: "discord"}})
	waitFor(t, "the stop record", func() bool {
		stop, ok := dispatchStopFor(t, r.url, "prod-east", "task-released")
		return ok && stop.TaskID == "task-released"
	})
}

// TestARefusedDelegationLeavesAProfileTasksResultAlone: a session turn's
// completed after a refused delegation is only its hand-off line; a profile
// task keeps running after a refusal, and its completed is its own result;
// and a wake's completed is the person's answer (#6861), so it stands too.
func TestARefusedDelegationLeavesAProfileTasksResultAlone(t *testing.T) {
	rec := &SessionRecord{Tasks: []TaskRef{
		{ID: "task-session", DelegationEnd: "delegation-refused"},
		{ID: "task-profile", Tier: "read", DelegationEnd: "delegation-refused"},
		{ID: "task-wake", Role: taskRoleWake, WakeDelegate: true, DelegationEnd: "delegation-refused"},
	}}
	if state, _, handOff := rec.handOffEnd("task-wake", lib.StateCompleted); handOff || state != lib.StateCompleted {
		t.Fatalf("wake: %s, %v; want its answer to stand", state, handOff)
	}
	if state, _, handOff := rec.handOffEnd("task-session", lib.StateCompleted); !handOff || state != lib.StateFailed {
		t.Fatalf("session turn: %s, %v; want the hand-off rewritten to failed", state, handOff)
	}
	if state, _, handOff := rec.handOffEnd("task-profile", lib.StateCompleted); handOff || state != lib.StateCompleted {
		t.Fatalf("profile task: %s, %v; want its completed to stand", state, handOff)
	}
}

// TestAChildResultIsNotDeliveredToACancelledOrEndedParent: after a stop the
// parent is cancelled, and a child's end arriving later must neither post to
// the parent's .in nor restore it as the conversation's task.
func TestAChildResultIsNotDeliveredToACancelledOrEndedParent(t *testing.T) {
	t.Parallel()
	r := startProfileRig(t)
	for _, parent := range []TaskRef{
		{ID: "task-parent-c", Addressee: "chat", Tier: "read", CorrelationID: "corr-c", Canceled: true},
		{ID: "task-parent-e", Addressee: "chat", Tier: "read", CorrelationID: "corr-e", TerminalObserved: true},
	} {
		child := TaskRef{ID: parent.ID + "-child", Addressee: "prod-east", Tier: "read", ParentTaskID: parent.ID, Role: taskRoleChild}
		rec := &SessionRecord{Key: "discord:11/" + parent.ID, ContextID: "ctx-" + parent.ID, Tasks: []TaskRef{parent, child}}
		if !r.g.deliverChildResult(context.Background(), rec, child, lib.StateCanceled, "", "canceled") {
			t.Fatalf("%s: not reported handled, so a session would be woken", parent.ID)
		}
		if rec.ActiveTask != nil {
			t.Fatalf("%s: restored as the conversation's task: %+v", parent.ID, rec.ActiveTask)
		}
		if envs := streamEnvelopes(t, r.url, lib.TaskInSubject("chat", parent.ID)); len(envs) != 0 {
			t.Fatalf("%s: %d message(s) on the parent's .in", parent.ID, len(envs))
		}
	}
}

// TestAProfileThatDoesntRunAtTheTierIsRefusedUpFront: the dispatcher has a
// durable only for each tier the profile allows, so a submission at another
// would sit unconsumed until the heal; the gateway refuses it first.
func TestAProfileThatDoesntRunAtTheTierIsRefusedUpFront(t *testing.T) {
	t.Parallel()
	r := startProfileRig(t)
	r.g.profiles.put("chat", &lib.AgentCard{Name: "chat", Delegates: true, Tiers: []string{"unattended"}})
	conv := "discord:12/12"
	r.adapter.inbox <- profileTurn(conv, "chat", nil)
	waitFor(t, "the refusal", postedContaining(r, "chat doesn't run at tier read"))
	if envs := streamEnvelopes(t, r.url, "a2a.submit.chat.>"); len(envs) != 0 {
		t.Fatalf("%d submission(s) for a tier the profile doesn't allow", len(envs))
	}
}

func TestAChildResultThatFailsToPublishStillRestoresTheProfileParent(t *testing.T) {
	r := startProfileRig(t)
	rec := &SessionRecord{Key: "discord:13/13", ContextID: "ctx-13", Tasks: []TaskRef{
		{ID: "task-parent", Addressee: "cluster", Tier: "read", CorrelationID: "corr-p",
			Attribution: json.RawMessage(`not json`)},
		{ID: "task-child", Addressee: "prod-east", Role: taskRoleChild, ParentTaskID: "task-parent"},
	}}
	if err := r.g.reg.IndexTask(context.Background(), "task-parent", rec.Key); err != nil {
		t.Fatal(err)
	}
	child, _ := rec.TaskRefFor("task-child")
	if !r.g.deliverChildResult(context.Background(), rec, child, lib.StateCompleted, "done", "") {
		t.Fatal("a profile parent's failed delivery fell through to the session wake")
	}
	if rec.ActiveTask == nil || rec.ActiveTask.TaskID != "task-parent" {
		t.Fatalf("active task = %+v, want the parent back so a stop reaches it", rec.ActiveTask)
	}
}

func TestAChildResultIsNotDeliveredToAParentTheRelayEnded(t *testing.T) {
	t.Parallel()
	r := startProfileRig(t)
	rec := &SessionRecord{Key: "discord:14/14", ContextID: "ctx-14", Tasks: []TaskRef{
		{ID: "task-parent", Addressee: "cluster", Tier: "read", CorrelationID: "corr-p",
			Attribution: json.RawMessage(`{"requester":{"backend":"discord","subject":"hmac:00"}}`)},
		{ID: "task-child", Addressee: "prod-east", Role: taskRoleChild, ParentTaskID: "task-parent"},
	}}
	// The parent's index entry is absent, as the relay leaves it on the
	// parent's terminal; the history entry carries no flag.
	child, _ := rec.TaskRefFor("task-child")
	if !r.g.deliverChildResult(context.Background(), rec, child, lib.StateCompleted, "done", "") {
		t.Fatal("an ended profile parent's child fell through to the session wake")
	}
	if rec.ActiveTask != nil {
		t.Fatalf("active task = %+v, want none for an ended parent", rec.ActiveTask)
	}
	time.Sleep(200 * time.Millisecond)
	if got := streamEnvelopes(t, r.url, lib.TaskInSubject("cluster", "task-parent")); len(got) != 0 {
		t.Fatalf("%d child result(s) on an ended parent's .in", len(got))
	}
}

func TestARestoredProfileParentGetsItsRollingLineBack(t *testing.T) {
	r := startProfileRig(t)
	rec := &SessionRecord{Key: "discord:15/15", ContextID: "ctx-15", Tasks: []TaskRef{
		{ID: "task-parent", Addressee: "cluster", Tier: "read", CorrelationID: "corr-p", StatusMsgID: "line-1",
			LineNote:    "(delegated to cluster)",
			Attribution: json.RawMessage(`{"requester":{"backend":"discord","subject":"hmac:00"}}`)},
		{ID: "task-child", Addressee: "prod-east", Role: taskRoleChild, ParentTaskID: "task-parent"},
	}}
	if err := r.g.reg.IndexTask(context.Background(), "task-parent", rec.Key); err != nil {
		t.Fatal(err)
	}
	child, _ := rec.TaskRefFor("task-child")
	if !r.g.deliverChildResult(context.Background(), rec, child, lib.StateCompleted, "done", "") {
		t.Fatal("not delivered")
	}
	if rec.ActiveTask == nil || rec.ActiveTask.StatusMsgID != "line-1" {
		t.Fatalf("active task = %+v, want the parent's line line-1", rec.ActiveTask)
	}
	if rec.ActiveTask.LineNote != "(delegated to cluster)" {
		t.Fatalf("active task line note = %q, want (delegated to cluster)", rec.ActiveTask.LineNote)
	}
	r.g.updateRollingLine(rec, "task-parent", &relayState{state: lib.StateWorking})
	if edits := r.adapter.editsOf("line-1"); len(edits) != 1 || !strings.HasSuffix(edits[0], "(delegated to cluster)") {
		t.Fatalf("edits of restored line = %v, want suffix (delegated to cluster)", edits)
	}
	if parent, _ := rec.TaskRefFor("task-parent"); parent.StatusMsgID != "" {
		t.Fatalf("the entry still holds line %q, so two copies would close it", parent.StatusMsgID)
	}
}

func TestSetParentLineBackfillsLineNoteFromActiveTask(t *testing.T) {
	rec := &SessionRecord{Key: "discord:15/16", Tasks: []TaskRef{
		{ID: "task-parent", StatusMsgID: ""},
		{ID: "task-other", StatusMsgID: ""},
	}, ActiveTask: &ActiveTask{TaskID: "task-parent", LineNote: "(delegated to cluster)"}}

	// Identity mismatch: does not backfill from an unrelated active task.
	setParentLine(rec, "task-other", "line-other")
	other, _ := rec.TaskRefFor("task-other")
	if other.LineNote != "" {
		t.Fatalf("other.LineNote = %q, want empty when active task ID differs", other.LineNote)
	}

	// Identity match: backfills missing line note on parent.
	setParentLine(rec, "task-parent", "line-parent")
	parent, _ := rec.TaskRefFor("task-parent")
	if parent.LineNote != "(delegated to cluster)" {
		t.Fatalf("parent.LineNote = %q, want (delegated to cluster)", parent.LineNote)
	}
}

func TestATargetTheMergeMakesInvalidIsRefusedBeforeTheMint(t *testing.T) {
	t.Parallel()
	r := startProfileRig(t)
	r.g.profiles.put("odd", &lib.AgentCard{Name: "odd",
		ClusterRef: &lib.ClusterRef{ProjectID: "p1", Location: "us-east1", Cluster: "my prod"}})
	conv := "discord:16/16"
	r.adapter.inbox <- profileTurn(conv, "odd", nil)
	waitFor(t, "the refusal", postedContaining(r, "the task's parameters aren't valid"))
	if envs := streamEnvelopes(t, r.url, "a2a.submit.odd.>"); len(envs) != 0 {
		t.Fatalf("%d submission(s) for an invalid parameter set", len(envs))
	}
}

func TestAStopDuringAWakeLeavesTheEndedProfileChildAlone(t *testing.T) {
	t.Parallel()
	r := startProfileRig(t)
	rec := &SessionRecord{Key: "discord:17/17", ContextID: "ctx-17", Tasks: []TaskRef{
		{ID: "task-turn", Addressee: "chat-otter-1a2b", CorrelationID: "corr-t"},
		{ID: "task-child", Addressee: "prod-east", Tier: "read", Role: taskRoleChild, ParentTaskID: "task-turn", CorrelationID: "corr-c"},
		{ID: "task-wake", Addressee: "chat-otter-1a2b", Role: taskRoleWake, ParentTaskID: "task-child", CorrelationID: "corr-w"},
	}}
	if err := r.g.reg.IndexTask(context.Background(), "task-child", rec.Key); err != nil {
		t.Fatal(err)
	}
	r.g.cancelWaitingProfileParents(context.Background(), rec, "task-wake", Authority{})
	if c, _ := rec.TaskRefFor("task-child"); c.Canceled {
		t.Fatal("a stop of the wake cancelled the profile child it continues")
	}
	time.Sleep(200 * time.Millisecond)
	if got := streamEnvelopes(t, r.url, lib.TaskInSubject("prod-east", "task-child")); len(got) != 0 {
		t.Fatalf("%d cancel(s) on the ended child's .in", len(got))
	}
}

func TestAStopLeavesAProfileParentTheRelayEndedAlone(t *testing.T) {
	r := startProfileRig(t)
	rec := &SessionRecord{Key: "discord:18/18", ContextID: "ctx-18", Tasks: []TaskRef{
		{ID: "task-parent", Addressee: "cluster", Tier: "read", CorrelationID: "corr-p"},
		{ID: "task-child", Addressee: "prod-east", Tier: "read", Role: taskRoleChild, ParentTaskID: "task-parent", CorrelationID: "corr-c"},
	}}
	// The parent's index entry is absent, as the relay leaves it on the
	// parent's terminal.
	r.g.cancelWaitingProfileParents(context.Background(), rec, "task-child", Authority{})
	if p, _ := rec.TaskRefFor("task-parent"); p.Canceled {
		t.Fatal("the cascade cancelled a parent that had ended")
	}
}

// TestAProfileParentDelegatesWithTheTargetsParameters: a delegate request's
// parameters reach the child's submission as its taskParameters part, and a
// name the target profile doesn't declare refuses the delegation, naming
// what the profile takes, with nothing submitted.
func TestAProfileParentDelegatesWithTheTargetsParameters(t *testing.T) {
	t.Parallel()
	cases := []struct {
		name      string
		params    map[string]string
		wantEnd   string
		wantChild map[string]string
	}{
		{name: "declared", params: targetParams("p1", "us-east1", "dev"), wantChild: targetParams("p1", "us-east1", "dev")},
		{name: "undeclared", params: map[string]string{"project": "p1", "location": "us-east1", "cluster": "dev", "zone": "b"},
			wantEnd: `cluster doesn't take parameter "zone"`},
	}
	for i, tc := range cases {
		t.Run(tc.name, func(t *testing.T) {
			r := startProfileRig(t)
			r.g.profiles.put("chat", &lib.AgentCard{Name: "chat", Delegates: true})
			ctx := context.Background()
			conv := "console:tab-params-" + string(rune('a'+i))
			turn := profileTurn(conv, "chat", nil)
			turn.Backend, turn.AuthorID = consoleBackend, consoleAuthor
			r.adapter.inbox <- turn
			origin := submissionOn(t, r, "chat")
			parent := r.execFor(t, origin, "chat")
			if err := parent.PublishStatus(ctx, lib.StateWorking, false); err != nil {
				t.Fatal(err)
			}
			data, err := json.Marshal(lib.DelegateRequest{Addressee: "cluster", Text: "look at dev", Parameters: tc.params})
			if err != nil {
				t.Fatal(err)
			}
			if err := parent.PublishArtifact(ctx, lib.Artifact{ArtifactID: "artifact-p-" + lib.ArtifactDelegate, Name: lib.ArtifactDelegate,
				Parts: []lib.Part{{Kind: "data", Data: data}}}); err != nil {
				t.Fatal(err)
			}
			if tc.wantEnd != "" {
				waitFor(t, "the refusal on the parent's entry", func() bool {
					rec, _ := r.g.reg.Get(ctx, conv)
					ref, ok := rec.TaskRefFor(origin.TaskID)
					return ok && strings.Contains(ref.DelegationEnd, tc.wantEnd)
				})
				if envs := streamEnvelopes(t, r.url, lib.SubmitSubjectPrefix+"cluster.>"); len(envs) != 0 {
					t.Fatalf("%d submission(s) for a refused delegation", len(envs))
				}
				return
			}
			child := submissionOn(t, r, "cluster")
			params, found, err := lib.TaskParametersOf(messageParts(t, child))
			if err != nil || !found || !mapsEqual(params.Parameters, tc.wantChild) {
				t.Fatalf("child parameters = %v (found=%v err=%v), want %v", params.Parameters, found, err, tc.wantChild)
			}
		})
	}
}

// A profile that takes no target goes down profileRouteFor's no-target path,
// which holds parameters to its card too: one it doesn't declare is refused
// before any submission, not handed on to a profile that ignores it.
func TestADelegationToANoTargetProfileIsHeldToItsCard(t *testing.T) {
	t.Parallel()
	r := startProfileRig(t)
	r.g.profiles.put("chat", &lib.AgentCard{Name: "chat", Delegates: true})
	r.g.profiles.put("triage", &lib.AgentCard{Name: "triage"})
	ctx := context.Background()
	const conv = "console:tab-notarget-params"
	turn := profileTurn(conv, "chat", nil)
	turn.Backend, turn.AuthorID = consoleBackend, consoleAuthor
	r.adapter.inbox <- turn
	origin := submissionOn(t, r, "chat")
	parent := r.execFor(t, origin, "chat")
	if err := parent.PublishStatus(ctx, lib.StateWorking, false); err != nil {
		t.Fatal(err)
	}
	data, err := json.Marshal(lib.DelegateRequest{Addressee: "triage", Text: "look at web", Parameters: map[string]string{"namespace": "web"}})
	if err != nil {
		t.Fatal(err)
	}
	if err := parent.PublishArtifact(ctx, lib.Artifact{ArtifactID: "artifact-nt-" + lib.ArtifactDelegate, Name: lib.ArtifactDelegate,
		Parts: []lib.Part{{Kind: "data", Data: data}}}); err != nil {
		t.Fatal(err)
	}
	waitFor(t, "the refusal on the parent's entry", func() bool {
		rec, _ := r.g.reg.Get(ctx, conv)
		ref, ok := rec.TaskRefFor(origin.TaskID)
		return ok && strings.Contains(ref.DelegationEnd, `triage doesn't take parameter "namespace"`)
	})
	if envs := streamEnvelopes(t, r.url, lib.SubmitSubjectPrefix+"triage.>"); len(envs) != 0 {
		t.Fatalf("%d submission(s) for a refused delegation", len(envs))
	}
}

// A profile turn's status line names the profile its task went to, beside
// the task (Stop): a console client can't see a profile's submission, so the
// console door puts both on the frame. A plain turn's line names none.
func TestAProfileTurnsStatusLineNamesItsProfile(t *testing.T) {
	t.Parallel()
	r := startProfileRig(t)
	r.adapter.inbox <- profileTurn("discord:3/1", "cluster", targetParams("p1", "us-east1", "prod"))
	var line OutMessage
	waitFor(t, "the profile task's status line", func() bool {
		for _, m := range r.adapter.stopPostsCopy() {
			if strings.HasPrefix(m.Text, "⏳ submitted") {
				line = m
				return true
			}
		}
		return false
	})
	if line.Profile != "prod-east" {
		t.Errorf("status line profile = %q, want the resolved profile prod-east", line.Profile)
	}
	if line.InReplyTo != "m-discord:3/1" {
		t.Errorf("status line answers %q, want the turn's message id m-discord:3/1", line.InReplyTo)
	}
	sub := submissionOn(t, r, "prod-east")
	if line.Stop != sub.TaskID {
		t.Errorf("status line task = %q, want the submitted task %q", line.Stop, sub.TaskID)
	}

	plain := startProfileRig(t)
	plain.adapter.inbox <- InboundMessage{Conversation: "discord:3/2", Kind: "dm", AuthorID: "1001", MessageID: "m-plain", Text: "hello"}
	waitFor(t, "the plain task's status line", func() bool { return len(plain.adapter.stopPostsCopy()) > 0 })
	if p := plain.adapter.stopPostsCopy()[0]; p.Profile != "" || p.InReplyTo != "" {
		t.Errorf("a plain turn's status line names profile %q, answering %q", p.Profile, p.InReplyTo)
	}
}

// TestAChildPostsNothingOnlyWhileItsProfileParentWaitsOnIt (#7904): the relay
// leaves a completed child's answer to its profile parent only while that
// parent waits open on it. A parent that was stopped, ended, or whose relay
// already retired its index entry reads nothing, so the child's answer posts;
// a session parent is woken instead and its child posts as before.
func TestAChildPostsNothingOnlyWhileItsProfileParentWaitsOnIt(t *testing.T) {
	t.Parallel()
	r := startProfileRig(t)
	ctx := context.Background()
	cases := []struct {
		name       string
		parent     TaskRef
		childRound int
		indexed    bool
		want       bool
	}{
		{"waiting profile parent", TaskRef{ID: "p-wait", Addressee: "cluster", Tier: "read"}, 0, true, true},
		{"stopped", TaskRef{ID: "p-stop", Addressee: "cluster", Tier: "read", Canceled: true}, 0, true, false},
		{"ended", TaskRef{ID: "p-end", Addressee: "cluster", Tier: "read", TerminalObserved: true}, 0, true, false},
		{"ended, not yet handled", TaskRef{ID: "p-unread", Addressee: "cluster", Tier: "read", endedUnread: true}, 0, true, false},
		{"relay retired its index", TaskRef{ID: "p-gone", Addressee: "cluster", Tier: "read"}, 0, false, false},
		{"session parent", TaskRef{ID: "p-session", Addressee: "platform"}, 0, true, false},
		{"its wait on the child's round closed", TaskRef{ID: "p-closed", Addressee: "cluster", Tier: "read", WaitClosedRound: 1}, 0, true, false},
		{"a later round's wait closed", TaskRef{ID: "p-closed-2", Addressee: "cluster", Tier: "read", WaitClosedRound: 2}, 0, true, false},
		{"only an earlier round's wait closed", TaskRef{ID: "p-round-2", Addressee: "cluster", Tier: "read", WaitClosedRound: 1, DelegationRound: 2}, 2, true, true},
	}
	for _, tc := range cases {
		rec := &SessionRecord{Key: "discord:20/" + tc.parent.ID, ContextID: "ctx-" + tc.parent.ID}
		child := TaskRef{ID: tc.parent.ID + "-child", Addressee: "prod-east", Tier: "read", Role: taskRoleChild, ParentTaskID: tc.parent.ID, BatchRound: tc.childRound}
		rec.Tasks = []TaskRef{tc.parent, child}
		if tc.indexed {
			if err := r.g.reg.IndexTask(ctx, tc.parent.ID, rec.Key); err != nil {
				t.Fatal(err)
			}
		}
		if got := r.g.profileParentWaitsOn(ctx, rec, child); got != tc.want {
			t.Errorf("%s: profileParentWaitsOn = %v, want %v", tc.name, got, tc.want)
		}
	}
	top := TaskRef{ID: "p-top", Addressee: "cluster", Tier: "read"}
	if r.g.profileParentWaitsOn(ctx, &SessionRecord{Key: "discord:20/top", Tasks: []TaskRef{top}}, top) {
		t.Error("a task that isn't a child counts as waited on")
	}
}

// publishChildWait publishes the worker's waiting note as a profile parent
// sends it while its children run: the text, with the childWait part beside
// it (lib.ChildWait, #7904).
func publishChildWait(t *testing.T, r *rig, origin *lib.Envelope, addressee string, outstanding int) {
	t.Helper()
	publishChildWaitPart(t, r, origin, addressee, lib.ChildWait{Outstanding: outstanding}, "waiting on 1 delegated task")
}

// publishChildWaitPart publishes a working status carrying w, beside text
// when there is any: a closed wait goes with none, as the worker sends it.
func publishChildWaitPart(t *testing.T, r *rig, origin *lib.Envelope, addressee string, w lib.ChildWait, text string) {
	t.Helper()
	part, err := lib.ChildWaitPart(w)
	if err != nil {
		t.Fatal(err)
	}
	parts := []lib.Part{part}
	if text != "" {
		parts = []lib.Part{{Kind: "text", Text: text}, part}
	}
	payload, _ := json.Marshal(lib.StatusUpdate{TaskID: origin.TaskID, ContextID: origin.ContextID,
		Status: lib.TaskStatus{State: lib.StateWorking, Message: &lib.Message{Role: "agent", MessageID: "msg-wait-" + nuid.Next(),
			Parts: parts}}})
	env, err := lib.NewStatusUpdateEnvelope(lib.Party{Session: addressee, AgentType: "test-executor"},
		origin.TaskID, origin.ContextID, origin.CorrelationID, payload)
	if err != nil {
		t.Fatal(err)
	}
	if err := r.bus.Publish(context.Background(), lib.TaskEventsSubject(addressee, origin.TaskID), env); err != nil {
		t.Fatal(err)
	}
}

// delegatingProfileTurn starts a delegating profile task on conv, has it
// delegate to prod-east, and returns the parent's and the child's
// executions and the parent's origin.
func delegatingProfileTurn(t *testing.T, r *rig, conv string) (parent, child *lib.TaskExecution, origin *lib.Envelope) {
	t.Helper()
	ctx := context.Background()
	r.adapter.inbox <- profileTurn(conv, "chat", nil)
	origin = submissionOn(t, r, "chat")
	parent = r.execFor(t, origin, "chat")
	_ = parent.PublishStatus(ctx, lib.StateWorking, false)
	data, _ := json.Marshal(lib.DelegateRequest{Addressee: "prod-east", Text: "look at prod"})
	if err := parent.PublishArtifact(ctx, lib.Artifact{ArtifactID: "artifact-" + lib.ArtifactDelegate, Name: lib.ArtifactDelegate,
		Parts: []lib.Part{{Kind: "data", Data: data}}}); err != nil {
		t.Fatal(err)
	}
	childEnv := submissionOn(t, r, "prod-east")
	return parent, r.execFor(t, childEnv, "prod-east"), origin
}

func postsFor(r *rig, conv string) []string { return r.adapter.postTextsFor(conv) }

// TestADelegatingProfileTaskShowsTheRoomOneAnswer (#7904): a profile task
// that delegates and answers from its child's result shows the room that one
// answer. Its waiting note isn't posted (the child's line shows the wait),
// and its child's answer goes to the parent, not into the thread.
func TestADelegatingProfileTaskShowsTheRoomOneAnswer(t *testing.T) {
	t.Parallel()
	r := startProfileRig(t)
	r.g.profiles.put("chat", &lib.AgentCard{Name: "chat", Delegates: true})
	conv := "discord:30/one"
	parent, child, origin := delegatingProfileTurn(t, r, conv)
	publishChildWait(t, r, origin, "chat", 1)
	completeTask(t, child, "CHILD-ANSWER: 3 namespaces")
	waitFor(t, "the child's result on the parent's .in", func() bool {
		for _, e := range streamEnvelopes(t, r.url, lib.TaskInSubject("chat", origin.TaskID)) {
			if c, ok := lib.ChildResultOf(messageParts(t, e.env)); ok && c.Text == "CHILD-ANSWER: 3 namespaces" {
				return true
			}
		}
		return false
	})
	completeTask(t, parent, "PARENT-ANSWER: 3 namespaces, kubeagents-system among them")
	waitFor(t, "the parent's answer", func() bool {
		for _, p := range postsFor(r, conv) {
			if strings.Contains(p, "PARENT-ANSWER") {
				return true
			}
		}
		return false
	})
	answers := 0
	for _, p := range postsFor(r, conv) {
		if strings.Contains(p, "CHILD-ANSWER") {
			t.Errorf("the child's answer was posted: %q", p)
		}
		if strings.Contains(p, "waiting on") {
			t.Errorf("the waiting note was posted: %q", p)
		}
		if strings.Contains(p, "PARENT-ANSWER") {
			answers++
		}
	}
	if answers != 1 {
		t.Errorf("the parent's answer was posted %d times, want once", answers)
	}
}

// TestAChildsAnswerPostsWhenItsWaitingProfileParentIsNotSentIt: the relay
// holds a completed child's answer back for its waiting profile parent, but
// a hand-over that fails leaves the parent without it, so the room is shown
// the answer after all, as before #7904, instead of nobody.
func TestAChildsAnswerPostsWhenItsWaitingProfileParentIsNotSentIt(t *testing.T) {
	t.Parallel()
	r := startProfileRig(t)
	r.g.childResultFails = func() bool { return true }
	r.g.profiles.put("chat", &lib.AgentCard{Name: "chat", Delegates: true})
	conv := "discord:30/unsent"
	_, child, _ := delegatingProfileTurn(t, r, conv)
	completeTask(t, child, "CHILD-ANSWER: 3 namespaces")
	waitFor(t, "the child's answer, posted once the hand-over failed", func() bool {
		for _, p := range postsFor(r, conv) {
			if strings.Contains(p, "CHILD-ANSWER") {
				return true
			}
		}
		return false
	})
}

// TestAChildThatEndsAfterItsParentsWaitClosedStillPosts: the reviewers'
// case. A profile parent's deadline reserve delivers without its child, so
// its executor closes the wait (lib.ChildWait.Closed) and will drop the
// child's result. The child then completes, before the parent's own end:
// the room is shown its answer, as before #7904, and the closed status
// itself posts nothing.
func TestAChildThatEndsAfterItsParentsWaitClosedStillPosts(t *testing.T) {
	t.Parallel()
	r := startProfileRig(t)
	r.g.profiles.put("chat", &lib.AgentCard{Name: "chat", Delegates: true})
	conv := "discord:30/closed"
	_, child, origin := delegatingProfileTurn(t, r, conv)
	publishChildWait(t, r, origin, "chat", 1)
	publishChildWaitPart(t, r, origin, "chat", lib.ChildWait{Closed: true}, "")
	waitForRecord(t, r, conv, "the parent's closed wait", func(rec *SessionRecord) bool {
		ref, _ := rec.TaskRefFor(origin.TaskID)
		return ref.WaitClosedRound == 1
	})
	completeTask(t, child, "CHILD-ANSWER: 3 namespaces")
	waitFor(t, "the late child's answer in the room", func() bool {
		for _, p := range postsFor(r, conv) {
			if strings.Contains(p, "CHILD-ANSWER") {
				return true
			}
		}
		return false
	})
	for _, p := range postsFor(r, conv) {
		if strings.HasPrefix(p, "ℹ️") {
			t.Errorf("a status note was posted: %q", p)
		}
	}
}

// TestAWaitingProfileParentsFailedChildStillShowsItsNotice: only a completed
// child's answer is left to the parent; a child that fails still posts its
// notice, so the room sees what went wrong.
func TestAWaitingProfileParentsFailedChildStillShowsItsNotice(t *testing.T) {
	t.Parallel()
	r := startProfileRig(t)
	r.g.profiles.put("chat", &lib.AgentCard{Name: "chat", Delegates: true})
	conv := "discord:30/fail"
	_, child, _ := delegatingProfileTurn(t, r, conv)
	if err := child.PublishStatus(context.Background(), lib.StateFailed, true); err != nil {
		t.Fatal(err)
	}
	waitFor(t, "the child's failure notice", func() bool {
		for _, p := range postsFor(r, conv) {
			if strings.Contains(p, terminalNotice(lib.StateFailed, "")) {
				return true
			}
		}
		return false
	})
}

// TestAChildOfAnEndedProfileParentStillPosts: a parent that has ended reads
// no result, so a child whose answer arrives then posts it as any task's.
// Normally the parent's end cancels its live children first (and a canceled
// child's result is muted); this is the race where the child's terminal is
// relayed after the relay retired the parent's index entry but before that
// cancel. The parent's terminal itself is not published here, so nothing
// cancels the child.
func TestAChildOfAnEndedProfileParentStillPosts(t *testing.T) {
	t.Parallel()
	r := startProfileRig(t)
	r.g.profiles.put("chat", &lib.AgentCard{Name: "chat", Delegates: true})
	conv := "discord:30/ended"
	_, child, origin := delegatingProfileTurn(t, r, conv)
	if err := r.g.reg.DropTask(context.Background(), origin.TaskID); err != nil {
		t.Fatal(err)
	}
	completeTask(t, child, "CHILD-LATE: 3 namespaces")
	waitFor(t, "the late child's answer", func() bool {
		for _, p := range postsFor(r, conv) {
			if strings.Contains(p, "CHILD-LATE") {
				return true
			}
		}
		return false
	})
}

// Only a delegated child routed to a profile names its parent on its status
// line (#9395, #9762): a top-level profile task, a wake, and a child routed to
// the platform agent or a session name none.
func TestOnlyAProfileChildsLineNamesItsParent(t *testing.T) {
	route := &profileRoute{Profile: "prod-east", Kind: lib.SubmitKindChild}
	for _, tc := range []struct {
		name string
		ts   taskStart
		want string
	}{
		{"a profile child", taskStart{Route: route, Role: taskRoleChild, ParentTaskID: "task-p"}, "task-p"},
		{"a child routed to the platform agent or a session", taskStart{Role: taskRoleChild, ParentTaskID: "task-p"}, ""},
		{"a top-level profile task", taskStart{Route: &profileRoute{Profile: "prod-east", Kind: lib.SubmitKindTop}, ParentTaskID: "task-p"}, ""},
		{"a wake on a profile route", taskStart{Route: route, Role: taskRoleWake, ParentTaskID: "task-p"}, ""},
	} {
		if got := lineParent(tc.ts); got != tc.want {
			t.Errorf("%s: lineParent = %q, want %q", tc.name, got, tc.want)
		}
	}
}
