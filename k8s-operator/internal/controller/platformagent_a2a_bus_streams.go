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

package controller

import (
	"bufio"
	"context"
	"encoding/json"
	"errors"
	"fmt"
	"io"
	"net"
	"net/http"
	"slices"
	"strconv"
	"strings"
	"time"

	appsv1 "k8s.io/api/apps/v1"
	batchv1 "k8s.io/api/batch/v1"
	corev1 "k8s.io/api/core/v1"
	apierrors "k8s.io/apimachinery/pkg/api/errors"
	"k8s.io/apimachinery/pkg/api/meta"
	metav1 "k8s.io/apimachinery/pkg/apis/meta/v1"
	"k8s.io/apimachinery/pkg/types"
	"sigs.k8s.io/controller-runtime/pkg/client"
	logf "sigs.k8s.io/controller-runtime/pkg/log"

	"github.com/prometheus/common/expfmt"
	"github.com/prometheus/common/model"

	agentv1alpha1 "github.com/gke-labs/kube-agents/k8s-operator/api/v1alpha1"
)

// The bus-stream check (#4290): whether the streams and KV buckets the
// provision Job created are still on the A2A bus, read from the NATS exporter
// sidecar's metrics port, and a re-run of the Job when they are not.
//
// BusProvisioned is a provisioned-once record, so before this a bus that lost
// its streams after provisioning (server 0's data volume replaced, say) left
// the CR reading as before, with nothing re-provisioning until the completed
// Job's 24-hour TTL ran out, and nothing ever saying that the two clients that
// hold a TASKS durable need a restart. The operator has no bus identity that may read stream
// info, so the read goes through the exporter, which reads 8222 over loopback
// inside the NATS pod (a2aNATSExporterContainer). The bus fence admits the
// operator to the exporter's port for this, and to 8222 for its own monitor
// reads, which this check doesn't use (buildA2ANATSNetworkPolicy lists them).
//
// Every scrape of the exporter makes it fetch /jsz?all from its server again,
// whose cost grows with the bus's consumer count (#5339; about 12 s of CPU at
// 2,000 consumers, where the exporter is already CPU-bound), so the poll is
// slow on purpose: every five minutes, three polls in a row before a stream is
// called missing. A lost volume is rare, and recovery in about twenty minutes
// is what it is traded for.

const (
	busStreamsPresentConditionType = "BusStreamsPresent"

	busStreamsReasonAllPresent           = "AllPresent"
	busStreamsReasonMissing              = "StreamsMissing"
	busStreamsReasonReprovisioning       = "Reprovisioning"
	busStreamsReasonDidNotRestore        = "ReprovisionDidNotRestore"
	busStreamsReasonDetectionUnavailable = "DetectionUnavailable"
	busStreamsReasonExporterUnreachable  = "ExporterUnreachable"

	// conditionReasonA2ABusStreamsMissing is Degraded's reason while
	// BusStreamsPresent is False.
	conditionReasonA2ABusStreamsMissing = "A2ABusStreamsMissing"

	busStreamsPollerLogName = "bus-streams"

	// busStreamsPollInterval is the poll's period, and busStreamsConfirmPolls
	// how many in a row must find a stream missing (or find nothing to judge
	// by, for ExporterUnreachable) before the condition says so. The file's
	// header gives the cost these are sized against.
	busStreamsPollInterval   = 5 * time.Minute
	busStreamsFirstPollDelay = 2 * time.Minute
	busStreamsConfirmPolls   = 3

	// A re-run is a delete of the completed provision Job, at most one per
	// busStreamsReprovisionMinGap and busStreamsReprovisionMax per
	// busStreamsReprovisionWindow, and none for a set a completed re-run
	// already failed to restore.
	busStreamsReprovisionMinGap = 15 * time.Minute
	busStreamsReprovisionWindow = 6 * time.Hour
	busStreamsReprovisionMax    = 3

	// busStreamsReprovisionAnnotation carries the re-run record on the CR
	// (busReprovisionRecord, JSON), so the rate limit outlives an operator
	// restart.
	busStreamsReprovisionAnnotation = "kubeagents.x-k8s.io/a2a-bus-reprovision"
	busStreamsTasksLostAnnotation   = "kubeagents.x-k8s.io/a2a-bus-tasks-lost"

	busStreamsMissingEventReason          = "A2ABusStreamsMissing"
	busStreamsRestoredEventReason         = "A2ABusStreamsRestored"
	busStreamsClientsRestartedEventReason = "A2ABusClientsRestarted"
	busStreamsRestartFailedEventReason    = "A2ABusClientsRestartFailed"

	// busStreamsScrapeTimeout bounds one scrape from connect to the last byte,
	// and busStreamsMaxLineBytes the one line of the body held at once. A
	// scrape makes the exporter read /jsz?all, about 12 s of its CPU at 2,000
	// consumers, so the bound leaves a throttled exporter room. The body runs
	// to megabytes at a few thousand consumers (every consumer is a dozen
	// series), so it is read line by line and kept nowhere.
	busStreamsScrapeTimeout = 45 * time.Second
	busStreamsMaxLineBytes  = 64 * 1024
	// busStreamsReadBufferBytes is the reader's buffer: the body's lines are
	// short, and ReadLine hands a longer one over in pieces. An overlong line
	// keeps its first busStreamsTooLongPrefixBytes, enough to name its metric.
	busStreamsReadBufferBytes    = 4 * 1024
	busStreamsTooLongPrefixBytes = 256

	// The exporter's series this reads (prometheus-nats-exporter v0.20.3,
	// collector/jsz.go). The jsz collector writes nothing for a server whose
	// /jsz or /varz read failed, so a jetstream_server_* series in the body is
	// the proof this scrape read the server's stream list.
	busStreamsServerStreamsSeries  = "jetstream_server_total_streams"
	busStreamsServerDisabledSeries = "jetstream_server_jetstream_disabled"
	busStreamsStreamBytesSeries    = "jetstream_stream_total_bytes"
	// busStreamsStreamLimitBytesSeries is a stream's max_bytes, which the
	// exporter writes from the config its /jsz read asks for; read for the
	// cap bucket's fill (pollCapBucketFill).
	busStreamsStreamLimitBytesSeries = "jetstream_stream_limit_bytes"
	busStreamsStreamNameLabel        = "stream_name"
	busStreamsMetaLeaderLabel        = "meta_leader"
)

// busServerReading is what one scrape of one server's exporter says.
type busServerReading struct {
	// jsz is true when the body carried the server-level JetStream series,
	// which the exporter writes only after reading /jsz.
	jsz bool
	// disabled is true when the server reports JetStream off.
	disabled bool
	// metaLeader is the JetStream meta leader the server names, empty while
	// a cluster has none (and on a single server, which has no meta group).
	metaLeader string
	// streams is every stream the server lists, in any account.
	streams map[string]bool
	// capHeld and capLimit are the cap bucket's bytes and max_bytes as this
	// server reports them, each read only when its flag is set.
	capHeld, capLimit         int64
	capHeldRead, capLimitRead bool
}

// busStreamSource reads one exporter. The pod scraper is its one
// implementation; tests supply a stub.
type busStreamSource interface {
	Scrape(ctx context.Context, addr string) (busServerReading, error)
}

// podBusStreamSource GETs /metrics at a pod IP and port over the pod network,
// with the usage scraper's transport rules: no proxy, no redirect, no
// keep-alive, bounded headers.
type podBusStreamSource struct {
	client *http.Client
}

func newPodBusStreamSource() *podBusStreamSource {
	transport := &http.Transport{
		Proxy:                  nil,
		DialContext:            (&net.Dialer{Timeout: busStreamsScrapeTimeout}).DialContext,
		DisableKeepAlives:      true,
		MaxResponseHeaderBytes: usageScrapeMaxHeaderBytes,
	}
	return &podBusStreamSource{client: &http.Client{
		Timeout:       busStreamsScrapeTimeout,
		Transport:     transport,
		CheckRedirect: func(*http.Request, []*http.Request) error { return http.ErrUseLastResponse },
	}}
}

func (s *podBusStreamSource) Scrape(ctx context.Context, addr string) (busServerReading, error) {
	req, err := http.NewRequestWithContext(ctx, http.MethodGet, usageScrapeScheme+addr+usageMetricsPath, nil)
	if err != nil {
		return busServerReading{}, err
	}
	resp, err := s.client.Do(req)
	if err != nil {
		return busServerReading{}, err
	}
	defer resp.Body.Close()
	if resp.StatusCode != http.StatusOK {
		return busServerReading{}, fmt.Errorf("exporter answered %d", resp.StatusCode)
	}
	return foldBusStreamsBody(resp.Body)
}

// foldBusStreamsBody reads the exporter's body line by line for the four
// series busServerReading needs and skips the rest unread. A candidate line is
// parsed on its own with expfmt, so the parser, not a hand-read, names the
// metric and its labels. A candidate line that is too long or doesn't parse
// fails the scrape; any other overlong line is skipped.
func foldBusStreamsBody(body io.Reader) (busServerReading, error) {
	reading := busServerReading{streams: map[string]bool{}}
	reader := bufio.NewReaderSize(body, busStreamsReadBufferBytes)
	for {
		line, tooLong, err := readBusStreamsLine(reader)
		if len(line) > 0 || tooLong {
			name := busStreamsCandidate(line)
			if name != "" && tooLong {
				return busServerReading{}, fmt.Errorf("a %s line is longer than %d bytes", name, busStreamsMaxLineBytes)
			}
			if name != "" {
				if perr := foldBusStreamsLine(&reading, name, line); perr != nil {
					return busServerReading{}, perr
				}
			}
		}
		if errors.Is(err, io.EOF) {
			return reading, nil
		}
		if err != nil {
			return busServerReading{}, err
		}
	}
}

// readBusStreamsLine returns the next line without its newline, holding at
// most busStreamsMaxLineBytes of it; a longer line is drained and reported as
// tooLong with its first bytes, enough to name its series.
func readBusStreamsLine(reader *bufio.Reader) (line []byte, tooLong bool, err error) {
	for {
		chunk, isPrefix, rerr := reader.ReadLine()
		if len(line)+len(chunk) > busStreamsMaxLineBytes {
			if !tooLong {
				line = append(line, chunk[:min(len(chunk), busStreamsTooLongPrefixBytes)]...)
			}
			tooLong = true
		} else if !tooLong {
			line = append(line, chunk...)
		}
		if rerr != nil {
			return line, tooLong, rerr
		}
		if !isPrefix {
			return line, tooLong, nil
		}
	}
}

// busStreamsCandidate names the wanted series a line starts with, empty for
// any other line (comments included).
func busStreamsCandidate(line []byte) string {
	switch name := usageLeadingName(string(line)); name {
	case busStreamsServerStreamsSeries, busStreamsServerDisabledSeries, busStreamsStreamBytesSeries, busStreamsStreamLimitBytesSeries:
		if len(name) < len(line) {
			return name
		}
	}
	return ""
}

func foldBusStreamsLine(reading *busServerReading, want string, line []byte) error {
	parser := expfmt.NewTextParser(model.UTF8Validation)
	families, err := parser.TextToMetricFamilies(strings.NewReader(string(line) + "\n"))
	if err != nil {
		return fmt.Errorf("a %s line does not parse: %w", want, err)
	}
	family, ok := families[want]
	if !ok {
		return fmt.Errorf("a %s line parsed as another series", want)
	}
	for _, metric := range family.GetMetric() {
		labels := map[string]string{}
		for _, pair := range metric.GetLabel() {
			labels[pair.GetName()] = pair.GetValue()
		}
		value := metric.GetUntyped().GetValue()
		switch want {
		case busStreamsServerStreamsSeries:
			reading.jsz = true
			reading.metaLeader = labels[busStreamsMetaLeaderLabel]
		case busStreamsServerDisabledSeries:
			if value != 0 {
				reading.disabled = true
			}
		case busStreamsStreamBytesSeries:
			if name := labels[busStreamsStreamNameLabel]; name != "" {
				reading.streams[name] = true
			}
			if labels[busStreamsStreamNameLabel] == "KV_"+a2aCapBucket {
				reading.capHeld, reading.capHeldRead = int64(value), true
			}
		case busStreamsStreamLimitBytesSeries:
			if labels[busStreamsStreamNameLabel] == "KV_"+a2aCapBucket {
				reading.capLimit, reading.capLimitRead = int64(value), true
			}
		}
	}
	return nil
}

// busStreamsVerdict is one poll's answer across the bus's servers.
type busStreamsVerdict struct {
	// known is false when too few servers answered to judge by.
	known bool
	// missing is every provisioned stream no answering server lists, sorted.
	missing []string
}

// busStreamsVerdictFor judges one poll. A server counts only when its scrape
// proves /jsz was read, it has JetStream on, and, on a cluster, it names a
// meta leader: a member with none (mid-election, or cut off) may list nothing
// for reasons that have nothing to do with the streams. One server must answer
// on a single-server bus and a majority on a cluster. A stream is missing only
// when no answering server lists it: every stream is replicated to every
// server (a2aStreamReplicas), so a member still catching up may lack one the
// others have, and that is not a loss.
func busStreamsVerdictFor(replicas int, readings []busServerReading) busStreamsVerdict {
	answered := 0
	seen := map[string]bool{}
	for _, reading := range readings {
		if !reading.jsz || reading.disabled {
			continue
		}
		if replicas > 1 && reading.metaLeader == "" {
			continue
		}
		answered++
		for name := range reading.streams {
			seen[name] = true
		}
	}
	need := 1
	if replicas > 1 {
		need = replicas/2 + 1
	}
	if answered < need {
		return busStreamsVerdict{}
	}
	var missing []string
	for _, name := range a2aProvisionedStreams {
		if !seen[name] {
			missing = append(missing, name)
		}
	}
	slices.Sort(missing)
	return busStreamsVerdict{known: true, missing: missing}
}

// busReprovisionRecord is the re-run history on the CR's annotation, attempts
// inside busStreamsReprovisionWindow only.
type busReprovisionRecord struct {
	Attempts []busReprovisionAttempt `json:"attempts"`
	// Stopped is the names a re-run left missing: the operator re-runs the
	// provision Job for none of them until each is seen back (dropped one by
	// one) or the annotation is removed. On the record rather than an
	// attempt, so a later attempt for other names keeps it, and pruning
	// keeps it whatever the attempts' age.
	Stopped []string `json:"stopped,omitempty"`
}

// busTasksLoss is the latest confirmed loss of TASKS, on its own annotation
// (busStreamsTasksLostAnnotation) so that clearing the re-run record, as a
// stop's message suggests, can't drop a restart still owed. At is the first
// poll of the run that confirmed it, and Back whether a poll has seen TASKS
// present since. A TASKS client container that started before At lost its
// durable with the stream and is restarted once TASKS is back
// (restartTasksClients); one that started since waits for the stream and its
// durable, then binds.
type busTasksLoss struct {
	At   time.Time `json:"at"`
	Back bool      `json:"back,omitempty"`
}

type busReprovisionAttempt struct {
	At      time.Time `json:"at"`
	Missing []string  `json:"missing"`
	// JobUID is the completed provision Job the attempt deleted; a Complete
	// Job with another UID is the attempt's re-run.
	JobUID types.UID `json:"jobUID,omitempty"`
	// Settled is set by the first poll that judges the bus after the re-run,
	// and Restored says whether every stream the attempt named has been seen
	// back since: on that poll, or on any later one that finds none of them
	// missing, such as after a fix by hand. The stop itself is the record's
	// Stopped list; an unrestored settled attempt is what an operator before
	// it wrote, and what Stopped is seeded from.
	Settled  bool `json:"settled,omitempty"`
	Restored bool `json:"restored,omitempty"`
}

func readBusReprovisionRecord(agent *agentv1alpha1.PlatformAgent) busReprovisionRecord {
	var record busReprovisionRecord
	if raw := agent.Annotations[busStreamsReprovisionAnnotation]; raw != "" {
		// An unreadable record reads as none: the worst it costs is one
		// re-run more than the limit, of a Job that only creates what is
		// missing.
		_ = json.Unmarshal([]byte(raw), &record)
	}
	return record
}

func (rec busReprovisionRecord) last() *busReprovisionAttempt {
	if len(rec.Attempts) == 0 {
		return nil
	}
	return &rec.Attempts[len(rec.Attempts)-1]
}

// allows reports whether a re-run may start at now, and when one may if not.
func (rec busReprovisionRecord) allows(now time.Time) (bool, time.Time) {
	var inWindow []time.Time
	for _, attempt := range rec.Attempts {
		if now.Sub(attempt.At) < busStreamsReprovisionWindow {
			inWindow = append(inWindow, attempt.At)
		}
	}
	if len(inWindow) > 0 {
		if next := inWindow[len(inWindow)-1].Add(busStreamsReprovisionMinGap); now.Before(next) {
			return false, next
		}
	}
	if len(inWindow) >= busStreamsReprovisionMax {
		return false, inWindow[len(inWindow)-busStreamsReprovisionMax].Add(busStreamsReprovisionWindow)
	}
	return true, time.Time{}
}

func (rec busReprovisionRecord) pruned(now time.Time) busReprovisionRecord {
	var kept []busReprovisionAttempt
	for i, attempt := range rec.Attempts {
		// The last attempt is kept whatever its age: it may still be in
		// force (unsettled, or a stop), and a re-run that
		// took longer than the window to settle must not lose it. allows
		// counts only attempts inside the window, so keeping it costs no
		// rate limit.
		if now.Sub(attempt.At) < busStreamsReprovisionWindow || i == len(rec.Attempts)-1 {
			kept = append(kept, attempt)
		}
	}
	return busReprovisionRecord{Attempts: kept, Stopped: rec.Stopped}
}

// busStreamStreak is one CR's run of polls, per process.
type busStreamStreak struct {
	// missing is the set every poll in the current run found missing.
	missing map[string]bool
	misses  int
	// tasksMisses counts polls in a row that found TASKS missing, from
	// tasksFirstMissing: a loss of TASKS is confirmed over
	// busStreamsConfirmPolls, as any loss is, before its clients are owed a
	// restart, but dated from the first of those polls.
	tasksMisses       int
	tasksFirstMissing time.Time
	// restartWarnedFor is the loss whose failed restart has already
	// raised its Warning, so a restart that keeps failing warns once per loss.
	restartWarnedFor time.Time
	// unknown counts polls in a row that had nothing to judge by.
	unknown int
	// metaOutside is when this poller first saw each server outside the
	// JetStream meta group, cleared when it rejoins or a roll intervenes
	// (pollBusMeta, #7907). In memory: an operator restart starts the clock
	// again, which only delays the report.
	metaOutside map[string]time.Time
	// metaLag is each outside server's meta lag at the last poll, for the
	// repair's "not catching up" guard (repairBusMeta).
	metaLag map[string]uint64
	// metaUnlistedPrev records the outside servers the leader didn't list
	// at all at the last poll (repairBusMeta's "not catching up" guard).
	metaUnlistedPrev map[string]bool
	// metaRepairHeld is the guard last reported as holding the repair back,
	// so its Event goes once per change rather than every poll.
	metaRepairHeld string
}

// BusStreamPoller runs the check on the leader, off the reconcile path.
type BusStreamPoller struct {
	r              *PlatformAgentReconciler
	source         busStreamSource
	now            func() time.Time
	firstPollDelay time.Duration
	pollInterval   time.Duration
	streaks        map[types.UID]*busStreamStreak
}

// NewBusStreamPoller returns the poller for r's PlatformAgents.
func NewBusStreamPoller(r *PlatformAgentReconciler) *BusStreamPoller {
	return &BusStreamPoller{
		r:              r,
		source:         newPodBusStreamSource(),
		now:            time.Now,
		firstPollDelay: busStreamsFirstPollDelay,
		pollInterval:   busStreamsPollInterval,
		streaks:        map[types.UID]*busStreamStreak{},
	}
}

func (p *BusStreamPoller) NeedLeaderElection() bool { return true }

// Start polls once after firstPollDelay and then every pollInterval until ctx
// is cancelled.
func (p *BusStreamPoller) Start(ctx context.Context) error {
	first := time.NewTimer(p.firstPollDelay)
	defer first.Stop()
	select {
	case <-ctx.Done():
		return nil
	case <-first.C:
		p.pollOnce(ctx)
	}
	ticker := time.NewTicker(p.pollInterval)
	defer ticker.Stop()
	for {
		select {
		case <-ctx.Done():
			return nil
		case <-ticker.C:
			p.pollOnce(ctx)
		}
	}
}

func (p *BusStreamPoller) pollOnce(ctx context.Context) {
	log := logf.FromContext(ctx).WithName(busStreamsPollerLogName)
	if p.streaks == nil {
		p.streaks = map[types.UID]*busStreamStreak{}
	}
	var list agentv1alpha1.PlatformAgentList
	if err := p.r.podReader().List(ctx, &list); err != nil {
		log.Error(err, "failed to list PlatformAgents")
		return
	}
	live := map[types.UID]bool{}
	// A parked agent (a newer one beside an older, in its namespace or in
	// another) runs no bus to check: its servers are scaled to zero.
	active := activeAgentKeys(list.Items)
	for i := range list.Items {
		agent := &list.Items[i]
		if !active[client.ObjectKeyFromObject(agent)] {
			continue
		}
		live[agent.UID] = true
		if err := p.pollAgent(ctx, agent); err != nil {
			log.Error(err, "bus stream check failed", "platformagent", client.ObjectKeyFromObject(agent))
		}
	}
	for uid := range p.streaks {
		if !live[uid] {
			delete(p.streaks, uid)
		}
	}
}

func (p *BusStreamPoller) streak(agent *agentv1alpha1.PlatformAgent) *busStreamStreak {
	s := p.streaks[agent.UID]
	if s == nil {
		s = &busStreamStreak{}
		p.streaks[agent.UID] = s
	}
	return s
}

// pollAgent is one CR's poll. It writes BusStreamsPresent and, through
// pollBusMeta and pollCapBucketFill, A2ABusServersCurrent and
// A2ACapBucketHealthy, and nothing else of the status, re-runs the provision Job when a loss is confirmed, and
// restarts TASKS' clients once TASKS is back after a loss (restartTasksClients).
func (p *BusStreamPoller) pollAgent(ctx context.Context, agent *agentv1alpha1.PlatformAgent) error {
	if agent.DeletionTimestamp != nil || !busProvisioned(agent) {
		delete(p.streaks, agent.UID)
		if err := p.removeConditionOf(ctx, agent, busMetaCurrentConditionType); err != nil {
			return err
		}
		if err := p.removeConditionOf(ctx, agent, capBucketConditionType); err != nil {
			return err
		}
		return p.removeCondition(ctx, agent)
	}
	if _, _, ok := operatorBusPrincipal(); !ok {
		// The bus fence admits the operator to the exporter, and to each
		// server's monitor port the meta check reads, by its namespace and
		// its pod's bus-client label (a2aOperatorNATSPeers), and renders
		// that peer only when the operator knows its namespace and service
		// account; without them there is no such peer, and every read would
		// fail. A meta verdict written before is removed, not left to hold
		// Degraded.
		delete(p.streaks, agent.UID)
		if err := p.removeConditionOf(ctx, agent, busMetaCurrentConditionType); err != nil {
			return err
		}
		// Nor can the cap bucket's fill be read: an old one is removed
		// rather than left standing over byte counts that no longer move.
		if err := p.removeConditionOf(ctx, agent, capBucketConditionType); err != nil {
			return err
		}
		return p.writeCondition(ctx, agent, metav1.ConditionUnknown, busStreamsReasonDetectionUnavailable,
			fmt.Sprintf("The operator does not know its own namespace and service account (%s, %s), so the A2A bus fence admits it to no exporter and it cannot see whether the provisioned streams are still on the bus.",
				operatorNamespaceEnvVar, operatorServiceAccountEnvVar))
	}
	streak := p.streak(agent)
	now := p.now()
	// Without the exporter there is no stream check, but the meta check reads
	// the monitor port directly and still runs below.
	exporterOmitted := a2aNATSExporterOmitted()
	if exporterOmitted {
		streak.missing, streak.misses, streak.unknown, streak.tasksMisses = nil, 0, 0, 0
		if err := p.writeCondition(ctx, agent, metav1.ConditionUnknown, busStreamsReasonDetectionUnavailable,
			fmt.Sprintf("The A2A bus runs without its metrics exporter (%s is set and %s is not), so the operator cannot see whether the provisioned streams are still on the bus. Set %s to a copy of the exporter image to turn the check on.",
				a2aNATSImageEnvVar, a2aNATSExporterImageEnvVar, a2aNATSExporterImageEnvVar)); err != nil {
			return err
		}
		// The cap bucket's fill is read off the exporter too.
		if err := p.removeConditionOf(ctx, agent, capBucketConditionType); err != nil {
			return err
		}
	}

	sts, settled, err := p.busSettled(ctx, agent)
	if err != nil {
		return err
	}
	job, jobState, err := p.provisionJob(ctx, agent)
	if err != nil {
		return err
	}
	// A bus migration's streams are cleared or mid-restore for much of its
	// run, and the meta condition's message and advice are for a serving bus,
	// so the meta check doesn't run while a migration holds provisioning (the
	// whole run, and a Failed run that keeps its freeze). A report standing
	// from before can't be kept fresh meanwhile, so it goes with its outside
	// record rather than stay False, Degraded with it, for a run that may wait
	// for a person; the migration reports itself (A2ABusMigrating). The
	// removal doesn't wait for a settled bus: the migration's own steps leave
	// the bus unsettled for stretches, and a Failed run can stop with a server
	// never Ready.
	migrating := busMigrationHoldsProvision(agent)
	if migrating {
		streak.metaOutside, streak.metaLag, streak.metaUnlistedPrev, streak.metaRepairHeld = nil, nil, nil, ""
		if err := p.removeConditionOf(ctx, agent, busMetaCurrentConditionType); err != nil {
			logf.FromContext(ctx).Error(err, "removing the A2A bus meta-group condition during a bus migration; trying again next poll", "agent", agent.Name)
		} else if err := p.writeBusMetaOutside(ctx, agent, nil); err != nil {
			logf.FromContext(ctx).Error(err, "removing the A2A bus meta-group record during a bus migration; trying again next poll", "agent", agent.Name)
		}
	}
	if !settled {
		// No verdict while the bus rolls or converts: a server still joining
		// is not outside, and a stream not yet back is not a loss. The runs
		// start again afterwards.
		streak.missing, streak.misses, streak.unknown, streak.tasksMisses = nil, 0, 0, 0
		streak.metaOutside, streak.metaLag, streak.metaUnlistedPrev, streak.metaRepairHeld = nil, nil, nil, ""
		return nil
	}
	// The meta check needs only a settled bus, not the provision Job: a roll
	// whose new build re-creates the Job leaves it held until the meta group
	// forms, which is exactly when a server stuck outside must be named
	// (#7907). Its own failure (a read error, or a status write that lost its
	// retries) waits for the next poll and doesn't hold the stream check back.
	if !migrating {
		if err := p.pollBusMeta(ctx, agent, sts, streak, now); err != nil {
			logf.FromContext(ctx).Error(err, "the A2A bus meta-group check failed; trying again next poll", "agent", agent.Name)
		}
	}
	if jobState == busJobAbsent || jobState == busJobRunning {
		// No stream verdict while the provision Job is held or running: a
		// stream it is about to create is not a loss.
		streak.missing, streak.misses, streak.unknown, streak.tasksMisses = nil, 0, 0, 0
		return nil
	}
	// The cap bucket's age raise, on a settled bus whose provision Job is
	// complete and that no migration holds, with or without the exporter
	// (pollCapBucketAge): the reconcile creates the run's Job only then.
	capBucket := &capBucketView{}
	if !migrating && jobState == busJobComplete {
		p.pollCapBucketAge(ctx, agent, capBucket)
	}
	if exporterOmitted {
		return nil
	}
	record := readBusReprovisionRecord(agent)

	readings := p.scrapeServers(ctx, agent, sts)
	verdict := busStreamsVerdictFor(int(busServers(sts)), readings)
	if !verdict.known {
		streak.missing, streak.misses, streak.tasksMisses = nil, 0, 0
		streak.unknown++
		if streak.unknown < busStreamsConfirmPolls {
			return nil
		}
		return p.writeCondition(ctx, agent, metav1.ConditionUnknown, busStreamsReasonExporterUnreachable,
			"No usable answer from the A2A bus's metrics exporter on the last polls (too few servers answered with their JetStream stream list), so whether the provisioned streams are on the bus is not known.")
	}
	streak.unknown = 0
	// The cap bucket's fill rides on the same reading. Its own failure (a
	// status write that lost its retries) waits for the next poll.
	if err := p.pollCapBucketFill(ctx, agent, readings, capBucket); err != nil {
		logf.FromContext(ctx).Error(err, "the A2A cap bucket check failed; trying again next poll", "agent", agent.Name)
	}

	// The attempt in flight, if any, is settled on the first poll that judges
	// the bus after its re-run, the provision Job that replaced the one the
	// attempt deleted (told apart by UID: a creation time in whole seconds
	// can't be ordered against the attempt's own clock).
	last := record.last()
	reRan := last != nil && !last.Settled && jobState == busJobComplete && job.UID != last.JobUID
	if reRan {
		// The names this re-run left missing join the stop; the rest of
		// what it named is back, and stays free to be re-run if lost again.
		still := intersect(last.Missing, verdict.missing)
		record.Stopped = union(record.Stopped, still)
		last.Restored = len(still) == 0
		last.Settled = true
		// The re-run recreated TASKS, so an open loss of it ends here, even
		// if no poll saw TASKS present: a client that bound to the new
		// stream and then lost it to a second loss is covered by that
		// loss's own date, not the first one's. Written in the same patch
		// as the settlement, so neither can land without the other.
		closed := readBusTasksLoss(agent)
		if closed != nil && !closed.Back {
			closed.Back = true
		} else {
			closed = nil
		}
		pruned := record.pruned(now)
		if err := p.writeBusState(ctx, agent, &pruned, closed, false); err != nil {
			return err
		}
		if last.Restored {
			p.r.recordEvent(agent, corev1.EventTypeNormal, busStreamsRestoredEventReason,
				fmt.Sprintf("Re-running the A2A provision Job restored %s.", strings.Join(last.Missing, ", ")))
		}
	} else if last != nil && !last.Settled && jobState == busJobComplete && job.UID == last.JobUID && len(subtract(verdict.missing, record.Stopped)) == 0 {
		// An attempt whose Job delete didn't land, and the streams are back
		// before its retry: the Job never re-ran, so it recreated nothing.
		// Settle it as restored, so a later re-run of that Job (its TTL, a
		// spec change) isn't taken for this attempt's, and clear what it
		// named: nothing was re-run for it, so no TASKS note may come of it.
		last.Settled, last.Restored = true, true
		last.Missing = nil
		if err := p.writeRecord(ctx, agent, record.pruned(now)); err != nil {
			return err
		}
	}
	// A record written before Stopped existed holds its stop as a settled,
	// unrestored last attempt: seed Stopped from the names it named that
	// are still missing, which is all that stop meant.
	seeded := false
	if record.Stopped == nil && last != nil && last.Settled && !last.Restored {
		record.Stopped = intersect(last.Missing, verdict.missing)
		seeded = true
	}
	// Each stopped name seen back is lifted on its own (a fix by hand,
	// say), so a later loss of it is re-provisioned.
	lifted := intersect(record.Stopped, verdict.missing)
	if seeded || len(lifted) != len(record.Stopped) {
		record.Stopped = lifted
		if len(lifted) == 0 && last != nil && last.Settled {
			// Every name the re-run left missing is back.
			last.Restored = true
		}
		if err := p.writeRecord(ctx, agent, record.pruned(now)); err != nil {
			return err
		}
	}

	// TASKS' loss episode, and its clients' restart once it's back: decided
	// from the clients' own start times, not from any attempt, so a re-run
	// that failed, a delete that didn't land, a loss mid-run or a fix by hand
	// all end the same way.
	loss := readBusTasksLoss(agent)
	if slices.Contains(verdict.missing, a2aTasksStream) {
		if loss == nil || loss.Back {
			if streak.tasksMisses == 0 {
				streak.tasksFirstMissing = now
			}
			streak.tasksMisses++
			if streak.tasksMisses >= busStreamsConfirmPolls {
				if err := p.writeTasksLoss(ctx, agent, busTasksLoss{At: streak.tasksFirstMissing}); err != nil {
					return err
				}
			}
		}
	} else {
		streak.tasksMisses = 0
		if loss != nil {
			if !loss.Back {
				loss.Back = true
				if err := p.writeTasksLoss(ctx, agent, *loss); err != nil {
					return err
				}
			}
			pending, err := p.restartTasksClients(ctx, agent, loss.At)
			if err == nil && !pending {
				// Nothing is owed: every client container has started since
				// the loss and is running. The loss is done with, so polls
				// stop reading the clients for it.
				if err := p.writeBusState(ctx, agent, nil, nil, true); err != nil {
					return err
				}
			}
			if err != nil {
				// Warned once per loss; the condition says so in a fixed
				// message, so a restart that keeps failing rewrites nothing,
				// and the next poll retries it.
				// TASKS is present on this poll, so no run in flight
				// stands: drop it, as the polls past this branch would.
				streak.missing, streak.misses = nil, 0
				if !streak.restartWarnedFor.Equal(loss.At) {
					streak.restartWarnedFor = loss.At
					p.r.recordEvent(agent, corev1.EventTypeWarning, busStreamsRestartFailedEventReason,
						fmt.Sprintf("TASKS is back on the A2A bus, but restarting the A2A gateway and the agent pod failed, so their TASKS consumers are not recreated yet; the operator retries on every poll: %v", err))
				}
				return p.writeCondition(ctx, agent, metav1.ConditionFalse, busStreamsReasonReprovisioning,
					fmt.Sprintf("TASKS is back on the A2A bus, but restarting the A2A gateway and the agent pod failed, so their TASKS consumers are not recreated yet. The operator retries on every poll; the %s event carries the error.", busStreamsRestartFailedEventReason))
			}
		}
	}

	if len(verdict.missing) == 0 {
		streak.missing, streak.misses = nil, 0
		return p.writeCondition(ctx, agent, metav1.ConditionTrue, busStreamsReasonAllPresent,
			fmt.Sprintf("All %d streams and KV buckets the provision Job creates were seen on the A2A bus.", len(a2aProvisionedStreams)))
	}

	// Missing on this poll: confirm across busStreamsConfirmPolls in a row,
	// keeping only what every poll in the run found missing. A poll that
	// shares nothing with the run so far starts a new run from itself.
	//
	// A stopped name is left out: it would pin the run to itself, and a
	// loss of anything else would never be confirmed while the stop holds.
	candidates := subtract(verdict.missing, record.Stopped)
	if len(candidates) == 0 {
		streak.missing, streak.misses = nil, 0
		return p.writeCondition(ctx, agent, metav1.ConditionFalse, busStreamsReasonDidNotRestore, stoppedMessage(record))
	}
	shared := map[string]bool{}
	for _, name := range candidates {
		if streak.misses == 0 || streak.missing[name] {
			shared[name] = true
		}
	}
	if len(shared) == 0 {
		streak.misses = 0
		for _, name := range candidates {
			shared[name] = true
		}
	}
	streak.missing = shared
	streak.misses++
	if streak.misses < busStreamsConfirmPolls {
		return nil
	}
	confirmed := make([]string, 0, len(streak.missing))
	for name := range streak.missing {
		confirmed = append(confirmed, name)
	}
	slices.Sort(confirmed)
	names := strings.Join(confirmed, ", ")

	if last != nil && !last.Settled && jobState == busJobComplete && job.UID == last.JobUID {
		// The last attempt is recorded but its Job is still the completed
		// one it was to delete: the delete didn't land (an API error after
		// the record was written). Retry the delete under the same attempt,
		// rather than spend the rate limit on a new one. The attempt takes
		// this run's confirmed set first: the streams missing now may not be
		// the ones missing when the delete failed, and the condition, the
		// events and the settlement name them.
		opened := p.lossRerunConfirms(agent, streak)
		if !slices.Equal(last.Missing, confirmed) || opened != nil {
			last.Missing = confirmed
			pruned := record.pruned(now)
			if err := p.writeBusState(ctx, agent, &pruned, opened, false); err != nil {
				return err
			}
		}
		return p.deleteProvisionJob(ctx, agent, job, last.Missing, record.Stopped, streak)
	}
	if jobState != busJobComplete {
		return p.writeCondition(ctx, agent, metav1.ConditionFalse, busStreamsReasonMissing,
			fmt.Sprintf("Missing from the A2A bus: %s. The provision Job %s failed, so the operator does not re-run it; see the PlatformAgent's events.%s",
				names, job.Name, stoppedNote(record.Stopped)))
	}
	if ok, next := record.allows(now); !ok {
		return p.writeCondition(ctx, agent, metav1.ConditionFalse, busStreamsReasonMissing,
			fmt.Sprintf("Missing from the A2A bus: %s. The provision Job's next re-run is allowed at %s.%s",
				names, next.UTC().Format(time.RFC3339), stoppedNote(record.Stopped)))
	}

	record = record.pruned(now)
	record.Attempts = append(record.Attempts, busReprovisionAttempt{At: now, Missing: confirmed, JobUID: job.UID})
	if err := p.writeBusState(ctx, agent, &record, p.lossRerunConfirms(agent, streak), false); err != nil {
		return err
	}
	return p.deleteProvisionJob(ctx, agent, job, confirmed, record.Stopped, streak)
}

// restartTasksClients deletes the pods of TASKS' two clients, the A2A
// gateway (its relay) and the agent pod (the bridge), whose client container
// has been running since before lostAt: their durable went with the stream,
// and neither recreates it on its own (lib.Client.SubscribeDurable). A
// container that started since waits for the stream and its durable and then
// binds (both bind Precreated, lib.SubscribeConfig), and one not running yet
// is left to start. One delete per pod, with its UID; a pod already gone or
// replaced is skipped.
func (p *BusStreamPoller) restartTasksClients(ctx context.Context, agent *agentv1alpha1.PlatformAgent, lostAt time.Time) (pending bool, err error) {
	clients := []struct {
		name     string
		isClient func(corev1.Container) bool
		selector map[string]string
	}{
		{a2aGatewayName(agent), func(c corev1.Container) bool { return c.Name == a2aGatewayContainerName }, a2aGatewayPodSelector(agent)},
		// The bridge as a2aIsBridgeSidecar knows it: the operator's, or one
		// the CR declares under its own name.
		{agent.Name + gatewayAppSuffix, a2aIsBridgeSidecar, gatewayPodSelector(agent)},
	}
	var restarted []string
	for _, c := range clients {
		pods, err := p.tasksClientPods(ctx, agent, c.name, c.selector)
		if err != nil {
			return true, err
		}
		for i := range pods {
			pod := &pods[i]
			if pod.DeletionTimestamp != nil {
				pending = true
				continue
			}
			bound, running := boundBefore(pod, c.isClient, lostAt)
			if !running {
				// Not running yet: it may still bind, or need judging.
				pending = true
			}
			if !bound {
				continue
			}
			uid := pod.UID
			if err := p.r.Delete(ctx, pod, client.Preconditions{UID: &uid}); err != nil {
				if apierrors.IsNotFound(err) || apierrors.IsConflict(err) {
					continue
				}
				return true, fmt.Errorf("failed to restart %s: %w", pod.Name, err)
			}
			restarted = append(restarted, pod.Name)
		}
	}
	if len(restarted) > 0 {
		p.r.recordEvent(agent, corev1.EventTypeNormal, busStreamsClientsRestartedEventReason,
			fmt.Sprintf("Restarted %s: TASKS was lost and is back, so they recreate their TASKS consumers.", strings.Join(restarted, ", ")))
		// Their replacements are judged on the next poll.
		pending = true
	}
	return pending, nil
}

// boundBefore reports whether pod's client container, the one isClient picks
// from its spec (a native sidecar included), has been running since before
// at, and so may hold a consumer bound to a stream lost since; running is
// whether it's running at all. A pod with no client container reads as
// running and unbound: nothing of it is owed.
func boundBefore(pod *corev1.Pod, isClient func(corev1.Container) bool, at time.Time) (bound, running bool) {
	names := map[string]bool{}
	for _, c := range append(append([]corev1.Container{}, pod.Spec.InitContainers...), pod.Spec.Containers...) {
		if isClient(c) {
			names[c.Name] = true
		}
	}
	if len(names) == 0 {
		return false, true
	}
	running = true
	for _, st := range append(append([]corev1.ContainerStatus{}, pod.Status.InitContainerStatuses...), pod.Status.ContainerStatuses...) {
		if !names[st.Name] {
			continue
		}
		if st.State.Running == nil {
			running = false
			continue
		}
		if st.State.Running.StartedAt.Time.Before(at) {
			bound = true
		}
	}
	return bound, running
}

func readBusTasksLoss(agent *agentv1alpha1.PlatformAgent) *busTasksLoss {
	raw := agent.Annotations[busStreamsTasksLostAnnotation]
	if raw == "" {
		return nil
	}
	var loss busTasksLoss
	if err := json.Unmarshal([]byte(raw), &loss); err != nil || loss.At.IsZero() {
		// Unreadable reads as none: no restart is owed from it, the safe
		// direction for a delete.
		return nil
	}
	return &loss
}

// lossRerunConfirms is the TASKS loss a re-run this poll starts confirms, or
// nil: the re-run recreates TASKS too, so a loss of it this run saw counts
// as confirmed by the re-run itself, however few polls saw it, since after
// the delete the polls that would confirm it are gated until the Job is
// done. The caller writes it in the same patch as the attempt, before the
// delete, so neither can land without the other.
func (p *BusStreamPoller) lossRerunConfirms(agent *agentv1alpha1.PlatformAgent, streak *busStreamStreak) *busTasksLoss {
	if streak.tasksMisses == 0 {
		return nil
	}
	if loss := readBusTasksLoss(agent); loss != nil && !loss.Back {
		return nil
	}
	return &busTasksLoss{At: streak.tasksFirstMissing}
}

// writeTasksLoss stores the latest loss of TASKS on its annotation.
func (p *BusStreamPoller) writeTasksLoss(ctx context.Context, agent *agentv1alpha1.PlatformAgent, loss busTasksLoss) error {
	return p.writeBusState(ctx, agent, nil, &loss, false)
}

// writeBusState writes the re-run record (when record is set) and the TASKS
// loss (when loss is set, or removed when clearLoss) on the CR in one patch,
// so a change that spans both lands whole or not at all: no write can close
// a gate before the other half of its change is stored.
func (p *BusStreamPoller) writeBusState(ctx context.Context, agent *agentv1alpha1.PlatformAgent, record *busReprovisionRecord, loss *busTasksLoss, clearLoss bool) error {
	base := agent.DeepCopy()
	if agent.Annotations == nil {
		agent.Annotations = map[string]string{}
	}
	if record != nil {
		raw, err := json.Marshal(*record)
		if err != nil {
			return err
		}
		agent.Annotations[busStreamsReprovisionAnnotation] = string(raw)
	}
	if loss != nil {
		raw, err := json.Marshal(*loss)
		if err != nil {
			return err
		}
		agent.Annotations[busStreamsTasksLostAnnotation] = string(raw)
	} else if clearLoss {
		delete(agent.Annotations, busStreamsTasksLostAnnotation)
	}
	if err := p.r.Patch(ctx, agent, client.MergeFrom(base)); err != nil {
		// The in-memory copy goes back to what's stored, so nothing later
		// in this poll reads a write that didn't land.
		agent.Annotations = base.Annotations
		return err
	}
	return nil
}

// tasksClientPods lists one TASKS client's pods: those with its app label that
// its workload of that name, controlled by the CR, controls. A StatefulSet
// controls its pods directly, a Deployment through its ReplicaSets. A pod that
// only carries the label is left alone.
func (p *BusStreamPoller) tasksClientPods(ctx context.Context, agent *agentv1alpha1.PlatformAgent, name string, selector map[string]string) ([]corev1.Pod, error) {
	reader := p.r.a2aReader()
	key := types.NamespacedName{Namespace: agent.Namespace, Name: name}
	inNamespace := []client.ListOption{client.InNamespace(agent.Namespace), client.MatchingLabels(selector)}
	owners := map[types.UID]bool{}
	var dep appsv1.Deployment
	if err := reader.Get(ctx, key, &dep); err == nil {
		if metav1.IsControlledBy(&dep, agent) {
			var sets appsv1.ReplicaSetList
			if err := reader.List(ctx, &sets, inNamespace...); err != nil {
				return nil, err
			}
			for i := range sets.Items {
				if metav1.IsControlledBy(&sets.Items[i], &dep) {
					owners[sets.Items[i].UID] = true
				}
			}
		}
	} else if !apierrors.IsNotFound(err) {
		return nil, err
	}
	var sts appsv1.StatefulSet
	if err := reader.Get(ctx, key, &sts); err == nil {
		if metav1.IsControlledBy(&sts, agent) {
			owners[sts.UID] = true
		}
	} else if !apierrors.IsNotFound(err) {
		return nil, err
	}
	if len(owners) == 0 {
		return nil, nil
	}
	var pods corev1.PodList
	if err := p.r.podReader().List(ctx, &pods, inNamespace...); err != nil {
		return nil, err
	}
	var own []corev1.Pod
	for _, pod := range pods.Items {
		if ref := metav1.GetControllerOf(&pod); ref != nil && owners[ref.UID] {
			own = append(own, pod)
		}
	}
	return own, nil
}

// deleteProvisionJob writes the Reprovisioning condition and deletes the
// completed provision Job (UID precondition), so the reconcile runs it again.
// The attempt is already recorded. The condition is only a report, so a write
// that fails doesn't hold the delete back: the next poll writes it again. A
// delete that fails returns its error, and the next poll retries it under the
// same attempt.
func (p *BusStreamPoller) deleteProvisionJob(ctx context.Context, agent *agentv1alpha1.PlatformAgent, job *batchv1.Job, missing, stopped []string, streak *busStreamStreak) error {
	names := strings.Join(missing, ", ")
	restart := ""
	if slices.Contains(missing, a2aTasksStream) {
		restart = " Once TASKS is back, the A2A gateway and the agent pod are restarted, so they recreate their TASKS consumers."
	}
	restart += stoppedNote(stopped)
	log := logf.FromContext(ctx).WithName(busStreamsPollerLogName)
	if err := p.writeCondition(ctx, agent, metav1.ConditionFalse, busStreamsReasonReprovisioning,
		fmt.Sprintf("Missing from the A2A bus: %s. The provision Job is running again to recreate them.%s", names, restart)); err != nil {
		log.Error(err, "writing the Reprovisioning condition; deleting the provision Job anyway", "platformagent", client.ObjectKeyFromObject(agent))
	}
	uid := job.UID
	if err := p.r.Delete(ctx, job, client.Preconditions{UID: &uid}, client.PropagationPolicy(metav1.DeletePropagationBackground)); err != nil && !apierrors.IsNotFound(err) {
		return fmt.Errorf("failed to delete the completed A2A provision Job %s: %w", job.Name, err)
	}
	streak.missing, streak.misses, streak.tasksMisses = nil, 0, 0
	log.Info("re-running the A2A provision Job: provisioned streams are missing from the bus",
		"platformagent", client.ObjectKeyFromObject(agent), "missing", missing, "job", job.Name)
	p.r.recordEvent(agent, corev1.EventTypeWarning, busStreamsMissingEventReason,
		fmt.Sprintf("Missing from the A2A bus on %d polls in a row: %s. Deleted the completed provision Job %s so it runs again and recreates them.%s",
			busStreamsConfirmPolls, names, job.Name, restart))
	return nil
}

// stoppedMessage is the condition's message while only stopped names are
// missing.
func stoppedMessage(record busReprovisionRecord) string {
	return fmt.Sprintf("Missing from the A2A bus: %s. An earlier re-run of the provision Job left them missing, so the operator will not re-run it again for them; a loss of any other stream is still re-run, and that re-run retries these too. Read the provision Job's logs and the NATS servers' logs; once fixed, remove the %s annotation to let the operator re-run it.",
		strings.Join(record.Stopped, ", "), busStreamsReprovisionAnnotation)
}

// stoppedNote is the sentence other messages add while a stop holds, or
// nothing.
func stoppedNote(stopped []string) string {
	if len(stopped) == 0 {
		return ""
	}
	return fmt.Sprintf(" Still stopped, an earlier re-run having left them missing: %s (a re-run for other streams retries them too).", strings.Join(stopped, ", "))
}

// intersect, union and subtract are set operations on name lists, in a's
// order (union appends b's new names, sorted).
func intersect(a, b []string) []string {
	out := []string{}
	for _, x := range a {
		if slices.Contains(b, x) {
			out = append(out, x)
		}
	}
	return out
}

func union(a, b []string) []string {
	out := append([]string{}, a...)
	for _, x := range b {
		if !slices.Contains(out, x) {
			out = append(out, x)
		}
	}
	slices.Sort(out)
	return out
}

func subtract(a, b []string) []string {
	out := []string{}
	for _, x := range a {
		if !slices.Contains(b, x) {
			out = append(out, x)
		}
	}
	return out
}

type busJobState int

const (
	busJobAbsent busJobState = iota
	busJobRunning
	busJobComplete
	busJobFailed
)

// provisionJob reads agent's provision Jobs, live, and returns the newest with
// its state; running when any is still running. The Jobs are found by the
// provision labels and the CR's controller reference, not by the name the
// reconcile renders: the name digests the spec, which reads the bus's server
// count, and a CR read here has no in-memory resolution of that count
// (resolveA2ABusReplicas), so a CRD that prunes status.busReplicas would name
// a Job that doesn't exist. Absent covers a Job the TTL removed or a re-run
// not yet created, both of which the reconcile creates.
func (p *BusStreamPoller) provisionJob(ctx context.Context, agent *agentv1alpha1.PlatformAgent) (*batchv1.Job, busJobState, error) {
	var jobs batchv1.JobList
	if err := p.r.a2aReader().List(ctx, &jobs, client.InNamespace(agent.Namespace),
		client.MatchingLabels{a2aComponentLabel: "provision", labelPartOf: a2aPartOf}); err != nil {
		return nil, busJobAbsent, err
	}
	var newest *batchv1.Job
	newestState := busJobAbsent
	for i := range jobs.Items {
		job := &jobs.Items[i]
		if owner := metav1.GetControllerOf(job); owner == nil || owner.UID != agent.UID || job.DeletionTimestamp != nil {
			continue
		}
		state := busJobRunning
		for _, cond := range job.Status.Conditions {
			if cond.Status != corev1.ConditionTrue {
				continue
			}
			switch cond.Type {
			case batchv1.JobComplete:
				state = busJobComplete
			case batchv1.JobFailed:
				state = busJobFailed
			}
		}
		if state == busJobRunning {
			return job, busJobRunning, nil
		}
		if newest == nil || newest.CreationTimestamp.Before(&job.CreationTimestamp) ||
			(newest.CreationTimestamp.Equal(&job.CreationTimestamp) && job.Name > newest.Name) {
			newest, newestState = job, state
		}
	}
	return newest, newestState, nil
}

// busServers is the bus StatefulSet's server count, the API default of one
// when unset.
func busServers(sts *appsv1.StatefulSet) int32 {
	if sts.Spec.Replicas == nil {
		return 1
	}
	return *sts.Spec.Replicas
}

// busSettled reads the bus StatefulSet and reports whether it is at rest: the
// controller has seen its spec, every replica is updated and ready on one
// revision, and it runs the server count the CR resolves to (not
// mid-conversion). Only a StatefulSet this CR controls counts.
func (p *BusStreamPoller) busSettled(ctx context.Context, agent *agentv1alpha1.PlatformAgent) (*appsv1.StatefulSet, bool, error) {
	sts := &appsv1.StatefulSet{}
	if err := p.r.a2aReader().Get(ctx, types.NamespacedName{Namespace: agent.Namespace, Name: a2aNATSName(agent)}, sts); err != nil {
		return nil, false, client.IgnoreNotFound(err)
	}
	if owner := metav1.GetControllerOf(sts); owner == nil || owner.UID != agent.UID {
		return nil, false, nil
	}
	// The count the CR records for the running bus, when it records one, is
	// the one to settle at (a2aBusSettledFor). A CRD that predates
	// status.busReplicas prunes it, and a2aNATSReplicas would then answer its
	// default for a new bus, not the running one; the StatefulSet is the
	// count then.
	return sts, a2aBusSettledFor(sts, agent), nil
}

// scrapeServers reads each bus server's exporter. The pods are read by the
// names the StatefulSet gives them, <name>-0 to <name>-(replicas-1), one per
// ordinal, rather than listed by label: the label is one any pod in the
// namespace can carry, and what a pod serves on the port decides whether the
// operator deletes the provision Job. A name
// can't be shared, so no other pod can stand in for a server or crowd one out.
// A pod also counts only when the StatefulSet controls it (by UID), it runs
// the StatefulSet's current revision, and it isn't on the host network. A pod
// that is missing or can't be read gives no reading, which the verdict doesn't
// count.
func (p *BusStreamPoller) scrapeServers(ctx context.Context, agent *agentv1alpha1.PlatformAgent, sts *appsv1.StatefulSet) []busServerReading {
	log := logf.FromContext(ctx).WithName(busStreamsPollerLogName)
	replicas := busServers(sts)
	var readings []busServerReading
	for ordinal := int32(0); ordinal < replicas; ordinal++ {
		pod := &corev1.Pod{}
		name := fmt.Sprintf("%s-%d", sts.Name, ordinal)
		if err := p.r.podReader().Get(ctx, types.NamespacedName{Namespace: sts.Namespace, Name: name}, pod); err != nil {
			if !apierrors.IsNotFound(err) {
				log.Error(err, "failed to read an A2A bus pod", "pod", name)
			}
			continue
		}
		if owner := metav1.GetControllerOf(pod); owner == nil || owner.UID != sts.UID {
			continue
		}
		if pod.Labels[appsv1.ControllerRevisionHashLabelKey] != sts.Status.UpdateRevision || pod.Spec.HostNetwork {
			continue
		}
		if pod.DeletionTimestamp != nil || pod.Status.PodIP == "" || !usageContainerReady(pod, a2aNATSExporterContainerName) {
			continue
		}
		port, ok := usagePodPort(pod, a2aNATSExporterContainerName, a2aNATSMetricsPortName)
		if !ok {
			continue
		}
		reading, err := p.source.Scrape(ctx, net.JoinHostPort(pod.Status.PodIP, strconv.Itoa(int(port))))
		if err != nil {
			log.V(1).Info("could not read the A2A bus exporter", "pod", pod.Name, "error", err.Error())
			continue
		}
		readings = append(readings, reading)
	}
	return readings
}

// writeRecord stores the re-run record on the CR's annotation.
func (p *BusStreamPoller) writeRecord(ctx context.Context, agent *agentv1alpha1.PlatformAgent, record busReprovisionRecord) error {
	return p.writeBusState(ctx, agent, &record, nil, false)
}

// writeCondition sets BusStreamsPresent when it differs (setCondition). The patch carries the resource version, so a status
// write the reconciler made since the read fails it rather than being
// overwritten; the next poll writes it again.
func (p *BusStreamPoller) writeCondition(ctx context.Context, agent *agentv1alpha1.PlatformAgent, status metav1.ConditionStatus, reason, message string) error {
	return p.setCondition(ctx, agent, metav1.Condition{Type: busStreamsPresentConditionType, Status: status, Reason: reason, Message: message})
}

// setCondition writes one of the poller's conditions, skipping a write that
// would change nothing. Each caller names the Type by its constant, so the
// documentation test can find every condition written.
func (p *BusStreamPoller) setCondition(ctx context.Context, agent *agentv1alpha1.PlatformAgent, cond metav1.Condition) error {
	if existing := meta.FindStatusCondition(agent.Status.Conditions, cond.Type); existing != nil &&
		existing.Status == cond.Status && existing.Reason == cond.Reason && existing.Message == cond.Message {
		return nil
	}
	for attempt := 0; ; attempt++ {
		base := agent.DeepCopy()
		cond.ObservedGeneration = agent.Generation
		meta.SetStatusCondition(&agent.Status.Conditions, cond)
		err := p.r.Status().Patch(ctx, agent, client.MergeFromWithOptions(base, client.MergeFromWithOptimisticLock{}))
		if err == nil || !apierrors.IsConflict(err) || attempt == 2 {
			return err
		}
		// The reconciler wrote the status since the read, often on the
		// change this poll just made to the annotation: read it again and
		// set the condition on what it wrote.
		if err := p.r.podReader().Get(ctx, client.ObjectKeyFromObject(agent), agent); err != nil {
			return err
		}
	}
}

func (p *BusStreamPoller) removeCondition(ctx context.Context, agent *agentv1alpha1.PlatformAgent) error {
	if meta.FindStatusCondition(agent.Status.Conditions, busStreamsPresentConditionType) == nil || agent.DeletionTimestamp != nil {
		return nil
	}
	base := agent.DeepCopy()
	meta.RemoveStatusCondition(&agent.Status.Conditions, busStreamsPresentConditionType)
	return p.r.Status().Patch(ctx, agent, client.MergeFromWithOptions(base, client.MergeFromWithOptimisticLock{}))
}

// busStreamsMissingCondition returns BusStreamsPresent while it is False, for
// Degraded; nil otherwise.
func busStreamsMissingCondition(agent *agentv1alpha1.PlatformAgent) *metav1.Condition {
	cond := meta.FindStatusCondition(agent.Status.Conditions, busStreamsPresentConditionType)
	if cond == nil || cond.Status != metav1.ConditionFalse {
		return nil
	}
	return cond
}
