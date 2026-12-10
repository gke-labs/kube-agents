/*
Copyright 2026.

Licensed under the Apache License, Version 2.0 (the "License");
you may not use this file except in compliance with the License.
You may obtain a copy of the License at

    http://www.apache.org/licenses/LICENSE-2.0

Unless required by applicable law or agreed to in writing, software
distributed under the License is distributed on an "AS IS" BASIS,
WITHOUT WARRANTIES OR CONDITIONS OF ANY KIND, either express or implied.
See the License for the specific language governing permissions and
limitations under the License.
*/

package controller

import (
	"io/fs"
	"os"
	"path/filepath"
	"regexp"
	"strings"
	"testing"

	"github.com/nats-io/nats.go"

	"github.com/gke-labs/kube-agents/k8s-operator/internal/busmigrate"
)

// Every stream on the bus keeps limits retention (#8252). From nats-server
// 2.14 only a stream's leader proposes deleting acked messages, which only
// interest and work-queue retention do: while an older server leads during a
// mixed-version roll, the newer followers of such a stream keep messages the
// leader deleted, and their replicas still report as current. Under limits
// retention an ack deletes nothing, so the hop gate the cumulative bus
// upgrade plans (#8031) checks replica currency only. A stream with another
// retention needs that gate to check its replicas agree on message count and
// first sequence before the 2.14 hop, and these tests fail until someone
// decides it has.
const nonLimitsRetentionHint = "the bus upgrade's hop gate checks replica currency only, which is enough for limits retention; " +
	"a stream with interest or work-queue retention needs the gate to also check that its replicas agree on message count and first sequence " +
	"before the 2.14 hop (#8252, part of #8031)"

// The provision script's streams, held to a2aStreamPolicies by
// TestTheStreamPoliciesAreTheProvisionScripts, are all limits retention, and
// so is every stream a fresh install creates.
func TestEveryProvisionedStreamKeepsLimitsRetention(t *testing.T) {
	for _, p := range a2aStreamPolicies(a2aTestAgent(), 3) {
		if p.Retention != nats.LimitsPolicy {
			t.Errorf("stream %s has %v retention: %s", p.Name, p.Retention, nonLimitsRetentionHint)
		}
	}
	fresh, err := busmigrate.LoadFreshStreams()
	if err != nil {
		t.Fatal(err)
	}
	if len(fresh.Streams) == 0 {
		t.Fatal("the fresh-install reference lists no streams")
	}
	for name, cfg := range fresh.Streams {
		if cfg.Retention != nats.LimitsPolicy {
			t.Errorf("a fresh install creates stream %s with %v retention: %s", name, cfg.Retention, nonLimitsRetentionHint)
		}
	}
}

// nonLimitsRetention matches a non-limits retention in Go source: the nats.go
// and jetstream constants, a nats CLI flag in a rendered script, or a stream
// config's JSON in a raw API payload. These are the spellings in use; a
// numeric literal (nats.RetentionPolicy(2)) or a retention held in a variable
// would slip past, which isn't worth a type-checked walk.
var nonLimitsRetention = regexp.MustCompile(`\b(WorkQueuePolicy|InterestPolicy)\b|--retention[= ]+['"]?(work|interest)|"retention"\s*:\s*"(workqueue|interest)"`)

// namesNonLimitsRetention is whether a source line, not a comment, names a
// non-limits retention. Only // lines are skipped: a match inside a /* */
// block still fails, which errs toward a false alarm.
func namesNonLimitsRetention(line string) bool {
	return !strings.HasPrefix(strings.TrimSpace(line), "//") && nonLimitsRetention.MatchString(line)
}

// No stream is made with another retention anywhere else either: no non-test
// Go under a2a/ or k8s-operator/ names one. A stream config that leaves
// Retention unset gets limits, the default.
func TestNoSourceMakesANonLimitsStream(t *testing.T) {
	root, err := filepath.Abs(filepath.Join("..", "..", ".."))
	if err != nil {
		t.Fatal(err)
	}
	scanned := 0
	for _, dir := range []string{"a2a", "k8s-operator"} {
		base := filepath.Join(root, dir)
		if _, err := os.Stat(base); err != nil {
			t.Fatalf("%s: %v (the scan needs the whole repository)", base, err)
		}
		err := filepath.WalkDir(base, func(path string, d fs.DirEntry, err error) error {
			if err != nil {
				return err
			}
			if d.IsDir() {
				if name := d.Name(); name == "vendor" || name == "testdata" || name == "node_modules" || strings.HasPrefix(name, ".") {
					return filepath.SkipDir
				}
				return nil
			}
			if !strings.HasSuffix(path, ".go") || strings.HasSuffix(path, "_test.go") {
				return nil
			}
			src, err := os.ReadFile(path)
			if err != nil {
				return err
			}
			scanned++
			for i, line := range strings.Split(string(src), "\n") {
				if namesNonLimitsRetention(line) {
					rel, _ := filepath.Rel(root, path)
					t.Errorf("%s:%d names a non-limits retention (%s): %s", rel, i+1, strings.TrimSpace(line), nonLimitsRetentionHint)
				}
			}
			return nil
		})
		if err != nil {
			t.Fatal(err)
		}
	}
	if scanned < 100 {
		t.Fatalf("scanned %d Go files; the walk missed the tree", scanned)
	}
}

// The pattern catches each way a non-limits stream is written, and nothing a
// limits stream or a comment is.
func TestTheRetentionPatternMatchesWhatItShould(t *testing.T) {
	for line, want := range map[string]bool{
		`Retention: nats.WorkQueuePolicy,`:          true,
		`Retention: jetstream.InterestPolicy,`:      true,
		`--subjects='a.>' --retention=work \`:       true,
		`--retention interest --storage=file`:       true,
		`--retention='workq'`:                       true,
		`{"name":"Q","retention":"workqueue"}`:      true,
		`"retention": "interest",`:                  true,
		`// a stream never uses InterestPolicy`:     false,
		`"retention":"limits"`:                      false,
		`Retention: nats.LimitsPolicy,`:             false,
		`--storage=file --retention=limits \`:       false,
		`// interest in the policy is limited here`: false,
	} {
		if got := namesNonLimitsRetention(line); got != want {
			t.Errorf("%q: matched %v, want %v", line, got, want)
		}
	}
}
