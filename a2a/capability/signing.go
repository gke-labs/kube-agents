package capability

import (
	"bytes"
	"encoding/base64"
	"encoding/binary"
	"encoding/json"
	"errors"
	"fmt"
	"os"
	"path/filepath"
	"strings"

	"github.com/nats-io/nkeys"
)

// Entry signatures (#9150, step 1). The gateway signs each entry it mints,
// and the verifier checks a signature when an entry carries one. An unsigned
// entry is still accepted below the signed-since gate (gate.go): an earlier
// gateway's entries, and a bucket written before this, stay valid until they
// age out.
//
// The signature is a last member of the entry's JSON, "sig", the base64url
// (unpadded) Ed25519 signature over signedMessage(key, B), where B is the
// entry exactly as the gateway marshalled it. The stored value is B with
// `,"sig":"<signature>"` spliced in before its closing brace, so the
// verifier recovers B by cutting that exact suffix, without re-marshalling.
// A verifier that predates the field decodes the stored value with
// json.Unmarshal, which ignores the member, and gets the same Entry.

// signatureDomain separates an entry signature from anything else the key
// could sign.
const signatureDomain = "kube-agents capability entry v1"

// SigningSeedPrefix is the kind of nkey seed an entry is signed with: a
// cluster key, as the operator generates (a2aClusterKey).
const SigningSeedPrefix = nkeys.PrefixByteCluster

// EnvSigningPublicKeys is the verifier's list of the public keys it accepts
// an entry signature from, as ParseEntryKeys reads it.
const EnvSigningPublicKeys = "A2A_CAP_SIGNING_PUBLIC_KEYS"

// sigMember is the signature's member name.
const sigMember = "sig"

// ErrBadSignature is what the resolver refuses an entry with when it carries
// a signature that is malformed, not made by a listed key, or not over this
// entry at this key.
var ErrBadSignature = errors.New("capability: the entry's signature is not valid")

// signedMessage is what an entry's signature covers: the domain, the key and
// the entry's bytes, each length-prefixed, so no two (key, B) pairs share a
// message.
func signedMessage(key string, b []byte) []byte {
	msg := make([]byte, 0, len(signatureDomain)+len(key)+len(b)+3*binary.MaxVarintLen64)
	msg = binary.AppendUvarint(msg, uint64(len(signatureDomain)))
	msg = append(msg, signatureDomain...)
	msg = binary.AppendUvarint(msg, uint64(len(key)))
	msg = append(msg, key...)
	msg = binary.AppendUvarint(msg, uint64(len(b)))
	return append(msg, b...)
}

// EntrySigner signs an entry's bytes for key and returns the value to store.
type EntrySigner func(key string, b []byte) ([]byte, error)

// SeedFileSigner signs with the seed at path, read afresh on every call:
// the kubelet rewrites a mounted Secret's file in place when it changes. The
// bytes read from the file and the decoded seed are cleared, and the key pair
// wiped, on every way out.
func SeedFileSigner(path string) EntrySigner {
	return func(key string, b []byte) ([]byte, error) {
		seed, err := os.ReadFile(filepath.Clean(path))
		if err != nil {
			return nil, fmt.Errorf("read the capability signing seed: %w", err)
		}
		defer clear(seed)
		return signEntry(bytes.TrimSpace(seed), key, b)
	}
}

func signEntry(seed []byte, key string, b []byte) ([]byte, error) {
	prefix, raw, err := nkeys.DecodeSeed(seed)
	clear(raw)
	if err != nil || prefix != SigningSeedPrefix {
		// The error names the seed's kind, never its bytes.
		return nil, errors.New("the capability signing seed is not a cluster nkey seed")
	}
	kp, err := nkeys.FromSeed(seed)
	if err != nil {
		return nil, errors.New("the capability signing seed is not a cluster nkey seed")
	}
	defer kp.Wipe()
	if len(b) < 3 || b[0] != '{' || b[len(b)-1] != '}' || topLevelHas(b, sigMember) {
		return nil, errors.New("sign capability entry: not an entry object")
	}
	sig, err := kp.Sign(signedMessage(key, b))
	if err != nil {
		return nil, fmt.Errorf("sign capability entry: %w", err)
	}
	out := make([]byte, 0, len(b)+len(`,"sig":""`)+base64.RawURLEncoding.EncodedLen(len(sig)))
	out = append(out, b[:len(b)-1]...)
	out = append(out, `,"`+sigMember+`":"`...)
	out = base64.RawURLEncoding.AppendEncode(out, sig)
	return append(out, `"}`...), nil
}

// EntryKeys is the set of public keys the verifier accepts an entry
// signature from.
type EntryKeys struct {
	keys []nkeys.KeyPair
}

// MaxEntryKeys is how many public keys the verifier accepts at once: the
// current key and, while a rotation overlaps them, the one it replaces. The
// operator renders at most two.
const MaxEntryKeys = 2

// ParseEntryKeys reads a list of cluster public keys, separated by commas or
// whitespace, as the operator renders A2A_CAP_SIGNING_PUBLIC_KEYS. More than
// MaxEntryKeys is an error.
func ParseEntryKeys(list string) (*EntryKeys, error) {
	ks := &EntryKeys{}
	fields := strings.FieldsFunc(list, func(r rune) bool { return r == ',' || r == ' ' || r == '\n' || r == '\t' })
	if len(fields) > MaxEntryKeys {
		return nil, fmt.Errorf("%d capability signing keys in the list; at most %d (the current one and the one it replaces)", len(fields), MaxEntryKeys)
	}
	// An error names the entry's place in the list, never its text: a seed
	// pasted in by mistake would otherwise reach the log.
	for i, f := range fields {
		kp, err := nkeys.FromPublicKey(f)
		if err != nil {
			return nil, fmt.Errorf("capability signing key %d of the list is not a public nkey", i+1)
		}
		if p, _ := kp.PublicKey(); !nkeys.IsValidPublicClusterKey(p) {
			return nil, fmt.Errorf("capability signing key %d of the list is not a cluster key", i+1)
		}
		ks.keys = append(ks.keys, kp)
	}
	return ks, nil
}

// Len is how many keys the set holds.
func (ks *EntryKeys) Len() int {
	if ks == nil {
		return 0
	}
	return len(ks.keys)
}

// openEntry returns the entry bytes of a stored value read at key: the value
// itself when it is unsigned, or B when its signature verifies under one of
// ks. It refuses a value carrying a "sig" member in any other place or form,
// so every verifier, whether it reads signatures or not, decodes the same
// members.
func openEntry(raw []byte, key string, ks *EntryKeys) ([]byte, error) {
	if !json.Valid(raw) {
		return nil, refuse("the entry is not well-formed")
	}
	b, sig, signed := cutSignature(raw)
	if !signed {
		if topLevelHas(raw, sigMember) {
			return nil, fmt.Errorf("%w: a signature out of place", ErrBadSignature)
		}
		return raw, nil
	}
	if len(b) <= 2 || !json.Valid(b) || topLevelHas(b, sigMember) {
		return nil, fmt.Errorf("%w: more than one signature, or one on no entry", ErrBadSignature)
	}
	msg := signedMessage(key, b)
	for _, kp := range ks.keysOrNone() {
		if kp.Verify(msg, sig) == nil {
			return b, nil
		}
	}
	return nil, fmt.Errorf("%w: no listed key made it over this entry at this key", ErrBadSignature)
}

func (ks *EntryKeys) keysOrNone() []nkeys.KeyPair {
	if ks == nil {
		return nil
	}
	return ks.keys
}

// cutSignature splits raw into B and the signature when raw ends exactly in
// `,"sig":"<base64url>"}`.
func cutSignature(raw []byte) (b, sig []byte, ok bool) {
	if len(raw) == 0 || raw[len(raw)-1] != '}' {
		return nil, nil, false
	}
	body := raw[:len(raw)-1]
	if len(body) == 0 || body[len(body)-1] != '"' {
		return nil, nil, false
	}
	marker := []byte(`,"` + sigMember + `":"`)
	i := bytes.LastIndex(body, marker)
	if i < 0 {
		return nil, nil, false
	}
	enc := body[i+len(marker) : len(body)-1]
	// Strict, so one signature has one spelling.
	sig, err := base64.RawURLEncoding.Strict().DecodeString(string(enc))
	if err != nil || len(sig) == 0 {
		return nil, nil, false
	}
	b = make([]byte, 0, i+1)
	b = append(b, raw[:i]...)
	return append(b, '}'), sig, true
}

// topLevelHas reports whether the JSON object b has a top-level member named
// name, under any spelling json.Unmarshal would match it by (it matches
// member names case-insensitively), or b isn't an object it can walk.
func topLevelHas(b []byte, name string) bool {
	dec := json.NewDecoder(bytes.NewReader(b))
	if t, err := dec.Token(); err != nil || t != json.Delim('{') {
		return true
	}
	for dec.More() {
		t, err := dec.Token()
		if err != nil {
			return true
		}
		k, ok := t.(string)
		if !ok {
			return true
		}
		if strings.EqualFold(k, name) {
			return true
		}
		var skip json.RawMessage
		if err := dec.Decode(&skip); err != nil {
			return true
		}
	}
	return false
}
