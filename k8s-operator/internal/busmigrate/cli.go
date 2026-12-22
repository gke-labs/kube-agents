package busmigrate

import (
	"context"
	"encoding/json"
	"errors"
	"flag"
	"fmt"
	"io"
	"os"
	"path/filepath"
	"slices"
	"strings"
	"time"

	"github.com/nats-io/nats.go"
)

// The staged snapshot's layout under the staging directory: one directory per
// stream, its data and the metadata the server reported with it.
const (
	SnapshotDataFile = "stream.tar.s2"
	SnapshotMetaFile = "meta.json"
)

// DefaultTerminationLog is where bus-hash writes its digests for the operator
// to read from the pod's status (the kubelet's termination message).
const DefaultTerminationLog = "/dev/termination-log"

const (
	streamErrWrapFmt           = "stream %s: %w"
	streamErrAndDeleteWipedFmt = "stream %s: %w, and deleting wiped stream failed: %w"
	streamAttemptLogFmt        = "stream %s: attempt %d: %v\n"
	streamFreeNameLogFmt       = "stream %s: freeing the name: %v\n"
	streamRaiseErrFmt          = "stream %s: raising to %d replicas: %w"
	streamDeleteWipedErrFmt    = "stream %s: deleting wiped stream: %w"
	restoreWindowLogFmt        = "restore-window: %s R%d current and %d durables up after %s\n"
)

// restoreDeleteTimeout bounds deleting a wiped stream after a lost-state retry
// or terminal settle failure (deleteWipedStream, deleteTerminalWipedStream). A
// var so tests can shorten it.
var restoreDeleteTimeout = time.Minute

// connFlags are the bus connection the run's pod is given, the way the
// provision Job connects: its principal's name, its projected bus token as
// the password, TLS verified against the bus CA, and the principal's own
// inbox prefix, which is all its subscribe grant covers.
type connFlags struct {
	server, caFile, user, tokenFile string
}

func (c *connFlags) bind(fs *flag.FlagSet) {
	fs.StringVar(&c.server, "server", "", "the bus's client URL")
	fs.StringVar(&c.caFile, "ca-file", "", "the bus CA bundle")
	fs.StringVar(&c.user, "user", "", "the run's bus principal")
	fs.StringVar(&c.tokenFile, "token-file", "", "the run's projected bus token")
}

func (c *connFlags) connect() (*nats.Conn, error) {
	if c.server == "" {
		return nil, errors.New("--server is required")
	}
	opts := []nats.Option{nats.Name("bus-migrate")}
	if c.caFile != "" {
		opts = append(opts, nats.RootCAs(c.caFile))
	}
	if c.user != "" {
		token, err := os.ReadFile(c.tokenFile)
		if err != nil {
			return nil, fmt.Errorf("reading the bus token: %w", err)
		}
		opts = append(opts, nats.UserInfo(c.user, strings.TrimSpace(string(token))), nats.CustomInboxPrefix("_INBOX."+c.user))
	}
	return nats.Connect(c.server, opts...)
}

func splitStreams(s string) ([]string, error) {
	var out []string
	for _, name := range strings.Split(s, ",") {
		if name = strings.TrimSpace(name); name != "" {
			out = append(out, name)
		}
	}
	if len(out) == 0 {
		return nil, errors.New("--streams is required")
	}
	return out, nil
}

// Main runs `bus-migrate <leg> [flags]`: pin (three to one: lead every stream
// from --target and scale it to R1), unpin (undo a pin before the shrink),
// snapshot (one to three: stage every stream under --dir), restore (put the
// staged streams back from --dir under --run-file's digests and policies,
// raising each to --replicas), or clear (delete the named streams ahead of a
// conversion or a rollback). It returns the process's exit code.
func Main(ctx context.Context, args []string, stderr io.Writer) int {
	if len(args) == 0 {
		fmt.Fprintln(stderr, "usage: bus-migrate pin|unpin|snapshot|restore|clear [flags]")
		return 2
	}
	leg, args := args[0], args[1:]
	fs := flag.NewFlagSet("bus-migrate "+leg, flag.ContinueOnError)
	fs.SetOutput(stderr)
	var conn connFlags
	conn.bind(fs)
	streamsFlag := fs.String("streams", "", "the provisioned streams, comma-separated")
	target := fs.String("target", "", "pin: the server every stream moves to")
	replicas := fs.Int("replicas", 3, "unpin, restore: the replica count each stream ends at")
	dir := fs.String("dir", "", "snapshot, restore: the staging directory")
	runFile := fs.String("run-file", "", "restore: the operator's digests and policies (RunFile JSON)")
	direction := fs.String("direction", "", "restore: forward (the rendered limits) or back (each stream as it was); empty is forward into more than one server, back into one")
	report := fs.String("termination-log", DefaultTerminationLog, "restore, clear: where its report is written")
	settle := fs.Duration("settle", 2*time.Second, "pin: the wait after each step-down or update")
	if err := fs.Parse(args); err != nil {
		return 2
	}
	streams, err := splitStreams(*streamsFlag)
	if err != nil {
		fmt.Fprintln(stderr, err)
		return 2
	}
	switch {
	case leg != "pin" && leg != "unpin" && leg != "snapshot" && leg != "restore" && leg != "clear":
		fmt.Fprintf(stderr, "unknown leg %q\n", leg)
		return 2
	case leg == "pin" && *target == "":
		fmt.Fprintln(stderr, "pin: --target is required")
		return 2
	case leg == "snapshot" && *dir == "":
		fmt.Fprintln(stderr, "snapshot: --dir is required")
		return 2
	case leg == "restore" && (*dir == "" || *runFile == ""):
		fmt.Fprintln(stderr, "restore: --dir and --run-file are required")
		return 2
	case *direction != "" && *direction != "forward" && *direction != "back":
		fmt.Fprintf(stderr, "restore: --direction %q is neither forward nor back\n", *direction)
		return 2
	}
	forward := *replicas > 1
	if *direction != "" {
		forward = *direction == "forward"
	}
	var run RunFile
	if leg == "restore" {
		b, err := os.ReadFile(*runFile)
		if err == nil {
			err = json.Unmarshal(b, &run)
		}
		if err != nil {
			fmt.Fprintf(stderr, "restore: reading --run-file: %v\n", err)
			return 2
		}
	}
	nc, err := conn.connect()
	if err != nil {
		fmt.Fprintln(stderr, err)
		return 1
	}
	defer nc.Close()
	switch leg {
	case "pin":
		err = PinToServer(ctx, nc, *target, streams, *settle)
	case "unpin":
		err = UnpinFromServer(ctx, nc, streams, *replicas)
	case "snapshot":
		err = snapshotAll(ctx, nc, streams, *dir)
	case "restore":
		var warnings []string
		var settled time.Duration
		warnings, settled, err = restoreAllDirected(ctx, nc, streams, *dir, run, *replicas, forward)
		r := Report{Warnings: warnings, SettleSeconds: settled.Seconds()}
		if err != nil {
			r.Error = err.Error()
		}
		if werr := writeReport(*report, r); werr != nil && err == nil {
			err = werr
		}
	case "clear":
		var cleared []string
		cleared, err = ClearStreams(ctx, nc, streams)
		r := Report{Cleared: cleared}
		if err != nil {
			r.Error = err.Error()
		}
		if werr := writeReport(*report, r); werr != nil && err == nil {
			err = werr
		}
	}
	if err != nil {
		fmt.Fprintf(stderr, "bus-migrate %s: %v\n", leg, err)
		return 1
	}
	return 0
}

func snapshotAll(ctx context.Context, nc *nats.Conn, streams []string, dir string) error {
	for _, name := range streams {
		sdir := filepath.Join(dir, name)
		if err := os.MkdirAll(sdir, 0o700); err != nil {
			return err
		}
		f, err := os.Create(filepath.Join(sdir, SnapshotDataFile)) // #nosec G304 -- under the Job's own --snapshot-dir, a fixed file name
		if err != nil {
			return err
		}
		meta, err := Snapshot(ctx, nc, name, f)
		if cerr := f.Close(); err == nil {
			err = cerr
		}
		if err != nil {
			return fmt.Errorf("stream %s: %w", name, err)
		}
		b, err := json.Marshal(meta)
		if err != nil {
			return err
		}
		if err := os.WriteFile(filepath.Join(sdir, SnapshotMetaFile), b, 0o600); err != nil {
			return err
		}
	}
	return nil
}

// RunFile is what the operator gives the restore pod, from the run's
// Secret: the digests the hashing pod reported, and its own policy for
// every provisioned stream. Nothing in it comes from the staging volume.
type RunFile struct {
	Digests  map[string]StagedDigest `json:"digests"`
	Policies []StreamPolicy          `json:"policies"`
}

// Report is the restore pod's termination message: the warnings it found
// (fields outside the policy that differ from a fresh install, rendered
// subjects a stream lacks) and, when it failed, why.
type Report struct {
	// Cleared lists the streams a clear deleted, or found already gone.
	Cleared  []string `json:"cleared,omitempty"`
	Warnings []string `json:"warnings,omitempty"`
	// SettleSeconds is the total post-raise wait across a multi-replica
	// restore's streams for each stream to settle (WaitRestored), excluding
	// restore, delete, consumer-assignment, and raise calls; zero into one
	// server and on a failure.
	SettleSeconds float64 `json:"settleSeconds,omitempty"`
	Error         string  `json:"error,omitempty"`
}

// terminationMessageLimit is the kubelet's cap on a termination message.
const terminationMessageLimit = 4096

// writeReport writes r as JSON, keeping as many warnings as fit the
// termination message, with a last one counting the rest.
func writeReport(path string, r Report) error {
	all := r.Warnings
	for keep := len(all); keep >= 0; keep-- {
		r.Warnings = all[:keep:keep]
		if keep < len(all) {
			r.Warnings = append(r.Warnings, fmt.Sprintf("and %d more", len(all)-keep))
		}
		b, err := json.Marshal(r)
		if err != nil {
			return err
		}
		if len(b) <= terminationMessageLimit {
			return os.WriteFile(path, b, 0o600)
		}
	}
	if len(all) > 0 {
		r.Warnings = []string{fmt.Sprintf("%d warnings", len(all))}
	} else {
		r.Warnings = nil
	}
	r.Error = r.Error[:min(len(r.Error), terminationMessageLimit/2)]
	b, err := json.Marshal(r)
	if err != nil {
		return err
	}
	return os.WriteFile(path, b, 0o600)
}

// restoreRetries bounds the attempts at one stream's restore when the server
// is not ready for it (a name the conversion's orphan cleanup still holds,
// an earlier attempt's unfinished restore, freed and waited out before the
// next: abandonedRestoreWait, or a replica raise that settled with
// ErrLostRestoredState); a digest or policy refusal is never retried.
const restoreRetries = 30

// restoreSettleTimeout bounds the forward restore's wait for its raised
// streams to settle (WaitRestored), all streams together. A var so tests can
// shorten it.
var restoreSettleTimeout = 5 * time.Minute

// restoreAssignTimeout bounds, per stream, the wait before its raise for the
// server to assign the consumers it restored (AssignedDurables), which takes
// about a second. A var so tests can shorten it.
var restoreAssignTimeout = time.Minute

// restoreLog takes each failed attempt's error, which the run's report
// otherwise loses to the last one.
var restoreLog io.Writer = os.Stderr

// restoreAll restores every named stream from dir, checking each staged
// metadata file against the operator's digest before reading it, then
// raises each to replicas. It returns the warnings found on the way. Into
// more than one server it is the forward restore, into one the way back
// (restoreAllDirected names the direction).
func restoreAll(ctx context.Context, nc *nats.Conn, streams []string, dir string, run RunFile, replicas int) ([]string, time.Duration, error) {
	return restoreAllDirected(ctx, nc, streams, dir, run, replicas, replicas > 1)
}

// restoreAllDirected is restoreAll in a named direction: forward restores
// at the rendered limits (RestoreVerified), back restores each stream as
// the snapshot recorded it (RestoreAsItWas), at either server count. A
// reshape, which restores into the bus at the count it runs, can be one
// server going forward.
// Before it returns, every restored stream is checked to be still on the bus
// (verifyRestored), after waiting out the restore of a failed attempt.
func restoreAllDirected(ctx context.Context, nc *nats.Conn, streams []string, dir string, run RunFile, replicas int, forward bool) ([]string, time.Duration, error) {
	fresh, err := LoadFreshStreams()
	if err != nil {
		return nil, 0, err
	}
	policies := map[string]StreamPolicy{}
	for _, p := range run.Policies {
		policies[p.Name] = p
	}
	var warnings []string
	// When a restore attempt last failed: its server-side restore may still
	// be open, and its cleanup can delete a later attempt's stream.
	var lastAbandoned time.Time
	// One post-raise settle budget across all streams; restore, delete,
	// consumer-assignment, and raise work run under ctx so a re-restore does
	// not cap restoreFinishTimeout or drain remaining streams' settle wait.
	settleRemaining := restoreSettleTimeout
	var settled time.Duration
	for _, name := range streams {
		want, ok := run.Digests[name]
		policy, hasPolicy := policies[name]
		if !ok || !hasPolicy {
			return warnings, 0, fmt.Errorf("stream %s: the run file has no digest or no policy for it", name)
		}
		metaBytes, err := os.ReadFile(filepath.Join(dir, name, SnapshotMetaFile)) // #nosec G304 -- under the Job's own --snapshot-dir; name is a stream from the run file
		if err != nil {
			return warnings, 0, fmt.Errorf("stream %s: %w", name, err)
		}
		if Digest(metaBytes) != want.Meta {
			return warnings, 0, fmt.Errorf("stream %s: metadata %w", name, ErrDigestMismatch)
		}
		var meta Metadata
		if err := json.Unmarshal(metaBytes, &meta); err != nil {
			return warnings, 0, fmt.Errorf("stream %s: %w", name, err)
		}
		if !forward {
			warnings = append(warnings, policy.MissingSubjects(meta.Config)...)
		}
		// Going forward, a policy that renders max_consumers decides it, as
		// it does max_bytes: the restore sends at least the CR's width
		// (withRenderedLimits) and the read-back holds the stream to what it
		// sent, so a width other than the fresh install's (the default CR's)
		// is the CR's, not drift, and is left out of it. The way back
		// restores the snapshot as it was and reports it as it was.
		compared := meta.Config
		if ref, ok := fresh.Streams[name]; ok && replicas > 1 && policy.MaxConsumers != 0 {
			compared.MaxConsumers = ref.MaxConsumers
		}
		warnings = append(warnings, fresh.OutsidePolicyDrift(compared)...)
		open := func() (io.ReadCloser, error) { return os.Open(filepath.Join(dir, name, SnapshotDataFile)) } // #nosec G304 -- under the Job's own --snapshot-dir
		// What a restored stream is held to: the render's limits going
		// forward, the snapshot's own on the way back (RestoreAsItWas).
		built := policy
		built.MaxConsumers = widenedMaxConsumers(meta.Config.MaxConsumers, policy.MaxConsumers)
		built.MaxAge = widenedMaxAge(meta.Config.MaxAge, policy.MaxAge, policy.KeepWiderMaxAge)
		if !forward {
			built.MaxBytes, built.MaxAge, built.MaxConsumers = meta.Config.MaxBytes, meta.Config.MaxAge, meta.Config.MaxConsumers
		}
		s := &stagedStream{
			name:   name,
			want:   want,
			policy: policy,
			built:  built,
			meta:   meta,
			open:   open,
		}
		// Each stream settles at replicas with its snapshot's last sequence
		// intact before the next stream in migration order is restored, so a
		// restore that stops partway never leaves PROFILE_SUBMITS on the bus
		// beside a wiped or deleted index stream (#6287).
		for {
			if err := restoreAndRaise(ctx, nc, s, replicas, forward, &lastAbandoned); err != nil {
				return warnings, 0, err
			}
			if replicas <= 1 {
				break
			}
			wctx, cancel := context.WithTimeout(ctx, max(settleRemaining, 0))
			took, err := WaitRestored(wctx, nc, s.name, replicas, s.meta.State.LastSeq, s.durables)
			wctxErr := wctx.Err()
			cancel()
			settleRemaining -= took
			settled += took
			if err == nil {
				fmt.Fprintf(restoreLog, restoreWindowLogFmt, s.name, replicas, len(s.durables), took.Round(time.Millisecond))
				break
			}
			lostState := errors.Is(err, ErrLostRestoredState)
			if !lostState || wctxErr != nil || s.attempts >= restoreRetries {
				if derr := deleteTerminalWipedStream(ctx, nc, s.name, replicas, s.meta.State.LastSeq, s.durables, lostState); derr != nil {
					return warnings, 0, fmt.Errorf(streamErrAndDeleteWipedFmt, s.name, err, derr)
				}
				return warnings, 0, fmt.Errorf(streamErrWrapFmt, s.name, err)
			}
			fmt.Fprintf(restoreLog, streamAttemptLogFmt, s.name, s.attempts, err)
			if derr := deleteWipedStream(ctx, nc, s.name); derr != nil {
				return warnings, 0, fmt.Errorf(streamDeleteWipedErrFmt, s.name, derr)
			}
		}
	}
	if err := verifyRestored(ctx, nc, streams, abandonedUntil(lastAbandoned)); err != nil {
		return warnings, 0, err
	}
	if replicas <= 1 {
		return warnings, 0, nil
	}
	return warnings, settled, nil
}

// deleteWipedStream removes a stream that settled below its snapshot's last
// sequence, retrying across transient API or timeout errors up to
// restoreDeleteTimeout so a single meta-leader hiccup neither triggers a
// doomed restore attempt, arms abandonedRestoreWait, nor leaves a wiped stream
// on the bus when a restore gives up.
func deleteWipedStream(ctx context.Context, nc *nats.Conn, name string) error {
	dctx, cancel := context.WithTimeout(ctx, restoreDeleteTimeout)
	defer cancel()
	return deleteWipedStreamUntil(ctx, dctx, nc, name)
}

func deleteWipedStreamUntil(ctx, dctx context.Context, nc *nats.Conn, name string) error {
	var lastErr error
	for {
		err := deleteStream(dctx, nc, name)
		if err == nil || isStreamNotFound(err) {
			return nil
		}
		if dctx.Err() == nil || lastErr == nil {
			lastErr = err
		}
		t := time.NewTimer(restoreSettlePoll)
		select {
		case <-dctx.Done():
			t.Stop()
			if ctx.Err() != nil {
				return ctx.Err()
			}
			return lastErr
		case <-t.C:
		}
	}
}

// deleteTerminalWipedStream deletes name when restoreAllDirected gives up on a
// raised stream whose elected leader, or any durable consumer with expected
// pre-raise progress, is known or observed to have settled below its pre-raise
// state. When WaitRestored timed out before observing a leader (for example,
// after earlier streams exhausted restoreSettleTimeout), it polls STREAM.INFO
// and then CONSUMER.INFO up to restoreDeleteTimeout until a raised leader is
// reported so a wiped stream or consumer is still deleted while an intact
// stream is left in place.
func deleteTerminalWipedStream(ctx context.Context, nc *nats.Conn, name string, replicas int, lastSeq uint64, durables []DurableSpec, knownWiped bool) error {
	if knownWiped {
		return deleteWipedStream(ctx, nc, name)
	}
	var pending []DurableSpec
	for _, d := range durables {
		if d.AckFloorStream > 0 || d.DeliveredStream > 0 {
			pending = append(pending, d)
		}
	}
	if (lastSeq == 0 && len(pending) == 0) || ctx.Err() != nil {
		return nil
	}
	dctx, cancel := context.WithTimeout(ctx, restoreDeleteTimeout)
	defer cancel()
	streamIntact := false
	for {
		if !streamIntact {
			info, err := streamInfo(dctx, nc, name)
			if isStreamNotFound(err) {
				return nil
			}
			if err == nil && info.Config.Replicas == replicas && info.Cluster != nil && info.Cluster.Leader != "" {
				if info.State.LastSeq < lastSeq {
					return deleteWipedStreamUntil(ctx, dctx, nc, name)
				}
				streamIntact = true
			}
		}
		if streamIntact {
			if len(pending) == 0 {
				return nil
			}
			var listed []string
			read := false
			var left []DurableSpec
			for _, d := range pending {
				info, err := consumerInfo(dctx, nc, name, d.Name)
				switch {
				case isStreamNotFound(err):
					return nil
				case isConsumerNotFound(err):
					if !read {
						names, lerr := consumerNames(dctx, nc, name)
						if lerr != nil {
							left = append(left, d)
							continue
						}
						listed, read = names, true
					}
					if slices.Contains(listed, d.Name) {
						left = append(left, d)
					}
				case err != nil || info.Cluster == nil || info.Cluster.Leader == "" || len(info.Cluster.Replicas) != d.Replicas-1:
					left = append(left, d)
				case consumerLostProgress(info, d):
					return deleteWipedStreamUntil(ctx, dctx, nc, name)
				}
			}
			pending = left
			if len(pending) == 0 {
				return nil
			}
		}
		t := time.NewTimer(restoreSettlePoll)
		select {
		case <-dctx.Done():
			t.Stop()
			if ctx.Err() != nil {
				return ctx.Err()
			}
			return nil
		case <-t.C:
		}
	}
}

// stagedStream holds one stream's verified metadata, policy, snapshot opener,
// and attempt count across its initial restore and any ErrLostRestoredState
// re-restore.
type stagedStream struct {
	name     string
	want     StagedDigest
	policy   StreamPolicy
	built    StreamPolicy
	meta     Metadata
	open     Opener
	attempts int
	durables []DurableSpec
}

// restoreAndRaise restores s at one replica within its remaining
// restoreRetries budget and, when replicas > 1, waits for its restored
// consumers to be assigned and raises it to replicas.
func restoreAndRaise(ctx context.Context, nc *nats.Conn, s *stagedStream, replicas int, forward bool, lastAbandoned *time.Time) error {
	// How many consumers the restore brought back, by the server's
	// final answer; unknown (-1) for a stream an earlier attempt or pod
	// run built. An attempt that counted and then failed failed its
	// read-back, so its stream was deleted or is outside policy and is
	// restored again, never taken as already restored.
	restored := -1
	var err error
	for {
		s.attempts++
		if alreadyRestored(ctx, nc, s.built, s.meta.State, replicas) {
			// Built by an earlier attempt (a finish that timed out
			// after the server built the stream, or this pod run
			// again): the server builds a stream only on the final
			// message, which is sent only for the operator's digest.
			err = nil
			break
		}
		// Forward: the rendered limits, and a snapshot that does not fit
		// them refused. Back: the stream as it was. Either way the
		// stream is restored at one replica and raised after, as the
		// operator's policy says (a2aStreamPolicies at one replica): a
		// snapshot of a three-server bus, which a reshape takes,
		// records three.
		cfg := s.meta.Config
		cfg.Replicas = 1
		if forward {
			restored, err = RestoreVerifiedCounting(ctx, nc, cfg, s.meta.State, s.meta.TakenAt, s.open, s.want.Data, s.policy)
		} else {
			restored, err = RestoreAsItWasCounting(ctx, nc, cfg, s.meta.State, s.open, s.want.Data, s.policy)
		}
		if err == nil || errors.Is(err, ErrDigestMismatch) || errors.Is(err, ErrOutsidePolicy) || errors.Is(err, ErrOverRenderedLimits) || s.attempts >= restoreRetries {
			break
		}
		fmt.Fprintf(restoreLog, streamAttemptLogFmt, s.name, s.attempts, err)
		*lastAbandoned = time.Now()
		if isRestoreNameInUse(err) {
			// The name is held by something that is not this snapshot's
			// stream (alreadyRestored said so): an earlier attempt's
			// restore that never finished, most likely, whose answer came
			// after the client stopped waiting. The streams were cleared
			// before the conversion and the freeze admits only the
			// migration, so it holds nothing the snapshot does not; free
			// the name and try again.
			if derr := deleteStream(ctx, nc, s.name); derr != nil && !isStreamNotFound(derr) {
				fmt.Fprintf(restoreLog, streamFreeNameLogFmt, s.name, derr)
			}
		}
		// The failed attempt's restore, or the earlier one whose name was
		// just freed, may still be open on the server, and its cleanup
		// would delete the next attempt's stream: wait it out.
		if err := waitOutAbandonedRestore(ctx); err != nil {
			return fmt.Errorf(streamErrWrapFmt, s.name, err)
		}
	}
	if err != nil {
		return err
	}
	if replicas > 1 {
		// The durables the settle wait reads: the raise waits until the
		// server has assigned every consumer the restore brought back,
		// or its remap would leave them out.
		actx, cancel := context.WithTimeout(ctx, restoreAssignTimeout)
		d, err := AssignedDurables(actx, nc, s.name, restored, s.meta.Config, replicas)
		cancel()
		if err != nil {
			return fmt.Errorf(streamErrWrapFmt, s.name, err)
		}
		s.durables = d
		if err := RaiseReplicas(ctx, nc, s.name, replicas); err != nil {
			return fmt.Errorf(streamRaiseErrFmt, s.name, replicas, err)
		}
	}
	return nil
}

// abandonedUntil is when a restore attempt that failed at abandoned can no
// longer be cleaned up on the server; zero when no attempt failed.
func abandonedUntil(abandoned time.Time) time.Time {
	if abandoned.IsZero() {
		return time.Time{}
	}
	return abandoned.Add(abandonedRestoreWait)
}

// verifyRestored is the post-restore check restoreAllDirected runs; a var so
// tests can watch what it is asked.
var verifyRestored = verifyRestoredStreams

// verifyRestoredStreams waits until until (a run with no failed attempt
// passes zero and doesn't wait), then checks every restored stream is still
// on the bus. The server's cleanup of an abandoned restore deletes
// the stream that holds its name by then, so a retried restore can vanish
// after it succeeded; the run fails on it, and keeps its snapshot, rather
// than release the bus without the stream.
func verifyRestoredStreams(ctx context.Context, nc *nats.Conn, streams []string, until time.Time) error {
	if d := time.Until(until); d > 0 {
		t := time.NewTimer(d)
		defer t.Stop()
		select {
		case <-ctx.Done():
			return ctx.Err()
		case <-t.C:
		}
	}
	for _, name := range streams {
		if _, err := streamInfo(ctx, nc, name); err != nil {
			if isStreamNotFound(err) {
				return fmt.Errorf("stream %s vanished after its restore, most likely deleted by the server's cleanup of an earlier abandoned attempt; the snapshot is kept: %w", name, err)
			}
			return fmt.Errorf("stream %s: checking it is still there after the restore: %w", name, err)
		}
	}
	return nil
}

// alreadyRestored reports the stream already there as this snapshot built
// it: inside its policy, with the snapshot's message count and last
// sequence. A stream a run of this pod already raised to replicas counts:
// the raise is the only change made after the restore, and it is repeated.
func alreadyRestored(ctx context.Context, nc *nats.Conn, policy StreamPolicy, state nats.StreamState, replicas int) bool {
	info, err := streamInfo(ctx, nc, policy.Name)
	if err != nil {
		return false
	}
	if info.Config.Replicas == replicas {
		policy.Replicas = replicas
	}
	return len(policy.Check(info.Config)) == 0 && info.State.Msgs == state.Msgs && info.State.LastSeq == state.LastSeq
}

// ClearStreams deletes every named stream, ahead of a conversion or a
// rollback, so no server holds a copy the next shape cannot use: a stream
// already gone counts as cleared, so a retry continues where a failed clear
// stopped. The staged snapshot is what these streams are restored from.
//
// The streams come in the operator's migration order, where a stream that
// indexes another comes before it: KV_PROFILE_LEASES (the claimed submits)
// and DISPATCH_STOPS (the stopped ones) before PROFILE_SUBMITS. So they are
// deleted last to first. A clear that stops partway, a failed delete, then
// leaves an index without the submits, never the submits without an index.
// That matters if the run is then given up: the streams it did not put back
// are recreated empty, and an empty index next to full submits would admit
// claimed or stopped submits again (#6287). The restore walks the same
// order forward, so a restore that stops partway leaves the same safe shape.
func ClearStreams(ctx context.Context, nc *nats.Conn, streams []string) ([]string, error) {
	var cleared []string
	for i := len(streams) - 1; i >= 0; i-- {
		name := streams[i]
		if err := deleteStream(ctx, nc, name); err != nil && !isStreamNotFound(err) {
			return cleared, fmt.Errorf("stream %s: %w", name, err)
		}
		cleared = append(cleared, name)
	}
	return cleared, nil
}

// deleteStream is the clear's one call to the bus, a variable so a test can
// fail it at a chosen stream.
var deleteStream = func(ctx context.Context, nc *nats.Conn, name string) error {
	return request(ctx, nc, fmt.Sprintf(streamDeleteSubject, name), nil, nil)
}

// HashMain runs `bus-hash --dir D --streams S`: the digests of every staged
// stream's data and metadata, as a JSON object keyed by stream, written to --termination-log, which the
// operator reads from the pod's status. It touches no bus.
func HashMain(args []string, stderr io.Writer) int {
	fs := flag.NewFlagSet("bus-hash", flag.ContinueOnError)
	fs.SetOutput(stderr)
	dir := fs.String("dir", "", "the staging directory")
	streamsFlag := fs.String("streams", "", "the provisioned streams, comma-separated")
	out := fs.String("termination-log", DefaultTerminationLog, "where the digests are written")
	if err := fs.Parse(args); err != nil {
		return 2
	}
	streams, err := splitStreams(*streamsFlag)
	if err != nil || *dir == "" {
		fmt.Fprintln(stderr, "bus-hash: --dir and --streams are required")
		return 2
	}
	digests, err := HashStaged(*dir, streams)
	if err != nil {
		fmt.Fprintf(stderr, "bus-hash: %v\n", err)
		return 1
	}
	b, err := json.Marshal(digests)
	if err != nil {
		fmt.Fprintln(stderr, err)
		return 1
	}
	if err := os.WriteFile(*out, b, 0o600); err != nil {
		fmt.Fprintf(stderr, "bus-hash: %v\n", err)
		return 1
	}
	return 0
}

// StagedDigest pins one staged stream: the digest of its data, and of the
// metadata beside it, whose config and state the restore sends. Both are
// fixed at hashing time, so neither can change on the staging volume
// between the snapshot and the restore unnoticed.
type StagedDigest struct {
	Data string `json:"data"`
	Meta string `json:"meta"`
}

// HashStaged digests every named stream's staged data and metadata under dir.
func HashStaged(dir string, streams []string) (map[string]StagedDigest, error) {
	digests := map[string]StagedDigest{}
	for _, name := range streams {
		var d StagedDigest
		for _, f := range []struct {
			file string
			into *string
		}{{SnapshotDataFile, &d.Data}, {SnapshotMetaFile, &d.Meta}} {
			sum, err := digestOf(func() (io.ReadCloser, error) { return os.Open(filepath.Join(dir, name, f.file)) }) // #nosec G304 -- under the Job's own --snapshot-dir, a fixed file name
			if err != nil {
				return nil, fmt.Errorf("stream %s: %w", name, err)
			}
			*f.into = sum
		}
		digests[name] = d
	}
	return digests, nil
}
