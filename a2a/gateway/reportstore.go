package gateway

import (
	"context"
	"encoding/json"
	"errors"
	"fmt"
	"slices"
	"strings"
	"time"

	"github.com/nats-io/nats.go/jetstream"

	"github.com/gke-labs/kube-agents/a2a/lib"
)

// The relay's reports at rest (lib.ReportRecord): one row per address in
// the session-state bucket, under lib.ReportKeyPrefix, so a reply under a
// report still carries it after a restart or a failover (reports.go). The
// rows ride the verbs the gateway already holds on the bucket: a publish
// to write or delete one, DIRECT.GET to read one, and the key listing's
// consumer for the prune. Older gateways list only "sessions.>" there and
// read exact keys, so they never see a row.
const (
	// reportRetention is how long a row is kept after its report was
	// posted: the platform route's session-kv keeps its incident rows as
	// long (SESSION_KV_CLEANUP_TTL_DAYS's default in
	// agents/platform/scripts/session_kv_server.py).
	reportRetention = 14 * 24 * time.Hour
	// reportStoreBytesMax bounds the rows' bytes in all, the newest kept:
	// the memory cache's budget (pushedReportsBytesMax), well under the
	// bucket's 256 MiB, which it shares with every session record.
	reportStoreBytesMax = pushedReportsBytesMax
	// reportStoreRowsMax bounds the rows kept, the newest kept, so one
	// prune pass reads every row: a row is a thread's newest report, or a
	// console report on one root.
	reportStoreRowsMax = 4096
	// reportPruneListMax bounds the keys one pass lists. Past the row bound
	// only by what was written since the last pass; a pass that meets more
	// prunes what it read and the next takes the rest.
	reportPruneListMax = 2 * reportStoreRowsMax
	// reportPruneInterval paces the prune, which runs on the active gateway
	// only (RunWith), its first pass reportPruneFirstDelay after the start;
	// reportPrunePassTimeout bounds one pass.
	reportPruneInterval    = 10 * time.Minute
	reportPruneFirstDelay  = time.Minute
	reportPrunePassTimeout = time.Minute
	// reportRowTimeout bounds one row read or write on a turn's or a
	// post's path: the relay is a help, not a condition of either.
	reportRowTimeout = 2 * time.Second
)

// errReportForeign is a write refused because the row at the address was
// stored by another source: a writer replaces only its own rows.
var errReportForeign = errors.New("the report row at this address belongs to another source")

// errReportAddress is a row write naming an address the registry refuses
// (lib.ReportAddress.Valid).
var errReportAddress = errors.New("the report address carries a NUL")

// reportLabel names a row in an error.
func reportLabel(key string) string {
	return "report " + key
}

// GetReport reads the row at addr: nil when there is none, when the row
// there names another address (read as none), when the row is kept for its
// apply state alone (lib.ReportRecord.NoReport: it has no report to relay),
// or when addr is not lib.ReportAddress.Valid. Its apply report and apply
// record are dropped unless live as of now (lib.ReportRecord.KeepLiveApply),
// so no reader sees expired apply state.
func (r *Registry) GetReport(ctx context.Context, addr lib.ReportAddress) (*lib.ReportRecord, error) {
	rec, err := r.getReportRow(ctx, addr)
	if err != nil || rec == nil {
		return rec, err
	}
	if rec.NoReport {
		return nil, nil
	}
	rec.KeepLiveApply(time.Now().Add(-reportRetention))
	return rec, nil
}

// getReportRow is GetReport with the row's apply fields as stored.
func (r *Registry) getReportRow(ctx context.Context, addr lib.ReportAddress) (*lib.ReportRecord, error) {
	if !addr.Valid() {
		return nil, nil
	}
	kv, err := r.kv(ctx)
	if err != nil {
		return nil, err
	}
	key := addr.Key()
	entry, err := kv.Get(ctx, key)
	if errors.Is(err, jetstream.ErrKeyNotFound) {
		return nil, nil
	}
	if err != nil {
		return nil, fmt.Errorf("%s: %w", reportLabel(key), err)
	}
	var rec lib.ReportRecord
	if err := json.Unmarshal(entry.Value(), &rec); err != nil {
		return nil, fmt.Errorf("%s: %w: %w", reportLabel(key), errRecordUndecodable, err)
	}
	if rec.ChatID != addr.ChatID || rec.ThreadID != addr.ThreadID {
		return nil, nil
	}
	return &rec, nil
}

// PutReport stores rec at its address, stamped with this gateway's term.
// It creates the row when there is none and otherwise replaces it only
// when the stored row is the same source's (errReportForeign if not) and
// no newer than rec (a newer one stays, and PutReport returns nil), on the
// revision it read, so a write landing in between is re-read and checked
// again, fencedWriteAttempts times at most. A stored row that does not
// parse names no source and is replaced, as Put replaces such a record,
// and the thread is closed for apply, as over a row without the stamp.
//
// The row it writes is stamped lib.ReportApplyVersion and carries the
// thread's apply state (lib.ReportRecord.WithApply): closed for apply when
// the stored row lacks that stamp or is closed; else the stored row's apply
// report and record while they are within reportRetention of rec's
// posting, first write wins; else rec's own report when the row is a
// thread address and its source is on lib.IncidentApplySources. The check rides
// the same revision, so of two writers racing on one thread exactly one
// apply report stands. rec's own ApplyReport and ApplyRecord are ignored.
// A report the row does not take (an older one) is not kept there, and so
// is never the apply report. A stored row naming another address is read
// as no row, and an address that is not lib.ReportAddress.Valid is refused
// (errReportAddress), so no thread's apply state reaches another's.
//
// Fenced as Put is: above term 0 the term counter and the stored row's
// epoch are checked first (fencedKey), and a newer term's refusal is
// ErrFenced, after the step-down hook (SetOnFenced) has run.
func (r *Registry) PutReport(ctx context.Context, rec *lib.ReportRecord) error {
	addr := lib.ReportAddress{ChatID: rec.ChatID, ThreadID: rec.ThreadID}
	key := addr.Key()
	if !addr.Valid() {
		return fmt.Errorf("%s: %w", reportLabel(key), errReportAddress)
	}
	horizon := rec.PostedAt.Add(-reportRetention)
	return r.updateReportRow(ctx, key, func(stored *lib.ReportRecord, unreadable bool) (*lib.ReportRecord, error) {
		if unreadable {
			// No source to check and no time to compare; the row's apply
			// state is unknown, so the thread stays closed for apply.
			next := rec.WithApply(&lib.ReportRecord{ApplyV: lib.ReportApplyVersion, ApplyClosed: true}, horizon)
			return &next, nil
		}
		if stored != nil && (stored.ChatID != rec.ChatID || stored.ThreadID != rec.ThreadID) {
			// Another address's row at this key: none of it is this
			// thread's, its apply state least of all.
			stored = nil
		}
		if stored != nil {
			if stored.Source != rec.Source {
				return nil, fmt.Errorf("%s holds a %q row, not %q: %w", reportLabel(key), stored.Source, rec.Source, errReportForeign)
			}
			if stored.PostedAt.After(rec.PostedAt) {
				return nil, nil
			}
		}
		next := rec.WithApply(stored, horizon)
		return &next, nil
	})
}

// updateReportRow writes the row at key as next makes it from the stored
// row (nil when there is none, or when it does not parse, which unreadable
// then reports), stamped with this
// gateway's term, on the revision it read: a write landing in between is
// re-read and next asked again, fencedWriteAttempts times at most. next
// returning nil leaves the row as it is; its error is returned as it is.
// Fenced as Put is, above term 0 (PutReport).
func (r *Registry) updateReportRow(ctx context.Context, key string, next func(stored *lib.ReportRecord, unreadable bool) (*lib.ReportRecord, error)) error {
	kv, err := r.kv(ctx)
	if err != nil {
		return err
	}
	mine := r.epoch.Load()
	for attempt := 0; ; attempt++ {
		var entry jetstream.KeyValueEntry
		var rev uint64
		if mine != 0 {
			entry, rev, err = r.fencedKey(ctx, kv, key, reportLabel(key), mine)
			if err != nil {
				return err
			}
		} else {
			entry, err = kv.Get(ctx, key)
			switch {
			case errors.Is(err, jetstream.ErrKeyNotFound):
				entry = nil
			case err != nil:
				return fmt.Errorf("%s: %w", reportLabel(key), err)
			default:
				rev = entry.Revision()
			}
		}
		var stored *lib.ReportRecord
		unreadable := false
		if entry != nil {
			var parsed lib.ReportRecord
			if json.Unmarshal(entry.Value(), &parsed) == nil {
				stored = &parsed
			} else {
				unreadable = true
			}
		}
		want, err := next(stored, unreadable)
		if err != nil || want == nil {
			return err
		}
		stamped := *want
		stamped.Epoch = mine
		// At its largest a row holds two texts of lib.PushedReportTextCap
		// (64 KiB: the newest report's and, when the apply report is an
		// earlier report, the apply report's; an apply report that is the
		// row's own report is stored without its text, lib.ApplyReport.Text),
		// which JSON escaping grows at most sixfold, so 768 KiB, plus the
		// short address, id and time fields: under the 1 MiB that one bus
		// message may carry.
		// That is the NATS server's default max_payload, which the install's
		// nats.conf render leaves unset
		// (k8s-operator/internal/controller/platformagent_a2a_manifests.go),
		// and the session-state bucket sets no smaller --max-value-size.
		data, err := json.Marshal(&stamped)
		if err != nil {
			return err
		}
		if r.afterCheck != nil {
			r.afterCheck()
		}
		if rev == 0 {
			_, err = kv.Create(ctx, key, data)
		} else {
			_, err = kv.Update(ctx, key, data, rev)
		}
		if err == nil {
			return nil
		}
		if !isRevisionConflict(err) || attempt+1 >= fencedWriteAttempts {
			return fmt.Errorf("%s: %w", reportLabel(key), err)
		}
	}
}

// errNoApplyReport is an apply record refused because the thread's row
// holds no apply report within reportRetention: none was kept there, the
// row is gone, or the thread is closed for apply (lib.ReportRecord.
// ApplyReport). An apply is refused with it: no report, nothing to apply.
var errNoApplyReport = errors.New("the thread holds no apply report")

// errApplyReportChanged is an apply record refused because the apply
// report it names (ReportMessageID, ReportPostedAt) is not the thread's
// live one: the apply was made against a mark that has since expired and
// been replaced.
var errApplyReportChanged = errors.New("the apply names a report that is not the thread's apply report")

// errApplyAt is an apply record refused because its At is zero.
var errApplyAt = errors.New("the apply record has no time")

// errApplyRecorded is an apply record refused because one is already
// recorded against the thread's apply report: the first stands.
var errApplyRecorded = errors.New("an apply is already recorded against the thread's apply report")

// ApplyReport is the apply report of the thread at addr
// (lib.ReportRecord.ApplyReport) as of now: nil when its row holds none,
// when the one it holds was posted more than reportRetention before now,
// or when there is no row.
func (r *Registry) ApplyReport(ctx context.Context, addr lib.ReportAddress, now time.Time) (*lib.ApplyReport, error) {
	rec, err := r.getReportRow(ctx, addr)
	if err != nil {
		return nil, err
	}
	report, _ := rec.LiveApply(now.Add(-reportRetention))
	return report, nil
}

// GetApplyRecord is the apply recorded in the thread at addr as of now
// (lib.ReportRecord.ApplyRecord): nil when none is, or when the apply
// report it was recorded against is past reportRetention.
func (r *Registry) GetApplyRecord(ctx context.Context, addr lib.ReportAddress, now time.Time) (*lib.ApplyRecord, error) {
	rec, err := r.getReportRow(ctx, addr)
	if err != nil {
		return nil, err
	}
	_, applied := rec.LiveApply(now.Add(-reportRetention))
	return applied, nil
}

// PutApplyRecord records apply against the apply report of the thread at
// addr, on the row's revision as PutReport writes. apply names the apply
// report it was made against (ReportMessageID, ReportPostedAt). It is
// refused with errApplyAt when apply.At is zero; errNoApplyReport when the
// row holds no apply report live as of apply.At (fails closed);
// errApplyReportChanged when the live one is not the one apply names;
// errApplyRecorded when one is already recorded against it. The row's
// report and its posting time stay as they were, and the record lives
// exactly as long as its apply report (lib.ReportRecord.LiveApply).
func (r *Registry) PutApplyRecord(ctx context.Context, addr lib.ReportAddress, apply lib.ApplyRecord) error {
	key := addr.Key()
	if !addr.Valid() {
		return fmt.Errorf("%s: %w", reportLabel(key), errReportAddress)
	}
	if apply.At.IsZero() {
		return fmt.Errorf("%s: %w", reportLabel(key), errApplyAt)
	}
	horizon := apply.At.Add(-reportRetention)
	return r.updateReportRow(ctx, key, func(stored *lib.ReportRecord, _ bool) (*lib.ReportRecord, error) {
		if stored == nil || stored.ChatID != addr.ChatID || stored.ThreadID != addr.ThreadID {
			return nil, fmt.Errorf("%s: %w", reportLabel(key), errNoApplyReport)
		}
		report, recorded := stored.LiveApply(horizon)
		if report == nil {
			return nil, fmt.Errorf("%s: %w", reportLabel(key), errNoApplyReport)
		}
		if !report.Names(&apply) {
			return nil, fmt.Errorf("%s: %w", reportLabel(key), errApplyReportChanged)
		}
		if recorded != nil {
			return nil, fmt.Errorf("%s: %w", reportLabel(key), errApplyRecorded)
		}
		next := *stored
		applied := apply
		next.ApplyRecord = &applied
		return &next, nil
	})
}

// deleteReport deletes the row at key if it is still at revision rev, and
// reports whether it did: a row rewritten or deleted since it was read is
// left for the next pass. Fenced as PutReport is, above term 0.
func (r *Registry) deleteReport(ctx context.Context, kv jetstream.KeyValue, key string, rev uint64) (bool, error) {
	if mine := r.epoch.Load(); mine != 0 {
		_, now, err := r.fencedKey(ctx, kv, key, reportLabel(key), mine)
		if err != nil {
			return false, err
		}
		if now != rev {
			return false, nil
		}
	}
	err := kv.Delete(ctx, key, jetstream.LastRevision(rev))
	switch {
	case err == nil:
		return true, nil
	case errors.Is(err, jetstream.ErrKeyNotFound) || isRevisionConflict(err):
		return false, nil
	default:
		return false, fmt.Errorf("%s: %w", reportLabel(key), err)
	}
}

// slimReport rewrites the row at key, read as rec, as rec kept for its
// apply state alone (lib.ReportRecord.Slim), stamped with this gateway's
// term, if it is still at revision rev. It reports whether it did, and the
// bytes of the row it wrote: a row rewritten or deleted since it was read
// is left for the next pass. Fenced as deleteReport is, above term 0.
func (r *Registry) slimReport(ctx context.Context, kv jetstream.KeyValue, key string, rev uint64, rec *lib.ReportRecord) (bool, int, error) {
	mine := r.epoch.Load()
	if mine != 0 {
		_, now, err := r.fencedKey(ctx, kv, key, reportLabel(key), mine)
		if err != nil {
			return false, 0, err
		}
		if now != rev {
			return false, 0, nil
		}
	}
	slim := rec.Slim()
	slim.Epoch = mine
	data, err := json.Marshal(&slim)
	if err != nil {
		return false, 0, err
	}
	_, err = kv.Update(ctx, key, data, rev)
	switch {
	case err == nil:
		return true, len(data), nil
	case errors.Is(err, jetstream.ErrKeyNotFound) || isRevisionConflict(err):
		return false, 0, nil
	default:
		return false, 0, fmt.Errorf("%s: %w", reportLabel(key), err)
	}
}

// reportRow is one row a prune pass read.
type reportRow struct {
	key      string
	rev      uint64
	size     int
	postedAt time.Time
	rec      *lib.ReportRecord
}

// PruneReports deletes the rows posted more than reportRetention before
// now, then the oldest of the rest until they are within
// reportStoreRowsMax rows and reportStoreBytesMax bytes, a row's bytes
// being its stored value's. A row that does not parse is deleted: only the
// gateway writes under the prefix, so it is no one's report.
//
// The bounds do not delete a row that holds the thread's apply state
// (lib.ReportRecord.HoldsApplyState: closed for apply, or a live apply
// report), so a later report there is not marked anew: they rewrite it as
// one kept for that state alone (lib.ReportRecord.Slim), a small row with
// no report to relay, on the revision the pass read (slimReport). It still
// counts as a row and by its bytes, and is deleted reportRetention after
// its newest report as every row is.
//
// The cost of a pass is one key listing (a short-lived ordered consumer on
// "report.>", reading at most reportPruneListMax keys) and one DIRECT.GET
// per key listed; each delete is one publish, after a term check and a
// read above term 0. It returns the rows deleted. A row whose read fails is
// skipped and the pass goes on, returning the first such error at its end;
// a failed delete, which a refusal by a newer term (ErrFenced) is, stops it.
func (r *Registry) PruneReports(ctx context.Context, now time.Time) (int, error) {
	kv, err := r.kv(ctx)
	if err != nil {
		return 0, err
	}
	return r.pruneReportsIn(ctx, kv, now)
}

// pruneReportsIn is PruneReports on the bucket kv.
func (r *Registry) pruneReportsIn(ctx context.Context, kv jetstream.KeyValue, now time.Time) (int, error) {
	keys, err := listReportKeys(ctx, kv)
	if err != nil {
		return 0, err
	}
	deleted := 0
	drop := func(row reportRow) error {
		gone, err := r.deleteReport(ctx, kv, row.key, row.rev)
		if err != nil {
			return err
		}
		if gone {
			deleted++
		}
		return nil
	}
	var readErr error
	horizon := now.Add(-reportRetention)
	var rows []reportRow
	for _, key := range keys {
		if !strings.HasPrefix(key, lib.ReportKeyPrefix) {
			continue
		}
		entry, err := kv.Get(ctx, key)
		if errors.Is(err, jetstream.ErrKeyNotFound) {
			continue
		}
		if err != nil {
			if readErr == nil {
				readErr = fmt.Errorf("%s: %w", reportLabel(key), err)
			}
			continue
		}
		row := reportRow{key: key, rev: entry.Revision(), size: len(entry.Value())}
		var rec lib.ReportRecord
		if json.Unmarshal(entry.Value(), &rec) != nil || rec.PostedAt.Before(horizon) {
			if err := drop(row); err != nil {
				return deleted, err
			}
			continue
		}
		row.postedAt = rec.PostedAt
		row.rec = &rec
		rows = append(rows, row)
	}
	slices.SortFunc(rows, func(a, b reportRow) int { return a.postedAt.Compare(b.postedAt) })
	total := 0
	for _, row := range rows {
		total += row.size
	}
	kept := len(rows)
	for _, row := range rows {
		if kept <= reportStoreRowsMax && total <= reportStoreBytesMax {
			break
		}
		if row.rec.HoldsApplyState(horizon) {
			if row.rec.NoReport {
				continue
			}
			slimmed, size, err := r.slimReport(ctx, kv, row.key, row.rev, row.rec)
			if err != nil {
				return deleted, err
			}
			if slimmed {
				total += size - row.size
			}
			continue
		}
		if err := drop(row); err != nil {
			return deleted, err
		}
		total -= row.size
		kept--
	}
	return deleted, readErr
}

// listReportKeys lists at most reportPruneListMax report keys. The lister's
// goroutine sends on a buffered channel and watches its context only
// between sends, so stopping early cancels that context and drains the
// channel until the goroutine closes it; otherwise it stays blocked on a
// send for the life of the process.
func listReportKeys(ctx context.Context, kv jetstream.KeyValue) ([]string, error) {
	lctx, cancel := context.WithCancel(ctx)
	defer cancel()
	lister, err := kv.ListKeysFiltered(lctx, lib.ReportKeysFilter)
	if err != nil {
		return nil, err
	}
	var keys []string
	for key := range lister.Keys() {
		if len(keys) >= reportPruneListMax {
			break
		}
		keys = append(keys, key)
	}
	cancel()
	_ = lister.Stop()
	for range lister.Keys() {
	}
	if err := ctx.Err(); err != nil {
		return nil, err
	}
	return keys, nil
}

// reportPruneLoop runs PruneReports reportPruneFirst after it starts (a
// minute, by default), then every reportPruneInterval until ctx ends, so a
// gateway that restarts more often than the interval still prunes. RunWith
// starts it, so it runs on the active gateway alone.
func (g *Gateway) reportPruneLoop(ctx context.Context) {
	first := g.reportPruneFirst
	if first == 0 {
		first = reportPruneFirstDelay
	}
	if first > 0 {
		timer := time.NewTimer(first)
		select {
		case <-ctx.Done():
			timer.Stop()
			return
		case <-timer.C:
			g.pruneReportsOnce(ctx)
		}
	}
	ticker := time.NewTicker(reportPruneInterval)
	defer ticker.Stop()
	for {
		select {
		case <-ctx.Done():
			return
		case <-ticker.C:
			g.pruneReportsOnce(ctx)
		}
	}
}

func (g *Gateway) pruneReportsOnce(ctx context.Context) {
	ctx, cancel := context.WithTimeout(ctx, reportPrunePassTimeout)
	defer cancel()
	n, err := g.reg.PruneReports(ctx, time.Now())
	g.log.Debug("report prune: pass done", "deleted", n, "err", err)
	if err != nil && ctx.Err() == nil {
		g.log.Warn("report prune: the pass did not finish cleanly; the next one goes on", "deleted", n, "err", err)
		return
	}
	if n > 0 {
		g.log.Info("report prune: kept reports past their age or the bounds deleted", "deleted", n)
	}
}

// gatewayReports is the durable side of the gateway's pushedReports: the
// registry's report rows, read through the gateway's registry at the time
// of each call.
type gatewayReports struct {
	g *Gateway
}

func (s gatewayReports) PutReport(ctx context.Context, rec *lib.ReportRecord) error {
	return s.g.reg.PutReport(ctx, rec)
}

func (s gatewayReports) GetReport(ctx context.Context, addr lib.ReportAddress) (*lib.ReportRecord, error) {
	return s.g.reg.GetReport(ctx, addr)
}
