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
	"fmt"
	"log/slog"
	"maps"
	"math/big"
	"slices"
	"strings"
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
	// titles turns channel titles on (Gateway.channelTitles).
	titles bool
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

func (f fakeConsoleReader) channelTitles() bool { return f.titles }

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

// FreezeDirectChats serves the live aggregate: the fake stores nothing.
func (f fakeConsoleReader) FreezeDirectChats(_ context.Context, _ string, _ time.Time, live frozenDirectChats) (frozenDirectChats, error) {
	return live, nil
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
		"a2a.console.read.conversations": true, "a2a.console.read.transcript": true, "a2a.console.read.chats": true,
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
	st, err := gatewayConsoleReader{r.g, gatewayReportSource{r.g}, kvDirectChatsFreezer{r.g.reg, r.g.log}}.Probe(context.Background(), conv, origin.TaskID)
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

// The chats op (#10221): any checked login lists the install's chat
// conversations, newest first, a channel by an opaque stable id with an open
// channel's title, direct conversations as one row per backend, and can open
// none of them.
func TestTheChatsOpListsChatConversationsAsMetadataAlone(t *testing.T) {
	keys := newCRKeys(t)
	now := time.Now().UTC()
	at := func(minutes int) time.Time { return now.Add(-time.Duration(minutes) * time.Minute) }
	recs := chatsFixture(at)
	reader := fakeConsoleReader{recs: recs, titles: true}
	alice := keys.token(t, "alice", nil)

	ans := consoleRead(context.Background(), keys.v, crPS, reader, lib.ConsoleReadChats, crAsk(t, lib.ConsoleReadAsk{Token: alice}))
	if ans.Code != "" || ans.More {
		t.Fatalf("alice's chats = %+v, want a full page", ans)
	}
	checkChatsPage(t, ans, recs, now, false, true)
	raw, _ := json.Marshal(ans)
	for _, leak := range []string{"SECRET", "C0", "thread9", "19:chan", "payroll", "salary", "gossip", "teams group chat", "private plans", "teams ask", "secret detail", "legacy", "hmac:", crTokenA, "nightly", "run-1", "ctx-1", `"turns"`, `"key"`} {
		if strings.Contains(string(raw), leak) {
			t.Errorf("the chats answer holds %q: %s", leak, raw)
		}
	}
	// The same for every reader.
	bob := keys.token(t, "bob", nil)
	again := consoleRead(context.Background(), keys.v, crPS, reader, lib.ConsoleReadChats, crAsk(t, lib.ConsoleReadAsk{Token: bob}))
	if len(again.Chats) != len(ans.Chats) || again.Chats[0].ID != ans.Chats[0].ID {
		t.Errorf("bob's chats = %+v, want alice's list with the same ids", again.Chats)
	}
	// Every switch position: private channels' titles show with theirs on,
	// a DM's or group DM's never; direct conversations get rows of their own
	// with the aggregate switch off.
	all := slices.Collect(maps.Values(recs))
	for _, sw := range [][2]bool{{true, true}, {false, false}, {true, false}} {
		checkChatsPage(t, consoleChatsAt(crPS, all, 0, now, true, sw[0], sw[1]), recs, now, sw[0], sw[1])
	}

	// limit and more.
	ans = consoleRead(context.Background(), keys.v, crPS, reader, lib.ConsoleReadChats, crAsk(t, lib.ConsoleReadAsk{Token: alice, Limit: 2}))
	if len(ans.Chats) != 2 || !ans.More || ans.Chats[0].Backend != "slack" || ans.Chats[1].Backend != "gchat" {
		t.Errorf("a page of 2 = %+v, want the two newest and more", ans)
	}
	ans = consoleRead(context.Background(), keys.v, crPS, reader, lib.ConsoleReadChats, crAsk(t, lib.ConsoleReadAsk{Token: alice, Limit: chatsFixtureAggregateRows}))
	if len(ans.Chats) != chatsFixtureAggregateRows || ans.More {
		t.Errorf("a page exactly as long as the list = %d rows, more=%v, want all and no more", len(ans.Chats), ans.More)
	}

	// The rows can't be opened: conversation and transcript still refuse a
	// chat key, its owner's ask included.
	for _, who := range []string{alice, bob} {
		for _, op := range []string{lib.ConsoleReadConversation, lib.ConsoleReadTranscript} {
			for _, conv := range []string{"slack:C0SECRET/1700000000.000100", consoleChatID(crPS, "slack:C0SECRET/1700000000.000100")} {
				ans = consoleRead(context.Background(), keys.v, crPS, reader, op, crAsk(t, lib.ConsoleReadAsk{Token: who, Conversation: conv}))
				if ans.Code == "" || ans.Conversation != nil || ans.Transcript != nil {
					t.Errorf("%s on %q = %+v, want a refusal and nothing else", op, conv, ans)
				}
			}
		}
	}
}

func TestTheChatsOpRefusesWithoutAGoodToken(t *testing.T) {
	keys := newCRKeys(t)
	other := newCRKeys(t)
	reader := fakeConsoleReader{titles: true, recs: map[string]*SessionRecord{
		"slack:C1/1": {Key: "slack:C1/1", Kind: "group", Channel: true, Open: true, Title: "a title", LastActivity: time.Now()},
	}}
	for name, tc := range map[string]struct {
		v   *identitytoken.Verifier
		tok string
	}{
		"no identity verifier": {nil, keys.token(t, "alice", nil)},
		"forged":               {keys.v, other.token(t, "alice", nil)},
		"no token":             {keys.v, ""},
	} {
		ans := consoleRead(context.Background(), tc.v, crPS, reader, lib.ConsoleReadChats, crAsk(t, lib.ConsoleReadAsk{Token: tc.tok}))
		if ans.Code != lib.ConsoleReadRefused || ans.Chats != nil {
			t.Errorf("%s: %+v, want refused and no chats", name, ans)
		}
	}
}

// chatsFixtureAggregateRows is how many rows chatsFixture's records make by
// default: five channel conversations and one direct row for each of
// three backends.
const chatsFixtureAggregateRows = 8

// chatsFixture is an install's records for the chats tests, at the times at
// gives.
func chatsFixture(at func(int) time.Time) map[string]*SessionRecord {
	return map[string]*SessionRecord{
		"slack:C0SECRET/1700000000.000100": {Key: "slack:C0SECRET/1700000000.000100", Kind: "group", Channel: true, Open: true, OpenAt: at(1), Title: "why is checkout failing?", LastActivity: at(1),
			Owner: crPerson("bob"), Roster: []string{"hmac:roster"}, Tasks: []TaskRef{{ID: "t1", Request: "why is checkout failing? secret detail", Requester: crPerson("bob")}}},
		"gchat:space/SPACESECRET/threads/T1": {Key: "gchat:space/SPACESECRET/threads/T1", Kind: "group", Channel: true, Open: true, OpenAt: at(2), Title: "restart the canary", LastActivity: at(2)},
		// A DM whose record somehow holds a title: still listed without one.
		// Direct conversations are an hour back and more, so the aggregate,
		// which counts only those active before the current hour, has them.
		"slack:DSECRET/1700000000.000200": {Key: "slack:DSECRET/1700000000.000200", Kind: "dm", Channel: true, Open: true, Title: "my payroll question", LastActivity: at(63)},
		"discord:g1/thread9":              {Key: "discord:g1/thread9", Kind: "group", Channel: true, LastActivity: at(4)},
		// A Teams channel and a private Slack channel titled while private
		// channels were.
		"teams:19:chan/1":                     {Key: "teams:19:chan/1", Kind: "group", Channel: true, Title: "teams ask", LastActivity: at(5)},
		"slack:GPRIVSECRET/1700000000.000400": {Key: "slack:GPRIVSECRET/1700000000.000400", Kind: "group", Channel: true, Title: "private plans", LastActivity: at(9)},
		// Group DMs (Kind group, placed as group DMs) whose records somehow
		// hold a title: listed without one too.
		"slack:GMPIMSECRET/1700000000.000300": {Key: "slack:GMPIMSECRET/1700000000.000300", Kind: "group", GroupDM: true, Open: true, Title: "mpim salary talk", LastActivity: at(66)},
		"gchat:space/GROUPCHATSECRET":         {Key: "gchat:space/GROUPCHATSECRET", Kind: "group", GroupDM: true, Title: "group chat gossip", LastActivity: at(127)},
		"teams:19:gcsecret@thread.v2":         {Key: "teams:19:gcsecret@thread.v2", Kind: "group", GroupDM: true, Title: "teams group chat", LastActivity: at(68)},
		// Conversations no turn placed (Kind group, no mark: a record from
		// before the marks, a thread a shortcut couldn't place): in no row
		// and no count, titled or not.
		"slack:CLEGACYSECRET/1700000000.000500": {Key: "slack:CLEGACYSECRET/1700000000.000500", Kind: "group", Title: "legacy thread ask", LastActivity: at(64)},
		"gchat:space/ROOMSECRET/threads/T2":     {Key: "gchat:space/ROOMSECRET/threads/T2", Kind: "group", Open: true, OpenAt: at(65), Title: "legacy room ask", LastActivity: at(65)},
		// Not chat conversations: never listed.
		"console:" + crTokenA:         {Key: "console:" + crTokenA, Kind: "dm", Owner: crPerson("alice"), LastActivity: at(0)},
		"trigger:schedule/ns/nightly": {Key: "trigger:schedule/ns/nightly", Kind: "group", LastActivity: at(0)},
		"inject:run-1":                {Key: "inject:run-1", Kind: "dm", LastActivity: at(0)},
		"a2a:ctx-1":                   {Key: "a2a:ctx-1", Kind: "dm", LastActivity: at(0)},
	}
}

// chatsDirect are chatsFixture's direct conversations by backend.
var chatsDirect = map[string][]string{
	"slack": {"slack:DSECRET/1700000000.000200", "slack:GMPIMSECRET/1700000000.000300"},
	"gchat": {"gchat:space/GROUPCHATSECRET"},
	"teams": {"teams:19:gcsecret@thread.v2"},
}

// chatsUnplaced are chatsFixture's conversations no turn placed.
var chatsUnplaced = []string{"slack:CLEGACYSECRET/1700000000.000500", "gchat:space/ROOMSECRET/threads/T2"}

// checkChatsPage holds a full chats page of the chatsFixture records to what
// each row may say, at the switches' positions.
func checkChatsPage(t *testing.T, ans lib.ConsoleReadAnswer, recs map[string]*SessionRecord, now time.Time, privateChannels, aggregateDirect bool) {
	t.Helper()
	day := now.UTC().Format("2006-01-02")
	channels := map[string]struct{ backend, title string }{
		"slack:C0SECRET/1700000000.000100":    {"slack", "why is checkout failing?"},
		"gchat:space/SPACESECRET/threads/T1":  {"gchat", "restart the canary"},
		"discord:g1/thread9":                  {"discord", ""},
		"teams:19:chan/1":                     {"teams", ""},
		"slack:GPRIVSECRET/1700000000.000400": {"slack", ""},
	}
	if privateChannels {
		channels["teams:19:chan/1"] = struct{ backend, title string }{"teams", "teams ask"}
		channels["slack:GPRIVSECRET/1700000000.000400"] = struct{ backend, title string }{"slack", "private plans"}
	}
	rows := len(channels)
	if aggregateDirect {
		rows += len(chatsDirect)
	} else {
		for _, keys := range chatsDirect {
			rows += len(keys)
		}
	}
	if len(ans.Chats) != rows {
		t.Fatalf("chats (private %v, aggregate %v) = %+v, want %d rows", privateChannels, aggregateDirect, ans.Chats, rows)
	}
	byID := map[string]lib.ConsoleChat{}
	for i, c := range ans.Chats {
		if len(c.ID) != 32 || strings.Trim(c.ID, "0123456789abcdef") != "" {
			t.Errorf("row %d id %q, want 32 lowercase hex", i, c.ID)
		}
		if i > 0 && c.LastActivity.After(ans.Chats[i-1].LastActivity) {
			t.Errorf("row %d is newer than row %d", i, i-1)
		}
		byID[c.ID] = c
	}
	for key, w := range channels {
		c, ok := byID[consoleChatID(crPS, key)]
		if !ok {
			t.Errorf("%s: no row with its stable id", key)
			continue
		}
		if c.Backend != w.backend || c.Kind != recs[key].Kind || c.Title != w.title || !c.LastActivity.Equal(recs[key].LastActivity) || c.Count != 0 {
			t.Errorf("%s: row %+v, want %s %q at %v", key, c, w.backend, w.title, recs[key].LastActivity)
		}
	}
	for _, key := range chatsUnplaced {
		for _, id := range []string{consoleChatID(crPS, key), consoleChatID(crPS, key+":"+day)} {
			if _, listed := byID[id]; listed {
				t.Errorf("%s: an unplaced conversation has a row", key)
			}
		}
	}
	for backend, keys := range chatsDirect {
		if aggregateDirect {
			c, ok := byID[consoleChatHash(crPS, "console-chat-direct:"+backend)]
			var latest time.Time
			for _, key := range keys {
				if l := recs[key].LastActivity.UTC().Truncate(time.Hour); l.After(latest) {
					latest = l
				}
				for _, id := range []string{consoleChatID(crPS, key), consoleChatID(crPS, key+":"+day)} {
					if _, leaked := byID[id]; leaked {
						t.Errorf("%s: a row of its own in aggregate mode", key)
					}
				}
			}
			if !ok || c.Backend != backend || c.Kind != "dm" || c.Title != "" || c.Count != len(keys) || !c.LastActivity.Equal(latest) {
				t.Errorf("%s direct row = %+v (found %v), want dm, count %d, at %v", backend, c, ok, len(keys), latest)
			}
			continue
		}
		for _, key := range keys {
			c, ok := byID[consoleChatID(crPS, key+":"+day)]
			want := recs[key].LastActivity.UTC().Truncate(24 * time.Hour)
			if !ok || c.Backend != backend || c.Kind != recs[key].Kind || c.Title != "" || c.Count != 0 || !c.LastActivity.Equal(want) {
				t.Errorf("%s: row %+v (found %v), want untitled at %v", key, c, ok, want)
			}
		}
	}
}

// With the aggregate switch off, a direct conversation's row (a DM, a group
// DM) has an id that changes with the UTC date and a time to the day; a
// channel's id and time don't move.
func TestADirectChatRowsIDChangesDaily(t *testing.T) {
	day1 := time.Date(2026, 12, 18, 23, 59, 0, 0, time.UTC)
	day2 := day1.Add(2 * time.Minute)
	last := time.Date(2026, 12, 18, 13, 47, 31, 0, time.UTC)
	dm := &SessionRecord{Key: "slack:D1/1", Kind: "dm", LastActivity: last}
	gdm := &SessionRecord{Key: "slack:G1/1", Kind: "group", GroupDM: true, LastActivity: last}
	channel := &SessionRecord{Key: "slack:C1/1", Kind: "group", Channel: true, Open: true, Title: "t", LastActivity: last}
	private := &SessionRecord{Key: "slack:G2/1", Kind: "group", Channel: true, LastActivity: last}
	rowOf := func(now time.Time, rec *SessionRecord) lib.ConsoleChat {
		for _, c := range consoleChatsAt(crPS, []*SessionRecord{dm, gdm, channel, private}, 0, now, true, false, false).Chats {
			if c.ID == consoleChatRowID(crPS, rec, now) {
				return c
			}
		}
		t.Fatalf("no row for %s at %v", rec.Key, now)
		return lib.ConsoleChat{}
	}
	for _, rec := range []*SessionRecord{dm, gdm} {
		a, b := rowOf(day1, rec), rowOf(day2, rec)
		if a.ID == b.ID {
			t.Errorf("%s: the same id %s across a date change", rec.Key, a.ID)
		}
		if a.ID != rowOf(day1.Add(-time.Hour), rec).ID {
			t.Errorf("%s: the id changed within a day", rec.Key)
		}
		if a.ID == consoleChatID(crPS, rec.Key) {
			t.Errorf("%s: a direct row has the stable id", rec.Key)
		}
		if !a.LastActivity.Equal(time.Date(2026, 12, 18, 0, 0, 0, 0, time.UTC)) {
			t.Errorf("%s: last activity %v, want it cut to the day", rec.Key, a.LastActivity)
		}
	}
	for _, rec := range []*SessionRecord{channel, private} {
		a, b := rowOf(day1, rec), rowOf(day2, rec)
		if a.ID != b.ID || a.ID != consoleChatID(crPS, rec.Key) {
			t.Errorf("%s: id %s then %s, want the stable %s", rec.Key, a.ID, b.ID, consoleChatID(crPS, rec.Key))
		}
		if !a.LastActivity.Equal(last) {
			t.Errorf("%s: last activity %v, want it exact", rec.Key, a.LastActivity)
		}
	}
}

// directAggregate is the slack aggregate direct row among recs at now.
func directAggregate(recs []*SessionRecord, now time.Time) (lib.ConsoleChat, bool) {
	for _, c := range consoleChats(crPS, recs, 0, now, true).Chats {
		if c.ID == consoleChatHash(crPS, "console-chat-direct:slack") {
			return c, true
		}
	}
	return lib.ConsoleChat{}, false
}

// within is every time from..to a poller might ask at, to the second.
func within(from, to time.Time) []time.Time {
	out := []time.Time{from}
	for t := from.Truncate(time.Minute).Add(time.Minute); t.Before(to); t = t.Add(time.Minute) {
		out = append(out, t)
	}
	return append(out, to)
}

// The aggregate direct row is a snapshot at the start of the current UTC
// hour: a DM started at 14:37 moves neither its count nor its time until
// 15:00, so a poller learns of it nothing finer than the hour.
func TestANewDMChangesNoAggregateUntilTheHourTurns(t *testing.T) {
	day := func(h, m, s int) time.Time { return time.Date(2026, 12, 18, h, m, s, 0, time.UTC) }
	old := &SessionRecord{Key: "slack:D1/1", Kind: "dm", CreatedAt: day(8, 0, 0)}
	old.touch(day(13, 10, 0))
	recs := []*SessionRecord{old}
	check := func(now time.Time, count int, latest time.Time) {
		t.Helper()
		c, ok := directAggregate(recs, now)
		if !ok || c.Count != count || !c.LastActivity.Equal(latest) {
			t.Errorf("at %v: %+v (found %v), want count %d, latest %v", now.Format("15:04:05"), c, ok, count, latest.Format("15:04"))
		}
	}
	check(day(14, 36, 0), 1, day(13, 0, 0))
	// The new DM's record, as mintSession writes it, and its turns.
	fresh := &SessionRecord{Key: "slack:D2/1", Kind: "dm", LastActivity: day(14, 37, 12)}
	fresh.CreatedAt = fresh.LastActivity
	recs = append(recs, fresh)
	for _, now := range within(day(14, 37, 13), day(14, 59, 59)) {
		if now.Minute() == 50 {
			fresh.touch(now)
		}
		check(now, 1, day(13, 0, 0))
	}
	check(day(15, 0, 0), 2, day(14, 0, 0))
}

// A DM counted since before the hour that is active again at 14:37 keeps
// the count and the 09:00 it had until 15:00, then shows 14:00.
func TestAReturningDMChangesNoAggregateUntilTheHourTurns(t *testing.T) {
	day := func(h, m, s int) time.Time { return time.Date(2026, 12, 18, h, m, s, 0, time.UTC) }
	rec := &SessionRecord{Key: "slack:D1/1", Kind: "dm", CreatedAt: day(8, 0, 0)}
	rec.touch(day(9, 20, 0))
	recs := []*SessionRecord{rec}
	if c, ok := directAggregate(recs, day(14, 30, 0)); !ok || c.Count != 1 || !c.LastActivity.Equal(day(9, 0, 0)) {
		t.Fatalf("before the turn: %+v (found %v), want count 1, latest 09:00", c, ok)
	}
	rec.touch(day(14, 37, 0))
	for _, now := range within(day(14, 37, 0), day(14, 59, 59)) {
		if now.Minute() == 45 {
			rec.touch(now)
		}
		if c, ok := directAggregate(recs, now); !ok || c.Count != 1 || !c.LastActivity.Equal(day(9, 0, 0)) {
			t.Errorf("at %v: %+v (found %v), want count 1, latest 09:00", now.Format("15:04:05"), c, ok)
		}
	}
	if c, ok := directAggregate(recs, day(15, 0, 0)); !ok || c.Count != 1 || !c.LastActivity.Equal(day(14, 0, 0)) {
		t.Errorf("at 15:00: %+v (found %v), want count 1, latest 14:00", c, ok)
	}
}

// A record without the snapshot fields (from before them, or rewritten by a
// gateway rolled back to one without them) active this hour still counts,
// and gives the latest time nothing.
func TestARecordWithoutTheSnapshotFieldsCountsWithNoTime(t *testing.T) {
	day := func(h, m int) time.Time { return time.Date(2026, 12, 18, h, m, 0, 0, time.UTC) }
	bare := &SessionRecord{Key: "slack:D1/1", Kind: "dm", LastActivity: day(14, 37)}
	c, ok := directAggregate([]*SessionRecord{bare}, day(14, 40))
	if !ok || c.Count != 1 || !c.LastActivity.IsZero() {
		t.Errorf("alone: %+v (found %v), want count 1 and no time", c, ok)
	}
	other := &SessionRecord{Key: "slack:D2/1", Kind: "dm", CreatedAt: day(8, 0), LastActivity: day(11, 5)}
	c, ok = directAggregate([]*SessionRecord{bare, other}, day(14, 40))
	if !ok || c.Count != 2 || !c.LastActivity.Equal(day(11, 0)) {
		t.Errorf("beside a DM last active at 11:05: %+v (found %v), want count 2, latest 11:00", c, ok)
	}
}

// touch keeps the activity an update moves into a later hour, and not one
// within the same hour.
func TestTouchKeepsTheActivityOfAnEarlierHour(t *testing.T) {
	day := func(h, m int) time.Time { return time.Date(2026, 12, 18, h, m, 0, 0, time.UTC) }
	rec := &SessionRecord{}
	rec.touch(day(9, 20))
	if !rec.PrevActivity.IsZero() {
		t.Fatalf("the first touch kept %v", rec.PrevActivity)
	}
	rec.touch(day(9, 50))
	if !rec.PrevActivity.IsZero() || !rec.LastActivity.Equal(day(9, 50)) {
		t.Fatalf("a touch within the hour: %+v", rec)
	}
	rec.touch(day(14, 37))
	rec.touch(day(14, 55))
	if !rec.PrevActivity.Equal(day(9, 50)) || !rec.LastActivity.Equal(day(14, 55)) {
		t.Fatalf("after 14:37 and 14:55: prev %v last %v, want 09:50 and 14:55", rec.PrevActivity, rec.LastActivity)
	}
}

// A conversation no turn placed, neither a channel nor known direct (a
// Slack thread from before the marks, one the message shortcut started), is
// in no row and no aggregate count until a turn places it; a group DM an
// adapter placed is counted.
func TestAnUnplacedChatIsInNoRowAndNoCount(t *testing.T) {
	now := time.Date(2026, 12, 18, 14, 37, 0, 0, time.UTC)
	last := now.Add(-2 * time.Hour)
	dm := &SessionRecord{Key: "slack:D1/1", Kind: "dm", LastActivity: last}
	gdm := &SessionRecord{Key: "slack:G1/1", Kind: "group", GroupDM: true, LastActivity: last}
	unplaced := &SessionRecord{Key: "slack:C9/1", Kind: "group", Title: "an old thread's ask", LastActivity: last}
	for _, aggregate := range []bool{true, false} {
		page := consoleChatsAt(crPS, []*SessionRecord{dm, gdm, unplaced}, 0, now, true, false, aggregate).Chats
		for _, c := range page {
			if c.ID == consoleChatID(crPS, unplaced.Key) || c.ID == consoleChatRowID(crPS, unplaced, now) || c.Title != "" {
				t.Errorf("aggregate %v: the unplaced thread is listed: %+v", aggregate, c)
			}
		}
		want := 2
		if aggregate {
			want = 1
			if len(page) == 1 && page[0].Count != 2 {
				t.Errorf("aggregate: count %d, want the DM and the group DM alone", page[0].Count)
			}
		}
		if len(page) != want {
			t.Errorf("aggregate %v: %d rows %+v, want %d", aggregate, len(page), page, want)
		}
	}
	// A turn that places it as a channel lists it.
	noteChannelAt(unplaced, InboundMessage{Channel: true}, now)
	found := false
	for _, c := range consoleChats(crPS, []*SessionRecord{dm, gdm, unplaced}, 0, now, true).Chats {
		found = found || c.ID == consoleChatID(crPS, unplaced.Key)
	}
	if !found {
		t.Error("placed as a channel, the thread is still not listed")
	}
}

func TestTheDirectChatSwitchDefaultsToAggregate(t *testing.T) {
	if !aggregateDirectChats {
		t.Fatal("aggregateDirectChats is off: direct conversations' own rows wait on a decision")
	}
}

// A Slack channel made private, seen on a new thread's turn (channel_type
// group), hides the title of an older thread of it, whose record still says
// open; a thread of another channel keeps its own.
func TestAChannelMadePrivateHidesEveryThreadsTitle(t *testing.T) {
	a := newTestSlackAdapter(&fakeSlackAPI{})
	place := func(rec *SessionRecord, channelType, channel, ts string, at time.Time) {
		msg, ok := a.inbound(context.Background(), slackMsg(channelType, channel, "U1", "<@UBOT> hello", ts, ""))
		if !ok {
			t.Fatalf("%s %s: not delivered", channelType, channel)
		}
		rec.Key, rec.Kind, rec.LastActivity = msg.Conversation, msg.Kind, at
		noteChannelAt(rec, msg, at)
	}
	t0 := time.Date(2026, 12, 18, 10, 0, 0, 0, time.UTC)
	old := &SessionRecord{}
	place(old, "channel", "C7", "100.1", t0)
	titleChatConversationAt(old, slackBackend, "how is the canary doing?", false)
	other := &SessionRecord{}
	place(other, "channel", "C8", "100.2", t0)
	titleChatConversationAt(other, slackBackend, "is the queue draining?", false)
	if old.Title == "" || other.Title == "" {
		t.Fatalf("open channels untitled: %q %q", old.Title, other.Title)
	}
	titleOf := func(recs []*SessionRecord, rec *SessionRecord) string {
		for _, c := range consoleChats(crPS, recs, 0, t0.Add(time.Hour), true).Chats {
			if c.ID == consoleChatID(crPS, rec.Key) {
				return c.Title
			}
		}
		t.Fatalf("no row for %s", rec.Key)
		return ""
	}
	if titleOf([]*SessionRecord{old, other}, old) != old.Title {
		t.Fatal("an open channel's thread listed without its title")
	}
	fresh := &SessionRecord{}
	place(fresh, "group", "C7", "200.1", t0.Add(time.Minute))
	recs := []*SessionRecord{old, other, fresh}
	if got := titleOf(recs, old); got != "" {
		t.Errorf("after C7 went private, its old thread lists %q", got)
	}
	if got := titleOf(recs, other); got != other.Title {
		t.Errorf("another channel's thread lists %q, want %q", got, other.Title)
	}
	// Two turns placing the channel at the same instant, one open and one
	// not, read as not open.
	tied := &SessionRecord{}
	place(tied, "group", "C8", "250.1", t0)
	if got := titleOf([]*SessionRecord{other, tied}, other); got != "" {
		t.Errorf("a tie between open and private lists %q", got)
	}
	// Made public again on a later turn, the old title is back.
	again := &SessionRecord{}
	place(again, "channel", "C7", "300.1", t0.Add(2*time.Minute))
	if got := titleOf(append(recs, again), old); got != old.Title {
		t.Errorf("after C7 opened again, its old thread lists %q", got)
	}
}

// The first write of a conversation's record stamps when it was created,
// which later turns don't move.
func TestAMintedRecordCarriesItsCreationTime(t *testing.T) {
	t.Parallel()
	r := startRig(t)
	before := time.Now().UTC()
	r.adapter.inbox <- InboundMessage{Conversation: "discord:@me/dm-created", Kind: "dm", AuthorID: "1001", MessageID: "m-c1", Text: "hello"}
	rec := waitForRecord(t, r, "discord:@me/dm-created", "the minted record", func(rec *SessionRecord) bool { return len(rec.Tasks) == 1 })
	if rec.CreatedAt.Before(before) || rec.CreatedAt.After(rec.LastActivity) {
		t.Fatalf("created %v, want from %v to its last activity %v", rec.CreatedAt, before, rec.LastActivity)
	}
	created, first := rec.CreatedAt, rec.LastUserMessage
	r.adapter.inbox <- InboundMessage{Conversation: "discord:@me/dm-created", Kind: "dm", AuthorID: "1001", MessageID: "m-c2", Text: "again"}
	rec = waitForRecord(t, r, "discord:@me/dm-created", "the second message", func(rec *SessionRecord) bool { return rec.LastUserMessage.After(first) })
	if !rec.CreatedAt.Equal(created) {
		t.Errorf("a later turn moved the creation time from %v to %v", created, rec.CreatedAt)
	}
}
