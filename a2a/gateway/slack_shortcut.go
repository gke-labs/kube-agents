package gateway

import (
	"context"
	"encoding/json"
	"errors"
	"fmt"
	"strings"
	"time"

	"github.com/slack-go/slack"
)

// The "ask about this" message shortcut. A member opens ⋯ on any message in a
// conversation the bot is in and picks the shortcut; Slack sends a
// message_action payload naming the message, and the adapter turns it into
// a turn from the member who clicked: its conversation is the thread under
// that message (the message's own thread when it is a reply), its MessageID
// is the message, so the ask's reaction lands on it, and its text quotes the
// message with who posted it and where. The clicker is the requester, so the
// principal map and the allowlist decide as for a typed ask.
//
// The bot can only answer where it can post. A message in a conversation it
// is not in (a channel it was never invited to, a DM between two people) gets
// a note only the clicker sees, through the payload's response_url, and no
// turn. So does a clicker the gateway refuses: the gateway posts no refusal
// in a thread the channel reads (InboundMessage.Shortcut), and the adapter
// tells the clicker instead.
const (
	// slackShortcutCallbackID is the shortcut's callback_id, which the app
	// manifest's features.shortcuts entry declares.
	slackShortcutCallbackID = "ask_about_message"
	// slackMessageAction is a message shortcut's interactive payload type.
	slackMessageAction = "message_action"

	// slackShortcutTimeout bounds the reads a shortcut makes before its turn
	// is handed over (the membership check, the author's name) and the
	// private note when there is no turn. Off the event pump, so it is not
	// held to the ack deadline.
	slackShortcutTimeout = 10 * time.Second

	// slackResponseURLPrefix is where every response_url Slack hands out
	// points. A payload naming anywhere else is not posted to.
	slackResponseURLPrefix = "https://hooks.slack.com/"
	// slackEphemeral is response_url's private response type.
	slackEphemeral = "ephemeral"
	// slackChannelNotFound is conversations.info's answer for a conversation
	// the bot cannot see: a private channel or a DM it is not in.
	slackChannelNotFound = "channel_not_found"

	// slackShortcutAsk is the turn's text: who posted the message and where,
	// the message quoted, and what to do with it. The opening and the
	// closing rule are the ones every ask made of someone else's message
	// carries (shortcut_ask.go); the channel is Slack's own.
	slackShortcutAsk = shortcutAskOpen + " It was posted in %s:\n\n%s\n\n" + shortcutAskRule
	// The rich_text element types whose words run together on one line, and
	// the leaves inside them that carry words.
	slackRichTextSection = "rich_text_section"
	slackRichTextQuote   = "rich_text_quote"
	slackRichTextPre     = "rich_text_preformatted"
	slackRichTextLeaf    = "text"
	slackRichTextLink    = "link"
	// The leaves that name, and the form the message's text gives each.
	slackRichTextUser          = "user"
	slackRichTextChannel       = "channel"
	slackRichTextUsergroup     = "usergroup"
	slackRichTextBroadcast     = "broadcast"
	slackRichTextEmoji         = "emoji"
	slackRichTextDate          = "date"
	slackRichTextUserForm      = "<@%s>"
	slackRichTextChannelForm   = "<#%s>"
	slackRichTextUsergroupForm = "<!subteam^%s>"
	slackRichTextBroadcastForm = "<!%s>"
	slackRichTextEmojiForm     = ":%s:"
	// slackShortcutField is one attachment field.
	slackShortcutField = "%s: %s"
	// slackShortcutChannel names a channel by its name.
	slackShortcutChannel = "#%s"
	// slackShortcutHere stands in for a conversation Slack does not name.
	slackShortcutHere = "this conversation"

	// slackShortcutNotInChannel and slackShortcutNotInConversation are the
	// private notes for a message the bot cannot answer under.
	slackShortcutNotInChannel      = "I'm not in <#%s>, so I can't reply there. Invite me with /invite <@%s> and ask again."
	slackShortcutNotInConversation = "I can't post in this conversation, so I can't look at this here."

	// slackChannelIDPrefix begins a public or a private channel's id. A
	// group DM's id has begun with G, and its name with
	// slackGroupDMNamePrefix, which slackShortcutPlacement checks as well.
	slackChannelIDPrefix = "C"
	// slackGroupDMNamePrefix begins the name Slack gives a group DM.
	slackGroupDMNamePrefix = "mpdm-"

	// slackShortcutCredit names the clicker in the thread as the shortcut's
	// task starts, so the channel sees who asked: a small line just above the
	// bot's first reply, the clicker by their Slack name, never a mention.
	slackShortcutCredit = "%s asked me to look at this" // #nosec G101 -- a message format, not a credential

	// slackShortcutKeyPrefix begins the key a shortcut's waiting entry is
	// kept under, apart from the typed message it was used on, which the
	// rest of the key names too; no conversation id begins with it.
	slackShortcutKeyPrefix = "shortcut\n"
)

// slackShortcutPlaceholderNames are the names Slack gives a conversation that
// has none to show: a DM and a private group.
var slackShortcutPlaceholderNames = map[string]bool{"directmessage": true, "privategroup": true}

// slackShortcutPayload is the part of a message_action payload the adapter
// reads.
type slackShortcutPayload struct {
	Type        string `json:"type"`
	CallbackID  string `json:"callback_id"`
	ActionTS    string `json:"action_ts"`
	ResponseURL string `json:"response_url"`
	User        struct {
		ID     string `json:"id"`
		TeamID string `json:"team_id"`
	} `json:"user"`
	Team struct {
		ID string `json:"id"`
	} `json:"team"`
	Channel struct {
		ID   string `json:"id"`
		Name string `json:"name"`
	} `json:"channel"`
	Message slackShortcutMessage `json:"message"`
}

// slackCredit is a verified shortcut's line naming who asked, waiting for
// its task to start, and the use of the shortcut it is for (the payload's
// action_ts).
type slackCredit struct {
	line string
	id   string
}

// slackShortcutKey is the key a shortcut's waiting entry is kept under.
func slackShortcutKey(conversation, messageID string) string {
	return slackShortcutKeyPrefix + slackPendingKey(conversation, messageID)
}

// slackShortcutMessage is the message the shortcut was used on.
type slackShortcutMessage struct {
	User       string `json:"user"`
	BotID      string `json:"bot_id"`
	Username   string `json:"username"`
	BotProfile struct {
		Name string `json:"name"`
	} `json:"bot_profile"`
	TS          string `json:"ts"`
	ThreadTS    string `json:"thread_ts"`
	Text        string `json:"text"`
	Attachments []struct {
		Fallback string `json:"fallback"`
		Pretext  string `json:"pretext"`
		Title    string `json:"title"`
		Text     string `json:"text"`
		Fields   []struct {
			Title string `json:"title"`
			Value string `json:"value"`
		} `json:"fields"`
		// Blocks is an attachment's Block Kit body, under its colour bar.
		Blocks []slackShortcutBlock `json:"blocks"`
	} `json:"attachments"`
	Files []struct {
		Name string `json:"name"`
	} `json:"files"`
	// Blocks is the message's Block Kit layout, where an app posting with
	// blocks (and every message typed in Slack's composer, as rich_text)
	// carries what the member sees; its text is then only the fallback.
	Blocks []slackShortcutBlock `json:"blocks"`
}

// slackShortcutBlock is the part of a block, or of an element inside one,
// that carries words: its own text (a string for a rich_text leaf, an
// object for a section, header or context element), a section's fields,
// and the elements nested under it (context and rich_text children).
type slackShortcutBlock struct {
	Type string          `json:"type"`
	Text json.RawMessage `json:"text"`
	URL  string          `json:"url"`
	// The rich_text leaves that name rather than say: a member, a channel,
	// a user group, a broadcast and an emoji.
	UserID      string               `json:"user_id"`
	ChannelID   string               `json:"channel_id"`
	UsergroupID string               `json:"usergroup_id"`
	Range       string               `json:"range"`
	Name        string               `json:"name"`
	Fallback    string               `json:"fallback"`
	Fields      []slackShortcutBlock `json:"fields"`
	Elements    []slackShortcutBlock `json:"elements"`
}

// words is the block's text as the member reads it: one line per section,
// header, field and context element, and each rich_text paragraph's leaves
// run together, a link by its label or else its URL.
func (b slackShortcutBlock) words() []string {
	var own string
	if len(b.Text) > 0 {
		var obj struct {
			Text string `json:"text"`
		}
		if json.Unmarshal(b.Text, &own) != nil && json.Unmarshal(b.Text, &obj) == nil {
			own = obj.Text
		}
	}
	switch b.Type {
	case slackBlockActionsT:
		// Buttons and menus: what the member can do, not what the message says.
		return nil
	case slackRichTextLeaf, slackRichTextLink:
		if own == "" {
			own = b.URL
		}
		return []string{own}
	case slackRichTextUser:
		// As the message's text carries them, so the quote reads the same
		// whichever form it was built from.
		return []string{fmt.Sprintf(slackRichTextUserForm, b.UserID)}
	case slackRichTextChannel:
		return []string{fmt.Sprintf(slackRichTextChannelForm, b.ChannelID)}
	case slackRichTextUsergroup:
		return []string{fmt.Sprintf(slackRichTextUsergroupForm, b.UsergroupID)}
	case slackRichTextBroadcast:
		return []string{fmt.Sprintf(slackRichTextBroadcastForm, b.Range)}
	case slackRichTextEmoji:
		return []string{fmt.Sprintf(slackRichTextEmojiForm, b.Name)}
	case slackRichTextDate:
		// The date as the member's client formats it is not in the payload;
		// the fallback the poster gave is.
		return []string{b.Fallback}
	case slackRichTextSection, slackRichTextQuote, slackRichTextPre:
		var line strings.Builder
		for _, e := range b.Elements {
			line.WriteString(strings.Join(e.words(), ""))
		}
		return []string{line.String()}
	}
	out := []string{own}
	for _, f := range b.Fields {
		out = append(out, f.words()...)
	}
	for _, e := range b.Elements {
		out = append(out, e.words()...)
	}
	return out
}

// slackIsShortcut reports an interactive payload that is a message shortcut.
func slackIsShortcut(raw json.RawMessage) bool {
	var p struct {
		Type string `json:"type"`
	}
	return json.Unmarshal(raw, &p) == nil && p.Type == slackMessageAction
}

// shortcut handles one message_action payload: a turn handed to handler, or
// a private note to the clicker, or nothing. Run calls it off the event pump,
// since it reads from Slack before it can hand anything over.
func (s *SlackAdapter) shortcut(ctx context.Context, raw json.RawMessage, handler func(InboundMessage)) {
	// Taken before the Slack calls below, so the first-ack time starts at arrival.
	arrived := time.Now()
	var p slackShortcutPayload
	if err := json.Unmarshal(raw, &p); err != nil {
		s.log.Warn("slack: unreadable shortcut payload", "err", err)
		return
	}
	if p.CallbackID != slackShortcutCallbackID {
		// Another app's shortcut cannot reach this socket; an old or renamed
		// entry in this app's manifest can.
		s.log.Info("slack: ignoring an unknown shortcut", "callbackId", p.CallbackID)
		return
	}
	if p.User.ID == "" || p.Channel.ID == "" || p.Message.TS == "" || p.ActionTS == "" {
		return
	}
	author := p.User.ID
	if s.otherWorkspace(p.User.TeamID) || s.otherWorkspace(p.Team.ID) {
		// The message path's rule (foreignSender), as a click takes it: a
		// member of another workspace is admitted only when the allowlist
		// names them by workspace, and their ask then carries the same
		// "T…:U…" author. A refused one gets no reply, as before.
		guest, ok := s.admitGuest(p.User.TeamID, p.Team.ID, p.User.ID)
		if !ok {
			s.log.Info("slack: ignoring a shortcut from another workspace's member",
				"user", p.User.ID, "userTeam", p.User.TeamID, "team", s.teamID, "channel", p.Channel.ID)
			return
		}
		author = guest
	}
	if s.alreadySeen("shortcut:" + p.Channel.ID + "/" + p.ActionTS) {
		return
	}
	runCtx := ctx
	// Two budgets, one per phase: a membership read that spends all of its
	// own must not leave the name reads an expired context, which would
	// name the poster and the clicker "Someone".
	checkCtx, cancelCheck := context.WithTimeout(runCtx, slackShortcutTimeout)
	defer cancelCheck()
	note, info, ok := s.shortcutUnreachable(checkCtx, p.Channel.ID, p.Channel.Name)
	if !ok {
		return
	}
	if note != "" {
		s.log.Info("slack: shortcut used where the bot cannot post; told the clicker",
			"channel", p.Channel.ID, "user", p.User.ID)
		s.respondPrivately(checkCtx, p.ResponseURL, note)
		return
	}
	ctx, cancel := context.WithTimeout(runCtx, slackShortcutTimeout)
	defer cancel()
	thread := p.Message.ThreadTS
	if thread == "" {
		thread = p.Message.TS
	}
	kind, channelType := "group", slackChannelTypeChannel
	if strings.HasPrefix(p.Channel.ID, slackDMChannelPrefix) {
		kind, channelType = "dm", slackChannelTypeIM
	}
	quoted := slackShortcutQuoted(p.Message)
	placed := slackShortcutPlacement(p.Channel.ID, p.Channel.Name, info)
	msg := InboundMessage{
		Conversation: slackConversationID(channelType, p.Channel.ID, thread),
		Kind:         kind,
		Channel:      placed.channel,
		Open:         placed.open,
		GroupDM:      placed.groupDM,
		SentAt:       placed.sentAt(p.ActionTS),
		AuthorID:     author,
		MessageID:    p.Message.TS,
		Text: fmt.Sprintf(slackShortcutAsk, slackShortcutWhere(p.Channel.Name),
			shortcutAskQuoted(s.shortcutAuthor(ctx, p.Message), quoted)),
		Shortcut: true,
		// action_ts names the use: the dedupe above lets one turn through
		// per action_ts in a channel, so no two turns of a conversation
		// share it.
		ShortcutID: p.ActionTS,
		ArrivedAt:  arrived,
	}
	clicker := s.slackUserNameContext(ctx, p.User.ID)
	if runCtx.Err() != nil {
		// Shutting down: no new work, as the pump starts none (Run).
		return
	}
	key := slackShortcutKey(msg.Conversation, msg.MessageID)
	s.mu.Lock()
	if _, waiting := s.uxLocked().pending[key]; waiting {
		// Another shortcut on the message is already waiting on the
		// gateway's word on its sender: a shortcut's entry is keyed by the
		// message, so a second would take the first's place. The typed ask
		// the message is waits under its own key and does not count.
		s.mu.Unlock()
		s.log.Info("slack: dropping a shortcut on a message already waiting as an ask", "channel", p.Channel.ID, "ts", p.Message.TS)
		return
	}
	s.addPendingLocked(key, slackPending{conversation: msg.Conversation,
		author: msg.AuthorID, text: quoted, shortcutID: p.ActionTS, responseURL: p.ResponseURL, clicker: clicker})
	s.mu.Unlock()
	handler(msg)
}

// shortcutUnreachable is the private note for a conversation the bot cannot
// post in, or "" when it can or Slack could not say. A failed read is not
// read as "not a member": the turn goes ahead, and a reply Slack refuses is
// logged where every refused post is. ok is false when the read was cut
// short by shutdown, and then nothing goes ahead. A DM and a group DM get
// the note without the invitation, since an app cannot be invited into one.
// info is what conversations.info said of a conversation the bot can post
// in, nil where it said nothing (slackShortcutPlacement).
func (s *SlackAdapter) shortcutUnreachable(ctx context.Context, channel, name string) (note string, info *slack.Channel, ok bool) {
	info, err := s.api.GetConversationInfoContext(ctx, &slack.GetConversationInfoInput{ChannelID: channel})
	var resp slack.SlackErrorResponse
	switch {
	case err == nil && info != nil && (info.IsMember || info.IsIM || info.IsMpIM):
		return "", info, true
	case err == nil, errors.As(err, &resp) && resp.Err == slackChannelNotFound:
		if strings.HasPrefix(channel, slackDMChannelPrefix) || strings.HasPrefix(name, slackGroupDMNamePrefix) {
			return slackShortcutNotInConversation, nil, true
		}
		return fmt.Sprintf(slackShortcutNotInChannel, channel, s.botUserID), nil, true
	case errors.Is(err, context.Canceled):
		return "", nil, false
	}
	s.log.Warn("slack: could not check the shortcut's conversation; answering there anyway", "channel", channel, "err", err)
	return "", nil, true
}

// slackShortcutPlaced is where a shortcut's conversation is, as far as the
// shortcut can prove it (InboundMessage.Channel, Open, GroupDM). fromInfo
// says conversations.info placed it, which reports the channel's state as
// of the read.
type slackShortcutPlaced struct{ channel, open, groupDM, fromInfo bool }

// sentAt is the time a shortcut's placement is dated by (InboundMessage.SentAt).
// conversations.info says the channel's state at the read, not at the click,
// so a placement it gave is left undated and noteChannel dates it at now: a
// stale action_ts would lose to a newer open record and leave a channel made
// private open. The id-only guess knows nothing past the click, so it is
// dated by action_ts, when the member used the shortcut.
func (p slackShortcutPlaced) sentAt(actionTS string) time.Time {
	if p.fromInfo {
		return time.Time{}
	}
	return slackTSPrecise(actionTS)
}

// slackShortcutPlacement places a shortcut's conversation from what
// conversations.info said of it (info), or, when it said nothing, from the
// channel's id and name alone. The payload itself names only the channel's
// id and name, so it proves nothing open: only info naming a channel that
// is neither private nor a group or direct conversation does. Without info
// a C… channel whose name is no group DM's is a channel, private as far as
// the shortcut knows; a G… one may be a private channel or a group DM, and
// stays unplaced. A D… one is a DM, which Kind says.
func slackShortcutPlacement(id, name string, info *slack.Channel) slackShortcutPlaced {
	switch {
	case strings.HasPrefix(id, slackDMChannelPrefix):
		return slackShortcutPlaced{}
	case info != nil && info.IsIM:
		return slackShortcutPlaced{fromInfo: true}
	case info != nil && info.IsMpIM:
		return slackShortcutPlaced{groupDM: true, fromInfo: true}
	case info != nil && (info.IsChannel || info.IsGroup || info.IsPrivate):
		return slackShortcutPlaced{channel: true, open: info.IsChannel && !info.IsGroup && !info.IsPrivate, fromInfo: true}
	case strings.HasPrefix(name, slackGroupDMNamePrefix):
		return slackShortcutPlaced{}
	case strings.HasPrefix(id, slackChannelIDPrefix):
		return slackShortcutPlaced{channel: true}
	}
	return slackShortcutPlaced{}
}

// respondPrivately posts text through a payload's response_url, seen by the
// member who used the shortcut alone.
func (s *SlackAdapter) respondPrivately(ctx context.Context, responseURL, text string) {
	if !strings.HasPrefix(responseURL, slackResponseURLPrefix) {
		s.log.Warn("slack: shortcut payload carried no usable response_url; the clicker sees nothing")
		return
	}
	post := s.postWebhook
	if post == nil {
		post = func(ctx context.Context, url string, msg *slack.WebhookMessage) error {
			return slack.PostWebhookCustomHTTPContext(ctx, url, slackHTTPClient(), msg)
		}
	}
	if err := post(ctx, responseURL, &slack.WebhookMessage{Text: text, ResponseType: slackEphemeral}); err != nil {
		s.log.Warn("slack: private note to the shortcut's clicker failed", "err", err)
	}
}

// shortcutAuthor names who posted the message: a member by their Slack name,
// an app by the name it posted under.
func (s *SlackAdapter) shortcutAuthor(ctx context.Context, m slackShortcutMessage) string {
	if m.User != "" && m.BotID == "" {
		return s.slackUserNameContext(ctx, m.User)
	}
	for _, name := range []string{m.Username, m.BotProfile.Name} {
		if name = strings.TrimSpace(name); name != "" {
			return name
		}
	}
	if m.User != "" {
		return s.slackUserNameContext(ctx, m.User)
	}
	return shortcutAskSomeApp
}

// slackShortcutWhere names the conversation: a channel by its name, anything
// Slack gives no name to, and a group DM, whose generated name is no
// channel's, as this conversation.
func slackShortcutWhere(name string) string {
	if name = strings.TrimSpace(name); name == "" || slackShortcutPlaceholderNames[name] ||
		strings.HasPrefix(name, slackGroupDMNamePrefix) {
		return slackShortcutHere
	}
	return fmt.Sprintf(slackShortcutChannel, name)
}

// slackShortcutQuoted is the message's content as text: its text, each
// attachment's pretext, title, text and fields (its fallback when it has
// none of them, which is how most alert integrations post), and the names of
// its files, with Slack's escaping undone and clipped to
// shortcutAskQuoteMax code points.
func slackShortcutQuoted(m slackShortcutMessage) string {
	var parts []string
	add := func(t string) {
		if t = strings.TrimSpace(t); t != "" {
			parts = append(parts, t)
		}
	}
	// The blocks are what the member sees; the text beside them is the
	// fallback, which an app is free to make a placeholder.
	for _, b := range m.Blocks {
		for _, w := range b.words() {
			add(w)
		}
	}
	if len(parts) == 0 {
		add(m.Text)
	}
	for _, a := range m.Attachments {
		before := len(parts)
		for _, b := range a.Blocks {
			for _, w := range b.words() {
				add(w)
			}
		}
		add(a.Pretext)
		add(a.Title)
		add(a.Text)
		for _, f := range a.Fields {
			if strings.TrimSpace(f.Title) == "" {
				add(f.Value)
				continue
			}
			add(fmt.Sprintf(slackShortcutField, strings.TrimSpace(f.Title), strings.TrimSpace(f.Value)))
		}
		if len(parts) == before {
			add(a.Fallback)
		}
	}
	for _, f := range m.Files {
		if name := strings.TrimSpace(f.Name); name != "" {
			add(fmt.Sprintf(shortcutAskAttached, name))
		}
	}
	return shortcutAskClip(slackUnescaper.Replace(strings.Join(parts, "\n")), shortcutAskQuoteMax)
}

// ShortcutVerified takes the gateway's word on a shortcut's sender
// (ShortcutVerifiedObserver). A shortcut answers no question: it is an ask
// about a message, so a verified one titles the thread after that message
// and credits the clicker when its task starts, and a clicker the gateway
// refused is told so where only they can see it. The verdict names the use
// (shortcutID), so neither a typed message that is also the picked one nor
// another use on that message is taken for it. A turn parked at the session
// cap is handed over again, and its second verdict finds its entry already
// taken: it leaves its own line as it is, and clears a line another use
// left there since, which would name that clicker over this task.
func (s *SlackAdapter) ShortcutVerified(conversation, messageID, shortcutID string, verified bool) {
	key := slackShortcutKey(conversation, messageID)
	s.mu.Lock()
	ux := s.uxLocked()
	p, ok := ux.pending[key]
	if !ok || p.shortcutID != shortcutID {
		if c, waiting := ux.credits[conversation]; waiting && verified && c.id != shortcutID {
			s.uncreditLocked(conversation)
		}
		s.mu.Unlock()
		return
	}
	delete(ux.pending, key)
	// Its slot too, so the cap counts messages still waiting.
	forget(&ux.pendingOrder, key)
	if !verified {
		s.mu.Unlock()
		s.goSession(func() {
			ctx, cancel := context.WithTimeout(context.Background(), slackShortcutTimeout)
			defer cancel()
			s.respondPrivately(ctx, p.responseURL, unverifiedNotice(slackBackend, p.author))
		})
		return
	}
	s.creditLocked(conversation, slackCredit{line: fmt.Sprintf(slackShortcutCredit, p.clicker), id: shortcutID})
	s.mu.Unlock()
	s.noteAsk(conversation, p.text)
	// The clicker asked, so a question the task posts waits on them (the
	// Home tab's "waiting on you"), as for a typed ask. The tab looks the
	// asker up by member id, so a guest's "T…:U…" is cut to theirs.
	s.noteAsker(conversation, slackMemberOf(p.author))
}

// creditLocked holds credit until the shortcut's own task starts in
// conversation (creditShortcut), in place of one already waiting there.
// Caller holds s.mu.
func (s *SlackAdapter) creditLocked(conversation string, credit slackCredit) {
	ux := s.uxLocked()
	remember(&ux.creditsOrder, conversation, func(k string) { delete(ux.credits, k) })
	ux.credits[conversation] = credit
}

// uncreditLocked forgets conversation's waiting credit line. Caller holds
// s.mu.
func (s *SlackAdapter) uncreditLocked(conversation string) {
	ux := s.uxLocked()
	delete(ux.credits, conversation)
	forget(&ux.creditsOrder, conversation)
}

// creditShortcut posts the waiting credit line, if conversation has one, as
// its own message in the thread: a context block naming who asked. It runs
// as the shortcut's task starts (TaskStarted), so nothing of the task's has
// posted yet, and Slack shows the task's first reply under it as one block
// from the bot. It is the task's start, not a post, that takes the line: a
// turn routed as a steer starts nothing, and any other verified turn clears
// a line still waiting (InboundVerified, ShortcutVerified), so it never
// names someone over a reply that is not to their ask.
func (s *SlackAdapter) creditShortcut(conversation string) {
	s.mu.Lock()
	credit, ok := s.uxLocked().credits[conversation]
	if ok {
		s.uncreditLocked(conversation)
	}
	s.mu.Unlock()
	if !ok {
		return
	}
	line := credit.line
	channel, thread, ok := slackChannelThread(conversation)
	if !ok || thread == "" {
		return
	}
	set, err := slackRawBlocks([]map[string]any{{"type": slackContextBlock, "elements": []any{
		map[string]any{"type": slackPlainText, "text": line, "emoji": true}}}})
	if err == nil {
		_, _, err = s.api.PostMessage(channel, slack.MsgOptionText(slackEscaper.Replace(line), false),
			slack.MsgOptionBlocks(set...), slack.MsgOptionTS(thread))
	}
	if err != nil {
		s.log.Warn("slack: posting a shortcut's credit line failed", "channel", channel, "err", err)
	}
}
