package workeradapter

import (
	"bytes"
	"context"
	"encoding/json"
	"fmt"
	"os"
	"path/filepath"
	"slices"
	"strings"
	"testing"
	"time"

	"github.com/gke-labs/kube-agents/a2a/lib"
	"github.com/gke-labs/kube-agents/a2a/lib/persona"
)

// The fixtures under testdata/agy are agy 1.5.13's own stdout, recorded
// headless with stream-json in and out (#6709): basic and deny from the
// spike's lane run, error (a gateway answering 500), timeout
// (--print-timeout expiry), cache (two turns in one process) and thinking (a
// reasoning prompt) from the kagents-helper probe. Only init's tool list is
// trimmed. Only the lane captures (basic, deny) carry init.model: agy names
// its model in gateway mode, and the probe ran on agy's own backend, which
// names none, so the model assertions rest on those two.

func agyFixture(t *testing.T, name string) [][]byte {
	t.Helper()
	b, err := os.ReadFile(filepath.Join("testdata", "agy", name+".jsonl"))
	if err != nil {
		t.Fatalf("fixture %s: %v", name, err)
	}
	var lines [][]byte
	for _, l := range bytes.Split(b, []byte("\n")) {
		if len(bytes.TrimSpace(l)) > 0 {
			lines = append(lines, l)
		}
	}
	return lines
}

// decodeAll runs every line of a fixture through one decoder, as one agy
// process's stdout.
func decodeAll(t *testing.T, name string) []Event {
	t.Helper()
	d := agyDriver{}.NewDecoder()
	var events []Event
	for i, line := range agyFixture(t, name) {
		evs, err := d.Decode(line)
		if err != nil {
			t.Fatalf("%s line %d: %v", name, i+1, err)
		}
		events = append(events, evs...)
	}
	return events
}

func eventsOf(events []Event, kind EventKind) []Event {
	var out []Event
	for _, ev := range events {
		if ev.Kind == kind {
			out = append(out, ev)
		}
	}
	return out
}

func TestTheAgyDecoderReadsASuccessfulTurn(t *testing.T) {
	events := decodeAll(t, "basic")
	inits := eventsOf(events, EventInit)
	if len(inits) != 1 || inits[0].Session != "4b8bd7f1-c65a-4838-9df9-691d34b6e480" || inits[0].Model != "model-default" {
		t.Fatalf("init %+v", inits)
	}
	var prose strings.Builder
	for _, ev := range eventsOf(events, EventProgress) {
		prose.WriteString(ev.Text)
	}
	if prose.String() != "pong\n" {
		t.Errorf("progress %q", prose.String())
	}
	results := eventsOf(events, EventResult)
	if len(results) != 1 {
		t.Fatalf("results %+v", results)
	}
	r := results[0]
	if r.Failed || r.Token != "" || r.Text != "pong\n" {
		t.Errorf("result %+v", r)
	}
	u := r.Telemetry.usage
	if u.InputTokens != 7828 || u.OutputTokens != 1 || u.DurationMs != 2349 || u.Model != "model-default" {
		t.Errorf("usage %+v", u)
	}
}

func TestAnAgyTurnWithDeniedActionsFails(t *testing.T) {
	events := decodeAll(t, "deny")
	acts := eventsOf(events, EventActivity)
	if len(acts) != 1 || acts[0].Tool != "run_command" || !strings.Contains(string(acts[0].Input), "touch /scratch/deny-marker") {
		t.Errorf("activity %+v", acts)
	}
	r := eventsOf(events, EventResult)[0]
	if !r.Failed || !strings.HasPrefix(r.Token, agyPermissionDeniedToken+reasonDetailSeparator) || !strings.Contains(r.Token, "command (Bash)") {
		t.Errorf("a result listing denied_actions under status SUCCESS must fail: %+v", r)
	}
}

func TestAnAgyErrorResultFailsWithTheGenericToken(t *testing.T) {
	r := eventsOf(decodeAll(t, "error"), EventResult)[0]
	if !r.Failed || !strings.HasPrefix(r.Token, agyErrorToken+reasonDetailSeparator) || !strings.Contains(r.Token, "code 500") {
		t.Errorf("result %+v", r)
	}
}

func TestAnAgyPrintTimeoutFailsThoughItSaysSuccess(t *testing.T) {
	r := eventsOf(decodeAll(t, "timeout"), EventResult)[0]
	if !r.Failed || r.Token != agyPrintTimeoutToken {
		t.Errorf("a print_timeout finish reports SUCCESS and must still fail: %+v", r)
	}
}

func TestTheAgyDecoderReportsEachTurnsOwnUsage(t *testing.T) {
	results := eventsOf(decodeAll(t, "cache"), EventResult)
	if len(results) != 2 {
		t.Fatalf("results %d", len(results))
	}
	// result.usage is cumulative over the process. Turn two's own: 2144 fresh
	// input plus 9979 read from cache, 22 output (thinking included).
	first, second := results[0].Telemetry.usage, results[1].Telemetry.usage
	if first.InputTokens != 12033 || first.OutputTokens != 22 {
		t.Errorf("turn one %+v", first)
	}
	if second.InputTokens != 2144+9979 || second.OutputTokens != 22 {
		t.Errorf("turn two %+v, want its own figures, not the running sum", second)
	}
	if second.DurationMs <= 0 || second.DurationMs >= 47286 {
		t.Errorf("turn two duration %d, want its own share", second.DurationMs)
	}
}

func TestTheAgyDecoderEmitsNoThinking(t *testing.T) {
	events := decodeAll(t, "thinking")
	if got := eventsOf(events, EventThinking); len(got) != 0 {
		t.Errorf("agy streams no thinking text; got %+v", got)
	}
	var prose strings.Builder
	for _, ev := range eventsOf(events, EventProgress) {
		prose.WriteString(ev.Text)
	}
	r := eventsOf(events, EventResult)[0]
	if prose.String() != r.Text || !strings.Contains(r.Text, "0.05") {
		t.Errorf("progress deltas %q do not add up to the response %q", prose.String(), r.Text)
	}
}

func TestTheAgyDecoderSkipsLinesThatAreNotItsOwn(t *testing.T) {
	d := agyDriver{}.NewDecoder()
	for _, line := range []string{"plain chatter", `{"type":"system","subtype":"init"}`, `[]`} {
		if evs, err := d.Decode([]byte(line)); err == nil {
			t.Errorf("%q decoded as %+v", line, evs)
		}
	}
	if evs, err := d.Decode([]byte(`{"event":"something_new"}`)); err != nil || len(evs) != 0 {
		t.Errorf("an unknown agy event is no event and no error: %+v %v", evs, err)
	}
}

func TestTheAgyDriverKeepsItsContract(t *testing.T) {
	d := agyDriver{}
	if d.Harness() != persona.Antigravity {
		t.Errorf("harness %q", d.Harness())
	}
	line, err := d.EncodeUser(`say "pong"`)
	if err != nil {
		t.Fatal(err)
	}
	if want := `{"event":"user","message":{"role":"user","content":[{"type":"text","text":"say \"pong\""}]}}`; string(line) != want {
		t.Errorf("stdin line %s", line)
	}
	argv := []string{"agy", "-p="}
	resumed := d.WithResume(argv, "conv-1")
	if !slices.Equal(resumed, []string{"agy", "-p=", "--conversation", "conv-1"}) || len(argv) != 2 {
		t.Errorf("resume %v (argv now %v)", resumed, argv)
	}
	if got := d.WithResume(argv, ""); !slices.Equal(got, argv) {
		t.Errorf("no session resumes nothing: %v", got)
	}
	if d.ConfigDirEnv("/task/home") != "HOME=/task/home" {
		t.Errorf("config dir env %q", d.ConfigDirEnv("/task/home"))
	}
	if !d.HoldsSteers() {
		t.Error("agy holds steers to the turn boundary")
	}
}

// agyStub is a harness that reads the opening prompt, checks it is agy's
// stdin shape, and then prints the named fixture's lines up to stop (all of
// them for -1), then exits with code.
func agyStub(t *testing.T, fixture string, stop, code int) []string {
	t.Helper()
	lines := agyFixture(t, fixture)
	if stop >= 0 {
		lines = lines[:stop]
	}
	path := filepath.Join(t.TempDir(), "out.jsonl")
	if err := os.WriteFile(path, append(bytes.Join(lines, []byte("\n")), '\n'), 0o644); err != nil {
		t.Fatal(err)
	}
	return stub(t, fmt.Sprintf(`
read first || exit 1
case "$first" in '{"event":"user"'*) ;; *) echo "wrong stdin: $first" >&2; exit 9 ;; esac
cat %q
exit %d
`, path, code))
}

func runAgyTask(t *testing.T, session, taskID string, harness []string) (runOutcome, []*lib.Envelope, *lib.Task) {
	t.Helper()
	url := startServer(t)
	c := testClient(t, url)
	submit(t, c, session, taskID, "say pong")
	cfg := adapterConfig(url, taskID, session, harness)
	cfg.Driver = agyDriver{}
	out := waitOutcome(t, runAdapter(context.Background(), cfg), 30*time.Second)
	return out, replayEvents(t, url, session, taskID), foldTask(t, c, session, taskID)
}

func TestAnAgyTaskRunsThroughTheAdapter(t *testing.T) {
	const session, taskID = "chat-agy-a1", "task-agy-1"
	out, events, task := runAgyTask(t, session, taskID, agyStub(t, "basic", -1, 0))
	if out.err != nil || out.res.State != lib.StateCompleted {
		t.Fatalf("state=%q err=%v", out.res.State, out.err)
	}
	if got := artifactText(task, lib.ArtifactResult); got != "pong\n" {
		t.Errorf("result artifact %q", got)
	}
	for _, env := range events {
		if env.From.Session == session && env.From.AgentType != string(persona.Antigravity) {
			t.Errorf("%s from %+v, want agent type antigravity", env.Kind, env.From)
		}
	}
}

// agyNoResult as agyLines' response leaves the stream with no result line.
const agyNoResult = "\x00"

// agyLines writes agy stream-json lines for one conversation to a harness
// stub: init, then each step_update given, then a SUCCESS result unless the
// response is agyNoResult.
func agyLines(t *testing.T, response string, steps ...map[string]any) []string {
	t.Helper()
	const conv = "6bd4ed09-0000-4000-8000-0000000000d1"
	line := func(v any) string {
		b, err := json.Marshal(v)
		if err != nil {
			t.Fatal(err)
		}
		return string(b)
	}
	lines := []string{line(map[string]any{"event": "init", "conversation_id": conv, "init": map[string]any{"model": "model-default"}})}
	for _, su := range steps {
		su["conversation_id"] = conv
		lines = append(lines, line(map[string]any{"event": "step_update", "step_update": su}))
	}
	if response != agyNoResult {
		lines = append(lines, line(map[string]any{"event": "result", "result": map[string]any{"conversation_id": conv, "status": "SUCCESS", "response": response}}))
	}
	path := filepath.Join(t.TempDir(), "out.jsonl")
	if err := os.WriteFile(path, []byte(strings.Join(lines, "\n")+"\n"), 0o600); err != nil {
		t.Fatal(err)
	}
	return stub(t, fmt.Sprintf("read first || exit 1\ncat %q\n", path))
}

func agyDelta(index int, text string) map[string]any {
	return map[string]any{"step_index": index, "state": "ACTIVE", "step_type": "agent_response", "text_delta": text}
}

// agy streams the answer in text deltas, and a step line can be split
// across two of them: neither half reaches progress, which carries the
// answer's prose and no step line, as it does for a harness that sends
// whole blocks (TestProgressCarriesNoStepLine).
func TestAnAgyStepLineSplitAcrossDeltasStaysOffProgress(t *testing.T) {
	answer := "payments-api is OOMKilled on every start.\n\n[next: raise payments-api's memory limit]"
	for name, deltas := range map[string][]string{
		"inside the label":   {"payments-api is OOMKilled on every start.\n\n[next: raise", " payments-api's memory limit]"},
		"inside the opener":  {"payments-api is OOMKilled on every start.\n\n[ne", "xt: raise payments-api's memory limit]"},
		"across three":       {"payments-api is OOMKilled on every start.\n\n[", "next: raise payments-api's", " memory limit]"},
		"whole in one delta": {"payments-api is OOMKilled on every start.\n\n[next: raise payments-api's memory limit]"},
		"at the line start":  {"payments-api is OOMKilled on every start.\n\n", "[next: raise payments-api's memory limit]"},
	} {
		t.Run(name, func(t *testing.T) {
			var steps []map[string]any
			for _, d := range deltas {
				steps = append(steps, agyDelta(1, d))
			}
			id := "task-agy-step-" + strings.ReplaceAll(name, " ", "-")
			out, _, task := runAgyTask(t, "chat-agy-step-"+strings.ReplaceAll(name, " ", "-"), id, agyLines(t, answer, steps...))
			if out.err != nil || out.res.State != lib.StateCompleted {
				t.Fatalf("state=%q err=%v", out.res.State, out.err)
			}
			got := artifactText(task, lib.ArtifactProgress)
			if !strings.Contains(got, "OOMKilled") {
				t.Fatalf("progress %q, want the answer's prose", got)
			}
			if strings.Contains(got, "[") || strings.Contains(got, "memory limit") {
				t.Errorf("progress %q carries part of the step line", got)
			}
		})
	}
}

// Progress never shows a confirm marker, nor the step line above it, however
// the deltas split them: the marker is plumbing only the result needs
// (#4429).
func TestAnAgyConfirmMarkerStaysOffProgress(t *testing.T) {
	answer := "Up.\n[next: check]\n[confirm: do it]"
	for name, deltas := range map[string][]string{
		"the marker in its own delta":  {"Up.\n", "[next: check]\n", "[confirm: do it]"},
		"the marker split inside":      {"Up.\n", "[next: check]\n", "[confirm: ", "do it]"},
		"the marker split at its open": {"Up.\n", "[next: check]\n[con", "firm: do it]"},
		"no step line above":           {"Up.\n", "[confirm: do", " it]"},
		"a step line below":            {"Up.\n", "[confirm: do it]\n", "[next: check]"},
	} {
		t.Run(name, func(t *testing.T) {
			var steps []map[string]any
			for _, d := range deltas {
				steps = append(steps, agyDelta(1, d))
			}
			slug := strings.ReplaceAll(name, " ", "-")
			out, _, task := runAgyTask(t, "chat-agy-confirm-"+slug, "task-agy-confirm-"+slug, agyLines(t, answer, steps...))
			if out.err != nil || out.res.State != lib.StateCompleted {
				t.Fatalf("state=%q err=%v", out.res.State, out.err)
			}
			got := artifactText(task, lib.ArtifactProgress)
			if !strings.Contains(got, "Up.") {
				t.Errorf("progress %q, want the prose", got)
			}
			if strings.Contains(got, "confirm") || strings.Contains(got, "do it") || strings.Contains(got, "[next:") {
				t.Errorf("progress %q carries the marker or the step line", got)
			}
		})
	}
}

// A marker line that prose follows is prose: held with the step line above
// it until the next piece, both reach progress as written, and the step line
// isn't lost (#4429).
func TestAnAgyMarkerThatProseFollowsReachesProgressWithItsStepLine(t *testing.T) {
	for name, deltas := range map[string][]string{
		"the newline with the prose":  {"Up.\n", "[next: check]\n", "[confirm: do it]", "\nMore prose."},
		"the newline with the marker": {"Up.\n", "[next: check]\n", "[confirm: do it]\n", "More prose."},
	} {
		t.Run(name, func(t *testing.T) {
			var steps []map[string]any
			for _, d := range deltas {
				steps = append(steps, agyDelta(1, d))
			}
			slug := strings.ReplaceAll(name, " ", "-")
			out, _, task := runAgyTask(t, "chat-agy-confirm-prose-"+slug, "task-agy-confirm-prose-"+slug, agyLines(t, "Done.", steps...))
			if out.err != nil || out.res.State != lib.StateCompleted {
				t.Fatalf("state=%q err=%v", out.res.State, out.err)
			}
			if got := artifactText(task, lib.ArtifactProgress); !strings.Contains(got, "[next: check]\n[confirm: do it]\nMore prose.") {
				t.Errorf("progress %q, want the step and marker lines kept as text before the prose after them", got)
			}
		})
	}
}

// A held tail that is no step line isn't lost: it goes out at the turn's
// next tool call, at its result, or when the stream ends with no result. A
// whole step line that more prose follows is no step, and stays as text.
func TestAnAgyHeldTailThatIsNoStepLineStillReachesProgress(t *testing.T) {
	tool := map[string]any{"step_index": 2, "state": "ACTIVE", "step_type": "tool", "tool_name": "run_command",
		"tool_info": map[string]any{"name": "run_command", "parameters": map[string]any{"CommandLine": "kubectl get pods"}}}
	for name, steps := range map[string][]map[string]any{
		"before a tool call":        {agyDelta(1, "Checking the pods.\n[ne"), tool, agyDelta(3, "Found them.")},
		"before the result":         {agyDelta(1, "Checking the pods.\n[ne")},
		"before no result":          {agyDelta(1, "Checking the pods.\n[ne")},
		"before more prose":         {agyDelta(1, "Checking the pods.\n[ne"), agyDelta(1, "xt: a]"), agyDelta(1, "\nMore prose.")},
		"newline before more prose": {agyDelta(1, "Checking the pods.\n[next: a]\n"), agyDelta(1, "More prose.")},
	} {
		t.Run(name, func(t *testing.T) {
			id := "task-agy-tail-" + strings.ReplaceAll(name, " ", "-")
			response, want := "Done.", lib.StateCompleted
			if name == "before no result" {
				response, want = agyNoResult, lib.StateFailed
			}
			out, events, task := runAgyTask(t, "chat-agy-tail-"+strings.ReplaceAll(name, " ", "-"), id, agyLines(t, response, steps...))
			if out.err != nil || out.res.State != want {
				t.Fatalf("state=%q err=%v, want %q", out.res.State, out.err, want)
			}
			if name == "before more prose" || name == "newline before more prose" {
				if got := artifactText(task, lib.ArtifactProgress); !strings.Contains(got, "[next: a]\nMore prose.") {
					t.Errorf("progress %q, want the step line kept as text before the prose after it", got)
				}
				return
			}
			if got := artifactText(task, lib.ArtifactProgress); !strings.Contains(got, "Checking the pods.") || !strings.Contains(got, "[ne") {
				t.Errorf("progress %q, want the prose and its held tail", got)
			}
			// The tail goes out ahead of the tool call's activity, where it was written.
			var order []string
			for _, env := range events {
				var upd lib.ArtifactUpdate
				if env.Kind != lib.KindArtifactUpdate || json.Unmarshal(env.Payload, &upd) != nil {
					continue
				}
				for _, p := range upd.Artifact.Parts {
					if upd.Artifact.Name == lib.ArtifactProgress && p.Kind == "text" {
						order = append(order, p.Text)
					}
				}
				if upd.Artifact.Name == lib.ArtifactActivity {
					order = append(order, "<activity>")
				}
			}
			if joined := strings.Join(order, "|"); name == "before a tool call" && !strings.Contains(joined, "[ne|<activity>") {
				t.Errorf("progress and activity in order %q, want the held tail just before the tool call", joined)
			}
		})
	}
}

// A turn that ends without a result, whatever the exit code, is a failed
// task with its own token, never a success: agy's exit code carries no
// failure of its own (#6709), so the result line is the only success there is.
func TestAnAgyTurnWithNoResultFails(t *testing.T) {
	for i, tc := range []struct {
		name       string
		fixture    string
		stop, code int
	}{
		{"exit 0 after steps", "basic", 4, 0},
		{"exit 1 after steps", "basic", 4, 1},
		{"exit 2 before any line", "basic", 0, 2},
		{"exit 0 mid tool turn", "deny", 4, 0},
	} {
		t.Run(tc.name, func(t *testing.T) {
			session, taskID := fmt.Sprintf("chat-agy-n%d", i), fmt.Sprintf("task-agy-n%d", i)
			out, events, _ := runAgyTask(t, session, taskID, agyStub(t, tc.fixture, tc.stop, tc.code))
			if out.res.State != lib.StateFailed {
				t.Fatalf("state %q, want failed", out.res.State)
			}
			last := statusOf(t, events[len(events)-1])
			if text := joinParts(last.Status.Message.Parts); !strings.HasPrefix(text, "reason: stream-ended-without-result") {
				t.Errorf("reason %q", text)
			}
		})
	}
}

func TestAnAgyDeniedTurnFailsTheTask(t *testing.T) {
	const session, taskID = "chat-agy-d1", "task-agy-d1"
	out, events, _ := runAgyTask(t, session, taskID, agyStub(t, "deny", -1, 0))
	if out.res.State != lib.StateFailed {
		t.Fatalf("state %q, want failed: agy exits 0 and says SUCCESS for a skipped tool call", out.res.State)
	}
	last := statusOf(t, events[len(events)-1])
	if text := joinParts(last.Status.Message.Parts); !strings.HasPrefix(text, "reason: "+agyPermissionDeniedToken) {
		t.Errorf("reason %q", text)
	}
}

// The fixtures stay the dialect the decoder reads: every line is an agy
// event, and each fixture ends in exactly one result per user message.
func TestTheAgyFixturesAreAgyLines(t *testing.T) {
	for _, name := range []string{"basic", "deny", "error", "timeout", "cache", "thinking", "tool"} {
		results := 0
		for _, line := range agyFixture(t, name) {
			var ln agyLine
			if err := json.Unmarshal(line, &ln); err != nil || ln.Event == "" {
				t.Errorf("%s: %s", name, line)
			}
			if ln.Event == "result" {
				results++
			}
		}
		if want := map[string]int{"cache": 2, "tool": 2}[name]; results != max(want, 1) {
			t.Errorf("%s: %d results", name, results)
		}
	}
}

// decodeLines runs synthetic agy lines through one decoder and returns the
// results.
func decodeLines(t *testing.T, lines ...string) []Event {
	t.Helper()
	d := agyDriver{}.NewDecoder()
	var out []Event
	for _, l := range lines {
		evs, err := d.Decode([]byte(l))
		if err != nil {
			t.Fatalf("%s: %v", l, err)
		}
		out = append(out, eventsOf(evs, EventResult)...)
	}
	return out
}

func TestAnAgyFailureDetailStaysOneShortLine(t *testing.T) {
	page := "<html>\n<body>\n" + strings.Repeat("upstream says no ", 100) + "\n</body></html>"
	b, _ := json.Marshal(map[string]any{"event": "result", "result": map[string]any{"status": "ERROR", "error": page}})
	r := decodeLines(t, string(b))[0]
	detail := strings.TrimPrefix(r.Token, agyErrorToken+reasonDetailSeparator)
	if !r.Failed || detail == r.Token || strings.ContainsAny(detail, "\n\t") || len([]rune(detail)) > agyDetailCap {
		t.Errorf("token %q: want one line of at most %d runes", r.Token, agyDetailCap)
	}
}

func TestAnUnknownAgyStatusFailsUnderTheGenericToken(t *testing.T) {
	r := decodeLines(t, `{"event":"result","result":{"status":"CANCELLED weird","error":"stopped"}}`)[0]
	if !r.Failed || !strings.HasPrefix(r.Token, agyErrorToken+reasonDetailSeparator+"status CANCELLED weird; stopped") {
		t.Errorf("token %q: an unknown status is a failure under the generic token, with the status in the detail", r.Token)
	}
	if r := decodeLines(t, `{"event":"result","result":{"error":"no status at all"}}`)[0]; !r.Failed || !strings.HasPrefix(r.Token, agyErrorToken) {
		t.Errorf("a result with no status must fail: %+v", r)
	}
}

func TestAnAgyFailureKeepsItsDeniedActionsInTheDetail(t *testing.T) {
	r := decodeLines(t, `{"event":"result","result":{"status":"ERROR","error":"boom","denied_actions":[{"action":"command","display_name":"Bash"}]}}`)[0]
	if !r.Failed || !strings.HasPrefix(r.Token, agyErrorToken+reasonDetailSeparator) || !strings.Contains(r.Token, "command (Bash)") {
		t.Errorf("token %q", r.Token)
	}
	r = decodeLines(t, `{"event":"result","result":{"status":"SUCCESS","finished_reason":"print_timeout","denied_actions":[{"action":"mcp"}]}}`)[0]
	if r.Token != agyPrintTimeoutToken+reasonDetailSeparator+"skipped for want of approval: mcp" {
		t.Errorf("token %q", r.Token)
	}
}

func TestAnAgyResultWithoutUsageKeepsTheBaseline(t *testing.T) {
	results := decodeLines(t,
		`{"event":"result","result":{"status":"SUCCESS","response":"a","usage":{"input_tokens":100,"output_tokens":10,"cache_read_tokens":0}}}`,
		`{"event":"result","result":{"status":"SUCCESS","response":"b"}}`,
		`{"event":"result","result":{"status":"SUCCESS","response":"c","usage":{"input_tokens":150,"output_tokens":25,"cache_read_tokens":20}}}`,
	)
	if u := results[1].Telemetry.usage; u.InputTokens != 0 || u.OutputTokens != 0 {
		t.Errorf("a result without usage reports none: %+v", u)
	}
	if u := results[2].Telemetry.usage; u.InputTokens != 70 || u.OutputTokens != 15 {
		t.Errorf("turn three %+v, want its difference from turn one's (70 in, 15 out)", u)
	}
}

// TestAnAgyToolStepThatSucceedsIsOneActivityInTwoTurns: tool.jsonl (agy
// 1.5.13) is one stream carrying two user messages, so two turns. The first
// turn runs one shell command, a single tool step (step_index 2) that goes
// ACTIVE then DONE. It decodes to one activity for that step, not one per
// state update, and to two turn results, one per user message; neither
// result is a tool completion. This is the recorded DONE tool step that the
// tool-result event (#6814) is checked against once it exists: exactly one
// tool step reaches a terminal state here.
func TestAnAgyToolStepThatSucceedsIsOneActivityInTwoTurns(t *testing.T) {
	lines := agyFixture(t, "tool")
	var userMessages, terminalToolSteps int
	for _, line := range lines {
		var raw struct {
			Event      string `json:"event"`
			StepUpdate struct {
				StepType string `json:"step_type"`
				State    string `json:"state"`
			} `json:"step_update"`
		}
		if err := json.Unmarshal(line, &raw); err != nil {
			t.Fatal(err)
		}
		su := raw.StepUpdate
		if su.StepType == "user_input" && su.State == "DONE" {
			userMessages++
		}
		if su.StepType == "tool" && (su.State == "DONE" || su.State == "ERROR") {
			terminalToolSteps++
		}
	}
	if userMessages != 2 || terminalToolSteps != 1 {
		t.Fatalf("fixture has %d user messages and %d terminal tool steps, want 2 and 1", userMessages, terminalToolSteps)
	}
	d := agyDriver{}.NewDecoder()
	var activities, turnResults int
	for _, line := range lines {
		evs, err := d.Decode(line)
		if err != nil {
			t.Fatalf("%s: %v", line, err)
		}
		for _, ev := range evs {
			switch ev.Kind {
			case EventActivity:
				activities++
				if ev.Tool != "run_command" {
					t.Errorf("activity tool %q, want run_command", ev.Tool)
				}
			case EventResult:
				turnResults++
				if ev.Failed {
					t.Errorf("turn result %d failed with %q", turnResults, ev.Token)
				}
			}
		}
	}
	if activities != terminalToolSteps {
		t.Errorf("%d activities for %d tool steps", activities, terminalToolSteps)
	}
	if turnResults != userMessages {
		t.Errorf("%d turn results for %d user messages", turnResults, userMessages)
	}
}

// TestAnAgyResultWithNullFiguresKeepsTheBaseline: a null duration_seconds or
// usage is no figure, not a zero. It reports nothing, drops nothing, and the
// next result still counts from the last real total.
func TestAnAgyResultWithNullFiguresKeepsTheBaseline(t *testing.T) {
	results := decodeLines(t,
		`{"event":"result","result":{"status":"SUCCESS","response":"a","duration_seconds":10,"usage":{"input_tokens":100,"output_tokens":10,"cache_read_tokens":0}}}`,
		`{"event":"result","result":{"status":"SUCCESS","response":"b","duration_seconds":null,"usage":null}}`,
		`{"event":"result","result":{"status":"SUCCESS","response":"c","duration_seconds":25,"usage":{"input_tokens":150,"output_tokens":25,"cache_read_tokens":20}}}`,
	)
	if tel := results[1].Telemetry; len(tel.dropped) != 0 || tel.usage.InputTokens != 0 || tel.usage.DurationMs != 0 {
		t.Errorf("a result with null figures reported %+v, dropped %q", tel.usage, tel.dropped)
	}
	if u := results[2].Telemetry.usage; u.InputTokens != 70 || u.OutputTokens != 15 || u.DurationMs != 15000 {
		t.Errorf("turn three %+v, want its difference from turn one's (70 in, 15 out, 15000 ms)", u)
	}
}

// TestAnAgyFigureThatGoesBackwardsIsDroppedAndKeepsTheBaseline: a total
// below the last one is dropped, as a decode warning, and does not become the
// baseline the next result counts from.
func TestAnAgyFigureThatGoesBackwardsIsDroppedAndKeepsTheBaseline(t *testing.T) {
	results := decodeLines(t,
		`{"event":"result","result":{"status":"SUCCESS","response":"a","duration_seconds":10,"usage":{"input_tokens":100,"output_tokens":10,"cache_read_tokens":0}}}`,
		`{"event":"result","result":{"status":"SUCCESS","response":"b","duration_seconds":5,"usage":{"input_tokens":50,"output_tokens":5,"cache_read_tokens":0}}}`,
		`{"event":"result","result":{"status":"SUCCESS","response":"c","duration_seconds":25,"usage":{"input_tokens":150,"output_tokens":25,"cache_read_tokens":20}}}`,
	)
	got := results[1].Telemetry.dropped
	for _, want := range []string{"duration_seconds", "usage.input_tokens", "usage.output_tokens"} {
		if !slices.Contains(got, want) {
			t.Errorf("turn two dropped %q, want %s among them", got, want)
		}
	}
	if u := results[2].Telemetry.usage; u.InputTokens != 70 || u.OutputTokens != 15 || u.DurationMs != 15000 {
		t.Errorf("turn three %+v, want its difference from turn one's (70 in, 15 out, 15000 ms)", u)
	}
}

// TestAnAgyDeniedActionWithNoNameIsStillCounted: a denied action with
// neither an action nor a display name still says something after the colon.
func TestAnAgyDeniedActionWithNoNameIsStillCounted(t *testing.T) {
	if got := deniedDetail([]agyDeniedAction{{}, {}}); got != "skipped for want of approval: 2 unnamed action(s)" {
		t.Errorf("deniedDetail = %q", got)
	}
}

// A tool step's terminal state hands its output to the adapter, once, as an
// EventToolResult: the whole output, and what the command printed on its own
// so a Secret it printed reads as a whole text. The step's start carries none.
func TestAnAgyToolStepsOutputIsOneToolResult(t *testing.T) {
	results := eventsOf(decodeAll(t, "tool"), EventToolResult)
	if len(results) != 1 {
		t.Fatalf("%d tool results, want 1", len(results))
	}
	var texts []string
	if err := json.Unmarshal(results[0].ToolResult, &texts); err != nil || len(texts) != 2 || texts[1] != "slept" {
		t.Errorf("tool result %s (%v), want the whole output and what the command printed", results[0].ToolResult, err)
	}
}

// TestAnAgyToolStepsResultIsReportedOnce: a tool step's terminal state is
// one EventToolResult however often agy repeats it, and each step index gets
// its own.
func TestAnAgyToolStepsResultIsReportedOnce(t *testing.T) {
	d := agyDriver{}.NewDecoder()
	got := 0
	for _, l := range []string{
		`{"event":"step_update","step_update":{"step_index":2,"state":"ACTIVE","step_type":"tool","tool_name":"run_command"}}`,
		`{"event":"step_update","step_update":{"step_index":2,"state":"DONE","step_type":"tool","tool_name":"run_command"}}`,
		`{"event":"step_update","step_update":{"step_index":2,"state":"DONE","step_type":"tool","tool_name":"run_command"}}`,
		`{"event":"step_update","step_update":{"step_index":3,"state":"ACTIVE","step_type":"tool","tool_name":"view_file"}}`,
		`{"event":"step_update","step_update":{"step_index":3,"state":"ERROR","step_type":"tool","tool_name":"view_file"}}`,
		`{"event":"step_update","step_update":{"step_index":4,"state":"DONE","step_type":"agent_response"}}`,
	} {
		evs, err := d.Decode([]byte(l))
		if err != nil {
			t.Fatal(err)
		}
		for _, ev := range evs {
			if ev.Kind == EventToolResult {
				got++
			}
		}
	}
	if got != 2 {
		t.Errorf("%d EventToolResult, want 2 (steps 2 and 3, once each)", got)
	}
}
