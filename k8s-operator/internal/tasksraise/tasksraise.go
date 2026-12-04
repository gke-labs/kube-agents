// Package tasksraise raises a JetStream stream's max_consumers in place: the
// one-shot Job the operator runs when TASKS is narrower than the session cap
// needs and every bus server is nats-server 2.12 or later, the first release
// that applies a max_consumers change to a stream that exists (#8095).
//
// It speaks the JetStream API in raw JSON rather than through nats.go's
// StreamConfig. An update carries the whole config, and a field the client
// library doesn't model would be dropped from the request and reset by the
// server; sending back exactly the config the server reported, with one key
// changed, can't do that. Numbers are kept as their text for the same
// reason: a byte limit near 2^63 survives a round trip as a json.Number and
// not as a float64.
package tasksraise

import (
	"bytes"
	"context"
	"encoding/json"
	"errors"
	"flag"
	"fmt"
	"io"
	"os"
	"reflect"
	"sort"
	"strconv"
	"strings"
	"time"

	"github.com/nats-io/nats.go"
)

// maxConsumersKey is the stream config's max_consumers field.
const maxConsumersKey = "max_consumers"

// metadataKey is the stream config's metadata map. The server stamps its own
// keys there, under reservedMetadataPrefix, on create and update: the version
// that last wrote the config and the API level it needs. An update by a newer
// server than the one that created the stream changes them, and that is the
// server's bookkeeping, not a change this package made.
const (
	metadataKey            = "metadata"
	reservedMetadataPrefix = "_nats."
)

// requestTimeout bounds each API request.
const requestTimeout = 10 * time.Second

// Requester is the one call this package makes on a connection.
type Requester interface {
	RequestWithContext(ctx context.Context, subj string, data []byte) (*nats.Msg, error)
}

// Result is what Raise did.
type Result struct {
	// Before and After are max_consumers as read before the update and
	// after it. After equals Before when Raise changed nothing.
	Before, After int
	// Raised is whether Raise sent an update.
	Raised bool
}

// apiResponse is the part of a JetStream API reply this package reads.
type apiResponse struct {
	Config json.RawMessage `json:"config"`
	Error  *struct {
		Code        int    `json:"code"`
		ErrCode     int    `json:"err_code"`
		Description string `json:"description"`
	} `json:"error"`
}

// streamConfig reads the stream's config, as the server reports it, from
// STREAM.INFO, as raw JSON.
func streamConfig(ctx context.Context, nc Requester, stream string) (json.RawMessage, error) {
	return request(ctx, nc, "$JS.API.STREAM.INFO."+stream, nil)
}

// request sends one API request and returns the reply's config.
func request(ctx context.Context, nc Requester, subj string, body []byte) (json.RawMessage, error) {
	rctx, cancel := context.WithTimeout(ctx, requestTimeout)
	defer cancel()
	msg, err := nc.RequestWithContext(rctx, subj, body)
	if err != nil {
		return nil, fmt.Errorf("%s: %w", subj, err)
	}
	var resp apiResponse
	if err := json.Unmarshal(msg.Data, &resp); err != nil {
		return nil, fmt.Errorf("%s: reading the reply: %w", subj, err)
	}
	if resp.Error != nil {
		return nil, fmt.Errorf("%s: %s (code %d, err_code %d)", subj, resp.Error.Description, resp.Error.Code, resp.Error.ErrCode)
	}
	if len(resp.Config) == 0 {
		return nil, fmt.Errorf("%s: the reply carries no config", subj)
	}
	return resp.Config, nil
}

// decode reads a config into a map with its numbers kept as text.
func decode(raw json.RawMessage) (map[string]any, error) {
	dec := json.NewDecoder(bytes.NewReader(raw))
	dec.UseNumber()
	var m map[string]any
	if err := dec.Decode(&m); err != nil {
		return nil, err
	}
	if m == nil {
		return nil, errors.New("the config is not a JSON object")
	}
	return m, nil
}

// maxConsumers reads max_consumers off a decoded config.
func maxConsumers(cfg map[string]any) (int, error) {
	n, ok := cfg[maxConsumersKey].(json.Number)
	if !ok {
		return 0, fmt.Errorf("the config has no %s", maxConsumersKey)
	}
	v, err := strconv.Atoi(n.String())
	if err != nil {
		return 0, fmt.Errorf("%s %q: %w", maxConsumersKey, n.String(), err)
	}
	return v, nil
}

// withoutServerMetadata is cfg with the server's own metadata keys taken out
// of its metadata map, and the map dropped if that empties it.
func withoutServerMetadata(cfg map[string]any) map[string]any {
	out := make(map[string]any, len(cfg))
	for k, v := range cfg {
		out[k] = v
	}
	md, ok := out[metadataKey].(map[string]any)
	if !ok {
		return out
	}
	kept := map[string]any{}
	for k, v := range md {
		if !strings.HasPrefix(k, reservedMetadataPrefix) {
			kept[k] = v
		}
	}
	if len(kept) == 0 {
		delete(out, metadataKey)
	} else {
		out[metadataKey] = kept
	}
	return out
}

// Changed lists the top-level config fields that differ between before and
// after, in name order, setting aside the server's own metadata keys
// (withoutServerMetadata).
func Changed(before, after map[string]any) []string {
	b, a := withoutServerMetadata(before), withoutServerMetadata(after)
	seen := map[string]bool{}
	var changed []string
	for _, m := range []map[string]any{b, a} {
		for k := range m {
			if seen[k] {
				continue
			}
			seen[k] = true
			bv, bok := b[k]
			av, aok := a[k]
			if bok != aok || !reflect.DeepEqual(bv, av) {
				changed = append(changed, k)
			}
		}
	}
	sort.Strings(changed)
	return changed
}

// Raise sets stream's max_consumers to want when it holds fewer, and checks
// the result: it reads the config, sends it back with only max_consumers
// changed, reads the config again, and fails unless max_consumers is want and
// nothing else differs from the first read. A stream already at want or
// above, or unlimited (-1), is left as it is.
//
// A stream that reports no max_consumers, or 0, is refused rather than
// raised: what it holds is unknown, and the read-back could not tell a raise
// from a no-op.
func Raise(ctx context.Context, nc Requester, stream string, want int) (Result, error) {
	if want < 1 {
		return Result{}, fmt.Errorf("the target max_consumers must be at least 1, not %d", want)
	}
	raw, err := streamConfig(ctx, nc, stream)
	if err != nil {
		return Result{}, fmt.Errorf("reading %s: %w", stream, err)
	}
	before, err := decode(raw)
	if err != nil {
		return Result{}, fmt.Errorf("reading %s: %w", stream, err)
	}
	have, err := maxConsumers(before)
	if err != nil {
		return Result{}, fmt.Errorf("reading %s: %w", stream, err)
	}
	res := Result{Before: have, After: have}
	switch {
	case have == 0:
		return res, fmt.Errorf("%s reports %s 0, which says nothing about what it holds; not raising it", stream, maxConsumersKey)
	case have < 0 || have >= want:
		return res, nil
	}

	update, err := decode(raw)
	if err != nil {
		return res, err
	}
	update[maxConsumersKey] = json.Number(strconv.Itoa(want))
	body, err := json.Marshal(update)
	if err != nil {
		return res, fmt.Errorf("writing the update: %w", err)
	}
	if _, err := request(ctx, nc, "$JS.API.STREAM.UPDATE."+stream, body); err != nil {
		return res, fmt.Errorf("updating %s: %w", stream, err)
	}
	res.Raised = true

	raw, err = streamConfig(ctx, nc, stream)
	if err != nil {
		return res, fmt.Errorf("reading %s back: %w", stream, err)
	}
	after, err := decode(raw)
	if err != nil {
		return res, fmt.Errorf("reading %s back: %w", stream, err)
	}
	if res.After, err = maxConsumers(after); err != nil {
		return res, fmt.Errorf("reading %s back: %w", stream, err)
	}
	if res.After != want {
		return res, fmt.Errorf("%s reads %s %d after the update, not %d", stream, maxConsumersKey, res.After, want)
	}
	if changed := Changed(before, after); len(changed) != 1 || changed[0] != maxConsumersKey {
		return res, fmt.Errorf("%s changed more than %s: %s", stream, maxConsumersKey, strings.Join(changed, ", "))
	}
	return res, nil
}

// Main runs `tasks-raise [flags]` as the operator image's subcommand and
// returns the process's exit code: 0 when the stream holds at least the
// target (raised now or already), 1 when it could not connect, the update
// was refused, or the read-back found anything but max_consumers changed, 2
// for bad flags.
func Main(ctx context.Context, args []string, stdout, stderr io.Writer) int {
	fs := flag.NewFlagSet("tasks-raise", flag.ContinueOnError)
	fs.SetOutput(stderr)
	server := fs.String("server", "", "the bus's client URL")
	caFile := fs.String("ca-file", "", "the bus CA bundle")
	user := fs.String("user", "", "the bus principal; its inbox prefix is _INBOX.<user>")
	tokenFile := fs.String("token-file", "", "the projected bus token")
	stream := fs.String("stream", "", "the stream to raise")
	want := fs.Int("max-consumers", 0, "the max_consumers to raise it to")
	if err := fs.Parse(args); err != nil {
		return 2
	}
	if *server == "" || *user == "" || *tokenFile == "" || *stream == "" || *want < 1 {
		fmt.Fprintln(stderr, "tasks-raise: --server, --user, --token-file, --stream and a --max-consumers of at least 1 are required")
		return 2
	}
	token, err := os.ReadFile(*tokenFile)
	if err != nil {
		fmt.Fprintf(stderr, "tasks-raise: reading the bus token: %v\n", err)
		return 1
	}
	opts := []nats.Option{nats.Name("tasks-raise"), nats.UserInfo(*user, strings.TrimSpace(string(token))), nats.CustomInboxPrefix("_INBOX." + *user)}
	if *caFile != "" {
		opts = append(opts, nats.RootCAs(*caFile))
	}
	nc, err := nats.Connect(*server, opts...)
	if err != nil {
		fmt.Fprintf(stderr, "tasks-raise: connecting: %v\n", err)
		return 1
	}
	defer nc.Close()
	res, err := Raise(ctx, nc, *stream, *want)
	if err != nil {
		fmt.Fprintf(stderr, "tasks-raise: %v\n", err)
		return 1
	}
	if !res.Raised {
		fmt.Fprintf(stdout, "tasks-raise: %s already holds max_consumers %d (target %d); nothing to do\n", *stream, res.Before, *want)
		return 0
	}
	fmt.Fprintf(stdout, "tasks-raise: %s max_consumers %d -> %d; nothing else in its config changed\n", *stream, res.Before, res.After)
	return 0
}
