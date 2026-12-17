package main

import (
	"context"
	"encoding/json"
	"errors"
	"testing"
	"time"

	"github.com/nats-io/nats.go"

	"github.com/gke-labs/kube-agents/a2a/lib"
)

// fakeReadRoute answers every ask on a2a.console.read.* the way the
// gateway's route does: on the ask's reply subject, which it checks is in
// the console reply namespace, with what answer returns.
func fakeReadRoute(t *testing.T, url string, answer func(op string, ask lib.ConsoleReadAsk) lib.ConsoleReadAnswer) *[]string {
	t.Helper()
	nc, err := nats.Connect(url)
	if err != nil {
		t.Fatal(err)
	}
	t.Cleanup(nc.Close)
	replies := &[]string{}
	if _, err := nc.Subscribe(lib.ConsoleReadWildcard, func(m *nats.Msg) {
		*replies = append(*replies, m.Reply)
		if !lib.ValidConsoleReadReplySubject(m.Reply) {
			return
		}
		op, err := lib.ParseConsoleReadSubject(m.Subject)
		if err != nil {
			return
		}
		ask, err := lib.DecodeConsoleReadAsk(m.Data)
		if err != nil {
			return
		}
		data, _ := json.Marshal(answer(op, ask))
		_ = nc.Publish(m.Reply, data)
	}); err != nil {
		t.Fatal(err)
	}
	_ = nc.Flush()
	return replies
}

// An ask goes to its op's subject with the login token, and its answer comes
// back on a fresh reply subject in the console reply namespace.
func TestAConsoleReadAsksItsOpAndTakesTheAnswer(t *testing.T) {
	s := startDoorServer(t)
	var gotOp string
	var gotAsk lib.ConsoleReadAsk
	replies := fakeReadRoute(t, s.ClientURL(), func(op string, ask lib.ConsoleReadAsk) lib.ConsoleReadAnswer {
		gotOp, gotAsk = op, ask
		return lib.ConsoleReadAnswer{Conversations: []lib.ConsoleConversation{{Key: "console:0123456789abcdef0123456789abcdef", Turns: 2}}, More: true}
	})
	d := testDoor(t, s.ClientURL())
	answer, err := d.read(context.Background(), lib.ConsoleReadConversations, lib.ConsoleReadAsk{Token: "Bearer tok", Limit: 5}, 0)
	if err != nil {
		t.Fatal(err)
	}
	if len(answer.Conversations) != 1 || !answer.More {
		t.Fatalf("answer = %+v", answer)
	}
	if gotOp != lib.ConsoleReadConversations || gotAsk.Token != "Bearer tok" || gotAsk.Limit != 5 {
		t.Fatalf("route got op %q ask %+v", gotOp, gotAsk)
	}
	if _, err := d.read(context.Background(), lib.ConsoleReadConversations, lib.ConsoleReadAsk{}, 0); err != nil {
		t.Fatal(err)
	}
	if len(*replies) != 2 || (*replies)[0] == (*replies)[1] || !replySubjectShape.MatchString((*replies)[0]) {
		t.Fatalf("reply subjects = %q; want two fresh a2a.console.reply.<32 hex>", *replies)
	}
}

// An answer with a code is a refusal carrying it; a route that never
// answers ends the ask after the bound; a bus that is down sends nothing.
func TestAConsoleReadRefusalSilenceAndDownBus(t *testing.T) {
	s := startDoorServer(t)
	fakeReadRoute(t, s.ClientURL(), func(op string, _ lib.ConsoleReadAsk) lib.ConsoleReadAnswer {
		return lib.ConsoleReadAnswer{Code: lib.ConsoleReadNotFound}
	})
	d := testDoor(t, s.ClientURL())
	_, err := d.read(context.Background(), lib.ConsoleReadTranscript, lib.ConsoleReadAsk{Conversation: "console:x"}, 0)
	var refused *consoleReadRefusal
	if !errors.As(err, &refused) || refused.Code != lib.ConsoleReadNotFound {
		t.Fatalf("err = %v, want a not-found refusal", err)
	}

	silent := startDoorServer(t)
	ds := testDoor(t, silent.ClientURL())
	start := time.Now()
	if _, err := ds.read(context.Background(), lib.ConsoleReadConversations, lib.ConsoleReadAsk{}, 200*time.Millisecond); !errors.Is(err, errConsoleReadSilent) {
		t.Fatalf("err = %v, want errConsoleReadSilent", err)
	}
	if took := time.Since(start); took > 3*time.Second {
		t.Fatalf("the silent read took %v", took)
	}

	nc, err := nats.Connect("nats://127.0.0.1:1", nats.RetryOnFailedConnect(true), nats.MaxReconnects(-1))
	if err != nil {
		t.Fatal(err)
	}
	t.Cleanup(nc.Close)
	down := &consoleDoor{nc: nc, firstFrame: time.Second}
	if _, err := down.read(context.Background(), lib.ConsoleReadConversations, lib.ConsoleReadAsk{}, 0); !errors.Is(err, errConsoleDoorDown) {
		t.Fatalf("err = %v, want errConsoleDoorDown", err)
	}
}
