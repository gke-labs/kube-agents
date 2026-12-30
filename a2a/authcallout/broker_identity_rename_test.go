package authcallout

import (
	"encoding/json"
	"os"
	"path/filepath"
	"slices"
	"strings"
	"testing"
	"time"

	"github.com/nats-io/nats.go"

	"github.com/gke-labs/kube-agents/a2a/lib"
)

// The broker's one bus identity was "session-revocations" and is "broker"
// (gke-labs/kube-agents#9149). The callout chooses it by the broker's
// ServiceAccount token, never by a name the broker sends; the name is only
// the map entry's user and the prefix of its own inbox.
const (
	brokerUserBefore = "session-revocations"
	brokerUserNow    = "broker"
)

// brokerIdentityBeforeFixture is the identity's entry as the operator
// rendered it before the rename, copied from rendered-identity-map.json on
// main at that time.
const brokerIdentityBeforeFixture = "testdata/broker-identity-before-9149.json"

func brokerEntry(t *testing.T, m *IdentityMap, user string) Identity {
	t.Helper()
	var found []Identity
	for _, id := range m.Identities {
		if id.User == user {
			found = append(found, id)
		}
	}
	if len(found) != 1 {
		t.Fatalf("%d entries for %q, want 1", len(found), user)
	}
	return found[0]
}

// The rename widens nothing: the entry the operator renders now equals the
// one it rendered before, field for field, with only the user and its own
// inbox subject renamed, in both rendered maps (the base install's and the
// profiles one), which the operator's TestRenderedAuthMapMatchesTheCalloutFixture
// and TestRenderedProfilesAuthMapMatchesTheCalloutFixture hold to its render.
func TestTheBrokerIdentityIsRenamedAndNotWidened(t *testing.T) {
	raw, err := os.ReadFile(filepath.Join(brokerIdentityBeforeFixture))
	if err != nil {
		t.Fatal(err)
	}
	var before Identity
	if err := json.Unmarshal(raw, &before); err != nil {
		t.Fatal(err)
	}
	if before.User != brokerUserBefore {
		t.Fatalf("the frozen entry's user is %q, want %q", before.User, brokerUserBefore)
	}
	for _, path := range []string{"testdata/rendered-identity-map.json", profilesFixturePath} {
		t.Run(filepath.Base(path), func(t *testing.T) {
			raw, err := os.ReadFile(path)
			if err != nil {
				t.Fatal(err)
			}
			m, err := ParseIdentityMap(raw)
			if err != nil {
				t.Fatal(err)
			}
			assertBrokerRenamedNotWidened(t, m, before)
		})
	}
}

func assertBrokerRenamedNotWidened(t *testing.T, m *IdentityMap, before Identity) {
	t.Helper()
	now := brokerEntry(t, m, brokerUserNow)
	for _, id := range m.Identities {
		if id.User == brokerUserBefore {
			t.Fatalf("the map still carries %q", brokerUserBefore)
		}
		// The task reader shares the ServiceAccount on an audience of its
		// own; nothing else may.
		if id.ServiceAccount == now.ServiceAccount && id.User != now.User && id.Audience == "" {
			t.Fatalf("%q shares the broker's ServiceAccount %q", id.User, id.ServiceAccount)
		}
	}
	rename := func(subjects []string) []string {
		out := make([]string, len(subjects))
		for i, s := range subjects {
			out[i] = strings.Replace(s, "_INBOX."+brokerUserBefore+".", "_INBOX."+brokerUserNow+".", 1)
		}
		return out
	}
	want := before
	want.User = brokerUserNow
	want.Grants.Publish = rename(before.Grants.Publish)
	want.Grants.Subscribe = rename(before.Grants.Subscribe)
	// Since the rename, the entry has gained exactly one grant, on a map
	// with a profile entry and no task reader entry of its own: the task
	// credential end subject, for the same revocation process.
	profiles, reader := false, false
	for _, id := range m.Identities {
		profiles = profiles || id.Narrowing == NarrowingProfile
		reader = reader || id.User == "broker-taskends"
	}
	if profiles && !reader {
		want.Grants.Subscribe = append(want.Grants.Subscribe, lib.TaskCredentialEndSubject)
	}
	got, _ := json.Marshal(now)
	wanted, _ := json.Marshal(want)
	if string(got) != string(wanted) {
		t.Fatalf("the broker's entry is not the old one renamed:\n got %s\nwant %s", got, wanted)
	}
	if !slices.Contains(now.Grants.Publish, "_INBOX."+brokerUserNow+".>") {
		t.Fatalf("the broker's entry names no own inbox: %q", now.Grants.Publish)
	}
}

// brokerMapNamed is the rendered map with the broker's entry under user,
// as an operator before (brokerUserBefore) or after (brokerUserNow) the
// rename renders it.
func brokerMapNamed(t *testing.T, user string) string {
	t.Helper()
	m := renderedProfilesMap(t)
	m = strings.ReplaceAll(m, `"user": "`+brokerUserNow+`"`, `"user": "`+user+`"`)
	return strings.ReplaceAll(m, `"_INBOX.`+brokerUserNow+`.>"`, `"_INBOX.`+user+`.>"`)
}

// A broker from either side of the rename, under a map from either side,
// connects and does both of its jobs with no permission refused: the
// revocation process hears a turn end on its subject, and the schedule relay
// asks the gateway and hears the answer on its own reply subject. The
// broker's inbox owner (the prefix nats.go would use for a request) differs
// from the map's user in two of the four cases and changes nothing, because
// the identity subscribes to no inbox under either name: a request is
// impossible on it (TestTheBrokerIdentityMakesNoInboxRequest pins that the
// broker makes none).
func TestABrokerOnEitherSideOfTheRenameConnectsUnderEitherMap(t *testing.T) {
	for _, mapUser := range []string{brokerUserBefore, brokerUserNow} {
		identityMap := brokerMapNamed(t, mapUser)
		m, err := ParseIdentityMap([]byte(identityMap))
		if err != nil {
			t.Fatalf("the map with the broker as %q does not parse: %v", mapUser, err)
		}
		entry := brokerEntry(t, m, mapUser)
		token := renderedPrincipalToken(brokerUserNow)
		h := startHarness(t, identityMap, map[string]Attested{token: {ServiceAccount: entry.ServiceAccount}}, onTheNamedBinary())

		gw, gv := connectStatic(t, h, "gateway", renderedGatewayPassword)
		if _, err := gw.Subscribe(lib.ScheduleAskWildcard, func(msg *nats.Msg) {
			if lib.ValidScheduleReplySubject(msg.Reply) {
				_ = msg.Respond([]byte("answered"))
			}
		}); err != nil {
			t.Fatal(err)
		}
		if err := gw.Flush(); err != nil {
			t.Fatal(err)
		}

		for _, owner := range []string{brokerUserBefore, brokerUserNow} {
			t.Run("map "+mapUser+", broker "+owner, func(t *testing.T) {
				revocation, rv := h.connectAs(t, owner, token)
				ends, err := revocation.SubscribeSync(lib.SessionTurnEndSubject)
				if err != nil {
					t.Fatal(err)
				}
				if err := revocation.Flush(); err != nil {
					t.Fatal(err)
				}
				if err := gw.Publish(lib.SessionTurnEndSubject, []byte("end")); err != nil {
					t.Fatal(err)
				}
				if _, err := ends.NextMsg(10 * time.Second); err != nil {
					t.Fatalf("the revocation process heard no turn end: %v", err)
				}

				relay, lv := h.connectAs(t, owner, token)
				reply := lib.ScheduleReplySubject("r-" + strings.ReplaceAll(owner, "-", ""))
				answers, err := relay.SubscribeSync(reply)
				if err != nil {
					t.Fatal(err)
				}
				if err := relay.PublishRequest(lib.ScheduleAskPrefix+"pod-a", reply, []byte("ask")); err != nil {
					t.Fatal(err)
				}
				if _, err := answers.NextMsg(10 * time.Second); err != nil {
					t.Fatalf("the relay's ask got no answer: %v", err)
				}
				for _, v := range []chan error{rv, lv, gv} {
					select {
					case e := <-v:
						t.Fatalf("refused: %v", e)
					default:
					}
				}

				// No inbox to subscribe to under either name.
				for _, name := range []string{brokerUserBefore, brokerUserNow} {
					if !subscribeRefused(t, relay, lv, "_INBOX."+name+".x") {
						t.Errorf("the broker may subscribe to its inbox under %q", name)
					}
				}
			})
		}
	}
}
