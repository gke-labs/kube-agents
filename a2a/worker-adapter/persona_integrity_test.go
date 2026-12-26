package workeradapter

import (
	"bytes"
	"context"
	"crypto/sha256"
	"encoding/hex"
	"io/fs"
	"log/slog"
	"os"
	"path/filepath"
	"sort"
	"strings"
	"testing"

	"github.com/gke-labs/kube-agents/a2a/lib"
	"github.com/gke-labs/kube-agents/a2a/lib/coreagentwire"
	"github.com/gke-labs/kube-agents/a2a/lib/persona"
)

const examplePersona = "../lib/persona/testdata/example"

// personaWithManifest copies the example persona and records it the way an
// image build would: one sha256sum line per regular file but the manifest.
func personaWithManifest(t *testing.T) string {
	t.Helper()
	dst := t.TempDir()
	var lines []string
	err := filepath.WalkDir(examplePersona, func(p string, d fs.DirEntry, err error) error {
		if err != nil {
			return err
		}
		rel, _ := filepath.Rel(examplePersona, p)
		target := filepath.Join(dst, rel)
		if d.IsDir() {
			return os.MkdirAll(target, 0o755)
		}
		info, err := d.Info()
		if err != nil {
			return err
		}
		data, err := os.ReadFile(p)
		if err != nil {
			return err
		}
		sum := sha256.Sum256(data)
		lines = append(lines, hex.EncodeToString(sum[:])+"  ./"+filepath.ToSlash(rel))
		return os.WriteFile(target, data, info.Mode().Perm())
	})
	if err != nil {
		t.Fatal(err)
	}
	sort.Strings(lines)
	if err := os.WriteFile(filepath.Join(dst, persona.IntegrityManifestFile), []byte(strings.Join(lines, "\n")+"\n"), 0o644); err != nil {
		t.Fatal(err)
	}
	return dst
}

func TestParsePersonaIntegrity(t *testing.T) {
	for v, want := range map[string]bool{"": false, lib.PersonaIntegrityRequired: true} {
		got, err := ParsePersonaIntegrity(v)
		if err != nil || got != want {
			t.Errorf("ParsePersonaIntegrity(%q) = %v, %v; want %v", v, got, err, want)
		}
	}
	// A misspelling stops the worker rather than leave the check off.
	for _, v := range []string{"Required", "true", "1", "optional", " required"} {
		if _, err := ParsePersonaIntegrity(v); err == nil {
			t.Errorf("ParsePersonaIntegrity(%q) accepted", v)
		}
	}
}

// A persona whose files don't match its build-time manifest stops the worker
// before it takes a task, and the error names the file, whichever harness
// the profile runs: the check comes before anything harness-specific, so it
// holds on the Antigravity driver as on core-agent (a cross-driver
// conformance case). Each case runs its own driver as
// well as its own persona harness.
func TestAPersonaThatDiffersFromItsManifestStopsTheWorker(t *testing.T) {
	for _, tc := range []struct {
		harness persona.Harness
		driver  Driver
	}{
		{persona.CoreAgent, NewCoreAgentDriver(coreagentwire.Policy{}, nil)},
		{persona.Antigravity, agyDriver{}},
	} {
		harness := tc.harness
		t.Run(string(harness), func(t *testing.T) {
			dir := personaWithManifest(t)
			skill := filepath.Join(dir, "skills/triage/SKILL.md")
			data, err := os.ReadFile(skill)
			if err != nil {
				t.Fatal(err)
			}
			if err := os.WriteFile(skill, append(data, []byte("\nchanged after the build\n")...), 0o644); err != nil {
				t.Fatal(err)
			}
			url := startServer(t)
			cfg := profileWorkerConfig(t, url, stub(t, "exit 0"))
			cfg.Driver = tc.driver
			err = RunProfileWorker(context.Background(), cfg, ProfileWorkerConfig{
				Tier: pwTier, PersonaDir: dir, Harness: harness,
			})
			if err == nil || !strings.Contains(err.Error(), "skills/triage/SKILL.md") || !strings.Contains(err.Error(), persona.IntegrityManifestFile) {
				t.Errorf("a %s worker whose persona differs from its manifest = %v, want refused at start naming the file", harness, err)
			}
		})
	}
}

// Under RequirePersonaIntegrity a persona with no manifest stops the worker.
func TestRequiredIntegrityRefusesAPersonaWithoutAManifest(t *testing.T) {
	url := startServer(t)
	cfg := profileWorkerConfig(t, url, stub(t, "exit 0"))
	err := RunProfileWorker(context.Background(), cfg, ProfileWorkerConfig{
		Tier: pwTier, PersonaDir: examplePersona, RequirePersonaIntegrity: true, Harness: persona.CoreAgent,
	})
	if err == nil || !strings.Contains(err.Error(), persona.IntegrityManifestFile) {
		t.Errorf("a required-integrity worker with no manifest = %v, want refused at start", err)
	}
}

// Which way the persona loaded is in the pod's log: verified at info with
// the file count, unverified as a warning. The fleet-audit persona ships its
// manifest; a copy without it loads unverified.
func TestPersonaIntegrityIsLogged(t *testing.T) {
	unverified := t.TempDir()
	copyTree(t, fleetAuditPersona, unverified)
	if err := os.Remove(filepath.Join(unverified, persona.IntegrityManifestFile)); err != nil {
		t.Fatal(err)
	}
	for _, tc := range []struct {
		dir   string
		level string
		want  string
	}{
		{dir: fleetAuditPersona, level: "level=INFO", want: "match their build-time manifest"},
		{dir: unverified, level: "level=WARN", want: "persona integrity unverified"},
	} {
		var buf bytes.Buffer
		log := slog.New(slog.NewTextHandler(&buf, nil))
		if _, _, err := renderPersona(ProfileWorkerConfig{PersonaDir: tc.dir, Harness: persona.CoreAgent}, log); err != nil {
			t.Fatal(err)
		}
		if !strings.Contains(buf.String(), tc.want) || !strings.Contains(buf.String(), tc.level) {
			t.Errorf("%s: log = %q, want %s %q", tc.dir, buf.String(), tc.level, tc.want)
		}
	}
}

// The profile worker's own load (renderPersona) takes a persona ahead of it
// (#9071): an optional key it doesn't know is ignored, not refused, and its
// log names the key. A worker that refused it would stop on a persona from a
// later release, which is what the optional block exists to prevent.
func TestTheProfileWorkerLoadsAPersonaAheadOfIt(t *testing.T) {
	ahead := t.TempDir()
	copyTree(t, fleetAuditPersona, ahead)
	if err := os.Remove(filepath.Join(ahead, persona.IntegrityManifestFile)); err != nil {
		t.Fatal(err)
	}
	manifest := filepath.Join(ahead, persona.ManifestFile)
	data, err := os.ReadFile(manifest)
	if err != nil {
		t.Fatal(err)
	}
	if err := os.WriteFile(manifest, append(data, []byte("optional:\n  laterField: 1\n")...), 0o644); err != nil {
		t.Fatal(err)
	}
	var buf bytes.Buffer
	if _, _, err := renderPersona(ProfileWorkerConfig{PersonaDir: ahead, Harness: persona.CoreAgent}, slog.New(slog.NewTextHandler(&buf, nil))); err != nil {
		t.Fatalf("the profile worker refused a persona ahead of it: %v", err)
	}
	if !strings.Contains(buf.String(), `msg="persona optional fields ignored: this worker doesn't act on them"`) || !strings.Contains(buf.String(), "fields=laterField") {
		t.Errorf("log = %q, want the ignored key named", buf.String())
	}
}
