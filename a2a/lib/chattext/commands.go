// Package chattext holds the literal rules the chat gateway applies to text
// a person typed: which messages it acts on as commands, and which link
// labels misname their destination. The gateway acts on them; the chat
// message validator (lib/chatmsg) refuses a button that would trip them, so
// both read one copy.
package chattext

import (
	"strings"
	"unicode"
	"unicode/utf8"
)

// The gateway holds no model, so its affordances are literal: a small set of
// normalized phrases, deterministic by construction. Anything richer belongs
// in the executors.

// Normalize lowercases and strips everything but letters, digits, and single
// spaces, so "What is it doing?!" and "what is it doing" are the same ask.
func Normalize(s string) string {
	var b strings.Builder
	lastSpace := true
	for _, r := range strings.ToLower(strings.TrimSpace(s)) {
		switch {
		case r >= 'a' && r <= 'z', r >= '0' && r <= '9', r == '\'':
			if r != '\'' { // drop apostrophes: "what's" -> "whats"
				b.WriteRune(r)
			}
			lastSpace = false
		case r == ' ' || r == '\t' || r == '\n':
			if !lastSpace {
				b.WriteRune(' ')
			}
			lastSpace = true
		}
	}
	return strings.TrimSpace(b.String())
}

var statusQueries = map[string]bool{
	"what is it doing":   true,
	"whats it doing":     true,
	"what are you doing": true,
	"whats happening":    true,
	"what is happening":  true,
	"whats going on":     true,
	"what is going on":   true,
	"status":             true,
	"progress":           true,
	"any progress":       true,
	"any update":         true,
	"any updates":        true,
	"where are we":       true,
	"hows it going":      true,
	"how is it going":    true,
}

// WideMatchLenCap bounds the wide interrogative match: past this length a
// message is a composed instruction, not a status poke, however it starts.
const WideMatchLenCap = 48

// IsStatusQuery reports whether a mid-task message asks what the task is
// doing rather than telling it something. Deterministic by design - the
// gateway holds no model - so this is a phrase set plus a narrow
// interrogative rule, not understanding. The interrogative rule is the wide
// half and it misfires ("any update to the config should be reverted" is a
// steer), so it applies only when wide is true. The caller sets wide by
// what the executor does with a steer: one that runs follow-ups (the
// bridge's api executor, a session worker) gets the exact phrases only,
// because a stolen steer there is a lost correction and a status-shaped
// steer is a question the agent can answer itself; one that refuses them
// (the bridge's cli executor, which refuses each no-resume) gets the wide
// rule, because a stolen false positive there costs nothing and the
// alternative is an ack followed by a refusal.
func IsStatusQuery(text string, wide bool) bool {
	n := Normalize(text)
	if statusQueries[n] {
		return true
	}
	if !wide || len(n) > WideMatchLenCap {
		return false
	}
	statusish := strings.Contains(n, "doing") || strings.Contains(n, "happening") ||
		strings.Contains(n, "going on") || strings.Contains(n, "update")
	interrogative := strings.HasPrefix(n, "what") || strings.HasPrefix(n, "how") ||
		strings.HasPrefix(n, "any") || strings.HasPrefix(n, "is ") || strings.HasPrefix(n, "are ")
	return statusish && interrogative
}

// DelegateWord opens a delegation (IsDelegate). Exported so a reader that
// has to recognise the bare word, which IsDelegate refuses, matches the
// same spelling.
const DelegateWord = "delegate"

// IsDelegate reports whether the turn asks for a delegated session worker -
// the demo's "Delegate" flow, W4 amendment. Deterministic prefix, no model,
// same shape as IsStatusQuery: the normalized text must START with
// "delegate" as a whole word, and the rest of the ORIGINAL text (which
// keeps its punctuation and casing - it is the task) is returned. A bare
// "delegate" with nothing to do is not a delegation.
func IsDelegate(text string) (string, bool) {
	const word = DelegateWord
	trimmed := strings.TrimSpace(text)
	if len(trimmed) < len(word) || !strings.EqualFold(trimmed[:len(word)], word) {
		return "", false
	}
	rest := trimmed[len(word):]
	if rest == "" {
		return "", false
	}
	// A separator keeps "delegated tasks are neat" out: whitespace or light
	// punctuation right after the word, nothing else.
	switch r, _ := utf8.DecodeRuneInString(rest); {
	case r == ' ', r == '\t', r == '\n', r == ':', r == ',', r == '-', r == '—':
	default:
		return "", false
	}
	rest = strings.TrimSpace(strings.TrimLeft(rest, ":,-— \t\n"))
	if rest == "" {
		return "", false
	}
	return rest, true
}

// slashSessionWord and slashOffWord spell the first of the slash commands
// the gateway resolves itself. Spec-chatops-gateway "Sessions by default": a
// slash command resolves first, names a route rather than a handle, and is a
// debugging/opt-in door for the transition rather than the taught interface.
// slashFeedbackWord is the second (docs/designs/chat-feedback-command.md):
// bare, the gateway answers it with the two reporting links below; with text
// after it, the gateway passes the message through as typed.
const (
	slashSessionWord  = "session"
	slashOffWord      = "off"
	slashFeedbackWord = "feedback"
	// slashSetHomeWord is Hermes's own "/sethome", and the typed "/hermes
	// sethome" its legacy plugin used to unwrap, which the Slack adapter
	// answers itself under mode next (IsSetHomeCommand).
	slashSetHomeWord = "sethome"
	slashHermesWord  = "hermes"
	// slashNewWord and slashResetWord start a fresh conversation
	// (IsNewCommand).
	slashNewWord   = "new"
	slashResetWord = "reset"
	// slashFeedbackSummaryWord is the one argument the gateway answers itself:
	// "/feedback summary" posts the install's identifier-free usage and
	// feedback summary (docs/designs/chat-feedback-command.md, part 7).
	slashFeedbackSummaryWord = "summary"
	// The bare deterministic fast-path slash commands the gateway answers in
	// place without starting an agent turn (a2a/gateway/fastpath.go).
	slashVersionWord   = "version"
	slashModelWord     = "model"
	slashClustersWord  = "clusters"
	slashSchedulesWord = "schedules"
	slashOvernightWord = "overnight"
)

// fastPathSlashWords is the closed list of bare slash commands answered by the
// gateway's deterministic fast-path.
var fastPathSlashWords = []string{
	slashVersionWord,
	slashModelWord,
	slashClustersWord,
	slashSchedulesWord,
	slashOvernightWord,
}

// The two places a report about kube-agents itself goes, as the gateway's
// bare-/feedback notice hands them out. The same two links are pinned in the
// personas by tests/test_feedback_reference.py, and the short link is the
// docs site's redirect to the form (scripts/feedback_form/README.md), never
// a Google Forms URL, so a recreated form needs no release.
const (
	FeedbackTrackerURL = "https://github.com/gke-labs/kube-agents/issues"
	FeedbackFormURL    = "https://kubeagents.dev/feedback"
)

// IsSessionCommand reports whether the turn is "/session": a leading "/"
// (after trimming) followed by the word, then the end of the text or
// whitespace. rest is the ORIGINAL text after the word, trimmed - "" for a
// bare "/session", "off" for the way back, anything else is the first turn.
// Any other slash word is not a command to the gateway and falls through as
// plain text; the chat platforms' own slash commands never reach the gateway.
// Slack also keeps a bare leading slash for itself (an unregistered command
// is refused client-side), so there the form is "@<bot> /session" - the
// mention is stripped before this reads the text.
func IsSessionCommand(text string) (string, bool) {
	return slashWord(text, slashSessionWord)
}

// IsFeedbackCommand reports whether the turn is "/feedback": the same shape
// as IsSessionCommand. rest is "" for a bare "/feedback", which the gateway
// answers itself with FeedbackTrackerURL and FeedbackFormURL; "summary" is
// the usage summary the gateway also answers itself (IsFeedbackSummaryCommand);
// anything else is the report the person wants written up, and the gateway
// hands the text on as typed, prefix included, for the agent to compose and
// confirm.
func IsFeedbackCommand(text string) (string, bool) {
	return slashWord(text, slashFeedbackWord)
}

// IsFeedbackSummaryCommand reports whether the turn is "/feedback summary",
// the one "/feedback <text>" the gateway answers in place rather than handing
// to the agent: the text after the word is exactly "summary", case-insensitively.
func IsFeedbackSummaryCommand(text string) bool {
	rest, ok := IsFeedbackCommand(text)
	return ok && strings.EqualFold(rest, slashFeedbackSummaryWord)
}

// IsSetHomeCommand reports whether the turn asks to set the home channel the
// Hermes way: "/sethome" (bare or with text after it, since Hermes's own took
// none) or "/hermes sethome", case-insensitively. Not part of IsCommand: the
// Slack adapter answers it itself before the text becomes a turn, and every
// other reader of a turn's text treats it as the turn it was.
func IsSetHomeCommand(text string) bool {
	if _, ok := slashWord(text, slashSetHomeWord); ok {
		return true
	}
	rest, ok := slashWord(text, slashHermesWord)
	if !ok {
		return false
	}
	word := rest
	if end := strings.IndexFunc(rest, unicode.IsSpace); end >= 0 {
		word = rest[:end]
	}
	return strings.EqualFold(word, slashSetHomeWord)
}

// slashWord resolves one slash command: a leading "/" (after trimming)
// followed by word, case-insensitively, then the end of the text or
// whitespace. rest is the ORIGINAL text after the word, trimmed.
func slashWord(text, word string) (string, bool) {
	trimmed := strings.TrimSpace(text)
	if len(trimmed) < 1+len(word) || trimmed[0] != '/' {
		return "", false
	}
	body := trimmed[1:]
	got, rest := body, ""
	if end := strings.IndexFunc(body, unicode.IsSpace); end >= 0 {
		got, rest = body[:end], strings.TrimSpace(body[end:])
	}
	if !strings.EqualFold(got, word) {
		return "", false
	}
	return rest, true
}

// IsNewCommand reports whether the turn starts a fresh conversation: a bare
// "/new" or its alias "/reset", or "/hermes new" (or "reset") where the chat
// app registers no slash commands, case-insensitively. With text after it,
// it is an ordinary turn.
func IsNewCommand(text string) bool {
	for _, word := range []string{slashNewWord, slashResetWord} {
		if rest, ok := slashWord(text, word); ok && rest == "" {
			return true
		}
	}
	rest, ok := slashWord(text, slashHermesWord)
	if !ok {
		return false
	}
	fields := strings.Fields(rest)
	return len(fields) == 1 && (strings.EqualFold(fields[0], slashNewWord) || strings.EqualFold(fields[0], slashResetWord))
}

// IsSessionOff reports whether a /session argument is the way back.
// Normalized like IsStop, so "off." and "Off!" are the way back too and
// never a first turn that opens the pod the user meant to leave.
func IsSessionOff(rest string) bool {
	return Normalize(rest) == slashOffWord
}

var stopWords = map[string]bool{
	"stop":   true,
	"cancel": true,
	"abort":  true,
}

// IsStop reports whether the turn is the cancel affordance — the hard
// interrupt, mapped to kind:cancel (gateway design).
func IsStop(text string) bool {
	return stopWords[Normalize(text)]
}

// IsFastPathCommand reports whether text is one of the gateway's bare
// deterministic fast-path slash commands (/version, /model, /clusters,
// /schedules, /overnight), case-insensitively with no trailing arguments.
// With text after the word, it returns ("", false) so the message falls
// through as an ordinary turn.
func IsFastPathCommand(text string) (string, bool) {
	for _, word := range fastPathSlashWords {
		if rest, ok := slashWord(text, word); ok && rest == "" {
			return word, true
		}
	}
	return "", false
}

// IsCommand reports whether the gateway would act on text as a command on
// any route and in any task state: the superset of the gateway matchers, with
// the status ask in its wide form. A chat message's choice must not be one
// (spec-a2a-payloads.md, "Chat messages"), since a click posts its text as
// the clicker's own message.
func IsCommand(text string) bool {
	if IsStop(text) || IsStatusQuery(text, true) {
		return true
	}
	if _, ok := IsSessionCommand(text); ok {
		return true
	}
	if IsNewCommand(text) {
		return true
	}
	if _, ok := IsFastPathCommand(text); ok {
		return true
	}
	// The bare form and "/feedback summary", the two the gateway answers in
	// place: any other "/feedback <text>" is an ordinary turn the agent
	// answers, and a button may well offer one.
	if rest, ok := IsFeedbackCommand(text); ok && (rest == "" || IsFeedbackSummaryCommand(text)) {
		return true
	}
	_, ok := IsDelegate(text)
	return ok
}
