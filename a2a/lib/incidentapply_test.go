package lib

import (
	"os"
	"path/filepath"
	"strings"
	"testing"
)

// incidentApplyReport is test_incident_context.py's ApplyRecordingTest.REPORT.
const incidentApplyReport = "## Triage\nOOMKilled at 64Mi.\n\n" +
	"**Option A: Raise the memory limit to 128Mi** (recommended)\n" +
	"**Option B: Restore the secret**\n" +
	"**Option C: Scale & wait**\n"

// The hook's own tables (test_every_form_an_apply_arrives_in_is_recorded and
// test_a_reply_that_only_mentions_apply_is_not_recorded), so the two copies
// answer every case alike, plus this gateway's option-button replies.
func TestIsIncidentApply(t *testing.T) {
	applies := []string{
		"apply",
		"Apply.",
		"apply please",
		"please apply",
		"yes, apply Option B",
		"ok apply b, thanks",
		"<@U123> apply",
		"@kube-agents apply",
		"*apply*",
		"`apply`",
		"&gt; apply",
		":+1: apply",
		"~not that one~ apply Option B",
		"apply Option B: Restore the secret",
		"apply b: restore  the *secret*.",
		"apply: Raise the memory limit to 128Mi",
		"apply Option A: Raise the memory limit to 128Mi (recommended)",
		"apply C: Scale &amp; wait",
		// The next presenter's option buttons (chat_message.TRIAGE_REPLY).
		"Restore the secret — apply Option B",
		"Option A: Raise the memory limit to 128Mi — apply Option A",
		"Raise the memory limit to… — apply Option A",
		"Scale & wait — apply",
		// The button shape with a label that is no option: read as typed.
		"yes — apply",
		"ok — apply Option B",
		// An empty label leaves only a lead of a dash and spaces, which the
		// hook's _APPLY_LEAD consumes too: incident_context._is_apply answers
		// true for " — apply Option B".
		" — apply Option B",
		// Leads RE2 needed spelling out for.
		"@bot\u00a0apply",
		"ok<@U1>apply",
		"yes:+1: apply",
	}
	for _, text := range applies {
		if !IsIncidentApply(text, incidentApplyReport) {
			t.Errorf("IsIncidentApply(%q) = false, want true", text)
		}
	}
	notApplies := []string{
		"apply the change",
		"can you apply option B?",
		"do not apply",
		"applying now",
		"what would apply do?",
		"I am not sure — apply",
		"~apply~",
		"apply: no wait",
		"apply B: actually no, hold off",
		"apply Option B:",
		"Apply B: Restore the secret?",
		"apply B: will it restart the pods?",
		"apply: no wait, open a PR to bump the log level instead",
		"",
		// A button reply whose label is not this report's option.
		"Delete the namespace — apply Option B",
		"Restore the secret — apply Option B please",
	}
	for _, text := range notApplies {
		if IsIncidentApply(text, incidentApplyReport) {
			t.Errorf("IsIncidentApply(%q) = true, want false", text)
		}
	}
}

// A question the report itself asks is still a question (the hook's
// test_a_question_is_not_an_apply_even_when_the_report_asks_it_too).
func TestIsIncidentApplyRefusesAQuestionTheReportAsks(t *testing.T) {
	report := incidentApplyReport + "\nWill it restart the pods?\n"
	if IsIncidentApply("apply B: will it restart the pods?", report) {
		t.Error("a question the report asks was read as an apply")
	}
}

// The struck-through rule is the one RE2 cannot express, so it is a scanner;
// these pin the boundaries the hook's lookarounds draw.
func TestStripStruck(t *testing.T) {
	for in, want := range map[string]string{
		"~not that one~ apply":    " apply",
		"~apply~":                 "",
		"a~b~ apply":              "a~b~ apply", // opens after a word character
		"~ not struck~ apply":     "~ not struck~ apply",
		"~not struck ~ apply":     "~not struck ~ apply",
		"~a~b apply":              "~a~b apply", // closes before a word character
		"~~double~~ apply":        "~~double~~ apply",
		"~line\nbreak~ apply":     "~line\nbreak~ apply",
		"x ~one~ and ~two~ apply": "x  and  apply",
		"~unclosed apply":         "~unclosed apply",
		"~~x~ apply":              "~~x~ apply", // a tilde is never the first character inside
	} {
		if got := stripStruck(in); got != want {
			t.Errorf("stripStruck(%q) = %q, want %q", in, got, want)
		}
	}
}

// The port follows these lines of incident_context; a change to one of them
// turns this red, so the two copies move together.
func TestIncidentApplyMirrorsTheHook(t *testing.T) {
	src, err := os.ReadFile(filepath.Join("..", "..", "agents", "platform", "plugins", "incident_context", "__init__.py"))
	if err != nil {
		t.Skipf("incident_context source not beside this module: %v", err)
	}
	text := string(src)
	for _, line := range []string{
		`_APPLY_STRUCK = re.compile(r"(?<![\w~])~(?=\S)[^~\n]+?(?<=\S)~(?![\w~])")`,
		`_APPLY_MARKUP = str.maketrans("", "", "*_~` + "`" + `'\"‘’“”")`,
		`    r"^(?:\s+|<@[UWB][A-Z0-9]+>|@\S+|&gt;|:[\w+-]+:|[^\w\s]|(?:yes|ok|okay|sure|please)\b)*",`,
		`    r"apply(?:\s+(?:option\s+)?[A-Z]\b)?"`,
		`    r"(?::(.*)|[,.!]*(?:\s*(?:please|thanks|thank\s+you|ty)[.!]*)?\s*)",`,
		`_APPLY_ESCAPES = (("&lt;", "<"), ("&gt;", ">"), ("&amp;", "&"))`,
		`_APPLY_TEXT_END = ".! "`,
		`_APPLY_RECOMMENDED_SUFFIX = " (recommended)"`,
		`_APPLY_QUESTION_END = "?"`,
		`APPLY_PATH = "/v1/incidents/apply"`,
	} {
		if !strings.Contains(text, line) {
			t.Errorf("incident_context no longer carries %s; update IsIncidentApply to match", line)
		}
	}
	msg, err := os.ReadFile(filepath.Join("..", "..", "agents", "platform", "scripts", "chat_message.py"))
	if err != nil {
		t.Skipf("chat_message source not beside this module: %v", err)
	}
	for _, line := range []string{
		`TRIAGE_REPLY = "{label} — {action}"`,
		`TRIAGE_OPTION_ACTION = "apply Option {letter}"`,
		`TRIAGE_SINGLE_ACTION = "apply"`,
	} {
		if !strings.Contains(string(msg), line) {
			t.Errorf("chat_message no longer carries %s; update triageButtonLabel to match", line)
		}
	}
}
