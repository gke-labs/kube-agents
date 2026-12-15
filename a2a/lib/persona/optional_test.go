package persona

import (
	"errors"
	"slices"
	"strings"
	"testing"
)

// withOptional is a copy of the example whose persona.yaml carries block as
// its optional block, indented under "optional:".
func withOptional(t *testing.T, block string) string {
	t.Helper()
	d := copyExample(t)
	replaceIn(t, d, ManifestFile, "model:", "optional:\n"+block+"model:")
	return d
}

func wantRefused(t *testing.T, err error, want string) {
	t.Helper()
	var inv *InvalidError
	if !errors.As(err, &inv) {
		t.Fatalf("err = %v, want an *InvalidError naming %q", err, want)
	}
	if !strings.Contains(err.Error(), want) {
		t.Fatalf("err = %v, want it to name %q", err, want)
	}
}

// A persona ahead of its worker, carrying an optional key this worker
// doesn't know, loads in a profile worker with the key reported as ignored,
// and is refused when validated, where adding a key is a deliberate change
// (#9071).
func TestAPersonaAheadOfItsWorkerLoadsAndIsRefusedWhenValidated(t *testing.T) {
	d := withOptional(t, "  laterField: 3\n")
	p, err := LoadWithOptions(d, Options{})
	if err != nil {
		t.Fatalf("a profile worker refused a persona ahead of it: %v", err)
	}
	if !slices.Equal(p.IgnoredOptional, []string{"laterField"}) {
		t.Fatalf("IgnoredOptional = %q, want [laterField]", p.IgnoredOptional)
	}
	_, err = LoadWithOptions(d, Options{StrictOptional: true})
	wantRefused(t, err, `optional.laterField: is not a known optional field`)
}

// An authority field, and every field a worker checks at the top level, is
// refused under optional in either mode: written there, an older worker
// would ignore it instead of refusing the persona.
func TestAnAuthorityFieldIsNeverOptional(t *testing.T) {
	for _, block := range []string{
		"  tier: read\n",
		"  tools: [shell]\n",
		"  answer:\n    opensWith: [\"Yes\"]\n",
		"  requires:\n    commands: [kubectl]\n",
		// The decoder reads a field's name in any case, so a miscased one
		// is still that field.
		"  Tools: [shell]\n",
		"  TIER: admin\n",
		"  apiversion: x\n",
		// Unicode case folding: the long s folds to s, as the decoder
		// reads it ("toolſ" is tools).
		"  toolſ: [shell]\n",
	} {
		key, _, _ := strings.Cut(strings.TrimSpace(block), ":")
		for _, strict := range []bool{false, true} {
			_, err := LoadWithOptions(withOptional(t, block), Options{StrictOptional: strict})
			wantRefused(t, err, "optional."+key+": is not an optional field")
		}
	}
}

// An allowed key this worker doesn't honour yet loads, is decoded, and is
// reported as ignored, so the worker's log names it; a value of the wrong
// shape is refused.
func TestAnAllowedKeyThisWorkerDoesNotHonourIsReportedIgnored(t *testing.T) {
	p, err := LoadWithOptions(withOptional(t, "  maxOutputTokens: 4096\n"), Options{StrictOptional: true})
	if err != nil {
		t.Fatal(err)
	}
	if p.Manifest.Optional.MaxOutputTokens == nil || *p.Manifest.Optional.MaxOutputTokens != 4096 {
		t.Fatalf("MaxOutputTokens = %v, want 4096", p.Manifest.Optional.MaxOutputTokens)
	}
	if !slices.Equal(p.IgnoredOptional, []string{"maxOutputTokens"}) {
		t.Fatalf("IgnoredOptional = %q, want [maxOutputTokens] until a worker honours it", p.IgnoredOptional)
	}
	for _, bad := range []string{"0", "-1", "\"4096\"", "4096.5"} {
		_, err := LoadWithOptions(withOptional(t, "  maxOutputTokens: "+bad+"\n"), Options{})
		wantRefused(t, err, "optional.maxOutputTokens: is not a positive whole number")
	}
}

// The block's tolerance doesn't reach the rest of the manifest: a misspelt
// key at the top level is still refused, in a profile worker too.
func TestATypoOutsideTheOptionalBlockIsStillRefused(t *testing.T) {
	d := copyExample(t)
	replaceIn(t, d, ManifestFile, "model:", "maxOutputTokens: 4096\nmodel:")
	_, err := LoadWithOptions(d, Options{})
	wantRefused(t, err, `unknown field "maxOutputTokens"`)
}

// The keys the optional block may hold are pinned: adding one is a
// deliberate edit here and in OptionalKeys, with a review that it is a
// reliability or quality hint, never an authority field.
func TestTheOptionalKeysArePinned(t *testing.T) {
	if want := []string{"maxOutputTokens"}; !slices.Equal(OptionalKeys, want) {
		t.Fatalf("OptionalKeys = %q, want %q: adding a key needs this test edited too", OptionalKeys, want)
	}
	top := manifestKeys()
	for _, key := range OptionalKeys {
		if reservedOptionalKey(key, top) {
			t.Errorf("optional key %q is also a top-level manifest key", key)
		}
	}
}

// The optional block doesn't nest (#9721). Validating refuses an inner
// optional block by name, in any case the decoder reads; a profile worker
// ignores and lists it, as a worker from before this check does, so a persona
// that loaded on the release before still loads.
func TestAnOptionalBlockDoesNotNest(t *testing.T) {
	for _, key := range []string{"optional", "Optional", "OPTIONAL"} {
		block := "  " + key + ":\n    maxOutputTokens: 4096\n"
		_, err := LoadWithOptions(withOptional(t, block), Options{StrictOptional: true})
		wantRefused(t, err, "optional."+key+": can't hold another optional block")
		p, err := LoadWithOptions(withOptional(t, block), Options{})
		if err != nil {
			t.Fatalf("%s: a profile worker refused a nested optional block it used to ignore: %v", key, err)
		}
		if !slices.Equal(p.IgnoredOptional, []string{key}) || p.Manifest.Optional.MaxOutputTokens != nil {
			t.Fatalf("%s: IgnoredOptional = %q, MaxOutputTokens = %v; want the key ignored and nothing read from inside it", key, p.IgnoredOptional, p.Manifest.Optional.MaxOutputTokens)
		}
	}
}

// maxOutputTokens reads as the README says, through the loader's own YAML
// library (sigs.k8s.io/yaml), so the README's examples can't drift from the
// code: a leading zero is octal only when every digit is below 8.
func TestMaxOutputTokensReadsAsTheReadmeSays(t *testing.T) {
	for _, tc := range []struct {
		value string
		want  int
	}{
		{"4096", 4096},
		{"1e3", 1000},
		{"0x10", 16},
		{"017", 15},
		{"010", 8},
		{"018", 18},
		{"08", 8},
	} {
		p, err := LoadWithOptions(withOptional(t, "  maxOutputTokens: "+tc.value+"\n"), Options{StrictOptional: true})
		if err != nil {
			t.Fatalf("maxOutputTokens: %s: %v", tc.value, err)
		}
		if got := p.Manifest.Optional.MaxOutputTokens; got == nil || *got != tc.want {
			t.Errorf("maxOutputTokens: %s read as %v, want %d", tc.value, got, tc.want)
		}
	}
}
