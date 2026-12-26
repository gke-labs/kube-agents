package chatanswer

import (
	"encoding/json"
	"os"
	"reflect"
	"slices"
	"strings"
	"testing"

	"github.com/gke-labs/kube-agents/a2a/lib"
	"github.com/gke-labs/kube-agents/a2a/lib/askkind"
)

// askKind is the bridge's mark.ask reading (a2a/lib/askkind), here only so
// the ask_kind section of testdata/chat_cases.json runs where the file now
// lives.
func askKind(text string) string { return askkind.Kind(text) }

// chatCases is testdata/chat_cases.json: the Python presenter's own answers,
// which agents/platform/scripts/test_chat_message.py keeps in step with it.
type chatCases struct {
	SplitAnswer []struct {
		In       string   `json:"in"`
		Headline string   `json:"headline"`
		Body     []string `json:"body"`
	} `json:"split_answer"`
	Plain []struct {
		In  string `json:"in"`
		Out string `json:"out"`
	} `json:"plain"`
	AskKind []struct {
		In   string `json:"in"`
		Kind string `json:"kind"`
	} `json:"ask_kind"`
	AnswerChat []struct {
		In   string          `json:"in"`
		Chat json.RawMessage `json:"chat"`
	} `json:"answer_chat"`
	PostedOffer []struct {
		In      string `json:"in"`
		Posted  string `json:"posted"`
		Summary string `json:"summary"`
		Rest    string `json:"rest"`
		OK      bool   `json:"ok"`
	} `json:"posted_offer"`
}

func loadChatCases(t *testing.T) chatCases {
	t.Helper()
	raw, err := os.ReadFile("testdata/chat_cases.json")
	if err != nil {
		t.Fatal(err)
	}
	var cases chatCases
	if err := json.Unmarshal(raw, &cases); err != nil {
		t.Fatal(err)
	}
	if len(cases.SplitAnswer) == 0 || len(cases.Plain) == 0 || len(cases.AskKind) == 0 || len(cases.AnswerChat) == 0 || len(cases.PostedOffer) == 0 {
		t.Fatal("testdata/chat_cases.json has an empty section")
	}
	return cases
}

func TestSplitAnswerMatchesThePresenter(t *testing.T) {
	for _, c := range loadChatCases(t).SplitAnswer {
		headline, body := splitAnswer(c.In)
		if body == nil {
			body = []string{}
		}
		if headline != c.Headline || !slices.Equal(body, c.Body) {
			t.Errorf("splitAnswer(%q) = %q, %q; want %q, %q", c.In, headline, body, c.Headline, c.Body)
		}
	}
}

func TestPlainLineMatchesThePresenter(t *testing.T) {
	for _, c := range loadChatCases(t).Plain {
		if got := plainLine(c.In); got != c.Out {
			t.Errorf("plainLine(%q) = %q, want %q", c.In, got, c.Out)
		}
	}
}

func TestAskKindMatchesThePresenter(t *testing.T) {
	for _, c := range loadChatCases(t).AskKind {
		if got := askKind(c.In); got != c.Kind {
			t.Errorf("askKind(%q) = %q, want %q", c.In, got, c.Kind)
		}
	}
}

// The whole answer layout, the clause cut and the options as choices
// included, is chat_message.answer_message's: null where it posts text.
func TestAnswerChatMatchesThePresenter(t *testing.T) {
	for _, c := range loadChatCases(t).AnswerChat {
		msg, ok := answerChat(c.In)
		got := []byte("null")
		if ok {
			var err error
			if got, err = json.Marshal(msg); err != nil {
				t.Fatal(err)
			}
		}
		if !sameChat(t, lib.Part{Data: got}, c.Chat) {
			t.Errorf("answerChat(%.60q) = %s\nwant %s", c.In, got, c.Chat)
		}
	}
}

// The answer: the rest as the detail, under "why" past the detail's cap, and
// no chat message where the presenter posts plain text.
func TestAnswerChat(t *testing.T) {
	msg, ok := answerChat("**Yes.** It restarted 14 times.\n\nRaise the limit.")
	if !ok || msg.Headline != "Yes." || msg.Detail != "It restarted 14 times.\n\nRaise the limit." || msg.Fold != nil {
		t.Fatalf("answerChat = %+v, %v", msg, ok)
	}
	if msg, ok := answerChat("Done."); !ok || msg.Detail != "" || msg.Fold != nil {
		t.Errorf("one sentence: %+v, %v; want a headline alone", msg, ok)
	}
	long := "X" + strings.Repeat("x", chatDetailMax)
	if msg, ok := answerChat("Done. " + long); !ok || msg.Detail != "" || msg.Fold == nil || msg.Fold.Title != "why" || msg.Fold.Text != long {
		t.Errorf("a rest past the detail's cap: %+v, %v; want it under why", msg, ok)
	}
	if _, ok := answerChat("```\nkubectl get pods\n```"); ok {
		t.Error("an answer opening on a fence has no headline, so no chat message")
	}
	if _, ok := answerChat("Done. X" + strings.Repeat("x", chatFoldTextMax)); ok {
		t.Error("a rest past the fold's cap posts as text")
	}
	part, ok := resultChatPart("**Yes.** It restarted 14 times.")
	if !ok || part.Kind != "data" || !strings.Contains(string(part.Data), `"schema":"kube-agents.chat/v1"`) {
		t.Errorf("resultChatPart = %+v, %v", part, ok)
	}
}

// An invalid UTF-8 byte inside an open bracket at the sentence's end is
// masked at its own width: no write past the buffer, no panic.
func TestClauseCutSurvivesAnInvalidByteInABracket(t *testing.T) {
	sentence := strings.Repeat("word ", 40) + "and more (open \xff"
	splitAnswer(sentence)
	clauseCut(sentence)
}

// The presenter's linear-time cases: nothing here retries a line's end from
// every marker.
func TestSplitAnswerStaysLinear(t *testing.T) {
	for _, line := range []string{
		strings.Repeat("See e.g. A ", 4000) + "end.",
		"x " + strings.Repeat("`", 20000),
		strings.Repeat("**a ", 10000),
		strings.Repeat("__a ", 10000),
		strings.Repeat("[a", 20000),
	} {
		splitAnswer(line)
		plainLine(line)
	}
}

// visibleText takes off every step-shaped line at an answer's end, refused or
// not: the line is plumbing no surface shows as text.
func TestVisibleText(t *testing.T) {
	for in, want := range map[string]string{
		"Up.\n\n[next: check seeded-a]":                  "Up.",
		"Up.\n[next: a]\n[next: b]\n":                    "Up.",
		"Up.\r\n\r\n[next: check seeded-a]\r\n":          "Up.",
		"Up.\n\n[next: " + strings.Repeat("x", 80) + "]": "Up.",
		"Up. [next: inline]":                             "Up. [next: inline]",
		"Up.\n[next: a]\x0c\n[next: b]":                  "Up.",
		"Up.\n\u00a0[next: b]":                           "Up.",
		"Up.":                                            "Up.",
		"[next: check]":                                  "",
	} {
		if got := visibleText(in); got != want {
			t.Errorf("visibleText(%q) = %q, want %q", in, got, want)
		}
	}
}

// heldStepTail holds back a last line that may still become a step line,
// and nothing else: a delta split inside "[next:" or inside its label waits
// for the rest, and so does one cut right after a line break.
func TestHeldStepTail(t *testing.T) {
	type split struct{ head, tail string }
	for in, want := range map[string]split{
		"Up.\n\n[":                         {"Up.\n\n", "["},
		"Up.\n\n[ne":                       {"Up.\n\n", "[ne"},
		"Up.\n\n[NEXT:":                    {"Up.\n\n", "[NEXT:"},
		"Up.\n\n[next: raise the li":       {"Up.\n\n", "[next: raise the li"},
		"Up.\n\n  [next: raise":            {"Up.\n\n", "  [next: raise"},
		"[next: raise":                     {"", "[next: raise"},
		"Up.\n\n[next: raise it]":          {"Up.\n\n", "[next: raise it]"},
		"Up.\r\n\r\n[next: raise":          {"Up.\r\n\r\n", "[next: raise"},
		"Up.\n\n[next: raise it] now":      {"Up.\n\n[next: raise it] now", ""},
		"Up.\n\n[next: a]\nMore.":          {"Up.\n\n[next: a]\nMore.", ""},
		"Up.\n\n[next: raise it]\n":        {"Up.\n\n", "[next: raise it]\n"},
		"Up.\n\n[next: raise it]\r\n\n":    {"Up.\n\n", "[next: raise it]\r\n\n"},
		"[next: raise it]\n":               {"", "[next: raise it]\n"},
		"Up.\n\n[ne\n":                     {"Up.\n\n[ne\n", ""},
		"Up.\n\n[see the docs":             {"Up.\n\n[see the docs", ""},
		"Up.\n\n[next: rotate [redacted":   {"Up.\n\n", "[next: rotate [redacted"},
		"Up.\n\n[next: rotate [redacted]":  {"Up.\n\n", "[next: rotate [redacted]"},
		"Up.\n\n[next: rotate [redacted]]": {"Up.\n\n", "[next: rotate [redacted]]"},
		"Up.\n\n[next: a] b":               {"Up.\n\n[next: a] b", ""},
		"Up.\n\n[next: a] [b":              {"Up.\n\n[next: a] [b", ""},
		"Up. [next":                        {"Up. [next", ""},
		"Up.\n[next: a]\n[":                {"Up.\n", "[next: a]\n["},
		"Up.\n[next: a]\n\n[next: b":       {"Up.\n", "[next: a]\n\n[next: b"},
		"Up.\n[next: a]\n[next: b]\n":      {"Up.\n", "[next: a]\n[next: b]\n"},
		"Up.\n\n[next: a]\r\n[ne":          {"Up.\n\n", "[next: a]\r\n[ne"},
		"Up.\n":                            {"Up.\n", ""},
		"Up.":                              {"Up.", ""},
		"":                                 {"", ""},
	} {
		head, tail := heldStepTail(in)
		if head != want.head || tail != want.tail {
			t.Errorf("heldStepTail(%q) = (%q, %q), want (%q, %q)", in, head, tail, want.head, want.tail)
		}
		if head+tail != in {
			t.Errorf("heldStepTail(%q) loses text: %q + %q", in, head, tail)
		}
	}
}

// A step line held above an open one stays with it: the head would drop it
// at its end (visibleText), and the next piece can still show it isn't the
// answer's last line. Progress joined from the two pieces keeps both lines.
func TestHeldStepTailKeepsAStepLineAboveTheHeldLine(t *testing.T) {
	var progress string
	tail := ""
	for _, piece := range []string{"Up.\n[next: a]\n[", "next: b]\nMore."} {
		var head string
		head, tail = heldStepTail(tail + piece)
		progress += visibleText(head)
	}
	progress += visibleText(tail)
	if want := "Up.\n[next: a]\n[next: b]\nMore."; progress != want {
		t.Errorf("progress %q, want %q", progress, want)
	}
}

// An open line longer than heldStepTailMax goes out as text, so a line that
// never closes is not joined and rescanned on every delta.
func TestHeldStepTailReleasesALongOpenLine(t *testing.T) {
	short := "Up.\n[next: " + strings.Repeat("x", heldStepTailMax-len("[next: "))
	if head, tail := heldStepTail(short); head != "Up.\n" || tail != short[len("Up.\n"):] {
		t.Errorf("an open line of %d bytes: (%q, %d-byte tail), want it held", heldStepTailMax, head, len(tail))
	}
	long := short + "x"
	if head, tail := heldStepTail(long); head != long || tail != "" {
		t.Errorf("an open line of %d bytes: %d-byte tail, want none", heldStepTailMax+1, len(tail))
	}
}

// A long run of step lines above a held line is held only up to
// heldStepTailMax, so it isn't joined and rescanned whole on every delta.
func TestHeldStepTailBoundsAHeldRunOfStepLines(t *testing.T) {
	text := "Up.\n" + strings.Repeat("[next: check the pods]\n", 200) + "[ne"
	head, tail := heldStepTail(text)
	if head+tail != text {
		t.Fatalf("heldStepTail loses text: %d + %d bytes of %d", len(head), len(tail), len(text))
	}
	if len(tail) > heldStepTailMax {
		t.Errorf("tail of %d bytes, want at most %d", len(tail), heldStepTailMax)
	}
	if !strings.HasSuffix(tail, "[next: check the pods]\n[ne") {
		t.Errorf("tail %q, want the step lines nearest the held line", tail)
	}
}

// A whole step line holds its tail only up to heldStepTailMax too: neither
// a step line followed by a long run of blank space nor a step line longer
// than the cap is held and joined to every later delta.
func TestHeldStepTailBoundsAHeldWholeStepLine(t *testing.T) {
	for name, text := range map[string]string{
		"blank space after it": "Up.\n[next: a]\n" + strings.Repeat("\n", heldStepTailMax),
		"a long label":         "Up.\n[next: " + strings.Repeat("x", heldStepTailMax) + "]",
	} {
		head, tail := heldStepTail(text)
		if head+tail != text {
			t.Fatalf("%s: heldStepTail loses text", name)
		}
		if len(tail) > heldStepTailMax {
			t.Errorf("%s: tail of %d bytes, want at most %d", name, len(tail), heldStepTailMax)
		}
	}
}

// The whole-step-line cap in heldStepTail and the cap in stepLinesAbove each
// hold a tail of exactly heldStepTailMax bytes and refuse one byte more. The
// open line's cap has its own rows in TestHeldStepTailReleasesALongOpenLine.
func TestHeldStepTailHoldsExactlyTheCap(t *testing.T) {
	// A whole step line of exactly the cap is held; one byte longer, it is
	// released.
	whole := "[next: " + strings.Repeat("x", heldStepTailMax-len("[next: ]")) + "]"
	if head, tail := heldStepTail("Up.\n" + whole); head != "Up.\n" || tail != whole {
		t.Errorf("a step line of %d bytes: (%q, %d-byte tail), want it held", len(whole), head, len(tail))
	}
	longer := "[next: x" + whole[len("[next: "):]
	if head, tail := heldStepTail("Up.\n" + longer); tail != "" || head != "Up.\n"+longer {
		t.Errorf("a step line of %d bytes: %d-byte tail, want none", len(longer), len(tail))
	}

	// A step line above a held open line joins the tail when the two make
	// exactly the cap; one byte more, and only the open line is held.
	open := "[ne"
	above := "[next: " + strings.Repeat("x", heldStepTailMax-len("[next: ]\n")-len(open)) + "]"
	if head, tail := heldStepTail("Up.\n" + above + "\n" + open); head != "Up.\n" || tail != above+"\n"+open {
		t.Errorf("a step line above, %d bytes with the open line: (%q, %d-byte tail), want both held", len(above)+1+len(open), head, len(tail))
	}
	aboveLonger := "[next: x" + above[len("[next: "):]
	if head, tail := heldStepTail("Up.\n" + aboveLonger + "\n" + open); tail != open || head != "Up.\n"+aboveLonger+"\n" {
		t.Errorf("a step line above, %d bytes with the open line: %d-byte tail, want only the open line", len(aboveLonger)+1+len(open), len(tail))
	}
}

// withNote puts a note above a declared step's line, which has to stay last,
// and after the answer when it declares none.
func TestWithNote(t *testing.T) {
	note := "\n\n(note)"
	for in, want := range map[string]string{
		"Up.\n\n[next: check seeded-a]": "Up.\n\n(note)\n\n[next: check seeded-a]",
		"Up.":                           "Up.\n\n(note)",
	} {
		got := withNote(in, note)
		if got != want {
			t.Errorf("withNote(%q) = %q, want %q", in, got, want)
		}
		if _, step := nextStep(got); strings.Contains(in, "[next:") && step != "check seeded-a" {
			t.Errorf("withNote(%q) lost the step: nextStep = %q", in, step)
		}
	}
}

func sameChat(t *testing.T, got lib.Part, want json.RawMessage) bool {
	t.Helper()
	var g, w any
	if err := json.Unmarshal(got.Data, &g); err != nil {
		t.Fatal(err)
	}
	if err := json.Unmarshal(want, &w); err != nil {
		t.Fatal(err)
	}
	return reflect.DeepEqual(g, w)
}

// The layout's buttons carry no format characters: an option's name or a
// declared step written with a zero-width mark or a bidirectional control
// becomes a clean label, so the message validates and keeps its buttons.
func TestTheLayoutsButtonsCarryNoFormatCharacter(t *testing.T) {
	offer := "Two ways to go.\n\n- **Canary\u200b first**: one cluster, then the rest.\n- **All at\u202e once**: every cluster now.\n\nWhich one should I go with?"
	msg, ok := answerChat(offer)
	if !ok || len(msg.Choices) != 2 || msg.Choices[0].Text != "Canary first" || msg.Choices[1].Text != "All at once" {
		t.Fatalf("answerChat = %+v, %v; want two clean option labels", msg.Choices, ok)
	}
	step := "The pod is OOMKilled at its 64Mi limit.\n\n[next: raise the\u2060 memory limit]"
	msg, ok = answerChat(step)
	if !ok || len(msg.Choices) != 1 || msg.Choices[0].Text != "raise the memory limit" || !msg.Choices[0].Next {
		t.Fatalf("answerChat = %+v, %v; want one clean next step", msg.Choices, ok)
	}
	// Removed from between two spaces, it leaves one space, as the options'
	// labels do (and the Python port).
	spaced := "Running.\n\n[next: raise \u200b limit]"
	if msg, ok := answerChat(spaced); !ok || len(msg.Choices) != 1 || msg.Choices[0].Text != "raise limit" {
		t.Fatalf("answerChat(%q) = %+v, %v; want the step %q", spaced, msg.Choices, ok, "raise limit")
	}
	for _, a := range []string{offer, step} {
		if _, ok := resultChatPart(a); !ok {
			t.Errorf("resultChatPart(%.40q) refused: the cleaned message should validate", a)
		}
	}
}

// A step line whose label holds a bracketed run, such as the scrub's
// "[redacted]", is still a step line: it comes off the text, and its label,
// which no button can carry, is what refusedStep says. Two steps on one line
// or a deeper bracket is no step line, and refusedStep says nothing for a
// link or a mention.
func TestARedactedStepIsAStepLineItsLabelRefuses(t *testing.T) {
	for _, line := range []string{"[next: rotate [redacted]]", "[next: [x] check]", "[NEXT: a [b] c [d]]"} {
		answer := "Up.\n\n" + line
		if got := visibleText(answer); got != "Up." {
			t.Errorf("visibleText(%q) = %q, want Up.", answer, got)
		}
		if rest, step := nextStep(answer); rest != answer || step != "" {
			t.Errorf("nextStep(%q) = (%q, %q), want none", answer, rest, step)
		}
	}
	for _, answer := range []string{"Up.\n[next: open [the runbook](https://x.example/r)]", "Up.\n[next: [link](https://x/?q=<@U1>)]"} {
		if rest, step := nextStep(answer); rest != answer || step != "" {
			t.Errorf("nextStep(%q) = (%q, %q), want none: a link is no button", answer, rest, step)
		}
	}
	for _, line := range []string{"[next: a] or [next: b]", "[next: a [b [c]]]", "[next: a [b]", "[next: a] b]"} {
		answer := "Up.\n" + line
		if got := visibleText(answer); got != answer {
			t.Errorf("visibleText(%q) = %q, want it whole", answer, got)
		}
	}
	long := strings.Repeat("x", buttonTextMax+1)
	for answer, want := range map[string]string{
		"Up.\n[next: rotate [redacted]]":     "rotate [redacted]",
		"Up.\n[next: **rotate** [redacted]]": "rotate [redacted]",
		"Up.\n[next: " + long + "]":          long,
		"Up.\n[next: check seeded-a]":        "",
		"Up.":                                "",
		"Up.\n[next: ask <@U1> [x]]":         "",
		"Up.\n[next: a [x]]\n[next: b [y]]":  "",
		"Up.\n[next: [**]]":                  "",
		"Up.\n[next: [x]]\nAnything else?":   "",
		"Up.\n[next: [redacted]]":            "",
		"Up.\n[next: open [the runbook](https://x.example/r) " + long + "]": "",
	} {
		if got := refusedStep(answer); got != want {
			t.Errorf("refusedStep(%q) = %q, want %q", answer, got, want)
		}
	}
}

// A step, or an option, that reads as a fixed option reply ("apply",
// "apply Option B") is no button: a click on it would arrive as a click on
// an incident option, which the gateway reads against the report of the
// clicked message, and an answer is no report. The step is said in words at
// the end of the detail, and an offer with such a label keeps the plain
// layout. A step that only holds those words inside more text, or in
// another letter case, is no fixed option reply and stays a button. Catches:
// a step button that the gateway refuses on the session route; the words of
// the step lost with its button; the rule applied to a longer step.
func TestAStepThatReadsAsAFixedOptionReplyIsNoButton(t *testing.T) {
	for step, plain := range map[string]string{
		"apply":                     "apply",
		"apply Option B":            "apply Option B",
		"**apply Option B**":        "apply Option B",
		"apply  Option\u200b B":     "apply Option B",
		"apply Option\u200b\u200bB": "apply OptionB",
	} {
		answer := "The limit is too low.\n\nOption B raises it.\n\n[next: " + step + "]"
		msg, ok := answerChat(answer)
		if plain == "apply OptionB" {
			// With its format characters gone this step is no fixed option
			// reply: it stays a button.
			if !ok || len(msg.Choices) != 1 || msg.Choices[0].Text != plain {
				t.Errorf("answerChat(%q) = %+v, %v; want the step %q as its one choice", answer, msg.Choices, ok, plain)
			}
			continue
		}
		if !ok || len(msg.Choices) != 0 {
			t.Fatalf("answerChat(%q) = %+v, %v; want a message with no choice", answer, msg.Choices, ok)
		}
		if want := "Option B raises it.\n\n" + refusedStepLead + plain; msg.Detail != want {
			t.Errorf("answerChat(%q) detail = %q, want %q", answer, msg.Detail, want)
		}
		if _, ok := resultChatPart(answer); !ok {
			t.Errorf("resultChatPart(%q) refused: the message should validate", answer)
		}
	}
	for _, step := range []string{"apply Option B to payments-api", "Apply option b", "apply option B", "apply Option BB", "reapply", "apply the fix"} {
		answer := "The limit is too low.\n\n[next: " + step + "]"
		msg, ok := answerChat(answer)
		if !ok || len(msg.Choices) != 1 || msg.Choices[0].Text != step || !msg.Choices[0].Next {
			t.Errorf("answerChat(%q) = %+v, %v; want the step as its one choice", answer, msg.Choices, ok)
		}
	}
	for _, label := range []string{"apply", "apply Option B"} {
		offer := "Two ways to go.\n\n- **" + label + "**: the first way.\n- **Wait**: do nothing for now.\n\nWhich one should I go with?"
		msg, ok := answerChat(offer)
		if !ok || len(msg.Choices) != 0 {
			t.Errorf("answerChat(%q) = %+v, %v; want the plain layout with no choice", offer, msg.Choices, ok)
		}
		text := msg.Headline + "\n" + msg.Detail
		if msg.Fold != nil {
			text += "\n" + msg.Fold.Text
		}
		if !strings.Contains(text, label) {
			t.Errorf("answerChat(%q) lost the option %q from its text: %+v", offer, label, msg)
		}
	}
	// The control: the same offer with two other labels is two choices.
	if msg, ok := answerChat("Two ways to go.\n\n- **Raise it**: the first way.\n- **Wait**: do nothing for now.\n\nWhich one should I go with?"); !ok || len(msg.Choices) != 2 {
		t.Fatalf("the control offer = %+v, %v; want two choices", msg.Choices, ok)
	}
}

// A final "[confirm: <summary>]" line the gateway takes as an offer: the
// layout leaves it out of the headline and the detail and makes no choice of
// it, while the answer's text keeps it for the gateway to read. The refusals
// and the lines that stay prose are the shared cases' (chat_cases.json,
// TestAnswerChatMatchesThePresenter) (#4429).
func TestAnswerChatLeavesTheConfirmMarkerOut(t *testing.T) {
	t.Parallel()
	marker := "[confirm: upgrade seeded-c to 1.33.4]"
	answer := "seeded-c is behind. It runs 1.32.9.\n\n" + marker
	msg, ok := answerChat(answer)
	if !ok || msg.Headline != "seeded-c is behind." || msg.Detail != "It runs 1.32.9." || len(msg.Choices) != 0 || msg.Fold != nil {
		t.Fatalf("answerChat(%q) = %+v, %v; want the marker out of the layout", answer, msg, ok)
	}
	// The headline reads the same as the answer without the marker.
	plain, _ := answerChat("seeded-c is behind. It runs 1.32.9.")
	if msg.Headline != plain.Headline || msg.Detail != plain.Detail {
		t.Errorf("with the marker %+v, without %+v; want the same layout", msg, plain)
	}
	// The text is unchanged: only the layout drops the line.
	for name, got := range map[string]string{"VisibleText": VisibleText(answer), "VisibleOr": VisibleOr(answer)} {
		if got != answer {
			t.Errorf("%s(%q) = %q; want the answer as written", name, answer, got)
		}
	}
	// A step line just above it is still the answer's step.
	msg, ok = answerChat("Up.\n\n[next: check seeded-b]\n" + marker)
	if !ok || msg.Headline != "Up." || msg.Detail != "" || len(msg.Choices) != 1 || msg.Choices[0].Text != "check seeded-b" || !msg.Choices[0].Next {
		t.Errorf("a step line then the marker: %+v, %v; want the step as the one choice", msg, ok)
	}
	// A reply that is only the marker makes no offer, so its line is prose
	// and shows.
	if msg, ok := answerChat(marker); !ok || msg.Headline != marker {
		t.Errorf("answerChat(%q) = %+v, %v; want the line as the headline", marker, msg, ok)
	}
	if got := VisibleOr(marker); got != marker {
		t.Errorf("VisibleOr(%q) = %q; want it as written", marker, got)
	}
}

// OfferMarker is the gateway's parseConfirmMarker, refusals included.
func TestOfferMarker(t *testing.T) {
	t.Parallel()
	long := strings.Repeat("x", offerSummaryMax)
	for in, want := range map[string]struct {
		summary, rest string
		ok            bool
	}{
		"Up.\n\n[confirm: a]":             {"a", "Up.", true},
		"\r\nUp.\n[confirm:  a b ]\r\n\n": {"a b", "Up.", true},
		"Up.\n[confirm: " + long + "]":    {long, "Up.", true},
		"Up.\n```\nx\n```\n[confirm: a]":  {"a", "Up.\n```\nx\n```", true},
		"Up.\n[next: a]\n[confirm: b]":    {"b", "Up.\n[next: a]", true},
		"Up.\n[confirm: " + long + "x]":   {"", "", false},
		"Up.\n[confirm: ]":                {"", "", false},
		"Up.\n[confirm: a [b]]":           {"", "", false},
		"Up.\n[confirm: a\u200eb]":        {"", "", false},
		"Up.\n[confirm: a\x7fb]":          {"", "", false},
		"Up.\n[confirm: a\xffb]":          {"", "", false},
		"Up.\n[confirm: a]\x1f":           {"", "", false},
		"Up.\n[confirm: a]\n[confirm: b]": {"", "", false},
		"Up.\n[confirm: a]\nMore.":        {"", "", false},
		"Up.\n```\n[confirm: a]":          {"", "", false},
		"Up.\n```\n[confirm: a]\n```":     {"", "", false},
		"[confirm: a]":                    {"", "", false},
		"[CONFIRM: a]":                    {"", "", false},
		"":                                {"", "", false},
	} {
		summary, rest, ok := OfferMarker(in)
		if !want.ok {
			want.rest = in
		}
		if summary != want.summary || rest != want.rest || ok != want.ok {
			t.Errorf("OfferMarker(%q) = %q, %q, %v; want %q, %q, %v", in, summary, rest, ok, want.summary, want.rest, want.ok)
		}
	}
}

// The text keeps a marker the gateway takes last, with the step lines above
// it taken off as they are at the end of any answer; one it refuses is prose,
// so a step line above it isn't the answer's last line and stays.
func TestVisibleTextSetsTheOfferAside(t *testing.T) {
	t.Parallel()
	for in, want := range map[string]string{
		"Up.\n[next: a]\n[confirm: b]":             "Up.\n\n[confirm: b]",
		"Up.\n\n[next: a]\n\n  [confirm: b]  \n\n": "Up.\n\n[confirm: b]",
		"Up.\n[next: a]\n[next: c]\n[confirm: b]":  "Up.\n\n[confirm: b]",
		"Up.\n[confirm: b]":                        "Up.\n[confirm: b]",
		"[next: a]\n[confirm: b]":                  "[confirm: b]",
		"Up.\n[next: a]\n[confirm: [b]]":           "Up.\n[next: a]\n[confirm: [b]]",
		"Up.\n[confirm: b]\n[next: a]":             "Up.\n[confirm: b]",
	} {
		got := visibleText(in)
		if got != want {
			t.Errorf("visibleText(%q) = %q, want %q", in, got, want)
		}
		if _, rest, ok := OfferMarker(in); ok && steplessText(rest) != "" {
			if summary, rest, ok := OfferMarker(got); !ok || strings.Contains(rest, "[next:") || summary != "b" {
				t.Errorf("visibleText(%q) = %q: OfferMarker gives %q, %q, %v; want the offer kept and no step line", in, got, summary, rest, ok)
			}
		}
	}
	if got := VisibleOr("[next: a]\n[confirm: b]"); got != "[next: a]\n[confirm: b]" {
		t.Errorf("VisibleOr with nothing but a step and an offer = %q; want it as written", got)
	}
}

// A note goes above a marker the gateway takes, which has to stay last, and
// above any step line there; after one it refuses, as after any prose.
func TestWithNoteKeepsTheOfferLast(t *testing.T) {
	t.Parallel()
	note := "\n\n(note)"
	for in, want := range map[string]string{
		"Up.\n\n[confirm: b]":            "Up.\n\n(note)\n\n[confirm: b]",
		"Up.\n\n[next: a]\n[confirm: b]": "Up.\n\n(note)\n\n[next: a]\n\n[confirm: b]",
		"Up.\n\n[confirm: [b]]":          "Up.\n\n[confirm: [b]]\n\n(note)",
		"Up.\n\n[confirm: b]\n[next: a]": "Up.\n\n(note)\n\n[confirm: b]\n[next: a]",
	} {
		got := WithNote(in, note)
		if got != want {
			t.Errorf("WithNote(%q) = %q, want %q", in, got, want)
		}
		if _, _, _, ok := PostedOffer(in); ok {
			if _, _, rest, ok := PostedOffer(got); !ok || !strings.Contains(rest, "(note)") {
				t.Errorf("WithNote(%q) = %q lost the offer", in, got)
			}
		}
	}
}

// PostedOffer is the shared finder: the posted text, VisibleOr's, and the
// offer the gateway reads off it, as the Python presenter has it.
func TestPostedOfferMatchesThePresenter(t *testing.T) {
	t.Parallel()
	for _, c := range loadChatCases(t).PostedOffer {
		summary, posted, rest, ok := PostedOffer(c.In)
		if summary != c.Summary || posted != c.Posted || rest != c.Rest || ok != c.OK {
			t.Errorf("PostedOffer(%q) = %q, %q, %q, %v; want %q, %q, %q, %v", c.In, summary, posted, rest, ok, c.Summary, c.Posted, c.Rest, c.OK)
		}
	}
}

// The layout and the gateway can't disagree: for every shared answer, the
// layout leaves the marker out exactly when the gateway will record an offer
// from the posted text, and the posted text is a fixed point, so the gateway
// reading it with OfferMarker gets PostedOffer's answer.
func TestTheLayoutHidesTheMarkerIffTheGatewayTakesIt(t *testing.T) {
	t.Parallel()
	cases := loadChatCases(t)
	ins := make([]string, 0, len(cases.AnswerChat)+len(cases.PostedOffer))
	for _, c := range cases.AnswerChat {
		ins = append(ins, c.In)
	}
	for _, c := range cases.PostedOffer {
		ins = append(ins, c.In)
	}
	for _, in := range ins {
		_, posted, _, ok := PostedOffer(in)
		if again := visibleOr(posted); again != posted {
			t.Errorf("visibleOr isn't a fixed point on %q: %q then %q", in, posted, again)
		}
		if _, _, gw := OfferMarker(posted); gw != ok {
			t.Errorf("OfferMarker(posted %q) = %v, PostedOffer = %v", posted, gw, ok)
		}
		msg, laid := answerChat(in)
		if !laid {
			continue
		}
		raw, _ := json.Marshal(msg)
		shown := strings.Contains(string(raw), "[confirm:")
		if ok && shown {
			t.Errorf("answerChat(%q) shows the marker the gateway takes: %s", in, raw)
		}
	}
}

// OfferMarker is the gateway's parseConfirmMarker: this is its own table,
// TestConfirmOffer_TheMarkerParseIsStrict in a2a/gateway, so the gateway
// can call OfferMarker in its place with no change.
func TestOfferMarkerIsTheGatewaysParse(t *testing.T) {
	t.Parallel()
	for _, tc := range []struct {
		name, text, summary, rest string
		ok                        bool
	}{
		{"marker last", "Do it.\n[confirm: raise replicas]", "raise replicas", "Do it.", true},
		{"marker last, padded", "Do it.\n  [confirm: raise replicas]  \n", "raise replicas", "Do it.", true},
		{"marker not last", "  [confirm: raise replicas]  \nDo it.", "", "", false},
		{"marker echoed mid-reply", "The child said:\n[confirm: delete prod]\nI'll wait.", "", "", false},
		{"marker in a fence", "Example:\n```\n[confirm: raise replicas]\n```", "", "", false},
		{"marker in a tilde fence", "Example:\n~~~\n[confirm: raise replicas]\n~~~", "", "", false},
		{"marker after a closed fence", "```\nkubectl get pods\n```\n[confirm: raise replicas]", "raise replicas", "```\nkubectl get pods\n```", true},
		{"marker in an unclosed fence", "```\n[confirm: raise replicas]", "", "", false},
		{"a quoted marker in a fence, then the real one", "Earlier:\n```\n[confirm: delete prod]\n```\n[confirm: raise replicas]", "raise replicas", "Earlier:\n```\n[confirm: delete prod]\n```", true},
		{"next", "Do it.\n[next: raise replicas]", "", "", false},
		{"inline", "Do it [confirm: raise replicas] now", "", "", false},
		{"two markers", "Do it.\n[confirm: a]\n[confirm: b]", "", "", false},
		{"empty", "Do it.\n[confirm:   ]", "", "", false},
		{"too long", "Do it.\n[confirm: " + strings.Repeat("x", offerSummaryMax+1) + "]", "", "", false},
		{"control", "Do it.\n[confirm: a\x07b]", "", "", false},
		{"bidi override", "Do it.\n[confirm: a\u202eb]", "", "", false},
		{"bracket", "Do it.\n[confirm: a] [b]", "", "", false},
		{"marker only", "[confirm: raise replicas]", "", "", false},
		{"capitalised", "Do it.\n[Confirm: raise replicas]", "", "", false},
	} {
		t.Run(tc.name, func(t *testing.T) {
			summary, rest, ok := OfferMarker(tc.text)
			if ok != tc.ok || summary != tc.summary || (ok && rest != tc.rest) || (!ok && rest != tc.text) {
				t.Fatalf("OfferMarker(%q) = %q, %q, %v; want %q, %q, %v", tc.text, summary, rest, ok, tc.summary, tc.rest, tc.ok)
			}
		})
	}
}

// A streamed piece whose last line is or may still become a confirm marker
// is held, with the step lines above it, until the next piece or the flush;
// progress never shows the marker (ProgressText).
func TestHeldStepTailHoldsAMarkerLine(t *testing.T) {
	t.Parallel()
	for in, want := range map[string][2]string{
		"Up.\n[next: a]\n[confirm: ":       {"Up.\n", "[next: a]\n[confirm: "},
		"Up.\n[next: a]\n[conf":            {"Up.\n", "[next: a]\n[conf"},
		"Up.\n[next: a]\n\n  [confirm: do": {"Up.\n", "[next: a]\n\n  [confirm: do"},
		"Up.\n[next: a]\n[confirm: do it]": {"Up.\n", "[next: a]\n[confirm: do it]"},
		"Up.\n[confirm: do it]\n\n":        {"Up.\n", "[confirm: do it]\n\n"},
		"Up.\n[confirm: ":                  {"Up.\n", "[confirm: "},
		"Up.\n[confirm: a] b":              {"Up.\n", "[confirm: a] b"},
		"Up.\n[confirm: a]\n[next: b]":     {"Up.\n", "[confirm: a]\n[next: b]"},
		"Up.\n[CONFIRM: ":                  {"Up.\n[CONFIRM: ", ""},
		"Up.\n[confirm: a]\nMore.":         {"Up.\n[confirm: a]\nMore.", ""},
	} {
		head, tail := HeldStepTail(in)
		if head != want[0] || tail != want[1] {
			t.Errorf("HeldStepTail(%q) = %q, %q; want %q, %q", in, head, tail, want[0], want[1])
		}
	}
}

// Progress never shows a marker at a piece's end, nor the step lines around
// it; a marker line that more prose follows is prose, and stays.
func TestProgressTextNeverShowsAMarker(t *testing.T) {
	t.Parallel()
	for in, want := range map[string]string{
		"Up.\n[confirm: do it]":                   "Up.",
		"Up.\n[next: a]\n[confirm: do it]\n":      "Up.",
		"Up.\n[confirm: do it]\n[next: a]":        "Up.",
		"[next: a]\n[confirm: do it]":             "",
		"[confirm: do it]":                        "",
		"Up.\n[confirm: [x]]":                     "Up.",
		"Up.\n[confirm: do it]\nMore.":            "Up.\n[confirm: do it]\nMore.",
		"Up.\n[next: a]\n[confirm: do it]\nMore.": "Up.\n[next: a]\n[confirm: do it]\nMore.",
		"Up.\n[next: a]":                          "Up.",
		"Up.\n":                                   "Up.\n",
		// A run of markers, repeated or revised, leaves none behind.
		"Up.\n[confirm: a]\n[confirm: b]":            "Up.",
		"Up.\n[confirm: a]\n[next: x]\n[confirm: b]": "Up.",
	} {
		if got := ProgressText(in); got != want {
			t.Errorf("ProgressText(%q) = %q, want %q", in, got, want)
		}
	}
}
