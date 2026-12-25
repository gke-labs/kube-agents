package mcp

import (
	"context"
	"encoding/json"
	"strings"
	"testing"
	"time"

	"github.com/gke-labs/kube-agents/a2a/lib"
	"github.com/gke-labs/kube-agents/a2a/lib/stepmsg"
)

func TestFormatBusStatusMarkdownExplainsDirectoryTombstones(t *testing.T) {
	md := FormatBusStatusMarkdown(BusStatus{
		Deployment: Deployment{Namespace: "kubeagents-system", Agent: "platform", Cluster: "prod"},
		URL:        "nats://nats:4222",
		User:       "console",
		Connected:  true,
		Streams: []StreamHealth{
			{Name: "DIRECTORY", Messages: 2, Bytes: 256, MaxBytes: 1024 * 1024, Consumers: 0},
		},
		AgentCards: map[string]AgentCard{},
	})
	if !strings.Contains(md, "No agent cards on DIRECTORY") {
		t.Fatalf("missing base phrase:\n%s", md)
	}
	if !strings.Contains(md, "2 tombstone/historical entries") || !strings.Contains(md, "@platform and /session workers run on TASKS") {
		t.Fatalf("missing DIRECTORY tombstone explanation:\n%s", md)
	}
}

func TestFormatStepDetailStripsOuterBoldAndTruncatesCleanly(t *testing.T) {
	d := StepDetail{
		Agent: "platform",
		Step: stepmsg.Step{
			Schema: stepmsg.Schema,
			Kind:   stepmsg.KindPlan,
			Title:  "**Processing cluster inventory**",
		},
	}
	md := FormatStepDetailMarkdownWithOptions(d, true)
	if strings.Contains(md, "****") {
		t.Fatalf("double bold emitted:\n%s", md)
	}
	if !strings.HasPrefix(md, "**Processing cluster inventory**") {
		t.Fatalf("unexpected header:\n%s", md)
	}

	// Mid-extension truncation snaps back to a clean space boundary rather than ".jso...".
	longLine := "Reading pod diagnostic dump file /var/log/cluster-report-444156.json"
	got := truncateInlineText(longLine, 66)
	if len(got) > 66 {
		t.Fatalf("len(%q) = %d > 66", got, len(got))
	}
	if strings.Contains(got, ".jso") {
		t.Fatalf("truncated mid-extension: %q", got)
	}

	// Truncating inside bold markdown strips the dangling "**".
	boldLine := "Checking **important cluster upgrade readiness report** across all regions"
	gotBold := truncateMarkdownInlineText(boldLine, 35)
	if len(gotBold) > 35 {
		t.Fatalf("len(%q) = %d > 35", gotBold, len(gotBold))
	}
	if strings.Count(gotBold, "**")%2 != 0 {
		t.Fatalf("unbalanced bold markers in %q", gotBold)
	}

	// Raw inline-code truncation preserves shell globs (**) and exponent operators intact.
	globCmd := "rg --files-with-matches 'CrashLoopBackOff' **/*.yaml --glob '!vendor/**' --max-count 100 /var/log/cluster"
	gotGlob := truncateInlineText(globCmd, 60)
	if !strings.Contains(gotGlob, "**/*.yaml") {
		t.Fatalf("truncateInlineText corrupted shell glob **/*.yaml: %q", gotGlob)
	}
}

func TestWriteReportsDeduplicatesVerbatimAnswer(t *testing.T) {
	answer := "All nodes in prod-cluster are Ready and healthy."
	out := TurnOutcome{
		Root: TaskRef{Addressee: "platform", TaskID: "task-1"},
		Task: &lib.Task{
			State: lib.StateCompleted,
			Final: true,
			Artifacts: []lib.Artifact{
				{Name: lib.ArtifactResult, Parts: []lib.Part{{Text: answer}}},
			},
		},
		Reports: []EventFrame{
			{MessageID: "m-dup", ReplyTo: "task-1", Text: answer},
			{MessageID: "m-distinct", ReplyTo: "task-1", Text: "Follow-up card detail: zero evicted pods."},
		},
		ReportsEnd:   reportsNoCards,
		ReportCursor: 5,
	}
	var sb strings.Builder
	writeOutcome(&sb, out)
	writeReports(&sb, out, "tok123")
	got := sb.String()
	if strings.Count(got, answer) != 1 {
		t.Fatalf("expected verbatim answer once, got %d:\n%s", strings.Count(got, answer), got)
	}
	if !strings.Contains(got, "Card reports on this turn (1)") || !strings.Contains(got, "Follow-up card detail") {
		t.Fatalf("distinct card report missing:\n%s", got)
	}

	// Under reportsQuiet, a single duplicate report must not claim "No card report came".
	quietOut := out
	quietOut.Reports = []EventFrame{{MessageID: "m-dup", ReplyTo: "task-1", Text: answer}}
	quietOut.ReportsEnd = reportsQuiet
	var qsb strings.Builder
	writeOutcome(&qsb, quietOut)
	writeReports(&qsb, quietOut, "tok123")
	qgot := qsb.String()
	if strings.Contains(qgot, "No card report came") {
		t.Fatalf("reportsQuiet falsely reported no card report when duplicate arrived:\n%s", qgot)
	}
	if !strings.Contains(qgot, "repeated the answer above") {
		t.Fatalf("reportsQuiet missing duplicate-report explanation:\n%s", qgot)
	}
}

type stubTopicsBus struct {
	read      TopicRead
	readCalls int
}

func (s *stubTopicsBus) ListTopics(context.Context) (TopicList, error)            { return TopicList{}, nil }
func (s *stubTopicsBus) AgentCards(context.Context) (map[string]AgentCard, error) { return nil, nil }
func (s *stubTopicsBus) ReadTopic(context.Context, string) (TopicRead, error) {
	s.readCalls++
	return s.read, nil
}

func TestReadTopicsSupportsFullAndClusterFilter(t *testing.T) {
	largePayload := map[string]any{
		"clusters": []map[string]any{
			{"name": "prod-west", "notes": strings.Repeat("w", 3000)},
			{"name": "prod-east", "notes": strings.Repeat("e", 3000)},
		},
	}
	rawJSON, _ := json.Marshal(largePayload)
	bus := &stubTopicsBus{
		read: TopicRead{
			Topic: lib.TopicEntry{Topic: "upgrade-readiness", Class: topicClassState, Stream: "TOPICS-STATE", Subject: "a2a.topics.shared.upgrade-readiness"},
			Entries: []TopicUpdate{{
				Seq:     1,
				Writer:  lib.Party{Session: "platform"},
				At:      time.Date(2026, 12, 17, 20, 0, 0, 0, time.UTC),
				Summary: "Fleet upgrade readiness across prod-west and prod-east",
				Data:    rawJSON,
			}},
		},
	}
	tool := readTopicsTool(bus, time.Now)

	// Default read truncates at 2 KiB.
	defOut, err := tool.Call(context.Background(), json.RawMessage(`{"action":"read","topic":"upgrade-readiness"}`))
	if err != nil {
		t.Fatalf("default read_topics: %v", err)
	}
	if !strings.Contains(defOut, "shortened past 2 KiB") || !strings.Contains(defOut, "(shortened)") {
		t.Fatalf("expected 2 KiB truncation on default read:\n%s", defOut)
	}

	// full=true raises cap to 64 KiB and preserves full payload without shortening.
	fullOut, err := tool.Call(context.Background(), json.RawMessage(`{"action":"read","topic":"upgrade-readiness","full":true}`))
	if err != nil {
		t.Fatalf("full read_topics: %v", err)
	}
	if !strings.Contains(fullOut, "shortened past 64 KiB") || strings.Contains(fullOut, "(shortened)") {
		t.Fatalf("expected unshortened 64 KiB full read:\n%s", fullOut[:min(len(fullOut), 400)])
	}

	// cluster filter narrows JSON payload to matching cluster only.
	filtOut, err := tool.Call(context.Background(), json.RawMessage(`{"action":"read","topic":"upgrade-readiness","full":true,"cluster":"prod-west"}`))
	if err != nil {
		t.Fatalf("cluster-filtered read_topics: %v", err)
	}
	if !strings.Contains(filtOut, "Filtered by cluster `prod-west`") || !strings.Contains(filtOut, "prod-west") {
		t.Fatalf("expected prod-west in filtered output:\n%s", filtOut[:min(len(filtOut), 400)])
	}
	if strings.Contains(filtOut, `"prod-east"`) {
		t.Fatalf("prod-east JSON item was not filtered out")
	}

	// Varying full and cluster options must reuse the single cached TopicRead.
	if bus.readCalls != 1 {
		t.Fatalf("bus.ReadTopic calls across 3 filter variants = %d, want 1", bus.readCalls)
	}

	// Flat and sectioned single-cluster JSON objects must keep all fields when filtered by cluster.
	flatJSON := []byte(`{"cluster":"prod-west","status":"ready","version":"1.33.1","nodes":12}`)
	if narrowed, ok := narrowTopicJSONByCluster(flatJSON, "prod-west"); ok {
		t.Fatalf("narrowTopicJSONByCluster(flat single-cluster record) narrowed to %s, want untouched", string(narrowed))
	}
	sectionedJSON := []byte(`{"metadata":{"cluster":"prod-west","region":"us-west1"},"checks":[{"name":"etcd","ok":true}],"findings":[]}`)
	if narrowed, ok := narrowTopicJSONByCluster(sectionedJSON, "prod-west"); ok {
		t.Fatalf("narrowTopicJSONByCluster(sectioned single-cluster record) narrowed to %s, want untouched", string(narrowed))
	}
	// A map keyed directly by cluster name still narrows cleanly.
	keyedJSON := []byte(`{"prod-west":{"ready":true},"prod-east":{"ready":false}}`)
	narrowedKeyed, ok := narrowTopicJSONByCluster(keyedJSON, "prod-west")
	if !ok || !strings.Contains(string(narrowedKeyed), `"prod-west"`) || strings.Contains(string(narrowedKeyed), `"prod-east"`) {
		t.Fatalf("narrowTopicJSONByCluster(cluster-keyed map) = (%s, %t), want only prod-west", string(narrowedKeyed), ok)
	}
}
