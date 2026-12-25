package gateway

import (
	"context"
	"encoding/json"
	"io"
	"log/slog"
	"net/http"
	"os"
	"path/filepath"
	"strings"
	"testing"
	"time"

	"github.com/gke-labs/kube-agents/a2a/lib"
)

// submittedChange reads the taskParameters part of a profile submission:
// whether there is one, and its changeRequested.
func submittedChange(t *testing.T, env *lib.Envelope) (found, changeRequested bool) {
	t.Helper()
	params, found, err := lib.TaskParametersOf(messageParts(t, env))
	if err != nil {
		t.Fatalf("taskParameters part: %v", err)
	}
	return found, params.ChangeRequested
}

func confirmTurn(conversation, profile string, params map[string]string) InboundMessage {
	m := profileTurn(conversation, profile, params)
	m.Intent = IntentConfirm
	return m
}

// A typed message never requests a change, and a confirm action always
// does, on the submission and on the entry its children inherit from.
func TestChangeRequested_OnlyAConfirmIntentSetsIt(t *testing.T) {
	cases := []struct {
		name string
		turn InboundMessage
		want bool
	}{
		{"free text", profileTurn("discord:cr/1", "cluster", targetParams("p1", "us-east1", "prod")), false},
		// Free text that says yes is still free text.
		{"free text that confirms", func() InboundMessage {
			m := profileTurn("discord:cr/2", "cluster", targetParams("p1", "us-east1", "prod"))
			m.Text = "yes, open the pull request"
			return m
		}(), false},
		{"confirm intent", confirmTurn("discord:cr/3", "cluster", targetParams("p1", "us-east1", "prod")), true},
	}
	for _, tc := range cases {
		t.Run(tc.name, func(t *testing.T) {
			r := startProfileRig(t)
			turn := tc.turn
			if turn.Intent == IntentConfirm {
				turn = armOffer(t, r, turn)
			}
			r.adapter.inbox <- turn
			env := submissionOn(t, r, "prod-east")
			found, got := submittedChange(t, env)
			if !found || got != tc.want {
				t.Fatalf("submission changeRequested = %v (part found %v), want %v", got, found, tc.want)
			}
			waitForRecord(t, r, tc.turn.Conversation, "the entry", func(rec *SessionRecord) bool {
				ref, ok := rec.TaskRefFor(env.TaskID)
				return ok && ref.ChangeRequested == tc.want
			})
		})
	}
}

// A profile with no declared parameters gets the part only when a change is
// requested, and then with an empty parameter set beside the flag.
func TestChangeRequested_ThePartIsAttachedWhenOnlyTheFlagIsSet(t *testing.T) {
	r := startProfileRig(t)
	r.g.profiles.put("chat", &lib.AgentCard{Name: "chat", Delegates: true})
	r.adapter.inbox <- profileTurn("discord:cr/4", "chat", nil)
	if found, _ := submittedChange(t, submissionOn(t, r, "chat")); found {
		t.Fatal("a parameterless free-text submission carries a taskParameters part")
	}

	r2 := startProfileRig(t)
	r2.g.profiles.put("chat", &lib.AgentCard{Name: "chat", Delegates: true})
	r2.adapter.inbox <- armOffer(t, r2, confirmTurn("discord:cr/5", "chat", nil))
	params, found, err := lib.TaskParametersOf(messageParts(t, submissionOn(t, r2, "chat")))
	if err != nil || !found || !params.ChangeRequested || len(params.Parameters) != 0 {
		t.Fatalf("part = %+v, found %v, err %v; want an empty set with changeRequested", params, found, err)
	}
}

// The unit form of the same rule, including the routes that carry no part.
func TestSubmissionPayload_AttachesThePartForTheFlagOnAProfileRouteOnly(t *testing.T) {
	cases := []struct {
		name            string
		route           *profileRoute
		changeRequested bool
		wantPart        bool
	}{
		{"platform, no change", nil, false, false},
		{"platform, change", nil, true, false},
		{"profile without parameters, no change", &profileRoute{Profile: "chat"}, false, false},
		{"profile without parameters, change", &profileRoute{Profile: "chat"}, true, true},
		{"profile with parameters, no change", &profileRoute{Profile: "c", Params: targetParams("p", "l", "c")}, false, true},
	}
	for _, tc := range cases {
		t.Run(tc.name, func(t *testing.T) {
			raw, err := submissionPayload("hi", "task-1", "ctx-1", tc.route, tc.changeRequested)
			if err != nil {
				t.Fatal(err)
			}
			var m lib.Message
			if err := json.Unmarshal(raw, &m); err != nil {
				t.Fatal(err)
			}
			params, found, err := lib.TaskParametersOf(m.Parts)
			if err != nil || found != tc.wantPart {
				t.Fatalf("part found = %v (err %v), want %v", found, err, tc.wantPart)
			}
			if found && params.ChangeRequested != tc.changeRequested {
				t.Fatalf("changeRequested = %v, want %v", params.ChangeRequested, tc.changeRequested)
			}
		})
	}
}

// A child's changeRequested is its parent's, read from the gateway's
// entry: true under a confirmed parent, false under a typed one, and never
// raised by anything the delegate request carries: a request carrying a
// changeRequested key is malformed (the shape names no such key, and it is
// decoded strictly), so it mints no child at all.
func TestChangeRequested_AChildInheritsItsParentsAndCannotRaiseIt(t *testing.T) {
	cases := []struct {
		name    string
		confirm bool
		// request is the delegate artifact's data, written raw so it can
		// carry what a model might add.
		request string
		want    bool
		// malformed: the request mints no child.
		malformed bool
	}{
		{"confirmed parent", true, `{"addressee":"prod-east","text":"look at prod"}`, true, false},
		{"typed parent", false, `{"addressee":"prod-east","text":"look at prod"}`, false, false},
		{"typed parent, request claims a change", false,
			`{"addressee":"prod-east","text":"look at prod","changeRequested":true,"taskParameters":{"parameters":{},"changeRequested":true}}`, false, true},
	}
	for i, tc := range cases {
		t.Run(tc.name, func(t *testing.T) {
			r := startProfileRig(t)
			r.g.profiles.put("chat", &lib.AgentCard{Name: "chat", Delegates: true})
			ctx := context.Background()
			conv := "discord:cr-child/" + string(rune('a'+i))
			turn := profileTurn(conv, "chat", nil)
			if tc.confirm {
				turn.Intent = IntentConfirm
				turn = armOffer(t, r, turn)
			}
			r.adapter.inbox <- turn
			origin := submissionOn(t, r, "chat")
			parent := r.execFor(t, origin, "chat")
			if err := parent.PublishStatus(ctx, lib.StateWorking, false); err != nil {
				t.Fatal(err)
			}
			if err := parent.PublishArtifact(ctx, lib.Artifact{ArtifactID: "artifact-cr-" + lib.ArtifactDelegate, Name: lib.ArtifactDelegate,
				Parts: []lib.Part{{Kind: "data", Data: json.RawMessage(tc.request)}}}); err != nil {
				t.Fatal(err)
			}
			if tc.malformed {
				waitForRecord(t, r, conv, "the parent's delegation end", func(rec *SessionRecord) bool {
					return rec.delegationEndFor(origin.TaskID) == notStartedEnd(whyRequestMalformed)
				})
				if got := streamEnvelopes(t, r.url, lib.SubmitSubjectPrefix+"prod-east.>"); len(got) != 0 {
					t.Fatalf("a malformed request minted %d children", len(got))
				}
				return
			}
			child := submissionOn(t, r, "prod-east")
			if found, got := submittedChange(t, child); !found || got != tc.want {
				t.Fatalf("child changeRequested = %v (part found %v), want %v", got, found, tc.want)
			}
			waitForRecord(t, r, conv, "the child's entry", func(rec *SessionRecord) bool {
				ref, ok := rec.TaskRefFor(child.TaskID)
				return ok && ref.ParentTaskID == origin.TaskID && ref.ChangeRequested == tc.want
			})
		})
	}
}

// A wake continues its delegating turn, so it carries that turn's value.
func TestChangeRequested_AWakeCarriesItsDelegatingTurns(t *testing.T) {
	for _, want := range []bool{true, false} {
		t.Run(map[bool]string{true: "confirmed", false: "typed"}[want], func(t *testing.T) {
			r, spawn := startRigWithSpawner(t)
			conv := "discord:g1/cr-wake"
			origin, _, child := delegated(t, r, spawn, conv, "")
			putRecord(t, r, conv, func(rec *SessionRecord) {
				for i := range rec.Tasks {
					if rec.Tasks[i].ID == origin.TaskID {
						rec.Tasks[i].ChangeRequested = want
					}
				}
			})
			completeTask(t, r.execFor(t, child, targetPlatform), "fleet is green")
			waitFor(t, "wake spawn", func() bool { return len(spawn.calls()) == 2 })
			wake := r.awaitTask(t, spawn.calls()[1].Session)
			waitForRecord(t, r, conv, "the wake's entry", func(rec *SessionRecord) bool {
				ref, ok := rec.TaskRefFor(wake.TaskID)
				return ok && ref.Role == taskRoleWake && ref.ChangeRequested == want
			})
		})
	}
}

// A confirm while a task runs is refused, not steered: a steer can't change
// what the running task was granted.
func TestChangeRequested_AConfirmWhileATaskRunsIsRefusedNotSteered(t *testing.T) {
	r := startProfileRig(t)
	conv := "discord:cr/6"
	r.adapter.inbox <- InboundMessage{Conversation: conv, Kind: "dm", AuthorID: "1001", MessageID: "m-cr6a", Text: "how is the fleet?"}
	origin := r.awaitTask(t, "platform")
	r.adapter.inbox <- InboundMessage{Conversation: conv, Kind: "dm", AuthorID: "1001", MessageID: "m-cr6b", Text: "open the PR", Intent: IntentConfirm}
	waitFor(t, "the refusal", postedContaining(r, noticeConfirmWhileRunning))
	for _, e := range inSubjectEnvelopes(t, r.url, "platform") {
		if e.TaskID == origin.TaskID && e.EnvelopeID != origin.EnvelopeID && e.Kind == lib.KindMessage {
			t.Fatal("the confirm was steered into the running task")
		}
	}
}

// A confirm whose text reads "stop" is a confirm: the intent, not the text,
// says what the message is.
func TestChangeRequested_AConfirmReadingStopIsNotAStop(t *testing.T) {
	r := startProfileRig(t)
	conv := "discord:cr/7"
	r.adapter.inbox <- armOffer(t, r, InboundMessage{Conversation: conv, Kind: "dm", AuthorID: "1001", MessageID: "m-cr7", Text: "stop", Intent: IntentConfirm})
	origin := r.awaitTask(t, "platform")
	waitForRecord(t, r, conv, "the confirmed entry", func(rec *SessionRecord) bool {
		ref, ok := rec.TaskRefFor(origin.TaskID)
		return ok && ref.ChangeRequested
	})
}

// The console's confirm button is a frame on chat.console.<token>.confirm:
// it carries the confirm intent, and the conversation comes from the
// subject exactly as on .in.
func TestConsoleConfirmSubjectCarriesTheConfirmIntent(t *testing.T) {
	r := startConsoleRig(t)
	r.send(t, "tab-cr", ConsoleInFrame{MessageID: "m1", Text: "do it", Kind: "text"})
	r.sendConfirm(t, "tab-cr", ConsoleInFrame{MessageID: "m2", Text: "do it"})
	waitFor(t, "both frames", func() bool { return len(r.inbound()) == 2 })
	for _, m := range r.inbound() {
		want := map[string]string{"m1": "", "m2": IntentConfirm}[m.MessageID]
		if m.Intent != want {
			t.Errorf("frame %s intent = %q, want %q", m.MessageID, m.Intent, want)
		}
		if m.Conversation != "console:tab-cr" || m.AuthorID != consoleAuthor || m.Backend != consoleBackend {
			t.Errorf("frame %s = %+v, want conversation console:tab-cr from the console author", m.MessageID, m)
		}
	}
}

// A frame of kind "confirm" on .in is not a confirm: the subject is the only
// route to the intent, so the frame is dropped as an unknown kind, logged,
// and never forwarded (as a confirm or as a typed ask).
func TestConsoleConfirmKindOnTheInSubjectIsRefused(t *testing.T) {
	r := startConsoleRig(t)
	r.send(t, "tab-cr2", ConsoleInFrame{MessageID: "m1", Text: "do it", Kind: "confirm"})
	// Frames on one subscription are handled in order, so once m2 is in,
	// m1 has been handled.
	r.send(t, "tab-cr2", ConsoleInFrame{MessageID: "m2", Text: "a typed ask"})
	waitFor(t, "the typed frame", func() bool { return len(r.inbound()) == 1 })
	got := r.inbound()
	if got[0].MessageID != "m2" || got[0].Intent != "" {
		t.Errorf("got %+v, want only m2 with no intent", got)
	}
	if !strings.Contains(r.logs.String(), `reason="unknown kind" kind=confirm`) {
		t.Errorf("kind confirm on .in was not dropped as an unknown kind:\n%s", r.logs.String())
	}
}

// The inject door refuses intent "confirm" with a 400 unless it is armed to
// take it (A2A_INJECT_CONFIRM), and starts nothing for the refused post.
func TestInjectConfirmIntentNeedsItsFlag(t *testing.T) {
	r := startInjectRig(t)
	body, _ := json.Marshal(injectRequest{Conversation: "c-confirm-off", Author: injectTestAuthor, Text: "open the PR", Intent: IntentConfirm})
	resp, err := r.do(t, http.MethodPost, r.base+injectPath, body, injectTestToken)
	if err != nil {
		t.Fatal(err)
	}
	reply, _ := io.ReadAll(resp.Body)
	resp.Body.Close()
	if resp.StatusCode != http.StatusBadRequest || !strings.Contains(string(reply), "A2A_INJECT_CONFIRM") {
		t.Fatalf("intent confirm on an unarmed door = %d %s; want 400 naming A2A_INJECT_CONFIRM", resp.StatusCode, reply)
	}
	key, _ := injectConversationKey("c-confirm-off")
	if rec, _ := r.g.reg.Get(context.Background(), key); rec != nil {
		t.Fatalf("a refused confirm left a conversation record: %+v", rec)
	}

	// A typed message on the same door is unaffected.
	body, _ = json.Marshal(injectRequest{Conversation: "c-typed-off", Author: injectTestAuthor, Text: "hi"})
	resp, err = r.do(t, http.MethodPost, r.base+injectPath, body, injectTestToken)
	if err != nil {
		t.Fatal(err)
	}
	resp.Body.Close()
	if resp.StatusCode != http.StatusOK {
		t.Fatalf("typed message on the same door = %d, want 200", resp.StatusCode)
	}
}

func TestInjectConfirmEnvNeedsTheDoor(t *testing.T) {
	setBaseEnv(t)
	t.Setenv("A2A_INJECT_LISTEN", "")
	t.Setenv("A2A_INJECT_CONFIRM", "true")
	if _, err := FromEnv(); err == nil || !strings.Contains(err.Error(), "A2A_INJECT_CONFIRM") {
		t.Fatalf("FromEnv with A2A_INJECT_CONFIRM and no door = %v; want a refusal naming it", err)
	}
	t.Setenv("A2A_INJECT_LISTEN", "127.0.0.1:8099")
	t.Setenv("A2A_INJECT_TOKEN", "s3cret")
	cfg, err := FromEnv()
	if err != nil || !cfg.InjectConfirm {
		t.Fatalf("FromEnv armed = %+v, %v; want InjectConfirm", cfg, err)
	}
	t.Setenv("A2A_INJECT_CONFIRM", "yes")
	if cfg, err := FromEnv(); err != nil || cfg.InjectConfirm {
		t.Fatalf(`FromEnv with A2A_INJECT_CONFIRM=yes = %v, %v; only "true" arms it`, cfg != nil && cfg.InjectConfirm, err)
	}
}

// The inject door, armed for it, takes intent "confirm" with the offer it
// names, and refuses any other intent.
func TestInjectConfirmIntent(t *testing.T) {
	r := startInjectRigWith(t, func(c *Config) { c.InjectConfirm = true })
	resp, err := r.do(t, http.MethodPost, r.base+injectPath,
		[]byte(`{"conversation":"c-bad","author":"1001","text":"hi","intent":"cancel"}`), injectTestToken)
	if err != nil {
		t.Fatal(err)
	}
	resp.Body.Close()
	if resp.StatusCode != http.StatusBadRequest {
		t.Fatalf("intent cancel on /inject = %d, want 400", resp.StatusCode)
	}

	for _, tc := range []struct {
		conv, intent string
		want         bool
	}{{"c-typed", "", false}, {"c-confirm", IntentConfirm, true}} {
		// A confirm names the conversation's live offer.
		offer := ""
		if tc.intent == IntentConfirm {
			key, _ := injectConversationKey(tc.conv)
			offer = armOfferOn(t, r.g, key, injectConversationKind, injectBackend, injectTestAuthor)
		}
		body, _ := json.Marshal(injectRequest{Conversation: tc.conv, Author: injectTestAuthor, Text: "open the PR", Intent: tc.intent, OfferID: offer})
		resp, err := r.do(t, http.MethodPost, r.base+injectPath, body, injectTestToken)
		if err != nil {
			t.Fatal(err)
		}
		var out injectResponse
		err = json.NewDecoder(resp.Body).Decode(&out)
		resp.Body.Close()
		if err != nil || out.TaskID == "" {
			t.Fatalf("%s: reply %+v, err %v; want a task", tc.conv, out, err)
		}
		key, _ := injectConversationKey(tc.conv)
		deadline := time.Now().Add(5 * time.Second)
		for {
			rec, _ := r.g.reg.Get(context.Background(), key)
			if rec != nil {
				if ref, ok := rec.TaskRefFor(out.TaskID); ok {
					if ref.ChangeRequested != tc.want {
						t.Fatalf("%s: entry changeRequested = %v, want %v", tc.conv, ref.ChangeRequested, tc.want)
					}
					break
				}
			}
			if time.Now().After(deadline) {
				t.Fatalf("%s: no entry for %s", tc.conv, out.TaskID)
			}
			time.Sleep(20 * time.Millisecond)
		}
	}
}

// A confirm frame on .in, which console-mcp can publish, never reaches a
// submission as a change request: the console adapter drops it, and the
// typed turn after it is submitted with changeRequested false. Only
// chat.console.<token>.confirm carries the intent.
func TestChangeRequested_AConfirmFrameOnTheInSubjectNeverSetsIt(t *testing.T) {
	console := startConsoleRig(t)
	params := targetParams("p1", "us-east1", "prod")
	console.send(t, "tab-cr-in", ConsoleInFrame{MessageID: "m1", Text: "open the pull request", Kind: "confirm", Addressee: "cluster", Parameters: params})
	console.send(t, "tab-cr-in", ConsoleInFrame{MessageID: "m2", Text: "what's wrong with it", Addressee: "cluster", Parameters: params})
	waitFor(t, "the typed frame", func() bool { return len(console.inbound()) >= 1 })
	turns := console.inbound()
	for _, m := range turns {
		if m.Intent == IntentConfirm {
			t.Fatalf("a frame on .in came through with the confirm intent: %+v", m)
		}
	}
	if len(turns) != 1 || turns[0].MessageID != "m2" {
		t.Fatalf("console turns = %+v, want only m2", turns)
	}

	r := startProfileRig(t)
	r.adapter.inbox <- turns[0]
	env := submissionOn(t, r, "prod-east")
	if found, got := submittedChange(t, env); got {
		t.Fatalf("submission changeRequested = %v (part found %v), want false", got, found)
	}
}

// The ingress line records whether a human's confirm asked for a change:
// it's the gateway's own audit of what a task's submission may mint a
// permit for, and the evidence a live run reads.
func TestTheIngressLineRecordsChangeRequested(t *testing.T) {
	for _, tc := range []struct {
		name string
		turn InboundMessage
		want string
	}{
		{"typed", profileTurn("discord:ing/1", "cluster", targetParams("p1", "us-east1", "prod")), "changeRequested=false"},
		{"confirm", confirmTurn("discord:ing/2", "cluster", targetParams("p1", "us-east1", "prod")), "changeRequested=true"},
	} {
		t.Run(tc.name, func(t *testing.T) {
			logs := &lockedBuffer{}
			scope := filepath.Join(t.TempDir(), "scope.json")
			if err := os.WriteFile(scope, []byte(`{"present":true,"projects":["p1"]}`), 0o600); err != nil {
				t.Fatal(err)
			}
			r := startRigWithLogger(t, func(c *Config) { c.ScopeFile = scope; c.Namespace = "kubeagents-system" },
				slog.New(slog.NewTextHandler(logs, nil)))
			r.g.profiles.put("cluster", &lib.AgentCard{Name: "cluster", Parameters: clusterParams, YieldToPinned: true})
			r.g.profiles.put("prod-east", &lib.AgentCard{Name: "prod-east", Parameters: clusterParams, Delegates: true,
				ClusterRef: &lib.ClusterRef{ProjectID: "p1", Location: "us-east1", Cluster: "prod"}})
			turn := tc.turn
			if turn.Intent == IntentConfirm {
				turn = armOffer(t, r, turn)
			}
			r.adapter.inbox <- turn
			_ = submissionOn(t, r, "prod-east")
			waitFor(t, "the ingress line", func() bool {
				for _, line := range strings.Split(logs.String(), "\n") {
					if strings.Contains(line, "msg=ingress") && strings.Contains(line, tc.turn.Conversation) {
						return strings.Contains(line, tc.want)
					}
				}
				return false
			})
		})
	}
}

// A typed console frame addressed to a profile, the shape MCP send_message
// sends (#6116), can't carry a change request as a parameter: a parameter
// is a name in the task's parameter map, never TaskParameters.ChangeRequested,
// and every spelling of changeRequested refuses the turn with nothing
// submitted: one with a capital fails the lower-case parameter-name rule
// (lib.TaskParameterNameRE), and a lower-case one is a parameter the profile
// doesn't declare. Only a frame on chat.console.<token>.confirm carries the
// intent, and console-mcp can't publish there (k8s-operator's
// TestConsoleGrantOnARealServer).
func TestChangeRequested_AParameterNamedForItIsNeverAChangeRequest(t *testing.T) {
	for i, tc := range []struct{ name, refusal string }{
		{"changeRequested", "is not a lower-case identifier"},
		{"ChangeRequested", "is not a lower-case identifier"},
		{"CHANGEREQUESTED", "is not a lower-case identifier"},
		{"changerequested", `doesn't take parameter "changerequested"`},
		{"change_requested", `doesn't take parameter "change_requested"`},
	} {
		name := tc.name
		t.Run(name, func(t *testing.T) {
			console := startConsoleRig(t)
			params := targetParams("p1", "us-east1", "prod")
			params[name] = "true"
			tab := "tab-cr-param-" + string(rune('a'+i))
			console.send(t, tab, ConsoleInFrame{MessageID: "m1", Text: "open the pull request", Addressee: "cluster", Parameters: params})
			waitFor(t, "the typed frame", func() bool { return len(console.inbound()) >= 1 })
			turn := console.inbound()[0]
			if turn.Intent == IntentConfirm {
				t.Fatalf("a typed frame came through with the confirm intent: %+v", turn)
			}

			r := startProfileRig(t)
			r.adapter.inbox <- turn
			waitFor(t, "the refusal", func() bool {
				for _, p := range r.adapter.postTexts() {
					if strings.Contains(p, tc.refusal) {
						return true
					}
				}
				return false
			})
			got := append(streamEnvelopes(t, r.url, "a2a.tasks.>"), streamEnvelopes(t, r.url, lib.SubmitSubjectPrefix+">")...)
			for _, e := range got {
				if _, cr := submittedChange(t, e.env); cr {
					t.Fatalf("a parameter named %q became a change request on %s", name, e.subject)
				}
			}
			if len(got) != 0 {
				t.Fatalf("published %d message(s) for a refused turn: %s", len(got), got[0].subject)
			}
		})
	}
}

// TestChangeRequested_NeverReachesBelowAWake: the confirm's permit goes to a
// confirmed turn's child (the first hop, as before #6861), but never to a
// wake's child: a session-route confirm names no target to match a second
// step against. A child's own children inherit from it, so the permit is gone
// at depth 3 too.
func TestChangeRequested_NeverReachesBelowAWake(t *testing.T) {
	turn := TaskRef{ID: "turn", ChangeRequested: true}
	if !childChangeRequested(turn) {
		t.Fatal("a confirmed turn's child lost the permit (the first hop)")
	}
	wake := TaskRef{ID: "wake", Role: taskRoleWake, WakeDelegate: true, ChangeRequested: true}
	if childChangeRequested(wake) {
		t.Fatal("a wake's child (depth 2) carries the permit")
	}
	depth2 := TaskRef{ID: "child", Role: taskRoleChild, ParentTaskID: "wake", ChangeRequested: childChangeRequested(wake)}
	if childChangeRequested(depth2) {
		t.Fatal("the wake's child's child (depth 3) carries the permit")
	}
}

// TestChangeRequested_AWakesProfileChildGetsNoPermit is the review's probe
// (toshiowang, #7246): a woken session that carries its delegating turn's
// confirm delegates to the cluster profile on a cluster nobody confirmed, and
// the child is submitted without the permit, on its entry and its
// submission's taskParameters, so it needs a fresh confirm.
func TestChangeRequested_AWakesProfileChildGetsNoPermit(t *testing.T) {
	t.Parallel()
	r, spawn, _ := startFanOutRig(t, 2)
	ctx := context.Background()
	conv := "discord:g1/cr-wake-child"
	wake, _, wexec, _ := wokenSession(t, r, spawn, conv, "prod-east needs a PodDisruptionBudget")
	putRecord(t, r, conv, func(rec *SessionRecord) {
		for i := range rec.Tasks {
			if rec.Tasks[i].ID == wake.TaskID {
				rec.Tasks[i].ChangeRequested = true
			}
		}
	})
	if err := wexec.PublishArtifact(ctx, delegateArtifactWithParameters(t, "cluster", "apply the PodDisruptionBudget", targetParams("p1", "us-east1", "prod-west"))); err != nil {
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
	if child.ChangeRequested {
		t.Fatal("the wake's child is on record with the permit")
	}
	if _, got := submittedChange(t, childEnv(t, r, child)); got {
		t.Fatal("the wake's profile child was submitted with changeRequested")
	}
}
