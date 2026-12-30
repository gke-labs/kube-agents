package capability

import (
	"bytes"
	"context"
	"encoding/json"
	"log/slog"
	"os"
	"path/filepath"
	"strings"
	"testing"
	"time"
	"unicode/utf8"

	"github.com/nats-io/nkeys"
)

var gateBucket = time.Date(2026, 12, 20, 6, 0, 0, 0, time.UTC)

// gateJSON is a gate file for the bucket created at gateBucket.
func gateJSON(seq uint64) string {
	return `{"bucketCreated":"2026-12-20T06:00:00Z","sequence":` + jsonUint(seq) + `,"gatewayTemplate":"abc"}`
}

func jsonUint(n uint64) string { b, _ := json.Marshal(n); return string(b) }

// gateRig is a gate over a file in a temp dir, and the log it writes.
type gateRig struct {
	t    *testing.T
	path string
	gate *SignedSinceGate
	log  *bytes.Buffer
	lg   *slog.Logger
	now  time.Time
}

func newGateRig(t *testing.T) *gateRig {
	t.Helper()
	buf := &bytes.Buffer{}
	created := gateBucket
	r := &gateRig{
		t:    t,
		path: filepath.Join(t.TempDir(), "gate.json"),
		log:  buf,
		lg:   slog.New(slog.NewTextHandler(buf, nil)),
		now:  time.Date(2026, 12, 20, 7, 0, 0, 0, time.UTC),
	}
	r.gate = &SignedSinceGate{BucketCreated: func() time.Time { return created }}
	return r
}

func (r *gateRig) write(content string) {
	r.t.Helper()
	if err := os.WriteFile(r.path, []byte(content), 0o600); err != nil {
		r.t.Fatal(err)
	}
}

func (r *gateRig) remove() {
	r.t.Helper()
	if err := os.Remove(r.path); err != nil {
		r.t.Fatal(err)
	}
}

func (r *gateRig) read() {
	r.now = r.now.Add(30 * time.Second)
	r.gate.Read(r.path, r.now, r.lg)
}

func TestParseGateFile(t *testing.T) {
	rec, err := ParseGateFile([]byte(gateJSON(42)))
	if err != nil || rec.Sequence != 42 || !rec.BucketCreated.Equal(gateBucket) || rec.GatewayTemplate != "abc" || rec.Dropped {
		t.Fatalf("a gate: %+v, %v", rec, err)
	}
	rec, err = ParseGateFile([]byte(`{"dropped":true,"reason":"the gateway template changed"}`))
	if err != nil || !rec.Dropped || rec.Reason != "the gateway template changed" || rec.Sequence != 0 {
		t.Fatalf("a drop: %+v, %v", rec, err)
	}
	for name, raw := range map[string]string{
		"not JSON":            `{"sequence":`,
		"an unknown member":   `{"bucketCreated":"2026-12-20T06:00:00Z","sequence":1,"extra":1}`,
		"a second object":     gateJSON(1) + `{}`,
		"no sequence":         `{"bucketCreated":"2026-12-20T06:00:00Z"}`,
		"a zero sequence":     `{"bucketCreated":"2026-12-20T06:00:00Z","sequence":0}`,
		"no bucket":           `{"sequence":5}`,
		"a bad time":          `{"bucketCreated":"yesterday","sequence":5}`,
		"a drop with a gate":  `{"dropped":true,"sequence":5}`,
		"a drop with bucket":  `{"dropped":true,"bucketCreated":"2026-12-20T06:00:00Z"}`,
		"a gate with reason":  `{"bucketCreated":"2026-12-20T06:00:00Z","sequence":5,"reason":"x"}`,
		"a negative sequence": `{"bucketCreated":"2026-12-20T06:00:00Z","sequence":-1}`,
		"an array":            `[]`,
	} {
		if _, err := ParseGateFile([]byte(raw)); err == nil {
			t.Errorf("%s: parsed", name)
		}
	}
}

// With no file ever read there is no gate, and an unread file changes
// nothing: today's behaviour.
func TestAGateNeverReadHoldsNothing(t *testing.T) {
	var nilGate *SignedSinceGate
	if nilGate.RefusesUnsigned(1<<40) || nilGate.Sequence() != 0 || nilGate.FileMissing() || !nilGate.ChangedAt().IsZero() {
		t.Fatal("a nil gate holds something")
	}
	r := newGateRig(t)
	r.read() // no file
	r.write("")
	r.read() // empty
	r.write("{")
	r.read() // unreadable
	if r.gate.RefusesUnsigned(1<<40) || r.gate.Sequence() != 0 || r.gate.FileMissing() {
		t.Fatal("a gate that never read a valid file refuses or alerts")
	}
	if strings.Contains(r.log.String(), "ALERT") {
		t.Fatalf("a gate never read alerted:\n%s", r.log)
	}
}

func TestUnsignedIsRefusedOnlyAboveTheGate(t *testing.T) {
	r := newGateRig(t)
	r.write(gateJSON(100))
	r.read()
	if r.gate.Sequence() != 100 {
		t.Fatalf("sequence %d, want 100", r.gate.Sequence())
	}
	for rev, want := range map[uint64]bool{1: false, 99: false, 100: false, 101: true, 1 << 40: true} {
		if got := r.gate.RefusesUnsigned(rev); got != want {
			t.Errorf("revision %d: refused %v, want %v", rev, got, want)
		}
	}
	if !strings.Contains(r.log.String(), "the signed-since gate is set") || r.gate.ChangedAt() != r.now {
		t.Fatalf("the set was not logged and stamped:\n%s", r.log)
	}
}

// A gate once read is kept when the file goes missing, empty or unreadable,
// with an alert on each read; only a valid file changes it.
func TestASeenGateIsKeptWhenTheFileGoesAndAlerts(t *testing.T) {
	r := newGateRig(t)
	r.write(gateJSON(100))
	r.read()
	stamped := r.gate.ChangedAt()
	for name, step := range map[string]func(){
		"missing":    r.remove,
		"empty":      func() { r.write("  \n") },
		"unreadable": func() { r.write(`{"sequence":`) },
		"invalid":    func() { r.write(`{"sequence":5}`) },
	} {
		r.log.Reset()
		step()
		r.read()
		if !r.gate.RefusesUnsigned(101) || r.gate.Sequence() != 100 {
			t.Errorf("%s: the gate was not kept", name)
		}
		if !r.gate.FileMissing() {
			t.Errorf("%s: not reported missing", name)
		}
		if c := strings.Count(r.log.String(), "ALERT verifier_cap_gate_unreadable"); c != 1 {
			t.Errorf("%s: %d alerts, want 1:\n%s", name, c, r.log)
		}
		if r.gate.ChangedAt() != stamped {
			t.Errorf("%s: the change time moved without a change", name)
		}
		r.write(gateJSON(100))
		r.read()
		if r.gate.FileMissing() {
			t.Errorf("%s: still missing after the file is back", name)
		}
	}
}

func TestADropIsAnExplicitRecord(t *testing.T) {
	r := newGateRig(t)
	r.write(gateJSON(100))
	r.read()
	r.write(`{"dropped":true,"reason":"the gateway template changed"}`)
	r.read()
	if r.gate.RefusesUnsigned(1<<40) || r.gate.Sequence() != 0 {
		t.Fatal("a drop left the gate in force")
	}
	if !strings.Contains(r.log.String(), "the signed-since gate is dropped") || !strings.Contains(r.log.String(), "the gateway template changed") {
		t.Fatalf("the drop and its reason were not logged:\n%s", r.log)
	}
	// A dropped gate then going missing stays dropped.
	r.remove()
	r.read()
	if r.gate.RefusesUnsigned(1 << 40) {
		t.Fatal("a missing file after a drop brought a gate back")
	}
	// A new gate after a drop.
	r.write(gateJSON(200))
	r.read()
	if !r.gate.RefusesUnsigned(201) || r.gate.RefusesUnsigned(200) {
		t.Fatal("a new gate after a drop is not in force")
	}
}

func TestAGateMovesWithANewSequence(t *testing.T) {
	r := newGateRig(t)
	r.write(gateJSON(100))
	r.read()
	r.write(gateJSON(150))
	r.read()
	if r.gate.RefusesUnsigned(150) || !r.gate.RefusesUnsigned(151) {
		t.Fatal("the new sequence is not the gate")
	}
	if !strings.Contains(r.log.String(), "the signed-since gate moved") {
		t.Fatalf("the move was not logged:\n%s", r.log)
	}
}

// A gate holds only for the bucket it was recorded for. A recreated bucket
// (another created time) voids it at once, without the file changing, and
// an unknown created time voids it too.
func TestARecreatedBucketVoidsTheGate(t *testing.T) {
	r := newGateRig(t)
	created := gateBucket
	r.gate.BucketCreated = func() time.Time { return created }
	r.write(gateJSON(100))
	r.read()
	if !r.gate.RefusesUnsigned(101) {
		t.Fatal("the gate is not in force for its bucket")
	}
	created = gateBucket.Add(time.Hour)
	if r.gate.RefusesUnsigned(101) || r.gate.Sequence() != 0 {
		t.Fatal("a recreated bucket did not void the gate at once")
	}
	r.read()
	if !strings.Contains(r.log.String(), "the signed-since gate is void") {
		t.Fatalf("the void was not logged:\n%s", r.log)
	}
	created = time.Time{}
	if r.gate.RefusesUnsigned(101) {
		t.Fatal("an unknown created time left the gate in force")
	}
	r.gate.BucketCreated = nil
	created = gateBucket
	if r.gate.RefusesUnsigned(101) {
		t.Fatal("no created-time source left the gate in force")
	}
}

// What a gate has read lives in the process: a new one started while the
// file is missing holds none (the stated limit).
func TestAProcessStartedWhileTheFileIsMissingHoldsNoGate(t *testing.T) {
	r := newGateRig(t)
	r.write(gateJSON(100))
	r.read()
	r.remove()
	fresh := &SignedSinceGate{BucketCreated: r.gate.BucketCreated}
	fresh.Read(r.path, r.now, r.lg)
	if fresh.RefusesUnsigned(1 << 40) {
		t.Fatal("a fresh gate with no file refuses")
	}
}

func TestStartGateFileReadsBeforeItReturns(t *testing.T) {
	r := newGateRig(t)
	r.write(gateJSON(100))
	ctx, cancel := context.WithCancel(context.Background())
	defer cancel()
	r.gate.StartGateFile(ctx, func(k string) string {
		if k == EnvCapGateFile {
			return r.path
		}
		return ""
	}, r.lg)
	if !r.gate.RefusesUnsigned(101) {
		t.Fatal("the gate was not read before StartGateFile returned")
	}
	unset := &SignedSinceGate{}
	unset.StartGateFile(ctx, func(string) string { return "" }, r.lg)
	if unset.RefusesUnsigned(1 << 40) {
		t.Fatal("no env, yet a gate")
	}
}

// The resolver: an unsigned entry above the gate is refused with its own
// rule, at or below it accepted; a signed one above it accepted, from either
// listed key (a draining key's entries still verify); a bad signature is
// refused whatever the gate; an unsigned link anywhere in the chain counts.
func TestTheResolverRefusesUnsignedAboveTheGate(t *testing.T) {
	r := newGateRig(t)
	seed, _ := signingKey(t)
	prevSeed, _ := signingKey(t)
	pub := func(s []byte) string {
		t.Helper()
		kp, err := nkeys.FromSeed(s)
		if err != nil {
			t.Fatal(err)
		}
		p, _ := kp.PublicKey()
		return p
	}
	both, err := ParseEntryKeys(pub(prevSeed) + "," + pub(seed))
	if err != nil {
		t.Fatal(err)
	}
	st := newStore() // sequences start at 401
	put := func(key string, raw []byte) Ref {
		st.mu.Lock()
		defer st.mu.Unlock()
		st.seq++
		st.vals[key] = storedEntry{rev: st.seq, val: raw}
		return Ref{Key: key, Revision: st.seq}
	}
	b := testEntryBytes(t)
	below := put("root.r1", b) // 401, unsigned
	r.write(gateJSON(401))
	r.read()
	res := &Resolver{Store: st, Keys: both, Gate: r.gate}
	ctx := context.Background()

	if _, err := res.Resolve(ctx, podA, below); err != nil {
		t.Fatalf("an unsigned entry at the gate was refused: %v", err)
	}
	above := put("root.r2", b)
	_, err = res.Resolve(ctx, podA, above)
	if Reason(err) != RuleUnsignedAboveGate {
		t.Fatalf("an unsigned entry above the gate: %v, want %q", err, RuleUnsignedAboveGate)
	}
	mustRefuse(t, err, "unsigned")
	if _, err := res.Resolve(ctx, podA, put("root.r3", mustSign(t, seed, "root.r3", b))); err != nil {
		t.Fatalf("a signed entry above the gate was refused: %v", err)
	}
	if _, err := res.Resolve(ctx, podA, put("root.r4", mustSign(t, prevSeed, "root.r4", b))); err != nil {
		t.Fatalf("an entry the draining key signed, above the gate, was refused: %v", err)
	}
	_, err = res.Resolve(ctx, podA, put("root.r5", mustSign(t, seed, "root.r1", b)))
	if Reason(err) != "the entry's signature is not valid" {
		t.Fatalf("a bad signature above the gate: %v", err)
	}

	// A chain: a signed hop above the gate on an unsigned root above it.
	rootB, _ := json.Marshal(Entry{Tier: TierPlatform, Scope: "project/P", Delegate: podA})
	root := put(rootKey(t, gwTask), rootB)
	hopB, _ := json.Marshal(Entry{Tier: TierPlatform, Scope: "project/P", Delegate: podB, Parent: &root})
	hk := hopKey(t, podA, 1)
	hop := put(hk, mustSign(t, seed, hk, hopB))
	if _, err := res.Resolve(ctx, podB, hop); Reason(err) != RuleUnsignedAboveGate {
		t.Fatalf("an unsigned root under a signed hop, above the gate: %v", err)
	}

	// With the gate dropped, the unsigned entry above it resolves again.
	r.write(`{"dropped":true,"reason":"test"}`)
	r.read()
	if _, err := res.Resolve(ctx, podA, above); err != nil {
		t.Fatalf("after a drop: %v", err)
	}
	// And with no gate at all, as before step 2.
	if _, err := (&Resolver{Store: st, Keys: both}).Resolve(ctx, podA, above); err != nil {
		t.Fatalf("no gate: %v", err)
	}
}

// The bus reports the bucket's created time in nanoseconds and a Kubernetes
// time keeps seconds, so the gate holds when they agree to the second.
func TestTheGateHoldsWhenTheCreatedTimesAgreeToTheSecond(t *testing.T) {
	r := newGateRig(t)
	created := gateBucket.Add(123456789 * time.Nanosecond)
	r.gate.BucketCreated = func() time.Time { return created }
	r.write(gateJSON(100)) // recorded as 06:00:00Z
	r.read()
	if !r.gate.RefusesUnsigned(101) {
		t.Fatal("a gate recorded to the second is void against a nanosecond created time")
	}
	created = gateBucket.Add(time.Second)
	if r.gate.RefusesUnsigned(101) {
		t.Fatal("a created time a second later did not void the gate")
	}
	r.read()
	if !strings.Contains(r.log.String(), "recorded_for") || !strings.Contains(r.log.String(), "bucket_created") {
		t.Fatalf("the void log does not name both times:\n%s", r.log)
	}
}

// Member names are exact and appear once: json.Unmarshal alone would match
// them case-insensitively and let the last of two win.
func TestTheGateFileMembersAreExactAndOnce(t *testing.T) {
	for name, raw := range map[string]string{
		"a capitalised member": `{"SEQUENCE":5,"bucketCreated":"2026-12-20T06:00:00Z"}`,
		"a dropped twice":      `{"dropped":true,"dropped":false,"sequence":5,"bucketCreated":"2026-12-20T06:00:00Z"}`,
		"a sequence twice":     `{"sequence":0,"sequence":5,"bucketCreated":"2026-12-20T06:00:00Z"}`,
		"a null member":        `{"dropped":true,"bucketCreated":null}`,
	} {
		if _, err := ParseGateFile([]byte(raw)); err == nil {
			t.Errorf("%s: parsed", name)
		}
	}
}

// A file present but never valid holds no gate, as none does, and says so
// once rather than every read.
func TestABadFileAtStartIsLoggedOnce(t *testing.T) {
	r := newGateRig(t)
	r.read() // missing: nothing to say
	if r.log.Len() != 0 {
		t.Fatalf("a missing file at start logged:\n%s", r.log)
	}
	r.write(`{"sequence":5}`)
	r.read()
	r.read()
	if c := strings.Count(r.log.String(), "present but not a valid record"); c != 1 {
		t.Fatalf("%d warnings for a bad file, want 1:\n%s", c, r.log)
	}
	if r.gate.RefusesUnsigned(1<<40) || r.gate.FileMissing() || strings.Contains(r.log.String(), "ALERT") {
		t.Fatal("a file never valid holds a gate or alerts")
	}
}

// A drop on disk at start is not news, and a missing file that keeps a drop
// is a warning, not an alert: nothing is enforced on it.
func TestAKeptDropIsQuiet(t *testing.T) {
	r := newGateRig(t)
	r.write(`{"dropped":true,"reason":"r"}`)
	r.read()
	if strings.Contains(r.log.String(), "level=WARN") {
		t.Fatalf("a drop at start warned:\n%s", r.log)
	}
	r.remove()
	r.read()
	if strings.Contains(r.log.String(), "ALERT") || !strings.Contains(r.log.String(), "holds no gate") {
		t.Fatalf("a missing file keeping a drop:\n%s", r.log)
	}
}

func TestADropReasonIsCutOnARuneBoundary(t *testing.T) {
	got := clipReason(strings.Repeat("a", gateReasonMax-1) + "é and more")
	if !utf8.ValidString(got) || len(got) > gateReasonMax {
		t.Fatalf("clipReason = %q", got)
	}
}
