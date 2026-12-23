/*
Copyright 2026.

Licensed under the Apache License, Version 2.0 (the "License");
you may not use this file except in compliance with the License.
You may obtain a copy of the License at

    http://www.apache.org/licenses/LICENSE-2.0

Unless required by applicable law or agreed to in writing, software
distributed under the License is distributed on an "AS IS" BASIS,
WITHOUT WARRANTIES OR CONDITIONS OF ANY KIND, either express or implied.
See the License for the specific language governing permissions and
limitations under the License.
*/

package alertwebhook

import (
	"crypto/sha256"
	"encoding/hex"
	"errors"
	"math"
	"os"
	"path/filepath"
	"regexp"
	"strconv"
	"strings"
	"sync"
	"testing"
	"time"
)

// Each name and each value below is made up. No test reads the clock: each
// call gets its time.

const (
	incidentTestSender  = "example-sender"
	incidentTestProject = "example-project"
	incidentTestCluster = "example-cluster"
	incidentTestZone    = "us-central1"
)

var (
	incidentT0          = time.Date(2026, 11, 26, 10, 0, 0, 0, time.UTC)
	errIncidentTestFail = errors.New("the state failed")
)

// incidentMemory is an IncidentState in memory, for the tests only.
type incidentMemory struct {
	mu     sync.Mutex
	values map[string]incidentMemoryValue
}

type incidentMemoryValue struct {
	value string
	end   time.Time
}

func newIncidentMemory() *incidentMemory {
	return &incidentMemory{values: map[string]incidentMemoryValue{}}
}

func (m *incidentMemory) Get(key string, now time.Time) (string, bool, error) {
	m.mu.Lock()
	defer m.mu.Unlock()
	v, ok := m.values[key]
	if !ok || !v.end.After(now) {
		return "", false, nil
	}
	return v.value, true, nil
}

func (m *incidentMemory) Put(key, value string, end time.Time) error {
	m.mu.Lock()
	defer m.mu.Unlock()
	m.values[key] = incidentMemoryValue{value: value, end: end}
	return nil
}

func (m *incidentMemory) Delete(key string, now time.Time) (bool, error) {
	m.mu.Lock()
	defer m.mu.Unlock()
	v, ok := m.values[key]
	delete(m.values, key)
	return ok && v.end.After(now), nil
}

func (m *incidentMemory) Add(key string, limit int, now, end time.Time) (bool, error) {
	m.mu.Lock()
	defer m.mu.Unlock()
	count := 0
	if v, ok := m.values[key]; ok && v.end.After(now) {
		count, _ = strconv.Atoi(v.value)
		end = v.end
	}
	if count >= limit {
		return false, nil
	}
	m.values[key] = incidentMemoryValue{value: strconv.Itoa(count + 1), end: end}
	return true, nil
}

// incidentFailingState gives the error of the test on its call number
// failAt, and each other call to inner.
type incidentFailingState struct {
	inner  IncidentState
	failAt int
	calls  int
}

func (f *incidentFailingState) fails() bool {
	f.calls++
	return f.calls == f.failAt
}

func (f *incidentFailingState) Get(key string, now time.Time) (string, bool, error) {
	if f.fails() {
		return "", false, errIncidentTestFail
	}
	return f.inner.Get(key, now)
}

func (f *incidentFailingState) Put(key, value string, end time.Time) error {
	if f.fails() {
		return errIncidentTestFail
	}
	return f.inner.Put(key, value, end)
}

func (f *incidentFailingState) Delete(key string, now time.Time) (bool, error) {
	if f.fails() {
		return false, errIncidentTestFail
	}
	return f.inner.Delete(key, now)
}

func (f *incidentFailingState) Add(key string, limit int, now, end time.Time) (bool, error) {
	if f.fails() {
		return false, errIncidentTestFail
	}
	return f.inner.Add(key, limit, now, end)
}

// incidentTestSenderRules is a sender with one cluster, the cap 100, the
// fold time 3600 and no settle time, with the changes of edit.
func incidentTestSenderRules(edit func(*IncidentSender)) IncidentSender {
	sender := IncidentSender{
		Name:          incidentTestSender,
		Clusters:      []IncidentCluster{{Project: incidentTestProject, Location: incidentTestZone, Name: incidentTestCluster}},
		MaxRunsPerDay: 100,
		FoldSeconds:   3600,
	}
	if edit != nil {
		edit(&sender)
	}
	return sender
}

func newIncidentTestRules(t *testing.T, edit func(*IncidentSender)) *IncidentRules {
	t.Helper()
	rules, err := NewIncidentRules(incidentTestSenderRules(edit), newIncidentMemory())
	if err != nil {
		t.Fatalf("NewIncidentRules: %v", err)
	}
	return rules
}

// incidentAlert is a firing warning of the sender for the cluster of the
// tests, with the changes of edit.
func incidentAlert(dedupeID string, edit func(*Alert)) Alert {
	a := Alert{
		Sender:   incidentTestSender,
		State:    StateFiring,
		DedupeID: dedupeID,
		Severity: SeverityWarning,
		Target:   Target{Cluster: incidentTestCluster},
	}
	if edit != nil {
		edit(&a)
	}
	return a
}

// incidentPodAlert is an alert for one pod of the Deployment `checkout` in
// the namespace `shop`.
func incidentPodAlert(dedupeID, podSuffix string) Alert {
	return incidentAlert(dedupeID, func(a *Alert) {
		a.Target.Namespace = "shop"
		a.Target.Pod = "checkout-7d9f8c6b54-" + podSuffix
	})
}

func incidentDecide(t *testing.T, rules *IncidentRules, a Alert, now time.Time) IncidentDecision {
	t.Helper()
	d, err := rules.Decide(a, now)
	if err != nil {
		t.Fatalf("Decide(%s): %v", a.DedupeID, err)
	}
	return d
}

func incidentWantAction(t *testing.T, d IncidentDecision, want IncidentAction) {
	t.Helper()
	if d.Action != want {
		t.Fatalf("the action is %q, want %q (decision %+v)", d.Action, want, d)
	}
}

// The key has the form that the design gives, and the trigger ingress takes
// its token: a change of the formula changes each key of an install.
func TestIncidentKeyNamesOneEpisode(t *testing.T) {
	key := IncidentKey(incidentTestSender, "example-episode-1")
	digest := sha256.Sum256([]byte("14:example-sender17:example-episode-1"))
	if want := "alert-webhook/example-sender/" + hex.EncodeToString(digest[:]); key != want {
		t.Errorf("the key is %q, want %q", key, want)
	}
	token := strings.TrimPrefix(key, "alert-webhook/example-sender/")
	// The token rule and the key limit of the trigger ingress
	// (a2a/lib/trigger_submit.go): letters, digits, '.', '_' and '-', and
	// 512 bytes for the key.
	if !regexp.MustCompile(`^[A-Za-z0-9._-]+$`).MatchString(token) {
		t.Errorf("the token %q has a character that the trigger ingress refuses", token)
	}
	if longest := IncidentKey(strings.Repeat("s", MaxSenderLen), strings.Repeat("d", MaxDedupeIDRunes)); len(longest) > 512 {
		t.Errorf("the longest key has %d bytes, over 512", len(longest))
	}
	if again := IncidentKey(incidentTestSender, "example-episode-1"); again != key {
		t.Errorf("one episode has two keys: %q and %q", key, again)
	}
	if other := IncidentKey(incidentTestSender, "example-episode-2"); other == key {
		t.Errorf("two episodes have one key")
	}
	if other := IncidentKey("other-sender", "example-episode-1"); strings.HasSuffix(other, token) {
		t.Errorf("two senders have one token for one dedupeId")
	}
	// The parts of a digest do not run into each other.
	if incidentDigest("ab", "c") == incidentDigest("a", "bc") || incidentDigest("ab", "c") == incidentDigest("abc") {
		t.Errorf("two lists of parts with one joined text have one digest")
	}
}

// A configuration that the rules cannot follow is an error at the start,
// not a wrong decision later.
func TestIncidentSenderValidate(t *testing.T) {
	if err := incidentTestSenderRules(nil).Validate(); err != nil {
		t.Fatalf("the sender of the tests: %v", err)
	}
	if err := incidentTestSenderRules(func(s *IncidentSender) { s.FoldSeconds, s.SettleSeconds, s.MaxRunsPerDay = 0, 0, 1 }).Validate(); err != nil {
		t.Errorf("the smallest values: %v", err)
	}
	// The largest count of seconds that a duration holds is taken, and a
	// fold of that time is one: its anchor ends behind now.
	largest := int(math.MaxInt64 / int64(time.Second))
	long, err := NewIncidentRules(incidentTestSenderRules(func(s *IncidentSender) { s.FoldSeconds, s.SettleSeconds = largest, largest }), newIncidentMemory())
	if err != nil {
		t.Fatalf("the largest values: %v", err)
	}
	incidentWantAction(t, incidentDecide(t, long, incidentPodAlert("p1", "abcde"), incidentT0), IncidentHold)
	incidentWantAction(t, incidentDecide(t, long, incidentPodAlert("p1", "abcde"), incidentT0.Add(time.Hour)), IncidentHeld)
	bad := map[string]func(*IncidentSender){
		"a name that is no label": func(s *IncidentSender) { s.Name = "Example Sender" },
		"a name of 41 characters": func(s *IncidentSender) { s.Name = strings.Repeat("s", MaxSenderLen+1) },
		"no cap":                  func(s *IncidentSender) { s.MaxRunsPerDay = 0 },
		"a fold time below 0":     func(s *IncidentSender) { s.FoldSeconds = -1 },
		"a settle time below 0":   func(s *IncidentSender) { s.SettleSeconds = -1 },
		"a fold time above a duration": func(s *IncidentSender) {
			s.FoldSeconds = int(math.MaxInt64/int64(time.Second)) + 1
		},
		"a settle time above a duration": func(s *IncidentSender) {
			s.SettleSeconds = int(math.MaxInt64/int64(time.Second)) + 1
		},
		"a cluster with no project":  func(s *IncidentSender) { s.Clusters[0].Project = "" },
		"a cluster with no location": func(s *IncidentSender) { s.Clusters[0].Location = "" },
		"a cluster with no name":     func(s *IncidentSender) { s.Clusters[0].Name = "" },
		"one cluster two times":      func(s *IncidentSender) { s.Clusters = append(s.Clusters, s.Clusters[0]) },
		"the same, behind a good one": func(s *IncidentSender) {
			s.Clusters = append(s.Clusters, IncidentCluster{"p", "l", "n"}, s.Clusters[0])
		},
	}
	for name, edit := range bad {
		sender := incidentTestSenderRules(edit)
		if err := sender.Validate(); err == nil {
			t.Errorf("%s: no error", name)
		}
		if _, err := NewIncidentRules(sender, newIncidentMemory()); err == nil {
			t.Errorf("%s: NewIncidentRules gives no error", name)
		}
	}
	if _, err := NewIncidentRules(incidentTestSenderRules(nil), nil); err == nil {
		t.Errorf("rules with no state: no error")
	}
	// The rules keep their own list: a later change of the caller's list
	// does not change the list of the rules.
	sender := incidentTestSenderRules(nil)
	rules, err := NewIncidentRules(sender, newIncidentMemory())
	if err != nil {
		t.Fatalf("NewIncidentRules: %v", err)
	}
	sender.Clusters[0].Name = "another-cluster"
	incidentWantAction(t, incidentDecide(t, rules, incidentAlert("e1", nil), incidentT0), IncidentStart)
}

// An alert starts a run only for one cluster of the sender's list, and the
// run gets the three values of that entry.
func TestIncidentTheAlertSelectsOneClusterOfTheList(t *testing.T) {
	west := IncidentCluster{Project: incidentTestProject, Location: "us-west1", Name: "twin"}
	east := IncidentCluster{Project: "other-project", Location: "us-east1", Name: "twin"}
	only := IncidentCluster{Project: incidentTestProject, Location: incidentTestZone, Name: incidentTestCluster}
	cases := []struct {
		name   string
		target Target
		want   *IncidentCluster
	}{
		{"the name alone", Target{Cluster: incidentTestCluster}, &only},
		{"the name with its project and location", Target{Cluster: incidentTestCluster, Project: incidentTestProject, Location: incidentTestZone}, &only},
		{"no cluster", Target{Namespace: "shop", Workload: "checkout"}, nil},
		{"a cluster that is not in the list", Target{Cluster: "not-listed"}, nil},
		{"the name with another project", Target{Cluster: incidentTestCluster, Project: "other-project"}, nil},
		{"the name with another location", Target{Cluster: incidentTestCluster, Location: "us-east1"}, nil},
		{"a name that two entries have", Target{Cluster: "twin"}, nil},
		{"that name with the location of one entry", Target{Cluster: "twin", Location: "us-west1"}, &west},
		{"that name with the project of the other entry", Target{Cluster: "twin", Project: "other-project"}, &east},
	}
	for _, c := range cases {
		rules := newIncidentTestRules(t, func(s *IncidentSender) { s.Clusters = append(s.Clusters, west, east) })
		a := incidentAlert("e1", func(a *Alert) { a.Target = c.target })
		d := incidentDecide(t, rules, a, incidentT0)
		if d.Key != IncidentKey(incidentTestSender, "e1") {
			t.Errorf("%s: the key is %q", c.name, d.Key)
		}
		if c.want == nil {
			if d.Action != IncidentNoCluster {
				t.Errorf("%s: the action is %q, want %q", c.name, d.Action, IncidentNoCluster)
			}
			continue
		}
		if d.Action != IncidentStart || d.Cluster != *c.want {
			t.Errorf("%s: the decision is %q for %+v, want a start for %+v", c.name, d.Action, d.Cluster, *c.want)
		}
	}
}

// A repeat notice of an episode starts no second run, also before the first
// run has a task, and it names that task when there is one.
func TestIncidentARepeatOfAnEpisodeStartsNoRun(t *testing.T) {
	rules := newIncidentTestRules(t, nil)
	first := incidentDecide(t, rules, incidentAlert("e1", nil), incidentT0)
	incidentWantAction(t, first, IncidentStart)
	repeat := incidentDecide(t, rules, incidentAlert("e1", nil), incidentT0.Add(time.Second))
	incidentWantAction(t, repeat, IncidentRepeat)
	if repeat.Task != "" || repeat.Key != first.Key {
		t.Errorf("the repeat before the task: %+v", repeat)
	}
	if err := rules.Started(first, "task-1", incidentT0.Add(2*time.Second)); err != nil {
		t.Fatalf("Started: %v", err)
	}
	repeat = incidentDecide(t, rules, incidentAlert("e1", nil), incidentT0.Add(4*time.Hour))
	incidentWantAction(t, repeat, IncidentRepeat)
	if repeat.Task != "task-1" {
		t.Errorf("the repeat names the task %q, want task-1", repeat.Task)
	}
	incidentWantAction(t, incidentDecide(t, rules, incidentAlert("e2", nil), incidentT0.Add(4*time.Hour)), IncidentStart)
}

// The record of a run with a task ends 7 days behind the report of the
// task: a repeat notice behind that time is a start again (the design,
// "Limits").
func TestIncidentTheRecordOfARunEnds(t *testing.T) {
	rules := newIncidentTestRules(t, nil)
	first := incidentDecide(t, rules, incidentAlert("e1", nil), incidentT0)
	reported := incidentT0.Add(time.Minute)
	if err := rules.Started(first, "task-1", reported); err != nil {
		t.Fatalf("Started: %v", err)
	}
	week := 7 * 24 * time.Hour
	incidentWantAction(t, incidentDecide(t, rules, incidentAlert("e1", nil), reported.Add(week-time.Second)), IncidentRepeat)
	incidentWantAction(t, incidentDecide(t, rules, incidentAlert("e1", nil), reported.Add(week)), IncidentStart)
}

// A start that the caller never reports (no Started, no Abandoned) keeps
// its record for two hours. Then the next notice of the episode starts
// again, and the anchor of that start folds nothing more.
func TestIncidentAStartThatNobodyReportsEnds(t *testing.T) {
	rules := newIncidentTestRules(t, func(s *IncidentSender) { s.FoldSeconds = 4 * 3600 })
	incidentWantAction(t, incidentDecide(t, rules, incidentPodAlert("pod-1", "abcde"), incidentT0), IncidentStart)
	lastSecond := incidentT0.Add(2*time.Hour - time.Second)
	incidentWantAction(t, incidentDecide(t, rules, incidentPodAlert("pod-1", "abcde"), lastSecond), IncidentRepeat)
	incidentWantAction(t, incidentDecide(t, rules, incidentPodAlert("pod-2", "fghij"), lastSecond), IncidentFold)
	second := incidentDecide(t, rules, incidentPodAlert("pod-3", "klmno"), lastSecond.Add(time.Second))
	incidentWantAction(t, second, IncidentStart)
	// The first episode has no record now, and its workload has a new run.
	again := incidentDecide(t, rules, incidentPodAlert("pod-1", "abcde"), lastSecond.Add(time.Second))
	incidentWantAction(t, again, IncidentFold)
	if again.FoldedInto != second.Key {
		t.Errorf("the episode with no record folds into %q, want the new run", again.FoldedInto)
	}

	// A run with a task keeps its anchor for the whole fold time.
	rules = newIncidentTestRules(t, func(s *IncidentSender) { s.FoldSeconds = 4 * 3600 })
	first := incidentDecide(t, rules, incidentPodAlert("pod-1", "abcde"), incidentT0)
	if err := rules.Started(first, "task-1", incidentT0); err != nil {
		t.Fatalf("Started: %v", err)
	}
	incidentWantAction(t, incidentDecide(t, rules, incidentPodAlert("pod-2", "fghij"), incidentT0.Add(4*time.Hour-time.Second)), IncidentFold)
}

// The acceptance rule of the issue: a burst of alerts for the pods of one
// workload gives one run, also while that run has no task yet.
func TestIncidentABurstOnOneWorkloadStartsOneRun(t *testing.T) {
	rules := newIncidentTestRules(t, nil)
	first := incidentDecide(t, rules, incidentPodAlert("pod-1", "abcde"), incidentT0)
	incidentWantAction(t, first, IncidentStart)
	for i, suffix := range []string{"fghij", "klmno", "pqrst"} {
		d := incidentDecide(t, rules, incidentPodAlert("pod-"+suffix, suffix), incidentT0.Add(time.Duration(i)*time.Millisecond))
		incidentWantAction(t, d, IncidentFold)
		if d.FoldedInto != first.Key || d.Task != "" || d.Key != IncidentKey(incidentTestSender, "pod-"+suffix) {
			t.Errorf("the fold of the pod %s: %+v", suffix, d)
		}
	}
	if err := rules.Started(first, "task-1", incidentT0.Add(time.Second)); err != nil {
		t.Fatalf("Started: %v", err)
	}
	d := incidentDecide(t, rules, incidentPodAlert("pod-late", "uvwxy"), incidentT0.Add(time.Minute))
	incidentWantAction(t, d, IncidentFold)
	if d.Task != "task-1" || d.FoldedInto != first.Key {
		t.Errorf("the fold behind the task: %+v", d)
	}
}

// The same burst from many callers at one time gives one run too: the
// decisions of one sender do not run into each other.
func TestIncidentAConcurrentBurstStartsOneRun(t *testing.T) {
	rules := newIncidentTestRules(t, nil)
	const alerts = 32
	actions := make([]IncidentAction, alerts)
	// The callers wait at one gate, so that they call at one time.
	gate := make(chan struct{})
	var wg sync.WaitGroup
	for i := range alerts {
		wg.Add(1)
		go func() {
			defer wg.Done()
			<-gate
			suffix := "a" + strconv.Itoa(1000+i)
			d, err := rules.Decide(incidentPodAlert("pod-"+suffix, suffix), incidentT0)
			if err != nil {
				t.Errorf("Decide: %v", err)
			}
			actions[i] = d.Action
		}()
	}
	close(gate)
	wg.Wait()
	count := map[IncidentAction]int{}
	for _, action := range actions {
		count[action]++
	}
	if count[IncidentStart] != 1 || count[IncidentFold] != alerts-1 {
		t.Errorf("the burst gives %v, want 1 start and %d folds", count, alerts-1)
	}
}

// The fold is for one workload of one namespace of one cluster. A wrong
// fold hides an incident, so each other target starts its own run.
func TestIncidentTheFoldIsForOneWorkload(t *testing.T) {
	other := IncidentCluster{Project: incidentTestProject, Location: incidentTestZone, Name: "second-cluster"}
	cases := []struct {
		name string
		edit func(*Alert)
		want IncidentAction
	}{
		{"another pod of the Deployment", nil, IncidentFold},
		{"the workload by its name", func(a *Alert) { a.Target.Pod, a.Target.Workload = "", "checkout" }, IncidentFold},
		{"the workload by its name, with a pod of another form", func(a *Alert) { a.Target.Pod, a.Target.Workload = "checkout-0", "checkout" }, IncidentFold},
		{"another namespace", func(a *Alert) { a.Target.Namespace = "billing" }, IncidentStart},
		{"another workload", func(a *Alert) { a.Target.Pod = "payments-7d9f8c6b54-abcde" }, IncidentStart},
		{"another cluster", func(a *Alert) { a.Target.Cluster = "second-cluster" }, IncidentStart},
		{"a pod name with no generated suffix", func(a *Alert) { a.Target.Pod = "checkout-0" }, IncidentStart},
		{"a pod name of a Job", func(a *Alert) { a.Target.Pod = "checkout-28391040-x7k2p" }, IncidentStart},
		{"no namespace", func(a *Alert) { a.Target.Namespace = "" }, IncidentStart},
		{"no workload and no pod", func(a *Alert) { a.Target.Pod = "" }, IncidentStart},
	}
	for _, c := range cases {
		rules := newIncidentTestRules(t, func(s *IncidentSender) { s.Clusters = append(s.Clusters, other) })
		incidentWantAction(t, incidentDecide(t, rules, incidentPodAlert("first", "abcde"), incidentT0), IncidentStart)
		a := incidentPodAlert("second", "fghij")
		if c.edit != nil {
			c.edit(&a)
		}
		if d := incidentDecide(t, rules, a, incidentT0.Add(time.Minute)); d.Action != c.want {
			t.Errorf("%s: the action is %q, want %q", c.name, d.Action, c.want)
		}
	}
	// An alert that does not fold is no anchor: the next alert with the
	// same target starts a run of its own.
	for _, edit := range []func(*Alert){
		func(a *Alert) { a.Target.Namespace = "" },
		func(a *Alert) { a.Target.Pod = "checkout-0" },
	} {
		rules := newIncidentTestRules(t, nil)
		first, second := incidentPodAlert("first", "abcde"), incidentPodAlert("second", "abcde")
		edit(&first)
		edit(&second)
		incidentWantAction(t, incidentDecide(t, rules, first, incidentT0), IncidentStart)
		incidentWantAction(t, incidentDecide(t, rules, second, incidentT0), IncidentStart)
	}
	// Two clusters of the list have one name. A workload of that name in
	// each of them is two workloads.
	west := IncidentCluster{Project: incidentTestProject, Location: "us-west1", Name: "twin"}
	for _, east := range []IncidentCluster{
		{Project: incidentTestProject, Location: "us-east1", Name: "twin"},
		{Project: "other-project", Location: "us-west1", Name: "twin"},
	} {
		rules := newIncidentTestRules(t, func(s *IncidentSender) { s.Clusters = []IncidentCluster{west, east} })
		in := func(dedupeID string, c IncidentCluster) Alert {
			return incidentAlert(dedupeID, func(a *Alert) {
				a.Target = Target{Project: c.Project, Location: c.Location, Cluster: c.Name, Namespace: "shop", Workload: "checkout"}
			})
		}
		incidentWantAction(t, incidentDecide(t, rules, in("west-1", west), incidentT0), IncidentStart)
		incidentWantAction(t, incidentDecide(t, rules, in("east-1", east), incidentT0), IncidentStart)
		incidentWantAction(t, incidentDecide(t, rules, in("west-2", west), incidentT0), IncidentFold)
	}
}

// The fold memory lives for foldSeconds, and 0 turns the fold off.
func TestIncidentTheFoldEndsAfterFoldSeconds(t *testing.T) {
	rules := newIncidentTestRules(t, nil)
	incidentWantAction(t, incidentDecide(t, rules, incidentPodAlert("first", "abcde"), incidentT0), IncidentStart)
	incidentWantAction(t, incidentDecide(t, rules, incidentPodAlert("second", "fghij"), incidentT0.Add(3599*time.Second)), IncidentFold)
	incidentWantAction(t, incidentDecide(t, rules, incidentPodAlert("third", "klmno"), incidentT0.Add(3600*time.Second)), IncidentStart)

	off := newIncidentTestRules(t, func(s *IncidentSender) { s.FoldSeconds = 0 })
	incidentWantAction(t, incidentDecide(t, off, incidentPodAlert("first", "abcde"), incidentT0), IncidentStart)
	incidentWantAction(t, incidentDecide(t, off, incidentPodAlert("second", "fghij"), incidentT0), IncidentStart)
}

// A critical alert folds only into a run that a critical alert started: a
// workload that gets worse gets a second run, and a warning behind it folds
// into the newest run.
func TestIncidentACriticalAlertFoldsOnlyIntoACriticalRun(t *testing.T) {
	critical := func(dedupeID, suffix string) Alert {
		a := incidentPodAlert(dedupeID, suffix)
		a.Severity = SeverityCritical
		return a
	}
	rules := newIncidentTestRules(t, nil)
	warning := incidentDecide(t, rules, incidentPodAlert("w1", "abcde"), incidentT0)
	incidentWantAction(t, warning, IncidentStart)
	worse := incidentDecide(t, rules, critical("c1", "fghij"), incidentT0.Add(time.Minute))
	incidentWantAction(t, worse, IncidentStart)
	for _, a := range []Alert{critical("c2", "klmno"), incidentPodAlert("w2", "pqrst")} {
		d := incidentDecide(t, rules, a, incidentT0.Add(2*time.Minute))
		incidentWantAction(t, d, IncidentFold)
		if d.FoldedInto != worse.Key {
			t.Errorf("%s folds into %q, want the run of the critical alert", a.DedupeID, d.FoldedInto)
		}
	}

	// A critical run takes the warnings of its workload from the start.
	rules = newIncidentTestRules(t, nil)
	first := incidentDecide(t, rules, critical("c1", "abcde"), incidentT0)
	incidentWantAction(t, first, IncidentStart)
	incidentWantAction(t, incidentDecide(t, rules, incidentPodAlert("w1", "fghij"), incidentT0), IncidentFold)
	incidentWantAction(t, incidentDecide(t, rules, critical("c2", "klmno"), incidentT0), IncidentFold)
}

// The sender starts maxRunsPerDay runs in one UTC calendar day at most. A
// repeat and a fold start no run and count for nothing.
func TestIncidentTheCapOfTheDay(t *testing.T) {
	late := time.Date(2026, 11, 26, 23, 0, 0, 0, time.UTC)
	rules := newIncidentTestRules(t, func(s *IncidentSender) { s.MaxRunsPerDay = 2 })
	incidentWantAction(t, incidentDecide(t, rules, incidentPodAlert("e1", "abcde"), late), IncidentStart)
	incidentWantAction(t, incidentDecide(t, rules, incidentPodAlert("e1", "abcde"), late), IncidentRepeat)
	incidentWantAction(t, incidentDecide(t, rules, incidentPodAlert("e2", "fghij"), late), IncidentFold)
	incidentWantAction(t, incidentDecide(t, rules, incidentAlert("e3", nil), late), IncidentStart)
	over := incidentDecide(t, rules, incidentAlert("e4", nil), late.Add(59*time.Minute+59*time.Second))
	incidentWantAction(t, over, IncidentOverCap)
	if over.Key != IncidentKey(incidentTestSender, "e4") {
		t.Errorf("the decision over the cap has the key %q", over.Key)
	}
	// A notice over the cap left no record: on the next day it starts.
	incidentWantAction(t, incidentDecide(t, rules, incidentAlert("e4", nil), late.Add(time.Hour)), IncidentStart)
	incidentWantAction(t, incidentDecide(t, rules, incidentAlert("e5", nil), late.Add(time.Hour)), IncidentStart)
	incidentWantAction(t, incidentDecide(t, rules, incidentAlert("e6", nil), late.Add(time.Hour)), IncidentOverCap)

	// The day is the UTC day, also for a time of another zone: 20:30 at
	// five hours behind UTC is 01:30 UTC of the next day.
	rules = newIncidentTestRules(t, func(s *IncidentSender) { s.MaxRunsPerDay = 1 })
	incidentWantAction(t, incidentDecide(t, rules, incidentAlert("e1", nil), time.Date(2026, 11, 26, 23, 30, 0, 0, time.UTC)), IncidentStart)
	behind := time.Date(2026, 11, 26, 20, 30, 0, 0, time.FixedZone("behind", -5*3600))
	incidentWantAction(t, incidentDecide(t, rules, incidentAlert("e2", nil), behind), IncidentStart)
	incidentWantAction(t, incidentDecide(t, rules, incidentAlert("e3", nil), behind.Add(time.Hour)), IncidentOverCap)
}

// With a settle time a firing notice is held, and it starts its run only
// when the caller releases it at the end of that time.
func TestIncidentTheSettleTimeHoldsANotice(t *testing.T) {
	rules := newIncidentTestRules(t, func(s *IncidentSender) { s.SettleSeconds = 60 })
	a := incidentAlert("e1", nil)
	until := incidentT0.Add(60 * time.Second)
	hold := incidentDecide(t, rules, a, incidentT0)
	incidentWantAction(t, hold, IncidentHold)
	if !hold.Until.Equal(until) || hold.Cluster.Name != incidentTestCluster {
		t.Errorf("the hold: %+v", hold)
	}
	held := incidentDecide(t, rules, a, incidentT0.Add(30*time.Second))
	incidentWantAction(t, held, IncidentHeld)
	if !held.Until.Equal(until) {
		t.Errorf("the second notice is held until %v, want %v", held.Until, until)
	}
	early, err := rules.Release(a, until.Add(-time.Second))
	if err != nil {
		t.Fatalf("Release: %v", err)
	}
	incidentWantAction(t, early, IncidentHeld)
	start, err := rules.Release(a, until)
	if err != nil {
		t.Fatalf("Release: %v", err)
	}
	incidentWantAction(t, start, IncidentStart)
	if start.Cluster.Name != incidentTestCluster {
		t.Errorf("the start has the cluster %+v", start.Cluster)
	}
	incidentWantAction(t, incidentDecide(t, rules, a, until.Add(time.Second)), IncidentRepeat)
	again, err := rules.Release(a, until.Add(time.Second))
	if err != nil {
		t.Fatalf("Release: %v", err)
	}
	incidentWantAction(t, again, IncidentNotHeld)
}

// A hold that the caller cannot keep is taken back: the next notice of the
// episode is held as a new one, and a release finds nothing.
func TestIncidentAbandonedTakesAHoldBack(t *testing.T) {
	rules := newIncidentTestRules(t, func(s *IncidentSender) { s.SettleSeconds = 60 })
	a := incidentAlert("e1", nil)
	hold := incidentDecide(t, rules, a, incidentT0)
	incidentWantAction(t, hold, IncidentHold)
	if err := rules.Abandoned(hold, incidentT0); err != nil {
		t.Fatalf("Abandoned: %v", err)
	}
	released, err := rules.Release(a, incidentT0.Add(60*time.Second))
	if err != nil {
		t.Fatalf("Release: %v", err)
	}
	incidentWantAction(t, released, IncidentNotHeld)
	next := incidentDecide(t, rules, a, incidentT0.Add(90*time.Second))
	incidentWantAction(t, next, IncidentHold)
	if want := incidentT0.Add(150 * time.Second); !next.Until.Equal(want) {
		t.Errorf("the new hold ends at %v, want %v", next.Until, want)
	}
}

// A record of a held notice that has no time is an error, not a decision.
func TestIncidentAHoldRecordWithNoTimeIsAnError(t *testing.T) {
	state := newIncidentMemory()
	rules, err := NewIncidentRules(incidentTestSenderRules(func(s *IncidentSender) { s.SettleSeconds = 60 }), state)
	if err != nil {
		t.Fatalf("NewIncidentRules: %v", err)
	}
	a := incidentAlert("e1", nil)
	if err := state.Put(incidentHoldPrefix+IncidentKey(incidentTestSender, "e1"), "no time", incidentT0.Add(time.Hour)); err != nil {
		t.Fatalf("Put: %v", err)
	}
	if d, err := rules.Decide(a, incidentT0); err == nil || d != (IncidentDecision{}) {
		t.Errorf("Decide gives %+v and the error %v", d, err)
	}
	if d, err := rules.Release(a, incidentT0); err == nil || d != (IncidentDecision{}) {
		t.Errorf("Release gives %+v and the error %v", d, err)
	}
}

// A held notice whose episode got a run with a task in the settle time is
// a repeat at its release.
func TestIncidentAReleaseBesideARunWithATaskIsARepeat(t *testing.T) {
	state := newIncidentMemory()
	rules, err := NewIncidentRules(incidentTestSenderRules(func(s *IncidentSender) { s.SettleSeconds = 60 }), state)
	if err != nil {
		t.Fatalf("NewIncidentRules: %v", err)
	}
	a := incidentAlert("e1", nil)
	incidentWantAction(t, incidentDecide(t, rules, a, incidentT0), IncidentHold)
	if err := state.Put(incidentRunPrefix+IncidentKey(incidentTestSender, "e1"), "task-9", incidentT0.Add(time.Hour)); err != nil {
		t.Fatalf("Put: %v", err)
	}
	until := incidentT0.Add(60 * time.Second)
	released, err := rules.Release(a, until)
	if err != nil {
		t.Fatalf("Release: %v", err)
	}
	incidentWantAction(t, released, IncidentRepeat)
	if released.Task != "task-9" {
		t.Errorf("the repeat names the task %q, want task-9", released.Task)
	}
	again, err := rules.Release(a, until)
	if err != nil {
		t.Fatalf("Release: %v", err)
	}
	incidentWantAction(t, again, IncidentNotHeld)
}

// A resolved notice in the settle time cancels the held notice: the alert
// that flaps gets no run.
func TestIncidentAResolvedNoticeCancelsAHeldNotice(t *testing.T) {
	rules := newIncidentTestRules(t, func(s *IncidentSender) { s.SettleSeconds = 60 })
	a := incidentAlert("e1", nil)
	incidentWantAction(t, incidentDecide(t, rules, a, incidentT0), IncidentHold)
	resolved := incidentAlert("e1", func(a *Alert) { a.State = StateResolved })
	d := incidentDecide(t, rules, resolved, incidentT0.Add(10*time.Second))
	incidentWantAction(t, d, IncidentResolved)
	if !d.Cancelled || d.Key != IncidentKey(incidentTestSender, "e1") {
		t.Errorf("the resolved notice: %+v", d)
	}
	released, err := rules.Release(a, incidentT0.Add(60*time.Second))
	if err != nil {
		t.Fatalf("Release: %v", err)
	}
	incidentWantAction(t, released, IncidentNotHeld)
	d = incidentDecide(t, rules, resolved, incidentT0.Add(70*time.Second))
	incidentWantAction(t, d, IncidentResolved)
	if d.Cancelled {
		t.Errorf("a second resolved notice cancelled a notice again")
	}
	// The resolved notice of another episode cancels nothing.
	incidentWantAction(t, incidentDecide(t, rules, incidentAlert("e2", nil), incidentT0.Add(80*time.Second)), IncidentHold)
	incidentDecide(t, rules, resolved, incidentT0.Add(81*time.Second))
	incidentWantAction(t, incidentDecide(t, rules, incidentAlert("e2", nil), incidentT0.Add(82*time.Second)), IncidentHeld)
}

// A held notice has no run yet: it spends nothing of the cap, it is no
// anchor of a fold, and at its release it meets the fold and the cap.
func TestIncidentAHeldNoticeMeetsTheFoldAndTheCapAtItsRelease(t *testing.T) {
	release := func(rules *IncidentRules, a Alert, now time.Time) IncidentDecision {
		t.Helper()
		d, err := rules.Release(a, now)
		if err != nil {
			t.Fatalf("Release(%s): %v", a.DedupeID, err)
		}
		return d
	}
	until := incidentT0.Add(60 * time.Second)

	rules := newIncidentTestRules(t, func(s *IncidentSender) { s.SettleSeconds = 60 })
	first, second := incidentPodAlert("pod-1", "abcde"), incidentPodAlert("pod-2", "fghij")
	incidentWantAction(t, incidentDecide(t, rules, first, incidentT0), IncidentHold)
	incidentWantAction(t, incidentDecide(t, rules, second, incidentT0), IncidentHold)
	started := release(rules, first, until)
	incidentWantAction(t, started, IncidentStart)
	folded := release(rules, second, until)
	incidentWantAction(t, folded, IncidentFold)
	if folded.FoldedInto != started.Key {
		t.Errorf("the second held notice folds into %q, want %q", folded.FoldedInto, started.Key)
	}
	// A new notice for the workload folds at once: it is not held.
	incidentWantAction(t, incidentDecide(t, rules, incidentPodAlert("pod-3", "klmno"), until), IncidentFold)

	rules = newIncidentTestRules(t, func(s *IncidentSender) { s.SettleSeconds, s.MaxRunsPerDay = 60, 1 })
	incidentWantAction(t, incidentDecide(t, rules, incidentAlert("e1", nil), incidentT0), IncidentHold)
	incidentWantAction(t, incidentDecide(t, rules, incidentAlert("e2", nil), incidentT0), IncidentHold)
	incidentWantAction(t, release(rules, incidentAlert("e1", nil), until), IncidentStart)
	incidentWantAction(t, release(rules, incidentAlert("e2", nil), until), IncidentOverCap)
}

// The record of a held notice that nobody releases ends one hour behind its
// settle time: the next notice of the episode is held again.
func TestIncidentAHoldThatNobodyReleasesEnds(t *testing.T) {
	rules := newIncidentTestRules(t, func(s *IncidentSender) { s.SettleSeconds = 60 })
	a := incidentAlert("e1", nil)
	incidentWantAction(t, incidentDecide(t, rules, a, incidentT0), IncidentHold)
	lastSecond := incidentT0.Add(60*time.Second + time.Hour - time.Second)
	incidentWantAction(t, incidentDecide(t, rules, a, lastSecond), IncidentHeld)
	again := incidentDecide(t, rules, a, lastSecond.Add(time.Second))
	incidentWantAction(t, again, IncidentHold)
	if want := lastSecond.Add(61 * time.Second); !again.Until.Equal(want) {
		t.Errorf("the new hold ends at %v, want %v", again.Until, want)
	}
}

// A resolved notice starts no run and needs no cluster, and the record of
// the run of its episode stays: a late firing notice is a repeat.
func TestIncidentAResolvedNoticeStartsNoRun(t *testing.T) {
	rules := newIncidentTestRules(t, nil)
	first := incidentDecide(t, rules, incidentAlert("e1", nil), incidentT0)
	incidentWantAction(t, first, IncidentStart)
	resolved := incidentAlert("e1", func(a *Alert) { a.State, a.Target = StateResolved, Target{} })
	d := incidentDecide(t, rules, resolved, incidentT0.Add(time.Minute))
	incidentWantAction(t, d, IncidentResolved)
	if d.Cancelled || d.Key != first.Key {
		t.Errorf("the resolved notice: %+v", d)
	}
	incidentWantAction(t, incidentDecide(t, rules, incidentAlert("e1", nil), incidentT0.Add(2*time.Minute)), IncidentRepeat)
	if _, err := rules.Release(resolved, incidentT0); err == nil {
		t.Errorf("Release takes a resolved notice")
	}
}

// A start whose run never came takes its record back, and its fold anchor
// folds nothing more. The anchor of another run stays: the next notice
// starts a run, and a notice for a workload that has another run folds
// into that run.
func TestIncidentAbandonedTakesTheRecordOfAStartBack(t *testing.T) {
	rules := newIncidentTestRules(t, func(s *IncidentSender) { s.MaxRunsPerDay = 3 })
	first := incidentDecide(t, rules, incidentPodAlert("pod-1", "abcde"), incidentT0)
	incidentWantAction(t, first, IncidentStart)
	if err := rules.Abandoned(first, incidentT0.Add(time.Minute)); err != nil {
		t.Fatalf("Abandoned: %v", err)
	}
	second := incidentDecide(t, rules, incidentPodAlert("pod-2", "fghij"), incidentT0.Add(2*time.Minute))
	incidentWantAction(t, second, IncidentStart)
	again := incidentDecide(t, rules, incidentPodAlert("pod-1", "abcde"), incidentT0.Add(3*time.Minute))
	incidentWantAction(t, again, IncidentFold)
	if again.FoldedInto != second.Key {
		t.Errorf("the abandoned episode folds into %q, want the newer run", again.FoldedInto)
	}

	// The first run of a workload is abandoned behind the start of a
	// critical run for it: the anchors of the critical run stay.
	rules = newIncidentTestRules(t, nil)
	warning := incidentDecide(t, rules, incidentPodAlert("w1", "abcde"), incidentT0)
	critical := incidentDecide(t, rules, incidentAlert("c1", func(a *Alert) {
		a.Severity, a.Target.Namespace, a.Target.Workload = SeverityCritical, "shop", "checkout"
	}), incidentT0)
	incidentWantAction(t, critical, IncidentStart)
	if err := rules.Abandoned(warning, incidentT0); err != nil {
		t.Fatalf("Abandoned: %v", err)
	}
	for _, severity := range []string{SeverityWarning, SeverityCritical} {
		d := incidentDecide(t, rules, incidentAlert("late-"+severity, func(a *Alert) {
			a.Severity, a.Target.Namespace, a.Target.Workload = severity, "shop", "checkout"
		}), incidentT0)
		if d.Action != IncidentFold || d.FoldedInto != critical.Key {
			t.Errorf("a %s alert behind the abandoned run: %+v, want a fold into the critical run", severity, d)
		}
	}

	// The other order: a critical start for the workload of an older run
	// is abandoned. The older run stays the anchor of a warning, and a
	// critical alert starts a run.
	rules = newIncidentTestRules(t, nil)
	older := incidentDecide(t, rules, incidentPodAlert("w1", "abcde"), incidentT0)
	if err := rules.Started(older, "task-1", incidentT0); err != nil {
		t.Fatalf("Started: %v", err)
	}
	critical = incidentDecide(t, rules, incidentAlert("c1", func(a *Alert) {
		a.Severity, a.Target.Namespace, a.Target.Workload = SeverityCritical, "shop", "checkout"
	}), incidentT0.Add(10*time.Minute))
	incidentWantAction(t, critical, IncidentStart)
	if err := rules.Abandoned(critical, incidentT0.Add(11*time.Minute)); err != nil {
		t.Fatalf("Abandoned: %v", err)
	}
	late := incidentDecide(t, rules, incidentPodAlert("w2", "fghij"), incidentT0.Add(20*time.Minute))
	if late.Action != IncidentFold || late.FoldedInto != older.Key || late.Task != "task-1" {
		t.Errorf("a warning behind the abandoned critical start: %+v, want a fold into the older run", late)
	}
	incidentWantAction(t, incidentDecide(t, rules, incidentAlert("c2", func(a *Alert) {
		a.Severity, a.Target.Namespace, a.Target.Workload = SeverityCritical, "shop", "checkout"
	}), incidentT0.Add(20*time.Minute)), IncidentStart)

	// An abandoned critical start is no anchor of a critical alert.
	rules = newIncidentTestRules(t, nil)
	critical = incidentDecide(t, rules, incidentAlert("c1", func(a *Alert) {
		a.Severity, a.Target.Namespace, a.Target.Workload = SeverityCritical, "shop", "checkout"
	}), incidentT0)
	if err := rules.Abandoned(critical, incidentT0); err != nil {
		t.Fatalf("Abandoned: %v", err)
	}
	incidentWantAction(t, incidentDecide(t, rules, incidentAlert("c2", func(a *Alert) {
		a.Severity, a.Target.Namespace, a.Target.Workload = SeverityCritical, "shop", "checkout"
	}), incidentT0), IncidentStart)

	// The day count keeps an abandoned start.
	rules = newIncidentTestRules(t, func(s *IncidentSender) { s.MaxRunsPerDay = 1 })
	only := incidentDecide(t, rules, incidentAlert("e1", nil), incidentT0)
	if err := rules.Abandoned(only, incidentT0); err != nil {
		t.Fatalf("Abandoned: %v", err)
	}
	incidentWantAction(t, incidentDecide(t, rules, incidentAlert("e1", nil), incidentT0), IncidentOverCap)

	// A run with no task is not recorded.
	if err := rules.Started(only, "", incidentT0); err == nil {
		t.Errorf("Started takes a run with no task")
	}

	// Only a start has a run to record, and only a start and a hold have a
	// record to take back.
	for _, d := range []IncidentDecision{{Action: IncidentFold, Key: first.Key}, {Action: IncidentRepeat, Key: first.Key}, {}} {
		if err := rules.Started(d, "task-1", incidentT0); err == nil {
			t.Errorf("Started takes the decision %q", d.Action)
		}
		if err := rules.Abandoned(d, incidentT0); err == nil {
			t.Errorf("Abandoned takes the decision %q", d.Action)
		}
	}
}

// The episodes of a group: the notices of one episode get one name, a
// resolved notice ends the episode, and the next episode has another name,
// also when the state was lost between the two.
func TestIncidentEpisodeOfAGroup(t *testing.T) {
	episode := func(rules *IncidentRules, group, state string, now time.Time) string {
		t.Helper()
		name, err := rules.Episode(group, state, now)
		if err != nil {
			t.Fatalf("Episode(%s, %s): %v", group, state, err)
		}
		return name
	}
	rules := newIncidentTestRules(t, nil)
	group := `{}:{alertname="ExampleDown"}`
	first := episode(rules, group, StateFiring, incidentT0)
	if first != "20261126T100000.000000000Z" {
		t.Errorf("the first episode has the name %q", first)
	}
	if repeat := episode(rules, group, StateFiring, incidentT0.Add(4*time.Hour)); repeat != first {
		t.Errorf("a repeat notice has the episode %q, want %q", repeat, first)
	}
	if other := episode(rules, `{}:{alertname="OtherDown"}`, StateFiring, incidentT0.Add(4*time.Hour)); other == first {
		t.Errorf("two groups have one episode")
	}
	if resolved := episode(rules, group, StateResolved, incidentT0.Add(5*time.Hour)); resolved != first {
		t.Errorf("the resolved notice has the episode %q, want %q", resolved, first)
	}
	if none := episode(rules, group, StateResolved, incidentT0.Add(5*time.Hour)); none != "" {
		t.Errorf("a resolved notice with no open episode has the episode %q", none)
	}
	second := episode(rules, group, StateFiring, incidentT0.Add(6*time.Hour))
	if second == first || second < first {
		t.Errorf("the second episode has the name %q behind %q", second, first)
	}
	if got := episode(rules, `{}:{alertname="OtherDown"}`, StateFiring, incidentT0.Add(7*time.Hour)); got != "20261126T140000.000000000Z" {
		t.Errorf("the open episode of the other group has the name %q", got)
	}

	// A time of another zone gives the UTC name.
	behind := time.Date(2026, 11, 26, 5, 0, 0, 0, time.FixedZone("behind", -5*3600))
	if name := episode(newIncidentTestRules(t, nil), group, StateFiring, behind); name != first {
		t.Errorf("the name of a time of another zone is %q, want %q", name, first)
	}

	// The state is lost while the episode is open: the next notice of the
	// group opens an episode with another name, so its key is a new key.
	lost := episode(newIncidentTestRules(t, nil), group, StateFiring, incidentT0.Add(8*time.Hour))
	if lost == first || lost == second {
		t.Errorf("the episode behind a loss of the state has an old name: %q", lost)
	}

	// An open episode lives while notices come, and ends 7 days behind its
	// last notice.
	rules = newIncidentTestRules(t, nil)
	week := 7 * 24 * time.Hour
	long := episode(rules, group, StateFiring, incidentT0)
	if kept := episode(rules, group, StateFiring, incidentT0.Add(week-time.Second)); kept != long {
		t.Errorf("a notice inside the record life opens the episode %q", kept)
	}
	if kept := episode(rules, group, StateFiring, incidentT0.Add(2*week-2*time.Second)); kept != long {
		t.Errorf("a notice inside the record life of the last notice opens the episode %q", kept)
	}
	if next := episode(rules, group, StateFiring, incidentT0.Add(3*week)); next == long {
		t.Errorf("an episode with no notice for 7 days is still open")
	}

	if _, err := rules.Episode("", StateFiring, incidentT0); err == nil {
		t.Errorf("a group with no name: no error")
	}
	if _, err := rules.Episode(group, "open", incidentT0); err == nil {
		t.Errorf("the state open: no error")
	}
}

// An alert that the rules cannot place is an error, not a decision.
func TestIncidentRefusesAnAlertThatIsNotItsOwn(t *testing.T) {
	rules := newIncidentTestRules(t, nil)
	bad := map[string]func(*Alert){
		"another sender": func(a *Alert) { a.Sender = "other-sender" },
		"no sender":      func(a *Alert) { a.Sender = "" },
		"another state":  func(a *Alert) { a.State = "open" },
		"no state":       func(a *Alert) { a.State = "" },
		"no dedupeId":    func(a *Alert) { a.DedupeID = "" },
	}
	for name, edit := range bad {
		a := incidentAlert("e1", edit)
		if d, err := rules.Decide(a, incidentT0); err == nil {
			t.Errorf("%s: Decide gives %+v and no error", name, d)
		}
		if d, err := rules.Release(a, incidentT0); err == nil {
			t.Errorf("%s: Release gives %+v and no error", name, d)
		}
	}
	// A refused alert left nothing: the same episode starts.
	incidentWantAction(t, incidentDecide(t, rules, incidentAlert("e1", nil), incidentT0), IncidentStart)
}

// Each error of the state comes back to the caller with no decision, and
// it leaves no state that gives a wrong answer: for each call that a path
// makes to the state, the path with that one call failing returns the
// error, and the same call again gives what the path gives with no fault.
// An Episode path gives its name as the key of the decision.
func TestIncidentAnErrorOfTheStateIsReturned(t *testing.T) {
	critical := incidentPodAlert("c1", "abcde")
	critical.Severity = SeverityCritical
	resolved := incidentAlert("e1", func(a *Alert) { a.State = StateResolved })
	settle := func(s *IncidentSender) { s.SettleSeconds = 60 }
	until := incidentT0.Add(60 * time.Second)
	paths := []struct {
		name string
		edit func(*IncidentSender)
		// before prepares the state through rules with no fault.
		before func(*IncidentRules) IncidentDecision
		// run is the path under test.
		run func(*IncidentRules, IncidentDecision) (IncidentDecision, error)
		// calls is the count of calls that run makes to the state.
		calls int
	}{
		{"a critical start with a fold key", nil, nil, func(r *IncidentRules, _ IncidentDecision) (IncidentDecision, error) {
			return r.Decide(critical, incidentT0)
		}, 6},
		{"a fold", nil, func(r *IncidentRules) IncidentDecision {
			d, _ := r.Decide(incidentPodAlert("first", "fghij"), incidentT0)
			return d
		}, func(r *IncidentRules, _ IncidentDecision) (IncidentDecision, error) {
			return r.Decide(incidentPodAlert("second", "klmno"), incidentT0)
		}, 5},
		{"a hold", settle, nil, func(r *IncidentRules, _ IncidentDecision) (IncidentDecision, error) {
			return r.Decide(incidentAlert("e1", nil), incidentT0)
		}, 3},
		{"a resolved notice", settle, nil, func(r *IncidentRules, _ IncidentDecision) (IncidentDecision, error) {
			return r.Decide(resolved, incidentT0)
		}, 2},
		{"a resolved notice behind a release that did not end", settle, func(r *IncidentRules) IncidentDecision {
			// The state of a Release whose last write failed: the held
			// notice and the record of its start.
			held, _ := r.Decide(incidentAlert("e1", nil), incidentT0)
			_ = r.state.Put(incidentRunPrefix+held.Key, "", until.Add(incidentPendingLife))
			return held
		}, func(r *IncidentRules, _ IncidentDecision) (IncidentDecision, error) {
			return r.Decide(resolved, until)
		}, 4},
		{"a release", settle, func(r *IncidentRules) IncidentDecision {
			d, _ := r.Decide(incidentPodAlert("p1", "abcde"), incidentT0)
			return d
		}, func(r *IncidentRules, _ IncidentDecision) (IncidentDecision, error) {
			return r.Release(incidentPodAlert("p1", "abcde"), until)
		}, 8},
		{"the task of a run", nil, func(r *IncidentRules) IncidentDecision {
			d, _ := r.Decide(critical, incidentT0)
			return d
		}, func(r *IncidentRules, d IncidentDecision) (IncidentDecision, error) {
			return IncidentDecision{}, r.Started(d, "task-1", incidentT0)
		}, 1},
		{"an abandoned critical start", nil, func(r *IncidentRules) IncidentDecision {
			d, _ := r.Decide(critical, incidentT0)
			return d
		}, func(r *IncidentRules, d IncidentDecision) (IncidentDecision, error) {
			return IncidentDecision{}, r.Abandoned(d, incidentT0)
		}, 1},
		{"the first notice of a group", nil, nil, func(r *IncidentRules, _ IncidentDecision) (IncidentDecision, error) {
			name, err := r.Episode("group-1", StateFiring, incidentT0)
			return IncidentDecision{Key: name}, err
		}, 2},
		{"the resolved notice of a group", nil, func(r *IncidentRules) IncidentDecision {
			_, _ = r.Episode("group-1", StateFiring, incidentT0)
			return IncidentDecision{}
		}, func(r *IncidentRules, _ IncidentDecision) (IncidentDecision, error) {
			name, err := r.Episode("group-1", StateResolved, incidentT0)
			return IncidentDecision{Key: name}, err
		}, 2},
	}
	for _, path := range paths {
		// want is what the path gives with no fault.
		var want IncidentDecision
		for failAt := 0; failAt <= path.calls+1; failAt++ {
			state := &incidentFailingState{inner: newIncidentMemory()}
			rules, err := NewIncidentRules(incidentTestSenderRules(path.edit), state)
			if err != nil {
				t.Fatalf("NewIncidentRules: %v", err)
			}
			var before IncidentDecision
			if path.before != nil {
				before = path.before(rules)
			}
			state.calls, state.failAt = 0, failAt
			d, err := path.run(rules, before)
			if failAt == 0 || failAt > path.calls {
				// No call fails: the path makes exactly path.calls calls.
				if err != nil || state.calls != path.calls {
					t.Errorf("%s with no fault: %d calls and the error %v, want %d calls and none", path.name, state.calls, err, path.calls)
				}
				if failAt == 0 {
					want = d
				}
				continue
			}
			if !errors.Is(err, errIncidentTestFail) {
				t.Errorf("%s with a fault at call %d: the error is %v", path.name, failAt, err)
				continue
			}
			if d != (IncidentDecision{}) {
				t.Errorf("%s with a fault at call %d: a decision comes with the error: %+v", path.name, failAt, d)
			}
			state.failAt = 0
			if again, err := path.run(rules, before); err != nil || again != want {
				t.Errorf("%s again behind a fault at call %d: %+v and the error %v, want %+v", path.name, failAt, again, err, want)
			}
		}
	}
}

// The last write of Release fails: the caller gets the error and no
// decision, and the record of the start is there. Until the caller calls
// Release again, a notice of the episode is a repeat with no task. The second
// Release gives the start, and the day count has one unit for it.
func TestIncidentAReleaseThatFailsAtItsLastWrite(t *testing.T) {
	state := &incidentFailingState{inner: newIncidentMemory()}
	sender := incidentTestSenderRules(func(s *IncidentSender) { s.SettleSeconds, s.MaxRunsPerDay = 60, 1 })
	rules, err := NewIncidentRules(sender, state)
	if err != nil {
		t.Fatalf("NewIncidentRules: %v", err)
	}
	a := incidentAlert("e1", nil)
	until := incidentT0.Add(60 * time.Second)
	incidentWantAction(t, incidentDecide(t, rules, a, incidentT0), IncidentHold)
	// The calls of this Release: the read of the hold, the read of the run,
	// the day count, the record of the run, and the delete of the hold.
	const lastWrite = 5
	state.calls, state.failAt = 0, lastWrite
	if d, err := rules.Release(a, until); !errors.Is(err, errIncidentTestFail) || d != (IncidentDecision{}) {
		t.Fatalf("Release with a fault at its last write: %+v and the error %v", d, err)
	}
	if state.calls != lastWrite {
		t.Fatalf("Release made %d calls, want %d: the fault was not at the last write", state.calls, lastWrite)
	}
	state.failAt = 0
	repeat := incidentDecide(t, rules, a, until.Add(time.Second))
	incidentWantAction(t, repeat, IncidentRepeat)
	if repeat.Task != "" {
		t.Errorf("the repeat names the task %q, want none", repeat.Task)
	}
	start, err := rules.Release(a, until.Add(2*time.Second))
	if err != nil {
		t.Fatalf("the second Release: %v", err)
	}
	incidentWantAction(t, start, IncidentStart)
	if start.Key != IncidentKey(incidentTestSender, "e1") || start.Cluster.Name != incidentTestCluster {
		t.Errorf("the start of the second Release: %+v", start)
	}
	// The second Release took no second unit of the day: the cap of 1 is
	// used by the one start, and the next episode is over it.
	incidentWantAction(t, incidentDecide(t, rules, incidentAlert("e2", nil), until.Add(3*time.Second)), IncidentHold)
	over, err := rules.Release(incidentAlert("e2", nil), until.Add(63*time.Second))
	if err != nil {
		t.Fatalf("Release of the next episode: %v", err)
	}
	incidentWantAction(t, over, IncidentOverCap)
}

// The last write of Release fails, and the resolved notice of the episode
// comes before a second Release: it cancels the held notice and removes the
// record of the start, which no caller has. The next notice of the episode
// is a new one, and the workload folds into no run.
func TestIncidentAResolvedNoticeBehindAReleaseThatFailedAtItsLastWrite(t *testing.T) {
	state := &incidentFailingState{inner: newIncidentMemory()}
	sender := incidentTestSenderRules(func(s *IncidentSender) { s.SettleSeconds = 60 })
	rules, err := NewIncidentRules(sender, state)
	if err != nil {
		t.Fatalf("NewIncidentRules: %v", err)
	}
	a := incidentPodAlert("p1", "abcde")
	other := incidentPodAlert("p2", "fghij")
	resolved := incidentPodAlert("p1", "abcde")
	resolved.State = StateResolved
	until := incidentT0.Add(60 * time.Second)
	incidentWantAction(t, incidentDecide(t, rules, a, incidentT0), IncidentHold)
	// The calls of this Release: the read of the hold, the read of the run,
	// the two fold anchors, the day count, the anchor, the record of the
	// run, and the delete of the hold.
	const lastWrite = 8
	state.calls, state.failAt = 0, lastWrite
	if d, err := rules.Release(a, until); !errors.Is(err, errIncidentTestFail) || d != (IncidentDecision{}) {
		t.Fatalf("Release with a fault at its last write: %+v and the error %v", d, err)
	}
	if state.calls != lastWrite {
		t.Fatalf("Release made %d calls, want %d: the fault was not at the last write", state.calls, lastWrite)
	}
	state.failAt = 0
	d := incidentDecide(t, rules, resolved, until.Add(time.Second))
	incidentWantAction(t, d, IncidentResolved)
	if !d.Cancelled {
		t.Errorf("the resolved notice cancelled no held notice")
	}
	// The record of the start is gone with the hold: a notice of another pod
	// of the workload does not fold, and a notice of the episode is held as
	// a new one.
	incidentWantAction(t, incidentDecide(t, rules, other, until.Add(2*time.Second)), IncidentHold)
	incidentWantAction(t, incidentDecide(t, rules, a, until.Add(3*time.Second)), IncidentHold)
	if released, err := rules.Release(a, until.Add(4*time.Second)); err != nil || released.Action != IncidentHeld {
		t.Errorf("Release of the new notice before its settle time: %+v and the error %v", released, err)
	}
}

// A resolved notice leaves the record of a start that has no held notice
// beside it: the caller has that start and reports it.
func TestIncidentAResolvedNoticeLeavesAStartThatTheCallerHas(t *testing.T) {
	rules := newIncidentTestRules(t, nil)
	a := incidentAlert("e1", nil)
	start := incidentDecide(t, rules, a, incidentT0)
	incidentWantAction(t, start, IncidentStart)
	resolved := incidentAlert("e1", func(a *Alert) { a.State = StateResolved })
	d := incidentDecide(t, rules, resolved, incidentT0.Add(time.Second))
	incidentWantAction(t, d, IncidentResolved)
	if d.Cancelled {
		t.Errorf("the resolved notice cancelled a held notice, and none was held")
	}
	incidentWantAction(t, incidentDecide(t, rules, a, incidentT0.Add(2*time.Second)), IncidentRepeat)
	if err := rules.Started(start, "task-1", incidentT0.Add(3*time.Second)); err != nil {
		t.Fatalf("Started: %v", err)
	}
	if repeat := incidentDecide(t, rules, a, incidentT0.Add(4*time.Second)); repeat.Action != IncidentRepeat || repeat.Task != "task-1" {
		t.Errorf("the repeat behind the report: %+v", repeat)
	}
}

// The pattern of a Deployment's pod name is the one of the event watcher:
// the two folds are for the same pods.
func TestIncidentPodNamePatternIsTheEventWatchers(t *testing.T) {
	source, err := os.ReadFile(filepath.Join("..", "..", "cmd", "k8s-event-watcher", "main.go"))
	if err != nil {
		t.Fatalf("read the source of the event watcher: %v", err)
	}
	const start = "var podTemplateHashPodPattern = regexp.MustCompile(`"
	_, rest, found := strings.Cut(string(source), start)
	if !found {
		t.Fatalf("the source of the event watcher has no line that starts with %q", start)
	}
	pattern, _, found := strings.Cut(rest, "`")
	if !found || pattern != incidentPodNamePattern {
		t.Errorf("the pattern of the event watcher is %q, and the pattern of the key rules is %q", pattern, incidentPodNamePattern)
	}
}
