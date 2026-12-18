package lib

import (
	"encoding/json"
	"strings"
	"testing"
	"time"
)

func TestTheChatsOpIsAConsoleReadOp(t *testing.T) {
	op, err := ParseConsoleReadSubject(ConsoleReadPrefix + ConsoleReadChats)
	if err != nil || op != ConsoleReadChats {
		t.Fatalf("ParseConsoleReadSubject(chats) = %q, %v", op, err)
	}
}

// A chats row carries an id, a backend, a kind and a time, a title only when
// it has one and a count only on an aggregate direct row.
func TestAChatsRowWithNoTitleOmitsIt(t *testing.T) {
	at := time.Date(2026, 12, 18, 10, 0, 0, 0, time.UTC)
	raw, err := json.Marshal(ConsoleReadAnswer{Chats: []ConsoleChat{
		{ID: "0123456789abcdef0123456789abcdef", Backend: "slack", Kind: "dm", LastActivity: at},
		{ID: "fedcba9876543210fedcba9876543210", Backend: "gchat", Kind: "group", Title: "restart the canary", LastActivity: at},
		{ID: "00112233445566778899aabbccddeeff", Backend: "teams", Kind: "dm", LastActivity: at, Count: 3},
	}, More: true})
	if err != nil {
		t.Fatal(err)
	}
	want := `{"chats":[{"id":"0123456789abcdef0123456789abcdef","backend":"slack","kind":"dm","lastActivity":"2026-12-18T10:00:00Z"},` +
		`{"id":"fedcba9876543210fedcba9876543210","backend":"gchat","kind":"group","title":"restart the canary","lastActivity":"2026-12-18T10:00:00Z"},` +
		`{"id":"00112233445566778899aabbccddeeff","backend":"teams","kind":"dm","lastActivity":"2026-12-18T10:00:00Z","count":3}],"more":true}`
	if string(raw) != want {
		t.Fatalf("answer = %s\nwant     %s", raw, want)
	}
	if strings.Count(string(raw), `"title"`) != 1 {
		t.Errorf("want one title key: %s", raw)
	}
}
