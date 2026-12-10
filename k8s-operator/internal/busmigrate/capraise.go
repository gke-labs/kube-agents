package busmigrate

import (
	"context"
	"encoding/json"
	"errors"
	"flag"
	"fmt"
	"io"
	"maps"
	"os"
	"reflect"
	"strconv"
	"strings"
	"time"

	"github.com/nats-io/nats.go"
)

// The cap bucket's age raise (#8958): a one-shot Job the operator runs when
// the bus's stream report shows the `cap` bucket's max age under the
// operator's bound. The provision Job creates a new bucket with that age but
// edits no stream, so a bucket created before the age existed has none, and
// one created under a shorter bound keeps it.
//
// It runs as its own per-run principal, whose identity holds only
// $JS.API.STREAM.INFO.KV_cap and $JS.API.STREAM.UPDATE.KV_cap plus its own
// inbox, and expires at the run's deadline.

// CapRaiseStream is the stream the raise edits, and the only one.
const CapRaiseStream = "KV_cap"

// The bounds on the age the raise accepts: the operator's floor
// (a2aCapBucketMinAge) and its highest bound, the dispatcher's year-long cap
// on the submit stream's retention plus the CRD's 6-hour ceiling on the task
// deadline cap plus the bound's hour of margin. A value outside them is not
// one the operator renders.
const (
	CapRaiseMinAge = 7 * 24 * time.Hour
	CapRaiseMaxAge = 365*24*time.Hour + 6*time.Hour + time.Hour
)

// CapRaiseReport is what the raise writes to its termination log.
type CapRaiseReport struct {
	// FromSeconds and ToSeconds are the bucket's max age before and after,
	// in whole seconds; 0 is none.
	FromSeconds int64 `json:"fromSeconds"`
	ToSeconds   int64 `json:"toSeconds"`
	// Raised says the run changed the age; false when it was already at or
	// past the target.
	Raised bool `json:"raised"`
}

// errCapRaiseReadBack is an update the read-back disagrees with: an age that
// didn't take, or a field other than the max age that changed. It is not
// retried.
var errCapRaiseReadBack = errors.New("the read-back disagrees with the update")

// capRaiseComparable is cfg with the fields a server fills in on its own
// cleared, so a read-back compares with what was sent: the server's own
// metadata (the _nats. keys newer servers stamp on every create and update)
// and an empty placement, which some servers drop on update.
func capRaiseComparable(cfg nats.StreamConfig) nats.StreamConfig {
	if cfg.Metadata != nil {
		md := maps.Clone(cfg.Metadata)
		maps.DeleteFunc(md, func(k, _ string) bool { return strings.HasPrefix(k, "_nats.") })
		if len(md) == 0 {
			md = nil
		}
		cfg.Metadata = md
	}
	if cfg.Placement != nil && cfg.Placement.Cluster == "" && len(cfg.Placement.Tags) == 0 {
		cfg.Placement = nil
	}
	return cfg
}

// RaiseCapBucketAge sets the bucket's max age to target when it has none or
// a shorter one, and never lowers it. The update sends the config it read
// with only max_age changed, and the result is read back: an age that didn't
// take, or any other field that moved, is an error.
func RaiseCapBucketAge(ctx context.Context, nc *nats.Conn, target time.Duration) (CapRaiseReport, error) {
	if target < CapRaiseMinAge || target > CapRaiseMaxAge {
		return CapRaiseReport{}, fmt.Errorf("target %s is outside %s..%s", target, CapRaiseMinAge, CapRaiseMaxAge)
	}
	info, err := streamInfo(ctx, nc, CapRaiseStream)
	if err != nil {
		return CapRaiseReport{}, fmt.Errorf("read %s: %w", CapRaiseStream, err)
	}
	report := CapRaiseReport{FromSeconds: int64(info.Config.MaxAge / time.Second)}
	if info.Config.MaxAge >= target {
		report.ToSeconds = report.FromSeconds
		return report, nil
	}
	want := info.Config
	want.MaxAge = target
	if err := updateStream(ctx, nc, CapRaiseStream, want); err != nil {
		return report, fmt.Errorf("update %s: %w", CapRaiseStream, err)
	}
	got, err := streamInfo(ctx, nc, CapRaiseStream)
	if err != nil {
		return report, fmt.Errorf("read back %s: %w", CapRaiseStream, err)
	}
	report.ToSeconds = int64(got.Config.MaxAge / time.Second)
	if got.Config.MaxAge != target {
		return report, fmt.Errorf("%w: %s's max age is %s, want %s", errCapRaiseReadBack, CapRaiseStream, got.Config.MaxAge, target)
	}
	if !reflect.DeepEqual(capRaiseComparable(got.Config), capRaiseComparable(want)) {
		return report, fmt.Errorf("%w: a field other than max_age changed on %s", errCapRaiseReadBack, CapRaiseStream)
	}
	report.Raised = true
	return report, nil
}

// capRaiseConnectWindow is how long the raise keeps trying to connect and
// raise: the callout serves the run's identity only once its map has the
// entry, which can land after the pod starts. A var so a test can shorten it.
var (
	capRaiseConnectWindow = 3 * time.Minute
	capRaiseRetryEvery    = 10 * time.Second
)

// CapRaiseMain runs `cap-raise [flags]`: the bucket's age raise as the run's
// principal. It retries the connection and the raise for
// capRaiseConnectWindow, writes a CapRaiseReport to --termination-log, and
// returns the process's exit code.
func CapRaiseMain(ctx context.Context, args []string, stderr io.Writer) int {
	fs := flag.NewFlagSet("cap-raise", flag.ContinueOnError)
	fs.SetOutput(stderr)
	var conn connFlags
	conn.bind(fs)
	maxAge := fs.String("max-age-seconds", "", "the operator's bound on the bucket's age, in whole seconds")
	report := fs.String("termination-log", DefaultTerminationLog, "where its report is written")
	if err := fs.Parse(args); err != nil {
		return 2
	}
	n, err := strconv.ParseInt(*maxAge, 10, 64)
	if err != nil || strconv.FormatInt(n, 10) != *maxAge {
		fmt.Fprintf(stderr, "--max-age-seconds=%q is not a whole number of seconds\n", *maxAge)
		return 2
	}
	target := time.Duration(n) * time.Second
	if target < CapRaiseMinAge || target > CapRaiseMaxAge {
		fmt.Fprintf(stderr, "--max-age-seconds=%d is outside %d..%d\n", n, int64(CapRaiseMinAge/time.Second), int64(CapRaiseMaxAge/time.Second))
		return 2
	}
	deadline := time.Now().Add(capRaiseConnectWindow)
	for {
		var res CapRaiseReport
		nc, err := conn.connect()
		if err == nil {
			res, err = RaiseCapBucketAge(ctx, nc, target)
			nc.Close()
		}
		if err == nil {
			body, _ := json.Marshal(res)
			if werr := os.WriteFile(*report, body, 0o600); werr != nil {
				fmt.Fprintf(stderr, "cap-raise: writing the report: %v\n", werr)
			}
			fmt.Fprintf(stderr, "cap-raise: %s max age %ds -> %ds (raised: %v)\n", CapRaiseStream, res.FromSeconds, res.ToSeconds, res.Raised)
			return 0
		}
		// A read-back that disagrees is not retried: it is what the run
		// reports.
		if errors.Is(err, errCapRaiseReadBack) || time.Now().After(deadline) || ctx.Err() != nil {
			fmt.Fprintf(stderr, "cap-raise: %v\n", err)
			return 1
		}
		fmt.Fprintf(stderr, "cap-raise: %v; retrying\n", err)
		select {
		case <-ctx.Done():
			fmt.Fprintf(stderr, "cap-raise: %v\n", ctx.Err())
			return 1
		case <-time.After(capRaiseRetryEvery):
		}
	}
}
