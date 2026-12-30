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
// with its title, while its channel's newest known state is open too
// (chatChannelStates); a private channel or space, or one whose openness the
// platform doesn't say (every Teams and Discord channel), stays untitled.
// On, every channel and space conversation is. A DM or group DM is never titled either way. Off until
// the decision on private channels' titles is made. Both apply only with
// channel titles on (titleOpenChannels).
const titlePrivateChannels = false

// titleOpenChannels is the switch for channel titles as a whole, the
// production value of Gateway.channelTitles (channelTitlesDefault). Off, no
// channel conversation is titled or listed with a title, open or not: the
// open state the gateway reads off its records rests on the newest evidence
// it holds, and evidence that is lost (a record deleted or reaped, a turn
// delivered late) can leave a channel made private reading open. On, titles
// follow titlePrivateChannels and the channel's newest known state
// (chatChannelStates). Off until titles have a design that confirms a
// channel's openness at read time.
const titleOpenChannels = false

// channelTitlesDefault is whether a gateway titles channel conversations
// and lists their titles: on with either switch. New sets
// Gateway.channelTitles from it; tests turn titles on per gateway, never by
// a package-level switch.
const channelTitlesDefault = titleOpenChannels || titlePrivateChannels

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
// the adapter gives none): a channel made private stops being listed with
// its title, and a turn sent before the record's state time changes nothing
// of it. A message the adapter read as a group DM (InboundMessage.GroupDM)
// marks it one and clears its channel marks (Channel, Open, OpenAt), so a
// wrong guess, such as an id-only shortcut's, is undone by the next real
// turn. A message that places nothing (a click, a press, a DM) leaves every
// mark as it was.
func noteChannel(rec *SessionRecord, msg InboundMessage) {
	noteChannelAt(rec, msg, time.Now().UTC())
}

// noteChannelAt is noteChannel at now: OpenAt records the message's SentAt,
// or now when it has none or names a time after now.
func noteChannelAt(rec *SessionRecord, msg InboundMessage, now time.Time) {
	if msg.GroupDM && !msg.Channel {
		// A real turn's platform data beats an earlier guess (an id-only
		// shortcut's C… id taken for a channel): the record is a group DM
		// and no channel's witness.
		rec.GroupDM = true
		rec.Channel, rec.Open, rec.OpenAt = false, false, time.Time{}
		return
	}
	if !msg.Channel {
		return
	}
	rec.Channel, rec.GroupDM = true, false
	at := now
	if !msg.SentAt.IsZero() && msg.SentAt.Before(now) {
		at = msg.SentAt.UTC()
	}
	if !rec.OpenAt.IsZero() && at.Before(rec.OpenAt) {
		return
	}
	rec.Open = msg.Open
	rec.OpenAt = at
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

// chatChannelState is the newest word a placing turn gave on one channel.
type chatChannelState struct {
	open bool
	at   time.Time
	// undated is set by a record that says the channel is private but not
	// when (a zero OpenAt): it closes the channel whatever newer records
	// say, so a record that lost its time can only hide titles.
	undated bool
}

// chatChannelStates is each channel's open state as recs last saw it: the
// Open of its record placed most recently, so a turn in a new thread of a
// channel made private closes every older thread of it too. A tie reads as
// not open, and so does any record saying private with no time
// (chatChannelState.undated). A channel with no turn since keeps its last
// state until its records are reaped; the state is the records', so it
// survives a restart.
//
// A record of the channel with no Channel mark that was active after the
// newest open witness's OpenAt is an undated private witness too. This
// gateway marks every record it places in a channel, so such a record is one
// an older gateway rewrote whole, dropping Channel, Open and OpenAt (after a
// rollback), or one no turn has placed yet: either way its turn may have
// seen the channel private, and an older open witness must not reopen it.
// A DM's key names no channel (chatChannelOf), so a DM never counts.
func chatChannelStates(recs []*SessionRecord) map[string]chatChannelState {
	out := map[string]chatChannelState{}
	newestOpen := map[string]time.Time{}
	for _, rec := range recs {
		if rec == nil || !rec.Channel {
			continue
		}
		ch := chatChannelOf(rec.Key)
		if ch == "" {
			continue
		}
		cur, seen := out[ch]
		switch {
		case !seen || rec.OpenAt.After(cur.at):
			cur.open, cur.at = rec.Open, rec.OpenAt
		case rec.OpenAt.Equal(cur.at) && !rec.Open:
			cur.open = false
		}
		if !rec.Open && rec.OpenAt.IsZero() {
			cur.undated = true
		}
		if at, ok := newestOpen[ch]; rec.Open && (!ok || rec.OpenAt.After(at)) {
			newestOpen[ch] = rec.OpenAt
		}
		out[ch] = cur
	}
	for _, rec := range recs {
		if rec == nil || rec.Channel {
			continue
		}
		ch := chatChannelOf(rec.Key)
		at, ok := newestOpen[ch]
		if ch == "" || !ok || !rec.LastActivity.After(at) {
			continue
		}
		cur := out[ch]
		cur.undated = true
		out[ch] = cur
	}
	return out
}

// chatChannelOpen reports whether rec's channel, as states last saw it, is
// open; a conversation whose channel the gateway can't name answers for
// itself.
func chatChannelOpen(rec *SessionRecord, states map[string]chatChannelState) bool {
	st, ok := states[chatChannelOf(rec.Key)]
	if !ok {
		return rec.Open
	}
	return st.open && !st.undated
}

// titleChatConversation gives a chat conversation that may carry a title
// (chatTitled) its title from ask, a turn of backend's that has just started
// a task, when it has none yet. That turn has just placed the conversation
// (noteChannel), so rec.Open is its channel's newest known state. A DM or a
// group DM is never titled: its first words would otherwise reach every
// console reader through the chats op. An ask that sanitizes to "", or that
// may hold a credential (chatTitleOf), leaves it for a later ask to title.
// With titles off (Gateway.channelTitles) nothing is titled.
func titleChatConversation(rec *SessionRecord, backend, ask string, titles bool) {
	if !titles {
		return
	}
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
