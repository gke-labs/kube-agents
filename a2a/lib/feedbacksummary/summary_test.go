package feedbacksummary

import (
	"encoding/json"
	"os"
	"path/filepath"
	"strings"
	"testing"
	"time"
)

var summaryNow = time.Date(2026, 10, 21, 12, 0, 0, 0, time.UTC)

// summaryCR is the shared PlatformAgent fixture (testdata/platformagent.json),
// which the gateway's and the web console's tests read too, so the three
// render one install.
func summaryCR() map[string]any {
	raw, err := os.ReadFile(filepath.Join("testdata", "platformagent.json"))
	if err != nil {
		panic(err)
	}
	var cr map[string]any
	if err := json.Unmarshal(raw, &cr); err != nil {
		panic(err)
	}
	return cr
}

// summaryTasks is the roll-up the gateway's record fixture folds to.
var summaryTasks = TaskRollup{Total: 6, Ended: 3, Cancelled: 2, Active: 1, Cron: 1, Event: 1, Chat: 4}

func TestWindowClampsToTheSessionTTL(t *testing.T) {
	if got := Window(0); got != DefaultWindow {
		t.Fatalf("Window(0) = %v, want the full window", got)
	}
	if got := Window(30 * 24 * time.Hour); got != DefaultWindow {
		t.Fatalf("Window(30d) = %v, want the full window", got)
	}
	if got := Window(7 * 24 * time.Hour); got != 7*24*time.Hour {
		t.Fatalf("Window(7d) = %v, want 7d", got)
	}
	if got := Window(6 * time.Hour); got != 24*time.Hour {
		t.Fatalf("Window(6h) = %v, want the one-day floor", got)
	}
	if got := Window(100 * time.Hour); got != 4*24*time.Hour {
		t.Fatalf("Window(100h) = %v, want four whole days, the window the label names", got)
	}
}

func TestRenderUsageSummaryHasTheScriptsShapeAndNoIdentifier(t *testing.T) {
	text := Render(summaryNow, summaryCR(), "v1.33.4-gke.1234000", DefaultWindow, summaryTasks, true)
	lines := strings.Split(text, "\n")
	if lines[0] != "```" || lines[len(lines)-1] != "```" {
		t.Fatalf("the block must be fenced, got first %q last %q", lines[0], lines[len(lines)-1])
	}
	if len(lines) > usageSummaryMaxLines {
		t.Fatalf("block is %d lines, cap %d", len(lines), usageSummaryMaxLines)
	}
	for _, want := range []string{
		"kube-agents usage & feedback summary (2026-10-21)",
		"  peopleSeen30d: 11 (as the gateway reports)\n  proposals by origin: chat 3, drift 1 (as the agent reports)\n",
		"  version: 0.14.0", "  mode: next", "\n  model: vertex_ai/claude-opus-5\n", "  kubernetes: v1.33.4-gke.1234000",
		"  installed: 19 days; ready: true", "  interfaces: googlechat, slack",
		"  toolExecutionsTotal: 19127\n  toolExecutionsBlockedTotal: 142\n  brokerFailuresTotal: 3\n",
		"  eventsIngestedTotal: 10\n  chatTurnsErroredTotal: 2\n  backgroundTasksGaveUpTotal: 1\n  negativeFeedbackTotal: 0\n",
		"  sessionsTotal: 7\n  chatSessionsTotal: 4\n", "  remediationsProposedTotal: 4\n",
		"  remediationsMergedTotal: 1 (as the forge reports)\n", "  proposalsAuthored: 6 (as the forge reports)\n",
		"  remediationsOpen: 2 (as the forge reports)\n", "  remediationsClosedUnmergedTotal: 3 (as the forge reports)\n",
		"  proposalHumanTouches: 5 (as the forge reports)\n",
		"  peopleSeen7d: 3 (as the gateway reports)\n", "  peopleSeen30d: 11 (as the gateway reports)\n",
		"  lastActive: 2026-10-21T11:34:06Z\n  lastHumanActive: 2026-10-20T09:15:00Z",
		"gateway tasks (14 days): 6 (ended 3, cancelled 2, active 1)\n  by trigger: cron 1, event 1, chat 4\n",
		"performance:\n  tokens (since install): in 1200100 / out 34000\n  spend (since install): 3.03 USD\n" + usageSummaryLatencyNote + "\n",
		"  Rating:", "  What worked well:", "  What failed or was slow:",
	} {
		if !strings.Contains(text, want) {
			t.Errorf("block lacks %q:\n%s", want, text)
		}
	}
	for _, forbidden := range []string{"prod-eu-1", "acme-platform-prod", "kubeagents-system", "us-central1", "acme-scope-dev", "acme/gitops", "123456789", "t1"} {
		if strings.Contains(text, forbidden) {
			t.Errorf("block carries %q", forbidden)
		}
	}
	if leaked := auditUsageSummary(text, usageIdentifiers(summaryCR())); len(leaked) != 0 {
		t.Errorf("audit of a clean block reported %v", leaked)
	}
}

func TestRenderUsageSummaryPrintsNoReadingForAnAbsentReading(t *testing.T) {
	cr := summaryCR()
	cr["status"].(map[string]any)["usage"] = map[string]any{"remediationsOpen": int64(0), "peopleSeen7d": int64(0)}
	text := Render(summaryNow, cr, "", DefaultWindow, TaskRollup{}, false)
	for _, reading := range []string{"remediationsMergedTotal", "proposalsAuthored", "remediationsClosedUnmergedTotal", "proposalHumanTouches", "proposalsMergedUntouched"} {
		if want := "  " + reading + ": no reading (as the forge reports)\n"; !strings.Contains(text, want) {
			t.Errorf("block lacks %q:\n%s", want, text)
		}
	}
	for _, want := range []string{
		"  remediationsOpen: 0 (as the forge reports)\n",
		"  peopleSeen7d: 0 (as the gateway reports)\n",
		"  peopleSeen30d: no reading (as the gateway reports)\n",
	} {
		if !strings.Contains(text, want) {
			t.Errorf("block lacks %q:\n%s", want, text)
		}
	}
	for _, counter := range []string{"clustersRegistered", "chatSessionsTotal", "toolExecutionsTotal", "remediationsProposedTotal"} {
		if want := "  " + counter + ": 0\n"; !strings.Contains(text, want) {
			t.Errorf("block lacks %q:\n%s", want, text)
		}
	}
	for _, field := range usageSummaryCounters {
		if field == "remediationsAppliedTotal" {
			t.Error("usageSummaryCounters still names the retired remediationsAppliedTotal")
		}
	}
	if leaked := auditUsageSummary(text, usageIdentifiers(cr)); len(leaked) != 0 {
		t.Errorf("audit of a clean block reported %v", leaked)
	}
}

// summaryOriginCR is the fixture with every origin reading set to the given
// values (zero for any field not named), or with none of them when origins is nil.
func summaryOriginCR(origins map[string]int64) map[string]any {
	cr := summaryCR()
	usage := cr["status"].(map[string]any)["usage"].(map[string]any)
	for _, field := range usageSummaryOriginFields {
		delete(usage, field)
		if origins != nil {
			usage[field] = origins[field]
		}
	}
	return cr
}

func TestRenderUsageSummaryOriginLineListsNonZeroOriginsInTheTableOrder(t *testing.T) {
	cr := summaryOriginCR(map[string]int64{"proposalsFromOther": 4, "proposalsFromChat": 3, "proposalsFromEvent": 1, "proposalsFromAudit": 2})
	text := Render(summaryNow, cr, "", DefaultWindow, TaskRollup{}, false)
	if want := "\n  proposals by origin: chat 3, event 1, audit 2, other 4 (as the agent reports)\n"; !strings.Contains(text, want) {
		t.Fatalf("block lacks %q:\n%s", want, text)
	}
	if n := strings.Count(text, usageSummaryOriginLinePrefix); n != 1 {
		t.Fatalf("block has %d origin lines, want 1", n)
	}
}

func TestRenderUsageSummaryOriginLinePrintsNoneWhenEveryOriginReadsZero(t *testing.T) {
	text := Render(summaryNow, summaryOriginCR(map[string]int64{}), "", DefaultWindow, TaskRollup{}, false)
	if want := "\n  proposals by origin: none (as the agent reports)\n"; !strings.Contains(text, want) {
		t.Fatalf("block lacks %q:\n%s", want, text)
	}
}

func TestRenderUsageSummaryOriginLinePrintsNoReadingWhenTheOriginsAreAbsent(t *testing.T) {
	want := "\n  proposals by origin: no reading (as the agent reports)\n"
	for name, cr := range map[string]map[string]any{"absent": summaryOriginCR(nil), "empty resource": {}} {
		if text := Render(summaryNow, cr, "", DefaultWindow, TaskRollup{}, false); !strings.Contains(text, want) {
			t.Errorf("%s: block lacks %q:\n%s", name, want, text)
		}
	}
}

// TestRenderUsageSummaryOriginLineListsThePresentNonZeroOriginsOfAPartialStatus:
// a status with some of the nine prints the present non-zero ones; the script
// asserts the same lines.
func TestRenderUsageSummaryOriginLineListsThePresentNonZeroOriginsOfAPartialStatus(t *testing.T) {
	cr := summaryOriginCR(nil)
	usage := cr["status"].(map[string]any)["usage"].(map[string]any)
	usage["proposalsFromChat"] = int64(2)
	usage["proposalsFromDrift"] = int64(0)
	if want, text := "\n  proposals by origin: chat 2 (as the agent reports)\n", Render(summaryNow, cr, "", DefaultWindow, TaskRollup{}, false); !strings.Contains(text, want) {
		t.Fatalf("block lacks %q:\n%s", want, text)
	}
	delete(usage, "proposalsFromChat")
	if want, text := "\n  proposals by origin: none (as the agent reports)\n", Render(summaryNow, cr, "", DefaultWindow, TaskRollup{}, false); !strings.Contains(text, want) {
		t.Fatalf("block lacks %q:\n%s", want, text)
	}
}

func TestUsageSummaryOriginFieldsAreTheNineStatusFieldsInTheTableOrder(t *testing.T) {
	var want []string
	for _, origin := range []string{"Chat", "Console", "Api", "Event", "Drift", "Audit", "Scheduled", "Issue", "Other"} {
		want = append(want, "proposalsFrom"+origin)
	}
	if strings.Join(usageSummaryOriginFields, ",") != strings.Join(want, ",") {
		t.Fatalf("usageSummaryOriginFields = %v, want %v", usageSummaryOriginFields, want)
	}
}

func TestRenderUsageSummaryDegradesWhenSourcesAreMissing(t *testing.T) {
	text := Render(summaryNow, map[string]any{}, "", 7*24*time.Hour, TaskRollup{}, false)
	for _, want := range []string{"  version: unknown", "  mode: next", "  kubernetes: unavailable", "  installed: unknown; ready: unknown", "  interfaces: none", "  toolExecutionsTotal: 0", "  toolExecutionsBlockedTotal: 0", "  brokerFailuresTotal: 0", "  chatTurnsErroredTotal: 0", "  backgroundTasksGaveUpTotal: 0", "  lastActive: never", "  lastHumanActive: never", "performance:\n  tokens (since install): in 0 / out 0\n  spend (since install): 0.00 USD\n", "gateway tasks (7 days): unavailable"} {
		if !strings.Contains(text, want) {
			t.Errorf("block lacks %q:\n%s", want, text)
		}
	}
	if len(strings.Split(text, "\n")) > usageSummaryMaxLines {
		t.Fatal("block over the cap")
	}
}

// TestRenderUsageSummaryModelLineReadsStatusInference: the line is the
// status pair; a present-but-empty key and an absent key both print
// unavailable, since the gateway reads no LiteLLM config to fall back to.
func TestRenderUsageSummaryModelLineReadsStatusInference(t *testing.T) {
	for name, inference := range map[string]any{
		"empty":         map[string]any{},
		"provider only": map[string]any{"provider": "vertex_ai"},
		"not a map":     "vertex_ai/claude-opus-5",
		"absent":        nil,
	} {
		cr := summaryCR()
		status := cr["status"].(map[string]any)
		if inference == nil {
			delete(status, "inference")
		} else {
			status["inference"] = inference
		}
		text := Render(summaryNow, cr, "", DefaultWindow, TaskRollup{}, false)
		if !strings.Contains(text, "\n  model: unavailable\n") {
			t.Errorf("%s: block lacks the unavailable model line:\n%s", name, text)
		}
	}
	if text := Render(summaryNow, map[string]any{}, "", DefaultWindow, TaskRollup{}, false); !strings.Contains(text, "\n  model: unavailable\n") {
		t.Errorf("an empty resource must print the unavailable model line:\n%s", text)
	}
}

// TestRenderUsageSummaryReasoningEffortLineFollowsTheModelLine: the effort line
// prints the status value under the model line, unset when a known model has none,
// and unavailable whenever the model line is.
func TestRenderUsageSummaryReasoningEffortLineFollowsTheModelLine(t *testing.T) {
	cr := summaryCR()
	status := cr["status"].(map[string]any)
	inference := status["inference"].(map[string]any)
	inference["reasoningEffort"] = "high"
	if text := Render(summaryNow, cr, "", DefaultWindow, TaskRollup{}, false); !strings.Contains(text, "\n  model: vertex_ai/claude-opus-5\n  reasoning effort: high\n") {
		t.Errorf("block lacks the effort line under the model line:\n%s", text)
	}
	delete(inference, "reasoningEffort")
	if text := Render(summaryNow, cr, "", DefaultWindow, TaskRollup{}, false); !strings.Contains(text, "\n  reasoning effort: unset\n") {
		t.Errorf("a known model with no effort must print unset:\n%s", text)
	}
	for name, value := range map[string]any{
		"empty":         map[string]any{},
		"provider only": map[string]any{"provider": "vertex_ai", "reasoningEffort": "high"},
		"absent":        nil,
	} {
		if value == nil {
			delete(status, "inference")
		} else {
			status["inference"] = value
		}
		if text := Render(summaryNow, cr, "", DefaultWindow, TaskRollup{}, false); !strings.Contains(text, "\n  model: unavailable\n  reasoning effort: unavailable\n") {
			t.Errorf("%s: the effort must be unavailable with the model:\n%s", name, text)
		}
	}
}

// TestRenderUsageSummaryEnvironmentLinesFollowTheSharedKeys: the environment
// block prints usageSummaryEnvironmentKeys in order, one line each, and the
// whole block stays under the cap with the model line in it.
func TestRenderUsageSummaryEnvironmentLinesFollowTheSharedKeys(t *testing.T) {
	text := Render(summaryNow, summaryCR(), "v1", DefaultWindow, summaryTasks, true)
	env := strings.SplitN(strings.SplitN(text, "environment:\n", 2)[1], "\nusage:", 2)[0]
	var keys []string
	for _, line := range strings.Split(env, "\n") {
		keys = append(keys, strings.TrimSpace(strings.SplitN(line, ":", 2)[0]))
	}
	if strings.Join(keys, ",") != strings.Join(usageSummaryEnvironmentKeys, ",") {
		t.Fatalf("environment keys = %v, want %v", keys, usageSummaryEnvironmentKeys)
	}
	if n := len(strings.Split(text, "\n")); n > usageSummaryMaxLines {
		t.Fatalf("block is %d lines, cap %d", n, usageSummaryMaxLines)
	}
}

// TestUsageSummaryWithoutFixedLinesDropsTheModelLine: the audit's input is
// the block less the model line; every other line stays audited.
func TestUsageSummaryWithoutFixedLinesDropsTheModelLine(t *testing.T) {
	text := "```\n  mode: next\n  model: x/prod-eu-1\n  kubernetes: prod-eu-1\n```"
	got := usageSummaryWithoutFixedLines(text)
	if strings.Contains(got, "model:") || !strings.Contains(got, "  kubernetes: prod-eu-1") {
		t.Fatalf("usageSummaryWithoutFixedLines = %q", got)
	}
	if want := len(strings.Split(text, "\n")) - 1; len(strings.Split(got, "\n")) != want {
		t.Fatalf("dropped more than one line: %q", got)
	}
	if leaked := auditUsageSummary(got, []string{"prod-eu-1"}); len(leaked) != 1 {
		t.Fatalf("the rest of the block must stay audited, got %v", leaked)
	}
}

// TestUsageSummaryWithoutFixedLinesDropsTheOriginLine: the origin line goes
// with the model line, and exactly those two.
func TestUsageSummaryWithoutFixedLinesDropsTheOriginLine(t *testing.T) {
	text := "```\n  model: x/y\n  proposals by origin: chat 3 (as the agent reports)\n  kubernetes: prod-eu-1\n```"
	got := usageSummaryWithoutFixedLines(text)
	if strings.Contains(got, "model:") || strings.Contains(got, usageSummaryOriginLinePrefix) {
		t.Fatalf("usageSummaryWithoutFixedLines = %q", got)
	}
	if want := len(strings.Split(text, "\n")) - 2; len(strings.Split(got, "\n")) != want {
		t.Fatalf("dropped other than the two fixed lines: %q", got)
	}
	if leaked := auditUsageSummary(got, []string{"prod-eu-1"}); len(leaked) != 1 {
		t.Fatalf("the rest of the block must stay audited, got %v", leaked)
	}
}

// TestAuditDoesNotRefuseAClusterNamedForAnOriginOnTheOriginLine: the origin
// line prints origin words a cluster may be named; the line is removed before
// the audit, and the same name anywhere else is still refused.
func TestAuditDoesNotRefuseAClusterNamedForAnOriginOnTheOriginLine(t *testing.T) {
	cr := summaryCR()
	cr["spec"].(map[string]any)["scope"].(map[string]any)["clusters"] = []any{"chat", "drift"}
	ids := usageIdentifiers(cr)
	if !contains(ids, "chat") || !contains(ids, "drift") {
		t.Fatalf("fixture: identifiers lack chat or drift: %v", ids)
	}
	text := Render(summaryNow, cr, "v1", DefaultWindow, TaskRollup{}, false)
	if !strings.Contains(text, "\n  proposals by origin: chat 3, drift 1 (as the agent reports)\n") {
		t.Fatalf("fixture: the origin line does not name chat and drift:\n%s", text)
	}
	if leaked := auditUsageSummary(text, ids); len(leaked) != 2 || !contains(leaked, "chat") || !contains(leaked, "drift") {
		t.Fatalf("fixture: the unstripped block should name chat and drift, audit = %v", leaked)
	}
	if leaked := auditUsageSummary(usageSummaryWithoutFixedLines(text), ids); len(leaked) != 0 {
		t.Fatalf("the origin line was the reason for a refusal: %v", leaked)
	}
	elsewhere := strings.Replace(text, "  lastActive:", "  cluster: drift\n  lastActive:", 1)
	if leaked := auditUsageSummary(usageSummaryWithoutFixedLines(elsewhere), ids); len(leaked) != 1 || leaked[0] != "drift" {
		t.Fatalf("drift outside the origin line must be refused, audit = %v", leaked)
	}
}

// TestTheTriggerLineListsTheNonZeroTriggersAndIsAuditedOut: the trigger line
// prints the non-zero counts in usageSummaryTriggerOrder, is left out when
// there are none or no roll-up, and, like the origin line, is removed before
// the audit, so a cluster named for a trigger word is refused only elsewhere.
func TestTheTriggerLineListsTheNonZeroTriggersAndIsAuditedOut(t *testing.T) {
	cr := summaryCR()
	cr["spec"].(map[string]any)["scope"].(map[string]any)["clusters"] = []any{"cron", "event", "trigger"}
	ids := usageIdentifiers(cr)
	text := Render(summaryNow, cr, "v1", DefaultWindow, TaskRollup{Total: 3, Ended: 3, Cron: 2, Event: 1}, true)
	if !strings.Contains(text, "\ngateway tasks (14 days): 3 (ended 3)\n  by trigger: cron 2, event 1\nfeedback:\n") {
		t.Fatalf("trigger line:\n%s", text)
	}
	if leaked := auditUsageSummary(text, ids); len(leaked) != 3 {
		t.Fatalf("fixture: the unstripped block should name all three, audit = %v", leaked)
	}
	if leaked := auditUsageSummary(usageSummaryWithoutFixedLines(text), ids); len(leaked) != 0 {
		t.Fatalf("the trigger line was the reason for a refusal: %v", leaked)
	}
	if got, n := Answer(summaryNow, cr, "v1", DefaultWindow, TaskRollup{Total: 3, Ended: 3, Cron: 2, Event: 1}, true); n != 0 || got != text {
		t.Fatalf("Answer refused a block whose only trigger words are on the trigger line: %d", n)
	}
	elsewhere := strings.Replace(text, "  lastActive:", "  cluster: event\n  lastActive:", 1)
	if leaked := auditUsageSummary(usageSummaryWithoutFixedLines(elsewhere), ids); len(leaked) != 1 || leaked[0] != "event" {
		t.Fatalf("event outside the trigger line must be refused, audit = %v", leaked)
	}
	for _, tasks := range []TaskRollup{{}, {Total: 2, Ended: 2}} {
		if text := Render(summaryNow, summaryCR(), "v1", DefaultWindow, tasks, true); strings.Contains(text, usageSummaryTriggerLinePrefix) {
			t.Errorf("roll-up %+v printed a trigger line:\n%s", tasks, text)
		}
	}
	if text := Render(summaryNow, summaryCR(), "v1", DefaultWindow, summaryTasks, false); strings.Contains(text, usageSummaryTriggerLinePrefix) {
		t.Errorf("an unavailable roll-up printed a trigger line:\n%s", text)
	}
	if want := []string{"cron", "event", "chat", "unknown"}; strings.Join(usageSummaryTriggerOrder, ",") != strings.Join(want, ",") || len(TaskRollup{}.byTrigger()) != len(want) {
		t.Fatalf("usageSummaryTriggerOrder = %v, byTrigger has %d", usageSummaryTriggerOrder, len(TaskRollup{}.byTrigger()))
	}
}

func TestUsageIdentifiersAreTheNamingSubtreesStringsButNotSettings(t *testing.T) {
	ids := usageIdentifiers(summaryCR())
	for _, want := range []string{"platform-agent", "kubeagents-system", "prod-eu-1", "acme-platform-prod", "us-central1", "acme-scope-dev", "acme/gitops"} {
		if !contains(ids, want) {
			t.Errorf("identifiers lack %q: %v", want, ids)
		}
	}
	for _, unwanted := range []string{"0.14.0", "next", "true", "OTEL_SDK_DISABLED", "123456789"} {
		if contains(ids, unwanted) {
			t.Errorf("identifiers carry the setting %q", unwanted)
		}
	}
}

func TestAuditUsageSummaryMatchesWholeTokensAndSkipsTheTemplate(t *testing.T) {
	if got := auditUsageSummary("on prod-eu-1 next", []string{"prod-eu-1", "next", "kube-agents"}); len(got) != 1 || got[0] != "prod-eu-1" {
		t.Fatalf("audit = %v, want [prod-eu-1]", got)
	}
	if got := auditUsageSummary("version: 0.14.0-rc", []string{"0.14.0"}); len(got) != 0 {
		t.Fatalf("audit matched inside a token: %v", got)
	}
}

// TestAuditSkipsTheBlocksOwnVocabulary: a spec string spelled like a bucket,
// an interface the operator can write, the default mode or a notice word is
// not refused for the line the template prints anyway; a name is.
func TestAuditSkipsTheBlocksOwnVocabulary(t *testing.T) {
	text := Render(summaryNow, summaryCR(), "v1.33.4-gke.1234000", DefaultWindow, TaskRollup{Total: 3, Ended: 1, Cancelled: 1, Active: 1}, true)
	for _, word := range []string{usageBucketEnded, usageBucketCancelled, usageBucketActive, "slack"} {
		if !strings.Contains(text, word) {
			t.Fatalf("fixture: %q is not in the block", word)
		}
	}
	vocabulary := append([]string{usageBucketEnded, usageBucketCancelled, usageBucketActive, "next", "unavailable", "tasks", "performance"}, usageSummaryInterfaceWords...)
	if leaked := auditUsageSummary(text, vocabulary); len(leaked) != 0 {
		t.Fatalf("the audit refused the block's own words: %v", leaked)
	}
	if leaked := auditUsageSummary(text+"\ncluster: prod-eu-1", []string{"prod-eu-1"}); len(leaked) != 1 {
		t.Fatalf("a name must still be refused, got %v", leaked)
	}
}

func contains(list []string, want string) bool {
	for _, item := range list {
		if item == want {
			return true
		}
	}
	return false
}

// topToolsFixture is the shared render fixture: status.usage.topTools as the
// operator writes it and the lines both renderers must print for it; the
// script's test_feedback_summary.py renders the same file through its status
// fallback against the same lines.
func topToolsFixture(t *testing.T) (rows []any, lines []string) {
	t.Helper()
	raw, err := os.ReadFile(filepath.Join("..", "..", "..", "agents", "platform", "scripts", "testdata", "feedback_summary_top_tools.json"))
	if err != nil {
		t.Fatalf("reading the fixture: %v", err)
	}
	var fixture struct {
		TopTools []any    `json:"topTools"`
		Lines    []string `json:"lines"`
	}
	if err := json.Unmarshal(raw, &fixture); err != nil {
		t.Fatalf("parsing the fixture: %v", err)
	}
	return fixture.TopTools, fixture.Lines
}

// The tools block is the script's, byte for byte, from the status: the shared
// fixture's rows render to its lines, between lastHumanActive and performance,
// and the block stays under its cap with the five rows and every reading.
func TestRenderUsageSummaryPrintsTheTopToolsFromTheStatus(t *testing.T) {
	rows, want := topToolsFixture(t)
	cr := summaryCR()
	cr["status"].(map[string]any)["usage"].(map[string]any)["topTools"] = rows
	text := Render(summaryNow, cr, "v1.33.4-gke.1234000", DefaultWindow, summaryTasks, true)
	block := "  lastHumanActive: 2026-10-20T09:15:00Z\n" + strings.Join(want, "\n") + "\n" + usageSummaryPerformanceHeader + "\n"
	if !strings.Contains(text, block) {
		t.Fatalf("block lacks the fixture's tools lines in place:\n%s", text)
	}
	if n := len(strings.Split(text, "\n")); n > usageSummaryMaxLines {
		t.Fatalf("block is %d lines with five rows, cap %d", n, usageSummaryMaxLines)
	}
	if leaked := auditUsageSummary(text, usageIdentifiers(cr)); len(leaked) != 0 {
		t.Errorf("audit of a clean block reported %v", leaked)
	}
}

// An absent field prints unavailable, the script's word for a broker it could
// not read; an empty list prints none; a list past five rows is cut to five,
// and a row that is not an object is skipped.
func TestRenderUsageSummaryTopToolsDegrade(t *testing.T) {
	cr := summaryCR()
	text := Render(summaryNow, cr, "", DefaultWindow, TaskRollup{}, false)
	if want := "\ntools (top 5, since broker start): unavailable\n" + usageSummaryPerformanceHeader + "\n"; !strings.Contains(text, want) {
		t.Errorf("block lacks %q:\n%s", want, text)
	}
	usage := cr["status"].(map[string]any)["usage"].(map[string]any)
	usage["topTools"] = []any{}
	if text := Render(summaryNow, cr, "", DefaultWindow, TaskRollup{}, false); !strings.Contains(text, "\ntools (top 5, since broker start): none\n") {
		t.Errorf("an empty list did not print none:\n%s", text)
	}
	var many []any
	for i := 0; i < 7; i++ {
		many = append(many, map[string]any{"tool": "git", "subcommand": "fetch", "total": int64(7 - i), "success": int64(7 - i)})
	}
	usage["topTools"] = append([]any{"not a row"}, many...)
	text = Render(summaryNow, cr, "", DefaultWindow, TaskRollup{}, false)
	if got := strings.Count(text, "  git/fetch: "); got != 5 {
		t.Errorf("%d rows printed from a list of seven, want five:\n%s", got, text)
	}
	if strings.Contains(text, "not a row") {
		t.Errorf("a row that is not an object reached the block:\n%s", text)
	}
}

// A cluster named after a word the tools block can print, a gcloud group or
// a kubectl verb, is not refused for a row that names it: the broker's
// vocabulary is the block's own, as the script's TEMPLATE_EXTRA_TOKENS is.
func TestAuditSkipsTheBrokersVocabulary(t *testing.T) {
	cr := summaryCR()
	cr["spec"].(map[string]any)["harness"].(map[string]any)["clusterName"] = "compute"
	cr["spec"].(map[string]any)["scope"].(map[string]any)["projects"] = []any{"describe", "feedback"}
	cr["status"].(map[string]any)["usage"].(map[string]any)["topTools"] = []any{
		map[string]any{"tool": "gcloud", "subcommand": "compute", "total": int64(3), "success": int64(3)},
		map[string]any{"tool": "kubectl", "subcommand": "describe", "total": int64(2), "error": int64(2)},
		map[string]any{"tool": "feedback", "subcommand": "none", "total": int64(1), "success": int64(1)},
	}
	text := Render(summaryNow, cr, "", DefaultWindow, TaskRollup{}, false)
	if leaked := auditUsageSummary(usageSummaryWithoutFixedLines(text), usageIdentifiers(cr)); len(leaked) != 0 {
		t.Fatalf("the audit refused the block's own vocabulary: %v", leaked)
	}
	for _, tool := range []string{"kubectl", "gcloud", "git", "gh", "feedback"} {
		if _, ok := usageSummaryBrokerSubcommands[tool]; !ok {
			t.Errorf("the gateway's vocabulary lacks %s", tool)
		}
	}
}

// TestUsageSummaryWithoutFixedLinesDropsTheReasoningEffortLine: the effort line
// is a setting printed by design, like the model line, so an install whose name
// equals its effort word is not refused for it; every other line stays audited.
func TestUsageSummaryWithoutFixedLinesDropsTheReasoningEffortLine(t *testing.T) {
	text := "```\n  model: x/y\n  reasoning effort: prod-eu-1\n  kubernetes: prod-eu-1\n```"
	got := usageSummaryWithoutFixedLines(text)
	if strings.Contains(got, "reasoning effort:") || !strings.Contains(got, "  kubernetes: prod-eu-1") {
		t.Fatalf("usageSummaryWithoutFixedLines = %q", got)
	}
	if want := len(strings.Split(text, "\n")) - 2; len(strings.Split(got, "\n")) != want {
		t.Fatalf("dropped other than the model and effort lines: %q", got)
	}
	if leaked := auditUsageSummary(got, []string{"prod-eu-1"}); len(leaked) != 1 {
		t.Fatalf("the rest of the block must stay audited, got %v", leaked)
	}
}

func TestRenderUsageSummaryStockoutProposalsLineFromStatus(t *testing.T) {
	// Absent by default on fixtures without stockoutProposals* fields.
	base := Render(summaryNow, summaryCR(), "v1.33.4-gke.1234000", DefaultWindow, summaryTasks, true)
	if strings.Contains(base, usageSummaryStockoutLinePrefix) {
		t.Fatalf("absent stockout fields should omit the line:\n%s", base)
	}

	// Present with five topTools rows stays within usageSummaryMaxLines and renders verbatim.
	rows, _ := topToolsFixture(t)
	cr := summaryCR()
	usage := cr["status"].(map[string]any)["usage"].(map[string]any)
	usage["topTools"] = rows
	usage["stockoutProposalsAuthored"] = int64(5)
	usage["stockoutProposalsOpen"] = int64(1)
	usage["stockoutProposalsMerged"] = int64(3)
	usage["stockoutProposalsClosed"] = int64(1)
	text := Render(summaryNow, cr, "v1.33.4-gke.1234000", DefaultWindow, summaryTasks, true)
	want := "  proposals by origin: chat 3, drift 1 (as the agent reports)\n  stockoutProposals: 5 authored (1 open, 3 merged, 1 closed) (as the forge reports)\n"
	if !strings.Contains(text, want) {
		t.Fatalf("block lacks %q:\n%s", want, text)
	}
	if n := len(strings.Split(text, "\n")); n > usageSummaryMaxLines {
		t.Fatalf("block is %d lines with five topTools rows and stockout line, cap %d", n, usageSummaryMaxLines)
	}
	if leaked := auditUsageSummary(usageSummaryWithoutFixedLines(text), usageIdentifiers(cr)); len(leaked) != 0 {
		t.Errorf("audit reported %v", leaked)
	}

	// All-zero readings render explicitly.
	usage["stockoutProposalsAuthored"] = int64(0)
	usage["stockoutProposalsOpen"] = int64(0)
	usage["stockoutProposalsMerged"] = int64(0)
	usage["stockoutProposalsClosed"] = int64(0)
	textZero := Render(summaryNow, cr, "v1.33.4-gke.1234000", DefaultWindow, summaryTasks, true)
	if wantZero := "\n  stockoutProposals: 0 authored (0 open, 0 merged, 0 closed) (as the forge reports)\n"; !strings.Contains(textZero, wantZero) {
		t.Fatalf("all-zero block lacks %q:\n%s", wantZero, textZero)
	}

	// Partial status without stockoutProposalsAuthored sums open + merged + closed.
	delete(usage, "stockoutProposalsAuthored")
	usage["stockoutProposalsOpen"] = int64(2)
	usage["stockoutProposalsMerged"] = int64(1)
	usage["stockoutProposalsClosed"] = int64(0)
	textPartial := Render(summaryNow, cr, "v1.33.4-gke.1234000", DefaultWindow, summaryTasks, true)
	if wantPartial := "\n  stockoutProposals: 3 authored (2 open, 1 merged, 0 closed) (as the forge reports)\n"; !strings.Contains(textPartial, wantPartial) {
		t.Fatalf("partial block lacks %q:\n%s", wantPartial, textPartial)
	}

	// Explicit stockoutProposalsAuthored takes precedence over open + merged + closed,
	// including when it is the only stockout field present.
	usage["stockoutProposalsAuthored"] = int64(9)
	usage["stockoutProposalsOpen"] = int64(1)
	usage["stockoutProposalsMerged"] = int64(2)
	usage["stockoutProposalsClosed"] = int64(0)
	textExplicit := Render(summaryNow, cr, "v1.33.4-gke.1234000", DefaultWindow, summaryTasks, true)
	if wantExplicit := "\n  stockoutProposals: 9 authored (1 open, 2 merged, 0 closed) (as the forge reports)\n"; !strings.Contains(textExplicit, wantExplicit) {
		t.Fatalf("explicit authored block lacks %q:\n%s", wantExplicit, textExplicit)
	}
	delete(usage, "stockoutProposalsOpen")
	delete(usage, "stockoutProposalsMerged")
	delete(usage, "stockoutProposalsClosed")
	usage["stockoutProposalsAuthored"] = int64(4)
	textAuthoredOnly := Render(summaryNow, cr, "v1.33.4-gke.1234000", DefaultWindow, summaryTasks, true)
	if wantAuthoredOnly := "\n  stockoutProposals: 4 authored (0 open, 0 merged, 0 closed) (as the forge reports)\n"; !strings.Contains(textAuthoredOnly, wantAuthoredOnly) {
		t.Fatalf("authored-only block lacks %q:\n%s", wantAuthoredOnly, textAuthoredOnly)
	}

	// Fixed vocabulary of the stockoutProposals line is never refused by the identifier audit.
	if leaked := auditUsageSummary(usageSummaryWithoutFixedLines(text), []string{"open", "merged", "closed", "authored", "stockoutProposals"}); len(leaked) != 0 {
		t.Errorf("stockout template words triggered audit leak: %v", leaked)
	}
}
