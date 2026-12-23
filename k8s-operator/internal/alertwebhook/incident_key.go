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

// This file has the key rules of an incident
// (docs/designs/inbound-alert-webhook.md, "5. The incident key"): what one
// normalized alert of one sender does. IncidentRules decides it and starts
// nothing: the caller submits the run and says what became of it.
//
// The state of the rules is behind one interface, IncidentState, a store of
// values with an end time. The design does not say where the state of steps
// 1 to 3 is kept, and this file takes no side: it has no store.

package alertwebhook

import (
	"crypto/sha256"
	"encoding/hex"
	"errors"
	"fmt"
	"math"
	"regexp"
	"strconv"
	"sync"
	"time"
)

const (
	// incidentKeySource starts the key of a run: the trigger source of the
	// alert path.
	incidentKeySource = "alert-webhook"

	// incidentRecordLife is how long the rules keep the record of a run
	// that has a task, and of an open episode with no new notice: the
	// default life of the gateway's own record of an event key
	// (A2A_SESSION_TTL). After it, a repeat notice is a start again.
	incidentRecordLife = 7 * 24 * time.Hour

	// incidentDoorTime is the longest time for which the door keeps a
	// notice (the design, "Limits and answers").
	incidentDoorTime = time.Hour

	// incidentHoldGrace is how long the record of a held notice stays
	// after its settle time. A hold that nobody releases in that time is
	// gone.
	incidentHoldGrace = incidentDoorTime

	// incidentPendingLife is how long the record of a start lives before
	// the caller says what became of it (Started, Abandoned): two times
	// the time of the door, so that a start that the door still keeps has
	// its record. A start that nobody reports in that time is gone.
	incidentPendingLife = 2 * incidentDoorTime

	// incidentMaxSeconds is the largest count of seconds that a
	// time.Duration holds: the upper limit of FoldSeconds and of
	// SettleSeconds. A larger count wraps into a time that is over.
	incidentMaxSeconds = int64(math.MaxInt64 / time.Second)

	// The starts of the keys that the rules write into the state. A fold
	// anchor is under the critical start when a critical alert started
	// its run, and under the other start for each other run.
	incidentRunPrefix          = "run/"
	incidentHoldPrefix         = "hold/"
	incidentFoldCriticalPrefix = "fold/critical/"
	incidentFoldOtherPrefix    = "fold/other/"
	incidentDayPrefix          = "day/"
	incidentEpisodePrefix      = "episode/"

	// incidentSeparator is between the parts of a key, and
	// incidentLengthMark between the length of a part and the part in a
	// digest.
	incidentSeparator  = "/"
	incidentLengthMark = ":"

	// incidentDayLayout names the UTC calendar day of the day count,
	// incidentEpisodeLayout the time at which an episode opened, and
	// incidentHoldLayout the end of a settle time in the state.
	incidentDayLayout     = "2006-01-02"
	incidentEpisodeLayout = "20060102T150405.000000000Z"
	incidentHoldLayout    = time.RFC3339Nano

	// incidentPodNamePattern is the name of a Deployment's pod,
	// `<deployment>-<pod-template-hash>-<5 random>`: the expression of the
	// event watcher (podTemplateHashPodPattern in
	// cmd/k8s-event-watcher/main.go), which a test holds equal.
	incidentPodNamePattern = `^(.*?)-[4-9bcdf]{8,10}-[a-z0-9]{5}$`
)

// IncidentAction is what one notice does.
type IncidentAction string

const (
	// IncidentStart: submit one run under Key for Cluster, then call
	// Started with its task, or Abandoned when no run came of it.
	IncidentStart IncidentAction = "start"
	// IncidentRepeat: the episode has a run already. Task names it.
	IncidentRepeat IncidentAction = "repeat"
	// IncidentFold: the workload has a run in the fold time. FoldedInto is
	// the key of that run, and Task names it.
	IncidentFold IncidentAction = "fold"
	// IncidentHold: keep the notice until Until, then call Release. Call
	// Abandoned when the notice cannot be kept.
	IncidentHold IncidentAction = "hold"
	// IncidentHeld: a notice of this episode is held already, until Until.
	IncidentHeld IncidentAction = "held"
	// IncidentNotHeld: Release found no held notice of the episode. A
	// resolved notice cancelled it, an earlier Release took it, or its
	// record ended.
	IncidentNotHeld IncidentAction = "not-held"
	// IncidentResolved: a resolved notice. Cancelled says if it cancelled
	// a held notice.
	IncidentResolved IncidentAction = "resolved"
	// IncidentNoCluster: the alert names no cluster, or no single cluster
	// of the sender's list. No run.
	IncidentNoCluster IncidentAction = "no-cluster"
	// IncidentOverCap: the sender's count for the day is at MaxRunsPerDay.
	// No run.
	IncidentOverCap IncidentAction = "over-cap"
)

// IncidentCluster is one cluster that a sender can name.
type IncidentCluster struct {
	Project  string
	Location string
	Name     string
}

// IncidentSender is the part of a sender's configuration that the key rules
// read. The rules take each value as it is: a default is the work of the
// code that reads the configuration.
type IncidentSender struct {
	// Name is the configured name of the sender.
	Name string
	// Clusters lists the clusters that the sender can name.
	Clusters []IncidentCluster
	// MaxRunsPerDay is the cap of the start decisions of the sender in one
	// UTC calendar day. It is 1 at least. A start that the caller
	// abandoned keeps its place in the count.
	MaxRunsPerDay int
	// FoldSeconds is the time of the workload fold. 0 turns the fold off.
	// The largest value is the largest count of seconds of a time.Duration.
	FoldSeconds int
	// SettleSeconds holds a firing notice before its run. 0 holds nothing.
	// It has the upper limit of FoldSeconds.
	SettleSeconds int
}

// IncidentState is the store of the key rules: values under keys, each with
// an end time. A value whose end time is not after now is not there. One
// IncidentRules calls it for one sender, one call at one time; a store that
// more than one process writes needs its own care.
type IncidentState interface {
	// Get is the value under key.
	Get(key string, now time.Time) (value string, found bool, err error)
	// Put stores value under key until end. It replaces a value.
	Put(key, value string, end time.Time) error
	// Delete removes key and reports whether a value was there.
	Delete(key string, now time.Time) (found bool, err error)
	// Add adds one to the count under key when the count is below limit,
	// and reports whether it did. A count that is not there starts at 0
	// and lives until end.
	Add(key string, limit int, now, end time.Time) (added bool, err error)
}

// IncidentDecision is what one notice does, and what the caller needs for it.
type IncidentDecision struct {
	Action IncidentAction
	// Key is the key of the run of the notice's episode:
	// alert-webhook/<sender>/<token>.
	Key string
	// Cluster is the entry of the sender's list that the alert selected
	// (IncidentStart, IncidentHold).
	Cluster IncidentCluster
	// Task names the first run (IncidentRepeat, IncidentFold). It is empty
	// while that run has no task yet.
	Task string
	// FoldedInto is the key of the run that the notice folded into
	// (IncidentFold).
	FoldedInto string
	// Until is the end of the settle time (IncidentHold, IncidentHeld).
	Until time.Time
	// Cancelled says that a resolved notice cancelled a held notice
	// (IncidentResolved).
	Cancelled bool
}

// IncidentRules decides what each notice of one sender does. Each call is
// one step: calls from many callers do not run into each other. Two calls
// for one notice (Episode, then Decide) are two steps: a caller that uses
// Episode lets no other notice of that group come between the two.
type IncidentRules struct {
	mu     sync.Mutex
	sender IncidentSender
	state  IncidentState
}

var incidentPodName = regexp.MustCompile(incidentPodNamePattern)

// IncidentKey is the key of the run of one episode:
// alert-webhook/<sender>/<token>. The token is a digest of the sender name
// and the dedupeId, in hex.
func IncidentKey(sender, dedupeID string) string {
	return incidentKeySource + incidentSeparator + sender + incidentSeparator + incidentDigest(sender, dedupeID)
}

// incidentDigest is the SHA-256 of the parts, in hex. Each part goes in
// with its length, so that two lists of parts with one joined text differ.
func incidentDigest(parts ...string) string {
	h := sha256.New()
	for _, part := range parts {
		h.Write([]byte(strconv.Itoa(len(part)) + incidentLengthMark + part))
	}
	return hex.EncodeToString(h.Sum(nil))
}

// Validate reports an error for a configuration that the rules do not take.
func (s IncidentSender) Validate() error {
	if err := validSender(s.Name); err != nil {
		return err
	}
	if s.MaxRunsPerDay < 1 {
		return errors.New("maxRunsPerDay is below 1")
	}
	if s.FoldSeconds < 0 {
		return errors.New("foldSeconds is below 0")
	}
	if s.SettleSeconds < 0 {
		return errors.New("settleSeconds is below 0")
	}
	if int64(s.FoldSeconds) > incidentMaxSeconds {
		return fmt.Errorf("foldSeconds is above %d", incidentMaxSeconds)
	}
	if int64(s.SettleSeconds) > incidentMaxSeconds {
		return fmt.Errorf("settleSeconds is above %d", incidentMaxSeconds)
	}
	seen := map[IncidentCluster]bool{}
	for _, c := range s.Clusters {
		if c.Project == "" || c.Location == "" || c.Name == "" {
			return errors.New("a cluster of the list has no project, no location or no name")
		}
		if seen[c] {
			return fmt.Errorf("the cluster %s/%s/%s is in the list two times", c.Project, c.Location, c.Name)
		}
		seen[c] = true
	}
	return nil
}

// NewIncidentRules is the rules of one sender on one state.
func NewIncidentRules(sender IncidentSender, state IncidentState) (*IncidentRules, error) {
	if err := sender.Validate(); err != nil {
		return nil, err
	}
	if state == nil {
		return nil, errors.New("the key rules have no state")
	}
	sender.Clusters = append([]IncidentCluster(nil), sender.Clusters...)
	return &IncidentRules{sender: sender, state: state}, nil
}

// Decide says what one notice does. A resolved notice cancels the held
// notice of its episode, with the start of a Release of that notice that
// did not end. For a firing notice, in this order: an alert that
// selects no cluster of the sender's list starts no run; a notice of an
// episode that has a run is a repeat; a notice of an episode that is held
// stays held; a notice for a workload that has a run in the fold time
// folds; with a settle time the notice is held; a sender at its cap for the
// day starts no run; else the notice starts one.
func (r *IncidentRules) Decide(a Alert, now time.Time) (IncidentDecision, error) {
	r.mu.Lock()
	defer r.mu.Unlock()
	key, err := r.keyOf(a)
	if err != nil {
		return IncidentDecision{}, err
	}
	if a.State == StateResolved {
		if err := r.dropUnreleasedStart(key, now); err != nil {
			return IncidentDecision{}, err
		}
		cancelled, err := r.state.Delete(incidentHoldPrefix+key, now)
		if err != nil {
			return IncidentDecision{}, err
		}
		return IncidentDecision{Action: IncidentResolved, Key: key, Cancelled: cancelled}, nil
	}
	cluster, ok := r.clusterOf(a.Target)
	if !ok {
		return IncidentDecision{Action: IncidentNoCluster, Key: key}, nil
	}
	task, found, err := r.state.Get(incidentRunPrefix+key, now)
	if err != nil {
		return IncidentDecision{}, err
	}
	if found {
		return IncidentDecision{Action: IncidentRepeat, Key: key, Task: task}, nil
	}
	until, held, err := r.heldUntil(key, now)
	if err != nil {
		return IncidentDecision{}, err
	}
	if held {
		return IncidentDecision{Action: IncidentHeld, Key: key, Until: until}, nil
	}
	fold := r.foldKey(a, cluster)
	if folded, err := r.foldOf(a, fold, key, now); err != nil || folded.Action == IncidentFold {
		return folded, err
	}
	if r.sender.SettleSeconds > 0 {
		until = now.Add(time.Duration(r.sender.SettleSeconds) * time.Second)
		if err := r.state.Put(incidentHoldPrefix+key, until.UTC().Format(incidentHoldLayout), until.Add(incidentHoldGrace)); err != nil {
			return IncidentDecision{}, err
		}
		return IncidentDecision{Action: IncidentHold, Key: key, Cluster: cluster, Until: until}, nil
	}
	return r.start(a, cluster, fold, key, now)
}

// dropUnreleasedStart removes the record of a start that stands beside a
// held notice of the episode. Such a record is of a Release whose last
// write failed: the caller got an error and has no start to report. It goes
// before the record of the held notice, so that after an error the notice
// is still held. A start with no held notice beside it stays: its caller
// reports it.
func (r *IncidentRules) dropUnreleasedStart(key string, now time.Time) error {
	task, found, err := r.state.Get(incidentRunPrefix+key, now)
	if err != nil || !found || task != "" {
		return err
	}
	if _, held, err := r.state.Get(incidentHoldPrefix+key, now); err != nil || !held {
		return err
	}
	_, err = r.state.Delete(incidentRunPrefix+key, now)
	return err
}

// Release says what a held notice does when its settle time is over: it
// folds, meets the cap or starts a run, as Decide says. Before the end of
// the settle time the notice stays held. With no held notice of the episode
// the answer is IncidentNotHeld. The record of the held notice goes last:
// after an error, the notice is still held, and a second Release gives the
// decision of the first one.
func (r *IncidentRules) Release(a Alert, now time.Time) (IncidentDecision, error) {
	r.mu.Lock()
	defer r.mu.Unlock()
	key, err := r.keyOf(a)
	if err != nil {
		return IncidentDecision{}, err
	}
	if a.State != StateFiring {
		return IncidentDecision{}, errors.New("a held notice is a firing notice")
	}
	cluster, ok := r.clusterOf(a.Target)
	if !ok {
		return IncidentDecision{Action: IncidentNoCluster, Key: key}, nil
	}
	until, held, err := r.heldUntil(key, now)
	if err != nil {
		return IncidentDecision{}, err
	}
	if !held {
		return IncidentDecision{Action: IncidentNotHeld, Key: key}, nil
	}
	if now.Before(until) {
		return IncidentDecision{Action: IncidentHeld, Key: key, Until: until}, nil
	}
	d, err := r.released(a, cluster, key, now)
	if err != nil {
		return IncidentDecision{}, err
	}
	if _, err := r.state.Delete(incidentHoldPrefix+key, now); err != nil {
		return IncidentDecision{}, err
	}
	return d, nil
}

// released is the decision of a held notice at the end of its settle time.
// A record of a run beside the record of the hold is of an earlier Release
// that did not end: with no task yet, its start is the start of this notice.
func (r *IncidentRules) released(a Alert, cluster IncidentCluster, key string, now time.Time) (IncidentDecision, error) {
	task, found, err := r.state.Get(incidentRunPrefix+key, now)
	if err != nil {
		return IncidentDecision{}, err
	}
	if found && task == "" {
		return IncidentDecision{Action: IncidentStart, Key: key, Cluster: cluster}, nil
	}
	if found {
		return IncidentDecision{Action: IncidentRepeat, Key: key, Task: task}, nil
	}
	fold := r.foldKey(a, cluster)
	if folded, err := r.foldOf(a, fold, key, now); err != nil || folded.Action == IncidentFold {
		return folded, err
	}
	return r.start(a, cluster, fold, key, now)
}

// Started records the task of the run that the caller submitted for d, an
// IncidentStart decision.
func (r *IncidentRules) Started(d IncidentDecision, task string, now time.Time) error {
	r.mu.Lock()
	defer r.mu.Unlock()
	if d.Action != IncidentStart {
		return errors.New("only a start decision has a run")
	}
	if task == "" {
		return errors.New("the run has no task")
	}
	return r.state.Put(incidentRunPrefix+d.Key, task, now.Add(incidentRecordLife))
}

// Abandoned takes back the record of d: an IncidentStart decision whose run
// never started, or an IncidentHold decision whose notice the caller cannot
// keep. The next notice of the episode is decided as a new one, and a fold
// anchor of an abandoned start folds nothing more. The day count keeps an
// abandoned start.
func (r *IncidentRules) Abandoned(d IncidentDecision, now time.Time) error {
	r.mu.Lock()
	defer r.mu.Unlock()
	var prefix string
	switch d.Action {
	case IncidentStart:
		prefix = incidentRunPrefix
	case IncidentHold:
		prefix = incidentHoldPrefix
	default:
		return errors.New("only a start decision and a hold decision have a record to take back")
	}
	_, err := r.state.Delete(prefix+d.Key, now)
	return err
}

// Episode is the name of the open episode of a group, for a sender whose
// notices name a group and no episode (Alertmanager, Grafana): the caller
// puts it into the dedupeId beside the group. A firing notice gets the name
// of the open episode of its group, and opens one when none is open. A
// resolved notice gets that name too and ends the episode; with no open
// episode it gets "". An open episode with no firing notice for the life of
// a record ends too. The name is the time at which the episode opened, so
// an episode after a loss of the state has another name than each one
// before it.
func (r *IncidentRules) Episode(group, state string, now time.Time) (string, error) {
	r.mu.Lock()
	defer r.mu.Unlock()
	if group == "" {
		return "", errors.New("the group has no name")
	}
	key := incidentEpisodePrefix + r.sender.Name + incidentSeparator + incidentDigest(group)
	name, open, err := r.state.Get(key, now)
	if err != nil {
		return "", err
	}
	switch state {
	case StateFiring:
		if !open {
			name = now.UTC().Format(incidentEpisodeLayout)
		}
		if err := r.state.Put(key, name, now.Add(incidentRecordLife)); err != nil {
			return "", err
		}
		return name, nil
	case StateResolved:
		if !open {
			return "", nil
		}
		if _, err := r.state.Delete(key, now); err != nil {
			return "", err
		}
		return name, nil
	default:
		return "", fmt.Errorf("the state %q is not %s or %s", state, StateFiring, StateResolved)
	}
}

// keyOf is the key of the run of a's episode. It reports an error for an
// alert that is not of the sender of the rules, whose state is not firing
// or resolved, or that has no dedupeId.
func (r *IncidentRules) keyOf(a Alert) (string, error) {
	if a.Sender != r.sender.Name {
		return "", fmt.Errorf("the alert is of the sender %q, and the rules are of %q", a.Sender, r.sender.Name)
	}
	if a.State != StateFiring && a.State != StateResolved {
		return "", fmt.Errorf("the state %q is not %s or %s", a.State, StateFiring, StateResolved)
	}
	if a.DedupeID == "" {
		return "", errors.New("the alert has no dedupeId")
	}
	return IncidentKey(a.Sender, a.DedupeID), nil
}

// clusterOf is the one entry of the sender's list that t names: the entry
// has the cluster name of t, and the project and the location of t when t
// gives them. No entry, or more than one, is no cluster.
func (r *IncidentRules) clusterOf(t Target) (IncidentCluster, bool) {
	if t.Cluster == "" {
		return IncidentCluster{}, false
	}
	var match []IncidentCluster
	for _, c := range r.sender.Clusters {
		if c.Name != t.Cluster || (t.Project != "" && t.Project != c.Project) || (t.Location != "" && t.Location != c.Location) {
			continue
		}
		match = append(match, c)
	}
	if len(match) != 1 {
		return IncidentCluster{}, false
	}
	return match[0], true
}

// heldUntil is the end of the settle time of the held notice of key.
func (r *IncidentRules) heldUntil(key string, now time.Time) (time.Time, bool, error) {
	value, found, err := r.state.Get(incidentHoldPrefix+key, now)
	if err != nil || !found {
		return time.Time{}, false, err
	}
	until, err := time.Parse(incidentHoldLayout, value)
	if err != nil {
		return time.Time{}, false, fmt.Errorf("the record of a held notice has no time: %w", err)
	}
	return until, true, nil
}

// foldKey is what a's workload folds on, or "" for an alert that does not
// fold: the cluster, the namespace and the workload. A target with a pod
// and no workload folds on the name in front of the generated suffix of a
// Deployment's pod; another pod name does not fold, as on the event path.
func (r *IncidentRules) foldKey(a Alert, cluster IncidentCluster) string {
	if r.sender.FoldSeconds == 0 || a.Target.Namespace == "" {
		return ""
	}
	workload := a.Target.Workload
	if workload == "" {
		m := incidentPodName.FindStringSubmatch(a.Target.Pod)
		if m == nil {
			return ""
		}
		workload = m[1]
	}
	if workload == "" {
		return ""
	}
	return r.sender.Name + incidentSeparator + incidentDigest(cluster.Project, cluster.Location, cluster.Name, a.Target.Namespace, workload)
}

// foldOf is the fold decision of a, or a decision with no action when a
// does not fold. A critical alert folds only into a run that a critical
// alert started; each other alert folds into that run first, then into
// another run. An anchor folds only while the record of its run is there:
// the anchor of a start that was abandoned, or that nobody reported, folds
// nothing.
func (r *IncidentRules) foldOf(a Alert, fold, key string, now time.Time) (IncidentDecision, error) {
	if fold == "" {
		return IncidentDecision{}, nil
	}
	prefixes := []string{incidentFoldCriticalPrefix}
	if a.Severity != SeverityCritical {
		prefixes = append(prefixes, incidentFoldOtherPrefix)
	}
	for _, prefix := range prefixes {
		anchor, found, err := r.state.Get(prefix+fold, now)
		if err != nil {
			return IncidentDecision{}, err
		}
		if !found {
			continue
		}
		task, live, err := r.state.Get(incidentRunPrefix+anchor, now)
		if err != nil {
			return IncidentDecision{}, err
		}
		if live {
			return IncidentDecision{Action: IncidentFold, Key: key, FoldedInto: anchor, Task: task}, nil
		}
	}
	return IncidentDecision{}, nil
}

// start is the decision of a firing notice that is no repeat, is not held
// and does not fold: the cap of the day, or a start. A start writes the
// fold anchor of its workload and the record of the run, with no task yet,
// so that the next notice of a burst folds before the run has a task. The
// record of the run is the last write: after an error of the state, no
// record of a run that the caller does not know is there. The day count
// keeps its unit then.
func (r *IncidentRules) start(a Alert, cluster IncidentCluster, fold, key string, now time.Time) (IncidentDecision, error) {
	day := now.UTC()
	nextDay := time.Date(day.Year(), day.Month(), day.Day()+1, 0, 0, 0, 0, time.UTC)
	added, err := r.state.Add(incidentDayPrefix+r.sender.Name+incidentSeparator+day.Format(incidentDayLayout), r.sender.MaxRunsPerDay, now, nextDay)
	if err != nil {
		return IncidentDecision{}, err
	}
	if !added {
		return IncidentDecision{Action: IncidentOverCap, Key: key}, nil
	}
	if fold != "" {
		prefix := incidentFoldOtherPrefix
		if a.Severity == SeverityCritical {
			prefix = incidentFoldCriticalPrefix
		}
		if err := r.state.Put(prefix+fold, key, now.Add(time.Duration(r.sender.FoldSeconds)*time.Second)); err != nil {
			return IncidentDecision{}, err
		}
	}
	if err := r.state.Put(incidentRunPrefix+key, "", now.Add(incidentPendingLife)); err != nil {
		return IncidentDecision{}, err
	}
	return IncidentDecision{Action: IncidentStart, Key: key, Cluster: cluster}, nil
}
