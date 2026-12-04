package gateway

import (
	"context"
	"fmt"
	"net/http"
	"strings"
	"sync"
	"testing"
	"time"
)

const (
	testTeamsChannelID = "19:11fb65f1e6c941b382a410dd0e383724@thread.tacv2"
	testTeamsGroupChat = "19:meeting_NmU0ZDc3ZjYtOWM2Zi00@thread.v2"
)

// teamsMemberOfTenant answers every read of one member with a record of the
// install's tenant, or of another.
func teamsMemberOfTenant(same bool) func(string) (int, map[string]any) {
	return func(string) (int, map[string]any) {
		return 0, map[string]any{"id": "29:1abc", "aadObjectId": testTeamsUser, "sameTenant": same}
	}
}

// teamsMemberReads is the endpoints of the single-member reads the relay
// has taken, in order.
func teamsMemberReads(relay *fakeTeamsRelay) []map[string]any {
	relay.mu.Lock()
	defer relay.mu.Unlock()
	var reads []map[string]any
	for _, call := range relay.apiCall {
		if endpoint, _ := call["endpoint"].(string); strings.Contains(endpoint, teamsMemberSegment) {
			reads = append(reads, call)
		}
	}
	return reads
}

// teamsPostedTexts is the text of every activity the adapter posted, once
// the notices in flight have landed. The adapter under test posts plain
// text (tenantGuardAdapter).
func teamsPostedTexts(a *TeamsAdapter, relay *fakeTeamsRelay) []string {
	a.noticing.Wait()
	relay.mu.Lock()
	defer relay.mu.Unlock()
	var texts []string
	for _, call := range relay.apiCall {
		endpoint, _ := call["endpoint"].(string)
		if call["method"] != http.MethodPost || !strings.HasSuffix(endpoint, teamsActivitiesSuffix) {
			continue
		}
		payload, _ := call["payload"].(map[string]any)
		text, _ := payload["text"].(string)
		texts = append(texts, text)
	}
	return texts
}

// tenantGuardAdapter is an adapter of the pinned tenant where every user is
// allowed, on a relay that answers each member read with a record of the
// install's tenant (same) or of another.
func tenantGuardAdapter(t *testing.T, same bool) (*TeamsAdapter, *fakeTeamsRelay) {
	t.Helper()
	relay := newFakeTeamsRelay(t, nil)
	relay.member = teamsMemberOfTenant(same)
	a := newTestTeamsAdapter(t, relay.srv.URL, testTeamsTenant)
	a.adaptiveCards = false
	a.SetAllowedUsers(nil, true)
	return a, relay
}

// testTeamsGroupActivity is a message in a group chat that mentions the bot.
func testTeamsGroupActivity(id, text string) map[string]any {
	act := testTeamsActivity(id, text)
	act["conversation"] = map[string]any{"id": testTeamsGroupChat, "conversationType": "groupChat", "tenantId": testTeamsTenant}
	return act
}

// Where every user is allowed, a sender whose member record names the
// install's tenant is served, in a channel and in a group chat, and several
// messages cost one read: of that member, in the channel a thread belongs
// to, at the activity's service URL, with no payload.
func TestTeamsSameTenantSenderIsServedOnOneRead(t *testing.T) {
	for name, c := range map[string]struct {
		activity func(id, text string) map[string]any
		endpoint string
	}{
		"channel":    {testTeamsActivity, "v3/conversations/" + testTeamsChannelID + "/members/29:1abc"},
		"group chat": {testTeamsGroupActivity, "v3/conversations/" + testTeamsGroupChat + "/members/29:1abc"},
	} {
		t.Run(name, func(t *testing.T) {
			a, relay := tenantGuardAdapter(t, true)
			for n := range 3 {
				msg, reason := a.classify(decodeTeamsActivity(t, c.activity(fmt.Sprintf("f:%d", n), "<at>Kage</at> hi")))
				if reason != "" || msg.AuthorID != testTeamsUser || msg.Text != "hi" {
					t.Fatalf("message %d: %+v, reason %q", n, msg, reason)
				}
			}
			reads := teamsMemberReads(relay)
			if len(reads) != 1 {
				t.Fatalf("member reads %d, want 1: %v", len(reads), reads)
			}
			if reads[0]["endpoint"] != c.endpoint || reads[0]["method"] != http.MethodGet ||
				reads[0]["serviceUrl"] != testTeamsServiceCA {
				t.Fatalf("member read %v", reads[0])
			}
			if _, has := reads[0]["payload"]; has || len(reads[0]) != 3 {
				t.Fatalf("member read carries more than its address: %v", reads[0])
			}
			if texts := teamsPostedTexts(a, relay); len(texts) != 0 {
				t.Fatalf("a served sender was told %q", texts)
			}
		})
	}
}

// A sender whose member record names another tenant gets no turn, in a
// channel and in a group chat, and is told once however many messages they
// send: one line, where they wrote, naming their id and what admits it.
func TestTeamsOtherTenantSenderGetsNoTurnAndOneNotice(t *testing.T) {
	for name, c := range map[string]struct {
		activity     func(id, text string) map[string]any
		conversation string
	}{
		"channel":    {testTeamsActivity, testTeamsChannel},
		"group chat": {testTeamsGroupActivity, testTeamsGroupChat},
	} {
		t.Run(name, func(t *testing.T) {
			a, relay := tenantGuardAdapter(t, false)
			for n := range 3 {
				msg, reason := a.classify(decodeTeamsActivity(t, c.activity(fmt.Sprintf("f:%d", n), "<at>Kage</at> hi")))
				if reason != teamsSenderForeignReason || msg.Conversation != "" || msg.AuthorID != "" {
					t.Fatalf("message %d: %+v, reason %q", n, msg, reason)
				}
			}
			texts := teamsPostedTexts(a, relay)
			if len(texts) != 1 {
				t.Fatalf("notices %d, want 1: %q", len(texts), texts)
			}
			want := "⛔ I only take asks from members of this organization, and your account belongs to another one, " +
				"so I can't answer you here. Your user id is " + testTeamsUser + ". To be admitted, ask an admin of " +
				"this install to add it to its allowed Teams users."
			if texts[0] != want {
				t.Fatalf("notice %q, want %q", texts[0], want)
			}
			if strings.Contains(texts[0], testTeamsTenant) {
				t.Fatalf("the notice names the install's tenant: %q", texts[0])
			}
			relay.mu.Lock()
			defer relay.mu.Unlock()
			last := relay.apiCall[len(relay.apiCall)-1]
			if last["endpoint"] != "v3/conversations/"+c.conversation+"/activities" || last["serviceUrl"] != testTeamsServiceCA {
				t.Fatalf("the notice went to %v", last)
			}
		})
	}
}

// The notice is per sender and conversation: a second sender of another
// tenant is told too, and so is the first in another conversation.
func TestTeamsOtherTenantNoticeIsPerSenderAndConversation(t *testing.T) {
	a, relay := tenantGuardAdapter(t, false)
	second := testTeamsActivity("f:2", "<at>Kage</at> hi")
	second["from"] = map[string]any{"id": "29:2def", "aadObjectId": "second-object-id"}
	for _, act := range []map[string]any{
		testTeamsActivity("f:1", "<at>Kage</at> hi"),
		second,
		testTeamsGroupActivity("f:3", "<at>Kage</at> hi"),
		testTeamsActivity("f:4", "<at>Kage</at> again"),
	} {
		if _, reason := a.classify(decodeTeamsActivity(t, act)); reason != teamsSenderForeignReason {
			t.Fatalf("%v: reason %q", act["id"], reason)
		}
	}
	if texts := teamsPostedTexts(a, relay); len(texts) != 3 {
		t.Fatalf("notices %d, want 3: %q", len(texts), texts)
	}
}

// A read that fails refuses the sender and says nothing: the relay's
// refusal, an older broker's (which relays no such read and answers 400),
// an answer with no tenant flag (a record that names no tenant), and a flag
// of another type. It is not kept, so the next message reads again and is
// served once the read answers.
func TestTeamsUnreadableSenderGetsNoTurnAndNoNotice(t *testing.T) {
	for name, member := range map[string]func(string) (int, map[string]any){
		"relay refusal": func(string) (int, map[string]any) { return http.StatusBadGateway, nil },
		"older broker":  func(string) (int, map[string]any) { return http.StatusBadRequest, nil },
		"no flag": func(string) (int, map[string]any) {
			return 0, map[string]any{"id": "29:1abc", "aadObjectId": testTeamsUser}
		},
		"flag of another type": func(string) (int, map[string]any) { return 0, map[string]any{"sameTenant": "true"} },
		"unset":                nil,
	} {
		t.Run(name, func(t *testing.T) {
			a, relay := tenantGuardAdapter(t, true)
			relay.member = member
			for n := range 2 {
				msg, reason := a.classify(decodeTeamsActivity(t, testTeamsActivity(fmt.Sprintf("f:%d", n), "<at>Kage</at> hi")))
				if reason != teamsSenderUnreadableReason || msg.Conversation != "" || msg.AuthorID != "" {
					t.Fatalf("message %d: %+v, reason %q", n, msg, reason)
				}
			}
			if reads := teamsMemberReads(relay); len(reads) != 2 {
				t.Fatalf("member reads %d, want one per message", len(reads))
			}
			if texts := teamsPostedTexts(a, relay); len(texts) != 0 {
				t.Fatalf("an unreadable sender was told %q", texts)
			}
			relay.mu.Lock()
			relay.member = teamsMemberOfTenant(true)
			relay.mu.Unlock()
			if _, reason := a.classify(decodeTeamsActivity(t, testTeamsActivity("f:9", "<at>Kage</at> hi"))); reason != "" {
				t.Fatalf("after the read recovered: %q", reason)
			}
		})
	}
}

func TestTeamsSenderReadThatNeverAnswersRefuses(t *testing.T) {
	a, relay := tenantGuardAdapter(t, true)
	relay.memberStall = make(chan struct{})
	t.Cleanup(func() { close(relay.memberStall) })
	a.tenantTimeout = 50 * time.Millisecond
	start := time.Now()
	_, reason := a.classify(decodeTeamsActivity(t, testTeamsActivity("f:1", "<at>Kage</at> hi")))
	if reason != teamsSenderUnreadableReason {
		t.Fatalf("reason %q", reason)
	}
	if took := time.Since(start); took > 5*time.Second {
		t.Fatalf("the read was given up after %v", took)
	}
}

// A sender id that cannot sit on the member path is refused with no call.
func TestTeamsSenderIDThatCannotBeReadRefusesWithoutACall(t *testing.T) {
	a, relay := tenantGuardAdapter(t, true)
	for _, id := range []string{"29:a/../b", "29:a?x", "29:a b", "29:a%2f", "29:a#b", `29:a\b`} {
		act := testTeamsActivity("f:1", "<at>Kage</at> hi")
		act["from"] = map[string]any{"id": id, "aadObjectId": testTeamsUser}
		if _, reason := a.classify(decodeTeamsActivity(t, act)); reason != teamsSenderUnreadableReason {
			t.Fatalf("%q: reason %q", id, reason)
		}
	}
	if n := len(teamsMemberReads(relay)); n != 0 {
		t.Fatalf("member reads %d, want none", n)
	}
}

// A sender with no Entra object id is told the refusal alone: the Bot
// Framework id is not one they hold or the list's exemption takes.
func TestTeamsOtherTenantNoticeWithoutAnObjectIDNamesNoID(t *testing.T) {
	a, relay := tenantGuardAdapter(t, false)
	act := testTeamsActivity("f:1", "<at>Kage</at> hi")
	act["from"] = map[string]any{"id": "29:1abc"}
	if _, reason := a.classify(decodeTeamsActivity(t, act)); reason != teamsSenderForeignReason {
		t.Fatalf("reason %q", reason)
	}
	texts := teamsPostedTexts(a, relay)
	want := "⛔ I only take asks from members of this organization, and your account belongs to another one, " +
		"so I can't answer you here."
	if len(texts) != 1 || texts[0] != want {
		t.Fatalf("notice %q, want %q", texts, want)
	}
}

// A sender whose Entra object id the allowed-users list names is admitted
// with no read where every user is allowed, whatever their tenant, in any
// case of the id; one the list names by the Bot Framework id alone, and one
// it does not name, are read.
func TestTeamsListedObjectIDIsAdmittedWithoutARead(t *testing.T) {
	a, relay := tenantGuardAdapter(t, false)
	a.SetAllowedUsers([]string{strings.ToUpper(testTeamsUser), "29:2def"}, true)
	msg, reason := a.classify(decodeTeamsActivity(t, testTeamsActivity("f:1", "<at>Kage</at> hi")))
	if reason != "" || msg.AuthorID != testTeamsUser {
		t.Fatalf("a listed object id: %+v, reason %q", msg, reason)
	}
	press := testTeamsPress("f:2", testTeamsPosted, map[string]any{teamsPressActionKey: teamsPressActionStop, teamsPressTaskKey: "task-1"})
	if msg, reason := a.classify(decodeTeamsActivity(t, press)); reason != "" || msg.Intent != IntentCancel {
		t.Fatalf("a listed object id's press: %+v, reason %q", msg, reason)
	}
	// The list holds its ids lower-cased: an activity that spells the id in
	// upper case is the same person.
	upper := testTeamsActivity("f:6", "<at>Kage</at> hi")
	upper["from"] = map[string]any{"id": "29:1abc", "aadObjectId": strings.ToUpper(testTeamsUser)}
	if msg, reason := a.classify(decodeTeamsActivity(t, upper)); reason != "" || msg.AuthorID != strings.ToUpper(testTeamsUser) {
		t.Fatalf("a listed object id in upper case: %+v, reason %q", msg, reason)
	}
	if n := len(teamsMemberReads(relay)); n != 0 {
		t.Fatalf("member reads %d, want none", n)
	}
	for id, from := range map[string]map[string]any{
		"f:3": {"id": "29:2def", "aadObjectId": "another-object-id"},
		"f:4": {"id": "29:2def"},
		"f:5": {"id": "29:3ghi", "aadObjectId": "unlisted-object-id"},
	} {
		act := testTeamsActivity(id, "<at>Kage</at> hi")
		act["from"] = from
		if _, reason := a.classify(decodeTeamsActivity(t, act)); reason != teamsSenderForeignReason {
			t.Fatalf("%v: reason %q", from, reason)
		}
	}
	if n := len(teamsMemberReads(relay)); n != 2 {
		t.Fatalf("member reads %d, want one per unlisted sender", n)
	}
}

// A sender whose activity carries no Bot Framework id is asked about by
// the Entra object id.
func TestTeamsSenderWithoutABotFrameworkIDIsReadByTheObjectID(t *testing.T) {
	a, relay := tenantGuardAdapter(t, true)
	act := testTeamsActivity("f:1", "<at>Kage</at> hi")
	act["from"] = map[string]any{"aadObjectId": testTeamsUser}
	if msg, reason := a.classify(decodeTeamsActivity(t, act)); reason != "" || msg.AuthorID != testTeamsUser {
		t.Fatalf("%+v, reason %q", msg, reason)
	}
	reads := teamsMemberReads(relay)
	if len(reads) != 1 || reads[0]["endpoint"] != "v3/conversations/"+testTeamsChannelID+"/members/"+testTeamsUser {
		t.Fatalf("member reads %v", reads)
	}
}

// An activity that names no service URL is asked about at the one the
// conversation's earlier activities named, else at the global default.
func TestTeamsSenderReadWithoutAServiceURLUsesTheConversations(t *testing.T) {
	a, relay := tenantGuardAdapter(t, true)
	bare := func(id, from string) map[string]any {
		act := testTeamsActivity(id, "<at>Kage</at> hi")
		delete(act, "serviceUrl")
		act["from"] = map[string]any{"id": from}
		return act
	}
	if _, reason := a.classify(decodeTeamsActivity(t, bare("f:1", "29:1"))); reason != "" {
		t.Fatalf("no service URL known: %q", reason)
	}
	if _, reason := a.classify(decodeTeamsActivity(t, testTeamsActivity("f:2", "<at>Kage</at> hi"))); reason != "" {
		t.Fatalf("an activity that names one: %q", reason)
	}
	if _, reason := a.classify(decodeTeamsActivity(t, bare("f:3", "29:3"))); reason != "" {
		t.Fatalf("the conversation's is known: %q", reason)
	}
	reads := teamsMemberReads(relay)
	if len(reads) != 3 || reads[0]["serviceUrl"] != teamsDefaultServiceURL || reads[2]["serviceUrl"] != testTeamsServiceCA {
		t.Fatalf("member reads %v", reads)
	}
}

// An activity that names no conversation type is checked, as the group
// conversation classify takes it for: only a personal chat is exempt.
func TestTeamsSenderIsCheckedWhereTheConversationTypeIsAbsent(t *testing.T) {
	a, relay := tenantGuardAdapter(t, false)
	act := testTeamsActivity("f:1", "<at>Kage</at> hi")
	act["conversation"] = map[string]any{"id": testTeamsChannel, "tenantId": testTeamsTenant}
	if _, reason := a.classify(decodeTeamsActivity(t, act)); reason != teamsSenderForeignReason {
		t.Fatalf("reason %q", reason)
	}
	if n := len(teamsMemberReads(relay)); n != 1 {
		t.Fatalf("member reads %d, want 1", n)
	}
	a.noticing.Wait()
}

// The personal chat's exemption takes the conversation's type and its id
// together: an activity typed personal whose id has a channel's form is
// checked, and one whose id has the personal form is not read.
func TestTeamsSenderIsCheckedWhereAPersonalTypeCarriesAChannelID(t *testing.T) {
	a, relay := tenantGuardAdapter(t, false)
	act := testTeamsActivity("f:1", "hi")
	act["conversation"] = map[string]any{"id": testTeamsChannelID, "conversationType": "personal", "tenantId": testTeamsTenant}
	delete(act, "entities")
	if _, reason := a.classify(decodeTeamsActivity(t, act)); reason != teamsSenderForeignReason {
		t.Fatalf("a channel id typed personal: reason %q", reason)
	}
	reads := teamsMemberReads(relay)
	if len(reads) != 1 || reads[0]["endpoint"] != "v3/conversations/"+testTeamsChannelID+"/members/29:1abc" {
		t.Fatalf("member reads %v, want one in the channel", reads)
	}
	a.noticing.Wait()

	personal := testTeamsActivity("f:2", "hi")
	personal["conversation"] = map[string]any{"id": testTeamsDM, "conversationType": "personal", "tenantId": testTeamsTenant}
	delete(personal, "entities")
	if msg, reason := a.classify(decodeTeamsActivity(t, personal)); reason != "" || msg.AuthorID != testTeamsUser {
		t.Fatalf("a personal chat: %+v, reason %q", msg, reason)
	}
	if n := len(teamsMemberReads(relay)); n != 1 {
		t.Fatalf("member reads %d after a personal chat's message, want still 1", n)
	}
}

// A thread suffix in Microsoft's other spelling (";messageId=") is cut like
// Bot Framework's: the read goes to the channel, not to the thread's path.
func TestTeamsSenderReadCutsAThreadSuffixInAnySpelling(t *testing.T) {
	a, relay := tenantGuardAdapter(t, true)
	act := testTeamsActivity("f:1", "<at>Kage</at> hi")
	act["conversation"] = map[string]any{
		"id":               testTeamsChannelID + ";messageId=1794603936403",
		"conversationType": "channel", "tenantId": testTeamsTenant,
	}
	if msg, reason := a.classify(decodeTeamsActivity(t, act)); reason != "" || msg.AuthorID != testTeamsUser {
		t.Fatalf("%+v, reason %q", msg, reason)
	}
	reads := teamsMemberReads(relay)
	if len(reads) != 1 || reads[0]["endpoint"] != "v3/conversations/"+testTeamsChannelID+"/members/29:1abc" {
		t.Fatalf("member reads %v, want one in the channel", reads)
	}
}

// No read is made in a personal chat, with an allowed-users list, or with
// no tenant pinned: the relay here would refuse every sender it was asked
// about.
func TestTeamsSenderTenantIsNotReadWhereItIsNotNeeded(t *testing.T) {
	personal := testTeamsActivity("f:1", "hi")
	personal["conversation"] = map[string]any{"id": testTeamsDM, "conversationType": "personal", "tenantId": testTeamsTenant}
	delete(personal, "entities")
	for name, c := range map[string]struct {
		tenant   string
		users    []string
		allowAll bool
		activity map[string]any
	}{
		"personal chat":    {testTeamsTenant, nil, true, personal},
		"allow-list":       {testTeamsTenant, []string{testTeamsUser}, false, testTeamsActivity("f:1", "<at>Kage</at> hi")},
		"no list, no all":  {testTeamsTenant, nil, false, testTeamsActivity("f:1", "<at>Kage</at> hi")},
		"no tenant pinned": {"", nil, true, testTeamsActivity("f:1", "<at>Kage</at> hi")},
		"group, with list": {testTeamsTenant, []string{testTeamsUser}, false, testTeamsGroupActivity("f:1", "<at>Kage</at> hi")},
	} {
		t.Run(name, func(t *testing.T) {
			relay := newFakeTeamsRelay(t, nil)
			relay.member = teamsMemberOfTenant(false)
			a := newTestTeamsAdapter(t, relay.srv.URL, c.tenant)
			a.SetAllowedUsers(c.users, c.allowAll)
			msg, reason := a.classify(decodeTeamsActivity(t, c.activity))
			if reason != "" || msg.AuthorID != testTeamsUser {
				t.Fatalf("%+v, reason %q", msg, reason)
			}
			if n := teamsRosterCalls(relay); n != 0 {
				t.Fatalf("relay calls %d, want none", n)
			}
		})
	}
}

// A press takes the same rule. From another tenant, none is read as
// anything: a choice press is told once, as a typed message is, and a Stop,
// a rating and a board row's press are passed by in silence.
func TestTeamsOtherTenantPressIsRefused(t *testing.T) {
	stop := map[string]any{teamsPressActionKey: teamsPressActionStop, teamsPressTaskKey: "task-1"}
	rate := map[string]any{teamsPressActionKey: teamsPressActionRate, teamsPressTaskKey: "task-1", teamsPressRatingKey: FeedbackUp}
	for name, c := range map[string]struct {
		data    map[string]any
		notices int
	}{
		"choice": {teamsChoice("yes, restart it", 0, "Yes"), 1},
		"stop":   {stop, 0},
		"rating": {rate, 0},
		"board":  {testTeamsBoardPress("retry", 0, "t_1"), 0},
	} {
		t.Run(name, func(t *testing.T) {
			a, relay := tenantGuardAdapter(t, false)
			for n := range 2 {
				act := testTeamsPress(fmt.Sprintf("f:%d", n), testTeamsPosted, c.data)
				if msg, reason := a.classify(decodeTeamsActivity(t, act)); reason != teamsSenderForeignReason || msg.Conversation != "" || msg.AuthorID != "" {
					t.Fatalf("press %d: %+v, reason %q", n, msg, reason)
				}
			}
			if texts := teamsPostedTexts(a, relay); len(texts) != c.notices {
				t.Fatalf("notices %d, want %d: %q", len(texts), c.notices, texts)
			}
		})
	}
}

// A press whose presser cannot be read is refused, and one from the
// install's tenant is the press it was, on the read a message already paid.
func TestTeamsPressFollowsTheSendersRead(t *testing.T) {
	stop := map[string]any{teamsPressActionKey: teamsPressActionStop, teamsPressTaskKey: "task-1"}
	a, relay := tenantGuardAdapter(t, true)
	relay.mu.Lock()
	relay.member = func(string) (int, map[string]any) { return http.StatusBadGateway, nil }
	relay.mu.Unlock()
	if _, reason := a.classify(decodeTeamsActivity(t, testTeamsPress("f:1", testTeamsPosted, stop))); reason != teamsSenderUnreadableReason {
		t.Fatalf("an unreadable presser: %q", reason)
	}
	relay.mu.Lock()
	relay.member = teamsMemberOfTenant(true)
	relay.mu.Unlock()
	if _, reason := a.classify(decodeTeamsActivity(t, testTeamsActivity("f:2", "<at>Kage</at> hi"))); reason != "" {
		t.Fatalf("message: %q", reason)
	}
	msg, reason := a.classify(decodeTeamsActivity(t, testTeamsPress("f:3", testTeamsPosted, stop)))
	if reason != "" || msg.Intent != IntentCancel || msg.TaskID != "task-1" || msg.AuthorID != testTeamsUser {
		t.Fatalf("stop press: %+v, reason %q", msg, reason)
	}
	msg, reason = a.classify(decodeTeamsActivity(t, testTeamsPress("f:4", testTeamsPosted, teamsChoice("yes", 0, "Yes"))))
	if reason != "" || msg.Text != "yes" || !msg.Click {
		t.Fatalf("choice press: %+v, reason %q", msg, reason)
	}
	if n := len(teamsMemberReads(relay)); n != 2 {
		t.Fatalf("member reads %d, want the failed one and one more", n)
	}
	if texts := teamsPostedTexts(a, relay); len(texts) != 0 {
		t.Fatalf("posts %q, want none", texts)
	}
}

// A click on the app's message action takes the same check, in a channel
// and in a group chat: another tenant's clicker starts no turn and is told
// nothing, since the receiver has already answered the click; one whose
// record cannot be read starts none either; one of the install's tenant
// starts the turn, on one read of the channel's member.
func TestTeamsMessageActionClickFollowsTheSendersRead(t *testing.T) {
	for name, c := range map[string]struct {
		conversation, kind string
	}{
		"channel":    {testTeamsBareChannel, "channel"},
		"group chat": {testTeamsGroupChat, "groupChat"},
	} {
		click := func(id string) map[string]any {
			return testTeamsShortcut(id, c.conversation, c.kind, testTeamsTyped(testTeamsPicked, "<p>pods are crashlooping</p>"))
		}
		t.Run(name+"/another tenant", func(t *testing.T) {
			a, relay := tenantGuardAdapter(t, false)
			for n := range 2 {
				msg, reason := a.classify(decodeTeamsActivity(t, click(fmt.Sprintf("f:%d", n))))
				if reason != teamsSenderForeignReason || msg.Conversation != "" || msg.AuthorID != "" || msg.Shortcut {
					t.Fatalf("click %d: %+v, reason %q", n, msg, reason)
				}
			}
			if n := len(teamsMemberReads(relay)); n != 1 {
				t.Fatalf("member reads %d, want 1", n)
			}
			if texts := teamsPostedTexts(a, relay); len(texts) != 0 {
				t.Fatalf("a refused clicker was told %q", texts)
			}
			a.mu.Lock()
			waiting := len(a.uxLocked().shortcuts)
			a.mu.Unlock()
			if waiting != 0 {
				t.Fatalf("a refused click left %d asks waiting", waiting)
			}
		})
		t.Run(name+"/unreadable", func(t *testing.T) {
			a, relay := tenantGuardAdapter(t, true)
			relay.mu.Lock()
			relay.member = func(string) (int, map[string]any) { return http.StatusBadGateway, nil }
			relay.mu.Unlock()
			msg, reason := a.classify(decodeTeamsActivity(t, click("f:1")))
			if reason != teamsSenderUnreadableReason || msg.Conversation != "" || msg.AuthorID != "" || msg.Shortcut {
				t.Fatalf("click: %+v, reason %q", msg, reason)
			}
			if texts := teamsPostedTexts(a, relay); len(texts) != 0 {
				t.Fatalf("an unreadable clicker was told %q", texts)
			}
		})
		t.Run(name+"/same tenant", func(t *testing.T) {
			a, relay := tenantGuardAdapter(t, true)
			msg, reason := a.classify(decodeTeamsActivity(t, click("f:1")))
			if reason != "" || !msg.Shortcut || msg.ShortcutID != "f:1" || msg.AuthorID != testTeamsUser ||
				msg.MessageID != testTeamsPicked || msg.Kind != sessionKindGroup {
				t.Fatalf("click: %+v, reason %q", msg, reason)
			}
			reads := teamsMemberReads(relay)
			if len(reads) != 1 || reads[0]["endpoint"] != "v3/conversations/"+c.conversation+"/members/29:1abc" {
				t.Fatalf("member reads %v", reads)
			}
			if texts := teamsPostedTexts(a, relay); len(texts) != 0 {
				t.Fatalf("a served clicker was told %q", texts)
			}
		})
	}
}

// A sender's answer is served for teamsSenderTenantTTL from when its read
// was sent and no longer: a member who has left the tenant's record is
// refused on the next read, and that answer is kept in its turn.
func TestTeamsSenderTenantIsKeptForItsTTL(t *testing.T) {
	a, relay := tenantGuardAdapter(t, true)
	now := time.Now()
	a.now = func() time.Time { return now }
	n := 0
	send := func() string {
		n++
		_, reason := a.classify(decodeTeamsActivity(t, testTeamsActivity(fmt.Sprintf("f:%d", n), "<at>Kage</at> hi")))
		return reason
	}
	if reason := send(); reason != "" {
		t.Fatalf("first message: %q", reason)
	}
	relay.mu.Lock()
	relay.member = teamsMemberOfTenant(false)
	relay.mu.Unlock()
	now = now.Add(teamsSenderTenantTTL - time.Second)
	if reason := send(); reason != "" || len(teamsMemberReads(relay)) != 1 {
		t.Fatalf("within the TTL: %q, reads %d", reason, len(teamsMemberReads(relay)))
	}
	now = now.Add(time.Second)
	if reason := send(); reason != teamsSenderForeignReason || len(teamsMemberReads(relay)) != 2 {
		t.Fatalf("after the TTL: %q, reads %d", reason, len(teamsMemberReads(relay)))
	}
	// The refusal is kept from its own read: no read per refused message.
	now = now.Add(teamsSenderTenantTTL - time.Second)
	if reason := send(); reason != teamsSenderForeignReason || len(teamsMemberReads(relay)) != 2 {
		t.Fatalf("the replaced entry: %q, reads %d", reason, len(teamsMemberReads(relay)))
	}
	if texts := teamsPostedTexts(a, relay); len(texts) != 1 {
		t.Fatalf("notices %d, want 1", len(texts))
	}
}

// The memory of answers holds teamsSenderTenantCap entries and evicts the
// oldest; a replaced entry takes no second place in the queue.
func TestTeamsSenderTenantMemoryEvictsTheOldest(t *testing.T) {
	a := newTestTeamsAdapter(t, "http://relay.invalid", testTeamsTenant)
	sent := a.now()
	key := func(n int) string { return testTeamsChannelID + teamsSenderKeySep + fmt.Sprintf("29:%d", n) }
	for n := range teamsSenderTenantCap {
		a.rememberSenderTenant(key(n), true, sent)
	}
	a.rememberSenderTenant(key(0), true, sent)
	if _, ok := a.cachedSenderTenant(key(0)); !ok {
		t.Fatal("the first entry was evicted at the cap")
	}
	a.rememberSenderTenant(key(teamsSenderTenantCap), true, sent)
	if _, ok := a.cachedSenderTenant(key(0)); ok {
		t.Fatal("the oldest entry outlived the cap")
	}
	if _, ok := a.cachedSenderTenant(key(1)); !ok {
		t.Fatal("the second oldest entry was evicted too")
	}
	a.mu.Lock()
	defer a.mu.Unlock()
	if len(a.senderTenants) != teamsSenderTenantCap || len(a.senderTenantOrder) != teamsSenderTenantCap {
		t.Fatalf("memory %d, queue %d, want %d", len(a.senderTenants), len(a.senderTenantOrder), teamsSenderTenantCap)
	}
}

// The notice memory is emptied whole at its cap, which at worst tells a
// sender again.
func TestTeamsForeignNoticeMemoryIsBounded(t *testing.T) {
	old := teamsForeignNoticesCap
	teamsForeignNoticesCap = 3
	t.Cleanup(func() { teamsForeignNoticesCap = old })
	a, relay := tenantGuardAdapter(t, false)
	for n, from := range []string{"29:1", "29:2", "29:1", "29:3", "29:1"} {
		act := testTeamsActivity(fmt.Sprintf("f:%d", n), "<at>Kage</at> hi")
		act["from"] = map[string]any{"id": from}
		if _, reason := a.classify(decodeTeamsActivity(t, act)); reason != teamsSenderForeignReason {
			t.Fatalf("%s: reason %q", from, reason)
		}
	}
	// 29:1 and 29:2 are told; 29:1 again is not; 29:3 is told and fills
	// the memory, which the next sender empties: 29:1 is told again.
	texts := teamsPostedTexts(a, relay)
	if len(texts) != 4 {
		t.Fatalf("notices %d, want 4: %q", len(texts), texts)
	}
	a.mu.Lock()
	defer a.mu.Unlock()
	if len(a.foreignNoticed) > teamsForeignNoticesCap {
		t.Fatalf("notice memory %d, over its cap %d", len(a.foreignNoticed), teamsForeignNoticesCap)
	}
}

// runTeamsAdapterOnce runs a's pull loop until the relay's one activity has
// been passed, and returns the turns handed over (runTeamsOnce, for an
// adapter the test built).
func runTeamsAdapterOnce(t *testing.T, a *TeamsAdapter, m *Metrics) []InboundMessage {
	t.Helper()
	ctx, cancel := context.WithCancel(context.Background())
	var mu sync.Mutex
	var turns []InboundMessage
	done := make(chan error, 1)
	go func() {
		done <- a.Run(ctx, func(msg InboundMessage) {
			mu.Lock()
			defer mu.Unlock()
			turns = append(turns, msg)
		})
	}()
	deadline := time.Now().Add(5 * time.Second)
	for counterValue(t, m.teamsPulls.WithLabelValues(teamsPullEmpty)) < 1 {
		if time.Now().After(deadline) {
			t.Fatal("the activity was never passed")
		}
		time.Sleep(20 * time.Millisecond)
	}
	cancel()
	<-done
	mu.Lock()
	defer mu.Unlock()
	return turns
}

// Through the pull loop, a sender of another tenant reaches no handler.
func TestTeamsRunHandsNoTurnOverForAnotherTenantsSender(t *testing.T) {
	for _, same := range []bool{true, false} {
		relay := newFakeTeamsRelay(t, testTeamsActivity("f:1", "<at>Kage</at> hi"))
		relay.member = teamsMemberOfTenant(same)
		a := newTestTeamsAdapter(t, relay.srv.URL, testTeamsTenant)
		a.SetAllowedUsers(nil, true)
		m := NewMetrics()
		a.SetMetrics(m)
		turns := runTeamsAdapterOnce(t, a, m)
		if same != (len(turns) == 1) {
			t.Fatalf("same tenant %v: turns %v", same, turns)
		}
		a.noticing.Wait()
		if same {
			if got := histogramCount(t, m.teamsAPIDuration.WithLabelValues(teamsAPIMethodMember, teamsCallOK)); got != 1 {
				t.Fatalf("member reads timed %d, want 1", got)
			}
		}
	}
}
