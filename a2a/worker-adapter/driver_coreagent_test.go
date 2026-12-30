package workeradapter

import (
	"encoding/json"
	"os"
	"path/filepath"
	"strings"
	"testing"
	"time"

	"github.com/gke-labs/kube-agents/a2a/lib/coreagentwire"
)

// The policy and MCP servers travel in the stdin envelope with the message.
func TestTheCoreAgentEnvelopeCarriesThePolicy(t *testing.T) {
	d := coreAgentDriver{Policy: coreagentwire.Policy{Tools: []string{"bash"}, Allow: []string{"bash:echo *"}},
		MCP: []coreagentwire.MCPServer{{Name: "a2a", Command: "/self", Tools: []string{"delegate"}}}}
	b, err := d.EncodeUser("hello")
	if err != nil {
		t.Fatal(err)
	}
	if strings.Contains(string(b), "\n") {
		t.Fatalf("the envelope carries a newline; the adapter adds the line's own: %q", b)
	}
	var env coreagentwire.Envelope
	if err := json.Unmarshal(b, &env); err != nil {
		t.Fatal(err)
	}
	if env.Message != "hello" || len(env.Policy.Tools) != 1 || len(env.MCP) != 1 || env.MCP[0].Name != "a2a" {
		t.Errorf("envelope %+v", env)
	}
}

// Each harness line maps to its Event, one EventToolResult per tool step.
func TestTheCoreAgentDecoderMapsEachLine(t *testing.T) {
	lines := []string{
		`{"type":"init","session":"s1","model":"gemini-x"}`,
		`{"type":"thinking","text":"hmm"}`,
		`{"type":"tool_call","id":"c1","tool":"bash","input":{"command":"echo hi"}}`,
		`{"type":"tool_result","id":"c1","tool":"bash","text":"{\"stdout\":\"hi\"}"}`,
		`{"type":"tool_call","id":"c2","tool":"bash"}`,
		`{"type":"tool_result","id":"c2","tool":"bash","failed":true,"error":"refused"}`,
		`{"type":"text","text":"done"}`,
		`{"type":"result","text":"done","usage":{"input":10,"output":3}}`,
		`{"type":"some_future_event"}`,
	}
	d := coreAgentDriver{}.NewDecoder()
	var kinds []EventKind
	var last Event
	for _, l := range lines {
		evs, err := d.Decode([]byte(l))
		if err != nil {
			t.Fatalf("%s: %v", l, err)
		}
		for _, e := range evs {
			kinds = append(kinds, e.Kind)
			last = e
		}
	}
	want := []EventKind{EventInit, EventThinking, EventActivity, EventToolResult, EventActivity, EventToolResult, EventProgress, EventResult}
	if len(kinds) != len(want) {
		t.Fatalf("kinds %v, want %v", kinds, want)
	}
	for i := range want {
		if kinds[i] != want[i] {
			t.Fatalf("kinds %v, want %v", kinds, want)
		}
	}
	if last.Failed || last.Telemetry.usage.InputTokens != 10 || last.Telemetry.usage.Model != "gemini-x" {
		t.Errorf("result %+v", last)
	}
}

// A failed turn's result carries the failure token and the harness's reason.
func TestAFailedCoreAgentTurnCarriesItsReason(t *testing.T) {
	evs, err := coreAgentDriver{}.NewDecoder().Decode([]byte(`{"type":"result","failed":true,"error":"interrupted: context canceled"}`))
	if err != nil || len(evs) != 1 || !evs[0].Failed || !strings.HasPrefix(evs[0].Token, coreAgentErrorToken) || !strings.Contains(evs[0].Token, "interrupted") {
		t.Fatalf("events %+v, err %v", evs, err)
	}
}

// The driver keeps the event lines a turn emits and sends them back in the
// next turn's envelope for the same conversation; nothing else carries them.
func TestTheCoreAgentDriverCarriesHistoryToTheNextTurn(t *testing.T) {
	d := newCoreAgentDriver()
	argv := d.WithResume([]string{"/h"}, "")
	if len(argv) != 1 {
		t.Fatalf("resume changed the argv: %v", argv)
	}
	dec := d.NewDecoder()
	for _, l := range []string{
		`{"type":"init","session":"s1","model":"m"}`,
		`{"type":"event","event":{"author":"user","n":1}}`,
		`{"type":"event","event":{"author":"model","n":2}}`,
		`{"type":"result","text":"ok"}`,
	} {
		if _, err := dec.Decode([]byte(l)); err != nil {
			t.Fatal(err)
		}
	}
	d.WithResume([]string{"/h"}, "s1")
	b, err := d.EncodeUser("next")
	if err != nil {
		t.Fatal(err)
	}
	var env coreagentwire.Envelope
	if err := json.Unmarshal(b, &env); err != nil {
		t.Fatal(err)
	}
	if env.Session != "s1" || len(env.History) != 2 || !strings.Contains(string(env.History[1]), `"n":2`) {
		t.Errorf("envelope %s", b)
	}
	d.WithResume([]string{"/h"}, "")
	b, _ = d.EncodeUser("fresh")
	env = coreagentwire.Envelope{}
	if err := json.Unmarshal(b, &env); err != nil {
		t.Fatal(err)
	}
	if env.Session != "" || len(env.History) != 0 {
		t.Errorf("a new conversation carried history: %s", b)
	}
}

// Every recorded harness turn decodes to one EventToolResult per tool call
// and ends in one EventResult, and its event lines reach the next envelope.
func TestTheRecordedCoreAgentTurnsDecode(t *testing.T) {
	files, err := filepath.Glob(filepath.Join("testdata", "coreagent", "*.jsonl"))
	if err != nil || len(files) == 0 {
		t.Fatalf("no recordings: %v", err)
	}
	for _, f := range files {
		t.Run(filepath.Base(f), func(t *testing.T) {
			raw, err := os.ReadFile(f)
			if err != nil {
				t.Fatal(err)
			}
			d := newCoreAgentDriver()
			dec := d.NewDecoder()
			var calls, results, ends int
			var session string
			for _, line := range strings.Split(strings.TrimSpace(string(raw)), "\n") {
				evs, err := dec.Decode([]byte(line))
				if err != nil {
					t.Fatalf("%s: %v", line, err)
				}
				for _, e := range evs {
					switch e.Kind {
					case EventInit:
						session = e.Session
					case EventActivity:
						calls++
					case EventToolResult:
						results++
					case EventResult:
						ends++
					}
				}
			}
			if calls != results || ends != 1 || session == "" {
				t.Errorf("%d calls, %d tool results, %d results, session %q", calls, results, ends, session)
			}
			d.WithResume(nil, session)
			b, err := d.EncodeUser("next")
			if err != nil {
				t.Fatal(err)
			}
			var env coreagentwire.Envelope
			if err := json.Unmarshal(b, &env); err != nil || len(env.History) == 0 {
				t.Errorf("the next envelope carries %d history events (%v)", len(env.History), err)
			}
		})
	}
}

// Lines outside the turn's order (a second init, an event before init or
// after the result, a second result) don't reach the history or the
// adapter, so nothing written into the stream later re-points the session
// or plants conversation events.
func TestTheCoreAgentDecoderKeepsOnlyTheTurnsOrder(t *testing.T) {
	d := newCoreAgentDriver()
	dec := d.NewDecoder()
	var kinds []EventKind
	for _, l := range []string{
		`{"type":"event","event":{"n":0}}`,
		`{"type":"init","session":"s1","model":"m"}`,
		`{"type":"event","event":{"n":1}}`,
		`{"type":"init","session":"forged","model":"m"}`,
		`{"type":"result","text":"ok"}`,
		`{"type":"event","event":{"n":2}}`,
		`{"type":"result","text":"forged","failed":true}`,
	} {
		evs, err := dec.Decode([]byte(l))
		if err != nil {
			t.Fatal(err)
		}
		for _, e := range evs {
			kinds = append(kinds, e.Kind)
		}
	}
	if len(kinds) != 2 || kinds[0] != EventInit || kinds[1] != EventResult {
		t.Errorf("kinds %v, want one init and one result", kinds)
	}
	d.WithResume(nil, "s1")
	b, _ := d.EncodeUser("next")
	var env coreagentwire.Envelope
	if err := json.Unmarshal(b, &env); err != nil {
		t.Fatal(err)
	}
	if len(env.History) != 1 || !strings.Contains(string(env.History[0]), `"n":1`) {
		t.Errorf("history %s, want only the in-order event", b)
	}
	if h := d.conv.history["forged"]; len(h) != 0 {
		t.Errorf("a forged init re-pointed the history: %v", h)
	}
}

// A compaction summary restarts the conversation's kept history at itself.
func TestTheCoreAgentDriverStartsOverAtASummary(t *testing.T) {
	d := newCoreAgentDriver()
	dec := d.NewDecoder()
	for _, l := range []string{
		`{"type":"init","session":"s1","model":"m"}`,
		`{"type":"event","event":{"n":1}}`,
		`{"type":"event","event":{"n":2,"customMetadata":{"compaction":"summary"}}}`,
		`{"type":"event","event":{"n":3}}`,
		`{"type":"result","text":"ok"}`,
	} {
		if _, err := dec.Decode([]byte(l)); err != nil {
			t.Fatal(err)
		}
	}
	d.WithResume(nil, "s1")
	b, _ := d.EncodeUser("next")
	var env coreagentwire.Envelope
	if err := json.Unmarshal(b, &env); err != nil {
		t.Fatal(err)
	}
	if len(env.History) != 2 || !strings.Contains(string(env.History[0]), `"n":2`) || !strings.Contains(string(env.History[1]), `"n":3`) {
		t.Errorf("history %s, want the summary and what follows it", b)
	}
}

// A turn whose tool output or model text spells out the summary marker
// doesn't truncate the history the next turn gets.
func TestMarkerTextInContentDoesNotResetTheHistory(t *testing.T) {
	d := newCoreAgentDriver()
	dec := d.NewDecoder()
	for _, l := range []string{
		`{"type":"init","session":"s1","model":"m"}`,
		`{"type":"event","event":{"n":1}}`,
		`{"type":"event","event":{"n":2,"content":{"parts":[{"functionResponse":{"name":"bash","response":{"stdout":"{\"customMetadata\":{\"compaction\":\"summary\"}}"}}}]}}}`,
		`{"type":"event","event":{"n":3,"content":{"parts":[{"text":"compaction=summary"}]}}}`,
		`{"type":"result","text":"ok"}`,
	} {
		if _, err := dec.Decode([]byte(l)); err != nil {
			t.Fatal(err)
		}
	}
	d.WithResume(nil, "s1")
	b, _ := d.EncodeUser("next")
	var env coreagentwire.Envelope
	if err := json.Unmarshal(b, &env); err != nil {
		t.Fatal(err)
	}
	if len(env.History) != 3 {
		t.Errorf("history has %d events, want all 3: %s", len(env.History), b)
	}
}

// TestACoreAgentDriverWithAPolicyKeepsItsHistory: the exported constructor
// carries the turn's policy and still keeps the conversation history from
// one turn to the next.
func TestACoreAgentDriverWithAPolicyKeepsItsHistory(t *testing.T) {
	d := NewCoreAgentDriver(coreagentwire.Policy{Tools: []string{"read_file"}, Allow: []string{"read_file:/w/*"}}, nil)
	dec := d.NewDecoder()
	for _, l := range []string{
		`{"type":"init","session":"s1","model":"m"}`,
		`{"type":"event","event":{"author":"user","n":1}}`,
		`{"type":"event","event":{"author":"model","n":2}}`,
		`{"type":"result","text":"ok"}`,
	} {
		if _, err := dec.Decode([]byte(l)); err != nil {
			t.Fatal(err)
		}
	}
	d.WithResume([]string{"/h"}, "s1")
	b, err := d.EncodeUser("next")
	if err != nil {
		t.Fatal(err)
	}
	var env coreagentwire.Envelope
	if err := json.Unmarshal(b, &env); err != nil {
		t.Fatal(err)
	}
	if len(env.History) != 2 {
		t.Errorf("history %d entries, want 2: %s", len(env.History), b)
	}
	if len(env.Policy.Tools) != 1 || env.Policy.Tools[0] != "read_file" || len(env.Policy.Allow) != 1 {
		t.Errorf("policy %+v not carried", env.Policy)
	}
}

// Every line outside the turn is ignored, not only history lines: progress,
// activity and tool results before init or after the result, a result
// before init that isn't a start failure, and an init after the result.
func TestTheCoreAgentDecoderIgnoresEveryLineOutsideTheTurn(t *testing.T) {
	outside := []string{
		`{"type":"thinking","text":"early"}`,
		`{"type":"text","text":"early"}`,
		`{"type":"tool_call","id":"c0","tool":"bash"}`,
		`{"type":"tool_result","id":"c0","tool":"bash","text":"early"}`,
		`{"type":"result","text":"early, not failed"}`,
	}
	after := []string{
		`{"type":"thinking","text":"late"}`,
		`{"type":"text","text":"late"}`,
		`{"type":"tool_call","id":"c9","tool":"bash"}`,
		`{"type":"tool_result","id":"c9","tool":"bash","text":"late"}`,
		`{"type":"init","session":"s2","model":"m"}`,
		`{"type":"result","text":"late"}`,
	}
	dec := newCoreAgentDriver().NewDecoder()
	var kinds []EventKind
	lines := append(append(append([]string{}, outside...), `{"type":"init","session":"s1","model":"m"}`, `{"type":"result","text":"ok"}`), after...)
	for _, l := range lines {
		evs, err := dec.Decode([]byte(l))
		if err != nil {
			t.Fatal(err)
		}
		for _, e := range evs {
			kinds = append(kinds, e.Kind)
		}
	}
	if len(kinds) != 2 || kinds[0] != EventInit || kinds[1] != EventResult {
		t.Errorf("kinds %v, want one init and one result", kinds)
	}
}

// A turn that fails to start writes a failed result and no init; that
// result still reaches the adapter, and it ends the turn.
func TestACoreAgentStartFailureReachesTheAdapter(t *testing.T) {
	dec := newCoreAgentDriver().NewDecoder()
	evs, err := dec.Decode([]byte(`{"type":"result","failed":true,"error":"persona: required persona dir is missing"}`))
	if err != nil {
		t.Fatal(err)
	}
	if len(evs) != 1 || evs[0].Kind != EventResult || !evs[0].Failed || !strings.Contains(evs[0].Token, "persona") {
		t.Fatalf("got %+v, want one failed result naming the persona", evs)
	}
	if evs, _ := dec.Decode([]byte(`{"type":"init","session":"s1","model":"m"}`)); len(evs) != 0 {
		t.Errorf("an init after the start failure got through: %+v", evs)
	}
}

// A bad usage count is that field dropped and named; the other still
// reaches the bus.
func TestACoreAgentResultDropsOnlyTheBadUsageFigure(t *testing.T) {
	dec := newCoreAgentDriver().NewDecoder()
	if _, err := dec.Decode([]byte(`{"type":"init","session":"s1","model":"m"}`)); err != nil {
		t.Fatal(err)
	}
	evs, err := dec.Decode([]byte(`{"type":"result","text":"ok","usage":{"input":-5,"output":7}}`))
	if err != nil {
		t.Fatal(err)
	}
	if len(evs) != 1 {
		t.Fatalf("got %d events, want 1", len(evs))
	}
	tel := evs[0].Telemetry
	if tel.usage.InputTokens != 0 || tel.usage.OutputTokens != 7 {
		t.Errorf("usage %+v, want input dropped and output 7", tel.usage)
	}
	if len(tel.dropped) != 1 || tel.dropped[0] != "usage.input" {
		t.Errorf("dropped %v, want [usage.input]", tel.dropped)
	}
}

// core-agent reads no config dir, so it names none for the harness env.
func TestCoreAgentNamesNoConfigDir(t *testing.T) {
	if kv := newCoreAgentDriver().ConfigDirEnv("/x"); kv != "" {
		t.Errorf("ConfigDirEnv = %q, want empty", kv)
	}
}

// A turn's events join the history only when it completes: a stopped turn
// (no result) and a failed one leave it as it was.
func TestACoreAgentTurnJoinsTheHistoryOnlyWhenItCompletes(t *testing.T) {
	d := newCoreAgentDriver()
	turn := func(result string) {
		dec := d.NewDecoder()
		for _, l := range []string{`{"type":"init","session":"s1","model":"m"}`, `{"type":"event","event":{"n":1}}`} {
			if _, err := dec.Decode([]byte(l)); err != nil {
				t.Fatal(err)
			}
		}
		if result != "" {
			if _, err := dec.Decode([]byte(result)); err != nil {
				t.Fatal(err)
			}
		}
	}
	turn("")                                            // stopped: no result line
	turn(`{"type":"result","failed":true,"error":"x"}`) // failed
	if h := d.conv.history["s1"]; len(h) != 0 {
		t.Fatalf("a stopped or failed turn reached the history: %s", h)
	}
	turn(`{"type":"result","text":"ok"}`)
	if h := d.conv.history["s1"]; len(h) != 1 {
		t.Fatalf("history has %d events after a completed turn, want 1", len(h))
	}
}

// Only the conversation the next turn resumes is kept.
func TestCoreAgentKeepsOnlyTheResumedConversation(t *testing.T) {
	d := newCoreAgentDriver()
	d.conv.history["a"] = []json.RawMessage{json.RawMessage(`{}`)}
	d.conv.history["b"] = []json.RawMessage{json.RawMessage(`{}`)}
	d.WithResume(nil, "a")
	if _, ok := d.conv.history["b"]; ok || len(d.conv.history["a"]) != 1 {
		t.Errorf("history %v, want only a", d.conv.history)
	}
	d.WithResume(nil, "")
	if len(d.conv.history) != 0 {
		t.Errorf("a turn that resumes nothing kept %v", d.conv.history)
	}
}

// The worker's turn budget travels in every turn's envelope, through each
// per-turn copy of the driver (a profile task's policy, a turn's MCP servers
// and allow rules), and WithMaxTurns leaves any other driver as it is.
func TestTheCoreAgentEnvelopeCarriesTheTurnBudget(t *testing.T) {
	budget := func(d Driver) int {
		t.Helper()
		b, err := d.EncodeUser("hi")
		if err != nil {
			t.Fatal(err)
		}
		var env coreagentwire.Envelope
		if err := json.Unmarshal(b, &env); err != nil {
			t.Fatal(err)
		}
		return env.MaxTurns
	}
	d := WithMaxTurns(NewCoreAgentDriver(coreagentwire.Policy{}, nil), 7)
	for name, got := range map[string]Driver{
		"the pod's driver":   d,
		"a profile's policy": d.(coreAgentDriver).WithPolicy(coreagentwire.Policy{Tools: []string{"read_file"}}),
		"a turn's servers":   turnDriver(d, nil, nil),
		"a turn's allow":     d.(coreAgentDriver).WithAllow([]string{"mcp:a2a/delegate"}),
	} {
		if n := budget(got); n != 7 {
			t.Errorf("%s: max_turns %d, want 7", name, n)
		}
	}
	if n := budget(NewCoreAgentDriver(coreagentwire.Policy{}, nil)); n != 0 {
		t.Errorf("a driver without a budget sent max_turns %d", n)
	}
	if got := WithMaxTurns(agyDriver{}, 7); got != (agyDriver{}) {
		t.Errorf("WithMaxTurns changed a non-core-agent driver: %#v", got)
	}
}

// A turn the harness ended at its budget fails with error_max_turns, the
// token the gateway words for the person; any other failure keeps
// error_during_execution.
func TestATurnThatUsedItsBudgetFailsWithErrorMaxTurns(t *testing.T) {
	for line, want := range map[string]string{
		`{"type":"result","failed":true,"reason":"max_turns","error":"the turn used its model calls (20)"}`: coreAgentMaxTurnsToken,
		`{"type":"result","failed":true,"error":"model: boom"}`:                                             coreAgentErrorToken,
		`{"type":"result","failed":true,"reason":"something-newer","error":"x"}`:                            coreAgentErrorToken,
	} {
		evs, err := coreAgentDriver{}.NewDecoder().Decode([]byte(line))
		if err != nil || len(evs) != 1 || !evs[0].Failed {
			t.Fatalf("%s: events %+v, err %v", line, evs, err)
		}
		if tok, _, _ := strings.Cut(evs[0].Token, reasonDetailSeparator); tok != want {
			t.Errorf("%s: token %q, want %q", line, evs[0].Token, want)
		}
	}
}

// WithTurnBudget records the remaining wall-clock budget on the driver's
// envelope without altering argv.
func TestCoreAgentDriverWithTurnBudgetEncodesDeadlineSeconds(t *testing.T) {
	d := NewCoreAgentDriver(coreagentwire.Policy{}, nil).(coreAgentDriver)
	argv := []string{"core-agent-harness", "--model", "gemini-2.5-flash"}
	gotArgv := d.WithTurnBudget(argv, 1770*time.Second)
	if len(gotArgv) != len(argv) {
		t.Fatalf("WithTurnBudget changed argv: %v", gotArgv)
	}
	raw, err := d.EncodeUser("hello")
	if err != nil {
		t.Fatal(err)
	}
	var env coreagentwire.Envelope
	if err := json.Unmarshal(raw, &env); err != nil {
		t.Fatal(err)
	}
	if env.DeadlineSeconds != 1770 {
		t.Fatalf("DeadlineSeconds = %d, want 1770", env.DeadlineSeconds)
	}
	d.WithTurnBudget(argv, -10*time.Second)
	raw, err = d.EncodeUser("hello")
	if err != nil {
		t.Fatal(err)
	}
	env = coreagentwire.Envelope{}
	if err := json.Unmarshal(raw, &env); err != nil {
		t.Fatal(err)
	}
	if env.DeadlineSeconds != 0 {
		t.Fatalf("negative budget encoded DeadlineSeconds = %d, want 0", env.DeadlineSeconds)
	}
}
