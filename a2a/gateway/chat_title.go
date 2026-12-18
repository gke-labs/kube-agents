package gateway

import (
	"strings"
	"time"
	"unicode"

	"github.com/gke-labs/kube-agents/a2a/lib/answerscrub"
)

// titlePrivateChannels is the one switch on which channel conversations
// carry a title (#10221). Off, only a conversation its adapter positively
// knows to be open (SessionRecord.Open: a Slack public channel, a Google
// Chat space discoverable to the org-default audience) is titled and listed
// with its title, while its channel's own key reads open too
// (chatChannelTitled); a private channel or space, or one whose openness the
// platform doesn't say (every Teams and Discord channel), stays untitled.
// On, every channel and space conversation is. A DM or group DM is never titled either way. Off until
// the decision on private channels' titles is made.
const titlePrivateChannels = false

// chatTitleTokenMinRunes is the length from which a run of non-space
// characters mixing upper case, lower case and digits reads as a credential
// the answer scrubber has no rule for (an Azure client secret, a random API
// key): an ask holding one gives no title (chatTitleOf).
const chatTitleTokenMinRunes = 24

// chatKeyBackends are the chat backends whose conversations carry a title
// and are listed by the console read route's chats op (#10221), by the key
// prefix each one's conversations have. Everything else (console:, trigger:,
// inject:, a2a:, home:, run-now/) is neither titled nor listed.
var chatKeyBackends = []struct{ prefix, backend string }{
	{slackKeyPrefix, slackBackend},
	{gchatKeyPrefix, gchatBackend},
	{discordKeyPrefix, discordBackend},
	{teamsKeyPrefix, teamsBackend},
}

// chatBackendOf is the chat backend a conversation key belongs to, or "" for
// a key that is no chat conversation's.
func chatBackendOf(key string) string {
	for _, b := range chatKeyBackends {
		if strings.HasPrefix(key, b.prefix) {
			return b.backend
		}
	}
	return ""
}

// noteChannel records on rec where msg's adapter placed the conversation. A
// message whose adapter read the channel's type (InboundMessage.Channel)
// marks it a channel, clearing any group DM mark, and says whether it is
// open as of when the message was sent (InboundMessage.SentAt, or now where
// the adapter gives none): a turn sent before the record's state time
// changes nothing of it. A message the adapter read as a group DM
// (InboundMessage.GroupDM) marks it one and clears its channel marks
// (Channel, Open, OpenAt), so a wrong guess, such as an id-only shortcut's,
// is undone by the next real turn. A message that places nothing (a click, a
// press, a DM) leaves every mark as it was.
//
// It returns the turn's word on its channel, dated as OpenAt would be, and
// whether the turn placed the conversation in a channel at all: the caller
// stores that word on the channel's own key (Gateway.noteChatChannel), which
// alone says whether the channel is open for the chats op's titles.
func noteChannel(rec *SessionRecord, msg InboundMessage) (chatChannelWord, bool) {
	return noteChannelAt(rec, msg, time.Now().UTC())
}

// noteChannelAt is noteChannel at now: OpenAt records the message's SentAt,
// or now when it has none or names a time after now.
func noteChannelAt(rec *SessionRecord, msg InboundMessage, now time.Time) (chatChannelWord, bool) {
	if msg.GroupDM && !msg.Channel {
		// A real turn's platform data beats an earlier guess (an id-only
		// shortcut's C… id taken for a channel): the record is a group DM
		// and no channel's witness.
		rec.GroupDM = true
		rec.Channel, rec.Open, rec.OpenAt = false, false, time.Time{}
		return chatChannelWord{}, false
	}
	if !msg.Channel {
		return chatChannelWord{}, false
	}
	rec.Channel, rec.GroupDM = true, false
	at := now
	if !msg.SentAt.IsZero() && msg.SentAt.Before(now) {
		at = msg.SentAt.UTC()
	}
	word := chatChannelWord{Open: msg.Open, At: at}
	if !rec.OpenAt.IsZero() && at.Before(rec.OpenAt) {
		return word, true
	}
	rec.Open = msg.Open
	rec.OpenAt = at
	return word, true
}

// chatChannelOf names the channel or space a chat conversation is a thread
// of, as backend:id, or "" where the key names none the gateway reads (a
// Teams or Discord key, never open anyway).
func chatChannelOf(key string) string {
	if channel, _, ok := slackChannelThread(key); ok && !slackIsDM(key) {
		return slackBackend + ":" + channel
	}
	if space, _, ok := gchatSpaceThread(key); ok && !strings.HasPrefix(key, gchatDMKeyPrefix) {
		return gchatBackend + ":" + space
	}
	return ""
}

// chatChannelUnmarked is, per channel, the latest activity of its records
// with no Channel mark. This gateway marks every record it places in a
// channel, so such a record is one an older gateway rewrote whole, dropping
// Channel, Open and OpenAt (after a rollback), or one no turn has placed
// yet: either way its turn may have seen the channel private and written no
// key, so a channel's key older than that activity can't say it is open
// (chatChannelTitled). A DM's key names no channel (chatChannelOf), so a DM
// never counts.
func chatChannelUnmarked(recs []*SessionRecord) map[string]time.Time {
	out := map[string]time.Time{}
	for _, rec := range recs {
		if rec == nil {
			continue
		}
		ch := chatChannelOf(rec.Key)
		if ch == "" {
			continue
		}
		// A record with no channel marks (stripped by an older gateway)
		// closes the channel from its last activity. A record that saw the
		// channel private closes it from when it did: the second gate,
		// should the channel's key still hold an older open word because
		// the private word's write and the key's drop both failed.
		at := time.Time{}
		switch {
		case !rec.Channel:
			at = rec.LastActivity
		case !rec.Open:
			at = rec.OpenAt
		}
		if at.After(out[ch]) {
			out[ch] = at
		}
	}
	return out
}

// chatChannelTitled reports whether a conversation of channel ch may show
// its title at the default switch: the channel's key reads open with a time
// (words, read by ChatChannels) and no record of the channel without channel
// marks was active after that time (unmarked). No key, one that couldn't be
// read, and a channel the gateway can't name all read closed.
func chatChannelTitled(ch string, words map[string]chatChannelWord, unmarked map[string]time.Time) bool {
	if ch == "" {
		return false
	}
	w, ok := words[ch]
	return ok && w.Open && !w.At.IsZero() && !unmarked[ch].After(w.At)
}

// titleChatConversation gives a chat conversation that may carry a title
// (chatTitled) its title from ask, a turn of backend's that has just started
// a task, when it has none yet. That turn has just placed the conversation
// (noteChannel), so rec.Open is what that turn saw of its channel. A DM or a
// group DM is never titled: its first words would otherwise reach every
// console reader through the chats op. An ask that sanitizes to "", or that
// may hold a credential (chatTitleOf), leaves it for a later ask to title.
func titleChatConversation(rec *SessionRecord, backend, ask string) {
	titleChatConversationAt(rec, backend, ask, titlePrivateChannels)
}

// titleChatConversationAt is titleChatConversation with the switch given.
func titleChatConversationAt(rec *SessionRecord, backend, ask string, privateChannels bool) {
	if rec == nil || rec.Title != "" || !chatTitledAt(rec, privateChannels) {
		return
	}
	if b := chatBackendOf(rec.Key); b == "" || b != backend {
		return
	}
	rec.Title = chatTitleOf(ask)
}

// chatTitleOf is the title an ask gives, or "" when the ask may hold a
// credential: an ask that the answer scrubber touches gives no title, nor
// one whose title it touches (the sanitizer can join what it split), nor one
// holding a long mixed token (chatTitleToken). Every combining mark
// (unicode.M: nonspacing, spacing and enclosing) is taken out first, so one
// hidden inside a key can't keep the scrubber from seeing it.
// No title is ever a redacted one, and a later clean ask can title the
// conversation.
func chatTitleOf(ask string) string {
	ask = strings.Map(func(r rune) rune {
		if unicode.Is(unicode.M, r) {
			return -1
		}
		return r
	}, ask)
	if answerscrub.ScrubInline(ask) != ask || chatTitleToken(ask) {
		return ""
	}
	title := conversationTitle(ask)
	if answerscrub.ScrubInline(title) != title || chatTitleToken(title) {
		return ""
	}
	return title
}

// chatTitleToken reports whether text holds a run of non-space characters
// of chatTitleTokenMinRunes or more mixing upper case, lower case and
// digits.
func chatTitleToken(text string) bool {
	for _, word := range strings.Fields(text) {
		if len([]rune(word)) < chatTitleTokenMinRunes {
			continue
		}
		var upper, lower, digit bool
		for _, r := range word {
			upper = upper || unicode.IsUpper(r)
			lower = lower || unicode.IsLower(r)
			digit = digit || unicode.IsDigit(r)
		}
		if upper && lower && digit {
			return true
		}
	}
	return false
}

// chatTitled reports whether a conversation may carry and show a title at
// the switch's position (chatTitledAt).
func chatTitled(rec *SessionRecord) bool {
	return chatTitledAt(rec, titlePrivateChannels)
}

// chatTitledAt: a conversation an adapter placed in a channel or space,
// and with privateChannels off one it also knows to be open; never a DM,
// whatever else the record says.
func chatTitledAt(rec *SessionRecord, privateChannels bool) bool {
	return rec.Channel && rec.Kind != sessionKindDM && (privateChannels || rec.Open)
}
