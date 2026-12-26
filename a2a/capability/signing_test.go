package capability

import (
	"bytes"
	"context"
	"encoding/base64"
	"encoding/json"
	"errors"
	"os"
	"path/filepath"
	"reflect"
	"strings"
	"testing"

	"github.com/nats-io/nkeys"
)

// signingKey is a fresh cluster key: its seed, and the set holding its public
// half.
func signingKey(t *testing.T) ([]byte, *EntryKeys) {
	t.Helper()
	kp, err := nkeys.CreateCluster()
	if err != nil {
		t.Fatal(err)
	}
	seed, err := kp.Seed()
	if err != nil {
		t.Fatal(err)
	}
	pub, err := kp.PublicKey()
	if err != nil {
		t.Fatal(err)
	}
	ks, err := ParseEntryKeys(pub)
	if err != nil {
		t.Fatal(err)
	}
	return seed, ks
}

func testEntryBytes(t *testing.T) []byte {
	t.Helper()
	b, err := json.Marshal(Entry{Tier: TierDeveloperTeam, Scope: "project/P", Delegate: podA})
	if err != nil {
		t.Fatal(err)
	}
	return b
}

func mustSign(t *testing.T, seed []byte, key string, b []byte) []byte {
	t.Helper()
	out, err := signEntry(seed, key, b)
	if err != nil {
		t.Fatal(err)
	}
	return out
}

func TestASignedEntryOpensToTheBytesTheMinterMarshalled(t *testing.T) {
	seed, ks := signingKey(t)
	b := testEntryBytes(t)
	raw := mustSign(t, seed, "root.r1", b)
	got, err := openEntry(raw, "root.r1", ks)
	if err != nil {
		t.Fatalf("a signed entry was refused: %v", err)
	}
	if !bytes.Equal(got, b) {
		t.Fatalf("opened %s, want %s", got, b)
	}
}

func TestAnUnsignedEntryIsAccepted(t *testing.T) {
	_, ks := signingKey(t)
	b := testEntryBytes(t)
	for name, keys := range map[string]*EntryKeys{"with keys": ks, "with none": nil} {
		got, err := openEntry(b, "root.r1", keys)
		if err != nil || !bytes.Equal(got, b) {
			t.Errorf("%s: an unsigned entry opened to %s, %v; want itself", name, got, err)
		}
	}
}

// The key is signed: an entry copied to another key doesn't verify there.
func TestASignedEntryReadAtAnotherKeyIsRefused(t *testing.T) {
	seed, ks := signingKey(t)
	raw := mustSign(t, seed, "root.r1", testEntryBytes(t))
	if _, err := openEntry(raw, "root.r2", ks); !errors.Is(err, ErrBadSignature) {
		t.Fatalf("read at another key: %v, want ErrBadSignature", err)
	}
}

// The signed message length-prefixes its parts, so two (key, entry) pairs
// whose plain concatenation is the same sign differently.
func TestTheSignedMessageSeparatesTheKeyFromTheEntry(t *testing.T) {
	seed, ks := signingKey(t)
	k1, b1 := "root.a", []byte(`{"x":"{}"}`)
	k2, b2 := "root.", []byte(`a{"x":"{}"}`)
	if k1+string(b1) != k2+string(b2) {
		t.Fatalf("fixture: %q and %q don't share a concatenation", k1+string(b1), k2+string(b2))
	}
	if bytes.Equal(signedMessage(k1, b1), signedMessage(k2, b2)) {
		t.Fatal("two (key, entry) pairs with one concatenation share a signed message")
	}
	kp, err := nkeys.FromSeed(seed)
	if err != nil {
		t.Fatal(err)
	}
	s1, _ := kp.Sign(signedMessage(k1, b1))
	s2, _ := kp.Sign(signedMessage(k2, b2))
	if bytes.Equal(s1, s2) {
		t.Fatal("two (key, entry) pairs with one concatenation have one signature")
	}
	// And one pair's signature doesn't open the other.
	raw := mustSign(t, seed, k1, b1)
	if _, err := openEntry(raw, k2, ks); !errors.Is(err, ErrBadSignature) {
		t.Fatalf("a signature over (%q, %s) opened at %q: %v", k1, b1, k2, err)
	}
}

// A stored value carrying "sig" in any place or form other than the one
// signature as its last member is refused, so a verifier that reads
// signatures and one that doesn't decode the same members.
func TestAStoredValueWithASignatureOutOfPlaceIsRefused(t *testing.T) {
	seed, ks := signingKey(t)
	b := testEntryBytes(t)
	signed := mustSign(t, seed, "root.r1", b)
	_, suffix, _ := bytes.Cut(signed, b[:len(b)-1])
	sig := string(suffix[len(`,"sig":"`) : len(suffix)-2])
	other := mustSign(t, seed, "root.r1", []byte(`{"tier":"developer-team","scope":"project/Q","delegate":"`+podA+`"}`))
	otherSig := string(other[bytes.LastIndex(other, []byte(`,"sig":"`))+len(`,"sig":"`) : len(other)-2])

	body := string(b[1 : len(b)-1])
	for _, c := range []struct {
		name string
		raw  string
		want error // nil means ErrBadSignature
	}{
		{"an empty-ish entry with a signature", `{,"sig":"` + sig + `"}`, ErrInvalidJSONForTest},
		{"only a signature", `{"sig":"` + sig + `"}`, nil},
		{"a short object with another entry's signature", `{"x":1,"sig":"` + sig + `"}`, nil},
		{"the signature duplicated", `{` + body + `,"sig":"` + sig + `","sig":"` + sig + `"}`, nil},
		{"a second signature inside the entry", `{"sig":"` + sig + `",` + body + `,"sig":"` + sig + `"}`, nil},
		{"the signature not last", `{"sig":"` + sig + `",` + body + `}`, nil},
		{"the signature in another case, not last", `{"SIG":"` + sig + `",` + body + `}`, nil},
		{"trailing whitespace after the signature", string(signed) + " ", nil},
		{"a valid signature over other bytes", `{` + body + `,"sig":"` + otherSig + `"}`, nil},
		{"a signature that is not base64url", `{` + body + `,"sig":"!!!"}`, nil},
		{"an empty signature", `{` + body + `,"sig":""}`, nil},
	} {
		t.Run(c.name, func(t *testing.T) {
			_, err := openEntry([]byte(c.raw), "root.r1", ks)
			switch {
			case c.want == ErrInvalidJSONForTest:
				if err == nil || Reason(err) == "" {
					t.Fatalf("got %v, want a refusal", err)
				}
			case !errors.Is(err, ErrBadSignature):
				t.Fatalf("got %v, want ErrBadSignature", err)
			}
		})
	}
	if _, err := openEntry(signed, "root.r1", ks); err != nil {
		t.Fatalf("the well-formed signed entry was refused: %v", err)
	}
}

// ErrInvalidJSONForTest marks a case refused before any signature is read.
var ErrInvalidJSONForTest = errors.New("refused as malformed")

func TestASignatureFromAnUnlistedKeyIsRefused(t *testing.T) {
	seed, _ := signingKey(t)
	_, otherKeys := signingKey(t)
	raw := mustSign(t, seed, "root.r1", testEntryBytes(t))
	for name, ks := range map[string]*EntryKeys{"another key": otherKeys, "no keys": nil} {
		if _, err := openEntry(raw, "root.r1", ks); !errors.Is(err, ErrBadSignature) {
			t.Errorf("%s: %v, want ErrBadSignature", name, err)
		}
	}
}

// Any listed key verifies: the list is what a rotation adds the next key to.
func TestASignatureFromAnyListedKeyIsAccepted(t *testing.T) {
	seed1, ks1 := signingKey(t)
	seed2, ks2 := signingKey(t)
	pub := func(ks *EntryKeys) string { p, _ := ks.keys[0].PublicKey(); return p }
	both, err := ParseEntryKeys(pub(ks1) + ", " + pub(ks2))
	if err != nil || both.Len() != 2 {
		t.Fatalf("parse two keys: %v (%d)", err, both.Len())
	}
	for i, seed := range [][]byte{seed1, seed2} {
		if _, err := openEntry(mustSign(t, seed, "root.r1", testEntryBytes(t)), "root.r1", both); err != nil {
			t.Errorf("key %d's signature was refused: %v", i+1, err)
		}
	}
}

// Three keys is one more than any rotation overlaps, so the list is refused
// rather than trusting a key the operator never meant to keep.
func TestParseEntryKeysRefusesMoreThanTwo(t *testing.T) {
	pub := func() string { _, ks := signingKey(t); p, _ := ks.keys[0].PublicKey(); return p }
	if _, err := ParseEntryKeys(pub() + "," + pub() + "," + pub()); err == nil {
		t.Fatal("three keys were accepted")
	}
}

func TestParseEntryKeysRefusesAKeyThatIsNotAClusterPublicKey(t *testing.T) {
	user, _ := nkeys.CreateUser()
	upub, _ := user.PublicKey()
	cseed, _ := signingKey(t)
	for _, v := range []string{"x", upub, string(cseed)} {
		_, err := ParseEntryKeys(v)
		if err == nil {
			t.Errorf("%.12s... was accepted", v)
			continue
		}
		// The verifier logs this error: it names the entry's place, and a
		// seed pasted in by mistake does not reach the log.
		if strings.Contains(err.Error(), v) {
			t.Errorf("the error repeats the refused entry: %d bytes of it", len(v))
		}
	}
	if ks, err := ParseEntryKeys(""); err != nil || ks.Len() != 0 {
		t.Errorf("an empty list: %v, %d keys", err, ks.Len())
	}
}

func TestSigningRefusesASeedOfAnotherKind(t *testing.T) {
	user, _ := nkeys.CreateUser()
	useed, _ := user.Seed()
	if _, err := signEntry(useed, "root.r1", testEntryBytes(t)); err == nil || bytes.Contains([]byte(err.Error()), useed) {
		t.Fatalf("a user seed: %v", err)
	}
}

func TestTheSeedFileSignerReadsTheFileOnEveryMint(t *testing.T) {
	seed1, ks1 := signingKey(t)
	seed2, ks2 := signingKey(t)
	path := filepath.Join(t.TempDir(), "seed")
	if err := os.WriteFile(path, append(seed1, '\n'), 0o600); err != nil {
		t.Fatal(err)
	}
	sign := SeedFileSigner(path)
	raw, err := sign("root.r1", testEntryBytes(t))
	if err != nil {
		t.Fatal(err)
	}
	if _, err := openEntry(raw, "root.r1", ks1); err != nil {
		t.Fatalf("signed with the first seed: %v", err)
	}
	if err := os.WriteFile(path, seed2, 0o600); err != nil {
		t.Fatal(err)
	}
	raw, err = sign("root.r1", testEntryBytes(t))
	if err != nil {
		t.Fatal(err)
	}
	if _, err := openEntry(raw, "root.r1", ks2); err != nil {
		t.Fatalf("after the file changed: %v", err)
	}
	if _, err := SeedFileSigner(filepath.Join(t.TempDir(), "missing"))("root.r1", testEntryBytes(t)); err == nil {
		t.Fatal("a missing seed file signed")
	}
}

// Mixed releases. An earlier verifier decodes a stored value with
// json.Unmarshal into Entry and nothing else (verify.go before #9150), so a
// signed entry gives it the same Entry an unsigned one does; and an earlier
// gateway's unsigned entry resolves on this verifier.
func TestMixedReleasesReadTheSameEntry(t *testing.T) {
	seed, ks := signingKey(t)
	want := Entry{Tier: TierDeveloperTeam, Scope: "project/P", Delegate: podA}

	// This gateway, an earlier verifier.
	b, _ := json.Marshal(want)
	signed := mustSign(t, seed, "root.r1", b)
	var earlier Entry
	if err := json.Unmarshal(signed, &earlier); err != nil {
		t.Fatalf("an earlier verifier's decode of a signed entry: %v", err)
	}
	if !reflect.DeepEqual(earlier, want) {
		t.Fatalf("an earlier verifier read %+v, want %+v", earlier, want)
	}

	// An earlier gateway, this verifier.
	st := newStore()
	ref := st.write(t, "root.r1", want)
	r := &Resolver{Store: st, Keys: ks}
	got, err := r.Resolve(context.Background(), podA, ref)
	if err != nil {
		t.Fatalf("an earlier gateway's unsigned entry was refused: %v", err)
	}
	if !reflect.DeepEqual(got, want) {
		t.Fatalf("resolved %+v, want %+v", got, want)
	}
}

// The resolver refuses an entry with a bad signature as a refusal, not a
// store error, and resolves a good one.
func TestTheResolverChecksASignatureWhenPresent(t *testing.T) {
	seed, ks := signingKey(t)
	want := Entry{Tier: TierDeveloperTeam, Scope: "project/P", Delegate: podA}
	b, _ := json.Marshal(want)
	st := newStore()
	put := func(key string, raw []byte) Ref {
		st.mu.Lock()
		defer st.mu.Unlock()
		st.seq++
		st.vals[key] = storedEntry{rev: st.seq, val: raw}
		return Ref{Key: key, Revision: st.seq}
	}
	r := &Resolver{Store: st, Keys: ks}
	good := put("root.r1", mustSign(t, seed, "root.r1", b))
	if _, err := r.Resolve(context.Background(), podA, good); err != nil {
		t.Fatalf("a signed entry was refused: %v", err)
	}
	moved := put("root.r2", mustSign(t, seed, "root.r1", b))
	_, err := r.Resolve(context.Background(), podA, moved)
	if Reason(err) != "the entry's signature is not valid" {
		t.Fatalf("an entry signed for another key: %v, want the signature refusal", err)
	}
	tampered := mustSign(t, seed, "root.r3", b)
	tampered = bytes.Replace(tampered, []byte("project/P"), []byte("project/Q"), 1)
	_, err = r.Resolve(context.Background(), podA, put("root.r3", tampered))
	if Reason(err) != "the entry's signature is not valid" {
		t.Fatalf("a changed entry: %v, want the signature refusal", err)
	}
}

// The signature is base64url without padding.
func TestTheSignatureIsUnpaddedBase64URL(t *testing.T) {
	seed, _ := signingKey(t)
	raw := mustSign(t, seed, "root.r1", testEntryBytes(t))
	_, sig, ok := cutSignature(raw)
	if !ok || len(sig) != 64 {
		t.Fatalf("cut %v, %d bytes", ok, len(sig))
	}
	enc := raw[bytes.LastIndex(raw, []byte(`"sig":"`))+len(`"sig":"`) : len(raw)-2]
	if bytes.ContainsAny(enc, "=+/") {
		t.Fatalf("the signature %s holds a padded or standard base64 character", enc)
	}
	if got := base64.RawURLEncoding.EncodeToString(sig); !bytes.Contains(raw, []byte(`"sig":"`+got+`"}`)) {
		t.Fatalf("the stored value %s doesn't end in the signature's base64url", raw)
	}
}

// A signature has one spelling: a last character whose spare bits are set
// decodes leniently to the same bytes, and is refused.
func TestASignatureHasOneSpelling(t *testing.T) {
	seed, ks := signingKey(t)
	signed := mustSign(t, seed, "root.r1", testEntryBytes(t))
	// The last base64url character is before `"}`; 64 bytes encode to 86
	// characters, leaving 4 spare bits in the last one.
	i := len(signed) - 3
	alphabet := "ABCDEFGHIJKLMNOPQRSTUVWXYZabcdefghijklmnopqrstuvwxyz0123456789-_"
	pos := strings.IndexByte(alphabet, signed[i])
	other := append([]byte(nil), signed...)
	other[i] = alphabet[pos|1]
	if other[i] == signed[i] {
		other[i] = alphabet[pos&^1]
	}
	if _, err := openEntry(signed, "root.r1", ks); err != nil {
		t.Fatalf("the signature as minted: %v", err)
	}
	if _, err := openEntry(other, "root.r1", ks); !errors.Is(err, ErrBadSignature) {
		t.Fatalf("another spelling of the same signature: %v, want a refusal", err)
	}
}

// A fixed vector: a known seed, key and entry, and the signature they make.
// Signing and verifying share signedMessage, so a round trip cannot see a
// change to the domain, the length prefixes or the field order; this pins
// the one encoding every gateway and verifier release has to agree on.
func TestTheSignatureMatchesAFixedVector(t *testing.T) {
	const (
		seed   = "SCAAOBYHA4DQOBYHA4DQOBYHA4DQOBYHA4DQOBYHA4DQOBYHA4DQOB6MEM"
		public = "CDVEU3DD4KOFECV66VIHWEZOYX4ZKR3WV27L464SIIPOU2IUI3JCYEYG"
		key    = "task.k"
		entry  = `{"tier":"developer-team"}`
		stored = `{"tier":"developer-team","sig":"t3KRn3Lze6tNXzfWylyH_yBIolHRXhlugcX4hdgDw46354r2zF0H5DwvihUU6gqZL1eP9uwJ2GhjuK964ETGDQ"}`
	)
	wantMsg := "\x1fkube-agents capability entry v1" + "\x06" + key + "\x19" + entry
	if got := string(signedMessage(key, []byte(entry))); got != wantMsg {
		t.Fatalf("signedMessage = %q, want %q", got, wantMsg)
	}
	out, err := signEntry([]byte(seed), key, []byte(entry))
	if err != nil {
		t.Fatal(err)
	}
	if string(out) != stored {
		t.Fatalf("signEntry = %s, want %s", out, stored)
	}
	ks, err := ParseEntryKeys(public)
	if err != nil {
		t.Fatal(err)
	}
	if b, err := openEntry([]byte(stored), key, ks); err != nil || string(b) != entry {
		t.Fatalf("openEntry(vector) = %s, %v", b, err)
	}
}

// An entry whose own bytes carry a "sig" member is refused even when the
// signature spliced after it verifies. The gateway never signs such a body
// (signEntry refuses), so this is a signature made elsewhere with a listed
// key: two "sig" members would decode differently in different readers.
func TestASignedBodyThatAlreadyHasASigIsRefused(t *testing.T) {
	kp, err := nkeys.CreateCluster()
	if err != nil {
		t.Fatal(err)
	}
	pub, err := kp.PublicKey()
	if err != nil {
		t.Fatal(err)
	}
	ks, err := ParseEntryKeys(pub)
	if err != nil {
		t.Fatal(err)
	}
	const key = "task.k"
	b := []byte(`{"tier":"developer-team","sig":"x"}`)
	sig, err := kp.Sign(signedMessage(key, b))
	if err != nil {
		t.Fatal(err)
	}
	raw := append(append(append([]byte{}, b[:len(b)-1]...), `,"sig":"`+base64.RawURLEncoding.EncodeToString(sig)+`"`...), '}')
	if _, err := openEntry(raw, key, ks); !errors.Is(err, ErrBadSignature) {
		t.Fatalf("openEntry = %v, want ErrBadSignature", err)
	}
}
