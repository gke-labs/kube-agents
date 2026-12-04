package tasksraise

import (
	"bytes"
	"context"
	"encoding/json"
	"errors"
	"path/filepath"
	"strings"
	"testing"

	"github.com/nats-io/nats.go"
)

// fakeBus answers STREAM.INFO with info[i] for the i-th read and records
// every STREAM.UPDATE body; update, when set, is the update's reply.
type fakeBus struct {
	info    []string
	reads   int
	updates [][]byte
	update  string
	subj    []string
}

func (f *fakeBus) RequestWithContext(_ context.Context, subj string, data []byte) (*nats.Msg, error) {
	f.subj = append(f.subj, subj)
	switch {
	case strings.HasPrefix(subj, "$JS.API.STREAM.INFO."):
		if f.reads >= len(f.info) {
			return nil, errors.New("no more reads")
		}
		f.reads++
		return &nats.Msg{Data: []byte(`{"type":"io.nats.jetstream.api.v1.stream_info_response","config":` + f.info[f.reads-1] + `}`)}, nil
	case strings.HasPrefix(subj, "$JS.API.STREAM.UPDATE."):
		f.updates = append(f.updates, append([]byte(nil), data...))
		if f.update != "" {
			return &nats.Msg{Data: []byte(f.update)}, nil
		}
		return &nats.Msg{Data: []byte(`{"config":` + string(data) + `}`)}, nil
	}
	return nil, errors.New("unexpected subject " + subj)
}

// narrow is a TASKS config as a server reports it, with a byte limit a
// float64 can't hold exactly, a field nats.go's StreamConfig doesn't model,
// and the server's own metadata.
const narrow = `{"name":"TASKS","subjects":["a2a.tasks.>"],"max_consumers":64,"max_bytes":9007199254740993,"some_future_field":{"x":1},"metadata":{"_nats.ver":"2.10.29","owner":"provision"}}`

func withMax(cfg string, n string) string {
	return strings.Replace(cfg, `"max_consumers":64`, `"max_consumers":`+n, 1)
}

// A narrow stream is sent back exactly as the server reported it, but for
// max_consumers, and the read-back passes.
func TestRaiseSendsBackTheReportedConfigWithOnlyMaxConsumersChanged(t *testing.T) {
	bus := &fakeBus{info: []string{narrow, withMax(narrow, "200")}}
	res, err := Raise(context.Background(), bus, "TASKS", 200)
	if err != nil {
		t.Fatalf("Raise: %v", err)
	}
	if !res.Raised || res.Before != 64 || res.After != 200 {
		t.Fatalf("result %+v, want raised 64 -> 200", res)
	}
	if len(bus.updates) != 1 {
		t.Fatalf("%d updates, want 1", len(bus.updates))
	}
	want, _ := decode(json.RawMessage(withMax(narrow, "200")))
	got, err := decode(bus.updates[0])
	if err != nil {
		t.Fatalf("decoding the update: %v", err)
	}
	if changed := Changed(want, got); len(changed) != 0 {
		t.Errorf("the update differs from the reported config with max_consumers 200 in %v: %s", changed, bus.updates[0])
	}
	if !bytes.Contains(bus.updates[0], []byte(`9007199254740993`)) {
		t.Errorf("the byte limit lost precision in the update: %s", bus.updates[0])
	}
	if !bytes.Contains(bus.updates[0], []byte(`"_nats.ver":"2.10.29"`)) {
		t.Errorf("the update dropped the reported metadata: %s", bus.updates[0])
	}
	wantSubj := []string{"$JS.API.STREAM.INFO.TASKS", "$JS.API.STREAM.UPDATE.TASKS", "$JS.API.STREAM.INFO.TASKS"}
	if strings.Join(bus.subj, " ") != strings.Join(wantSubj, " ") {
		t.Errorf("subjects %v, want %v", bus.subj, wantSubj)
	}
}

// A stream at the target or above, or unlimited, gets no update.
func TestRaiseLeavesAWideStreamAlone(t *testing.T) {
	for _, n := range []string{"200", "500", "-1"} {
		bus := &fakeBus{info: []string{withMax(narrow, n)}}
		res, err := Raise(context.Background(), bus, "TASKS", 200)
		if err != nil || res.Raised || len(bus.updates) != 0 {
			t.Errorf("max_consumers %s: result %+v, err %v, %d updates; want left alone", n, res, err, len(bus.updates))
		}
	}
}

// max_consumers 0 or absent says nothing about the stream's width.
func TestRaiseRefusesAStreamThatReportsNoWidth(t *testing.T) {
	for name, cfg := range map[string]string{
		"zero":   withMax(narrow, "0"),
		"absent": strings.Replace(narrow, `"max_consumers":64,`, "", 1),
	} {
		bus := &fakeBus{info: []string{cfg}}
		if _, err := Raise(context.Background(), bus, "TASKS", 200); err == nil || len(bus.updates) != 0 {
			t.Errorf("%s: err %v, %d updates; want refused, no update", name, err, len(bus.updates))
		}
	}
}

// The read-back fails the run when anything but max_consumers moved, or
// max_consumers isn't the target. The server's own metadata keys may move.
func TestTheReadBackChecksOnlyMaxConsumersChanged(t *testing.T) {
	cases := []struct {
		name, after, wantErr string
	}{
		{"another field moved", strings.Replace(withMax(narrow, "200"), `"subjects":["a2a.tasks.>"]`, `"subjects":["a2a.tasks.>","x"]`, 1), "subjects"},
		{"an unmodelled field moved", strings.Replace(withMax(narrow, "200"), `{"x":1}`, `{"x":2}`, 1), "some_future_field"},
		{"a field appeared", strings.Replace(withMax(narrow, "200"), `"name":"TASKS",`, `"name":"TASKS","sealed":true,`, 1), "sealed"},
		{"a user metadata key moved", strings.Replace(withMax(narrow, "200"), `"owner":"provision"`, `"owner":"else"`, 1), "metadata"},
		{"the width is not the target", withMax(narrow, "100"), "not 200"},
		{"the width did not move", narrow, "not 200"},
	}
	for _, tc := range cases {
		bus := &fakeBus{info: []string{narrow, tc.after}}
		_, err := Raise(context.Background(), bus, "TASKS", 200)
		if err == nil || !strings.Contains(err.Error(), tc.wantErr) {
			t.Errorf("%s: err %v, want one naming %q", tc.name, err, tc.wantErr)
		}
	}
	ok := strings.Replace(withMax(narrow, "200"), `"_nats.ver":"2.10.29"`, `"_nats.ver":"2.12.1","_nats.level":"1"`, 1)
	bus := &fakeBus{info: []string{narrow, ok}}
	if _, err := Raise(context.Background(), bus, "TASKS", 200); err != nil {
		t.Errorf("only the server's metadata moved: %v, want a pass", err)
	}
}

// A refused update fails the run with the server's description.
func TestRaiseReportsARefusedUpdate(t *testing.T) {
	bus := &fakeBus{info: []string{narrow}, update: `{"error":{"code":500,"err_code":10052,"description":"stream configuration update can not change MaxConsumers"}}`}
	_, err := Raise(context.Background(), bus, "TASKS", 200)
	if err == nil || !strings.Contains(err.Error(), "can not change MaxConsumers") {
		t.Errorf("err %v, want the server's refusal", err)
	}
}

// A missing required flag is a usage error (2), named on stderr; a token
// file that can't be read fails the run (1) before any connection.
func TestMainRefusesIncompleteFlags(t *testing.T) {
	full := []string{"--server", "tls://bus:4222", "--user", "tasks-raise", "--token-file", filepath.Join(t.TempDir(), "missing"), "--stream", "TASKS", "--max-consumers", "200"}
	for i := 0; i < len(full); i += 2 {
		args := append(append([]string{}, full[:i]...), full[i+2:]...)
		var out, errOut bytes.Buffer
		if code := Main(context.Background(), args, &out, &errOut); code != 2 {
			t.Errorf("without %s: exit %d, want 2", full[i], code)
		}
		if !strings.Contains(errOut.String(), "required") {
			t.Errorf("without %s: stderr %q names no required flag", full[i], errOut.String())
		}
	}
	var out, errOut bytes.Buffer
	if code := Main(context.Background(), full, &out, &errOut); code != 1 || !strings.Contains(errOut.String(), "reading the bus token") {
		t.Errorf("unreadable token: exit %d, stderr %q; want 1 and the token named", code, errOut.String())
	}
	if code := Main(context.Background(), append(full[:len(full)-1], "many"), &out, &errOut); code != 2 {
		t.Errorf("a bad --max-consumers: exit %d, want 2", code)
	}
}
