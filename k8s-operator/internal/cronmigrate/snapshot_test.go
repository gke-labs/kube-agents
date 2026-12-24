package cronmigrate

import (
	"bytes"
	"context"
	"crypto/ecdh"
	"crypto/rand"
	"encoding/base64"
	"encoding/json"
	"errors"
	"fmt"
	"os"
	"path/filepath"
	"strings"
	"testing"

	apierrors "k8s.io/apimachinery/pkg/api/errors"
	"k8s.io/apimachinery/pkg/runtime/schema"
	"k8s.io/apimachinery/pkg/util/validation/field"

	agentv1alpha1 "github.com/gke-labs/kube-agents/k8s-operator/api/v1alpha1"
)

// sealedImport seals plain for a run and imports it as the operator would.
func sealedImport(t *testing.T, plain []byte, cr *fakeCreator, out *bytes.Buffer) (int, Result, error) {
	t.Helper()
	key, err := NewSealKey()
	if err != nil {
		t.Fatal(err)
	}
	line, err := Seal(plain, key.PublicKey(), "job/uid-1")
	if err != nil {
		t.Fatal(err)
	}
	return ImportSealed(context.Background(), bytes.NewReader(line), key, "job/uid-1", "", inputs(0), cr, out)
}

// worstSnapshot is the largest Snapshot a correct Job can write: every
// listed profile with each string at its bound and every byte escaped six
// ways, and the jobs.json bytes at their total.
func worstSnapshot() Snapshot {
	esc := func(n int) string { return strings.Repeat("\x01", n) }
	s := Snapshot{Version: SnapshotVersion, Unlisted: 1 << 30}
	left := snapshotTotalMax
	for i := 0; i < snapshotListMax; i++ {
		name := fmt.Sprintf("%03d", i) + esc(snapshotNameMax-3)
		p := SnapshotProfile{Name: name, Timezone: esc(snapshotTimezoneMax)}
		if i < snapshotMaxProfiles && left > 0 {
			n := min(left, fileMaxBytes)
			p.Jobs = bytes.Repeat([]byte{0xff}, n)
			left -= n
		} else {
			p.Err = esc(snapshotErrMax)
		}
		s.Profiles = append(s.Profiles, p)
	}
	return s
}

// The cap is computed from the reader's own bounds. If a bound grows without
// the cap following, the largest Snapshot a correct Job writes no longer
// fits, and this fails; the reader accepts it too.
func TestTheCapHoldsTheLargestSnapshotACorrectJobWrites(t *testing.T) {
	for name, s := range map[string]Snapshot{
		"profiles":  worstSnapshot(),
		"dir error": {Version: SnapshotVersion, DirErr: strings.Repeat("\x01", snapshotDirErrMax), Profiles: []SnapshotProfile{}, Unlisted: 1 << 30},
	} {
		var buf bytes.Buffer
		if err := WriteSnapshot(&buf, s); err != nil {
			t.Fatal(err)
		}
		if buf.Len() > SnapshotCap() {
			t.Fatalf("%s: the largest snapshot is %d bytes, over the cap %d", name, buf.Len(), SnapshotCap())
		}
		if _, err := ReadSnapshot(&buf); err != nil {
			t.Fatalf("%s: the reader refused it: %v", name, err)
		}
	}
}

// padded is a valid Snapshot padded with trailing spaces to n bytes.
func padded(t *testing.T, n int) []byte {
	t.Helper()
	b, err := json.Marshal(Snapshot{Version: SnapshotVersion, Profiles: []SnapshotProfile{}})
	if err != nil {
		t.Fatal(err)
	}
	return append(b, bytes.Repeat([]byte(" "), n-len(b))...)
}

// Exactly the cap is read; one byte more refuses the import whole, before
// anything is written, and says how many bytes, not what they held.
func TestTheCapIsExactAndPastItNothingIsWritten(t *testing.T) {
	if _, err := ReadSnapshot(bytes.NewReader(padded(t, SnapshotCap()))); err != nil {
		t.Fatalf("exactly the cap: %v", err)
	}
	cr := &fakeCreator{made: map[string]bool{}}
	var out bytes.Buffer
	if code, _, err := sealedImport(t, padded(t, SnapshotCap()), cr, &out); code != 0 || err != nil {
		t.Fatalf("exactly the cap, sealed: exit %d, %v", code, err)
	}
	log := append(padded(t, SnapshotCap()), ' ')
	cr = &fakeCreator{made: map[string]bool{}}
	code, _, err := sealedImport(t, log, cr, &out)
	// Sealed, one byte past the snapshot's cap also passes the sealed
	// line's, which refuses it first; either way nothing is written.
	var tooLarge ErrSnapshotTooLarge
	if code != 1 || !errors.As(err, &tooLarge) || len(cr.order) != 0 {
		t.Fatalf("cap+1, sealed: exit %d, err %v, writes %v; want 1, too large, no writes", code, err, cr.order)
	}
	if !strings.Contains(err.Error(), fmt.Sprint(tooLarge.Read)) {
		t.Errorf("the refusal doesn't give the byte count: %v", err)
	}
	// Opened, the snapshot's own cap is exact too.
	if _, err := ReadSnapshot(bytes.NewReader(log)); !errors.As(err, &tooLarge) || tooLarge.Read != SnapshotCap()+1 {
		t.Fatalf("cap+1, opened: %v; want too large at %d bytes", err, SnapshotCap()+1)
	}
}

// A Snapshot a correct Job can't have written is refused whole, and the
// refusal names the rule, never the content.
func TestAHostileSnapshotIsRefusedWhole(t *testing.T) {
	good := func() Snapshot {
		return Snapshot{Version: SnapshotVersion, Profiles: []SnapshotProfile{{Name: "a", Jobs: []byte(`{"jobs":[]}`)}, {Name: "b", Err: "x"}}}
	}
	enc := func(s Snapshot) string { b, _ := json.Marshal(s); return string(b) }
	mut := func(f func(*Snapshot)) string { s := good(); f(&s); return enc(s) }
	secret := "SECRET-PROMPT-TEXT"
	for name, log := range map[string]string{
		"unknown field":     strings.Replace(enc(good()), `"version"`, `"extra":1,"version"`, 1),
		"unknown nested":    strings.Replace(enc(good()), `"name":"a"`, `"name":"a","creator":"x"`, 1),
		"wrong version":     mut(func(s *Snapshot) { s.Version = 2 }),
		"no version":        `{"profiles":[]}`,
		"trailing data":     enc(good()) + `{"version":1}`,
		"not json":          "{" + secret,
		"empty name":        mut(func(s *Snapshot) { s.Profiles[0].Name = "" }),
		"dot name":          mut(func(s *Snapshot) { s.Profiles[0].Name = ".." }),
		"slash name":        mut(func(s *Snapshot) { s.Profiles[0].Name = "../a" }),
		"nul name":          mut(func(s *Snapshot) { s.Profiles[0].Name = "a\x00" }),
		"long name":         mut(func(s *Snapshot) { s.Profiles[0].Name = strings.Repeat("a", snapshotNameMax+1) }),
		"repeated name":     mut(func(s *Snapshot) { s.Profiles[1].Name = "a"; s.Profiles[1].Err = "" }),
		"out of order":      mut(func(s *Snapshot) { s.Profiles[0], s.Profiles[1] = s.Profiles[1], s.Profiles[0] }),
		"file and error":    mut(func(s *Snapshot) { s.Profiles[0].Err = "x" }),
		"file too large":    mut(func(s *Snapshot) { s.Profiles[0].Jobs = make([]byte, fileMaxBytes+1) }),
		"long error":        mut(func(s *Snapshot) { s.Profiles[1].Err = strings.Repeat("e", snapshotErrMax+1) }),
		"long time zone":    mut(func(s *Snapshot) { s.Profiles[0].Timezone = strings.Repeat("z", snapshotTimezoneMax+1) }),
		"dir error too":     mut(func(s *Snapshot) { s.DirErr = "x" }),
		"long dir error":    enc(Snapshot{Version: SnapshotVersion, DirErr: strings.Repeat("d", snapshotDirErrMax+1), Profiles: []SnapshotProfile{}}),
		"negative unlisted": mut(func(s *Snapshot) { s.Unlisted = -1 }),
		"files over total": mut(func(s *Snapshot) {
			s.Profiles = nil
			for i := 0; i <= snapshotTotalMax/fileMaxBytes; i++ {
				s.Profiles = append(s.Profiles, SnapshotProfile{Name: fmt.Sprintf("p%02d", i), Jobs: make([]byte, fileMaxBytes)})
			}
		}),
		"too many listed": mut(func(s *Snapshot) {
			s.Profiles = nil
			for i := 0; i <= snapshotListMax; i++ {
				s.Profiles = append(s.Profiles, SnapshotProfile{Name: fmt.Sprintf("p%04d", i), Err: "x"})
			}
		}),
		"jobs not base64": strings.Replace(enc(good()), `"jobs":"`, `"jobs":"!!`, 1),
	} {
		cr := &fakeCreator{made: map[string]bool{}}
		var out bytes.Buffer
		code, _, err := sealedImport(t, []byte(log), cr, &out)
		if code != 1 || !errors.Is(err, ErrSnapshotInvalid) || len(cr.order) != 0 {
			t.Errorf("%s: exit %d, err %v, writes %v; want 1, invalid, no writes", name, code, err, cr.order)
		}
		if err != nil && strings.Contains(err.Error(), secret) {
			t.Errorf("%s: the refusal carries content: %v", name, err)
		}
	}
	if _, err := ReadSnapshot(strings.NewReader(enc(good()))); err != nil {
		t.Fatalf("the good snapshot was refused: %v", err)
	}
}

// The Job's reader lists every profile in name order within the bounds the
// cap is computed from: past the read bound a profile is listed unread, past
// the listing bound and for a name that can't be a profile only a count is
// kept, and past the total a profile is listed unread. A symlink out of the
// directory is refused, as the import's reads always were.
func TestTheJobsSnapshotKeepsItsBounds(t *testing.T) {
	dir := t.TempDir()
	for i := 0; i < snapshotListMax+2; i++ {
		writeProfile(t, dir, fmt.Sprintf("p%04d", i), `{"jobs":[]}`)
	}
	if err := os.Mkdir(filepath.Join(dir, "bad\xff"), 0o755); err != nil {
		t.Fatal(err)
	}
	s := TakeSnapshot(dir)
	if len(s.Profiles) != snapshotListMax || s.Unlisted != 3 {
		t.Fatalf("%d listed, %d unlisted; want %d and 3", len(s.Profiles), s.Unlisted, snapshotListMax)
	}
	read := 0
	for _, p := range s.Profiles {
		if p.Err == "" {
			read++
		} else if !strings.Contains(p.Err, "at most") {
			t.Errorf("%s: %q", p.Name, p.Err)
		}
	}
	if read != snapshotMaxProfiles {
		t.Errorf("%d read, want %d", read, snapshotMaxProfiles)
	}

	big := t.TempDir()
	file := `{"jobs":[],"pad":"` + strings.Repeat("x", fileMaxBytes-30) + `"}`
	for i := 0; i <= snapshotTotalMax/fileMaxBytes; i++ {
		writeProfile(t, big, fmt.Sprintf("p%02d", i), file)
	}
	s = TakeSnapshot(big)
	last := s.Profiles[len(s.Profiles)-1]
	if last.Err == "" || !strings.Contains(last.Err, "across profiles") || len(last.Jobs) != 0 {
		t.Errorf("past the total: %q, %d bytes", last.Err, len(last.Jobs))
	}

	esc := t.TempDir()
	outside := t.TempDir()
	if err := os.WriteFile(filepath.Join(outside, "jobs.json"), []byte(`{"jobs":[]}`), 0o600); err != nil {
		t.Fatal(err)
	}
	if err := os.MkdirAll(filepath.Join(esc, "ops"), 0o755); err != nil {
		t.Fatal(err)
	}
	if err := os.Symlink(outside, filepath.Join(esc, "ops", "cron")); err != nil {
		t.Fatal(err)
	}
	if s := TakeSnapshot(esc); len(s.Profiles) != 1 || s.Profiles[0].Err == "" {
		t.Errorf("a symlink out of the directory was read: %+v", s.Profiles)
	}
	if s := TakeSnapshot(filepath.Join(esc, "missing")); s.DirErr == "" {
		t.Error("a missing directory has no error")
	}
}

// What the Job prints is what the operator reads.
func TestASnapshotRoundTrips(t *testing.T) {
	dir := t.TempDir()
	writeProfile(t, dir, "ops", string(jobsFileOf(userJob)))
	want := TakeSnapshot(dir)
	var buf bytes.Buffer
	if err := WriteSnapshot(&buf, want); err != nil {
		t.Fatal(err)
	}
	got, err := ReadSnapshot(&buf)
	if err != nil || len(got.Profiles) != 1 || !bytes.Equal(got.Profiles[0].Jobs, want.Profiles[0].Jobs) {
		t.Fatalf("round trip: %v, %+v", err, got)
	}
}

// The Job's subcommand prints one sealed line and nothing in plaintext: no
// profile name, prompt or chat id reaches its stdout. It takes no operator
// input but the run's public key and binding, and on a bad flag or key
// prints nothing at all.
func TestTheJobsSubcommandPrintsOnlySealedOutput(t *testing.T) {
	dir := t.TempDir()
	writeProfile(t, dir, "opsprofile", string(jobsFileOf(withField(withField(userJob, "prompt", `"PROMPT-TEXT-9"`), "deliver", `"slack:C0CHATID"`))))
	key, err := NewSealKey()
	if err != nil {
		t.Fatal(err)
	}
	pub := base64.StdEncoding.EncodeToString(key.PublicKey().Bytes())
	var out bytes.Buffer
	if code := Main(context.Background(), []string{"-profiles-dir", dir, "-seal-to", pub, "-run", "job/uid-1"}, &out); code != 0 {
		t.Fatalf("exit %d", code)
	}
	for _, plain := range []string{"opsprofile", "PROMPT-TEXT-9", "C0CHATID", "nightly-drift", `"version"`} {
		if strings.Contains(out.String(), plain) {
			t.Fatalf("stdout carries %q in plaintext", plain)
		}
	}
	if !strings.HasPrefix(out.String(), sealedHeader+" ") || strings.Count(out.String(), "\n") != 1 {
		t.Fatalf("stdout isn't one sealed line: %.80q", out.String())
	}
	plain, err := Open(&out, key, "job/uid-1")
	if err != nil {
		t.Fatal(err)
	}
	if s, err := ReadSnapshot(bytes.NewReader(plain)); err != nil || len(s.Profiles) != 1 || s.Profiles[0].Name != "opsprofile" {
		t.Fatalf("opened: %v %+v", err, s)
	}
	for _, args := range [][]string{
		nil,
		{"-profiles-dir", dir, "-run", "job/uid-1"},
		{"-profiles-dir", dir, "-seal-to", "not-base64!", "-run", "job/uid-1"},
		{"-profiles-dir", dir, "-seal-to", base64.StdEncoding.EncodeToString([]byte("short")), "-run", "job/uid-1"},
		{"-profiles-dir", dir, "-seal-to", pub},
		{"-profiles-dir", dir, "-seal-to", pub, "-run", "r", "-platform-agent-uid", "x"},
	} {
		var out bytes.Buffer
		if code := Main(context.Background(), args, &out); code != 2 || out.Len() != 0 {
			t.Errorf("%v: exit %d, %d bytes printed; want 2 and nothing", args, code, out.Len())
		}
	}
}

// A sealed line opens only with its run's key and binding, unchanged: a
// tampered ciphertext, another key, another run's line, another header,
// broken base64 or a line past the cap are each refused, writing nothing.
func TestASealedLineOpensOnlyForItsRun(t *testing.T) {
	dir := t.TempDir()
	writeProfile(t, dir, "ops", string(jobsFileOf(userJob)))
	var plain bytes.Buffer
	if err := WriteSnapshot(&plain, TakeSnapshot(dir)); err != nil {
		t.Fatal(err)
	}
	key, _ := NewSealKey()
	other, _ := NewSealKey()
	line, err := Seal(plain.Bytes(), key.PublicKey(), "job-a/uid-a")
	if err != nil {
		t.Fatal(err)
	}
	// Tampered in the ciphertext itself, re-encoded, so it fails on the
	// AEAD tag, not on base64.
	body, err := base64.StdEncoding.DecodeString(strings.TrimSpace(strings.TrimPrefix(string(line), sealedHeader+" ")))
	if err != nil {
		t.Fatal(err)
	}
	body[len(body)-20] ^= 0x01
	tampered := []byte(sealedHeader + " " + base64.StdEncoding.EncodeToString(body) + "\n")
	for name, tc := range map[string]struct {
		line []byte
		key  *ecdh.PrivateKey
		run  string
	}{
		"tampered":      {tampered, key, "job-a/uid-a"},
		"wrong key":     {line, other, "job-a/uid-a"},
		"another run":   {line, key, "job-b/uid-b"},
		"other header":  {bytes.Replace(line, []byte(".v1 "), []byte(".v2 "), 1), key, "job-a/uid-a"},
		"bad base64":    {append([]byte(sealedHeader+" "), "!!!!\n"...), key, "job-a/uid-a"},
		"plaintext log": {plain.Bytes(), key, "job-a/uid-a"},
		"too short":     {append([]byte(sealedHeader+" "), "AAAA\n"...), key, "job-a/uid-a"},
	} {
		cr := &fakeCreator{made: map[string]bool{}}
		var out bytes.Buffer
		code, _, err := ImportSealed(context.Background(), bytes.NewReader(tc.line), tc.key, tc.run, "", inputs(0), cr, &out)
		if code != 1 || !errors.Is(err, ErrSealedOutput) || len(cr.order) != 0 {
			t.Errorf("%s: exit %d, err %v, writes %v; want 1, not opened, no writes", name, code, err, cr.order)
		}
		if (name == "tampered" || name == "wrong key" || name == "another run") && (err == nil || !strings.Contains(err.Error(), "doesn't authenticate")) {
			t.Errorf("%s: refused for the wrong reason: %v", name, err)
		}
	}
	cr := &fakeCreator{made: map[string]bool{}}
	var out bytes.Buffer
	long := append(bytes.Repeat([]byte("A"), SealedCap()), '\n')
	var tooLarge ErrSnapshotTooLarge
	if code, _, err := ImportSealed(context.Background(), bytes.NewReader(long), key, "job-a/uid-a", "", inputs(0), cr, &out); code != 1 || !errors.As(err, &tooLarge) || len(cr.order) != 0 {
		t.Errorf("past the sealed cap: exit %d, %v, writes %v", code, err, cr.order)
	}
	if _, err := Open(bytes.NewReader(line), key, "job-a/uid-a"); err != nil {
		t.Fatalf("the untouched line didn't open: %v", err)
	}
}

// An operator that restarts mid run has a new key: the old run's line
// doesn't open and nothing is written; the Job run again for the new key
// imports, and a further run creates nothing.
func TestAnOperatorRestartRunsTheJobAgainCleanly(t *testing.T) {
	dir := t.TempDir()
	writeProfile(t, dir, "ops", string(jobsFileOf(userJob, withField(userJob, "id", `"two"`))))
	job := func(key *ecdh.PrivateKey, run string) *bytes.Buffer {
		var out bytes.Buffer
		if code := Main(context.Background(), []string{"-profiles-dir", dir, "-seal-to", base64.StdEncoding.EncodeToString(key.PublicKey().Bytes()), "-run", run}, &out); code != 0 {
			t.Fatalf("job exit %d", code)
		}
		return &out
	}
	before, _ := NewSealKey()
	lost := job(before, "job-1/uid-1")
	after, _ := NewSealKey() // the operator restarted: the first key is gone
	cr := &fakeCreator{made: map[string]bool{}}
	var log bytes.Buffer
	if code, _, err := ImportSealed(context.Background(), lost, after, "job-1/uid-1", "", inputs(0), cr, &log); code != 1 || !errors.Is(err, ErrSealedOutput) || len(cr.order) != 0 {
		t.Fatalf("the old run's line: exit %d, %v, writes %v", code, err, cr.order)
	}
	if code, res, err := ImportSealed(context.Background(), job(after, "job-2/uid-2"), after, "job-2/uid-2", "", inputs(0), cr, &log); code != 0 || err != nil || res.Created != 2 {
		t.Fatalf("the run again: exit %d, %v, %+v", code, err, res)
	}
	again, _ := NewSealKey()
	if code, res, err := ImportSealed(context.Background(), job(again, "job-3/uid-3"), again, "job-3/uid-3", "", inputs(0), cr, &log); code != 0 || err != nil || res.Created != 0 || res.Existed != 2 {
		t.Fatalf("a further run: exit %d, %v, %+v", code, err, res)
	}
}

// Every kept-only record the import makes is one the reconciler it ships
// with holds, so the apply guard passes for each; and a record the
// reconciler wouldn't hold is refused before anything is written.
func TestTheApplyGuardWritesOnlyARecordTheReconcilerHolds(t *testing.T) {
	dir := t.TempDir()
	writeProfile(t, dir, "ops", string(jobsFileOf(
		withField(userJob, "script", `"run.sh"`),
		withField(withField(userJob, "id", `"two"`), "schedule", `{"kind":"interval","minutes":5}`),
	)))
	cr := &fakeCreator{made: map[string]bool{}}
	var out bytes.Buffer
	code, res := Run(context.Background(), dir, inputs(0), "", cr, &out)
	if code != 0 || len(res.StoreOnly) != 2 || strings.Contains(out.String(), keptNotHeld) {
		t.Fatalf("exit %d, kept %v:\n%s", code, res.StoreOnly, out.String())
	}

	held := heldByReconciler
	t.Cleanup(func() { heldByReconciler = held })
	heldByReconciler = func(*agentv1alpha1.AgentSchedule) string { return "" }
	cr = &fakeCreator{made: map[string]bool{}}
	out.Reset()
	code, res = Run(context.Background(), dir, inputs(0), "", cr, &out)
	if code != 1 || res.Failed != 2 || len(cr.order) != 0 || !strings.Contains(out.String(), keptNotHeld) {
		t.Fatalf("not held: exit %d, failed %d, writes %v:\n%s", code, res.Failed, cr.order, out.String())
	}
}

// The operator's log reaches the cluster's log store, so it never carries a
// delivery target's chat, DM or thread id, nor a value the API server echoes
// when it refuses an object: only the platform and the field names.
func TestTheOperatorsLogCarriesNoChatIDs(t *testing.T) {
	dir := t.TempDir()
	job := withField(withField(userJob, "deliver", `"slack:C0SECRET1:T9SECRET2"`), "failure_deliver", `"google_chat:spaces/XSECRET3"`)
	refused := withField(withField(userJob, "id", `"two"`), "deliver", `"slack:C0SECRET4"`)
	writeProfile(t, dir, "ops", string(jobsFileOf(job, refused)))
	invalid := apierrors.NewInvalid(schema.GroupKind{Group: "kubeagents.x-k8s.io", Kind: "AgentSchedule"}, scheduleName("ops", "two"),
		field.ErrorList{field.Invalid(field.NewPath("spec", "prompt"), "C0SECRET5", "bad")})
	cr := &fakeCreator{made: map[string]bool{}, invalidErr: invalid, invalid: scheduleName("ops", "two")}
	var out bytes.Buffer
	Run(context.Background(), dir, inputs(0), "", cr, &out)
	for _, id := range []string{"C0SECRET1", "T9SECRET2", "XSECRET3", "C0SECRET4", "C0SECRET5"} {
		if strings.Contains(out.String(), id) {
			t.Errorf("the log carries %s:\n%s", id, out.String())
		}
	}
	if !strings.Contains(out.String(), "slack:<id>") || !strings.Contains(out.String(), "google_chat:<id>") || !strings.Contains(out.String(), "invalid spec.prompt") {
		t.Errorf("the log lost the platform or the field:\n%s", out.String())
	}
}

// Directories the Job couldn't list are counted in the Result and the log.
func TestUnlistedProfilesAreCounted(t *testing.T) {
	cr := &fakeCreator{made: map[string]bool{}}
	var out bytes.Buffer
	code, res := Apply(context.Background(), Snapshot{Version: SnapshotVersion, Profiles: []SnapshotProfile{}, Unlisted: 3}, "", inputs(0), cr, &out)
	if code != 0 || res.Unlisted != 3 || !strings.Contains(out.String(), "3 profile directories not listed") {
		t.Errorf("exit %d, unlisted %d:\n%s", code, res.Unlisted, out.String())
	}
}

// The header is bound into the associated data, as the run is: a body sealed
// for the same key and run but under other associated data (another
// version's sealer) doesn't open as this version.
func TestTheHeaderIsBoundIntoTheSeal(t *testing.T) {
	key, _ := NewSealKey()
	eph, _ := ecdh.X25519().GenerateKey(rand.Reader)
	shared, err := eph.ECDH(key.PublicKey())
	if err != nil {
		t.Fatal(err)
	}
	aead, err := sealAEAD(shared, eph.PublicKey().Bytes(), key.PublicKey().Bytes())
	if err != nil {
		t.Fatal(err)
	}
	nonce := make([]byte, sealNonceLen)
	body := append(append(eph.PublicKey().Bytes(), nonce...), aead.Seal(nil, nonce, []byte(`{"version":1,"profiles":[]}`), []byte("\x00job/uid"))...)
	line := sealedHeader + " " + base64.StdEncoding.EncodeToString(body) + "\n"
	if _, err := Open(strings.NewReader(line), key, "job/uid"); !errors.Is(err, ErrSealedOutput) {
		t.Fatalf("a body sealed without the header opened: %v", err)
	}
}

// Every part of the sealed body is authenticated: a changed ephemeral key or
// nonce doesn't open, and a low-order ephemeral key fails the key agreement.
// A low-order key given to the Job makes it print nothing.
func TestEveryPartOfTheSealIsChecked(t *testing.T) {
	key, _ := NewSealKey()
	line, err := Seal([]byte(`{"version":1,"profiles":[]}`), key.PublicKey(), "job/r1")
	if err != nil {
		t.Fatal(err)
	}
	body, err := base64.StdEncoding.DecodeString(strings.TrimSpace(strings.TrimPrefix(string(line), sealedHeader+" ")))
	if err != nil {
		t.Fatal(err)
	}
	reseal := func(b []byte) string { return sealedHeader + " " + base64.StdEncoding.EncodeToString(b) + "\n" }
	lowOrder := make([]byte, sealKeyLen) // the all-zero point
	for name, b := range map[string][]byte{
		"ephemeral key changed": func() []byte { c := bytes.Clone(body); c[3] ^= 0x01; return c }(),
		"nonce changed":         func() []byte { c := bytes.Clone(body); c[sealKeyLen+2] ^= 0x01; return c }(),
		"low-order key":         append(bytes.Clone(lowOrder), body[sealKeyLen:]...),
	} {
		if _, err := Open(strings.NewReader(reseal(b)), key, "job/r1"); !errors.Is(err, ErrSealedOutput) {
			t.Errorf("%s: opened, or the wrong error: %v", name, err)
		}
	}
	var out bytes.Buffer
	if code := Main(context.Background(), []string{"-profiles-dir", t.TempDir(), "-seal-to", base64.StdEncoding.EncodeToString(lowOrder), "-run", "job/r1"}, &out); code == 0 || out.Len() != 0 {
		t.Errorf("a low-order key: exit %d, %d bytes printed; want a failure and nothing", code, out.Len())
	}
}
