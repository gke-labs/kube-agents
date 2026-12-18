package gateway

import "strings"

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

// titleChatConversation gives a channel chat conversation its title from
// ask, a turn of backend's that has just started a task, when it has none
// yet. A DM or a group DM is never titled: its first words would otherwise
// reach every console reader through the chats op. An ask that sanitizes to
// "" leaves it for a later ask to title.
func titleChatConversation(rec *SessionRecord, backend, ask string) {
	if rec == nil || rec.Title != "" || !chatTitled(rec) {
		return
	}
	if b := chatBackendOf(rec.Key); b == "" || b != backend {
		return
	}
	rec.Title = conversationTitle(ask)
}

// chatTitled reports whether a conversation may carry and show a title: one
// an adapter placed in a channel or space, and never a DM, whatever else the
// record says.
func chatTitled(rec *SessionRecord) bool {
	return rec.Channel && rec.Kind != sessionKindDM
}
