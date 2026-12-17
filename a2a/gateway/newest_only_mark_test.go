package gateway

import (
	"bytes"
	"encoding/base64"
	"encoding/json"
	"os"
	"path/filepath"
	"reflect"
	"strconv"
	"strings"
	"testing"

	"github.com/gke-labs/kube-agents/a2a/lib/chatmsg"
)

// sharedChoiceMessages is each message of the shared chat cases that the
// renderers lay out and that has a choice, by case and index: the messages
// whose render the golden tests hold to the stored files.
func sharedChoiceMessages(t *testing.T) map[string]chatmsg.Message {
	t.Helper()
	paths, err := filepath.Glob(filepath.Join(chatCasesDir, "*.json"))
	if err != nil {
		t.Fatal(err)
	}
	out := map[string]chatmsg.Message{}
	for _, path := range paths {
		raw, err := os.ReadFile(path)
		if err != nil {
			t.Fatal(err)
		}
		var c goldenCase
		if err := json.Unmarshal(raw, &c); err != nil {
			t.Fatal(err)
		}
		for i, expected := range c.Expected {
			if expected == nil {
				continue
			}
			m, err := chatmsg.Parse(expected.Chat)
			if err != nil {
				t.Fatalf("%s expected[%d]: %v", path, i, err)
			}
			if expected.Carrier == chatmsg.Terminal || m.MarkOnly() || len(m.Choices) == 0 {
				continue
			}
			if !expected.Carrier.ReadsPlan() {
				m.Plan = nil
			}
			out[strings.TrimSuffix(filepath.Base(path), ".json")+"#"+strconv.Itoa(i)] = m
		}
	}
	if len(out) == 0 {
		t.Fatalf("no shared case under %s has a choice: a test over nothing checks nothing", chatCasesDir)
	}
	return out
}

// withNewestOnly is m with the mark on each choice.
func withNewestOnly(m chatmsg.Message) chatmsg.Message {
	marked := m
	marked.Choices = make([]chatmsg.Choice, len(m.Choices))
	for i, c := range m.Choices {
		c.NewestOnly = true
		marked.Choices[i] = c
	}
	return marked
}

// plainJSON encodes v as the golden tests do, with no HTML escape.
func plainJSON(t *testing.T, v any) string {
	t.Helper()
	var buf bytes.Buffer
	enc := json.NewEncoder(&buf)
	enc.SetEscapeHTML(false)
	if err := enc.Encode(v); err != nil {
		t.Fatal(err)
	}
	return buf.String()
}

// On Slack, a marked message carries the mark on each choice button, at the
// end of the button's action id, and on no link button. The same message
// with no mark renders with no mark, and the two renders differ in the mark
// alone: the marked bytes with the mark taken out are the bytes of the
// render with no mark, which the golden test holds to the stored files. The
// rewrite of an answered question still takes each marked choice button
// off. Catches: a mark that is missing on a button; a render of a message
// with no mark that changes; a mark that changes one more byte of the
// render; an action id that the answered rewrite no longer reads as a
// choice.
func TestSlackDrawsTheNewestOnlyMarkOnEachChoiceButton(t *testing.T) {
	for name, m := range sharedChoiceMessages(t) {
		t.Run(name, func(t *testing.T) {
			plain, err := renderSlackChat(&m, slackGoldenText)
			if err != nil {
				t.Fatal(err)
			}
			withMark := withNewestOnly(m)
			marked, err := renderSlackChat(&withMark, slackGoldenText)
			if err != nil {
				t.Fatal(err)
			}
			plainBytes, markedBytes := plainJSON(t, plain), plainJSON(t, marked)
			if strings.Contains(plainBytes, slackChatNewestOnlySuffix+`"`) {
				t.Fatalf("a message with no mark drew the mark: %s", plainBytes)
			}
			if got, want := strings.Count(markedBytes, slackChatNewestOnlySuffix+`"`), len(m.Choices); got != want {
				t.Fatalf("%d marked buttons, want one for each of the %d choices: %s", got, want, markedBytes)
			}
			for i := range m.Choices {
				id := `"action_id":"` + slackChoiceActionPrefix + strconv.Itoa(i) + slackChatNewestOnlySuffix + `"`
				if !strings.Contains(markedBytes, id) {
					t.Errorf("choice %d has no marked action id %s: %s", i, id, markedBytes)
				}
			}
			if strings.Contains(markedBytes, slackChatLinkAction+"."+"0"+slackChatNewestOnlySuffix) {
				t.Errorf("a link button carries the mark: %s", markedBytes)
			}
			if stripped := strings.ReplaceAll(markedBytes, slackChatNewestOnlySuffix+`"`, `"`); stripped != plainBytes {
				t.Fatalf("the marked render differs from the render with no mark in more than the mark:\n%s\n%s", stripped, plainBytes)
			}

			// The blocks as Slack hands them back, for the answered rewrite.
			var blocks []map[string]any
			if err := json.Unmarshal([]byte(plainJSON(t, append(marked.Blocks, attachmentBlocks(marked)...))), &blocks); err != nil {
				t.Fatal(err)
			}
			rest, dropped := slackWithoutChoices(blocks, nil)
			if !dropped || strings.Contains(plainJSON(t, rest), slackChoiceActionPrefix) {
				t.Fatalf("the answered rewrite left a marked choice button: dropped=%v %s", dropped, plainJSON(t, rest))
			}
		})
	}
}

// attachmentBlocks is the blocks inside a layout's side bar.
func attachmentBlocks(layout slackChatLayout) []map[string]any {
	var out []map[string]any
	for _, a := range layout.Attachments {
		inner, _ := a["blocks"].([]map[string]any)
		out = append(out, inner...)
	}
	return out
}

// On Google Chat, a marked message carries the mark on each choice button,
// as one more parameter of the button's action, and on no link button. The
// same message with no mark renders with no such parameter, and the two
// renders differ in the mark alone: the text is the same, and the marked
// buttons with the parameter taken out are the buttons of the render with no
// mark, which the golden test holds to the stored files. Catches: a mark
// that is missing on a button; a render of a message with no mark that
// changes; a mark that changes one more byte of the render.
func TestGchatDrawsTheNewestOnlyMarkOnEachChoiceButton(t *testing.T) {
	param := `,{"key":"` + gchatChatParamNewestOnly + `","value":"` + gchatChatParamNewestOnlyValue + `"}`
	for name, m := range sharedChoiceMessages(t) {
		t.Run(name, func(t *testing.T) {
			plain, err := renderGchatChat(&m)
			if err != nil {
				t.Fatal(err)
			}
			withMark := withNewestOnly(m)
			marked, err := renderGchatChat(&withMark)
			if err != nil {
				t.Fatal(err)
			}
			if marked.Text != plain.Text {
				t.Fatalf("the mark changed the text:\n%s\n%s", marked.Text, plain.Text)
			}
			plainBytes, markedBytes := plainJSON(t, plain.Widgets), plainJSON(t, marked.Widgets)
			if strings.Contains(plainBytes, `"`+gchatChatParamNewestOnly+`"`) {
				t.Fatalf("a message with no mark drew the mark: %s", plainBytes)
			}
			if got, want := strings.Count(markedBytes, param), len(m.Choices); got != want {
				t.Fatalf("%d marked buttons, want one for each of the %d choices: %s", got, want, markedBytes)
			}
			if stripped := strings.ReplaceAll(markedBytes, param, ""); stripped != plainBytes {
				t.Fatalf("the marked render differs from the render with no mark in more than the mark:\n%s\n%s", stripped, plainBytes)
			}
			// Each button with the choice function has the parameter, and no
			// other button has it.
			var widgets []struct {
				ButtonList struct {
					Buttons []gchatButton `json:"buttons"`
				} `json:"buttonList"`
			}
			if err := json.Unmarshal([]byte(markedBytes), &widgets); err != nil {
				t.Fatal(err)
			}
			for _, w := range widgets {
				for _, b := range w.ButtonList.Buttons {
					has := buttonParameters(b)[gchatChatParamNewestOnly] == gchatChatParamNewestOnlyValue
					if isChoice := classifyGchatButton(b) == gchatButtonChoice; has != isChoice {
						t.Errorf("button %q: mark=%v, a choice=%v", b.Text, has, isChoice)
					}
				}
			}
		})
	}
}

// On Google Chat, a redraw of a message from the event's copy of it (the
// base of a rewrite when the adapter has no record of the message, as after
// a restart: gchatEventLayout) keeps the mark on each choice button: the
// buttons that Chat hands back, decoded and encoded again, are the buttons
// that the renderer drew, byte for byte. Catches: a re-encode that keeps
// only the parameters that it knows, which takes the mark off a card that a
// rating tap or a board edit redraws.
func TestGchatRedrawFromTheEventCopyKeepsTheNewestOnlyMark(t *testing.T) {
	for name, m := range sharedChoiceMessages(t) {
		t.Run(name, func(t *testing.T) {
			withMark := withNewestOnly(m)
			drawn, err := renderGchatChat(&withMark)
			if err != nil {
				t.Fatal(err)
			}
			var copied gchatMessage
			if err := json.Unmarshal([]byte(plainJSON(t, map[string]any{"text": drawn.Text, "accessoryWidgets": drawn.Widgets})), &copied); err != nil {
				t.Fatal(err)
			}
			redrawn := gchatEventLayout(copied)
			if got, want := plainJSON(t, redrawn.Widgets), plainJSON(t, drawn.Widgets); got != want {
				t.Fatalf("the buttons redrawn from the event copy differ from the buttons as drawn:\n%s\n%s", got, want)
			}
			param := `{"key":"` + gchatChatParamNewestOnly + `","value":"` + gchatChatParamNewestOnlyValue + `"}`
			if got, want := strings.Count(plainJSON(t, redrawn.Widgets), param), len(m.Choices); got != want {
				t.Fatalf("%d marked buttons after the redraw, want one for each of the %d choices", got, want)
			}
		})
	}
}

// A Slack click reads the mark from the end of the clicked button's action
// id and gives it to the gateway on the turn. A click on a button with no
// mark is the turn of before the mark existed, field for field. The mark is
// not read on a gateway-owned press. Catches: a click reader that drops the
// mark; one that reads a mark on each choice; a mark that changes one more
// field of the turn.
func TestSlackClickReadsTheNewestOnlyMark(t *testing.T) {
	a, _ := newUXSlackAdapter(&fakeSlackAPI{})
	const conv = "slack:C1/40.0"
	plain, ok := a.interactive(clickPayload(t, "U1", "T1", "C1", "40.0", "kage.choice.1", "Option B", "apply Option B", "60.1"))
	if !ok {
		t.Fatal("a click with no mark must be a turn")
	}
	want := InboundMessage{Conversation: conv, Kind: "group", AuthorID: "U1", MessageID: "60.1", Text: "apply Option B", Click: true, Clicked: "50.0"}
	if !reflect.DeepEqual(plain, want) {
		t.Fatalf("the turn of a click with no mark = %+v, want %+v", plain, want)
	}

	b, _ := newUXSlackAdapter(&fakeSlackAPI{})
	marked, ok := b.interactive(clickPayload(t, "U1", "T1", "C1", "40.0", "kage.choice.1"+slackChatNewestOnlySuffix, "Option B", "apply Option B", "60.1"))
	if !ok {
		t.Fatal("a click on a marked choice must be a turn")
	}
	want.NewestOnly = true
	if !reflect.DeepEqual(marked, want) {
		t.Fatalf("the turn of a click on a marked choice = %+v, want %+v", marked, want)
	}

	c, _ := newUXSlackAdapter(&fakeSlackAPI{})
	press, ok := c.interactive(clickPayload(t, "U1", "T1", "C1", "40.0", "kage.gchoice.0"+slackChatNewestOnlySuffix, "Start fresh", "Start fresh", "60.1"))
	if !ok || press.GatewayPressOn == "" || press.NewestOnly {
		t.Fatalf("a gateway-owned press with the suffix = %+v ok=%v, want a gateway-owned press with no mark", press, ok)
	}
}

// gchatWireClick decodes the click fixture name after edit changed its wire
// form.
func gchatWireClick(t *testing.T, name string, edit func(wire map[string]any)) *gchatEvent {
	t.Helper()
	raw, err := os.ReadFile(filepath.Join("testdata", "gchat", name))
	if err != nil {
		t.Fatal(err)
	}
	var wire map[string]any
	if err := json.Unmarshal(raw, &wire); err != nil {
		t.Fatal(err)
	}
	edit(wire)
	changed, err := json.Marshal(wire)
	if err != nil {
		t.Fatal(err)
	}
	ev, err := decodeGchatEvent(base64.StdEncoding.EncodeToString(changed))
	if err != nil {
		t.Fatal(err)
	}
	return ev
}

// A Google Chat click reads the mark from the parameters of the clicked
// button and gives it to the gateway on the turn, in each wire layout: the
// add-on layout (the parameters of commonEventObject), the legacy layout
// with its common part, and the legacy layout with the action's parameter
// list alone. In each layout the click with no mark is the same turn with no
// mark, field for field, and another value of the parameter is no mark.
// Catches: a layout whose decoder drops a third parameter; a click reader
// that drops the mark; a mark that changes one more field of the turn.
func TestGchatClickReadsTheNewestOnlyMarkInEachWireLayout(t *testing.T) {
	inMap := func(part string, value any) func(map[string]any) {
		return func(wire map[string]any) {
			params := wire[part].(map[string]any)["parameters"].(map[string]any)
			if value != nil {
				params[gchatChatParamNewestOnly] = value
			}
		}
	}
	inList := func(value any) func(map[string]any) {
		return func(wire map[string]any) {
			delete(wire, "common")
			action := wire["action"].(map[string]any)
			if value != nil {
				action["parameters"] = append(action["parameters"].([]any), map[string]any{"key": gchatChatParamNewestOnly, "value": value})
			}
		}
	}
	for name, tc := range map[string]struct {
		fixture string
		edit    func(value any) func(map[string]any)
	}{
		"the add-on layout": {fixture: "addon-dm-button-click.json",
			edit: func(v any) func(map[string]any) { return inMap("commonEventObject", v) }},
		"the legacy layout, common": {fixture: "legacy-dm-button-click.json",
			edit: func(v any) func(map[string]any) { return inMap("common", v) }},
		"the legacy layout, the action's list alone": {fixture: "legacy-dm-button-click.json", edit: inList},
	} {
		t.Run(name, func(t *testing.T) {
			turn := func(value any) InboundMessage {
				t.Helper()
				a := newTestGchatAdapterWithRelay(t, newFakeChatRelay(t))
				msg, reason := a.classify(gchatWireClick(t, tc.fixture, tc.edit(value)))
				if reason != "" {
					t.Fatalf("the click was dropped: %s", reason)
				}
				return msg
			}
			plain := turn(nil)
			if plain.NewestOnly || !plain.Click || plain.Clicked == "" || plain.Text == "" {
				t.Fatalf("the turn of a click with no mark = %+v, want a click with no mark", plain)
			}
			marked := turn(gchatChatParamNewestOnlyValue)
			if !marked.NewestOnly {
				t.Fatalf("the turn of a click on a marked button = %+v, want the mark", marked)
			}
			marked.NewestOnly = false
			if !reflect.DeepEqual(marked, plain) {
				t.Fatalf("the mark changed the turn in more than the mark:\n%+v\n%+v", marked, plain)
			}
			if other := turn("0"); other.NewestOnly {
				t.Fatalf("another value of the parameter was read as the mark: %+v", other)
			}
		})
	}
}
