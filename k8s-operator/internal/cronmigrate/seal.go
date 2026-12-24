package cronmigrate

import (
	"bytes"
	"crypto/aes"
	"crypto/cipher"
	"crypto/ecdh"
	"crypto/hkdf"
	"crypto/rand"
	"crypto/sha256"
	"encoding/base64"
	"errors"
	"fmt"
	"io"
)

// The Job's output reaches the cluster's log store, and a Snapshot carries
// job prompts and chat ids, so the Job prints it sealed to a key the
// operator makes for that run (Brian's A on I-1065). The operator makes an
// X25519 key pair per run, keeps the private key in memory only, and passes
// the public key to the Job. The Job makes an ephemeral X25519 key, derives
// an AES-256-GCM key from the shared secret with HKDF-SHA256, and prints one
// line: the header, then base64 of its ephemeral public key, the nonce and
// the ciphertext. The run binding (the Job's name and a random value the
// operator draws for the run, both known before the Job exists) and the header
// are the associated data, so a line sealed for one run doesn't open in
// another. A log reader sees only ciphertext. An operator that restarts mid
// run has lost the key, so it can't open the line and runs the Job again,
// which the import's create-only writes make safe.

// sealedHeader is the sealed line's version. A reader refuses any other.
const sealedHeader = "kube-agents-cron-migrate.sealed.v1"

const (
	sealKeyLen   = 32 // an X25519 public key
	sealNonceLen = 12 // AES-GCM's standard nonce
	sealTagLen   = 16 // AES-GCM's tag
	sealHKDFInfo = "kube-agents cron-migrate snapshot v1"
)

// ErrSealedOutput is a sealed line that doesn't open: another header,
// malformed base64, a wrong key (an operator restarted since the run began),
// another run's binding, or a ciphertext changed in transit. Its message
// names which, never the content.
var ErrSealedOutput = errors.New("the Job's sealed output doesn't open")

// SealedCap is the most bytes a sealed line from a correct Job takes,
// newline included: the header, a space, and base64 of the ephemeral key,
// nonce, and a Snapshot at SnapshotCap with its tag.
func SealedCap() int {
	return len(sealedHeader) + 1 + base64.StdEncoding.EncodedLen(sealKeyLen+sealNonceLen+SnapshotCap()+sealTagLen) + 1
}

// NewSealKey is the operator's key for one run: the public half goes to the
// Job, the private half stays in the operator's memory, never in an object,
// a log or an event.
func NewSealKey() (*ecdh.PrivateKey, error) {
	return ecdh.X25519().GenerateKey(rand.Reader)
}

// sealAEAD is the AES-256-GCM for the shared secret of eph and peer.
func sealAEAD(shared, ephPub, recipientPub []byte) (cipher.AEAD, error) {
	salt := append(append([]byte{}, ephPub...), recipientPub...)
	key, err := hkdf.Key(sha256.New, shared, salt, sealHKDFInfo, 32)
	if err != nil {
		return nil, err
	}
	block, err := aes.NewCipher(key)
	if err != nil {
		return nil, err
	}
	return cipher.NewGCM(block)
}

// sealAAD binds a sealed line to its header and its run.
func sealAAD(run string) []byte {
	return []byte(sealedHeader + "\x00" + run)
}

// Seal is the Job's half: plaintext sealed to recipient for run, as the one
// line the Job prints.
func Seal(plaintext []byte, recipient *ecdh.PublicKey, run string) ([]byte, error) {
	eph, err := ecdh.X25519().GenerateKey(rand.Reader)
	if err != nil {
		return nil, err
	}
	shared, err := eph.ECDH(recipient)
	if err != nil {
		return nil, err
	}
	ephPub := eph.PublicKey().Bytes()
	aead, err := sealAEAD(shared, ephPub, recipient.Bytes())
	if err != nil {
		return nil, err
	}
	nonce := make([]byte, sealNonceLen)
	if _, err := rand.Read(nonce); err != nil {
		return nil, err
	}
	body := append(append(append([]byte{}, ephPub...), nonce...), aead.Seal(nil, nonce, plaintext, sealAAD(run))...)
	line := make([]byte, 0, len(sealedHeader)+1+base64.StdEncoding.EncodedLen(len(body))+1)
	line = append(line, sealedHeader...)
	line = append(line, ' ')
	line = base64.StdEncoding.AppendEncode(line, body)
	return append(line, '\n'), nil
}

// Open is the operator's half: one sealed line, at most SealedCap bytes,
// opened with key for run.
func Open(r io.Reader, key *ecdh.PrivateKey, run string) ([]byte, error) {
	limit := SealedCap()
	data, err := io.ReadAll(io.LimitReader(r, int64(limit)+1))
	if err != nil {
		return nil, err
	}
	if len(data) > limit {
		return nil, ErrSnapshotTooLarge{Read: len(data), Cap: limit}
	}
	fail := func(why string) ([]byte, error) { return nil, fmt.Errorf("%w: %s", ErrSealedOutput, why) }
	data = bytes.TrimSuffix(data, []byte("\n"))
	enc, ok := bytes.CutPrefix(data, []byte(sealedHeader+" "))
	if !ok {
		return fail("it isn't a " + sealedHeader + " line")
	}
	body := make([]byte, base64.StdEncoding.DecodedLen(len(enc)))
	n, err := base64.StdEncoding.Strict().Decode(body, enc)
	if err != nil {
		return fail("its base64 doesn't decode")
	}
	body = body[:n]
	if len(body) < sealKeyLen+sealNonceLen+sealTagLen {
		return fail("it's too short")
	}
	ephPub, err := ecdh.X25519().NewPublicKey(body[:sealKeyLen])
	if err != nil {
		return fail("its key isn't an X25519 key")
	}
	shared, err := key.ECDH(ephPub)
	if err != nil {
		return fail("its key agreement failed")
	}
	aead, err := sealAEAD(shared, ephPub.Bytes(), key.PublicKey().Bytes())
	if err != nil {
		return nil, err
	}
	nonce := body[sealKeyLen : sealKeyLen+sealNonceLen]
	plaintext, err := aead.Open(nil, nonce, body[sealKeyLen+sealNonceLen:], sealAAD(run))
	if err != nil {
		return fail("it doesn't authenticate: another key or run, or changed in transit")
	}
	return plaintext, nil
}

// ParseSealKey reads the operator's public key as the Job gets it: base64.
func ParseSealKey(s string) (*ecdh.PublicKey, error) {
	b, err := base64.StdEncoding.Strict().DecodeString(s)
	if err != nil {
		return nil, err
	}
	return ecdh.X25519().NewPublicKey(b)
}
