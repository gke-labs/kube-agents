package taskgate

import (
	"bytes"
	"crypto/sha256"
	"encoding/hex"
	"errors"
	"log/slog"
	"os"
	"path/filepath"
	"slices"
	"strings"
	"testing"
	"time"

	"github.com/prometheus/client_golang/prometheus"
	dto "github.com/prometheus/client_model/go"
)

// identityFile is a temp file holding content, and its path.
func identityFile(t *testing.T, content string) string {
	t.Helper()
	path := filepath.Join(t.TempDir(), "identities.json")
	writeIdentityFile(t, path, content)
	return path
}

// writeIdentityFile rewrites path with content and moves its modification time on, so the
// change is seen even when the size is the same and the clock has not ticked.
func writeIdentityFile(t *testing.T, path, content string) {
	t.Helper()
	var later time.Time
	if fi, err := os.Stat(path); err == nil {
		later = fi.ModTime().Add(time.Second)
	} else {
		later = time.Now()
	}
	if err := os.WriteFile(path, []byte(content), 0o600); err != nil {
		t.Fatalf("write %s: %v", path, err)
	}
	if err := os.Chtimes(path, later, later); err != nil {
		t.Fatalf("chtimes %s: %v", path, err)
	}
}

func generationOf(content string) string {
	sum := sha256.Sum256([]byte(content))
	return hex.EncodeToString(sum[:])
}

// gateMetrics reads f's collectors: the generations the info gauge is set to 1 for, and the
// reload failure count.
func gateMetrics(t *testing.T, f *FileIdentities) ([]string, float64) {
	t.Helper()
	reg := prometheus.NewPedanticRegistry()
	for _, c := range f.Collectors() {
		if err := reg.Register(c); err != nil {
			t.Fatalf("register: %v", err)
		}
	}
	families, err := reg.Gather()
	if err != nil {
		t.Fatalf("gather: %v", err)
	}
	var generations []string
	var failures float64
	for _, fam := range families {
		for _, m := range fam.GetMetric() {
			switch fam.GetName() {
			case gateInfoMetric:
				if m.GetGauge().GetValue() == 1 {
					generations = append(generations, labelValue(m, gateGenerationKey))
				}
			case gateReloadFailures:
				failures = m.GetCounter().GetValue()
			}
		}
	}
	return generations, failures
}

func labelValue(m *dto.Metric, name string) string {
	for _, l := range m.GetLabel() {
		if l.GetName() == name {
			return l.GetValue()
		}
	}
	return ""
}

func entryFor(users ...string) string {
	parts := make([]string, 0, len(users))
	for _, u := range users {
		parts = append(parts, `"`+u+`": `+testEntry)
	}
	return "{" + strings.Join(parts, ", ") + "}"
}

// A reload admits a worker the new map names and revokes one it drops: the callers, the
// gate's lookup and the generation all follow the file.
func TestFileIdentitiesFollowTheFile(t *testing.T) {
	first := entryFor(testWorker)
	path := identityFile(t, first)
	f := NewFileIdentities(path, time.Hour, slog.New(slog.DiscardHandler))

	if _, worker, _ := f.Live().lookup(testWorker); !worker {
		t.Fatal("the worker in the file at startup is not a worker")
	}
	if !f.Callers().Has(testWorker) || f.Callers().Has(testSecondUser) {
		t.Errorf("callers = %v, want only %s", f.Callers().List(), testWorker)
	}
	if got := f.Live().Generation(); got != generationOf(first) {
		t.Errorf("generation = %q, want the file's hash %q", got, generationOf(first))
	}
	if gens, failures := gateMetrics(t, f); !slices.Equal(gens, []string{generationOf(first)}) || failures != 0 {
		t.Errorf("metrics: generations %v failures %v, want [%s] and 0", gens, failures, generationOf(first))
	}

	second := entryFor(testSecondUser)
	writeIdentityFile(t, path, second)
	f.check()

	if _, worker, revoked := f.Live().lookup(testWorker); worker || !revoked {
		t.Errorf("the dropped worker: worker=%v revoked=%v, want a revoked non-worker", worker, revoked)
	}
	if _, worker, revoked := f.Live().lookup(testSecondUser); !worker || revoked {
		t.Errorf("the added worker: worker=%v revoked=%v, want a worker", worker, revoked)
	}
	if _, worker, revoked := f.Live().lookup(testNonWorker); worker || revoked {
		t.Errorf("a caller no map named: worker=%v revoked=%v, want neither", worker, revoked)
	}
	if got := f.Callers().List(); !slices.Equal(got, []string{testSecondUser}) {
		t.Errorf("callers = %v, want [%s]", got, testSecondUser)
	}
	if gens, _ := gateMetrics(t, f); !slices.Equal(gens, []string{generationOf(second)}) {
		t.Errorf("generations = %v, want only the new one: the old label must go", gens)
	}

	// A later map that names the dropped worker again admits it.
	third := entryFor(testWorker, testSecondUser)
	writeIdentityFile(t, path, third)
	f.check()
	if _, worker, revoked := f.Live().lookup(testWorker); !worker || revoked {
		t.Errorf("the re-added worker: worker=%v revoked=%v, want a worker", worker, revoked)
	}
}

// A worker whose profile or tier a reload changes has its streams closed, as one removed
// does, but stays a worker under the new entry.
func TestFileIdentitiesChangedEntryIsRevokedNotRemoved(t *testing.T) {
	path := identityFile(t, `{"`+testWorker+`": {"profile": "a", "tier": "b"}}`)
	f := NewFileIdentities(path, time.Hour, slog.New(slog.DiscardHandler))
	changed := f.live.publish(map[string]Identity{testWorker: {Profile: "a", Tier: "c"}}, "g2")
	if _, hit := changed[testWorker]; !hit || len(changed) != 1 {
		t.Errorf("changed = %v, want only %s", changed, testWorker)
	}
	id, worker, revoked := f.Live().lookup(testWorker)
	if !worker || revoked || id.Tier != "c" {
		t.Errorf("lookup = %v worker=%v revoked=%v, want the new tier as a worker", id, worker, revoked)
	}
	if changed := f.live.publish(map[string]Identity{testWorker: {Profile: "a", Tier: "c"}}, "g3"); len(changed) != 0 {
		t.Errorf("an unchanged entry was reported changed: %v", changed)
	}
}

// Two different bad files that fail with the same error are two failures, as in the broker:
// a failure is keyed on the bytes and the error, not the error alone.
func TestFileIdentitiesSameErrorDifferentBytesCountsTwice(t *testing.T) {
	path := identityFile(t, entryFor(testWorker))
	f := NewFileIdentities(path, time.Hour, slog.New(slog.DiscardHandler))
	writeIdentityFile(t, path, "")
	f.check()
	f.check()
	if _, failures := gateMetrics(t, f); failures != 1 {
		t.Fatalf("failures = %v, want 1 for one blank file checked twice", failures)
	}
	writeIdentityFile(t, path, "  \n")
	f.check()
	if _, failures := gateMetrics(t, f); failures != 2 {
		t.Errorf("failures = %v, want 2: a second, different blank file fails with the same error but is a new failure", failures)
	}
}

// A stat failure that clears with the file unchanged (a symlink restored to the same
// target) re-arms the failure count, so the next outage is counted again.
func TestFileIdentitiesRecoveryToTheSameFileRearmsTheFailureCount(t *testing.T) {
	dir := t.TempDir()
	target := filepath.Join(dir, "target.json")
	writeIdentityFile(t, target, entryFor(testWorker))
	link := filepath.Join(dir, "identities.json")
	if err := os.Symlink(target, link); err != nil {
		t.Fatalf("symlink: %v", err)
	}
	f := NewFileIdentities(link, time.Hour, slog.New(slog.DiscardHandler))
	if !f.Callers().Has(testWorker) {
		t.Fatal("the map behind the link did not load")
	}
	outage := func(want float64) {
		t.Helper()
		if err := os.Remove(link); err != nil {
			t.Fatalf("remove link: %v", err)
		}
		f.check()
		f.check()
		if _, failures := gateMetrics(t, f); failures != want {
			t.Errorf("failures = %v, want %v", failures, want)
		}
		if err := os.Symlink(target, link); err != nil {
			t.Fatalf("restore link: %v", err)
		}
		f.check()
	}
	outage(1)
	outage(2)
	if !f.Callers().Has(testWorker) {
		t.Error("the worker is gone after the link came back")
	}
}

// A file that can't be parsed keeps the last good map and its generation, and is counted
// once however often it is checked; the next good file loads.
func TestFileIdentitiesBadFileKeepsTheLastGoodMap(t *testing.T) {
	good := entryFor(testWorker)
	path := identityFile(t, good)
	var logs bytes.Buffer
	f := NewFileIdentities(path, time.Hour, slog.New(slog.NewJSONHandler(&logs, nil)))

	writeIdentityFile(t, path, `{"`+testSecondUser+`": {"profile": ""}}`)
	f.check()
	f.check()
	if _, worker, _ := f.Live().lookup(testWorker); !worker {
		t.Error("a bad file took the last good map's worker away")
	}
	if f.Callers().Has(testSecondUser) {
		t.Error("a bad file's worker reached the callers")
	}
	gens, failures := gateMetrics(t, f)
	if !slices.Equal(gens, []string{generationOf(good)}) {
		t.Errorf("generations = %v, want the last good map's: a bad file must never read as loaded", gens)
	}
	if failures != 1 {
		t.Errorf("failures = %v, want 1 for one bad file checked twice", failures)
	}
	if !strings.Contains(logs.String(), reloadFailedMessage) {
		t.Errorf("no failure logged: %s", logs.String())
	}

	writeIdentityFile(t, path, "not json")
	f.check()
	if _, failures := gateMetrics(t, f); failures != 2 {
		t.Errorf("failures = %v, want 2 after a second, different bad file", failures)
	}

	// A file deleted under the proxy keeps the map too.
	if err := os.Remove(path); err != nil {
		t.Fatal(err)
	}
	f.check()
	if _, worker, _ := f.Live().lookup(testWorker); !worker {
		t.Error("a deleted file took the last good map's worker away")
	}

	next := entryFor(testSecondUser)
	writeIdentityFile(t, path, next)
	f.check()
	if got := f.Live().Generation(); got != generationOf(next) {
		t.Errorf("generation = %q, want the next good file's", got)
	}
	if _, worker, _ := f.Live().lookup(testSecondUser); !worker {
		t.Error("the next good file did not load")
	}
}

// A file missing at startup leaves the gate on with no workers and an empty generation, and
// is loaded when it appears.
func TestFileIdentitiesMissingAtStartup(t *testing.T) {
	path := filepath.Join(t.TempDir(), "identities.json")
	f := NewFileIdentities(path, time.Hour, slog.New(slog.DiscardHandler))
	if got := f.Live().workers(); len(got) != 0 {
		t.Errorf("workers = %v, want none", got)
	}
	if len(f.Callers().List()) != 0 {
		t.Errorf("callers = %v, want none", f.Callers().List())
	}
	gens, failures := gateMetrics(t, f)
	if !slices.Equal(gens, []string{""}) || failures != 1 {
		t.Errorf("metrics: generations %v failures %v, want [\"\"] and 1", gens, failures)
	}
	f.check()
	if _, failures := gateMetrics(t, f); failures != 1 {
		t.Errorf("failures = %v, want a persisting missing file counted once", failures)
	}

	content := entryFor(testWorker)
	writeIdentityFile(t, path, content)
	f.check()
	if _, worker, _ := f.Live().lookup(testWorker); !worker {
		t.Error("the file that appeared did not load")
	}
	if gens, _ := gateMetrics(t, f); !slices.Equal(gens, []string{generationOf(content)}) {
		t.Errorf("generations = %v, want [%s]", gens, generationOf(content))
	}
}

// Run picks a change up on its own.
func TestFileIdentitiesRunReloads(t *testing.T) {
	path := identityFile(t, entryFor(testWorker))
	f := NewFileIdentities(path, 10*time.Millisecond, slog.New(slog.DiscardHandler))
	ctx := t.Context()
	go f.Run(ctx)
	writeIdentityFile(t, path, entryFor(testSecondUser))
	deadline := time.Now().Add(5 * time.Second)
	for !f.Callers().Has(testSecondUser) {
		if time.Now().After(deadline) {
			t.Fatal("Run never loaded the changed file")
		}
		time.Sleep(10 * time.Millisecond)
	}
}

// The gate refuses a worker a reload took out, instead of passing it as a non-worker, and
// admits it again once a later map names it.
func TestGateRefusesARevokedWorker(t *testing.T) {
	kp, pub := newTestKey(t)
	path := identityFile(t, testIdentityMap)
	f := NewFileIdentities(path, time.Hour, slog.New(slog.DiscardHandler))
	hook := New(Config{Live: f.Live(), SigningKeys: []string{pub}, MaxLifetime: testLifetime},
		slog.New(slog.DiscardHandler), nil)
	credential := mintTest(t, kp, testClaims())

	if err := hook(testAttrs(testWorker, testClusterID, testExtra(), credential)); err != nil {
		t.Fatalf("the worker refused before the reload: %v", err)
	}

	writeIdentityFile(t, path, entryFor(testSecondUser))
	f.check()
	for name, credentials := range map[string][]string{"its credential": {credential}, "no credential": nil} {
		t.Run(name, func(t *testing.T) {
			assertRefused(t, hook(testAttrs(testWorker, testClusterID, testExtra(), credentials...)), ReasonTaskCredential, credentials...)
		})
	}
	if err := hook(testAttrs(testNonWorker, testClusterID, nil)); err != nil {
		t.Errorf("a caller no map named was refused: %v", err)
	}
	cfg := Config{Live: f.Live()}
	if got := cfg.WorkerUsernames(); !slices.Equal(got, []string{testSecondUser}) {
		t.Errorf("WorkerUsernames = %v, want [%s]", got, testSecondUser)
	}

	writeIdentityFile(t, path, testIdentityMap)
	f.check()
	if err := hook(testAttrs(testWorker, testClusterID, testExtra(), credential)); err != nil {
		t.Errorf("the re-added worker refused: %v", err)
	}
}

// With the file set, the gate is on whenever the audience is, IdentitiesEnv is not read,
// and the map is live's.
func TestLoadFileConfig(t *testing.T) {
	live := &LiveIdentities{}
	cfg, err := LoadFileConfig(envOf(map[string]string{
		IdentitiesEnv:      "not even json",
		ProfileAudienceEnv: testAudience,
	}), live)
	if err != nil {
		t.Fatalf("LoadFileConfig: %v (IdentitiesEnv must not be read)", err)
	}
	if cfg == nil || cfg.Live != live || cfg.ProfileAudience != testAudience || cfg.Identities != nil {
		t.Fatalf("cfg = %+v, want the gate on with live and no env map", cfg)
	}
	// The log read rule needs the platform namespace in file mode too.
	if cfg, err := LoadFileConfig(envOf(map[string]string{ProfileAudienceEnv: testAudience, PlatformNamespaceEnv: testPlatformNamespace}), live); err != nil || cfg.PlatformNamespace != testPlatformNamespace {
		t.Errorf("with %s set: cfg %+v err %v, want the platform namespace %q", PlatformNamespaceEnv, cfg, err, testPlatformNamespace)
	}
	// A file with no audience admits no worker: ErrNoProfileAudience, for the binary to report.
	if cfg, err := LoadFileConfig(envOf(map[string]string{IdentitiesEnv: testIdentityMap}), live); cfg != nil || !errors.Is(err, ErrNoProfileAudience) || !strings.Contains(err.Error(), IdentitiesFileEnv) {
		t.Errorf("no audience: cfg %+v err %v, want ErrNoProfileAudience naming %s", cfg, err, IdentitiesFileEnv)
	}
}

// A blank file is a failed load, not a map with no workers: a truncated write or an empty
// Secret key must not revoke every worker. "{}" is how no workers is written.
func TestFileIdentitiesBlankFileIsAFailure(t *testing.T) {
	good := entryFor(testWorker)
	path := identityFile(t, good)
	f := NewFileIdentities(path, time.Hour, slog.New(slog.DiscardHandler))
	for _, blank := range []string{"", " \n\t"} {
		writeIdentityFile(t, path, blank)
		f.check()
		if _, worker, _ := f.Live().lookup(testWorker); !worker {
			t.Errorf("a blank file %q took the last good map's worker away", blank)
		}
		if got := f.Live().Generation(); got != generationOf(good) {
			t.Errorf("a blank file %q moved the generation to %q", blank, got)
		}
	}
	writeIdentityFile(t, path, "{}")
	f.check()
	if _, worker, revoked := f.Live().lookup(testWorker); worker || !revoked {
		t.Errorf("after {}: worker=%v revoked=%v, want the worker revoked", worker, revoked)
	}
	if got := f.Live().Generation(); got != generationOf("{}") {
		t.Errorf("generation = %q, want {}'s", got)
	}
}

// A file that goes back to the bytes the gate runs with clears the failure, so the next
// outage is logged and counted again.
func TestFileIdentitiesRecoveryToTheSameBytesRearmsTheFailureCount(t *testing.T) {
	good := entryFor(testWorker)
	path := identityFile(t, good)
	f := NewFileIdentities(path, time.Hour, slog.New(slog.DiscardHandler))
	for round := 1; round <= 2; round++ {
		if err := os.Remove(path); err != nil {
			t.Fatal(err)
		}
		f.check()
		if _, failures := gateMetrics(t, f); failures != float64(round) {
			t.Fatalf("outage %d: failures = %v, want %d", round, failures, round)
		}
		writeIdentityFile(t, path, good)
		f.check()
	}
}

// A Secret or ConfigMap volume updates by swapping a symlink to a new directory (the
// kubelet's atomic writer); the reload sees it.
func TestFileIdentitiesFollowAVolumeSymlinkSwap(t *testing.T) {
	dir := t.TempDir()
	writeVersion := func(name, content string) {
		t.Helper()
		if err := os.Mkdir(filepath.Join(dir, name), 0o700); err != nil {
			t.Fatal(err)
		}
		if err := os.WriteFile(filepath.Join(dir, name, "identities.json"), []byte(content), 0o600); err != nil {
			t.Fatal(err)
		}
		tmp := filepath.Join(dir, "..data_tmp")
		if err := os.Symlink(name, tmp); err != nil {
			t.Fatal(err)
		}
		if err := os.Rename(tmp, filepath.Join(dir, "..data")); err != nil {
			t.Fatal(err)
		}
	}
	// Same length, so only the swap tells them apart.
	writeVersion("..v1", entryFor(testWorker))
	path := filepath.Join(dir, "identities.json")
	if err := os.Symlink(filepath.Join("..data", "identities.json"), path); err != nil {
		t.Fatal(err)
	}
	f := NewFileIdentities(path, time.Hour, slog.New(slog.DiscardHandler))
	if _, worker, _ := f.Live().lookup(testWorker); !worker {
		t.Fatal("the first version did not load")
	}
	second := strings.Replace(entryFor(testWorker), testWorker, testThirdUser+strings.Repeat("x", len(testWorker)-len(testThirdUser)), 1)
	writeVersion("..v2", second)
	f.check()
	if got := f.Live().Generation(); got != generationOf(second) {
		t.Errorf("generation = %q after the swap, want the second version's", got)
	}
}

// A pinned replica that starts on a file other than its pin's has no map to narrow, so it
// refuses the file, and every worker, until the file holds the pinned map or a pod with the
// new pin replaces it (#8512). The pin is rendered only in rollout fallback, where each map
// change rolls the proxy, so the window is a pod of the old ReplicaSet started mid-roll.
// Nothing is admitted that the operator's map doesn't name.
func TestAPinnedReplicaStartedOnANarrowedFileAdmitsNoWorker(t *testing.T) {
	pinned := entryFor(testWorker, testSecondUser)
	path := identityFile(t, entryFor(testWorker))
	f := NewPinnedFileIdentities(path, generationOf(pinned), time.Hour, slog.New(slog.DiscardHandler))
	for _, user := range []string{testWorker, testSecondUser} {
		if _, worker, _ := f.Live().lookup(user); worker {
			t.Errorf("%s is a worker on a replica that loaded no map", user)
		}
		if f.Callers().Has(user) {
			t.Errorf("%s is a caller on a replica that loaded no map", user)
		}
	}
	if gens, failures := gateMetrics(t, f); !slices.Equal(gens, []string{""}) || failures != 1 {
		t.Errorf("metrics: generations %v failures %v, want no map loaded and 1", gens, failures)
	}
	// The pinned map, once the file holds it, loads as at any start.
	writeIdentityFile(t, path, pinned)
	f.check()
	if _, worker, _ := f.Live().lookup(testSecondUser); !worker {
		t.Error("the pinned map, written to the file, is not loaded")
	}

	// A file that names no worker narrows any map, the empty one included, so it loads.
	empty := identityFile(t, "{}")
	g := NewPinnedFileIdentities(empty, generationOf(pinned), time.Hour, slog.New(slog.DiscardHandler))
	if got := g.Live().Generation(); got != generationOf("{}") {
		t.Errorf("generation = %q, want the empty map's: a file with no worker loads past the pin", got)
	}
}

// With a pin, only a file with that SHA-256 loads: one edited in place of the operator's is
// a bad file, which keeps the map the gate runs with and is counted, and the operator's own
// map loads when it is written back.
func TestPinnedFileIdentitiesLoadOnlyThePinnedMap(t *testing.T) {
	operators := entryFor(testWorker)
	path := identityFile(t, operators)
	f := NewPinnedFileIdentities(path, strings.ToUpper(generationOf(operators)), time.Hour, slog.New(slog.DiscardHandler))
	if got := f.Live().Generation(); got != generationOf(operators) {
		t.Fatalf("generation = %q, want the pinned map's", got)
	}
	writeIdentityFile(t, path, entryFor(testWorker, testSecondUser))
	f.check()
	if f.Callers().Has(testSecondUser) {
		t.Error("an edited file's worker was loaded past the pin")
	}
	if gens, failures := gateMetrics(t, f); !slices.Equal(gens, []string{generationOf(operators)}) || failures != 1 {
		t.Errorf("metrics: generations %v failures %v, want the pinned map's and 1", gens, failures)
	}
	writeIdentityFile(t, path, operators)
	f.check()
	if _, worker, _ := f.Live().lookup(testWorker); !worker {
		t.Error("the operator's map, written back, is not loaded")
	}

	// A map that only takes a worker away loads past the pin, so an unbind is not held
	// to the roll; one that changes a worker's tier does not.
	writeIdentityFile(t, path, `{"`+testWorker+`": {"profile": "a", "tier": "c"}}`)
	f.check()
	if id, _, _ := f.Live().lookup(testWorker); id.Tier == "c" {
		t.Error("a file that re-scopes a worker was loaded past the pin")
	}
	writeIdentityFile(t, path, "{}")
	f.check()
	if _, worker, revoked := f.Live().lookup(testWorker); worker || !revoked {
		t.Errorf("a narrowing file: worker=%v revoked=%v, want the worker revoked past the pin", worker, revoked)
	}

	// A pinned file that is wrong at startup leaves no workers.
	other := identityFile(t, entryFor(testSecondUser))
	g := NewPinnedFileIdentities(other, generationOf(operators), time.Hour, slog.New(slog.DiscardHandler))
	if got := g.Live().workers(); len(got) != 0 {
		t.Errorf("workers = %v, want none from a file the pin refuses", got)
	}
}
