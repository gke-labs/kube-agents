package teamsinbound

import (
	"bytes"
	"encoding/json"
	"testing"
	"unicode/utf8"
)

// FuzzParseFrame feeds the frame parser, and what reads a parsed frame's
// arguments, anything a peer could send. Nothing may panic, and a frame the
// parser accepts holds what the parser promises: UTF-8, one message per
// record separator, and a target on every invocation.
func FuzzParseFrame(f *testing.F) {
	envelope := string(mustJSON(envelopeFor(activityJSON(nil), nil)))
	for _, seed := range []string{
		`{"type":6}` + "\x1e",
		`{}` + "\x1e",
		`{"type":1,"target":"SocketReady","arguments":[{"connectionId":"abc"}]}` + "\x1e",
		`{"type":1,"target":"SocketReady","arguments":["abc"]}` + "\x1e",
		`{"type":1,"invocationId":"1","target":"Activity","arguments":[` + envelope + `]}` + "\x1e",
		`{"type":1,"target":"SocketClosing","arguments":[{"code":"Replaced"}]}` + "\x1e",
		`{"type":7,"error":"bye","allowReconnect":true}` + "\x1e",
		`{"type":6}` + "\x1e" + `{"type":3,"invocationId":"1","result":null}` + "\x1e",
		`{"type":1,"type":1,"target":"x","arguments":[]}` + "\x1e",
		`{"type":1,"target":"Activity","arguments":[{"payload":"{}","botKey":7,"headers":[]}]}` + "\x1e",
		`{"type":1,"target":"Activity","arguments":[null]}` + "\x1e",
		`{"type":1,"target":"Activity","arguments":[[[[[[]]]]]]}` + "\x1e",
		"\x1e", "", "{", `{"type":`, "\xff\x1e", `{"type":1e400}` + "\x1e", `{"type":-1}` + "\x1e",
	} {
		f.Add([]byte(seed))
	}
	f.Fuzz(func(t *testing.T, data []byte) {
		msgs, err := parseFrame(data)
		if err != nil {
			if msgs != nil {
				t.Fatalf("a refused frame returned messages: %+v", msgs)
			}
			return
		}
		if !utf8.Valid(data) {
			t.Fatal("a frame that is not UTF-8 was accepted")
		}
		if got, want := len(msgs), bytes.Count(data, []byte{recordSeparator}); got != want {
			t.Fatalf("%d messages from %d records", got, want)
		}
		for _, msg := range msgs {
			if msg.Type != hubInvocation {
				continue
			}
			if msg.Target == "" || msg.Arguments == nil {
				t.Fatalf("an invocation without a target or arguments was accepted: %+v", msg)
			}
			for _, arg := range msg.Arguments {
				if !json.Valid(arg) {
					t.Fatalf("an argument is not JSON: %q", arg)
				}
			}
			// What reads the arguments must take anything.
			_ = socketReadyConnectionID(msg.Arguments)
			_ = socketClosingCode(msg.Arguments)
			if env, err := decodeEnvelope(msg.Arguments); err == nil {
				if len(env.payload) == 0 {
					t.Fatal("an envelope without a payload was accepted")
				}
				_, _ = decodeActivity(env.payload)
			}
		}
	})
}

// FuzzStrictObject holds the strict decoder to its promise: whatever it
// accepts is one JSON object with no key named twice.
func FuzzStrictObject(f *testing.F) {
	for _, seed := range []string{`{}`, `{"a":1}`, `{"a":1,"a":2}`, `{"a":{"a":1,"a":2}}`, `{"a":1} x`, `[]`, `null`, ` {"a" : [1, {"b": null}] } `, `{"a":1,}`, "{\"a\":\"\xff\"}"} {
		f.Add([]byte(seed))
	}
	f.Fuzz(func(t *testing.T, data []byte) {
		obj, err := strictObject(data)
		if err != nil {
			return
		}
		var loose map[string]json.RawMessage
		if err := json.Unmarshal(data, &loose); err != nil || loose == nil {
			t.Fatalf("strictObject accepted what encoding/json does not read as an object: %q (%v)", data, err)
		}
		if len(loose) != len(obj) {
			t.Fatalf("strictObject kept %d keys of %d", len(obj), len(loose))
		}
		for k, v := range obj {
			if !json.Valid(v) {
				t.Fatalf("key %q holds %q, not JSON", k, v)
			}
		}
	})
}
