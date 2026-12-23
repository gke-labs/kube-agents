package workeradapter

import (
	"bytes"
	"encoding/json"
	"log/slog"
	"slices"
	"strings"
	"testing"

	"github.com/gke-labs/kube-agents/a2a/lib"
)

// Each refused shape names the first rule it broke, from the fixed list.
func TestEachRefusedCommandNamesItsReason(t *testing.T) {
	v := testVerbatim()
	for cmd, want := range map[string]string{
		driftCmd: verbatimMatched,
		retroCmd: verbatimMatched,
		"python " + testDriftScript + " --cluster-record --project p1": verbatimNotPython3,
		"bash -c 'python3 " + testDriftScript + " --cluster-record'":   verbatimNotPython3,
		"cd /tmp && python3 " + testDriftScript + " --cluster-record":  verbatimNotPython3,
		driftCmd + " 2>&1":           verbatimUnplainToken,
		driftCmd + " | tee /tmp/out": verbatimUnplainToken,
		"python3 " + testDriftScript + " --cluster-record --project 'p1'":       verbatimUnplainToken,
		strings.TrimSuffix(retroCmd, "\nSLICE"):                                 verbatimBadHeredoc,
		driftCmd + "\necho done":                                                verbatimSecondLine,
		"python3 fleet_drift.py --cluster-record --project p1":                  verbatimOtherScriptPath,
		"python3 " + testDriftScript + " --project p1 --location l --cluster c": verbatimFlagMissing,
	} {
		_, got := v.matchReason(cmd)
		if got != want {
			t.Errorf("matchReason(%q) = %q, want %q", cmd, got, want)
		}
		if !slices.Contains(verbatimMatchReasons, got) {
			t.Errorf("reason %q is not in verbatimMatchReasons", got)
		}
	}
	// An entry with an args pattern: the seal naming an audit outside it.
	other := strings.Replace(auditSealCmd, "--audit compliance-audit", "--audit not-an-audit", 1)
	if _, got := shippedVerbatim(t).matchReason(other); got != verbatimArgsPattern {
		t.Errorf("matchReason(%q) = %q, want %q", other, got, verbatimArgsPattern)
	}
}

// The log line about a call naming an allowlisted script carries only
// values from fixed sets: the message, an allowlist entry's own script
// name, matched or not-matched, and a listed reason. No command text, no
// argument, no path the model wrote can reach it, whatever the command.
func TestTheMatchLogCarriesNothingFromTheCommand(t *testing.T) {
	const secret = "s3cretVALUEzz9"
	commands := []string{
		driftCmd + " --project " + secret,
		retroCmd,
		"python " + testDriftScript + " --cluster-record --token=" + secret,
		"cd /home/" + secret + " && python3 " + testDriftScript + " --cluster-record",
		"python3 /tmp/" + secret + "/fleet_drift.py --cluster-record",
		"python3 " + testRetroScript + " --cluster-review " + secret + " 2>&1 | tee " + secret,
		"echo upgrade_retrospective.py " + secret,
		"ls /tmp", // names no script: no line
	}
	allowed := map[string][]string{
		"msg":    {"verbatim collector call"},
		"level":  {"INFO"},
		"entry":  {"fleet_drift.py", "upgrade_retrospective.py"},
		"result": {"matched", "not-matched"},
		"reason": verbatimMatchReasons,
	}
	var buf bytes.Buffer
	log := slog.New(slog.NewJSONHandler(&buf, &slog.HandlerOptions{ReplaceAttr: func(_ []string, a slog.Attr) slog.Attr {
		if a.Key == slog.TimeKey {
			return slog.Attr{}
		}
		return a
	}}))
	c := newVerbatimCapture(testVerbatim()).withLog(log)
	for i, cmd := range commands {
		c.started(bashCall(t, string(rune('a'+i)), cmd))
	}
	lines := strings.Split(strings.TrimSpace(buf.String()), "\n")
	if len(lines) != len(commands)-1 {
		t.Fatalf("%d log lines for %d commands naming a script, want one each:\n%s", len(lines), len(commands)-1, buf.String())
	}
	for _, line := range lines {
		if strings.Contains(line, secret) || strings.Contains(line, lib.ScriptRoot) {
			t.Errorf("a log line carries command text: %s", line)
		}
		var rec map[string]any
		if err := json.Unmarshal([]byte(line), &rec); err != nil {
			t.Fatalf("not JSON: %s", line)
		}
		for k, v := range rec {
			s, ok := v.(string)
			if !ok || !slices.Contains(allowed[k], s) {
				t.Errorf("log field %s=%v is not one of the fixed values %v", k, v, allowed[k])
			}
		}
	}
}

// A capture with no allowlist, as on every task but a child, logs nothing.
func TestNoAllowlistLogsNoMatch(t *testing.T) {
	var buf bytes.Buffer
	c := newVerbatimCapture(nil).withLog(slog.New(slog.NewJSONHandler(&buf, nil)))
	c.started(bashCall(t, "a", driftCmd))
	if buf.Len() != 0 {
		t.Errorf("logged %q with no allowlist", buf.String())
	}
}
