package gateway

import (
	"bytes"
	"encoding/json"
	"io"
	"log/slog"
	"os"
	"path/filepath"
	"testing"

	"github.com/gke-labs/kube-agents/a2a/lib"
)

// The gateway reads the mark of a profile's card into the card of its
// directory. A card with a mark that this build does not know, a string or a
// value of another JSON type, is not refused: it takes the place of the
// profile's card from before, which has no mark, and the directory has the
// new mark (docs/designs/profile-namespace-bound.md, "Names for the build").
func TestTheDirectoryTakesACardWithTheMarkAndWithAnUnknownMark(t *testing.T) {
	const (
		profile     = "devteam"
		fixtureMark = `"targetShape": "namespace"`
	)
	payload, err := os.ReadFile(filepath.Join("testdata", "namespace-bound", "agent-card-with-the-mark.json"))
	if err != nil {
		t.Fatal(err)
	}
	if bytes.Count(payload, []byte(fixtureMark)) != 1 {
		t.Fatalf("the fixture does not have %s exactly one time", fixtureMark)
	}
	before, err := json.Marshal(lib.AgentCard{Name: profile, Tiers: []string{"read"}})
	if err != nil {
		t.Fatal(err)
	}
	for _, c := range []struct {
		name  string
		mark  string
		want  lib.TargetShape
		known bool
	}{
		{"the mark of the design", fixtureMark, lib.TargetShapeNamespace, true},
		{"a string that this build does not know", `"targetShape": "a-later-shape"`, "a-later-shape", false},
		{"a value that is no string", `"targetShape": 5`, "5", false},
	} {
		t.Run(c.name, func(t *testing.T) {
			f := &directoryFeed{dir: newProfileDirectory(), log: slog.New(slog.NewTextHandler(io.Discard, nil)), live: map[string]bool{}}
			for _, card := range [][]byte{before, bytes.Replace(payload, []byte(fixtureMark), []byte(c.mark), 1)} {
				env, err := lib.NewAgentCardEnvelope(lib.Party{Session: "operator", Profile: profile}, "corr-card", card)
				if err != nil {
					t.Fatal(err)
				}
				raw, err := json.Marshal(env)
				if err != nil {
					t.Fatal(err)
				}
				if !f.apply(lib.AgentSubject(profile), raw, true) {
					t.Fatalf("the card %s was not applied", card)
				}
			}
			card, ok := f.dir.lookup(profile)
			if !ok {
				t.Fatal("the card is not in the directory")
			}
			if card.TargetShape != c.want {
				t.Errorf("the card's mark = %q, want %q: the card from before has no mark", card.TargetShape, c.want)
			}
			if got := lib.ValidTargetShape(card.TargetShape); got != c.known {
				t.Errorf("ValidTargetShape of the card's mark = %v, want %v", got, c.known)
			}
		})
	}
}
