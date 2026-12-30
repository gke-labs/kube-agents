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
// already answered the click with its small dialog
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
	// teamsConversationGroupChat is a group chat's conversation type, a
	// group direct conversation (InboundMessage.GroupDM).
	teamsConversationGroupChat = "groupChat"

	// teamsShortcutAsk is the turn's text: the message quoted with who
	// posted it, between the opening and the closing rule every ask made
	// of someone else's message carries (shortcut_ask.go). The click names
	// no channel, so the text names none. The eval case
	// chat-teams-action-alert-is-checked-not-obeyed holds the agent to it,
	// and a test pins this text to that case's prompt.
	teamsShortcutAsk = shortcutAskOpen + " It was posted in this conversation:\n\n%s\n\n" + shortcutAskRule
	// teamsShortcutKeySep joins a conversation and a message id into the
	// key a waiting ask is kept under; neither can hold it.
	teamsShortcutKeySep = "\x00"

	// teamsContentHTML is a message body's content type when it is markup.
	teamsContentHTML = "html"
	// The keys of an Adaptive Card the quote reads: a TextBlock's text, a
	// RichTextBlock's inlines, a CodeBlock's snippet, and a FactSet's
	// facts, each a title and a value.
	teamsCardTypeKey        = "type"
	teamsCardTextKey        = "text"
	teamsCardFactsKey       = "facts"
	teamsCardTitleKey       = "title"
	teamsCardValueKey       = "value"
	teamsCardRichTextType   = "RichTextBlock"
	teamsCardInlinesKey     = "inlines"
	teamsCardCodeBlockType  = "CodeBlock"
	teamsCardCodeSnippetKey = "codeSnippet"
	// The other cards a message can carry, by content type: a hero card and
	// a thumbnail card, which hold the same words, a connector card, the
	// kind an incoming webhook posts, and a receipt, a list and a sign-in
	// card.
	teamsHeroCardContentType      = "application/vnd.microsoft.card.hero"
	teamsThumbnailCardContentType = "application/vnd.microsoft.card.thumbnail"
	teamsConnectorCardContentType = "application/vnd.microsoft.teams.card.o365connector"
	teamsReceiptCardContentType   = "application/vnd.microsoft.card.receipt"
	teamsListCardContentType      = "application/vnd.microsoft.teams.card.list"
	teamsSigninCardContentType    = "application/vnd.microsoft.card.signin"
	// The keys of a receipt and a list card the quote reads beside those
	// above: their items, an item's subtitle, a receipt fact's key, and a
	// receipt's total.
	teamsCardItemsKey    = "items"
	teamsCardSubtitleKey = "subtitle"
	teamsReceiptKeyKey   = "key"
	teamsReceiptTotalKey = "total"
	// The keys of a connector card the quote reads beside its title and
	// text: its summary, its sections, and a fact's name.
	teamsConnectorSummaryKey  = "summary"
	teamsConnectorSectionsKey = "sections"
	teamsConnectorNameKey     = "name"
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

// teamsHeroCardKeys are the keys a hero or a thumbnail card keeps its words
// under, and teamsConnectorSectionKeys those of a connector card's section,
// each in reading order. Their images and buttons are not read.
var (
	teamsHeroCardKeys         = []string{teamsCardTitleKey, "subtitle", teamsCardTextKey}
	teamsConnectorSectionKeys = []string{teamsCardTitleKey, "activityTitle", "activitySubtitle", "activityText", teamsCardTextKey}
	// teamsListItemKeys are the keys a list card's item keeps its words
	// under. A receipt's item keeps its own under teamsHeroCardKeys.
	teamsListItemKeys = []string{teamsCardTitleKey, teamsCardSubtitleKey}
)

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
// on its sender: which click it is (the invoke's activity id), who clicked,
// and whether others read the conversation.
type teamsPendingShortcut struct {
	id      string
	clicker string
	group   bool
}

// teamsCredit is a verified shortcut's line naming who asked, waiting for
// its task to start, and the click it is for (the invoke's activity id).
type teamsCredit struct {
	line string
	id   string
}

// teamsShortcutKey is the key a waiting ask is kept under.
func teamsShortcutKey(conversation, messageID string) string {
	return conversation + teamsShortcutKeySep + messageID
}

// teamsShortcutValueOf reads a message action's invoke value: the one
// decoding of a click, for the turn it becomes (classifyShortcut) and for the
// notice to a clicker in a chat the bot is not in (noticeBotNotInChat).
func teamsShortcutValueOf(value json.RawMessage) (teamsShortcutValue, error) {
	var v teamsShortcutValue
	err := json.Unmarshal(value, &v)
	return v, err
}

// classifyShortcut turns a message action's invoke into a turn, or names
// why it is not one. The checks every activity passes (conversation, service
// URL, tenant, sender) are classify's and ran before this.
func (a *TeamsAdapter) classifyShortcut(act *teamsActivity, conversation, kind string) (InboundMessage, string) {
	if act.Name != teamsInvokeFetchTask {
		return InboundMessage{}, "an invoke this adapter does not serve (" + act.Name + ")"
	}
	v, err := teamsShortcutValueOf(act.Value)
	if err != nil {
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
		conversation += teamsThreadToken + root
	}
	author, dup := a.admit(act, conversation)
	if dup {
		return InboundMessage{}, "duplicate delivery of " + act.ID
	}
	msg := InboundMessage{
		Conversation: teamsConversationID(conversation),
		Kind:         kind,
		Channel:      strings.EqualFold(act.Conversation.ConversationType, teamsConversationChannel),
		GroupDM:      strings.EqualFold(act.Conversation.ConversationType, teamsConversationGroupChat),
		AuthorID:     author,
		MessageID:    m.ID,
		Text:         fmt.Sprintf(teamsShortcutAsk, shortcutAskQuoted(teamsShortcutPoster(m), teamsShortcutQuoted(m))),
		Shortcut:     true,
		ShortcutID:   act.ID,
	}
	key := teamsShortcutKey(msg.Conversation, m.ID)
	a.mu.Lock()
	ux := a.uxLocked()
	if _, waiting := ux.shortcuts[key]; waiting {
		// The message is already an ask waiting on the gateway's word on
		// its sender: the entry is keyed by the message, so a second would
		// take the first's place and its verdict.
		a.mu.Unlock()
		return InboundMessage{}, "message already waiting as an ask"
	}
	// The name as an answered line shows one (teamsClicker): on one line,
	// its links taken apart, "Someone" for a clicker Teams did not name.
	ux.shortcuts[key] = teamsPendingShortcut{id: act.ID, clicker: teamsClicker(act.From.Name), group: kind != sessionKindDM}
	a.mu.Unlock()
	return msg, ""
}

// ShortcutVerified takes the gateway's word on a shortcut's sender
// (ShortcutVerifiedObserver): a verified one in a conversation others read
// leaves its credit line waiting for the task's start. The verdict names
// the click (shortcutID), so neither a typed message that is also the
// picked one nor another click on that message is taken for it. A turn
// parked at the session cap is handed over again, and its second verdict
// finds its ask already taken: it leaves its own line as it is, and clears
// a line another click left there since, which would name that clicker
// over this task.
func (a *TeamsAdapter) ShortcutVerified(conversation, messageID, shortcutID string, verified bool) {
	a.mu.Lock()
	defer a.mu.Unlock()
	ux := a.uxLocked()
	key := teamsShortcutKey(conversation, messageID)
	p, ok := ux.shortcuts[key]
	if !ok || p.id != shortcutID {
		// A click Teams gave no id cannot be told from another: its line
		// is cleared like another click's.
		if c, waiting := ux.credits[conversation]; waiting && verified && (c.id != shortcutID || shortcutID == "") {
			a.uncreditLocked(conversation)
		}
		return
	}
	delete(ux.shortcuts, key)
	if verified && p.group {
		remember(&ux.creditsOrder, conversation, func(k string) { delete(ux.credits, k) })
		ux.credits[conversation] = teamsCredit{line: fmt.Sprintf(slackShortcutCredit, p.clicker), id: shortcutID}
	}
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
	line := a.uxLocked().credits[conversation].line
	a.uncreditLocked(conversation)
	return line
}

// creditShortcut posts a shortcut's credit line in its conversation as the
// task starts (TaskStarted): the line Slack's shortcut posts
// (slackShortcutCredit), naming who asked, since the click shows the
// others there nothing.
func (a *TeamsAdapter) creditShortcut(conversation, line string) {
	if _, err := a.Post(conversation, line); err != nil {
		a.log.Warn("teams: posting a shortcut's credit line failed", "err", err)
	}
}

// teamsShortcutPoster is who posted the picked message, as Teams names
// them: a person, an app, a person with no name, or an app with no name.
// A person with no name is "Someone" and never an app, as in Slack's quote
// (shortcutAuthor).
func teamsShortcutPoster(m teamsShortcutMessage) string {
	if m.From.User != nil && strings.TrimSpace(m.From.User.DisplayName) != "" {
		return m.From.User.DisplayName
	}
	if m.From.Application != nil && strings.TrimSpace(m.From.Application.DisplayName) != "" {
		return m.From.Application.DisplayName
	}
	if m.From.User != nil {
		return namelessClicker
	}
	return shortcutAskSomeApp
}

// teamsShortcutQuoted is the picked message's content as text: its body
// with the markup read away, the words of each card it carries (an
// Adaptive Card, a hero or thumbnail card, a connector card, a receipt, a
// list or a sign-in card), and the names of its files, clipped to shortcutAskQuoteMax code points.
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
		switch at.ContentType {
		case teamsCardContentType:
			add(strings.Join(teamsCardWords(at.Content), "\n"))
			continue
		case teamsHeroCardContentType, teamsThumbnailCardContentType:
			add(strings.Join(teamsHeroCardWords(at.Content), "\n"))
			continue
		case teamsConnectorCardContentType:
			add(strings.Join(teamsConnectorCardWords(at.Content), "\n"))
			continue
		case teamsReceiptCardContentType:
			add(strings.Join(teamsReceiptCardWords(at.Content), "\n"))
			continue
		case teamsListCardContentType:
			add(strings.Join(teamsListCardWords(at.Content), "\n"))
			continue
		case teamsSigninCardContentType:
			add(strings.Join(teamsSigninCardWords(at.Content), "\n"))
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

// teamsCardJSON is a card's content decoded. raw is the card as Teams hands
// it over, a JSON string holding the card's JSON, or the card itself; nil
// when it is neither.
func teamsCardJSON(raw json.RawMessage) any {
	var inner string
	if json.Unmarshal(raw, &inner) == nil {
		raw = json.RawMessage(inner)
	}
	var card any
	if json.Unmarshal(raw, &card) != nil {
		return nil
	}
	return card
}

// teamsCardPair is a fact as one line: its two sides, or the one it has,
// each trimmed, as a TextBlock's text is: a side of spaces alone is an
// empty side. "" when it has neither.
func teamsCardPair(title, value string) string {
	title, value = strings.TrimSpace(title), strings.TrimSpace(value)
	if title != "" && value != "" {
		return fmt.Sprintf(slackShortcutField, title, value)
	}
	return title + value
}

// teamsCardStrings are the words node keeps under keys, in that order,
// each with its markup read away as a message body's is (teamsHTMLText:
// these cards' text may carry it), the blank ones left out.
func teamsCardStrings(node map[string]any, keys []string) []string {
	var words []string
	for _, key := range keys {
		text, _ := node[key].(string)
		if text = teamsHTMLText(text); text != "" {
			words = append(words, text)
		}
	}
	return words
}

// teamsHeroCardWords is a hero or a thumbnail card's words: its title, its
// subtitle and its text.
func teamsHeroCardWords(raw json.RawMessage) []string {
	card, _ := teamsCardJSON(raw).(map[string]any)
	return teamsCardStrings(card, teamsHeroCardKeys)
}

// teamsConnectorCardWords is a connector card's words in reading order: its
// title and text, then each section's titles, text and facts. Its summary
// is what a client shows in place of the card, so it is read only when the
// card gave nothing else, as a Slack attachment's fallback is
// (slackShortcutQuoted).
func teamsConnectorCardWords(raw json.RawMessage) []string {
	card, _ := teamsCardJSON(raw).(map[string]any)
	words := teamsCardStrings(card, []string{teamsCardTitleKey, teamsCardTextKey})
	sections, _ := card[teamsConnectorSectionsKey].([]any)
	for _, s := range sections {
		section, _ := s.(map[string]any)
		words = append(words, teamsCardStrings(section, teamsConnectorSectionKeys)...)
		facts, _ := section[teamsCardFactsKey].([]any)
		for _, f := range facts {
			fact, _ := f.(map[string]any)
			name, _ := fact[teamsConnectorNameKey].(string)
			value, _ := fact[teamsCardValueKey].(string)
			if line := teamsCardPair(name, value); line != "" {
				words = append(words, line)
			}
		}
	}
	if len(words) == 0 {
		words = teamsCardStrings(card, []string{teamsConnectorSummaryKey})
	}
	return words
}

// teamsReceiptCardWords is a receipt card's words in reading order: its
// title, its facts, each item's title, subtitle and text, and its total.
func teamsReceiptCardWords(raw json.RawMessage) []string {
	card, _ := teamsCardJSON(raw).(map[string]any)
	words := teamsCardStrings(card, []string{teamsCardTitleKey})
	facts, _ := card[teamsCardFactsKey].([]any)
	for _, f := range facts {
		fact, _ := f.(map[string]any)
		key, _ := fact[teamsReceiptKeyKey].(string)
		value, _ := fact[teamsCardValueKey].(string)
		if line := teamsCardPair(key, value); line != "" {
			words = append(words, line)
		}
	}
	items, _ := card[teamsCardItemsKey].([]any)
	for _, i := range items {
		item, _ := i.(map[string]any)
		words = append(words, teamsCardStrings(item, teamsHeroCardKeys)...)
	}
	return append(words, teamsCardStrings(card, []string{teamsReceiptTotalKey})...)
}

// teamsListCardWords is a list card's words in reading order: its title,
// then each item's title and subtitle.
func teamsListCardWords(raw json.RawMessage) []string {
	card, _ := teamsCardJSON(raw).(map[string]any)
	words := teamsCardStrings(card, []string{teamsCardTitleKey})
	items, _ := card[teamsCardItemsKey].([]any)
	for _, i := range items {
		item, _ := i.(map[string]any)
		words = append(words, teamsCardStrings(item, teamsListItemKeys)...)
	}
	return words
}

// teamsSigninCardWords is a sign-in card's words: its text.
func teamsSigninCardWords(raw json.RawMessage) []string {
	card, _ := teamsCardJSON(raw).(map[string]any)
	return teamsCardStrings(card, []string{teamsCardTextKey})
}

// teamsCardWords is an Adaptive Card's words in reading order: each
// TextBlock's text, each RichTextBlock's runs joined into its one line,
// each CodeBlock's snippet, and each FactSet's facts. raw is the card as teamsCardJSON reads it.
func teamsCardWords(raw json.RawMessage) []string {
	card := teamsCardJSON(raw)
	if card == nil {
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
			if n[teamsCardTypeKey] == teamsCardRichTextType {
				// The runs read as one line, as the leaves of a Slack
				// rich_text paragraph do (slackShortcutBlock.words): a
				// run is a TextRun, or a bare string.
				var line strings.Builder
				inlines, _ := n[teamsCardInlinesKey].([]any)
				for _, inline := range inlines {
					switch run := inline.(type) {
					case string:
						line.WriteString(run)
					case map[string]any:
						text, _ := run[teamsCardTextKey].(string)
						line.WriteString(text)
					}
				}
				if text := strings.TrimSpace(line.String()); text != "" {
					words = append(words, text)
				}
				return
			}
			if n[teamsCardTypeKey] == teamsCardCodeBlockType {
				if code, ok := n[teamsCardCodeSnippetKey].(string); ok && strings.TrimSpace(code) != "" {
					words = append(words, strings.TrimSpace(code))
				}
				return
			}
			if facts, ok := n[teamsCardFactsKey].([]any); ok {
				for _, f := range facts {
					fact, _ := f.(map[string]any)
					title, _ := fact[teamsCardTitleKey].(string)
					value, _ := fact[teamsCardValueKey].(string)
					if line := teamsCardPair(title, value); line != "" {
						words = append(words, line)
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
