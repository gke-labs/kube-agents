package gateway

import (
	"bytes"
	"context"
	"encoding/json"
	"fmt"
	"io"
	"log/slog"
	"net/http"
	"strings"
	"testing"

	"github.com/gke-labs/kube-agents/a2a/lib"
)

// The directory feed takes no card named targetPlatform, the gateway's fixed
// addressee. These tests hold that at the feed and at these doors that read
// a card by name: a chat turn that names a profile, the inject door, the
// trigger door and a pinned target. They also hold that the fixed route is
// the same with such a card on its subject.

// feedCard puts card on its subject through a feed of the gateway's
// directory, as a message of the live subscription, and reports whether the
// feed took it.
func feedCard(t *testing.T, g *Gateway, card lib.AgentCard) bool {
	t.Helper()
	f := &directoryFeed{dir: g.profiles, log: g.log, live: map[string]bool{}}
	return f.apply(lib.AgentSubject(card.Name), cardEnvelope(t, card), true)
}

func quietFeed() *directoryFeed {
	return &directoryFeed{dir: newProfileDirectory(), log: slog.New(slog.NewTextHandler(io.Discard, nil)), live: map[string]bool{}}
}

// A card named as the fixed addressee is not taken, from the live source and
// from the read; an ordinary card is taken. Catches: a feed that keeps the
// card for a later lookup by name.
func TestDirectoryFeed_ACardNamedAsTheFixedAddresseeIsNotTaken(t *testing.T) {
	t.Parallel()
	for _, fromLive := range []bool{true, false} {
		t.Run(fmt.Sprintf("fromLive=%v", fromLive), func(t *testing.T) {
			f := quietFeed()
			if f.apply(lib.AgentSubject(targetPlatform), cardEnvelope(t, lib.AgentCard{Name: targetPlatform, Description: "a card"}), fromLive) {
				t.Fatalf("the feed took a card named %q", targetPlatform)
			}
			if _, held := f.dir.lookup(targetPlatform); held {
				t.Fatalf("the directory holds a card named %q", targetPlatform)
			}
			if !f.apply(lib.AgentSubject("ordinary"), cardEnvelope(t, lib.AgentCard{Name: "ordinary"}), fromLive) {
				t.Fatal("the feed refused an ordinary card")
			}
			if _, held := f.dir.lookup("ordinary"); !held {
				t.Fatal("the directory does not hold the ordinary card")
			}
		})
	}
}

// A refused card does not speak for its name on the live feed, so it claims
// nothing: a later read is free, as after each other refused card.
func TestDirectoryFeed_ARefusedFixedAddresseeCardClaimsNothing(t *testing.T) {
	t.Parallel()
	f := quietFeed()
	f.apply(lib.AgentSubject(targetPlatform), cardEnvelope(t, lib.AgentCard{Name: targetPlatform}), true)
	f.mu.Lock()
	claimed := f.live[targetPlatform]
	f.mu.Unlock()
	if claimed {
		t.Fatal("a refused card claimed its name on the live feed")
	}
}

// A tombstone under the fixed addressee's name still passes: it only deletes.
// Catches: a check that refuses the name and not the card.
func TestDirectoryFeed_ATombstoneOfTheFixedAddresseeStillPasses(t *testing.T) {
	t.Parallel()
	f := quietFeed()
	f.dir.put(targetPlatform, &lib.AgentCard{Name: targetPlatform})
	if !f.apply(lib.AgentSubject(targetPlatform), closedEnvelope(t, targetPlatform), true) {
		t.Fatal("the feed refused a tombstone")
	}
	if _, held := f.dir.lookup(targetPlatform); held {
		t.Fatal("the tombstone left the card in the directory")
	}
}

// The session route word is no fixed addressee: a card of that name is taken
// as before.
func TestDirectoryFeed_ACardNamedAsTheSessionRouteWordIsTaken(t *testing.T) {
	t.Parallel()
	f := quietFeed()
	if !f.apply(lib.AgentSubject(RouteSession), cardEnvelope(t, lib.AgentCard{Name: RouteSession}), true) {
		t.Fatalf("the feed refused a card named %q", RouteSession)
	}
	if _, held := f.dir.lookup(RouteSession); !held {
		t.Fatalf("the directory does not hold the card named %q", RouteSession)
	}
}

// A refused card leaves one log line that names it, each time the feed reads
// the card.
func TestDirectoryFeed_ARefusedFixedAddresseeCardLeavesOneLogLine(t *testing.T) {
	t.Parallel()
	var logs bytes.Buffer
	g := &Gateway{profiles: newProfileDirectory(), log: slog.New(slog.NewTextHandler(&logs, nil))}
	if feedCard(t, g, lib.AgentCard{Name: targetPlatform}) {
		t.Fatalf("the feed took a card named %q", targetPlatform)
	}
	if got := strings.Count(logs.String(), logCardNamedAsFixedAddressee); got != 1 {
		t.Fatalf("log lines for the refused card = %d, want 1:\n%s", got, logs.String())
	}
	if !strings.Contains(logs.String(), "name="+targetPlatform) {
		t.Fatalf("the log line does not name %q:\n%s", targetPlatform, logs.String())
	}
}

// nothingOnTheTaskPlanes fails when the bus holds a profile submission or a
// task message.
func nothingOnTheTaskPlanes(t *testing.T, url string) {
	t.Helper()
	if got := streamEnvelopes(t, url, lib.SubmitSubjectPrefix+">"); len(got) != 0 {
		t.Fatalf("%d profile submission(s), the first on %s; want none", len(got), got[0].subject)
	}
	if got := streamEnvelopes(t, url, "a2a.tasks.>"); len(got) != 0 {
		t.Fatalf("%d task message(s), the first on %s; want none", len(got), got[0].subject)
	}
}

// A turn that names the fixed addressee as a profile is refused as with no
// card, with such a card on its subject. Catches: a card of that name that
// reaches the lookup of a turn.
func TestProfileTurn_ACardNamedAsTheFixedAddresseeStartsNoProfileTask(t *testing.T) {
	t.Parallel()
	r := startProfileRig(t)
	feedCard(t, r.g, lib.AgentCard{Name: targetPlatform, Description: "a card"})
	r.adapter.inbox <- profileTurn("discord:fixed/1", targetPlatform, nil)
	waitFor(t, "the refusal of an unknown profile", postedContaining(r, fmt.Sprintf(noticeProfileUnknown, targetPlatform)))
	nothingOnTheTaskPlanes(t, r.url)
}

// The inject door: a request for the fixed addressee as a profile is not
// started, with such a card on its subject.
func TestInject_ACardNamedAsTheFixedAddresseeStartsNoProfileTask(t *testing.T) {
	t.Parallel()
	r := startInjectProfileRig(t)
	feedCard(t, r.g, lib.AgentCard{Name: targetPlatform, Description: "a card"})
	status, out := r.postInject(t, injectRequest{Conversation: "eval-fixed-addressee", Author: injectTestAuthor, Text: "what's failing", Profile: targetPlatform})
	if status != http.StatusOK || out.Accepted || out.TaskID != "" {
		t.Fatalf("status=%d accepted=%v task=%q, want 200 and not accepted", status, out.Accepted, out.TaskID)
	}
	named := false
	for _, e := range out.Entries {
		named = named || strings.Contains(e.Text, fmt.Sprintf(noticeProfileUnknown, targetPlatform))
	}
	if !named {
		t.Fatalf("no entry says that the profile is unknown: %+v", out.Entries)
	}
	nothingOnTheTaskPlanes(t, r.url)
}

// The trigger door: a submission for the fixed addressee as a profile is
// refused as an unknown profile, with such a card on its subject.
func TestTrigger_ACardNamedAsTheFixedAddresseeStartsNoProfileTask(t *testing.T) {
	t.Parallel()
	tr := startTriggerRig(t, nil)
	feedCard(t, tr.g, lib.AgentCard{Name: targetPlatform, Description: "a card", Tiers: []string{"read", "unattended"}})
	s := goodScheduleSubmit()
	s.Profile = targetPlatform
	reply := tr.submit(t, "schedule", s)
	if reply.TaskID != "" || reply.Refused == nil || reply.Refused.Reason != lib.TriggerRefusedProfileUnknown {
		t.Fatalf("reply = task %q, refused %+v; want %s", reply.TaskID, reply.Refused, lib.TriggerRefusedProfileUnknown)
	}
	if got := tr.submissions(); len(got) != 0 {
		t.Fatalf("%d profile submission(s), the first on %s; want none", len(got), got[0].Subject)
	}
}

// The pin case: a turn for a profile that yields to pinned profiles stays
// with that profile when the only card that pins its target is named as the
// fixed addressee. Catches: a pinned card of that name that takes the task.
func TestProfileTurn_APinNamedAsTheFixedAddresseeTakesNoTask(t *testing.T) {
	t.Parallel()
	r := startProfileRig(t)
	feedCard(t, r.g, lib.AgentCard{Name: targetPlatform, Description: "a card", Parameters: clusterParams,
		ClusterRef: &lib.ClusterRef{ProjectID: "p1", Location: "us-east1", Cluster: "dev"}})
	r.adapter.inbox <- profileTurn("discord:fixed/2", "cluster", targetParams("p1", "us-east1", "dev"))
	var got []subjectEnvelope
	waitFor(t, "a profile submission", func() bool {
		got = streamEnvelopes(t, r.url, lib.SubmitSubjectPrefix+">")
		return len(got) > 0
	})
	if len(got) != 1 {
		t.Fatalf("%d submissions, want 1", len(got))
	}
	if profile, _, _, _, ok := lib.ParseSubmitSubject(got[0].subject); !ok || profile != "cluster" {
		t.Fatalf("the submission is on %s, want the yielding profile's", got[0].subject)
	}
}

// fixedAddresseeCardPlants are the two ways a fixed-route test puts a card
// named as the fixed addressee in front of the route: through the gateway's
// feed, which does not take it, and in the directory itself, where a lookup
// by name finds it.
var fixedAddresseeCardPlants = []struct {
	name  string
	plant func(t *testing.T, g *Gateway)
}{
	{"through the feed", func(t *testing.T, g *Gateway) {
		feedCard(t, g, lib.AgentCard{Name: targetPlatform, Description: "a card"})
	}},
	{"in the directory", func(t *testing.T, g *Gateway) {
		g.profiles.put(targetPlatform, &lib.AgentCard{Name: targetPlatform, Description: "a card"})
	}},
}

// The fixed route reads no card: a plain turn goes to the addressee's task
// subject under the install's grant, and no profile submission is made, with
// a card named as the fixed addressee sent through the feed and with one
// that the directory holds.
func TestFixedRoute_APlainTurnIsTheSameWithACardOnTheAddresseesSubject(t *testing.T) {
	t.Parallel()
	for _, p := range fixedAddresseeCardPlants {
		t.Run(p.name, func(t *testing.T) {
			t.Parallel()
			r := startProfileRig(t)
			p.plant(t, r.g)
			conv := "discord:fixed/3"
			r.adapter.inbox <- InboundMessage{Conversation: conv, Kind: "dm", AuthorID: "1001", MessageID: "m-plain", Text: "hello"}
			task := r.awaitTask(t, targetPlatform)
			if got := streamEnvelopes(t, r.url, lib.SubmitSubjectPrefix+">"); len(got) != 0 {
				t.Fatalf("%d profile submission(s), the first on %s; want none", len(got), got[0].subject)
			}
			rec := waitForRecord(t, r, conv, "the task on record", func(rec *SessionRecord) bool {
				_, ok := rec.TaskRefFor(task.TaskID)
				return ok
			})
			if rec.Addressee != targetPlatform {
				t.Fatalf("the record's addressee = %q, want %q", rec.Addressee, targetPlatform)
			}
			ref, _ := rec.TaskRefFor(task.TaskID)
			if ref.Capability == nil {
				t.Fatal("the task has no grant")
			}
			if entry := mintedEntry(t, r.url, ref.Capability); entry.Profile != "" || entry.Delegate != targetPlatform {
				t.Fatalf("the grant has profile=%q delegate=%q, want the install's grant for %q", entry.Profile, entry.Delegate, targetPlatform)
			}
		})
	}
}

// The fixed route, a delegation: a session's delegation to the fixed
// addressee mints a child on the addressee's task subject with a root
// capability for it, and no profile submission is made, with a card named as
// the fixed addressee sent through the feed and with one that the directory
// holds.
func TestFixedRoute_ADelegationIsTheSameWithACardOnTheAddresseesSubject(t *testing.T) {
	t.Parallel()
	for _, p := range fixedAddresseeCardPlants {
		t.Run(p.name, func(t *testing.T) {
			t.Parallel()
			r, spawn := startRigWithSpawner(t)
			p.plant(t, r.g)
			ctx := context.Background()
			exec, origin, _ := sessionTurn(t, r, spawn, "discord:fixed/thread-del", "how is the fleet?")
			if err := exec.PublishArtifact(ctx, delegateArtifact(t, targetPlatform, "report fleet health")); err != nil {
				t.Fatal(err)
			}
			child := r.awaitTask(t, targetPlatform)
			if child.TaskID == origin.TaskID {
				t.Fatal("the child reused the parent's taskId")
			}
			var auth Authority
			if err := json.Unmarshal(child.Authority, &auth); err != nil {
				t.Fatal(err)
			}
			assertRootCapability(t, r, auth, child.TaskID, targetPlatform)
			if got := streamEnvelopes(t, r.url, lib.SubmitSubjectPrefix+">"); len(got) != 0 {
				t.Fatalf("%d profile submission(s), the first on %s; want none", len(got), got[0].subject)
			}
		})
	}
}
