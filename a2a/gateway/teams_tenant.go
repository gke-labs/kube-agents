package gateway

import (
	"context"
	"encoding/json"
	"errors"
	"fmt"
	"net/http"
	"regexp"
	"strings"
	"time"
	"unicode"
	"unicode/utf8"
)

// The sender's own tenant, where every user is allowed.
//
// An activity names the tenant of the conversation, which classify holds to
// the install's, and nothing about the sender's: a shared channel or a group
// chat of the install's tenant can hold members of other tenants, and their
// messages carry the host's tenant like anyone's. With an allowed-users list
// the gateway refuses such a sender as it refuses any unlisted one. Under
// allow-all nothing else would, so the adapter asks the broker about the
// sender's member record there (senderTenantRefused), as the Slack adapter
// refuses a member of another workspace in a shared channel (foreignSender).
const (
	// teamsMemberSegment sits between the conversation and the member in Bot
	// Framework's Get Conversation Member, v3/conversations/<id>/members/<member>:
	// the passthrough's other GET. The broker answers the member's two ids and
	// whether their tenant is the install's, never the tenant id.
	teamsMemberSegment = "/members/"
	// teamsSenderTenantTimeout bounds the read of one sender's member record,
	// which the pull loop waits on (as it does on nothing else but the ack);
	// past it the sender is refused. The members read's budget
	// (teamsRosterTimeout): both are one Bot Framework GET.
	teamsSenderTenantTimeout = teamsRosterTimeout
	// teamsSenderTenantTTL is how long a sender's answer is served again
	// without a read, counted from when the read was sent, so a member
	// removed from the conversation or the tenant is asked about again. The
	// members read's and the Slack Stop presser's time (teamsRosterCacheTTL,
	// slackStopPresserTTL).
	teamsSenderTenantTTL = 5 * time.Minute
	// teamsSenderTenantCap bounds the memory of senders' answers, one entry
	// per sender and conversation, the oldest evicted; the size of Slack's
	// per-sender memories (slackForeignNoticesCap).
	teamsSenderTenantCap = 2048
	// teamsSenderKeySep joins the conversation and the sender in both
	// memories' keys, and the clicked message's id after them in the
	// bot-absent notice's (noticeBotNotInChat); a conversation id holds none
	// (teamsConversationRefused).
	teamsSenderKeySep = "/"
	// teamsForeignNoticeText is what a refused member of another organization
	// is told. Modelled on slackForeignNoticeText.
	teamsForeignNoticeText = "⛔ I only take asks from members of this organization, and your account " +
		"belongs to another one, so I can't answer you here."
	// teamsForeignNoticeIDText and teamsForeignNoticeEntryText follow it when
	// the sender has a Microsoft Entra object id: the id, which the refusal is
	// logged under, and that the allowed-users list admits it
	// (slackForeignNoticeEntryText). Left out for a sender with a Bot
	// Framework id alone, which they do not hold and the list's exemption
	// does not take.
	teamsForeignNoticeIDText    = " Your user id is %s."
	teamsForeignNoticeEntryText = " To be admitted, ask an admin of this install to add it to its allowed Teams users."

	// Why classify passed an activity by, as the pull loop logs it.
	teamsSenderForeignReason    = "sender's member record names another tenant"
	teamsSenderUnreadableReason = "sender's member record could not be read"
	teamsSenderBotAbsentReason  = "sender's member record could not be read: the bot is not in the conversation"

	// teamsCodeBotNotInRoster is Bot Framework's error code for a call about
	// a conversation the bot is not a member of, as the broker carries it
	// (teamsUpstreamError.Code): what a member read answers for a message
	// action used in a chat the bot was never added to.
	teamsCodeBotNotInRoster = "BotNotInConversationRoster"
	// teamsBotAbsentNoticeText is what the clicker of the message action is
	// told, in their personal chat with the bot, when their member record
	// cannot be read for that cause. It says nothing of the tenant or the
	// install. This form is for a clicked message with no words to quote.
	teamsBotAbsentNoticeText = "I couldn't take your ask about that message: " + teamsBotAbsentNoticeWhy
	// teamsBotAbsentNoticeQuoted is the notice for a clicked message with
	// words: the same one line with the words quoted in it
	// (teamsNoticeExcerpt), so the clicker knows which message it is about.
	// Neither form holds a line end.
	teamsBotAbsentNoticeQuoted = "I couldn't take your ask about \"%s\": " + teamsBotAbsentNoticeWhy
	teamsBotAbsentNoticeWhy    = "I'm not in that chat, so I can't check who you are there. Add me to the chat, or paste it to me here."
	// teamsNoticeExcerptMax is the most code points of the clicked message
	// the notice quotes, the ellipsis that marks a cut (slackClipEllipsis)
	// included; teamsNoticeExcerptWordSpan is how far back from that cut a
	// word's end is looked for, so the quote ends on a whole word where one
	// ends that near.
	teamsNoticeExcerptMax      = 100
	teamsNoticeExcerptWordSpan = 20
	// teamsNoticeExcerptGap is what separates the excerpt's words.
	teamsNoticeExcerptGap = " "
	// teamsNoticeExcerptOpenMark is dropped from the excerpt with the
	// structural marks (teamsSummaryMarks, which hold its closing pair): no
	// "<" reaches the post, so nothing in the quote can open a tag.
	teamsNoticeExcerptOpenMark = "<"
)

// teamsNoticeExcerptTag is what the excerpt drops as a tag: "<", an optional
// "/", a letter, and on to the next ">". Narrower than teamsHTMLTag, since
// the excerpt reads text whose entities are already decoded: there a "<" a
// person typed, as in "cpu < 80 but mem > 90", is prose and its words stay.
var teamsNoticeExcerptTag = regexp.MustCompile(`</?[A-Za-z][^>]*>`)

// teamsForeignNoticesCap bounds the once-per-sender memory of the notice a
// refused member of another tenant gets, and the once-per-clicked-message
// memory of noticeBotNotInChat, each evicted wholesale at the cap, which at
// worst repeats a notice (slackForeignNoticesCap). A var so a test can
// lower it.
var teamsForeignNoticesCap = 2048

// The errors the sender's member read answers besides the relay's own.
var (
	errTeamsSenderNoFlag    = errors.New("teams: the relay's member answer carries no tenant flag")
	errTeamsSenderMalformed = errors.New("teams: the sender's id cannot be put on the member path")
)

// teamsSenderTenant is one sender's last answered member read in one
// conversation: whether their tenant is the install's, and when the read was
// sent.
type teamsSenderTenant struct {
	same bool
	read time.Time
}

// checksSenderTenant reports whether a sender's own tenant is read: a tenant
// is pinned, every user is allowed, the conversation is not a personal chat,
// and the allowed-users list does not name the sender's Microsoft Entra
// object id (aad). A personal chat is one the activity types as personal
// (kind) and whose id has the personal form too
// (teamsPersonalConversationPrefix): a channel or a group chat's id typed
// personal is read like any other. A personal chat is with one person of the
// activity's tenant, which classify already holds to the install's; with a
// list and no allow-all, the gateway refuses an unlisted sender; with no
// tenant pinned there is nothing to compare with. A listed object id is the
// install's own word for that person, of whatever tenant, as a "T…:U…" entry
// is on Slack (admitGuest).
func (a *TeamsAdapter) checksSenderTenant(conversation, kind, aad string) bool {
	if a.tenantID == "" {
		return false
	}
	if kind == sessionKindDM && strings.HasPrefix(conversation, teamsPersonalConversationPrefix) {
		return false
	}
	a.mu.Lock()
	defer a.mu.Unlock()
	return a.allowAll && (aad == "" || !a.allowed[strings.ToLower(aad)])
}

// senderTenantRefused answers why an activity's sender is refused for their
// tenant, or "" when they are not: a sender whose member record in the
// conversation names the install's tenant passes, one whose record names
// another does not, and neither does one whose record cannot be read, which
// is logged and told nothing (fail closed). The answer, either way, is kept
// for teamsSenderTenantTTL, so a sender costs at most one read in that time;
// a failed read is never kept. notify says the refused sender is told
// (noticeForeignSender): a typed message and a choice press are, as on Slack;
// every other press is passed by in silence, as Slack's are, and so is a
// message action's click, which the receiver has already answered. A read
// refused because the bot is not in the conversation has its own reason
// (teamsSenderBotAbsentReason), and there a message action's click alone is
// told, whatever notify says (noticeBotNotInChat).
//
// The caller (classify) has checked the conversation, the service URL, the
// conversation's tenant and that the sender has an id; it calls this before
// anything reads the activity as a turn, a press or a message action's click.
func (a *TeamsAdapter) senderTenantRefused(act *teamsActivity, conversation, kind string, notify bool) string {
	aad := strings.TrimSpace(act.From.AadObjectID)
	if !a.checksSenderTenant(conversation, kind, aad) {
		return ""
	}
	// A channel thread has no members of its own: the channel is asked, and
	// its threads share the answer (Roster). The suffix is cut in any
	// spelling, as teamsHasThreadToken reads it.
	convID := conversation
	if at := teamsThreadTokenIndex(conversation); at >= 0 {
		convID = conversation[:at]
	}
	member := strings.TrimSpace(act.From.ID)
	if member == "" {
		member = strings.TrimSpace(act.From.AadObjectID)
	}
	// The id the refusal is logged under: the one a turn would carry for an
	// install with no list (authorForLocked).
	shown := aad
	if shown == "" {
		shown = member
	}
	key := convID + teamsSenderKeySep + member
	same, known := a.cachedSenderTenant(key)
	if !known {
		serviceURL := act.ServiceURL
		if serviceURL == "" {
			serviceURL = a.serviceURLFor(conversation)
		}
		sent := a.now()
		var err error
		if same, err = a.readSenderTenant(serviceURL, convID, member); err != nil {
			a.log.Warn("teams: refusing a sender whose member record could not be read",
				"user", shown, "conversation", conversation, "err", err)
			if teamsBotNotInConversation(err) {
				// Told once per clicked message, clicker and convID: the
				// channel stands for its threads, as it does for the read.
				if act.Type == teamsActivityInvoke && act.Name == teamsInvokeFetchTask {
					a.noticeBotNotInChat(act, convID)
				}
				return teamsSenderBotAbsentReason
			}
			return teamsSenderUnreadableReason
		}
		a.rememberSenderTenant(key, same, sent)
	}
	if same {
		return ""
	}
	a.log.Info("teams: ignoring a sender from another tenant", "user", shown, "conversation", conversation)
	if notify {
		if act.ServiceURL != "" {
			// The notice is a reply like any other: it goes where the
			// conversation's activities come from.
			a.mu.Lock()
			a.rememberServiceURLLocked(conversation, act.ServiceURL)
			a.mu.Unlock()
		}
		a.noticeForeignSender(conversation, key, shown, aad)
	}
	return teamsSenderForeignReason
}

// cachedSenderTenant is the answer kept under key, when its read was sent
// less than teamsSenderTenantTTL ago.
func (a *TeamsAdapter) cachedSenderTenant(key string) (same, ok bool) {
	a.mu.Lock()
	defer a.mu.Unlock()
	entry, known := a.senderTenants[key]
	if !known || a.now().Sub(entry.read) >= teamsSenderTenantTTL {
		return false, false
	}
	return entry.same, true
}

// rememberSenderTenant keeps an answered read under key, in place of any
// earlier one, bounded at teamsSenderTenantCap. sent is when the read was
// sent, which the entry's age is counted from.
func (a *TeamsAdapter) rememberSenderTenant(key string, same bool, sent time.Time) {
	a.mu.Lock()
	defer a.mu.Unlock()
	if a.senderTenants == nil {
		a.senderTenants = map[string]teamsSenderTenant{}
	}
	if _, known := a.senderTenants[key]; !known {
		a.senderTenantOrder = append(a.senderTenantOrder, key)
		if len(a.senderTenantOrder) > teamsSenderTenantCap {
			delete(a.senderTenants, a.senderTenantOrder[0])
			a.senderTenantOrder = a.senderTenantOrder[1:]
		}
	}
	a.senderTenants[key] = teamsSenderTenant{same: same, read: sent}
}

// readSenderTenant asks the broker whether member's record in the
// conversation convID names the install's tenant: one GET through the
// passthrough, given up at the adapter's own timeout. Any answer but one
// that carries the flag is an error, so the caller refuses.
func (a *TeamsAdapter) readSenderTenant(serviceURL, convID, member string) (bool, error) {
	if !teamsIsConversationID(convID) || member == "" ||
		strings.ContainsAny(member, teamsConversationRefused) || strings.IndexFunc(member, unicode.IsSpace) >= 0 {
		return false, errTeamsSenderMalformed
	}
	endpoint := teamsConversationsPath + convID + teamsMemberSegment + member
	payload, err := json.Marshal(map[string]any{
		teamsEnvelopeServiceURLKey: serviceURL,
		teamsEnvelopeEndpointKey:   endpoint,
		teamsEnvelopeMethodKey:     http.MethodGet,
	})
	if err != nil {
		return false, fmt.Errorf("teams: encoding the member read: %w", err)
	}
	ctx, cancel := context.WithTimeout(context.Background(), a.tenantTimeout)
	defer cancel()
	raw, err := a.apiPost(ctx, http.MethodGet, endpoint, payload)
	if err != nil {
		return false, err
	}
	var body struct {
		Response struct {
			// A pointer: an answer without the flag says nothing of the tenant.
			SameTenant *bool `json:"sameTenant"`
		} `json:"response"`
	}
	if err := json.Unmarshal(raw, &body); err != nil {
		return false, fmt.Errorf("teams: decoding the member read: %w", err)
	}
	if body.Response.SameTenant == nil {
		return false, errTeamsSenderNoFlag
	}
	return *body.Response.SameTenant, nil
}

// noticeForeignSender tells a refused member of another tenant why the bot
// will not answer, once per sender and conversation (key): one line where
// they wrote, a channel's thread or the group chat, with nothing about this
// tenant. A sender with a Microsoft Entra object id (aad) is told it and that
// the allowed-users list admits it; one without is told the refusal alone.
// Sent off the pull loop, so a slow post holds up no other activity. A failed
// post is logged and not retried; the sender stays counted as told, as on
// Slack.
func (a *TeamsAdapter) noticeForeignSender(conversation, key, shown, aad string) {
	a.mu.Lock()
	if a.foreignNoticed == nil || len(a.foreignNoticed) >= teamsForeignNoticesCap {
		a.foreignNoticed = map[string]bool{}
	}
	told := a.foreignNoticed[key]
	a.foreignNoticed[key] = true
	a.mu.Unlock()
	if told {
		return
	}
	text := teamsForeignNoticeText
	if aad != "" {
		text += fmt.Sprintf(teamsForeignNoticeIDText, aad) + teamsForeignNoticeEntryText
	}
	a.noticing.Add(1)
	go func() {
		defer a.noticing.Done()
		if _, err := a.Post(teamsConversationID(conversation), text); err != nil {
			a.log.Warn("teams: could not tell another tenant's member why they are refused",
				"user", shown, "conversation", conversation, "err", err)
		}
	}()
}

// teamsBotNotInConversation reports a passthrough call Microsoft refused
// because the bot is not a member of the conversation
// (teamsCodeBotNotInRoster).
func teamsBotNotInConversation(err error) bool {
	var upstream *teamsUpstreamError
	return errors.As(err, &upstream) && upstream.Code == teamsCodeBotNotInRoster
}

// teamsNoticeExcerpt is the clicked message's words as a notice quotes
// them, or "" when it has none: the plain text the ask itself is made of
// (teamsShortcutQuoted), on one line, at most teamsNoticeExcerptMax code
// points, cut at a word's end where one is within
// teamsNoticeExcerptWordSpan of the limit. A post is read as Markdown, on a
// card and as text alike, so the words are made inert first: what reads as a
// tag is dropped (teamsNoticeExcerptTag; a mention is drawn from an entity
// the post does not carry, and the tag would still read as markup), the
// structural marks a card's preview drops are dropped (teamsSummaryMarks) and
// so is any "<" left (teamsNoticeExcerptOpenMark), and a link is
// taken apart (teamsLinkApart), as an answered line's words are
// (teamsLineWords). An underscore stays, as in the preview. m is the
// clicked message as the invoke's value carries it (teamsShortcutValueOf).
func teamsNoticeExcerpt(m teamsShortcutMessage) string {
	text := teamsNoticeExcerptTag.ReplaceAllString(teamsShortcutQuoted(m), teamsNoticeExcerptGap)
	for _, mark := range teamsSummaryMarks {
		text = strings.ReplaceAll(text, mark, "")
	}
	text = strings.ReplaceAll(text, teamsNoticeExcerptOpenMark, "")
	text = strings.ReplaceAll(text, teamsLinkJoin, teamsLinkApart)
	text = strings.Join(strings.Fields(text), teamsNoticeExcerptGap)
	if utf8.RuneCountInString(text) <= teamsNoticeExcerptMax {
		return text
	}
	kept := []rune(text)[:teamsNoticeExcerptMax-utf8.RuneCountInString(slackClipEllipsis)]
	// The cut is on a word's end when the kept words end on one, or the
	// next character is the gap; else the last gap near enough is taken.
	if next := []rune(text)[len(kept)]; string(next) != teamsNoticeExcerptGap {
		for back := 1; back <= teamsNoticeExcerptWordSpan && back < len(kept); back++ {
			if string(kept[len(kept)-back]) == teamsNoticeExcerptGap {
				kept = kept[:len(kept)-back]
				break
			}
		}
	}
	return strings.TrimRight(string(kept), teamsNoticeExcerptGap) + slackClipEllipsis
}

// noticeBotNotInChat tells the clicker of the message action that the bot
// is not in the chat they clicked in and what works instead, once per
// clicked message: one post in their personal chat with the bot
// (OpenDirect), since the bot can post nothing where it is not a member and
// the receiver has already answered the click's dialog. The post quotes the
// clicked message (teamsNoticeExcerpt), which the clicker's own click
// carried. The clicker's tenant is not known, so the post says nothing of
// the tenant or the install, and no turn starts.
//
// What is remembered is the conversation, the clicker and the clicked
// message's id, read as classifyShortcut reads it (teamsShortcutValueOf): a
// second click on the same message, or the same click delivered again, adds
// no notice, and a click on another message of the conversation gets its
// own. A click that carries no message id is remembered by the conversation
// and the clicker alone, so such clicks are told once and cannot repeat
// without bound. Sent off the pull loop; a failed open or post is logged and
// not retried, and the message stays counted as told, as a refused member of
// another tenant does (noticeForeignSender). conversation is the one whose
// members were read: the channel, for a click in one of its threads.
func (a *TeamsAdapter) noticeBotNotInChat(act *teamsActivity, conversation string) {
	user := strings.TrimSpace(act.From.AadObjectID)
	if user == "" {
		user = strings.TrimSpace(act.From.ID)
	}
	// A value that is not JSON leaves the message empty: no id and no words.
	v, _ := teamsShortcutValueOf(act.Value)
	key := conversation + teamsSenderKeySep + user
	if id := strings.TrimSpace(v.MessagePayload.ID); id != "" {
		key += teamsSenderKeySep + id
	}
	a.mu.Lock()
	if a.absentNoticed == nil || len(a.absentNoticed) >= teamsForeignNoticesCap {
		a.absentNoticed = map[string]bool{}
	}
	told := a.absentNoticed[key]
	a.absentNoticed[key] = true
	a.mu.Unlock()
	if told {
		return
	}
	text := teamsBotAbsentNoticeText
	if excerpt := teamsNoticeExcerpt(v.MessagePayload); excerpt != "" {
		text = fmt.Sprintf(teamsBotAbsentNoticeQuoted, excerpt)
	}
	a.noticing.Add(1)
	go func() {
		defer a.noticing.Done()
		chat, err := a.OpenDirect(user)
		if err == nil {
			_, err = a.Post(chat, text)
		}
		if err != nil {
			a.log.Warn("teams: could not tell a clicker the bot is not in their chat",
				"user", user, "conversation", conversation, "err", err)
		}
	}()
}
