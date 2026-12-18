package gateway

import (
	"strings"

	"github.com/gke-labs/kube-agents/a2a/lib/answerscrub"
)

// titlePrivateChannels is the one switch on which channel conversations
// carry a title (#10221). Off, only a conversation its adapter positively
// knows to be open (SessionRecord.Open: a Slack public channel, a standard
// Teams channel, a discoverable Google Chat space) is titled and listed with
// its title, and a private channel or space, or one whose openness the
// platform doesn't say, stays untitled. On, every channel and space
// conversation is. A DM or group DM is never titled either way. Off until
// the decision on private channels' titles is made.
const titlePrivateChannels = false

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
// marks it a channel for good, since a key names one channel, and says
// whether it is open now: a channel made private stops being listed with
// its title. A message that places nothing (a click, a press, a DM) leaves
// both as they were.
func noteChannel(rec *SessionRecord, msg InboundMessage) {
	if !msg.Channel {
		return
	}
	rec.Channel = true
	rec.Open = msg.Open
}

// titleChatConversation gives a chat conversation that may carry a title
// (chatTitled) its title from ask, a turn of backend's that has just started
// a task, when it has none yet. A DM or a group DM is never titled: its
// first words would otherwise reach every console reader through the chats
// op. An ask that sanitizes to "" leaves it for a later ask to title.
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

// chatTitleOf is the title an ask gives: the credential shapes the answer
// scrubber knows taken out of the ask and again out of the title, since the
// sanitizer can join what it splits, so a key pasted into a first ask is
// never listed to every console reader.
func chatTitleOf(ask string) string {
	return answerscrub.ScrubInline(conversationTitle(answerscrub.ScrubInline(ask)))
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
