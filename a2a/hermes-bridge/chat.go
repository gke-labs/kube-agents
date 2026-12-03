package hermesbridge

import (
	"os"
	"strings"
	"unicode"

	"github.com/gke-labs/kube-agents/a2a/lib"
	"github.com/gke-labs/kube-agents/a2a/lib/askkind"
	"github.com/gke-labs/kube-agents/a2a/lib/chatanswer"
	"github.com/gke-labs/kube-agents/a2a/lib/chatmsg"
)

// The bridge's chat messages (docs/designs/spec-a2a-payloads.md, "Chat
// messages"): under spec.mode next the gateway renders a kube-agents.chat/v1
// object and composes nothing, so the bridge states the structure of its own
// turn:
//
//   - the answer on the result, laid out by a2a/lib/chatanswer (the port of
//     the today presenter, agents/platform/scripts/slack_presenter.py, which
//     the worker adapter shares): its first sentence as the headline, the
//     rest as the detail or under "why", an answer's options as choices and
//     its declared next step as its one choice;
//   - mark.ask, the kind of ask the prompt is, chosen by keyword
//     (arrival_reaction, a2a/lib/askkind, which the gateway also draws on
//     arrival), on each heartbeat while the turn runs;
//   - when the turn filed kanban cards, the terminal's mark-only message
//     holding that ask, so it stays marked until the cards' notifies settle
//     it. The same kind rides the conversation route (route.go) for those
//     notifies to keep. A direct answer's terminal carries no mark, which
//     takes the ask off.
//
// The card work itself (plan rows, questions, reports) is the kanban
// notifier's, in the Hermes gateway process, where the board is. The shared
// cases (tests/conformance/chat/) are checked against the bridge here.
const (
	// kanbanCreateTool is the Hermes tool that files a card; a turn that
	// called it successfully keeps its ask marked on the terminal.
	kanbanCreateTool = "kanban_create"
	// slackUXEnv is the agent's KAGE_SLACK_UX, which the bridge inherits
	// with the rest of the agent environment: unset is on, and once set only
	// slackUXOnValues keep it on (slack_presenter.FLAG_ON_VALUES).
	slackUXEnv = "KAGE_SLACK_UX"
)

// The ask kinds, mark.ask tokens (askkind, which the gateway shares to draw
// the kind on arrival).
const (
	askQuestion = askkind.Question
	askFleet    = askkind.Fleet
)

// slackUXOnValues are the KAGE_SLACK_UX values that keep it on.
var slackUXOnValues = map[string]bool{"1": true, "true": true, "yes": true, "on": true}

// slackUXOn reads KAGE_SLACK_UX as slack_presenter.enabled does.
func slackUXOn() bool {
	value, set := os.LookupEnv(slackUXEnv)
	return !set || slackUXOnValues[strings.ToLower(pyStrip(value))]
}

// pySpaceChars is Python's \s on str, which RE2's \s ([\t\n\f\r ]) is not:
// the ASCII ones with \v, the separators U+001C-U+001F, U+0085, and every
// Unicode space separator (\p{Z}). pySpace is it as a class (incident.go
// reads with it).
const (
	pySpaceChars = `\t\n\v\f\r \x{1c}-\x{1f}\x{85}\p{Z}`
	pySpace      = `[` + pySpaceChars + `]`
)

// isPySpace is Python's str.isspace: unicode.IsSpace and the separators
// U+001C-U+001F, which Go does not count.
func isPySpace(r rune) bool { return unicode.IsSpace(r) || (r >= '\x1c' && r <= '\x1f') }

// pyStrip is Python's str.strip(): isPySpace trimmed from both ends.
func pyStrip(s string) string { return strings.TrimFunc(s, isPySpace) }

// askKind is the mark.ask token for an ask, from its words alone.
func askKind(text string) string { return askkind.Kind(text) }

// resultChatPart is the answer's chat message as the result's last-chunk
// DataPart, validated; false when there is none or it breaks a rule, and the
// answer posts as text (chatanswer.ResultPart).
func resultChatPart(answer string) (lib.Part, bool) { return chatanswer.ResultPart(answer) }

// progressParts is a heartbeat's part list: the line, and beside it a chat
// message holding only the ask's mark, which keeps the ask's reaction on
// while the turn runs.
func progressParts(line, ask string) []lib.Part {
	parts, err := chatmsg.Parts(chatmsg.Progress, line, chatmsg.Message{Mark: &chatmsg.Mark{Ask: ask}})
	if err != nil {
		return []lib.Part{{Kind: "text", Text: line}}
	}
	return parts
}
