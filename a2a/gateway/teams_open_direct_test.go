package gateway

import (
	"errors"
	"net/http"
	"testing"
)

// OpenDirect opens the personal chat with one person: one Create
// Conversation call to the global service URL that names the member and
// nothing else (the relay writes the rest), and the chat's key back. A post
// to that key then goes to the chat.
func TestTeamsOpenDirectOpensThePersonalChatWithOnePerson(t *testing.T) {
	relay := newFakeTeamsRelay(t, nil)
	relay.opened = testTeamsDM
	a := newTestTeamsAdapter(t, relay.srv.URL, testTeamsTenant)
	key, err := a.OpenDirect(" " + testTeamsUser + " ")
	if err != nil {
		t.Fatalf("OpenDirect: %v", err)
	}
	if key != teamsConversationID(testTeamsDM) {
		t.Fatalf("OpenDirect answered %q, want the personal chat's key", key)
	}
	relay.mu.Lock()
	call := relay.apiCall[0]
	relay.mu.Unlock()
	if call["method"] != http.MethodPost || call["endpoint"] != teamsCreateConversationPath || call["serviceUrl"] != teamsDefaultServiceURL {
		t.Fatalf("create call %v", call)
	}
	payload, _ := call["payload"].(map[string]any)
	members, _ := payload[teamsCreateMembersKey].([]any)
	if len(payload) != 1 || len(members) != 1 {
		t.Fatalf("create payload %v, want one member and nothing else", payload)
	}
	if member, _ := members[0].(map[string]any); len(member) != 1 || member["id"] != testTeamsUser {
		t.Fatalf("member %v", members[0])
	}
	if _, err := a.Post(key, "hello"); err != nil {
		t.Fatalf("post to the opened chat: %v", err)
	}
	relay.mu.Lock()
	post := relay.apiCall[1]
	relay.mu.Unlock()
	if post["endpoint"] != teamsConversationsPath+testTeamsDM+teamsActivitiesSuffix || post["serviceUrl"] != teamsDefaultServiceURL {
		t.Fatalf("post call %v", post)
	}
}

// No user id calls nothing; an answer that names no personal chat (nothing,
// a channel, a malformed id) is an error, and so is the relay's refusal,
// which carries Microsoft's reason for a person who has not installed the app.
func TestTeamsOpenDirectRefusals(t *testing.T) {
	relay := newFakeTeamsRelay(t, nil)
	a := newTestTeamsAdapter(t, relay.srv.URL, testTeamsTenant)
	if _, err := a.OpenDirect("  "); !errors.Is(err, errTeamsOpenDirectNoUser) {
		t.Fatalf("no user: %v", err)
	}
	relay.mu.Lock()
	n := len(relay.apiCall)
	relay.mu.Unlock()
	if n != 0 {
		t.Fatalf("%d calls for no user", n)
	}
	for _, opened := range []string{"", "19:11fb65f1e6c941b382a410dd0e383724@thread.tacv2", "a:", "a:bad id"} {
		relay.mu.Lock()
		relay.opened = opened
		relay.mu.Unlock()
		if _, err := a.OpenDirect(testTeamsUser); !errors.Is(err, errTeamsOpenDirectNoChat) {
			t.Errorf("answer %q: %v", opened, err)
		}
	}
	relay.mu.Lock()
	relay.apiStatus = http.StatusBadGateway
	relay.apiBody = map[string]any{"error": "teams_api_failed", "detail": "ForbiddenOperationException", "teams": map[string]any{"status": http.StatusForbidden}}
	relay.mu.Unlock()
	_, err := a.OpenDirect(testTeamsUser)
	var upstream *teamsUpstreamError
	if err == nil || !errors.As(err, &upstream) {
		t.Fatalf("a refused open answered %v, want the relay's error with Microsoft's status", err)
	}
}
