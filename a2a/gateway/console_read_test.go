package gateway

import (
	"bytes"
	"context"
	"crypto"
	"crypto/rand"
	"crypto/rsa"
	"crypto/sha256"
	"encoding/base64"
	"encoding/json"
	"errors"
	"fmt"
	"log/slog"
	"math/big"
	"sync/atomic"
	"testing"
	"time"

	"github.com/nats-io/nats.go"

	"github.com/gke-labs/kube-agents/a2a/lib"
	"github.com/gke-labs/kube-agents/a2a/lib/identitytoken"
)

// The console read route and the conversation owner (#9208).

const (
	crIssuer   = "https://login.example.com"
	crAudience = "kube-agents-gateway"
	crKid      = "k1"
	crTokenA   = "0123456789abcdef0123456789abcdef"
	crTokenB   = "fedcba9876543210fedcba9876543210"
)

var crPS = NewPseudonymizer([]byte("console-read-salt"))

type crKeys struct {
	key *rsa.PrivateKey
	v   *identitytoken.Verifier
	// cfg is the setting v was built from, for a rig's gateway.
	cfg *ConsoleIdentityConfig
}

func newCRKeys(t *testing.T) *crKeys {
	t.Helper()
	k, err := rsa.GenerateKey(rand.Reader, 2048)
	if err != nil {
		t.Fatal(err)
	}
	enc := base64.RawURLEncoding.EncodeToString
	doc, _ := json.Marshal(map[string]any{"keys": []map[string]any{
		{"kty": "RSA", "kid": crKid, "n": enc(k.N.Bytes()), "e": enc(big.NewInt(int64(k.E)).Bytes())},
	}})
	cfg := &ConsoleIdentityConfig{Config: identitytoken.Config{Issuer: crIssuer, Audiences: []string{crAudience}, JWKS: doc}}
	v, err := newConsoleIdentityVerifier(cfg, slog.Default())
	if err != nil {
		t.Fatal(err)
	}
	return &crKeys{key: k, v: v, cfg: cfg}
}

func (k *crKeys) token(t *testing.T, sub string, claims map[string]any) string {
	t.Helper()
	enc := base64.RawURLEncoding.EncodeToString
	c := map[string]any{"iss": crIssuer, "aud": crAudience, "sub": sub, "iat": time.Now().Unix(), "exp": time.Now().Add(5 * time.Minute).Unix()}
	for name, v := range claims {
		c[name] = v
	}
	h, _ := json.Marshal(map[string]any{"alg": "RS256", "kid": crKid})
	p, _ := json.Marshal(c)
	input := enc(h) + "." + enc(p)
	d := sha256.Sum256([]byte(input))
	sig, err := rsa.SignPKCS1v15(rand.Reader, k.key, crypto.SHA256, d[:])
	if err != nil {
		t.Fatal(err)
	}
	return input + "." + enc(sig)
}

func crPerson(sub string) *TaskRequester {
	return &TaskRequester{Backend: consoleBackend, Subject: requesterSubject(crPS, consoleBackend, consolePersonPrefix+consolePersonID(crIssuer, sub))}
}

type fakeConsoleReader struct {
	recs   map[string]*SessionRecord
	states map[string]ConversationState
	// reports holds each bucket's records by key, written at FinishedAt.
	reports map[string]map[string]*ScheduledReport
	// revisions overrides a record's revision by key (default: its
	// FinishedAt in nanoseconds).
	revisions map[string]uint64
	// tiers is the explicit tier membership, by requester.
	tiers map[TaskRequester]string
	// reportErr fails the key listing; readErr fails reading the record
	// at readErrKey.
	reportErr  error
	readErr    error
	readErrKey string
	// scope is what Scope answers, or scopeErr fails it.
	scope    lib.ConsoleScope
	scopeErr error
	// runs holds each run's events by addressee/taskID for the run op;
	// runErr fails every run read.
	runs   map[string][]*lib.Envelope
	runErr error
	// kept holds each run steps bucket's raw records by key; keptErr
	// fails every read of one, and keptReads counts the reads by bucket.
	kept      map[string]map[string]string
	keptErr   error
	keptReads map[string]int
}

func (f fakeConsoleReader) Scope() (lib.ConsoleScope, error) { return f.scope, f.scopeErr }

func (f fakeConsoleReader) ReportKeys(_ context.Context, bucket string) ([]reportKey, error) {
	if f.reportErr != nil {
		return nil, f.reportErr
	}
	var out []reportKey
	seen := map[uint64]string{}
	for k, r := range f.reports[bucket] {
		// A record's revision is its write's place in the bucket: by
		// default its FinishedAt, which every fixture keeps unique; a
		// test that rewrites a record sets revisions.
		rev := uint64(r.FinishedAt.UnixNano())
		if v, ok := f.revisions[k]; ok {
			rev = v
		}
		if other, dup := seen[rev]; dup || rev == 0 {
			// A bucket's revisions are unique and above zero; a fixture
			// that breaks that would test the fake, not the cursor.
			panic(fmt.Sprintf("fake report bucket: %q and %q share revision %d (or it is zero)", k, other, rev))
		}
		seen[rev] = k
		out = append(out, reportKey{key: k, revision: rev})
	}
	return out, nil
}
func (f fakeConsoleReader) Report(_ context.Context, bucket, key string) (*ScheduledReport, error) {
	if f.readErr != nil && key == f.readErrKey {
		return nil, f.readErr
	}
	return f.reports[bucket][key], nil
}
func (f fakeConsoleReader) ExplicitTier(p TaskRequester) string {
	return f.tiers[p]
}

func (f fakeConsoleReader) Sessions(context.Context) ([]*SessionRecord, error) {
	var out []*SessionRecord
	for _, r := range f.recs {
		out = append(out, r)
	}
	return out, nil
}
func (f fakeConsoleReader) Get(_ context.Context, key string) (*SessionRecord, error) {
	return f.recs[key], nil
}
func (f fakeConsoleReader) Probe(_ context.Context, _ string, id string) (ConversationState, error) {
	return f.states[id], nil
}

func crAsk(t *testing.T, ask lib.ConsoleReadAsk) []byte {
	t.Helper()
	b, _ := json.Marshal(ask)
	return b
}

func TestTheConsoleReadsOnlyTheAskersOwnConversations(t *testing.T) {
	keys := newCRKeys(t)
	now := time.Now().UTC()
	reader := fakeConsoleReader{
		recs: map[string]*SessionRecord{
			"console:" + crTokenA: {Key: "console:" + crTokenA, Owner: crPerson("alice"), LastActivity: now,
				Tasks: []TaskRef{
					{ID: "t1", Addressee: "platform", Request: "how many pods?"},
					{ID: "t-old", Addressee: "platform", Request: "old", StartedAt: now.Add(-100 * time.Hour)},
					// A delegating turn: root, its child, the wake that answers.
					{ID: "t2", Addressee: "platform", Request: "check the cluster", Children: []string{"c2"}},
					{ID: "c2", Addressee: "cluster", Role: taskRoleChild, ParentTaskID: "t2"},
					{ID: "w2", Addressee: "platform", Role: taskRoleWake, ParentTaskID: "c2"},
				}},
			"console:" + crTokenB:              {Key: "console:" + crTokenB, Owner: crPerson("bob"), LastActivity: now},
			"console:" + "aaaa" + crTokenA[4:]: {Key: "console:aaaa" + crTokenA[4:], LastActivity: now}, // unowned
			"slack:C1/1":                       {Key: "slack:C1/1", Owner: crPerson("alice")},           // not a console key
		},
		states: map[string]ConversationState{
			"t1": {ExecutorState: lib.StateCompleted, Final: true, Result: "42", Reason: "reason: done"},
			"t2": {ExecutorState: lib.StateCompleted, Final: true, Result: "all 3 nodes Ready"},
		},
	}
	alice := keys.token(t, "alice", nil)

	ans := consoleRead(context.Background(), keys.v, crPS, reader, lib.ConsoleReadConversations, crAsk(t, lib.ConsoleReadAsk{Token: alice}))
	if ans.Code != "" || len(ans.Conversations) != 1 || ans.Conversations[0].Key != "console:"+crTokenA {
		t.Fatalf("alice's list = %+v, want her one console conversation alone", ans)
	}
	ans = consoleRead(context.Background(), keys.v, crPS, reader, lib.ConsoleReadTranscript, crAsk(t, lib.ConsoleReadAsk{Token: alice, Conversation: "console:" + crTokenA}))
	if ans.Code != "" || len(ans.Transcript) != 3 {
		t.Fatalf("alice's transcript = %+v, want her three turns and not the child or the wake", ans)
	}
	if e := ans.Transcript[0]; e.Ask != "how many pods?" || e.Answer != "42" {
		t.Errorf("turn 1 = %+v, want the result artifact's text and not the reason", e)
	}
	if !ans.Transcript[1].Expired {
		t.Errorf("turn 2 = %+v, want expired", ans.Transcript[1])
	}
	if e := ans.Transcript[2]; e.TaskID != "t2" || e.Ask != "check the cluster" || e.Answer != "all 3 nodes Ready" {
		t.Errorf("the delegating turn = %+v, want the chain's last answer (the wake's)", e)
	}
	ans = consoleRead(context.Background(), keys.v, crPS, reader, lib.ConsoleReadConversation, crAsk(t, lib.ConsoleReadAsk{Token: alice, Conversation: "console:" + crTokenA}))
	if ans.Conversation == nil || ans.Conversation.Turns != 3 {
		t.Errorf("alice's conversation = %+v, want 3 turns", ans.Conversation)
	}
	for name, conv := range map[string]string{"bob's": "console:" + crTokenB, "unowned": "console:aaaa" + crTokenA[4:]} {
		for _, op := range []string{lib.ConsoleReadConversation, lib.ConsoleReadTranscript} {
			ans = consoleRead(context.Background(), keys.v, crPS, reader, op, crAsk(t, lib.ConsoleReadAsk{Token: alice, Conversation: conv}))
			if ans.Code != lib.ConsoleReadNotFound || ans.Transcript != nil || ans.Conversation != nil {
				t.Errorf("alice reading %s conversation (%s) = %+v, want not-found and nothing else", name, op, ans)
			}
		}
	}
}

func TestTheConsoleReadRefusesWithoutAGoodToken(t *testing.T) {
	keys := newCRKeys(t)
	other := newCRKeys(t) // a key the gateway does not hold
	reader := fakeConsoleReader{recs: map[string]*SessionRecord{"console:" + crTokenA: {Key: "console:" + crTokenA, Owner: crPerson("alice")}}}
	for name, tc := range map[string]struct {
		v    *identitytoken.Verifier
		tok  string
		want lib.ConsoleReadCode
	}{
		"no setting":     {nil, keys.token(t, "alice", nil), lib.ConsoleReadRefused},
		"forged":         {keys.v, other.token(t, "alice", nil), lib.ConsoleReadRefused},
		"expired":        {keys.v, keys.token(t, "alice", map[string]any{"exp": time.Now().Add(-time.Hour).Unix()}), lib.ConsoleReadRefused},
		"wrong audience": {keys.v, keys.token(t, "alice", map[string]any{"aud": "kube-agents-console"}), lib.ConsoleReadRefused},
		"lives too long": {keys.v, keys.token(t, "alice", map[string]any{"exp": time.Now().Add(3 * time.Hour).Unix()}), lib.ConsoleReadRefused},
		"no token":       {keys.v, "", lib.ConsoleReadRefused},
	} {
		ans := consoleRead(context.Background(), tc.v, crPS, reader, lib.ConsoleReadConversations, crAsk(t, lib.ConsoleReadAsk{Token: tc.tok}))
		if ans.Code != tc.want || ans.Conversations != nil {
			t.Errorf("%s: answer %+v, want code %q and no conversations", name, ans, tc.want)
		}
	}
	ans := consoleRead(context.Background(), keys.v, crPS, reader, lib.ConsoleReadConversations, []byte(`{"token":"x","extra":1}`))
	if ans.Code != lib.ConsoleReadMalformed {
		t.Errorf("an ask with an unknown field: %+v, want malformed", ans)
	}
	ans = consoleRead(context.Background(), keys.v, crPS, reader, lib.ConsoleReadConversations, []byte(`{"token":"x"} {"token":"y"}`))
	if ans.Code != lib.ConsoleReadMalformed {
		t.Errorf("an ask with bytes after its object: %+v, want malformed", ans)
	}
}

func TestAConsoleConversationIsOwnedByItsFirstVerifiedTurnAlone(t *testing.T) {
	g := &Gateway{ps: crPS, log: slog.Default()}
	verified := func(sub string) InboundMessage {
		return InboundMessage{Backend: consoleBackend, ConsolePerson: consolePersonID(crIssuer, sub), AuthorID: consolePersonPrefix + consolePersonID(crIssuer, sub)}
	}
	shared := InboundMessage{Backend: consoleBackend, AuthorID: consoleAuthor}

	// A frame with no verified login never sets an owner.
	rec := &SessionRecord{Key: "console:" + crTokenA}
	if _, ok := g.consoleOwnerCheck(rec, shared); !ok || rec.Owner != nil {
		t.Fatalf("an unverified first turn: ok=%v owner=%v, want taken and no owner", ok, rec.Owner)
	}
	// A verified first turn owns it.
	rec = &SessionRecord{Key: "console:" + crTokenA}
	if _, ok := g.consoleOwnerCheck(rec, verified("alice")); !ok || rec.Owner == nil || *rec.Owner != *crPerson("alice") {
		t.Fatalf("alice's first turn: ok=%v owner=%v", ok, rec.Owner)
	}
	// Then only alice's turns are taken; bob's and an unverified frame are refused.
	if _, ok := g.consoleOwnerCheck(rec, verified("alice")); !ok {
		t.Error("alice's second turn was refused")
	}
	for name, msg := range map[string]InboundMessage{"bob": verified("bob"), "unverified": shared} {
		if notice, ok := g.consoleOwnerCheck(rec, msg); ok || notice != consoleOwnerNotice || *rec.Owner != *crPerson("alice") {
			t.Errorf("%s on alice's conversation: ok=%v notice=%q owner=%v, want refused and alice still the owner", name, ok, notice, rec.Owner)
		}
	}
	// A conversation that already has turns isn't claimed by a later verified one.
	rec = &SessionRecord{Key: "console:" + crTokenB, Tasks: []TaskRef{{ID: "t0"}}}
	if _, ok := g.consoleOwnerCheck(rec, verified("alice")); !ok || rec.Owner != nil {
		t.Errorf("a verified turn on an unowned conversation with history: ok=%v owner=%v, want taken and still unowned", ok, rec.Owner)
	}
}

func TestTheConsoleAdapterAttributesAFrameOnlyToAVerifiedToken(t *testing.T) {
	keys := newCRKeys(t)
	other := newCRKeys(t)
	frame := func(tok string) *nats.Msg {
		b, _ := json.Marshal(ConsoleInFrame{MessageID: "m1", Text: "hi", Token: tok})
		return &nats.Msg{Subject: "chat.console." + crTokenA + ".in", Data: b}
	}
	var logs bytes.Buffer
	a := &ConsoleAdapter{log: slog.New(slog.NewTextHandler(&logs, nil))}
	// No verifier: the token is ignored and the turn is the shared principal's.
	msg, _, ok := a.inbound(frame(keys.token(t, "alice", nil)))
	if !ok || msg.ConsolePerson != "" || msg.AuthorID != consoleAuthor {
		t.Fatalf("no verifier: ok=%v person=%q author=%q", ok, msg.ConsolePerson, msg.AuthorID)
	}
	a.SetIdentityVerifier(keys.v)
	msg, _, ok = a.inbound(frame(keys.token(t, "alice", nil)))
	if !ok || msg.ConsolePerson != consolePersonID(crIssuer, "alice") || msg.AuthorID != consolePersonPrefix+consolePersonID(crIssuer, "alice") {
		t.Fatalf("a good token: ok=%v person=%q author=%q", ok, msg.ConsolePerson, msg.AuthorID)
	}
	msg, notice, ok := a.inbound(frame(other.token(t, "alice", nil)))
	if ok || msg.ConsolePerson != "" || notice == "" || msg.Conversation != "console:"+crTokenA {
		t.Fatalf("a forged token: ok=%v person=%q notice=%q conversation=%q, want dropped with a notice to its conversation", ok, msg.ConsolePerson, notice, msg.Conversation)
	}
	if bytes.Contains(logs.Bytes(), []byte(other.token(t, "alice", nil)[:20])) {
		t.Error("the refused token reached the log")
	}
	msg, _, ok = a.inbound(frame(""))
	if !ok || msg.ConsolePerson != "" || msg.AuthorID != consoleAuthor {
		t.Fatalf("no token with a verifier: ok=%v person=%q author=%q, want the shared principal", ok, msg.ConsolePerson, msg.AuthorID)
	}
}

// Through the real turn path (handleInbound, verifySender, routeTurn): a
// verified console turn reaches the router and owns its conversation, and
// another person's turn on it is refused with the notice and starts nothing.
func TestAVerifiedConsoleTurnOwnsItsConversationThroughTheTurnPath(t *testing.T) {
	t.Parallel()
	r := startRig(t)
	ctx := context.Background()
	conv := "console:" + crTokenA
	turn := func(sub, id string) InboundMessage {
		return InboundMessage{Conversation: conv, Backend: consoleBackend, Kind: "dm",
			AuthorID: consolePersonPrefix + consolePersonID(crIssuer, sub), ConsolePerson: consolePersonID(crIssuer, sub), MessageID: id, Text: "hello from " + sub}
	}
	r.adapter.inbox <- turn("alice", "m1")
	alice := TaskRequester{Backend: consoleBackend, Subject: requesterSubject(r.g.ps, consoleBackend, consolePersonPrefix+consolePersonID(crIssuer, "alice"))}
	waitFor(t, "alice owns the conversation", func() bool {
		rec, err := r.g.reg.Get(ctx, conv)
		return err == nil && rec != nil && rec.Owner != nil && *rec.Owner == alice && len(rec.Tasks) == 1
	})
	r.adapter.inbox <- turn("bob", "m2")
	waitFor(t, "bob is told the conversation isn't his", func() bool {
		r.adapter.mu.Lock()
		defer r.adapter.mu.Unlock()
		for _, p := range r.adapter.posts {
			if p.Conversation == conv && p.Text == consoleOwnerNotice {
				return true
			}
		}
		return false
	})
	// The refusal stops the turn: nothing of bob's reaches the bus, not as a
	// new task and not steered into alice's running one. Bounded: the turn
	// would carry on in the same routeTurn call that posted the notice.
	deadline := time.Now().Add(2 * time.Second)
	for time.Now().Before(deadline) {
		for _, e := range streamEnvelopes(t, r.url, "a2a.tasks.>") {
			if raw, _ := json.Marshal(e.env); bytes.Contains(raw, []byte("hello from bob")) {
				t.Fatalf("bob's refused turn reached the bus on %s", e.subject)
			}
		}
		time.Sleep(200 * time.Millisecond)
	}
	rec, err := r.g.reg.Get(ctx, conv)
	if err != nil || rec == nil || *rec.Owner != alice || len(rec.Tasks) != 1 {
		t.Fatalf("after bob's turn: owner %v, tasks %d (err %v); want alice and one task", rec.Owner, len(rec.Tasks), err)
	}
}

// The read route answers only on a2a.console.reply.>: an ask naming any other
// reply subject, one the gateway also publishes to among them, is dropped, so
// an asker can't point answers at another listener.
func TestAConsoleReadAskNamingAnotherReplySubjectIsDropped(t *testing.T) {
	for _, reply := range []string{"chat.console.abc.out", "_INBOX.web-console.x", "a2a.console.reply.", "a2a.console.reply.*", "a2a.console.reply.>", "a2a.console.read.x", ""} {
		if lib.ValidConsoleReadReplySubject(reply) {
			t.Errorf("reply subject %q accepted", reply)
		}
	}
	for _, reply := range []string{"a2a.console.reply.r1", "a2a.console.reply.abc.def"} {
		if !lib.ValidConsoleReadReplySubject(reply) {
			t.Errorf("reply subject %q refused", reply)
		}
	}
	for subject, want := range map[string]bool{
		"a2a.console.read.conversations": true, "a2a.console.read.transcript": true,
		"a2a.console.read.other": false, "a2a.console.read.conversations.x": false, "a2a.console.reply.r1": false,
	} {
		if _, err := lib.ParseConsoleReadSubject(subject); (err == nil) != want {
			t.Errorf("ParseConsoleReadSubject(%q) err=%v, want ok=%v", subject, err, want)
		}
	}
}

// A console conversation's owner survives "/new" on either route (#9208): the
// record startFresh deletes comes back with the owner, so the next verified
// turn on the key, by anyone, can't take it.
func TestAConsoleOwnerSurvivesANewConversationOnEitherRoute(t *testing.T) {
	t.Parallel()
	for _, route := range []string{RouteSession, "platform"} {
		r, _ := startRigWithSpawnerRoute(t, route)
		ctx := context.Background()
		key := "console:" + crTokenA
		owner := crPerson("alice")
		old := &SessionRecord{Key: key, Kind: "dm", Owner: owner, Tasks: []TaskRef{{ID: "t1"}}}
		g := r.g
		g.keepOptIn(ctx, old)
		rec, err := g.reg.Get(ctx, key)
		if err != nil || rec == nil || rec.Owner == nil || *rec.Owner != *owner || len(rec.Tasks) != 0 {
			t.Fatalf("route %s: after /new the record is %+v (err %v), want alice still the owner and no turns", route, rec, err)
		}
		if route == RouteSession && !rec.SessionRouted {
			t.Errorf("route %s: the kept record isn't on the session route, which the next mint would give it", route)
		}
	}
}

// The transcript entry is the turn as the status read settles it, so the
// three cases that read differs from a raw fold on come out the same:
// a chain still running, a refused hand-off, and a turn with no events yet.
func TestATranscriptEntryIsTheSettledTurn(t *testing.T) {
	now := time.Now()
	ref := TaskRef{ID: "t1", Request: "do a thing", StartedAt: now.Add(-time.Minute)}
	for name, tc := range map[string]struct {
		st            ConversationState
		ref           TaskRef
		state, answer string
		expired       bool
	}{
		"a chain still running (a child's result is not the answer)": {ConversationState{ExecutorState: lib.StateWorking, Result: "child's internal result"}, ref, "working", "", false},
		"a refused hand-off":                                {ConversationState{ExecutorState: lib.StateFailed, Final: true, Reason: "reason: delegation-refused - no"}, ref, "failed", "", false},
		"no events yet, the active turn":                    {ConversationState{Active: true}, ref, "submitted", "", false},
		"no events, released as never started":              {ConversationState{}, ref, "failed", "", false},
		"stopped by the gateway, executor completed anyway": {ConversationState{ExecutorState: lib.StateCompleted, Final: true, Result: "muted answer", Canceled: true}, ref, "canceled", "", false},
		"stopped by the gateway, executor never ended":      {ConversationState{ExecutorState: lib.StateWorking, Detached: true}, ref, "canceled", "", false},
		"no events, past TASKS' retention":                  {ConversationState{}, TaskRef{ID: "t0", StartedAt: now.Add(-100 * time.Hour)}, "", "", true},
		"completed":                                         {ConversationState{ExecutorState: lib.StateCompleted, Final: true, Result: "42", Reason: "reason: done"}, ref, "completed", "42", false},
	} {
		e := consoleTranscriptEntry(tc.ref, tc.st, now)
		if e.State != tc.state || e.Answer != tc.answer || e.Expired != tc.expired {
			t.Errorf("%s: entry %+v, want state %q answer %q expired %v", name, e, tc.state, tc.answer, tc.expired)
		}
	}
}

// Through the real status read: a turn whose delegation is refused reads, on
// the transcript's own path (its reader's Probe and the entry built from it),
// as failed with no answer, not as the hand-off line its own task completed
// with.
func TestTheTranscriptReadsARefusedHandOffAsTheStatusReadDoes(t *testing.T) {
	t.Parallel()
	r, spawn, obs := startObservedRig(t, func(c *Config) { armInjectMap(t, c) })
	conv := injectKeyPrefix + "case-transcript-refused"
	exec, origin, _ := sessionTurnVia(t, r, spawn, conv, injectBackend, "do a thing")
	putRecord(t, r, conv, func(rec *SessionRecord) {
		for i := range rec.Tasks {
			if rec.Tasks[i].ID == origin.TaskID {
				rec.Tasks[i].Depth = r.g.cfg.DelegationDepthMax
			}
		}
	})
	if err := exec.PublishArtifact(context.Background(), delegateArtifact(t, "platform", "x")); err != nil {
		t.Fatal(err)
	}
	completeTask(t, exec, "delegated to platform")
	waitFor(t, "the turn's terminal", func() bool { _, ok := obs.terminalFor(origin.TaskID); return ok })
	waitFor(t, "the turn released", func() bool {
		rec, _ := r.g.reg.Get(context.Background(), conv)
		return rec.ActiveTask == nil
	})
	rec, err := r.g.reg.Get(context.Background(), conv)
	if err != nil {
		t.Fatal(err)
	}
	ref, ok := rec.TaskRefFor(origin.TaskID)
	if !ok {
		t.Fatal("the record lost the turn")
	}
	st, err := gatewayConsoleReader{r.g, gatewayReportSource{r.g}}.Probe(context.Background(), conv, origin.TaskID)
	if err != nil {
		t.Fatal(err)
	}
	if e := consoleTranscriptEntry(ref, st, time.Now()); e.State != string(lib.StateFailed) || e.Answer != "" {
		t.Fatalf("the refused hand-off reads %+v, want failed with no answer", e)
	}
}

// While a console conversation's opening turn waits at the session cap, a
// later message doesn't claim it: only the waiting turn's own retry does.
func TestALaterMessageDoesNotClaimAConversationWhoseOpeningTurnWaitsAtTheCap(t *testing.T) {
	key := "console:" + crTokenA
	g := &Gateway{ps: crPS, log: slog.Default()}
	g.capQueue = []*capWaiter{{key: key}}
	verified := func(sub string, retry uint64) InboundMessage {
		return InboundMessage{Backend: consoleBackend, ConsolePerson: consolePersonID(crIssuer, sub), AuthorID: consolePersonPrefix + consolePersonID(crIssuer, sub), capRetry: retry}
	}
	rec := &SessionRecord{Key: key}
	if _, ok := g.consoleOwnerCheck(rec, verified("bob", 0)); !ok || rec.Owner != nil {
		t.Fatalf("bob's message while alice's turn waits: ok=%v owner=%v, want taken and no owner", ok, rec.Owner)
	}
	if _, ok := g.consoleOwnerCheck(rec, verified("alice", 1)); !ok || rec.Owner == nil || *rec.Owner != *crPerson("alice") {
		t.Fatalf("alice's waiting turn's retry: ok=%v owner=%v, want alice", ok, rec.Owner)
	}
}

// startConsoleReads answers only an ask whose reply subject is in
// a2a.console.reply.>: one naming another subject the gateway publishes to
// gets nothing, while a good one is answered (here refused, with no token
// setting).
func TestTheConsoleReadRouteAnswersOnlyTheReplyNamespace(t *testing.T) {
	t.Parallel()
	r := startRigWith(t, func(c *Config) { c.ConsoleRead = true })
	nc, err := connectTest(r.url)
	if err != nil {
		t.Fatal(err)
	}
	defer nc.Close()
	bad, err := nc.SubscribeSync("chat.console." + crTokenA + ".out")
	if err != nil {
		t.Fatal(err)
	}
	good, err := nc.SubscribeSync("a2a.console.reply.r1")
	if err != nil {
		t.Fatal(err)
	}
	ask := []byte(`{"token":"x"}`)
	waitFor(t, "the route answers a good ask", func() bool {
		if err := nc.PublishRequest("a2a.console.read.conversations", "a2a.console.reply.r1", ask); err != nil {
			t.Fatal(err)
		}
		m, err := good.NextMsg(500 * time.Millisecond)
		return err == nil && bytes.Contains(m.Data, []byte(`"code":"refused"`))
	})
	if err := nc.PublishRequest("a2a.console.read.conversations", "chat.console."+crTokenA+".out", ask); err != nil {
		t.Fatal(err)
	}
	if m, err := bad.NextMsg(time.Second); err == nil {
		t.Fatalf("an ask naming chat.console.*.out was answered there: %s", m.Data)
	}
}

// untouchedReader fails any read: a ping must never reach the reader.
type untouchedReader struct{ consoleReader }

// A ping is answered with an empty answer, with or without a login check
// configured and whatever its body says, and reads nothing (#9348). The
// answer is exactly {}: no version, build or identity.
func TestTheConsolePingAnswersEmptyAndReadsNothing(t *testing.T) {
	keys := newCRKeys(t)
	for name, identity := range map[string]*identitytoken.Verifier{"no login check": nil, "login check": keys.v} {
		for _, body := range [][]byte{nil, []byte(`not json`), crAsk(t, lib.ConsoleReadAsk{Token: "x"})} {
			ans := consoleRead(context.Background(), identity, nil, untouchedReader{}, lib.ConsoleReadPing, body)
			got, err := json.Marshal(ans)
			if err != nil {
				t.Fatal(err)
			}
			if string(got) != "{}" {
				t.Fatalf("%s, body %q: ping answered %s, want exactly {}", name, body, got)
			}
		}
	}
}

// With the route on and no login check (an install whose console has no
// login token: a port-forward), the route still runs: it answers a ping
// with {} and refuses every op that needs a login (#9348).
func TestTheConsoleRouteWithNoLoginCheckAnswersPingAndRefusesEveryTokenOp(t *testing.T) {
	t.Parallel()
	r := startRigWith(t, func(c *Config) { c.ConsoleRead = true })
	nc, err := connectTest(r.url)
	if err != nil {
		t.Fatal(err)
	}
	defer nc.Close()
	reply, err := nc.SubscribeSync("a2a.console.reply.p1")
	if err != nil {
		t.Fatal(err)
	}
	ask := func(op string, body []byte) []byte {
		if err := nc.PublishRequest(lib.ConsoleReadPrefix+op, "a2a.console.reply.p1", body); err != nil {
			t.Fatal(err)
		}
		m, err := reply.NextMsg(500 * time.Millisecond)
		if err != nil {
			return nil
		}
		return m.Data
	}
	var got []byte
	waitFor(t, "the route answers a ping", func() bool {
		got = ask(lib.ConsoleReadPing, nil)
		return got != nil
	})
	if string(got) != "{}" {
		t.Fatalf("ping answered %s, want exactly {}", got)
	}
	for _, op := range lib.ConsoleReadOps {
		if op == lib.ConsoleReadPing {
			continue
		}
		body := crAsk(t, lib.ConsoleReadAsk{Token: "x", Conversation: "console:" + crTokenA})
		var ans lib.ConsoleReadAnswer
		data := ask(op, body)
		if err := json.Unmarshal(data, &ans); err != nil || ans.Code != lib.ConsoleReadRefused {
			t.Fatalf("op %s with no login check answered %s, want refused", op, data)
		}
	}
}

// The scope read takes any verified login, the read floor (#9348), and only
// a verified one: a refused token never reaches the read, and a read that
// fails answers unavailable.
func TestTheConsoleScopeReadTakesAnyVerifiedLoginAndNothingLess(t *testing.T) {
	keys := newCRKeys(t)
	other := newCRKeys(t)
	want := lib.ConsoleScope{Present: true, Projects: []lib.ConsoleScopeProject{{ID: "p1", Via: []string{"explicit"}}}, Clusters: []lib.ScopeCluster{}}
	for name, tc := range map[string]struct {
		v   *identitytoken.Verifier
		tok string
	}{
		"no login check": {nil, keys.token(t, "alice", nil)},
		"forged":         {keys.v, other.token(t, "alice", nil)},
		"expired":        {keys.v, keys.token(t, "alice", map[string]any{"exp": time.Now().Add(-time.Hour).Unix()})},
		"no token":       {keys.v, ""},
	} {
		ans := consoleRead(context.Background(), tc.v, crPS, untouchedReader{}, lib.ConsoleReadScope, crAsk(t, lib.ConsoleReadAsk{Token: tc.tok}))
		if ans.Code != lib.ConsoleReadRefused || ans.Scope != nil {
			t.Errorf("%s: answer %+v, want refused and no scope", name, ans)
		}
	}
	// Any verified person, including one no tier lists.
	for _, who := range []string{"alice", "someone-unlisted"} {
		ans := consoleRead(context.Background(), keys.v, crPS, fakeConsoleReader{scope: want}, lib.ConsoleReadScope, crAsk(t, lib.ConsoleReadAsk{Token: keys.token(t, who, nil)}))
		if ans.Code != "" || ans.Scope == nil || ans.Scope.Projects[0].ID != "p1" {
			t.Fatalf("%s: answer %+v, want the scope", who, ans)
		}
	}
	ans := consoleRead(context.Background(), keys.v, crPS, fakeConsoleReader{scopeErr: errors.New("boom")}, lib.ConsoleReadScope, crAsk(t, lib.ConsoleReadAsk{Token: keys.token(t, "alice", nil)}))
	if ans.Code != lib.ConsoleReadUnavailable || ans.Scope != nil {
		t.Fatalf("a failed scope read: %+v, want unavailable", ans)
	}
}

// A ping is answered even with every read slot taken, and takes none; any
// other ask past the bound is answered unavailable without running (#9348).
func TestAConsolePingIsAnsweredWithEveryReadSlotTaken(t *testing.T) {
	var inFlight atomic.Int32
	inFlight.Store(consoleReadInFlight)
	var got []lib.ConsoleReadAnswer
	respond := func(a lib.ConsoleReadAnswer) { got = append(got, a) }
	ran := false
	run := func() lib.ConsoleReadAnswer { ran = true; return lib.ConsoleReadAnswer{} }
	dispatchConsoleRead(lib.ConsoleReadPing, &inFlight, respond, run)
	if len(got) != 1 || got[0].Code != "" || ran || inFlight.Load() != consoleReadInFlight {
		t.Fatalf("ping with the slots full: answers %+v, ran %v, in flight %d", got, ran, inFlight.Load())
	}
	dispatchConsoleRead(lib.ConsoleReadConversations, &inFlight, respond, run)
	if len(got) != 2 || got[1].Code != lib.ConsoleReadUnavailable || ran || inFlight.Load() != consoleReadInFlight {
		t.Fatalf("a read with the slots full: answers %+v, ran %v, in flight %d", got, ran, inFlight.Load())
	}
}
