package gateway

import (
	"io"
	"log/slog"
	"strings"
	"testing"
)

// The chunks after the first of one long message are marked as continuing
// the post before them on the inject door's transcript, and a separate
// message's post is not (#9076): a reader joins a message's chunks and keeps
// messages apart.
func TestTheInjectDoorMarksAMessagesLaterChunksAsContinuing(t *testing.T) {
	door, err := NewInjectAdapter("127.0.0.1:0", injectTestToken, injectTestGrace, nil)
	if err != nil {
		t.Fatal(err)
	}
	g := &Gateway{adapter: door, log: slog.New(slog.NewTextHandler(io.Discard, nil))}
	const conv = injectKeyPrefix + "continues"
	long := strings.Repeat("a line of the child's answer\n", 200) + "seeded-d: cgroup-v2-runtime: none"
	g.post(conv, long)
	g.post(conv, "Only seeded-b is blocked.")
	entries, _, _ := door.snapshot(conv, 0, "")
	var posts []InjectEntry
	for _, e := range entries {
		if e.Kind == InjectEntryPost {
			posts = append(posts, e)
		}
	}
	if len(posts) < 3 {
		t.Fatalf("posts = %d, want the long message in two or more chunks and the second message", len(posts))
	}
	var rebuilt strings.Builder
	for i, p := range posts[:len(posts)-1] {
		if want := i > 0; p.Continues != want {
			t.Errorf("chunk %d continues = %v, want %v", i, p.Continues, want)
		}
		rebuilt.WriteString(p.Text)
	}
	if rebuilt.String() != long {
		t.Error("the chunks joined with nothing between do not rebuild the message")
	}
	if last := posts[len(posts)-1]; last.Continues || last.Text != "Only seeded-b is blocked." {
		t.Errorf("the second message's post = %+v, want a post that continues nothing", last)
	}
	// A rated answer's last chunk goes through PostMessage and is marked too.
	g.post(conv, "x")
	if _, err := door.PostMessage(conv, OutMessage{Text: "tail", Continues: true}); err != nil {
		t.Fatal(err)
	}
	entries, _, _ = door.snapshot(conv, 0, "")
	if tail := entries[len(entries)-1]; tail.Kind != InjectEntryPost || !tail.Continues {
		t.Errorf("PostMessage with Continues recorded %+v", tail)
	}
}
