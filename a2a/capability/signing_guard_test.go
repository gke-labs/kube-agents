package capability

import (
	"context"
	"encoding/json"
	"os"
	"path/filepath"
	"reflect"
	"testing"
	"time"
)

// Against a real server, as the verifier reads with exactly
// VerifierAPISubjects: an entry the minter signs passes the per-read guard
// (the signature is in the body, not a header) on both read paths, resolves
// with the signing key listed, and is refused with an unlisted one. An
// earlier verifier's decode of the same bytes gives the same Entry. Runs on
// each pinned and hop server version under bustest's environment.
func TestASignedEntryPassesTheGuardAndResolves(t *testing.T) {
	readPaths(t, func(t *testing.T, direct bool) {
		ctx, cancel := context.WithTimeout(context.Background(), 30*time.Second)
		defer cancel()
		url := guardBus(t)
		admin, _ := guardSetup(t, ctx, url, direct)

		seed, ks := signingKey(t)
		_, other := signingKey(t)
		path := filepath.Join(t.TempDir(), "seed")
		if err := os.WriteFile(path, seed, 0o600); err != nil {
			t.Fatal(err)
		}
		want := Entry{Tier: TierDeveloperTeam, Scope: "project/P", Delegate: podA}
		ref, err := NewMinter(admin).WithSigner(SeedFileSigner(path)).Mint(ctx, "signed-task", want)
		if err != nil {
			t.Fatalf("signed mint: %v", err)
		}

		store, err := NewStore(ctx, guardJS(t, url, guardVerifier))
		if err != nil {
			t.Fatal(err)
		}
		raw, err := store.GetRevision(ctx, ref.Key, ref.Revision)
		if err != nil {
			t.Fatalf("the guard refused a signed entry: %v", err)
		}
		var earlier Entry
		if err := json.Unmarshal(raw, &earlier); err != nil || !reflect.DeepEqual(earlier, want) {
			t.Fatalf("an earlier verifier's decode: %+v, %v; want %+v", earlier, err, want)
		}
		got, err := (&Resolver{Store: store, Keys: ks}).Resolve(ctx, podA, ref)
		if err != nil || !reflect.DeepEqual(got, want) {
			t.Fatalf("resolve with the key listed: %+v, %v", got, err)
		}
		if _, err := (&Resolver{Store: store, Keys: other}).Resolve(ctx, podA, ref); Reason(err) != "the entry's signature is not valid" {
			t.Fatalf("resolve with another key listed: %v, want the signature refusal", err)
		}
	})
}
