package controller

import (
	"context"
	"errors"
	"fmt"
	"strings"
	"testing"
	"time"

	corev1 "k8s.io/api/core/v1"
	apierrors "k8s.io/apimachinery/pkg/api/errors"
	metav1 "k8s.io/apimachinery/pkg/apis/meta/v1"

	agentv1alpha1 "github.com/gke-labs/kube-agents/k8s-operator/api/v1alpha1"
)

func mustZone(t *testing.T, name string) *time.Location {
	t.Helper()
	loc, err := time.LoadLocation(name)
	if err != nil {
		t.Fatalf("LoadLocation(%s): %v", name, err)
	}
	return loc
}

func fireWalk(t *testing.T, expr, tz string, from time.Time, n int) []string {
	t.Helper()
	s, err := parseAgentScheduleIn(expr, tz)
	if err != nil {
		t.Fatalf("parseAgentScheduleIn(%q, %q): %v", expr, tz, err)
	}
	out := make([]string, 0, n)
	cur := from
	for range n {
		cur = s.Next(cur)
		if cur.IsZero() {
			t.Fatalf("%q in %s: no next fire after %d", expr, tz, len(out))
		}
		out = append(out, cur.UTC().Format("01-02 15:04Z"))
	}
	return out
}

func equalStrings(a, b []string) bool {
	if len(a) != len(b) {
		return false
	}
	for i := range a {
		if a[i] != b[i] {
			return false
		}
	}
	return true
}

// The fire times across both 2026 DST changes in America/New_York are the
// ones Hermes v2026.9.14's scheduler computes (cron/jobs.py compute_next_run,
// croniter 6.0.0), run in a scratch venv: a time the spring change skips
// fires as far past the gap as it was into it (02:30 at 03:30), a time the
// autumn change repeats fires once at its first occurrence, and an hourly
// job skips the repeated hour. A migrated job fires when Hermes fired it.
func TestAZonedScheduleFiresWhenHermesDid(t *testing.T) {
	ny := mustZone(t, "America/New_York")
	cases := []struct {
		expr string
		from time.Time
		want []string
	}{
		{"30 2 * * *", time.Date(2026, 3, 6, 12, 0, 0, 0, ny), []string{"03-07 07:30Z", "03-08 07:30Z", "03-09 06:30Z"}},
		{"30 1 * * *", time.Date(2026, 10, 30, 12, 0, 0, 0, ny), []string{"10-31 05:30Z", "11-01 05:30Z", "11-02 06:30Z"}},
		{"0 * * * *", time.Date(2026, 11, 1, 0, 30, 0, 0, ny), []string{"11-01 05:00Z", "11-01 07:00Z", "11-01 08:00Z"}},
		{"0 * * * *", time.Date(2026, 3, 8, 0, 30, 0, 0, ny), []string{"03-08 06:00Z", "03-08 07:00Z", "03-08 08:00Z"}},
		{"*/30 * * * *", time.Date(2026, 3, 8, 1, 15, 0, 0, ny), []string{"03-08 06:30Z", "03-08 07:00Z", "03-08 07:30Z", "03-08 08:00Z"}},
	}
	for _, tc := range cases {
		if got := fireWalk(t, tc.expr, "America/New_York", tc.from, len(tc.want)); !equalStrings(got, tc.want) {
			t.Errorf("%q from %s: fires %v, want %v", tc.expr, tc.from, got, tc.want)
		}
	}
}

// Next is the first fire strictly after its argument, whatever that is: a
// moment inside the repeated hour doesn't fire its first occurrence again,
// and a moment after the gap's end but before a moved slot still gets it.
func TestAZonedScheduleNextFromInsideATransition(t *testing.T) {
	ny := mustZone(t, "America/New_York")
	// 01:10 EST on 1 November 2026, the second 01:10: 01:30 has fired at 01:30 EDT.
	second := time.Date(2026, 11, 1, 6, 10, 0, 0, time.UTC)
	if got := fireWalk(t, "30 1 * * *", "America/New_York", second, 1); got[0] != "11-02 06:30Z" {
		t.Errorf("from the second 01:10: %v, want 11-02 06:30Z", got)
	}
	// 03:10 EDT on 8 March 2026: 02:30 is moved to 03:30, still ahead.
	after := time.Date(2026, 3, 8, 3, 10, 0, 0, ny)
	if got := fireWalk(t, "30 2 * * *", "America/New_York", after, 1); got[0] != "03-08 07:30Z" {
		t.Errorf("from 03:10 EDT: %v, want 03-08 07:30Z", got)
	}
}

// Every listed local time fires once a day across a DST change of half an
// hour (Lord Howe Island) and one at midnight (Santiago, where 00:00 is
// skipped): a skipped time fires as far past the gap as it was into it.
func TestAZonedScheduleAcrossOddTransitions(t *testing.T) {
	lh := mustZone(t, "Australia/Lord_Howe")
	// 4 October 2026: 02:00 becomes 02:30, so 02:15 fires at 02:45 (+11:00).
	got := fireWalk(t, "15 2 * * *", "Australia/Lord_Howe", time.Date(2026, 10, 3, 12, 0, 0, 0, lh), 2)
	if want := []string{"10-03 15:45Z", "10-04 15:15Z"}; !equalStrings(got, want) {
		t.Errorf("Lord Howe spring: %v, want %v", got, want)
	}
	// 5 April 2026: 02:00 becomes 01:30, so 01:45 fires once, at +11:00.
	got = fireWalk(t, "45 1 * * *", "Australia/Lord_Howe", time.Date(2026, 4, 4, 12, 0, 0, 0, lh), 2)
	if want := []string{"04-04 14:45Z", "04-05 15:15Z"}; !equalStrings(got, want) {
		t.Errorf("Lord Howe autumn: %v, want %v", got, want)
	}
	scl := mustZone(t, "America/Santiago")
	// 6 September 2026: 00:00 becomes 01:00, so midnight fires at 01:00 (-03:00).
	got = fireWalk(t, "0 0 * * *", "America/Santiago", time.Date(2026, 9, 5, 12, 0, 0, 0, scl), 2)
	if want := []string{"09-06 04:00Z", "09-07 03:00Z"}; !equalStrings(got, want) {
		t.Errorf("Santiago midnight: %v, want %v", got, want)
	}
}

// No time zone, or UTC spelled out, is today's UTC read exactly; Local and
// a name the time zone database lacks are refused, the latter as
// errUnknownTimeZone.
func TestParseAgentScheduleInZones(t *testing.T) {
	from := time.Date(2026, 3, 8, 0, 0, 0, 0, time.UTC)
	utc, err := parseAgentSchedule("30 2 * * *")
	if err != nil {
		t.Fatal(err)
	}
	for _, tz := range []string{"", "UTC"} {
		s, err := parseAgentScheduleIn("30 2 * * *", tz)
		if err != nil {
			t.Fatalf("%q: %v", tz, err)
		}
		if got, want := s.Next(from), utc.Next(from); !got.Equal(want) {
			t.Errorf("%q: next %s, want UTC's %s", tz, got, want)
		}
	}
	if _, err := parseAgentScheduleIn("30 2 * * *", "Local"); err == nil {
		t.Error("Local was accepted")
	}
	if _, err := parseAgentScheduleIn("30 2 * * *", "Nowhere/Atlantis"); !errors.Is(err, errUnknownTimeZone) {
		t.Errorf("an unknown zone: %v, want errUnknownTimeZone", err)
	}
	if _, err := parseAgentScheduleIn("TZ=Europe/Paris 30 2 * * *", "Europe/Paris"); err == nil {
		t.Error("a TZ= prefix was accepted beside the field")
	}
	// A zone never moves a schedule that matches no date into one that does.
	s, err := parseAgentScheduleIn("0 0 30 2 *", "Europe/Paris")
	if err != nil {
		t.Fatal(err)
	}
	if !s.Next(from).IsZero() {
		t.Error("30 February fires in Europe/Paris")
	}
}

// A built-in schedule takes no time zone, a zone the database lacks reads
// UnknownTimeZone, and Local is refused; none of them fires.
func TestAZonedScheduleTheReconcilerRefuses(t *testing.T) {
	for _, tc := range []struct {
		name   string
		mutate func(*agentv1alpha1.AgentSchedule)
		reason string
	}{
		{"a built-in with a zone", func(s *agentv1alpha1.AgentSchedule) { s.Spec.TimeZone = "Europe/Paris" }, agentScheduleReasonInvalidSchedule},
		{"an unknown zone", func(s *agentv1alpha1.AgentSchedule) { s.Spec.TimeZone = "Nowhere/Atlantis" }, agentScheduleReasonUnknownTimeZone},
		{"Local", func(s *agentv1alpha1.AgentSchedule) { s.Spec.TimeZone = "Local" }, agentScheduleReasonInvalidSchedule},
	} {
		t.Run(tc.name, func(t *testing.T) {
			f := newScheduleFixture(t, tc.mutate)
			f.at(t, hourAt(1, 0))
			f.at(t, hourAt(2, 0))
			c := acceptedOf(t, f)
			if len(f.gw.sends) != 0 || c == nil || c.Status != metav1.ConditionFalse || c.Reason != tc.reason {
				t.Fatalf("sends = %v, Accepted = %+v; want none and reason %s", f.gw.sends, c, tc.reason)
			}
		})
	}
	// UTC spelled out is the same as unset on a built-in.
	f := newScheduleFixture(t, func(s *agentv1alpha1.AgentSchedule) { s.Spec.TimeZone = "UTC" })
	f.at(t, hourAt(0, 45))
	if c := acceptedOf(t, f); c == nil || c.Status != metav1.ConditionTrue {
		t.Fatalf("a built-in with UTC spelled out: Accepted = %+v", c)
	}
}

// A migrated job held for its Hermes time zone is admitted (ScheduleValid,
// so it fires) once spec.timeZone names that zone, and held while it names
// another or none. The hold and #5625's yield gate read the one predicate,
// migratedWaitsForAdoption.
func TestAMigratedJobRunsInItsHermesTimeZone(t *testing.T) {
	for _, tc := range []struct {
		name, zone string
		admitted   bool
	}{
		{"its zone", "America/Toronto", true},
		{"another zone", "Europe/Paris", false},
		{"no zone", "", false},
	} {
		t.Run(tc.name, func(t *testing.T) {
			f := newScheduleFixture(t, func(s *agentv1alpha1.AgentSchedule) {
				migratedMut(s)
				s.Annotations[MigratedTimezoneAnnotation] = "America/Toronto"
				s.Spec.TimeZone = tc.zone
			})
			f.at(t, hourAt(0, 45))
			c := acceptedOf(t, f)
			why := migratedWaitsForAdoption(f.get(t))
			if tc.admitted {
				if why != "" || c == nil || c.Reason != agentScheduleReasonValid || !strings.Contains(c.Message, "migrated") {
					t.Fatalf("waits = %q, Accepted = %+v; want admitted as migrated", why, c)
				}
				return
			}
			if why != MigratedNonUTCReason || c == nil || c.Reason != agentScheduleReasonNeedsAdoption || !strings.Contains(c.Message, MigratedNonUTCReason) {
				t.Fatalf("waits = %q, Accepted = %+v; want held for its zone", why, c)
			}
		})
	}
	// The other waits still apply once the zone matches.
	f := newScheduleFixture(t, func(s *agentv1alpha1.AgentSchedule) {
		migratedMut(s)
		s.Annotations[MigratedTimezoneAnnotation] = "America/Toronto"
		s.Annotations[MigratedPausedAnnotation] = "true"
		s.Spec.TimeZone = "America/Toronto"
	})
	if why := migratedWaitsForAdoption(f.get(t)); why == "" || why == MigratedNonUTCReason {
		t.Fatalf("a paused job in its zone: waits = %q, want the paused wait", why)
	}
}

// The floor is a property of the expression on the wall clock: a zoned
// schedule's answer is its expression's, and it doesn't take the cache's
// place for that expression.
func TestTheFloorWalksTheWallClock(t *testing.T) {
	expr := "58 1 * * *"
	z, err := parseAgentScheduleIn(expr, "America/New_York")
	if err != nil {
		t.Fatal(err)
	}
	utc, _ := parseAgentSchedule(expr)
	shortestIntervalCache.Delete(expr)
	if got, want := shortestFireInterval(expr, z), shortestFireInterval(expr, utc); got != want || want != 24*time.Hour {
		t.Fatalf("zoned %s, UTC %s; want both 24h", got, want)
	}
}

// The next slot is recomputed when the expression or the zone differs from
// the one it was computed from; UTC spelled out and unset are one zone.
func TestTheNextSlotFollowsAZoneChange(t *testing.T) {
	for _, tc := range []struct {
		specZone, statusZone string
		stale                bool
	}{
		{"", "", false},
		{"UTC", "", false},
		{"", "UTC", false},
		{"Europe/Paris", "Europe/Paris", false},
		{"Europe/Paris", "", true},
		{"", "Europe/Paris", true},
		{"Europe/Paris", "Asia/Tokyo", true},
	} {
		s := &agentv1alpha1.AgentSchedule{}
		s.Spec.Schedule, s.Status.Schedule = "0 * * * *", "0 * * * *"
		s.Spec.TimeZone, s.Status.TimeZone = tc.specZone, tc.statusZone
		if got := nextSlotFromAnotherSchedule(s); got != tc.stale {
			t.Errorf("spec %q, status %q: stale = %v, want %v", tc.specZone, tc.statusZone, got, tc.stale)
		}
	}
	s := &agentv1alpha1.AgentSchedule{}
	s.Spec.Schedule, s.Status.Schedule = "0 * * * *", "*/5 * * * *"
	if !nextSlotFromAnotherSchedule(s) {
		t.Error("a new expression isn't stale")
	}
}

// syncNextSlot records the zone the next slot was computed in, so a zoned
// schedule's next slot stays put from one pass to the next and moves only
// when the expression or the zone changes.
func TestSyncNextSlotRecordsTheZone(t *testing.T) {
	s := &agentv1alpha1.AgentSchedule{}
	s.Spec.Schedule, s.Spec.TimeZone = "0 9 * * *", "Europe/Paris"
	cs, err := parseAgentScheduleIn(s.Spec.Schedule, s.Spec.TimeZone)
	if err != nil {
		t.Fatal(err)
	}
	start := time.Date(2026, 6, 1, 0, 0, 0, 0, time.UTC)
	s.Status.Schedule = s.Spec.Schedule // computed in UTC by an operator before the zone was set
	s.Status.NextScheduleTime = ptrTime(time.Date(2026, 6, 1, 9, 0, 0, 0, time.UTC))
	syncNextSlot(s, cs, start)
	want := time.Date(2026, 6, 1, 7, 0, 0, 0, time.UTC) // 09:00 CEST
	if got := s.Status.NextScheduleTime.UTC(); !got.Equal(want) || s.Status.TimeZone != "Europe/Paris" {
		t.Fatalf("next %s in %q, want %s in Europe/Paris", got, s.Status.TimeZone, want)
	}
	syncNextSlot(s, cs, start.Add(3*time.Hour))
	if got := s.Status.NextScheduleTime.UTC(); !got.Equal(want) {
		t.Fatalf("a second pass moved the next slot to %s", got)
	}
}

// A slot a date-line change moves by a day is found from inside the moved
// range: Samoa skipped 30 December 2011.
func TestAZonedScheduleAcrossADateLineChange(t *testing.T) {
	apia := mustZone(t, "Pacific/Apia")
	got := fireWalk(t, "0 9 30 12 *", "Pacific/Apia", time.Date(2011, 12, 31, 6, 0, 0, 0, apia), 1)
	if want := "12-30 19:00Z"; got[0] != want {
		t.Fatalf("from 31 December 06:00: %v, want %s (09:00 on 31 December, +14:00)", got, want)
	}
}

// The UTC aliases read as UTC, like UTC and unset.
func TestTheUTCAliasesAreUTC(t *testing.T) {
	for _, tz := range []string{"Etc/UTC", "UCT", "Zulu", "Etc/Zulu", "Universal", "Etc/Universal", "Etc/UCT"} {
		if scheduleZone(tz) != "" {
			t.Errorf("%s isn't read as UTC", tz)
		}
		if _, ok := mustParse(t, "0 9 * * *", tz).(zonedSchedule); ok {
			t.Errorf("%s parses as a zoned schedule", tz)
		}
	}
}

func mustParse(t *testing.T, expr, tz string) interface{ Next(time.Time) time.Time } {
	t.Helper()
	s, err := parseAgentScheduleIn(expr, tz)
	if err != nil {
		t.Fatalf("parseAgentScheduleIn(%q, %q): %v", expr, tz, err)
	}
	return s
}

// The cap counts a migrated schedule admitted in its zone, and not one whose
// zone the database lacks.
func TestTheCapCountsAZonedScheduleOnlyWhenItsZoneLoads(t *testing.T) {
	for _, tc := range []struct {
		zone   string
		reason string
	}{
		{"America/Toronto", agentScheduleReasonUserLimitExceeded},
		{"Nowhere/Atlantis", agentScheduleReasonUserDeferred},
	} {
		t.Run(tc.zone, func(t *testing.T) {
			g, mk := capFixture(t)
			// A migrated run must name a cluster (migratedClusterProblem).
			pinFixtureProfile(t, g)
			for i := range 31 {
				mk(fmt.Sprintf("u%02d", i), "kubeagents-system", scheduleCreated.Add(time.Duration(i)*time.Minute), nil)
			}
			mk("m-zoned", "kubeagents-system", scheduleCreated.Add(-time.Minute), func(s *agentv1alpha1.AgentSchedule) {
				migratedMut(s)
				s.Annotations[MigratedTimezoneAnnotation] = tc.zone
				s.Spec.TimeZone = tc.zone
			})
			g.at(t, hourAt(1, 45))
			if cond := acceptedOf(t, g); cond == nil || cond.Reason != tc.reason {
				t.Fatalf("Accepted = %+v, want %s", cond, tc.reason)
			}
		})
	}
}

// The API server takes an IANA name of any depth and refuses one that isn't
// shaped like one.
func TestAgentScheduleTimeZoneShapeEnvtest(t *testing.T) {
	cl, _ := startEnvtest(t)
	ctx := context.Background()
	if err := cl.Create(ctx, &corev1.Namespace{ObjectMeta: metav1.ObjectMeta{Name: "kubeagents-system"}}); err != nil {
		t.Fatal(err)
	}
	n := 0
	mk := func(tz string) *agentv1alpha1.AgentSchedule {
		n++
		return &agentv1alpha1.AgentSchedule{
			ObjectMeta: metav1.ObjectMeta{Name: fmt.Sprintf("tz-%d", n), Namespace: "kubeagents-system"},
			Spec: agentv1alpha1.AgentScheduleSpec{Schedule: "0 9 * * *", TimeZone: tz,
				ProfileRef: agentv1alpha1.AgentScheduleProfileRef{Name: "helpers"}, Prompt: "Check."},
		}
	}
	for _, tz := range []string{"Europe/Paris", "America/Argentina/Buenos_Aires", "Etc/GMT+5", "GMT0", "UTC"} {
		if err := cl.Create(ctx, mk(tz)); err != nil {
			t.Errorf("%q: create = %v, want accepted", tz, err)
		}
	}
	for _, tz := range []string{"Europe/../etc/passwd", "/etc/localtime", "Europe Paris", "Europe/", "9Zone", strings.Repeat("A", 65)} {
		if err := cl.Create(ctx, mk(tz)); err == nil || !apierrors.IsInvalid(err) {
			t.Errorf("%q: create = %v, want refused as invalid", tz, err)
		}
	}
}
