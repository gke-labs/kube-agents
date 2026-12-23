package gateway

import (
	"context"
	"encoding/json"
	"errors"
	"fmt"
	"os"
	"path/filepath"
	"strings"
	"testing"
	"time"
	"unicode/utf8"

	"github.com/nats-io/nats.go/jetstream"
	"k8s.io/apimachinery/pkg/apis/meta/v1/unstructured"
	"sigs.k8s.io/yaml"

	"github.com/gke-labs/kube-agents/a2a/lib"
	"github.com/gke-labs/kube-agents/a2a/lib/chatmsg"
)

type fakeScheduleLister struct {
	isSynced bool
	items    []*unstructured.Unstructured
}

func (f fakeScheduleLister) synced() bool                           { return f.isSynced }
func (f fakeScheduleLister) get(string) (scheduleView, bool)        { return scheduleView{}, false }
func (f fakeScheduleLister) settled(string, string, time.Time) bool { return true }
func (f fakeScheduleLister) list() []*unstructured.Unstructured     { return f.items }

func fastPathTestSchedule(name, cronExpr string, suspend bool, origin, createdBackend, createdSubject, lastOutcome string, lastDone, nextRun time.Time, activeTask string) *unstructured.Unstructured {
	labels := map[string]any{}
	annotations := map[string]any{}
	var owners []any
	switch origin {
	case lib.TriggerOriginBuiltin:
		labels[agentScheduleOriginLabel] = lib.TriggerOriginBuiltin
		owners = []any{map[string]any{
			"apiVersion": agentScheduleOwnerAPIGroup + "/v1alpha1",
			"kind":       agentScheduleOwnerKind,
			"name":       "platform-agent",
			"controller": true,
		}}
	case lib.TriggerOriginMigrated:
		labels[agentScheduleMigratedFromLabel] = "hermes-cron"
		annotations[agentScheduleMigratedJobIDAnnotation] = "job-" + name
	case lib.TriggerOriginUser:
		annotations[agentScheduleCreatedByBackendAnnotation] = createdBackend
		annotations[agentScheduleCreatedBySubjectAnnotation] = createdSubject
	}
	status := map[string]any{}
	if lastOutcome != "" {
		status["lastOutcome"] = lastOutcome
	}
	if !lastDone.IsZero() {
		status["lastCompletionTime"] = lastDone.UTC().Format(time.RFC3339)
	}
	if !nextRun.IsZero() {
		status["nextScheduleTime"] = nextRun.UTC().Format(time.RFC3339)
	}
	if activeTask != "" {
		status["activeTaskID"] = activeTask
		status["activeTaskStartedAt"] = lastDone.UTC().Format(time.RFC3339)
	}
	meta := map[string]any{
		"name":        name,
		"namespace":   "kubeagents-system",
		"labels":      labels,
		"annotations": annotations,
	}
	if len(owners) > 0 {
		meta["ownerReferences"] = owners
	}
	return &unstructured.Unstructured{
		Object: map[string]any{
			"apiVersion": "kubeagents.x-k8s.io/v1alpha1",
			"kind":       "AgentSchedule",
			"metadata":   meta,
			"spec": map[string]any{
				"schedule": cronExpr,
				"suspend":  suspend,
				"profileRef": map[string]any{
					"name": "fleet-audit",
				},
			},
			"status": status,
		},
	}
}

func fastPathScopeDoc(t *testing.T, decl *scopeDeclaration, now time.Time, clusters map[string]any) string {
	t.Helper()
	stamp := now.UTC().Format(time.RFC3339)
	doc := map[string]any{
		"v":                1,
		"resolvedAt":       stamp,
		"memberHash":       memberHash(decl),
		"state":            "ok",
		"excludedProjects": []string{},
		"projects":         []any{},
	}
	if clusters != nil {
		doc["clusters"] = clusters
	}
	raw, err := json.Marshal(doc)
	if err != nil {
		t.Fatal(err)
	}
	return string(raw)
}

func TestMatchFastPath(t *testing.T) {
	t.Parallel()
	matched := map[string]struct {
		kind  string
		slash bool
	}{
		// Bare slash commands
		"/version":     {fastPathVersion, true},
		"  /VERSION ":  {fastPathVersion, true},
		"/model":       {fastPathModel, true},
		"/clusters":    {fastPathClusters, true},
		"/schedules":   {fastPathSchedules, true},
		"/overnight":   {fastPathOvernight, true},
		"/Overnight\n": {fastPathOvernight, true},

		// Natural-language single-intent queries (including benchmark prompts q02-q05, q08)
		"what version of kube agents":                  {fastPathVersion, false},
		"What version of kube-agents are you running?": {fastPathVersion, false},
		"what is model-default":                        {fastPathModel, false},
		"What's the default model?":                    {fastPathModel, false},
		"What clusters are you running?":               {fastPathClusters, false},
		"What clusters are you monitoring":             {fastPathClusters, false},
		"what clusters are you managing?":              {fastPathClusters, false},
		"what clusters are you watching?":              {fastPathClusters, false},
		"What schedules are running?":                  {fastPathSchedules, false},
		"list schedules":                               {fastPathSchedules, false},
		"Overnight crons":                              {fastPathOvernightCrons, false},
		"what crons ran overnight?":                    {fastPathOvernightCrons, false},
		"what happened overnight?":                     {fastPathOvernight, false},
		"overnight summary":                            {fastPathOvernight, false},
	}
	for input, want := range matched {
		gotKind, gotSlash := matchFastPath(input, false)
		if gotKind != want.kind || gotSlash != want.slash {
			t.Errorf("matchFastPath(%q, false) = (%q, %v), want (%q, %v)", input, gotKind, gotSlash, want.kind, want.slash)
		}
		// While a task is running, only bare slash commands match; natural
		// language must fall through to steering.
		activeKind, activeSlash := matchFastPath(input, true)
		if want.slash {
			if activeKind != want.kind || !activeSlash {
				t.Errorf("matchFastPath(%q, true) = (%q, %v), want (%q, true)", input, activeKind, activeSlash, want.kind)
			}
		} else if activeKind != "" {
			t.Errorf("matchFastPath(%q, true) = (%q, %v), want empty while active task runs", input, activeKind, activeSlash)
		}
	}

	// Compound questions, actions, bare single words, and existing eval prompts
	// must NEVER match the fast-path.
	never := []string{
		"",
		"hi how are you",
		"Install the latest version",
		"create a github issue for latency",
		"are you managing any clusters now? any unhealthy ones?",
		"what version of kube-agents are you running and upgrade it",
		"what clusters are you managing and why is prod failing?",
		"what schedules are running; pause the drift one",
		"what alerts fired overnight? I want what the agent recorded, not a fresh look at the clusters.",
		"What model and provider are you currently running on?",
		"Which GKE clusters are we running in this project right now? Give me the list.",
		"How many GKE clusters are in my fleet right now, and what versions are they running?",
		"Which GKE clusters can you see, and is anything unhealthy?",
		"What GCP projects are currently in your scope?",
		"clusters",
		"schedules",
		"overnight",
		"version",
		"model",
		"/version upgrade",
		"/clusters prod",
		"/schedules pause audit",
		"/overnight alerts",
		"what clusters are you running?\nplease check pods too",
	}
	for _, input := range never {
		if k, s := matchFastPath(input, false); k != "" {
			t.Errorf("matchFastPath(%q, false) = (%q, %v), want no match", input, k, s)
		}
	}
}

func TestFastPathNeverMatchesBenchTasks(t *testing.T) {
	t.Parallel()
	files, err := filepath.Glob(filepath.Join("..", "..", "bench", "tasks", "*", "task.yaml"))
	if err != nil {
		t.Fatal(err)
	}
	if len(files) == 0 {
		t.Skip("bench/tasks not present in this test environment")
	}
	for _, path := range files {
		raw, err := os.ReadFile(path)
		if err != nil {
			t.Fatalf("read %s: %v", path, err)
		}
		var doc struct {
			ID     string `json:"id"`
			Prompt string `json:"prompt"`
		}
		if err := yaml.Unmarshal(raw, &doc); err != nil {
			t.Fatalf("parse %s: %v", path, err)
		}
		if kind, slash := matchFastPath(doc.Prompt, false); kind != "" {
			t.Errorf("bench task %s (%s) unexpectedly matched fast-path kind=%q slash=%v: %q",
				doc.ID, path, kind, slash, doc.Prompt)
		}
	}
}

func TestFastPathVersionAndModel(t *testing.T) {
	t.Parallel()
	r := startRig(t)
	cr := summaryCR()
	cr["status"].(map[string]any)["inference"].(map[string]any)["reasoningEffort"] = "high"
	r.g.usage = fakeUsageSource{cr: cr, version: "v1.33.4-gke.1234000"}

	// Version query (natural language) answers deterministically without starting a task.
	conv1 := "discord:g1/thread-fp-ver"
	sessionRigTurn(r, conv1, "fp-v1", "what version of kube agents")
	waitFor(t, "version reply", postedContaining(r, "Running kube-agents 0.14.0 (next mode, ready)."))
	if !postedContaining(r, "Model: vertex_ai/claude-opus-5 (reasoning effort: high)")() {
		t.Fatalf("version reply missing model line: %v", r.adapter.postTexts())
	}
	if !postedContaining(r, "Kubernetes: v1.33.4-gke.1234000")() {
		t.Fatalf("version reply missing kubernetes version: %v", r.adapter.postTexts())
	}
	// Must not leak install identifiers or plumbing.
	if postedContaining(r, "prod-eu-1")() || postedContaining(r, "kubeagents-system")() {
		t.Fatalf("version reply leaked install identifier: %v", r.adapter.postTexts())
	}

	// Model query answers deterministically without leaking "model-default" or "custom".
	conv2 := "discord:g1/thread-fp-model"
	sessionRigTurn(r, conv2, "fp-m1", "what is model-default")
	waitFor(t, "model reply", postedContaining(r, "Default backing model is claude-opus-5 on vertex_ai."))
	if !postedContaining(r, "Reasoning effort: high.")() {
		t.Fatalf("model reply missing reasoning effort: %v", r.adapter.postTexts())
	}

	if n := len(inSubjectEnvelopes(t, r.url, "platform")); n != 0 {
		t.Fatalf("fast-path submitted %d task(s); want 0", n)
	}
	if got := metricsFastPathCount(t, r.g.metrics, fastPathVersion, fastPathOutcomeAnswered); got != 1 {
		t.Fatalf("fastPathAnswers(version, answered) = %v, want 1", got)
	}
	if got := metricsFastPathCount(t, r.g.metrics, fastPathModel, fastPathOutcomeAnswered); got != 1 {
		t.Fatalf("fastPathAnswers(model, answered) = %v, want 1", got)
	}
}

func TestFastPathVersionAndModelFallThroughWhenUnavailable(t *testing.T) {
	t.Parallel()
	r := startRig(t)
	r.g.usage = fakeUsageSource{err: errors.New("api unreachable")}

	conv := "discord:g1/thread-fp-ver-fallback"
	sessionRigTurn(r, conv, "fp-vf1", "/version")
	waitFor(t, "fallback task submitted", func() bool {
		return len(inSubjectEnvelopes(t, r.url, "platform")) == 1
	})
	if got := metricsFastPathCount(t, r.g.metrics, fastPathVersion, fastPathOutcomeFallback); got != 1 {
		t.Fatalf("fastPathAnswers(version, fallback) = %v, want 1", got)
	}

	// Missing inference model also falls through cleanly.
	cr := summaryCR()
	delete(cr["status"].(map[string]any), "inference")
	r.g.usage = fakeUsageSource{cr: cr, version: "v1.33.4"}
	conv2 := "discord:g1/thread-fp-model-fallback"
	sessionRigTurn(r, conv2, "fp-mf1", "what is model-default")
	waitFor(t, "model fallback task submitted", func() bool {
		return len(inSubjectEnvelopes(t, r.url, "platform")) == 2
	})
	if got := metricsFastPathCount(t, r.g.metrics, fastPathModel, fastPathOutcomeFallback); got != 1 {
		t.Fatalf("fastPathAnswers(model, fallback) = %v, want 1", got)
	}
}

func TestFastPathModelOmitsCustomProviderPlaceholder(t *testing.T) {
	t.Parallel()
	r := startRig(t)
	cr := summaryCR()
	cr["status"].(map[string]any)["inference"] = map[string]any{"provider": "custom", "model": "gemini-4-argon"}
	r.g.usage = fakeUsageSource{cr: cr}

	conv := "discord:g1/thread-fp-model-custom"
	sessionRigTurn(r, conv, "fp-mc1", "/model")
	waitFor(t, "model reply", postedContaining(r, "Default backing model is gemini-4-argon."))
	if postedContaining(r, "custom")() {
		t.Fatalf("model reply leaked custom provider placeholder: %v", r.adapter.postTexts())
	}
}

func TestFastPathClustersFreshAndStaleFallThrough(t *testing.T) {
	t.Parallel()
	now := time.Date(2026, 12, 23, 18, 0, 0, 0, time.UTC)
	scopeJSON := `{"present":true,"projects":["proj-a","proj-b"],"exclude":{"clusters":[{"projectId":"proj-b","location":"us-east1","clusterName":"excluded-c"}]}}`
	scopeFile := filepath.Join(t.TempDir(), "scope.json")
	if err := os.WriteFile(scopeFile, []byte(scopeJSON), 0o600); err != nil {
		t.Fatal(err)
	}
	r := startRigWith(t, func(c *Config) {
		c.ScopeFile = scopeFile
	})
	r.g.fastPathClock = func() time.Time { return now }

	decl := scopeFrom(t, scopeJSON)
	freshAt := now.Add(-5 * time.Minute).UTC().Format(time.RFC3339)
	clusters := map[string]any{
		"proj-a": map[string]any{"at": freshAt, "complete": true, "clusters": [][]string{{"us-central1", "cluster-a1"}}},
		"proj-b": map[string]any{"at": freshAt, "complete": true, "clusters": [][]string{{"us-east1", "excluded-c"}, {"us-east1", "cluster-b1"}, {"europe-west1", "cluster-b2"}}},
	}
	armResolvedScope(t, r.g, "kubeagents-system", scTestConfigMap, fastPathScopeDoc(t, decl, now.Add(-4*time.Minute), clusters))

	conv := "discord:g1/thread-fp-clusters"
	sessionRigTurn(r, conv, "fp-c1", "What clusters are you monitoring?")
	waitFor(t, "clusters reply", postedContaining(r, "Managing 3 GKE clusters across 2 projects (snapshot 5m ago)."))
	if !postedContaining(r, "cluster-a1 (us-central1)")() || !postedContaining(r, "cluster-b1 (us-east1)")() || !postedContaining(r, "cluster-b2 (europe-west1)")() {
		t.Fatalf("clusters reply missing expected clusters: %v", r.adapter.postTexts())
	}
	if postedContaining(r, "excluded-c")() {
		t.Fatalf("clusters reply leaked excluded cluster: %v", r.adapter.postTexts())
	}
	if n := len(inSubjectEnvelopes(t, r.url, "platform")); n != 0 {
		t.Fatalf("clusters fast-path submitted %d task(s); want 0", n)
	}

	// Stale snapshot (past resolvedScopeBound) must fall through to the agent.
	staleAt := now.Add(-3 * time.Hour).UTC().Format(time.RFC3339)
	staleClusters := map[string]any{
		"proj-a": map[string]any{"at": staleAt, "complete": true, "clusters": [][]string{{"us-central1", "cluster-a1"}}},
		"proj-b": map[string]any{"at": staleAt, "complete": true, "clusters": [][]string{{"us-east1", "cluster-b1"}}},
	}
	armResolvedScope(t, r.g, "kubeagents-system", scTestConfigMap, fastPathScopeDoc(t, decl, now.Add(-3*time.Hour), staleClusters))
	convStale := "discord:g1/thread-fp-clusters-stale"
	sessionRigTurn(r, convStale, "fp-c2", "What clusters are you running?")
	waitFor(t, "stale fallback task", func() bool {
		return len(inSubjectEnvelopes(t, r.url, "platform")) == 1
	})

	// Missing locations in a project listing must also fall through.
	partialClusters := map[string]any{
		"proj-a": map[string]any{"at": freshAt, "complete": false, "missingLocations": []string{"us-west1"}, "clusters": [][]string{{"us-central1", "cluster-a1"}}},
		"proj-b": map[string]any{"at": freshAt, "complete": true, "clusters": [][]string{{"us-east1", "cluster-b1"}}},
	}
	armResolvedScope(t, r.g, "kubeagents-system", scTestConfigMap, fastPathScopeDoc(t, decl, now.Add(-2*time.Minute), partialClusters))
	convPartial := "discord:g1/thread-fp-clusters-partial"
	sessionRigTurn(r, convPartial, "fp-c3", "/clusters")
	waitFor(t, "partial fallback task", func() bool {
		return len(inSubjectEnvelopes(t, r.url, "platform")) == 2
	})
}

func TestFastPathSchedulesPrivacyAndNoPlumbing(t *testing.T) {
	t.Parallel()
	now := time.Date(2026, 12, 23, 18, 0, 0, 0, time.UTC)
	r := startRig(t)
	r.g.fastPathClock = func() time.Time { return now }

	aliceSubj := requesterSubject(r.g.ps, discordBackend, "1001")
	bobSubj := requesterSubject(r.g.ps, discordBackend, "1002")
	r.g.schedules = fakeScheduleLister{
		isSynced: true,
		items: []*unstructured.Unstructured{
			fastPathTestSchedule("compliance-audit", "0 3 * * *", false, lib.TriggerOriginBuiltin, "", "", "Succeeded", now.Add(-4*time.Hour), now.Add(2*time.Hour), ""),
			fastPathTestSchedule("drift-audit", "0 4 * * *", false, lib.TriggerOriginBuiltin, "", "", "", now.Add(-2*time.Minute), time.Time{}, "task-secret-id-999"),
			fastPathTestSchedule("paused-migrated", "0 5 * * *", true, lib.TriggerOriginMigrated, "", "", "Failed", now.Add(-6*time.Hour), time.Time{}, ""),
			fastPathTestSchedule("alice-personal", "*/30 * * * *", false, lib.TriggerOriginUser, discordBackend, aliceSubj, "Succeeded", now.Add(-15*time.Minute), now.Add(15*time.Minute), ""),
			fastPathTestSchedule("bob-private", "0 6 * * *", false, lib.TriggerOriginUser, discordBackend, bobSubj, "Succeeded", now.Add(-1*time.Hour), now.Add(5*time.Hour), ""),
		},
	}

	// DM from Alice (1001): sees built-in, migrated, and Alice's personal schedule; NEVER Bob's, NEVER task IDs.
	dmConv := "discord:dm/fp-sched-alice"
	r.adapter.inbox <- InboundMessage{Conversation: dmConv, Kind: sessionKindDM, AuthorID: "1001", MessageID: "fp-s1", Text: "What schedules are running?"}
	waitFor(t, "dm schedules reply", postedContaining(r, "3 active schedules (1 running now, 1 paused)."))
	posts := strings.Join(r.adapter.postTexts(), "\n")
	for _, want := range []string{"compliance-audit", "drift-audit — running now", "paused-migrated — paused", "alice-personal"} {
		if !strings.Contains(posts, want) {
			t.Errorf("DM schedules reply missing %q:\n%s", want, posts)
		}
	}
	if strings.Contains(posts, "bob-private") {
		t.Fatalf("DM schedules reply leaked Bob's personal schedule:\n%s", posts)
	}
	if strings.Contains(posts, "task-secret-id-999") {
		t.Fatalf("DM schedules reply leaked internal task id:\n%s", posts)
	}

	// Group channel from Alice (1001): omits Alice's personal schedule so private user schedules stay private.
	groupConv := "discord:g1/thread-fp-sched-group"
	r.adapter.inbox <- InboundMessage{Conversation: groupConv, Kind: sessionKindGroup, AuthorID: "1001", MessageID: "fp-s2", Text: "/schedules"}
	waitFor(t, "group schedules reply", postedContaining(r, "2 active schedules (1 running now, 1 paused)."))
	groupPosts := r.adapter.postTexts()
	last := groupPosts[len(groupPosts)-1]
	if strings.Contains(last, "alice-personal") || strings.Contains(last, "bob-private") {
		t.Fatalf("group schedules reply leaked personal schedules:\n%s", last)
	}

	if n := len(inSubjectEnvelopes(t, r.url, "platform")); n != 0 {
		t.Fatalf("schedules fast-path submitted %d task(s); want 0", n)
	}
}

func TestFastPathOvernightVisibilitySanitizationAndFallback(t *testing.T) {
	t.Parallel()
	now := time.Date(2026, 12, 23, 18, 0, 0, 0, time.UTC)
	r := startRig(t)
	r.g.fastPathClock = func() time.Time { return now }

	alice := TaskRequester{Backend: discordBackend, Subject: requesterSubject(r.g.ps, discordBackend, "1001")}
	bob := TaskRequester{Backend: discordBackend, Subject: requesterSubject(r.g.ps, discordBackend, "1002")}

	r.g.fastPathReports = fakeConsoleReader{
		reports: map[string]map[string]*ScheduledReport{
			lib.ScheduledReportsBucket: {
				"compliance-audit.t1": {
					JobKey: "compliance-audit", TriggerName: "schedule/compliance-audit", TaskID: "task-internal-111",
					Origin: lib.TriggerOriginBuiltin, FinishedAt: now.Add(-3 * time.Hour),
					State: lib.StateCompleted, Silent: true, Text: "[SILENT]",
				},
				"upgrade-readiness.t2": {
					JobKey: "upgrade-readiness", TriggerName: "schedule/upgrade-readiness", TaskID: "task-internal-222",
					Origin: lib.TriggerOriginBuiltin, FinishedAt: now.Add(-2 * time.Hour),
					State: lib.StateCompleted, Text: "**Alert @here <@U12345> check [link](https://evil.example)**\nMore details",
				},
				"drift-audit.t3": {
					JobKey: "drift-audit", TriggerName: "schedule/drift-audit", TaskID: "task-internal-333",
					Origin: lib.TriggerOriginBuiltin, FinishedAt: now.Add(-5 * time.Hour),
					State: lib.StateCompleted, Cause: scheduledCauseNoStoredReport,
				},
				"old-run.t4": {
					JobKey: "old-run", TriggerName: "schedule/old-run", TaskID: "task-internal-444",
					Origin: lib.TriggerOriginBuiltin, FinishedAt: now.Add(-30 * time.Hour), // outside 24h window
					State: lib.StateCompleted, Text: "too old",
				},
				"pre-origin.t5": {
					JobKey: "pre-origin", TriggerName: "schedule/pre-origin", TaskID: "task-internal-555",
					Origin: "", FinishedAt: now.Add(-1 * time.Hour), // pre-origin: visible to nobody
					State: lib.StateCompleted, Text: "hidden pre-origin",
				},
				"alice-job.t6": {
					JobKey: "alice-job", TriggerName: "schedule/alice-job", TaskID: "task-internal-666",
					Origin: lib.TriggerOriginUser, Creator: &alice, Tier: "ops",
					FinishedAt: now.Add(-45 * time.Minute), State: lib.StateCompleted, Text: "Alice check OK",
				},
				"bob-job.t7": {
					JobKey: "bob-job", TriggerName: "schedule/bob-job", TaskID: "task-internal-777",
					Origin: lib.TriggerOriginUser, Creator: &bob, Tier: "ops",
					FinishedAt: now.Add(-30 * time.Minute), State: lib.StateCompleted, Text: "Bob private check",
				},
			},
			lib.EventReportsBucket: {
				"alert-webhook_ops.e1": {
					JobKey: "alert-webhook_ops", TriggerName: "alert-webhook/ops", TaskID: "task-event-888",
					Origin: lib.TriggerOriginBuiltin, FinishedAt: now.Add(-90 * time.Minute),
					State: lib.StateCompleted, Text: "High memory on checkout-api",
				},
			},
		},
	}

	// "Overnight crons" in DM: shows scheduled runs visible to Alice (excludes events, >24h, pre-origin, Bob's).
	dmCrons := "discord:dm/fp-overnight-crons"
	r.adapter.inbox <- InboundMessage{Conversation: dmCrons, Kind: sessionKindDM, AuthorID: "1001", MessageID: "fp-o1", Text: "Overnight crons"}
	waitFor(t, "overnight crons reply", postedContaining(r, "4 scheduled runs finished in the last 24 hours (1 clean, 2 with output, 1 failed)."))
	cronText := r.adapter.postTexts()[len(r.adapter.postTexts())-1]
	for _, want := range []string{"compliance-audit — clean, 3h ago", "drift-audit — failed (no report stored), 5h ago", "alice-job — completed, 45m ago", "＠here", "‹＠U12345›"} {
		if !strings.Contains(cronText, want) {
			t.Errorf("overnight crons reply missing %q:\n%s", want, cronText)
		}
	}
	for _, forbid := range []string{"old-run", "pre-origin", "bob-job", "alert-webhook_ops", "task-internal-", "@here", "<@U12345>", "https://evil.example"} {
		if strings.Contains(cronText, forbid) {
			t.Errorf("overnight crons reply leaked forbidden token %q:\n%s", forbid, cronText)
		}
	}

	// "/overnight" in group channel: includes built-in scheduled runs + event reports, hides Alice's personal job.
	groupOvernight := "discord:g1/thread-fp-overnight-group"
	r.adapter.inbox <- InboundMessage{Conversation: groupOvernight, Kind: sessionKindGroup, AuthorID: "1001", MessageID: "fp-o2", Text: "/overnight"}
	waitFor(t, "overnight group reply", postedContaining(r, "3 scheduled runs and 1 event report in the last 24 hours"))
	groupText := r.adapter.postTexts()[len(r.adapter.postTexts())-1]
	if !strings.Contains(groupText, "alert-webhook_ops (event)") {
		t.Errorf("group /overnight missing event report:\n%s", groupText)
	}
	if strings.Contains(groupText, "alice-job") || strings.Contains(groupText, "bob-job") {
		t.Errorf("group /overnight leaked user schedule report:\n%s", groupText)
	}

	if n := len(inSubjectEnvelopes(t, r.url, "platform")); n != 0 {
		t.Fatalf("overnight fast-path submitted %d task(s); want 0", n)
	}

	// Unreadable bucket falls through cleanly to the agent.
	r.g.fastPathReports = fakeConsoleReader{reportErr: jetstream.ErrBucketNotFound}
	convErr := "discord:g1/thread-fp-overnight-fallback"
	sessionRigTurn(r, convErr, "fp-o3", "what happened overnight?")
	waitFor(t, "overnight fallback task", func() bool {
		return len(inSubjectEnvelopes(t, r.url, "platform")) == 1
	})
}

func TestFastPathEnforcesPlatformAllowlistAndSessionAuthors(t *testing.T) {
	t.Parallel()
	now := time.Date(2026, 12, 23, 18, 0, 0, 0, time.UTC)
	scopeJSON := `{"present":true,"projects":["proj-a"]}`
	scopeFile := filepath.Join(t.TempDir(), "scope.json")
	if err := os.WriteFile(scopeFile, []byte(scopeJSON), 0o600); err != nil {
		t.Fatal(err)
	}
	// Only user 1001 is allowed on platform; user 1002 is admitted by ingress
	// but NOT on platform's trusted-human allowlist.
	r := startRigWith(t, func(c *Config) {
		c.ScopeFile = scopeFile
		c.TargetAllowedUsers = map[string]map[string][]string{
			targetPlatform: {discordBackend: {"1001"}},
		}
	})
	r.g.fastPathClock = func() time.Time { return now }
	r.g.usage = fakeUsageSource{cr: summaryCR(), version: "v1.33.4"}
	decl := scopeFrom(t, scopeJSON)
	freshAt := now.Add(-2 * time.Minute).UTC().Format(time.RFC3339)
	armResolvedScope(t, r.g, "kubeagents-system", scTestConfigMap, fastPathScopeDoc(t, decl, now, map[string]any{
		"proj-a": map[string]any{"at": freshAt, "complete": true, "clusters": [][]string{{"us-central1", "secret-prod-cluster"}}},
	}))

	// 1. Unlisted user 1002 gets a caller refusal on /clusters and sees NO cluster names.
	convRefuse := "discord:g1/thread-fp-authz-slash"
	r.adapter.inbox <- InboundMessage{Conversation: convRefuse, Kind: sessionKindDM, AuthorID: "1002", MessageID: "fp-a1", Text: "/clusters"}
	waitFor(t, "caller refusal notice", postedContaining(r, fastPathCallerRefusalNotice))
	if postedContaining(r, "secret-prod-cluster")() {
		t.Fatal("unlisted user received cluster names on /clusters")
	}
	if postedContaining(r, "this surface")() {
		t.Fatal("refusal notice used internal jargon 'this surface'")
	}
	if n := len(inSubjectEnvelopes(t, r.url, "platform")); n != 0 {
		t.Fatalf("refused /clusters submitted %d task(s); want 0", n)
	}
	if got := metricsFastPathCount(t, r.g.metrics, fastPathClusters, fastPathOutcomeRefused); got != 1 {
		t.Fatalf("fastPathAnswers(clusters, refused) = %v, want 1", got)
	}

	// 2. Unlisted user 1002 on natural-language cluster query gets NO fast-path data (falls through).
	convNL := "discord:g1/thread-fp-authz-nl"
	r.adapter.inbox <- InboundMessage{Conversation: convNL, Kind: sessionKindDM, AuthorID: "1002", MessageID: "fp-a2", Text: "what clusters are you managing?"}
	waitFor(t, "nl authz falls through", func() bool {
		return len(inSubjectEnvelopes(t, r.url, "platform")) == 1
	})
	if postedContaining(r, "secret-prod-cluster")() {
		t.Fatal("unlisted user received cluster names on natural-language query")
	}

	// 3. Unlisted user 1002 CAN still read non-identifying install version metadata (same as /feedback summary).
	convVer := "discord:g1/thread-fp-authz-ver"
	r.adapter.inbox <- InboundMessage{Conversation: convVer, Kind: sessionKindDM, AuthorID: "1002", MessageID: "fp-a3", Text: "/version"}
	waitFor(t, "version allowed for verified sender", postedContaining(r, "Running kube-agents 0.14.0"))

	// 4. Listed user 1001 gets the cluster fast-path answer immediately.
	convOK := "discord:g1/thread-fp-authz-ok"
	r.adapter.inbox <- InboundMessage{Conversation: convOK, Kind: sessionKindDM, AuthorID: "1001", MessageID: "fp-a4", Text: "/clusters"}
	waitFor(t, "listed user clusters reply", postedContaining(r, "secret-prod-cluster"))
}

func TestFastPathRespectsA2ADoorGate(t *testing.T) {
	t.Parallel()
	now := time.Date(2026, 12, 23, 18, 0, 0, 0, time.UTC)
	scopeJSON := `{"present":true,"projects":["proj-a"]}`
	scopeFile := filepath.Join(t.TempDir(), "scope.json")
	if err := os.WriteFile(scopeFile, []byte(scopeJSON), 0o600); err != nil {
		t.Fatal(err)
	}
	ar := startA2ARigOpts(t, func(door *A2ADoor) Adapter { return door }, nil, func(c *Config) {
		c.ScopeFile = scopeFile
	})
	ar.g.fastPathClock = func() time.Time { return now }
	ar.g.usage = fakeUsageSource{cr: summaryCR(), version: "v1.33.4"}
	decl := scopeFrom(t, scopeJSON)
	freshAt := now.Add(-2 * time.Minute).UTC().Format(time.RFC3339)
	armResolvedScope(t, ar.g, "kubeagents-system", scTestConfigMap, fastPathScopeDoc(t, decl, now, map[string]any{
		"proj-a": map[string]any{"at": freshAt, "complete": true, "clusters": [][]string{{"us-central1", "door-hidden-cluster"}}},
	}))

	// A2A door caller without TargetAllowedUsers[platform][a2a] is refused on /clusters (doorUnlisted).
	resp := ar.rpc(t, a2aTestCaller, "message/send", map[string]any{
		"message": map[string]any{
			"role":  "user",
			"parts": []map[string]any{{"kind": "text", "text": "/clusters"}},
		},
	})
	if resp.Error != nil {
		t.Fatalf("unexpected RPC error on /clusters: %+v", resp.Error)
	}
	raw, _ := json.Marshal(resp.Result)
	if !strings.Contains(string(raw), fastPathCallerRefusalNotice) || strings.Contains(string(raw), "door-hidden-cluster") {
		t.Fatalf("A2A door /clusters result = %s; want caller refusal without cluster leak", raw)
	}

	// /version returns an immediate message reply with no task created.
	vResp := ar.rpc(t, a2aTestCaller, "message/send", map[string]any{
		"message": map[string]any{
			"role":  "user",
			"parts": []map[string]any{{"kind": "text", "text": "/version"}},
		},
	})
	if vResp.Error != nil {
		t.Fatalf("unexpected RPC error on /version: %+v", vResp.Error)
	}
	vRaw, _ := json.Marshal(vResp.Result)
	if !strings.Contains(string(vRaw), "Running kube-agents 0.14.0") {
		t.Fatalf("A2A door /version result = %s; want version reply", vRaw)
	}
}

func TestFastPathKillSwitchAndActiveTaskGuards(t *testing.T) {
	t.Parallel()
	// 1. A2A_FAST_PATH=false disables every fast-path route.
	rOff := startRigWith(t, func(c *Config) { c.FastPathOff = true })
	rOff.g.usage = fakeUsageSource{cr: summaryCR(), version: "v1.33.4"}
	sessionRigTurn(rOff, "discord:g1/thread-fp-off", "fp-off1", "/version")
	waitFor(t, "disabled fast-path submits task", func() bool {
		return len(inSubjectEnvelopes(t, rOff.url, "platform")) == 1
	})

	// 2. While a task is running, natural-language fast-path steers the active
	// task instead of hijacking it, while bare /version still answers in place.
	r := startRig(t)
	r.g.usage = fakeUsageSource{cr: summaryCR(), version: "v1.33.4"}
	conv := "discord:g1/thread-fp-steer"
	sessionRigTurn(r, conv, "fp-run1", "investigate pod crashes")
	waitFor(t, "initial task submitted", func() bool {
		return len(inSubjectEnvelopes(t, r.url, "platform")) == 1
	})

	// Natural-language question during active task -> routed as steer (second envelope on same task).
	sessionRigTurn(r, conv, "fp-run2", "what version of kube agents")
	waitFor(t, "steered envelope sent", func() bool {
		return len(inSubjectEnvelopes(t, r.url, "platform")) == 2
	})

	// Bare /version during active task -> answered in place without sending a third envelope.
	sessionRigTurn(r, conv, "fp-run3", "/version")
	waitFor(t, "slash version while running", postedContaining(r, "Running kube-agents 0.14.0"))
	if n := len(inSubjectEnvelopes(t, r.url, "platform")); n != 2 {
		t.Fatalf("bare /version while running submitted extra envelope: got %d, want 2", n)
	}
}

func TestFastPathMessageValidatesChatLayoutAndAvoidsPlainDuplication(t *testing.T) {
	t.Parallel()
	var lines []string
	for i := 1; i <= 30; i++ {
		lines = append(lines, fmt.Sprintf("• sched-%02d — active", i))
	}
	full := strings.Join(lines, "\n")
	out := buildFastPathMessage(fastPathReply{
		headline:  "30 active schedules.",
		detail:    strings.Join(lines[:20], "\n"),
		foldTitle: fastPathFoldSchedules,
		foldText:  full,
		plainBody: full,
	})
	if out.Chat == nil {
		t.Fatal("expected valid kube-agents.chat/v1 message")
	}
	if layoutErr, markErr := chatmsg.Validate(*out.Chat, chatmsg.Result); layoutErr != nil || markErr != nil {
		t.Fatalf("chatmsg.Validate returned errors: layout=%v mark=%v", layoutErr, markErr)
	}
	if count := strings.Count(out.Text, "sched-01"); count != 1 {
		t.Fatalf("plain text duplicated sched-01 (%d times):\n%s", count, out.Text)
	}
	if !strings.HasPrefix(out.Text, "**30 active schedules.**\n") {
		t.Fatalf("plain text must open with bold headline:\n%s", out.Text)
	}
}

func TestFastPathConsolePostsNoticeAndTurnEnd(t *testing.T) {
	t.Parallel()
	r := startRig(t)
	r.g.usage = fakeUsageSource{cr: summaryCR(), version: "v1.33.4"}
	conv := "console:fpconsole1"
	r.adapter.inbox <- InboundMessage{
		Conversation: conv,
		Backend:      consoleBackend,
		Kind:         sessionKindDM,
		AuthorID:     consoleAuthor,
		MessageID:    "c-fp-1",
		Text:         "/version",
	}
	waitFor(t, "console fast-path turn ends", func() bool { return len(r.adapter.ends()) == 1 })
	end := r.adapter.ends()[0]
	if end.Conversation != conv || end.InReplyTo != "c-fp-1" {
		t.Fatalf("turn end = %+v, want c-fp-1 on %s", end, conv)
	}
	if end.PostsBefore < 1 || !postedContaining(r, "Running kube-agents 0.14.0")() {
		t.Fatalf("version reply did not post before turn end: end=%+v posts=%v", end, r.adapter.postTexts())
	}
	if n := len(inSubjectEnvelopes(t, r.url, "platform")); n != 0 {
		t.Fatalf("console /version submitted %d task(s); want 0", n)
	}
}

func TestFastPathScheduleStoreFallbackAndError(t *testing.T) {
	t.Parallel()
	now := time.Date(2026, 12, 23, 18, 0, 0, 0, time.UTC)
	r := startRig(t)
	r.g.fastPathClock = func() time.Time { return now }

	// When informer watch is not armed, falls back to scheduleStore.List.
	store := newFakeScheduleStore(
		fastPathTestSchedule("nightly-audit", "0 2 * * *", false, lib.TriggerOriginBuiltin, "", "", "Succeeded", now.Add(-2*time.Hour), now.Add(22*time.Hour), ""),
	)
	r.g.scheduleStore = store
	r.adapter.inbox <- InboundMessage{Conversation: "discord:dm/fp-store1", Kind: sessionKindDM, AuthorID: "1001", MessageID: "fp-st1", Text: "/schedules"}
	waitFor(t, "store fallback schedules reply", postedContaining(r, "nightly-audit"))
	if n := len(inSubjectEnvelopes(t, r.url, "platform")); n != 0 {
		t.Fatalf("store fallback submitted %d task(s); want 0", n)
	}

	// When scheduleStore.List fails, falls through cleanly to the agent.
	store.listErr = errors.New("apiserver timeout")
	r.adapter.inbox <- InboundMessage{Conversation: "discord:dm/fp-store2", Kind: sessionKindDM, AuthorID: "1001", MessageID: "fp-st2", Text: "/schedules"}
	waitFor(t, "store error falls through", func() bool {
		return len(inSubjectEnvelopes(t, r.url, "platform")) == 1
	})
}

func TestFastPathClustersUnboundedAndUnlistedFallThrough(t *testing.T) {
	t.Parallel()
	now := time.Date(2026, 12, 23, 18, 0, 0, 0, time.UTC)
	// Unbounded scope (present=false) must fall through even if a listing exists.
	unboundedScope := `{"present":false}`
	scopeFile := filepath.Join(t.TempDir(), "scope.json")
	if err := os.WriteFile(scopeFile, []byte(unboundedScope), 0o600); err != nil {
		t.Fatal(err)
	}
	r := startRigWith(t, func(c *Config) { c.ScopeFile = scopeFile })
	r.g.fastPathClock = func() time.Time { return now }
	decl := scopeFrom(t, unboundedScope)
	freshAt := now.Add(-1 * time.Minute).UTC().Format(time.RFC3339)
	armResolvedScope(t, r.g, "kubeagents-system", scTestConfigMap, fastPathScopeDoc(t, decl, now, map[string]any{
		"proj-a": map[string]any{"at": freshAt, "complete": true, "clusters": [][]string{{"us-central1", "c1"}}},
	}))
	sessionRigTurn(r, "discord:g1/thread-fp-unbounded", "fp-ub1", "/clusters")
	waitFor(t, "unbounded falls through", func() bool {
		return len(inSubjectEnvelopes(t, r.url, "platform")) == 1
	})

	// Explicit project in scope with no cluster listing (UnlistedCount > 0) must fall through.
	unlistedScope := `{"present":true,"projects":["proj-a","proj-missing"]}`
	if err := os.WriteFile(scopeFile, []byte(unlistedScope), 0o600); err != nil {
		t.Fatal(err)
	}
	decl2 := scopeFrom(t, unlistedScope)
	armResolvedScope(t, r.g, "kubeagents-system", scTestConfigMap, fastPathScopeDoc(t, decl2, now, map[string]any{
		"proj-a": map[string]any{"at": freshAt, "complete": true, "clusters": [][]string{{"us-central1", "c1"}}},
	}))
	sessionRigTurn(r, "discord:g1/thread-fp-unlisted", "fp-ul1", "/clusters")
	waitFor(t, "unlisted falls through", func() bool {
		return len(inSubjectEnvelopes(t, r.url, "platform")) == 2
	})
}

func TestFastPathPriorOffListSessionAuthorBlocksFleetData(t *testing.T) {
	t.Parallel()
	now := time.Date(2026, 12, 23, 18, 0, 0, 0, time.UTC)
	scopeJSON := `{"present":true,"projects":["proj-a"]}`
	scopeFile := filepath.Join(t.TempDir(), "scope.json")
	if err := os.WriteFile(scopeFile, []byte(scopeJSON), 0o600); err != nil {
		t.Fatal(err)
	}
	r := startRigWith(t, func(c *Config) {
		c.ScopeFile = scopeFile
		c.TargetAllowedUsers = map[string]map[string][]string{
			targetPlatform: {discordBackend: {"1001"}},
		}
	})
	r.g.fastPathClock = func() time.Time { return now }
	decl := scopeFrom(t, scopeJSON)
	freshAt := now.Add(-1 * time.Minute).UTC().Format(time.RFC3339)
	armResolvedScope(t, r.g, "kubeagents-system", scTestConfigMap, fastPathScopeDoc(t, decl, now, map[string]any{
		"proj-a": map[string]any{"at": freshAt, "complete": true, "clusters": [][]string{{"us-central1", "guarded-cluster"}}},
	}))

	// Seed a session record where off-list user 1002 already participated on the current BusSession.
	conv := "discord:g1/thread-fp-tainted"
	offListAuthor := TaskRequester{Backend: discordBackend, Subject: requesterSubject(r.g.ps, discordBackend, "1002")}
	if err := r.g.reg.Create(context.Background(), &SessionRecord{
		Key:               conv,
		ContextID:         "ctx-tainted",
		Addressee:         "sess-1",
		BusSession:        "sess-1",
		SessionRouted:     true,
		SessionAuthorsFor: "sess-1",
		SessionAuthors:    []TaskRequester{offListAuthor},
		Kind:              sessionKindGroup,
		LastActivity:      now,
		Tasks: []TaskRef{
			{ID: "t-prev", Addressee: "sess-1", Requester: &offListAuthor, StartedAt: now.Add(-time.Minute), TerminalObserved: true},
		},
	}); err != nil {
		t.Fatal(err)
	}

	// Now listed user 1001 runs /clusters in that tainted session -> refused with tainted-thread notice without leaking guarded-cluster.
	r.adapter.inbox <- InboundMessage{Conversation: conv, Kind: sessionKindGroup, AuthorID: "1001", MessageID: "fp-ta1", Text: "/clusters"}
	waitFor(t, "tainted session refused", postedContaining(r, fastPathTaintedRefusalNotice))
	if postedContaining(r, "guarded-cluster")() {
		t.Fatal("tainted group session leaked guarded-cluster")
	}
	if postedContaining(r, fastPathCallerRefusalNotice)() {
		t.Fatal("tainted thread should not tell an authorized caller they lack access")
	}
}

func TestFastPathSkipsAddressedReplyQuotedAndClickMessages(t *testing.T) {
	t.Parallel()
	r := startRig(t)
	r.g.usage = fakeUsageSource{cr: summaryCR(), version: "v1.33.4"}

	// Quoted message, Click, ReplyTo, and Answer must bypass fast-path and start normal turns.
	cases := []InboundMessage{
		{Conversation: "discord:g1/thread-fp-skip1", Kind: sessionKindGroup, AuthorID: "1001", MessageID: "fp-sk1", Text: "what version of kube agents", Quoted: "quoted context"},
		{Conversation: "discord:g1/thread-fp-skip2", Kind: sessionKindGroup, AuthorID: "1001", MessageID: "fp-sk2", Text: "what version of kube agents", Click: true},
		{Conversation: "discord:g1/thread-fp-skip3", Kind: sessionKindGroup, AuthorID: "1001", MessageID: "fp-sk3", Text: "what version of kube agents", ReplyTo: "task-1234"},
		{Conversation: "discord:g1/thread-fp-skip4", Kind: sessionKindGroup, AuthorID: "1001", MessageID: "fp-sk4", Text: "what version of kube agents", Answer: true},
	}
	for i, m := range cases {
		r.adapter.inbox <- m
		want := i + 1
		waitFor(t, fmt.Sprintf("bypass case %d submits task", want), func() bool {
			return len(inSubjectEnvelopes(t, r.url, "platform")) == want
		})
	}
}

func metricsFastPathCount(t *testing.T, m *Metrics, kind, outcome string) float64 {
	t.Helper()
	fams, err := m.registry.Gather()
	if err != nil {
		t.Fatal(err)
	}
	wantName := metricsNamespace + "_" + metricsSubsystem + "_" + fastPathAnswersName
	for _, fam := range fams {
		if fam.GetName() != wantName {
			continue
		}
		for _, metric := range fam.GetMetric() {
			var gotKind, gotOutcome string
			for _, lp := range metric.GetLabel() {
				switch lp.GetName() {
				case labelKind:
					gotKind = lp.GetValue()
				case labelOutcome:
					gotOutcome = lp.GetValue()
				}
			}
			if gotKind == kind && gotOutcome == outcome {
				return metric.GetCounter().GetValue()
			}
		}
	}
	return 0
}

func fastPathScopeDocWith(t *testing.T, decl *scopeDeclaration, now time.Time, projects []map[string]any, carried any, clusters map[string]any) string {
	t.Helper()
	stamp := now.UTC().Format(time.RFC3339)
	if projects == nil {
		projects = []map[string]any{}
	}
	doc := map[string]any{
		"v":                1,
		"resolvedAt":       stamp,
		"memberHash":       memberHash(decl),
		"state":            "ok",
		"excludedProjects": []string{},
		"projects":         projects,
	}
	if carried != nil {
		doc["carried"] = carried
	}
	if clusters != nil {
		doc["clusters"] = clusters
	}
	raw, err := json.Marshal(doc)
	if err != nil {
		t.Fatal(err)
	}
	return string(raw)
}

func TestFastPathClustersCompletenessResolvedRowsCarriedAndPageCap(t *testing.T) {
	t.Parallel()
	now := time.Date(2026, 12, 23, 18, 0, 0, 0, time.UTC)
	freshAt := now.Add(-2 * time.Minute).UTC().Format(time.RFC3339)
	staleAt := now.Add(-3 * time.Hour).UTC().Format(time.RFC3339)
	scopeJSON := `{"present":true,"projects":["proj-a","proj-b"]}`
	scopeFile := filepath.Join(t.TempDir(), "scope.json")
	if err := os.WriteFile(scopeFile, []byte(scopeJSON), 0o600); err != nil {
		t.Fatal(err)
	}
	decl := scopeFrom(t, scopeJSON)

	r := startRigWith(t, func(c *Config) { c.ScopeFile = scopeFile })
	r.g.fastPathClock = func() time.Time { return now }

	// 1. Entry with complete: false (even with no missingLocations) must fall through.
	armResolvedScope(t, r.g, "kubeagents-system", scTestConfigMap, fastPathScopeDocWith(t, decl, now, nil, nil, map[string]any{
		"proj-a": map[string]any{"at": freshAt, "complete": false, "clusters": [][]string{{"us-central1", "c1"}}},
		"proj-b": map[string]any{"at": freshAt, "complete": true, "clusters": [][]string{{"us-east1", "c2"}}},
	}))
	sessionRigTurn(r, "discord:g1/thread-fp-incomp", "fp-ic1", "/clusters")
	waitFor(t, "incomplete entry falls through", func() bool {
		return len(inSubjectEnvelopes(t, r.url, "platform")) == 1
	})

	// 2. Unreadable doc.Projects row (Outcome != "ok") must fall through.
	folderScopeJSON := `{"present":true,"folders":["folders/123"]}`
	if err := os.WriteFile(scopeFile, []byte(folderScopeJSON), 0o600); err != nil {
		t.Fatal(err)
	}
	fDecl := scopeFrom(t, folderScopeJSON)
	armResolvedScope(t, r.g, "kubeagents-system", scTestConfigMap, fastPathScopeDocWith(t, fDecl, now,
		[]map[string]any{
			{"id": "proj-ok", "outcome": "ok", "confirmedAt": freshAt},
			{"id": "proj-denied", "outcome": "forbidden", "confirmedAt": freshAt},
		}, nil,
		map[string]any{
			"proj-ok": map[string]any{"at": freshAt, "complete": true, "clusters": [][]string{{"us-central1", "c1"}}},
		},
	))
	sessionRigTurn(r, "discord:g1/thread-fp-row-err", "fp-ic2", "/clusters")
	waitFor(t, "unreadable row falls through", func() bool {
		return len(inSubjectEnvelopes(t, r.url, "platform")) == 2
	})

	// 3. Stale doc.Projects row ConfirmedAt must fall through.
	armResolvedScope(t, r.g, "kubeagents-system", scTestConfigMap, fastPathScopeDocWith(t, fDecl, now,
		[]map[string]any{
			{"id": "proj-ok", "outcome": "ok", "confirmedAt": staleAt},
		}, nil,
		map[string]any{
			"proj-ok": map[string]any{"at": freshAt, "complete": true, "clusters": [][]string{{"us-central1", "c1"}}},
		},
	))
	sessionRigTurn(r, "discord:g1/thread-fp-row-stale", "fp-ic3", "/clusters")
	waitFor(t, "stale confirmedAt falls through", func() bool {
		return len(inSubjectEnvelopes(t, r.url, "platform")) == 3
	})

	// 4. Unaccounted doc.Carried project ID must fall through.
	armResolvedScope(t, r.g, "kubeagents-system", scTestConfigMap, fastPathScopeDocWith(t, fDecl, now,
		[]map[string]any{
			{"id": "proj-ok", "outcome": "ok", "confirmedAt": freshAt},
		},
		[]map[string]any{{"id": "proj-unaccounted"}},
		map[string]any{
			"proj-ok": map[string]any{"at": freshAt, "complete": true, "clusters": [][]string{{"us-central1", "c1"}}},
		},
	))
	sessionRigTurn(r, "discord:g1/thread-fp-carried", "fp-ic4", "/clusters")
	waitFor(t, "unaccounted carried falls through", func() bool {
		return len(inSubjectEnvelopes(t, r.url, "platform")) == 4
	})

	// 5. Large fleet exceeding fastPathClustersPageMax (201 clusters) must fall through cleanly instead of truncating.
	if err := os.WriteFile(scopeFile, []byte(scopeJSON), 0o600); err != nil {
		t.Fatal(err)
	}
	bigA := make([][]string, 0, fastPathClustersPageMax)
	for i := 0; i < fastPathClustersPageMax; i++ {
		bigA = append(bigA, []string{"us-central1", fmt.Sprintf("c-%03d", i)})
	}
	armResolvedScope(t, r.g, "kubeagents-system", scTestConfigMap, fastPathScopeDocWith(t, decl, now, nil, nil, map[string]any{
		"proj-a": map[string]any{"at": freshAt, "complete": true, "clusters": bigA},
		"proj-b": map[string]any{"at": freshAt, "complete": true, "clusters": [][]string{{"us-east1", "c-extra"}}},
	}))
	sessionRigTurn(r, "discord:g1/thread-fp-large", "fp-ic5", "/clusters")
	waitFor(t, "over-cap fleet falls through", func() bool {
		return len(inSubjectEnvelopes(t, r.url, "platform")) == 5
	})

	// 6. Multi-project scope where one project has 0 clusters reports full view.set project count.
	armResolvedScope(t, r.g, "kubeagents-system", scTestConfigMap, fastPathScopeDocWith(t, decl, now, nil, nil, map[string]any{
		"proj-a": map[string]any{"at": freshAt, "complete": true, "clusters": [][]string{{"us-central1", "solo-c1"}}},
		"proj-b": map[string]any{"at": freshAt, "complete": true, "clusters": [][]string{}},
	}))
	sessionRigTurn(r, "discord:g1/thread-fp-zero-proj", "fp-ic6", "/clusters")
	waitFor(t, "full project count reply", postedContaining(r, "Managing 1 GKE cluster across 2 projects (snapshot 2m ago)."))
	if !postedContaining(r, "proj-b (0)")() {
		t.Fatalf("expected empty in-scope project in listing: %v", r.adapter.postTexts())
	}
	if n := len(inSubjectEnvelopes(t, r.url, "platform")); n != 5 {
		t.Fatalf("expected no new task for complete 2-project reply, got %d total", n)
	}
}

func TestFastPathDoesNotStealOpenQuestionTypedAnswersOnGchatAndTeams(t *testing.T) {
	t.Parallel()
	// 1. Google Chat: open question card marks a typed fast-path phrase as Answer=true,
	// while a bare slash command still leaves Answer=false.
	f := newFakeChatRelay(t)
	f.responses["spaces.messages/create"] = map[string]any{"name": "spaces/_c2fixtureAA/messages/BOTQ.BOTQ"}
	ga := newTestGchatAdapterWithRelay(t, f)
	side := "gchat:dm/spaces/_c2fixtureAA/threads/T-OPENQ"
	question := &chatmsg.Message{
		Schema:   chatmsg.Schema,
		Headline: "Which view should I inspect?",
		Choices:  []chatmsg.Choice{{Text: "list clusters"}, {Text: "pod logs"}},
	}
	if _, err := ga.PostMessage(side, OutMessage{Text: "fallback", Chat: question}); err != nil {
		t.Fatal(err)
	}
	ev := gchatMsg("spaces/_c2fixtureAA", gchatSpaceTypeDM, "THREADED_MESSAGES", "spaces/_c2fixtureAA/threads/T-OPENQ",
		"spaces/_c2fixtureAA/messages/U-ANS1", "list clusters", "", "sender@example.com", "HUMAN")
	ev.Message.ThreadReply = true
	gMsg, gReason := ga.classify(ev)
	if gReason != "" {
		t.Fatalf("gchat classify typed answer failed: %q", gReason)
	}
	if !gMsg.Answer {
		t.Fatalf("gchat typed answer to open question did not set Answer=true: %+v", gMsg)
	}
	// Bare slash command is still a command, not a typed answer.
	evCmd := gchatMsg("spaces/_c2fixtureAA", gchatSpaceTypeDM, "THREADED_MESSAGES", "spaces/_c2fixtureAA/threads/T-OPENQ",
		"spaces/_c2fixtureAA/messages/U-CMD1", "/clusters", "", "sender@example.com", "HUMAN")
	evCmd.Message.ThreadReply = true
	gCmd, gCmdReason := ga.classify(evCmd)
	if gCmdReason != "" || gCmd.Answer {
		t.Fatalf("gchat bare slash command got Answer=%v reason=%q, want Answer=false", gCmd.Answer, gCmdReason)
	}

	// 2. Microsoft Teams: open question card marks a typed fast-path phrase as Answer=true,
	// while a bare slash command leaves Answer=false.
	ta, _ := askedTeamsAdapter(t)
	tMsg, tReason := ta.classify(decodeTeamsActivity(t, testTeamsActivity("f:openq-1", "<at>Kage</at> what version of kube agents")))
	if tReason != "" {
		t.Fatalf("teams classify typed answer failed: %q", tReason)
	}
	if !tMsg.Answer {
		t.Fatalf("teams typed answer to open question did not set Answer=true: %+v", tMsg)
	}
	tCmd, tCmdReason := ta.classify(decodeTeamsActivity(t, testTeamsActivity("f:openq-2", "<at>Kage</at> /version")))
	if tCmdReason != "" || tCmd.Answer {
		t.Fatalf("teams bare slash command got Answer=%v reason=%q, want Answer=false", tCmd.Answer, tCmdReason)
	}

	// 3. End-to-end gateway verification: feeding the classified Answer=true turn
	// reaches the platform agent instead of being intercepted by fast-path.
	r := startRig(t)
	r.g.usage = fakeUsageSource{cr: summaryCR(), version: "v1.33.4"}
	tMsg.Conversation = "discord:g1/thread-fp-openq-e2e"
	tMsg.AuthorID = "1001"
	tMsg.Kind = sessionKindGroup
	r.adapter.inbox <- tMsg
	waitFor(t, "open-question answer reaches agent", func() bool {
		return len(inSubjectEnvelopes(t, r.url, "platform")) == 1
	})
}

func TestFastPathBuildMessageNeverDropsDetailOrFold(t *testing.T) {
	t.Parallel()
	// 1. 15-run reply exceeding chatmsg.DetailMax (with empty foldText) overflows
	// into Chat.Fold with the explicit foldTitle ("All runs") instead of "why".
	var fifteen []string
	for i := 1; i <= 15; i++ {
		fifteen = append(fifteen, fmt.Sprintf("• run-%02d — completed, 1h ago: %s", i, strings.Repeat("x", 130)))
	}
	detail15 := strings.Join(fifteen, "\n")
	if utf8.RuneCountInString(detail15) <= chatmsg.DetailMax {
		t.Fatalf("test setup: expected 15-run detail > %d runes, got %d", chatmsg.DetailMax, utf8.RuneCountInString(detail15))
	}
	out15 := buildFastPathMessage(fastPathReply{
		headline:  "15 scheduled runs finished in the last 24 hours.",
		detail:    detail15,
		foldTitle: fastPathFoldOvernight,
	})
	if out15.Chat == nil || out15.Chat.Detail != "" || out15.Chat.Fold == nil {
		t.Fatalf("15-run overflow should move detail to fold: %+v", out15.Chat)
	}
	if out15.Chat.Fold.Title != fastPathFoldOvernight || out15.Chat.Fold.Text != detail15 {
		t.Fatalf("15-run fold = (%q, %d runes), want (%q, %d runes)",
			out15.Chat.Fold.Title, utf8.RuneCountInString(out15.Chat.Fold.Text), fastPathFoldOvernight, utf8.RuneCountInString(detail15))
	}
	if lErr, mErr := chatmsg.Validate(*out15.Chat, chatmsg.Result); lErr != nil || mErr != nil {
		t.Fatalf("15-run overflow chatmsg invalid: layout=%v mark=%v", lErr, mErr)
	}

	// 2. 20-run reply where inline detail (>2000 runes) AND foldText are both set
	// drops Chat to nil so postMessage delivers the complete chunked Text fallback.
	var twenty []string
	for i := 1; i <= 20; i++ {
		twenty = append(twenty, fmt.Sprintf("• run-%02d — completed, 1h ago: %s", i, strings.Repeat("y", 130)))
	}
	full20 := strings.Join(twenty, "\n")
	out20 := buildFastPathMessage(fastPathReply{
		headline:  "20 scheduled runs finished in the last 24 hours.",
		detail:    strings.Join(twenty[:15], "\n"),
		foldTitle: fastPathFoldOvernight,
		foldText:  full20,
		plainBody: full20,
	})
	if out20.Chat != nil {
		t.Fatalf("expected Chat=nil when detail overflows alongside non-empty foldText, got %+v", out20.Chat)
	}
	if !strings.Contains(out20.Text, "run-20") {
		t.Fatalf("20-run fallback text dropped trailing runs:\n%s", out20.Text)
	}

	// 3. >12,000-rune reply drops Chat to nil instead of silently dropping Fold.
	huge := strings.Repeat("a", chatmsg.FoldTextMax+50)
	outHugeFold := buildFastPathMessage(fastPathReply{
		headline:  "Large summary.",
		detail:    "Short summary.",
		foldTitle: fastPathFoldOvernight,
		foldText:  huge,
		plainBody: huge,
	})
	if outHugeFold.Chat != nil {
		t.Fatalf("expected Chat=nil when foldText > %d runes, got %+v", chatmsg.FoldTextMax, outHugeFold.Chat)
	}
	if !strings.Contains(outHugeFold.Text, huge) {
		t.Fatal("huge fold fallback text was truncated")
	}

	outHugeDetail := buildFastPathMessage(fastPathReply{
		headline:  "Large detail.",
		detail:    huge,
		foldTitle: fastPathFoldOvernight,
	})
	if outHugeDetail.Chat != nil {
		t.Fatalf("expected Chat=nil when detail > %d runes, got %+v", chatmsg.FoldTextMax, outHugeDetail.Chat)
	}
}

func TestFastPathFailsClosedOnUnknownConversationKind(t *testing.T) {
	t.Parallel()
	now := time.Date(2026, 12, 23, 18, 0, 0, 0, time.UTC)
	r := startRig(t)
	r.g.fastPathClock = func() time.Time { return now }

	aliceSubj := requesterSubject(r.g.ps, discordBackend, "1001")
	alice := TaskRequester{Backend: discordBackend, Subject: aliceSubj}

	r.g.schedules = fakeScheduleLister{
		isSynced: true,
		items: []*unstructured.Unstructured{
			fastPathTestSchedule("builtin-audit", "0 3 * * *", false, lib.TriggerOriginBuiltin, "", "", "Succeeded", now.Add(-1*time.Hour), now.Add(23*time.Hour), ""),
			fastPathTestSchedule("alice-secret-sched", "0 4 * * *", false, lib.TriggerOriginUser, discordBackend, aliceSubj, "Succeeded", now.Add(-1*time.Hour), now.Add(23*time.Hour), ""),
		},
	}
	r.g.fastPathReports = fakeConsoleReader{
		reports: map[string]map[string]*ScheduledReport{
			lib.ScheduledReportsBucket: {
				"builtin-audit.t1": {
					JobKey: "builtin-audit", TriggerName: "schedule/builtin-audit", Origin: lib.TriggerOriginBuiltin,
					FinishedAt: now.Add(-1 * time.Hour), State: lib.StateCompleted, Silent: true,
				},
				"alice-secret-job.t2": {
					JobKey: "alice-secret-job", TriggerName: "schedule/alice-secret-job", Origin: lib.TriggerOriginUser,
					Creator: &alice, FinishedAt: now.Add(-30 * time.Minute), State: lib.StateCompleted, Text: "Private Alice output",
				},
			},
		},
	}

	for i, kind := range []string{"", "unknown-room"} {
		schedConv := fmt.Sprintf("discord:g1/thread-fp-unk-sched-%d", i)
		r.adapter.inbox <- InboundMessage{Conversation: schedConv, Kind: kind, AuthorID: "1001", MessageID: fmt.Sprintf("fp-us-%d", i), Text: "/schedules"}
		waitFor(t, "unknown kind schedules reply", func() bool { return len(r.adapter.postTexts()) >= i*2+1 })
		if got := r.adapter.postTexts()[len(r.adapter.postTexts())-1]; strings.Contains(got, "alice-secret-sched") {
			t.Fatalf("Kind=%q leaked personal schedule:\n%s", kind, got)
		}

		overConv := fmt.Sprintf("discord:g1/thread-fp-unk-over-%d", i)
		r.adapter.inbox <- InboundMessage{Conversation: overConv, Kind: kind, AuthorID: "1001", MessageID: fmt.Sprintf("fp-uo-%d", i), Text: "/overnight"}
		waitFor(t, "unknown kind overnight reply", func() bool { return len(r.adapter.postTexts()) >= i*2+2 })
		if got := r.adapter.postTexts()[len(r.adapter.postTexts())-1]; strings.Contains(got, "alice-secret-job") {
			t.Fatalf("Kind=%q leaked personal report:\n%s", kind, got)
		}
	}
}

func TestFastPathOvernightFallsThroughWhenScanTruncatedInWindow(t *testing.T) {
	t.Parallel()
	now := time.Date(2026, 12, 23, 18, 0, 0, 0, time.UTC)
	r := startRig(t)
	r.g.fastPathClock = func() time.Time { return now }

	// 1. 205 reports all within 24h -> hits fastPathReportScanMax inside window -> falls through.
	allRecent := make(map[string]*ScheduledReport, fastPathReportScanMax+5)
	for i := 0; i < fastPathReportScanMax+5; i++ {
		allRecent[fmt.Sprintf("job.t%03d", i)] = &ScheduledReport{
			JobKey: "job", TriggerName: "schedule/job", Origin: lib.TriggerOriginBuiltin,
			FinishedAt: now.Add(-time.Duration(i+1) * time.Minute),
			State:      lib.StateCompleted, Silent: true,
		}
	}
	r.g.fastPathReports = fakeConsoleReader{
		reports: map[string]map[string]*ScheduledReport{lib.ScheduledReportsBucket: allRecent},
	}
	sessionRigTurn(r, "discord:g1/thread-fp-trunc-in", "fp-tr1", "/overnight")
	waitFor(t, "truncated in-window scan falls through", func() bool {
		return len(inSubjectEnvelopes(t, r.url, "platform")) == 1
	})

	// 2. 205 reports where the oldest scanned entry has zero FinishedAt -> falls through.
	withZero := make(map[string]*ScheduledReport, fastPathReportScanMax+5)
	revs := make(map[string]uint64, fastPathReportScanMax+5)
	for i := 0; i < fastPathReportScanMax+5; i++ {
		key := fmt.Sprintf("job.z%03d", i)
		revs[key] = uint64(1000 - i)
		ts := now.Add(-time.Duration(i+1) * time.Minute)
		if i == fastPathReportScanMax-1 {
			ts = time.Time{} // boundary entry has zero timestamp
		}
		withZero[key] = &ScheduledReport{
			JobKey: "job", TriggerName: "schedule/job", Origin: lib.TriggerOriginBuiltin,
			FinishedAt: ts, State: lib.StateCompleted, Silent: true,
		}
	}
	r.g.fastPathReports = fakeConsoleReader{
		reports:   map[string]map[string]*ScheduledReport{lib.ScheduledReportsBucket: withZero},
		revisions: revs,
	}
	sessionRigTurn(r, "discord:g1/thread-fp-trunc-zero", "fp-tr2", "/overnight")
	waitFor(t, "truncated zero-timestamp boundary falls through", func() bool {
		return len(inSubjectEnvelopes(t, r.url, "platform")) == 2
	})

	// 3. 205 reports where only the newest 3 are within 24h and the rest are >24h old -> answers cleanly.
	mostlyOld := make(map[string]*ScheduledReport, fastPathReportScanMax+5)
	for i := 0; i < fastPathReportScanMax+5; i++ {
		ts := now.Add(-time.Duration(30*60+i) * time.Minute)
		if i < 3 {
			ts = now.Add(-time.Duration(i+1) * time.Minute)
		}
		mostlyOld[fmt.Sprintf("job.o%03d", i)] = &ScheduledReport{
			JobKey: "job", TriggerName: "schedule/job", Origin: lib.TriggerOriginBuiltin,
			FinishedAt: ts, State: lib.StateCompleted, Silent: true,
		}
	}
	r.g.fastPathReports = fakeConsoleReader{
		reports: map[string]map[string]*ScheduledReport{lib.ScheduledReportsBucket: mostlyOld},
	}
	sessionRigTurn(r, "discord:g1/thread-fp-trunc-ok", "fp-tr3", "/overnight")
	waitFor(t, "non-truncated window answers cleanly", postedContaining(r, "3 scheduled runs finished in the last 24 hours (3 clean)."))
	if n := len(inSubjectEnvelopes(t, r.url, "platform")); n != 2 {
		t.Fatalf("non-truncated overnight submitted unexpected task: got %d, want 2", n)
	}
}

type blockingResolvedScope struct {
	blockLoad    bool
	blockListing bool
	doc          *resolvedScope
}

func (b *blockingResolvedScope) load(ctx context.Context) (*resolvedScope, error) {
	if b.blockLoad {
		<-ctx.Done()
		return nil, ctx.Err()
	}
	return b.doc, nil
}

func (b *blockingResolvedScope) clustersOf(doc *resolvedScope) (map[string]resolvedClusters, bool) {
	return b.clustersOfContext(context.Background(), doc)
}

func (b *blockingResolvedScope) clustersOfContext(ctx context.Context, doc *resolvedScope) (map[string]resolvedClusters, bool) {
	if b.blockListing {
		<-ctx.Done()
		return nil, false
	}
	return resolvedClustersOf(doc)
}

func (b *blockingResolvedScope) listedFromConfigMap(*resolvedScope) bool { return true }

func TestFastPathClustersHonorsContextCancellation(t *testing.T) {
	t.Parallel()
	now := time.Date(2026, 12, 23, 18, 0, 0, 0, time.UTC)
	scopeJSON := `{"present":true,"projects":["proj-a"]}`
	scopeFile := filepath.Join(t.TempDir(), "scope.json")
	if err := os.WriteFile(scopeFile, []byte(scopeJSON), 0o600); err != nil {
		t.Fatal(err)
	}
	decl := scopeFrom(t, scopeJSON)
	doc := &resolvedScope{
		V:          resolvedScopeVersion,
		ResolvedAt: now.UTC().Format(time.RFC3339),
		MemberHash: memberHash(decl),
		State:      resolvedScopeStateOK,
	}

	for _, tc := range []struct {
		name string
		src  *blockingResolvedScope
	}{
		{"load blocks", &blockingResolvedScope{blockLoad: true}},
		{"listing blocks", &blockingResolvedScope{blockListing: true, doc: doc}},
	} {
		t.Run(tc.name, func(t *testing.T) {
			g := &Gateway{
				cfg:           &Config{ScopeFile: scopeFile},
				resolvedScope: tc.src,
			}
			ctx, cancel := context.WithTimeout(context.Background(), 25*time.Millisecond)
			defer cancel()
			start := time.Now()
			if _, ok := g.fastPathClustersReply(ctx, now); ok {
				t.Fatal("expected fastPathClustersReply to fall through on canceled context")
			}
			if elapsed := time.Since(start); elapsed > time.Second {
				t.Fatalf("fastPathClustersReply ignored context cancellation (took %v)", elapsed)
			}
		})
	}
}

func TestFastPathSnippetExactLengthAndCodeFences(t *testing.T) {
	t.Parallel()
	// Exact 120 runes must NOT be truncated to 119 + "…".
	exact120 := strings.Repeat("é", fastPathSnippetRunes)
	if got := fastPathSnippet(exact120); got != exact120 {
		t.Fatalf("120-rune snippet truncated: len=%d got=%q", utf8.RuneCountInString(got), got)
	}
	// 121 runes truncates to 119 + "…" (120 runes total).
	over121 := strings.Repeat("é", fastPathSnippetRunes+1)
	got121 := fastPathSnippet(over121)
	if n := utf8.RuneCountInString(got121); n != fastPathSnippetRunes || !strings.HasSuffix(got121, fastPathEllipsis) {
		t.Fatalf("121-rune snippet = %d runes (%q), want %d ending in %q", n, got121, fastPathSnippetRunes, fastPathEllipsis)
	}
	// Exact 80-rune cardStopTitle also stays untruncated.
	exact80 := strings.Repeat("a", cardStopTitleRunes)
	if got := cardStopTitle(exact80); got != exact80 {
		t.Fatalf("80-rune cardStopTitle truncated: got %q", got)
	}
	// Fenced code blocks (backtick and tilde) are skipped until closed.
	backtickReport := "```yaml\napiVersion: v1\nkind: Pod\n```\nCheckout pod is crashlooping."
	if got := fastPathSnippet(backtickReport); got != "Checkout pod is crashlooping․" {
		t.Fatalf("backtick fence snippet = %q, want post-fence prose", got)
	}
	tildeReport := "~~~bash\nkubectl get pods\n~~~\nSecond line after tilde fence"
	if got := fastPathSnippet(tildeReport); got != "Second line after tilde fence" {
		t.Fatalf("tilde fence snippet = %q, want post-fence prose", got)
	}
	onlyFence := "```\nonly code here\n```"
	if got := fastPathSnippet(onlyFence); got != "" {
		t.Fatalf("fence-only snippet = %q, want empty", got)
	}
}

func TestFastPathReportLineNoRawTokens(t *testing.T) {
	t.Parallel()
	now := time.Date(2026, 12, 23, 18, 0, 0, 0, time.UTC)
	cases := []struct {
		name   string
		report *ScheduledReport
		want   string
		forbid string
	}{
		{
			name:   "unmapped cause becomes plain failed",
			report: &ScheduledReport{JobKey: "j1", FinishedAt: now.Add(-time.Hour), State: lib.StateCompleted, Cause: "internal_exec_crash"},
			want:   "• j1 — failed, 1h ago",
			forbid: "internal_exec_crash",
		},
		{
			name:   "input-required mapped to plain words",
			report: &ScheduledReport{JobKey: "j2", FinishedAt: now.Add(-time.Hour), State: lib.StateInputRequired},
			want:   "• j2 — waiting for input, 1h ago",
			forbid: "input-required",
		},
		{
			name:   "auth-required mapped to plain words",
			report: &ScheduledReport{JobKey: "j3", FinishedAt: now.Add(-time.Hour), State: lib.StateAuthRequired},
			want:   "• j3 — needs authorization, 1h ago",
			forbid: "auth-required",
		},
		{
			name:   "unknown state mapped to plain words",
			report: &ScheduledReport{JobKey: "j4", FinishedAt: now.Add(-time.Hour), State: lib.TaskState("weird-raw-state")},
			want:   "• j4 — did not complete, 1h ago",
			forbid: "weird-raw-state",
		},
	}
	for _, tc := range cases {
		got := formatFastPathReportLine(tc.report, false, now)
		if got != tc.want {
			t.Errorf("%s: got %q, want %q", tc.name, got, tc.want)
		}
		if strings.Contains(got, tc.forbid) {
			t.Errorf("%s: leaked raw token %q in %q", tc.name, tc.forbid, got)
		}
	}
}
