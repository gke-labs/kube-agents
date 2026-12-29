// Package kvcompact purges a JetStream KV bucket's old delete markers: the
// session-state compact the operator runs hourly as its own Job (#7600).
package kvcompact

import (
	"context"
	"flag"
	"fmt"
	"io"
	"os"
	"strings"
	"time"

	"github.com/nats-io/nats.go"
)

// DefaultOlderThan is the age a marker must pass before it is purged, the
// nats.go and natscli default: a key deleted a moment ago still reads as
// deleted to a watcher that has not caught up.
const DefaultOlderThan = 30 * time.Minute

// Every, as List's olderThan, takes every marker whatever its age.
const Every time.Duration = -1

// Marker is one key's delete or purge marker: the key's last message.
type Marker struct {
	Key      string
	Revision uint64
	Created  time.Time
}

// List returns the bucket's markers older than olderThan at now, read from
// the bucket's last message per key, headers only.
func List(ctx context.Context, kv nats.KeyValue, olderThan time.Duration, now time.Time) ([]Marker, error) {
	w, err := kv.WatchAll(nats.MetaOnly(), nats.Context(ctx))
	if err != nil {
		return nil, err
	}
	defer func() { _ = w.Stop() }()
	var markers []Marker
	for {
		select {
		case <-ctx.Done():
			return nil, ctx.Err()
		case entry := <-w.Updates():
			if entry == nil {
				return markers, nil
			}
			op := entry.Operation()
			if op != nats.KeyValueDelete && op != nats.KeyValuePurge {
				continue
			}
			if olderThan >= 0 && now.Sub(entry.Created()) <= olderThan {
				continue
			}
			markers = append(markers, Marker{Key: entry.Key(), Revision: entry.Revision(), Created: entry.Created()})
		}
	}
}

// Purge removes each marker from the bucket's stream and returns how many it
// purged. Each purge is bounded by the marker's own sequence: it takes the
// key's messages up to and including the marker and nothing after it, so a
// value the key was given after List read it survives. An unbounded purge of
// the key (keep 0, no sequence, as nats.go's PurgeDeletes and `nats kv
// compact` do) erased such a value along with the marker.
func Purge(ctx context.Context, js nats.JetStreamContext, bucket string, markers []Marker) (int, error) {
	n := 0
	for _, m := range markers {
		req := &nats.StreamPurgeRequest{Subject: "$KV." + bucket + "." + m.Key, Sequence: m.Revision + 1}
		if err := js.PurgeStream("KV_"+bucket, req, nats.Context(ctx)); err != nil {
			return n, err
		}
		n++
	}
	return n, nil
}

// Compact lists the bucket's markers older than olderThan at now and purges
// them, returning how many it listed and how many it purged.
func Compact(ctx context.Context, js nats.JetStreamContext, bucket string, olderThan time.Duration, now time.Time) (listed, purged int, err error) {
	kv, err := js.KeyValue(bucket)
	if err != nil {
		return 0, 0, fmt.Errorf("binding bucket %s: %w", bucket, err)
	}
	markers, err := List(ctx, kv, olderThan, now)
	if err != nil {
		return 0, 0, fmt.Errorf("listing the markers: %w", err)
	}
	purged, err = Purge(ctx, js, bucket, markers)
	if err != nil {
		return len(markers), purged, fmt.Errorf("purging the markers: %w", err)
	}
	return len(markers), purged, nil
}

// Main runs `kv-compact [flags]` as the operator image's subcommand and
// returns the process's exit code: 0 when the compact finished, 1 when it
// could not connect or failed partway, 2 for bad flags.
func Main(ctx context.Context, args []string, stdout, stderr io.Writer) int {
	fs := flag.NewFlagSet("kv-compact", flag.ContinueOnError)
	fs.SetOutput(stderr)
	server := fs.String("server", "", "the bus's client URL")
	caFile := fs.String("ca-file", "", "the bus CA bundle")
	user := fs.String("user", "", "the bus principal; its inbox prefix is _INBOX.<user>")
	tokenFile := fs.String("token-file", "", "the projected bus token")
	bucket := fs.String("bucket", "", "the KV bucket to compact")
	olderThan := fs.Duration("older-than", DefaultOlderThan, "purge markers older than this")
	if err := fs.Parse(args); err != nil {
		return 2
	}
	if *server == "" || *user == "" || *tokenFile == "" || *bucket == "" {
		fmt.Fprintln(stderr, "kv-compact: --server, --user, --token-file and --bucket are required")
		return 2
	}
	token, err := os.ReadFile(*tokenFile)
	if err != nil {
		fmt.Fprintf(stderr, "kv-compact: reading the bus token: %v\n", err)
		return 1
	}
	opts := []nats.Option{nats.Name("kv-compact"), nats.UserInfo(*user, strings.TrimSpace(string(token))), nats.CustomInboxPrefix("_INBOX." + *user)}
	if *caFile != "" {
		opts = append(opts, nats.RootCAs(*caFile))
	}
	nc, err := nats.Connect(*server, opts...)
	if err != nil {
		fmt.Fprintf(stderr, "kv-compact: connecting: %v\n", err)
		return 1
	}
	defer nc.Close()
	js, err := nc.JetStream(nats.Context(ctx))
	if err != nil {
		fmt.Fprintf(stderr, "kv-compact: %v\n", err)
		return 1
	}
	listed, purged, err := Compact(ctx, js, *bucket, *olderThan, time.Now())
	if err != nil {
		fmt.Fprintf(stderr, "kv-compact: %s: %v (listed %d, purged %d)\n", *bucket, err, listed, purged)
		return 1
	}
	fmt.Fprintf(stdout, "kv-compact: %s: purged %d of %d markers older than %s\n", *bucket, purged, listed, *olderThan)
	return 0
}
