package dispatch

import (
	"bytes"
	"io"
	"log/slog"
	"os"
	"path/filepath"
	"testing"

	"github.com/gke-labs/kube-agents/a2a/lib"
)

// The dispatcher reads the mark of a profile's line into the line it holds.
// A line with a mark that this build does not know, a string or a value of
// another JSON type, does not hold the config: the config loads, and the line
// has that mark (docs/designs/profile-namespace-bound.md, "Names for the
// build").
func TestTheDispatchConfigLoadsWithTheMarkAndWithAnUnknownMark(t *testing.T) {
	t.Parallel()
	const fixtureMark = `"targetShape": "namespace"`
	raw, err := os.ReadFile(filepath.Join("testdata", "namespace-bound", "dispatch-config-with-the-mark.json"))
	if err != nil {
		t.Fatal(err)
	}
	if bytes.Count(raw, []byte(fixtureMark)) != 1 {
		t.Fatalf("the fixture does not have %s exactly one time", fixtureMark)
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
			store := NewConfigStore(slog.New(slog.NewTextHandler(io.Discard, nil)))
			if err := store.Update(bytes.Replace(raw, []byte(fixtureMark), []byte(c.mark), 1)); err != nil {
				t.Fatalf("the config was refused: %v", err)
			}
			cfg := store.Config()
			if len(cfg.Profiles) != 1 {
				t.Fatalf("the config has %d profiles, want 1", len(cfg.Profiles))
			}
			if got := cfg.Profiles[0].TargetShape; got != c.want {
				t.Errorf("the line's mark = %q, want %q", got, c.want)
			}
			if got := lib.ValidTargetShape(cfg.Profiles[0].TargetShape); got != c.known {
				t.Errorf("ValidTargetShape of the line's mark = %v, want %v", got, c.known)
			}
		})
	}
}
