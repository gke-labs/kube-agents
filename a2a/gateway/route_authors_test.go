package gateway

import (
	"context"
	"slices"
	"sync"
	"testing"

	"github.com/gke-labs/kube-agents/a2a/capability"
	"github.com/gke-labs/kube-agents/a2a/lib"
)

// routeAuthorsSeen is one call of the route functions, as routeAuthorsHook
// reports it.
type routeAuthorsSeen struct {
	addressee, kind string
	authors         routeAuthors
}

// routeAuthorsRecorder keeps every call the hook reports.
type routeAuthorsRecorder struct {
	mu   sync.Mutex
	seen []routeAuthorsSeen
}

func recordRouteAuthors(g *Gateway) *routeAuthorsRecorder {
	rr := &routeAuthorsRecorder{}
	g.routeAuthorsHook = func(addressee, kind string, authors routeAuthors) {
		rr.mu.Lock()
		defer rr.mu.Unlock()
		rr.seen = append(rr.seen, routeAuthorsSeen{addressee: addressee, kind: kind, authors: authors})
	}
	return rr
}

// asked is the routes asked for as kind. A delegating profile's submission
// also asks for a child route of each profile it probes for its delegate
// list (profileDelegateTargets), so a top-level task's own route is told
// apart by its kind.
func (rr *routeAuthorsRecorder) asked(kind string) []routeAuthorsSeen {
	rr.mu.Lock()
	defer rr.mu.Unlock()
	var got []routeAuthorsSeen
	for _, s := range rr.seen {
		if s.kind == kind {
			got = append(got, s)
		}
	}
	return got
}

// only is the authors of the one route asked for as kind, which must be for
// addressee.
func (rr *routeAuthorsRecorder) only(t *testing.T, addressee, kind string) routeAuthors {
	t.Helper()
	got := rr.asked(kind)
	if len(got) != 1 || got[0].addressee != addressee {
		t.Fatalf("routes asked for as %s = %+v, want one, for %s", kind, got, addressee)
	}
	return got[0].authors
}

func sameRouteAuthors(a, b routeAuthors) bool {
	return slices.Equal(a.Authors, b.Authors) && a.Unknown == b.Unknown && a.Approximate == b.Approximate
}

// A turn addressed to a profile is routed for delegateAuthors' three results:
// the authors on the conversation's record and the turn's requester, with
// the unknown and approximate marks as the record gives them.
func TestAProfileTurnsRouteGetsItsAuthors(t *testing.T) {
	t.Parallel()
	turnRequester := TaskRequester{Backend: rigRequester.Backend, Subject: rigRequester.Subject}
	earlier := TaskRequester{Backend: "discord", Subject: "an-earlier-author"}
	cases := []struct {
		name string
		rec  *SessionRecord
		want routeAuthors
	}{
		{"a new conversation", nil,
			routeAuthors{Authors: []TaskRequester{turnRequester}, Approximate: true}},
		{"an earlier task whose steer authors overflowed",
			&SessionRecord{ContextID: "ctx-overflow", Kind: "dm",
				Tasks: []TaskRef{{ID: "t-0", Requester: &earlier, SteerAuthorsOverflow: true}}},
			routeAuthors{Authors: []TaskRequester{earlier, turnRequester}, Unknown: true, Approximate: true}},
		{"a session's own author set",
			&SessionRecord{ContextID: "ctx-session", Kind: "dm", BusSession: "s-1", SessionAuthorsFor: "s-1",
				SessionAuthors: []TaskRequester{earlier}},
			routeAuthors{Authors: []TaskRequester{earlier, turnRequester}}},
	}
	for i, tc := range cases {
		t.Run(tc.name, func(t *testing.T) {
			r := startProfileRig(t)
			rr := recordRouteAuthors(r.g)
			conv := "discord:1/route-authors-" + string(rune('a'+i))
			if tc.rec != nil {
				tc.rec.Key = conv
				if err := r.g.reg.Put(context.Background(), tc.rec); err != nil {
					t.Fatal(err)
				}
			}
			r.adapter.inbox <- profileTurn(conv, "cluster", targetParams("p1", "us-east1", "prod"))
			waitFor(t, "the turn's route", func() bool { return len(rr.asked(lib.SubmitKindTop)) > 0 })
			if got := rr.only(t, "cluster", lib.SubmitKindTop); !sameRouteAuthors(got, tc.want) {
				t.Fatalf("authors = %+v, want %+v", got, tc.want)
			}
		})
	}
}

// A session's delegation to a profile is routed for delegateAuthors' three
// results too, read from the conversation's record for the parent's
// requester.
func TestASessionsDelegationsRouteGetsItsAuthors(t *testing.T) {
	t.Parallel()
	earlier := TaskRequester{Backend: "discord", Subject: "an-earlier-author"}
	requester := TaskRequester{Backend: "discord", Subject: "the-requester"}
	cases := []struct {
		name string
		rec  *SessionRecord
		want routeAuthors
	}{
		{"an earlier task on the record",
			&SessionRecord{Tasks: []TaskRef{{ID: "t-0", Requester: &earlier}}},
			routeAuthors{Authors: []TaskRequester{earlier, requester}, Approximate: true}},
		{"an earlier task whose steer authors overflowed",
			&SessionRecord{Tasks: []TaskRef{{ID: "t-0", Requester: &earlier, SteerAuthorsOverflow: true}}},
			routeAuthors{Authors: []TaskRequester{earlier, requester}, Unknown: true, Approximate: true}},
		{"the session's own author set",
			&SessionRecord{BusSession: "s-1", SessionAuthorsFor: "s-1", SessionAuthors: []TaskRequester{earlier}},
			routeAuthors{Authors: []TaskRequester{earlier, requester}}},
	}
	for _, tc := range cases {
		t.Run(tc.name, func(t *testing.T) {
			r := startProfileRig(t)
			rr := recordRouteAuthors(r.g)
			parent := TaskRef{ID: "t-1", Tier: string(capability.TierRead), Requester: &requester}
			entry := lib.DelegateTask{Addressee: "cluster", Parameters: targetParams("p1", "us-east1", "dev")}

			route, no := r.g.delegateEntryCheck(tc.rec, parent, false, entry, true)
			if no != nil || route == nil || route.Profile != "cluster" {
				t.Fatalf("route %+v, refusal %+v; want the cluster profile's route", route, no)
			}
			if got := rr.only(t, "cluster", lib.SubmitKindChild); !sameRouteAuthors(got, tc.want) {
				t.Fatalf("authors = %+v, want %+v", got, tc.want)
			}
		})
	}
}

// A profile parent's child has no author of its own, and its route gets
// none, whoever is on the record.
func TestAProfileParentsDelegationsRouteGetsNoAuthors(t *testing.T) {
	t.Parallel()
	r := startProfileRig(t)
	rr := recordRouteAuthors(r.g)
	requester := TaskRequester{Backend: "discord", Subject: "the-requester"}
	rec := &SessionRecord{Tasks: []TaskRef{{ID: "t-0", Requester: &requester}}}
	parent := TaskRef{ID: "t-0", Addressee: "prod-east", Tier: string(capability.TierRead), Requester: &requester}
	entry := lib.DelegateTask{Addressee: "cluster", Parameters: targetParams("p1", "us-east1", "dev")}

	r.g.delegateEntryCheck(rec, parent, true, entry, true)
	if got := rr.only(t, "cluster", lib.SubmitKindChild); !sameRouteAuthors(got, routeAuthors{}) {
		t.Fatalf("authors = %+v, want none", got)
	}
}

// A schedule is no person: its run's route gets no author, a user schedule's
// with a creator and a built-in schedule's alike.
func TestATriggerRunsRouteGetsNoAuthors(t *testing.T) {
	t.Run("a user schedule", func(t *testing.T) {
		tr := startUserScheduleRig(t, true, nil)
		rr := recordRouteAuthors(tr.g)
		s := goodUserScheduleSubmit(tr, userScheduleCreator)
		if reply := tr.submit(t, "schedule", s); reply.Refused != nil || reply.TaskID == "" {
			t.Fatalf("reply = %+v", reply)
		}
		if got := rr.only(t, s.Profile, lib.SubmitKindTop); !sameRouteAuthors(got, routeAuthors{}) {
			t.Fatalf("authors = %+v, want none", got)
		}
	})
	t.Run("a built-in schedule", func(t *testing.T) {
		tr := startTriggerRig(t, nil)
		rr := recordRouteAuthors(tr.g)
		s := goodScheduleSubmit()
		if reply := tr.submit(t, "schedule", s); reply.Refused != nil || reply.TaskID == "" {
			t.Fatalf("reply = %+v", reply)
		}
		if got := rr.only(t, s.Profile, lib.SubmitKindTop); !sameRouteAuthors(got, routeAuthors{}) {
			t.Fatalf("authors = %+v, want none", got)
		}
	})
}
