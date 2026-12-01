package gateway

import (
	"encoding/json"
	"fmt"
	"html"
	"regexp"
	"strings"
)

// The "Ask Kage about this message" message action: Teams's counterpart of
// Slack's "ask about this" shortcut (slack_shortcut.go). A member picks it
// from a message's menu, and Teams delivers an invoke that carries the
// picked message whole, so the adapter reads nothing back. The receiver has
// already answered the click with its one-line confirmation
// (teamsinbound); what arrives here becomes a turn that quotes the message
// under the rule every such ask carries (shortcut_ask.go), answered where
// the message is: its thread in a channel, the chat otherwise.
const (
	// teamsActivityInvoke is an invoke activity's type, and
	// teamsInvokeFetchTask the name of the one a message action with
	// fetchTask set delivers.
	teamsActivityInvoke  = "invoke"
	teamsInvokeFetchTask = "composeExtension/fetchTask"
	// teamsShortcutCommandID is the action's id in the app manifest's
	// composeExtensions entry, and teamsShortcutContext the context a click
	// on a message carries.
	teamsShortcutCommandID = "askAboutMessage"
	teamsShortcutContext   = "message"
	// teamsConversationChannel is a team channel's conversation type: the
	// one kind of conversation with threads.
	teamsConversationChannel = "channel"
	// teamsThreadSuffix is how Bot Framework writes a channel thread onto
	// its channel's id.
	teamsThreadSuffix = ";messageid="

	// teamsShortcutCredit names the clicker in the conversation as the
	// shortcut's task starts, so the others there see who asked: the
	// click itself shows them nothing.
	teamsShortcutCredit = "%s asked me to look at this" // #nosec G101 -- a message format, not a credential
	// teamsShortcutSomeone stands in for a clicker Teams did not name.
	teamsShortcutSomeone = "Someone"

	// teamsContentHTML is a message body's content type when it is markup.
	teamsContentHTML = "html"
	// The keys of an Adaptive Card the quote reads: a TextBlock's text, and
	// a FactSet's facts, each a title and a value.
	teamsCardTypeKey  = "type"
	teamsCardTextKey  = "text"
	teamsCardFactsKey = "facts"
	teamsCardTitleKey = "title"
	teamsCardValueKey = "value"
	// teamsShortcutFact is one fact of a FactSet.
	teamsShortcutFact = "%s: %s"
	// teamsCardDepthMax bounds the walk into a card's nesting.
	teamsCardDepthMax = 32
)

// The markup a Teams message body is read through: the tags that end a
// line, every other tag, and runs of blank lines.
var (
	teamsHTMLLineEnd = regexp.MustCompile(`(?i)<br\s*/?>|</p>|</div>|</li>|</h[1-6]>|</tr>`)
	teamsHTMLTag     = regexp.MustCompile(`<[^>]*>`)
	teamsBlankLines  = regexp.MustCompile(`\n{3,}`)
)

// teamsCardContainerKeys are the keys an Adaptive Card keeps its parts
// under, by container: the card's body, a Container's or a Column's items,
// a ColumnSet's columns, a Table's rows and a row's cells. A card's actions
// are buttons, not content, and are not read.
var teamsCardContainerKeys = []string{"body", "items", "columns", "rows", "cells"}

// teamsShortcutValue is the part of the invoke's value the adapter reads.
type teamsShortcutValue struct {
	CommandID      string               `json:"commandId"`
	CommandContext string               `json:"commandContext"`
	MessagePayload teamsShortcutMessage `json:"messagePayload"`
}

// teamsShortcutMessage is the message the action was used on.
type teamsShortcutMessage struct {
	ID string `json:"id"`
	// ReplyToID is the thread's first message when the picked one is a
	// reply in a channel thread; empty for the first message itself and
	// outside a channel.
	ReplyToID string `json:"replyToId"`
	From      struct {
		User *struct {
			DisplayName string `json:"displayName"`
		} `json:"user"`
		Application *struct {
			DisplayName string `json:"displayName"`
		} `json:"application"`
	} `json:"from"`
	Body struct {
		ContentType string `json:"contentType"`
		Content     string `json:"content"`
	} `json:"body"`
	Attachments []struct {
		ContentType string `json:"contentType"`
		Name        string `json:"name"`
		// Content is a card's JSON as a string, or absent for a file.
		Content json.RawMessage `json:"content"`
	} `json:"attachments"`
}

// teamsPendingShortcut is a shortcut's turn waiting for the gateway's word
// on its sender: where it runs and who clicked.
type teamsPendingShortcut struct {
	conversation string
	clicker      string
	group        bool
}

// classifyShortcut turns a message action's invoke into a turn, or names
// why it is not one. The checks every activity passes (conversation, service
// URL, tenant, sender) are classify's and ran before this.
func (a *TeamsAdapter) classifyShortcut(act *teamsActivity, conversation, kind string) (InboundMessage, string) {
	if act.Name != teamsInvokeFetchTask {
		return InboundMessage{}, "an invoke this adapter does not serve (" + act.Name + ")"
	}
	var v teamsShortcutValue
	if err := json.Unmarshal(act.Value, &v); err != nil {
		return InboundMessage{}, "unreadable message action value"
	}
	if v.CommandID != teamsShortcutCommandID {
		// Another app's action cannot reach this bot; an old or renamed
		// entry in this app's manifest can.
		return InboundMessage{}, "unknown message action (" + v.CommandID + ")"
	}
	m := v.MessagePayload
	if v.CommandContext != teamsShortcutContext || strings.TrimSpace(m.ID) == "" {
		return InboundMessage{}, "message action names no message"
	}
	if strings.EqualFold(act.Conversation.ConversationType, teamsConversationChannel) && !teamsHasThreadToken(conversation) {
		// A click in a channel names the channel alone; the thread is the
		// picked message's, or the message itself when it started one.
		root := strings.TrimSpace(m.ReplyToID)
		if root == "" {
			root = strings.TrimSpace(m.ID)
		}
		conversation += teamsThreadSuffix + root
	}
	author, dup := a.admit(act, conversation)
	if dup {
		return InboundMessage{}, "duplicate delivery of " + act.ID
	}
	msg := InboundMessage{
		Conversation: teamsConversationID(conversation),
		Kind:         kind,
		AuthorID:     author,
		MessageID:    m.ID,
		// The text is Slack's shortcut's, word for word, for a conversation
		// Slack does not name: the click names none either, and the agent
		// then reads one frame for the same ask on both.
		Text: fmt.Sprintf(slackShortcutAsk, slackShortcutHere,
			shortcutAskQuoted(teamsShortcutPoster(m), teamsShortcutQuoted(m))),
		Shortcut: true,
	}
	clicker := shortcutAskName(act.From.Name)
	if clicker == "" {
		clicker = teamsShortcutSomeone
	}
	a.mu.Lock()
	ux := a.uxLocked()
	if _, waiting := ux.shortcuts[m.ID]; waiting {
		// The message is already an ask waiting on the gateway's word on
		// its sender: the entry is keyed by the message, so a second would
		// take the first's place and its verdict.
		a.mu.Unlock()
		return InboundMessage{}, "message already waiting as an ask"
	}
	ux.shortcuts[m.ID] = teamsPendingShortcut{conversation: msg.Conversation, clicker: clicker, group: kind != sessionKindDM}
	a.mu.Unlock()
	return msg, ""
}

// shortcutVerifiedLocked takes the gateway's word on a shortcut's sender: a
// verified one in a conversation others read leaves its credit line waiting
// for the task's start. It reports whether messageID was a shortcut's.
// Caller holds a.mu.
func (a *TeamsAdapter) shortcutVerifiedLocked(conversation, messageID string, verified bool) bool {
	ux := a.uxLocked()
	p, ok := ux.shortcuts[messageID]
	if !ok {
		// Any other turn there clears a line still waiting, so it never
		// names someone over a reply that is not to their ask.
		a.uncreditLocked(conversation)
		return false
	}
	delete(ux.shortcuts, messageID)
	if verified && p.group {
		remember(&ux.creditsOrder, p.conversation, func(k string) { delete(ux.credits, k) })
		ux.credits[p.conversation] = fmt.Sprintf(teamsShortcutCredit, p.clicker)
	}
	return true
}

// uncreditLocked forgets conversation's waiting credit line. Caller holds
// a.mu.
func (a *TeamsAdapter) uncreditLocked(conversation string) {
	ux := a.uxLocked()
	if _, ok := ux.credits[conversation]; !ok {
		return
	}
	delete(ux.credits, conversation)
	forget(&ux.creditsOrder, conversation)
}

// takeCreditLocked answers conversation's waiting credit line and forgets
// it. Caller holds a.mu.
func (a *TeamsAdapter) takeCreditLocked(conversation string) string {
	line := a.uxLocked().credits[conversation]
	a.uncreditLocked(conversation)
	return line
}

// creditShortcut posts a shortcut's credit line in its conversation as the
// task starts (TaskStarted), off the inbox worker.
func (a *TeamsAdapter) creditShortcut(conversation, line string) {
	if _, err := a.Post(conversation, line); err != nil {
		a.log.Warn("teams: posting a shortcut's credit line failed", "err", err)
	}
}

// teamsShortcutPoster is who posted the picked message, as Teams names
// them: a person, an app, or an app with no name.
func teamsShortcutPoster(m teamsShortcutMessage) string {
	if m.From.User != nil && strings.TrimSpace(m.From.User.DisplayName) != "" {
		return m.From.User.DisplayName
	}
	if m.From.Application != nil && strings.TrimSpace(m.From.Application.DisplayName) != "" {
		return m.From.Application.DisplayName
	}
	return shortcutAskSomeApp
}

// teamsShortcutQuoted is the picked message's content as text: its body
// with the markup read away, the words of each card it carries, and the
// names of its files, clipped to shortcutAskQuoteMax code points.
func teamsShortcutQuoted(m teamsShortcutMessage) string {
	var parts []string
	add := func(s string) {
		if s = strings.TrimSpace(s); s != "" {
			parts = append(parts, s)
		}
	}
	if strings.EqualFold(m.Body.ContentType, teamsContentHTML) {
		add(teamsHTMLText(m.Body.Content))
	} else {
		add(m.Body.Content)
	}
	for _, at := range m.Attachments {
		if at.ContentType == teamsCardContentType {
			add(strings.Join(teamsCardWords(at.Content), "\n"))
			continue
		}
		if name := strings.TrimSpace(at.Name); name != "" {
			add(fmt.Sprintf(shortcutAskAttached, name))
		}
	}
	return shortcutAskClip(strings.Join(parts, "\n"), shortcutAskQuoteMax)
}

// teamsHTMLText reads a Teams message body's markup as text: a line per
// paragraph, tags dropped, entities decoded. A card or a file shows in the
// body as an empty attachment tag, which leaves nothing.
func teamsHTMLText(content string) string {
	text := teamsHTMLLineEnd.ReplaceAllString(content, "\n")
	text = html.UnescapeString(teamsHTMLTag.ReplaceAllString(text, ""))
	return strings.TrimSpace(teamsBlankLines.ReplaceAllString(text, "\n\n"))
}

// teamsCardWords is an Adaptive Card's words in reading order: each
// TextBlock's text and each FactSet's facts. raw is the card as Teams
// hands it over, a JSON string holding the card's JSON, or the card itself.
func teamsCardWords(raw json.RawMessage) []string {
	var inner string
	if json.Unmarshal(raw, &inner) == nil {
		raw = json.RawMessage(inner)
	}
	var card any
	if json.Unmarshal(raw, &card) != nil {
		return nil
	}
	var words []string
	var walk func(node any, depth int)
	walk = func(node any, depth int) {
		if depth > teamsCardDepthMax {
			return
		}
		switch n := node.(type) {
		case []any:
			for _, child := range n {
				walk(child, depth+1)
			}
		case map[string]any:
			if n[teamsCardTypeKey] == teamsCardTextBlock {
				if text, ok := n[teamsCardTextKey].(string); ok && strings.TrimSpace(text) != "" {
					words = append(words, strings.TrimSpace(text))
				}
				return
			}
			if facts, ok := n[teamsCardFactsKey].([]any); ok {
				for _, f := range facts {
					fact, _ := f.(map[string]any)
					title, _ := fact[teamsCardTitleKey].(string)
					value, _ := fact[teamsCardValueKey].(string)
					if title != "" || value != "" {
						words = append(words, fmt.Sprintf(teamsShortcutFact, title, value))
					}
				}
				return
			}
			for _, key := range teamsCardContainerKeys {
				if child, ok := n[key].([]any); ok {
					walk(child, depth+1)
				}
			}
		}
	}
	walk(card, 0)
	return words
}
