package gateway

import (
	"cmp"
	"context"
	"encoding/json"
	"errors"
	"log/slog"
	"slices"
	"strings"
	"time"
	"unicode/utf8"

	"github.com/nats-io/nats.go/jetstream"

	"github.com/gke-labs/kube-agents/a2a/capability"
	"github.com/gke-labs/kube-agents/a2a/lib"
)

// The console's report channels (#9345, docs/designs/console-gateway-access.md):
// the scheduled op lists a schedule's runs from SCHEDULED_REPORTS for
// #scheduled, and the alerts op lists an event trigger's runs from
// EVENT_REPORTS for #alerts, each page newest first and only the reports the
// asker may read:
//
//   - an event run, a built-in schedule's run, and a migrated schedule's
//     run (#9880, #10427): everyone the console admits;
//   - a user schedule's run: its creator, and people whose tier, from an
//     explicit membership entry, is the creator's tier. The default tier
//     every unlisted person gets doesn't count, on either side: it would
//     mean everyone, and an unlisted creator's run is recorded at it. A
//     console login is listed by its token's subject (#9346), so a console
//     person listed at a tier reads that tier's user schedules' reports,
//     whoever made them and on whichever backend;
//   - a record from before the origin field: no one. Without its origin it
//     can't be told from a user schedule's, so it is never shown wider than
//     its creator would see it, and it ages out with the bucket.
//
// No answer names a creator or a tier.

const (
	// consoleReportScanMax bounds the records one ask reads, newest first,
	// looking for a page of reports the asker may see.
	consoleReportScanMax = 500
	// consoleReportTruncatedNote ends a report cut for the page.
	consoleReportTruncatedNote = "\n\n[cut for the console; the full report is in the channel it was posted to]"
)

// reportKey is one record's key and its KV revision, the order a page is
// read in, newest first: unique, and rising with every write. A run's record
// is written when it ends and again while its post settles, which is soon
// after; a terminal redelivered much later can rewrite it then, and that
// record is read as newer than it is, moving to the head (#10223: a later
// page never repeats it, and the console re-reads the head to keep it).
type reportKey struct {
	key      string
	revision uint64
}

// consoleReportSource is what the report ops read through, so a test can
// stand in for the buckets.
type consoleReportSource interface {
	// ReportKeys lists a bucket's current keys, with no values read.
	ReportKeys(ctx context.Context, bucket string) ([]reportKey, error)
	// Report reads one record, nil when it has gone.
	Report(ctx context.Context, bucket, key string) (*ScheduledReport, error)
	// RunSteps reads one run's kept steps record (#10231) from a run steps
	// bucket, nil when there is none. An error is logged here and read by
	// the run op as no record.
	RunSteps(ctx context.Context, bucket, key string) (*lib.ConsoleRunRecord, error)
	// ExplicitTier is the tier a membership entry lists the person at, ""
	// when no entry lists them (not the default tier they'd run at).
	ExplicitTier(person TaskRequester) string
}

type gatewayReportSource struct{ g *Gateway }

func (s gatewayReportSource) ReportKeys(ctx context.Context, bucket string) ([]reportKey, error) {
	kv, err := s.g.client.KV(ctx, bucket)
	if err != nil {
		return nil, err
	}
	// Headers only: a page reads the values of the few records it shows.
	watcher, err := kv.WatchAll(ctx, jetstream.IgnoreDeletes(), jetstream.MetaOnly())
	if err != nil {
		return nil, err
	}
	defer func() { _ = watcher.Stop() }()
	var out []reportKey
	for {
		select {
		case <-ctx.Done():
			return nil, ctx.Err()
		case entry, ok := <-watcher.Updates():
			if !ok || entry == nil {
				// nil marks the end of the records already there.
				return out, nil
			}
			out = append(out, reportKey{key: entry.Key(), revision: entry.Revision()})
		}
	}
}

func (s gatewayReportSource) Report(ctx context.Context, bucket, key string) (*ScheduledReport, error) {
	kv, err := s.g.client.KV(ctx, bucket)
	if err != nil {
		return nil, err
	}
	e, err := kv.Get(ctx, key)
	if errors.Is(err, jetstream.ErrKeyNotFound) {
		// Aged out or deleted between the list and the read.
		return nil, nil
	}
	if err != nil {
		return nil, err
	}
	var r ScheduledReport
	if err := json.Unmarshal(e.Value(), &r); err != nil {
		// One record that doesn't decode is skipped, not the whole
		// channel for everyone until it ages out.
		s.g.log.Warn("console report skipped: the record does not decode", "bucket", bucket, "key", key, "err", err)
		return nil, nil
	}
	return &r, nil
}

// runStepsReadTimeout bounds the read of a run's kept record, so a grant the
// bus doesn't have yet (a gateway rolled ahead of its operator: the denial
// is asynchronous, and the request would wait out the console's budget)
// costs the run op this long before it answers expired.
const runStepsReadTimeout = 2 * time.Second

// runStepsReadLevel is the level a failed read of bucket is logged at: Warn
// the first time in this process, Debug after, so a grant the bus lacks
// doesn't log on every expired run's read.
func (g *Gateway) runStepsReadLevel(bucket string) slog.Level {
	if _, warned := g.runStepsReadWarned.LoadOrStore(bucket, true); warned {
		return slog.LevelDebug
	}
	return slog.LevelWarn
}

func (s gatewayReportSource) RunSteps(ctx context.Context, bucket, key string) (*lib.ConsoleRunRecord, error) {
	ctx, cancel := context.WithTimeout(ctx, runStepsReadTimeout)
	defer cancel()
	// One Get on the key: the bucket's stream info and a direct get, no
	// listing or watch.
	kv, err := s.g.client.KV(ctx, bucket)
	var e jetstream.KeyValueEntry
	if err == nil {
		e, err = kv.Get(ctx, key)
	}
	switch {
	case err == nil:
	case errors.Is(err, jetstream.ErrKeyNotFound):
		// A run from before the release, or whose write failed.
		return nil, nil
	case errors.Is(err, jetstream.ErrBucketNotFound) || errors.Is(err, jetstream.ErrStreamNotFound):
		// An operator from before the buckets: every expired run gets here.
		s.g.log.Debug("run steps not read: no bucket", "bucket", bucket, "key", key, "err", err)
		return nil, err
	default:
		s.g.log.Log(ctx, s.g.runStepsReadLevel(bucket), "run steps not read; the run answers expired", "bucket", bucket, "key", key, "err", err)
		return nil, err
	}
	var r lib.ConsoleRunRecord
	if err := json.Unmarshal(e.Value(), &r); err != nil {
		s.g.log.Warn("run steps record skipped: it does not decode", "bucket", bucket, "key", key, "err", err)
		return nil, nil
	}
	return &r, nil
}

func (s gatewayReportSource) ExplicitTier(person TaskRequester) string {
	return string(s.g.tierMembers[person])
}

// consoleReports answers the scheduled or alerts op for person: the page
// that starts below the revision before names, or the head when before is 0.
// When the page stops with records left unread, Next names the revision of
// the last record it read, visible or not, so a page that stopped at the
// scan bound still moves on.
func consoleReports(ctx context.Context, src consoleReportSource, person TaskRequester, op string, limit int, before uint64) lib.ConsoleReadAnswer {
	unavailable := lib.ConsoleReadAnswer{Code: lib.ConsoleReadUnavailable, Message: "the gateway could not read its reports; try again"}
	bucket, visible := lib.ScheduledReportsBucket, scheduledReportVisible
	if op == lib.ConsoleReadAlerts {
		bucket, visible = lib.EventReportsBucket, eventReportVisible
	}
	if limit <= 0 || limit > lib.ConsoleReadReportMax {
		limit = lib.ConsoleReadReportMax
	}
	keys, err := src.ReportKeys(ctx, bucket)
	if err != nil {
		return unavailable
	}
	slices.SortFunc(keys, func(a, b reportKey) int { return cmp.Compare(b.revision, a.revision) })
	if before > 0 {
		// The records at or above the cursor were the earlier pages', or
		// were written since; the head shows those.
		start, _ := slices.BinarySearchFunc(keys, before, func(k reportKey, t uint64) int { return cmp.Compare(t, k.revision) })
		for start < len(keys) && keys[start].revision >= before {
			start++
		}
		keys = keys[start:]
	}
	tier := src.ExplicitTier(person)
	out := []lib.ConsoleReport{}
	more := false
	var last uint64
	for i, k := range keys {
		if i == consoleReportScanMax || len(out) == limit {
			// Records are left unread: there may be more to show.
			more = true
			break
		}
		last = k.revision
		r, err := src.Report(ctx, bucket, k.key)
		if err != nil {
			return unavailable
		}
		if r == nil || !visible(r, person, tier) {
			continue
		}
		out = append(out, consoleReportOf(r))
	}
	slices.SortStableFunc(out, func(a, b lib.ConsoleReport) int { return b.FinishedAt.Compare(a.FinishedAt) })
	answer := lib.ConsoleReadAnswer{Reports: out, More: more}
	if more {
		answer.Next = lib.FormatConsoleReportCursor(last)
	}
	return answer
}

// eventReportVisible: every event run's report is the install's, read by
// everyone the console admits.
func eventReportVisible(*ScheduledReport, TaskRequester, string) bool { return true }

// scheduledReportVisible decides one SCHEDULED_REPORTS record for #scheduled.
// Only a schedule's own runs are listed: an event run that took a thread
// delivery is recorded here too, and #alerts lists it from EVENT_REPORTS.
func scheduledReportVisible(r *ScheduledReport, person TaskRequester, tier string) bool {
	if !strings.HasPrefix(r.TriggerName, lib.TriggerSourceSchedule+"/") {
		return false
	}
	switch r.Origin {
	case lib.TriggerOriginBuiltin, lib.TriggerOriginMigrated:
		// A migrated schedule (#9880) is operator-owned and names no person,
		// as a built-in is, so its reports are read by everyone the console
		// admits. That can be wider than the Hermes channel the job posted
		// to, where the console admits more people than that channel had.
		// A job imported with local delivery posted to no channel, and the
		// console lists its reports to everyone it admits too.
		return true
	case lib.TriggerOriginUser:
		if r.Creator == nil || r.Creator.Subject == "" {
			return false
		}
		if *r.Creator == person {
			return true
		}
		// The default tier never matches: an unlisted creator's run is
		// recorded at it (tierOf), and a person listed explicitly at it
		// must not read every unlisted creator's reports.
		return tier != "" && tier == r.Tier && r.Tier != string(capability.TierRead)
	default:
		return false
	}
}

// consoleReportOf is the page's view of a record: never its creator or tier,
// and its text cut to the page's bound.
func consoleReportOf(r *ScheduledReport) lib.ConsoleReport {
	text, cut := r.Text, false
	if len(text) > lib.ConsoleReadReportTextMax {
		end := lib.ConsoleReadReportTextMax - len(consoleReportTruncatedNote)
		for end > 0 && !utf8.RuneStart(text[end]) {
			end--
		}
		text, cut = text[:end]+consoleReportTruncatedNote, true
	}
	return lib.ConsoleReport{
		JobKey: r.JobKey, TriggerName: r.TriggerName, TaskID: r.TaskID, FinishedAt: r.FinishedAt,
		State: string(r.State), Silent: r.Silent, Origin: r.Origin, Status: r.Status,
		Text: text, Truncated: cut,
	}
}
