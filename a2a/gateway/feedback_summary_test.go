package gateway

import (
	"context"
	"encoding/json"
	"errors"
	"fmt"
	"net/http"
	"net/http/httptest"
	"os"
	"path/filepath"
	"strings"
	"testing"
	"time"

	"k8s.io/client-go/discovery"
	"k8s.io/client-go/rest"

	"github.com/gke-labs/kube-agents/a2a/lib/feedbacksummary"
)

var summaryNow = time.Date(2026, 10, 21, 12, 0, 0, 0, time.UTC)

// summaryCR is lib/feedbacksummary's PlatformAgent fixture, the one its own
// tests and the web console's render, so the three doors are held to one
// install.
func summaryCR() map[string]any {
	raw, err := os.ReadFile(filepath.Join("..", "lib", "feedbacksummary", "testdata", "platformagent.json"))
	if err != nil {
		panic(err)
	}
	var cr map[string]any
	if err := json.Unmarshal(raw, &cr); err != nil {
		panic(err)
	}
	return cr
}

func summaryRecords() []*SessionRecord {
	ago := func(d time.Duration) time.Time { return summaryNow.Add(-d) }
	return []*SessionRecord{
		// The ordinary relay path leaves no end marker on a TaskRef (only the
		// heal path sets TerminalObserved): what tells a running task from an
		// ended one is the record's ActiveTask.
		{Key: "a", ActiveTask: &ActiveTask{TaskID: "t4"}, Tasks: []TaskRef{
			{ID: "t1", StartedAt: ago(10 * time.Minute)},
			{ID: "t2", StartedAt: ago(time.Hour), TerminalObserved: true}, // healed: ended all the same
			{ID: "t3", StartedAt: ago(2 * time.Hour), Canceled: true},
			{ID: "t4", StartedAt: ago(2 * time.Minute)},
		}},
		// A schedule's record: its runs are cron.
		{Key: "trigger:schedule/kubeagents-system/fleet-audit", Tasks: []TaskRef{
			{ID: "t5", StartedAt: ago(3 * 24 * time.Hour)},
			{ID: "t6", StartedAt: ago(30 * 24 * time.Hour)}, // outside the window
			{ID: "t7"}, // never started: not counted
		}},
		// A stop already sent: ActiveTask stays until the executor confirms,
		// detached, and the TaskRef carries Canceled. Cancelled, not active.
		// An event trigger's run, a record of its own: event.
		{Key: "trigger:event-watcher/k8s-event/evt-1", ActiveTask: &ActiveTask{TaskID: "t8", Detached: true}, Tasks: []TaskRef{
			{ID: "t8", StartedAt: ago(5 * time.Minute), Canceled: true},
		}},
	}
}

// rollup runs the shipped fold over a slice, as the gateway runs it over the
// bucket's watch stream.
func rollup(t *testing.T, records []*SessionRecord, now time.Time, window time.Duration) feedbacksummary.TaskRollup {
	t.Helper()
	got, err := rollupRecords(func(fn func(*SessionRecord)) error {
		for _, rec := range records {
			fn(rec)
		}
		return nil
	}, now, window)
	if err != nil {
		t.Fatal(err)
	}
	return got
}

func TestRollupRecordsBucketsByRecordStateWithinTheWindow(t *testing.T) {
	got := rollup(t, summaryRecords(), summaryNow, feedbacksummary.DefaultWindow)
	want := feedbacksummary.TaskRollup{Total: 6, Ended: 3, Cancelled: 2, Active: 1, Cron: 1, Event: 1, Chat: 4}
	if got != want {
		t.Fatalf("rollupRecords = %+v, want %+v", got, want)
	}
}

// TestRollupRecordsSplitsByTheRecordsTrigger: the record's key is the trigger;
// a key that only looks like a trigger's is a conversation's.
func TestRollupRecordsSplitsByTheRecordsTrigger(t *testing.T) {
	started := []TaskRef{{ID: "t1", StartedAt: summaryNow.Add(-time.Minute)}}
	for key, want := range map[string]feedbacksummary.TaskRollup{
		"trigger:schedule/ns/audit":     {Total: 1, Ended: 1, Cron: 1},
		"trigger:stall-watch/stall/k-1": {Total: 1, Ended: 1, Event: 1},
		"discord:g1/thread-1":           {Total: 1, Ended: 1, Chat: 1},
		"a2a-ctx-1":                     {Total: 1, Ended: 1, Chat: 1},
		"schedule/ns/audit":             {Total: 1, Ended: 1, Chat: 1},
		"trigger:schedulex/ns/audit":    {Total: 1, Ended: 1, Event: 1},
	} {
		if got := rollup(t, []*SessionRecord{{Key: key, Tasks: started}}, summaryNow, feedbacksummary.DefaultWindow); got != want {
			t.Errorf("key %q: rollupRecords = %+v, want %+v", key, got, want)
		}
	}
}

func TestRollupRecordsDropsATaskOutsideAShorterWindow(t *testing.T) {
	// t5 started three days ago: a two-day window drops it.
	got := rollup(t, summaryRecords(), summaryNow, 2*24*time.Hour)
	if want := (feedbacksummary.TaskRollup{Total: 5, Ended: 2, Cancelled: 2, Active: 1, Event: 1, Chat: 4}); got != want {
		t.Fatalf("rollupRecords(2d) = %+v, want %+v", got, want)
	}
}

// TestServerVersionReadsUnderTheContext: the /version read ends at the
// context's deadline on a server that accepts and never answers, and parses
// the gitVersion when one does.
func TestServerVersionReadsUnderTheContext(t *testing.T) {
	stall := make(chan struct{})
	srv := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		if r.URL.Path != serverVersionPath {
			http.NotFound(w, r)
			return
		}
		if r.Header.Get("X-Stall") == "" {
			_, _ = w.Write([]byte(`{"gitVersion":"v1.33.4-gke.1234000"}`))
			return
		}
		<-stall
	}))
	defer srv.Close()
	defer close(stall)
	disc, err := discovery.NewDiscoveryClientForConfig(&rest.Config{Host: srv.URL})
	if err != nil {
		t.Fatal(err)
	}
	src := &k8sUsageSource{disc: disc}
	got, err := src.ServerVersion(context.Background())
	if err != nil || got != "v1.33.4-gke.1234000" {
		t.Fatalf("ServerVersion = %q, %v", got, err)
	}
	stalled, err := discovery.NewDiscoveryClientForConfig(&rest.Config{Host: srv.URL, WrapTransport: func(rt http.RoundTripper) http.RoundTripper {
		return roundTripperFunc(func(r *http.Request) (*http.Response, error) {
			r.Header.Set("X-Stall", "1")
			return rt.RoundTrip(r)
		})
	}})
	if err != nil {
		t.Fatal(err)
	}
	ctx, cancel := context.WithTimeout(context.Background(), 200*time.Millisecond)
	defer cancel()
	start := time.Now()
	if _, err := (&k8sUsageSource{disc: stalled}).ServerVersion(ctx); err == nil {
		t.Fatal("a stalled /version must fail at the deadline, not succeed")
	}
	if waited := time.Since(start); waited > 5*time.Second {
		t.Fatalf("the stalled read held for %v past a 200ms deadline", waited)
	}
}

type roundTripperFunc func(*http.Request) (*http.Response, error)

func (f roundTripperFunc) RoundTrip(r *http.Request) (*http.Response, error) { return f(r) }

type fakeUsageSource struct {
	cr      map[string]any
	version string
	err     error
}

func (f fakeUsageSource) PlatformAgent(context.Context) (map[string]any, error) {
	return f.cr, f.err
}

func (f fakeUsageSource) ServerVersion(context.Context) (string, error) { return f.version, nil }

// TestFeedbackSummaryPostsTheBlockAndStartsNoTask: "/feedback summary" is the
// gateway's own answer, like the bare form: one fenced block, no task, no
// change to the conversation's state.
func TestFeedbackSummaryPostsTheBlockAndStartsNoTask(t *testing.T) {
	t.Parallel()
	r := startRig(t)
	r.g.usage = fakeUsageSource{cr: summaryCR(), version: "v1.33.4-gke.1234000"}
	conv := "discord:g1/thread-fbs1"
	sessionRigTurn(r, conv, "fbs-100", "/feedback summary")
	waitFor(t, "summary", postedContaining(r, feedbacksummary.Title))
	if !postedContaining(r, "toolExecutionsTotal: 19127")() {
		t.Fatal("the block must carry the usage counters")
	}
	// The tasks line is the live scan of the rig's bucket under the rig's
	// SessionTTL, which this turn added nothing to.
	if line := fmt.Sprintf("gateway tasks (%d days): 0", int(feedbacksummary.Window(r.g.cfg.SessionTTL).Hours())/hoursPerDay); !postedContaining(r, line)() {
		t.Fatalf("the block must carry %q from the record scan", line)
	}
	if postedContaining(r, "prod-eu-1")() || postedContaining(r, "kubeagents-system")() {
		t.Fatal("the block named an identifier of the install")
	}
	if n := len(inSubjectEnvelopes(t, r.url, "platform")); n != 0 {
		t.Fatalf("/feedback summary submitted %d envelope(s); it must submit none", n)
	}
	if rec, _ := r.g.reg.Get(context.Background(), conv); rec != nil && rec.ActiveTask != nil {
		t.Fatalf("/feedback summary left an active task: %+v", rec.ActiveTask)
	}
}

// TestBareFeedbackNoticeNamesTheSummary: the bare notice is the one place in
// chat that lists what /feedback does, so it names the summary form.
func TestBareFeedbackNoticeNamesTheSummary(t *testing.T) {
	if !strings.Contains(feedbackCommandNotice, "/feedback summary") {
		t.Fatalf("the bare /feedback notice does not name /feedback summary:\n%s", feedbackCommandNotice)
	}
}

func TestFeedbackSummaryRefusesALeakAndSaysWhyWithoutNamingIt(t *testing.T) {
	r := startRig(t)
	cr := summaryCR()
	// A status whose interface list carries the cluster's name: the one
	// dynamic field a leak could ride into the block.
	cr["status"].(map[string]any)["usage"].(map[string]any)["activeInterfaces"] = []any{"slack", "prod-eu-1"}
	r.g.usage = fakeUsageSource{cr: cr, version: "v1"}
	conv := "discord:g1/thread-fbs2"
	sessionRigTurn(r, conv, "fbs-110", "/feedback summary")
	waitFor(t, "refusal", postedContaining(r, feedbacksummary.RefusedNotice))
	if postedContaining(r, feedbacksummary.Title)() {
		t.Fatal("the block was posted although it named an identifier")
	}
}

// TestFeedbackSummaryDoesNotRefuseAModelSegmentEqualToTheClusterName: the
// model line is printed by design, so a deployment name that carries a spec
// identifier as a segment does not stop the block.
func TestFeedbackSummaryDoesNotRefuseAModelSegmentEqualToTheClusterName(t *testing.T) {
	r := startRig(t)
	cr := summaryCR()
	cr["status"].(map[string]any)["inference"] = map[string]any{"provider": "hosted_vllm", "model": "prod-eu-1/llama-8b"}
	r.g.usage = fakeUsageSource{cr: cr, version: "v1"}
	conv := "discord:g1/thread-fbs4"
	sessionRigTurn(r, conv, "fbs-130", "/feedback summary")
	waitFor(t, "summary", postedContaining(r, feedbacksummary.Title))
	if !postedContaining(r, "  model: hosted_vllm/prod-eu-1/llama-8b")() {
		t.Fatal("the block must carry the model line from status.inference")
	}
	if postedContaining(r, feedbacksummary.RefusedNotice)() {
		t.Fatal("the model line must not be the reason a block is refused")
	}
}

func TestFeedbackSummaryUnavailableWhenTheResourceCannotBeRead(t *testing.T) {
	t.Parallel()
	r := startRig(t)
	r.g.usage = fakeUsageSource{err: errors.New("platformagents.kubeagents.x-k8s.io is forbidden")}
	conv := "discord:g1/thread-fbs3"
	sessionRigTurn(r, conv, "fbs-120", "/feedback summary")
	waitFor(t, "unavailable", postedContaining(r, feedbacksummary.UnavailableNotice))
	if postedContaining(r, "forbidden")() {
		t.Fatal("the error text reached chat")
	}
	if n := len(inSubjectEnvelopes(t, r.url, "platform")); n != 0 {
		t.Fatalf("submitted %d envelope(s); it must submit none", n)
	}
}
